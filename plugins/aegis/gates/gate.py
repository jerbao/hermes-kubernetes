"""Allow or block one tool call: existing source files need CodeGraph evidence first.

Files are looked up where the agent's commands run (``workspace``): with a remote terminal the
gateway's own disk says nothing about them. ``check`` never raises. If it cannot decide it
blocks, with a message saying why.
"""
from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import audit, evidence
from ..fundamentum import shell
from ..fundamentum import terminal as spaces
from ..core import client, privacy
from ..fundamentum.config import setting

SOURCE_SUFFIXES = frozenset(
    ".py .pyi .js .jsx .mjs .cjs .ts .tsx .mts .cts .vue .svelte .go .rs .c .h .cc .cxx .cpp .hh .hxx .hpp "
    ".java .kt .kts .scala .groovy .cs .fs .vb .swift .m .mm .rb .php .pl .pm .lua .r .dart .ex .exs .erl "
    ".hs .ml .clj .zig .nim .cr .jl .sql .sh .bash .zsh .ps1 .tf .elm .mli .hrl .cljs .cljc .fsx .fsi .sbt "
    ".gradle".split()
)
# files with no suffix or a fixed name that still are code
SOURCE_NAMES = frozenset({"Makefile", "GNUmakefile", "Dockerfile", "Rakefile", "Gemfile", "Jenkinsfile",
                          "CMakeLists.txt", "go.mod", "Cargo.toml", "build.gradle", "pom.xml"})
# scratch is a place, not a substring: "/srv/bench/m.py" counts only when "/srv/bench" is listed.
# Only AEGIS_SCRATCH_DIRS: /tmp is not scratch, so a throwaway tree lives in one named place
# that the disk cleanup also knows.
SCRATCH_DIRS: Tuple[str, ...] = ()
EDIT_TOOLS = ("write_file", "patch")

UNRESOLVED_QUESTION = client.noul(
    "Does this shell command overwrite, modify, or delete existing tracked source files in the git repository?",
    {"true": "The command modifies or overwrites existing source files",
     "false": "The command is read-only, runs tests, or writes only to temp/scratch"},
)


def disambiguate_unresolved(
    command: str,
    cwd: str,
    *,
    ask: Any = client.ask,
    timeout: float = 6.0,
    **ask_kwargs: Any,
) -> Tuple[bool, float]:
    """Ask System One whether an unresolved command actually modifies source files. Returns (is_write, p)."""
    if not command or not command.strip():
        return False, 0.0
    safe_state = f"CWD: {cwd}\nCOMMAND: {privacy.redact(command, limit=500)}"
    try:
        reply = ask(safe_state, {"is_write": UNRESOLVED_QUESTION}, timeout=timeout, **ask_kwargs)
        prob = float(reply["answers"]["is_write"]["noul"])
        return prob >= 0.5, round(prob, 3)
    except client.DecisionError:
        return True, 1.0  # Fail-closed: assume write under ambiguity or failure


RECIPE = ("Before editing existing code, look at it with CodeGraph: codegraph_explore(query=<symbol>, "
          "projectPath=<repo root>); if the root has no .codegraph/, run search_files in the repo, "
          "then retry.")


@dataclass
class Verdict:
    allow: bool
    message: str = ""
    reason: str = "ok"   # ok | not_source | scratch | covered | uncovered | unresolved | bad_input | error

    def as_hook(self) -> Optional[Dict[str, str]]:
        return None if self.allow else {"action": "block", "message": self.message}


ALLOW = Verdict(True)


def _is_source(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in SOURCE_SUFFIXES or os.path.basename(path) in SOURCE_NAMES


def scratch_dirs() -> List[str]:
    return list(SCRATCH_DIRS) + [d for d in (setting("AEGIS_SCRATCH_DIRS", "") or "").split(os.pathsep) if d]


def _scratch(path: str, dirs: Optional[Sequence[str]] = None) -> bool:
    """``path`` is under a scratch directory. With ``dirs`` (realpaths from the terminal host),
    ``path`` must be a realpath from there too; without, both are resolved on this machine."""
    if dirs is None:
        path, dirs = os.path.realpath(path), [os.path.realpath(d) for d in scratch_dirs()]
    return any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


def request(**fields: Any) -> Dict[str, Any]:
    """A ``probe`` request carrying what counts as source and as scratch."""
    return {"scratch": scratch_dirs(), "suffixes": sorted(SOURCE_SUFFIXES), "names": sorted(SOURCE_NAMES), **fields}


def check(tool: str, args: Any, session: str = "", turn: str = "",
          workspace: Optional[spaces.Lazy] = None) -> Verdict:
    """The verdict for one tool call. ``workspace`` defaults to this machine."""
    try:
        if tool not in EDIT_TOOLS + ("terminal", "execute_code", "process_manage"):
            return ALLOW
        if not isinstance(args, dict):
            return Verdict(False, "Aegis gates: invalid arguments; call blocked.", "bad_input")
        space = workspace or spaces.Lazy(spaces.LocalWorkspace)
        entries = evidence.seen(session, turn)
        if tool in EDIT_TOOLS:
            return _check_edit(tool, args, entries, space)
        if tool == "execute_code":
            return _check_shell({"command": args.get("code", "")}, entries, space, session=session, turn=turn,
                                parse=shell.parse_code)
        if tool == "process_manage":
            if args.get("action") not in ("submit", "write"):
                return ALLOW
            args = {"command": args.get("data", "")}  # stdin of a shell is a shell command
        return _check_shell(args, entries, space, session=session, turn=turn)
    except spaces.ProbeError as exc:
        return Verdict(False, f"Aegis gates: could not inspect the files on the terminal host ({exc}); "
                              "call blocked.", "error")
    except Exception:
        return Verdict(False, "Aegis gates: the check failed; call blocked.", "error")


def _tree_message(tree: str, scratch: Sequence[str], space: Optional[spaces.Lazy]) -> str:
    if space is None or (space.get().inspect(request(repos=[tree])).get("repos") or {}).get(tree):
        return f"{tree}: {RECIPE}"
    where = ", ".join(scratch) or "none (AEGIS_SCRATCH_DIRS is empty)"
    return (f"{tree}: folder outside any git repository; neither CodeGraph nor search_files can clear "
            f"removing it. Ask the user to delete it, or keep throwaway folders in a scratch folder: {where}.")


def _uncovered(facts: Dict[str, Any], files: Sequence[str], trees: Sequence[str], entries: set,
               space: Optional[spaces.Lazy] = None) -> Verdict:
    scratch = facts.get("scratch") or []
    for tree in trees:
        # a tree can hold whole repos below it: no exemption outside a repo
        if not _scratch(tree, scratch) and not evidence.covers(entries, "codegraph", tree):
            return Verdict(False, _tree_message(tree, scratch, space), "uncovered")
    blocked = [p for p in files
               if not _scratch(p, scratch) and _is_source(p) and not evidence.covers(entries, "codegraph", p)]
    if not blocked:
        return ALLOW
    if space is None:
        return Verdict(False, f"{blocked[0]}: {RECIPE}", "uncovered")
    # asked only when about to block: outside a git repo neither CodeGraph nor a search can cover a file
    dirs = sorted({posixpath.dirname(p) for p in blocked})
    repos = space.get().inspect(request(repos=dirs)).get("repos") or {}
    for path in blocked:
        if repos.get(posixpath.dirname(path)):
            return Verdict(False, f"{path}: {RECIPE}", "uncovered")
    return ALLOW


def _check_edit(tool: str, args: dict, entries: set, space: spaces.Lazy) -> Verdict:
    paths = [args.get("path")]
    if tool == "patch" and args.get("mode") == "patch":
        import re
        paths = re.findall(r"(?m)^\*\*\* (?:Update|Delete) File: (.+)$", str(args.get("patch", "")))
    paths = [p.strip() for p in paths if isinstance(p, str) and p.strip()]
    if any("\0" in p for p in paths):
        return Verdict(False, "Aegis gates: invalid path; call blocked.", "bad_input")
    if not paths:
        return ALLOW
    facts = space.get().inspect(request(paths=paths))
    infos = [facts["paths"].get(p) or {} for p in paths]
    existing = [i["real"] for i in infos if i.get("exists") and not i.get("dir") and i.get("real")]
    return _uncovered(facts, existing, [], entries, space)


# a cwd that cannot be on disk: lets a command be parsed before the terminal is asked where it is
_SOMEWHERE = "/\0aegis-cwd"


def _check_shell(args: dict, entries: set, space: Optional[spaces.Lazy] = None, session: str = "", turn: str = "",
                 disambiguate: bool = False, ask: Any = client.ask, parse: Any = shell.parse) -> Verdict:
    space = space or spaces.Lazy(spaces.LocalWorkspace)
    command = args.get("command", "")
    if not isinstance(command, str):
        return ALLOW
    workdir = args.get("workdir") if isinstance(args.get("workdir"), str) and args.get("workdir") else None
    if parse(command, workdir if workdir and posixpath.isabs(workdir) else _SOMEWHERE).empty():
        return ALLOW                      # writes nothing: no need to ask the terminal anything
    cwd = workdir if workdir and posixpath.isabs(workdir) else posixpath.normpath(
        posixpath.join(space.get().cwd, workdir or "."))
    plan = parse(command, cwd)
    facts = space.get().inspect(request(cwd=cwd, repos=[cwd], **plan.request()))
    writes = shell.resolve(plan, facts)
    verdict = _uncovered(facts, [t for t in writes.targets if t in writes.existing], writes.trees, entries, space)
    if not verdict.allow or not writes.unresolved:
        return verdict
    scratch = facts.get("scratch") or []
    if writes.targets and all(_scratch(t, scratch) for t in writes.targets):
        return ALLOW
    top = (facts.get("repos") or {}).get(cwd)
    if not top or evidence.covers(entries, "codegraph", top):
        return ALLOW                      # outside a repo, or the agent looked at this one this turn
    is_write, p = disambiguate_unresolved(command, cwd, ask=ask)
    audit.write("unresolved", {"cmd": privacy.redact(command, limit=120), "cwd": cwd,
                               "s": session, "t": turn, "is_write": is_write, "p": p})
    if disambiguate and not is_write:
        return ALLOW
    return Verdict(False, "A write whose target could not be resolved, inside a git repository. Explore "
                          "the repository with CodeGraph (or search_files) and retry, or write to a scratch "
                          "folder (AEGIS_SCRATCH_DIRS) and copy with an explicit target.", "unresolved")
