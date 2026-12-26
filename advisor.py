"""Purely local, rule-based usage advisor (no API calls, no task-type rules)."""

from __future__ import annotations

from typing import Any


def _fmt_short_wait(resets_at: int | None, now_ts: int) -> str:
    if resets_at is None:
        return ""
    diff = int(resets_at) - int(now_ts)
    if diff <= 0:
        return "soon"
    mins = diff // 60
    hours = mins // 60
    days = hours // 24
    if days >= 1:
        return f"in {days}d {hours % 24}h"
    if hours >= 1:
        return f"in {hours}h {mins % 60}m"
    return f"in {max(1, mins)}m"


def _round_split_to_100(raw_weights: dict[str, float]) -> dict[str, int]:
    """Convert raw positive weights into rounded 5% increments summing to 100%."""
    positive = {k: v for k, v in raw_weights.items() if v > 0.0}
    if not positive:
        return {}
    total = sum(positive.values())
    if total <= 0.0:
        return {}

    # Compute exact percentages and allocate in 5%-step units (20 units = 100%)
    exact_units = {k: (v / total) * 20.0 for k, v in positive.items()}
    units = {k: int(u) for k, u in exact_units.items()}
    remainder = 20 - sum(units.values())
    by_frac = sorted(exact_units.keys(), key=lambda k: exact_units[k] - units[k], reverse=True)
    for k in by_frac[:remainder]:
        units[k] += 1

    return {k: u * 5 for k, u in units.items() if u > 0}


def compute_advice(
    pools: dict[str, dict[str, Any]],
    now_ts: int,
    preferred: str = "claude_code",
) -> dict[str, str]:
    """Compute usage-only spend order, alerts, and split recommendation from the pools with known usage."""
    scored: list[tuple[float, str, dict[str, Any], float, bool]] = []
    raw_weights: dict[str, float] = {}
    alerts: list[str] = []
    expiring_notes: list[str] = []
    surplus_notes: list[str] = []

    pools = {k: p for k, p in pools.items() if p.get("rem_5h") is not None and p.get("rem_7d") is not None}
    if not pools:
        return {"top_worker": "", "spend_first": "No usage known yet", "watch_out": "No usage known yet",
                "split_line": "—"}

    for key, info in pools.items():
        rem_5h = max(0.0, min(100.0, float(info["rem_5h"])))
        rem_7d = max(0.0, min(100.0, float(info["rem_7d"])))
        resets_5h_at = info.get("resets_5h_at")
        resets_7d_at = info.get("resets_7d_at")
        short = str(info.get("short") or info.get("label") or key)

        eff = min(rem_5h, rem_7d)
        if resets_7d_at is not None and int(resets_7d_at) > now_ts:
            week_left_pct = min(100.0, max(0.0, ((int(resets_7d_at) - now_ts) / (7 * 86400)) * 100.0))
            pace_delta = rem_7d - week_left_pct
        else:
            pace_delta = 0.0

        expiring_5h = (
            rem_7d >= 25.0
            and resets_5h_at is not None
            and 0 < (int(resets_5h_at) - now_ts) <= 2.5 * 3600
            and rem_5h >= 40.0
        )
        expiring_bonus = 15.0 if expiring_5h else 0.0

        healthy_preferred = key == preferred and rem_7d >= 25.0 and rem_5h >= 20.0
        pref_bonus = 12.0 if healthy_preferred else 0.0

        if eff <= 5.0:
            score = -100.0
            raw_w = 0.0
        elif rem_7d <= 15.0 or rem_5h <= 15.0:
            score = eff * 0.4
            raw_w = eff * 0.25
        else:
            score = (
                (0.4 * rem_5h + 0.6 * rem_7d)
                + max(-20.0, min(25.0, pace_delta * 0.5))
                + expiring_bonus
                + pref_bonus
            )
            raw_w = max(1.0, (0.4 * rem_5h + 0.6 * rem_7d) + max(0.0, pace_delta) * 0.5)
            if healthy_preferred:
                raw_w *= 1.25

        raw_weights[key] = raw_w
        scored.append((score, key, info, pace_delta, expiring_5h))

        # Build watch-out alerts
        if rem_7d <= 15.0:
            wait = _fmt_short_wait(resets_7d_at, now_ts)
            wait_str = f", {wait}" if wait else ""
            alerts.append(f"Save {short} ({rem_7d:.0f}% 7d{wait_str})")
        elif rem_5h <= 15.0:
            wait = _fmt_short_wait(resets_5h_at, now_ts)
            wait_str = f", {wait}" if wait else ""
            alerts.append(f"Pace {short} ({rem_5h:.0f}% 5h{wait_str})")
        elif expiring_5h:
            wait = _fmt_short_wait(resets_5h_at, now_ts)
            expiring_notes.append(f"{short} 5h resets {wait} ({rem_5h:.0f}% left)")
        elif pace_delta >= 20.0 and rem_7d >= 50.0:
            surplus_notes.append(f"{short} has +{pace_delta:.0f}% weekly surplus")

    scored.sort(key=lambda item: item[0], reverse=True)
    usable = [item for item in scored if item[0] > 0.0 and min(float(item[2]["rem_5h"]), float(item[2]["rem_7d"])) > 15.0]

    if not usable:
        any_left = [item for item in scored if min(float(item[2]["rem_5h"]), float(item[2]["rem_7d"])) > 5.0]
        if any_left:
            top = any_left[:2]
            spend_first = ", ".join(str(x[2].get("label") or x[1]) for x in top)
        else:
            spend_first = "None — wait for reset"
    else:
        top = usable[:2]
        parts: list[str] = []
        for _sc, key, info, _pd, _exp in top:
            lbl = str(info.get("label") or key)
            if key == preferred:
                lbl = f"{lbl} (preferred)"
            parts.append(lbl)
        spend_first = ", ".join(parts)

    if alerts:
        watch_out = " | ".join(alerts[:2])
    elif expiring_notes:
        watch_out = expiring_notes[0]
    elif surplus_notes:
        watch_out = surplus_notes[0]
    else:
        watch_out = "All pools healthy & on pace"

    split_pcts = _round_split_to_100(raw_weights)
    if not split_pcts:
        split_line = "All pools exhausted — wait for next reset"
    else:
        # Order split parts by descending percentage, then score
        order = sorted(split_pcts.keys(), key=lambda k: split_pcts[k], reverse=True)
        split_line = " | ".join(
            f"~{split_pcts[k]}% {pools[k].get('short') or pools[k].get('label') or k}"
            for k in order
        )

    return {
        "top_worker": scored[0][1] if scored else "",
        "spend_first": spend_first,
        "watch_out": watch_out,
        "split_line": split_line,
    }


_DEFAULT_DAILY_TANK_WEIGHTS: dict[str, float] = {
    "claude_code": 0.30,
    "codex": 0.30,
    "antigravity_gemini": 0.30,
    "antigravity_partner": 0.10,
}


def compute_daily_tank(
    pools: dict[str, dict[str, Any]],
    now_ts: int,
    weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute aggregated daily budget countdown ('Today's Tank') across staggered 7d pools."""
    pools = {k: p for k, p in pools.items() if p.get("rem_7d") is not None}
    if not pools:
        return {
            "tank_pct": 0.0,
            "bar_pct": 0.0,
            "used_pct": 0.0,
            "pace_pct": 0.0,
            "status": "unknown",
            "status_text": "—",
            "compact": True,
            "pct_text": "—",
        }

    w_src = weights if weights is not None else _DEFAULT_DAILY_TANK_WEIGHTS
    raw_active: dict[str, float] = {}
    for key in pools:
        if key in w_src:
            try:
                w_val = float(w_src[key])
            except (TypeError, ValueError):
                w_val = 0.0
            if w_val > 0.0:
                raw_active[key] = w_val

    if not raw_active:
        raw_active = {key: 1.0 for key in pools}

    total_w = sum(raw_active.values())
    norm_weights = {key: w / total_w for key, w in raw_active.items()}

    daily_share = 100.0 / 7.0
    overall_used_pct = 0.0
    overall_elapsed_pct = 0.0
    overall_tank_pct = 0.0

    for key, norm_w in norm_weights.items():
        info = pools[key]
        rem_7d = max(0.0, min(100.0, float(info["rem_7d"])))
        used_7d = 100.0 - rem_7d
        resets_7d_at = info.get("resets_7d_at")

        if resets_7d_at is not None and int(resets_7d_at) > int(now_ts):
            days_left = min(7.0, max(0.0, (int(resets_7d_at) - int(now_ts)) / 86400.0))
            days_elapsed = 7.0 - days_left
            elapsed_pct = (days_elapsed / 7.0) * 100.0
            day_num = min(7, int(days_elapsed) + 1)
        else:
            elapsed_pct = 0.0
            day_num = 1

        target_used_eod = (day_num / 7.0) * 100.0
        pool_tank_pct = ((target_used_eod - used_7d) / daily_share) * 100.0

        overall_used_pct += norm_w * used_7d
        overall_elapsed_pct += norm_w * elapsed_pct
        overall_tank_pct += norm_w * pool_tank_pct

    bar_pct = max(0.0, min(100.0, overall_tank_pct))
    compact = overall_tank_pct <= 0.5
    rounded_pct = int(round(overall_tank_pct))
    if rounded_pct == 0:
        rounded_pct = 0

    if overall_tank_pct > 105.0:
        status = "surplus"
        pct_text = f"{rounded_pct}% left"
        status_text = f"{rounded_pct}% · spend more"
    elif overall_tank_pct > 35.0:
        status = "healthy"
        pct_text = f"{rounded_pct}% left"
        status_text = f"{rounded_pct}% left"
    elif overall_tank_pct > 0.5:
        status = "low"
        pct_text = f"{rounded_pct}% left"
        status_text = f"{rounded_pct}% left"
    elif overall_tank_pct > -10.0:
        status = "on_pace"
        pct_text = f"{rounded_pct}%"
        status_text = f"{rounded_pct}% · on pace"
    else:
        status = "slow_down"
        pct_text = f"{rounded_pct}%"
        status_text = f"{rounded_pct}% · slow down"

    return {
        "tank_pct": overall_tank_pct,
        "bar_pct": bar_pct,
        "used_pct": overall_used_pct,
        "pace_pct": overall_elapsed_pct,
        "status": status,
        "status_text": status_text,
        "compact": compact,
        "pct_text": pct_text,
    }
