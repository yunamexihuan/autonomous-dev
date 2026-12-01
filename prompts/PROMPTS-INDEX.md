# PROMPTS-INDEX — where the effective Agent prompts live (v0.1)

Status: **index only**. At base commit `38a2625` the effective prompts are
**inline strings in the runner code, not separate files and not named
constants**. A grep for `PLANNER_PROMPT|CODER_PROMPT|REVIEWER_PROMPT|
SYSTEM_PROMPT|ADVISOR_PROMPT|PROBLEM_SOLVER_PROMPT` across tracked
`.py` files returns **0 named constants**. Full prompt-text extraction is
project-6 work; do **not** assume any prompt below exists as a file, and
do not run the system from a prompt file until that extraction has passed
regression acceptance.

## How this index was built

File-level grep only (`git grep -l -i 'prompt' -- '*.py'`), no prompt text
was copied here. Locations below are the files that contain prompt
construction or prompt fixtures at `38a2625`.

## Effective (runtime) prompt locations

| Prompt / role | Original location (base `38a2625`) | Notes |
|---|---|---|
| Planner prompt (builds the next batch of tasks; carries the persistent replan + done state after `38a2625`) | `runner.py` | Inline; the planner prompt was fixed in `38a2625` to carry persistent `blocked` + done state instead of one-shot replan events. Related: `db.py` (plan quota / refund events), `test_dynamic_quota.py`, `test_p0_fixes.py` |
| Coder prompt (Codex `gpt-6.2-sol` construction; L0 scope gate, `verify_cmd`) | `runner.py`, `llm_clients.py` | Inline; construction is `codex exec -m <MODEL> -s <SANDBOX> --skip-git-repo-check`. L0 violations self-heal via free models; Astra is gated (see `policies/POLICIES.md`). |
| Reviewer / L1 prompt (per-task review; free → glm → high-tier Sol) | `runner.py`, `llm_clients.py` | Inline; tasks ≤30 lines that did not touch test files skip L1. |
| L2 batch audit prompt (direction audit + next batch of 6–8 tasks) | `runner.py` | Inline; `glm-5.3` single call per batch (L2 budget $1.50/day). |
| Problem Solver prompt (autonomous troubleshooting; Codex as on-demand advisor with structured requests, evidence-checked) | `runner.py` | Inline; see `test_problem_solver.py`. Only genuinely external decisions go to the user. |
| Free-model pool probe prompts (`free_pool.py`) | `free_pool.py` | Inline; probes confirm which `-free` models answer (24h freshness). |
| Acceptance / capability prompts (allowlist, `verify_cmd` templates) | `capabilities.py`, `ci.py` | Inline; allowlist + controlled-capability authorization (2026-12-01). |

## Fixtures (not runtime prompts)

Test files containing prompt fixtures (used only by tests):
`test_autonomous_v1.py`, `test_autonomous_v1_2.py`,
`test_dynamic_quota.py`, `test_p0_03.py`, `test_p0_04.py`,
`test_p0_05_env.py`, `test_p0_fixes.py`, `test_p1_01a_proxy.py`,
`test_problem_solver.py`, `test_ssk_wiring.py`, `test_step4b.py`,
`test_step4c.py`, `test_step4d.py`, `test_step4e.py`, `test_step4f.py`,
`test_step4g.py`, `test_step4h.py`, `test_step4i.py`,
`acceptance_step2.py`, `update_p0_04_verifies.py`, `db.py` (prompt
columns in the tasks table — the stored prompts themselves are **not**
exported in v0.1).

## Policies and strategies that shape the prompts

- `MODEL_POLICY_V2.md` (free-pool dynamic routing, L2 glm→deepseek,
  Sol-first for high-value tasks, Reviewer free→glm→high-tier Sol,
  Astra gating, five budget numbers).
- Dynamic planning quota R1–R5 (commits `94faf01`, `38a2625`): net 6/day,
  actual attempts max 12/day, refunds max 6/day, transport refunds max
  3/day, refunds idempotent (`plan_refund` events keyed by attempt id),
  success rounds counted honestly with no independent 6-round gate.
- `docs/PIPELINE_PLAYBOOK.md`, `docs/blocked-diagnosis-20261201.md`,
  `docs/plan-quota-review-20261201.md`.

## What project 6 must do next (not in v0.1)

1. Extract each runtime prompt verbatim into `prompts/<role>.md` with:
   original location, program version, current effective text, function,
   call conditions, related policy, and revision history.
2. Verify the extracted text matches the running code (no drift).
3. Only then consider making the program read prompts from files — as an
   independent code change with regression acceptance.
