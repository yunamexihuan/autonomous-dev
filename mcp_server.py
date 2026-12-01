import json
import os
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from db import CFG, ROOT, STATE, connect
from runner import git, repo
from llm_clients import COMMITTED_COST_SQL, live_ops, project_total_cost, redact
from watchdog import resident

mcp = MCPServer("local-runner")


@contextmanager
def transaction():
    with closing(connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def write_goal(cwd, content):
    root = repo(cwd)
    target = root / "GOAL.md"
    if not content.strip() or target.is_symlink():
        raise ValueError("invalid goal")
    with tempfile.NamedTemporaryFile(mode="w", dir=root, delete=False) as tmp:
        tmp.write(content)
    os.replace(tmp.name, target)
    # The worker requires a clean checkout and restores tracked files on failure.
    git(root, "add", "--", target.name)
    if subprocess.run(["git", "diff", "--cached", "--quiet", "--", target.name], cwd=root).returncode:
        git(root, "commit", "--only", "-m", "Update project goal", "--", target.name)


def activation_blockers(db, project_id):
    """Return a refusal reason if `project_id` cannot be activated now,
    else None (P0-04 §2). Checks: another project already active, any
    task still running anywhere, or any in-flight model operation (a
    live op marker) on any project. A planning or model call that has
    not finished yet blocks activation of a different project, even
    when it has no running task row (L2/architecture calls have none).
    """
    other = db.execute("SELECT id FROM projects WHERE status='active' AND id<>? LIMIT 1",
                       (project_id,)).fetchone()
    if other:
        return f"another project is active ({other[0]}); this project stays queued"
    running = db.execute("SELECT id,project_id FROM tasks WHERE status='running' LIMIT 1").fetchone()
    if running:
        return (f"task {running[0]} of project {running[1]} is still running; "
                "activation deferred")
    for pid, kind, op_pid in live_ops(db):
        return (f"project {pid} has an in-flight model operation ({kind}, pid {op_pid}); "
                "activation deferred until it settles")
    return None


def activate_project(db, project_id, entry):
    """Atomically activate one project under the single-active invariant (R3).

    Runs inside the caller's BEGIN IMMEDIATE transaction. Returns
    (ok, message). Activation is refused when another project is already
    active, when any task is still running anywhere, or when any model
    operation is still in flight on any project (P0-04 §2). The partial
    unique index one_active_project is the backstop: a concurrent
    activation that slips past the check fails with IntegrityError and
    the project is queued instead. A manual activation clears the
    output/cost fuse, resets the no-output streak, re-baselines the
    progress window at the current real cumulative cost, and is recorded
    as an event naming its entry point (P0-04 §3).
    """
    row = db.execute("SELECT status FROM projects WHERE id=?", (project_id,)).fetchone()
    if not row:
        return False, "project missing"
    if row["status"] == "active":
        return True, "active"
    blocker = activation_blockers(db, project_id)
    if blocker:
        return False, blocker
    db.execute("""UPDATE projects SET status='active',status_reason=?,fuse_reason=NULL,
      fuse_pending=0,plan_no_output_streak=0,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
               (f"activated via {entry}", project_id))
    # P0-04 §3B: an explicit manual resume opens a NEW fuse window at the
    # CURRENT real cumulative cost. The old DELETE dropped the row, so the
    # next check re-initialised the baseline at 0 and re-counted all
    # historical spend against the new window. The re-baseline reason is
    # recorded by the unblock event below.
    committed, settled = project_total_cost(db, project_id)
    done = db.execute("SELECT count(*) FROM tasks WHERE project_id=? AND status='done'",
                      (project_id,)).fetchone()[0]
    productive = db.execute("SELECT plan_productive_today FROM projects WHERE id=?",
                            (project_id,)).fetchone()[0] or 0
    db.execute("""INSERT INTO progress_watch(project_id,cost_baseline,settled_baseline,
      done_baseline,productive_baseline,day) VALUES(?,?,?,?,?,date('now'))
      ON CONFLICT(project_id) DO UPDATE SET cost_baseline=excluded.cost_baseline,
      settled_baseline=excluded.settled_baseline,done_baseline=excluded.done_baseline,
      productive_baseline=excluded.productive_baseline,day=excluded.day,
      updated_at=CURRENT_TIMESTAMP""",
               (project_id, committed, settled, done, productive))
    db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
               (project_id, "unblock",
                f"activated via {entry}; fuse cleared, progress window re-baselined "
                f"at committed ${committed:.5f} / settled ${settled:.5f} (history before this resume is not re-counted)"))
    return True, "active"


@mcp.tool()
def register_project(id: int, name: str, cwd: str, goal_md_content: str) -> str:
    """Register or reactivate a Git working tree."""
    root = str(repo(cwd))
    with transaction() as db:
        if db.execute("SELECT 1 FROM projects WHERE id=? AND cwd<>?", (id, root)).fetchone():
            return "project id already assigned"
        exists = db.execute("SELECT status FROM projects WHERE id=?", (id,)).fetchone()
        if exists:
            if exists["status"] == "active":
                target = "active"
            else:
                ok, msg = activate_project(db, id, "register_project")
                target = "active" if ok else "queued"
                if not ok:
                    db.execute("UPDATE projects SET status='queued',status_reason=? WHERE id=?",
                               (msg, id))
        else:
            target = "queued" if activation_blockers(db, id) else "active"
        try:
            db.execute("""INSERT INTO projects(id,name,cwd,goal_path,arch_path,status) VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,status=excluded.status,
                consecutive_blocked=0""",
                (id, name, root, str(Path(root)/"GOAL.md"), str(Path(root)/"ARCHITECTURE.md"), target))
        except sqlite3.IntegrityError:
            # Concurrent activation slipped past the check; the unique index
            # refused it. Register as queued instead (R3 backstop).
            target = "queued"
            db.execute("""INSERT INTO projects(id,name,cwd,goal_path,arch_path,status) VALUES(?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,status=excluded.status,
                consecutive_blocked=0""",
                (id, name, root, str(Path(root)/"GOAL.md"), str(Path(root)/"ARCHITECTURE.md"), target))
        if target == "active" and not exists:
            db.execute("INSERT INTO events(project_id,stage,summary) VALUES(?,?,?)",
                       (id, "unblock", "registered active via register_project"))
        write_goal(root, goal_md_content)
    return target


@mcp.tool()
def get_dashboard() -> str:
    """Show supervisor, queue, daily spend, cooldowns and recent events."""
    with closing(connect()) as db:
        total, = db.execute("SELECT count(*) FROM tasks WHERE status='pending'").fetchone()
        cost, calls = db.execute("""SELECT coalesce(sum(list_cost),0), count(*) FROM events
            WHERE date(ts)=date('now') AND model IS NOT NULL AND model NOT GLOB 'gpt-*'""").fetchone()
        # Committed cost uses the single canonical expression (P0-04 §3);
        # settled is the API's list_cost accounting value, not a cash claim.
        committed, = db.execute(f"""SELECT {COMMITTED_COST_SQL}
            FROM events WHERE date(ts)=date('now')""").fetchone()
        l2, = db.execute(f"""SELECT {COMMITTED_COST_SQL} FROM events
            WHERE date(ts)=date('now') AND stage='L2'""").fetchone()
        rows = db.execute(f"""SELECT p.id,p.status,p.fuse_reason,p.status_reason,p.autonomous_mode,p.phase,
              p.exploration_mode,p.delivered_version,
              coalesce(sum(CASE WHEN t.status='pending' THEN 1 ELSE 0 END),0),
              coalesce(sum(CASE WHEN t.status='done' THEN 1 ELSE 0 END),0),
              coalesce(sum(CASE WHEN t.status='blocked' THEN 1 ELSE 0 END),0),
              coalesce(sum(CASE WHEN t.status='skipped' THEN 1 ELSE 0 END),0),
              coalesce(sum(CASE WHEN t.status='running' THEN 1 ELSE 0 END),0),
              coalesce((SELECT {COMMITTED_COST_SQL} FROM events e
                WHERE e.project_id=p.id AND date(e.ts)=date('now')),0)
            FROM projects p LEFT JOIN tasks t ON t.project_id=p.id GROUP BY p.id ORDER BY p.id""").fetchall()
        health = db.execute("SELECT model_key FROM model_health WHERE cooldown_until>?", (time.time(),))
        events = db.execute("SELECT stage,exit_code FROM events ORDER BY id DESC LIMIT 5")
        lines = [f"- watchdog {resident('watchdog') or 'down'} / runner {resident('runner') or 'down'} / pending {total}",
            f"- OpenCode settled(list_cost) ${cost:.5f} / committed ${committed:.5f} / {calls} calls / "
            f"L2 ${l2:.5f} (cap ${float(CFG.get('max_l2_cost_per_day', 1.5)):.2f}/day)"]
        for i, s, fuse_reason, status_reason, auto, phase, expl, delivered, pending, done, blocked, skipped, running, pcost in rows:
            line = (f"- 项目 {i} {s} pending={pending} done={done} blocked={blocked} "
                    f"skipped={skipped} running={running} 今日费用 ${pcost:.5f} "
                    f"自主={'开' if auto else '关'} 阶段={phase or '-'}"
                    f"{' 探索=开' if expl else ''}"
                    f"{' 已交付@' + (delivered or '')[:8] if delivered else ''}")
            # A fuse/pause alert must be readable by patrol (P0-03 03D):
            # the reason travels on the dashboard line, not only in events.
            reason = fuse_reason or status_reason
            if reason:
                line += f" | {reason[:100]}"
            lines.append(line)
        lines.append("- 冷却 " + (", ".join(r[0] for r in health) or "无"))
        lines.append("- 事件 " + (", ".join(f"{s}/{c}" for s, c in events) or "无"))
        return "\n".join(lines)


@mcp.tool()
def get_blocked_details(project_id: int) -> str:
    """List blocked tasks with persisted failure evidence (P0-02 R9)."""
    with closing(connect()) as db:
        rows = db.execute("""SELECT id,title,last_error,last_evidence,updated_at FROM tasks
          WHERE project_id=? AND status='blocked' ORDER BY updated_at DESC""", (project_id,))
        out = []
        for tid, title, error, evidence_json, updated in rows:
            lines = [f"{tid} {redact(title)[:48]}"]
            lines.append(f"  error: {redact(error or '')}")
            lines.append(f"  updated: {updated}")
            ev = None
            if evidence_json:
                try:
                    ev = json.loads(evidence_json)
                except Exception:
                    ev = None
            if ev:
                lines.append(f"  stage: {ev.get('stage')} command: {redact(str(ev.get('command', ''))[:120])}")
                lines.append(f"  exit_code: {ev.get('exit_code')} timeout: {ev.get('timeout')} "
                             f"failing_subcommand: {ev.get('failing_subcommand')}")
                if ev.get("stdout_tail"):
                    lines.append("  stdout (last 15):")
                    lines += ["    " + redact(x) for x in ev["stdout_tail"][-15:]]
                if ev.get("stderr_tail"):
                    lines.append("  stderr (last 15):")
                    lines += ["    " + redact(x) for x in ev["stderr_tail"][-15:]]
                if ev.get("out_of_scope_files"):
                    lines.append("  out_of_scope_files: " + ", ".join(ev["out_of_scope_files"]))
                lines.append("  evidence: tasks.last_evidence; logs/verify.log, logs/verify.err.log")
            else:
                lines.append("  evidence: not recorded (task blocked before P0-02 evidence persistence)")
            out.append("\n".join(lines))
        return "\n".join(out)[:4000] or "无"


@mcp.tool()
def resolve_blocked(task_id: str, action: Literal["retry","skip","replan"], guidance: str) -> str:
    """Retry the task, skip it, or queue a new planning round."""
    with transaction() as db:
        row = db.execute("SELECT project_id,resolve_retries FROM tasks WHERE id=? AND status='blocked'",
                         (task_id,)).fetchone()
        if not row:
            return "blocked task missing"
        if action == "retry" and (row["resolve_retries"] or 0) >= int(CFG.get("max_resolve_retries", 2)):
            # The same acceptance failure must not be retried unchanged
            # forever (P0-02 R2): after the limit, only replan (change the
            # task) or skip is allowed.
            return (f"retry limit reached ({CFG.get('max_resolve_retries', 2)}); "
                    "use replan or skip")
        # P0-03 03A: replan must not discard the task. It only records the
        # request; the task stays blocked until a successful plan persists
        # its replacement (see _plan: the supersede happens in the same
        # transaction as the new-task inserts). The old tasks_since_audit
        # trigger is gone: it starved pending tasks (P0-01 R1-3).
        # P0-04 §5: a task's Astra use is a lifetime record. It is NEVER
        # reset by retry, resume, replan or restart -- a replacement task
        # inherits it from _plan (§4), and no retry may buy a fresh
        # Astra adjudication for the same failed problem. (codex_retries
        # and audit_rejects are still reset: they count attempts at the
        # current task, not a scarce adjudication.)
        status = "pending" if action == "retry" else ("blocked" if action == "replan" else "skipped")
        db.execute("""UPDATE tasks SET status=?,last_error=?,codex_retries=0,audit_rejects=0,
            replan_requested=?,resolve_retries=resolve_retries+?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (status, guidance, 1 if action == "replan" else 0, 1 if action == "retry" else 0, task_id))
        proj = db.execute("SELECT status,fuse_reason FROM projects WHERE id=?", (row[0],)).fetchone()
        # Manual resolution breaks the consecutive-blocked streak, but never
        # clears an output/cost fuse (only an explicit resume does that).
        if not (proj and proj["fuse_reason"]):
            db.execute("UPDATE projects SET consecutive_blocked=0 WHERE id=?", (row[0],))
        if proj and proj["status"] == "blocked":
            ok, msg = activate_project(db, row[0], "resolve_blocked")
            if not ok:
                db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                           (row[0], task_id, "unblock",
                            f"{action} via resolve_blocked (project stays blocked: {msg})"))
                return f"{action} (project stays blocked: {msg})"
        if action == "replan":
            db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,'replan',?)",
                       (row[0], task_id,
                        f"replan requested: {guidance} (task stays blocked until a plan persists its replacement)"))
            return "replan"
        db.execute("INSERT INTO events(project_id,task_id,stage,summary) VALUES(?,?,?,?)",
                   (row[0], task_id, "unblock", f"{action} via resolve_blocked: {guidance[:200]}"))
    return action


@mcp.tool()
def control_pipeline(action: Literal["start","pause","resume","ensure_alive"], project_id: int | None = None) -> str:
    """Control a project or ensure the supervisor is running."""
    if action == "pause":
        with transaction() as db:
            if not db.execute("""UPDATE projects SET status='paused',
                status_reason='manual pause via control_pipeline' WHERE id=?""",
                (project_id,)).rowcount:
                return "project missing"
    elif action in ("start", "resume"):
        with transaction() as db:
            ok, msg = activate_project(db, project_id, "control_pipeline")
            if not ok:
                return msg
    if action in ("start","ensure_alive"):
        subprocess.run([ROOT/"start_daemon.sh"],check=True)
        for _ in range(50):
            if resident('watchdog') and resident('runner'):
                return f"watchdog {resident('watchdog')} / runner {resident('runner')}"
            time.sleep(.1)
        return "daemon startup timeout"
    return action


@mcp.tool()
def update_goal(project_id: int, goal_md_content: str) -> str:
    """Update a registered project's goal."""
    with transaction() as db:
        row = db.execute("SELECT cwd FROM projects WHERE id=?", (project_id,)).fetchone()
        if not row:
            return "project missing"
        write_goal(row[0],goal_md_content)
    return "updated"


if __name__=="__main__":
    mcp.run()
