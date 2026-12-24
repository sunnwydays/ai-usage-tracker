"""Persistent, quota-aware scheduling for the task queue."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterator

from advisor import compute_advice
from delegate import VALID_EFFORTS


RESET_SCHEDULES = {"reset", "every_reset"}
PROVIDERS = ("codex", "claude", "gemini")
SCHEDULES = RESET_SCHEDULES | {"available", "once", "daily", "after", "chat"}
LOCAL_START_FORMAT = "%Y-%m-%d %H:%M"


def _once_due(start_at: str, now: int) -> int:
    if start_at == "+2h":
        return now + 7200
    delay = re.fullmatch(r"\+(\d{1,6})m", start_at) if isinstance(start_at, str) else None
    if delay:
        if not int(delay.group(1)):
            raise ValueError("Choose a start time in the future.")
        return now + int(delay.group(1)) * 60
    try:
        local = datetime.strptime(start_at, LOCAL_START_FORMAT)
        due = int(local.timestamp())
        if datetime.fromtimestamp(due) != local:
            raise ValueError
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("Enter a valid local date and time using YYYY-MM-DD HH:MM.") from None
    if due <= now:
        raise ValueError("Choose a start time in the future.")
    return due


def _candidates(worker: str, pools: dict) -> dict:
    if worker != "auto":
        return {worker: pools[worker]} if worker in pools else {}
    return {k: v for k, v in pools.items() if k in PROVIDERS and v.get("installed", True)}


def _quota_known(pool: dict) -> bool:
    return pool.get("rem_5h") is not None and pool.get("rem_7d") is not None


def select_worker(worker: str, pools: dict, five: int, weekly: int, now: int) -> str | None:
    candidates = _candidates(worker, pools)
    if worker != "auto" and not _quota_known(candidates.get(worker, {})):
        return worker  # Try it: a real limit comes back as a clear failure.
    eligible = {
        k: pool for k, pool in candidates.items()
        if (pool.get("rem_5h") or 0) > five and (pool.get("rem_7d") or 0) > weekly
    }
    if not eligible:
        return next((k for k, pool in candidates.items() if not _quota_known(pool)), None)
    if len(eligible) < 2:
        return next(iter(eligible))
    return compute_advice(eligible, now, preferred="claude")["top_worker"]


# Reasons a due task is stuck, as opposed to simply not due yet.
BLOCKED = {"sync", "quota"}


def waiting_reason(
    task: dict, pools: dict, settings: dict, *, succeeded: set[int], running: int | None,
    now: int, error: str = "",
) -> tuple[str, str]:
    """Explain why an unfinished task has not started, as (kind, message)."""
    if task["status"] == "running":
        return "running", "Running now"
    if task["status"] == "waiting":
        return "chat", "Waiting for the selected chat to finish"
    if settings["paused"]:
        return "paused", "The queue is paused. Click Resume queue to let it start."
    if task["after_id"] and task["after_id"] not in succeeded:
        return "after", f"Waiting for task #{task['after_id']} to succeed"
    if task["due_at"] and task["due_at"] > now:
        return "time", "Waiting for the scheduled time"
    if running is not None:
        return "turn", f"Waiting for task #{running} to finish"
    if error:
        return "sync", f"Can't read usage, so nothing can start: {error}"
    if not pools:
        return "refresh", "Waiting for the first usage refresh"
    if task["schedule"] in RESET_SCHEDULES and task["due_at"] is None:
        return "reset", "Waiting to learn the next 5h reset time"
    five, weekly = settings["five"], settings["weekly"]
    if task["worker"] == "auto":
        choice = select_worker("auto", pools, five, weekly, now)
        if choice:
            return "ready", f"Starting within 30 seconds, probably with {choice.capitalize()}"
        return "quota", "No installed worker has quota above both reserves"
    name = task["worker"].capitalize()
    pool = pools.get(task["worker"], {})
    if not _quota_known(pool):
        return "ready", f"{name} quota is unknown, trying anyway within 30 seconds"
    for label, left, reserve in (("5h", pool["rem_5h"], five), ("7d", pool["rem_7d"], weekly)):
        if left <= reserve:
            return "quota", f"{name} has {left:.0f}% of its {label} quota left and needs more than {reserve}%"
    return "ready", "Starting within 30 seconds"


def _daily_due(daily_time: str, now: int, *, previous: int | None = None) -> int:
    hour, minute = map(int, daily_time.split(":"))
    today = datetime.fromtimestamp(now)
    due = today.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
    if int(due.timestamp()) < now or (
        previous is not None and datetime.fromtimestamp(previous).date() == due.date()
    ):
        due += timedelta(days=1)
    return int(due.timestamp())


class TaskQueue:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    cwd TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    worker TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    model TEXT NOT NULL,
                    schedule TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    due_at INTEGER,
                    after_id INTEGER REFERENCES tasks(id),
                    daily_time TEXT NOT NULL,
                    reset_after INTEGER NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    result TEXT NOT NULL DEFAULT ''
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_running_task
                    ON tasks(status) WHERE status = 'running';
                CREATE TABLE IF NOT EXISTS chat_waits (
                    task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
                    provider TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    started_ms INTEGER NOT NULL,
                    label TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_history (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL REFERENCES tasks(id),
                    status TEXT NOT NULL,
                    result TEXT NOT NULL,
                    finished_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS task_history_by_task
                    ON task_history(task_id, status);
                CREATE TABLE IF NOT EXISTS queue_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    paused INTEGER NOT NULL DEFAULT 0,
                    five INTEGER NOT NULL DEFAULT 0,
                    weekly INTEGER NOT NULL DEFAULT 0
                );
                INSERT OR IGNORE INTO queue_settings (id) VALUES (1);
                """
            )
            if "effort" not in {row["name"] for row in con.execute("PRAGMA table_info(tasks)")}:
                con.execute("ALTER TABLE tasks ADD COLUMN effort TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            with con:
                if write:
                    con.execute("BEGIN IMMEDIATE")
                yield con
        finally:
            con.close()

    @staticmethod
    def _settings(con: sqlite3.Connection) -> dict[str, Any]:
        settings = dict(con.execute("SELECT paused, five, weekly FROM queue_settings").fetchone())
        settings["paused"] = bool(settings["paused"])
        return settings

    def settings(self) -> dict[str, Any]:
        with self._connect() as con:
            return self._settings(con)

    def pending(self, now: int) -> bool:
        """Avoid extra log scans while all known deadlines are in the future."""
        with self._connect() as con:
            return bool(con.execute(
                """SELECT 1 FROM queue_settings WHERE paused = 0
                   AND EXISTS (
                       SELECT 1 FROM tasks WHERE status = 'queued' AND (
                           due_at <= ? OR EXISTS (
                               SELECT 1 FROM task_history
                               WHERE task_id = tasks.after_id AND status = 'done'
                           )
                       )
                   )""", (now,)
            ).fetchone())

    def set_paused(self, paused: bool) -> None:
        with self._connect(write=True) as con:
            con.execute("UPDATE queue_settings SET paused = ?", (int(paused),))

    def set_reserves(self, five: int, weekly: int) -> None:
        if not (0 <= five <= 100 and 0 <= weekly <= 100):
            raise ValueError("Reserves must be between 0 and 100")
        with self._connect(write=True) as con:
            con.execute("UPDATE queue_settings SET five = ?, weekly = ?", (five, weekly))

    @staticmethod
    def _reset_due(worker: str, pools: dict, after: int) -> int | None:
        resets = (p.get("resets_5h_at") for p in _candidates(worker, pools).values())
        return min((int(t) for t in resets if t is not None and t > after), default=None)

    def add(
        self, *, cwd: str, prompt: str, worker: str, mode: str, schedule: str,
        model: str = "", effort: str = "", after_id: int | None = None, daily_time: str = "",
        chat: dict | None = None, start_at: str = "",
        pools: dict, now: int,
    ) -> int:
        if worker not in (*PROVIDERS, "auto") or mode not in ("review", "write", "direct"):
            raise ValueError("Invalid worker or task mode")
        if not isinstance(schedule, str) or schedule not in SCHEDULES:
            raise ValueError("Invalid schedule")
        if not isinstance(cwd, str) or not isinstance(prompt, str):
            raise ValueError("Working directory and prompt must be text")
        if not cwd.strip() or not prompt.strip():
            raise ValueError("Working directory and prompt are required")
        if not isinstance(model, str) or not isinstance(daily_time, str):
            raise ValueError("Model and daily time must be text")
        if worker == "auto" and model:
            raise ValueError("Choose a specific worker to override its model")
        if effort and (worker == "auto" or effort not in VALID_EFFORTS):
            raise ValueError("Choose a specific worker and a valid effort")

        due_at = None
        if schedule == "chat" and not (
            isinstance(chat, dict) and chat.get("status") in ("working", "needs_input")
            and all(isinstance(chat.get(k), str) and chat[k] for k in ("provider", "session_id", "label"))
            and type(chat.get("updated_at_ms")) is int and 0 < chat["updated_at_ms"] < 2**63
        ):
            raise ValueError("Select a running chat first.")
        if schedule in RESET_SCHEDULES:
            due_at = self._reset_due(worker, pools, now)
        elif schedule == "once":
            due_at = _once_due(start_at, now)
        elif schedule == "daily":
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", daily_time):
                raise ValueError("Daily time must use HH:MM")
            due_at = _daily_due(daily_time, now)
        elif schedule == "available":
            due_at = now

        with self._connect(write=True) as con:
            if schedule == "after":
                if type(after_id) is not int or not 0 < after_id < 2**63:
                    raise ValueError("Predecessor task ID must be a positive integer")
                if not con.execute("SELECT 1 FROM tasks WHERE id = ?", (after_id,)).fetchone():
                    raise ValueError("Select an existing predecessor task")
            else:
                after_id = None
            cursor = con.execute(
                """INSERT INTO tasks (cwd, prompt, worker, mode, model, schedule, due_at,
                                      after_id, daily_time, reset_after, effort)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (cwd, prompt, worker, mode, model, schedule, due_at, after_id, daily_time, now, effort),
            )
            task_id = int(cursor.lastrowid)
            if schedule == "chat":
                # Older tracker processes must not claim a new, unfamiliar schedule.
                con.execute("UPDATE tasks SET status = 'waiting' WHERE id = ?", (task_id,))
                con.execute(
                    "INSERT INTO chat_waits (task_id, provider, session_id, started_ms, label) VALUES (?,?,?,?,?)",
                    (task_id, chat["provider"], chat["session_id"], chat["updated_at_ms"], chat["label"]),
                )
            return task_id

    def observe_completions(self, sessions: list[dict]) -> bool:
        """Latch a matching Stop even while paused or waiting for quota."""
        events = [
            (s["updated_at_ms"] // 1000, s["provider"], s["session_id"], s["updated_at_ms"])
            for s in sessions if s["status"] == "done" and s.get("event") == "Stop"
        ]
        if not events:
            return False
        with self._connect(write=True) as con:
            return con.executemany(
                """UPDATE tasks SET due_at = ?, status = 'queued'
                   WHERE schedule = 'chat' AND status = 'waiting'
                   AND id IN (SELECT task_id FROM chat_waits
                              WHERE provider = ? AND session_id = ? AND started_ms < ?)""",
                events,
            ).rowcount > 0

    def claim(self, pools: dict, now: int) -> dict | None:
        with self._connect(write=True) as con:
            settings = self._settings(con)
            running = con.execute("SELECT 1 FROM tasks WHERE status = 'running'").fetchone()
            rows = con.execute(
                """SELECT tasks.* FROM tasks WHERE status = 'queued' AND (
                       schedule != 'after' OR EXISTS (
                           SELECT 1 FROM task_history
                           WHERE task_id = tasks.after_id AND status = 'done'
                       )
                   ) ORDER BY id"""
            ).fetchall()
            claimed = None
            for task in rows:
                due_at = task["due_at"]
                if task["schedule"] in RESET_SCHEDULES and (due_at is None or task["worker"] == "auto"):
                    observed = self._reset_due(task["worker"], pools, task["reset_after"])
                    if observed is not None and (due_at is None or observed < due_at):
                        due_at = observed
                        con.execute("UPDATE tasks SET due_at = ? WHERE id = ?", (due_at, task["id"]))
                    if due_at is None:
                        continue
                if settings["paused"] or running or claimed:
                    continue
                if due_at is not None and due_at > now:
                    continue
                worker = select_worker(task["worker"], pools, settings["five"], settings["weekly"], now)
                if worker is None:
                    continue
                route = f"Auto selected {worker.capitalize()}." if task["worker"] == "auto" else ""
                con.execute("UPDATE tasks SET status = 'running', result = ? WHERE id = ?", (route, task["id"]))
                claimed = dict(task, status="running", due_at=due_at, worker=worker, result=route)
            return claimed

    @staticmethod
    def _complete(
        con: sqlite3.Connection, task: sqlite3.Row, status: str, result: str, now: int,
    ) -> None:
        task_id = task["id"]
        if task["cancel_requested"]:
            status = "cancelled"
        if task["worker"] == "auto" and task["status"] == "running":
            result = task["result"] + "\n" + result
        con.execute(
            "INSERT INTO task_history (task_id, status, result, finished_at) VALUES (?, ?, ?, ?)",
            (task_id, status, result, now),
        )
        due_at = task["due_at"]
        if status in {"done", "failed"}:
            if task["schedule"] == "daily":
                status, due_at = "queued", _daily_due(task["daily_time"], now, previous=due_at)
            elif task["schedule"] == "every_reset":
                status, due_at = "queued", None
        con.execute(
            """UPDATE tasks SET status = ?, due_at = ?, reset_after = ?,
                                result = ?, cancel_requested = 0 WHERE id = ?""",
            (status, due_at, now, result, task_id),
        )

    def finish(self, task_id: int, status: str, result: str, now: int) -> None:
        if status not in {"done", "failed", "cancelled"}:
            raise ValueError("Invalid task outcome")
        with self._connect(write=True) as con:
            task = con.execute(
                "SELECT * FROM tasks WHERE id = ? AND status = 'running'", (task_id,),
            ).fetchone()
            if task:
                self._complete(con, task, status, result, now)

    def cancel(self, task_id: int) -> None:
        with self._connect(write=True) as con:
            task = con.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task and task["status"] == "running":
                con.execute("UPDATE tasks SET cancel_requested = 1 WHERE id = ?", (task_id,))
            elif task and task["status"] in ("queued", "waiting"):
                self._complete(con, task, "cancelled", "Cancelled", int(time.time()))

    def cancelled(self, task_id: int) -> bool:
        with self._connect() as con:
            task = con.execute(
                "SELECT status, cancel_requested FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            return bool(task and (task["cancel_requested"] or task["status"] == "cancelled"))

    def recover(self, now: int | None = None) -> int | None:
        """Resolve an abandoned claim after gaining exclusive ownership of the worker."""
        if now is None:
            now = int(time.time())
        with self._connect(write=True) as con:
            task = con.execute("SELECT * FROM tasks WHERE status = 'running'").fetchone()
            if task:
                self._complete(con, task, "interrupted", "Tracker stopped during execution", now)
            return task["id"] if task else None

    def tasks(self) -> list[dict]:
        with self._connect() as con:
            return [
                dict(row) for row in con.execute(
                    """SELECT id, cwd, prompt, worker, mode, model, schedule, status, due_at,
                              after_id, daily_time, result, cancel_requested, effort, label AS chat_label
                       FROM tasks LEFT JOIN chat_waits ON task_id = id ORDER BY id"""
                )
            ]

    def history(self) -> list[dict]:
        with self._connect() as con:
            return [
                dict(row) for row in con.execute(
                    "SELECT task_id, status, result, finished_at FROM task_history ORDER BY id DESC"
                )
            ]
