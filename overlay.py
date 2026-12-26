"""Minimal dark frameless Windows taskbar HUD overlay showing 5h & 7d usage percentages."""

from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
import datetime
import os
from pathlib import Path
import threading
import time
import tkinter as tk
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from queue_service import QueueService

from advisor import compute_advice, compute_daily_tank
from claude_status import (
    PROVIDER_ORDER,
    default_status_dir,
    extract_vscode_workspace_name,
    find_alerts_dismissed_by_focus,
    fmt_alert_age,
    focus_session_window,
    get_foreground_window_info,
    get_last_input_epoch_ms,
    is_distinct_chat_title,
    load_dismissed,
    play_notification_sound,
    read_claude_sessions,
    save_dismissed,
    summarize_claude_alerts,
    summarize_provider_alerts,
    truncate_title,
    write_overlay_presence,
)
from config import (
    DATA_DIR,
    DEFAULT_DAILY_TANK_WEIGHTS,
    DEFAULT_LIMITS,
    ICON_PATH,
    is_startup_enabled,
    save_config,
    set_startup_enabled,
)
from db import UsageDB, resolve_pool_remaining
from parsers import sync_all
from tray import Win32TrayIcon, ensure_tray_icon_file
import ui_theme as ui

# Theme palette
BG_OUTER = "#262C38"
BG_MAIN = "#0F1117"
BG_CARD = "#161A22"
BG_TANK = "#121826"
BORDER_TANK_DEFAULT = "#263347"
FG_TANK_KICKER = "#7D8FA8"
BG_PILL = "#1E2430"
BG_PILL_ACTIVE = "#2B3344"
BG_BAR_TRACK = "#232936"
BG_DONE_PILL = "#132E25"
BG_INPUT_PILL = "#332612"

FG_TEXT = "#F1F5F9"
FG_MUTED = "#8B95A7"
FG_DIM = "#64748B"

ACCENT_CLAUDE = "#E88D67"
ACCENT_CODEX = "#34D399"
ACCENT_AG_GEMINI = "#60A5FA"
ACCENT_AG_PARTNER = "#A78BFA"
ACCENT_ADVISOR = "#38BDF8"
ACCENT_WARN = "#FBBF24"
ACCENT_DANGER = "#F87171"

FONT_FAMILY = "Segoe UI"
WINDOW_WIDTH = 360

SPI_GETWORKAREA = 0x0030
GA_ROOT = 2
DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1 = 19
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36
DWMWCP_ROUND = 2
CAPTION_COLOR_BGR = 0x0017110F
TEXT_COLOR_BGR = 0x00F9F5F1

PROVIDER_CARDS = (
    ("claude_code", "Claude Code", ACCENT_CLAUDE, False),
    ("codex", "Codex", ACCENT_CODEX, True),
    ("antigravity_gemini", "Antigravity (Gemini)", ACCENT_AG_GEMINI, False),
    ("antigravity_partner", "Antigravity (Partner)", ACCENT_AG_PARTNER, False),
)


def fmt_countdown(resets_at: int | None, now_ts: int) -> str:
    """Format reset countdown concisely."""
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


def fmt_rel_time(ts: int | None, now_ts: int) -> str:
    """Format relative sync timestamp."""
    if not ts:
        return "Syncing…"
    diff = max(0, now_ts - ts)
    if diff < 5:
        return "Synced just now"
    if diff < 60:
        return f"Synced {diff}s ago"
    if diff < 3600:
        return f"Synced {diff // 60}m ago"
    return f"Synced {diff // 3600}h ago"


def compute_week_left_pct(resets_7d_at: int | None, now_ts: int) -> float | None:
    """Return % of the 7-day window remaining, or None if unknown/expired."""
    if resets_7d_at is None:
        return None
    diff = int(resets_7d_at) - int(now_ts)
    if diff <= 0:
        return None
    return max(0.0, min(100.0, (diff / (7 * 86400)) * 100.0))


def compute_scaled_min_width(base_width: int, tk_scaling: float, req_width: int) -> int:
    """Compute overlay width honoring DPI-scaled minimum width and requested content width."""
    dpi_factor = max(1.0, float(tk_scaling) / (96.0 / 72.0))
    min_w = int(round(base_width * dpi_factor))
    return max(min_w, int(req_width))


def get_work_area() -> tuple[int, int, int, int]:
    """Return Windows taskbar-aware work area (left, top, right, bottom)."""
    rect = wintypes.RECT()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(wintypes.RECT), wintypes.UINT]
    user32.SystemParametersInfoW.restype = wintypes.BOOL
    if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, 1920, 1040


def get_top_level_hwnd(root: tk.Misc) -> int:
    """Return the outer Win32 top-level window handle for a Tk root widget."""
    inner = int(root.winfo_id())
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        top = user32.GetAncestor(wintypes.HWND(inner), GA_ROOT)
        if top:
            return int(top)
    except Exception:
        pass
    return inner


def apply_rounded_corners(hwnd: int) -> None:
    """Apply Windows 11 rounded corners when supported."""
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        pref = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


def apply_window_chrome(hwnd: int, overlay_mode: bool) -> None:
    """Apply Windows 11 rounded corners and dark native title-bar colors when decorated."""
    apply_rounded_corners(hwnd)
    if overlay_mode:
        return
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        dark = ctypes.c_int(1)
        hr = dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), ctypes.sizeof(dark))
        if hr != 0:
            dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1,
                ctypes.byref(dark),
                ctypes.sizeof(dark),
            )
        caption = ctypes.c_uint32(CAPTION_COLOR_BGR)
        dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), DWMWA_CAPTION_COLOR, ctypes.byref(caption), ctypes.sizeof(caption))
        text_col = ctypes.c_uint32(TEXT_COLOR_BGR)
        dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), DWMWA_TEXT_COLOR, ctypes.byref(text_col), ctypes.sizeof(text_col))
    except Exception:
        pass


class UsageOverlayApp:
    """Taskbar-toggled dark HUD overlay showing 5h & 7d usage percentages."""

    def __init__(
        self,
        db: UsageDB,
        cfg: dict[str, Any],
        start_minimized: bool = False,
        claude_status_dir: Path | None = None,
        dismissed_path: Path | None = None,
        queue_service: QueueService | None = None,
    ) -> None:
        self.db = db
        self._queue_service = queue_service
        self._queue_window: tk.Toplevel | None = None
        self._queue_pools: dict = {}
        self._queue_error = ""
        self._chat_sessions: list[dict] = []
        self._chat_stops = set()
        self.cfg = cfg
        self.start_minimized = start_minimized
        self._overlay_mode = bool(cfg.get("overlay_mode", True))
        self._suppress_configure_save = False
        self._configure_save_after_id: str | None = None

        self.root = tk.Tk()
        self.root.title("AI Usage Tracker")
        if start_minimized:
            self.root.withdraw()
        self.root.overrideredirect(self._overlay_mode)
        self.root.resizable(False, False)
        self.root.configure(bg=BG_OUTER)
        self._apply_window_icon()
        self.root.attributes("-topmost", bool(cfg.get("always_on_top", True)))
        self.root.attributes("-alpha", float(cfg.get("opacity", 0.95)))
        self.root.protocol("WM_DELETE_WINDOW", self.hide_overlay)

        self._visible = not start_minimized
        self._collapsed = bool(cfg.get("collapsed", False))
        self._advisor_open = bool(cfg.get("show_advisor", False))
        self._show_ag_partner = bool(cfg.get("show_antigravity_partner", False))
        self._settings_open = False
        self._sync_in_progress = False
        self._last_synced_at: int | None = None
        self._last_errors: list[str] = []
        self._drag_origin: tuple[int, int] | None = None
        self._quitting = False
        self.restart_requested = False

        self._claude_status_dir = Path(claude_status_dir) if claude_status_dir is not None else default_status_dir()
        self._dismissed_path = Path(dismissed_path) if dismissed_path is not None else (DATA_DIR / "claude_dismissed.json")
        self._claude_dismissed: dict[str, int] = load_dismissed(self._dismissed_path)
        self._seen_claude_sound_ts: dict[str, int] = {}
        self._claude_summary: dict[str, Any] = summarize_claude_alerts([], {})
        self._provider_summaries: dict[str, dict[str, Any]] = {
            k: summarize_claude_alerts([], {}) for k in PROVIDER_ORDER
        }
        self._last_claude_render_sig: Any = None
        self._last_fg_key: tuple[int, str, str] | None = None
        self._status_poll_after_id: str | None = None
        self._auto_sync_after_id: str | None = None
        self._base_tray_tip: str = ""

        self.tray: Win32TrayIcon | None = None
        self._cards: dict[str, dict[str, Any]] = {}
        self._bar_state: dict[tk.Canvas, tuple[float, str, float | None]] = {}

        self._build_ui()
        self._position_window()

        self.root.bind("<Escape>", lambda _e: self.hide_overlay() if self._overlay_mode else None)
        self.root.bind("<Configure>", self._on_root_configure)

        if start_minimized:
            self.root.withdraw()
        else:
            self.root.update_idletasks()
            self._apply_native_chrome()

        self._start_tray()
        self.refresh_view()
        write_overlay_presence(os.getpid(), bool(self.cfg.get("notify_sound", True)), self._claude_status_dir)
        self._poll_claude_status(initial=True)
        self._schedule_claude_status_poll()
        self.trigger_sync()
        self._schedule_auto_sync()
        if self._queue_service:
            self.root.after(30000, self._queue_tick)

    def _build_ui(self) -> None:
        self.container = tk.Frame(self.root, bg=BG_MAIN, bd=0, highlightthickness=0)
        self.container.pack(fill="both", expand=True, padx=1, pady=1)

        # Header (pack right controls before expanding title so buttons never clip)
        self.header = tk.Frame(self.container, bg=BG_MAIN, cursor="fleur")
        self.header.pack(fill="x", padx=12, pady=(8, 8) if self._collapsed else (10, 8))

        right_hdr = tk.Frame(self.header, bg=BG_MAIN)
        right_hdr.pack(side="right")

        left_hdr = tk.Frame(self.header, bg=BG_MAIN)
        left_hdr.pack(side="left", fill="x", expand=True, padx=(0, 8))

        self.status_dot = tk.Label(left_hdr, text="●", font=(FONT_FAMILY, 9), fg=ACCENT_CODEX, bg=BG_MAIN)
        self.status_dot.pack(side="left", padx=(0, 6))

        self.title_lbl = tk.Label(left_hdr, text="AI Usage", font=(FONT_FAMILY, 11, "bold"), fg=FG_TEXT, bg=BG_MAIN)
        self.title_lbl.pack(side="left")

        if self._queue_service:
            self.btn_queue = self._make_icon_btn(right_hdr, "Queue", self._show_queue)
        self.btn_overlay_mode = self._make_icon_btn(right_hdr, "⧉", self.toggle_overlay_mode)
        self.btn_top = self._make_icon_btn(right_hdr, "📌", self.toggle_topmost)
        self.btn_settings = self._make_icon_btn(right_hdr, "⚙", self.toggle_settings)
        self.btn_collapse = self._make_icon_btn(right_hdr, "▴" if self._collapsed else "▾", self.toggle_collapse)
        self.btn_close = self._make_icon_btn(right_hdr, "✕", self.hide_overlay)
        self._update_topmost_btn_style()
        self._update_overlay_mode_btn_style()
        self._update_collapse_btn_style()
        if hasattr(self, "collapsed_alert_bar"):
            self._last_claude_render_sig = None
            self._render_claude_status()

        for widget in (self.header, left_hdr, self.status_dot, self.title_lbl):
            widget.bind("<ButtonPress-1>", self._on_drag_start)
            widget.bind("<B1-Motion>", self._on_drag_move)
            widget.bind("<ButtonRelease-1>", self._on_drag_end)
            widget.bind("<Double-Button-1>", self._snap_to_corner)

        # Collapsed Claude Code alert strip (packed below header only when collapsed with active alerts)
        self.collapsed_alert_bar = tk.Frame(self.container, bg=BG_DONE_PILL, cursor="hand2")
        self.collapsed_alert_lbl = tk.Label(
            self.collapsed_alert_bar,
            text="",
            font=(FONT_FAMILY, 8, "bold"),
            fg=ACCENT_CODEX,
            bg=BG_DONE_PILL,
            anchor="w",
            justify="left",
        )
        self.collapsed_alert_lbl.pack(side="left", fill="x", expand=True, padx=(10, 4), pady=4)
        self.collapsed_alert_close = tk.Label(
            self.collapsed_alert_bar,
            text="✕",
            font=(FONT_FAMILY, 8, "bold"),
            fg=FG_MUTED,
            bg=BG_DONE_PILL,
            padx=8,
            pady=4,
            cursor="hand2",
        )
        self.collapsed_alert_close.pack(side="right")
        for w in (self.collapsed_alert_bar, self.collapsed_alert_lbl):
            w.bind("<Button-1>", lambda _e: self._on_collapsed_alert_click())
        self.collapsed_alert_close.bind("<Button-1>", lambda _e: self._dismiss_all_claude_alerts())

        # Collapsible body wrapping today's tank, cards, advisor, and settings
        self.body_frame = tk.Frame(self.container, bg=BG_MAIN)
        if not self._collapsed:
            self.body_frame.pack(fill="x")

        self.main_col = tk.Frame(self.body_frame, bg=BG_MAIN)
        self.main_col.pack(side="left", fill="both", expand=True, anchor="n")
        self._build_daily_tank_card(self.main_col)

        # Cards container
        self.cards_frame = tk.Frame(self.main_col, bg=BG_MAIN)
        self.cards_frame.pack(fill="x", padx=12, pady=(0, 3))

        for key, title, accent, _is_live in PROVIDER_CARDS:
            card = self._build_percent_card(self.cards_frame, title, accent)
            pill = tk.Label(
                card["top_row"],
                text="",
                font=(FONT_FAMILY, 7, "bold"),
                fg=ACCENT_CODEX,
                bg=BG_DONE_PILL,
                padx=7,
                pady=1,
            )
            pill.bind("<Button-1>", lambda _e, k=key: self._on_provider_pill_click(k))
            card["status_pill"] = pill
            card["alerts_frame"] = tk.Frame(card["body"], bg=BG_CARD)
            self._cards[key] = card

        self.claude_status_pill = self._cards["claude_code"]["status_pill"]
        self.claude_alerts_frame = self._cards["claude_code"]["alerts_frame"]
        self._apply_ag_partner_visibility()

        # Collapsible Usage Advisor card (toggled by ✦)
        self.advisor_frame = ui.panel(self.main_col)
        self._build_advisor_panel()
        if self._advisor_open:
            self.advisor_frame.pack(fill="x", padx=12, pady=(0, 10))

        # Collapsible settings & calibration drawer (hidden initially)
        self.settings_frame = ui.panel(self.body_frame)
        self._build_settings_panel()

    def _make_icon_btn(self, parent: tk.Widget, text: str, cmd: Any) -> tk.Label:
        lbl = tk.Label(
            parent,
            text=text,
            font=(FONT_FAMILY, 9),
            fg=FG_MUTED,
            bg=BG_MAIN,
            padx=6,
            pady=2,
            cursor="hand2",
        )
        lbl.pack(side="left", padx=1)
        lbl.bind("<Enter>", lambda _e: lbl.configure(bg=BG_PILL, fg=FG_TEXT))
        lbl.bind("<Leave>", lambda _e: lbl.configure(bg=BG_MAIN, fg=self._btn_rest_fg(lbl)))
        lbl.bind("<Button-1>", lambda _e: cmd())
        return lbl

    def _btn_rest_fg(self, lbl: tk.Label) -> str:
        if lbl is self.btn_overlay_mode and self._overlay_mode:
            return ACCENT_AG_GEMINI
        if lbl is self.btn_top and self.cfg.get("always_on_top", True):
            return ACCENT_AG_GEMINI
        if lbl is self.btn_settings and self._settings_open:
            return ACCENT_AG_GEMINI
        if lbl is self.btn_collapse and self._collapsed:
            return ACCENT_AG_GEMINI
        return FG_MUTED

    def _update_topmost_btn_style(self) -> None:
        self.btn_top.configure(fg=ACCENT_AG_GEMINI if self.cfg.get("always_on_top", True) else FG_MUTED)

    def _update_overlay_mode_btn_style(self) -> None:
        self.btn_overlay_mode.configure(fg=self._btn_rest_fg(self.btn_overlay_mode))

    def _update_collapse_btn_style(self) -> None:
        self.btn_collapse.configure(
            text="▴" if self._collapsed else "▾",
            fg=ACCENT_AG_GEMINI if self._collapsed else FG_MUTED,
        )

    def _build_advisor_panel(self) -> None:
        stripe = ui.stripe(self.advisor_frame, ACCENT_ADVISOR)
        stripe.pack(side="left", fill="y", padx=(8, 0), pady=8)

        body = tk.Frame(self.advisor_frame, bg=BG_CARD)
        body.pack(side="left", fill="both", expand=True, padx=10, pady=7)

        self.adv_first_lbl = self._make_advisor_row(body, "Use first:", FG_TEXT, bold=True)
        self.adv_split_lbl = self._make_advisor_row(body, "Split:", FG_MUTED, bold=False)

    def _tk_scaling(self) -> float:
        try:
            return float(self.root.tk.call("tk", "scaling"))
        except Exception:
            return 96.0 / 72.0

    def _dpi_factor(self) -> float:
        return max(1.0, self._tk_scaling() / (96.0 / 72.0))

    def _compute_window_width(self) -> int:
        return compute_scaled_min_width(WINDOW_WIDTH, self._tk_scaling(), self.root.winfo_reqwidth())

    def _make_advisor_row(self, parent: tk.Widget, key_text: str, fg: str, bold: bool) -> tk.Label:
        row = tk.Frame(parent, bg=BG_CARD)
        row.pack(fill="x", pady=1)
        tk.Label(row, text=key_text, font=(FONT_FAMILY, 7, "bold"), fg=FG_DIM, bg=BG_CARD, width=9, anchor="nw").pack(side="left")
        font_spec = (FONT_FAMILY, 8, "bold") if bold else (FONT_FAMILY, 8)
        val = tk.Label(
            row,
            text="—",
            font=font_spec,
            fg=fg,
            bg=BG_CARD,
            anchor="w",
            justify="left",
            wraplength=int(round(250 * self._dpi_factor())),
        )
        val.pack(side="left", fill="x", expand=True)
        return val

    def _make_bar_row(self, parent: tk.Widget, label_text: str) -> tuple[tk.Canvas, tk.Label]:
        row = tk.Frame(parent, bg=BG_CARD)
        row.pack(fill="x", pady=(4, 0))

        # Pack left label and right value label BEFORE the expanding bar so text never clips!
        lbl = tk.Label(row, text=label_text, font=(FONT_FAMILY, 8, "bold"), fg=FG_MUTED, bg=BG_CARD, width=3, anchor="w")
        lbl.pack(side="left")

        val_lbl = tk.Label(row, text="100%", font=(FONT_FAMILY, 8), fg=FG_TEXT, bg=BG_CARD, width=16, anchor="e")
        val_lbl.pack(side="right")

        bar = tk.Canvas(
            row,
            width=int(round(90 * self._dpi_factor())),
            height=10,
            bg=BG_CARD,
            highlightthickness=0,
            bd=0,
        )
        bar.pack(side="left", fill="x", expand=True, padx=(4, 8))
        bar.bind("<Configure>", lambda _e, c=bar: self._redraw_canvas(c))

        return bar, val_lbl

    def _build_daily_tank_card(self, parent: tk.Widget) -> None:
        self.tank_border = ui.panel(parent, BG_TANK, border=BORDER_TANK_DEFAULT)
        self.tank_border.pack(fill="x", padx=12, pady=(0, 6))

        inner = ui.plain_frame(self.tank_border)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        row = ui.plain_frame(inner)
        row.pack(fill="x", padx=10, pady=5)

        self.tank_week_lbl = tk.Label(
            row,
            text="—",
            font=(FONT_FAMILY, 7),
            fg=FG_TANK_KICKER,
            bg=BG_TANK,
        )
        self.tank_week_lbl.pack(side="right")

        tk.Label(
            row,
            text="TODAY'S TANK",
            font=(FONT_FAMILY, 7, "bold"),
            fg=FG_TANK_KICKER,
            bg=BG_TANK,
        ).pack(side="left")

        self.tank_val_lbl = tk.Label(
            row,
            text="100% left",
            font=(FONT_FAMILY, 9, "bold"),
            fg=ACCENT_CODEX,
            bg=BG_TANK,
        )
        self.tank_val_lbl.pack(side="left", padx=(7, 0))

        tk.Frame(parent, bg="#1F2636", height=1).pack(fill="x", padx=16, pady=(0, 7))

    def _build_percent_card(self, parent: tk.Widget, title: str, accent: str) -> dict[str, Any]:
        outer = ui.panel(parent)
        outer.pack(fill="x", pady=(0, 7))

        stripe = ui.stripe(outer, accent)
        stripe.pack(side="left", fill="y", padx=(8, 0), pady=8)

        body = tk.Frame(outer, bg=BG_CARD)
        body.pack(side="left", fill="both", expand=True, padx=10, pady=8)

        top_row = tk.Frame(body, bg=BG_CARD)
        top_row.pack(fill="x", pady=(0, 2))

        title_lbl = tk.Label(top_row, text=title, font=(FONT_FAMILY, 9, "bold"), fg=FG_TEXT, bg=BG_CARD)
        title_lbl.pack(side="left")

        bar_5h, val_5h = self._make_bar_row(body, "5h")
        bar_7d, val_7d = self._make_bar_row(body, "7d")

        return {
            "outer": outer,
            "stripe": stripe,
            "body": body,
            "top_row": top_row,
            "title_lbl": title_lbl,
            "bar_5h": bar_5h,
            "val_5h": val_5h,
            "bar_7d": bar_7d,
            "val_7d": val_7d,
            "accent": accent,
        }

    def _build_settings_panel(self) -> None:
        pad = ui.plain_frame(self.settings_frame)
        pad.pack(fill="x", padx=10, pady=8)

        def small_btn(parent, text, command, *, active=False):
            return ui.button(parent, text, command, height=22, size=11, width=0,
                             fg_color=BG_PILL_ACTIVE if active else BG_PILL)

        usage_row = ui.plain_frame(pad)
        usage_row.pack(fill="x")
        self.advisor_var = tk.BooleanVar(value=self._advisor_open)
        ui.checkbox(usage_row, "Show Use First advisor", self.advisor_var, self.toggle_advisor).pack(side="left")
        small_btn(usage_row, "↻ Refresh", self.trigger_sync).pack(side="right")

        partner_row = ui.plain_frame(pad)
        partner_row.pack(fill="x", pady=(6, 0))
        self.ag_partner_var = tk.BooleanVar(value=self._show_ag_partner)
        ui.checkbox(partner_row, "Show Antigravity Partner", self.ag_partner_var, self.toggle_antigravity_partner).pack(side="left")

        # Opacity row
        op_row = ui.plain_frame(pad)
        op_row.pack(fill="x", pady=(6, 2))
        ui.label(op_row, "Opacity", color=FG_MUTED, size=11).pack(side="left")
        self.opacity_var = tk.IntVar(value=int(round(float(self.cfg.get("opacity", 0.95)) * 100)))
        self.opacity_value_lbl = ui.label(op_row, f"{self.opacity_var.get()}%", color=FG_TEXT, size=11)
        self.opacity_value_lbl.pack(side="right", padx=(6, 0))
        ui.slider(op_row, self.opacity_var, 75, 100, self._on_opacity_change).pack(side="right")

        # Completion sound row
        snd_row = ui.plain_frame(pad)
        snd_row.pack(fill="x", pady=(6, 0))
        self.sound_var = tk.BooleanVar(value=bool(self.cfg.get("notify_sound", True)))
        ui.checkbox(snd_row, "Completion sound", self.sound_var, self._on_sound_checkbox).pack(side="left")
        small_btn(snd_row, "Test", lambda: play_notification_sound("done")).pack(side="right")

        # Auto-dismiss on window focus row
        focus_row = ui.plain_frame(pad)
        focus_row.pack(fill="x", pady=(6, 0))
        self.auto_dismiss_focus_var = tk.BooleanVar(value=bool(self.cfg.get("notify_auto_dismiss_on_focus", False)))
        ui.checkbox(focus_row, "Auto-dismiss on window focus", self.auto_dismiss_focus_var,
                    self._on_auto_dismiss_focus_checkbox).pack(side="left")

        # Startup & Snap row
        act_row = ui.plain_frame(pad)
        act_row.pack(fill="x", pady=(6, 0))
        self.startup_var = tk.BooleanVar(value=is_startup_enabled())
        ui.checkbox(act_row, "Start with Windows", self.startup_var, self._on_startup_checkbox).pack(side="left")
        small_btn(act_row, "Snap Corner", self._snap_to_corner).pack(side="right")

        ui.label(pad, "Calibrate", color=FG_TEXT, size=11, bold=True).pack(fill="x", pady=(12, 0))
        ui.label(pad, "Claude = % used · AG = % left", color=FG_DIM, size=10).pack(fill="x", pady=(0, 4))

        hdr = ui.plain_frame(pad)
        hdr.pack(fill="x")
        ui.label(hdr, "Pool", color=FG_DIM, size=10).pack(side="left", fill="x", expand=True)
        for text in ("5h %", "7d %"):
            lbl = ui.label(hdr, text, color=FG_DIM, size=10)
            lbl.configure(width=56, anchor="center")
            lbl.pack(side="left", padx=2)

        self._cal_vars: dict[str, dict[str, tk.StringVar]] = {}
        for key, label in (
            ("claude_code", "Claude (% used)"),
            ("antigravity_gemini", "AG-Gem (% left)"),
            ("antigravity_partner", "AG-Part (% left)"),
        ):
            row = ui.plain_frame(pad)
            row.pack(fill="x", pady=2)
            ui.label(row, label, color=FG_MUTED, size=11).pack(side="left", fill="x", expand=True)
            v5 = tk.StringVar()
            v7 = tk.StringVar()
            self._cal_vars[key] = {"5h": v5, "7d": v7}
            for var in (v5, v7):
                ui.entry(row, var, 56, height=24, size=11, justify="center").pack(side="left", padx=2)

        cal_btn_row = ui.plain_frame(pad)
        cal_btn_row.pack(fill="x", pady=(6, 4))

        self.cal_hint_lbl = ui.label(cal_btn_row, "", color=ACCENT_WARN, size=10)
        self.cal_hint_lbl.pack(side="left", fill="x", expand=True)

        small_btn(cal_btn_row, "Reset", self._reset_calibration).pack(side="right", padx=(4, 0))
        small_btn(cal_btn_row, "Calibrate", self._apply_calibration, active=True).pack(side="right")

    def _on_opacity_change(self, val: str) -> None:
        alpha = max(0.75, min(1.0, int(float(val)) / 100.0))
        self.opacity_value_lbl.configure(text=f"{int(float(val))}%")
        self.cfg["opacity"] = round(alpha, 2)
        self.root.attributes("-alpha", alpha)
        save_config(self.cfg)

    def _on_startup_checkbox(self) -> None:
        set_startup_enabled(bool(self.startup_var.get()))

    def _on_sound_checkbox(self) -> None:
        self.cfg["notify_sound"] = bool(self.sound_var.get())
        save_config(self.cfg)
        write_overlay_presence(os.getpid(), bool(self.cfg["notify_sound"]), self._claude_status_dir)

    @staticmethod
    def _build_fg_key(fg_info: dict[str, Any] | None) -> tuple[int, str, str] | None:
        if not fg_info:
            return None
        return (
            int(fg_info["hwnd"]),
            str(fg_info["exe_name"]),
            extract_vscode_workspace_name(str(fg_info["title"])) or "",
        )

    def _on_auto_dismiss_focus_checkbox(self) -> None:
        enabled = bool(self.auto_dismiss_focus_var.get())
        self.cfg["notify_auto_dismiss_on_focus"] = enabled
        save_config(self.cfg)
        if enabled:
            self._last_fg_key = self._build_fg_key(get_foreground_window_info())
        else:
            self._last_fg_key = None

    def _apply_window_icon(self) -> None:
        try:
            ensure_tray_icon_file(ICON_PATH)
            self.root.iconbitmap(default=str(ICON_PATH))
        except Exception:
            pass

    def _apply_native_chrome(self) -> None:
        try:
            apply_window_chrome(get_top_level_hwnd(self.root), self._overlay_mode)
        except Exception:
            pass

    def _is_window_shown(self) -> bool:
        if not self._visible:
            return False
        try:
            return self.root.state() == "normal"
        except tk.TclError:
            return self._visible

    def toggle_overlay_mode(self) -> None:
        self.set_overlay_mode(not self._overlay_mode)

    def set_overlay_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self.cfg["overlay_mode"] = enabled
        self.cfg["always_on_top"] = enabled
        self._apply_window_mode(enabled, preserve_pos=True)
        self._update_overlay_mode_btn_style()
        self._update_topmost_btn_style()
        save_config(self.cfg)

    def _apply_window_mode(self, overlay_mode: bool, *, preserve_pos: bool = True) -> None:
        self._overlay_mode = bool(overlay_mode)
        was_visible = self._visible
        was_shown = self._is_window_shown()
        cur_pos: tuple[int, int] | None = None
        if preserve_pos and was_shown:
            try:
                self.root.update_idletasks()
                cur_pos = (self.root.winfo_x(), self.root.winfo_y())
            except tk.TclError:
                cur_pos = None

        self._suppress_configure_save = True
        try:
            if was_visible:
                self.root.withdraw()
            self.root.overrideredirect(self._overlay_mode)
            self.root.resizable(False, False)
            if not self._overlay_mode:
                self._apply_window_icon()
            self.root.attributes("-topmost", bool(self.cfg.get("always_on_top", True)))
            self.root.attributes("-alpha", float(self.cfg.get("opacity", 0.95)))
            if was_visible:
                self.root.deiconify()
                self.root.update_idletasks()
                if cur_pos is not None:
                    w = self._compute_window_width()
                    h = self.root.winfo_reqheight()
                    self.root.geometry(f"{w}x{h}+{cur_pos[0]}+{cur_pos[1]}")
                else:
                    self._position_window()
                self._apply_native_chrome()
                self.root.lift()
                self.root.focus_force()
        finally:
            self._suppress_configure_save = False

    def toggle_sound(self) -> None:
        new_val = not bool(self.cfg.get("notify_sound", True))
        self.cfg["notify_sound"] = new_val
        if hasattr(self, "sound_var"):
            self.sound_var.set(new_val)
        save_config(self.cfg)
        write_overlay_presence(os.getpid(), new_val, self._claude_status_dir)

    def _apply_calibration(self) -> None:
        data = self.db.query_dual_window_usage(reset_anchors=self.cfg.get("reset_anchors"))
        providers = data["providers"]
        limits = self.cfg.setdefault("limits", copy.deepcopy(DEFAULT_LIMITS))
        calibrated = self.cfg.setdefault("calibrated", {})

        updated_any = False
        need_activity = False

        for key, win_map in self._cal_vars.items():
            st = providers[key]
            is_used_input = key == "claude_code"
            for win, field in (("5h", "w_5h"), ("7d", "w_7d")):
                raw = win_map[win].get().strip().rstrip("%")
                if not raw:
                    continue
                try:
                    val = float(raw)
                except ValueError:
                    self.cal_hint_lbl.configure(text="Enter valid % numbers", text_color=ACCENT_WARN)
                    return
                if is_used_input:
                    if val < 1.0 or val > 100.0:
                        self.cal_hint_lbl.configure(text="Claude % used must be 1–100", text_color=ACCENT_WARN)
                        return
                    used_pct = val
                else:
                    if val < 0.0 or val > 99.0:
                        self.cal_hint_lbl.configure(text="AG % left must be 0–99", text_color=ACCENT_WARN)
                        return
                    used_pct = 100.0 - val
                cur_w = float(st[field])
                if cur_w <= 0.0:
                    need_activity = True
                    continue
                limits.setdefault(key, {})[win] = int(round(cur_w / (used_pct / 100.0)))
                calibrated[key] = True
                updated_any = True

        if updated_any:
            save_config(self.cfg)
            self.cal_hint_lbl.configure(
                text="Calibrated!" if not need_activity else "Updated (empty window skipped)",
                text_color=ACCENT_CODEX,
            )
            self.refresh_view()
        elif need_activity:
            self.cal_hint_lbl.configure(text="Need recent activity in that window", text_color=ACCENT_WARN)
        else:
            self.cal_hint_lbl.configure(text="Type a % value first", text_color=FG_MUTED)

    def _reset_calibration(self) -> None:
        self.cfg["limits"] = copy.deepcopy(DEFAULT_LIMITS)
        self.cfg["calibrated"] = {
            "claude_code": False,
            "antigravity_gemini": False,
            "antigravity_partner": False,
        }
        for win_map in self._cal_vars.values():
            win_map["5h"].set("")
            win_map["7d"].set("")
        save_config(self.cfg)
        self.cal_hint_lbl.configure(text="Reset to default estimates", text_color=FG_MUTED)
        self.refresh_view()

    def _redraw_canvas(self, canvas: tk.Canvas) -> None:
        state = self._bar_state.get(canvas)
        if state is None:
            return
        pct, color, tick_pct = state
        w = canvas.winfo_width()
        h = canvas.winfo_height()
        if w <= 1 or h <= 1:
            return
        canvas.delete("all")
        y0 = 1
        y1 = max(2, h - 1)
        canvas.create_rectangle(0, y0, w, y1, fill=BG_BAR_TRACK, outline="")
        fill_w = max(0, min(w, int(round((pct / 100.0) * w))))
        if fill_w > 0:
            canvas.create_rectangle(0, y0, fill_w, y1, fill=color, outline="")
        if tick_pct is not None and w >= 4:
            tick_x = max(1, min(w - 3, int(round((tick_pct / 100.0) * w)) - 1))
            canvas.create_rectangle(tick_x - 1, y0, tick_x, y1, fill=BG_MAIN, outline="")
            canvas.create_rectangle(tick_x + 2, y0, tick_x + 3, y1, fill=BG_MAIN, outline="")
            canvas.create_rectangle(tick_x, 0, tick_x + 2, h, fill=FG_TEXT, outline="")

    def _set_bar(
        self,
        canvas: tk.Canvas,
        rem_pct: float,
        default_color: str,
        tick_pct: float | None = None,
        override_color: str | None = None,
    ) -> None:
        clamped = max(0.0, min(100.0, float(rem_pct)))
        if override_color is not None:
            color = override_color
        elif clamped <= 15.0:
            color = ACCENT_DANGER
        elif clamped <= 35.0:
            color = ACCENT_WARN
        else:
            color = default_color
        tick_clamped = None if tick_pct is None else max(0.0, min(100.0, float(tick_pct)))
        self._bar_state[canvas] = (clamped, color, tick_clamped)
        self._redraw_canvas(canvas)

    def refresh_view(self) -> None:
        """Query SQLite 5h & 7d usage and update all 4 cards + tray tooltip."""
        self.root.update_idletasks()
        data = self.db.query_dual_window_usage(reset_anchors=self.cfg.get("reset_anchors"))
        now_ts = data["now_ts"]
        providers = data["providers"]
        rate_limits = data.get("rate_limits") or {}
        limits = self.cfg.get("limits") or DEFAULT_LIMITS
        calibrated = self.cfg.get("calibrated") or {}

        tip_parts: dict[str, str] = {}
        advice_pools: dict[str, dict[str, Any]] = {}

        ag_short = "AG Gemini" if self._show_ag_partner else "Antigravity"
        ag_label = "Antigravity (Gemini)" if self._show_ag_partner else "Antigravity"
        for key, short_name, full_label in (
            ("claude_code", "Claude", "Claude Code"),
            ("antigravity_gemini", ag_short, ag_label),
            ("antigravity_partner", "AG Partner", "Antigravity (Partner)"),
        ):
            st = providers[key]
            card = self._cards[key]
            lim = limits.get(key) or DEFAULT_LIMITS[key]
            res = resolve_pool_remaining(
                key,
                st,
                lim,
                rate_limits,
                now_ts,
                calibrated=bool(calibrated.get(key)),
            )
            rem_5h = res["rem_5h"]
            rem_7d = res["rem_7d"]
            resets_5h_at = res["resets_5h_at"]
            resets_7d_at = res["resets_7d_at"]

            week_left_pct = compute_week_left_pct(resets_7d_at, now_ts)
            self._set_bar(card["bar_5h"], rem_5h, card["accent"])
            self._set_bar(card["bar_7d"], rem_7d, card["accent"], tick_pct=week_left_pct)

            if resets_5h_at is not None and (rem_5h < 100.0 or st["w_5h"] > 0.0):
                rst_5h = fmt_countdown(int(resets_5h_at), now_ts)
                card["val_5h"].configure(text=f"{rem_5h:.0f}% · {rst_5h}")
            else:
                card["val_5h"].configure(text=f"{rem_5h:.0f}%")

            if resets_7d_at is not None and (rem_7d < 100.0 or st["w_7d"] > 0.0):
                rst_7d = fmt_countdown(int(resets_7d_at), now_ts)
                card["val_7d"].configure(text=f"{rem_7d:.0f}% · {rst_7d}")
            else:
                card["val_7d"].configure(text=f"{rem_7d:.0f}%")

            if key != "antigravity_partner" or self._show_ag_partner:
                tip_parts[key] = f"{short_name.replace(' ', '-')} {rem_5h:.0f}%/{rem_7d:.0f}%"
                advice_pools[key] = {
                    "label": full_label,
                    "short": short_name,
                    "rem_5h": rem_5h,
                    "rem_7d": rem_7d,
                    "resets_5h_at": resets_5h_at,
                    "resets_7d_at": resets_7d_at,
                }

        # Codex (official live server percentages -> % remaining)
        cc = self._cards["codex"]
        rl = data.get("codex_rate_limits")
        if rl:
            p_used = 0.0 if rl["primary_expired"] else float(rl["primary_used_pct"] or 0.0)
            p_rem = max(0.0, min(100.0, 100.0 - p_used))
            if rl["primary_expired"]:
                cc["val_5h"].configure(text="100%")
            else:
                p_rst = fmt_countdown(rl["primary_resets_at"], now_ts)
                cc["val_5h"].configure(text=f"{p_rem:.0f}% · {p_rst}")
            self._set_bar(cc["bar_5h"], p_rem, ACCENT_CODEX)

            s_used = 0.0 if rl["secondary_expired"] else float(rl["secondary_used_pct"] or 0.0)
            s_rem = max(0.0, min(100.0, 100.0 - s_used))
            if rl["secondary_expired"]:
                cc["val_7d"].configure(text="100%")
                codex_week_left = None
            else:
                s_rst = fmt_countdown(rl["secondary_resets_at"], now_ts)
                cc["val_7d"].configure(text=f"{s_rem:.0f}% · {s_rst}")
                codex_week_left = compute_week_left_pct(rl["secondary_resets_at"], now_ts)
            self._set_bar(cc["bar_7d"], s_rem, ACCENT_CODEX, tick_pct=codex_week_left)
            codex_tip = f"Codex {p_rem:.0f}%/{s_rem:.0f}%"
            codex_r5 = None if rl["primary_expired"] else rl["primary_resets_at"]
            codex_r7 = None if rl["secondary_expired"] else rl["secondary_resets_at"]
        else:
            cc["val_5h"].configure(text="100%")
            cc["val_7d"].configure(text="100%")
            self._set_bar(cc["bar_5h"], 100.0, ACCENT_CODEX)
            self._set_bar(cc["bar_7d"], 100.0, ACCENT_CODEX, tick_pct=None)
            codex_tip = "Codex 100%/100%"
            p_rem, s_rem = 100.0, 100.0
            codex_r5, codex_r7 = None, None

        advice_pools["codex"] = {
            "label": "Codex",
            "short": "Codex",
            "rem_5h": p_rem,
            "rem_7d": s_rem,
            "resets_5h_at": codex_r5,
            "resets_7d_at": codex_r7,
        }
        if self._queue_service:
            from queue_service import worker_pools

            self._queue_pools = worker_pools(advice_pools, rl)
        tank = compute_daily_tank(
            advice_pools,
            now_ts=now_ts,
            weights=self.cfg.get("daily_tank_weights") or DEFAULT_DAILY_TANK_WEIGHTS,
        )
        tank_styles = {
            "surplus": (ACCENT_ADVISOR, "#1E3A54"),
            "healthy": (ACCENT_CODEX, "#233544"),
            "low": (ACCENT_WARN, "#3E321B"),
            "on_pace": (ACCENT_CODEX, "#233544"),
            "slow_down": (ACCENT_DANGER, "#4A232A"),
        }
        val_color, border_color = tank_styles.get(
            tank["status"],
            (ACCENT_CODEX, "#233544"),
        )
        self.tank_border.configure(border_color=border_color)
        self.tank_val_lbl.configure(text=tank["pct_text"], fg=val_color)
        self.tank_week_lbl.configure(text=f"Wk {tank['used_pct']:.0f}% · {tank['pace_pct']:.0f}% pace")

        advice = compute_advice(advice_pools, now_ts=now_ts, preferred="claude_code")
        self.adv_first_lbl.configure(text=advice["spend_first"])
        self.adv_split_lbl.configure(text=advice["split_line"])

        self._update_status_dot()

        ordered_tips = [tip_parts["claude_code"], codex_tip, tip_parts["antigravity_gemini"]]
        if self._show_ag_partner and "antigravity_partner" in tip_parts:
            ordered_tips.append(tip_parts["antigravity_partner"])
        self._base_tray_tip = "AI Left (5h/7d): " + " | ".join(ordered_tips)
        self._update_tray_tooltip()

        if self._visible:
            self._reposition_if_docked()

    def _update_tray_tooltip(self) -> None:
        if not self.tray or not self._base_tray_tip:
            return
        prefix = self._claude_summary.get("tooltip_prefix", "")
        self.tray.update_tooltip(f"{prefix}{self._base_tray_tip}")

    def _schedule_claude_status_poll(self) -> None:
        if self._quitting:
            return
        self._status_poll_after_id = self.root.after(600, self._claude_status_tick)

    def _claude_status_tick(self) -> None:
        if self._quitting:
            return
        self._poll_claude_status(initial=False)
        if self._queue_service:
            self._announce_queue_events()
        self._schedule_claude_status_poll()

    def _announce_queue_events(self) -> None:
        """Turn queue starts, outcomes and blocks into Windows notifications."""
        events = self._queue_service.events
        while not events.empty():
            kind, title, message = events.get()
            if self.tray:
                self.tray.notify(title, message, error=kind in ("failed", "blocked"))
            if kind != "started" and self.cfg.get("notify_sound", True):
                play_notification_sound("done" if kind == "done" else "needs_input")

    def _poll_claude_status(self, initial: bool = False) -> None:
        now_ts = time.time()
        done_ttl_sec = max(60, int(self.cfg.get("notify_done_minutes", 1)) * 60)
        sessions = read_claude_sessions(
            self._claude_status_dir,
            now_ts=now_ts,
            done_ttl_sec=float("inf") if initial and self._queue_service else done_ttl_sec,
        )
        if self._queue_service:
            stops = {(s["provider"], s["session_id"], s["updated_at_ms"])
                     for s in sessions if s["status"] == "done" and s["event"] == "Stop"}
            if stops - self._chat_stops and self._queue_service.queue.observe_completions(sessions):
                if not initial:
                    self.trigger_sync()
            self._chat_stops = stops
            if initial:
                # Recover a retained Stop from downtime without reviving expired alerts.
                sessions = [s for s in sessions if s["status"] == "working"
                            or s["updated_at_ms"] >= (now_ts - (done_ttl_sec if s["status"] == "done" else 30 * 60)) * 1000]
            self._chat_sessions = sessions

        auto_dismiss_focus = bool(self.cfg.get("notify_auto_dismiss_on_focus", False))
        fg_info = get_foreground_window_info() if auto_dismiss_focus else None
        fg_key = self._build_fg_key(fg_info)
        fg_changed = fg_key is not None and fg_key != self._last_fg_key
        self._last_fg_key = fg_key

        sound_to_play: str | None = None
        sound_provider: str = "claude_code"
        sound_ts: int = 0
        for s in sessions:
            sid = s["session_id"]
            status = s["status"]
            ts_ms = int(s["updated_at_ms"])
            prov = s.get("provider", "claude_code")
            if status in ("done", "needs_input"):
                prev_ts = self._seen_claude_sound_ts.get(sid, 0)
                if ts_ms > prev_ts:
                    self._seen_claude_sound_ts[sid] = ts_ms
                    if not initial:
                        if status == "needs_input" and self.cfg.get("notify_on_needs_input", True):
                            if sound_to_play != "needs_input" or ts_ms >= sound_ts:
                                sound_to_play = "needs_input"
                                sound_provider = prov
                                sound_ts = ts_ms
                        elif status == "done" and sound_to_play != "needs_input":
                            if sound_to_play is None or ts_ms >= sound_ts:
                                sound_to_play = "done"
                                sound_provider = prov
                                sound_ts = ts_ms

        if sound_to_play and self.cfg.get("notify_sound", True):
            play_notification_sound(sound_to_play, provider=sound_provider)

        if auto_dismiss_focus and not initial and fg_info:
            active_alerts = [
                s
                for s in sessions
                if s["status"] in ("done", "needs_input")
                and int(self._claude_dismissed.get(s["session_id"], 0)) < int(s["updated_at_ms"])
            ]
            if active_alerts:
                to_dismiss = find_alerts_dismissed_by_focus(
                    active_alerts,
                    fg_info,
                    get_last_input_epoch_ms(),
                    fg_changed,
                )
                if to_dismiss:
                    for s in to_dismiss:
                        sid = s["session_id"]
                        prev = int(self._claude_dismissed.get(sid, 0))
                        self._claude_dismissed[sid] = max(prev, int(s["updated_at_ms"]))
                    save_dismissed(self._dismissed_path, self._claude_dismissed)

        full_summary = summarize_provider_alerts(sessions, self._claude_dismissed, now_ts=now_ts)
        overall = full_summary["overall"]
        by_provider = full_summary["by_provider"]
        sig = (
            overall["state"],
            overall["collapsed_text"],
            self._collapsed,
            tuple(
                (
                    p_key,
                    by_provider[p_key]["state"],
                    len(by_provider[p_key]["working"]),
                    tuple(
                        (
                            s["session_id"],
                            s["status"],
                            s["project"],
                            s.get("title", ""),
                            s.get("source", ""),
                            s["message"],
                            fmt_alert_age(s["updated_at_ms"], now_ts),
                        )
                        for s in by_provider[p_key]["alerts"][:5]
                    ),
                    len(by_provider[p_key]["alerts"]),
                )
                for p_key in PROVIDER_ORDER
            ),
        )
        if sig != self._last_claude_render_sig:
            self._last_claude_render_sig = sig
            self._claude_summary = overall
            self._provider_summaries = by_provider
            self._render_claude_status(now_ts)
            self._update_tray_tooltip()
            if self._visible:
                self._reposition_if_docked()

    def _on_claude_pill_click(self) -> None:
        self._on_provider_pill_click("claude_code")

    def _focus_and_dismiss_session(self, session: dict[str, Any]) -> bool:
        sid = str(session.get("session_id") or "")
        ts_ms = int(session.get("updated_at_ms") or 0)
        if sid:
            self._dismiss_claude_session(sid, ts_ms)
        try:
            self.root.update_idletasks()
        except tk.TclError:
            pass
        return focus_session_window(session)

    def _on_alert_row_click(self, session: dict[str, Any]) -> str:
        self._focus_and_dismiss_session(session)
        return "break"

    def _on_collapsed_alert_click(self) -> str:
        alerts = self._claude_summary.get("alerts") or []
        if alerts:
            self._focus_and_dismiss_session(dict(alerts[0]))
        return "break"

    def _on_provider_pill_click(self, provider_key: str) -> None:
        prov_sum = self._provider_summaries.get(provider_key) or {}
        if prov_sum.get("state") in ("done", "needs_input"):
            alerts = prov_sum.get("alerts") or []
            if alerts:
                self._focus_and_dismiss_session(dict(alerts[0]))
            else:
                self._dismiss_provider_alerts(provider_key)

    def _dismiss_claude_session(self, session_id: str, updated_at_ms: int) -> None:
        prev = int(self._claude_dismissed.get(session_id, 0))
        self._claude_dismissed[session_id] = max(prev, int(updated_at_ms))
        save_dismissed(self._dismissed_path, self._claude_dismissed)
        self._last_claude_render_sig = None
        self._poll_claude_status(initial=True)

    def _dismiss_provider_alerts(self, provider_key: str) -> None:
        prov_sum = self._provider_summaries.get(provider_key) or {}
        alerts = prov_sum.get("alerts") or []
        if not alerts:
            return
        for s in alerts:
            sid = s["session_id"]
            prev = int(self._claude_dismissed.get(sid, 0))
            self._claude_dismissed[sid] = max(prev, int(s["updated_at_ms"]))
        save_dismissed(self._dismissed_path, self._claude_dismissed)
        self._last_claude_render_sig = None
        self._poll_claude_status(initial=True)

    def _dismiss_all_claude_alerts(self) -> None:
        alerts = self._claude_summary.get("alerts") or []
        if not alerts:
            return
        for s in alerts:
            sid = s["session_id"]
            prev = int(self._claude_dismissed.get(sid, 0))
            self._claude_dismissed[sid] = max(prev, int(s["updated_at_ms"]))
        save_dismissed(self._dismissed_path, self._claude_dismissed)
        self._last_claude_render_sig = None
        self._poll_claude_status(initial=True)

    def _render_claude_status(self, now_ts: float | None = None) -> None:
        overall = self._claude_summary
        overall_state = overall["state"]
        overall_alerts = overall["alerts"]

        if overall_state == "needs_input":
            self.root.configure(bg=ACCENT_WARN)
        elif overall_state == "done":
            self.root.configure(bg=ACCENT_CODEX)
        else:
            self.root.configure(bg=BG_OUTER)

        for p_key in PROVIDER_ORDER:
            card = self._cards.get(p_key)
            if not card:
                continue
            summary = self._provider_summaries.get(p_key) or summarize_claude_alerts([], {})
            state = summary["state"]
            alerts = summary["alerts"]
            pill = card["status_pill"]
            alerts_frame = card["alerts_frame"]

            if state == "needs_input":
                card["stripe"].configure(fg_color=ACCENT_WARN)
            elif state == "done":
                card["stripe"].configure(fg_color=ACCENT_CODEX)
            else:
                card["stripe"].configure(fg_color=card["accent"])

            pill_text = summary["card_pill_text"]
            pill_state = summary["card_pill_state"]
            if pill_state == "needs_input":
                pill.configure(text=pill_text, fg=ACCENT_WARN, bg=BG_INPUT_PILL, cursor="hand2")
                pill.pack(side="right")
            elif pill_state == "done":
                pill.configure(text=pill_text, fg=ACCENT_CODEX, bg=BG_DONE_PILL, cursor="hand2")
                pill.pack(side="right")
            elif pill_state == "working":
                pill.configure(text=pill_text, fg=card["accent"], bg=BG_PILL, cursor="hand2" if alerts else "")
                pill.pack(side="right")
            else:
                pill.pack_forget()

            for child in alerts_frame.winfo_children():
                child.destroy()

            if alerts:
                alerts_frame.pack(fill="x", pady=(6, 0))
                for s in alerts[:4]:
                    is_input = s["status"] == "needs_input"
                    row_bg = BG_INPUT_PILL if is_input else BG_DONE_PILL
                    row_fg = ACCENT_WARN if is_input else ACCENT_CODEX
                    badge = "!" if is_input else "✓"
                    detail = s["message"] if (is_input and s["message"]) else fmt_alert_age(s["updated_at_ms"], now_ts)
                    src = str(s.get("source") or "").strip()
                    proj_label = f"{s['project']} ({src})" if src else str(s["project"])
                    row_text = f"{proj_label} · {detail}"
                    chat_title = str(s.get("title") or "").strip()
                    if is_distinct_chat_title(chat_title, str(s.get("project") or "")):
                        row_text = f"{row_text}\n{truncate_title(chat_title, 42)}"

                    row = tk.Frame(alerts_frame, bg=row_bg, cursor="hand2")
                    row.pack(fill="x", pady=(0, 3))

                    badge_lbl = tk.Label(row, text=badge, font=(FONT_FAMILY, 8, "bold"), fg=row_fg, bg=row_bg, padx=6, pady=2, cursor="hand2")
                    badge_lbl.pack(side="left")

                    text_lbl = tk.Label(
                        row,
                        text=row_text,
                        font=(FONT_FAMILY, 8),
                        fg=FG_TEXT,
                        bg=row_bg,
                        anchor="w",
                        justify="left",
                        cursor="hand2",
                    )
                    text_lbl.pack(side="left", fill="x", expand=True, pady=2)

                    close_lbl = tk.Label(row, text="✕", font=(FONT_FAMILY, 7, "bold"), fg=FG_MUTED, bg=row_bg, padx=6, pady=2, cursor="hand2")
                    close_lbl.pack(side="right")

                    sid = s["session_id"]
                    ts_ms = int(s["updated_at_ms"])
                    session_snapshot = dict(s)
                    for w in (row, badge_lbl, text_lbl):
                        w.bind("<Button-1>", lambda _e, sess=session_snapshot: self._on_alert_row_click(sess))
                    close_lbl.bind("<Button-1>", lambda _e, s_id=sid, t_ms=ts_ms: self._dismiss_claude_session(s_id, t_ms))

                if len(alerts) > 4:
                    tk.Label(
                        alerts_frame,
                        text=f"+{len(alerts) - 4} more",
                        font=(FONT_FAMILY, 7),
                        fg=FG_DIM,
                        bg=BG_CARD,
                        anchor="w",
                    ).pack(fill="x")
            else:
                alerts_frame.pack_forget()

        if self._collapsed and overall_alerts:
            is_input = overall_state == "needs_input"
            bar_bg = BG_INPUT_PILL if is_input else BG_DONE_PILL
            bar_fg = ACCENT_WARN if is_input else ACCENT_CODEX
            self.collapsed_alert_bar.configure(bg=bar_bg)
            self.collapsed_alert_lbl.configure(text=overall["collapsed_text"], fg=bar_fg, bg=bar_bg)
            self.collapsed_alert_close.configure(bg=bar_bg)
            self.collapsed_alert_bar.pack(fill="x", padx=12, pady=(0, 8), after=self.header)
        else:
            self.collapsed_alert_bar.pack_forget()

    def _update_status_dot(self) -> None:
        if self._sync_in_progress:
            self.status_dot.configure(fg=ACCENT_AG_GEMINI)
        elif self._last_errors:
            self.status_dot.configure(fg=ACCENT_WARN)
        else:
            self.status_dot.configure(fg=ACCENT_CODEX)

    def _show_queue(self) -> None:
        from queue_window import QueueWindow

        if self._queue_window is None or not self._queue_window.winfo_exists():
            self._queue_window = QueueWindow(
                self.root, self._queue_service.queue, lambda: {} if self._last_errors else self._queue_pools,
                on_change=self.trigger_sync, get_sessions=lambda: self._chat_sessions,
                get_error=lambda: self._last_errors[0] if self._last_errors else self._queue_error,
            )
        self._queue_window.deiconify()
        self._queue_window.lift()
        self._queue_window.focus_set()

    def _queue_tick(self) -> None:
        if self._quitting:
            return
        self.root.after(30000, self._queue_tick)
        if self._queue_service.needs_sync():
            self.trigger_sync()

    def trigger_sync(self) -> None:
        """Run incremental log sync on a background thread."""
        if self._sync_in_progress or self._quitting:
            return
        self._sync_in_progress = True
        # A sync begun mid-run may miss the worker's final usage.
        self._can_dispatch = self._queue_service and not self._queue_service.busy()
        self._update_status_dot()

        def worker() -> None:
            try:
                res = sync_all(self.db, self.cfg)
            except Exception as exc:
                res = {"errors": [str(exc)], "synced_at": int(time.time())}
            if not self._quitting:
                try:
                    self.root.after(0, lambda: self._on_sync_done(res))
                except (RuntimeError, tk.TclError):
                    pass

        threading.Thread(target=worker, name="SyncWorker", daemon=True).start()

    def _on_sync_done(self, res: dict[str, Any]) -> None:
        if self._quitting:
            return
        self._sync_in_progress = False
        self._last_synced_at = res.get("synced_at", int(time.time()))
        self._last_errors = res.get("errors") or []
        self.refresh_view()
        if not self._queue_service:
            return
        try:
            if self._can_dispatch and not self._last_errors:
                self._queue_service.dispatch(self._queue_pools)
            self._queue_service.report_blocked(
                self._queue_pools, self._last_errors[0] if self._last_errors else "")
            self._queue_error = ""
        except Exception as exc:  # pythonw has no console, so an uncaught error would vanish.
            error = f"{type(exc).__name__}: {exc}"
            if error != self._queue_error:
                self._queue_service.events.put(("failed", "The task queue hit an error", error))
            self._queue_error = error

    def _schedule_auto_sync(self) -> None:
        if self._quitting:
            return
        ms = max(5, int(self.cfg.get("refresh_seconds", 300))) * 1000
        self._auto_sync_after_id = self.root.after(ms, self._auto_sync_tick)

    def _auto_sync_tick(self) -> None:
        if self._quitting:
            return
        self.trigger_sync()
        self._schedule_auto_sync()

    def _window_frame_chrome_pad(self) -> tuple[int, int]:
        if self._overlay_mode:
            return 0, 0
        try:
            rx = self.root.winfo_rootx()
            wx = self.root.winfo_x()
            ry = self.root.winfo_rooty()
            wy = self.root.winfo_y()
            left_pad = max(0, rx - wx)
            top_pad = max(0, ry - wy)
            if top_pad > 0 or left_pad > 0:
                return left_pad * 2, top_pad + left_pad
        except tk.TclError:
            pass
        factor = self._dpi_factor()
        return int(round(16 * factor)), int(round(40 * factor))

    def _position_window(self) -> None:
        self._suppress_configure_save = True
        try:
            self.root.update_idletasks()
            w = self._compute_window_width()
            h = self.root.winfo_reqheight()
            pad_w, pad_h = self._window_frame_chrome_pad()
            pos = self.cfg.get("window_pos")
            if isinstance(pos, list) and len(pos) == 2:
                x, y = int(pos[0]), int(pos[1])
                left, top, right, bottom = get_work_area()
                x = max(left, min(x, right - w - pad_w))
                y = max(top, min(y, bottom - h - pad_h))
            else:
                _, _, right, bottom = get_work_area()
                x = right - w - pad_w - 12
                y = bottom - h - pad_h - 12
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        finally:
            self._suppress_configure_save = False

    def _reposition_if_docked(self) -> None:
        if not self._is_window_shown():
            return
        self._suppress_configure_save = True
        try:
            self.root.update_idletasks()
            w = self._compute_window_width()
            h = self.root.winfo_reqheight()
            if self.cfg.get("window_pos") is None:
                _, _, right, bottom = get_work_area()
                pad_w, pad_h = self._window_frame_chrome_pad()
                x = right - w - pad_w - 12
                y = bottom - h - pad_h - 12
                self.root.geometry(f"{w}x{h}+{x}+{y}")
            elif not self._overlay_mode:
                left, _t, right, _b = get_work_area()
                x = max(left, min(self.root.winfo_x(), right - w - self._window_frame_chrome_pad()[0]))
                self.root.geometry(f"{w}x{h}+{x}+{self.root.winfo_y()}")
            else:
                x = self.root.winfo_x()
                y = self.root.winfo_y()
                self.root.geometry(f"{w}x{h}+{x}+{y}")
        finally:
            self._suppress_configure_save = False

    def _on_root_configure(self, event: tk.Event) -> None:
        if (
            self._overlay_mode
            or event.widget is not self.root
            or self._suppress_configure_save
            or not self._is_window_shown()
            or self._drag_origin is not None
            or self._quitting
        ):
            return
        if self._configure_save_after_id is not None:
            try:
                self.root.after_cancel(self._configure_save_after_id)
            except tk.TclError:
                pass
        try:
            self._configure_save_after_id = self.root.after(350, self._flush_window_pos)
        except tk.TclError:
            self._configure_save_after_id = None

    def _flush_window_pos(self) -> None:
        self._configure_save_after_id = None
        if self._overlay_mode or self._quitting or not self._is_window_shown():
            return
        try:
            pos = [self.root.winfo_x(), self.root.winfo_y()]
        except tk.TclError:
            return
        if self.cfg.get("window_pos") != pos:
            self.cfg["window_pos"] = pos
            save_config(self.cfg)

    def _snap_to_corner(self, _event: Any = None) -> None:
        self.cfg["window_pos"] = None
        save_config(self.cfg)
        self._position_window()

    def _on_drag_start(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _on_drag_move(self, event: tk.Event) -> None:
        if self._drag_origin is None:
            return
        x = event.x_root - self._drag_origin[0]
        y = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{x}+{y}")

    def _on_drag_end(self, _event: tk.Event) -> None:
        if self._drag_origin is not None:
            self.cfg["window_pos"] = [self.root.winfo_x(), self.root.winfo_y()]
            save_config(self.cfg)
            self._drag_origin = None

    def show_overlay(self) -> None:
        try:
            was_iconic = self.root.state() == "iconic"
        except tk.TclError:
            was_iconic = False
        self._visible = True
        self.root.deiconify()
        if not (was_iconic and not self._overlay_mode):
            self._position_window()
        self.refresh_view()
        self._apply_native_chrome()
        self.root.lift()
        self.root.focus_force()

    def hide_overlay(self) -> None:
        self._visible = False
        self.root.withdraw()

    def toggle_overlay(self) -> None:
        if self._is_window_shown():
            self.hide_overlay()
        else:
            self.show_overlay()

    def toggle_topmost(self) -> None:
        cur = bool(self.cfg.get("always_on_top", True))
        self.cfg["always_on_top"] = not cur
        self.root.attributes("-topmost", not cur)
        self._update_topmost_btn_style()
        save_config(self.cfg)

    def _set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = collapsed
        self.cfg["collapsed"] = self._collapsed
        save_config(self.cfg)
        if self._collapsed:
            self.body_frame.pack_forget()
            self.header.pack_configure(pady=(8, 8))
        else:
            self.body_frame.pack(fill="x")
            self.header.pack_configure(pady=(10, 8))
        self._update_collapse_btn_style()
        if hasattr(self, "collapsed_alert_bar"):
            self._last_claude_render_sig = None
            self._render_claude_status()

    def toggle_collapse(self) -> None:
        self._set_collapsed(not self._collapsed)
        self._reposition_if_docked()

    def _apply_ag_partner_visibility(self) -> None:
        ag_card = self._cards.get("antigravity_gemini")
        if ag_card and "title_lbl" in ag_card:
            ag_card["title_lbl"].configure(
                text="Antigravity (Gemini)" if self._show_ag_partner else "Antigravity"
            )
        partner_card = self._cards.get("antigravity_partner")
        if partner_card:
            if self._show_ag_partner:
                partner_card["outer"].pack(fill="x", pady=(0, 7))
            else:
                partner_card["outer"].pack_forget()

    def toggle_antigravity_partner(self) -> None:
        self._show_ag_partner = not self._show_ag_partner
        self.cfg["show_antigravity_partner"] = self._show_ag_partner
        if hasattr(self, "ag_partner_var"):
            self.ag_partner_var.set(self._show_ag_partner)
        save_config(self.cfg)
        self._apply_ag_partner_visibility()
        self.refresh_view()
        self._reposition_if_docked()

    def toggle_advisor(self) -> None:
        self._advisor_open = not self._advisor_open
        self.cfg["show_advisor"] = self._advisor_open
        save_config(self.cfg)
        if self._advisor_open:
            if self._collapsed:
                self._set_collapsed(False)
            if self._settings_open:
                self.advisor_frame.pack(fill="x", padx=12, pady=(0, 10))
            else:
                self.advisor_frame.pack(fill="x", padx=12, pady=(0, 10))
        else:
            self.advisor_frame.pack_forget()
        self.advisor_var.set(self._advisor_open)
        self._reposition_if_docked()

    def toggle_settings(self) -> None:
        self._settings_open = not self._settings_open
        if self._settings_open:
            if self._collapsed:
                self._set_collapsed(False)
            self.startup_var.set(is_startup_enabled())
            if hasattr(self, "auto_dismiss_focus_var"):
                self.auto_dismiss_focus_var.set(bool(self.cfg.get("notify_auto_dismiss_on_focus", False)))
            self.cal_hint_lbl.configure(text="")
            self.settings_frame.pack(side="right", anchor="n", padx=(0, 12), pady=(0, 10), before=self.main_col)
            self.btn_settings.configure(fg=ACCENT_AG_GEMINI)
        else:
            self.settings_frame.pack_forget()
            self.btn_settings.configure(fg=FG_MUTED)
        self._reposition_if_docked()

    def toggle_startup(self) -> None:
        new_state = not is_startup_enabled()
        set_startup_enabled(new_state)
        if hasattr(self, "startup_var"):
            self.startup_var.set(new_state)

    def open_data_folder(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(DATA_DIR))

    def _start_tray(self) -> None:
        self.tray = Win32TrayIcon(
            on_toggle=lambda: self.root.after(0, self.toggle_overlay),
            on_show=lambda: self.root.after(0, self.show_overlay),
            on_refresh=lambda: self.root.after(0, self.trigger_sync),
            on_toggle_topmost=lambda: self.root.after(0, self.toggle_topmost),
            on_toggle_startup=lambda: self.root.after(0, self.toggle_startup),
            on_open_data=lambda: self.root.after(0, self.open_data_folder),
            on_quit=lambda: self.root.after(0, self.quit_app),
            on_restart=lambda: self.root.after(0, self.restart_app),
            is_visible_cb=self._is_window_shown,
            is_topmost_cb=lambda: bool(self.cfg.get("always_on_top", True)),
            is_startup_cb=is_startup_enabled,
            on_toggle_advisor=lambda: self.root.after(0, self.toggle_advisor),
            is_advisor_cb=lambda: self._advisor_open,
            on_toggle_sound=lambda: self.root.after(0, self.toggle_sound),
            is_sound_cb=lambda: bool(self.cfg.get("notify_sound", True)),
            on_toggle_overlay_mode=lambda: self.root.after(0, self.toggle_overlay_mode),
            is_overlay_mode_cb=lambda: self._overlay_mode,
        )
        self.tray.start()

    def restart_app(self) -> None:
        # main() launches the new instance once this one releases its mutex.
        self.restart_requested = True
        self.quit_app()

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self._queue_service:
            self._queue_service.shutdown()
        for job_id in (self._status_poll_after_id, self._auto_sync_after_id, self._configure_save_after_id):
            if job_id is not None:
                try:
                    self.root.after_cancel(job_id)
                except tk.TclError:
                    pass
        write_overlay_presence(None, bool(self.cfg.get("notify_sound", True)), self._claude_status_dir)
        if self.tray:
            self.tray.stop()
        if hasattr(self, "_cal_vars"):
            self._cal_vars.clear()
        for attr in ("opacity_var", "startup_var", "sound_var", "auto_dismiss_focus_var", "advisor_var"):
            if hasattr(self, attr):
                setattr(self, attr, None)
        self.root.quit()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
