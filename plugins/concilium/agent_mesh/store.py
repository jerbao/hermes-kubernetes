"""Team state shared by the gateway, the runners and the bot processes.

One directory per conversation epoch (``<root>/<key hash>/<epoch>/``, with ``<key hash>/current`` naming
the live epoch): ``team.json`` holds the team, its agents and cursors, ``mailbox.jsonl`` every message,
``results/<agent>.md`` each agent's latest answer. A reset starts a new epoch, so a runner or bot of the
previous one can never write into the new team. Every writer takes the team's ``flock``; nothing lives
in module globals because the multiplexed gateway loads one plugin instance per profile.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

ROOT_ENV = "HERMES_MESH_ROOT"
PARENT = "parent"

TERMINAL_STATUSES = frozenset({"done", "failed", "closed"})
LIVE_STATUSES = frozenset({"queued", "starting", "running", "parked"})

_NAME_RE = re.compile(r"[^a-z0-9-]+")


def mesh_root() -> Path:
    override = os.environ.get(ROOT_ENV, "").strip()  # process env
    if override:
        return Path(override)
    from hermes_constants import get_default_hermes_root

    return get_default_hermes_root() / "mesh"


def team_id(team_key: str) -> str:
    return hashlib.sha256(team_key.encode("utf-8")).hexdigest()[:16]


def slug(value: str) -> str:
    return _NAME_RE.sub("-", value.strip().lower()).strip("-")[:32]


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class Team:
    """Handle on one team directory. Cheap to build; every access re-reads the disk."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    @classmethod
    def for_key(cls, team_key: str, root: Path | None = None) -> Team | None:
        """The conversation's live epoch, or None when it never had one."""
        base = (root or mesh_root()) / team_id(team_key)
        try:
            epoch = (base / "current").read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        return cls(base / epoch) if epoch else None

    @classmethod
    def create(cls, team_key: str, root: Path | None = None) -> Team:
        base = (root or mesh_root()) / team_id(team_key)
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        team = cls(base / secrets.token_hex(4))
        team.path.mkdir(mode=0o700)
        _atomic_write(base / "current", team.path.name)
        return team

    @property
    def id(self) -> str:
        """Unique per conversation epoch; used in branch, worktree and session names."""
        return f"{self.path.parent.name[:8]}-{self.path.name}"

    @property
    def state_file(self) -> Path:
        return self.path / "team.json"

    @property
    def mailbox_file(self) -> Path:
        return self.path / "mailbox.jsonl"

    def result_file(self, agent_id: str) -> Path:
        return self.path / "results" / f"{agent_id}.md"

    def exists(self) -> bool:
        return self.state_file.exists()

    def signature(self) -> tuple:
        """Changes whenever the state or the mailbox is written."""
        out = []
        for path in (self.state_file, self.mailbox_file):
            try:
                st = path.stat()
            except FileNotFoundError:
                out.append(None)
            else:
                out.append((st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))
        return tuple(out)

    @contextlib.contextmanager
    def _flock(self, mode: int) -> Iterator[None]:
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.path / ".lock", "a+") as fh:
            fcntl.flock(fh, mode)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        state.setdefault("team", self.id)
        state.setdefault("agents", {})
        state.setdefault("pairs", {})
        state.setdefault("next_seq", 1)
        state.setdefault("parent_read_seq", 0)
        return state

    def read(self) -> dict[str, Any]:
        with self._flock(fcntl.LOCK_SH):
            return self._read_unlocked()

    @contextlib.contextmanager
    def update(self) -> Iterator[dict[str, Any]]:
        """Read-modify-write under the exclusive lock; writes only when the state changed."""
        with self._flock(fcntl.LOCK_EX):
            state = self._read_unlocked()
            before = json.dumps(state, sort_keys=True)
            yield state
            after = json.dumps(state, sort_keys=True, indent=1)
            if json.dumps(state, sort_keys=True) != before:
                _atomic_write(self.state_file, after)

    # -- mailbox -------------------------------------------------------------------------------

    def post(
        self,
        state: dict[str, Any],
        *,
        sender: str,
        to: str,
        body: str,
        kind: str = "message",
        urgent: bool = False,
        hop: int = 0,
        **extra: Any,
    ) -> dict[str, Any]:
        """Append one message; call inside ``update()`` so seq and file stay consistent."""
        # the reader may have passed next_seq on the line of a post whose ``update()`` failed
        if to == PARENT:
            read = state.get("parent_read_seq", 0)
        else:
            read = state["agents"].get(to, {}).get("read_seq", 0)
        seq = max(state["next_seq"], read + 1)
        state["next_seq"] = seq + 1
        message = {
            "seq": seq,
            "ts": time.time(),
            "from": sender,
            "to": to,
            "body": body,
            "kind": kind,
            "urgent": bool(urgent),
            "hop": hop,
            **extra,
        }
        with open(self.mailbox_file, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(message, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return message

    def messages(
        self, *, to: str | None = None, after: int = 0, involving: str | None = None
    ) -> list[dict]:
        try:
            # bytes: a line another process is still writing may end inside a character
            lines = self.mailbox_file.read_bytes().splitlines()
        except FileNotFoundError:
            return []
        by_seq = {}
        for line in lines:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            # a post whose ``update()`` failed leaves its line behind and its seq to the next post
            by_seq[message["seq"]] = message
        return [
            m
            for m in by_seq.values()
            if m["seq"] > after
            and (to is None or m["to"] == to)
            and (involving is None or involving in (m["to"], m["from"]))
        ]

    def take_unread(self, reader: str) -> list[dict]:
        """Messages addressed to ``reader`` past its cursor; advances the cursor."""
        with self.update() as state:
            cursor_owner = state if reader == PARENT else state["agents"].get(reader)
            if cursor_owner is None:
                return []
            key = "parent_read_seq" if reader == PARENT else "read_seq"
            unread = self.messages(to=reader, after=cursor_owner.get(key, 0))
            if unread:
                cursor_owner[key] = unread[-1]["seq"]
            return unread

    def peek_unread(self, reader: str) -> list[dict]:
        state = self.read()
        cursor_owner = state if reader == PARENT else state["agents"].get(reader)
        if cursor_owner is None:
            return []
        key = "parent_read_seq" if reader == PARENT else "read_seq"
        return self.messages(to=reader, after=cursor_owner.get(key, 0))

    # -- results -------------------------------------------------------------------------------

    def write_result(self, agent_id: str, text: str) -> None:
        path = self.result_file(agent_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        _atomic_write(path, text)

    def read_result(self, agent_id: str) -> str:
        try:
            return self.result_file(agent_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""


def team_by_id(team_id: str, root: Path | None = None) -> Team | None:
    """The team of a session title (``<8hex>-<8hex>``); None when unknown or ambiguous."""
    prefix, sep, epoch = team_id.partition("-")
    if not sep or not prefix or not epoch:
        return None
    matches = [
        p for p in (root or mesh_root()).glob(f"{prefix}*/{epoch}") if (p / "team.json").is_file()
    ]
    return Team(matches[0]) if len(matches) == 1 else None


def iter_teams(root: Path | None = None) -> Iterator[Team]:
    for state in sorted((root or mesh_root()).glob("*/*/team.json")):
        yield Team(state.parent)


def neutralize(text: str) -> str:
    """Bot text cannot close or open the wrapper that marks it as untrusted."""
    return text.replace("<agent-result", "&lt;agent-result").replace(
        "</agent-result", "&lt;/agent-result"
    )


def format_messages(messages: list[dict]) -> str:
    """One line per message; the body is JSON-encoded so it cannot forge further ``- from`` lines."""
    lines = []
    for message in messages:
        tag = "" if message.get("kind", "message") == "message" else f" [{message['kind']}]"
        lines.append(
            f"- from {message['from']}{tag}: {json.dumps(neutralize(message['body']), ensure_ascii=False)}"
        )
    return "\n".join(lines)


def wakes(message: dict, waiting_for: str | None) -> bool:
    """Whether a message ends a park: from the awaited sender, from the parent, or a forwarded result."""
    return message["from"] in (waiting_for, PARENT) or message.get("kind") == "forward"


def new_agent_record(
    *, agent_id: str, bot: str, task: str, budget: dict, workdir: str | None
) -> dict:
    now = time.time()
    return {
        "id": agent_id,
        "bot": bot,
        "task": task,
        "status": "starting",
        "created_at": now,
        "updated_at": now,
        "started_at": None,
        "finished_at": None,
        "runs": 0,
        "sent": 0,
        "read_seq": 0,
        "budget": budget,
        "workdir": workdir,
        "worktree": None,
        "session_title": None,
        "session_id": None,
        "pid": None,
        "child_pid": None,
        "process_id": None,
        "waiting_for": None,
        "progress_tools": 0,
        "cost_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "api_calls": 0,
        "error": None,
        "pause_reason": None,
        "result_delivered": False,
        "notice_sent": False,
    }


def unique_agent_id(state: dict, wanted: str) -> str:
    base = slug(wanted) or "bot"
    if base not in state["agents"] and base != PARENT:
        return base
    n = 2
    while f"{base}-{n}" in state["agents"]:
        n += 1
    return f"{base}-{n}"
