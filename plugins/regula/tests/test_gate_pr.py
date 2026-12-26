"""regula: gate.kind / gate.check for PRs, with real git repos and a fake `gh` on PATH."""

import json
import os
import posixpath
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import gate  # noqa: E402
import project  # noqa: E402

INFRA = "regula: could not evaluate"

FAKE_GH = f"""#!{sys.executable}
import json, os, re, sys
f = json.load(open(os.environ["GH_FIXTURE"]))
a = sys.argv[1:]
open(os.environ["GH_LOG"], "a").write(json.dumps(a) + "\\n")
repo = ""
while "-R" in a or "--repo" in a:
    i = a.index("-R" if "-R" in a else "--repo")
    repo = a[i + 1]
    del a[i:i + 2]
if a[:2] == ["pr", "view"]:
    print(json.dumps(f["pr"].get(repo + "#" + a[2]) or f["pr"][a[2]]))
    sys.exit(0)
if a[:2] == ["api", "graphql"] and any("repositoryOwner(" in t for t in a):
    # fork lookup: the login travels only in the raw variable `w`; a null parent is an empty @tsv field
    q = next(t for t in a if t.startswith("query="))
    w = [t[2:] for i, t in enumerate(a) if t.startswith("w=") and a[i - 1] == "-f"]
    jq = a[a.index("--jq") + 1] if "--jq" in a else ""
    wanted = ("$w:String!", "repositoryOwner(login:$w)", "isFork:true", "ownerAffiliations:OWNER")
    if "--paginate" in a and len(w) == 1 and all(s in q for s in wanted):
        if "[.parent.nameWithOwner, .nameWithOwner] | @tsv" in jq:
            default = {{u: [["Up/repo", u + "/repo"]] for u in ("mallory", "jerbao")}}
            for parent, full in f.get("forks", default).get(w[0].lower(), []):
                print((parent or "") + "\\t" + full)
            sys.exit(0)
    sys.stderr.write("unexpected fork lookup: %r" % (a,))
    sys.exit(1)
if a[:2] == ["api", "graphql"]:
    if f.get("graphql_reply"):
        print(json.dumps(f["graphql_reply"]))
        sys.exit(f.get("graphql_exit", 0))
    q = next(t for t in a if t.startswith("query="))
    repo = {{}}
    for i, oid in enumerate(re.findall(r'c\\d+:object\\(oid:"([0-9a-f]{{40}})"\\)', q)):
        if oid in f.get("absent", []):
            repo["c%d" % i] = None
        else:
            ctxs = [{{"context": s["context"], "state": s["state"].upper()}} for s in f["statuses"].get(oid, [])]
            repo["c%d" % i] = {{"status": {{"contexts": ctxs}} if ctxs else None}}
    print(json.dumps({{"data": {{"repository": repo}}}}))
    sys.exit(0)
if a[:1] == ["api"] and a[2:] == ["--jq", ".full_name"]:
    print(a[1].removeprefix("repos/"))
    sys.exit(0)
sys.stderr.write("unexpected gh call: %r" % (a,))
sys.exit(1)
"""


def git(root, *args):
    r = subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=_env(root)
    )
    return r.stdout.strip()


def _env(root):
    tmp = Path(root).parent
    return {
        **os.environ,
        "PATH": os.pathsep.join(
            [str(tmp / "bin"), os.path.dirname(sys.executable), os.environ["PATH"]]
        ),
        "GH_FIXTURE": str(tmp / "gh.json"),
        "GH_LOG": str(tmp / "gh.log"),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }


def write(root, files):
    for name, text in files.items():
        p = Path(root) / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def mkrepo(tmp_path, files=None, bare=True, url=None):
    """tmp_path/work: main with `files`; origin = bare repo (pushed, origin/HEAD set) or `url` or none."""
    root = tmp_path / "work"
    (tmp_path / "bin").mkdir(exist_ok=True)
    gh = tmp_path / "bin" / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (tmp_path / "gh.json").write_text(json.dumps({"statuses": {}, "pr": {}}))
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    write(root, files or {"README.md": "x\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    if bare:
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        git(root, "remote", "add", "origin", str(origin))
        git(root, "push", "-q", "-u", "origin", "main")
        git(root, "remote", "set-head", "origin", "main")
    elif url:
        git(root, "remote", "add", "origin", url)
    return root


def commit(root, files, msg="c"):
    write(root, files)
    git(root, "add", "-A")
    git(root, "commit", "-qm", msg)
    return git(root, "rev-parse", "HEAD")


def feature(tmp_path, files, files_main=None):
    root = mkrepo(tmp_path, files_main)
    git(root, "checkout", "-q", "-b", "feat")
    sha = commit(root, files)
    git(root, "push", "-q", "origin", "feat")
    return root, sha


def statuses(root, sha, **ctx):
    p = Path(root).parent / "gh.json"
    f = json.loads(p.read_text())
    f["statuses"][sha] = [
        {"context": f"regula/{ {'reviewer': 'review', 'acceptor': 'acceptance'}[k] }", "state": v}
        for k, v in ctx.items()
    ]
    p.write_text(json.dumps(f))


class Run:
    def __init__(self, root):
        self.root, self.calls = root, []

    def __call__(self, command, timeout):
        self.calls.append(command)
        r = subprocess.run(
            command,
            shell=True,
            cwd=self.root,
            env=_env(self.root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return r.returncode, r.stdout


def found(root, agent_dir=".nyra", files=None):
    return project.Project(str(root), agent_dir, files or {}, False)


def pr(root, command="gh pr create --fill", **kw):
    run = Run(root)
    msg = gate.check("pr", command, run, found(root, **kw))
    assert len(run.calls) == 1
    return msg


CODE = {"internal/x.go": "package x\n"}


def test_tip_with_reviewer_and_acceptor_success_allows(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root) is None


def test_no_reviewer_blocks_citing_status_and_short_sha(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, acceptor="success")
    msg = pr(root)
    assert msg and "regula/review" in msg and sha[:7] in msg and not msg.startswith(INFRA)


def test_reviewer_failure_blocks(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="failure", acceptor="success")
    msg = pr(root)
    assert msg and "regula/review" in msg and sha[:7] in msg


def test_no_acceptor_blocks_and_does_not_cite_reviewer_ok(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg and sha[:7] in msg


def test_acceptor_failure_blocks(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="failure")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_status_only_on_previous_commit_blocks(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    new = commit(root, {"internal/y.go": "package y\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg and new[:7] in msg


def test_docs_only_diff_allows_without_status(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "notes.rst": "n\n", "docs/guia.md": "g\n"})
    assert pr(root) is None


def test_requirements_txt_only_diff_requires_reviewer(tmp_path):
    root, _ = feature(tmp_path, {"requirements.txt": "x==1\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_code_only_diff_inside_docs_requires_reviewer(tmp_path):
    root, _ = feature(tmp_path, {"docs/x.py": "x = 1\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_markdown_and_rst_only_diff_allows_without_status(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "docs/guia.md": "g\n", "docs/ref.rst": "r\n"})
    assert pr(root) is None


def test_docs_plus_code_requires_status(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "internal/x.go": "package x\n"})
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_gate_glob_without_match_waives_acceptor_but_requires_reviewer(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {".nyra/homologacao.md": "# H\ngate: cmd/** deploy/**\n"})
    git(root, "add", "-A")
    git(root, "commit", "-qm", "h")
    sha = git(root, "rev-parse", "HEAD")
    statuses(root, sha, reviewer="success")
    assert pr(root) is None
    statuses(root, sha)
    msg = pr(root)
    assert msg and "regula/review" in msg


def test_gate_glob_with_match_requires_acceptor(tmp_path):
    root, _ = feature(
        tmp_path,
        {"cmd/main.go": "package main\n", ".nyra/homologacao.md": "gate: cmd/** deploy/**\n"},
    )
    sha = git(root, "rev-parse", "HEAD")
    statuses(root, sha, reviewer="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg and "regula/review" not in msg


def test_no_gate_line_with_code_requires_acceptor(tmp_path):
    root, _ = feature(tmp_path, {**CODE, ".nyra/homologacao.md": "# so notas\n"})
    sha = git(root, "rev-parse", "HEAD")
    statuses(root, sha, reviewer="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_no_acceptance_file_with_code_requires_acceptor(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success")
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_pr_merge_uses_headrefoid_and_base_from_gh_not_the_local_branch(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    git(root, "checkout", "-q", "main")
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d["pr"]["5"] = {"headRefOid": sha, "baseRefName": "main"}
    f.write_text(json.dumps(d))
    assert pr(root, "gh pr merge 5 --squash") is None
    d["statuses"][sha] = [{"context": "regula/review", "state": "success"}]
    f.write_text(json.dumps(d))
    msg = pr(root, "gh pr merge 5 --squash")
    assert msg and "regula/acceptance" in msg and sha[:7] in msg


def test_runner_with_nonzero_exit_blocks_with_infra_prefix(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = gate.check("pr", "gh pr create", lambda c, t: (1, "REGULA-GATE {}"), found(root))
    assert msg and msg.startswith(INFRA)


def test_output_without_nyra_gate_line_blocks_with_infra_prefix(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = gate.check("pr", "gh pr create", lambda c, t: (0, "lixo\n"), found(root))
    assert msg and msg.startswith(INFRA)


def test_nyra_gate_line_with_invalid_json_blocks_with_infra_prefix(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = gate.check("pr", "gh pr create", lambda c, t: (0, "REGULA-GATE {not json\n"), found(root))
    assert msg and msg.startswith(INFRA)


def test_kind_pr():
    assert gate.kind("gh pr create --fill") == "pr"
    assert gate.kind("cd x && gh pr merge 3 --squash") == "pr"


def test_kind_not_pr():
    assert gate.kind("gh pr view 3") is None
    assert gate.kind('echo "gh pr merge"') is None
    assert gate.kind("git log") is None


def test_kind_status():
    cmd = "gh api -X POST repos/a/b/statuses/s -f context=regula/review -f state=success"
    assert gate.kind(cmd) == "status"


def test_kind_commit_e_push():
    assert gate.kind("git commit -m x") == "commit"
    assert gate.kind("git -C r commit") == "commit"
    assert gate.kind("git hermes-commit -m x") == "commit"
    assert gate.kind("git push origin b") == "push"


def test_reviewer_or_acceptor_status_is_blocked(tmp_path):
    root = mkrepo(tmp_path)
    for ctx in ("regula/review", "regula/acceptance"):
        cmd = f"gh api -X POST repos/a/b/statuses/s -f state=success -f context={ctx}"
        msg = gate.check("status", cmd, Run(root), found(root))
        assert msg and "only the reviewer and the acceptance tester sign" in msg


def test_status_of_another_context_allows(tmp_path):
    root = mkrepo(tmp_path)
    cmd = "gh api -X POST repos/a/b/statuses/s -f state=success -f context=ci/build"
    assert gate.check("status", cmd, Run(root), found(root)) is None


def test_kind_pr_with_repo_before_or_after_pr():
    for cmd in ("gh -R o/r pr merge 3", "gh --repo o/r pr create", "gh pr --repo o/r merge 3"):
        assert gate.kind(cmd) == "pr", cmd


def test_kinds_inside_if_braces_negation_and_for():
    assert "push" in gate.kinds("if true; then git push; fi")
    assert "push" in gate.kinds("{ git push; }")
    assert "push" in gate.kinds("! git push")
    assert "commit" in gate.kinds("for x in a; do git commit -m x; done")


def test_kinds_inside_shell_c_and_eval():
    assert "pr" in gate.kinds('bash -c "gh pr create"')
    assert "push" in gate.kinds("sh -c 'git push'")
    assert "commit" in gate.kinds('bash -lc "git commit -m x"')
    assert "pr" in gate.kinds("eval gh pr merge 1")


def test_kinds_quoted_text_and_reads_stay_none():
    for cmd in ('echo "gh pr merge"', 'grep "git push" f', "gh pr view 3", "git log"):
        assert gate.kind(cmd) is None, cmd


def test_status_via_input_with_unknown_context_blocks(tmp_path):
    root = mkrepo(tmp_path)
    cmd = "gh api repos/o/r/statuses/abc --input f.json"
    msg = gate.check("status", cmd, Run(root), found(root))
    assert msg and "only the reviewer and the acceptance tester sign" in msg


def test_status_with_literal_context_of_another_name_allows(tmp_path):
    root = mkrepo(tmp_path)
    cmd = "gh api repos/o/r/statuses/abc -f context=ci/build -f state=success"
    assert gate.check("status", cmd, Run(root), found(root)) is None
    assert gate.kind(cmd) == "status"


def test_pr_merge_with_R_forwards_repo_to_pr_view_and_the_api(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    git(root, "checkout", "-q", "main")
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d["pr"]["5"] = {"headRefOid": sha, "baseRefName": "main"}
    f.write_text(json.dumps(d))
    assert pr(root, "gh pr merge -R o/r 5 --squash") is None
    calls = [json.loads(l) for l in (tmp_path / "gh.log").read_text().splitlines()]

    def has_repo(c):
        return any(c[i : i + 2] in (["--repo", "o/r"], ["-R", "o/r"]) for i in range(len(c)))

    assert [c for c in calls if c[0] == "pr" and not has_repo(c)] == []
    # `gh api` does not accept -R: the repo goes in -f o=/n=
    assert _queried_repos(tmp_path) == {("o", "r")}
    assert any(c[0] == "pr" for c in calls)


def test_status_with_variable_or_backtick_context_blocks_without_runner():
    for cmd in (
        'gh api repos/o/r/statuses/abc -f context="$C" -f state=success',
        "gh api repos/o/r/statuses/abc -f context=`cat f` -f state=success",
    ):
        msg = gate.check("status", cmd, None, None)
        assert msg and "only the reviewer and the acceptance tester sign" in msg, cmd


def test_gh_api_read_does_not_block():
    for cmd in ("gh api repos/o/r/statuses/abc", "gh api repos/o/r/commits/abc/status"):
        assert "status" not in gate.kinds(cmd), cmd


def test_gh_api_write_to_statuses_and_status():
    for flag in (
        "-X POST",
        "--method POST",
        "-f a=b",
        "-F a=b",
        "--field a=b",
        "--raw-field a=b",
        "--input f.json",
    ):
        assert "status" in gate.kinds(f"gh api {flag} repos/o/r/statuses/abc"), flag


def test_kinds_finds_the_command_behind_wrappers():
    for cmd in (
        'sudo -u x bash -c "git push"',
        "timeout 60 git push",
        "timeout -s KILL 5 git push",
        "nice git push",
        "nice -n 5 git push",
        "xargs -n1 git push",
        "env -i A=1 git push",
    ):
        assert "push" in gate.kinds(cmd), cmd


def _api_graphql(tmp_path, forks):
    calls = [json.loads(l) for l in (tmp_path / "gh.log").read_text().splitlines()]
    return [
        c
        for c in calls
        if c[:2] == ["api", "graphql"] and any("repositoryOwner(" in t for t in c) == forks
    ]


def _graphql_calls(tmp_path):
    """Status queries only."""
    return _api_graphql(tmp_path, forks=False)


def _looked_up_owners(tmp_path):
    """Logins of the fork lookups, each passed as `-f w=` and absent from the query and jq text."""
    owners = []
    for c in _api_graphql(tmp_path, forks=True):
        i = next(i for i, t in enumerate(c) if t.startswith("w="))
        who = c[i][2:]
        assert c[i - 1] == "-f"
        assert who not in next(t for t in c if t.startswith("query="))
        assert who not in c[c.index("--jq") + 1]
        owners.append(who)
    return owners


def _queried_repos(tmp_path):
    return {
        (next(t[2:] for t in c if t.startswith("o=")), next(t[2:] for t in c if t.startswith("n=")))
        for c in _graphql_calls(tmp_path)
    }


def _fixture(tmp_path, **kv):
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d.update(kv)
    f.write_text(json.dumps(d))


def test_pr_create_with_fork_head_queries_status_in_the_fork_repo(tmp_path):
    for i, head in enumerate(("--head jerbao:x", "--head=jerbao:x")):
        d = tmp_path / str(i)
        d.mkdir()
        root, sha = feature(d, CODE)
        cmd = f"gh pr create -R Up/repo {head} --fill"
        assert "missing" in pr(root, cmd)
        statuses(root, sha, reviewer="success", acceptor="success")
        assert pr(root, cmd) is None
        assert _queried_repos(d) == {("jerbao", "repo")}
        assert _looked_up_owners(d) == ["jerbao", "jerbao"]


def test_pr_create_head_cannot_inject_into_the_fork_lookup(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    res = pr(root, "gh pr create -R Up/repo --head '\\(.owner.login):x' --fill")
    assert "no fork of this repo owned by" in res
    assert ("mallory", "repo") not in _queried_repos(tmp_path)
    assert not _graphql_calls(tmp_path)
    assert _looked_up_owners(tmp_path) == ["\\(.owner.login)"]


def test_pr_create_fork_owner_matches_case_insensitively(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create -R Up/repo --head JERBAO:x --fill") is None
    assert _queried_repos(tmp_path) == {("jerbao", "repo")}


def test_pr_create_fork_owner_must_match_whole_login(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert "no fork of this repo owned by jerba" in pr(
        root, "gh pr create -R Up/repo --head jerba:x --fill"
    )
    assert not _graphql_calls(tmp_path)


def test_pr_create_with_head_owned_by_the_base_owner_reads_the_base_repo_and_skips_forks(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create -R Up/repo --head UP:x --fill") is None
    assert _queried_repos(tmp_path) == {("Up", "repo")}
    calls = [json.loads(line) for line in (tmp_path / "gh.log").read_text().splitlines()]
    assert not any("--paginate" in c for c in calls)


def pr_from_forks(tmp_path, *forks):
    """`gh pr create --head jerbao:x` on Up/repo, jerbao owning `forks` as (parent, name) pairs."""
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    _fixture(tmp_path, forks={"jerbao": forks})
    return pr(root, "gh pr create -R Up/repo --head jerbao:x --fill")


def test_pr_create_fork_of_another_repo_with_the_same_name_is_refused(tmp_path):
    res = pr_from_forks(tmp_path, ("Other/repo", "jerbao/repo"))
    assert "no fork of this repo owned by jerbao" in res
    assert not _graphql_calls(tmp_path)


def test_pr_create_picks_the_owned_fork_whose_parent_is_this_repo(tmp_path):
    forks = [("Other/repo", "jerbao/repo"), ("Up/tool", "jerbao/tool"), ("Up/repo", "jerbao/new")]
    assert pr_from_forks(tmp_path, *forks) is None
    assert _queried_repos(tmp_path) == {("jerbao", "new")}


def test_pr_create_fork_parent_matches_case_insensitively(tmp_path):
    assert pr_from_forks(tmp_path, ("uP/REPO", "jerbao/repo")) is None
    assert _queried_repos(tmp_path) == {("jerbao", "repo")}


def test_pr_create_fork_with_null_parent_is_skipped(tmp_path):
    assert pr_from_forks(tmp_path, (None, "jerbao/orphan"), ("Up/repo", "jerbao/repo")) is None
    assert _queried_repos(tmp_path) == {("jerbao", "repo")}


def test_pr_create_only_fork_with_null_parent_is_refused(tmp_path):
    res = pr_from_forks(tmp_path, (None, "jerbao/orphan"))
    assert "no fork of this repo owned by jerbao" in res
    assert not _graphql_calls(tmp_path)


def test_pr_create_with_head_without_owner_stays_in_upstream_repos(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create -R Up/repo --head x --fill") is None
    assert _queried_repos(tmp_path) == {("Up", "repo")}


def inherited(tmp_path, before, after, tip=None, **ancestor):
    """Ancestor with verdicts (default: both success) and a tip that only has `after`."""
    root, old = feature(tmp_path, before)
    statuses(root, old, **(ancestor or {"reviewer": "success", "acceptor": "success"}))
    tip_sha = commit(root, after)
    if tip:
        statuses(root, tip_sha, **tip)
    return root, old, tip_sha


def test_py_formatting_only_inherits(tmp_path):
    root, *_ = inherited(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [\n    1,\n    2,\n]\n"})
    assert pr(root) is None


def test_py_with_different_logic_blocks(tmp_path):
    root, old, tip = inherited(tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 2\n"})
    msg = pr(root)
    assert msg and "do not carry over" in msg and old[:7] in msg and tip[:7] in msg


def test_new_shortcut_comment_blocks(tmp_path):
    root, *_ = inherited(
        tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 1  # " + "shortcut: no cache, measure first\n"}
    )
    msg = pr(root)
    assert msg and "shortcut" in msg and "do not carry over" not in msg


def test_yaml_true_turning_into_on_blocks(tmp_path):
    root, *_ = inherited(tmp_path, {"c.yaml": "k: true\n"}, {"c.yaml": "k: on\n"})
    msg = pr(root)
    assert msg and "do not carry over" in msg


def test_yaml_only_reformatted_inherits(tmp_path):
    root, *_ = inherited(
        tmp_path, {"c.yaml": "k: [1, 2]\nz: a\n"}, {"c.yaml": "k:\n  - 1\n  - 2\nz:   a\n"}
    )
    assert pr(root) is None


def test_host_python3_without_pyyaml_blocks_inherited_in_yaml(tmp_path):
    root, *_ = inherited(tmp_path, {"c.yaml": "k: [1, 2]\n"}, {"c.yaml": "k:\n  - 1\n  - 2\n"})
    assert pr(root) is None  # with yaml the same pair inherits: only python3 changes below
    py = tmp_path / "bin" / "python3"
    py.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$@"\n'
    )  # -S: no site-packages, hence no yaml
    py.chmod(0o755)
    assert (
        subprocess.run(
            [str(py), "-c", "import yaml"], capture_output=True, env=_env(root)
        ).returncode
        != 0
    )
    msg = pr(root)
    assert msg and "do not carry over" in msg and "c.yaml (ModuleNotFoundError)" in msg, msg


def test_wrapper_quotes_interpreter_path_containing_space(tmp_path):
    link = tmp_path / "a b" / "python"
    link.parent.mkdir()
    link.symlink_to(sys.executable)
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(link))} -S "$@"\n')
    wrapper.chmod(0o755)
    assert (
        subprocess.run([str(wrapper), "-c", "print(1)"], capture_output=True, text=True).stdout
        == "1\n"
    )


def test_json_1_turning_into_1_point_0_blocks(tmp_path):
    root, *_ = inherited(tmp_path, {"c.json": '{"n": 1}\n'}, {"c.json": '{"n": 1.0}\n'})
    msg = pr(root)
    assert msg and "do not carry over" in msg


def test_json_reindented_inherits(tmp_path):
    root, *_ = inherited(
        tmp_path,
        {"c.json": '{"a":1,"b":[1,2]}\n'},
        {"c.json": '{\n  "a": 1,\n  "b": [\n    1,\n    2\n  ]\n}\n'},
    )
    assert pr(root) is None


def test_js_without_reader_blocks_even_without_changing_meaning(tmp_path):
    root, *_ = inherited(tmp_path, {"a.js": "var x = 1;\n"}, {"a.js": "var x = 1;  \n"})
    msg = pr(root)
    assert msg and "do not carry over" in msg


def test_failure_on_tip_with_green_ancestor_blocks(tmp_path):
    root, _, tip = inherited(
        tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"}, tip={"reviewer": "failure"}
    )
    msg = pr(root)
    assert msg and "regula/review (failure)" in msg and tip[:7] in msg


def test_ancestor_with_review_only_does_not_cover_acceptance(tmp_path):
    root, *_ = inherited(
        tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"}, reviewer="success"
    )
    msg = pr(root)
    assert msg and "regula/acceptance" in msg


def test_ancestor_more_than_20_commits_back_is_not_found(tmp_path):
    root, _, _ = inherited(tmp_path, {"a.py": "x = 1\n"}, {"n0.md": "0\n"})
    for i in range(1, 22):
        commit(root, {f"n{i}.md": f"{i}\n"})
    msg = pr(root)
    assert msg and "regula/review (missing)" in msg and "do not carry over" not in msg


def test_md_only_together_with_formatted_py_inherits(tmp_path):
    root, *_ = inherited(
        tmp_path, {"a.py": "x = [1,2]\n", "R.md": "a\n"}, {"a.py": "x = [1, 2]\n", "R.md": "b\n"}
    )
    assert pr(root) is None


def test_go_and_rs_formatting_only_inherit(tmp_path):
    for i, (tool, name, a, b) in enumerate(
        [
            (
                "gofmt",
                "a.go",
                "package x\nvar v = []int{1,2}\n",
                "package x\n\nvar v = []int{1, 2}\n",
            ),
            ("rustfmt", "a.rs", "fn f(){let x=1;}\n", "fn f() {\n    let x = 1;\n}\n"),
        ]
    ):
        if not shutil.which(tool):
            pytest.skip(f"{tool} missing")
        d = tmp_path / str(i)
        d.mkdir()
        root, *_ = inherited(d, {name: a}, {name: b})
        assert pr(root) is None, name


def blocks(tmp_path, before, after, *reasons):
    root, *_ = inherited(tmp_path, before, after)
    msg = pr(root)
    assert msg and "do not carry over" in msg and all(m in msg for m in reasons), msg


def test_yaml_different_resolved_tag_blocks(tmp_path):
    for i, (a, b) in enumerate(
        [("v: 1.10\n", 'v: "1.10"\n'), ("k: on\n", 'k: "on"\n'), ("v: !!str 1\n", "v: 1\n")]
    ):
        d = tmp_path / str(i)
        d.mkdir()
        blocks(d, {"c.yaml": a}, {"c.yaml": b}, "c.yaml (content)")


def test_yaml_anchor_and_flow_to_block_inherits(tmp_path):
    root, *_ = inherited(
        tmp_path, {"c.yaml": "a: &x [1, 2]\nb: *x\n"}, {"c.yaml": "a: &x\n  - 1\n  - 2\nb: *x\n"}
    )
    assert pr(root) is None


def test_chmod_x_without_content_change_blocks(tmp_path):
    root, old = feature(tmp_path, {"a.py": "x = 1\n"})
    statuses(root, old, reviewer="success", acceptor="success")
    git(root, "update-index", "--chmod=+x", "a.py")
    git(root, "commit", "-qm", "chmod")
    msg = pr(root)
    assert msg and "a.py (mode or file type)" in msg


def test_py_new_comments_and_swapped_shebang_block(tmp_path):
    casos = [
        ("x = 1\n", "x = 1  # type: ignore\n"),
        ("x = 1\n", "x = 1  # noqa\n"),
        ("#!/usr/bin/env python3\nx = 1\n", "#!/usr/bin/env python\nx = 1\n"),
    ]
    for i, (a, b) in enumerate(casos):
        d = tmp_path / str(i)
        d.mkdir()
        blocks(d, {"a.py": a}, {"a.py": b}, "a.py (content)")


def test_py_only_space_before_the_comment_inherits(tmp_path):
    root, *_ = inherited(tmp_path, {"a.py": "x = 1 #c\n"}, {"a.py": "x = 1  # c\n"})
    assert pr(root) is None


def test_xml_text_with_spaces_blocks_and_indentation_inherits(tmp_path):
    blocks(tmp_path, {"a.xml": "<a> x </a>\n"}, {"a.xml": "<a>x</a>\n"}, "a.xml (content)")
    d = tmp_path / "ok"
    d.mkdir()
    root, *_ = inherited(d, {"a.xml": "<a><b/></a>\n"}, {"a.xml": "<a>\n  <b/>\n</a>\n"})
    assert pr(root) is None


def test_message_cites_file_and_reason_without_reader(tmp_path):
    blocks(
        tmp_path,
        {"x.js": "var a;\n"},
        {"x.js": "var b;\n"},
        "x.js (no layout-only check for this file type)",
    )


def test_two_ancestors_inherits_from_the_most_recent(tmp_path):
    root, old = feature(tmp_path, {"a.py": "x = 1\n"})
    statuses(root, old, reviewer="success", acceptor="success")
    mid = commit(root, {"a.py": "x = 2\n"})
    statuses(root, mid, reviewer="success", acceptor="success")
    commit(root, {"a.py": "x   =   2\n"})
    assert pr(root) is None


def test_toml_ini_pyi_format_inherits_and_change_blocks(tmp_path):
    pares = [
        ("c.toml", "a = [1,2]\n", "a = [ 1, 2 ]\n", "a = [1,3]\n"),
        ("c.ini", "[s]\nk=1\n", "[s]\nk = 1\n", "[s]\nk = 2\n"),
        (
            "t.pyi",
            "def f(a:int)->int: ...\n",
            "def f(a: int) -> int: ...\n",
            "def f(a: str) -> int: ...\n",
        ),
    ]
    for i, (name, a, igual, other) in enumerate(pares):
        d = tmp_path / f"i{i}"
        d.mkdir()
        root, *_ = inherited(d, {name: a}, {name: igual})
        assert pr(root) is None, name
        d = tmp_path / f"b{i}"
        d.mkdir()
        blocks(d, {name: a}, {name: other}, f"{name} (content)")


def test_a_single_graphql_call_even_with_20_ancestors(tmp_path):
    root, _, _ = inherited(tmp_path, {"a.py": "x = 1\n"}, {"n0.md": "0\n"})
    for i in range(1, 25):
        commit(root, {f"n{i}.md": f"{i}\n"})
    pr(root)
    calls = _graphql_calls(tmp_path)
    assert len(calls) == 1
    q = next(t for t in calls[0] if t.startswith("query="))
    assert q.count("object(oid:") == 20 and "c19:object" in q and "c20:object" not in q
    assert len((tmp_path / "gh.log").read_text().splitlines()) == 1


def test_without_placeholder_repo_goes_with_F_and_with_R_goes_with_f(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root) is None
    c = _graphql_calls(tmp_path)[0]
    assert ["-F", "o={owner}", "-F", "n={repo}"] == [
        c[i]
        for i in (
            c.index("o={owner}") - 1,
            c.index("o={owner}"),
            c.index("n={repo}") - 1,
            c.index("n={repo}"),
        )
    ]


def test_response_with_errors_is_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    _fixture(
        tmp_path,
        graphql_reply={"data": {"repository": None}, "errors": [{"message": "Could not resolve"}]},
        graphql_exit=1,
    )
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_repository_null_without_errors_is_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    _fixture(tmp_path, graphql_reply={"data": {"repository": None}})
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_errors_with_repository_filled_is_still_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    ok = {
        "status": {
            "contexts": [
                {"context": "regula/review", "state": "SUCCESS"},
                {"context": "regula/acceptance", "state": "SUCCESS"},
            ]
        }
    }
    _fixture(
        tmp_path,
        graphql_reply={"data": {"repository": {"c0": ok}}, "errors": [{"message": "partial"}]},
    )
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_tip_missing_in_repo_c0_null_is_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    _fixture(tmp_path, absent=[sha])
    msg = pr(root)
    assert msg and msg.startswith(INFRA)


def test_uppercase_api_state_allows(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root) is None
    ok = {
        "status": {
            "contexts": [
                {"context": "regula/review", "state": "SUCCESS"},
                {"context": "regula/acceptance", "state": "SUCCESS"},
            ]
        }
    }
    _fixture(tmp_path, graphql_reply={"data": {"repository": {"c0": ok}}})
    assert pr(root) is None


def test_pending_state_on_tip_does_not_inherit(tmp_path):
    root, _, tip = inherited(
        tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"}, tip={"reviewer": "pending"}
    )
    msg = pr(root)
    assert msg and "regula/review (pending)" in msg and tip[:7] in msg


def test_null_ancestor_and_no_status_do_not_crash_and_block(tmp_path):
    root, old, tip = inherited(tmp_path, {"a.py": "x = [1,2]\n"}, {"a.py": "x = [1, 2]\n"})
    _fixture(tmp_path, absent=[old])
    msg = pr(root)
    assert msg and "regula/review (missing)" in msg and "do not carry over" not in msg


def _unrun(tmp_path, command):
    run = Run(tmp_path)
    msg = gate.check("pr", command, run, found(tmp_path))
    assert run.calls == []
    assert msg and msg.startswith("regula: PR blocked"), msg
    return msg


@pytest.mark.parametrize(
    "command, field",
    [
        ("gh pr create --repo $R", "--repo"),
        ("gh pr create --repo=$R", "--repo"),
        ("gh pr create -R ${R}", "--repo"),
        ("gh pr create -R $(cat repo)", "--repo"),
        ("gh pr create --base $B", "--base"),
        ("gh pr create --head $H", "--head"),
        ("gh pr create --head me:$H", "--head"),
        ("gh pr create --body-file $F", "--body-file"),
        ("gh pr create -F $D/pr.md", "--body-file"),
        ("gh pr create --template $T", "--template"),
        ("gh pr merge $N -R o/r --merge", "the PR number"),
        ("gh -R $R pr merge 5", "--repo"),
        ("gh pr create -R$R", "--repo"),
        ("gh pr create -B$B", "--base"),
        ("gh pr create -F$F", "--body-file"),
        ('gh pr create -b"$T"', "--body"),
        ('gh pr create -db "$T"', "--body"),
        ('gh pr create --body "${A:-${B}}"', "--body"),
        ("gh pr merge --squash $N", "the PR number"),
        ("bash -c 'gh pr merge $N'", "the PR number"),
        ('gh pr create --title $(date) --body "$T"', "--body"),
        ('gh pr create > $(mktemp) --body "$T"', "--body"),
    ],
)
def test_pr_with_unexpanded_argument_blocks_without_runner(tmp_path, command, field):
    assert f"PR blocked: {field} holds" in _unrun(tmp_path, command)


# unquoted, the variable may hold flags such as --repo
@pytest.mark.parametrize(
    "command", ["gh pr merge 5 $F", "gh pr merge 5 --squash $F", "gh pr create $F"]
)
def test_pr_with_a_bare_variable_blocks_without_runner(tmp_path, command):
    assert "shell variable" in _unrun(tmp_path, command)


@pytest.mark.parametrize("body", ['--body "$T"', '--body "${T}"', '--body="$A $B"'])
def test_pr_create_body_made_only_of_variables_blocks_and_suggests_body_file(tmp_path, body):
    msg = _unrun(tmp_path, f"gh pr create {body}")
    assert "PR blocked: --body holds" in msg and "--body-file" in msg


@pytest.mark.parametrize(
    "command",
    [
        'gh pr create --title "$T"',
        "gh pr create --fill --body 'costs $5 per run'",
        "gh pr create --fill --body 'run `make` then read $R here'",
        "gh pr create --fill > $LOG 2>&1",
        'gh pr merge 5 --merge --body "$T"',
        'gh pr merge 5 --match-head-commit "$SHA"',
        "gh pr create --fill --body '$HOME'",
        'gh pr create --fill --body "\\$HOME"',
        "gh pr create --fill --body $'Resumo'",
        'gh pr create --fill --title "a; gh pr merge 9"',
    ],
)
def test_pr_with_shell_text_the_gate_does_not_read_allows(tmp_path, command):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    _fixture(tmp_path, pr={"5": {"headRefOid": sha, "baseRefName": "main"}})
    assert pr(root, command) is None


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 && gh pr merge 999",
        'gh pr create --fill && gh pr create --body "$T"',
        'gh pr merge 5; X="$(gh pr merge 9)"',
    ],
)
def test_more_than_one_pr_in_a_command_blocks_without_runner(tmp_path, command):
    assert "more than one" in _unrun(tmp_path, command)


@pytest.mark.parametrize(
    "command, expected",
    [
        ("gh pr new --fill", ["pr"]),
        ("bash -e -c 'gh pr merge 5'", ["pr"]),
        ('URL="$(gh pr create --fill)"', ["pr"]),
        ("/usr/bin/gh pr merge 5", ["pr"]),
        ("echo 'gh pr merge 5'", []),
        ("ls # gh pr merge 5", []),
        ("gh pr view $N", []),
        ("cat <<'EOF'\nit's done\nEOF\ngh pr merge 5", ["pr"]),
        ("cat <<'EOF'\nit's done\nEOF\ngit commit -m x", ["commit"]),
        ("cat <<'EOF'\nit's done\nEOF\ngit push", ["push"]),
        ("echo $'it\\'s'; gh pr merge 5", ["pr"]),
        ('gh pr merge 5 "', ["pr"]),
        ("/usr/bin/git push", ["push"]),
        ("(git commit -F - <<EOF)\nbody\nEOF", ["commit"]),
        ('(cat <<EOF)\nhi\nEOF\ngit -c user.name="A B" push', ["push"]),
    ],
)
def test_kinds_of_pr_spellings(command, expected):
    assert gate.kinds(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --base 'rel/$x'",
        "gh pr merge --squash > $LOG",
        'gh pr create --title "cost in US$"',
        'gh pr merge 5 --squash --match-head-commit "$(git rev-parse HEAD)"',
        'gh pr merge 5 --match-head-commit "$S"',
    ],
)
def test_literal_dollar_and_redirect_target_are_not_unexpanded(command):
    assert gate._unexpanded(gate._pr_args(command)) is None


# unquoted, or "$@" and "${a[@]}" even quoted, one argument may become several, --repo among them
@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge 5 --match-head-commit $SHA",
        "gh pr merge 5 --squash --match-head-commit $(git rev-parse HEAD)",
        "gh pr merge 5 --match-head-commit $S",
        'gh pr merge 5 --match-head-commit "$@"',
        'gh pr merge 5 --match-head-commit "${a[@]}"',
    ],
)
def test_argument_that_may_split_into_several_is_unexpanded(command):
    assert gate._unexpanded(gate._pr_args(command)) == "an unquoted or extra argument"


@pytest.mark.parametrize(
    "command, fill",
    [
        ("gh pr create --fill=false", False),
        ("gh pr create --fill", True),
        ("gh pr create -f", True),
    ],
)
def test_fill_flag_value_is_read(command, fill):
    assert gate._pr_args(command)["fill"] is fill


@pytest.mark.parametrize(
    "command",
    [
        "gh pr merge --squash 5",
        "gh pr merge --merge --delete-branch 5",
        "gh pr merge -R o/r --merge 5",
        "gh pr merge --match-head-commit abc 5",
        "gh pr merge -sd 5 > log",
    ],
)
def test_pr_number_after_a_flag_is_read(command):
    assert gate._pr_args(command)["number"] == "5"


@pytest.mark.parametrize(
    "body",
    ['-b"known issues: x"', '--body "known issues: x"', '-d=t --body "known issues: x"'],
)
def test_pending_wording_in_the_body_blocks_in_attached_and_spaced_forms(tmp_path, body):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    msg = pr(root, f"gh pr create {body}")
    assert msg and "the body names a pending item" in msg, msg


def test_remote_program_receives_the_literal_characters(tmp_path):
    calls = []

    def run(command, timeout):
        calls.append(command)
        return 1, ""

    command = "gh pr create --base 'rel/$x' --body 'a; b (c) | `d` <e>'"
    gate.check("pr", command, run, found(tmp_path))
    assert len(calls) == 1
    sent = json.loads(shlex.split(calls[0])[-1])
    assert sent["base"] == "rel/$x"
    assert sent["body"] == "a; b (c) | `d` <e>"


def test_long_runner_error_keeps_the_last_line_in_the_message(tmp_path):
    out = "Traceback (most recent call last):\n" + "  frame\n" * 60 + "ValueError: boom\n"
    msg = gate.check("pr", "gh pr create", lambda c, t: (1, out), found(tmp_path))
    assert msg and msg.startswith(INFRA) and "ValueError: boom" in msg, msg


HEREDOC_PR = """gh pr create --title x --body "$(cat <<'EOF'
known issues: x, it's (odd
EOF
)\""""


@pytest.mark.parametrize("command", [f"URL=$({HEREDOC_PR})", f'URL="$({HEREDOC_PR})"'])
def test_pr_inside_substitution_keeps_the_heredoc_body_and_blocks_on_it(tmp_path, command):
    assert len(gate._prs(command)) == 1
    assert "known issues: x, it's (odd" in gate._pr_args(command)["body"].translate(gate._BACK)
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    msg = pr(root, command)
    assert msg and "the body names a pending item" in msg, msg


@pytest.mark.parametrize(
    "command",
    [
        'gh pr create --title "$(echo "a; gh pr merge 9")" --body b',
        'echo "${X:-$(gh pr merge 5)}"',
        "diff <(gh pr merge 5) b",
        "bash <<'EOF'\ngh pr merge 5\nEOF",
        "echo \"${NOPE:-$(gh pr create --body $'a\\'b' -t x)}\"",
        "echo \"${NOPE:-'$(gh pr merge 5)'}\"",
        'echo "${NOPE:-\'}"\'}"; gh pr merge 5',
        'echo ${NOPE:-"a } $(gh pr merge 5)"}',
        "./run.sh; gh pr create --title t --body \"$(cat <<'EOF'\nsee gh pr merge 5\nEOF\n)\"",
    ],
)
def test_nested_command_counts_as_exactly_one_pr(command):
    assert len(gate._prs(command)) == 1


def test_heredoc_written_to_a_file_is_not_a_pr():
    assert gate._prs("cat > f <<'EOF'\ngh pr create --body \"$T\"\nEOF") == []


@pytest.mark.parametrize(
    "command, expected",
    [
        ('U="$(git push)"; cd /tmp', "/w"),
        ('U="$(cd /x && git push)"', "/x"),
        ("(cd /x && ls); git push", "/w"),
        ("cd /x && (git push)", "/x"),
    ],
)
def test_where_follows_cd_only_inside_its_own_shell(command, expected):
    assert gate.where(command, "/w", "push") == [expected]


def test_code_kinds_ignores_prose_with_an_apostrophe():
    assert gate.code_kinds('x = "it\'s about gh pr merge"') == []


def test_moderately_nested_command_is_still_read():
    command = "echo $(" * 50 + "gh pr merge 5" + ")" * 50
    assert gate.kinds(command) == ["pr"]
    assert len(gate._prs(command)) == 1
    assert gate.unreadable(command) is None


def test_pr_number_is_read_when_a_redirect_is_glued_to_its_quotes():
    assert gate._pr_args("gh pr merge '5'>log")["number"] == "5"


# @ stands for the gated command; the expected value is what bash 5.3 runs
@pytest.mark.parametrize("cmd,kind", [("git push", "push"), ("gh pr merge 5", "pr")])
@pytest.mark.parametrize(
    "form",
    [
        # quoting
        "echo \\' ; @",
        "echo 'a\\' ; @",
        "echo $'a\\'b' ; @",
        'echo $"a\'b" ; @',
        "echo $$'a\\'; @ #'",
        # comments
        "# it's\n@",
        "(# it's )\n@)",
        "X=$( # it's )\n@\n)",
        # redirection before the command
        ">log @",
        "2>/dev/null A=1 @",
        "{fd}>log @",
        "&>log @",
        # coproc, function
        "coproc @\nwait",
        "coproc N { @; }\nwait",
        "function f { @; }; f",
        "function f\n{\n@\n}\nf",
        # case inside "$(...)", ${ cmd; }
        'X="$(case a in a) @;; esac)"',
        'X="$(case a in b) :;; esac; @)"',
        "echo ${ @; }",
        'echo "${ @; }"',
        # arithmetic
        "echo $((1<<2)); @",
        "echo $[1<<2]\n@",
        "((x=1)) && @",
        "for ((i=0;i<1<<1;i+=2)); do @; done",
        "echo $(( $(@; echo 1) ))",
        "echo $((@); true)",
        "((@); true)",
        # here-documents
        "cat <<'EOF'\nit's\nEOF\n@",
        "cat <<-EOF\n\tit's\n\tEOF\n@",
        "cat <<A <<B\nit's\nA\nit's\nB\n@",
        "cat <<EOF\n$(@)\nEOF",
        "X=\"$(cat <<'EOF'\nit's )\nEOF\n)\"\n@",
        "cat <<E\\\nOF\nx\nEOF\n@",
        # text run as a script
        "bash <<'EOF'\n@\nEOF",
        "cat <<'EOF' | bash\n@\nEOF",
        "bash <(cat <<'EOF'\n@\nEOF\n)",
        "eval \"$(cat <<'EOF'\n@\nEOF\n)\"",
        # programs that run another
        "time -p @",
        "env -u FOO @",
        "flock lock @",
        "flock lock -c '@'",
        "trap '@' EXIT",
        "bash -c -- '@'",
        "bash -o pipefail -c '@'",
        "bash -euo pipefail -c '@'",
        "bash -c -e '@'",
        "bash --rcfile f -c '@'",
        "/usr/bin/env @",
        "eval -- @",
        "trap -- '@' EXIT",
        # here-documents handed to something that runs them
        "ssh h <<'E'\n@\nE",
        "ssh h bash -s <<'E'\n@\nE",
        "sudo -s <<'E'\n@\nE",
        "su - u <<'E'\n@\nE",
        "docker exec -i c bash <<'E'\n@\nE",
        "cat <<'E' | ssh h\n@\nE",
        "cat > r <<'E'\n#!/bin/sh\n@\nE\nchmod +x r; PATH=$PWD:$PATH; r",
        # `((` that holds a quoted `))`, or that is two subshells
        "((echo '))' ; @); echo it\\'s)",
        "((cat <<'EOF'\n@\nEOF\ntrue); true)",
        "((1<<2)); @",
    ],
)
def test_kinds_sees_what_bash_runs(form, cmd, kind):
    assert gate.kinds(form.replace("@", cmd)) == [kind]


@pytest.mark.parametrize("cmd", ["git push", "git commit -m x", "gh pr merge 5"])
@pytest.mark.parametrize(
    "form",
    [
        "echo '@'",
        'echo "@"',
        "echo @",
        "# @",
        "grep '@' f",
        "cat > n.md <<'EOF'\nrun @ now\nEOF",
        "cat > n.md <<'EOF'\n@\nEOF",
        "cat > r.sh <<'EOF'\n@\nEOF\nls r.sh",
        "cat >> n.md <<'EOF'\n@\nEOF",
        "cat <<'EOF'\n$(@)\nEOF",
        "printf '%s' '@ (it'",
        # glued `((` is arithmetic, not two subshells
        "((@))",
    ],
)
def test_kinds_ignores_what_bash_does_not_run(form, cmd):
    assert gate.kinds(form.replace("@", cmd)) == []


# where bash runs the push, starting from /w with a folder d
@pytest.mark.parametrize(
    "command,expected",
    [
        ("cd -- d; git push", "/w/d"),
        ("cd -P d; git push", "/w/d"),
        ("cd d | cat; git push", "/w"),
        ("(cd d); git push", "/w"),
        ("cd d & wait; git push", "/w"),
        ("bash -c 'cd d'; git push", "/w"),
        ("pushd d; popd; git push", "/w"),
        ("cd d; cd -; git push", "/w"),
        ("env cd d; git push", "/w"),
        ("coproc cd d\nwait\ngit push", "/w"),
        ("builtin cd d; git push", "/w/d"),
        ("yes | { cd d && git push; }", "/w/d"),
        ("yes | { cd d; true; git push; }", "/w/d"),
        ("{ cd d && ls; } | cat; git push", "/w"),
        ("cd d && ls & wait; git push", "/w"),
        ("for x in 1; do cd d; done | cat; git push", "/w"),
        ("pushd -n d; git push", "/w"),
        ("if true; then cd d; fi; git push", "/w/d"),
        ("case a in a) cd d;; esac; git push", "/w/d"),
        ("cd >/dev/null d; git push", "/w/d"),
        ("git -C d -C e push", "/w/d/e"),
        ("git -C /a -C /b push", "/b"),
    ],
)
def test_where_follows_only_the_cd_that_moves_the_shell(command, expected):
    assert gate.where(command, "/w", "push") == [expected]


def test_where_does_not_read_commit_reuse_message_as_a_folder():
    assert gate.where("git commit -C HEAD", "/w", "commit") == ["/w"]


def test_wide_sees_git_add_called_by_path():
    assert gate._wide("/usr/bin/git add x && git commit -m m") == "add"


# a subprocess, so that a blow-up fails the test instead of hanging the run
@pytest.mark.parametrize(
    "text",
    ["'a[$(' * 200", "'a[;' * 4000", "'(' * 20000"],
    ids=["subscript-subst", "subscript", "parens"],
)
def test_pathological_text_is_read_in_bounded_time(text):
    code = f"import gate; t = {text}; gate.kinds(t); gate.unreadable(t)"
    subprocess.run([sys.executable, "-c", code], cwd=PLUGIN, check=True, timeout=5)


@pytest.mark.parametrize(
    "command, expected",
    [
        # a file or text that something may run later
        (
            "cat > r.sh <<'E'\ngit push origin HEAD:main\nE\ngit rebase -x 'sh ./r.sh' HEAD~1",
            ["push"],
        ),
        ("git -c alias.r='!sh' r <<'E'\ngit push\nE", ["push"]),
        ("cat > .git/hooks/post-commit <<'E'\ngit push\nE\ngit commit -m x", ["push", "commit"]),
        # text stays text
        ("cat > n.md <<'E'\ngit push\nE", []),
        ("git commit -F - <<'E'\ngit push isn't here\nE", ["commit"]),
        # a here-document without its end runs to the end of the text
        ('g"it" push <<EOF\nx', ["push"]),
        ("g'h' pr merge 5 <<EOF\nx", ["pr"]),
        ("gi\\\nt push <<EOF\nx", ["push"]),
        # unreadable text, with the name quoted
        ('g"it" push; echo "', ["push"]),
        ("g'h' pr merge 5; echo \"", ["pr"]),
    ],
)
def test_kinds_of_heredocs_and_quoted_names(command, expected):
    assert gate.kinds(command) == expected


@pytest.mark.parametrize(
    "command, kind, expected",
    [
        ("coproc { { true; cd d; }; git push; }", "push", "/w/d"),
        ("coproc N { { true; cd d; }; gh pr merge 5; }", "pr", "/w/d"),
        ("function f { cd d; }; git push", "push", "/w"),
        ("f() { cd d; }; git push", "push", "/w"),
        ("f() { cd d; }; f; git push", "push", "/w/d"),
    ],
)
def test_where_inside_coproc_and_functions(command, kind, expected):
    assert gate.where(command, "/w", kind) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        '"a[1]=x " * 7000',
        '"".join(f"f{n}() {{ cd d; }}; " for n in range(3000))',
        '">a " * 60000',
        '"$(true) " + "env " * 900',
    ],
    ids=["subscript-assignments", "uncalled-functions", "redirections", "prefixes"],
)
def test_long_command_is_classified_and_located_in_bounded_time(text):
    code = (
        f"import gate; t = {text} + 'git push'; "
        "assert gate.kinds(t) == ['push']; assert gate.where(t, '/w', 'push') == ['/w']"
    )
    subprocess.run([sys.executable, "-c", code], cwd=PLUGIN, check=True, timeout=5)


# the expected folder is where bash runs the gated command, starting from /w with a folder d
@pytest.mark.parametrize(
    "command, kind, expected",
    [
        # an array assignment does not define a function
        ("args=()\nif [ -d d ]; then cd d; fi\ngit push", "push", "/w/d"),
        ("a+=()\nif [ -d d ]; then cd d; fi\ngit push", "push", "/w/d"),
        ("declare -a a=()\nif [ -d d ]; then cd d; fi\ngit push", "push", "/w/d"),
        ("f() ( true )\nif true; then cd d; fi\ngit push", "push", "/w/d"),
        # functions called indirectly
        ("go() { prep; }\nprep() { cd d; }\ngo\ngit commit -m x", "commit", "/w/d"),
        ("fs=(f)\nf() { cd d; }\nfor x in ${fs[@]}; do $x; done; git push", "push", "/w/d"),
        ("$(true) cd d; git push", "push", "/w/d"),
        # a sourced here-document moves the current shell
        (". /dev/stdin <<'E'\ncd d\nE\ngit commit -m x", "commit", "/w/d"),
        ("source /dev/stdin <<'E'\ncd d\nE\ngit commit -m x", "commit", "/w/d"),
        # never called, or run in another shell
        ("f() { cd d; }; git push", "push", "/w"),
        ("function f { cd d; }; git push", "push", "/w"),
        ("bash /dev/stdin <<'E'\ncd d\nE\ngit push", "push", "/w"),
        ("(. /dev/stdin <<'E'\ncd d\nE\n); git push", "push", "/w"),
    ],
)
def test_where_follows_functions_substitutions_and_sourced_heredocs(command, kind, expected):
    assert gate.where(command, "/w", kind) == [expected]


@pytest.mark.parametrize(
    "command, expected",
    [
        ("$(true) git push", ["push"]),
        ("$(:) gh pr merge 5", ["pr"]),
        ("sudo $(true) git push", ["push"]),
        ("`true` git commit -m x", ["commit"]),
        ("$(true) bash -c 'git push'", ["push"]),
        # quoted, the empty word is the program
        ('"$(true)" git push', []),
    ],
)
def test_kinds_past_a_substitution_that_prints_nothing(command, expected):
    assert gate.kinds(command) == expected


# each level is an unquoted here-document holding the previous command in a substitution
NESTED = (
    "import functools, gate; t = functools.reduce("
    "lambda c, i: f'bash <<A{{i}}\\n$({{c}}\\n)\\nA{{i}}', range({n}), 'git push'); "
)


@pytest.mark.parametrize(
    "code",
    [
        NESTED.format(n=18) + "assert 'push' in gate.kinds(t)",
        NESTED.format(n=60) + "assert gate.unreadable(t)",
        "import gate; assert gate.kinds('! ' + 'a[1]=x ' * 4000 + 'git push') == ['push']",
    ],
    ids=["nested-heredocs", "nested-heredocs-refused", "negated-subscript-assignments"],
)
def test_costly_command_is_decided_within_two_seconds(code):
    subprocess.run([sys.executable, "-c", code], cwd=PLUGIN, check=True, timeout=2)


# writes a script that moves the shell into d
SCRIPT = "cat > r.sh <<'E'\ncd d\nE\n"
# sources it once, then rewrites it through @ and sources it again
TWICE = SCRIPT + ". ./r.sh\ncat @ ../r.sh <<'E'\ntrue\nE\n. ../r.sh\n"


# the expected folder is where bash 5.3 runs the gated command, starting from /w
@pytest.mark.parametrize(
    "command",
    [
        SCRIPT + ". ./r.sh; @",
        SCRIPT + "source r.sh; @",
        "eval \"$(cat <<'E'\ncd d\nE\n)\"; @",
        "source <(cat <<'E'\ncd d\nE\n); @",
        "$(true) . /dev/stdin <<'E'\ncd d\nE\n@",
        "{ . /dev/stdin; } <<'E'\ncd d\nE\n@",
        "while read -r l; do $l; done <<'E'\ncd d\nE\n@",
        ". /dev/stdin <<E\ncd d\nE\nls | cat\n@",
        "S=$(cat <<'E'\ncd d\nE\n)\neval \"$S\"\n@",
        # a function called by a name built when the command runs
        "step_a() { cd d; }; for s in a; do step_$s; done; @",
        "prep() { cd d; }; $'\\x70rep'; @",
    ],
    ids=[
        "dot-written-file",
        "source-written-file",
        "eval-substitution",
        "source-process-substitution",
        "after-empty-substitution",
        "block-input",
        "read-loop",
        "next-line-pipe",
        "variable-then-eval",
        "built-name",
        "ansi-name",
    ],
)
def test_where_follows_cd_run_from_text_or_an_indirect_call(command):
    assert gate.where(command.replace("@", "git commit -m x"), "/w", "commit") == ["/w/d"]


@pytest.mark.parametrize(
    "command, expected",
    [
        (TWICE.replace("@", ">"), "/w/d"),
        (TWICE.replace("@", ">>"), "/w/d/d"),
        (SCRIPT + "cat >> r.sh <<'E'\ncd d\nE\n. ./r.sh\n", "/w/d/d"),
    ],
    ids=["rewritten", "appended", "appended-before-reading"],
)
def test_where_reads_a_sourced_file_as_last_written(command, expected):
    assert gate.where(command + "git commit -m x", "/w", "commit") == [expected]


@pytest.mark.parametrize(
    "command, expected",
    [
        ("pushd d; popd -n; git push", "/w/d"),
        ("pushd d; pushd d; popd +1; git push", "/w/d/d"),
        ("pushd d; pushd d; popd +1; popd; git push", "/w"),
        ("pushd d; pushd d; popd -n; popd; git push", "/w"),
        ("/usr/bin/env cd d; git push", "/w"),
    ],
)
def test_where_follows_the_folder_stack_and_prefixes_by_path(command, expected):
    assert gate.where(command, "/w", "push") == [expected]


def test_both_merges_of_an_unquoted_heredoc_script_are_refused(tmp_path):
    command = "bash <<E\necho '$(gh pr merge 5)'\ngh pr merge 6\nE"
    assert len(gate._prs(command)) == 2
    assert "more than one" in _unrun(tmp_path, command)


@pytest.mark.parametrize(
    "command",
    [
        "gh issue create --title t --body \"$(cat <<'E'\ngit push\nE\n)\"",
        "gh issue create --title t --body-file - <<'E'\ngit push\nE",
        "gh pr comment 5 --body \"$(cat <<'E'\ngh pr merge 5\nE\n)\"",
        "gh pr comment 5 --body-file - <<'E'\ngh pr merge 5\nE",
    ],
)
def test_heredoc_text_of_an_issue_or_comment_is_not_a_command(command):
    assert gate.kinds(command) == []


def test_pr_merge_behind_a_variable_between_its_words_is_seen():
    assert gate.kinds("gh pr $F merge 5") == ["pr"]


# the sizes make a quadratic reader take far longer than the limit, in CPU seconds of this process
@pytest.mark.parametrize(
    ("build", "limit"),
    [
        (lambda: "bash " + "-x " * 40000 + "; git push", 5),
        (lambda: "$(a) " * 20000 + "git push", 12),
        (lambda: "cat " + ">f " * 8000 + "<<a " * 8000 + "\n. ./f; git push", 5),
        (lambda: "".join(f"f.{i}() {{ cd d; }};" for i in range(6000)) + "git push", 5),
        (lambda: "pushd d;" * 8000 + "(a);" * 60000 + "git push", 13),
    ],
    ids=["shell-options", "empty-substitutions", "heredocs", "dotted-functions", "pushd-subshells"],
)
def test_reading_a_long_command_stays_fast_and_finds_the_push(build, limit):
    command = build()
    start = time.process_time()
    kinds, refusal = gate.kinds(command), gate.unreadable(command)
    gate.where(command, "/w", "push")
    assert time.process_time() - start < limit
    assert kinds == ["push"]
    # that many dotted function names are refused on purpose, after the push is seen
    if command.startswith("f.0()"):
        assert "too many functions" in refusal
    else:
        assert refusal is None


# counted, not timed: reading a nested text again only doubles the time, too little for a clock
@pytest.mark.parametrize("nesting", ["substitutions", "heredocs"])
def test_nested_siblings_are_read_once(monkeypatch, nesting: str):
    width, depth = 260, 6
    command = "git push"
    for i in range(depth):
        if nesting == "substitutions":
            command = f"$({command}) " + "".join(f"$(a{i}_{j}) " for j in range(width))
        else:
            docs = "".join(f"bash <<E{i}\necho {i}_{j}\nE{i}\n" for j in range(width))
            command = f"bash <<X{i}\n{command}\nX{i}\n{docs}"
    reads = []
    real = gate._commands

    def counted(*args, **kwargs):
        reads.append(None)
        return real(*args, **kwargs)

    monkeypatch.setattr(gate, "_commands", counted)
    assert gate.kinds(command) == ["push"]
    assert gate.unreadable(command) is None
    assert gate.where(command, "/w", "push") == ["/w"]
    assert len(reads) < 1.5 * width * depth


def test_pr_revert_blocks_without_runner(tmp_path):
    assert "gh pr revert" in _unrun(tmp_path, "gh pr revert 5")


@pytest.mark.parametrize(
    "args, expected",
    [
        ("-qm x", ""),
        ("-sm x", ""),
        ("-qF msg", ""),
        ("-qC HEAD", ""),
        ("-am x", "all"),
        ("-qam x", "all"),
        ("-vm x f.py", "all"),
        ("-m x -- f.py", "all"),
        ("--pathspec-from-file list", "all"),
    ],
)
def test_wide_reads_the_working_tree_only_when_commit_does(args, expected):
    assert gate._wide(f"git commit {args}") == expected


@pytest.mark.parametrize(
    "code",
    [
        "gate.kinds('>a ' * 30000 + 'b[1] ' * 20000 + '; git push') == ['push']",
        "gate._wide('git commit -' + 'a' * 190000 + '1') == 'all'",
        "gate.where('pushd dddddddd;' * 13000 + 'git push', '/w', 'push') == ['/w' + '/dddddddd' * 454]",
        "'push' in gate.kinds(c := 'env ' + '-u a[1] ' * 4000 + 'git push') "
        "and 'too many options' in gate.unreadable(c)",
        "gate._wide('git commit -m x' + chr(10) * 200000 + 'git add f.py') == ''",
    ],
    ids=[
        "redirections-and-subscripts",
        "long-option-group",
        "deep-pushd",
        "prefix-options",
        "many-blank-lines",
    ],
)
def test_oversized_command_is_read_within_ten_seconds(code):
    subprocess.run(
        [sys.executable, "-c", f"import gate; assert {code}"], cwd=PLUGIN, check=True, timeout=10
    )


def test_a_few_prefix_options_are_not_refused():
    command = "env " + "-u a[1] " * 5 + "git push"
    assert "push" in gate.kinds(command)
    assert gate.unreadable(command) is None


@pytest.mark.parametrize("option", ["--config-env a.b=HOME", "--shallow-file x"])
def test_git_option_with_a_separate_value_does_not_hide_the_push(option):
    assert gate.kinds(f"git {option} push") == ["push"]


def test_where_keeps_the_folder_stack_across_a_subshell():
    assert gate.where("pushd d; (true); popd; git push", "/w", "push") == ["/w"]


def test_more_than_64_files_waiting_to_be_sourced_are_refused():
    names = [f"r{i}" for i in range(65)]
    command = "".join(f". ./{n}; " for n in names)
    command += "cat " + " ".join(f">{n}" for n in names) + " <<E\ntrue\nE\n"
    assert "too many sourced files" in gate.unreadable(command)


def test_parse_caches_are_emptied_after_a_command():
    gate._parsed.cache_clear()
    assert gate.kinds("bash <<E\necho $((1 + 1)) $(true)\ngit push\nE") == ["push"]
    for cached in (gate._arithmetic, gate._read_once, gate._body):
        assert cached.cache_info().currsize == 0, cached.__name__


def test_substitutions_of_a_run_heredoc_are_read_once(monkeypatch):
    # its body is read twice, so more substitutions than a bounded cache holds are read again
    width = 260
    command = "bash <<X\n" + "".join(f"$(a{i}) " for i in range(width)) + "\ngit push\nX\n"
    reads = []
    real = gate._commands

    def counted(*args, **kwargs):
        reads.append(None)
        return real(*args, **kwargs)

    monkeypatch.setattr(gate, "_commands", counted)
    gate._parsed.cache_clear()
    assert gate.kinds(command) == ["push"]
    assert len(reads) < 1.5 * width


def bash_runs(tmp_path, command):
    """What the real bash hands to a fake git or gh: (subcommand line, folder relative to the start)."""
    box, log = tmp_path / "box", tmp_path / "log"
    (box / "work").mkdir(parents=True, exist_ok=True)
    fake = tmp_path / "fake"
    fake.mkdir(exist_ok=True)
    (fake / "git").write_text(
        '#!/bin/sh\nwhile :; do case "$1" in -C) cd "$2"; shift 2;; -c|--git-dir|--work-tree) shift 2;; '
        "--no-pager|-p|--bare) shift;; *) break;; esac; done\n"
        'echo "$1 $PWD" >> "$LOG"\n'
    )
    (fake / "gh").write_text('#!/bin/sh\necho "gh-$2-$3 $PWD" >> "$LOG"\n')
    for f in fake.iterdir():
        f.chmod(0o755)
    log.write_text("")
    subprocess.run(
        ["bash", "-c", command],
        cwd=box,
        env={"PATH": f"{fake}:/usr/bin:/bin", "LOG": str(log)},
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=20,
    )
    ran = [line.split(" ", 1) for line in log.read_text().splitlines()]
    return [(name, os.path.relpath(folder, box)) for name, folder in ran]


def bash_pushes(tmp_path, command):
    return [folder for name, folder in bash_runs(tmp_path, command) if name == "push"]


# the delimiter is what bash leaves after quote removal, so the push is outside the here-document
@pytest.mark.parametrize(
    "command",
    [
        "cat <<'US$'\nx\nUS$\ngit push\nUS\n:",
        "cat <<\\'E\nx\n'E\ngit push\nE\n:",
        "cat <<\\\\E\nx\n\\E\ngit push\nE\n:",
        "cat <<$$'E'\nx\n$$E\ngit push\n$E\n:",
    ],
    ids=["dollar-in-quotes", "escaped-quote", "escaped-backslash", "double-dollar"],
)
def test_heredoc_delimiter_loses_its_quotes_as_in_bash(tmp_path, command):
    assert bash_pushes(tmp_path, command) == ["."]
    assert gate.kinds(command) == ["push"]


@pytest.mark.parametrize(
    "command",
    [
        "bash <<'E'\necho a\rb\nbash -c 'git push'\nE",
        "bash <<'E'\ncat <<$'\\x46'\nx\nF\ngit push\n\\x46\n:\nE",
        "bash <<'E'\necho a\rb\ncd 'work'\ngit push\nE",
        # only the expansions of the unquoted body hold the text that cannot be split
        "bash <<E\necho '$(echo a\rb; git push)'\nE",
    ],
    ids=["cr-in-word", "unusual-delimiter", "cr-then-cd", "cr-in-expansion"],
)
def test_script_that_cannot_be_split_as_bash_does_is_refused(tmp_path, command):
    assert bash_pushes(tmp_path, command)
    assert gate.kinds(command) == ["push"]
    assert gate.unreadable(command)


@pytest.mark.parametrize(
    "command",
    [
        "bash <<'E'\necho a\rb\necho ok\nE",
        "bash <<'E'\ncat <<$'\\x46'\nx\nF\nE",
        "bash <<E\necho '$(echo a\rb)'\nE",
        "cat > n.md <<'E'\necho a\rb\ngit push\nE",
    ],
    ids=["cr-in-word", "unusual-delimiter", "cr-in-expansion", "note"],
)
def test_unsplit_text_without_a_gated_command_is_not_refused(command):
    assert gate.kinds(command) == []
    assert gate.unreadable(command) is None


@pytest.mark.parametrize(
    "text",
    [
        "echo a\rb; bash -c 'git push'",
        # the whole text does not close its quote, so it is read line by line
        "echo \"x\ny\necho a\rb; bash -c 'git push'",
    ],
    ids=["one-line", "line-by-line"],
)
def test_typed_and_code_kinds_see_the_push_in_unsplit_text(text):
    assert gate.typed_kinds(text) == ["push"]
    assert gate.code_kinds(f"subprocess.run({text!r}, shell=True)") == ["push"]


@pytest.mark.parametrize(
    "text",
    [
        "don't git push yet\n",
        "echo 'git push'\r\necho ok\r\n",
    ],
    ids=["apostrophe", "crlf"],
)
def test_typed_note_that_only_mentions_a_push_stays_free(text):
    assert gate.typed_kinds(text) == []


NOTE = "cat > n.md <<'E'\n- `git push`\nE\n"


@pytest.mark.parametrize("push", ["cd work && git push", "git -C work push"])
def test_where_lists_the_folder_of_a_note_and_of_the_push_that_runs(tmp_path, push):
    assert bash_pushes(tmp_path, NOTE + push) == ["work"]
    assert gate.where(NOTE + push, "/w", "push") == ["/w", "/w/work"]


# `git -C` moves that git only, not the shell
def test_where_does_not_carry_git_dash_c_to_the_next_command(tmp_path):
    command = "git -C work push; git push"
    assert bash_pushes(tmp_path, command) == ["work", "."]
    assert gate.where(command, "/r", "push") == ["/r/work", "/r"]


@pytest.mark.parametrize(
    "command, expected",
    [
        ("cat > n.md <<'E'\n- `git commit`\nE\ngit commit -am y", "all"),
        ("git commit -am x && git commit -m y", "all"),
        ("git commit -m x && git add f && git commit -m y", "add"),
    ],
    ids=["note-then-all", "all-then-plain", "add-between"],
)
def test_wide_looks_at_every_commit(command, expected):
    assert gate._wide(command) == expected


# counted, not timed: each level must not walk again over everything nested in it
def test_nested_substitutions_around_a_heredoc_are_walked_once(monkeypatch):
    depth = 200
    unit = "cat " + "<(cat " * depth + "<<E\nE" + ")" * depth + "\n"
    units = 200_000 // len(unit)
    calls = []
    real = gate._written

    def counted(seg):
        calls.append(None)
        return real(seg)

    monkeypatch.setattr(gate, "_written", counted)
    assert gate.kinds(unit * units) == []
    assert len(calls) < 5 * depth * units


# `$(true)`, `$x` and the like may print nothing, glued to a word or alone
@pytest.mark.parametrize(
    "command",
    [
        "$(true)git push",
        "`true`git push",
        "git push`true`",
        "git pu$(true)sh",
        "git $(true) push",
        'git "$(true)"push',
        "${x}git push",
        "git${x} push",
        "git pu$@sh",
        "git $x push",
        "git $x$y push",
        "$(true)bash -c 'git push'",
        "bash$(true) -c 'git push'",
        "$(true)eval 'git push'",
        "env $(true)git push",
        "git -C . $(true)push",
        "git pu${x:-${y}}sh",
        "git ${x:-${y:-${z}}} push",
        'git "pu${x:-${y}}sh"',
    ],
)
def test_push_around_an_expansion_that_prints_nothing_is_seen(tmp_path, command):
    assert bash_pushes(tmp_path, command) == ["."]
    assert gate.kinds(command) == ["push"]


@pytest.mark.parametrize(
    "command",
    [
        'git "$x" push',
        "git log $x push",
        "git $x log push",
        "git '$x' push",
        "git \\$x push",
        "echo $(true)git push",
        "git $(echo log) push",
        'git tag -m "$(true)" push',
        "git stash $(true)push",
        "echo ${x:-${y}} push",
    ],
)
def test_expansion_that_leaves_no_push_is_free(tmp_path, command):
    assert bash_pushes(tmp_path, command) == []
    assert gate.kinds(command) == []


def test_where_of_a_push_glued_to_an_expansion_follows_the_cd(tmp_path):
    command = "cd work; $(true)git push"
    assert bash_pushes(tmp_path, command) == ["work"]
    assert gate.where(command, "/r", "push") == ["/r/work"]


@pytest.mark.parametrize(
    "command, ran, kind",
    [
        ("$(true)git commit -m x", "commit", "commit"),
        ("gh pr $(true)merge 5", "gh-merge-5", "pr"),
        ("gh pr mer${x:-${y}}ge 5", "gh-merge-5", "pr"),
    ],
)
def test_commit_and_merge_glued_to_an_expansion_are_seen(tmp_path, command, ran, kind):
    assert bash_runs(tmp_path, command) == [(ran, ".")]
    assert gate.kinds(command) == [kind]


def test_check_reads_the_pr_number_of_a_merge_glued_to_an_expansion(tmp_path):
    root, sha = feature(tmp_path, CODE)
    pr_of = {"5": {"headRefOid": sha, "baseRefName": "main"}}
    (tmp_path / "gh.json").write_text(json.dumps({"statuses": {}, "pr": pr_of}))
    msg = gate.check("pr", "gh pr $(true)merge 5", Run(root), found(root))
    assert msg and sha[:7] in msg and not msg.startswith(INFRA)
    log = [json.loads(line) for line in (tmp_path / "gh.log").read_text().splitlines()]
    assert [a[:3] for a in log if a[:2] == ["pr", "view"]] == [["pr", "view", "5"]]


def test_merge_glued_to_an_expansion_keeps_the_variable_in_its_number(tmp_path):
    assert "the PR number" in _unrun(tmp_path, "gh pr $(true)merge $N")


def script(body, head="bash <<'E'"):
    return f"{head}\n{body}\nE"


# bash runs the lines of a script before the one that does not close
@pytest.mark.parametrize(
    "command",
    [
        script("bash -c 'git push'\n'"),
        script("bash -c 'git push'\n\""),
        script("eval 'git push'\necho it's"),
        script("git 'push'\n'"),
        script("bash -c 'git push'\n'", "bash <<E"),
        script("bash -c \\\n'git push'\n'"),
        script("bash <<'F'\nbash -c 'git push'\n'\nF"),
    ],
    ids=["quote", "double-quote", "eval", "quoted-word", "unquoted", "continued", "nested"],
)
def test_push_before_the_line_that_does_not_close_is_seen(tmp_path, command):
    assert bash_pushes(tmp_path, command) == ["."]
    assert gate.kinds(command) == ["push"]


@pytest.mark.parametrize(
    "command",
    [
        script("echo 'git push'\n'"),
        script("don't forget 'git push'", "cat > n.md <<'E'"),
        script("s = 'git push'\n'", "python3 - <<'E'"),
    ],
    ids=["quoted-text", "note", "python"],
)
def test_text_in_a_script_that_does_not_close_is_free(tmp_path, command):
    assert bash_pushes(tmp_path, command) == []
    assert gate.kinds(command) == []


@pytest.mark.parametrize(
    "command, folders",
    [
        (script("cd work\nbash -c 'git push'\n'"), ["work"]),
        # the `cd` of the script does not move the shell that runs it
        (script("cd work\nbash -c 'git push'\n'") + "\ngit push", ["work", "."]),
    ],
    ids=["inside", "after"],
)
def test_where_follows_the_cd_of_a_script_that_does_not_close(tmp_path, command, folders):
    assert bash_pushes(tmp_path, command) == folders
    assert gate.where(command, "/r", "push") == [posixpath.normpath(f"/r/{f}") for f in folders]


# the script is read line by line and as a whole: the `cd` of one reading must not carry into the other
def test_where_does_not_repeat_the_cd_of_a_script_that_does_not_close(tmp_path):
    command = script("cd work\ngit push\nbash -c 'git push'\n'")
    assert bash_pushes(tmp_path, command) == ["work", "work"]
    assert gate.where(command, "/r", "push") == ["/r/work"]


# bash stops at the open quote; a line that cannot be split after it is refused all the same
def test_unsplit_line_of_a_script_that_does_not_close_is_refused():
    command = script("echo \"\nx\necho a\rb; bash -c 'git push'")
    assert gate.kinds(command) == ["push"]
    assert gate.unreadable(command)


def test_clustered_repo_flag_checks_the_pr_of_that_repo(tmp_path):
    root, green = feature(tmp_path, CODE)
    statuses(root, green, reviewer="success", acceptor="success")
    unsigned = commit(root, {"internal/y.go": "package y\n"})
    git(root, "push", "-q", "origin", "feat")
    git(root, "checkout", "-q", "main")
    fixture = tmp_path / "gh.json"
    data = json.loads(fixture.read_text())
    data["pr"]["5"] = {"headRefOid": green, "baseRefName": "main"}
    data["pr"]["o/r#5"] = {"headRefOid": unsigned, "baseRefName": "main"}
    fixture.write_text(json.dumps(data))
    assert pr(root, "gh pr merge 5") is None
    msg = pr(root, "gh pr merge 5 -dR o/r")
    assert msg and unsigned[:7] in msg and not msg.startswith(INFRA), msg


@pytest.mark.parametrize(
    "command",
    ["gh -R good/x pr merge 5 -R o/r", 'gh pr merge 5 -R o/r --body "-Rgood/x"'],
)
def test_the_last_repo_flag_picks_the_pr_consulted(tmp_path, command):
    root, green = feature(tmp_path, CODE)
    statuses(root, green, reviewer="success", acceptor="success")
    unsigned = commit(root, {"internal/y.go": "package y\n"})
    git(root, "push", "-q", "origin", "feat")
    git(root, "checkout", "-q", "main")
    fixture = tmp_path / "gh.json"
    data = json.loads(fixture.read_text())
    for key, sha in (("5", green), ("good/x#5", green), ("o/r#5", unsigned)):
        data["pr"][key] = {"headRefOid": sha, "baseRefName": "main"}
    fixture.write_text(json.dumps(data))
    msg = pr(root, command)
    assert msg and unsigned[:7] in msg and not msg.startswith(INFRA), msg


@pytest.mark.parametrize(
    "command",
    [
        'gh pr merge 5 --squash -b="" -R o/r',
        'gh pr merge 5 --squash -t="" -R o/r',
        'gh pr merge -b="" 5 -R o/r',
    ],
)
def test_empty_option_value_does_not_swallow_the_repo(tmp_path, command):
    root, green = feature(tmp_path, CODE)
    statuses(root, green, reviewer="success", acceptor="success")
    unsigned = commit(root, {"internal/y.go": "package y\n"})
    git(root, "push", "-q", "origin", "feat")
    git(root, "checkout", "-q", "main")
    fixture = tmp_path / "gh.json"
    data = json.loads(fixture.read_text())
    data["pr"]["5"] = {"headRefOid": green, "baseRefName": "main"}
    data["pr"]["o/r#5"] = {"headRefOid": unsigned, "baseRefName": "main"}
    fixture.write_text(json.dumps(data))
    msg = pr(root, command)
    assert msg and unsigned[:7] in msg and not msg.startswith(INFRA), msg


_MERGE = 'mutation{mergePullRequest(input:{pullRequestId:"i"}){clientMutationId}}'
_MERGE_LINES = """mutation {
  mergePullRequest(input: {pullRequestId: "i"}) {
    clientMutationId
  }
}"""
_M = "mutation{mergePullRequest(input:{pullRequestId:1}){clientMutationId}}"


def _graphql(value):
    return f'gh api graphql -f query="{value}"'


def _heredoc(body):
    return _graphql(f"$(cat <<'EOF'\n{body}\nEOF\n)")


def _both_tools(command):
    code = f"subprocess.run({command!r}, shell=True)"
    return gate.kinds(command), gate.code_kinds(code)


@pytest.mark.parametrize(
    "command",
    [
        _heredoc(_MERGE),
        _heredoc(_MERGE_LINES),
        _graphql(f"$(echo '{_MERGE}')"),
        _graphql(f"$(printf %s '{_MERGE}')"),
        _graphql(f"`echo '{_MERGE}'`"),
        r"""gh api graphql -f query="mutation{mergePullRequest(input:{pullRequestId:\"$ID\"})"""
        '''{clientMutationId}}"''',
        f"""gh api graphql -f "$(echo 'query={_M}')\"""",
        f"""gh api graphql -f $E"query=$(echo '{_M}')\"""",
        f'gh api graphql -f $E"query={_M}"',
        f'gh api graphql -f "$(echo query)={_M}"',
    ],
    ids=[
        "heredoc",
        "heredoc-lines",
        "echo",
        "printf",
        "backticks",
        "inline-with-variable",
        "whole-field-echoed",
        "expanded-name-echoed-query",
        "expanded-name-literal-query",
        "echoed-name",
    ],
)
def test_merge_mutation_inside_a_substitution_is_a_pr(command):
    assert _both_tools(command) == (["pr"], ["pr"])


@pytest.mark.parametrize(
    "command",
    [
        _heredoc("query{viewer{login}}"),
        _heredoc('mutation{addStar(input:{starrableId:"i"}){clientMutationId}}'),
        'gh api graphql -f query=\'mutation{addComment(input:{subjectId:"i",'
        'body:"mergePullRequest"}){clientMutationId}}\'',
        r"""gh api graphql -f query="mutation{addComment(input:{subjectId:\"$ID\","""
        r'''body:\"mergePullRequest\"}){clientMutationId}}"''',
        'gh api graphql -f query=\'mutation($b:String!){addComment(input:{subjectId:"i",body:$b})'
        "{clientMutationId}}' -f b=\"$(cat <<'EOF'\nmutation mergePullRequest\nEOF\n)\"",
        "gh api graphql -f query='query($q:String!){search(query:$q,type:ISSUE,first:1){issueCount}}'"
        " -f q=\"$(echo 'mutation mergePullRequest')\"",
        "gh api graphql -f query='{viewer{login}}' --jq \"$(echo '.mutation | .mergePullRequest')\"",
    ],
    ids=[
        "heredoc-read",
        "heredoc-other-mutation",
        "comment-quoting-merge",
        "comment-with-variable",
        "heredoc-in-another-field",
        "search-text",
        "jq-filter",
    ],
)
def test_graphql_that_does_not_merge_is_not_a_pr(command):
    assert _both_tools(command) == ([], [])


@pytest.mark.parametrize(
    "command, expected",
    [
        ("cd && git commit", "~"),
        ("cd; cd x && git commit", "~/x"),
        ("cd && cd - && git commit", "/w"),
        ("(cd); git commit", "/w"),
        ("pushd; git commit", "/w"),
        ("cd && git add docs/HOME.md && git commit -m a", "~"),
        ('cd && git commit -m "set HOME"', "~"),
        ("cd; HOME=/o; git commit -m a", "~"),
        ("cd && git push # HOME", "~"),
        ('for i in 1 2; do cd && git commit -m "set HOME"; done', "~"),
        ("f() { cd && git commit -m a; }; f", "~"),
        ('cd && git commit -m "HOME for all"', "~"),
        ('cd && git commit -m "HOME: fix the trap"', "~"),
        ("cd && git add HOME.md && git commit -m 'notes for x'", "~"),
        # `${HOME}` reads it
        ('cd && git add "${HOME}/.bashrc" && git commit -m "fix for bash"', "~"),
        ("cd && git commit -m a && for f in ${HOME}/x; do echo $f; done", "~"),
    ],
)
def test_where_reads_a_bare_cd_as_the_home(command, expected):
    kind = "push" if "git push" in command else "commit"
    assert gate.where(command, "/w", kind) == [expected]


@pytest.mark.parametrize(
    "command",
    [
        "HOME= cd && git commit",
        "HOME=/o cd && git commit",
        "export HOME=/o; cd && git commit",
        "unset HOME; cd && git commit",
        'export HO""ME=/o; cd && git commit -m a',
        "export {HOME,X}=/o; cd && git commit -m a",
        # the `cd` is written before the HOME it runs after
        "f() { cd && git commit -m a; }; HOME=/o; f",
        "f() { cd && git commit -m a; }; export {X,HOME}=/o; f",
        "f() { cd && git commit -m a; }; HOME+=/o; f",
        "f() { cd && git commit -m a; }; unset HOME; f",
        # a brace or an expansion after the name may still spell HOME
        "f() { cd && git commit -m a; }; export HOME{,X}=/o; f",
        "f() { cd && git commit -m a; }; export HOME$E=/o; f",
        "f() { cd && git commit -m a; }; export HOME`true`=/o; f",
        # a `$` that ends the brace item before HOME does not make it a `${HOME}` read
        "f() { cd && git commit -m a; }; export {PS1=$,HOME=/o}; f",
        "f() { cd && git commit -m a; }; export {X$,HOME}=/o; f",
        "for i in 1 2; do cd && git commit -m a; HOME=/o; done",
        "i=0; while [ $i -lt 2 ]; do cd; git commit -m a; HOME=/o; i=$((i+1)); done",
        "i=0; until [ $i -ge 2 ]; do cd; git commit -m a; HOME=/o; i=$((i+1)); done",
        "select x in a b; do cd; git commit -m a; HOME=/o; done",
        "trap 'cd; git commit -m a' EXIT; HOME=/o",
        "cat > r.sh <<'EOF'\ncd\ngit commit -m a\nEOF\nHOME=/o bash r.sh",
    ],
)
def test_where_does_not_guess_the_home_of_a_command_that_may_set_it(command):
    assert gate.where(command, "/w", "commit") == ["/w/$HOME"]


@pytest.mark.parametrize("home", ["$HOME", "${HOME}"])
def test_where_still_reads_a_bare_cd_as_the_home_when_home_is_only_read(home):
    assert gate.where(f"cd && echo {home} && git commit", "/w", "commit") == ["~"]


@pytest.mark.parametrize(
    "prefix",
    [
        "sudo --user u",
        "sudo --group g",
        "sudo --chdir /w",
        "sudo --chroot /w",
        "sudo --close-from 3",
        "sudo --command-timeout 5",
        "sudo --host h",
        "sudo --other-user u",
        "sudo --prompt p",
        "sudo --role r",
        "sudo --type t",
        "env --unset X",
        "env --uns X",
        "env --chdir .",
        "env --argv0 git",
        "/usr/bin/time --format %e",
        "/usr/bin/time --output t",
        "xargs --arg-file f",
        "xargs --delimiter ,",
        "xargs --max-args 1",
        "xargs --max-chars 1000",
        "xargs --max-procs 1",
        "xargs --process-slot-var S",
        "nice --adjustment 1",
        "ionice --class 3",
        "ionice --class 2 --classdata 7",
        "chrt --sched-runtime 0 --other 0",
        "chrt --sched-period 0 --other 0",
        "chrt --sched-deadline 0 --other 0",
        "timeout --signal INT 5",
        "timeout --kill-after 1 5",
        "stdbuf --input 0",
        "stdbuf --output L",
        "stdbuf --error 0",
        "flock --wait 5 lock",
        "flock --wai 5 lock",
        "flock --timeout 5 lock",
        "flock --conflict-exit-code 3 lock",
        "flock --start 0 lock",
        "flock --length 0 lock",
        "env -",
        "env -i -",
        "env -a X",
    ],
)
def test_kinds_sees_past_a_long_prefix_option_with_a_separate_value(prefix):
    assert gate.kinds(f"{prefix} git push") == ["push"]


@pytest.mark.parametrize(
    "command, kind", [("env - git commit -m a", "commit"), ("env - gh pr merge 5", "pr")]
)
def test_kinds_sees_a_commit_and_a_merge_after_a_lone_dash_of_env(command, kind):
    assert gate.kinds(command) == [kind]


@pytest.mark.parametrize(
    "prefix", ["setsid --wait", "xargs --max-lines", "xargs --replace", "sudo --preserve-env"]
)
def test_kinds_long_prefix_option_without_a_value_keeps_the_command(prefix):
    assert gate.kinds(f"{prefix} git push") == ["push"]


@pytest.mark.parametrize(
    "command",
    [
        "/usr/bin/flock lock -c 'git push'",
        "flock lock --command 'git push'",
        "flock --wait 5 lock --command 'git push'",
    ],
)
def test_kinds_reads_the_flock_script(command):
    assert gate.kinds(command) == ["push"]


def test_kinds_flock_leaves_the_c_of_the_program_it_runs():
    assert gate.kinds("flock lock echo -c 'git push'") == []


@pytest.mark.parametrize(
    "command,expected",
    [
        ("git commit -m x >/dev/null", ""),
        ("git commit -m x 2>&1", ""),
        ("git commit -F - <<'EOF'\nmsg\nEOF", ""),
        ("git commit -m x '>'", "all"),
        ("git commit -m x f.py >/dev/null", "all"),
        ("git commit -am x >/dev/null", "all"),
        ("git commit -pm x <<<y", "all"),
        ("git commit -m x -p >log", "all"),
        ("git commit -m x --patch >log", "all"),
        ("git commit -m x --interactive >log", "all"),
        ("git commit -m x --al >log", "all"),
        ("git commit -m x --patc >log", "all"),
        ("git commit -m x --inter >log", "all"),
        ("git commit -m x --pathspec-from=list", "all"),
        ("git commit -m x --amend >log", ""),
        ("git commit --message x >log", ""),
        ("git commit -m x --no-verify >log", ""),
        ("git commit -F - <<E\nmsg $(git add f.py)\nE", "add"),
        ("git commit -m x <<E\n$(git add f.py)\nE", "add"),
        ("git commit -F - <<'E'\nmsg $(git add f.py)\nE", ""),
        ("git commit -m x <<'E'\n$(git add f.py)\nE", ""),
    ],
)
def test_wide_does_not_count_a_redirection_as_a_file(command, expected):
    assert gate._wide(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "git stage f.py && git commit -m x >log",
        "git update-index f.py && git commit -m x >log",
        "git commit -F - <<E\n$(git stage f.py)\nE",
    ],
)
def test_wide_sees_other_commands_that_fill_the_index_before_the_commit(command):
    assert gate._wide(command) == "add"


@pytest.mark.parametrize(
    "command",
    [
        "for i in 1 2; do git commit -m x; git add f.py; done",
        "while read l; do git commit -m x; git add f.py; done",
        "until false; do git commit -m x; git add f.py; done",
        "select i in a b; do git commit -m x; git add f.py; done",
        "if true; then for i in 1 2; do git commit -m x; git add f.py; done; fi",
        "{ while read l; do git commit -m x; git add f.py; done; }",
        "c() { git commit -m x; }; git add f.py; c",
        "function c { git commit -m x; }; git add f.py; c",
        "trap 'git commit -m x' EXIT; git add f.py",
        "\n\n  trap 'git commit -m x' EXIT; git add f.py",
    ],
)
def test_wide_sees_an_add_written_after_a_commit_that_may_run_later(command):
    assert gate._wide(command) == "add"


@pytest.mark.parametrize(
    "command",
    [
        "{ git commit -m x; } >$(git add f.py; echo log)",
        "( git commit -m x ) >$(git add f.py; echo log)",
        "git commit -F - <<E\n$(echo $(git add f.py))\nE",
    ],
)
def test_wide_sees_an_add_in_a_substitution_that_runs_before_the_commit(command):
    assert gate._wide(command) == "add"


@pytest.mark.parametrize("command", ["git commit -m x -$V >log", "git commit -m x --$V >log"])
def test_wide_reads_the_working_tree_for_an_option_the_shell_builds(command):
    assert gate._wide(command) == "all"


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m \"$(cat <<'EOF'\nmsg\nEOF\n)\" && git add n.py",
        'git commit -m "$(cat <<EOF\nmsg\nEOF\n)" && git add n.py',
        "git commit -F - <<'EOF'\nmsg\nEOF\ngit add n.py",
        "git commit -m 'a << b' && git add f.py",
        "git commit -m 'wait for it' && git add n.py",
        "git commit -m x >$(echo log) && git add n.py",
    ],
)
def test_wide_ignores_an_add_that_runs_after_the_commit(command):
    assert gate._wide(command) == ""


@pytest.mark.parametrize("command", ["git commit -m x -S$K >log", "git commit --fixup=$C >log"])
def test_wide_ignores_an_expansion_that_is_only_an_option_value(command):
    assert gate._wide(command) == ""
