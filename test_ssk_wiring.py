"""Runner wiring tests for the SSK provider (trial round).

Offline only: the SSK provider is driven through
runner.trigger_acceptance and runner.poll_acceptance with a
FakeSSKTransport (from test_ssk_provider) and an isolated temp STATE
+ temp git repo. No test starts the real ssk, executes real candidate
code, or touches the production database or config.
"""
import time
import unittest
from unittest.mock import patch

import ci
import llm_clients as llm
import runner
from llm_clients import Failure
from test_autonomous_v1 import V1Base
from test_ssk_provider import FakeSSKTransport

VERIFY = "cd frontend && npx tsc --noEmit"  # in ci_verify_allowlist
MACHINE = "m_test"


class SSKWiringTests(V1Base):
    def setUp(self):
        super().setUp()
        # A frontend layout, tracked, so _tracked_files returns it and
        # the setup step (npm ci) is derived from the verify command.
        (self.cwd / "frontend" / "src").mkdir(parents=True)
        (self.cwd / "frontend" / "package.json").write_text('{"name": "app"}\n')
        (self.cwd / "frontend" / "src" / "App.tsx").write_text(
            "export const App = 1;\n")
        runner.git(self.cwd, "add", "frontend")
        runner.git(self.cwd, "commit", "-qm", "Add frontend fixture")
        self.head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.transport = FakeSSKTransport(self.state / "machine")
        self.set_autonomous()
        self.task = self._add_ssk_task()
        # A second pending task in the same batch keeps batch_complete
        # false, so the success path does not invoke the Reviewer:
        # these wiring tests are about the provider, not the review.
        runner.insert(self.db, 1, "b1", 1, "t2", dict(
            title="other", tier="normal", prompt="Do other",
            allowed_files=["frontend/src/App.tsx"], verify_cmd=VERIFY))
        # The ssk config gate, on for most tests (individual tests
        # turn parts of it off).
        self.enterContext(patch.dict(runner.CFG, {
            "ci_provider": "ssk", "ssk_provider_enabled": True,
            "ssk_machine_id": MACHINE}))

    def _add_ssk_task(self, status="waiting_ci"):
        runner.insert(self.db, 1, "b1", 0, "t1", dict(
            title="task", tier="normal", prompt="Do task",
            allowed_files=["frontend/src/App.tsx"], verify_cmd=VERIFY))
        self.db.execute("UPDATE tasks SET status=?, commit_sha=? WHERE id=?",
                        (status, self.head, "t1"))
        return self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()

    def test_gate_off_refuses_trigger(self):
        with patch.dict(runner.CFG, {"ssk_provider_enabled": False}):
            with self.assertRaises(Failure) as ctx:
                runner.trigger_acceptance(self.db, self.project, self.task,
                                          self.head)
            self.assertIn("SSK_NOT_ENABLED", str(ctx.exception))

    def test_gate_off_refuses_dispatch(self):
        # A pending task + autonomous mode + the gate off: the dispatch
        # guard refuses and logs a throttled alarm, before any model
        # work starts.
        with patch.dict(runner.CFG, {"ssk_provider_enabled": False}):
            self.db.execute("UPDATE tasks SET status='pending' WHERE id='t1'")
            self.assertFalse(runner.dispatch_project(self.db, self.project))
            row = self.db.execute(
                "SELECT 1 FROM events WHERE project_id=1 "
                "AND stage='ssk_not_enabled'").fetchone()
            self.assertIsNotNone(row)

    def test_poll_success_finishes_task(self):
        self.transport.scenario = {
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "export const App = 2;\n"},
            "logs": ("tsc ok\n", "")}
        runner.poll_acceptance(self.db, transport=self.transport)
        row = self.db.execute(
            "SELECT status, ci_status, ci_run_id FROM tasks WHERE id='t1'"
        ).fetchone()
        self.assertEqual(row[0], "done")
        self.assertEqual(row[1], "success")
        self.assertTrue(row[2].startswith("ssk:"))
        rec = ci._ssk_load(self.state, row[2])
        self.assertFalse(rec["verified"])
        self.assertEqual(rec["trust"], "unconfirmed")
        self.assertEqual(rec["diff"]["changed"], ["frontend/src/App.tsx"])
        self.assertEqual(rec["setup_cmd"], "cd frontend && npm ci")
        self.assertEqual(self.transport.state, "stopped")

    def test_claim_after_record_lost(self):
        self.transport.scenario = {
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "export const App = 2;\n"}}
        run_id = runner.trigger_acceptance(self.db, self.project, self.task,
                                           self.head, transport=self.transport)
        # The dispatch succeeded but the local record was lost before
        # the poll: the recovery claims the run from the machine
        # (status.json + the local manifest) and finishes it.
        accept_id = run_id[len("ssk:"):]
        (self.state / "ci-runs" / (accept_id + ".json")).unlink()
        runner.poll_acceptance(self.db, transport=self.transport)
        row = self.db.execute(
            "SELECT status, ci_status FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(tuple(row), ("done", "success"))

    def test_past_cycle_deadline_cancels(self):
        self.transport.scenario = {"launch": "stalled"}
        with patch.object(llm, "CYCLE_DEADLINE", time.monotonic() - 10):
            runner.poll_acceptance(self.db, transport=self.transport)
        row = self.db.execute(
            "SELECT status, ci_status, ci_run_id, commit_sha FROM tasks WHERE id='t1'").fetchone()
        # A deadline cancellation is a resource failure, not a code
        # failure: the candidate is kept and the task stays waiting_ci
        # so the next wake re-triggers acceptance for the same commit.
        # It never dissolves the gate into done.
        self.assertEqual(row[0], "waiting_ci")
        self.assertIsNone(row[1])
        self.assertIsNone(row[2])
        self.assertEqual(row[3], self.head)

    def test_noncode_failure_keeps_commit(self):
        # The D2 trial lesson: an acceptance failure that is not the
        # candidate's fault (here a transport failure: the return
        # payload exceeds the cap) must not send the task back to the
        # coder. The candidate commit is kept and acceptance is
        # restored for the same commit on the next wake.
        self.transport.scenario = {
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "x" * 500 + "\n"}}
        with patch.object(ci, "SSK_MAX_TOTAL_BYTES", 100):
            runner.poll_acceptance(self.db, transport=self.transport)
        row = self.db.execute(
            "SELECT status, ci_status, ci_run_id, commit_sha FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row[0], "waiting_ci")
        self.assertIsNone(row[1])
        self.assertIsNone(row[2])
        self.assertEqual(row[3], self.head)
        event = self.db.execute(
            "SELECT 1 FROM events WHERE task_id='t1' "
            "AND stage='ci_failed_noncode'").fetchone()
        self.assertIsNotNone(event)
        # No coder re-dispatch: the task never went back to pending.
        self.assertFalse(self.db.execute(
            "SELECT 1 FROM events WHERE task_id='t1' "
            "AND stage='ci_failed'").fetchone())

    def test_noncode_failure_blocks_after_three(self):
        # The same non-code failure for the same commit three times:
        # stop retrying and block, so it cannot loop forever.
        self.transport.scenario = {
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "x" * 500 + "\n"}}
        with patch.object(ci, "SSK_MAX_TOTAL_BYTES", 100):
            for _ in range(3):
                runner.poll_acceptance(self.db, transport=self.transport)
        row = self.db.execute(
            "SELECT status, commit_sha FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row[0], "blocked")
        self.assertEqual(row[1], self.head)
        event = self.db.execute(
            "SELECT 1 FROM events WHERE task_id='t1' "
            "AND stage='ci_blocked_noncode'").fetchone()
        self.assertIsNotNone(event)


if __name__ == "__main__":
    unittest.main()
