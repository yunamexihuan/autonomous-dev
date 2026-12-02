"""D1 counting-consistency tests (2026-12-02 user decision).

Independent acceptance evidence for D1 only: the refund's day must be
recorded by the real record path, so diagnose_stall reads the same
net/refunds as the quota gate (previously: refunds always 0, net =
gross -- the 9/6 display bug).
"""
import unittest

import runner
from test_dynamic_quota import QuotaBase, _utc_today


class TestD1Counting(QuotaBase):
    def test_refund_writes_plan_refund_date(self):
        # The missing write: production code never set plan_refund_date.
        allowed, attempt_id = self.reserve()
        self.assertTrue(allowed)
        self.record(attempt_id, "productive")
        p = self.project()
        self.assertEqual(p["plan_refunds_today"], 1)
        self.assertEqual(p["plan_refund_date"], _utc_today())

    def test_transport_refund_writes_plan_refund_date(self):
        allowed, attempt_id = self.reserve()
        self.assertTrue(allowed)
        self.record(attempt_id, "transport")
        p = self.project()
        self.assertEqual(p["plan_refunds_today"], 1)
        self.assertEqual(p["plan_refund_date"], _utc_today())

    def test_diagnose_stall_matches_gate_nine_six(self):
        # Reproduction of the 2026-12-02 9/6 day through the real
        # reserve/record path: 3 transport refunds + 6 empty attempts
        # = gross 9, refunds 3, net 6. diagnose_stall must report the
        # same numbers the gate enforces (net 6/6, refunds 3), not
        # net 9/6, refunds 0.
        for _ in range(3):
            allowed, attempt_id = self.reserve()
            self.assertTrue(allowed)
            self.record(attempt_id, "transport")
        for _ in range(6):
            # Empty plans trip the output fuse at streak 2 and pause the
            # project; an operator unblock (status back to active) is
            # what lets the day continue -- same as the real unblock
            # events on 2026-12-02.
            self.db.execute("UPDATE projects SET status='active' WHERE id=1")
            allowed, attempt_id = self.reserve()
            self.assertTrue(allowed)
            self.record(attempt_id, "empty")
        c = self.counts()
        self.assertEqual(c["gross"], 9)
        self.assertEqual(c["refunds"], 3)
        self.assertEqual(c["net"], 6)
        # The gate refuses the 10th attempt at net 6/6.
        self.db.execute("UPDATE projects SET status='active' WHERE id=1")
        allowed, _ = self.reserve()
        self.assertFalse(allowed)
        # diagnose_stall agrees with the gate.
        kind, msg = runner.diagnose_stall(self.db, 1)
        self.assertEqual(kind, "planning_exhausted")
        self.assertIn("net 6/6", msg)
        self.assertIn("refunds 3", msg)


if __name__ == "__main__":
    unittest.main()
