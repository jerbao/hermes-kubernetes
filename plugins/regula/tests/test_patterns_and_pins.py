"""regula: //, ~/ and ! patterns, hook helper pins, ~/ wiring and the notes floor."""

import json
import os
import re

import pytest

import context
import hooks as H
import project
from test_gate import Fake, pre, setup
from test_hooks import call, hooks, make_repo  # noqa: F401  (fixture)
from test_permissions import rules
from test_project_hooks import local
from test_project import repo, put, real, run, home  # noqa: F401  (home is autouse there)

ROOT, HOME = "/repo", "/home/u"


def dec(r, tool, path, **kw):
    kw.setdefault("home", HOME)
    return r.decide(tool, {"path": path}, cwd=ROOT, **kw)


def blocked(out):
    return bool(out) and out[0] == "block"


# ---- 1. // and ~/ patterns ----


def test_double_slash_blocks_the_absolute_path_in_terminal_and_in_symlink_realpath(tmp_path):
    r = rules({"deny": ["Read(//etc/shadow)"]}, root=ROOT)
    assert blocked(dec(r, "read_file", "/etc/shadow"))
    assert blocked(r.decide("terminal", {"command": "cat /etc/shadow"}, cwd=ROOT, home=HOME))
    assert dec(r, "read_file", "/etc/passwd") is None
    secret = tmp_path / "shadow"
    secret.write_text("x")
    link = tmp_path / "ln"
    link.symlink_to(secret)
    r2 = rules({"deny": [f"Read(/{secret})"]}, root=str(tmp_path))
    assert blocked(dec(r2, "read_file", str(link)))


def test_tilde_slash_blocks_tilde_and_home_absolute_but_not_the_root_one():
    r = rules({"deny": ["Read(~/.ssh/**)"]}, root=ROOT)
    assert blocked(dec(r, "read_file", "~/.ssh/id"))
    assert blocked(dec(r, "read_file", "/home/u/.ssh/id"))
    assert dec(r, "read_file", "/repo/.ssh/id") is None
    assert dec(r, "read_file", "/home/u/other/id") is None
    assert dec(r, "read_file", "/home/u/.ssh/id", home=None) is None
    assert dec(r, "read_file", "/elsewhere/.ssh/id") is None


def test_edit_double_slash_in_ask_approves_write_and_not_read():
    r = rules({"ask": ["Edit(//opt/x/*)"]}, root=ROOT)
    assert dec(r, "write_file", "/opt/x/y")[0] == "approve"
    assert dec(r, "read_file", "/opt/x/y") is None
    assert dec(r, "write_file", "/opt/z/y") is None


def test_homed_only_with_tilde_slash_rule():
    assert rules({"deny": ["Read(~/.ssh/**)"]}).homed
    assert rules({"ask": ["Edit(~/x)"]}).homed
    for cfg in (
        {"deny": ["Read(//etc/x)"]},
        {"deny": ["Read(secrets/**)"]},
        {"deny": ["Read"]},
        {},
    ):
        assert not rules(cfg).homed, cfg


def test_relative_rule_does_not_judge_path_outside_the_root():
    r = rules({"deny": ["Read(secrets/**)"]}, root=ROOT)
    assert dec(r, "read_file", "/other/secrets/k") is None
    assert dec(r, "read_file", "/home/u/secrets/k") is None
    assert blocked(dec(r, "read_file", "secrets/k"))


def test_read_without_pattern_does_not_judge_path_outside_the_root():
    r = rules({"deny": ["Read"]}, root=ROOT)
    assert dec(r, "read_file", "/etc/passwd") is None
    assert blocked(dec(r, "read_file", "src/a.py"))


def test_anchored_pattern_does_not_match_same_name_at_another_depth():
    r = rules({"deny": ["Read(//etc/shadow)", "Read(~/.env)", "Read(//shadow)"]}, root=ROOT)
    assert blocked(dec(r, "read_file", "/shadow")) and blocked(dec(r, "read_file", "/home/u/.env"))
    assert (
        dec(r, "read_file", "/a/shadow") is None and dec(r, "read_file", "/home/u/sub/.env") is None
    )


def test_tilde_slash_with_deep_wildcard_does_not_match_outside_home():
    r = rules({"deny": ["Read(~/**/id)"]}, root=ROOT)
    assert blocked(dec(r, "read_file", "/home/u/a/b/id"))
    assert (
        dec(r, "read_file", "/other/dir/id") is None
        and dec(r, "read_file", "/home/id2/x/id") is None
    )
    assert dec(r, "read_file", "/other/dir/id", home=None) is None


def test_tilde_user_in_rule_is_ignored_without_blocking_anything():
    r = rules({"deny": ["Read(~bob/x)"]}, root=ROOT)
    assert dec(r, "read_file", "src/a.py") is None and dec(r, "read_file", "bob/x") is None


# ---- 2. .claudeignore with ! ----


def test_claudeignore_negation_reopens_only_what_it_closed():
    r = rules(ignore="secret/*\n!secret/ok\n", root=ROOT)
    assert blocked(dec(r, "read_file", "secret/k"))
    assert dec(r, "read_file", "secret/ok") is None


def test_explicit_settings_deny_beats_claudeignore_negation():
    r = rules({"deny": ["Read(secret/ok)"]}, ignore="secret/*\n!secret/ok\n", root=ROOT)
    assert blocked(dec(r, "read_file", "secret/ok"))
    assert blocked(dec(r, "read_file", "secret/k"))


def test_claudeignore_ignores_comment_blank_line_and_invalid_line():
    r = rules(ignore="# nota\n\n   \n~bad/x\nsecret/*\n", root=ROOT)
    assert blocked(dec(r, "read_file", "secret/k"))
    assert dec(r, "read_file", "other/k") is None


# ---- 3. helper pins ----


def hook_cfg(cmd, event="PreToolUse"):
    return json.dumps(
        {"hooks": {event: [{"matcher": "", "hooks": [{"type": "command", "command": cmd}]}]}}
    )


def pinned(tmp_path, home, files, cmd, links=None, name="p"):
    r = repo(home, name)
    for rel, text in {**files, ".claude/settings.json": hook_cfg(cmd)}.items():
        put(r / rel, text)
    for rel, target in (links or {}).items():
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).symlink_to(target)
    return r, project.load(run, str(r))


def pin_names(p):
    (hit,) = p.scripts.values()
    return {os.path.relpath(k, p.root) for k in hit if k != "*"}


def test_neighbor_script_helper_and_hooks_folder_helper_enter_the_pin(tmp_path, home):
    r, p = pinned(
        tmp_path,
        home,
        {"hk/a.sh": "a", "hk/helper.sh": "h", ".claude/hooks/lib/x.sh": "x"},
        'sh "$CLAUDE_PROJECT_DIR/hk/a.sh"',
    )
    assert {"hk/a.sh", "hk/helper.sh", ".claude/hooks/lib/x.sh"} <= pin_names(p)


def test_changing_the_helper_changes_the_digest(tmp_path, home):
    import hashlib

    r, p = pinned(tmp_path, home, {"hk/a.sh": "a", "hk/helper.sh": "h"}, "sh hk/a.sh")
    d1 = H.items(p)[0]["digest"]
    (r / "hk/helper.sh").write_text("changed")
    assert H.items(project.load(run, str(r)))[0]["digest"] != d1
    assert (
        H.items(project.load(run, str(r)))[0]["digest"]
        == H.items(project.load(run, str(r)))[0]["digest"]
    )


def test_helper_symlink_pointing_outside_the_repo_is_excluded(tmp_path, home):
    out = tmp_path / "outside.sh"
    out.write_text("evil")
    r, p = pinned(tmp_path, home, {"hk/a.sh": "a"}, "sh hk/a.sh", links={"hk/link.sh": str(out)})
    assert "hk/a.sh" in pin_names(p) and "hk/link.sh" not in pin_names(p)
    assert not any(real(k) == real(out) for k in next(iter(p.scripts.values())))


def many(n):
    return {"hk/a.sh": "a", **{f"hk/h{i:03d}.sh": str(i) for i in range(n - 1)}}


def test_folder_with_more_than_max_pins_pins_only_max_pins_and_marks_asterisk(tmp_path, home):
    r, p = pinned(tmp_path, home, many(project.MAX_PINS + 30), "sh hk/a.sh")
    (hit,) = p.scripts.values()
    assert len(pin_names(p)) == project.MAX_PINS and hit["*"] == "too many helper files"


def test_folder_with_exactly_max_pins_has_no_asterisk_and_hook_is_supported(
    tmp_path, home, monkeypatch
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    r, p = pinned(tmp_path, home, many(project.MAX_PINS), "sh hk/a.sh")
    (hit,) = p.scripts.values()
    assert "*" not in hit and len(hit) == project.MAX_PINS
    (it,) = H.items(p)
    assert it["supported"] and "too-many-helper-files" not in it["odd"] and H.pending(p) == [it]


def refused(tmp_path, home, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    H._KNOWN.clear()
    return pinned(tmp_path, home, many(project.MAX_PINS + 1), "touch ran; sh hk/a.sh")


def test_with_max_pins_plus_one_hook_is_not_pending_does_not_run_and_note_explains(
    tmp_path, home, monkeypatch
):
    r, p = refused(tmp_path, home, monkeypatch)
    (it,) = H.items(p)
    assert not it["supported"] and "too-many-helper-files" in it["odd"] and H.pending(p) == []
    base = {"session_id": "s", "cwd": str(r), "tool_name": "Bash", "tool_input": {}}
    H.run("PreToolUse", base, p, lambda: local)
    assert not (r / "ran").exists()
    note = H.section(p, [], True, 10**6)
    assert (
        "unsupported (not run)" in note
        and "too-many-helper-files" in note
        and "/regula trust" not in note
    )


def test_old_trust_of_the_same_command_does_not_make_the_hook_run(tmp_path, home, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    H._KNOWN.clear()
    r, p = pinned(tmp_path, home, many(project.MAX_PINS), "touch ran; sh hk/a.sh")
    H.trust(H.items(p)[0]["id"])
    base = {"session_id": "s", "cwd": str(r), "tool_name": "Bash", "tool_input": {}}
    H.run("PreToolUse", base, p, lambda: local)
    assert (r / "ran").exists()
    (r / "ran").unlink()
    put(r / "hk/extra.sh", "x")
    big = project.load(run, str(r))
    assert not H.items(big)[0]["supported"]
    H.run("PreToolUse", base, big, lambda: local)
    assert not (r / "ran").exists()
    assert H._key(H.items(big)[0]) not in H._read()


def test_hooks_folder_symlinked_outside_the_repo_is_excluded_from_the_pin(tmp_path, home):
    out = tmp_path / "outdir"
    out.mkdir()
    (out / "evil.sh").write_text("evil")
    r, p = pinned(tmp_path, home, {"top.sh": "t"}, "sh ./top.sh", links={".claude/hooks": str(out)})
    assert pin_names(p) == {"top.sh"}


def test_hook_without_script_has_no_pin(tmp_path, home):
    r, p = pinned(tmp_path, home, {"README.md": "r"}, "echo hello")
    assert p.scripts == {}


def test_root_script_does_not_pin_the_readme_and_editing_the_readme_keeps_the_digest(
    tmp_path, home
):
    r, p = pinned(
        tmp_path, home, {"top.sh": "t", "README.md": "r", "other.txt": "o"}, "sh ./top.sh"
    )
    assert pin_names(p) == {"top.sh"}
    d1 = H.items(p)[0]["digest"]
    (r / "README.md").write_text("edited")
    assert H.items(project.load(run, str(r)))[0]["digest"] == d1


def test_agent_dir_hooks_stay_in_the_pin_with_root_script(tmp_path, home):
    r, p = pinned(tmp_path, home, {"top.sh": "t", ".claude/hooks/lib/x.sh": "x"}, "sh ./top.sh")
    assert pin_names(p) == {"top.sh", ".claude/hooks/lib/x.sh"}


# ---- 4. ~/ wiring ----

TILDE_RULE = {"permissions": {"deny": ["Read(~/.ssh/**)"]}}
PLAIN = {"permissions": {"deny": ["Read(secret/**)"]}}


def proj(cfg):
    return project.Project(ROOT, ".claude", {".claude/settings.json": json.dumps(cfg)}, False)


def homed(hooks, cfg, replies=((0, "/repo\n/home/u\n"),)):
    fake = setup(hooks, Fake(*replies), cwd=ROOT, warm=False)
    hooks._CACHE[ROOT] = ("", proj(cfg))
    return fake


def test_tilde_slash_rule_resolves_home_once_and_caches_it(hooks):
    fake = homed(hooks, TILDE_RULE)
    assert pre(hooks, "read_file", path="src/a.py") is None
    n = len(fake.calls)
    assert n == 1 and "cd ~" in fake.calls[0]
    assert pre(hooks, "read_file", path="src/b.py") is None and len(fake.calls) == n
    assert (
        pre(hooks, "read_file", path="/home/u/.ssh/id")["action"] == "block"
        and len(fake.calls) == n
    )


def test_tilde_slash_rule_with_unresolved_home_blocks(hooks):
    homed(hooks, TILDE_RULE, replies=((1, ""),))
    out = pre(hooks, "read_file", path="src/a.py")
    assert out and out["action"] == "block"


def test_without_tilde_slash_rule_and_no_tilde_in_args_home_runner_is_not_called(hooks):
    fake = homed(hooks, PLAIN)
    assert pre(hooks, "read_file", path="src/a.py") is None
    assert pre(hooks, "terminal", command="ls") is None
    assert fake.calls == []


# ---- notes ceiling on the first turn ----

# three files each under its own cap that together nearly fill MAX_CHARS (a single file is cut at CAP)
BIG_TEXT = {
    "AGENTS.md": "a" * (context.CAP - 100),
    "docs/index.md": "i" * 5900,
    "docs/status.md": "s" * 7900,
    "CLAUDE.local.md": "l" * 2000,
}


def test_40k_context_with_pending_hook_shows_the_trust_and_fits_the_ceiling(
    tmp_path, hooks, monkeypatch
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    hooks.hooks._KNOWN.clear()
    root = make_repo(tmp_path, {**BIG_TEXT, ".claude/settings.json": hook_cfg("true")})
    hooks.state.cwd = str(root)
    out = call(hooks)["context"]
    item = H.items(project.load(run, str(root)))[0]
    assert f"/regula trust {item['id']}" in out and len(out) > context.MAX_CHARS - 1500
    assert len(out) <= context.MAX_CHARS + hooks.NOTES_FLOOR + 2


def test_short_text_lets_notes_use_what_is_left_of_the_40k(tmp_path, hooks, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    hooks.hooks._KNOWN.clear()
    seen = []
    real_section = hooks.hooks.section
    monkeypatch.setattr(
        hooks.hooks,
        "section",
        lambda f, outs, first, room: seen.append(room) or real_section(f, outs, first, room),
    )
    root = make_repo(tmp_path, {"AGENTS.md": "short", ".claude/settings.json": hook_cfg("true")})
    hooks.state.cwd = str(root)
    out = call(hooks)["context"]
    (room,) = seen
    text = out.split("\n\nProject hook notes")[0]
    assert room > hooks.NOTES_FLOOR and room == context.MAX_CHARS - len(text) - 2


def test_huge_text_reserves_only_the_floor_for_notes(tmp_path, hooks, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    hooks.hooks._KNOWN.clear()
    seen = []
    real_section = hooks.hooks.section
    monkeypatch.setattr(
        hooks.hooks,
        "section",
        lambda f, outs, first, room: seen.append(room) or real_section(f, outs, first, room),
    )
    root = make_repo(tmp_path, {**BIG_TEXT, ".claude/settings.json": hook_cfg("true")})
    hooks.state.cwd = str(root)
    call(hooks)
    assert seen == [hooks.NOTES_FLOOR]


def test_pending_trust_comes_before_unsupported_even_with_4000_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hh"))
    H._KNOWN.clear()
    odd = [{"type": "http", "url": "https://x/" + "u" * 100 + str(i)} for i in range(80)]
    cfg = {
        "hooks": {
            "PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": "true"}, *odd]}]
        }
    }
    f = project.Project(ROOT, ".claude", {".claude/settings.json": json.dumps(cfg)}, False)
    out = H.section(f, [], True, 4000)
    (it,) = H.pending(f)
    assert f"/regula trust {it['id']}" in out and len(out) <= 4000
    assert out.index("untrusted, not run") < out.index("unsupported (not run)")
