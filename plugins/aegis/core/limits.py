"""Brakes shared by every process on the machine: calls per minute and dollars per day.

State is one small JSON file under ``<root>/aegis/``, guarded by ``flock`` where the OS has
it. Shadow calls are refused first (at ``shadow_share`` of the rate limit), so a busy minute
costs the experiment and never the live path. A brake, not an accountant: it never raises,
and if its counter cannot be read it lets the call through.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Tuple

from . import switches
from ..fundamentum.config import setting

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: best effort within one process
    fcntl = None  # type: ignore[assignment]

DEFAULTS: Dict[str, float] = {"rpm": 1000, "daily_usd": 1.0, "shadow_share": 0.8}


def root():
    return switches.state_dir(True)


def config() -> Dict[str, float]:
    """``limits.json`` over the defaults; a bad value falls back to its default."""
    out = dict(DEFAULTS)
    try:
        data = json.loads((root() / "limits.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        for key in DEFAULTS:
            value = data.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                out[key] = value
    return out


def disabled() -> bool:
    return (setting("AEGIS_LIMITS", "") or "").lower() in ("off", "0", "false", "no")


@contextmanager
def _locked() -> Iterator[Dict[str, Any]]:
    folder = root()
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "limits.lock", "a+") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            state = json.loads((folder / "limits.state.json").read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                state = {}
        except (OSError, ValueError):
            state = {}
        yield state
        tmp = folder / "limits.state.json.tmp"
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, folder / "limits.state.json")


def _roll(state: Dict[str, Any], now: float) -> None:
    """Reset the minute and day counters when the clock has moved on."""
    if state.get("minute") != int(now // 60):
        state["minute"], state["count"] = int(now // 60), 0
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    if state.get("day") != today:
        state["day"], state["usd"] = today, 0.0


def admit(shadow: bool) -> Tuple[bool, str]:
    """(allowed, reason). Counts the call only when it is allowed."""
    if disabled():
        return True, "limits_off"
    cfg = config()
    try:
        with _locked() as state:
            _roll(state, time.time())
            if float(state.get("usd") or 0) >= cfg["daily_usd"]:
                return False, "skipped_budget"
            ceiling = cfg["rpm"] * (cfg["shadow_share"] if shadow else 1.0)
            if int(state.get("count") or 0) >= ceiling:
                return False, "skipped_rate"
            state["count"] = int(state.get("count") or 0) + 1
            return True, "ok"
    except OSError:
        return True, "limits_unreadable"


def charge(usd: float) -> None:
    if disabled() or not usd:
        return
    try:
        with _locked() as state:
            _roll(state, time.time())
            state["usd"] = round(float(state.get("usd") or 0) + float(usd), 8)
    except OSError:
        pass


def status() -> Dict[str, Any]:
    cfg = config()
    try:
        with _locked() as state:
            _roll(state, time.time())
            return {
                **cfg,
                "this_minute": int(state.get("count") or 0),
                "spent_today_usd": round(float(state.get("usd") or 0), 6),
                "disabled": disabled(),
            }
    except OSError:
        return {**cfg, "disabled": disabled(), "error": "counter unreadable"}
