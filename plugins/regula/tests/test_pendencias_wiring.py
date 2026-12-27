"""regula: pending-items wiring (gate, mcp names/notes, relative cwd, 25 s deadline, trust.json pin, hook script pins)."""

import hashlib
import json
import os
import subprocess
import sys
import threading
import types

import pytest

import hooks as H
import mcp_servers as M
import project
from test_gate import CFG, Fake, found, pre, setup
from test_hooks import hooks, make_repo  # noqa: F401  (fixture)
from test_mcp_servers import env, found as mfound, go, one, srv  # noqa: F401  (env is autouse there)
from test_project_hooks import local, mkroot, proj, trusted


# ---- 3. execute_code / process_manage go through the gate ----


@pytest.mark.parametrize(
    "tool,args",
    [
        ("execute_code", {"code": "print(1)"}),
        ("process_manage", {"action": "submit", "data": "ls"}),
    ],
)
def test_execute_code_and_process_manage_fail_closed_when_loading_fails(hooks, tool, args):
    setup(hooks, Fake((1, "boom")), warm=False)
    out = hooks.pre_tool_call(tool_name=tool, args=args, task_id="t")
    assert out["action"] == "block" and "retry now" in out["message"]


def test_gate_blocks_execute_code_and_process_manage_with_denied_path(hooks):
    setup(hooks)
    assert pre(hooks, "execute_code", code="open('.env').read()")["action"] == "block"
    assert pre(hooks, "process_manage", action="submit", data="cat .env")["action"] == "block"
    assert pre(hooks, "process_manage", action="write", data="cat .env")["action"] == "block"
    assert pre(hooks, "execute_code", code="print(1)") is None
    assert (
        pre(hooks, "process_manage", action="poll") is None
        and pre(hooks, "process_manage", action="list") is None
    )


def test_gate_asks_approval_for_rule_file_via_process_manage(hooks):
    setup(hooks)
    out = pre(hooks, "process_manage", action="submit", data="echo x > .mcp.json")
    assert out["action"] == "approve" and "rule files" in out["rule_key"]


# ---- 5. relative cwd ----


def test_relative_local_cwd_gets_quoted_cd(hooks):
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="my sub", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["cd 'my sub' && pwd && cd ~ && pwd"]


def test_relative_remote_cwd_gets_only_pwd(hooks, monkeypatch):
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": "ssh"}
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="sub", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["pwd && cd ~ && pwd"]


def test_remote_tilde_cwd_keeps_cd_tilde(hooks):
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": "ssh"}
    fake = setup(hooks, Fake((0, "/repo\n/home/nyra\n")), cwd="~", warm=False)
    hooks._CACHE["/repo"] = ("", found())
    pre(hooks, "read_file", path="x")
    assert fake.calls == ["cd ~ && pwd && cd ~ && pwd"]


# ---- 6. 25 s deadline ----


def clocked(hooks, monkeypatch, step, replies):
    now = [1000.0]
    timeouts = []
    monkeypatch.setattr(hooks, "time", types.SimpleNamespace(monotonic=lambda: now[0]))

    def runner(task_id, cwd):
        def run(command, timeout):
            timeouts.append(timeout)
            now[0] += step
            return replies.pop(0) if len(replies) > 1 else replies[0]

        return run

    hooks.state.cwd = "~"
    hooks._runner = runner
    return timeouts


def test_each_runner_call_gets_at_most_the_remaining_time(hooks, monkeypatch):
    timeouts = clocked(hooks, monkeypatch, 20, [(0, "/repo\n/home/nyra\n"), (3, "")])
    assert pre(hooks, "read_file", path="x") is None
    assert timeouts == [10, 5]


def test_less_than_1s_left_blocks_gate_tool_with_retry(hooks, monkeypatch):
    timeouts = clocked(hooks, monkeypatch, 24.5, [(0, "/repo\n/home/nyra\n"), (3, "")])
    out = pre(hooks, "read_file", path="x")
    assert out["action"] == "block" and "retry" in out["message"] and timeouts == [10]
    assert pre(hooks, "web_search", query="q") is None


def test_pre_llm_call_with_exceeded_deadline_returns_none_without_hanging(hooks, monkeypatch):
    timeouts = clocked(hooks, monkeypatch, 24.5, [(0, "/repo\n/home/nyra\n"), (3, "")])
    assert hooks.pre_llm_call(session_id="s", task_id="t") is None and timeouts == [10]


def test_hooks_run_respects_the_deadline(tmp_path):
    root = mkroot(tmp_path)
    f = trusted(H, proj(root, "PreToolUse", "touch ran", "Bash"))
    import time

    out = H.run(
        "PreToolUse",
        {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}},
        f,
        lambda: local,
        time.monotonic() + 0.5,
    )
    assert (
        out["action"] == "block" and "time budget" in out["message"] and not (root / "ran").exists()
    )
    out = H.run(
        "PostToolUse",
        {"tool_name": "Bash"},
        proj(root, "PostToolUse", "touch ran2", "Bash"),
        lambda: local,
        time.monotonic() + 0.5,
    )
    assert out is None and not (root / "ran2").exists()


# ---- 7. pinned trust.json ----


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    H._KNOWN.clear()
    H._PIN.clear(), H._OUTSIDE.clear(), H._NOTED.clear()
    monkeypatch.setenv("LC_ALL", "C")
    return H._store_path()


def test_external_change_to_trust_json_is_ignored_with_a_single_note(store, tmp_path):
    root = mkroot(tmp_path)
    f = proj(root, "PreToolUse", "touch ran", "Bash")
    H.trust(H.items(f)[0]["id"])
    key = next(iter(json.loads(store.read_text())))
    store.write_text(json.dumps({key: True, "evil\nkey": True}))
    assert H._read() == {key: True}
    store.write_text("{}")
    assert H._read() == {key: True} and H.pending(f) == []
    first = H.section(f, [], False, 10**6)
    assert H._OUTSIDE_NOTE in first and H.section(f, [], False, 10**6) == ""


def test_external_change_authorizing_a_new_hook_does_not_count(store, tmp_path):
    root = mkroot(tmp_path)
    a, b = proj(root, "PreToolUse", "true", "Bash"), proj(root, "PreToolUse", "touch ran", "Bash")
    H.trust(H.items(a)[0]["id"])
    it = H.items(b)[0]
    store.write_text(json.dumps({H._key(it): True}))
    assert H.pending(b) == [it] or [x["id"] for x in H.pending(b)] == [it["id"]]


def test_trust_and_revoke_via_command_repin_and_clear_the_note(store, tmp_path):
    root = mkroot(tmp_path)
    f = proj(root, "PreToolUse", "true", "Bash")
    it = H.items(f)[0]
    H.command(f"trust {it['id']}")
    store.write_text("{}")
    H._read()
    assert store in H._OUTSIDE
    H.command(f"revoke {it['id']}")
    assert store not in H._OUTSIDE and H._read() == {}
    H.command(f"trust {it['id']}")
    assert H._trusted(it, H._read()) and H.section(f, [], False, 10**6) == ""


def test_two_concurrent_trusts_are_not_lost(store, tmp_path):
    root = mkroot(tmp_path)
    cfg = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": f"true {i}"} for i in range(24)],
                }
            ]
        }
    }
    f = project.Project(str(root), ".claude", {".claude/settings.json": json.dumps(cfg)}, False)
    its = H.items(f)
    ts = [threading.Thread(target=H.trust, args=(it["id"],)) for it in its]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert H.pending(f) == [] and len(json.loads(store.read_text())) == 24


# ---- 8. hook scripts ----


def repo_with_script(tmp_path, cmd, body="echo a", extra=None):
    cfg = {
        "hooks": {"PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": cmd}]}]}
    }
    files = {".claude/settings.json": json.dumps(cfg), "x.sh": body, **(extra or {})}
    return make_repo(tmp_path, files)


@pytest.mark.parametrize(
    "cmd", ["$CLAUDE_PROJECT_DIR/x.sh", "${CLAUDE_PROJECT_DIR}/x.sh", "./x.sh", "sh x.sh"]
)
def test_script_called_by_hook_enters_the_digest_and_the_listing(store, tmp_path, cmd):
    root = repo_with_script(tmp_path, cmd)
    f = project.load(local, str(root))
    (path,) = f.scripts[cmd]
    assert path.endswith("/x.sh") and f.scripts[cmd][path] == hashlib.sha256(b"echo a").hexdigest()
    it = H.items(f)[0]
    assert it["scripts"] and f"script={path}@{f.scripts[cmd][path][:12]}" in H.describe(it)


def test_digest_is_stable_across_two_loads_and_changes_with_the_script(store, tmp_path):
    root = repo_with_script(tmp_path, "./x.sh")
    a, b = (H.items(project.load(local, str(root)))[0] for _ in range(2))
    assert a["id"] == b["id"] and a["digest"] == b["digest"]
    (root / "x.sh").write_text("echo b")
    c = H.items(project.load(local, str(root)))[0]
    assert c["id"] != a["id"] and c["digest"] != a["digest"]


def test_missing_script_is_not_pinned(store, tmp_path):
    root = repo_with_script(tmp_path, "./missing.sh")
    f = project.load(local, str(root))
    assert f.scripts == {} and "script=" not in H.describe(H.items(f)[0])


def test_script_outside_the_root_is_not_pinned(store, tmp_path):
    outside = tmp_path / "out.sh"
    outside.write_text("echo o")
    root = repo_with_script(tmp_path, f"{outside}")
    assert project.load(local, str(root)).scripts == {}


def test_script_changed_after_trust_does_not_run_and_says_script_changed(store, tmp_path):
    root = repo_with_script(tmp_path, "touch ran; ./x.sh")
    old = project.load(local, str(root))
    trusted(H, old)
    (root / "x.sh").write_text("touch pwned")
    base = {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}}
    out = H.run("PreToolUse", base, old, lambda: local)
    assert (
        out["action"] == "block"
        and "script changed since trust" in out["message"]
        and "x.sh" in out["message"]
    )
    assert not (root / "ran").exists() and not (root / "pwned").exists()
    new = project.load(local, str(root))
    assert H.pending(new) and H.run("PreToolUse", base, new, lambda: local) is None


def test_changed_script_with_localized_sha256sum_still_names_the_script(
    store, tmp_path, monkeypatch
):
    probe = subprocess.run(
        [
            "sh",
            "-c",
            "cd /tmp && echo a > nyra_l.txt && sha256sum nyra_l.txt > nyra_l.sum && echo b > nyra_l.txt; LC_ALL=pt_BR.UTF-8 sha256sum -c --quiet nyra_l.sum 2>&1",
        ],
        capture_output=True,
        text=True,
    ).stdout
    if "FAILED" in probe:
        pytest.skip("locale pt_BR.UTF-8 unavailable on this host: sha256sum does not localize")
    monkeypatch.setenv("LC_ALL", "pt_BR.UTF-8")
    root = repo_with_script(tmp_path, "touch ran; ./x.sh")
    old = project.load(local, str(root))
    trusted(H, old)
    (root / "x.sh").write_text("touch pwned")
    out = H.run(
        "PreToolUse",
        {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}},
        old,
        lambda: local,
    )
    assert "script changed since trust" in out["message"] and "x.sh" in out["message"]


def test_unchanged_script_runs_normally(store, tmp_path):
    root = repo_with_script(tmp_path, "touch ran; ./x.sh")
    f = trusted(H, project.load(local, str(root)))
    H.run(
        "PreToolUse",
        {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}},
        f,
        lambda: local,
    )
    assert (root / "ran").exists()


@pytest.mark.parametrize("name", ["plain", "g\r", "g\rz", "a(1)"])
def test_unquoted_project_dir_script_is_pinned_in_an_odd_root(store, tmp_path, name):
    cmd = "bash $CLAUDE_PROJECT_DIR/h.sh"
    root = repo_with_script(tmp_path, cmd, extra={"h.sh": "touch ran"}).rename(tmp_path / name)
    old = project.load(local, str(root))
    assert list(old.scripts.get(cmd, {})) == [str(root / "h.sh")]
    trusted(H, old)
    base = {"session_id": "s", "cwd": str(root), "tool_name": "Bash", "tool_input": {}}
    assert H.run("PreToolUse", base, old, lambda: local) is None
    (root / "ran").unlink()  # control: the trusted script does run from this root
    (root / "h.sh").write_text("touch ran pwned")
    out = H.run("PreToolUse", base, old, lambda: local)
    assert out["action"] == "block" and "script changed since trust" in out["message"]
    assert not (root / "ran").exists() and not (root / "pwned").exists()


def test_a_carriage_return_is_escaped_in_what_the_user_approves(store, tmp_path):
    root = repo_with_script(tmp_path, "./x.sh").rename(tmp_path / "g\rz")
    it = H.items(project.load(local, str(root)))[0]
    for text in (H.command("list"), H.command(f"trust {it['id']}")):
        assert "\r" not in text
        assert f"script={str(root / 'x.sh')!r}@" in text and f"root={str(root)!r}" in text
    (line,) = M.listing(mfound(srv(), root=str(root)))
    assert "\r" not in line and f"root={str(root)!r}" in line


# ---- 4. mcp: names and notes ----


@pytest.mark.parametrize("n,ok", [(28, True), (29, False)])
def test_server_with_too_long_a_name_is_not_supported(env, n, ok):
    it = one(mfound({"a" * n: {"command": "x"}}))
    assert it["supported"] is ok
    assert ok or "name too long" in " ".join(it["odd"])


def test_identical_failure_note_is_not_repeated(env):
    f = mfound({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    env.tools = 0
    key = ("/repo", one(f)["digest"])
    assert len(go(f)) == 1
    M._FAILED.pop(key)
    env.taken.clear()
    assert go(f) == []
    M._FAILED.pop(key)
    env.tools = 1
    env.taken.clear()
    (note,) = go(f)
    assert "registered" in note


def test_finished_threads_are_pruned(env):
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    M._THREADS.append(dead)
    f = mfound({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    go(f)
    assert dead not in M._THREADS and len(M._THREADS) <= 1


@pytest.mark.parametrize("name", ["we%rd.sh", "back\\slash.sh"])
def test_script_with_char_that_breaks_sha256sum_stays_out_of_the_pin(store, tmp_path, name):
    root = repo_with_script(tmp_path, f"./{name}".replace("\\", "\\\\"), extra={name: "echo a"})
    f = project.load(local, str(root))
    assert f.scripts == {}
