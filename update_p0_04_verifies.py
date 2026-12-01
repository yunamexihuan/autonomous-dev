"""P0-04 §7: update project-4 task verify_cmds in the production DB.

- ce060b2b...-0 (bindings): strengthen the verify to check the actual
  generated artifacts (ASRReadiness class block with 6 fields +
  createFrom, NeedsAttentionView "task_id", UsageSummary consistency),
  not just a text marker.
- ce060b2b...-3 (tests) and d469fd12...-5 (final): add the ownership
  check [ -O "$d" ] to the find -delete trap (P0-04 §6).

Each new verify_cmd is validated with llm_clients.contract() before it
is written. Run from ~/workspace/local_runner.
"""
import sqlite3
import sys

import llm_clients as llm

DB = "state.db"

BINDINGS_VERIFY = (
    "test -f frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q '\"ffmpeg_available\"'"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q '\"whisper_cpp_available\"'"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q '\"faster_whisper_available\"'"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q '\"model\"'"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q '\"model_installed\"'"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q '\"missing_items\"'"
    " && sed -n '/export class ASRReadiness/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts"
    " | rg -q 'static createFrom'"
    " && sed -n '/export class NeedsAttentionView/,/^}/p'"
    " frontend/bindings/video-toolkit/internal/application/product/models.ts"
    " | rg -q '\"task_id\"'"
    " && ( ! rg -q 'GetUsageSummary' frontend/bindings"
    " || rg -q 'export class UsageSummary'"
    " frontend/bindings/video-toolkit/internal/presentation/wails/models.ts )"
    " && git diff --check HEAD -- frontend/bindings"
)

# The two trap verifies: insert the ownership check [ -O "$d" ] before
# the find -delete, per P0-04 §6.
OLD_TRAP = "trap 'find \"$d\" -mindepth 1 -delete; rmdir \"$d\"' EXIT"
NEW_TRAP = "trap '[ -O \"$d\" ] && find \"$d\" -mindepth 1 -delete; rmdir \"$d\"' EXIT"


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # 1. Bindings task.
    row = cur.execute(
        "SELECT title,tier,prompt,allowed_files_json,verify_cmd FROM tasks"
        " WHERE id='ce060b2b9380470f99b63f3234f8ab8f-0'").fetchone()
    if row is None:
        print("bindings task missing")
        return 1
    item = dict(title=row["title"], tier=row["tier"], prompt=row["prompt"],
                allowed_files=__import__("json").loads(row["allowed_files_json"]),
                verify_cmd=BINDINGS_VERIFY)
    llm.contract(item)  # raises on an invalid verify
    print("bindings verify: contract OK")
    cur.execute("UPDATE tasks SET verify_cmd=? WHERE id='ce060b2b9380470f99b63f3234f8ab8f-0'",
                (BINDINGS_VERIFY,))

    # 2. The two trap verifies.
    for tid in ("ce060b2b9380470f99b63f3234f8ab8f-3",
                "d469fd1218304d5b82495b4517edac34-5"):
        row = cur.execute(
            "SELECT title,tier,prompt,allowed_files_json,verify_cmd FROM tasks"
            " WHERE id=?", (tid,)).fetchone()
        if row is None:
            print(tid, "missing")
            return 1
        if OLD_TRAP not in row["verify_cmd"]:
            print(tid, "trap pattern not found; verify_cmd unchanged")
            print("  current:", row["verify_cmd"][:160])
            return 1
        new_verify = row["verify_cmd"].replace(OLD_TRAP, NEW_TRAP)
        item = dict(title=row["title"], tier=row["tier"], prompt=row["prompt"],
                    allowed_files=__import__("json").loads(row["allowed_files_json"]),
                    verify_cmd=new_verify)
        llm.contract(item)  # raises on an invalid verify
        print(tid, "trap verify: contract OK")
        cur.execute("UPDATE tasks SET verify_cmd=? WHERE id=?", (new_verify, tid))

    conn.commit()
    print("committed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
