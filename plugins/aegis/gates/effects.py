"""What a shell command does besides printing: writes, changes remote state, or reads the user's systems.

The command is tokenized by ``fundamentum.shell`` (quotes, ``$(...)``, ``bash -c``, wrappers such as
``sudo`` and ``timeout``), and each simple command is judged by its name and subcommand. Files a
command writes come from ``shell.parse``. Commands run elsewhere are judged by their inner command:
``ssh host '...'`` and ``python3 hermes.py runtime exec -- ...``. A command it cannot read counts as
writing, never as reading.
"""

from __future__ import annotations

import re
from typing import Any, List, Optional, Tuple

from ..fundamentum import shell

MAX_DEPTH = 3

# tools whose only job is to read and print
_READERS = frozenset(
    {
        "cat",
        "head",
        "tail",
        "grep",
        "egrep",
        "fgrep",
        "rg",
        "wc",
        "jq",
        "yq",
        "stat",
        "df",
        "du",
        "ps",
        "journalctl",
        "psql",
        "sqlite3",
        "mysql",
        "redis-cli",
    }
)
# print, test or steer the shell; not a source about the user's systems
_INERT = frozenset(
    """
    : [ [[ awk basename break case cd column continue cut date diff dirname done echo esac exit export expr false fi
    file find for free gawk getent grep hostname id ls lsof md5sum netstat nproc pgrep pidof ping
    printf pwd readlink realpath return sed select seq set sha256sum sleep sort ss test time tr true
    uname uniq uptime wait which whoami
    """.split()
)
# subcommands that only read, for tools that also change state; any other subcommand changes it
_SAFE_SUBCOMMANDS = {
    "kubectl": {
        "get",
        "describe",
        "logs",
        "top",
        "events",
        "auth",
        "explain",
        "version",
        "api-resources",
        "cluster-info",
    },
    "git": {
        "log",
        "show",
        "diff",
        "status",
        "blame",
        "rev-parse",
        "ls-files",
        "grep",
        "describe",
        "rev-list",
        "cat-file",
        "for-each-ref",
        "shortlog",
        "reflog",
    },
    "docker": {"ps", "logs", "inspect", "images", "stats", "version", "info"},
    "podman": {"ps", "logs", "inspect", "images", "stats", "version", "info"},
    "systemctl": {
        "status",
        "is-active",
        "is-enabled",
        "is-failed",
        "show",
        "list-units",
        "list-timers",
        "cat",
    },
}
# global options that take a value before the subcommand: `kubectl -n x get`, `git -C repo log`
_VALUED = {
    "-n",
    "--namespace",
    "--context",
    "--kubeconfig",
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "-H",
    "--host",
}
_GH_GROUPS = {
    "pr",
    "issue",
    "run",
    "release",
    "repo",
    "workflow",
    "search",
    "auth",
    "cache",
    "label",
}
_GH_SAFE = {"view", "list", "checks", "diff", "status", "watch"}
_GH_API_WRITES = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"}
# change state whatever their arguments say
_ALWAYS = frozenset(
    {
        "mkdir",
        "touch",
        "chmod",
        "chown",
        "chgrp",
        "pkill",
        "killall",
        "reboot",
        "shutdown",
        "apt",
        "apt-get",
        "dnf",
        "yum",
        "pip",
        "pip3",
        "npm",
        "pnpm",
        "yarn",
        "uv",
        "cargo",
        "make",
        "tofu",
        "terraform",
        "helm",
        "crontab",
        "useradd",
        "userdel",
        "mount",
        "umount",
    }
)
_SSH_VALUED = set("BbcDEeFIiJLlmOoPpQRSWw")
_COMPOSE_SAFE = {"ps", "logs", "ls", "images", "top", "config", "version"}
_COMPOSE_VALUED = {"-f", "--file", "-p", "--project-name", "--profile", "--env-file"}
_GLAB_SAFE = {"status", "list", "view", "get", "diff"}
# short options of the SQL clients: (query, takes a value, takes none); any other one counts as writing
_SQL_SHORT = {"psql": ("c", "hpUdFPRv", "tAxqXwWaE"), "mysql": ("e", "hPuD", "NBtsvrE")}
_SQL_LONG = {
    *("--tuples-only", "--no-align", "--csv", "--quiet", "--no-psqlrc", "--expanded"),
    *("--batch", "--skip-column-names", "--no-password", "--password"),
}
_SQL_LONG_VALUED = {"--host", "--port", "--username", "--user", "--dbname", "--database"}
_SQLITE_FLAGS = {
    *("-readonly", "-header", "-noheader", "-csv", "-json", "-line", "-column", "-list"),
    *("-table", "-box", "-markdown", "-batch"),
}
_SQL_READS = re.compile(r"\s*(?:select|show|explain|with)\b[^\\;]*(?:;\s*)?\Z", re.I)
_SQL_SHOWS = re.compile(
    r"\s*(?:\\(?:d\w*|l)\+?(?:\s[^\\|]*)?|\.(?:tables|schema|indexes|databases)\b[^\n|]*)\Z"
)
# shortcut: a function that writes under another name counts as reading; upgrade by asking the server
# for a read-only transaction
_SQL_WRITES = re.compile(
    r"\b(?:insert|update|delete|drop|alter|create|truncate|grant|revoke|merge|call|copy|do|into"
    r"|replace|vacuum|reindex|refresh|set|setval|nextval|pg_terminate_backend|pg_cancel_backend"
    r"|pg_reload_conf|pg_rotate_logfile|pg_switch_wal|pg_promote|lo_\w+|dblink\w*|load_extension|writefile)\b",
    re.I,
)
_REDIS_SAFE = frozenset(
    """
    get mget ttl pttl exists type strlen llen lrange scard smembers hget hgetall hlen zcard zrange
    xlen keys scan dbsize info ping
    """.split()
)
# curl's short options that take no value: what follows them in a cluster is another option
_CURL_FLAGS = r"-[aBfgGiIjJkLlMnNOpqRsSvVZ0-9#]*"
# a longer sed or awk program counts as writing: the searches below are quadratic at worst
_MAX_PROGRAM = 4000


def _sed_until(name: str) -> str:
    return rf"(?:\\.|(?!(?P={name}))[^\\])*(?P={name})"


def _sed_address(name: str) -> str:
    return rf"(?:\d+(?:~\d+)?|\$|(?:(?=/)|\\)(?P<{name}>[^\n\\]){_sed_until(name)}[IM]*)"


# one sed command that only edits the output; w, W, e and the w and e flags of s are left unmatched
_SED_COMMAND = re.compile(
    rf"[\s;]*(?:{_sed_address('a')}(?:\s*,\s*(?:[+~]\d+|{_sed_address('b')}))?\s*)?(?:!\s*)*"
    r"(?:\{|(?:[dDgGhHnNpPxzF=}]|[lqQ][ \t]*\d*|[:btT][ \t]*[\w.-]*"
    r"|[aic](?:\\.|[^\\\n])*|[rR#][^\n]*"
    rf"|[sy](?P<s>[^\n\\]){_sed_until('s')}{_sed_until('s')}[gpIiMm\d]*)[ \t]*(?=[;}}#\n]|\Z))",
    re.S,
)
# options that make a printing tool write or run something else
_TURNS_WRITER = {
    "sort": re.compile(r"^(?:-[a-zA-Z]*o|--output|--compress-program)"),
    "date": re.compile(r"^(?:-u?s|--set|\d{8})"),
    "yq": re.compile(r"^(?:-[a-zA-Z]*i|--inplace)"),
    "sed": re.compile(r"^(?:-[a-zA-Z]*[ifl]|--in-place|--file|--line-length$)"),
    "hostname": re.compile(r"^(?:[^-]|-[a-zA-Z]*[Fb]|--file|--boot)"),
    "journalctl": re.compile(
        r"^--(?:vacuum|rotate|flush|sync|relinquish|setup-keys|update-catalog)"
    ),
    "ss": re.compile(r"^(?:-[a-zA-Z]*K|--kill)"),
}
# a subcommand that reads, except with one of these after it
_SUB_WRITES = {("git", "reflog"): {"expire", "delete"}, ("kubectl", "auth"): {"reconcile"}}
# strings and regular expressions of an awk program; a `/` after a value is a division
_AWK_TEXT = re.compile(
    r'"(?:\\.|[^"\\])*"|(?:\A|(?<=[~(,!&|{};\n])|(?<=\bprint))[ \t]*/(?:\\.|[^/\\\n])+/', re.S
)
_AWK_WRITES = re.compile(r"\bsystem\s*\(|@|(?<!\|)\|(?!\|)|\bprintf?\b[^;}\n]*>")


def _awk_writes(args: List[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        if args[i][:2] not in ("-F", "-v"):
            return True  # -f runs a file, -i inplace edits one
        i += 1 if len(args[i]) > 2 else 2
    i += args[i : i + 1] == ["--"]
    if i >= len(args) or len(args[i]) > _MAX_PROGRAM:
        return True
    return bool(_AWK_WRITES.search(_AWK_TEXT.sub('""', args[i])))


def _sed_writes(args: List[str]) -> bool:
    scripts = [
        m.group(1) or "".join(args[i + 1 : i + 2])
        for i, a in enumerate(args)
        if (m := re.match(r"(?:-[nErsuz]*e|--expression(?:=|$))(.*)", a, re.S))
    ]
    scripts = scripts or [a for a in args if not a.startswith("-")][:1]
    for script in scripts:
        if len(script) > _MAX_PROGRAM:
            return True
        while script.strip("; \t\n"):
            command = _SED_COMMAND.match(script)
            if not command:
                return True
            script = script[command.end() :]
    return False


def _sql_reads(cmd: str, args: List[str]) -> bool:
    """True only when every argument is known and every query just reads."""
    queries: List[str] = []
    names: List[str] = []
    rest = iter(args)
    for a in rest:
        if not a.startswith("-"):
            names.append(a)
        elif cmd == "sqlite3":
            if a not in _SQLITE_FLAGS:
                return False
        elif a.startswith("--"):
            name, eq, value = a.partition("=")
            if name in ("--command", "--execute"):
                queries.append(value if eq else next(rest, ""))
            elif name in _SQL_LONG_VALUED:
                if not eq:
                    next(rest, "")
            elif name not in _SQL_LONG:
                return False
        else:
            query, valued, flags = _SQL_SHORT[cmd]
            for at, c in enumerate(a[1:], 2):
                if c == query:
                    queries.append(a[at:] or next(rest, ""))
                elif c in valued:
                    if not a[at:]:
                        next(rest, "")
                elif c in flags:
                    continue
                elif not (cmd == "mysql" and c == "p"):  # -p has its password glued to it
                    return False
                break
    if cmd == "sqlite3":
        queries = names[1:]  # the first name is the database
    return bool(queries) and all(
        _SQL_SHOWS.match(q) or (_SQL_READS.match(q) and not _SQL_WRITES.search(q)) for q in queries
    )


def _subcommand(args: List[str], valued: Any = frozenset(_VALUED)) -> Tuple[str, List[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in valued else 1
    return (args[i], args[i + 1 :]) if i < len(args) else ("", [])


def _remote(cmd: str, args: List[str]) -> Optional[str]:
    """The command run on the other side of ``ssh`` / ``runtime exec``; "" when there is none."""
    if cmd == "ssh":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if len(args[i]) == 2 and args[i][1] in _SSH_VALUED else 1
        return " ".join(args[i + 1 :])
    if cmd.startswith("python") and args[:3] == ["hermes.py", "runtime", "exec"]:
        rest = args[3:]
        return " ".join(rest[rest.index("--") + 1 :] if "--" in rest else rest)
    return None


def _judge(cmd: str, args: List[str]) -> Tuple[bool, bool]:
    """(changes state, reads the user's systems) for one simple command."""
    if cmd in _ALWAYS or cmd.startswith("ansible"):
        return True, False
    if cmd == "kill":
        return args[:1] != ["-0"], False
    if cmd in ("curl", "wget"):
        methods = [
            m.group(1) or (args[i + 1] if i + 1 < len(args) else "")
            for i, a in enumerate(args)
            if (m := re.match(rf"(?:{_CURL_FLAGS}X|--request(?!-)|--method)=?(.*)", a))
        ]
        return any(m.upper() not in ("GET", "HEAD") for m in methods) or any(
            a.startswith(("--post", "--body", "--data", "--form", "--json", "--upload-file"))
            or (
                cmd == "curl"
                and (a.startswith(("--quote", "--config")) or re.match(rf"{_CURL_FLAGS}[dFTQK]", a))
            )
            for a in args
        ), False
    if cmd == "gh":
        group, rest = _subcommand(args, {"-R", "--repo", "--hostname"})
        if group == "api":
            return any(
                a.split("=")[0] in _GH_API_WRITES or re.match(r"-[a-zA-Z]*[XfF]", a) for a in rest
            ), False
        action = _subcommand(rest, {"-R", "--repo"})[0]
        safe = group in _GH_GROUPS and action in _GH_SAFE
        return not safe, safe and group in ("pr", "run", "issue")
    if cmd == "glab":
        group, rest = _subcommand(args, {"-R", "--repo"})
        action = _subcommand(rest, {"-R", "--repo"})[0]
        safe = group in ("ci", "mr", "issue") and action in _GLAB_SAFE
        return not safe, safe
    if cmd == "nc":
        return not any(re.match(r"-[a-zA-Z]*z", a) for a in args), False
    if cmd == "nvidia-smi":
        safe = all(a.startswith(("-L", "-q", "--query", "--format")) for a in args)
        return not safe, safe
    if cmd == "redis-cli":
        safe = _subcommand(args, {"-h", "-p", "-n", "-a", "-u"})[0].lower() in _REDIS_SAFE
        return not safe, safe
    if cmd in ("psql", "mysql", "sqlite3"):
        safe = _sql_reads(cmd, args)
        return not safe, safe
    if cmd in ("awk", "gawk"):
        return _awk_writes(args), False
    if cmd == "date":  # the date to print is not a clock to set
        shown = re.compile(r"-[uR]*[dfr]|--(?:date|file|reference)")
        args = [a for before, a in zip(["", *args], args) if not shown.fullmatch(before)]
    if cmd in _TURNS_WRITER and any(_TURNS_WRITER[cmd].search(a) for a in args):
        return True, False
    if cmd == "sed":
        return _sed_writes(args), False
    if cmd == "docker-compose":
        safe = _subcommand(args, _COMPOSE_VALUED)[0] in _COMPOSE_SAFE
        return not safe, safe
    if cmd in _SAFE_SUBCOMMANDS:
        sub, rest = _subcommand(args)
        safe = sub in _SAFE_SUBCOMMANDS[cmd] and not (
            _SUB_WRITES.get((cmd, sub), set()) & set(rest[:1])
            or (cmd == "git" and any(re.match(r"--output(?:=|$)", a) for a in rest))
        )
        if sub == "compose" and cmd in ("docker", "podman"):
            safe = _subcommand(rest, _COMPOSE_VALUED)[0] in _COMPOSE_SAFE
        return not safe, safe
    if cmd == "find" and any(
        a.startswith(("-exec", "-ok", "-delete", "-fprint", "-fls")) for a in args
    ):
        return True, False
    return cmd not in _READERS and cmd not in _INERT, cmd in _READERS


def judge(command: str, depth: int = 0) -> Tuple[bool, bool]:
    """(writes or changes state, reads the user's systems) for a whole command line."""
    if depth > MAX_DEPTH:
        return True, False
    plan = shell.parse(command, "/")
    writes = plan.unresolved or bool(
        plan.args or plan.copies or [f for f in plan.files if f != "/dev/null"]
    )
    try:
        tokens, subs = shell.tokenize(shell._strip_heredocs(command)[0])
    except ValueError:
        return True, False
    reads = False
    for sub in subs:
        w, r = judge(sub, depth + 1)
        writes, reads = writes or w, reads or r
    words: List[str] = []
    for i, tok in enumerate(tokens + [shell.Tok("\n", True)]):
        if not tok.op:
            if i == 0 or not tokens[i - 1].op or tokens[i - 1].text in shell._SEPARATORS:
                words.append(tok.text)  # an operand of a redirect is not an argument
            continue
        if tok.text not in shell._SEPARATORS:
            continue
        rest, _ = shell._skip_wrappers(words)
        words = []
        if not rest:
            continue
        cmd, args = shell._name(rest[0]), rest[1:]
        inner = shell._shell_script(args) if cmd in shell._SHELLS else None
        if inner is None:
            inner = _remote(cmd, args)
            if inner == "":
                return True, False  # interactive ssh: anything can happen
        w, r = judge(inner, depth + 1) if inner is not None else _judge(cmd, args)
        writes, reads = writes or w, reads or r
    return writes, reads


def writes(command: str) -> bool:
    return judge(command)[0]


def reads(command: str) -> bool:
    """Reads the user's systems and changes nothing: an answer built on its output has a source."""
    w, r = judge(command)
    return r and not w


if __name__ == "__main__":
    for c in (
        "kubectl -n x get pods",
        "ssh root@h 'df -h /x'",
        "python3 hermes.py runtime exec -- sh -c 'cat /x'",
        "echo ok\ncat /etc/os-release",
        "gh pr checks 8",
        "git -C repo diff --stat",
    ):
        assert reads(c), c
    for c in (
        "grep foo a.py > out.txt",
        "cat > n <<EOF\nx\nEOF",
        "ssh root@h 'systemctl restart nginx'",
        "ls",
        "kubectl apply -f a.yml",
        "echo 'cat x'",
        "curl -s -X POST http://x",
        "ssh h",
    ):
        assert not reads(c), c
    for c in (
        "for i in $(seq 1 5); do kill 1; sleep 2; done",
        "date > /tmp/x",
        "sudo systemctl restart foo",
        "gh pr merge 12",
        "echo $(rm -rf x)",
        "bash -c 'git push'",
    ):
        assert writes(c), c
    for c in (
        "while kill -0 1 2>/dev/null; do sleep 2; done",
        "pgrep -f 'cargo build' > /dev/null || break",
        "echo 'git push; rm -fr /'",
        "kubectl get pods 2>&1 | grep Running",
    ):
        assert not writes(c), c
    print("ok")
