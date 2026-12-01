import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients
import runner


class Step4dTests(unittest.TestCase):
    def test_verify_bytecode_is_excluded_from_commit_and_audit(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cwd = state / "repo"
        src = cwd / "src"
        src.mkdir(parents=True)
        runner.git(cwd, "init", "-q")
        runner.git(cwd, "config", "user.email", "test@localhost")
        runner.git(cwd, "config", "user.name", "Step 4d")
        runner.git(cwd, "commit", "-qm", "Initial commit", "--allow-empty")

        self.enterContext(patch.object(db, "STATE", state))
        self.enterContext(patch.object(runner, "STATE", state))
        self.enterContext(patch.object(llm_clients, "STATE", state))
        connection = db.connect()
        self.addCleanup(connection.close)
        connection.execute("INSERT INTO projects(id,cwd) VALUES(1,?)", (str(cwd),))
        project = connection.execute("SELECT * FROM projects WHERE id=1").fetchone()

        source = "src/text_stats.py"
        runner.insert(connection, 1, "tests", 0, "count_words", dict(
            title="Count words", tier="high", prompt="Implement count_words",
            allowed_files=[source],
            verify_cmd="""python3 -E -c 'from src.text_stats import count_words; assert count_words("two words") == 2'""",
        ))
        task = connection.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()

        def code(*args):
            (cwd / source).write_text("def count_words(s):\n    return len(s.split())\n")

        with patch.dict(runner.CFG, {"l1_skip_max_diff_lines": 0}), patch.object(
            runner.Clients, "call", side_effect=code,
        ), patch.object(
            runner.Clients, "audit",
            return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}',
        ) as audit:
            runner.task(connection, project, task)

        task = connection.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()
        self.assertEqual(task["status"], "done")
        self.assertTrue(list((src / "__pycache__").glob("text_stats.*.pyc")))
        self.assertEqual(runner.git(cwd, "ls-tree", "-r", "--name-only", "-z",
                                    task["commit_sha"]), b"src/text_stats.py\0")
        audit.assert_called_once()
        stage, prompt = audit.call_args.args
        self.assertEqual(stage, "L1")
        self.assertIn("diff --git a/src/text_stats.py b/src/text_stats.py", prompt)
        self.assertNotIn("__pycache__", prompt)
        self.assertNotIn(".pyc", prompt)


if __name__ == "__main__":
    unittest.main()
