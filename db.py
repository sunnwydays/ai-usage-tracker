"""SQLite persistence and aggregation layer for AI Usage Tracker."""

from __future__ import annotations

from contextlib import contextmanager
import datetime
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

from config import DB_PATH

PROVIDERS = (
    "claude_code",
    "codex",
    "antigravity_gemini",
    "antigravity_partner",
    "gemini_cli",
)


CLAUDE_LIVE_KEEP_S = 900  # how long a live Claude reading beats the log estimate


def _expand_daily_triggers(hhmm_list: list[str], now_ts: int, min_ts: int) -> list[int]:
    """Expand daily local wall-clock trigger times (HH:MM) into UTC epoch timestamps in [min_ts, now_ts]."""
    parsed: list[tuple[int, int]] = []
    for item in hhmm_list:
        if not isinstance(item, str) or ":" not in item:
            continue
        try:
            hh_s, mm_s = item.strip().split(":", 1)
            hh, mm = int(hh_s), int(mm_s)
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                parsed.append((hh, mm))
        except ValueError:
            continue
    if not parsed or now_ts < min_ts:
        return []

    start_date = datetime.date.fromtimestamp(max(0, min_ts - 86400))
    end_date = datetime.date.fromtimestamp(now_ts)
    out: list[int] = []
    day = start_date
    while day <= end_date:
        for hh, mm in parsed:
            ts = int(datetime.datetime(day.year, day.month, day.day, hh, mm).timestamp())
            if min_ts <= ts <= now_ts:
                out.append(ts)
        day += datetime.timedelta(days=1)
    return out


def _resolve_fixed_window(
    timestamps: list[int],
    duration_sec: int,
    now_ts: int,
    anchor_end_ts: int | None = None,
    fixed_schedule: bool = False,
    daily_triggers: list[str] | None = None,
) -> tuple[int | None, int | None]:
    """Return active (window_start, window_end) for a fixed-duration reset bucket, or (None, None) if reset."""
    if anchor_end_ts is not None and now_ts < anchor_end_ts:
        return anchor_end_ts - duration_sec, anchor_end_ts

    if anchor_end_ts is not None and fixed_schedule:
        k = ((now_ts - anchor_end_ts) // duration_sec) + 1
        end = anchor_end_ts + k * duration_sec
        return end - duration_sec, end

    floor_ts = anchor_end_ts if anchor_end_ts is not None else max(0, now_ts - 14 * 86400)
    ev_ts = [ts for ts in timestamps if floor_ts <= ts <= now_ts]
    if daily_triggers:
        merged = sorted(ev_ts + _expand_daily_triggers(daily_triggers, now_ts, floor_ts))
    else:
        merged = ev_ts

    b_start: int | None = None
    b_end = 0
    for ts in merged:
        if ts >= b_end:
            b_start = ts
            b_end = ts + duration_sec

    if b_start is None or now_ts >= b_end:
        return None, None
    return b_start, b_end


def _window_start_ts(window_key: str, now_ts: int) -> int:
    if window_key == "5h":
        return now_ts - 5 * 3600
    if window_key == "today":
        dt_local = datetime.datetime.fromtimestamp(now_ts)
        midnight = dt_local.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(midnight.timestamp())
    if window_key == "7d":
        return now_ts - 7 * 86400
    return 0


class UsageDB:
    """Thread-safe SQLite store backed by WAL mode."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("PRAGMA synchronous=NORMAL;")
            with con:
                yield con
        finally:
            con.close()

    def _init_schema(self) -> None:
        with self._connect() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS file_state (
                    path TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    mtime REAL NOT NULL,
                    size INTEGER NOT NULL,
                    last_scanned_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS usage_events (
                    event_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    timestamp INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    cache_write_tokens INTEGER NOT NULL,
                    cache_read_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    reasoning_tokens INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    source_file TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_provider_ts
                    ON usage_events (provider, timestamp);

                CREATE INDEX IF NOT EXISTS idx_events_ts
                    ON usage_events (timestamp);

                CREATE TABLE IF NOT EXISTS rate_limit_snapshots (
                    provider TEXT PRIMARY KEY,
                    captured_at INTEGER NOT NULL,
                    plan_type TEXT,
                    primary_used_pct REAL,
                    primary_window_min INTEGER,
                    primary_resets_at INTEGER,
                    secondary_used_pct REAL,
                    secondary_window_min INTEGER,
                    secondary_resets_at INTEGER,
                    credits_balance TEXT,
                    credits_unlimited INTEGER,
                    raw_json TEXT
                );
                """
            )

    def get_file_state(self, path: str) -> tuple[float, int] | None:
        """Return (mtime, size) for a tracked file path, or None if unseen."""
        with self._connect() as con:
            row = con.execute(
                "SELECT mtime, size FROM file_state WHERE path = ?",
                (path,),
            ).fetchone()
            if row is None:
                return None
            return float(row["mtime"]), int(row["size"])

    def get_all_file_states(self) -> dict[str, tuple[float, int]]:
        """Return all tracked file states as {path: (mtime, size)}."""
        with self._connect() as con:
            rows = con.execute("SELECT path, mtime, size FROM file_state").fetchall()
            return {r["path"]: (float(r["mtime"]), int(r["size"])) for r in rows}

    def upsert_file_state(
        self, path: str, source: str, mtime: float, size: int, scanned_at: int | None = None
    ) -> None:
        """Insert or update file scan metadata."""
        ts = int(scanned_at if scanned_at is not None else time.time())
        with self._connect() as con:
            con.execute(
                """
                INSERT INTO file_state (path, source, mtime, size, last_scanned_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    source = excluded.source,
                    mtime = excluded.mtime,
                    size = excluded.size,
                    last_scanned_at = excluded.last_scanned_at
                """,
                (path, source, float(mtime), int(size), ts),
            )

    def upsert_events(self, events: list[dict[str, Any]]) -> int:
        """Batch-upsert usage events in a single transaction."""
        if not events:
            return 0
        rows = [
            (
                e["event_id"],
                e["provider"],
                e["session_id"],
                int(e["timestamp"]),
                e["model"],
                int(e["input_tokens"]),
                int(e["cache_write_tokens"]),
                int(e["cache_read_tokens"]),
                int(e["output_tokens"]),
                int(e["reasoning_tokens"]),
                int(e["total_tokens"]),
                e["source_file"],
            )
            for e in events
        ]
        with self._connect() as con:
            con.executemany(
                """
                INSERT OR REPLACE INTO usage_events (
                    event_id, provider, session_id, timestamp, model,
                    input_tokens, cache_write_tokens, cache_read_tokens,
                    output_tokens, reasoning_tokens, total_tokens, source_file
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def upsert_rate_limit(self, snapshot: dict[str, Any], *, merge_windows: bool = False) -> bool:
        """Upsert rate-limit snapshot; with merge_windows=True preserve non-null/newer per-window values."""
        provider = snapshot["provider"]
        captured_at = int(snapshot["captured_at"])
        with self._connect() as con:
            existing = con.execute(
                "SELECT * FROM rate_limit_snapshots WHERE provider = ?",
                (provider,),
            ).fetchone()
            if not merge_windows:
                if existing is not None and int(existing["captured_at"]) > captured_at:
                    return False

            def _pick_window(prefix: str) -> tuple[Any, Any, Any]:
                inc_used = snapshot.get(f"{prefix}_used_pct")
                inc_win = snapshot.get(f"{prefix}_window_min")
                inc_rst = snapshot.get(f"{prefix}_resets_at")
                if not merge_windows or existing is None:
                    return inc_used, inc_win, inc_rst
                ex_used = existing[f"{prefix}_used_pct"]
                ex_win = existing[f"{prefix}_window_min"]
                ex_rst = existing[f"{prefix}_resets_at"]
                if inc_rst is None and inc_used is None:
                    return ex_used, ex_win, ex_rst
                if ex_rst is not None and (inc_rst is None or int(ex_rst) > int(inc_rst)):
                    return ex_used, ex_win, ex_rst
                if ex_rst is not None and inc_rst is not None and int(ex_rst) == int(inc_rst):
                    if inc_used is None:
                        return ex_used, ex_win, ex_rst
                    if int(existing["captured_at"]) > captured_at:
                        return ex_used, ex_win, ex_rst
                return inc_used, inc_win, inc_rst

            p_used, p_win, p_rst = _pick_window("primary")
            s_used, s_win, s_rst = _pick_window("secondary")
            new_captured_at = max(int(existing["captured_at"]), captured_at) if (merge_windows and existing is not None) else captured_at

            raw = snapshot.get("raw_json")
            if raw is not None and not isinstance(raw, str):
                raw = json.dumps(raw)
            if merge_windows and raw is None and existing is not None:
                raw = existing["raw_json"]

            con.execute(
                """
                INSERT OR REPLACE INTO rate_limit_snapshots (
                    provider, captured_at, plan_type,
                    primary_used_pct, primary_window_min, primary_resets_at,
                    secondary_used_pct, secondary_window_min, secondary_resets_at,
                    credits_balance, credits_unlimited, raw_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    provider,
                    new_captured_at,
                    snapshot.get("plan_type") if snapshot.get("plan_type") is not None else (existing["plan_type"] if (merge_windows and existing is not None) else None),
                    p_used,
                    p_win,
                    p_rst,
                    s_used,
                    s_win,
                    s_rst,
                    snapshot.get("credits_balance") if snapshot.get("credits_balance") is not None else (existing["credits_balance"] if (merge_windows and existing is not None) else None),
                    1 if snapshot.get("credits_unlimited") else (int(existing["credits_unlimited"] or 0) if (merge_windows and existing is not None) else 0),
                    raw,
                ),
            )
        return True

    def query_dashboard(self, window_key: str, now_ts: int | None = None) -> dict[str, Any]:
        """Aggregate usage metrics per provider and return latest Codex rate limits."""
        now = int(now_ts if now_ts is not None else time.time())
        start_ts = _window_start_ts(window_key, now)

        providers_data: dict[str, dict[str, Any]] = {
            p: {
                "turns": 0,
                "input_tokens": 0,
                "cache_write_tokens": 0,
                "cache_read_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "total_tokens": 0,
                "top_models": [],
            }
            for p in PROVIDERS
        }

        with self._connect() as con:
            agg_rows = con.execute(
                """
                SELECT
                    provider,
                    COUNT(*) AS turns,
                    COALESCE(SUM(input_tokens), 0) AS input_tokens,
                    COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
                    COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM usage_events
                WHERE timestamp >= ? AND timestamp <= ?
                GROUP BY provider
                """,
                (start_ts, now + 60),
            ).fetchall()

            for r in agg_rows:
                p = r["provider"]
                if p not in providers_data:
                    providers_data[p] = {"top_models": []}
                providers_data[p].update(
                    {
                        "turns": int(r["turns"]),
                        "input_tokens": int(r["input_tokens"]),
                        "cache_write_tokens": int(r["cache_write_tokens"]),
                        "cache_read_tokens": int(r["cache_read_tokens"]),
                        "output_tokens": int(r["output_tokens"]),
                        "reasoning_tokens": int(r["reasoning_tokens"]),
                        "total_tokens": int(r["total_tokens"]),
                    }
                )

            model_rows = con.execute(
                """
                SELECT
                    provider,
                    model,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COUNT(*) AS turns
                FROM usage_events
                WHERE timestamp >= ? AND timestamp <= ?
                GROUP BY provider, model
                ORDER BY provider, total_tokens DESC
                """,
                (start_ts, now + 60),
            ).fetchall()

            for r in model_rows:
                p = r["provider"]
                if p in providers_data and len(providers_data[p]["top_models"]) < 4:
                    providers_data[p]["top_models"].append(
                        (r["model"], int(r["total_tokens"]), int(r["turns"]))
                    )

            rl_row = con.execute(
                "SELECT * FROM rate_limit_snapshots WHERE provider = 'codex'"
            ).fetchone()

        codex_rl = None
        if rl_row is not None:
            p_resets = rl_row["primary_resets_at"]
            s_resets = rl_row["secondary_resets_at"]
            codex_rl = {
                "captured_at": int(rl_row["captured_at"]),
                "plan_type": rl_row["plan_type"],
                "primary_used_pct": rl_row["primary_used_pct"],
                "primary_window_min": rl_row["primary_window_min"],
                "primary_resets_at": int(p_resets) if p_resets is not None else None,
                "primary_expired": (p_resets is not None and int(p_resets) <= now),
                "secondary_used_pct": rl_row["secondary_used_pct"],
                "secondary_window_min": rl_row["secondary_window_min"],
                "secondary_resets_at": int(s_resets) if s_resets is not None else None,
                "secondary_expired": (s_resets is not None and int(s_resets) <= now),
                "credits_balance": rl_row["credits_balance"],
                "credits_unlimited": bool(rl_row["credits_unlimited"]),
            }

        combined_tokens = sum(v["total_tokens"] for v in providers_data.values())
        combined_turns = sum(v["turns"] for v in providers_data.values())

        return {
            "window": window_key,
            "start_ts": start_ts,
            "now_ts": now,
            "providers": providers_data,
            "combined": {
                "total_tokens": combined_tokens,
                "turns": combined_turns,
            },
            "codex_rate_limits": codex_rl,
        }

    def query_dual_window_usage(
        self,
        now_ts: int | None = None,
        reset_anchors: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return active fixed-bucket 5h & 7d weighted compute usage per provider plus Codex rate limits."""
        now = int(now_ts if now_ts is not None else time.time())
        earliest_ts = now - 14 * 86400
        anchors = reset_anchors or {}
        for anc in anchors.values():
            if not isinstance(anc, dict):
                continue
            if anc.get("5h") is not None:
                earliest_ts = min(earliest_ts, int(anc["5h"]) - 5 * 3600)
            if anc.get("7d") is not None:
                earliest_ts = min(earliest_ts, int(anc["7d"]) - 7 * 86400)

        by_provider: dict[str, list[tuple[int, float]]] = {p: [] for p in PROVIDERS}

        with self._connect() as con:
            rows = con.execute(
                """
                SELECT
                    provider,
                    timestamp,
                    (input_tokens + 1.25 * cache_write_tokens + 0.1 * cache_read_tokens + 5.0 * output_tokens) AS w
                FROM usage_events
                WHERE timestamp >= ? AND timestamp <= ?
                ORDER BY timestamp ASC
                """,
                (earliest_ts, now + 60),
            ).fetchall()

            for r in rows:
                by_provider.setdefault(r["provider"], []).append((int(r["timestamp"]), float(r["w"])))

            rl_rows = con.execute("SELECT * FROM rate_limit_snapshots").fetchall()
            sources = {r["source"] for r in con.execute("SELECT DISTINCT source FROM file_state")}

        providers_data: dict[str, dict[str, Any]] = {}
        for p, evs in by_provider.items():
            anc = anchors.get(p) if isinstance(anchors.get(p), dict) else {}
            a5 = int(anc["5h"]) if anc.get("5h") is not None else None
            a7 = int(anc["7d"]) if anc.get("7d") is not None else None
            # A logged rejection gives a real 5h reset: nothing before it counts in the next window.
            if p == "claude_code":
                last_5h = next(
                    (r["primary_resets_at"] for r in rl_rows if r["provider"] == p), None
                )
                if last_5h is not None and int(last_5h) <= now:
                    a5 = max(a5 or 0, int(last_5h))
            weekly_fixed = bool(anc.get("weekly_fixed", False))
            daily_5h = anc.get("daily_5h_triggers") or []

            ts_list = [t for t, _ in evs]
            s5, e5 = _resolve_fixed_window(
                ts_list, 5 * 3600, now, anchor_end_ts=a5, fixed_schedule=False, daily_triggers=daily_5h
            )
            s7, e7 = _resolve_fixed_window(
                ts_list, 7 * 86400, now, anchor_end_ts=a7, fixed_schedule=weekly_fixed
            )

            w_5h = 0.0
            oldest_5h: int | None = None
            if s5 is not None:
                for t, w in evs:
                    if s5 <= t <= now + 60:
                        w_5h += w
                        if oldest_5h is None:
                            oldest_5h = t

            w_7d = 0.0
            oldest_7d: int | None = None
            if s7 is not None:
                for t, w in evs:
                    if s7 <= t <= now + 60:
                        w_7d += w
                        if oldest_7d is None:
                            oldest_7d = t

            providers_data[p] = {
                "w_5h": w_5h,
                "resets_5h_at": e5,
                "oldest_5h_ts": oldest_5h,
                "w_7d": w_7d,
                "resets_7d_at": e7,
                "oldest_7d_ts": oldest_7d,
                "events": len(evs),
            }

        rate_limits: dict[str, dict[str, Any]] = {}
        for rl_row in rl_rows:
            p_resets = rl_row["primary_resets_at"]
            s_resets = rl_row["secondary_resets_at"]
            rate_limits[str(rl_row["provider"])] = {
                "captured_at": int(rl_row["captured_at"]),
                "plan_type": rl_row["plan_type"],
                "primary_used_pct": rl_row["primary_used_pct"],
                "primary_window_min": rl_row["primary_window_min"],
                "primary_resets_at": int(p_resets) if p_resets is not None else None,
                "primary_expired": (p_resets is not None and int(p_resets) <= now),
                "secondary_used_pct": rl_row["secondary_used_pct"],
                "secondary_window_min": rl_row["secondary_window_min"],
                "secondary_resets_at": int(s_resets) if s_resets is not None else None,
                "secondary_expired": (s_resets is not None and int(s_resets) <= now),
            }

        return {
            "now_ts": now,
            "providers": providers_data,
            "rate_limits": rate_limits,
            "codex_rate_limits": rate_limits.get("codex"),
            "sources": sources,  # Tools whose logs were ever read.
        }


def resolve_pool_remaining(
    provider_key: str,
    st: dict[str, Any],
    lim: dict[str, Any],
    rate_limits: dict[str, dict[str, Any]] | None,
    now_ts: int,
    *,
    calibrated: bool = False,
) -> dict[str, Any]:
    """Resolve remaining 5h/7d percentages (None if unreported) and reset timestamps for a provider pool."""
    rl = (rate_limits or {}).get(provider_key)
    live = rl if provider_key == "codex" or provider_key.startswith("antigravity_") else None
    if provider_key == "claude_code":
        snap = (rate_limits or {}).get("claude_live")
        if snap is not None and now_ts - snap["captured_at"] < CLAUDE_LIVE_KEEP_S:
            live = snap
    if live is not None:
        rl = live

        def remaining(window: str) -> float | None:
            if rl[f"{window}_expired"]:
                return 100.0
            used = rl[f"{window}_used_pct"]
            return None if used is None else max(0.0, min(100.0, 100.0 - float(used)))

        rem_5h, rem_7d = remaining("primary"), remaining("secondary")
        r5 = None if rl["primary_expired"] else rl["primary_resets_at"]
        r7 = None if rl["secondary_expired"] else rl["secondary_resets_at"]
        return {
            "rem_5h": rem_5h,
            "rem_7d": rem_7d,
            "resets_5h_at": r5,
            "resets_7d_at": r7,
            "tag": "Live",
        }

    lim_5h = max(1.0, float(lim.get("5h") or 1.0))
    lim_7d = max(1.0, float(lim.get("7d") or 1.0))
    rem_5h = max(0.0, min(100.0, 100.0 - (float(st["w_5h"]) / lim_5h) * 100.0))
    rem_7d = max(0.0, min(100.0, 100.0 - (float(st["w_7d"]) / lim_7d) * 100.0))
    r5 = st["resets_5h_at"] if float(st["w_5h"]) > 0.0 else None
    r7 = st["resets_7d_at"] if float(st["w_7d"]) > 0.0 else None

    if provider_key == "claude_code" and rl is not None:
        if (
            rl["primary_resets_at"] is not None
            and not rl["primary_expired"]
            and float(rl["primary_used_pct"] or 0.0) >= 100.0
        ):
            rem_5h = 0.0
            r5 = int(rl["primary_resets_at"])
        if (
            rl["secondary_resets_at"] is not None
            and not rl["secondary_expired"]
            and float(rl["secondary_used_pct"] or 0.0) >= 100.0
        ):
            rem_7d = 0.0
            r7 = int(rl["secondary_resets_at"])

    return {
        "rem_5h": rem_5h,
        "rem_7d": rem_7d,
        "resets_5h_at": r5,
        "resets_7d_at": r7,
        "tag": "Cal." if calibrated else "Est.",
    }
