"""Log parsers and incremental sync engine for Claude Code, Codex, and Antigravity."""

from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from db import UsageDB


def parse_iso_ts(val: Any) -> int | None:
    """Parse an ISO-8601 timestamp string or numeric epoch into UTC epoch seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        if v > 1e12:  # milliseconds
            v /= 1000.0
        return int(v)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.isdigit():
            return parse_iso_ts(int(s))
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def parse_claude_jsonl_with_limits(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Parse a Claude Code session/subagent JSONL file for usage events and rejected quotaLimits."""
    deduped: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
    rejected: dict[str, tuple[int, int, dict[str, Any]]] = {}
    fallback_session = path.stem

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue

            ts = parse_iso_ts(d.get("timestamp"))
            ql = d.get("quotaLimits")
            if isinstance(ql, dict) and ql.get("status") == "rejected" and ql.get("resetsAt"):
                r_ts = parse_iso_ts(ql.get("resetsAt"))
                r_type = str(ql.get("rateLimitType") or "").strip().lower()
                if r_ts is not None and r_type in ("five_hour", "seven_day"):
                    logged_ts = ts or 0
                    prev_rej = rejected.get(r_type)
                    if prev_rej is None or r_ts > prev_rej[0] or (r_ts == prev_rej[0] and logged_ts >= prev_rej[1]):
                        rejected[r_type] = (r_ts, logged_ts, ql)

            msg = d.get("message")
            if not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue

            if ts is None:
                continue

            input_tokens = int(usage.get("input_tokens") or 0)
            cache_write = int(usage.get("cache_creation_input_tokens") or 0)
            cache_read = int(usage.get("cache_read_input_tokens") or 0)
            output_tokens = int(usage.get("output_tokens") or 0)
            details = usage.get("output_tokens_details")
            reasoning_tokens = int((details or {}).get("thinking_tokens") or 0) if isinstance(details, dict) else 0

            total_tokens = input_tokens + cache_write + cache_read + output_tokens
            if total_tokens <= 0:
                continue

            session_id = str(d.get("sessionId") or fallback_session)
            model = str(msg.get("model") or "claude")
            msg_id = msg.get("id")
            if msg_id:
                dedup_key = str(msg_id)
            else:
                dedup_key = f"{session_id}:{d.get('uuid') or line_no}"

            event = {
                "event_id": f"claude:{dedup_key}",
                "provider": "claude_code",
                "session_id": session_id,
                "timestamp": ts,
                "model": model,
                "input_tokens": input_tokens,
                "cache_write_tokens": cache_write,
                "cache_read_tokens": cache_read,
                "output_tokens": output_tokens,
                "reasoning_tokens": reasoning_tokens,
                "total_tokens": total_tokens,
                "source_file": str(path),
            }
            rank = (output_tokens, total_tokens, ts)
            prev = deduped.get(dedup_key)
            if prev is None or rank >= prev[0]:
                deduped[dedup_key] = (rank, event)

    rl_snap: dict[str, Any] | None = None
    if rejected:
        five = rejected.get("five_hour")
        seven = rejected.get("seven_day")
        latest_ts = max(v[1] for v in rejected.values())
        rl_snap = {
            "provider": "claude_code",
            "captured_at": latest_ts,
            "primary_used_pct": 100.0 if five else None,
            "primary_window_min": 300 if five else None,
            "primary_resets_at": five[0] if five else None,
            "secondary_used_pct": 100.0 if seven else None,
            "secondary_window_min": 10080 if seven else None,
            "secondary_resets_at": seven[0] if seven else None,
            "raw_json": {k: v[2] for k, v in rejected.items()},
        }

    return [entry[1] for entry in deduped.values()], rl_snap


def parse_claude_jsonl(path: Path) -> list[dict[str, Any]]:
    """Parse a Claude Code session/subagent JSONL file, deduplicating streaming chunks by message.id."""
    return parse_claude_jsonl_with_limits(path)[0]


def parse_codex_jsonl(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Parse a Codex rollout JSONL file for turn token deltas and official rate-limit snapshots."""
    events: list[dict[str, Any]] = []
    latest_rate_limit: dict[str, Any] | None = None

    session_id = path.stem
    current_model = "codex"
    prev_cum_total: int | None = None
    event_idx = 0

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue

            rec_type = d.get("type")
            payload = d.get("payload")
            if not isinstance(payload, dict):
                continue

            if rec_type == "session_meta" and payload.get("id"):
                session_id = str(payload["id"])
                continue

            if rec_type == "turn_context" and payload.get("model"):
                current_model = str(payload["model"])
                continue

            if payload.get("type") != "token_count":
                continue

            ts = parse_iso_ts(d.get("timestamp"))
            if ts is None:
                continue

            rl = payload.get("rate_limits")
            # A blocked request logs a record with no windows; it must not replace the real limits.
            if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                primary = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
                secondary = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
                credits = rl.get("credits") if isinstance(rl.get("credits"), dict) else {}
                snap = {
                    "provider": "codex",
                    "captured_at": ts,
                    "plan_type": rl.get("plan_type"),
                    "primary_used_pct": primary.get("used_percent"),
                    "primary_window_min": primary.get("window_minutes"),
                    "primary_resets_at": parse_iso_ts(primary.get("resets_at")),
                    "secondary_used_pct": secondary.get("used_percent"),
                    "secondary_window_min": secondary.get("window_minutes"),
                    "secondary_resets_at": parse_iso_ts(secondary.get("resets_at")),
                    "credits_balance": str(credits["balance"]) if credits.get("balance") is not None else None,
                    "credits_unlimited": bool(credits.get("unlimited", False)),
                    "raw_json": rl,
                }
                if latest_rate_limit is None or ts >= latest_rate_limit["captured_at"]:
                    latest_rate_limit = snap

            info = payload.get("info")
            if not isinstance(info, dict):
                continue
            total_usage = info.get("total_token_usage")
            last_usage = info.get("last_token_usage")
            if not isinstance(total_usage, dict) or not isinstance(last_usage, dict):
                continue

            cum_total = int(total_usage.get("total_tokens") or 0)
            if cum_total <= 0 or cum_total == prev_cum_total:
                continue
            prev_cum_total = cum_total
            event_idx += 1

            raw_in = int(last_usage.get("input_tokens") or 0)
            cached = int(last_usage.get("cached_input_tokens") or 0)
            cache_write = int(last_usage.get("cache_write_input_tokens") or 0)
            non_cached_in = max(0, raw_in - cached)
            out = int(last_usage.get("output_tokens") or 0)
            reasoning = int(last_usage.get("reasoning_output_tokens") or 0)
            total = int(last_usage.get("total_tokens") or (raw_in + out))

            if total <= 0:
                continue

            events.append(
                {
                    "event_id": f"codex:{session_id}:{event_idx}",
                    "provider": "codex",
                    "session_id": session_id,
                    "timestamp": ts,
                    "model": current_model,
                    "input_tokens": non_cached_in,
                    "cache_write_tokens": cache_write,
                    "cache_read_tokens": cached,
                    "output_tokens": out,
                    "reasoning_tokens": reasoning,
                    "total_tokens": total,
                    "source_file": str(path),
                }
            )

    return events, latest_rate_limit


def _extract_ag_conversation_id(path: Path) -> str:
    parts = path.parts
    for i, part in enumerate(parts):
        if part == "brain" and i + 1 < len(parts):
            return parts[i + 1]
    return path.parent.name


def parse_antigravity_transcript(path: Path) -> list[dict[str, Any]]:
    """Parse an Antigravity transcript.jsonl, splitting Gemini vs Partner models."""
    events: list[dict[str, Any]] = []
    conv_id = _extract_ag_conversation_id(path)

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(d, dict):
                continue

            model = d.get("model")
            if not model:
                continue
            if not any(k in d for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")):
                continue

            ts = parse_iso_ts(d.get("created_at") or d.get("timestamp"))
            if ts is None:
                continue

            input_tokens = int(d.get("input_tokens") or 0)
            cache_read = int(d.get("cache_read_tokens") or 0)
            cache_write = int(d.get("cache_write_tokens") or 0)
            output_tokens = int(d.get("output_tokens") or 0)
            total_tokens = input_tokens + cache_read + cache_write + output_tokens
            if total_tokens <= 0:
                continue

            step_idx = d.get("step_index")
            step_key = str(step_idx) if step_idx is not None else f"line{line_no}"
            model_str = str(model)
            provider = "antigravity_gemini" if "gemini" in model_str.lower() else "antigravity_partner"

            events.append(
                {
                    "event_id": f"ag:{conv_id}:{step_key}",
                    "provider": provider,
                    "session_id": conv_id,
                    "timestamp": ts,
                    "model": model_str,
                    "input_tokens": input_tokens,
                    "cache_write_tokens": cache_write,
                    "cache_read_tokens": cache_read,
                    "output_tokens": output_tokens,
                    "reasoning_tokens": 0,
                    "total_tokens": total_tokens,
                    "source_file": str(path),
                }
            )

    return events


def _iter_files(root: Path, filename_suffix: str = ".jsonl", exact_name: str | None = None) -> list[Path]:
    """Recursively list matching files under root, gracefully skipping missing/unreadable dirs."""
    if not root.exists():
        return []
    found: list[Path] = []
    for dirpath, _, filenames in os.walk(root, onerror=lambda _err: None):
        for fname in filenames:
            if exact_name is not None:
                if fname == exact_name:
                    found.append(Path(dirpath) / fname)
            elif fname.endswith(filename_suffix):
                found.append(Path(dirpath) / fname)
    return found


def extra_roots(cfg: dict[str, Any]) -> list[tuple[str, Path]]:
    """(source_type, folder) for each usable entry in extra_roots."""
    found: list[tuple[str, Path]] = []
    for extra in cfg.get("extra_roots") or []:
        if isinstance(extra, dict):
            source = str(extra.get("type", "")).lower()
            if extra.get("path") and source in ("claude", "codex", "antigravity"):
                found.append((source, Path(extra["path"])))
        elif isinstance(extra, str) and extra:
            low = extra.lower()
            if ".claude" in low:
                found.append(("claude", Path(extra)))
            elif ".codex" in low:
                found.append(("codex", Path(extra)))
            elif ".gemini" in low or "antigravity" in low:
                found.append(("antigravity", Path(extra)))
    return found


def _gather_sources(cfg: dict[str, Any]) -> list[tuple[str, Path]]:
    """Collect (source_type, file_path) tuples from configured and extra roots."""
    roots = cfg.get("roots") or {}
    targets: list[tuple[str, Path]] = []
    seen_paths: set[str] = set()

    def add_files(source: str, paths: list[Path]) -> None:
        for p in paths:
            key = os.path.normcase(os.path.abspath(str(p)))
            if key not in seen_paths:
                seen_paths.add(key)
                targets.append((source, p))

    claude_root = roots.get("claude_projects")
    if claude_root:
        add_files("claude", _iter_files(Path(claude_root), ".jsonl"))

    codex_root = roots.get("codex_sessions")
    if codex_root:
        add_files("codex", _iter_files(Path(codex_root), ".jsonl"))

    ag_roots = roots.get("antigravity_brains") or []
    if isinstance(ag_roots, str):
        ag_roots = [ag_roots]
    for ag_root in ag_roots:
        if ag_root:
            add_files("antigravity", _iter_files(Path(ag_root), exact_name="transcript.jsonl"))

    for source, p in extra_roots(cfg):
        if source == "antigravity":
            add_files(source, _iter_files(p, exact_name="transcript.jsonl"))
        else:
            add_files(source, _iter_files(p, ".jsonl"))

    return targets


def _find_agy_bin(agy_bin: str | Path | None = None) -> str | None:
    """Locate agy.exe from arg, AGY_BIN env var, PATH, or %USERPROFILE%\\.gemini\\bin."""
    if agy_bin:
        p = Path(agy_bin)
        return str(p) if p.is_file() else None
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        p = Path(os.path.expandvars(os.path.expanduser(env_bin)))
        if p.is_file():
            return str(p)
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    candidate = home / ".gemini" / "bin" / "agy.exe"
    return str(candidate) if candidate.is_file() else None


def fetch_antigravity_rate_limits(
    agy_bin: str | Path | None = None,
    now_ts: int | None = None,
) -> list[dict[str, Any]]:
    """Fetch live account-wide Antigravity quota snapshots via `agy usage --json`."""
    bin_path = _find_agy_bin(agy_bin)
    if not bin_path:
        return []
    try:
        res = subprocess.run(
            [bin_path, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return []
        payload = json.loads(res.stdout)
        groups = ((payload.get("command") or {}).get("data") or {}).get("groups") or []
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return []

    now = int(time.time() if now_ts is None else now_ts)
    snapshots: list[dict[str, Any]] = []

    for g in groups:
        if not isinstance(g, dict):
            continue
        name = str(g.get("name") or "").lower()
        buckets = g.get("buckets") or []
        bucket_ids = [str(b.get("id") or "").lower() for b in buckets if isinstance(b, dict)]

        if "gemini" in name or any(bid.startswith("gemini-") for bid in bucket_ids):
            provider = "antigravity_gemini"
        elif "claude" in name or "gpt" in name or any(bid.startswith("3p-") for bid in bucket_ids):
            provider = "antigravity_partner"
        else:
            continue

        snap: dict[str, Any] = {
            "provider": provider,
            "captured_at": now,
            "primary_used_pct": None,
            "primary_window_min": None,
            "primary_resets_at": None,
            "secondary_used_pct": None,
            "secondary_window_min": None,
            "secondary_resets_at": None,
            "raw_json": g,
        }
        has_bucket = False
        for b in buckets:
            if not isinstance(b, dict):
                continue
            frac = b.get("remaining_fraction")
            if frac is None:
                continue
            used_pct = round(max(0.0, min(100.0, (1.0 - float(frac)) * 100.0)), 2)
            resets_at = parse_iso_ts(b.get("reset_time"))
            bid = str(b.get("id") or "").lower()
            window = str(b.get("window") or "").lower()
            if window == "5h" or "5h" in bid:
                snap["primary_used_pct"] = used_pct
                snap["primary_window_min"] = 300
                snap["primary_resets_at"] = resets_at
                has_bucket = True
            elif window in ("weekly", "7d") or "weekly" in bid:
                snap["secondary_used_pct"] = used_pct
                snap["secondary_window_min"] = 10080
                snap["secondary_resets_at"] = resets_at
                has_bucket = True

        if has_bucket:
            snapshots.append(snap)

    return snapshots


CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


def fetch_claude_rate_limits(cred_path: Path, now_ts: int | None = None) -> dict[str, Any] | None:
    """Account-wide Claude usage using Claude Code's saved login, or None.

    Only reads the token: refreshing it here could log Claude Code out.
    """
    now = int(time.time() if now_ts is None else now_ts)
    try:
        oauth = json.loads(cred_path.read_text(encoding="utf-8"))["claudeAiOauth"]
        if float(oauth.get("expiresAt") or 0) / 1000 <= now:
            return None
        req = urllib.request.Request(CLAUDE_USAGE_URL, headers={
            "Authorization": f"Bearer {oauth['accessToken']}",
            "anthropic-beta": "oauth-2025-04-20",
        })
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.load(resp)
        snap: dict[str, Any] = {"provider": "claude_live", "captured_at": now}
        for prefix, name, minutes in (("primary", "five_hour", 300), ("secondary", "seven_day", 10080)):
            snap[f"{prefix}_used_pct"] = float(data[name]["utilization"])
            snap[f"{prefix}_window_min"] = minutes
            snap[f"{prefix}_resets_at"] = parse_iso_ts(data[name].get("resets_at"))
        return snap
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def sync_all(
    db: UsageDB,
    cfg: dict[str, Any],
    force: bool = False,
    *,
    fetch_live_ag: bool | None = None,
) -> dict[str, Any]:
    """Incrementally scan all configured log sources and persist new/updated events."""
    targets = _gather_sources(cfg)
    existing_states = {} if force else db.get_all_file_states()

    files_checked = len(targets)
    files_parsed = 0
    events_upserted = 0
    errors: list[str] = []
    now_ts = int(time.time())

    for source, path in targets:
        path_str = str(path)
        try:
            st = path.stat()
        except OSError as exc:
            errors.append(f"{path_str}: {exc}")
            continue

        prev = existing_states.get(path_str)
        if not force and prev is not None:
            prev_mtime, prev_size = prev
            if abs(prev_mtime - st.st_mtime) < 1e-6 and prev_size == st.st_size:
                continue

        try:
            merge_rl = False
            if source == "claude":
                events, rl = parse_claude_jsonl_with_limits(path)
                merge_rl = True
            elif source == "codex":
                events, rl = parse_codex_jsonl(path)
            elif source == "antigravity":
                events = parse_antigravity_transcript(path)
                rl = None
            else:
                continue

            if events:
                events_upserted += db.upsert_events(events)
            if rl is not None:
                db.upsert_rate_limit(rl, merge_windows=merge_rl)

            db.upsert_file_state(path_str, source, st.st_mtime, st.st_size, scanned_at=now_ts)
            files_parsed += 1
        except OSError as exc:
            errors.append(f"{path_str}: {exc}")
        except Exception as exc:
            errors.append(f"{path_str}: {type(exc).__name__}: {exc}")

    should_fetch_ag = (
        fetch_live_ag
        if fetch_live_ag is not None
        else (bool(cfg.get("live_antigravity", True)) and os.environ.get("AI_TRACKER_NO_LIVE_AG") != "1")
    )
    if should_fetch_ag:
        for snap in fetch_antigravity_rate_limits(now_ts=now_ts):
            db.upsert_rate_limit(snap)

    claude_projects = (cfg.get("roots") or {}).get("claude_projects")
    if claude_projects and cfg.get("live_claude", True):
        cred = Path(os.path.expandvars(os.path.expanduser(claude_projects))).parent / ".credentials.json"
        snap = fetch_claude_rate_limits(cred, now_ts=now_ts)
        if snap:
            db.upsert_rate_limit(snap)

    return {
        "files_checked": files_checked,
        "files_parsed": files_parsed,
        "events_upserted": events_upserted,
        "errors": errors,
        "synced_at": now_ts,
    }
