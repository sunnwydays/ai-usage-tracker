"""Integration checks using temporary user state and no live model calls."""

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from queue_service import QueueService, summarize_result, worker_pools


class QueueServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = QueueService(self.root)
        self.queue = self.service.queue
        self.pools = {"claude": {"rem_5h": 80, "rem_7d": 60, "resets_5h_at": None}}

    def add(self):
        return self.queue.add(cwd=str(self.root), prompt="Check", worker="claude", mode="review",
                              schedule="available", pools=self.pools, now=int(time.time()))

    def wait_for_worker(self):
        self.service._worker.join(timeout=5)
        self.assertFalse(self.service.busy())

    def test_reschedule_cancelled_task_is_a_draft_until_submitted(self):
        import tkinter as tk
        from queue_window import QueueWindow

        self.queue.cancel(self.add())
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        window = QueueWindow(root, self.queue, lambda: self.pools)
        window.withdraw()
        self.assertEqual(window.tasks, [])
        window.history_list.selection_set(0)
        window._select_list(window.history_list)
        window.reschedule_button.invoke()
        self.assertEqual(window.schedule.get(), "In x min")
        self.assertEqual(window.delay.get(), "2h")
        self.assertEqual(window.prompt.get("1.0", "end-1c"), "Check")
        self.assertEqual(len(self.queue.tasks()), 1)
        with patch("queue_window.time.time", return_value=1800000000):
            window._add_task()
        original, copy = self.queue.tasks()
        self.assertEqual(original["status"], "cancelled")
        self.assertEqual((copy["worker"], copy["schedule"], copy["due_at"]), ("claude", "once", 1800007200))

    def drain(self):
        events = []
        while not self.service.events.empty():
            events.append(self.service.events.get())
        return events

    def test_start_and_outcome_are_announced(self):
        self.add()
        self.add()
        with patch("queue_service.run_task", side_effect=[("done", "Hi"), ("failed", "Exit 1")]):
            for _ in range(2):
                self.service.dispatch(self.pools)
                self.wait_for_worker()
        events = self.drain()
        self.assertCountEqual([kind for kind, *_ in events], ["started", "done", "started", "failed"])
        self.assertIn(("done", "Task #1 succeeded", "Hi"), events)
        self.assertIn(("failed", "Task #2 failed", "Exit 1"), events)
        self.assertEqual(summarize_result("failed", "Exit 1\n\nnoise\nHit limit\n\nWorker log\nx"), "Exit 1 Hit limit")

    def test_blocked_task_is_announced_once_per_cause(self):
        self.add()
        self.queue.set_reserves(20, 20)
        low = {"claude": {"rem_5h": 5, "rem_7d": 60}}
        self.service.report_blocked(low)
        self.service.report_blocked({"claude": {"rem_5h": 4, "rem_7d": 60}})
        (kind, _title, reason), = self.drain()
        self.assertEqual(kind, "blocked")
        self.assertIn("5%", reason)
        self.service.report_blocked(self.pools)
        self.assertEqual(self.drain(), [])
        self.service.report_blocked({}, "disk offline")
        self.assertIn("disk offline", self.drain()[0][2])

    def test_window_defaults_to_write_and_shows_why_a_task_waits(self):
        import tkinter as tk
        from queue_window import QueueWindow

        self.add()
        self.queue.set_reserves(20, 20)
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        pools = {"claude": {"rem_5h": 5, "rem_7d": 60}}
        window = QueueWindow(root, self.queue, lambda: pools)
        window.withdraw()
        self.assertEqual(window.mode.get(), "Write")
        self.assertIn("Waiting for quota", window.task_list.get(0))
        self.assertIn("5%", window.status_line.cget("text"))
        pools["claude"]["rem_5h"] = 80
        window.refresh()
        self.assertIn("Starting soon", window.task_list.get(0))
        self.queue.claim(self.pools, int(time.time()))
        self.queue.finish(1, "done", "Hi", int(time.time()))
        window.refresh()
        self.assertIn("succeeded", window.status_line.cget("text"))
        self.assertIn("Succeeded", window.history_list.get(0))

    def test_codex_requires_real_limits(self):
        advice = {"codex": {"rem_5h": 100}, "claude_code": {}, "antigravity_gemini": {}}
        self.assertNotIn("rem_5h", worker_pools(advice, None)["codex"])
        limits = dict(primary_used_pct=0, secondary_used_pct=20, primary_resets_at=1)
        self.assertNotIn("rem_5h", worker_pools(advice, limits)["codex"])
        limits["secondary_resets_at"] = 2
        self.assertIn("rem_5h", worker_pools(advice, limits)["codex"])

    def test_unknown_quota_is_tried_only_by_name_and_empty_quota_waits(self):
        from task_queue import select_worker

        self.assertEqual(self.queue.settings(), {"paused": False, "five": 0, "weekly": 0})
        empty, unknown = {"rem_5h": 0, "rem_7d": 50}, {"installed": True}
        self.assertEqual(select_worker("codex", {"codex": unknown}, 0, 0, 1), "codex")
        self.assertIsNone(select_worker("codex", {"codex": empty}, 0, 0, 1))
        self.assertIsNone(select_worker("auto", {"claude": empty, "codex": unknown}, 0, 0, 1))
        self.assertEqual(select_worker("auto", {**self.pools, "codex": unknown}, 0, 0, 1), "claude")

    def test_minimized_overlay_queues_and_dispatches_only_after_clean_sync(self):
        import copy
        from config import DEFAULT_CONFIG
        from db import UsageDB
        from overlay import UsageOverlayApp

        with (
            patch.object(UsageOverlayApp, "_start_tray"),
            patch.object(UsageOverlayApp, "trigger_sync"),
            patch("overlay.save_config"),
            patch("queue_service.worker_binary", side_effect=lambda name: name == "claude"),
            patch("queue_service.run_task", return_value=("done", "Review finished")) as run,
        ):
            db = UsageDB(self.root / "usage.db")
            db.upsert_rate_limit({"provider": "claude_live", "captured_at": int(time.time()),
                                  "primary_used_pct": 10, "secondary_used_pct": 10})
            app = UsageOverlayApp(
                db, copy.deepcopy(DEFAULT_CONFIG),
                start_minimized=True, claude_status_dir=self.root / "status",
                dismissed_path=self.root / "dismissed.json", queue_service=self.service,
            )
            try:
                app._show_queue()
                window = app._queue_window
                window.withdraw()
                window.cwd.set(str(self.root))
                window.worker.set("Auto")
                window._update_worker("Auto")
                self.assertEqual(window.model_choice.cget("state"), "disabled")
                window.prompt.insert("1.0", "Review the folder")
                session = dict(provider="claude_code", status="working", session_id="chat-a",
                               project="Demo", updated_at_ms=int(time.time()*1000)-1000)
                status = self.root / "status" / "chat-a.json"
                status.write_text(json.dumps(session))
                app._poll_claude_status()
                window.schedule.set("After chat finishes")
                window._update_schedule()
                window.chat_choice.set(next(iter(window.chats)))
                window._add_task()
                app._can_dispatch = True
                app._on_sync_done({"errors": []})
                run.assert_not_called()
                session.update(status="done", event="Stop", updated_at_ms=int(time.time()*1000))
                status.write_text(json.dumps(session))
                with patch("overlay.play_notification_sound"):
                    app._poll_claude_status()
                app._on_sync_done({"errors": ["sync failed"]})
                run.assert_not_called()
                app._on_sync_done({"errors": []})
                self.wait_for_worker()
                window.refresh()
                self.assertIn("Review finished", window.history[0]["result"])
                self.assertEqual(run.call_args.args[0]["worker"], "claude")
                run.assert_called_once()
            finally:
                app.quit_app()

    def test_auto_markdown_routes_to_installed_worker(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        header = json.dumps({"cwd": str(self.root), "worker": "auto", "schedule": "available"})
        (inbox / "auto.md").write_text(header + "\nReview this", encoding="utf-8")
        advice = {"claude_code": self.pools["claude"], "antigravity_gemini": self.pools["claude"]}
        with patch("queue_service.worker_binary", side_effect=lambda name: name == "gemini"):
            usage = worker_pools(advice, None)
        with patch("queue_service.run_task", return_value=("done", "Reviewed")) as run:
            self.service.dispatch(usage)
            self.wait_for_worker()
            self.assertEqual(run.call_args.args[0]["worker"], "gemini")
            self.assertIn("Gemini", self.queue.history()[0]["result"])

    def test_markdown_drop_is_imported_once_and_invalid_file_is_preserved(self):
        inbox = self.root / "inbox"
        inbox.mkdir()
        header = json.dumps({"cwd": str(self.root), "worker": "claude"})
        (inbox / "prompt.md").write_text(header + "\nReview the README", encoding="utf-8")
        (inbox / "bad.md").write_text("invalid", encoding="utf-8")
        self.assertTrue(self.service.needs_sync())
        with patch("queue_service.run_task") as run:
            self.service.dispatch(self.pools)
            self.service.dispatch(self.pools)
            run.assert_not_called()
        task, = self.queue.tasks()
        self.assertEqual((task["prompt"], task["mode"], task["schedule"]),
                         ("Review the README", "review", "reset"))
        self.assertEqual(len(list((self.root / "imported").glob("*.md"))), 2)
        self.assertEqual(len(list((self.root / "imported").glob("*.error.txt"))), 1)

    def test_only_one_launch_per_refresh_and_errors_recorded(self):
        self.queue.set_reserves(20, 20)
        self.add()
        self.add()
        with patch("queue_service.run_task", side_effect=RuntimeError("offline")) as run:
            self.service.dispatch(self.pools)
            self.wait_for_worker()
            self.service.dispatch({"claude": {"rem_5h": 10, "rem_7d": 60}})
            run.assert_called_once()
        self.assertEqual([t["status"] for t in self.queue.tasks()], ["failed", "queued"])
        self.assertIn("offline", self.queue.history()[0]["result"])

    def test_shutdown_stops_active_run_and_prevents_next_launch(self):
        self.add()
        self.add()
        ready = threading.Event()
        release = threading.Event()

        def execute(task, path, cancelled):
            ready.set()
            release.wait(5)
            return ("cancelled" if cancelled() else "done"), "stopped"

        with patch("queue_service.run_task", side_effect=execute) as run:
            self.service.dispatch(self.pools)
            self.assertTrue(ready.wait(5))
            self.service.shutdown()
            release.set()
            self.wait_for_worker()
            self.service.dispatch(self.pools)
            run.assert_called_once()
        self.assertEqual(self.queue.history()[0]["status"], "cancelled")
