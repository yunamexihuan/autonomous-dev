"""Problem Solver mode regression tests (offline, mocked models).

Covers the internal autonomous problem-solving capability:
- deterministic classification of a blocked task from its evidence
- one bounded action per cycle (retry / replan request / defer)
- the guard that prevents re-solving the same unchanged error
- the advisor ladder (free models first, Sol once on failure)
- the environment PATH robustness fix (standard user bin dirs)

Every model call is mocked. Each test uses an isolated temp STATE
directory and a temp git repo. No test makes a real model API call,
starts ssk, or redeems a Codex card.
"""
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import envcheck
import free_pool
import llm_clients as llm
import runner
from test_autonomous_v1 import V1Base


class FakeAdvisorClient:
    """Stand-in for Clients: returns canned answers per model."""

    def __init__(self, answers):
        # answers: {model_id: str | Exception}
        self.answers = answers
        self.calls = []

    def call(self, model, stage, dynamic, sandbox="read-only", go=False, direct=False):
        self.calls.append((model, stage, go))
        outcome = self.answers.get(model)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            return ""
        return outcome


class ProblemSolverBase(V1Base):
    def add_blocked_prereq(self, blocked_id="b1", pending_id="p1",
                           last_error="L1 rejected: [\"x\"]",
                           blocked_status="blocked"):
        """A blocked task that a pending task depends on (a deadlock)."""
        self.add_task(tid=blocked_id, title="blocked " + blocked_id,
                      status=blocked_status)
        self.db.execute("UPDATE tasks SET last_error=? WHERE id=?",
                        (last_error, blocked_id))
        self.add_task(tid=pending_id, title="pending " + pending_id,
                      status="pending")
        self.db.execute(
            "INSERT INTO task_deps(task_id, depends_on_task_id) VALUES(?, ?)",
            (pending_id, blocked_id))
        return self.db.execute(
            "SELECT * FROM tasks WHERE id=?", (blocked_id,)).fetchone()


class TestClassifyBlocked(unittest.TestCase):
    def test_kinds(self):
        cases = [
            ("ENV_BLOCKED: tool missing: go", "env"),
            ("L1 rejected: [\"bad\"]", "code_audit"),
            ("TASK_ERROR: verify exit 1", "code_verify"),
            ("TASK_ERROR: scope violation", "code_scope"),
            ("environment failure (disk full): x", "env"),
            ("", "unknown"),
            ("something else entirely", "unknown"),
        ]
        for err, want in cases:
            kind, _ = runner.classify_blocked({"last_error": err})
            self.assertEqual(kind, want, err)


class TestProblemSolve(ProblemSolverBase):
    def test_no_blocked_prereq_returns_false(self):
        self.add_task(tid="p1", title="only pending", status="pending")
        self.assertFalse(runner.problem_solve(self.db, self.project))
        n = self.db.execute(
            "SELECT count(*) FROM events WHERE stage='problem_solve'"
        ).fetchone()[0]
        self.assertEqual(n, 0)

    def test_audit_rejection_requests_replan(self):
        self.add_blocked_prereq(
            last_error="L1 rejected: [\"The cancel path relies on "
                       "`activeModuleTaskID` but does not narrow it\"]")
        self.assertTrue(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status, replan_requested, last_error FROM tasks WHERE id='b1'"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 1)
        self.assertIn("problem_solve replan", row["last_error"])
        self.assertIn("activeModuleTaskID", row["last_error"])
        stages = [r[0] for r in self.db.execute(
            "SELECT stage FROM events WHERE task_id='b1' ORDER BY id")]
        self.assertIn("problem_solve", stages)
        self.assertIn("replan", stages)

    def test_guard_prevents_repeat_on_same_error(self):
        # A deferred task (env, truly missing tool) records a
        # problem_solve event. The same unchanged error must not
        # trigger a second evaluation; a changed error re-arms it.
        self.add_blocked_prereq(
            last_error="ENV_BLOCKED: tool missing: definitely-not-a-tool-xyz")

        def solve_events():
            return self.db.execute(
                "SELECT count(*) FROM events WHERE task_id='b1' "
                "AND stage='problem_solve'").fetchone()[0]

        self.assertFalse(runner.problem_solve(self.db, self.project))
        self.assertEqual(solve_events(), 1)
        # Same unchanged error: the guard blocks a repeat evaluation.
        self.assertFalse(runner.problem_solve(self.db, self.project))
        self.assertEqual(solve_events(), 1)
        # A new error re-arms it (it evaluates again, and defers again).
        self.db.execute("UPDATE tasks SET last_error=? WHERE id='b1'",
                        ("ENV_BLOCKED: tool missing: another-missing-tool",))
        self.assertFalse(runner.problem_solve(self.db, self.project))
        self.assertEqual(solve_events(), 2)

    def test_guard_blocked_oldest_skipped_next_solved(self):
        # 2026-12-01 D5/T0 deadlock: the oldest blocked task (01a-M2)
        # was guard-blocked by a stale env error, and problem_solve
        # returned False without trying the next blocked task, so the
        # cycle stalled and diagnose_stall paused the project. The
        # solver must skip a guard-blocked candidate and solve the
        # next guard-passing one.
        self.add_blocked_prereq(
            blocked_id="b1", pending_id="p1",
            last_error="ENV_BLOCKED: tool missing: definitely-not-a-tool-xyz")
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,summary) "
            "VALUES(?,'b1','problem_solve',?)",
            (self.project["id"],
             "class=env action=defer error=ENV_BLOCKED: tool missing: "
             "definitely-not-a-tool-xyz | env: tool ? is not installed"))
        self.add_blocked_prereq(
            blocked_id="b2", pending_id="p2",
            last_error="L1 rejected: [\"The cancel path relies on `x` "
                       "but does not narrow it\"]")
        self.db.execute(
            "UPDATE tasks SET updated_at='2026-12-01 06:00:00' WHERE id='b1'")
        self.db.execute(
            "UPDATE tasks SET updated_at='2026-12-01 07:00:00' WHERE id='b2'")
        self.assertTrue(runner.problem_solve(self.db, self.project))
        row1 = self.db.execute(
            "SELECT replan_requested FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row1[0], 0)
        row2 = self.db.execute(
            "SELECT replan_requested FROM tasks WHERE id='b2'").fetchone()
        self.assertEqual(row2[0], 1)

    def test_stale_env_error_recovered_retries(self):
        # 2026-12-01 01a-M2: disk-low block, /tmp recovered after a
        # restart, but the guard kept blocking on the stale error
        # text. With the environment recovered, problem_solve must
        # retry instead of stalling.
        self.add_blocked_prereq(
            blocked_id="b1", pending_id="p1",
            last_error="ENV_BLOCKED: disk low: tmp has 101MB free, need 250MB")
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,summary) "
            "VALUES(?,'b1','problem_solve',?)",
            (self.project["id"],
             "class=env action=defer error=ENV_BLOCKED: disk low: tmp has "
             "101MB free, need 250MB | env: preflight still fails"))
        with patch.object(runner, "preflight", return_value=None):
            self.assertTrue(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row[0], "pending")

    def test_stale_env_error_still_broken_stays_blocked(self):
        # Same stale disk-low error, but the environment is still
        # broken: the task stays blocked and the fresh reason is
        # recorded on the task.
        self.add_blocked_prereq(
            blocked_id="b1", pending_id="p1",
            last_error="ENV_BLOCKED: disk low: tmp has 101MB free, need 250MB")
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,summary) "
            "VALUES(?,'b1','problem_solve',?)",
            (self.project["id"],
             "class=env action=defer error=ENV_BLOCKED: disk low: tmp has "
             "101MB free, need 250MB | env: preflight still fails"))
        with patch.object(runner, "preflight",
                          return_value="disk low: tmp has 50MB free, need 250MB"):
            self.assertFalse(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status, last_error FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row[0], "blocked")
        self.assertIn("50MB free", row[1])

    def test_stale_tool_missing_recovered_retries(self):
        # A missing tool that has since been installed: the guard
        # must let the retry through.
        self.add_blocked_prereq(
            blocked_id="b1", pending_id="p1",
            last_error="ENV_BLOCKED: tool missing: some-tool-xyz")
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,summary) "
            "VALUES(?,'b1','problem_solve',?)",
            (self.project["id"],
             "class=env action=defer error=ENV_BLOCKED: tool missing: "
             "some-tool-xyz | env: tool not installed"))
        with patch.object(runner, "preflight", return_value=None), \
                patch("shutil.which", return_value="/usr/bin/some-tool-xyz"):
            self.assertTrue(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row[0], "pending")

    def test_env_truly_missing_defers(self):
        self.add_blocked_prereq(
            last_error="ENV_BLOCKED: tool missing: definitely-not-a-tool-xyz")
        self.assertFalse(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row["status"], "blocked")
        ev = self.db.execute(
            "SELECT summary FROM events WHERE task_id='b1' AND stage='problem_solve'"
        ).fetchone()
        self.assertIsNotNone(ev)
        self.assertIn("class=env", ev["summary"])
        self.assertIn("action=defer", ev["summary"])

    def test_env_tool_found_retries(self):
        self.add_blocked_prereq(
            last_error="ENV_BLOCKED: tool missing: go")
        with patch.object(runner, "_find_tool_in_standard_locations",
                          return_value="/home/test/.local/bin"), \
             patch.object(runner, "preflight", return_value=None):
            self.assertTrue(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status, codex_retries FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["codex_retries"], 0)

    def test_verify_failure_uses_advisor_then_replans(self):
        self.add_blocked_prereq(
            last_error="TASK_ERROR: verify exit 1")
        self.db.execute(
            "UPDATE tasks SET last_evidence=? WHERE id='b1'",
            (json.dumps({"stage": "verify", "command": "npm ls x && true",
                         "exit_code": 1, "stdout_tail": ["verify exit=1"],
                         "stderr_tail": []}),))
        fake = FakeAdvisorClient({
            "hy4-flash-free": "Root cause: the package was never installed. "
                               "Next step: run npm install @radix-ui/react-tooltip.",
        })
        with patch.object(runner, "Clients", return_value=fake), \
             patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free"]):
            self.assertTrue(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status, replan_requested, last_error FROM tasks WHERE id='b1'"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 1)
        self.assertIn("npm install @radix-ui/react-tooltip", row["last_error"])
        self.assertEqual(fake.calls[0][0], "hy4-flash-free")

    def test_verify_failure_no_advisor_answer_defers(self):
        self.add_blocked_prereq(
            last_error="TASK_ERROR: verify exit 1")
        fake = FakeAdvisorClient({})
        with patch.object(runner, "Clients", return_value=fake), \
             patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free"]):
            self.assertFalse(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status, replan_requested FROM tasks WHERE id='b1'").fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 0)


class TestConsultAdvisor(unittest.TestCase):
    def test_free_model_answer_used_no_sol_call(self):
        fake = FakeAdvisorClient({"hy4-flash-free": "free answer"})
        with patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free", "beam-free"]):
            answer, model = runner.consult_advisor(fake, "why?")
        self.assertEqual(answer, "free answer")
        self.assertEqual(model, "hy4-flash-free")
        self.assertEqual(len(fake.calls), 1)

    def test_free_empty_escalates_to_sol_once(self):
        fake = FakeAdvisorClient({
            "hy4-flash-free": "",
            "beam-free": "",
            "gpt-6.2-sol": "sol answer",
        })
        with patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free", "beam-free"]), \
             patch.dict(runner.CFG, {"coder_default": "gpt-6.2-sol"}):
            answer, model = runner.consult_advisor(fake, "why?")
        self.assertEqual(answer, "sol answer")
        self.assertEqual(model, "gpt-6.2-sol")
        self.assertEqual([c[0] for c in fake.calls],
                         ["hy4-flash-free", "beam-free", "gpt-6.2-sol"])

    def test_rate_limit_skips_to_next_model(self):
        fake = FakeAdvisorClient({
            "hy4-flash-free": llm.Failure("RATE_LIMITED"),
            "beam-free": "beam answer",
        })
        with patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free", "beam-free"]):
            answer, model = runner.consult_advisor(fake, "why?")
        self.assertEqual(answer, "beam answer")
        self.assertEqual(model, "beam-free")


class TestEnsureUserBinOnPath(unittest.TestCase):
    def test_prepends_and_is_idempotent(self):
        home_bin = str(Path.home() / ".local" / "bin")
        if not Path(home_bin).is_dir():
            self.skipTest("no ~/.local/bin on this machine")
        with patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=False):
            added = envcheck.ensure_user_bin_on_path()
            self.assertIn(home_bin, added)
            parts = os.environ["PATH"].split(os.pathsep)
            self.assertIn(home_bin, parts)
            self.assertLess(parts.index(home_bin), parts.index("/usr/bin"))
            added_again = envcheck.ensure_user_bin_on_path()
            self.assertEqual(added_again, [])
            self.assertEqual(os.environ["PATH"].count(home_bin), 1)


class TestEmptyModelResponse(unittest.TestCase):
    """A model returning an empty response (content None) must not crash.

    Regression for the M1 L1 audit (2026-12-01): hy4-flash-free returned
    an empty response, structured() called .strip() on None and raised
    AttributeError, which blocked the task as a dispatch failure instead
    of going through the INVALID_SCHEMA path.
    """

    def _verdict(self, obj):
        if not isinstance(obj, dict) or obj.get("verdict") not in ("PASS", "FAIL"):
            raise ValueError("invalid verdict")
        return obj

    def test_none_response_raises_invalid_schema_not_attribute_error(self):
        with self.assertRaises(llm.Failure) as ctx:
            llm.structured(lambda prompt: None, "prompt",
                           self._verdict)
        self.assertEqual(str(ctx.exception), "INVALID_SCHEMA")

    def test_empty_string_response_raises_invalid_schema(self):
        with self.assertRaises(llm.Failure) as ctx:
            llm.structured(lambda prompt: "", "prompt", self._verdict)
        self.assertEqual(str(ctx.exception), "INVALID_SCHEMA")

    def test_valid_json_still_parses(self):
        result = llm.structured(
            lambda prompt: '{"verdict": "PASS"}', "prompt", self._verdict)
        self.assertEqual(result["verdict"], "PASS")


class TestStrategyFailure(ProblemSolverBase):
    """Strategy-failure detection (2026-12-01): a repeated root cause in
    a task's replacement lineage must trigger an advisor call for a
    strategy change, not another identical deterministic replan. The
    first occurrence stays cheap and deterministic."""

    ERR_OLD = ("L1 rejected: [\"IndependentModulesPage.tsx has only 2 "
               "`taskId:` occurrences, but the task verify requires at "
               "least 6.\"]")
    ERR_NEW = ("L1 rejected: [\"IndependentModulesPage.tsx calls "
               "startModulePipelineTranslate only 2 times, but verify_cmd "
               "requires at least 3\", \"IndependentModulesPage.tsx contains "
               "only 2 'taskId:' occurrences, but verify_cmd requires at "
               "least 6\"]")

    def _lineage(self, old_err=ERR_OLD, new_err=ERR_NEW):
        """old (skipped) -> new (blocked) with a problem_solve event on old."""
        self.add_task(tid="old1", title="old task", status="skipped")
        self.db.execute("UPDATE tasks SET last_error=? WHERE id='old1'",
                        (old_err,))
        self.add_blocked_prereq(blocked_id="new1", pending_id="p1",
                                last_error=new_err)
        self.db.execute(
            "INSERT INTO task_replacements VALUES('old1', 'new1')")
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,summary) "
            "VALUES(1,'old1','problem_solve',?)",
            (f"class=code_audit action=replan error={old_err[:200]} | prior",))
        return self.db.execute(
            "SELECT * FROM tasks WHERE id='new1'").fetchone()

    def test_first_occurrence_is_not_strategy_failure(self):
        task = self.add_blocked_prereq()
        failed, count, _ = runner._strategy_failed(
            self.db, dict(task), "code_audit", task["last_error"])
        self.assertFalse(failed)
        self.assertEqual(count, 0)

    def test_repeat_root_cause_detected_via_lineage(self):
        task = self._lineage()
        failed, count, history = runner._strategy_failed(
            self.db, dict(task), "code_audit", task["last_error"])
        self.assertTrue(failed)
        self.assertEqual(count, 1)
        self.assertEqual(history[0][0], "old1")
        self.assertIn("taskId", history[0][1])

    def test_different_kind_is_not_strategy_failure(self):
        task = self._lineage()
        failed, _, _ = runner._strategy_failed(
            self.db, dict(task), "env", "ENV_BLOCKED: tool missing: go")
        self.assertFalse(failed)

    def test_no_token_overlap_single_prior_is_not_strategy_failure(self):
        task = self._lineage(
            old_err="L1 rejected: [\"SettingsPage.tsx misses the "
                    "exported theme constant\"]",
            new_err="L1 rejected: [\"ConnectionTab.tsx has no retry "
                    "button for the probe\"]")
        failed, count, _ = runner._strategy_failed(
            self.db, dict(task), "code_audit", task["last_error"])
        self.assertFalse(failed)
        self.assertEqual(count, 1)

    def test_two_priors_trigger_without_token_overlap(self):
        task = self._lineage()
        self.db.execute(
            "INSERT INTO events(project_id,task_id,stage,summary) "
            "VALUES(1,'old1','problem_solve',?)",
            ("class=code_audit action=replan error=L1 rejected: "
             "[\"OtherFile.tsx lacks a label\"] | prior2",))
        failed, count, _ = runner._strategy_failed(
            self.db, dict(task), "code_audit", task["last_error"])
        self.assertTrue(failed)
        self.assertEqual(count, 2)

    def test_strategy_failure_calls_advisor_and_replans(self):
        task = self._lineage()
        fake = FakeAdvisorClient(
            {"hy4-flash-free": "Split into two tasks: wire three "
             "branches each, then verify the real call path."})
        with patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free"]), \
             patch.object(runner, "Clients",
                          lambda *a: fake):
            self.assertTrue(runner.problem_solve(self.db, self.project))
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1], "advisor")
        row = self.db.execute(
            "SELECT status, replan_requested, last_error FROM tasks "
            "WHERE id='new1'").fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 1)
        self.assertIn("STRATEGY-FAILURE", row["last_error"])
        self.assertIn("Split into two tasks", row["last_error"])
        summary = self.db.execute(
            "SELECT summary FROM events WHERE task_id='new1' AND "
            "stage='problem_solve' ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("strategy failure", summary)
        self.assertIn("hy4-flash-free", summary)

    def test_strategy_failure_defers_when_no_advisor(self):
        task = self._lineage()
        fake = FakeAdvisorClient({"hy4-flash-free": ""})
        with patch.object(free_pool, "audit_model_ids",
                          return_value=["hy4-flash-free"]), \
             patch.object(runner, "Clients",
                          lambda *a: fake), \
             patch.dict(runner.CFG, {"coder_default": "gpt-6.2-sol"}):
            self.assertFalse(runner.problem_solve(self.db, self.project))
        row = self.db.execute(
            "SELECT status, replan_requested FROM tasks WHERE id='new1'"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 0)
        summary = self.db.execute(
            "SELECT summary FROM events WHERE task_id='new1' AND "
            "stage='problem_solve' ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("strategy failure", summary)
        self.assertIn("no advisor", summary)

    def test_first_occurrence_still_deterministic_replan_no_advisor(self):
        task = self.add_blocked_prereq(
            last_error="L1 rejected: [\"The cancel path relies on "
                       "`activeModuleTaskID` but does not narrow it\"]")
        fake = FakeAdvisorClient({"hy4-flash-free": "should not be called"})
        with patch.object(runner, "Clients", lambda *a: fake):
            self.assertTrue(runner.problem_solve(self.db, self.project))
        self.assertEqual(fake.calls, [])
        row = self.db.execute(
            "SELECT replan_requested, last_error FROM tasks WHERE id='b1'"
        ).fetchone()
        self.assertEqual(row["replan_requested"], 1)
        self.assertIn("problem_solve replan", row["last_error"])
        self.assertNotIn("STRATEGY-FAILURE", row["last_error"])


class TestAcceptanceDispute(ProblemSolverBase):
    """Acceptance-contract dispute (2026-12-01): when two advisor
    diagnoses both question the contract, the pipeline must stop
    replanning coding tasks and open a controlled dispute for
    arbitration instead."""

    def test_contract_questioned_phrases(self):
        self.assertTrue(runner._contract_questioned(
            "the >=3 counters are proxies that do not match the real call graph"))
        self.assertTrue(runner._contract_questioned(
            "do not use occurrence counters as acceptance"))
        self.assertTrue(runner._contract_questioned(
            "the quantity requirement does not match the real call graph"))
        self.assertFalse(runner._contract_questioned(
            "the coder forgot to install the dependency"))
        self.assertFalse(runner._contract_questioned(
            "the fix misses the null check in the handler"))
        self.assertFalse(runner._contract_questioned(""))

    def test_problem_solve_skips_dispute_flagged_task(self):
        self.add_blocked_prereq(
            last_error="ACCEPTANCE_DISPUTE: verify_cmd quantity "
                       "requirements disputed; arbitration pending")
        self.assertFalse(runner.problem_solve(self.db, self.project))
        n = self.db.execute(
            "SELECT count(*) FROM events WHERE stage='problem_solve'"
        ).fetchone()[0]
        self.assertEqual(n, 0)
        row = self.db.execute(
            "SELECT status, replan_requested FROM tasks WHERE id='b1'"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 0)

    def test_open_dispute_marks_task_and_records_event(self):
        task = self.add_blocked_prereq(last_error="TASK_ERROR: verify exit 1")
        runner._open_acceptance_dispute(
            self.db, 1, dict(task), "contract disputed by two diagnoses")
        row = self.db.execute(
            "SELECT status, replan_requested, last_error FROM tasks WHERE id='b1'"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 0)
        self.assertTrue(row["last_error"].startswith("ACCEPTANCE_DISPUTE:"))
        ev = self.db.execute(
            "SELECT stage, summary FROM events WHERE task_id='b1' AND "
            "stage='acceptance_dispute'").fetchone()
        self.assertIsNotNone(ev)
        self.assertIn("contract disputed", ev["summary"])

    def _lineage_with_prior_questioning(self):
        """old (skipped, replan guidance questions the contract) ->
        new (blocked, verify failure)."""
        self.add_task(tid="old1", title="old task", status="skipped")
        self.db.execute(
            "UPDATE tasks SET last_error=? WHERE id='old1'",
            ("problem_solve STRATEGY-FAILURE replan: advisor (deepseek) "
             "diagnosis: the >=3 counters are proxies that do not match "
             "the real call graph",))
        self.add_blocked_prereq(blocked_id="new1", pending_id="p1",
                                last_error="TASK_ERROR: verify exit 1")
        self.db.execute(
            "INSERT INTO task_replacements VALUES('old1', 'new1')")
        return self.db.execute(
            "SELECT * FROM tasks WHERE id='new1'").fetchone()

    def test_second_questioning_diagnosis_opens_dispute(self):
        task = self._lineage_with_prior_questioning()
        opened = runner._maybe_open_dispute(
            self.db, self.project, dict(task), "code_verify",
            task["last_error"],
            "the six branches are not literal call sites; the quantity "
            "check is a proxy that does not match the real call graph",
            "deepseek-v4.1-flash")
        self.assertTrue(opened)
        row = self.db.execute(
            "SELECT replan_requested, last_error FROM tasks WHERE id='new1'"
        ).fetchone()
        self.assertEqual(row["replan_requested"], 0)
        self.assertTrue(row["last_error"].startswith("ACCEPTANCE_DISPUTE:"))
        summary = self.db.execute(
            "SELECT summary FROM events WHERE task_id='new1' AND "
            "stage='problem_solve' ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("contract dispute", summary)
        self.assertIn("dispute", summary)

    def test_first_questioning_diagnosis_does_not_open_dispute(self):
        task = self.add_blocked_prereq(last_error="TASK_ERROR: verify exit 1")
        opened = runner._maybe_open_dispute(
            self.db, self.project, dict(task), "code_verify",
            task["last_error"],
            "the quantity check is a proxy that does not match the real "
            "call graph",
            "deepseek-v4.1-flash")
        self.assertFalse(opened)
        row = self.db.execute(
            "SELECT replan_requested FROM tasks WHERE id='b1'"
        ).fetchone()
        self.assertEqual(row["replan_requested"], 0)

    def test_open_dispute_forces_pending_task_blocked(self):
        # _open_acceptance_dispute must force status blocked, not assume
        # the task is already blocked: a fresh pending task carrying the
        # same disputed contract (fe3c, created by a planner already in
        # flight when the 29a8-0 dispute opened) was flagged with the
        # marker but stayed pending until its status was fixed.
        task = self.add_task(tid="fresh", title="fresh task",
                             status="pending")
        runner._open_acceptance_dispute(
            self.db, 1, dict(task), "same disputed contract")
        row = self.db.execute(
            "SELECT status, replan_requested, last_error FROM tasks "
            "WHERE id='fresh'").fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["replan_requested"], 0)
        self.assertTrue(row["last_error"].startswith("ACCEPTANCE_DISPUTE:"))

    def test_disputed_contract_task_matches_same_verify_cmd(self):
        contract = "cd frontend && test \"$(grep -c x f)\" -ge 3"
        self.add_task(tid="old", title="old", verify_cmd=contract,
                      status="blocked")
        self.db.execute(
            "UPDATE tasks SET last_error='ACCEPTANCE_DISPUTE: counts "
            "disputed' WHERE id='old'")
        same = self.add_task(tid="new", title="new", verify_cmd=contract,
                             status="pending")
        self.assertTrue(runner._disputed_contract_task(
            self.db, 1, dict(same)))
        other = self.add_task(tid="other", title="other",
                              verify_cmd="true", status="pending")
        self.assertFalse(runner._disputed_contract_task(
            self.db, 1, dict(other)))
        # The disputed task itself is not its own match.
        old = self.db.execute(
            "SELECT * FROM tasks WHERE id='old'").fetchone()
        self.assertFalse(runner._disputed_contract_task(
            self.db, 1, dict(old)))

    def test_dispatch_refuses_fresh_task_with_disputed_contract(self):
        contract = "cd frontend && test \"$(grep -c x f)\" -ge 3"
        self.add_task(tid="old", title="old", verify_cmd=contract,
                      status="blocked")
        self.db.execute(
            "UPDATE tasks SET last_error='ACCEPTANCE_DISPUTE: counts "
            "disputed' WHERE id='old'")
        self.add_task(tid="new", title="new", verify_cmd=contract,
                      status="pending")
        dispatched = runner.dispatch_project(self.db, self.project)
        self.assertTrue(dispatched)
        row = self.db.execute(
            "SELECT status, last_error FROM tasks WHERE id='new'"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertTrue(row["last_error"].startswith("ACCEPTANCE_DISPUTE:"))
        codes = self.db.execute(
            "SELECT count(*) FROM events WHERE task_id='new' AND "
            "stage='code'").fetchone()[0]
        self.assertEqual(codes, 0)

    def test_arbitrate_contract_parses_verdict(self):
        fake = FakeAdvisorClient({
            "gpt-6.2-astra": '{"action": "fix", "reason": "the quantity '
            'requirement does not match the call graph; two sites cover '
            'six branches via a shared helper", "narrow": {"verify_cmd": '
            '"cd frontend && npm test", "prompt_add": "verify the six '
            'paths"}}',
        })
        with patch.dict(runner.CFG, {"coder_heavy": "gpt-6.2-astra"}):
            verdict = runner.arbitrate_contract(fake, "evidence text")
        self.assertEqual(verdict["action"], "fix")
        self.assertIn("does not match", verdict["reason"])
        self.assertEqual(verdict["narrow"]["verify_cmd"],
                         "cd frontend && npm test")
        self.assertEqual(fake.calls[0][1], "final")

    def test_arbitrate_contract_unparseable_returns_skip(self):
        fake = FakeAdvisorClient({"gpt-6.2-astra": "not json at all"})
        with patch.dict(runner.CFG, {"coder_heavy": "gpt-6.2-astra"}):
            verdict = runner.arbitrate_contract(fake, "evidence text")
        self.assertEqual(verdict["action"], "skip")
        self.assertIn("unparseable", verdict["reason"])


if __name__ == "__main__":
    unittest.main()
