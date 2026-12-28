"""regula: docs/ and agent folder by ownership (REGULA_OWNERS), per-file cap and excluded ledger, with real git repos."""

import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import context  # noqa: E402
import gate  # noqa: E402
import project  # noqa: E402
from test_gate_ledger import check, stage  # noqa: E402
from test_gate_pr import CODE, feature, git, mkrepo, pr, statuses, write  # noqa: E402
from test_hooks import hooks  # noqa: E402,F401  (fixture)
from test_project import home, put, real, repo, run  # noqa: E402,F401  (home is an autouse fixture)

SHORT = {"a.py": "x = 1  # shortcut: x, y\n"}
LINE = "- [ ] 2026-12-08 a.py:1: x, y\n"


def owners(monkeypatch, value):
    real = project.setting
    monkeypatch.setattr(
        project,
        "setting",
        lambda name, default=None: value if name == "REGULA_OWNERS" else real(name, default),
    )


@pytest.mark.parametrize(
    "origin",
    [
        "git@github.com:jerbao/r.git",
        "https://github.com/jerbao/r.git",
        "https://github.com/jerbao/r",
        "ssh://git@github.com/jerbao/r.git",
        "ssh://git@github.com:22/jerbao/r.git",
    ],
)
def test_ownership_without_list_github_is_personal(monkeypatch, origin):
    owners(monkeypatch, "")
    assert project.ownership(origin) == "personal"


@pytest.mark.parametrize(
    "origin",
    [
        "git@gitlab.x.com:team/r.git",
        "https://gitlab.x.com/team/r.git",
        "ssh://git@gitlab.x.com/team/r.git",
    ],
)
def test_ownership_without_list_other_host_is_work(monkeypatch, origin):
    owners(monkeypatch, "")
    assert project.ownership(origin) == "work"


@pytest.mark.parametrize(
    "origin,want",
    [
        ("git@github.com:jerbao/r.git", "personal"),
        ("https://github.com/jerbao/r", "personal"),
        ("ssh://git@github.com/jerbao/r.git", "personal"),
        ("git@gitlab.x.com:t/r.git", "work"),
        ("https://gitlab.x.com/t/r.git", "work"),
        ("ssh://git@gitlab.x.com/t/r.git", "work"),
        ("git@github.com:outro/r.git", "third-party"),
        ("https://github.com/outro/r", "third-party"),
        ("ssh://git@github.com/outro/r.git", "third-party"),
        ("git@github.com:jerbao2/r.git", "third-party"),  # prefix per segment, not per text
        ("git@gitlab.y.com:t/r.git", "third-party"),
    ],
)
def test_ownership_with_list_decides_by_host_and_owner(monkeypatch, origin, want):
    owners(monkeypatch, "github.com/jerbao gitlab.x.com")
    assert project.ownership(origin) == want


# ---- gate without ledger and without agent folder, by type ----


def no_ledger(tmp_path, url):
    root = mkrepo(tmp_path, bare=False, url=url)
    stage(root, SHORT)
    return root


def test_gate_third_party_says_create_in_own_folder_and_exclude_in_git(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    root = no_ledger(tmp_path, "git@github.com:outro/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert (
        msg
        and ".nyra/pending.md" in msg
        and ".git/info/exclude" in msg
        and "never .gitignore" in msg
    )


def test_gate_personal_asks_once_docs_or_own_folder(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    root = no_ledger(tmp_path, "git@github.com:jerbao/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert (
        msg
        and "ask the user once" in msg
        and "docs/pending.md" in msg
        and ".nyra/pending.md" in msg
    )
    assert "never .gitignore" not in msg


def test_gate_work_asks_the_user_before_creating_docs_pending(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao gitlab.x.com")
    root = no_ledger(tmp_path, "git@gitlab.x.com:team/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert msg and "ask the user before creating docs/pending.md" in msg
    assert "never .gitignore" not in msg and ".nyra/pending.md" not in msg


def test_gate_third_party_uses_the_configured_own_folder(tmp_path, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    monkeypatch.setenv("REGULA_AGENT_DIR", ".agentx")
    root = no_ledger(tmp_path, "git@github.com:outro/x.git")
    msg = check(root, "commit", agent_dir=None)
    assert msg and ".agentx/pending.md" in msg and ".agentx/ to .git/info/exclude" in msg


# ---- order of the existing ledgers ----


@pytest.mark.parametrize(
    "books,first",
    [
        (
            ["docs/pending.md", ".nyra/pending.md", "docs/MEMORIA.md", ".claude/PENDENCIAS.md"],
            "docs/pending.md",
        ),
        ([".nyra/pending.md", "docs/MEMORIA.md", ".claude/PENDENCIAS.md"], ".nyra/pending.md"),
        (["docs/MEMORIA.md", ".claude/PENDENCIAS.md"], "docs/MEMORIA.md"),
        ([".claude/PENDENCIAS.md"], ".claude/PENDENCIAS.md"),
    ],
)
def test_existing_ledger_counts_in_order_docs_own_memory_pending(tmp_path, books, first):
    root = mkrepo(tmp_path, {b: "# livro\n" for b in books})
    stage(root, SHORT)
    msg = check(root, "commit", agent_dir=None)
    assert msg and f"has no line in {first};" in msg


def test_agent_folder_without_ledger_expects_pending_md_in_it(tmp_path):
    root = mkrepo(tmp_path, {".claude/settings.json": "{}\n"})
    stage(root, SHORT)
    msg = check(root, "commit", agent_dir=".claude")
    assert msg and "has no line in .claude/pending.md;" in msg


# ---- excluded ledger (<own>/ in .git/info/exclude) ----


def exclude(root, entry=".nyra/"):
    with open(Path(root) / ".git" / "info" / "exclude", "a") as fh:
        fh.write(entry + "\n")


def excluded_repo(tmp_path, ledger_text):
    root = mkrepo(tmp_path)
    exclude(root)
    write(root, {".nyra/pending.md": ledger_text})
    assert git(root, "check-ignore", ".nyra/pending.md") == ".nyra/pending.md"
    return root


def test_excluded_ledger_with_line_on_disk_allows_the_commit(tmp_path):
    root = excluded_repo(tmp_path, "# pending\n" + LINE)
    stage(root, SHORT)
    assert check(root, "commit") is None


def test_excluded_ledger_without_file_line_blocks_citing_the_ledger(tmp_path):
    root = excluded_repo(tmp_path, "# pending\n- [ ] 2026-12-08 outro.py:3: x, y\n")
    stage(root, SHORT)
    msg = check(root, "commit")
    assert msg and "a.py" in msg and ".nyra/pending.md" in msg


def test_pr_with_known_limit_and_line_in_excluded_ledger_allows(tmp_path):
    root, sha = feature(tmp_path, CODE)
    exclude(root)
    write(root, {".nyra/pending.md": "# pending\n" + LINE})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create --body 'Known limit: no GPU'") is None


def test_pr_with_known_limit_and_excluded_ledger_without_line_blocks(tmp_path):
    root, sha = feature(tmp_path, CODE)
    exclude(root)
    write(root, {".nyra/pending.md": "# pending\n- [x] 2026-12-08 a.py:1: done\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    msg = pr(root, "gh pr create --body 'Known limit: no GPU'")
    assert msg and "Known limit" in msg and "pending.md" in msg


# ---- context resolution (project.load) ----


def test_docs_index_wins_over_the_agent_folder(home):
    r = repo(home)
    put(r / "docs" / "index.md", "DOCS")
    put(r / ".nyra" / "index.md", "NYRA")
    files = project.load(run, str(r)).files
    assert files["docs/index.md"] == "DOCS" and ".nyra/index.md" not in files


def test_status_only_in_agent_folder_is_loaded(home):
    r = repo(home)
    put(r / ".nyra" / "status.md", "STATUS-NYRA")
    assert project.load(run, str(r)).files[".nyra/status.md"] == "STATUS-NYRA"


def test_docs_wins_per_file_and_the_other_falls_to_the_agent_folder(home):
    r = repo(home)
    put(r / "docs" / "index.md", "DOCS")
    put(r / ".nyra" / "index.md", "NYRA")
    put(r / ".nyra" / "status.md", "STATUS-NYRA")
    files = project.load(run, str(r)).files
    assert files["docs/index.md"] == "DOCS" and files[".nyra/status.md"] == "STATUS-NYRA"
    assert "docs/status.md" not in files and ".nyra/index.md" not in files


def test_build_includes_index_and_status(home):
    r = repo(home)
    put(r / "docs" / "index.md", "INDEX-OK")
    put(r / ".nyra" / "status.md", "STATUS-OK")
    out = context.build(project.load(run, str(r)), set())
    assert "INDEX-OK" in out and "STATUS-OK" in out
    assert out.index("INDEX-OK") < out.index("STATUS-OK")


def test_build_cuts_status_above_8000_with_note_and_keeps_the_start(home):
    r = repo(home)
    put(r / "docs" / "status.md", "COMECO" + "s" * 8994)  # 9000 chars
    out = context.build(project.load(run, str(r)), set())
    assert "COMECO" in out and "s" * 7990 in out and "s" * 8000 not in out
    assert "[docs/status.md cut at 8000 of 9000+ chars;" in out
    assert "truncated at" not in out


def test_build_cuts_index_above_6000_with_note(home):
    r = repo(home)
    put(r / "docs" / "index.md", "i" * 6500)
    out = context.build(project.load(run, str(r)), set())
    assert "[docs/index.md cut at 6000 of 6500+ chars;" in out and "i" * 6001 not in out


def test_file_without_own_cap_is_cut_at_cap_and_not_omitted(home):
    r = repo(home)
    put(r / "AGENTS.md", "a" * (context.CAP + 5000))
    out = context.build(project.load(run, str(r)), set())
    assert (
        f"[AGENTS.md cut at {context.CAP} of {context.CAP + 5000}+ chars;" in out
        and "a" * context.CAP in out
    )


# ---- third-party order and linked worktrees ----


THEIRS, MINE = "git@github.com:outro/x.git", "git@github.com:jerbao/x.git"


def commit_all(root):
    git(root, "add", "-A")
    git(root, "commit", "-qm", "c")


def checkout(home, origin, excluded=True):
    """A committed main checkout (path with a space) and a linked worktree of it."""
    main = repo(home, "main checkout")
    git(main, "remote", "add", "origin", origin)
    put(main / "docs" / "status.md", "PROJECT STATUS\n")
    if excluded:
        put(main / ".git" / "info" / "exclude", ".nyra/\n")
    put(main / ".nyra" / "status.md", "AGENT STATUS\n")
    commit_all(main)
    tree = home / "tree"
    git(main, "worktree", "add", "-q", str(tree))
    return main, tree


@pytest.mark.parametrize("origin,want", [(THEIRS, ".nyra"), (MINE, "docs")])
def test_status_and_ledger_order_follow_ownership(home, monkeypatch, origin, want):
    owners(monkeypatch, "github.com/jerbao")
    main = repo(home)
    git(main, "remote", "add", "origin", origin)
    for folder in ("docs", ".nyra"):
        put(main / folder / "status.md", folder)
        put(main / folder / "pending.md", "# pending\n")
    files = project.load(run, str(main)).files
    assert [k for k in files if k.endswith("status.md")] == [f"{want}/status.md"]
    commit_all(main)
    stage(main, SHORT)
    msg = gate.check("commit", "git commit -m x", run_in(main), project.load(run, str(main)))
    assert f"has no line in {want}/pending.md;" in msg, msg


def run_in(root):
    return lambda command, timeout: run(f"cd '{root}' && {command}", timeout)


def test_worktree_reads_the_excluded_folder_of_the_main_checkout(home, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    main, tree = checkout(home, THEIRS)
    found = project.load(run, str(tree))
    assert found.files[".nyra/status.md"] == "AGENT STATUS\n"
    assert found.shared == real(main / ".nyra")
    assert f"{real(main / '.nyra')}/ (shared by every worktree)" in context.build(found, set())
    ledger = put(main / ".nyra" / "pending.md", LINE)
    stage(tree, SHORT)
    assert gate.check("commit", "git commit -m x", run_in(tree), found) is None
    ledger.write_text("# empty\n")
    msg = gate.check("commit", "git commit -m x", run_in(tree), found)
    assert msg and real(ledger) in msg, msg


def test_versioned_own_folder_stays_the_worktrees_copy(home, monkeypatch):
    owners(monkeypatch, "github.com/jerbao")
    _, tree = checkout(home, THEIRS, excluded=False)
    (tree / ".nyra" / "status.md").write_text("TREE STATUS\n")
    found = project.load(run, str(tree))
    assert found.files[".nyra/status.md"] == "TREE STATUS\n" and found.shared is None


@pytest.mark.parametrize(
    "ignore,shared", [("/.claude/*\n!/.claude/*.md\n", False), ("/.claude/\n", True)]
)
def test_partly_ignored_agent_folder_counts_as_versioned(home, monkeypatch, ignore, shared):
    monkeypatch.setenv("REGULA_AGENT_DIR", ".claude")
    main = repo(home, "main checkout")
    put(main / ".gitignore", ignore)
    put(main / ".claude" / "status.md", "AGENT STATUS\n")
    commit_all(main)
    tree = home / "tree"
    git(main, "worktree", "add", "-q", str(tree))
    found = project.main_checkout(str(tree), project.own_dir())
    assert found == (real(main) if shared else None)


@pytest.mark.parametrize("name", ["g\rz", "g\r"], ids=["cr-inside", "cr-at-end"])
def test_main_checkout_with_a_carriage_return_in_its_path_is_found(home, name):
    main = repo(home, "main")
    put(main / ".git" / "info" / "exclude", f"{project.own_dir()}/\n")
    put(main / "a.txt")
    commit_all(main)
    # renamed after the commit: a git wrapper with a commit gate may not handle `\r` in the path
    main = main.rename(main.with_name(name))
    tree = home / "tree"
    git(main, "worktree", "add", "-q", str(tree))
    assert project.main_checkout(str(tree), project.own_dir()) == real(main)


def test_cache_stamp_watches_the_main_checkouts_status(home, hooks):  # noqa: F811
    main, tree = checkout(home, THEIRS)
    first = hooks._load(run_in(tree), str(tree))
    assert hooks._load(run_in(tree), str(tree)) is first
    (main / ".nyra" / "status.md").write_text("A LONGER AGENT STATUS\n")
    assert hooks._load(run_in(tree), str(tree)) is not first


def test_ssh_origin_with_a_port_matches_its_owner(monkeypatch):
    owners(monkeypatch, "host/owner")
    assert project.ownership("ssh://git@host:2222/owner/repo.git") == "work"
