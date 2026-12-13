"""Usage-aware CLI task delegation router for Claude Code (home base -> Codex / Antigravity)."""

from __future__ import annotations

import argparse
import glob
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from advisor import compute_advice
from config import DB_PATH, DEFAULT_LIMITS, load_config
from db import UsageDB
from parsers import sync_all

PLANS_ROOT = Path(r"C:\Users\iF3LL\Documents\code grind\_plans")


def _user_profile() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def find_codex_bin() -> str | None:
    """Locate codex.exe on PATH or inside VS Code's OpenAI extension."""
    on_path = shutil.which("codex")
    if on_path:
        return on_path
    pattern = str(
        _user_profile()
        / ".vscode"
        / "extensions"
        / "openai.chatgpt-*"
        / "bin"
        / "windows-x86_64"
        / "codex.exe"
    )
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else None


def find_agy_bin() -> str | None:
    """Locate agy.exe on PATH or under %USERPROFILE%\\.gemini\\bin."""
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    candidate = _user_profile() / ".gemini" / "bin" / "agy.exe"
    return str(candidate) if candidate.exists() else None


def _sanitize_project_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-")
    return cleaned or "default"


def ensure_project_plans(project_name: str, plans_root: Path = PLANS_ROOT) -> dict[str, Path]:
    """Ensure central _plans/<project>/ directory, plans/, done/, and HANDOFF.md exist."""
    safe_name = _sanitize_project_name(project_name)
    proj_dir = Path(plans_root) / safe_name
    plans_dir = proj_dir / "plans"
    done_dir = proj_dir / "done"
    plans_dir.mkdir(parents=True, exist_ok=True)
    done_dir.mkdir(parents=True, exist_ok=True)

    handoff_path = proj_dir / "HANDOFF.md"
    if not handoff_path.exists():
        handoff_path.write_text(
            f"# {safe_name} Handoff\n\n"
            "## Current State\n"
            "- Initialized shared handoff file.\n\n"
            "## Last Worker Changes\n"
            "- None yet.\n\n"
            "## Verification\n"
            "- Not run yet.\n\n"
            "## Next / Open\n"
            "- Ready for next task.\n",
            encoding="utf-8",
        )

    return {
        "project_dir": proj_dir,
        "handoff": handoff_path,
        "plans": plans_dir,
        "done": done_dir,
    }


def _compute_pool_percentages(db: UsageDB, cfg: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], int]:
    dual = db.query_dual_window_usage(reset_anchors=cfg.get("reset_anchors"))
    now_ts = int(dual["now_ts"])
    providers = dual["providers"]
    limits = cfg.get("limits") or DEFAULT_LIMITS

    pools: dict[str, dict[str, Any]] = {}
    for key, label, short in (
        ("claude_code", "Claude Code", "Claude"),
        ("antigravity_gemini", "Antigravity (Gemini)", "AG Gemini"),
        ("antigravity_partner", "Antigravity (Partner)", "AG Partner"),
    ):
        st = providers[key]
        lim = limits.get(key) or DEFAULT_LIMITS[key]
        lim_5h = max(1.0, float(lim.get("5h") or DEFAULT_LIMITS[key]["5h"]))
        lim_7d = max(1.0, float(lim.get("7d") or DEFAULT_LIMITS[key]["7d"]))
        rem_5h = max(0.0, min(100.0, 100.0 - (st["w_5h"] / lim_5h) * 100.0))
        rem_7d = max(0.0, min(100.0, 100.0 - (st["w_7d"] / lim_7d) * 100.0))
        pools[key] = {
            "label": label,
            "short": short,
            "rem_5h": round(rem_5h, 1),
            "rem_7d": round(rem_7d, 1),
            "resets_5h_at": st["resets_5h_at"],
            "resets_7d_at": st["resets_7d_at"],
        }

    rl = dual.get("codex_rate_limits")
    if rl:
        p_used = 0.0 if rl["primary_expired"] else float(rl["primary_used_pct"] or 0.0)
        s_used = 0.0 if rl["secondary_expired"] else float(rl["secondary_used_pct"] or 0.0)
        p_rem = max(0.0, min(100.0, 100.0 - p_used))
        s_rem = max(0.0, min(100.0, 100.0 - s_used))
        r5 = None if rl["primary_expired"] else rl["primary_resets_at"]
        r7 = None if rl["secondary_expired"] else rl["secondary_resets_at"]
    else:
        p_rem, s_rem, r5, r7 = 100.0, 100.0, None, None

    pools["codex"] = {
        "label": "Codex",
        "short": "Codex",
        "rem_5h": round(p_rem, 1),
        "rem_7d": round(s_rem, 1),
        "resets_5h_at": r5,
        "resets_7d_at": r7,
    }
    return pools, now_ts


def choose_worker(
    db: UsageDB,
    cfg: dict[str, Any],
    do_sync: bool = True,
    codex_bin: str | None = None,
    agy_bin: str | None = None,
) -> dict[str, Any]:
    """Check usage across pools and pick the best offload worker (codex or gemini)."""
    if do_sync:
        sync_all(db, cfg)

    pools, now_ts = _compute_pool_percentages(db, cfg)
    advice = compute_advice(pools, now_ts=now_ts, preferred="claude_code")

    claude = pools["claude_code"]
    offload_recommended = (claude["rem_7d"] <= 20.0) or (claude["rem_5h"] <= 20.0)

    resolved_codex = codex_bin if codex_bin is not None else find_codex_bin()
    resolved_agy = agy_bin if agy_bin is not None else find_agy_bin()

    candidates: list[tuple[tuple[float, float], str]] = []
    if resolved_codex:
        c = pools["codex"]
        candidates.append(((min(c["rem_5h"], c["rem_7d"]), c["rem_7d"]), "codex"))
    if resolved_agy:
        g = pools["antigravity_gemini"]
        candidates.append(((min(g["rem_5h"], g["rem_7d"]), g["rem_7d"]), "gemini"))

    candidates.sort(key=lambda item: item[0], reverse=True)
    recommended_worker = candidates[0][1] if candidates else None

    return {
        "now_ts": now_ts,
        "pools": pools,
        "advice": advice,
        "offload_recommended": offload_recommended,
        "recommended_worker": recommended_worker,
        "binaries": {
            "codex": resolved_codex,
            "gemini": resolved_agy,
        },
    }


def build_codex_cmd(
    codex_bin: str,
    cwd: str,
    last_msg_path: Path,
    mode: str = "write",
    model: str | None = None,
    plans_root: Path = PLANS_ROOT,
) -> list[str]:
    """Build non-interactive codex exec command."""
    sandbox = "workspace-write" if mode == "write" else "read-only"
    cmd = [
        codex_bin,
        "exec",
        "-C",
        str(cwd),
        "--add-dir",
        str(plans_root),
        "-s",
        sandbox,
        "--skip-git-repo-check",
        "-o",
        str(last_msg_path),
    ]
    if model:
        cmd.extend(["-m", model])
    cmd.append("-")
    return cmd


def build_agy_cmd(
    agy_bin: str,
    brief_path: Path,
    mode: str = "write",
    model: str | None = None,
    plans_root: Path = PLANS_ROOT,
) -> list[str]:
    """Build non-interactive Antigravity (agy.exe) print-mode command."""
    agy_mode = "auto" if mode == "write" else "plan"
    cmd = [
        agy_bin,
        "--print",
        f"Read and execute the task brief in {brief_path}",
        "--mode",
        agy_mode,
        "--add-dir",
        str(plans_root),
    ]
    if model:
        cmd.extend(["--model", model])
    return cmd


def _compose_worker_prompt(
    task: str,
    cwd: str,
    handoff_path: Path,
    plan_path: str | None,
    mode: str,
) -> str:
    lines = [
        f"Working directory: {cwd}",
        f"Shared handoff file: {handoff_path}",
    ]
    if plan_path:
        lines.append(f"Plan file: {plan_path}")
    lines.extend(
        [
            "",
            "Instructions:",
            f"1. Read `{handoff_path}` first for current project state"
            + (f" and `{plan_path}` for the plan." if plan_path else "."),
            f"2. Mode is `{mode}`. "
            + (
                "Implement the requested changes cleanly and run relevant tests/checks."
                if mode == "write"
                else "Inspect/review only; do NOT edit project source files."
            ),
            f"3. Before finishing, update `{handoff_path}` concisely (keep <= 40 lines) with sections: "
            "Current State, Last Worker Changes (files touched), Verification (command + result), Next / Open.",
            "4. Keep your final stdout response concise: what changed, what was verified, and any open items.",
            "",
            "Task:",
            task.strip(),
        ]
    )
    return "\n".join(lines)


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    db = UsageDB(DB_PATH)
    res = choose_worker(db, cfg, do_sync=not args.no_sync)
    proj_name = args.project or Path.cwd().name
    paths = ensure_project_plans(proj_name)

    payload = {
        "project": _sanitize_project_name(proj_name),
        "handoff_path": str(paths["handoff"]),
        "offload_recommended": res["offload_recommended"],
        "recommended_worker": res["recommended_worker"],
        "advice": res["advice"],
        "pools": res["pools"],
        "binaries": res["binaries"],
    }

    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print("=== Usage & Delegation Status ===")
    for key in ("claude_code", "codex", "antigravity_gemini", "antigravity_partner"):
        p = res["pools"][key]
        print(f"  {p['label']:<22} 5h: {p['rem_5h']:5.1f}% left  |  7d: {p['rem_7d']:5.1f}% left")
    print(f"  Offload from Claude:   {'YES' if res['offload_recommended'] else 'No (Claude healthy)'}")
    print(f"  Recommended worker:    {res['recommended_worker'] or 'NONE FOUND'}")
    print(f"  Advisor split:         {res['advice']['split_line']}")
    print(f"  Binaries:              codex={bool(res['binaries']['codex'])}, agy={bool(res['binaries']['gemini'])}")
    print(f"  Handoff file:          {paths['handoff']}")
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    paths = ensure_project_plans(args.project)
    print(f"# Handoff path: {paths['handoff']}")
    print(paths["handoff"].read_text(encoding="utf-8", errors="replace"))
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    cwd_path = Path(args.cwd).resolve()
    if not cwd_path.is_dir():
        print(f"Working directory does not exist: {cwd_path}", file=sys.stderr)
        return 2

    project_name = args.project or cwd_path.name
    paths = ensure_project_plans(project_name)

    cfg = load_config()
    db = UsageDB(DB_PATH)

    worker = args.worker
    if worker == "auto":
        decision = choose_worker(db, cfg, do_sync=True)
        worker = decision["recommended_worker"]
        if not worker:
            print("No worker binary (codex.exe or agy.exe) found on this system.", file=sys.stderr)
            return 2
        binaries = decision["binaries"]
    else:
        binaries = {"codex": find_codex_bin(), "gemini": find_agy_bin()}

    binary = binaries.get(worker)
    if not binary:
        print(f"Requested worker '{worker}' binary not found.", file=sys.stderr)
        return 2

    prompt = _compose_worker_prompt(
        task=args.task,
        cwd=str(cwd_path),
        handoff_path=paths["handoff"],
        plan_path=args.plan,
        mode=args.mode,
    )

    t0 = time.time()
    output_text = ""
    rc = 1

    if worker == "codex":
        with tempfile.TemporaryDirectory() as tmp:
            last_msg_path = Path(tmp) / "codex_last_msg.txt"
            cmd = build_codex_cmd(
                codex_bin=binary,
                cwd=str(cwd_path),
                last_msg_path=last_msg_path,
                mode=args.mode,
                model=args.model,
            )
            try:
                proc = subprocess.run(
                    cmd,
                    input=prompt,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=args.timeout,
                )
                rc = proc.returncode
                if last_msg_path.exists():
                    output_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
                if not output_text:
                    output_text = (proc.stdout or proc.stderr or "").strip()
            except subprocess.TimeoutExpired:
                rc = 124
                output_text = f"Worker '{worker}' timed out after {args.timeout}s."
    else:
        brief_path = paths["project_dir"] / ".last_brief.md"
        brief_path.write_text(prompt, encoding="utf-8")
        cmd = build_agy_cmd(
            agy_bin=binary,
            brief_path=brief_path,
            mode=args.mode,
            model=args.model,
        )
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd_path),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=args.timeout,
            )
            rc = proc.returncode
            output_text = (proc.stdout or proc.stderr or "").strip()
        except subprocess.TimeoutExpired:
            rc = 124
            output_text = f"Worker '{worker}' timed out after {args.timeout}s."

    duration = time.time() - t0
    try:
        sync_all(db, cfg)
    except Exception:
        pass

    print(f"=== Delegated Run Complete ===")
    print(f"worker={worker} exit_code={rc} duration={duration:.1f}s")
    print(f"handoff={paths['handoff']}")
    print("--- Worker Output ---")
    print(output_text)
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Usage-aware task router for Claude Code")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show live usage headroom & recommended worker")
    p_status.add_argument("--project", default=None, help="Project name under _plans/")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.add_argument("--no-sync", action="store_true", help="Skip incremental log sync")

    p_handoff = sub.add_parser("handoff", help="Ensure and print _plans/<project>/HANDOFF.md")
    p_handoff.add_argument("--project", required=True, help="Project name under _plans/")
    p_handoff.add_argument("--init", action="store_true", help="Initialize if missing")

    p_run = sub.add_parser("run", help="Run a delegated task via codex or gemini (agy)")
    p_run.add_argument("--cwd", required=True, help="Target repository/working directory")
    p_run.add_argument("--task", required=True, help="Task brief for the worker")
    p_run.add_argument("--worker", choices=["auto", "codex", "gemini"], default="auto")
    p_run.add_argument("--model", default=None, help="Optional model override")
    p_run.add_argument("--plan", default=None, help="Optional plan file path")
    p_run.add_argument("--project", default=None, help="Project name under _plans/ (defaults to cwd folder name)")
    p_run.add_argument("--mode", choices=["write", "review"], default="write")
    p_run.add_argument("--timeout", type=int, default=600, help="Timeout in seconds (default 600)")

    args = parser.parse_args(argv)
    if args.command == "status":
        return _cmd_status(args)
    if args.command == "handoff":
        return _cmd_handoff(args)
    if args.command == "run":
        return _cmd_run(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
