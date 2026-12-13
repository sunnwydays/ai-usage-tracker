"""Unit tests for delegate.py routing, binary discovery, commands, and central plans."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DEFAULT_LIMITS
from db import UsageDB
from delegate import (
    build_agy_cmd,
    build_codex_cmd,
    choose_worker,
    ensure_project_plans,
    find_agy_bin,
    find_codex_bin,
)


class TestDelegate(unittest.TestCase):
    def test_binary_discovery_on_machine(self) -> None:
        codex = find_codex_bin()
        agy = find_agy_bin()
        self.assertIsNotNone(codex, "Expected bundled VS Code codex.exe on this machine")
        self.assertTrue(Path(codex).exists())
        self.assertIsNotNone(agy, "Expected agy.exe under .gemini/bin on this machine")
        self.assertTrue(Path(agy).exists())

    def test_ensure_project_plans_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "_plans"
            paths = ensure_project_plans("ai-tutor-god", plans_root=root)
            self.assertTrue(paths["project_dir"].is_dir())
            self.assertTrue(paths["plans"].is_dir())
            self.assertTrue(paths["done"].is_dir())
            self.assertTrue(paths["handoff"].is_file())
            txt = paths["handoff"].read_text(encoding="utf-8")
            self.assertIn("ai-tutor-god Handoff", txt)

    def test_choose_worker_by_usage_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = UsageDB(Path(tmp) / "usage.db")
            now = int(time.time())
            # Make Claude low (90% used of 10M 5h), Codex 10% used (90% left), AG Gemini 40% used (60% left)
            db.upsert_events(
                [
                    {
                        "event_id": "cl1",
                        "provider": "claude_code",
                        "session_id": "s",
                        "timestamp": now - 600,
                        "model": "claude-opus-5-5",
                        "input_tokens": 9_000_000,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 9_000_000,
                        "source_file": "c.jsonl",
                    },
                    {
                        "event_id": "ag1",
                        "provider": "antigravity_gemini",
                        "session_id": "s",
                        "timestamp": now - 600,
                        "model": "gemini-4-neon-high",
                        "input_tokens": 4_000_000,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 4_000_000,
                        "source_file": "a.jsonl",
                    },
                ]
            )
            db.upsert_rate_limit(
                {
                    "provider": "codex",
                    "captured_at": now - 60,
                    "plan_type": "plus",
                    "primary_used_pct": 10.0,
                    "primary_window_min": 300,
                    "primary_resets_at": now + 14400,
                    "secondary_used_pct": 10.0,
                    "secondary_window_min": 10080,
                    "secondary_resets_at": now + 500000,
                    "credits_balance": None,
                    "credits_unlimited": False,
                }
            )
            cfg = {
                "limits": {
                    "claude_code": {"5h": 10_000_000, "7d": 50_000_000},
                    "antigravity_gemini": {"5h": 10_000_000, "7d": 50_000_000},
                    "antigravity_partner": DEFAULT_LIMITS["antigravity_partner"],
                },
                "reset_anchors": {},
            }

            res = choose_worker(db, cfg, do_sync=False, codex_bin="codex.exe", agy_bin="agy.exe")
            self.assertTrue(res["offload_recommended"])
            self.assertEqual(res["recommended_worker"], "codex")

            # Now make Codex nearly exhausted (95% used) -> should pick gemini
            db.upsert_rate_limit(
                {
                    "provider": "codex",
                    "captured_at": now - 10,
                    "plan_type": "plus",
                    "primary_used_pct": 95.0,
                    "primary_window_min": 300,
                    "primary_resets_at": now + 14400,
                    "secondary_used_pct": 90.0,
                    "secondary_window_min": 10080,
                    "secondary_resets_at": now + 500000,
                    "credits_balance": None,
                    "credits_unlimited": False,
                }
            )
            res2 = choose_worker(db, cfg, do_sync=False, codex_bin="codex.exe", agy_bin="agy.exe")
            self.assertEqual(res2["recommended_worker"], "gemini")

    def test_command_builders(self) -> None:
        c_write = build_codex_cmd("C:\\codex.exe", "C:\\repo", Path("C:\\tmp\\out.txt"), mode="write", model="gpt-6.2-sol")
        self.assertIn("workspace-write", c_write)
        self.assertIn("-m", c_write)
        self.assertEqual(c_write[-1], "-")

        c_rev = build_codex_cmd("C:\\codex.exe", "C:\\repo", Path("C:\\tmp\\out.txt"), mode="review")
        self.assertIn("read-only", c_rev)

        a_write = build_agy_cmd("C:\\agy.exe", Path("C:\\_plans\\p\\.last_brief.md"), mode="write", model="gemini-4-neon-high")
        self.assertIn("--print", a_write)
        self.assertIn("auto", a_write)
        self.assertIn("--model", a_write)

        a_rev = build_agy_cmd("C:\\agy.exe", Path("C:\\_plans\\p\\.last_brief.md"), mode="review")
        self.assertIn("plan", a_rev)


if __name__ == "__main__":
    unittest.main()
