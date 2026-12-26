"""Missing, signed-out and unreadable AI tools never read as 100% left."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from advisor import compute_advice, compute_daily_tank
from db import UsageDB
from delegate import choose_worker
from providers import SIGN_IN, UNAVAILABLE, UNUSED, usage_pools
from queue_service import worker_pools
from task_queue import select_worker


class ProviderStateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.db = UsageDB(self.home / "db" / "usage.db")
        self.now = int(time.time())
        self.cfg = {"roots": {
            "claude_projects": str(self.home / ".claude" / "projects"),
            "codex_sessions": str(self.home / ".codex" / "sessions"),
            "antigravity_brains": [str(self.home / "brain")],
        }}
        self.agy = None
        for name in ("find_claude_bin", "find_codex_bin"):
            p = patch(f"delegate.{name}", return_value=None)
            p.start()
            self.addCleanup(p.stop)
        p = patch("delegate.find_agy_bin", side_effect=lambda: self.agy)
        p.start()
        self.addCleanup(p.stop)

    def write(self, name, content):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

    def sign_in(self):
        self.write(".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "x", "expiresAt": 1}})
        self.write(".codex/auth.json", {"auth_mode": "chatgpt", "tokens": {"access_token": "x"}})

    def limits(self, provider, five, weekly, resets_in=3600):
        self.db.upsert_rate_limit({
            "provider": provider, "captured_at": self.now,
            "primary_used_pct": five, "primary_resets_at": self.now + resets_in,
            "secondary_used_pct": weekly, "secondary_resets_at": self.now + 86400,
        })

    def claude_event(self):
        self.db.upsert_events([{
            "event_id": "c", "provider": "claude_code", "session_id": "s", "timestamp": self.now - 60, "model": "m",
            "input_tokens": 10, "cache_write_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 10, "source_file": "f",
        }])

    def pools(self):
        return usage_pools(self.db.query_dual_window_usage(), self.cfg)

    def test_missing_tools_are_left_out(self):
        self.write(".claude/claude-status/_overlay.json", {})
        self.write(".claude/steer-inbox/x.json", {})
        self.assertEqual(self.pools(), {})
        self.write("brain/chat/transcript.jsonl", "")
        self.assertEqual(self.pools()["antigravity_gemini"]["note"], UNUSED)

    def test_signed_out_beats_old_numbers(self):
        self.write(".claude/projects/x.jsonl", "")
        self.write(".codex/config.toml", "")
        self.claude_event()
        self.limits("claude_live", 5, 5)
        self.limits("codex", 5, 5)
        for key in ("claude_code", "codex"):
            pool = self.pools()[key]
            self.assertEqual((pool["rem_5h"], pool["rem_7d"], pool["note"]), (None, None, SIGN_IN))
        self.write(".codex/config.toml", 'cli_auth_credentials_store = "keyring"')
        self.assertEqual(self.pools()["codex"]["rem_5h"], 95.0)

    def test_unused_unavailable_and_estimate(self):
        self.sign_in()
        self.agy = "agy.exe"
        self.assertEqual({p["note"] for p in self.pools().values()}, {UNUSED})
        for source in ("claude", "codex"):
            self.db.upsert_file_state(source, source, 1, 1)
        pools = self.pools()
        self.assertEqual((pools["claude_code"]["note"], pools["codex"]["note"]), (UNAVAILABLE, UNAVAILABLE))
        self.claude_event()
        claude = self.pools()["claude_code"]
        self.assertTrue(claude["est"])
        self.assertIsNotNone(claude["rem_5h"])
        self.limits("claude_live", 30, 40)
        claude = self.pools()["claude_code"]
        self.assertEqual((claude["rem_5h"], claude["est"], claude["note"]), (70.0, False, ""))

    def test_expired_window_is_full_but_unreported_one_is_unknown(self):
        self.sign_in()
        self.limits("codex", 80, None, resets_in=-5)
        codex = self.pools()["codex"]
        self.assertEqual((codex["rem_5h"], codex["rem_7d"]), (100.0, None))

    def test_unknown_tools_stay_out_of_advice_budget_and_worker_choice(self):
        self.sign_in()
        self.agy = "agy.exe"
        self.limits("antigravity_gemini", 60, 60)
        res = choose_worker(self.db, self.cfg, do_sync=False, codex_bin="codex.exe", agy_bin="agy.exe")
        self.assertEqual(res["recommended_worker"], "gemini")
        self.assertFalse(res["offload_recommended"])
        self.assertEqual(res["advice"]["split_line"], "~100% Antigravity")
        pools = self.pools()
        only_known = {"antigravity_gemini": pools["antigravity_gemini"]}
        self.assertEqual(compute_daily_tank(pools, self.now), compute_daily_tank(only_known, self.now))
        with patch("queue_service.worker_binary", return_value="x.exe"):
            workers = worker_pools(pools, None)
            nobody = worker_pools({}, None)
        self.assertEqual(select_worker("auto", workers, 0, 0, self.now), "gemini")
        self.assertIsNone(select_worker("auto", nobody, 0, 0, self.now))
        self.assertEqual(compute_daily_tank({}, self.now)["pct_text"], "—")
        self.assertEqual(compute_advice({}, self.now)["top_worker"], "")


if __name__ == "__main__":
    unittest.main()
