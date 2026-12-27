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
    extract_editor_workspace_name,
    extract_vscode_workspace_name,
    find_alerts_dismissed_by_focus,
    find_window_for_session,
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
                extra_env={"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_NOTIFY_TEST_PARENT_CMD": "claude -p --model opus --no-session-persistence"},
            )
            self.assertFalse((status_dir / "headless-parent.json").exists())

            _run_hook(
                {"session_id": "interactive-parent", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\proj"},
                status_dir,
                extra_env={"CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_NOTIFY_TEST_PARENT_CMD": "claude --resume abc"},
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

                    # A different project can be working while completion alerts are visible.
                    working_path = status_dir / "working-tab.json"
                    working_path.write_text(
                        json.dumps(
                            {
                                "session_id": "working-tab",
                                "project": "working-proj",
                                "status": "working",
                                "updated_at_ms": int(time.time() * 1000),
                            }
                        ),
                        encoding="utf-8",
                    )
                    app._poll_claude_status(initial=False)
                    self.assertEqual(app.claude_status_pill.cget("text"), "● Working")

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
                    self.assertEqual(app.claude_status_pill.cget("text"), "● Working")
                    self.assertEqual(len(app._cards["claude_code"]["alerts_frame"].winfo_children()), 2)
                    self.assertEqual(app.root.cget("bg"), overlay_mod.ACCENT_CODEX)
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

                    working_path.unlink()
                    app._poll_claude_status(initial=False)
                    self.assertEqual(app.claude_status_pill.cget("text"), "✓ 2 DONE")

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

    def test_alert_ttl_and_focus_matching_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status_dir = Path(tmp)
            now = 1_800_000_000.0
            now_ms = int(now * 1000)

            (status_dir / "fresh.json").write_text(
                json.dumps({"session_id": "fresh", "project": "p1", "status": "needs_input", "updated_at_ms": now_ms - 29 * 60 * 1000}),
                encoding="utf-8",
            )
            (status_dir / "expired.json").write_text(
                json.dumps({"session_id": "expired", "project": "p2", "status": "done", "updated_at_ms": now_ms - 61 * 1000}),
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

        # The extension's chats are labelled "App" too, so their own VS Code window dismisses them
        tracker_fg = {"hwnd": 21, "pid": 200, "exe_name": "code.exe", "title": "main.py - ai-usage-tracker - Visual Studio Code"}
        self.assertEqual(
            [s["session_id"] for s in find_alerts_dismissed_by_focus(alerts, tracker_fg, None, True)],
            ["ag-app"],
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
            cfg["notify_auto_dismiss_on_focus"] = True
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

    def test_ag_title_enrichment_and_find_window_for_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_dir = root / "claude-status"
            status_dir.mkdir(parents=True)
            ag_db_path = root / "conversation_summaries.db"

            conn = sqlite3.connect(ag_db_path)
            conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER, parent_conversation_id TEXT)"
            )
            conn.execute("CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT)")
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('conv-named-ws', 'Task Notification Window Focus', 0, '')"
            )
            conn.commit()
            conn.close()

            _run_hook(
                {
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "conversationId": "conv-named-ws",
                    "modelName": "gemini-3-pro",
                    "transcriptPath": r"C:\Users\iF3LL\.gemini\antigravity\brain\conv-named-ws\transcript.jsonl",
                    "workspacePaths": [r"C:\Users\iF3LL\Documents\code grind\vibe\ai-usage-tracker"],
                },
                status_dir,
                mode="antigravity",
            )
            sessions = read_claude_sessions(status_dir, ag_db_paths=[ag_db_path])
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["project"], "ai-usage-tracker")
            self.assertEqual(sessions[0]["title"], "Task Notification Window Focus")

        self.assertEqual(extract_editor_workspace_name("main.py - my-app - Cursor", "cursor.exe"), "my-app")
        self.assertEqual(extract_editor_workspace_name("app.ts - other - Windsurf", "windsurf.exe"), "other")
        self.assertIsNone(extract_editor_workspace_name("my-app - Visual Studio Code", "notepad.exe"))

        windows = [
            {"hwnd": 101, "pid": 1, "exe_name": "code.exe", "title": "Claude Code - ai-tutor-god - Visual Studio Code", "minimized": False},
            {"hwnd": 102, "pid": 2, "exe_name": "code - insiders.exe", "title": "App (Workspace) [WSL] - other-app - Visual Studio Code - Insiders", "minimized": True},
            {"hwnd": 103, "pid": 3, "exe_name": "cursor.exe", "title": "index.ts - cursor-proj - Cursor", "minimized": False},
            {"hwnd": 104, "pid": 4, "exe_name": "windowsterminal.exe", "title": "Claude Code - cli-repo", "minimized": False},
            {"hwnd": 105, "pid": 5, "exe_name": "pwsh.exe", "title": "Codex", "minimized": False},
            {"hwnd": 106, "pid": 6, "exe_name": "antigravity.exe", "title": "Unrelated Tab", "minimized": False},
            {"hwnd": 107, "pid": 7, "exe_name": "antigravity.exe", "title": "Task Notification Window ...", "minimized": True},
        ]

        # Exact VS Code match vs parent-folder match (minimized Insiders window still matches)
        self.assertEqual(
            find_window_for_session(
                {
                    "provider": "claude_code",
                    "project": "frontend",
                    "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god\frontend",
                },
                windows,
            )["hwnd"],
            101,
        )
        self.assertEqual(
            find_window_for_session(
                {
                    "provider": "codex",
                    "project": "other-app",
                    "cwd": r"C:\Users\iF3LL\Documents\other-app",
                },
                windows,
            )["hwnd"],
            102,
        )

        # Cursor / Windsurf workspace match
        self.assertEqual(
            find_window_for_session(
                {"provider": "claude_code", "project": "cursor-proj", "cwd": r"C:\work\cursor-proj"},
                windows,
            )["hwnd"],
            103,
        )

        # Terminal match by project name vs provider keyword fallback
        self.assertEqual(
            find_window_for_session(
                {"provider": "claude_code", "project": "cli-repo", "cwd": r"C:\work\cli-repo"},
                windows,
            )["hwnd"],
            104,
        )
        self.assertEqual(
            find_window_for_session(
                {"provider": "codex", "project": "unknown-term-proj", "cwd": r"C:\work\unknown-term-proj"},
                windows,
            )["hwnd"],
            105,
        )

        # Antigravity App matches truncated title over earlier unrelated antigravity.exe window
        self.assertEqual(
            find_window_for_session(
                {
                    "provider": "antigravity_gemini",
                    "source": "App",
                    "project": "ai-usage-tracker",
                    "title": "Task Notification Window Focus",
                },
                windows,
            )["hwnd"],
            107,
        )
        # Antigravity App falls back to Z-order first antigravity.exe if active tab differs
        self.assertEqual(
            find_window_for_session(
                {
                    "provider": "antigravity_partner",
                    "source": "App",
                    "project": "Some Background Chat",
                    "title": "Some Background Chat",
                },
                windows,
            )["hwnd"],
            106,
        )
        # "App" can also mean the VS Code extension: its folder's window beats an unrelated app window,
        # but not one showing the chat, and an unrelated VS Code window never matches
        ag_ext = {
            "provider": "antigravity_gemini",
            "source": "App",
            "project": "ai-tutor-god",
            "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god",
            "title": "Explain rotations",
        }
        self.assertEqual(find_window_for_session(ag_ext, windows)["hwnd"], 101)
        self.assertEqual(find_window_for_session({**ag_ext, "title": "Task Notification Window Focus"}, windows)["hwnd"], 107)
        self.assertIsNone(find_window_for_session({**ag_ext, "project": "nope", "cwd": r"C:\nope"}, windows[:5]))
        # Strict source separation: AG VS Code picks code.exe, AG CLI picks terminal
        self.assertEqual(
            find_window_for_session(
                {
                    "provider": "antigravity_gemini",
                    "source": "VS Code",
                    "project": "ai-tutor-god",
                    "cwd": r"C:\Users\iF3LL\Documents\code grind\ai-tutor-god",
                },
                windows,
            )["hwnd"],
            101,
        )
        self.assertEqual(
            find_window_for_session(
                {
                    "provider": "antigravity_gemini",
                    "source": "CLI",
                    "project": "cli-repo",
                    "cwd": r"C:\work\cli-repo",
                },
                windows,
            )["hwnd"],
            104,
        )
        # No matching window returns None
        self.assertIsNone(
            find_window_for_session(
                {"provider": "antigravity_gemini", "source": "VS Code", "project": "nope", "cwd": r"C:\nope"},
                windows,
            )
        )
        self.assertIsNone(
            find_window_for_session(
                {"provider": "claude_code", "project": "nope", "cwd": r"C:\nope"},
                [w for w in windows if w["exe_name"] in ("antigravity.exe", "cursor.exe")],
            )
        )

    def test_overlay_click_notification_focuses_and_dismisses(self) -> None:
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

            focused_sessions: list[dict] = []

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(overlay_mod, "play_notification_sound", return_value=True),
                patch.object(overlay_mod, "sync_all", return_value={"errors": [], "synced_at": int(time.time())}),
                patch.object(overlay_mod.UsageOverlayApp, "trigger_sync", lambda _self: None),
                patch.object(overlay_mod, "get_foreground_window_info", return_value=None),
                patch.object(
                    overlay_mod,
                    "focus_session_window",
                    side_effect=lambda sess, windows=None: focused_sessions.append(dict(sess)) or True,
                ),
            ):
                app = overlay_mod.UsageOverlayApp(
                    db=db,
                    cfg=cfg,
                    start_minimized=True,
                    claude_status_dir=status_dir,
                    dismissed_path=dismissed_path,
                )
                try:
                    app.root.attributes("-alpha", 0.0)
                    app.root.deiconify()
                    _run_hook(
                        {"session_id": "cl-1", "hook_event_name": "Stop", "cwd": r"C:\work\proj-one"},
                        status_dir,
                    )
                    _run_hook(
                        {"session_id": "cl-2", "hook_event_name": "Stop", "cwd": r"C:\work\proj-two"},
                        status_dir,
                    )
                    _run_hook(
                        {"session_id": "cx-1", "hook_event_name": "Stop", "cwd": r"C:\work\proj-codex"},
                        status_dir,
                        mode="codex",
                        extra_env={"CLAUDE_NOTIFY_SKIP_PARENT_CHECK": "1"},
                    )
                    app._poll_claude_status(initial=False)
                    app.root.update()

                    # 1. Clicking alert row text focuses that exact session and dismisses it
                    rows = app.claude_alerts_frame.winfo_children()
                    self.assertEqual(len(rows), 2)
                    first_row_children = rows[0].winfo_children()
                    first_text_lbl = first_row_children[1]
                    first_text_lbl.event_generate("<Button-1>", x=2, y=2)
                    app.root.update()

                    self.assertEqual(len(focused_sessions), 1)
                    self.assertEqual(len(app._provider_summaries["claude_code"]["alerts"]), 1)

                    # 2. Clicking row close '✕' dismisses WITHOUT calling focus_session_window
                    remaining_rows = app.claude_alerts_frame.winfo_children()
                    close_lbl = remaining_rows[0].winfo_children()[2]
                    close_lbl.event_generate("<Button-1>", x=2, y=2)
                    app.root.update()

                    self.assertEqual(len(focused_sessions), 1)
                    self.assertEqual(app._provider_summaries["claude_code"]["alerts"], [])

                    # 3. Clicking provider status pill focuses & dismisses provider's top alert
                    app._cards["codex"]["status_pill"].event_generate("<Button-1>", x=2, y=2)
                    app.root.update()
                    self.assertEqual(len(focused_sessions), 2)
                    self.assertEqual(focused_sessions[-1]["session_id"], "codex:cx-1")
                    self.assertEqual(app._provider_summaries["codex"]["alerts"], [])

                    # 4. Collapsed bar click focuses top alert and leaves second alert visible; collapsed '✕' clears remaining without focusing
                    _run_hook(
                        {
                            "session_id": "cl-3",
                            "hook_event_name": "Notification",
                            "notification_type": "permission_prompt",
                            "message": "Allow Bash?",
                            "cwd": r"C:\work\proj-three",
                        },
                        status_dir,
                    )
                    _run_hook(
                        {"session_id": "cl-4", "hook_event_name": "Stop", "cwd": r"C:\work\proj-four"},
                        status_dir,
                    )
                    app._poll_claude_status(initial=False)
                    app._set_collapsed(True)
                    app.root.update()

                    app.collapsed_alert_lbl.event_generate("<Button-1>", x=2, y=2)
                    app.root.update()
                    self.assertEqual(len(focused_sessions), 3)
                    self.assertEqual(focused_sessions[-1]["session_id"], "cl-3")
                    self.assertEqual(len(app._claude_summary["alerts"]), 1)
                    self.assertEqual(app._claude_summary["alerts"][0]["session_id"], "cl-4")

                    app.collapsed_alert_close.event_generate("<Button-1>", x=2, y=2)
                    app.root.update()
                    self.assertEqual(len(focused_sessions), 3)
                    self.assertEqual(app._claude_summary["alerts"], [])
                finally:
                    app.quit_app()
                    del app
                    gc.collect()

    def test_overlay_focus_auto_dismiss_disabled_by_default_and_toggle(self) -> None:
        self.assertFalse(DEFAULT_CONFIG["notify_auto_dismiss_on_focus"])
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

            fg_calls = 0
            fg_state: dict[str, object] = {
                "info": {"hwnd": 2, "pid": 20, "exe_name": "code.exe", "title": "Claude Code - ulti-viewer - Visual Studio Code"},
                "last_input": int(time.time() * 1000),
            }

            def _fake_fg() -> object:
                nonlocal fg_calls
                fg_calls += 1
                return fg_state["info"]

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(overlay_mod, "play_notification_sound", return_value=True),
                patch.object(overlay_mod, "sync_all", return_value={"errors": [], "synced_at": int(time.time())}),
                patch.object(overlay_mod.UsageOverlayApp, "trigger_sync", lambda _self: None),
                patch.object(overlay_mod, "get_foreground_window_info", side_effect=_fake_fg),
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
                    self.assertFalse(app.auto_dismiss_focus_var.get())
                    _run_hook(
                        {"session_id": "cl-ulti", "hook_event_name": "Stop", "cwd": r"C:\Users\iF3LL\Documents\code grind\vibe\ulti-viewer"},
                        status_dir,
                    )
                    app._poll_claude_status(initial=False)
                    # Switching foreground window while setting is OFF does NOT poll fg or dismiss
                    self.assertEqual(fg_calls, 0)
                    self.assertEqual(len(app._provider_summaries["claude_code"]["alerts"]), 1)

                    # Toggling ON seeds _last_fg_key with current window so it does NOT falsely clear immediately
                    app.auto_dismiss_focus_var.set(True)
                    app._on_auto_dismiss_focus_checkbox()
                    self.assertEqual(fg_calls, 1)
                    fg_state["last_input"] = int(time.time() * 1000) - 5000
                    app._poll_claude_status(initial=False)
                    self.assertEqual(len(app._provider_summaries["claude_code"]["alerts"]), 1)

                    # Switching to another window and back (or opening a matching window) now auto-dismisses
                    fg_state["info"] = {"hwnd": 99, "pid": 99, "exe_name": "explorer.exe", "title": "Desktop"}
                    app._poll_claude_status(initial=False)
                    fg_state["info"] = {"hwnd": 2, "pid": 20, "exe_name": "code.exe", "title": "Claude Code - ulti-viewer - Visual Studio Code"}
                    app._poll_claude_status(initial=False)
                    self.assertEqual(app._provider_summaries["claude_code"]["alerts"], [])
                finally:
                    app.quit_app()
                    del app
                    gc.collect()

    def test_claude_and_codex_chat_title_enrichment_and_display(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_dir = root / "claude-status"
            claude_proj_dir = root / "claude-projects"
            codex_dir = root / "codex-home"
            ag_db_path = root / "conversation_summaries.db"
            status_dir.mkdir(parents=True)
            codex_dir.mkdir(parents=True)

            # 1. Claude JSONL files: test precedence (custom-title > ai-title > summary > first user) + cache invalidation
            proj_sub = claude_proj_dir / "c--work-alpha"
            proj_sub.mkdir(parents=True)
            cl_custom = proj_sub / "cl-custom.jsonl"
            cl_custom.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "message": {"content": "Initial prompt text"}}),
                        json.dumps({"type": "summary", "summary": "Summary fallback"}),
                        json.dumps({"type": "ai-title", "aiTitle": "Auto AI Title"}),
                        json.dumps({"type": "custom-title", "customTitle": "Renamed Session Title"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cl_first = proj_sub / "cl-first.jsonl"
            cl_first.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "user", "message": {"content": "<local-command>ignore</local-command>"}}),
                        json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "Fix login redirect loop"}]}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            # 2. Codex: one in session_index.jsonl, one in state_5.sqlite
            (codex_dir / "session_index.jsonl").write_text(
                json.dumps({"id": "cx-idx", "thread_name": "Refactor Queue Worker"}) + "\n",
                encoding="utf-8",
            )
            cx_db = codex_dir / "state_5.sqlite"
            conn = sqlite3.connect(cx_db)
            conn.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, title TEXT, first_user_message TEXT)")
            conn.execute("INSERT INTO threads VALUES ('cx-db', '', 'Analyze Memory Leak', 'Analyze Memory Leak')")
            conn.commit()
            conn.close()

            # 3. Antigravity DB: untitled project gets project=truncated title, so title shouldn't duplicate in UI
            ag_conn = sqlite3.connect(ag_db_path)
            ag_conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, nesting_depth INTEGER, parent_conversation_id TEXT)"
            )
            ag_conn.execute("CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT)")
            ag_conn.execute("INSERT INTO conversation_summaries VALUES ('ag-untitled', 'Quick Git Question', 0, '')")
            ag_conn.commit()
            ag_conn.close()

            now_ms = int(time.time() * 1000)
            for fname, payload in (
                ("cl-custom.json", {"session_id": "cl-custom", "provider": "claude_code", "project": "alpha", "cwd": r"C:\work\alpha", "status": "done", "updated_at_ms": now_ms - 1000}),
                ("cl-first.json", {"session_id": "cl-first", "provider": "claude_code", "project": "alpha", "cwd": r"C:\work\alpha", "status": "done", "updated_at_ms": now_ms - 2000}),
                ("codex__cx-idx.json", {"session_id": "codex:cx-idx", "provider": "codex", "project": "beta", "cwd": r"C:\work\beta", "status": "done", "updated_at_ms": now_ms - 3000}),
                ("codex__cx-db.json", {"session_id": "codex:cx-db", "provider": "codex", "project": "gamma", "cwd": r"C:\work\gamma", "status": "done", "updated_at_ms": now_ms - 4000}),
                ("ag__ag-untitled.json", {"session_id": "ag:ag-untitled", "provider": "antigravity_gemini", "source": "App", "conversation_id": "ag-untitled", "project": "Antigravity", "status": "done", "updated_at_ms": now_ms - 5000}),
            ):
                (status_dir / fname).write_text(json.dumps(payload), encoding="utf-8")

            sessions = read_claude_sessions(
                status_dir,
                ag_db_paths=[ag_db_path],
                claude_projects_dir=claude_proj_dir,
                codex_dir=codex_dir,
            )
            by_sid = {s["session_id"]: s for s in sessions}
            self.assertEqual(by_sid["cl-custom"]["title"], "Renamed Session Title")
            self.assertEqual(by_sid["cl-first"]["title"], "Fix login redirect loop")
            self.assertEqual(by_sid["codex:cx-idx"]["title"], "Refactor Queue Worker")
            self.assertEqual(by_sid["codex:cx-db"]["title"], "Analyze Memory Leak")
            self.assertEqual(by_sid["ag:ag-untitled"]["project"], "Quick Git Question")
            self.assertEqual(by_sid["ag:ag-untitled"]["title"], "Quick Git Question")

            # Verify mtime/size cache updates when Claude JSONL gets a custom-title later
            with cl_first.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "custom-title", "customTitle": "Updated Custom Name"}) + "\n")
            sessions_updated = read_claude_sessions(
                status_dir,
                ag_db_paths=[ag_db_path],
                claude_projects_dir=claude_proj_dir,
                codex_dir=codex_dir,
            )
            by_sid_updated = {s["session_id"]: s for s in sessions_updated}
            self.assertEqual(by_sid_updated["cl-first"]["title"], "Updated Custom Name")

            # 4. Verify UI display in expanded row and collapsed bar (distinct vs non-distinct title)
            db = UsageDB(root / "usage.db")
            dismissed_path = root / "dismissed.json"
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            cfg["roots"] = {
                "claude_projects": str(root / "empty_claude"),
                "codex_sessions": str(root / "empty_codex"),
                "antigravity_brains": [],
                "gemini_cli_tmp": str(root / "empty_gem"),
            }
            for f in status_dir.glob("*.json"):
                f.unlink()

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(overlay_mod, "play_notification_sound", return_value=True),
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
                    # Distinct title shows on line 2 in expanded row and collapsed bar
                    (status_dir / "cl-ui.json").write_text(
                        json.dumps(
                            {
                                "session_id": "cl-ui",
                                "provider": "claude_code",
                                "project": "alpha",
                                "title": "Fix Auth Flow",
                                "status": "done",
                                "updated_at_ms": int(time.time() * 1000),
                            }
                        ),
                        encoding="utf-8",
                    )
                    app._poll_claude_status(initial=False)
                    row_lbl = app.claude_alerts_frame.winfo_children()[0].winfo_children()[1]
                    self.assertIn("alpha · ", row_lbl.cget("text"))
                    self.assertIn("\nFix Auth Flow", row_lbl.cget("text"))
                    app._set_collapsed(True)
                    self.assertEqual(app.collapsed_alert_lbl.cget("text"), "✓ Done: alpha\nFix Auth Flow")
                    self.assertNotIn("\n", app.tray.last_tip)

                    # Non-distinct title (project == title) does NOT duplicate line 2
                    (status_dir / "cl-ui.json").unlink()
                    (status_dir / "ag__same.json").write_text(
                        json.dumps(
                            {
                                "session_id": "ag:same",
                                "provider": "antigravity_gemini",
                                "source": "App",
                                "project": "Quick Git Question",
                                "title": "Quick Git Question",
                                "status": "done",
                                "updated_at_ms": int(time.time() * 1000) + 1000,
                            }
                        ),
                        encoding="utf-8",
                    )
                    app._poll_claude_status(initial=False)
                    ag_row_lbl = app._cards["antigravity_gemini"]["alerts_frame"].winfo_children()[0].winfo_children()[1]
                    self.assertNotIn("\n", ag_row_lbl.cget("text"))
                    self.assertEqual(app.collapsed_alert_lbl.cget("text"), "✓ AG (App): Quick Git Question")
                finally:
                    app.quit_app()
                    del app
                    gc.collect()

    def test_overlay_mode_normal_window_toggle_and_virtual_desktop_binding(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.assertTrue(DEFAULT_CONFIG["overlay_mode"])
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

            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(overlay_mod, "play_notification_sound", return_value=True),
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
                    app.root.attributes("-alpha", 0.0)
                    app.show_overlay()
                    app.root.attributes("-alpha", 0.0)
                    app.root.update()

                    self.assertTrue(bool(app.root.overrideredirect()))
                    header_buttons = app.btn_overlay_mode.master.pack_slaves()
                    self.assertEqual(header_buttons[header_buttons.index(app.btn_overlay_mode) + 1], app.btn_top)
                    self.assertEqual(app.btn_overlay_mode.cget("fg"), overlay_mod.ACCENT_AG_GEMINI)
                    self.assertTrue(cfg["always_on_top"])

                    # Switch off overlay mode -> normal decorated window bound to one virtual desktop
                    app.btn_overlay_mode.event_generate("<Button-1>")
                    app.root.attributes("-alpha", 0.0)
                    app.root.update()

                    self.assertFalse(cfg["overlay_mode"])
                    self.assertEqual(app.btn_overlay_mode.cget("fg"), overlay_mod.FG_MUTED)
                    self.assertFalse(cfg["always_on_top"])
                    self.assertFalse(bool(app.root.overrideredirect()))
                    self.assertFalse(bool(app.root.attributes("-topmost")))

                    hwnd = overlay_mod.get_top_level_hwnd(app.root)
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    ex_style = user32.GetWindowLongW(wintypes.HWND(hwnd), -20)
                    ws_ex_toolwindow = 0x00000080
                    self.assertEqual(ex_style & ws_ex_toolwindow, 0)

                    # Verify IVirtualDesktopManager assigns a non-zero desktop GUID
                    ole32 = ctypes.OleDLL("ole32")
                    ole32.CoInitialize(None)

                    class _GUID(ctypes.Structure):
                        _fields_ = [
                            ("Data1", ctypes.c_ulong),
                            ("Data2", ctypes.c_ushort),
                            ("Data3", ctypes.c_ushort),
                            ("Data4", ctypes.c_ubyte * 8),
                        ]

                    clsid_vdm = _GUID(
                        0xAA509086,
                        0x5CA9,
                        0x4C25,
                        (ctypes.c_ubyte * 8)(0x8F, 0x95, 0x58, 0x9D, 0x3C, 0x07, 0xB4, 0x8A),
                    )
                    iid_vdm = _GUID(
                        0xA5CD92FF,
                        0x29BE,
                        0x454C,
                        (ctypes.c_ubyte * 8)(0x8D, 0x04, 0xD8, 0x28, 0x79, 0xFB, 0x3F, 0x1B),
                    )
                    p_vdm = ctypes.c_void_p()
                    ole32.CoCreateInstance(
                        ctypes.byref(clsid_vdm),
                        None,
                        1,
                        ctypes.byref(iid_vdm),
                        ctypes.byref(p_vdm),
                    )
                    vtable = ctypes.cast(
                        ctypes.cast(p_vdm, ctypes.POINTER(ctypes.c_void_p))[0],
                        ctypes.POINTER(ctypes.c_void_p),
                    )
                    get_window_desktop_id = ctypes.WINFUNCTYPE(
                        ctypes.c_long,
                        ctypes.c_void_p,
                        wintypes.HWND,
                        ctypes.POINTER(_GUID),
                    )(vtable[4])
                    desktop_guid = _GUID()
                    hr = get_window_desktop_id(p_vdm, wintypes.HWND(hwnd), ctypes.byref(desktop_guid))
                    self.assertEqual(hr, 0)
                    self.assertTrue(
                        desktop_guid.Data1 != 0 or desktop_guid.Data2 != 0 or any(desktop_guid.Data4)
                    )

                    # Manual topmost toggle works in normal mode without re-enabling overlay mode
                    app.toggle_topmost()
                    self.assertTrue(cfg["always_on_top"])
                    self.assertFalse(cfg["overlay_mode"])
                    self.assertTrue(bool(app.root.attributes("-topmost")))

                    # Switch back to overlay mode
                    app.btn_overlay_mode.event_generate("<Button-1>")
                    app.root.attributes("-alpha", 0.0)
                    app.root.update()
                    self.assertTrue(cfg["overlay_mode"])
                    self.assertTrue(cfg["always_on_top"])
                    self.assertTrue(bool(app.root.overrideredirect()))
                finally:
                    app.quit_app()
                    del app
                    gc.collect()

            # Starting directly in normal window mode
            cfg_normal = copy.deepcopy(cfg)
            cfg_normal["overlay_mode"] = False
            cfg_normal["always_on_top"] = False
            with (
                patch.object(overlay_mod, "Win32TrayIcon", _DummyTray),
                patch.object(overlay_mod, "save_config", lambda _c: None),
                patch.object(overlay_mod, "play_notification_sound", return_value=True),
                patch.object(overlay_mod, "sync_all", return_value={"errors": [], "synced_at": int(time.time())}),
                patch.object(overlay_mod.UsageOverlayApp, "trigger_sync", lambda _self: None),
                patch.object(overlay_mod, "get_foreground_window_info", return_value=None),
            ):
                app2 = overlay_mod.UsageOverlayApp(
                    db=db,
                    cfg=cfg_normal,
                    start_minimized=True,
                    claude_status_dir=status_dir,
                    dismissed_path=dismissed_path,
                )
                try:
                    self.assertFalse(bool(app2.root.overrideredirect()))
                    self.assertEqual(app2.btn_overlay_mode.cget("fg"), overlay_mod.FG_MUTED)
                    app2.root.attributes("-alpha", 0.0)
                    app2.show_overlay()
                    app2.root.attributes("-alpha", 0.0)
                    app2.root.update()
                    self.assertTrue(app2._is_window_shown())
                    app2.hide_overlay()
                    self.assertFalse(app2._visible)
                    self.assertFalse(app2._quitting)
                finally:
                    app2.quit_app()
                    del app2
                    gc.collect()


if __name__ == "__main__":
    unittest.main()
