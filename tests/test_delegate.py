"""Unit tests for delegate.py routing, .env loading, model/effort tiers, and prompt engineering."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DEFAULT_LIMITS, load_dotenv
from db import UsageDB
from delegate import (
    _compose_worker_prompt,
    build_agy_cmd,
    build_codex_cmd,
    choose_worker,
    ensure_project_plans,
    find_agy_bin,
    find_codex_bin,
    resolve_worker_model_and_effort,
)


class TestDelegate(unittest.TestCase):
    def test_load_dotenv_parsing_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# Comment line\n"
                "TEST_PORTABLE_A=hello_world\n"
                'TEST_PORTABLE_B="quoted value"\n'
                "TEST_PORTABLE_EMPTY=\n",
                encoding="utf-8",
            )
            os.environ["TEST_PORTABLE_A"] = "preexisting"
            os.environ.pop("TEST_PORTABLE_B", None)
            try:
                parsed = load_dotenv(env_file)
                self.assertEqual(parsed["TEST_PORTABLE_A"], "hello_world")
                self.assertEqual(parsed["TEST_PORTABLE_B"], "quoted value")
                # Existing non-empty env var takes precedence
                self.assertEqual(os.environ["TEST_PORTABLE_A"], "preexisting")
                self.assertEqual(os.environ["TEST_PORTABLE_B"], "quoted value")
            finally:
                os.environ.pop("TEST_PORTABLE_A", None)
                os.environ.pop("TEST_PORTABLE_B", None)
                os.environ.pop("TEST_PORTABLE_EMPTY", None)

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

    def test_resolve_worker_model_and_effort_tiers(self) -> None:
        m_cs, e_cs = resolve_worker_model_and_effort("codex", tier="standard")
        self.assertEqual(m_cs, "gpt-6.2-sol")
        self.assertEqual(e_cs, "medium")

        m_cd, e_cd = resolve_worker_model_and_effort("codex", tier="deep", effort="high")
        self.assertEqual(m_cd, "gpt-6.2-astra")
        self.assertEqual(e_cd, "high")

        m_gs, e_gs = resolve_worker_model_and_effort("gemini", tier="standard")
        self.assertEqual(m_gs, "gemini-4-hydrogen-medium")
        self.assertEqual(e_gs, "medium")

        m_gd, e_gd = resolve_worker_model_and_effort("gemini", tier="deep", effort="high")
        self.assertEqual(m_gd, "gemini-4-neon-high")
        self.assertEqual(e_gd, "high")

    def test_choose_worker_by_usage_headroom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = UsageDB(Path(tmp) / "usage.db")
            now = int(time.time())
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

    def test_command_builders_and_prompt_engineering(self) -> None:
        plans = Path("C:\\plans")
        c_write = build_codex_cmd(
            "C:\\codex.exe",
            "C:\\repo",
            Path("C:\\tmp\\out.txt"),
            mode="write",
            model="gpt-6.2-sol",
            effort="medium",
            plans_root=plans,
        )
        self.assertIn("workspace-write", c_write)
        self.assertIn("-m", c_write)
        self.assertIn('model_reasoning_effort="medium"', c_write)
        self.assertEqual(c_write[-1], "-")

        c_rev = build_codex_cmd(
            "C:\\codex.exe",
            "C:\\repo",
            Path("C:\\tmp\\out.txt"),
            mode="review",
            effort="high",
            plans_root=plans,
        )
        self.assertIn("read-only", c_rev)
        self.assertIn('model_reasoning_effort="high"', c_rev)

        a_write = build_agy_cmd(
            "C:\\agy.exe",
            Path("C:\\plans\\p\\.last_brief.md"),
            mode="write",
            model="gemini-4-neon-medium",
            effort="medium",
            plans_root=plans,
        )
        self.assertIn("--print", a_write)
        self.assertIn("auto", a_write)
        self.assertIn("--model", a_write)
        self.assertIn("--effort", a_write)

        a_rev = build_agy_cmd(
            "C:\\agy.exe",
            Path("C:\\plans\\p\\.last_brief.md"),
            mode="review",
            effort="low",
            plans_root=plans,
        )
        self.assertIn("plan", a_rev)

        p_write = _compose_worker_prompt(
            task="Add widget",
            cwd="C:\\repo",
            handoff_path=Path("C:\\plans\\p\\HANDOFF.md"),
            plan_path=None,
            mode="write",
            worker="codex",
            model="gpt-6.2-astra",
            effort="medium",
            tier="deep",
        )
        self.assertIn("principal software engineer", p_write)
        self.assertIn("Subagents & Parallelism", p_write)
        self.assertIn("Verification", p_write)
        self.assertIn("HANDOFF.md", p_write)

        p_rev = _compose_worker_prompt(
            task="Review auth",
            cwd="C:\\repo",
            handoff_path=Path("C:\\plans\\p\\HANDOFF.md"),
            plan_path="C:\\plans\\p\\plans\\01.md",
            mode="review",
            worker="gemini",
            model="gemini-4-hydrogen-medium",
            effort="medium",
            tier="standard",
        )
        self.assertIn("do NOT modify any source files", p_rev)
        self.assertIn("file:line", p_rev)


if __name__ == "__main__":
    unittest.main()
