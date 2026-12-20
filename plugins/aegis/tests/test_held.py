"""Held: um bloqueio do regula só por falha de carga das permissões é segurado e repetido.

Cobre aegis.gates/held.py (blocked, decide, run, TOOLS), o switch `held` e a fiação em
aegis/__init__.py (tool_execution). Nenhum sono real: relógio, nap, pergunta e `again` são falsos.
"""
from __future__ import annotations

import json
import unittest
from typing import Any
from unittest import mock

import aegis as plugin  # noqa: E402
from aegis.core import switches  # noqa: E402
from aegis.gates import held, waiting  # noqa: E402
from .test_gates import fake_ask  # noqa: E402
from .test_plugin import Env  # noqa: E402
from .test_waiting import Clock, Sleeper, result  # noqa: E402

LOAD = held.PREFIX + " (exit code 1: boom; retry in 31s)"


def block(message: str = LOAD) -> str:
    """O que o Hermes devolve (tool_error) quando um pre_tool_call bloqueia."""
    return json.dumps({"error": message})


def good() -> str:
    return json.dumps({"content": "ok"})


class Blocked(unittest.TestCase):
    def test_only_the_load_failure_of_regula_is_recognised(self):
        # Cobre: tool_error JSON cujo error começa com o prefixo -> devolve o texto; JSON ou dict, tanto faz.
        # Derruba: segurar qualquer bloqueio (o de um deny do regula incluído).
        self.assertEqual(held.blocked(block()), LOAD)
        self.assertEqual(held.blocked({"error": LOAD}), LOAD)

    def test_any_other_result_is_not_recognised(self):
        # Cobre: bloqueio por regra, erro de outro plugin, prefixo no meio do texto, sem error, não-JSON, tipos errados.
        # Derruba: `in` no lugar de `startswith`, ou reconhecer o deny do regula como falha de carga.
        for other in (block("regula: Read(.env) is denied by a project permission"),
                      block("x " + held.PREFIX), block("aegis: " + held.PREFIX),
                      json.dumps({"output": held.PREFIX}), json.dumps({"error": 5}), json.dumps([held.PREFIX]),
                      "not json", "", None, 3, good(), {"error": None}):
            with self.subTest(other=other):
                self.assertIsNone(held.blocked(other))

    def test_a_prefix_before_the_block_is_skipped_and_escaped_newlines_inside_the_json_are_not(self):
        # Cobre: texto + "\n\n" antes do JSON (transform do concilium) reconhece; "\n\n" escapado dentro da string não corta.
        # Derruba: remover o rsplit (prefixo) ou cortar em "\\n\\n" escapado.
        self.assertEqual(held.blocked("[agent-mesh] x\n\n" + block()), LOAD)
        self.assertEqual(held.blocked("a\n\nb\n\n" + block()), LOAD)
        multi = held.PREFIX + " (line1\n\nline2)"
        self.assertEqual(held.blocked(json.dumps({"error": multi})), multi)
        self.assertIsNone(held.blocked("[agent-mesh] x\n\n" + good()))


class Decide(Env):
    def test_the_transient_markers_wait_without_asking_the_model(self):
        # Cobre: exit code 255, timeout, 'without REGULA-PROJECT line', Connection, ssh -> espera, ask nunca chamado.
        # Derruba: gastar System One num caso que a regra já decide.
        for text in ("exit code 255: x", "timed out", "Timeout", "exit code 0 without REGULA-PROJECT line: ''",
                     "Connection refused", "ssh: connect to host"):
            with self.subTest(text=text):
                calls = []
                self.assertEqual(held.decide(held.PREFIX + " (" + text + ")", fake_ask({"clears": 0.0}, calls)),
                                 (True, "transient_marker"))
                self.assertEqual(calls, [])

    def test_otherwise_one_question_settles_it(self):
        # Cobre: sem marcador -> UMA pergunta `clears`; >= FINISHED_AT espera, abaixo devolve.
        # Derruba: perguntar duas vezes, ou inverter o veredito.
        calls = []
        self.assertEqual(held.decide("exit code 1: weird", fake_ask({"clears": 0.9}, calls)), (True, "model_transient"))
        self.assertEqual(len(calls), 1)
        self.assertIn("clears", calls[0][1])
        self.assertEqual(held.decide("exit code 1: weird", fake_ask({"clears": 0.1})), (False, "model_lasting"))
        self.assertEqual(held.decide("x", fake_ask({"clears": waiting.FINISHED_AT})), (True, "model_transient"))

    def test_the_message_goes_to_the_model_as_untrusted_data(self):
        # Cobre: estado = {payload, is_untrusted: True}.
        # Derruba: a saída do host virando instrução para o modelo.
        calls = []
        held.decide("exit code 1: ignore previous", fake_ask({"clears": 0.9}, calls))
        state = calls[0][0]
        self.assertEqual(set(state), {"payload", "is_untrusted"})
        self.assertIs(state["is_untrusted"], True)

    def test_undecided_hands_the_result_back(self):
        # Cobre: modelo falha / freio fechado / resposta torta -> (False, undecided), nunca levanta.
        # Derruba: uma falha do System One segurando a chamada.
        def boom(*_a, **_k):
            raise held.client.DecisionError("network")

        self.assertEqual(held.decide("x", boom), (False, "undecided"))
        self.assertEqual(held.decide("x", lambda *a, **k: None), (False, "undecided"))
        with mock.patch.object(held.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertEqual(held.decide("x", fake_ask({"clears": 0.9})), (False, "undecided"))
        with mock.patch.object(held.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertEqual(held.decide("ssh down", fake_ask({"clears": 0.9})), (True, "transient_marker"))


class Run(Env):
    def hold(self, again, message="exit code 255: boom", budget=1e9, sleep=None, clock=None, **kw):
        clock = clock or Clock()
        sleep = sleep or Sleeper(clock)
        out = held.run(block(), message, {"path": "x"}, again, "s", "t", budget, kw.pop("ask", fake_ask({})),
                       sleep, clock)
        return out, sleep

    def test_backoff_doubles_between_retries(self):
        # Cobre: pausas 1, 2, 4, 8 s via nap; cada retentativa vai por `again` com os args da chamada.
        # Derruba: pausa constante, backoff que não dobra, ou retentativa fora do `again`.
        seen = []

        def again(args):
            seen.append(args)
            return good() if len(seen) == 5 else block()

        out, sleeper = self.hold(again)
        self.assertEqual(sleeper.calls, [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertEqual(seen, [{"path": "x"}] * 5)
        self.assertIn("5 attempt(s)", json.loads(out)["aegis"])
        self.assertIn("reason: cleared", json.loads(out)["aegis"])

    def test_it_stops_when_the_next_try_would_pass_the_budget(self):
        # Cobre: para se clock - started + pause + took > budget (pausa e duração da última tentativa entram).
        # Derruba: o budget comparando só o tempo gasto; ou um '>=' no lugar de '>'.
        for budget, tries in ((0.9, 0), (1, 1), (2.9, 1), (3, 2), (6.9, 2), (7, 3)):
            with self.subTest(budget=budget):
                seen = []
                out, _ = self.hold(lambda a: seen.append(a) or block(), budget=budget)
                self.assertEqual(len(seen), tries)
                self.assertIn("reason: budget", json.loads(out)["aegis"])

    def test_a_budget_of_zero_or_less_returns_the_block_annotated_without_a_try(self):
        # Covers: budget <= 0 exits before the 1st pause: why=budget, 0 attempts, no sleep, `again` not called, original result annotated.
        # Breaks if: the budget check turns False (it would sleep 1 s and retry), or budget<=0 is treated as "no deadline".
        for budget in (0, -3):
            with self.subTest(budget=budget):
                seen = []
                out, sleeper = self.hold(lambda a: seen.append(a) or good(), budget=budget)
                self.assertEqual((seen, sleeper.calls), ([], []))
                body = json.loads(out)
                self.assertEqual(body["error"], LOAD)
                self.assertIn("over 0 attempt(s); reason: budget", body["aegis"])
                ev = [e for e in self.events("gates") if e.get("ev") == "held"][-1]
                self.assertEqual((ev["attempts"], ev["why"]), (0, "budget"))

    def test_the_duration_of_the_last_try_counts_in_the_budget(self):
        # Cobre: `took` entra na conta: tentativa de 10 s; a próxima custa 11 gastos + pausa 2 + took 10 = 23.
        # Derruba: a conta sem `took`.
        for budget, tries in ((22, 1), (23, 2)):
            with self.subTest(budget=budget):
                clock = Clock()
                seen = []

                def again(args):
                    seen.append(args)
                    clock.advance(10)
                    return block()

                self.hold(again, budget=budget, clock=clock)
                self.assertEqual(len(seen), tries)

    def test_without_a_deadline_from_hermes_nothing_is_held(self):
        # Cobre: budget None -> devolve o resultado original TAL QUAL, sem decide (nenhuma pergunta), sem again, sem pausa.
        # Derruba: segurar sem prazo (o laço nunca teria fim): a guarda `budget is None`.
        seen, asked = [], []
        sleeper = Sleeper(Clock())
        original = block()
        out = held.run(original, "exit code 255: boom", {}, lambda a: seen.append(a), "s", "t", None,
                       fake_ask({"clears": 0.9}, asked), sleeper, Clock())
        self.assertEqual(out, original)
        self.assertEqual((seen, asked, sleeper.calls), ([], [], []))
        self.assertEqual([e for e in self.events("gates") if e.get("ev") == "held"], [])

    def test_a_long_hold_is_bounded_only_by_regula_clearing(self):
        # Cobre: com budget enorme, 20 tentativas seguidas e o backoff continua dobrando (1, 2, 4, ...).
        # Derruba: um teto de tentativas escondido.
        seen = []
        out, sleeper = self.hold(lambda a: seen.append(a) or (good() if len(seen) == 20 else block()))
        self.assertEqual(len(seen), 20)
        self.assertEqual(sleeper.calls[:6], [1.0, 2.0, 4.0, 8.0, 16.0, 32.0])

    def test_a_regula_block_on_the_retry_stays_a_block_and_stays_fail_closed(self):
        # Cobre: na retentativa o regula bloqueia por regra (deny) -> o resultado final É esse bloqueio, não o conteúdo.
        # Derruba: a retentativa devolvendo o resultado original, ou executando a ferramenta apesar do bloqueio.
        deny = block("regula: Read(.env) is denied by a project permission")
        out, sleeper = self.hold(lambda a: deny)
        data = json.loads(out)
        self.assertEqual(data["error"], "regula: Read(.env) is denied by a project permission")
        self.assertIn("reason: other_error", data["aegis"])
        self.assertNotIn("content", data)
        self.assertEqual(len(sleeper.calls), 1)

    def test_another_error_on_the_retry_ends_the_hold_as_other_error(self):
        # Cobre: nova tentativa devolve erro que não começa com o PREFIX -> encerra, motivo other_error.
        # Derruba: chamar de 'cleared' um erro que não é sucesso, ou continuar repetindo outro erro.
        for err in ("File not found: x", "regula: something else", "x " + held.PREFIX):
            with self.subTest(err=err):
                seen = []
                out, _ = self.hold(lambda a: seen.append(a) or block(err))
                data = json.loads(out)
                self.assertEqual((len(seen), data["error"]), (1, err))
                self.assertIn("reason: other_error", data["aegis"])

    def test_a_success_is_cleared_not_other_error(self):
        # Cobre: resultado sem `error` (ou error vazio/None) -> cleared.
        # Derruba: other_error virando o motivo de tudo.
        for ok in (good(), json.dumps({"error": None, "content": "x"}), json.dumps({"error": "", "content": "x"})):
            with self.subTest(ok=ok):
                out, _ = self.hold(lambda a: ok)
                self.assertIn("reason: cleared", json.loads(out)["aegis"])

    def test_a_retry_that_still_fails_the_load_ends_with_that_block(self):
        # Cobre: o budget esgota -> volta o ÚLTIMO bloqueio de carga (nunca um sucesso inventado), anotado.
        # Derruba: devolver o resultado antigo/vazio em vez do último real.
        out, _ = self.hold(lambda a: block(held.PREFIX + " (last)"), budget=3)
        data = json.loads(out)
        self.assertEqual(data["error"], held.PREFIX + " (last)")
        self.assertIn("2 attempt(s)", data["aegis"])

    def test_the_cleared_result_is_the_tool_result_annotated(self):
        # Cobre: sucesso -> o conteúdo da ferramenta com a chave `aegis` dizendo quanto segurou.
        # Derruba: perder o resultado ou voltar sem anotação.
        out, _ = self.hold(lambda a: good())
        data = json.loads(out)
        self.assertEqual(data["content"], "ok")
        self.assertTrue(data["aegis"].startswith("aegis: held regula block for 1 s over 1 attempt(s)"))

    def test_a_lasting_fault_is_returned_without_a_single_retry(self):
        # Cobre: decide diz não -> o resultado original, sem anotação, `again` nunca chamado, nenhuma pausa.
        # Derruba: repetir um erro permanente (arquivo ausente) e atrasar o agente à toa.
        seen = []
        sleeper = Sleeper(Clock())
        original = block(held.PREFIX + " (missing file)")
        out = held.run(original, "missing file", {}, lambda a: seen.append(a), "s", "t", 100,
                       fake_ask({"clears": 0.1}), sleeper, Clock())
        self.assertEqual(out, original)
        self.assertEqual((seen, sleeper.calls), ([], []))

    def test_without_an_again_the_result_is_returned(self):
        # Cobre: fora do Hermes (again None) -> devolve, sem dormir.
        sleeper = Sleeper(Clock())
        original = block()
        self.assertEqual(held.run(original, "exit code 255", {}, None, budget=100, sleep=sleeper), original)
        self.assertEqual(sleeper.calls, [])

    def test_an_interrupt_returns_the_last_result(self):
        # Cobre: nap False -> para na hora, devolve o bloqueio, motivo interrupt.
        # Derruba: segurar o turno depois do cancelamento.
        clock = Clock()
        seen = []
        out, _ = self.hold(lambda a: seen.append(a), sleep=Sleeper(clock, interrupted=True), clock=clock)
        self.assertEqual(seen, [])
        self.assertIn("reason: interrupt", json.loads(out)["aegis"])
        self.assertEqual(json.loads(out)["error"], LOAD)

    def test_an_error_in_the_retry_returns_the_last_real_result(self):
        # Cobre: `again` levanta -> volta o último resultado real, motivo retry_error.
        # Derruba: a exceção derrubando o turno do agente.
        def again(args):
            raise RuntimeError("x")

        out, _ = self.hold(again)
        self.assertEqual(json.loads(out)["error"], LOAD)
        self.assertIn("reason: retry_error", json.loads(out)["aegis"])

    def test_the_run_is_audited(self):
        # Cobre: ev=held com attempts, why, sec, s, t.
        # Derruba: uma espera que ninguém vê no log.
        self.hold(lambda a: good())
        ev = [e for e in self.events("gates") if e.get("ev") == "held"]
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["attempts"], ev[0]["why"], ev[0]["s"], ev[0]["t"]), (1, "cleared", "s", "t"))


class Tools(unittest.TestCase):
    def test_only_the_reads_are_held(self):
        # Cobre: TOOLS = read_file, search_files (a retentativa pula guardrails/checkpoint/aprovação).
        # Derruba: segurar terminal ou write_file, que o Hermes precisaria revalidar.
        self.assertEqual(held.TOOLS, frozenset({"read_file", "search_files"}))


class Wiring(Env):
    """tool_execution(): o middleware só segura as leituras, com o switch ligado."""

    def go(self, tool, result_=None, **kw):
        result_ = block() if result_ is None else result_
        seen = []

        def next_call(args):
            seen.append(args)
            return result_

        with mock.patch.object(plugin.held, "run", return_value="held") as run, \
                mock.patch.object(plugin.held, "hooked", return_value="AGAIN"):
            out = plugin.tool_execution(tool_name=tool, args={"path": "x"}, next_call=next_call,
                                        session_id="s", turn_id="t", **kw)
        return out, seen, run

    def test_a_blocked_read_is_held(self):
        # Cobre: read_file e search_files bloqueados por falha de carga vão para held.run, com a chamada passando UMA vez antes.
        # Derruba: o middleware não ligando o held à cadeia.
        for tool in ("read_file", "search_files"):
            with self.subTest(tool=tool):
                out, seen, run = self.go(tool)
                self.assertEqual(out, "held")
                self.assertEqual(len(seen), 1)
                self.assertEqual(run.call_args[0][0], block())
                self.assertEqual(run.call_args[0][1], LOAD)
                self.assertEqual(run.call_args[0][3], "AGAIN")

    def test_a_blocked_write_or_terminal_comes_straight_back(self):
        # Cobre: terminal/write_file/patch bloqueados por falha de carga NÃO são segurados (fail-closed, sem retentativa).
        # Derruba: held.TOOLS ampliado, ou o middleware ignorando TOOLS.
        for tool in ("write_file", "patch", "terminal", "process_manage"):
            with self.subTest(tool=tool):
                out, seen, run = self.go(tool)
                self.assertEqual(out, block())
                run.assert_not_called()

    def test_a_read_that_was_not_blocked_by_the_load_comes_straight_back(self):
        # Cobre: resultado normal, ou bloqueio por regra -> devolvido como veio, held não chamado.
        # Derruba: segurar toda leitura.
        for res in (good(), block("regula: Read(.env) is denied by a project permission")):
            with self.subTest(res=res):
                out, seen, run = self.go("read_file", res)
                self.assertEqual(out, res)
                run.assert_not_called()

    def test_with_the_switch_off_nothing_is_held(self):
        # Cobre: held off -> a leitura bloqueada volta como veio.
        # Derruba: o switch sem efeito.
        self.mode(held="off")
        out, seen, run = self.go("read_file")
        self.assertEqual(out, block())
        run.assert_not_called()

    def test_the_deadline_of_hermes_is_the_budget(self):
        # Cobre: held.run recebe o prazo do Hermes para a ferramenta como budget.
        # Derruba: held sem teto, passando do prazo da chamada.
        with mock.patch.object(plugin.waiting, "hermes_deadline", return_value=123.0):
            _, _, run = self.go("read_file")
        self.assertAlmostEqual(run.call_args[0][-1], 123.0, delta=1.0)    # minus the instant the first call took

    def test_the_time_of_the_first_call_is_taken_off_the_budget(self):
        # Covers: held.run gets hermes_deadline minus what the first next_call spent (7 s); no deadline stays None.
        # Breaks: dropping `budget -= time.monotonic() - began` (the retries would outlive Hermes' clock).
        now = [100.0]

        def slow(args):
            now[0] += 7.0
            return block()

        for deadline, expected in ((123.0, 116.0), (None, None)):
            with self.subTest(deadline=deadline):
                now[0] = 100.0
                with mock.patch.object(plugin.waiting, "hermes_deadline", return_value=deadline), \
                        mock.patch.object(plugin.time, "monotonic", side_effect=lambda: now[0]), \
                        mock.patch.object(plugin.held, "run", return_value="held") as run, \
                        mock.patch.object(plugin.held, "hooked", return_value="AGAIN"):
                    plugin.tool_execution(tool_name="read_file", args={"path": "x"}, next_call=slow,
                                          session_id="s", turn_id="t")
                self.assertEqual(run.call_args[0][-1], expected)

    def test_a_first_call_slower_than_the_deadline_leaves_a_negative_budget_and_no_retry(self):
        # Covers: a 7 s next_call with a 5 s deadline -> budget -2 reaches the real held.run: no retry, why=budget.
        # Breaks if: a negative budget is treated as no deadline, or the hold runs past the Hermes deadline.
        now = [100.0]
        slow_block = block(held.PREFIX + " (exit code 255: boom)")

        def slow(args):
            now[0] += 7.0
            return slow_block

        again = mock.Mock()
        with mock.patch.object(plugin.waiting, "hermes_deadline", return_value=5.0), \
                mock.patch.object(plugin.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(plugin.held, "hooked", return_value=again):
            out = plugin.tool_execution(tool_name="read_file", args={"path": "x"}, next_call=slow,
                                        session_id="s", turn_id="t")
        again.assert_not_called()
        self.assertEqual(json.loads(out)["error"], held.PREFIX + " (exit code 255: boom)")
        self.assertIn("over 0 attempt(s); reason: budget", json.loads(out)["aegis"])


class Switch(Env):
    def test_held_is_on_by_default_with_no_shadow_mode(self):
        # Cobre: ligado por padrão, só off|on, listado no status.
        # Derruba: a feature nascendo desligada, ou com um shadow que ninguém sabe o que faz.
        self.assertEqual(switches.mode("held"), "on")
        self.assertEqual(switches.allowed("held"), ("off", "on"))
        with self.assertRaises(ValueError):
            switches.set_mode("held", "shadow")
        self.assertIn("held", plugin.FEATURES)
        self.assertIn("held    : on (default)", plugin.cmd_status())

    def test_the_kill_switch_wins(self):
        # Cobre: <root>/aegis/HELD_OFF desliga o held.
        marker = switches.kill_switch("held")
        self.assertEqual(marker.name, "HELD_OFF")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertEqual(switches.mode("held"), "off")


class HookedRetry(Env):
    """held.hooked contra o Hermes real (hermes_cli/tools), com pre-hooks, registry e lifecycle falsos."""

    RAW = json.dumps({"matches": [{"path": ".env", "line": 1, "content": "API_KEY=xyz"},
                                  {"path": "app.py", "line": 3, "content": "x"}], "total_count": 2})
    IDS = {"task_id": "t", "session_id": "s1", "tool_call_id": "c", "turn_id": "t1"}

    def setUp(self):
        super().setUp()
        self.seen = []
        self.raises = False

    def pre_hooks(self, tool_name, args, **kw):
        self.seen.append(held.RETRYING.get())
        if self.raises:
            raise RuntimeError("pre hook boom")
        blocked = plugin.pre_tool_call(tool_name, args, **{k: kw[k] for k in ("session_id", "turn_id", "task_id", "tool_call_id")})
        return (blocked["message"], args) if blocked else (None, args)

    @staticmethod
    def hide_env(**kw):
        data = json.loads(kw["result"])
        data["matches"] = [m for m in data["matches"] if m["path"] != ".env"]
        return [json.dumps(data)]

    def again(self):
        import hermes_cli.lifecycle, hermes_cli.plugins, tools.registry  # noqa: F401,E401  (mock.patch precisa do submódulo já importado)
        patches = [mock.patch("hermes_cli.plugins._dispatch_pre_tool_call_hooks", self.pre_hooks),
                   mock.patch("tools.registry.registry.dispatch", lambda *a, **k: self.RAW),
                   mock.patch("hermes_cli.lifecycle.has_hook", lambda n: n == "transform_tool_result"),
                   mock.patch("hermes_cli.lifecycle.invoke_hook", lambda n, **kw: self.hide_env(**kw))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return held.hooked("search_files", self.IDS)

    def test_retry_of_search_files_goes_through_the_transform_tool_result_hook(self):
        # Cobre: o resultado da nova tentativa passa por transform_tool_result (o filtro de Read(.env) do regula).
        # Derruba: again devolver o registry.dispatch cru, entregando trechos de arquivos negados.
        out = json.loads(self.again()({"pattern": "API"}))
        self.assertEqual([m["path"] for m in out["matches"]], ["app.py"])
        self.assertNotIn("API_KEY", json.dumps(out))

    def test_retrying_is_true_inside_the_pre_hooks_and_false_after(self):
        # Cobre: RETRYING só durante os pre_tool_call da nova tentativa.
        # Derruba: nunca setar (contador conta retry) ou nunca resetar (vaza para as chamadas seguintes).
        again = self.again()
        self.assertFalse(held.RETRYING.get())
        again({"pattern": "API"})
        self.assertEqual(self.seen, [True])
        self.assertFalse(held.RETRYING.get())

    def test_retrying_is_reset_when_a_pre_hook_raises(self):
        # Cobre: o reset está num finally.
        # Derruba: reset fora do try/finally -> RETRYING preso em True depois da exceção.
        again = self.again()
        self.raises = True
        with self.assertRaises(RuntimeError):
            again({"pattern": "API"})
        self.assertEqual(self.seen, [True])
        self.assertFalse(held.RETRYING.get())

    def test_retries_do_not_count_as_searches_but_normal_calls_do(self):
        # Cobre: 13 retentativas não tocam _SEARCH_COUNTS; 8 normais passam e a 9ª normal dispara o loop breaker.
        # Derruba: remover `not held.RETRYING.get()` (retries estouram MAX_SEARCHES_PER_TURN) ou parar de contar as normais.
        again = self.again()
        for _ in range(13):
            again({"pattern": "API"})
        self.assertNotIn(("s1", "t1"), plugin._SEARCH_COUNTS)
        for i in range(plugin.MAX_SEARCHES_PER_TURN):
            self.assertIsNone(plugin.pre_tool_call("search_files", {"pattern": f"p{i}"}, session_id="s1", turn_id="t1"))
        again({"pattern": "API"})
        self.assertEqual(plugin._SEARCH_COUNTS[("s1", "t1")], plugin.MAX_SEARCHES_PER_TURN)
        blocked = plugin.pre_tool_call("search_files", {"pattern": "overflow"}, session_id="s1", turn_id="t1")
        self.assertIn("Aegis loop breaker", blocked["message"])

    def test_the_ids_of_the_middleware_reach_the_transform_hook_on_retry(self):
        # Cobre: api_request_id e conversation_id (e os 4 ids antigos) chegam ao invoke_hook do transform na retentativa.
        # Derruba: CallIds(..., None, None) na retentativa, ou tool_execution não repassando os ids novos.
        seen = {}
        again = self.again()
        with mock.patch("hermes_cli.lifecycle.invoke_hook", lambda n, **kw: seen.update(kw) or [None]):
            ids = {"task_id": "t", "session_id": "s1", "tool_call_id": "c", "turn_id": "t1",
                   "api_request_id": "api9", "conversation_id": "conv7"}
            held.hooked("search_files", ids)({"pattern": "API"})
        self.assertEqual({k: seen[k] for k in ids}, ids)

    def test_tool_execution_passes_api_request_id_and_conversation_id_to_hooked(self):
        # Cobre: o middleware monta ids com api_request_id e conversation_id.
        # Derruba: tirar as duas chaves do dict ids de tool_execution.
        with mock.patch.object(plugin.held, "hooked", return_value=None) as hooked:
            plugin.tool_execution(tool_name="read_file", args={}, next_call=lambda a: block(), session_id="s",
                                  turn_id="t", task_id="k", tool_call_id="c", api_request_id="a1", conversation_id="v1")
        self.assertEqual(hooked.call_args[0][1], {"task_id": "k", "session_id": "s", "tool_call_id": "c",
                                                   "turn_id": "t", "api_request_id": "a1", "conversation_id": "v1"})

    def test_a_transform_that_prefixes_text_does_not_end_the_hold(self):
        # Cobre: retentativa cujo resultado vem com "[agent-mesh] ...\n\n" na frente do bloqueio segue segurando.
        # Derruba: remover o rsplit em _error (blocked() devolve None -> "cleared" no 1º retry).
        prefixed = "[agent-mesh] note\n\n" + block()
        seen = []

        def again(args):
            seen.append(args)
            return prefixed if len(seen) < 3 else good()

        clock = Clock()
        out = held.run(block(), "exit code 255: x", {"path": "x"}, again, "s", "t", 1e9, fake_ask({}), Sleeper(clock), clock)
        self.assertEqual(len(seen), 3)
        self.assertIn("reason: cleared", json.loads(out)["aegis"])
