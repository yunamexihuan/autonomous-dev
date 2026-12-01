# Strategy failure: Problem Solver never asked for help on repeated L1 rejections (M3, 2026-12-01)

## Phenomenon

M3 ([M3-U4b] restore `startModulePipelineTranslate`) failed four times
with the same root cause, and the system never called an advisor, an
arbiter, or changed strategy:

- 01a-M3 (original): L1 rejected — only 2 `taskId:` occurrences, verify
  requires at least 6.
- c28f-1 (repair-2): L1 rejected — same, 2 vs 6.
- 58aa-0 (repair-3): L1 rejected — only 2 `startModulePipelineTranslate`
  calls, verify requires at least 3.
- 52fa-0 (repair-4): L1 rejected — both counts short (2 vs 3, 2 vs 6).

Each failure produced a deterministic replan with the rejection text as
guidance; each replacement coder made the same mistake (wiring only 2 of
6 branches). The only advisor event on 2026-12-01 before the fix was for
a D5 task, never for M3.

## Root cause (structural)

`consult_advisor` was bound only to the `code_verify` branch of
`_problem_solve_one`. The `code_audit` branch (L1 rejected) always took
the deterministic replan path with no model call, on the assumption that
"the rejection text already states the defect precisely". That holds for
a first occurrence. It does not hold when the same defect recurs: the
rejection text names the symptom (a count), not why the coder keeps
missing the same branches.

A second gap: a replacement task gets a new id, and the guard only
compares a task's own last `problem_solve` event. Nothing carried the
failure history across the replacement lineage, so each repair looked
like a first failure.

## Fix (local_runner 87260b8)

- `_lineage_ids(db, task_id)`: walks `task_replacements` backwards
  (new -> old), so a replacement inherits its ancestors' evidence.
- `_error_tokens(err)`: specific identifier tokens (filenames,
  CamelCase / snake_case identifiers), generic words removed. Two
  failures sharing such a token talk about the same code.
- `_strategy_failed(db, task, kind, last_error)`: true when the same
  kind already hit the lineage and the errors share a specific token,
  or the same kind recurred twice (the repetition itself is the
  signal). First occurrence is not a strategy failure.
- `_problem_solve_one` checks strategy failure before the kind
  branches, for every kind (not just code_audit). On a repeat it
  consults the advisor (free pool first, then Sol) with the lineage
  history and five diagnostic questions (why the coder repeats the
  incomplete fix; did it get complete context; are all branches
  located; is the task too big to split; does the quantity check match
  the real business call path). The advisor's diagnosis becomes the
  replan guidance. No advisor answer means defer, not another
  identical replan.
- The planner's blocked-task guidance excerpt is raised 300 -> 600
  chars so the advisor diagnosis reaches the replacement task.

Astra gate unchanged. No new framework, no resident agent. Reuses the
existing Problem Solver, advisor ladder, arbiter, model routing, and
`task_replacements` history.

## Production validation (M3, 2026-12-01)

- 52fa-0 was recognised as a strategy failure (same `code_audit` root
  cause, 4th occurrence in the lineage). Advisor consulted:
  beam-free (empty) then deepseek-v4.1-flash (diagnosis).
- Advisor diagnosis: the file genuinely has only 2 legitimate
  `startModulePipelineTranslate` sites — the six branches share a
  helper/switch, so the >=3/>=6 counters are proxies that do not match
  the real call graph; the threshold drifts between 3 and 6; a stale
  `taskI*` field in the prompt; the coder never received the enumerated
  branch list or the current call-site line numbers.
- Replacement task 29a8-0 ([M3-U4b-repair-4R]) was generated with a
  changed prompt: enumerate the six branches by module kind first, pass
  the existing run/task identifier per actual branch site, keep the
  shared helper/switch intact, do not duplicate calls in shared
  helpers, do not invent a new identifier field, do not use occurrence
  counters as acceptance.
- Open tension: the replacement's `verify_cmd` still enforces >=3 / >=6
  counts while its prompt forbids duplicating helper calls. If the
  advisor is right that only 2 translate sites are legitimate, this
  task will fail L1 again on the translate count and the strategy
  check will fire a fifth time. Outcome pending next cycle.

## Regression tests

8 new `TestStrategyFailure` cases in `test_problem_solver.py`
(first occurrence, lineage detection, kind mismatch, token mismatch,
two priors, advisor replan, advisor defer, first-occurrence
determinism). Full suite 322/322.

## Lesson

Help-seeking must depend on whether the current strategy works, not on
which fixed error class the failure belongs to. A new task id must not
zero the failure history. The cost of one advisor call (free pool
first) is far below the cost of another identical failed cycle.
