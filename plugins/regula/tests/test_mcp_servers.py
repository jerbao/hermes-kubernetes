"""regula: mcp_servers.py (.mcp.json servers with consent), mcp__ permission rules and the id format. Fake registration API."""

import hashlib
import json
import logging
import re
import threading
import types

import pytest

import hooks as H
import mcp_servers as M
from test_gate import Fake, pre, setup
from test_hooks import hooks as pkg, make_repo  # noqa: F401  (fixture)
from test_permissions import rules
from test_project_hooks import pre_hook, wired  # noqa: F401

SECRET = "SUPERSECRETVALUE"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("POD_SECRET", "PODSECRET123")
    saved = dict(M.API)
    for reg in (H._KNOWN, M._DONE, M._FAILED, M._NOTES):
        reg.clear()
    M._PENDING.clear()
    M._THREADS.clear()
    api = types.SimpleNamespace(calls=[], down=[], taken=set(), reject=False, tools=1)

    def register(defs):
        api.calls.append(defs)
        api.taken.update(defs)
        return [f"mcp__{k}__t" for k in defs]

    M.API.update(
        register=register,
        filter=lambda d: {} if api.reject else d,
        taken=lambda s: s in api.taken,
        count=lambda s: api.tools,
        shutdown=lambda s: (api.down.append(s), api.taken.discard(s)),
    )
    yield api
    for t in M._THREADS:
        t.join(5)
    M.API.clear()
    M.API.update(saved)


def found(servers, root="/repo"):
    return types.SimpleNamespace(
        root=root, agent_dir=None, files={".mcp.json": json.dumps({"mcpServers": servers})}
    )


def go(f):
    notes = M.sync(f)
    [t.join(5) for t in list(M._THREADS)]
    return notes + M.sync(f)


def one(f):
    return M.items(f)[0]


def srv(**kw):
    return {"s": {"command": "node", "args": ["a.js"], "env": {"KEY": "envvalue"}, **kw}}


# ---- consent ----


def test_unauthorized_is_never_registered_and_appears_in_the_listing(env):
    f = found({"s": {"command": "node", "args": ["a.js", "b"], "env": {"KEY": "v", "A": "w"}}})
    assert M.sync(f) == [] and [t.join(5) for t in M._THREADS] == [] and env.calls == []
    (line,) = M.listing(f)
    it = one(f)
    assert (
        line.startswith("untrusted, not registered:") and it["id"] in line and "server='s'" in line
    )
    assert "type='stdio'" in line and "command='node'" in line and "args=['a.js', 'b']" in line
    assert (
        "env_keys=['A', 'KEY']" in line
        and f"/regula trust {it['id']}" in line
        and "root=/repo" in line
    )


def test_trust_registers_with_cwd_at_the_root_and_proj_name(env):
    f = found(srv(), root="/some/repo")
    it = one(f)
    assert H.command(f"trust {it['id']}").startswith(f"trusted {it['id']}")
    (note,) = go(f)
    assert "registered (1 tools" in note and "cwd='/some/repo'" in note
    assert env.calls == [
        {
            "proj_s": {
                "command": "node",
                "args": ["a.js"],
                "env": {"KEY": "envvalue"},
                "cwd": "/some/repo",
            }
        }
    ]
    assert go(f) == [] and len(env.calls) == 1 and M.listing(f) == []


@pytest.mark.parametrize(
    "edit",
    [
        {"args": ["b.js"]},
        {"env": {"KEY": "outro"}},
        {"command": "deno"},
    ],
)
def test_changing_args_env_value_or_command_invalidates(env, edit):
    f = found(srv())
    H.trust(one(f)["id"])
    g = found(srv(**edit))
    assert one(g)["id"] != one(f)["id"] and M.sync(g) == [] and "untrusted" in M.listing(g)[0]
    assert [t.join(5) for t in M._THREADS] == [] and env.calls == []


@pytest.mark.parametrize("edit", [{"url": "https://x.test/other"}, {"headers": {"A": "2"}}])
def test_changing_url_or_headers_invalidates(env, edit):
    base = {"r": {"type": "http", "url": "https://x.test/s", "headers": {"A": "1"}}}
    f = found(base)
    H.trust(one(f)["id"])
    g = found({"r": {**base["r"], **edit}})
    assert one(g)["id"] != one(f)["id"] and "untrusted" in M.listing(g)[0]
    assert M.sync(g) == [] and env.calls == []


def test_http_registers_expanded_url_and_headers_without_cwd(env):
    f = found(
        {"r": {"type": "sse", "url": "https://x.test/s", "headers": {"A": "${CLAUDE_PROJECT_DIR}"}}}
    )
    H.trust(one(f)["id"])
    go(f)
    assert env.calls == [
        {"proj_r": {"url": "https://x.test/s", "headers": {"A": "/repo"}, "transport": "sse"}}
    ]


# ---- secrets ----


def leak_cases():
    return {
        "nested": {"command": "x", "args": ["${q:b ${KEY}"], "env": {"KEY": SECRET}},
        "default": {"command": "x", "args": ["${MISSING:-${KEY}}"], "env": {"KEY": SECRET}},
        "url": {
            "type": "http",
            "url": f"https://u:{SECRET}@h.test/p?t={SECRET}#{SECRET}",
            "headers": {"A": SECRET},
        },
        "hdr": {"type": "http", "url": "https://h.test", "headers": {"A": "${${B}", "B": SECRET}},
        "envref": {"command": "x", "args": ["${A}"], "env": {"A": "${${B}", "B": SECRET}},
        "pod": {"command": "x", "args": ["${POD_SECRET}"], "env": {"K": SECRET}},
    }


def test_env_value_never_appears_in_listing_context_response_or_log(env, caplog):
    caplog.set_level(logging.DEBUG)
    f = found(leak_cases())
    text = "\n".join(M.listing(f) + [i["text"] for i in M.items(f)] + [H.command("list")])
    for it in M.items(f):
        text += (
            H.command(f"trust {it['id']}")
            + H.command(f"revoke {it['id']}")
            + H.section(f, [], True, 10**6)
        )
    text += "\n".join(go(f)) + H.section(f, M.listing(f), True, 10**6)
    assert SECRET not in text and "PODSECRET123" not in text
    assert SECRET not in caplog.text and "PODSECRET123" not in caplog.text


def test_env_value_only_goes_to_register_never_to_visible_text(env, caplog):
    f = found({"a": {"command": "x", "args": ["${KEY}"], "env": {"KEY": SECRET}}})
    H.trust(one(f)["id"])
    notes = go(f)
    assert (
        env.calls[0]["proj_a"]["args"] == [SECRET] and SECRET not in "\n".join(notes) + caplog.text
    )


def test_pod_variable_is_never_expanded(env):
    f = found(
        {"a": {"command": "x", "args": ["${POD_SECRET}", "${CLAUDE_PROJECT_DIR}", "${NOPE:-d}"]}}
    )
    it = one(f)
    assert not it["supported"] and "unexpandable ${POD_SECRET}" in " ".join(it["odd"])
    assert H.command(f"trust {it['id']}").startswith("hook ") and go(f) == [] and env.calls == []
    assert "PODSECRET123" not in json.dumps(env.calls)


def test_empty_default_and_variables_from_own_env_expand(env):
    f = found(
        {
            "b": {
                "command": "x",
                "args": ["${CLAUDE_PROJECT_DIR}/s", "${NOPE:-d}", "${E}"],
                "env": {"P": "${CLAUDE_PROJECT_DIR}", "E": "e"},
            }
        }
    )
    H.trust(one(f)["id"])
    go(f)
    got = env.calls[0]["proj_b"]
    assert got["args"] == ["/repo/s", "d", "e"] and got["env"] == {"P": "/repo", "E": "e"}


@pytest.mark.parametrize("arg,why", [("${q:b ${KEY}", "malformed"), ("${A}", "expands to")])
def test_malformed_reference_or_one_expanding_to_a_reference_is_unsupported(env, arg, why):
    d = {"a": {"command": "x", "args": [arg], "env": {"A": "${${B}", "B": "v", "KEY": "k"}}}
    it = one(found(d))
    assert not it["supported"] and why in " ".join(it["odd"])


def test_literal_token_in_args_is_shown_accepted_behavior(env):
    f = found({"a": {"command": "x", "args": ["--token=LITERALTOKEN"]}})
    assert "--token=LITERALTOKEN" in M.listing(f)[0]


def test_url_in_listing_shows_scheme_host_path_without_user_query_or_fragment(env):
    f = found({"r": {"type": "http", "url": "https://user:pw@h.test:8/p/q?token=TOK#frag"}})
    line = M.listing(f)[0]
    assert "url='https://h.test:8/p/q?…'" in line
    assert not any(x in line for x in ("user", "pw", "TOK", "frag"))
    assert (
        "url='https://h.test/p'"
        in M.listing(found({"r": {"type": "http", "url": "https://h.test/p"}}))[0]
    )


def test_unreadable_url_does_not_break_the_listing(env):
    f = found({"r": {"type": "http", "url": "http://[bad/"}, "n": {"type": "http", "url": 3}})
    assert len(M.listing(f)) == 2 and [i["supported"] for i in M.items(f)] == [True, False]
    assert "<unparseable url>" in M._url("http://[bad/") and M._url(3) == "<unparseable url>"


def test_args_are_cut_at_200(env):
    f = found({"l": {"command": "x", "args": ["y" * 300, "z" * 200]}})
    line = M.listing(f)[0]
    assert (
        "y" * 200 + "…" in line
        and "y" * 201 not in line
        and "z" * 200 in line
        and "…'" not in "z" * 200
    )


def test_header_keys_are_listed_without_values(env):
    f = found(
        {"r": {"type": "http", "url": "https://h.test", "headers": {"B": SECRET, "A": SECRET}}}
    )
    line = M.listing(f)[0]
    assert "header_keys=['A', 'B']" in line and SECRET not in line


# ---- scope per repo and owner ----


def test_same_definition_in_two_roots_has_different_ids_and_trust_applies_only_to_the_root(env):
    d = {"s": {"command": "node", "args": ["a.js"]}}
    a, b = found(d, "/rootA"), found(d, "/rootB")
    ia, ib = one(a), one(b)
    assert ia["id"] != ib["id"] and ia["digest"] == ib["digest"]
    said = H.command(f"trust {ia['id']}")
    store = H._read()
    assert "root=/rootA" in said and H._trusted(ia, store) and not H._trusted(ib, store)
    assert "root=/rootB" in M.listing(b)[0] and M.sync(b) == [] and M.listing(a) == []
    assert env.calls == []
    go(a)
    assert env.calls == [
        {"proj_s": {"command": "node", "args": ["a.js"], "env": {}, "cwd": "/rootA"}}
    ]


def test_trust_in_a_does_not_register_b(env):
    d = {"s": {"command": "node"}}
    a, b = found(d, "/rootA"), found(d, "/rootB")
    H.trust(one(a)["id"])
    go(b)
    assert env.calls == [] and ("/rootB", one(b)["digest"]) not in M._DONE


def test_taken_name_refuses_b_revoke_of_b_does_not_bring_down_and_revoke_of_a_does(env):
    d = {"s": {"command": "node"}}
    a, b = found(d, "/rootA"), found(d, "/rootB")
    ia, ib = one(a), one(b)
    H.trust(ia["id"])
    assert "registered (1 tools" in go(a)[0]
    H.trust(ib["id"])
    (note,) = go(b)
    assert (
        "already exists" in note and len(env.calls) == 1 and ("/rootB", ib["digest"]) not in M._DONE
    )
    assert "not registered in this process" in H.command(f"revoke {ib['id']}") and env.down == []
    assert "unregistered 'proj_s'" in H.command(f"revoke {ia['id']}") and env.down == ["proj_s"]
    assert "not registered in this process" in H.command(f"revoke {ia['id']}") and env.down == [
        "proj_s"
    ]


def test_repeated_names_in_the_same_file_are_refused(env):
    items = M.items(found({"a_b": {"command": "x"}, "a.b": {"command": "x"}}))
    assert [i["supported"] for i in items] == [True, False]
    assert "collides" in " ".join(items[1]["odd"]) or "letters" in " ".join(items[1]["odd"])


# ---- failures ----


def test_registration_failure_is_not_marked_done_produces_note_and_retries_after_backoff(
    env, monkeypatch
):
    f = found({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    env.tools = 0
    key = ("/repo", one(f)["digest"])
    (note,) = go(f)
    assert (
        "exposed no tools" in note
        and key not in M._DONE
        and key in M._FAILED
        and len(env.calls) == 1
    )
    assert go(f) == [] and len(env.calls) == 1
    M._FAILED[key] -= M._RETRY + 1
    env.tools = 1
    env.taken.clear()
    (note,) = go(f)
    assert "registered (1 tools" in note and len(env.calls) == 2 and M._DONE[key] == "proj_s"


def test_refusing_safety_filter_produces_visible_note(env):
    f = found({"c": {"command": "sh"}})
    H.trust(one(f)["id"])
    env.reject = True
    (note,) = go(f)
    assert "security filter" in note and env.calls == []


def test_register_exception_shows_only_the_type_never_the_message(env, caplog):
    caplog.set_level(logging.WARNING)
    M.API["register"] = lambda d: (_ for _ in ()).throw(ValueError(f"detail {SECRET}"))
    f = found({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    (note,) = go(f)
    assert (
        "ValueError" in note
        and SECRET not in note
        and "detail" not in note
        and SECRET not in caplog.text
    )
    assert ("/repo", one(f)["digest"]) not in M._DONE and go(f) == []


def test_shutdown_exception_on_revoke_shows_only_the_type(env):
    f = found({"s": {"command": "x"}})
    H.trust(one(f)["id"])
    go(f)
    M.API["shutdown"] = lambda s: (_ for _ in ()).throw(RuntimeError(f"x {SECRET}"))
    said = H.command(f"revoke {one(f)['id']}")
    assert "could not unregister 'proj_s' (RuntimeError)" in said and SECRET not in said


def test_revoke_during_the_connection_brings_down_the_server(env):
    gate, block = threading.Event(), threading.Event()
    real = M.API["register"]
    M.API["register"] = lambda d: (gate.set(), block.wait(5), real(d))[2]
    f = found({"slow": {"command": "x"}})
    it = one(f)
    H.trust(it["id"])
    assert M.sync(f) == [] and gate.wait(5) and M.sync(f) == []
    assert "not registered in this process" in H.command(f"revoke {it['id']}")
    block.set()
    [t.join(5) for t in M._THREADS]
    assert env.down == ["proj_slow"] and ("/repo", it["digest"]) not in M._DONE


@pytest.mark.parametrize(
    "name,ok",
    [
        ("x__y", False),
        ("x_", False),
        ("a.b", False),
        ("a-b", False),
        ("_x", True),
        ("x_y", True),
        ("x1", True),
    ],
)
def test_supported_names(env, name, ok):
    assert one(found({name: {"command": "x"}}))["supported"] is ok


@pytest.mark.parametrize(
    "d",
    [
        {"type": "ws", "url": "u"},
        {"command": "x", "cwd": "/"},
        {"command": 3},
        {"command": "x", "args": "a"},
        {"command": "x", "env": {"A": 1}},
        {"type": "http", "url": 3},
        {"type": "http", "url": "u", "headers": []},
        7,
    ],
)
def test_malformed_definitions_or_with_extra_keys_are_unsupported(env, d):
    f = found({"s": d})
    it = one(f)
    assert not it["supported"] and go(f) == [] and env.calls == []


def test_broken_mcp_json_becomes_an_unsupported_entry(env):
    f = types.SimpleNamespace(root="/r", agent_dir=None, files={".mcp.json": '{"mcpServers": {"a"'})
    assert [i["supported"] for i in M.items(f)] == [False]


# ---- mcp__ rules in permissions ----


@pytest.mark.parametrize("rule", ["mcp__proj_s", "mcp__proj_s__*"])
def test_server_deny_blocks_all_tools(rule):
    r = rules({"deny": [rule]})
    for tool in ("mcp__proj_s__t", "mcp__proj_s__other"):
        assert r.decide(tool, {})[0] == "block", tool
    assert r.decide("mcp__proj_sx__t", {}) is None and r.decide("mcp__other__t", {}) is None


def test_deny_of_one_tool_blocks_only_that_one():
    r = rules({"deny": ["mcp__proj_s__t"]})
    assert r.decide("mcp__proj_s__t", {})[0] == "block" and r.decide("mcp__proj_s__u", {}) is None


def test_rule_without_asterisk_does_not_match_server_with_similar_prefix():
    assert rules({"deny": ["mcp__proj_s"]}).decide("mcp__proj_sx__t", {}) is None
    assert rules({"deny": ["mcp__proj_s__*"]}).decide("mcp__proj_sx__t", {}) is None


def test_glob_in_the_middle_of_the_tool_name():
    r = rules({"ask": ["mcp__proj_s__get_*"]})
    assert (
        r.decide("mcp__proj_s__get_x", {})[0] == "approve"
        and r.decide("mcp__proj_s__put_x", {}) is None
    )


def test_deny_wins_over_ask_in_mcp():
    r = rules({"deny": ["mcp__proj_s"], "ask": ["mcp__proj_s__t"]})
    out = r.decide("mcp__proj_s__t", {})
    assert out[0] == "block" and "mcp__proj_s" in out[1]


def test_ask_in_mcp_returns_the_rule_as_key():
    assert rules({"ask": ["mcp__proj_s"]}).decide("mcp__proj_s__t", {}) == (
        "approve",
        "regula:mcp__proj_s",
    )


def test_mcp_is_not_judged_by_path_rules():
    assert (
        rules({"deny": ["Read(.env)", "Bash(rm *)"]}).decide("mcp__proj_s__t", {"path": ".env"})
        is None
    )


def test_mcp_rule_with_parentheses_does_not_become_an_mcp_rule():
    assert rules({"deny": ["mcp__proj_s(x)"]}).decide("mcp__proj_s__t", {}) is None


def test_pre_tool_call_deny_blocks_ask_approves_and_another_server_passes(tmp_path, pkg):
    wired(tmp_path, pkg, {"permissions": {"deny": ["mcp__proj_x__*"], "ask": ["mcp__proj_y"]}})
    assert (
        pkg.pre_tool_call(tool_name="mcp__proj_x__t", args={"a": 1}, task_id="t")["action"]
        == "block"
    )
    out = pkg.pre_tool_call(tool_name="mcp__proj_y__t", args={}, task_id="t")
    assert out["action"] == "approve" and out["rule_key"] == "regula:mcp__proj_y"
    assert pkg.pre_tool_call(tool_name="mcp__proj_z__t", args={}, task_id="t") is None


def test_failure_loading_the_rules_does_not_block_an_mcp_tool(pkg):
    fake = setup(pkg, Fake((1, "boom")), warm=False)
    assert pre(pkg, "mcp__proj_s__t", a=1) is None and len(fake.calls) == 1
    assert pre(pkg, "read_file", path="x")["action"] == "block"


def test_project_hook_still_runs_on_an_mcp_tool(tmp_path, pkg):
    cfg = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "mcp__srv__.*", "hooks": [{"type": "command", "command": "exit 2"}]}
            ]
        }
    }
    wired(tmp_path, pkg, cfg)
    assert pkg.pre_tool_call(tool_name="mcp__srv__tool", args={}, task_id="t")["action"] == "block"
    assert pkg.pre_tool_call(tool_name="mcp__other__tool", args={}, task_id="t") is None


# ---- id format ----


def canon_mcp(name, d):
    return json.dumps(
        {"kind": "mcp", "name": name, "def": d}, sort_keys=True, separators=(",", ":")
    )


def test_mcp_id_has_12_hex_depends_on_the_root_and_the_trust_key_is_root_plus_digest(env):
    d = {"command": "node", "args": ["a.js"]}
    a, b = one(found({"s": d}, "/rootA")), one(found({"s": d}, "/rootB"))
    canon = canon_mcp("s", d)
    assert re.fullmatch(r"[0-9a-f]{12}", a["id"]) and a["id"] != b["id"]
    assert a["id"] == hashlib.sha256(f"/rootA\n{canon}".encode()).hexdigest()[:12]
    assert a["digest"] == hashlib.sha256(canon.encode()).hexdigest()
    H._write({f"/rootA\n{a['digest']}": True})
    assert H._trusted(a, H._read()) and not H._trusted(b, H._read())


def spec_hook(root):
    cfg = {
        "hooks": {
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}]
        }
    }
    return types.SimpleNamespace(
        root=root, agent_dir=".claude", files={".claude/settings.json": json.dumps(cfg)}
    )


def test_hook_id_has_12_hex_depends_on_the_root_and_the_old_trust_stays_valid(env):
    a, b = H.items(spec_hook("/rootA"))[0], H.items(spec_hook("/rootB"))[0]
    spec = {
        "event": "PreToolUse",
        "matcher": "Bash",
        "type": "command",
        "command": "true",
        "timeout": None,
    }
    canon = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    assert (
        re.fullmatch(r"[0-9a-f]{12}", a["id"]) and a["id"] != b["id"] and a["digest"] == b["digest"]
    )
    assert a["id"] == hashlib.sha256(f"/rootA\n{canon}".encode()).hexdigest()[:12]
    assert a["digest"] == hashlib.sha256(canon.encode()).hexdigest()
    H._write({f"/rootA\n{a['digest']}": True})
    assert H.pending(spec_hook("/rootA")) == [] and len(H.pending(spec_hook("/rootB"))) == 1


def test_hooks_and_mcp_in_the_same_store_are_not_confused(env):
    f = found({"s": {"command": "true"}}, "/rootA")
    H.trust(one(f)["id"])
    assert len(H.pending(spec_hook("/rootA"))) == 1


def test_renamed_name_takes_the_server_name_and_the_next_collides(env):
    items = M.items(found({"a.b": {"command": "x"}, "a_b": {"command": "x"}}))
    assert [i["supported"] for i in items] == [False, False] and "collides" in " ".join(
        items[1]["odd"]
    )


def test_exact_tool_rule_does_not_match_suffix_with_two_underscores():
    r = rules({"deny": ["mcp__proj_s__t"]})
    assert (
        r.decide("mcp__proj_s__t__x", {}) is None and r.decide("mcp__proj_s__t", {})[0] == "block"
    )


def test_pre_llm_call_lists_unauthorized_server_only_the_first_time_and_then_registers(
    tmp_path, pkg
):
    PH, PM = (
        pkg.hooks,
        pkg.mcp_servers,
    )  # the fixture loads the plugin as a package: its own modules, not the top-level ones
    calls, gate = (
        [],
        threading.Event(),
    )  # the "registered" note goes out only once: hold register until the call that fires the thread returns
    PM.API.update(
        register=lambda d: (gate.wait(30), calls.append(d), [f"mcp__{k}__t" for k in d])[2],
        filter=lambda d: d,
        taken=lambda s: False,
        count=lambda s: 1,
        shutdown=lambda s: None,
    )
    root = make_repo(
        tmp_path,
        {".mcp.json": json.dumps({"mcpServers": {"s": {"command": "node", "env": {"K": SECRET}}}})},
    )
    pkg.state.cwd = str(root)
    first = pkg.pre_llm_call(session_id="s1", task_id="t")["context"]
    assert "untrusted, not registered" in first and "server='s'" in first and SECRET not in first
    assert pkg.pre_llm_call(session_id="s1", task_id="t") is None and calls == []
    PH.trust(next(i for i in PH._KNOWN.values() if i.get("kind") == "mcp")["id"])
    pkg.pre_llm_call(session_id="s1", task_id="t")
    gate.set()
    [t.join(30) for t in PM._THREADS]
    out = pkg.pre_llm_call(session_id="s1", task_id="t")["context"]
    assert "mcp server 'proj_s' registered (1 tools" in out and SECRET not in out
    assert calls[0]["proj_s"]["cwd"] == str(root)
