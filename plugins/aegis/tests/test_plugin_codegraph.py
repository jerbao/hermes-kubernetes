"""CodeGraph numa raiz sem índice não é evidência: "isn't indexed" não traz código.

O servidor MCP do CodeGraph responde a um projeto sem índice com um texto de SUCESSO
("The project at <path> isn't indexed with codegraph ...") e o Hermes marca essa chamada
com status "ok". Antes da correção o adapter tratava isso como "o agente olhou o repo"
e liberava o gate de edição sem uma linha de código ter sido lida.
"""
from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.gates import evidence  # noqa: E402
from .test_plugin import Env  # noqa: E402

# A resposta real do CodeGraph (codegraph 1.6.0, mcp/tools.js) para uma raiz sem índice:
# vem como texto de sucesso (sem isError), então o Hermes entrega status "ok".
UNINDEXED = ("The project at {path} isn't indexed with codegraph (no .codegraph/ directory found "
             "walking up from it), so codegraph cannot query it. Use your built-in tools "
             "(Read/Grep/Glob) for that codebase instead, and don't call codegraph for it again "
             "this session. Indexing is the user's decision — they can run 'codegraph init' in "
             "that project to enable it.")

# Uma resposta com código: aí a evidência vale.
EXPLORED = "**Exploration: m** Found 3 symbols\nm.py:1\tdef m():\n"


class CodeGraphUnindexedEvidence(Env):
    """A resposta do CodeGraph decide se a raiz conta como vista."""

    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)

    def explore(self, result):
        """A chamada do CodeGraph que o Hermes marca com status "ok"."""
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "s", "t", "ok", result=result)

    def covered(self):
        return evidence.covers(evidence.seen("s", "t"), "codegraph", str(self.repo / "m.py"))

    def test_an_unindexed_answer_is_not_evidence(self):
        # Cobre: o CodeGraph respondeu "isn't indexed" (status "ok", nenhum código lido).
        # Derruba: o gate liberando a edição de um arquivo que ninguém leu.
        (self.repo / ".codegraph").mkdir()
        self.explore(json.dumps({"result": UNINDEXED.format(path=self.repo)}))
        self.assertFalse(self.covered())
        self.assertEqual(self.edit()["action"], "block")

    def test_a_real_answer_is_evidence(self):
        # Cobre: a mesma chamada com código no resultado continua contando como evidência.
        # Derruba: a correção engolindo toda resposta do CodeGraph (o gate nunca abre).
        (self.repo / ".codegraph").mkdir()
        self.explore(json.dumps({"result": EXPLORED}))
        self.assertTrue(self.covered())
        self.assertIsNone(self.edit())

    def test_a_search_counts_whatever_the_result_says(self):
        # Cobre: o caminho de busca (repo sem .codegraph/) segue contando, qualquer que seja o result.
        # Derruba: a checagem de "isn't indexed" vazando para o caminho de busca.
        for result in (None, json.dumps({"result": "m.py:1\tdef m():\n"}),
                       json.dumps({"result": UNINDEXED.format(path=self.repo)})):
            with self.subTest(result=result):
                evidence.forget_all()
                plugin.post_tool_call("search_files", {"path": str(self.repo), "pattern": "x"},
                                      "s", "t", "ok", result=result)
                self.assertTrue(self.covered())
                self.assertIsNone(self.edit())

    def test_read_file_on_unindexed_repo_is_evidence(self):
        # Cobre: ler um arquivo com read_file num repo sem .codegraph/ cobre o repo para edição
        evidence.forget_all()
        plugin.post_tool_call("read_file", {"path": str(self.repo / "m.py")}, "s", "t", "ok", result="x = 1\n")
        self.assertTrue(self.covered())
        self.assertIsNone(self.edit())


if __name__ == "__main__":
    unittest.main()
