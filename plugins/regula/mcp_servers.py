from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import types
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from . import hooks
except ImportError:
    import hooks

log = logging.getLogger(__name__)

_NOTE = (
    "trust covers this server definition (command, args, env, url, headers), not the code it runs"
)
_ALLOWED = {"type", "command", "args", "env", "url", "headers"}
_REMOTE = {"http", "sse"}
_VAR = re.compile(r"\$\{([^}:]+)(?::-([^}]*))?\}")
_DONE: dict[tuple[str, str], str] = {}
_PENDING: set[tuple[str, str]] = set()
_FAILED: dict[tuple[str, str], float] = {}
_NOTES: list[str] = []
_LAST: dict[tuple[str, str], str] = {}
_THREADS: list[threading.Thread] = []
_RETRY = 300
_LOCK = threading.Lock()


def _register(defs: dict) -> list[str]:
    from tools.mcp_tool_discovery import register_mcp_servers  # tools/mcp_tool_discovery.py:539

    return register_mcp_servers(defs)


def _filter(defs: dict) -> dict:
    from tools.mcp_tool_config import _filter_suspicious_mcp_servers  # tools/mcp_tool_config.py:653

    return _filter_suspicious_mcp_servers(defs)


def _taken(server: str) -> bool:
    from tools.mcp_tool_common import _core
    from tools.mcp_tool_config import _load_mcp_config

    live = {k[1] if isinstance(k, tuple) else k for k in list(_core._servers)}
    return server in live or server in _load_mcp_config()


def _count(server: str) -> int:
    from tools.mcp_tool_common import _core

    for k, s in list(_core._servers.items()):
        if (k[1] if isinstance(k, tuple) else k) == server:
            return len(getattr(s, "_registered_tool_names", ()))  # tools/mcp_tool.py:372
    return 0


def _shutdown(server: str) -> None:
    from tools.mcp_tool_lifecycle import shutdown_mcp_servers  # tools/mcp_tool_lifecycle.py:159

    shutdown_mcp_servers(names={server})


API: dict[str, Callable] = {
    "register": _register,
    "filter": _filter,
    "taken": _taken,
    "count": _count,
    "shutdown": _shutdown,
}


def _expand(value: str, table: dict[str, str], bad: set[str]) -> str:
    def sub(m: re.Match) -> str:
        if m.group(1) in table:
            return table[m.group(1)]
        if m.group(2) is not None:
            return m.group(2)
        bad.add(m.group(0))
        return m.group(0)

    out = _VAR.sub(sub, value)
    # Hermes would expand a leftover reference again from the pod environment at connect time; names never come from expanded text
    if "${" in _VAR.sub("", value):
        bad.add("a malformed ${…} reference")
    elif "${" in out:
        bad.add("a value that expands to ${…}")
    return out


def _strs(v: Any) -> bool:
    return isinstance(v, dict) and all(
        isinstance(k, str) and isinstance(x, str) for k, x in v.items()
    )


def _show(v: Any) -> Any:
    if isinstance(v, str):
        return v if len(v) <= 200 else v[:200] + "…"
    return [_show(a) for a in v] if isinstance(v, list) else "<malformed>"


def _url(v: Any) -> str:
    try:
        u = urlsplit(v)
        return f"{u.scheme}://{u.hostname or ''}{f':{u.port}' if u.port else ''}{u.path}" + (
            "?…" if u.query or u.fragment else ""
        )
    except (ValueError, TypeError, AttributeError):
        return "<unparseable url>"


def _item(root: str, name: str, d: Any, taken: set[str]) -> dict[str, Any]:
    d = d if isinstance(d, dict) else {}
    typ = d.get("type") or ("http" if "url" in d else "stdio")
    odd = [f"key {k!r}" for k in d if k not in _ALLOWED]
    server = "proj_" + re.sub(r"[^A-Za-z0-9_]", "_", name)  # tools/mcp_tool_schema.py:147
    if (
        "__" in name or server != f"proj_{name}" or name.endswith("_")
    ):  # Hermes would rename it; rules on mcp__proj_x__* would not match
        odd.append("server name must use only letters, digits and single underscores")
    if server in taken:
        odd.append("name collides with another server in this file")
    if len(f"mcp__{server}__") > 40:  # permission rules cap the tool prefix
        odd.append("name too long for permission rules")
    taken.add(server)
    env, headers, args = d.get("env", {}), d.get("headers", {}), d.get("args", [])
    if typ == "stdio":
        if (
            not isinstance(d.get("command"), str)
            or not isinstance(args, list)
            or not all(isinstance(a, str) for a in args)
            or not _strs(env)
        ):
            odd.append("malformed command/args/env")
    elif typ in _REMOTE:
        if not isinstance(d.get("url"), str) or not _strs(headers):
            odd.append("malformed url/headers")
    else:
        odd.append(f"type {typ!r}")
    canon = json.dumps(
        {"kind": "mcp", "name": name, "def": d}, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(canon.encode()).hexdigest()
    built = None
    if not odd:
        bad: set[str] = set()
        base = {"CLAUDE_PROJECT_DIR": root}
        table = {**base, **{k: _expand(v, base, bad) for k, v in env.items()}}
        ex = lambda v: _expand(v, table, bad)  # noqa: E731
        if typ == "stdio":
            built = {
                "command": ex(d["command"]),
                "args": [ex(a) for a in args],
                "env": {k: table[k] for k in env},
                "cwd": root,
            }
        else:
            built = {
                "url": ex(d["url"]),
                "headers": {k: ex(v) for k, v in headers.items()},
                **({"transport": "sse"} if typ == "sse" else {}),
            }
        if bad:
            odd.append("unexpandable " + ", ".join(sorted(bad)))
            built = None
    where = (
        f"url={_url(d.get('url'))!r}"
        if typ in _REMOTE
        else f"command={d.get('command')!r} args={_show(d.get('args', []))!r}"
    )
    keys = (
        sorted(x for x in (env if typ == "stdio" else headers) if isinstance(x, str))
        if isinstance(env if typ == "stdio" else headers, dict)
        else []
    )
    it = {
        "kind": "mcp",
        "id": hooks.ident(root, canon),
        "digest": digest,
        "root": root,
        "file": ".mcp.json",
        "type": typ,
        "server": server,
        "odd": odd,
        "supported": not odd,
        "def": built,
    }
    it["text"] = (
        f"{it['id']} mcp server={name!r} type={typ!r} {where} {'env' if typ == 'stdio' else 'header'}_keys={keys!r} file='.mcp.json'"
    )
    return it


def items(found: Any) -> list[dict[str, Any]]:
    text = found.files.get(".mcp.json")
    if not text:
        return []
    try:
        servers = json.loads(text).get(
            "mcpServers"
        )  # https://code.claude.com/docs/en/mcp (Environment variable expansion in .mcp.json)
    except (ValueError, AttributeError):
        servers = {
            "<.mcp.json>": 1
        }  # unparseable (or truncated by the loader): one unsupported entry, never trusted
    if not isinstance(servers, dict):
        return []
    taken: set[str] = set()
    out = [_item(found.root, n, d, taken) for n, d in servers.items()]
    for it in out:
        hooks._KNOWN[it["id"]] = it
    return out


def listing(found: Any) -> list[str]:
    store, lines = hooks._read(), []
    for it in items(found):
        if not it["supported"]:
            lines.append(
                f"unsupported mcp server (not registered): {it['server']!r} {' '.join(it['odd'])}"
            )
        elif not hooks._trusted(it, store):
            lines.append(
                f"untrusted, not registered: {it['text']} root={it['root']}\n  /regula trust {it['id']} ({_NOTE})"
            )
    return lines


def _fail(server: str, why: str) -> str:
    log.warning("regula: mcp server %s not registered: %s", server, why)
    return f"mcp server {server!r} not registered: {why}"


def _try(it: dict[str, Any]) -> tuple[bool, str]:
    server, defs = it["server"], {it["server"]: it["def"]}
    if API["taken"](server):
        return False, _fail(
            server,
            "a server of that name already exists and is not replaced; a changed definition needs a restart",
        )
    if not API["filter"](defs):
        return False, _fail(
            server, "rejected by the Hermes MCP security filter (see the Hermes log)"
        )
    API["register"](defs)
    n = API["count"](
        server
    )  # counted from the live server: long tool names are hashed, so a prefix match undercounts
    if not n:
        return False, _fail(
            server,
            "registered but exposed no tools (connection failed or MCP SDK missing; see the Hermes log)",
        )
    return True, f"mcp server {server!r} registered ({n} tools, cwd={it['def'].get('cwd', '-')!r})"


def _go(it: dict[str, Any], key: tuple[str, str]) -> None:
    try:
        ok, note = _try(it)
    except Exception as exc:
        log.debug("regula: mcp register %s raised", it["server"], exc_info=True)
        ok, note = False, _fail(it["server"], f"{type(exc).__name__}, see the Hermes log")
    stale = ok and not hooks._trusted(it, hooks._read())
    with _LOCK:
        _PENDING.discard(key)
        if ok and not stale:
            _DONE[key] = it["server"]
        elif not ok:
            _FAILED[key] = time.monotonic()
        if _LAST.get(key) != note:
            _LAST[key] = note
            _NOTES.append(note)
    if stale:  # revoked while it was connecting
        try:
            API["shutdown"](it["server"])
        except Exception:
            log.debug("regula: mcp shutdown %s raised", it["server"], exc_info=True)


def sync(found: Any) -> list[str]:
    store = hooks._read()
    for it in items(found):
        key = (it["root"], it["digest"])
        if not it["supported"] or not hooks._trusted(it, store):
            continue
        with _LOCK:
            if (
                key in _DONE
                or key in _PENDING
                or time.monotonic() - _FAILED.get(key, -_RETRY) < _RETRY
            ):
                continue
            _PENDING.add(key)
            t = threading.Thread(target=_go, args=(it, key), daemon=True)
            _THREADS[:] = [x for x in _THREADS if x.is_alive()]
            _THREADS.append(t)
        t.start()
    with _LOCK:
        notes, _NOTES[:] = list(_NOTES), []
    return notes


def revoked(it: dict[str, Any]) -> str:
    with _LOCK:
        server = _DONE.pop((it["root"], it["digest"]), None)
        _FAILED.pop((it["root"], it["digest"]), None)
        _LAST.pop((it["root"], it["digest"]), None)
    if server is None:
        return "not registered in this process"
    try:
        API["shutdown"](server)
        return f"unregistered {server!r}"
    except Exception as exc:
        log.debug("regula: mcp shutdown %s raised", server, exc_info=True)
        return f"could not unregister {server!r} ({type(exc).__name__}); takes effect on restart"


hooks._ON_REVOKE["mcp"] = revoked
