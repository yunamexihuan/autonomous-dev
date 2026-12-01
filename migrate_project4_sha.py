#!/usr/bin/env python3
"""Migrate the five stale commit SHAs in project 4 (AUTONOMOUS-V1.3 §6).

The five references still point at the pre-filter-repo history
(f678947-era). The exact mapping is in
~/workspace/project4-sha-migration-plan.md; this script is its
executable form. It changes ONLY the five commit_sha / last_audited_sha
values: no task status, no acceptance conclusion, no project status.

Steps (all required by the V1.3 approval):
  1. Take the orchestrator mutex (STATE/runner.lock, flock, non-blocking).
     If another runner holds it, refuse and exit non-zero.
  2. Consistent backup via the SQLite online backup API.
  3. One transaction with the five conditional UPDATEs; each must
     affect exactly one row, or the whole transaction rolls back.
  4. Verify the five new SHAs are real commits in the project repo.
  5. PRAGMA integrity_check (+ foreign_key_check).
  6. Record the migration event (stage sha_migration) in the same
     transaction, so the mapping and the event are atomic with the move.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import fcntl

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("LOCAL_RUNNER_STATE", ROOT)).resolve()
REPO = Path.home() / "workspace" / "video-workbench-study"

MIGRATION = [
    # (table, id column, id value, old sha, new sha)
    ("tasks", "id", "492861c1089842b3ba2bae79b2b8dba1-0",
     "9c17b379a8ab482aff6091bff5eb109938509850",
     "595d4f1cb32d1a157c9606b158643814fd91e66e"),
    ("tasks", "id", "d469fd1218304d5b82495b4517edac34-0",
     "662ec2557eac16797f03e99494943076dcfafc28",
     "a11361417670cd3c5d50b5bdd4aa913acd6d9a1c"),
    ("tasks", "id", "d469fd1218304d5b82495b4517edac34-1",
     "b3a13d328649c1faf9cdfdc8db8a642dd8760160",
     "1f52499dca6617fdee1ab4ea985b2cdf6530e439"),
    ("tasks", "id", "ce060b2b9380470f99b63f3234f8ab8f-0",
     "e5b37e6396669449ec6ee08ba9fc231c8b25154f",
     "21cb96f38cb49aaeefa87255d2876d20095c151a"),
    ("projects", "id", 4,
     "b78acbb280d2dba1b0d87aa7e7548725980316f2",
     "7925e7e0b02612cf19a187058e29f4db4853541d"),
]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def git_cat_file(sha):
    done = subprocess.run(
        ["git", "cat-file", "-t", sha], cwd=REPO,
        capture_output=True, text=True, timeout=30)
    return done.stdout.strip() if done.returncode == 0 else None


def main():
    db_path = STATE / "state.db"
    if not db_path.is_file():
        print(f"state.db not found: {db_path}", file=sys.stderr)
        return 2
    lock_path = STATE / "runner.lock"
    lock = lock_path.open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("refusing: another runner holds the lock", file=sys.stderr)
        return 3
    try:
        return migrate(db_path)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def migrate(db_path):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup_path = STATE / f"state.db.bak-{stamp}"
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(backup_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    backup_hash = sha256_file(backup_path)
    print(f"backup: {backup_path} sha256={backup_hash[:16]}...")

    db = sqlite3.connect(str(db_path))
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        try:
            for table, id_col, ident, old, new in MIGRATION:
                col = "commit_sha" if table == "tasks" else "last_audited_sha"
                cur = db.execute(
                    f"UPDATE {table} SET {col}=? WHERE {id_col}=? AND {col}=?",
                    (new, ident, old))
                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"{table} {ident}: expected exactly 1 row, got "
                        f"{cur.rowcount} (old value guard failed)")
            # Re-read and verify every new value, and that no status moved.
            for table, id_col, ident, old, new in MIGRATION:
                col = "commit_sha" if table == "tasks" else "last_audited_sha"
                got = db.execute(
                    f"SELECT {col} FROM {table} WHERE {id_col}=?",
                    (ident,)).fetchone()[0]
                if got != new:
                    raise RuntimeError(f"{table} {ident}: re-read {got} != {new}")
            statuses = db.execute(
                "SELECT id, status FROM tasks WHERE id IN "
                "('492861c1089842b3ba2bae79b2b8dba1-0',"
                "'d469fd1218304d5b82495b4517edac34-0',"
                "'d469fd1218304d5b82495b4517edac34-1',"
                "'ce060b2b9380470f99b63f3234f8ab8f-0')").fetchall()
            if any(r["status"] != "done" for r in statuses):
                raise RuntimeError("a task status moved during migration")
            proj = db.execute(
                "SELECT status FROM projects WHERE id=4").fetchone()
            if proj["status"] != "paused":
                raise RuntimeError("project 4 status moved during migration")
            # The event is part of the same transaction.
            summary = "sha_migration: " + "; ".join(
                f"{ident} {old[:12]}->{new[:12]}"
                for _t, _c, ident, old, new in MIGRATION)
            summary += (f" | backup {backup_path.name} "
                        f"sha256={backup_hash[:16]}... | plan "
                        f"workspace/project4-sha-migration-plan.md")
            db.execute(
                "INSERT INTO events(project_id,task_id,stage,summary) "
                "VALUES(?,?,?,?)", (4, None, "sha_migration", summary))
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        # Post-commit checks (read-only).
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            print(f"integrity_check FAILED: {integrity}", file=sys.stderr)
            print(f"restore from {backup_path}", file=sys.stderr)
            return 4
        fk = db.execute("PRAGMA foreign_key_check").fetchall()
        if fk:
            print(f"foreign_key_check FAILED: {fk}", file=sys.stderr)
            return 4
        for _t, _c, _i, _o, new in MIGRATION:
            kind = git_cat_file(new)
            if kind != "commit":
                print(f"new SHA {new} is not a commit (got {kind})",
                      file=sys.stderr)
                print(f"restore from {backup_path}", file=sys.stderr)
                return 4
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO,
            capture_output=True, text=True, timeout=30).stdout.strip()
        print(f"integrity: ok; foreign keys: ok; HEAD {head[:12]}")
        for table, _c, ident, old, new in MIGRATION:
            print(f"  {table} {ident}: {old[:12]} -> {new[:12]} (commit)")
        print("migration complete; project 4 stays paused")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
