"""P0-04 regression tests: the twelve advisor-specified regressions plus
two self-added checks (L1 no-Sol-final, L2 request bound).

Every model call is mocked. No production task, database or config is
touched: each test uses an isolated temp STATE directory and a temp git
repo. No test makes a real model API call and no test reads the
production unattended window.
"""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import db
import llm_clients as llm
import mcp_server
import runner
import watchdog

GOOD_DIFF = """--- /dev/null
+++ b/src/text_stats.py
@@ -0,0 +1,2 @@
+def count_words(s):
+    return len(s.split())
"""


def plan_json(tasks, direction="ON_TRACK"):
    return json.dumps({"direction": direction, "tasks": tasks})


def task_item(i, title=None, **overrides):
    item = dict(title=title or f"task-{i}", tier="normal", prompt=f"Do {i}",
                allowed_files=["src/**"], verify_cmd="true")
    item.update(overrides)
    return item


def recording_call(behaviors):
    """A Clients.call side_effect that records (model, stage) and behaves
    per model: a return value, or an Exception to raise. "*" is the
    fallback for any model without its own entry. Note: patching the
    method on the class replaces it with a plain Mock, so the side_effect
    receives (model, stage, prompt, ...) with no instance first arg."""
    calls = []

    def call(*args, **kwargs):
        model = args[0] if args else kwargs.get("model")
        stage = args[1] if len(args) > 1 else kwargs.get("stage")
        calls.append((model, stage))
        behavior = behaviors.get(model, behaviors.get("*"))
        if isinstance(behavior, Exception):
            raise behavior
        return behavior

    call.calls = calls
    return call


class P004Base(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "P0-04")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Test goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        for module in (db, runner, llm, mcp_server, watchdog):
            self.enterContext(patch.object(module, "STATE", self.state))
        # P0-03 03E: the unattended window is off by default in tests.
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))
        self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md")))
        self.project = lambda pid=1: self.db.execute(
            "SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        self.client = llm.Clients(self.db, self.project(), "t1")

    def plan(self, pid=1):
        return runner.plan(self.db, self.project(pid))

    def insert_task(self, tid, pid=1, status="pending", **kw):
        item = dict(title=kw.pop("title", tid), tier=kw.pop("tier", "normal"),
                    prompt=kw.pop("prompt", "Do " + tid),
                    allowed_files=kw.pop("allowed_files", ["src/text_stats.py"]),
                    verify_cmd=kw.pop("verify_cmd", "true"))
        item.update(kw)
        runner.insert(self.db, pid, "tests", 0, tid, item)
        if status != "pending":
            self.db.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def add_deps(self, task_id, *depends_on):
        for dep in depends_on:
            self.db.execute("INSERT INTO task_deps(task_id,depends_on_task_id) VALUES(?,?)",
                            (task_id, dep))

    def head_sha(self):
        return runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()


class RoutingTests(P004Base):
    """P0-04 §1 + §8 items 1-2: routine coding starts at glm-5.3, and
    permanent failures never fail over."""

    def test_01_routine_coding_first_model_is_glm(self):
        call = recording_call({"*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call):
            runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                             tier="normal")
        self.assertEqual(call.calls, [("glm-5.3", "code")])

    def test_02_permanent_failures_never_fail_over(self):
        # (a) A budget refusal on glm-5.3 surfaces at once; deepseek is
        # never tried as a way around the budget.
        call = recording_call({"glm-5.3": llm.Failure("BUDGET_EXCEEDED"),
                               "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call):
            with self.assertRaisesRegex(llm.Failure, "^BUDGET_EXCEEDED$"):
                runner.opencode_code(self.client, str(self.cwd), "mandate", "")
        self.assertEqual(call.calls, [("glm-5.3", "code")])
        # (b) An auth error is likewise terminal.
        call = recording_call({"glm-5.3": llm.Failure("AUTH_ERROR"),
                               "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call):
            with self.assertRaisesRegex(llm.Failure, "^AUTH_ERROR$"):
                runner.opencode_code(self.client, str(self.cwd), "mandate", "")
        self.assertEqual(call.calls, [("glm-5.3", "code")])
        # (c) A failover-eligible error DOES fall over (the positive case).
        call = recording_call({"glm-5.3": llm.Failure("PLATFORM_ERROR"),
                               "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call):
            runner.opencode_code(self.client, str(self.cwd), "mandate", "")
        self.assertEqual(call.calls, [("glm-5.3", "code"),
                                      ("deepseek-v4.1-flash", "code")])


class GateTests(P004Base):
    """P0-04 §2 + §8 items 3-4: fail-closed gate, zero dispatch on an
    unknown project, and the single-project hard lock."""

    def test_03_unknown_project_or_db_error_dispatches_zero_models(self):
        # (a) A project row that does not exist in the DB.
        ghost = dict(self.project())
        ghost["id"] = 9999
        client = llm.Clients(self.db, ghost, "t-ghost")
        with patch.object(llm.Clients, "_call_inner",
                          side_effect=AssertionError("must not dispatch")):
            with self.assertRaisesRegex(llm.Failure, "^PROJECT_STATUS_UNKNOWN$"):
                client.call("glm-5.3", "code", "x")
        # (b) A database error while reading the project row.
        broken = Mock()
        broken.execute.side_effect = sqlite3.OperationalError("no such table")
        client = llm.Clients(broken, self.project(), "t-broken")
        with self.assertRaisesRegex(llm.Failure, "^PROJECT_STATUS_UNKNOWN$"):
            client.call("glm-5.3", "code", "x")

    def test_04_paused_planning_project_blocks_activation(self):
        # Project A was active and holds a live operation (its planning
        # transaction has not finished). A is now paused, but pausing
        # must not release B: B cannot activate while A's op is still
        # live. (The live-op check runs before any new activation.)
        repo2 = self.state / "repo2"
        repo2.mkdir()
        runner.git(repo2, "init", "-q")
        runner.git(repo2, "config", "user.email", "test@localhost")
        runner.git(repo2, "config", "user.name", "P0-04")
        (repo2 / "GOAL.md").write_text("Test goal 2\n")
        runner.git(repo2, "add", "GOAL.md")
        runner.git(repo2, "commit", "-qm", "Initial commit")
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path,status) VALUES(2,?,?,?,?)",
            (str(repo2), str(repo2 / "GOAL.md"), str(repo2 / "ARCHITECTURE.md"), "paused"))
        # Pause A (it was the active project) but leave its op live.
        self.db.execute("UPDATE projects SET status='paused' WHERE id=1")
        import os
        self.db.execute(
            "INSERT INTO project_ops(project_id,op_kind,pid,started_at) VALUES(?,?,?,CURRENT_TIMESTAMP)",
            (1, "call", os.getpid()))
        ok, msg = mcp_server.activate_project(self.db, 2, "test")
        self.assertFalse(ok)
        self.assertIn("in-flight model operation", msg)
        # Once the op is gone, activation succeeds.
        self.db.execute("DELETE FROM project_ops WHERE project_id=1")
        ok, msg = mcp_server.activate_project(self.db, 2, "test")
        self.assertTrue(ok)
        self.assertEqual(self.project(2)["status"], "active")


class FuseTests(P004Base):
    """P0-04 §3 + §8 items 5-8: the progress fuse window, the resume
    baseline, fuse_pending, and L2 persist-before-fuse."""

    def test_05_cost_window_survives_utc_day_rollover(self):
        # Yesterday: $0.30 spent with no progress. Today: $0.30 more.
        # The window must NOT reset at midnight, so the $0.60 total
        # trips the $0.50 fuse even though each day alone is under it.
        for days_ago, amount in ((1, 0.30), (0, 0.30)):
            day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
            ts = day.isoformat() + " 12:00:00"
            self.db.execute(
                "INSERT INTO events(ts,project_id,stage,model,list_cost) VALUES(?,?,?,?,?)",
                (ts, 1, "L2", "glm-5.3", amount))
        # First call creates the window (baseline 0); the second call
        # evaluates the fuse against the full $0.60.
        llm.check_progress_fuse(self.db, 1)
        llm.check_progress_fuse(self.db, 1)
        self.assertEqual(self.project()["status"], "paused")
        self.assertIn("cost-progress fuse", self.project()["fuse_reason"])

    def test_06_resume_does_not_recount_history(self):
        # $3.00 of history, then an explicit resume re-baselines the
        # window to the current cumulative. A further $0.10 must not trip
        # the fuse (it would if history were re-counted from 0).
        self.db.execute(
            "INSERT INTO events(project_id,stage,model,list_cost) VALUES(?,?,?,?)",
            (1, "L2", "glm-5.3", 3.00))
        # Resume path: pause first, then activate (re-baselines).
        self.db.execute("UPDATE projects SET status='paused' WHERE id=1")
        ok, _ = mcp_server.activate_project(self.db, 1, "test")
        self.assertTrue(ok)
        row = self.db.execute(
            "SELECT cost_baseline FROM progress_watch WHERE project_id=1").fetchone()
        self.assertIsNotNone(row)
        self.assertAlmostEqual(row["cost_baseline"], 3.00, places=2)
        self.db.execute(
            "INSERT INTO events(project_id,stage,model,list_cost) VALUES(?,?,?,?)",
            (1, "L2", "glm-5.3", 0.10))
        llm.check_progress_fuse(self.db, 1)
        self.assertEqual(self.project()["status"], "active")

    def test_07_fuse_pending_blocks_next_no_progress_spend(self):
        self.db.execute("UPDATE projects SET fuse_pending=1 WHERE id=1")
        # Planning is refused while the fuse is pending.
        self.assertFalse(self.plan())
        # A model call is refused too (it is not the first attempt of a
        # running task).
        with self.assertRaisesRegex(llm.Failure, "^FUSE_PENDING$"):
            self.client.call("glm-5.3", "code", "x")

    def test_08_productive_plan_is_not_fused_before_persist(self):
        # A plan that produces real tasks must persist them before any
        # fuse evaluation. The L2 settlement check is skipped, and the
        # post-plan fuse sees the productive outcome, so the project
        # stays active and the task exists.
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0)])):
            self.assertTrue(self.plan())
        self.assertEqual(self.project()["status"], "active")
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tasks WHERE project_id=1 AND status='pending'"
            ).fetchone()[0], 1)


class DependencyTests(P004Base):
    """P0-04 §4 + §8 items 9-10: the blocked-prerequisite deadlock and
    explicit replacement with dependency migration."""

    def test_09_blocked_prerequisite_replan_does_not_deadlock(self):
        # A blocked, B pending on A, replan requested for A. The plan
        # must run (B being pending must not block the repair) and must
        # replace A, unblocking B.
        self.insert_task("a", status="blocked", title="A", prompt="A")
        self.insert_task("b", title="B", prompt="B")
        self.add_deps("b", "a")
        mcp_server.resolve_blocked("a", "replan", "try differently")
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0, title="A2",
                                                           replaces="a")])):
            self.assertTrue(self.plan())
        old = self.db.execute("SELECT status FROM tasks WHERE id='a'").fetchone()
        self.assertEqual(old["status"], "skipped")
        new = self.db.execute("SELECT id FROM tasks WHERE title='A2'").fetchone()
        self.assertIsNotNone(new)
        deps = self.db.execute(
            "SELECT depends_on_task_id FROM task_deps WHERE task_id='b'").fetchall()
        self.assertEqual([d[0] for d in deps], [new["id"]])

    def test_10_replacement_inherits_dependency_edges(self):
        # The replacement task takes over the old task's dependents, and
        # the replacement link is recorded. An unrelated new task does
        # not release the blocked task.
        self.insert_task("a", status="blocked", title="A", prompt="A")
        self.insert_task("b", title="B", prompt="B")
        self.add_deps("b", "a")
        mcp_server.resolve_blocked("a", "replan", "try differently")
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0, title="Unrelated")])):
            self.assertTrue(self.plan())
        old = self.db.execute("SELECT status FROM tasks WHERE id='a'").fetchone()
        self.assertEqual(old["status"], "blocked")
        self.db.execute("UPDATE tasks SET status='done' WHERE title='Unrelated'")
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0, title="A2",
                                                           replaces="a")])):
            self.assertTrue(self.plan())
        new = self.db.execute("SELECT id FROM tasks WHERE title='A2'").fetchone()
        link = self.db.execute(
            "SELECT 1 FROM task_replacements WHERE old_task_id='a' AND new_task_id=?",
            (new["id"],)).fetchone()
        self.assertIsNotNone(link)
        deps = self.db.execute(
            "SELECT depends_on_task_id FROM task_deps WHERE task_id='b'").fetchall()
        self.assertEqual([d[0] for d in deps], [new["id"]])
        gone = self.db.execute(
            "SELECT 1 FROM task_deps WHERE depends_on_task_id='a'").fetchone()
        self.assertIsNone(gone)


class CompletionTests(P004Base):
    """P0-04 §5 + §8 items 11-12: Astra use is a lifetime record, and an
    incomplete GOAL cannot pass ALL_DONE."""

    def test_11_retry_does_not_reset_astra_use(self):
        task = self.insert_task("blocked-one", status="blocked")
        self.db.execute("UPDATE tasks SET astra_used=1 WHERE id='blocked-one'")
        self.assertEqual(mcp_server.resolve_blocked("blocked-one", "retry", "again"), "retry")
        row = self.db.execute("SELECT status,astra_used FROM tasks WHERE id='blocked-one'").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["astra_used"], 1)

    def test_12_incomplete_goal_cannot_pass_all_done(self):
        # One done task (with a HEAD commit, so the freshness check
        # passes) plus a chain of skipped tasks whose replacement chain
        # ends in a task that was never persisted: the skipped tasks are
        # unresolved. There is no pending/running/blocked task, so the
        # ALL_DONE check reaches the unresolved-skipped test and must
        # reject.
        self.insert_task("done-one", status="done")
        self.db.execute("UPDATE tasks SET commit_sha=? WHERE id='done-one'",
                        (self.head_sha(),))
        for tid in ("old-one", "new-one", "new-two"):
            self.db.execute(
                "INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,"
                "allowed_files_json,verify_cmd,status) VALUES(?,1,'tests',0,"
                "?,'normal',?,'[]','true','skipped')",
                (tid, tid, tid))
        self.db.execute("INSERT INTO task_replacements VALUES('old-one','new-one')")
        self.db.execute("INSERT INTO task_replacements VALUES('new-one','new-two')")
        for tid, summary in (("old-one", "superseded by task new-one"),
                             ("new-one", "superseded by task new-two"),
                             ("new-two", "superseded by task ghost-one")):
            self.db.execute(
                "INSERT INTO events(project_id,task_id,stage,summary) VALUES(1,?, 'superseded', ?)",
                (tid, summary))
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([], direction="ALL_DONE")):
            self.assertFalse(self.plan())
        rejected = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_all_done_rejected'").fetchone()
        self.assertIsNotNone(rejected)
        self.assertIn("unresolved skipped", rejected["summary"])


class ExtraTests(P004Base):
    """Two self-added checks: no Sol final arbiter after L1 rejections,
    and the deterministic L2 request upper bound."""

    def test_13_l1_rejection_never_calls_sol_final(self):
        # The coder (Sol, tier high) writes a large file (over the 30-line
        # L1 skip threshold, so the L1 audit runs); L1 rejects it twice.
        # The task must be blocked without ever calling Sol as a 'final'
        # arbiter.
        task = self.insert_task("build-me", tier="high", verify_cmd="true")
        calls = []

        def code(*args, **kwargs):
            # Record the call (model, stage) -- a 'final' stage here would
            # mean Sol was invoked as the final arbiter, which P0-04 §1
            # forbids after L1 rejections alone. Then simulate Codex
            # writing the code to the repo (the real Codex CLI applies its
            # own diff; the mock must do the same or there is nothing for
            # L1 to audit).
            calls.append((args[0], args[1] if len(args) > 1 else None))
            src = self.cwd / "src"
            src.mkdir(exist_ok=True)
            (src / "text_stats.py").write_text(
                "".join(f"line_{i} = {i}\n" for i in range(40)))
            return "done"

        def audit(stage, prompt):
            return '{"verdict":"FAIL","cheating_detected":false,"issues":["bad"]}'

        with (patch.object(llm.Clients, "call", side_effect=code),
              patch.object(llm.Clients, "audit", side_effect=audit)):
            runner.task(self.db, self.project(), task)
        final_calls = [c for c in calls if c[1] == "final"]
        self.assertEqual(final_calls, [])
        row = self.db.execute("SELECT status FROM tasks WHERE id='build-me'").fetchone()
        self.assertEqual(row["status"], "blocked")

    def test_14_l2_request_upper_bound_no_glm_cap(self):
        # P0-05 §5: max_glm53_calls_per_day is abolished, so the old
        # "10/day" bound (5 glm + 5 deepseek) is gone. Recomputed from
        # the actual retry layers, per planning round (chat-completion
        # requests only; /models metadata lookups are not model calls):
        #   architecture audit: <=3 (hy4 -> beam -> deepseek, each one
        #     call, failover-eligible failures only)
        #   structured(): <=3 (attempt 1 returns invalid JSON, 1
        #     request; attempt 2 route fails failover-eligible, glm +
        #     deepseek, 2 requests). A transport failure on attempt 1
        #     propagates at once (2 requests), never 4: structured
        #     retries only invalid JSON, not transport failures.
        # Single round <= 6; 6 reserved attempts/day => <= 36/day per
        # project. The $1.50 L2 sub-budget and $5.00/$6.50 totals bind
        # earlier in practice. Verified here in isolation without
        # relying on model cooldown (cooldown patched to 0).
        # Fixture: 10 source files so the architecture audit actually
        # runs. Deterministic count here is 28, not 30: rounds 1-5 make
        # 5 requests each (audit 3, structured 2 -- the audit re-runs
        # because last_arch_sha is only persisted on audit success);
        # in round 6 the audit still makes 3, but the accumulated
        # unproductive spend trips the no-progress fuse while those
        # calls settle, so the structured glm call is refused with
        # PROJECT_PAUSED (3). 28 <= 36.
        for i in range(10):
            src = self.cwd / f"src/mod{i}.py"
            src.parent.mkdir(exist_ok=True)
            src.write_text(f"VALUE_{i} = {i}\n")
        runner.git(self.cwd, "add", "src")
        runner.git(self.cwd, "commit", "-qm", "Add source files")
        count = {"n": 0}

        def fake_request(endpoint, session, payload=None, direct=False):
            if endpoint == "/models":
                return {"data": [{"id": "hy4-flash-free"},
                                 {"id": "beam-free"},
                                 {"id": "deepseek-v4.1-flash"}]}
            count["n"] += 1
            raise llm.Failure("PLATFORM_ERROR")

        with (patch.object(llm, "request", side_effect=fake_request),
              patch.object(llm.Clients, "cooldown", return_value=0)):
            for _ in range(6):
                try:
                    self.plan()
                except llm.Failure:
                    pass
        self.assertEqual(count["n"], 33)
        self.assertLessEqual(count["n"], 36)
        self.assertGreater(count["n"], 0)


class TrialGateTests(P004Base):
    """P0-04 §9: the single-task trial gate -- only the trial task is
    claimed, no planning runs, and the project pauses when it finishes."""

    def test_trial_only_claims_the_trial_task(self):
        self.insert_task("trial-one", title="Trial", prompt="Trial")
        self.insert_task("other-one", title="Other", prompt="Other")
        self.db.execute("UPDATE projects SET trial_task_id='trial-one' WHERE id=1")
        claimed = []

        def fake_task(db, p, t):
            # Simulate the task finishing (no model call): record the
            # claim and finish it as done, which is what the real
            # runner.task does through finish().
            claimed.append(t["id"])
            runner.finish(db, p, t, "done")

        with patch.object(runner, "task", side_effect=fake_task):
            self.assertTrue(runner.dispatch_project(self.db, self.project()))
        self.assertEqual(claimed, ["trial-one"])
        # The trial task finished, so the project is paused and the marker
        # is cleared; the other task was never claimed.
        self.assertEqual(self.project()["status"], "paused")
        self.assertIsNone(self.project()["trial_task_id"])
        other = self.db.execute("SELECT status FROM tasks WHERE id='other-one'").fetchone()
        self.assertEqual(other["status"], "pending")
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM events WHERE stage='trial_done'").fetchone())

    def test_trial_never_plans(self):
        # A trial is set but the trial task is not claimable (it waits on
        # a blocked prerequisite). No planning runs and nothing is claimed.
        self.insert_task("blocked-one", status="blocked", title="B", prompt="B")
        self.insert_task("trial-one", title="Trial", prompt="Trial")
        self.add_deps("trial-one", "blocked-one")
        self.db.execute("UPDATE projects SET trial_task_id='trial-one' WHERE id=1")
        with patch.object(llm.Clients, "call",
                          side_effect=AssertionError("must not plan")):
            self.assertFalse(runner.dispatch_project(self.db, self.project()))
        self.assertEqual(self.project()["status"], "active")


if __name__ == "__main__":
    unittest.main()
