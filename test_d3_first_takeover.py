"""D3 first-takeover planning tests (2026-12-02 user decision).

Independent acceptance evidence for D3 only: a project with
last_audited_sha NULL must be planned from a BOUNDED overview, never
from a full-history (root) diff; the baseline must stay NULL until a
plan actually completes (never fabricated); incremental planning with a
real baseline keeps using the diff, with oversized diffs truncated and
the truncation recorded -- never silently dropped.

Offline only: isolated temp STATE, no real model calls.
"""
import json
import unittest
from unittest.mock import patch

import llm_clients as llm
import runner
from test_dynamic_quota import QuotaBase

PLAN_JSON = json.dumps({"direction": "ON_TRACK", "tasks": [
    {"title": "First task", "tier": "normal", "prompt": "Do the first thing",
     "allowed_files": [], "verify_cmd": "true"}]})


class TestD3FirstTakeover(QuotaBase):
    def _capture_prompt(self):
        prompts = []

        def _call(self_client, model, stage, prompt, go=False):
            prompts.append(prompt)
            return PLAN_JSON
        return patch.object(llm.Clients, "call", _call), prompts

    def _add_file_commit(self, name, content):
        (self.cwd / name).write_text(content)
        runner.git(self.cwd, "add", name)
        runner.git(self.cwd, "commit", "-qm", f"Add {name}")
        return runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()

    def test_first_takeover_prompt_uses_bounded_overview_not_root_diff(self):
        # A large file committed after the initial commit makes the
        # root diff huge; with last_audited_sha NULL the old code sent
        # the whole thing to the planner (757KB -> $1.64 L2 bound).
        marker = "D3_UNIQUE_MARKER_CONTENT_LINE"
        big = "".join(f"{marker} {i}\n" for i in range(3000))
        head = self._add_file_commit("big.txt", big)
        self.assertIsNone(self.project()["last_audited_sha"])
        patcher, prompts = self._capture_prompt()
        with patcher:
            self.assertTrue(runner.plan(self.db, self.project()))
        self.assertTrue(prompts, "planner was never called")
        joined = "\n".join(prompts)
        self.assertNotIn(marker, joined,
                         "full root diff leaked into the planner prompt")
        self.assertIn("FIRST-TAKEOVER OVERVIEW", joined)
        self.assertIn("Test goal", joined)
        self.assertLess(len(joined), 30000,
                        "first-takeover prompt must stay bounded")
        # The task was really planned and inserted.
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM tasks").fetchone()[0], 1)
        # The baseline is established only by this real completed plan
        # (not fabricated): it now equals the HEAD at completion. (The
        # arch refresh commits ARCHITECTURE.md during the plan, so the
        # completion HEAD is one commit past the pre-plan HEAD.)
        head_after = runner.git(self.cwd, "rev-parse", "HEAD").decode().strip()
        self.assertEqual(self.project()["last_audited_sha"], head_after)
        self.assertNotEqual(head_after, head)

    def test_incremental_mode_still_uses_diff(self):
        # With a real audited baseline, planning keeps using the
        # baseline..HEAD diff.
        self.db.execute("UPDATE projects SET last_audited_sha=? WHERE id=1",
                        (self.head,))
        marker = "INCREMENTAL_UNIQUE_MARKER"
        self._add_file_commit("small.txt", marker + "\n")
        patcher, prompts = self._capture_prompt()
        with patcher:
            self.assertTrue(runner.plan(self.db, self.project()))
        joined = "\n".join(prompts)
        self.assertIn(marker, joined,
                      "incremental mode must still send the real diff")
        self.assertNotIn("FIRST-TAKEOVER OVERVIEW", joined)

    def test_incremental_diff_truncation_is_recorded(self):
        # An oversized incremental diff is truncated, and the truncation
        # is recorded as an event -- never silently dropped.
        self.db.execute("UPDATE projects SET last_audited_sha=? WHERE id=1",
                        (self.head,))
        marker = "TRUNCATED_TAIL_MARKER"
        big = ("filler line\n" * 40000) + marker + "\n"
        self.assertGreater(len(big), runner.MAX_PLAN_DIFF_BYTES)
        self._add_file_commit("huge.txt", big)
        patcher, prompts = self._capture_prompt()
        with patcher:
            self.assertTrue(runner.plan(self.db, self.project()))
        joined = "\n".join(prompts)
        self.assertNotIn(marker, joined,
                         "tail of an oversized diff must not reach the prompt")
        self.assertIn("[plan context truncated:", joined)
        row = self.db.execute(
            "SELECT summary FROM events WHERE stage='plan_context_truncated'").fetchone()
        self.assertIsNotNone(row, "truncation must leave an audit event")
        self.assertIn("kept", row[0])


if __name__ == "__main__":
    unittest.main()
