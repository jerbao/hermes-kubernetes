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
# the same for detached forks, by session and turn; apart, so they never push a session out
_FORKS: Dict[str, Dict[str, str]] = {}


def _root(path: str) -> str:
    # callers pass realpaths from the terminal host; resolving here would ask the wrong machine
    return posixpath.normpath(path)


def _touch(store: Dict[str, Dict[str, str]], key: str) -> Dict[str, str]:
    entries = store[key] = store.pop(key, {})
    while len(store) > _MAX_SESSIONS:
        store.pop(next(iter(store)))
    return entries


def _fork_key(session: str, turn: str) -> str:
    return f"{session}\0{turn}"


def record(session: str, turn: str, kind: str, root: str, fork: bool = False) -> None:
    """Note that ``kind`` (e.g. ``codegraph``) covered everything under ``root``."""
    if not (session and turn and kind and root):
        return
    store, key = (_FORKS, _fork_key(session, turn)) if fork else (_SEEN, session)
    with _LOCK:
        _touch(store, key)[f"{kind}:{_root(root)}"] = turn


def link_child(child_session: str, parent_session: str, parent_turn: str) -> None:
    if not (child_session and parent_session and parent_turn) or child_session == parent_session:
        return
    with _LOCK:
        # a copy: compacting the parent takes nothing from the child's own context
        got = [e for e, turn in _SEEN.get(parent_session, {}).items() if turn == parent_turn]
        got += _FORKS.get(_fork_key(parent_session, parent_turn), {})  # the parent may be a fork
        if got:
            entries = _touch(_SEEN, child_session)
            for entry in got:
                entries.setdefault(entry, _INHERITED)


def seen(session: str, fork_turn: str = "") -> Set[str]:
    """What the session looked at; with ``fork_turn``, also what the fork running that turn did."""
    fork = _fork_key(session, fork_turn)
    with _LOCK:
        entries = set(_touch(_SEEN, session)) if session in _SEEN else set()
        if fork_turn and fork in _FORKS:
            entries.update(_touch(_FORKS, fork))
        return entries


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
        _FORKS.clear()
