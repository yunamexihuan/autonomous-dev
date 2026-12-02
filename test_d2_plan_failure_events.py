"""D2 planning-failure classification tests (2026-12-02 user decision).

Independent acceptance evidence for D2 only: each planning failure
leaves a plan_failure event with the right category, and a budget
precheck is never classified as transport.
"""
import json
import unittest
from unittest.mock import patch

import llm_clients as llm
import runner
from llm_clients import Failure
from test_dynamic_quota import QuotaBase

PLAN_JSON = json.dumps({"direction": "ON_TRACK", "tasks": [
    {"title": "T", "tier": "normal", "prompt": "P",
     "allowed_files": [], "verify_cmd": "true"}]})


class TestD2PlanFailureEvents(QuotaBase):
    def _plan_raising(self, exc):
        def _call(self_client, model, stage, prompt, go=False):
            raise exc
        with patch.object(llm.Clients, "call", _call):
            with self.assertRaises(Failure):
                runner.plan(self.db, self.project())

    def _failure_events(self):
        return self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_failure' ORDER BY id").fetchall()

    def test_budget_precheck_is_not_transport(self):
        self._plan_raising(Failure("L2_BUDGET_EXCEEDED"))
        rows = self._failure_events()
        self.assertEqual(len(rows), 1)
        self.assertIn("category=budget_precheck", rows[0][0])
        self.assertNotIn("category=transport", rows[0][0])
        c = self.counts()
        self.assertEqual(c["gross"], 1)
        self.assertEqual(c["refunds"], 0)   # budget never refunds
        self.assertEqual(c["net"], 1)
        self.assertEqual(c["streak"], 0)    # never grows the streak
        self.assertEqual(c["transport"], 0)  # not a transport failure

    def test_transport_failure_classified(self):
        self._plan_raising(Failure("PLATFORM_ERROR"))
        rows = self._failure_events()
        self.assertEqual(len(rows), 1)
        self.assertIn("category=transport", rows[0][0])
        c = self.counts()
        self.assertEqual(c["refunds"], 1)   # transport refunds (first 3/day)
        self.assertEqual(c["net"], 0)
        self.assertEqual(c["transport"], 1)

    def test_invalid_schema_is_model_call(self):
        self._plan_raising(Failure("INVALID_SCHEMA"))
        rows = self._failure_events()
        self.assertEqual(len(rows), 1)
        self.assertIn("category=model_call", rows[0][0])
        schema = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_schema_error'").fetchone()
        self.assertIsNotNone(schema)
        c = self.counts()
        self.assertEqual(c["streak"], 1)    # invalid grows the streak
        self.assertEqual(c["refunds"], 0)

    def test_no_output_leaves_evidence(self):
        # ALL_DONE with unfinished work is rejected: kind empty,
        # category no_output. The pending task is made unclaimable
        # (depends on a blocked task) so _plan runs in repair mode
        # instead of refusing under the construction-first guard.
        self.db.execute(
            """INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
              allowed_files_json,verify_cmd,status,commit_sha)
              VALUES('blocker-1',1,'b',0,'B','normal','PB','[]','true','blocked',NULL)""")
        self.db.execute(
            """INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
              allowed_files_json,verify_cmd,status,commit_sha)
              VALUES('live-1',1,'b',0,'T','normal','P','[]','true','pending',NULL)""")
        self.db.execute(
            "INSERT INTO task_deps(task_id,depends_on_task_id) VALUES('live-1','blocker-1')")
        with patch.object(llm.Clients, "call",
                          return_value=json.dumps({"direction": "ALL_DONE", "tasks": []})):
            self.assertFalse(runner.plan(self.db, self.project()))
        rows = self._failure_events()
        self.assertEqual(len(rows), 1)
        self.assertIn("category=no_output", rows[0][0])


if __name__ == "__main__":
    unittest.main()
