"""Acceptance evidence chain regression tests (offline).

Covers the 2026-12-01 D5 follow-up: every verify/acceptance attempt
must be attributable to its task and execution environment, and
history must survive later attempts.
- persist_task_evidence appends one row per attempt (never overwrites)
- each row carries task_id, attempt_id, base/commit SHAs,
  acceptance_id, start/end time, the full exit code, and stdout /
  stderr tails saved separately
- the raw verify.log gets an attribution header per run
- a second attempt for the same task does not erase the first

Each test uses an isolated temp STATE directory and a temp git repo.
No test makes a real model API call, starts ssk, or redeems a Codex
card.
"""
import json
import unittest
from pathlib import Path

import runner
from test_autonomous_v1 import V1Base


class TestEvidenceChain(V1Base):
    def setUp(self):
        super().setUp()
        self.task = self.add_task(tid="t1", title="task",
                                  verify_cmd="false")
        self.db.execute("UPDATE tasks SET base_sha='abc123' WHERE id='t1'")
        self.db.commit()

    def _evidence(self, attempt_id, exit_code=1):
        return {
            "stage": "verify", "command": "false",
            "exit_code": exit_code, "timeout": False,
            "failing_subcommand": "unknown",
            "attempt_id": attempt_id, "base_sha": "abc123",
            "started_at": "2026-12-01T12:00:00+00:00",
            "stdout_tail": ["out line 1"],
            "stderr_tail": ["err line 1"],
            "ts": "2026-12-01T12:00:05+00:00",
        }

    def test_two_attempts_both_preserved(self):
        # A second attempt must not erase the first: the D5 failure
        # was unrecoverable from the log precisely because only the
        # latest evidence survived.
        runner.persist_task_evidence(self.db, "t1", self._evidence("aaa111"))
        runner.persist_task_evidence(self.db, "t1", self._evidence("bbb222"))
        rows = self.db.execute(
            "SELECT attempt_id, exit_code FROM task_evidence "
            "WHERE task_id='t1' ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in rows], ["aaa111", "bbb222"])
        self.assertEqual([r[1] for r in rows], [1, 1])
        # last_evidence still holds only the latest (backward compat).
        latest = json.loads(self.db.execute(
            "SELECT last_evidence FROM tasks WHERE id='t1'").fetchone()[0])
        self.assertEqual(latest["attempt_id"], "bbb222")

    def test_evidence_row_carries_association(self):
        runner.persist_task_evidence(self.db, "t1", self._evidence("aaa111"))
        row = self.db.execute(
            "SELECT task_id, attempt_id, base_sha, started_at, ended_at, "
            "exit_code, stdout_tail, stderr_tail FROM task_evidence "
            "WHERE task_id='t1'").fetchone()
        self.assertEqual(row["task_id"], "t1")
        self.assertEqual(row["attempt_id"], "aaa111")
        self.assertEqual(row["base_sha"], "abc123")
        self.assertEqual(row["started_at"], "2026-12-01T12:00:00+00:00")
        self.assertEqual(row["ended_at"], "2026-12-01T12:00:05+00:00")
        self.assertEqual(row["exit_code"], 1)
        # stdout and stderr are stored separately, not merged.
        self.assertEqual(json.loads(row["stdout_tail"]), ["out line 1"])
        self.assertEqual(json.loads(row["stderr_tail"]), ["err line 1"])

    def test_ci_acceptance_id_recorded(self):
        ev = self._evidence("ccc333", exit_code=0)
        ev["stage"] = "ci_acceptance"
        ev["ci_run_id"] = "vrf-e6da267842"
        ev["commit_sha"] = "e3544c242987"
        runner.persist_task_evidence(self.db, "t1", ev)
        row = self.db.execute(
            "SELECT acceptance_id, commit_sha FROM task_evidence "
            "WHERE attempt_id='ccc333'").fetchone()
        self.assertEqual(row["acceptance_id"], "vrf-e6da267842")
        self.assertEqual(row["commit_sha"], "e3544c242987")

    def test_verify_log_header_written(self):
        logpath = Path(runner.STATE) / "logs" / "verify.log"
        runner._verify_log_header(logpath, "t1", "aaa111",
                                  "2026-12-01T12:00:00+00:00")
        text = logpath.read_text()
        self.assertIn("task=t1", text)
        self.assertIn("attempt=aaa111", text)
        self.assertIn("2026-12-01T12:00:00+00:00", text)

    def test_evidence_lookup_by_attempt(self):
        # From a failed attempt id, the task and its execution
        # environment must be directly locatable.
        runner.persist_task_evidence(self.db, "t1", self._evidence("aaa111"))
        row = self.db.execute(
            "SELECT task_id, base_sha, stage FROM task_evidence "
            "WHERE attempt_id='aaa111'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["task_id"], "t1")
        self.assertEqual(row["base_sha"], "abc123")
        self.assertEqual(row["stage"], "verify")


if __name__ == "__main__":
    unittest.main()
