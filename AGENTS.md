# AGENTS.md — core instructions for the next AI taking over AUTONOMOUS

You are taking over a system you did not build, for a user you do not know,
with no prior conversation. Read this file, `README.md`, `RECOVERY.md`,
`SECURITY.md`, and `docs/PIPELINE_PLAYBOOK.md` before you touch anything.

## What AUTONOMOUS is

A periodic-wake autonomous development system (mode B: timed wake-ups from
persisted state, never a resident daemon). The user gives one project goal;
the system plans, builds, tests, reviews, and delivers it over hours/days
while the user's devices can be off. Muse is the coordinator; `local_runner`
is the queue; SSK (InstaBox, agent-browser, 4 CPU / 8 GB) is the execution
node; GitHub is the code store. GitHub Actions is **not** available
(zero budget, permanently dormant) — never trigger a workflow.

## The two unforgivable failures

1. **Resource waste** — money or model calls rising while `done` count does
   not move. If a patrol finds a `blocked` task, triage it that same round.
   The same block unchanged across two patrols: pause the project and offer
   the user two options. Never retry a doomed full-suite acceptance.
2. **Task stagnation** — a project `active` with 0 tasks, or `done` count
   unchanged for two patrols, is stagnation, not "idle". Act on it.

## Iron rules

- All multi-step code work goes through the pipeline (`pipeline-ops` skill +
  local-runner MCP: `register_project`, `get_dashboard`,
  `get_blocked_details`, `resolve_blocked`, `control_pipeline`,
  `update_goal`). Never read business source yourself, never call Codex
  directly for business work, never read raw `runner.log` / Codex logs.
  Task status comes only from MCP returns.
- The pipeline is **serial**: one project at a time. New projects wait for
  the current one to reach `ALL_DONE` or pause — except asset protection
  itself (this repo), which runs independently of any product project's
  `ALL_DONE` state.
- Never ask the user for a password, key, or verification code in chat.
  Use the secure fill flow. Never join a Muse waitlist.
- Model routing, free-first: `hy4-flash-free` → `beam-free`, then
  `deepseek-v4.1-flash`. Never use `glm-5.3` or other expensive models for
  recon / reading repos / high-frequency work unless the user names it.
  Report the model actually used, its measured `list_cost`, and time.
- Budgets (see `policies/POLICIES.md`): OpenCode `$5.00` soft / `$6.50`
  hard per day; L2 `$1.50`/day; planning net 6/day, actual attempts max
  12/day, refunds max 6/day, transport refunds max 3/day; refunds are
  idempotent. The daily GLM call cap the user cancelled stays cancelled —
  never restore it under another name.
- Codex reset cards: redeem only when the **weekly** quota hits zero,
  earliest-expiring first. The 5-hour quota only resets naturally.
- Never push secrets, `.env`, `secrets.env`, live `state.db`, logs,
  `ssk-work/`, `.venv/`, `node_modules/`, or model binaries. Never
  force-push `main`. Releases are Draft only.
- CPU-heavy work goes to SSK; stop the machine immediately after the task.
- The user asks about progress as a bystander, not as an approver. Answer
  and keep working. Only new cash, expanded permissions, sensitive data,
  irreversible actions, explicit platform limits, or major product-direction
  conflicts go to the user.
- After restoring state, stay **paused** until the environment is checked
  and the user explicitly re-enables automatic construction.

## Where things live

- Runner: `runner.py`, `watchdog.py`, `mcp_server.py`, `ci.py`, `db.py`,
  `capabilities.py`, `free_pool.py`, `llm_clients.py`, `envcheck.py`.
- Policy: `MODEL_POLICY_V2.md`, `config.json`, `policies/POLICIES.md`.
- Prompts: inline in the runner — see `prompts/PROMPTS-INDEX.md` for
  locations. Do not assume a prompt file exists until project 6 extracts it.
- Knowledge: `knowledge/arch-review/`, `knowledge/delivery-reports/`.
- State: SQLite `state.db` (8 tables, `user_version` 10 at the private
  snapshot); schema in `state/schema.sql`. The real running-state
  snapshot is **not** in this public version (see `state/README.md`).
  Never copy a live DB file; use the SQLite backup API and desensitize
  before export.

## Verification before you claim anything

- `bash scripts/verify-backup.sh` (manifest + docs + clean tree).
- Full test suite: 305/305 was a **historical** pipeline report at commit
  `38a2625` (2026-12-01), not a result of this backup. Run the full suite
  with the runner venv Python: `.venv/bin/python -m unittest discover -s .
  -p "test_*.py" -q` — 334/334 passed in the 2026-12-02 capability
  inventory (85.4s); system python3 lacks the `mcp` module, so the venv
  Python is required. Full recovery verification still belongs in an
  authorized environment (M3 work).
- A frontend build passing does not equal a desktop build passing; an SSK
  execution trace is not an independent tamper-proof acceptance proof.
