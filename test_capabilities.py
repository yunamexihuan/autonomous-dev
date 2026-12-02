# test_capabilities.py -- 受控验收能力授权 (GPT 2026-12-01 裁决二、三)
#
# 正向测试：能力 3 模板匹配、能力 4 结构化规格执行通过。
# 拒绝测试：目录穿越、非法参数、测试入口篡改、工具异常退出、不存在的
# 测试文件、零测试通过。重点：工具异常 / 缺失文件 / 空输出绝不能误判为成功。

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import capabilities
from llm_clients import Failure

REPO = Path(__file__).resolve().parent


def _make_fixture():
    """Minimal frontend fixture: approved test script, one passing test
    file, one clean source file."""
    tmp = Path(tempfile.mkdtemp(prefix="captest-"))
    (tmp / "frontend" / "tests").mkdir(parents=True)
    (tmp / "frontend" / "src").mkdir(parents=True)
    (tmp / "frontend" / "package.json").write_text(json.dumps({
        "name": "captest",
        "scripts": {"test": capabilities.APPROVED_TEST_SCRIPT},
    }))
    (tmp / "frontend" / "tests" / "sample.test.ts").write_text(
        'import test from "node:test";\nimport assert from "node:assert";\n'
        'test("one", () => { assert.equal(1 + 1, 2); });\n'
        'test("two", () => { assert.ok(true); });\n')
    (tmp / "frontend" / "src" / "clean.ts").write_text(
        "export const greeting = 'hello world';\n")
    return tmp


class CapabilityTemplateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _make_fixture()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_cap3_template_matches_valid_file(self):
        cmd = "cd frontend && node --test tests/sample.test.ts"
        self.assertTrue(capabilities.match_test_file_template(cmd, str(self.tmp)))
        self.assertTrue(capabilities.is_allowed_verify(cmd, ["cd frontend && npx tsc --noEmit"], str(self.tmp)))

    def test_cap3_template_with_tsc_prefix(self):
        cmd = "cd frontend && npx tsc --noEmit && node --test tests/sample.test.ts"
        self.assertTrue(capabilities.match_test_file_template(cmd, str(self.tmp)))

    def test_cap3_npm_test_run_does_not_match(self):
        # `npm test -- --run` is NOT a capability 3 template: node --test
        # ignores --run and runs the full suite (verified 2026-12-01).
        cmd = "cd frontend && npm test -- --run tests/sample.test.ts"
        self.assertFalse(capabilities.match_test_file_template(cmd, str(self.tmp)))

    def test_cap3_rejects_nonexistent_file(self):
        cmd = "cd frontend && node --test tests/nope.test.ts"
        self.assertFalse(capabilities.match_test_file_template(cmd, str(self.tmp)))
        self.assertFalse(capabilities.is_allowed_verify(cmd, [], str(self.tmp)))

    def test_cap3_rejects_directory_traversal(self):
        for bad in ("tests/../secret.test.ts", "tests/../../etc/passwd.test.ts",
                    "/etc/passwd.test.ts", "tests/a;rm -rf x.test.ts",
                    "tests/a|cat.test.ts", "tests/a$(id).test.ts"):
            with self.subTest(bad=bad):
                cmd = f"cd frontend && node --test {bad}"
                self.assertFalse(capabilities.match_test_file_template(cmd, str(self.tmp)))

    def test_cap3_rejects_symlink_escape(self):
        outside = Path(tempfile.mkdtemp(prefix="captest-out-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "evil.test.ts").write_text('test("x",()=>{});\n')
        link = self.tmp / "frontend" / "tests" / "evil.test.ts"
        link.symlink_to(outside / "evil.test.ts")
        cmd = "cd frontend && node --test tests/evil.test.ts"
        self.assertFalse(capabilities.match_test_file_template(cmd, str(self.tmp)))

    def test_exact_allowlist_still_works(self):
        self.assertTrue(capabilities.is_allowed_verify(
            "cd frontend && npx tsc --noEmit",
            ["cd frontend && npx tsc --noEmit"], str(self.tmp)))
        self.assertTrue(capabilities.is_allowed_verify(
            "cd frontend && npm test",
            ["cd frontend && npm test"], str(self.tmp)))

    def test_arbitrary_shell_rejected(self):
        for bad in ("cd frontend && npm test; rm -rf /",
                    "cd frontend && grep -r foo src | head",
                    "cd frontend && node --test tests/*.test.ts",
                    "echo hi"):
            with self.subTest(bad=bad):
                self.assertFalse(capabilities.is_allowed_verify(bad, [], str(self.tmp)))


class CapabilitySpecTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _make_fixture()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _spec_cmd(self, spec):
        return capabilities.SPEC_PREFIX + json.dumps(spec)

    def test_run_test_file_spec_executes_and_passes(self):
        spec = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "run_test_file", "file": "frontend/tests/sample.test.ts"}),
            str(self.tmp))
        ev = capabilities.execute_capability(spec, str(self.tmp))
        self.assertEqual(ev["result"], "pass")
        self.assertEqual(ev["counts"]["pass"], 2)
        self.assertEqual(ev["counts"]["fail"], 0)

    def test_run_test_file_spec_zero_tests_is_failure(self):
        (self.tmp / "frontend" / "tests" / "empty.test.ts").write_text(
            'import test from "node:test";\n')
        spec = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "run_test_file", "file": "frontend/tests/empty.test.ts"}),
            str(self.tmp))
        with self.assertRaises(Failure):
            capabilities.execute_capability(spec, str(self.tmp))

    def test_file_contains_pass_and_fail(self):
        good = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "file_contains", "file": "frontend/src/clean.ts",
                            "pattern": "hello"}),
            str(self.tmp))
        self.assertEqual(
            capabilities.execute_capability(good, str(self.tmp))["result"], "pass")
        bad = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "file_contains", "file": "frontend/src/clean.ts",
                            "pattern": "goodbye"}),
            str(self.tmp))
        with self.assertRaises(Failure):
            capabilities.execute_capability(bad, str(self.tmp))

    def test_content_count_at_least(self):
        spec = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "content_count_at_least",
                            "file": "frontend/src/clean.ts",
                            "pattern": "hello", "min_count": 1}),
            str(self.tmp))
        self.assertEqual(
            capabilities.execute_capability(spec, str(self.tmp))["count"], 1)
        spec2 = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "content_count_at_least",
                            "file": "frontend/src/clean.ts",
                            "pattern": "hello", "min_count": 2}),
            str(self.tmp))
        with self.assertRaises(Failure):
            capabilities.execute_capability(spec2, str(self.tmp))

    def test_spec_rejects_unknown_type_and_bad_params(self):
        for bad in ({"type": "rm_rf", "file": "x"},
                    {"type": "run_test_file"},
                    {"type": "run_test_file", "file": "frontend/tests/sample.test.ts",
                     "extra": 1},
                    {"type": "content_count_at_least",
                     "file": "frontend/src/clean.ts", "pattern": "x",
                     "min_count": -1},
                    {"type": "file_contains", "file": "frontend/src/clean.ts",
                     "pattern": "["}):
            with self.subTest(bad=bad):
                with self.assertRaises(Failure):
                    capabilities.parse_capability_spec(self._spec_cmd(bad), str(self.tmp))

    def test_spec_rejects_traversal_and_missing_file(self):
        for bad_file in ("frontend/tests/../src/clean.ts",
                         "../outside.test.ts", "/abs/path.test.ts",
                         "frontend/tests/missing.test.ts"):
            with self.subTest(bad_file=bad_file):
                with self.assertRaises(Failure):
                    capabilities.parse_capability_spec(
                        self._spec_cmd({"type": "run_test_file", "file": bad_file}),
                        str(self.tmp))

    def test_spec_rejects_invalid_json(self):
        with self.assertRaises(Failure):
            capabilities.parse_capability_spec(capabilities.SPEC_PREFIX + "{not json", str(self.tmp))

    def test_capability_script_is_generated_python(self):
        spec = capabilities.parse_capability_spec(
            self._spec_cmd({"type": "run_test_file", "file": "frontend/tests/sample.test.ts"}),
            str(self.tmp))
        src = capabilities.capability_script(spec)
        self.assertIn("subprocess.run(['node', '--test'", src)
        self.assertNotIn("/bin/sh", src)
        # The generated script actually runs and passes in the fixture.
        script = self.tmp / "verify_check.py"
        script.write_text(src)
        done = subprocess.run(["python3", str(script)], cwd=str(self.tmp),
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("CAPABILITY_PASS", done.stdout)


class TscCapabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _make_fixture()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _spec(self, fname="frontend/src/clean.ts"):
        return capabilities.parse_capability_spec(
            capabilities.SPEC_PREFIX + json.dumps(
                {"type": "tsc_no_diag", "file": fname}),
            str(self.tmp))

    def test_tsc_clean_passes(self):
        with mock.patch.object(capabilities, "_run_tsc", return_value=(0, "", "")):
            ev = capabilities.execute_capability(self._spec(), str(self.tmp))
        self.assertEqual(ev["result"], "pass")
        self.assertEqual(ev["diagnostics"], 0)

    def test_tsc_diag_in_target_file_fails(self):
        out = "frontend/src/clean.ts(1,1): error TS2304: Cannot find name 'x'.\n"
        with mock.patch.object(capabilities, "_run_tsc", return_value=(2, out, "")):
            with self.assertRaises(Failure):
                capabilities.execute_capability(self._spec(), str(self.tmp))

    def test_tsc_failure_without_target_file_still_fails(self):
        # tsc failed but the output never mentions the target file: the
        # check must fail closed, never pass on "cannot prove clean".
        out = "frontend/src/other.ts(3,1): error TS2304: Cannot find name 'y'.\n"
        with mock.patch.object(capabilities, "_run_tsc", return_value=(2, out, "")):
            with self.assertRaises(Failure):
                capabilities.execute_capability(self._spec(), str(self.tmp))

    def test_tsc_tool_cannot_run_is_failure_not_success(self):
        with mock.patch.object(capabilities, "_run_tsc",
                               side_effect=Failure("capability: tsc tool cannot run")):
            with self.assertRaises(Failure):
                capabilities.execute_capability(self._spec(), str(self.tmp))

    def test_tsc_missing_file_is_failure(self):
        with self.assertRaises(Failure):
            self._spec("frontend/src/missing.ts")


class TestEntryTamperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _make_fixture()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_approved_test_script_passes(self):
        capabilities.check_test_entry(str(self.tmp))  # no raise

    def test_tampered_test_script_rejected(self):
        pkg = self.tmp / "frontend" / "package.json"
        data = json.loads(pkg.read_text())
        data["scripts"]["test"] = "node --test tests/*.test.ts --force-pass"
        pkg.write_text(json.dumps(data))
        with self.assertRaises(Failure):
            capabilities.check_test_entry(str(self.tmp))

    def test_missing_package_json_rejected(self):
        (self.tmp / "frontend" / "package.json").unlink()
        with self.assertRaises(Failure):
            capabilities.check_test_entry(str(self.tmp))


class ParseNodeTestOutputTests(unittest.TestCase):
    def test_counts_parsed(self):
        counts = capabilities.parse_node_test_output(
            "ℹ pass 196\nℹ fail 0\nℹ cancelled 0\nℹ skipped 0\nℹ todo 0\n")
        self.assertEqual(counts["pass"], 196)
        self.assertEqual(counts["fail"], 0)

    def test_empty_output_is_failure(self):
        with self.assertRaises(Failure):
            capabilities.parse_node_test_output("")

    def test_no_counts_is_failure(self):
        with self.assertRaises(Failure):
            capabilities.parse_node_test_output("Could not find 'tests/x.test.ts'\n")


class RequiresGitMetadataTests(unittest.TestCase):
    """SSK work copies never contain .git, so any `git` invocation in a
    verify command is guaranteed to fail there (2026-12-02)."""

    def test_git_commands_detected(self):
        for cmd in (
            "git status",
            "rg -q 'PublicationPage' frontend/src && git diff --check HEAD -- frontend/src",
            'test -z "$(git status --porcelain)"',
            'cd frontend && test "$(git diff --name-only HEAD | wc -l)" -eq 2',
            "git archive --output=\"x.tar\" HEAD",
            "(git rev-parse HEAD)",
        ):
            with self.subTest(cmd=cmd):
                self.assertTrue(capabilities.requires_git_metadata(cmd))

    def test_non_git_commands_not_flagged(self):
        for cmd in (
            "rg -q 'PublicationPage' frontend/src",
            "cd frontend && npm ci && npx tsc --noEmit && npm test",
            "echo git",
            "rg -q git frontend/src",
            "",
        ):
            with self.subTest(cmd=cmd):
                self.assertFalse(capabilities.requires_git_metadata(cmd))


if __name__ == "__main__":
    unittest.main()
