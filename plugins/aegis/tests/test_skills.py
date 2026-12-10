"""Seletor de skills, parte 1: tokenizador, índice BM25 com cache por skill e catálogo deduplicado.

Cobre aegis.gates.skills (tokens, Index.load/top, catalog). O catálogo vivo do Hermes
(tools.skills_tool) é substituído por um módulo falso em sys.modules; nada toca o HERMES_HOME.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import aegis  # noqa: F401, E402
import aegis as plugin  # noqa: E402
from aegis.core import switches  # noqa: E402
from aegis.gates import audit, skills  # noqa: E402


def row(name, body, mtime=1.0, description=""):
    return {"name": name, "description": description, "body": body, "mtime": mtime}


THREE = [
    row("deploy", "kubernetes helm chart rollout deploy deploy deploy cluster"),
    row("review", "code review pull request comments style lint"),
    row("speech", "audio transcription whisper microphone"),
]


class Tokens(unittest.TestCase):
    def test_lowercase_accents_stripped_and_short_runs_dropped(self):
        # Cobre: minúsculas, acentos removidos, runs alfanuméricos de 2+ caracteres.
        # Derruba: "revisão" virando "revis" + "o", "#" ou "a" soltos entrando no índice.
        self.assertEqual(skills.tokens("Revisão de Código, PR #12"), ["revisao", "de", "codigo", "pr", "12"])
        self.assertEqual(skills.tokens("a b c"), [])


class Ranking(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "aegis" / "skills-index.json"

    def test_body_repeating_the_query_words_ranks_first(self):
        # Cobre: BM25 põe primeiro a skill cujo corpo repete as palavras da consulta.
        # Derruba: ordenação ascendente, ou idf/tf ignorados.
        top = skills.Index.load(self.path, THREE).top("deploy kubernetes")
        self.assertEqual(top[0][0], "deploy")
        self.assertEqual([n for n, _ in top], ["deploy"])
        self.assertGreater(top[0][1], 0)

    def test_scores_descend_and_k_limits(self):
        # Cobre: ordem decrescente e corte em k.
        # Derruba: sorted sem a chave negativa, k ignorado.
        rows = THREE + [row("misto", "deploy code review")]
        idx = skills.Index.load(self.path, rows)
        top = idx.top("deploy code review", k=2)
        self.assertEqual(len(top), 2)
        self.assertGreaterEqual(top[0][1], top[1][1])
        self.assertEqual(len(idx.top("deploy code review")), 3)

    def test_scores_match_bm25_k1_1_5_b_0_75(self):
        # Cobre: score = idf * tf*(k1+1)/(tf + k1*(1-b+b*len/avg)), idf = ln(1+(N-df+.5)/(df+.5)), arredondado a 3.
        # Valores calculados à mão da fórmula do plano (nomes de 1 letra: o tokenizer os descarta).
        # Derruba: k1 ou b trocados, idf sem log, normalização de tamanho ausente.
        rows = [row("a", "x1 x1 x1 y1 z1 z1"), row("b", "x1 w1"), row("c", "q1 " * 10)]
        idx = skills.Index.load(self.path, rows)
        self.assertEqual(idx.top("x1"), [("a", 0.783), ("b", 0.671)])
        self.assertEqual(idx.top("x1 y1")[0], ("a", 1.764))

    def test_unknown_words_return_nothing(self):
        # Cobre: consulta sem palavra conhecida devolve [] (score 0 não entra).
        # Derruba: devolver as k primeiras skills com score 0.
        self.assertEqual(skills.Index.load(self.path, THREE).top("xyzzy plugh"), [])

    def test_name_and_description_are_indexed(self):
        # Cobre: o texto indexado é "nome descrição corpo".
        # Derruba: indexar só o corpo.
        rows = [row("alpha", "nada", description="gerencia cronograma"), row("beta", "nada")]
        idx = skills.Index.load(self.path, rows)
        self.assertEqual([n for n, _ in idx.top("cronograma")], ["alpha"])
        self.assertEqual([n for n, _ in idx.top("beta")], ["beta"])

    def test_empty_catalog(self):
        # Cobre: índice vazio não levanta (n=0, avg=0).
        # Derruba: ZeroDivisionError.
        self.assertEqual(skills.Index.load(self.path, []).top("qualquer"), [])


class Cache(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "aegis" / "skills-index.json"

    def load(self, rows):
        with mock.patch.object(skills, "tokens", wraps=skills.tokens) as spy:
            idx = skills.Index.load(self.path, rows)
        return idx, spy.call_count

    def test_only_the_changed_skill_is_retokenized(self):
        # Cobre: com uma skill alterada (corpo + mtime), só ela é re-tokenizada.
        # Derruba: reconstruir tudo a cada carga, ou reaproveitar o cache de uma skill alterada.
        _, first = self.load(THREE)
        self.assertEqual(first, 3)
        _, same = self.load(THREE)
        self.assertEqual(same, 0)
        changed = [THREE[0], row("review", "terraform apply plan", mtime=2.0), THREE[2]]
        idx, n = self.load(changed)
        self.assertEqual(n, 1)
        self.assertEqual([x for x, _ in idx.top("terraform")], ["review"])
        self.assertEqual(idx.top("lint"), [])

    def test_touched_but_identical_skill_is_not_retokenized(self):
        # Cobre: mtime novo com o mesmo texto (sha igual) reaproveita a tokenização e grava o mtime novo.
        # Derruba: re-tokenizar por mtime sem conferir o sha, ou não atualizar o mtime (re-hash em todo turno).
        self.load(THREE)
        touched = [row("deploy", THREE[0]["body"], mtime=9.0)] + THREE[1:]
        _, n = self.load(touched)
        self.assertEqual(n, 0)
        self.assertEqual(json.loads(self.path.read_text())["deploy"]["mtime"], 9.0)

    def test_unchanged_mtime_does_not_read_the_skill_file(self):
        # Cobre: mtime igual ao do cache dispensa ler o arquivo (o caminho nem precisa existir).
        # Derruba: reler e re-hashear todas as skills a cada turno.
        self.load(THREE)
        gone = [{"name": r["name"], "description": "", "path": "/nao/existe.md", "mtime": r["mtime"]} for r in THREE]
        idx, n = self.load(gone)
        self.assertEqual(n, 0)
        self.assertEqual(idx.top("whisper")[0][0], "speech")

    def test_removed_skill_disappears(self):
        # Cobre: skill que saiu do catálogo some do índice e do arquivo.
        # Derruba: manter órfãos no cache.
        self.load(THREE)
        idx, _ = self.load(THREE[:2])
        self.assertEqual(idx.top("whisper"), [])
        self.assertNotIn("speech", json.loads(self.path.read_text()))

    def test_disk_holds_counts_and_sha_not_body(self):
        # Cobre: o JSON guarda contagens e sha256, nunca o texto do corpo.
        # Derruba: gravar o corpo da skill no estado.
        secret = "corposecretozzqx frase inteira que nao pode vazar"
        self.load([row("s", secret)])
        raw = self.path.read_text()
        self.assertNotIn("frase inteira", raw)
        doc = json.loads(raw)["s"]
        self.assertEqual(set(doc), {"sha", "mtime", "tf", "len"})
        self.assertEqual(len(doc["sha"]), 64)
        self.assertEqual(doc["tf"]["corposecretozzqx"], 1)
        self.assertEqual(doc["len"], sum(doc["tf"].values()))

    def test_corrupt_cache_is_rebuilt(self):
        # Cobre: JSON ilegível vira índice novo, não exceção.
        # Derruba: o turno quebrando por causa do cache.
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{não é json")
        idx, n = self.load(THREE)
        self.assertEqual(n, 3)
        self.assertEqual(idx.top("whisper")[0][0], "speech")

    def test_unwritable_cache_does_not_fail(self):
        # Cobre: falha ao gravar o cache só custa a releitura.
        # Derruba: OSError subindo do Index.load.
        with mock.patch.object(Path, "write_text", side_effect=OSError("ro")):
            idx = skills.Index.load(self.path, THREE)
        self.assertEqual(idx.top("whisper")[0][0], "speech")


class Catalog(unittest.TestCase):
    def fake_hermes(self, listed, tmp):
        def locate(name, category, roots):
            md = Path(tmp) / (name.replace(":", "_") + ".md")
            md.write_text(f"# {name}")
            return None, md.parent, md

        mod = types.ModuleType("tools.skills_tool")
        mod.find_all_skills = lambda: [{"name": n, "description": f"d {n}"} for n in listed]
        mod.locate_skill = locate
        mod.skill_search_dirs = lambda: ([], None)
        pkg = types.ModuleType("tools")
        pkg.skills_tool = mod
        return mock.patch.dict(sys.modules, {"tools": pkg, "tools.skills_tool": mod})

    def test_plain_and_plugin_qualified_are_one_entry_and_qualified_wins(self):
        # Cobre: `x` e `plugin:x` viram uma entrada, nomeada com o prefixo, em qualquer ordem de listagem.
        # Derruba: duas linhas para a mesma skill, ou o nome sem prefixo vencendo.
        for listed in (["brainstorming", "superpowers:brainstorming", "outra"],
                       ["superpowers:brainstorming", "brainstorming", "outra"]):
            with self.subTest(listed=listed), tempfile.TemporaryDirectory() as tmp, self.fake_hermes(listed, tmp):
                names = sorted(r["name"] for r in skills.catalog())
                self.assertEqual(names, ["outra", "superpowers:brainstorming"])


class Located(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.listed = ["alpha", "beta"]
        self.calls = []
        for n in self.listed:
            (self.tmp / f"{n}.md").write_text(f"# {n} corpo")

        def locate(name, category, roots):
            self.calls.append(name)
            md = self.tmp / f"{name}.md"
            return (None, md.parent, md) if md.exists() else ("nao achei", None, None)

        mod = types.ModuleType("tools.skills_tool")
        mod.find_all_skills = lambda: [{"name": n, "description": f"d {n}"} for n in self.listed]
        mod.locate_skill = locate
        mod.skill_search_dirs = lambda: ([], None)
        pkg = types.ModuleType("tools")
        pkg.skills_tool = mod
        patcher = mock.patch.dict(sys.modules, {"tools": pkg, "tools.skills_tool": mod})
        patcher.start()
        self.addCleanup(patcher.stop)
        skills._LOCATED.clear()
        self.addCleanup(skills._LOCATED.clear)

    def test_second_call_does_not_locate_again(self):
        # Cobre: SKILL.md intacto (mesmo mtime_ns e size) não paga locate_skill de novo.
        # Derruba: chamar locate_skill por skill em todo turno (~25 ms cada).
        first = skills.catalog()
        self.assertEqual(sorted(self.calls), ["alpha", "beta"])
        self.calls.clear()
        self.assertEqual(skills.catalog(), first)
        self.assertEqual(self.calls, [])

    def test_size_change_with_restored_mtime_relocates_and_reindexes(self):
        # Cobre: tamanho muda com o mtime_ns restaurado -> locate_skill roda e Index.load reindexa.
        # Derruba: chavear o cache só por mtime (edição que preserva o mtime ficaria invisível).
        idx_path = self.tmp / "idx.json"
        skills.Index.load(idx_path, skills.catalog())
        md = self.tmp / "alpha.md"
        before = os.stat(md)
        md.write_text("# alpha corpo bem maior zzquux")
        os.utime(md, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(os.stat(md).st_mtime_ns, before.st_mtime_ns)
        self.calls.clear()
        rows = skills.catalog()
        self.assertEqual(self.calls, ["alpha"])
        row_a = next(r for r in rows if r["name"] == "alpha")
        self.assertEqual(row_a["mtime"], [before.st_mtime_ns, os.stat(md).st_size])
        with mock.patch.object(skills, "tokens", wraps=skills.tokens) as spy:
            idx = skills.Index.load(idx_path, rows)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(idx.top("zzquux")[0][0], "alpha")

    def test_skill_dropped_from_listing_leaves_cache_and_catalog(self):
        # Cobre: skill que sumiu de find_all_skills sai do _LOCATED e do catálogo.
        # Derruba: _LOCATED crescendo com órfãs, ou skill removida ainda sugerida.
        skills.catalog()
        self.listed.remove("beta")
        self.assertEqual([r["name"] for r in skills.catalog()], ["alpha"])
        self.assertEqual(set(skills._LOCATED), {("alpha", "")})

    def test_deleted_skill_file_leaves_catalog_and_is_relocated(self):
        # Cobre: SKILL.md apagado força nova localização; sem arquivo a skill sai do catálogo e do _LOCATED.
        # Derruba: servir o caminho antigo de um arquivo que não existe mais.
        skills.catalog()
        (self.tmp / "beta.md").unlink()
        self.calls.clear()
        self.assertEqual([r["name"] for r in skills.catalog()], ["alpha"])
        self.assertEqual(self.calls, ["beta"])
        self.assertNotIn(("beta", ""), skills._LOCATED)


# -- parte 2: o turno (intent, suggest, pre_llm_call, register) --------------------------------

REVIEWS = [
    row("review", "code review pull request comments"),
    row("pr-helper", "pull request template code"),
    row("lint", "code lint style review"),
    row("speech", "audio transcription whisper microphone"),
]
REQUEST = "SEGREDOXYZ whisper microphone"      # só casa com `speech`; o texto não pode vazar para a auditoria
INTENT = "code review pull request"


class FakeLLM:
    """ctx.llm: guarda as chamadas; `reply` é texto, exceção ou função que bloqueia."""

    def __init__(self, reply=INTENT):
        self.reply, self.calls = reply, []

    def complete(self, messages, **kw):
        self.calls.append((messages, kw))
        if callable(self.reply):
            return self.reply()
        if isinstance(self.reply, Exception):
            raise self.reply
        return types.SimpleNamespace(text=self.reply)


class Turn(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(os.path.realpath(t.name)) / "hermes"
        env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
        env["HERMES_HOME"] = str(self.home)
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        # Sem o Hermes importável, switches.home() cairia em ~/.hermes real; o mesmo padrão do test_core.
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: Path(os.environ["HERMES_HOME"])
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name, default=None: os.environ.get(name, default)
        agent = types.ModuleType("agent")
        agent.secret_scope = scope
        mods = mock.patch.dict(sys.modules, {"hermes_constants": constants, "agent": agent,
                                             "agent.secret_scope": scope})
        mods.start()
        self.addCleanup(mods.stop)
        switches.configure(None)
        self.addCleanup(switches.configure, None)
        plugin._REMINDED.clear()
        plugin._TESTED.clear()
        plugin._LOOKED.clear()
        self.catalog = mock.patch.object(skills, "catalog", return_value=REVIEWS)
        self.catalog_mock = self.catalog.start()
        self.addCleanup(self.catalog.stop)
        self.release = threading.Event()
        self.addCleanup(self.release.set)     # solta um llm.complete que dorme, para o worker não sobrar

    def events(self):
        return list(audit.read("skills"))

    def raw_audit(self):
        return "".join(p.read_text() for p in audit.folder().glob("skills-*.jsonl"))

    def suggest(self, llm, mode="on", text=REQUEST, history=()):
        return skills.suggest(text, list(history), "sess", "turn", mode, llm)


class Intent(Turn):
    def test_returns_the_first_line_stripped_and_empty_when_there_is_no_text(self):
        # Cobre: uma linha de palavras-chave; modelo que explica ou responde não vaza para a consulta.
        # Derruba: out.text inteiro virando consulta, [0] sobre texto vazio (IndexError).
        self.assertEqual(skills.intent("x", [], FakeLLM("code review\nI will answer the request")), "code review")
        self.assertEqual(skills.intent("x", [], FakeLLM("")), "")
        self.assertEqual(skills.intent("x", [], FakeLLM(None)), "")

    def test_a_model_error_reaches_the_caller(self):
        # Cobre: intent não engole erro; quem decide o fallback é suggest.
        with self.assertRaises(RuntimeError):
            skills.intent("x", [], FakeLLM(RuntimeError("boom")))

    def test_blocks_reach_the_model_in_order_as_data_with_temperature_zero(self):
        # Cobre: formato <history><user/><agent/></history><text>, task, max_tokens, temperature=0, sem provider/model.
        # Derruba: blocos trocados ou com outro formato, papel errado, temperature ausente, provider/model fixados.
        llm = FakeLLM()
        skills.intent("PEDIDO", [("user", "U1"), ("agent", "A1"), ("user", "U2")], llm)
        (messages, kw), = llm.calls
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[-1], {"role": "user", "content":
                         "<history>\n<user>U1</user>\n<agent>A1</agent>\n<user>U2</user>\n</history>\n<text>PEDIDO</text>"})
        self.assertEqual(kw["task"], "aegis_skill_intent")
        self.assertEqual(kw["max_tokens"], 120)
        self.assertEqual(kw["temperature"], 0)
        self.assertNotIn("provider", kw)
        self.assertNotIn("model", kw)

    def sent(self, text, history):
        llm = FakeLLM()
        skills.intent(text, history, llm)
        return llm.calls[0][0][-1]["content"]

    def test_empty_history_still_has_the_block(self):
        self.assertEqual(self.sent("T", []), "<history>\n</history>\n<text>T</text>")

    def test_the_request_is_not_cut_at_500_and_keeps_its_last_context_chars(self):
        # Derruba: corte antigo em 500, corte pelo início do pedido (perde o fim), teto diferente de 12000.
        self.assertEqual(skills.CONTEXT_CHARS, 12000)
        self.assertIn("<text>" + "A" * 5000 + "</text>", self.sent("A" * 5000, []))
        user = self.sent("HEAD" + "A" * 12000 + "TAIL", [])
        body = user.split("<text>")[1][:-len("</text>")]
        self.assertEqual(len(body), 12000)
        self.assertTrue(body.endswith("TAIL"))
        self.assertNotIn("HEAD", user)

    def test_history_is_cut_from_the_start_so_the_oldest_goes_first(self):
        # Cobre: pedido + histórico <= 12000, o histórico perde o início.
        # Derruba: corte pelo fim (o mais novo sai), teto estourado, histórico que ignora o tamanho do pedido.
        text = "T" * 100
        user = self.sent(text, [("user", "OLDEST"), ("agent", "M" * 20000), ("user", "NEWEST")])
        past = user.split("<history>\n")[1].split("</history>\n<text>")[0]
        self.assertEqual(len(past) + len(text), skills.CONTEXT_CHARS)
        self.assertTrue(past.endswith("<user>NEWEST</user>\n"))
        self.assertNotIn("OLDEST", past)

    def test_a_request_filling_the_ceiling_leaves_no_history(self):
        # Derruba: len(text) < CONTEXT_CHARS virando <=, fatia [-0:] devolvendo o histórico inteiro.
        full = "T" * skills.CONTEXT_CHARS
        hist = [("user", "U1"), ("agent", "A1")]
        self.assertEqual(self.sent(full, hist), "<history>\n</history>\n<text>" + full + "</text>")
        self.assertEqual(self.sent("X" + full, hist), "<history>\n</history>\n<text>" + full + "</text>")
        one = self.sent(full[:-1], hist)     # sobra 1 char: nem a tag vazia cabe
        self.assertEqual(one.split("<history>\n")[1].split("</history>")[0], "")

    def past(self, room, history):
        user = self.sent("T" * (skills.CONTEXT_CHARS - room), history)
        return user.split("<history>\n")[1].split("</history>\n<text>")[0]

    def test_a_cut_never_splits_a_tag_and_the_oldest_kept_ends_with_its_body_end(self):
        # Derruba: corte por caractere sobre o histórico montado (tag partida), perder o fim do corpo em vez do início, teto estourado.
        import re
        hist = [("user", "x" * 300), ("agent", "b" * 5000 + "END"), ("user", "N" * 10)]
        past = self.past(100, hist)
        msgs = re.findall(r"<(user|agent)>(.*?)</\1>\n", past)
        self.assertEqual("".join(f"<{r}>{b}</{r}>\n" for r, b in msgs), past)
        self.assertEqual([r for r, _ in msgs], ["agent", "user"])
        self.assertTrue(msgs[0][1].endswith("bbEND"))
        self.assertEqual(msgs[1][1], "N" * 10)
        self.assertEqual(len(past), 100)

    def test_an_empty_body_is_skipped_and_a_room_below_the_empty_tag_drops_that_message_and_older(self):
        # Derruba: mensagem vazia virando tag vazia, tag sem corpo que estoura o teto, mensagem mais velha sobrando depois da que não coube.
        hist = [("user", "U"), ("agent", "A"), ("user", "")]
        self.assertEqual(self.past(500, hist), "<user>U</user>\n<agent>A</agent>\n")
        empty_agent = len("<agent></agent>\n")
        self.assertEqual(self.past(empty_agent, hist), "")
        self.assertEqual(self.past(empty_agent + 1, hist), "<agent>A</agent>\n")
        self.assertEqual(self.past(empty_agent - 1, hist), "")

    def test_the_skills_language_is_a_setting_defaulting_to_english(self):
        # Cobre: AEGIS_SKILLS_LANGUAGE chega ao prompt de sistema; sem valor, English.
        # Derruba: idioma fixo no prompt, default errado.
        llm = FakeLLM()
        skills.intent("x", [], llm)
        self.assertIn("English", llm.calls[0][0][0]["content"])
        with mock.patch.object(skills, "setting", lambda name, default=None: "Portuguese"):
            skills.intent("x", [], llm)
        self.assertIn("Portuguese", llm.calls[1][0][0]["content"])
        self.assertNotIn("English", llm.calls[1][0][0]["content"])


class Suggest(Turn):
    def test_the_history_reaches_the_intent_prompt(self):
        # Derruba: suggest passando [] ou o texto no lugar do histórico para o intent.
        llm = FakeLLM()
        self.suggest(llm, history=[("user", "U1"), ("agent", "A1")])
        self.assertIn("<history>\n<user>U1</user>\n<agent>A1</agent>\n</history>", llm.calls[0][0][-1]["content"])

    def test_intent_decides_the_query_not_the_request(self):
        # Cobre: com intent, a consulta é a linha do modelo; o contexto nomeia a melhor skill e manda usar skill_view.
        # Derruba: consulta = texto do pedido (voltaria `speech`), top sem ordenar, contexto sem skill_view.
        out = self.suggest(FakeLLM())
        self.assertIn("review", out)
        self.assertIn("skill_view", out)
        self.assertNotIn("speech", out)
        (ev,) = self.events()
        self.assertEqual(ev["q"], "intent")
        self.assertEqual(ev["top"][0][0], "review")
        self.assertEqual(sorted(n for n, _ in ev["top"]), ["lint", "pr-helper", "review"])

    def test_audit_has_session_turn_mode_scores_latency_and_never_the_request(self):
        # Cobre: s, t, q, mode, top [[nome, score>0]], ms inteiro; nenhum trecho do pedido nem da linha de intent.
        # Derruba: texto do pedido gravado, campos faltando, score zero na lista.
        self.suggest(FakeLLM("code review SEGREDO-DA-INTENT"), text=REQUEST + " " + "SEGREDOXYZ-2")
        (ev,) = self.events()
        self.assertEqual((ev["s"], ev["t"], ev["mode"]), ("sess", "turn", "on"))
        self.assertIsInstance(ev["ms"], int)
        self.assertGreaterEqual(ev["ms"], 0)
        self.assertTrue(all(isinstance(s, float) and s > 0 for _, s in ev["top"]))
        self.assertNotIn("SEGREDOXYZ", self.raw_audit())
        self.assertNotIn("SEGREDO-DA-INTENT", self.raw_audit())

    def test_at_most_three_names_each_above_zero(self):
        # Cobre: top 3 mesmo com mais candidatas; nada com score 0 (`speech` não casa com a consulta).
        # Derruba: k diferente de 3, score 0 listado.
        rows = REVIEWS + [row("extra", "code review pull request code review")]
        self.catalog_mock.return_value = rows
        out = self.suggest(FakeLLM())
        (ev,) = self.events()
        self.assertEqual(len(ev["top"]), 3)
        self.assertNotIn("speech", [n for n, _ in ev["top"]])

    def test_no_match_returns_none_in_on_and_still_audits(self):
        # Cobre: modo on sem nenhuma skill acima de zero não injeta contexto; a auditoria registra top vazio.
        # Derruba: contexto "Skills that may apply: ." para lista vazia.
        self.assertIsNone(self.suggest(FakeLLM("zzzz qqqq")))
        (ev,) = self.events()
        self.assertEqual(ev["top"], [])

    def test_shadow_audits_and_returns_nothing(self):
        # Cobre: shadow grava o evento e não devolve contexto.
        # Derruba: shadow injetando contexto, ou não auditando.
        self.assertIsNone(self.suggest(FakeLLM(), mode="shadow"))
        (ev,) = self.events()
        self.assertEqual((ev["mode"], ev["q"]), ("shadow", "intent"))
        self.assertEqual(ev["top"][0][0], "review")

    def test_llm_comes_from_the_module_when_not_passed(self):
        # Cobre: register() põe ctx.llm em skills.LLM e suggest o usa por padrão.
        # Derruba: `llm or LLM` perdido (sempre fallback).
        with mock.patch.object(skills, "LLM", FakeLLM()):
            out = skills.suggest(REQUEST, "", "sess", "turn", "on")
        self.assertIn("review", out)
        self.assertEqual(self.events()[0]["q"], "intent")


class Fallback(Turn):
    REQUEST = "deploy kubernetes"

    def check(self, llm):
        start = time.monotonic()
        out = self.suggest(llm, text=self.REQUEST)
        self.assertLess(time.monotonic() - start, 4.5)
        (ev,) = self.events()
        self.assertEqual(ev["q"], "fallback")
        self.assertEqual([n for n, _ in ev["top"]], ["deploy"])      # BM25 sobre o pedido como escrito
        self.assertIn("deploy", out)

    def setUp(self):
        super().setUp()
        self.catalog_mock.return_value = THREE

    def test_model_error(self):
        # Derruba: exceção do modelo derrubando o turno, ou auditada como intent.
        self.check(FakeLLM(RuntimeError("boom")))

    def test_empty_line(self):
        # Derruba: linha vazia virando consulta (nenhum resultado) em vez de cair no pedido.
        self.check(FakeLLM(""))

    def test_no_llm_at_all(self):
        # Derruba: llm None quebrando o turno (profile sem ctx.llm).
        self.check(None)

    def test_a_model_slower_than_the_budget(self):
        # Cobre: modelo que passa de 4 s; o turno volta em ~4 s, não em 5.
        # Derruba: result() sem timeout (espera o modelo), orçamento maior que 4,5 s.
        self.check(FakeLLM(lambda: (self.release.wait(5), types.SimpleNamespace(text=INTENT))[1]))

    def test_the_request_is_cut_at_500_chars_in_the_fallback(self):
        # Cobre: o fallback usa só os primeiros 500 caracteres do pedido.
        # Derruba: pedido inteiro como consulta (acharia `deploy` no fim).
        self.catalog_mock.return_value = THREE
        out = self.suggest(FakeLLM(""), text="x" * 500 + " deploy")
        self.assertIsNone(out)
        self.assertEqual(self.events()[0]["top"], [])

    def test_without_a_model_in_the_module_no_model_is_called(self):
        # Cobre: skills.LLM None (register sem skills_model) -> suggest não chama modelo, BM25 sobre o pedido, q="fallback".
        # Derruba: intent submetido com LLM None, q="intent" no audit, consulta que não é o texto do pedido.
        with mock.patch.object(skills, "LLM", None), mock.patch.object(skills, "intent") as intent:
            out = skills.suggest(self.REQUEST, [], "sess", "turn", "on")
        intent.assert_not_called()
        (ev,) = self.events()
        self.assertEqual(ev["q"], "fallback")
        self.assertEqual([n for n, _ in ev["top"]], ["deploy"])
        self.assertIn("deploy", out)

    def test_without_a_model_in_the_module_the_request_is_cut_at_500_chars(self):
        # Derruba: o corte de 500 caracteres valendo só quando um modelo respondeu vazio.
        with mock.patch.object(skills, "LLM", None):
            out = skills.suggest("x" * 500 + " deploy", [], "sess", "turn", "on")
        self.assertIsNone(out)
        self.assertEqual(self.events()[0]["top"], [])


class PreLlmCall(Turn):
    def call(self, text=REQUEST, session="s", history=None):
        return plugin.pre_llm_call(user_message=text, session_id=session, turn_id="t",
                                   conversation_history=history)

    def setUp(self):
        super().setUp()
        p = mock.patch.object(skills, "LLM", FakeLLM())
        p.start()
        self.addCleanup(p.stop)

    def test_skills_is_a_feature_with_the_usual_modes(self):
        # Cobre: `skills` em FEATURES (status, shadow-off) e aceito como off/shadow/on.
        # Derruba: feature fora de FEATURES (/aegis-shadow-off não a desliga).
        self.assertIn("skills", plugin.FEATURES)
        for value in ("off", "shadow", "on"):
            switches.set_mode("skills", value)
            self.assertEqual(switches.mode("skills"), value)
        plugin.cmd_shadow_off()
        self.assertEqual(switches.mode("skills"), "off")

    def test_off_never_touches_the_catalog_or_the_model(self):
        # Cobre: padrão é off; nada de catálogo, modelo nem auditoria.
        # Derruba: suggest chamado antes de olhar o modo.
        self.assertIsNone(self.call())
        self.catalog_mock.assert_not_called()
        self.assertEqual(skills.LLM.calls, [])
        self.assertEqual(self.events(), [])

    def test_on_returns_the_context_and_shadow_only_audits(self):
        # Cobre: on injeta {"context": ...}; shadow (inclusive vindo da config do perfil) só audita.
        switches.set_mode("skills", "on")
        out = self.call()
        self.assertIn("review", out["context"])
        self.assertIn("skill_view", out["context"])
        switches.set_mode("skills", "shadow")
        self.assertIsNone(self.call())
        self.assertEqual([e["mode"] for e in self.events()], ["on", "shadow"])
        switches.reset()
        switches.configure(lambda: {"skills": "shadow"})
        self.assertIsNone(self.call())
        self.assertEqual(self.events()[-1]["mode"], "shadow")

    def test_runtime_notices_and_empty_messages_are_not_requests(self):
        # Cobre: aviso do runtime e mensagem vazia não consultam nada.
        # Derruba: suggest antes do filtro de _RUNTIME_NOTICE.
        switches.set_mode("skills", "on")
        for text in ("[agent-mesh] helper-bot (helper-bot-1) done after 3m, 1 run(s).", "   ", ""):
            self.assertIsNone(self.call(text))
        self.catalog_mock.assert_not_called()
        self.assertEqual(skills.LLM.calls, [])

    def history_sent(self, history, session="h"):
        switches.set_mode("skills", "on")
        n = len(skills.LLM.calls)
        self.call(session=session, history=history)
        user = skills.LLM.calls[n][0][-1]["content"]
        return user.split("<history>\n")[1].split("</history>")[0]

    def test_history_is_the_last_two_exchanges_oldest_first_and_reads_content_blocks(self):
        # Derruba: pegar só a última resposta, mais de 2 trocas, ordem invertida, content em blocos virando "".
        h = [{"role": "user", "content": "U0"}, {"role": "assistant", "content": "A0"},
             {"role": "user", "content": "U1"}, {"role": "assistant", "content": [{"type": "text", "text": "A1"}]},
             {"role": "user", "content": "U2"}, {"role": "assistant", "content": "A2"},
             {"role": "user", "content": "ATUAL"}]
        self.assertEqual(self.history_sent(h), "<user>U1</user>\n<agent>A1</agent>\n<user>U2</user>\n<agent>A2</agent>\n")

    def test_the_current_request_is_dropped_only_when_it_is_the_last_user_message(self):
        # Derruba: pedido atual repetido no histórico; descartar a última mensagem mesmo sendo assistant.
        self.assertEqual(self.history_sent([{"role": "user", "content": "U1"}, {"role": "assistant", "content": "A1"},
                                            {"role": "user", "content": REQUEST}]),
                         "<user>U1</user>\n<agent>A1</agent>\n")
        self.assertEqual(self.history_sent([{"role": "user", "content": "U1"}, {"role": "assistant", "content": "A1"}],
                                           session="h2"), "<user>U1</user>\n<agent>A1</agent>\n")

    def test_tool_turns_empty_assistant_and_runtime_notices_are_skipped(self):
        # Derruba: role tool no histórico, assistant só com tool_calls, aviso do runtime contado como troca.
        h = [{"role": "user", "content": "U1"},
             {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
             {"role": "tool", "content": "TOOLOUT"},
             {"role": "assistant", "content": "A1"},
             {"role": "user", "content": "[agent-mesh] bot done after 3m"},
             {"role": "user", "content": "[IMPORTANT: background process finished]"},
             {"role": "user", "content": "ATUAL"}]
        self.assertEqual(self.history_sent(h), "<user>U1</user>\n<agent>A1</agent>\n")
        h = [{"role": "user", "content": "U1"}, {"role": "assistant", "content": "A1"},
             {"role": "user", "content": "U2"}, {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
             {"role": "tool", "content": "TOOLOUT"}, {"role": "user", "content": "ATUAL"}]
        self.assertEqual(self.history_sent(h, session="h2"), "<user>U1</user>\n<agent>A1</agent>\n<user>U2</user>\n")
        h = [{"role": "user", "content": "U1"}, {"role": "assistant", "content": "FINAL"},
             {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]}, {"role": "user", "content": "ATUAL"}]
        self.assertEqual(self.history_sent(h, session="h3"), "<user>U1</user>\n<agent>FINAL</agent>\n")

    def test_the_reply_to_a_runtime_notice_leaves_with_it(self):
        # Derruba: "resp aviso" no lugar de "final A"; aviso sem resposta apagando a resposta final anterior.
        m = lambda r, c: {"role": r, "content": c}
        h = [m("user", "pede A"), m("assistant", "final A"), m("user", "[System: aviso]"),
             m("assistant", "resp aviso"), m("user", "pede B"), m("assistant", "final B"), m("user", "ATUAL")]
        self.assertEqual(self.history_sent(h), "<user>pede A</user>\n<agent>final A</agent>\n"
                                               "<user>pede B</user>\n<agent>final B</agent>\n")
        h = [m("user", "pede A"), m("assistant", "final A"), m("user", "[System: aviso]"), m("user", "ATUAL")]
        self.assertEqual(self.history_sent(h, session="h2"), "<user>pede A</user>\n<agent>final A</agent>\n")
        h = [m("user", "pede A"), m("assistant", "final A"), m("user", "[System: aviso]"),
             m("user", "pede B"), m("user", "ATUAL")]
        self.assertEqual(self.history_sent(h, session="h3"), "<user>pede A</user>\n<agent>final A</agent>\n<user>pede B</user>\n")

    def test_between_two_assistant_messages_only_the_last_one_stays(self):
        # Derruba: a narração entre ferramentas entrando no histórico, ficar com a primeira em vez da última.
        h = [{"role": "user", "content": "U1"}, {"role": "assistant", "content": "NARRACAO"},
             {"role": "tool", "content": "x"}, {"role": "assistant", "content": "FINAL"},
             {"role": "user", "content": "ATUAL"}]
        self.assertEqual(self.history_sent(h), "<user>U1</user>\n<agent>FINAL</agent>\n")

    def test_fewer_than_two_exchanges_and_no_history_do_not_fail(self):
        # Derruba: IndexError/None em history curto, vazio ou None.
        self.assertEqual(self.history_sent([{"role": "user", "content": "ATUAL"}], session="a"), "")
        self.assertEqual(self.history_sent([], session="b"), "")
        self.assertEqual(self.history_sent(None, session="c"), "")
        self.assertEqual(self.history_sent([{"role": "assistant", "content": "A1"}, {"role": "user", "content": "X"}],
                                           session="d"), "<agent>A1</agent>\n")

    def test_a_broken_catalog_leaves_the_research_advice_unchanged(self):
        # Cobre: o seletor nunca derruba o turno e não toca o conselho de pesquisa; auditoria registra o erro.
        # Derruba: exceção de catalog subindo, conselho perdido, `parts` com None virando "None".
        answers = mock.patch.multiple(plugin.research, needs_source=lambda text, **k: (0.97, 0.0))
        switches.set_mode("research", "on")
        with answers:
            baseline = self.call(session="a")      # skills ainda off: só o conselho de pesquisa
        self.assertIn("Do not answer from memory", baseline["context"])
        switches.set_mode("skills", "on")
        self.catalog_mock.side_effect = RuntimeError("catalog down")
        with answers:
            out = self.call(session="b")
        self.assertEqual(out, baseline)
        self.assertEqual(self.events()[-1]["ev"], "error")
        self.assertNotIn("SEGREDOXYZ", self.raw_audit())

    def test_the_advice_and_the_suggestion_are_joined(self):
        # Cobre: pesquisa e skills no mesmo contexto, pesquisa primeiro.
        # Derruba: uma sobrescrevendo a outra.
        switches.set_mode("research", "on")
        switches.set_mode("skills", "on")
        with mock.patch.multiple(plugin.research, needs_source=lambda text, **k: (0.97, 0.0)):
            out = self.call()
        ctx = out["context"]
        self.assertLess(ctx.index("Do not answer from memory"), ctx.index("review"))


class Register(unittest.TestCase):
    _SEM = object()     # ctx sem get_config

    def setUp(self):
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.addCleanup(switches.configure, None)
        self.addCleanup(setattr, skills, "LLM", skills.LLM)

    def ctx(self, model=_SEM):
        """ctx de register(): `model` é o que get_config("skills_model") devolve; sem get_config quando ausente."""
        ctx = types.SimpleNamespace(register_hook=lambda name, fn: None, llm=object(),
                                    register_auxiliary_task=mock.Mock())
        if model is not self._SEM:
            ctx.get_config = lambda key: model if key == "skills_model" else None
        return ctx

    def test_register_pins_the_aux_task_and_hands_over_llm(self):
        # Cobre: com skills_model, a tarefa aegis_skill_intent recebe defaults={"model": <modelo sem espaços>} e skills.LLM = ctx.llm.
        # Derruba: defaults sem o modelo, nome de tarefa trocado, LLM não atribuído (sempre fallback em produção).
        for model in ("claude-haiku-5-5", "  claude-haiku-5-5  "):
            with self.subTest(model=model):
                ctx = self.ctx(model)
                plugin.register(ctx)
                args, kwargs = ctx.register_auxiliary_task.call_args
                self.assertEqual(args[0], "aegis_skill_intent")
                self.assertEqual(kwargs["defaults"], {"model": "claude-haiku-5-5"})
                self.assertIs(skills.LLM, ctx.llm)

    def test_without_a_model_the_task_has_no_defaults_and_no_llm(self):
        # Cobre: ctx sem get_config, ou com None, "", "   " ou valor que não é string -> defaults=None e skills.LLM None.
        # Derruba: defaults com modelo vazio, LLM entregue sem modelo configurado.
        for label, ctx in (("sem get_config", self.ctx()), ("None", self.ctx(None)), ("vazio", self.ctx("")),
                           ("espaços", self.ctx("   ")), ("número", self.ctx(123)),
                           ("lista", self.ctx(["claude-haiku-5-5"]))):
            with self.subTest(model=label):
                plugin.register(ctx)
                args, kwargs = ctx.register_auxiliary_task.call_args
                self.assertEqual(args[0], "aegis_skill_intent")
                self.assertIsNone(kwargs["defaults"])
                self.assertIsNone(skills.LLM)

    def test_an_older_hermes_without_the_aux_api_still_registers(self):
        # Cobre: ctx sem register_auxiliary_task nem llm não quebra o register (hasattr/getattr).
        # Derruba: chamada direta a ctx.register_auxiliary_task / ctx.llm.
        hooks = {}
        ctx = types.SimpleNamespace(register_hook=lambda name, fn: hooks.__setitem__(name, fn))
        self.addCleanup(setattr, skills, "LLM", skills.LLM)
        plugin.register(ctx)
        self.assertIn("pre_llm_call", hooks)
        self.assertIsNone(skills.LLM)

    def test_the_manifest_lists_the_language_setting(self):
        # Cobre: AEGIS_SKILLS_LANGUAGE em optional_env com default English.
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text()
        self.assertIn("AEGIS_SKILLS_LANGUAGE", text)
        self.assertIn('default: "English"', text)

    def test_the_manifest_requires_the_skills_model(self):
        # Cobre: config_schema.skills_model com type: str e required: true.
        # Derruba: campo fora do config_schema, tipo trocado, required falso ou ausente.
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text()
        self.assertIn("config_schema:", text)
        block = text.split("config_schema:", 1)[1]
        self.assertIn("skills_model:", block)
        field = []
        for ln in block.split("skills_model:", 1)[1].splitlines():
            if ln.strip() and not ln.startswith("    "):     # outro campo do config_schema
                break
            field.append(ln.strip())
        self.assertIn("type: str", field)
        self.assertIn("required: true", field)


if __name__ == "__main__":
    unittest.main()
