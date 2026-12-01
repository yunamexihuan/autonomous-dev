"""P0-03 regression tests: routing (03B), planning contract (03C),
progress fuse (03D) and the project-4 task queue (03A).

Every model call is mocked. No production task, database or config is
touched: each test uses an isolated temp STATE directory and a temp git
repo. No test makes a real model API call and no test reads the
production unattended window.
"""
import json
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
    per model: a return value, or an Exception to raise. \"*\" is the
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


class P003Base(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "P0-03")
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

    def add_spend(self, amount, stage="L2", model="glm-5.3", task_id=None,
                  pid=1, days_ago=0):
        day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
        ts = day.isoformat() + " 12:00:00"
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,model,list_cost,ts)"
            " VALUES(?,?,?,?,?,?)", (pid, task_id, stage, model, amount, ts))

    def events(self, stage=None, pid=1):
        if stage:
            return self.db.execute(
                "SELECT * FROM events WHERE project_id=? AND stage=? ORDER BY id",
                (pid, stage)).fetchall()
        return self.db.execute(
            "SELECT * FROM events WHERE project_id=? ORDER BY id", (pid,)).fetchall()


class RoutingTests(P003Base):
    """03B: the user-established model routing, verified by the real call
    order a mock provider records -- not by asserting config values."""

    def test_routine_first_attempt_goes_opencode_only(self):
        # P0-04 §1: routine coding starts at glm-5.3 (not the free
        # models); deepseek is the standby.
        call = recording_call({"*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call):
            runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                             tier="normal")
        self.assertEqual(call.calls, [("glm-5.3", "code")])
        self.assertFalse(any(m.startswith("gpt-") for m, _ in call.calls))

    def test_escalated_routine_goes_sol_first(self):
        call = recording_call({"*": ""})
        with patch.object(llm.Clients, "call", side_effect=call):
            runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                             tier="normal", escalated=True)
        self.assertEqual(call.calls, [(runner.CFG["coder_default"], "code")])

    def test_high_tier_goes_sol_first(self):
        call = recording_call({"*": ""})
        with patch.object(llm.Clients, "call", side_effect=call):
            runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                             tier="high")
        self.assertEqual(call.calls, [(runner.CFG["coder_default"], "code")])

    def test_sol_429_falls_over_to_opencode_immediately(self):
        # No sleep for a single side's cooldown: the failover happens in
        # the same run_coder invocation. P0-04 §1: the opencode fallback
        # starts at glm-5.3.
        sol = runner.CFG["coder_default"]
        call = recording_call({sol: llm.Failure("CODE_RATE_LIMITED"),
                               "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call), \
                patch("time.sleep", side_effect=AssertionError("must not sleep")):
            runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                             tier="high")
        self.assertEqual(call.calls, [(sol, "code"), ("glm-5.3", "code")])

    def test_opencode_platform_error_fails_over_to_sol(self):
        sol = runner.CFG["coder_default"]
        behaviors = {m: llm.Failure("PLATFORM_ERROR")
                     for m in runner.CFG["opencode_coder_models"]}
        behaviors[sol] = ""
        call = recording_call(behaviors)
        with patch.object(llm.Clients, "call", side_effect=call):
            runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                             tier="normal")
        self.assertEqual(call.calls[-1], (sol, "code"))
        self.assertEqual(len([c for c in call.calls if c[0] == sol]), 1)

    def test_opencode_budget_exceeded_never_fails_over(self):
        # P0-04 §1: the first opencode model is glm-5.3; a budget refusal
        # there must surface, never fall over to Sol.
        sol = runner.CFG["coder_default"]
        call = recording_call({"glm-5.3": llm.Failure("BUDGET_EXCEEDED"),
                               "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call):
            with self.assertRaisesRegex(llm.Failure, "^BUDGET_EXCEEDED$"):
                runner.run_coder(self.db, self.client, self.cwd, "mandate", "",
                                 tier="normal")
        self.assertFalse(any(m == sol for m, _ in call.calls))

    def test_scope_ok_chain_order(self):
        # A definitive NO returns False at once; the chain only continues
        # past a transport failure (or an unparseable verdict).
        task = self.insert_task("scope-one")
        call = recording_call({"hy4-flash-free": llm.Failure("PLATFORM_ERROR"),
                               "beam-free": "YES", "*": "NO"})
        with patch.object(llm.Clients, "call", side_effect=call):
            self.assertTrue(runner.scope_ok(self.client, task, ["src/other.py"]))
        self.assertEqual(call.calls, [("hy4-flash-free", "scope-judge"),
                                      ("beam-free", "scope-judge")])
        call2 = recording_call({"*": llm.Failure("PLATFORM_ERROR")})
        with patch.object(llm.Clients, "call", side_effect=call2):
            self.assertFalse(runner.scope_ok(self.client, task, ["src/other.py"]))
        self.assertEqual(call2.calls, [("hy4-flash-free", "scope-judge"),
                                       ("beam-free", "scope-judge"),
                                       ("deepseek-v4.1-flash", "scope-judge")])
        call3 = recording_call({"*": "NO"})
        with patch.object(llm.Clients, "call", side_effect=call3):
            self.assertFalse(runner.scope_ok(self.client, task, ["src/other.py"]))
        self.assertEqual(call3.calls, [("hy4-flash-free", "scope-judge")])

    def test_l2_route_never_calls_codex_model(self):
        call = recording_call({
            "glm-5.3": llm.Failure("PLATFORM_ERROR"),
            "*": plan_json([task_item(0)])})
        with patch.object(llm.Clients, "call", side_effect=call):
            self.assertTrue(self.plan())
        self.assertEqual(call.calls, [("glm-5.3", "L2"),
                                      ("deepseek-v4.1-flash", "L2")])
        self.assertFalse(any(m.startswith("gpt-") for m, _ in call.calls))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tasks WHERE project_id=1 AND status='pending'"
            ).fetchone()[0], 1)

    def test_l2_empty_planner_response_falls_back_to_deepseek(self):
        # Regression for the 2026-12-01 output fuse: glm-5.3 returned
        # an empty response twice, structured() raised INVALID_SCHEMA,
        # the no-output streak hit 2 and the project paused -- even
        # though deepseek (the L2 backup) was never tried. An empty
        # planner response is now treated like a transport failure:
        # the backup model gets one attempt instead of structured()
        # retrying the same model on empty output.
        call = recording_call({
            "glm-5.3": "",
            "*": plan_json([task_item(0)])})
        with patch.object(llm.Clients, "call", side_effect=call):
            self.assertTrue(self.plan())
        self.assertEqual(call.calls, [("glm-5.3", "L2"),
                                      ("deepseek-v4.1-flash", "L2")])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tasks WHERE project_id=1 AND status='pending'"
            ).fetchone()[0], 1)

    def test_l2_empty_planner_and_deepseek_fall_back_to_free_model(self):
        # Both glm-5.3 and deepseek returned empty on 2026-12-01; the
        # deepseek-only fallback did not help. The planner now tries
        # the first free model before giving up, so a plan can still be
        # produced when both paid models return empty.
        call = recording_call({
            "glm-5.3": "",
            "deepseek-v4.1-flash": "",
            "*": plan_json([task_item(0)])})
        with patch("runner.free_pool.audit_model_ids",
                   return_value=["beam-free"]):
            with patch.object(llm.Clients, "call", side_effect=call):
                self.assertTrue(self.plan())
        self.assertEqual(call.calls, [("glm-5.3", "L2"),
                                      ("deepseek-v4.1-flash", "L2"),
                                      ("beam-free", "L2")])
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tasks WHERE project_id=1 AND status='pending'"
            ).fetchone()[0], 1)

    def test_astra_refused_for_environment_failure(self):
        # P0-05 §3C: a disk-full verify failure blocks at once, before
        # any coding retry is consumed -- so it never reaches the
        # arbiter gate at all. Astra is still never invoked, and the
        # refusal is now recorded as env_blocked instead of an arbiter
        # event. (Previously the task burned 2 retries first and was
        # refused at the arbiter; the intent -- no Astra for env
        # failures -- is unchanged, the waste is gone.)
        task = self.insert_task(
            "env-fail", verify_cmd="echo 'No space left on device'; exit 1")
        call = recording_call({
            runner.CFG["coder_heavy"]: AssertionError(
                "Astra must not be called for an environment failure"),
            "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call), \
                patch.object(llm.Clients, "audit",
                             return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}'), \
                patch.dict(runner.CFG, {"unattended_until": "2999-01-01T00:00:00+00:00"}):
            runner.task(self.db, self.project(), task)
        done = self.db.execute("SELECT * FROM tasks WHERE id='env-fail'").fetchone()
        self.assertEqual(done["status"], "blocked")
        self.assertEqual(done["astra_used"], 0)
        self.assertEqual(done["codex_retries"], 0)
        self.assertEqual([c for c in call.calls if c[1] == "final"], [])
        self.assertIn("ENV_BLOCKED", done["last_error"])
        self.assertIn("No space left on device", done["last_error"])
        self.assertEqual(len(self.events("env_blocked")), 1)
        self.assertEqual(len(self.events("arbiter")), 0)

    def test_astra_called_exactly_once_for_real_logic_failure(self):
        task = self.insert_task("logic-fail", verify_cmd="false")
        call = recording_call({
            runner.CFG["coder_heavy"]: json.dumps(
                {"action": "fix", "reason": "breakthrough plan", "narrow": {}}),
            "*": GOOD_DIFF})
        with patch.object(llm.Clients, "call", side_effect=call), \
                patch.object(llm.Clients, "audit",
                             return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}'), \
                patch.dict(runner.CFG, {"unattended_until": "2999-01-01T00:00:00+00:00"}):
            runner.task(self.db, self.project(), task)
        done = self.db.execute("SELECT * FROM tasks WHERE id='logic-fail'").fetchone()
        self.assertEqual(done["status"], "blocked")
        self.assertEqual(done["astra_used"], 1)
        final_calls = [c for c in call.calls if c[1] == "final"]
        self.assertEqual(final_calls, [(runner.CFG["coder_heavy"], "final")])


class PlanContractTests(P003Base):
    """03C: a batch may hold 1-8 valid tasks; ALL_DONE needs a completion
    basis; the architecture refresh is reused for the same HEAD."""

    def test_one_task_batch_is_productive(self):
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0)])):
            self.assertTrue(self.plan())
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tasks WHERE project_id=1").fetchone()[0], 1)
        self.assertEqual(self.project()["plan_no_output_streak"], 0)
        self.assertEqual(self.project()["plan_productive_today"], 1)

    def test_eight_task_batch_is_productive(self):
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(i) for i in range(8)])):
            self.assertTrue(self.plan())
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tasks WHERE project_id=1").fetchone()[0], 8)

    def test_zero_task_on_track_is_invalid_schema(self):
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([], direction="ON_TRACK")):
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
        self.assertEqual(len(self.events("plan_schema_error")), 1)
        self.assertEqual(self.project()["plan_no_output_streak"], 1)

    def test_nine_task_batch_is_invalid_schema(self):
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(i) for i in range(9)])):
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
        self.assertEqual(len(self.events("plan_schema_error")), 1)

    def test_all_done_without_done_task_is_rejected(self):
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([], direction="ALL_DONE")):
            self.assertFalse(self.plan())
        self.assertEqual(self.project()["status"], "active")
        rejected = self.events("plan_all_done_rejected")
        self.assertEqual(len(rejected), 1)
        self.assertIn("done=0", rejected[0]["summary"])
        self.assertEqual(self.project()["plan_no_output_streak"], 1)

    def test_all_done_with_blocked_task_is_rejected(self):
        self.insert_task("blocked-one", status="blocked")
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([], direction="ALL_DONE")):
            self.assertFalse(self.plan())
        self.assertEqual(self.project()["status"], "active")
        self.assertIn("unfinished=1",
                      self.events("plan_all_done_rejected")[0]["summary"])

    def test_all_done_with_done_task_completes(self):
        self.insert_task("done-one", status="done")
        # P0-04 §5(d): ALL_DONE needs acceptance evidence tied to the
        # current delivery -- the done task must carry the HEAD commit.
        head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.db.execute("UPDATE tasks SET commit_sha=? WHERE id='done-one'", (head,))
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([], direction="ALL_DONE")):
            self.assertTrue(self.plan())
        self.assertEqual(self.project()["status"], "done")

    def test_architecture_reused_for_same_head(self):
        for i in range(10):
            (self.cwd / f"mod{i}.py").write_text(f"# module {i}\n")
        runner.git(self.cwd, "add", ".")
        runner.git(self.cwd, "commit", "-qm", "Add ten source files")
        audit = Mock(return_value="ARCH TEXT")
        with patch.object(llm.Clients, "audit", audit), \
                patch.object(llm.Clients, "call",
                             return_value=plan_json([task_item(0)])):
            self.assertTrue(self.plan())
        self.assertEqual(audit.call_count, 1)
        self.db.execute("UPDATE tasks SET status='done' WHERE project_id=1")
        with patch.object(llm.Clients, "audit", audit), \
                patch.object(llm.Clients, "call",
                             return_value=plan_json([task_item(1)])):
            self.assertTrue(self.plan())
        # Same HEAD as the last audit: no second architecture call.
        self.assertEqual(audit.call_count, 1)

    def test_architecture_refresh_still_gated_by_attempt_cap(self):
        today = datetime.now(timezone.utc).date().isoformat()
        self.db.execute("UPDATE projects SET plan_attempts_today=6,"
                        "plan_attempt_date=? WHERE id=1", (today,))
        audit = Mock(return_value="ARCH TEXT")
        call = recording_call({"*": plan_json([task_item(0)])})
        with patch.object(llm.Clients, "audit", audit), \
                patch.object(llm.Clients, "call", side_effect=call):
            self.assertFalse(self.plan())
        self.assertEqual(audit.call_count, 0)
        self.assertEqual(call.calls, [])
        self.assertEqual(len(self.events("plan_cap")), 1)


class ProgressFuseTests(P003Base):
    """03D: the cost/progress fuse -- pre-dispatch gate, post-settlement
    check, and the periodic check -- all evaluate the same helper."""

    def ok_response(self, *args, **kwargs):
        return {"_http_status": 200,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "opencode": {"list_cost": 0.01, "allowance": 0}},
                "choices": [{"message": {"content": "ok"}}]}

    def test_fuse_fires_without_progress(self):
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "fused")
        self.assertEqual(self.project()["status"], "paused")
        self.assertIn("cost-progress fuse", self.project()["fuse_reason"])
        self.assertEqual(len(self.events("cost_fuse")), 1)

    def test_fuse_deferred_while_task_running_then_fires(self):
        self.insert_task("running-one", status="running")
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "pending")
        self.assertEqual(self.project()["status"], "active")
        self.assertEqual(self.project()["fuse_pending"], 1)
        self.assertEqual(len(self.events("cost_fuse_pending")), 1)
        # The attempt ends blocked (no progress): the next check pauses.
        self.db.execute("UPDATE tasks SET status='blocked' WHERE id='running-one'")
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "fused")
        self.assertEqual(self.project()["status"], "paused")

    def test_done_task_clears_pending_fuse(self):
        self.insert_task("running-one", status="running")
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "pending")
        # The attempt ends done: that is progress, so the fuse clears.
        self.db.execute("UPDATE tasks SET status='done' WHERE id='running-one'")
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.assertEqual(self.project()["status"], "active")
        self.assertEqual(self.project()["fuse_pending"], 0)

    def test_productive_plan_resets_fuse(self):
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.40)
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0)])):
            self.assertTrue(self.plan())
        # The productive plan re-baselines the window at $0.40.
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.40)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.20)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "fused")

    def test_new_project_does_not_inherit_history(self):
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "fused")
        repo2 = self.state / "repo2"
        repo2.mkdir()
        runner.git(repo2, "init", "-q")
        runner.git(repo2, "config", "user.email", "test@localhost")
        runner.git(repo2, "config", "user.name", "P0-03")
        (repo2 / "GOAL.md").write_text("Second goal\n")
        runner.git(repo2, "add", "GOAL.md")
        runner.git(repo2, "commit", "-qm", "Initial commit")
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(2,?,?,?)",
            (str(repo2), str(repo2 / "GOAL.md"),
             str(repo2 / "ARCHITECTURE.md")))
        self.assertEqual(llm.check_progress_fuse(self.db, 2), "ok")
        self.assertEqual(self.project(2)["status"], "active")

    def test_paused_project_rejects_new_calls(self):
        self.db.execute("UPDATE projects SET status='paused' WHERE id=1")
        client = llm.Clients(self.db, self.project(), "t1")
        with patch.object(llm, "request",
                          side_effect=AssertionError("no HTTP after a pause")):
            with self.assertRaisesRegex(llm.Failure, "^PROJECT_PAUSED$"):
                client.call("hy4-flash-free", "code", "prompt", go=True)

    def test_post_settlement_check_fuses_project(self):
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        with patch.object(llm, "request", side_effect=self.ok_response):
            answer = self.client.call("hy4-flash-free", "code", "prompt", go=True)
        self.assertEqual(answer, "ok")
        self.assertEqual(self.project()["status"], "paused")
        self.assertEqual(len(self.events("cost_fuse")), 1)

    def test_running_task_not_interrupted_by_settlement(self):
        self.insert_task("running-one", status="running")
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        with patch.object(llm, "request", side_effect=self.ok_response):
            answer = self.client.call("hy4-flash-free", "code", "prompt", go=True)
        # The call itself completes; only the pause is deferred.
        self.assertEqual(answer, "ok")
        self.assertEqual(self.project()["status"], "active")
        self.assertEqual(self.project()["fuse_pending"], 1)
        self.db.execute("UPDATE tasks SET status='blocked' WHERE id='running-one'")
        runner.progress_check(self.db)
        self.assertEqual(self.project()["status"], "paused")

    def test_dashboard_shows_fuse_reason(self):
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "ok")
        self.add_spend(0.60)
        self.assertEqual(llm.check_progress_fuse(self.db, 1), "fused")
        dashboard = mcp_server.get_dashboard()
        self.assertIn("cost-progress fuse", dashboard)
        self.assertIn("paused", dashboard)


class QueueTests(P003Base):
    """03A: the project-4 queue -- dependencies gate the claim order, and
    a replan request is discharged only by a persisted replacement."""

    def queue_task(self, tid, batch, seq, created_at, **kw):
        item = dict(title=tid, tier=kw.pop("tier", "normal"),
                    prompt=kw.pop("prompt", "Do " + tid),
                    allowed_files=kw.pop("allowed_files", ["src/**"]),
                    verify_cmd=kw.pop("verify_cmd", "true"))
        item.update(kw)
        runner.insert(self.db, 1, batch, seq, tid, item)
        self.db.execute("UPDATE tasks SET created_at=? WHERE id=?",
                        (created_at, tid))
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def add_deps(self, tid, *deps):
        # Dependencies are added after all tasks exist: task_deps has a
        # foreign key to tasks(id).
        for dep in deps:
            self.db.execute(
                "INSERT INTO task_deps(task_id,depends_on_task_id) VALUES(?,?)",
                (tid, dep))

    def test_claim_order_follows_dependencies(self):
        # The final task is created FIRST (like d469fd12-5) but is claimed
        # LAST: its prerequisites gate it, not its creation order.
        self.queue_task("final", "old", 0, "2026-11-30 00:00:00")
        self.queue_task("bindings", "new", 0, "2026-11-30 01:00:00")
        self.queue_task("tsc", "new", 1, "2026-11-30 01:00:01")
        self.queue_task("pub", "new", 2, "2026-11-30 01:00:02")
        self.queue_task("tests", "new", 3, "2026-11-30 01:00:03")
        self.add_deps("tsc", "bindings")
        self.add_deps("pub", "tsc")
        self.add_deps("tests", "tsc", "pub")
        self.add_deps("final", "tsc", "pub", "tests")
        claimed = []

        def fake_task(db, p, t):
            claimed.append(t["id"])
            db.execute("UPDATE tasks SET status='done' WHERE id=?", (t["id"],))

        with patch.object(runner, "task", side_effect=fake_task):
            for _ in range(5):
                self.assertTrue(runner.dispatch_project(self.db, self.project()))
        self.assertEqual(claimed, ["bindings", "tsc", "pub", "tests", "final"])

    def test_unmet_dependency_is_skipped_over(self):
        # a is the earliest task but its dependency b is not done, so the
        # first claim skips it for c; once b is done, a is claimed next.
        self.queue_task("a", "q", 0, "2026-11-30 00:00:00")
        self.queue_task("c", "q", 1, "2026-11-30 00:00:01")
        self.queue_task("b", "q", 2, "2026-11-30 00:00:02")
        self.add_deps("a", "b")
        claimed = []

        def fake_task(db, p, t):
            claimed.append(t["id"])
            db.execute("UPDATE tasks SET status='done' WHERE id=?", (t["id"],))

        with patch.object(runner, "task", side_effect=fake_task):
            self.assertTrue(runner.dispatch_project(self.db, self.project()))
            self.assertEqual(claimed, ["c"])
            self.db.execute("UPDATE tasks SET status='done' WHERE id='b'")
            self.assertTrue(runner.dispatch_project(self.db, self.project()))
            self.assertEqual(claimed, ["c", "a"])

    def test_replan_keeps_task_until_replacement_persists(self):
        self.insert_task("old-one", status="blocked")
        self.assertEqual(
            mcp_server.resolve_blocked("old-one", "replan",
                                       "try a different approach"),
            "replan")
        old = self.db.execute("SELECT * FROM tasks WHERE id='old-one'").fetchone()
        self.assertEqual(old["status"], "blocked")
        self.assertEqual(old["replan_requested"], 1)
        self.assertEqual(len(self.events("replan")), 1)
        # P0-04 §4: an unrelated new task never releases a blocked task's
        # constraints -- only a task that names it in "replaces" does.
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0, title="unrelated")])):
            self.assertTrue(self.plan())
        old = self.db.execute("SELECT * FROM tasks WHERE id='old-one'").fetchone()
        self.assertEqual(old["status"], "blocked")
        self.assertEqual(old["replan_requested"], 1)
        self.assertEqual(self.events("superseded"), [])
        self.db.execute("UPDATE tasks SET status='done' WHERE title='unrelated'")
        # A task that names the blocked task in "replaces" supersedes it.
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(0, title="new-one",
                                                          replaces="old-one")])):
            self.assertTrue(self.plan())
        old = self.db.execute("SELECT * FROM tasks WHERE id='old-one'").fetchone()
        self.assertEqual(old["status"], "skipped")
        self.assertEqual(old["replan_requested"], 0)
        superseded = self.events("superseded")
        self.assertEqual(len(superseded), 1)
        new = self.db.execute(
            "SELECT * FROM tasks WHERE title='new-one'").fetchone()
        self.assertEqual(new["status"], "pending")
        self.assertIn(new["id"], superseded[0]["summary"])

    def test_replacement_inherits_original_verify_cmd(self):
        # Regression for the 2026-12-01 output fuse: the planner invented
        # a new verify_cmd for a replacement task, and the invented command
        # contained an unsafe pattern (e.g. "npm start"), so the contract
        # check rejected the whole plan and the project fused. A
        # replacement reuses the blocked task's acceptance criteria
        # (verify_cmd, allowed_files); the planner still decides the
        # title, prompt and tier.
        self.insert_task("old-one", status="blocked",
                         verify_cmd="cd frontend && npx tsc --noEmit")
        mcp_server.resolve_blocked("old-one", "replan", "try again")
        with patch.object(llm.Clients, "call", return_value=plan_json([
                task_item(0, title="new-one", replaces="old-one",
                          verify_cmd="cd frontend && npm start",
                          allowed_files=["other/**"])])):
            self.assertTrue(self.plan())
        old = self.db.execute("SELECT * FROM tasks WHERE id='old-one'").fetchone()
        self.assertEqual(old["status"], "skipped")
        new = self.db.execute(
            "SELECT * FROM tasks WHERE title='new-one'").fetchone()
        self.assertEqual(new["status"], "pending")
        self.assertEqual(new["verify_cmd"], "cd frontend && npx tsc --noEmit")
        self.assertEqual(json.loads(new["allowed_files_json"]),
                         ["src/text_stats.py"])

    def test_failed_plan_does_not_supersede_replan_request(self):
        self.insert_task("old-one", status="blocked")
        mcp_server.resolve_blocked("old-one", "replan", "try again")
        with patch.object(llm.Clients, "call",
                          return_value=plan_json([task_item(i) for i in range(9)])):
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
        old = self.db.execute("SELECT * FROM tasks WHERE id='old-one'").fetchone()
        self.assertEqual(old["status"], "blocked")
        self.assertEqual(old["replan_requested"], 1)
        self.assertEqual(self.events("superseded"), [])


if __name__ == "__main__":
    unittest.main()
