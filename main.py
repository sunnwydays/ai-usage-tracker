"""Entrypoint for AI Usage Tracker (tray overlay + headless --sync/--summary CLI)."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import datetime
from pathlib import Path
import subprocess
import sys

from config import DB_PATH, DEFAULT_LIMITS, load_config
from db import UsageDB, resolve_pool_remaining
from parsers import sync_all

ERROR_ALREADY_EXISTS = 183
MUTEX_NAME = "Local\\AIUsageTrackerOverlayMutex"


def _enable_dpi_awareness() -> None:
    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            user32 = ctypes.WinDLL("user32")
            user32.SetProcessDPIAware()
        except Exception:
            pass


def _acquire_single_instance_mutex() -> wintypes.HANDLE | None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return None
    return handle


def _fmt_reset(resets_at: int | None, now_ts: int) -> str:
    if resets_at is None:
        return "—"
    diff = resets_at - now_ts
    if diff <= 0:
        return "Reset"
    mins = diff // 60
    hours = mins // 60
    days = hours // 24
    if days >= 1:
        return f"in {days}d {hours % 24}h"
    if hours >= 1:
        return f"in {hours}h {mins % 60}m"
    return f"in {max(1, mins)}m"


def _print_summary(db: UsageDB, cfg: dict | None = None) -> None:
    cfg = cfg or load_config()
    dual = db.query_dual_window_usage(reset_anchors=cfg.get("reset_anchors"))
    now_ts = dual["now_ts"]
    providers = dual["providers"]
    rate_limits = dual.get("rate_limits") or {}
    limits = cfg.get("limits") or DEFAULT_LIMITS
    calibrated = cfg.get("calibrated") or {}
    show_partner = bool(cfg.get("show_antigravity_partner", False))

    rows = [
        ("claude_code", "Claude Code"),
        ("antigravity_gemini", "Antigravity (Gemini)" if show_partner else "Antigravity"),
    ]
    if show_partner:
        rows.append(("antigravity_partner", "Antigravity (Partner)"))

    print("=== AI Usage Remaining (5h & 7d % left) ===")
    for key, label in rows:
        st = providers[key]
        lim = limits.get(key) or DEFAULT_LIMITS[key]
        res = resolve_pool_remaining(
            key,
            st,
            lim,
            rate_limits,
            now_ts,
            calibrated=bool(calibrated.get(key)),
        )
        r5 = _fmt_reset(res["resets_5h_at"], now_ts) if res["resets_5h_at"] is not None else "—"
        r7 = _fmt_reset(res["resets_7d_at"], now_ts) if res["resets_7d_at"] is not None else "—"
        print(f"  {label:<22} [{res['tag']}]  5h: {res['rem_5h']:5.1f}% ({r5})  |  7d: {res['rem_7d']:5.1f}% ({r7})")

    rl = dual.get("codex_rate_limits")
    if rl:
        p_used = 0.0 if rl["primary_expired"] else float(rl["primary_used_pct"] or 0.0)
        s_used = 0.0 if rl["secondary_expired"] else float(rl["secondary_used_pct"] or 0.0)
        p_rem = max(0.0, min(100.0, 100.0 - p_used))
        s_rem = max(0.0, min(100.0, 100.0 - s_used))
        p_rst = "Reset" if rl["primary_expired"] else _fmt_reset(rl["primary_resets_at"], now_ts)
        s_rst = "Reset" if rl["secondary_expired"] else _fmt_reset(rl["secondary_resets_at"], now_ts)
        print(f"  {'Codex':<22} [Live]  5h: {p_rem:5.1f}% ({p_rst})  |  7d: {s_rem:5.1f}% ({s_rst})")
    else:
        print(f"  {'Codex':<22} [Live]  5h: 100.0% (—)  |  7d: 100.0% (—)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Usage Tracker — Windows taskbar overlay & SQLite sync")
    parser.add_argument("--sync", action="store_true", help="Run incremental log sync into SQLite and exit")
    parser.add_argument("--force", action="store_true", help="Force re-parse of all files during --sync")
    parser.add_argument("--summary", action="store_true", help="Print 5h/today/7d/all summary and exit")
    parser.add_argument("--minimized", action="store_true", help="Start in system tray with overlay hidden")
    args = parser.parse_args(argv)

    cfg = load_config()
    db = UsageDB(DB_PATH)

    if args.sync or args.summary:
        if args.sync:
            res = sync_all(db, cfg, force=args.force)
            print(
                f"Synced {res['files_parsed']}/{res['files_checked']} files, "
                f"upserted {res['events_upserted']} events, "
                f"errors={len(res['errors'])}"
            )
            for err in res["errors"][:5]:
                print(f"  [err] {err}", file=sys.stderr)
        if args.summary:
            _print_summary(db, cfg)
        return 0

    _enable_dpi_awareness()
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        from tray import broadcast_show_overlay

        broadcast_show_overlay()
        return 0

    from overlay import UsageOverlayApp
    from queue_service import QueueService

    # Only the mutex owner can recover or dispatch unattended tasks.
    service = QueueService(Path.home() / ".ai-usage-tracker")
    app = UsageOverlayApp(db=db, cfg=cfg, start_minimized=args.minimized, queue_service=service)
    app.run()
    if app.restart_requested:
        # The new instance would defer to this one while the mutex is still held.
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(mutex))
        subprocess.Popen([sys.executable, str(Path(__file__).resolve())])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
