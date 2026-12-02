# CHANGELOG

## v0.9-open — 2026-12-02 (D-batch: planning-quota governance fixes)

- Synced from the private AUTONOMOUS backup v0.9 (base `local_runner`
  `e6a7f36`, 1 commit past the first v0.9 base `9451b92`):
  `9451b92` D-batch: D1 unified counters, D2 classified plan failures,
  D3 first-takeover overview, D4 precheck guard, pre-release check;
  `e6a7f36` Test: build the planted fake key at runtime in
  `test_pre_release_check`.
- Synced files: `runner.py`, `test_step4e.py`,
  `test_d1_counting.py`, `test_d2_plan_failure_events.py`,
  `test_d3_first_takeover.py`, `test_d4_planning_failures.py`,
  `test_pre_release_check.py`, `scripts/pre-release-check.sh`,
  `scripts/pre-release-allowlist.txt`.
- D1 unified counters / D2 classified plan failures / D3 first-takeover
  overview / D4 precheck guard: same fixes as the private v0.9 (see the
  private CHANGELOG); independent acceptance tests `test_d1_counting`
  3/3, `test_d2_plan_failure_events` 4/4, `test_d3_first_takeover` 3/3,
  `test_d4_planning_failures` 3/3.
- Pre-release check (new, `scripts/pre-release-check.sh` +
  `scripts/pre-release-allowlist.txt`): public releases are now gated by
  a deterministic, fail-closed scan of the actual to-be-pushed tree.
  This sync was stopped once by that gate (fail-closed, nothing pushed):
  4 secret-pattern hits — 2 prose quotations of the old fictional
  fixture (`SECURITY.md:55`, `PUBLIC-RELEASE-NOTES.md:33`, now
  `<redacted>`) and 2 literal fake keys in `test_pre_release_check`
  (now assembled at runtime). The gate re-ran clean on the actual
  to-be-pushed tree before this push (exact values 0, secret patterns 0
  after allowlisting the fictional fixture, `config.json`
  `ssk_machine_id` confirmed as the `YOUR_SSK_MACHINE_ID`
  placeholder). Scan evidence kept in the sync report; no true values
  are reproduced here.
- Regression evidence: full suite 353/353 passed at base `e6a7f36`
  (verified by the parent orchestrator before this sync; not re-run
  inside this sync). A credible full-suite regression on the synced
  tree itself is still pending suitable resource conditions, as noted
  since v0.8.

## v0.8-open — 2026-12-02 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.8 (base `local_runner`
  `30191c6`, 1 commit past v0.7 base `41a07c7`):
  `30191c6` test: replace high-entropy-looking sk- fixture with clearly
  fictional value (user-authorized 2026-12-02).
- Synced files: `test_p0_fixes.py`.
- Fixture replacement: `test_p0_fixes.py:393` in `test_t15` now uses the
  `sk-` prefix followed by the word "test" repeated nine times — clearly
  fictional by construction (no entropy). Correction to the v0.7-open
  note: the previous value was a sequential-alphabet string, not a
  33-char placeholder, and the v0.6 scan claim of "0 sk- hits" was
  inaccurate (the fixture was present in the public HEAD). Test
  semantics preserved: the value still matches the redaction pattern,
  so the redaction assertion (`[redacted]` present, secret absent)
  still exercises the same path.
- Public review (new rule — full-tree scan of the actual to-be-pushed
  content, not RELEASE-NOTES claims): real machine id 0; long `sk-`
  pattern 1 hit (the new fictional fixture, by design); `ghp_`/`gho_`
  key formats 0; Bearer tokens 0; real emails 0 (one regex hit is the
  `interval@2h.md` cron filename, not an email); Drive web links 0;
  known Drive folder IDs 0; real personal names 0; `AKIA` /
  `xox` patterns 0. `config.json` `ssk_machine_id` confirmed as the
  `YOUR_SSK_MACHINE_ID` placeholder. Scan evidence kept in the sync
  report; no true values are reproduced here.
- Regression evidence (honest): `test_p0_fixes` in isolation 25/25
  passed, including t15. A credible full-suite regression has not
  completed as valid acceptance yet (full-suite runs fluctuated on
  environmental grounds); pending suitable resource conditions.

## v0.7-open — 2026-12-02 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.7 (base `local_runner`
  `41a07c7`, 1 commit past v0.6 base `ecdb9c5`, plus doc-only `abeeb4b`/`aa116cc`
  already captured in staging as `5f474b6`/`7401fc6`):
  `41a07c7` config: add d469 TAP acceptance entry (floor 202, new-file >=6).
- Synced files: `config.json`.
- d469 TAP acceptance entry: TAP output (`node --test --test-reporter=tap`) with
  lower-bound checks (`# pass ≥ 202`, `# fail 0`, `# skipped 0`, `# todo 0`,
  independent ModuleTaskId test `≥ 6`) plus the build check (`npm run build` +
  `test -s dist/index.html`) replaces the disproven exact `# tests 196` /
  `# pass 196` counts; 202 is the current regression baseline, not a fixed total.
  The entry also uses an `rm -rf` trap for cleanup (the old `find -delete` trap
  left a 413MB /tmp dir, filling the 512MB tmpfs).
- Public review: redaction scan of the changed files; `config.json`
  `ssk_machine_id` is the `YOUR_SSK_MACHINE_ID` placeholder (0 real machine
  ids in the public tree). `test_p0_fixes.py:393` fixture remains the obvious
  33-char placeholder (sequential letters).
- Recovery note updated: `RECOVERY.md` no longer says pytest is missing —
  the full suite runs with the runner venv Python
  (`.venv/bin/python -m unittest discover -s . -p "test_*.py" -q`),
  334/334 passed in the 2026-12-02 capability inventory.
- Regression 334/334 (re-run 2026-12-02; no code changed in this sync).

## v0.6-open — 2026-12-02 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.6 (base `local_runner`
  `ecdb9c5`, 1 commit past v0.5 base `e7e472c`):
  `ecdb9c5` config: record production TAP acceptance entry (T0-3, user-authorized 2026-12-02).
- Synced files: `config.json`.
- TAP acceptance entry: TAP output (`node --test --test-reporter=tap`) with
  lower-bound checks (`# pass ≥ 202`, `# fail 0`, `# skipped 0`, `# todo 0`,
  independent ModuleTaskId test `≥ 6`) replaces the exact `# tests 196` /
  `# pass 196` counts; 202 is the current regression baseline, not a fixed total.
- Public review: redaction scan of the changed files; fix: `config.json`
  `ssk_machine_id` in the public tree still carried the real InstaBox machine
  id although the v0.5 release notes claimed replacement — replaced with
  `YOUR_SSK_MACHINE_ID` in v0.6-open (scan now finds 0 real machine ids).
  `test_p0_fixes.py:393` fixture remains the obvious placeholder.
- Recovery note updated: `AGENTS.md` no longer says pytest is missing —
  the full suite runs with the runner venv Python
  (`.venv/bin/python -m unittest discover -s . -p "test_*.py" -q`),
  334/334 passed in the 2026-12-02 capability inventory.
- Regression 334/334 (inventory re-run 2026-12-02; no code changed in this sync).

## v0.5-open — 2026-12-02 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.5 (base `local_runner`
  `e7e472c`, 2 commits past v0.4 base `6411f2e`):
  `2473ac0` Acceptance prerequisite check: reject git-dependent SSK verify commands before dispatch.
  `e7e472c` Free model pool refresh (2026-12-01 re-confirmation).
- Synced files: `capabilities.py`, `runner.py`, `config.json`,
  `test_capabilities.py`, `free_model_pool.json`.
- Added: `knowledge/faults/acceptance-env-no-git-20261202.md`
  (SSK work copies never contain .git, so git-dependent verify
  commands are rejected before dispatch; T0 and d469 contracts
  revised to git-free forms).
- Regression 334/334 (332 + 2 new `RequiresGitMetadataTests`).

## v0.4-open — 2026-12-01 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.4 (base `local_runner`
  `6411f2e`, 2 commits past v0.3 base `87260b8`):
  `fce867c` Problem Solver: acceptance-contract dispute detection and arbitration.
  `6411f2e` Problem Solver: dispute covers the contract, not just the task id.
- Added: `knowledge/faults/acceptance-dispute-arbitration-20261201.md`
  (M3 dispute: the advisor diagnosed the acceptance contract as
  wrong, the planner accepted it, but the replacement inherited the
  disputed verify_cmd; a planner already in flight created a fresh
  task with the same contract; arbitration by Astra + independent
  Codex advisor; corrected contract is tsc + behavioral tests).
- Public review: scanned the changed files for machine IDs, GitHub
  usernames, real names, emails, Drive IDs, instabox domain, Bearer
  tokens, and `sk-`/`ghp_` patterns — 0 real hits (2 pattern matches,
  both the pre-existing config key `l1_skip_max_diff_lines`, a false
  positive). No product source, no live state, no credentials.

## v0.3-open — 2026-12-01 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.3 (base `local_runner`
  `87260b8`, 1 commit past v0.2 base `6301f78`):
  `87260b8` Problem Solver: detect strategy failure across the
  replacement lineage and escalate to the advisor.
- Added: `knowledge/faults/strategy-failure-advisor-escalation-20261201.md`
  (M3 four-round same-root-cause failure, advisor never called,
  lineage-aware detection, production validation, open tension).
- Public review: scanned the changed files for machine IDs, GitHub
  usernames, real names, emails, Drive IDs, instabox domain, Bearer
  tokens, and `sk-`/`ghp_` patterns — 0 hits. No product source, no
  live state, no credentials.

## v0.2-open — 2026-12-01 (public research version sync)

- Synced from the private AUTONOMOUS backup v0.2 (base `local_runner`
  `6301f78`, 2 commits past v0.1 base `38a2625`):
  `20d3aac` Problem Solver iterates blocked tasks instead of LIMIT 1;
  `6301f78` env-recovery guard + append-only acceptance evidence
  (DB v11, `task_evidence` table).
- Added: `test_evidence_chain.py` (new),
  `knowledge/faults/d5-deadlock-env-guard-evidence-chain-20261201.md`
  (D5 root cause, T0 deadlock chain, env-guard fix, evidence chain).
- Public-release review for this sync (2026-12-01): scanned the synced
  diff for machine IDs, account names, emails, Drive IDs, API keys and
  tokens — 0 blockers found. No new redactions needed beyond the v0.1
  set. Excluded as before: real state snapshot, private internal
  report, private Git history, pipeline `GOAL.md`.
- Regression tests: 314/314 (3 new env-guard, 5 new evidence-chain).

## v0.1-open — 2026-12-01 (public research version)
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
