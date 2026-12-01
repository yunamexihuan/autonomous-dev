import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients as llm
import runner


class Step4fTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Step 4f")
        runner.git(self.cwd, "commit", "-qm", "Initial commit", "--allow-empty")
        self.src = self.cwd / "src"
        self.src.mkdir()
        with patch.object(db, "STATE", self.state):
            self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute("INSERT INTO projects(id,cwd) VALUES(1,?)", (str(self.cwd),))
        self.project = self.db.execute("SELECT * FROM projects WHERE id=1").fetchone()
        self.enterContext(patch.object(db, "STATE", self.state))
        self.enterContext(patch.object(runner, "STATE", self.state))
        self.enterContext(patch.object(llm, "STATE", self.state))
        # P0-03 03E: the unattended window is off by default in tests.
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))

    def run_task(self, task_id, allowed_files, verify_cmd, code_files, scope_verdict="YES"):
        calls = []

        def fake(client_self, model, stage, dynamic=None, *args, **kwargs):
            calls.append((model, stage))
            if stage == "code":
                for rel, content in code_files.items():
                    path = self.cwd / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
                return ""
            if stage == "scope-judge":
                return scope_verdict
            raise AssertionError("unexpected stage: " + str(stage))

        runner.insert(self.db, 1, "step4f", 0, task_id, dict(
            title=task_id, tier="normal", prompt="Implement " + task_id,
            allowed_files=allowed_files, verify_cmd=verify_cmd,
        ))
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        with patch.object(runner.Clients, "call", autospec=True, side_effect=fake), patch.object(
            runner.Clients, "audit",
            return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}',
        ):
            runner.task(self.db, self.project, task)
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone(), calls

    def expansion_events(self, task_id):
        return self.db.execute(
            "SELECT * FROM events WHERE project_id=? AND task_id=? AND stage='L0' "
            "AND summary LIKE 'scope_auto_expanded%'",
            (1, task_id),
        ).fetchall()

    def test_auto_expand_and_continue(self):
        task, calls = self.run_task(
            "auto_expand",
            ["src/text_stats.py"],
            "true",
            {
                "src/text_stats.py": "def count_words(s):\n    return len(s.split())\n",
                "helper.py": "def helper():\n    return True\n",
            },
            "YES",
        )

        self.assertEqual(task["status"], "done")
        self.assertIsNone(task["last_error"])
        self.assertEqual(int(task["codex_retries"]), 0)
        self.assertEqual(int(task["astra_used"]), 0)

        events = self.expansion_events("auto_expand")
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["summary"].startswith("scope_auto_expanded"))

        allowed = set(json.loads(task["allowed_files_json"]))
        self.assertIn("helper.py", allowed)
        self.assertIn("src/text_stats.py", allowed)

        scope_calls = [call for call in calls if call[1] == "scope-judge"]
        self.assertTrue(scope_calls)
        self.assertEqual(scope_calls[0][0], runner.CFG["auditor_l1_model"])

    def test_hard_forbidden_file_rejected_without_scope_judge(self):
        task, calls = self.run_task(
            "hard_forbidden",
            ["src/text_stats.py"],
            "true",
            {
                "src/text_stats.py": "def count_words(s):\n    return len(s.split())\n",
                ".env": "SECRET=1\n",
            },
            "YES",
        )

        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["last_error"], "TASK_ERROR: scope violation")
        self.assertEqual(self.expansion_events("hard_forbidden"), [])
        self.assertEqual([call for call in calls if call[1] == "scope-judge"], [])
        self.assertEqual(runner.changes(self.cwd), set())
        self.assertFalse((self.cwd / ".env").exists())

    def test_scope_judge_no_keeps_original_allowed_files(self):
        task, calls = self.run_task(
            "scope_no",
            ["src/text_stats.py"],
            "true",
            {
                "src/text_stats.py": "def count_words(s):\n    return len(s.split())\n",
                "helper.py": "def helper():\n    return True\n",
            },
            "NO",
        )

        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["last_error"], "TASK_ERROR: scope violation")
        self.assertEqual(self.expansion_events("scope_no"), [])
        self.assertEqual(task["allowed_files_json"], json.dumps(["src/text_stats.py"]))
        self.assertTrue([call for call in calls if call[1] == "scope-judge"])

    def test_allowed_wildcard_accepts_new_file_without_expansion(self):
        task, calls = self.run_task(
            "wildcard",
            ["src/**"],
            "true",
            {"src/new.py": "value = 1\n"},
            "NO",
        )

        self.assertEqual(task["status"], "done")
        self.assertIsNone(task["last_error"])
        self.assertEqual(self.expansion_events("wildcard"), [])
        self.assertEqual([call for call in calls if call[1] == "scope-judge"], [])

    def test_contract_allows_wildcard_and_rejects_unsafe_paths(self):
        valid = dict(
            title="Wildcard task",
            tier="normal",
            prompt="Implement wildcard task",
            allowed_files=["src/**"],
            verify_cmd="true",
        )
        llm.contract(valid)

        with self.assertRaises(ValueError):
            llm.contract(dict(valid, allowed_files=["../evil"]))

        with self.assertRaises(ValueError):
            llm.contract(dict(valid, allowed_files=["/abs"]))


if __name__ == "__main__":
    unittest.main()
