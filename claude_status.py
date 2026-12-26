"""Live AI session status reader, dismissal store, and Windows notification chimes."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import sys
import time
import uuid
from typing import Any

PROVIDER_ORDER = (
    "claude_code",
    "codex",
    "antigravity_gemini",
    "antigravity_partner",
)

VALID_PROVIDERS = frozenset(PROVIDER_ORDER)

PROVIDER_SHORT_LABELS = {
    "claude_code": "Claude",
    "codex": "Codex",
    "antigravity_gemini": "AG",
    "antigravity_partner": "AG",
}

PROVIDER_DONE_WAVS: dict[str, tuple[Path, ...]] = {
    "claude_code": (
        Path(r"C:\Windows\Media\Windows Notify Messaging.wav"),
        Path(r"C:\Windows\Media\Windows Notify.wav"),
    ),
    "codex": (
        Path(r"C:\Windows\Media\Windows Notify Calendar.wav"),
        Path(r"C:\Windows\Media\Windows Notify.wav"),
    ),
    "antigravity_gemini": (
        Path(r"C:\Windows\Media\Windows Notify Email.wav"),
        Path(r"C:\Windows\Media\Windows Notify.wav"),
    ),
    "antigravity_partner": (
        Path(r"C:\Windows\Media\Windows Notify Email.wav"),
        Path(r"C:\Windows\Media\Windows Notify.wav"),
    ),
}

DONE_WAVS = PROVIDER_DONE_WAVS["claude_code"]
INPUT_WAVS = (
    Path(r"C:\Windows\Media\Windows Notify System Generic.wav"),
    Path(r"C:\Windows\Media\Windows Notify Calendar.wav"),
)

_STATUS_PRIORITY = {
    "needs_input": 0,
    "done": 1,
    "working": 2,
}


def default_status_dir() -> Path:
    """Return directory holding per-session live status JSON files."""
    override = os.environ.get("CLAUDE_STATUS_DIR", "").strip()
    if override:
        return Path(override)
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / ".claude" / "claude-status"


def _default_ag_db_paths() -> tuple[Path, ...]:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return (
        home / ".gemini" / "antigravity" / "conversation_summaries.db",
        home / ".gemini" / "antigravity-ide" / "conversation_summaries.db",
    )


def _default_claude_projects_dir() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / ".claude" / "projects"


def _default_codex_dir() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / ".codex"


_CLAUDE_SESSION_PATH_CACHE: dict[tuple[str, str], Path] = {}
_CLAUDE_TITLE_CACHE: dict[str, tuple[int, int, str]] = {}
_CODEX_INDEX_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}
_CODEX_DB_TITLE_CACHE: dict[tuple[str, str], tuple[int, int, str]] = {}

_BOILERPLATE_PROMPT_PREFIXES = (
    "<",
    "[request interrupted",
    "[image:",
    "role: you are",
    "[steer:",
)


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def truncate_title(title: str, max_len: int = 24) -> str:
    """Collapse whitespace and truncate a chat title with an ellipsis."""
    clean = " ".join(str(title or "").split())
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1] + "…"


_truncate_title = truncate_title


def is_distinct_chat_title(title: str, project: str) -> bool:
    """Return True if a chat title carries extra info beyond the project label."""
    title_clean = " ".join(str(title or "").split()).lower()
    if not title_clean:
        return False
    proj_clean = " ".join(str(project or "").split()).lower()
    if not proj_clean:
        return True
    if title_clean == proj_clean:
        return False
    if proj_clean.endswith("…"):
        prefix = proj_clean[:-1].strip()
        if prefix and title_clean.startswith(prefix):
            return False
    return True


def _clean_prompt_snippet(text: str, max_len: int = 60) -> str:
    clean = " ".join(str(text or "").split())
    if not clean:
        return ""
    low = clean.lower()
    if any(low.startswith(p) for p in _BOILERPLATE_PROMPT_PREFIXES):
        return ""
    return truncate_title(clean, max_len)


def _extract_claude_jsonl_title(jsonl_path: Path) -> str:
    try:
        st = jsonl_path.stat()
    except OSError:
        return ""

    cache_key = str(jsonl_path)
    cached = _CLAUDE_TITLE_CACHE.get(cache_key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    custom_title = ""
    ai_title = ""
    summary = ""
    first_user = ""

    try:
        with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if (
                    '"custom-title"' not in line
                    and '"ai-title"' not in line
                    and '"summary"' not in line
                    and (first_user or '"user"' not in line)
                ):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rec_type = obj.get("type")
                if rec_type == "custom-title":
                    val = str(obj.get("customTitle") or obj.get("title") or "").strip()
                    if val:
                        custom_title = val
                elif rec_type == "ai-title":
                    val = str(obj.get("aiTitle") or obj.get("title") or "").strip()
                    if val:
                        ai_title = val
                elif rec_type == "summary":
                    val = str(obj.get("summary") or "").strip()
                    if val:
                        summary = val
                elif rec_type == "user" and not first_user:
                    msg = obj.get("message")
                    if isinstance(msg, dict):
                        content = msg.get("content")
                        if isinstance(content, list):
                            text = " ".join(
                                str(b.get("text") or "")
                                for b in content
                                if isinstance(b, dict) and b.get("type") == "text"
                            )
                        elif isinstance(content, str):
                            text = content
                        else:
                            text = ""
                        snippet = _clean_prompt_snippet(text)
                        if snippet:
                            first_user = snippet
    except OSError:
        return ""

    title = " ".join((custom_title or ai_title or summary or first_user).split())
    _CLAUDE_TITLE_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, title)
    return title


def _find_claude_session_jsonl(claude_projects_dir: Path, session_id: str, cwd: str) -> Path | None:
    if not session_id or not claude_projects_dir.exists():
        return None
    cache_key = (str(claude_projects_dir), session_id)
    cached = _CLAUDE_SESSION_PATH_CACHE.get(cache_key)
    if cached is not None and cached.exists():
        return cached

    if cwd:
        encoded = re.sub(r"[^a-zA-Z0-9-]", "-", cwd)
        candidate = claude_projects_dir / encoded / f"{session_id}.jsonl"
        if candidate.is_file():
            _CLAUDE_SESSION_PATH_CACHE[cache_key] = candidate
            return candidate

    try:
        for sub in claude_projects_dir.iterdir():
            if not sub.is_dir():
                continue
            candidate = sub / f"{session_id}.jsonl"
            if candidate.is_file():
                _CLAUDE_SESSION_PATH_CACHE[cache_key] = candidate
                return candidate
    except OSError:
        return None
    return None


def _enrich_claude_titles(
    sessions: list[dict[str, Any]],
    claude_projects_dir: Path,
) -> list[dict[str, Any]]:
    if not claude_projects_dir.exists():
        return sessions
    out: list[dict[str, Any]] = []
    for s in sessions:
        if (
            s.get("provider") == "claude_code"
            and s.get("status") in ("done", "needs_input")
            and not s.get("title")
        ):
            fp = _find_claude_session_jsonl(
                claude_projects_dir,
                str(s.get("session_id") or ""),
                str(s.get("cwd") or ""),
            )
            if fp is not None:
                title = _extract_claude_jsonl_title(fp)
                if title:
                    s = dict(s)
                    s["title"] = title
        out.append(s)
    return out


def _read_codex_session_index(index_path: Path) -> dict[str, str]:
    try:
        st = index_path.stat()
    except OSError:
        return {}
    key = str(index_path)
    cached = _CODEX_INDEX_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]

    mapping: dict[str, str] = {}
    try:
        with index_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    tid = str(obj.get("id") or "").strip()
                    tname = " ".join(str(obj.get("thread_name") or "").split())
                    if tid and tname:
                        mapping[tid] = tname
    except OSError:
        return {}

    _CODEX_INDEX_CACHE[key] = (st.st_mtime_ns, st.st_size, mapping)
    return mapping


def _enrich_codex_titles(
    sessions: list[dict[str, Any]],
    codex_dir: Path,
) -> list[dict[str, Any]]:
    if not codex_dir.exists():
        return sessions

    target_ids: list[str] = []
    for s in sessions:
        if (
            s.get("provider") == "codex"
            and s.get("status") in ("done", "needs_input")
            and not s.get("title")
        ):
            sid = str(s.get("session_id") or "")
            tid = sid[6:] if sid.startswith("codex:") else sid
            if tid:
                target_ids.append(tid)

    if not target_ids:
        return sessions

    resolved: dict[str, str] = {}
    index_path = codex_dir / "session_index.jsonl"
    if index_path.exists():
        idx_map = _read_codex_session_index(index_path)
        for tid in target_ids:
            if tid in idx_map:
                resolved[tid] = idx_map[tid]

    remaining = [tid for tid in dict.fromkeys(target_ids) if tid not in resolved]
    if remaining:
        db_files: list[tuple[int, int, Path]] = []
        try:
            for p in codex_dir.glob("state_*.sqlite"):
                try:
                    st = p.stat()
                    db_files.append((st.st_mtime_ns, st.st_size, p))
                except OSError:
                    continue
        except OSError:
            db_files = []
        db_files.sort(key=lambda item: item[0], reverse=True)

        for mtime_ns, size, db_path in db_files:
            if not remaining:
                break
            db_key_str = str(db_path)
            uncached: list[str] = []
            for tid in remaining:
                c_entry = _CODEX_DB_TITLE_CACHE.get((db_key_str, tid))
                if c_entry and c_entry[0] == mtime_ns and c_entry[1] == size:
                    if c_entry[2]:
                        resolved[tid] = c_entry[2]
                else:
                    uncached.append(tid)

            if uncached:
                try:
                    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.05)
                except (sqlite3.Error, OSError):
                    continue
                try:
                    placeholders = ",".join("?" for _ in uncached)
                    found_rows: dict[str, str] = {}
                    rows: list[tuple[Any, ...]] = []
                    try:
                        rows = conn.execute(
                            f"SELECT id, name, title, first_user_message FROM threads WHERE id IN ({placeholders})",
                            uncached,
                        ).fetchall()
                        for r_id, r_name, r_title, r_first in rows:
                            val = (
                                " ".join(str(r_name or "").split())
                                or " ".join(str(r_title or "").split())
                                or _clean_prompt_snippet(str(r_first or ""))
                            )
                            if r_id:
                                found_rows[str(r_id)] = val
                    except sqlite3.Error:
                        try:
                            rows = conn.execute(
                                f"SELECT id, title, first_user_message FROM threads WHERE id IN ({placeholders})",
                                uncached,
                            ).fetchall()
                            for r_id, r_title, r_first in rows:
                                val = (
                                    " ".join(str(r_title or "").split())
                                    or _clean_prompt_snippet(str(r_first or ""))
                                )
                                if r_id:
                                    found_rows[str(r_id)] = val
                        except sqlite3.Error:
                            pass

                    for tid in uncached:
                        val = found_rows.get(tid, "")
                        _CODEX_DB_TITLE_CACHE[(db_key_str, tid)] = (mtime_ns, size, val)
                        if val:
                            resolved[tid] = val
                finally:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass

            remaining = [tid for tid in remaining if tid not in resolved]

    if not resolved:
        return sessions

    out: list[dict[str, Any]] = []
    for s in sessions:
        if (
            s.get("provider") == "codex"
            and s.get("status") in ("done", "needs_input")
            and not s.get("title")
        ):
            sid = str(s.get("session_id") or "")
            tid = sid[6:] if sid.startswith("codex:") else sid
            if tid in resolved:
                s = dict(s)
                s["title"] = resolved[tid]
        out.append(s)
    return out


def _filter_and_enrich_ag_sessions(
    sessions: list[dict[str, Any]],
    ag_db_paths: list[Path] | tuple[Path, ...] | None,
) -> list[dict[str, Any]]:
    """Drop Antigravity subagent conversations and enrich generic project names from summaries DB."""
    if not any(s["provider"].startswith("antigravity_") for s in sessions):
        return sessions

    paths = list(ag_db_paths) if ag_db_paths is not None else list(_default_ag_db_paths())
    existing_dbs = [Path(p) for p in paths if Path(p).exists()]
    if not existing_dbs:
        return sessions

    ag_ids = {
        s["conversation_id"]
        for s in sessions
        if s["provider"].startswith("antigravity_") and s.get("conversation_id")
    }
    if not ag_ids:
        return sessions

    subagent_ids: set[str] = set()
    titles: dict[str, str] = {}

    for db_path in existing_dbs:
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.05)
        except (sqlite3.Error, OSError):
            continue
        try:
            placeholders = ",".join("?" for _ in ag_ids)
            id_list = list(ag_ids)
            try:
                for (cid,) in conn.execute(
                    f"SELECT conversation_id FROM conversation_parents WHERE conversation_id IN ({placeholders})",
                    id_list,
                ):
                    if cid:
                        subagent_ids.add(str(cid))
            except sqlite3.Error:
                pass

            try:
                for cid, title, nesting_depth, parent_cid in conn.execute(
                    f"SELECT conversation_id, title, nesting_depth, parent_conversation_id "
                    f"FROM conversation_summaries WHERE conversation_id IN ({placeholders})",
                    id_list,
                ):
                    cid_str = str(cid or "")
                    if not cid_str:
                        continue
                    if (nesting_depth and int(nesting_depth) > 0) or str(parent_cid or "").strip():
                        subagent_ids.add(cid_str)
                    elif str(title or "").strip() and cid_str not in titles:
                        titles[cid_str] = str(title).strip()
            except sqlite3.Error:
                pass
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    filtered: list[dict[str, Any]] = []
    for s in sessions:
        if s["provider"].startswith("antigravity_"):
            cid = s.get("conversation_id") or ""
            if cid and cid in subagent_ids:
                continue
            if cid and cid in titles:
                s = dict(s)
                s["title"] = titles[cid]
                if s["project"] == "Antigravity":
                    short_title = _truncate_title(titles[cid], 24)
                    if short_title:
                        s["project"] = short_title
        filtered.append(s)
    return filtered


def read_claude_sessions(
    status_dir: Path | None = None,
    now_ts: float | None = None,
    done_ttl_sec: int = 60,
    working_ttl_sec: int = 2 * 3600,
    needs_input_ttl_sec: int = 30 * 60,
    ag_db_paths: list[Path] | tuple[Path, ...] | None = None,
    claude_projects_dir: Path | None = None,
    codex_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Read non-stale AI session status records sorted by alert priority."""
    root = Path(status_dir) if status_dir is not None else default_status_dir()
    if not root.exists():
        return []

    now = time.time() if now_ts is None else float(now_ts)
    now_ms = int(now * 1000)
    sessions: list[dict[str, Any]] = []

    try:
        entries = list(root.glob("*.json"))
    except OSError:
        return []

    for fp in entries:
        if fp.name.startswith("_"):
            continue
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue

        status = str(raw.get("status") or "").strip()
        if status not in _STATUS_PRIORITY:
            continue

        ts_ms_raw = raw.get("updated_at_ms")
        ts_sec_raw = raw.get("updated_at")
        try:
            if ts_ms_raw is not None:
                updated_at_ms = int(ts_ms_raw)
            elif ts_sec_raw is not None:
                updated_at_ms = int(float(ts_sec_raw) * 1000)
            else:
                continue
        except (TypeError, ValueError):
            continue

        ttl_sec = {"working": working_ttl_sec, "needs_input": needs_input_ttl_sec}.get(status, done_ttl_sec)
        if (now_ms - updated_at_ms) > ttl_sec * 1000:
            continue

        provider = str(raw.get("provider") or "claude_code").strip()
        if provider not in VALID_PROVIDERS:
            provider = "claude_code"

        sid = str(raw.get("session_id") or fp.stem).strip() or fp.stem
        default_proj = "Codex" if provider == "codex" else "Antigravity" if provider.startswith("antigravity_") else "Claude"
        project = str(raw.get("project") or "").strip() or default_proj
        cwd = str(raw.get("cwd") or "").strip()
        message = str(raw.get("message") or "").strip()
        source = str(raw.get("source") or "").strip()
        conv_id = str(raw.get("conversation_id") or "").strip()
        if not conv_id and sid.startswith("ag:"):
            conv_id = sid[3:]

        sessions.append(
            {
                "session_id": sid,
                "provider": provider,
                "source": source,
                "conversation_id": conv_id,
                "cwd": cwd,
                "project": project,
                "title": str(raw.get("title") or "").strip(),
                "status": status,
                "event": str(raw.get("event") or ""),
                "message": message,
                "seq": int(raw.get("seq") or 0),
                "updated_at": updated_at_ms // 1000,
                "updated_at_ms": updated_at_ms,
            }
        )

    is_default_status_dir = status_dir is None or Path(status_dir) == default_status_dir()

    use_ag_dbs = ag_db_paths
    if use_ag_dbs is None and is_default_status_dir:
        use_ag_dbs = _default_ag_db_paths()
    if use_ag_dbs is not None:
        sessions = _filter_and_enrich_ag_sessions(sessions, use_ag_dbs)

    use_claude_dir = claude_projects_dir
    if use_claude_dir is None and is_default_status_dir:
        use_claude_dir = _default_claude_projects_dir()
    if use_claude_dir is not None:
        sessions = _enrich_claude_titles(sessions, Path(use_claude_dir))

    use_codex_dir = codex_dir
    if use_codex_dir is None and is_default_status_dir:
        use_codex_dir = _default_codex_dir()
    if use_codex_dir is not None:
        sessions = _enrich_codex_titles(sessions, Path(use_codex_dir))

    sessions.sort(key=lambda s: (_STATUS_PRIORITY.get(s["status"], 99), -s["updated_at_ms"]))
    return sessions


def fmt_alert_age(updated_at_ms: int, now_ts: float | None = None) -> str:
    """Format compact relative age for an alert row."""
    now = time.time() if now_ts is None else float(now_ts)
    diff_sec = max(0, int(now - (updated_at_ms / 1000.0)))
    if diff_sec < 45:
        return "just now"
    if diff_sec < 3600:
        return f"{max(1, diff_sec // 60)}m ago"
    return f"{diff_sec // 3600}h ago"


def _format_project_list(items: list[dict[str, Any]]) -> str:
    names = [str(s.get("project") or "Claude") for s in items[:2]]
    extra = len(items) - len(names)
    text = ", ".join(names)
    if extra > 0:
        text += f" +{extra}"
    return text


def _append_collapsed_title(base_text: str, session: dict[str, Any], max_len: int = 38) -> str:
    title = str(session.get("title") or "").strip()
    if is_distinct_chat_title(title, str(session.get("project") or "")):
        return f"{base_text}\n{truncate_title(title, max_len)}"
    return base_text


def summarize_claude_alerts(
    sessions: list[dict[str, Any]],
    dismissed: dict[str, int],
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute active alert lists, aggregate state, and concise display labels."""
    needs_input: list[dict[str, Any]] = []
    done: list[dict[str, Any]] = []
    working: list[dict[str, Any]] = []

    for s in sessions:
        sid = s["session_id"]
        status = s["status"]
        ts_ms = int(s["updated_at_ms"])
        if status in ("done", "needs_input"):
            if int(dismissed.get(sid, 0)) >= ts_ms:
                continue
            if status == "needs_input":
                needs_input.append(s)
            else:
                done.append(s)
        elif status == "working":
            working.append(s)

    alerts = needs_input + done

    if needs_input:
        state = "needs_input"
    elif done:
        state = "done"
    elif working:
        state = "working"
    else:
        state = "idle"

    card_pill_state = "working" if working and not needs_input else state
    if card_pill_state == "needs_input":
        card_pill_text = "! INPUT" if len(needs_input) == 1 else f"! {len(needs_input)} INPUT"
    elif card_pill_state == "working":
        card_pill_text = "● Working" if len(working) == 1 else f"● {len(working)} working"
    elif card_pill_state == "done":
        card_pill_text = "✓ DONE" if len(done) == 1 else f"✓ {len(done)} DONE"
    else:
        card_pill_text = ""

    if needs_input and done:
        collapsed_text = f"! {len(needs_input)} Input · ✓ {len(done)} Done"
        tooltip_prefix = f"[! {len(needs_input)} Input, ✓ {len(done)} Done] "
    elif needs_input:
        if len(needs_input) == 1:
            collapsed_text = _append_collapsed_title(f"! Input: {needs_input[0]['project']}", needs_input[0])
            tooltip_prefix = f"[! Input: {needs_input[0]['project']}] "
        else:
            collapsed_text = f"! {len(needs_input)} Input: {_format_project_list(needs_input)}"
            tooltip_prefix = f"[! {len(needs_input)} Input] "
    elif done:
        if len(done) == 1:
            collapsed_text = _append_collapsed_title(f"✓ Done: {done[0]['project']}", done[0])
            tooltip_prefix = f"[✓ Done: {done[0]['project']}] "
        else:
            collapsed_text = f"✓ {len(done)} Done: {_format_project_list(done)}"
            tooltip_prefix = f"[✓ {len(done)} Done] "
    else:
        collapsed_text = ""
        tooltip_prefix = ""

    return {
        "state": state,
        "alerts": alerts,
        "done": done,
        "needs_input": needs_input,
        "working": working,
        "card_pill_state": card_pill_state,
        "card_pill_text": card_pill_text,
        "collapsed_text": collapsed_text,
        "tooltip_prefix": tooltip_prefix,
    }


def summarize_provider_alerts(
    sessions: list[dict[str, Any]],
    dismissed: dict[str, int],
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute per-provider summaries and an aggregate overall summary."""
    by_provider: dict[str, dict[str, Any]] = {}
    for key in PROVIDER_ORDER:
        subset = [s for s in sessions if s.get("provider", "claude_code") == key]
        by_provider[key] = summarize_claude_alerts(subset, dismissed, now_ts=now_ts)

    overall = summarize_claude_alerts(sessions, dismissed, now_ts=now_ts)
    active_alerts = overall["alerts"]
    if active_alerts:
        providers_with_alerts = {s.get("provider", "claude_code") for s in active_alerts}
        if providers_with_alerts != {"claude_code"}:
            if len(active_alerts) == 1:
                s = active_alerts[0]
                prov = s.get("provider", "claude_code")
                short = PROVIDER_SHORT_LABELS.get(prov, "AI")
                if prov.startswith("antigravity_") and s.get("source"):
                    tag = f"{short} ({s['source']})"
                else:
                    tag = short
                if s["status"] == "needs_input":
                    overall["collapsed_text"] = _append_collapsed_title(f"! {tag}: {s['project']}", s)
                    overall["tooltip_prefix"] = f"[! {tag}: {s['project']}] "
                else:
                    overall["collapsed_text"] = _append_collapsed_title(f"✓ {tag}: {s['project']}", s)
                    overall["tooltip_prefix"] = f"[✓ {tag}: {s['project']}] "
            else:
                labels: list[str] = []
                for p in PROVIDER_ORDER:
                    if by_provider[p]["alerts"]:
                        lbl = PROVIDER_SHORT_LABELS[p]
                        if lbl not in labels:
                            labels.append(lbl)
                prov_list = ", ".join(labels)
                n_inp = len(overall["needs_input"])
                n_done = len(overall["done"])
                if n_inp and n_done:
                    overall["collapsed_text"] = f"! {n_inp} Input · ✓ {n_done} Done ({prov_list})"
                    overall["tooltip_prefix"] = f"[! {n_inp} Input, ✓ {n_done} Done] "
                elif n_inp:
                    overall["collapsed_text"] = f"! {n_inp} Input: {prov_list}"
                    overall["tooltip_prefix"] = f"[! {n_inp} Input: {prov_list}] "
                else:
                    overall["collapsed_text"] = f"✓ {n_done} Done: {prov_list}"
                    overall["tooltip_prefix"] = f"[✓ {n_done} Done: {prov_list}] "

    return {
        "overall": overall,
        "by_provider": by_provider,
    }


def load_dismissed(path: Path) -> dict[str, int]:
    """Load persisted session_id -> dismissed updated_at_ms map."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return out


def save_dismissed(
    path: Path,
    dismissed: dict[str, int],
    max_age_sec: int = 24 * 3600,
    now_ts: float | None = None,
) -> None:
    """Prune old dismissal entries and persist atomically."""
    now = time.time() if now_ts is None else float(now_ts)
    cutoff_ms = int((now - max_age_sec) * 1000)
    pruned = {str(k): int(v) for k, v in dismissed.items() if int(v) >= cutoff_ms}
    _write_json_atomic(path, pruned)


def write_overlay_presence(
    pid: int | None,
    sound_enabled: bool,
    status_dir: Path | None = None,
) -> None:
    """Publish overlay PID and sound setting so hooks avoid double-playing chimes."""
    root = Path(status_dir) if status_dir is not None else default_status_dir()
    presence_path = root / "_overlay.json"
    payload = {
        "pid": pid,
        "sound_enabled": bool(sound_enabled),
        "updated_at_ms": int(time.time() * 1000),
    }
    try:
        _write_json_atomic(presence_path, payload)
    except OSError:
        pass


def play_notification_sound(kind: str = "done", provider: str = "claude_code") -> bool:
    """Play a subtle non-blocking Windows notification sound."""
    if sys.platform != "win32":
        return False
    try:
        import winsound
    except ImportError:
        return False

    candidates = INPUT_WAVS if kind == "needs_input" else PROVIDER_DONE_WAVS.get(provider, DONE_WAVS)
    for wav in candidates:
        if wav.exists():
            try:
                winsound.PlaySound(
                    str(wav),
                    winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
                )
                return True
            except RuntimeError:
                continue

    try:
        winsound.MessageBeep(
            winsound.MB_ICONASTERISK if kind == "needs_input" else winsound.MB_OK
        )
        return True
    except RuntimeError:
        return False


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def get_foreground_window_info() -> dict[str, Any] | None:
    """Return foreground window hwnd, pid, lowercase exe_name, and title on Windows."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None

        length = user32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe_name = ""
        if pid.value:
            proc_handle = kernel32.OpenProcess(0x1000, False, pid.value)
            if proc_handle:
                try:
                    exe_buf = ctypes.create_unicode_buffer(512)
                    size = wintypes.DWORD(512)
                    if kernel32.QueryFullProcessImageNameW(proc_handle, 0, exe_buf, ctypes.byref(size)):
                        exe_name = os.path.basename(exe_buf.value).lower()
                finally:
                    kernel32.CloseHandle(proc_handle)

        return {
            "hwnd": int(hwnd),
            "pid": int(pid.value),
            "exe_name": exe_name,
            "title": title,
        }
    except Exception:
        return None


def get_last_input_epoch_ms() -> int | None:
    """Return approximate epoch milliseconds of last keyboard/mouse activity on Windows."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LASTINPUTINFO)]
        user32.GetLastInputInfo.restype = wintypes.BOOL
        kernel32.GetTickCount.argtypes = []
        kernel32.GetTickCount.restype = wintypes.DWORD

        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        tick_now = int(kernel32.GetTickCount())
        idle_ms = (tick_now - int(lii.dwTime)) & 0xFFFFFFFF
        return int(time.time() * 1000) - idle_ms
    except Exception:
        return None


_VSCODE_EXES = frozenset({"code.exe", "code - insiders.exe"})
_ALT_EDITOR_EXES = frozenset({"cursor.exe", "windsurf.exe"})
_TERMINAL_EXES = frozenset(
    {
        "windowsterminal.exe",
        "powershell.exe",
        "pwsh.exe",
        "cmd.exe",
        "mintty.exe",
        "wezterm-gui.exe",
        "alacritty.exe",
        "conemu64.exe",
        "conemu.exe",
        "hyper.exe",
    }
)
_GENERIC_PROJECTS = frozenset({"", "claude", "codex", "antigravity"})

_VSCODE_SUFFIX_RE = re.compile(
    r"\s+-\s+Visual Studio Code(?:\s+-\s+Insiders)?\s*$",
    re.IGNORECASE,
)
_ALT_EDITOR_SUFFIX_RE = re.compile(
    r"\s+-\s+(?:Cursor|Windsurf)\s*$",
    re.IGNORECASE,
)


def _strip_editor_title_suffix(title: str, suffix_re: re.Pattern[str]) -> str | None:
    s = str(title or "").strip()
    if not s or not suffix_re.search(s):
        return None
    rest = suffix_re.sub("", s).strip()
    if not rest:
        return None
    seg = rest.rsplit(" - ", 1)[-1].strip()
    for _ in range(3):
        prev = seg
        seg = re.sub(r"\s*\[[^\]]+\]$", "", seg).strip()
        seg = re.sub(r"\s*\(Workspace\)$", "", seg, flags=re.IGNORECASE).strip()
        if seg == prev:
            break
    return seg or None


def extract_vscode_workspace_name(title: str) -> str | None:
    """Extract the open workspace/folder name from a VS Code window title."""
    return _strip_editor_title_suffix(title, _VSCODE_SUFFIX_RE)


def extract_editor_workspace_name(title: str, exe_name: str) -> str | None:
    """Extract workspace/folder name from VS Code, Cursor, or Windsurf window titles."""
    exe = str(exe_name or "").strip().lower()
    if exe in _VSCODE_EXES:
        return extract_vscode_workspace_name(title)
    if exe in _ALT_EDITOR_EXES:
        return _strip_editor_title_suffix(title, _ALT_EDITOR_SUFFIX_RE)
    return None


def does_vscode_workspace_match_session(workspace_name: str, session: dict[str, Any]) -> bool:
    """Return True if a VS Code workspace name matches the alert's project or up to 2 cwd parents."""
    ws = str(workspace_name or "").strip().lower()
    if not ws:
        return False
    if str(session.get("project") or "").strip().lower() == ws:
        return True

    cwd = str(session.get("cwd") or "").strip()
    if not cwd:
        return False

    user_name = Path(os.environ.get("USERPROFILE") or Path.home()).name.strip().lower()
    generic = {"users", "home", "documents", "desktop", "downloads"}
    if user_name:
        generic.add(user_name)

    cur = PureWindowsPath(cwd)
    for _ in range(2):
        parent = cur.parent
        if parent == cur:
            break
        pname = parent.name.strip().lower()
        if pname and pname not in generic and pname == ws:
            return True
        cur = parent
    return False


def find_alerts_dismissed_by_focus(
    alerts: list[dict[str, Any]],
    fg_info: dict[str, Any] | None,
    last_input_ms: int | None,
    fg_changed: bool,
) -> list[dict[str, Any]]:
    """Return alerts that should be auto-dismissed based on active window focus and user activity."""
    if not alerts or not fg_info:
        return []
    exe = str(fg_info.get("exe_name") or "").strip().lower()
    title = str(fg_info.get("title") or "")
    vs_ws = extract_vscode_workspace_name(title) if exe in ("code.exe", "code - insiders.exe") else None

    matched: list[dict[str, Any]] = []
    for s in alerts:
        ts_ms = int(s["updated_at_ms"])
        active_since = fg_changed or (last_input_ms is not None and last_input_ms >= ts_ms + 500)
        if not active_since:
            continue

        provider = str(s.get("provider") or "claude_code")
        source = str(s.get("source") or "")
        # The VS Code extension keeps its chats in the app's folder, so the hook calls both of them "App"
        if provider.startswith("antigravity_") and source not in ("VS Code", "CLI") and exe == "antigravity.exe":
            matched.append(s)
        elif provider in ("claude_code", "codex") or (provider.startswith("antigravity_") and source != "CLI"):
            if vs_ws is not None and does_vscode_workspace_match_session(vs_ws, s):
                matched.append(s)
    return matched


def _score_antigravity_title_match(win_title: str, candidate: str) -> int:
    win_clean = " ".join(str(win_title or "").split()).lower()
    cand_clean = " ".join(str(candidate or "").split()).lower()
    if not win_clean or not cand_clean:
        return 0
    if win_clean == cand_clean:
        return 100
    win_prefix = win_clean.rstrip(".").rstrip("…").strip()
    cand_prefix = cand_clean.rstrip(".").rstrip("…").strip()
    if (len(win_prefix) >= 6 and cand_clean.startswith(win_prefix)) or (
        len(cand_prefix) >= 6 and win_clean.startswith(cand_prefix)
    ):
        return 90
    if len(cand_clean) >= 3 and cand_clean in win_clean:
        return 70
    return 0


def _title_contains_token(title: str, token: str) -> bool:
    low_title = str(title or "").lower()
    tok = str(token or "").strip().lower()
    if not low_title or len(tok) < 2:
        return False
    if "\\" in tok or "/" in tok:
        return tok in low_title
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low_title))


def enumerate_top_level_windows() -> list[dict[str, Any]]:
    """Return visible top-level Windows in Z-order with hwnd, pid, exe_name, title, minimized."""
    if sys.platform != "win32":
        return []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        pid_exe_cache: dict[int, str] = {}
        windows: list[dict[str, Any]] = []

        def _enum_cb(hwnd: wintypes.HWND, _lparam: wintypes.LPARAM) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if not title:
                return True

            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            pid_val = int(pid.value)
            exe_name = pid_exe_cache.get(pid_val)
            if exe_name is None:
                exe_name = ""
                if pid_val:
                    proc_handle = kernel32.OpenProcess(0x1000, False, pid_val)
                    if proc_handle:
                        try:
                            exe_buf = ctypes.create_unicode_buffer(512)
                            size = wintypes.DWORD(512)
                            if kernel32.QueryFullProcessImageNameW(proc_handle, 0, exe_buf, ctypes.byref(size)):
                                exe_name = os.path.basename(exe_buf.value).lower()
                        finally:
                            kernel32.CloseHandle(proc_handle)
                pid_exe_cache[pid_val] = exe_name

            windows.append(
                {
                    "hwnd": int(hwnd),
                    "pid": pid_val,
                    "exe_name": exe_name,
                    "title": title,
                    "minimized": bool(user32.IsIconic(hwnd)),
                }
            )
            return True

        cb_ref = WNDENUMPROC(_enum_cb)
        user32.EnumWindows(cb_ref, 0)
        return windows
    except Exception:
        return []


def find_window_for_session(
    session: dict[str, Any],
    windows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Select the best matching window for a session notification from an enumerated list."""
    if not session or not windows:
        return None

    provider = str(session.get("provider") or "claude_code")
    source = str(session.get("source") or "")
    project = str(session.get("project") or "").strip()
    cwd = str(session.get("cwd") or "").strip()
    ag_title = str(session.get("title") or "").strip()
    has_specific_project = bool(project and project.lower() not in _GENERIC_PROJECTS)

    best_score = 0
    best_win: dict[str, Any] | None = None

    for w in windows:
        if not w.get("hwnd"):
            continue
        exe = str(w.get("exe_name") or "").strip().lower()
        title = str(w.get("title") or "")
        score = 0

        if provider.startswith("antigravity_") and source != "CLI":
            # The VS Code extension keeps its chats in the app's folder, so the hook calls both of them "App"
            if exe == "antigravity.exe" and source != "VS Code":
                if ag_title:
                    score = max(score, _score_antigravity_title_match(title, ag_title))
                if has_specific_project:
                    score = max(score, _score_antigravity_title_match(title, project))
                if score == 0:
                    score = 40
            elif exe in _VSCODE_EXES:
                ws = extract_vscode_workspace_name(title)
                if ws:
                    if has_specific_project and ws.lower() == project.lower():
                        score = 100
                    elif does_vscode_workspace_match_session(ws, session):
                        score = 85
                elif has_specific_project and _title_contains_token(title, project):
                    score = 60
                if score == 0 and not has_specific_project and not cwd:
                    score = 30
                if source != "VS Code":  # an app window showing this chat is surer than a folder's name
                    score -= 35

        elif provider.startswith("antigravity_") and source == "CLI":
            if exe in _TERMINAL_EXES:
                if (has_specific_project and _title_contains_token(title, project)) or (
                    cwd and cwd.lower() in title.lower()
                ):
                    score = 90
                elif _title_contains_token(title, "antigravity") or _title_contains_token(title, "agy"):
                    score = 70
                else:
                    score = 25
            elif exe in _VSCODE_EXES:
                ws = extract_vscode_workspace_name(title)
                if ws and does_vscode_workspace_match_session(ws, session):
                    score = 85

        elif provider in ("claude_code", "codex"):
            kw = "claude" if provider == "claude_code" else "codex"
            if exe in _VSCODE_EXES:
                ws = extract_vscode_workspace_name(title)
                if ws:
                    if has_specific_project and ws.lower() == project.lower():
                        score = 100 + (5 if _title_contains_token(title, kw) else 0)
                    elif does_vscode_workspace_match_session(ws, session):
                        score = 85 + (5 if _title_contains_token(title, kw) else 0)
                elif not has_specific_project and not cwd:
                    score = 45 if _title_contains_token(title, kw) else 25
            elif exe in _ALT_EDITOR_EXES:
                ws = extract_editor_workspace_name(title, exe)
                if ws:
                    if has_specific_project and ws.lower() == project.lower():
                        score = 95 + (5 if _title_contains_token(title, kw) else 0)
                    elif does_vscode_workspace_match_session(ws, session):
                        score = 80 + (5 if _title_contains_token(title, kw) else 0)
            elif exe in _TERMINAL_EXES:
                if (has_specific_project and _title_contains_token(title, project)) or (
                    cwd and cwd.lower() in title.lower()
                ):
                    score = 90 + (5 if _title_contains_token(title, kw) else 0)
                elif _title_contains_token(title, kw):
                    score = 65
                elif not has_specific_project and not cwd:
                    score = 20
            elif provider == "claude_code" and exe == "claude.exe":
                score = 50
            elif provider == "codex" and exe == "codex.exe":
                score = 95 if has_specific_project and _title_contains_token(title, project) else 45

        if score > best_score:
            best_score = score
            best_win = w

    return best_win


def bring_window_to_front(hwnd: int) -> bool:
    """Restore if minimized and focus a top-level Windows HWND."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
        user32.AllowSetForegroundWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        target = wintypes.HWND(int(hwnd))
        if not user32.IsWindow(target):
            return False

        if user32.IsIconic(target):
            user32.ShowWindow(target, 9)  # SW_RESTORE

        user32.AllowSetForegroundWindow(0xFFFFFFFF)
        user32.BringWindowToTop(target)
        fg_ok = bool(user32.SetForegroundWindow(target))
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            return True

        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = int(user32.GetWindowThreadProcessId(fg_hwnd, None)) if fg_hwnd else 0
        cur_tid = int(kernel32.GetCurrentThreadId())
        target_tid = int(user32.GetWindowThreadProcessId(target, None))

        attached_tids: list[int] = []
        try:
            if fg_tid and fg_tid != cur_tid:
                if user32.AttachThreadInput(cur_tid, fg_tid, True):
                    attached_tids.append(fg_tid)
            if target_tid and target_tid not in (cur_tid, fg_tid):
                if user32.AttachThreadInput(cur_tid, target_tid, True):
                    attached_tids.append(target_tid)

            user32.BringWindowToTop(target)
            user32.ShowWindow(target, 5)  # SW_SHOW
            fg_ok = bool(user32.SetForegroundWindow(target)) or fg_ok
        finally:
            for tid in attached_tids:
                user32.AttachThreadInput(cur_tid, tid, False)

        if int(user32.GetForegroundWindow() or 0) != int(hwnd):
            GWL_EXSTYLE = -20
            WS_EX_TOPMOST = 0x0008
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_SHOWWINDOW = 0x0040
            HWND_TOPMOST = wintypes.HWND(-1)
            HWND_NOTOPMOST = wintypes.HWND(-2)

            was_topmost = bool(user32.GetWindowLongW(target, GWL_EXSTYLE) & WS_EX_TOPMOST)
            user32.SetWindowPos(target, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
            if not was_topmost:
                user32.SetWindowPos(
                    target,
                    HWND_NOTOPMOST,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
                )
            fg_ok = bool(user32.SetForegroundWindow(target)) or fg_ok

        return int(user32.GetForegroundWindow() or 0) == int(hwnd) or fg_ok
    except Exception:
        return False


def focus_session_window(
    session: dict[str, Any],
    windows: list[dict[str, Any]] | None = None,
) -> bool:
    """Find and bring into focus the window corresponding to a session alert."""
    win_list = windows if windows is not None else enumerate_top_level_windows()
    target = find_window_for_session(session, win_list)
    if not target:
        return False
    return bring_window_to_front(int(target["hwnd"]))
