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
# this file's own source, base64: spawn.prelude passes it in; imported as a file, read it back
_SRC = globals().get("_SRC") or __import__("base64").b64encode(open(__file__, "rb").read()).decode()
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
    r"_*(?:libc_)?(?:system|popen|v?fork|clone\d*|syscall|\w*spawn\w*|f?exec\w*|dl\w*sym)", re.I
)  # dlsym/dlvsym hand out any symbol's address, which a CFUNCTYPE then calls without another event
# shortcut: the gate stops model mistakes, not a script built to escape: editing sys._aegis_spawn
# turns it off; Python started with -I/-E/-S or a clean env does not inherit the hook (starting it is
# checked, what it runs after is not); a script can rewrite the channel's sitecustomize or forge
# `refuse`; upgrade to a separate process if execute_code must hold against hostile scripts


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


def _inherit(old, new):
    """Point PYTHONPATH at ``new``, whose sitecustomize puts the same hook in every Python child."""
    path = os.environ.get("PYTHONPATH", "")  # process env: the script's own children read it
    parts = [p for p in path.split(os.pathsep) if p and p != old]
    if new:
        tail = f"\ninstall({new!r})"
        # multiprocessing workers are fresh interpreters
        # written once per content, swapped in whole: a child starting meanwhile never reads half a file
        body = (
            f"__import__('builtins').exec(__import__('base64').b64decode({_SRC!r}).decode()"
            f" + {tail!r}, {{'__name__': 'aegis_spawn', '_SRC': {_SRC!r}}})\n"
            # this file shadows the environment's own sitecustomize: run the next one too
            "import os, sys, importlib.util\n"
            "from importlib.machinery import PathFinder\n"
            f"_next = PathFinder.find_spec(__name__, [p for p in sys.path if os.path.abspath(p) != {new!r}])\n"
            "if _next:\n"
            "    _next.loader.exec_module(importlib.util.module_from_spec(_next))\n"
        )
        target = f"{new}/sitecustomize.py"
        try:
            with open(target) as f:
                current = f.read()
        except OSError:
            current = None
        if current != body:
            temporary = f"{target}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(temporary, "w") as f:
                f.write(body)
            os.replace(temporary, target)
        parts.insert(0, new)
    os.environ["PYTHONPATH"] = os.pathsep.join(parts)  # process env


def install(channel):
    state = getattr(sys, "_aegis_spawn", None)
    if state is not None or channel is not None:
        _inherit(state and state["dir"], channel)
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

    def ask(command, cwd, refuse):
        d = state["dir"]
        name = f"req_{os.getpid()}_{threading.get_ident()}_{next(seq)}"
        with open(
            f"{d}/{name}.tmp", "w"
        ) as f:  # refuse: the host blocks it without a gate check, and audits
            json.dump({"command": command, "cwd": cwd, "refuse": refuse}, f)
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
        if getattr(local, "busy", False):
            return
        libc = (
            event in ("ctypes.dlsym", "ctypes.dlsym/handle")
            and isinstance(args[1], str)
            and bool(LIBC_SPAWN.fullmatch(args[1]))
        )
        if not libc and event not in EVENTS:
            return
        command, cwd = (f"ctypes {args[1]}()", os.getcwd()) if libc else _argv(event, args)
        last = getattr(local, "last", None)
        if last and last[:2] == (
            state["cell"],
            command,
        ):  # posix_spawn under a checked Popen, execvp walking PATH
            verdict = last[2]
        else:
            local.busy = True
            try:
                verdict = ask(command, cwd, libc)
            except Exception:
                verdict = {"allow": False, "reason": refused}
            finally:
                local.busy = False
            local.last = (state["cell"], command, verdict)
        if not verdict.get("allow"):
            reason = verdict.get("reason") or refused
            raise (
                AttributeError(reason) if libc else PermissionError(reason)
            )  # hasattr() reads a refused symbol as missing

    sys.addaudithook(hook)
    sys._aegis_spawn = state
