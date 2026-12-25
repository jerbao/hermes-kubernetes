from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
from typing import Any

try:
    from .fundamentum.config import setting
except ImportError:  # run as a script by spawn_detached
    from fundamentum.config import setting

log = logging.getLogger(__name__)

ENV = "REGULA_BOARD_NOTIFIER_PROFILE"
_CREATED = re.compile(r"session_id:\s*(\S+)")


def read_description(board: str) -> str:
    from hermes_cli.kanban_db_boards import read_board_metadata

    return read_board_metadata(board).get("description") or ""


def write_description(board: str, text: str) -> None:
    from hermes_cli.kanban_db_boards import write_board_metadata

    write_board_metadata(board, description=text)


def session_ended(profile: str, sid: str) -> bool:
    from hermes_cli.profiles import get_profile_dir

    db = sqlite3.connect(
        f"file:{get_profile_dir(profile) / 'state.db'}?mode=ro", uri=True, timeout=5
    )
    try:
        row = db.execute("SELECT ended_at FROM sessions WHERE id = ?", (sid,)).fetchone()
    finally:
        db.close()
    return row is None or row[0] is not None


def create_session(profile: str, board: str) -> str:
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "hermes_cli.main",
            "-p",
            profile,
            "chat",
            "-Q",
            "-q",
            f"Board {board}",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    found = _CREATED.search(done.stderr + done.stdout)  # `-Q` prints session_id on stderr
    if not found:
        raise RuntimeError(f"no session_id in `hermes -p {profile} chat` output")
    return found.group(1)


def subscribe(
    *, board: str, task_id: str, session_id: str, notifier_profile: str, delivery_mode: str
) -> None:
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_db_notify import add_notify_sub

    with connect_closing(board=board) as conn:
        add_notify_sub(
            conn,
            task_id=task_id,
            platform="local",
            chat_id=session_id,
            notifier_profile=notifier_profile,
            delivery_mode=delivery_mode,
        )


def _board(args: dict) -> str | None:
    board = args.get("board") or setting("HERMES_KANBAN_BOARD")
    if board:
        return str(board)
    from hermes_cli.kanban_db import get_current_board

    return get_current_board()


def _marker(profile: str) -> re.Pattern[str]:
    # the board description names the notifier session as `<profile>: <session id>`
    return re.compile(rf"^{re.escape(profile)}:\s*(\S+)\s*$", re.M)


def _live_session(profile: str, board: str) -> str | None:
    found = _marker(profile).search(read_description(board))
    return found.group(1) if found and not session_ended(profile, found.group(1)) else None


def _session(profile: str, board: str) -> str:
    sid = _live_session(profile, board)
    if sid:
        return sid
    desc = read_description(board)
    sid = create_session(profile, board)
    line, marker = f"{profile}: {sid}", _marker(profile)
    write_description(
        board, marker.sub(line, desc) if marker.search(desc) else f"{desc}\n{line}".strip()
    )
    return sid


def spawn_detached(board: str, task_id: str, profile: str) -> None:
    # `hermes chat` takes ~100 s, far over hook_callback_timeout (30 s), so it runs outside the hook
    from hermes_constants import get_hermes_home

    logs = get_hermes_home() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / "board_notify.log", "ab") as out:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), board, task_id, profile],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
        )


def _background(board: str, task_id: str, profile: str) -> None:
    try:
        subscribe(
            board=board,
            task_id=task_id,
            session_id=_session(profile, board),
            notifier_profile=profile,
            delivery_mode="wake",
        )
    except subprocess.CalledProcessError as exc:
        # check=True hides the child `hermes` stderr; without it the log only shows the exit code
        log.error(
            "board_notify %s %s: %s\n%s%s", board, task_id, exc, exc.stderr or "", exc.stdout or ""
        )
        raise


def on_tool_call(tool_name: str, args: Any, status: str | None, result: Any) -> None:
    if (
        tool_name != "kanban_create"
        or status != "ok"
        or not isinstance(args, dict)
        or args.get("parents")
    ):
        return
    profile = setting(ENV, "") or ""
    if not profile:
        return
    try:
        res = json.loads(result) if isinstance(result, str) else result
        if (
            not isinstance(res, dict)
            or not res.get("ok")
            or res.get("subscribed")
            or not res.get("task_id")
        ):
            return
        board = _board(args)
        if not board:
            return
        sid = _live_session(profile, board)
        if sid:
            subscribe(
                board=board,
                task_id=res["task_id"],
                session_id=sid,
                notifier_profile=profile,
                delivery_mode="wake",
            )
        else:
            spawn_detached(board, res["task_id"], profile)
    except Exception as exc:
        log.warning("regula: board_notify skipped: %s", exc)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _background(*sys.argv[1:4])
