# PUBLIC-RELEASE-NOTES — AUTONOMOUS-Open v0.1 (2026-12-01)

## What this is

The public technical research version of AUTONOMOUS, a periodic-wake
autonomous development system (local runner + Muse coordinator + SSK
execution node). It is a sanitized snapshot of the private AUTONOMOUS
backup (base: `local_runner` commit `38a2625`, 2026-12-01), published so
other researchers and AIs can directly read, analyze, and review the
code. It has its own independent history starting here — it does **not**
inherit the private repo's Git history, and no architecture was redesigned
and no core technical capability was cut for publication.

A private full backup exists separately and is not public.

## What was reviewed before publication

Content-level scan of the full snapshot (not filename checks alone):

- Token patterns (`ghp_` / `gho_` / `sk-…` / `AKIA…` / `xox…`),
  quoted `api_key` / `access_token` assignments, email addresses,
  SSK machine ids, Drive links/IDs, personal names, and IP addresses.
- Results after sanitization: 0 token patterns, 0 real emails, 0 Drive
  links/IDs, 0 real machine ids. The remaining regex hits were reviewed
  and are benign: one file-path fragment (`…@2h.md`, not an email),
  the word "Gmail" (a service name), `127.0.0.1` loopback test fixtures,
  and `/home/hatch` example paths from the reference VM.

## What was removed or replaced

| Item | Handling in this public version |
|---|---|
| `test_p0_fixes.py:393` real-format `sk-…` test fixture | Replaced with the obvious placeholder `sk-test-redacted-0123456789abcdef`; the redaction test still exercises redaction. Original value not reproduced here. |
| `config.json` `ssk_machine_id` (real InstaBox machine id) | Replaced with `YOUR_SSK_MACHINE_ID`. |
| `knowledge/arch-review/execution-options.md` machine id | Replaced with `m_YOUR_SSK_MACHINE_ID`. |
| `state/state-snapshot-20261201.json` (real project names + live queue aggregates) | Removed. Schema only (`state/schema.sql`); see `state/README.md`. |
| `docs/EMERGENCY-BACKUP-v0.1-REPORT.md` (private Drive folder/file IDs and links) | Excluded. Provenance is summarized here instead. |
| Private Git history (31 commits) | Not inherited. This repo starts with a single public snapshot commit. |
| Private repo's `GOAL.md` (pipeline working state) | Not included. |
| Third-party assets | Only assets the owner has the right to publish are included (own code, own docs, own skill copies). Product sources (video workbench, Korean practice, timetable, running assistant) were never in the backup and are not here. |

## What was kept in full

Runner source, watchdog, MCP server, CI/acceptance + allowlist,
Problem Solver, free-model pool, SSK provider, model routing and
budgets, architecture studies, delivery report V1.2, pipeline-ops
skill, prompts index (file-level), policies, config templates, DB
schema, dependency list. No core capability was removed.

## Correspondence with the private backup

- Private backup base: `local_runner` `38a2625` (2026-12-01).
- This public snapshot: same base file set, sanitized as above, one
  independent commit. Future effective technical improvements may be
  synced here after a public review — they are not synced automatically.

## Verification

- `bash scripts/verify-backup.sh` passes (manifest + 4 core docs +
  clean tree + no secret-named tracked file).
- `MANIFEST.sha256` lists every tracked file except itself.
- 305/305 is a **historical** pipeline report at `38a2625`, not a
  result of this release. Local `pytest` was missing at snapshot time.
- GitHub Actions: none in this repo, dormant by design, $0.
