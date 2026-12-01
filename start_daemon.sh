#!/bin/sh
set -eu
export PATH="$HOME/.local/bin:$HOME/.local/go/bin:$PATH"
cd "$(dirname "$0")"
if [ "$(python3 watchdog.py status)" != stopped ]; then exit 0; fi
# Prefer the systemd service (P0-03 03F): it owns the cgroup, so a watchdog
# death kills the orphan runner with it and restarts exactly one daemon
# set. A manual start bypasses that supervision, so it is only a fallback
# when systemd is unavailable or the unit does not exist.
if command -v systemctl >/dev/null 2>&1 && systemctl cat local-runner.service >/dev/null 2>&1; then
    systemctl start local-runner.service || true
    sleep 1
    if [ "$(python3 watchdog.py status)" != stopped ]; then exit 0; fi
fi
setsid python3 "$PWD/watchdog.py" </dev/null >/dev/null 2>&1 &
