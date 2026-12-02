# capabilities.py -- 受控验收能力授权 (GPT 2026-12-01 裁决二、三)
#
# 从精确命令逐条审批，转变为受控验收能力授权。能力由可信控制层定义，
# 参数有明确类型和边界，不允许任意 shell 执行，候选代码不得自行扩大权限。
#
# 能力清单：
#   1. tsc -- `cd frontend && npx tsc --noEmit`（精确命令，已在 allowlist）
#   2. full_test -- `cd frontend && npm test`（精确命令，已在 allowlist；
#      执行前校验 package.json 的 test 脚本未被篡改，否则授权不适用）
#   3. test_file -- `cd frontend && node --test tests/<file>.test.ts`
#      （模板 + 已验证文件参数。注意：不用 `npm test -- --run`，实测
#      node --test 不认 --run，`npm test -- --run tests/x.test.ts` 会跑
#      全量 196 而非目标文件；`node --test tests/x.test.ts` 才真正只跑
#      该文件 10 项。另：不存在的测试文件 node --test 退出 0，必须解析
#      输出核对测试数量，不能只看 exit 0。）
#   4. 结构化检查 -- verify_cmd 为 `CAPABILITY:<JSON>` 规格，由控制层
#      解释并调用固定工具（subprocess 参数列表 / 程序内确定性检查，
#      不拼 shell）。类型：tsc_no_diag / file_contains /
#      content_count_at_least / run_test_file。
#   5. mktemp 隔离 -- 保留 2 条精确命令，不推广为任意参数化模板。
#
# 安全边界：
# - 不允许模型自由生成任意 shell 命令；只有精确 allowlist、能力 3 模板
#   或结构化能力规格才放行，其余仍拒绝。
# - 参数白名单化：测试文件须已存在于 frontend/tests/ 下；源文件须在
#   frontend/ 下；规范化后仍在授权目录；拒绝目录穿越、符号链接越界、
#   绝对路径与 shell 元字符。
# - 候选代码不得修改验收规则：能力定义只存在控制层；package.json 的
#   test 脚本改动仍需人工审批（改 test 脚本等于改验收语义）。
# - 不把工具异常退出、缺失文件或空输出误判为验收成功。

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from llm_clients import Failure

SPEC_PREFIX = "CAPABILITY:"

# 能力 2 批准的 test 脚本原文（frontend/package.json）。候选代码若改动它，
# 能力 2 的授权不再自动适用（GPT 裁决二·能力 2）。
APPROVED_TEST_SCRIPT = 'node --test "tests/*.test.ts"'

# node --test 输出的计数行，如 "ℹ pass 196" / "ℹ fail 0"。
_COUNT_RE = re.compile(r"^\s*ℹ\s+(pass|fail|cancelled|skipped|todo)\s+(\d+)\s*$", re.M)

# node --test 的逐项结果行，如 "✔ only one (1.02ms)" / "✖ bad (2ms)"。
# 注意：文件本身也会占一行（"✔ tests/x.test.ts (159ms)"），且空测试文件
# 也会报 "ℹ pass 1"——所以不能只看 pass 数，必须数真正的子测试行
# （名称不是 .test.ts 文件路径的行），否则零测试会被误判为通过。
_SUBTEST_RE = re.compile(r"^[✔✖]\s+(.+?)\s+\([\d.]+ms\)\s*$", re.M)


def count_subtests(output: str) -> tuple[int, int]:
    """Count real subtest result lines in `node --test` output, excluding
    the per-file line (whose name is a .test.ts path). Returns
    (passed, failed). A file with no test() calls yields (0, 0) even
    though the summary says 'pass 1'."""
    passed = failed = 0
    for line in (output or "").splitlines():
        m = _SUBTEST_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        if name.endswith(".test.ts"):
            continue
        if line.startswith("✔"):
            passed += 1
        else:
            failed += 1
    return passed, failed

# 能力 3 的 shell 模板：固定前缀 + 已验证的测试文件参数。
# 允许带 tsc 前缀（`cd frontend && npx tsc --noEmit && node --test ...`）
# 或不带（`cd frontend && node --test ...`）。
_TEST_FILE_CMD_RE = re.compile(
    r"^cd frontend && (?:npx tsc --noEmit && )?node --test (tests/[A-Za-z0-9_.\-/]+\.test\.ts)$"
)

# 结构化能力 4 的类型与必需参数。
CAPABILITY_TYPES = {
    "tsc_no_diag": {"file"},
    "file_contains": {"file", "pattern"},
    "content_count_at_least": {"file", "pattern", "min_count"},
    "run_test_file": {"file"},
}


def is_capability_spec(verify_cmd: str) -> bool:
    return isinstance(verify_cmd, str) and verify_cmd.startswith(SPEC_PREFIX)


def validate_test_file(rel: str, cwd: str) -> Path:
    """Validate a test file path: must exist under frontend/tests/, be a
    regular .test.ts file, and stay inside the authorized directory after
    normalization and symlink resolution. Returns the resolved Path."""
    if not isinstance(rel, str) or not rel:
        raise Failure("capability: test file path must be a non-empty string")
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise Failure(f"capability: test file path escapes authorized directory: {rel!r}")
    if any(c in rel for c in (";", "|", "$", "`", "&", "\n", "\r", " ", "'", '"')):
        raise Failure(f"capability: test file path contains forbidden characters: {rel!r}")
    if not rel.startswith("frontend/tests/") or not rel.endswith(".test.ts"):
        raise Failure(f"capability: test file must be frontend/tests/*.test.ts, got {rel!r}")
    base = Path(cwd).resolve()
    target = (base / rel).resolve()
    tests_dir = (base / "frontend" / "tests").resolve()
    if not str(target).startswith(str(tests_dir) + "/"):
        raise Failure(f"capability: test file escapes frontend/tests/: {rel!r}")
    if not target.is_file():
        raise Failure(f"capability: test file does not exist: {rel!r}")
    return target


def validate_source_file(rel: str, cwd: str) -> Path:
    """Validate a source file path: must exist under frontend/, stay inside
    after normalization and symlink resolution."""
    if not isinstance(rel, str) or not rel:
        raise Failure("capability: source file path must be a non-empty string")
    if rel.startswith("/") or ".." in Path(rel).parts:
        raise Failure(f"capability: source file path escapes authorized directory: {rel!r}")
    if any(c in rel for c in (";", "|", "$", "`", "&", "\n", "\r", " ", "'", '"')):
        raise Failure(f"capability: source file path contains forbidden characters: {rel!r}")
    if not rel.startswith("frontend/"):
        raise Failure(f"capability: source file must be under frontend/, got {rel!r}")
    base = Path(cwd).resolve()
    target = (base / rel).resolve()
    frontend_dir = (base / "frontend").resolve()
    if not str(target).startswith(str(frontend_dir) + "/"):
        raise Failure(f"capability: source file escapes frontend/: {rel!r}")
    if not target.is_file():
        raise Failure(f"capability: source file does not exist: {rel!r}")
    return target


def check_test_entry(cwd: str) -> None:
    """能力 2 的防篡改检查：frontend/package.json 的 test 脚本必须等于
    批准的原文，否则能力 2 的授权不再适用。"""
    pkg = Path(cwd) / "frontend" / "package.json"
    try:
        data = json.loads(pkg.read_text())
    except (OSError, ValueError) as exc:
        raise Failure(f"capability: cannot read frontend/package.json: {exc}") from None
    script = (data.get("scripts") or {}).get("test")
    if script != APPROVED_TEST_SCRIPT:
        raise Failure(
            "capability: frontend/package.json test script changed "
            f"({script!r} != approved {APPROVED_TEST_SCRIPT!r}); "
            "full_test authorization does not apply, needs human review")


def parse_node_test_output(output: str) -> dict:
    """Parse `node --test` output into counts. Raises Failure when the
    output carries no counts at all (tool failed, empty output, or a
    nonexistent file that exits 0) -- never treat that as success.
    Also counts real subtests (see count_subtests): the summary 'pass'
    counts the file itself, so a file with no test() calls still says
    pass 1."""
    counts = {}
    for name, num in _COUNT_RE.findall(output or ""):
        counts[name] = int(num)
    if "pass" not in counts or "fail" not in counts:
        raise Failure("capability: node --test output has no pass/fail counts; "
                      "cannot prove any test ran (empty output or tool failure)")
    passed, failed = count_subtests(output)
    counts["subtests_pass"] = passed
    counts["subtests_fail"] = failed
    return counts


def parse_capability_spec(verify_cmd: str, cwd: str) -> dict:
    """Parse and validate a CAPABILITY: JSON spec. Returns the spec dict
    with validated, normalized parameters. Raises Failure on any problem."""
    raw = verify_cmd[len(SPEC_PREFIX):]
    try:
        spec = json.loads(raw)
    except ValueError as exc:
        raise Failure(f"capability: invalid JSON spec: {exc}") from None
    if not isinstance(spec, dict):
        raise Failure("capability: spec must be a JSON object")
    ctype = spec.get("type")
    if ctype not in CAPABILITY_TYPES:
        raise Failure(f"capability: unknown type {ctype!r}; "
                      f"allowed: {sorted(CAPABILITY_TYPES)}")
    required = CAPABILITY_TYPES[ctype]
    missing = required - set(spec)
    if missing:
        raise Failure(f"capability: {ctype} missing params: {sorted(missing)}")
    extra = set(spec) - required - {"type"}
    if extra:
        raise Failure(f"capability: {ctype} unexpected params: {sorted(extra)}")
    out = {"type": ctype}
    # Store repo-root-relative paths in the spec (not resolved absolute
    # paths): the SSK check script and the local executor both derive the
    # frontend-relative test path with rel.replace('frontend/', ''), which
    # breaks on absolute paths.
    if ctype in ("tsc_no_diag", "file_contains", "content_count_at_least"):
        resolved = validate_source_file(str(spec["file"]), cwd)
        out["file"] = str(resolved.relative_to(Path(cwd).resolve()))
    if ctype == "run_test_file":
        resolved = validate_test_file(str(spec["file"]), cwd)
        out["file"] = str(resolved.relative_to(Path(cwd).resolve()))
    if ctype in ("file_contains", "content_count_at_least"):
        pattern = spec["pattern"]
        if not isinstance(pattern, str) or not pattern:
            raise Failure("capability: pattern must be a non-empty string")
        try:
            re.compile(pattern)
        except re.error as exc:
            raise Failure(f"capability: pattern is not valid regex: {exc}") from None
        out["pattern"] = pattern
    if ctype == "content_count_at_least":
        min_count = spec["min_count"]
        if not isinstance(min_count, int) or isinstance(min_count, bool) or min_count < 0:
            raise Failure("capability: min_count must be a non-negative integer")
        out["min_count"] = min_count
    return out


def match_test_file_template(verify_cmd: str, cwd: str) -> bool:
    """能力 3 的 shell 模板匹配：固定 `node --test` 形式 + 已验证的测试
    文件参数。返回 True 当且仅当命令命中模板且文件校验通过。"""
    if not isinstance(verify_cmd, str):
        return False
    m = _TEST_FILE_CMD_RE.match(verify_cmd.strip())
    if not m:
        return False
    try:
        # 命令里的路径是相对 frontend 的（cd frontend 后），校验时补全
        # 为仓库根相对路径 frontend/tests/...。
        validate_test_file("frontend/" + m.group(1), cwd)
    except Failure:
        return False
    return True


def is_allowed_verify(verify_cmd: str, allowlist, cwd: str) -> bool:
    """A verify command is allowed when it is in the exact allowlist, or
    matches the authorized test-file template (capability 3), or is a
    valid structured capability spec (capability 4)."""
    if allowlist and verify_cmd in allowlist:
        return True
    if match_test_file_template(verify_cmd, cwd):
        return True
    if is_capability_spec(verify_cmd):
        try:
            parse_capability_spec(verify_cmd, cwd)
        except Failure:
            return False
        return True
    return False


# `git` as a command word: at the start, after a shell operator, or
# inside $()/backticks. A plain word such as `echo git` or a filename
# containing "git" does not match, so this is not a substring search.
_GIT_CMD_RE = re.compile(r'(^|[;&|()]\s*|`\s*)\bgit\b')


def requires_git_metadata(verify_cmd: str) -> bool:
    """Return True if the verify command invokes `git`.

    SSK work copies never contain .git (the assembler refuses it), so
    any `git` invocation in a verify command is guaranteed to fail on
    SSK. This is a deterministic acceptance-prerequisite check: it
    finds the problem before dispatch instead of after three failed
    SSK runs. No shell is executed; the command text is only scanned.
    """
    return bool(_GIT_CMD_RE.search(verify_cmd or ""))


def _run_tsc(cwd: str) -> tuple[int, str, str]:
    """Run tsc via subprocess parameter list (no shell). Returns
    (returncode, stdout, stderr). Distinguishes 'tool cannot run'
    (FileNotFoundError / non-zero with no output) from 'ran with
    diagnostics' (exit != 0 with output)."""
    frontend = Path(cwd) / "frontend"
    try:
        done = subprocess.run(
            ["npx", "tsc", "--noEmit"], cwd=str(frontend),
            capture_output=True, text=True, timeout=300, errors="replace")
    except FileNotFoundError as exc:
        raise Failure(f"capability: tsc tool cannot run (npx not found): {exc}") from None
    except subprocess.TimeoutExpired:
        raise Failure("capability: tsc timed out after 300s") from None
    return done.returncode, done.stdout, done.stderr


def execute_capability(spec: dict, cwd: str) -> dict:
    """Execute a validated capability spec locally, without shell.
    Returns evidence dict. Raises Failure on any problem; a tool
    failure, missing file or empty output is never success."""
    ctype = spec["type"]
    if ctype == "tsc_no_diag":
        rel = spec["file"]
        target = Path(cwd) / rel
        rc, out, err = _run_tsc(cwd)
        combined = out + err
        if rc == 0 and not combined.strip():
            return {"capability": ctype, "file": rel, "tsc_exit": 0,
                    "diagnostics": 0, "result": "pass"}
        if rc == 0 and combined.strip():
            # tsc exited 0 but printed output: treat any mention of the
            # target file as a remaining diagnostic; other output is
            # unexpected and fails closed.
            if rel in combined or target.name in combined:
                raise Failure(f"capability: {rel} still has TypeScript diagnostics")
            raise Failure("capability: tsc exited 0 but printed unexpected output")
        # tsc exited non-zero: diagnostics exist. Fail when the target
        # file is mentioned; otherwise the failure is a tool/whole-tree
        # problem, still a failure, never a pass.
        if rel in combined or target.name in combined:
            raise Failure(f"capability: {rel} still has TypeScript diagnostics")
        raise Failure(f"capability: tsc failed (exit {rc}); cannot prove {rel} is clean")
    if ctype == "file_contains":
        rel = spec["file"]
        target = Path(cwd) / rel
        try:
            text = target.read_text(errors="replace")
        except OSError as exc:
            raise Failure(f"capability: cannot read {rel}: {exc}") from None
        if not re.search(spec["pattern"], text):
            raise Failure(f"capability: {rel} does not contain {spec['pattern']!r}")
        return {"capability": ctype, "file": rel, "pattern": spec["pattern"],
                "result": "pass"}
    if ctype == "content_count_at_least":
        rel = spec["file"]
        target = Path(cwd) / rel
        try:
            text = target.read_text(errors="replace")
        except OSError as exc:
            raise Failure(f"capability: cannot read {rel}: {exc}") from None
        count = len(re.findall(spec["pattern"], text))
        if count < spec["min_count"]:
            raise Failure(
                f"capability: {rel} contains {spec['pattern']!r} {count} times, "
                f"need >= {spec['min_count']}")
        return {"capability": ctype, "file": rel, "pattern": spec["pattern"],
                "count": count, "min_count": spec["min_count"], "result": "pass"}
    if ctype == "run_test_file":
        rel = spec["file"]
        target = Path(cwd) / rel
        frontend = Path(cwd) / "frontend"
        try:
            done = subprocess.run(
                ["node", "--test", rel.replace("frontend/", "")],
                cwd=str(frontend), capture_output=True, text=True,
                timeout=300, errors="replace")
        except FileNotFoundError as exc:
            raise Failure(f"capability: node tool cannot run: {exc}") from None
        except subprocess.TimeoutExpired:
            raise Failure("capability: node --test timed out after 300s") from None
        counts = parse_node_test_output(done.stdout + done.stderr)
        # 不能只看 pass 数：空测试文件也报 pass 1。必须数到真正的子测试。
        if counts.get("subtests_pass", 0) == 0 and counts.get("subtests_fail", 0) == 0:
            raise Failure(f"capability: {rel} ran zero subtests; cannot prove it ran")
        if counts.get("subtests_fail", 0) != 0 or counts.get("fail", 0) != 0:
            raise Failure(
                f"capability: {rel} has failing tests "
                f"(fail={counts.get('fail')}, subtests_fail={counts.get('subtests_fail')})")
        if done.returncode != 0:
            raise Failure(
                f"capability: node --test exited {done.returncode} for {rel}")
        return {"capability": ctype, "file": rel, "counts": counts,
                "result": "pass"}
    raise Failure(f"capability: unknown type {ctype!r}")


def capability_script(spec: dict) -> str:
    """Generate a Python check script (source) that executes the spec on
    the SSK machine. The script uses only subprocess parameter lists and
    Python file operations -- no shell. It is generated by the trusted
    control layer from validated parameters, never from model text.
    The template is a raw string so regex escapes survive verbatim."""
    payload = json.dumps(spec, ensure_ascii=False)
    template = r'''# Generated by the trusted control layer from a validated
# capability spec. Uses subprocess parameter lists and Python
# file operations only; no shell.
import json, re, subprocess, sys
from pathlib import Path
SPEC = json.loads(__PAYLOAD__)
def fail(msg):
    print('CAPABILITY_FAIL: ' + msg, file=sys.stderr)
    sys.exit(1)
ctype = SPEC['type']
if ctype == 'tsc_no_diag':
    rel = SPEC['file']
    try:
        d = subprocess.run(['npx', 'tsc', '--noEmit'], cwd='frontend',
                           capture_output=True, text=True, timeout=300,
                           errors='replace')
    except FileNotFoundError as e:
        fail(f'tsc tool cannot run: {e}')
    except subprocess.TimeoutExpired:
        fail('tsc timed out after 300s')
    combined = d.stdout + d.stderr
    name = Path(rel).name
    if d.returncode == 0 and not combined.strip():
        print(f'CAPABILITY_PASS tsc_no_diag {rel} diagnostics=0')
    elif rel in combined or name in combined:
        fail(f'{rel} still has TypeScript diagnostics')
    elif d.returncode != 0:
        fail(f'tsc failed (exit {d.returncode}); cannot prove {rel} is clean')
    else:
        fail('tsc exited 0 but printed unexpected output')
elif ctype == 'file_contains':
    rel, pattern = SPEC['file'], SPEC['pattern']
    try:
        text = Path(rel).read_text(errors='replace')
    except OSError as e:
        fail(f'cannot read {rel}: {e}')
    if not re.search(pattern, text):
        fail(f'{rel} does not contain {pattern!r}')
    print(f'CAPABILITY_PASS file_contains {rel} {pattern!r}')
elif ctype == 'content_count_at_least':
    rel, pattern, minimum = SPEC['file'], SPEC['pattern'], SPEC['min_count']
    try:
        text = Path(rel).read_text(errors='replace')
    except OSError as e:
        fail(f'cannot read {rel}: {e}')
    count = len(re.findall(pattern, text))
    if count < minimum:
        fail(f'{rel} contains {pattern!r} {count} times, need >= {minimum}')
    print(f'CAPABILITY_PASS content_count_at_least {rel} count={count}')
elif ctype == 'run_test_file':
    rel = SPEC['file']
    name = rel.replace('frontend/', '')
    try:
        d = subprocess.run(['node', '--test', name], cwd='frontend',
                           capture_output=True, text=True, timeout=300,
                           errors='replace')
    except FileNotFoundError as e:
        fail(f'node tool cannot run: {e}')
    except subprocess.TimeoutExpired:
        fail('node --test timed out after 300s')
    out = d.stdout + d.stderr
    counts = {}
    for m in re.finditer(r'^[ \t]*ℹ[ \t]+(pass|fail|cancelled|skipped|todo)[ \t]+([0-9]+)[ \t]*$', out, re.M):
        counts[m.group(1)] = int(m.group(2))
    if 'pass' not in counts or 'fail' not in counts:
        fail('node --test output has no pass/fail counts; cannot prove any test ran')
    sub_pass = sub_fail = 0
    for line in out.splitlines():
        m = re.match(r'^[✔✖][ \t]+(.+?)[ \t]+\([0-9.]+ms\)[ \t]*$', line)
        if not m or m.group(1).endswith('.test.ts'):
            continue
        if line.startswith('✔'):
            sub_pass += 1
        else:
            sub_fail += 1
    if sub_pass == 0 and sub_fail == 0:
        fail(f'{rel} ran zero subtests; cannot prove it ran')
    if sub_fail != 0 or counts.get('fail', 0) != 0:
        fail(f"{rel} has failing tests (fail={counts.get('fail')}, subtests_fail={sub_fail})")
    if d.returncode != 0:
        fail(f'node --test exited {d.returncode} for {rel}')
    print(f"CAPABILITY_PASS run_test_file {rel} counts={counts} subtests_pass={sub_pass}")
else:
    fail(f'unknown capability type {ctype!r}')
'''
    return template.replace("__PAYLOAD__", repr(payload))
