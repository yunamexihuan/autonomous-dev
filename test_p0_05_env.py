"""P0-05 §3 regression tests: deterministic pre-dispatch environment
preflight, plus the §5 L2-bound support (the bound itself lives in
test_p0_04.py test_14).

Every model call is mocked. No production task, database or config is
touched: each test uses an isolated temp STATE directory and a temp git
repo. No test makes a real model API call.
"""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import envcheck
import llm_clients as llm
import mcp_server
import runner


class EnvcheckUnitTests(unittest.TestCase):
    def setUp(self):
        self.bindir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tool = self.bindir / "wails3"
        self.tool.write_text("#!/bin/sh\necho 'v3.0.0-alpha2.106'\n")
        self.tool.chmod(self.tool.stat().st_mode | stat.S_IXUSR)

    def test_missing_tool(self):
        self.assertEqual(
            envcheck.check_tool({"tool": "no-such-tool-xyz"}, path=str(self.bindir)),
            "tool missing: no-such-tool-xyz")

    def test_version_match(self):
        self.assertIsNone(envcheck.check_tool(
            {"tool": "wails3", "version": "v3.0.0-alpha2.106",
             "version_arg": "version"}, path=str(self.bindir)))

    def test_version_mismatch(self):
        err = envcheck.check_tool(
            {"tool": "wails3", "version": "v3.0.0-alpha2.105",
             "version_arg": "version"}, path=str(self.bindir))
        self.assertIn("version mismatch", err)
        self.assertIn("v3.0.0-alpha2.106", err)

    def test_workspace_missing(self):
        self.assertIn("workdir missing",
                      envcheck.check_workspace("/definitely/not/a/dir"))

    def test_disk_low(self):
        class Usage:
            total = 10 ** 9
            used = 10 ** 9 - 10 * 1024 * 1024
            free = 10 * 1024 * 1024

        with patch.object(envcheck.shutil, "disk_usage", return_value=Usage()):
            err = envcheck.check_workspace(str(self.bindir))
        self.assertIn("disk low", err)


class PreflightTaskTests(unittest.TestCase):
    """Integration: runner.task() runs the preflight before any model
    call, and a disk-full verify never consumes a coding retry."""

    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "P0-05")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Test goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        for module in (db, runner, llm, mcp_server):
            self.enterContext(patch.object(module, "STATE", self.state))
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))
        self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md")))
        self.project = self.db.execute(
            "SELECT * FROM projects WHERE id=1").fetchone()
        self.bindir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def fake_wails3(self, version):
        tool = self.bindir / "wails3"
        tool.write_text(f"#!/bin/sh\necho '{version}'\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        return str(tool)

    def run_task(self, task_id, env_requires, verify_cmd, files=None):
        calls = []

        def fake(client_self, model, stage, dynamic=None, *args, **kwargs):
            calls.append((model, stage))
            if stage == "code":
                for rel, content in (files or {}).items():
                    path = self.cwd / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content, encoding="utf-8")
                return ""
            if stage == "scope-judge":
                return "YES"
            if stage == "final":
                return json.dumps({"action": "skip", "reason": "test",
                                   "narrow": {}})
            raise AssertionError("unexpected stage: " + str(stage))

        item = dict(title=task_id, tier="normal", prompt="Do " + task_id,
                    allowed_files=["src/**"], verify_cmd=verify_cmd)
        if env_requires is not None:
            item["env_requires"] = env_requires
        runner.insert(self.db, 1, "tests", 0, task_id, item)
        task = self.db.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        # `with`, not enterContext: the patches must exit when this run
        # ends so a later phase of the same test can patch again.
        with (patch.object(runner.Clients, "call", autospec=True,
                           side_effect=fake),
              patch.object(runner.Clients, "audit",
                           return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}')):
            runner.task(self.db, self.project, task)
        row = self.db.execute(
            "SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return row, calls

    def events(self, task_id, stage=None):
        sql = ("SELECT * FROM events WHERE project_id=1 AND task_id=? "
               + ("AND stage=?" if stage else ""))
        args = (task_id,) + ((stage,) if stage else ())
        return self.db.execute(sql, args).fetchall()

    def test_a_missing_cli_zero_model_calls(self):
        # A: required CLI missing -> blocked, zero model requests, no
        # retry consumed, no Astra, env_blocked event kept as evidence.
        real_which = envcheck.shutil.which

        def which(tool, path=None):
            return None if tool == "wails3" else real_which(tool, path=path)

        with patch.object(envcheck.shutil, "which", side_effect=which):
            row, calls = self.run_task(
                "need-wails",
                [{"tool": "wails3", "version": "v3.0.0-alpha2.106",
                  "version_arg": "version"}],
                "true")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["codex_retries"], 0)
        self.assertEqual(row["astra_used"], 0)
        self.assertEqual(calls, [])
        self.assertTrue(row["last_error"].startswith("ENV_BLOCKED: tool missing: wails3"))
        self.assertEqual(len(self.events("need-wails", "env_blocked")), 1)

    def test_b_version_mismatch_zero_model_calls(self):
        # B: CLI present at the wrong version -> same: blocked, zero
        # model requests.
        fake_path = self.fake_wails3("v3.0.0-alpha2.105")
        real_which = envcheck.shutil.which

        def which(tool, path=None):
            return fake_path if tool == "wails3" else real_which(tool, path=path)

        with patch.object(envcheck.shutil, "which", side_effect=which):
            row, calls = self.run_task(
                "wrong-wails",
                [{"tool": "wails3", "version": "v3.0.0-alpha2.106",
                  "version_arg": "version"}],
                "true")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["codex_retries"], 0)
        self.assertEqual(calls, [])
        self.assertIn("version mismatch", row["last_error"])
        self.assertEqual(len(self.events("wrong-wails", "env_blocked")), 1)

    def test_c_verify_disk_full_no_coding_retry(self):
        # C: verify fails with an explicit disk-full error -> blocked at
        # once after exactly one coding attempt, no retry consumed, no
        # Astra adjudication. One attempt is 3 "code" calls (glm, then
        # deepseek, then Sol failover inside run_coder); without the
        # fix the task would loop for 3 attempts (9 calls, retries 2).
        row, calls = self.run_task(
            "disk-full", None,
            "printf 'No space left on device\\n'; exit 1")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["codex_retries"], 0)
        self.assertEqual(row["astra_used"], 0)
        self.assertEqual(len([c for c in calls if c[1] == "code"]), 3)
        self.assertEqual([c for c in calls if c[1] == "final"], [])
        self.assertIn("No space left on device", row["last_error"])
        self.assertEqual(len(self.events("disk-full", "env_blocked")), 1)
        self.assertEqual(len(self.events("disk-full", "arbiter")), 0)

    def test_d_reopen_after_env_fix_keeps_history(self):
        # D: env-blocked task reopened with one explicit resolve, then
        # runs normally once the tool is fixed; the env_blocked event
        # stays in the history.
        real_which = envcheck.shutil.which

        def missing(tool, path=None):
            return None if tool == "wails3" else real_which(tool, path=path)

        with patch.object(envcheck.shutil, "which", side_effect=missing):
            row, calls = self.run_task(
                "fix-me",
                [{"tool": "wails3", "version": "v3.0.0-alpha2.106",
                  "version_arg": "version"}],
                "true")
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(calls, [])
        self.assertEqual(
            mcp_server.resolve_blocked("fix-me", "retry", "wails3 installed"),
            "retry")
        row = self.db.execute(
            "SELECT * FROM tasks WHERE id='fix-me'").fetchone()
        self.assertEqual(row["status"], "pending")
        # Re-run runner.task on the pending row. The stored declaration
        # is still wails3 v3.0.0-alpha2.106, and the real wails3 is on
        # the ambient PATH at that version, so the preflight passes now.
        task = self.db.execute(
            "SELECT * FROM tasks WHERE id='fix-me'").fetchone()
        calls2 = []

        def fake2(client_self, model, stage, dynamic=None, *args, **kwargs):
            calls2.append((model, stage))
            if stage == "code":
                return ""
            if stage == "scope-judge":
                return "YES"
            raise AssertionError("unexpected stage: " + str(stage))

        # Point the lookup at the real wails3 explicitly: the ambient
        # test PATH does not include ~/.local/bin, so an unpatched
        # lookup would report it missing for an unrelated reason.
        real_which = envcheck.shutil.which
        real_wails3 = os.path.expanduser("~/.local/bin/wails3")

        def found(tool, path=None):
            return real_wails3 if tool == "wails3" else real_which(tool, path=path)

        with (patch.object(runner.Clients, "call", autospec=True,
                           side_effect=fake2),
              patch.object(runner.Clients, "audit",
                           return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}'),
              patch.object(envcheck.shutil, "which", side_effect=found)):
            runner.task(self.db, self.project, task)
        row = self.db.execute(
            "SELECT * FROM tasks WHERE id='fix-me'").fetchone()
        # The reopened run used the real wails3 (preflight reads the
        # stored declaration), so it reached the coder and finished.
        self.assertEqual(row["status"], "done")
        self.assertGreater(len([c for c in calls2 if c[1] == "code"]), 0)
        self.assertEqual(len(self.events("fix-me", "env_blocked")), 1)


if __name__ == "__main__":
    unittest.main()
