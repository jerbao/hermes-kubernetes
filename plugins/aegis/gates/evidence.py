"""What the agent has already looked at, kept while its context still holds it.

Memory only, bounded, thread-safe. A compaction of the session drops its records. A subagent
starts with what its parent saw in the turn that spawned it. A record says "CodeGraph covered
this root", never what was in the result.
"""

from __future__ import annotations

import posixpath
import threading
from typing import Dict, Set, Tuple

_MAX_TURNS = 512
_INHERITED = ""  # turn key of what a subagent got from its parent; real turn ids are never empty
_LOCK = threading.Lock()
_SEEN: Dict[Tuple[str, str], Set[str]] = {}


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
        _evict(_SEEN)


def link_child(child_session: str, parent_session: str, parent_turn: str) -> None:
    if not (child_session and parent_session and parent_turn) or child_session == parent_session:
        return
    with _LOCK:
        # a copy: compacting the parent takes nothing from the child's own context
        entries = _SEEN.get((parent_session, parent_turn))
        if entries:
            _SEEN.setdefault((child_session, _INHERITED), set(entries))
            _evict(_SEEN)


def seen(session: str) -> Set[str]:
    with _LOCK:
        return {e for (owner, _), entries in _SEEN.items() if owner == session for e in entries}


def forget(*sessions: str) -> None:
    """Drop what these sessions looked at: their context no longer holds it."""
    with _LOCK:
        for key in [k for k in _SEEN if k[0] in sessions]:
            del _SEEN[key]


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
