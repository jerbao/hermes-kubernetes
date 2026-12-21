"""One mode per feature (off / shadow / on) and a kill-switch file that always wins.

From strongest to weakest:
  1. the kill switch, the marker ``<root>/aegis/<FEATURE>_OFF``: a setting that can silently
     read as "off" eventually will, so the reverse is the danger, and a file that ``ls`` can
     prove is what keeps a feature off;
  2. modes set at runtime (the ``/aegis-*`` commands): the active profile's
     ``<home>/aegis/state.json`` over the shared ``<root>/aegis/state.json``;
  3. the profile's config, ``plugins.entries.aegis.settings.modes``, which the plugin hands
     over with ``configure``: modes kept in Git with the rest of the profile;
  4. ``off``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

DEFAULT_MODES: Tuple[str, ...] = ("off", "shadow", "on")
# a feature that needs other modes registers them here; anything else takes DEFAULT_MODES
MODES: Dict[str, Tuple[str, ...]] = {"polling": ("off", "on"), "waiting": ("off", "on"), "held": ("off", "on"),
                                     "handoff": ("off", "shadow")}   # no "on" until the shadow log sets the cut
# features that act when neither a command nor the profile config says anything (the kill switch still wins)
DEFAULT_ON: Tuple[str, ...] = ("polling", "waiting", "held")
_CONFIGURED: Optional[Callable[[], Any]] = None


def configure(provider: Optional[Callable[[], Any]]) -> None:
    """Where the profile's configured modes come from (feature -> mode); None forgets it."""
    global _CONFIGURED
    _CONFIGURED = provider


def _configured() -> Dict[str, Any]:
    try:
        data = _CONFIGURED() if _CONFIGURED else None
    except Exception:          # a broken config reads as no config, never as a crash in a hook
        return {}
    return dict(data) if isinstance(data, Mapping) else {}


def home() -> Path:
    """The active profile's Hermes home; outside Hermes, ~/.nyra if it exists, else ~/.hermes."""
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        nyra = Path.home() / ".nyra"
        return nyra if nyra.is_dir() else Path.home() / ".hermes"
    return get_hermes_home()


def root() -> Path:
    """The Hermes root: a profile lives at ``<root>/profiles/<name>``."""
    here = home()
    return here.parent.parent if here.parent.name == "profiles" else here


def state_dir(shared: bool = True) -> Path:
    return (root() if shared else home()) / "aegis"


def kill_switch(feature: str) -> Path:
    return state_dir(True) / f"{feature.upper()}_OFF"


def _read(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def allowed(feature: str) -> Tuple[str, ...]:
    return MODES.get(feature, DEFAULT_MODES)


def _resolve(feature: str) -> Tuple[str, str]:
    """(mode, where it came from): kill_switch, state, config or default."""
    if kill_switch(feature).exists():
        return "off", "kill_switch"
    state = {**_read(state_dir(True) / "state.json"), **_read(state_dir(False) / "state.json")}
    if feature in state:
        value, source = state[feature], "state"
    elif feature in (configured := _configured()):
        value, source = configured[feature], "config"
    else:
        return ("on" if feature in DEFAULT_ON else "off"), "default"
    if isinstance(value, bool):    # YAML 1.1 reads an unquoted `on` / `off` as true / false
        value = "on" if value else "off"
    value = str(value or "off").lower()
    return (value, source) if value in allowed(feature) else ("off", source)


def mode(feature: str) -> str:
    """The feature's mode; a value that is not one of its modes reads as ``off``."""
    return _resolve(feature)[0]


def set_mode(feature: str, value: str, shared: bool = False) -> Path:
    if value not in allowed(feature):
        raise ValueError(f"{feature} takes {'|'.join(allowed(feature))}")
    path = state_dir(shared) / "state.json"
    current = _read(path)
    current[feature] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def reset(shared: bool = False) -> Path:
    """Forget the modes set at runtime, so the profile config applies again."""
    path = state_dir(shared) / "state.json"
    path.unlink(missing_ok=True)
    return path


def describe(*features: str) -> Dict[str, Dict[str, Any]]:
    out = {}
    for f in features:
        value, source = _resolve(f)
        out[f] = {"mode": value, "source": source, "kill_switch": source == "kill_switch"}
    return out
