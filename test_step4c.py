import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients as llm
import runner


class Step4cTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Step 4c")
        runner.git(self.cwd, "commit", "-qm", "Initial commit", "--allow-empty")
        self.src = self.cwd / "src"
        self.src.mkdir()
        with patch.object(db, "STATE", self.state):
            self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute("INSERT INTO projects(id,cwd) VALUES(1,?)", (str(self.cwd),))
        self.project = self.db.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.enterContext(patch.object(runner, "STATE", self.state))
        self.enterContext(patch.object(llm, "STATE", self.state))
        # P0-03 03E: the unattended window is off by default in tests, so a
        # task that exhausts its retries never reads the production window.
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))

    def make_cache(self):
        cache = self.src / "__pycache__"
        cache.mkdir()
        (cache / "x.pyc").touch()
        (cache / "marker").touch()

    def run_task(self, verify_cmd, extra_file=None):
        # P0-04 §1: the mock must accept the same call signature as the
        # real Clients.call (scope_ok passes go=True); a TypeError from
        # the mock must not be swallowed as a model failover.
        def code(*args, **kwargs):
            self.src.mkdir(parents=True, exist_ok=True)
            (self.src / "text_stats.py").write_text("def count_words(s):\n    return len(s.split())\n")
            if extra_file:
                (self.cwd / extra_file).touch()

        runner.insert(self.db, 1, "tests", 0, "count_words", dict(
            title="Count words", tier="high", prompt="Implement count_words",
            allowed_files=["src/text_stats.py"], verify_cmd=verify_cmd,
        ))
        task = self.db.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()
        with patch.object(runner.Clients, "call", side_effect=code), patch.object(
            runner.Clients, "audit",
            return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}',
        ):
            runner.task(self.db, self.project, task)
        return self.db.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()

    def test_changes_filters_bytecode(self):
        self.make_cache()
        (self.src / "legacy.pyc").touch()
        (self.src / "legacy.pyo").touch()
        (self.src / "keep__pycache__.py").touch()
        (self.src / "keep.pyc.txt").touch()
        self.assertEqual(runner.changes(self.cwd), {"src/keep__pycache__.py", "src/keep.pyc.txt"})

    def test_verify_import_with_existing_and_new_cache(self):
        self.make_cache()
        task = self.run_task(
            """python3 -E -c 'from src.text_stats import count_words; assert count_words("two words") == 2'"""
        )
        self.assertTrue(list((self.src / "__pycache__").glob("text_stats.*.pyc")))
        self.assertEqual(task["status"], "done")
        self.assertIsNone(task["last_error"])
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM events WHERE summary='TASK_ERROR: verify scope violation'"
        ).fetchone())

    def test_code_detects_unauthorized_file(self):
        task = self.run_task("true", extra_file="unauthorized.py")
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["last_error"], "TASK_ERROR: scope violation")

    def test_verify_failure_keeps_exit_code_with_temporary_file(self):
        task = self.run_task("touch report.json; exit 7")
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["last_error"], "TASK_ERROR: verify exit 7")


if __name__ == "__main__":
    unittest.main()
