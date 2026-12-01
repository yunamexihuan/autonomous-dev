"""Deterministic pre-dispatch environment preflight (P0-05 §3).

Minimal on purpose: no environment manager, no platform. A task may
declare the tools it needs (see ``env_requires`` in the task contract);
before the first model call for that task, every declared tool must be
present at the declared version, the workdir must exist and be writable,
and both the workdir filesystem and /tmp must have enough free space.

An environment failure is classified, never retried blindly: the task is
marked blocked with an ``ENV_BLOCKED`` error, zero model requests are
made, no coding retry is consumed, and no Sol/Astra escalation is
triggered. After the environment is fixed, the task is reopened with one
explicit operation (``resolve_blocked`` retry); the ``env_blocked``
event stays in the history as evidence.

Only the standard library is used. Version checks run the declared tool
binary itself (a trusted local CLI such as ``wails3`` or ``node``), never
model-generated code.
"""
import os
import shutil
import subprocess
from pathlib import Path

# Free-space floors. The bindings task needs a ~10MB /tmp repo copy;
# the tests task copies the whole frontend plus an npm cache into /tmp,
# which is what filled the 512MB tmpfs in P0-04.
TMP_MIN_FREE_MB = 250
CWD_MIN_FREE_MB = 100
VERSION_TIMEOUT_SEC = 30

# Disk-full markers. Only these (not the wider ENV_FAILURE_MARKERS in
# runner.py) skip a coding retry after a verify failure: a "Cannot find
# module" in test output can be a real bug in the code under construction,
# but "No space left on device" is never a code bug.
DISK_FAILURE_MARKERS = (
    "No space left on device",
    "ENOSPC",
    "no space left",
    "Disk quota exceeded",
)


def disk_failure(detail):
    """Return the first disk-full marker found in ``detail``, or None."""
    lowered = (detail or "").lower()
    for marker in DISK_FAILURE_MARKERS:
        if marker.lower() in lowered:
            return marker
    return None


def ensure_user_bin_on_path():
    """Prepend the standard per-user bin dirs to PATH for this process.

    Tools installed for the user (go, wails3, codex, ...) live in
    ~/.local/bin, but a cron/daemon environment often starts with a
    minimal PATH that lacks it, so the preflight reports them missing
    even though they are installed. This is an environment robustness
    fix, not a preflight bypass: the preflight still verifies each
    declared tool (and its version); this only makes the lookup see
    the standard location. Returns the dirs actually prepended.
    Idempotent: a dir already on PATH is not added twice.
    """
    added = []
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    home = Path.home()
    for candidate in (home / ".local" / "bin", home / ".local" / "go" / "bin"):
        if candidate.is_dir() and str(candidate) not in parts:
            parts.insert(0, str(candidate))
            added.append(str(candidate))
    if added:
        os.environ["PATH"] = os.pathsep.join(parts)
    return added


def check_tool(req, path=None):
    """Check one declared tool.

    ``req`` is ``{"tool": <bare name>, "version": <substring, optional>,
    "version_arg": <arg, default "--version">}``. The version is an exact
    substring match against the tool's own version output (``wails3
    version`` prints ``v3.0.0-alpha2.106``; ``node --version`` prints
    ``v24.22.1``). Returns an error string, or None when the tool is
    present at the declared version.
    """
    tool = req.get("tool", "")
    if not isinstance(tool, str) or not tool or "/" in tool or tool in (".", ".."):
        return f"invalid tool declaration: {tool!r}"
    exe = shutil.which(tool, path=path)
    if exe is None:
        return f"tool missing: {tool}"
    want = req.get("version")
    if want:
        arg = req.get("version_arg", "--version")
        try:
            out = subprocess.run([exe, arg], capture_output=True, text=True,
                                 timeout=VERSION_TIMEOUT_SEC)
            text = out.stdout + out.stderr
        except Exception as exc:  # noqa: BLE001 - report, don't crash dispatch
            return f"tool {tool}: version check failed: {exc}"
        if want not in text:
            return (f"tool version mismatch: {tool} wants {want!r}, "
                    f"got {text.strip()[:120]!r}")
    return None


def check_workspace(cwd, tmp_min_free_mb=TMP_MIN_FREE_MB,
                    cwd_min_free_mb=CWD_MIN_FREE_MB):
    """Check the workdir exists, is writable, and both filesystems have
    enough free space. Returns an error string, or None."""
    p = Path(cwd)
    if not p.is_dir():
        return f"workdir missing: {cwd}"
    if not os.access(p, os.W_OK):
        return f"workdir not writable: {cwd}"
    for label, where, need in (("workdir", p, cwd_min_free_mb),
                               ("tmp", Path("/tmp"), tmp_min_free_mb)):
        try:
            free_mb = shutil.disk_usage(where).free // (1024 * 1024)
        except OSError as exc:  # noqa: BLE001 - report, don't crash dispatch
            return f"disk check failed for {label}: {exc}"
        if free_mb < need:
            return f"disk low: {label} has {free_mb}MB free, need {need}MB"
    return None


def preflight(requires, cwd, path=None):
    """Run the full preflight for a task. Returns an error string, or
    None when the environment is ready. ``requires`` is the task's
    ``env_requires`` list (possibly empty); ``path`` overrides PATH for
    tool lookup (tests only)."""
    for req in requires or []:
        err = check_tool(req, path=path)
        if err:
            return err
    return check_workspace(cwd)
