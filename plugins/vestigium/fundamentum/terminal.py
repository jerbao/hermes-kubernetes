"""Where the agent's files are: the machine its terminal commands run on.

Hermes may run the terminal over ssh or in a container while the plugin runs in the gateway, so
"does this file exist" has to be asked on the terminal host. Both kinds of workspace answer the
same ``probe`` request; the remote one ships ``probe.py`` there and runs it with ``python3``.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import shlex
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import probe

MARKER = "FUNDAMENTUM-PROBE "
TIMEOUT = 15
# runs a shell command on the terminal host: (command, timeout, stdin) -> (exit code, output)
Runner = Callable[..., Tuple[int, str]]


class ProbeError(RuntimeError):
    """The terminal host could not be inspected."""


class Workspace:
    remote = False
    moved = False  # see ``terminal_moved``

    def __init__(self, cwd: Optional[str] = None) -> None:
        self._cwd = cwd

    @property
    def cwd(self) -> str:
        return self._cwd or os.getcwd()

    @property
    def named(self) -> Optional[str]:
        """The folder as configured, its links unresolved: enough to ask whether it still exists."""
        return (self._cwd or None) if self.remote else self.cwd

    def inspect(self, request: Dict[str, Any]) -> Dict[str, Any]:
        raise NotImplementedError


class LocalWorkspace(Workspace):
    def inspect(self, request: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return probe.inspect({**request, "cwd": request.get("cwd") or self.cwd})
        except Exception as exc:  # an unreadable path or a broken git: same contract as remote
            raise ProbeError(f"local probe failed: {type(exc).__name__}") from None


_COMMAND: Optional[str] = None


def _command() -> str:
    global _COMMAND
    if _COMMAND is None:
        program = (
            Path(probe.__file__).read_text(encoding="utf-8")
            + "\nimport sys\nmain(sys.stdin.read())\n"
        )
        encoded = base64.b64encode(program.encode("utf-8")).decode("ascii")
        # base64 survives every quoting layer between here and the remote shell
        _COMMAND = f"python3 -c \"import base64; exec(base64.b64decode('{encoded}').decode())\""
    return _COMMAND


def _payload(request: Dict[str, Any]) -> str:
    # stdin, not argv: the request grows with the repo and one argv string caps near 128 KB
    return base64.b64encode(json.dumps(request).encode("utf-8")).decode("ascii")


class RemoteWorkspace(Workspace):
    remote = True

    def __init__(
        self, cwd: Optional[str], run: Runner, target: Optional[Callable[..., str]] = None
    ) -> None:
        super().__init__(cwd)
        self._run = run
        self._target = target  # resolves the links of ``cwd``, or keeps the answer a probe brought

    @property
    def cwd(self) -> str:
        if not self._cwd:
            raise ProbeError("terminal working directory unknown")
        if self._target:
            self._cwd, self._target = self._target(), None
        return self._cwd

    def inspect(self, request: Dict[str, Any]) -> Dict[str, Any]:
        # one trip to the host resolves the folder and answers the request
        joined = self._target if not request.get("cwd") else None
        if joined:
            request = {**request, "cwd": self._cwd, "physical": True}
        try:
            code, output = self._run(
                _command(), TIMEOUT, _payload({**request, "cwd": request.get("cwd") or self.cwd})
            )
        except ProbeError:
            raise
        except Exception as exc:
            raise ProbeError(f"terminal unavailable: {type(exc).__name__}") from None
        for line in reversed((output or "").splitlines()):
            if line.startswith(MARKER):
                try:
                    facts = json.loads(line[len(MARKER) :])
                except ValueError:
                    break
                if joined and not facts.get("cwd_gone"):
                    self._cwd, self._target = joined(facts["cwd"]), None
                return facts
        tail = (output or "").strip().splitlines()[-1:] or [""]
        raise ProbeError(f"probe exited {code}: {tail[0][:120]}")


class Lazy:
    """A workspace built on first use: most tool calls never need one."""

    def __init__(self, factory: Callable[[], Workspace]) -> None:
        self._factory = factory
        self._made: Optional[Workspace] = None

    def get(self) -> Workspace:
        if self._made is None:
            try:
                self._made = self._factory()
            except ProbeError:
                raise
            except Exception as exc:
                raise ProbeError(f"terminal unavailable: {type(exc).__name__}") from None
        return self._made


def session_folder(task_id: str, env: Any = None) -> str:
    """Where Hermes runs a command of this task that names no workdir, asked to the terminal tool's
    own functions. Never ``env.cwd``: sessions share the environment, so another one may have moved it."""
    from tools.terminal_tool import _plan_execution, _resolve_command_cwd, session_cwd_key

    plan = _plan_execution(
        "true", task_id=task_id, timeout=None, background=False, _host_local=False
    )
    folder = _resolve_command_cwd(
        workdir=None,
        default_cwd=plan.cwd,
        session_key=session_cwd_key(task_id),
        env_type=plan.env_type,
        mounted_host=getattr(env, "host_cwd", None) or plan.host_cwd,
        env=env,
    )
    if plan.env_type == "local" and os.path.isabs(folder):
        from tools.terminal_tool import tool_session_cwd

        # without a record the shell stands in the target of a link, and `..` starts there
        return folder if tool_session_cwd(task_id) else os.path.realpath(folder)
    # `~` stays: the terminal's home may not be this process's. A deleted folder stays: the caller decides
    if plan.env_type != "local" or os.path.isabs(folder) or folder.startswith("~"):
        from tools.terminal_tool import tool_session_cwd

        # `~/.`: the home as a folder to resolve, apart from the home that `~/` rules expand to
        return "~/." if folder == "~" and not tool_session_cwd(task_id) else folder
    # a relative folder is entered from a different place by the foreground shell, by background
    # commands and by the file tools: no single answer holds until a `cd` records a full path
    return ""


def terminal_moved(task_id: str, folder: str, env: Any) -> bool:
    """This session has no recorded folder and the shared local terminal stands outside ``folder``:
    Hermes starts a relative workdir from there. Another session moved it, or a call of this one that
    named a workdir, which Hermes does not record."""
    from tools.terminal_tool import tool_session_cwd

    at = getattr(env, "cwd", None)
    if not folder or not at or tool_session_cwd(task_id):
        return False
    return os.path.realpath(at) != os.path.realpath(os.path.expanduser(folder))


# (task, configured folder, where the terminal stood) -> the folder with its links resolved by the host
_TARGETS: Dict[Tuple[str, str, str], str] = {}


def for_task(task_id: str) -> Workspace:
    """The terminal host as Hermes' own file tools reach it: local, or over ssh/docker/kubernetes.
    The backend comes from Hermes' terminal config, never from a plugin setting."""
    from tools.file_tools import _get_file_ops
    from tools.terminal_tool import _get_env_config, tool_session_cwd

    ops = _get_file_ops(task_id or "default")
    cwd = session_folder(task_id, ops.env)
    if (_get_env_config().get("env_type") or "local") == "local":
        # an unknown folder counts as a deleted one: nothing can exist below a file
        space = LocalWorkspace(cwd or "/dev/null/unknown-folder")
        space.moved = terminal_moved(task_id, cwd, ops.env)
        return space

    where: Dict[str, str] = {}

    def run(command: str, timeout: int, stdin: Optional[str] = None) -> Tuple[int, str]:
        # No cwd argument: the environment adopts the cwd a command ends in, and this must not move it.
        # The probe reads only the repo, never the synced data folder tree, so it skips the pre-command sync.
        with _without_file_sync():
            result = ops._exec(command, timeout=timeout, stdin_data=stdin, **where)
            if getattr(result, "cwd_error", "") and not where:
                # the session's folder is gone; the request carries its own cwd, so any folder will do
                where["cwd"] = "/"
                result = ops._exec(command, timeout=timeout, stdin_data=stdin, **where)
        return result.exit_code, result.stdout

    # asked again once the terminal stands elsewhere: the link may have a new target
    key = (task_id, cwd, str(getattr(ops.env, "cwd", "")))
    if not cwd or tool_session_cwd(task_id):
        return RemoteWorkspace(cwd, run)
    if key in _TARGETS:
        return RemoteWorkspace(_TARGETS[key], run)

    def target(found: str = "") -> str:
        if found:
            _TARGETS[key] = found
            return found
        # as in ``session_folder``, but only the host can read its links; a subshell keeps env.cwd
        quoted = "~/" + shlex.quote(cwd[2:]) if cwd.startswith("~/") else shlex.quote(cwd)
        # a relative folder was entered from the login folder; `_exec` already stands in it
        cd = f"cd {quoted} && " if cwd.startswith(("/", "~")) else ""
        code, output = run(f"({cd}pwd -P)", TIMEOUT)
        real = (output or "").strip().splitlines()[-1:]
        if where and not cd:
            return "/dev/null/unknown-folder"  # deleted, and the answer came from `/`
        if code == 0 and real and real[0].startswith("/"):
            return target(real[0])
        if code != 1:  # 1: `cd` found no such folder, which the probe reports as gone
            raise ProbeError(f"the session's folder could not be read (exit {code})")
        return cwd

    if cwd.startswith(("/", "~")):
        return RemoteWorkspace(cwd, run, target)
    return RemoteWorkspace(target(), run)


def _without_file_sync():
    try:
        from tools.environments.file_sync import without_file_sync
    except ImportError:  # a Hermes without the opt-out still syncs, as before
        return contextlib.nullcontext()
    return without_file_sync()
