# AUTONOMOUS-Open — public technical research version

AUTONOMOUS is a periodic-wake autonomous development system: a user gives one
project goal, and the system understands it, plans it, builds it, tests it,
judges when it is good enough, and delivers it over hours or days while the
user's devices can be off. Muse is the long-term coordinator; the local
runner is the execution queue; SSK (an InstaBox machine) is the execution
node; GitHub is the code store. GitHub Actions is **not** an execution
resource (zero budget, permanently dormant).

This repository is the **public technical research version**. It is a
sanitized snapshot of the private AUTONOMOUS backup (base: `local_runner`
commit `38a2625`, 2026-12-01), published so other researchers and AIs can
directly read, analyze, and review the code. It has its own independent
history starting here — it does **not** inherit the private repo's Git
history. A private full backup exists separately and is not public.

See `PUBLIC-RELEASE-NOTES.md` for exactly what was reviewed, removed, and
replaced before publication.

## What is in this snapshot

- Full `local_runner` source at base commit `38a2625` (runner, watchdog,
  MCP server, CI/acceptance, Problem Solver, free-model pool, SSK provider).
- `docs/PIPELINE_PLAYBOOK.md` and the other runner docs, `MODEL_POLICY_V2.md`,
  `config.json` (model routing + budgets; the SSK machine id is a
  placeholder — supply your own).
- `knowledge/arch-review/` — the five architecture studies.
- `knowledge/delivery-reports/AUTONOMOUS-V1.2-delivery-report.md`.
- `workflows/pipeline-ops-SKILL.md` — the pipeline-ops working skill.
- `prompts/PROMPTS-INDEX.md` — where every effective Agent prompt lives,
  which program version it belongs to, and what it does (file-level index;
  prompts are inline strings in the runner at this snapshot).
- `policies/POLICIES.md` — budgets, permissions, model routing, execution
  rules that are actually in effect.
- `configs/` — templates only (MCP server, 30-minute cycle, secrets list).
  No real credentials anywhere in this repo.
- `state/schema.sql` — database schema only. The real running-state
  snapshot is **not** included (see `state/README.md`).
- `MANIFEST.sha256` — SHA-256 of every tracked file **except itself**.

## What is NOT in this public version

- Any real API key, token, cookie, session, or `.env` content. The one
  real-format test fixture in the private backup was replaced with an
  obvious placeholder (see `SECURITY.md`).
- Real running state: task contents, project names, event payloads, and
  the desensitized state snapshot from the private backup.
- Private Drive recovery-package links and IDs, and the private backup's
  internal report.
- Full prompt text extraction (prompts are still inline strings in the
  runner; see `prompts/PROMPTS-INDEX.md`).
- The 15 fault-knowledge pages, M2 continuous sync, and M3 clean-room
  restore verification — not yet built at this snapshot.
- Any product source (video workbench, Korean practice, timetable,
  running assistant) — separate products, not AUTONOMOUS itself.

## Use it (short version)

Read `RECOVERY.md` first. In short: clone this repo, set up Python 3.12 +
the `mcp` venv (`DEPENDENCIES.md`), copy the `configs/` templates and fill
in **your own** credentials, import the DB schema, and leave everything
**paused** until you have checked the environment. Restoring state must
never directly re-dispatch tasks or replay history. This is research code
from a live system, not a turnkey product: expect to adapt paths, models,
and credentials to your own environment.

## Safety

- License: MIT (see `LICENSE`).
- Never trigger GitHub Actions. Zero extra cash is the design constraint.
- Never force-push `main`. Releases are Draft only.
- See `SECURITY.md` and `AGENTS.md` before doing anything else.
