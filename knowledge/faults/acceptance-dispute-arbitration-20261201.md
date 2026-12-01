# Acceptance-contract dispute: the pipeline forced a disputed contract onto its own replacement (M3, 2026-12-01)

## Phenomenon

M3 ([M3-U4b] restore `startModulePipelineTranslate`) exposed a gap one
level deeper than repeated failure. The advisor had already diagnosed
the acceptance contract itself as wrong, the planner had accepted the
diagnosis, but the system still forced the disputed contract onto the
replacement task:

- The replacement task 29a8-0 carried a prompt that said "Do not use
  occurrence counters (>=3 or >=6) as acceptance" while its own
  `verify_cmd` required exactly those grep counts (`>= 3` occurrences
  of `startModulePipelineTranslate`, `>= 6` of `taskId:`). Prompt and
  contract contradicted each other inside the same task.
- The prompt also demanded enumerating "six module launch branches"
  sharing a "helper/switch". The call graph (verified against HEAD
  `e3544c2`) has no six-branch enumeration and no shared launch
  helper: the page has exactly 2 translation entry points (lines 188,
  247) and `beginModuleRun` only sets React run state.
- 29a8-0 failed L0 verify 3 times (events 733/735/737). The dispute was
  opened (event 745, `replan_requested=0`, `ACCEPTANCE_DISPUTE`
  marker). The planner, already in flight, then created a fresh
  standalone task fe3c with the identical disputed `verify_cmd` anyway
  (event 749 correctly refused the *replacement* link, but the fresh
  task bypassed the dispute entirely). fe3c was dispatched 7 minutes
  after the dispute opened; its coder produced exactly the fix the
  call graph prescribes (pipeline import, both call sites with
  `taskId`, `taskID` passed at line 243), and the candidate was then
  killed by a scope-judge `HTTPError: HTTP Error 400` (infrastructure,
  not a scope verdict) and rolled back. The dispute had stopped the
  replacement link, not the retries.

## Root cause

1. **Replacement inherits the acceptance contract by default.**
   The planner's replacement path overrides a replacement's
   `verify_cmd` with the blocked task's (runner.py, `_plan`): the
   original's command is "the validated, allowlisted one", and letting
   a model invent a new command once produced unsafe commands. That
   rule is correct for ordinary replans and exactly wrong when the
   contract itself is the thing under dispute.
2. **The dispute was tracked per task id, not per contract.** The
   marker lived on 29a8-0 (`replan_requested=0` + `ACCEPTANCE_DISPUTE`
   in `last_error`). A fresh task id with the same `verify_cmd` was
   invisible to it.
3. **`_open_acceptance_dispute` assumed the task was already blocked.**
   It set the marker but not the status. fe3c was pending, so flagging
   it left it dispatchable until its status was fixed by hand.
4. **Advisor evidence was not fully persisted.** The second advisor
   diagnosis for 29a8-0 survives only as a 200-character event summary
   (event 741); the three L0 failures' `task_evidence` tails record
   only `verify exit=1`, not which verify segment failed.

## Fix (local_runner `fce867c` + `6411f2e`)

- `arbitrate_contract(client, evidence)`: reuses the Astra
  final-arbiter call path (`coder_heavy`, stage `final`) and the
  `{action, reason, narrow}` verdict shape. The arbiter must answer
  five questions from the evidence (does the quantity requirement
  match the business function; can the legitimate sites cover all
  branches; is there a real omission; do contract and construction
  conflict; how to verify the real goal). `fix` + `narrow.verify_cmd`
  proposes the corrected contract; `fix` + empty `narrow` upholds the
  contract with a concrete fix for the coder.
- `_contract_questioned` / `_lineage_prior_contract_questioned` /
  `_maybe_open_dispute`: when an advisor diagnosis questions the
  contract **and** a prior diagnosis in the lineage already did, open
  a controlled dispute instead of replanning. Two independent
  diagnoses doubting the contract is the concrete evidence that opens
  the process.
- `_open_acceptance_dispute` now forces `status='blocked'`.
- `dispatch_project` refuses a pending task whose `verify_cmd`
  matches an open `ACCEPTANCE_DISPUTE` marker in the same project
  (`_disputed_contract_task`), flags it disputed instead, and counts
  that as work done so no planning runs in the same cycle. Clearing
  the markers on resolution lifts the guard automatically.
- The default inheritance rule is unchanged: replacement tasks still
  inherit the acceptance contract, and coders never modify their own
  acceptance. Only a disputed contract enters this process.

## Arbitration outcome (M3)

- Evidence: call graph verified by hand against HEAD (0 pipeline
  occurrences, 5 `taskId:` lines, 2 translation entries, no
  helper/switch, cancel covers only asr/burn); L1 rejections (four
  rounds, "only 2 occurrences"); L0 failures (segment undetermined);
  fe3c candidate observed at 3/7 counts before rollback; both advisor
  diagnoses (one truncated, one summary-only — recorded as gaps).
- Astra verdict: `fix`. The counts are not equivalent to business
  coverage (one import + two calls is already 3 lines; 5 existing
  `taskId:` + one fixed entry reaches 6). Two call sites cover all
  translation paths. Real omissions: both entries still use the
  simple version, local translate does not pass the same taskID to
  page and backend, cancel lacks a translate branch. New acceptance:
  `cd frontend && npx tsc --noEmit && npm test` with behavioral
  regression tests (each entry's pipeline `task_id` equals the run
  ID; cancel carries the same ID; proofread ordering preserved).
- Independent Codex advisor (gpt-6.2-sol) agreed point by point,
  including the identical `verify_cmd` text.
- Landing note: the arbiters' exact command is **not** in
  `ci_verify_allowlist`, so SSK acceptance would refuse it with
  `CI_VERIFY_NOT_ALLOWED`. The landed command is the allowlisted
  equivalent `cd frontend && npm ci && npx tsc --noEmit && npm test`
  (M1's form), same verification content plus a clean install. The
  planner's inheritance override cannot produce this; the replacement
  (repair-5, `e5252e9c-0`) was created directly with the corrected
  contract under the two-arbiter authorization, superseding both
  disputed tasks, with T0's dependency migrated to it.

## Verification

- Regression tests: 332/332 (10 `TestAcceptanceDispute` cases: phrase
  detection, skip, open, second-diagnosis trigger, first-diagnosis
  no-trigger, arbiter verdict parse, unparseable skip, open forces
  blocked, contract match/mismatch, dispatch refusal with no code
  event).
- Production: dispute blocked the replacement (event 749,
  `replaces_ignored`); fe3c flagged and blocked; repair-5 pending
  with the corrected contract and the dispatch guard returning False
  for it; T0 dependency migrated.

## Boundaries / open items

- The dispatch guard keys on exact `verify_cmd` string equality with
  a disputed task in the same project. A reworded-but-equivalent
  disputed contract would not match.
- `task_evidence` still does not record which verify segment failed;
  advisor diagnoses are still truncated in `last_error` / event
  summaries. Both gaps are recorded in the arbitration evidence
  package, not fixed here.
- The two arbitration calls (Astra 32.2 s, Sol 19.1 s) ran on Codex
  quota with no dollar cost, but neither call's `list_cost` was
  recorded in the DB (Astra's event row was lost when the driver
  crashed before commit; Sol's event 755 has `list_cost` NULL).
