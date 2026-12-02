# RECOVERY.md — disaster recovery guide

Assume the worst: the Muse conversation, account, and cloud computer are
all gone. You have this public repo (see `PUBLIC-RELEASE-NOTES.md` for
what was reviewed and removed before publication). This guide restores
AUTONOMOUS's core capability from the public snapshot. It does **not**
restore any account, any credential, any private backup, or any product
source outside this repo.

## 0. Principles

- **$0 extra cash.** No paid service, no new subscription, no GitHub
  Actions (dormant — never trigger a workflow, including
  `workflow_dispatch`).
- **No secret is in this repo.** Every credential must be re-created
  by the owner in the new environment (section 5).
- **Restore paused.** After restoring state, everything stays paused
  until the environment is checked and the owner explicitly re-enables
  automatic construction. Never let a restore re-dispatch tasks or replay
  history on its own.

## 1. Prerequisites (verified versions at this snapshot)

- Python 3.12.3, Node v24.22.1, Go 1.25.0 (`go` at `~/.local/bin/go` on the
  old machine; put it on `PATH` in the new one).
- `ffmpeg` present on the old machine; `yt-dlp` and `wails` were **not**
  on `PATH` there — install them only if the product you restore needs them.
- Git + `gh` CLI (optional, for pushing your own fork).
- Full Python dependency list: `DEPENDENCIES.md` (`mcp==2.3.0`,
  `pydantic==2.14.4`, `httpx2==2.16.2`, `uvicorn==0.55.0`, …).
- **Test runner:** the full suite runs with the runner venv Python
  (`.venv/bin/python -m unittest discover -s . -p "test_*.py" -q`),
  334/334 passed in the 2026-12-02 capability inventory. System python3
  lacks the `mcp` module, so always use the venv Python. Full recovery
  verification still belongs in an authorized environment (M3 work).

## 2. Restore the code

```sh
git clone <this-public-repo-url> autonomous-dev
cd autonomous-dev
bash scripts/verify-backup.sh
```

That checks `MANIFEST.sha256` (which lists every tracked file **except
itself** — never add the manifest's own hash), the four core docs, and a
clean tree. If the manifest fails, trust nothing — stop and investigate.
There is no Drive recovery package in this public version; the private
full backup (including its Drive package) is separate and not public.

## 3. Set up the runner

1. Create the venv and install the pinned deps from `DEPENDENCIES.md`:
   `python3 -m venv .venv && .venv/bin/pip install -r <pinned list>`.
   The MCP server needs the `mcp` package (`mcp==2.3.0`); the system
   python3 alone cannot run the local-runner client — use the venv python.
2. Copy `configs/mcp-server.example.json` to your MCP client config and
   fill in the paths for **this** machine (repo path, venv python path).
   Do not copy absolute paths from the old machine blindly.
3. Copy `configs/cron-30min.example.md` into your scheduler (the old
   system used a 30-minute periodic wake-up, `local-runner-once-30m`,
   Asia/Shanghai, timeout 1800s). A resident daemon is **not** the design:
   the always-on guardian was proven unreliable (it died repeatedly), so
   periodic wake-ups from persisted state are the only supported mode.
4. `bash start_daemon.sh` equivalent: use the pipeline's
   `control_pipeline(action="ensure_alive")` via the local-runner client,
   never a hand-rolled systemd unit (they do not survive VM replacement;
   `/etc` is not persistent).

## 4. Restore the database

- Schema: `state/schema.sql` (8 tables: `projects`, `tasks`,
  `task_deps`, `task_replacements`, `events`, `model_health`,
  `progress_watch`, `project_ops`; `user_version` 10 at export).
- Import: create a fresh SQLite DB from `schema.sql` and start empty.
  No running-state snapshot is included in this public version — task
  prompts, event summaries, and evidence payloads were deliberately
  excluded, and the private snapshot's project names and aggregates
  were removed.
- Migration rule: never copy a live `state.db` file. Always use the
  SQLite backup API (`sqlite3.Connection.backup` / `sqlite3 .backup`)
  for a consistent snapshot, then desensitize before export.
- After import, set every project to `paused` / `autonomous_mode=0`
  until re-enabled (section 0).

## 5. Re-authorize models and execution (owner only, manual)

Nothing here is transferable. For each, the owner re-creates access in the
new environment with their own lawful accounts:

| Secret / access (names only — no values in this repo) | Where it lives |
|---|---|
| OpenCode Go API key (used via the secure surrogate path; `secrets.env` is only a fallback) | Secure credential store; see `configs/secrets-required.example.md` |
| Codex credentials (`~/.codex/auth.json` on the old VM) | Codex login on the new machine only; never copy `auth.json` to SSK or another machine |
| GitHub token (`gh` CLI / GitHub App) | `gh auth login` on the new machine |
| InstaBox API key (SSK machine control) | Secure credential store; the SSK machine id in `config.json` is a placeholder — supply your own |
| Gemini API key (if used) | Secure credential store |

SSK provider: see `configs/` templates and `docs/PIPELINE_PLAYBOOK.md`
for the provider wiring. Start/stop the SSK machine only from the new
coordinator, and stop it immediately after every task. Never hand SSK a
long-term credential.

## 6. Effective security policies (in force at export)

- Public research repo; the private full backup is separate and not
  public. No force-push to `main`; Draft releases only.
- $0 cash, Actions dormant, no expanded OAuth/API permissions, no
  platform-limit bypass, no reset-card redemption except the weekly-quota
  rule (redeem only when weekly quota is zero, earliest-expiring first).
- Budgets: OpenCode $5.00 soft / $6.50 hard per day; L2 $1.50/day;
  planning net 6/day, actual attempts max 12/day, refunds max 6/day,
  transport refunds max 3/day, refunds idempotent.
- Full list: `policies/POLICIES.md`, `SECURITY.md`, `MODEL_POLICY_V2.md`.

## 7. Known limitations (do not claim these are solved)

- Full prompt extraction is not done (prompts are inline in the runner).
- The 15 fault-knowledge pages are not written yet.
- No clean-room restore has been run end-to-end yet (M3).
- `unattended_until` in `config.json` was already past at export
  (`2026-11-30T08:00:00+08:00`); treat unattended windows as expired
  until the owner sets a new one.
- No running-state snapshot is included in this public version; start
  from the schema and build state fresh.
- Test suite verified with the runner venv Python
  (`.venv/bin/python -m unittest discover -s . -p "test_*.py" -q`),
  334/334 passed (2026-12-02 capability inventory).
