"""Unit tests for parsers, SQLite aggregation, and incremental sync."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import UsageDB
from parsers import (
    parse_antigravity_transcript,
    parse_claude_jsonl,
    parse_codex_jsonl,
    sync_all,
)


def _iso(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestParsersAndDB(unittest.TestCase):
    def test_claude_dedup_and_subagents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".claude" / "projects" / "projA"
            sub = root / "subagents"
            sub.mkdir(parents=True)

            main_file = root / "sess1.jsonl"
            sub_file = sub / "agent-1.jsonl"

            # Same message.id appearing twice (streaming chunk -> final chunk)
            rows = [
                {
                    "type": "assistant",
                    "sessionId": "sess1",
                    "timestamp": "2026-12-12T20:00:00Z",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-opus-5-5",
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 100,
                            "cache_read_input_tokens": 500,
                            "output_tokens": 50,
                            "output_tokens_details": {"thinking_tokens": 20},
                        },
                    },
                },
                {
                    "type": "assistant",
                    "sessionId": "sess1",
                    "timestamp": "2026-12-12T20:00:02Z",
                    "message": {
                        "id": "msg_1",
                        "model": "claude-opus-5-5",
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 100,
                            "cache_read_input_tokens": 500,
                            "output_tokens": 150,
                            "output_tokens_details": {"thinking_tokens": 40},
                        },
                    },
                },
                "malformed json line {{{",
            ]
            main_file.write_text(
                "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows),
                encoding="utf-8",
            )

            sub_file.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "sessionId": "sess1",
                        "timestamp": "2026-12-12T20:01:00Z",
                        "message": {
                            "id": "msg_sub_1",
                            "model": "claude-sonnet-5-5",
                            "usage": {
                                "input_tokens": 5,
                                "cache_creation_input_tokens": 20,
                                "cache_read_input_tokens": 30,
                                "output_tokens": 45,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            ev_main = parse_claude_jsonl(main_file)
            self.assertEqual(len(ev_main), 1)
            self.assertEqual(ev_main[0]["output_tokens"], 150)
            self.assertEqual(ev_main[0]["reasoning_tokens"], 40)
            self.assertEqual(ev_main[0]["total_tokens"], 10 + 100 + 500 + 150)

            ev_sub = parse_claude_jsonl(sub_file)
            self.assertEqual(len(ev_sub), 1)
            self.assertEqual(ev_sub[0]["total_tokens"], 100)

    def test_codex_non_cached_math_dedup_and_rate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "rollout-1.jsonl"
            lines = [
                {"timestamp": "2026-12-12T20:00:00Z", "type": "session_meta", "payload": {"id": "codex-s1"}},
                {"timestamp": "2026-12-12T20:00:01Z", "type": "turn_context", "payload": {"model": "gpt-6.2-astra"}},
                {
                    "timestamp": "2026-12-12T20:00:05Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"total_tokens": 1000},
                            "last_token_usage": {
                                "input_tokens": 800,
                                "cached_input_tokens": 600,
                                "cache_write_input_tokens": 0,
                                "output_tokens": 200,
                                "reasoning_output_tokens": 50,
                                "total_tokens": 1000,
                            },
                        },
                        "rate_limits": {
                            "plan_type": "plus",
                            "primary": {"used_percent": 12.0, "window_minutes": 300, "resets_at": 1797200000},
                            "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": 1797500000},
                            "credits": {"has_credits": True, "unlimited": False, "balance": "200.0"},
                        },
                    },
                },
                # Duplicate cumulative total -> must be skipped
                {
                    "timestamp": "2026-12-12T20:00:06Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"total_tokens": 1000},
                            "last_token_usage": {
                                "input_tokens": 800,
                                "cached_input_tokens": 600,
                                "output_tokens": 200,
                                "total_tokens": 1000,
                            },
                        },
                        "rate_limits": {
                            "plan_type": "plus",
                            "primary": {"used_percent": 15.0, "window_minutes": 300, "resets_at": 1797200000},
                            "secondary": {"used_percent": 31.0, "window_minutes": 10080, "resets_at": 1797500000},
                            "credits": {"has_credits": True, "unlimited": False, "balance": "199.5"},
                        },
                    },
                },
            ]
            f.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")

            events, rl = parse_codex_jsonl(f)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["model"], "gpt-6.2-astra")
            self.assertEqual(events[0]["input_tokens"], 200)  # 800 - 600
            self.assertEqual(events[0]["cache_read_tokens"], 600)
            self.assertEqual(events[0]["output_tokens"], 200)
            self.assertEqual(events[0]["total_tokens"], 1000)

            self.assertIsNotNone(rl)
            self.assertEqual(rl["primary_used_pct"], 15.0)
            self.assertEqual(rl["credits_balance"], "199.5")

    def test_codex_blocked_request_keeps_last_real_limits(self) -> None:
        real = {
            "primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 1797200000},
            "secondary": {"used_percent": 69.0, "window_minutes": 10080, "resets_at": 1797500000},
        }
        blank = {"limit_id": "premium", "primary": None, "secondary": None, "credits": {"balance": "0"}}
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "rollout-1.jsonl"

            def parse(*limits):
                f.write_text("\n".join(json.dumps({
                    "timestamp": f"2026-12-12T20:00:0{i}Z",
                    "payload": {"type": "token_count", "info": None, "rate_limits": rl},
                }) for i, rl in enumerate(limits)), encoding="utf-8")
                return parse_codex_jsonl(f)[1]

            self.assertEqual(parse(real, blank)["primary_used_pct"], 100.0)
            self.assertIsNone(parse(blank))

    def test_antigravity_pool_split_and_cross_dir_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ag1 = base / ".gemini" / "antigravity" / "brain" / "conv-123" / ".system_generated" / "logs"
            ag2 = base / ".gemini" / "antigravity-ide" / "brain" / "conv-123" / ".system_generated" / "logs"
            ag1.mkdir(parents=True)
            ag2.mkdir(parents=True)

            t_lines = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-12T20:00:00Z",
                    "model": "claude-sonnet-5-5-medium",
                    "input_tokens": 1000,
                    "cache_read_tokens": 2000,
                    "output_tokens": 300,
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-12T20:02:00Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 500,
                    "cache_read_tokens": 1500,
                    "output_tokens": 200,
                },
            ]
            content = "\n".join(json.dumps(x) for x in t_lines)
            (ag1 / "transcript.jsonl").write_text(content, encoding="utf-8")
            (ag2 / "transcript.jsonl").write_text(content, encoding="utf-8")

            ev1 = parse_antigravity_transcript(ag1 / "transcript.jsonl")
            self.assertEqual(len(ev1), 2)
            self.assertEqual(ev1[0]["provider"], "antigravity_partner")
            self.assertEqual(ev1[1]["provider"], "antigravity_gemini")

            db = UsageDB(base / "usage.db")
            cfg = {
                "roots": {
                    "claude_projects": str(base / ".claude" / "projects"),
                    "codex_sessions": str(base / ".codex" / "sessions"),
                    "antigravity_brains": [
                        str(base / ".gemini" / "antigravity" / "brain"),
                        str(base / ".gemini" / "antigravity-ide" / "brain"),
                    ],
                },
                "extra_roots": [],
            }
            res = sync_all(db, cfg)
            self.assertEqual(res["files_parsed"], 2)

            dash = db.query_dashboard("all", now_ts=2000000000)
            self.assertEqual(dash["providers"]["antigravity_partner"]["turns"], 1)
            self.assertEqual(dash["providers"]["antigravity_partner"]["total_tokens"], 3300)
            self.assertEqual(dash["providers"]["antigravity_gemini"]["turns"], 1)
            self.assertEqual(dash["providers"]["antigravity_gemini"]["total_tokens"], 2200)

    def test_incremental_sync_and_time_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            claude_dir = base / "claude"
            codex_dir = base / "codex"
            claude_dir.mkdir()
            codex_dir.mkdir()

            now_ts = int(datetime.datetime(2026, 12, 12, 18, 0, 0).timestamp())
            ts_2h = now_ts - 2 * 3600
            ts_2d = now_ts - 2 * 86400
            ts_10d = now_ts - 10 * 86400

            cfile = claude_dir / "s.jsonl"
            c_rows = [
                {
                    "sessionId": "s",
                    "timestamp": _iso(ts_2h),
                    "message": {"id": "m1", "model": "claude-opus-5-5", "usage": {"input_tokens": 100, "output_tokens": 50}},
                },
                {
                    "sessionId": "s",
                    "timestamp": _iso(ts_2d),
                    "message": {"id": "m2", "model": "claude-opus-5-5", "usage": {"input_tokens": 200, "output_tokens": 50}},
                },
                {
                    "sessionId": "s",
                    "timestamp": _iso(ts_10d),
                    "message": {"id": "m3", "model": "claude-opus-5-5", "usage": {"input_tokens": 400, "output_tokens": 50}},
                },
            ]
            cfile.write_text("\n".join(json.dumps(r) for r in c_rows), encoding="utf-8")

            codex_file = codex_dir / "r.jsonl"
            codex_file.write_text(
                json.dumps(
                    {
                        "timestamp": _iso(ts_2h),
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "rate_limits": {
                                "plan_type": "plus",
                                "primary": {"used_percent": 40.0, "window_minutes": 300, "resets_at": now_ts - 10},
                                "secondary": {"used_percent": 55.0, "window_minutes": 10080, "resets_at": now_ts + 3600},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            db = UsageDB(base / "usage.db")
            cfg = {
                "roots": {
                    "claude_projects": str(claude_dir),
                    "codex_sessions": str(codex_dir),
                    "antigravity_brains": [],
                },
                "extra_roots": [],
            }

            r1 = sync_all(db, cfg)
            self.assertEqual(r1["files_parsed"], 2)

            # Second sync with unchanged files should skip both
            r2 = sync_all(db, cfg)
            self.assertEqual(r2["files_parsed"], 0)

            # Grow file -> should re-parse
            with cfile.open("a", encoding="utf-8") as fh:
                fh.write(
                    "\n"
                    + json.dumps(
                        {
                            "sessionId": "s",
                            "timestamp": _iso(ts_2h + 60),
                            "message": {"id": "m4", "model": "claude-opus-5-5", "usage": {"input_tokens": 30, "output_tokens": 20}},
                        }
                    )
                )
            r3 = sync_all(db, cfg)
            self.assertEqual(r3["files_parsed"], 1)

            d_5h = db.query_dashboard("5h", now_ts=now_ts)
            self.assertEqual(d_5h["providers"]["claude_code"]["total_tokens"], 200)
            self.assertTrue(d_5h["codex_rate_limits"]["primary_expired"])
            self.assertFalse(d_5h["codex_rate_limits"]["secondary_expired"])

            d_today = db.query_dashboard("today", now_ts=now_ts)
            self.assertEqual(d_today["providers"]["claude_code"]["total_tokens"], 200)

            d_7d = db.query_dashboard("7d", now_ts=now_ts)
            self.assertEqual(d_7d["providers"]["claude_code"]["total_tokens"], 450)

            d_all = db.query_dashboard("all", now_ts=now_ts)
            self.assertEqual(d_all["providers"]["claude_code"]["total_tokens"], 900)

    def test_dual_window_weighted_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = UsageDB(base / "usage.db")
            now_ts = 1_800_000_000
            db.upsert_events(
                [
                    {
                        "event_id": "e1",
                        "provider": "claude_code",
                        "session_id": "s1",
                        "timestamp": now_ts - 3600,
                        "model": "claude-opus-5-5",
                        "input_tokens": 100,
                        "cache_write_tokens": 200,
                        "cache_read_tokens": 1000,
                        "output_tokens": 50,
                        "reasoning_tokens": 0,
                        "total_tokens": 1350,
                        "source_file": "x.jsonl",
                    },
                    {
                        "event_id": "e2",
                        "provider": "claude_code",
                        "session_id": "s1",
                        "timestamp": now_ts - 2 * 86400,
                        "model": "claude-opus-5-5",
                        "input_tokens": 100,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                        "reasoning_tokens": 0,
                        "total_tokens": 200,
                        "source_file": "x.jsonl",
                    },
                ]
            )
            db.upsert_rate_limit(
                {
                    "provider": "codex",
                    "captured_at": now_ts - 60,
                    "plan_type": "plus",
                    "primary_used_pct": 22.0,
                    "primary_window_min": 300,
                    "primary_resets_at": now_ts - 5,
                    "secondary_used_pct": 55.0,
                    "secondary_window_min": 10080,
                    "secondary_resets_at": now_ts + 7200,
                    "credits_balance": "100",
                    "credits_unlimited": False,
                }
            )
            dual = db.query_dual_window_usage(now_ts=now_ts)
            cl = dual["providers"]["claude_code"]
            # e1 weighted = 100 + 1.25*200 + 0.1*1000 + 5*50 = 100 + 250 + 100 + 250 = 700
            # e2 weighted = 100 + 5*100 = 600
            self.assertAlmostEqual(cl["w_5h"], 700.0)
            self.assertAlmostEqual(cl["w_7d"], 1300.0)
            self.assertEqual(cl["oldest_5h_ts"], now_ts - 3600)
            self.assertEqual(cl["oldest_7d_ts"], now_ts - 2 * 86400)
            self.assertTrue(dual["codex_rate_limits"]["primary_expired"])
            self.assertFalse(dual["codex_rate_limits"]["secondary_expired"])

    def test_fixed_windows_daily_triggers_and_weekly_rollover(self) -> None:
        from db import _resolve_fixed_window

        with tempfile.TemporaryDirectory() as tmp:
            db = UsageDB(Path(tmp) / "usage.db")
            day_base = datetime.datetime(2026, 12, 12, 0, 0, 0)
            t = lambda h, m=0: int((day_base + datetime.timedelta(hours=h, minutes=m)).timestamp())

            # 1. Fixed 5h bucket replay: resets after 5h, next event starts a new bucket
            evs = [t(1, 0), t(3, 0), t(7, 30)]
            s, e = _resolve_fixed_window(evs, 5 * 3600, now_ts=t(6, 5))
            self.assertIsNone(s)
            self.assertIsNone(e)

            s2, e2 = _resolve_fixed_window(evs, 5 * 3600, now_ts=t(9, 0))
            self.assertEqual(s2, t(7, 30))
            self.assertEqual(e2, t(12, 30))

            # 2. Daily scheduled triggers (05:05, 10:15, 15:25) open buckets proactively
            triggers = ["05:05", "10:15", "15:25"]
            # Message at 12:00 falls inside the 10:15->15:15 bucket, then 15:25->20:25 opens next!
            s_trig, e_trig = _resolve_fixed_window(
                [t(12, 0)], 5 * 3600, now_ts=t(16, 0), daily_triggers=triggers
            )
            self.assertEqual(s_trig, t(15, 25))
            self.assertEqual(e_trig, t(20, 25))

            # After 20:25 passes with no evening messages, bucket is reset (None)
            s_after, e_after = _resolve_fixed_window(
                [t(12, 0)], 5 * 3600, now_ts=t(20, 30), daily_triggers=triggers
            )
            self.assertIsNone(s_after)
            self.assertIsNone(e_after)

            # 3. Fixed weekly schedule rolls forward cleanly 7d after anchor passes
            anc_7d = t(20, 0)  # Dec 12 8 PM
            s_w, e_w = _resolve_fixed_window(
                [], 7 * 86400, now_ts=t(20, 5), anchor_end_ts=anc_7d, fixed_schedule=True
            )
            self.assertEqual(s_w, anc_7d)
            self.assertEqual(e_w, anc_7d + 7 * 86400)

            # 4. Anchored window excludes events from before (anchor - duration)
            anc_5h = t(15, 0)
            db.upsert_events(
                [
                    {
                        "event_id": "old",
                        "provider": "claude_code",
                        "session_id": "s",
                        "timestamp": t(9, 30),  # before 10:00 start
                        "model": "claude",
                        "input_tokens": 500,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 500,
                        "source_file": "a.jsonl",
                    },
                    {
                        "event_id": "cur",
                        "provider": "claude_code",
                        "session_id": "s",
                        "timestamp": t(11, 0),
                        "model": "claude",
                        "input_tokens": 200,
                        "cache_write_tokens": 0,
                        "cache_read_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_tokens": 200,
                        "source_file": "a.jsonl",
                    },
                ]
            )
            dual = db.query_dual_window_usage(
                now_ts=t(12, 0),
                reset_anchors={"claude_code": {"5h": anc_5h, "7d": None, "weekly_fixed": True}},
            )
            self.assertAlmostEqual(dual["providers"]["claude_code"]["w_5h"], 200.0)
            self.assertEqual(dual["providers"]["claude_code"]["resets_5h_at"], anc_5h)

    def test_advisor_usage_only_and_preference(self) -> None:
        from advisor import _round_split_to_100, compute_advice

        now = 1_800_000_000

        # 1. Claude low 7d (9%) despite high 5h (88%) -> protect Claude, pick Codex/AG first
        pools1 = {
            "claude_code": {"label": "Claude Code", "short": "Claude", "rem_5h": 88.0, "rem_7d": 9.0, "resets_5h_at": now + 9000, "resets_7d_at": now + 75600},
            "codex": {"label": "Codex", "short": "Codex", "rem_5h": 100.0, "rem_7d": 100.0, "resets_5h_at": now + 17000, "resets_7d_at": now + 600000},
            "antigravity_gemini": {"label": "Antigravity (Gemini)", "short": "AG Gemini", "rem_5h": 75.0, "rem_7d": 93.0, "resets_5h_at": now + 9900, "resets_7d_at": now + 590000},
            "antigravity_partner": {"label": "Antigravity (Partner)", "short": "AG Partner", "rem_5h": 98.0, "rem_7d": 99.0, "resets_5h_at": now + 9700, "resets_7d_at": now + 590000},
        }
        adv1 = compute_advice(pools1, now_ts=now, preferred="claude_code")
        self.assertNotIn("Claude", adv1["spend_first"])
        self.assertIn("Save Claude", adv1["watch_out"])
        self.assertIn("Codex", adv1["spend_first"])
        self.assertNotIn("·", adv1["spend_first"])
        self.assertNotIn("·", adv1["watch_out"])
        self.assertNotIn("·", adv1["split_line"])

        # 2. All pools at 100% -> Claude Code preferred first, split sums to 100%
        pools2 = {
            "claude_code": {"label": "Claude Code", "short": "Claude", "rem_5h": 100.0, "rem_7d": 100.0, "resets_5h_at": None, "resets_7d_at": now + 500000},
            "codex": {"label": "Codex", "short": "Codex", "rem_5h": 100.0, "rem_7d": 100.0, "resets_5h_at": None, "resets_7d_at": now + 500000},
            "antigravity_gemini": {"label": "Antigravity (Gemini)", "short": "AG Gemini", "rem_5h": 100.0, "rem_7d": 100.0, "resets_5h_at": None, "resets_7d_at": None},
            "antigravity_partner": {"label": "Antigravity (Partner)", "short": "AG Partner", "rem_5h": 100.0, "rem_7d": 100.0, "resets_5h_at": None, "resets_7d_at": None},
        }
        adv2 = compute_advice(pools2, now_ts=now, preferred="claude_code")
        self.assertTrue(adv2["spend_first"].startswith("Claude Code (preferred)"))
        split2 = _round_split_to_100({"a": 125.0, "b": 100.0, "c": 100.0, "d": 100.0})
        self.assertEqual(sum(split2.values()), 100)

        # 3. Expiring 5h window (1h left, 80% 5h, 80% 7d) receives expiring bonus
        pools3 = {
            "claude_code": {"label": "Claude Code", "short": "Claude", "rem_5h": 80.0, "rem_7d": 80.0, "resets_5h_at": now + 14400, "resets_7d_at": now + 500000},
            "codex": {"label": "Codex", "short": "Codex", "rem_5h": 80.0, "rem_7d": 80.0, "resets_5h_at": now + 3600, "resets_7d_at": now + 500000},
        }
        adv3 = compute_advice(pools3, now_ts=now, preferred="claude_code")
        self.assertTrue(adv3["spend_first"].startswith("Codex"))
        self.assertIn("Codex 5h resets", adv3["watch_out"])

        # 4. All pools exhausted (0%) -> safe fallback with no division error
        pools4 = {
            "claude_code": {"label": "Claude Code", "short": "Claude", "rem_5h": 0.0, "rem_7d": 0.0, "resets_5h_at": now + 3600, "resets_7d_at": now + 86400},
            "codex": {"label": "Codex", "short": "Codex", "rem_5h": 0.0, "rem_7d": 0.0, "resets_5h_at": now + 3600, "resets_7d_at": now + 86400},
        }
        adv4 = compute_advice(pools4, now_ts=now, preferred="claude_code")
        self.assertEqual(adv4["spend_first"], "None — wait for reset")
        self.assertIn("exhausted", adv4["split_line"])

    def test_overlay_pace_tick_and_min_width_helpers(self) -> None:
        from overlay import compute_scaled_min_width, compute_week_left_pct

        now = 1_800_000_000
        self.assertIsNone(compute_week_left_pct(None, now))
        self.assertIsNone(compute_week_left_pct(now - 10, now))
        self.assertIsNone(compute_week_left_pct(now, now))
        self.assertAlmostEqual(compute_week_left_pct(now + int(3.5 * 86400), now), 50.0)
        self.assertAlmostEqual(compute_week_left_pct(now + 10 * 86400, now), 100.0)

        self.assertEqual(compute_scaled_min_width(360, 96.0 / 72.0, 300), 360)
        self.assertEqual(compute_scaled_min_width(360, 144.0 / 72.0, 400), 540)
        self.assertEqual(compute_scaled_min_width(360, 96.0 / 72.0, 420), 420)

    def test_compute_daily_tank(self) -> None:
        from advisor import compute_daily_tank

        now = 1_800_000_000

        def make_pools(rem_7d: float, days_left: float | None) -> dict[str, dict]:
            rst = None if days_left is None else now + int(round(days_left * 86400))
            return {
                "claude_code": {"rem_7d": rem_7d, "resets_7d_at": rst},
                "codex": {"rem_7d": rem_7d, "resets_7d_at": rst},
                "antigravity_gemini": {"rem_7d": rem_7d, "resets_7d_at": rst},
                "antigravity_partner": {"rem_7d": rem_7d, "resets_7d_at": rst},
            }

        # 1. Start of Day 3 (5.0 days left), 2/7 used -> 100% tank left
        t1 = compute_daily_tank(make_pools(500.0 / 7.0, 5.0), now_ts=now)
        self.assertAlmostEqual(t1["tank_pct"], 100.0, places=3)
        self.assertAlmostEqual(t1["bar_pct"], 100.0, places=3)
        self.assertEqual(t1["status"], "healthy")
        self.assertEqual(t1["status_text"], "100% left")
        self.assertIs(t1["compact"], False)
        self.assertEqual(t1["pct_text"], "100% left")

        # 2. Half of Day 3 spent -> 50% tank left
        t2 = compute_daily_tank(make_pools(450.0 / 7.0, 5.0), now_ts=now)
        self.assertAlmostEqual(t2["tank_pct"], 50.0, places=3)
        self.assertEqual(t2["status"], "healthy")
        self.assertIs(t2["compact"], False)

        # 3. Full Day 3 target spent -> 0% on pace (compact)
        t3 = compute_daily_tank(make_pools(400.0 / 7.0, 5.0), now_ts=now)
        self.assertAlmostEqual(t3["tank_pct"], 0.0, places=3)
        self.assertEqual(t3["status"], "on_pace")
        self.assertEqual(t3["status_text"], "0% · on pace")
        self.assertIs(t3["compact"], True)
        self.assertEqual(t3["pct_text"], "0%")

        # 4. Day 2 overspend (5.8 days left, 50% remaining = 50% used) -> -150% tank (compact)
        t4 = compute_daily_tank(make_pools(50.0, 5.8), now_ts=now)
        self.assertAlmostEqual(t4["tank_pct"], -150.0, places=2)
        self.assertEqual(t4["bar_pct"], 0.0)
        self.assertEqual(t4["status"], "slow_down")
        self.assertEqual(t4["status_text"], "-150% · slow down")
        self.assertIs(t4["compact"], True)
        self.assertEqual(t4["pct_text"], "-150%")

        # 5. Under-spending / surplus (Day 3, 90% remaining) -> surplus
        t5 = compute_daily_tank(make_pools(90.0, 5.0), now_ts=now)
        self.assertGreater(t5["tank_pct"], 105.0)
        self.assertEqual(t5["bar_pct"], 100.0)
        self.assertEqual(t5["status"], "surplus")
        self.assertIn("spend more", t5["status_text"])
        self.assertIs(t5["compact"], False)

        # 5b. Slightly negative on-pace (~-4%) and tiny negative rounding to 0% (no "-0%")
        t5b = compute_daily_tank(make_pools((400.0 / 7.0) - (4.0 / 7.0), 5.0), now_ts=now)
        self.assertIs(t5b["compact"], True)
        self.assertEqual(t5b["status"], "on_pace")
        self.assertEqual(t5b["pct_text"], "-4%")

        t5c = compute_daily_tank(make_pools((400.0 / 7.0) - (0.1 / 7.0), 5.0), now_ts=now)
        self.assertIs(t5c["compact"], True)
        self.assertEqual(t5c["status"], "on_pace")
        self.assertEqual(t5c["pct_text"], "0%")

        # 6. Staggered pools with antigravity_partner weight=0 normalizes remaining 3
        staggered = {
            "claude_code": {"rem_7d": 500.0 / 7.0, "resets_7d_at": now + 5 * 86400},
            "codex": {"rem_7d": 500.0 / 7.0, "resets_7d_at": now + 5 * 86400},
            "antigravity_gemini": {"rem_7d": 500.0 / 7.0, "resets_7d_at": now + 5 * 86400},
            "antigravity_partner": {"rem_7d": 0.0, "resets_7d_at": now + 6 * 86400},
        }
        t6 = compute_daily_tank(
            staggered,
            now_ts=now,
            weights={
                "claude_code": 0.30,
                "codex": 0.30,
                "antigravity_gemini": 0.30,
                "antigravity_partner": 0.0,
            },
        )
        self.assertAlmostEqual(t6["tank_pct"], 100.0, places=3)
        self.assertEqual(t6["status"], "healthy")

        # 7. resets_7d_at is None defaults safely to Day 1 (100% tank at 100% remaining)
        t7 = compute_daily_tank(make_pools(100.0, None), now_ts=now)
        self.assertAlmostEqual(t7["tank_pct"], 100.0, places=3)
        self.assertEqual(t7["status"], "healthy")


    def test_claude_quota_limits_snap_and_merge(self) -> None:
        from db import resolve_pool_remaining
        from parsers import parse_claude_jsonl_with_limits

        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            f1 = base / "s1.jsonl"
            f2 = base / "s2.jsonl"
            f1.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "type": "assistant",
                                "sessionId": "s1",
                                "timestamp": _iso(now - 600),
                                "message": {
                                    "id": "m1",
                                    "model": "claude-sonnet-5-6",
                                    "usage": {"input_tokens": 100, "output_tokens": 50},
                                },
                            }
                        ),
                        json.dumps(
                            {
                                "type": "assistant",
                                "timestamp": _iso(now - 300),
                                "quotaLimits": {
                                    "status": "rejected",
                                    "rateLimitType": "five_hour",
                                    "resetsAt": now + 3600,
                                },
                            }
                        ),
                    ]
                ),
                encoding="utf-8",
            )
            f2.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "timestamp": _iso(now - 200),
                        "quotaLimits": {
                            "status": "rejected",
                            "rateLimitType": "seven_day",
                            "resetsAt": now + 86400,
                        },
                    }
                ),
                encoding="utf-8",
            )

            ev1, rl1 = parse_claude_jsonl_with_limits(f1)
            self.assertEqual(len(ev1), 1)
            self.assertIsNotNone(rl1)
            self.assertEqual(rl1["primary_used_pct"], 100.0)
            self.assertIsNone(rl1["secondary_resets_at"])

            _, rl2 = parse_claude_jsonl_with_limits(f2)
            self.assertIsNotNone(rl2)
            self.assertIsNone(rl2["primary_resets_at"])
            self.assertEqual(rl2["secondary_used_pct"], 100.0)

            db = UsageDB(base / "usage.db")
            db.upsert_rate_limit(rl1, merge_windows=True)
            db.upsert_rate_limit(rl2, merge_windows=True)
            dual = db.query_dual_window_usage(now_ts=now)
            st = {"w_5h": 100.0, "resets_5h_at": now + 100, "w_7d": 100.0, "resets_7d_at": now + 200}
            lim = {"5h": 10_000.0, "7d": 100_000.0}

            active = resolve_pool_remaining("claude_code", st, lim, dual["rate_limits"], now, calibrated=True)
            self.assertEqual(active["rem_5h"], 0.0)
            self.assertEqual(active["resets_5h_at"], now + 3600)
            self.assertEqual(active["rem_7d"], 0.0)
            self.assertEqual(active["resets_7d_at"], now + 86400)
            self.assertEqual(active["tag"], "Cal.")

            after = db.query_dual_window_usage(now_ts=now + 4000)
            expired = resolve_pool_remaining("claude_code", st, lim, after["rate_limits"], now + 4000, calibrated=True)
            self.assertGreater(expired["rem_5h"], 90.0)
            self.assertEqual(expired["rem_7d"], 0.0)

    def test_fetch_antigravity_live_rate_limits(self) -> None:
        from unittest.mock import MagicMock, patch
        from db import resolve_pool_remaining
        from parsers import fetch_antigravity_rate_limits

        fake_json = json.dumps(
            {
                "command": {
                    "name": "usage",
                    "data": {
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.62, "reset_time": "2026-12-27T22:00:00Z"},
                                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.47, "reset_time": "2026-12-26T07:00:00Z"},
                                ],
                            },
                            {
                                "name": "Claude and GPT models",
                                "buckets": [
                                    {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
                                    {"id": "3p-5h", "window": "5h", "remaining_fraction": 0.9},
                                ],
                            },
                        ]
                    },
                }
            }
        )
        fake_proc = MagicMock(returncode=0, stdout=fake_json)
        with patch("parsers._find_agy_bin", return_value="agy.exe"), patch("parsers.subprocess.run", return_value=fake_proc):
            snaps = fetch_antigravity_rate_limits(now_ts=1_798_260_000)

        self.assertEqual(len(snaps), 2)
        by_prov = {s["provider"]: s for s in snaps}
        self.assertAlmostEqual(by_prov["antigravity_gemini"]["primary_used_pct"], 53.0, places=2)
        self.assertAlmostEqual(by_prov["antigravity_gemini"]["secondary_used_pct"], 38.0, places=2)
        self.assertAlmostEqual(by_prov["antigravity_partner"]["primary_used_pct"], 10.0, places=2)
        self.assertAlmostEqual(by_prov["antigravity_partner"]["secondary_used_pct"], 0.0, places=2)

        with tempfile.TemporaryDirectory() as tmp:
            db = UsageDB(Path(tmp) / "usage.db")
            for s in snaps:
                db.upsert_rate_limit(s)
            dual = db.query_dual_window_usage(now_ts=1_798_260_000)
            st = {"w_5h": 1.0, "resets_5h_at": None, "w_7d": 1.0, "resets_7d_at": None}
            lim = {"5h": 1_000_000.0, "7d": 10_000_000.0}
            res = resolve_pool_remaining("antigravity_gemini", st, lim, dual["rate_limits"], 1_798_260_000)
            self.assertEqual(res["tag"], "Live")
            self.assertAlmostEqual(res["rem_5h"], 47.0, places=2)
            self.assertAlmostEqual(res["rem_7d"], 62.0, places=2)

    def test_ag_partner_hidden_by_default_and_toggles(self) -> None:
        from unittest.mock import patch
        from config import DEFAULT_CONFIG
        from overlay import UsageOverlayApp

        self.assertIs(DEFAULT_CONFIG["show_antigravity_partner"], False)

        with tempfile.TemporaryDirectory() as tmp:
            db = UsageDB(Path(tmp) / "usage.db")
            cfg = dict(DEFAULT_CONFIG)
            cfg["roots"] = {"claude_projects": str(Path(tmp) / "c"), "codex_sessions": str(Path(tmp) / "x"), "antigravity_brains": []}
            with patch("overlay.save_config"), patch("overlay.write_overlay_presence"):
                app = UsageOverlayApp(db=db, cfg=cfg, start_minimized=True, claude_status_dir=Path(tmp) / "s")
                try:
                    self.assertEqual(app._cards["antigravity_gemini"]["title_lbl"].cget("text"), "Antigravity")
                    self.assertEqual(app._cards["antigravity_partner"]["outer"].winfo_manager(), "")
                    app.toggle_antigravity_partner()
                    self.assertIs(app._show_ag_partner, True)
                    self.assertEqual(app._cards["antigravity_gemini"]["title_lbl"].cget("text"), "Antigravity (Gemini)")
                    self.assertEqual(app._cards["antigravity_partner"]["outer"].winfo_manager(), "pack")
                finally:
                    app.root.destroy()


if __name__ == "__main__":
    unittest.main()
