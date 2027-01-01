"""regula: permissions.Rules built from settings files and .claudeignore."""

import json
import os
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import permissions  # noqa: E402
import project  # noqa: E402


def mk(files, root="/repo"):
    return permissions.Rules.from_project(
        project.Project(root=root, agent_dir=".claude", files=files, agent_dir_ignored=False)
    )


def rules(settings=None, local=None, ignore=None, root="/repo"):
    files = {}
    if settings is not None:
        files[".claude/settings.json"] = json.dumps({"permissions": settings})
    if local is not None:
        files[".claude/settings.local.json"] = json.dumps({"permissions": local})
    if ignore is not None:
        files[".claudeignore"] = ignore
    return mk(files, root)


def decide(r, tool, path, **kw):
    return r.decide(tool, {"path": path}, **kw)


def v4a(*headers):
    return {"mode": "patch", "patch": "*** Begin Patch\n" + "\n".join(headers) + "\n*** End Patch"}


def test_rule_files_are_compiled_once_per_decision(monkeypatch):
    real, calls = permissions._rule_files, []
    monkeypatch.setattr(permissions, "_rule_files", lambda: calls.append(1) or real())
    r, long = rules({}), "cat " + " ".join(f"f{i}.txt" for i in range(2000))
    assert r.decide("terminal", {"command": long}) is None and len(calls) == 1
    calls.clear()
    assert r.decide("terminal", {"command": long + " > .mcp.json"})[0] == "approve"
    assert len(calls) == 1
    assert r.decide("terminal", {"command": "echo x > notes.txt"}) is None


def test_deny_beats_ask():
    r = rules({"deny": ["Read(.env)"], "ask": ["Read(.env)"]})
    assert decide(r, "read_file", ".env")[0] == "block"


def test_ask_without_deny_asks_approval():
    r = rules({"ask": ["Edit(docs/**)"]})
    assert decide(r, "write_file", "docs/a.md") == ("approve", "regula:Edit(docs/**)")


def test_no_rule_returns_none():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "ok.txt") is None
    assert decide(rules(), "read_file", ".env") is None
    assert decide(r, "terminal", ".env") is None
    assert r.decide("read_file", {}) is None


def test_read_env_matches_in_subfolder():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "sub/.env")[0] == "block"
    assert decide(r, "read_file", "sub/.env.example") is None


def test_edit_glob_matches_deep_and_not_other_folder():
    r = rules({"deny": ["Edit(src/**)"]})
    assert decide(r, "write_file", "src/a/b.py")[0] == "block"
    assert decide(r, "write_file", "lib/x.py") is None


def test_settings_json_and_local_are_merged():
    r = rules({"deny": ["Read(a)"]}, {"deny": ["Read(b)"], "ask": ["Read(c)"]})
    assert decide(r, "read_file", "a")[0] == "block"
    assert decide(r, "read_file", "b")[0] == "block"
    assert decide(r, "read_file", "c")[0] == "approve"


def test_claudeignore_blocks_read_and_write():
    r = rules(ignore="# comment\n\nsecrets/\n*.pem\n")
    for tool in ("read_file", "write_file", "patch", "search_files"):
        assert decide(r, tool, "secrets/a.txt")[0] == "block", tool
        assert decide(r, tool, "k/x.pem")[0] == "block", tool
    assert decide(r, "read_file", "ok.txt") is None
    assert decide(r, "read_file", "comentario") is None


def test_path_outside_root_returns_none():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "/etc/.env") is None
    assert decide(r, "read_file", "../x/.env") is None
    assert decide(r, "read_file", "/repository/.env") is None


def test_absolute_path_inside_root_is_judged():
    r = rules({"deny": ["Read(.env)"]})
    assert decide(r, "read_file", "/repo/.env")[0] == "block"
    assert decide(r, "read_file", "/repo/a/../.env")[0] == "block"


def test_tools_map_to_read_and_edit():
    r = rules({"deny": ["Edit(w)"], "ask": ["Read(r)"]})
    for tool in ("read_file", "search_files"):
        assert decide(r, tool, "r")[0] == "approve" and decide(r, tool, "w") is None
    for tool in ("write_file", "patch"):
        assert decide(r, tool, "w")[0] == "block" and decide(r, tool, "r") is None


def test_read_deny_also_blocks_write_and_patch_on_same_path():
    r = rules({"deny": ["Read(.env)"]})
    for tool in ("write_file", "patch"):
        assert decide(r, tool, ".env")[0] == "block", tool
        assert decide(r, tool, "ok") is None


def test_read_ask_does_not_affect_write():
    assert decide(rules({"ask": ["Read(a)"]}), "write_file", "a") is None


def test_broken_settings_are_recorded_naming_the_file_and_the_readable_rules_stay():
    for name, body in (
        (".claude/settings.json", "{not json"),
        (".claude/settings.local.json", "[1,2]"),
    ):
        r = mk({name: body, ".claudeignore": "x"})
        assert name in r.broken and decide(r, "read_file", "x")[0] == "block"
    for body in (" \n", "\ufeff{}"):
        r = mk({".claude/settings.json": body, ".claudeignore": "x"})
        assert r.broken == "" and decide(r, "read_file", "x")[0] == "block"


def test_odd_shapes_inside_an_object_do_not_raise():
    for body in (
        '{"permissions": 3}',
        '{"permissions": {"deny": "Read(x)"}}',
        '{"permissions": {"deny": 3}}',
        '{"permissions": {"deny": [1, null]}}',
    ):
        mk({"settings.json": body})


def test_invalid_pattern_does_not_break_from_project_and_neighbors_apply():
    r = rules({"deny": ["Read(\\)", "Read(a)"]})
    assert decide(r, "read_file", "a")[0] == "block"


def test_patch_v4a_deny_on_any_path_blocks():
    r = rules({"deny": ["Edit(secret/**)"]})
    for header in (
        "*** Update File: secret/a",
        "*** Add File: secret/a",
        "*** Delete File: secret/a",
        "*** Move File: ok -> secret/a",
        "*** Move File: secret/a -> ok",
        "***Delete File:  secret/a",
    ):
        out = r.decide("patch", v4a("*** Update File: fine", header))
        assert out and out[0] == "block", header
    assert r.decide("patch", v4a("*** Update File: fine", "*** Add File: also/fine")) is None


def test_patch_v4a_ask_on_any_path_asks_approval():
    r = rules({"ask": ["Edit(docs/**)"]})
    for header in (
        "*** Update File: docs/a",
        "*** Add File: docs/a",
        "*** Delete File: docs/a",
        "*** Move File: ok -> docs/a",
        "*** Move File: docs/a -> ok",
    ):
        out = r.decide("patch", v4a("*** Update File: fine", header))
        assert out == ("approve", "regula:Edit(docs/**)"), header


def test_patch_v4a_deny_beats_ask_across_different_paths():
    r = rules({"deny": ["Edit(a)"], "ask": ["Edit(b)"]})
    assert r.decide("patch", v4a("*** Update File: b", "*** Update File: a"))[0] == "block"


def test_patch_v4a_without_path_does_not_raise():
    r = rules({"deny": ["Edit(a)"]})
    assert r.decide("patch", {"mode": "patch", "patch": None}) is None
    assert r.decide("patch", {"mode": "patch"}) is None


def test_symlink_to_denied_file_blocks(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / ".env").write_text("x")
    os.symlink(tmp_path / ".env", tmp_path / "link")
    os.symlink(tmp_path / ".env", tmp_path / "sub" / "link2")
    r = rules({"deny": ["Read(.env)"]}, root=str(tmp_path))
    assert decide(r, "read_file", "link")[0] == "block"
    assert decide(r, "read_file", str(tmp_path / "sub" / "link2"))[0] == "block"
    assert decide(r, "write_file", "link")[0] == "block"


def test_symlink_root_neither_escapes_nor_blocks_free_paths(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    os.symlink(real, tmp_path / "alias")
    r = rules({"deny": ["Read(.env)"]}, root=str(tmp_path / "alias"))
    assert decide(r, "read_file", ".env")[0] == "block"
    assert decide(r, "read_file", "ok") is None


def test_symlink_pointing_outside_root_is_not_judged_by_target(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("x")
    os.symlink(tmp_path / "outside.txt", root / "link")
    r = rules({"deny": ["Read(outside.txt)"]}, root=str(root))
    assert decide(r, "read_file", "link") is None


def test_search_files_without_path_empty_or_none_is_judged_as_dot():
    r = rules({"deny": ["Read"]})
    for args in ({}, {"path": ""}, {"path": None}, {"path": "  "}):
        assert r.decide("search_files", args)[0] == "block", args
    assert r.decide("read_file", {}) is None
    scoped = rules({"deny": ["Read(src/**)"]})
    assert scoped.decide("search_files", {}) is None


def test_cwd_resolves_relative_path_against_subdirectory():
    r = rules({"deny": ["Read(sub/secret)"]})
    assert decide(r, "read_file", "secret", cwd="/repo/sub")[0] == "block"
    assert decide(r, "read_file", "secret") is None
    assert decide(r, "read_file", "secret", cwd="/repo/other") is None
    assert decide(r, "read_file", "../sub/secret", cwd="/repo/other")[0] == "block"
    assert decide(r, "read_file", "secret", cwd="/elsewhere") is None


def test_search_files_in_directory_denied_by_folder_pattern():
    r = rules(ignore="secrets/\n")
    assert r.decide("search_files", {"path": "secrets"})[0] == "block"
    assert r.decide("search_files", {"path": "."}) is None


@pytest.mark.parametrize("paths", [("~bob/x", ".env"), (".env", "~bob/x")])
def test_patch_deny_on_another_file_wins_over_an_unresolved_path(paths):
    r = rules({"deny": ["Read(.env)"], "ask": ["Edit(ask.txt)"]})
    verdict, message = r.decide("patch", v4a(*(f"*** Update File: {p}" for p in paths)))
    assert verdict == "block" and "rule Read(.env)" in message
    asked = v4a("*** Update File: ~bob/x", "*** Update File: ask.txt")
    verdict, message = r.decide("patch", asked)
    assert verdict == "block" and "cannot resolve" in message


def test_for_workdir_drops_only_the_bash_rules_and_only_outside_the_repository():
    r = rules(
        {"deny": ["Bash(make deploy)", "Read(secret)"], "ask": ["Bash(git push)", "Edit(d)"]},
        root="/a/repo",
    )
    r.broken = "why"

    def judged(workdir):
        got = r.for_workdir(workdir)
        assert got.broken == "why"
        assert got.decide("read_file", {"path": "secret"})[0] == "block", workdir
        assert got.decide("write_file", {"path": "d"})[0] == "approve", workdir
        return tuple(
            (got.decide("terminal", {"command": c}) or (None,))[0]
            for c in ("make deploy", "git push")
        )

    for inside in (None, "rel", "/a/repo", "/a/repo/", "/a/repo/sub", "/a/x/../repo/sub"):
        assert judged(inside) == ("block", "approve"), inside
    for outside in ("/a/repo2", "/a", "/b", "/a/repo/..", "/a/repo/../repo2", "/a/repo/s/../../x"):
        assert judged(outside) == (None, None), outside


@pytest.mark.parametrize(
    "command, kept",
    [
        ("cd /a/repo && make deploy", True),
        ("cd /a/repo/sub; make deploy", True),
        ("cd ../a/repo && make deploy", True),
        ("make deploy", False),
        ("cd /a && make deploy", False),
        ("cd /a/repo2 && make deploy", False),
    ],
)
def test_for_workdir_follows_a_cd_into_the_repository(command, kept):
    r = rules({"deny": ["Bash(make deploy)"]}, root="/a/repo")
    got = r.for_workdir("/b", command).decide("terminal", {"command": "make deploy"})
    assert (got is not None) is kept, got


@pytest.mark.parametrize("homed", [False, True])
def test_for_workdir_keeps_homed_and_broken_outside_the_repository(homed):
    r = rules({"deny": ["Read(~/x)" if homed else "Read(x)", "Bash(ls)"]}, root="/a/repo")
    r.broken = "why"
    got = r.for_workdir("/b", "cd /c && ls")
    assert got is not r and (got.homed, got.broken) == (homed, "why")


def verdict(r, command, workdir="/b"):  # judged only, never run
    args = {"command": command, **({"workdir": workdir} if workdir else {})}
    got = r.for_workdir(workdir, command).decide("terminal", args)
    return got and got[0]


BASH_KINDS = [("deny", "block"), ("ask", "approve")]


@pytest.mark.parametrize("kind, action", BASH_KINDS)
@pytest.mark.parametrize(
    "command",
    [
        "cd /a/repo && make deploy",
        "(cd /a/repo && make deploy)",
        "(cd /a/repo; (cd /b && ls); make deploy)",
        "cd /a/repo && (cd /b && ls) && make deploy",
        "cd /a/repo; (ls); make deploy",
        "echo $(cd /a/repo && make deploy)",
        "bash -c 'cd /a/repo && make deploy'",
    ],
)
def test_for_workdir_holds_a_bash_rule_for_what_runs_inside(command, kind, action):
    assert verdict(rules({kind: ["Bash(make deploy)"]}, root="/a/repo"), command) == action


@pytest.mark.parametrize("kind", ["deny", "ask"])
@pytest.mark.parametrize(
    "command",
    [
        "(cd /a/repo && ls); make deploy",
        "((cd /a/repo && ls)); make deploy",
        "make deploy; cd /a/repo && ls",
        "cd /a/repo && git status; cd /b && make deploy",
        "echo $(cd /a/repo && ls); make deploy",
    ],
)
def test_for_workdir_frees_what_runs_outside_the_repository(command, kind):
    assert verdict(rules({kind: ["Bash(make deploy)"]}, root="/a/repo"), command) is None


@pytest.mark.parametrize("kind, action", BASH_KINDS)
@pytest.mark.parametrize("workdir", [None, "/a/repo", "/a/repo/sub"])
@pytest.mark.parametrize(
    "command", ["(cd /a/repo && ls); make deploy", "cd /b && make deploy", "make deploy"]
)
def test_without_an_outside_workdir_a_bash_rule_holds_for_the_whole_command(
    command, workdir, kind, action
):
    r = rules({kind: ["Bash(make deploy)"]}, root="/a/repo")
    assert verdict(r, command, workdir) == action


@pytest.mark.parametrize("workdir", [None, "/a/repo"])
def test_a_file_deny_still_follows_a_cd_out_of_its_parentheses(workdir):
    # only `for_workdir` ends a `cd` at `)`: the file rules keep reading the later words in `sub`
    r = rules({"deny": ["Read(sub/secret)"]}, root="/a/repo")
    assert verdict(r, "(cd sub); cat secret", workdir) == "block"
