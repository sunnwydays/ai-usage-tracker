# AI Usage Tracker & Task Router

A lightweight, zero-pip-install Windows 10/11 toolkit with two parts:

1. **Taskbar Usage Overlay (`main.py` / `overlay.py` / `tray.py` / `advisor.py`):** Shows **5-hour** and **7-day % remaining** side by side across **Claude Code**, **Codex**, **Antigravity (Gemini)**, and **Antigravity (Partner)**, with a toggleable usage-only advisor (`✦`).
2. **General Programmer Router (`delegate.py`):** Lets **Claude Code** (your main home base) check live headroom and offload coding or review tasks to **Codex** (`codex.exe`) or **Antigravity** (`agy.exe`), while keeping shared plans and handoffs in one central `Documents\code grind\_plans\` folder.

Built with Python 3.12 stdlib (`tkinter`, `sqlite3`, `ctypes` Win32 tray) and `Pillow` for tray icon generation.

## Screenshots

| Compact HUD Overlay | Calibration & Settings (`⚙`) |
| :---: | :---: |
| ![AI Usage Tracker Overlay](docs/screenshots/overlay.png) | ![Calibration and Settings Drawer](docs/screenshots/settings.png) |

## How the Usage Overlay Works

### 1. Incremental Log Sync (`parsers.py` -> `db.py`)
Every **5 minutes** (`refresh_seconds: 300`, or immediately when clicking `↻`), the background sync worker checks `(mtime, size)` of local session logs and parses only new or modified files into a local SQLite database (`data/usage.db` in WAL mode).

| Provider | Local Log Source | How It Is Parsed |
| --- | --- | --- |
| **Claude Code** | `%USERPROFILE%\.claude\projects\**\*.jsonl` | Includes CLI, VS Code extension, and `subagents/` logs; deduplicates streaming chunks by `message.id` so turns are never double-counted. |
| **Codex** | `%USERPROFILE%\.codex\sessions\**\*.jsonl` | Reads per-turn deltas plus official server-side `rate_limits` (`primary` 5h and `secondary` 7d `used_percent` + `resets_at`). |
| **Antigravity (Gemini & Partner)** | `%USERPROFILE%\.gemini\antigravity\brain\*\...\transcript.jsonl` and `antigravity-ide\brain\*\...\transcript.jsonl` | Deduplicates steps across both folders by `(conversation_id, step_index)` and splits `gemini-*` models into **Antigravity (Gemini)** vs `claude-*` / `gpt-*` models into **Antigravity (Partner)**. |

### 2. Fuel-Gauge Bars, Calibration & Reset Windows
- **% Remaining Bars:** A full colored bar (`100%`) means full quota available. The bar shrinks left as quota is consumed, turning amber at `<= 35%` remaining, red at `<= 15%` remaining, and fully gray at `0%`.
- **Live vs Estimated / Calibrated:**
  - **Codex:** Uses exact server-reported `used_percent` and `resets_at` from Codex rollout logs, automatically resetting to `100%` once `resets_at` passes.
  - **Claude Code & Antigravity:** Computes weighted compute units (`input + 1.25 * cache_write + 0.1 * cache_read + 5.0 * output`) against per-pool 5h/7d ceilings in `data/config.json`. Click `⚙` -> **Calibrate** anytime to enter values from Claude `/usage` (`% used`) or Antigravity **View Usage** (`% left`).
- **Fixed Reset Windows (`_resolve_fixed_window` in `db.py`):**
  - **Anchored windows:** Respects known reset timestamps (`reset_anchors` in `data/config.json`) until the reset time passes.
  - **Fixed weekly rollovers:** Pools with `weekly_fixed: true` (such as Claude Pro's weekly reset) automatically advance 7 days at each rollover.
  - **Daily scheduled 5h triggers:** Optional `daily_5h_triggers` (e.g., `["05:05", "10:15", "15:25"]` for Claude Code) open scheduled 5-hour buckets automatically; otherwise a new 5-hour bucket starts on your first message after the previous bucket expires.
- **Usage Advisor (`✦`):** Local, zero-token, usage-only helper showing **Use first** and **Split** based on remaining 5h/7d headroom, weekly reset pace, and your preference for Claude Code when healthy (`>= 25%` 7d and `>= 20%` 5h).

## Overlay Controls & Quick Start

- **Launch:** Double-click `Launch AI Usage Tracker.vbs` (or run `pythonw.exe main.py`).
- **Pin on Windows 11 Taskbar:** Click the `^` overflow chevron near the clock and drag the dark 3-bar icon directly onto the taskbar for one-click toggling.
- **Header Buttons:**
  - `✦` — Toggle the **Usage Advisor** card.
  - `↻` — Sync logs immediately.
  - `📌` — Toggle Always on Top.
  - `⚙` — Open **Calibrate**, Opacity slider, **Start with Windows**, and **Snap Corner**.
  - `▾` / `▴` — Collapse / expand down to just the 44px header bar.
  - `✕` — Hide to taskbar tray (`Esc` also hides; left-click tray icon toggles back).
- **Move / Snap:** Drag the header bar anywhere; double-click the header (or click **Snap Corner** in `⚙`) to dock above the bottom-right taskbar.
- **Right-Click Tray Menu:** Show/Hide Overlay, Refresh Now, Show Usage Advisor, Always on Top, Start with Windows, Open Data Folder, Quit.
- **Start with Windows:** Toggle in `⚙` or the tray menu to manage `AIUsageTracker.vbs` in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\` (starts minimized via `--minimized`).

## General Programmer Router (`delegate.py`)

### Why Skill + CLI Instead of an MCP Server
An MCP server injects tool schemas into every Claude Code turn even when you aren't delegating. Using a global Claude Code skill (`%USERPROFILE%\.claude\skills\delegate\SKILL.md`) plus a local CLI (`delegate.py`) adds near-zero idle token overhead, runs no extra background server, and works identically from Claude Code, Antigravity, or a terminal.

### How to Use It from Claude Code (Home Base)
- **Ask naturally or invoke `/delegate`:** For example, *"check usage and offload this refactor to Codex"*, *"use delegate to have Gemini review this module"*, or *"/delegate run tests and fix the parser"*.
- **What happens under the hood:**
  1. Claude runs `delegate.py status --project "<project>"` to check live 5h/7d headroom across all pools (recommends offloading whenever Claude `<= 20%`).
  2. When offloading, Claude runs `delegate.py run --worker auto ...` (`auto` picks whichever of **Codex** via VS Code's `codex.exe` or **Antigravity Gemini** via `agy.exe` has more remaining headroom).
  3. The worker reads the central handoff file, completes the work in `--cwd`, runs checks, and updates `HANDOFF.md` (`<= 40` lines) before handing back.

### Direct CLI Usage

```powershell
# Check live headroom, recommended worker, and handoff path
python delegate.py status --project my-app

# Run a delegated coding task (auto-picks codex or gemini by headroom)
python delegate.py run --cwd "C:\path\to\repo" --project my-app --worker auto --mode write --task "Implement X and run tests"

# Run a read-only review on Codex (with optional model override)
python delegate.py run --cwd "C:\path\to\repo" --project my-app --worker codex --model gpt-6.2-astra --mode review --task "Review auth flow"

# Initialize or inspect a project's shared handoff
python delegate.py handoff --project my-app --init
```

### Central Plans & Handoffs (`C:\Users\iF3LL\Documents\code grind\_plans\`)

```text
_plans/
├── README.md
└── <project-name>/
    ├── HANDOFF.md     # Rolling concise state & last-worker handoff (<= 40 lines)
    ├── plans/         # Open / active plan files
    └── done/          # Completed plans
```

## CLI Summary, Tests & Optional Task Scheduler

```powershell
# Incremental sync + print 5h/7d % remaining summary
python main.py --sync --summary

# Start minimized in the taskbar tray
pythonw.exe main.py --minimized

# Run all unit tests
python -m unittest discover -s tests -v

# Optional: sync usage.db every 15 minutes even when the tray app is closed
powershell -ExecutionPolicy Bypass -File .\install_task_scheduler.ps1
```

## Project Structure

```text
ai-usage-tracker/
├── main.py                       # Single-instance entrypoint & --sync / --summary CLI
├── overlay.py                    # Frameless dark Tkinter HUD overlay, collapse & calibration
├── advisor.py                    # Local usage-only spending advisor (Claude-preferred)
├── delegate.py                   # Usage-aware CLI router (Claude Code -> Codex / Antigravity)
├── tray.py                       # 64-bit Win32 system tray icon & popup menu
├── parsers.py                    # Incremental JSONL parsers for Claude, Codex, Antigravity
├── db.py                         # WAL SQLite store & fixed-window reset aggregation
├── config.py                     # Configuration defaults, persistence & Windows Startup VBS
├── Launch AI Usage Tracker.vbs   # Silent Windows GUI launcher
├── install_task_scheduler.ps1    # Optional 15-minute Windows Task Scheduler registration
├── assets/tray_icon.ico          # Multi-size tray icon
├── docs/screenshots/             # README screenshots
└── tests/
    ├── test_parsers_and_db.py    # Parser, fixed-window, and advisor unit tests
    └── test_delegate.py          # Router, binary discovery, and central plans tests
```
