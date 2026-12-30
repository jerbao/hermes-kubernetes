"""What a shell command would write, and whether we can tell.

``parse`` reads the command line only, never the disk: the paths a command writes whether they
exist or not (redirects, ``tee``, ``sed -i``, inline scripts), the arguments a tool rewrites if
they exist (formatters, ``rm``, editors), and copy destinations. It follows ``cd`` and subshells.
``unresolved`` means some write goes somewhere we could not work out; a gate must treat it as
risky, never as safe.

``resolve`` turns that plan into real paths with facts from ``probe``, gathered on the machine
where the command runs. ``scan`` does both against the local disk.
"""

from __future__ import annotations

import functools
import itertools
import posixpath
import re
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

MAX_DEPTH = 3
_BODY_BUDGET = 20_000  # body Runs a parse copies into callers before it stops following calls
_PATH_MAX = 4096  # Linux PATH_MAX: a longer cwd cannot exist


# -- tokens ---------------------------------------------------------------------------------


class Tok(NamedTuple):
    text: str
    op: bool = False


class Run(NamedTuple):
    """One simple command that runs: where, which tool (wrappers skipped), its arguments, and the words
    as typed after leading assignments and keywords (``bun run test`` names its check only as typed)."""

    cwd: Optional[str]
    tool: str
    args: List[str]
    line: List[str]


_OPERATORS = sorted(
    (
        "&>>",
        "<<<",
        "<<-",
        ">>",
        ">|",
        "&>",
        "<<",
        "<>",
        ">&",
        "<&",
        "&&",
        "||",
        "|&",
        ";;",
        ">",
        "<",
        "|",
        "&",
        ";",
        "(",
        ")",
        "\n",
    ),
    key=len,
    reverse=True,
)
_OP_CHARS = set(";&|()<>\n")
_SEPARATORS = {";", ";;", "&&", "||", "|", "|&", "&", "\n", "(", ")"}
_OUT = {">", ">>", ">|", "&>", "&>>", "<>"}
_ANSI = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
}


def _balanced(text: str, i: int, open_: str, close: str) -> int:
    """Index just past the ``close`` matching the ``open_`` at ``text[i]``; quotes are skipped."""
    depth, quote = 0, ""
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 1
            elif ch == quote:
                quote = ""
        elif ch == "\\":
            i += 1
        elif ch in "'\"":
            quote = ch
        elif ch == open_:
            depth += 1
        elif ch == close:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unbalanced " + open_)


def tokenize(command: str, extglob: bool = False) -> Tuple[List[Tok], List[str]]:
    """Shell words and operators, plus the text of every ``$(...)``, backquote and ``<(...)``.

    Quotes are removed from words, and an operator inside quotes stays a word: ``echo '>' a``
    writes nothing. With ``extglob``, ``!(a)`` in an argument is a pattern, read as ``*``.
    Raises ValueError on unbalanced quoting.
    """
    toks: List[Tok] = []
    subs: List[str] = []
    room = _MAX_BRACES
    named = False  # the command being read already has its name: what follows are arguments
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if ch in " \t\r":
            i += 1
            continue
        if ch == "\\" and command.startswith("\\\n", i):
            i += 2
            continue
        if ch == "#":
            while i < n and command[i] != "\n":
                i += 1
            continue
        if ch in "<>" and command.startswith("(", i + 1):  # process substitution
            end = _balanced(command, i + 1, "(", ")")
            subs.append(command[i + 2 : end - 1])
            toks.append(Tok(command[i:end]))
            i = end
            continue
        if command.startswith("((", i) and (
            not toks or (toks[-1].op and toks[-1].text in _SEPARATORS)
        ):
            end = command.find("))", i)  # arithmetic, not two subshells
            if end < 0:
                raise ValueError("unbalanced ((")
            toks.append(Tok(command[i : end + 2]))
            i = end + 2
            continue
        fd = re.match(r"\d+(?=[<>])", command[i:])
        if fd:  # 2> 2>> 2>&1: the fd is not a word
            i += fd.end()
            ch = command[i]
        if ch in _OP_CHARS:
            op = next(o for o in _OPERATORS if command.startswith(o, i))
            toks.append(Tok(op, True))
            i += len(op)
            named = named and op not in _SEPARATORS
            continue
        last = toks[-1] if toks else None
        operand = last is not None and last.op and last.text not in _SEPARATORS
        word, i = _word(command, i, subs, extglob, operand or named)
        if not named and not operand:
            text = word.replace("\0", "")
            if _ASSIGN.fullmatch(text):  # the shell expands no braces in an assignment
                word = text
            elif text not in _KEYWORDS and text not in ("time", "-p", "coproc"):
                named = True
        if "\0" in word:
            words = _braces(word, room)
            room -= len(words) - 1
            toks += map(Tok, words)
        else:
            toks.append(Tok(word))
    return toks, subs


_BRACE = re.compile(r"\0([{,}])")
_EXTGLOB = re.compile(r"[?*+@!]\(")
_RANGE = re.compile(r"(?:-?\d+\.\.-?\d+|[A-Za-z]\.\.[A-Za-z])(?:\.\.-?\d+)?")
_COUNT = re.compile(r"([0-9]{1,6})\.\.([0-9]{1,6})")
_ESCAPE = re.compile(
    r"\\(?:x([0-9a-fA-F]{1,2})|([0-7]{1,3})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})"
    r"|x\{[0-9a-fA-F]*\}?|c(?:\\[\s\S]|[^']))"  # these two stay unknown
)
_MAX_BRACES = 1024  # words the braces of one command may add
_MAX_GROUPS = 64  # `{` in one word


def _braces(word: str, room: int = _MAX_BRACES) -> List[str]:
    """The words an unquoted ``{a,b}`` (marked by ``_word``) expands to, the last one last as in the
    shell. A short range of numbers gives its words, any other reads as ``*``; past a limit, the
    word reads as a variable nobody knows."""
    if word.count("\0{") > _MAX_GROUPS:
        return ["${}"]
    out: List[str] = []
    todo = [word]
    while todo:
        word = todo.pop()
        start = word.find("\0{")
        if start < 0:
            out.append(word.replace("\0", ""))
            continue
        # the outermost group first, as the shell does
        opened: List[int] = []
        cuts, end = [start], None
        for mark in _BRACE.finditer(word, start):
            if mark[1] == "{":
                opened.append(mark.start())
            elif mark[1] == "}":
                opened.pop()
                if not opened:
                    end = mark.start()
                    break
            elif len(opened) == 1:
                cuts.append(mark.start())
        if end is None:  # never closed: each is a plain `{`
            for at in reversed(opened):
                word = word[:at] + word[at + 1 :]
            todo.append(word)
            continue
        choices = [word[a + 2 : b] for a, b in zip(cuts, cuts[1:] + [end])]
        if len(choices) == 1:
            rest = word[end + 2 :]
            count = _COUNT.fullmatch(choices[0])
            first, last = (int(count[1]), int(count[2])) if count else (0, room)
            if count and len(out) + len(todo) + abs(last - first) < min(room, 100):
                step = 1 if last >= first else -1
                padded = any(len(x) > 1 and x[0] == "0" for x in count.groups())
                width = max(map(len, count.groups())) if padded else 0
                choices = [str(x).zfill(width) for x in range(first, last + step, step)]
            elif _RANGE.fullmatch(choices[0]):
                choices = ["*"]
            elif "\0," in rest and "\0}" in rest:  # `{a},b}`: the shell may close it further on
                choices = ["${}"]
            else:
                choices = ["{" + choices[0] + "}"]
        elif len(out) + len(todo) + len(choices) > room:
            choices = ["${}"]
        todo += [word[:start] + c + word[end + 2 :] for c in reversed(choices)]
    return [w for w in out if w] or out[:1]


def _word(
    command: str, i: int, subs: List[str], extglob: bool = False, argument: bool = False
) -> Tuple[str, int]:
    """The word at ``i`` and the index after it; an unquoted ``{``, ``,`` or ``}`` follows a NUL."""
    out: List[str] = []
    n = len(command)
    while i < n:
        ch = command[i]
        if extglob and (out or argument) and _EXTGLOB.match(command, i):
            i = _balanced(command, i + 1, "(", ")")
            out.append("*")
            continue
        if ch in " \t\r" or ch in _OP_CHARS:
            break
        if ch in "{,}":
            out.append("\0" + ch)
            i += 1
            continue
        if ch == "\\":
            if command.startswith("\\\n", i):
                i += 2
                continue
            out.append(command[i + 1 : i + 2])
            i += 2
        elif ch == "'":
            end = command.find("'", i + 1)
            if end < 0:
                raise ValueError("unbalanced '")
            out.append(command[i + 1 : end])
            i = end + 1
        elif command.startswith("$'", i):
            j = i + 2
            while j < n and command[j] != "'":
                code = _ESCAPE.match(command, j)
                if code:
                    digits = code[1] or code[3] or code[4] or "0"
                    value = int(code[2], 8) if code[2] else int(digits, 16)
                    # a NUL cuts the word short, and a byte may be a piece of a character
                    known = 0 < value < (0xD800 if code[3] or code[4] else 0x80)
                    out.append(chr(value) if known else "${}")
                    j = code.end()
                elif command[j] == "\\" and j + 1 < n:
                    out.append(_ANSI.get(command[j + 1], command[j + 1]))
                    j += 2
                else:
                    out.append(command[j])
                    j += 1
            if j >= n:
                raise ValueError("unbalanced $'")
            i = j + 1
        elif ch == '"':
            j = i + 1
            while j < n and command[j] != '"':
                if command[j] == "\\" and j + 1 < n and command[j + 1] in '"\\$`\n':
                    out.append("" if command[j + 1] == "\n" else command[j + 1])
                    j += 2
                elif command.startswith("$(", j):
                    end = _balanced(command, j + 1, "(", ")")
                    subs.append(command[j + 2 : end - 1])
                    out.append(command[j:end])
                    j = end
                elif command[j] == "`":
                    end = command.find("`", j + 1)
                    if end < 0:
                        raise ValueError("unbalanced `")
                    subs.append(command[j + 1 : end])
                    out.append(command[j : end + 1])
                    j = end + 1
                else:
                    out.append(command[j])
                    j += 1
            if j >= n:
                raise ValueError('unbalanced "')
            i = j + 1
        elif command.startswith("$(", i):
            end = _balanced(command, i + 1, "(", ")")
            subs.append(command[i + 2 : end - 1])
            out.append(command[i:end])
            i = end
        elif command.startswith("${", i):
            end = command.find("}", i)
            if end < 0:
                raise ValueError("unbalanced ${")
            out.append(command[i : end + 1])
            i = end + 1
        elif ch == "`":
            end = command.find("`", i + 1)
            if end < 0:
                raise ValueError("unbalanced `")
            subs.append(command[i + 1 : end])
            out.append(command[i : end + 1])
            i = end + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), i


# -- the plan -------------------------------------------------------------------------------


@dataclass
class Args:
    """Arguments a tool rewrites if they exist (each may be a file or a directory)."""

    paths: List[str]
    recursive: bool = True  # a directory means every file under it
    required: bool = True  # none of them exists: the tool's target is unknown


class _Unique(list):
    """A list without repeats: ``add`` does not search it, so a long command stays linear."""

    _known: Optional[Set[str]] = None

    def add(self, *items: str) -> None:
        if not items:
            return
        if self._known is None or len(self._known) != len(self):  # new, or changed by other means
            self._known = set(self)
        for item in items:
            if item not in self._known:
                self._known.add(item)
                self.append(item)


@dataclass
class Plan:
    files: _Unique = field(default_factory=_Unique)  # written, existing or not
    args: List[Args] = field(default_factory=list)
    copies: List[Tuple[str, List[str]]] = field(default_factory=list)  # (destination, sources)
    trees: _Unique = field(default_factory=_Unique)  # destinations that receive a whole tree
    unresolved: bool = False
    pending: _Unique = field(default_factory=_Unique)  # the pieces that made it unresolved
    blind: bool = False  # a recursive delete whose target path is unknown: it may land anywhere
    runs: List[Run] = field(default_factory=list)  # every command it runs, cd followed
    moves_cwd: bool = False  # it holds a cd, pushd or popd, which may fail or never run
    roots: _Unique = field(default_factory=_Unique)  # literal folders a find/rsync deletes under
    lost_tree: bool = False  # a whole tree goes to a folder only the shell knows

    def __post_init__(self) -> None:
        for name in ("files", "trees", "pending", "roots"):
            if not isinstance(getattr(self, name), _Unique):
                setattr(self, name, _Unique(getattr(self, name)))

    def empty(self) -> bool:
        return not (
            self.files
            or self.args
            or self.copies
            or self.trees
            or self.unresolved
            or self.lost_tree
        )

    def tree(self, raw: str, cwd: Optional[str]) -> None:
        path = _path(raw, cwd)
        if path is None:
            self.lost_tree = True
        else:
            self.trees.add(path)

    def file(self, raw: str, cwd: Optional[str]) -> None:
        path = _path(raw, cwd)
        if path is None:
            self.unresolved = True
        elif path != "/dev/null":  # keeps nothing: `ls 2>/dev/null` only reads
            self.files.add(path)

    def tool(
        self, raws: List[str], cwd: Optional[str], recursive: bool = True, required: bool = True
    ) -> None:
        paths = []
        for raw in raws:
            path = _path(raw, cwd)
            if path is None:
                self.unresolved = True
            else:
                paths.append(path)
        if paths:
            self.args.append(Args(paths, recursive, required))
        elif required:
            self.unresolved = True

    def delete_root(self, raw: str, cwd: Optional[str]) -> None:
        path = _path(raw, cwd)
        if path is not None:
            self.roots.add(path)
        self.unresolved = True  # what it deletes below is only known when it runs

    def copy(self, dest: str, sources: List[str], cwd: Optional[str]) -> None:
        path = _path(dest, cwd)
        if path is None or _glob(path):
            self.unresolved = True
        else:
            self.copies.append((path, sources))

    def merge(self, other: "Plan") -> None:
        self.files.add(*other.files)
        self.args += other.args
        self.copies += other.copies
        self.trees.add(*other.trees)
        self.unresolved = self.unresolved or other.unresolved
        self.blind = self.blind or other.blind
        self.moves_cwd = self.moves_cwd or other.moves_cwd
        self.lost_tree = self.lost_tree or other.lost_tree
        self.roots.add(*other.roots)
        self.pending.add(*other.pending)
        self.runs += other.runs

    def request(self) -> Dict[str, List[str]]:
        """The ``probe`` request whose answer ``resolve`` needs."""
        wanted = list(self.files)
        for group in self.args:
            wanted += group.paths
        for dest, sources in self.copies:
            wanted.append(dest)
            wanted += [posixpath.join(dest, posixpath.basename(s.rstrip("/"))) for s in sources]
        paths, globs = [], []
        for path in dict.fromkeys(wanted):
            (globs if _glob(path) else paths).append(path)
        return {"paths": paths, "globs": globs}


def _glob(path: str) -> bool:
    return any(ch in path for ch in "*?[")


def _path(raw: str, cwd: Optional[str]) -> Optional[str]:
    """Absolute (or ``~/``) path, or None when it depends on something only the shell knows."""
    path = raw
    for home in ("${HOME}", "$HOME"):
        if path == home or path.startswith(home + "/"):
            path = "~" + path[len(home) :]
    if (
        not path
        or "$" in path
        or "`" in path
        or (path.startswith("~") and not (path == "~" or path.startswith("~/")))
    ):
        return None
    if not path.startswith("~") and not posixpath.isabs(path):
        if cwd is None:
            return None
        path = posixpath.join(cwd, path)
    norm = posixpath.normpath(path)
    # ``~/..`` leaves the home, which only the terminal knows: normpath would drop the ``~``
    return path if path.startswith("~") and norm != "~" and not norm.startswith("~/") else norm


def _blind(raw: str, cwd: Optional[str]) -> bool:
    """``raw`` is a path nobody can place: it may land anywhere, a protected repo included."""
    return _path(raw, cwd) is None


def _recursive(args: List[str]) -> bool:
    return any(
        a in ("-r", "-R", "--recursive")
        or (a[:1] == "-" and a[:2] != "--" and ("r" in a or "R" in a))
        for a in args
    )


# -- commands -------------------------------------------------------------------------------

_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "ash", "fish"}
_INTERPRETERS = re.compile(
    r"^(?:python[0-9.]*|pypy3?|perl|ruby|node|nodejs|deno|bun|php|lua[0-9.]*|Rscript|go|"
    r"julia|dart|elixir|groovy|kotlinc?|scala|ghci?|runghc|swift|jshell|rust-script)$"
)
# options that take a value, per wrapper: `sudo -u nyra tee f` must skip both words
_WRAPPERS: Dict[str, Set[str]] = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U"},
    "doas": {"-u", "-C"},
    "env": {"-u", "-C", "-S", "--unset", "--chdir"},
    "nice": {"-n"},
    "nohup": set(),
    "time": set(),
    "command": set(),
    "exec": {"-a"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "xargs": {
        "-I",
        "-n",
        "-P",
        "-d",
        "-L",
        "-s",
        "-E",
        "-a",
        "--max-args",
        "--max-procs",
        "--delimiter",
        "--arg-file",
    },
    "stdbuf": {"-i", "-o", "-e"},
    "ionice": {"-c", "-n", "-p"},
    "chronic": set(),
    "caffeinate": set(),
    "npx": {"-p", "--package", "-c", "--call"},
    "bunx": {"-p", "--package"},
    "pnpx": set(),
    "uvx": {"--from", "--with", "--python", "-p", "--index", "--with-requirements"},
    "pipx": {"--spec", "--python"},
}
# `uv run`, `poetry run`, `pnpm exec`... : the second word starts the real command
_RUNNERS: Dict[Tuple[str, str], Set[str]] = {
    ("uv", "run"): {
        "--with",
        "--python",
        "-p",
        "--project",
        "--package",
        "--extra",
        "--group",
        "--env-file",
        "--index",
        "--with-requirements",
        "--with-editable",
    },
    ("poetry", "run"): set(),
    ("pipenv", "run"): set(),
    ("hatch", "run"): set(),
    ("pdm", "run"): set(),
    ("rye", "run"): set(),
    ("pipx", "run"): {"--spec", "--python"},
    ("conda", "run"): {"-n", "-p", "--name", "--prefix"},
    ("mamba", "run"): {"-n", "-p"},
    ("micromamba", "run"): {"-n", "-p"},
    ("bundle", "exec"): set(),
    ("pnpm", "exec"): set(),
    ("pnpm", "dlx"): set(),
    ("yarn", "exec"): set(),
    ("yarn", "dlx"): set(),
    ("npm", "exec"): {"-p", "--package"},
    ("npm", "x"): {"-p", "--package"},
    ("bun", "x"): set(),
    ("bun", "run"): set(),
    ("yarn", "run"): set(),
    # `go run pkg@version` runs that package's tool; `go run .` runs the project itself (opaque)
    ("go", "run"): {"-tags", "-ldflags", "-gcflags", "-mod", "-C", "-exec", "-o", "-p"},
    ("stack", "exec"): set(),
    ("cabal", "exec"): set(),
    ("composer", "exec"): set(),
}

# tools that rewrite the files they are handed; the flag is what turns "print" into "rewrite"
_INPLACE_FLAG: Dict[str, Optional[Tuple[str, ...]]] = {
    "gofmt": ("-w",),
    "goimports": ("-w",),
    "prettier": ("--write", "-w"),
    "eslint": ("--fix",),
    "biome": ("--write", "--apply", "--fix"),
    "autopep8": ("-i", "--in-place"),
    "yapf": ("-i", "--in-place"),
    "clang-format": ("-i",),
    "shfmt": ("-w", "--write"),
    "rubocop": ("-a", "-A", "--autocorrect", "--autocorrect-all"),
    "ktlint": ("-F", "--format"),
    "autoflake": ("-i", "--in-place"),
    "docformatter": ("-i", "--in-place"),
    "standardrb": ("--fix",),
    "black": None,
    "isort": None,
    "rustfmt": None,
    "ruff": None,
    "pyupgrade": None,
    "stylua": None,
    "swiftformat": None,
    # Go, JS, Ruby
    "gofumpt": ("-w",),
    "golines": ("-w",),
    "standard": ("--fix",),
    "rufo": None,
    # PHP, Java, Kotlin, Scala, C/C++, C#, F#
    "phpcbf": None,
    "google-java-format": ("-i", "--replace"),
    "ktfmt": None,
    "scalafmt": None,
    "astyle": None,
    "uncrustify": ("--replace", "--no-backup"),
    "clang-tidy": ("--fix", "--fix-errors"),
    "csharpier": None,
    "fantomas": None,
    # Haskell, OCaml, Erlang, Elm, Nim, Swift, Perl, Lua, SQL, shell, CMake
    "ormolu": ("-i", "inplace", "--mode=inplace"),
    "fourmolu": ("-i", "inplace", "--mode=inplace"),
    "stylish-haskell": ("-i", "--inplace"),
    "ocamlformat": ("-i", "--inplace"),
    "erlfmt": ("-w", "--write"),
    "elm-format": None,
    "nimpretty": None,
    "swift-format": ("-i", "--in-place"),
    "perltidy": ("-b", "--backup-and-modify-in-place"),
    "lua-format": ("-i",),
    "sqlfmt": None,
    "pg_format": ("-i", "--inplace"),
    "shellharden": ("--replace",),
    "cmake-format": ("-i", "--in-place"),
}
_CHECK_ONLY = (
    "--check",
    "--diff",
    "--check-only",
    "--dry-run",
    "-check",
    "--list-different",
    "--test",
    "--list",
    "--validate",
    "--set-exit-if-changed",
)
# subcommands that rewrite the paths they are handed: (flags that make them write, or None; no path = cwd)
_SUB_FORMATTERS: Dict[Tuple[str, str], Tuple[Optional[Tuple[str, ...]], bool]] = {
    ("php-cs-fixer", "fix"): (None, True),
    ("deno", "fmt"): (None, True),
    ("dprint", "fmt"): (None, True),
    ("zig", "fmt"): (None, False),
    ("sqlfluff", "fix"): (None, False),
    ("sqlfluff", "format"): (None, False),
    ("dotnet", "csharpier"): (None, False),
    ("swift", "format"): (("-i", "--in-place"), False),
    ("cljfmt", "fix"): (None, True),
    ("cljstyle", "fix"): (None, True),
    ("crystal", "tool"): (None, True),
}
# tools that rewrite the whole tree and name no file
_TREE_REWRITERS = {
    ("cargo", "fmt"),
    ("cargo", "fix"),
    ("go", "fmt"),
    ("go", "fix"),
    ("go", "mod"),
    ("dotnet", "format"),
    ("mix", "format"),
    ("terraform", "fmt"),
    ("dart", "format"),
    ("rebar3", "fmt"),
}
# build tools whose formatting tasks rewrite the tree: `./gradlew :app:spotlessApply`, `mvn spotless:apply`
_BUILD_FORMAT_TASKS = {
    "gradle": (
        "spotlessApply",
        "spotlessJavaApply",
        "spotlessKotlinApply",
        "ktlintFormat",
        "formatKotlin",
        "googleJavaFormat",
    ),
    "mvn": ("spotless:apply", "fmt:format", "formatter:format"),
    "sbt": ("scalafmt", "scalafmtAll", "scalafmtSbt", "scalafix", "scalafixAll"),
    "lein": ("cljfmt",),
}
_BUILD_FORMAT_TASKS["gradlew"] = _BUILD_FORMAT_TASKS["gradle"]
_BUILD_FORMAT_TASKS["mvnw"] = _BUILD_FORMAT_TASKS["mvn"]
# formatters that run on the working directory when given no path
_CWD_DEFAULT = {"ruff", "biome", "stylua", "swiftformat", "scalafmt", "phpcbf", "rufo"}
_EDITORS = {"ed", "ex", "vi", "vim", "nvim"}
_VIM_VALUE_OPTS = {"-c", "--cmd", "-S", "-u", "-U", "-i", "-T", "-w", "-W", "-s", "-t"}


def _options(args: List[str], valued: Set[str]) -> Tuple[List[str], Dict[str, List[str]]]:
    """Positional words and option values; ``--`` ends options."""
    plain: List[str] = []
    values: Dict[str, List[str]] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            plain += args[i + 1 :]
            break
        if a.startswith("--") and "=" in a:
            name, _, value = a.partition("=")
            values.setdefault(name, []).append(value)
        elif a in valued and i + 1 < len(args):
            values.setdefault(a, []).append(args[i + 1])
            i += 1
        elif a.startswith("-") and a != "-":
            values.setdefault(a, [])
        else:
            plain.append(a)
        i += 1
    return plain, values


# words that open a compound command: `do sed -i ...` runs sed
_KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{", "}"}


def _name(word: str) -> str:
    """The tool a word runs: ``/usr/bin/black`` and ``prettier@3`` (npx, uvx) are black and prettier."""
    name = posixpath.basename(word)
    return re.sub(r"(?<=.)@[^/]*$", "", name)


def _skip_wrappers(words: List[str]) -> Tuple[List[str], bool]:
    """The command under ``sudo``/``env``/``npx``/``uv run``/..., and whether ``xargs`` feeds it."""
    via_xargs = False
    while words:
        name = posixpath.basename(words[0])
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]) or words[0] in _KEYWORDS:
            words = words[1:]
            continue
        runner = _RUNNERS.get((name, words[1] if len(words) > 1 else ""))
        if name == "dotnet" and words[1:3] == ["tool", "run"]:
            valued, words = set(), words[3:]
        elif runner is not None:
            valued, words = runner, words[2:]
        elif name in _WRAPPERS:
            if name == "command" and any(w in ("-v", "-V") for w in words[1:2]):
                return [], via_xargs  # a lookup, not a run
            valued, words = _WRAPPERS[name], words[1:]
            via_xargs = via_xargs or name == "xargs"
        else:
            break
        while words and words[0].startswith("-") and words[0] != "-":
            words = (
                words[2:] if _ungroup(words[:1], valued)[-1] in valued else words[1:]
            )  # `-0I {}` takes a value
        if name == "timeout" and words and re.fullmatch(r"[0-9.]+[smhd]?", words[0]):
            words = words[1:]
    return words, via_xargs


def _ungroup(args: List[str], valued: Set[str]) -> List[str]:
    """getopt short groups: ``-at DIR`` is ``-a -t DIR``, ``-tDIR`` is ``-t DIR``."""
    out: List[str] = []
    for i, a in enumerate(args):
        if a == "--":
            return out + args[i:]
        k = 0
        if a[:1] == "-" and a[:2] != "--" and len(a) > 2 and a not in valued:
            k = next((k for k, c in enumerate(a[1:], 1) if "-" + c in valued), 0)
        out += (
            [a]
            if not k
            else ([a[:k]] if k > 1 else []) + ["-" + a[k]] + ([a[k + 1 :]] if a[k + 1 :] else [])
        )
    return out


def _xargs_cp_blind(head: List[str], args: List[str], cwd: Optional[str]) -> bool:
    """``xargs cp``: true unless the copies land in a known folder (``-t DIR``, or ``-I`` with a literal dest)."""
    opts = _ungroup(
        head[max(i for i, w in enumerate(head) if posixpath.basename(w) == "xargs") + 1 :],
        _WRAPPERS["xargs"],
    )
    mark = None
    for i, o in enumerate(opts):
        if o == "-I" and i + 1 < len(opts):
            mark = opts[i + 1]
        elif o.startswith("-I"):
            mark = o[2:]
        elif o in ("-i", "--replace"):
            mark = "{}"
        elif o.startswith(("-i", "--replace=")):
            mark = o.partition("=")[2] if o.startswith("--") else o[2:]
    valued = {"-t", "--target-directory", "-S", "--suffix"}
    plain, values = _options(_ungroup(args, valued), valued)
    dest = (values.get("-t") or values.get("--target-directory") or [None])[-1]
    if dest is None and mark is not None and len(plain) >= 2:
        dest = plain[-1]
    return dest is None or (mark is not None and mark in dest) or _blind(dest, cwd)


def _command(words: List[str], cwd: Optional[str], plan: Plan, depth: int) -> Optional[str]:
    """Add what one simple command writes; return the working directory after it."""
    line = words
    while line and (_ASSIGN.fullmatch(line[0]) or line[0] in _KEYWORDS or line[0] == "time"):
        line = (
            line[2:] if line[0] == "time" and line[1:2] == ["-p"] else line[1:]
        )  # `time` is a keyword: `time f` calls f
    full = words
    words, via_xargs = _skip_wrappers(words)
    if not words:
        return cwd
    cmd, args = _name(words[0]), words[1:]
    if cmd in ("cd", "pushd", "popd"):
        plan.moves_cwd = True
    if cmd in ("cd", "pushd"):
        plain = [a for a in args if not a.startswith("-") or a == "-"]
        if not plain:
            return "~" if cmd == "cd" else None
        return _path(plain[0], cwd) if plain[0] != "-" else None
    if cmd == "popd":
        return None
    plan.runs.append(Run(cwd, cmd, args, line))
    if _writes(cmd, args, cwd, plan, depth) and via_xargs:
        plan.unresolved = True  # xargs appends the real file names
        plan.blind = (
            plan.blind
            or cmd == "mv"
            or (cmd == "rm" and _recursive(args))
            or (cmd == "cp" and _xargs_cp_blind(full[: len(full) - len(words)], args, cwd))
        )
    return cwd


def _writes(cmd: str, args: List[str], cwd: Optional[str], plan: Plan, depth: int) -> bool:
    """True if ``cmd`` writes files named by its arguments (so xargs could feed it more)."""
    if cmd in _SHELLS or cmd == "eval":
        script = " ".join(args) if cmd == "eval" else _shell_script(args)
        if script is not None:
            if depth >= MAX_DEPTH:
                plan.unresolved = True
            else:
                plan.merge(parse(script, cwd, depth + 1))
        return False
    if cmd == "tee":
        plain, _ = _options(args, {"--output-error"})
        for a in plain:
            plan.file(a, cwd)
        return True
    if cmd == "sponge":
        plain, _ = _options(args, set())
        for a in plain[:1]:
            plan.file(a, cwd)
        return True
    if cmd == "sed":
        return _sed(args, cwd, plan)
    if cmd in ("awk", "gawk"):
        return _awk(args, cwd, plan)
    if cmd in ("cp", "mv", "install", "ln", "rsync"):
        was, plan.unresolved = plan.unresolved, False
        _copy(cmd, args, cwd, plan)
        plan.blind = plan.blind or (plan.unresolved and cmd in ("cp", "mv"))
        plan.unresolved = plan.unresolved or was
        return True
    if cmd in ("tar", "bsdtar", "gtar"):
        _tar(args, cwd, plan)
        return True
    if cmd == "unzip":
        dest, i, reads = ".", 0, False
        while i < len(args):
            m = re.fullmatch(r"-[a-zA-Z]*?d(.*)", args[i])
            if args[i] in ("-x", "-P"):
                i += 1
            elif m:
                dest = m[1] or (args[i + 1] if i + 1 < len(args) else ".")
                i += 0 if m[1] else 1
            elif re.fullmatch(r"-[a-zA-Z]+", args[i]) and set(args[i]) & set("ltvzZpc"):
                reads = True
            i += 1
        if not reads:  # list/test/pipe modes write nothing
            plan.tree(dest, cwd)
        return True
    if cmd in ("rm", "unlink", "shred"):
        plain, opts = _options(args, {"-n", "--iterations", "-s", "--size"})
        recursive = _recursive(list(opts))
        plan.tool(plain, cwd, recursive=recursive, required=False)
        plan.blind = plan.blind or (
            cmd == "rm" and recursive and any(_blind(a, cwd) for a in plain)
        )
        return True
    if cmd == "truncate":
        plain, _ = _options(args, {"-s", "--size", "-r", "--reference"})
        for a in plain:
            plan.file(a, cwd)
        return True
    if cmd == "touch":
        plain, _ = _options(args, {"-d", "--date", "-r", "--reference", "-t"})
        for a in plain:
            plan.file(a, cwd)
        return True
    if cmd == "mkdir":
        plain, _ = _options(args, {"-m", "--mode", "--context"})
        plan.tool(plain, cwd, recursive=False, required=False)
        return True
    if cmd == "dd":
        for a in args:
            if a.startswith("of="):
                plan.file(a[3:], cwd)
        return False
    if cmd in ("curl", "wget"):
        _download(cmd, args, cwd, plan)
        return False
    if cmd in _EDITORS:
        plain, _ = _options(args, {"-p"} if cmd == "ed" else _VIM_VALUE_OPTS)
        plan.tool([a for a in plain if not a.startswith("+")], cwd, recursive=False, required=False)
        return True
    if cmd == "git":
        _git(args, cwd, plan)
        return False
    if cmd == "patch":
        _patch(args, cwd, plan)
        return False
    if cmd == "find":
        _find(args, cwd, plan, depth)
        return False
    if _rewriter(cmd, args, cwd, plan):
        return True
    if _INTERPRETERS.match(cmd):
        return _script_writes(cmd, args, cwd, plan)
    return False


def _shell_script(args: List[str]) -> Optional[str]:
    """The ``-c`` script of ``bash -lc '...'`` / ``sh -euc '...'``; None for a script file or a REPL."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-o", "+o", "-O", "+O"):
            i += 2
            continue
        if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
            return args[i + 1] if i + 1 < len(args) else None
        if not a.startswith(("-", "+")):
            return None
        i += 1
    return None


def _sed(args: List[str], cwd: Optional[str], plan: Plan) -> bool:
    in_place, has_script, plain = False, False, []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-e", "--expression", "-f", "--file", "-l", "--line-length"):
            has_script = has_script or a in ("-e", "--expression", "-f", "--file")
            i += 2
            continue
        if a.startswith(("--expression=", "--file=")):
            has_script = True
        elif a.startswith("--in-place"):
            in_place = True
        elif a == "--":
            plain += args[i + 1 :]
            break
        elif a.startswith("-") and not a.startswith("--") and len(a) > 1:
            flags = a[1:]
            if flags[0] in "ef":  # -e'script' / -fscript attached
                has_script = True
            elif "i" in flags:  # -i, -i.bak, -Ei, -ni (the rest is a suffix)
                in_place = True
        elif not a.startswith("-"):
            plain.append(a)
        i += 1
    if not in_place:
        return False
    files = plain if has_script else plain[1:]
    if not files:
        plan.unresolved = True
    for a in files:
        plan.file(a, cwd)
    return True


def _awk(args: List[str], cwd: Optional[str], plan: Plan) -> bool:
    in_place, has_program, plain = False, False, []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-i", "--include"):
            in_place = in_place or (i + 1 < len(args) and args[i + 1] in ("inplace", "inplace.awk"))
            i += 2
            continue
        if a in ("-f", "--file", "-e", "--source"):
            has_program = True
            i += 2
            continue
        if a in ("-F", "-v", "--assign", "--field-separator"):
            i += 2
            continue
        if a in ("-iinplace", "--include=inplace"):
            in_place = True
        elif a.startswith(("-f", "--file=", "--source=")):
            has_program = True
        elif not a.startswith("-"):
            plain.append(a)
        i += 1
    if not in_place:
        return False
    files = [a for a in (plain if has_program else plain[1:]) if "=" not in a]
    if not files:
        plan.unresolved = True
    for a in files:
        plan.file(a, cwd)
    return True


def _copy(cmd: str, args: List[str], cwd: Optional[str], plan: Plan) -> None:
    valued = {"-t", "--target-directory", "-S", "--suffix"}
    if cmd == "install":
        valued |= {"-m", "--mode", "-o", "--owner", "-g", "--group"}
    elif cmd == "rsync":  # rsync -t is --times and -S is --sparse: no value
        # every option that takes a value in `rsync --help` (3.5.0): a missing one makes its value the dest
        valued = (
            (valued - {"-t", "--target-directory", "-S"})
            | {"-B", "-e", "-@", "-T", "-f", "-M"}
            | {
                "--" + o
                for o in (
                    "address backup-dir block-size bwlimit checksum-choice checksum-seed chmod chown compare-dest "
                    "compress-choice compress-level compress-threads confine-root contimeout copy-as copy-dest debug "
                    "early-input exclude exclude-from files-from filter groupmap iconv include include-from info "
                    "link-dest log-file log-file-format max-alloc max-delete max-size min-size modify-window "
                    "only-write-batch outbuf out-format partial-dir password-file port protocol read-batch "
                    "remote-option rsh rsync-path skip-compress sockopts stderr stop-after stop-at temp-dir timeout "
                    "usermap write-batch cc zc zl zt log-format"
                ).split()
            }
        )
    plain, opts = _options(_ungroup(args, valued), valued)
    if cmd == "rsync":
        remote = [a for a in plain if re.match(r"^[^/]*:", a)]  # host:path is not here
        if any(
            o in ("--del", "--delete") or o.startswith("--delete-") for o in opts
        ):  # the dest loses what the source lacks
            # an option value the list misses lands in plain: any local word after the first may be the dest
            for d in plain[1:]:
                if d not in remote:
                    plan.blind = plan.blind or _blind(d, cwd)
                    plan.delete_root(d, cwd)
        if (
            "--remove-source-files" in opts or "--remove-sent-files" in opts
        ):  # a move, to a host too
            sources = [a for a in plain[:-1] if a not in remote]
            plan.tool(sources, cwd, recursive=True, required=False)
            if any(_blind(s, cwd) for s in sources):
                plan.unresolved = plan.blind = True
        plain = [a for a in plain if a not in remote]
    target = (opts.get("-t") or opts.get("--target-directory") or [None])[-1]
    if target is not None:
        dest, sources = target, plain
    elif len(plain) >= 2:
        dest, sources = plain[-1], plain[:-1]
    else:
        return
    plan.copy(dest, sources, cwd)
    # a long option may be cut short: `--recurs` is `--recursive`
    recursive = any(
        re.match(r"--(?:rec|ar)", o) if o[:2] == "--" else set(o[1:]) & set("rRa") for o in opts
    )
    if cmd in ("mv", "rsync") or recursive:
        plan.tree(dest, cwd)  # a file or a folder: cannot tell
        if recursive and cmd != "mv":  # writes inside the folders it finds there
            names = [posixpath.basename(s.rstrip("/")) for s in sources]
            inside = [posixpath.join(dest, name) for name in names if _glob(name)]
            plan.tool(inside, cwd, recursive=True, required=False)
    if cmd == "mv":  # the sources go away too
        plan.tool(sources, cwd, recursive=True, required=False)


def _tar(args: List[str], cwd: Optional[str], plan: Plan) -> None:
    plain, opts = _options(args, {"-C", "--directory", "-f", "--file"})
    old = args[0] if args and re.fullmatch(r"[a-zA-Z]+", args[0]) else ""
    if not (
        "x" in old
        or "--extract" in opts
        or "--get" in opts
        # stop at the short options that take a value, so a glued value is not read as flags
        or any(re.match(r"-[ac-eh-zABDEGJMOPRSUWZ]*x", o) for o in opts)
    ):
        return
    glued = [o[2:] for o in opts if o.startswith("-C") and len(o) > 2]
    for d in opts.get("-C", []) + opts.get("--directory", []) + glued or ["."]:
        plan.tree(d, cwd)


def _download(cmd: str, args: List[str], cwd: Optional[str], plan: Plan) -> None:
    out_flag, out_long = ("o", "--output") if cmd == "curl" else ("O", "--output-document")
    # short options without a value, which may share a word with the output one: -qO-, -sofile
    alone = "aBfgGiIjJkLlMnNOpqRsSvVZ0-9#" if cmd == "curl" else "bcdEFhHkKLmnNpqrSvVx46"
    named = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == out_long and i + 1 < len(args):
            value, i = args[i + 1], i + 1
        elif a.startswith(out_long + "="):
            value = a.partition("=")[2]
        elif m := re.fullmatch(rf"-[{alone}]*{out_flag}(.+)", a, re.S):
            value = m.group(1)  # -ofile, -qO-
        elif re.fullmatch(r"-[a-zA-Z0-9#]*", a) and a.endswith(out_flag) and i + 1 < len(args):
            value, i = args[i + 1], i + 1  # -o f, -so f, -qO f
        else:
            i += 1
            continue
        named = True
        if value != "-":
            plan.file(value, cwd)
        i += 1
    remote_name = cmd == "wget" or any(
        a in ("--remote-name", "--remote-name-all") or re.match(rf"-[{alone}]*O", a) for a in args
    )
    if not named and remote_name:
        for url in (a for a in args if re.match(r"^[a-z]+://", a)):
            name = posixpath.basename(url.split("?", 1)[0].rstrip("/"))
            if name:
                plan.file(name, cwd)


def _git(args: List[str], cwd: Optional[str], plan: Plan) -> None:
    i = 0
    while i < len(args) and args[i].startswith("-"):  # global options before the subcommand
        if args[i] == "-C" and i + 1 < len(args):
            cwd = _path(args[i + 1], cwd)
            i += 2
        elif args[i] in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < len(args):
            if args[i] == "--work-tree":
                cwd = _path(args[i + 1], cwd)
            i += 2
        else:
            if args[i].startswith("--work-tree="):
                cwd = _path(args[i].partition("=")[2], cwd)
            i += 1
    sub, rest = (args[i], args[i + 1 :]) if i < len(args) else ("", [])
    if sub == "clone":
        plain, _ = _options(
            rest,
            {
                "-b",
                "--branch",
                "--depth",
                "-o",
                "--origin",
                "-c",
                "--config",
                "--reference",
                "--template",
                "-j",
                "--jobs",
                "--separate-git-dir",
                "-u",
                "--upload-pack",
                "--filter",
                "--shallow-since",
                "--shallow-exclude",
                "--bundle-uri",
                "--server-option",
                "--ref-format",
                "--reference-if-able",
            },
        )
        if plain:
            plan.tree(
                plain[-1]
                if len(plain) > 1
                else re.split(r"[/:]", plain[0].rstrip("/"))[-1].removesuffix(".git"),
                cwd,
            )
    elif sub in ("apply", "am"):
        if not any(a in ("--check", "--stat", "--numstat", "--summary", "--cached") for a in rest):
            plan.unresolved = True  # the patch decides which files change
    elif sub == "restore":
        plain, opts = _options(rest, {"-s", "--source"})
        if ("--staged" in opts or "-S" in opts) and not ("--worktree" in opts or "-W" in opts):
            return  # index only
        plan.tool(plain, cwd, recursive=True, required=False)
    elif sub == "checkout":
        if "--" in rest:
            plan.tool(rest[rest.index("--") + 1 :], cwd, recursive=True, required=False)
        else:  # names that exist as paths are paths, the rest branches
            plain, _ = _options(rest, {"-b", "-B", "--orphan", "--conflict"})
            plan.tool(plain, cwd, recursive=True, required=False)


def _patch(args: List[str], cwd: Optional[str], plan: Plan) -> None:
    valued = {
        "-p",
        "-i",
        "--input",
        "-d",
        "--directory",
        "-o",
        "--output",
        "-r",
        "--reject-file",
        "-B",
        "--prefix",
        "-z",
        "--suffix",
        "-F",
        "--fuzz",
        "-D",
        "--ifdef",
        "-V",
        "-Y",
        "-g",
    }
    plain, opts = _options(args, valued)
    if "--dry-run" in opts or "-C" in opts:
        return
    for d in (opts.get("-d") or opts.get("--directory") or [])[-1:]:
        cwd = _path(d, cwd)
    for out in (opts.get("-o") or []) + (opts.get("--output") or []):
        plan.file(out, cwd)
    if plain:
        plan.tool(plain[:1], cwd, recursive=False, required=True)
    else:
        plan.unresolved = True  # the patch decides which files change


def _find(args: List[str], cwd: Optional[str], plan: Plan, depth: int) -> None:
    deletes = "-delete" in args
    if deletes:
        plan.unresolved = True
    i = 0
    while i < len(args):
        if args[i] in ("-exec", "-execdir", "-ok", "-okdir"):
            j = i + 1
            while j < len(args) and args[j] not in (";", "+"):
                j += 1
            inner = Plan()
            writes = (
                _writes(_name(args[i + 1]), args[i + 2 : j], cwd, inner, depth)
                if i + 1 < j
                else False
            )
            if writes or not inner.empty():
                plan.unresolved = True  # it writes to whatever find matched
                deletes = (
                    deletes
                    or inner.blind
                    or (
                        _name(args[i + 1]) == "mv"
                        or (_name(args[i + 1]) == "rm" and _recursive(args[i + 2 : j]))
                        or (
                            _name(args[i + 1]) in _SHELLS  # `sh -c 'rm -r {}'`
                            and any(a.recursive for a in inner.args)
                        )
                    )
                )
            i = j
        i += 1
    if deletes:  # it deletes under every starting point
        k = 0
        while k < len(args) and (args[k] in ("-H", "-L", "-P") or args[k].startswith("-O")):
            k += 1
        roots = list(
            itertools.takewhile(lambda a: not a.startswith(("-", "(", "!")), args[k:])
        ) or ["."]
        plan.blind = plan.blind or any(_blind(r, cwd) for r in roots)
        for r in roots:
            plan.delete_root(r, cwd)


def _rewriter(cmd: str, args: List[str], cwd: Optional[str], plan: Plan) -> bool:
    """True if ``cmd`` is a formatter or tree rewriter (and ``plan`` now has its targets)."""
    if cmd in _INPLACE_FLAG:
        flags = _INPLACE_FLAG[cmd]
        if any(a in args for a in _CHECK_ONLY):
            return True
        if cmd == "ruff" and not ("--fix" in args or "format" in args):
            return True
        if flags is not None and not any(f in args for f in flags):
            return True  # without its write flag it prints, it does not rewrite
        plain = [
            a
            for a in args
            if not a.startswith("-") and not (cmd == "ruff" and a in ("format", "check"))
        ]
        if not plain and cmd in _CWD_DEFAULT:
            plain = ["."]
        plan.tool(plain, cwd, recursive=True, required=True)
        return True
    sub = next((a for a in args if not a.startswith("-")), None)
    if (cmd, sub) in _SUB_FORMATTERS:
        flags, cwd_default = _SUB_FORMATTERS[(cmd, sub)]
        rest = args[args.index(sub) + 1 :]
        if cmd == "crystal":  # crystal tool format [paths]
            if rest[:1] != ["format"]:
                return False
            rest = rest[1:]
        if any(a in rest for a in _CHECK_ONLY) or (
            flags is not None and not any(f in rest for f in flags)
        ):
            return True
        plain = [a for a in rest if not a.startswith("-")] or (["."] if cwd_default else [])
        plan.tool(plain, cwd, recursive=True, required=True)
        return True
    if (cmd, sub) in _TREE_REWRITERS or (cmd == "cargo" and sub == "clippy" and "--fix" in args):
        if not any(a in args for a in _CHECK_ONLY):
            plan.unresolved = True
        return True
    tasks = _BUILD_FORMAT_TASKS.get(cmd)
    if tasks and any(a == t or a.endswith((":" + t, "/" + t)) for a in args for t in tasks):
        if cmd != "lein" or "fix" in args:  # lein cljfmt check only reads
            plan.unresolved = True
        return True
    return False


# -- inline scripts -------------------------------------------------------------------------

_Q = r"""['"`]([^'"`]+)['"`]"""
_SCRIPT_WRITES = tuple(
    re.compile(p)
    for p in (
        r"\bopen\(\s*" + _Q + r"""\s*,\s*['"][wax][bt+]*['"]""",  # python open(f,'w')
        r"\bPath\(\s*" + _Q + r"\s*\)\s*\.\s*write_(?:text|bytes)\(",  # pathlib
        r"\b(?:writeFileSync|appendFileSync|writeFile|appendFile|file_put_contents|writeTextFile|"
        r"WriteFile|WriteString|write_file|writeTextFileSync|IO\.write|File\.write|File\.binwrite|"
        r"Files\.write|Files\.writeString|fs\.write)\(\s*" + _Q,  # node/php/go/ruby/java
        r"\bos\.(?:WriteFile|Create|OpenFile)\(\s*" + _Q,  # go
        r"\b(?:writeLines|write\.csv|write\.table|saveRDS|cat)\([^)]*?,\s*(?:file\s*=\s*)?"
        + _Q
        + r"\s*\)",  # r: path last
        r"\bFile\.open\(\s*" + _Q + r"""\s*,\s*['"][wa]""",  # ruby
        r"\bio\.open\(\s*" + _Q + r"""\s*,\s*['"][wa]""",  # lua
        r"\bfopen\(\s*" + _Q + r"""\s*,\s*['"][wa]""",  # php/c
        r"""\bopen\(\s*\w+\s*,\s*['"]>>?\s*([^'"\s]+)['"]""",  # perl open(F, ">f")
        # Dart, Groovy, Kotlin, Java: File("f").writeText(...), new File('f').text = ..., new File('f') << ...
        r"\bFile\(\s*"
        + _Q
        + r"\s*\)\s*(?:\.\s*(?:writeAsStringSync|writeAsString|writeAsBytesSync|writeAsBytes|"
        r"openWrite|writeText|writeBytes|appendText|appendBytes|printWriter|bufferedWriter|outputStream|write|append|"
        r"setText|withWriter|withPrintWriter)\(|\.\s*text\s*=|<<)",
        r"\bnew\s+(?:FileWriter|PrintWriter|FileOutputStream|PrintStream)\(\s*"
        + _Q,  # java writers
        r"\bFiles\.(?:write|writeString|newBufferedWriter|newOutputStream)\(\s*(?:[\w.]*\.)?(?:Path\.of|Paths\.get)\(\s*"
        + _Q,
        r"(?<![\w.])write\(\s*" + _Q + r"\s*,",  # julia write("f", x)
        r"\bFile\.write!\(\s*" + _Q,  # elixir
        r"\bFile\.open!?\(\s*" + _Q + r"\s*,\s*\[[^\]]*:(?:write|append)",
        r"\b(?:writeFile|appendFile)\s+" + _Q,  # haskell
        r"\bwrite\(\s*(?:toFile:\s*|to:\s*URL\(\s*fileURLWithPath:\s*)" + _Q,  # swift
        r"\bcreateFile\(\s*atPath:\s*" + _Q,
        r"\b(?:fs::write|File::create)\(\s*" + _Q,  # rust
    )
)
# a write we could see but whose path we could not read: the destination is computed
_DYNAMIC_SCRIPT = re.compile(
    r"\.write_(?:text|bytes)\(|\b(?:writeFileSync|appendFileSync|writeFile|appendFile|file_put_contents|"
    r"WriteFile|os\.Create|os\.OpenFile|File\.write!?|File\.binwrite|Files\.write|Files\.writeString|fs\.write|"
    r"fs::write|File::create)\(|"
    r"""\b(?:open|fopen|io\.open|File\.open)\([^)]*,\s*['"][wax>][bt+]*|"""
    r"\.(?:writeAsStringSync|writeAsString|writeAsBytesSync|writeAsBytes|openWrite|writeText|writeBytes|"
    r"appendText|appendBytes)\(|\bnew\s+(?:FileWriter|PrintWriter|FileOutputStream)\(|\b(?:writeFile|appendFile)\s+\w|"
    r"\bwrite\(\s*toFile:"
)
# formatters run as `python -m black`
_PYTHON_MODULES = {
    "black",
    "isort",
    "autopep8",
    "yapf",
    "ruff",
    "autoflake",
    "docformatter",
    "pyupgrade",
}


def _script_writes(cmd: str, args: List[str], cwd: Optional[str], plan: Plan) -> bool:
    """``python -c '...'``, ``perl -pi -e '...' f``: look at the code the interpreter was handed."""
    if cmd.startswith("python") and "-m" in args and args.index("-m") + 1 < len(args):
        module = args[args.index("-m") + 1]
        if module in _PYTHON_MODULES:
            return _rewriter(module, args[args.index("-m") + 2 :], cwd, plan)
        return False
    code, code_at = "", -1
    for i, a in enumerate(args):
        takes_code = (
            a in ("-c", "-e", "-r", "--eval", "-p", "--print", "eval")
            if cmd not in ("perl", "ruby")
            else bool(re.fullmatch(r"-[0-9a-zA-Z.]*[eE]", a))
        )
        if takes_code and i + 1 < len(args):
            code, code_at = args[i + 1], i + 1
            break
    # perl/ruby -i (also -pi, -0pi, -i.bak): every file argument is rewritten. python -i is a REPL.
    if cmd in ("perl", "ruby") and any(
        re.fullmatch(r"-[0-9]*[a-zA-Z]*i\S*", a)
        and not a.startswith(("-M", "-m", "-I", "-x", "-C", "-F", "-d", "-D"))
        for a in args
    ):
        files = [a for i, a in enumerate(args) if i != code_at and not a.startswith("-")]
        if not files:
            plan.unresolved = True
        for a in files:
            plan.file(a, cwd)
        return True
    _read_script(code, cwd, plan)
    return False


def _read_script(code: str, cwd: Optional[str], plan: Plan) -> None:
    named = [path for rx in _SCRIPT_WRITES for path in rx.findall(code)]
    for path in named:
        plan.file(path, cwd)
    if _DYNAMIC_SCRIPT.search(code) and not named:
        plan.unresolved = True


def parse_code(code: str, cwd: Optional[str] = ".") -> Plan:
    """What Python ``code`` writes: its own file writes, plus each string literal (and each list of
    string literals, joined) read as a shell command, the way ``subprocess`` would get it."""
    # a command built from variables is not seen here; gates/spawn checks it when the process starts
    import ast
    import shlex

    plan = Plan()
    _read_script(code, cwd, plan)
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        plan.merge(parse(code, cwd))
        return plan
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            plan.merge(parse(node.value, cwd, 1))
        elif (
            isinstance(node, (ast.List, ast.Tuple))
            and node.elts
            and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts)
        ):
            plan.merge(parse(shlex.join(e.value for e in node.elts), cwd, 1))
    return plan


# -- parse ----------------------------------------------------------------------------------

_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*(?=\n|$)", re.S)
_INTERPRETER_HEREDOC = re.compile(
    r"\b(?:python[0-9.]*|pypy3?|perl|ruby|node|nodejs|deno|bun|php|lua[0-9.]*|Rscript|go|julia|dart|elixir|groovy|"
    r"kotlinc?|scala|ghci?|runghc|swift|jshell)\b[^\n;|&]*<<"
)
_SHELL_HEREDOC = re.compile(r"\b(?:bash|sh|zsh|dash|ksh)\b[^\n;|&]*<<")


def _strip_heredocs(command: str):
    """The command without here-doc bodies (they are data, not shell), and the bodies."""
    bodies = []

    def cut(m: "re.Match[str]") -> str:
        bodies.append(m.group(3))
        return m.group(0)[: m.start(3) - m.start(0)].rstrip("\n")

    return _HEREDOC.sub(cut, command), bodies


# `parse` may read a command twice; the lists are shared, so callers must not change them
_tokens = functools.lru_cache(maxsize=32)(tokenize)
# the nested texts read so far in the outermost `parse` of this thread: a level may read its text
# several times, and without this the work multiplies at every level
_reading = threading.local()


def parse(command: str, cwd: Optional[str] = ".", depth: int = 0) -> Plan:
    """What ``command`` writes, read from the command line alone. ``cwd`` must be absolute."""
    plans = getattr(_reading, "plans", None)
    if plans is None:
        _reading.plans = {}
        try:
            return _read(command, cwd, depth)
        finally:
            del _reading.plans
    key = (command, cwd, depth)
    if key not in plans:
        plans[key] = _read(command, cwd, depth)
    plan = plans[key]
    # a function body tells its Runs apart by identity, so each use gets its own
    return replace(plan, runs=[run._replace() for run in plan.runs])


def _read(command: str, cwd: Optional[str], depth: int) -> Plan:
    plan = Plan()
    # `!(x)` is a pattern or a negated subshell, `a+()` a pattern or a function, as `shopt extglob`
    # says: the pattern reading only adds to the other, so it cannot hide a command
    for extglob in (False, True) if _EXTGLOB.search(command) else (False,):
        part, home_cd = _parse(command, cwd, depth, True, extglob)
        plan.merge(part)
        if home_cd:
            # that `cd` may not run (`false && cd /x`, `cd /x | cat`): also read the caller as not moved
            extra, _ = _parse(command, cwd, depth, False, extglob)
            extra.runs.clear()
            plan.merge(extra)
    return plan


def _parse(
    command: str, cwd: Optional[str], depth: int, follow_home: bool, extglob: bool = False
) -> Tuple[Plan, bool]:
    """The plan, and whether a body has a `cd` to the folder it is already in (followed if ``follow_home``)."""
    plan, home_cd = Plan(), False
    command, bodies = _strip_heredocs(command)
    # ponytail: a body is read as code only if some interpreter is on the command line;
    # a body fed to an interpreter through a variable or a wrapper script is not seen.
    if _INTERPRETER_HEREDOC.search(command):
        for body in bodies:
            part = Plan()
            _read_script(body, cwd, part)
            _keep(plan, part, body)
    if follow_home and _SHELL_HEREDOC.search(command):
        for body in bodies:
            if depth >= MAX_DEPTH:
                plan.unresolved = True
            else:
                plan.merge(parse(body, cwd, depth + 1))
    try:
        tokens, subs = _tokens(command, extglob)
    except ValueError:
        if extglob:  # not a pattern (`print('a!(')`): the other reading stands, unless `shopt` asks for patterns
            # bash reads a whole line before running it: the option only changes the lines after its own
            return Plan(unresolved=bool(re.search(r"extglob[^\n]*\n", command))), False
        plan.unresolved = True
        plan.pending.append(command)
        return plan, False
    # read from `cwd` whatever the bodies do: the second reading would only repeat them, at every level
    for sub in subs if follow_home else ():
        if depth >= MAX_DEPTH:
            plan.unresolved = True
        else:
            plan.merge(parse(sub, cwd, depth + 1))
    saved: List[Optional[str]] = []
    marks: List[Tuple[Optional[int], bool, bool]] = []  # per open `(`: the body it is in, its marks
    current = cwd
    # `flat` is the cwd read line by line, a body's `cd` taking effect where it is written (the pre-function read).
    # Writes are resolved against both, so a wrong guess about a call can only add a path, never move one away.
    flat, flat_saved = cwd, []
    segment: List[Tok] = []
    known: Dict[str, str] = {}
    # a name assigned twice anywhere (a nested script, a perl `$B=`) may not hold the value we saw
    names = re.findall(r"\b([A-Za-z_]\w*)=", command)
    twice = {n for n in names if names.count(n) > 1}
    # a function body is defined here, not run: what it writes counts, its commands run when it is called.
    # A call before the definition or inside `$(...)` is not followed (the check stays unseen: a false flag).
    bodies: Dict[str, List[Run]] = {}
    taken: Dict[str, Set[int]] = {}  # per body, the callee bodies already copied into it
    defined: Dict[int, Optional[str]] = {}  # per body, the cwd where it was defined
    members: Dict[int, Set[int]] = {}  # per body, the ids of the Runs already in it
    moves: Set[int] = set()  # bodies whose `cd` changes the caller's cwd
    ends: Dict[
        int, Optional[str]
    ] = {}  # per moving body, the cwd it leaves when called where it was defined
    names_of: Dict[int, Set[str]] = {}  # per body, the bare names it runs
    refs: Dict[str, Set[int]] = {}  # per name, the bodies that run it
    dirty: Set[int] = (
        set()
    )  # bodies whose `ends` is stale: a name they run was (re)defined after they ran it
    alive: List[List[Run]] = []  # every body ever made: keeps the ids above from being reused
    name_of: Dict[int, str] = {}
    walked = [0]  # bodies visited by may_move so far
    guessed = [False]  # the cwd went through a function `cd` that may land elsewhere
    absolute: Set[int] = (
        set()
    )  # bodies with a `cd` to an absolute path: they land there from any caller
    unknown: Set[int] = (
        set()
    )  # bodies whose cwd changes in a way not replayable from another caller
    emitted: Set[Tuple[int, bool]] = set()
    budget = [0]  # body Runs copied so far
    owners: List[
        Tuple[str, str, int]
    ] = []  # open function bodies: name, `{` or `(`, depth where it opened
    braces, pending = 0, ""

    def new_body(
        name: str,
    ) -> None:  # a (re)definition replaces the body and stales every body that reaches the name
        stack = list(refs.get(name, ()))
        while stack:
            b = stack.pop()
            if b not in dirty:
                dirty.add(b)
                stack += refs.get(name_of[b], ())
        bodies[name], taken[name] = [], set()
        alive.append(bodies[name])
        name_of[id(bodies[name])] = name
        defined[id(bodies[name])], members[id(bodies[name])] = current, set()

    def may_move(
        start: List[Run],
    ) -> bool:  # does a call reach a body with a `cd`, through today's definitions
        stack, seen = [start], set()
        while stack:
            b = stack.pop()
            if id(b) in seen:
                continue
            walked[0] += 1
            if (
                id(b) in moves or id(b) in unknown or walked[0] > _BODY_BUDGET
            ):  # past the budget: unresolved, never wrong
                return True
            seen.add(id(b))
            stack += [bodies[n] for n in names_of.get(id(b), ()) if n in bodies]
        return False

    tokens = tokens + [Tok("\n", True)]
    for i, tok in enumerate(tokens):
        if tok.op and tok.text in _SEPARATORS:
            opens = (
                tok.text == "("
                and i + 1 < len(tokens)
                and tokens[i + 1].op
                and tokens[i + 1].text == ")"
            )
            if (
                segment[:1]
                and segment[0].text == "function"
                and len(segment) > 1
                and not segment[1].op
            ):
                pending, segment = segment[1].text, segment[2:]
            if segment:
                words = [t.text for t in segment if not t.op]
                rest = list(itertools.dropwhile(lambda w: w == "{", words))
                lead = len(words) - len(rest)
                if lead and (
                    pending or braces
                ):  # `{` and `}` are reserved only as a command's first word
                    if pending:
                        owners.append((pending, "{", braces + 1))
                        new_body(pending)
                        pending = ""
                    braces += lead
                defines = opens and len(rest) == 1 and len(segment) == len(words)
                segment = _assign(segment, known, twice)
                part = Plan()
                before = current
                current = _segment(segment, current, part, depth)
                if (
                    flat != before
                ):  # writes also land where the old linear read put them: function tracking only adds paths
                    extra = Plan()
                    flat = _segment(segment, flat, extra, depth)
                    extra.runs.clear()
                    _keep(plan, extra, " ".join(t.text for t in segment))
                else:
                    flat = current
                stays = (
                    bool(owners)
                    and current == before
                    and part.moves_cwd
                    and any(w in ("cd", "pushd") for w in words)
                )
                if owners and (
                    current != before or (stays and follow_home)
                ):  # how a body's `cd` lands decides where it moves a caller
                    target = next(
                        (
                            w
                            for k, c in enumerate(words)
                            if c in ("cd", "pushd")
                            for w in words[k + 1 :]
                            if w == "-" or not w.startswith("-")
                        ),
                        "~" if current == "~" else None,
                    )
                    if target is None or "$" in target or "`" in target:
                        unknown.add(id(bodies[owners[-1][0]]))
                        home_cd = home_cd or stays
                    elif target.startswith(("/", "~")):
                        absolute.add(id(bodies[owners[-1][0]]))
                        home_cd = home_cd or stays
                if defines:
                    pending = rest[0]
                    part.runs.clear()
                # only a bare name calls a function: `command make`, `sudo pytest`, `uvx ruff` run the binary
                called = [
                    run for run in part.runs if run.tool in bodies and run.line[:1] == [run.tool]
                ]
                calls = [(run.cwd, bodies[run.tool]) for run in called]
                if (
                    owners
                ):  # every bare name a body runs: (re)defining one later makes the body's end stale
                    own_id = id(bodies[owners[-1][0]])
                    for name in {r.tool for r in part.runs if r.line[:1] == [r.tool]}:
                        names_of.setdefault(own_id, set()).add(name)
                        refs.setdefault(name, set()).add(own_id)
                if guessed[0]:
                    part.runs = [r._replace(cwd=None) for r in part.runs]
                # before this call: its own `cd` does not blur the folder of its body
                sure = not guessed[0]
                for where, lst in calls:
                    if id(lst) in dirty:  # a function it calls changed after its end was computed
                        if not may_move(lst):
                            continue
                        end = None
                    elif (
                        id(lst) in moves
                    ):  # the function's `cd` moves the caller to where the body ended
                        end, home = ends[id(lst)], defined.get(id(lst))
                        if where != home:  # replay the body's `cd` from the caller's cwd
                            if id(lst) in unknown or not where or not home:
                                end = None
                            elif id(lst) not in absolute and end:
                                # relpath would read ``~`` from this process's own folder, and stop ``..`` at its root
                                root = "/_" * ((end + home).count("/") + 1)
                                step = posixpath.relpath(
                                    posixpath.join(root, end), posixpath.join(root, home)
                                )
                                end = _path(step, where)
                    else:
                        continue
                    if end and len(end) > _PATH_MAX:
                        end = None  # no real cwd is this long
                    if owners:  # a call inside a body is one of that body's cwd steps
                        if end is None:
                            unknown.add(own_id)
                        elif id(lst) in absolute:
                            absolute.add(own_id)
                    moved, current = end != where, end
                    # writes keep the replayed cwd (the gate must see the path); checks drop it (only a false flag)
                    guessed[0] = guessed[0] or moved or where != defined.get(id(lst))
                # a call is its body: only other commands are runs; past the budget calls are no longer
                # followed (shortcut: a check only run through such a call stays unseen, a false flag; raise the budget if one shows up)
                part.runs = [r for r in part.runs if not any(r is c for c in called)]
                if budget[0] > _BODY_BUDGET:
                    calls = []
                if (
                    owners
                ):  # a body calling a function takes each callee's Runs once: chains grow linearly
                    own = owners[-1][0]
                    body = bodies[own]
                    seen = members[id(body)]
                    for lst in [part.runs] + [
                        lst for _, lst in calls if id(lst) not in taken[own] and lst is not body
                    ]:
                        taken[own].add(id(lst))
                        budget[0] += len(lst)
                        for r in lst:
                            if id(r) not in seen:
                                seen.add(id(r))
                                body.append(r)
                    part.runs.clear()
                else:
                    for (
                        where,
                        lst,
                    ) in calls:  # each body Run enters the plan at most twice (known / unknown cwd)
                        # body cwds hold for a call from where it was defined; elsewhere they are unknown
                        same = sure and where == defined.get(id(lst))
                        budget[0] += len(lst)
                        for r in lst:
                            if (id(r), same) not in emitted:
                                emitted.add((id(r), same))
                                part.runs.append(r if same else r._replace(cwd=None))
                _keep(plan, part, " ".join(t.text for t in segment))
                closes = len(words) - len(list(itertools.dropwhile(lambda w: w == "}", words)))
                for _ in range(min(closes, braces)):  # `} }` closes two bodies
                    braces -= 1
                    while owners and owners[-1][1] == "{" and owners[-1][2] > braces:
                        body = bodies[owners.pop()[0]]
                        if any(
                            n in bodies and id(bodies[n]) in dirty
                            for n in names_of.get(id(body), ())
                        ):
                            dirty.add(
                                id(body)
                            )  # its callees' ends were already stale when it ran them
                        returns = current == defined[id(body)] and id(body) in absolute
                        home_cd = home_cd or returns
                        if current != defined[id(body)] or (
                            returns and follow_home
                        ):  # a body is defined, not run: its `cd` waits for a call
                            moves.add(id(body))
                            ends[id(body)] = current
                            current = defined[id(body)]
            segment = []
            if tok.text == "(":
                if pending and not opens:
                    owners.append((pending, "(", len(saved)))
                    new_body(pending)
                    pending = ""
                saved.append(current)
                flat_saved.append(flat)
                own = id(bodies[owners[-1][0]]) if owners else None
                marks.append((own, own in absolute, own in unknown))
            elif tok.text == ")" and saved:
                current, flat = saved.pop(), flat_saved.pop()
                own, was_absolute, was_unknown = marks.pop()  # a subshell's `cd` ends with it
                if own in absolute and not was_absolute:
                    home_cd = True
                    if follow_home:
                        absolute.discard(own)
                if own in unknown and not was_unknown:
                    # the second reading keeps it: a later `cd` of the body may not run
                    home_cd = True
                    if follow_home:
                        unknown.discard(own)
                if owners and owners[-1][1] == "(" and owners[-1][2] == len(saved):
                    owners.pop()
        else:
            segment.append(tok)
    return plan, home_cd


def _keep(plan: Plan, part: Plan, text: str) -> None:
    """Merge ``part`` into ``plan``; if ``part`` is unresolved with no finer piece, ``text`` is the piece."""
    if part.unresolved and not part.pending:
        part.pending.append(text)
    plan.merge(part)


_DECL = {"export", "declare", "local", "readonly", "typeset"}
_VAR = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)


def _assign(seg: List[Tok], known: Dict[str, str], twice: Set[str]) -> List[Tok]:
    """Learn ``VAR=literal`` from an assignment-only segment; expand the variables known so far.

    A value that still holds ``$`` or a backquote (``$(...)``, an unknown variable) forgets the
    variable, so a later ``$VAR`` stays unresolved.
    """
    sub = lambda s: _VAR.sub(lambda v: known.get(v[1] or v[2], v[0]), s)
    words = [t.text for t in seg if not t.op]
    if (
        words
        and len(words) == len(seg)
        and all(w in _DECL or w.startswith("-") or _ASSIGN.fullmatch(w) for w in words)
    ):
        for m in filter(None, map(_ASSIGN.fullmatch, words)):
            value = sub(m[2])
            if "$" in value or "`" in value or m[1] in twice:
                known.pop(m[1], None)
            else:
                known[m[1]] = value
        return seg
    # shortcut: quotes are gone by now, so '$B' in single quotes (not expanded by the shell) is
    # expanded here too, and `( B=x )` leaks out of its subshell; upgrade with a quote-aware tokenizer.
    return [Tok(sub(t.text), t.op) for t in seg]


def _segment(seg: List[Tok], cwd: Optional[str], plan: Plan, depth: int) -> Optional[str]:
    testing = not seg[0].op and seg[0].text == "[["  # `[[ a > b ]]` compares, it does not redirect
    words: List[str] = []
    i = 0
    while i < len(seg):
        tok = seg[i]
        if not tok.op:
            words.append(tok.text)
            i += 1
            continue
        operand = seg[i + 1] if i + 1 < len(seg) and not seg[i + 1].op else None
        if not testing:
            if tok.text in _OUT:
                if operand is None:
                    plan.unresolved = True
                else:
                    plan.file(operand.text, cwd)
            elif (
                tok.text == ">&"
                and operand is not None
                and not re.fullmatch(r"\d+-?|-", operand.text)
            ):
                plan.file(operand.text, cwd)  # `>& file` sends both streams to a file
        i += 2 if operand is not None else 1  # an input redirect's operand is not an argument
    return cwd if testing else _command(words, cwd, plan, depth)


# -- resolve --------------------------------------------------------------------------------


@dataclass
class Writes:
    targets: _Unique = field(default_factory=_Unique)  # files written, realpaths; may not exist yet
    trees: List[str] = field(
        default_factory=list
    )  # existing directories rewritten, that hold source
    existing: Set[str] = field(default_factory=set)  # the targets that exist now
    unresolved: bool = False

    def add(self, path: str, exists: bool) -> None:
        self.targets.add(path)
        if exists:
            self.existing.add(path)


def resolve(plan: Plan, facts: Mapping[str, Any]) -> Writes:
    """Concrete paths for ``plan``, from a ``probe`` answer to ``plan.request()``."""
    paths, globs = facts.get("paths") or {}, facts.get("globs") or {}
    writes = Writes(unresolved=plan.unresolved)

    def place(path: str, recursive: bool, files_only: bool) -> bool:
        """Record what ``path`` names; True if something exists there."""
        if _glob(path):
            hits = globs.get(path) or []
            for hit in hits:
                info = paths.get(hit) or {}
                if not info.get("dir"):
                    writes.add(hit, True)
                elif recursive and not files_only and info.get("has_source"):
                    if hit not in writes.trees:
                        writes.trees.append(hit)
            return bool(hits)
        info = paths.get(path) or {}
        real = info.get("real") or path
        if info.get("dir"):
            if recursive and not files_only and info.get("has_source") and real not in writes.trees:
                writes.trees.append(real)
            return True
        if files_only or info.get("exists"):
            writes.add(real, bool(info.get("exists")))
        return bool(info.get("exists"))

    for path in plan.files:
        if not place(path, False, True) and _glob(path):
            writes.unresolved = True
    for group in plan.args:
        found = [place(p, group.recursive, False) for p in group.paths]
        if group.required and not any(found):
            writes.unresolved = True
    for dest, sources in plan.copies:
        info = paths.get(dest) or {}
        if info.get("dir"):
            for source in sources:
                name = posixpath.basename(source.rstrip("/"))
                place(posixpath.join(dest, name), not _glob(name), False)
        else:
            place(dest, False, True)
    return writes


def scan(command: str, cwd: str = ".", suffixes=(), names=()) -> Writes:
    """``parse`` and ``resolve`` against the local disk; *suffixes*/*names* say what counts as source."""
    import os
    from . import probe

    cwd = os.path.abspath(cwd)
    plan = parse(command, cwd)
    facts = probe.inspect(
        {"cwd": cwd, **plan.request(), "suffixes": sorted(suffixes), "names": sorted(names)}
    )
    return resolve(plan, facts)
