import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients as llm
import runner


class Step4gTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Step 4g")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Step 4g goal\n")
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
        # P0-03 03E: the unattended window is off by default in tests; the
        # arbiter tests below turn it on explicitly per test.
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))

    def run_task(self, task_id, allowed_files, verify_cmd, code_actions,
                 arbiter=None, unattended_until="UNSET"):
        calls = []

        def fake(client_self, model, stage, dynamic=None, *args, **kwargs):
            calls.append((model, stage))
            if stage == "code":
                index = len([c for c in calls if c[1] == "code"]) - 1
                files = code_actions[index] if index < len(code_actions) else {}
                for rel, content in files.items():
                    path = self.cwd / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
                return ""
            if stage == "final":
                return json.dumps(arbiter)
            if stage == "scope-judge":
                return "YES"
            raise AssertionError("unexpected stage: " + str(stage))

        runner.insert(self.db, 1, "step4g", 0, task_id, dict(
            # P0-03 03B: these arbiter tests exercise the Sol-first path
            # (complex tasks). The routine (OpenCode-first) path to the
            # arbiter is covered separately in test_p0_03.py.
            title=task_id, tier="high", prompt="Implement " + task_id,
            allowed_files=allowed_files, verify_cmd=verify_cmd,
        ))
        task = self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        self.enterContext(patch.object(runner.Clients, "call", autospec=True, side_effect=fake))
        self.enterContext(patch.object(
            runner.Clients, "audit",
            return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}',
        ))
        if unattended_until != "UNSET":
            self.enterContext(patch.dict(runner.CFG, {"unattended_until": unattended_until}))
        runner.task(self.db, self.project, task)
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone(), calls

    def arbiter_events(self, task_id):
        return self.db.execute(
            "SELECT * FROM events WHERE project_id=? AND task_id=? AND stage='arbiter'",
            (1, task_id),
        ).fetchall()

    def test_unattended_window(self):
        # P0-03 03E: the clock is injected; no case reads the production
        # config or the wall clock. The window is the production value
        # (until 08:00 CST 2026-11-30 = 00:00 UTC), covered before, at,
        # and after its end.
        from datetime import datetime, timezone
        window = "2026-11-30T08:00:00+08:00"
        before = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)
        at_end = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
        after = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)
        self.assertTrue(runner.unattended(window, now=before))
        self.assertFalse(runner.unattended(window, now=at_end))
        self.assertFalse(runner.unattended(window, now=after))
        self.assertFalse(runner.unattended("", now=before))
        self.assertFalse(runner.unattended("not-a-date", now=before))
        self.assertFalse(runner.unattended("2020-01-01T00:00:00+00:00", now=before))
        self.assertTrue(runner.unattended("2999-01-01T00:00:00+00:00", now=before))
        self.assertTrue(runner.unattended("2999-01-01T00:00:00", now=before))
        with patch.dict(runner.CFG, {"unattended_until": "2999-01-01T00:00:00+00:00"}):
            self.assertTrue(runner.unattended(now=before))
        with patch.dict(runner.CFG, {"unattended_until": None}):
            self.assertFalse(runner.unattended(now=before))

    def test_glm_daily_cap_key_ignored(self):
        # P0-05 §5: the per-model daily call cap (max_glm53_calls_per_day)
        # was abolished by the user on 2026-11-29 and removed from
        # config.json. A stale key left in config must be ignored, not
        # re-impose the lock: even 0 ("no calls allowed" under the old
        # rule) must not block a call. The remaining guards are the
        # planning attempt/round caps (6/day), the $1.50 L2 sub-budget
        # and the $5.00/$6.50 totals.
        client = llm.Clients(self.db, self.project)
        for _ in range(10):
            self.db.execute("INSERT INTO events(model) VALUES(?)", (llm.CFG["planner_model"],))

        def ok_response(*args, **kwargs):
            return {
                "_http_status": 200,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "prompt_tokens_details": {},
                          "opencode": {"list_cost": 0.01, "allowance": 0}},
                "choices": [{"message": {"content": "OK"}}],
            }

        with patch.object(llm, "request", side_effect=ok_response) as send:
            self.assertEqual(
                client.call(llm.CFG["planner_model"], "L2", "probe", go=True), "OK")
            send.assert_called_once()
        with patch.dict(llm.CFG, {"max_glm53_calls_per_day": 0}):
            with patch.object(llm, "request", side_effect=ok_response) as send:
                self.assertEqual(
                    client.call(llm.CFG["planner_model"], "L2", "probe", go=True), "OK")
                send.assert_called_once()

    def test_codex_rate_limited_recorded(self):
        client = llm.Clients(self.db, self.project)

        def fake_run_process(argv, cwd, timeout, stage):
            out = argv[argv.index("-o") + 1]
            Path(out).write_text("You've hit your usage limit. Try again at 9:39 PM")
            logpath = Path(llm.STATE) / "logs" / "codex.log"
            logpath.parent.mkdir(parents=True, exist_ok=True)
            with logpath.open("a") as log:
                log.write("You've hit your usage limit. Try again at 9:39 PM\n")
            return 1

        with patch.object(llm, "run_process", side_effect=fake_run_process):
            with self.assertRaisesRegex(llm.Failure, "^CODE_RATE_LIMITED$"):
                client.call(llm.CFG["coder_default"], "code", "probe")
        self.assertGreater(client.cooldown(llm.CFG["coder_default"]), 0)
        rows = self.db.execute(
            "SELECT * FROM events WHERE stage='codex_rate_limited'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["model"], llm.CFG["coder_default"])
        health = self.db.execute(
            "SELECT * FROM model_health WHERE model_key=?",
            (llm.CFG["coder_default"],)).fetchone()
        self.assertEqual(health["consecutive_429"], 1)

    def test_arbiter_skip_in_unattended(self):
        task, calls = self.run_task(
            "arb_skip", ["src/a.py"], "false",
            [{}, {}, {}],
            arbiter={"action": "skip", "reason": "cannot fix", "narrow": {}},
            unattended_until="2999-01-01T00:00:00+00:00",
        )
        self.assertEqual(task["status"], "skipped")
        self.assertTrue(task["last_error"].startswith("arbiter skip: "))
        self.assertEqual(int(task["astra_used"]), 1)
        self.assertEqual([c for c in calls if c[1] == "code"],
                         [(runner.CFG["coder_default"], "code")] * 3)
        final = [c for c in calls if c[1] == "final"]
        self.assertEqual(final, [(runner.CFG["coder_heavy"], "final")])
        self.assertEqual(len(self.arbiter_events("arb_skip")), 1)

    def test_arbiter_fix_retries_once(self):
        task, calls = self.run_task(
            "arb_fix", ["fixed.txt"], "test -f fixed.txt",
            [{}, {}, {}, {"fixed.txt": "fixed\n"}],
            arbiter={"action": "fix", "reason": "write fixed.txt", "narrow": {}},
            unattended_until="2999-01-01T00:00:00+00:00",
        )
        self.assertEqual(task["status"], "done")
        self.assertIsNone(task["last_error"])
        self.assertEqual(int(task["astra_used"]), 1)
        self.assertEqual(len([c for c in calls if c[1] == "code"]), 4)
        self.assertEqual(len([c for c in calls if c[1] == "final"]), 1)

    def test_arbiter_narrow_requeues(self):
        task, calls = self.run_task(
            "arb_narrow", ["src/**"], "false",
            [{"src/b.py": "x\n"}] * 3,
            arbiter={"action": "narrow", "reason": "shrink scope",
                     "narrow": {"allowed_files": ["src/a.py"],
                                "verify_cmd": "test -f src/a.py"}},
            unattended_until="2999-01-01T00:00:00+00:00",
        )
        self.assertEqual(task["status"], "pending")
        self.assertEqual(json.loads(task["allowed_files_json"]), ["src/a.py"])
        self.assertEqual(task["verify_cmd"], "test -f src/a.py")
        self.assertEqual(int(task["codex_retries"]), 0)
        self.assertEqual(int(task["astra_used"]), 1)
        self.assertEqual(len(self.arbiter_events("arb_narrow")), 1)
        self.assertEqual(len([c for c in calls if c[1] == "final"]), 1)

    def test_no_arbiter_outside_window(self):
        task, calls = self.run_task(
            "no_window", ["src/a.py"], "false",
            [{}, {}, {}],
            arbiter={"action": "skip", "reason": "should not run", "narrow": {}},
            unattended_until=None,
        )
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(int(task["astra_used"]), 0)
        self.assertEqual([c for c in calls if c[1] == "final"], [])
        self.assertEqual(len([c for c in calls if c[1] == "code"]), 3)

    def test_scope_violation_never_calls_astra(self):
        task, calls = self.run_task(
            "scope_astra", ["src/a.py"], "true",
            [{"src/a.py": "x\n", ".env": "SECRET=1\n"}] * 3,
            arbiter={"action": "skip", "reason": "should not run", "narrow": {}},
            unattended_until="2999-01-01T00:00:00+00:00",
        )
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["last_error"], "TASK_ERROR: scope violation")
        self.assertEqual(int(task["astra_used"]), 0)
        self.assertEqual([c for c in calls if c[1] == "final"], [])
        self.assertFalse((self.cwd / ".env").exists())


if __name__ == "__main__":
    unittest.main()
