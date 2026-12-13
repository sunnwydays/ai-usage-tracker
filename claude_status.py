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


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def _truncate_title(title: str, max_len: int = 24) -> str:
    clean = " ".join(str(title or "").split())
    if not clean:
        return ""
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1] + "…"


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
            if cid and s["project"] == "Antigravity" and cid in titles:
                short_title = _truncate_title(titles[cid], 24)
                if short_title:
                    s = dict(s)
                    s["project"] = short_title
        filtered.append(s)
    return filtered


def read_claude_sessions(
    status_dir: Path | None = None,
    now_ts: float | None = None,
    done_ttl_sec: int = 30 * 60,
    working_ttl_sec: int = 2 * 3600,
    ag_db_paths: list[Path] | tuple[Path, ...] | None = None,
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

        ttl_sec = working_ttl_sec if status == "working" else done_ttl_sec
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
                "status": status,
                "event": str(raw.get("event") or ""),
                "message": message,
                "seq": int(raw.get("seq") or 0),
                "updated_at": updated_at_ms // 1000,
                "updated_at_ms": updated_at_ms,
            }
        )

    use_ag_dbs = ag_db_paths
    if use_ag_dbs is None and (status_dir is None or Path(status_dir) == default_status_dir()):
        use_ag_dbs = _default_ag_db_paths()
    if use_ag_dbs is not None:
        sessions = _filter_and_enrich_ag_sessions(sessions, use_ag_dbs)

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
        card_pill_text = "! INPUT" if len(needs_input) == 1 else f"! {len(needs_input)} INPUT"
    elif done:
        state = "done"
        card_pill_text = "✓ DONE" if len(done) == 1 else f"✓ {len(done)} DONE"
    elif working:
        state = "working"
        card_pill_text = "● Working" if len(working) == 1 else f"● {len(working)} working"
    else:
        state = "idle"
        card_pill_text = ""

    if needs_input and done:
        collapsed_text = f"! {len(needs_input)} Input · ✓ {len(done)} Done"
        tooltip_prefix = f"[! {len(needs_input)} Input, ✓ {len(done)} Done] "
    elif needs_input:
        if len(needs_input) == 1:
            collapsed_text = f"! Input: {needs_input[0]['project']}"
            tooltip_prefix = f"[! Input: {needs_input[0]['project']}] "
        else:
            collapsed_text = f"! {len(needs_input)} Input: {_format_project_list(needs_input)}"
            tooltip_prefix = f"[! {len(needs_input)} Input] "
    elif done:
        if len(done) == 1:
            collapsed_text = f"✓ Done: {done[0]['project']}"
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
                    overall["collapsed_text"] = f"! {tag}: {s['project']}"
                    overall["tooltip_prefix"] = f"[! {tag}: {s['project']}] "
                else:
                    overall["collapsed_text"] = f"✓ {tag}: {s['project']}"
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


_VSCODE_SUFFIX_RE = re.compile(
    r"\s+-\s+Visual Studio Code(?:\s+-\s+Insiders)?\s*$",
    re.IGNORECASE,
)


def extract_vscode_workspace_name(title: str) -> str | None:
    """Extract the open workspace/folder name from a VS Code window title."""
    s = str(title or "").strip()
    if not s or not _VSCODE_SUFFIX_RE.search(s):
        return None
    rest = _VSCODE_SUFFIX_RE.sub("", s).strip()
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
        if provider.startswith("antigravity_") and source not in ("VS Code", "CLI"):
            if exe == "antigravity.exe":
                matched.append(s)
        elif provider in ("claude_code", "codex") or (provider.startswith("antigravity_") and source == "VS Code"):
            if vs_ws is not None and does_vscode_workspace_match_session(vs_ws, s):
                matched.append(s)
    return matched
