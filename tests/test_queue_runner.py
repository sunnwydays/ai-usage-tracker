"""Offline coverage for queued worker launches and worktree isolation."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import queue_runner


class QueueRunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.source = self.folder / "source"
        self.source.mkdir()
        self.run_dir = self.folder / "run"
        self.task = {
            "id": "test", "cwd": str(self.source), "prompt": "Test queued work",
            "worker": "codex", "mode": "review", "model": "",
        }
        finder = patch("queue_runner.delegate.find_codex_bin", return_value=sys.executable)
        finder.start()
        self.addCleanup(finder.stop)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.source, check=True, capture_output=True)

    def launch(self, script, cancelled=lambda: False):
        def command(binary, cwd, final, **kwargs):
            self.assertEqual(kwargs["plans_root"], self.run_dir)
            return [binary, "-c", script, str(final)]

        with patch("queue_runner.delegate.build_codex_cmd", side_effect=command):
            return queue_runner.run_task(self.task, self.run_dir, cancelled)

    def test_review_allows_non_git_folder_and_reports_final_output(self):
        status, result = self.launch(
            "import pathlib, sys; assert 'Test queued work' in sys.stdin.read(); "
            "pathlib.Path(sys.argv[1]).write_text('Review finished', encoding='utf-8')"
        )
        self.assertEqual(status, "done", result)
        self.assertIn("Review finished", result)
        self.assertIn(str(self.run_dir / "worker.log"), result)

    def test_claude_uses_result_event_and_reports_worker_error(self):
        self.task["worker"] = "claude"
        with patch("queue_runner.delegate.find_claude_bin", return_value=sys.executable), patch(
            "queue_runner.delegate.build_claude_cmd",
            return_value=[
                sys.executable, "-c",
                "import json; print(json.dumps({'type': 'result', 'is_error': True, 'result': 'Test error'}))",
            ],
        ):
            status, result = queue_runner.run_task(self.task, self.run_dir, lambda: False)
        self.assertEqual(status, "failed", result)
        self.assertIn("Test error", result)

    def test_write_starts_from_head_and_keeps_source_untouched(self):
        self.git("init")
        (self.source / "subfolder").mkdir()
        tracked = self.source / "subfolder" / "tracked.txt"
        tracked.write_text("HEAD", encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Queue Test", "-c", "user.email=queue@example.com", "commit", "-m", "base")
        tracked.write_text("uncommitted", encoding="utf-8")
        plans = tracked.parent / "plans"
        plans.mkdir()
        (plans / "110_story.md").write_text("Plan 110")
        (plans / "other.md").write_text("Other plan")
        self.task.update(mode="write", cwd=str(tracked.parent), prompt=r"do plans\110_story.md")
        status, result = self.launch(
            "from pathlib import Path; source = Path('tracked.txt'); "
            "assert Path('plans/110_story.md').read_text() == 'Plan 110'; "
            "assert not Path('plans/other.md').exists(); "
            "assert source.read_text() == 'HEAD'; source.write_text('edited'); print('Done')"
        )
        self.assertEqual(status, "done", result)
        self.assertIn("subfolder/tracked.txt", result)
        self.assertIn(str(self.run_dir / "worktree"), result)
        self.assertEqual(tracked.read_text(encoding="utf-8"), "uncommitted")

    def test_direct_edits_folder_without_git_or_worktree(self):
        self.task["mode"] = "direct"
        (self.source / "file.txt").write_text("before", encoding="utf-8")

        def command(binary, cwd, final, **kwargs):
            self.assertEqual(kwargs["mode"], "write")
            return [binary, "-c", "from pathlib import Path; Path('file.txt').write_text('after')", str(final)]

        with patch("queue_runner.delegate.build_codex_cmd", side_effect=command):
            status, result = queue_runner.run_task(self.task, self.run_dir, lambda: False)
        self.assertEqual(status, "done", result)
        self.assertEqual((self.source / "file.txt").read_text(encoding="utf-8"), "after")
        self.assertFalse((self.run_dir / "worktree").exists())
        self.assertIn("directly in this folder", (self.run_dir / "brief.md").read_text(encoding="utf-8"))

    def test_write_requires_git(self):
        self.task["mode"] = "write"
        status, result = self.launch("")
        self.assertEqual(status, "failed")
        self.assertIn("committed HEAD", result)

    def test_cancel_stops_running_worker(self):
        marker = self.run_dir / "started"
        status, result = self.launch(
            "import pathlib, sys, time; "
            "pathlib.Path(sys.argv[1]).with_name('started').touch(); time.sleep(60)",
            marker.exists,
        )
        self.assertEqual(status, "cancelled", result)
        self.assertTrue(marker.exists())

    def test_worker_timeout(self):
        with patch.object(queue_runner, "WORKER_TIMEOUT", 0.2):
            status, result = self.launch("import time; time.sleep(60)")
        self.assertEqual(status, "failed")
        self.assertIn("timed out", result)


if __name__ == "__main__":
    unittest.main()
