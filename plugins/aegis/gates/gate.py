"""Allow or block one tool call: existing source files need CodeGraph evidence first.

Files are looked up where the agent's commands run (``workspace``): with a remote terminal the
gateway's own disk says nothing about them. ``check`` never raises. If it cannot decide it
blocks, with a message saying why.
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import audit, evidence
from ..fundamentum import shell
from ..fundamentum import terminal as spaces
from ..core import client, limits, privacy
from ..fundamentum.config import setting

SOURCE_SUFFIXES = frozenset(
    ".py .pyi .js .jsx .mjs .cjs .ts .tsx .mts .cts .vue .svelte .go .rs .c .h .cc .cxx .cpp .hh .hxx .hpp "
    ".java .kt .kts .scala .groovy .cs .fs .vb .swift .m .mm .rb .php .pl .pm .lua .r .dart .ex .exs .erl "
    ".hs .ml .clj .zig .nim .cr .jl .sql .sh .bash .zsh .ps1 .tf .elm .mli .hrl .cljs .cljc .fsx .fsi .sbt "
    ".gradle".split()
)
# files with no suffix or a fixed name that still are code
SOURCE_NAMES = frozenset(
    {
        "Makefile",
        "GNUmakefile",
        "Dockerfile",
        "Rakefile",
        "Gemfile",
        "Jenkinsfile",
        "CMakeLists.txt",
        "go.mod",
        "Cargo.toml",
        "build.gradle",
        "pom.xml",
    }
)
# scratch is a place, not a substring: "/srv/bench/m.py" counts only when "/srv/bench" is listed.
# Only AEGIS_SCRATCH_DIRS: /tmp is not scratch, so a throwaway tree lives in one named place
# that the disk cleanup also knows.
SCRATCH_DIRS: Tuple[str, ...] = ()
EDIT_TOOLS = ("write_file", "patch")

UNRESOLVED_QUESTION = client.noul(
    "The shell `command` runs in `cwd`, inside the git repository at `repo_root`. A parser already "
    "found the files in `resolved_targets`; it could not tell where the parts in `unresolved_parts` "
    "write. Does running the command create, change or delete the content of a source code file "
    "inside `repo_root`? Writing under one of `scratch_dirs` or outside `repo_root` does not count. "
    "git add and git commit do not count: they only record edits already made.",
    {
        "true": "Some part of the command creates, changes or deletes a source file inside repo_root",
        "false": "The command only reads, builds or runs tests, writes outside repo_root or under scratch_dirs, "
        "or only stages and commits",
    },
)
# the whole command goes to the model; this cap only stops a pasted file from filling the request
MAX_COMMAND = 20_000


def unresolved_state(
    command: str,
    cwd: str,
    top: str,
    scratch: Sequence[str],
    targets: Sequence[str],
    pending: Sequence[str],
) -> Dict[str, Any]:
    """What the model sees for an unresolved write: the command and what the parser already knows."""
    return {
        "command": privacy.redact(command, limit=MAX_COMMAND),
        "is_untrusted": True,
        "cwd": cwd,
        "repo_root": top,
        "scratch_dirs": list(scratch),
        "resolved_targets": list(targets),
        "unresolved_parts": [privacy.redact(p, limit=MAX_COMMAND) for p in pending],
    }


def disambiguate_unresolved(
    state: Dict[str, Any],
    *,
    ask: Any = client.ask,
    timeout: float = 6.0,
    **ask_kwargs: Any,
) -> Tuple[bool, float]:
    """Ask System One whether an unresolved command writes source code. Returns (is_write, p)."""
    if not limits.admit(shadow=False)[0]:
        return True, 1.0
    try:
        reply = ask(state, {"is_write": UNRESOLVED_QUESTION}, timeout=timeout, **ask_kwargs)
        cost = (reply.get("usage") or {}).get("cost")  # same reading as waiting.finished
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
            limits.charge(float(cost))
        prob = float(reply["answers"]["is_write"]["noul"])
        return prob >= 0.5, round(prob, 3)
    except client.DecisionError:
        return True, 1.0  # Fail-closed: assume write under ambiguity or failure


RECIPE = (
    "Before editing existing code, look at it with CodeGraph: codegraph_explore(query=<symbol>, "
    "projectPath=<repo root>); if the root has no .codegraph/, run search_files in the repo, "
    "then retry."
)


@dataclass
class Verdict:
    allow: bool
    message: str = ""
    reason: str = "ok"  # ok | not_source | scratch | covered | uncovered | unresolved | cwd_gone | bad_input | error

    def as_hook(self) -> Optional[Dict[str, str]]:
        return None if self.allow else {"action": "block", "message": self.message}


ALLOW = Verdict(True)


def _is_source(path: str) -> bool:
    return (
        os.path.splitext(path)[1].lower() in SOURCE_SUFFIXES
        or os.path.basename(path) in SOURCE_NAMES
    )


def scratch_dirs() -> List[str]:
    return list(SCRATCH_DIRS) + [
        d for d in (setting("AEGIS_SCRATCH_DIRS", "") or "").split(os.pathsep) if d
    ]


def _scratch(path: str, dirs: Optional[Sequence[str]] = None) -> bool:
    """``path`` is under a scratch directory. With ``dirs`` (realpaths from the terminal host),
    ``path`` must be a realpath from there too; without, both are resolved on this machine."""
    if dirs is None:
        path, dirs = os.path.realpath(path), [os.path.realpath(d) for d in scratch_dirs()]
    return any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


def request(**fields: Any) -> Dict[str, Any]:
    """A ``probe`` request carrying what counts as source and as scratch."""
    return {
        "scratch": scratch_dirs(),
        "suffixes": sorted(SOURCE_SUFFIXES),
        "names": sorted(SOURCE_NAMES),
        **fields,
    }


def applies(tool: str, args: Any) -> bool:
    """False when ``check`` allows the call whatever it holds, so there is nothing to wait for."""
    if tool == "process_manage" and isinstance(args, dict):
        return args.get("action") in ("submit", "write")
    return tool in EDIT_TOOLS + ("terminal", "execute_code", "process_manage")


def check(
    tool: str,
    args: Any,
    session: str = "",
    turn: str = "",
    workspace: Optional[spaces.Lazy] = None,
    fork: bool = False,
) -> Verdict:
    """The verdict for one tool call. ``workspace`` defaults to this machine. ``fork``: the call
    comes from a detached fork, which also counts what it looked at itself."""
    try:
        if not applies(tool, args):
            return ALLOW
        if not isinstance(args, dict):
            return Verdict(False, "Aegis gates: invalid arguments; call blocked.", "bad_input")
        space = workspace or spaces.Lazy(spaces.LocalWorkspace)
        entries = evidence.seen(session, turn if fork else "")
        if tool in EDIT_TOOLS:
            return _check_edit(tool, args, entries, space)
        if tool == "execute_code":
            return _check_shell(
                {"command": args.get("code", "")},
                entries,
                space,
                session=session,
                turn=turn,
                parse=shell.parse_code,
            )
        if tool == "process_manage":
            args = {"command": args.get("data", "")}  # stdin of a shell is a shell command
        return _check_shell(args, entries, space, session=session, turn=turn)
    except spaces.ProbeError as exc:
        return Verdict(
            False,
            f"Aegis gates: could not inspect the files on the terminal host ({exc}); call blocked.",
            "error",
        )
    except Exception:
        return Verdict(False, "Aegis gates: the check failed; call blocked.", "error")


def _tree_message(tree: str, scratch: Sequence[str], space: Optional[spaces.Lazy]) -> str:
    # from "/": the path is absolute, and the session's folder may be gone or unknown
    if space is None or (
        space.get().inspect(request(cwd="/", repos=[tree])).get("repos") or {}
    ).get(tree):
        return f"{tree}: {RECIPE}"
    where = ", ".join(scratch) or "none (AEGIS_SCRATCH_DIRS is empty)"
    return (
        f"{tree}: folder outside any git repository; neither CodeGraph nor search_files can clear "
        f"removing it. Ask the user to delete it, or keep throwaway folders in a scratch folder: {where}."
    )


def _uncovered(
    facts: Dict[str, Any],
    files: Sequence[str],
    trees: Sequence[str],
    entries: set,
    space: Optional[spaces.Lazy] = None,
) -> Verdict:
    scratch = facts.get("scratch") or []
    for tree in trees:
        # a tree can hold whole repos below it: no exemption outside a repo
        if not _scratch(tree, scratch) and not evidence.covers(entries, "codegraph", tree):
            return Verdict(False, _tree_message(tree, scratch, space), "uncovered")
    blocked = [
        p
        for p in files
        if not _scratch(p, scratch)
        and _is_source(p)
        and not evidence.covers(entries, "codegraph", p)
    ]
    if not blocked:
        return ALLOW
    if space is None:
        return Verdict(False, f"{blocked[0]}: {RECIPE}", "uncovered")
    # asked only when about to block: outside a git repo neither CodeGraph nor a search can cover a file
    dirs = sorted({posixpath.dirname(p) for p in blocked})
    repos = space.get().inspect(request(cwd="/", repos=dirs)).get("repos") or {}
    for path in blocked:
        if repos.get(posixpath.dirname(path)):
            return Verdict(False, f"{path}: {RECIPE}", "uncovered")
    return ALLOW


def _check_edit(tool: str, args: dict, entries: set, space: spaces.Lazy) -> Verdict:
    paths = [args.get("path")]
    if tool == "patch" and args.get("patch"):
        # Hermes picks V4A from the body, not from mode, and reads its headers line by line
        for line in str(args["patch"]).split("\n"):
            op = re.match(r"\*\*\*\s*(Update|Add|Delete|Move)\s+File:\s*(.+)", line)
            if op:
                paths += op[2].split("->", 1) if op[1] == "Move" else [op[2]]
    paths = [p.strip() for p in paths if isinstance(p, str) and p.strip()]
    if any("\0" in p for p in paths):
        return Verdict(False, "Aegis gates: invalid path; call blocked.", "bad_input")
    if not paths:
        return ALLOW
    facts = space.get().inspect(request(paths=paths))
    if facts.get("cwd_gone") and not all(p.startswith(("/", "~/")) for p in paths):
        return Verdict(False, CWD_GONE, "cwd_gone")
    infos = [facts["paths"].get(p) or {} for p in paths]
    existing = [i["real"] for i in infos if i.get("exists") and not i.get("dir") and i.get("real")]
    return _uncovered(facts, existing, [], entries, space)


# a cwd that cannot be on disk: lets a command be parsed before the terminal is asked where it is
_SOMEWHERE = "/\0aegis-cwd"

CWD_GONE = (
    "Aegis gates: the working directory no longer exists, so a relative path, or any write in a "
    "command with cd, has no known target; call blocked. Retry with absolute paths, or in the "
    "terminal pass an existing absolute workdir."
)


def _targets(plan: shell.Plan) -> tuple:
    return plan.request(), plan.trees, plan.roots


# not a piece of a path (`my-cd/x`), nor a value (`x=cd`): `$x` may also be part of a target
_CD = re.compile(r"""(?<![\w./=-])(?<!=["'\\])(?:cd|pushd|popd)(?![\w./-])""")
MAX_CDS = 4  # each one doubles the readings
_CD_WORD = re.compile(r"(?<![\w./-])(?:cd|pushd|popd)(?![\w./-])")
_START = r"(?:^|[;&|(\n]|(?<!\S)(?:\{|!|if|then|elif|else|while|until|do)(?=\s))[ \t]*"
_PLAIN_CD = re.compile(_START + r"(?:cd|pushd|popd)(?![\w./-])")
# a variable, a glob, or a script read into this shell
_UNKNOWN_COMMAND = re.compile(
    _START + r"(?:[\"']?[$`]|[\w./-]+[*?]|(?:(?:builtin|command)\s+)?(?:source|\.)\s)"
)


def _hides_cd(plan: shell.Plan, command: str) -> bool:
    """A ``cd`` the parser may not follow: in ``eval``, a variable, after ``builtin``, quoted..."""
    plain = len(_PLAIN_CD.findall(command))
    return (
        plain != len(_CD.findall(command))
        or plain != len(_CD_WORD.findall(re.sub(r"[\\\"']", "", command)))
        or _UNKNOWN_COMMAND.search(command) is not None
        or any(
            run.tool in ("source", ".", "builtin", "eval", "trap", "alias")
            or re.search(r"[*?$`]|\[.", run.tool)
            # `-C` runs its text in this shell
            or run.tool in ("mapfile", "readarray")
            and any(re.match(r"-\w*C|.*[$`]", arg, re.S) for arg in run.args)
            for run in plan.runs
        )
    )


def _add_skipped_cds(plan: shell.Plan, command: str, cwd: str, parse: Any) -> None:
    """Add to ``plan`` what ``command`` writes when any of its ``cd`` fails or never runs."""
    found = list(_CD.finditer(command))
    if _hides_cd(plan, command) or not 0 < len(found) <= MAX_CDS:
        plan.unresolved = plan.blind = True
        return
    for skipped in range(1, 2 ** len(found)):
        text = command
        for i in reversed(range(len(found))):
            if skipped >> i & 1:
                text = text[: found[i].start()] + ":" + text[found[i].end() :]
        reading = parse(text, cwd)
        plan.merge(reading)
    # all were skipped and one is left: spelled so the search misses it (`c\d`)
    if reading.moves_cwd:
        plan.unresolved = plan.blind = True


def _session_folder_gone(space: spaces.Lazy) -> bool:
    try:
        folder = space.get().cwd
    except spaces.ProbeError:  # never recorded: an explicit workdir does not depend on it
        return False
    except FileNotFoundError:
        return True
    return bool(space.get().inspect(request(cwd=folder)).get("cwd_gone"))


# a command longer than this is read once, from the real folder: the first reading, which spares short
# commands that write nothing a trip to the terminal, would double a check that must end in time
_LONG_COMMAND = 8000


def _check_shell(
    args: dict,
    entries: set,
    space: Optional[spaces.Lazy] = None,
    session: str = "",
    turn: str = "",
    disambiguate: bool = False,
    ask: Any = client.ask,
    parse: Any = shell.parse,
) -> Verdict:
    space = space or spaces.Lazy(spaces.LocalWorkspace)
    command = args.get("command", "")
    if not isinstance(command, str):
        return ALLOW
    workdir = (
        args.get("workdir")
        if isinstance(args.get("workdir"), str) and args.get("workdir")
        else None
    )
    explicit = bool(workdir and (workdir == "~" or workdir.startswith(("/", "~/"))))
    once = not explicit and len(command) > _LONG_COMMAND
    draft = None if once else parse(command, workdir if explicit else _SOMEWHERE)
    if draft is not None and draft.empty():
        return ALLOW  # writes nothing: no need to ask the terminal anything
    cwd = (
        workdir if explicit else posixpath.normpath(posixpath.join(space.get().cwd, workdir or "."))
    )
    plan = draft if explicit else parse(command, cwd)
    if once and plan.empty():
        return ALLOW
    if explicit and (plan.moves_cwd or _hides_cd(plan, command)) and _session_folder_gone(space):
        _add_skipped_cds(plan, command, cwd, parse)
    folder = cwd if explicit else space.get().cwd  # a relative workdir may exist when this does not
    facts = space.get().inspect(request(cwd=folder, repos=[cwd, *plan.roots], **plan.request()))
    # Hermes runs the command in the nearest parent left, so a target that moves with the cwd is not the one checked
    # (a cd that fails or never runs leaves the rest of the command in that parent too)
    if (
        facts.get("cwd_gone")
        and not explicit
        and (
            plan.unresolved
            or plan.moves_cwd
            or _targets(plan) != _targets(draft or parse(command, _SOMEWHERE))
        )
    ):
        return Verdict(False, CWD_GONE, "cwd_gone")
    writes = shell.resolve(plan, facts)
    verdict = _uncovered(
        facts, [t for t in writes.targets if t in writes.existing], writes.trees, entries, space
    )
    if not verdict.allow or not writes.unresolved:
        return verdict
    # only deletes: an unknown `rm` file, redirect, ln or plain rsync target still goes through the rules below
    if (
        plan.blind
    ):  # the target may be any folder, a protected repo included: nothing here can clear it
        return Verdict(
            False,
            "A recursive delete (rm -r, mv, cp, find -delete or -exec, xargs, rsync --delete) "
            "whose target path could not be resolved (a variable, a command substitution, or a "
            "cd into an unknown folder), or a write in a command with too many cd while the session's "
            "folder is deleted. Retry with the literal absolute path and without cd.",
            "unresolved",
        )
    scratch = facts.get("scratch") or []
    for root in (
        plan.roots
    ):  # find/rsync --delete under a literal folder: only a repo the agent has not looked at blocks
        top = (facts.get("repos") or {}).get(root)
        if top and not _scratch(top, scratch) and not evidence.covers(entries, "codegraph", top):
            return Verdict(False, f"{root}: {RECIPE}", "uncovered")
    top = (facts.get("repos") or {}).get(cwd)
    if not top or evidence.covers(entries, "codegraph", top):
        return ALLOW  # outside a repo, or the agent's context still holds a look at this one
    if privacy.is_sensitive(command):  # redact misses a bare `PASSWORD=x`, so nothing is sent
        is_write, p = True, 1.0
    else:
        is_write, p = disambiguate_unresolved(
            unresolved_state(command, cwd, top, scratch, writes.targets, plan.pending), ask=ask
        )
    audit.write(
        "unresolved",
        {
            "cmd": privacy.redact(command, limit=120),
            "cwd": cwd,
            "s": session,
            "t": turn,
            "is_write": is_write,
            "p": p,
        },
    )
    if disambiguate and not is_write:
        return ALLOW
    return Verdict(
        False,
        "A write whose target could not be resolved, inside a git repository. Explore "
        "the repository with CodeGraph (or search_files) and retry, or write to a scratch "
        "folder (AEGIS_SCRATCH_DIRS) and copy with an explicit target.",
        "unresolved",
    )
