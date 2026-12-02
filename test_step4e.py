import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients
import runner


class Step4eTests(unittest.TestCase):
    def setUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Step 4e")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Shadow trial goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")

        for module in (db, runner, llm_clients):
            self.enterContext(patch.object(module, "STATE", state))
        # P0-03 03E: the unattended window is off by default in tests.
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))
        self.connection = db.connect()
        self.addCleanup(self.connection.close)
        self.connection.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path,last_audited_sha) VALUES(1,?,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md"),
             "282c52f790c9ea5216eeec6b6943b7f2e3d46b63"),
        )
        self.project = self.connection.execute("SELECT * FROM projects WHERE id=1").fetchone()

    def test_plan_with_missing_audited_commit_reaches_l2(self):
        # ALL_DONE needs a completion basis (P0-03 03C): one done task.
        runner.insert(self.connection, 1, "tests", 0, "done-one", dict(
            title="Done one", tier="normal", prompt="Done",
            allowed_files=[], verify_cmd="true"))
        self.connection.execute("UPDATE tasks SET status='done' WHERE id='done-one'")
        # P0-04 §5(d): the done task must carry the HEAD commit, or the
        # acceptance evidence cannot be tied to the current delivery.
        head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.connection.execute("UPDATE tasks SET commit_sha=? WHERE id='done-one'", (head,))
        with patch.object(runner.Clients, "call",
                          return_value='{"direction":"ALL_DONE","tasks":[]}') as call:
            self.assertTrue(runner.plan(self.connection, self.project))

        call.assert_called_once()
        model, stage, prompt = call.call_args.args
        self.assertEqual(model, runner.CFG["planner_model"])
        self.assertEqual(stage, "L2")
        self.assertIn("/tmp/", prompt)
        # D3 (2026-12-02): a missing audited commit is treated as no
        # audited baseline (first-takeover overview), not as a
        # root-commit diff -- the old "+Shadow trial goal" assertion
        # encoded the pre-D3 fallback that self-locked planning.
        self.assertIn("FIRST-TAKEOVER OVERVIEW", prompt)
        self.assertIn("Shadow trial goal", prompt)
        self.assertNotIn("+Shadow trial goal", prompt)
        project = self.connection.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.assertEqual(project["status"], "done")
        self.assertEqual(project["last_audited_sha"],
                         runner.git(self.cwd, "rev-parse", "HEAD").decode().strip())

    def test_verify_report_is_removed_and_task_commits(self):
        runner.insert(self.connection, 1, "tests", 0, "export_report", dict(
            title="Export report", tier="high", prompt="Implement export",
            allowed_files=["export.py"],
            verify_cmd="mkdir -p out && echo '{}' > out/report.json && test -s out/report.json",
        ))
        task = self.connection.execute("SELECT * FROM tasks WHERE id='export_report'").fetchone()

        def code(*args):
            (self.cwd / "export.py").write_text("report = {}\n")

        with patch.object(runner.Clients, "call", side_effect=code) as call:
            runner.task(self.connection, self.project, task)

        call.assert_called_once()
        task = self.connection.execute("SELECT * FROM tasks WHERE id='export_report'").fetchone()
        self.assertEqual(task["status"], "done")
        self.assertIsNone(task["last_error"])
        self.assertFalse((self.cwd / "out/report.json").exists())
        self.assertEqual(runner.changes(self.cwd), set())
        self.assertEqual(runner.git(self.cwd, "diff-tree", "--no-commit-id", "--name-only",
                                    "-r", "-z", task["commit_sha"]), b"export.py\0")


if __name__ == "__main__":
    unittest.main()
