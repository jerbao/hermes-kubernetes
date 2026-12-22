"""execute_code: check the final argv of each process the script starts, when it starts.

The static read of the script (``shell.parse_code``) sees only string literals. Here the cell gets a
one-line prelude (``spawn_hook``) and, for the cell's lifetime, a private folder on the terminal host
that this module polls: each request is the command and cwd the script is about to run, each answer
the gate's verdict. Nothing in Hermes' core is involved; the channel goes through the terminal runner.
"""

from __future__ import annotations

import ast
import base64
import json
import re
import shlex
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

Runner = Callable[[str, int], Tuple[int, str]]
Check = Callable[[str, str, bool], Dict[str, Any]]
PREFIX = "/tmp/aegis-spawn."
TIMEOUT = 15
STALE_MINUTES = 60  # far above the execute_code cell timeout (300 s by default)
_SOURCE = base64.b64encode(
    (Path(__file__).with_name("spawn_hook.py").read_text(encoding="utf-8")).encode()
).decode()
FAILED = {"allow": False, "reason": "Aegis: the subprocess gate failed; command blocked."}


def prelude(channel: str) -> str:
    tail = f"\ninstall({channel!r})"
    return (
        f"__import__('builtins').exec(__import__('base64').b64decode({_SOURCE!r}).decode() "
        f"+ {tail!r}, {{'__name__': 'aegis_spawn', '_SRC': {_SOURCE!r}}})\n"
    )


def inject(code: str, channel: str) -> str:
    """``code`` with the prelude after its docstring and ``from __future__`` imports, which must stay first."""
    try:
        body = ast.parse(code).body
    except SyntaxError:
        return prelude(channel) + code
    last = None
    for i, node in enumerate(body):
        doc = (
            i == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        if not (doc or isinstance(node, ast.ImportFrom) and node.module == "__future__"):
            break
        last = node
    if last is None:
        return prelude(channel) + code
    # the breaks ast counts in end_lineno; str.splitlines also splits on \f, \x1c-\x1e, \x85, \u2028...
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z", code)
    cut = sum(len(line) for line in lines[: last.end_lineno - 1])
    cut += len(lines[last.end_lineno - 1].encode()[: last.end_col_offset].decode())
    # `from __future__ import x; import os` keeps its tail after the prelude, so it runs hooked
    rest = code[cut:].lstrip(" \t;")
    return code[:cut] + "\n" + prelude(channel) + rest


def answer(lines: str, check: Check) -> Dict[str, Dict[str, Any]]:
    """``res_*`` name -> verdict, for each ``req_* <base64 json>`` line of a poll."""
    out = {}
    for line in lines.splitlines():
        name, _, body = line.partition(" ")
        # the script names the file, and the name goes into a shell command: only the hook's own shape
        if not re.fullmatch(r"req_\d+_\d+_\d+", name):
            continue
        try:
            req = json.loads(base64.b64decode(body))
            verdict = check(req["command"], req["cwd"], bool(req.get("refuse")))
        except Exception:
            verdict = FAILED
        out["res_" + name[4:]] = verdict
    return out


def serve(channel: str, run: Runner, check: Check, stop: threading.Event) -> None:
    q = shlex.quote(channel)
    # subshell: the terminal adopts the cwd a command ends in, and the channel is deleted after the cell
    poll = (
        f'(cd {q} && for f in req_*; do case $f in *.tmp) continue;; esac; [ -f "$f" ] || continue; '
        f'printf \'%s \' "$f"; base64 < "$f" | tr -d \'\\n\'; echo; rm -f "$f"; done)'
    )
    delay = 0.1
    while not stop.wait(delay):
        # each poll is a round trip on a remote terminal, but a longer wait delays the next subprocess
        delay = min(delay * 2, 0.3)
        try:
            _, out = run(poll, TIMEOUT)
            verdicts = answer(out, check)
            if verdicts:
                delay = 0.1
            for res, verdict in verdicts.items():
                data = base64.b64encode(json.dumps(verdict).encode()).decode()
                run(
                    f"(cd {q} && printf %s {data} | base64 -d > {res}.tmp && mv -f {res}.tmp {res})",
                    TIMEOUT,
                )
        except Exception:
            continue  # the script side times out and refuses: fail-closed


def run(
    args: Any,
    next_call: Callable[[Any], Any],
    run: Runner,
    check: Check,
    on: bool = True,
    strict: bool = True,
) -> Any:
    code = args.get("code") if isinstance(args, dict) else None
    if not isinstance(code, str) or not code.strip():
        return next_call(args)
    if not on:  # a kernel that took the hook in an earlier cell keeps it: point it at nothing
        return next_call({**args, "code": inject(code, None)})
    try:
        # a process killed mid-cell skips the finally below: its channel is pruned here once it sits idle
        folder, name = PREFIX.rsplit("/", 1)
        rc, out = run(
            f"find {folder} -maxdepth 1 -type d -name '{name}*' -mmin +{STALE_MINUTES} "
            f"-exec rm -rf {{}} + 2>/dev/null; umask 077 && mktemp -d {PREFIX}XXXXXXXXXX",
            TIMEOUT,
        )
        channel = (out or "").strip().splitlines()[-1] if (out or "").strip() else ""
    except Exception:
        rc, channel = 1, ""
    if rc or not channel.startswith(PREFIX):
        if not strict:  # shadow only audits: a missing channel must not cost the cell
            return next_call({**args, "code": inject(code, None)})
        return json.dumps(
            {
                "error": "Aegis: could not open the subprocess gate on the terminal host; "
                "execute_code blocked."
            }
        )
    stop = threading.Event()
    worker = threading.Thread(target=serve, args=(channel, run, check, stop), daemon=True)
    worker.start()
    try:
        return next_call({**args, "code": inject(code, channel)})
    finally:
        stop.set()
        worker.join(TIMEOUT)
        try:
            run(f"rm -rf {shlex.quote(channel)}", TIMEOUT)
        except Exception:
            pass
