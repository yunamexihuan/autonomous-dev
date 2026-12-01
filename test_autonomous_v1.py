"""AUTONOMOUS-V1 regression tests (offline, mock provider, mock CI).

Covers the 11 required scenarios plus the supporting invariants:
- repeated wake does not re-execute; a done project costs zero model calls
- process interruption resumes from persisted state
- commit landed but DB not updated (orphan commit auto-recovery)
- remote acceptance started but local process died
- Reviewer feedback not yet processed
- budget recovery auto-continues; manual pause does not; fuse is not
  revived by a day-cut alone
- autonomous_mode does not expand Astra permissions
- 407 on the planning path blocks at once, no failover
- old and new entries never dispatch at once (shared runner.lock)

Every model call is mocked (llm.request is stubbed). No production
task, database or config is touched: each test uses an isolated temp
STATE directory and a temp git repo. No test makes a real model API
call, starts ssk, or redeems a Codex card.
"""
import fcntl
import json
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import ci
import db
import llm_clients as llm
import runner

GOOD_DIFF = """--- /dev/null
+++ b/src/text_stats.py
@@ -0,0 +1,2 @@
+def count_words(s):
+    return len(s.split())
"""

REVIEW_ACCEPT = {
    "current_action": "review task",
    "deliverable": "src/text_stats.py",
    "evidence": "verify exit 0",
    "open_issues": {"must_fix": [], "acceptable": ["docstring missing"],
                    "not_worth": ["micro-opt"]},
    "continue": False,
    "next_goal": "",
    "acceptance_basis": "Goal clause 1 met: word count works; verify exit 0 on the commit",
}

REVIEW_CONTINUE = {
    "current_action": "review task",
    "deliverable": "src/text_stats.py",
    "evidence": "verify exit 0",
    "open_issues": {"must_fix": [], "acceptable": ["docstring missing"],
                    "not_worth": ["micro-opt"]},
    "continue": True,
    "next_goal": "Add word-count edge-case handling for empty input",
    "acceptance_basis": "",
}


def http_error(code):
    return urllib.error.HTTPError(
        "https://opencode.ai/inference/go/openai/v1/chat/completions",
        code, "Proxy Authentication Required" if code == 407 else "Too Many Requests",
        hdrs=None, fp=None)


def ok_chat(content="ok"):
    return {"_http_status": 200,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "opencode": {"list_cost": 0.01, "allowance": 0}},
            "choices": [{"message": {"content": content}}]}


def code_diff(n):
    return ("--- /dev/null\n"
            f"+++ b/src/gen_{n}.py\n"
            "@@ -0,0 +1,2 @@\n"
            f"+def gen_{n}():\n"
            f"+    return {n}\n")


class V1Base(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "AUTONOMOUS-V1")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Test goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        self.head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        for module in (db, runner, llm, ci):
            self.enterContext(patch.object(module, "STATE", self.state))
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None,
                                                  "once_min_remaining_seconds": 0,
                                                  "allow_mock_ci": True,
                                                  # The V1/V1.1/V1.2 suites exercise the mock
                                                  # provider; pin it here so they never depend
                                                  # on the production config's ci_provider
                                                  # (which the SSK trial sets to ssk).
                                                  "ci_provider": "mock",
                                                  # V1.2 §2.2: point the free-model pool at a
                                                  # path that never exists, so these tests
                                                  # exercise the config list deterministically
                                                  # and never touch the production pool file.
                                                  "free_model_pool_file": str(
                                                      self.state / "no-such-pool.json")}))
        self.db = db.connect()
        self.addCleanup(self.db.close)
        self.calls = []
        self.code_n = [0]
        self.review_json = REVIEW_ACCEPT
        # Sol must never be invoked for real: cool it down so escalated
        # retries fall back to the mocked OpenCode path.
        self.db.execute(
            "INSERT OR REPLACE INTO model_health VALUES(?,?,?,0,'',CURRENT_TIMESTAMP)",
            (runner.CFG["coder_default"], time.time() + 3600, 1))
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md")))
        self.project = self.db.execute(
            "SELECT * FROM projects WHERE id=1").fetchone()

    def refresh_project(self):
        self.project = self.db.execute(
            "SELECT * FROM projects WHERE id=1").fetchone()
        return self.project

    def set_autonomous(self):
        self.db.execute("UPDATE projects SET autonomous_mode=1 WHERE id=1")
        self.refresh_project()

    def add_task(self, tid="t1", title="task", verify_cmd="true", tier="normal",
                 batch="b1", status=None):
        runner.insert(self.db, 1, batch, 0, tid, dict(
            title=title, tier=tier, prompt="Do " + title,
            allowed_files=["src/**"], verify_cmd=verify_cmd))
        if status:
            self.db.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def fake_request(self, endpoint, session, payload=None, direct=False):
        if endpoint == "/models":
            self.calls.append(("/models", None))
            return {"data": [{"id": "hy4-flash-free"}, {"id": "beam-free"},
                             {"id": "deepseek-v4.1-flash"}]}
        model = payload["model"] if payload else None
        content = payload["messages"][-1]["content"] if payload else ""
        self.calls.append(("/chat/completions", model))
        if "You are an independent reviewer" in content:
            return ok_chat(json.dumps(self.review_json))
        if "Audit direction and plan" in content:
            return ok_chat(json.dumps({"direction": "ALL_DONE", "tasks": []}))
        if "Audit diff, JSON verdict" in content:
            return ok_chat(json.dumps({"verdict": "PASS", "cheating_detected": False,
                                       "issues": []}))
        if "Refresh architecture" in content:
            return ok_chat("Architecture summary.")
        n = self.code_n[0]
        self.code_n[0] += 1
        return ok_chat("```diff\n" + code_diff(n) + "\n```")

    def git_log_count(self):
        return int(runner.git(self.cwd, "rev-list", "--count", "HEAD").decode().strip())

    def events(self, task_id=None, stage=None):
        sql = "SELECT * FROM events WHERE project_id=1"
        args = []
        if task_id:
            sql += " AND task_id=?"
            args.append(task_id)
        if stage:
            sql += " AND stage=?"
            args.append(stage)
        return self.db.execute(sql, args).fetchall()


class OnceTests(V1Base):
    def test_done_project_zero_model_calls(self):
        # Scenario 11: a finished project costs zero model calls on
        # later wakes.
        self.db.execute("UPDATE projects SET status='done' WHERE id=1")
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertFalse(runner.run_once(max_seconds=30))
        self.assertEqual(self.calls, [])

    def test_full_cycle_idempotent(self):
        # Scenarios 1 + 4 + 11: one wake runs the task, triggers CI and
        # polls it to done, then plans ALL_DONE; later wakes do nothing
        # and make zero model calls; exactly one CI run exists.
        self.set_autonomous()
        self.add_task("t1", "Add word count")
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.run_once(max_seconds=60))
            self.assertEqual(len(self.calls), 3)  # code + review + L2 ALL_DONE
            self.assertFalse(runner.run_once(max_seconds=30))
            self.assertEqual(len(self.calls), 3)
            self.assertFalse(runner.run_once(max_seconds=30))
            self.assertEqual(len(self.calls), 3)
        task = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["ci_status"], "success")
        self.assertEqual(self.refresh_project()["status"], "done")
        self.assertEqual(self.refresh_project()["phase"], "done")
        self.assertEqual(len(list((self.state / "ci-runs").glob("*.json"))), 1)
        self.assertEqual(self.git_log_count(), 3)  # initial + task + arch
        self.assertEqual(len(self.events("t1", "ci_accepted")), 1)

    def test_once_refuses_when_time_insufficient(self):
        # A cycle whose remaining time is below once_min_remaining_seconds
        # never starts a long unit: no dispatch, no model call.
        self.add_task("t1", "Add word count")
        with patch.dict(runner.CFG, {"once_min_remaining_seconds": 300}):
            with patch.object(llm, "request", side_effect=self.fake_request):
                self.assertFalse(runner.run_once(max_seconds=60))
        self.assertEqual(self.calls, [])
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0],
            "pending")

    def test_once_lock_prevents_double_dispatch(self):
        # Old and new entries share runner.lock: a held lock means the
        # cycle exits with no work and no model call.
        self.add_task("t1", "Add word count")
        lock = (self.state / "runner.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with patch.object(llm, "request", side_effect=self.fake_request):
                self.assertFalse(runner.run_once(max_seconds=30))
            self.assertEqual(self.calls, [])
            self.assertEqual(
                self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0],
                "pending")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()


class InterruptionTests(V1Base):
    def test_interruption_resumes_from_persisted_state(self):
        # A crash mid-task (running row + dirty tree) rolls back to
        # pending; the next wake rebuilds the work exactly once.
        task = self.add_task("t1", "Add word count")
        self.db.execute("UPDATE tasks SET status='running' WHERE id='t1'")
        (self.cwd / "src").mkdir(exist_ok=True)
        (self.cwd / "src" / "scratch.py").write_text("x = 1\n")
        runner.reconcile_after_restart(self.db)
        row = self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertFalse((self.cwd / "src" / "scratch.py").exists())
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.run_once(max_seconds=60))
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0],
            "done")
        # The interrupted work was rebuilt exactly once: one task commit.
        subjects = runner.git(self.cwd, "log", "--format=%s").decode().splitlines()
        self.assertEqual([s for s in subjects if s.startswith("[t1]")], ["[t1] Add word count"])

    def test_orphan_commit_recovered(self):
        # Commit landed but finish() never ran: reconcile auto-verifies
        # (files in scope + verify passes) and recovers the task as done.
        task = self.add_task("t1", "Add word count")
        self.db.execute("UPDATE tasks SET status='running', base_sha=? WHERE id='t1'",
                        (self.head,))
        (self.cwd / "src").mkdir(exist_ok=True)
        (self.cwd / "src" / "text_stats.py").write_text(
            "def count_words(s):\n    return len(s.split())\n")
        runner.git(self.cwd, "add", "src/text_stats.py")
        runner.git(self.cwd, "commit", "-qm", "[t1] Add word count")
        orphan_sha = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        runner.reconcile_after_restart(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["commit_sha"], orphan_sha)
        self.assertEqual(len(self.events("t1", "orphan_recovered")), 1)
        ev = json.loads(row["last_evidence"])
        self.assertEqual(ev["stage"], "orphan_recovery")
        # A second reconcile is a no-op: the recovery is not repeated.
        runner.reconcile_after_restart(self.db)
        row2 = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row2["status"], "done")
        self.assertEqual(row2["commit_sha"], orphan_sha)

    def test_orphan_commit_blocked_when_verify_fails(self):
        # The same orphan, but verify fails: the task is blocked with
        # structured evidence, never silently re-run.
        task = self.add_task("t1", "Add word count", verify_cmd="false")
        self.db.execute("UPDATE tasks SET status='running', base_sha=? WHERE id='t1'",
                        (self.head,))
        (self.cwd / "src").mkdir(exist_ok=True)
        (self.cwd / "src" / "text_stats.py").write_text(
            "def count_words(s):\n    return len(s.split())\n")
        runner.git(self.cwd, "add", "src/text_stats.py")
        runner.git(self.cwd, "commit", "-qm", "[t1] Add word count")
        runner.reconcile_after_restart(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "blocked")
        err = json.loads(row["last_error"])
        self.assertIn("orphan_commits", err)
        self.assertEqual(len(self.events("t1", "orphan_commit")), 1)

    def test_ci_started_then_process_dies(self):
        # Trigger acceptance, then the local process "dies" (fresh DB
        # connection, no poll yet). The next wake polls the persisted
        # run identity and finishes the task.
        self.set_autonomous()
        task = self.add_task("t1", "Add word count")
        self.db.execute("UPDATE tasks SET status='running', base_sha=? WHERE id='t1'",
                        (self.head,))
        (self.cwd / "src").mkdir(exist_ok=True)
        (self.cwd / "src" / "text_stats.py").write_text(
            "def count_words(s):\n    return len(s.split())\n")
        runner.git(self.cwd, "add", "src/text_stats.py")
        runner.git(self.cwd, "commit", "-qm", "[t1] Add word count")
        sha = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        run_id = runner.trigger_acceptance(self.db, self.project, task, sha)
        self.db.execute("UPDATE tasks SET status='waiting_ci' WHERE id='t1'")
        self.db.close()
        # Fresh process: new connection over the same temp STATE.
        self.db = db.connect()
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["ci_run_id"], run_id)
        self.assertEqual(row["status"], "waiting_ci")
        runner.poll_acceptance(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ci_status"], "success")
        self.assertEqual(row["commit_sha"], sha)
        ev = json.loads(row["last_evidence"])
        self.assertEqual(ev["stage"], "ci_acceptance")
        self.assertEqual(len(self.events("t1", "ci_accepted")), 1)

    def test_ci_not_retriggered(self):
        self.set_autonomous()
        task = self.add_task("t1", "Add word count")
        first = runner.trigger_acceptance(self.db, self.project, task, self.head)
        second = runner.trigger_acceptance(self.db, self.project, task, self.head)
        self.assertEqual(first, second)
        self.assertEqual(len(list((self.state / "ci-runs").glob("*.json"))), 1)


class CheckpointTests(V1Base):
    def test_base_sha_and_success_evidence(self):
        # Non-autonomous immediate-done path: base_sha is persisted
        # before any model call, and success evidence (not only failure
        # evidence) lands in the DB with the commit.
        task = self.add_task("t1", "Add word count")
        with patch.object(llm, "request", side_effect=self.fake_request):
            runner.task(self.db, self.project, task)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["base_sha"], self.head)
        self.assertEqual(row["commit_sha"], runner.git(
            self.cwd, "rev-parse", "HEAD").decode().strip())
        ev = json.loads(row["last_evidence"])
        self.assertEqual(ev["stage"], "acceptance")
        self.assertEqual(ev["exit_code"], 0)
        self.assertEqual(ev["commit_sha"], row["commit_sha"])
        self.assertEqual(len(self.events("t1", "commit_intent")), 1)

    def test_no_empty_commit_when_coder_makes_no_change(self):
        # V1.3 trial §3: if the coder's diff applies but produces no
        # net change (the fix is already in HEAD, as in the D2 trial
        # re-dispatch), no empty construction commit is created.
        # Acceptance runs against the existing HEAD instead, and the
        # no-op is not counted as a fresh result.
        self.set_autonomous()
        (self.cwd / "src").mkdir(exist_ok=True)
        (self.cwd / "src" / "text_stats.py").write_text(
            "def count_words(s):\n    return len(s.split())\n")
        runner.git(self.cwd, "add", "src/text_stats.py")
        runner.git(self.cwd, "commit", "-qm", "[t1] Add word count")
        head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        task = self.add_task("t1", "Add word count")
        noop = ("--- a/src/text_stats.py\n+++ b/src/text_stats.py\n"
                "@@ -1,2 +1,2 @@\n def count_words(s):\n"
                "-    return len(s.split())\n+    return len(s.split())\n")

        def fake_noop(endpoint, session, payload=None, direct=False):
            content = (payload["messages"][-1]["content"]
                       if payload else "")
            markers = ("You are an independent reviewer",
                       "Audit diff, JSON verdict",
                       "Audit direction and plan", "Refresh architecture")
            if endpoint == "/chat/completions" and not any(
                    m in content for m in markers):
                return ok_chat("```diff\n" + noop + "\n```")
            return self.fake_request(endpoint, session, payload, direct)

        with patch.object(llm, "request", side_effect=fake_noop):
            runner.task(self.db, self.project, task)
        # No new commit: HEAD is unchanged.
        self.assertEqual(
            runner.git(self.cwd, "rev-parse", "HEAD").decode().strip(), head)
        self.assertEqual(self.git_log_count(), 2)
        self.assertEqual(len(self.events("t1", "no_empty_commit")), 1)
        self.assertEqual(len(self.events("t1", "commit_intent")), 0)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "waiting_ci")
        self.assertEqual(row["commit_sha"], head)


class ReviewerTests(V1Base):
    def _done_task(self, tid="t1"):
        self.add_task(tid, "Add word count", status="done")
        self.db.execute("UPDATE tasks SET commit_sha=? WHERE id=?", (self.head, tid))
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def test_reviewer_feedback_persisted(self):
        # A continue verdict is persisted with its versions, converted
        # into a replan event, and survives a process restart: the
        # resume brief of a fresh process carries the next_goal.
        self.set_autonomous()
        self.review_json = REVIEW_CONTINUE
        task = self._done_task()
        client = llm.Clients(self.db, self.project, "t1")
        with patch.object(llm, "request", side_effect=self.fake_request):
            result = runner.reviewer(self.db, self.project, task, client,
                                     {"stage": "acceptance", "exit_code": 0}, "")
        self.assertTrue(result["continue"])
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["review_count"], 1)
        verdict = json.loads(row["last_verdict_json"])
        self.assertEqual(verdict["next_goal"], REVIEW_CONTINUE["next_goal"])
        self.assertEqual(verdict["commit_sha"], self.head)
        self.assertTrue(verdict["goal_sha"])
        self.assertTrue(any("Add word-count edge-case" in (e["summary"] or "")
                            for e in self.events("t1", "replan")))
        self.db.close()
        self.db = db.connect()
        brief = runner.resume_brief(self.db, 1)
        self.assertIn("Add word-count edge-case", brief)

    def test_reviewer_per_task_cap(self):
        self.set_autonomous()
        task = self._done_task()
        self.db.execute("UPDATE tasks SET review_count=2 WHERE id='t1'")
        task = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        client = llm.Clients(self.db, self.project, "t1")
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertIsNone(runner.reviewer(self.db, self.project, task, client, {}, ""))
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.events("t1", "review_skipped")), 1)

    def test_reviewer_paid_cap_blocks_glm(self):
        # Free models all 429, and today's paid review spend is already
        # $0.60: no glm-5.3 escalation, review skipped.
        self.set_autonomous()
        task = self._done_task()
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,model,list_cost,summary)"
            " VALUES(1,'t1','review','glm-5.3',0.6,'paid review')")
        # The $0.60 is already accounted for: baseline the progress
        # window on it, so the deterministic cost fuse does not mistake
        # the fixture for spend-without-progress.
        self.db.execute(
            "INSERT INTO progress_watch(project_id,cost_baseline,settled_baseline,"
            "done_baseline,productive_baseline,day) VALUES(1,0.6,0.6,1,0,date('now'))")

        def fail_free(endpoint, session, payload=None, direct=False):
            if endpoint == "/models":
                return {"data": [{"id": "hy4-flash-free"}, {"id": "beam-free"},
                                 {"id": "deepseek-v4.1-flash"}]}
            model = payload["model"] if payload else None
            self.calls.append(("/chat/completions", model))
            if model == "glm-5.3":
                return ok_chat(json.dumps(REVIEW_ACCEPT))
            raise http_error(429)

        client = llm.Clients(self.db, self.project, "t1")
        with patch.object(llm, "request", side_effect=fail_free):
            self.assertIsNone(runner.reviewer(self.db, self.project, task, client, {}, ""))
        self.assertNotIn("glm-5.3", [m for _, m in self.calls])
        self.assertEqual(len(self.events("t1", "review_skipped")), 1)

    def test_reviewer_glm_escalation_when_free_models_fail(self):
        # Free models all 429, paid cap not reached: glm-5.3 is tried
        # once, and its verdict is persisted.
        self.set_autonomous()
        task = self._done_task()

        def fail_free(endpoint, session, payload=None, direct=False):
            if endpoint == "/models":
                return {"data": [{"id": "hy4-flash-free"}, {"id": "beam-free"},
                                 {"id": "deepseek-v4.1-flash"}]}
            model = payload["model"] if payload else None
            self.calls.append(("/chat/completions", model))
            if model == "glm-5.3":
                return ok_chat(json.dumps(REVIEW_ACCEPT))
            raise http_error(429)

        client = llm.Clients(self.db, self.project, "t1")
        with patch.object(llm, "request", side_effect=fail_free):
            result = runner.reviewer(self.db, self.project, task, client, {}, "")
        self.assertFalse(result["continue"])
        self.assertIn("glm-5.3", [m for _, m in self.calls])
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["review_count"], 1)
        self.assertIn("acceptance_basis", row["last_verdict_json"])


class ResumeTests(V1Base):
    def _paused_budget(self):
        self.set_autonomous()
        reason = ("task dispatch fuse: task t1 failed to dispatch 3 consecutive "
                  "times: Failure: BUDGET_EXCEEDED")
        self.db.execute("""UPDATE projects SET status='paused',
          status_reason=?, fuse_reason=?, plan_no_output_streak=1 WHERE id=1""",
                        (reason, reason))
        for _ in range(3):
            self.db.execute(
                "INSERT INTO events(project_id,task_id,stage,summary)"
                " VALUES(1,'t1','task_blocked','Failure: BUDGET_EXCEEDED')")
        self.refresh_project()

    def test_budget_resume_after_day_cut(self):
        # Budget-paused + budget available again: autonomous resume
        # flips to active WITHOUT clearing fuse state.
        self._paused_budget()
        self.assertTrue(runner.try_autonomous_resume(self.db, 1))
        row = self.refresh_project()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["plan_no_output_streak"], 1)
        self.assertIn("fuse state preserved", row["status_reason"])
        self.assertEqual(len(self.events(stage="autonomous_resume")), 1)

    def test_manual_pause_not_resumed(self):
        self._paused_budget()
        self.db.execute("UPDATE projects SET status_reason='manual pause via control_pipeline',"
                        " fuse_reason='manual pause via control_pipeline' WHERE id=1")
        self.assertFalse(runner.try_autonomous_resume(self.db, 1))
        self.assertEqual(self.refresh_project()["status"], "paused")

    def test_fuse_not_revived_by_day_cut(self):
        # A cost-progress fuse is not a budget pause: no resume even
        # with a fresh day and zero spend.
        self.set_autonomous()
        self.db.execute("""UPDATE projects SET status='paused',
          status_reason='cost-progress fuse: committed spend rose $0.60 since the last done task',
          fuse_reason='cost-progress fuse: committed spend rose $0.60 since the last done task'
          WHERE id=1""")
        self.assertEqual(runner.pause_class(self.db, self.refresh_project()), "fuse")
        self.assertFalse(runner.try_autonomous_resume(self.db, 1))
        # Same for an output fuse.
        self.db.execute("""UPDATE projects SET
          status_reason='output fuse: 2 consecutive completed planning attempts produced no valid tasks',
          fuse_reason='output fuse: 2 consecutive completed planning attempts produced no valid tasks'
          WHERE id=1""")
        self.assertEqual(runner.pause_class(self.db, self.refresh_project()), "fuse")
        self.assertFalse(runner.try_autonomous_resume(self.db, 1))
        self.assertEqual(self.refresh_project()["status"], "paused")

    def test_autonomous_mode_does_not_expand_astra(self):
        # Autonomous mode on, unattended window closed: three verify
        # failures block the task without ever invoking the Astra arbiter.
        self.set_autonomous()
        task = self.add_task("t1", "Add word count", verify_cmd="false")
        with patch.object(llm, "request", side_effect=self.fake_request):
            runner.task(self.db, self.project, task)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["astra_used"], 0)
        self.assertEqual(len(self.events("t1", "arbiter")), 0)


class PlanningProxyTests(V1Base):
    def test_planning_407_blocks_at_once(self):
        # A 407 on the planning path pauses the project at once: no
        # failover, no retry, no no-output streak growth.
        def dead_proxy(endpoint, session, payload=None, direct=False):
            self.calls.append((endpoint, payload["model"] if payload else None))
            raise http_error(407)

        with patch.object(llm, "request", side_effect=dead_proxy):
            with self.assertRaisesRegex(llm.Failure, "^PROXY_AUTH_ERROR$"):
                runner._plan(self.db, self.project)
        self.assertEqual(len(self.calls), 1)
        row = self.refresh_project()
        self.assertEqual(row["status"], "paused")
        self.assertTrue(row["status_reason"].startswith("ENV_BLOCKED"))
        self.assertEqual(len(self.events(stage="env_blocked")), 1)
        self.assertEqual(row["plan_no_output_streak"], 0)
        self.assertEqual(row["plan_transport_failures_today"], 1)


if __name__ == "__main__":
    unittest.main()
