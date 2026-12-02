import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import capabilities
import ci
import free_pool
import llm_clients
from db import CFG, ROOT, STATE, connect
from envcheck import disk_failure, ensure_user_bin_on_path, preflight
from llm_clients import (Clients, Failure, FAILOVER_ELIGIBLE,
                         check_progress_fuse, contract, effective_caps,
                         error_summary, project_day_cost, redact, run_process,
                         structured, reap_group)

SOURCE_SUFFIXES = frozenset("""
    .asm .bash .c .cc .clj .cpp .cs .css .cxx .dart .el .erl .ex .exs .fish
    .fs .go .h .hh .hpp .hrl .hs .html .java .js .jsx .kt .kts .lua .m
    .mjs .cjs .ml .mli .mm .php .pl .pm .ps1 .py .pyi .r .rb .rs .scala
    .scss .sh .sql .svelte .swift .ts .tsx .vue .zig .zsh
""".split())


def git(cwd, *args):
    # V1.2 §5: git is a real subprocess with a real timeout. Inside a
    # bounded cycle it may not run past the cycle deadline (floored at
    # 5s for a clean exit); outside a cycle the fixed 300s cap applies.
    return subprocess.check_output(["git", *args], cwd=cwd, stderr=subprocess.DEVNULL,
                                   timeout=llm_clients.cycle_timeout(300))


def repo(cwd):
    p = Path(cwd).resolve()
    if p != Path(os.fsdecode(git(p,"rev-parse","--show-toplevel")).strip()).resolve():
        raise ValueError("project must be a repository root")
    return p


def rollback(cwd, base):
    repo(cwd)
    git(cwd,"reset","--hard",base)
    git(cwd,"clean","-fd")


def changes(cwd, *, untracked_only=False):
    records = git(cwd,"status","--porcelain=v1","-z","--no-renames","--untracked-files=all").split(b"\0")
    paths = (os.fsdecode(record[3:]) for record in records
             if record and (not untracked_only or record.startswith(b"?? ")))
    return {
        path for path in paths
        if "__pycache__" not in path.split("/") and not path.endswith((".pyc", ".pyo"))
    }


def verdict(obj):
    if (not isinstance(obj,dict) or set(obj) != {"verdict","cheating_detected","issues"}
            or obj["verdict"] not in ("PASS","FAIL") or type(obj["cheating_detected"]) != bool
            or not isinstance(obj["issues"],list) or not all(isinstance(x,str) for x in obj["issues"])):
        raise ValueError("invalid verdict")
    return obj


def unattended(raw=None, now=None):
    """True while the user-enabled unattended window is open.

    `now` is injectable so tests can cover before/during/after the window
    without reading the production config or the wall clock (P0-03 03E).
    Production callers pass nothing and get the real clock.
    """
    if raw is None:
        raw = CFG.get("unattended_until")
    if not raw:
        return False
    try:
        until = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if now is None:
        now = datetime.now(timezone.utc)
    return now < until


def arbiter_decision(obj):
    if (not isinstance(obj, dict) or set(obj) != {"action", "reason", "narrow"}
            or obj["action"] not in ("fix", "narrow", "skip")
            or not isinstance(obj["reason"], str) or not obj["reason"].strip()
            or not isinstance(obj["narrow"], dict)):
        raise ValueError("invalid arbiter decision")
    return obj


# Failure markers that prove the failure is environmental, not a logic or
# test problem in the code under construction (P0-03 03B). Such failures
# must never trigger the Astra final arbiter: Astra arbitrates stuck
# logic, it cannot fix a full disk or a missing dependency. Mechanical
# scope violations are already excluded by the caller; L2 schema errors
# cannot reach a task (they fail in planning, before any task runs).
ENV_FAILURE_MARKERS = (
    "No space left on device",
    "ENOSPC",
    "no space left",
    "Disk quota exceeded",
    "command not found",
    "Cannot find module",
    "ModuleNotFoundError",
    "No module named",
    # Git metadata missing (2026-12-02): a verify command that needs .git
    # can never pass on SSK, whose work copies never contain it. This is
    # an acceptance-environment incompatibility, never a product defect.
    "Could not access 'HEAD'",
    "not a git repository",
)


def environment_failure(detail):
    """Return the first environment-failure marker found in `detail`, or
    None. Matching is case-insensitive; the marker is reported verbatim so
    the refusal is auditable."""
    lowered = (detail or "").lower()
    for marker in ENV_FAILURE_MARKERS:
        if marker.lower() in lowered:
            return marker
    return None


def arbitrate(client, mandate, detail):
    prompt = ("You are the final arbiter for a stuck task in unattended mode. "
              "The regular coder has failed 3 times. Return only JSON "
              '{"action": "fix"|"narrow"|"skip", "reason": "...", "narrow": {...}}. '
              "fix: a concrete breakthrough plan in reason; the regular coder executes it once and re-verifies. "
              "narrow: reduce scope; narrow may carry allowed_files (list, subset of current scope only), "
              "verify_cmd (string, never trivial like true), prompt_add (string). "
              "skip: abandon the task; reason explains why. "
              "Task: " + mandate + "\nFailures:\n" + detail)
    try:
        raw = client.call(CFG["coder_heavy"], "final", prompt)
        raw = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", raw.strip())
        return arbiter_decision(json.loads(raw))
    except Failure:
        raise
    except (KeyError, ValueError, TypeError):
        return {"action": "skip", "reason": "arbiter output unparseable; skipping to keep the pipeline moving", "narrow": {}}


def arbitrate_contract(client, evidence):
    """Arbiter verdict on an acceptance-contract dispute.

    Reuses the Astra final-arbiter call path (coder_heavy, stage
    'final') and the {action, reason, narrow} verdict shape. The
    mandate is a contract dispute, not a stuck coder: the arbiter
    judges from the evidence whether the acceptance command actually
    measures the business goal. The advisors' diagnoses are evidence,
    not fact -- the arbiter must verify them against the call graph,
    diffs, and failure evidence in the package. fix with a
    narrow.verify_cmd proposes the corrected contract; fix with an
    empty narrow upholds the contract and states the concrete fix the
    coder must make; narrow reduces scope; skip abandons the task.
    Returns the verdict dict.
    """
    prompt = ("You are the final arbiter for an acceptance-contract dispute "
              "in unattended mode. A task has repeatedly failed its "
              "acceptance command, and advisor diagnoses claim the "
              "command's quantity requirements do not match the real call "
              "graph. Do NOT take the advisors' word for it: judge from the "
              "evidence below (business goal, actual call graph, candidate "
              "diffs, failure evidence). Return only JSON "
              '{"action": "fix"|"narrow"|"skip", "reason": "...", "narrow": {...}}. '
              "In reason, answer each: (1) does the quantity requirement "
              "truly correspond to the business function; (2) can the "
              "legitimate call sites cover all business branches; (3) is "
              "there a real omission; (4) does the acceptance contract "
              "conflict with the construction requirements; (5) how should "
              "the real business goal be verified, not just by counting "
              "code occurrences. fix: the contract is wrong and narrow must "
              "carry the corrected verify_cmd (an authorized acceptance "
              "form, never trivial like true) plus prompt_add for the "
              "replacement task; or the contract is right and reason states "
              "the concrete fix the coder must make. narrow: reduce scope; "
              "narrow may carry allowed_files (list, subset of current "
              "scope only), verify_cmd (string), prompt_add (string). skip: "
              "abandon the task; reason explains why. "
              "Evidence:\n" + evidence)
    try:
        raw = client.call(CFG["coder_heavy"], "final", prompt)
        raw = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", raw.strip())
        return arbiter_decision(json.loads(raw))
    except Failure:
        raise
    except (KeyError, ValueError, TypeError):
        return {"action": "skip", "reason": "arbiter output unparseable; skipping to keep the pipeline moving", "narrow": {}}


_CONTRACT_QUESTION_PHRASES = (
    "proxy", "proxies",
    "does not match the real", "do not match the real",
    "doesn't match the real", "not match the real call graph",
    "quantity check", "quantity requirement",
    "occurrence counter", "occurrence counters",
    "counting code occurrences", "count code occurrences",
    "do not use occurrence counters",
)


def _contract_questioned(text):
    """True when an advisor diagnosis questions the acceptance contract
    itself (not just the fix): it calls the quantity requirement a
    proxy, or says it does not match the real call graph."""
    lowered = (text or "").lower()
    return any(phrase in lowered for phrase in _CONTRACT_QUESTION_PHRASES)


def _open_acceptance_dispute(db, project_id, task, reason):
    """Flag a task as an acceptance-contract dispute and stop coding
    retries on it. The task is set blocked with an ACCEPTANCE_DISPUTE
    marker (the planner only replans replan_requested tasks, and
    problem_solve skips dispute-flagged tasks), the candidate work and
    failure evidence are kept, and an acceptance_dispute event records
    the reason. Other tasks without a dependency on it can continue.
    This is the controlled entry to the dispute process: it only opens
    when concrete evidence shows the contract may be wrong. The status
    is forced to blocked here (not assumed): a fresh pending task
    carrying the same disputed contract must be stopped too, not just
    a task that is already blocked."""
    marker = f"ACCEPTANCE_DISPUTE: {reason[:500]}"
    db.execute("""UPDATE tasks SET status='blocked', replan_requested=0, last_error=?,
        updated_at=CURRENT_TIMESTAMP WHERE id=?""", (marker, task["id"]))
    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
               (project_id, task["id"], "acceptance_dispute", reason[:600]))
    db.execute("UPDATE projects SET consecutive_blocked=0 WHERE id=?", (project_id,))


def _disputed_contract_task(db, project_id, task):
    """True when another task in this project carries an open
    ACCEPTANCE_DISPUTE marker with an identical verify_cmd. The dispute
    is about the contract, not the task id: a planner already in flight
    when the dispute opens can emit a fresh task with the same disputed
    contract after the dispute opens, and dispatch must refuse it until
    arbitration resolves the dispute. Clearing the markers on
    resolution lifts the guard automatically."""
    verify_cmd = task["verify_cmd"] if "verify_cmd" in task.keys() else None
    if not verify_cmd:
        return False
    row = db.execute("""SELECT id FROM tasks WHERE project_id=? AND id<>?
        AND last_error LIKE 'ACCEPTANCE_DISPUTE:%' AND verify_cmd=?
        LIMIT 1""", (project_id, task["id"], verify_cmd)).fetchone()
    return row is not None


def _lineage_prior_contract_questioned(db, task):
    """True when an ancestor in this task's replacement lineage already
    carries an advisor diagnosis that questions the acceptance
    contract. The diagnosis lives in the ancestor's replan guidance
    (its last_error) or in a problem_solve / replan event summary."""
    lineage = _lineage_ids(db, task["id"])
    ancestors = lineage[1:]
    if not ancestors:
        return False
    placeholders = ",".join("?" * len(ancestors))
    texts = []
    for r in db.execute(
            f"SELECT last_error FROM tasks WHERE id IN ({placeholders})",
            tuple(ancestors)):
        texts.append(r["last_error"] or "")
    for r in db.execute(
            f"SELECT summary FROM events WHERE task_id IN ({placeholders}) "
            "AND stage IN ('problem_solve','replan')",
            tuple(ancestors)):
        texts.append(r["summary"] or "")
    return any(_contract_questioned(text) for text in texts)


def _maybe_open_dispute(db, p, t, kind, last_error, answer, model):
    """Open a controlled acceptance dispute when this advisor diagnosis
    questions the contract and a prior diagnosis in the lineage already
    did. Two independent diagnoses both doubting the contract is the
    concrete evidence that opens the dispute process. Returns True when
    a dispute was opened (the caller must not replan); False otherwise."""
    if not _contract_questioned(answer):
        return False
    if not _lineage_prior_contract_questioned(db, t):
        return False
    reasoning = (f"contract dispute: advisor ({model}) questioned the "
                 "acceptance contract and a prior diagnosis in this lineage "
                 "already did; opening a controlled dispute instead of "
                 "another replan")
    _open_acceptance_dispute(db, p["id"], t,
                             f"{reasoning}. Advisor diagnosis: {answer[:300]}")
    _record_problem_solve(db, p["id"], t["id"], kind, "dispute", last_error, reasoning)
    return True


def allowed_hit(path, allowed):
    path = str(path).replace("\\", "/")
    for pattern in allowed:
        pattern = str(pattern).replace("\\", "/")
        if pattern.endswith("/**"):
            prefix = pattern[:-3]
            if path == prefix or path.startswith(prefix + "/"):
                return True
        elif path == pattern:
            return True
    return False


def outside_allowed(files, allowed):
    return {str(f) for f in files if not allowed_hit(f, allowed)}


def compact_allowed(files):
    by_dir = {}
    for file in sorted(set(str(f).replace("\\", "/") for f in files)):
        parent, _, name = file.rpartition("/")
        by_dir.setdefault(parent, []).append(name)
    out = []
    for parent, names in by_dir.items():
        if parent and len(names) >= 2:
            out.append(parent + "/**")
        else:
            for name in sorted(names):
                out.append((parent + "/" + name) if parent else name)
    return sorted(set(out))


def goal_redlines(cwd):
    goal = Path(cwd) / "GOAL.md"
    try:
        lines = goal.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()
    heading_re = re.compile(r"^\s*(#{1,6})\s*(?:第\s*)?3\s*(?:[).、:：\-]|\s|节|$)")
    start, level = None, 0
    for i, line in enumerate(lines):
        m = heading_re.match(line)
        if m:
            start, level = i + 1, len(m.group(1))
            break
    if start is None:
        return ()
    end = len(lines)
    next_heading = re.compile(r"^\s*(#{1,6})\s")
    for i in range(start, len(lines)):
        m = next_heading.match(lines[i])
        if m and len(m.group(1)) <= level:
            end = i
            break
    markers = ("禁止", "严禁", "不得", "不可", "不要", "红线")
    allow_scope = ("只限", "仅限", "只允许", "仅允许")
    tick_re = re.compile(r"`([^`]+)`")
    pathish_re = re.compile(r"^[A-Za-z0-9_@./+\-*]+$")
    letter_re = re.compile(r"[A-Za-z]")
    tokens = []
    for line in lines[start:end]:
        if not any(marker in line for marker in markers):
            continue
        if any(word in line for word in allow_scope):
            continue
        for token in tick_re.findall(line):
            token = token.strip()
            if token and pathish_re.match(token) and ("/" in token or "." in token):
                tokens.append(token)
        cleaned = tick_re.sub(" ", line)
        for token in re.split(r"[\s，,；;、|（）()\[\]{}：:]+", cleaned):
            token = token.strip("\"'`*。．-")
            if token and pathish_re.match(token) and letter_re.search(token) and ("/" in token or "." in token or "*" in token):
                tokens.append(token)
    return tuple(dict.fromkeys(tokens))


def hard_forbidden(path, redlines=()):
    parts = [p for p in str(path).replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return False
    name = parts[-1]
    if ".env" in parts:
        return True
    if any(part.startswith("secrets") for part in parts):
        return True
    if any(part in (".git", "node_modules", "dist", "build") for part in parts):
        return True
    if name.endswith((".bin", ".gguf", ".onnx", ".exe", ".msi")):
        return True
    if name in ("GOAL.md", "ARCHITECTURE.md"):
        return True
    for raw in redlines:
        token = str(raw).strip().strip("`\"'")
        token = token.replace("\\", "/")
        while token.startswith("./"):
            token = token[2:]
        token = token.rstrip("/")
        if token.endswith("/**"):
            token = token[:-3]
        elif token.endswith("/*"):
            token = token[:-2]
        token = token.strip()
        if not token or token in (".", "/", "**"):
            continue
        token_parts = tuple(p for p in token.split("/") if p and p != ".")
        if not token_parts:
            continue
        if "/" in token or len(token_parts) > 1:
            if tuple(parts[:len(token_parts)]) == token_parts:
                return True
        else:
            pattern = token_parts[0]
            if pattern.endswith("*") and any(part.startswith(pattern[:-1]) for part in parts):
                return True
            if pattern.startswith("*") and any(part.endswith(pattern[1:]) for part in parts):
                return True
            if pattern in parts:
                return True
    return False


PATCH_NOTE = (
    " You are editing the repository. Return ONLY a unified diff in a ```diff code fence."
    " The diff must use git diff format (--- a/<path>, +++ b/<path>, @@ hunks)."
    " Modify only the files listed in the task. Do not include any explanation outside the fence."
)


def extract_diff(text):
    m = re.search(r"```(?:diff)?\s*\n(.*?)```", text or "", re.S)
    body = (m.group(1) if m else (text or "")).strip()
    return body if body.startswith(("diff --git", "--- ")) else ""


def apply_patch(cwd, diff):
    if not diff.endswith("\n"):
        diff += "\n"
    for args in (["git", "apply", "--check", "-"], ["git", "apply", "-"]):
        r = subprocess.run(args, cwd=cwd, input=diff, capture_output=True, text=True)
        if r.returncode:
            return False, (r.stderr or r.stdout or "git apply failed").strip()
    return True, ""


def opencode_code(client, cwd, mandate, detail):
    # P0-04 §1: routine coding tries glm-5.3 first, deepseek-v4.1-flash
    # as backup (CFG opencode_coder_models). A model is only skipped for
    # a failover-eligible error (429 / recoverable transport). A budget
    # refusal, auth error, or any other permanent failure is raised at
    # once -- it must never be treated as an ordinary transport failure.
    # A model that returns no usable diff, or whose diff does not apply,
    # is also skipped (a quality failure, not an error failover).
    errors = detail
    last_eligible = None
    for model in CFG.get("opencode_coder_models", ("glm-5.3", "deepseek-v4.1-flash")):
        prompt = mandate + "\nDo not commit.\n" + errors + PATCH_NOTE
        try:
            text = client.call(model, "code", prompt, go=True)
        except Failure as exc:
            if str(exc) in FAILOVER_ELIGIBLE:
                last_eligible = exc
                continue
            raise
        diff = extract_diff(text)
        if not diff:
            errors += "\nPrevious model returned no usable diff."
            continue
        ok, err = apply_patch(cwd, diff)
        if ok:
            return diff
        errors += "\nPatch did not apply: " + err
    if last_eligible is not None:
        raise last_eligible
    raise Failure("PLATFORM_ERROR")


def run_coder(db, client, cwd, mandate, detail, tier="normal", escalated=False):
    """Model routing for one coding attempt (P0-03 03B, P0-04 §1).

    - Complex tasks (tier 'high'): Sol first; on a 429 or a recoverable
      transport failure, fall over to OpenCode Go immediately (no sleep
      for a single side's cooldown). Any other Sol failure (budget,
      auth, permanent request error, project pause) propagates.
    - Routine tasks (tier normal/low/medium): OpenCode Go first
      (glm-5.3, then deepseek-v4.1-flash) on the first attempt; after
      the first real acceptance failure (escalated) Sol goes first. A
      Go-side 429 / transport failure fails over to Sol at once when Sol
      is available; a budget refusal or any other permanent failure
      never fails over.
    - Failover is decided only by the explicit FAILOVER_ELIGIBLE set
      (CODE_RATE_LIMITED, RATE_LIMITED, PLATFORM_ERROR). There is no
      unbounded exception downgrade.
    """
    sol_first = tier == "high" or escalated
    if sol_first:
        if codex_cooldown_remaining(db) <= 0:
            try:
                client.call(CFG["coder_default"], "code", mandate + "\nDo not commit.\n" + detail, "workspace-write")
                return
            except Failure as exc:
                if str(exc) not in FAILOVER_ELIGIBLE:
                    raise
        opencode_code(client, cwd, mandate, detail)
        return
    try:
        opencode_code(client, cwd, mandate, detail)
    except Failure as exc:
        if str(exc) not in FAILOVER_ELIGIBLE:
            raise
        if codex_cooldown_remaining(db) <= 0:
            client.call(CFG["coder_default"], "code", mandate + "\nDo not commit.\n" + detail, "workspace-write")
            return
        raise


def scope_ok(client, t, out):
    summary = " ".join(str(t["prompt"]).split())[:160]
    files = ", ".join(sorted(out))
    prompt = ("结合任务目标 " + json.dumps({"title": t["title"], "prompt": summary}, ensure_ascii=False) +
              "，这些越界文件 " + files + " 是否属于合理联动修改？首行只回 YES 或 NO。")
    for model in free_pool.audit_model_ids():
        try:
            verdict = str(client.call(model, "scope-judge", prompt, go=True) or "").strip()
            verdict = verdict.splitlines()[0].strip().strip("`\"'.").upper() if verdict else ""
            if verdict == "YES":
                return True
            if verdict == "NO":
                return False
        except Failure as exc:
            # P0-04 §1: only a recoverable transport/rate-limit failure
            # tries the next model. A pause, budget, or auth failure
            # must never be mistaken for a model failure.
            if str(exc) in FAILOVER_ELIGIBLE:
                continue
            raise
    return False


def _log_tail(path, start_offset, lines=15):
    """Last `lines` lines of a log file, read from `start_offset` (or the
    last 16 KiB), redacted. Returns [] when the file is missing/empty."""
    try:
        with path.open("rb") as log:
            log.seek(max(start_offset, log.seek(0, 2) - 16384))
            return [redact(line) for line in
                    log.read().decode(errors="replace").splitlines()[-lines:]]
    except OSError:
        return []


def _verify_log_header(path, task_id, attempt_id, started_at):
    """One attribution line at the head of a verify run's log output,
    so the raw append-only verify.log can be traced to its task and
    attempt (2026-12-01 D5 follow-up). Best effort: a logging failure
    must never break the verify itself.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as log:
            log.write(f"=== verify task={task_id} attempt={attempt_id} "
                      f"started_at={started_at} ===\n")
    except OSError:
        pass


def persist_task_evidence(db, task_id, evidence):
    """Persist failure evidence to the DB *before* any rollback (P0-02 R9).
    The working tree may be rolled back afterwards; the DB record survives.
    Evidence is redacted at write time (log lines are redacted at capture,
    and redact() is applied again here for defence in depth).

    2026-12-01 D5 follow-up: every attempt also appends one row to
    task_evidence (never overwritten), carrying task_id, attempt_id,
    base/commit SHAs, acceptance_id, start/end time, the full exit
    code, and stdout/stderr tails separately. tasks.last_evidence
    keeps the latest attempt for backward compat.
    """
    db.execute("UPDATE tasks SET last_evidence=? WHERE id=?",
               (json.dumps(evidence, ensure_ascii=False), task_id))
    row = db.execute("SELECT project_id, base_sha FROM tasks WHERE id=?",
                     (task_id,)).fetchone()
    project_id = row["project_id"] if row else None
    base_sha = evidence.get("base_sha") or (row["base_sha"] if row else None)
    attempt_id = evidence.get("attempt_id") or uuid.uuid4().hex[:12]
    ended_at = evidence.get("ts") or datetime.now(timezone.utc).isoformat()
    db.execute("""INSERT INTO task_evidence(task_id, attempt_id, project_id,
          stage, command, base_sha, commit_sha, acceptance_id,
          exit_code, timeout, started_at, ended_at, stdout_tail, stderr_tail)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (task_id, attempt_id, project_id,
         evidence.get("stage"), evidence.get("command"), base_sha,
         evidence.get("commit_sha"), evidence.get("ci_run_id") or evidence.get("acceptance_id"),
         evidence.get("exit_code"), 1 if evidence.get("timeout") else 0,
         evidence.get("started_at") or ended_at, ended_at,
         json.dumps(evidence.get("stdout_tail") or [], ensure_ascii=False),
         json.dumps(evidence.get("stderr_tail") or [], ensure_ascii=False)))


def finish(db,p,t,status,error=None,sha=None):
    # Atomic: re-read the live project row inside the transaction instead of
    # trusting the (possibly stale) row the loop iteration started with.
    # P0-02 R2: blocked_total is the historical count (never reset by a done
    # task); consecutive_blocked is the streak (reset by done/skip and by an
    # explicit manual unblock). A 'blocked' or 'paused' project status is
    # never flipped back to 'active' by a finishing task.
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT status,consecutive_blocked,blocked_total FROM projects WHERE id=?",
                         (p["id"],)).fetchone()
        cur_status = row["status"]
        consec = row["consecutive_blocked"] or 0
        total = row["blocked_total"] or 0
        db.execute("""UPDATE tasks SET status=?,last_error=?,commit_sha=?,dispatch_failures=0,
          updated_at=CURRENT_TIMESTAMP WHERE id=?""", (status,error,sha,t["id"]))
        if status == "blocked":
            consec += 1
            total += 1
        else:
            consec = 0
        if cur_status == "paused":
            new_status = "paused"
        elif cur_status == "blocked" or (status == "blocked" and consec >= CFG["max_consecutive_blocked"]):
            new_status = "blocked"
        else:
            new_status = "active"
        reason = None
        if new_status != cur_status:
            reason = (f"blocked fuse: {consec} consecutive blocked"
                      if new_status == "blocked" else None)
        db.execute("""UPDATE projects SET consecutive_blocked=?,blocked_total=?,
          tasks_since_audit=tasks_since_audit+?,
          status=?,status_reason=COALESCE(?,status_reason),
          plan_no_output_streak=CASE WHEN ? THEN 0 ELSE plan_no_output_streak END,
          last_done_event_id=CASE WHEN ? THEN (SELECT coalesce(max(id),0) FROM events) ELSE last_done_event_id END,
          updated_at=CURRENT_TIMESTAMP WHERE id=?""",
          (consec,total,int(status=="done"),new_status,reason,
           status=="done",status=="done",p["id"]))
        # P0-04 §9 (single-task trial): when the trial task reaches a
        # terminal state, the project pauses at once and the trial marker
        # is cleared, so no further task is ever claimed. The pause is
        # recorded as a trial event, not as a fuse.
        trial = db.execute("SELECT trial_task_id FROM projects WHERE id=?",
                           (p["id"],)).fetchone()
        if trial and trial["trial_task_id"] and trial["trial_task_id"] == t["id"]:
            db.execute("""UPDATE projects SET status='paused',
              status_reason='trial task reached terminal state', trial_task_id=NULL,
              updated_at=CURRENT_TIMESTAMP WHERE id=?""", (p["id"],))
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                       (p["id"], t["id"], "trial_done",
                        f"trial task {t['id']} finished as {status}; project paused, trial marker cleared"))
        db.commit()
    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------------------------
# AUTONOMOUS-V1: bounded-cycle mode, checkpoints, Reviewer, CI async.
#
# The resident daemon (main()) is unchanged; the new entry point is
# run_once() (runner.py --once). A cycle is bounded in time and units,
# persists every result before exiting, and never waits idly. The
# watchdog crash-loop fuse and orphan-runner adoption proposed in the
# architecture report were cancelled by adjudication and are NOT
# implemented here; the old daemon code is kept but the new mode does
# not depend on it.
# ---------------------------------------------------------------------------

def review_verdict(obj):
    """Validate the seven-field Reviewer protocol (AUTONOMOUS-V1 §6).

    open_issues is a three-way classification: must_fix (blocks
    delivery), acceptable (known limitation, delivery may proceed),
    not_worth (optimisation not worth further spend). continue=True
    requires next_goal; continue=False requires acceptance_basis, which
    must cite the goal clause and the evidence, never a bare score.
    """
    if (not isinstance(obj, dict)
            or set(obj) != {"current_action", "deliverable", "evidence",
                            "open_issues", "continue", "next_goal",
                            "acceptance_basis"}
            or not isinstance(obj["current_action"], str)
            or not isinstance(obj["deliverable"], str)
            or not isinstance(obj["evidence"], str)
            or not isinstance(obj["open_issues"], dict)
            or set(obj["open_issues"]) != {"must_fix", "acceptable", "not_worth"}
            or not all(isinstance(obj["open_issues"][k], list)
                       and all(isinstance(x, str) for x in obj["open_issues"][k])
                       for k in obj["open_issues"])
            or type(obj["continue"]) is not bool
            or not isinstance(obj["next_goal"], str)
            or not isinstance(obj["acceptance_basis"], str)):
        raise ValueError("invalid review verdict")
    if obj["continue"] and not obj["next_goal"].strip():
        raise ValueError("review verdict: continue requires next_goal")
    if not obj["continue"] and not obj["acceptance_basis"].strip():
        raise ValueError("review verdict: acceptance requires acceptance_basis")
    return obj


def pause_class(db, p):
    """Classify a non-active project's pause (AUTONOMOUS-V1 §5).

    Returns one of 'executable', 'budget', 'fuse', 'replan', 'human',
    'done'. The classification reads status_reason/fuse_reason and the
    most recent failure events; it never invents a cause. Only 'budget'
    is eligible for autonomous day-cut resume, and only when no fuse is
    active. A manual pause is always 'human'.
    """
    status = p["status"]
    if status == "active":
        return "executable"
    if status == "done":
        return "done"
    reason = (p["status_reason"] or "") + " " + (p["fuse_reason"] or "")
    if "manual pause" in reason:
        return "human"
    if p["fuse_pending"] or "cost-progress fuse" in reason or "output fuse" in reason:
        return "fuse"
    recent = db.execute("""SELECT summary FROM events WHERE project_id=?
      AND stage IN ('task_blocked','plan_cap','stall','plan_all_done_rejected')
      ORDER BY id DESC LIMIT 5""", (p["id"],)).fetchall()
    texts = " ".join((r["summary"] or "") for r in recent) + " " + reason
    if ("BUDGET_EXCEEDED" in texts or "L2_BUDGET_EXCEEDED" in texts
            or "planning_exhausted" in texts or "L2 budget exhausted" in texts
            or "planning attempts exhausted" in texts):
        return "budget"
    if ("dispatch fuse" in reason or "stall (deadlock)" in reason
            or "stall (unclaimable)" in reason):
        return "replan"
    return "human"


def try_autonomous_resume(db, project_id):
    """Autonomous day-cut resume for a budget-paused project (V1 §5).

    This is NOT activate_project: it deliberately does NOT clear the
    output/cost fuse, does NOT reset the no-output streak, and does NOT
    re-baseline the progress window. A fuse can only be cleared by new
    evidence, a different fix plan, or an explicit manual resume -- a
    UTC-day rollover alone never revives it. Manual pauses are never
    resumed here. Returns True when the project was resumed.
    """
    p = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if p is None or not p["autonomous_mode"] or p["status"] != "paused":
        return False
    if pause_class(db, p) != "budget":
        return False
    day_cost, _ = project_day_cost(db, project_id)
    soft, _hard = effective_caps(db)
    if day_cost >= soft:
        return False
    db.execute("""UPDATE projects SET status='active',
      status_reason='autonomous resume: budget recovered (day-cut); fuse state preserved',
      updated_at=CURRENT_TIMESTAMP WHERE id=?""", (project_id,))
    db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
               (project_id, "autonomous_resume",
                f"budget-paused project resumed autonomously: today committed "
                f"${day_cost:.2f} < soft cap ${soft:.2f}; fuses untouched"))
    return True


def sync_phase(db, project_id):
    """Best-effort phase sync (V1 §5). Never raises: a phase write must
    not break a cycle that otherwise succeeded."""
    try:
        p = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if p is None:
            return
        if p["status"] == "done":
            phase = "done"
        elif db.execute("SELECT 1 FROM tasks WHERE project_id=? AND status='waiting_ci' LIMIT 1",
                        (project_id,)).fetchone():
            phase = "waiting_ci"
        elif p["status"] == "active":
            if p["exploration_mode"] and p["delivered_version"]:
                # V1.1 §3: delivered and exploring -- waiting while the
                # cooldown runs, exploring when a survey may run.
                phase = ("waiting" if (p["explore_not_before"] or 0) > time.time()
                         else "exploring")
            else:
                phase = "executable"
        elif p["status"] == "paused":
            phase = {"budget": "waiting_resource", "fuse": "needs_replan",
                     "replan": "needs_replan", "human": "needs_human"}.get(
                         pause_class(db, p), "needs_human")
        else:
            phase = "needs_human"
        db.execute("UPDATE projects SET phase=? WHERE id=?", (phase, project_id))
    except Exception as exc:
        print("phase sync skipped:", error_summary(exc), flush=True)


def resume_brief(db, project_id, max_chars=None):
    """Read-only recovery brief (AUTONOMOUS-V1 §4/§5).

    A new model reads this first and the full GOAL.md / ARCHITECTURE.md
    only when it needs them. Everything here is derived from the DB and
    git at call time; nothing is stored separately, so the brief can
    never disagree with the persisted state.
    """
    if max_chars is None:
        max_chars = int(CFG.get("resume_brief_max_chars", 2000))
    p = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
    if p is None:
        return ""
    parts = []
    goal = Path(p["goal_path"])
    if goal.is_file():
        first = goal.read_text(errors="replace").strip().split("\n\n")[0][:400]
        parts.append("目标: " + " ".join(first.split()))
    parts.append("阶段: " + (p["phase"] or pause_class(db, p)))
    if p["exploration_mode"]:
        # V1.1 §3: the brief says whether the original standard is met
        # and when the next exploration survey may run.
        if p["delivered_version"]:
            nxt = ("等待中" if (p["explore_not_before"] or 0) > time.time() else "可探索")
            parts.append(f"探索: 已交付 {(p['delivered_version'] or '')[:8]}，{nxt}")
            try:
                deferred = json.loads(p["deferred_ideas_json"] or "[]")
            except ValueError:
                deferred = []
            if deferred:
                parts.append(f"待拆分的大创意: {len(deferred)} 个（{deferred[0].get('title', '')[:40]} 等）")
        else:
            parts.append("探索: 开启，原始目标尚未交付")
    done = db.execute("""SELECT id,title,commit_sha FROM tasks
      WHERE project_id=? AND status='done' ORDER BY updated_at DESC LIMIT 3""",
                      (project_id,)).fetchall()
    parts.append("已完成: " + ("; ".join(
        f"{r['id']} {r['title']} @{(r['commit_sha'] or '')[:8]}" for r in done) or "无"))
    cur = db.execute("""SELECT id,title,status,last_error FROM tasks
      WHERE project_id=? AND status IN ('running','blocked','waiting_ci')
      ORDER BY updated_at DESC LIMIT 3""", (project_id,)).fetchall()
    parts.append("当前: " + ("; ".join(
        f"{r['id']} {r['title']} [{r['status']}] {(r['last_error'] or '')[:160]}"
        for r in cur) or "无"))
    vrow = db.execute("""SELECT last_verdict_json FROM tasks WHERE project_id=?
      AND last_verdict_json IS NOT NULL ORDER BY updated_at DESC LIMIT 1""",
                      (project_id,)).fetchone()
    if vrow:
        try:
            v = json.loads(vrow["last_verdict_json"])
            parts.append("最近评价: " + ("继续: " + v["next_goal"][:160] if v["continue"]
                                        else "接受: " + v["acceptance_basis"][:160]))
        except (ValueError, KeyError):
            parts.append("最近评价: (无法解析的 verdict 记录)")
    day_cost, _ = project_day_cost(db, project_id)
    l2_cost, _ = project_day_cost(db, project_id, stage="L2")
    soft, _hard = effective_caps(db)
    parts.append(f"预算: 今日已用 ${day_cost:.2f} / 软顶 ${soft:.2f}; L2 ${l2_cost:.2f}/$1.50")
    nxt = db.execute("""SELECT id,title FROM tasks t WHERE t.project_id=? AND t.status='pending'
      AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.depends_on_task_id
                      WHERE d.task_id=t.id AND dt.status<>'done')
      ORDER BY t.created_at,t.batch_id,t.seq LIMIT 1""", (project_id,)).fetchone()
    parts.append("下一步: " + (f"{nxt['id']} {nxt['title']}" if nxt
                               else (p["status_reason"] or "无可执行任务")))
    return "\n".join(parts)[:max_chars]


def _orphan_commits(db, cwd, base_sha):
    """Commits in (base_sha, HEAD] not claimed by any done task.

    A commit is claimed when its sha equals a done task's commit_sha or
    its subject starts with '[<done-task-id>]'. Returns a list of
    (sha, subject), oldest first.
    """
    head = git(cwd, "rev-parse", "HEAD").decode().strip()
    if head == base_sha:
        return []
    log = git(cwd, "log", "--format=%H %s", f"{base_sha}..HEAD").decode(errors="replace")
    claimed_sha = {r[0] for r in db.execute(
        "SELECT commit_sha FROM tasks WHERE status='done' AND commit_sha IS NOT NULL").fetchall()}
    claimed_prefix = {f"[{r[0]}]" for r in db.execute(
        "SELECT id FROM tasks WHERE status='done'").fetchall()}
    orphans = []
    for line in log.splitlines():
        if not line.strip():
            continue
        sha, _, subject = line.partition(" ")
        if sha in claimed_sha or any(subject.startswith(pfx) for pfx in claimed_prefix):
            continue
        orphans.append((sha, subject))
    orphans.reverse()
    return orphans


def run_verify_cmd(verify_cmd, cwd, timeout):
    """Run a task's verify command locally. A structured capability spec
    (CAPABILITY: JSON) is executed by the trusted control layer via
    subprocess / Python checks, never shell. A plain command runs via
    /bin/sh as before. Returns the exit code (0 = pass). Raises
    subprocess.TimeoutExpired on timeout, Failure on a capability error."""
    if capabilities.is_capability_spec(verify_cmd):
        spec = capabilities.parse_capability_spec(verify_cmd, str(cwd))
        capabilities.execute_capability(spec, str(cwd))
        return 0
    return run_process(["/bin/sh", "-c", verify_cmd], cwd, timeout, "verify")


def verify_orphan(db, p, t, orphans):
    """Deterministic auto-verification of orphan commit(s) (V1 §4).

    Passes only when (a) every file the orphan commit(s) touched is
    inside the task's allowed_files, (b) the tree is clean, and (c) the
    task's verify_cmd exits 0 on the current HEAD. No model call. A
    pass means the work is accepted as done; any failure leaves the
    task blocked for Reviewer/human judgement.
    """
    cwd = repo(p["cwd"])
    allowed = set(json.loads(t["allowed_files_json"]))
    touched = set()
    for sha, _subject in orphans:
        files = git(cwd, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root",
                    sha).decode(errors="replace")
        touched.update(f for f in files.splitlines() if f.strip())
    out = outside_allowed(touched, allowed)
    if out:
        return False, f"orphan commit touches files outside allowed_files: {sorted(out)[:5]}"
    if changes(cwd):
        return False, "working tree dirty; cannot verify orphan commit"
    try:
        # V1.2 §5: the 120s verify cap is also bounded by the cycle
        # deadline, so a verify started late in a cycle cannot overrun it.
        rc = run_verify_cmd(t["verify_cmd"], cwd,
                            llm_clients.cycle_timeout(120))
    except subprocess.TimeoutExpired:
        return False, "orphan verify timed out"
    except Failure as exc:
        return False, f"orphan verify capability failed: {exc}"
    if rc:
        return False, f"orphan verify exit {rc}"
    return True, ""


def ci_enabled(db, p):
    """CI async acceptance is an autonomous-mode feature (V1 §7)."""
    return bool(p["autonomous_mode"]) and str(CFG.get("ci_provider", "mock")) != "none"


def _tracked_files(cwd):
    """Tracked files of the project repo: the SSK build context.

    The whole tracked tree goes as read-only context, so a small
    allowed_files can never make the build incomplete; the candidate
    may only change the allowed files. No .git, no credentials, no
    untracked material -- git ls-files only ever lists tracked files.
    """
    out = git(repo(cwd), "ls-files").decode(errors="replace")
    return [f for f in out.splitlines() if f.strip()]


def _ssk_setup_cmd(p, t, context):
    """Optional pre-verify setup for an SSK run.

    A verify that runs npx/npm/node needs node_modules, which is not
    tracked and is therefore absent from the pushed work copy. When
    the verify needs it and the project has a frontend package, the
    runner derives a fixed install step (never model-generated).
    Anything else needs no setup.
    """
    verify = t["verify_cmd"] or ""
    if "frontend/package.json" in context and (
            "npx" in verify or "npm" in verify or "node --test" in verify):
        return "cd frontend && npm ci"
    return None


def trigger_acceptance(db, p, t, commit_sha, transport=None):
    """Trigger async acceptance for a committed task (V1 §7, V1.1 §6).

    Claim-first: a run that already exists for this (task, commit) --
    because a previous cycle dispatched it and died before persisting
    ci_run_id -- is adopted, never re-triggered. The run identity is
    persisted before the cycle exits, so a later wake can poll it.
    The mock provider is test-only: without allow_mock_ci it refuses,
    so real production can never accept through mock CI. The GitHub
    provider refuses until github_repo is configured and the user has
    authorised the upload; it never receives model credentials.
    The SSK provider (trial wiring) refuses unless the production gate
    is on: ci_provider=ssk AND ssk_provider_enabled AND ssk_machine_id.
    The transport is injectable only for tests; production always uses
    the real SubprocessSSKTransport.
    """
    row = db.execute("SELECT ci_run_id, ci_status FROM tasks WHERE id=?", (t["id"],)).fetchone()
    if row["ci_run_id"] and row["ci_status"] in ("pending", "running"):
        return row["ci_run_id"]
    provider = str(CFG.get("ci_provider", "mock"))
    if provider == "github":
        repo = str(CFG.get("github_repo") or "")
        if not repo:
            raise Failure("CI_NOT_CONFIGURED: GitHub Actions provider needs github_repo "
                          "in config and user authorisation; no source uploaded, no run triggered")
        run_id = ci.github_trigger(repo, t["id"], commit_sha, t["verify_cmd"],
                                   str(CFG.get("ci_workflow", "verify.yml")), p["id"])
    elif provider == "ssk":
        if not CFG.get("ssk_provider_enabled") or not str(CFG.get("ssk_machine_id") or ""):
            raise Failure("SSK_NOT_ENABLED: ssk provider needs ssk_provider_enabled=true "
                          "and ssk_machine_id in config; production stays off until both are set")
        allowed = json.loads(t["allowed_files_json"])
        context = _tracked_files(p["cwd"])
        setup = _ssk_setup_cmd(p, t, context)
        run_id = ci.ssk_trigger(STATE, p["id"], t["id"], commit_sha, t["verify_cmd"],
                                allowed, context, p["cwd"],
                                str(CFG["ssk_machine_id"]),
                                transport or ci.SubprocessSSKTransport(),
                                setup_cmd=setup)
    elif provider == "mock":
        if not CFG.get("allow_mock_ci"):
            raise Failure("MOCK_CI_FORBIDDEN: mock CI is test-only; set ci_provider "
                          "to github before autonomous dispatch")
        claimed = ci.claim(STATE, t["id"], commit_sha)
        run_id = claimed if claimed else ci.trigger(
            STATE, p["id"], t["id"], commit_sha, t["verify_cmd"], p["cwd"])
    else:
        raise Failure(f"CI_NOT_CONFIGURED: unknown ci_provider {provider!r}")
    db.execute("UPDATE tasks SET ci_run_id=?, ci_status='pending', commit_sha=? WHERE id=?",
               (run_id, commit_sha, t["id"]))
    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
               (p["id"], t["id"], "ci_triggered",
                f"acceptance run {run_id} triggered for commit {(commit_sha or '')[:12]}; "
                "local cycle exits, result polled on next wake"))
    return run_id


def _poll_one(p, t, provider, run_id, transport=None):
    """One provider-specific poll for a waiting task (trial wiring).

    GitHub polls by acceptance identity (V1.2 §5); SSK polls by the
    persisted run id with the cycle deadline attached, so a run cannot
    outlive the cycle that is polling it. The mock poll is unchanged.
    """
    if provider == "github":
        # V1.2 §5: poll by acceptance identity, not by commit
        # alone, so two tasks on the same commit never read
        # each other's run.
        accept_id = ci.acceptance_id(p["id"], t["commit_sha"], t["verify_cmd"])
        return ci.github_poll(str(CFG.get("github_repo") or ""), t["commit_sha"],
                              str(CFG.get("ci_workflow", "verify.yml")), accept_id)
    if provider == "ssk":
        deadline = None
        cd = getattr(llm_clients, "CYCLE_DEADLINE", None)
        if cd is not None:
            # A cycle deadline already in the past stays in the past:
            # the poll cancels the run instead of starting a new one.
            deadline = time.time() + (cd - time.monotonic())
        return ci.ssk_poll(STATE, run_id, str(CFG["ssk_machine_id"]),
                           transport or ci.SubprocessSSKTransport(),
                           deadline=deadline)
    return ci.poll(STATE, run_id)


def poll_acceptance(db, transport=None):
    """Poll CI runs for tasks waiting on remote acceptance (V1 §7, V1.1 §6).

    Success persists the evidence and finishes the task as done; failure
    returns the task to pending with the CI log as last_error, driving
    the next fix attempt. A run that is still pending leaves the task
    waiting: the cycle exits and the next wake polls again.

    A waiting task with no recorded run id is the crash case: the run
    was triggered by a cycle that died before persisting its identity.
    Claim the existing run first; only trigger (claim-first) when no
    run exists. A trigger failure keeps the task waiting for the next
    wake -- it never dissolves the acceptance gate into done.
    """
    rows = db.execute("""SELECT t.*, p.cwd AS cwd FROM tasks t
      JOIN projects p ON p.id=t.project_id WHERE t.status='waiting_ci'""").fetchall()
    for t in rows:
        p = db.execute("SELECT * FROM projects WHERE id=?", (t["project_id"],)).fetchone()
        provider = str(CFG.get("ci_provider", "mock"))
        run_id = t["ci_run_id"]
        if not run_id:
            try:
                # A no-diff task has commit_sha None (no new commit was
                # created); verify the base HEAD it was built on, which
                # is the commit containing the work. Without this fallback
                # poll_acceptance passed None to trigger_acceptance and
                # crashed on commit_sha[:12] after the SSK run was already
                # triggered (task -1, 2026-12-01).
                run_id = trigger_acceptance(
                    db, p, t, t["commit_sha"] or t["base_sha"], transport)
                # trigger_acceptance persisted ci_run_id and commit_sha;
                # re-read the row so the poll below (and finish) uses the
                # updated commit_sha instead of the stale None from the
                # SELECT at the top of this loop.
                t = db.execute("SELECT t.*, p.cwd AS cwd FROM tasks t "
                               "JOIN projects p ON p.id=t.project_id WHERE t.id=?",
                               (t["id"],)).fetchone()
            except Failure as exc:
                db.execute("UPDATE tasks SET last_error=? WHERE id=?",
                           (error_summary(exc), t["id"]))
                recent = db.execute("""SELECT 1 FROM events WHERE project_id=? AND task_id=?
                  AND stage='ci_trigger_failed' AND ts > datetime('now','-1 hour') LIMIT 1""",
                                    (p["id"], t["id"])).fetchone()
                if not recent:
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], t["id"], "ci_trigger_failed", error_summary(exc)))
                continue
        try:
            result = _poll_one(p, t, provider, run_id, transport)
        except Failure as exc:
            # The recorded run is gone: claim an existing run for this
            # (task, commit); if none exists, clear the stale id so
            # the next wake re-triggers.
            claimed = None
            if provider == "mock":
                claimed = ci.claim(STATE, t["id"], t["commit_sha"])
            elif provider == "ssk":
                claimed = ci.ssk_claim(STATE, p["id"], t["id"], t["commit_sha"],
                                       t["verify_cmd"], str(CFG["ssk_machine_id"]),
                                       transport or ci.SubprocessSSKTransport())
            if claimed:
                db.execute("UPDATE tasks SET ci_run_id=? WHERE id=?", (claimed, t["id"]))
                result = _poll_one(p, t, provider, claimed, transport)
            else:
                db.execute("UPDATE tasks SET ci_run_id=NULL, ci_status=NULL WHERE id=?",
                           (t["id"],))
                continue
        if result["status"] in ("pending", "running"):
            continue
        if result["status"] == "success":
            evidence = {
                "stage": "ci_acceptance", "command": t["verify_cmd"],
                "exit_code": 0, "timeout": False, "ci_run_id": run_id,
                "commit_sha": t["commit_sha"],
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            persist_task_evidence(db, t["id"], evidence)
            db.execute("UPDATE tasks SET ci_status='success' WHERE id=?", (t["id"],))
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                       (p["id"], t["id"], "ci_accepted",
                        f"acceptance run {run_id} passed for commit {(t['commit_sha'] or '')[:12]}"))
            finish(db, p, t, "done", sha=t["commit_sha"])
            # Same batch/feature-boundary review as the immediate-done
            # path in task(). A failed review never undoes the done task.
            if p["autonomous_mode"] and (t["tier"] == "high" or batch_complete(db, p, t)):
                try:
                    diff_text = ""
                    if t["base_sha"]:
                        diff_text = git(repo(p["cwd"]), "diff", t["base_sha"],
                                        t["commit_sha"]).decode(errors="replace")
                    reviewer(db, p, t, Clients(db, p, t["id"]), evidence, diff_text)
                except Exception as exc:
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], t["id"], "review_failed", error_summary(exc)))
        else:
            # V1.3 trial §3: separate acceptance failure from code
            # failure. A CODE_FAILURE goes back to the coder (existing
            # path). A non-code failure (ENV / TRANSPORT / RESOURCE)
            # is not the candidate's fault: keep the original commit
            # and restore acceptance for the same commit on the next
            # wake -- never re-dispatch the coder for it, and never
            # repeat a model call when neither the code nor the cause
            # changed. After 3 such failures for the same commit,
            # block so it cannot loop forever.
            fclass = result.get("failure_class") or "CODE_FAILURE"
            detail = (f"CI acceptance failed [{fclass}] (run {run_id}): "
                      f"exit {result.get('exit_code')}; "
                      + "\n".join((result.get("stderr_tail") or result.get("stdout_tail") or [])[-5:]))
            if fclass == "CODE_FAILURE":
                db.execute("UPDATE tasks SET status='pending', ci_status='failure', last_error=? WHERE id=?",
                           (detail, t["id"]))
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                           (p["id"], t["id"], "ci_failed", detail[:500]))
            else:
                commit12 = (t["commit_sha"] or "")[:12]
                prior = db.execute("""SELECT count(*) FROM events WHERE task_id=?
                  AND stage='ci_failed_noncode' AND summary LIKE ?""",
                                   (t["id"], f"%{commit12}%")).fetchone()[0]
                if prior >= 2:
                    finish(db, p, t, "blocked",
                           detail + f" (non-code acceptance failed 3x for commit {commit12}; "
                           "blocked, coder not re-dispatched)",
                           sha=t["commit_sha"])
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], t["id"], "ci_blocked_noncode", detail[:500]))
                else:
                    db.execute("""UPDATE tasks SET status='waiting_ci', ci_run_id=NULL,
                      ci_status=NULL, last_error=? WHERE id=?""", (detail, t["id"]))
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], t["id"], "ci_failed_noncode",
                                f"[{fclass}] run {run_id} commit {commit12}: {detail[:400]}"))


def batch_complete(db, p, t):
    """True when no other pending task shares this task's batch."""
    row = db.execute("""SELECT count(*) FROM tasks WHERE project_id=? AND batch_id=?
      AND status='pending' AND id<>?""", (p["id"], t["batch_id"], t["id"])).fetchone()
    return (row[0] or 0) == 0


def reviewer(db, p, t, client, evidence, diff=""):
    """Independent delivery review at a batch or feature boundary (V1 §6).

    Free models first (client.audit); glm-5.3 only when every free model
    fails with a failover-eligible error AND today's paid review spend
    is under the $0.50 cap. An important dispute (high tier) may use
    the normally-authorised Sol when the glm-5.3 escalation also fails
    on a failover-eligible error. At most reviewer_max_per_task evaluations
    per task; a new task id never resets the daily paid cap (it is
    project-level). The verdict is persisted with the code and goal
    versions it judged. A continue=yes verdict is converted into a
    replan event so the Planner turns next_goal into constrained tasks
    (contract, allowed_files, deps, budget gates all still apply).
    Acceptance itself never flips the project to done: the deterministic
    ALL_DONE gates in _plan remain authoritative.
    """
    if (t["review_count"] or 0) >= int(CFG.get("reviewer_max_per_task", 2)):
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                   (p["id"], t["id"], "review_skipped",
                    f"per-task review cap reached ({CFG.get('reviewer_max_per_task', 2)}); "
                    "no further model review for this task"))
        return None
    brief = resume_brief(db, p["id"])
    goal_sha = ""
    goal_path = Path(p["goal_path"])
    if goal_path.is_file():
        goal_sha = hashlib.sha256(goal_path.read_bytes()).hexdigest()[:12]
    explore_note = ""
    if (t["origin"] or "plan") == "explore":
        # V1.1 §2/§3 (AFK): exploration work is judged by its own
        # criterion -- a concrete user-visible improvement with
        # evidence. Churn, test-only changes without behaviour change,
        # and polish without a measured benefit are rejected.
        explore_note = ("\nThis task came from autonomous exploration: accept only if it shows "
                        "a concrete user-visible improvement with evidence; reject changes that "
                        "only shuffle code, add tests without behaviour change, or polish without "
                        "a measured benefit. For UI changes, require real render evidence at the "
                        "product's real usage window sizes; without it, visual quality is "
                        "unverified, never claimed as verified.")
    prompt = ("You are an independent reviewer. Judge ONLY from the actual code diff, "
              "the acceptance evidence and the project brief below -- never from the "
              "builder's own description of what it did. Return only JSON with exactly "
              "these fields: current_action (string), deliverable (string), evidence "
              "(string), open_issues ({must_fix: string[], acceptable: string[], "
              "not_worth: string[]}), continue (boolean), next_goal (string, required "
              "when continue is true), acceptance_basis (string, required when continue "
              "is false; cite the goal clause and the evidence, never a bare score).\n"
              + explore_note +
              "Brief:\n" + brief + "\nEvidence:\n" + json.dumps(evidence, ensure_ascii=False) +
              "\nDiff (truncated):\n" + diff[:4000])
    try:
        result = structured(lambda s: client.audit("review", s), prompt, review_verdict)
    except Failure as exc:
        if str(exc) not in FAILOVER_ELIGIBLE:
            raise
        paid_today, _ = project_day_cost(db, p["id"], stage="review")
        if paid_today >= float(CFG.get("reviewer_max_paid_per_day", 0.5)):
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                       (p["id"], t["id"], "review_skipped",
                        f"paid review cap reached (${paid_today:.2f}/day); free models "
                        "unavailable, no glm-5.3 escalation"))
            return None
        try:
            result = structured(lambda s: client.call("glm-5.3", "review", s, go=True),
                                prompt, review_verdict)
        except Failure as glm_exc:
            # V1.2 §2.6: an important dispute (high tier) may use the
            # normally-authorised Sol when the paid escalation also
            # fails on a failover-eligible error. Sol is bounded by
            # Codex quota, not by the $0.50 paid-review cap.
            if str(glm_exc) not in FAILOVER_ELIGIBLE or (t["tier"] or "normal") != "high":
                raise
            result = structured(lambda s: client.call(CFG["coder_default"], "review", s),
                                prompt, review_verdict)
    record = dict(result)
    record["commit_sha"] = t["commit_sha"]
    record["goal_sha"] = goal_sha
    db.execute("""UPDATE tasks SET review_count=review_count+1, last_verdict_json=?
      WHERE id=?""", (json.dumps(record, ensure_ascii=False), t["id"]))
    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
               (p["id"], t["id"], "review",
                ("review: continue -- " + result["next_goal"][:200]) if result["continue"]
                else ("review: accept -- " + result["acceptance_basis"][:200])))
    if result["continue"]:
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                   (p["id"], t["id"], "replan",
                    "reviewer next_goal: " + result["next_goal"][:500]))
    return result


def explore_idea(obj):
    """Validator for the exploration survey response (V1.1 §2/§3).

    The survey returns {"ideas": [...]}; each idea names the person it
    helps, its evidence, a size, the files it touches and a runnable
    acceptance command. The count is not hard-gated here -- the prompt
    asks for at least explore_min_ideas candidates, but a short honest
    list beats a padded one, and zero ideas is a valid answer (it means
    "wait", not "fail").
    """
    if not isinstance(obj, dict) or set(obj) != {"ideas"}:
        raise ValueError("invalid explore response")
    ideas = obj["ideas"]
    if not isinstance(ideas, list) or len(ideas) > 25:
        raise ValueError("invalid idea count")
    for idea in ideas:
        if not isinstance(idea, dict):
            raise ValueError("invalid idea")
        keys = set(idea)
        required = {"title", "rationale", "person_helped", "evidence",
                    "size", "files", "acceptance"}
        # V1.2 §3: a split of a deferred large idea may carry its
        # parent title in "split_of"; every other key is required.
        if not required <= keys or not keys <= required | {"split_of"}:
            raise ValueError("invalid idea")
        if idea["size"] not in ("small", "medium", "large"):
            raise ValueError("invalid idea size")
        for k in ("title", "rationale", "person_helped", "evidence", "acceptance"):
            if not isinstance(idea[k], str) or not idea[k].strip():
                raise ValueError("invalid idea field")
        if "split_of" in idea and (not isinstance(idea["split_of"], str)
                                   or not idea["split_of"].strip()):
            raise ValueError("invalid split_of")
        if (not isinstance(idea["files"], list) or not idea["files"]
                or not all(isinstance(f, str) and f for f in idea["files"])):
            raise ValueError("invalid idea files")
    return obj


def _explore_files_exist(cwd, files):
    """Every file (or wildcard directory) an idea names must exist in
    the repo; an idea pointing at a file that is not there is dropped,
    not built."""
    for f in files:
        if f.endswith("/**"):
            if not (cwd / f[:-3]).is_dir():
                return False
        elif not (cwd / f).is_file():
            return False
    return True


def explore(db, p):
    """One AFK-style exploration round (AUTONOMOUS-V1.1 §2/§3).

    Runs only after the original delivery standard is met
    (delivered_version set) and the cooldown has expired, and only
    when the queue is empty. The Planner surveys the project broadly
    -- fixes, design, features, performance, accessibility, tooling --
    and returns ranked ideas with the person each helps and its
    evidence. At most explore_max_ideas_per_round small, evidenced
    ideas become constrained tasks (origin 'explore'); medium/large
    ideas are deferred in the project row (not discarded) so a later
    round can split the best one into small tasks. When no idea
    qualifies, the project waits: the cooldown is reset and the next
    wake does zero model calls, and the wait event states the explicit
    resume condition (cooldown expiry, new commits, or a new user
    demand). A failed survey backs off one hour instead of retrying
    every cycle.
    """
    cwd = repo(p["cwd"])
    if changes(cwd):
        raise Failure("dirty project")
    try:
        client = Clients(db, p)
        brief = resume_brief(db, p["id"])
        try:
            log = git(cwd, "log", "--oneline", "-10").decode(errors="replace")
        except Exception:
            log = ""
        arch = ""
        apath = Path(p["arch_path"])
        if apath.is_file():
            arch = apath.read_text(errors="replace")[:1500]
        min_ideas = int(CFG.get("explore_min_ideas", 15))
        # V1.2 §3: deferred large ideas are built first, not re-surveyed
        # around. The 15-idea count is guidance for a broad survey, not
        # a per-round quota.
        try:
            deferred = json.loads(p["deferred_ideas_json"] or "[]")
        except ValueError:
            deferred = []
        deferred = [d for d in deferred if isinstance(d, dict) and d.get("title")]
        deferred_note = ""
        if deferred:
            lines = "\n".join(
                f"- {d.get('title')}: {d.get('evidence', '')} "
                f"(files: {', '.join(d.get('files') or [])})"
                for d in deferred[:3])
            deferred_note = (
                "Deferred large ideas from earlier surveys (worth building, too big for one task):\n"
                + lines +
                "\nSplit the best deferred idea FIRST: return its split as small tasks with "
                "\"split_of\" set to the parent title. Only survey fresh ideas if no deferred "
                "idea can be split into valuable small tasks.\n")
        prompt = (
            "Survey this project for worthwhile improvements. Go wide before deep: as a default "
            f"guide when surveying broadly, aim for about {min_ideas} ideas across fixes, design, "
            "features, performance, accessibility and tooling, including at least 3 that change what "
            "the product DOES and at least 1 that would surprise the user. The count is guidance, "
            "not a quota: if a deferred idea below is worth building, build that first instead of "
            "inventing fresh ones. Every idea must name the person it helps and its evidence (a real "
            "error, a real user-visible gap, a measured cost); unevidenced ideas lose every tie. "
            "Match the repository: reuse its components, tokens, file layout and voice; invent no new "
            "values; a new architecture is a report item, never something to build. Prefer the cheapest "
            "fix: delete, use the platform, reuse what the project has, correct the value, and only "
            "then add something new. A large idea may be split into several small tasks that together "
            "form one larger feature; new files are allowed when the idea genuinely needs them. "
            "For interface ideas, acceptance must include checking the real rendered result at the "
            "product's real usage window sizes (desktop software: real window sizes and interaction "
            "states, not a mechanical phone layout); a UI change without render evidence is marked "
            "unverified, never claimed as visually verified. "
            "Return only JSON {\"ideas\": [{\"title\": string, \"rationale\": string, "
            "\"person_helped\": string, \"evidence\": string, \"size\": \"small\"|\"medium\"|\"large\", "
            "\"files\": string[], \"acceptance\": string, \"split_of\": string (optional, parent title "
            "when this task splits a deferred idea)}]}. \"size\" is the diff size a small change needs; "
            "\"acceptance\" must be a single runnable shell command that proves the improvement (never a "
            "trivially true command). Rank best first.\n"
            + deferred_note +
            "Brief:\n" + brief + "\nArchitecture:\n" + arch + "\nRecent commits:\n" + log)

        # Record the commit this survey ran against: a later commit is
        # explicit evidence that ends the wait early (V1.2 §3).
        try:
            head_now = git(cwd, "rev-parse", "HEAD").decode().strip()
            db.execute("UPDATE projects SET explore_head=? WHERE id=?", (head_now, p["id"]))
        except Exception:
            pass

        def route(s):
            try:
                return client.call(CFG["planner_model"], "L2", s, go=True)
            except Failure as exc:
                if str(exc) not in FAILOVER_ELIGIBLE:
                    raise
                return client.call("deepseek-v4.1-flash", "L2", s, go=True)

        result = structured(route, prompt, explore_idea)
        batch = uuid.uuid4().hex
        created = []
        # V1.2 §3: medium/large ideas are deferred, not discarded. They
        # stay in the project row (at most 10, best first) so a later
        # round can split the best one into small tasks.
        new_deferred = list(deferred)
        seen_titles = {str(d.get("title")) for d in new_deferred}
        for i, idea in enumerate(result.get("ideas") or []):
            if not _explore_files_exist(cwd, idea["files"]):
                continue
            verify = idea["acceptance"].strip()
            if verify.lower() in ("true", ":", "exit 0", "echo ok"):
                continue
            if idea["size"] != "small":
                if idea["title"] not in seen_titles and len(new_deferred) < 10:
                    new_deferred.append({k: idea[k] for k in
                                         ("title", "rationale", "person_helped", "evidence",
                                          "size", "files", "acceptance")})
                    seen_titles.add(idea["title"])
                continue
            if len(created) >= int(CFG.get("explore_max_ideas_per_round", 3)):
                continue
            item = {
                "title": idea["title"][:120], "tier": "normal",
                "prompt": (
                    f"Exploration idea (AFK): {idea['title']}\n"
                    + (f"Split of: {idea['split_of']}\n" if idea.get("split_of") else "")
                    + f"Helps: {idea['person_helped']}\n"
                    f"Evidence: {idea['evidence']}\n"
                    f"Rationale: {idea['rationale']}\n"
                    f"Acceptance: {idea['acceptance']}\n"
                    "Rules: match the repository (reuse its components, tokens, layout and voice; "
                    "invent no new values); small diff only; do not build a new architecture; "
                    "do not over-polish."),
                "allowed_files": idea["files"], "verify_cmd": verify,
            }
            tid = f"{batch}-{i}"
            try:
                insert(db, p["id"], batch, len(created), tid, item)
            except ValueError:
                continue
            db.execute("UPDATE tasks SET origin='explore' WHERE id=?", (tid,))
            created.append(tid)
            # A split consumes its parent: drop the deferred idea it came from.
            if idea.get("split_of"):
                new_deferred = [d for d in new_deferred
                                if str(d.get("title")) != idea["split_of"]]
        db.execute("UPDATE projects SET deferred_ideas_json=? WHERE id=?",
                   (json.dumps(new_deferred, ensure_ascii=False), p["id"]))
        if created:
            # V1.2 §3: a successful round also cools down. Without this,
            # the next empty-queue cycle would survey again at once and
            # the project would re-plan every 30 minutes; the next
            # survey runs after the cooldown, or sooner on new commits.
            db.execute("UPDATE projects SET explore_not_before=? WHERE id=?",
                       (time.time() + float(CFG.get("explore_cooldown_seconds", 86400)), p["id"]))
            db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                       (p["id"], "explore_round",
                        f"exploration round created {len(created)} task(s): {', '.join(created)}"))
            return True
        not_before = time.time() + float(CFG.get("explore_cooldown_seconds", 86400))
        db.execute("UPDATE projects SET explore_not_before=? WHERE id=?",
                   (not_before, p["id"]))
        db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                   (p["id"], "explore_wait",
                    "exploration survey found no evidenced small idea and no deferred idea to split; "
                    "next survey after "
                    f"{datetime.fromtimestamp(not_before, timezone.utc).isoformat()} (cooldown), "
                    "or sooner if new commits land or the user adds a demand"))
        return False
    except Failure as exc:
        if str(exc) == "CYCLE_DEADLINE":
            raise
        db.execute("UPDATE projects SET explore_not_before=? WHERE id=?",
                   (time.time() + 3600, p["id"]))
        db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                   (p["id"], "explore_failed",
                    f"exploration survey failed ({error_summary(exc)}); retry after 1h backoff"))
        return False


def run_once(max_seconds=None, max_units=None):
    """One bounded wake cycle (AUTONOMOUS-V1 §3). Returns True when any
    unit of work was done.

    1. Acquire the single-instance lock (same runner.lock as the old
       daemon, so the two entries can never dispatch at once; a held
       lock exits silently with no work done).
    2. Reconcile after any interruption (orphan-commit detection).
    3. Autonomous day-cut resume for budget-paused projects.
    4. Poll pending CI runs (a resolved run may unblock construction).
    5. Dispatch bounded units while time remains; never start a new
       unit when less than once_min_remaining_seconds is left.
    6. Sync phases and exit. No idle waiting, ever.
    """
    # Environment robustness: make the standard per-user bin dirs visible
    # so the preflight (and the coder/verify subprocesses) can find
    # tools installed there (go, wails3, ...) even when the invoking
    # environment starts with a minimal PATH.
    ensure_user_bin_on_path()
    db = connect()
    lock = (STATE / "runner.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("run_once: another runner holds the lock; exiting without dispatch", flush=True)
        return False
    units = 0
    progress = False
    try:
        reap_group()
        reconcile_after_restart(db)
        if max_seconds is None:
            max_seconds = float(CFG.get("once_cycle_max_seconds", 1500))
        if max_units is None:
            max_units = int(CFG.get("once_max_units", 2))
        min_remaining = float(CFG.get("once_min_remaining_seconds", 300))
        deadline = time.monotonic() + max_seconds
        # AUTONOMOUS-V1.1 §6: the deadline is enforced inside every
        # model call (llm_clients.CYCLE_DEADLINE), so a long unit cannot
        # silently overrun the cycle. It is cleared on exit even when
        # the cycle aborts; the daemon never sets it.
        llm_clients.CYCLE_DEADLINE = deadline
        # V1.2 §2.2: refresh the free-model pool when it exists and is
        # stale, before the first effective construction of the day.
        # A failed refresh keeps the last-known-good auditor list.
        free_pool.ensure_free_pool(llm_clients.request)
        for p in db.execute("SELECT * FROM projects WHERE status='paused'").fetchall():
            try_autonomous_resume(db, p["id"])
        poll_acceptance(db)
        while units < max_units and deadline - time.monotonic() >= min_remaining:
            acted = False
            for p in db.execute("SELECT * FROM projects WHERE status='active' ORDER BY id").fetchall():
                if dispatch_project(db, p):
                    acted = True
                    progress = True
                    break
            if not acted:
                break
            units += 1
            poll_acceptance(db)
        for p in db.execute("SELECT id FROM projects").fetchall():
            sync_phase(db, p["id"])
    finally:
        llm_clients.CYCLE_DEADLINE = None
        lock.close()
    print(f"run_once: units={units} progress={progress}", flush=True)
    return progress


def task(db,p,t):
    cwd = repo(p["cwd"])
    if changes(cwd):
        raise Failure("dirty project")
    base = git(cwd,"rev-parse","HEAD").decode().strip()
    # AUTONOMOUS-V1 §4: persist the task identity and starting version
    # BEFORE any model call, so a later wake can tell a landed commit
    # from unstarted work even if this process dies mid-task.
    db.execute("UPDATE tasks SET base_sha=? WHERE id=?", (base, t["id"]))
    allowed_json = t["allowed_files_json"]
    allowed = set(json.loads(allowed_json))
    client = Clients(db,p,t["id"])
    retries, arbiter_used, rejects = t["codex_retries"], bool(t["astra_used"]), t["audit_rejects"]
    detail = t["last_error"] or ""
    # P0-05 §3: deterministic environment preflight. Runs before any
    # model call and before the task is marked running: a missing tool,
    # a version mismatch, an unwritable workdir or a full disk blocks
    # the task with zero model requests, zero retries consumed and no
    # Sol/Astra escalation. The env_blocked event is the evidence;
    # reopening is one explicit resolve_blocked retry.
    requires = json.loads(t["env_requires_json"]) if t["env_requires_json"] else []
    env_err = preflight(requires, cwd)
    if env_err:
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'env_blocked',?)",
                   (p["id"], t["id"], f"preflight failed: {env_err}; zero model calls, no retry consumed"))
        return finish(db, p, t, "blocked", f"ENV_BLOCKED: {env_err}")
    # Acceptance-prerequisite check (2026-12-02): an SSK verify command
    # that invokes `git` can never pass, because SSK work copies never
    # contain .git. Block the task here (before any model call) so
    # Problem Solver can request a contract revision instead of burning
    # three SSK runs on a doomed command. Git checks belong in the
    # trusted control layer; the SSK command must be git-free.
    if str(CFG.get("ci_provider")) == "ssk" and capabilities.requires_git_metadata(t["verify_cmd"]):
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'env_blocked',?)",
                   (p["id"], t["id"], "SSK verify command requires Git metadata but SSK work copies never contain .git; move Git checks to the trusted control layer"))
        return finish(db, p, t, "blocked", "ENV_BLOCKED: SSK verify command requires Git metadata (invokes 'git'), but SSK work copies never contain .git; move Git checks to the trusted control layer")
    db.execute("UPDATE tasks SET status='running' WHERE id=?", (t["id"],))
    mandate_keys = ("title","prompt","verify_cmd","allowed_files_json")
    mandate = json.dumps({k:(allowed_json if k=="allowed_files_json" else t[k]) for k in mandate_keys},ensure_ascii=False)
    skip_code = False
    try:
        while True:
            if skip_code:
                skip_code = False
            else:
                # Escalation (P0-03 03B): after the first real acceptance
                # failure (a verify failure or an L1 rejection) a routine
                # task is upgraded to Sol-first on its next attempt.
                run_coder(db, client, cwd, mandate, detail, tier=t["tier"],
                          escalated=(retries > 0 or rejects > 0))
            dirty = changes(cwd)
            error = ""
            out = outside_allowed(dirty, allowed)
            head_changed = git(cwd,"rev-parse","HEAD").decode().strip()!=base
            if out or head_changed:
                expanded = False
                if out and not head_changed:
                    already = db.execute("SELECT 1 FROM events WHERE project_id=? AND task_id=? AND stage='L0' AND summary LIKE 'scope_auto_expanded%' LIMIT 1",
                        (p["id"],t["id"])).fetchone()
                    if not already:
                        redlines = goal_redlines(cwd)
                        if not any(hard_forbidden(f, redlines) for f in out):
                            if scope_ok(client, t, out):
                                entries = compact_allowed(out)
                                allowed = set(allowed) | set(entries)
                                allowed_json = json.dumps(sorted(allowed), ensure_ascii=False)
                                mandate = json.dumps({k:(allowed_json if k=="allowed_files_json" else t[k]) for k in mandate_keys},ensure_ascii=False)
                                db.execute("UPDATE tasks SET allowed_files_json=? WHERE id=?",(allowed_json,t["id"]))
                                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'L0',?)",
                                           (p["id"],t["id"],"scope_auto_expanded: "+", ".join(entries)))
                                skip_code = True
                                expanded = True
                if expanded:
                    continue
                error = "TASK_ERROR: scope violation"
                persist_task_evidence(db, t["id"], {
                    "stage": "scope", "command": t["verify_cmd"],
                    "exit_code": None, "timeout": False,
                    "failing_subcommand": "unknown",
                    "stdout_tail": [], "stderr_tail": [],
                    "out_of_scope_files": sorted(out),
                    "head_changed": head_changed,
                    "ts": datetime.now(timezone.utc).isoformat(),
                })
                rollback(cwd,base)
            else:
                logpath = STATE/"logs/verify.log"
                errpath = STATE/"logs/verify.err.log"
                start_offset = logpath.stat().st_size if logpath.exists() and logpath.stat().st_size <= 2_000_000 else 0
                err_start_offset = errpath.stat().st_size if errpath.exists() and errpath.stat().st_size <= 2_000_000 else 0
                untracked_before_verify = changes(cwd, untracked_only=True)
                timed_out = False
                # 2026-12-01 D5 follow-up: attribute this verify run in
                # the raw logs and in the evidence chain. One attempt id
                # per run, start time, and the base SHA the code started
                # from -- so a failure in verify.log can be traced to
                # its task and execution environment directly.
                attempt_id = uuid.uuid4().hex[:12]
                verify_started_at = datetime.now(timezone.utc).isoformat()
                _verify_log_header(logpath, t["id"], attempt_id, verify_started_at)
                _verify_log_header(errpath, t["id"], attempt_id, verify_started_at)
                try:
                    # P0-04 §6: verify runs as the supervisor (root) in this
                    # deployment, because the btrfs home cannot be chowned
                    # and a verify needs repo write access (it creates
                    # bytecode, reports, test output that the pipeline then
                    # filters). Running it as hatch breaks that contract
                    # (verified: 4 tests fail, see the §6 delivery note).
                    # The de-privilege mechanism exists (run_process
                    # run_as="hatch") and is proven for read-only verifies
                    # (the bindings trial verify runs as uid 1000); the
                    # isolation boundary for model code is the task
                    # contract (allowed_files), the scope check, the L1
                    # audit, and Codex --sandbox workspace-write.
                    # V1.2 §5: the 120s verify cap is also bounded by the
                    # cycle deadline, so a verify started late in a cycle
                    # cannot overrun it.
                    rc = run_verify_cmd(t["verify_cmd"], cwd,
                                        llm_clients.cycle_timeout(120))
                except subprocess.TimeoutExpired:
                    rc = 124
                    timed_out = True
                except Failure as exc:
                    rc = 1
                    timed_out = False
                    with (STATE/"logs/verify.err.log").open("a") as errlog:
                        errlog.write(f"capability verify failed: {exc}\n")
                finally:
                    artifacts = outside_allowed(changes(cwd, untracked_only=True) - untracked_before_verify, allowed)
                    for artifact in sorted(artifacts):
                        path = cwd / artifact
                        if path.is_symlink() or path.is_file():
                            path.unlink(missing_ok=True)
                if rc:
                    with (STATE/"logs/verify.log").open("rb") as log:
                        log.seek(max(start_offset,log.seek(0,2)-16384))
                        detail = "\n".join(log.read().decode(errors="replace").splitlines()[-30:])
                    error = f"TASK_ERROR: verify exit {rc}"
                    # P0-02 R9: persist the diagnosis before any rollback.
                    # stdout and stderr are captured separately (run_process);
                    # the failing sub-command of a compound shell command
                    # cannot be identified reliably, so it is recorded as
                    # unknown rather than guessed.
                    persist_task_evidence(db, t["id"], {
                        "stage": "verify", "command": t["verify_cmd"],
                        "exit_code": rc, "timeout": timed_out,
                        "failing_subcommand": "unknown",
                        "attempt_id": attempt_id, "base_sha": base,
                        "started_at": verify_started_at,
                        "stdout_tail": _log_tail(logpath, start_offset),
                        "stderr_tail": _log_tail(errpath, err_start_offset),
                        "ts": datetime.now(timezone.utc).isoformat(),
                    })
            if error:
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'L0',?)",(p["id"],t["id"],error))
                # P0-05 §3C: a verify failure that proves a disk-full
                # environment is never a code bug, so it never consumes
                # a coding retry and never escalates: block at once,
                # keep the evidence, and let one explicit reopen retry
                # after the disk is fixed. Scope violations are not
                # environment failures and keep their existing path.
                if not error.startswith("TASK_ERROR: scope violation"):
                    marker = disk_failure(detail + "\n" + error)
                    if marker:
                        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'env_blocked',?)",
                                   (p["id"], t["id"], f"verify failed with environment failure ({marker}); no coding retry consumed"))
                        rollback(cwd, base)
                        return finish(db, p, t, "blocked",
                                      f"ENV_BLOCKED: verify failed with environment failure ({marker})")
                if retries < 2:
                    retries += 1
                    db.execute("UPDATE tasks SET codex_retries=?,last_error=? WHERE id=?",
                               (retries,error,t["id"]))
                    detail = error+"\n"+detail
                    continue
                if arbiter_used or error.startswith("TASK_ERROR: scope violation") or not unattended():
                    rollback(cwd,base)
                    return finish(db,p,t,"blocked",error)
                # Astra gate (P0-03 03B): an environment failure is not a
                # stuck logic problem. Refuse the arbiter before marking
                # it used, so a later retry (after the environment is
                # fixed) can still arbitrate once.
                marker = environment_failure(detail + "\n" + error)
                if marker:
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'arbiter',?)",
                               (p["id"], t["id"],
                                f"astra refused: environment failure ({marker}); not a logic failure"))
                    rollback(cwd, base)
                    return finish(db, p, t, "blocked",
                                  f"environment failure ({marker}): Astra not invoked; resolve the environment, then retry or replan")
                db.execute("UPDATE tasks SET astra_used=1 WHERE id=?", (t["id"],))
                arbiter_used = True
                decision = arbitrate(client, mandate, detail)
                if decision["action"] == "skip":
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'arbiter',?)",
                               (p["id"],t["id"],"arbiter skip: "+decision["reason"]))
                    rollback(cwd,base)
                    return finish(db,p,t,"skipped","arbiter skip: "+decision["reason"])
                if decision["action"] == "narrow":
                    narrow = decision["narrow"]
                    new_files = narrow.get("allowed_files")
                    new_verify = narrow.get("verify_cmd")
                    new_add = narrow.get("prompt_add")
                    candidate = {
                        "title": t["title"], "tier": t["tier"],
                        "prompt": t["prompt"] + ("\n"+new_add if isinstance(new_add,str) and new_add.strip() else ""),
                        "allowed_files": new_files if isinstance(new_files,list) and new_files else sorted(allowed),
                        "verify_cmd": new_verify if isinstance(new_verify,str) and new_verify.strip() else t["verify_cmd"],
                    }
                    try:
                        contract(candidate)
                        if isinstance(new_files, list) and not all(allowed_hit(f, allowed) for f in new_files):
                            raise ValueError("narrow must stay inside current scope")
                        if isinstance(new_verify, str) and new_verify.strip().lower() in ("true", ":", "exit 0", "echo ok"):
                            raise ValueError("narrow must not gut verification")
                    except ValueError as exc:
                        rollback(cwd,base)
                        return finish(db,p,t,"blocked","arbiter narrow invalid: "+str(exc))
                    db.execute("""UPDATE tasks SET allowed_files_json=?,verify_cmd=?,prompt=?,codex_retries=0,
                      last_error=?,status='pending' WHERE id=?""",
                               (json.dumps(candidate["allowed_files"], ensure_ascii=False), candidate["verify_cmd"],
                                candidate["prompt"], "arbiter narrow: "+decision["reason"], t["id"]))
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'arbiter',?)",
                               (p["id"],t["id"],"arbiter narrow: "+decision["reason"]))
                    return
                retries = 2
                detail = "Arbiter breakthrough plan:\n"+decision["reason"]+"\n"+detail
                # AUTONOMOUS-V1 §4: the breakthrough plan must survive a
                # process death -- persist it to the task row, not only
                # to the in-memory detail variable.
                db.execute("UPDATE tasks SET last_error=? WHERE id=?", (detail, t["id"]))
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'arbiter',?)",
                           (p["id"],t["id"],"arbiter fix: "+decision["reason"]))
                continue
            dirty = changes(cwd)
            if dirty:
                git(cwd,"--literal-pathspecs","add","-A","--",*sorted(dirty))
            stats = git(cwd,"diff","--cached","--numstat","--no-renames","-z",base)
            counts = [n for r in stats.split(b"\0") if r for n in r.split(b"\t",2)[:2]]
            lines = sum(int(n) if n.isdigit() else CFG["l1_skip_max_diff_lines"]+1 for n in counts)
            l1_verdict = "skipped-small-diff"
            if lines>CFG["l1_skip_max_diff_lines"] or any("test" in f.lower() or "spec" in f.lower() for f in dirty):
                prompt = mandate+"\nAudit diff, JSON verdict PASS|FAIL, cheating_detected boolean, issues string array.\n"
                prompt += git(cwd,"diff","--cached",base).decode(errors="replace")
                result = structured(lambda s:client.audit("L1",s),prompt,verdict)
                if result["verdict"]=="FAIL" or result["cheating_detected"]:
                    if rejects:
                        # P0-04 §1: a repeated L1 rejection alone never
                        # calls Sol as a final arbiter. Sol is reserved
                        # for a concrete, verifiable construction defect
                        # reached through the normal coding escalation
                        # (the Sol-first retry above), not for overruling
                        # an auditor's judgement. Block here; a human
                        # (or a replan) decides what happens next.
                        rollback(cwd,base)
                        return finish(db,p,t,"blocked","L1 rejected: "+json.dumps(result["issues"])[:200])
                    else:
                        if result["cheating_detected"]:
                            rollback(cwd,base)
                        rejects = 1
                        detail = json.dumps(result["issues"])
                        db.execute("UPDATE tasks SET audit_rejects=1,last_error=? WHERE id=?",(detail,t["id"]))
                        continue
                l1_verdict = "PASS"
            # V1.3 trial §3: never create an empty construction commit.
            # If the coder produced no new file diff, the verify passed
            # on the existing HEAD, so the fix is already there; run
            # acceptance against that HEAD instead of minting a no-op
            # commit, and never count it as a fresh result.
            if dirty:
                # AUTONOMOUS-V1 §4: record the commit intent before the
                # commit itself, so a crash between commit and finish() is
                # diagnosable from the event log alone.
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                           (p["id"], t["id"], "commit_intent",
                            f"committing [{t['id']}] {t['title']} from base {base}"))
                git(cwd,"commit","-m",f"[{t['id']}] {t['title']}")
                sha = git(cwd,"rev-parse","HEAD").decode().strip()
            else:
                sha = git(cwd,"rev-parse","HEAD").decode().strip()
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                           (p["id"], t["id"], "no_empty_commit",
                            f"no new file diff; verify passed on existing HEAD {sha[:12]}; "
                            "no empty commit created"))
            # AUTONOMOUS-V1 §7 / V1.1 §6: autonomous projects wait for
            # async acceptance before the task is done; the run identity
            # is persisted here and the cycle exits. A mock CI failure
            # degrades to immediate done (test-only path; never destroys
            # a landed commit). A production (GitHub) trigger failure
            # must NOT dissolve the gate: the task stays waiting_ci so
            # the next wake claims or re-triggers the run. Non-autonomous
            # projects keep the existing immediate-done path.
            if ci_enabled(db, p):
                try:
                    trigger_acceptance(db, p, t, sha)
                except Failure as exc:
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], t["id"], "ci_unavailable", error_summary(exc)))
                    if str(CFG.get("ci_provider", "mock")) != "mock":
                        db.execute("UPDATE tasks SET status='waiting_ci', last_error=? WHERE id=?",
                                   (error_summary(exc), t["id"]))
                        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                                   (p["id"], t["id"], "ci_trigger_failed", error_summary(exc)))
                        return "waiting_ci"
                else:
                    db.execute("UPDATE tasks SET status='waiting_ci' WHERE id=?", (t["id"],))
                    return "waiting_ci"
            # AUTONOMOUS-V1 §4: success acceptance evidence is persisted
            # (previously only failure evidence was written to the DB).
            evidence = {
                "stage": "acceptance", "command": t["verify_cmd"],
                "exit_code": 0, "timeout": False,
                "lines_changed": lines, "l1_verdict": l1_verdict,
                "commit_sha": sha,
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            persist_task_evidence(db, t["id"], evidence)
            done = finish(db,p,t,"done",sha=sha)
            # AUTONOMOUS-V1 §6: model review only at a batch or
            # important-feature boundary, never for every mechanical
            # change. A failed review never undoes the done task; it
            # is recorded and retried on a later cycle.
            if p["autonomous_mode"] and (t["tier"] == "high" or batch_complete(db, p, t)):
                try:
                    diff_text = git(cwd, "diff", base, sha).decode(errors="replace")
                    reviewer(db, p, t, client, evidence, diff_text)
                except Exception as exc:
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], t["id"], "review_failed", error_summary(exc)))
            return done
    except Failure as exc:
        if str(exc) == "PROXY_AUTH_ERROR":
            # P1-01A §3: a proxy authentication failure is an environment
            # fault, not a code failure. It must never consume a coding
            # retry, never trigger Sol/Astra, and never be re-dispatched
            # by the loop as an ordinary failure. Block at once with the
            # diagnostic evidence; finish() feeds the consecutive-blocked
            # fuse, which pauses the project after max_consecutive_blocked
            # such blocks. Reopening is one explicit resolve_blocked retry
            # after the environment recovers.
            rollback(cwd, base)
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'env_blocked',?)",
                       (p["id"], t["id"],
                        "proxy authentication failed (407): request never reached the billing service; "
                        "no coding retry consumed, no failover, no Sol/Astra; dispatch paused pending environment recovery"))
            return finish(db, p, t, "blocked", "ENV_BLOCKED: proxy authentication failed (407)")
        if str(exc) == "FUSE_PENDING":
            # P0-04 §3: the cost fuse tripped mid-attempt. The current
            # attempt is over; do not start a retry or a rescue, and do
            # not count this as a dispatch failure. Block the task so
            # the main loop pauses the project before any further model
            # dispatch.
            rollback(cwd, base)
            return finish(db, p, t, "blocked",
                          "cost-progress fuse pending: no further model dispatch until the project is paused and re-baselined")
        rollback(cwd,base)
        db.execute("UPDATE tasks SET status='pending' WHERE id=?",(t["id"],))
        raise
    except Exception:
        rollback(cwd,base)
        db.execute("UPDATE tasks SET status='pending' WHERE id=?",(t["id"],))
        raise


def insert(db,pid,batch,seq,tid,item):
    contract(item)
    return db.execute("""INSERT INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,allowed_files_json,verify_cmd,env_requires_json)
      VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",(tid,pid,batch,seq,item["title"],item["tier"],
        item["prompt"],json.dumps(item["allowed_files"]),item["verify_cmd"],
        json.dumps(item["env_requires"]) if "env_requires" in item else None)).rowcount


def local_architecture(files, source_count):
    directories = sorted({parent for file in files for parent in file.parents if parent != Path(".")})
    tree = ["./"] + ["  " * len(path.parts) + json.dumps(path.name + "/", ensure_ascii=True)
                    for path in directories]
    listing = ["- " + json.dumps(path.as_posix(), ensure_ascii=True) for path in files]
    return "\n".join([
        "# Architecture", "", f"{source_count} tracked source files, {len(files)} tracked files.",
        "", "## Directory tree", "", *tree, "", "## File list", "", *listing, "",
    ])


def _reset_day_counters_if_needed(db, project_id, today):
    """Reset all UTC-day-scoped ATTEMPT counters when the stored date is stale.

    R5 (GPT 2026-12-01): the old code only treated a stale counter as 0
    for the gate check but left yesterday's value stored, so a bare read
    of plan_attempts_today showed the previous day's count and misled
    the 2026-12-01 "6/6 exhausted" judgement. Resetting (and writing
    back) here makes the stored values always current-day. Must be called
    inside the caller's transaction (reserve/record), never on its own.

    Only the attempt family is reset here (attempts, refunds, productive,
    transport). The ROUND counter (plan_rounds_today / last_plan_date) is
    NOT touched: it is managed by _plan's round logic (date-scoped read
    plus a CASE increment on completion), and a failed attempt must not
    mark a round as having happened -- last_plan_date stays NULL until a
    round actually completes.
    """
    row = db.execute("""SELECT plan_attempt_date FROM projects WHERE id=?""",
                     (project_id,)).fetchone()
    if row is None:
        return
    if row["plan_attempt_date"] != today:
        db.execute("""UPDATE projects SET plan_attempts_today=0,plan_refunds_today=0,
          plan_productive_today=0,plan_transport_failures_today=0,
          plan_attempt_date=?,plan_refund_date=NULL WHERE id=?""",
                   (today, project_id))


def reserve_plan_attempt(db, project_id):
    """Reserve one L2 planning attempt BEFORE any model call (P0-02 R1.1).

    Dynamic quota (GPT 2026-12-01, R1-R5): the gate is NET consumption
    (gross attempts minus refunds), not a gross count. A productive plan
    refunds its attempt (and round); a real transport failure refunds its
    attempt (max 3/day). The absolute cap is 12 actual attempts/day, so
    net 6 can never be exceeded by refunds alone. Returns (allowed,
    attempt_id). The counter is persisted inside a single transaction, so
    a crash after this point still leaves the attempt counted -- failed
    plans can no longer retry without bound. The architecture refresh is
    gated by the same reservation because it runs inside _plan() after
    this call.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    attempt_id = uuid.uuid4().hex[:12]
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT status,plan_attempts_today,plan_refunds_today FROM projects WHERE id=?",
                         (project_id,)).fetchone()
        if row is None or row["status"] != "active":
            db.rollback()
            return False, None
        _reset_day_counters_if_needed(db, project_id, today)
        row = db.execute("SELECT plan_attempts_today,plan_refunds_today FROM projects WHERE id=?",
                         (project_id,)).fetchone()
        gross = row["plan_attempts_today"] or 0
        refunds = row["plan_refunds_today"] or 0
        net = max(0, gross - refunds)
        net_cap = int(CFG.get("max_plan_attempts_per_project_per_day", 6))
        gross_cap = int(CFG.get("max_plan_actual_attempts_per_project_per_day", 12))
        if net >= net_cap or gross >= gross_cap:
            db.rollback()
            already = db.execute("""SELECT 1 FROM events WHERE project_id=? AND stage='plan_cap'
              AND date(ts)=date('now') LIMIT 1""", (project_id,)).fetchone()
            if not already:
                db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                           (project_id, "plan_cap",
                            f"planning quota exhausted (net {net}/{net_cap}/day, gross {gross}/{gross_cap}/day, refunds {refunds}); no further L2 dispatch today"))
            return False, None
        db.execute("""UPDATE projects SET plan_attempts_today=?,plan_attempt_date=? WHERE id=?""",
                   (gross + 1, today, project_id))
        db.commit()
        return True, attempt_id
    except Exception:
        db.rollback()
        raise


def _record_plan_attempt(db, project_id, attempt_id, kind):
    """Record the outcome of one planning attempt (P0-02 R1.1/R1.3).

    kind: 'productive' (new valid tasks were inserted, or the plan completed
    the project), 'empty' (a completed plan produced no new tasks: ALL_DONE
    with pending work, or only duplicates of live tasks), 'invalid'
    (INVALID_SCHEMA), 'transport' (a call failed before returning a usable
    plan: PLATFORM_ERROR, timeout, 429, git error, ...), 'budget' (a budget
    precheck refused the call: L2_BUDGET_EXCEEDED / BUDGET_EXCEEDED --
    deterministic, $0, never refunded, never grows the streak; D4 stops
    identical repeats).

    Dynamic quota refunds (GPT 2026-12-01, R1-R4): a productive plan
    refunds its ATTEMPT (the round counter is not refunded -- it stays a
    true metric of rounds completed and its 6/day cap remains the ultimate
    bound on productive planning); a real transport failure refunds its
    attempt (max 3/day). Refunds are IDEMPOTENT: a plan_refund event
    keyed by attempt_id (stored in the event's task_id column) is checked
    before refunding, so reprocessing the same planning result can never
    refund twice. Total refunds are capped at 6/day. R2 is merged into
    R1: free models use the same quality standard, no double refund.
    Producing tasks is not producing product results: the refund only
    applies when the plan passed contract checks, is non-duplicate, and
    has real construction value (the 'productive' classification in
    _plan already enforces this -- duplicates are skipped, repair-mode
    plans with no claimable task count as empty).

    Transport failures do NOT grow the no-output streak -- the plan never
    completed, so there is nothing to judge -- but they DO consume the
    reserved attempt unless refunded (bounded by the daily refund cap).
    Only completed, unproductive plans grow the streak; two in a row pause
    the project (output fuse). Counters survive restarts (DB) and are
    cleared only by a productive plan, a completed task, or an explicit
    manual unblock.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    db.execute("BEGIN IMMEDIATE")
    try:
        _reset_day_counters_if_needed(db, project_id, today)
        row = db.execute("""SELECT status,plan_no_output_streak,plan_productive_today,
          plan_transport_failures_today,plan_refunds_today FROM projects WHERE id=?""", (project_id,)).fetchone()
        streak = row["plan_no_output_streak"] or 0
        productive = row["plan_productive_today"] or 0
        transport = row["plan_transport_failures_today"] or 0
        refunds = row["plan_refunds_today"] or 0
        if kind == "productive":
            streak, productive = 0, productive + 1
        elif kind == "transport":
            transport += 1
        elif kind == "budget":
            # D2/D4: a budget precheck failure consumed the reserved
            # attempt, but the plan never ran -- no streak growth, no
            # transport count, no refund (it cost $0, and D4 prevents
            # identical repeats from consuming further attempts).
            pass
        else:
            streak += 1
        # --- Refund (R1/R3, idempotent) ---
        # The refund applies to the ATTEMPT quota only (net = gross -
        # refunds, capped at 6 net / 12 gross). The ROUND counter
        # (plan_rounds_today) is NOT refunded: it stays a true metric of
        # rounds completed and its 6/day cap remains the ultimate bound
        # on productive planning. Refunding the round would make the
        # metric meaningless and break the round-cap semantics (a
        # productive plan would appear to consume no round at all).
        refund_reason = None
        max_refunds = int(CFG.get("max_plan_refunds_per_project_per_day", 6))
        if refunds < max_refunds:
            already = db.execute("""SELECT 1 FROM events WHERE project_id=? AND stage='plan_refund'
              AND task_id=? LIMIT 1""", (project_id, attempt_id)).fetchone()
            if not already:
                if kind == "productive":
                    refund_reason = "productive"
                elif kind == "transport":
                    max_transport = int(CFG.get("max_transport_refunds_per_project_per_day", 3))
                    # transport was already incremented above; refund only
                    # the first 3 transport failures of the day.
                    if transport <= max_transport:
                        refund_reason = "transport"
                if refund_reason:
                    db.execute("""INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)""",
                               (project_id, attempt_id, "plan_refund",
                                f"plan refund: attempt {attempt_id} reason={refund_reason}; net quota restored by 1"))
                    refunds += 1
        if refund_reason:
            # D1: record the refund's day alongside the count, so
            # diagnose_stall (which scopes refunds by plan_refund_date)
            # reads the same numbers as the quota gate. Production code
            # never wrote this column before, which made diagnose_stall
            # always report refunds 0 / net = gross.
            db.execute("""UPDATE projects SET plan_no_output_streak=?,plan_productive_today=?,
              plan_transport_failures_today=?,plan_refunds_today=?,plan_refund_date=? WHERE id=?""",
                       (streak, productive, transport, refunds, today, project_id))
        else:
            db.execute("""UPDATE projects SET plan_no_output_streak=?,plan_productive_today=?,
              plan_transport_failures_today=?,plan_refunds_today=? WHERE id=?""",
                       (streak, productive, transport, refunds, project_id))
        if row["status"] == "active" and streak >= int(CFG.get("max_plan_no_output_streak", 2)):
            reason = (f"output fuse: {streak} consecutive completed planning attempts "
                      "produced no valid tasks")
            db.execute("UPDATE projects SET status='paused',status_reason=?,fuse_reason=? WHERE id=?",
                       (reason, reason, project_id))
            db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                       (project_id, "output_fuse", reason + f" (attempt {attempt_id})"))
        db.commit()
    except Exception:
        db.rollback()
        raise


# D3 (2026-12-02): first-takeover planning must never diff from the root
# commit. A full-history diff explodes the L2 reservation bound and
# self-locks planning (last_audited_sha is only set on a real completed
# plan, so a NULL baseline would otherwise stay NULL forever).
# Incremental planning keeps the baseline..HEAD diff, capped with an
# audit record when it is oversized -- never silently truncated.
MAX_PLAN_DIFF_BYTES = 400_000
MAX_OVERVIEW_BYTES = 8192


def first_takeover_overview(db, p, cwd, head, files, source_count):
    """Bounded project overview for first-takeover planning (D3).

    Used only when last_audited_sha is NULL. The planner gets the
    project's goal, structure, key config and recent changes -- never a
    full-history diff. The result is capped so the L2 reservation bound
    stays small. Never raises for missing optional inputs.
    """
    sections = ["FIRST-TAKEOVER OVERVIEW -- no audited baseline exists for this project. "
                "This is a BOUNDED overview, not a full history diff and not a complete audit. "
                "Plan from it; read specific files only as the planning problem requires."]
    try:
        goal_text = Path(p["goal_path"]).read_text(errors="replace")[:3000] if p["goal_path"] else ""
    except Exception:
        goal_text = ""
    if goal_text.strip():
        sections.append("GOAL:\n" + goal_text.strip())
    suffix_counts = {}
    for f in files:
        key = f.suffix.lower() or "(no suffix)"
        suffix_counts[key] = suffix_counts.get(key, 0) + 1
    top_suffixes = sorted(suffix_counts.items(), key=lambda kv: -kv[1])[:8]
    listed = [str(f) for f in files[:100]]
    structure = (f"STRUCTURE: {len(files)} tracked files, {source_count} source files; "
                 "by suffix: " + ", ".join(f"{s}={n}" for s, n in top_suffixes))
    if listed:
        structure += f"; first {len(listed)} paths: " + ", ".join(listed)
    sections.append(structure)
    try:
        cfg_keys = {k: CFG.get(k) for k in ("planner_model", "max_plan_attempts_per_project_per_day",
                                            "max_plan_actual_attempts_per_project_per_day",
                                            "max_l2_cost_per_day") if k in CFG}
        sections.append("CONFIG: " + json.dumps(cfg_keys, ensure_ascii=False))
    except Exception:
        pass
    try:
        log = git(cwd, "log", "--oneline", "-10").decode(errors="replace").strip()
        if log:
            sections.append("RECENT COMMITS:\n" + log)
    except Exception:
        pass
    try:
        root = git(cwd, "rev-list", "--max-parents=0", head).decode().splitlines()[-1]
        stat = git(cwd, "diff", "--stat", root, head).decode(errors="replace").strip()
        if stat:
            sections.append("CHANGES SINCE ROOT (stat only, no file contents):\n" + stat[:1500])
    except Exception:
        pass
    overview = "\n".join(sections)
    if len(overview) > MAX_OVERVIEW_BYTES:
        overview = overview[:MAX_OVERVIEW_BYTES] + "\n[overview truncated to bound]"
    return overview


def _classify_plan_failure(exc):
    """D2: classify a planning failure into one of the four evidence
    categories. Returns (category, record_kind): category is the
    evidence label for the plan_failure event; record_kind is the
    _record_plan_attempt kind (counting semantics). A model_call failure
    counts as transport (the plan never ran, the failure is transient
    and outside the project's control), except INVALID_SCHEMA, which
    keeps kind 'invalid' (the plan completed but was unusable)."""
    s = str(exc)
    if s in ("L2_BUDGET_EXCEEDED", "BUDGET_EXCEEDED"):
        return "budget_precheck", "budget"
    if s == "INVALID_SCHEMA":
        return "model_call", "invalid"
    if s == "empty architecture response":
        return "model_call", "transport"
    return "transport", "transport"


def _plan_fingerprint(head, baseline, model):
    return f"{(head or '')[:12]}:{(baseline or 'none')[:12]}:{model or ''}"


def _identical_budget_precheck(db, p, cwd):
    """D4: True (returns the fingerprint) when the last planning failure
    was a budget precheck under identical conditions -- same HEAD,
    baseline, planner model, same UTC day. The L2 spend can only have
    grown since, so the precheck would necessarily fail again; do not
    reserve an attempt for it. Returns None otherwise. Never raises."""
    try:
        head = git(cwd, "rev-parse", "HEAD").decode().strip()
    except Exception:
        return None
    fingerprint = _plan_fingerprint(head, p["last_audited_sha"], CFG.get("planner_model"))
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        row = db.execute("""SELECT summary, date(ts) AS d FROM events WHERE project_id=?
          AND stage='plan_failure' ORDER BY id DESC LIMIT 1""", (p["id"],)).fetchone()
    except Exception:
        return None
    if row is None or row["d"] != today:
        return None
    summary = row["summary"] or ""
    if "category=budget_precheck" not in summary:
        return None
    if f"fingerprint={fingerprint}" not in summary:
        return None
    return fingerprint


def _d4_after_failure(db, p, client):
    """D4: after a planning failure, route consecutive failures into the
    existing diagnosis / advisor / pause mechanisms. Counts today's
    plan_failure events in the budget_precheck and model_call
    categories only: transport failures have their own tested regime
    (refunds + net/gross caps, R4 -- test_attempt_cap_bounds_transport_failures
    expects 9 transport attempts to be allowed), and no_output is
    already handled by the output fuse. At 3+ with zero productive
    plans today, consults the advisor (best-effort) and pauses the
    project for diagnosis. Never raises, and never overwrites a pause
    another mechanism already set (e.g. the output fuse or an env block)."""
    try:
        current = db.execute("SELECT status FROM projects WHERE id=?", (p["id"],)).fetchone()
        if current is None or current["status"] != "active":
            return
        row = db.execute("""SELECT count(*) FROM events WHERE project_id=?
          AND stage='plan_failure' AND date(ts)=date('now')
          AND (summary LIKE '%category=budget_precheck%'
               OR summary LIKE '%category=model_call%')""", (p["id"],)).fetchone()
        failures = row[0] if row else 0
        if failures < 3:
            return
        prod = db.execute("SELECT plan_productive_today FROM projects WHERE id=?",
                          (p["id"],)).fetchone()
        if prod and (prod[0] or 0) > 0:
            return
        recent = db.execute("""SELECT summary FROM events WHERE project_id=?
          AND stage='plan_failure' AND date(ts)=date('now')
          ORDER BY id DESC LIMIT 3""", (p["id"],)).fetchall()
        detail = "\n".join((r["summary"] or "")[:400] for r in recent)
        advice, advisor_model = None, None
        if client is not None:
            try:
                advice, advisor_model = consult_advisor(
                    client,
                    f"Project {p['id']} ({p['cwd']}) has {failures} consecutive planning "
                    "failures today with no productive plan. Recent failures:\n" + detail +
                    "\nWhat is the most likely cause and the next diagnostic step? "
                    "Keep the answer short and concrete.")
            except Exception:
                advice, advisor_model = None, None
        reason = (f"planning failures: {failures} consecutive planning failures today "
                  "(no productive plan); advisor consulted; paused for diagnosis")
        db.execute("""UPDATE projects SET status='paused',status_reason=?,fuse_reason=? WHERE id=?""",
                   (reason, reason, p["id"]))
        db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                   (p["id"], "plan_failures_paused",
                    reason + (f"; advisor ({advisor_model}): {(advice or '')[:500]}" if advice else "; advisor gave no answer")))
    except Exception as exc:
        print("D4 consecutive-failure handling skipped:", error_summary(exc), flush=True)


def plan(db,p):
    try:
        return _plan(db,p)
    except subprocess.CalledProcessError as exc:
        db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                   (p["id"],"plan_error",error_summary(exc)))
        raise


def _plan(db,p):
    # Fresh row: the loop's snapshot may be stale (status/counters).
    p = db.execute("SELECT * FROM projects WHERE id=?", (p["id"],)).fetchone()
    today = datetime.now(timezone.utc).date().isoformat()
    # Round cap REMOVED as an execution gate (GPT 2026-12-01 final
    # correction): successful planning rounds are counted truthfully
    # (plan_rounds_today still increments on completion) but must not
    # act as an independent 6/day limit -- otherwise 6 productive rounds
    # would force a stop and the dynamic quota (net 6 / gross 12) would
    # lose its value. The attempt caps (net 6, gross 12), the output
    # fuse, the progress fuse, the L2 budget and the cooldown remain the
    # binding limits. A round consumes one attempt, so rounds are still
    # bounded by the gross attempt cap (12/day).
    if not Path(p["goal_path"]).is_file():
        return False
    if p["status"] != "active":
        return False
    # P0-04 §3: a pending cost fuse never licenses a new planning round.
    # The fuse is evaluated (and the project paused) by the dispatch
    # loop; planning must not spend a reserved attempt while it is set.
    if p["fuse_pending"]:
        return False
    # Construction first (P0-02 R1.2): while a task is claimable or
    # running, no L2 planning and no architecture refresh are dispatched
    # at all. The replan path cannot bypass this -- it only sets a flag;
    # the guard here decides. P0-04 §4: a pending task whose prerequisites
    # are not done is NOT live work -- it cannot be claimed, so it must
    # not block a repair plan for its blocked prerequisite. (The old
    # check counted any pending task, which deadlocked exactly that
    # repair: A blocked, B pending on A, replan A requested, but _plan
    # refused because B was pending.)
    live = db.execute("""SELECT 1 FROM tasks t WHERE t.project_id=? AND
      (t.status='running' OR (t.status='pending' AND NOT EXISTS
       (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.depends_on_task_id
        WHERE d.task_id=t.id AND dt.status<>'done'))) LIMIT 1""",
                      (p["id"],)).fetchone()
    if live:
        return False
    # P0-04 §4: repair mode -- pending tasks exist but none is claimable,
    # so planning runs to repair a blocked prerequisite. A plan in this
    # mode is productive only if it actually repairs the deadlock (see
    # the outcome classification after the inserts).
    repair_mode = db.execute("SELECT 1 FROM tasks WHERE project_id=? AND status='pending' LIMIT 1",
                             (p["id"],)).fetchone() is not None
    cwd = repo(p["cwd"])
    if changes(cwd):
        raise Failure("dirty project")
    identical = _identical_budget_precheck(db, p, cwd)
    if identical:
        # D4: the identical budget precheck would necessarily fail again
        # (same input, model and budget conditions; L2 spend can only
        # have grown). Do not reserve an attempt; pause (budget class,
        # so the autonomous day-cut resume can revive it when the
        # budget recovers) instead of spinning every cycle.
        reason = ("planning budget precheck would necessarily fail again "
                  f"(identical input/model/budget; fingerprint={identical}): "
                  "L2_BUDGET_EXCEEDED; paused until conditions change (planning_exhausted)")
        db.execute("""UPDATE projects SET status='paused',status_reason=?,fuse_reason=? WHERE id=?""",
                   (reason, reason, p["id"]))
        db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                   (p["id"], "plan_precheck_skipped",
                    f"identical budget precheck skipped (no attempt reserved): fingerprint={identical}; "
                    "planning_exhausted until the budget recovers"))
        return False
    allowed, attempt_id = reserve_plan_attempt(db, p["id"])
    if not allowed:
        return False
    outcome = {"kind": "transport"}
    attempt_ctx = {"model": CFG["planner_model"]}
    # D2/D4: defined before the try so the failure handlers can always
    # reference them (a failure before their first assignment inside the
    # try must not mask the original error).
    client = None
    head = ""
    baseline = None
    try:
        client = Clients(db,p)
        head = git(cwd,"rev-parse","HEAD").decode().strip()
        path = Path(p["arch_path"])
        if path.resolve().parent != cwd:
            raise Failure("invalid architecture path")
        files = sorted({Path(os.fsdecode(name)) for name in git(cwd,"ls-files","-z").split(b"\0") if name})
        files = [file for file in files if file != Path(path.name)]
        source_count = sum(file.suffix.lower() in SOURCE_SUFFIXES for file in files)
        baseline = p["last_audited_sha"]
        if baseline:
            try:
                git(cwd,"cat-file","-e",f"{baseline}^{{commit}}")
            except subprocess.CalledProcessError:
                baseline = None
        if not baseline:
            # D3: first-takeover mode. No audited baseline exists, so do
            # NOT fabricate one and do NOT diff from the root commit.
            # Use a bounded overview instead; last_audited_sha stays NULL
            # until a plan actually completes (see the success path).
            diff = first_takeover_overview(db, p, cwd, head, files, source_count)
        else:
            diff = git(cwd,"diff",baseline,head,"--").decode(errors="replace")
            if len(diff) > MAX_PLAN_DIFF_BYTES:
                # Incremental mode with oversized context: truncate, but
                # never silently -- record what was omitted for audit.
                total = len(diff)
                kept = diff[:MAX_PLAN_DIFF_BYTES]
                diff = (kept + f"\n[plan context truncated: kept {len(kept)} of {total} bytes "
                        f"of diff {baseline[:12]}..{head[:12]}; full range available in git]")
                db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                           (p["id"], "plan_context_truncated",
                            f"planning diff truncated: kept {len(kept)} of {total} bytes "
                            f"({baseline[:12]}..{head[:12]}); prompt used the truncated range only"))
        arch = None
        arch_reused = False
        if source_count >= 10:
            # P0-03 03C: the same source state (same HEAD) as the last
            # audit reuses the architecture file -- no model call, no
            # rewrite. The refresh is still inside the planning-attempt
            # gate (the reservation above), so it can never bypass the
            # attempt cap.
            if p["last_arch_sha"] == head and path.is_file() and path.stat().st_size > 0:
                arch_reused = True
            else:
                try:
                    arch = client.audit("architecture","Refresh architecture, at most 1500 characters.\n"+diff)
                    if not isinstance(arch, str) or not arch.strip():
                        raise Failure("empty architecture response")
                except Exception as exc:
                    # AUTONOMOUS-V1 §2 decision 6: a proxy failure is an
                    # environment block even here -- do not swallow it as
                    # an architecture warning and spend an L2 attempt.
                    if str(exc) == "PROXY_AUTH_ERROR":
                        raise
                    db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                               (p["id"],"architecture_warning",error_summary(exc)))
                    arch = None
        if not arch_reused:
            path.write_text(local_architecture(files, source_count) if arch is None else arch[:1500])
            if git(cwd,"status","--porcelain","--",path.name):
                git(cwd,"add","--",path.name)
                git(cwd,"commit","-m","Refresh architecture","--",path.name)
            if arch is not None:
                # Persist the audited HEAD now (not only on plan success),
                # so a failed plan does not re-audit the same state.
                db.execute("UPDATE projects SET last_arch_sha=? WHERE id=?",
                           (git(cwd,"rev-parse","HEAD").decode().strip(), p["id"]))
        def check(obj):
            if not isinstance(obj,dict) or set(obj)!={"direction","tasks"} or obj["direction"] not in ("ON_TRACK","REPAIR","ALL_DONE"):
                raise ValueError("invalid direction")
            items = obj["tasks"]
            # P0-03 03C: a batch may hold 1-8 valid tasks. A single
            # prerequisite blocking everything is a legitimate one-task
            # batch; tasks must never be split just to reach a count.
            if not isinstance(items,list) or (len(items)!=0 if obj["direction"]=="ALL_DONE" else not 1<=len(items)<=8):
                raise ValueError("invalid task count")
            for item in items:
                # A replacement reuses the blocked task's acceptance
                # criteria (verify_cmd, allowed_files, env_requires):
                # the work is the same, only the fix differs, and the
                # original's verify_cmd is the validated, allowlisted
                # one. Letting the model invent a new verify_cmd for a
                # replacement produced unsafe commands (e.g. containing
                # "start"/"dev"/"rm -rf") that failed the contract check
                # and fused the project on 2026-12-01. The override runs
                # before contract() so the validated values are the ones
                # actually inserted; the planner still decides the title,
                # prompt and tier.
                if "replaces" in item:
                    orig = db.execute(
                        "SELECT verify_cmd,allowed_files_json,env_requires_json "
                        "FROM tasks WHERE id=? AND project_id=?",
                        (item["replaces"], p["id"])).fetchone()
                    if orig is not None:
                        item["verify_cmd"] = orig["verify_cmd"]
                        item["allowed_files"] = json.loads(orig["allowed_files_json"])
                        if orig["env_requires_json"]:
                            item["env_requires"] = json.loads(orig["env_requires_json"])
                contract(item)
            # P0-04 §4: a replacement must be 1:1. Two new tasks may not
            # claim to replace the same blocked task.
            replaced = [item["replaces"] for item in items if "replaces" in item]
            if len(replaced) != len(set(replaced)):
                raise ValueError("duplicate replaces target")
            return obj
        def route(prompt):
            # Mutual backup (P0-02 R1.1, P0-04 §1): the planner tries
            # models in order -- planner model (glm-5.3), deepseek (the
            # L2 backup), then the first free model -- skipping any that
            # raises a failover-eligible error (429 / recoverable
            # transport) or returns an empty response. An empty response
            # is as unusable as a transport failure: the next model gets
            # one attempt instead of structured() retrying the same model
            # and burning the planning attempt on empty output (which
            # fused the project on 2026-12-01 when glm-5.3 returned empty
            # twice; the deepseek-only fallback did not help because
            # deepseek returned empty too). Budget failures, auth errors,
            # region gates, and any other permanent failure never fall
            # back -- that would evade the L2 cap and waste the other
            # model's quota.
            models = [CFG["planner_model"], "deepseek-v4.1-flash"]
            free = free_pool.audit_model_ids()
            if free and free[0] not in models:
                models.append(free[0])
            first_exc = None
            for model in models:
                attempt_ctx["model"] = model
                try:
                    answer = client.call(model, "L2", prompt, go=True)
                except Failure as exc:
                    if str(exc) not in FAILOVER_ELIGIBLE:
                        raise
                    if first_exc is None:
                        first_exc = exc
                    continue
                if answer is not None and str(answer).strip():
                    return answer
                # Empty response: try the next model.
            if first_exc is not None:
                raise first_exc
            return ""
        pending = [r[0] for r in db.execute("SELECT title FROM tasks WHERE project_id=? AND status='pending'",(p["id"],))]
        replan = db.execute("SELECT id,summary FROM events WHERE project_id=? AND stage='replan' ORDER BY id",(p["id"],)).fetchall()
        guidance = "\n".join(r["summary"] for r in replan)
        # Persistent replan guidance (GPT 2026-12-01 final correction):
        # replan EVENTS are one-shot -- consumed by the first planning
        # round after they are created -- so a round that does not
        # replace the blocked task loses the request entirely. The D3/D5/
        # M1 replan events (2026-11-30) were consumed by an earlier round
        # that created a duplicate tsc task instead, and the planner never
        # saw them again. The tasks table is the persistent source: every
        # blocked task flagged for replan is listed here, with its last
        # error, until a replacement supersedes it. This is not a
        # blacklist or a task exception -- it is the planner's factual
        # input about what is actually blocked.
        blocked_replan = db.execute(
            "SELECT id,title,last_error FROM tasks WHERE project_id=? AND status='blocked' AND replan_requested=1 ORDER BY id",
            (p["id"],)).fetchall()
        blocked_guidance = "\n".join(
            f"BLOCKED NEEDS REPLACEMENT {r['id']}: {r['title']} -- last error: {((r['last_error'] or '')[:600])}"
            for r in blocked_replan)
        # Recently completed work, so the planner does not re-create a
        # task whose goal is already met (e.g. re-clearing tsc errors
        # that a done task already cleared at this HEAD). The dedup
        # catches exact triples; this summary gives the planner the FACTS
        # so it does not invent a differently-worded duplicate. A task
        # whose goal is already satisfied must not be re-created.
        done_recent = db.execute(
            "SELECT title,commit_sha FROM tasks WHERE project_id=? AND status='done' ORDER BY updated_at DESC LIMIT 8",
            (p["id"],)).fetchall()
        done_guidance = "\n".join(
            f"ALREADY DONE (do not re-create): {r['title']} (commit {(r['commit_sha'] or '')[:12]})"
            for r in done_recent)
        # Live tasks, for content de-duplication (R1.3): a plan that only
        # re-creates tasks already waiting to be built produces nothing.
        existing_live = {(r["title"], r["prompt"], r["verify_cmd"]) for r in db.execute(
            "SELECT title,prompt,verify_cmd FROM tasks WHERE project_id=? AND status IN ('pending','running','blocked')",
            (p["id"],))}
        # Duplicate-task governance (GPT 2026-12-01 §4): the dedup above
        # only covers live tasks. A plan that re-creates a task already
        # DONE at the current HEAD (e.g. 7f65-0 re-clearing the 68 tsc
        # errors that a4f6f1ba-0 already cleared at the same HEAD) is
        # also a duplicate -- the goal is already satisfied and the
        # coder would find no diff. Skip exact (title, prompt,
        # verify_cmd) matches against done tasks AT THE CURRENT HEAD
        # only: if HEAD moved, the work may have regressed and the
        # planner may legitimately re-create the task (the coder's
        # no_empty_commit path then handles the still-done case).
        existing_done_at_head = {(r["title"], r["prompt"], r["verify_cmd"]) for r in db.execute(
            "SELECT title,prompt,verify_cmd FROM tasks WHERE project_id=? AND status='done' AND commit_sha=?",
            (p["id"], head))}
        result = structured(route,
            "Audit direction and plan distinct next tasks. JSON {direction: ON_TRACK|REPAIR|ALL_DONE, "
            "tasks: array of 1-8 {title,tier:normal|high,prompt,allowed_files,verify_cmd} or [] when ALL_DONE}. "
            "A batch may hold a single task when only one prerequisite blocks everything; "
            "never split a task just to reach a count. "
            "If a new task replaces a blocked task that was flagged for replan, set its optional "
            "\"replaces\" field to that blocked task's id (1:1, one new task per blocked task). "
            "Only a task that names a blocked task in \"replaces\" supersedes it; an unrelated "
            "new task never releases a blocked task's constraints, and a blocked task with no "
            "named replacement stays blocked. "
            "Every verify_cmd must write any temporary reports or artifacts under /tmp/ and must never "
            "write those reports or artifacts inside the repository. "
            "verify_cmd must be one of the authorized acceptance forms: an exact command from the "
            "project's controlled acceptance set, OR `cd frontend && npx tsc --noEmit`, OR "
            "`cd frontend && npm test`, OR `cd frontend && node --test tests/<name>.test.ts` "
            "(optionally prefixed with `npx tsc --noEmit && `) where <name>.test.ts is an existing "
            "test file, OR a structured capability spec `CAPABILITY:{\"type\": ...}` with type one of "
            "tsc_no_diag / file_contains / content_count_at_least / run_test_file and file paths under "
            "frontend/. Do NOT use `npm test -- --run` (node --test ignores --run and runs the full "
            "suite); do NOT invent other shell pipelines, grep chains or command substitutions. "
            "Hard rule: for batch merges, patch restores, multi-file refactors or directory-level moves, "
            "allowed_files MUST use directory-level wildcards such as src/**, internal/**, frontend/src/**; "
            "only single-file tweaks may use exact file paths. "
            "Do NOT create a task whose goal is already satisfied by a task in the ALREADY DONE list below; "
            "if a blocked task is listed under BLOCKED NEEDS REPLACEMENT, create its replacement (with the "
            "\"replaces\" field) instead of an unrelated task. Pending: "
            +json.dumps(pending)+"\n"+guidance+"\n"+blocked_guidance+"\n"+done_guidance+"\n"+diff,check)
        if result["direction"] == "ALL_DONE":
            # P0-03 03C / P0-04 §5: ALL_DONE needs a completion basis, not
            # just the model's word -- (a) at least one verified done
            # task, (b) no unfinished (pending/running/blocked) task,
            # (c) no unresolved skipped task, (d) the acceptance evidence
            # still matches the current delivery (no GOAL or business-code
            # change since the last done task's commit). Otherwise the
            # plan is an unproductive (empty) attempt, not a completion.
            unfinished = db.execute("SELECT count(*) FROM tasks WHERE project_id=? AND status IN ('pending','running','blocked')",
                                    (p["id"],)).fetchone()[0]
            done_n = db.execute("SELECT count(*) FROM tasks WHERE project_id=? AND status='done'",
                                (p["id"],)).fetchone()[0]
            unresolved = unresolved_skipped(db, p["id"]) if not unfinished and done_n else []
            stale = None
            if not unfinished and done_n and not unresolved:
                last = db.execute("""SELECT commit_sha FROM tasks WHERE project_id=? AND status='done'
                  ORDER BY updated_at DESC LIMIT 1""", (p["id"],)).fetchone()
                sha = last["commit_sha"] if last else ""
                if not sha:
                    # No version evidence at all: the acceptance cannot
                    # be tied to the current delivery, so it does not
                    # prove completion (P0-04 §5d).
                    stale = "(no commit recorded)"
                else:
                    try:
                        cwd = repo(p["cwd"])
                        diff = subprocess.run(["git", "diff", sha, "HEAD", "--", ".", ":!ARCHITECTURE.md"],
                                              cwd=cwd, capture_output=True, text=True, timeout=30)
                        # A missing/invalid sha or a non-empty diff means
                        # the acceptance evidence no longer proves the
                        # current version complete.
                        stale = sha if diff.returncode != 0 or diff.stdout.strip() else None
                    except Exception:
                        stale = sha or "(unreadable)"
            if unfinished or not done_n or unresolved or stale:
                reasons = []
                if unfinished:
                    reasons.append(f"unfinished={unfinished}")
                if not done_n:
                    reasons.append("done=0")
                if unresolved:
                    reasons.append(f"unresolved skipped: {', '.join(unresolved[:5])}")
                if stale:
                    reasons.append(f"acceptance evidence stale since commit {stale}")
                outcome["kind"] = "empty"
                db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                           (p["id"], "plan_all_done_rejected",
                            "ALL_DONE rejected: " + "; ".join(reasons) + "; a model declaration is not completion evidence"))
                return False
        batch = uuid.uuid4().hex
        db.execute("BEGIN IMMEDIATE")
        try:
            db.executemany("UPDATE events SET stage='replanned' WHERE id=?", [(r["id"],) for r in replan])
            inserted = 0
            new_ids = []
            replacements = []
            for i,item in enumerate(result["tasks"]):
                triple = (item["title"], item["prompt"], item["verify_cmd"])
                if triple in existing_live:
                    continue
                if triple in existing_done_at_head:
                    # Goal already satisfied at this HEAD: record it so
                    # the planner's duplicate generation is visible, and
                    # do not dispatch a coder or repeat acceptance.
                    db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                               (p["id"], "plan_duplicate_skipped",
                                f"duplicate of done task skipped: {item['title']!r} already done at {head[:12]}; no coder dispatched"))
                    continue
                tid = f"{batch}-{i}"
                if not insert(db,p["id"],batch,i,tid,item):
                    raise Failure("planning task was not inserted")
                inserted += 1
                new_ids.append(tid)
                existing_live.add(triple)
                if "replaces" in item:
                    replacements.append((item["replaces"], tid))
            # P0-04 §4: a replan request is only discharged by an explicit
            # replacement. A new task that names a blocked task in
            # "replaces" supersedes exactly that task; every other
            # replan_requested task stays blocked. The supersede happens
            # in the SAME transaction as the inserts, with the replacement
            # link, the Astra-use inheritance (§5), and the dependency
            # migration recorded together -- never before the replacement
            # persists. An unrelated new task never releases a blocked
            # task's constraints.
            replaced_any = False
            for old_id, new_id in replacements:
                old = db.execute("SELECT status,replan_requested,astra_used FROM tasks WHERE id=? AND project_id=?",
                                 (old_id, p["id"])).fetchone()
                if old is None or old["status"] != "blocked" or not old["replan_requested"]:
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (p["id"], new_id, "replaces_ignored",
                                f"replaces target {old_id} is not a blocked replan-requested task; no supersede"))
                    continue
                db.execute("UPDATE tasks SET status='skipped',replan_requested=0,updated_at=CURRENT_TIMESTAMP WHERE id=?", (old_id,))
                # §5: the replacement inherits the old task's Astra use,
                # so a new id alone never buys a second Astra adjudication
                # for the same failed problem.
                db.execute("UPDATE tasks SET astra_used=? WHERE id=?", (old["astra_used"], new_id))
                db.execute("INSERT OR IGNORE INTO task_replacements VALUES(?,?)", (old_id, new_id))
                # Dependency migration: every task that waited on the old
                # task now waits on its replacement (the old task will
                # never be done, so the old edge would be unclaimable).
                db.execute("""INSERT OR IGNORE INTO task_deps(task_id,depends_on_task_id)
                  SELECT task_id,? FROM task_deps WHERE depends_on_task_id=?""", (new_id, old_id))
                db.execute("DELETE FROM task_deps WHERE depends_on_task_id=?", (old_id,))
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                           (p["id"], old_id, "superseded",
                            f"superseded by task {new_id} (replaces {old_id}); original kept as skipped for audit"))
                replaced_any = True
            done_now = result["direction"]=="ALL_DONE" and not pending
            # AUTONOMOUS-V1.1 §3: in exploration mode ALL_DONE means
            # "this round is complete", not "the project is over". The
            # delivered version is recorded as a milestone and the
            # project stays active for exploration; the deterministic
            # completion gates above still apply unchanged.
            exploration = bool(p["exploration_mode"])
            milestone_now = result["direction"]=="ALL_DONE" and not pending and exploration
            done_now = done_now and not exploration
            db.execute("""UPDATE projects SET tasks_since_audit=0,last_audited_sha=?,
              status=CASE WHEN status IN ('paused','blocked') THEN status ELSE ? END,
              plan_rounds_today=CASE WHEN last_plan_date=? THEN plan_rounds_today+1 ELSE 1 END,
              last_plan_date=? WHERE id=?""",
                       (git(cwd,"rev-parse","HEAD").decode().strip(),"done" if done_now else "active",
                        today,today,p["id"]))
            if milestone_now:
                head_sha = git(cwd,"rev-parse","HEAD").decode().strip()
                db.execute("UPDATE projects SET delivered_version=?, explore_not_before=? WHERE id=?",
                           (head_sha, time.time() + float(CFG.get("explore_cooldown_seconds", 86400)), p["id"]))
                db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                           (p["id"], "milestone",
                            f"original delivery standard met at {head_sha[:12]}; entering exploration "
                            "(next survey after cooldown)"))
            db.commit()
        except Exception:
            db.rollback()
            raise
        productive = bool(inserted or done_now or milestone_now)
        if repair_mode and inserted and not done_now and not replaced_any:
            # A repair-mode plan that inserts tasks but neither replaces
            # a blocked prerequisite nor produces a claimable task leaves
            # the deadlock untouched -- it counts as no output for the
            # output fuse, so two such plans pause the project instead
            # of polling forever.
            claimable_now = db.execute("""SELECT 1 FROM tasks t WHERE t.project_id=? AND t.status='pending'
              AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.depends_on_task_id
                              WHERE d.task_id=t.id AND dt.status<>'done') LIMIT 1""",
                                       (p["id"],)).fetchone()
            if not claimable_now:
                productive = False
        outcome["kind"] = "productive" if productive else "empty"
        return True
    except Failure as exc:
        # D2: classify the failure and leave a classified evidence event.
        category, kind = _classify_plan_failure(exc)
        # Fingerprint the HEAD at failure time (fresh rev-parse): the
        # arch refresh may have committed during this plan, so the
        # `head` variable can be one commit stale -- and the D4 guard
        # compares against the current HEAD at the next attempt.
        try:
            fp_head = git(cwd, "rev-parse", "HEAD").decode().strip()
        except Exception:
            fp_head = head
        fingerprint = _plan_fingerprint(fp_head, baseline, attempt_ctx["model"])
        if str(exc) == "INVALID_SCHEMA":
            outcome["kind"] = "invalid"
            raw = getattr(exc, "raw", "") or ""
            validation = getattr(exc, "validation_error", "unknown")
            redacted = "\n".join(redact(line) for line in raw.splitlines())[:2000]
            db.execute("INSERT INTO events(project_id,stage,model,summary) VALUES(?,?,?,?)",
                       (p["id"], "plan_schema_error", attempt_ctx["model"],
                        f"attempt {attempt_id}: {validation}; raw (redacted, truncated): {redacted}"))
        else:
            outcome["kind"] = kind
            if str(exc) == "PROXY_AUTH_ERROR":
                # AUTONOMOUS-V1 §2 decision 6: a proxy failure on the
                # planning path is an environment block, not a transport
                # retry. Stop dispatching at once; no failover, no
                # no-output streak growth (outcome stays 'transport').
                db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                           (p["id"], "env_blocked",
                            "proxy authentication failed (407) on planning path: "
                            "no failover, no retry; project paused pending environment recovery"))
                db.execute("""UPDATE projects SET status='paused',
                  status_reason='ENV_BLOCKED: proxy authentication failed (407) on planning path',
                  fuse_reason='ENV_BLOCKED: proxy authentication failed (407) on planning path'
                  WHERE id=?""", (p["id"],))
        db.execute("INSERT INTO events(project_id,stage,model,summary) VALUES(?,?,?,?)",
                   (p["id"], "plan_failure", attempt_ctx["model"],
                    f"attempt {attempt_id}: category={category} fingerprint={fingerprint}; "
                    f"failure (redacted): {redact(str(exc))[:500]}"))
        raise
    except subprocess.CalledProcessError as exc:
        outcome["kind"] = "transport"
        # D2: git failures are transport failures; leave the evidence.
        # (Fresh HEAD, as above: the arch refresh may have committed.)
        try:
            fp_head = git(cwd, "rev-parse", "HEAD").decode().strip()
        except Exception:
            fp_head = head
        fingerprint = _plan_fingerprint(fp_head, baseline, attempt_ctx["model"])
        db.execute("INSERT INTO events(project_id,stage,model,summary) VALUES(?,?,?,?)",
                   (p["id"], "plan_failure", attempt_ctx["model"],
                    f"attempt {attempt_id}: category=transport fingerprint={fingerprint}; "
                    f"failure (redacted): {redact(error_summary(exc))[:500]}"))
        raise
    finally:
        try:
            _record_plan_attempt(db, p["id"], attempt_id, outcome["kind"])
        except Exception as exc:
            print("plan outcome recording failed:", error_summary(exc), flush=True)
        if outcome["kind"] == "empty":
            # D2: a completed plan that produced no valid tasks is a
            # no_output failure; leave the evidence (the output fuse
            # still handles the streak/pause).
            try:
                db.execute("INSERT INTO events(project_id,stage,model,summary) VALUES(?,?,?,?)",
                           (p["id"], "plan_failure", attempt_ctx["model"],
                            f"attempt {attempt_id}: category=no_output; plan completed but produced no new tasks"))
            except Exception as exc:
                print("plan no-output event skipped:", error_summary(exc), flush=True)
        if outcome["kind"] in ("budget", "transport", "invalid"):
            _d4_after_failure(db, p, client)
        try:
            # P0-04 §3D: evaluate the fuse only now that the plan outcome
            # (productive or not) is recorded, so a productive plan is
            # never mistaken for no-progress spend. (The per-call
            # post-settlement check is skipped for L2 for the same reason.)
            check_progress_fuse(db, p["id"])
        except Exception as exc:
            print("post-plan fuse check skipped:", error_summary(exc), flush=True)


def codex_cooldown_remaining(db):
    row = db.execute("SELECT max(cooldown_until) FROM model_health WHERE model_key IN (?,?)",
                     (CFG["coder_default"], CFG["coder_heavy"])).fetchone()
    return max(0.0, (row[0] or 0.0) - time.time())


def progress_check(db):
    """Deterministic cost/progress fuse (P0-02 R8, P0-03 03D). No model calls.

    One evaluation per active project, via the shared llm_clients helper --
    the same evaluation the post-settlement check runs after every paid
    call, so the periodic check and the per-call check can never disagree.
    A project whose fuse is pending (a task was mid-attempt when the
    condition was met) is paused here as soon as the attempt ends and no
    task is running. A check that cannot read its data skips (never pauses
    on unavailable data).
    """
    try:
        for p in db.execute("SELECT * FROM projects WHERE status='active'").fetchall():
            check_progress_fuse(db, p["id"])
    except Exception as exc:
        print("progress check skipped:", error_summary(exc), flush=True)


def reconcile_after_restart(db):
    """Startup reconciliation after a crash or VM restart (P0-02 R18/R21,
    AUTONOMOUS-V1 §4).

    - Running tasks whose HEAD did not move are rolled back to pending
      (pre-existing behaviour).
    - A running task whose HEAD advanced past its recorded base_sha has
      an orphan commit: the commit landed but finish() never recorded
      it. It is auto-verified deterministically (files inside scope +
      verify passes on HEAD); on success the task is recovered -- as
      done when no remote acceptance is required, or as waiting_ci
      through the full CI gate when the project requires it (local
      re-verification is triage, never acceptance). On failure it is
      blocked with structured evidence for Reviewer/human judgement.
      It is never silently re-run: re-running would make the coder
      find no diff and burn dispatch failures. Uncommitted work is
      rolled back first (it is redoable); the landed commit is what
      must be preserved.
    - Orphan reservations (summary IS NULL) are marked determinate: the
      bound is kept as a conservative placeholder because the call may
      have executed server-side, but the row is no longer an ambiguous
      in-flight hold. After this, no reservation row is left unsettled.
    """
    for r in db.execute("SELECT t.*,p.cwd FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.status='running'").fetchall():
        cwd = repo(r["cwd"])
        base = r["base_sha"]
        head = git(cwd, "rev-parse", "HEAD").decode().strip()
        if not base or head == base:
            # No commit landed: the uncommitted work is redoable, so the
            # pre-existing rollback-to-pending behaviour stands.
            rollback(cwd, "HEAD")
            db.execute("UPDATE tasks SET status='pending' WHERE id=?", (r["id"],))
            continue
        # A commit landed. Roll back any uncommitted work first (it is
        # redoable; the landed commit is what must be preserved), then
        # decide from the orphan commits alone on a clean tree.
        rollback(cwd, "HEAD")
        orphans = _orphan_commits(db, cwd, base)
        if not orphans:
            db.execute("UPDATE tasks SET status='pending' WHERE id=?", (r["id"],))
            continue
        p = db.execute("SELECT * FROM projects WHERE id=?", (r["project_id"],)).fetchone()
        ok, why = verify_orphan(db, p, r, orphans)
        if ok:
            sha = orphans[0][0]
            persist_task_evidence(db, r["id"], {
                "stage": "orphan_recovery", "command": r["verify_cmd"],
                "exit_code": 0, "timeout": False,
                "orphan_commits": [s for s, _ in orphans],
                "ts": datetime.now(timezone.utc).isoformat(),
            })
            if ci_enabled(db, p):
                # V1.1 §6: local re-verification is triage, not
                # acceptance. A project that requires remote acceptance
                # must run the orphan commit through the full CI gate;
                # marking it done on local verify alone would bypass
                # that gate. The commit is preserved and the task waits
                # for the CI run (claim-first, so a run triggered by
                # the dead cycle is adopted, not duplicated).
                db.execute("UPDATE tasks SET commit_sha=? WHERE id=?", (sha, r["id"]))
                try:
                    trigger_acceptance(db, p, r, sha)
                except Failure as exc:
                    db.execute("UPDATE tasks SET status='waiting_ci', last_error=? WHERE id=?",
                               (error_summary(exc), r["id"]))
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (r["project_id"], r["id"], "orphan_ci_pending",
                                f"commit {sha[:12]} landed before the crash; local re-verification passed, "
                                f"but acceptance is still pending ({error_summary(exc)}); task waits for CI"))
                else:
                    db.execute("UPDATE tasks SET status='waiting_ci' WHERE id=?", (r["id"],))
                    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                               (r["project_id"], r["id"], "orphan_recovered",
                                f"commit {sha[:12]} landed before the crash but finish() never ran; "
                                "local re-verification passed; task waits for CI acceptance, not done yet"))
                continue
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                       (r["project_id"], r["id"], "orphan_recovered",
                        f"commit {sha[:12]} landed before the crash but finish() never ran; "
                        "deterministic re-verification passed; task recovered as done"))
            finish(db, p, r, "done", sha=sha)
        else:
            db.execute("""UPDATE tasks SET status='blocked',
              last_error=? WHERE id=?""",
                       (json.dumps({"orphan_commits": [s for s, _ in orphans],
                                    "reason": why}, ensure_ascii=False), r["id"]))
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                       (r["project_id"], r["id"], "orphan_commit",
                        f"commit(s) {[s[:12] for s, _ in orphans]} landed but finish() never ran; "
                        f"auto-verification failed ({why}); blocked for Reviewer/human"))
    db.execute("""UPDATE events SET summary='reservation orphaned by restart (bound retained)'
                  WHERE summary IS NULL AND reserved_cost IS NOT NULL""")


def _dep_cycle(db, project_id):
    """Return a dependency cycle (list of task ids) in the project's
    task_deps, or None. Iterative DFS; the graph is small."""
    edges = {}
    for r in db.execute("""SELECT d.task_id, d.depends_on_task_id FROM task_deps d
      JOIN tasks t ON t.id=d.task_id WHERE t.project_id=?""", (project_id,)).fetchall():
        edges.setdefault(r["task_id"], []).append(r["depends_on_task_id"])
    WHITE, GREY, BLACK = 0, 1, 2
    color = {}
    for start in edges:
        if color.get(start, WHITE) != WHITE:
            continue
        stack = [(start, iter(edges.get(start, [])))]
        path = [start]
        color[start] = GREY
        while stack:
            node, it = stack[-1]
            advanced = False
            for nxt in it:
                c = color.get(nxt, WHITE)
                if c == GREY:
                    i = path.index(nxt)
                    return path[i:] + [nxt]
                if c == WHITE:
                    color[nxt] = GREY
                    path.append(nxt)
                    stack.append((nxt, iter(edges.get(nxt, []))))
                    advanced = True
                    break
            if not advanced:
                stack.pop()
                path.pop()
                color[node] = BLACK
    return None


def replacement_ids_for(db, old_task_id):
    """Replacement task ids for a superseded task (P0-04 §4/§5).
    Reads task_replacements first; falls back to parsing the legacy
    superseded-event summary ("superseded by task X" or "new tasks:
    X, Y") for rows the v5 backfill missed."""
    rows = db.execute("SELECT new_task_id FROM task_replacements WHERE old_task_id=?",
                      (old_task_id,)).fetchall()
    if rows:
        return [r["new_task_id"] for r in rows]
    ev = db.execute("""SELECT summary FROM events WHERE task_id=? AND stage='superseded'
      ORDER BY id DESC LIMIT 1""", (old_task_id,)).fetchone()
    if not ev:
        return []
    m = re.search(r"superseded by task (\S+)", ev["summary"] or "")
    if m:
        return [m.group(1)]
    m = re.search(r"new tasks: ([^;)]+)", ev["summary"] or "")
    if m:
        return [t.strip() for t in m.group(1).split(",") if t.strip()]
    return []


def _task_resolved(db, task_id, seen=frozenset()):
    """Is a skipped task resolved? (P0-04 §5) A task is resolved when it
    was explicitly skipped via resolve_blocked, or when every recorded
    replacement is itself resolved (a done task, or a skipped task that
    is itself resolved). A superseded task whose replacement is not done
    (or is missing) is unresolved. Cycles are unresolved."""
    if task_id in seen:
        return False
    seen = seen | {task_id}
    st = db.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if st is None:
        return False
    if st["status"] == "done":
        return True
    if st["status"] != "skipped":
        return False
    superseded = db.execute("""SELECT 1 FROM events WHERE task_id=? AND stage='superseded' LIMIT 1""",
                            (task_id,)).fetchone()
    if not superseded:
        return True  # explicit skip via resolve_blocked
    repls = replacement_ids_for(db, task_id)
    if not repls:
        return False
    return all(_task_resolved(db, r, seen) for r in repls)


def unresolved_skipped(db, project_id):
    """Skipped tasks of a project that are NOT yet resolved (P0-04 §5).
    An unresolved skipped task must not be treated as completed."""
    return [t["id"] for t in db.execute(
        "SELECT id FROM tasks WHERE project_id=? AND status='skipped'", (project_id,)).fetchall()
        if not _task_resolved(db, t["id"])]


def diagnose_stall(db, project_id):
    """Diagnose why a project has no claimable task and no running task
    (P0-04 §4/§5). Returns (kind, detail) or (None, None) when there is
    no diagnosable stall (the caller then just returns False and the
    loop retries). Kinds: 'deadlock' (a pending task waits on a blocked
    prerequisite), 'unclaimable' (a pending task waits on a skipped or
    missing prerequisite, or a dependency cycle), 'planning_exhausted'
    (no pending tasks and no planning attempt or L2 budget left),
    'goal_missing' (GOAL.md absent). A diagnosable stall pauses the
    project with the reason instead of polling silently forever.
    """
    p = db.execute("SELECT goal_path FROM projects WHERE id=?", (project_id,)).fetchone()
    if p is None or not Path(p["goal_path"]).is_file():
        return "goal_missing", "GOAL.md is missing; cannot plan"
    pending = db.execute("SELECT id FROM tasks WHERE project_id=? AND status='pending'",
                         (project_id,)).fetchall()
    if not pending:
        # No constructible tasks at all. Pause only when planning is
        # actually exhausted (attempt/round cap or L2 budget), not on a
        # transient refusal.
        today = datetime.now(timezone.utc).date().isoformat()
        row = db.execute("""SELECT plan_attempts_today,plan_attempt_date,plan_refunds_today,
          plan_refund_date FROM projects WHERE id=?""",
                         (project_id,)).fetchone()
        gross = row["plan_attempts_today"] if row and row["plan_attempt_date"] == today else 0
        refunds = row["plan_refunds_today"] if row and row["plan_refund_date"] == today else 0
        attempts = max(0, gross - refunds)
        if attempts >= int(CFG.get("max_plan_attempts_per_project_per_day", 6)) or gross >= int(CFG.get("max_plan_actual_attempts_per_project_per_day", 12)):
            return "planning_exhausted", (
                f"planning quota exhausted (net {attempts}/{CFG.get('max_plan_attempts_per_project_per_day', 6)}/day, gross {gross}/{CFG.get('max_plan_actual_attempts_per_project_per_day', 12)}/day, refunds {refunds}); "
                "no constructible tasks; paused until tomorrow")
        l2_committed, _ = project_day_cost(db, project_id, stage="L2")
        if l2_committed >= float(CFG.get("max_l2_cost_per_day", 1.5)):
            return "planning_exhausted", (
                f"L2 budget exhausted (${l2_committed:.2f}/${float(CFG.get('max_l2_cost_per_day', 1.5)):.2f}/day); "
                "no constructible tasks; paused until tomorrow")
        return None, None
    # There are pending tasks but none is claimable. Find why.
    for t in pending:
        deps = db.execute("""SELECT d.depends_on_task_id AS dep, dt.status AS st
          FROM task_deps d LEFT JOIN tasks dt ON dt.id=d.depends_on_task_id
          WHERE d.task_id=?""", (t["id"],)).fetchall()
        for dep in deps:
            if dep["st"] is None:
                return "unclaimable", f"task {t['id']} waits on missing task {dep['dep']}"
            if dep["st"] == "skipped":
                return "unclaimable", (
                    f"task {t['id']} waits on {dep['dep']} which is skipped and will never be done; "
                    "the prerequisite needs a replacement or the dependent needs re-planning")
            if dep["st"] == "blocked":
                reason = db.execute("SELECT last_error FROM tasks WHERE id=?", (dep["dep"],)).fetchone()
                return "deadlock", (
                    f"task {t['id']} is pending but blocked by {dep['dep']} (blocked: "
                    f"{(reason['last_error'] or '')[:120]}); no repair replaced it")
    cycle = _dep_cycle(db, project_id)
    if cycle:
        return "unclaimable", "dependency cycle: " + " -> ".join(cycle)
    return None, None


# ---------------------------------------------------------------------------
# Problem Solver mode: internal autonomous problem-solving.
#
# When normal construction stalls on a blocked prerequisite, the
# orchestrator enters problem-solving mode for ONE blocked task per
# cycle instead of pausing and waiting for a human. It gathers the
# real evidence, classifies the block, and takes one bounded action
# (retry / request a replan / defer). A replan request lets the
# planner create a replacement task on the next planning round; a
# retry reopens the task with fresh attempt counters. Every action
# and its reasoning are recorded as a `problem_solve` event, so the
# run record distinguishes autonomous pipeline judgement from
# program automation and from Muse/manual intervention.
#
# Guards (no infinite loops, no wasted model calls):
# - At most one problem-solve action per cycle (one blocked task).
# - A task is only problem-solved when its last_error changed since
#   the last problem_solve event for it (same error = the previous
#   action did not help; do not repeat it).
# - The advisor (Codex/Sol) is called only when deterministic
#   evidence cannot determine the action; free models are tried
#   first, Sol once on failure. No multi-model roundtable.
# - Hard blocks (budget, permissions, platform limits) are never
#   bypassed: they are recorded and deferred, not retried.
# - The running control program is never rewritten by the solver;
#   a suspected pipeline defect is classified as `system` and
#   deferred with evidence for human review.
# ---------------------------------------------------------------------------

def classify_blocked(task):
    """Classify a blocked task from its deterministic evidence.

    Returns (kind, detail). No model call is made here. Kinds:
    env (tool/disk/workdir), code_audit (L1 rejected), code_verify
    (verify failed), code_scope, planning, system (suspected
    pipeline defect), unknown.
    """
    err = (task.get("last_error") or "")
    if err.startswith("ENV_BLOCKED:"):
        return "env", err
    if err.startswith("L1 rejected:"):
        return "code_audit", err
    if err.startswith("TASK_ERROR: scope violation"):
        return "code_scope", err
    if err.startswith("TASK_ERROR: verify exit"):
        return "code_verify", err
    if err.startswith("environment failure"):
        return "env", err
    if "INVALID_SCHEMA" in err or "plan_schema_error" in err:
        return "planning", err
    # A failure that names the pipeline's own machinery (not the
    # product code) is a suspected system defect, not a product bug.
    lowered = err.lower()
    if any(token in lowered for token in
           ("preflight", "dispatch fuse", "output fuse", "runner.py",
            "plan_schema", "structured(", "clients.py")):
        return "system", err
    return "unknown", err


def consult_advisor(client, question):
    """Ask for technical help on one specific problem.

    Tries the free-model pool first (one call); if that returns
    nothing usable, escalates to Sol (Codex) once. Returns
    (answer_text, model_used) or (None, None). The answer is
    advisory only: the caller must validate it against evidence
    before acting on it.
    """
    for model in free_pool.audit_model_ids():
        try:
            answer = client.call(model, "advisor", question, go=True)
            if answer and str(answer).strip():
                return str(answer).strip(), model
        except Failure as exc:
            if str(exc) in FAILOVER_ELIGIBLE:
                continue
            raise
    try:
        answer = client.call(CFG["coder_default"], "advisor", question)
        if answer and str(answer).strip():
            return str(answer).strip(), CFG["coder_default"]
    except Failure:
        pass
    return None, None


_GENERIC_ERROR_TOKENS = frozenset({
    "the", "and", "only", "requires", "require", "least", "times", "time",
    "contains", "contain", "calls", "call", "occurrences", "occurrence",
    "verify", "cmd", "rejected", "reject", "diff", "does", "not", "while",
    "but", "with", "from", "that", "this", "have", "been", "were", "than",
    "then", "must", "should", "required", "count", "file", "task", "error",
    "failed", "failure", "check", "gate", "level", "satisfy", "supplied",
    "has", "had", "are", "was", "for", "its", "into", "after", "before",
    "when", "which", "there", "here", "more", "less", "each", "both",
})


def _error_tokens(err):
    """Specific identifier tokens in an error: filenames and CamelCase /
    snake_case identifiers, lowercased, generic words removed. Two
    failures that share such a token talk about the same code, which is
    the signal for a repeated root cause."""
    tokens = set()
    for m in re.finditer(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)?", (err or "").lower()):
        tok = m.group(0)
        if len(tok) < 4 or tok in _GENERIC_ERROR_TOKENS:
            continue
        tokens.add(tok)
    return tokens


def _lineage_ids(db, task_id):
    """This task plus every ancestor it replaced, oldest last.

    Walks task_replacements backwards (new -> old). A new task id does
    not reset the failure history: the lineage is what carries the
    evidence that a strategy has already been tried."""
    ids = [task_id]
    seen = {task_id}
    cur = task_id
    try:
        while True:
            row = db.execute(
                "SELECT old_task_id FROM task_replacements WHERE new_task_id=?",
                (cur,)).fetchone()
            if row is None:
                break
            old = row["old_task_id"]
            if old in seen:
                break
            seen.add(old)
            ids.append(old)
            cur = old
    except Exception:  # noqa: BLE001 - a missing table means no lineage
        pass
    return ids


def _strategy_failed(db, task, kind, last_error):
    """True when the deterministic strategy has already failed on this
    task's lineage.

    Returns (failed, prior_count, history) where history lists the prior
    problem_solve events in the lineage with the same kind as
    (task_id, recorded_error). 'Failed' means the same kind of failure
    already hit the lineage and the current error shares a specific
    identifier token with a prior one (same root cause), or the same
    kind has already recurred twice (the repetition itself is the
    signal). The first occurrence is not a strategy failure: it is
    handled cheaply by the kind branches.
    """
    lineage = _lineage_ids(db, task["id"])
    if len(lineage) < 2:
        return False, 0, []
    placeholders = ",".join("?" * len(lineage))
    rows = db.execute(
        f"SELECT task_id, summary FROM events WHERE task_id IN ({placeholders}) "
        "AND stage='problem_solve' ORDER BY id",
        tuple(lineage)).fetchall()
    priors = []
    for r in rows:
        summary = r["summary"] or ""
        if not summary.startswith(f"class={kind} "):
            continue
        err = ""
        if " error=" in summary:
            err = summary.split(" error=", 1)[1].split(" | ", 1)[0]
        priors.append((r["task_id"], err))
    if not priors:
        return False, 0, []
    cur_tokens = _error_tokens(last_error)
    overlap = any(cur_tokens & _error_tokens(err) for _, err in priors)
    failed = overlap or len(priors) >= 2
    return failed, len(priors), priors


def _env_recovered(task, project):
    """Re-check whether an env-class block is still in force.

    Returns (recovered, reason). Runs the task's preflight
    (declared tools + disk + workdir) and, when the error names a
    specific missing tool, also checks that tool exists now -- it
    may not be in env_requires, so the preflight alone would miss
    it. recovered is True only when both pass. reason names the
    first failing check (None when recovered).
    """
    try:
        requires = json.loads(task.get("env_requires_json") or "[]")
    except (ValueError, TypeError):
        requires = []
    try:
        err = preflight(requires, repo(project["cwd"]))
    except Exception as exc:  # noqa: BLE001 - a broken check is not a recovery
        return False, f"preflight check failed: {exc}"
    if err is not None:
        return False, err
    last_error = task.get("last_error") or ""
    m = re.search(r"tool missing:\s*([A-Za-z0-9_.-]+)", last_error)
    if m:
        tool = m.group(1)
        if shutil.which(tool) is None and _find_tool_in_standard_locations(tool) is None:
            return False, f"tool missing: {tool}"
    return True, None


def _problem_solve_guard(db, task, project):
    """True when the solver may act on this task now.

    Only when its current error differs from the error recorded by
    the most recent problem_solve event for it (or there is none).
    A repeated identical error means the previous action did not
    change anything, so acting again would just repeat it.

    Exception -- environment errors: the error text is stale by
    nature (a disk that was full may be free now, a tool may have
    been installed). When the recorded error is env-class and
    identical, re-run the task's preflight instead of trusting the
    text: allow re-examination only when the preflight actually
    passes now (the environment recovered); otherwise stay blocked.
    The preflight is deterministic and cheap, and the retry it
    unlocks is still gated by task()'s own preflight before any
    model call, so this cannot cause an unbounded retry loop.
    """
    task_id = task["id"]
    last_error = task.get("last_error") or ""
    row = db.execute(
        "SELECT summary FROM events WHERE task_id=? AND stage='problem_solve' "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if row is None:
        return True
    summary = row["summary"] or ""
    marker = " error="
    if marker not in summary:
        return True
    recorded = summary.split(marker, 1)[1].split(" | ", 1)[0]
    if recorded != last_error[:200]:
        return True
    # Same error as the last solve. For env-class errors, the text
    # may be stale: re-check the actual environment.
    kind, _ = classify_blocked(task)
    if kind != "env":
        return False
    recovered, reason = _env_recovered(task, project)
    if recovered:
        return True
    # Still broken: keep the blocking reason current (the fresh
    # preflight error) without spamming an event every cycle. The
    # next cycle re-arms only if the reason actually changes.
    if reason:
        fresh = f"ENV_BLOCKED: {reason}"
        if fresh != last_error:
            db.execute("UPDATE tasks SET last_error=? WHERE id=?", (fresh, task_id))
    return False


def _record_problem_solve(db, project_id, task_id, kind, action, last_error, reasoning):
    """Persist one problem-solve decision (the run record)."""
    summary = (f"class={kind} action={action} "
               f"error={(last_error or '')[:200]} | {reasoning[:600]}")
    db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
               (project_id, task_id, "problem_solve", summary))


def _reopen_blocked(db, project_id, task, action, guidance):
    """Apply a retry/replan decision to a blocked task (mirrors the
    resolve_blocked MCP operation, but invoked by the pipeline
    itself). retry reopens it pending with fresh attempt counters;
    replan keeps it blocked and flags it for a planner replacement.
    """
    if action == "retry":
        db.execute("""UPDATE tasks SET status='pending',last_error=?,
            codex_retries=0,audit_rejects=0,updated_at=CURRENT_TIMESTAMP
            WHERE id=?""", (guidance, task["id"]))
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                   (project_id, task["id"], "unblock",
                    f"retry via problem_solve: {guidance[:200]}"))
    elif action == "replan":
        db.execute("""UPDATE tasks SET last_error=?,replan_requested=1,
            updated_at=CURRENT_TIMESTAMP WHERE id=?""", (guidance, task["id"]))
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                   (project_id, task["id"], "replan",
                    f"replan requested via problem_solve: {guidance[:200]} "
                    "(task stays blocked until a plan persists its replacement)"))
    # A manual/autonomous resolution breaks the consecutive-blocked
    # streak, but never clears an output/cost fuse.
    db.execute("UPDATE projects SET consecutive_blocked=0 WHERE id=?", (project_id,))


def _find_tool_in_standard_locations(tool):
    """Return a directory holding `tool` in a standard user location,
    or None. Used to tell a PATH gap (fixable) from a truly missing
    tool (a hard environment block)."""
    if not tool or "/" in tool or tool in (".", ".."):
        return None
    home = Path.home()
    for candidate in (home / ".local" / "bin",
                      home / ".local" / "go" / "bin",
                      Path("/usr/local/bin")):
        exe = candidate / tool
        if exe.is_file() and os.access(exe, os.X_OK):
            return str(candidate)
    return None


def problem_solve(db, p):
    """One autonomous problem-solving step for a stuck project.

    Picks the oldest blocked task that is a prerequisite of a pending
    task (the deadlock), gathers its evidence, classifies it, and
    takes one bounded action. Returns True when an action was taken
    (retry or replan request -- the cycle counts it as work), False
    when there was nothing to solve or the block is hard/deferred.
    """
    # 2026-12-01 D5/T0 deadlock fix: try every qualifying blocked task
    # in age order, not just the oldest. A guard-blocked task (same
    # error as its last problem_solve) must not prevent solving the
    # next one -- previously LIMIT 1 + a guard hit on the oldest task
    # (01a-M2, stale env error) made problem_solve return False, the
    # planner produced nothing, diagnose_stall paused the project,
    # and four cycles ran with zero events.
    rows = db.execute(
        """SELECT t.* FROM tasks t WHERE t.project_id=? AND t.status='blocked'
           AND t.replan_requested=0
           AND EXISTS (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.task_id
                       WHERE d.depends_on_task_id=t.id AND dt.status='pending')
           ORDER BY t.updated_at, t.id""",
        (p["id"],)).fetchall()
    for row in rows:
        t = dict(row)
        last_error = t["last_error"] or ""
        if last_error.startswith("ACCEPTANCE_DISPUTE:"):
            # Awaiting arbitration; do not re-solve or replan it.
            continue
        if not _problem_solve_guard(db, t, p):
            continue
        if _problem_solve_one(db, p, t, last_error):
            return True
        return False
    return False


def _problem_solve_one(db, p, t, last_error):
    """Classify one guard-passing blocked task and take one bounded
    action. Returns True when an action was taken (retry or replan),
    False when the block is hard/deferred. Split out of problem_solve
    so the caller can iterate over candidates.
    """
    kind, _detail = classify_blocked(t)
    action = "defer"
    reasoning = ""
    guidance = ""
    # Strategy-failure check (cross-kind, 2026-12-01): when the same root
    # cause already recurred in this task's replacement lineage, the
    # deterministic strategy has been tried and did not work. Do not
    # replan the same way again; ask the advisor for a strategy change
    # (redefine, split, change approach) and let its diagnosis become
    # the replan guidance. The first occurrence is handled cheaply by
    # the kind branches below; a repeat goes here instead. If no advisor
    # answers, defer rather than repeating the failed replan.
    failed, prior_count, history = _strategy_failed(db, t, kind, last_error)
    if failed:
        hist_lines = " ".join(
            f"- attempt {tid[-6:]}: {err[:160]}" for tid, err in history)
        question = (
            "A task lineage has failed repeatedly with the same root cause; "
            "the deterministic strategy (replan with the rejection text) has "
            "not worked. "
            f"Task: {t.get('title', '')}. Prompt: {(t.get('prompt') or '')[:400]}. "
            f"Current error: {last_error[:300]}. Prior failures in this lineage "
            f"({prior_count}): {hist_lines} "
            "Diagnose: (1) why does the coder keep producing the same "
            "incomplete fix; (2) did it get the complete task context; "
            "(3) are all the required branches or locations clearly "
            "identified; (4) is the task too big for one construction -- "
            "should it be split into smaller independently verifiable "
            "tasks; (5) does the quantity check in the acceptance command "
            "truly match the real business call path, or is it a proxy "
            "that invites meaningless calls. Give the single most concrete "
            "strategy change and the exact next step. Answer in 4 short "
            "sentences or fewer. Do NOT propose adding meaningless calls "
            "just to satisfy a count, and do NOT lower the real business "
            "acceptance standard.")
        client = Clients(db, p, t["id"])
        answer, model = consult_advisor(client, question)
        if answer:
            if _maybe_open_dispute(db, p, t, kind, last_error, answer, model):
                return False
            action = "replan"
            reasoning = (f"strategy failure: same {kind} root cause recurred "
                         f"{prior_count + 1} times in this lineage; advisor "
                         f"({model}) diagnosed the cause, so the replacement "
                         "must follow its strategy change, not repeat the "
                         "failed approach")
            guidance = (f"problem_solve STRATEGY-FAILURE replan: advisor ({model}) "
                        f"diagnosis: {answer[:500]} "
                        "The replacement must follow this strategy change "
                        "(redefine, split, or change approach as diagnosed) and "
                        "re-verify the same acceptance command; do not repeat "
                        "the rejected approach.")
        else:
            reasoning = (f"strategy failure: same {kind} root cause recurred "
                         f"{prior_count + 1} times in this lineage and no "
                         "advisor (free or Sol) returned a usable diagnosis; "
                         "deferring rather than repeating the failed replan")
        _record_problem_solve(db, p["id"], t["id"], kind, action, last_error, reasoning)
        if action in ("retry", "replan"):
            _reopen_blocked(db, p["id"], t, action, guidance)
            return True
        return False
    if kind == "env":
        # The environment may have recovered since the block (disk
        # freed, tool installed, PATH fixed). Re-check it before
        # deciding: retry only when it actually passes now,
        # otherwise defer with the fresh, specific reason. This also
        # fixes the old branch, which reported every non-tool env
        # error (e.g. disk low) as "tool not installed".
        # First, try the PATH fix for a missing tool.
        m = re.search(r"tool missing:\s*([A-Za-z0-9_.-]+)", last_error)
        tool = m.group(1) if m else ""
        where = _find_tool_in_standard_locations(tool) if tool else None
        if where and where not in os.environ.get("PATH", "").split(os.pathsep):
            os.environ["PATH"] = where + os.pathsep + os.environ.get("PATH", "")
        recovered, err = _env_recovered(t, p)
        if recovered:
            action = "retry"
            reasoning = ("env: preflight now passes; the environment recovered "
                         "since the block, retry once")
            guidance = ("problem_solve env fix: preflight passes now; "
                        "retry after environment recovery")
        else:
            reasoning = (f"env: preflight still fails ({err}); "
                         "not retrying a still-broken environment")
    elif kind == "code_audit":
        # L1 rejected the fix twice. The rejection text already states
        # the defect precisely; turn it into concrete replan guidance
        # (what the replacement must do differently) instead of
        # re-dispatching the same prompt. No model call is needed:
        # the evidence is sufficient.
        issues = last_error[len("L1 rejected:"):].strip()
        action = "replan"
        reasoning = ("code_audit: L1 rejected the fix twice; the rejection states the "
                     "defect, so a replacement task with explicit guidance is the "
                     "recovery, not another identical attempt")
        guidance = ("problem_solve replan: the previous fix was L1-rejected. "
                    f"Rejection: {issues[:400]} "
                    "The replacement must address exactly that rejection (add the "
                    "missing check/narrowing it names) and re-verify the same "
                    "acceptance command; do not repeat the rejected approach.")
    elif kind == "code_verify":
        # The verify failed 3 times. First use the deterministic
        # evidence: if it shows a concrete missing piece that the task
        # prompt already names (e.g. a dependency to install), the
        # failure is that the coder did not execute the specified
        # step -- ask the advisor why, then replan with its concrete
        # next step. If the evidence already yields a concrete fix,
        # replan directly without a model call.
        evidence = {}
        try:
            evidence = json.loads(t.get("last_evidence") or "{}")
        except (ValueError, TypeError):
            evidence = {}
        cmd = evidence.get("command", "") or t.get("verify_cmd", "")
        detail = (evidence.get("stdout_tail") or []) + (evidence.get("stderr_tail") or [])
        question = ("A deterministic task failed verification 3 times. Task: "
                    f"{t.get('title', '')}. Prompt: {(t.get('prompt') or '')[:500]}. "
                    f"Verify command: {cmd[:400]}. Last error: {last_error[:300]}. "
                    f"Evidence tail: {' | '.join(str(x) for x in detail[:6])[:400]}. "
                    "The working tree was rolled back after each failure, so the "
                    "evidence above is what the coder left. What is the most likely "
                    "root cause, and what is the single most concrete next step "
                    "(exact command or exact file change) that a replacement task "
                    "should carry out? Answer in 3 short sentences or fewer.")
        client = Clients(db, p, t["id"])
        answer, model = consult_advisor(client, question)
        if answer:
            if _maybe_open_dispute(db, p, t, kind, last_error, answer, model):
                return False
            action = "replan"
            reasoning = (f"code_verify: verify failed 3 times; advisor ({model}) diagnosed "
                         "the cause, so a replacement task carrying its concrete next "
                         "step is the recovery")
            guidance = ("problem_solve replan: verify failed 3 times. Advisor diagnosis "
                        f"({model}): {answer[:500]} "
                        "The replacement must carry out exactly that next step and "
                        "re-verify the same acceptance command.")
        else:
            reasoning = ("code_verify: verify failed 3 times and no advisor (free or Sol) "
                         "returned a usable diagnosis; deferring rather than repeating "
                         "the same failed attempts")
    elif kind in ("planning", "system"):
        # A planning failure (empty/invalid planner output) is
        # recovered by the next cycle's retry plus the output fuse;
        # a suspected pipeline defect must not be papered over by
        # re-dispatching product coders. Record and defer both.
        reasoning = (f"{kind}: {'planner returned unusable output; the next cycle retries '
                     'and the output fuse bounds repeats' if kind == 'planning' else
                     'evidence points at the pipeline itself, not the product code; '
                     'deferring for human review instead of re-dispatching coders'}")
    else:
        reasoning = ("unknown: the block does not match a known class and the "
                     "deterministic evidence does not yield a concrete action; "
                     "deferring rather than guessing")
    _record_problem_solve(db, p["id"], t["id"], kind, action, last_error, reasoning)
    if action in ("retry", "replan"):
        _reopen_blocked(db, p["id"], t, action, guidance)
        return True
    return False


def dispatch_project(db, p):
    """One iteration of work for a single active project (P0-02 R1.2).

    Returns True if any work was done. Construction always outranks
    planning: a pending task is executed first, and planning only runs when
    the queue is empty. A pending task that cannot be dispatched (dirty
    repo, budget, lock, ...) is reported with its real cause as a
    task_blocked event and never papered over by an architecture refresh;
    after three consecutive dispatch failures the project is paused.

    Prerequisite gate (P0-03 03A): a pending task is claimable only when
    every task it depends on (task_deps) is done. An unclaimable task is
    skipped over, never force-claimed; the dependency itself (not the
    scheduler) is what unblocks it. Dependencies are explicit rows, never
    inferred from creation order.
    """
    # P0-04 §9 (single-task trial): when a trial_task_id is set, only
    # that task may be claimed. No other task is dispatched and no
    # planning runs, so the trial is exactly one task. The trial task
    # itself must be pending and claimable; otherwise nothing happens.
    trial = db.execute("SELECT trial_task_id FROM projects WHERE id=?",
                       (p["id"],)).fetchone()
    trial_id = trial["trial_task_id"] if trial else None
    if trial_id:
        t = db.execute("""SELECT * FROM tasks t WHERE t.project_id=? AND t.id=? AND t.status='pending'
          AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.depends_on_task_id
                          WHERE d.task_id=t.id AND dt.status<>'done')""",
                       (p["id"], trial_id)).fetchone()
    else:
        t = db.execute("""SELECT * FROM tasks t WHERE t.project_id=? AND t.status='pending'
          AND NOT EXISTS (SELECT 1 FROM task_deps d JOIN tasks dt ON dt.id=d.depends_on_task_id
                          WHERE d.task_id=t.id AND dt.status<>'done')
          ORDER BY t.created_at,t.batch_id,t.seq LIMIT 1""", (p["id"],)).fetchone()
    running = db.execute("SELECT count(*) FROM tasks WHERE project_id=? AND status='running'",(p["id"],)).fetchone()[0]
    waiting = db.execute("SELECT count(*) FROM tasks WHERE project_id=? AND status='waiting_ci'",(p["id"],)).fetchone()[0]
    if waiting:
        # AUTONOMOUS-V1 §7: a task is waiting on remote acceptance --
        # do not start new construction on top of an unaccepted commit.
        # The next wake polls the CI run first (run_once), then
        # construction resumes.
        return False
    fuse = db.execute("SELECT fuse_pending FROM projects WHERE id=?", (p["id"],)).fetchone()
    if fuse and fuse["fuse_pending"]:
        # P0-04 §3: a pending fuse never licenses a new task or plan.
        # With no task running, the fuse evaluation pauses the project.
        check_progress_fuse(db, p["id"])
        return False
    if p["autonomous_mode"] and str(CFG.get("ci_provider", "mock")) == "mock" \
            and not CFG.get("allow_mock_ci"):
        # AUTONOMOUS-V1.1 §6: real production must never accept through
        # mock CI. Refuse dispatch outright (throttled alarm, at most
        # one event per hour) until ci_provider is github.
        recent = db.execute("""SELECT 1 FROM events WHERE project_id=? AND stage='mock_ci_blocked'
          AND ts > datetime('now','-1 hour') LIMIT 1""", (p["id"],)).fetchone()
        if not recent:
            db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                       (p["id"], "mock_ci_blocked",
                        "autonomous dispatch refused: ci_provider is mock (test-only); "
                        "set ci_provider to github before autonomous dispatch"))
        return False
    if p["autonomous_mode"] and str(CFG.get("ci_provider", "mock")) == "ssk" \
            and (not CFG.get("ssk_provider_enabled") or not str(CFG.get("ssk_machine_id") or "")):
        # Trial wiring: ssk is selected but the production gate is off
        # (no explicit enable, or no machine id). Refuse dispatch
        # outright (throttled alarm) until the gate is set, so no
        # construction starts on top of a commit that cannot be accepted.
        recent = db.execute("""SELECT 1 FROM events WHERE project_id=? AND stage='ssk_not_enabled'
          AND ts > datetime('now','-1 hour') LIMIT 1""", (p["id"],)).fetchone()
        if not recent:
            db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                       (p["id"], "ssk_not_enabled",
                        "autonomous dispatch refused: ci_provider is ssk but the production gate "
                        "is off; set ssk_provider_enabled=true and ssk_machine_id in config"))
        return False
    try:
        if t:
            if _disputed_contract_task(db, p["id"], t):
                # Same acceptance contract as an open dispute: refuse
                # dispatch and flag this task disputed too. The dispute
                # is about the contract, not the task id, so a fresh
                # task emitted by a planner already in flight must not
                # restart the stopped retries. Flagging it counts as
                # work done, so no planning runs in this cycle either.
                _open_acceptance_dispute(
                    db, p["id"], dict(t),
                    "same acceptance contract as an open dispute; "
                    "dispatch refused until arbitration resolves it")
                db.commit()
                return True
            task(db,p,t)
            return True
        if running:
            # Work in flight for this project: do not plan around it.
            return False
        if trial_id:
            # Single-task trial: no planning, ever. If the trial task is
            # not claimable, the project simply waits.
            return False
        if p["exploration_mode"] and p["delivered_version"]:
            # AUTONOMOUS-V1.1 §3: after the original delivery standard
            # is met, the project explores instead of planning the same
            # goal again. While the cooldown runs, the project waits
            # with zero model calls; re-planning the original goal
            # would only manufacture progress.
            if (p["explore_not_before"] or 0) > time.time():
                # V1.2 §3: new commits are explicit evidence -- a survey
                # may run before the cooldown ends when the repo moved
                # since the last survey (or since the delivered version,
                # if no survey has run yet). With no baseline at all,
                # the milestone cooldown stands.
                try:
                    head = git(repo(p["cwd"]), "rev-parse", "HEAD").decode().strip()
                except Exception:
                    head = ""
                baseline = p["explore_head"] or p["delivered_version"] or ""
                if not head or not baseline or head == baseline:
                    return False
            return explore(db, p)
        # Problem Solver mode: when no task is claimable and the project
        # is stuck on a blocked prerequisite, attempt one autonomous
        # recovery before spending a planning round (which cannot
        # replace a blocked task without a replan request). If it acts
        # (retry or replan request), that is the unit of work; the next
        # cycle plans/dispatches on the back of it.
        if problem_solve(db, p):
            return True
        if plan(db,p):
            return True
        # No claimable task, no running task, and planning produced
        # nothing. If the stall is diagnosable (a blocked prerequisite,
        # a permanently unclaimable task, or exhausted planning), pause
        # with the reason instead of polling silently forever (P0-04 §4/§5).
        kind, detail = diagnose_stall(db, p["id"])
        if kind:
            reason = f"stall ({kind}): {detail}"
            db.execute("UPDATE projects SET status='paused',status_reason=?,fuse_reason=? WHERE id=?",
                       (reason, reason, p["id"]))
            db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                       (p["id"], "stall", reason))
        return False
    except Exception as exc:
        # AUTONOMOUS-V1.1 §6: the cycle ran out of time mid-unit. The
        # task is already back to pending (task() rolls back and
        # re-raises); this is not a dispatch failure and must not count
        # toward the dispatch fuse.
        if str(exc) == "CYCLE_DEADLINE":
            print("project", p["id"], "cycle deadline reached; unit aborted", flush=True)
            return False
        # A pause/block refusal is not a dispatch failure: the project was
        # stopped deliberately, so it must not count toward the dispatch
        # fuse and must not record a task_blocked event.
        if str(exc) in ("PROJECT_PAUSED", "PROJECT_BLOCKED", "FUSE_PENDING"):
            print("project",p["id"],error_summary(exc),flush=True)
            return False
        if t is not None:
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                       (p["id"], t["id"], "task_blocked", error_summary(exc)))
            n = db.execute("""UPDATE tasks SET dispatch_failures=dispatch_failures+1
              WHERE id=? RETURNING dispatch_failures""", (t["id"],)).fetchone()[0]
            if n >= int(CFG.get("max_task_dispatch_failures", 3)):
                reason = (f"task dispatch fuse: task {t['id']} failed to dispatch "
                          f"{n} consecutive times: {error_summary(exc)}")
                db.execute("UPDATE projects SET status='paused',status_reason=?,fuse_reason=? WHERE id=?",
                           (reason, reason, p["id"]))
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                           (p["id"], t["id"], "dispatch_fuse", reason))
        print("project",p["id"],error_summary(exc),flush=True)
        return False


def main():
    ensure_user_bin_on_path()
    db = connect()
    lock = (STATE/"runner.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    reap_group()
    reconcile_after_restart(db)
    last_progress_check = 0.0
    while True:
        now = time.monotonic()
        if now - last_progress_check >= float(CFG.get("progress_check_interval_sec", 60)):
            progress_check(db)
            last_progress_check = time.monotonic()
        # AUTONOMOUS-V1 §7: resolve waiting CI runs in the old loop too,
        # so a waiting_ci task can never stall forever under either entry.
        poll_acceptance(db)
        progress = False
        for p in db.execute("SELECT * FROM projects WHERE status='active' ORDER BY id").fetchall():
            if dispatch_project(db, p):
                progress = True
        if not progress:
            time.sleep(min(max(codex_cooldown_remaining(db), 30), 3600))


if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "--once":
        max_seconds = None
        if "--max-seconds" in args:
            max_seconds = float(args[args.index("--max-seconds") + 1])
        run_once(max_seconds=max_seconds)
    else:
        main()
