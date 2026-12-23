"""The commit, push and PR gate at the moment gh or git runs: arguments expanded, real folder.

Install on the terminal host, where ~/.local/bin comes before /usr/bin in PATH:

    python3 plugins/regula/shim.py install <review status> <acceptance status>

Turn off: rm ~/.local/bin/gh ~/.local/bin/git
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

HERE = Path(__file__).resolve().parent
VALUED = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--attr-source",
}
API_VALUED = {
    "X": "--method",
    "f": "--raw-field",
    "F": "--field",
    "H": "--header",
    "q": "--jq",
    "t": "--template",
    "p": "--preview",
}
API_LONG = {*API_VALUED.values(), "--input", "--cache", "--hostname"}
# strings and comments of a GraphQL query
GRAPHQL_TEXT = re.compile(r'"""(?:\\"""|.)*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*', re.S)
GRAPHQL_PR = re.compile(
    r"\b(?:(?:merge|create|enqueue|revert)PullRequest|enablePullRequestAutoMerge)\b"
)


def _out(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def _git(real: str, args: list[str]) -> tuple[list[str], str]:
    """The git options before the subcommand, and the command git will run, aliases resolved."""
    seen = set()
    while True:
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in VALUED else 1
        opts, sub, rest = args[:i], args[i : i + 1], args[i + 1 :]
        if not sub or sub[0] in ("commit", "push"):
            return opts, shlex.join(["git", *args])
        alias = _out(real, *opts, "config", "--get", "alias." + sub[0])
        if alias.startswith("!"):
            given = shlex.join(rest)
            return opts, alias[1:].replace('"$@"', given) + " " + given
        # git itself refuses an alias loop
        if not alias or sub[0] in seen:
            return opts, ""
        seen.add(sub[0])
        args = [*opts, *shlex.split(alias), *rest]


def _alias(real: str, args: list[str]) -> list[str] | None:
    """args with a gh alias expanded as gh does; None when the alias cannot be read."""
    for line in _out(real, "alias", "list").splitlines():
        key, _, value = line.partition(": ")
        words = key.rstrip(":").split()
        if line[:1].isspace() or not words or args[: len(words)] != words:
            continue
        # the list is YAML: a value may be quoted or start a block
        if value[:1] in ("", "|", ">"):
            return None
        if value[0] == "'":
            value = value[1:-1].replace("''", "'")
        elif value[0] == '"':
            value = json.loads(value)
        if value.startswith("!"):
            # a shell alias finds this wrapper again through PATH
            return args
        extra = []
        for i, arg in enumerate(args[len(words) :], 1):
            if "$" in value:
                value = value.replace(f"${i}", arg)
            else:
                extra.append(arg)
        return [*shlex.split(value), *extra]
    return args


def _api(args: list[str]) -> str | None:
    """The refusal for a `gh api` call that opens or merges a PR."""
    plain: list[str] = []
    got: list[tuple[str, str]] = []
    rest = iter(args)
    for t in rest:
        if t == "--":
            plain += rest
        elif t.startswith("--"):
            name, eq, value = t.partition("=")
            got.append((name, value if eq or name not in API_LONG else next(rest, "")))
        elif t.startswith("-") and t != "-":
            for i, c in enumerate(t[1:], 2):
                if c in API_VALUED:
                    got.append((API_VALUED[c], t[i:].removeprefix("=") or next(rest, "")))
                    break
        else:
            plain.append(t)
    path = re.sub("/+", "/", unquote(urlsplit("".join(plain[:1])).path)).strip("/")
    refusal = (
        "regula: PR blocked: use gh pr create or gh pr merge, which this gate checks, not gh api"
    )
    if path.split("/")[-1] != "graphql":
        sends = any(name in ("--raw-field", "--field", "--input") for name, _ in got)
        methods = [value for name, value in got if name == "--method"]
        method = methods[-1] if methods else "POST" if sends else "GET"
        opens = re.search(r"(?:^|/)pulls(?:/\d+/merge)?$", path) and method.upper() != "GET"
        return refusal if opens else None
    for name, value in got:
        key, _, query = value.partition("=")
        if name == "--input":
            file = value
        elif name in ("--raw-field", "--field") and key == "query":
            file = query[1:] if name == "--field" and query.startswith("@") else ""
        else:
            continue
        if file:
            # a pipe can be read only once, and gh needs it
            if not Path(file).is_file():
                return (
                    "regula: PR blocked: this gate reads a GraphQL query only from an argument or a "
                    f"regular file, not from {'stdin' if file == '-' else file}"
                )
            query = Path(file).read_text()
        if name == "--input":
            try:
                query = str(json.loads(query)["query"])
            except (ValueError, KeyError, TypeError):
                pass
        if GRAPHQL_PR.search(GRAPHQL_TEXT.sub(" ", query)):
            return refusal
    return None


def _run(cmd: str, timeout: int) -> tuple[int, str]:
    r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + r.stderr


def check(real: str, name: str, args: list[str]) -> str | None:
    if name == "git":
        opts, text = _git(real, args)
        if not text:
            return None
    sys.path.insert(0, str(HERE))
    import gate
    import project

    conf = json.loads((HERE / "shim.json").read_text())
    project.setting = lambda key, default=None: conf.get(key) or default
    # the gate's own gh and git calls must not come back here; formatters stay reachable
    path = os.environ.get("PATH", "")  # process env
    os.environ["PATH"] = os.path.dirname(real) + ":" + path  # process env
    if name == "git":
        # --git-dir and --work-tree may name two clones: one has the index and history, one the files
        folder, base = os.path.split(_out(real, *opts, "rev-parse", "--absolute-git-dir"))
        places = [_out(real, *opts, "rev-parse", "--show-toplevel")]
        if base == ".git":
            places.append(_out(real, "-C", folder, "rev-parse", "--show-toplevel"))
    else:
        places = [os.getcwd()]
        words, repo = gate._gh(["gh", *args])
        if words[1:2] != ["api"] and not (words[1:2] == ["pr"] and "".join(words[2:3]) in gate._PR):
            expanded = _alias(real, words[1:])
            if expanded is None:
                return (
                    f"regula: PR blocked: this gate cannot read the gh alias {words[1]}; run the "
                    "command it stands for"
                )
            words, named = gate._gh(["gh", *expanded])
            repo = named or repo
        if words[1:2] == ["api"]:
            return _api(words[2:])
        text = shlex.join(words)
        repo = repo or os.environ.get("GH_REPO")  # process env
        if repo and not gate._pr_args(text)["repo"]:
            text = shlex.join([*words[:3], "--repo", repo, *words[3:]])
    # who signs a verdict is not known here, so commit statuses stay with the hook
    kinds = [k for k in gate.kinds(text) if k != "status"]
    if not kinds:
        return None
    if refusal := gate.unreadable(text):
        return refusal
    for where in filter(None, dict.fromkeys(places)):
        found = project.load(_run, where)
        if found is None:
            if "pr" in kinds:
                return "regula: PR blocked: this gate checks the verdicts in a clone; run it inside one"
            continue
        for kind in kinds:
            if refusal := gate.check(kind, text, _run, found, where):
                return refusal
    return None


def install(review: str, acceptance: str) -> None:
    home = Path.home() / ".local/share/regula-shim"
    links = [Path.home() / ".local/bin" / n for n in ("gh", "git")]
    for link in links:
        ours = link.resolve() == (home / "shim.sh").resolve()
        if (link.exists() or link.is_symlink()) and not ours:
            sys.exit(f"{link} exists and is not this wrapper")
    new = home.with_name("regula-shim.new")
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    for f in ("shim.sh", "shim.py", "gate.py", "project.py"):
        shutil.copy(HERE / f, new / f)
    shutil.copytree(HERE / "fundamentum", new / "fundamentum")
    (new / "shim.sh").chmod(0o755)
    conf = {"REGULA_REVIEW_STATUS": review, "REGULA_ACCEPTANCE_STATUS": acceptance}
    for key in ("REGULA_AGENT_DIR", "REGULA_OWNERS"):
        conf[key] = os.environ.get(key, "")  # process env
    (new / "shim.json").write_text(json.dumps(conf))
    # while the folder is swapped the links dangle and PATH falls through to the real programs
    shutil.rmtree(home, ignore_errors=True)
    new.rename(home)
    for link in links:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(home / "shim.sh")
        print(link, "->", home / "shim.sh")


if __name__ == "__main__":
    if sys.argv[1:2] == ["install"] and len(sys.argv) == 4:
        install(*sys.argv[2:])
    elif sys.argv[1:2] == ["check"] and len(sys.argv) > 4:
        try:
            refusal = check(sys.argv[2], sys.argv[3], sys.argv[4:])
        except Exception as exc:
            refusal = f"regula: could not evaluate the gate ({type(exc).__name__}: {exc})"
        sys.exit(refusal)
    else:
        sys.exit(__doc__)
