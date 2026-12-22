"""Shared refusal log: one JSON line per refusal under ``<root>/audit/refusals-YYYYMMDD.jsonl``.

A line holds codes and ids only, never a message or a command; the full text stays in the
profile's ``state.db`` under the line's ``call`` (``messages.tool_call_id``).

Read by period: ``python3 -m fundamentum.audit [--since D] [--until D] [--plugin P] [--lines]``.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Iterator, Optional

KEEP_DAYS = 30
HOOK_LIMIT = (
    30.0  # Hermes plugins.hook_callback_timeout default (hermes_cli/plugins_dispatch.py:183)
)
EVENTS = ("block", "would_block", "slow", "error", "denied")
PREFIX = "refusals-"
_IDENT = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_DETAIL = re.compile(r"^[A-Za-z0-9_.:/ ()-]{0,80}$")
_LONG = 128

log = logging.getLogger(__name__)


def _home() -> Path:
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        home = Path.home()  # same rule as hermes_constants.data_home
        legacy = (home / ".hermes").is_dir() and not (home / ".nyra").is_dir()
        return home / (".hermes" if legacy else ".nyra")
    return get_hermes_home()


def folder() -> Path:
    here = _home()
    # a profile lives at <root>/profiles/<name>; every profile shares the root's log
    root = here.parent.parent if here.parent.name == "profiles" else here
    return root / "audit"


def _profile() -> str:
    here = _home()
    return here.name if here.parent.name == "profiles" else "default"


def _ident(value: str, empty: bool = False) -> str:
    value = str(value or "")
    if empty and not value:
        return ""
    return value if _IDENT.match(value) else "invalid"


def refusal(
    plugin: str,
    ev: str,
    tool: str,
    reason: str,
    *,
    mode: str = "on",
    session: str = "",
    call: str = "",
    detail: str = "",
    now: Optional[float] = None,
) -> None:
    """Append one refusal line and prune old files. Never raises."""
    try:
        now = time.time() if now is None else now
        detail = str(detail or "")
        line = {
            "ts": datetime.datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
            "profile": _ident(_profile()),
            "plugin": _ident(plugin),
            "ev": ev if ev in EVENTS else "invalid",
            "mode": _ident(mode),
            "tool": _ident(tool),
            "reason": _ident(reason),
            "detail": detail if _DETAIL.match(detail) else "",
            "s": str(session or "")[:_LONG],
            "call": str(call or "")[:_LONG],
            "card": _ident(os.environ.get("HERMES_KANBAN_TASK", ""), empty=True),  # process env
        }
        data = (json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        where = folder()
        where.mkdir(parents=True, exist_ok=True)
        path = where / f"{PREFIX}{time.strftime('%Y%m%d', time.localtime(now))}.jsonl"
        # one write on O_APPEND: concurrent writers (threads, kanban workers) never interleave
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        for old in where.glob(f"{PREFIX}*.jsonl"):
            if now - old.stat().st_mtime > KEEP_DAYS * 86400:
                old.unlink(missing_ok=True)
    except Exception as exc:  # recording must never break a tool call
        log.debug("audit: refusal not recorded: %s", exc)


def _day(path: Path) -> Optional[datetime.date]:
    try:
        return datetime.datetime.strptime(path.name[len(PREFIX) : -len(".jsonl")], "%Y%m%d").date()
    except ValueError:
        return None


def read(since: datetime.date, until: datetime.date) -> Iterator[dict]:
    """Well-formed lines of the files dated in ``[since, until]``, oldest first."""
    try:
        paths = sorted(folder().glob(f"{PREFIX}*.jsonl"))
    except OSError:
        return
    for path in paths:
        day = _day(path)
        if day is None or not since <= day <= until:
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        for text in lines:
            try:
                got = json.loads(text)
            except ValueError:
                continue
            if isinstance(got, dict):
                yield got


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(
        prog="python3 -m fundamentum.audit", description=__doc__.splitlines()[0]
    )
    p.add_argument(
        "--since",
        type=datetime.date.fromisoformat,
        help="first day, YYYY-MM-DD (default: 6 days ago)",
    )
    p.add_argument(
        "--until", type=datetime.date.fromisoformat, help="last day, inclusive (default: today)"
    )
    p.add_argument("--plugin", help="only this plugin")
    p.add_argument("--lines", action="store_true", help="print the raw lines instead of counts")
    a = p.parse_args(argv)
    until = a.until or datetime.date.today()
    since = a.since or until - datetime.timedelta(days=6)
    counts: collections.Counter = collections.Counter()
    for line in read(since, until):
        if a.plugin and line.get("plugin") != a.plugin:
            continue
        if a.lines:
            print(json.dumps(line, ensure_ascii=False, separators=(",", ":")))
        else:
            counts[
                (
                    str(line.get("ts", ""))[:10],
                    *(str(line.get(k, "")) for k in ("plugin", "ev", "reason")),
                )
            ] += 1
    for key, n in sorted(counts.items()):
        print(" ".join(key), n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
