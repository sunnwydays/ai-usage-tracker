# AI Usage Tracker & Task Router

A lightweight, zero-pip-install Windows 10/11 toolkit with two parts:

1. **Taskbar Usage Overlay (`main.py` / `overlay.py` / `tray.py` / `advisor.py`):** Shows an aggregated **Today's Tank** daily budget countdown, weekly pace tick marks, and **5-hour / 7-day % remaining** across **Claude Code**, **Codex**, **Antigravity (Gemini)**, and **Antigravity (Partner)** with DPI-aware sizing and a toggleable usage-only advisor (`✦`).
2. **General Programmer Router (`delegate.py` + `skills/delegate/SKILL.md`):** Lets **Claude Code** (your main home base) check live headroom and offload coding or review tasks to **Codex** (`codex.exe`) or **Antigravity** (`agy.exe`), while keeping shared plans and handoffs in one central folder configured via `.env`.

Built with Python 3.12 stdlib (`tkinter`, `sqlite3`, `ctypes` Win32 tray) and `Pillow` for tray icon generation.

## Screenshots

| Compact HUD Overlay | Calibration & Settings (`⚙`) |
| :---: | :---: |
| ![AI Usage Tracker Overlay](docs/screenshots/overlay.png) | ![Calibration and Settings Drawer](docs/screenshots/settings.png) |

## Setup on a New Device

1. **Configure `.env` (optional, recommended):**
   ```powershell
   Copy-Item .env.example .env
   ```
   Edit `.env` to set `AI_PLANS_ROOT` (defaults to `%USERPROFILE%\Documents\ai-plans` if omitted), optional `CODEX_BIN` / `AGY_BIN` paths, or default models/efforts.
2. **Install the portable Claude Code skill:**
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install_claude_skill.ps1
   ```
   This renders `skills/delegate/SKILL.md` into `%USERPROFILE%\.claude\skills\delegate\SKILL.md`, ensures your central plans directory exists, and adds a short **Delegation & Shared Plans** note to `%USERPROFILE%\.claude\CLAUDE.md`.
3. **Launch the taskbar overlay:** Double-click `Launch AI Usage Tracker.vbs` (or run `pythonw.exe main.py`).

## How the Usage Overlay Works

### 1. Incremental Log Sync (`parsers.py` -> `db.py`)
Every **5 minutes** (`refresh_seconds: 300`, or immediately when clicking `↻`), the background sync worker checks `(mtime, size)` of local session logs and parses only new or modified files into a local SQLite database (`data/usage.db` in WAL mode).

| Provider | Local Log Source | How It Is Parsed |
| --- | --- | --- |
| **Claude Code** | `%USERPROFILE%\.claude\projects\**\*.jsonl` | Includes CLI, VS Code extension, and `subagents/` logs; deduplicates streaming chunks by `message.id` so turns are never double-counted. |
| **Codex** | `%USERPROFILE%\.codex\sessions\**\*.jsonl` | Reads per-turn deltas plus official server-side `rate_limits` (`primary` 5h and `secondary` 7d `used_percent` + `resets_at`). |
| **Antigravity (Gemini & Partner)** | `%USERPROFILE%\.gemini\antigravity\brain\*\...\transcript.jsonl` and `antigravity-ide\brain\*\...\transcript.jsonl` | Deduplicates steps across both folders by `(conversation_id, step_index)` and splits `gemini-*` models into **Antigravity (Gemini)** vs `claude-*` / `gpt-*` models into **Antigravity (Partner)**. |

### 2. Today's Tank, Fuel-Gauge Bars, Calibration & Reset Windows
- **Today's Tank (Aggregated Daily Budget):** Top summary banner blending all four staggered 7-day pools via `daily_tank_weights` in `data/config.json` (default `30%` Claude Code, `30%` Codex, `30%` Antigravity Gemini, `10%` Antigravity Partner). Displays a 10-segment daily allowance gauge counting down as you spend today, overall weighted `Week % used · % pace`, and a status pill (`SPEND MORE`, `ON TRACK`, `LOW TODAY`, `DONE TODAY`, or `SLOW DOWN`).
- **% Remaining Bars & Weekly Pace Tick Marks:** A full colored bar (`100%`) means full quota available, turning amber at `<= 35%` remaining and red at `<= 15%` remaining. Each `7d` bar includes a vertical pace tick mark showing how much of that provider's 7-day window remains—bars extending past the tick have surplus room to spend, while bars shorter than the tick are burning faster than time is passing.
- **Live vs Estimated / Calibrated:**
  - **Codex:** Uses exact server-reported `used_percent` and `resets_at` from Codex rollout logs, automatically resetting to `100%` once `resets_at` passes.
  - **Claude Code & Antigravity:** Computes weighted compute units (`input + 1.25 * cache_write + 0.1 * cache_read + 5.0 * output`) against per-pool 5h/7d ceilings in `data/config.json`. Click `⚙` -> **Calibrate** anytime to enter values from Claude `/usage` (`% used`) or Antigravity **View Usage** (`% left`).
- **Fixed Reset Windows (`_resolve_fixed_window` in `db.py`):**
  - **Anchored windows:** Respects known reset timestamps (`reset_anchors` in `data/config.json`) until the reset time passes.
  - **Fixed weekly rollovers:** Pools with `weekly_fixed: true` automatically advance 7 days at each rollover.
  - **Daily scheduled 5h triggers:** Optional `daily_5h_triggers` (e.g., `["05:05", "10:15", "15:25"]` for Claude Code) open scheduled 5-hour buckets automatically; otherwise a new 5-hour bucket starts on your first message after the previous bucket expires.
- **Usage Advisor (`✦`):** Local, zero-token, usage-only helper showing **Use first** and **Split** based on remaining 5h/7d headroom, weekly reset pace, and your preference for Claude Code when healthy (`>= 25%` 7d and `>= 20%` 5h).

## Overlay Controls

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
An MCP server injects tool schemas into every Claude Code turn even when you aren't delegating. Using a global Claude Code skill (`skills/delegate/SKILL.md` installed to `%USERPROFILE%\.claude\skills\delegate\SKILL.md`) plus a local CLI (`delegate.py`) adds near-zero idle token overhead, runs no extra background server, and works identically from Claude Code, Antigravity, or a terminal.

### Model & Effort Tiers (Configured in `.env`)
- **`--tier standard` (default):** Fast everyday workhorse models at `medium` reasoning effort — `gpt-6.2-sol` (`DELEGATE_CODEX_MODEL`) on Codex, `gemini-4-hydrogen-medium` (`DELEGATE_GEMINI_MODEL`) on Antigravity.
- **`--tier deep`:** Frontier reasoning models for hard bugs or architecture changes — `gpt-6.2-astra` (`DELEGATE_CODEX_DEEP_MODEL`) on Codex, `gemini-4-neon-medium` (`DELEGATE_GEMINI_DEEP_MODEL`) on Antigravity.
- **`--effort low|medium|high`:** Defaults to `medium` (`DELEGATE_CODEX_EFFORT` / `DELEGATE_GEMINI_EFFORT`). When overridden on Gemini, the model's `-low`/`-medium`/`-high` suffix is aligned automatically.

### Engineered Worker Prompts
Every `delegate.py run` call wraps your task in a structured prompt (`_compose_worker_prompt`) instructing the worker to:
1. Act as an autonomous principal software engineer in `--cwd`.
2. Read the project's shared `HANDOFF.md` (and optional `--plan`) and inspect real files before editing.
3. Keep edits minimal and idiomatic (or stay strictly read-only in `--mode review` with `file:line` findings).
4. Parallelize read-only lookups and use subagents on `deep` or multi-file tasks when supported, skipping subagents for 1–2 file edits.
5. Run relevant tests/checks before reporting and update `HANDOFF.md` (`<= 40` lines) while keeping stdout under 15 lines.

### Direct CLI Usage

```powershell
# Check live headroom, defaults, recommended worker, and handoff path
python delegate.py status --project my-app

# Run a delegated coding task (auto-picks codex or gemini by headroom)
python delegate.py run --cwd "C:\path\to\repo" --project my-app --worker auto --tier standard --mode write --task "Implement X and run tests"

# Deep-tier review on Codex Astra at high effort
python delegate.py run --cwd "C:\path\to\repo" --project my-app --worker codex --tier deep --effort high --mode review --task "Review auth flow"

# Initialize or inspect a project's shared handoff
python delegate.py handoff --project my-app --init
```

### Central Plans & Handoffs (`AI_PLANS_ROOT`)

```text
<AI_PLANS_ROOT>/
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
├── .env.example                  # Portable environment variable template
├── main.py                       # Single-instance entrypoint & --sync / --summary CLI
├── overlay.py                    # Frameless dark Tkinter HUD overlay, collapse & calibration
├── advisor.py                    # Local usage-only spending advisor & Today's Tank math
├── delegate.py                   # Usage-aware CLI router (Claude Code -> Codex / Antigravity)
├── tray.py                       # 64-bit Win32 system tray icon & popup menu
├── parsers.py                    # Incremental JSONL parsers for Claude, Codex, Antigravity
├── db.py                         # WAL SQLite store & fixed-window reset aggregation
├── config.py                     # .env loader, config defaults, & Windows Startup VBS
├── skills/delegate/SKILL.md      # Portable Claude Code skill template
├── install_claude_skill.ps1      # Installs skill + central plans folder + CLAUDE.md note
├── Launch AI Usage Tracker.vbs   # Silent Windows GUI launcher
├── install_task_scheduler.ps1    # Optional 15-minute Windows Task Scheduler registration
├── assets/tray_icon.ico          # Multi-size tray icon
├── docs/screenshots/             # README screenshots
└── tests/
    ├── test_parsers_and_db.py    # Parser, fixed-window, and advisor unit tests
    └── test_delegate.py          # Router, .env, model/effort, and prompt unit tests
```
