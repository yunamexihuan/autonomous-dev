import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import db
import llm_clients as llm
import runner


class Step4bTests(unittest.TestCase):
    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = workspace / "repo"
        self.cwd.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "test@localhost")
        self.git("config", "user.name", "Step 4b")
        self.goal = self.cwd / "GOAL.md"
        self.arch = self.cwd / "ARCHITECTURE.md"
        self.goal.write_text("Test goal\n")
        self.git("add", "GOAL.md")
        self.git("commit", "-qm", "Initial commit")
        with patch.object(db, "STATE", workspace):
            self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.arch)),
        )

    def git(self, *args):
        return runner.git(self.cwd, *args)

    def project(self):
        return self.db.execute("SELECT * FROM projects WHERE id=1").fetchone()

    def plan(self):
        return runner.plan(self.db, self.project())

    def task_count(self):
        return self.db.execute("SELECT count(*) FROM tasks").fetchone()[0]

    def assert_uncounted(self):
        project = self.project()
        self.assertEqual(project["plan_rounds_today"], 0)
        self.assertIsNone(project["last_plan_date"])
        self.assertEqual(self.task_count(), 0)

    def queued_plan(self):
        tasks = [
            dict(title=f"Task {i}", tier="normal", prompt="Test", allowed_files=[], verify_cmd="true")
            for i in range(6)
        ]
        return json.dumps(dict(direction="ON_TRACK", tasks=tasks))

    def test_request_timeout(self):
        self.assertEqual(llm.CFG["go_request_timeout_sec"], 300)
        spec = SimpleNamespace(loader=Mock())
        connector = SimpleNamespace(
            add_surrogate_to_request=Mock(), CREDENTIAL=None, ALLOWED_HOSTS=(),
        )
        for configured, expected in ((300, 300), (None, 300), (123, 123)):
            with self.subTest(configured=configured), patch.dict(llm.CFG):
                if configured is None:
                    del llm.CFG["go_request_timeout_sec"]
                else:
                    llm.CFG["go_request_timeout_sec"] = configured
                response = io.BytesIO(b"{}")
                response.status = 200
                with (
                    patch.object(llm.importlib.util, "spec_from_file_location", return_value=spec),
                    patch.object(llm.importlib.util, "module_from_spec", return_value=connector),
                    patch.object(llm.urllib.request, "build_opener") as build_opener,
                ):
                    opener = build_opener.return_value
                    opener.open.return_value = response
                    self.assertEqual(llm.request("/models", "test", direct=True), {"_http_status": 200})
                    self.assertEqual(opener.open.call_args.kwargs["timeout"], expected)

    def test_timeout_enters_cooldown(self):
        client = llm.Clients(self.db, self.project())
        model = llm.CFG["planner_model"]
        with patch.object(llm, "request", side_effect=TimeoutError("read timed out")) as send:
            for _ in range(2):
                with self.assertRaisesRegex(llm.Failure, "^PLATFORM_ERROR$"):
                    client.call(model, "L2", "Test", go=True)
            send.assert_called_once()
        health = self.db.execute("SELECT * FROM model_health WHERE model_key=?", (model,)).fetchone()
        self.assertGreater(client.cooldown(model), 0)
        self.assertEqual(health["consecutive_429"], 1)
        self.assertEqual(health["last_error"], "TimeoutError: read timed out")

    def test_three_failed_plans_then_success(self):
        # Transport failures consume a reserved attempt each (bounded by the
        # daily attempt cap) but do not grow the no-output streak: the plan
        # never completed. The mutual backup fires once per attempt, so each
        # of the 3 failed plans makes 3 model calls (planner + deepseek +
        # free-model fallback).
        with patch.object(llm.Clients, "call", side_effect=llm.Failure("PLATFORM_ERROR")) as call:
            for _ in range(3):
                with self.assertRaisesRegex(llm.Failure, "^PLATFORM_ERROR$"):
                    self.plan()
                self.assert_uncounted()
                self.assertEqual(self.project()["plan_no_output_streak"], 0)
            self.assertEqual(call.call_count, 9)
        with patch.object(llm.Clients, "call", return_value=self.queued_plan()):
            self.assertTrue(self.plan())
        self.assertEqual(self.task_count(), 6)
        self.assertEqual(self.project()["plan_rounds_today"], 1)

    def test_invalid_plan_counts_attempt_and_streak(self):
        # P0-02 R1.1: an INVALID_SCHEMA plan IS counted -- the attempt was
        # reserved before dispatch, and the completed-but-unproductive plan
        # grows the no-output streak. Only the *successful-rounds* counter
        # stays at zero (that is what "uncounted" used to mean).
        with patch.object(llm.Clients, "call", return_value="{}"):
            with self.assertRaisesRegex(llm.Failure, "^INVALID_SCHEMA$"):
                self.plan()
        self.assert_uncounted()
        self.assertEqual(self.project()["plan_attempts_today"], 1)
        self.assertEqual(self.project()["plan_no_output_streak"], 1)
        row = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_schema_error'").fetchone()
        self.assertIsNotNone(row)
        self.assertIn("invalid", row[0].lower())

    def test_failed_insert_rolls_back_plan(self):
        self.db.execute("""
            CREATE TRIGGER fail_second_task BEFORE INSERT ON tasks WHEN NEW.seq=1
            BEGIN SELECT RAISE(ABORT, 'test insert failure'); END
        """)
        with patch.object(llm.Clients, "call", return_value=self.queued_plan()):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "test insert failure"):
                self.plan()
        self.assert_uncounted()

    def test_all_done_starts_new_day_at_one(self):
        self.db.execute("UPDATE projects SET last_plan_date='2000-01-01',plan_rounds_today=6")
        # ALL_DONE needs a completion basis (P0-03 03C): one done task.
        self.db.execute("""INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
          allowed_files_json,verify_cmd,status) VALUES('done-one',1,'tests',0,'Done one',
          'normal','Done','[]','true','done')""")
        # P0-04 §5(d): the done task must carry the HEAD commit, or the
        # acceptance evidence cannot be tied to the current delivery.
        head = self.git("rev-parse", "HEAD").decode().strip()
        self.db.execute("UPDATE tasks SET commit_sha=? WHERE id='done-one'", (head,))
        with patch.object(llm.Clients, "call", return_value='{"direction":"ALL_DONE","tasks":[]}'):
            self.assertTrue(self.plan())
        self.assertEqual(self.project()["plan_rounds_today"], 1)
        self.assertEqual(self.project()["status"], "done")
        self.assertEqual(self.task_count(), 1)

    def test_architecture_commit_only_on_first_plan(self):
        initial_head = self.git("rev-parse", "HEAD")
        with patch.object(llm.Clients, "call", return_value=self.queued_plan()):
            self.assertTrue(self.plan())
            first_head = self.git("rev-parse", "HEAD")
            self.assertNotEqual(first_head, initial_head)
            self.assertNotIn("ARCHITECTURE.md", self.arch.read_text())
            # P0-02 R1.2: a second plan while tasks are pending is forbidden
            # (construction first), so the queued tasks are completed first
            # and only then is the next plan dispatched.
            self.db.execute("UPDATE tasks SET status='done'")
            self.assertTrue(self.plan())
        self.assertEqual(self.git("rev-parse", "HEAD"), first_head)
        self.assertEqual(self.project()["plan_rounds_today"], 2)
        self.assertFalse(runner.changes(self.cwd))


if __name__ == "__main__":
    unittest.main()
