"""regula: permissions.decide() for the terminal tool (Bash rules and path rules inside commands)."""

import pytest

import permissions
from test_permissions import rules

DENY_ENV = {"deny": ["Read(.env)", "Edit(.env)"]}


def term(r, command, **extra):
    return r.decide("terminal", {"command": command, **extra})


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "cat ./.env",
        "cat .env;",
        "cat .env|head",
        "(cat .env)",
        "cat<.env",
        "tr a b<.env",
        "echo x>.env",
        "echo x >.env",
        "cat 2>.env",
        "bash -c 'cat .env'",
        'sh -c "cat .env"',
        "bash -lc 'cat .env'",
        "eval 'cat .env'",
        "{ cat .env; }",
        "if true; then cat .env; fi",
        "timeout 5 cat .env",
        "nice -n 5 cat .env",
        "`cat .env`",
    ],
)
def test_command_touching_denied_file_is_blocked(command):
    out = term(rules(DENY_ENV), command)
    assert out and out[0] == "block", command


@pytest.mark.parametrize(
    "command",
    [
        "cat src/app.py",
        "git log --oneline",
        "grep -r TODO src",
        'echo "a;b" > notes.txt',
        "make test 2>&1 | tail",
        "cat .envrc",
        "cat a.env",
        "echo `date`",
        "xargs cat < list",
    ],
)
def test_command_without_denied_file_passes(command):
    assert term(rules(DENY_ENV), command) is None, command


def test_bash_ask_requests_approval():
    out = term(rules({"ask": ["Bash(git push *)"]}), "git push origin main")
    assert out == ("approve", "regula:Bash(git push *)")


def test_bash_deny_blocks_anywhere_in_the_line_and_beats_ask():
    r = rules({"deny": ["Bash(rm *)"], "ask": ["Bash(rm *)"]})
    assert term(r, "ls && rm x")[0] == "block"
    assert term(r, "ls") is None


def test_absolute_workdir_outside_root_is_not_judged():
    r = rules(DENY_ENV)
    assert term(r, "cat .env", workdir="/elsewhere") is None
    assert term(r, "cat .env", workdir="/repo/sub")[0] == "block"


def test_internal_error_fails_closed(monkeypatch):
    r = rules(DENY_ENV)

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(permissions, "_scan", boom)
    out = term(r, "ls")
    assert out and out[0] == "block" and "could not evaluate" in out[1]


@pytest.mark.parametrize(
    "args",
    [
        None,
        [],
        3,
        "x",
        {"command": None},
        {"command": 3},
        {"command": ["a"]},
        {"command": "cat .env\0", "workdir": 3},
        {"command": "\0"},
        {"workdir": None},
    ],
)
def test_decide_terminal_never_raises_on_odd_inputs(args):
    out = rules(DENY_ENV).decide("terminal", args)
    assert out is None or out[0] in ("block", "approve")


def test_nul_in_command_does_not_hide_denied_file():
    assert term(rules(DENY_ENV), "cat .env\0")[0] == "block"
    assert term(rules(DENY_ENV), "cat \0.env")[0] == "block"


@pytest.mark.parametrize(
    "command",
    [
        "ls;rm x",
        "ls&&rm x",
        "ls|rm x",
        "(rm x)",
        "timeout 5 rm x",
        "timeout --foreground 5 rm x",
        "nice -n 5 rm x",
        "nice -5 rm x",
        "nice rm x",
        "{ rm x; }",
        "if true; then rm x; fi",
        "! rm x",
        "FOO=1 rm x",
        "nohup rm x",
        "xargs rm x",
        "bash -c 'rm x'",
        "eval 'rm x'",
        "echo `rm x`",
        "sh -c \"bash -c 'rm x'\"",
    ],
)
def test_bash_deny_sees_command_behind_operators_and_wrappers(command):
    out = term(rules({"deny": ["Bash(rm *)"]}), command)
    assert out and out[0] == "block", command


def test_bash_deny_ignores_similar_command():
    r = rules({"deny": ["Bash(rm *)"]})
    for command in ("echo rm x", "rmdir x", "ls -rm", "bash -c 'echo hi'"):
        assert term(r, command) is None, command
