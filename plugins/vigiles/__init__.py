"""vigiles: what an agent command leaves running ends with it.

Each terminal command runs in its own systemd user scope (the shell joins it, so cwd, env and the core's
wrapper stay as they are); at the end of a foreground command whatever is still in the scope is stopped,
and a background command keeps running until its deadline. Each execute_code cell runs in its own
cgroup under the kernel's scope, emptied when the cell returns. Containers and compose projects created
inside go through a docker shim that gives them a deadline (3 days by default); an hourly timer removes them.
``VIGILES_MODE``: off, shadow (report only, the default) or on.
"""

from __future__ import annotations

import json
import logging
import shlex
import subprocess
import threading
import time
from typing import Any, Dict, Optional, Tuple

from . import scope
from .fundamentum.config import setting

logger = logging.getLogger(__name__)

MARKER = "VIGILES-HOME "
_lock = threading.Lock()
_homes: Dict[Tuple[str, str], Tuple[Optional[str], float, float]] = {}
RETRY_SECONDS = (
    60  # first re-probe of a host without a user bus; the wait doubles up to RETRY_MAX_SECONDS
)
RETRY_MAX_SECONDS = 3600
UNWATCHED = "vigiles: no systemd user bus on the terminal host; this ran unwatched"
_TAG = scope.version()
_BUNDLE = scope.bundle()


def _mode() -> str:
    mode = (setting("VIGILES_MODE", "shadow") or "shadow").lower()
    return mode if mode in ("off", "shadow", "on") else "shadow"


def _run(
    command: str, task_id: str, timeout: int = 30, stdin: Optional[str] = None
) -> Tuple[int, str]:
    from tools.terminal_tool import _get_env_config

    if (_get_env_config().get("env_type") or "local") == "local":
        done = subprocess.run(
            ["sh", "-c", command], input=stdin, capture_output=True, text=True, timeout=timeout
        )
        return done.returncode, done.stdout
    from tools.file_tools import _get_file_ops

    result = _get_file_ops(task_id or "default")._exec(command, timeout=timeout, stdin_data=stdin)
    return result.exit_code, result.stdout


def _home(task_id: str) -> Optional[str]:
    """Where host/ lives on the terminal host, installed on first use; None without a systemd user bus."""
    key = (task_id or "default", _TAG)
    with _lock:
        home, at, wait = _homes.get(key, (None, 0.0, 0.0))
        if home is not None or time.monotonic() - at < wait:
            return home
    failed = None
    try:
        _, out = _run(scope.install_command(_TAG), task_id, stdin=_BUNDLE)
        line = next(
            (ln for ln in reversed((out or "").splitlines()) if ln.startswith(MARKER)), None
        )
        home = line[len(MARKER) :].strip() if line else None
    except Exception as exc:
        home, failed = None, exc
    if home is None:
        if not wait and failed is None:
            logger.warning(
                "vigiles: no systemd user bus on the terminal host; commands run unwrapped"
            )
        elif not wait:
            logger.warning("vigiles: could not install on the terminal host: %s", failed)
        wait = min(2 * wait, RETRY_MAX_SECONDS) if wait else RETRY_SECONDS
    with _lock:
        _homes[key] = (home, time.monotonic(), wait)
    return home


def _terminal(args: Dict[str, Any], next_call: Any, session: str, task_id: str, mode: str) -> Any:
    from tools.terminal_tool import FOREGROUND_MAX_TIMEOUT, _get_env_config
    from tools.terminal_tool_guards import trailing_amp_background_command

    shape = scope.plan(
        args,
        mode,
        int(_get_env_config().get("timeout") or 180),
        FOREGROUND_MAX_TIMEOUT,
        trailing_amp_background_command,
    )
    home = _home(task_id) if shape else None
    if home is None:
        result = next_call(args)
        return _note(result, UNWATCHED) if shape else result
    kind, seconds = shape
    name = scope.unit(session, kind == "bg")
    return next_call(
        {**args, "command": scope.prefix(home, name, seconds, mode, kind) + args["command"]}
    )


def _note(result: Any, text: str) -> Any:
    try:
        data = json.loads(result) if isinstance(result, str) else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not text:
        return result
    return json.dumps({**data, "vigiles": text}, ensure_ascii=False)


def _cell(args: Dict[str, Any], next_call: Any, task_id: str, mode: str) -> Any:
    code = args.get("code")
    wanted = isinstance(code, str) and code.strip()
    home = _home(task_id) if wanted else None
    if home is None:
        result = next_call(args)
        return _note(result, UNWATCHED) if wanted else result
    name = scope.cell_name()
    ended = False
    try:
        result = next_call({**args, "code": scope.inject(code, scope.cell_line(name, mode, home))})
        ended = True
        return _note(result, _end_cell(home, name, mode, task_id))
    finally:
        if not ended:
            _end_cell(home, name, mode, task_id)


def _end_cell(home: str, name: str, mode: str, task_id: str) -> str:
    try:
        _, out = _run(
            f"{shlex.quote(home + '/cell-end')} {shlex.quote(name)} {shlex.quote(mode)}",
            task_id,
            timeout=60,
        )
        return (out or "").strip()
    except Exception as exc:
        logger.warning("vigiles: end of cell %s failed: %s", name, exc)
        return ""


def tool_execution(**kw: Any) -> Any:
    """Middleware: terminal commands run in their own scope, execute_code cells in their own cgroup."""
    next_call, args, tool = kw["next_call"], kw.get("args"), kw.get("tool_name")
    mode = _mode()
    if mode == "off" or tool not in ("terminal", "execute_code") or not isinstance(args, dict):
        return next_call(args)
    if tool == "terminal":
        return _terminal(args, next_call, kw.get("session_id") or "", kw.get("task_id") or "", mode)
    return _cell(args, next_call, kw.get("task_id") or "", mode)


def register(ctx: Any) -> None:
    ctx.register_middleware("tool_execution", tool_execution)
