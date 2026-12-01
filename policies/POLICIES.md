# POLICIES — actually in effect at v0.1 export (2026-12-01, base `38a2625`)

Source of truth in code: `config.json`, `MODEL_POLICY_V2.md`,
`free_model_pool.json`. This file is a readable summary; if it disagrees
with those, the code wins and this file must be corrected.

## Budgets ($0 extra cash; GitHub Actions dormant)

- OpenCode list cost: **$5.00 soft / $6.50 hard per day**.
- L2 planning audit: **$1.50/day**.
- Output / progress fuse: $0.50 threshold (see `config.json`).
- The daily GLM call cap the user cancelled (`max_glm53_calls_per_day=5`)
  stays cancelled. Never restore it under another name.

## Dynamic planning quota (final rules, 2026-12-01)

- Net consumption: **6/day**. Actual planning attempts absolute max:
  **12/day**. Cumulative refunds: **6/day**. Transport-failure refunds:
  **3/day**.
- Successful planning rounds are counted honestly; they are **not** an
  independent 6-round gate.
- Refunds are idempotent (`plan_refund` events keyed by attempt id);
  a productive round refunds the attempt, not the round.
- Actual attempts, net consumption, and model calls are three distinct
  numbers. Producing tasks is not producing product results.

## Model routing

- Free first: `hy4-flash-free` → `beam-free` (both verified $0 cost);
  `hungerg-free` verified but not in the default ladder (higher prompt
  token cost); `iceman-contributor-free` HTTP 400, unusable.
- Fallback: `deepseek-v4.1-flash`. Expensive models (`glm-5.3` etc.)
  only when the user names them; never for recon / repo reading /
  high-frequency work.
- Construction: Codex `gpt-6.2-sol`; heavy fallback `gpt-6.2-astra`
  (gated, max 1 per task, only inside the unattended window).
- L1 audit: `hy4-flash-free` → `beam-free` → `deepseek-v4.1-flash` →
  Codex `gpt-6-luna`. L2: `glm-5.3` single call per batch.
- Free-pool freshness: 24h probe (`free_pool.py`).
- `glm-5.3-flash` is not on the account; L1 falls back to Codex
  `gpt-6-luna` directly.
- Codex quota fallback (user rule): when Codex is exhausted, use free
  API models first for simple work, then agreed paid models
  (`deepseek-v4.1-flash` → `glm-5.3`, glm daily limit 5).

## Execution and safety gates

- Pipeline is serial: one project at a time. Asset-protection sync is
  the exception — it runs independently of any product project's
  `ALL_DONE` state.
- Construction `gpt-6.2-sol`; L0 scope violations self-heal via free
  models, **never** trigger Astra; final verdict also Sol.
- Sol retries exhausted (3): inside the window → Astra as final arbiter,
  max 1 per task (breakthrough plan / narrow scope / skip with reason);
  outside the window → `blocked` for a human.
- Codex 429 / quota: record `codex_rate_limited`, do not consume a
  retry, back off for the cooldown. Never spin in place.
- Acceptance: split by task; front-loaded blockers become their own
  tasks first. Never retry the same doomed full-suite acceptance.
  Controlled-capability authorization (2026-12-01) + exact-match
  allowlist (`ci_verify_allowlist` in `config.json`, 16 entries at export).
- CI provider is SSK (`ci_provider: "ssk"`, `allow_mock_ci: false`).
  Acceptance identity hash (`accept_id`) prevents cross-claiming.
- Fault classes: CODE / ENV / TRANSPORT / RESOURCE. Non-code faults keep
  the candidate, re-trigger acceptance on the same version, do not re-send
  the coder; 3 non-code failures on one commit → `blocked`.
- Deliveries: only whitelisted files + evidence are staged back
  (`return/`); no empty commits for no-diff runs.
- GitHub: private by default for backups; this public research version
  is the reviewed exception — never publish unreviewed material. No
  force-push to `main`, dev + PR +
  Actions-green before merging to `main` — except Actions is currently
  **dormant with $0 budget**, so that step is suspended, not skipped
  silently. Releases are Draft only. Check for leaks and large files
  before every push.

## Codex reset cards

Redeem only when the **weekly** quota hits zero, earliest-expiring first.
The 5-hour quota only resets naturally. (Card 1 expired 2026-12-01 04:01;
card 2 expires 2026-12-02 05:40 — see the Codex-burn anchor in the old
workspace, not in this repo.)

## Unattended operation

- 24-hour natural unattended run approved 2026-12-01 14:14; ordinary
  technical decisions are handled internally, no GPT relay. Only new cash,
  expanded permissions, sensitive data, irreversible actions, explicit
  platform limits, or major product-direction conflicts go to the user.
- `unattended_until` in `config.json` was already past at export
  (`2026-11-30T08:00:00+08:00`) — treat it as expired until reset.
- The user's questions about progress are bystander curiosity, not
  approval, not a stop order.
