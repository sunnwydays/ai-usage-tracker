# AI Usage Tracker

A lightweight, zero-dependency Windows 10/11 taskbar tray app and dark HUD overlay that shows **5-hour** and **7-day % remaining** side by side across **Claude Code**, **Codex**, and **Antigravity** (split into Gemini and Partner Claude/GPT pools).

Built with Python 3.12 stdlib (`tkinter`, `sqlite3`, `ctypes` Win32 tray) and `Pillow` for tray icon generation.

## Screenshots

| Compact HUD Overlay | Calibration & Settings (`⚙`) |
| :---: | :---: |
| ![AI Usage Tracker Overlay](docs/screenshots/overlay.png) | ![Calibration and Settings Drawer](docs/screenshots/settings.png) |

## How It Works

### 1. Incremental Log Sync (`parsers.py` -> `db.py`)
Every **5 minutes** (`refresh_seconds: 300`, or immediately when clicking `↻`), the background sync worker checks `(mtime, size)` of local session logs and parses only new or modified files into a local SQLite database (`data/usage.db` in WAL mode).

| Provider | Local Log Source | How It Is Parsed |
| --- | --- | --- |
| **Claude Code** | `%USERPROFILE%\.claude\projects\**\*.jsonl` | Includes CLI, VS Code extension, and `subagents/` logs; deduplicates streaming chunks by `message.id` so turns are never double-counted. |
| **Codex** | `%USERPROFILE%\.codex\sessions\**\*.jsonl` | Reads per-turn deltas plus official server-side `rate_limits` (`primary` 5h and `secondary` 7d `used_percent` + `resets_at`). |
| **Antigravity (Gemini & Partner)** | `%USERPROFILE%\.gemini\antigravity\brain\*\...\transcript.jsonl` and `antigravity-ide\brain\*\...\transcript.jsonl` | Deduplicates steps across both folders by `(conversation_id, step_index)` and splits `gemini-*` models into **Gemini** vs `claude-*` / `gpt-*` models into **Partner**. |

### 2. Fuel-Gauge Bars, Calibration & Reset Windows
- **% Remaining Bars:** A full colored bar (`100%`) means full quota available. The bar shrinks left as quota is consumed, turning amber at `<= 35%` remaining, red at `<= 15%` remaining, and fully gray at `0%`.
- **Live vs Estimated vs Calibrated:**
  - **Codex (`Live`):** Uses exact server-reported `used_percent` and `resets_at` from Codex rollout logs, automatically resetting to `100%` once `resets_at` passes.
  - **Claude Code & Antigravity (`Est.` -> `Cal.`):** Because Claude Code and Antigravity do not write your account percentage locally, `db.py` computes weighted compute units (`input + 1.25 * cache_write + 0.1 * cache_read + 5.0 * output`) against per-pool 5h/7d ceilings in `data/config.json`. Click `⚙` -> **Calibrate** anytime to enter the numbers from Claude `/usage` (`% used`) or Antigravity **View Usage** (`% left`).
- **Fixed Reset Windows (`_resolve_fixed_window` in `db.py`):**
  - **Anchored windows:** Respects known reset timestamps (`reset_anchors` in `data/config.json`) until the reset time passes.
  - **Fixed weekly rollovers:** Pools with `weekly_fixed: true` (such as Claude Pro's weekly reset) automatically advance 7 days at each rollover.
  - **Daily scheduled 5h triggers:** Optional `daily_5h_triggers` (e.g., `["05:05", "10:15", "15:25"]` for Claude Code) open scheduled 5-hour buckets automatically; otherwise a new 5-hour bucket starts on your first message after the previous bucket expires.

## Quick Start & Controls

- **Launch:** Double-click `Launch AI Usage Tracker.vbs` (or run `pythonw.exe main.py`).
- **Pin on Windows 11 Taskbar:** Click the `^` overflow chevron near the clock and drag the dark 3-bar icon directly onto the taskbar for one-click access.
- **Toggle Overlay:** **Left-click** the tray icon to show or hide the overlay (`Esc` or `✕` also hides it to the tray).
- **Move / Snap:** Drag the header bar to reposition anywhere; double-click the header (or click **Snap Corner** in `⚙`) to dock back above the bottom-right taskbar.
- **Right-Click Tray Menu:** Show/Hide Overlay, Refresh Now, Always on Top, Start with Windows, Open Data Folder, Quit.
- **Start with Windows:** Toggle the checkbox in `⚙` (or tray menu) to manage `AIUsageTracker.vbs` in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\`.

### CLI & Optional Task Scheduler

```powershell
# Run an incremental sync and print the 5h/7d % remaining summary
python main.py --sync --summary

# Start minimized in the taskbar tray
pythonw.exe main.py --minimized

# Run unit tests
python -m unittest discover -s tests -v
```

If you want `data/usage.db` synced every 15 minutes even when the tray app is closed, run:

```powershell
powershell -ExecutionPolicy Bypass -File .\install_task_scheduler.ps1
```

## Project Structure

```text
ai-usage-tracker/
├── main.py                       # Single-instance entrypoint & --sync / --summary CLI
├── overlay.py                    # Frameless dark Tkinter HUD overlay & calibration drawer
├── tray.py                       # 64-bit Win32 system tray icon & popup menu
├── parsers.py                    # Incremental JSONL parsers for Claude, Codex, Antigravity
├── db.py                         # WAL SQLite store & fixed-window reset aggregation
├── config.py                     # Configuration defaults, persistence, & Windows Startup VBS
├── Launch AI Usage Tracker.vbs   # Silent Windows GUI launcher
├── install_task_scheduler.ps1    # Optional 15-minute Windows Task Scheduler registration
├── assets/tray_icon.ico          # Multi-size tray icon
├── docs/screenshots/             # README screenshots
└── tests/test_parsers_and_db.py  # Unit tests
```
