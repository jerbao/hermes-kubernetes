"""regula: board_notify (post_tool_call de kanban_create inscreve cards raiz no `quadro` do board). Sem kanban nem pod reais."""

import json
import logging

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)

BOARD = "vpn-hub"


@pytest.fixture
def bn(hooks, monkeypatch):
    """O módulo vem do plugin carregado (hooks.board_notify); as costuras de kanban/sessão viram doubles."""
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
    bn.hooks.post_tool_call(tool_name=tool, args=args, task_id="t", status=status, session_id="s",
                            result=result if isinstance(result, str) else json.dumps(result))


def subs(bn):
    return [c for c in bn.calls if c[0] == "subscribe"]


def test_card_raiz_e_inscrito_no_quadro_do_board_com_perfil_padrao_e_modo_wake(bn):
    create(bn)
    assert [c[1] for c in subs(bn)] == [
        {"board": BOARD, "task_id": "t_1", "session_id": "sess-1", "notifier_profile": "qb", "delivery_mode": "wake"}
    ]
    assert [c[0] for c in bn.calls] == ["subscribe"]  # sessão viva e descrição com `qb:`: nada a recriar


def test_perfil_do_notificador_vem_da_variavel(bn, monkeypatch):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "outro")
    bn.desc = "VPN hub\noutro: sess-1"
    create(bn)
    assert subs(bn)[0][1]["notifier_profile"] == "outro" and subs(bn)[0][1]["session_id"] == "sess-1"


@pytest.mark.parametrize("args,result,status", [
    ({"title": "t", "assignee": "dev", "board": BOARD, "parents": ["t_0"]}, None, "ok"),
    (None, {"ok": True, "task_id": "t_1", "subscribed": True}, "ok"),
    (None, {"ok": False, "error": "boom", "task_id": "t_1", "subscribed": False}, "ok"),
    (None, None, "error"),
], ids=["com-parents", "ja-inscrito", "result-de-erro", "status-de-erro"])
def test_nao_inscreve(bn, args, result, status):
    create(bn, args=args, result=result, status=status)
    assert bn.calls == []


def test_outra_ferramenta_nao_inscreve(bn):
    create(bn, tool="kanban_comment")
    assert bn.calls == []


@pytest.mark.parametrize("parents", [None, [], ()], ids=["ausente", "lista-vazia", "tupla-vazia"])
def test_parents_vazio_conta_como_card_raiz(bn, parents):
    create(bn, args={"title": "t", "assignee": "dev", "board": BOARD, "parents": parents})
    assert len(subs(bn)) == 1


@pytest.mark.parametrize("desc,ended", [
    ("VPN hub\nqb: sess-1", {"sess-1"}),
    ("VPN hub", set()),
    ("", set()),
], ids=["sessao-encerrada", "descricao-sem-quadro", "descricao-vazia"])
def test_hook_sem_sessao_viva_so_dispara_o_processo_em_segundo_plano(bn, desc, ended):
    bn.desc, bn.ended = desc, ended
    create(bn)
    assert bn.calls == [("spawn_detached", BOARD, "t_1", "qb")]


def test_hook_sem_sessao_viva_passa_o_perfil_da_variavel(bn, monkeypatch):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "outro")
    bn.desc = ""
    create(bn)
    assert bn.calls == [("spawn_detached", BOARD, "t_1", "outro")]


def test_background_sessao_encerrada_cria_nova_regrava_descricao_e_inscreve_nela(bn):
    bn.ended.add("sess-1")
    bn._background(BOARD, "t_1", "qb")
    assert bn.calls[0] == ("create_session", "qb", BOARD)
    assert bn.calls[1] == ("write_description", BOARD, "VPN hub\nqb: sess-2")
    assert [c[1] for c in subs(bn)] == [
        {"board": BOARD, "task_id": "t_1", "session_id": "sess-2", "notifier_profile": "qb", "delivery_mode": "wake"}
    ]
    assert [c[0] for c in bn.calls] == ["create_session", "write_description", "subscribe"]


def test_background_descricao_sem_quadro_acrescenta_a_linha(bn):
    bn.desc = "VPN hub"
    bn._background(BOARD, "t_1", "outro")
    assert bn.calls[0] == ("create_session", "outro", BOARD)
    assert bn.desc == "VPN hub\noutro: sess-2"  # a linha leva o perfil, não um nome fixo
    assert [c[1]["session_id"] for c in subs(bn)] == ["sess-2"]


def test_background_descricao_vazia_grava_so_a_linha(bn):
    bn.desc = ""
    bn._background(BOARD, "t_1", "qb")
    assert bn.desc == "qb: sess-2"


def test_background_sessao_viva_inscreve_sem_criar(bn):
    bn._background(BOARD, "t_1", "qb")
    assert [c[0] for c in bn.calls] == ["subscribe"]
    assert subs(bn)[0][1]["session_id"] == "sess-1"


@pytest.mark.parametrize("quebra", ["subscribe", "spawn_detached", "read_description"])
def test_falha_vai_so_para_o_log_e_nao_levanta(bn, monkeypatch, caplog, quebra):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    if quebra == "spawn_detached":
        bn.desc = ""
    monkeypatch.setattr(bn, quebra, boom)
    caplog.set_level(logging.DEBUG)
    create(bn)  # não pode levantar
    assert any("kaboom" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("valor", ["", "   "])
def test_variavel_vazia_desliga_o_hook(bn, monkeypatch, valor):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", valor)
    bn.desc = ""
    create(bn)
    assert bn.calls == []


def test_variavel_ausente_desliga_o_hook_por_padrao(bn, monkeypatch):
    monkeypatch.delenv("REGULA_BOARD_NOTIFIER_PROFILE")
    bn.desc = ""
    create(bn)
    assert bn.calls == []


def test_perfil_diferente_de_quadro_sem_sessao_viva_dispara_com_o_perfil(bn, monkeypatch):
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "outro")
    bn.desc = "VPN hub\nqb: sess-1"  # a linha de outro perfil não conta
    create(bn)
    assert bn.calls == [("spawn_detached", BOARD, "t_1", "outro")]


class _Done:
    def __init__(self, stdout="", stderr=""):
        self.stdout, self.stderr = stdout, stderr


def test_create_session_roda_o_host_e_nao_o_comando_hermes(hooks, monkeypatch):
    import subprocess
    import sys

    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append(argv) or _Done(stderr="session_id: s1\n"))
    hooks.board_notify.create_session("qb", BOARD)
    assert seen[0][:3] == [sys.executable, "-m", "hermes_cli.main"]
    assert "hermes" not in seen[0]


def test_create_session_le_o_session_id_do_stderr(hooks, monkeypatch):
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: _Done(stdout="resposta", stderr="session_id: s-err\n"))
    assert hooks.board_notify.create_session("qb", BOARD) == "s-err"


@pytest.fixture
def inproc(monkeypatch):
    """Fakes de hermes_cli.kanban_db_notify/kanban_db_connect + subprocess que falha: nada sai do processo."""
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
        assert c is conn  # a conexão é a de connect_closing
        seen["adds"].append(kw)

    pkg = sys.modules.get("hermes_cli") or types.ModuleType("hermes_cli")
    for name, attrs in {"kanban_db_notify": {"add_notify_sub": add_notify_sub},
                        "kanban_db_connect": {"connect_closing": connect_closing}}.items():
        mod = types.ModuleType(f"hermes_cli.{name}")
        vars(mod).update(attrs)
        monkeypatch.setitem(sys.modules, f"hermes_cli.{name}", mod)
        monkeypatch.setattr(pkg, name, mod, raising=False)
    monkeypatch.setitem(sys.modules, "hermes_cli", pkg)

    def no_subprocess(*a, **k):
        seen["spawned"].append(a[:1])  # o hook engole exceções: registrar é o que o teste enxerga
        raise AssertionError(f"subprocess aberto no caminho do hook: {a[:1]}")

    for fn in ("run", "Popen", "check_output", "check_call", "call"):
        monkeypatch.setattr(subprocess, fn, no_subprocess)
    return seen


def test_subscribe_inscreve_direto_com_add_notify_sub_sem_subprocesso(hooks, inproc):
    hooks.board_notify.subscribe(board=BOARD, task_id="t_1", session_id="sess-1",
                                 notifier_profile="outro", delivery_mode="wake")
    assert inproc["spawned"] == []
    assert inproc["connects"] == [BOARD]
    assert inproc["adds"] == [{"task_id": "t_1", "platform": "local", "chat_id": "sess-1",
                               "notifier_profile": "outro", "delivery_mode": "wake"}]
    assert inproc["closed"] == 1


def test_subscribe_propaga_falha_do_add_notify_sub_e_fecha_a_conexao(hooks, inproc, monkeypatch):
    import sys

    def boom(c, **kw):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(sys.modules["hermes_cli.kanban_db_notify"], "add_notify_sub", boom)
    with pytest.raises(RuntimeError, match="kaboom"):
        hooks.board_notify.subscribe(board=BOARD, task_id="t_1", session_id="sess-1",
                                     notifier_profile="qb", delivery_mode="wake")
    assert inproc["closed"] == 1


def test_hook_com_sessao_viva_inscreve_em_processo_sem_abrir_subprocesso(hooks, inproc, monkeypatch):
    m = hooks.board_notify  # subscribe real: só a descrição e a sessão são doubles
    monkeypatch.setattr(m, "read_description", lambda board: "VPN hub\nqb: sess-1")
    monkeypatch.setattr(m, "session_ended", lambda profile, sid: False)
    monkeypatch.setenv("REGULA_BOARD_NOTIFIER_PROFILE", "qb")
    monkeypatch.setattr(m, "spawn_detached", lambda *a: pytest.fail("não devia disparar o processo em segundo plano"))
    m.on_tool_call("kanban_create", {"title": "t", "assignee": "dev", "board": BOARD}, "ok",
                   json.dumps({"ok": True, "task_id": "t_1", "subscribed": False}))
    assert inproc["spawned"] == []
    assert inproc["connects"] == [BOARD]
    assert inproc["adds"] == [{"task_id": "t_1", "platform": "local", "chat_id": "sess-1",
                               "notifier_profile": "qb", "delivery_mode": "wake"}]
