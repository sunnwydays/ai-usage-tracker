"""Say hi to Codex and Antigravity once, to start their 5-hour windows, then exit.

Windows Task Scheduler runs this at fixed times (install_hi_task.ps1). Claude has its own
cloud scheduled tasks for the same times.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import time

from queue_runner import WINDOW_FLAGS, _stop_worker, worker_binary

PROMPT = "say hi"
TIMEOUT = 120
ATTEMPTS = 3  # The network can take a moment to return after the PC wakes.
RETRY_WAIT = 20
LOG = Path(__file__).resolve().parent / "data" / "hi.log"
LOG_LINES = 200
# An empty folder, so no project instructions are loaded.
WORK_DIR = Path.home() / ".ai-usage-tracker" / "hi"

# The cheapest model of each, at low effort.
COMMANDS = {
    "codex": ["exec", "--skip-git-repo-check", "-s", "read-only",
              "-m", "gpt-6-luna", "--effort", "low", PROMPT],
    "gemini": ["--print", PROMPT, "--model", "gemini-4-hydrogen-low",
               "--print-timeout", f"{TIMEOUT}s"],
}


def _send(worker: str) -> tuple[bool, str]:
    binary = worker_binary(worker)
    if not binary:
        return False, "not installed"
    proc = subprocess.Popen(
        [binary, *COMMANDS[worker]], cwd=WORK_DIR, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        encoding="utf-8", errors="replace", creationflags=WINDOW_FLAGS,
    )
    try:
        out, err = proc.communicate(timeout=TIMEOUT + 10)
    except subprocess.TimeoutExpired:
        _stop_worker(proc)
        return False, "timed out"
    reply = " ".join(out.split())
    if proc.returncode == 0 and reply:
        return True, reply[:120]
    return False, f"exit {proc.returncode}: {' '.join((err or out).split())[-300:]}"


def say_hi(worker: str) -> tuple[bool, str]:
    ok, detail = False, ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            ok, detail = _send(worker)
        except Exception as exc:  # One tool failing must not stop the other.
            ok, detail = False, repr(exc)
        if ok or detail == "not installed":
            break
        if attempt < ATTEMPTS:
            time.sleep(RETRY_WAIT)
    return ok, f"{datetime.now():%Y-%m-%d %H:%M:%S} {worker} {'ok' if ok else 'FAILED'}: {detail}"


def main() -> int:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    LOG.parent.mkdir(exist_ok=True)
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(say_hi, COMMANDS))
    lines = [line for _, line in results]
    old = LOG.read_text(encoding="utf-8").splitlines() if LOG.exists() else []
    LOG.write_text("\n".join((old + lines)[-LOG_LINES:]) + "\n", encoding="utf-8")
    if sys.stdout:  # None under pythonw
        print("\n".join(lines))
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
