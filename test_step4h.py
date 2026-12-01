import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients as llm
import runner


def ok_response(*args, **kwargs):
    return {
        "_http_status": 200,
        "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                  "prompt_tokens_details": {},
                  "opencode": {"list_cost": 0.01, "allowance": 0}},
        "choices": [{"message": {"content": "OK"}}],
    }


class Step4hTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Step 4h")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Step 4h goal\n")
        self.arch = self.cwd / "ARCHITECTURE.md"
        self.arch.write_text("Architecture\n")
        runner.git(self.cwd, "add", "GOAL.md", "ARCHITECTURE.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        with patch.object(db, "STATE", self.state):
            self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.arch)),
        )
        self.project = self.db.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.enterContext(patch.object(runner, "STATE", self.state))
        self.enterContext(patch.object(llm, "STATE", self.state))

    def add_spend(self, amount, task_id=None, days_ago=0):
        if days_ago:
            day = datetime.now(timezone.utc).date() - timedelta(days=days_ago)
            ts = day.isoformat() + " 12:00:00"
            self.db.execute(
                "INSERT INTO events(ts,list_cost,task_id) VALUES(?,?,?)",
                (ts, amount, task_id))
        else:
            self.db.execute(
                "INSERT INTO events(list_cost,task_id) VALUES(?,?)",
                (amount, task_id))

    def test_soft_cap_blocks_new_task(self):
        self.add_spend(5.0)
        client = llm.Clients(self.db, self.project, "new_task")
        with patch.object(llm, "request") as send:
            with self.assertRaisesRegex(llm.Failure, "^BUDGET_EXCEEDED$"):
                client.call("deepseek-v4.1-flash", "code", "probe", go=True)
            send.assert_not_called()

    def test_in_flight_task_penetrates_soft_cap(self):
        self.add_spend(5.0, task_id="running_task")
        client = llm.Clients(self.db, self.project, "running_task")
        with patch.object(llm, "request", side_effect=ok_response) as send:
            self.assertEqual(
                client.call("deepseek-v4.1-flash", "code", "probe", go=True), "OK")
            send.assert_called_once()

    def test_hard_cap_blocks_in_flight(self):
        self.add_spend(6.5, task_id="running_task")
        client = llm.Clients(self.db, self.project, "running_task")
        with patch.object(llm, "request") as send:
            with self.assertRaisesRegex(llm.Failure, "^BUDGET_EXCEEDED$"):
                client.call("deepseek-v4.1-flash", "code", "probe", go=True)
            send.assert_not_called()

    def test_free_call_allowed_over_cap(self):
        self.add_spend(5.5)
        client = llm.Clients(self.db, self.project, "new_task")
        with patch.object(llm, "request", side_effect=ok_response) as send:
            self.assertEqual(
                client.call("hy4-flash-free", "code", "probe", go=True), "OK")
            send.assert_called_once()

    def test_next_day_deduction(self):
        self.add_spend(5.60, days_ago=1)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 4.40, places=2)
        self.assertAlmostEqual(hard, 5.90, places=2)
        self.add_spend(4.30)
        with patch.object(llm, "request", side_effect=ok_response):
            client = llm.Clients(self.db, self.project, "new5a")
            self.assertEqual(
                client.call("deepseek-v4.1-flash", "code", "probe", go=True), "OK")
        self.add_spend(0.08)
        with patch.object(llm, "request") as send:
            client = llm.Clients(self.db, self.project, "new5b")
            with self.assertRaisesRegex(llm.Failure, "^BUDGET_EXCEEDED$"):
                client.call("deepseek-v4.1-flash", "code", "probe", go=True)
            send.assert_not_called()

    def test_no_deduction_when_under(self):
        self.add_spend(3.00, days_ago=1)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 5.00, places=2)
        self.assertAlmostEqual(hard, 6.50, places=2)

    def test_gap_day_clears_deduction(self):
        self.add_spend(5.60, days_ago=2)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 5.00, places=2)
        self.assertAlmostEqual(hard, 6.50, places=2)

    def test_overdraft_chain(self):
        self.add_spend(5.60, days_ago=2)
        self.add_spend(4.80, days_ago=1)
        soft, hard = llm.effective_caps(self.db)
        self.assertAlmostEqual(soft, 4.60, places=2)
        self.assertAlmostEqual(hard, 6.10, places=2)


if __name__ == "__main__":
    unittest.main()
