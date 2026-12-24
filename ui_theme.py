"""Shared CustomTkinter palette, fonts and widget factories for the overlay windows."""

from __future__ import annotations

import customtkinter as ctk

ctk.set_appearance_mode("dark")

BG = "#0F1117"
CARD = "#161A22"
FIELD = "#1E2430"
ACTIVE = "#2B3344"
TEXT = "#F1F5F9"
MUTED = "#A4AEBF"
GREEN = "#34D399"
GREEN_HOVER = "#6EE7B7"
WARN = "#FBBF24"
RED = "#F87171"
FONT = "Segoe UI"

RADIUS = 12
FIELD_RADIUS = 8


def font(size: int = 12, bold: bool = False) -> ctk.CTkFont:
    """A font sized in pixels (CustomTkinter scales it for DPI itself)."""
    return ctk.CTkFont(family=FONT, size=size, weight="bold" if bold else "normal")


def _focus_ring(widget) -> None:
    widget.bind("<FocusIn>", lambda _e: widget.configure(border_color=GREEN), add="+")
    widget.bind("<FocusOut>", lambda _e: widget.configure(border_color=FIELD), add="+")


def card(parent, *, padx: int = 12, pady: int = 9) -> ctk.CTkFrame:
    """A rounded card. Returns the inner frame to place content in; grid the `.card` attribute."""
    outer = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=RADIUS, width=1, height=1)
    inner = ctk.CTkFrame(outer, fg_color="transparent", width=1, height=1)
    inner.pack(fill="both", expand=True, padx=padx, pady=pady)
    inner.card = outer
    return inner


def plain_frame(parent) -> ctk.CTkFrame:
    return ctk.CTkFrame(parent, fg_color="transparent", width=1, height=1)


def label(parent, text: str, *, color: str = MUTED, size: int = 12, bold: bool = False) -> ctk.CTkLabel:
    return ctk.CTkLabel(parent, text=text, text_color=color, font=font(size, bold),
                        fg_color="transparent", anchor="w")


def button(parent, text: str, command, *, primary: bool = False, width: int = 0,
           height: int = 28, size: int = 12, fg_color: str | None = None) -> ctk.CTkButton:
    return ctk.CTkButton(
        parent, text=text, command=command, width=width or 28, height=height,
        corner_radius=FIELD_RADIUS, border_width=0, font=font(size, primary),
        fg_color=fg_color or (GREEN if primary else FIELD), hover_color=GREEN_HOVER if primary else ACTIVE,
        text_color=BG if primary else TEXT, text_color_disabled=MUTED, cursor="hand2",
    )


def entry(parent, variable, width: int = 120, *, height: int = 28, size: int = 13,
          justify: str = "left") -> ctk.CTkEntry:
    widget = ctk.CTkEntry(
        parent, textvariable=variable, width=width, height=height, corner_radius=FIELD_RADIUS,
        fg_color=FIELD, border_color=FIELD, border_width=1, text_color=TEXT, font=font(size),
        justify=justify,
    )
    _focus_ring(widget)
    return widget


def option_menu(parent, variable, values, command, width: int = 120) -> ctk.CTkOptionMenu:
    return ctk.CTkOptionMenu(
        parent, variable=variable, values=list(values) or [""], command=command, width=width,
        height=28, corner_radius=FIELD_RADIUS, dynamic_resizing=False, anchor="w",
        fg_color=FIELD, button_color=ACTIVE, button_hover_color=ACTIVE, text_color=TEXT,
        text_color_disabled=MUTED, dropdown_fg_color=FIELD, dropdown_hover_color=ACTIVE,
        dropdown_text_color=TEXT, font=font(12), dropdown_font=font(12), cursor="hand2",
    )


def textbox(parent, height: int) -> ctk.CTkTextbox:
    widget = ctk.CTkTextbox(
        parent, height=height, wrap="word", corner_radius=FIELD_RADIUS, fg_color=FIELD,
        border_color=FIELD, border_width=1, text_color=TEXT, font=font(13),
        scrollbar_button_color=ACTIVE, scrollbar_button_hover_color=MUTED,
    )
    _focus_ring(widget)
    return widget


def checkbox(parent, text: str, variable, command, *, size: int = 12) -> ctk.CTkCheckBox:
    return ctk.CTkCheckBox(
        parent, text=text, variable=variable, command=command, font=font(size), text_color=TEXT,
        fg_color=GREEN, hover_color=GREEN_HOVER, border_color=ACTIVE, checkmark_color=BG,
        checkbox_width=16, checkbox_height=16, corner_radius=5, border_width=2,
    )


def slider(parent, variable, low: int, high: int, command, width: int = 130) -> ctk.CTkSlider:
    return ctk.CTkSlider(
        parent, from_=low, to=high, number_of_steps=high - low, variable=variable,
        command=command, width=width, height=14, fg_color=ACTIVE, progress_color=GREEN,
        button_color=TEXT, button_hover_color=GREEN_HOVER,
    )


def panel(parent, fg_color: str = CARD, *, radius: int = 10, border: str | None = None) -> ctk.CTkFrame:
    """A rounded container for the compact overlay (optionally with a 1px border)."""
    return ctk.CTkFrame(parent, fg_color=fg_color, corner_radius=radius, width=1, height=1,
                        border_width=1 if border else 0, border_color=border or fg_color)


def stripe(parent, color: str) -> ctk.CTkFrame:
    """A thin rounded accent bar down the left side of a card."""
    return ctk.CTkFrame(parent, fg_color=color, width=4, height=1, corner_radius=2)
