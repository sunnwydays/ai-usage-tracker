# AI Usage Tracker & Task Router

A Windows 10/11 toolkit with three parts:

1. **Usage overlay** — a taskbar HUD showing 5-hour / 7-day % remaining for **Claude Code**, **Codex**, and **Antigravity** (plus an optional **Antigravity (Partner)** card toggled off by default in `⚙`), a daily budget strip, and live **Done / Needs Input** alerts with chimes.
2. **Task queue** — runs prompts unattended on Claude, Codex or Gemini when quota, a reset, a time or another task allows.
3. **Router (`delegate.py`)** — lets Claude Code check headroom and hand tasks to Codex or Antigravity, with shared plans and handoffs.

Built on Python 3.12 (`tkinter`, `sqlite3`, `ctypes`), `Pillow` and `customtkinter`. Install with `pip install -r requirements.txt`, using the same Python that `pythonw.exe` launches.

| Overlay | Settings (`⚙`) |
| :---: | :---: |
| ![AI Usage Tracker Overlay](docs/screenshots/overlay.png) | ![Calibration and Settings Drawer](docs/screenshots/settings.png) |

| Task queue |
| :---: |
| ![Task queue window with two queued Claude tasks and the first one selected](docs/screenshots/queue.png) |

## Setup

1. Optional: `Copy-Item .env.example .env`, then set `AI_PLANS_ROOT` (default `%USERPROFILE%\Documents\ai-plans`), `CODEX_BIN` / `AGY_BIN`, and default models.
2. Install the Claude Code skill: `powershell -ExecutionPolicy Bypass -File .\install_claude_skill.ps1`. It installs `skills/delegate/SKILL.md` to `%USERPROFILE%\.claude\skills\delegate\`, creates the plans folder, and adds a note to your global `CLAUDE.md`.
3. Launch: double-click `Launch AI Usage Tracker.vbs` (or `pythonw.exe main.py`).

## Usage overlay

**Sync.** Every 5 minutes (or on **Refresh**), new or changed session logs are parsed into `data/usage.db`:

| Provider | Logs |
| --- | --- |
| Claude Code | `%USERPROFILE%\.claude\projects\**\*.jsonl` (CLI, VS Code, subagents; deduped by `message.id`) |
| Codex | `%USERPROFILE%\.codex\sessions\**\*.jsonl` (includes server-side `rate_limits`) |
| Antigravity | `%USERPROFILE%\.gemini\antigravity\brain\…` and `antigravity-ide\brain\…` transcripts; `gemini-*` models count as Gemini, `claude-*` / `gpt-*` as Partner |

**Bars.** Each bar shows % remaining, turning amber at 35% and red at 15%. The tick on each 7-day bar marks how much of the week is left: a bar past the tick has room to spare. **Today's Tank** blends the weekly pools shown (weights in `daily_tank_weights`) into one daily allowance.

**Accuracy.** Codex uses exact server-reported usage from session logs. Antigravity reads live account-wide quota via `agy usage --json` (falling back to local transcripts if unavailable); **Antigravity (Partner)** is hidden by default and can be toggled on under `⚙` → **Show Antigravity Partner**. Claude Code reads live account-wide usage from Anthropic using Claude Code's saved login (read only, never refreshed; set `live_claude` to `false` in `data/config.json` to turn it off). If that fails, it is estimated from weighted tokens against ceilings in the same file (use `⚙` → **Calibrate** from `/usage`) and automatically snaps to `0%` with the exact reset time whenever a rate-limit rejection (`quotaLimits`) is logged. Reset windows follow `reset_anchors`, `weekly_fixed` and optional `daily_5h_triggers` in the same file.

**Missing or unknown tools.** The overlay hides a tool that isn't installed. One whose usage isn't known shows `—` with the reason: **Sign in** (no saved Claude Code or Codex login), **Not used yet**, or **Unavailable**. Numbers estimated from logs are marked **est.** Only known usage counts in the tray tooltip, advice, Today's Tank and automatic worker choice.

**Advisor (`✦`).** A local, zero-token hint for which provider to **Use first** and how to **Split**, preferring Claude Code while it's healthy.

**Alerts.** Hooks (`~/.claude/hooks/claude-notify.mjs`) write per-session status that the overlay shows as `✓ DONE`, `! INPUT` or `● Working` pills, with chat titles and a distinct Windows chime per provider. Click an alert to focus that window and dismiss it; `✕` dismisses without switching. Alerts also clear on a follow-up prompt or on their own: done after 1 minute (`notify_done_minutes`), needs input after 30, and optionally on window focus (off by default). Headless and subagent runs are ignored. When the overlay is closed, the hooks play the chime themselves.

**Controls.**
- `⧉` overlay ↔ normal window · `📌` always on top · `⚙` settings · `▾` collapse · `✕` hide to tray (`Esc` too)
- Drag the header to move; double-click it to snap above the bottom-right taskbar.
- Right-click the tray icon for refresh, sound, mode, startup, data folder, restart and quit. Drag the tray icon onto the Windows 11 taskbar for one-click toggling.

## Task queue

Click **Queue** in the overlay header. Pick a project folder, worker, mode, optional model and effort, and schedule, write or load a prompt, then **Queue task**.

**Worker.** Codex, Claude, Gemini, or **Auto**, which picks an installed worker at launch from remaining quota, weekly pace and upcoming resets. Auto uses each worker's standard model from `.env`.

**Mode.**
- **Plan** — read-only or planning mode in the project folder.
- **Write** — edits the project folder directly, uncommitted changes included. Your prompt is sent exactly as written, so the worker can commit like in a normal chat.
- **Write in worktree** — runs in a fresh detached Git worktree at `HEAD`. A plan file named in the prompt is copied in if missing. Review the worktree path in **Run history** before merging.

**Schedule.**

| Option | Starts |
| --- | --- |
| In x min | After a delay (`45`, `90m`, `2h`, `1h30m`) |
| At x o'clock | At `HH:MM` (today or tomorrow) or `YYYY-MM-DD HH:MM` |
| When quota allows | As soon as quota is above the reserves |
| Next 5h reset | After the next known 5-hour reset |
| After task succeeds | When the given task ID succeeds |
| After chat finishes | When a selected running chat ends its turn (doesn't check that the work succeeded) |

**Rules.** A task starts only when both 5h and 7d remaining exceed the **Quota reserves** (0% by default). If a named worker's quota is unknown, the task is tried anyway; **Auto** only picks workers with known quota. The queue checks every 30 seconds, runs one task at a time (oldest first), and stops a run after 10 hours. Keep the PC awake and the tracker running (tray is fine). **Pause queue** blocks new launches, **Cancel task** stops a task and its repeats, and **Reschedule…** copies a past task into a new draft. Quitting stops the current run.

**Status.** The line under the window title and each task row say what the queue is doing or why a task is waiting. Windows notifications announce when a task starts, succeeds, fails, or is due but can't start.

Workers run with your local CLI sign-ins and permissions, so use trusted projects and prompts only.

### Markdown inbox

Drop a UTF-8 `.md` file into `%USERPROFILE%\.ai-usage-tracker\inbox`. The first line is JSON options; the rest is the prompt.

```md
{"cwd":"C:/projects/example","worker":"codex","mode":"review","schedule":"reset"}

Review the latest changes and list missing tests in priority order.
```

- `worker`: `auto`, `codex`, `claude` or `gemini`. `model` and `effort` need a specific worker.
- `mode`: `review` (default, = Plan), `direct` (= Write) or `write` (= worktree).
- `schedule`: `reset` (default), `available`, `once` with `start_at` (`"+2h"`, `"+90m"` or `"YYYY-MM-DD HH:MM"`), `after` with `after_id`, plus inbox-only `every_reset` and `daily` with `daily_time` (`"02:30"`).

Imported files move to `imported` (invalid ones get a `.error.txt`). Queue data, logs and worktrees live in `%USERPROFILE%\.ai-usage-tracker`.

## Router (`delegate.py`)

A skill plus a CLI costs almost no idle tokens, unlike an MCP server whose tool schemas load every turn.

- **Tiers:** `--tier standard` (default; `DELEGATE_CODEX_MODEL`, `DELEGATE_GEMINI_MODEL`) or `--tier deep` (`DELEGATE_*_DEEP_MODEL`) for hard problems.
- **Effort:** `--effort low|medium|high|xhigh|max`, default `medium`.
- **Prompt:** each run wraps the task in instructions to read `HANDOFF.md`, keep edits minimal, run checks, update the handoff, and keep output short.
- **Steering:** background runs register in the Steer Inbox (`%USERPROFILE%\.claude\steer-inbox\`), so `steer-inbox.mjs` can steer, brake, queue or send images to them.

```powershell
python delegate.py status --project my-app
python delegate.py run --cwd "C:\path\to\repo" --project my-app --worker auto --mode write --task "Implement X and run tests"
python delegate.py run --cwd "C:\path\to\repo" --project my-app --worker codex --tier deep --effort high --mode review --task "Review auth flow"
python delegate.py handoff --project my-app --init
```

Plans and handoffs live under `<AI_PLANS_ROOT>/<project>/` as `HANDOFF.md`, `plans/` and `done/`.

## Other commands

```powershell
python main.py --sync --summary                 # sync and print % remaining
pythonw.exe main.py --minimized                 # start in the tray
python -m unittest discover -s tests -v         # run tests
powershell -ExecutionPolicy Bypass -File .\install_task_scheduler.ps1   # optional 15-min background sync
```

**Start with Windows** (in `⚙` or the tray menu) adds a minimized launcher to your Startup folder.

**Start the 5h windows on time.** `install_hi_task.ps1` registers a Windows task that runs `hi.py` at 05:05, 10:15, 15:25 and 20:35, waking the PC if it's asleep. It says hi to Codex and Antigravity on cheap models and logs to `data/hi.log`. If a window is already open, that hi changes nothing. Claude uses its own cloud scheduled tasks; its times are in `daily_5h_triggers`.

## Files

| File | Role |
| --- | --- |
| `main.py` | Entry point and `--sync` / `--summary` CLI |
| `overlay.py`, `ui_theme.py`, `tray.py` | HUD, shared styling, tray icon |
| `parsers.py`, `db.py` | Log parsing and SQLite / reset-window math |
| `providers.py` | Which tools are installed and signed in, and their known quota |
| `advisor.py` | Use-first advice and Today's Tank |
| `claude_status.py` | Completion alerts, chimes, focus matching |
| `task_queue.py`, `queue_service.py`, `queue_runner.py`, `queue_window.py` | Queue store, inbox, worker runs, window |
| `delegate.py`, `skills/delegate/SKILL.md` | Router CLI and Claude Code skill |
| `hi.py`, `install_hi_task.ps1` | Scheduled hi that starts the 5h windows |
| `config.py` | `.env` loading, defaults, Startup launcher |
| `tests/` | Unit tests |
