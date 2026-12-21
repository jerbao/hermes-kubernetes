"""regula: skills under .nyra are rule files (approve); other .nyra files stay free."""

import pytest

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
