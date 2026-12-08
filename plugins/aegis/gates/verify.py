"""After a command ran: which source files changed, whatever the command was.

``shell.parse`` reads the command line, and a command line often only names a program
(``python3 fix.py``, ``make fmt``). This looks at the result instead: it fingerprints the
modified and untracked source files of the repo before and after, and reports the difference.
The fingerprints are taken where the command runs (``workspace``). It cannot stop the write; it
can say it happened.
"""
from __future__ import annotations

from typing import Dict, List, Optional

from . import gate
from ..fundamentum import terminal as spaces

MAX_FILES = 3000
MAX_HASH_BYTES = 2_000_000

Snapshot = Dict[str, Optional[str]]   # absolute path -> fingerprint (None: deleted)


def snapshot(cwd: str, workspace: Optional[spaces.Workspace] = None) -> Optional[Snapshot]:
    """Fingerprints of modified and untracked source files, or None if cwd is not a usable repo."""
    space = workspace or spaces.LocalWorkspace(cwd)
    try:
        facts = space.inspect(gate.request(cwd=cwd, snapshot=cwd, max_files=MAX_FILES,
                                           max_hash_bytes=MAX_HASH_BYTES))
    except spaces.ProbeError:
        return None
    return facts.get("snapshot")


def changed(before: Optional[Snapshot], after: Optional[Snapshot]) -> List[str]:
    """Source files whose fingerprint differs, including ones that appeared or went back to clean."""
    if before is None or after is None:
        return []
    return sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
