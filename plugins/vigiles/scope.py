"""What vigiles wraps and how: the unit, the deadline and the line that puts a command or a cell in it.

Nothing here touches the terminal host; ``__init__`` runs what these functions build.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import re
import secrets
import shlex
import tarfile
from pathlib import Path
from typing import Any, Optional, Tuple

HOST = Path(__file__).resolve().parent / "host"
CELL = (Path(__file__).resolve().parent / "cell.py").read_text(encoding="utf-8")
BACKGROUND_SECONDS = (
    24 * 3600
)  # the owner's default for background jobs; more only when the command asks
SLACK_SECONDS = 60  # past the core's own timeout kill, so the core always acts first
# the explicit request for a longer background deadline: `VIGILES_MAX_SEC=172800 ./serve`
_MAX = re.compile(r"\A\s*VIGILES_MAX_SEC=(\d+)\s")


def _tag(session: str) -> str:
    return hashlib.sha1((session or "-").encode()).hexdigest()[:8]


def unit(session: str, background: bool) -> str:
    return f"hx-{'bg-' if background else ''}{_tag(session)}-{secrets.token_hex(4)}"


def cell_name() -> str:
    return f"hx-c-{secrets.token_hex(6)}"


def plan(
    args: Any, mode: str, default_timeout: int, cap: int, background_amp=lambda command: None
) -> Optional[Tuple[str, int]]:
    """("fg"|"bg", deadline seconds; 0 = none) for a terminal call, or None when it is not wrapped.

    The core picks background after the middleware runs (``_plan_execution``), so the same three
    signals are read here: ``background``, a lone trailing ``&``, a foreground timeout over the cap.
    """
    command = args.get("command") if isinstance(args, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    # comments only: nothing to watch, and `prefix` ending in `&&` would leave bash without an operand
    # bash breaks lines only on \n and blanks are only space and tab
    if all(not ln.strip(" \t") or ln.lstrip(" \t").startswith("#") for ln in command.split("\n")):
        return None
    timeout = args.get("timeout")
    timeout = (
        timeout
        if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0
        else default_timeout
    )
    amp = background_amp(command) is not None
    if mode != "on":
        return (
            "bg" if args.get("background") or amp or timeout > cap else "fg"
        ), 0  # shadow kills nothing
    if not args.get("background") and not amp:
        # an over-cap foreground timeout runs in the background, but still asked for that bound
        return ("bg" if timeout > cap else "fg"), timeout + SLACK_SECONDS
    asked = _MAX.match(command)
    return "bg", int(asked.group(1)) if asked else BACKGROUND_SECONDS


def prefix(home: str, name: str, seconds: int, mode: str, kind: str) -> str:
    # `&&`, not `;`: the core's trailing-`&` rewrite and its approval identity see one and-or list
    q = shlex.quote
    return (
        f". {q(home + '/v.sh')} {q(name)} {int(seconds)} {q(mode)} {kind} 2>/dev/null || true && "
    )


def bundle() -> str:
    """host/ as a base64 tar.gz, executable bits kept."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for path in sorted(HOST.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                tar.add(path, arcname=str(path.relative_to(HOST)), recursive=False)
    return base64.b64encode(raw.getvalue()).decode("ascii")


def version() -> str:
    digest = hashlib.sha256()
    for path in sorted(HOST.rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(HOST)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()[:12]


def install_command(tag: str) -> str:
    """Unpacks the stdin bundle once per version into the user's state dir; prints where, when systemd answers."""
    # not the runtime dir: a reboot empties it, and the gateway caches this path and the project deadlines live beside it
    return (
        f'b="${{XDG_STATE_HOME:-$HOME/.local/state}}/vigiles/{tag}"; '
        'if [ ! -x "$b/cell-end" ]; then t="$b.tmp.$$"; mkdir -p "$t/cells" && base64 -d | tar xzf - -C "$t" '
        '&& { mv -T "$t" "$b" 2>/dev/null || rm -rf "$t"; }; else cat >/dev/null; fi; '
        'busctl --user status >/dev/null 2>&1 && [ -x "$b/cell-end" ] && echo "VIGILES-HOME $b"'
    )


def cell_line(name: str, mode: str, home: str) -> str:
    body = base64.b64encode((CELL + f"\ncell({name!r}, {mode!r}, {home!r})\n").encode()).decode()
    return f"__import__('builtins').exec(__import__('base64').b64decode({body!r}).decode(), {{'__name__': 'vigiles_cell'}})\n"


def inject(code: str, line: str) -> str:
    """``code`` with ``line`` after its docstring and ``from __future__`` imports, which must stay first."""
    try:
        body = ast.parse(code).body
    except SyntaxError:
        return line + code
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
        return line + code
    # the breaks ast counts in end_lineno; str.splitlines also splits on \f, \x1c-\x1e, \x85, \u2028...
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z", code)
    cut = sum(len(text) for text in lines[: last.end_lineno - 1])
    cut += len(lines[last.end_lineno - 1].encode()[: last.end_col_offset].decode())
    return code[:cut] + "\n" + line + code[cut:].lstrip(" \t;")
