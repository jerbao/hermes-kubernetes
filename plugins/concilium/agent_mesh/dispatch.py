"""Cross-container start: the Desktop's main agent lives in the ``dashboard`` container, but bots run in
the ``gateway`` container. The dashboard queues the runner command on the shared volume and the gateway
process starts it; the result comes back through the mailbox and session injection instead of a
process-completion notification.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from .host import PLUGIN_ROOT

QUEUE_DIR = "queue"


def enqueue(root: Path, *, argv: list[str], team_dir: Path, agent_id: str) -> Path:
    queue = root / QUEUE_DIR
    queue.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = queue / f"{time.time_ns()}-{team_dir.name[:8]}-{agent_id}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"argv": argv, "team": str(team_dir), "agent": agent_id}), encoding="utf-8"
    )
    os.replace(tmp, path)
    return path


def drop(root: Path, *, team_dir: Path, agent_id: str) -> bool:
    """Remove a still-unclaimed request (agent closed before the gateway picked it up)."""
    removed = False
    for path in (root / QUEUE_DIR).glob(f"*-{team_dir.name[:8]}-{agent_id}.json"):
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed


def claim_and_start(
    root: Path,
    *,
    popen: Callable[..., subprocess.Popen] = subprocess.Popen,
) -> list[subprocess.Popen]:
    """Start every queued runner once. The rename is the claim, so several dispatchers (one per profile
    in a multiplexed gateway) never start the same request twice. The caller polls the returned
    processes so they are reaped."""
    queue = root / QUEUE_DIR
    if not queue.is_dir():
        return []
    started = []
    for path in sorted(queue.glob("*.json")):
        claimed = path.with_suffix(".claimed")
        try:
            os.replace(path, claimed)
        except FileNotFoundError:
            continue
        try:
            request = json.loads(claimed.read_text(encoding="utf-8"))
            logs = Path(request["team"]) / "logs"
            logs.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(logs / f"{request['agent']}.log", "ab") as out:
                started.append(
                    popen(
                        request["argv"],
                        cwd=str(PLUGIN_ROOT),
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                )
        finally:
            claimed.unlink(missing_ok=True)
    return started
