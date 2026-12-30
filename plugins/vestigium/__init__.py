"""vestigium: the agent's side of /rollback.

The snapshots Hermes takes before file edits (``checkpoints.enabled``) were reachable only through the user's
/rollback. These tools let the agent list them, diff one, and restore one in safe mode: only files the agent
wrote are reverted, the user's later edits stay, and Hermes snapshots the current state first. A full restore
over the user's edits (/rollback N --all) stays with the user.
"""

from __future__ import annotations

import inspect
import json
import os
from typing import Any

TOOLSET = "checkpoint"
_PATH = {
    "type": "string",
    "description": "A file or folder inside the project; default: the terminal's current folder.",
}
_REF = {
    "type": "string",
    "description": "Snapshot number from checkpoint_list (1 = newest) or its hash.",
}

LIST = {
    "name": "checkpoint_list",
    "description": "List the filesystem snapshots Hermes took of a project before file edits (newest first).",
    "parameters": {"type": "object", "properties": {"path": _PATH}, "additionalProperties": False},
}
DIFF = {
    "name": "checkpoint_diff",
    "description": "Show what changed in the project since a snapshot.",
    "parameters": {
        "type": "object",
        "properties": {"ref": _REF, "path": _PATH},
        "required": ["ref"],
        "additionalProperties": False,
    },
}
RESTORE = {
    "name": "checkpoint_restore",
    "description": (
        "Revert the files YOU wrote back to a snapshot. Files the user edited afterwards are kept and listed; "
        "the current state is snapshotted first, so this can be undone. Tell the user what you restored."
    ),
    "parameters": {
        "type": "object",
        "properties": {"ref": _REF, "path": _PATH},
        "required": ["ref"],
        "additionalProperties": False,
    },
}


def _out(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _manager():
    from hermes_cli.config import load_config
    from tools.checkpoint_manager import CheckpointManager

    cfg = load_config().get("checkpoints") or {}
    cfg = cfg if isinstance(cfg, dict) else {"enabled": bool(cfg)}
    if not cfg.get("enabled"):
        return None
    keys = ("max_snapshots", "max_total_size_mb", "max_file_size_mb", "retention_days")
    return CheckpointManager(enabled=True, **{k: cfg[k] for k in keys if k in cfg})


def _here(task_id: str | None) -> str:
    from tools import checkpoint_remote
    from tools.terminal_scope import terminal_env

    env = checkpoint_remote.remote_env(task_id) if checkpoint_remote.is_remote_backend() else None
    return getattr(env, "cwd", "") or terminal_env("TERMINAL_CWD", "")


def _project(mgr, path: str) -> tuple[str, list[dict]]:
    """The checkpointed project owning *path* (deepest match) and its snapshots, newest first."""
    path = path.rstrip("/") or "/"
    rows = [r for r in mgr.list_all_checkpoints() if isinstance(r, dict) and r.get("workdir")]
    owners = {
        r["workdir"]
        for r in rows
        if path == r["workdir"] or path.startswith(r["workdir"].rstrip("/") + "/")
    }
    if not owners:
        return "", []
    workdir = max(owners, key=len)
    return workdir, [r for r in rows if r["workdir"] == workdir]


def _resolve(args: dict, task_id: str | None):
    from tools import checkpoint_remote

    mgr = _manager()
    if mgr is None:
        return None, "Checkpoints are off for this profile (checkpoints.enabled).", "", []
    if reason := mgr.unsupported_backend_reason(task_id or "default"):
        return None, reason, "", []
    path = os.path.normpath((args.get("path") or "").strip() or _here(task_id) or ".")
    if path == ".":
        return None, "No folder given and the terminal's folder is unknown; pass path.", "", []
    try:
        workdir, rows = _project(mgr, path)
    except checkpoint_remote.ListFailed as exc:
        return None, str(exc), "", []
    if not workdir:
        return None, f"No snapshots for {path}.", "", []
    return mgr, "", workdir, rows


def _hash(rows: list[dict], ref: str) -> str:
    from agent.checkpoints.refs import resolve_checkpoint_ref

    commit = resolve_checkpoint_ref(rows, str(ref))
    # the store is shared by every project: a hash from another folder would plan deletes against the wrong tree
    for r in rows:
        if commit and str(r.get("hash", "")).startswith(commit):
            return r["hash"]
    raise ValueError(f"{ref} is not a snapshot of this project; use a number from checkpoint_list.")


def checkpoint_list(args: dict, task_id: str | None = None, **_: Any) -> str:
    mgr, error, workdir, rows = _resolve(args or {}, task_id)
    if error:
        return _out({"error": error})
    keep = ("short_hash", "timestamp", "reason", "files_changed", "insertions", "deletions")
    return _out(
        {
            "project": workdir,
            "snapshots": [
                {"n": i, **{k: r[k] for k in keep if k in r}} for i, r in enumerate(rows, 1)
            ],
        }
    )


def checkpoint_diff(args: dict, task_id: str | None = None, **_: Any) -> str:
    mgr, error, workdir, rows = _resolve(args, task_id)
    if error:
        return _out({"error": error})
    try:
        commit = _hash(rows, args["ref"])
    except ValueError as exc:
        return _out({"error": str(exc)})
    return _out({"project": workdir, **mgr.diff(workdir, commit)})


def checkpoint_restore(args: dict, task_id: str | None = None, **_: Any) -> str:
    mgr, error, workdir, rows = _resolve(args, task_id)
    if error:
        return _out({"error": error})
    if "strict" not in inspect.signature(mgr.restore).parameters:
        # without strict, an empty agent-write ledger turns a safe restore into a full one over the user's edits
        return _out(
            {
                "error": "This Hermes build cannot restore safely from a tool yet; ask the user to run /rollback."
            }
        )
    try:
        commit = _hash(rows, args["ref"])
    except ValueError as exc:
        return _out({"error": str(exc)})
    return _out({"project": workdir, **mgr.restore(workdir, commit, safe=True, strict=True)})


def post_tool_call(
    tool_name: str = "",
    status: str | None = None,
    session_id: str = "",
    tool_call_id: str = "",
    **_: Any,
) -> None:
    if tool_name in {LIST["name"], DIFF["name"], RESTORE["name"]} and status == "error":
        from .fundamentum import (
            audit,
        )  # here, not on top: the tool tests load this file without its package

        audit.refusal(
            "vestigium", "error", tool_name, "tool_error", session=session_id, call=tool_call_id
        )


def register(ctx) -> None:
    ctx.register_hook("post_tool_call", post_tool_call)
    for schema, handler, emoji in (
        (LIST, checkpoint_list, "📸"),
        (DIFF, checkpoint_diff, "🔍"),
        (RESTORE, checkpoint_restore, "⏪"),
    ):
        ctx.register_tool(
            name=schema["name"],
            toolset=TOOLSET,
            schema=schema,
            handler=handler,
            emoji=emoji,
            description=schema["description"],
        )
