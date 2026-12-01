import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients as llm
import runner

GOOD_DIFF = """--- /dev/null
+++ b/src/text_stats.py
@@ -0,0 +1,2 @@
+def count_words(s):
+    return len(s.split())
"""


def model_of(args):
    first = args[0]
    if isinstance(first, llm.Clients):
        return args[1]
    return first


class Step4iTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "Step 4i")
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
        # P0-03 03E: the unattended window is off by default in tests.
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))
        self.client = llm.Clients(self.db, self.project, "t1")

    def insert_task(self, verify_cmd="true"):
        runner.insert(self.db, 1, "tests", 0, "count_words", dict(
            title="Count words", tier="high", prompt="Implement count_words",
            allowed_files=["src/text_stats.py"], verify_cmd=verify_cmd,
        ))
        return self.db.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()

    def write_code(self, *args, **kwargs):
        self.src.mkdir(parents=True, exist_ok=True)
        (self.src / "text_stats.py").write_text("def count_words(s):\n    return len(s.split())\n")
        return GOOD_DIFF

    def test_config_hungerg_free(self):
        # P0-03 03B: the L0/L1 chain is hy4-flash-free -> beam-free ->
        # deepseek-v4.1-flash. hungerg-free stays a free Go model (and
        # keeps its zero rate), but it is not an L1 auditor. P0-04 §1:
        # routine coding no longer starts at the free models -- the
        # opencode coder chain is glm-5.3 -> deepseek-v4.1-flash.
        rates = runner.CFG["go_budget_rates_per_million"]
        self.assertEqual(rates["hungerg-free"], {"input": 0.0, "output": 0.0})
        self.assertEqual(runner.CFG["auditor_l1_model"], "hy4-flash-free")
        self.assertEqual(runner.CFG["auditor_l1_fallback_models"],
                         ["beam-free", "deepseek-v4.1-flash"])
        self.assertNotIn("hungerg-free", runner.CFG["auditor_l1_fallback_models"])
        self.assertNotIn("hungerg-free", runner.CFG["opencode_coder_models"])
        self.assertEqual(runner.CFG["opencode_coder_models"],
                         ["glm-5.3", "deepseek-v4.1-flash"])

    def test_extract_diff_fence(self):
        text = "Here is the change:\n```diff\n" + GOOD_DIFF + "```\nDone."
        self.assertEqual(runner.extract_diff(text), GOOD_DIFF.strip())

    def test_extract_diff_bare(self):
        self.assertEqual(runner.extract_diff(GOOD_DIFF), GOOD_DIFF.strip())

    def test_extract_diff_no_diff(self):
        self.assertEqual(runner.extract_diff("I cannot do this."), "")

    def test_apply_patch_ok(self):
        ok, err = runner.apply_patch(str(self.cwd), GOOD_DIFF)
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertTrue((self.src / "text_stats.py").is_file())

    def test_apply_patch_bad(self):
        (self.src / "text_stats.py").write_text("def count_words(s):\n    return 0\n")
        bad = """--- a/src/text_stats.py
+++ b/src/text_stats.py
@@ -1,2 +1,2 @@
 def count_words(s):
-    return 999
+    return len(s.split())
"""
        ok, err = runner.apply_patch(str(self.cwd), bad)
        self.assertFalse(ok)
        self.assertTrue(err)
        self.assertEqual((self.src / "text_stats.py").read_text(),
                         "def count_words(s):\n    return 0\n")

    def test_opencode_code_free_first(self):
        # P0-04 §1: routine coding starts at glm-5.3.
        seen = []

        def fake_call(*args, **kwargs):
            seen.append(model_of(args))
            return "```diff\n" + GOOD_DIFF + "```"

        with patch.object(runner.Clients, "call", side_effect=fake_call):
            diff = runner.opencode_code(self.client, str(self.cwd), "mandate", "")
        self.assertEqual(seen, ["glm-5.3"])
        self.assertEqual(diff, GOOD_DIFF.strip())
        self.assertTrue((self.src / "text_stats.py").is_file())

    def test_opencode_code_falls_through_free(self):
        # P0-04 §1: glm-5.3 returns no diff, so the coder falls through
        # to deepseek-v4.1-flash.
        seen = []

        def fake_call(*args, **kwargs):
            model = model_of(args)
            seen.append(model)
            if model == "glm-5.3":
                return "I cannot do this."
            return "```diff\n" + GOOD_DIFF + "```"

        with patch.object(runner.Clients, "call", side_effect=fake_call):
            runner.opencode_code(self.client, str(self.cwd), "mandate", "")
        self.assertEqual(seen, ["glm-5.3", "deepseek-v4.1-flash"])
        self.assertTrue((self.src / "text_stats.py").is_file())

    def test_opencode_code_paid_when_free_fail(self):
        # P0-04 §1: glm-5.3 returns no diff, so the coder falls through
        # to deepseek-v4.1-flash.
        seen = []

        def fake_call(*args, **kwargs):
            model = model_of(args)
            seen.append(model)
            if model == "glm-5.3":
                return "no diff here"
            return "```diff\n" + GOOD_DIFF + "```"

        with patch.object(runner.Clients, "call", side_effect=fake_call):
            runner.opencode_code(self.client, str(self.cwd), "mandate", "")
        self.assertEqual(seen, ["glm-5.3", "deepseek-v4.1-flash"])
        self.assertTrue((self.src / "text_stats.py").is_file())

    def test_opencode_code_budget_not_masked(self):
        def fake_call(*args, **kwargs):
            if model_of(args) == "deepseek-v4.1-flash":
                raise llm.Failure("BUDGET_EXCEEDED")
            return "no diff here"

        with patch.object(runner.Clients, "call", side_effect=fake_call):
            with self.assertRaisesRegex(llm.Failure, "^BUDGET_EXCEEDED$"):
                runner.opencode_code(self.client, str(self.cwd), "mandate", "")

    def test_opencode_code_all_fail(self):
        with patch.object(runner.Clients, "call", return_value="no diff here"):
            with self.assertRaisesRegex(llm.Failure, "^PLATFORM_ERROR$"):
                runner.opencode_code(self.client, str(self.cwd), "mandate", "")

    def test_handover_uses_opencode_when_sol_cooling(self):
        self.db.execute("INSERT OR REPLACE INTO model_health VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)",
                        (runner.CFG["coder_default"], time.time() + 300, 1, 0, "test"))
        task = self.insert_task()
        with patch.object(runner, "opencode_code", side_effect=self.write_code), \
                patch.object(runner.Clients, "call",
                             side_effect=AssertionError("Sol must not be called")), \
                patch.object(runner.Clients, "audit",
                             return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}'):
            runner.task(self.db, self.project, task)
        done = self.db.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()
        self.assertEqual(done["status"], "done")

    def test_handover_uses_sol_when_healthy(self):
        task = self.insert_task()
        with patch.object(runner, "opencode_code",
                          side_effect=AssertionError("opencode must not be called")), \
                patch.object(runner.Clients, "call", side_effect=self.write_code), \
                patch.object(runner.Clients, "audit",
                             return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}'):
            runner.task(self.db, self.project, task)
        done = self.db.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()
        self.assertEqual(done["status"], "done")

    def test_handover_sol_429_falls_through(self):
        task = self.insert_task()

        def sol_429(*args, **kwargs):
            raise llm.Failure("CODE_RATE_LIMITED")

        with patch.object(runner, "opencode_code", side_effect=self.write_code), \
                patch.object(runner.Clients, "call", side_effect=sol_429), \
                patch.object(runner.Clients, "audit",
                             return_value='{"verdict":"PASS","cheating_detected":false,"issues":[]}'):
            runner.task(self.db, self.project, task)
        done = self.db.execute("SELECT * FROM tasks WHERE id='count_words'").fetchone()
        self.assertEqual(done["status"], "done")


if __name__ == "__main__":
    unittest.main()
