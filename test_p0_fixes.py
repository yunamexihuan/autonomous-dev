"""P0-02 regression tests (T01-T20).

Isolated: every test uses a temporary STATE directory, a temporary git
repository, and mocked model providers. No production task is touched and
no real model API call is made (the only test that needs the real
Clients.call -- the L2 budget gate -- fails the budget check before any
HTTP request is issued).
"""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import db
import llm_clients as llm
import mcp_server
import runner
import watchdog


def _item(title, prompt="Test", verify_cmd="true"):
    return dict(title=title, tier="normal", prompt=prompt,
                allowed_files=[], verify_cmd=verify_cmd)


class P0Base(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "P0")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Test goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        for module in (db, runner, llm, mcp_server, watchdog):
            self.enterContext(patch.object(module, "STATE", self.state))
        self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md")))
        self.project = lambda pid=1: self.db.execute(
            "SELECT * FROM projects WHERE id=?", (pid,)).fetchone()

    def plan(self, pid=1):
        return runner.plan(self.db, self.project(pid))

    def queued_plan(self, n=6):
        tasks = [_item(f"Task {i}") for i in range(n)]
        return json.dumps(dict(direction="ON_TRACK", tasks=tasks))

    def insert_task(self, tid, pid=1, status="pending", **kw):
        item = _item(kw.pop("title", tid), **kw)
        runner.insert(self.db, pid, "tests", 0, tid, item)
        if status != "pending":
            self.db.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def add_spend(self, amount, stage="L2", model="glm-5.3", task_id=None, days_ago=0):
        if days_ago:
            day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
            ts = day.isoformat() + " 12:00:00"
            self.db.execute(
                "INSERT INTO events(ts,project_id,stage,model,list_cost,task_id) VALUES(?,?,?,?,?,?)",
                (ts, 1, stage, model, amount, task_id))
        else:
            self.db.execute(
                "INSERT INTO events(project_id,stage,model,list_cost,task_id) VALUES(?,?,?,?,?)",
                (1, stage, model, amount, task_id))

    def events(self, stage=None):
        q = "SELECT * FROM events"
        args = []
        if stage:
            q += " WHERE stage=?"
            args.append(stage)
        return self.db.execute(q, args).fetchall()

    def run_task(self, task, unattended=False, coder=None):
        """Run one task with a mocked coder. Returns the final task row."""
        def code(*args, **kwargs):
            if coder:
                coder()
            return ""
        with (patch.object(runner, "unattended", return_value=unattended),
              patch.object(runner.Clients, "call", side_effect=code)):
            runner.task(self.db, self.project(), task)
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()


class AttemptTests(P0Base):
    def test_t01_two_invalid_schema_fuse_and_third_not_dispatched(self):
        with patch.object(llm.Clients, "call", return_value="{}") as call:
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
            self.assertEqual(self.project()["plan_attempts_today"], 1)
            self.assertEqual(self.project()["plan_no_output_streak"], 1)
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
            self.assertEqual(self.project()["plan_attempts_today"], 2)
            self.assertEqual(self.project()["plan_no_output_streak"], 2)
            self.assertEqual(self.project()["status"], "paused")
            self.assertIn("output fuse", self.project()["fuse_reason"])
            # Third attempt: no dispatch at all.
            self.assertFalse(self.plan())
            self.assertEqual(call.call_count, 4)  # 2 structured tries x 2 plans
            self.assertEqual(self.project()["plan_attempts_today"], 2)

    def test_t02_duplicate_and_empty_plans_cannot_evade_output_fuse(self):
        blocked = self.insert_task("blocked-one", status="blocked",
                                   title="Dup", prompt="Dup", verify_cmd="true")
        dup = json.dumps(dict(direction="ON_TRACK",
                              tasks=[_item("Dup", prompt="Dup") for _ in range(6)]))
        with patch.object(llm.Clients, "call", return_value=dup):
            self.assertTrue(self.plan())
        self.assertEqual(self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        self.assertEqual(self.project()["plan_no_output_streak"], 1)
        with patch.object(llm.Clients, "call", return_value=dup):
            self.assertTrue(self.plan())
        self.assertEqual(self.project()["plan_no_output_streak"], 2)
        self.assertEqual(self.project()["status"], "paused")
        # A legitimate empty plan (ALL_DONE, no pending work) completes the
        # project instead of tripping the fuse.
        self.db.execute("UPDATE projects SET status='active',fuse_reason=NULL,"
                        "plan_no_output_streak=0,plan_attempts_today=0")
        self.db.execute("UPDATE tasks SET status='done'")
        # P0-04 §5(d): the done task must carry the HEAD commit, or the
        # acceptance evidence cannot be tied to the current delivery.
        head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.db.execute("UPDATE tasks SET commit_sha=? WHERE id='blocked-one'", (head,))
        with patch.object(llm.Clients, "call",
                          return_value='{"direction":"ALL_DONE","tasks":[]}'):
            self.assertTrue(self.plan())
        self.assertEqual(self.project()["status"], "done")
        self.assertEqual(self.project()["plan_no_output_streak"], 0)

    def test_t03_architecture_refresh_is_gated(self):
        for i in range(12):
            (self.cwd / f"mod{i}.py").write_text(f"x{i} = {i}\n")
        runner.git(self.cwd, "add", "-A")
        runner.git(self.cwd, "commit", "-qm", "add modules")
        # (a) Attempts exhausted: no architecture refresh, no L2 call.
        self.db.execute("UPDATE projects SET plan_attempts_today=6,"
                        "plan_attempt_date=date('now')")
        with (patch.object(runner.Clients, "audit", return_value="arch") as audit,
              patch.object(llm.Clients, "call", return_value=self.queued_plan()) as call):
            self.assertFalse(self.plan())
            audit.assert_not_called()
            call.assert_not_called()
        # (b) A pending task exists: no architecture refresh, no L2 call.
        self.db.execute("UPDATE projects SET plan_attempts_today=0")
        self.insert_task("waiting")
        with (patch.object(runner.Clients, "audit", return_value="arch") as audit,
              patch.object(llm.Clients, "call", return_value=self.queued_plan()) as call):
            self.assertFalse(self.plan())
            audit.assert_not_called()
            call.assert_not_called()
        # (c) Normal path: refresh happens once, then the L2 plan runs.
        self.db.execute("UPDATE tasks SET status='done'")
        with (patch.object(runner.Clients, "audit", return_value="# Arch\n") as audit,
              patch.object(llm.Clients, "call", return_value=self.queued_plan()) as call):
            self.assertTrue(self.plan())
            audit.assert_called_once()
            call.assert_called()
        self.assertIn("Refresh architecture",
                      runner.git(self.cwd, "log", "--oneline").decode())

    def test_t04_pending_task_blocks_l2(self):
        self.insert_task("waiting")
        with patch.object(llm.Clients, "call", return_value=self.queued_plan()) as call:
            self.assertFalse(self.plan())
            call.assert_not_called()
        task = self.db.execute("SELECT * FROM tasks WHERE id='waiting'").fetchone()
        done = self.run_task(task)
        self.assertEqual(done["status"], "done")

    def test_t05_undispatchable_pending_reports_real_cause(self):
        task = self.insert_task("stuck")
        (self.cwd / "dirty.txt").write_text("dirty\n")  # repo is dirty
        dispatched = runner.dispatch_project(self.db, self.project())
        self.assertFalse(dispatched)
        rows = self.events("task_blocked")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["task_id"], "stuck")
        self.assertIn("dirty project", rows[0]["summary"])
        self.assertEqual(self.events("L2"), [])
        # Three consecutive dispatch failures pause the project.
        for _ in range(2):
            runner.dispatch_project(self.db, self.project())
        self.assertEqual(self.project()["status"], "paused")
        self.assertIn("dispatch fuse", self.project()["fuse_reason"])
        self.assertEqual(self.events("L2"), [])

    def test_t06_three_consecutive_blocked_fuse(self):
        for name in ("a", "b", "c"):
            task = self.insert_task(name, verify_cmd="exit 1")
            done = self.run_task(task)
            self.assertEqual(done["status"], "blocked")
        proj = self.project()
        self.assertEqual(proj["consecutive_blocked"], 3)
        self.assertEqual(proj["blocked_total"], 3)
        self.assertEqual(proj["status"], "blocked")
        # A blocked project is excluded from the active set: no dispatch.
        active = self.db.execute(
            "SELECT count(*) FROM projects WHERE status='active'").fetchone()[0]
        self.assertEqual(active, 0)
        # A done task resets the consecutive streak but not the history.
        self.db.execute("UPDATE projects SET status='active',consecutive_blocked=0")
        task = self.insert_task("d", verify_cmd="true")
        done = self.run_task(task)
        self.assertEqual(done["status"], "done")
        proj = self.project()
        self.assertEqual(proj["consecutive_blocked"], 0)
        self.assertEqual(proj["blocked_total"], 3)

    def test_t07_replan_unblock_prioritises_pending(self):
        self.insert_task("waiting")
        blocked = self.insert_task("blocked-one", status="blocked", verify_cmd="exit 1")
        self.db.execute("UPDATE projects SET status='blocked',consecutive_blocked=3")
        self.assertEqual(mcp_server.resolve_blocked("blocked-one", "replan", "try again"), "replan")
        self.assertEqual(self.project()["status"], "active")
        self.assertTrue(any(r["stage"] == "unblock" for r in self.events()))
        with patch.object(llm.Clients, "call", return_value=self.queued_plan()) as call:
            self.assertFalse(self.plan())
            call.assert_not_called()
        task = self.db.execute("SELECT * FROM tasks WHERE id='waiting'").fetchone()
        self.assertEqual(self.run_task(task)["status"], "done")

    def test_retry_limit(self):
        self.insert_task("loop", status="blocked", verify_cmd="exit 1")
        self.assertEqual(mcp_server.resolve_blocked("loop", "retry", "1"), "retry")
        self.db.execute("UPDATE tasks SET status='blocked' WHERE id='loop'")
        self.assertEqual(mcp_server.resolve_blocked("loop", "retry", "2"), "retry")
        self.db.execute("UPDATE tasks SET status='blocked' WHERE id='loop'")
        self.assertIn("retry limit reached",
                      mcp_server.resolve_blocked("loop", "retry", "3"))
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='loop'").fetchone()[0],
            "blocked")
        self.assertEqual(mcp_server.resolve_blocked("loop", "replan", "change it"), "replan")


class ActivationTests(P0Base):
    def _second_repo(self):
        repo2 = self.state / f"repo-{len(list(self.state.glob('repo-*')))}"
        repo2.mkdir()
        runner.git(repo2, "init", "-q")
        runner.git(repo2, "config", "user.email", "test@localhost")
        runner.git(repo2, "config", "user.name", "P0")
        (repo2 / "GOAL.md").write_text("Second goal\n")
        runner.git(repo2, "add", "GOAL.md")
        runner.git(repo2, "commit", "-qm", "Initial commit")
        return repo2

    def test_t08_concurrent_activation_at_most_one(self):
        # Project 1 (from setUp) is active; park it first so the two new
        # projects race for the single active slot.
        self.db.execute("UPDATE projects SET status='paused'")
        repo2, repo3 = self._second_repo(), self._second_repo()
        barrier = threading.Barrier(2)
        results = {}

        def register(pid, cwd):
            barrier.wait(timeout=10)
            results[pid] = mcp_server.register_project(
                pid, f"p{pid}", str(cwd), "goal")

        t2 = threading.Thread(target=register, args=(2, repo2))
        t3 = threading.Thread(target=register, args=(3, repo3))
        t2.start()
        t3.start()
        t2.join(timeout=20)
        t3.join(timeout=20)
        self.assertEqual(sorted(results.values()), ["active", "queued"])
        active = self.db.execute(
            "SELECT count(*) FROM projects WHERE status='active'").fetchone()[0]
        self.assertEqual(active, 1)

    def test_t09_running_task_blocks_activation(self):
        self.db.execute("UPDATE projects SET status='paused'")
        self.insert_task("in-flight", status="running")
        repo2 = self._second_repo()
        self.assertEqual(
            mcp_server.register_project(2, "p2", str(repo2), "goal"), "queued")
        self.db.execute("UPDATE tasks SET status='done' WHERE id='in-flight'")
        self.assertEqual(mcp_server.control_pipeline("resume", 2), "resume")
        self.assertEqual(self.project(2)["status"], "active")


class BudgetTests(P0Base):
    def test_t10_l2_cap_exhausted_construction_still_runs(self):
        with patch.dict(llm.CFG, {"max_l2_cost_per_day": 0.0}):
            with self.assertRaisesRegex(llm.Failure, "^L2_BUDGET_EXCEEDED$"):
                self.plan()
            self.assertEqual(self.events("L2"), [])
            task = self.insert_task("build-me", verify_cmd="true")
            with patch.object(runner.Clients, "call", return_value=""):
                self.assertEqual(self.run_task(task)["status"], "done")
            self.assertEqual(self.events("L2"), [])

    def test_t11_cumulative_small_increments_trip_fuse(self):
        for i in range(9):
            self.add_spend(0.06)
            runner.progress_check(self.db)
            if i < 8:
                self.assertEqual(self.project()["status"], "active")
        self.assertEqual(self.project()["status"], "paused")
        self.assertIn("cost-progress fuse", self.project()["fuse_reason"])
        fuse = self.events("cost_fuse")
        self.assertEqual(len(fuse), 1)
        self.assertIn("0.54", fuse[0]["summary"])

    def test_t12_day_reset_and_restart_do_not_false_positive(self):
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
        self.db.execute(
            "INSERT INTO progress_watch(project_id,cost_baseline,settled_baseline,done_baseline,day)"
            " VALUES(1,0.40,0.40,0,?)", (yesterday,))
        self.add_spend(0.30)
        runner.progress_check(self.db)
        runner.progress_check(self.db)
        self.assertEqual(self.project()["status"], "active")

    def test_t13_orphan_reservation_reconciled(self):
        self.db.execute(
            "INSERT INTO events(project_id,stage,model,reserved_cost) VALUES(1,'L2','glm-5.3',0.05)")
        runner.reconcile_after_restart(self.db)
        row = self.db.execute(
            "SELECT summary,reserved_cost FROM events WHERE stage='L2'").fetchone()
        self.assertEqual(row["summary"], "reservation orphaned by restart (bound retained)")
        self.assertAlmostEqual(row["reserved_cost"], 0.05)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE summary IS NULL").fetchone()[0], 0)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 5.0, places=2)
        self.assertAlmostEqual(hard, 6.5, places=2)

    def test_t18_soft_hard_carryover_unchanged(self):
        self.add_spend(5.60, days_ago=1)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 4.40, places=2)
        self.assertAlmostEqual(hard, 5.90, places=2)

    def test_t18_no_deduction_when_under(self):
        self.add_spend(3.00, days_ago=1)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 5.00, places=2)
        self.assertAlmostEqual(hard, 6.50, places=2)

    def test_t18_overdraft_chain(self):
        self.add_spend(5.60, days_ago=2)
        self.add_spend(4.80, days_ago=1)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 4.60, places=2)
        self.assertAlmostEqual(hard, 6.10, places=2)


class EvidenceTests(P0Base):
    def test_t14_evidence_survives_rollback(self):
        task = self.insert_task(
            "failing",
            verify_cmd="python3 -c \"import sys; print('out-line'); print('err-line', file=sys.stderr); sys.exit(3)\"")
        done = self.run_task(task)
        self.assertEqual(done["status"], "blocked")
        self.assertEqual(done["last_error"], "TASK_ERROR: verify exit 3")
        ev = json.loads(done["last_evidence"])
        self.assertEqual(ev["stage"], "verify")
        self.assertEqual(ev["exit_code"], 3)
        self.assertFalse(ev["timeout"])
        self.assertIn("out-line", ev["stdout_tail"])
        self.assertIn("err-line", ev["stderr_tail"])
        self.assertEqual(ev["failing_subcommand"], "unknown")
        # The repo was rolled back by task(); the evidence is still readable.
        self.assertFalse(runner.changes(self.cwd))
        details = mcp_server.get_blocked_details(1)
        self.assertIn("verify exit 3", details)
        self.assertIn("out-line", details)
        self.assertIn("err-line", details)
        self.assertIn("exit_code: 3", details)

    def test_t15_invalid_schema_evidence_and_redaction(self):
        # Clearly fictional test value: "test" repeated, no entropy.
        # It is fake by construction (test fixture), not by length alone.
        secret = "sk-testtesttesttesttesttesttesttesttesttest"
        # P0-03 03C: a 1-task batch is now legitimate, so the schema error
        # is triggered with a 9-task batch (above the 1-8 contract) instead.
        tasks = [dict(title=f"t{i}", tier="normal", prompt="p",
                      allowed_files=[], verify_cmd="true") for i in range(9)]
        tasks[0]["prompt"] = f"api_key={secret}"
        raw = json.dumps(dict(direction="ON_TRACK", tasks=tasks))
        with patch.object(llm.Clients, "call", return_value=raw):
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
        row = self.db.execute(
            "SELECT model,summary FROM events WHERE stage='plan_schema_error'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["model"], "glm-5.3")
        self.assertIn("invalid task count", row["summary"].lower())
        self.assertIn("[redacted]", row["summary"])
        self.assertNotIn(secret, row["summary"])
        self.assertIn("attempt ", row["summary"])


class PersistenceTests(P0Base):
    def test_t16_restart_keeps_pause_fuse_and_counters(self):
        self.db.execute("""UPDATE projects SET status='paused',fuse_reason='output fuse: test',
          status_reason='output fuse: test',plan_no_output_streak=2,plan_attempts_today=3,
          consecutive_blocked=2,blocked_total=2 WHERE id=1""")
        self.db.execute("INSERT INTO progress_watch(project_id,cost_baseline,settled_baseline,"
                        "done_baseline,day) VALUES(1,0.40,0.40,0,date('now'))")
        self.db.close()
        self.db = db.connect()
        self.addCleanup(self.db.close)
        proj = self.project()
        self.assertEqual(proj["status"], "paused")
        self.assertEqual(proj["fuse_reason"], "output fuse: test")
        self.assertEqual(proj["plan_no_output_streak"], 2)
        self.assertEqual(proj["plan_attempts_today"], 3)
        self.assertEqual(proj["consecutive_blocked"], 2)
        self.assertEqual(proj["blocked_total"], 2)
        runner.reconcile_after_restart(self.db)
        proj = self.project()
        self.assertEqual(proj["status"], "paused")
        self.assertEqual(proj["fuse_reason"], "output fuse: test")
        self.assertEqual(proj["plan_no_output_streak"], 2)
        watch = self.db.execute("SELECT * FROM progress_watch WHERE project_id=1").fetchone()
        self.assertAlmostEqual(watch["cost_baseline"], 0.40)

    def test_t17_429_fallback_and_astra_gate(self):
        # 429 on Sol falls through to the opencode ladder (unchanged).
        calls = []

        def code(model, stage, dynamic, sandbox="read-only", go=False, direct=False):
            calls.append((model, stage, go))
            if model == runner.CFG["coder_default"]:
                raise llm.Failure("CODE_RATE_LIMITED")
            return ("diff --git a/x b/x\nnew file mode 100644\n--- /dev/null\n+++ b/x\n"
                    "@@ -0,0 +1 @@\n+x\n")

        client = llm.Clients(self.db, self.project())
        with patch.object(runner.Clients, "call", side_effect=code):
            # run_coder returns None by design; the diff is applied as a
            # side effect (the file it creates is the proof).
            self.assertIsNone(runner.run_coder(self.db, client, self.cwd, "mandate", ""))
        self.assertEqual((self.cwd / "x").read_text(), "x\n")
        self.assertTrue(any(go for _, _, go in calls))
        # opencode_code applies the patch but does not commit it; remove the
        # file so the next task starts from a clean checkout.
        (self.cwd / "x").unlink()
        # The arbiter (Astra) is not invoked when a retry succeeds.
        flag = self.state / "flag"
        task = self.insert_task("flaky", verify_cmd=f"test -f {flag}")

        def flaky_code(*args, **kwargs):
            flag.touch()
            return ""

        with (patch.object(runner, "unattended", return_value=True),
              patch.object(runner.Clients, "call", side_effect=flaky_code),
              patch.object(runner, "arbitrate") as arbiter):
            runner.task(self.db, self.project(), task)
            arbiter.assert_not_called()
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='flaky'").fetchone()[0], "done")


class DaemonTests(P0Base):
    def test_t19_watchdog_restarts_runner_single_instance(self):
        self.db.execute("UPDATE projects SET status='paused'")
        self.db.close()
        env = dict(os.environ, LOCAL_RUNNER_STATE=str(self.state))
        wd = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parent / "watchdog.py")],
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (wd.poll() is None and wd.send_signal(signal.SIGTERM),
                                 wd.wait(timeout=10)))
        runner_pid_file = self.state / "runner.pid"
        for _ in range(100):
            if runner_pid_file.exists():
                break
            time.sleep(0.1)
        self.assertTrue(runner_pid_file.exists(), "watchdog did not start a runner")
        first_pid = int(runner_pid_file.read_text())
        self.assertTrue(Path(f"/proc/{first_pid}").exists())
        os.kill(first_pid, signal.SIGKILL)
        for _ in range(150):
            time.sleep(0.1)
            if runner_pid_file.exists() and int(runner_pid_file.read_text()) != first_pid:
                break
        second_pid = int(runner_pid_file.read_text())
        self.assertNotEqual(second_pid, first_pid)
        self.assertTrue(Path(f"/proc/{second_pid}").exists())
        self.assertFalse(Path(f"/proc/{first_pid}").exists())
        # Still exactly one runner for THIS state directory, and the paused
        # project was not resumed. (Other daemons on the machine -- e.g.
        # the production service -- are not this test's runners; filter by
        # the LOCAL_RUNNER_STATE the test process was started with.)
        pids = []
        for p in Path("/proc").glob("[0-9]*"):
            try:
                cmdline = (p / "cmdline").read_bytes().split(b"\0")
                environ = (p / "environ").read_bytes().split(b"\0")
            except OSError:
                continue
            if not any(b"runner.py" in part for part in cmdline):
                continue
            if (f"LOCAL_RUNNER_STATE={self.state}").encode() in environ:
                pids.append(int(p.name))
        self.assertEqual(len(pids), 1)
        self.db = db.connect()
        self.assertEqual(self.project()["status"], "paused")
        self.assertEqual(self.events(), [])


class ReproTests(P0Base):
    def test_t20_project5_invalid_schema_loop_now_fuses(self):
        # Original failure mode: 70 L2 calls, 0 tasks, counter stuck at 0.
        with patch.object(llm.Clients, "call", return_value="{}") as call:
            for _ in range(2):
                with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                    self.plan()
            self.assertFalse(self.plan())
        self.assertEqual(call.call_count, 4)
        self.assertEqual(self.project()["status"], "paused")
        self.assertEqual(self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)
        self.assertEqual(self.project()["plan_attempts_today"], 2)

    def test_t20_project4_pending_starved_by_planning_now_builds_first(self):
        # Original failure mode: tasks_since_audit=6 forced plan() first and
        # the pending build-gate task was never dispatched.
        self.db.execute("UPDATE projects SET tasks_since_audit=6")
        self.insert_task("build-gate", verify_cmd="true")
        with patch.object(llm.Clients, "call", return_value=self.queued_plan()) as call:
            self.assertFalse(self.plan())
            call.assert_not_called()
        task = self.db.execute("SELECT * FROM tasks WHERE id='build-gate'").fetchone()
        self.assertEqual(self.run_task(task)["status"], "done")
        self.assertEqual(self.events("L2"), [])

    def test_attempt_cap_bounds_transport_failures(self):
        # R3 (GPT 2026-12-01): real transport failures refund the attempt,
        # max 3/day. So 6 transport failures consume only net 3 (gross 6,
        # refunds 3); the cap is reached at 9 gross attempts (net 6), and
        # the 10th plan dispatches nothing.
        with patch.object(llm.Clients, "call",
                          side_effect=llm.Failure("PLATFORM_ERROR")) as call:
            for _ in range(9):
                with self.assertRaisesRegex(llm.Failure, "^PLATFORM_ERROR$"):
                    self.plan()
            self.assertFalse(self.plan())
        # 9 attempts x 3 calls (planner + deepseek fallback + free-model
        # fallback) = 27; the 10th plan dispatches nothing.
        self.assertEqual(call.call_count, 27)
        self.assertEqual(self.project()["plan_attempts_today"], 9)
        self.assertEqual(self.project()["plan_refunds_today"], 3)
        self.assertEqual(len(self.events("plan_cap")), 1)


if __name__ == "__main__":
    unittest.main()
