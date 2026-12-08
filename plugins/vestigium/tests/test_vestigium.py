"""checkpoint-tools with Hermes core replaced by fakes in sys.modules (core is absent in CI)."""

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"


def row(workdir, h, **kw):
    return {
        "workdir": workdir,
        "short_hash": h,
        "hash": h * 8,
        "timestamp": "t" + h,
        "reason": "r" + h,
        "files_changed": 1,
        "insertions": 2,
        "deletions": 3,
        "secret": "x",
        **kw,
    }


class Mgr:
    rows: list = []
    unsupported = ""
    calls: list = []

    def __init__(self, **kw):
        self.kw = kw

    def unsupported_backend_reason(self, task_id):
        return self.unsupported

    def list_all_checkpoints(self):
        return self.rows

    def diff(self, workdir, commit):
        return {"diff": f"{workdir}@{commit}"}

    def restore(self, workdir, commit, safe=False, strict=False):
        Mgr.calls.append((workdir, commit, safe, strict))
        return {"restored": commit}


class OldMgr(Mgr):
    def restore(self, workdir, commit, safe=False):
        Mgr.calls.append((workdir, commit, safe))
        return {"restored": commit}


def resolve_checkpoint_ref(rows, ref):
    if ref.isdigit():
        if not 1 <= int(ref) <= len(rows):
            raise ValueError(f"No checkpoint #{ref}")
        return rows[int(ref) - 1]["hash"]
    return ref  # a hash is passed through: the plugin must check it belongs to the project


@pytest.fixture
def env(monkeypatch):
    """Returns a namespace: cfg (checkpoints section), mgr class, remote env cwd, TERMINAL_CWD."""
    s = types.SimpleNamespace(cfg={"enabled": True}, mgr=Mgr, cwd="", term_cwd="")
    Mgr.rows, Mgr.unsupported, Mgr.calls = [], "", []

    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, m)
        return m

    mod("hermes_cli")
    mod("hermes_cli.config", load_config=lambda: {"checkpoints": s.cfg})
    mod("tools")
    mod("tools.checkpoint_manager", CheckpointManager=lambda **kw: s.mgr(**kw))
    mod(
        "tools.checkpoint_remote",
        is_remote_backend=lambda: True,
        remote_env=lambda task_id: types.SimpleNamespace(cwd=s.cwd),
    )
    mod("tools.terminal_scope", terminal_env=lambda key, default="": s.term_cwd)
    mod("tools.checkpoint_refs", resolve_checkpoint_ref=resolve_checkpoint_ref)

    spec = importlib.util.spec_from_file_location("checkpoint_tools_under_test", PLUGIN)
    s.plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s.plugin)
    return s


def call(env, fn, **args):
    return json.loads(getattr(env.plugin, fn)(args, "tid"))


TOOLS = ("checkpoint_list", "checkpoint_diff", "checkpoint_restore")


@pytest.mark.parametrize("fn", TOOLS)
@pytest.mark.parametrize("cfg", [{}, {"enabled": False}, False, None])
def test_off_or_absent_config_returns_error(env, fn, cfg):
    env.cfg = cfg
    assert call(env, fn, ref="1", path="/r")["error"].startswith("Checkpoints are off")


@pytest.mark.parametrize("fn", TOOLS)
def test_bool_true_config_is_accepted(env, fn):
    env.cfg = True
    Mgr.rows = [row("/r", "a")]
    assert "error" not in call(env, fn, ref="1", path="/r")


@pytest.mark.parametrize("fn", TOOLS)
def test_unsupported_backend_reason_is_returned(env, fn):
    Mgr.unsupported = "backend X unsupported"
    Mgr.rows = [row("/r", "a")]
    assert call(env, fn, ref="1", path="/r") == {"error": "backend X unsupported"}


def test_missing_path_uses_remote_env_cwd_before_terminal_cwd(env):
    Mgr.rows = [row("/r", "a"), row("/t", "b")]
    env.cwd, env.term_cwd = "/r", "/t"
    assert call(env, "checkpoint_list")["project"] == "/r"


def test_missing_path_falls_back_to_terminal_cwd(env):
    Mgr.rows = [row("/r", "a"), row("/t", "b")]
    env.term_cwd = "/t"
    assert call(env, "checkpoint_list", path="  ")["project"] == "/t"


def test_missing_path_and_no_cwd_asks_for_path(env):
    Mgr.rows = [row("/r", "a")]
    assert "pass path" in call(env, "checkpoint_list")["error"]


def test_deepest_workdir_owns_path(env):
    Mgr.rows = [row("/r", "a"), row("/r/sub", "b"), row("/r/sub", "c")]
    out = call(env, "checkpoint_list", path="/r/sub/a.py")
    assert out["project"] == "/r/sub"
    assert [s["short_hash"] for s in out["snapshots"]] == ["b", "c"]


def test_deepest_wins_regardless_of_row_order(env):
    Mgr.rows = [row("/r/sub", "b"), row("/r", "a")]
    assert call(env, "checkpoint_list", path="/r/sub/a.py")["project"] == "/r/sub"


def test_exact_path_is_the_workdir_and_trailing_slash_ignored(env):
    Mgr.rows = [row("/r", "a")]
    assert call(env, "checkpoint_list", path="/r")["project"] == "/r"
    assert call(env, "checkpoint_list", path="/r/")["project"] == "/r"


def test_prefix_without_slash_is_not_owner(env):
    Mgr.rows = [row("/r2", "a")]
    assert call(env, "checkpoint_list", path="/r20/x") == {"error": "No snapshots for /r20/x."}


def test_no_owner_reports_path(env):
    Mgr.rows = [row("/other", "a")]
    assert call(env, "checkpoint_list", path="/r/x") == {"error": "No snapshots for /r/x."}


def test_list_numbers_in_order_and_exposes_only_whitelisted_fields(env):
    Mgr.rows = [row("/r", "a"), row("/x", "z"), row("/r", "b")]
    out = call(env, "checkpoint_list", path="/r")
    assert out["snapshots"] == [
        {
            "n": 1,
            "short_hash": "a",
            "timestamp": "ta",
            "reason": "ra",
            "files_changed": 1,
            "insertions": 2,
            "deletions": 3,
        },
        {
            "n": 2,
            "short_hash": "b",
            "timestamp": "tb",
            "reason": "rb",
            "files_changed": 1,
            "insertions": 2,
            "deletions": 3,
        },
    ]


@pytest.mark.parametrize("fn", ["checkpoint_diff", "checkpoint_restore"])
def test_ref_out_of_range_returns_resolver_error_and_does_not_restore(env, fn):
    Mgr.rows = [row("/r", "a")]
    assert call(env, fn, ref="99", path="/r") == {"error": "No checkpoint #99"}
    assert Mgr.calls == []


def test_diff_resolves_number_and_merges_project(env):
    Mgr.rows = [row("/r", "a"), row("/r", "b")]
    assert call(env, "checkpoint_diff", ref="2", path="/r/f") == {
        "project": "/r",
        "diff": "/r@bbbbbbbb",
    }


def test_restore_is_safe_and_strict(env):
    Mgr.rows = [row("/r", "a"), row("/r", "b")]
    out = call(env, "checkpoint_restore", ref="1", path="/r/f")
    assert out == {"project": "/r", "restored": "aaaaaaaa"}
    assert Mgr.calls == [("/r", "aaaaaaaa", True, True)]


def test_restore_with_old_signature_refuses_and_never_restores(env):
    env.mgr = OldMgr
    Mgr.rows = [row("/r", "a")]
    err = call(env, "checkpoint_restore", ref="1", path="/r")["error"]
    assert "ask the user to run /rollback" in err
    assert Mgr.calls == []


def test_register_adds_three_tools_in_checkpoint_toolset(env):
    seen = []
    ctx = types.SimpleNamespace(register_tool=lambda **kw: seen.append(kw))
    env.plugin.register(ctx)
    assert [k["name"] for k in seen] == list(TOOLS)
    assert {k["toolset"] for k in seen} == {"checkpoint"}
    assert [k["handler"] for k in seen] == [getattr(env.plugin, n) for n in TOOLS]


@pytest.mark.parametrize("fn", ["checkpoint_diff", "checkpoint_restore"])
@pytest.mark.parametrize("ref", ["cccccccc", "dead", "zzzz"])
def test_hash_of_another_project_or_unknown_is_refused(env, fn, ref):
    Mgr.rows = [row("/r", "a"), row("/other", "c")]
    out = call(env, fn, ref=ref, path="/r")
    assert out == {
        "error": f"{ref} is not a snapshot of this project; use a number from checkpoint_list."
    }
    assert Mgr.calls == []


def test_short_hash_prefix_restores_the_full_hash(env):
    Mgr.rows = [row("/r", "a"), row("/r", "b")]
    assert call(env, "checkpoint_restore", ref="bbb", path="/r")["restored"] == "bbbbbbbb"
    assert Mgr.calls == [("/r", "bbbbbbbb", True, True)]


def test_path_is_normalized_so_dotdot_cannot_borrow_another_project(env):
    Mgr.rows = [row("/r", "a"), row("/r2", "b")]
    assert call(env, "checkpoint_list", path="/r/../r2/x")["project"] == "/r2"
    assert call(env, "checkpoint_list", path="/r/./sub/../f")["project"] == "/r"
