"""D4 consecutive-planning-failure tests (2026-12-02 user decision).

Independent acceptance evidence for D4 only: (a) an identical budget
precheck is not retried (no attempt reserved, project paused budget
class); (b) three consecutive varied planning failures route into the
advisor + pause path.
"""
import unittest
from unittest.mock import patch

import llm_clients as llm
import runner
from llm_clients import Failure
from test_dynamic_quota import QuotaBase


class TestD4PlanningFailures(QuotaBase):
    def _plan_raising(self, exc):
        def _call(self_client, model, stage, prompt, go=False):
            raise exc
        with patch.object(llm.Clients, "call", _call):
            with self.assertRaises(Failure):
                runner.plan(self.db, self.project())

    def test_identical_budget_precheck_is_not_retried(self):
        self._plan_raising(Failure("L2_BUDGET_EXCEEDED"))
        self.assertEqual(self.counts()["gross"], 1)
        # Second identical attempt: no reservation, no new failure event,
        # and the planner must not be called at all.
        with patch.object(llm.Clients, "call",
                          side_effect=AssertionError("planner must not be called")):
            self.assertFalse(runner.plan(self.db, self.project()))
        self.assertEqual(self.counts()["gross"], 1)
        self.assertEqual(len(self.db.execute(
            "SELECT 1 FROM events WHERE stage='plan_failure'").fetchall()), 1)
        skipped = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_precheck_skipped'").fetchone()
        self.assertIsNotNone(skipped)
        p = self.project()
        self.assertEqual(p["status"], "paused")
        self.assertEqual(runner.pause_class(self.db, p), "budget")

    def test_three_consecutive_failures_pause_with_advisor(self):
        # Three consecutive non-transport failures (the model keeps
        # returning empty responses -- category model_call) must route
        # into the advisor + pause path. Pure transport failures are
        # deliberately excluded: they have their own tested retry regime
        # (refunds + caps, R4), and pausing on them would break it.
        self._plan_raising(Failure("empty architecture response"))
        self._plan_raising(Failure("empty architecture response"))
        self._plan_raising(Failure("empty architecture response"))
        p = self.project()
        self.assertEqual(p["status"], "paused")
        row = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_failures_paused'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("3 consecutive", row[0])
        self.assertEqual(self.counts()["gross"], 3)

    def test_transport_failures_do_not_trigger_d4_pause(self):
        # R4: transport failures retry under the refund/cap regime;
        # three of them must NOT pause the project (that would break
        # test_attempt_cap_bounds_transport_failures, which expects 9
        # transport attempts to be allowed).
        self._plan_raising(Failure("PLATFORM_ERROR"))
        self._plan_raising(Failure("PLATFORM_ERROR"))
        self._plan_raising(Failure("PLATFORM_ERROR"))
        self.assertEqual(self.project()["status"], "active")
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM events WHERE stage='plan_failures_paused'").fetchone())


if __name__ == "__main__":
    unittest.main()
