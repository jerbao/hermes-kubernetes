"""What the agent has already looked at this turn, keyed by (session, turn).

Memory only, bounded, thread-safe. A subagent inherits what its parent saw in the turn that
spawned it. A record says "CodeGraph covered this root", never what was in the result.
"""

from __future__ import annotations

import posixpath
import threading
from typing import Dict, Set, Tuple

_MAX_TURNS = 512
_MAX_HISTORY_TURNS = 3
_LOCK = threading.Lock()
_SEEN: Dict[Tuple[str, str], Set[str]] = {}
_HISTORY: Dict[str, list[str]] = {}  # session -> [turn_id, ...] (ordered history of turns)
_PARENT: Dict[str, Tuple[str, str]] = {}


def _root(path: str) -> str:
    # callers pass realpaths from the terminal host; resolving here would ask the wrong machine
    return posixpath.normpath(path)


def _evict(table: dict) -> None:
    while len(table) > _MAX_TURNS:
        table.pop(next(iter(table)))


def record(session: str, turn: str, kind: str, root: str) -> None:
    """Note that ``kind`` (e.g. ``codegraph``) covered everything under ``root``."""
    if not (session and turn and kind and root):
        return
    with _LOCK:
        key = (session, turn)
        entries = _SEEN.pop(key, set())
        entries.add(f"{kind}:{_root(root)}")
        _SEEN[key] = entries
        history = _HISTORY.setdefault(session, [])
        if turn not in history:
            history.append(turn)
            if len(history) > _MAX_HISTORY_TURNS:
                history.pop(0)
        _evict(_SEEN)
        _evict(_HISTORY)


def link_child(child_session: str, parent_session: str, parent_turn: str) -> None:
    if not (child_session and parent_session and parent_turn) or child_session == parent_session:
        return
    with _LOCK:
        _PARENT.setdefault(child_session, (parent_session, parent_turn))
        _evict(_PARENT)


def seen(session: str, turn: str) -> Set[str]:
    with _LOCK:
        out = set(_SEEN.get((session, turn), ()))
        # recent turns count too: editing one or two turns after exploring is not blocked
        for prior in _HISTORY.get(session, []):
            out |= _SEEN.get((session, prior), set())
        parent = _PARENT.get(session)
        if parent:
            out |= _SEEN.get(parent, set())
        return out


def covers(entries: Set[str], kind: str, path: str) -> bool:
    """True if some ``kind:root`` entry has ``path`` inside its root."""
    target = _root(path)
    for entry in entries:
        prefix, _, root = entry.partition(":")
        if (
            prefix == kind
            and root
            and (target == root or target.startswith(root.rstrip("/") + "/"))
        ):
            return True
    return False


def forget_all() -> None:
    with _LOCK:
        _SEEN.clear()
        _HISTORY.clear()
        _PARENT.clear()
