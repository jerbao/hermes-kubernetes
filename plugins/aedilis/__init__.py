"""aedilis: keep the terminal host's disk under a threshold by removing what builds and downloads rebuild.

The upstream disk-cleanup plugin only sees HERMES_HOME inside the gateway; the disk that fills is the
terminal host's. After a turn this plugin asks the terminal, through Hermes' own terminal backend, how full
that disk is; above the threshold it starts ``sweep.py`` there in the background and reports the result on
the next turn.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .fundamentum.config import setting

logger = logging.getLogger(__name__)

CHECK_EVERY_S = 600        # guess: one df over ssh per 10 minutes is free; a turn-by-turn check is not
STATE = "~/.cache/aedilis"
_SWEEP = (Path(__file__).resolve().parent / "sweep.py").read_text(encoding="utf-8")
_lock = threading.Lock()
_last_check = 0.0
_last_look = 0.0
_launched = 0.0                # wall clock of our last launch: only a result started after it is announced
_pending = threading.Event()   # a sweep was started: the next turns look for its result
LOOK_EVERY_S = 60              # while a sweep runs, one `cat last.json` per minute at most, not per turn
CLOCK_SLACK_S = 120            # guess: gateway and terminal host clocks agree within this (both NTP on the LAN)


def _paths(name: str, default: str) -> list[str]:
    return [d for d in (setting(name, default) or "").split(os.pathsep) if d]


def _number(name: str, default: int) -> int:
    try:
        return int(setting(name, str(default)))
    except ValueError:
        logger.warning("aedilis: %s is not a whole number, using %s", name, default)
        return default


def _threshold() -> int:
    return _number("AEDILIS_THRESHOLD", 80)


def _max_age_days() -> int:
    return _number("AEDILIS_MAX_AGE_DAYS", 3)


def _scratch() -> list[str]:
    # the same workbenches the aegis gate lets agents delete: one setting for both
    return _paths("AEGIS_SCRATCH_DIRS", "")


def _request(force: bool = False) -> dict:
    return {"root": "~", "threshold": _threshold(), "max_age_days": _max_age_days(),
            "roots": _paths("AEDILIS_ROOTS", "~"), "uv": True,
            "scratch": _scratch(), "apply": True, "force": force, "budget_seconds": 1200}


def _launch_command(force: bool) -> str:
    payload = base64.b64encode(json.dumps(_request(force)).encode()).decode()
    program = base64.b64encode(f"{_SWEEP}\nmain({payload!r})\n".encode()).decode()
    sweep = f"python3 -c \"import base64; exec(base64.b64decode('{program}').decode())\""
    state = STATE.replace("~", "$HOME", 1)
    benches = " ".join(shlex.quote(d) for d in _scratch())
    # a workbench whose top level is older than the limit starts a sweep at any usage
    # shortcut: find sees only the top mtime, so an entry with recent work deep inside starts a sweep that
    # removes nothing, every 10 minutes; cheap (one ssh round trip), upgrade if that shows in the logs
    stale = (f"[ -n \"$(find {benches} -mindepth 1 -maxdepth 1 -mmin +{_max_age_days() * 1440} 2>/dev/null | head -1)\" ] || "
             if benches else "")
    check = "" if force else (
        f"used=$(df -P \"$HOME\" | awk 'NR==2{{sub(/%/,\"\",$5); print $5}}'); "
        f"{stale}[ \"${{used:-0}}\" -ge {_threshold()} ] || {{ echo AEDILIS-OK $used; exit 0; }}; ")
    # flock -n: one sweep at a time across turns and profiles (a running one is reported as busy, so the
    # caller does not wait for a result it did not start); setsid: it outlives this short command. The braces
    # keep `&` on the sweep alone: without them the busy check itself went to the background
    return (f"mkdir -p {state}; {check}cd \"$HOME\" && "
            f"{{ flock -n {state}/lock true || {{ echo AEDILIS-BUSY; exit 0; }}; }} && "
            f"{{ setsid flock -n {state}/lock sh -c "
            + shlex.quote(f"{sweep} > {state}/last.tmp 2>&1 && mv {state}/last.tmp {state}/last.json")
            + " </dev/null >/dev/null 2>&1 & echo AEDILIS-STARTED; }")


def _run(command: str, task_id: str, timeout: int = 30) -> tuple[int, str]:
    from tools.file_tools import _get_file_ops
    from tools.terminal_tool import _get_env_config
    if (_get_env_config().get("env_type") or "local") == "local":
        import subprocess
        done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout
    result = _get_file_ops(task_id or "default")._exec(command, timeout=timeout)
    return result.exit_code, result.stdout


def _live(task_id: str) -> bool:
    # creating a remote terminal can take over a minute, past Hermes' 30 s hook limit
    try:
        from tools.terminal_tool import _get_env_config
        from tools.terminal_tool_lifecycle import get_active_env
    except ImportError:
        return True
    local = (_get_env_config().get("env_type") or "local") == "local"
    return local or get_active_env(task_id or "default") is not None


def _last(task_id: str) -> Optional[dict]:
    code, out = _run(f"cat {STATE.replace('~', '$HOME', 1)}/last.json 2>/dev/null", task_id)
    for line in reversed((out or "").splitlines()):
        if line.startswith("AEDILIS "):
            try:
                return json.loads(line[len("AEDILIS "):])
            except ValueError:
                return None
    return None


def _gib(n: Any) -> str:
    return f"{(n or 0) / 2**30:.1f} GiB"


def _describe(result: dict) -> str:
    if result.get("error"):
        return f"aedilis: a limpeza falhou: {result['error']}"
    parts = [f"aedilis: disco {result.get('usage_before')}% → {result.get('usage_after')}%, "
             f"liberou {_gib(result.get('freed'))} em {len(result.get('removed') or [])} item(ns)"]
    if result.get("usage_after", 0) >= result.get("threshold", _threshold()):
        parts.append(f"continua acima do limite: não há mais saída de build com {_max_age_days()} dias sem uso")
    envs = result.get("environments") or []
    if envs:
        parts.append(f"{len(envs)} ambiente(s) .venv/node_modules não foram tocados (use /aedilis envs)")
    return "; ".join(parts) + "."


def _started(out: str) -> bool:
    global _launched
    if "AEDILIS-STARTED" not in (out or ""):
        return False
    _launched = time.time()
    _pending.set()
    return True


def _check(task_id: str) -> None:
    try:
        if not _live(task_id):
            return
        code, out = _run(_launch_command(force=False), task_id)
        _started(out)
        logger.debug("aedilis check: %s %s", code, (out or "").strip()[-80:])
    except Exception as exc:
        logger.debug("aedilis check failed: %s", exc)


def on_session_end(session_id: str = "", task_id: str = "", **_: Any) -> None:
    global _last_check
    now = time.monotonic()
    with _lock:
        if now - _last_check < CHECK_EVERY_S:
            return
        _last_check = now
    # off the turn's path: a slow terminal must not hold the end of the session for the ssh timeout
    threading.Thread(target=_check, args=(task_id,), daemon=True, name="aedilis-check").start()


def pre_llm_call(task_id: str = "", **_: Any) -> Optional[dict]:
    """Hand the model one line about the sweep this process started, once it finished."""
    global _last_look
    now = time.monotonic()
    with _lock:
        if not _pending.is_set() or now - _last_look < LOOK_EVERY_S:
            return None            # no ssh round trip on the turns where nothing is running
    try:
        if not _live(task_id):
            return None            # keep _pending: a later turn with a live terminal reads the result
        with _lock:
            if not _pending.is_set() or now - _last_look < LOOK_EVERY_S:
                return None        # another thread took this look while _live ran
            _last_look = now
        result = _last(task_id)
    except Exception:
        return None
    if not result or float(result.get("started") or 0) < _launched - CLOCK_SLACK_S:
        return None                # still running: last.json is an older sweep's
    _pending.clear()
    if not (result.get("removed") or result.get("error")):
        return None
    return {"context": _describe(result) + " Diga isso ao usuário em uma linha."}


def _command(raw: str = "") -> str:
    argv = raw.split()
    if argv and argv[0] == "run":
        code, out = _run(_launch_command(force=True), "")
        if _started(out):
            return "aedilis: limpeza iniciada no terminal."
        if "AEDILIS-BUSY" in out:
            return "aedilis: já há uma limpeza rodando no terminal."
        return f"aedilis: {out.strip()}"
    result = _last("")
    if not result:
        return "aedilis: nenhuma limpeza registrada ainda."
    if argv and argv[0] == "envs":
        return "\n".join(e["path"] for e in result.get("environments") or []) or "nenhum ambiente listado."
    lines = [_describe(result)]
    lines += [f"  {_gib(r['bytes'])}  {r['path']}" for r in sorted(result.get("removed") or [],
                                                                  key=lambda r: -r["bytes"])[:15]]
    return "\n".join(lines)


def register(ctx) -> None:
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("pre_llm_call", pre_llm_call)
    if hasattr(ctx, "register_command"):
        ctx.register_command("aedilis", handler=_command,
                             description="Disk cleanup on the terminal host: status, run, envs.")
