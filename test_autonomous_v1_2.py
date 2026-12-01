"""AUTONOMOUS-V1.2 regression tests (offline, mock provider, mock CI).

Covers the V1.2 additions on top of the V1/V1.1 suites (which stay green):
- dynamic free-model pool: a fresh pool drives the auditor chain; a
  stale or missing pool falls back to the config list; refresh discovers
  candidates from the live catalog and confirms them with a probe
- cycle deadline bounds subprocesses too: git/gh/verify timeouts follow
  the remaining cycle time
- CI acceptance identity: two tasks on the same commit with different
  verify commands never claim each other's run; the acceptance command
  must belong to the controlled set (ci_verify_allowlist)
- AFK corrections: large ideas are deferred, not dropped, and split on
  a later round; a new commit ends the exploration wait early; the wait
  event states its explicit resume condition
- Reviewer: a high-tier dispute may use Sol when the glm-5.3 escalation
  also fails on a failover-eligible error

Every model call is mocked. Each test uses an isolated temp STATE
directory and a temp git repo. No test makes a real model API call,
starts ssk, or redeems a Codex card.
"""
import json
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ci
import db
import free_pool
import llm_clients as llm
import runner
from test_autonomous_v1 import V1Base, REVIEW_ACCEPT, ok_chat
from test_autonomous_v1_1 import V11Base, FakeGH, gh_run, explore_ideas


def _pool_file(state, models, confirmed_at=None):
    pool = {
        "confirmed_at": (confirmed_at or datetime.now(timezone.utc)).isoformat(),
        "source": "test",
        "models": [{"id": m, "api": "chat-completions", "go_limit": None,
                    "status": "confirmed", "free_basis": "test",
                    "list_cost": 0, "probe": {"json_ok": True}}
                   for m in models],
        "unavailable": [],
    }
    path = Path(state) / "pool.json"
    path.write_text(json.dumps(pool))
    return path


class FreePoolTests(V1Base):
    def test_fresh_pool_drives_audit_chain(self):
        path = _pool_file(self.state, ["beam-free", "hy4-flash-free", "hungerg-free"])
        with patch.dict(runner.CFG, {"free_model_pool_file": str(path)}):
            self.assertEqual(free_pool.audit_model_ids(),
                             ["beam-free", "hy4-flash-free", "hungerg-free",
                              "deepseek-v4.1-flash"])
            client = llm.Clients(self.db, self.project)
            with patch.object(llm, "request", side_effect=self.fake_request):
                runner.structured(lambda s: client.audit("review", s),
                                  "You are an independent reviewer. " + json.dumps(REVIEW_ACCEPT),
                                  lambda o: o)
            # The first auditor tried is the pool's first model.
            self.assertEqual(self.calls[0], ("/chat/completions", "beam-free"))

    def test_stale_or_missing_pool_falls_back_to_config(self):
        stale = _pool_file(self.state, ["beam-free"],
                           datetime.now(timezone.utc) - timedelta(days=2))
        with patch.dict(runner.CFG, {"free_model_pool_file": str(stale)}):
            self.assertEqual(free_pool.audit_model_ids(),
                             ["hy4-flash-free", "beam-free", "deepseek-v4.1-flash"])
        with patch.dict(runner.CFG, {"free_model_pool_file": str(self.state / "absent.json")}):
            self.assertEqual(free_pool.audit_model_ids(),
                             ["hy4-flash-free", "beam-free", "deepseek-v4.1-flash"])

    def test_refresh_discovers_and_confirms(self):
        path = Path(self.state) / "pool.json"
        calls = []

        def stub(endpoint, session, payload=None, direct=False, timeout=None):
            calls.append((endpoint, (payload or {}).get("model")))
            if endpoint == "/models":
                return {"data": [
                    {"id": "good-free", "recommended_api": "chat-completions",
                     "go": {"monthly_usage": None}},
                    {"id": "bad-free", "recommended_api": "chat-completions",
                     "go": {"monthly_usage": None}},
                    {"id": "priced", "recommended_api": "chat-completions",
                     "go": {"monthly_usage": 100}},
                    {"id": "resp-free", "recommended_api": "responses",
                     "go": {"monthly_usage": None}},
                ]}
            if payload.get("model") == "bad-free":
                raise urllib.error.HTTPError(
                    "https://x/chat/completions", 400, "Bad Request", hdrs=None, fp=None)
            # A genuinely free probe settles with list_cost 0 (ok_chat
            # hard-codes 0.01, so the response is built by hand here).
            return {"_http_status": 200,
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                              "opencode": {"list_cost": 0, "allowance": 0}},
                    "choices": [{"message": {"content": '{"ok": true}'}}]}

        with patch.dict(runner.CFG, {"free_model_pool_file": str(path)}):
            pool = free_pool.refresh_pool(stub)
        self.assertEqual([m["id"] for m in pool["models"]], ["good-free"])
        self.assertEqual(pool["models"][0]["list_cost"], 0)
        self.assertEqual([u["id"] for u in pool["unavailable"]], ["bad-free"])
        # The priced model and the responses-only model were never probed.
        probed = [m for e, m in calls if e == "/chat/completions"]
        self.assertEqual(probed, ["good-free", "bad-free"])


class TimeoutTests(V1Base):
    def test_cycle_timeout_follows_deadline(self):
        self.assertEqual(llm.cycle_timeout(300), 300)
        llm.CYCLE_DEADLINE = time.monotonic() + 40
        try:
            self.assertLessEqual(llm.cycle_timeout(300), 40)
            self.assertGreaterEqual(llm.cycle_timeout(300), 5)
        finally:
            llm.CYCLE_DEADLINE = None

    def test_gh_timeout_follows_cycle_deadline(self):
        seen = []

        def capture(cmd, input=None, capture_output=False, text=False, timeout=None):
            seen.append(timeout)
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        with patch.object(ci.subprocess, "run", side_effect=capture):
            ci._gh("repos/o/r")
        self.assertEqual(seen, [60])
        llm.CYCLE_DEADLINE = time.monotonic() + 12
        try:
            with patch.object(ci.subprocess, "run", side_effect=capture):
                ci._gh("repos/o/r")
        finally:
            llm.CYCLE_DEADLINE = None
        self.assertLessEqual(seen[1], 12)
        self.assertGreaterEqual(seen[1], 5)


class AllowlistTests(unittest.TestCase):
    def test_allowlist_refuses_unlisted_verify(self):
        fake = FakeGH([])
        with patch.dict(ci.CFG, {"ci_verify_allowlist": ["cd frontend && npx tsc --noEmit"]}):
            with patch.object(ci.subprocess, "run", side_effect=fake):
                with self.assertRaises(llm.Failure) as ctx:
                    ci.github_trigger("o/r", "t1", "a" * 40, "true", "verify.yml")
        self.assertIn("CI_VERIFY_NOT_ALLOWED", str(ctx.exception))
        self.assertEqual(fake.dispatched, [])

    def test_allowlist_allows_listed_verify(self):
        fake = FakeGH([])
        cmd = "cd frontend && npx tsc --noEmit"
        with patch.dict(ci.CFG, {"ci_verify_allowlist": [cmd]}):
            with patch.object(ci.subprocess, "run", side_effect=fake):
                run_id = ci.github_trigger("o/r", "t1", "a" * 40, cmd, "verify.yml", 4)
        self.assertEqual(run_id, "gh:" + ci.acceptance_id(4, "a" * 40, cmd))
        self.assertEqual(len(fake.dispatched), 1)
        self.assertIn("inputs[verify_cmd]=" + cmd, fake.dispatched[0])


class AFKCorrectionTests(V11Base):
    def _set_exploration(self, head=None):
        self.set_exploration()
        self.db.execute(
            "UPDATE projects SET delivered_version=?, explore_not_before=0 WHERE id=1",
            (head or self.head,))
        self.refresh_project()

    def test_large_idea_is_deferred_not_dropped(self):
        self._set_exploration()
        self.explore_json = {"ideas": [{
            "title": "Medium rewrite", "rationale": "bigger",
            "person_helped": "user", "evidence": "some gap",
            "size": "medium", "files": ["src/**"],
            "acceptance": "test -f src/wordcount.py"}]}
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertFalse(runner.explore(self.db, self.refresh_project()))
        row = self.refresh_project()
        deferred = json.loads(row["deferred_ideas_json"])
        self.assertEqual([d["title"] for d in deferred], ["Medium rewrite"])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM tasks WHERE origin='explore'")
            .fetchone()[0], 0)
        wait = self.events(stage="explore_wait")
        self.assertEqual(len(wait), 1)
        self.assertIn("new commits land", wait[0]["summary"])
        self.assertIn("cooldown", wait[0]["summary"])

    def test_deferred_idea_splits_next_round(self):
        self._set_exploration()
        parent = {"title": "Medium rewrite", "rationale": "bigger",
                  "person_helped": "user", "evidence": "some gap",
                  "size": "medium", "files": ["src/**"],
                  "acceptance": "test -f src/wordcount.py"}
        self.db.execute("UPDATE projects SET deferred_ideas_json=? WHERE id=1",
                        (json.dumps([parent]),))
        self.explore_json = {"ideas": [{
            "title": "Rewrite part one", "rationale": "first split",
            "person_helped": "user", "evidence": "some gap",
            "size": "small", "files": ["src/**"],
            "acceptance": "test -f src/wordcount.py",
            "split_of": "Medium rewrite"}]}
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.explore(self.db, self.refresh_project()))
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE origin='explore'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("Split of: Medium rewrite", rows[0]["prompt"])
        deferred = json.loads(self.refresh_project()["deferred_ideas_json"])
        self.assertEqual(deferred, [])

    def test_new_commit_bypasses_cooldown(self):
        p = self.deliver()
        self.assertGreater(p["explore_not_before"], time.time())
        self.calls.clear()
        # A new commit lands while the milestone cooldown still runs.
        (self.cwd / "src" / "extra.py").write_text("x = 1\n")
        runner.git(self.cwd, "add", "src/extra.py")
        runner.git(self.cwd, "commit", "-qm", "Extra file")
        surveyed_head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        with patch.object(llm, "request", side_effect=self.fake_request):
            runner.run_once(max_seconds=60)
        # The survey ran instead of a zero-call wait, against the new
        # commit (the later build commit does not rewrite the baseline).
        self.assertGreater(len(self.calls), 0)
        self.assertEqual(len(self.events(stage="explore_round")), 1)
        self.assertEqual(self.refresh_project()["explore_head"], surveyed_head)

    def test_created_round_also_cools_down(self):
        self._set_exploration()
        self.explore_json = explore_ideas(1)
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.explore(self.db, self.refresh_project()))
        self.assertGreater(
            self.refresh_project()["explore_not_before"], time.time())


class ReviewerSolTests(V1Base):
    def _done_task(self, tid="t1"):
        self.add_task(tid, "Add word count", status="done")
        self.db.execute("UPDATE tasks SET commit_sha=? WHERE id=?", (self.head, tid))
        return self.db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    def test_reviewer_escalates_to_sol_for_high_tier_dispute(self):
        # Free models and glm-5.3 all fail failover-eligible; a high-tier
        # task may then use the normally-authorised Sol for the review.
        self.set_autonomous()
        task = self._done_task()
        self.db.execute("UPDATE tasks SET tier='high' WHERE id='t1'")
        task = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        seen = []

        def stub_call(self, model, stage, dynamic, sandbox="read-only",
                      go=False, direct=False):
            seen.append(model)
            if model == runner.CFG["coder_default"]:
                return json.dumps(REVIEW_ACCEPT)
            raise llm.Failure("RATE_LIMITED")

        client = llm.Clients(self.db, self.project, "t1")
        with patch.object(llm, "request", side_effect=self.fake_request):
            with patch.object(llm.Clients, "call", stub_call):
                result = runner.reviewer(self.db, self.project, task, client, {}, "")
        self.assertFalse(result["continue"])
        self.assertIn(runner.CFG["coder_default"], seen)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["review_count"], 1)

    def test_reviewer_does_not_use_sol_for_normal_tier(self):
        # The same failure chain on a normal-tier task stops at glm-5.3:
        # Sol is for important disputes only.
        self.set_autonomous()
        task = self._done_task()
        seen = []

        def stub_call(self, model, stage, dynamic, sandbox="read-only",
                      go=False, direct=False):
            seen.append(model)
            raise llm.Failure("RATE_LIMITED")

        client = llm.Clients(self.db, self.project, "t1")
        with patch.object(llm, "request", side_effect=self.fake_request):
            with patch.object(llm.Clients, "call", stub_call):
                with self.assertRaises(llm.Failure):
                    runner.reviewer(self.db, self.project, task, client, {}, "")
        self.assertNotIn(runner.CFG["coder_default"], seen)


if __name__ == "__main__":
    unittest.main()
