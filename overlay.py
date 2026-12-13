"""Minimal dark frameless Windows taskbar HUD overlay showing 5h & 7d usage percentages."""

from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
import datetime
import os
import threading
import time
import tkinter as tk
from typing import Any

from advisor import compute_advice, compute_daily_tank
from config import (
    DATA_DIR,
    DEFAULT_DAILY_TANK_WEIGHTS,
    DEFAULT_LIMITS,
    is_startup_enabled,
    save_config,
    set_startup_enabled,
)
from db import UsageDB
from parsers import sync_all
from tray import Win32TrayIcon

# Theme palette
BG_OUTER = "#262C38"
BG_MAIN = "#0F1117"
BG_CARD = "#161A22"
BG_TANK = "#121826"
BG_TANK_TRACK = "#1E293B"
BORDER_TANK_DEFAULT = "#263347"
FG_TANK_KICKER = "#7D8FA8"
BG_PILL = "#1E2430"
BG_PILL_ACTIVE = "#2B3344"
BG_BAR_TRACK = "#232936"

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
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2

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


class UsageOverlayApp:
    """Taskbar-toggled dark HUD overlay showing 5h & 7d usage percentages."""

    def __init__(self, db: UsageDB, cfg: dict[str, Any], start_minimized: bool = False) -> None:
        self.db = db
        self.cfg = cfg
        self.start_minimized = start_minimized

        self.root = tk.Tk()
        self.root.title("AI Usage Tracker")
        self.root.overrideredirect(True)
        self.root.configure(bg=BG_OUTER)
        self.root.attributes("-topmost", bool(cfg.get("always_on_top", True)))
        self.root.attributes("-alpha", float(cfg.get("opacity", 0.95)))

        self._visible = not start_minimized
        self._collapsed = bool(cfg.get("collapsed", False))
        self._advisor_open = bool(cfg.get("show_advisor", False))
        self._settings_open = False
        self._sync_in_progress = False
        self._last_synced_at: int | None = None
        self._last_errors: list[str] = []
        self._drag_origin: tuple[int, int] | None = None
        self._quitting = False

        self.tray: Win32TrayIcon | None = None
        self._cards: dict[str, dict[str, Any]] = {}
        self._bar_state: dict[tk.Canvas, tuple[float, str, float | None]] = {}
        self._tank_gauge_state: tuple[float, str] = (100.0, ACCENT_CODEX)

        self._build_ui()
        self._position_window()

        self.root.bind("<Escape>", lambda _e: self.hide_overlay())

        if start_minimized:
            self.root.withdraw()
        else:
            self.root.update_idletasks()
            apply_rounded_corners(self.root.winfo_id())

        self._start_tray()
        self.refresh_view()
        self.trigger_sync()
        self._schedule_auto_sync()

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

        self.btn_advisor = self._make_icon_btn(right_hdr, "✦", self.toggle_advisor)
        self.btn_refresh = self._make_icon_btn(right_hdr, "↻", self.trigger_sync)
        self.btn_top = self._make_icon_btn(right_hdr, "📌", self.toggle_topmost)
        self.btn_settings = self._make_icon_btn(right_hdr, "⚙", self.toggle_settings)
        self.btn_collapse = self._make_icon_btn(right_hdr, "▴" if self._collapsed else "▾", self.toggle_collapse)
        self.btn_close = self._make_icon_btn(right_hdr, "✕", self.hide_overlay)
        self._update_topmost_btn_style()
        self._update_advisor_btn_style()
        self._update_collapse_btn_style()

        for widget in (self.header, left_hdr, self.status_dot, self.title_lbl):
            widget.bind("<ButtonPress-1>", self._on_drag_start)
            widget.bind("<B1-Motion>", self._on_drag_move)
            widget.bind("<ButtonRelease-1>", self._on_drag_end)
            widget.bind("<Double-Button-1>", self._snap_to_corner)

        # Collapsible body wrapping today's tank, cards, advisor, and settings
        self.body_frame = tk.Frame(self.container, bg=BG_MAIN)
        if not self._collapsed:
            self.body_frame.pack(fill="x")

        self._build_daily_tank_card(self.body_frame)

        # Cards container
        self.cards_frame = tk.Frame(self.body_frame, bg=BG_MAIN)
        self.cards_frame.pack(fill="x", padx=12, pady=(0, 3))

        for key, title, accent, _is_live in PROVIDER_CARDS:
            self._cards[key] = self._build_percent_card(self.cards_frame, title, accent)

        # Collapsible Usage Advisor card (toggled by ✦)
        self.advisor_frame = tk.Frame(self.body_frame, bg=BG_CARD)
        self._build_advisor_panel()
        if self._advisor_open:
            self.advisor_frame.pack(fill="x", padx=12, pady=(0, 10))

        # Collapsible settings & calibration drawer (hidden initially)
        self.settings_frame = tk.Frame(self.body_frame, bg=BG_CARD)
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
        if lbl is self.btn_advisor and self._advisor_open:
            return ACCENT_ADVISOR
        if lbl is self.btn_top and self.cfg.get("always_on_top", True):
            return ACCENT_AG_GEMINI
        if lbl is self.btn_settings and self._settings_open:
            return ACCENT_AG_GEMINI
        if lbl is self.btn_collapse and self._collapsed:
            return ACCENT_AG_GEMINI
        return FG_MUTED

    def _update_topmost_btn_style(self) -> None:
        self.btn_top.configure(fg=ACCENT_AG_GEMINI if self.cfg.get("always_on_top", True) else FG_MUTED)

    def _update_advisor_btn_style(self) -> None:
        self.btn_advisor.configure(fg=ACCENT_ADVISOR if self._advisor_open else FG_MUTED)

    def _update_collapse_btn_style(self) -> None:
        self.btn_collapse.configure(
            text="▴" if self._collapsed else "▾",
            fg=ACCENT_AG_GEMINI if self._collapsed else FG_MUTED,
        )

    def _build_advisor_panel(self) -> None:
        stripe = tk.Frame(self.advisor_frame, bg=ACCENT_ADVISOR, width=3)
        stripe.pack(side="left", fill="y")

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
        self.tank_border = tk.Frame(parent, bg=BORDER_TANK_DEFAULT, bd=0, highlightthickness=0)
        self.tank_border.pack(fill="x", padx=12, pady=(0, 6))

        inner = tk.Frame(self.tank_border, bg=BG_TANK)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        pad = tk.Frame(inner, bg=BG_TANK)
        pad.pack(fill="both", expand=True, padx=10, pady=8)

        meta_row = tk.Frame(pad, bg=BG_TANK)
        meta_row.pack(fill="x")

        tk.Label(
            meta_row,
            text="TODAY'S TANK",
            font=(FONT_FAMILY, 7, "bold"),
            fg=FG_TANK_KICKER,
            bg=BG_TANK,
        ).pack(side="left")
        self.tank_week_lbl = tk.Label(
            meta_row,
            text="—",
            font=(FONT_FAMILY, 7),
            fg=FG_TANK_KICKER,
            bg=BG_TANK,
        )
        self.tank_week_lbl.pack(side="right")

        hero_row = tk.Frame(pad, bg=BG_TANK)
        hero_row.pack(fill="x", pady=(3, 0))

        self.tank_hero_lbl = tk.Label(
            hero_row,
            text="100% left",
            font=(FONT_FAMILY, 12, "bold"),
            fg=FG_TEXT,
            bg=BG_TANK,
        )
        self.tank_hero_lbl.pack(side="left")

        self.tank_pill_lbl = tk.Label(
            hero_row,
            text="ON TRACK",
            font=(FONT_FAMILY, 7, "bold"),
            fg=ACCENT_CODEX,
            bg="#132B24",
            padx=7,
            pady=2,
        )
        self.tank_pill_lbl.pack(side="right")

        self.tank_bar = tk.Canvas(
            pad,
            width=int(round(200 * self._dpi_factor())),
            height=7,
            bg=BG_TANK,
            highlightthickness=0,
            bd=0,
        )
        self.tank_bar.pack(fill="x", pady=(7, 0))
        self.tank_bar.bind("<Configure>", lambda _e: self._redraw_tank_gauge())

        tk.Frame(parent, bg="#1F2636", height=1).pack(fill="x", padx=16, pady=(0, 7))

    def _build_percent_card(self, parent: tk.Widget, title: str, accent: str) -> dict[str, Any]:
        outer = tk.Frame(parent, bg=BG_CARD)
        outer.pack(fill="x", pady=(0, 7))

        stripe = tk.Frame(outer, bg=accent, width=3)
        stripe.pack(side="left", fill="y")

        body = tk.Frame(outer, bg=BG_CARD)
        body.pack(side="left", fill="both", expand=True, padx=10, pady=8)

        top_row = tk.Frame(body, bg=BG_CARD)
        top_row.pack(fill="x", pady=(0, 2))

        tk.Label(top_row, text=title, font=(FONT_FAMILY, 9, "bold"), fg=FG_TEXT, bg=BG_CARD).pack(side="left")

        bar_5h, val_5h = self._make_bar_row(body, "5h")
        bar_7d, val_7d = self._make_bar_row(body, "7d")

        return {
            "outer": outer,
            "bar_5h": bar_5h,
            "val_5h": val_5h,
            "bar_7d": bar_7d,
            "val_7d": val_7d,
            "accent": accent,
        }

    def _build_settings_panel(self) -> None:
        pad = tk.Frame(self.settings_frame, bg=BG_CARD)
        pad.pack(fill="x", padx=10, pady=8)

        tk.Label(pad, text="Calibrate", font=(FONT_FAMILY, 8, "bold"), fg=FG_TEXT, bg=BG_CARD, anchor="w").pack(fill="x")
        tk.Label(
            pad,
            text="Claude = % used · AG = % left",
            font=(FONT_FAMILY, 7),
            fg=FG_DIM,
            bg=BG_CARD,
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        hdr = tk.Frame(pad, bg=BG_CARD)
        hdr.pack(fill="x")
        tk.Label(hdr, text="Pool", font=(FONT_FAMILY, 7), fg=FG_DIM, bg=BG_CARD, anchor="w").pack(side="left", fill="x", expand=True)
        tk.Label(hdr, text="5h %", font=(FONT_FAMILY, 7), fg=FG_DIM, bg=BG_CARD, width=6, anchor="center").pack(side="left", padx=2)
        tk.Label(hdr, text="7d %", font=(FONT_FAMILY, 7), fg=FG_DIM, bg=BG_CARD, width=6, anchor="center").pack(side="left", padx=2)

        self._cal_vars: dict[str, dict[str, tk.StringVar]] = {}
        for key, label in (
            ("claude_code", "Claude (% used)"),
            ("antigravity_gemini", "AG-Gem (% left)"),
            ("antigravity_partner", "AG-Part (% left)"),
        ):
            row = tk.Frame(pad, bg=BG_CARD)
            row.pack(fill="x", pady=2)
            tk.Label(row, text=label, font=(FONT_FAMILY, 8), fg=FG_MUTED, bg=BG_CARD, anchor="w").pack(side="left", fill="x", expand=True)
            v5 = tk.StringVar()
            v7 = tk.StringVar()
            self._cal_vars[key] = {"5h": v5, "7d": v7}
            for var in (v5, v7):
                ent = tk.Entry(
                    row,
                    textvariable=var,
                    width=6,
                    font=(FONT_FAMILY, 8),
                    bg=BG_BAR_TRACK,
                    fg=FG_TEXT,
                    insertbackground=FG_TEXT,
                    justify="center",
                    bd=0,
                )
                ent.pack(side="left", padx=2, ipady=2)

        cal_btn_row = tk.Frame(pad, bg=BG_CARD)
        cal_btn_row.pack(fill="x", pady=(5, 4))

        self.cal_hint_lbl = tk.Label(cal_btn_row, text="", font=(FONT_FAMILY, 7), fg=ACCENT_WARN, bg=BG_CARD, anchor="w")
        self.cal_hint_lbl.pack(side="left", fill="x", expand=True)

        reset_btn = tk.Label(cal_btn_row, text="Reset", font=(FONT_FAMILY, 8), fg=FG_MUTED, bg=BG_PILL, padx=8, pady=2, cursor="hand2")
        reset_btn.pack(side="right", padx=(4, 0))
        reset_btn.bind("<Button-1>", lambda _e: self._reset_calibration())

        cal_btn = tk.Label(cal_btn_row, text="Calibrate", font=(FONT_FAMILY, 8, "bold"), fg=FG_TEXT, bg=BG_PILL_ACTIVE, padx=8, pady=2, cursor="hand2")
        cal_btn.pack(side="right")
        cal_btn.bind("<Button-1>", lambda _e: self._apply_calibration())

        # Opacity row
        op_row = tk.Frame(pad, bg=BG_CARD)
        op_row.pack(fill="x", pady=(4, 2))
        tk.Label(op_row, text="Opacity", font=(FONT_FAMILY, 8), fg=FG_MUTED, bg=BG_CARD, anchor="w").pack(side="left")
        self.opacity_var = tk.IntVar(value=int(round(float(self.cfg.get("opacity", 0.95)) * 100)))
        op_scale = tk.Scale(
            op_row,
            from_=75,
            to=100,
            orient="horizontal",
            variable=self.opacity_var,
            showvalue=True,
            bg=BG_CARD,
            fg=FG_TEXT,
            troughcolor=BG_BAR_TRACK,
            highlightthickness=0,
            bd=0,
            sliderlength=12,
            length=150,
            command=self._on_opacity_change,
        )
        op_scale.pack(side="right")

        # Startup & Snap row
        act_row = tk.Frame(pad, bg=BG_CARD)
        act_row.pack(fill="x", pady=(4, 0))
        self.startup_var = tk.BooleanVar(value=is_startup_enabled())
        cb = tk.Checkbutton(
            act_row,
            text="Start with Windows",
            variable=self.startup_var,
            command=self._on_startup_checkbox,
            font=(FONT_FAMILY, 8),
            fg=FG_TEXT,
            bg=BG_CARD,
            selectcolor=BG_BAR_TRACK,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            bd=0,
            highlightthickness=0,
        )
        cb.pack(side="left")

        snap_btn = tk.Label(act_row, text="Snap Corner", font=(FONT_FAMILY, 8), fg=FG_MUTED, bg=BG_PILL, padx=8, pady=2, cursor="hand2")
        snap_btn.pack(side="right")
        snap_btn.bind("<Button-1>", lambda _e: self._snap_to_corner())

    def _on_opacity_change(self, val: str) -> None:
        alpha = max(0.75, min(1.0, int(float(val)) / 100.0))
        self.cfg["opacity"] = round(alpha, 2)
        self.root.attributes("-alpha", alpha)
        save_config(self.cfg)

    def _on_startup_checkbox(self) -> None:
        set_startup_enabled(bool(self.startup_var.get()))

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
                    self.cal_hint_lbl.configure(text="Enter valid % numbers", fg=ACCENT_WARN)
                    return
                if is_used_input:
                    if val < 1.0 or val > 100.0:
                        self.cal_hint_lbl.configure(text="Claude % used must be 1–100", fg=ACCENT_WARN)
                        return
                    used_pct = val
                else:
                    if val < 0.0 or val > 99.0:
                        self.cal_hint_lbl.configure(text="AG % left must be 0–99", fg=ACCENT_WARN)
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
                fg=ACCENT_CODEX,
            )
            self.refresh_view()
        elif need_activity:
            self.cal_hint_lbl.configure(text="Need recent activity in that window", fg=ACCENT_WARN)
        else:
            self.cal_hint_lbl.configure(text="Type a % value first", fg=FG_MUTED)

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
        self.cal_hint_lbl.configure(text="Reset to default estimates", fg=FG_MUTED)
        self.refresh_view()

    def _redraw_tank_gauge(self) -> None:
        bar_pct, color = self._tank_gauge_state
        w = self.tank_bar.winfo_width()
        h = self.tank_bar.winfo_height()
        if w <= 1 or h <= 1:
            return
        self.tank_bar.delete("all")
        seg_count = 10
        gap = 3
        seg_w = (w - gap * (seg_count - 1)) / seg_count
        for i in range(seg_count):
            x0 = int(round(i * (seg_w + gap)))
            x1 = w if i == seg_count - 1 else int(round(x0 + seg_w))
            self.tank_bar.create_rectangle(x0, 0, x1, h, fill=BG_TANK_TRACK, outline="")
            frac = max(0.0, min(1.0, (bar_pct - i * 10.0) / 10.0))
            if frac > 0.0:
                fill_x1 = max(x0 + 1, int(round(x0 + (x1 - x0) * frac)))
                self.tank_bar.create_rectangle(x0, 0, fill_x1, h, fill=color, outline="")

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
        limits = self.cfg.get("limits") or DEFAULT_LIMITS
        calibrated = self.cfg.get("calibrated") or {}

        tip_parts: list[str] = []
        advice_pools: dict[str, dict[str, Any]] = {}

        # Estimated / calibrated pools: Claude Code, Antigravity Gemini, Antigravity Partner
        for key, short_name, full_label in (
            ("claude_code", "Claude", "Claude Code"),
            ("antigravity_gemini", "AG Gemini", "Antigravity (Gemini)"),
            ("antigravity_partner", "AG Partner", "Antigravity (Partner)"),
        ):
            st = providers[key]
            card = self._cards[key]
            lim = limits.get(key) or DEFAULT_LIMITS[key]
            lim_5h = max(1.0, float(lim.get("5h") or DEFAULT_LIMITS[key]["5h"]))
            lim_7d = max(1.0, float(lim.get("7d") or DEFAULT_LIMITS[key]["7d"]))

            used_5h = min(100.0, (st["w_5h"] / lim_5h) * 100.0)
            used_7d = min(100.0, (st["w_7d"] / lim_7d) * 100.0)
            rem_5h = max(0.0, min(100.0, 100.0 - used_5h))
            rem_7d = max(0.0, min(100.0, 100.0 - used_7d))

            week_left_pct = compute_week_left_pct(st["resets_7d_at"], now_ts)
            self._set_bar(card["bar_5h"], rem_5h, card["accent"])
            self._set_bar(card["bar_7d"], rem_7d, card["accent"], tick_pct=week_left_pct)

            if st["w_5h"] > 0.0 and st["resets_5h_at"] is not None:
                rst_5h = fmt_countdown(int(st["resets_5h_at"]), now_ts)
                card["val_5h"].configure(text=f"{rem_5h:.0f}% · {rst_5h}")
            else:
                card["val_5h"].configure(text="100%")

            if st["w_7d"] > 0.0 and st["resets_7d_at"] is not None:
                rst_7d = fmt_countdown(int(st["resets_7d_at"]), now_ts)
                card["val_7d"].configure(text=f"{rem_7d:.0f}% · {rst_7d}")
            else:
                card["val_7d"].configure(text="100%")

            tip_parts.append(f"{short_name.replace(' ', '-')} {rem_5h:.0f}%/{rem_7d:.0f}%")
            advice_pools[key] = {
                "label": full_label,
                "short": short_name,
                "rem_5h": rem_5h,
                "rem_7d": rem_7d,
                "resets_5h_at": st["resets_5h_at"],
                "resets_7d_at": st["resets_7d_at"],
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
        tank = compute_daily_tank(
            advice_pools,
            now_ts=now_ts,
            weights=self.cfg.get("daily_tank_weights") or DEFAULT_DAILY_TANK_WEIGHTS,
        )
        tank_styles = {
            "surplus": (ACCENT_ADVISOR, "SPEND MORE", "#13293D", "#1E3A54", FG_TEXT),
            "healthy": (ACCENT_CODEX, "ON TRACK", "#132B24", "#233544", FG_TEXT),
            "low": (ACCENT_WARN, "LOW TODAY", "#2D2514", "#3E321B", FG_TEXT),
            "on_pace": (ACCENT_CODEX, "DONE TODAY", "#132B24", "#233544", "#CBD5E1"),
            "slow_down": (ACCENT_DANGER, "SLOW DOWN", "#31191E", "#4A232A", "#FCA5A5"),
        }
        color, pill_text, pill_bg, border_color, hero_fg = tank_styles.get(
            tank["status"],
            (ACCENT_CODEX, "ON TRACK", "#132B24", "#233544", FG_TEXT),
        )
        hero_text = f"{tank['tank_pct']:.0f}% left" if tank["tank_pct"] > 0.5 else "0% left"
        self.tank_border.configure(bg=border_color)
        self.tank_week_lbl.configure(text=f"Week {tank['used_pct']:.0f}% used · {tank['pace_pct']:.0f}% pace")
        self.tank_hero_lbl.configure(text=hero_text, fg=hero_fg)
        self.tank_pill_lbl.configure(text=pill_text, fg=color, bg=pill_bg)
        self._tank_gauge_state = (tank["bar_pct"], color)
        self._redraw_tank_gauge()

        advice = compute_advice(advice_pools, now_ts=now_ts, preferred="claude_code")
        self.adv_first_lbl.configure(text=advice["spend_first"])
        self.adv_split_lbl.configure(text=advice["split_line"])

        self._update_status_dot()

        if self.tray:
            tip = f"AI Left (5h/7d): {tip_parts[0]} | {codex_tip} | {tip_parts[1]} | {tip_parts[2]}"
            self.tray.update_tooltip(tip)

        if self._visible:
            self._reposition_if_docked()

    def _update_status_dot(self) -> None:
        if self._sync_in_progress:
            self.status_dot.configure(fg=ACCENT_AG_GEMINI)
        elif self._last_errors:
            self.status_dot.configure(fg=ACCENT_WARN)
        else:
            self.status_dot.configure(fg=ACCENT_CODEX)

    def trigger_sync(self) -> None:
        """Run incremental log sync on a background thread."""
        if self._sync_in_progress or self._quitting:
            return
        self._sync_in_progress = True
        self._update_status_dot()

        def worker() -> None:
            try:
                res = sync_all(self.db, self.cfg)
            except Exception as exc:
                res = {"errors": [str(exc)], "synced_at": int(time.time())}
            if not self._quitting:
                self.root.after(0, lambda: self._on_sync_done(res))

        threading.Thread(target=worker, name="SyncWorker", daemon=True).start()

    def _on_sync_done(self, res: dict[str, Any]) -> None:
        self._sync_in_progress = False
        self._last_synced_at = res.get("synced_at", int(time.time()))
        self._last_errors = res.get("errors") or []
        self.refresh_view()

    def _schedule_auto_sync(self) -> None:
        if self._quitting:
            return
        ms = max(5, int(self.cfg.get("refresh_seconds", 300))) * 1000
        self.root.after(ms, self._auto_sync_tick)

    def _auto_sync_tick(self) -> None:
        if self._quitting:
            return
        self.trigger_sync()
        self._schedule_auto_sync()

    def _position_window(self) -> None:
        self.root.update_idletasks()
        w = self._compute_window_width()
        h = self.root.winfo_reqheight()
        pos = self.cfg.get("window_pos")
        if isinstance(pos, list) and len(pos) == 2:
            x, y = int(pos[0]), int(pos[1])
            left, top, right, bottom = get_work_area()
            x = max(left, min(x, right - w))
            y = max(top, min(y, bottom - h))
        else:
            _, _, right, bottom = get_work_area()
            x = right - w - 12
            y = bottom - h - 12
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _reposition_if_docked(self) -> None:
        self.root.update_idletasks()
        w = self._compute_window_width()
        h = self.root.winfo_reqheight()
        if self.cfg.get("window_pos") is None:
            _, _, right, bottom = get_work_area()
            x = right - w - 12
            y = bottom - h - 12
            self.root.geometry(f"{w}x{h}+{x}+{y}")
        else:
            x = self.root.winfo_x()
            y = self.root.winfo_y()
            self.root.geometry(f"{w}x{h}+{x}+{y}")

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
        self._visible = True
        self.root.deiconify()
        self._position_window()
        self.refresh_view()
        apply_rounded_corners(self.root.winfo_id())
        self.root.lift()
        self.root.focus_force()

    def hide_overlay(self) -> None:
        self._visible = False
        self.root.withdraw()

    def toggle_overlay(self) -> None:
        if self._visible:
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

    def toggle_collapse(self) -> None:
        self._set_collapsed(not self._collapsed)
        self._reposition_if_docked()

    def toggle_advisor(self) -> None:
        self._advisor_open = not self._advisor_open
        self.cfg["show_advisor"] = self._advisor_open
        save_config(self.cfg)
        if self._advisor_open:
            if self._collapsed:
                self._set_collapsed(False)
            if self._settings_open:
                self.advisor_frame.pack(fill="x", padx=12, pady=(0, 7), before=self.settings_frame)
            else:
                self.advisor_frame.pack(fill="x", padx=12, pady=(0, 10))
        else:
            self.advisor_frame.pack_forget()
        self._update_advisor_btn_style()
        self._reposition_if_docked()

    def toggle_settings(self) -> None:
        self._settings_open = not self._settings_open
        if self._settings_open:
            if self._collapsed:
                self._set_collapsed(False)
            self.startup_var.set(is_startup_enabled())
            self.cal_hint_lbl.configure(text="")
            self.settings_frame.pack(fill="x", padx=12, pady=(0, 10))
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
            on_refresh=lambda: self.root.after(0, self.trigger_sync),
            on_toggle_topmost=lambda: self.root.after(0, self.toggle_topmost),
            on_toggle_startup=lambda: self.root.after(0, self.toggle_startup),
            on_open_data=lambda: self.root.after(0, self.open_data_folder),
            on_quit=lambda: self.root.after(0, self.quit_app),
            is_visible_cb=lambda: self._visible,
            is_topmost_cb=lambda: bool(self.cfg.get("always_on_top", True)),
            is_startup_cb=is_startup_enabled,
            on_toggle_advisor=lambda: self.root.after(0, self.toggle_advisor),
            is_advisor_cb=lambda: self._advisor_open,
        )
        self.tray.start()

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self.tray:
            self.tray.stop()
        self.root.quit()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
