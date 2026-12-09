"""Runs inside the execute_code interpreter, not in Hermes: shipped as source by ``spawn.prelude``.

An audit hook sees the final argv of every process the script starts, however it was built, and
asks Aegis over a file channel on the terminal host. No answer, or a refusal, stops the process.
Standard library only: the script's interpreter may be any python3.
"""

import itertools
import json
import os
import re
import shlex
import sys
import threading
import time

WAIT = 60.0
EVENTS = (
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
    "_posixsubprocess.fork_exec",
)  # multiprocessing spawn/forkserver start their child here
# libc entry points that start a process (any prefix such as __libc_, any exec*/spawn suffix);
# ctypes reaching them, or raw syscall(), would bypass the events above
LIBC_SPAWN = re.compile(
    r"_*(?:libc_)?(?:system|popen|v?fork|clone\d*|syscall|\w*spawn\w*|f?exec\w*)", re.I
)
# shortcut: a script that edits sys._aegis_spawn turns the gate off; upgrade if execute_code must hold against hostile scripts


def _argv(event, args):
    """(command, cwd) as a shell line, from the event's own arguments."""
    if event == "os.system":
        return os.fsdecode(args[0]), os.getcwd()
    if event == "subprocess.Popen":
        argv, cwd = args[1], args[2]
    elif event == "os.spawn":
        argv, cwd = args[2], None
    else:
        argv, cwd = args[1], None
    if isinstance(argv, (str, bytes, os.PathLike)):
        command = os.fsdecode(argv)
    else:
        command = shlex.join(os.fsdecode(a) for a in argv)
    return command, os.fsdecode(cwd) if cwd else os.getcwd()


def install(channel):
    state = getattr(sys, "_aegis_spawn", None)
    if (
        state is not None
    ):  # the kernel lives across cells; the hook cannot be removed, only re-pointed
        state.update(dir=channel, cell=state["cell"] + 1)  # a verdict from an earlier cell is stale
        return
    if channel is None:  # gates off in a kernel that never had them: no hook at all
        return
    state = {"dir": channel, "cell": 0}
    seq = itertools.count(1)
    local = threading.local()
    refused = "Aegis: the gate did not answer; command blocked."

    def ask(command, cwd):
        d = state["dir"]
        name = f"req_{os.getpid()}_{threading.get_ident()}_{next(seq)}"
        with open(f"{d}/{name}.tmp", "w") as f:
            json.dump({"command": command, "cwd": cwd}, f)
        os.rename(f"{d}/{name}.tmp", f"{d}/{name}")
        res = f"{d}/res_{name[4:]}"
        end = time.monotonic() + WAIT
        while time.monotonic() < end:
            try:
                with open(res) as f:
                    verdict = json.load(f)
            except (OSError, ValueError):
                time.sleep(0.05)
                continue
            try:
                os.unlink(res)
            except OSError:
                pass
            return verdict
        return {"allow": False, "reason": refused}

    def hook(event, args):
        if state["dir"] is None:
            return
        if event == "ctypes.dlsym" and isinstance(args[1], str) and LIBC_SPAWN.fullmatch(args[1]):
            raise AttributeError(  # what ctypes raises for a missing symbol, so hasattr() reads False
                f"Aegis: ctypes access to {args[1]}() is blocked; use subprocess."
            )
        if event not in EVENTS or getattr(local, "busy", False):
            return
        command, cwd = _argv(event, args)
        last = getattr(local, "last", None)
        if last and last[:2] == (
            state["cell"],
            command,
        ):  # posix_spawn under a checked Popen, execvp walking PATH
            verdict = last[2]
        else:
            local.busy = True
            try:
                verdict = ask(command, cwd)
            except Exception:
                verdict = {"allow": False, "reason": refused}
            finally:
                local.busy = False
            local.last = (state["cell"], command, verdict)
        if not verdict.get("allow"):
            raise PermissionError(verdict.get("reason") or refused)

    sys.addaudithook(hook)
    sys._aegis_spawn = state
