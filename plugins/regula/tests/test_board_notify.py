"""regula: board_notify (post_tool_call of kanban_create subscribes root cards to the `quadro` of the board). No real kanban or pod."""

import json
import logging

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)

BOARD = "vpn-hub"


@pytest.fixture
def bn(hooks, monkeypatch):
    """The module comes from the loaded plugin (hooks.board_notify); the kanban/session seams become doubles."""
    m = hooks.board_notify
    m.calls = []
    m.desc = f"VPN hub\nqb: sess-1"
    m.ended = set()

    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "qb")
    monkeypatch.setattr(m, "read_description", lambda board: m.desc)
    monkeypatch.setattr(m, "session_ended", lambda profile, sid: sid in m.ended)

    def create_session(profile, board):
        m.calls.append(("create_session", profile, board))
        return "sess-2"

    def write_description(board, text):
        m.calls.append(("write_description", board, text))
        m.desc = text

    def subscribe(**kw):
        m.calls.append(("subscribe", kw))

    monkeypatch.setattr(m, "create_session", create_session)
    monkeypatch.setattr(m, "write_description", write_description)
    monkeypatch.setattr(m, "subscribe", subscribe)
    monkeypatch.setattr(m, "spawn_detached", lambda *a: m.calls.append(("spawn_detached", *a)))
    m.hooks = hooks
    return m


def create(bn, *, args=None, result=None, status="ok", tool="kanban_create"):
    args = {"title": "t", "assignee": "dev", "board": BOARD} if args is None else args
    result = {"ok": True, "task_id": "t_1", "subscribed": False} if result is None else result
    bn.hooks.post_tool_call(
        tool_name=tool,
        args=args,
        task_id="t",
        status=status,
        session_id="s",
        result=result if isinstance(result, str) else json.dumps(result),
    )


def subs(bn):
    return [c for c in bn.calls if c[0] == "subscribe"]


def test_root_card_is_subscribed_to_the_board_quadro_with_default_profile_and_wake_mode(bn):
    create(bn)
    assert [c[1] for c in subs(bn)] == [
        {
            "board": BOARD,
            "task_id": "t_1",
            "session_id": "sess-1",
            "notifier_profile": "qb",
            "delivery_mode": "wake",
        }
    ]
    assert [c[0] for c in bn.calls] == [
        "subscribe"
    ]  # live session and description with `qb:`: nothing to recreate


def test_notifier_profile_comes_from_the_variable(bn, monkeypatch):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "outro")
    bn.desc = "VPN hub\noutro: sess-1"
    create(bn)
    assert (
        subs(bn)[0][1]["notifier_profile"] == "outro" and subs(bn)[0][1]["session_id"] == "sess-1"
    )


@pytest.mark.parametrize(
    "args,result,status",
    [
        ({"title": "t", "assignee": "dev", "board": BOARD, "parents": ["t_0"]}, None, "ok"),
        (None, {"ok": True, "task_id": "t_1", "subscribed": True}, "ok"),
        (None, {"ok": False, "error": "boom", "task_id": "t_1", "subscribed": False}, "ok"),
        (None, None, "error"),
    ],
    ids=["with-parents", "already-subscribed", "error-result", "error-status"],
)
def test_does_not_subscribe(bn, args, result, status):
    create(bn, args=args, result=result, status=status)
    assert bn.calls == []


def test_another_tool_does_not_subscribe(bn):
    create(bn, tool="kanban_comment")
    assert bn.calls == []


@pytest.mark.parametrize("parents", [None, [], ()], ids=["missing", "empty-list", "empty-tuple"])
def test_empty_parents_counts_as_root_card(bn, parents):
    create(bn, args={"title": "t", "assignee": "dev", "board": BOARD, "parents": parents})
    assert len(subs(bn)) == 1


@pytest.mark.parametrize(
    "desc,ended",
    [
        ("VPN hub\nqb: sess-1", {"sess-1"}),
        ("VPN hub", set()),
        ("", set()),
    ],
    ids=["closed-session", "description-without-quadro", "empty-description"],
)
def test_hook_without_live_session_only_fires_the_background_process(bn, desc, ended):
    bn.desc, bn.ended = desc, ended
    create(bn)
    assert bn.calls == [("spawn_detached", BOARD, "t_1", "qb")]


def test_hook_without_live_session_passes_the_variable_profile(bn, monkeypatch):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "outro")
    bn.desc = ""
    create(bn)
    assert bn.calls == [("spawn_detached", BOARD, "t_1", "outro")]


def test_background_closed_session_creates_new_rewrites_description_and_subscribes_it(bn):
    bn.ended.add("sess-1")
    bn._background(BOARD, "t_1", "qb")
    assert bn.calls[0] == ("create_session", "qb", BOARD)
    assert bn.calls[1] == ("write_description", BOARD, "VPN hub\nqb: sess-2")
    assert [c[1] for c in subs(bn)] == [
        {
            "board": BOARD,
            "task_id": "t_1",
            "session_id": "sess-2",
            "notifier_profile": "qb",
            "delivery_mode": "wake",
        }
    ]
    assert [c[0] for c in bn.calls] == ["create_session", "write_description", "subscribe"]


def test_background_description_without_quadro_appends_the_line(bn):
    bn.desc = "VPN hub"
    bn._background(BOARD, "t_1", "outro")
    assert bn.calls[0] == ("create_session", "outro", BOARD)
    assert bn.desc == "VPN hub\noutro: sess-2"  # the line carries the profile, not a fixed name
    assert [c[1]["session_id"] for c in subs(bn)] == ["sess-2"]


def test_background_empty_description_writes_only_the_line(bn):
    bn.desc = ""
    bn._background(BOARD, "t_1", "qb")
    assert bn.desc == "qb: sess-2"


def test_background_live_session_subscribes_without_creating(bn):
    bn._background(BOARD, "t_1", "qb")
    assert [c[0] for c in bn.calls] == ["subscribe"]
    assert subs(bn)[0][1]["session_id"] == "sess-1"


@pytest.mark.parametrize("broken_seam", ["subscribe", "spawn_detached", "read_description"])
def test_failure_goes_only_to_the_log_and_does_not_raise(bn, monkeypatch, caplog, broken_seam):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    if broken_seam == "spawn_detached":
        bn.desc = ""
    monkeypatch.setattr(bn, broken_seam, boom)
    caplog.set_level(logging.DEBUG)
    create(bn)  # must not raise
    assert any("kaboom" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("raw_value", ["", "   "])
def test_empty_variable_turns_the_hook_off(bn, monkeypatch, raw_value):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", raw_value)
    bn.desc = ""
    create(bn)
    assert bn.calls == []


def test_missing_variable_turns_the_hook_off_by_default(bn, monkeypatch):
    monkeypatch.delenv("REGULA_BOARD_NOTIFIER_PROFILE")
    bn.desc = ""
    create(bn)
    assert bn.calls == []


def test_profile_other_than_quadro_without_live_session_fires_with_the_profile(bn, monkeypatch):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "outro")
    bn.desc = "VPN hub\nqb: sess-1"  # another profile's line does not count
    create(bn)
    assert bn.calls == [("spawn_detached", BOARD, "t_1", "outro")]


class _Done:
    def __init__(self, stdout="", stderr=""):
        self.stdout, self.stderr = stdout, stderr


def test_create_session_runs_the_host_not_the_hermes_command(hooks, monkeypatch):
    import subprocess
    import sys

    seen = []
    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: seen.append(argv) or _Done(stderr="session_id: s1\n")
    )
    hooks.board_notify.create_session("qb", BOARD)
    assert seen[0][:3] == [sys.executable, "-m", "hermes_cli.main"]
    assert "hermes" not in seen[0]


def test_create_session_reads_session_id_from_stderr(hooks, monkeypatch):
    import subprocess

    monkeypatch.setattr(
        subprocess, "run", lambda argv, **kw: _Done(stdout="answer", stderr="session_id: s-err\n")
    )
    assert hooks.board_notify.create_session("qb", BOARD) == "s-err"


@pytest.fixture
def inproc(monkeypatch):
    """Fakes for hermes_cli.kanban_db_notify/kanban_db_connect + a failing subprocess: nothing leaves the process."""
    import contextlib
    import subprocess
    import sys
    import types

    seen = {"adds": [], "connects": [], "closed": 0, "spawned": []}
    conn = object()

    @contextlib.contextmanager
    def connect_closing(db_path=None, *, board=None):
        seen["connects"].append(board)
        try:
            yield conn
        finally:
            seen["closed"] += 1

    def add_notify_sub(c, **kw):
        assert c is conn  # the connection is the one from connect_closing
        seen["adds"].append(kw)

    pkg = sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli")
    for name, attrs in {
        "kanban_db_notify": {"add_notify_sub": add_notify_sub},
        "kanban_db_connect": {"connect_closing": connect_closing},
    }.items():
        mod = types.ModuleType(f"hermes_cli.{name}")
        vars(mod).update(attrs)
        monkeypatch.setitem(sys.modules, f"hermes_cli.{name}", mod)
        monkeypatch.setattr(pkg, name, mod, raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)

    def no_subprocess(*a, **k):
        seen["spawned"].append(
            a[:1]
        )  # the hook swallows exceptions: recording is what the test can see
        raise AssertionError(f"subprocess aberto no caminho do hook: {a[:1]}")

    for fn in ("run", "Popen", "check_output", "check_call", "call"):
        monkeypatch.setattr(subprocess, fn, no_subprocess)
    return seen


def test_subscribe_subscribes_directly_with_add_notify_sub_without_subprocess(hooks, inproc):
    hooks.board_notify.subscribe(
        board=BOARD,
        task_id="t_1",
        session_id="sess-1",
        notifier_profile="outro",
        delivery_mode="wake",
    )
    assert inproc["spawned"] == []
    assert inproc["connects"] == [BOARD]
    assert inproc["adds"] == [
        {
            "task_id": "t_1",
            "platform": "local",
            "chat_id": "sess-1",
            "notifier_profile": "outro",
            "delivery_mode": "wake",
        }
    ]
    assert inproc["closed"] == 1


def test_subscribe_propagates_add_notify_sub_failure_and_closes_the_connection(
    hooks, inproc, monkeypatch
):
    import sys

    def boom(c, **kw):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(sys.modules["hermes_cli.kanban_db_notify"], "add_notify_sub", boom)
    with pytest.raises(RuntimeError, match="kaboom"):
        hooks.board_notify.subscribe(
            board=BOARD,
            task_id="t_1",
            session_id="sess-1",
            notifier_profile="qb",
            delivery_mode="wake",
        )
    assert inproc["closed"] == 1


def test_hook_with_live_session_subscribes_in_process_without_opening_a_subprocess(
    hooks, inproc, monkeypatch
):
    m = hooks.board_notify  # real subscribe: only the description and the session are doubles
    monkeypatch.setattr(m, "read_description", lambda board: "VPN hub\nqb: sess-1")
    monkeypatch.setattr(m, "session_ended", lambda profile, sid: False)
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "qb")
    monkeypatch.setattr(
        m, "spawn_detached", lambda *a: pytest.fail("should not fire the background process")
    )
    m.on_tool_call(
        "kanban_create",
        {"title": "t", "assignee": "dev", "board": BOARD},
        "ok",
        json.dumps({"ok": True, "task_id": "t_1", "subscribed": False}),
    )
    assert inproc["spawned"] == []
    assert inproc["connects"] == [BOARD]
    assert inproc["adds"] == [
        {
            "task_id": "t_1",
            "platform": "local",
            "chat_id": "sess-1",
            "notifier_profile": "qb",
            "delivery_mode": "wake",
        }
    ]
