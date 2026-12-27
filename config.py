"""Configuration and Windows Startup management for AI Usage Tracker."""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "usage.db"
ASSETS_DIR = APP_DIR / "assets"
ICON_PATH = ASSETS_DIR / "tray_icon.ico"

STARTUP_VBS_NAME = "AIUsageTracker.vbs"


def load_dotenv(dotenv_path: Path = APP_DIR / ".env") -> dict[str, str]:
    """Load KEY=VALUE pairs from .env without overriding existing process env vars."""
    loaded: dict[str, str] = {}
    if not dotenv_path.exists():
        return loaded
    try:
        lines = dotenv_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return loaded

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        loaded[key] = val
        if key not in os.environ or os.environ[key] == "":
            os.environ[key] = val
    return loaded


load_dotenv()


def _user_profile() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def get_plans_root() -> Path:
    """Return central plans/handoffs directory from AI_PLANS_ROOT or Documents\\ai-plans."""
    raw = os.environ.get("AI_PLANS_ROOT", "").strip()
    if raw:
        return Path(os.path.expandvars(os.path.expanduser(raw)))
    return _user_profile() / "Documents" / "ai-plans"


def default_roots() -> dict[str, Any]:
    """Return default log roots resolved from USERPROFILE."""
    home = _user_profile()
    return {
        "claude_projects": str(home / ".claude" / "projects"),
        "codex_sessions": str(home / ".codex" / "sessions"),
        "antigravity_brains": [
            str(home / ".gemini" / "antigravity" / "brain"),
            str(home / ".gemini" / "antigravity-ide" / "brain"),
        ],
        "gemini_cli_tmp": str(home / ".gemini" / "tmp"),
    }


DEFAULT_LIMITS: dict[str, dict[str, int]] = {
    "claude_code": {"5h": 10_554_000, "7d": 81_078_800},
    "antigravity_gemini": {"5h": 18_783_000, "7d": 65_740_600},
    "antigravity_partner": {"5h": 1_219_500, "7d": 2_438_900},
}

DEFAULT_DAILY_TANK_WEIGHTS: dict[str, float] = {
    "claude_code": 0.30,
    "codex": 0.30,
    "antigravity_gemini": 0.30,
    "antigravity_partner": 0.10,
}

DEFAULT_RESET_ANCHORS: dict[str, dict[str, Any]] = {
    "claude_code": {
        "5h": None,
        "7d": None,
        "weekly_fixed": True,
        "daily_5h_triggers": ["05:05", "10:15", "15:25", "20:35"],
    },
    "antigravity_gemini": {
        "5h": None,
        "7d": None,
        "weekly_fixed": False,
        "daily_5h_triggers": [],
    },
    "antigravity_partner": {
        "5h": None,
        "7d": None,
        "weekly_fixed": False,
        "daily_5h_triggers": [],
    },
}


DEFAULT_CONFIG: dict[str, Any] = {
    "refresh_seconds": 300,
    "always_on_top": True,
    "overlay_mode": True,
    "show_advisor": False,
    "show_antigravity_partner": False,
    "collapsed": False,
    "notify_sound": True,
    "notify_on_needs_input": True,
    "notify_done_minutes": 1,
    "notify_auto_dismiss_on_focus": False,
    "opacity": 0.95,
    "default_window": "5h",
    "window_pos": None,
    "roots": None,  # Populated dynamically via default_roots() when missing
    "extra_roots": [],
    "limits": copy.deepcopy(DEFAULT_LIMITS),
    "reset_anchors": copy.deepcopy(DEFAULT_RESET_ANCHORS),
    "calibrated": {
        "claude_code": False,
        "antigravity_gemini": False,
        "antigravity_partner": False,
    },
    "budgets": {
        "claude_code": 0,
        "codex": 0,
        "antigravity_gemini": 0,
        "antigravity_partner": 0,
    },
    "daily_tank_weights": copy.deepcopy(DEFAULT_DAILY_TANK_WEIGHTS),
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def load_config(config_path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Load configuration from disk, merging with defaults."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["roots"] = default_roots()

    if config_path.exists():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = _deep_merge(cfg, raw)
                if not cfg.get("roots"):
                    cfg["roots"] = default_roots()
        except Exception:
            pass

    # Clamp numeric settings safely
    try:
        cfg["refresh_seconds"] = max(5, int(cfg.get("refresh_seconds", 300)))
    except (TypeError, ValueError):
        cfg["refresh_seconds"] = 300

    try:
        cfg["opacity"] = min(1.0, max(0.5, float(cfg.get("opacity", 0.95))))
    except (TypeError, ValueError):
        cfg["opacity"] = 0.95

    if cfg.get("default_window") not in {"5h", "today", "7d", "all"}:
        cfg["default_window"] = "5h"

    cfg["overlay_mode"] = bool(cfg.get("overlay_mode", True))

    extra_env = os.environ.get("AI_TRACKER_EXTRA_ROOTS", "").strip()
    if extra_env:
        existing = list(cfg.get("extra_roots") or [])
        seen = {str(x) for x in existing}
        for item in extra_env.split(";"):
            p = item.strip()
            if p and p not in seen:
                existing.append(p)
                seen.add(p)
        cfg["extra_roots"] = existing

    return cfg


def save_config(cfg: dict[str, Any], config_path: Path = CONFIG_PATH) -> None:
    """Persist configuration JSON cleanly to disk."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp_path.replace(config_path)


def _startup_vbs_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_VBS_NAME
    return _user_profile() / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / STARTUP_VBS_NAME


def _resolve_pythonw() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        return str(exe)
    candidate = exe.with_name("pythonw.exe")
    if candidate.exists():
        return str(candidate)
    return str(exe)


def is_startup_enabled() -> bool:
    """Return True if the Windows Startup VBS launcher exists."""
    try:
        return _startup_vbs_path().exists()
    except OSError:
        return False


def set_startup_enabled(enabled: bool) -> bool:
    """Create or remove the Windows Startup VBS launcher."""
    vbs_path = _startup_vbs_path()
    if enabled:
        vbs_path.parent.mkdir(parents=True, exist_ok=True)
        pyw = _resolve_pythonw()
        main_py = str(APP_DIR / "main.py")
        vbs_content = (
            'Set WshShell = CreateObject("WScript.Shell")\n'
            f'WshShell.CurrentDirectory = "{APP_DIR}"\n'
            f'WshShell.Run """{pyw}"" ""{main_py}"" --minimized", 0, False\n'
        )
        vbs_path.write_text(vbs_content, encoding="utf-8")
        return True
    else:
        if vbs_path.exists():
            vbs_path.unlink()
        return False
