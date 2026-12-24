"""Run one queued task and retain its logs and optional Git worktree."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
from collections.abc import Callable

import delegate


WORKER_TIMEOUT = 10 * 60 * 60
POLL_INTERVAL = 0.2
PREVIEW_BYTES = 4000
WINDOW_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=30, creationflags=WINDOW_FLAGS,
    )


def _stop_worker(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        try:
            subprocess.run(
                [str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "taskkill.exe"),
                 "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=5, creationflags=WINDOW_FLAGS,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def _tail(path: Path) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - PREVIEW_BYTES))
        text = stream.read().decode("utf-8", errors="replace").strip()
    return ("…\n" if size > PREVIEW_BYTES else "") + text


def _claude_result(log: Path) -> tuple[str, bool]:
    result = ("", False)
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "result":
                message = event.get("result") or event.get("errors") or ""
                result = (str(message)[:PREVIEW_BYTES], bool(event.get("is_error")))
    return result


def _changes(worktree: Path, base: str) -> str:
    status = _git(worktree, "status", "--short", "--untracked-files=normal")
    commits = _git(worktree, "log", "-5", "--oneline", f"{base}..HEAD")
    if status.returncode or commits.returncode:
        return "Could not summarize worktree changes."
    lines = (commits.stdout + status.stdout).splitlines()
    if not lines:
        return "No worktree changes."
    remainder = f"\n… and {len(lines) - 12} more" if len(lines) > 12 else ""
    return "Worktree changes\n" + "\n".join(lines[:12]) + remainder


def _copy_referenced_plans(source: Path, destination: Path, prompt: str) -> None:
    """Include named local plan files absent from the detached checkout."""
    for name in re.findall(r"(?<![\w./\\])plans[/\\]([\w.-]+\.md)\b", prompt, re.IGNORECASE):
        plan = source / "plans" / name
        target = destination / "plans" / name
        if target.exists() or not plan.is_file():
            continue
        if not plan.resolve().is_relative_to(source) or not target.resolve().is_relative_to(destination):
            raise ValueError("Plan path leaves the project folder")
        target.parent.mkdir(exist_ok=True)
        with plan.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)


def worker_binary(worker: str) -> str | None:
    finder = {
        "codex": delegate.find_codex_bin,
        "claude": delegate.find_claude_bin,
        "gemini": delegate.find_agy_bin,
    }[worker]
    binary = finder()
    if not binary:
        return None
    path = Path(binary).resolve()
    if not path.is_file() or (os.name == "nt" and path.suffix.lower() not in (".exe", ".com")):
        return None
    return str(path)


def run_task(task: dict, run_dir: Path, cancelled: Callable[[], bool]) -> tuple[str, str]:
    """Return a terminal queue status and the worker response with artifact paths."""
    run_dir = run_dir.resolve()
    stdout_log = run_dir / "worker.log"
    stderr_log = run_dir / "stderr.log"
    worktree = None
    status = "failed"
    result = ""
    try:
        worker, mode = task["worker"], task["mode"]
        if worker not in delegate.WORKERS or mode not in ("review", "write", "direct"):
            return "failed", "Invalid worker or task mode."
        if cancelled():
            return "cancelled", "Cancelled before launch."
        worker_mode = "review" if mode == "review" else "write"
        cwd = Path(task["cwd"]).resolve(strict=True)
        if not cwd.is_dir():
            return "failed", f"Working directory is not a folder. {cwd}"
        root = None
        if mode == "write":
            repo = _git(cwd, "rev-parse", "--show-toplevel")
            head = _git(cwd, "rev-parse", "--verify", "HEAD") if not repo.returncode else None
            if head is None or head.returncode:
                return "failed", "Write tasks require a Git repository with a committed HEAD."
            root = Path(repo.stdout.strip()).resolve()
            base = head.stdout.strip()
            if run_dir.is_relative_to(root):
                return "failed", "The run directory must be outside the source checkout."
        binary = worker_binary(worker)
        if not binary:
            return "failed", f"Native worker executable not found for {worker}."
        model, effort = delegate.resolve_worker_model_and_effort(
            worker, model=task.get("model"), effort=task.get("effort"))
        run_dir.mkdir(parents=True, exist_ok=True)
        if root is not None:
            target = run_dir / "worktree"
            add = _git(root, "-c", f"core.hooksPath={run_dir / 'empty-hooks'}",
                       "worktree", "add", "--detach", str(target), base)
            if add.returncode:
                return "failed", f"Could not create worktree. {add.stderr.strip()}"
            worktree = target
            source = cwd
            cwd = worktree / cwd.relative_to(root)
            _copy_referenced_plans(source, cwd, task["prompt"])

        brief = run_dir / "brief.md"
        rule = {
            "review": "Review only. Do not modify the working folder.",
            "write": "Make changes only in the assigned worktree. Leave changes for review. "
                     "Do not commit, push, merge, or modify another checkout.",
            "direct": "Make changes directly in this folder. Leave changes for review. "
                      "Do not commit, push, or merge.",
        }[mode]
        brief.write_text(
            f"Run this queued task from {cwd}. {rule}\n"
            f"Keep any task notes in {run_dir} and report the outcome and checks.\n\n"
            f"{task['prompt']}",
            encoding="utf-8",
        )
        final = run_dir / "final.txt"
        if worker == "codex":
            cmd = delegate.build_codex_cmd(
                binary, str(cwd), final, mode=worker_mode, model=model, effort=effort, plans_root=run_dir,
            )
        elif worker == "claude":
            cmd = delegate.build_claude_cmd(binary, cwd, run_dir, worker_mode, model, effort)
        else:
            cmd = delegate.build_agy_cmd(
                binary, brief, mode=worker_mode, model=model, effort=effort, plans_root=run_dir,
            )

        if cancelled():
            status, result = "cancelled", "Cancelled before launch."
        else:
            env = {**os.environ, "STEER_INBOX_DIR": str(run_dir / "steer-inbox")}
            with brief.open("rb") as stdin, stdout_log.open("wb") as stdout, stderr_log.open("wb") as stderr:
                proc = subprocess.Popen(
                    cmd, cwd=cwd, env=env, stdin=stdin if worker != "gemini" else subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr, creationflags=WINDOW_FLAGS,
                    start_new_session=os.name != "nt",
                )
                try:
                    deadline = time.monotonic() + WORKER_TIMEOUT
                    while proc.poll() is None:
                        if cancelled():
                            status, result = "cancelled", "Cancelled while worker was running."
                            break
                        if time.monotonic() >= deadline:
                            result = f"Worker timed out after {WORKER_TIMEOUT} seconds."
                            break
                        time.sleep(POLL_INTERVAL)
                finally:
                    if proc.poll() is None:
                        _stop_worker(proc)
            response, reported_error = _claude_result(stdout_log) if worker == "claude" else (_tail(final), False)
            if not result:
                if proc.returncode == 0 and not reported_error:
                    status = "done"
                else:
                    result = f"Worker {worker} reported an error (exit {proc.returncode})."
            response = response or _tail(stdout_log) or _tail(stderr_log)
            result = "\n\n".join(filter(None, (result, response))) or "Worker exited without a response."
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        result = str(exc)

    details = [result]
    if worktree is not None:
        details.append(f"Worktree\n{worktree}")
        try:
            details.append(_changes(worktree, base))
        except (OSError, subprocess.SubprocessError):
            details.append("Could not summarize worktree changes.")
    if stdout_log.is_file():
        details.append(f"Worker log\n{stdout_log}\nErrors\n{stderr_log}")
    final = run_dir / "final.txt"
    if final.is_file():
        details.append(f"Final response\n{final}")
    return status, "\n\n".join(details)
