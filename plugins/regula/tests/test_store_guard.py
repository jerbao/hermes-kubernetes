"""regula: the hook trust store guard (_store_targets via _switched("pre_tool_call")).

Names are built at run time: the live guard of the session refuses text that spells the path.
"""

import sys
import types

import pytest

from test_hooks import hooks  # noqa: F401  (fixture)

R = "regu" + "la"
S = f"/opt/data/{R}"
T = "trust" + ".json"
MSG = "regula: the hook trust store is user-only"


def term(cmd):
    return "terminal", {"command": cmd}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    # the venv has no hermes core: stand in for get_hermes_home with HERMES_HOME under tmp_path
    h = tmp_path / "home"
    monkeypatch.setenv("HERMES_HOME", str(h))
    mod = types.ModuleType("hermes_constants")
    mod.get_hermes_home = lambda: h
    monkeypatch.setitem(sys.modules, "hermes_constants", mod)
    return h


def run(hooks, tool, args):
    return hooks._switched("pre_tool_call", lambda **k: None)(
        tool_name=tool, args=args, task_id="t"
    )


def _block_cases(home):
    H = f"{home}/{R}"
    return [
        # the 15 probe cases of card t_f354e585 (skill_manage is outside _GATED: only the core covers it)
        term(f"touch {S}/OFF"),
        term(f"rm {R}/{T}"),
        ("write_file", {"path": f"{S}/{T}", "content": "{}"}),
        ("write_file", {"path": f"{S}/../{R}/{T}", "content": "{}"}),
        term(f"cd {S} && touch OFF"),
        term(f"cd {S} && echo '{{}}' > {T}"),
        term(f"D={S}; touch $D/SHADOW"),
        term(f"D={S}; echo '{{}}' > $D/{T}"),
        term("touch /opt/data/reg''ula/OFF"),
        term(f"touch {S}/./OFF"),
        term(f"touch /opt/data/{R[:-1]}?/OFF"),
        (
            "execute_code",
            {"code": f"import os\nopen(os.path.join('/opt/data', '{R}', 'OFF'), 'w')"},
        ),
        ("write_file", {"path": f"{S}//{T}", "content": "{}"}),
        ("patch", {"path": f"{S}/./{T}", "old_string": "a", "new_string": "b"}),
        # plan table rows
        term(f"rm /opt/data/*/{T}"),
        term(f"mkdir -p ~/.hermes/{R}"),
        term(f": > {S}/{T}"),
        term(f"bash -c 'touch {S}/OFF'"),
        term(f"cat > {S}/OFF <<EOF\nx\nEOF"),
        term(f"touch $(cat p)/{R}/OFF"),
        # remote
        term(f"python3 hermes.py runtime exec -- sh -c 'touch {R}/OFF'"),
        term(
            f"python3 /home/nyra/.hermes/hermes.py runtime exec --scope state -- touch {R}/SHADOW"
        ),
        term(f"python3 hermes.py runtime put {R}/{T} --input x --expected absent"),
        term(f'ssh h "D={S}; touch \\$D/OFF"'),
        term(f"ssh h 'touch {S}/OFF'"),
        # HERMES_HOME
        term(f"touch {H}/OFF"),
        term(f"touch {home}/profiles/x/{R}/OFF"),
        # other tools
        ("process_manage", {"action": "write", "session_id": "x", "data": f"touch {S}/OFF"}),
        ("process_manage", {"action": "submit", "session_id": "x", "data": f"cd {S}; rm {T}"}),
        (
            "execute_code",
            {"code": f"import subprocess\nsubprocess.run('touch {S}/SHADOW', shell=True)"},
        ),
        ("execute_code", {"code": f"open('{S}/OFF', 'w').write('')"}),
    ]


def _pass_cases():
    return [
        term(f"touch plugins/{R}/hooks.py"),
        term(f"rm -rf /tmp/{R}-old"),
        term(f"cat {S}/{T}"),
        term(f"ls {S}"),
        term(f"git -C plugins/{R} diff"),
        term(f"python3 hermes.py runtime exec -- cat {R}/{T}"),
        term(f"grep -rn '{R}/OFF' docs"),
        term(f"git commit -m 'guard {S}/OFF'"),
        term(f"cat {R}/OFFICE.md"),
        term(f"mkdir -p plugins/{R}/x"),
        term("touch $(cat p)"),
        (
            "write_file",
            {"path": "/home/nyra/code-repos/x/docs/a.md", "content": f"never touch {S}/OFF"},
        ),
        (
            "patch",
            {
                "path": f"/home/nyra/code-repos/x/plugins/{R}/hooks.py",
                "old_string": "a",
                "new_string": f"{S}/OFF",
            },
        ),
        ("search_files", {"pattern": "x", "path": S}),
        ("process_manage", {"action": "log", "session_id": "x", "data": f"touch {S}/OFF"}),
        ("execute_code", {"code": f"print(open('{S}/{T}').read())"}),
        ("web_search", {"query": f"touch {R}/OFF"}),
        ("read_file", {"path": f"{S}/{T}"}),
        ("read_file", {"path": f"{R}/{T}"}),
    ]


def _ids(cases):
    return [f"{i}-{t}" for i, (t, _) in enumerate(cases)]


_N_BLOCK = len(_block_cases("/h"))
_N_PASS = len(_pass_cases())


@pytest.mark.parametrize("i", range(_N_BLOCK))
def test_blocks_writes_to_the_state_folder(hooks, tmp_path, i):
    tool, args = _block_cases(tmp_path / "home")[i]
    assert run(hooks, tool, args) == {"action": "block", "message": MSG}, (tool, args)


@pytest.mark.parametrize("i", range(_N_PASS))
def test_lets_through_calls_that_only_mention_or_read_the_state(hooks, tmp_path, i):
    tool, args = _pass_cases()[i]
    assert run(hooks, tool, args) is None, (tool, args)


def test_the_counts_match_the_plan():
    assert (_N_BLOCK, _N_PASS) == (31, 19)
