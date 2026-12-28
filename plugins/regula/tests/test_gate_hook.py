"""regula: gate.code_kinds and the _gate hook (closed terminal, process_manage)."""

import ast
import itertools
import os
import pwd
import subprocess
import sys
import time
import types
from collections import Counter
from pathlib import Path

import pytest

import gate
from test_gate import pre, setup
from test_gate_pr import bash_pushes, bash_runs, commit, git, mkrepo
from test_hooks import hooks  # noqa: F401  (fixture)
from test_live import ShOps, spy_file_ops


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


# (what bash needs set for the command to reach the program, command, what reaches git or gh, kind)
@pytest.mark.parametrize(
    "setup_line, command, ran, kind",
    [
        ("", "git ${x:-} push", "push", "push"),
        ("", "${x:-}git push", "push", "push"),
        ("", "$1git push", "push", "push"),
        ("", "$!git push", "push", "push"),
        ("", "git ${x[0]} push", "push", "push"),
        ("", "git ${x%y} push", "push", "push"),
        ("", "git ${@} push", "push", "push"),
        ("", "git ${@:1} push", "push", "push"),
        ("", "git ${x:-} commit -m a", "commit", "commit"),
        ("", "gh ${x:-} pr merge 5", "gh-merge-5", "pr"),
        ("", 'bash -c "$(true)git push"', "push", "push"),
        ("", 'eval "$(true)git push"', "push", "push"),
        ("", 'bash -c "$(true)gh pr merge 5"', "gh-merge-5", "pr"),
        ("", "bash <<'E'\nbash -c 'true\ngit push'\n'\nE", "push", "push"),
        ("", "git -C $(pwd) $(true)push", "push", "push"),
        # the fake gh logs its second and third arguments, here the repo and `pr`
        ("R=o/r; ", "gh -R $R $(true)pr merge 5", "gh-o/r-pr", "pr"),
        ("U=HOME; ", "env -u $U git $x push", "push", "push"),
        ("", "$(true)trap 'git push' EXIT", "push", "push"),
    ],
)
def test_gated_command_behind_an_expansion_or_a_script_is_seen(
    tmp_path, setup_line, command, ran, kind
):
    assert bash_runs(tmp_path, setup_line + command) == [(ran, ".")]
    assert gate.kinds(command) == [kind]


def test_push_with_a_variable_as_git_folder_is_seen(tmp_path):
    command = "D=work; git -C $D $x push"
    assert bash_pushes(tmp_path, command) == ["work"]
    assert gate.kinds(command) == ["push"]


def test_typed_kinds_sees_a_two_line_script_after_text_that_cannot_be_split(tmp_path):
    text = "echo a\rb; bash -c 'true\ngit push'"
    assert bash_pushes(tmp_path, text) == ["."]
    assert gate.typed_kinds(text) == ["push"]


def test_merge_of_a_script_with_a_stray_quote_is_counted_once(tmp_path):
    command = "bash <<'E'\ngh pr merge 5\n'\nE"
    assert bash_runs(tmp_path, command) == [("gh-merge-5", ".")]
    assert len(gate._prs(command)) == 1


@pytest.mark.parametrize("prefix", ["eval ", "$(true)eval "], ids=["plain", "glued"])
def test_too_many_nested_evals_are_refused(tmp_path, prefix):
    command = prefix * 40 + "git push"
    assert bash_pushes(tmp_path, command) == ["."]
    assert gate.kinds(command) == ["push"]
    assert "too many nested evals" in gate.unreadable(command)


# the limit is in CPU seconds of this process; reading every level took far longer
def test_long_command_under_many_nested_evals_is_refused_fast():
    command = "$(true)eval " * 200 + "a b " * 45000 + "; git push"
    start = time.process_time()
    kinds, refusal = gate.kinds(command), gate.unreadable(command)
    assert time.process_time() - start < 5
    assert kinds == ["push"]
    assert "too many nested evals" in refusal


def test_loose_reading_of_many_statuses_paths_stays_fast():
    command = "git commit -m x; echo a\rb " + "/statuses/" * 19000
    start = time.process_time()
    kinds = gate.kinds(command)
    assert time.process_time() - start < 5
    assert kinds == ["commit"]


# the carriage return inside a word sends these to the loose reading
@pytest.mark.parametrize(
    "text, signed",
    [
        ("echo a\rb /statuses/abc SIGNER", True),
        ("echo a\rb SIGNER\n/statuses/abc", False),
        ("echo a\rb /statuses/abc\nSIGNER", False),
        ("echo a\rb /statuses/abc /statuses/def SIGNER", True),
    ],
    ids=["same-line", "line-before", "line-after", "after-second-path"],
)
def test_loose_reading_wants_the_signer_after_statuses_on_its_line(text, signed):
    for signer in gate.signers():
        assert ("status" in gate.kinds(text.replace("SIGNER", signer))) is signed


# an unquoted expansion that prints nothing is no word, so the next one is the script or program
@pytest.mark.parametrize(
    "command",
    [
        "bash -c $x 'git push'",
        "bash -c $x$@ 'git push'",
        "bash -c $x $y ${z:-} 'git push'",
        "bash -c $x -e 'git push'",
        "bash -c -- $x 'git push'",
        "bash -o posix -c $x 'git push'",
        "sh -c $(true) 'git push'",
        "env A=1 bash -c $x 'git push'",
        "trap $x 'git push' EXIT",
        "trap -- $x 'git push' EXIT",
        "flock l -c $x 'git push'",
        "env $@git$(cd work) push",
        "$@git$(cd work) push",
    ],
)
def test_push_after_a_word_that_expands_to_nothing_is_seen(tmp_path, command):
    assert bash_pushes(tmp_path, command) == ["."]
    assert "push" in gate.kinds(command)


@pytest.mark.parametrize(
    "command",
    [
        "bash -c \"$x\" 'git push'",
        "bash -c 'echo a' 'git push'",
        "bash -c $(echo true) 'git push'",
        "echo $x git push",
    ],
)
def test_text_after_a_script_that_is_a_word_is_free(tmp_path, command):
    assert bash_pushes(tmp_path, command) == []
    assert "push" not in gate.kinds(command)


def test_git_option_values_after_an_empty_expansion_are_seen(tmp_path):
    missed = []
    for prefix, empty, value, sub in itertools.product(
        ["", "--no-pager ", "-p ", "--bare "],
        ["$x ", "$(true) ", "${x} ", "`true` "],
        ["-C ${D:-work} ", "-C $D ", "-c ${N:-a.b=c} ", "--git-dir ${G:-.git} "]
        + ["--work-tree ${W:-.} "],
        ["push", "$(true)push", "commit -m a", "$x commit -m a"],
    ):
        command = "D=work; git " + prefix + empty + value + sub
        ran = [name for name, _ in bash_runs(tmp_path, command)]
        assert ran in (["push"], ["commit"]), command
        if ran[0] not in gate.kinds(command):
            missed.append(command)
    assert not missed, f"{len(missed)} missed:\n" + "\n".join(missed)


@pytest.mark.parametrize("empty", ["$x", "$(true)"])
def test_push_with_an_empty_word_between_an_option_and_its_value_is_seen(tmp_path, empty):
    command = f"git -C {empty} work push"
    assert bash_pushes(tmp_path, command) == ["work"]
    assert "push" in gate.kinds(command)


# a second definition silently replaces the first for every function of the module
@pytest.mark.parametrize("module", ["gate.py", "__init__.py", "shim.py"])
def test_no_module_level_name_is_defined_twice(module):
    names = []
    for node in ast.parse((Path(gate.__file__).parent / module).read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names += [
                n.id
                for t in targets
                for n in ast.walk(t)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            ]
    assert [name for name, count in Counter(names).items() if count > 1] == []


@pytest.mark.parametrize(
    "command, unread",
    [
        ('gh api graphql -F query=@q.gql\necho "', True),
        ('gh api graphql --input q.json\necho "', True),
        ('gh api graphql -F query=@q.gql\r\necho "', True),
        ("gh api graphql -f query='{viewer{login}}'\necho \"", False),
        ('the gh docs say "', False),
    ],
    ids=["file", "input", "crlf", "inline", "prose"],
)
def test_graphql_query_file_is_noticed_in_text_that_does_not_parse(command, unread):
    assert gate.unread_query(command) is unread


def test_many_braces_in_a_pr_body_are_read_fast():
    command = "gh pr merge 5 -b " + "{" * 200000
    start = time.process_time()
    gate._pr_args(command)
    assert time.process_time() - start < 5


def test_many_blank_words_before_a_script_are_read_fast():
    command = "bash -c " + "$x " * 60000 + "'git push'"
    start = time.process_time()
    kinds = gate.kinds(command)
    assert time.process_time() - start < 5
    assert kinds == ["push"]


LEDGER_CASES = [
    "git -C work commit -m a",
    "git $x -C work$(true) commit -m a",
    "git -C work$x com${x}mit -m a",
]
UNKNOWN_FOLDER_CASES = [
    "git -C work$x commit -m a",
    "git --no-pager $x -C ${D:-work} commit -m a",
    "cd $D && git commit -m a",
    'cd "$(pwd)/work" && git commit -m a',
]


def commit_through_the_hook(hooks, monkeypatch, top, env, command, staged):
    """pre_tool_call in `top`, with `staged` added in the repo `top`/work."""
    for root in (top, top / "work"):
        (root / ".nyra").mkdir(parents=True)
        (root / ".nyra/pending.md").write_text("# pending\n")
        (root / "AGENTS.md").write_text("# rules\n")
        git(root, "init", "-q", "-b", "main")
        git(root, "config", "user.name", "t")
        git(root, "config", "user.email", "t@e")
        git(root, "add", ".nyra", "AGENTS.md")
        git(root, "commit", "-qm", "base")
    (top / "work/a.py").write_text(staged)
    git(top / "work", "add", "a.py")

    class Ops(ShOps):
        def _exec(self, command, timeout=None, cwd=None):
            done = subprocess.run(
                ["sh", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=cwd or top,
            )
            return types.SimpleNamespace(exit_code=done.returncode, stdout=done.stdout)

    monkeypatch.setattr(sys.modules["tools.file_tools"], "_get_file_ops", lambda task_id: Ops())
    monkeypatch.setattr(hooks, "_local", lambda: env == "local")
    monkeypatch.setattr(hooks, "_live", lambda task_id: True)
    hooks.state.cwd = str(top)
    return pre(hooks, "terminal", command=command)


@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "command, why",
    [(c, "has no line in .nyra/pending.md") for c in LEDGER_CASES]
    + [(c, "only known when the shell runs") for c in UNKNOWN_FOLDER_CASES],
)
def test_commit_in_another_folder_with_an_unbooked_marker_is_blocked(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
    command,
    why,
):
    marked = "x = 1  # " + "shortcut: no cache, later\n"
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", env, command, marked)
    assert out and out["action"] == "block" and why in out["message"], out


def shadow(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home/regula").mkdir(parents=True)
    (tmp_path / "home/regula/SHADOW").write_text("")


@pytest.mark.parametrize(
    "env, command",
    [
        ("local", "git -C work$x commit -m a"),
        ("ssh", "git -C work$x commit -m a"),
        ("local", "cd wor* && git commit -m a"),
        ("ssh", "cd wor* && git commit -m a"),
    ],
    ids=["variable-local", "variable-ssh", "missing-local", "missing-ssh"],
)
def test_shadow_keeps_a_folder_refusal_blocked(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
    command,
):
    shadow(tmp_path, monkeypatch)
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", env, command, "x = 1\n")
    assert out and out["action"] == "block", out
    assert out["message"].startswith("regula: blocked: the folder"), out
    assert hooks._reason(out["message"]) == ("folder", "")


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_lost_connection_in_test_d_is_an_infrastructure_failure(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    mode,
):
    if mode == "shadow":
        shadow(tmp_path, monkeypatch)
    (tmp_path / "plain").mkdir()
    real, probes = hooks._runner, []

    def runner(task_id, cwd):
        run = real(task_id, cwd)

        def lost(command, timeout):
            if command.startswith("test -d "):
                probes.append(command)
                return 255, ""
            return run(command, timeout)

        return lost

    monkeypatch.setattr(hooks, "_runner", runner)
    command = "cd ../plain && git commit -m a"
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", "ssh", command, "x = 1\n")
    assert len(probes) == 1
    if mode == "shadow":
        assert out is None, out
    else:
        assert out and out["action"] == "block" and out["message"].startswith(gate.INFRA), out


@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "folder, command",
    [
        ("top", "git -C work commit -m a"),
        ("top", "git -C work commit -m 'costs $5 `x`'"),
        ("to$p", "git -C work commit -m a"),
    ],
    ids=["literal-folder", "quoted-message", "dollar-in-session-folder"],
)
def test_clean_commit_in_another_folder_passes(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
    folder,
    command,
):
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / folder, env, command, "x = 1\n")
    assert out is None, out


@pytest.mark.parametrize(
    "command",
    ["git $x -C work$(true) commit -m a", "git -C work$x com${x}mit -m a"],
)
def test_where_drops_empty_expansions_from_the_folder(command):
    assert gate.where(command, "/base", "commit") == ["/base/work"]


@pytest.mark.parametrize("tail", ["", '\necho "'], ids=["parses", "does-not-parse"])
@pytest.mark.parametrize(
    "command, unread",
    [
        ("gh api graphql -F query=@q.gql", True),
        ("gh api graphql -F query=$x@q.gql", True),
        ("gh api graphql -F que${x}ry=@q.gql", True),
        ("gh api graphql --in${x}put q.json", True),
        ("gh $x api graphql -F query=@q.gql", True),
        ("gh api graph${x}ql -F query=@q.gql", True),
        ("gh api graphql -F query=$(true)@q.gql", True),
        ("gh api graphql -F query=`true`@q.gql", True),
        ("gh api graphql -f query='{viewer{login}}'", False),
        ('gh api graphql -f query="$q"', False),
        ("gh api graphql -f query='query($n:Int!){a(n:$n){b}}' -F n=$n", False),
        ("gh api repos/a/b --input $f", False),
    ],
)
def test_unread_query_sees_through_empty_expansions(command, unread, tail):
    assert gate.unread_query(command + tail) is unread


MISSING = "does not exist on the terminal"
UNBOOKED = "has no line in .nyra/pending.md"


@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "command, why",
    [
        ("cd wor* && git commit -m a", MISSING),
        ("cd wor? && git commit -m a", MISSING),
        ("cd w[o]rk && git commit -m a", MISSING),
        ("cd {work,} && git commit -m a", MISSING),
        ("cd ~+/work && git commit -m a", MISSING),
        ("cd ~USER/work && git commit -m a", MISSING),
        ("git -C ~USER/work commit -m a", MISSING),
        ("cd nope; git -C work commit -m a", MISSING),
        ("cd nope || cd work; git commit -m a", MISSING),
        ("cd wor*/../work && git commit -m a", MISSING),
        ("cd $D/.. && git commit -m a", "only known when the shell runs"),
    ],
)
def test_commit_in_a_folder_the_gate_cannot_follow_is_blocked(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
    command,
    why,
):
    top = tmp_path / "top"
    # `~name` comes from the password database, not from the HOME the fixture sets
    user = pwd.getpwuid(os.getuid())
    home = f"~{user.pw_name}/{os.path.relpath(top, user.pw_dir)}"
    command = command.replace("~USER", home)
    marked = "x = 1  # " + "shortcut: no cache, later\n"
    out = commit_through_the_hook(hooks, monkeypatch, top, env, command, marked)
    assert out and out["action"] == "block" and why in out["message"], out


@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "command",
    [
        "cd work && git commit -m a",
        "cd ../plain && git commit -m a",
        "cd '../plain/[id]' && git commit -m a",
        "cd 'work/app/[id]' && git commit -m a",
    ],
    ids=["repo", "no-project", "no-project-bracket", "repo-bracket"],
)
def test_clean_commit_in_an_existing_folder_passes(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
    command,
):
    (tmp_path / "plain/[id]").mkdir(parents=True)
    (tmp_path / "top/work/app/[id]").mkdir(parents=True)
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", env, command, "x = 1\n")
    assert out is None, out


# the `hooks` fixture sets HOME to tmp_path
@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "command",
    ["cd ~/wor* && git commit -m a", "git -C ~/wor* commit -m a"],
    ids=["cd", "git-C"],
)
def test_missing_folder_under_the_home_is_refused(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    mode,
    env,
    command,
):
    if mode == "shadow":
        shadow(tmp_path, monkeypatch)
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", env, command, "x = 1\n")
    assert out and out["action"] == "block", out
    assert out["message"].startswith("regula: blocked: the folder"), out


@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "home, top, command",
    [
        (".", ".", "cd ~/work && git commit -m a"),
        # the session folder has no `top/work`, so only the sibling of the home can be checked
        ("home", "top", "cd ~/../top/work && git commit -m a"),
        # only the home has the marker staged: the session folder is clean
        ("top/work", "top", "cd && git commit -m a"),
    ],
    ids=["under-home", "sibling-of-home", "bare-cd"],
)
def test_commit_in_a_folder_named_from_the_home_reads_the_ledger(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
    home,
    top,
    command,
):
    (tmp_path / home).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path / home))
    marked = "x = 1  # " + "shortcut: no cache, later\n"
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / top, env, command, marked)
    assert out and out["action"] == "block" and UNBOOKED in out["message"], out


@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "command",
    [
        "HOME= cd && git commit -m a",
        "f() { cd && git commit -m a; }; HOME=/o; f",
        "f() { cd && git commit -m a; }; export HOME{,X}=/o; f",
        "f() { cd && git commit -m a; }; export {PS1=$,HOME=/o}; f",
    ],
    ids=["prefix", "function", "brace-after-name", "brace-item-after-dollar"],
)
def test_bare_cd_after_setting_home_is_refused(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    mode,
    env,
    command,
):
    if mode == "shadow":
        shadow(tmp_path, monkeypatch)
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", env, command, "x = 1\n")
    assert out and out["action"] == "block", out
    assert "is only known when the shell runs" in out["message"], out


@pytest.mark.parametrize("mode", ["on", "shadow"])
@pytest.mark.parametrize("env", ["local", "ssh"])
@pytest.mark.parametrize(
    "command",
    [
        'cd && git commit -m "set HOME"',
        'cd && git commit -m "HOME for all"',
        "cd && git commit -m a && for f in ${HOME}/x; do echo $f; done",
    ],
    ids=["set-home", "home-for-all", "home-read-in-loop"],
)
def test_bare_cd_with_home_only_mentioned_after_it_passes(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    mode,
    env,
    command,
):
    if mode == "shadow":
        shadow(tmp_path, monkeypatch)
    # the bare `cd` lands in the repo that has the staged file
    monkeypatch.setenv("HOME", str(tmp_path / "top/work"))
    out = commit_through_the_hook(hooks, monkeypatch, tmp_path / "top", env, command, "x = 1\n")
    assert out is None, out


@pytest.mark.parametrize("env", ["local", "ssh"])
def test_commit_in_a_bracket_folder_reads_the_ledger(
    hooks,  # noqa: F811
    monkeypatch,
    tmp_path,
    env,
):
    top = tmp_path / "top"
    (top / "work/app/[id]").mkdir(parents=True)
    command = "cd 'work/app/[id]' && git commit -m a"
    marked = "x = 1  # " + "shortcut: no cache, later\n"
    out = commit_through_the_hook(hooks, monkeypatch, top, env, command, marked)
    assert out and out["action"] == "block" and UNBOOKED in out["message"], out
