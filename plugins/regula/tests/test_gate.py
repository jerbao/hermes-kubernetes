"""regula: pre_tool_call / transform_tool_result gates in __init__.py with a recording fake Runner."""

import json
import os
import shlex
import subprocess
import sys
import types
from pathlib import Path

import pytest

import gate
import project
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)

CFG = {"permissions": {"deny": ["Read(.env)", "Edit(.env)"], "ask": ["Edit(docs/**)"]}}


def found(root="/repo"):
    return project.Project(root, ".claude", {".claude/settings.json": json.dumps(CFG)}, False)


class Fake:
    def __init__(self, *replies):
        self.calls, self.replies = [], list(replies)

    def __call__(self, task_id, cwd):
        def run(command, timeout):
            self.calls.append(command)
            return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]

        return run


def setup(hooks, fake=None, cwd="/repo", warm=True):
    hooks.state.cwd = cwd
    hooks._runner = fake or Fake((0, ""))
    if warm:
        hooks._CACHE[cwd] = ("", found())
    return hooks._runner


def pre(hooks, tool, **args):
    return hooks.pre_tool_call(tool_name=tool, args=args, task_id="t")


def test_register_wires_seven_hooks(hooks):
    seen = {}
    hooks.register(type("C", (), {"register_hook": lambda self, n, f: seen.__setitem__(n, f)})())
    assert seen == {
        "pre_llm_call": hooks.pre_llm_call,
        "post_tool_call": hooks.post_tool_call,
        "pre_tool_call": hooks.pre_tool_call,
        "transform_tool_result": hooks.transform_tool_result,
        "post_llm_call": hooks.post_llm_call,
        "on_session_finalize": hooks.on_session_finalize,
        "pre_verify": hooks.pre_verify,
    }


def test_register_wires_the_command_when_the_host_has_register_command(hooks):
    cmds = {}
    ctx = type(
        "C",
        (),
        {
            "register_hook": lambda self, n, f: None,
            "register_command": lambda self, name, fn, *a, **k: cmds.__setitem__(name, fn),
        },
    )()
    hooks.register(ctx)
    assert cmds == {"regula": hooks._command}
    listed = hooks.hooks.command("list")
    assert hooks._command("list") == "\n".join(
        [listed] + ([hooks._RISK] if hooks._exposed() else [])
    )


def test_denied_read_file_blocks(hooks):
    setup(hooks)
    out = pre(hooks, "read_file", path=".env")
    assert out["action"] == "block" and "Read(.env)" in out["message"]
    assert pre(hooks, "read_file", path="ok.txt") is None


def test_ask_rule_requests_approval_with_rule_key(hooks):
    setup(hooks)
    out = pre(hooks, "write_file", path="docs/a.md")
    assert out["action"] == "approve" and out["rule_key"] == "regula:Edit(docs/**)"
    assert "Edit(docs/**)" in out["message"] and "write_file" in out["message"]


def test_terminal_and_search_files_also_go_through_the_gate(hooks):
    setup(hooks)
    assert pre(hooks, "terminal", command="cat .env")["action"] == "block"
    assert pre(hooks, "search_files", path=".env")["action"] == "block"
    assert pre(hooks, "patch", path=".env")["action"] == "block"


def test_tool_outside_the_gate_passes_without_calling_the_runner(hooks):
    fake = setup(hooks, Fake((1, "")), warm=False)
    for tool in ("web_search", "memory", "todo"):
        assert pre(hooks, tool, path=".env") is None
    assert fake.calls == []


def test_warm_cache_does_not_call_the_runner(hooks):
    fake = setup(hooks)
    pre(hooks, "read_file", path="a")
    pre(hooks, "terminal", command="ls")
    assert fake.calls == []


REPLY = "REGULA-PROJECT " + json.dumps(
    {
        "root": "/repo",
        "agent_dir": ".claude",
        "ignored": False,
        "files": {".claude/settings.json": json.dumps(CFG)},
    }
)


@pytest.mark.parametrize("path, blocked", [("ok.txt", False), (".env", True)])
def test_cold_load_with_lost_output_is_read_again_and_applies_the_rules(hooks, path, blocked):
    fake = setup(hooks, Fake((0, ""), (0, REPLY)), warm=False)
    out = pre(hooks, "read_file", path=path)
    if blocked:
        assert out["action"] == "block" and "Read(.env)" in out["message"]
    else:
        assert out is None
    assert len(fake.calls) == 2


def test_cold_load_with_output_lost_twice_blocks(hooks):
    fake = setup(hooks, Fake((0, ""), (0, ""), (0, REPLY)), warm=False)
    out = pre(hooks, "read_file", path="ok.txt")
    assert out["action"] == "block" and "without REGULA-PROJECT line" in out["message"]
    assert len(fake.calls) == 2


def slow_first_read(hooks, monkeypatch, cost):
    """Cold cache, fake clock: the first read takes `cost` seconds and loses its output."""
    now, timeouts = [1000.0], []

    def run(command, timeout):
        timeouts.append(timeout)
        if len(timeouts) > 1:
            return 0, REPLY
        now[0] += cost
        return 0, ""

    monkeypatch.setattr(hooks, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    setup(hooks, lambda task_id, cwd: run, warm=False)
    return timeouts


def test_second_read_gets_only_the_time_left_of_the_hook(hooks, monkeypatch):
    timeouts = slow_first_read(hooks, monkeypatch, hooks._DEADLINE - 5)
    assert pre(hooks, "read_file", path="ok.txt") is None
    assert timeouts == [hooks._COLD_TIMEOUT, 5]


def test_no_second_read_once_the_hook_time_is_used(hooks, monkeypatch):
    timeouts = slow_first_read(hooks, monkeypatch, hooks._DEADLINE)
    out = pre(hooks, "read_file", path="ok.txt")
    assert out["action"] == "block" and "hook time budget used" in out["message"]
    assert len(timeouts) == 1


def test_non_dict_args_do_not_raise(hooks):
    setup(hooks)
    for args in (None, [], "x", 3):
        assert hooks.pre_tool_call(tool_name="read_file", args=args, task_id="t") is None


def test_quick_load_failure_blocks_with_retry_now_and_is_not_cached(hooks):
    fake = setup(hooks, Fake((1, "boom")), warm=False)
    first = pre(hooks, "read_file", path="x")
    assert (
        first["action"] == "block"
        and first["message"].endswith("; retry now)")
        and len(fake.calls) == 1
    )
    again = pre(hooks, "terminal", command="ls")
    assert again["action"] == "block" and "retry now" in again["message"] and len(fake.calls) == 2
    assert pre(hooks, "web_search", query="q") is None and len(fake.calls) == 2


def test_negative_cache_expires_after_30s(hooks):
    fake = setup(hooks, Fake((1, "boom")), warm=False)
    key = ("t", "/repo")
    hooks._FAILED[key] = (hooks.time.monotonic() - 1, "old", float(hooks._FAIL_TTL))
    assert "retry in" in pre(hooks, "read_file", path="x")["message"] and len(fake.calls) == 0
    hooks._FAILED[key] = (
        hooks.time.monotonic() - hooks._FAIL_TTL - 1,
        "old",
        float(hooks._FAIL_TTL),
    )
    pre(hooks, "read_file", path="x")
    assert len(fake.calls) == 1


def test_not_a_repo_exit_3_returns_none(hooks):
    fake = setup(hooks, Fake((3, "")), warm=False)
    assert pre(hooks, "read_file", path=".env") is None and len(fake.calls) == 1


def test_internal_error_in_decide_blocks(hooks, monkeypatch):
    setup(hooks)
    monkeypatch.setattr(hooks.permissions.Rules, "decide", lambda *a, **k: 1 / 0)
    assert pre(hooks, "terminal", command="ls")["action"] == "block"


def test_cwd_tilde_is_resolved_by_the_runner_and_the_rules_apply(hooks):
    fake = setup(hooks, Fake((0, "motd\n/repo\n/repo\n")), cwd="~", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    assert pre(hooks, "read_file", path=".env")["action"] == "block"
    assert fake.calls == ["(cd ~ && pwd -P && cd ~ && pwd)"]
    assert pre(hooks, "read_file", path="ok") is None and len(fake.calls) == 1


def test_cwd_tilde_with_subfolder_keeps_the_tilde_unquoted(hooks):
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="~/my dir", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["(cd ~/'my dir' && pwd -P && cd ~ && pwd)"]


def test_cwd_resolution_failure_blocks_read_but_not_web_search(hooks):
    fake = setup(hooks, Fake((1, "")), cwd="~", warm=False)
    out = pre(hooks, "read_file", path="x")
    assert out["action"] == "block" and "cannot resolve" in out["message"]
    assert pre(hooks, "web_search", query="q") is None
    fake.replies = [(0, "relative/path\n")]
    hooks._FAILED.clear()
    assert pre(hooks, "patch", path="x")["action"] == "block"


@pytest.mark.parametrize("cwd", ["~/a'b", "~/a$(touch PWNED)b", "/tmp/a'b", "/tmp/x$(touch PWNED)"])
def test_malicious_cwd_runs_nothing_and_is_quoted(hooks, tmp_path, cwd):
    sent = []

    def real(task_id, c):
        def run(command, timeout):
            sent.append(command)
            done = subprocess.run(
                ["sh", "-c", command], capture_output=True, text=True, timeout=10, cwd=tmp_path
            )
            return done.returncode, done.stdout

        return run

    setup(hooks, cwd=cwd, warm=False)
    hooks._runner = real
    out = pre(hooks, "read_file", path="x")
    if cwd.startswith(
        "~/"
    ):  # nonexistent absolute cwd = no project (passes); quoting is still proven below
        assert out["action"] == "block"
    assert (
        not list(tmp_path.rglob("PWNED"))
        and not os.path.exists("PWNED")
        and not os.path.exists("/tmp/PWNED")
    )
    quoted = shlex.quote(cwd[2:] if cwd.startswith("~/") else cwd)
    assert any(quoted in c for c in sent), sent


def search(hooks, **data):
    return hooks.transform_tool_result(
        tool_name="search_files", args={}, result=json.dumps(data), task_id="t"
    )


def test_transform_removes_denied_matches_and_discounts_total(hooks):
    setup(hooks)
    out = json.loads(
        search(
            hooks,
            total_count=3,
            matches=[
                {"path": ".env", "line": 1, "content": "K=1"},
                {"path": "a.py", "line": 2, "content": "v"},
                {"path": "sub/.env", "line": 1, "content": "z"},
            ],
        )
    )
    assert [m["path"] for m in out["matches"]] == ["a.py"] and out["total_count"] == 1
    assert out["_regula"] == "[regula: 2 results hidden by project permissions]"


def test_transform_files_and_counts_with_one_result(hooks):
    setup(hooks)
    out = json.loads(search(hooks, total_count=2, files=[".env", "ok.py"]))
    assert (
        out["files"] == ["ok.py"]
        and out["total_count"] == 1
        and "1 result hidden" in out["_regula"]
    )
    out = json.loads(search(hooks, total_count=2, counts={".env": 3, "ok.py": 1}))
    assert out["counts"] == {"ok.py": 1} and "1 result hidden" in out["_regula"]


def test_transform_matches_text_removes_denied_file_with_its_lines(hooks):
    setup(hooks)
    out = json.loads(
        search(hooks, total_count=3, matches_text="a.py\n  1: x\n.env\n  4: y\n  5: z")
    )
    assert out["matches_text"] == "a.py\n  1: x" and "2 results hidden" in out["_regula"]


def test_transform_without_denied_returns_none(hooks):
    setup(hooks)
    assert search(hooks, total_count=1, files=["ok.py"], matches=[{"path": "ok.py"}]) is None


def test_transform_ignores_other_tools_and_invalid_result(hooks):
    setup(hooks)
    assert (
        hooks.transform_tool_result(
            tool_name="read_file", result=json.dumps({"files": [".env"]}), task_id="t"
        )
        is None
    )
    for result in ("not json", "[1]", None, 3):
        assert (
            hooks.transform_tool_result(tool_name="search_files", result=result, task_id="t")
            is None
        )


def test_transform_does_not_call_the_runner_with_cold_cache(hooks):
    fake = setup(hooks, warm=False)
    assert search(hooks, total_count=1, files=[".env"]) is None and fake.calls == []


@pytest.mark.parametrize(
    "command,expected",
    [
        # to bash `\r` and `\f` are letters: they end no delimiter and start no comment
        ("cat <<E\r\nx\r\nE\r\ngit push;\r\nE\n:", ["push"]),
        ("cat <<'E'\r\nx\r\nE\r\ngit push;\r\nE\n:", ["push"]),
        ("cat <<E\f\nx\nE\f\ngit push;\nE\n:", ["push"]),
        ("echo a\r# ; git push", ["push"]),
        ("git push\r", ["push"]),
        ("echo a # ; git push", []),
        ("cat <<E\ngit push\nE\n", []),
    ],
)
def test_kinds_reads_carriage_return_and_form_feed_as_bash_does(command, expected):
    assert gate.kinds(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        # bash runs the push in each of these
        "echo a\r\\\n# ; git push",
        "cat <<$'\\x45'\nx\nE\ngit push\nx45\n:",
        "cat << \\\n E\nE\ngit push\n\n:",
        "X=1\r2 git push",
        "git -c a.b=x\ry push",
    ],
)
def test_kinds_counts_a_mention_when_bash_reads_the_text_oddly(command):
    assert "push" in gate.kinds(command)


@pytest.mark.parametrize(
    "command",
    [
        "cat > n.md <<'EOF'\nrun git push\nEOF\n",
        "cat <<'END-DOC'\ngit push\nEND-DOC\n",
        'cat <<"E"\ngit push\nE\n',
        "cat <<\\E\ngit push\nE\n",
        "cat <<-E\n\tgit push\n\tE\n",
        "cat <<<x # git push",
        "echo a\r\nls\r\n",
        "cat > n.md <<'E'\r\ngit push\r\nE\r\n",
        "cat > n.md <<'E'\ngit push\nE\n",
        "cat > a.cpp <<'E'\n// git push\nstd::cout << \"hello world\";\nE\n",
        "echo $((1<<$n)); git log origin/push",
        "gh pr comment 5 --body 'pronto\u00a0para merge'",
    ],
)
def test_kinds_ignores_a_mention_in_plain_text(command):
    assert gate.kinds(command) == []


def test_kinds_reads_a_commit_message_heredoc_as_only_a_commit():
    command = "git commit -m \"$(cat <<'EOF'\nfix (a)\n\ngit push\nEOF\n)\""
    assert gate.kinds(command) == ["commit"]


@pytest.mark.parametrize(
    "command",
    [
        # inside a substitution bash also ends a here-document at `E)`, so it runs the push
        "echo \"$(cat <<'E'\nx\nE)\"\ngit push\necho \"$(cat <<'E'\ny\nE\n)\"",
        "echo \"$(cat <<'E'\nx\nE )\"\ngit push\necho \"$(cat <<'E'\ny\nE\n)\"",
        "cat <(cat <<E\nx\nE)\ngit push\ncat <(cat <<E\ny\nE\n)",
        "echo $(cat <<-E\n\tx\n\tE)\ngit push\necho $(cat <<-E\n\ty\n\tE\n)",
        "echo ${ cat <<E\nx\nE}\ngit push\necho ${ cat <<E\ny\nE\n}",
        "echo $( (cat <<E\nx\nE) )\ngit push\necho $( (cat <<E\ny\nE\n) )",
        # a continued line inside the body is ordinary text, not a reason to refuse
        "echo $(cat <<E\nx\\\ny\nE\n)\ngit push",
    ],
    ids=["paren", "space-paren", "process", "tabs", "funsub", "subshell", "continued-body"],
)
def test_heredoc_closed_on_its_delimiter_line_is_read(command):
    assert "push" in gate.kinds(command)
    assert gate.unreadable(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cat <<- $'\\x45'\nx\nE\ngit push\nx45\n:",
        "cat <<- \\\n E\nE\ngit push\n\n:",
        "cat <<A\\\nB\nx\nAB\ngit push\nA\n:",
        'cat <<"a\\b"\nx\na\\b\ngit push\nab\n:',
        "cat <<$(a)\nx\n$(a)\ngit push\n$\n:",
        'echo "$\\\n(git push)"',
        "git -C work -c a.b=x\ry push",
        "echo $(cat <<E\nx\nE\\\n)\ngit push\necho $(cat <<E\ny\nE\n)",
        "echo $(cat <<EF\nx\nE\\\nF)\ngit push\necho $(cat <<EF\ny\nEF\n)",
    ],
    ids=[
        "ansi-delimiter",
        "continued-delimiter",
        "continued-in-delimiter",
        "backslash-in-quotes",
        "substitution-delimiter",
        "continued-dollar",
        "cr-in-word",
        "continued-closing-line",
        "continued-inside-delimiter",
    ],
)
def test_text_that_cannot_be_split_as_bash_does_is_unreadable(command):
    code = f"subprocess.run({command!r}, shell=True)"
    for found in (gate.kinds(command), gate.typed_kinds(command), gate.code_kinds(code)):
        assert "push" in found
    assert gate.unreadable(command)


# a subprocess, so that a blow-up fails the test instead of hanging the run
def test_a_long_run_of_carriage_returns_is_read_in_bounded_time():
    code = "import gate; gate.kinds('\\r' * 200_000)"
    plugin = Path(gate.__file__).parent
    subprocess.run([sys.executable, "-c", code], cwd=plugin, check=True, timeout=5)


def test_transform_does_not_hide_result_of_ask_rule(hooks):
    setup(hooks)
    hooks._CACHE["/repo"] = (
        "",
        project.Project(
            "/repo",
            ".claude",
            {".claude/settings.json": json.dumps({"permissions": {"ask": ["Read(docs/**)"]}})},
            False,
        ),
    )
    assert search(hooks, total_count=1, files=["docs/a.md"]) is None


# ---- a read that always prints is run once more when its output is lost ----

LOST = [(0, ""), (0, "  \n"), (0, None)]


def foreign_read(hooks, run):
    return hooks.project.foreign(run, "/repo").root


def abs_read(hooks, run):
    hooks._runner = lambda task_id, cwd: run
    return hooks._abs("t", "sub")


def glob_read(hooks, run):
    hooks._runner = lambda task_id, cwd: run
    return hooks._expander("t", None)("*.md", "/repo")


def gate_read(hooks, run):
    return hooks.gate._remote(run, found(), "push", "git push")


# caller, valid reply, what it returns, calls that follow the read
READS = [
    pytest.param(foreign_read, 'REGULA-FOREIGN "/repo"', "/repo", [(3, "")], id="foreign"),
    pytest.param(abs_read, "/repo/sub\n/home/u\n", "/repo/sub", [], id="abs"),
    pytest.param(glob_read, 'REGULA-GLOB ["a.md"]', ["a.md"], [], id="expander"),
    pytest.param(gate_read, 'REGULA-GATE {"a": 1}', {"a": 1}, [], id="gate_remote"),
]


def scripted(*replies):
    calls = []

    def run(command, timeout):
        calls.append(command)
        return replies[min(len(calls), len(replies)) - 1]

    return run, calls


def warnings(caplog):
    return [r for r in caplog.records if "exit 0 without output" in r.getMessage()]


@pytest.mark.parametrize("lost", LOST)
@pytest.mark.parametrize("call, reply, result, after", READS)
def test_lost_output_is_read_again_with_one_warning(
    hooks, caplog, call, reply, result, after, lost
):
    run, calls = scripted(lost, (0, reply), *after)
    assert call(hooks, run) == result
    assert len(calls) == 2 + len(after) and calls[0] == calls[1]
    assert [r.levelname for r in warnings(caplog)] == ["WARNING"]


@pytest.mark.parametrize("call, reply, result, after", READS)
def test_answered_read_is_not_repeated_or_warned(hooks, caplog, call, reply, result, after):
    run, calls = scripted((0, reply), *after)
    assert call(hooks, run) == result
    assert len(calls) == 1 + len(after)
    assert not warnings(caplog)


@pytest.mark.parametrize("lost", LOST)
@pytest.mark.parametrize("call, reply, result, after", READS)
def test_output_lost_twice_fails_after_two_reads(hooks, call, reply, result, after, lost):
    run, calls = scripted(lost, lost, (0, reply), *after)
    # hooks loads its own copy of project, gate uses the top level one
    with pytest.raises((hooks.project.ProjectError, hooks.gate.project.ProjectError)):
        call(hooks, run)
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("kind", ["commit", "push"])
def test_gate_check_refuses_when_the_output_is_lost_twice(kind):
    run, calls = scripted((0, ""))
    out = gate.check(kind, f"git {kind}", run, found())
    assert out.startswith(gate.INFRA) and "REGULA-GATE" in out
    assert len(calls) == 2


def test_gate_reply_without_the_marker_is_not_read_again():
    run, calls = scripted((0, "motd: hello"))
    with pytest.raises(project.ProjectError, match="without REGULA-GATE line: 'motd: hello'"):
        gate._remote(run, found(), "push", "git push")
    assert len(calls) == 1


def test_folder_check_that_prints_nothing_runs_once(hooks, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    calls = []

    def run(command, timeout):
        calls.append(command)
        # no project in the other folder; `test -d` succeeds in silence
        return (0, "") if command.startswith("test -d ") else (3, "")

    setup(hooks, lambda task_id, cwd: run, cwd=str(tmp_path))
    assert pre(hooks, "terminal", command=f"cd {other} && git commit -m x") is None
    assert [c for c in calls if c.startswith("test -d ")] == [f"test -d {other}"]
