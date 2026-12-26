"""Entrypoint for AI Usage Tracker (tray overlay + headless --sync/--summary CLI)."""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import datetime
from pathlib import Path
import subprocess
import sys

from config import DB_PATH, load_config
from db import UsageDB
from parsers import sync_all
from providers import usage_pools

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

    def window(rem: float | None, resets_at: int | None) -> str:
        return "    —" if rem is None else f"{rem:5.1f}% ({_fmt_reset(resets_at, now_ts)})"

    print("=== AI Usage Remaining (5h & 7d % left) ===")
    pools = usage_pools(dual, cfg)
    if not pools:
        print("  No AI tools found")
    for p in pools.values():
        if p["note"]:
            print(f"  {p['label']:<22} —  {p['note']}")
            continue
        print(f"  {p['label']:<22} [{'Est.' if p['est'] else 'Live'}]  5h: {window(p['rem_5h'], p['resets_5h_at'])}"
              f"  |  7d: {window(p['rem_7d'], p['resets_7d_at'])}")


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
