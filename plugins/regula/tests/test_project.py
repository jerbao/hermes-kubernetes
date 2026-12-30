"""regula: project.load() against real git repos in tmp_path, through a local shell Runner."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import project  # noqa: E402


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """HOME in tmp_path, no user/system git config (a global excludes file would change what is ignored)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return tmp_path


def run(command, timeout):
    done = subprocess.run(["sh", "-c", command], capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout


def repo(home, name="proj"):
    path = home / "repos" / name
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def put(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def real(p):
    return os.path.realpath(p)


def test_claude_wins_over_agents(home):
    r = repo(home)
    (r / ".claude").mkdir()
    (r / ".agents").mkdir()
    assert project.load(run, str(r)).agent_dir == ".claude"


@pytest.mark.parametrize("order", [[".agents", ".gemini", ".codex", ".cursor"]])
def test_agent_dir_priority_order(home, order):
    r = repo(home)
    for d in order:
        (r / d).mkdir()
    for d in order:
        assert project.load(run, str(r)).agent_dir == d
        (r / d).rmdir()


def test_only_nyra_dir(home):
    r = repo(home)
    (r / ".nyra").mkdir()
    assert project.load(run, str(r)).agent_dir == ".nyra"


def test_no_agent_dir_is_none_and_not_ignored(home):
    r = repo(home)
    put(r / ".gitignore", ".claude/\n")
    p = project.load(run, str(r))
    assert p.agent_dir is None
    assert p.agent_dir_ignored is False


def test_cwd_in_subdir_gives_git_root(home):
    r = repo(home)
    sub = r / "a" / "b"
    sub.mkdir(parents=True)
    assert real(project.load(run, str(sub)).root) == real(r)


def test_cwd_outside_repo_is_none(home):
    out = home / "plain"
    out.mkdir()
    assert project.load(run, str(out)) is None


def test_cwd_in_bare_repo_is_none(home):
    bare = home / "bare.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    assert project.load(run, str(bare)) is None


def test_cwd_with_space(home):
    r = repo(home, "my repo")
    put(r / "CLAUDE.md", "hi")
    p = project.load(run, str(r))
    assert p is not None and p.files["CLAUDE.md"] == "hi"


def test_files_collected_with_relative_keys(home):
    r = repo(home)
    rels = [
        "CLAUDE.md",
        "CLAUDE.local.md",
        ".mcp.json",
        ".claudeignore",
        ".claude/settings.json",
        ".claude/rules/sub/x.md",
    ]
    for rel in rels:
        put(r / rel, rel)
    put(r / ".claude/rules/skip.txt", "not md")
    p = project.load(run, str(r))
    assert set(p.files) == set(rels)
    assert all(p.files[rel] == rel for rel in rels)


def test_file_truncated_to_max_chars(home):
    r = repo(home)
    put(r / "CLAUDE.md", "y" * (project.MAX_CHARS + 5000))
    put(r / "AGENTS.md", "z" * project.MAX_CHARS)
    p = project.load(run, str(r))
    assert len(p.files["CLAUDE.md"]) == project.MAX_CHARS
    assert len(p.files["AGENTS.md"]) == project.MAX_CHARS


def test_agent_dir_ignored_true_when_gitignored(home):
    r = repo(home)
    (r / ".claude").mkdir()
    put(r / ".gitignore", ".claude/\n")
    assert project.load(run, str(r)).agent_dir_ignored is True


def test_agent_dir_ignored_false_when_not_gitignored(home):
    r = repo(home)
    (r / ".claude").mkdir()
    put(r / ".gitignore", "other/\n")
    assert project.load(run, str(r)).agent_dir_ignored is False


VALID = 'REGULA-PROJECT {"root": "/r", "agent_dir": null, "ignored": false, "files": {}}\n'


@pytest.mark.parametrize(
    "reply",
    [
        (1, VALID),
        (4, "fatal: x"),
        (0, ""),
        (0, "garbage"),
        (0, "REGULA-PROJECT {not json\n"),
        (0, "REGULA-PROJECT {}\n"),
    ],
)
def test_bad_runner_reply_raises_project_error(reply):
    with pytest.raises(project.ProjectError):
        project.load(lambda c, t: reply, "/r")


@pytest.mark.parametrize("out, snippet", [("", "''"), ("lixo\noutra linha", "outra linha")])
def test_exit_0_without_marker_error_names_marker_and_output(out, snippet):
    with pytest.raises(project.ProjectError) as e:
        project.load(lambda c, t: (0, out), "/r")
    assert "without REGULA-PROJECT line" in str(e.value)
    assert snippet in str(e.value)


def test_long_runner_error_keeps_the_last_line_in_project_error():
    out = "Traceback (most recent call last):\n" + "  frame\n" * 60 + "ValueError: boom\n"
    with pytest.raises(project.ProjectError, match="ValueError: boom"):
        project.load(lambda c, t: (1, out), "/r")


def test_exit_0_with_marker_after_noise_loads():
    p = project.load(lambda c, t: (0, "ruido\n" + VALID), "/r")
    assert p.root == "/r" and p.files == {}


def scripted(*replies):
    """Runner that answers in order and repeats the last reply, so an extra read is counted."""
    calls = []

    def run_(command, timeout):
        calls.append(command)
        return replies[min(len(calls), len(replies)) - 1]

    return run_, calls


@pytest.mark.parametrize("empty", ["", "  \n\t\n ", None])
def test_empty_exit_0_is_read_again_and_loads(empty):
    runner, calls = scripted((0, empty), (0, VALID))
    assert project.load(runner, "/r").root == "/r"
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("empty", ["", " \n", None])
def test_empty_exit_0_twice_fails_after_two_reads(empty):
    runner, calls = scripted((0, empty), (0, empty), (0, VALID))
    with pytest.raises(project.ProjectError, match="without REGULA-PROJECT line"):
        project.load(runner, "/r")
    assert len(calls) == 2


def test_empty_exit_0_then_exit_3_is_none():
    runner, calls = scripted((0, ""), (3, ""))
    assert project.load(runner, "/r") is None
    assert len(calls) == 2


@pytest.mark.parametrize(
    "code, error, snippet",
    [(5, project.ForeignBare, "bare repository"), (1, project.ProjectError, "exit code 1: boom")],
)
def test_empty_exit_0_then_failure_reports_the_second_reply(code, error, snippet):
    runner, calls = scripted((0, ""), (code, "boom"))
    with pytest.raises(error, match=snippet) as e:
        project.load(runner, "/r")
    assert type(e.value) is error and len(calls) == 2


@pytest.mark.parametrize(
    "reply", [(1, ""), (3, ""), (5, ""), (255, ""), (0, "garbage"), (0, VALID)]
)
def test_any_other_reply_is_read_only_once(reply):
    runner, calls = scripted(reply)
    try:
        project.load(runner, "/r")
    except project.ProjectError:
        pass
    assert len(calls) == 1


def test_exit_3_not_a_repo_is_none():
    assert project.load(lambda c, t: (3, ""), "/r") is None


def test_runner_exception_raises_project_error():
    def boom(c, t):
        raise RuntimeError("ssh down")

    with pytest.raises(project.ProjectError, match="ssh down"):
        project.load(boom, "/r")


def test_dubious_ownership_exit_128_raises_project_error(home, monkeypatch):
    repo_ = repo(home)
    bin_ = home / "bin"
    bin_.mkdir()
    fake = bin_ / "git"
    fake.write_text(
        "#!/bin/sh\necho \"fatal: detected dubious ownership in repository at '$2'\" >&2\nexit 128\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(project.ProjectError, match="dubious ownership"):
        project.load(run, str(repo_))


def test_file_symlink_outside_root_ignored_inside_kept(home):
    r = repo(home)
    secret = put(home / "outside" / "secret.md", "SECRET")
    put(r / "real.md", "inside")
    (r / "CLAUDE.md").symlink_to(secret)
    (r / "AGENTS.md").symlink_to(r / "real.md")
    p = project.load(run, str(r))
    assert "CLAUDE.md" not in p.files
    assert p.files["AGENTS.md"] == "inside"
    assert "SECRET" not in "".join(p.files.values())


def test_rules_dir_symlink_not_followed(home):
    r = repo(home)
    put(r / ".claude/rules/ok.md", "ok")
    put(home / "outside" / "leak.md", "LEAK")
    (r / ".claude/rules/link").symlink_to(home / "outside", target_is_directory=True)
    p = project.load(run, str(r))
    assert set(p.files) == {".claude/rules/ok.md"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads chmod 0 files")
def test_unreadable_file_skipped_load_survives(home):
    r = repo(home)
    put(r / "CLAUDE.md", "nope").chmod(0)
    put(r / "AGENTS.md", "yes")
    p = project.load(run, str(r))
    assert p is not None
    assert p.files == {"AGENTS.md": "yes"}


def rules(r, n, size=1):
    for i in range(n):
        put(r / ".claude/rules" / f"r{i:03d}.md", "x" * size)


def test_exactly_max_files_not_truncated(home):
    r = repo(home)
    rules(r, project.MAX_FILES)
    p = project.load(run, str(r))
    assert len(p.files) == project.MAX_FILES
    assert p.truncated is False


def test_over_max_files_truncated_and_stops(home):
    r = repo(home)
    rules(r, project.MAX_FILES + 1)
    p = project.load(run, str(r))
    assert len(p.files) == project.MAX_FILES
    assert p.truncated is True


def test_over_max_total_chars_truncated_and_stops(home):
    r = repo(home)
    n = project.MAX_TOTAL // 30000 + 1
    rules(r, n, 30000)
    p = project.load(run, str(r))
    assert p.truncated is True
    assert 0 < len(p.files) < n
    assert sum(map(len, p.files.values())) <= project.MAX_TOTAL


def test_below_limits_not_truncated(home):
    r = repo(home)
    put(r / "CLAUDE.md", "x")
    assert project.load(run, str(r)).truncated is False


def test_rules_order_sorted(home):
    r = repo(home)
    for rel in ["b/z.md", "a/y.md", "b/a.md", "a/b.md", "top.md"]:
        put(r / ".claude/rules" / rel)
    p = project.load(run, str(r))
    got = [k for k in p.files if k.startswith(".claude/rules/")]
    assert got == [
        ".claude/rules/top.md",
        ".claude/rules/a/b.md",
        ".claude/rules/a/y.md",
        ".claude/rules/b/a.md",
        ".claude/rules/b/z.md",
    ]


def test_rules_dir_symlink_inside_root_not_followed(home):
    r = repo(home)
    put(r / "docs/in.md", "in")
    put(r / ".claude/rules/ok.md", "ok")
    (r / ".claude/rules/link").symlink_to(r / "docs", target_is_directory=True)
    assert set(project.load(run, str(r)).files) == {".claude/rules/ok.md"}


def test_rules_order_sorted_many_entries(home):
    r = repo(home)
    names = [f"{c}{i}" for i in range(2) for c in "qwertzuiopasdfghjklyxcv"]
    for n in names:
        put(r / ".claude/rules" / n / "f.md")
        put(r / ".claude/rules" / f"{n}.md")
    got = [k for k in project.load(run, str(r)).files if k.startswith(".claude/rules/")]
    assert len(got) == 2 * len(names)
    top = [k for k in got if k.count("/") == 2]
    sub = [k for k in got if k.count("/") == 3]
    assert top == sorted(top) and sub == sorted(sub)
