"""Usage-aware CLI task router for Claude Code, Codex, and Antigravity."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from advisor import compute_advice
from config import DB_PATH, DEFAULT_LIMITS, get_plans_root, load_config
from db import UsageDB, resolve_pool_remaining
from parsers import sync_all

VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")
VALID_TIERS = ("standard", "deep")
WORKERS = ("codex", "gemini", "claude")
MAX_STEER_CONTINUATIONS = 5
DEFAULT_STEER_POLL_INTERVAL = 0.5
DEFAULT_BRAKE_GRACE_SEC = 15.0
_CODEX_SESSION_RE = re.compile(r"session\s+id:\s*([0-9a-fA-F]{8}-[0-9a-fA-F-]{27})", re.IGNORECASE)


def _user_profile() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def get_steer_inbox_dir() -> Path:
    """Return Steer Inbox directory, matching steer-inbox.mjs."""
    env_dir = os.environ.get("STEER_INBOX_DIR", "").strip()
    if env_dir:
        return Path(os.path.expandvars(os.path.expanduser(env_dir)))
    return _user_profile() / ".claude" / "steer-inbox"


def norm_steer_cwd(p: str | Path | None) -> str | None:
    """Normalize cwd identically to steer-inbox.mjs normCwd()."""
    if p is None:
        return None
    s = str(p).strip()
    if not s:
        return None
    msys = re.match(r"^/([a-zA-Z])(?:/(.*))?$", s)
    if msys:
        s = f"{msys.group(1)}:/{msys.group(2) or ''}"
    return os.path.normpath(os.path.abspath(s)).rstrip("\\/").lower()


def _safe_agent_id(agent_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", str(agent_id))


def _make_steer_agent_id(worker: str) -> str:
    return f"{worker}-{os.getpid()}-{secrets.token_hex(2)}"


def _read_json_safe(file_path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json_atomic(file_path: Path, data: dict[str, Any]) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = file_path.with_name(f"{file_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, file_path)


def register_steer_agent(
    inbox_dir: Path,
    agent_id: str,
    worker: str,
    cwd: str | Path,
    native_hooks: bool,
) -> Path:
    """Register an active delegated worker in Steer Inbox agents/."""
    agent_file = inbox_dir / "agents" / f"{_safe_agent_id(agent_id)}.json"
    _write_json_atomic(
        agent_file,
        {
            "agent_id": agent_id,
            "session_id": None,
            "conversation_id": None,
            "agent_type": worker,
            "cwd": norm_steer_cwd(cwd),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "continuations": 0,
            "pid": os.getpid(),
            "native_hooks": native_hooks,
        },
    )
    return agent_file


def unregister_steer_agent(agent_file: Path) -> None:
    """Remove worker registration from Steer Inbox agents/."""
    try:
        agent_file.unlink(missing_ok=True)
    except OSError:
        pass


def _matches_steer_agent(msg: dict[str, Any], agent_id: str, norm_cwd: str | None) -> bool:
    target_id = msg.get("agent_id")
    if target_id:
        t = str(target_id)
        return agent_id == t or agent_id.startswith(t)
    msg_cwd = msg.get("cwd")
    if msg_cwd:
        return norm_cwd == msg_cwd
    return True


def list_pending_steer_messages(inbox_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    messages_dir = inbox_dir / "messages"
    if not messages_dir.is_dir():
        return []
    out: list[tuple[Path, dict[str, Any]]] = []
    for fp in sorted(messages_dir.glob("*.json"), key=lambda p: p.name):
        data = _read_json_safe(fp)
        if data is not None:
            out.append((fp, data))
    return out


def peek_pending_brake(
    inbox_dir: Path,
    agent_id: str,
    norm_cwd: str | None,
) -> list[tuple[Path, dict[str, Any]]]:
    return [
        (fp, data)
        for fp, data in list_pending_steer_messages(inbox_dir)
        if _matches_steer_agent(data, agent_id, norm_cwd)
        and data.get("mode") == "steer"
        and data.get("brake") is True
    ]


def claim_steer_messages(
    inbox_dir: Path,
    agent_id: str,
    norm_cwd: str | None,
    modes: set[str],
) -> list[dict[str, Any]]:
    pending = list_pending_steer_messages(inbox_dir)
    if not pending:
        return []
    consumed_dir = inbox_dir / "consumed"
    consumed_dir.mkdir(parents=True, exist_ok=True)
    claimed: list[dict[str, Any]] = []
    for fp, data in pending:
        if not _matches_steer_agent(data, agent_id, norm_cwd):
            continue
        if data.get("mode") not in modes:
            continue
        dest = consumed_dir / fp.name
        try:
            os.rename(fp, dest)
            claimed.append(data)
        except (FileNotFoundError, FileExistsError):
            continue
    return claimed


def detect_native_hooks(worker: str) -> bool:
    """Detect whether global native steer-inbox hooks are configured for the worker."""
    override = os.environ.get("DELEGATE_NATIVE_HOOKS", "").strip().lower()
    if override in ("0", "false", "no", "off"):
        return False
    if override in ("1", "true", "yes", "on"):
        return True

    if worker == "gemini":
        data = _read_json_safe(_user_profile() / ".gemini" / "config" / "hooks.json")
        if not isinstance(data, dict):
            return False
        spec = data.get("steer-inbox")
        return isinstance(spec, dict) and spec.get("enabled") is not False

    if worker == "codex":
        data = _read_json_safe(_user_profile() / ".codex" / "hooks.json")
        if not isinstance(data, dict):
            return False
        return "steer-inbox" in json.dumps(data)

    return False


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a child process and its descendants cleanly on Windows or POSIX."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
        except Exception:
            pass
    else:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


def find_codex_bin() -> str | None:
    """Locate codex.exe from CODEX_BIN env var, PATH, or VS Code's OpenAI extension."""
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin:
        p = Path(os.path.expandvars(os.path.expanduser(env_bin)))
        if p.exists():
            return str(p)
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
    """Locate agy.exe from AGY_BIN env var, PATH, or %USERPROFILE%\\.gemini\\bin."""
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        p = Path(os.path.expandvars(os.path.expanduser(env_bin)))
        if p.exists():
            return str(p)
    on_path = shutil.which("agy")
    if on_path:
        return on_path
    candidate = _user_profile() / ".gemini" / "bin" / "agy.exe"
    return str(candidate) if candidate.exists() else None


def find_claude_bin() -> str | None:
    """Locate Claude Code from CLAUDE_BIN, PATH, or the native installer directory."""
    env_bin = os.environ.get("CLAUDE_BIN", "").strip()
    if env_bin:
        candidate = Path(os.path.expandvars(os.path.expanduser(env_bin))).resolve()
        if candidate.is_file():
            return str(candidate)
    executable = "claude.exe" if os.name == "nt" else "claude"
    candidate = _user_profile() / ".local" / "bin" / executable
    return shutil.which("claude") or shutil.which(str(candidate))


def _sanitize_project_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", (name or "").strip()).strip("-")
    return cleaned or "default"


def ensure_project_plans(project_name: str, plans_root: Path | None = None) -> dict[str, Path]:
    """Ensure central plans/<project>/ directory, plans/, done/, and HANDOFF.md exist."""
    root = Path(plans_root) if plans_root is not None else get_plans_root()
    safe_name = _sanitize_project_name(project_name)
    proj_dir = root / safe_name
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


CODEX_MODELS = ("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna")
CLAUDE_MODELS = ("claude-fable-5-2", "claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5")
GEMINI_MODELS = tuple(f"gemini-{name}-medium" for name in ("4-hydrogen", "4-neon", "4-carbon", "helium"))


def worker_models(worker: str) -> list[str]:
    """Model IDs to offer for a worker; Codex's own cache wins over the built-in list."""
    if worker != "codex":
        return list({"claude": CLAUDE_MODELS, "gemini": GEMINI_MODELS}.get(worker, ()))
    cache = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
    try:
        models = json.loads(cache.read_text(encoding="utf-8"))["models"]
        listed = [m["slug"] for m in models if m.get("visibility") == "list"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        listed = []
    return listed or list(CODEX_MODELS)


def worker_efforts(worker: str, model: str = "") -> list[str]:
    """Reasoning efforts to offer for a worker and model."""
    if worker != "gemini":
        return list(VALID_EFFORTS) if worker in ("codex", "claude") else []
    top = 3 if "carbon" in model else 4
    return list(VALID_EFFORTS[:top])


def resolve_worker_model_and_effort(
    worker: str,
    tier: str = "standard",
    model: str | None = None,
    effort: str | None = None,
) -> tuple[str, str]:
    """Resolve model ID and reasoning effort from args and .env defaults."""
    norm_tier = "deep" if tier == "deep" else "standard"

    standard, deep = {
        "codex": ("gpt-6.2-sol", "gpt-6.2-astra"),
        "gemini": ("gemini-4-hydrogen-medium", "gemini-4-neon-medium"),
        "claude": ("claude-sonnet-5-6", "claude-opus-5-6"),
    }[worker]
    prefix = f"DELEGATE_{worker.upper()}"
    env_effort = os.environ.get(f"{prefix}_EFFORT", "medium").strip().lower()
    resolved_effort = (effort or env_effort or "medium").strip().lower()
    if resolved_effort not in VALID_EFFORTS:
        resolved_effort = "medium"

    if model and model.strip():
        resolved_model = model.strip()
    elif norm_tier == "deep":
        resolved_model = (os.environ.get(f"{prefix}_DEEP_MODEL") or deep).strip()
    else:
        resolved_model = (os.environ.get(f"{prefix}_MODEL") or standard).strip()

    # Align Antigravity model suffix (-low/-medium/-high) when effort is explicitly selected
    if worker == "gemini" and effort:
        resolved_model = re.sub(r"-(low|medium|high|xhigh)$", f"-{resolved_effort}", resolved_model)

    return resolved_model, resolved_effort


def _compute_pool_percentages(db: UsageDB, cfg: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], int]:
    dual = db.query_dual_window_usage(reset_anchors=cfg.get("reset_anchors"))
    now_ts = int(dual["now_ts"])
    providers = dual["providers"]
    rate_limits = dual.get("rate_limits") or {}
    limits = cfg.get("limits") or DEFAULT_LIMITS
    calibrated = cfg.get("calibrated") or {}
    show_partner = bool(cfg.get("show_antigravity_partner", False))

    pool_defs = [
        ("claude_code", "Claude Code", "Claude"),
        (
            "antigravity_gemini",
            "Antigravity (Gemini)" if show_partner else "Antigravity",
            "AG Gemini" if show_partner else "Antigravity",
        ),
    ]
    if show_partner:
        pool_defs.append(("antigravity_partner", "Antigravity (Partner)", "AG Partner"))

    pools: dict[str, dict[str, Any]] = {}
    for key, label, short in pool_defs:
        st = providers[key]
        lim = limits.get(key) or DEFAULT_LIMITS[key]
        res = resolve_pool_remaining(
            key,
            st,
            lim,
            rate_limits,
            now_ts,
            calibrated=bool(calibrated.get(key)),
        )
        pools[key] = {
            "label": label,
            "short": short,
            "rem_5h": round(res["rem_5h"], 1),
            "rem_7d": round(res["rem_7d"], 1),
            "resets_5h_at": res["resets_5h_at"],
            "resets_7d_at": res["resets_7d_at"],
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
            "claude": find_claude_bin(),
        },
    }


def _dedup_dirs(extra_dirs: list[str] | None, exclude: list[str] | None = None) -> list[str]:
    seen = {norm_steer_cwd(p) for p in (exclude or []) if p}
    out: list[str] = []
    for d in extra_dirs or []:
        if not d:
            continue
        nd = norm_steer_cwd(d)
        if nd and nd not in seen:
            seen.add(nd)
            out.append(str(d))
    return out


def build_codex_cmd(
    codex_bin: str,
    cwd: str,
    last_msg_path: Path,
    mode: str = "write",
    model: str | None = None,
    effort: str = "medium",
    plans_root: Path | None = None,
    images: list[str] | None = None,
    extra_dirs: list[str] | None = None,
) -> list[str]:
    """Build non-interactive codex exec command with model and reasoning effort."""
    plans = Path(plans_root) if plans_root is not None else get_plans_root()
    sandbox = "workspace-write" if mode == "write" else "read-only"
    cmd = [
        codex_bin,
        "exec",
        "-C",
        str(cwd),
        "--add-dir",
        str(plans),
        "-s",
        sandbox,
        "--skip-git-repo-check",
    ]
    for d in _dedup_dirs(extra_dirs, exclude=[cwd, str(plans)]):
        cmd.extend(["--add-dir", d])
    for img in images or []:
        if img:
            cmd.extend(["-i", str(img)])
    cmd.extend(["-o", str(last_msg_path)])
    if model:
        cmd.extend(["-m", model])
    if effort:
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
    cmd.append("-")
    return cmd


def build_codex_resume_cmd(
    codex_bin: str,
    session_id: str,
    last_msg_path: Path,
    model: str | None = None,
    effort: str = "medium",
    images: list[str] | None = None,
) -> list[str]:
    """Build non-interactive codex exec resume command for an existing session."""
    cmd = [
        codex_bin,
        "exec",
        "resume",
        "--skip-git-repo-check",
    ]
    for img in images or []:
        if img:
            cmd.extend(["-i", str(img)])
    cmd.extend(["-o", str(last_msg_path)])
    if model:
        cmd.extend(["-m", model])
    if effort:
        cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
    cmd.extend([session_id, "-"])
    return cmd


def build_agy_cmd(
    agy_bin: str,
    brief_path: Path,
    mode: str = "write",
    model: str | None = None,
    effort: str = "medium",
    plans_root: Path | None = None,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    extra_dirs: list[str] | None = None,
) -> list[str]:
    """Build non-interactive Antigravity (agy.exe) print-mode command with model and effort."""
    plans = Path(plans_root) if plans_root is not None else get_plans_root()
    agy_mode = "auto" if mode == "write" else "plan"
    prompt_arg = f"Read and execute the task brief in {brief_path}"
    if agent_id:
        prompt_arg += f" [steer:{agent_id}]"
    cmd = [
        agy_bin,
        "--print",
        prompt_arg,
        "--mode",
        agy_mode,
        "--add-dir",
        str(plans),
    ]
    for d in _dedup_dirs(extra_dirs, exclude=[str(plans)]):
        cmd.extend(["--add-dir", d])
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if model:
        cmd.extend(["--model", model])
    if effort:
        cmd.extend(["--effort", effort])
    return cmd


def build_claude_cmd(
    claude_bin: str,
    cwd: Path,
    plans_root: Path,
    mode: str,
    model: str,
    effort: str,
    session_id: str | None = None,
    extra_dirs: list[str] | None = None,
) -> list[str]:
    """Build a Claude Code print-mode command that takes the prompt over stdin."""
    cmd = [
        claude_bin, "--print", "--verbose", "--output-format", "stream-json",
        "--permission-mode", "acceptEdits" if mode == "write" else "plan",
        "--model", model, "--effort", effort,
    ]
    if session_id:
        cmd.extend(["--resume", session_id])
    cmd.extend(["--add-dir", str(plans_root)])
    cmd.extend(_dedup_dirs(extra_dirs, exclude=[str(cwd), str(plans_root)]))
    return cmd


def _compose_worker_prompt(
    task: str,
    cwd: str,
    handoff_path: Path,
    plan_path: str | None,
    mode: str,
    worker: str = "codex",
    model: str = "",
    effort: str = "medium",
    tier: str = "standard",
) -> str:
    """Compose a concise, high-signal engineering prompt for delegated workers."""
    mode_rule = (
        "Mode is `write`: make minimal, idiomatic edits matching the codebase's existing patterns, "
        "and run the project's relevant tests, typechecks, or linters before finishing."
        if mode == "write"
        else "Mode is `review` (read-only): do NOT modify any source files; inspect thoroughly and "
        "report concrete `file:line` findings ordered by severity."
    )

    lines = [
        "Role: You are an expert principal software engineer operating autonomously.",
        "",
        "Context:",
        f"- Working directory: {cwd}",
        f"- Shared handoff file: {handoff_path}",
    ]
    if plan_path:
        lines.append(f"- Plan file: {plan_path}")
    lines.extend(
        [
            f"- Worker config: {worker} | model={model or 'default'} | tier={tier} | effort={effort}",
            "",
            "Engineering Standards:",
            f"1. Read `{handoff_path}`"
            + (f" and `{plan_path}`" if plan_path else "")
            + " plus relevant files before acting. Never guess file paths, symbols, or APIs.",
            f"2. {mode_rule}",
            "3. Subagents & Parallelism: On `deep` or multi-file tasks, parallelize independent read-only "
            "lookups and delegate well-scoped parallel subtasks to subagents if supported by your runtime, "
            "keeping final integration and verification unified. Skip subagents for small 1-2 file edits.",
            "4. Verification: Only report commands and test results you actually ran after your final edit.",
            "5. Output: Keep your final review summary under 15 lines."
            if worker == "claude" and mode == "review"
            else f"5. Handoff & Output: Update `{handoff_path}` concisely (<= 40 lines) with Current State, "
            "Last Worker Changes (files touched), Verification (command + result), and Next / Open. "
            "Keep your final stdout summary under 15 lines.",
            "",
            "Task:",
            task.strip(),
        ]
    )
    return "\n".join(lines)


def _collect_images_and_dirs(messages: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    images: list[str] = []
    dirs: list[str] = []
    seen_imgs: set[str] = set()
    seen_dirs: set[str] = set()
    for msg in messages:
        raw_img = msg.get("image")
        if not raw_img:
            continue
        img_str = str(raw_img)
        if img_str not in seen_imgs:
            seen_imgs.add(img_str)
            images.append(img_str)
        parent = str(Path(img_str).parent)
        norm_p = norm_steer_cwd(parent) or parent
        if norm_p not in seen_dirs:
            seen_dirs.add(norm_p)
            dirs.append(parent)
    return images, dirs


def _format_steer_messages_for_prompt(messages: list[dict[str, Any]], worker: str) -> str:
    lines: list[str] = []
    for msg in messages:
        if msg.get("mode") == "queue":
            label = "QUEUE"
        elif msg.get("brake"):
            label = "STEER+BRAKE"
        else:
            label = "STEER"
        line = f"- [{label}] {msg.get('text', '')}"
        img = msg.get("image")
        if img:
            if worker == "codex":
                line += f"\n  Attached image: {img} — inspect this image (attached / via view_image) before continuing."
            elif worker == "claude":
                line += f"\n  Attached image: {img}. Inspect it with the Read tool before continuing."
            else:
                line += f"\n  Attached image: {img} — call read_file on this image before continuing."
        lines.append(line)
    return "\n".join(lines)


def _git_working_tree_summary(cwd: Path) -> str:
    parts: list[str] = []
    for label, git_args in (("git status --short", ["git", "status", "--short"]), ("git diff --stat", ["git", "diff", "--stat"])):
        try:
            res = subprocess.run(
                git_args,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            out = (res.stdout or "").strip()
            if res.returncode == 0 and out:
                parts.append(f"{label}:\n{out[:1200]}")
        except Exception:
            pass
    return "\n\n".join(parts)


def _compose_followup_prompt(
    original_task: str,
    messages: list[dict[str, Any]],
    cwd: Path,
    handoff_path: Path,
    mode: str,
    worker: str,
    braked: bool,
    resumed: bool,
    prev_output: str = "",
) -> str:
    formatted = _format_steer_messages_for_prompt(messages, worker)
    handoff_update = f"update `{handoff_path}` (<= 40 lines), "
    if worker == "claude" and mode == "review":
        handoff_update = ""
    if resumed:
        header = (
            "PAUSED BY USER STEER — incorporate the user's update immediately and adjust your work:"
            if braked
            else "The user sent follow-up instruction(s) before you wrap up:"
        )
        return (
            f"{header}\n\n"
            f"{formatted}\n\n"
            f"Mode remains `{mode}`. Verify your results, {handoff_update}and keep your final summary under 15 lines."
        )

    lines = [
        "Role: You are continuing an interrupted/follow-up engineering task autonomously.",
        "",
        "Context:",
        f"- Working directory: {cwd}",
        f"- Shared handoff file: {handoff_path}",
        f"- Mode: `{mode}`",
        "",
        "Original Task:",
        original_task.strip(),
    ]
    git_summary = _git_working_tree_summary(cwd)
    if git_summary:
        lines.extend(["", "Current Workspace Changes (from previous pass):", git_summary])
    if prev_output.strip():
        tail = prev_output.strip()[-1200:]
        lines.extend(["", "Previous Pass Output (tail):", tail])

    reason = (
        "Previous pass was interrupted by a user --brake steer. Inspect current workspace files and incorporate:"
        if braked
        else "Follow-up user instruction(s) queued/steered for completion:"
    )
    lines.extend(
        [
            "",
            reason,
            formatted,
            "",
            f"Instructions: Inspect `{handoff_path}` and current workspace changes first. "
            f"Follow the instructions above, verify your results, {handoff_update}and keep your final summary under 15 lines.",
        ]
    )
    return "\n".join(lines)


def _run_worker_once(
    worker: str,
    cmd: list[str],
    cwd_path: Path,
    prompt: str | None,
    last_msg_path: Path | None,
    timeout: int,
    inbox_dir: Path,
    agent_id: str,
    norm_cwd: str | None,
    native_hooks: bool,
    poll_interval: float,
    brake_grace_sec: float,
) -> dict[str, Any]:
    """Execute one worker pass using temp-file I/O and poll Steer Inbox for --brake."""
    child_env = os.environ.copy()
    child_env["STEER_AGENT_ID"] = agent_id
    child_env["STEER_INBOX_DIR"] = str(inbox_dir)
    if worker == "claude":
        child_env.pop("CLAUDECODE", None)

    rc = 1
    timed_out = False
    braked_messages: list[dict[str, Any]] = []
    stdout_text = ""
    stderr_text = ""
    last_msg_text = ""

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        stdout_log = tmp_path / "stdout.log"
        stderr_log = tmp_path / "stderr.log"
        stdin_file = tmp_path / "stdin.txt"

        with ExitStack() as stack:
            out_f = stack.enter_context(stdout_log.open("w", encoding="utf-8", errors="replace"))
            err_f = stack.enter_context(stderr_log.open("w", encoding="utf-8", errors="replace"))
            if prompt is not None:
                stdin_file.write_text(prompt, encoding="utf-8")
                in_f = stack.enter_context(stdin_file.open("r", encoding="utf-8", errors="replace"))
            else:
                in_f = subprocess.DEVNULL

            proc = subprocess.Popen(
                cmd,
                cwd=str(cwd_path),
                stdin=in_f,
                stdout=out_f,
                stderr=err_f,
                env=child_env,
            )

            deadline = time.monotonic() + max(1, int(timeout))
            first_seen_brake: dict[str, float] = {}

            while True:
                if proc.poll() is not None:
                    break
                now = time.monotonic()
                if now >= deadline:
                    _kill_process_tree(proc)
                    timed_out = True
                    break

                pending_brakes = peek_pending_brake(inbox_dir, agent_id, norm_cwd)
                if pending_brakes:
                    current_ids: list[str] = []
                    for fp, data in pending_brakes:
                        mid = str(data.get("id") or fp.name)
                        current_ids.append(mid)
                        first_seen_brake.setdefault(mid, now)
                    for stale_id in list(first_seen_brake):
                        if stale_id not in current_ids:
                            first_seen_brake.pop(stale_id, None)

                    oldest_age = max(now - first_seen_brake[mid] for mid in current_ids)
                    if not native_hooks or oldest_age >= brake_grace_sec:
                        # Claim atomically before killing so a native hook cannot double-consume it.
                        claimed = claim_steer_messages(inbox_dir, agent_id, norm_cwd, {"steer"})
                        if claimed:
                            _kill_process_tree(proc)
                            braked_messages = claimed
                            break
                else:
                    first_seen_brake.clear()

                time.sleep(max(0.05, poll_interval))

            if proc.poll() is None:
                proc.wait()
            rc = int(proc.returncode if proc.returncode is not None else 1)

        # All file handles are now closed before reading logs and before tmp cleanup.
        stdout_text = stdout_log.read_text(encoding="utf-8", errors="replace").strip()
        stderr_text = stderr_log.read_text(encoding="utf-8", errors="replace").strip()
        if last_msg_path is not None and last_msg_path.exists():
            last_msg_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()

    session_id = None
    if worker == "claude":
        for line in stdout_text.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "system" and event.get("subtype") == "init":
                session_id = event.get("session_id")
            elif event.get("type") == "result":
                session_id = event.get("session_id") or session_id
                last_msg_text = str(event.get("result") or "\n".join(event.get("errors") or []))
                if event.get("is_error") and rc == 0:
                    rc = 1
    elif worker == "codex":
        for blob in (stderr_text, stdout_text):
            m = _CODEX_SESSION_RE.search(blob)
            if m:
                session_id = m.group(1)
                break

    if timed_out:
        output_text = f"Worker '{worker}' timed out after {timeout}s."
        rc = 124
    elif last_msg_text:
        output_text = last_msg_text
    else:
        output_text = stdout_text or stderr_text

    return {
        "rc": rc,
        "output_text": output_text,
        "raw_output": f"{stdout_text}\n{stderr_text}".strip(),
        "timed_out": timed_out,
        "braked_messages": braked_messages,
        "session_id": session_id,
    }


def _bump_agent_continuations(agent_file: Path, count: int) -> None:
    record = _read_json_safe(agent_file)
    if not record:
        return
    record["continuations"] = count
    _write_json_atomic(agent_file, record)


def run_delegated_task(
    worker: str,
    binary: str,
    cwd_path: Path,
    handoff_path: Path,
    brief_path: Path,
    task: str,
    mode: str = "write",
    resolved_model: str = "",
    resolved_effort: str = "medium",
    tier: str = "standard",
    plan_path: str | None = None,
    timeout: int = 600,
    inbox_dir: Path | None = None,
    agent_id: str | None = None,
    native_hooks: bool | None = None,
    poll_interval: float | None = None,
    brake_grace_sec: float | None = None,
    max_continuations: int = MAX_STEER_CONTINUATIONS,
) -> dict[str, Any]:
    """Run a delegated worker with Steer Inbox registration, mid-run --brake, and post-run continuations."""
    resolved_inbox = inbox_dir if inbox_dir is not None else get_steer_inbox_dir()
    resolved_agent_id = agent_id or _make_steer_agent_id(worker)
    use_native_hooks = detect_native_hooks(worker) if native_hooks is None else native_hooks
    norm_cwd = norm_steer_cwd(cwd_path)

    if poll_interval is None:
        poll_interval = float(os.environ.get("DELEGATE_STEER_POLL_SEC", DEFAULT_STEER_POLL_INTERVAL))
    if brake_grace_sec is None:
        brake_grace_sec = float(os.environ.get("DELEGATE_BRAKE_GRACE_SEC", DEFAULT_BRAKE_GRACE_SEC))

    agent_file = register_steer_agent(
        inbox_dir=resolved_inbox,
        agent_id=resolved_agent_id,
        worker=worker,
        cwd=cwd_path,
        native_hooks=use_native_hooks,
    )

    current_prompt = _compose_worker_prompt(
        task=task,
        cwd=str(cwd_path),
        handoff_path=handoff_path,
        plan_path=plan_path,
        mode=mode,
        worker=worker,
        model=resolved_model,
        effort=resolved_effort,
        tier=tier,
    )

    passes = 0
    continuations = 0
    rc = 1
    output_text = ""
    session_id: str | None = None
    conversation_id: str | None = None
    pending_images: list[str] = []
    pending_extra_dirs: list[str] = []
    try_resume = False
    pending_retry_messages: list[dict[str, Any]] | None = None
    pending_retry_braked = False

    try:
        while True:
            passes += 1
            if worker == "codex":
                with tempfile.TemporaryDirectory() as msg_tmp:
                    last_msg_path = Path(msg_tmp) / "codex_last_msg.txt"
                    if try_resume and session_id:
                        cmd = build_codex_resume_cmd(
                            codex_bin=binary,
                            session_id=session_id,
                            last_msg_path=last_msg_path,
                            model=resolved_model or None,
                            effort=resolved_effort,
                            images=pending_images or None,
                        )
                    else:
                        cmd = build_codex_cmd(
                            codex_bin=binary,
                            cwd=str(cwd_path),
                            last_msg_path=last_msg_path,
                            mode=mode,
                            model=resolved_model or None,
                            effort=resolved_effort,
                            images=pending_images or None,
                            extra_dirs=pending_extra_dirs or None,
                        )
                    res = _run_worker_once(
                        worker=worker,
                        cmd=cmd,
                        cwd_path=cwd_path,
                        prompt=current_prompt,
                        last_msg_path=last_msg_path,
                        timeout=timeout,
                        inbox_dir=resolved_inbox,
                        agent_id=resolved_agent_id,
                        norm_cwd=norm_cwd,
                        native_hooks=use_native_hooks,
                        poll_interval=poll_interval,
                        brake_grace_sec=brake_grace_sec,
                    )
            else:
                if worker == "claude":
                    cmd = build_claude_cmd(
                        claude_bin=binary,
                        cwd=cwd_path,
                        plans_root=handoff_path.parent,
                        mode=mode,
                        model=resolved_model or resolve_worker_model_and_effort(worker, tier=tier)[0],
                        effort=resolved_effort,
                        session_id=session_id if try_resume else None,
                        extra_dirs=pending_extra_dirs or None,
                    )
                else:
                    brief_path.parent.mkdir(parents=True, exist_ok=True)
                    brief_path.write_text(current_prompt, encoding="utf-8")
                    cmd = build_agy_cmd(
                        agy_bin=binary,
                        brief_path=brief_path,
                        mode=mode,
                        model=resolved_model or None,
                        effort=resolved_effort,
                        agent_id=resolved_agent_id,
                        conversation_id=conversation_id if try_resume else None,
                        extra_dirs=pending_extra_dirs or None,
                    )
                res = _run_worker_once(
                    worker=worker,
                    cmd=cmd,
                    cwd_path=cwd_path,
                    prompt=current_prompt if worker == "claude" else None,
                    last_msg_path=None,
                    timeout=timeout,
                    inbox_dir=resolved_inbox,
                    agent_id=resolved_agent_id,
                    norm_cwd=norm_cwd,
                    native_hooks=use_native_hooks,
                    poll_interval=poll_interval,
                    brake_grace_sec=brake_grace_sec,
                )

            rc = res["rc"]
            output_text = res["output_text"]

            record = _read_json_safe(agent_file) or {}
            if worker == "claude":
                session_id = res["session_id"]
            elif record.get("session_id"):
                session_id = str(record["session_id"])
            elif res.get("session_id"):
                session_id = str(res["session_id"])
            if record.get("conversation_id"):
                conversation_id = str(record["conversation_id"])

            # If a resume attempt failed with no substantive output, fall back once to a fresh pass.
            if (
                try_resume
                and rc != 0
                and not res["timed_out"]
                and not res["braked_messages"]
                and pending_retry_messages is not None
                and len(output_text.strip()) < 200
            ):
                try_resume = False
                current_prompt = _compose_followup_prompt(
                    original_task=task,
                    messages=pending_retry_messages,
                    cwd=cwd_path,
                    handoff_path=handoff_path,
                    mode=mode,
                    worker=worker,
                    braked=pending_retry_braked,
                    resumed=False,
                    prev_output=output_text,
                )
                pending_retry_messages = None
                continue

            pending_retry_messages = None

            if res["braked_messages"]:
                continuations = max(continuations, int(record.get("continuations") or 0)) + 1
                if continuations > max_continuations:
                    break
                _bump_agent_continuations(agent_file, continuations)
                msgs = res["braked_messages"]
                pending_images, pending_extra_dirs = _collect_images_and_dirs(msgs)
                can_resume = bool(conversation_id if worker == "gemini" else session_id)
                try_resume = can_resume
                pending_retry_messages = msgs if can_resume else None
                pending_retry_braked = True
                current_prompt = _compose_followup_prompt(
                    original_task=task,
                    messages=msgs,
                    cwd=cwd_path,
                    handoff_path=handoff_path,
                    mode=mode,
                    worker=worker,
                    braked=True,
                    resumed=can_resume,
                    prev_output=output_text,
                )
                continue

            if res["timed_out"]:
                break

            continuations = max(continuations, int(record.get("continuations") or 0))
            if continuations >= max_continuations:
                break

            followups = claim_steer_messages(resolved_inbox, resolved_agent_id, norm_cwd, {"steer", "queue"})
            if not followups:
                break

            continuations += 1
            _bump_agent_continuations(agent_file, continuations)
            pending_images, pending_extra_dirs = _collect_images_and_dirs(followups)
            can_resume = bool(conversation_id if worker == "gemini" else session_id)
            try_resume = can_resume
            pending_retry_messages = followups if can_resume else None
            pending_retry_braked = False
            current_prompt = _compose_followup_prompt(
                original_task=task,
                messages=followups,
                cwd=cwd_path,
                handoff_path=handoff_path,
                mode=mode,
                worker=worker,
                braked=False,
                resumed=can_resume,
                prev_output=output_text,
            )
    finally:
        unregister_steer_agent(agent_file)

    return {
        "rc": rc,
        "output_text": output_text,
        "agent_id": resolved_agent_id,
        "passes": passes,
        "continuations": continuations,
    }


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    db = UsageDB(DB_PATH)
    res = choose_worker(db, cfg, do_sync=not args.no_sync)
    proj_name = args.project or Path.cwd().name
    paths = ensure_project_plans(proj_name)

    defaults = {}
    for worker in WORKERS:
        standard, effort = resolve_worker_model_and_effort(worker, tier="standard")
        deep, _ = resolve_worker_model_and_effort(worker, tier="deep")
        defaults[worker] = {"standard": standard, "deep": deep, "effort": effort}

    payload = {
        "project": _sanitize_project_name(proj_name),
        "plans_root": str(get_plans_root()),
        "handoff_path": str(paths["handoff"]),
        "offload_recommended": res["offload_recommended"],
        "recommended_worker": res["recommended_worker"],
        "defaults": defaults,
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
    for worker, models in defaults.items():
        print(
            f"  {worker.title() + ' defaults:':<22} "
            f"std={models['standard']} | deep={models['deep']} | effort={models['effort']}"
        )
    print(f"  Advisor split:         {res['advice']['split_line']}")
    binaries = res["binaries"]
    print(
        f"  Binaries:              codex={bool(binaries['codex'])}, agy={bool(binaries['gemini'])}, "
        f"claude={bool(binaries['claude'])}"
    )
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
        binary = decision["binaries"][worker]
    else:
        find_binary = {"codex": find_codex_bin, "gemini": find_agy_bin, "claude": find_claude_bin}
        binary = find_binary[worker]()
    if not binary:
        print(f"Requested worker '{worker}' binary not found.", file=sys.stderr)
        return 2

    resolved_model, resolved_effort = resolve_worker_model_and_effort(
        worker=worker,
        tier=args.tier,
        model=args.model,
        effort=args.effort,
    )

    t0 = time.time()
    brief_path = paths["project_dir"] / ".last_brief.md"
    result = run_delegated_task(
        worker=worker,
        binary=binary,
        cwd_path=cwd_path,
        handoff_path=paths["handoff"],
        brief_path=brief_path,
        task=args.task,
        mode=args.mode,
        resolved_model=resolved_model,
        resolved_effort=resolved_effort,
        tier=args.tier,
        plan_path=args.plan,
        timeout=args.timeout,
    )
    rc = result["rc"]
    output_text = result["output_text"]
    duration = time.time() - t0
    try:
        sync_all(db, cfg)
    except Exception:
        pass

    print("=== Delegated Run Complete ===")
    print(f"worker={worker} model={resolved_model} effort={resolved_effort} tier={args.tier} exit_code={rc} duration={duration:.1f}s")
    print(f"agent_id={result['agent_id']} passes={result['passes']}")
    print(f"handoff={paths['handoff']}")
    print("--- Worker Output ---")
    print(output_text)
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Usage-aware task router for Claude Code, Codex, and Antigravity")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show live usage headroom & recommended worker")
    p_status.add_argument("--project", default=None, help="Project name under AI_PLANS_ROOT")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.add_argument("--no-sync", action="store_true", help="Skip incremental log sync")

    p_handoff = sub.add_parser("handoff", help="Ensure and print HANDOFF.md for a project")
    p_handoff.add_argument("--project", required=True, help="Project name under AI_PLANS_ROOT")
    p_handoff.add_argument("--init", action="store_true", help="Initialize if missing")

    p_run = sub.add_parser("run", help="Run a delegated task via Codex, Gemini (agy), or Claude Code")
    p_run.add_argument("--cwd", required=True, help="Target repository/working directory")
    p_run.add_argument("--task", required=True, help="Task brief for the worker")
    p_run.add_argument(
        "--worker", choices=("auto", *WORKERS), default="auto",
        help="auto selects Codex or Gemini for offloading from Claude",
    )
    p_run.add_argument("--tier", choices=list(VALID_TIERS), default="standard", help="Model tier: standard or deep")
    p_run.add_argument("--effort", choices=list(VALID_EFFORTS), default=None, help="Reasoning effort override")
    p_run.add_argument("--model", default=None, help="Optional explicit model override")
    p_run.add_argument("--plan", default=None, help="Optional plan file path")
    p_run.add_argument("--project", default=None, help="Project name under AI_PLANS_ROOT (defaults to cwd folder name)")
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
