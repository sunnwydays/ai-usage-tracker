"""Tests for persistent quota-aware task scheduling."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import tempfile
from threading import Barrier
import unittest

from task_queue import TaskQueue


NOW = 1_800_000_000


def pools(five=50, weekly=50, reset=None):
    return {"codex": {"rem_5h": five, "rem_7d": weekly, "resets_5h_at": reset}}


class TestTaskQueue(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "queue.db"
        self.queue = TaskQueue(self.path)

    def add(self, **kwargs):
        fields = dict(cwd="project", prompt="Review the project", worker="codex",
                      mode="review", schedule="available", pools=pools(), now=NOW)
        return self.queue.add(**(fields | kwargs))

    def test_effort_is_stored_and_old_databases_gain_the_column(self):
        with self.queue._connect(write=True) as con:
            con.execute("ALTER TABLE tasks DROP COLUMN effort")
        self.queue = TaskQueue(self.path)
        self.add(effort="xhigh")
        self.assertEqual(self.queue.tasks()[0]["effort"], "xhigh")
        for fields in (dict(effort="huge"), dict(worker="auto", effort="high")):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.add(**fields)

    def test_once_waits_across_restart_and_runs_only_once(self):
        task_id = self.add(schedule="once", start_at="+2h")
        due = NOW + 7200
        queue = TaskQueue(self.path)
        self.assertEqual(queue.tasks()[0]["due_at"], due)
        self.assertFalse(queue.pending(due - 1))
        self.assertIsNone(queue.claim(pools(), due - 1))
        self.assertTrue(queue.pending(due))
        self.assertIsNone(queue.claim(pools(weekly=0), due))
        self.assertEqual(queue.claim(pools(), due + 30)["id"], task_id)
        queue.finish(task_id, "done", "OK", due + 60)
        self.assertIsNone(queue.claim(pools(), due + 86400))

    def test_once_uses_local_date_and_rejects_invalid_or_past_times(self):
        now = int(datetime(2026, 12, 31, 23, 59).timestamp())
        for invalid in ("", "01:30", "2027-02-30 01:30", "2026-12-31 23:59", "2026-12-30 20:00"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.add(schedule="once", start_at=invalid, now=now)
        self.add(schedule="once", start_at="2027-01-01 01:30", now=now)
        self.assertEqual(self.queue.tasks()[0]["due_at"], int(datetime(2027, 1, 1, 1, 30).timestamp()))

    def test_chat_requires_new_stop_for_selected_provider_and_session(self):
        chat = dict(provider="claude_code", session_id="a", status="working",
                    updated_at_ms=NOW * 1000, label="Claude · demo")
        with self.assertRaises(ValueError):
            self.add(schedule="chat")
        task_id = self.add(schedule="chat", chat=chat)
        queue = TaskQueue(self.path)
        stop = dict(chat, status="done", event="Stop", updated_at_ms=NOW * 1000 + 10)
        self.assertFalse(queue.observe_completions([
            dict(stop, session_id="b"), dict(stop, provider="codex"),
            dict(stop, updated_at_ms=NOW * 1000), dict(stop, status="needs_input"),
            dict(stop, event="Notification"),
        ]))
        self.assertIsNone(queue.claim(pools(), NOW + 10))
        queue.set_paused(True)
        self.assertTrue(queue.observe_completions([stop]))
        self.assertFalse(queue.observe_completions([stop]))
        self.assertIsNone(queue.claim(pools(), NOW + 10))
        queue.set_paused(False)
        self.assertIsNone(queue.claim(pools(weekly=0), NOW + 10))
        self.assertEqual(queue.tasks()[0]["chat_label"], chat["label"])
        self.assertEqual(queue.claim(pools(), NOW + 10)["id"], task_id)
        queue.finish(task_id, "done", "OK", NOW + 11)
        self.assertIsNone(queue.claim(pools(), NOW + 12))

    def test_auto_waits_for_installed_worker_above_both_reserves(self):
        self.add(worker="auto")
        usage = pools(100, 100)
        usage["codex"]["installed"] = False
        usage["claude"] = {"rem_5h": 20, "rem_7d": 100}
        usage["gemini"] = {"rem_5h": 100, "rem_7d": 20}
        self.assertIsNone(self.queue.claim(usage, NOW))
        usage["gemini"]["rem_7d"] = 50
        self.assertEqual(self.queue.claim(usage, NOW)["worker"], "gemini")

    def test_auto_reselects_at_each_reset_and_records_worker(self):
        usage = pools(60, 60, NOW + 600)
        task_id = self.add(worker="auto", schedule="every_reset", pools=usage)
        usage["claude"] = {"rem_5h": 60, "rem_7d": 60, "resets_5h_at": NOW + 60}
        self.assertIsNone(self.queue.claim(usage, NOW + 30))
        self.assertEqual(self.queue.tasks()[0]["due_at"], NOW + 60)
        usage["claude"]["resets_5h_at"] = None
        self.assertEqual(self.queue.claim(usage, NOW + 60)["worker"], "codex")
        self.queue.finish(task_id, "done", "Complete", NOW + 61)
        self.assertIn("Codex", self.queue.history()[0]["result"])
        self.assertEqual(self.queue.tasks()[0]["worker"], "auto")
        self.assertIsNone(self.queue.claim(usage, NOW + 62))
        usage["codex"]["resets_5h_at"] = None
        self.assertEqual(self.queue.claim(usage, NOW + 600)["worker"], "claude")

    def test_auto_respects_weekly_pace_and_manual_selection(self):
        usage = pools(80, 70)
        usage["codex"]["resets_7d_at"] = NOW + 3600
        usage["claude"] = {"rem_5h": 80, "rem_7d": 70, "resets_7d_at": NOW + 604800}
        manual = self.add(worker="claude")
        self.add(worker="auto")
        self.assertEqual(self.queue.claim(usage, NOW)["worker"], "claude")
        self.queue.finish(manual, "done", "Complete", NOW)
        self.assertEqual(self.queue.claim(usage, NOW)["worker"], "codex")

    def test_persistent_pause_and_reserves_gate_both_windows(self):
        task_id = self.add()
        self.queue.set_reserves(25, 40)
        self.queue.set_paused(True)
        reopened = TaskQueue(self.path)
        self.assertEqual(reopened.settings(), {"paused": True, "five": 25, "weekly": 40})
        self.assertFalse(reopened.pending(NOW))
        self.assertIsNone(reopened.claim(pools(), NOW))
        reopened.set_paused(False)
        self.assertTrue(reopened.pending(NOW))
        self.assertIsNone(reopened.claim(pools(five=25), NOW))
        self.assertIsNone(reopened.claim(pools(weekly=40), NOW))
        self.assertIsNone(reopened.claim(pools(weekly=None), NOW))
        self.assertIsNone(reopened.claim({}, NOW))
        self.assertEqual(reopened.claim(pools(26, 41), NOW)["id"], task_id)

    def test_invalid_metadata_is_rejected_before_insert(self):
        for fields in (
            {"model": []},
            {"worker": "auto", "model": "sonnet"},
            {"daily_time": 930},
            {"schedule": "daily", "daily_time": "9:30"},
            {"schedule": "after", "after_id": True},
            {"schedule": "after", "after_id": 2**63},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.add(**fields)
        self.assertEqual(self.queue.tasks(), [])

    def test_separate_connections_can_claim_only_one_global_task(self):
        first = self.add()
        second = self.add(worker="claude")
        available = pools()
        available["claude"] = available["codex"]
        barrier = Barrier(2)

        def claim():
            queue = TaskQueue(self.path)
            barrier.wait(timeout=10)
            return queue.claim(available, NOW)

        with ThreadPoolExecutor(max_workers=2) as executor:
            claims = list(executor.map(lambda _: claim(), range(2)))
        self.assertEqual([task["id"] for task in claims if task is not None], [first])
        self.queue.finish(first, "done", "Reviewed", NOW + 1)
        self.assertEqual(self.queue.claim(available, NOW + 1)["id"], second)

    def test_reset_observed_while_paused_and_consumed_once(self):
        task_id = self.add(schedule="every_reset")
        self.assertIsNone(self.queue.claim(pools(), NOW))
        self.queue.set_paused(True)
        self.assertIsNone(self.queue.claim(pools(reset=NOW + 60), NOW))
        self.assertEqual(self.queue.tasks()[0]["due_at"], NOW + 60)
        self.queue.set_paused(False)
        self.assertIsNone(self.queue.claim(pools(), NOW + 59))
        self.assertEqual(self.queue.claim(pools(), NOW + 60)["id"], task_id)
        self.queue.finish(task_id, "done", "First reset", NOW + 61)
        self.assertIsNone(self.queue.claim(pools(reset=NOW + 60), NOW + 70))
        self.assertIsNone(self.queue.claim(pools(reset=NOW + 120), NOW + 70))
        self.assertEqual(self.queue.claim(pools(), NOW + 120)["id"], task_id)

    def test_one_shot_reset_keeps_due_date_while_waiting_for_reserve(self):
        due = NOW + 60
        task_id = self.add(schedule="reset", pools=pools(reset=due))
        self.assertFalse(self.queue.pending(NOW))
        self.assertTrue(self.queue.pending(due))
        self.assertIsNone(self.queue.claim(pools(weekly=19, reset=NOW + 120), due))
        self.assertEqual(self.queue.claim(pools(reset=NOW + 120), due + 1)["id"], task_id)
        self.queue.finish(task_id, "done", "Finished", due + 2)
        self.assertIsNone(self.queue.claim(pools(), due + 60))

    def test_daily_uses_local_time_and_skips_missed_occurrences(self):
        today = int(datetime(2026, 6, 1, 9, 30).timestamp())
        task_id = self.add(schedule="daily", daily_time="09:30", now=today - 60)
        self.assertIsNone(self.queue.claim(pools(), today - 1))
        later = int(datetime(2026, 6, 3, 11).timestamp())
        self.assertEqual(self.queue.claim(pools(), later)["id"], task_id)
        self.queue.finish(task_id, "done", "Finished", later)
        next_due = int(datetime(2026, 6, 4, 9, 30).timestamp())
        self.assertEqual(self.queue.tasks()[0]["due_at"], next_due)
        self.assertIsNone(self.queue.claim(pools(), later))
        self.assertEqual(self.queue.claim(pools(), next_due)["id"], task_id)

    def test_dependencies_require_success_and_can_follow_recurring_tasks(self):
        first = self.add(schedule="every_reset", pools=pools(reset=NOW + 1))
        second = self.add(schedule="after", after_id=first)
        with self.assertRaises(ValueError):
            self.add(schedule="after", after_id=1000)
        self.assertEqual(self.queue.claim(pools(), NOW + 1)["id"], first)
        self.queue.finish(first, "failed", "Failed", NOW + 1)
        self.assertIsNone(self.queue.claim(pools(), NOW + 2))
        self.assertEqual(self.queue.claim(pools(reset=NOW + 3), NOW + 3)["id"], first)
        self.queue.finish(first, "done", "Finished", NOW + 3)
        self.assertEqual(self.queue.claim(pools(), NOW + 4)["id"], second)

    def test_cancellation_retains_slot_until_worker_stops(self):
        first = self.add()
        second = self.add()
        third = self.add()
        self.queue.cancel(second)
        self.assertEqual(self.queue.claim(pools(), NOW)["id"], first)
        self.queue.cancel(first)
        self.assertTrue(self.queue.cancelled(first))
        self.assertIsNone(self.queue.claim(pools(), NOW))
        self.queue.finish(first, "done", "Worker exited", NOW + 1)
        self.assertEqual(self.queue.claim(pools(), NOW + 2)["id"], third)
        self.assertEqual(
            [(row["task_id"], row["status"]) for row in self.queue.history()],
            [(first, "cancelled"), (second, "cancelled")],
        )

    def test_startup_recovery_records_interruption_once_without_retrying(self):
        task_id = self.add(mode="write")
        self.queue.claim(pools(), NOW)
        reopened = TaskQueue(self.path)
        reopened.recover(NOW + 1)
        reopened.recover(NOW + 2)
        self.assertEqual(reopened.tasks()[0]["status"], "interrupted")
        self.assertEqual(reopened.history()[0]["task_id"], task_id)
        self.assertEqual(len(reopened.history()), 1)
        self.assertIsNone(reopened.claim(pools(), NOW + 2))
