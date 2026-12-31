"""regula: ~ expanded with the terminal home, rule-file guard, per-session/task keys."""

import json
import os

import pytest

import project
from test_gate import Fake, pre, setup
from test_hooks import call, hooks, make_repo  # noqa: F401  (fixture)
from test_permissions import rules
from test_project_hooks import wired

ROOT = "/home/nyra/repo"
SECRET = {"permissions": {"deny": ["Read(secret/**)"]}}


def proj(cfg, root=ROOT):
    return project.Project(root, ".claude", {".claude/settings.json": json.dumps(cfg)}, False)


def tilde(hooks, cfg=SECRET, replies=((0, "/home/nyra\n/home/nyra\n"),), cwd=ROOT, warm=True):
    fake = setup(hooks, Fake(*replies), cwd=cwd, warm=False)
    if warm:
        hooks._CACHE[ROOT] = ("", proj(cfg))
    return fake


@pytest.fixture(autouse=True)
def pod_home(monkeypatch):
    monkeypatch.setenv("HOME", "/opt/data")


# ---- ~ with the terminal home ----


@pytest.mark.parametrize(
    "tool,args",
    [
        ("read_file", {"path": "~/repo/secret/k"}),
        ("search_files", {"path": "~/repo/secret", "pattern": "x"}),
        ("patch", {"mode": "patch", "patch": "*** Update File: ~/repo/secret/k\n+x\n"}),
        ("write_file", {"path": "~/repo/secret/k", "content": "x"}),
        ("terminal", {"command": "cat ~/repo/secret/k"}),
        ("terminal", {"command": "bash -c 'cat ~/repo/secret/k'"}),
        ("terminal", {"command": "echo `cat ~/repo/secret/k`"}),
    ],
)
def test_tilde_uses_the_terminal_home_not_the_pod_one_and_blocks(hooks, tool, args):
    tilde(hooks)
    out = hooks.pre_tool_call(tool_name=tool, args=args, task_id="t")
    assert out and out["action"] == "block", (tool, args, out)


def test_tilde_elsewhere_in_home_is_not_blocked(hooks):
    tilde(hooks)
    assert pre(hooks, "read_file", path="~/other/x") is None
    assert pre(hooks, "terminal", command="cat ~/other/x") is None


def test_tilde_user_blocks_when_there_is_a_rule(hooks):
    tilde(hooks)
    assert pre(hooks, "read_file", path="~other/x")["action"] == "block"
    assert pre(hooks, "terminal", command="cat ~other/x")["action"] == "block"


def test_unresolved_home_with_tilde_path_blocks(hooks):
    tilde(hooks, replies=((1, ""),))
    assert pre(hooks, "read_file", path="~/x")["action"] == "block"
    assert pre(hooks, "terminal", command="cat ~/x")["action"] == "block"


def test_decide_without_home_and_with_tilde_blocks_and_with_home_judges():
    r = rules(SECRET["permissions"], root=ROOT)
    assert r.decide("read_file", {"path": "~/repo/secret/k"})[0] == "block"
    assert r.decide("read_file", {"path": "~/repo/secret/k"}, home="/elsewhere") is None
    assert r.decide("read_file", {"path": "~/repo/secret/k"}, home="/home/nyra")[0] == "block"
    assert r.decide("read_file", {"path": "~/repo/ok"}, home="/home/nyra") is None


def test_no_deny_or_ask_rule_tilde_neither_calls_the_terminal_nor_blocks(hooks):
    fake = tilde(hooks, cfg={"permissions": {}})
    assert pre(hooks, "read_file", path="~/repo/secret/k") is None
    assert pre(hooks, "terminal", command="cat ~/x") is None
    assert fake.calls == []


# ---- cost ----


def test_cwd_tilde_one_call_already_stores_the_home(hooks):
    fake = tilde(hooks, replies=((0, f"{ROOT}\n/home/nyra\n"),), cwd="~")
    homes = lambda: [c for c in fake.calls if c.startswith("(cd ~")]
    assert pre(hooks, "read_file", path="~/repo/ok") is None and len(homes()) == 1
    assert (
        pre(hooks, "read_file", path="~/repo/secret/k")["action"] == "block" and len(homes()) == 1
    )


def test_absolute_cwd_with_tilde_makes_exactly_one_call(hooks):
    fake = tilde(hooks)
    pre(hooks, "read_file", path="~/repo/ok")
    pre(hooks, "terminal", command="cat ~/repo/ok")
    assert fake.calls == ["(cd ~ && pwd -P && cd ~ && pwd)"]


def test_absolute_cwd_without_tilde_does_not_call_the_runner(hooks):
    fake = tilde(hooks)
    pre(hooks, "read_file", path="repo/ok")
    assert fake.calls == []


@pytest.mark.parametrize("reply", ["/repo\n", "/repo\nrel\n", "rel\n/home/nyra\n", ""])
def test_cwd_tilde_with_reply_lacking_two_absolute_lines_fails_closed(hooks, reply):
    tilde(hooks, replies=((0, reply),), cwd="~")
    assert pre(hooks, "read_file", path="x")["action"] == "block"


# ---- rule files ----

RULE_FILES = [
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claudeignore",
    ".mcp.json",
    ".agents/settings.json",
]


@pytest.mark.parametrize("tool", ["write_file", "patch"])
@pytest.mark.parametrize("path", RULE_FILES)
def test_editing_rule_file_asks_for_approval(tool, path):
    out = rules({"deny": ["Read(.env)"]}).decide(tool, {"path": path})
    assert out and out[0] == "approve" and "rule files" in out[1], (tool, path, out)


@pytest.mark.parametrize(
    "path",
    [
        "./.mcp.json",
        ".claude//settings.json",
        "sub/../.mcp.json",
        "../repo/.claudeignore",
        "/repo/.claude/settings.local.json",
        "/repo//.mcp.json",
        "./.agents/./settings.json",
    ],
)
def test_path_variations_still_ask_for_approval(path):
    out = rules({}).decide("write_file", {"path": path})
    assert out and out[0] == "approve", path


def test_symlink_to_rule_file_asks_for_approval(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text("{}")
    os.symlink(tmp_path / ".claude" / "settings.json", tmp_path / "innocent.txt")
    r = rules({}, root=str(tmp_path))
    assert r.decide("write_file", {"path": "innocent.txt"})[0] == "approve"
    assert r.decide("patch", {"path": str(tmp_path / "innocent.txt")})[0] == "approve"


def test_reading_the_rule_file_does_not_ask():
    assert rules({}).decide("read_file", {"path": ".mcp.json"}) is None


def test_explicit_deny_beats_the_implicit_ask_of_rule_files():
    out = rules({"deny": ["Edit(.mcp.json)"]}).decide("write_file", {"path": ".mcp.json"})
    assert out[0] == "block" and "Edit(.mcp.json)" in out[1]


def test_explicit_ask_beats_the_implicit_ask():
    assert rules({"ask": ["Edit(.mcp.json)"]}).decide("write_file", {"path": ".mcp.json"}) == (
        "approve",
        "regula:Edit(.mcp.json)",
    )


@pytest.mark.parametrize(
    "path",
    ["sub/.mcp.json", "sub/.claude/settings.json", "x/.claudeignore", ".mcp.json.bak", "mcp.json"],
)
def test_similar_file_outside_the_root_or_with_another_name_passes(path):
    assert rules({}).decide("write_file", {"path": path}) is None


def test_gate_approves_editing_the_rule_file(hooks):
    setup(hooks)
    out = pre(hooks, "write_file", path=".mcp.json", content="{}")
    assert out["action"] == "approve" and "rule files" in out["rule_key"]


# ---- sessions and tasks ----


def test_load_failure_in_task_a_does_not_block_task_b_in_the_same_cwd(hooks):
    calls = []

    def runner(task_id, cwd):
        def run(command, timeout):
            calls.append(task_id)
            return (1, "boom") if task_id == "A" else (3, "")

        return run

    hooks.state.cwd = "/repo"
    hooks._runner = runner
    assert (
        hooks.pre_tool_call(tool_name="read_file", args={"path": "x"}, task_id="A")["action"]
        == "block"
    )
    assert (
        hooks.pre_tool_call(tool_name="read_file", args={"path": "x"}, task_id="A")["action"]
        == "block"
    )
    assert calls == ["A", "A"]  # a fast failure is not cached
    assert hooks.pre_tool_call(tool_name="read_file", args={"path": "x"}, task_id="B") is None
    assert calls == ["A", "A", "B"]


def test_file_touched_in_session_s1_does_not_activate_paths_rule_in_s2(tmp_path, hooks):
    root = make_repo(
        tmp_path,
        {
            "AGENTS.md": "A",
            ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE",
            "src/a.py": "",
        },
    )
    hooks.state.cwd = str(root)
    assert (
        "TS-RULE" not in call(hooks, "s1")["context"]
        and "TS-RULE" not in call(hooks, "s2")["context"]
    )
    hooks.post_tool_call(
        tool_name="read_file", args={"path": "src/a.py"}, task_id="t", status="ok", session_id="s1"
    )
    assert "TS-RULE" in call(hooks, "s1")["context"]
    again = call(hooks, "s2")
    assert again is None or "TS-RULE" not in again["context"]


def test_without_session_id_the_task_id_separates_the_touches(tmp_path, hooks):
    root = make_repo(
        tmp_path,
        {
            "AGENTS.md": "A",
            ".claude/rules/ts.md": "---\npaths:\n  - src/**\n---\nTS-RULE",
            "src/a.py": "",
        },
    )
    hooks.state.cwd = str(root)
    hooks.pre_llm_call(session_id="", task_id="t1")
    hooks.post_tool_call(
        tool_name="read_file", args={"path": "src/a.py"}, task_id="t1", status="ok"
    )
    assert "TS-RULE" in hooks.pre_llm_call(session_id="", task_id="t1")["context"]
    other = hooks.pre_llm_call(session_id="", task_id="t2")
    assert "TS-RULE" not in other["context"]


def test_empty_session_id_and_task_id_resend_sessionstart_without_sharing(tmp_path, hooks):
    cfg = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo x >> n"}]}]}}
    root = wired(tmp_path, hooks, cfg)
    (root / "n").unlink(missing_ok=True)
    one = hooks.pre_llm_call(session_id="", task_id="")
    two = hooks.pre_llm_call(session_id="", task_id="")
    assert one is not None and two is not None
    assert (root / "n").read_text() == "x\nx\n"


def test_no_deny_or_ask_rule_tilde_never_blocks(hooks):
    tilde(hooks, cfg={"permissions": {}}, replies=((1, ""),))
    assert pre(hooks, "read_file", path="~/repo/secret/k") is None
    assert pre(hooks, "terminal", command="cat ~/x") is None


def test_relative_home_in_the_cwd_reply_does_not_become_a_valid_home(hooks):
    import importlib  # noqa: F401

    tilde(hooks, replies=((0, f"{ROOT}\nrel\n"),), cwd="~")
    assert pre(hooks, "read_file", path="~/repo/ok")["action"] == "block"


def test_without_session_id_the_same_task_does_not_get_the_context_twice(tmp_path, hooks):
    hooks.state.cwd = str(make_repo(tmp_path, {"AGENTS.md": "A"}))
    assert hooks.pre_llm_call(session_id="", task_id="t1") is not None
    assert hooks.pre_llm_call(session_id="", task_id="t1") is None
    assert hooks.pre_llm_call(session_id="", task_id="t2") is not None


def test_decide_without_rules_neither_resolves_tilde_nor_blocks():
    r = rules({})
    assert (
        r.decide("read_file", {"path": "~/x"}) is None
        and r.decide("terminal", {"command": "cat ~/x"}) is None
    )
