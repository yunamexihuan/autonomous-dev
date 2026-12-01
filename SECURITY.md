# SECURITY.md — safety and trust boundaries

## Trust model

- This repo is the **public technical research version** of AUTONOMOUS.
  Anyone may read it. A private full backup exists separately and is
  not public; do not publish private backup material (Drive links and
  IDs, real running state, real credentials) here.
- Nothing in this repo is a credential. Anyone who restores from it
  must supply their own lawful credentials (see `RECOVERY.md` section 5).
- Do not copy platform-internal hidden instructions, restricted assets,
  or authentication data into this repo. Do not bypass any platform
  account limit or safety mechanism to obtain them.

## What must never be committed

Real API keys, tokens, cookies, login sessions, `.env`, `secrets.env`,
`auth.json`, private keys (`.pem` / `.key`), government or account ID
numbers, dates of birth, or private contact details of any person.
Also excluded: live `state.db` / WAL files, `logs/`, `ssk-work/`,
`ci-runs/`, `.venv/`, `node_modules/`, model binaries (`.bin` / `.gguf`).

## Content-level security review (public release, 2026-12-01)

The private snapshot was scanned before publication, and the public
snapshot was re-scanned after sanitization. Filename checks alone were
**not** accepted as proof:

- Hard-coded token patterns (`ghp_` / `gho_` / `sk-…` / `AKIA…` /
  `xox…`): **0 in the public snapshot** (1 match in the private
  snapshot — see below — replaced before publication).
- Quoted `api_key` / `access_token` / `secret_key` assignments: **0**.
- Email addresses: **0 real addresses** (1 regex hit is a file-path
  fragment `…@2h.md`, not an address).
- `secrets.env` / `.env` anywhere: **0**.
- SSK machine id: **replaced with a placeholder** (was present in
  `config.json` and one architecture doc).
- Drive links / IDs: **0** (the private backup's internal report,
  which contained them, is excluded from this repo).
- Real running state: **excluded** (state snapshot with real project
  names and queue aggregates removed; schema only).

### Reviewed hit 1 (private snapshot only — replaced here)

- Location in the private backup: `test_p0_fixes.py:393`.
- What it is: the test `test_t15_invalid_schema_evidence_and_redaction`
  puts a `sk-…`-shaped string into a task prompt as `api_key=<value>` and
  then asserts the system **redacts** it from stored evidence
  (`assertNotIn(secret, …summary)` and `assertIn("[redacted]", …)`).
  It is a redaction-test fixture, never sent to any API.
- Why it was judged a fixture, not a live credential: length 39 characters
  (a real OpenAI secret key of that era is `sk-` + 48 = 51); it ends in
  `6789`; it exists only inside that redaction test.
- Handling in **this public version**: the value was replaced with the
  obvious placeholder `sk-test-redacted-0123456789abcdef`, so the test
  still exercises redaction without publishing a real-format string.
  The original fixture value is **not** reproduced in this repo.
  (In the private backup it was kept as-is and recorded; if the owner
  recognises the original string as a real key, it must be rotated.)

### Other reviewed hits (all benign)

- `llm_clients.py:333` — code: `add_header("Authorization", "Bearer " +
  key)` where `key` is a runtime variable. No hard-coded secret.
- `test_insta_client.py:193` — fixture `"Bearer test-…"`. Safe.
- `ci.py:305` — comment containing the word "passwordless" (sudo).
  Safe.
- `test_capabilities.py:67-68`, `test_ssk_provider.py:408,434` —
  blocklist / path-traversal test inputs (`/etc/passwd`, `secret.test.ts`).
  Safe.
- `knowledge/arch-review/platform-capabilities.md` — one regex "email"
  hit that is actually a file path fragment (`…@2h.md`), not an address.
  Safe.

Extra files added in v0.1 (5 arch-review docs, 1 delivery report, 1 skill
copy) were scanned the same way: 0 token-pattern matches, 0 real emails.

## Operational boundaries (in force)

- $0 extra cash. GitHub Actions dormant — never trigger a workflow.
- No expanded OAuth / API permissions. No reset-card redemption except:
  redeem only when the weekly Codex quota is zero, earliest-expiring
  first; the 5-hour quota only resets naturally.
- Codex credentials live only on the coordinator VM; never copy
  `auth.json` to SSK or any other machine.
- SSK gets no long-term credential; stop the machine immediately after
  every task.
- After any restore, stay paused until the environment is checked and the
  owner explicitly re-enables automatic construction.
- Never ask the user for a password, key, or verification code in chat.
