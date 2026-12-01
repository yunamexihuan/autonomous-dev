# 30-minute periodic wake-up — template

The old system used a 30-minute periodic wake-up (`local-runner-once-30m`,
timezone Asia/Shanghai, timeout 1800s). There is no resident daemon by
design: the always-on guardian was proven unreliable, so the runner wakes
up, does one bounded cycle, and exits. Persisted state lives in SQLite
(`state.db`) and Git.

Template (adapt the scheduler call to your platform — Muse cron, systemd
timer, or any scheduler you control; do not invent a new daemon):

- Every 30 minutes: run one pipeline cycle via the local-runner client:
  `control_pipeline(action="ensure_alive")` (or the equivalent
  `once` entrypoint in `runner.py` / `start_daemon.sh`).
- Timeout: 1800s per cycle. Cycle deadline constraints apply to
  git/gh/verify subprocesses.
- On cycle end: the daemon must exit. Do not leave a resident process.
- After a VM replacement: re-create the schedule from this template;
  the schedule itself is not stored in the repo.
- M2 continuous sync reuses this same 30-minute cycle: on each wake-up,
  check for reviewed effective changes and sync them to GitHub + Drive.
  No change → no upload. Failure → keep a pending-sync state and retry
  next cycle. Never let a sync failure stop product development.
