"""Log parsers and incremental sync engine for Claude Code, Codex, and Antigravity."""

from __future__ import annotations

import datetime
import json
import os
import time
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


def parse_claude_jsonl(path: Path) -> list[dict[str, Any]]:
    """Parse a Claude Code session/subagent JSONL file, deduplicating streaming chunks by message.id."""
    deduped: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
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

            msg = d.get("message")
            if not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict):
                continue

            ts = parse_iso_ts(d.get("timestamp"))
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

    return [entry[1] for entry in deduped.values()]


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

    for extra in cfg.get("extra_roots") or []:
        if isinstance(extra, dict):
            etype = str(extra.get("type", "")).lower()
            epath = extra.get("path")
            if not epath:
                continue
            p = Path(epath)
            if etype == "claude":
                add_files("claude", _iter_files(p, ".jsonl"))
            elif etype == "codex":
                add_files("codex", _iter_files(p, ".jsonl"))
            elif etype == "antigravity":
                add_files("antigravity", _iter_files(p, exact_name="transcript.jsonl"))
        elif isinstance(extra, str) and extra:
            p = Path(extra)
            low = extra.lower()
            if ".claude" in low:
                add_files("claude", _iter_files(p, ".jsonl"))
            elif ".codex" in low:
                add_files("codex", _iter_files(p, ".jsonl"))
            elif ".gemini" in low or "antigravity" in low:
                add_files("antigravity", _iter_files(p, exact_name="transcript.jsonl"))

    return targets


def sync_all(db: UsageDB, cfg: dict[str, Any], force: bool = False) -> dict[str, Any]:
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
            if source == "claude":
                events = parse_claude_jsonl(path)
                rl = None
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
                db.upsert_rate_limit(rl)

            db.upsert_file_state(path_str, source, st.st_mtime, st.st_size, scanned_at=now_ts)
            files_parsed += 1
        except OSError as exc:
            errors.append(f"{path_str}: {exc}")
        except Exception as exc:
            errors.append(f"{path_str}: {type(exc).__name__}: {exc}")

    return {
        "files_checked": files_checked,
        "files_parsed": files_parsed,
        "events_upserted": events_upserted,
        "errors": errors,
        "synced_at": now_ts,
    }
