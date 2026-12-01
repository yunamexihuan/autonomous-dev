import json
import os
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("LOCAL_RUNNER_STATE", ROOT)).resolve()
CFG = json.loads((ROOT / "config.json").read_text())


def connect():
    STATE.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(STATE / "state.db", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA busy_timeout=5000;
    PRAGMA journal_mode=WAL;
    PRAGMA foreign_keys=ON;
    CREATE TABLE IF NOT EXISTS projects(
      id INTEGER PRIMARY KEY,name TEXT,cwd TEXT UNIQUE,goal_path TEXT,arch_path TEXT,
      status TEXT DEFAULT 'active',consecutive_blocked INTEGER DEFAULT 0,
      tasks_since_audit INTEGER DEFAULT 0,plan_rounds_today INTEGER DEFAULT 0,
      last_plan_date TEXT,last_audited_sha TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS tasks(
      id TEXT PRIMARY KEY,project_id INTEGER REFERENCES projects(id),batch_id TEXT,seq INTEGER,
      title TEXT,tier TEXT,prompt TEXT,allowed_files_json TEXT,verify_cmd TEXT,
      status TEXT DEFAULT 'pending',codex_retries INTEGER DEFAULT 0,astra_used INTEGER DEFAULT 0,
      audit_rejects INTEGER DEFAULT 0,last_error TEXT,commit_sha TEXT,
      created_at TEXT DEFAULT CURRENT_TIMESTAMP,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS model_health(model_key TEXT PRIMARY KEY,cooldown_until REAL,
      consecutive_429 INTEGER,region_gate_blocked INTEGER,last_error TEXT,updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,ts TEXT DEFAULT CURRENT_TIMESTAMP,
      project_id INTEGER,task_id TEXT,stage TEXT,model TEXT,exit_code INTEGER,duration_sec REAL,
      prompt_tokens INTEGER,completion_tokens INTEGER,cached_tokens INTEGER,list_cost REAL,allowance REAL,summary TEXT);
    """)
    if not db.execute("PRAGMA user_version").fetchone()[0]:
        db.execute("BEGIN IMMEDIATE")
        try:
            if STATE == ROOT and (ROOT / "tasks.json").exists():
                for i, old in enumerate(json.loads((ROOT / "tasks.json").read_text())):
                    cwd = Path(old.get("cwd", ROOT)).expanduser().resolve()
                    # Completed legacy queues have no planning contract.
                    db.execute("""INSERT OR IGNORE INTO projects(name,cwd,goal_path,arch_path,status)
                      VALUES(?,?,?,?,?)""",(cwd.name,str(cwd),str(cwd/"GOAL.md"),str(cwd/"ARCHITECTURE.md"),
                      "done" if old.get("status")=="done" else "active"))
                    pid = db.execute("SELECT id FROM projects WHERE cwd=?",(str(cwd),)).fetchone()[0]
                    status = old.get("status","pending")
                    if status != "done":
                        db.execute("UPDATE projects SET status='active' WHERE id=?",(pid,))
                    db.execute("""INSERT OR IGNORE INTO tasks(id,project_id,batch_id,seq,title,tier,prompt,
                      allowed_files_json,verify_cmd,status,codex_retries) VALUES(?,?,'legacy',?,?,?,?,?,?,?,?)""",
                      (old["id"],pid,i,old.get("title",old["id"]),old.get("tier","normal"),old["prompt"],
                      json.dumps(old.get("allowed_files",[])),old.get("verify_cmd","true"),status,old.get("retries",0)))
            db.execute("PRAGMA user_version=1")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 2:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                db.execute("ALTER TABLE events ADD COLUMN reserved_cost REAL")
                db.execute("PRAGMA user_version=2")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 3:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                # P0-02: planning-attempt accounting (R1), blocked history (R2),
                # output/cost fuses (R1/R8), evidence (R9), single-active lock (R3).
                # New columns are added only if missing (idempotent within this
                # migration; the version gate prevents re-running it).
                cols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                for col, ddl in (
                    ("plan_attempts_today", "INTEGER DEFAULT 0"),
                    ("plan_attempt_date", "TEXT"),
                    ("plan_productive_today", "INTEGER DEFAULT 0"),
                    ("plan_no_output_streak", "INTEGER DEFAULT 0"),
                    ("plan_transport_failures_today", "INTEGER DEFAULT 0"),
                    ("blocked_total", "INTEGER DEFAULT 0"),
                    ("status_reason", "TEXT"),
                    ("fuse_reason", "TEXT"),
                    ("last_done_event_id", "INTEGER DEFAULT 0"),
                ):
                    if col not in cols:
                        db.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
                tcols = {r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
                for col, ddl in (
                    ("resolve_retries", "INTEGER DEFAULT 0"),
                    ("dispatch_failures", "INTEGER DEFAULT 0"),
                    ("last_evidence", "TEXT"),
                ):
                    if col not in tcols:
                        db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
                db.execute("""CREATE TABLE IF NOT EXISTS progress_watch(
                  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
                  cost_baseline REAL DEFAULT 0,settled_baseline REAL DEFAULT 0,
                  done_baseline INTEGER DEFAULT 0,day TEXT,
                  updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
                # Single-active invariant (R3): repair legacy data first, then
                # enforce at the DB level. Keeps the lowest-id active project;
                # every other active project becomes 'queued'.
                extra = db.execute(
                    "SELECT id FROM projects WHERE status='active' ORDER BY id").fetchall()
                for row in extra[1:]:
                    db.execute(
                        "UPDATE projects SET status='queued',"
                        " status_reason='single-active repair: demoted to queued'"
                        " WHERE id=?", (row[0],))
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_project"
                           " ON projects(status) WHERE status='active'")
                db.execute("PRAGMA user_version=3")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 4:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 4:
                # P0-03: prerequisite gate (03A), replan linkage (03A),
                # architecture reuse (03C), fuse-pending state and
                # productive-plan progress baseline (03D).
                pcols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                for col, ddl in (
                    ("last_arch_sha", "TEXT"),
                    ("fuse_pending", "INTEGER DEFAULT 0"),
                ):
                    if col not in pcols:
                        db.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
                tcols = {r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
                if "replan_requested" not in tcols:
                    db.execute("ALTER TABLE tasks ADD COLUMN replan_requested INTEGER DEFAULT 0")
                db.execute("""CREATE TABLE IF NOT EXISTS task_deps(
                  task_id TEXT NOT NULL REFERENCES tasks(id),
                  depends_on_task_id TEXT NOT NULL REFERENCES tasks(id),
                  PRIMARY KEY(task_id, depends_on_task_id))""")
                wcols = {r[1] for r in db.execute("PRAGMA table_info(progress_watch)").fetchall()}
                if "productive_baseline" not in wcols:
                    db.execute("ALTER TABLE progress_watch ADD COLUMN productive_baseline INTEGER DEFAULT 0")
                db.execute("PRAGMA user_version=4")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 5:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 5:
                # P0-04: in-flight operation markers (§2), explicit task
                # replacements (§4/§5), and the single-task trial gate (§9).
                db.execute("""CREATE TABLE IF NOT EXISTS project_ops(
                  project_id INTEGER PRIMARY KEY REFERENCES projects(id),
                  op_kind TEXT, pid INTEGER, started_at TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS task_replacements(
                  old_task_id TEXT NOT NULL REFERENCES tasks(id),
                  new_task_id TEXT NOT NULL REFERENCES tasks(id),
                  PRIMARY KEY(old_task_id, new_task_id))""")
                pcols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                if "trial_task_id" not in pcols:
                    db.execute("ALTER TABLE projects ADD COLUMN trial_task_id TEXT")
                # Backfill task_replacements from the superseded events
                # written by the P0-03 queue repair ("superseded by task
                # X") and earlier plans ("new tasks: X, Y"). Rows that
                # do not parse are skipped; the ALL_DONE check falls back
                # to parsing the events directly for those.
                for ev in db.execute(
                        "SELECT task_id, summary FROM events WHERE stage='superseded'").fetchall():
                    s = ev["summary"] or ""
                    m = re.search(r"superseded by task (\S+)", s)
                    if m:
                        new_ids = [m.group(1).rstrip(");,")]
                    else:
                        m2 = re.search(r"new tasks: ([^)]+)", s)
                        new_ids = [x.strip() for x in m2.group(1).split(",")] if m2 else []
                    for nid in new_ids:
                        if nid:
                            db.execute("INSERT OR IGNORE INTO task_replacements VALUES(?,?)",
                                       (ev["task_id"], nid))
                db.execute("PRAGMA user_version=5")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 6:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 6:
                # P0-05 §3: tasks may declare the tools they need
                # (env_requires, JSON list of {tool, version?,
                # version_arg?}); the preflight in runner.task() checks
                # them before any model call. NULL means no declaration.
                tcols = {r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
                if "env_requires_json" not in tcols:
                    db.execute("ALTER TABLE tasks ADD COLUMN env_requires_json TEXT")
                db.execute("PRAGMA user_version=6")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 7:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 7:
                # AUTONOMOUS-V1: autonomous mode (fully separate from
                # the Astra unattended window), a derived project phase,
                # task checkpoints (base_sha, structured Reviewer
                # verdict), per-task review count, and async CI state.
                # The events index serves the resume-brief query.
                pcols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                for col, ddl in (
                    ("autonomous_mode", "INTEGER DEFAULT 0"),
                    ("phase", "TEXT"),
                ):
                    if col not in pcols:
                        db.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
                tcols = {r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
                for col, ddl in (
                    ("base_sha", "TEXT"),
                    ("last_verdict_json", "TEXT"),
                    ("review_count", "INTEGER DEFAULT 0"),
                    ("ci_run_id", "TEXT"),
                    ("ci_status", "TEXT"),
                ):
                    if col not in tcols:
                        db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
                db.execute("CREATE INDEX IF NOT EXISTS idx_events_project_stage "
                           "ON events(project_id, stage, id)")
                db.execute("PRAGMA user_version=7")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 8:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 8:
                # AUTONOMOUS-V1.1: continuous exploration mode. The
                # original delivery standard is still the gate for the
                # first milestone, but ALL_DONE in exploration mode no
                # longer ends the project: the delivered version is
                # recorded and the project waits for the next exploration
                # round (explore_not_before). Tasks carry an origin
                # ('plan' or 'explore') so the Reviewer can judge
                # exploration work by its own criterion.
                pcols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                for col, ddl in (
                    ("exploration_mode", "INTEGER DEFAULT 0"),
                    ("explore_not_before", "REAL DEFAULT 0"),
                    ("delivered_version", "TEXT"),
                ):
                    if col not in pcols:
                        db.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
                tcols = {r[1] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
                if "origin" not in tcols:
                    db.execute("ALTER TABLE tasks ADD COLUMN origin TEXT DEFAULT 'plan'")
                db.execute("PRAGMA user_version=8")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 9:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 9:
                # AUTONOMOUS-V1.2 §3: large exploration ideas are no
                # longer discarded for not being small. They are kept
                # in deferred_ideas_json (JSON list of the survey's
                # medium/large ideas) so a later round can split the
                # best one into small tasks. explore_head records the
                # commit the last survey ran against, so new commits
                # are explicit evidence that ends the wait early.
                pcols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                for col, ddl in (
                    ("deferred_ideas_json", "TEXT DEFAULT '[]'"),
                    ("explore_head", "TEXT"),
                ):
                    if col not in pcols:
                        db.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
                db.execute("PRAGMA user_version=9")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 10:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 10:
                # Dynamic planning quota (GPT 2026-12-01, R1-R5): refunds
                # are tracked per day so the attempt gate can use NET
                # consumption (gross attempts minus refunds) instead of a
                # gross count. plan_refunds_today counts refunded attempts
                # (productive + transport); plan_refund_date scopes it to
                # the UTC day. Idempotency is enforced by plan_refund
                # events keyed by attempt_id (see _record_plan_attempt),
                # not by this counter alone.
                pcols = {r[1] for r in db.execute("PRAGMA table_info(projects)").fetchall()}
                for col, ddl in (
                    ("plan_refunds_today", "INTEGER DEFAULT 0"),
                    ("plan_refund_date", "TEXT"),
                ):
                    if col not in pcols:
                        db.execute(f"ALTER TABLE projects ADD COLUMN {col} {ddl}")
                db.execute("PRAGMA user_version=10")
            db.commit()
        except Exception:
            db.rollback()
            raise
    if db.execute("PRAGMA user_version").fetchone()[0] < 11:
        db.execute("BEGIN IMMEDIATE")
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] < 11:
                # Acceptance evidence chain (2026-12-01 D5 follow-up):
                # one append-only row per verify/acceptance attempt so
                # history is never overwritten by a later attempt. Each
                # row carries the task, the attempt, the base/commit
                # SHAs and the acceptance run id, plus start/end time,
                # the full exit code, and stdout/stderr tails saved
                # separately -- so a failure can be traced to its task
                # and execution environment directly. tasks.last_evidence
                # keeps holding the latest attempt for backward compat.
                db.execute("""CREATE TABLE IF NOT EXISTS task_evidence(
                  id INTEGER PRIMARY KEY, task_id TEXT NOT NULL,
                  attempt_id TEXT NOT NULL, project_id INTEGER,
                  stage TEXT, command TEXT, base_sha TEXT,
                  commit_sha TEXT, acceptance_id TEXT,
                  exit_code INTEGER, timeout INTEGER DEFAULT 0,
                  started_at TEXT, ended_at TEXT,
                  stdout_tail TEXT, stderr_tail TEXT,
                  created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_evidence_task "
                           "ON task_evidence(task_id, id)")
                db.execute("CREATE INDEX IF NOT EXISTS idx_task_evidence_attempt "
                           "ON task_evidence(attempt_id)")
                db.execute("PRAGMA user_version=11")
            db.commit()
        except Exception:
            db.rollback()
            raise
    return db
