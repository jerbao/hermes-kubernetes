"""What a shell command does besides printing: writes, changes remote state, or reads the user's systems.

The command is tokenized by ``fundamentum.shell`` (quotes, ``$(...)``, ``bash -c``, wrappers such as
``sudo`` and ``timeout``), and each simple command is judged by its name and subcommand. Files a
command writes come from ``shell.parse``. Commands run elsewhere are judged by their inner command:
``ssh host '...'`` and ``python3 hermes.py runtime exec -- ...``. A command it cannot read counts as
writing, never as reading.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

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
_CURL_SENDS = {
    "-d",
    "--data",
    "--data-raw",
    "--data-binary",
    "--data-urlencode",
    "--json",
    "-F",
    "--form",
    "-T",
    "--upload-file",
}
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


def _subcommand(args: List[str]) -> Tuple[str, List[str]]:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in _VALUED else 1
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
        method = next(
            (args[i + 1] for i, a in enumerate(args[:-1]) if a in ("-X", "--request")), "GET"
        )
        return method.upper() != "GET" or any(
            a.split("=")[0] in _CURL_SENDS or a.startswith("--post") for a in args
        ), False
    if cmd == "gh":
        group, rest = _subcommand(args)
        if group == "api":
            return any(a.split("=")[0] in _GH_API_WRITES for a in rest), False
        action = _subcommand(rest)[0]
        safe = group in _GH_GROUPS and action in _GH_SAFE
        return not safe, safe and group in ("pr", "run", "issue")
    if cmd in _SAFE_SUBCOMMANDS:
        sub = _subcommand(args)[0]
        safe = sub in _SAFE_SUBCOMMANDS[cmd]
        return not safe, safe
    return False, cmd in _READERS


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
