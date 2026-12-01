"""P1-01A §3 regression tests: HTTP 407 is a proxy authentication
fault, not a model failure.

A. 407 triggers no cross-model failover (glm 407 -> deepseek never
   called, no Sol escalation).
B. 407 consumes no coding retry and blocks the task at once, with an
   env_blocked event as evidence and no Astra adjudication.
C. A proxy refusal that provably never reached the billing service
   releases the cost reservation (HTTPError 407 and CONNECT tunnel 407).
D. 407 enters no ordinary model cooldown statistics.
E. The existing 429 mutual failover is unaffected (glm 429 -> deepseek
   succeeds; the 429 still cools glm down).
F. A 407 from the /models metadata preflight is reported, never
   silently swallowed; a non-407 metadata error keeps the old
   skip-this-model behavior.
G. Guard: a generic transport error (no 407 signature) stays
   PLATFORM_ERROR and keeps its reservation (no over-broad proxy
   classification).

Every model call is mocked (llm.request is stubbed). No production
task, database or config is touched: each test uses an isolated temp
STATE directory and a temp git repo. No test makes a real model API
call.
"""
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import db
import llm_clients as llm
import runner

GOOD_DIFF = """--- /dev/null
+++ b/src/text_stats.py
@@ -0,0 +1,2 @@
+def count_words(s):
+    return len(s.split())
"""


def http_error(code):
    return urllib.error.HTTPError(
        "https://opencode.ai/inference/go/openai/v1/chat/completions",
        code, "Proxy Authentication Required" if code == 407 else "Too Many Requests",
        hdrs=None, fp=None)


def tunnel_407():
    return urllib.error.URLError(
        OSError("Tunnel connection failed: 407 Proxy Authentication Required"))


def ok_chat(content="ok"):
    return {"_http_status": 200,
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "opencode": {"list_cost": 0.01, "allowance": 0}},
            "choices": [{"message": {"content": content}}]}


class P101ABase(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.state / "repo"
        self.cwd.mkdir()
        runner.git(self.cwd, "init", "-q")
        runner.git(self.cwd, "config", "user.email", "test@localhost")
        runner.git(self.cwd, "config", "user.name", "P1-01A")
        self.goal = self.cwd / "GOAL.md"
        self.goal.write_text("Test goal\n")
        runner.git(self.cwd, "add", "GOAL.md")
        runner.git(self.cwd, "commit", "-qm", "Initial commit")
        for module in (db, runner, llm):
            self.enterContext(patch.object(module, "STATE", self.state))
        self.enterContext(patch.dict(runner.CFG, {"unattended_until": None}))
        self.db = db.connect()
        self.addCleanup(self.db.close)
        self.db.execute(
            "INSERT INTO projects(id,cwd,goal_path,arch_path) VALUES(1,?,?,?)",
            (str(self.cwd), str(self.goal), str(self.cwd / "ARCHITECTURE.md")))
        self.project = self.db.execute(
            "SELECT * FROM projects WHERE id=1").fetchone()
        self.client = llm.Clients(self.db, self.project, "t1")

    def call_events(self, task_id="t1"):
        return self.db.execute(
            "SELECT * FROM events WHERE project_id=1 AND task_id=?",
            (task_id,)).fetchall()

    def events(self, task_id, stage=None):
        sql = ("SELECT * FROM events WHERE project_id=1 AND task_id=? "
               + ("AND stage=?" if stage else ""))
        args = (task_id,) + ((stage,) if stage else ())
        return self.db.execute(sql, args).fetchall()


class ProxyAuthTests(P101ABase):
    def test_a_407_no_cross_model_failover(self):
        # A: HTTPError 407 on glm -> PROXY_AUTH_ERROR at once; deepseek
        # is never attempted and Sol is never escalated to.
        calls = []

        def fake_request(endpoint, session, payload=None, direct=False):
            calls.append((endpoint, payload["model"] if payload else None))
            raise http_error(407)

        with patch.object(llm, "request", side_effect=fake_request):
            with self.assertRaisesRegex(llm.Failure, "^PROXY_AUTH_ERROR$"):
                runner.opencode_code(self.client, self.cwd, "mandate", "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "glm-5.3")

    def test_a2_tunnel_407_no_cross_model_failover(self):
        # A (second presentation): an HTTPS CONNECT refusal surfaces as
        # URLError wrapping "Tunnel connection failed: 407" -- same
        # outcome: no failover, exactly one attempt.
        calls = []

        def fake_request(endpoint, session, payload=None, direct=False):
            calls.append((endpoint, payload["model"] if payload else None))
            raise tunnel_407()

        with patch.object(llm, "request", side_effect=fake_request):
            with self.assertRaisesRegex(llm.Failure, "^PROXY_AUTH_ERROR$"):
                runner.opencode_code(self.client, self.cwd, "mandate", "")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "glm-5.3")

    def test_b_407_no_coding_retry_blocks_at_once(self):
        # B: a full runner.task run against a dead proxy blocks at once:
        # zero coding retries, zero Astra, exactly one model attempt,
        # env_blocked evidence kept, project not flipped by one block.
        calls = []

        def fake_request(endpoint, session, payload=None, direct=False):
            calls.append((endpoint, payload["model"] if payload else None))
            raise http_error(407)

        runner.insert(self.db, 1, "tests", 0, "proxy-task", dict(
            title="proxy-task", tier="normal", prompt="Do proxy-task",
            allowed_files=["src/**"], verify_cmd="true"))
        task = self.db.execute(
            "SELECT * FROM tasks WHERE id='proxy-task'").fetchone()
        with patch.object(llm, "request", side_effect=fake_request):
            runner.task(self.db, self.project, task)
        row = self.db.execute(
            "SELECT * FROM tasks WHERE id='proxy-task'").fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(row["codex_retries"], 0)
        self.assertEqual(row["astra_used"], 0)
        self.assertEqual(len(calls), 1)
        self.assertTrue(row["last_error"].startswith(
            "ENV_BLOCKED: proxy authentication"))
        self.assertEqual(len(self.events("proxy-task", "env_blocked")), 1)
        self.assertEqual(len(self.events("proxy-task", "arbiter")), 0)
        self.assertEqual(self.project["status"], "active")

    def test_c_407_releases_reservation(self):
        # C: HTTPError 407 proves the request never reached the billing
        # service, so the reservation is released (NULL), and the event
        # summary names the fault for diagnosis.
        with patch.object(llm, "request", side_effect=http_error(407)):
            with self.assertRaisesRegex(llm.Failure, "^PROXY_AUTH_ERROR$"):
                self.client.call("deepseek-v4.1-flash", "code", "prompt",
                                 go=True)
        rows = self.call_events()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["reserved_cost"])
        self.assertIsNone(rows[0]["list_cost"])
        self.assertTrue(rows[0]["summary"].startswith("PROXY_AUTH_ERROR:"))
        self.assertEqual(rows[0]["exit_code"], 407)

    def test_c2_tunnel_407_releases_reservation(self):
        # C (second presentation): a CONNECT tunnel refusal is equally
        # proof of non-billing -- the proxy refused before forwarding.
        with patch.object(llm, "request", side_effect=tunnel_407()):
            with self.assertRaisesRegex(llm.Failure, "^PROXY_AUTH_ERROR$"):
                self.client.call("deepseek-v4.1-flash", "code", "prompt",
                                 go=True)
        rows = self.call_events()
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["reserved_cost"])
        self.assertTrue(rows[0]["summary"].startswith("PROXY_AUTH_ERROR:"))

    def test_d_407_no_model_cooldown(self):
        # D: a proxy failure writes no model_health row and sets no
        # cooldown -- the fault is environmental, not a property of the
        # model.
        with patch.object(llm, "request", side_effect=http_error(407)):
            with self.assertRaises(llm.Failure):
                self.client.call("glm-5.3", "code", "prompt", go=True)
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM model_health WHERE model_key='glm-5.3'").fetchone())
        self.assertEqual(self.client.cooldown("glm-5.3"), 0)

    def test_e_429_failover_unaffected(self):
        # E: the existing 429 mutual backup still works (glm 429 ->
        # deepseek succeeds and applies its diff), and the 429 still
        # cools glm down -- the proxy fix must not change 429 handling.
        calls = []

        def fake_request(endpoint, session, payload=None, direct=False):
            model = payload["model"] if payload else None
            calls.append((endpoint, model))
            if model == "glm-5.3":
                raise http_error(429)
            return ok_chat("```diff\n" + GOOD_DIFF + "\n```")

        with patch.object(llm, "request", side_effect=fake_request):
            diff = runner.opencode_code(self.client, self.cwd, "mandate", "")
        self.assertTrue(diff.startswith("--- /dev/null"))
        self.assertEqual([c[1] for c in calls], ["glm-5.3", "deepseek-v4.1-flash"])
        self.assertTrue((self.cwd / "src/text_stats.py").is_file())
        self.assertGreater(self.client.cooldown("glm-5.3"), 0)
        self.assertEqual(self.client.cooldown("deepseek-v4.1-flash"), 0)

    def test_f_models_407_reported(self):
        # F: a 407 from the /models metadata preflight is reported as
        # PROXY_AUTH_ERROR, never silently swallowed: hy4 fails 429
        # (failover-eligible), the beam-free preflight then hits the
        # dead proxy, and deepseek is never attempted.
        calls = []

        def fake_request(endpoint, session, payload=None, direct=False):
            if endpoint == "/models":
                calls.append(("/models", None))
                raise http_error(407)
            model = payload["model"] if payload else None
            calls.append((endpoint, model))
            raise http_error(429)

        with patch.object(llm, "request", side_effect=fake_request):
            with self.assertRaisesRegex(llm.Failure, "^PROXY_AUTH_ERROR$"):
                self.client.audit("L1", "prompt")
        self.assertEqual(calls, [("/chat/completions", "hy4-flash-free"),
                                 ("/models", None)])
        self.assertIsNone(self.db.execute(
            "SELECT 1 FROM model_health WHERE model_key='beam-free'").fetchone())

    def test_f2_models_non407_error_still_skips_model(self):
        # F (guard): a non-407 metadata error keeps the old behavior --
        # skip this model silently and try the next one.
        calls = []
        models_calls = {"n": 0}

        def fake_request(endpoint, session, payload=None, direct=False):
            if endpoint == "/models":
                calls.append(("/models", None))
                models_calls["n"] += 1
                if models_calls["n"] == 1:
                    # Only the beam-free preflight fails; the deepseek
                    # preflight succeeds, proving the skip-this-model
                    # behavior (the old swallow, not a proxy report).
                    raise urllib.error.URLError(
                        OSError("Connection reset by peer"))
                return {"data": [{"id": "hy4-flash-free"},
                                 {"id": "beam-free"},
                                 {"id": "deepseek-v4.1-flash"}]}
            model = payload["model"] if payload else None
            calls.append((endpoint, model))
            if model == "hy4-flash-free":
                raise http_error(429)
            return ok_chat("ok")

        with patch.object(llm, "request", side_effect=fake_request):
            self.assertEqual(self.client.audit("L1", "prompt"), "ok")
        self.assertEqual(calls, [("/chat/completions", "hy4-flash-free"),
                                 ("/models", None),
                                 ("/models", None),
                                 ("/chat/completions", "deepseek-v4.1-flash")])

    def test_g_generic_transport_stays_platform_error(self):
        # G (guard): a transport error with no 407 signature stays
        # PLATFORM_ERROR and keeps its reservation -- no over-broad
        # proxy classification.
        with patch.object(llm, "request", side_effect=urllib.error.URLError(
                OSError("Connection reset by peer"))):
            with self.assertRaisesRegex(llm.Failure, "^PLATFORM_ERROR$"):
                self.client.call("deepseek-v4.1-flash", "code", "prompt",
                                 go=True)
        rows = self.call_events()
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["reserved_cost"])
        self.assertIsNotNone(self.db.execute(
            "SELECT 1 FROM model_health WHERE model_key='deepseek-v4.1-flash'"
        ).fetchone())


if __name__ == "__main__":
    unittest.main()
