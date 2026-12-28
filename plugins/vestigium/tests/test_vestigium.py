"""vestigium with Hermes core replaced by fakes in sys.modules (core is absent in CI)."""

import datetime
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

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


SSH_DOWN = (
    "The ssh host did not return its checkpoint list, so any checkpoints it holds are not shown. "
    "Retry in a moment."
)


class ListFailed(RuntimeError):
    """Stands in for tools.checkpoint_remote.ListFailed; test_contract.py pins the real one."""


class DownMgr(Mgr):
    def list_all_checkpoints(self):
        raise ListFailed(SSH_DOWN)

    def diff(self, workdir, commit):
        Mgr.calls.append((workdir, commit))
        return super().diff(workdir, commit)


def resolve_checkpoint_ref(rows, ref):
    # same rules as agent/checkpoints/refs.py; test_contract.py pins the real signature
    ref = (ref or "").strip()
    if ref.isdigit() and not ref.startswith("0") and int(ref) <= len(rows):
        return rows[int(ref) - 1]["hash"]
    if ref.isdigit() and len(ref) < 4:
        raise ValueError(f"Invalid checkpoint number. Use 1-{len(rows)}.")
    return ref


TOOLS = ("checkpoint_list", "checkpoint_diff", "checkpoint_restore")
DIFF_RESTORE = ("checkpoint_diff", "checkpoint_restore")


class Fakes(unittest.TestCase):
    """Hermes core replaced by fakes in sys.modules; no test of its own."""

    def load(self):
        # the file alone, without its package: the tool handlers need no relative import
        spec = importlib.util.spec_from_file_location("vestigium_under_test", PLUGIN)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def setUp(self):
        self.cfg, self.mgr, self.cwd, self.term_cwd = {"enabled": True}, Mgr, "", ""
        Mgr.rows, Mgr.unsupported, Mgr.calls = [], "", []

        def mod(name, **attrs):
            m = types.ModuleType(name)
            m.__dict__.update(attrs)
            return name, m

        fakes = dict(
            [
                mod("hermes_cli"),
                mod("hermes_cli.config", load_config=lambda: {"checkpoints": self.cfg}),
                mod("tools"),
                mod("tools.checkpoint_manager", CheckpointManager=lambda **kw: self.mgr(**kw)),
                mod(
                    "tools.checkpoint_remote",
                    ListFailed=ListFailed,
                    is_remote_backend=lambda: True,
                    remote_env=lambda task_id: types.SimpleNamespace(cwd=self.cwd),
                ),
                mod("tools.terminal_scope", terminal_env=lambda key, default="": self.term_cwd),
                mod("agent"),
                mod("agent.checkpoints"),
                mod("agent.checkpoints.refs", resolve_checkpoint_ref=resolve_checkpoint_ref),
            ]
        )
        patcher = mock.patch.dict(sys.modules, fakes)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.plugin = self.load()

    def call(self, fn, **args):
        return json.loads(getattr(self.plugin, fn)(args, "tid"))


class VestigiumTest(Fakes):
    def test_off_or_absent_config_returns_error(self):
        for fn in TOOLS:
            for cfg in ({}, {"enabled": False}, False, None):
                with self.subTest(fn=fn, cfg=cfg):
                    self.cfg = cfg
                    err = self.call(fn, ref="1", path="/r")["error"]
                    self.assertTrue(err.startswith("Checkpoints are off"))

    def test_bool_true_config_is_accepted(self):
        self.cfg = True
        Mgr.rows = [row("/r", "a")]
        for fn in TOOLS:
            with self.subTest(fn=fn):
                self.assertNotIn("error", self.call(fn, ref="1", path="/r"))

    def test_unsupported_backend_reason_is_returned(self):
        Mgr.unsupported = "backend X unsupported"
        Mgr.rows = [row("/r", "a")]
        for fn in TOOLS:
            with self.subTest(fn=fn):
                self.assertEqual(
                    self.call(fn, ref="1", path="/r"), {"error": "backend X unsupported"}
                )

    def test_failed_checkpoint_listing_is_the_only_error_and_nothing_runs(self):
        self.mgr = DownMgr
        Mgr.rows = [row("/r", "a")]
        for fn in TOOLS:
            with self.subTest(fn=fn):
                self.assertEqual(self.call(fn, ref="1", path="/r"), {"error": SSH_DOWN})
                self.assertEqual(Mgr.calls, [])

    def test_missing_path_uses_remote_env_cwd_before_terminal_cwd(self):
        Mgr.rows = [row("/r", "a"), row("/t", "b")]
        self.cwd, self.term_cwd = "/r", "/t"
        self.assertEqual(self.call("checkpoint_list")["project"], "/r")

    def test_missing_path_falls_back_to_terminal_cwd(self):
        Mgr.rows = [row("/r", "a"), row("/t", "b")]
        self.term_cwd = "/t"
        self.assertEqual(self.call("checkpoint_list", path="  ")["project"], "/t")

    def test_missing_path_and_no_cwd_asks_for_path(self):
        Mgr.rows = [row("/r", "a")]
        self.assertIn("pass path", self.call("checkpoint_list")["error"])

    def test_deepest_workdir_owns_path(self):
        Mgr.rows = [row("/r", "a"), row("/r/sub", "b"), row("/r/sub", "c")]
        out = self.call("checkpoint_list", path="/r/sub/a.py")
        self.assertEqual(out["project"], "/r/sub")
        self.assertEqual([s["short_hash"] for s in out["snapshots"]], ["b", "c"])

    def test_deepest_wins_regardless_of_row_order(self):
        Mgr.rows = [row("/r/sub", "b"), row("/r", "a")]
        self.assertEqual(self.call("checkpoint_list", path="/r/sub/a.py")["project"], "/r/sub")

    def test_exact_path_is_the_workdir_and_trailing_slash_ignored(self):
        Mgr.rows = [row("/r", "a")]
        self.assertEqual(self.call("checkpoint_list", path="/r")["project"], "/r")
        self.assertEqual(self.call("checkpoint_list", path="/r/")["project"], "/r")

    def test_prefix_without_slash_is_not_owner(self):
        Mgr.rows = [row("/r2", "a")]
        self.assertEqual(
            self.call("checkpoint_list", path="/r20/x"), {"error": "No snapshots for /r20/x."}
        )

    def test_no_owner_reports_path(self):
        Mgr.rows = [row("/other", "a")]
        self.assertEqual(
            self.call("checkpoint_list", path="/r/x"), {"error": "No snapshots for /r/x."}
        )

    def test_list_numbers_in_order_and_exposes_only_whitelisted_fields(self):
        Mgr.rows = [row("/r", "a"), row("/x", "z"), row("/r", "b")]
        out = self.call("checkpoint_list", path="/r")
        self.assertEqual(
            out["snapshots"],
            [
                {
                    "n": n,
                    "short_hash": h,
                    "timestamp": "t" + h,
                    "reason": "r" + h,
                    "files_changed": 1,
                    "insertions": 2,
                    "deletions": 3,
                }
                for n, h in ((1, "a"), (2, "b"))
            ],
        )

    def test_ref_out_of_range_returns_resolver_error_and_does_not_restore(self):
        Mgr.rows = [row("/r", "a")]
        for fn in DIFF_RESTORE:
            with self.subTest(fn=fn):
                self.assertEqual(
                    self.call(fn, ref="99", path="/r"),
                    {"error": "Invalid checkpoint number. Use 1-1."},
                )
                self.assertEqual(Mgr.calls, [])

    def test_diff_resolves_number_and_merges_project(self):
        Mgr.rows = [row("/r", "a"), row("/r", "b")]
        self.assertEqual(
            self.call("checkpoint_diff", ref="2", path="/r/f"),
            {"project": "/r", "diff": "/r@bbbbbbbb"},
        )

    def test_restore_is_safe_and_strict(self):
        Mgr.rows = [row("/r", "a"), row("/r", "b")]
        out = self.call("checkpoint_restore", ref="1", path="/r/f")
        self.assertEqual(out, {"project": "/r", "restored": "aaaaaaaa"})
        self.assertEqual(Mgr.calls, [("/r", "aaaaaaaa", True, True)])

    def test_restore_with_old_signature_refuses_and_never_restores(self):
        self.mgr = OldMgr
        Mgr.rows = [row("/r", "a")]
        err = self.call("checkpoint_restore", ref="1", path="/r")["error"]
        self.assertIn("ask the user to run /rollback", err)
        self.assertEqual(Mgr.calls, [])

    def test_register_adds_three_tools_in_checkpoint_toolset(self):
        seen = []
        hooks = []
        ctx = types.SimpleNamespace(
            register_tool=lambda **kw: seen.append(kw),
            register_hook=lambda name, fn: hooks.append((name, fn)),
        )
        self.plugin.register(ctx)
        self.assertEqual([k["name"] for k in seen], list(TOOLS))
        self.assertEqual({k["toolset"] for k in seen}, {"checkpoint"})
        self.assertEqual([k["handler"] for k in seen], [getattr(self.plugin, n) for n in TOOLS])
        self.assertEqual(hooks, [("post_tool_call", self.plugin.post_tool_call)])

    def test_hash_of_another_project_or_unknown_is_refused(self):
        Mgr.rows = [row("/r", "a"), row("/other", "c")]
        for fn in DIFF_RESTORE:
            for ref in ("cccccccc", "dead", "zzzz"):
                with self.subTest(fn=fn, ref=ref):
                    self.assertEqual(
                        self.call(fn, ref=ref, path="/r"),
                        {
                            "error": f"{ref} is not a snapshot of this project; "
                            "use a number from checkpoint_list."
                        },
                    )
                    self.assertEqual(Mgr.calls, [])

    def test_short_hash_prefix_restores_the_full_hash(self):
        Mgr.rows = [row("/r", "a"), row("/r", "b")]
        self.assertEqual(
            self.call("checkpoint_restore", ref="bbb", path="/r")["restored"], "bbbbbbbb"
        )
        self.assertEqual(Mgr.calls, [("/r", "bbbbbbbb", True, True)])

    def test_path_is_normalized_so_dotdot_cannot_borrow_another_project(self):
        Mgr.rows = [row("/r", "a"), row("/r2", "b")]
        self.assertEqual(self.call("checkpoint_list", path="/r/../r2/x")["project"], "/r2")
        self.assertEqual(self.call("checkpoint_list", path="/r/./sub/../f")["project"], "/r")


class AuditTest(Fakes):
    """A tool error of vestigium's own tools leaves one line in the shared refusal log.

    Hermes derives ``status="error"`` from a ``{"error": …}`` result (tools/calls.py); the real
    handler produces the result here, and the hook gets the status that derivation gives it.
    """

    def load(self):
        # the way Hermes loads a plugin: a package, so `from .fundamentum import audit` resolves
        spec = importlib.util.spec_from_file_location(
            "vestigium_pkg", PLUGIN, submodule_search_locations=[str(PLUGIN.parent)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(module)
        return module

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.root / "home")})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.audit = importlib.import_module("vestigium_pkg.fundamentum.audit")

    def lines(self):
        return list(self.audit.read(datetime.date.min, datetime.date.max))

    def post(self, tool, result, status=None, call="c1", session="s1"):
        if status is None:
            status = "error" if json.loads(result).get("error") else "ok"
        return self.plugin.post_tool_call(
            tool_name=tool, status=status, session_id=session, tool_call_id=call
        )

    def test_a_restore_refusal_of_the_real_handler_gives_one_line(self):
        Mgr.rows = [row("/r", "a")]
        result = getattr(self.plugin, "checkpoint_restore")({"ref": "dead", "path": "/r"}, "tid")
        self.assertIsNone(self.post("checkpoint_restore", result))
        (line,) = self.lines()
        self.assertEqual(
            (line["plugin"], line["ev"], line["tool"], line["reason"], line["mode"]),
            ("vestigium", "error", "checkpoint_restore", "tool_error", "on"),
        )
        self.assertEqual((line["s"], line["call"], line["detail"]), ("s1", "c1", ""))
        self.assertNotIn("dead", json.dumps(line))

    def test_a_successful_restore_writes_nothing(self):
        Mgr.rows = [row("/r", "a")]
        result = getattr(self.plugin, "checkpoint_restore")({"ref": "1", "path": "/r"}, "tid")
        self.assertNotIn("error", json.loads(result))
        self.post("checkpoint_restore", result)
        self.assertEqual(self.lines(), [])

    def test_every_registered_tool_is_covered(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.post(tool, json.dumps({"error": "boom"}))
        self.assertEqual([x["tool"] for x in self.lines()], list(TOOLS))

    def test_an_error_of_another_tool_writes_nothing(self):
        for tool in (
            "terminal",
            "checkpoint",
            "checkpoint_foo",
            "Checkpoint_list",
            "mcp__vestigium__checkpoint_list",
        ):
            with self.subTest(tool=tool):
                self.post(tool, json.dumps({"error": "boom"}))
        self.assertEqual(self.lines(), [])

    def test_a_blocked_call_is_not_recorded_again(self):
        self.post("checkpoint_list", json.dumps({"error": "boom"}), status="blocked")
        self.assertEqual(self.lines(), [])

    def test_the_error_text_never_reaches_the_line(self):
        self.post(
            "checkpoint_diff", json.dumps({"error": "no snapshot for /home/nyra/segredo TOKEN"})
        )
        raw = "".join(p.read_text() for p in (self.root / "audit").glob("*.jsonl"))
        self.assertNotIn("TOKEN", raw)
        self.assertNotIn("segredo", raw)

    def test_the_manifest_offers_the_hook(self):
        text = (PLUGIN.parent / "plugin.yaml").read_text()
        self.assertIn("provides_hooks:", text)
        self.assertIn("- post_tool_call", text)
