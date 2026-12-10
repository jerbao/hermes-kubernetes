"""regula: skills under .nyra are rule files (approve); other .nyra files stay free."""

import pytest

from test_permissions import rules


@pytest.mark.parametrize("tool", ["write_file", "patch"])
def test_editar_skill_em_nyra_pede_aprovacao(tool):
    out = rules({"deny": [".env"]}).decide(tool, {"path": ".nyra/skills/x/SKILL.md"})
    assert out and out[0] == "approve" and "rule files" in out[1], out


def test_editar_pendencias_em_nyra_segue_livre():
    out = rules({"deny": [".env"]}).decide("write_file", {"path": ".nyra/PENDENCIAS.md"})
    assert out is None, out
