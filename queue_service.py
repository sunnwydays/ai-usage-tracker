"""Dispatch at most one task per successful, idle usage sync."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from uuid import uuid4

from queue_runner import run_task, worker_binary
from task_queue import TaskQueue


def worker_pools(advice: dict, codex_limits: dict | None) -> dict:
    pools = {"claude": advice["claude_code"], "gemini": advice["antigravity_gemini"]}
    # The overlay's 100% placeholder is not evidence of available Codex quota.
    if codex_limits and all(codex_limits.get(k) is not None for k in (
        "primary_used_pct", "secondary_used_pct", "primary_resets_at", "secondary_resets_at"
    )):
        pools["codex"] = advice["codex"]
    return {name: dict(pool, installed=bool(worker_binary(name))) for name, pool in pools.items()}


class QueueService:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.queue = TaskQueue(root / "queue.db")
        self.queue.recover()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def needs_sync(self) -> bool:
        return not self.busy() and (
            self._worker is not None
            or self.queue.pending(int(time.time()))
            or any((self.root / "inbox").glob("*.md"))
        )

    def dispatch(self, pools: dict) -> None:
        if self._stop.is_set() or self.busy():
            return
        self._worker = None
        now = int(time.time())
        self._import_prompts(pools, now)
        task = self.queue.claim(pools, now)
        if task:
            self._worker = threading.Thread(
                target=self._execute, args=(task,), name="QueueWorker", daemon=False
            )
            self._worker.start()

    def _execute(self, task: dict) -> None:
        task_id = task["id"]
        run_dir = self.root / "runs" / f"{task_id}-{uuid4().hex[:10]}"

        def cancelled() -> bool:
            return self._stop.is_set() or self.queue.cancelled(task_id)

        try:
            status, result = run_task(task, run_dir, cancelled)
        except Exception as exc:
            status, result = "failed", f"{type(exc).__name__}: {exc}"
        self.queue.finish(task_id, status, result, int(time.time()))

    def shutdown(self) -> None:
        # The non-daemon worker finishes recording cancellation before Python exits.
        self._stop.set()

    def _import_prompts(self, pools: dict, now: int) -> None:
        # Only watch the user's dedicated inbox, never a project checkout.
        for source in sorted((self.root / "inbox").glob("*.md")):
            if source.is_symlink() or not source.is_file():
                continue
            archive = self.root / "imported" / f"{uuid4().hex[:10]}-{source.name}"
            archive.parent.mkdir(exist_ok=True)
            try:
                source.rename(archive)
            except OSError:  # A writer may still have it open.
                continue
            try:
                if archive.stat().st_size > 256 * 1024:
                    raise ValueError("Markdown task exceeds 256 KiB")
                header, _, prompt = archive.read_text(encoding="utf-8-sig").partition("\n")
                options = json.loads(header)
                if not isinstance(options, dict):
                    raise ValueError("First line must be a JSON object")
                if not Path(options.get("cwd", "")).is_absolute():
                    raise ValueError("Specify an absolute project folder in cwd")
                options.setdefault("mode", "review")
                options.setdefault("schedule", "reset")
                self.queue.add(**options, prompt=prompt.strip(), pools=pools, now=now)
            except (ValueError, TypeError, OSError) as exc:
                archive.with_suffix(".error.txt").write_text(str(exc), encoding="utf-8")
