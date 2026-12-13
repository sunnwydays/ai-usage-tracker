---
name: delegate
description: Check live usage across Claude Code, Codex, and Antigravity, and offload multi-file or heavy coding tasks to Codex or Antigravity (Gemini) via delegate.py while maintaining central handoffs.
---

# Delegate Skill (Usage-Aware Offloading & Shared Plans)

Use `{{DELEGATE_PY}}` to conserve Claude Code quota and keep cross-agent context in `{{PLANS_ROOT}}\<project>\HANDOFF.md`.

## 1. Check Usage & Handoff First

```powershell
python "{{DELEGATE_PY}}" status --project "<project>"
```

- When `offload_recommended` is true (`Claude <= 20%` on 5h or 7d), or when asked to offload / use Codex or Gemini, delegate self-contained coding or review work instead of burning Claude turns.
- Keep small 1–2 file edits or tight conversational context directly in Claude Code when Claude headroom is healthy.

## 2. Delegate Work (`codex` or `gemini` via `auto`)

```powershell
python "{{DELEGATE_PY}}" run `
  --cwd "<repo-path>" `
  --project "<project>" `
  --worker auto `
  --tier standard `
  --mode write `
  --task "<concise self-contained brief with exact file paths and acceptance checks>"
```

- **Choosing `--tier` & `--effort`:**
  - `--tier standard` (default): uses fast everyday models (`gpt-6.2-sol` on Codex, `gemini-4-hydrogen-medium` on Antigravity) at `medium` effort—best for normal features, refactors, tests, and reviews.
  - `--tier deep`: uses frontier reasoning models (`gpt-6.2-astra` on Codex, `gemini-4-neon-medium` on Antigravity) for tricky bugs, architecture changes, or multi-module problems.
  - `--effort low|medium|high`: defaults to `medium` (from `.env`). Use `high` sparingly on hard bugs.
- **Other flags:**
  - `--worker auto|codex|gemini`: `auto` picks whichever of Codex or Antigravity Gemini has more 5h/7d headroom.
  - `--mode write|review`: `write` edits files and runs checks; `review` runs read-only.
  - `--plan <path>`: optionally point to a plan file under `{{PLANS_ROOT}}\<project>\plans\`.

## 3. Shared Plans & Handoffs

- Central folder: `{{PLANS_ROOT}}\<project>\` (`HANDOFF.md`, `plans/`, `done/`).
- Workers automatically read and update `HANDOFF.md` (`<= 40` lines). After a delegated run finishes, verify `HANDOFF.md` or `git status` / `git diff` in `<repo-path>` before reporting or committing.
