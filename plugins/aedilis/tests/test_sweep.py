"""disk-guard: sweep.run() against real git repos in tmp_path, and the plugin end to end (local terminal)."""

import base64
import json
import os
import runpy
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import sweep  # noqa: E402

OLD = 5 * 86400  # older than the 3 days default of max_age_days


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """HOME in tmp_path, no user/system git config (a global excludes file would change what is ignored)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return tmp_path


def repo(home, ignore="", name="proj", base="repos"):
    path = home / base / name
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / ".gitignore").write_text(ignore)
    return path


def put(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def age(path, seconds=OLD):
    """Push mtimes of the tree (files and dirs, including itself) back; call it after the tree is complete."""
    t = time.time() - seconds
    for top, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(top, name), (t, t))
    os.utime(path, (t, t))


def request(home, **kw):
    return {"root": str(home), "roots": [str(home / "repos")], "apply": True, "force": True, **kw}


def paths(items):
    return {os.path.realpath(i["path"]) for i in items}


def real(p):
    return os.path.realpath(p)


def test_old_ignored_target_removed_and_dry_run_keeps_it(home):
    # covers: removal of an ignored, old, untracked build dir; apply=False must only report it
    r = repo(home, "target/\n")
    t = r / "target"
    put(t / "debug" / "a.o")
    age(t)
    dry = sweep.run(request(home, apply=False))
    assert paths(dry["removed"]) == {real(t)} and t.exists()
    out = sweep.run(request(home))
    assert paths(out["removed"]) == {real(t)}
    assert not t.exists()
    assert not (r / "target.disk-guard-trash").exists()


def test_fresh_target_stays(home):
    # covers: age check; dies if `now - newest < max_age` is inverted
    r = repo(home, "target/\n")
    put(r / "target" / "debug" / "a.o")
    out = sweep.run(request(home))
    assert out["removed"] == [] and (r / "target" / "debug" / "a.o").exists()


def test_old_venv_and_node_modules_kept_and_listed(home):
    # covers: environments are never removed; dies if _environment is dropped
    r = repo(home, ".venv/\nnode_modules/\n")
    put(r / ".venv" / "pyvenv.cfg")
    put(r / "node_modules" / "pkg" / "i.js")
    age(r / ".venv")
    age(r / "node_modules")
    out = sweep.run(request(home))
    assert out["removed"] == []
    assert paths(out["environments"]) == {real(r / ".venv"), real(r / "node_modules")}
    assert (r / ".venv" / "pyvenv.cfg").exists() and (r / "node_modules" / "pkg" / "i.js").exists()


def test_build_inside_ignored_parent_stays(home):
    # covers: ignored parent (var/) is a working area; dies if the parent check is dropped
    r = repo(home, "var/\n")
    put(r / "var" / "build" / "data.bin")
    age(r / "var")
    out = sweep.run(request(home))
    assert out["removed"] == [] and (r / "var" / "build" / "data.bin").exists()


def test_target_not_ignored_or_with_tracked_file_stays(home):
    # covers: name alone is not enough (not ignored); ignored but holding a tracked file is kept too
    plain = repo(home, "", "plain")
    put(plain / "target" / "a.o")
    age(plain / "target")
    tracked = repo(home, "target/\n", "tracked")
    put(tracked / "target" / "keep.txt")
    put(tracked / "target" / "x.o")
    subprocess.run(["git", "-C", str(tracked), "add", "-f", "target/keep.txt"], check=True)
    age(tracked / "target")
    out = sweep.run(request(home))
    assert out["removed"] == []
    assert (plain / "target" / "a.o").exists() and (tracked / "target" / "keep.txt").exists()


def test_sources_and_tests_never_touched(home):
    # covers: only build outputs go; an old tests/ and src/ beside a removable target/ survive
    r = repo(home, "target/\n")
    put(r / "tests" / "test_x.py")
    put(r / "src" / "main.py")
    put(r / "target" / "a.o")
    for d in ("tests", "src", "target"):
        age(r / d)
    out = sweep.run(request(home))
    assert paths(out["removed"]) == {real(r / "target")}
    assert (r / "tests" / "test_x.py").exists() and (r / "src" / "main.py").exists()


def test_cachedir_tag_signature_checked(home):
    # covers: a valid tag removes the dir whatever its name; a wrong signature does not
    good, bad = home / "repos" / "cc_good", home / "repos" / "cc_bad"
    put(good / "CACHEDIR.TAG", sweep.CACHEDIR_SIGNATURE + "\n# cache\n")
    put(good / "blob")
    put(bad / "CACHEDIR.TAG", "Signature: 00000000000000000000000000000000\n")
    put(bad / "blob")
    age(good)
    age(bad)
    out = sweep.run(request(home))
    assert paths(out["removed"]) == {real(good)}
    assert (bad / "blob").exists() and not good.exists()


def test_below_threshold_without_force_removes_nothing(home):
    # covers: the usage gate; threshold above 100% can never be reached
    r = repo(home, "target/\n")
    put(r / "target" / "a.o")
    age(r / "target")
    out = sweep.run(request(home, force=False, threshold=101))
    assert out["removed"] == [] and (r / "target" / "a.o").exists()
    assert out["usage_after"] == out["usage_before"]


@pytest.fixture
def fake_uv(home, monkeypatch):
    """A uv on PATH that logs its argv; `cache dir` answers a directory that exists."""
    bin_dir, cache, log = home / "bin", home / "uvcache", home / "uv.log"
    put(cache / "blob")
    put(bin_dir / "uv", f'#!/bin/sh\necho "$@" >> {log}\n[ "$1 $2" = "cache dir" ] && echo {cache}\nexit 0\n')
    (bin_dir / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return lambda: log.read_text().splitlines() if log.exists() else []


def test_uv_not_called_below_threshold_and_clean_has_no_force(home, fake_uv):
    # covers: uv only when the disk is still full; the control run proves the fake uv would have been hit
    out = sweep.run(request(home, uv=True, threshold=101))
    assert fake_uv() == [] and out["removed"] == []
    sweep.run(request(home, uv=True, threshold=0.01))
    assert fake_uv() == ["cache dir", "cache clean"]


@pytest.fixture
def plug(home, monkeypatch):
    """The plugin loaded with runpy and a local terminal; returns its real globals (patch _run etc. there)."""
    fake = home / "bin"
    put(fake / "uv", "#!/bin/sh\nexit 0\n")  # the sweep runs with uv=True: never reach a real uv
    (fake / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    tools = types.ModuleType("tools")
    ft, tt = types.ModuleType("tools.file_tools"), types.ModuleType("tools.terminal_tool")
    ft._get_file_ops = lambda task_id: pytest.fail("local terminal must not use the file ops")
    tt._get_env_config = lambda: {"env_type": "local"}
    for name, mod in (("tools", tools), ("tools.file_tools", ft), ("tools.terminal_tool", tt)):
        monkeypatch.setitem(sys.modules, name, mod)
    # run_path returns a copy of the namespace; the functions' __globals__ is the live one that patches must hit
    return runpy.run_path(str(PLUGIN / "__init__.py"), run_name="disk_guard_plugin")["_command"].__globals__


def test_plugin_run_then_describe_and_announce_once(home, plug):
    # covers: plugin end to end on a local terminal: launch, last.json, /disk-guard text, one announcement
    plugin = plug

    moved = repo(home, "target/\n", base="code-repos")  # the plugin's ROOTS include ~/code-repos
    put(moved / "target" / "a.o")
    age(moved / "target")

    assert plugin["_command"]("") == "disk-guard: nenhuma limpeza registrada ainda."
    assert plugin["_command"]("run") == "disk-guard: limpeza iniciada no terminal."
    last = home / ".cache" / "disk-guard" / "last.json"
    deadline = time.monotonic() + 60
    while not last.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert last.exists(), "sweep never wrote last.json"
    assert json.loads(last.read_text().split("DISK-GUARD ", 1)[1])["removed"][0]["path"].endswith("proj/target")
    assert not (moved / "target").exists()
    text = plugin["_command"]("")
    assert text.startswith("disk-guard: disco") and "proj/target" in text
    first = plugin["pre_llm_call"]()
    assert first and "disk-guard: disco" in first["context"]
    assert plugin["pre_llm_call"]() is None


def test_dist_and_build_are_not_candidates(home):
    # covers: BUILD_NAMES is target/node_modules/.venv only; dies if "dist" or "build" is added back
    r = repo(home, "dist/\nbuild/\n")
    put(r / "dist" / "app.exe")
    put(r / "build" / "out.o")
    age(r / "dist")
    age(r / "build")
    out = sweep.run(request(home))
    assert out["removed"] == []
    assert (r / "dist" / "app.exe").exists() and (r / "build" / "out.o").exists()


def test_leftover_trash_cleaned_only_with_apply_and_rebuilt_target_removed(home):
    # covers: a cut-off removal leaves NAME.disk-guard-trash-<pid>; apply=True finishes it, apply=False keeps it,
    # and a target/ rebuilt beside it is still removed (the pid suffix keeps the rename from colliding)
    r = repo(home, "target/\n")
    leftover = r / "target.disk-guard-trash-999"
    put(leftover / "half.o")
    put(r / "target" / "a.o")
    age(r / "target")
    sweep.run(request(home, apply=False))
    assert (leftover / "half.o").exists() and (r / "target" / "a.o").exists()
    out = sweep.run(request(home))
    assert not leftover.exists()
    assert paths(out["removed"]) == {real(r / "target")} and not (r / "target").exists()


def test_main_stamps_started(home, capsys):
    # covers: the result carries `started` (wall clock) that the plugin compares with its launch
    before = time.time()
    sweep.main(base64.b64encode(json.dumps(request(home)).encode()).decode())
    result = json.loads(capsys.readouterr().out.split(sweep.MARKER, 1)[1])
    assert before <= result["started"] <= time.time()


def test_pre_llm_call_ignores_older_result_and_throttles_reads(plug):
    # covers: a last.json started before our launch (minus slack) is an older sweep's; reads are rate limited
    plug["_pending"].set()
    plug["_launched"] = 10_000.0
    reads = []
    answers = [
        {"started": 10_000.0 - plug["CLOCK_SLACK_S"] - 1, "removed": [{"path": "old", "bytes": 1}]},
        {"started": 10_000.0, "removed": [{"path": "new", "bytes": 1}], "usage_before": 90},
    ]

    def last(task_id):
        reads.append(task_id)
        return answers[len(reads) - 1]

    plug["_last"] = last
    plug["_last_look"] = -1e9
    assert plug["pre_llm_call"]() is None and plug["_pending"].is_set()
    assert plug["pre_llm_call"]() is None and len(reads) == 1  # within LOOK_EVERY_S: no second read
    plug["_last_look"] = time.monotonic() - plug["LOOK_EVERY_S"] - 1
    ctx = plug["pre_llm_call"]()
    assert ctx and "disk-guard: disco" in ctx["context"] and len(reads) == 2
    assert not plug["_pending"].is_set()


def test_run_with_lock_held_reports_busy_and_stays_not_pending(home, plug):
    # covers: flock -n ... true || BUSY; dies if the busy check is dropped (the background flock fails silently)
    lock = home / ".cache" / "disk-guard" / "lock"
    lock.parent.mkdir(parents=True)
    holder = subprocess.Popen(["flock", "-n", str(lock), "sleep", "60"])
    try:
        deadline = time.monotonic() + 10
        while subprocess.run(["flock", "-n", str(lock), "true"]).returncode == 0:
            assert time.monotonic() < deadline, "holder never took the lock"
            time.sleep(0.05)
        assert plug["_command"]("run") == "disk-guard: já há uma limpeza rodando no terminal."
        assert not plug["_pending"].is_set()
    finally:
        holder.kill()
        holder.wait()


def test_on_session_end_does_not_block(plug):
    # covers: the df/launch runs in a thread; dies if on_session_end calls _run inline (2 s here)
    plug["_run"] = lambda command, task_id, timeout=30: (time.sleep(2), (0, ""))[1]
    plug["_last_check"] = -1e9
    t0 = time.monotonic()
    plug["on_session_end"](task_id="t")
    assert time.monotonic() - t0 < 0.5


@pytest.fixture
def ssh(plug, monkeypatch):
    """ssh backend; `env` is what get_active_env answers; `ops` records _get_file_ops calls (a result is waiting)."""
    state = types.SimpleNamespace(env=None, ops=[])
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": "ssh"}
    life = types.ModuleType("tools.terminal_tool_lifecycle")
    life.get_active_env = lambda task_id: state.env
    monkeypatch.setitem(sys.modules, "tools.terminal_tool_lifecycle", life)
    waiting = "DISK-GUARD " + json.dumps({"started": 10_000.0, "removed": [{"path": "p", "bytes": 1}]})

    def file_ops(task_id):
        state.ops.append(task_id)
        return types.SimpleNamespace(_exec=lambda command, timeout: types.SimpleNamespace(exit_code=0, stdout=waiting))

    sys.modules["tools.file_tools"]._get_file_ops = file_ops
    plug["_pending"].set()
    plug["_launched"] = 10_000.0
    plug["_last_look"] = -1e9
    return state


def test_pre_llm_call_without_live_terminal_keeps_pending_and_look_window(plug, ssh):
    # covers: ssh with no active terminal must not create one; the result is read by the next turn that has one
    assert plug["pre_llm_call"](task_id="t") is None
    assert ssh.ops == [] and plug["_pending"].is_set() and plug["_last_look"] == -1e9
    ssh.env = object()
    ctx = plug["pre_llm_call"](task_id="t")
    assert ctx and "disk-guard: disco" in ctx["context"] and ssh.ops == ["t"]
    assert not plug["_pending"].is_set()


def test_check_needs_live_terminal_on_ssh(plug, ssh):
    # covers: the on_session_end thread (_check) does not create a terminal either; with one it still launches
    plug["_check"]("t")
    assert ssh.ops == []
    ssh.env = object()
    plug["_check"]("t")
    assert ssh.ops == ["t"]


def test_local_backend_ignores_active_env(plug, ssh):
    # covers: local runs subprocess, never needs a terminal object; get_active_env None must not block it
    sys.modules["tools.terminal_tool"]._get_env_config = lambda: {"env_type": "local"}
    plug["_run"] = lambda command, task_id, timeout=30: (0, "DISK-GUARD " + json.dumps(
        {"started": 10_000.0, "removed": [{"path": "p", "bytes": 1}]}))
    ctx = plug["pre_llm_call"](task_id="t")
    assert ctx and "disk-guard: disco" in ctx["context"] and not plug["_pending"].is_set()
    plug["_pending"].clear()
    started = []
    plug["_run"] = lambda command, task_id, timeout=30: (started.append(task_id), (0, "DISK-GUARD-STARTED"))[1]
    plug["_check"]("t")
    assert started == ["t"] and plug["_pending"].is_set()


def test_missing_lifecycle_module_keeps_old_behaviour(plug, ssh, monkeypatch):
    # covers: Hermes without terminal_tool_lifecycle (ImportError) behaves as before: the terminal is used
    monkeypatch.delitem(sys.modules, "tools.terminal_tool_lifecycle")
    ctx = plug["pre_llm_call"](task_id="t")
    assert ctx and ssh.ops == ["t"]
    plug["_check"]("t")
    assert ssh.ops == ["t", "t"]


def bench(home):
    """A scratch dir with an old tree, an old file, a fresh tree, an old symlink and an old trash-named tree."""
    b = home / "bench"
    put(b / "old_tree" / "sub" / "a.o", "x" * 100)
    put(b / "old_file.txt")
    put(b / "fresh_tree" / "a.o")
    put(b / "old.disk-guard-trash-1" / "a.o")
    (b / "link").symlink_to(home)
    for n in ("old_tree", "old_file.txt", "old.disk-guard-trash-1"):
        age(b / n)
    os.utime(b / "link", (time.time() - OLD,) * 2, follow_symlinks=False)
    return b


def test_scratch_old_entries_removed_below_threshold_fresh_symlink_and_trash_stay(home):
    # covers: scratch sweep runs before the usage gate (force=False, threshold=101) and only takes old direct entries
    b = bench(home)
    out = sweep.run(request(home, force=False, threshold=101, scratch=[str(b)]))
    assert paths(out["removed"]) == {real(b / "old_tree"), real(b / "old_file.txt")}
    assert {os.path.basename(r["path"]): r["bytes"] for r in out["removed"]}["old_tree"] > 0
    assert out["freed"] == sum(r["bytes"] for r in out["removed"])
    assert not (b / "old_tree").exists() and not (b / "old_file.txt").exists()
    assert (b / "fresh_tree" / "a.o").exists() and (b / "link").is_symlink() and (b / "old.disk-guard-trash-1").exists()
    assert home.exists()


def test_scratch_entry_is_as_new_as_its_newest_file(home):
    # covers: _newest decides, not the entry's own mtime: an old dir with a fresh file inside stays
    b = home / "bench"
    put(b / "busy" / "a.o")
    put(b / "busy" / "sub" / "new.o")
    old = time.time() - OLD
    for p in (b / "busy" / "a.o", b / "busy" / "sub", b / "busy"):
        os.utime(p, (old, old))
    out = sweep.run(request(home, force=False, threshold=101, scratch=[str(b)]))
    assert out["removed"] == [] and (b / "busy" / "sub" / "new.o").exists()


def test_scratch_dry_run_lists_but_keeps_and_missing_bench_is_ignored(home):
    b = bench(home)
    out = sweep.run(request(home, apply=False, scratch=[str(home / "nope"), str(b)]))
    assert paths(out["removed"]) == {real(b / "old_tree"), real(b / "old_file.txt")}
    assert (b / "old_tree").exists() and (b / "old_file.txt").exists()


def test_no_scratch_in_request_touches_nothing(home):
    b = bench(home)
    out = sweep.run(request(home, force=False, threshold=101))
    assert out["removed"] == [] and (b / "old_tree").exists()


def test_request_scratch_comes_from_sysone_scratch_dirs(plug, monkeypatch):
    monkeypatch.delenv("SYSONE_SCRATCH_DIRS", raising=False)
    assert plug["_request"]()["scratch"] == []
    monkeypatch.setenv("SYSONE_SCRATCH_DIRS", "/srv/a::/srv/b")
    assert plug["_request"]()["scratch"] == ["/srv/a", "/srv/b"]


def test_launch_command_has_find_only_with_scratch(plug, monkeypatch):
    monkeypatch.delenv("SYSONE_SCRATCH_DIRS", raising=False)
    plain = plug["_launch_command"](False)
    assert "find " not in plain and "-mmin" not in plain and "DISK-GUARD-OK" in plain
    monkeypatch.setenv("SYSONE_SCRATCH_DIRS", "/srv/a")
    cmd = plug["_launch_command"](False)
    find = "find /srv/a -mindepth 1 -maxdepth 1 -mmin +4320"
    assert find in cmd and cmd.index(find) < cmd.index("DISK-GUARD-OK")  # a stale entry short-circuits the usage check


def test_launch_command_starts_below_threshold_only_for_a_stale_bench(home, plug, monkeypatch):
    plug["THRESHOLD"] = 101
    b = bench(home)
    monkeypatch.setenv("SYSONE_SCRATCH_DIRS", str(b))
    assert "DISK-GUARD-STARTED" in plug["_run"](plug["_launch_command"](False), "")[1]
    deadline = time.monotonic() + 20
    while (b / "old_tree").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not (b / "old_tree").exists() and (b / "fresh_tree").exists()
    fresh = home / "bench2"
    put(fresh / "new.txt")
    monkeypatch.setenv("SYSONE_SCRATCH_DIRS", str(fresh))
    assert "DISK-GUARD-OK" in plug["_run"](plug["_launch_command"](False), "")[1]


def test_scratch_that_is_home_or_above_is_ignored(home):
    # covers: a mistyped setting must not sweep the home; HOME is tmp_path (autouse fixture), never the real one
    put(home / "old_dir" / "a.o")
    put(home / "old_file.txt")
    age(home / "old_dir")
    age(home / "old_file.txt")
    for bad in ("~", "/", str(home), str(home.parent), str(home.parent.parent)):
        out = sweep.run(request(home, force=False, threshold=101, scratch=[bad]))
        assert out["removed"] == [], bad
        assert (home / "old_dir" / "a.o").exists() and (home / "old_file.txt").exists(), bad


def test_scratch_entry_with_a_new_leaf_five_levels_down_stays_and_without_it_goes(home):
    b = home / "bench"
    deep = "l1/l2/l3/l4/l5"
    for name in ("busy", "idle"):
        put(b / name / deep / "new.o")
        put(b / name / "a.o")
        age(b / name)
    os.utime(b / "busy" / deep / "new.o", None)  # fresh mtime on the leaf only
    out = sweep.run(request(home, force=False, threshold=101, scratch=[str(b)]))
    assert paths(out["removed"]) == {real(b / "idle")}
    assert (b / "busy" / deep / "new.o").exists() and not (b / "idle").exists()


def test_scratch_that_is_the_parent_of_home_leaves_an_aged_home_alone(home):
    # the home dir itself is old too, so only the ancestor check keeps it from being taken as an old entry
    put(home / "old_file.txt")
    age(home)
    out = sweep.run(request(home, force=False, threshold=101, scratch=[str(home.parent)]))
    assert out["removed"] == [] and (home / "old_file.txt").exists()


def test_exhausted_bench_budget_skips_the_bench_but_builds_still_get_theirs(home, monkeypatch):
    # covers: the bench walk gets half of budget_seconds; the clock jumps 60% of it while the bench is walked
    budget, clock, real_newest = 100, [0.0], sweep._newest
    monkeypatch.setattr(sweep.time, "monotonic", lambda: clock[0])

    def newest(path, deadline, depth=3):
        if depth == 64:
            clock[0] += 0.6 * budget
        return real_newest(path, deadline, depth)

    monkeypatch.setattr(sweep, "_newest", newest)
    b = home / "bench"
    put(b / "old_tree" / "a.o")
    age(b / "old_tree")
    r = repo(home, "target/\n")
    put(r / "target" / "a.o")
    age(r / "target")
    out = sweep.run(request(home, scratch=[str(b)], budget_seconds=budget))
    assert out["skipped"] == [{"path": real(b / "old_tree"), "why": "time"}]
    assert (b / "old_tree").exists()
    assert paths(out["removed"]) == {real(r / "target")} and not (r / "target").exists()
