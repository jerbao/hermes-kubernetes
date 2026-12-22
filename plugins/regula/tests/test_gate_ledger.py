"""regula: gate.check for the shortcut ledger on commit and push, with real git repos."""

import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import gate  # noqa: E402
from test_gate_pr import Run, commit, found, git, mkrepo, write  # noqa: E402

LEDGER = ".nyra/PENDENCIAS.md"
BASE = {LEDGER: "# Pendencias\n"}


def stage(root, files):
    write(root, files)
    git(root, "add", "-A")


def check(root, kind, **kw):
    run = Run(root)
    msg = gate.check(kind, f"git {kind}", run, found(root, **kw))
    assert len(run.calls) == 1
    return msg


def test_commit_with_shortcut_and_ledger_line_allows(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(
        root,
        {
            "a.py": "x = 1  # shortcut: x, y\n",
            LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n",
        },
    )
    assert check(root, "commit") is None


def test_commit_with_shortcut_without_ledger_line_blocks_citing_the_ledger(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert msg and LEDGER in msg


def test_commit_with_shortcut_without_line_uses_the_ledger_single_format(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1  # " + "shortcut: x, y\n"})
    assert gate.LEDGER_LINE in check(root, "commit")


def test_commit_without_shortcut_allows(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": "x = 1\n"})
    assert check(root, "commit") is None


def test_repo_with_docs_memory_uses_that_ledger(tmp_path):
    root = mkrepo(tmp_path, {"docs/MEMORIA.md": "# Memoria\n"})
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert msg and "docs/MEMORIA.md" in msg and LEDGER not in msg
    stage(root, {"docs/MEMORIA.md": "# Memoria\n- [ ] 2026-12-06 a.py:1: x, y\n"})
    assert check(root, "commit") is None


def test_shortcut_with_card_id_passes_on_commit_and_blocks_on_push(tmp_path):
    root = mkrepo(tmp_path, BASE)
    git(root, "checkout", "-q", "-b", "feat")
    stage(
        root,
        {
            "a.py": "x = 1  # shortcut: [t_aaaaaaaa]\n",
            LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: [t_aaaaaaaa]\n",
        },
    )
    assert check(root, "commit") is None
    git(root, "commit", "-qm", "c")
    assert check(root, "push")


def test_shortcut_with_full_text_passes_on_push(tmp_path):
    root = mkrepo(tmp_path, BASE)
    git(root, "checkout", "-q", "-b", "feat")
    commit(
        root,
        {
            "a.py": "x = 1  # shortcut: x, y\n",
            LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n",
        },
    )
    assert check(root, "push") is None


def test_push_without_upstream_uses_origin_head_and_catches_unregistered_shortcut(tmp_path):
    root = mkrepo(tmp_path, BASE)
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "push")
    assert msg and LEDGER in msg


def test_push_without_remote_blocks_with_the_reason(tmp_path):
    root = mkrepo(tmp_path, BASE, bare=False)
    commit(root, {"a.py": "x = 1\n"})
    msg = check(root, "push")
    assert msg and "remote" in msg.lower()


def test_no_agent_folder_and_no_memory_asks_once_when_origin_is_github(tmp_path):
    root = mkrepo(tmp_path, bare=False, url="git@github.com:jerbao/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert (
        msg
        and "ask the user once" in msg
        and "docs/pending.md" in msg
        and ".nyra/pending.md" in msg
    )


def test_no_agent_folder_and_no_memory_asks_the_user_when_origin_is_another_host(tmp_path):
    root = mkrepo(tmp_path, bare=False, url="git@gitlab.example.com:team/x.git")
    stage(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = check(root, "commit")
    assert (
        msg
        and "ask the user before creating docs/pending.md" in msg
        and ".nyra/pending.md" not in msg
    )


def test_slash_slash_and_slash_star_comments_also_count(tmp_path):
    root = mkrepo(tmp_path, BASE)
    for name, line in (
        ("a.go", "x := 1 // shortcut: x, y\n"),
        ("b.c", "int x; /* shortcut: x, y */\n"),
    ):
        stage(root, {name: line})
        msg = check(root, "commit")
        assert msg and LEDGER in msg, name
        git(root, "reset", "-q")
        (root / name).unlink()


def test_shortcut_word_outside_a_comment_does_not_count(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(root, {"a.py": 'shortcut = "shortcut: y"\n', "n.md": "shortcut: y\n"})
    assert check(root, "commit") is None


def test_commit_with_pathspec_takes_the_working_tree_and_blocks_shortcut_without_line(tmp_path):
    root = mkrepo(tmp_path, {**BASE, "a.py": "x = 0\n"})
    write(root, {"a.py": "x = 1  # shortcut: x, y\n"})
    msg = gate.check("commit", "git commit a.py -m x", Run(root), found(root))
    assert msg and LEDGER in msg


def test_ledger_line_for_another_file_does_not_cover_the_shortcut(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(
        root,
        {
            "a.py": "x = 1  # shortcut: x, y\n",
            LEDGER: "# Pendencias\n- [ ] 2026-12-06 data.py:3: x, y\n",
        },
    )
    msg = check(root, "commit")
    assert msg and "a.py" in msg and LEDGER in msg


def test_ledger_line_in_file_line_format_covers_the_shortcut(tmp_path):
    root = mkrepo(tmp_path, BASE)
    stage(
        root,
        {
            "a.py": "x = 1  # shortcut: x, y\n",
            LEDGER: "# Pendencias\n- [ ] 2026-12-06 a.py:1: x, y\n",
        },
    )
    assert check(root, "commit") is None
