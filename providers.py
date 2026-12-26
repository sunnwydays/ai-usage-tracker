"""Which AI tools are installed and signed in, and what is really known about their quota."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from config import DEFAULT_LIMITS
from db import resolve_pool_remaining
from parsers import extra_roots

MISSING = "Not installed"
SIGN_IN = "Sign in"
UNUSED = "Not used yet"
UNAVAILABLE = "Unavailable"

OWN_FOLDERS = {"claude-status", "steer-inbox"}  # Made in .claude by this app, so no sign of Claude Code.
EVIDENCE_S = 14 * 86400


def quota_known(pool: dict[str, Any]) -> bool:
    return pool.get("rem_5h") is not None and pool.get("rem_7d") is not None


def _has_files(folder: Path) -> bool:
    try:
        return any(p.name not in OWN_FOLDERS for p in folder.iterdir())
    except OSError:
        return False


def _claude_signed_out(folder: Path) -> bool:
    """True only when there is surely no login: an expired token is still signed in."""
    try:
        oauth = json.loads((folder / ".credentials.json").read_text(encoding="utf-8")).get("claudeAiOauth")
        return not (oauth and oauth.get("accessToken"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError, AttributeError):
        return False


def _codex_signed_out(folder: Path) -> bool:
    """True only when there is surely no login. Codex can also keep it in Windows' credential store."""
    try:
        auth = json.loads((folder / "auth.json").read_text(encoding="utf-8"))
        return not any(v for k, v in auth.items() if k not in ("auth_mode", "last_refresh"))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        return False
    try:
        config = (folder / "config.toml").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return True
    return not re.search(r'^\s*cli_auth_credentials_store\s*=\s*["\'](?:keyring|auto)', config, re.M)


def _login_problems(cfg: dict[str, Any]) -> dict[str, str]:
    """MISSING or SIGN_IN for each of claude, codex and antigravity that has that problem.

    A tool with no configured root, or with logs from elsewhere in extra_roots, isn't checked.
    """
    import delegate  # It imports this module.

    roots = cfg.get("roots") or {}
    extra = {source for source, _ in extra_roots(cfg)}
    problems: dict[str, str] = {}
    for source, root, find_binary, signed_out in (
        ("claude", roots.get("claude_projects"), delegate.find_claude_bin, _claude_signed_out),
        ("codex", roots.get("codex_sessions"), delegate.find_codex_bin, _codex_signed_out),
    ):
        if not root or source in extra:
            continue
        folder = Path(root).parent
        if not _has_files(folder) and not find_binary():
            problems[source] = MISSING
        elif signed_out(folder):
            problems[source] = SIGN_IN

    brains = roots.get("antigravity_brains")
    if brains is not None and "antigravity" not in extra and not delegate.find_agy_bin():
        brains = [brains] if isinstance(brains, str) else brains
        if not any(next(Path(b).rglob("transcript.jsonl"), None) for b in brains if b):
            problems["antigravity"] = MISSING
    return problems


def usage_pools(data: dict[str, Any], cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Quota per installed tool, from UsageDB.query_dual_window_usage.

    A tool that isn't installed is left out. One with nothing known has None for its
    percentages and says why in "note". "est" marks percentages worked out from logs.
    """
    now = data["now_ts"]
    limits = cfg.get("limits") or DEFAULT_LIMITS
    rate_limits = data.get("rate_limits") or {}
    partner = bool(cfg.get("show_antigravity_partner", False))
    problems = _login_problems(cfg)

    rows = [
        ("claude_code", "claude", "Claude Code", "Claude"),
        ("codex", "codex", "Codex", "Codex"),
        ("antigravity_gemini", "antigravity", "Antigravity (Gemini)" if partner else "Antigravity",
         "AG Gemini" if partner else "Antigravity"),
    ]
    if partner:
        rows.append(("antigravity_partner", "antigravity", "Antigravity (Partner)", "AG Partner"))

    pools: dict[str, dict[str, Any]] = {}
    for key, source, label, short in rows:
        problem = problems.get(source)
        if problem == MISSING:
            continue
        pool = pools[key] = {
            "label": label, "short": short, "rem_5h": None, "rem_7d": None,
            "resets_5h_at": None, "resets_7d_at": None, "est": False, "note": problem or "",
        }
        if problem:
            continue
        res = resolve_pool_remaining(
            key, data["providers"][key], limits.get(key) or DEFAULT_LIMITS.get(key) or {}, rate_limits, now,
            calibrated=bool((cfg.get("calibrated") or {}).get(key)),
        )
        # An estimate needs recent activity behind it, or no logs at all would read as 100% left.
        rejected = rate_limits.get(key)
        evidence = data["providers"][key]["events"] or (
            rejected is not None and now - rejected["captured_at"] < EVIDENCE_S)
        if res["tag"] == "Live" or (key != "codex" and evidence):
            pool.update({k: res[k] for k in ("rem_5h", "rem_7d", "resets_5h_at", "resets_7d_at")})
            pool["est"] = res["tag"] != "Live"
        if pool["rem_5h"] is None and pool["rem_7d"] is None:
            pool["note"] = UNAVAILABLE if source in data["sources"] else UNUSED
    return pools
