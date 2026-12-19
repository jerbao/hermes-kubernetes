"""Gates fora de repo, raiz do índice CodeGraph, read_file e a recusa "isn't indexed".

Cada teste diz o que cobre e o que o derruba.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.gates import evidence, gate  # noqa: E402
from aegis.fundamentum import probe  # noqa: E402
from .test_plugin import Env  # noqa: E402
from .test_plugin_codegraph import EXPLORED, UNINDEXED  # noqa: E402


def git_init(path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)


def outside_any_repo(case):
    """Um tempdir sem repo git ancestral e fora de /tmp (que é scratch e passaria por outro motivo)."""
    for base in (os.path.expanduser("~"), "/dev/shm"):
        if not os.path.isdir(base) or gate._scratch(base):
            continue
        t = tempfile.TemporaryDirectory(dir=base, prefix=".aegis-out-")
        case.addCleanup(t.cleanup)
        d = os.path.realpath(t.name)
        if subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"],
                          capture_output=True).returncode != 0:
            return Path(d)
    case.skipTest("nenhum diretório fora de repo git e fora de scratch nesta máquina")


class CodegraphRoot(Env):
    def roots(self, path):
        return probe.inspect({"roots": [str(path)]})["roots"][str(path)]

    def test_a_subdirectory_of_an_indexed_repo_resolves_to_the_repo_root(self):
        # Cobre: projectPath num subdiretório; o CodeGraph sobe até .codegraph/ na raiz do repo.
        # Derruba: exigir .codegraph/ no próprio projectPath (codegraph=None, evidência perdida).
        git_init(self.repo)
        (self.repo / ".codegraph").mkdir()
        sub = self.repo / "pkg" / "inner"
        sub.mkdir(parents=True)
        self.assertEqual(self.roots(sub)["codegraph"], str(self.repo))

    def test_a_nested_unindexed_repo_does_not_borrow_the_outer_index(self):
        # Cobre: repo git aninhado sem índice dentro de pasta com .codegraph/ -> codegraph=None.
        # Derruba: subir sem parar no .git (o índice de fora não contém o código do repo de dentro).
        (self.repo / ".codegraph").mkdir()
        inner = self.repo / "vendor" / "lib"
        inner.mkdir(parents=True)
        git_init(inner)
        self.assertIsNone(self.roots(inner)["codegraph"])
        self.assertEqual(self.roots(inner)["search"], str(inner))


class OutsideRepo(Env):
    def check(self, tool, args):
        return gate.check(tool, args, "s", "t")

    def outside_file(self):
        d = outside_any_repo(self)
        (d / "tool.py").write_text("x = 1\n")
        return d, d / "tool.py"

    def test_edits_of_a_py_file_outside_any_repo_pass(self):
        # Cobre: write_file e patch num .py sem repo git passam (nem CodeGraph nem busca cobrem isso).
        # Derruba: bloquear todo .py existente sem evidência, mesmo fora de repo.
        _, f = self.outside_file()
        for tool, args in (("write_file", {"path": str(f), "content": "y"}),
                           ("patch", {"path": str(f), "old_string": "x", "new_string": "y"})):
            with self.subTest(tool=tool):
                self.assertIsNone(plugin.pre_tool_call(tool, args, "s", "t"))

    def test_rm_of_a_py_file_outside_any_repo_passes(self):
        # Cobre: `rm -f arquivo.py` via terminal fora de repo passa.
        # Derruba: o gate de shell sem a checagem de repo em _uncovered.
        d, f = self.outside_file()
        v = self.check("terminal", {"command": f"rm -f {f}", "workdir": str(d)})
        self.assertTrue(v.allow, v)

    def test_rm_rf_of_a_dir_outside_any_repo_holding_a_repo_is_blocked(self):
        # Cobre: árvore fora de repo NÃO tem isenção: ela pode conter repos com código rastreado.
        # Derruba: devolver a isenção "fora de repo" às árvores (rm -rf apagaria código sem leitura).
        d = outside_any_repo(self)
        inner = d / "box" / "proj"
        inner.mkdir(parents=True)
        git_init(inner)
        (inner / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(inner), "add", "a.py"], check=True)
        v = self.check("terminal", {"command": f"rm -rf {d / 'box'}", "workdir": str(d)})
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")

    def test_the_same_file_inside_a_git_repo_stays_blocked(self):
        # Cobre: com repo git e sem evidência, edição e rm seguem bloqueados (reason uncovered).
        # Derruba: a isenção virar "libera tudo" (ex.: ignorar o resultado de repos).
        git_init(self.repo)
        f = self.repo / "m.py"
        for tool, args in (("write_file", {"path": str(f), "content": "y"}),
                           ("terminal", {"command": f"rm -f {f}", "workdir": str(self.repo)})):
            with self.subTest(tool=tool):
                v = self.check(tool, args)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "uncovered")


class BlindTarget(Env):
    """rm -r, mv and cp whose target path cannot be resolved block even outside a repo."""

    def setUp(self):
        super().setUp()
        self.out = outside_any_repo(self)
        (self.out / "sc").mkdir()
        (self.out / "sc" / "f.txt").write_text("x")
        git_init(self.repo)
        (self.repo / "tree").mkdir()
        (self.repo / "tree" / "m.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        p = mock.patch.object(gate, "disambiguate_unresolved", return_value=(True, 1.0))
        p.start()
        self.addCleanup(p.stop)

    def verdict(self, command):
        return gate.check("terminal", {"command": command, "workdir": str(self.out)}, "s", "t")

    def test_an_unresolvable_recursive_rm_mv_or_cp_blocks_outside_a_repo(self):
        P = self.repo
        for cmd in ("cd $UNSET; rm -rf tree", "cd `pwd`; rm -rf tree", f"cd {P}; cd $UNSET; rm -rf tree",
                    "rm -rf $X", 'rm -r "$(ls)"', "mv a $DEST", "cp -r a $DEST", "mv $SRC b",
                    "bash -c 'rm -rf $X'"):
            with self.subTest(cmd=cmd):
                v = self.verdict(cmd)
                self.assertFalse(v.allow)
                self.assertEqual(v.reason, "unresolved")
                self.assertIn("literal absolute path", v.message)

    def test_a_variable_cd_into_a_repo_blocks_as_uncovered(self):
        v = self.verdict(f"D={self.repo}; cd $D; rm -rf tree")
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")

    def test_unresolved_writes_that_cannot_reach_a_tree_keep_passing_outside_a_repo(self):
        for cmd in ("rm -f $X", "echo hi > $OUT", "touch $X", "rm -rf sc", f"rm -rf {self.out / 'sc'}",
                    "cp a b", "ls $X", "ln -s a $L", "rsync -a a/ $DEST"):
            with self.subTest(cmd=cmd):
                self.assertTrue(self.verdict(cmd).allow)

    def test_blind_wins_over_codegraph_coverage_inside_a_repo(self):
        evidence.record("s", "t", "codegraph", str(self.repo))
        v = gate.check("terminal", {"command": "rm -rf $X", "workdir": str(self.repo)}, "s", "t")
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "unresolved")


class RmTreeMessage(Env):
    check = OutsideRepo.check

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("AEGIS_SCRATCH_DIRS", None)

    def rm_rf(self, d):
        return self.check("terminal", {"command": f"rm -rf {d}", "workdir": str(d.parent)})

    def outside_tree(self):
        d = outside_any_repo(self) / "app"
        d.mkdir()
        (d / "main.py").write_text("x = 1\n")
        return d

    def test_rm_rf_outside_repo_says_so_and_does_not_point_to_codegraph(self):
        # Cobre: árvore fora de repo: bloqueio com a mensagem "outside any git repository", sem a RECIPE.
        # Derruba: _tree_message devolver sempre RECIPE (o agente entra em loop num caminho que não libera).
        v = self.rm_rf(self.outside_tree())
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")
        self.assertIn("outside any git repository", v.message)
        self.assertNotIn("codegraph_explore", v.message)
        self.assertIn("none (AEGIS_SCRATCH_DIRS is empty)", v.message)

    def test_rm_rf_outside_repo_names_the_scratch_dir(self):
        # Cobre: a mensagem lista a pasta de AEGIS_SCRATCH_DIRS.
        # Derruba: a lista de rascunho sumir da mensagem (o agente não sabe onde criar descartáveis).
        d = self.outside_tree()
        scratch = d.parent / "rascunho"
        scratch.mkdir()
        os.environ["AEGIS_SCRATCH_DIRS"] = str(scratch)
        v = self.rm_rf(d)
        self.assertFalse(v.allow)
        self.assertIn(str(scratch), v.message)
        self.assertNotIn("none (", v.message)

    def test_rm_rf_inside_a_git_repo_keeps_the_recipe(self):
        # Cobre: árvore dentro de repo sem evidência segue com a RECIPE (CodeGraph/search libera).
        # Derruba: a mensagem de fora de repo valer para qualquer árvore.
        repo = outside_any_repo(self) / "repo"
        repo.mkdir()
        git_init(repo)
        sub = repo / "pkg"
        sub.mkdir()
        (sub / "a.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(repo), "add", "pkg/a.py"], check=True)
        v = self.rm_rf(sub)
        self.assertFalse(v.allow)
        self.assertEqual(v.reason, "uncovered")
        self.assertIn("codegraph_explore", v.message)
        self.assertNotIn("outside any git repository", v.message)

    def test_rm_rf_inside_the_scratch_dir_is_allowed(self):
        # Cobre: regressão, a pasta de rascunho continua liberada.
        # Derruba: a mudança de mensagem bloquear árvores de scratch.
        d = self.outside_tree()
        os.environ["AEGIS_SCRATCH_DIRS"] = str(d.parent)
        self.assertTrue(self.rm_rf(d).allow)


class ReadFileCoversOnlyThatFile(Env):
    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        # fora do this repo (sem .codegraph/): senão "search" sobe até ele e cobre a raiz de fora
        self.repo = outside_any_repo(self) / "repo"
        self.repo.mkdir()
        git_init(self.repo)
        (self.repo / ".codegraph").mkdir()
        for name, body in (("m.py", "x = 1\n"), ("other.py", "z = 1\n")):
            (self.repo / name).write_text(body)

    def patch_of(self, name):
        return plugin.pre_tool_call("patch", {"path": str(self.repo / name), "old_string": "1",
                                              "new_string": "2"}, "s", "t")

    def test_read_file_in_an_indexed_repo_covers_only_the_file_read(self):
        # Cobre: read_file de m.py num repo com .codegraph/ libera o patch de m.py e só dele.
        # Derruba: sem o ramo "read" (patch em m.py bloqueado) ou cobrindo a raiz (other.py passaria).
        plugin.post_tool_call("read_file", {"path": str(self.repo / "m.py")}, "s", "t", "ok", result="x = 1\n")
        self.assertIsNone(self.patch_of("m.py"))
        blocked = self.patch_of("other.py")
        self.assertEqual(blocked["action"], "block")


class UnindexedRefusal(Env):
    def setUp(self):
        super().setUp()
        self.mode(gates="on", verify="on")
        git_init(self.repo)
        (self.repo / ".codegraph").mkdir()

    def covered(self):
        return evidence.covers(evidence.seen("s", "t"), "codegraph", str(self.repo / "m.py"))

    def explore(self, result):
        plugin.post_tool_call("mcp__codegraph__codegraph_explore",
                              {"projectPath": str(self.repo), "query": "m"}, "s", "t", "ok", result=result)

    def test_the_refusal_in_any_wrapper_is_not_evidence(self):
        # Cobre: a recusa como string, {"result"}, blocos MCP {"content":[{"type":"text"}]} e lista JSON.
        # Derruba: o matcher perder um embrulho (a recusa viraria evidência e liberaria a edição).
        refusal = UNINDEXED.format(path=self.repo)
        block = {"type": "text", "text": refusal}
        for result in (refusal, json.dumps({"result": refusal}), json.dumps({"content": [block]}),
                       json.dumps([block]), {"content": [block]}):
            with self.subTest(result=str(result)[:30]):
                evidence.forget_all()
                self.assertTrue(plugin._unindexed(result))
                self.explore(result)
                self.assertFalse(self.covered())

    def test_code_that_only_quotes_the_refusal_is_evidence(self):
        # Cobre: resultado com código que CITA a frase depois do cabeçalho "**Exploration" (o fonte deste plugin).
        # Derruba: voltar ao `"isn't indexed" in texto` ou aceitar a citação em qualquer posição.
        quoting = EXPLORED + "    pass\n" * 30 + "# The project at /x isn't indexed with codegraph (sample)\n"
        block = {"type": "text", "text": quoting}
        for result in (quoting, json.dumps({"result": quoting}), json.dumps({"content": [block]}),
                       json.dumps([block])):
            with self.subTest(result=str(result)[:30]):
                evidence.forget_all()
                self.assertFalse(plugin._unindexed(result))
                self.explore(result)
                self.assertTrue(self.covered())


if __name__ == "__main__":
    unittest.main()
