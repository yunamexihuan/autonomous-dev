"""Regression tests for GPT 2026-12-01 decisions: dynamic planning quota
(R1-R5), duplicate-acceptance fix, and duplicate-task governance.

Offline only: isolated temp STATE, no real SSK, no real model calls.
The SSK tests use FakeSSKTransport from test_ssk_provider.
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import db
import ci
import llm_clients as llm
import runner
from llm_clients import Failure
from test_ssk_provider import FakeSSKTransport, _fixture_source, VERIFY, COMMIT


def _utc_today():
    return datetime.now(timezone.utc).date().isoformat()


def _utc_yesterday():
    return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


class QuotaBase(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = workspace / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Quota")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Test goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        self.head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        with patch.object(db, "STATE", workspace):
            self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md")),
        )

    def project(self):
        return self.db.execute("SELECT * FROM projects WHERE id=1").fetchone()

    def reserve(self):
        return runner.reserve_plan_attempt(self.db, 1)

    def record(self, attempt_id, kind):
        runner._record_plan_attempt(self.db, 1, attempt_id, kind)

    def counts(self):
        p = self.project()
        return {
            "gross": p["plan_attempts_today"] or 0,
            "refunds": p["plan_refunds_today"] or 0,
            "net": max(0, (p["plan_attempts_today"] or 0) - (p["plan_refunds_today"] or 0)),
            "rounds": p["plan_rounds_today"] or 0,
            "productive": p["plan_productive_today"] or 0,
            "transport": p["plan_transport_failures_today"] or 0,
            "streak": p["plan_no_output_streak"] or 0,
        }


class TestDynamicQuota(QuotaBase):
    def test_productive_plan_refunds_attempt(self):
        # R1: a productive plan refunds its attempt (net decreases by 1,
        # gross is preserved as the audit trail).
        allowed, attempt_id = self.reserve()
        self.assertTrue(allowed)
        self.assertEqual(self.counts()["gross"], 1)
        self.record(attempt_id, "productive")
        c = self.counts()
        self.assertEqual(c["gross"], 1)
        self.assertEqual(c["refunds"], 1)
        self.assertEqual(c["net"], 0)
        self.assertEqual(c["productive"], 1)
        self.assertEqual(c["streak"], 0)
        # A refunded attempt frees quota: the next reserve is allowed.
        allowed2, _ = self.reserve()
        self.assertTrue(allowed2)

    def test_transport_failure_refunds_attempt_max_three_per_day(self):
        # R3: real transport failures refund the attempt, max 3/day.
        for i in range(4):
            allowed, attempt_id = self.reserve()
            self.assertTrue(allowed, f"reserve {i}")
            self.record(attempt_id, "transport")
        c = self.counts()
        self.assertEqual(c["gross"], 4)
        self.assertEqual(c["refunds"], 3)
        self.assertEqual(c["net"], 1)
        self.assertEqual(c["transport"], 4)
        self.assertEqual(c["streak"], 0)

    def test_empty_and_invalid_plans_do_not_refund(self):
        allowed, a1 = self.reserve()
        self.record(a1, "empty")
        allowed, a2 = self.reserve()
        self.record(a2, "invalid")
        c = self.counts()
        self.assertEqual(c["gross"], 2)
        self.assertEqual(c["refunds"], 0)
        self.assertEqual(c["net"], 2)
        self.assertEqual(c["streak"], 2)

    def test_refund_is_idempotent(self):
        # R1/R3 idempotency: recording the same attempt twice (e.g. a
        # retry after a crash) must refund only once.
        allowed, attempt_id = self.reserve()
        self.assertTrue(allowed)
        self.record(attempt_id, "productive")
        self.record(attempt_id, "productive")
        c = self.counts()
        self.assertEqual(c["refunds"], 1)
        self.assertEqual(c["net"], 0)
        events = self.db.execute(
            "SELECT count(*) FROM events WHERE stage='plan_refund' AND task_id=?",
            (attempt_id,)).fetchone()[0]
        self.assertEqual(events, 1)

    def test_net_cap_six_and_gross_cap_twelve(self):
        # R4: net 6/day, gross 12/day absolute. Disable the output fuse
        # for this test (it would pause the project after 2 empties and
        # mask the quota gate we are exercising).
        with patch.dict(runner.CFG, {"max_plan_no_output_streak": 99}):
            for _ in range(6):
                allowed, attempt_id = self.reserve()
                self.assertTrue(allowed)
                self.record(attempt_id, "empty")
            allowed, _ = self.reserve()
            self.assertFalse(allowed, "net cap 6 must refuse a 7th attempt")
            # Six productive refunds free the net quota again.
            for i in range(6):
                self.record(f"prod-{i}", "productive")
            c = self.counts()
            self.assertEqual(c["refunds"], 6)
            self.assertEqual(c["net"], 0)
            # Now reserves are allowed again, but only up to gross 12.
            # Use transport records for the loop: they do not grow the
            # no-output streak, so the output fuse cannot pause the
            # project mid-test (and refunds are already at the 6/day cap,
            # so no further refund applies).
            for _ in range(6):
                allowed, attempt_id = self.reserve()
                self.assertTrue(allowed)
                self.record(attempt_id, "transport")
            c = self.counts()
            self.assertEqual(c["gross"], 12)
            allowed, _ = self.reserve()
            self.assertFalse(allowed, "gross cap 12 must refuse a 13th attempt")

    def test_day_boundary_resets_stale_counters(self):
        # R5: a stale counter from yesterday must be reset (written back)
        # so a bare read shows 0, not yesterday's value.
        self.db.execute(
            """UPDATE projects SET plan_attempts_today=5,plan_attempt_date=?,
              plan_refunds_today=2,plan_refund_date=?,plan_productive_today=3,
              plan_transport_failures_today=1,plan_rounds_today=4,last_plan_date=? WHERE id=1""",
            (_utc_yesterday(), _utc_yesterday(), _utc_yesterday()))
        allowed, _ = self.reserve()
        self.assertTrue(allowed)
        c = self.counts()
        self.assertEqual(c["gross"], 1)
        self.assertEqual(c["refunds"], 0)
        self.assertEqual(c["productive"], 0)
        self.assertEqual(c["transport"], 0)
        # Note: plan_rounds_today is NOT reset here -- the round counter
        # is date-scoped at read time in _plan (last_plan_date check) and
        # reset by the CASE increment when a round completes on a new day.
        # Only the attempt family is written back by the day reset.
        p = self.project()
        self.assertEqual(p["plan_attempt_date"], _utc_today())

    def test_round_cap_does_not_gate_planning(self):
        # GPT 2026-12-01 final correction: successful planning rounds
        # are counted truthfully but must NOT act as an independent 6/day
        # execution limit. With 6 rounds already done today, _plan must
        # still reach the planner (the model is called) -- the attempt
        # caps (net 6 / gross 12) remain the binding limits.
        self.db.execute(
            "UPDATE projects SET plan_rounds_today=6,last_plan_date=? WHERE id=1",
            (_utc_today(),))
        with patch.object(llm.Clients, "call", return_value=json.dumps(
                {"direction": "ALL_DONE", "tasks": []})) as call:
            runner._plan(self.db, self.project())
            # The planner was reached: the round cap did not refuse it.
            self.assertTrue(call.called)
        # No plan_cap event for the round cap (it no longer gates).
        row = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_cap' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertTrue(row is None or "round cap" not in row[0])


class TestDuplicateAcceptance(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = _fixture_source(self.state / "src")
        self.machine_root = self.state / "machine"
        self.transport = FakeSSKTransport(self.machine_root)
        # The SSK provider path needs a real allowlist entry; use the
        # module VERIFY command (already allowlisted in config).
        self.project_id = 4
        self.task_id = "test-task-1"
        self.commit = COMMIT

    def _record(self, status="success", exit_code=0, verify_cmd=VERIFY,
                input_files=None, input_hash=None, run_id=None):
        accept_id = ci.acceptance_id(self.project_id, self.commit, verify_cmd)
        run_id = run_id or (ci.SSK_RUN_PREFIX + accept_id)
        rec = {
            "run_id": run_id, "provider": "ssk", "accept_id": accept_id,
            "project_id": self.project_id, "task_id": self.task_id,
            "commit_sha": self.commit, "verify_cmd": verify_cmd,
            "allowed_files": ["frontend/src/App.tsx"],
            "build_context": ["frontend/src/App.tsx", "frontend/package.json"],
            "input_sha256": input_hash, "input_files": input_files or [],
            "status": status, "exit_code": exit_code,
            "verified": False, "trust": "unconfirmed",
        }
        (ci._runs_dir(self.state) / f"{accept_id}.json").write_text(json.dumps(rec))
        return rec, accept_id, run_id

    def _trigger(self, verify_cmd=VERIFY):
        return ci.ssk_trigger(
            self.state, self.project_id, self.task_id, self.commit,
            verify_cmd, ["frontend/src/App.tsx"],
            ["frontend/src/App.tsx", "frontend/package.json"],
            self.source, "m_test", self.transport)

    def test_adopt_existing_success(self):
        # A successful run with unchanged inputs is adopted: the same
        # run_id is returned and no new push happens.
        files, input_hash = ci._assemble_workcopy(
            self.source, ["frontend/src/App.tsx"],
            ["frontend/src/App.tsx", "frontend/package.json"],
            self.state / "assemble-probe")
        _, _, run_id = self._record(input_files=files, input_hash=input_hash)
        before = list(self.transport.calls)
        got = self._trigger()
        self.assertEqual(got, run_id)
        # No machine interaction at all: adopt needs no machine.
        self.assertEqual(self.transport.calls, before)

    def test_no_adopt_when_inputs_changed(self):
        # If a source file changed, the input hash no longer matches and
        # the trigger must NOT adopt the old success.
        files, input_hash = ci._assemble_workcopy(
            self.source, ["frontend/src/App.tsx"],
            ["frontend/src/App.tsx", "frontend/package.json"],
            self.state / "assemble-probe")
        _, _, run_id = self._record(input_files=files, input_hash=input_hash)
        (self.source / "frontend" / "src" / "App.tsx").write_text("export const App = 2;\n")
        self.transport.scenario = {"launch": "success"}
        got = self._trigger()
        self.assertEqual(got, run_id)
        # The trigger re-assembled and re-pushed (a fresh run), so the
        # transport was used; the run record was replaced by a pending one.
        self.assertTrue(any(c[0] == "push_folder" for c in self.transport.calls))

    def test_no_adopt_when_verify_cmd_differs(self):
        files, input_hash = ci._assemble_workcopy(
            self.source, ["frontend/src/App.tsx"],
            ["frontend/src/App.tsx", "frontend/package.json"],
            self.state / "assemble-probe")
        self._record(input_files=files, input_hash=input_hash)
        # A different verify_cmd is a different acceptance contract and
        # a different accept_id, so the old success must not be adopted.
        # Use the allowlisted build command (not `npm test`, which would
        # trigger the test-entry tamper check on this minimal fixture).
        other = "cd frontend && npm run build"
        self.transport.scenario = {"launch": "success"}
        got = ci.ssk_trigger(
            self.state, self.project_id, self.task_id, self.commit,
            other, ["frontend/src/App.tsx"],
            ["frontend/src/App.tsx", "frontend/package.json"],
            self.source, "m_test", self.transport)
        self.assertNotEqual(got, ci.SSK_RUN_PREFIX + ci.acceptance_id(
            self.project_id, self.commit, VERIFY))

    def test_in_flight_run_preferred(self):
        # A pending run is claimed (not re-triggered).
        _, _, run_id = self._record(status="pending", exit_code=None)
        got = self._trigger()
        self.assertEqual(got, run_id)

    def test_retrigger_after_failure_uses_fresh_staging(self):
        # A failed run leaves a staging dir with 0444 build-context
        # files. A fresh trigger must NOT fail with PermissionError on
        # those read-only files (the 2026-12-01 verify.yml failure).
        self.transport.scenario = {"launch": "success"}
        first = self._trigger()
        staging = self.state / "ssk-work" / ci.acceptance_id(
            self.project_id, self.commit, VERIFY)
        work = staging / "work"
        self.assertTrue(work.is_dir())
        # Simulate the stale read-only context left by the first assembly.
        ctx = work / "frontend" / "package.json"
        self.assertTrue(ctx.exists())
        # Mark the old run as failed so the trigger must start fresh.
        rec_path = ci._runs_dir(self.state) / f"{ci.acceptance_id(self.project_id, self.commit, VERIFY)}.json"
        rec = json.loads(rec_path.read_text())
        rec["status"] = "failure"
        rec["exit_code"] = 1
        rec_path.write_text(json.dumps(rec))
        # The re-trigger must succeed (fresh staging, no PermissionError).
        got = self._trigger()
        self.assertEqual(got, first)
        self.assertTrue((staging / "work" / "frontend" / "src" / "App.tsx").exists())


class TestDuplicateTaskGovernance(QuotaBase):
    def _plan_with(self, tasks_json):
        with patch.object(llm.Clients, "call", return_value=tasks_json):
            return runner.plan(self.db, self.project())

    def test_done_task_at_head_is_not_recreated(self):
        # §4: a plan that re-creates a task already DONE at the current
        # HEAD is a duplicate; it is skipped and logged, no coder is
        # dispatched for it.
        self.db.execute(
            """INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
              allowed_files_json,verify_cmd,status,commit_sha)
              VALUES('done-1',1,'b',0,'Clear tsc errors','normal','Fix types','[]','true','done',?)""",
            (self.head,))
        plan = json.dumps({"direction": "ON_TRACK", "tasks": [
            {"title": "Clear tsc errors", "tier": "normal", "prompt": "Fix types",
             "allowed_files": [], "verify_cmd": "true"}]})
        self.assertTrue(self._plan_with(plan))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        row = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_duplicate_skipped'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("Clear tsc errors", row[0])

    def test_done_task_is_recreated_when_head_moved(self):
        # When HEAD moved past the done task's commit, the work may have
        # regressed, so the planner may legitimately re-create the task.
        self.db.execute(
            """INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
              allowed_files_json,verify_cmd,status,commit_sha)
              VALUES('done-1',1,'b',0,'Clear tsc errors','normal','Fix types','[]','true','done',?)""",
            (self.head,))
        (self.cwd / "other.txt").write_text("change\n")
        runner.git(self.cwd, "add", "other.txt")
        runner.git(self.cwd, "commit", "-qm", "Move HEAD")
        plan = json.dumps({"direction": "ON_TRACK", "tasks": [
            {"title": "Clear tsc errors", "tier": "normal", "prompt": "Fix types",
             "allowed_files": [], "verify_cmd": "true"}]})
        self.assertTrue(self._plan_with(plan))
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 2)


class TestPlannerInput(QuotaBase):
    def _capture_prompt(self, plan_json):
        prompts = []
        def _call(self_client, model, stage, prompt, go=False):
            prompts.append(prompt)
            return plan_json
        with patch.object(llm.Clients, "call", _call):
            runner.plan(self.db, self.project())
        return "\n".join(prompts)

    def test_blocked_replan_tasks_are_in_prompt_without_events(self):
        # The D3/D5/M1 root cause: replan EVENTS are one-shot (consumed
        # by the first planning round), so a round that does not replace
        # the blocked task loses the request. The blocked task itself
        # (replan_requested=1) must appear in the planner's prompt
        # persistently, even with zero unconsumed replan events.
        self.db.execute(
            """INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
              allowed_files_json,verify_cmd,status,replan_requested,last_error)
              VALUES('blk-1',1,'b',0,'Fix tooltip dep','normal','Install dep','[]','true','blocked',1,'verify failed 3 times')""")
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM events WHERE stage='replan'").fetchone()[0], 0)
        prompt = self._capture_prompt(json.dumps(
            {"direction": "ON_TRACK", "tasks": [
                {"title": "Fix tooltip dep", "tier": "normal", "prompt": "Install dep",
                 "allowed_files": [], "verify_cmd": "true", "replaces": "blk-1"}]}))
        self.assertIn("BLOCKED NEEDS REPLACEMENT blk-1", prompt)
        self.assertIn("Fix tooltip dep", prompt)
        self.assertIn("verify failed 3 times", prompt)

    def test_done_tasks_are_in_prompt_as_already_done(self):
        # The planner must see what is already achieved, so it does not
        # re-create a task (even under a different title) for the same goal.
        self.db.execute(
            """INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
              allowed_files_json,verify_cmd,status,commit_sha)
              VALUES('done-1',1,'b',0,'Clear tsc errors','normal','Fix types','[]','true','done',?)""",
            (self.head,))
        prompt = self._capture_prompt(json.dumps(
            {"direction": "ALL_DONE", "tasks": []}))
        self.assertIn("ALREADY DONE (do not re-create): Clear tsc errors", prompt)
        self.assertIn(self.head[:12], prompt)


if __name__ == "__main__":
    unittest.main()
