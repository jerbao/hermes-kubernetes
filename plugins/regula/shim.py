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

HERE = Path(__file__).resolve().parent
VALUED = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}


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
            return opts, alias[1:] + " " + shlex.join(rest)
        # git itself refuses an alias loop
        if not alias or sub[0] in seen:
            return opts, ""
        seen.add(sub[0])
        args = [*opts, *shlex.split(alias), *rest]


def _gh(real: str, args: list[str]) -> list[str]:
    if args[0] not in ("pr", "api") and not args[0].startswith("-"):
        for line in _out(real, "alias", "list").splitlines():
            key, _, value = line.partition(":")
            words = key.split()
            if words and args[: len(words)] == words:
                return [*shlex.split(value), *args[len(words) :]]
    return args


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
        where = _out(real, *opts, "rev-parse", "--show-toplevel")
    else:
        args, where = _gh(real, args), os.getcwd()
        words = gate._gh(["gh", *args])[0]
        joined = " ".join(args)
        if words[1:2] == ["api"] and "graphql" in words:
            for m in re.finditer(r"(?:=@|--input[ =])(\S+)", joined):
                if m[1] == "-":
                    return "regula: PR blocked: this gate cannot read a GraphQL query from stdin; pass it as an argument or a file"
                joined += " " + Path(m[1]).read_text()
        if words[1:2] == ["api"] and (
            (gate._writes(words) and re.search(r"/pulls(/\d+/merge)?/?(\?\S*)?(\s|$)", joined))
            or ("graphql" in words and re.search(r"\b(merge|create)PullRequest\b", joined))
        ):
            return "regula: PR blocked: use gh pr create or gh pr merge, which this gate checks, not gh api"
        repo = os.environ.get("GH_REPO")  # process env
        if repo and not gate._pr_args(shlex.join(["gh", *args]))["repo"]:
            args = [*args, "--repo", repo]
        text = shlex.join(["gh", *args])
    # who signs a verdict is not known here, so commit statuses stay with the hook
    kinds = [k for k in gate.kinds(text) if k != "status"]
    if not kinds or not where:
        return None
    found = project.load(_run, where)
    if found is None:
        return None
    return next((got for k in kinds if (got := gate.check(k, text, _run, found, where))), None)


def install(review: str, acceptance: str) -> None:
    home = Path.home() / ".local/share/regula-shim"
    links = [Path.home() / ".local/bin" / n for n in ("gh", "git")]
    for link in links:
        if (link.exists() or link.is_symlink()) and link.resolve() != home / "shim.sh":
            sys.exit(f"{link} exists and is not this wrapper")
    new = home.with_name("regula-shim.new")
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    for f in ("shim.sh", "shim.py", "gate.py", "project.py"):
        shutil.copy(HERE / f, new / f)
    shutil.copytree(HERE / "fundamentum", new / "fundamentum")
    (new / "shim.sh").chmod(0o755)
    (new / "shim.json").write_text(
        json.dumps({"REGULA_REVIEW_STATUS": review, "REGULA_ACCEPTANCE_STATUS": acceptance})
    )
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
