"""AUTONOMOUS-V1.1 regression tests (offline, mock provider, mock CI).

Covers the V1.1 additions on top of the V1 suite (which stays green):
- exploration mode: ALL_DONE records a milestone instead of ending the
  project; the cooldown wake makes zero model calls; the survey creates
  at most explore_max_ideas_per_round small, evidenced tasks, and
  exploration tasks are reviewed by the AFK criterion
- CI claim: a run triggered by a cycle that died before persisting
  ci_run_id is claimed, not re-triggered
- orphan recovery keeps the full acceptance gate: an autonomous orphan
  commit waits for CI instead of being marked done on local verify
- mock CI is refused in production (allow_mock_ci off); a GitHub
  trigger failure keeps the task waiting instead of dissolving the gate
- once_cycle_max_seconds is an effective bound: a model call that
  would start past the deadline is refused mid-task
- the GitHub Actions provider (claim-first dispatch, poll mapping,
  missing gh) with a stubbed gh CLI; no network, no repo, no upload

Every model call is mocked (llm.request is stubbed). Each test uses an
isolated temp STATE directory and a temp git repo. No test makes a real
model API call, starts ssk, or redeems a Codex card.
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ci
import db
import llm_clients as llm
import runner
from test_autonomous_v1 import V1Base, ok_chat


def explore_ideas(n_small=2, extra=()):
    ideas = []
    for i in range(n_small):
        ideas.append({
            "title": f"Improve word count {i}",
            "rationale": f"Small real improvement {i}",
            "person_helped": "the user, when counting words",
            "evidence": "word count exists but has no edge-case handling",
            "size": "small",
            "files": ["src/**"],
            "acceptance": "test -f src/wordcount.py",
        })
    ideas.extend(extra)
    return {"ideas": ideas}


FILTER_IDEAS = explore_ideas(2, extra=[
    {"title": "Medium rewrite", "rationale": "bigger", "person_helped": "user",
     "evidence": "some gap", "size": "medium", "files": ["src/**"],
     "acceptance": "test -f src/wordcount.py"},
    {"title": "Missing file idea", "rationale": "points nowhere",
     "person_helped": "user", "evidence": "none", "size": "small",
     "files": ["src/missing.py"], "acceptance": "test -f src/missing.py"},
    {"title": "Trivial acceptance", "rationale": "no proof",
     "person_helped": "user", "evidence": "none", "size": "small",
     "files": ["src/**"], "acceptance": "true"},
    {"title": "Second real idea", "rationale": "another small gain",
     "person_helped": "user", "evidence": "word count lacks a test",
     "size": "small", "files": ["src/**"],
     "acceptance": "grep -q count_words src/wordcount.py"},
])


class V11Base(V1Base):
    def setUp(self):
        super().setUp()
        (self.cwd / "src").mkdir(exist_ok=True)
        (self.cwd / "src" / "wordcount.py").write_text(
            "def count_words(s):\n    return len(s.split())\n")
        runner.git(self.cwd, "add", "src/wordcount.py")
        runner.git(self.cwd, "commit", "-qm", "Add wordcount")
        self.head = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.explore_json = FILTER_IDEAS
        self.enterContext(patch.dict(runner.CFG, {
            "explore_cooldown_seconds": 86400,
            "explore_max_ideas_per_round": 3}))

    def fake_request(self, endpoint, session, payload=None, direct=False):
        content = payload["messages"][-1]["content"] if payload else ""
        if "Survey this project for worthwhile improvements" in content:
            self.calls.append(("/chat/completions", payload["model"] if payload else None))
            return ok_chat(json.dumps(self.explore_json))
        return super().fake_request(endpoint, session, payload, direct)

    def set_exploration(self):
        self.set_autonomous()
        self.db.execute(
            "UPDATE projects SET exploration_mode=1 WHERE id=1")
        self.refresh_project()

    def deliver(self):
        """Run one full cycle (task + ALL_DONE) in exploration mode and
        return the project row. The milestone must be recorded, not done."""
        self.set_exploration()
        self.add_task("t1", "Add word count")
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.run_once(max_seconds=60))
        return self.refresh_project()


class ExplorationTests(V11Base):
    def test_all_done_becomes_milestone_not_project_done(self):
        p = self.deliver()
        self.assertEqual(p["status"], "active")
        # The milestone records the version that was actually delivered
        # (task commit + architecture refresh), not the pre-task head.
        head_now = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.assertEqual(p["delivered_version"], head_now)
        self.assertEqual(p["phase"], "waiting")
        self.assertEqual(len(self.events(stage="milestone")), 1)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")

    def test_cooldown_wake_makes_zero_model_calls(self):
        self.deliver()
        before = len(self.calls)
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertFalse(runner.run_once(max_seconds=60))
        self.assertEqual(len(self.calls), before)

    def test_explore_round_creates_filtered_tasks(self):
        self.deliver()
        # Cooldown expired: the next wake surveys and builds the best
        # small, evidenced ideas only (3 of the 6 candidates qualify:
        # the medium, the missing-file and the trivial-acceptance ideas
        # are all dropped).
        self.db.execute("UPDATE projects SET explore_not_before=0 WHERE id=1")
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.run_once(max_seconds=60))
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE origin='explore' ORDER BY seq").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["title"] for r in rows],
                         ["Improve word count 0", "Improve word count 1",
                          "Second real idea"])
        self.assertEqual(len(self.events(stage="explore_round")), 1)
        # One explore task was dispatched in the same cycle; the other waits.
        statuses = sorted(r["status"] for r in rows)
        self.assertIn("done", statuses)
        self.assertIn("pending", statuses)
        # The project is still active: exploration never ends it.
        self.assertEqual(self.refresh_project()["status"], "active")

    def test_explore_round_caps_at_three(self):
        self.set_exploration()
        self.db.execute(
            "UPDATE projects SET delivered_version=?, explore_not_before=0 WHERE id=1",
            (self.head,))
        self.explore_json = explore_ideas(5)
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.explore(
                self.db, self.refresh_project()))
        rows = self.db.execute(
            "SELECT * FROM tasks WHERE origin='explore'").fetchall()
        self.assertEqual(len(rows), 3)

    def test_explore_with_no_ideas_waits(self):
        self.set_exploration()
        self.db.execute(
            "UPDATE projects SET delivered_version=?, explore_not_before=0 WHERE id=1",
            (self.head,))
        self.explore_json = {"ideas": []}
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertFalse(runner.explore(
                self.db, self.refresh_project()))
        self.assertEqual(len(self.events(stage="explore_wait")), 1)
        self.assertGreater(
            self.refresh_project()["explore_not_before"], time.time())
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM tasks WHERE origin='explore'")
            .fetchone()[0], 0)


class CIClaimTests(V11Base):
    def test_claim_after_lost_identity(self):
        # A run was triggered, then the cycle died before persisting
        # ci_run_id. The next wake claims the existing run: one run
        # file, task done, no duplicate trigger.
        self.set_autonomous()
        task = self.add_task("t1", "Add word count")
        run_id = ci.trigger(self.state, 1, "t1", self.head, "true", self.cwd)
        self.db.execute(
            "UPDATE tasks SET status='waiting_ci', commit_sha=? WHERE id='t1'",
            (self.head,))
        with patch.object(llm, "request", side_effect=self.fake_request):
            runner.poll_acceptance(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ci_run_id"], run_id)
        self.assertEqual(row["ci_status"], "success")
        self.assertEqual(len(list((self.state / "ci-runs").glob("*.json"))), 1)
        self.assertEqual(len(self.events("t1", "ci_accepted")), 1)

    def test_no_diff_task_triggers_ci_with_base_sha(self):
        # Regression for the 2026-12-01 task -1 crash: a no-diff task
        # (no new commit, commit_sha None) was left waiting_ci after its
        # first trigger failed on the allowlist. poll_acceptance passed
        # the None commit_sha to trigger_acceptance, which crashed on
        # commit_sha[:12] after the SSK run was already triggered. The
        # retry now verifies the base HEAD the task was built on.
        self.set_autonomous()
        self.add_task("t1", "Add word count")
        self.db.execute(
            "UPDATE tasks SET status='waiting_ci', commit_sha=NULL, base_sha=? WHERE id='t1'",
            (self.head,))
        with patch.object(llm, "request", side_effect=self.fake_request):
            runner.poll_acceptance(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["commit_sha"], self.head)
        self.assertIsNotNone(row["ci_run_id"])
        self.assertEqual(len(self.events("t1", "ci_triggered")), 1)

    def test_mock_claim_finds_terminal_run(self):
        run_id = ci.trigger(self.state, 1, "t1", self.head, "true", self.cwd)
        ci.poll(self.state, run_id)
        self.assertEqual(ci.claim(self.state, "t1", self.head), run_id)
        self.assertIsNone(ci.claim(self.state, "t1", "deadbeef"))

    def test_orphan_commit_waits_for_ci(self):
        # Autonomous orphan: local re-verification passes, but the task
        # is NOT done -- it waits for the full CI gate.
        self.set_autonomous()
        self.add_task("t1", "Add word count")
        self.db.execute("UPDATE tasks SET status='running', base_sha=? WHERE id='t1'",
                        (self.head,))
        (self.cwd / "src" / "text_stats.py").write_text(
            "def count_words(s):\n    return len(s.split())\n")
        runner.git(self.cwd, "add", "src/text_stats.py")
        runner.git(self.cwd, "commit", "-qm", "[t1] Add word count")
        orphan_sha = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        runner.reconcile_after_restart(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "waiting_ci")
        self.assertIsNotNone(row["ci_run_id"])
        self.assertEqual(row["commit_sha"], orphan_sha)
        self.assertEqual(len(self.events("t1", "orphan_recovered")), 1)
        with patch.object(llm, "request", side_effect=self.fake_request):
            runner.poll_acceptance(self.db)
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ci_status"], "success")
        self.assertEqual(len(self.events("t1", "ci_accepted")), 1)


class ProductionGuardTests(V11Base):
    def test_mock_ci_refused_without_allow_flag(self):
        # Production default: autonomous dispatch with mock CI is
        # refused outright -- zero model calls, throttled alarm, task stays.
        self.set_autonomous()
        self.add_task("t1", "Add word count")
        with patch.dict(runner.CFG, {"allow_mock_ci": False}):
            with patch.object(llm, "request", side_effect=self.fake_request):
                self.assertFalse(runner.run_once(max_seconds=60))
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.events(stage="mock_ci_blocked")), 1)
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0],
            "pending")
        # The test flag re-enables it: the same cycle then dispatches.
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.run_once(max_seconds=60))

    def test_github_trigger_failure_keeps_gate(self):
        # No repository configured: the commit lands, the trigger fails,
        # and the task waits -- it is never silently marked done, and
        # the next wake retries without a new model call.
        self.set_autonomous()
        self.add_task("t1", "Add word count")
        with patch.dict(runner.CFG, {"ci_provider": "github", "github_repo": ""}):
            with patch.object(llm, "request", side_effect=self.fake_request):
                self.assertTrue(runner.run_once(max_seconds=60))
                self.assertFalse(runner.run_once(max_seconds=60))
        row = self.db.execute("SELECT * FROM tasks WHERE id='t1'").fetchone()
        self.assertEqual(row["status"], "waiting_ci")
        self.assertEqual(len(self.events("t1", "ci_trigger_failed")), 1)
        # Fixture has 2 commits (initial + wordcount) + the task commit.
        self.assertEqual(self.git_log_count(), 3)
        # Exactly one code call: the retry wake makes zero model calls
        # (no review yet -- review runs only after CI accepts the commit).
        self.assertEqual(len(self.calls), 1)


class DeadlineTests(V11Base):
    def test_cycle_deadline_aborts_mid_task(self):
        # The first model call sleeps past the cycle deadline and
        # returns a large diff, so the L1 audit would be the next call.
        # That call must never start: the task aborts back to pending
        # with no commit and no dispatch-failure recorded.
        self.add_task("t1", "Add word count")
        big = ("--- /dev/null\n+++ b/src/big.py\n@@ -0,0 +1,40 @@\n" +
               "".join(f"+line_{i} = {i}\n" for i in range(40)))

        def slow_fake(endpoint, session, payload=None, direct=False):
            if endpoint == "/models":
                return self.fake_request(endpoint, session, payload, direct)
            content = payload["messages"][-1]["content"] if payload else ""
            self.calls.append(("/chat/completions", payload["model"] if payload else None))
            if "Audit diff, JSON verdict" in content:
                return ok_chat(json.dumps({"verdict": "PASS", "cheating_detected": False,
                                           "issues": []}))
            time.sleep(0.3)
            return ok_chat("```diff\n" + big + "\n```")

        with patch.object(llm, "request", side_effect=slow_fake):
            self.assertFalse(runner.run_once(max_seconds=0.2))
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0],
            "pending")
        # Fixture has 2 commits (initial + wordcount); the aborted task
        # committed nothing.
        self.assertEqual(self.git_log_count(), 2)
        self.assertEqual(len([c for c in self.calls if c[0] == "/chat/completions"]), 1)
        self.assertEqual(len(self.events("t1", "task_blocked")), 0)
        # With the deadline cleared the same task completes normally.
        with patch.object(llm, "request", side_effect=self.fake_request):
            self.assertTrue(runner.run_once(max_seconds=60))
        self.assertEqual(
            self.db.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0],
            "done")


class FakeGH:
    """Stub for ci.subprocess.run answering gh api calls."""
    def __init__(self, runs, missing=False):
        self.runs = runs
        self.missing = missing
        self.dispatched = []

    def __call__(self, cmd, input=None, capture_output=False, text=False, timeout=None):
        if self.missing:
            raise FileNotFoundError("gh")
        path = cmd[2]
        if "actions/runs" in path:
            return SimpleNamespace(returncode=0,
                                  stdout=json.dumps({"workflow_runs": self.runs}),
                                  stderr="")
        if "dispatches" in path:
            self.dispatched.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0,
                              stdout=json.dumps({"default_branch": "main"}),
                              stderr="")


def gh_run(run_id, sha, status="completed", conclusion="success", accept_id=None):
    title = f"verify {sha}" + (f" {accept_id}" if accept_id else "")
    return {"id": run_id, "path": ".github/workflows/verify.yml",
            "displayTitle": title, "status": status,
            "conclusion": conclusion, "created_at": "2026-11-30T00:00:00Z"}


class GitHubProviderTests(unittest.TestCase):
    def setUp(self):
        # V1.2 §5: the production allowlist does not contain "true";
        # these provider tests control it explicitly instead.
        self.enterContext(patch.dict(ci.CFG, {"ci_verify_allowlist": ["true"]}))

    def test_claim_finds_existing_run(self):
        sha = "a" * 40
        accept_id = ci.acceptance_id("", sha, "true")
        fake = FakeGH([gh_run(123, sha, accept_id=accept_id)])
        with patch.object(ci.subprocess, "run", side_effect=fake):
            rec = ci.github_claim("o/r", sha, "verify.yml", accept_id)
        self.assertEqual(rec["run_id"], f"gh:{accept_id}")
        self.assertEqual(rec["gh_run_id"], 123)
        self.assertEqual(rec["status"], "success")

    def test_claim_ignores_other_acceptance_config(self):
        # V1.2 §5: two tasks on the same commit with different verify
        # commands must not claim each other's run.
        sha = "a" * 40
        other_id = ci.acceptance_id("", sha, "other-command")
        fake = FakeGH([gh_run(123, sha, accept_id=other_id)])
        with patch.object(ci.subprocess, "run", side_effect=fake):
            rec = ci.github_claim("o/r", sha, "verify.yml",
                                  ci.acceptance_id("", sha, "true"))
        self.assertIsNone(rec)

    def test_trigger_claims_instead_of_dispatching(self):
        sha = "b" * 40
        accept_id = ci.acceptance_id("", sha, "true")
        fake = FakeGH([gh_run(456, sha, status="in_progress", conclusion=None,
                              accept_id=accept_id)])
        with patch.object(ci.subprocess, "run", side_effect=fake):
            run_id = ci.github_trigger("o/r", "t1", sha, "true", "verify.yml")
        self.assertEqual(run_id, f"gh:{accept_id}")
        self.assertEqual(fake.dispatched, [])

    def test_trigger_dispatches_when_absent(self):
        sha = "c" * 40
        fake = FakeGH([])
        with patch.object(ci.subprocess, "run", side_effect=fake):
            run_id = ci.github_trigger("o/r", "t1", sha, "true", "verify.yml")
        accept_id = ci.acceptance_id("", sha, "true")
        self.assertEqual(run_id, f"gh:{accept_id}")
        self.assertEqual(len(fake.dispatched), 1)
        cmd = fake.dispatched[0]
        self.assertIn("ref=main", cmd)
        self.assertIn(f"inputs[commit_sha]={sha}", cmd)
        self.assertIn("inputs[verify_cmd]=true", cmd)
        self.assertIn(f"inputs[accept_id]={accept_id}", cmd)

    def test_poll_no_run_is_pending(self):
        sha = "d" * 40
        fake = FakeGH([])
        with patch.object(ci.subprocess, "run", side_effect=fake):
            rec = ci.github_poll("o/r", sha, "verify.yml",
                                 ci.acceptance_id("", sha, "true"))
        self.assertEqual(rec["status"], "pending")

    def test_poll_failure_maps_conclusion(self):
        sha = "e" * 40
        accept_id = ci.acceptance_id("", sha, "true")
        fake = FakeGH([gh_run(789, sha, conclusion="failure", accept_id=accept_id)])
        with patch.object(ci.subprocess, "run", side_effect=fake):
            rec = ci.github_poll("o/r", sha, "verify.yml", accept_id)
        self.assertEqual(rec["status"], "failure")
        self.assertIn("conclusion: failure", rec["stderr_tail"])

    def test_missing_gh_is_configuration_failure(self):
        fake = FakeGH([], missing=True)
        with patch.object(ci.subprocess, "run", side_effect=fake):
            with self.assertRaises(llm.Failure) as ctx:
                ci.github_claim("o/r", "f" * 40, "verify.yml")
        self.assertIn("CI_NOT_CONFIGURED", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
