"""regula: gate.kind / gate.check for PRs, with real git repos and a fake `gh` on PATH."""

import json
import os
import shlex
import shutil
import subprocess
import sys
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
