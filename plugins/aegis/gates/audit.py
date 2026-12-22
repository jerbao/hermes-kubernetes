"""Append-only JSON-lines under ``<root>/aegis/<prefix>-YYYYMMDD.jsonl``, pruned after a week.

Callers pass counts and labels only. Telemetry must never break a turn: every failure is swallowed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from ..core import switches

KEEP_DAYS = 7


def folder() -> Path:
    return switches.state_dir(True)


def write(prefix: str, event: dict, now: float = 0.0) -> None:
    now = now or time.time()
    try:
        path = folder() / f"{prefix}-{time.strftime('%Y%m%d', time.localtime(now))}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, separators=(",", ":")) + "\n")
        for old in path.parent.glob(f"{prefix}-*.jsonl"):
            if now - old.stat().st_mtime > KEEP_DAYS * 86400:
                old.unlink(missing_ok=True)
    except OSError:
        pass


def read(prefix: str):
    """Every well-formed event of ``prefix``, oldest file first."""
    for path in sorted(folder().glob(f"{prefix}-*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                yield json.loads(line)
            except ValueError:
                continue
