# CHANGELOG

## v0.1-open — 2026-12-01 (public research version)

- License: MIT (`LICENSE`, added 2026-12-01).
- Sanitized snapshot of the private AUTONOMOUS backup (base
  `local_runner` `38a2625`), published as the public research version
  with its own independent history (single commit). See
  `PUBLIC-RELEASE-NOTES.md` for the review and the removal list.
- Replaced: `test_p0_fixes.py:393` fixture value (obvious placeholder),
  `config.json` `ssk_machine_id` (placeholder), one machine id in
  `knowledge/arch-review/execution-options.md` (placeholder).
- Excluded from the public version: the real state snapshot
  (`state/state-snapshot-20261201.json`), the private backup's internal
  report (`docs/EMERGENCY-BACKUP-v0.1-REPORT.md`, contained private
  Drive IDs), the private Git history, and the pipeline `GOAL.md`.
- No architecture redesign, no core capability cut.

## v0.1 — 2026-12-01 (emergency backup, first effective backup)

- Base: `local_runner` at `38a2625` (`38a26256fc21015ac8caae12c57ef90b3d77ecb8`),
  31 commits of history preserved, working tree clean at export.
- New private repo `yunamexihuan/AUTONOMOUS` + Drive `AUTONOMOUS/Latest`
  recovery package `AUTONOMOUS-recovery-v0.1-38a2625-20261201.tar.gz`.
- Added: `README.md`, `AGENTS.md`, `RECOVERY.md`, `SECURITY.md`,
  `DEPENDENCIES.md`, `prompts/PROMPTS-INDEX.md`, `policies/POLICIES.md`,
  `configs/` templates, `scripts/verify-backup.sh`,
  `state/schema.sql` + desensitized `state/state-snapshot-20261201.json`,
  `knowledge/arch-review/` (5 docs),
  `knowledge/delivery-reports/AUTONOMOUS-V1.2-delivery-report.md`,
  `workflows/pipeline-ops-SKILL.md`, `docs/EMERGENCY-BACKUP-v0.1-REPORT.md`,
  `MANIFEST.sha256` (excludes itself).
- Content-level secret scan done before push (see `SECURITY.md`):
  1 reviewed redaction-test fixture (`test_p0_fixes.py:393`), 0 real
  credentials found, 0 emails in tracked files.
- Deliberately **not** in v0.1: full prompt-text extraction, the 15
  fault-knowledge pages, M2 continuous sync, M3 clean-room restore
  verification, product sources. Those are project-6 work.
