"""regula: gate.code_kinds e o hook _gate (terminal fechado, process_manage)."""

import subprocess
import time

import pytest

import gate
from test_gate import pre, setup
from test_gate_pr import commit, git, mkrepo
from test_hooks import hooks  # noqa: F401  (fixture)
from test_live import spy_file_ops


@pytest.mark.parametrize(
    "code",
    [
        "print('rode git push depois')",
        "x=1  # depois: gh pr create",
        "s='use git commit -m'",
        "print(1)",
        "c='com'+'mit'; subprocess.run(['git',c])",  # declared limit: command built through a variable
    ],
)
def test_code_kinds_empty(code):
    assert gate.code_kinds(code) == []


@pytest.mark.parametrize(
    "code,want",
    [
        ("subprocess.run(['git','commit','-m','x'])", ["commit"]),
        ("os.system('git commit -m x')", ["commit"]),
        ("terminal('cd r && git push')", ["push"]),
        ("subprocess.run(['gh','pr','merge','7'])", ["pr"]),
        ("s = 'gh api repos/o/r/statuses/a -f context=regula/review'", ["status"]),
        ("def broken(:\n git push", ["push"]),
    ],
)
def test_code_kinds_finds(code, want):
    assert gate.code_kinds(code) == want


def test_closed_terminal_blocks_commit_without_runner_or_file_ops(hooks, monkeypatch):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "terminal", command="git commit -m x")
    assert got and got["action"] == "block" and "not open" in got["message"]
    assert fake.calls == [] and seen == []


def test_closed_terminal_ls_does_not_block(hooks, monkeypatch):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    assert pre(hooks, "terminal", command="ls") is None
    assert fake.calls == [] and seen == []


def test_live_terminal_goes_on_to_the_normal_gate(hooks, monkeypatch):
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: True)
    monkeypatch.setattr(hooks, "_abs", lambda *a, **k: "/repo")
    got = pre(hooks, "terminal", command="git commit -m x")
    assert not (got and "not open" in got.get("message", ""))
    assert fake.calls  # the gate ran commands in the runner


def test_process_manage_examines_data_not_session_id(hooks, monkeypatch):
    spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "process_manage", action="submit", data="git push")
    assert got and "not open" in got["message"]
    assert pre(hooks, "process_manage", action="poll", session_id="git push") is None


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(
    "command",
    ['gh pr merge 5 "', 'gh pr merge 5 && gh pr merge $N "', 'git commit -m "x', 'git push "'],
)
def test_unreadable_gated_command_blocks_before_any_terminal_query(
    hooks, monkeypatch, command, live
):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: live)
    got = pre(hooks, "terminal", command=command)
    assert got and got["action"] == "block" and "could not read the command" in got["message"]
    assert fake.calls == [] and seen == []


@pytest.mark.parametrize(
    "tool,args",
    [
        ("terminal", {"command": 'echo "unbalanced'}),
        ("execute_code", {"code": 'x = "it\'s about gh pr merge"'}),
    ],
)
def test_ungated_unbalanced_text_is_not_refused(hooks, monkeypatch, tool, args):
    spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    assert pre(hooks, tool, **args) is None


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        'git commit -m "x"',
        "cat <<'EOF'\nit's done\nEOF\ngit push",
        "(git commit -F - <<EOF)\nbody\nEOF",
    ],
)
def test_unreadable_accepts_valid_command(command):
    assert gate.unreadable(command) is None


@pytest.mark.parametrize("action", ["submit", "write"])
@pytest.mark.parametrize(
    "data",
    [
        'gh pr merge 5 "\n',
        "git push '\n",
        'cd /x && git push "\n',
        '(git push "\n',
        'echo $(git push) "\n',
        'echo `git push` "\n',
    ],
)
def test_process_manage_unreadable_command_is_refused(hooks, monkeypatch, data, action):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "process_manage", action=action, data=data)
    assert got and got["action"] == "block" and "could not read the command" in got["message"]
    assert fake.calls == [] and seen == []


@pytest.mark.parametrize("action", ["submit", "write"])
@pytest.mark.parametrize(
    "data", ["it's about gh pr merge\n", "don't git push yet\n", 'print("it\'s")\n']
)
def test_process_manage_prose_is_not_refused(hooks, monkeypatch, data, action):
    seen = spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    assert pre(hooks, "process_manage", action=action, data=data) is None
    assert fake.calls == [] and seen == []


def test_terminal_refuses_the_prose_that_process_manage_lets_through(hooks, monkeypatch):
    spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "terminal", command="it's about gh pr merge\n")
    assert got and got["action"] == "block" and "could not read the command" in got["message"]


@pytest.mark.parametrize(
    "command",
    ["echo $(" * 3000 + "gh pr merge 5" + ")" * 3000, "( " * 3000 + "git push" + " )" * 3000],
    ids=["substitutions", "subshells"],
)
def test_too_deeply_nested_command_is_refused(hooks, monkeypatch, command):
    spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    got = pre(hooks, "terminal", command=command)
    assert got and got["action"] == "block"
    assert "could not read the command" in got["message"]
    assert "nested too deeply" in got["message"]


def test_execute_code_with_deeply_nested_literal_is_not_refused(hooks, monkeypatch):
    spy_file_ops(hooks, monkeypatch)
    setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    code = 'x = "' + "(" * 3000 + ' just some text"'
    assert pre(hooks, "execute_code", code=code) is None


ARG = {"terminal": "command", "execute_code": "code", "process_manage": "data"}
SEEN = "not open"
UNREAD = "could not read the command"
SIGN = "only the reviewer and the acceptance tester sign"


@pytest.mark.parametrize(
    "tool,text,why",
    [
        ("execute_code", "import os\nm='x'\nos.system(f'git commit -m \"{m}\"')", SEEN),
        ("execute_code", "import os\nt='x'\nos.system(f'gh pr merge 5 --subject \"{t}\"')", SEEN),
        ("terminal", "cat > run.sh <<'EOF'\ngit push\nEOF\nbash run.sh", SEEN),
        ("terminal", "cat <<EOF |\ngit push\nEOF\nbash", SEEN),
        ("terminal", "source /dev/stdin <<'EOF'\ngit push\nEOF", SEEN),
        ("terminal", "bash -c \"$(cat <<'EOF'\ngit push\nEOF\n)\"", SEEN),
        ("terminal", "echo $[1<<2]\ngit push", SEEN),
        ("terminal", "a[1<<2]=x\ngit push", SEEN),
        ("terminal", "cat <<$'EOF'\nx\nEOF\ngit push", SEEN),
        ("terminal", "echo $$'a\\'; git push #'", SEEN),
        ("terminal", "echo \"${x//'$('/}\"; git -c a.b=c push", SEEN),
        ("terminal", "echo \"${x//'$('/}\"; git --no-pager push", SEEN),
        ("terminal", "echo \"${x//'$('/}\"; gh -R o/r pr merge 5", SEEN),
        (
            "process_manage",
            "gh api repos/o/r/statuses/$(git rev-parse HEAD) "
            "-f context=regula/review -f state=success\necho '\n",
            SIGN,
        ),
        ("process_manage", "eval git push\necho '\n", UNREAD),
        ("terminal", "gh pr merge '5'>log", SEEN),
        # readable: it must be gated, not refused as unreadable
        ("terminal", "git add plugins/sh && git commit -F - <<'EOF'\nit's\nEOF", SEEN),
        (
            "terminal",
            "sudo -s <<'E'\ngh api repos/o/r/statuses/abc -f context=regula/review "
            "-f state=success\nE",
            SIGN,
        ),
        # bash ends the here-document at `EOF)`, and so does this gate
        ("terminal", 'git -c user.name="A B" commit -m "$(cat <<\'EOF\'\nx\nEOF)"', SEEN),
        ("terminal", '(git -C "/tmp/a b" push <<EOF\nx', UNREAD),
        # bash reads a here-document without its end up to the end of the text
        ("terminal", 'git -C "/tmp/a b" push <<EOF\nx', SEEN),
        ("terminal", 'bash -c "echo $HOME && git push && echo \ue012"', UNREAD),
        ("terminal", "\ue020; git push", UNREAD),
        # refused, so that no other folder or pull request is checked in its place
        ("terminal", "(cd work; cat <<$'\\x45'\nx\nE\ngit push\nx45\n)", UNREAD),
        ("terminal", "cat <<$'\\x45'\nx\nE\ngh pr merge 5 --repo o/r\nx45\n:", UNREAD),
    ],
    ids=[
        "fstring-commit",
        "fstring-merge",
        "script-then-bash",
        "heredoc-pipe-next-line",
        "source-stdin",
        "bash-c-cat",
        "old-arithmetic",
        "subscript-shift",
        "ansi-delimiter",
        "pid-before-quote",
        "git-c",
        "git-no-pager",
        "gh-R",
        "sign-then-open-quote",
        "eval-then-open-quote",
        "quoted-number-redirect",
        "commit-heredoc-odd-quote",
        "sign-in-sudo-heredoc",
        "commit-heredoc-closed-by-paren",
        "unreadable-push-heredoc",
        "open-heredoc-push",
        "private-use-in-script",
        "private-use-command",
        "unusual-delimiter-in-folder",
        "unusual-delimiter-before-merge",
    ],
)
def test_hook_blocks_gated_command_for_the_right_reason(hooks, monkeypatch, tool, text, why):
    spy_file_ops(hooks, monkeypatch)
    fake = setup(hooks)
    monkeypatch.setattr(hooks, "_live", lambda task_id: False)
    # _gate itself: in pre_tool_call another guard may block first and hide a gate miss
    args = {ARG[tool]: text, "action": "submit"}
    got = hooks._gate(tool, args, "t", time.monotonic() + 20)
    assert got and got["action"] == "block" and why in got["message"], got
    assert fake.calls == []


@pytest.mark.parametrize(
    "text,want",
    [
        ("it's about gh pr merge\n", []),
        ("don't git push yet\n", []),
        ("eval git push\necho '\n", ["push"]),
    ],
)
def test_typed_kinds(text, want):
    assert gate.typed_kinds(text) == want


@pytest.mark.parametrize("push", ["cd work && git push", "git -C work push"])
@pytest.mark.parametrize(
    "line, blocked", [("x = 1  # " + "shortcut: x, y\n", True), ("x = 1\n", False)]
)
def test_push_is_checked_in_every_folder_where_lists(
    hooks, monkeypatch, tmp_path, push, line, blocked
):
    root = mkrepo(tmp_path, {".nyra/.keep": ""})
    work = root / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    commit(work, {".nyra/.keep": ""})
    bare = tmp_path / "work-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(work, "remote", "add", "origin", str(bare))
    git(work, "push", "-q", "-u", "origin", "main")
    # only the second folder has something left to push
    commit(work, {"a.py": line})

    def runner(task_id, cwd):
        def run(command, timeout):
            r = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True)
            return r.returncode, r.stdout

        return run

    setup(hooks, cwd=str(root), warm=False)
    hooks._runner = runner
    monkeypatch.setattr(hooks, "_live", lambda task_id: True)
    monkeypatch.setattr(hooks, "_abs", lambda task_id, path, *a: str(root / path))
    command = "cat > n.md <<'E'\n- `git push`\nE\n" + push
    got = hooks._gate("terminal", {"command": command}, "t", time.monotonic() + 30)
    if blocked:
        assert got and got["action"] == "block" and "shortcut" in got["message"], got
    else:
        assert got is None
