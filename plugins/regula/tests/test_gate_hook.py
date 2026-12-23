"""regula: gate.code_kinds e o hook _gate (terminal fechado, process_manage)."""

import pytest

import gate
from test_gate import pre, setup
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
    ["git push", 'git commit -m "x"', "cat <<'EOF'\nit's done\nEOF\ngit push"],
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
    ["echo $(" * 3000 + "gh pr merge 5" + ")" * 3000, "(" * 3000 + "git push" + ")" * 3000],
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
