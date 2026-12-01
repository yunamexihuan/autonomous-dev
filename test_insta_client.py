"""AUTONOMOUS-V1.3 tests for the InstaBox client (client.py).

The client is exercised against a local stub HTTP server that mimics
the documented InstaBox API routes (machines, exec, files). No test
touches the real api.instabox.sh, starts ssk, or uses a real key: the
credential attachment is monkeypatched to a dummy header and BASE is
pointed at the stub.
"""
import http.server
import io
import json
import sys
import tarfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.parse
from pathlib import Path

sys.path.insert(0, "/home/hatch/workspace/custom-connectors/custom.instabox/bin")
import client as instaclient


class StubState:
    def __init__(self):
        self.files = {}          # remote absolute path -> bytes
        self.requests = []       # (method, path, headers, body bytes)
        self.pack_malicious = False


class _Server(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # The timeout test closes the connection mid-response; that is
        # the point of the test, not a server error.
        import socket
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            socket.timeout)):
            return
        super().handle_error(request, client_address)


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _record(self, body=b""):
        self.server.stub.requests.append(
            (self.command, self.path, dict(self.headers), body))

    def _json(self, obj, status=200):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _bytes(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        self._record()
        if parsed.path == "/v1/slow":
            time.sleep(2)
            self._json({"ok": True})
            return
        if parsed.path == "/v1/machines":
            self._json({"machines": [{"id": "m_test", "name": "ssk",
                                      "state": "stopped"}]})
            return
        if parsed.path.endswith("/files/content"):
            path = query.get("path", [""])[0]
            if path in self.server.stub.files:
                self._bytes(self.server.stub.files[path])
            else:
                self._json({"error": {"code": "not_found"}}, status=404)
            return
        if parsed.path.endswith("/files"):
            path = query.get("path", ["/"])[0]
            entries = []
            prefix = path.rstrip("/") + "/"
            for p in sorted(self.server.stub.files):
                if p.startswith(prefix) and "/" not in p[len(prefix):]:
                    entries.append({"name": p[len(prefix):], "type": "file"})
            self._json({"path": path, "type": "dir", "entries": entries})
            return
        self._json({"error": {"code": "not_found"}}, status=404)

    def do_POST(self):
        body = self._body()
        self._record(body)
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.endswith("/exec"):
            try:
                req = json.loads(body.decode() or "{}")
            except ValueError:
                req = {}
            cmd = req.get("cmd", "")
            stub = self.server.stub
            # Simulate the tar side effects the real machine performs.
            if "tar -xzf" in cmd:
                self._unpack(cmd)
            elif "tar -czf" in cmd:
                self._pack(cmd)
            self._json({"stdout": "ran: " + cmd, "stderr": "",
                        "exitCode": 0, "timedOut": False, "truncated": False})
            return
        if parsed.path.split("/")[-1] in ("suspend", "resume", "start", "stop"):
            self._json({"operation": {"id": "op-1", "status": "done"}})
            return
        self._json({"error": {"code": "not_found"}}, status=404)

    def do_PUT(self):
        body = self._body()
        self._record(body)
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        if parsed.path.endswith("/files"):
            path = query.get("path", [""])[0]
            self.server.stub.files[path] = body
            import hashlib
            self._json({"path": path, "size": len(body),
                        "sha256": hashlib.sha256(body).hexdigest()},
                       status=201)
            return
        self._json({"error": {"code": "not_found"}}, status=404)

    def _unpack(self, cmd):
        # tar -xzf <tmp> -C <dir> [&& rm -f <tmp>]
        parts = cmd.split()
        tmp = parts[parts.index("-xzf") + 1]
        dest = parts[parts.index("-C") + 1]
        data = self.server.stub.files.get(tmp)
        if data is None:
            return
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                blob = tar.extractfile(member).read()
                self.server.stub.files[dest.rstrip("/") + "/" + member.name] = blob

    def _pack(self, cmd):
        # tar -czf <tmp> -C <dir> .
        parts = cmd.split()
        tmp = parts[parts.index("-czf") + 1]
        src = parts[parts.index("-C") + 1]
        prefix = src.rstrip("/") + "/"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for path in sorted(self.server.stub.files):
                if path.startswith(prefix):
                    rel = path[len(prefix):]
                    info = tarfile.TarInfo(rel)
                    data = self.server.stub.files[path]
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            if self.server.stub.pack_malicious:
                info = tarfile.TarInfo("../evil.txt")
                data = b"evil"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        self.server.stub.files[tmp] = buf.getvalue()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.stub = StubState()
        server = _Server(("127.0.0.1", 0), _Handler)
        server.stub = self.stub
        server.daemon_threads = True
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        port = server.server_address[1]
        self._orig_base = instaclient.BASE
        self._orig_auth = instaclient.add_surrogate_to_request
        instaclient.BASE = f"http://127.0.0.1:{port}"
        instaclient.add_surrogate_to_request = lambda req, name, **kw: \
            req.add_header("Authorization", "Bearer test")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        instaclient.BASE = self._orig_base
        instaclient.add_surrogate_to_request = self._orig_auth

    def test_pause_calls_suspend_not_pause(self):
        instaclient.machine_action("m_test", "suspend")
        method, path, _headers, _body = self.stub.requests[-1]
        self.assertEqual((method, path), ("POST", "/v1/machines/m_test/suspend"))
        with self.assertRaises(ValueError):
            instaclient.machine_action("m_test", "pause")

    def test_pause_machine_cli_alias_hits_suspend(self):
        argv = ["client.py", "pause-machine", "m_test"]
        with unittest.mock.patch.object(sys, "argv", argv):
            self.assertEqual(instaclient.main(), 0)
        method, path, _headers, _body = self.stub.requests[-1]
        self.assertEqual((method, path), ("POST", "/v1/machines/m_test/suspend"))

    def test_exec_sends_command_and_timeout(self):
        done = instaclient.exec_cmd("m_test", "echo hi", timeout=12)
        self.assertEqual(done["exitCode"], 0)
        method, path, _headers, body = self.stub.requests[-1]
        self.assertEqual((method, path), ("POST", "/v1/machines/m_test/exec"))
        req = json.loads(body.decode())
        self.assertEqual(req["cmd"], "echo hi")
        self.assertEqual(req["timeout"], 12)
        self.assertIn("Idempotency-Key", _headers)

    def test_write_read_roundtrip_preserves_bytes(self):
        data = bytes(range(256)) + b"\xff\xfe binary \x00"
        written = instaclient.write_file("m_test", "/data/a.bin", data)
        self.assertEqual(written["size"], len(data))
        method, path, _headers, _body = self.stub.requests[-1]
        self.assertIn("parents=true", path)
        back = instaclient.read_file("m_test", "/data/a.bin")
        self.assertEqual(back, data)

    def test_push_pull_roundtrip(self):
        import tempfile
        src = Path(tempfile.mkdtemp())
        (src / "sub").mkdir()
        (src / "a.txt").write_text("hello\n")
        (src / "sub" / "b.bin").write_bytes(bytes(range(256)))
        receipt = instaclient.push_folder("m_test", str(src), "/data/work")
        self.assertEqual(receipt["files"], 2)
        self.assertGreater(receipt["bytes"], 0)
        dst = Path(tempfile.mkdtemp()) / "out"
        pulled = instaclient.pull_folder("m_test", "/data/work", str(dst))
        self.assertEqual(pulled["files"], 2)
        self.assertEqual((dst / "a.txt").read_text(), "hello\n")
        self.assertEqual((dst / "sub" / "b.bin").read_bytes(), bytes(range(256)))

    def test_pull_rejects_path_traversal(self):
        import tempfile
        src = Path(tempfile.mkdtemp())
        (src / "a.txt").write_text("x\n")
        instaclient.push_folder("m_test", str(src), "/data/work")
        self.stub.pack_malicious = True
        dst = Path(tempfile.mkdtemp()) / "out"
        with self.assertRaises(Exception):
            instaclient.pull_folder("m_test", "/data/work", str(dst))
        self.assertFalse((dst.parent / "evil.txt").exists())

    def test_http_timeout_is_configurable(self):
        orig = instaclient.DEFAULT_HTTP_TIMEOUT
        instaclient.DEFAULT_HTTP_TIMEOUT = 1
        try:
            with self.assertRaises(Exception):
                instaclient.call("GET", "/v1/slow")
        finally:
            instaclient.DEFAULT_HTTP_TIMEOUT = orig


if __name__ == "__main__":
    unittest.main()
