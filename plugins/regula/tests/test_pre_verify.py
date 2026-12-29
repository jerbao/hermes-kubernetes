"""regula: pre_verify (a reply that names a pending item without a ledger line) and the hook registration."""

import pytest

import gate
from test_hooks import hooks  # noqa: F401  (fixture)

TERMS = {
    "pendência": "Resta uma pendência de calibração.",
    "fica para": "Isso fica para depois.",
    "não verificado": "O caminho de erro não verificado.",
    "risco": "Há um risco de regressão.",
    "ressalva": "Com uma ressalva sobre o timeout.",
    "shortcut": "Usei um shortcut no parser.",
}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    # the OFF/SHADOW switch lives in $HERMES_HOME/regula; without it the hook could return None
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))


def verify(hooks, final_response, changed_paths=(), attempt=0):
    return hooks.pre_verify(
        session_id="s1",
        platform="cli",
        model="m",
        coding=True,
        attempt=attempt,
        final_response=final_response,
        changed_paths=changed_paths,
    )


@pytest.mark.parametrize("term,reply", TERMS.items())
def test_reply_with_pending_term_and_no_ledger_continues_naming_the_term(hooks, term, reply):
    got = verify(hooks, reply, ["src/x.py"])
    assert got and got["action"] == "continue" and term in got["message"]
    assert got["replaces_reply"] is True


def test_next_attempt_does_not_insist(hooks):
    assert verify(hooks, "Resta uma pendência.", ["src/x.py"], attempt=1) is None


def test_ledger_in_changed_paths_allows(hooks):
    assert verify(hooks, "Resta uma pendência.", ["/repo/.nyra/PENDENCIAS.md"]) is None


@pytest.mark.parametrize("d", [".claude", ".agents", ".gemini", ".codex", ".cursor", ".nyra"])
def test_ledger_in_each_agent_dir_allows(hooks, d):
    assert verify(hooks, "Resta uma pendência.", [f"/repo/{d}/PENDENCIAS.md"]) is None


@pytest.mark.parametrize(
    "p",
    [
        "/repo/PENDENCIAS.md",
        "PENDENCIAS.md",
        "/repo/sub/PENDENCIAS.md",
        "/repo/.outro/PENDENCIAS.md",
    ],
)
def test_ledger_outside_agent_dir_does_not_count(hooks, p):
    got = verify(hooks, "Resta uma pendência.", [p])
    assert got and got["action"] == "continue"


def test_message_uses_single_ledger_format(hooks):
    got = verify(hooks, "Resta uma pendência.", ["src/x.py"])
    assert gate.LEDGER_LINE in got["message"]


def test_message_ends_asking_for_the_whole_reply_again(hooks):
    got = verify(hooks, "Resta uma pendência.", ["src/x.py"])
    assert got["message"].endswith(hooks.REWRITE_WHOLE_REPLY)


@pytest.mark.parametrize("p", ["/repo/docs/pending.md", "/repo/.nyra/pending.md"])
def test_pending_md_in_docs_or_own_dir_counts_as_ledger(hooks, p):
    assert verify(hooks, "Resta uma pendência.", [p]) is None


def test_memory_in_changed_paths_allows(hooks):
    assert verify(hooks, "Resta uma pendência.", ["docs/MEMORIA.md"]) is None


def test_ledger_backup_and_code_do_not_count_as_ledger(hooks):
    got = verify(hooks, "Resta uma pendência.", ["src/x.py", "a/PENDENCIAS.md.bak"])
    assert got and got["action"] == "continue" and "pendência" in got["message"]


def test_reply_without_pending_term_allows(hooks):
    assert verify(hooks, "Adds sandbox up/run/down.", ["src/x.py"]) is None


def test_register_binds_pre_verify_and_no_name_twice(hooks):
    bindings = []
    ctx = type("C", (), {"register_hook": lambda self, n, f: bindings.append((n, f))})()
    hooks.register(ctx)
    names = [n for n, _ in bindings]
    assert "pre_verify" in names and len(names) == len(set(names)) == 7
    assert dict(bindings)["pre_verify"] is hooks.pre_verify


def test_switch_loop_wraps_pre_verify_once(hooks, monkeypatch):
    calls = []
    monkeypatch.setattr(hooks, "mode", lambda: (calls.append(1), "on")[1])
    got = verify(hooks, "Resta uma pendência.", ["src/x.py"])
    assert got and got["action"] == "continue" and len(calls) == 1
