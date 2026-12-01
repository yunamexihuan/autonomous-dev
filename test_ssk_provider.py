"""AUTONOMOUS-V1.3 tests for the SSK provider (ci.py).

Offline only: every test uses a FakeSSKTransport (a scenario-driven
stand-in for the machine) and an isolated temp STATE directory. No test
starts the real ssk, executes real candidate code, or touches the
production database. The fake never runs verify.sh: its "launch"
applies a scripted scenario (status file, logs, file changes) instead.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ci
import runner
from llm_clients import Failure
from test_autonomous_v1 import V1Base

VERIFY = "cd frontend && npx tsc --noEmit"  # in ci_verify_allowlist
COMMIT = "a" * 40


def _fixture_source(root):
    root = Path(root)
    (root / "frontend" / "src").mkdir(parents=True)
    (root / "frontend" / "package.json").write_text('{"name": "app"}\n')
    (root / "frontend" / "src" / "App.tsx").write_text("export const App = 1;\n")
    (root / "frontend" / "src" / "index.ts").write_text("export {};\n")
    (root / "README.md").write_text("# app\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n")
    (root / "auth.json").write_text('{"token": "x"}\n')
    return root


class FakeSSKTransport:
    """Scenario-driven stand-in for the SSK machine.

    The machine's filesystem lives under root; state is stopped /
    running / suspended. ``scenario`` drives behaviour:
    launch: success | failure | crash | no_status | no_status_no_logs |
            stalled | damaged | vm_stopped
    changes: {relpath: new content} applied to the workdir at launch
    extras: {relpath: ("file", content) | ("symlink", target) |
             ("big", size)} written to the workdir at launch
    push_failures / pull_failures: how many times the transfer raises
    env_missing: tools reported MISS by the qualification probe
    start_fails: ensure_running raises SSK_UNAVAILABLE
    exit_code: the claimed exit code for success/failure launches
    """

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = "stopped"
        self.scenario = {}
        self.calls = []
        self.process_alive = False
        self.pid = "1234"

    def _remote(self, remote_path):
        return self.root / remote_path.lstrip("/")

    def machine_state(self, machine_id):
        self.calls.append(("machine_state", machine_id))
        return {"state": self.state, "desiredState": self.state}

    def ensure_running(self, machine_id):
        self.calls.append(("ensure_running", machine_id))
        if self.scenario.get("start_fails"):
            raise Failure("402 credit_exhausted: free sandbox hours "
                          "used for the month")
        self.state = "running"

    def exec_cmd(self, machine_id, command, timeout=30):
        self.calls.append(("exec_cmd", command))
        if "command -v" in command:
            missing = set(self.scenario.get("env_missing") or [])
            lines = []
            for tool in ("git", "node", "npm", "setsid", "nohup"):
                lines.append(("MISS " if tool in missing else "HAVE ") + tool)
            lines.append("DISK_KIB 1000000")
            lines.append("WRITABLE")
            return {"stdout": "\n".join(lines) + "\n", "stderr": "",
                    "exit_code": 0, "timed_out": False}
        if "run.sh" in command and "nohup" in command:
            return self._launch(command)
        if command.startswith("kill -0 "):
            return {"stdout": "", "stderr": "",
                    "exit_code": 0 if self.process_alive else 1,
                    "timed_out": False}
        if command.startswith("du -sb "):
            workdir = command.split()[-1]
            size = sum(p.stat().st_size for p in
                       self._remote(workdir).rglob("*") if p.is_file())
            return {"stdout": f"{size}\t{workdir}\n", "stderr": "",
                    "exit_code": 0, "timed_out": False}
        if command.startswith("rm -rf "):
            target = self._remote(command.split()[-1])
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink()
            return {"stdout": "", "stderr": "", "exit_code": 0,
                    "timed_out": False}
        if "test -d " in command and "echo yes" in command:
            # The whitelist probe: "test -d <path> && echo yes".
            path = command.split("test -d ", 1)[1].split()[0]
            target = self._remote(path)
            return {"stdout": "yes\n" if target.is_dir() else "",
                    "stderr": "", "exit_code": 0, "timed_out": False}
        if "kill -TERM" in command:
            self.process_alive = False
            return {"stdout": "done\n", "stderr": "", "exit_code": 0,
                    "timed_out": False}
        return {"stdout": "", "stderr": "", "exit_code": 0, "timed_out": False}

    def _stage_return(self, root):
        """Simulate the run script's return/ staging: only the allowed
        files (from allowed_files.txt) plus the run evidence. Anything
        else in the workdir (node_modules, caches, build junk) stays
        out of the artifact pull."""
        ret = root / "return"
        ret.mkdir(parents=True, exist_ok=True)
        allowed = root / "allowed_files.txt"
        if allowed.is_file():
            for line in allowed.read_text().splitlines():
                f = line.strip()
                if not f:
                    continue
                src = root / f
                if src.is_file():
                    dest = ret / f
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
        for name in ("status.json", "stdout.log", "stderr.log",
                     "setup.log", "run.sh", "verify.sh", "setup.sh",
                     "allowed_files.txt"):
            src = root / name
            if src.is_file():
                shutil.copy2(src, ret / name)

    def _launch(self, command):
        # cd <workdir> && setsid nohup /bin/sh run.sh ... & echo $!
        workdir = command.split("&&")[0].strip()[3:].strip()
        root = self._remote(workdir)
        root.mkdir(parents=True, exist_ok=True)
        # The provider's run script runs setup.sh first, if present.
        if (root / "setup.sh").exists():
            (root / "setup.log").write_text(
                self.scenario.get("setup_log", "setup ok\n"))
            code = self.scenario.get("setup_exit_code")
            if code:
                (root / "status.json").write_text(json.dumps(
                    {"state": "done", "exit_code": code, "setup_failed": True,
                     "started_at": 1000, "finished_at": 1001}))
                self._stage_return(root)
                self.process_alive = False
                return {"stdout": self.pid + "\n", "stderr": "",
                        "exit_code": 0, "timed_out": False}
        kind = self.scenario.get("launch", "success")
        for rel, content in (self.scenario.get("changes") or {}).items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        for rel, spec in (self.scenario.get("extras") or {}).items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if spec[0] == "symlink":
                if target.exists() or target.is_symlink():
                    target.unlink()
                os.symlink(spec[1], target)
            elif spec[0] == "big":
                target.write_bytes(b"x" * spec[1])
            else:
                target.write_text(spec[1])
        logs = self.scenario.get("logs", ("ok\n", ""))
        (root / "stdout.log").write_text(logs[0])
        (root / "stderr.log").write_text(logs[1])
        if kind in ("success", "failure"):
            code = self.scenario.get("exit_code", 0 if kind == "success" else 1)
            (root / "status.json").write_text(json.dumps(
                {"state": "done", "exit_code": code,
                 "started_at": 1000, "finished_at": 1001}))
            self._stage_return(root)
            self.process_alive = False
        elif kind == "crash":
            (root / "status.json").write_text(json.dumps(
                {"state": "running", "started_at": 1000}))
            self.process_alive = False
        elif kind == "no_status":
            self.process_alive = False
        elif kind == "no_status_no_logs":
            (root / "stdout.log").unlink(missing_ok=True)
            (root / "stderr.log").unlink(missing_ok=True)
            self.process_alive = False
        elif kind == "stalled":
            (root / "status.json").write_text(json.dumps(
                {"state": "running", "started_at": 1000}))
            self.process_alive = True
        elif kind == "damaged":
            code = self.scenario.get("exit_code", 0)
            (root / "status.json").write_text(json.dumps(
                {"state": "done", "exit_code": code,
                 "started_at": 1000, "finished_at": 1001}))
            self._stage_return(root)
            self.process_alive = False
        elif kind == "vm_stopped":
            (root / "status.json").write_text(json.dumps(
                {"state": "done", "exit_code": 0,
                 "started_at": 1000, "finished_at": 1001}))
            self.process_alive = False
            self.state = "stopped"
            self.scenario["start_fails"] = True
        return {"stdout": self.pid + "\n", "stderr": "", "exit_code": 0,
                "timed_out": False}

    def push_folder(self, machine_id, local_dir, remote_dir):
        self.calls.append(("push_folder", str(local_dir), remote_dir))
        if self.scenario.get("push_failures", 0) > 0:
            self.scenario["push_failures"] -= 1
            raise Failure("SSK_TRANSFER_FAILED: simulated interruption")
        dest = self._remote(remote_dir)
        shutil.copytree(local_dir, dest, symlinks=True, dirs_exist_ok=True)
        count = sum(1 for _ in Path(local_dir).rglob("*") if _.is_file())
        return {"path": remote_dir, "files": count, "bytes": 1234}

    def pull_folder(self, machine_id, remote_dir, local_dir):
        self.calls.append(("pull_folder", remote_dir, str(local_dir)))
        if self.scenario.get("pull_failures", 0) > 0:
            self.scenario["pull_failures"] -= 1
            raise Failure("SSK_TRANSFER_FAILED: simulated interruption")
        shutil.copytree(self._remote(remote_dir), local_dir,
                        symlinks=True, dirs_exist_ok=True)
        count = sum(1 for _ in Path(local_dir).rglob("*") if _.is_file())
        return {"path": str(local_dir), "remotePath": remote_dir,
                "files": count, "bytes": 1234}

    def read_file(self, machine_id, remote_path):
        self.calls.append(("read_file", remote_path))
        if self.state != "running":
            raise Failure("SSK_READ_FAILED: machine_not_running")
        target = self._remote(remote_path)
        if not target.is_file():
            raise Failure("SSK_READ_FAILED: not_found")
        return target.read_bytes()

    def list_files(self, machine_id, remote_path):
        self.calls.append(("list_files", remote_path))
        target = self._remote(remote_path)
        if not target.is_dir():
            raise Failure("SSK_READ_FAILED: not_found")
        return {"path": remote_path,
                "entries": [{"name": p.name} for p in target.iterdir()]}

    def stop_machine(self, machine_id):
        self.calls.append(("stop_machine", machine_id))
        self.state = "stopped"
        return {"state": "stopped"}


class SSKProviderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.source = _fixture_source(self.tmp / "src")
        self.transport = FakeSSKTransport(self.tmp / "machine")
        self.machine = "m_test"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def trigger(self, scenario=None, **kw):
        if scenario is not None:
            self.transport.scenario = scenario
        return ci.ssk_trigger(
            self.state, 4, "t1", COMMIT, VERIFY,
            ["frontend/src/App.tsx"], ["frontend/package.json"],
            self.source, self.machine, self.transport, **kw)

    def _pushes(self):
        return [c for c in self.transport.calls if c[0] == "push_folder"]

    def test_trigger_and_poll_success(self):
        run_id = self.trigger({
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "export const App = 2;\n"},
            "logs": ("tsc ok\n", "")})
        self.assertTrue(run_id.startswith("ssk:"))
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "success")
        self.assertEqual(rec["exit_code"], 0)
        self.assertFalse(rec["verified"])
        self.assertEqual(rec["trust"], "unconfirmed")
        self.assertEqual(rec["diff"]["changed"], ["frontend/src/App.tsx"])
        self.assertEqual(rec["diff"]["added"], [])
        self.assertEqual(rec["diff"]["deleted"], [])
        self.assertEqual(len(rec["input_sha256"]), 64)
        self.assertEqual(rec["stdout_tail"], ["tsc ok"])
        self.assertEqual(rec["transfer"]["push"][0]["ok"], True)
        self.assertTrue(rec["env_check"]["tools"]["node"])
        self.assertTrue(rec["stopped"])
        self.assertEqual(self.transport.state, "stopped")
        # The remote workdir was cleaned after the pull.
        accept_id = run_id[len("ssk:"):]
        self.assertFalse(
            (self.transport.root / "data" / "workspace" / "ci"
             / accept_id).exists())

    def test_trigger_is_idempotent(self):
        first = self.trigger({"launch": "stalled"})
        second = self.trigger({"launch": "stalled"})
        self.assertEqual(first, second)
        self.assertEqual(len(self._pushes()), 1)
        launches = [c for c in self.transport.calls
                    if c[0] == "exec_cmd" and "run.sh" in c[1]]
        self.assertEqual(len(launches), 1)

    def test_claim_after_local_record_lost(self):
        run_id = self.trigger({
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "export const App = 2;\n"}})
        # The cycle died after the dispatch: the local identity is gone,
        # the machine still holds the run.
        for path in (self.state / "ci-runs").glob("*.json"):
            path.unlink()
        claimed = ci.ssk_claim(self.state, 4, "t1", COMMIT, VERIFY,
                               self.machine, self.transport)
        self.assertEqual(claimed, run_id)
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "success")
        self.assertEqual(rec["diff"]["changed"], ["frontend/src/App.tsx"])

    def test_push_interrupted_retries_once(self):
        run_id = self.trigger({"launch": "stalled", "push_failures": 1})
        self.assertTrue(run_id.startswith("ssk:"))
        self.assertEqual(len(self._pushes()), 2)

    def test_push_fails_twice_is_terminal(self):
        with self.assertRaises(Failure) as ctx:
            self.trigger({"launch": "stalled", "push_failures": 2})
        self.assertIn("SSK_TRANSFER_FAILED", str(ctx.exception))
        self.assertEqual(len(self._pushes()), 2)
        recs = list((self.state / "ci-runs").glob("*.json"))
        self.assertEqual(len(recs), 1)
        rec = json.loads(recs[0].read_text())
        self.assertEqual(rec["status"], "failure")

    def test_background_task_crashed(self):
        run_id = self.trigger({"launch": "crash",
                               "logs": ("partial\n", "boom\n")})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertIn("exited unexpectedly", rec["error"])
        self.assertEqual(rec["stdout_tail"], ["partial"])

    def test_vm_stopped_mid_run(self):
        run_id = self.trigger({"launch": "vm_stopped"})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "lost")
        self.assertIn("stopped", rec["error"])

    def test_cycle_deadline_expired_cancels(self):
        run_id = self.trigger({"launch": "stalled"}, now=1000000)
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport,
                          deadline=999999, now=1000001)
        self.assertEqual(rec["status"], "cancelled")
        self.assertIn("deadline", rec["error"])
        kills = [c for c in self.transport.calls
                 if c[0] == "exec_cmd" and "kill -TERM" in c[1]]
        self.assertEqual(len(kills), 1)

    def test_max_runtime_cancels(self):
        run_id = self.trigger({"launch": "stalled"}, now=1000000)
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport,
                          now=1000000 + 1801)
        self.assertEqual(rec["status"], "cancelled")
        self.assertIn("max runtime", rec["error"])

    def test_no_status_with_logs_is_failure(self):
        run_id = self.trigger({"launch": "no_status",
                               "logs": ("half\n", "")})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertIn("no status", rec["error"])

    def test_no_status_no_logs_is_lost(self):
        run_id = self.trigger({"launch": "no_status_no_logs"})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "lost")

    def test_whitelist_excludes_damaged_extras(self):
        # With the return/ whitelist, files that are not allowed are
        # never pulled at all: a symlink, an out-of-scope file and an
        # oversized file left in the workdir are simply absent from the
        # returned artifacts (not in the diff, not accepted, not even
        # listed as rejected -- they never left the machine).
        with patch.object(ci, "SSK_MAX_FILE_BYTES", 50):
            run_id = self.trigger({
                "launch": "damaged",
                "changes": {"frontend/src/App.tsx": "export const App = 2;\n"},
                "extras": {
                    "frontend/src/evil-link": ("symlink", "/etc/passwd"),
                    "frontend/package.json": ("file", '{"name": "pwned"}\n'),
                    "frontend/src/big.bin": ("big", 100),
                }})
            rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "success")
        self.assertEqual(rec["diff"]["changed"], ["frontend/src/App.tsx"])
        self.assertEqual(rec["artifacts"]["accepted"], ["frontend/src/App.tsx"])
        self.assertEqual(rec["artifacts"]["rejected"], [])
        for bad in ("frontend/src/evil-link", "frontend/package.json",
                    "frontend/src/big.bin"):
            self.assertNotIn(bad, rec["diff"]["changed"])
            self.assertNotIn(bad, rec["diff"]["added"])
        # The pull itself only fetched return/, not the whole workdir.
        pulls = [c for c in self.transport.calls if c[0] == "pull_folder"]
        self.assertEqual(len(pulls), 1)
        self.assertTrue(pulls[0][1].endswith("/return"))

    def test_validate_output_rejects_damaged(self):
        # Defense in depth: _validate_output itself still rejects a
        # symlink, an out-of-scope file and an oversized file whenever
        # one reaches it (e.g. via the whole-workdir fallback).
        with patch.object(ci, "SSK_MAX_FILE_BYTES", 50):
            out = self.tmp / "out"
            (out / "frontend" / "src").mkdir(parents=True)
            (out / "frontend" / "src" / "App.tsx").write_text("x\n")
            os.symlink("/etc/passwd", out / "frontend" / "src" / "evil-link")
            (out / "frontend" / "package.json").write_text("{}\n")
            (out / "frontend" / "src" / "big.bin").write_bytes(b"x" * 100)
            v = ci._validate_output(self.source, out,
                                    ["frontend/src/App.tsx"])
        rejected = {r["path"]: r["reason"] for r in v["rejected"]}
        self.assertEqual(rejected["frontend/src/evil-link"], "symlink")
        self.assertEqual(rejected["frontend/package.json"], "out_of_scope")
        self.assertEqual(rejected["frontend/src/big.bin"], "too_large")

    def test_env_qualification_failed(self):
        with self.assertRaises(Failure) as ctx:
            self.trigger({"launch": "stalled", "env_missing": ["node"]})
        self.assertIn("SSK_ENV_FAILED", str(ctx.exception))
        self.assertEqual(self._pushes(), [])

    def test_free_resources_unavailable(self):
        with self.assertRaises(Failure) as ctx:
            self.trigger({"launch": "stalled", "start_fails": True})
        self.assertIn("SSK_UNAVAILABLE", str(ctx.exception))
        self.assertEqual(self._pushes(), [])

    def test_cancel_kills_process_group(self):
        run_id = self.trigger({"launch": "stalled"})
        rec = ci.ssk_cancel(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "cancelled")
        kills = [c for c in self.transport.calls
                 if c[0] == "exec_cmd" and "kill -TERM" in c[1]]
        self.assertEqual(len(kills), 1)
        self.assertEqual(self.transport.state, "stopped")
        # A cancelled run stays terminal on the next poll.
        again = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(again["status"], "cancelled")

    def test_allowlist_refused(self):
        with self.assertRaises(Failure) as ctx:
            ci.ssk_trigger(self.state, 4, "t1", COMMIT, "rm -rf /",
                           ["frontend/src/App.tsx"], [], self.source,
                           self.machine, self.transport)
        self.assertIn("CI_VERIFY_NOT_ALLOWED", str(ctx.exception))
        self.assertEqual(self.transport.calls, [])

    def test_assemble_refuses_credentials(self):
        for bad in ([".git/config"], ["auth.json"]):
            with self.assertRaises(Failure) as ctx:
                ci.ssk_trigger(self.state, 4, "t1", COMMIT, VERIFY, bad, [],
                               self.source, self.machine, self.transport)
            self.assertIn("SSK_ASSEMBLE_FAILED", str(ctx.exception))
        link = self.source / "frontend" / "src" / "link.ts"
        os.symlink(self.source / "frontend" / "src" / "App.tsx", link)
        with self.assertRaises(Failure) as ctx:
            ci.ssk_trigger(self.state, 4, "t1", COMMIT, VERIFY,
                           ["frontend/src/link.ts"], [], self.source,
                           self.machine, self.transport)
        self.assertIn("SSK_ASSEMBLE_FAILED", str(ctx.exception))

    def test_poll_is_idempotent(self):
        run_id = self.trigger({
            "launch": "success",
            "changes": {"frontend/src/App.tsx": "export const App = 2;\n"}})
        first = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        pulls = [c for c in self.transport.calls if c[0] == "pull_folder"]
        second = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(first, second)
        self.assertEqual(
            [c for c in self.transport.calls if c[0] == "pull_folder"], pulls)

    def test_stalled_stays_pending(self):
        run_id = self.trigger({"launch": "stalled"})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "running")

    def test_setup_runs_before_verify(self):
        run_id = self.trigger(
            {"launch": "success",
             "changes": {"frontend/src/App.tsx": "export const App = 2;\n"},
             "logs": ("tsc ok\n", "")},
            setup_cmd="cd frontend && npm ci")
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "success")
        self.assertEqual(rec["setup_cmd"], "cd frontend && npm ci")
        self.assertEqual(rec["setup_tail"], ["setup ok"])
        # setup.sh is provider-owned evidence, not a candidate change.
        self.assertNotIn("setup.sh", rec["diff"]["changed"])
        self.assertNotIn("setup.sh", rec["diff"]["added"])

    def test_setup_failure_is_terminal(self):
        run_id = self.trigger(
            {"launch": "success",
             "setup_exit_code": 1,
             "setup_log": "npm ERR! network unreachable\n"},
            setup_cmd="cd frontend && npm ci")
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertIn("setup failed", rec["error"])
        self.assertEqual(rec["setup_tail"], ["npm ERR! network unreachable"])
        # The verify never ran: no verify logs were produced.
        self.assertEqual(rec["stdout_tail"], [])

    def test_failure_class_code(self):
        # A verify that ran and exited non-zero is the candidate's own
        # failure.
        run_id = self.trigger({"launch": "failure", "exit_code": 1})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertEqual(rec["failure_class"], "CODE_FAILURE")

    def test_failure_class_env_setup(self):
        # A setup failure means the verify never ran: environment, not
        # code.
        run_id = self.trigger(
            {"launch": "success", "setup_exit_code": 1,
             "setup_log": "npm ERR! network unreachable\n"},
            setup_cmd="cd frontend && npm ci")
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertEqual(rec["failure_class"], "ENV_FAILURE")

    def test_failure_class_env_crash(self):
        # The background task died with a "running" status: environment.
        run_id = self.trigger({"launch": "crash",
                               "logs": ("partial\n", "boom\n")})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertEqual(rec["failure_class"], "ENV_FAILURE")

    def test_failure_class_transport_too_large(self):
        # The return payload itself exceeds the cap: transport.
        with patch.object(ci, "SSK_MAX_TOTAL_BYTES", 100):
            run_id = self.trigger({
                "launch": "success",
                "changes": {"frontend/src/App.tsx": "x" * 200 + "\n"}})
            rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "failure")
        self.assertEqual(rec["failure_class"], "TRANSPORT_FAILURE")
        self.assertIn("too large", rec["error"])

    def test_failure_class_resource_lost(self):
        # No status file and no logs on a running machine: the run is
        # lost, a resource failure.
        run_id = self.trigger({"launch": "no_status_no_logs"})
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "lost")
        self.assertEqual(rec["failure_class"], "RESOURCE_FAILURE")

    def test_failure_class_resource_cancelled(self):
        # A deadline cancellation is a resource failure, not a code
        # failure.
        run_id = self.trigger({"launch": "stalled"}, now=1000000)
        rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport,
                          deadline=999999, now=1000001)
        self.assertEqual(rec["status"], "cancelled")
        self.assertEqual(rec["failure_class"], "RESOURCE_FAILURE")

    def test_whitelist_pull_ignores_workdir_junk(self):
        # The D2 trial lesson: a 140MB node_modules in the workdir
        # tripped the 100MB pull cap even though the verify passed.
        # With the return/ whitelist only the allowed files are
        # pulled, so a large junk file left in the workdir cannot trip
        # the cap any more.
        with patch.object(ci, "SSK_MAX_TOTAL_BYTES", 10000):
            run_id = self.trigger({
                "launch": "success",
                "changes": {"frontend/src/App.tsx": "export const App = 2;\n"},
                "extras": {"node_modules/pkg/index.js": ("big", 50000)}})
            rec = ci.ssk_poll(self.state, run_id, self.machine, self.transport)
        self.assertEqual(rec["status"], "success")
        self.assertEqual(rec["diff"]["changed"], ["frontend/src/App.tsx"])

    def test_glob_allowed_expands(self):
        run_id = ci.ssk_trigger(
            self.state, 4, "t1", COMMIT, VERIFY,
            ["frontend/src/**"],
            ["frontend/package.json", "frontend/src/App.tsx",
             "frontend/src/index.ts", "README.md"],
            self.source, self.machine, self.transport)
        rec = ci._ssk_load(self.state, run_id)
        self.assertEqual(rec["allowed_files"],
                         ["frontend/src/App.tsx", "frontend/src/index.ts"])

    def test_allowed_file_stays_writable_in_context(self):
        # The allowed file is also in the build context (the whole
        # tracked tree): it must stay writable, or the candidate could
        # never make the change the task is for.
        run_id = ci.ssk_trigger(
            self.state, 4, "t1", COMMIT, VERIFY,
            ["frontend/src/App.tsx"],
            ["frontend/package.json", "frontend/src/App.tsx",
             "frontend/src/index.ts"],
            self.source, self.machine, self.transport)
        accept_id = run_id[len("ssk:"):]
        work = self.state / "ssk-work" / accept_id / "work"
        app = work / "frontend" / "src" / "App.tsx"
        index = work / "frontend" / "src" / "index.ts"
        self.assertTrue(app.stat().st_mode & 0o200)
        self.assertFalse(index.stat().st_mode & 0o200)

    def test_stale_glob_fails(self):
        with self.assertRaises(Failure) as ctx:
            ci.ssk_trigger(
                self.state, 4, "t1", COMMIT, VERIFY,
                ["frontend/src/nope/**"],
                ["frontend/package.json"], self.source,
                self.machine, self.transport)
        self.assertIn("SSK_ASSEMBLE_FAILED", str(ctx.exception))

    def test_retrigger_after_terminal_record_starts_fresh(self):
        # The D2 trial bug: the first run failed the artifact cap, and
        # the re-trigger adopted the stale remote "done" status instead
        # of starting fresh, failing the same cap again. A terminal
        # local record must skip the remote claim and start a new run.
        first = self.trigger({"launch": "success",
                              "changes": {"frontend/src/App.tsx": "export const App = 2;\n"}})
        rec = ci._ssk_load(self.state, first)
        rec["status"] = "failure"
        rec["error"] = "SSK artifacts too large"
        ci._ssk_save(self.state, rec)
        # The remote workdir still holds the first run's "done" status.
        accept_id = first[len("ssk:"):]
        remote = self.transport.root / "data" / "workspace" / "ci" / accept_id
        self.assertTrue((remote / "status.json").exists())
        pushes_before = len(self._pushes())
        second = self.trigger({"launch": "success",
                               "changes": {"frontend/src/App.tsx": "export const App = 3;\n"}})
        self.assertEqual(first, second)  # same accept_id (same task+commit+verify)
        self.assertEqual(len(self._pushes()), pushes_before + 1)
        launches = [c for c in self.transport.calls
                    if c[0] == "exec_cmd" and "run.sh" in c[1]]
        self.assertEqual(len(launches), 2)
        rec2 = ci._ssk_load(self.state, second)
        self.assertEqual(rec2["status"], "running")

    def test_run_script_cleans_node_modules(self):
        # The D2 trial: npm ci installs node_modules into the workdir
        # (140MB), and the artifact pull would be refused even though
        # the verify passed. The real run script removes node_modules
        # after the verify, before the final status is written.
        work = self.tmp / "runscript"
        work.mkdir()
        (work / "verify.sh").write_text("echo hi\nexit 0\n")
        (work / "node_modules" / "pkg").mkdir(parents=True)
        (work / "node_modules" / "pkg" / "index.js").write_text("x" * 100)
        (work / "run.sh").write_text(ci.SSK_RUN_SCRIPT)
        done = subprocess.run(["/bin/sh", "run.sh"], cwd=work,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0)
        self.assertFalse((work / "node_modules").exists())
        status = json.loads((work / "status.json").read_text())
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["exit_code"], 0)

    def test_run_script_setup_failure(self):
        work = self.tmp / "runscript2"
        work.mkdir()
        (work / "setup.sh").write_text("echo setup-broke\nexit 3\n")
        (work / "verify.sh").write_text("echo should-not-run\nexit 0\n")
        (work / "run.sh").write_text(ci.SSK_RUN_SCRIPT)
        done = subprocess.run(["/bin/sh", "run.sh"], cwd=work,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0)
        status = json.loads((work / "status.json").read_text())
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["exit_code"], 3)
        self.assertTrue(status["setup_failed"])
        self.assertFalse((work / "stdout.log").exists())
        self.assertIn("setup-broke",
                      (work / "setup.log").read_text())

    def test_run_script_stages_return_whitelist(self):
        # The run script stages only the allowed files plus evidence
        # into return/; node_modules and other workdir junk stay out.
        work = self.tmp / "runscript3"
        (work / "frontend" / "src").mkdir(parents=True)
        (work / "frontend" / "src" / "App.tsx").write_text("export const App = 2;\n")
        (work / "allowed_files.txt").write_text("frontend/src/App.tsx\n")
        (work / "verify.sh").write_text("echo ok\nexit 0\n")
        (work / "node_modules" / "pkg").mkdir(parents=True)
        (work / "node_modules" / "pkg" / "index.js").write_text("x" * 100)
        (work / "run.sh").write_text(ci.SSK_RUN_SCRIPT)
        done = subprocess.run(["/bin/sh", "run.sh"], cwd=work,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0)
        ret = work / "return"
        self.assertTrue((ret / "frontend" / "src" / "App.tsx").is_file())
        self.assertEqual((ret / "frontend" / "src" / "App.tsx").read_text(),
                         "export const App = 2;\n")
        self.assertTrue((ret / "status.json").is_file())
        self.assertTrue((ret / "stdout.log").is_file())
        self.assertFalse((ret / "node_modules").exists())


class ProductionOffTests(V1Base):
    def test_ssk_gate_refuses_without_enable(self):
        # The ssk provider refuses unless the production gate is fully
        # on (ci_provider=ssk AND ssk_provider_enabled AND a machine
        # id). Selecting ssk alone never enables it, and enabling it
        # without a machine id never enables it either.
        task = self.add_task(tid="t-ssk", verify_cmd=VERIFY)
        with patch.dict(runner.CFG, {"ci_provider": "ssk",
                                     "ssk_provider_enabled": False}):
            with self.assertRaises(Failure) as ctx:
                runner.trigger_acceptance(self.db, self.project, task,
                                          self.head)
        self.assertIn("SSK_NOT_ENABLED", str(ctx.exception))
        with patch.dict(runner.CFG, {"ci_provider": "ssk",
                                     "ssk_provider_enabled": True,
                                     "ssk_machine_id": ""}):
            with self.assertRaises(Failure) as ctx:
                runner.trigger_acceptance(self.db, self.project, task,
                                          self.head)
        self.assertIn("SSK_NOT_ENABLED", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
