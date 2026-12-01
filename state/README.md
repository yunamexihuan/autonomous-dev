# State — public version

This folder contains **only** `schema.sql` (table definitions for the
`local_runner` SQLite state: 8 tables — `projects`, `tasks`, `task_deps`,
`task_replacements`, `events`, `model_health`, `progress_watch`,
`project_ops`; `user_version` 10 at the private snapshot).

The real running-state snapshot from the private backup
(`state-snapshot-20261201.json`) is **not** included in this public
version: it contained real project names and live queue aggregates,
which are private project data. No task prompts, event summaries,
evidence payloads, or credentials were ever in the public snapshot.

To start from scratch: create a fresh DB from `schema.sql` (see
`RECOVERY.md`), leave every project `paused` / `autonomous_mode=0`
until the environment is checked, and never copy a live `state.db`
file — always use the SQLite backup API and desensitize before export.
