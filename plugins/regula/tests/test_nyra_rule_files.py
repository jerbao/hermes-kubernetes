"""regula: skills under .nyra are rule files (approve); other .nyra files stay free."""

import pytest

import permissions
from test_permissions import rules


@pytest.mark.parametrize("tool", ["write_file", "patch"])
def test_editing_a_skill_under_nyra_requires_approval(tool):
    out = rules({"deny": [".env"]}).decide(tool, {"path": ".nyra/skills/x/SKILL.md"})
    assert out and out[0] == "approve" and "rule files" in out[1], out


def test_editing_the_pending_ledger_under_nyra_stays_free():
    out = rules({"deny": [".env"]}).decide("write_file", {"path": ".nyra/pending.md"})
    assert out is None, out


@pytest.mark.parametrize("target", [".nyra/skills/*/SKILL.md", ".nyra/*/SKILL.md", ".nyra/pl*/a"])
def test_shell_glob_into_nyra_skills_asks_without_deny(target):
    out = rules({}).decide("terminal", {"command": f"cp x {target}"})
    assert out and out[0] == "approve" and "rule files" in out[1], out


def test_shell_glob_into_nyra_non_skill_files_stays_free():
    assert rules({}).decide("terminal", {"command": "cp x .nyra/*.md"}) is None


def test_many_word_command_builds_the_rule_file_spec_once(monkeypatch):
    r = rules({})
    if cached := getattr(permissions, "_rule_spec", None):
        cached.cache_clear()
    calls = []
    build = permissions.GitIgnoreSpec.from_lines

    def spy(lines, *args, **kwargs):
        calls.append(lines)
        return build(lines, *args, **kwargs)

    monkeypatch.setattr(permissions.GitIgnoreSpec, "from_lines", spy)
    command = "echo " + " ".join(f"w{i}" for i in range(200))
    assert r.decide("terminal", {"command": command}) is None
    assert len(calls) == 1, len(calls)


def test_changing_the_own_folder_after_a_decision_protects_the_new_rule_file(monkeypatch):
    monkeypatch.delenv("REGULA_AGENT_DIR", raising=False)
    r = rules({})
    edit = {"path": ".agentx/settings.json"}
    assert r.decide("write_file", edit) is None
    monkeypatch.setenv("REGULA_AGENT_DIR", ".agentx")
    out = r.decide("write_file", edit)
    assert out and out[0] == "approve" and "rule files" in out[1], out
