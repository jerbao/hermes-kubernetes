"""What the agent has already looked at, kept while its context still holds it.

Memory only, bounded, thread-safe. A compaction of the session drops its records. A subagent
starts with what its parent saw in the turn that spawned it. A detached fork shares its parent's
session id, so its own records are kept under its turn, where the parent does not see them. A
record says "CodeGraph covered this root", never what was in the result.
"""

from __future__ import annotations

import posixpath
import threading
from typing import Dict, Set

_MAX_SESSIONS = 512
_INHERITED = ""  # turn of what a subagent got from its parent; real turn ids are never empty
_LOCK = threading.Lock()
# session -> entry -> last turn that saw it; the least recently used session comes first
_SEEN: Dict[str, Dict[str, str]] = {}


def _root(path: str) -> str:
    # callers pass realpaths from the terminal host; resolving here would ask the wrong machine
    return posixpath.normpath(path)


def _touch(session: str) -> Dict[str, str]:
    entries = _SEEN[session] = _SEEN.pop(session, {})
    while len(_SEEN) > _MAX_SESSIONS:
        _SEEN.pop(next(iter(_SEEN)))
    return entries


def _fork_key(session: str, turn: str) -> str:
    return f"{session}\0{turn}"


def record(session: str, turn: str, kind: str, root: str, fork: bool = False) -> None:
    """Note that ``kind`` (e.g. ``codegraph``) covered everything under ``root``."""
    if not (session and turn and kind and root):
        return
    key = _fork_key(session, turn) if fork else session
    with _LOCK:
        _touch(key)[f"{kind}:{_root(root)}"] = turn


def link_child(child_session: str, parent_session: str, parent_turn: str) -> None:
    if not (child_session and parent_session and parent_turn) or child_session == parent_session:
        return
    with _LOCK:
        # a copy: compacting the parent takes nothing from the child's own context
        got = [e for e, turn in _SEEN.get(parent_session, {}).items() if turn == parent_turn]
        if got:
            entries = _touch(child_session)
            for entry in got:
                entries.setdefault(entry, _INHERITED)


def seen(session: str, fork_turn: str = "") -> Set[str]:
    """What the session looked at; with ``fork_turn``, also what the fork running that turn did."""
    keys = [session, _fork_key(session, fork_turn)] if fork_turn else [session]
    with _LOCK:
        return {entry for key in keys if key in _SEEN for entry in _touch(key)}


def forget(*sessions: str) -> None:
    """Drop what these sessions looked at: their context no longer holds it."""
    with _LOCK:
        for session in sessions:
            _SEEN.pop(session, None)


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
