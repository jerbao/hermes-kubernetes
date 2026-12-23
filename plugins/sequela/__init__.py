"""sequela: after write_file, patch or terminal, one line when the touched path has a coupling violation.

The index is built off the turn's path (session start, background thread) on the terminal host, where the
repositories are, and kept in memory; the hook only reads it, so it stays far under Hermes' hook limit.
"""

from __future__ import annotations

import base64
import contextvars
import io
import json
import logging
import posixpath
import re
import shlex
import threading
import zipfile
from pathlib import Path
from typing import Any, Optional

from .fundamentum import shell
from .fundamentum.config import setting
from .rows import COUPLINGS
from .scan import DISPOSABLE, norm

logger = logging.getLogger(__name__)

STATE = "~/.cache/sequela"
MARKER = "SEQUELA-INDEX "
_PATCHED = re.compile(
    r"^[ \t]*\*\*\*[ \t]*(?:(?:Update|Add|Delete)[ \t]+File:(.+)|Move[ \t]+File:(.+?)->(.+))$", re.M
)
_HERE = Path(__file__).resolve().parent
_lock = threading.Lock()
_index: Optional[dict] = None
_building = False
_again = False
_warned: set = set()


def _bundle() -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(_HERE.rglob("*.py")):
            rel = f.relative_to(_HERE)
            if (
                "tests" not in rel.parts
                and "__pycache__" not in rel.parts
                and rel.name != "__init__.py"
            ):
                z.write(f, f"sequela/{rel.as_posix()}")
        z.writestr("sequela/__init__.py", "")
    return base64.b64encode(buf.getvalue()).decode()


def _repos() -> list:
    return [r for r in (setting("SEQUELA_REPOS", "") or "").split(":") if r]


def _command() -> str:
    state = STATE.replace("~", "$HOME", 1)
    repos = (
        " ".join(f"--repo {shlex.quote(r)}" for r in _repos())
        or '--repo "$(git rev-parse --show-toplevel)"'
    )
    return (
        f"mkdir -p {state} && echo {_bundle()} | base64 -d > {state}/sequela.zip && "
        f"PYTHONPATH={state}/sequela.zip python3 -m sequela index {repos} > {state}/index.json; "
        f"cat {state}/index.json"
    )


def _run(command: str, task_id: str, timeout: int = 120) -> str:
    from tools.file_tools import _get_file_ops
    from tools.terminal_tool import _get_env_config

    if (_get_env_config().get("env_type") or "local") == "local":
        import subprocess

        return subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True, timeout=timeout
        ).stdout
    return _get_file_ops(task_id or "default")._exec(command, timeout=timeout).stdout


def build(task_id: str = "") -> None:
    global _index, _building, _again
    try:
        out = _run(_command(), task_id)
        line = next(
            (ln for ln in reversed((out or "").splitlines()) if ln.startswith(MARKER)), None
        )
        if line is None:
            raise RuntimeError(f"no index: {(out or '').strip()[-120:]}")
        index = json.loads(line[len(MARKER) :])
        for repo in index.get("missing") or []:
            if repo not in _warned:
                _warned.add(repo)
                logger.warning("sequela: repository %s not found, skipped", repo)
        with _lock:
            _index = index
    except Exception as exc:
        logger.warning("sequela: index not built: %s", exc)
    finally:
        with _lock:
            _building = False
            rerun, _again = _again, False
        if rerun:
            _start()


def on_session_start(session_id: str = "", **_: Any) -> None:
    _start()


def _start(changed: bool = False) -> None:
    """Build in the background; a change during a build runs one more after it."""
    global _building, _again
    with _lock:
        if _building:
            _again = _again or changed
            return
        _building = True
    # the copied context carries the profile, so SEQUELA_REPOS and the terminal resolve as in the turn
    threading.Thread(
        target=contextvars.copy_context().run,
        args=(build, ""),
        daemon=True,
        name="sequela-index",
    ).start()


def _mkdirs(command: str) -> list:
    """Operands of mkdir: shell.parse records writes, not created folders."""
    toks, _ = shell.tokenize(command)
    out, on = [], False
    for t in toks:
        if t.op:
            on = False
        elif on:
            if not t.text.startswith("-"):
                out.append(t.text)
        else:
            on = posixpath.basename(t.text) == "mkdir"
    return out


def touched(tool_name: str, args: dict) -> list:
    if tool_name in ("write_file", "patch"):
        paths = [args["path"]] if args.get("path") else []
        if tool_name == "patch":  # mode=patch names its files in the patch text
            for m in _PATCHED.finditer(str(args.get("patch") or "")):
                paths += [p.strip() for p in m.groups() if p]
        return paths
    if tool_name != "terminal" or not args.get("command"):
        return []
    plan = shell.parse(args["command"], args.get("workdir") or None)
    return plan.files + [p for a in plan.args for p in a.paths] + _mkdirs(args["command"])


def line_for(paths: list, index: dict) -> Optional[str]:
    cleaners = index.get("cleaners") or []
    for raw in paths:
        p = raw if raw.startswith(("/", "~")) else None
        name = p and norm(p, cleaners + [v["resource"] for v in index.get("violations") or []])
        if not name:
            continue
        hit = next(
            (
                v
                for v in index.get("violations") or []
                if v["resource"]
                and (name == v["resource"] or name.startswith(v["resource"].rstrip("/") + "/"))
            ),
            None,
        )
        if hit:
            return f"sequela: {hit['resource']}: {hit['message']} ({hit['where']})"
        if DISPOSABLE.search(raw) and not any(
            name == c or name.startswith(c.rstrip("/") + "/") for c in cleaners
        ):
            return f"sequela: {name} generates disposable files; cleaned by: nobody"
    return None


def transform_tool_result(
    tool_name: str = "", args: Any = None, result: Any = None, **_: Any
) -> Optional[str]:
    try:
        if tool_name not in ("write_file", "patch", "terminal"):
            return None
        paths = touched(tool_name, args or {})
        if any(f"/{path}".endswith(f"/{COUPLINGS}") for path in paths):
            _start(changed=True)
        with _lock:
            index = _index
        if index is None or not isinstance(result, str):
            return None
        line = line_for(paths, index)
        return f"{result}\n{line}" if line else None
    except Exception as exc:
        if type(exc).__name__ not in _warned:
            _warned.add(type(exc).__name__)
            logger.warning("sequela: hook skipped: %s", exc)
        return None


def register(ctx: Any) -> None:
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("transform_tool_result", transform_tool_result)
