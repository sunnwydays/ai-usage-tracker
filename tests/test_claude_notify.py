"""Tests for Claude Code notification hooks, claude_status helpers, and overlay HUD alerts."""

from __future__ import annotations

import copy
import gc
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_status import (
    extract_vscode_workspace_name,
    find_alerts_dismissed_by_focus,
    load_dismissed,
    read_claude_sessions,
    save_dismissed,
    summarize_claude_alerts,
    write_overlay_presence,
)
from config import DEFAULT_CONFIG
from db import UsageDB
import overlay as overlay_mod

HOOK_SCRIPT = Path(os.environ.get("USERPROFILE") or Path.home()) / ".claude" / "hooks" / "claude-notify.mjs"


def _run_hook(
    payload: dict,
    status_dir: Path,
    no_sound: bool = True,
    extra_env: dict[str, str | None] | None = None,
    mode: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["CLAUDE_STATUS_DIR"] = str(status_dir)
    if no_sound:
        env["CLAUDE_NOTIFY_NO_SOUND"] = "1"
    else:
        env.pop("CLAUDE_NOTIFY_NO_SOUND", None)
    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    cmd = ["node", str(HOOK_SCRIPT)]
    if mode:
        cmd.append(mode)
    return subprocess.run(
        cmd,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=10,
        check=True,
    )


class TestClaudeStatusAndHook(unittest.TestCase):
    def test_hook_lifecycle_multitab_normalization_and_filters(self) -> None:
        self.assertTrue(HOOK_SCRIPT.exists(), f"Missing hook script: {HOOK_SCRIPT}")
        with tempfile.TemporaryDirectory() as tmp:
            status_dir = Path(tmp)

            # 1. Subagent event (with agent_id) must be ignored
            _run_hook(
                {
                    "session_id": "sess-sub",
                    "agent_id": "agent-123",
                    "hook_event_name": "Stop",
                    "cwd": r"C:\Users\iF3LL\Documents\projA",
                },
                status_dir,
            )
            self.assertEqual(list(status_dir.glob("*.json")), [])

            # 2. UserPromptSubmit with MSYS/Git Bash cwd path
            _run_hook(
                {
                    "session_id": "tab-1",
                    "hook_event_name": "UserPromptSubmit",
                    "cwd": "/c/Users/iF3LL/Documents/code grind/vibe/ai-usage-tracker",
                },
                status_dir,
            )
            s1 = json.loads((status_dir / "tab-1.json").read_text(encoding="utf-8"))
            self.assertEqual(s1["status"], "working")
            self.assertEqual(s1["project"], "ai-usage-tracker")
            self.assertEqual(s1["seq"], 1)

            # 3. Stop on tab-1 -> done, seq increments
            _run_hook(
                {
                    "session_id": "tab-1",
                    "hook_event_name": "Stop",
                    "cwd": "/c/Users/iF3LL/Documents/code grind/vibe/ai-usage-tracker",
                },
                status_dir,
            )
            s1_done = json.loads((status_dir / "tab-1.json").read_text(encoding="utf-8"))
            self.assertEqual(s1_done["status"], "done")
            self.assertEqual(s1_done["seq"], 2)

            # 4. idle_prompt / auth_success notifications must NOT overwrite done
            _run_hook(
                {
                    "session_id": "tab-1",
                    "hook_event_name": "Notification",
                    "notification_type": "idle_prompt",
                    "message": "Claude is waiting for your input",
                    "cwd": r"C:\Users\iF3LL\Documents\code grind\vibe\ai-usage-tracker",
                },
                status_dir,
            )
            s1_after_idle = json.loads((status_dir / "tab-1.json").read_text(encoding="utf-8"))
            self.assertEqual(s1_after_idle["status"], "done")
            self.assertEqual(s1_after_idle["seq"], 2)

            # 5. Second concurrent tab enters needs_input via permission_prompt
            _run_hook(
                {
                    "session_id": "tab-2",
                    "hook_event_name": "Notification",
                    "notification_type": "permission_prompt",
                    "message": "Claude needs permission to run Bash",
                    "cwd": r"C:\Users\iF3LL\Documents\code grind\other-app",
                },
                status_dir,
            )
            s2 = json.loads((status_dir / "tab-2.json").read_text(encoding="utf-8"))
            self.assertEqual(s2["status"], "needs_input")
            self.assertEqual(s2["project"], "other-app")
            self.assertIn("permission", s2["message"])

            # 6. Stale pruning preserves _overlay.json and removes >12h old files
            write_overlay_presence(None, True, status_dir)
            stale = status_dir / "stale-session.json"
            stale.write_text(json.dumps({"session_id": "stale-session", "status": "done", "updated_at_ms": 1}), encoding="utf-8")
            old_mtime = time.time() - (13 * 3600)
            os.utime(stale, (old_mtime, old_mtime))

            _run_hook(
                {
                    "session_id": "tab-3",
                    "hook_event_name": "UserPromptSubmit",
                    "cwd": r"C:\Users\iF3LL\Documents\third-app",
                },
                status_dir,
            )
            self.assertFalse(stale.exists())
            self.assertTrue((status_dir / "_overlay.json").exists())

    def test_hook_ignores_headless_codex_and_sdk_invocations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_dir = root / "status"
            status_dir.mkdir(parents=True)

            # 1. Active Codex execution env vars -> ignored
            for env_key in ("CODEX_THREAD_ID", "CODEX_SANDBOX"):
                _run_hook(
                    {"session_id": f"codex-{env_key}", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                    status_dir,
                    extra_env={env_key: "1"},
                )
            self.assertEqual(list(status_dir.glob("*.json")), [])

            # 2. CLAUDE_NOTIFY_DISABLE=1 -> ignored
            _run_hook(
                {"session_id": "disabled-1", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                extra_env={"CLAUDE_NOTIFY_DISABLE": "1"},
            )
            self.assertEqual(list(status_dir.glob("*.json")), [])

            # 3. sdk-* entrypoint ignored; claude-vscode accepted
            _run_hook(
                {"session_id": "sdk-1", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                extra_env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"},
            )
            self.assertFalse((status_dir / "sdk-1.json").exists())

            _run_hook(
                {"session_id": "vsc-1", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                extra_env={"CLAUDE_CODE_ENTRYPOINT": "claude-vscode"},
            )
            self.assertTrue((status_dir / "vsc-1.json").exists())

            # 4. Missing transcript_path on Stop ignored; existing transcript_path accepted
            missing_tp = root / "missing.jsonl"
            _run_hook(
                {
                    "session_id": "no-persist",
                    "hook_event_name": "Stop",
                    "cwd": r"C:\Users\iF3LL\Documents\proj",
                    "transcript_path": str(missing_tp),
                },
                status_dir,
                extra_env={"CLAUDE_CODE_ENTRYPOINT": "cli"},
            )
            self.assertFalse((status_dir / "no-persist.json").exists())

            real_tp = root / "real.jsonl"
            real_tp.write_text("{}\n", encoding="utf-8")
            _run_hook(
                {
                    "session_id": "persisted",
                    "hook_event_name": "Stop",
                    "cwd": r"C:\Users\iF3LL\Documents\proj",
                    "transcript_path": str(real_tp),
                },
                status_dir,
                extra_env={"CLAUDE_CODE_ENTRYPOINT": "cli"},
            )
            self.assertTrue((status_dir / "persisted.json").exists())

            # 5. Headless claude -p parent command line ignored; interactive CLI accepted
            _run_hook(
                {"session_id": "headless-parent", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                extra_env={"CLAUDE_NOTIFY_TEST_PARENT_CMD": "claude -p --model opus --no-session-persistence"},
            )
            self.assertFalse((status_dir / "headless-parent.json").exists())

            _run_hook(
                {"session_id": "interactive-parent", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                extra_env={"CLAUDE_NOTIFY_TEST_PARENT_CMD": "claude --resume abc"},
            )
            self.assertTrue((status_dir / "interactive-parent.json").exists())

    def test_summarize_dismissal_and_retrigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status_dir = Path(tmp)
            now = 1_800_000_000.0
            now_ms = int(now * 1000)

            (status_dir / "s1.json").write_text(
                json.dumps(
                    {
                        "session_id": "s1",
                        "project": "proj-alpha",
                        "status": "done",
                        "updated_at_ms": now_ms - 10_000,
                    }
                ),
                encoding="utf-8",
            )
            (status_dir / "s2.json").write_text(
                json.dumps(
                    {
                        "session_id": "s2",
                        "project": "proj-beta",
                        "status": "needs_input",
                        "message": "Allow Edit?",
                        "updated_at_ms": now_ms - 5_000,
                    }
                ),
                encoding="utf-8",
            )
            (status_dir / "old.json").write_text(
                json.dumps(
                    {
                        "session_id": "old",
                        "project": "stale-proj",
                        "status": "done",
                        "updated_at_ms": now_ms - (5 * 3600 * 1000),
                    }
                ),
                encoding="utf-8",
            )

            sessions = read_claude_sessions(status_dir, now_ts=now)
            self.assertEqual([s["session_id"] for s in sessions], ["s2", "s1"])

            dismissed: dict[str, int] = {}
            summary = summarize_claude_alerts(sessions, dismissed, now_ts=now)
            self.assertEqual(summary["state"], "needs_input")
            self.assertEqual(summary["card_pill_text"], "! INPUT")
            self.assertEqual(summary["collapsed_text"], "! 1 Input · ✓ 1 Done")

            # Dismiss s2 -> s1 remains done
            dismissed["s2"] = now_ms - 5_000
            dismiss_file = status_dir / "_dismissed.json"
            save_dismissed(dismiss_file, dismissed, now_ts=now)
            reloaded = load_dismissed(dismiss_file)
            summary2 = summarize_claude_alerts(sessions, reloaded, now_ts=now)
            self.assertEqual(summary2["state"], "done")
            self.assertEqual(summary2["card_pill_text"], "✓ DONE")
            self.assertEqual(summary2["collapsed_text"], "✓ Done: proj-alpha")

            # Newer timestamp on s2 re-arms alert
            sessions[0]["updated_at_ms"] = now_ms
            summary3 = summarize_claude_alerts(sessions, reloaded, now_ts=now)
            self.assertEqual(summary3["state"], "needs_input")


class _DummyTray:
    def __init__(self, *args, **kwargs) -> None:
        self.last_tip = ""

    def start(self) -> None:
        pass

    def update_tooltip(self, tip: str) -> None:
        self.last_tip = tip

    def stop(self) -> None:
        pass


class TestOverlayClaudeAlerts(unittest.TestCase):
    def test_overlay_done_sound_dismiss_and_collapsed_bar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = UsageDB(root / "usage.db")
            status_dir = root / "claude-status"
            status_dir.mkdir(parents=True)
            dismissed_path = root / "claude_dismissed.json"

            # Pre-existing done session before overlay startup -> must NOT play sound on initial poll
            pre_ts = int(time.time() * 1000) - 5000
            (status_dir / "pre-tab.json").write_text(
                json.dumps(
                    {
                        "session_id": "pre-tab",
                        "project": "existing-proj",
                        "status": "done",
                        "updated_at_ms": pre_ts,
                    }
                ),
                encoding="utf-8",
            )

            cfg = copy.deepcopy(DEFAULT_CONFIG)
            cfg["roots"] = {
                "claude_projects": str(root / "empty_claude"),
                "codex_sessions": str(root / "empty_codex"),
                "antigravity_brains": [],
                "gemini_cli_tmp": str(root / "empty_gem"),
            }

            played_sounds: list[str] = []

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(
                    overlay_mod,
                    "play_notification_sound",
                    side_effect=lambda kind="done", provider="claude_code": played_sounds.append(kind) or True,
                ),
                patch.object(overlay_mod, "sync_all", return_value={"errors": [], "synced_at": int(time.time())}),
                patch.object(overlay_mod.UsageOverlayApp, "trigger_sync", lambda _self: None),
                patch.object(overlay_mod, "get_foreground_window_info", return_value=None),
            ):
                app = overlay_mod.UsageOverlayApp(
                    db=db,
                    cfg=cfg,
                    start_minimized=True,
                    claude_status_dir=status_dir,
                    dismissed_path=dismissed_path,
                )
                try:
                    # Startup should NOT chime for pre-existing session, but UI should show it
                    self.assertEqual(played_sounds, [])
                    self.assertEqual(app._claude_summary["state"], "done")
                    self.assertEqual(app.claude_status_pill.cget("text"), "✓ DONE")
                    self.assertEqual(app.root.cget("bg"), overlay_mod.ACCENT_CODEX)
                    self.assertTrue((status_dir / "_overlay.json").exists())

                    # New Stop on second tab triggers chime once
                    _run_hook(
                        {
                            "session_id": "tab-two",
                            "hook_event_name": "Stop",
                            "cwd": r"C:\Users\iF3LL\Documents\second-proj",
                        },
                        status_dir,
                    )
                    app._poll_claude_status(initial=False)
                    self.assertEqual(played_sounds, ["done"])
                    self.assertEqual(app.claude_status_pill.cget("text"), "✓ 2 DONE")
                    self.assertIn("[✓ 2 Done]", app.tray.last_tip)

                    # Polling again without new events does NOT replay sound
                    app._poll_claude_status(initial=False)
                    self.assertEqual(played_sounds, ["done"])

                    # Collapse shows collapsed_alert_bar with multi-tab summary
                    app._set_collapsed(True)
                    self.assertEqual(app.collapsed_alert_bar.winfo_manager(), "pack")
                    self.assertIn("2 Done", app.collapsed_alert_lbl.cget("text"))

                    # Expand hides collapsed_alert_bar
                    app._set_collapsed(False)
                    self.assertEqual(app.collapsed_alert_bar.winfo_manager(), "")

                    # Dismissing one tab leaves the other tab active
                    tab2_ts = app._claude_summary["alerts"][0]["updated_at_ms"]
                    tab2_sid = app._claude_summary["alerts"][0]["session_id"]
                    app._dismiss_claude_session(tab2_sid, tab2_ts)
                    self.assertEqual(app._claude_summary["state"], "done")
                    self.assertEqual(app.claude_status_pill.cget("text"), "✓ DONE")

                    # UserPromptSubmit on remaining tab auto-clears its alert -> working -> border resets
                    remaining_sid = app._claude_summary["alerts"][0]["session_id"]
                    _run_hook(
                        {
                            "session_id": remaining_sid,
                            "hook_event_name": "UserPromptSubmit",
                            "cwd": r"C:\Users\iF3LL\Documents\existing-proj",
                        },
                        status_dir,
                    )
                    app._poll_claude_status(initial=False)
                    self.assertEqual(app._claude_summary["state"], "working")
                    self.assertEqual(app.claude_status_pill.cget("text"), "● Working")
                    self.assertEqual(app.root.cget("bg"), overlay_mod.BG_OUTER)
                    app.root.update()
                finally:
                    app.quit_app()
                    del app
                    gc.collect()
                    presence = json.loads((status_dir / "_overlay.json").read_text(encoding="utf-8"))
                    self.assertIsNone(presence["pid"])

    def test_codex_and_antigravity_hooks_subagent_filter_and_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_dir = root / "claude-status"
            status_dir.mkdir(parents=True)
            ag_db_path = root / "conversation_summaries.db"

            # Create mock Antigravity conversation_summaries.db with 1 top-level and 2 subagent rows
            conn = sqlite3.connect(ag_db_path)
            conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER, parent_conversation_id TEXT)"
            )
            conn.execute("CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT)")
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('conv-top-untitled', 'Fix Audio Notifier', 0, '')"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('conv-sub-depth', 'Subtask A', 1, 'conv-top-untitled')"
            )
            conn.execute("INSERT INTO conversation_parents VALUES ('conv-sub-table', 'conv-top-untitled')")
            conn.commit()
            conn.close()

            # 1. Codex hook mode: UserPromptSubmit -> working, Stop -> done, delegated/exec ignored
            _run_hook(
                {
                    "session_id": "codex-1",
                    "hook_event_name": "UserPromptSubmit",
                    "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god",
                },
                status_dir,
                mode="codex",
                extra_env={"CLAUDE_NOTIFY_SKIP_PARENT_CHECK": "1"},
            )
            c1 = json.loads((status_dir / "codex__codex-1.json").read_text(encoding="utf-8"))
            self.assertEqual(c1["provider"], "codex")
            self.assertEqual(c1["status"], "working")

            # Delegated codex worker via STEER_AGENT_ID ignored
            _run_hook(
                {"session_id": "codex-sub", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                mode="codex",
                extra_env={"STEER_AGENT_ID": "agent-99", "CLAUDE_NOTIFY_SKIP_PARENT_CHECK": "1"},
            )
            self.assertFalse((status_dir / "codex__codex-sub.json").exists())

            # Headless codex exec parent ignored, app-server accepted
            _run_hook(
                {"session_id": "codex-exec", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                mode="codex",
                extra_env={"CLAUDE_NOTIFY_TEST_PARENT_CMD": "codex.exe exec --model gpt-6"},
            )
            self.assertFalse((status_dir / "codex__codex-exec.json").exists())

            _run_hook(
                {"session_id": "codex-app", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj-codex"},
                status_dir,
                mode="codex",
                extra_env={"CLAUDE_NOTIFY_TEST_PARENT_CMD": "codex.exe app-server --analytics-default-enabled"},
            )
            c_app = json.loads((status_dir / "codex__codex-app.json").read_text(encoding="utf-8"))
            self.assertEqual(c_app["status"], "done")
            self.assertEqual(c_app["provider"], "codex")

            # 2. Antigravity hook mode: PreInvocation stdout contract, Stop, App vs VS Code, Gemini vs Partner
            res_pre0 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "conversationId": "conv-vsc-gem",
                    "modelName": "gemini-3-pro",
                    "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity-ide\brain\conv-vsc-gem\transcript.jsonl",
                    "workspacePaths": [r"C:\Users\iF3LL\Documents\my-vsc-app"],
                },
                status_dir,
                mode="antigravity",
            )
            self.assertEqual(json.loads(res_pre0.stdout), {})
            ag1 = json.loads((status_dir / "ag__conv-vsc-gem.json").read_text(encoding="utf-8"))
            self.assertEqual(ag1["provider"], "antigravity_gemini")
            self.assertEqual(ag1["source"], "VS Code")
            self.assertEqual(ag1["status"], "working")

            # invocationNum=2 must NOT overwrite status
            res_pre2 = _run_hook(
                {
                    "hookEventName": "PreInvocation",
                    "invocationNum": 2,
                    "conversationId": "conv-vsc-gem",
                    "modelName": "gemini-3-pro",
                    "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity-ide\brain\conv-vsc-gem\transcript.jsonl",
                },
                status_dir,
                mode="antigravity",
            )
            self.assertEqual(json.loads(res_pre2.stdout), {})

            # USER_CANCELED Stop ignored for status, still emits {"decision":"stop"}
            res_cancel = _run_hook(
                {
                    "hookEventName": "Stop",
                    "terminationReason": "USER_CANCELED",
                    "fullyIdle": True,
                    "conversationId": "conv-vsc-gem",
                    "modelName": "gemini-3-pro",
                    "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity-ide\brain\conv-vsc-gem\transcript.jsonl",
                },
                status_dir,
                mode="antigravity",
            )
            self.assertEqual(json.loads(res_cancel.stdout), {"decision": "stop"})
            self.assertEqual(json.loads((status_dir / "ag__conv-vsc-gem.json").read_text(encoding="utf-8"))["status"], "working")

            # Steer-tagged delegated Antigravity run ignored, still emits {"decision":"stop"}
            res_steer = _run_hook(
                {
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "conversationId": "conv-steer",
                    "lastUserInput": "[steer:agent-1] do work",
                    "modelName": "claude-sonnet-5",
                    "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity\brain\conv-steer\transcript.jsonl",
                },
                status_dir,
                mode="antigravity",
            )
            self.assertEqual(json.loads(res_steer.stdout), {"decision": "stop"})
            self.assertFalse((status_dir / "ag__conv-steer.json").exists())

            # Subagent & untitled top-level AG sessions for SQLite filter/enrichment test
            for cid in ("conv-top-untitled", "conv-sub-depth", "conv-sub-table"):
                _run_hook(
                    {
                        "hookEventName": "Stop",
                        "terminationReason": "NO_TOOL_CALL",
                        "fullyIdle": True,
                        "conversationId": cid,
                        "modelName": "claude-opus-5",
                        "transcriptPath": rf"C:\Users\iF3LL\.gemini\antigravity\brain\{cid}\transcript.jsonl",
                    },
                    status_dir,
                    mode="antigravity",
                )

            sessions = read_claude_sessions(status_dir, ag_db_paths=[ag_db_path])
            ag_sessions = {s["conversation_id"]: s for s in sessions if s["provider"].startswith("antigravity_")}
            self.assertNotIn("conv-sub-depth", ag_sessions)
            self.assertNotIn("conv-sub-table", ag_sessions)
            self.assertIn("conv-top-untitled", ag_sessions)
            self.assertEqual(ag_sessions["conv-top-untitled"]["provider"], "antigravity_partner")
            self.assertEqual(ag_sessions["conv-top-untitled"]["source"], "App")
            self.assertEqual(ag_sessions["conv-top-untitled"]["project"], "Fix Audio Notifier")

            # 3. Overlay multi-provider cards & distinct provider chimes
            db = UsageDB(root / "usage.db")
            dismissed_path = root / "dismissed.json"
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            cfg["roots"] = {
                "claude_projects": str(root / "empty_claude"),
                "codex_sessions": str(root / "empty_codex"),
                "antigravity_brains": [],
                "gemini_cli_tmp": str(root / "empty_gem"),
            }
            played: list[tuple[str, str]] = []
            # Clean status_dir for clean overlay transition test
            for f in status_dir.glob("*.json"):
                f.unlink()

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(
                    overlay_mod,
                    "play_notification_sound",
                    side_effect=lambda kind="done", provider="claude_code": played.append((kind, provider)) or True,
                ),
                patch.object(overlay_mod, "sync_all", return_value={"errors": [], "synced_at": int(time.time())}),
                patch.object(overlay_mod.UsageOverlayApp, "trigger_sync", lambda _self: None),
                patch.object(overlay_mod, "get_foreground_window_info", return_value=None),
            ):
                app = overlay_mod.UsageOverlayApp(
                    db=db,
                    cfg=cfg,
                    start_minimized=True,
                    claude_status_dir=status_dir,
                    dismissed_path=dismissed_path,
                )
                try:
                    # Codex Stop -> lights Codex card & plays codex chime
                    _run_hook(
                        {"session_id": "cx-1", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\codex-repo"},
                        status_dir,
                        mode="codex",
                        extra_env={"CLAUDE_NOTIFY_SKIP_PARENT_CHECK": "1"},
                    )
                    app._poll_claude_status(initial=False)
                    self.assertEqual(played[-1], ("done", "codex"))
                    self.assertEqual(app._cards["codex"]["status_pill"].cget("text"), "✓ DONE")
                    self.assertEqual(app._cards["claude_code"]["status_pill"].winfo_manager(), "")

                    # Antigravity VS Code Stop -> lights antigravity_gemini card with (VS Code) & plays AG chime
                    _run_hook(
                        {
                            "hookEventName": "Stop",
                            "terminationReason": "NO_TOOL_CALL",
                            "fullyIdle": True,
                            "conversationId": "ag-vsc-1",
                            "modelName": "gemini-3-pro",
                            "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity-ide\brain\ag-vsc-1\transcript.jsonl",
                            "workspacePaths": [r"C:\Users\iF3LL\Documents\ag-repo"],
                        },
                        status_dir,
                        mode="antigravity",
                    )
                    app._poll_claude_status(initial=False)
                    self.assertEqual(played[-1], ("done", "antigravity_gemini"))
                    self.assertEqual(app._cards["antigravity_gemini"]["status_pill"].cget("text"), "✓ DONE")

                    # Collapsed bar summarizes multiple providers
                    app._set_collapsed(True)
                    self.assertIn("2 Done: Codex, AG", app.collapsed_alert_lbl.cget("text"))

                    # Dismissing Codex pill leaves Antigravity alert intact
                    app._dismiss_provider_alerts("codex")
                    self.assertEqual(app._cards["codex"]["status_pill"].winfo_manager(), "")
                    self.assertEqual(app._cards["antigravity_gemini"]["status_pill"].cget("text"), "✓ DONE")
                    self.assertIn("AG (VS Code): ag-repo", app.collapsed_alert_lbl.cget("text"))
                    app.root.update()
                finally:
                    app.quit_app()
                    del app
                    gc.collect()

    def test_30_min_ttl_and_focus_matching_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status_dir = Path(tmp)
            now = 1_800_000_000.0
            now_ms = int(now * 1000)

            (status_dir / "fresh.json").write_text(
                json.dumps({"session_id": "fresh", "project": "p1", "status": "done", "updated_at_ms": now_ms - 29 * 60 * 1000}),
                encoding="utf-8",
            )
            (status_dir / "expired.json").write_text(
                json.dumps({"session_id": "expired", "project": "p2", "status": "done", "updated_at_ms": now_ms - 31 * 60 * 1000}),
                encoding="utf-8",
            )
            sessions = read_claude_sessions(status_dir, now_ts=now)
            self.assertEqual([s["session_id"] for s in sessions], ["fresh"])

        self.assertEqual(extract_vscode_workspace_name("Plan 98… - ai-tutor-god - Visual Studio Code"), "ai-tutor-god")
        self.assertEqual(extract_vscode_workspace_name("ai-usage-tracker - Visual Studio Code"), "ai-usage-tracker")
        self.assertEqual(
            extract_vscode_workspace_name("MyApp (Workspace) [WSL: Ubuntu] - Visual Studio Code - Insiders"),
            "MyApp",
        )
        self.assertIsNone(extract_vscode_workspace_name("Visual Studio Code"))
        self.assertIsNone(extract_vscode_workspace_name("Claude Code Completion"))

        ts_ms = 1_800_000_000_000
        alerts = [
            {
                "session_id": "ag-app",
                "provider": "antigravity_gemini",
                "source": "App",
                "project": "ai-usage-tracker",
                "cwd": r"C:\Users\iF3LL\Documents\code grind\vibe\ai-usage-tracker",
                "status": "done",
                "updated_at_ms": ts_ms,
            },
            {
                "session_id": "ag-vsc",
                "provider": "antigravity_partner",
                "source": "VS Code",
                "project": "ai-tutor-god",
                "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god",
                "status": "done",
                "updated_at_ms": ts_ms,
            },
            {
                "session_id": "claude-sub",
                "provider": "claude_code",
                "source": "",
                "project": "frontend",
                "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god\frontend",
                "status": "done",
                "updated_at_ms": ts_ms,
            },
            {
                "session_id": "codex-other",
                "provider": "codex",
                "source": "",
                "project": "ulti-viewer",
                "cwd": r"C:\Users\iF3LL\Documents\code grind\vibe\ulti-viewer",
                "status": "done",
                "updated_at_ms": ts_ms,
            },
        ]

        # Switching to Antigravity.exe dismisses ONLY Antigravity App alert
        ag_fg = {"hwnd": 10, "pid": 100, "exe_name": "antigravity.exe", "title": "Session"}
        self.assertEqual(
            [s["session_id"] for s in find_alerts_dismissed_by_focus(alerts, ag_fg, None, True)],
            ["ag-app"],
        )

        # Switching to VS Code for ai-tutor-god dismisses ag-vsc and claude-sub (parent folder match), NOT ulti-viewer
        vsc_fg = {"hwnd": 20, "pid": 200, "exe_name": "code.exe", "title": "Plan 98 - ai-tutor-god - Visual Studio Code"}
        self.assertEqual(
            [s["session_id"] for s in find_alerts_dismissed_by_focus(alerts, vsc_fg, None, True)],
            ["ag-vsc", "claude-sub"],
        )

        # Away-from-desk guard: fg_changed=False and last_input_ms older than alert -> no dismissal
        self.assertEqual(
            find_alerts_dismissed_by_focus(alerts, vsc_fg, ts_ms - 5000, False),
            [],
        )
        # Once user interacts inside that window (last_input_ms >= ts_ms + 500) -> dismisses matching alerts
        self.assertEqual(
            [s["session_id"] for s in find_alerts_dismissed_by_focus(alerts, vsc_fg, ts_ms + 1000, False)],
            ["ag-vsc", "claude-sub"],
        )

    def test_overlay_focus_auto_dismiss_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_dir = root / "claude-status"
            status_dir.mkdir(parents=True)
            db = UsageDB(root / "usage.db")
            dismissed_path = root / "dismissed.json"
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            cfg["roots"] = {
                "claude_projects": str(root / "empty_claude"),
                "codex_sessions": str(root / "empty_codex"),
                "antigravity_brains": [],
                "gemini_cli_tmp": str(root / "empty_gem"),
            }

            fg_state: dict[str, object] = {
                "info": {"hwnd": 1, "pid": 10, "exe_name": "explorer.exe", "title": "Desktop"},
                "last_input": int(time.time() * 1000),
            }

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(overlay_mod, "play_notification_sound", return_value=True),
                patch.object(overlay_mod, "sync_all", return_value={"errors": [], "synced_at": int(time.time())}),
                patch.object(overlay_mod.UsageOverlayApp, "trigger_sync", lambda _self: None),
                patch.object(overlay_mod, "get_foreground_window_info", side_effect=lambda: fg_state["info"]),
                patch.object(overlay_mod, "get_last_input_epoch_ms", side_effect=lambda: fg_state["last_input"]),
            ):
                app = overlay_mod.UsageOverlayApp(
                    db=db,
                    cfg=cfg,
                    start_minimized=True,
                    claude_status_dir=status_dir,
                    dismissed_path=dismissed_path,
                )
                try:
                    _run_hook(
                        {"session_id": "cl-tutor", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god"},
                        status_dir,
                    )
                    _run_hook(
                        {"session_id": "cl-ulti", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\code grind\vibe\ulti-viewer"},
                        status_dir,
                    )
                    _run_hook(
                        {
                            "hookEventName": "Stop",
                            "terminationReason": "NO_TOOL_CALL",
                            "fullyIdle": True,
                            "conversationId": "ag-app-1",
                            "modelName": "gemini-3-pro",
                            "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity\brain\ag-app-1\transcript.jsonl",
                            "workspacePaths": [r"C:\Users\iF3LL\Documents\code grind\vibe\ai-usage-tracker"],
                        },
                        status_dir,
                        mode="antigravity",
                    )

                    app._poll_claude_status(initial=False)
                    self.assertEqual(app._cards["claude_code"]["status_pill"].cget("text"), "✓ 2 DONE")
                    self.assertEqual(app._cards["antigravity_gemini"]["status_pill"].cget("text"), "✓ DONE")

                    # Switch to VS Code for ulti-viewer -> ONLY cl-ulti clears; cl-tutor & ag-app-1 stay
                    fg_state["info"] = {"hwnd": 2, "pid": 20, "exe_name": "code.exe", "title": "Claude Code - ulti-viewer - Visual Studio Code"}
                    app._poll_claude_status(initial=False)
                    self.assertEqual(app._cards["claude_code"]["status_pill"].cget("text"), "✓ DONE")
                    self.assertEqual(app._provider_summaries["claude_code"]["alerts"][0]["project"], "ai-tutor-god")
                    self.assertEqual(app._cards["antigravity_gemini"]["status_pill"].cget("text"), "✓ DONE")

                    # Switch to Antigravity.exe -> ag-app-1 clears; cl-tutor stays
                    fg_state["info"] = {"hwnd": 3, "pid": 30, "exe_name": "antigravity.exe", "title": "Antigravity"}
                    app._poll_claude_status(initial=False)
                    self.assertEqual(app._cards["antigravity_gemini"]["status_pill"].winfo_manager(), "")
                    self.assertEqual(app._cards["claude_code"]["status_pill"].cget("text"), "✓ DONE")
                    app.root.update()
                finally:
                    app.quit_app()
                    del app
                    gc.collect()


if __name__ == "__main__":
    unittest.main()
