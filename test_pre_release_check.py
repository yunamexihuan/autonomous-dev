"""Pre-release desensitization check tests (2026-12-02 user decision).

Independent acceptance evidence for the release gate: the script must
PASS a clean tree, FAIL (closed) a tree that contains a forbidden value
or a secret-shaped pattern or a non-placeholder sensitive field, and
FAIL when the values file is missing -- without ever printing a matched
value. The clearly fictional test fixture must stay allowed.
"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "scripts" / "pre-release-check.sh"
ALLOWLIST = Path(__file__).resolve().parent / "scripts" / "pre-release-allowlist.txt"
FIXTURE = "sk-testtesttesttesttesttesttesttesttest"
# The planted key for the negative test is assembled at runtime from
# short parts on purpose: embedding the full fake key as a literal
# would make this file itself fail the pre-release check it tests.
PLANTED_KEY = "sk-" + "abcdefghij" + "1234567890"


class TestPreReleaseCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        (self.tree / "config.json").write_text(json.dumps(
            {"ssk_machine_id": "YOUR_SSK_MACHINE_ID", "planner_model": "glm-5.3"}))
        (self.tree / "README.md").write_text("# public notes\n")
        self.values = self.tmp / "values.txt"
        self.values.write_text("m_plantedmachineid123\nfolder-planted-drive-id\n")

    def _run(self, values=None, extra_files=None):
        if extra_files:
            for name, content in extra_files.items():
                p = self.tree / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(content)
        proc = subprocess.run(
            ["sh", str(SCRIPT), str(self.tree),
             str(values if values is not None else self.values), str(ALLOWLIST)],
            capture_output=True, text=True, timeout=60)
        return proc

    def test_clean_tree_passes(self):
        proc = self._run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("result=PASS", proc.stdout)

    def test_fictional_fixture_is_allowed(self):
        proc = self._run(extra_files={"test_p0_fixes.py": f"secret = '{FIXTURE}'\n"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("result=PASS", proc.stdout)

    def test_planted_value_fails_and_value_is_not_printed(self):
        proc = self._run(extra_files={"leak.txt": f"id is m_plantedmachineid123 here\n"})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("result=FAIL", proc.stdout)
        self.assertNotIn("m_plantedmachineid123", proc.stdout)
        self.assertNotIn("m_plantedmachineid123", proc.stderr)

    def test_planted_pattern_fails(self):
        proc = self._run(extra_files={"leak.py": f"key = '{PLANTED_KEY}'\n"})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("result=FAIL", proc.stdout)
        self.assertNotIn(PLANTED_KEY, proc.stdout)

    def test_real_field_value_fails(self):
        (self.tree / "config.json").write_text(json.dumps(
            {"ssk_machine_id": "m_plantedmachineid123"}))
        proc = self._run()
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("result=FAIL", proc.stdout)
        self.assertNotIn("m_plantedmachineid123", proc.stdout)

    def test_missing_values_file_fails_closed(self):
        proc = self._run(values=self.tmp / "does-not-exist.txt")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("result=PASS", proc.stdout)


if __name__ == "__main__":
    unittest.main()
