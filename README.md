# AI Usage Tracker & Task Router

A lightweight Windows 10/11 toolkit with two parts:

1. **Taskbar Usage Overlay (`main.py` / `overlay.py` / `tray.py` / `advisor.py` / `claude_status.py`):** Shows a compact **Today's Tank** daily budget strip, weekly pace tick marks, **5-hour / 7-day % remaining** across **Claude Code**, **Codex**, **Antigravity (Gemini)**, and **Antigravity (Partner)**, plus live **Done / Needs Input** completion alerts and Windows chimes with DPI-aware sizing and a toggleable usage-only advisor (`✦`).
2. **General Programmer Router (`delegate.py` + `skills/delegate/SKILL.md`):** Lets **Claude Code** (your main home base) check live headroom and offload coding or review tasks to **Codex** (`codex.exe`) or **Antigravity** (`agy.exe`), while keeping shared plans and handoffs in one central folder configured via `.env`.

Built with Python 3.12 stdlib (`tkinter`, `sqlite3`, `ctypes` Win32 tray) `Pillow` for tray icon generation, and `customtkinter` for the rounded dark UI. Install them with `pip install -r requirements.txt` (use the same Python that `pythonw.exe` launches).

## Screenshots

| Compact HUD Overlay | Calibration & Settings (`⚙`) |
| :---: | :---: |
| ![AI Usage Tracker Overlay](docs/screenshots/overlay.png) | ![Calibration and Settings Drawer](docs/screenshots/settings.png) |

| Task Queue Window |
| :---: |
| ![Task queue window with two queued Claude tasks and the first one selected](docs/screenshots/queue.png) |

*The task queue: add a task, set quota reserves, and follow queued tasks and run history.*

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
Every **5 minutes** (`refresh_seconds: 300`, or immediately when clicking **Refresh** in Settings), the background sync worker checks `(mtime, size)` of local session logs and parses only new or modified files into a local SQLite database (`data/usage.db` in WAL mode).

| Provider | Local Log Source | How It Is Parsed |
| --- | --- | --- |
| **Claude Code** | `%USERPROFILE%\.claude\projects\**\*.jsonl` | Includes CLI, VS Code extension, and `subagents/` logs; deduplicates streaming chunks by `message.id` so turns are never double-counted. |
| **Codex** | `%USERPROFILE%\.codex\sessions\**\*.jsonl` | Reads per-turn deltas plus official server-side `rate_limits` (`primary` 5h and `secondary` 7d `used_percent` + `resets_at`). |
| **Antigravity (Gemini & Partner)** | `%USERPROFILE%\.gemini\antigravity\brain\*\...\transcript.jsonl` and `antigravity-ide\brain\*\...\transcript.jsonl` | Deduplicates steps across both folders by `(conversation_id, step_index)` and splits `gemini-*` models into **Antigravity (Gemini)** vs `claude-*` / `gpt-*` models into **Antigravity (Partner)**. |

### 2. Today's Tank, Fuel-Gauge Bars, Calibration & Reset Windows
- **Today's Tank (Aggregated Daily Budget):** Compact single-row summary strip blending all four staggered 7-day pools via `daily_tank_weights` in `data/config.json` (default `30%` Claude Code, `30%` Codex, `30%` Antigravity Gemini, `10%` Antigravity Partner). Displays today's remaining daily allowance percentage (`100% left`, `0%`, or `-N%` when overspent) alongside `Wk % used / % pace`.
- **% Remaining Bars & Weekly Pace Tick Marks:** A full colored bar (`100%`) means full quota available, turning amber at `<= 35%` remaining and red at `<= 15%` remaining. Each `7d` bar includes a vertical pace tick mark showing how much of that provider's 7-day window remains—bars extending past the tick have surplus room to spend, while bars shorter than the tick are burning faster than time is passing.
- **Live vs Estimated / Calibrated:**
  - **Codex:** Uses exact server-reported `used_percent` and `resets_at` from Codex rollout logs, automatically resetting to `100%` once `resets_at` passes.
  - **Claude Code & Antigravity:** Computes weighted compute units (`input + 1.25 * cache_write + 0.1 * cache_read + 5.0 * output`) against per-pool 5h/7d ceilings in `data/config.json`. Click `⚙` -> **Calibrate** anytime to enter values from Claude `/usage` (`% used`) or Antigravity **View Usage** (`% left`).
- **Fixed Reset Windows (`_resolve_fixed_window` in `db.py`):**
  - **Anchored windows:** Respects known reset timestamps (`reset_anchors` in `data/config.json`) until the reset time passes.
  - **Fixed weekly rollovers:** Pools with `weekly_fixed: true` automatically advance 7 days at each rollover.
  - **Daily scheduled 5h triggers:** Optional `daily_5h_triggers` (e.g., `["05:05", "10:15", "15:25"]` for Claude Code) open scheduled 5-hour buckets automatically; otherwise a new 5-hour bucket starts on your first message after the previous bucket expires.
- **Usage Advisor:** Local, zero-token, usage-only helper showing **Use first** and **Split** based on remaining 5h/7d headroom, weekly reset pace, and your preference for Claude Code when healthy (`>= 25%` 7d and `>= 20%` 5h).

### 3. Live Completion Alerts, Chimes & Focus Auto-Dismissal (`claude_status.py`)
The overlay polls per-session status files in `%USERPROFILE%\.claude\claude-status\` every 600ms via `root.after` to show live turn completion across all four cards:
- **Multi-Provider Coverage & Distinct Subtle Chimes:**
  - **Claude Code:** `Windows Notify Messaging.wav`
  - **Codex (VS Code & CLI):** `Windows Notify Calendar.wav`
  - **Antigravity (Standalone App & VS Code Extension):** `Windows Notify Email.wav`
  - **Needs Input / Permission (any provider):** `Windows Notify System Generic.wav`
- **HUD Indicators, Chat Titles & Click-to-Focus:** Shows `✓ DONE`, `! INPUT`, or `● Working` pills on each provider card, emerald/amber card stripe and outer HUD border highlights, clickable per-tab rows (with chat titles from Claude Code JSONL `custom-title`/`ai-title`, Codex `session_index.jsonl`/`state_*.sqlite`, and Antigravity `conversation_summaries.db`, plus `(App)` / `(VS Code)` tags for Antigravity), and a unified alert strip when the overlay is collapsed (`▾`). Clicking an alert row, status pill, or collapsed alert strip brings that task's window into focus and dismisses the notification (clicking `✕` dismisses without switching windows).
- **Auto-Clear & Optional Focus Dismissal:**
  - By default, notifications stay visible until you click them (or click `✕`), submit a follow-up prompt in that tab/chat, or **30 minutes** pass (`notify_ttl_minutes: 30` in `data/config.json`).
  - **Window focus auto-dismissal (opt-in, off by default):** Toggle **Auto-dismiss on window focus** in `⚙` (`notify_auto_dismiss_on_focus: false` in `data/config.json`) to automatically clear alerts when you switch to `Antigravity.exe` or the matching VS Code workspace window (with an away-from-desk idle guard; disabled by default so there is zero background window polling).
- **Zero Double-Play & Subagent Filtering:** `_overlay.json` coordinates sound playback so the overlay plays chimes via `winsound` while running and hooks (`~/.claude/hooks/claude-notify.mjs`, wired in `~/.claude/settings.json`, `~/.codex/hooks.json`, and `~/.gemini/config/hooks.json`) fall back to a hidden PowerShell player only when the overlay is closed. Headless/delegated runs (`claude -p`, `codex exec`, `STEER_AGENT_ID`, `[steer:...]`) and Antigravity subagents (`conversation_summaries.db`) are filtered out automatically.

## Overlay Controls

- **Pin on Windows 11 Taskbar:** Click the `^` overflow chevron near the clock and drag the dark 3-bar icon directly onto the taskbar for one-click toggling.
- **Header Buttons:**
  - `⧉` — Toggle between the all-desktops overlay and a single-desktop window with a taskbar icon and Alt+Tab.
  - `📌` — Toggle Always on Top.
  - `⚙` — Open **Show Use First advisor**, **Refresh**, the opacity slider, **Completion sound** (+ **Test**), **Auto-dismiss on window focus**, **Start with Windows**, **Snap Corner**, and **Calibrate**.
  - `▾` / `▴` — Collapse / expand down to just the 44px header bar (plus a compact alert strip when notifications are active).
  - `✕` — Hide to taskbar tray (`Esc` also hides in overlay mode; left-click tray icon toggles back).
- **Move / Snap:** Drag the header bar anywhere; double-click the header (or click **Snap Corner** in `⚙`) to dock above the bottom-right taskbar.
- **Right-Click Tray Menu:** Show/Hide Overlay (or Window), Refresh Now, Show Usage Advisor, Completion Sound, Overlay Mode, Always on Top, Start with Windows, Open Data Folder, Quit.
- **Start with Windows:** Toggle in `⚙` or the tray menu to manage `AIUsageTracker.vbs` in `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\` (starts minimized via `--minimized`).

## Overnight task queue

Open **Queue** in the overlay header. Choose a project folder, worker, and mode. Type a prompt or load a Markdown file, choose a schedule, then click **Queue task**. An empty model field uses that worker's standard model from `.env`.

Choose **Auto** to let the usage advisor pick Claude, Codex, or Gemini at launch. It checks installed CLIs and both reserves, then weighs remaining usage, weekly pace, upcoming resets, and the existing preference for healthy Claude usage. Each run uses the selected worker's standard model. Run history records the choice. Pick a specific worker to pin a provider or model.

For Auto reset schedules, the earliest known 5-hour reset among installed providers triggers a fresh selection. **Every 5h reset** can therefore run several times within five hours. If no worker qualifies, the task waits. A failed launch is recorded without retrying the prompt on another provider.

| Schedule | Behavior |
| --- | --- |
| When quota allows | Runs once after a successful usage refresh with enough quota. |
| Start once | Leave **In 2 hours** checked for a delay from submission, or uncheck it and enter a future local date and time in `YYYY-MM-DD HH:MM` format. |
| Next 5h reset | Waits for the next known window end. If the tracker has no reset time yet, it waits until one is observed. |
| Every 5h reset | Repeats once per observed reset. |
| Daily | Runs at the chosen local time. Missed runs catch up once. |
| After task succeeds | Enter the earlier task's ID. Any successful run of that task unlocks this one. |
| After chat finishes | Select a running chat by provider, project, and session ID. Its next completion unlocks this task once, subject to pause and quota checks. |

To reuse a cancelled or finished task, select it in **Tasks** and click **Reschedule…**. Review the new draft and click **Queue task**. The original stays in history. **Start once** waits for the chosen time independently of chat activity. A paused queue, sleeping PC, busy worker, or low quota can delay the start. Markdown tasks accept `"schedule":"once","start_at":"+2h"` or a local date and time in `start_at`.

For example, select **Codex** and **After chat finishes**, then pick the Claude chat working on the previous plan. The tracker listens to the same local `Stop` hook that powers the overlay. A permission request, disappearing chat, or another tab finishing won't release the task. A stop means the turn ended. Background commands may still be running. It doesn't verify the work succeeded or was committed. Keep the tracker running so it sees the event before another turn overwrites it. On restart it checks retained completion records.

Keep the PC awake and the tracker running. Minimizing to the tray works. The tracker checks for due tasks every 30 seconds and refreshes usage before starting one. It runs one eligible task at a time, oldest first.

Both 5-hour and weekly remaining percentages must exceed the reserves (20% each by default). These checks govern starts. A running task can consume more than the reserve. Codex requires a recorded quota snapshot. Claude and Gemini use the overlay's estimates. Choose **Daily** to target a specific clock time.

**Review** asks the worker to inspect the selected folder in its read-only or planning mode. **Write** starts a new detached Git worktree at the repository's committed HEAD at launch. If the prompt names a local file such as `plans/110_story_by_default.md` or `plans\110_story_by_default.md`, the runner copies that file when absent from the checkout. Other uncommitted edits and previous tasks' worktrees are excluded. Review the worktree shown in **Run history** before integrating changes. **Write in folder** (`"mode":"direct"`) skips the worktree and edits the project folder itself, uncommitted changes included; it doesn't need Git. Use only trusted projects and prompts. Workers use your local CLI sign-ins and permissions.

**Pause queue** blocks new launches. **Cancel task** stops the selected task, including future repeats. Quitting stops the current run. Interrupted work requires review and manual resubmission. Runs time out after 10 minutes. The optional Windows sync job does not launch workers or wake the computer.

### Drop a Markdown task

Create `%USERPROFILE%\.ai-usage-tracker\inbox` and move a completed UTF-8 `.md` file into it. The first line must be a JSON object. The rest is the prompt.

```md
{"cwd":"C:/projects/example","worker":"codex","mode":"review","schedule":"reset"}

Review the latest changes and list missing tests in priority order.
```

Use `"worker":"auto"` or choose `codex`, `claude`, or `gemini`. Modes are `review`, `write`, and `direct`. The defaults are `review` and `reset`. Other schedules are `available`, `every_reset`, `daily` with `"daily_time":"02:30"`, and `after` with `"after_id":1`. Optional `model` requires a specific worker.

Files in this inbox can launch tasks automatically. Keep it private. Originals move to `imported` with an adjacent `.error.txt` for invalid files. Prompts, results, logs, and worktrees remain locally in `%USERPROFILE%\.ai-usage-tracker` under `queue.db` and `runs`.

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

### Background Runs & Live Steering (Steer Inbox)
Background `delegate.py run` calls automatically register in the shared Steer Inbox (`%USERPROFILE%\.claude\steer-inbox\`) alongside Claude Code subagents, letting you send live **steer**, **--brake**, **--queue**, or **--image** updates to running Codex or Antigravity workers mid-task via `steer-inbox.mjs`.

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
├── overlay.py                    # Frameless dark Tkinter HUD overlay, alerts & calibration
├── claude_status.py              # Multi-provider status reader, chimes & focus matching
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
    ├── test_delegate.py          # Router, .env, model/effort, and prompt unit tests
    └── test_claude_notify.py     # Lifecycle hook, chime, TTL, and focus-dismiss tests
```
