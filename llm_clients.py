import hashlib
import importlib.util
import json
import os
import re
import signal
import socket
import threading
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import CFG, STATE
import free_pool

BASE = "https://opencode.ai/inference/go/openai/v1"
CONNECTOR = Path.home() / "workspace/custom-connectors/custom.opencode-go/bin/client.py"
SYSTEM = "Follow the task contract. Return only the requested result."
BACKOFF = (300, 900, 1800, 3600)


def effective_caps(db):
    """Budget basis (UTC day). Three figures must not be confused:

    - Settled spend = SUM(list_cost): what the provider reported as the
      list_cost of completed calls. This is the number the dashboard
      shows. It is the API's accounting value, not a claim about the
      user's actual cash outlay.
    - Budget spend = the canonical committed-cost expression below:
      settled spend, or the reserved upper bound when a call has no
      settled cost yet (in-flight, or failed without usage). This is the
      number the soft/hard caps are enforced against.
    - SUM(reserved_cost) alone is NOT a spend figure: before P0-02 the bound
      was kept even after a call settled, so it double-counts every
      successful call. Since P0-02 a reservation is released (NULL) once the
      call settles, so SUM(reserved_cost) now means "unsettled exposure"
      only. A call that fails with 400/401/403/429 or NEED_SECRETS_ENV is
      released (0); any other failure keeps its bound as a conservative
      placeholder because the call may have executed server-side.

    The hard cap ($6.50) is enforced against the *estimated* bound, not
    against a provider-guaranteed ceiling: input bytes + capped output
    tokens at the configured rates (or the $10/M ceiling for unknown
    models). If the provider's real rates exceed the configured rates, or
    usage reporting lags, actual billing can exceed the cap by the
    per-call (actual - bound) difference. Codex-path calls (go=False)
    bypass this budget entirely and are bounded only by Codex quota.
    """
    soft_base = float(CFG.get("max_opencode_list_cost_per_day", 5.0))
    hard_base = float(CFG.get("max_opencode_list_cost_per_day_hard", soft_base + 1.5))
    buffer = hard_base - soft_base
    rows = db.execute(f"""SELECT date(ts) AS d,
      {COMMITTED_COST_SQL} AS s
      FROM events GROUP BY date(ts) ORDER BY d""").fetchall()
    spends = {r[0]: float(r[1] or 0) for r in rows}
    today = datetime.now(timezone.utc).date()
    cap = soft_base
    day = min((datetime.strptime(d, "%Y-%m-%d").date() for d in spends), default=today)
    while day < today:
        cap = soft_base - max(0.0, spends.get(day.isoformat(), 0.0) - cap)
        day += timedelta(days=1)
    return cap, cap + buffer


# Canonical committed-cost expression (P0-04 §3). Settled list_cost, or
# the reserved upper bound while a call has no settled cost yet. The
# 'reserve:%' legacy parsing covers pre-P0-02 rows whose bound lives only
# in the summary text. Every committed-cost figure in the codebase
# (project_day_cost, project_total_cost, effective_caps, dashboard) uses
# this one expression and differs only in its WHERE clause. It is the
# single source of truth: UTC 2026-11-29 committed is $3.25138. The
# $3.21005 figure quoted in P0-03 was the same sum without the legacy
# parsing -- an undercount of $0.04133 from two pre-P0-02 'reserve:%' rows.
COMMITTED_COST_SQL = ("coalesce(sum(coalesce(list_cost,reserved_cost,"
  "CASE WHEN summary LIKE 'reserve:%' THEN cast(substr(summary,9) AS REAL) ELSE 0 END)),0)")


def project_day_cost(db, project_id, stage=None):
    """(committed, settled) OpenCode spend for one project, UTC today.

    committed = the canonical committed-cost expression -- settled cost,
    or the reserved upper bound while a call has no settled cost yet.
    settled   = SUM(list_cost) -- what the provider reported as the
    list_cost of completed calls (API accounting, not a cash claim).
    """
    q = f"""SELECT {COMMITTED_COST_SQL},
      coalesce(sum(list_cost),0)
      FROM events WHERE project_id=? AND date(ts)=date('now')"""
    args = [project_id]
    if stage:
        q += " AND stage=?"
        args.append(stage)
    committed, settled = db.execute(q, args).fetchone()
    return float(committed or 0), float(settled or 0)


def project_total_cost(db, project_id, stage=None):
    """(committed, settled) OpenCode spend for one project, all time
    (no UTC-day filter). This is the figure the progress-fuse window
    measures: spend since the last progress, regardless of the UTC day.
    The daily budget (project_day_cost) is a separate concept (P0-04 §3).
    """
    q = f"""SELECT {COMMITTED_COST_SQL},
      coalesce(sum(list_cost),0)
      FROM events WHERE project_id=?"""
    args = [project_id]
    if stage:
        q += " AND stage=?"
        args.append(stage)
    committed, settled = db.execute(q, args).fetchone()
    return float(committed or 0), float(settled or 0)


def check_progress_fuse(db, project_id):
    """Evaluate the cost/progress fuse for one project (P0-02 R8, P0-03 03D,
    P0-04 §3).

    The window opens at the last recorded progress and measures the
    cumulative OpenCode spend accumulated since then (project_total_cost,
    all time -- NOT the UTC-day figure). Progress is either a newly
    completed task (done growth) or a productive plan (new valid tasks
    persisted) -- both re-baseline the window. Architecture refreshes,
    log growth, model-call success, or self-reported progress do not count.

    The daily budget (project_day_cost, UTC day) and the progress-fuse
    window are two independent concepts: the window persists across UTC
    days and across restarts, and is only re-baselined by progress or by
    an explicit manual resume (activate_project). A UTC-day rollover
    never resets it (P0-04 §3A/§3B).

    Returns 'fused' (project paused), 'pending' (condition met but a task
    is still running, so the pause is deferred to the attempt boundary),
    or 'ok'. Runs its own transaction; never raises to the caller (a fuse
    evaluation failure must not break the model call it follows).
    """
    try:
        threshold = float(CFG.get("progress_fuse_cost_threshold", 0.5))
        today = datetime.now(timezone.utc).date().isoformat()
        db.execute("BEGIN IMMEDIATE")
        try:
            proj = db.execute("SELECT status,plan_productive_today,fuse_pending FROM projects WHERE id=?",
                              (project_id,)).fetchone()
            if proj is None or proj["status"] != "active":
                db.rollback()
                return "ok"
            committed, settled = project_total_cost(db, project_id)
            done = db.execute("SELECT count(*) FROM tasks WHERE project_id=? AND status='done'",
                              (project_id,)).fetchone()[0]
            productive = proj["plan_productive_today"] or 0
            row = db.execute("SELECT * FROM progress_watch WHERE project_id=?", (project_id,)).fetchone()
            if row is None:
                # First window for a project that has never had one: the
                # baseline is 0, so every dollar spent since the project
                # started counts toward the no-progress threshold. (The
                # P0-04 §3B re-counting problem is the RESUME path, not
                # this one: activate_project now re-baselines the window
                # to the current cumulative instead of deleting it, so a
                # resumed project never re-counts its history here.)
                db.execute("""INSERT INTO progress_watch(project_id,cost_baseline,settled_baseline,
                  done_baseline,productive_baseline,day) VALUES(?,?,?, ?,?,?)""",
                           (project_id, 0, 0, done, productive, today))
                db.commit()
                return "ok"
            if row["day"] != today:
                # UTC-day rollover: record the new day, keep the window
                # (P0-04 §3A). The baselines do not move.
                db.execute("UPDATE progress_watch SET day=?,updated_at=CURRENT_TIMESTAMP WHERE project_id=?",
                           (today, project_id))
            if done > row["done_baseline"] or productive > (row["productive_baseline"] or 0):
                db.execute("""UPDATE progress_watch SET cost_baseline=?,settled_baseline=?,
                  done_baseline=?,productive_baseline=?,updated_at=CURRENT_TIMESTAMP
                  WHERE project_id=?""",
                           (committed, settled, done, productive, project_id))
                if proj["fuse_pending"]:
                    db.execute("UPDATE projects SET fuse_pending=0 WHERE id=?", (project_id,))
                db.commit()
                return "ok"
            if committed - row["cost_baseline"] > threshold:
                running = db.execute("SELECT 1 FROM tasks WHERE project_id=? AND status='running' LIMIT 1",
                                     (project_id,)).fetchone()
                reason = (f"cost-progress fuse: committed spend rose ${committed - row['cost_baseline']:.2f} "
                          f"(settled ${settled - row['settled_baseline']:.2f}) since the last done task or "
                          f"productive plan, above the ${threshold:.2f} threshold, with no new progress")
                if running:
                    # A task is mid-attempt: do not interrupt it (03D 5.2).
                    # Record the pending fuse; the main loop pauses the
                    # project as soon as the attempt ends (no running task).
                    if not proj["fuse_pending"]:
                        db.execute("UPDATE projects SET fuse_pending=1 WHERE id=?", (project_id,))
                        db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                                   (project_id, "cost_fuse_pending", reason + " (pause deferred: task running)"))
                    db.commit()
                    return "pending"
                db.execute("UPDATE projects SET status='paused',status_reason=?,fuse_reason=?,fuse_pending=0 WHERE id=?",
                           (reason, reason, project_id))
                db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                           (project_id, "cost_fuse", reason))
                db.commit()
                return "fused"
            db.commit()
            return "ok"
        except Exception:
            db.rollback()
            raise
    except Exception as exc:
        print("progress fuse check skipped:", error_summary(exc), flush=True)
        return "ok"


def live_ops(db):
    """Return [(project_id, op_kind, pid)] for in-flight model operations
    whose process is still alive (P0-04 §2). Stale markers are cleared
    first: a pid that no longer exists, or a marker older than one hour
    (no legitimate model call lasts that long -- the Go timeout is 300s
    and the Codex timeout 600s), can never be a live operation. Used by
    activate_project to refuse a cross-project activation while any call
    is in flight, including L2/architecture calls that have no running
    task row.
    """
    rows = db.execute("SELECT project_id,op_kind,pid,started_at FROM project_ops").fetchall()
    live = []
    now = datetime.now(timezone.utc)
    for r in rows:
        stale = False
        try:
            started = datetime.strptime(r["started_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            if (now - started).total_seconds() > 3600:
                stale = True
        except (TypeError, ValueError):
            stale = True
        if not stale:
            try:
                os.kill(r["pid"], 0)
            except ProcessLookupError:
                stale = True
            except PermissionError:
                pass
            except OSError:
                stale = True
        if stale:
            db.execute("DELETE FROM project_ops WHERE project_id=?", (r["project_id"],))
        else:
            live.append((r["project_id"], r["op_kind"], r["pid"]))
    return live


class Failure(Exception):
    pass


# Cycle deadline (AUTONOMOUS-V1.1 §6): run_once sets this to a monotonic
# timestamp; Clients.call refuses to start a new model request past it,
# so once_cycle_max_seconds bounds the cycle itself, not just the choice
# to start a new unit. The daemon never sets it (None = no deadline).
CYCLE_DEADLINE = None


def cycle_timeout(default):
    """Real timeout for a subprocess inside a bounded cycle (V1.2 §5).

    With a cycle deadline set, no subprocess may run far past it: the
    timeout is the remaining cycle time, floored at 5s so a nearly-done
    cycle can still exit cleanly. Without a deadline (old daemon), the
    fixed default applies so no subprocess can hang forever.
    """
    if CYCLE_DEADLINE is None:
        return default
    return max(5, CYCLE_DEADLINE - time.monotonic())


# Errors that may trigger a model failover (P0-04 §1): 429 rate limits and
# explicitly recoverable transport failures only. Everything else -- budget
# refusal, auth/permission errors, region gate, missing secrets, model
# denial, project pause/block, unknown project status, and schema errors --
# must never be treated as an ordinary transport failure and must never
# trigger a switch to another model. PROXY_AUTH_ERROR (P1-01A §3) is
# deliberately NOT in this set: a dead egress proxy is an environment
# fault, and failing over to another model would only hit the same dead
# proxy again.
FAILOVER_ELIGIBLE = frozenset({"CODE_RATE_LIMITED", "RATE_LIMITED", "PLATFORM_ERROR"})


# P1-01A §3: the egress proxy's 407 has two presentations in urllib.
# A plain-HTTP response arrives as HTTPError(code 407); an HTTPS CONNECT
# refusal arrives as URLError wrapping OSError("Tunnel connection
# failed: 407 ...") -- do_open re-raises the tunnel OSError as URLError.
# Only these two narrow signatures count as proxy authentication failure.
# Any other TLS/connection error stays PLATFORM_ERROR: a TLS failure is
# not, by itself, evidence that the proxy token expired.
_PROXY_TUNNEL_407 = re.compile(r"Tunnel connection failed:\s*407\b")


def _is_proxy_auth_failure(exc):
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 407
    return bool(_PROXY_TUNNEL_407.search(str(exc)))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise Failure("redirect refused")


def request(endpoint, session, payload=None, direct=False, timeout=None):
    req = urllib.request.Request(BASE + endpoint, headers={
        "User-Agent": "opencode/1.2.0", "x-opencode-session": session,
        "Content-Type": "application/json"})
    try:
        spec = importlib.util.spec_from_file_location("go_connector", CONNECTOR)
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        client.add_surrogate_to_request(req, client.CREDENTIAL, allowed_hosts=client.ALLOWED_HOSTS)
    except Exception:
        if direct:
            raise Failure("NEED_SECRETS_ENV") from None
        path = Path.home() / ".config/local_runner/secrets.env"
        values = {}
        if path.is_file():
            for line in path.read_text().splitlines():
                name, sep, value = line.strip().partition("=")
                if sep and not name.startswith("#"):
                    value = value.strip()
                    if value[:1] in ('"', "'") and value.endswith(value[:1]):
                        value = value[1:-1]
                    values[name.removeprefix("export ").strip()] = value
        key = values.get("OPENCODE_API_KEY", "")
        if not key:
            raise Failure("NEED_SECRETS_ENV")
        req.add_header("Authorization", "Bearer " + key)
    data = json.dumps(payload).encode() if payload is not None else None
    with urllib.request.build_opener(NoRedirect()).open(
            req, data=data, timeout=timeout or CFG.get("go_request_timeout_sec", 300)) as response:
        result = json.load(response)
        result["_http_status"] = response.status
        return result


def run_process(argv, cwd, timeout, stage, run_as=None):
    logs = STATE / "logs"
    logs.mkdir(exist_ok=True)
    path = logs / (stage + ".log")
    errpath = logs / (stage + ".err.log")
    if path.exists() and path.stat().st_size > 2_000_000:
        path.replace(path.with_suffix(".log.1"))
    if errpath.exists() and errpath.stat().st_size > 2_000_000:
        errpath.replace(errpath.with_suffix(".err.log.1"))
    # P0-04 §6: drop privileges for untrusted subprocesses. When run_as
    # names a user, the child runs as that user via runuser; the parent
    # (supervisor) stays root because the btrfs home cannot be chowned
    # (chown/chgrp fail EPERM there -- the filesystem's superblock is
    # owned by the host user namespace). The de-privileged child inherits
    # no credentials: hatch cannot read ~/.codex/auth.json or
    # ~/.config/local_runner/secrets.env (both 600, root-only), and it
    # cannot write to the root-owned repositories -- a verify that needs
    # repo write access fails closed (blocked) instead of silently
    # running as root. Verifies are written to use /tmp for scratch.
    if run_as:
        argv = ["runuser", "-u", run_as, "--", *argv]
    # Drain continuously; the child can never block behind an unread PIPE.
    # stdout and stderr are drained through separate socketpairs so a later
    # failure report can show the two streams independently (P0-02 R9).
    # Previously both streams were merged into one file and the distinction
    # was unrecoverable after the fact.
    out_reader, out_writer = socket.socketpair()
    err_reader, err_writer = socket.socketpair()
    def drain(reader, target):
        with reader, reader.makefile("rb") as source, target.open("a") as log:
            for chunk in iter(lambda: source.readline(8192), b""):
                if stage == "verify":
                    print(redact(chunk.decode(errors="replace").rstrip()),file=log,flush=True)
                    if log.tell() > 2_000_000:
                        target.with_suffix(target.suffix + ".1").write_bytes(target.read_bytes())
                        log.seek(0)
                        log.truncate()
    out_thread = threading.Thread(target=drain,args=(out_reader,path),daemon=True)
    err_thread = threading.Thread(target=drain,args=(err_reader,errpath),daemon=True)
    out_thread.start()
    err_thread.start()
    try:
        with out_writer, err_writer:
            proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out_writer,
                                    stderr=err_writer, start_new_session=True)
        marker = STATE / "child-group"
        marker.write_text(str(proc.pid))
        try:
            return proc.wait(timeout=timeout)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            marker.unlink(missing_ok=True)
    finally:
        out_thread.join(timeout=2)
        err_thread.join(timeout=2)
        with path.open("a") as log:
            print(f"{stage} exit={proc.returncode if 'proc' in locals() else 'unavailable'}",file=log)


def redact(line):
    if re.search(r"(?i)authorization|password|secret|api.?key|bearer|token|private.key|hsurr:",line):
        return "[redacted]"
    line = re.sub(r"(://)[^/\s@]+@", r"\1[redacted]@", line)
    return re.sub(r"[A-Za-z0-9_+/=-]{24,}", "[redacted]", line)


def error_summary(exc):
    return f"{type(exc).__name__}: {redact(str(exc))}"


def reap_group():
    marker = STATE / "child-group"
    if marker.exists():
        pid = int(marker.read_text())
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        marker.unlink(missing_ok=True)


def contract(item):
    keys = {"title", "tier", "prompt", "allowed_files", "verify_cmd"}
    if not isinstance(item, dict) or not keys <= set(item) <= keys | {"replaces", "env_requires"}:
        raise ValueError("invalid task keys")
    # P0-05 §3: a task may declare the tools its environment must
    # provide before any model call. Each entry names a bare tool and
    # optionally the exact version substring its own version output
    # must contain. Nothing else is accepted here; envcheck.py enforces
    # the declaration at dispatch time.
    if "env_requires" in item:
        reqs = item["env_requires"]
        if not isinstance(reqs, list):
            raise ValueError("invalid env_requires")
        for req in reqs:
            if not isinstance(req, dict) or not isinstance(req.get("tool"), str) \
                    or not req["tool"] or "/" in req["tool"]:
                raise ValueError("invalid env_requires entry")
            for k in ("version", "version_arg"):
                if k in req and not isinstance(req[k], str):
                    raise ValueError("invalid env_requires entry")
            if set(req) - {"tool", "version", "version_arg"}:
                raise ValueError("invalid env_requires entry")
    if item["tier"] not in ("normal", "low", "medium", "high"):
        raise ValueError("invalid tier")
    for key in ("title", "prompt", "verify_cmd"):
        if not isinstance(item[key], str) or not item[key].strip():
            raise ValueError("missing " + key)
    # P0-04 §6: a `find ... -delete` in verify_cmd must be confined to a
    # temporary directory created by `mktemp -d` in the SAME command, must
    # carry -mindepth 1, and must be guarded by an ownership check
    # ([ -O "$var" ]). The safety contract judges the operation's actual
    # boundary -- the target, the depth floor and the ownership test --
    # not a keyword bypass.
    import re as _re
    vc = item["verify_cmd"]
    for m in _re.finditer(r'find\s+"?\$(\w+)"?\s+([^;&|\n]*?)-delete\b', vc):
        var, args = m.group(1), m.group(2)
        if "-mindepth 1" not in args:
            raise ValueError("find -delete without -mindepth 1")
        if not _re.search(rf'{var}=\$\(mktemp -d\b', vc):
            raise ValueError("find -delete target is not a mktemp -d directory")
        if not _re.search(rf'\[\s*-O\s+"?\${var}"?\s*\]', vc):
            raise ValueError("find -delete without ownership check [ -O ... ]")
    paths = item["allowed_files"]
    if not isinstance(paths, list):
        raise ValueError("invalid allowed_files")
    for p in paths:
        if not isinstance(p, str) or not p or "\x00" in p or "\\" in p:
            raise ValueError("unsafe path")
        parts = p[:-3].split("/") if p.endswith("/**") else p.split("/")
        if Path(p).is_absolute() or any(
            s in ("", ".", "..", ".git") for s in parts
        ):
            raise ValueError("unsafe path")
    if re.search(r"\brm\s+-\S*[rf]|\b(serve|server|runserver|start|dev|watch|http\.server|uvicorn|gunicorn)\b|while\s+true|sleep\s+infinity|(?<!&)&(?!&)", item["verify_cmd"], re.I):
        raise ValueError("unsafe verify_cmd")
    return item


def structured(call, prompt, validate):
    last_raw, last_err = "", None
    for attempt in range(2):
        # A model may return None (empty response). Coerce to "" so the
        # empty output goes through the INVALID_SCHEMA path (retry once,
        # then a diagnosable Failure) instead of crashing on .strip().
        raw = (call(prompt) or "").strip()
        raw = re.sub(r"^\x60\x60\x60(?:json)?\s*|\s*\x60\x60\x60$", "", raw)
        try:
            return validate(json.loads(raw))
        except (KeyError, ValueError, TypeError) as exc:
            last_raw, last_err = raw, exc
            prompt += "\nInvalid output. Correct the JSON schema: " + type(exc).__name__ + " " + str(exc)[:120]
    # Attach the evidence to the exception so the caller can persist it
    # (P0-02 R9): the last raw model output and the exact validation error.
    # Without this, INVALID_SCHEMA is un-diagnosable after the fact.
    err = Failure("INVALID_SCHEMA")
    err.raw = last_raw
    err.validation_error = (f"{type(last_err).__name__}: {last_err}"
                            if last_err is not None else "unknown")
    raise err


class Clients:
    def __init__(self, db, project, task=None):
        self.db, self.project, self.task = db, project, task
        self.session = "ses_" + hashlib.sha256(project["cwd"].encode()).hexdigest()[:16]

    def cooldown(self, model):
        row = self.db.execute("SELECT cooldown_until FROM model_health WHERE model_key=?", (model,)).fetchone()
        return max(0, row[0] - time.time()) if row else 0

    def _task_started_today(self):
        if not self.task:
            return False
        row = self.db.execute(
            "SELECT 1 FROM events WHERE task_id=? AND date(ts)=date('now') LIMIT 1",
            (self.task,)).fetchone()
        return row is not None

    def _project_gate(self):
        """Pre-dispatch gate (P0-03 03D 5.1, P0-04 §2/§3): refuse any model
        call once the project is no longer active. The status is re-read
        fresh -- the row captured at construction may predate a pause or
        a fuse. Fail-closed: a missing project row, or a database error,
        refuses the call (PROJECT_STATUS_UNKNOWN). A status-check failure
        must never be mistaken for a model failure, and it never triggers
        a failover.

        A pending cost fuse (fuse_pending=1) also refuses new dispatches
        (P0-04 §3C). The one exception is the currently-running task's
        first attempt (codex_retries==0 and audit_rejects==0): the
        attempt in flight when the fuse tripped is allowed to finish its
        coding and deterministic acceptance, but no retry, rescue, audit
        of a new round, or plan may start until the project is paused
        and re-baselined.
        """
        try:
            row = self.db.execute("SELECT status,fuse_pending FROM projects WHERE id=?",
                                  (self.project["id"],)).fetchone()
        except Exception:
            raise Failure("PROJECT_STATUS_UNKNOWN") from None
        if row is None:
            raise Failure("PROJECT_STATUS_UNKNOWN")
        if row["status"] == "paused":
            raise Failure("PROJECT_PAUSED")
        if row["status"] == "blocked":
            raise Failure("PROJECT_BLOCKED")
        if row["status"] != "active":
            raise Failure("PROJECT_PAUSED")
        if row["fuse_pending"]:
            if self.task:
                running = self.db.execute(
                    "SELECT codex_retries,audit_rejects FROM tasks WHERE id=? AND status='running'",
                    (self.task,)).fetchone()
                if running and not (running["codex_retries"] or running["audit_rejects"]):
                    return
            raise Failure("FUSE_PENDING")

    def _claim_op(self, kind):
        """Record an in-flight model operation (P0-04 §2). Runs in its
        own transaction and re-checks the project status inside it, so a
        pause that lands between the gate and the dispatch is still
        caught. The marker (with the caller's pid) is what
        activate_project uses to refuse a cross-project activation while
        any call is in flight. Raises Failure(PROJECT_PAUSED /
        PROJECT_BLOCKED / PROJECT_STATUS_UNKNOWN) when the project is
        not active or its status cannot be confirmed.
        """
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute("SELECT status FROM projects WHERE id=?",
                                  (self.project["id"],)).fetchone()
            if row is None:
                raise Failure("PROJECT_STATUS_UNKNOWN")
            if row["status"] != "active":
                raise Failure("PROJECT_PAUSED" if row["status"] == "paused" else "PROJECT_BLOCKED")
            self.db.execute("""INSERT INTO project_ops(project_id,op_kind,pid,started_at)
              VALUES(?,?,?,CURRENT_TIMESTAMP)
              ON CONFLICT(project_id) DO UPDATE SET op_kind=excluded.op_kind,
              pid=excluded.pid,started_at=excluded.started_at""",
              (self.project["id"], kind, os.getpid()))
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

    def _release_op(self):
        """Clear the in-flight operation marker. Best-effort and never
        raises: a release failure must not mask the call result."""
        try:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.db.execute("DELETE FROM project_ops WHERE project_id=?",
                                (self.project["id"],))
                self.db.commit()
            except Exception:
                self.db.rollback()
        except Exception:
            pass

    def _post_settlement_check(self):
        """Deterministic progress/fee check after a paid call settles
        (P0-03 03D 5.1). Runs the same fuse evaluation as the periodic
        check, so a long task cannot spend past the threshold without any
        fuse evaluation between dispatches. Never raises: a fuse-check
        failure must not mask the call result.
        """
        try:
            check_progress_fuse(self.db, self.project["id"])
        except Exception as exc:
            print("post-settlement check skipped:", error_summary(exc), flush=True)

    def call(self, model, stage, dynamic, sandbox="read-only", go=False, direct=False):
        if "kimi" in model.lower():
            raise Failure("MODEL_DENIED")
        # AUTONOMOUS-V1.1 §6: a cycle deadline is a hard bound on new
        # work, not a hint. A request that would start past it is
        # refused before any reservation, so an in-flight task aborts
        # cleanly and reconcile recovers it on the next wake. This check
        # is deliberately NOT failover-eligible: another model would
        # hit the same deadline.
        if CYCLE_DEADLINE is not None and time.monotonic() > CYCLE_DEADLINE:
            raise Failure("CYCLE_DEADLINE")
        self._project_gate()
        self._claim_op(stage)
        try:
            return self._call_inner(model, stage, dynamic, sandbox, go, direct)
        finally:
            self._release_op()

    def _call_inner(self, model, stage, dynamic, sandbox, go, direct):
        parts = [SYSTEM]
        for key in ("goal_path", "arch_path"):
            p = Path(self.project[key])
            parts.append(p.read_text() if p.is_file() else "")
        parts.append(dynamic)
        reservation = None
        if go:
            # Upper-bound both input (UTF-8 bytes plus envelope) and capped output.
            input_bound = len(json.dumps(parts,ensure_ascii=False).encode()) + 512
            fallback = CFG["go_budget_rate_ceiling_per_million"]
            rates = CFG["go_budget_rates_per_million"].get(model, {"input": fallback, "output": fallback})
            bound = (input_bound * rates["input"] + CFG["go_max_output_tokens"] * rates["output"]) / 1_000_000
            self.db.execute("BEGIN IMMEDIATE")
            try:
                # P0-04 §2: re-check the project status inside the
                # reservation transaction -- a pause that landed after
                # the gate (and after the op claim) must still refuse
                # the call before any money is reserved.
                st = self.db.execute("SELECT status FROM projects WHERE id=?",
                                     (self.project["id"],)).fetchone()
                if st is None:
                    raise Failure("PROJECT_STATUS_UNKNOWN")
                if st["status"] != "active":
                    raise Failure("PROJECT_PAUSED" if st["status"] == "paused" else "PROJECT_BLOCKED")
                # P0-05 §5: the per-model daily call cap
                # (max_glm53_calls_per_day) was abolished by the user on
                # 2026-11-29 and is gone from config.json; no equivalent
                # count lock exists under any other name. Planning volume
                # is bounded by the attempt/round caps (6/day), the L2
                # $1.50 sub-budget and the $5.00/$6.50 totals below.
                cost = self.db.execute("""SELECT coalesce(sum(coalesce(list_cost,reserved_cost,
                  CASE WHEN summary LIKE 'reserve:%'
                  THEN cast(substr(summary,9) AS REAL) ELSE 0 END)),0)
                  FROM events WHERE date(ts)=date('now')""").fetchone()[0]
                soft, hard = effective_caps(self.db)
                limit = hard if self._task_started_today() else soft
                if bound > 0 and cost + bound > limit:
                    raise Failure("BUDGET_EXCEEDED")
                if stage == "L2":
                    # P0-02 R18: independent daily L2 cap, inside the total
                    # budget (not on top of it). Checked before dispatch, in
                    # the same transaction as the reservation, so no L2 call
                    # can bypass it -- including the route() fallback model,
                    # which is also dispatched with stage='L2'.
                    l2_spend = self.db.execute("""SELECT coalesce(sum(coalesce(list_cost,reserved_cost,
                      CASE WHEN summary LIKE 'reserve:%' THEN cast(substr(summary,9) AS REAL) ELSE 0 END)),0)
                      FROM events WHERE date(ts)=date('now') AND stage='L2'""").fetchone()[0]
                    if bound > 0 and l2_spend + bound > float(CFG.get("max_l2_cost_per_day", 1.5)):
                        raise Failure("L2_BUDGET_EXCEEDED")
                if self.cooldown(model):
                    raise Failure("PLATFORM_ERROR")
                reservation = self.db.execute("""INSERT INTO events(project_id,task_id,stage,model,reserved_cost)
                  VALUES(?,?,?,?,?)""",(self.project["id"],self.task,stage,model,bound)).lastrowid
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        elif self.cooldown(model):
            raise Failure("PLATFORM_ERROR")
        start = time.monotonic()
        usage, error, region, code = {}, None, False, 0
        rate_limited = False
        summary = "OK"
        try:
            if go:
                result = request("/chat/completions", self.session, {"model":model,"max_tokens":CFG["go_max_output_tokens"],"messages":[
                    {"role":"system","content":SYSTEM},{"role":"user","content":"\n\n".join(parts[1:])}]}, direct)
                code = result["_http_status"]
                usage = result["usage"]
                # A model may return an empty response (content null).
                # Coerce it to "" so callers never receive None: a None
                # answer crashed structured() on .strip() (AttributeError)
                # instead of going through the INVALID_SCHEMA path.
                answer = result["choices"][0]["message"]["content"] or ""
            else:
                logpath = STATE / "logs" / "codex.log"
                start_offset = logpath.stat().st_size if logpath.exists() and logpath.stat().st_size <= 2_000_000 else 0
                with tempfile.NamedTemporaryFile() as last:
                    code = run_process([str(Path.home()/".local/bin/codex"), "exec", "-m", model,
                        "-s", sandbox, "--skip-git-repo-check", "-o", last.name, "\n\n".join(parts)],
                        self.project["cwd"], 600, "codex")
                    output = Path(last.name).read_text(errors="replace") if Path(last.name).exists() else ""
                    if code:
                        tail = ""
                        try:
                            with logpath.open("rb") as log:
                                log.seek(start_offset)
                                tail = log.read().decode(errors="replace")
                        except OSError:
                            pass
                        if re.search(r"(?i)usage limit|rate.?limit|\b429\b|try again at", output + "\n" + tail):
                            rate_limited = True
                        raise Failure(f"Codex exited with code {code}")
                    answer = output
        except urllib.error.HTTPError as exc:
            # P0-04 §1: map the HTTP status to a precise error so a
            # permanent failure is never mistaken for a transport failure.
            # 429 is failover-eligible; 401/403 (auth) and 400 (bad
            # request) are permanent and must never trigger a model switch.
            # P1-01A §3: 407 is the egress proxy refusing authentication.
            # It is an environment fault, not a model fault: it must never
            # fail over, never cool the model down, and its reservation
            # is released (the request never reached the billing service).
            code = exc.code
            region = False
            if code == 429:
                error = "RATE_LIMITED"
            elif code == 407:
                error = "PROXY_AUTH_ERROR"
            elif code in (401, 403):
                error = "AUTH_ERROR"
            elif code == 400:
                region = b"region" in exc.read(8192).lower()
                error = "REGION_GATE" if region else "INVALID_REQUEST"
            else:
                error = "PLATFORM_ERROR"
            summary = error_summary(exc)
            if error == "PROXY_AUTH_ERROR":
                summary = "PROXY_AUTH_ERROR: " + summary
        except TimeoutError as exc:
            code = 1
            error = "PLATFORM_ERROR"
            summary = error_summary(exc)
        except Exception as exc:
            code = code or 1
            if rate_limited:
                error = "CODE_RATE_LIMITED"
            elif _is_proxy_auth_failure(exc):
                # P1-01A §3: HTTPS CONNECT refusal from the egress proxy
                # (URLError wrapping "Tunnel connection failed: 407").
                error = "PROXY_AUTH_ERROR"
            else:
                error = "NEED_SECRETS_ENV" if str(exc) == "NEED_SECRETS_ENV" else "PLATFORM_ERROR"
            summary = error_summary(exc)
            if error == "PROXY_AUTH_ERROR":
                summary = "PROXY_AUTH_ERROR: " + summary
        oc = usage.get("opencode", {})
        values = (code,time.monotonic()-start,usage.get("prompt_tokens"),usage.get("completion_tokens"),
                  usage.get("prompt_tokens_details",{}).get("cached_tokens"),oc.get("list_cost"),oc.get("allowance"),summary)
        if reservation:
            # Reservation lifecycle (P0-02 R18): released (NULL) once the call
            # settles (success) or fails with a status that proves no charge
            # (400/401/403/429, NEED_SECRETS_ENV). Any other failure keeps
            # the bound as a conservative placeholder -- the call may have
            # executed server-side without returning usage.
            # P1-01A §3: a proxy 407 (HTTPError 407, or a CONNECT tunnel
            # refusal) also proves no charge: the proxy refused before
            # forwarding, so the request never reached the billing
            # service. Release the reservation; an unclassifiable
            # failure still keeps the bound.
            released = error is None or code in (400, 401, 403, 407, 429) \
                or error in ("NEED_SECRETS_ENV", "PROXY_AUTH_ERROR")
            self.db.execute("""UPDATE events SET exit_code=?,duration_sec=?,prompt_tokens=?,completion_tokens=?,
              cached_tokens=?,list_cost=?,allowance=?,summary=?,reserved_cost=? WHERE id=?""",
              (*values, None if released else bound, reservation))
        else:
            self.db.execute("""INSERT INTO events(project_id,task_id,stage,model,exit_code,duration_sec,
              prompt_tokens,completion_tokens,cached_tokens,list_cost,allowance,summary)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(self.project["id"],self.task,stage,model,*values))
        if reservation and stage != "L2":
            # Paid call settled (success or failure): run the deterministic
            # progress/fee check now, not only at the next loop iteration.
            # L2 (planning) calls are excluded (P0-04 §3D): the plan
            # result has not been validated or persisted yet, and a fuse
            # decision made before that would discard a productive plan.
            # The fuse is evaluated at the end of _plan instead, after
            # the plan outcome is recorded.
            self._post_settlement_check()
        if error:
            # P1-01A §3: a proxy authentication failure must not enter
            # the ordinary model cooldown statistics: no cooldown row,
            # no consecutive-failure increment. The fault is environmental
            # (the proxy), not a property of the model, and cooling the
            # model down would mislabel it as incapable.
            if error != "PROXY_AUTH_ERROR":
                row = self.db.execute("SELECT consecutive_429 FROM model_health WHERE model_key=?", (model,)).fetchone()
                n = (row[0] if row else 0) + 1
                self.db.execute("INSERT OR REPLACE INTO model_health VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)",
                                (model,time.time()+BACKOFF[min(n,4)-1],n,int(region),summary))
            if error == "CODE_RATE_LIMITED":
                self.db.execute("INSERT INTO events(project_id,task_id,stage,model,summary) VALUES(?,?,?,?,?)",
                                (self.project["id"], self.task, "codex_rate_limited", model, summary))
            raise Failure(error)
        self.db.execute("DELETE FROM model_health WHERE model_key=?", (model,))
        return answer

    def audit(self, stage, prompt):
        # V1.2 §2.2: the auditor chain comes from the dynamic free pool
        # (confirmed-free models first, then the authorised paid
        # fallback); without a fresh pool it is the last-known-good
        # list from config.json, still guarded live by the /models
        # preflight below. Never a hard-coded free-model name here.
        for index, model in enumerate(free_pool.audit_model_ids()):
            if model.startswith("codex:"):
                return self.call(model[6:],stage,prompt)
            try:
                if index and model not in {m["id"] for m in request("/models",self.session)["data"]}:
                    continue
                return self.call(model,stage,prompt,go=True)
            except Failure as exc:
                # P0-04 §1/§2: only a recoverable transport/rate-limit
                # failure falls through to the next model. A project
                # pause/block, budget refusal, auth error, or any other
                # permanent failure must never be masked as a platform
                # error and must never trigger a model switch.
                if str(exc) in FAILOVER_ELIGIBLE:
                    continue
                raise
            except urllib.error.URLError as exc:
                # P1-01A §3: a 407 from the /models metadata preflight
                # must never be swallowed as "try the next model". The
                # preflight shares the egress proxy with the call, so a
                # proxy refusal here is the same environment fault, and
                # it is reported as such. Any other metadata error keeps
                # the old behavior (skip this model silently).
                if _is_proxy_auth_failure(exc):
                    raise Failure("PROXY_AUTH_ERROR")
                continue
            except OSError:
                continue
        raise Failure("PLATFORM_ERROR")
