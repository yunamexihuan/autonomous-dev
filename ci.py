"""Asynchronous acceptance interface (AUTONOMOUS-V1 §7).

The provider contract is: trigger -> run identity -> poll -> terminal
result. A cycle triggers acceptance for a committed task, persists the
run identity, and exits; a later wake polls the run and persists the
result, which then drives the Reviewer or the next fix attempt.

The mock provider records runs as JSON files under STATE/ci-runs and
executes the task's verify_cmd with a scrubbed environment when polled,
so the async shape (trigger, exit, poll later, persist result) is real
even though no remote system is involved yet. The mock never receives
model credentials: the verify environment drops every variable whose
name contains TOKEN, KEY, SECRET, AUTH, PASSWORD, COOKIE, SESSION or
CREDENTIAL.

The GitHub Actions provider is a real implementation, not a stub:
it dispatches the verify-only workflow and polls its runs. It refuses
(CI_NOT_CONFIGURED) until github_repo is configured and the user has
authorised the upload, and it never receives a Codex auth file or a
proxy token. The workflow file is not inside any task's allowed_files,
and verify_cmd comes from the task row (set by the planner), not from
repository content the model could have edited.

Run identity: for GitHub the local id is the stable key "gh:<commit_sha>";
the numeric run id is resolved at poll time by matching the workflow
run whose run-name contains the commit sha (the workflow sets
run-name: verify <commit_sha>). So a cycle that dies after dispatching
but before persisting anything can claim the existing run on the next
wake instead of dispatching a second one. The same claim-first rule
applies to the mock provider (claim scans the run files by
(task_id, commit_sha), including terminal runs).
"""
import fnmatch
import hashlib
import json
import os
import shutil
import stat
import subprocess
import time
import uuid
from pathlib import Path

import capabilities
import llm_clients
from db import CFG, STATE
from llm_clients import Failure

SCRUB_SUBSTRINGS = ("TOKEN", "KEY", "SECRET", "AUTH", "PASSWORD",
                     "COOKIE", "SESSION", "CREDENTIAL")


def _runs_dir(state=None):
    d = Path(state or STATE) / "ci-runs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _scrubbed_env():
    env = {k: v for k, v in os.environ.items()
           if not any(s in k.upper() for s in SCRUB_SUBSTRINGS)}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("HOME", str(Path.home()))
    return env


def claim(state, task_id, commit_sha):
    """Adopt an existing mock run for (task_id, commit_sha), or None.

    A cycle that dispatched a run and then died before persisting
    ci_run_id must claim the run it already created, never trigger a
    second one. A terminal success is preferred (the work is already
    accepted); otherwise a pending/running run is adopted and polled.
    """
    best = None
    for path in _runs_dir(state).glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if rec.get("task_id") != task_id or rec.get("commit_sha") != commit_sha:
            continue
        if rec.get("status") == "success":
            return rec["run_id"]
        if rec.get("status") in ("pending", "running") and best is None:
            best = rec["run_id"]
    return best


def trigger(state, project_id, task_id, commit_sha, verify_cmd, cwd):
    """Create a queued run and return its id. Idempotent per
    (task_id, commit_sha): an existing non-terminal run is reused, so a
    repeated wake never triggers the same acceptance twice.
    Note: the mock provider does NOT enforce the controlled acceptance
    set -- it is a test double for the orchestration (trigger -> poll ->
    done). The gate lives on the real dispatch paths (ssk_trigger,
    github_trigger), which is what production uses."""
    runs = _runs_dir(state)
    for path in runs.glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if (rec.get("task_id") == task_id and rec.get("commit_sha") == commit_sha
                and rec.get("status") in ("pending", "running")):
            return rec["run_id"]
    run_id = "ci-" + uuid.uuid4().hex[:12]
    rec = {"run_id": run_id, "project_id": project_id, "task_id": task_id,
           "commit_sha": commit_sha, "verify_cmd": verify_cmd, "cwd": str(cwd),
           "status": "pending", "exit_code": None,
           "failure_class": None,
           "stdout_tail": [], "stderr_tail": [],
           "created_at": time.time(), "updated_at": time.time()}
    (runs / f"{run_id}.json").write_text(json.dumps(rec))
    return run_id


def poll(state, run_id):
    """Return the run record. A pending run is executed now (mock: the
    verify_cmd runs locally with a scrubbed environment) and its
    terminal result stored; a terminal run is returned as stored, so
    polling is safe to repeat across wakes and processes."""
    path = _runs_dir(state) / f"{run_id}.json"
    if not path.is_file():
        raise Failure(f"CI run not found: {run_id}")
    rec = json.loads(path.read_text())
    if rec["status"] not in ("pending", "running"):
        return rec
    rec["status"] = "running"
    path.write_text(json.dumps(rec))
    try:
        if capabilities.is_capability_spec(rec["verify_cmd"]):
            # 结构化能力规格：控制层用 subprocess / 程序内检查执行，不拼 shell。
            spec = capabilities.parse_capability_spec(rec["verify_cmd"], rec["cwd"])
            evidence = capabilities.execute_capability(spec, rec["cwd"])
            rec["exit_code"] = 0
            rec["stdout_tail"] = [f"CAPABILITY_PASS {evidence}"]
            rec["stderr_tail"] = []
            rec["status"] = "success"
        else:
            done = subprocess.run(["/bin/sh", "-c", rec["verify_cmd"]],
                                  cwd=rec["cwd"], timeout=300,
                                  env=_scrubbed_env(),
                                  capture_output=True, text=True,
                                  errors="replace")
            rec["exit_code"] = done.returncode
            rec["stdout_tail"] = done.stdout.splitlines()[-15:]
            rec["stderr_tail"] = done.stderr.splitlines()[-15:]
            rec["status"] = "success" if done.returncode == 0 else "failure"
            if done.returncode != 0:
                rec["failure_class"] = "CODE_FAILURE"
    except capabilities.Failure as exc:
        rec["exit_code"] = 1
        rec["stdout_tail"] = []
        rec["stderr_tail"] = [f"capability: {exc}"]
        rec["status"] = "failure"
        rec["failure_class"] = "CODE_FAILURE"
    except subprocess.TimeoutExpired:
        rec["exit_code"] = 124
        rec["stdout_tail"] = []
        rec["stderr_tail"] = ["mock CI: verify timed out after 300s"]
        rec["status"] = "failure"
        rec["failure_class"] = "RESOURCE_FAILURE"
    rec["updated_at"] = time.time()
    path.write_text(json.dumps(rec))
    return rec


def acceptance_id(project_id, commit_sha, verify_cmd):
    """Stable acceptance identity (V1.2 §5).

    One identity per (project, candidate commit, acceptance config).
    Two tasks on the same commit with different verify commands get
    different identities, so they can never claim each other's CI run.
    The id is a hash, never the command text, so nothing about the
    acceptance config leaks into run names beyond the hash.
    """
    raw = f"{project_id}:{commit_sha}:{verify_cmd}".encode()
    return "vrf-" + hashlib.sha256(raw).hexdigest()[:10]


def _gh(*args, input_text=None):
    """Run `gh api ...` and parse its JSON output. No token is passed
    here: gh uses the user's own stored authentication. A missing gh
    binary or a failed call is a configuration failure, never a
    silent skip."""
    try:
        # V1.2 §5: the 60s gh cap is also bounded by the cycle
        # deadline, so a gh call started late in a cycle cannot
        # overrun it.
        done = subprocess.run(["gh", "api", *args], input=input_text,
                              capture_output=True, text=True,
                              timeout=llm_clients.cycle_timeout(60))
    except FileNotFoundError:
        raise Failure("CI_NOT_CONFIGURED: gh CLI is not installed; "
                      "GitHub Actions acceptance needs it") from None
    except subprocess.TimeoutExpired:
        raise Failure("CI_NOT_CONFIGURED: gh api timed out") from None
    if done.returncode != 0:
        raise Failure("CI_NOT_CONFIGURED: gh api failed: "
                      + (done.stderr or done.stdout or "unknown error")[:300])
    try:
        return json.loads(done.stdout) if done.stdout.strip() else {}
    except ValueError:
        raise Failure("CI_NOT_CONFIGURED: gh api returned non-JSON output") from None


def _gh_status(run):
    """Map a GitHub workflow-run record to our terminal vocabulary."""
    if run.get("status") == "completed":
        return "success" if run.get("conclusion") == "success" else "failure"
    return "pending"


def github_claim(repo, commit_sha, workflow, accept_id=None):
    """Find the verify-workflow run for this acceptance identity, or None.

    The workflow sets run-name to "verify <commit_sha> <accept_id>", so
    the run is identifiable by its displayTitle even when the numeric
    run id was never persisted. When accept_id is given, a run must
    carry it: two tasks on the same commit with different acceptance
    configs never claim each other's run. Without accept_id (legacy
    callers) the commit alone is the match. Returns a run record in
    the same shape as poll().
    """
    data = _gh(f"repos/{repo}/actions/runs?per_page=20")
    for run in data.get("workflow_runs", []):
        if run.get("path") != f".github/workflows/{workflow}":
            continue
        title = run.get("displayTitle") or ""
        if accept_id:
            if accept_id not in title:
                continue
        elif commit_sha and commit_sha not in title:
            continue
        status = _gh_status(run)
        local_id = f"gh:{accept_id}" if accept_id else f"gh:{commit_sha}"
        return {"run_id": local_id, "gh_run_id": run.get("id"),
                "status": status,
                "exit_code": 0 if status == "success" else (1 if status == "failure" else None),
                "stdout_tail": [],
                "stderr_tail": ([f"conclusion: {run.get('conclusion')}"]
                                if status == "failure" else []),
                "created_at": run.get("created_at")}
    return None


def github_trigger(repo, task_id, commit_sha, verify_cmd, workflow, project_id=None):
    """Claim-first dispatch (V1.1 §6, V1.2 §5).

    The acceptance command must be in the controlled set
    (ci_verify_allowlist in config.json) when one is configured; an
    unlisted command is refused, never dispatched. If a verify run
    already exists for this acceptance identity (a previous cycle
    dispatched it and died before persisting anything), adopt it and
    return the stable local id "gh:<accept_id>" without dispatching
    again. Otherwise dispatch the workflow with the commit, the
    acceptance command and the acceptance id as inputs; the numeric
    run id is resolved by github_poll on the next wake.
    """
    allowlist = CFG.get("ci_verify_allowlist")
    if allowlist and verify_cmd not in allowlist:
        raise Failure("CI_VERIFY_NOT_ALLOWED: verify command is not in the controlled "
                      "acceptance set (ci_verify_allowlist); extend the list deliberately, "
                      "never dispatch a model-generated command unchecked")
    accept_id = acceptance_id(project_id if project_id is not None else "", commit_sha, verify_cmd)
    claimed = github_claim(repo, commit_sha, workflow, accept_id)
    if claimed is not None:
        return claimed["run_id"]
    repo_info = _gh(f"repos/{repo}")
    ref = repo_info.get("default_branch") or "main"
    _gh(f"repos/{repo}/actions/workflows/{workflow}/dispatches",
        "-f", f"ref={ref}",
        "-f", f"inputs[commit_sha]={commit_sha}",
        "-f", f"inputs[verify_cmd]={verify_cmd}",
        "-f", f"inputs[accept_id]={accept_id}")
    return f"gh:{accept_id}"


def github_poll(repo, commit_sha, workflow, accept_id=None):
    """Poll the verify run for this acceptance identity. No run yet means the
    dispatch has not materialised on GitHub: still pending, keep
    waiting (do not re-dispatch from here; the trigger path owns
    dispatching)."""
    claimed = github_claim(repo, commit_sha, workflow, accept_id)
    if claimed is None:
        local_id = f"gh:{accept_id}" if accept_id else f"gh:{commit_sha}"
        return {"run_id": local_id, "status": "pending",
                "exit_code": None, "stdout_tail": [], "stderr_tail": []}
    return claimed


# ---------------------------------------------------------------------------
# SSK provider (AUTONOMOUS-V1.3)
#
# The SSK (an InstaBox machine) is the execution environment: it builds,
# tests and renders. Muse stays the trusted control layer. The provider
# reuses this module's contract (trigger -> run identity -> poll ->
# terminal result), the run-record store under STATE/ci-runs, the
# acceptance identity, the ci_verify_allowlist gate and the claim-first
# rule. It is NOT wired into runner.py: there is no "ssk" branch in the
# orchestrator's provider selection, so production cannot select it by
# config. Enabling it needs a deliberate runner change and approval.
#
# Trust model (V1.3 section 3): the SSK runs as a user with passwordless
# sudo and docker-group membership, so nothing that comes back from the
# machine is trusted as fact on its own: not status.json, not the PID
# file, not tool hashes, not test logs, not a self-reported exit code.
# They are coordination signals and preliminary diagnostics. The trusted
# layer records its own task identity, dispatch time, input hash,
# transfer receipts and external platform state, and it computes the
# final diff itself from the files it pulls back. Every terminal result
# carries verified=False and trust="unconfirmed": the SSK's claim is
# evidence, never a verdict. Candidate code never controls the
# acceptance rules or the trusted layer's state.
#
# Transport: the provider talks to the machine only through a transport
# object (machine_state, ensure_running, exec_cmd, push_folder,
# pull_folder, read_file, list_files, stop_machine). The real transport
# (SubprocessSSKTransport) drives the InstaBox connector client.py; it
# never receives model credentials, GitHub tokens or a Codex auth file.
# Tests inject a fake transport and an isolated STATE directory, so no
# test starts the real machine or executes real candidate code.
# ---------------------------------------------------------------------------

SSK_RUN_PREFIX = "ssk:"
SSK_REMOTE_ROOT = "/data/workspace/ci"
SSK_MAX_FILE_BYTES = 10 * 1024 * 1024
SSK_MAX_TOTAL_BYTES = 100 * 1024 * 1024
SSK_MAX_RUNTIME_SEC = 1800
SSK_PUSH_RETRIES = 1
SSK_REQUIRED_TOOLS = ("git", "node", "npm", "setsid", "nohup")
SSK_EVIDENCE_FILES = ("run.sh", "verify.sh", "verify.py", "setup.sh", "status.json",
                      "stdout.log", "stderr.log", "setup.log",
                      "allowed_files.txt")
SSK_DENY_COMPONENTS = {".git", ".env"}
SSK_DENY_SUFFIXES = (".pem", ".key")
SSK_DENY_BASENAMES = {"auth.json", "credentials.json", "credentials",
                      "token.json", ".netrc"}
SSK_RUN_SCRIPT = """#!/bin/sh
# ssk-run.sh -- provider-owned runner. Coordination only: what it writes
# (status.json, logs, exit code) is the machine's own claim, not trusted
# evidence. It runs the allowlisted verify.sh, never anything else.
# An optional setup.sh (dependencies the verify needs, e.g. npm ci)
# runs first; a setup failure ends the run before the verify.
cd "$(dirname "$0")" || exit 2
# Stage the return payload: only the allowed (candidate) files plus the
# run evidence. The trusted layer pulls return/, never the whole
# workdir, so node_modules, caches and build intermediates cannot
# inflate the artifact pull past the size cap (V1.3 trial §3).
stage_return() {
  rm -rf return && mkdir -p return
  if [ -f ./allowed_files.txt ]; then
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      if [ -f "./$f" ]; then
        mkdir -p "return/$(dirname "$f")"
        cp "./$f" "return/$f" 2>/dev/null || true
      fi
    done < ./allowed_files.txt
  fi
  for e in status.json stdout.log stderr.log setup.log run.sh verify.sh setup.sh allowed_files.txt; do
    [ -f "./$e" ] && cp "./$e" "return/$e" 2>/dev/null || true
  done
}
printf '{"state":"running","started_at":%s}\\n' "$(date +%s)" > status.json
if [ -f ./setup.sh ]; then
  /bin/sh ./setup.sh >setup.log 2>&1
  ec=$?
  if [ "$ec" -ne 0 ]; then
    printf '{"state":"done","exit_code":%s,"setup_failed":true,"finished_at":%s}\\n' "$ec" "$(date +%s)" > status.json
    stage_return
    exit 0
  fi
fi
/bin/sh ./verify.sh >stdout.log 2>stderr.log
ec=$?
# Build artifacts are not candidate changes and must not inflate the
# artifact pull past the size cap: a setup step such as npm ci installs
# node_modules into the workdir (140MB in the D2 trial, over the 100MB
# cap), and the pull would be refused even though the verify passed.
# Remove them after the verify; the verdict (ec) is already captured.
find . -type d -name node_modules -exec rm -rf {} + 2>/dev/null || true
printf '{"state":"done","exit_code":%s,"finished_at":%s}\\n' "$ec" "$(date +%s)" > status.json
stage_return
"""


class SubprocessSSKTransport:
    """Real SSK transport: drives the InstaBox connector client.py.

    Every method raises Failure with an SSK_* prefix on a transport
    error, so the provider can map it to a terminal or retryable
    outcome. Long file transfers use a longer HTTP timeout; every
    other call is short by design (the 45s client timeout is the
    bound, and the provider never issues a long synchronous exec).
    """

    def __init__(self, client_path=None, http_timeout=45, exec_timeout=30):
        if client_path is None:
            client_path = (Path.home() / "workspace" / "custom-connectors"
                           / "custom.instabox" / "bin" / "client.py")
        self.client_path = str(client_path)
        self.http_timeout = http_timeout
        self.exec_timeout = exec_timeout

    def _run(self, args, timeout, env_extra=None):
        env = dict(os.environ)
        env["INSTABOX_HTTP_TIMEOUT"] = str(self.http_timeout)
        env["INSTABOX_EXEC_TIMEOUT"] = str(self.exec_timeout)
        if env_extra:
            env.update(env_extra)
        try:
            done = subprocess.run(
                ["python3", self.client_path, *args],
                capture_output=True, timeout=timeout, env=env)
        except FileNotFoundError:
            raise Failure("SSK_TRANSPORT_FAILED: instabox client.py not found: "
                          + self.client_path) from None
        except subprocess.TimeoutExpired:
            raise Failure("SSK_TRANSPORT_FAILED: instabox client timed out") from None
        if done.returncode != 0:
            raise Failure("SSK_TRANSPORT_FAILED: instabox client failed: "
                          + (done.stderr.decode(errors="replace") or
                             done.stdout.decode(errors="replace") or
                             "unknown error")[:300])
        return done.stdout

    def _run_json(self, args, timeout=None):
        out = self._run(args, self.http_timeout + 30 if timeout is None else timeout)
        try:
            return json.loads(out.decode("utf-8"))
        except ValueError:
            raise Failure("SSK_TRANSPORT_FAILED: instabox client returned "
                          "non-JSON output") from None

    def machine_state(self, machine_id):
        rec = self._run_json(["get-machine", machine_id])
        return {"state": rec.get("state"), "desiredState": rec.get("desiredState"),
                "raw": rec}

    def ensure_running(self, machine_id):
        """Start or resume the machine; raise SSK_UNAVAILABLE on failure.

        One attempt only: the caller (a cycle) decides whether a later
        wake retries. A 402 credit_exhausted or 429 quota_exceeded from
        the API means the free resources are unavailable for now.
        """
        try:
            state = self.machine_state(machine_id).get("state")
        except Failure as exc:
            raise _unavailable(exc) from None
        if state == "running":
            return
        action = "resume" if state in ("suspended", "paused") else "start"
        try:
            self._run_json([f"{action}-machine", machine_id])
        except Failure as exc:
            raise _unavailable(exc) from None
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                if self.machine_state(machine_id).get("state") == "running":
                    return
            except Failure as exc:
                raise _unavailable(exc) from None
            time.sleep(2)
        raise Failure("SSK_UNAVAILABLE: machine did not reach running "
                      f"after {action}")

    def exec_cmd(self, machine_id, command, timeout=None):
        rec = self._run_json(
            ["exec-machine", machine_id, command],
            timeout=(self.exec_timeout + 30) if timeout is None else timeout + 30)
        return {"stdout": rec.get("stdout") or "",
                "stderr": rec.get("stderr") or "",
                "exit_code": rec.get("exitCode"),
                "timed_out": bool(rec.get("timedOut"))}

    def push_folder(self, machine_id, local_dir, remote_dir):
        return self._run_json(
            ["push-folder", machine_id, str(local_dir), remote_dir],
            timeout=330)

    def pull_folder(self, machine_id, remote_dir, local_dir):
        return self._run_json(
            ["pull-folder", machine_id, remote_dir, str(local_dir)],
            timeout=330)

    def read_file(self, machine_id, remote_path):
        try:
            return self._run(["read-file", machine_id, remote_path],
                             self.http_timeout + 30)
        except Failure as exc:
            raise Failure(f"SSK_READ_FAILED: {exc}") from None

    def list_files(self, machine_id, remote_path):
        return self._run_json(["list-files", machine_id, remote_path])

    def stop_machine(self, machine_id):
        return self._run_json(["stop-machine", machine_id])


def _unavailable(exc):
    """Map a transport failure to the free-resources failure, when it is one."""
    text = str(exc)
    for marker in ("402", "429", "credit_exhausted", "quota_exceeded",
                   "no_capacity", "machine_not_running"):
        if marker in text:
            return Failure("SSK_UNAVAILABLE: free resources unavailable: "
                           + text[:200])
    return Failure("SSK_UNAVAILABLE: " + text[:200])


def _ssk_record_path(state, run_id):
    return _runs_dir(state) / (run_id[len(SSK_RUN_PREFIX):] + ".json")


def _ssk_load(state, run_id):
    path = _runs_dir(state) / (run_id[len(SSK_RUN_PREFIX):] + ".json")
    if not path.is_file():
        raise Failure(f"SSK run not found: {run_id}")
    return json.loads(path.read_text())


def _ssk_save(state, rec):
    path = _runs_dir(state) / (rec["run_id"][len(SSK_RUN_PREFIX):] + ".json")
    rec["updated_at"] = time.time()
    path.write_text(json.dumps(rec))


def _ssk_terminal(rec):
    return rec["status"] in ("success", "failure", "cancelled", "lost")


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_rel(rel):
    """A work-copy path must be relative, inside the tree, and clean."""
    if not rel or os.path.isabs(rel):
        raise Failure(f"SSK_ASSEMBLE_FAILED: not a relative path: {rel!r}")
    parts = Path(rel).parts
    if ".." in parts or any(p in ("", ".") for p in parts):
        raise Failure(f"SSK_ASSEMBLE_FAILED: unsafe path: {rel!r}")
    return "/".join(parts)


def _deny_check(rel):
    for part in Path(rel).parts:
        if part in SSK_DENY_COMPONENTS or part in SSK_DENY_BASENAMES:
            raise Failure(f"SSK_ASSEMBLE_FAILED: denied path component: {rel!r}")
        if any(part.endswith(s) for s in SSK_DENY_SUFFIXES):
            raise Failure(f"SSK_ASSEMBLE_FAILED: denied file type: {rel!r}")


def _tree_hash(root):
    """sha256 over the sorted (relpath, file sha256) listing.

    run.sh / verify.sh are provider-owned scripts, not candidate input,
    so they are excluded from the input hash.
    """
    entries = []
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in SSK_EVIDENCE_FILES:
            continue
        entries.append(f"{rel}\0{_sha256_file(path)}\0")
    return _sha256_bytes("\n".join(entries).encode()), entries


def _input_hash_from_source(source_root, input_files):
    """Recompute the input hash from the SOURCE files, without writing.

    Used by _ssk_adopt_success to verify that the inputs that produced
    an existing successful run are unchanged. The entries use the same
    (relpath, sha256) format and sort order as _tree_hash, so the result
    matches the recorded input_sha256 exactly when the source files are
    identical to the ones that were assembled. SSK_EVIDENCE_FILES are
    provider-owned scripts, never input files, and are skipped.
    Returns None when a listed file is missing or unreadable (inputs
    changed or vanished: not adoptable).
    """
    root = Path(source_root).expanduser().resolve()
    entries = []
    for rel in sorted(input_files or []):
        if rel in SSK_EVIDENCE_FILES:
            continue
        path = root / rel
        if path.is_symlink() or not path.is_file():
            return None
        try:
            entries.append(f"{rel}\0{_sha256_file(path)}\0")
        except OSError:
            return None
    return _sha256_bytes("\n".join(entries).encode())


def _rmtree_readonly(path):
    """Remove a directory tree that may contain read-only files.

    The build-context files in a staging work copy are chmod 0444 as a
    deterrent for the SSK machine; that protection is about what the
    machine may change, not about whether the local owner may clean up a
    stale local temp dir. Removing the stale staging dir is a lifecycle
    operation (it is rebuilt from source on the next trigger), not a
    relaxation of the file protection: newly assembled files are chmod
    0444 again. The onerror handler only re-adds owner-write permission
    to files this process owns, then retries the removal.
    """
    def _onerror(func, p, exc):
        os.chmod(p, stat.S_IRWXU)
        func(p)
    shutil.rmtree(path, onerror=_onerror)


def _expand_allowed(allowed_files, all_files):
    """Expand glob entries in allowed_files against the known file list.

    Plain paths (files or directories) pass through unchanged; an entry
    with a glob character is expanded to the files it matches. A glob
    that matches nothing is a stale scope, not a narrower one, so it
    fails loudly instead of silently dropping files from the scope.
    """
    out = []
    for entry in allowed_files or []:
        if any(ch in entry for ch in "*?["):
            matched = [f for f in all_files if fnmatch.fnmatch(f, entry)]
            if not matched:
                raise Failure("SSK_ASSEMBLE_FAILED: allowed pattern matched "
                              f"nothing: {entry!r}")
            out.extend(matched)
        else:
            out.append(entry)
    seen, res = set(), []
    for entry in out:
        if entry not in seen:
            seen.add(entry)
            res.append(entry)
    return res


def _assemble_workcopy(source_root, allowed_files, build_context, dest_dir):
    """Copy the allowed files and the build context into a work copy.

    allowed_files: paths the candidate may modify and return.
    build_context: read-only inputs the build/test needs (chmod 0444 as
    a deterrent; the machine's user could chmod them back, so a change
    there is detected on return, not prevented). The two lists must not
    be confused: only allowed_files may come back as changes.
    Nothing outside source_root is copied; symlinks are refused;
    .git, credential files and auth material are refused outright.
    Returns (input file list, input sha256).
    """
    root = Path(source_root).expanduser().resolve()
    if not root.is_dir():
        raise Failure(f"SSK_ASSEMBLE_FAILED: source root missing: {root}")
    dest = Path(dest_dir)
    # Duplicate-acceptance fix (GPT 2026-12-01): a re-trigger after a
    # terminal run reuses this staging dir, but the previous assembly
    # left build-context files chmod 0444, so overwriting them failed
    # with PermissionError (verify.yml, 2026-12-01). A fresh trigger
    # starts from a clean work copy: remove the stale tree first (the
    # read-only files are cleaned up with owner-level chmod, which does
    # NOT relax the 0444 protection -- newly assembled files are chmod
    # 0444 again below). A successful run is adopted before this point
    # by _ssk_adopt_success, so this only fires when a fresh run is
    # genuinely needed.
    if dest.exists():
        _rmtree_readonly(dest)
    dest.mkdir(parents=True, exist_ok=True)
    context_set = set()
    for rel in build_context or []:
        context_set.add(_check_rel(rel))
    for rel in list(allowed_files or []) + list(build_context or []):
        rel = _check_rel(rel)
        _deny_check(rel)
        raw = root / rel
        if raw.is_symlink():
            raise Failure(f"SSK_ASSEMBLE_FAILED: symlink: {rel!r}")
        src = raw.resolve()
        if not str(src).startswith(str(root) + os.sep) and src != root:
            raise Failure(f"SSK_ASSEMBLE_FAILED: escapes source root: {rel!r}")
        if not src.exists():
            raise Failure(f"SSK_ASSEMBLE_FAILED: missing: {rel!r}")
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            for path in sorted(src.rglob("*")):
                if path.is_symlink():
                    raise Failure("SSK_ASSEMBLE_FAILED: symlink in tree: "
                                  f"{path.relative_to(src)}")
                if path.is_file():
                    sub = path.relative_to(src)
                    _deny_check(str(Path(rel) / sub))
                    out = target / sub
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(path.read_bytes())
        else:
            target.write_bytes(src.read_bytes())
    # Read-only context is a deterrent, not a lock: the machine's user
    # could chmod it back, and a change is detected on return. Files
    # that are also in scope (allowed) stay writable -- the candidate
    # must be able to modify them, or the build context would silently
    # forbid the very change the task is for.
    for rel in context_set:
        target = dest / rel
        if target.is_dir():
            for path in target.rglob("*"):
                if path.is_file():
                    sub = path.relative_to(dest).as_posix()
                    if _in_scope(sub, allowed_files):
                        continue
                    try:
                        path.chmod(0o444)
                    except OSError:
                        pass
        elif target.is_file():
            if _in_scope(rel, allowed_files):
                continue
            try:
                target.chmod(0o444)
            except OSError:
                pass
    input_hash, entries = _tree_hash(dest)
    files = [e.split("\0")[0] for e in entries]
    return files, input_hash


def _in_scope(rel, allowed_files):
    """True when rel is an allowed file or under an allowed directory."""
    for entry in allowed_files or []:
        entry = entry.rstrip("/")
        if rel == entry or rel.startswith(entry + "/"):
            return True
    return False


def _validate_output(input_dir, output_dir, allowed_files):
    """Validate returned files and compute the trusted diff.

    Checks, per file: path (relative, no ".."), size, symlink, scope
    (only allowed_files may change). Rejected files are listed with a
    reason and excluded from the diff. The diff itself is computed here,
    on the trusted side, from the pulled files against the input copy:
    the machine's own patch or diff, if any, is ignored.
    Evidence files (run.sh, verify.sh, status.json, logs) are not
    candidate changes and are skipped.
    """
    accepted, rejected = [], []
    by_rel = {}
    for path in sorted(Path(output_dir).rglob("*")):
        rel = path.relative_to(output_dir).as_posix()
        if rel in SSK_EVIDENCE_FILES:
            continue
        if path.is_symlink():
            rejected.append({"path": rel, "reason": "symlink"})
            continue
        if not path.is_file():
            continue
        if path.stat().st_size > SSK_MAX_FILE_BYTES:
            rejected.append({"path": rel, "reason": "too_large"})
            continue
        if not _in_scope(rel, allowed_files):
            rejected.append({"path": rel, "reason": "out_of_scope"})
            continue
        try:
            by_rel[rel] = _sha256_file(path)
        except OSError:
            rejected.append({"path": rel, "reason": "unreadable"})
            continue
        accepted.append(rel)
    input_hashes = {}
    for path in sorted(Path(input_dir).rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(input_dir).as_posix()
        if rel in SSK_EVIDENCE_FILES:
            continue
        input_hashes[rel] = _sha256_file(path)
    changed = sorted(r for r in accepted
                     if r in input_hashes and input_hashes[r] != by_rel[r])
    added = sorted(r for r in accepted if r not in input_hashes)
    deleted = sorted(r for r in input_hashes
                     if _in_scope(r, allowed_files) and r not in by_rel)
    canonical = "\n".join(
        [f"C {r} {by_rel[r]}" for r in changed]
        + [f"A {r} {by_rel[r]}" for r in added]
        + [f"D {r}" for r in deleted])
    return {"changed": changed, "added": added, "deleted": deleted,
            "accepted": accepted, "rejected": rejected,
            "diff_sha256": _sha256_bytes(canonical.encode())}


def ssk_env_check(transport, machine_id, required_tools=None):
    """Environment qualification gate (coordination, not proof).

    Runs one short command: which tools exist, is /data writable, how
    much disk is free. Any failure refuses the dispatch with
    SSK_ENV_FAILED; nothing is pushed and nothing is launched.
    """
    tools = required_tools or SSK_REQUIRED_TOOLS
    probe = ("for t in " + " ".join(tools)
             + "; do command -v $t >/dev/null 2>&1 && echo \"HAVE $t\" "
               "|| echo \"MISS $t\"; done; "
               "df -k /data | tail -1 | awk '{print \"DISK_KIB \" $4}'; "
               "test -w /data && echo WRITABLE || echo READONLY")
    try:
        done = transport.exec_cmd(machine_id, probe, timeout=30)
    except Failure as exc:
        raise Failure(f"SSK_ENV_FAILED: qualification command failed: {exc}") from None
    if done.get("exit_code") != 0:
        raise Failure("SSK_ENV_FAILED: qualification command exited "
                      f"{done.get('exit_code')}")
    found, disk_kib, writable = {}, None, False
    for line in (done.get("stdout") or "").splitlines():
        if line.startswith("HAVE "):
            found[line[5:]] = True
        elif line.startswith("MISS "):
            found[line[5:]] = False
        elif line.startswith("DISK_KIB "):
            try:
                disk_kib = int(line.split()[1])
            except (IndexError, ValueError):
                disk_kib = None
        elif line == "WRITABLE":
            writable = True
    missing = [t for t in tools if not found.get(t)]
    check = {"tools": found, "disk_kib": disk_kib, "writable": writable,
             "raw": done.get("stdout") or ""}
    if missing or not writable:
        raise Failure("SSK_ENV_FAILED: missing tools "
                      f"{missing} writable={writable}")
    return check


def _ssk_terminal_local(state, task_id, commit_sha):
    """True when a terminal local record already exists for (task, commit).

    A terminal record means this (task, commit) already reached a
    verdict. A re-trigger must start fresh, not adopt the stale remote
    state (the old status.json and workdir) left by the failed run.
    """
    for path in _runs_dir(state).glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if rec.get("provider") != "ssk":
            continue
        if rec.get("task_id") != task_id or rec.get("commit_sha") != commit_sha:
            continue
        if rec.get("status") in ("success", "failure", "cancelled", "lost"):
            return True
    return False


def _ssk_claim_local(state, task_id, commit_sha):
    """Adopt a non-terminal local SSK run for (task_id, commit_sha)."""
    for path in _runs_dir(state).glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if rec.get("provider") != "ssk":
            continue
        if rec.get("task_id") != task_id or rec.get("commit_sha") != commit_sha:
            continue
        if rec.get("status") in ("pending", "running"):
            return rec["run_id"]
    return None


def _ssk_adopt_success(state, project_id, task_id, commit_sha, verify_cmd, source_root):
    """Adopt an existing SUCCESSFUL local SSK run for (task, commit).

    Duplicate-acceptance fix (GPT 2026-12-01): the trigger is idempotent
    per (task, commit), but until now it only adopted non-terminal runs.
    A run that already SUCCEEDED was ignored, so the trigger re-assembled
    the work copy -- and failed on the read-only build-context files left
    by the first assembly (verify.yml PermissionError, 2026-12-01). This
    checks, in order, project, candidate commit, acceptance contract
    (verify_cmd), run identity (accept_id) and input hash (recomputed
    from source, read-only), and only then reuses the record AT ITS
    ORIGINAL TRUST LEVEL (verified=False, trust=unconfirmed -- an SSK
    run is evidence, not independent tamper-proof proof). Returns the
    run_id when adoptable, else None (caller proceeds to a fresh trigger
    with a clean work directory).
    """
    accept_id = acceptance_id(project_id, commit_sha, verify_cmd)
    run_id = SSK_RUN_PREFIX + accept_id
    for path in _runs_dir(state).glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        if rec.get("provider") != "ssk":
            continue
        if rec.get("task_id") != task_id or rec.get("commit_sha") != commit_sha:
            continue
        if rec.get("status") != "success" or rec.get("exit_code") != 0:
            continue
        if rec.get("project_id") != project_id:
            continue
        if rec.get("verify_cmd") != verify_cmd:
            continue
        if rec.get("run_id") != run_id or rec.get("accept_id") != accept_id:
            continue
        recorded_hash = rec.get("input_sha256")
        if not recorded_hash:
            continue
        current_hash = _input_hash_from_source(source_root, rec.get("input_files") or [])
        if current_hash is None or current_hash != recorded_hash:
            continue
        return run_id
    return None


def _ssk_claim_remote(state, project_id, task_id, commit_sha, verify_cmd,
                      machine_id, transport):
    """Adopt a run the machine holds but the local record lost.

    The dispatch persists the local record before it pushes anything,
    so this path only fires when the record was lost or deleted after a
    successful launch. The reconstructed record is marked
    claimed_from_ssk; its input copy may be gone, in which case the
    poll cannot verify the diff and marks the run lost.
    """
    accept_id = acceptance_id(project_id, commit_sha, verify_cmd)
    remote_workdir = f"{SSK_REMOTE_ROOT}/{accept_id}"
    try:
        raw = transport.read_file(machine_id, remote_workdir + "/status.json")
        claimed = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(claimed, dict) or "state" not in claimed:
        return None
    run_id = SSK_RUN_PREFIX + accept_id
    staging = Path(state) / "ssk-work" / accept_id
    manifest = {}
    try:
        manifest = json.loads((staging / "manifest.json").read_text())
    except Exception:
        manifest = {}
    # Without the manifest the scope and input hash are unrecoverable:
    # the run is adopted, but the poll will mark it lost (it cannot
    # verify the diff). Never guess the scope.
    input_hash = manifest.get("input_sha256")
    rec = {"run_id": run_id, "provider": "ssk", "accept_id": accept_id,
           "project_id": project_id, "task_id": task_id,
           "commit_sha": commit_sha, "verify_cmd": verify_cmd,
           "allowed_files": manifest.get("allowed_files") or [],
           "build_context": manifest.get("build_context") or [],
           "machine_id": machine_id, "remote_workdir": remote_workdir,
           "staging_dir": str(staging),
           "input_sha256": input_hash,
           "input_files": manifest.get("input_files") or [],
           "status": "running", "exit_code": None,
           "stdout_tail": [], "stderr_tail": [],
           "created_at": time.time(), "updated_at": time.time(),
           "dispatch_at": None, "env_check": None, "transfer": {},
           "launch": {}, "ssk_claimed": claimed, "verified": False,
           "trust": "unconfirmed", "diff": {}, "artifacts": {},
           "error": None, "claimed_from_ssk": True}
    _ssk_save(state, rec)
    return run_id


def ssk_claim(state, project_id, task_id, commit_sha, verify_cmd,
              machine_id, transport):
    """Adopt an existing SSK run for (task_id, commit_sha), or None.

    Local records first; then the machine's own status file, for the
    case where the dispatch succeeded but the local identity was never
    persisted. Never triggers a second run.
    """
    claimed = _ssk_claim_local(state, task_id, commit_sha)
    if claimed is not None:
        return claimed
    return _ssk_claim_remote(state, project_id, task_id, commit_sha,
                             verify_cmd, machine_id, transport)


def ssk_trigger(state, project_id, task_id, commit_sha, verify_cmd,
                allowed_files, build_context, source_root, machine_id,
                transport, required_tools=None, setup_cmd=None, now=None):
    """Trigger an SSK acceptance run and return its id.

    Idempotent per (task_id, commit_sha): an existing non-terminal run
    is adopted, never re-dispatched. Order matters for crash recovery:
    allowlist -> claim (local, then remote after the machine is up) ->
    env gate -> assemble the work copy -> persist the local record ->
    push (one retry) -> launch detached. The record exists before any
    side effect on the machine, so a cycle that dies mid-trigger can
    claim the run on the next wake.
    """
    allowlist = CFG.get("ci_verify_allowlist")
    # 受控验收能力授权 (GPT 2026-12-01 裁决二)：精确 allowlist、能力 3
    # 模板（已验证的 node --test 文件参数）或结构化能力规格均可放行；
    # 其余仍拒绝。source_root 是仓库根，用于校验文件参数。
    if allowlist and not capabilities.is_allowed_verify(
            verify_cmd, allowlist, str(source_root)):
        raise Failure("CI_VERIFY_NOT_ALLOWED: verify command is not in the controlled "
                      "acceptance set (ci_verify_allowlist); extend the list deliberately, "
                      "never dispatch a model-generated command unchecked")
    # 能力 2 防篡改：候选代码若改动 package.json 的 test 脚本，full_test
    # 授权不再自动适用（GPT 裁决二·能力 2）。
    if verify_cmd.strip() == "cd frontend && npm test":
        capabilities.check_test_entry(str(source_root))
    now = time.time() if now is None else now
    accept_id = acceptance_id(project_id, commit_sha, verify_cmd)
    run_id = SSK_RUN_PREFIX + accept_id
    remote_workdir = f"{SSK_REMOTE_ROOT}/{accept_id}"
    staging = Path(state) / "ssk-work" / accept_id
    claimed = _ssk_claim_local(state, task_id, commit_sha)
    if claimed is not None:
        return claimed
    # Duplicate-acceptance fix (GPT 2026-12-01): adopt an already
    # successful run for this (task, commit) instead of re-assembling
    # and re-dispatching. _ssk_adopt_success verifies project, commit,
    # acceptance contract, run identity and input hash, and reuses the
    # record at its original trust level. This runs before ensure_running
    # because adopting a finished run needs no machine at all.
    adopted = _ssk_adopt_success(state, project_id, task_id, commit_sha,
                                 verify_cmd, source_root)
    if adopted is not None:
        return adopted
    try:
        transport.ensure_running(machine_id)
    except Failure as exc:
        raise _unavailable(exc) from None
    # Only claim remotely when no terminal local record exists. A
    # terminal record means this (task, commit) already reached a
    # verdict; adopting the stale remote status.json would re-enter
    # the failed run instead of starting fresh (the D2 trial: the
    # first run failed the artifact cap, and the re-trigger adopted
    # its old "done" status and failed the same cap again).
    if not _ssk_terminal_local(state, task_id, commit_sha):
        claimed = _ssk_claim_remote(state, project_id, task_id, commit_sha,
                                    verify_cmd, machine_id, transport)
        if claimed is not None:
            return claimed
    env = ssk_env_check(transport, machine_id, required_tools)
    # The scope the record and the validation use is the expanded one:
    # a glob means the files it matches, so a later claim cannot read
    # a different scope than the one that was actually pushed.
    expanded = _expand_allowed(allowed_files, build_context)
    work = staging / "work"
    input_files, input_hash = _assemble_workcopy(
        source_root, expanded, build_context, work)
    (work / "run.sh").write_text(SSK_RUN_SCRIPT)
    if capabilities.is_capability_spec(verify_cmd):
        # 结构化能力规格（能力 4）：控制层从已验证参数生成 Python 检查
        # 脚本，用 subprocess 参数列表 / 程序内检查执行，不拼 shell。
        # verify.sh 只做固定调用 `python3 verify.py`。
        spec = capabilities.parse_capability_spec(verify_cmd, str(source_root))
        (work / "verify.py").write_text(capabilities.capability_script(spec))
        (work / "verify.sh").write_text("python3 verify.py\n")
    else:
        (work / "verify.sh").write_text(verify_cmd + "\n")
    if setup_cmd:
        (work / "setup.sh").write_text(setup_cmd + "\n")
    # The return whitelist the run script stages into return/: the
    # expanded allowed files, one relative path per line.
    (work / "allowed_files.txt").write_text("\n".join(expanded) + "\n")
    # Local manifest (never pushed): the scope and input hash, so a
    # later wake can claim the run even if the run record was lost.
    (staging / "manifest.json").write_text(json.dumps({
        "allowed_files": expanded,
        "build_context": list(build_context or []),
        "commit_sha": commit_sha, "verify_cmd": verify_cmd,
        "setup_cmd": setup_cmd,
        "input_sha256": input_hash, "input_files": input_files}))
    rec = {"run_id": run_id, "provider": "ssk", "accept_id": accept_id,
           "project_id": project_id, "task_id": task_id,
           "commit_sha": commit_sha, "verify_cmd": verify_cmd,
           "setup_cmd": setup_cmd,
           "allowed_files": expanded,
           "build_context": list(build_context or []),
           "machine_id": machine_id, "remote_workdir": remote_workdir,
           "staging_dir": str(staging),
           "input_sha256": input_hash, "input_files": input_files,
           "status": "pending", "exit_code": None,
           "failure_class": None,
           "stdout_tail": [], "stderr_tail": [],
           "created_at": now, "updated_at": now,
           "dispatch_at": now, "env_check": env, "transfer": {},
           "launch": {}, "ssk_claimed": {}, "verified": False,
           "trust": "unconfirmed", "diff": {}, "artifacts": {},
           "error": None}
    _ssk_save(state, rec)
    # A fresh trigger starts from a clean remote slate: remove any
    # workdir left by an earlier run for this accept_id (a stale
    # status.json, logs, or node_modules). Best effort; the push below
    # recreates it.
    try:
        transport.exec_cmd(machine_id, f"rm -rf {remote_workdir}", timeout=30)
    except Exception:
        pass
    attempts = []
    for attempt in range(SSK_PUSH_RETRIES + 1):
        try:
            receipt = transport.push_folder(machine_id, work, remote_workdir)
            attempts.append({"attempt": attempt, "ok": True, "receipt": receipt})
            break
        except Exception as exc:  # noqa: BLE001 - any transport failure
            attempts.append({"attempt": attempt, "ok": False,
                             "error": str(exc)[:300]})
            if attempt >= SSK_PUSH_RETRIES:
                rec["transfer"]["push"] = attempts
                rec["status"] = "failure"
                rec["failure_class"] = "TRANSPORT_FAILURE"
                rec["error"] = f"SSK_TRANSFER_FAILED: push failed after {attempt + 1} attempts: {exc}"
                _ssk_save(state, rec)
                raise Failure(rec["error"]) from None
            try:
                transport.exec_cmd(
                    machine_id, f"rm -rf {remote_workdir}", timeout=30)
            except Exception:
                pass
    rec["transfer"]["push"] = attempts
    try:
        done = transport.exec_cmd(
            machine_id,
            f"cd {remote_workdir} && setsid nohup /bin/sh run.sh "
            f">/dev/null 2>&1 & echo $!",
            timeout=30)
    except Failure as exc:
        rec["status"] = "failure"
        rec["failure_class"] = "TRANSPORT_FAILURE"
        rec["error"] = f"SSK_LAUNCH_FAILED: {exc}"
        _ssk_save(state, rec)
        raise Failure(rec["error"]) from None
    if done.get("exit_code") != 0:
        rec["status"] = "failure"
        rec["failure_class"] = "TRANSPORT_FAILURE"
        rec["error"] = ("SSK_LAUNCH_FAILED: launch command exited "
                        f"{done.get('exit_code')}")
        _ssk_save(state, rec)
        raise Failure(rec["error"]) from None
    rec["launch"] = {"at": now, "pid": (done.get("stdout") or "").strip() or None}
    rec["status"] = "running"
    _ssk_save(state, rec)
    return run_id


def ssk_cancel(state, run_id, machine_id, transport, reason="cancelled"):
    """Cancel an SSK run: kill its process group, mark it cancelled.

    Best effort on the machine side: if the machine is unreachable the
    run is still marked cancelled locally (the process ends when the
    machine stops) and the platform state is recorded.
    """
    rec = _ssk_load(state, run_id)
    if _ssk_terminal(rec):
        return rec
    pid = (rec.get("launch") or {}).get("pid")
    kill_error = None
    if pid:
        try:
            transport.exec_cmd(
                machine_id,
                f"kill -TERM -{pid} 2>/dev/null; sleep 2; "
                f"kill -KILL -{pid} 2>/dev/null; echo done",
                timeout=30)
        except Exception as exc:  # noqa: BLE001 - best effort
            kill_error = str(exc)[:200]
    rec["status"] = "cancelled"
    rec["failure_class"] = "RESOURCE_FAILURE"
    rec["error"] = reason + (f" (kill failed: {kill_error})" if kill_error else "")
    try:
        transport.stop_machine(machine_id)
        rec["stopped"] = True
    except Exception as exc:  # noqa: BLE001 - best effort
        rec["stopped"] = False
        rec["stop_error"] = str(exc)[:200]
    _ssk_save(state, rec)
    return rec


def ssk_poll(state, run_id, machine_id, transport, deadline=None, now=None):
    """Poll an SSK run. Returns the run record (same shape as poll()).

    The machine's status.json is read as a claim, never as proof: a
    "done" status with exit 0 returns "success" with verified=False and
    trust="unconfirmed", plus the diff the trusted layer computed
    itself from the pulled files. Transient fetch failures leave the
    run pending (the next wake retries); definite verdicts -- process
    dead, machine stopped, deadline or max runtime reached, artifacts
    too large, status missing with no logs -- are terminal.
    """
    rec = _ssk_load(state, run_id)
    if _ssk_terminal(rec):
        return rec
    now = time.time() if now is None else now
    if deadline is not None and now > deadline:
        return ssk_cancel(state, run_id, machine_id, transport,
                          reason="cycle deadline expired")
    dispatch_at = rec.get("dispatch_at") or rec.get("created_at") or now
    if now - dispatch_at > SSK_MAX_RUNTIME_SEC:
        return ssk_cancel(state, run_id, machine_id, transport,
                          reason="max runtime exceeded")
    remote_workdir = rec["remote_workdir"]
    claimed = None
    read_error = None
    for attempt in range(2):
        try:
            raw = transport.read_file(machine_id, remote_workdir + "/status.json")
            claimed = json.loads(raw.decode("utf-8"))
            break
        except Exception as exc:  # noqa: BLE001 - missing status is a verdict input
            read_error = exc
            try:
                mstate = transport.machine_state(machine_id).get("state")
            except Exception:
                mstate = None
            if mstate == "running" or attempt == 1:
                break
            try:
                transport.ensure_running(machine_id)
            except Exception:
                break
    if claimed is None:
        return _ssk_poll_no_status(state, rec, machine_id, transport, read_error)
    if not isinstance(claimed, dict) or claimed.get("state") not in ("running", "done"):
        rec["status"] = "lost"
        rec["failure_class"] = "RESOURCE_FAILURE"
        rec["error"] = "SSK status file damaged or unreadable"
        rec["ssk_claimed"] = claimed if isinstance(claimed, dict) else {}
        _ssk_save(state, rec)
        return rec
    rec["ssk_claimed"] = claimed
    if claimed.get("state") == "running":
        return _ssk_poll_running(state, rec, machine_id, transport)
    return _ssk_poll_done(state, rec, machine_id, transport)


def _ssk_poll_no_status(state, rec, machine_id, transport, exc):
    """No status file: the task never started, crashed early, or the
    machine stopped. Distinguish by machine state and log presence."""
    try:
        mstate = transport.machine_state(machine_id).get("state")
    except Exception:
        mstate = None
    if mstate is not None and mstate != "running":
        try:
            transport.ensure_running(machine_id)
            mstate = "running"
        except Exception:
            rec["status"] = "lost"
            rec["failure_class"] = "RESOURCE_FAILURE"
            rec["error"] = (f"SSK machine stopped mid-run (state {mstate}); "
                            f"status read failed: {exc}")
            _ssk_save(state, rec)
            return rec
    try:
        listing = transport.list_files(machine_id, rec["remote_workdir"])
        entries = {e.get("name") for e in listing.get("entries", [])}
    except Exception:
        entries = set()
    if "stdout.log" in entries or "stderr.log" in entries:
        _ssk_pull_logs(state, rec, machine_id, transport)
        rec["status"] = "failure"
        rec["failure_class"] = "ENV_FAILURE"
        rec["error"] = ("SSK background task exited unexpectedly: no status "
                        "file, logs present")
    else:
        rec["status"] = "lost"
        rec["failure_class"] = "RESOURCE_FAILURE"
        rec["error"] = ("SSK run lost: no status file and no logs on a "
                        "running machine")
    _ssk_save(state, rec)
    return rec


def _ssk_pull_logs(state, rec, machine_id, transport):
    for name, key in (("stdout.log", "stdout_tail"),
                      ("stderr.log", "stderr_tail"),
                      ("setup.log", "setup_tail")):
        try:
            data = transport.read_file(machine_id,
                                       rec["remote_workdir"] + "/" + name)
            rec[key] = data.decode(errors="replace").splitlines()[-15:]
        except Exception:
            pass


def _ssk_poll_running(state, rec, machine_id, transport):
    """Status says running: check the process is actually alive.

    A dead process with a "running" status means the background task
    exited without writing its final status. An alive process (or an
    unknown pid) means still running: return pending and wait.
    """
    pid = (rec.get("launch") or {}).get("pid")
    if pid:
        try:
            done = transport.exec_cmd(machine_id, f"kill -0 {pid}", timeout=30)
        except Exception:
            done = {"exit_code": 0}
        if done.get("exit_code") != 0:
            _ssk_pull_logs(state, rec, machine_id, transport)
            rec["status"] = "failure"
            rec["failure_class"] = "ENV_FAILURE"
            rec["error"] = ("SSK background task exited unexpectedly: "
                            "process gone, status still running")
            _ssk_save(state, rec)
            return rec
    _ssk_save(state, rec)
    return rec


def _ssk_poll_done(state, rec, machine_id, transport):
    """Status says done: fetch the artifacts, validate, diff, verdict.

    The verdict follows the claimed exit code, but the record keeps
    verified=False / trust="unconfirmed": the claim is evidence, and
    the diff below is the only part the trusted layer computed itself.
    A fetch failure here is transient: the run stays pending so the
    next wake retries the pull.
    """
    remote_workdir = rec["remote_workdir"]
    staging = Path(rec["staging_dir"])
    output = staging / "output"
    # Whitelist pull (V1.3 trial §3): the run script stages only the
    # allowed files plus evidence into return/; pull that, never the
    # whole workdir (node_modules, caches and build intermediates stay
    # behind). Runs from before this change have no return/ dir: fall
    # back to the whole workdir for those.
    pull_src = remote_workdir
    try:
        probe = transport.exec_cmd(
            machine_id, f"test -d {remote_workdir}/return && echo yes",
            timeout=30)
        if (probe.get("stdout") or "").strip() == "yes":
            pull_src = remote_workdir + "/return"
    except Exception:
        pass
    try:
        done = transport.exec_cmd(machine_id, f"du -sb {pull_src}",
                                  timeout=30)
        size = int((done.get("stdout") or "0").split()[0])
    except Exception as exc:  # noqa: BLE001 - transient, retry next wake
        rec["error"] = f"SSK artifact size check failed (retry next wake): {exc}"
        _ssk_save(state, rec)
        return rec
    if size > SSK_MAX_TOTAL_BYTES:
        rec["status"] = "failure"
        rec["failure_class"] = "TRANSPORT_FAILURE"
        rec["error"] = (f"SSK artifacts too large: {size} bytes "
                        f"(cap {SSK_MAX_TOTAL_BYTES})")
        _ssk_save(state, rec)
        return rec
    try:
        receipt = transport.pull_folder(machine_id, pull_src, output)
    except Exception as exc:  # noqa: BLE001 - transient, retry next wake
        rec["error"] = f"SSK artifact pull failed (retry next wake): {exc}"
        _ssk_save(state, rec)
        return rec
    rec["transfer"]["pull"] = receipt
    if not (staging / "work").is_dir() or rec.get("input_sha256") is None:
        rec["status"] = "lost"
        rec["failure_class"] = "RESOURCE_FAILURE"
        rec["error"] = ("SSK run lost: input work copy missing locally, "
                        "cannot verify the diff")
        _ssk_save(state, rec)
        return rec
    validation = _validate_output(staging / "work", output,
                                  rec.get("allowed_files") or [])
    rec["diff"] = {"changed": validation["changed"],
                   "added": validation["added"],
                   "deleted": validation["deleted"],
                   "diff_sha256": validation["diff_sha256"]}
    rec["artifacts"] = {"accepted": validation["accepted"],
                        "rejected": validation["rejected"]}
    _ssk_pull_logs(state, rec, machine_id, transport)
    claimed_code = (rec.get("ssk_claimed") or {}).get("exit_code")
    rec["exit_code"] = claimed_code
    if claimed_code == 0:
        rec["status"] = "success"
    else:
        rec["status"] = "failure"
        # A setup failure is an environment failure, not a code
        # failure: the verify never ran. A verify exit != 0 is the
        # candidate's own failure.
        if (rec.get("ssk_claimed") or {}).get("setup_failed"):
            rec["failure_class"] = "ENV_FAILURE"
        else:
            rec["failure_class"] = "CODE_FAILURE"
    rec["verified"] = False
    rec["trust"] = "unconfirmed"
    if (rec.get("ssk_claimed") or {}).get("setup_failed"):
        rec["error"] = ("SSK setup failed before verify: " +
                        " ".join((rec.get("setup_tail") or [])[-3:]))
    try:
        transport.exec_cmd(machine_id, f"rm -rf {remote_workdir}", timeout=30)
        rec["remote_cleaned"] = True
    except Exception as exc:  # noqa: BLE001 - best effort
        rec["remote_cleaned"] = False
        rec["remote_clean_error"] = str(exc)[:200]
    try:
        transport.stop_machine(machine_id)
        rec["stopped"] = True
    except Exception as exc:  # noqa: BLE001 - best effort
        rec["stopped"] = False
        rec["stop_error"] = str(exc)[:200]
    _ssk_save(state, rec)
    return rec
