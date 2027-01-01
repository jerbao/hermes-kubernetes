from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import posixpath
import re
import shlex

try:
    from pathspec import GitIgnoreSpec
except ImportError:
    GitIgnoreSpec = None

try:
    from .project import agent_dirs
except ImportError:
    from project import agent_dirs

log = logging.getLogger(__name__)
TOOLS = {"read_file": "Read", "search_files": "Read", "write_file": "Edit", "patch": "Edit"}
SETTINGS = ("settings.json", "settings.local.json")


def _rule_names() -> list[str]:
    # skills/, plugins/ and environment.json steer the agent like settings do (the core reads <repo>/.nyra or .hermes)
    return [".claudeignore", ".mcp.json"] + [
        f"{d}/{n}"
        for d in agent_dirs()
        for n in ("settings.json", "settings.local.json", "skills/", "plugins/", "environment.json")
    ]


def _shell_match(name: str, pattern: str) -> bool:
    # bash globbing: per path segment, and a leading dot is never matched by a wildcard
    a, b = name.split("/"), pattern.split("/")
    if name.endswith("/"):
        # a directory entry is hit by a pattern inside it or by one that names it or an ancestor
        a = a[:-1]
        n = min(len(a), len(b))
        a, b = a[:n], b[:n]
    return len(a) == len(b) and all(
        fnmatch.fnmatchcase(x, y) and (not x.startswith(".") or y.startswith("."))
        for x, y in zip(a, b)
    )


def _rule_files():
    return GitIgnoreSpec.from_lines(["/" + n for n in _rule_names()]) if GitIgnoreSpec else None


_RULE = re.compile(r"^(Read|Edit|Bash)(?:\((.*)\))?$")
# same headers and leniency as tools/file_tools.py:150-151 and tools/patch_parser.py:54-57
_V4A = re.compile(
    r"^\s*\*\*\*\s*(?:(?:Update|Add|Delete)\s+File:\s*(?P<p>.+)|Move\s+File:\s*(?P<a>.+?)\s*->\s*(?P<b>.+))$",
    re.M,
)


def _spec(pattern: str):
    # Claude Code anchors: `//x` is an absolute path, `~/x` is under the terminal home, anything else is root-relative
    anchor = "abs" if pattern.startswith("//") else "home" if pattern.startswith("~/") else None
    if anchor:
        pattern = "/" + pattern[2:]
    elif pattern.startswith("~"):
        return None
    try:
        spec = GitIgnoreSpec.from_lines([pattern[2:] if pattern.startswith("./") else pattern])
    except Exception:
        log.warning("regula: skipping invalid permission pattern %r", pattern)
        return None
    spec.anchor = anchor
    return spec


_WRAP = {
    "time",
    "nohup",
    "command",
    "builtin",
    "noglob",
    "{",
    "}",
    "if",
    "then",
    "do",
    "else",
    "elif",
    "!",
}
_SHELLS = {"bash", "sh", "zsh", "dash"}
_GLUE = re.compile(r"[;&|()<>]+")
_PIECE = re.compile(r"""[\s'",=:@{}\[\]]+""")
_GLOB = re.compile(r"[*?]|\[[^\]]+\]")
_QUOTED = str.maketrans("*?[$", "\ue000\ue001\ue002\ue003")
_UNQUOTED = str.maketrans("\ue000\ue001\ue002\ue003", "*?[$")
_ESC = str.maketrans({"\ue000": "[*]", "\ue001": "[?]", "\ue002": "[[]", "\ue003": "$"})
_RO = {"cat", "head", "tail", "less", "more", "grep", "rg", "jq", "wc", "ls", "stat", "file"}
_RO |= {"diff", "cmp", "md5sum", "sha256sum"}
_GIT_RO = {"diff", "log", "show", "status", "blame"}
_MSG = {"-m", "--message"}
# only these git subcommands take a message after -m; in show/log/diff -m is a flag and the next word is a path
_GIT_MSG = {"commit", "tag", "merge", "notes", "stash"}


def _git_sub(w: list[str]) -> str | None:
    if not w or posixpath.basename(w[0]) != "git":
        return None
    i = 1
    while i < len(w) and w[i].startswith("-"):
        i += 2 if w[i] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
    return w[i] if i < len(w) else None


_DECL = {"export", "declare", "local", "readonly", "typeset"}
_VAR = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)


def _clamp(name: str) -> str:
    # same algorithm as hermes-agent tools/mcp_tool_schema.py:171-183 (mcp_prefixed_tool_name)
    name = re.sub(r"[^A-Za-z0-9_]", "_", name)
    if len(name) <= 64:
        return name
    return name[:55] + "_" + hashlib.sha256(name.encode()).hexdigest()[:8]


def _bash_re(pattern: str):
    # Claude Code wildcard: `*` is any text; a lone trailing ` *` (or `:*`) also matches the bare command
    if pattern.endswith(":*"):
        pattern = pattern[:-2] + " *"
    if pattern.endswith(" *") and pattern.count("*") == 1:
        return re.compile(re.escape(pattern[:-2]) + "(?: .*)?", re.S)
    return re.compile(".*".join(map(re.escape, pattern.split("*"))), re.S)


def _lex(command: str, ops: bool) -> list[str]:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n" if ops else False)
        if ops:
            lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        return list(lex)
    except ValueError:
        return command.split()


def _strip(w: list[str]) -> list[str]:
    # https://code.claude.com/docs/en/permissions (Bash > Wrappers): timeout/nice/stdbuf and flag-less xargs are stripped like time/nohup
    while w:
        h = w[0]
        if re.match(r"[A-Za-z_]\w*=", h) or h in _WRAP:
            w = w[1:]
        elif h == "timeout":
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1:]
            w = w[1:]
        elif h == "nice":
            w = w[1:]
            w = w[2:] if w[:1] == ["-n"] else w[1:] if w and re.fullmatch(r"-\d+", w[0]) else w
        elif h == "stdbuf":
            w = w[1:]
            while w and w[0].startswith("-"):
                w = w[1:]
        elif h == "xargs" and len(w) > 1 and not w[1].startswith("-"):
            w = w[1:]
        else:
            break
    return w


def _payload(w: list[str]) -> str | None:
    if w[0] == "eval":
        return " ".join(w[1:])
    if posixpath.basename(w[0]) in _SHELLS:
        for i, a in enumerate(w[1:-1], 1):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a):
                return w[i + 1]


def _mark(command: str) -> str:
    # quoted or escaped `*?[` (and `$` in single quotes) become private-use chars, so only live globs and variables survive the lexer
    out, q, esc = [], "", False
    for c in command:
        out.append(
            c if c == "$" and q == '"' and not esc else c.translate(_QUOTED) if esc or q else c
        )
        if esc:
            esc = False
        elif c == "\\" and q != "'":
            esc = True
        elif q:
            q = "" if c == q else q
        elif c in "'\"":
            q = c
    return "".join(out)


def _dollar(command: str) -> list[str]:
    out, q, i = [], "", 0
    while i < len(command):
        c = command[i]
        if c == "\\" and q != "'":
            i += 2
            continue
        if q == "'":
            q = "" if c == "'" else q
        elif c == "$" and command[i + 1 : i + 2] == "(":
            d, j = 1, i + 2
            while j < len(command) and d:
                d += (command[j] == "(") - (command[j] == ")")
                j += 1
            out.append(command[i + 2 : j - 1 if d == 0 else j])
            i = j
            continue
        elif q == '"' and c == '"':
            q = ""
        elif not q and c in "'\"":
            q = c
        i += 1
    return out


def _cd(st: dict, arg: str) -> None:
    arg = arg.translate(_UNQUOTED)
    if arg == "~" or arg.startswith("~/"):
        arg = st["home"] + arg[1:] if st["home"] else ""
    if not arg or arg[0] in "~-" or "$" in arg or "`" in arg or _GLOB.search(arg):
        st["lost"] = True
    elif posixpath.isabs(arg):
        st["wd"], st["lost"] = posixpath.normpath(arg), False
    elif not st["lost"]:
        st["wd"] = posixpath.normpath(posixpath.join(st["wd"] or st["root"], arg))


def _pieces(tok: str, st: dict, arg: bool) -> list[tuple]:
    # (piece, wd, unresolvable: relative arg after an untrackable cd, glob pattern)
    out = []
    for g in _GLUE.split(re.sub(r"^\d+(?=[<>])", "", tok.replace("\0", ""))):
        if _GLOB.search(g):
            out.append((g.translate(_ESC), st["wd"], False, True))
        for x in dict.fromkeys([g, *_PIECE.split(g)]):
            if x:
                out.append((x.translate(_UNQUOTED), st["wd"], x == g and arg and st["lost"], False))
    return out


def _scan(command: str, depth: int = 0, st: dict | None = None) -> tuple[list[str], list[tuple]]:
    # shortcut: no escaped backticks, no timeout/stdbuf options with separate values, `cd` tracked within one line only, recursive readers without file names (`grep -r`, `find -exec cat {}`) and paths built at run time in code or scripts are not caught, nesting capped at 3; upgrade: a real shell parser
    st = st or {"wd": None, "lost": False, "vars": {}, "home": None, "root": "/"}
    sub = lambda s: _VAR.sub(lambda v: st["vars"].get(v[1] or v[2], v[0]), s)
    child = lambda: dict(st, vars=dict(st["vars"]))
    subs, pieces, cur, up = [], [], [], []
    for body in (re.findall(r"`([^`]*)`", command) + _dollar(command)) if depth < 3 else ():
        s, k = _scan(body, depth + 1, child())
        subs += s
        pieces += k
    for t in _lex(_mark(command), True) + [";"]:
        if not t or t.strip(";&|()\n"):
            cur.append(t)
            continue
        k = 0
        while k < len(cur) and (cur[k] in _DECL or _ASSIGN.fullmatch(cur[k])):
            if m := _ASSIGN.fullmatch(cur[k]):
                st["vars"][m[1]] = sub(m[2])
            k += 1
        cur = [sub(x) for x in cur]
        w = _strip(cur)
        for i, x in enumerate(cur):
            # a git commit message or a curl/wget web URL only names a path; reading it as one blocks ordinary commits
            if (
                i
                and cur[i - 1] in _MSG
                and _git_sub(w) in _GIT_MSG
                or x.startswith("--message=")
                and _git_sub(w) in _GIT_MSG
                or w
                and posixpath.basename(w[0]) in ("curl", "wget")
                and re.match(r"https?://", x)
            ):
                continue
            pieces += _pieces(x, st, i > len(cur) - len(w) and not x.startswith("-"))
        if w:
            subs.append(" ".join(w))
            if "ran" in st:
                st["ran"].append((subs[-1], st["wd"]))
            if depth < 3 and (p := _payload(w)):
                s, k = _scan(p, depth + 1, child())
                subs += s
                pieces += k
            if w[0] in ("cd", "pushd"):
                a = [x for x in w[1:] if x == "-" or not x.startswith("-")]
                _cd(st, a[0] if a else "~")
        for c in t if "ran" in st else "":
            # a `cd` inside `( )` ends with it
            if c == "(":
                up.append((st["wd"], st["lost"]))
            elif c == ")" and up:
                st["wd"], st["lost"] = up.pop()
        cur = []
    return subs, pieces


def _v4a_paths(text: str) -> list[str]:
    return [p.strip() for m in _V4A.finditer(text) for p in m.group("p", "a", "b") if p]


class _Tilde(Exception):
    pass


class Rules:
    def __init__(self, deny: list[str], ask: list[str], root: str):
        self.root = root
        self.broken = ""  # why a settings file could not be read: its rules are unknown
        self.deny = self._compile(deny)
        self.ask = self._compile(ask)
        self.homed = any(getattr(s, "anchor", None) == "home" for _, _, s in self.deny + self.ask)

    @staticmethod
    def _compile(rules: list[str]):
        out = []
        for rule in rules:
            if (
                rule.startswith("mcp__") and "(" not in rule
            ):  # https://code.claude.com/docs/en/permissions (MCP)
                pat = re.escape(rule.strip()).replace(r"\*", ".*")
                bare = "*" not in rule and rule.count("__") == 1
                out.append(
                    (rule.strip(), "Mcp", re.compile(pat + ("(__.*)?" if bare else ""), re.S))
                )
                continue
            m = _RULE.match(rule.strip())
            if not m:
                continue
            if m.group(1) == "Bash":
                arg = (m.group(2) or "*").strip()
                if arg and not arg.startswith("command:"):
                    out.append((rule.strip(), "Bash", _bash_re(arg)))
                continue
            spec = _spec(m.group(2)) if m.group(2) else None
            if m.group(2) is None or spec:
                out.append((rule.strip(), m.group(1), spec))
        return out

    @classmethod
    def from_project(cls, project) -> "Rules":
        if GitIgnoreSpec is None:
            log.warning("regula: pathspec is not installed; permission rules are disabled")
            return cls([], [], project.root)
        deny, ask, broken = [], [], ""
        for name, text in project.files.items():
            if posixpath.basename(name) in SETTINGS:
                try:
                    data = json.loads(text.lstrip("\ufeff").strip() or "{}")
                except ValueError as exc:
                    broken = broken or f"{name} is not valid JSON or is too long: {exc}"
                    continue
                if not isinstance(data, dict):
                    broken = broken or f"{name} is not a JSON object"
                    continue
                perms = data.get("permissions")
                if not isinstance(perms, dict):
                    continue
                for key, rules in (("deny", deny), ("ask", ask)):
                    found = perms.get(key)
                    if isinstance(found, list):
                        rules += [r for r in found if isinstance(r, str)]
        lines = [
            x.strip()
            for x in project.files.get(".claudeignore", "").splitlines()
            if x.strip() and not x.lstrip().startswith("#")
        ]
        rules = cls(deny, ask, project.root)
        rules.broken = broken
        # one spec over the whole file so `!` lines re-include what earlier lines excluded, as in gitignore
        valid = [x for x in lines if _spec(x) is not None]
        if valid:
            spec = GitIgnoreSpec.from_lines(valid)
            spec.anchor = None
            rules.deny += [
                ("Read(.claudeignore)", "Read", spec),
                ("Edit(.claudeignore)", "Edit", spec),
            ]
        return rules

    def for_workdir(self, workdir: object, command: object = "") -> "Rules":
        """These rules for a call that names its own folder: outside this repository a `Bash` one holds
        only for what the command runs after a `cd` into it, the file ones always do."""
        if not isinstance(workdir, str) or not posixpath.isabs(workdir):
            return self
        top = self.root.rstrip("/") + "/"
        # normpath keeps a double slash at the start
        inside = lambda at: ("/" + posixpath.normpath(at).lstrip("/") + "/").startswith(top)
        if inside(workdir):
            return self
        # shortcut: a `cd` through `~`, an unknown variable, a link, a glob, `-`, `popd` or `eval` is not followed, one in a pipe, `&`, after `false &&`, in an uncalled function or a heredoc counts as run, and a `)` that closes no subshell or a quoted substitution is misplaced; upgrade: a real shell parser
        ran = []
        st = {"wd": workdir, "lost": False, "vars": {}, "home": None, "root": self.root, "ran": ran}
        if isinstance(command, str):
            _scan(command, 0, st)
        here = [c for c, at in ran if inside(at)]
        holds = lambda r: r[1] != "Bash" or any(r[2].fullmatch(c) for c in here)
        rules = Rules([], [], self.root)
        rules.broken, rules.homed = self.broken, self.homed
        rules.deny = [r for r in self.deny if holds(r)]
        rules.ask = [r for r in self.ask if holds(r)]
        return rules

    def _full(self, path: str, cwd: str | None, home: str | None) -> str:
        if path.startswith("~") and (self.deny or self.ask):
            # the terminal's home, never the pod's; ~user is not expandable, so it is unresolvable
            if home is None or path != "~" and not path.startswith("~/"):
                raise _Tilde(f"cannot resolve {path!r}")
            path = home + path[1:]
        return posixpath.normpath(
            path if posixpath.isabs(path) else posixpath.join(cwd or self.root, path)
        )

    def _fulls(self, path: str, cwd: str | None, home: str | None = None) -> list[str]:
        full = self._full(path, cwd, home)
        try:
            return list(dict.fromkeys([full, os.path.realpath(full)]))
        except (ValueError, OSError):
            return [full]

    def _rels(self, path: str, cwd: str | None, home: str | None = None) -> list[str]:
        full = self._full(path, cwd, home)
        pairs = [(full, self.root)]
        try:
            pairs.append((os.path.realpath(full), os.path.realpath(self.root)))
        except (ValueError, OSError):
            pass
        out = []
        for p, root in pairs:
            rel = posixpath.relpath(p, root)
            if rel != ".." and not rel.startswith("../") and rel not in out:
                out.append(rel)
        return out

    @staticmethod
    def _match(rules, kinds: tuple, rels: list[str], fulls=(), home=None):
        for rule, k, spec in rules:
            if k not in kinds:
                continue
            if spec is None:
                if rels:
                    return rule
                continue
            anchor = spec.anchor
            if anchor == "abs":
                cands = [f.lstrip("/") for f in fulls]
            elif anchor == "home":
                cands = [posixpath.relpath(f, home) for f in fulls] if home else []
                cands = [c for c in cands if c != ".." and not c.startswith("../")]
            else:
                cands = rels
            if any(spec.match_file(r) or spec.match_file(r + "/") for r in cands):
                return rule

    def _paths(self, pieces, cmd: str, home, expand):
        # returns (verdict, rule-file hit) for the path pieces of a command or code
        deny = [d for d in self.deny if d[1] != "Bash" and d[2] is not None]
        ruled = False
        unresolved = None  # held back so a deny on a later piece still wins
        rule_files = _rule_files()  # compiled once: a long command has thousands of pieces
        for piece, wd, lost, glob in pieces:
            try:
                if lost and deny and not posixpath.isabs(piece) and not piece.startswith("~"):
                    unresolved = unresolved or (
                        "block",
                        f"regula: cannot resolve {piece!r} after an untrackable cd: {cmd}",
                    )
                    continue
                found = [piece]
                if glob and not deny:
                    # without a deny the glob is not expanded, so match the pattern against the rule files instead
                    ruled = ruled or any(
                        _shell_match(f, r)
                        for r in self._rels(piece, wd, home)
                        for f in _rule_names()
                    )
                    continue
                if glob and deny:
                    if expand is None:
                        raise _Tilde(f"cannot expand glob {piece!r}")
                    found = expand(
                        home + piece[1:] if home and piece.startswith("~/") else piece,
                        wd or self.root,
                    )
                for p in found:
                    rels = self._rels(p, wd, home)
                    if rule := self._match(
                        deny, ("Read", "Edit"), rels, self._fulls(p, wd, home), home
                    ):
                        return ("block", f"Blocked by project rule {rule}: {p}"), ruled
                    ruled = ruled or bool(
                        rule_files and any(rule_files.match_file(x) for x in rels)
                    )
            except _Tilde as e:
                unresolved = unresolved or ("block", f"regula: {e}: {cmd}")
            except Exception as e:
                if glob:
                    failed = f"regula: glob expansion failed ({e}): {cmd}"
                    unresolved = unresolved or ("block", failed)
        return unresolved, ruled

    def _terminal(self, args: dict, cwd: str | None, home: str | None = None, expand=None):
        cmd = args.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            return None
        wd = args.get("workdir")
        wd = wd if isinstance(wd, str) and posixpath.isabs(wd) else cwd
        subs, pieces = _scan(
            cmd,
            0,
            {"wd": wd or self.root, "lost": False, "vars": {}, "home": home, "root": self.root},
        )
        hit = lambda rules: next(
            (r for r, k, rx in rules if k == "Bash" and any(rx.fullmatch(c) for c in subs)), None
        )
        if rule := hit(self.deny):
            return "block", f"Blocked by project rule {rule}: {cmd}"
        verdict, ruled = self._paths(pieces, cmd, home, expand)
        if verdict:
            return verdict
        if ruled and not self._readonly(subs):
            return (
                "approve",
                "regula:Edit(rule files: this command may change project permissions)",
            )
        if rule := hit(self.ask):
            return "approve", f"regula:{rule}"
        return None

    @staticmethod
    def _readonly(subs: list[str]) -> bool:
        words = [s.split() for s in subs]
        # git log/diff --output=FILE write a file, so they are not read-only
        return not any(
            ">" in s or "tee" in w or any(x.startswith("--output") for x in w)
            for s, w in zip(subs, words)
        ) and all(
            w and (posixpath.basename(w[0]) in _RO or w[0] == "git" and w[1:2] and w[1] in _GIT_RO)
            for w in words
        )

    def _code(self, code: str, cwd: str | None, home: str | None):
        lits = [m[2] for m in re.finditer(r"""(["'])((?:\\.|(?!\1).)*)\1""", code, re.S)]
        pieces = [
            (x, cwd, False, False)
            for lit in lits
            for x in dict.fromkeys([lit, *_PIECE.split(lit)])
            if x
        ]
        verdict, ruled = self._paths(pieces, "execute_code", home, None)
        if verdict or not ruled:
            return verdict
        return "approve", "regula:Edit(rule files: this code may change project permissions)"

    def decide(
        self, tool: str, args: dict, cwd: str | None = None, home: str | None = None, expand=None
    ) -> tuple[str, str] | None:
        try:
            return self._decide(tool, args, cwd, home, expand)
        except Exception as e:
            return "block", f"regula: could not evaluate permissions: {e}"

    def _decide(self, tool: str, args: dict, cwd: str | None, home: str | None = None, expand=None):
        if tool == "terminal":
            return self._terminal(args or {}, cwd, home, expand)
        if tool == "process_manage":
            a = args or {}
            data = a.get("data")
            if a.get("action") in ("write", "submit") and isinstance(data, str):
                return self._terminal({"command": data}, cwd, home, expand)
            return None
        if tool == "execute_code":
            code = (args or {}).get("code")
            return self._code(code, cwd, home) if isinstance(code, str) else None
        if tool.startswith("mcp__"):
            for hits, verb in ((self.deny, "block"), (self.ask, "approve")):
                if rule := next(
                    (
                        r
                        for r, k, rx in hits
                        if k == "Mcp"
                        and (
                            rx.fullmatch(tool)
                            or "*" not in r
                            and r.count("__") > 1
                            and _clamp(r) == tool
                        )
                    ),
                    None,
                ):
                    return (
                        verb,
                        f"Blocked by project rule {rule}: {tool}"
                        if verb == "block"
                        else f"regula:{rule}",
                    )
            return None
        kind = TOOLS.get(tool)
        args = args or {}
        if not kind:
            return None
        paths = [args.get("path")]
        if tool == "search_files" and not (isinstance(paths[0], str) and paths[0].strip()):
            paths = ["."]
        if tool == "patch" and isinstance(args.get("patch"), str):
            paths += _v4a_paths(args["patch"])
        given = [p for p in paths if isinstance(p, str) and p.strip()]
        rels, fulls, lost = [], [], None
        for p in given:
            try:
                rels.append(self._rels(p, cwd, home))
                fulls.append(self._fulls(p, cwd, home))
            except _Tilde as e:
                lost = lost or e  # held back so a deny on another file still wins
        kinds = ("Read", "Edit") if kind == "Edit" else ("Read",)
        for r, f in zip(rels, fulls):
            if rule := self._match(self.deny, kinds, r, f, home):
                return "block", f"Blocked by project rule {rule}: {r[0] if r else f[0]}"
        if lost:
            raise lost
        for r, f in zip(rels, fulls):
            if rule := self._match(self.ask, (kind,), r, f, home):
                return "approve", f"regula:{rule}"
        if (
            kind == "Edit"
            and (spec := _rule_files())
            and any(spec.match_file(x) for r in rels for x in r)
        ):
            return "approve", "regula:Edit(rule files: this edit changes project permissions)"
        return None
