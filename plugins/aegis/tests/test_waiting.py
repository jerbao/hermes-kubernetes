"""Waiting: a espera por um ``sleep N; <checagem>`` acontece dentro do plugin, não numa rodada do modelo.

Cobre o gate (aegis.gates/waiting.py: plan, finished, decide, nap, run) e a fiação no plugin
(aegis/__init__.py: tool_execution, pre_tool_call, register). Nenhum sono real: sleep,
relógio, pergunta ao modelo e despacho entram como falsos; o HERMES_HOME é um tmpdir, nunca o real.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.core import client, limits, switches  # noqa: E402
from aegis.gates import audit, waiting  # noqa: E402
from .test_gates import fake_ask  # noqa: E402
from .test_plugin import Env  # noqa: E402


def result(output: str = "", exit_code: Any = 0) -> str:
    """O JSON que a camada de terminal devolve para uma checagem."""
    return json.dumps({"output": output, "exit_code": exit_code})


class Clock:
    """Um relógio falso: só anda quando alguém dorme."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Sleeper:
    """Um sleep falso: dorme no relógio, ou corta na hora (interrupt)."""

    def __init__(self, clock: Clock, interrupted: bool = False) -> None:
        self.clock = clock
        self.interrupted = interrupted
        self.calls: list = []

    def __call__(self, seconds: float) -> bool:
        self.calls.append(seconds)
        if self.interrupted:
            return False
        self.clock.advance(seconds)
        return True


class Plan(unittest.TestCase):
    """plan(): a forma que o agente escreve, e só ela."""

    def plan(self, command: str, **extra: Any) -> Any:
        return waiting.plan({"command": command, **extra})

    def test_it_takes_the_shape_the_agent_writes(self):
        # Cobre: `sleep N; <checagem>` vira um plano (segundos, checagem), com ; , && e quebra de linha.
        # Derruba: o gate ignorando o comando que ele existe para esperar.
        self.assertEqual(self.plan("sleep 120; tail f"), (120.0, "tail f"))
        self.assertEqual(self.plan("sleep 2m && ls"), (120.0, "ls"))
        self.assertEqual(self.plan("sleep 120\ntail f"), (120.0, "tail f"))
        self.assertEqual(self.plan("sleep 30; ls"), (30.0, "ls"))

    def test_it_leaves_the_other_calls_to_the_normal_chain(self):
        # Cobre: nada que não seja `sleep N; checagem` no começo é plano (background, curto, demais,
        # loop, checagem que é outra espera, sleep que não está no começo).
        # Derruba: o middleware taking over calls it should not own (e o polling recusando o resto).
        for command in ("sleep 20; tail f",                    # mais curto que 30 s
                        "sleep 400; tail f",                   # maior que o orçamento
                        "sleep 120; until test -f x; do sleep 5; done",
                        "sleep 120; while read l; do echo $l; done",
                        "sleep 120; for i in 1 2; do ls; done",
                        "sleep 120; sleep 60",                 # a checagem é outra espera longa
                        "echo a; sleep 120",                   # o sleep não é o primeiro comando
                        "echo a; sleep 120; tail f",           # o sleep não é o primeiro comando
                        "ls -la"):
            with self.subTest(command=command):
                self.assertIsNone(self.plan(command))
        self.assertIsNone(self.plan("sleep 120; tail f", background=True))

    def test_args_that_are_not_a_call_are_ignored(self):
        # Cobre: plan() nunca levanta, qualquer que seja o args.
        # Derruba: uma exceção no middleware derrubando o turno do agente.
        for args in (None, "sleep 120; ls", ["sleep 120; ls"], {}, {"command": 5}, {"command": None}, 42):
            with self.subTest(args=args):
                self.assertIsNone(waiting.plan(args))

    def test_a_wait_longer_than_the_budget_is_not_a_plan(self):
        # Cobre: o orçamento limita a espera que o plugin segura (300 s).
        # Derruba: o plugin segurando o turno do agente por mais tempo do que o Hermes aguenta.
        self.assertIsNone(waiting.plan({"command": "sleep 400; tail f"}))
        self.assertIsNone(waiting.plan({"command": "sleep 120; tail f"}, budget=60))


class Decide(Env):
    """decide(): as regras primeiro; o modelo só quando elas deixam em aberto."""

    def test_a_failed_check_ends_the_wait(self):
        # Cobre: exit_code diferente de 0 encerra a espera na hora.
        # Derruba: o plugin continuando a segurar o turno por causa de uma checagem que já falhou.
        self.assertEqual(waiting.decide("whatever", 1, None), (False, "exit_code"))
        self.assertEqual(waiting.decide("whatever", "1", None), (False, "exit_code"))

    def test_the_ending_words_end_the_wait(self):
        # Cobre: finished/done/failed/Traceback/'exit code' no texto encerram a espera.
        # Derruba: o plugin esperando por um job que já terminou.
        for output in ("job finished", "all done", "build failed", "Traceback (most recent call last):",
                       "process exited with exit code 1"):
            with self.subTest(output=output):
                self.assertEqual(waiting.decide(output, 0, None), (False, "marker"))

    def test_an_output_that_does_not_change_means_it_is_not_moving(self):
        # Cobre: a mesma saída duas vezes seguidas encerra a espera.
        # Derruba: o plugin reacordando a cada 2 min para ver exatamente a mesma coisa.
        self.assertEqual(waiting.decide("still going", 0, "still going"), (False, "stable"))

    def test_the_model_settles_what_the_rules_cannot(self):
        # Cobre: ambíguo -> o modelo decide; noul >= 0.5 = acabou, abaixo disso = ainda roda.
        # Derruba: o plugin parando cedo demais (ou esperando para sempre).
        self.assertEqual(waiting.decide("hmm", 0, None, fake_ask({"finished": 0.5})), (False, "model_done"))
        self.assertEqual(waiting.decide("hmm", 0, None, fake_ask({"finished": 0.9})), (False, "model_done"))
        self.assertEqual(waiting.decide("hmm", 0, None, fake_ask({"finished": 0.49})), (True, "running"))

    def test_it_fails_open_when_the_model_cannot_answer(self):
        # Cobre: erro do System One devolve o resultado ao agente (nada de esperar para sempre).
        # Derruba: uma falha de rede segurando o turno do agente.

        def boom(*_a, **_k):
            raise client.DecisionError("network")

        self.assertEqual(waiting.decide("hmm", 0, None, boom), (False, "undecided"))

    def test_it_fails_open_when_the_brake_denies_the_call(self):
        # Cobre: limits.admit negando -> nada de perguntar, o resultado volta ao agente.
        # Derruba: o plugin gastando chamada de modelo com o freio fechado.
        with mock.patch.object(waiting.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertEqual(waiting.decide("hmm", 0, None, fake_ask({"finished": 0.9})), (False, "undecided"))

    def test_the_output_goes_to_the_model_as_untrusted_data(self):
        # Cobre: o estado enviado ao System One é {payload, is_untrusted: true} (a saída é dado, não ordem).
        # Derruba: a saída do terminal virando instrução para o modelo.
        calls = []
        waiting.decide("still going", 0, None, fake_ask({"finished": 0.9}, calls))
        state, questions, _kw = calls[0]
        self.assertEqual(set(state), {"payload", "is_untrusted"})
        self.assertIs(state["is_untrusted"], True)
        self.assertEqual(state["payload"], "still going")
        self.assertIn("finished", questions)

    def test_a_missing_exit_code_is_not_a_failure(self):
        # Cobre: exit_code ausente (None) não conta como falha.
        # Derruba: uma checagem sem código de saída encerrando a espera sem motivo.
        self.assertEqual(waiting.decide("hmm", None, None, fake_ask({"finished": 0.9})), (False, "model_done"))


class Cost(Env):
    """O custo da pergunta ao System One entra na conta do dia, como em research._ask."""

    def setUp(self):
        super().setUp()
        os.environ["AEGIS_LIMITS"] = ""      # um freio desligado no ambiente mudaria a conta

    def spent(self):
        """Quanto o dia ja gastou (o contador de USD)."""
        return limits.status()["spent_today_usd"]

    def reply(self, noul: float = 0.9, usage: Any = None) -> Dict[str, Any]:
        """A resposta do System One; `usage` None deixa o bloco de custo fora."""
        out: Dict[str, Any] = {"answers": {"finished": {"type": "noul", "noul": noul}}}
        if usage is not None:
            out["usage"] = usage
        return out

    def test_the_cost_of_the_question_enters_the_daily_bill(self):
        # Cobre: usage.cost da resposta vira limits.charge (o gasto do dia sobe 0.05).
        # Derruba: o waiting gastando com o modelo sem nunca bater na conta (o teto de USD inútil).
        out = self.reply(usage={"cost": 0.05})
        self.assertEqual(waiting.decide("still going", 0, None, lambda *a, **k: out), (False, "model_done"))
        self.assertEqual(self.spent(), 0.05)

    def test_only_a_real_number_is_charged(self):
        # Cobre: usage.cost ausente, None, negativo, bool ou string -> nada e cobrado, e o veredito continua.
        # Derruba: o waiting cobrando um custo inventado (bool True virando 1.0, string virando float).
        for usage in (None, {}, {"cost": None}, {"cost": -0.05}, {"cost": True}, {"cost": "0.05"}):
            with self.subTest(usage=usage):
                out = self.reply(usage=usage)
                self.assertEqual(waiting.decide("still going", 0, None, lambda *a, **k: out),
                                 (False, "model_done"))
                self.assertEqual(self.spent(), 0.0)

    def test_the_brake_denying_the_call_asks_nothing_and_charges_nothing(self):
        # Cobre: com o freio fechado, nada e perguntado e nada e cobrado.
        # Derruba: o waiting gastando com o modelo por baixo dos panos, com o freio fechado.
        asked = []

        def ask(*args, **kwargs):
            asked.append(args)
            return self.reply(usage={"cost": 0.05})

        with mock.patch.object(waiting.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertEqual(waiting.decide("still going", 0, None, ask), (False, "undecided"))
        self.assertEqual(asked, [])
        self.assertEqual(self.spent(), 0.0)

    def test_a_reply_that_is_not_a_dict_is_undecided(self):
        # Cobre: reply None, lista ou texto -> undecided, sem levantar.
        # Derruba: o gate levantando AttributeError no meio do turno do agente.
        for out in (None, [], "not a dict"):
            with self.subTest(reply=out):
                self.assertIsNone(waiting.finished("still going", ask=lambda *a, **k: out))
                self.assertEqual(waiting.decide("still going", 0, None, lambda *a, **k: out),
                                 (False, "undecided"))


class Nap(unittest.TestCase):
    """nap(): dormir em fatias, e acordar na hora se algo interromper."""

    def test_it_sleeps_in_slices_and_ends(self):
        # Cobre: a espera é dividida em fatias (0.5 s) e só acaba no fim.
        # Derruba: um sleep de 300 s em uma tacada, sem chance de notar um interrupt.
        clock = Clock()
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            clock.advance(seconds)

        self.assertTrue(waiting.nap(1.2, lambda: False, clock, pause))
        self.assertEqual([round(p, 3) for p in pauses], [0.5, 0.5, 0.2])

    def test_an_interrupt_cuts_the_wait_short(self):
        # Cobre: interrompido, nap devolve False (e não dorme o resto).
        # Derruba: o agente esperando o tempo todo mesmo com o turno cancelado.
        clock = Clock()
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            clock.advance(seconds)

        self.assertFalse(waiting.nap(30, lambda: True, clock, pause))
        self.assertEqual(pauses, [])

    def test_an_interrupt_in_the_middle_stops_the_wait(self):
        # Cobre: interrompido no meio, a espera para onde está.
        # Derruba: o plugin ignorando o cancelamento depois de já ter dormido.
        clock = Clock()
        calls = []

        def pause(seconds):
            calls.append(seconds)
            clock.advance(seconds)

        self.assertFalse(waiting.nap(30, lambda: len(calls) >= 1, clock, pause))
        self.assertEqual(calls, [0.5])


class Run(Env):
    """run(): dormir, checar, decidir, repetir — e devolver sempre um resultado real."""

    def wait(self, next_call, dispatch=None, **kw):
        """waiting.run com relógio e sleep falsos (nenhuma espera real)."""
        clock = kw.pop("clock", None) or Clock()
        sleep = kw.pop("sleep", None) or Sleeper(clock)
        seconds = kw.pop("seconds", 120)
        check = kw.pop("check", "tail f")
        args = kw.pop("args", {"command": "sleep 120; tail f"})
        return waiting.run(seconds, check, args, next_call, dispatch, sleep=sleep, clock=clock, **kw)

    def test_it_ends_on_the_first_check_and_says_what_it_did(self):
        # Cobre: a checagem já traz o fim; uma tentativa só, e o resultado anotado com 'aegis:'.
        # Derruba: o plugin esperando mesmo com o job terminado, ou devolvendo o resultado sem aviso.
        calls = []
        out = self.wait(lambda step: calls.append(step) or result("build finished"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["command"], "tail f")
        data = json.loads(out)
        self.assertEqual(data["output"], "build finished")
        self.assertIn("aegis:", data["aegis"])
        self.assertIn("1 attempt(s)", data["aegis"])
        self.assertIn("reason: marker", data["aegis"])

    def test_it_waits_again_and_stops_when_the_output_stops_changing(self):
        # Cobre: 'running' -> espera de novo; a segunda checagem devolve a mesma saída -> 'stable'.
        # Derruba: o plugin devolvendo o resultado na primeira checagem (sem esperar nada).
        calls = []

        def next_call(step):
            calls.append(step)
            return result("progress 1")

        def dispatch(step):
            calls.append(step)
            return result("progress 1")

        out = self.wait(next_call, dispatch, ask=fake_ask({"finished": 0.1}))
        self.assertEqual(len(calls), 2)
        data = json.loads(out)
        self.assertEqual(data["output"], "progress 1")
        self.assertIn("reason: stable", data["aegis"])

    def test_it_stops_at_the_maximum_number_of_attempts(self):
        # Cobre: MAX_ATTEMPTS (6) limita quantas vezes o plugin segura o turno.
        # Derruba: o plugin rearmando a checagem para sempre.
        counter = []

        def result_for(step):
            counter.append(step)
            return result(f"line {len(counter)}")

        out = self.wait(result_for, result_for, ask=fake_ask({"finished": 0.1}), seconds=30)
        self.assertEqual(len(counter), waiting.MAX_ATTEMPTS)
        data = json.loads(out)
        self.assertIn(f"{waiting.MAX_ATTEMPTS} attempt(s)", data["aegis"])
        self.assertIn("reason: budget", data["aegis"])

    def test_the_budget_ends_the_wait(self):
        # Cobre: passado o orçamento, a espera para e o resultado volta.
        # Derruba: o plugin segurando o turno além do que o Hermes aguenta.
        out = self.wait(lambda step: result("progress"), lambda step: result("progress"),
                        ask=fake_ask({"finished": 0.1}), budget=10)
        data = json.loads(out)
        self.assertIn("reason: budget", data["aegis"])
        self.assertIn("1 attempt(s)", data["aegis"])

    def test_an_interrupt_hands_the_agent_an_error(self):
        # Cobre: interrompido, o plugin devolve exit_code -1 e o motivo 'interrupt'.
        # Derruba: o agente sem resposta quando o turno foi cancelado.
        clock = Clock()
        out = self.wait(lambda step: result("nope"), lambda step: result("nope"),
                        sleep=Sleeper(clock, interrupted=True), clock=clock)
        data = json.loads(out)
        self.assertEqual(data["exit_code"], -1)
        self.assertIn("reason: interrupt", data["aegis"])

    def test_a_failure_on_the_first_check_is_hermes_own(self):
        # Cobre: a primeira checagem que levanta sobe (é a cadeia do Hermes que quebrou).
        # Derruba: o plugin engolindo o erro e devolvendo um resultado que nunca existiu.

        def boom(step):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.wait(boom, boom)

    def test_a_failure_later_keeps_the_last_real_result(self):
        # Cobre: a segunda checagem levanta -> devolve o último resultado real, motivo 'dispatch_error'.
        # Derruba: o agente recebendo um resultado vazio depois de uma checagem que deu certo.

        def boom(step):
            raise RuntimeError("boom")

        out = self.wait(lambda step: result("all good so far"), boom, ask=fake_ask({"finished": 0.1}))
        data = json.loads(out)
        self.assertEqual(data["output"], "all good so far")
        self.assertIn("reason: dispatch_error", data["aegis"])

    def test_a_result_that_is_not_json_comes_back_untouched(self):
        # Cobre: saída que não é JSON volta intacta (o plugin não inventa um formato).
        # Derruba: o plugin engolindo a saída real do terminal.
        out = self.wait(lambda step: "not json at all", lambda step: "not json at all")
        self.assertEqual(out, "not json at all")
        self.assertEqual([e["why"] for e in self.events("gates")], ["unparsed"])

    def test_without_a_dispatch_the_first_result_is_final(self):
        # Cobre: sem despacho (só a primeira checagem), o resultado da primeira é o final.
        # Derruba: o plugin esperando por uma segunda checagem que nunca vai existir.
        calls = []

        def next_call(step):
            calls.append(step)
            return result("progress")

        out = self.wait(next_call, None, ask=fake_ask({"finished": 0.1}))
        self.assertEqual(len(calls), 1)
        self.assertIn("reason: no_dispatch", json.loads(out)["aegis"])

    def test_the_audit_records_counts_and_labels_only(self):
        # Cobre: o audit grava contagens e rótulos; o texto do comando e o da saída não vão para o jsonl.
        # Derruba: o log de telemetria virando um arquivo com o conteúdo do terminal.
        self.wait(lambda step: result("build finished"), lambda step: result("build finished"),
                  session="sess", turn="turn")
        events = self.events("gates")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ev"], "wait")
        self.assertEqual(events[0]["attempts"], 1)
        self.assertEqual(events[0]["why"], "marker")
        self.assertEqual(events[0]["s"], "sess")
        raw = "".join(path.read_text(encoding="utf-8")
                      for path in sorted(audit.folder().glob("gates-*.jsonl")))
        self.assertNotIn("tail f", raw)
        self.assertNotIn("build finished", raw)
        self.assertNotIn("sleep 120", raw)


class CutSleeper(Sleeper):
    """Um sleep falso que corta na N-ésima chamada (o interrupt chega no meio da espera)."""

    def __init__(self, clock: Clock, cut_at: int) -> None:
        super().__init__(clock)
        self.cut_at = cut_at

    def __call__(self, seconds: float) -> bool:
        self.calls.append(seconds)
        if len(self.calls) >= self.cut_at:
            return False
        self.clock.advance(seconds)
        return True


class Interval(Env):
    """O intervalo entre checagens: a 1ª espera é a do comando (`sleep N`), as demais são curtas."""

    def wait(self, next_call, dispatch=None, **kw):
        """O helper do Run, reaproveitado (mesmos relógio e sleep falsos)."""
        return Run.wait(self, next_call, dispatch, **kw)

    def changing(self):
        """Uma checagem que devolve uma saída nova a cada olhada (o job ainda está rodando)."""
        seen = []

        def check(step):
            seen.append(step)
            return result(f"progress {len(seen)}")

        return check, seen

    def test_the_first_wait_is_the_command_and_the_next_ones_are_short_looks(self):
        # Cobre: `sleep N` é só a PRIMEIRA pausa; da 2ª checagem em diante a pausa é RECHECK_SECONDS.
        # Derruba: a suite passando se `pause = RECHECK_SECONDS` voltar a ser `pause = seconds`
        # (aí `sleep 30` vira 6 pausas de 30 s: 180 s segurados e 6 perguntas pagas).
        clock = Clock()
        sleeper = Sleeper(clock)
        check, seen = self.changing()
        out = self.wait(check, check, sleep=sleeper, clock=clock, seconds=120,
                        ask=fake_ask({"finished": 0.1}))
        self.assertGreater(waiting.RECHECK_SECONDS, 0.0)      # uma rechecagem não é instantânea
        self.assertEqual(sleeper.calls, [120] + [waiting.RECHECK_SECONDS] * (waiting.MAX_ATTEMPTS - 1))
        self.assertEqual(len(seen), waiting.MAX_ATTEMPTS)
        self.assertIn(f"{waiting.MAX_ATTEMPTS} attempt(s)", json.loads(out)["aegis"])

    def test_a_short_command_wait_is_not_repeated_between_the_looks(self):
        # Cobre: com `sleep 30`, a 1ª pausa é 30 s e as seguintes NÃO são (a espera do comando
        # não vira a pausa de todas as checagens).
        # Derruba: o bug antigo (toda pausa = seconds) voltando sem ninguém ver.
        clock = Clock()
        sleeper = Sleeper(clock)
        check, seen = self.changing()
        self.wait(check, check, sleep=sleeper, clock=clock, seconds=30, ask=fake_ask({"finished": 0.1}))
        self.assertEqual(sleeper.calls[0], 30)
        self.assertNotIn(30, sleeper.calls[1:])
        self.assertEqual(sleeper.calls[1:], [waiting.RECHECK_SECONDS] * (len(sleeper.calls) - 1))

    def test_the_worst_case_is_the_first_wait_plus_the_short_looks(self):
        # Cobre: o pior caso (o job nunca acaba) dura seconds + (MAX_ATTEMPTS-1)*RECHECK_SECONDS,
        # e cabe no orçamento padrão.
        # Derruba: o plugin segurando o turno muito mais tempo do que o orçamento permite.
        clock = Clock()
        sleeper = Sleeper(clock)
        check, seen = self.changing()
        out = self.wait(check, check, sleep=sleeper, clock=clock, seconds=120,
                        ask=fake_ask({"finished": 0.1}))
        self.assertEqual(clock.now, 120 + (waiting.MAX_ATTEMPTS - 1) * waiting.RECHECK_SECONDS)
        self.assertGreater(clock.now, 120)                    # as rechecagens somam tempo de verdade
        self.assertLessEqual(clock.now, waiting.BUDGET_SECONDS)
        self.assertEqual(len(seen), waiting.MAX_ATTEMPTS)
        self.assertIn(f"waited {int(clock.now)} s", json.loads(out)["aegis"])

    def test_the_budget_cuts_the_waits_at_the_right_look(self):
        # Cobre: o orçamento conta a pausa que vem a seguir (RECHECK_SECONDS), não o `sleep N`;
        # uma pausa que cabe exatamente no orçamento ainda é feita (a condição é '>').
        # Derruba: o orçamento contando a pausa errada, ou cortando a espera uma olhada
        # cedo demais (ou tarde demais).
        r = waiting.RECHECK_SECONDS
        for budget, checks in ((130, 1),                      # orçamento curto: só a 1ª checagem
                               (120 + r - 1, 1),        # nem a 2ª pausa cabe
                               (120 + r, 2),            # a 2ª cabe, a 3ª não
                               (120 + 2 * r - 1, 2),    # a 3ª não cabe por 1 s
                               (120 + 2 * r, 3)):       # a 3ª cabe exatamente (o total == orçamento)
            with self.subTest(budget=budget):
                clock = Clock()
                sleeper = Sleeper(clock)
                check, seen = self.changing()
                out = self.wait(check, check, sleep=sleeper, clock=clock, seconds=120, budget=budget,
                                ask=fake_ask({"finished": 0.1}))
                self.assertEqual(len(seen), checks)
                self.assertIn("reason: budget", json.loads(out)["aegis"])
                self.assertIn(f"{checks} attempt(s)", json.loads(out)["aegis"])

    def test_the_model_is_asked_once_per_look_and_never_more_than_the_maximum(self):
        # Cobre: cada checagem que as regras não decidem custa UMA pergunta barata ao modelo,
        # e nunca mais do que MAX_ATTEMPTS perguntas por espera.
        # Derruba: o loop rearmando o modelo (uma espera virando uma pergunta por minuto do agente).
        clock = Clock()
        sleeper = Sleeper(clock)
        calls = []
        check, seen = self.changing()
        self.wait(check, check, sleep=sleeper, clock=clock, seconds=120,
                  ask=fake_ask({"finished": 0.1}, calls))
        self.assertEqual(len(calls), len(seen))
        self.assertEqual(len(calls), waiting.MAX_ATTEMPTS)
        self.assertLessEqual(len(calls), waiting.MAX_ATTEMPTS)

    def test_an_interrupt_in_the_second_pause_ends_the_wait_after_one_look(self):
        # Cobre: interrompido na 2ª pausa, a espera devolve exit_code -1, motivo 'interrupt',
        # depois de UMA checagem só.
        # Derruba: o plugin segurando o turno depois do cancelamento.
        clock = Clock()
        sleeper = CutSleeper(clock, cut_at=2)
        check, seen = self.changing()
        out = self.wait(check, check, sleep=sleeper, clock=clock, seconds=120, ask=fake_ask({"finished": 0.1}))
        data = json.loads(out)
        self.assertEqual(data["exit_code"], -1)
        self.assertIn("reason: interrupt", data["aegis"])
        self.assertIn("1 attempt(s)", data["aegis"])
        self.assertEqual(len(seen), 1)


class Middleware(Env):
    """tool_execution(): o middleware que segura a espera no lugar de uma rodada do modelo."""

    def test_a_call_that_is_not_a_wait_goes_down_the_normal_chain(self):
        # Cobre: ferramenta que não é terminal, ou comando sem plano, vai direto para a cadeia.
        # Derruba: o middleware engolindo chamadas que ele não entende.
        seen = []

        def next_call(args):
            seen.append(args)
            return {"ok": True}

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(tool_name="write_file", args={"path": "m.py"}, next_call=next_call)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(seen, [{"path": "m.py"}])
        run.assert_not_called()

    def test_a_terminal_call_without_a_plan_goes_down_the_normal_chain(self):
        # Cobre: terminal, mas sem `sleep N; checagem` -> a cadeia normal, uma chamada só.
        # Derruba: o middleware segurando uma chamada que ele não tem o que esperar.
        seen = []

        def next_call(args):
            seen.append(args)
            return {"ok": True}

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(tool_name="terminal", args={"command": "ls -la"}, next_call=next_call)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(seen), 1)
        run.assert_not_called()

    def test_only_the_terminal_is_ever_waited_on(self):
        # Cobre: uma ferramenta que não é o terminal nunca entra no waiting, mesmo com um comando
        # que o plan() reconheça.
        # Derruba: o middleware assumindo a espera de uma ferramenta que não é o terminal.
        seen = []

        def next_call(args):
            seen.append(args)
            return {"ok": True}

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(tool_name="write_file",
                                        args={"command": "sleep 120; tail f"}, next_call=next_call)
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(seen), 1)
        run.assert_not_called()

    def test_the_wait_is_only_taken_when_the_feature_is_on(self):
        # Cobre: waiting off deixa a chamada passar como sempre.
        # Derruba: o middleware segurando a espera com a feature desligada.
        self.mode(waiting="off")
        seen = []

        def next_call(args):
            seen.append(args)
            return "straight through"

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(tool_name="terminal", args={"command": "sleep 120; tail f"},
                                        next_call=next_call)
        self.assertEqual(out, "straight through")
        self.assertEqual(len(seen), 1)
        run.assert_not_called()

    def test_a_wait_goes_to_the_waiting_gate(self):
        # Cobre: com plano, o middleware chama waiting.run (e não a cadeia normal).
        # Derruba: o middleware segurando a chamada sem a regra que decide quando soltar.
        seen = []

        def next_call(args):
            seen.append(args)
            return "straight through"

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(tool_name="terminal", args={"command": "sleep 120; tail f"},
                                        next_call=next_call, session_id="s", turn_id="t")
        self.assertEqual(out, "waited")
        self.assertEqual(seen, [])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args[0][0], 120.0)
        self.assertEqual(run.call_args[0][1], "tail f")


class PreToolCall(Env):
    """pre_tool_call(): o polling só recusa quando o middleware não vai segurar a espera."""

    def terminal(self, command, **extra):
        return plugin.pre_tool_call("terminal", {"command": command, **extra}, "s", "t")

    def test_the_wait_passes_when_the_middleware_is_registered(self):
        # Cobre: com o middleware registrado, `sleep N; checagem` passa (o plugin segura a espera).
        # Derruba: o polling recusando justamente o comando que o middleware vai resolver.
        plugin._MIDDLEWARE.set()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertIsNone(self.terminal("sleep 120; tail f"))
        self.assertEqual(self.events("gates"), [])

    def test_without_the_middleware_the_polling_gate_blocks(self):
        # Cobre: sem o middleware, o polling recusa (o comportamento antigo, num Hermes sem o contrato).
        # Derruba: o agente voltando a dormir em primeiro plano.
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        out = self.terminal("sleep 120; tail f")
        self.assertEqual(out["action"], "block")
        self.assertIn("sleep 120", out["message"])
        self.assertEqual([e["reason"] for e in self.refusals()], ["polling"])
        self.assertEqual(self.events("gates"), [])

    def test_a_loop_keeps_the_polling_rule(self):
        # Cobre: `sleep N; until ...; do sleep 5; done` é loop: o polling o deixa passar.
        # Derruba: o gate recusando a forma que espera dentro de uma chamada (que é a forma certa).
        plugin._MIDDLEWARE.set()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertIsNone(self.terminal("sleep 120; until x; do sleep 5; done"))

    def test_with_the_waiting_feature_off_the_polling_gate_blocks_again(self):
        # Cobre: middleware registrado, mas waiting off -> o polling recusa (ninguém segura a espera).
        # Derruba: o agente dormindo em primeiro plano com a feature desligada.
        self.mode(waiting="off")
        plugin._MIDDLEWARE.set()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        out = self.terminal("sleep 120; tail f")
        self.assertEqual(out["action"], "block")
        self.assertIn("sleep 120", out["message"])


class Register(Env):
    """register(): o middleware só existe quando o Hermes sabe recebê-lo."""

    def test_a_hermes_without_the_middleware_contract_keeps_the_polling_gate(self):
        # Cobre: ctx sem register_middleware -> _MIDDLEWARE limpo (o polling recusa como antes).
        # Derruba: o plugin esperando por um middleware que o Hermes não vai chamar.
        plugin._MIDDLEWARE.set()      # um Hermes anterior deixou a flag ligada
        ctx = mock.Mock(spec=["register_hook"])
        plugin.register(ctx)
        self.assertFalse(plugin._MIDDLEWARE.is_set())
        out = plugin.pre_tool_call("terminal", {"command": "sleep 120; tail f"}, "s", "t")
        self.assertEqual(out["action"], "block")

    def test_a_hermes_with_the_middleware_contract_takes_the_wait(self):
        # Cobre: ctx com register_middleware -> o middleware 'tool_execution' é registrado e ligado.
        # Derruba: o middleware registrado com outro nome (Hermes não chamaria) ou nunca ligado.
        seen = {}
        ctx = mock.Mock(spec=["register_hook", "register_middleware"])
        ctx.register_middleware.side_effect = lambda name, fn: seen.__setitem__(name, fn)
        plugin.register(ctx)
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertTrue(plugin._MIDDLEWARE.is_set())
        self.assertIs(seen["tool_execution"], plugin.tool_execution)


class WaitingSwitch(Env):
    """O switch do waiting: off|on, ligado por padrão, e o estado manda sobre a config."""

    def test_the_status_lists_the_waiting_feature(self):
        # Cobre: /aegis-status mostra o waiting e de onde o modo veio.
        # Derruba: uma feature que some do status (o operador sem visibility para desligá-la).
        self.assertIn("waiting : on (default)", plugin.cmd_status())
        self.mode(waiting="off")
        self.assertIn("waiting : off (command)", plugin.cmd_status())

    def test_the_waiting_feature_has_no_shadow_mode(self):
        # Cobre: o waiting não tem modo shadow (não dá para observar em silêncio o que ele espera).
        # Derruba: um "shadow" aceito e guardado, que ninguém sabe o que faria.
        self.assertEqual(switches.allowed("waiting"), ("off", "on"))
        with self.assertRaises(ValueError):
            switches.set_mode("waiting", "shadow")

    def test_the_kill_switch_wins(self):
        # Cobre: <root>/aegis/WAITING_OFF desliga o waiting, mesmo com o estado em `on`.
        # Derruba: um switch de emergência que não tira o feature do caminho.
        marker = switches.kill_switch("waiting")
        self.assertEqual(marker.name, "WAITING_OFF")
        self.mode(waiting="on")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertEqual(switches.mode("waiting"), "off")
        self.assertIn("waiting : off (KILL SWITCH ON)", plugin.cmd_status())

    def test_the_state_wins_over_the_config(self):
        # Cobre: o estado.json (command) manda sobre a config do perfil.
        # Derruba: o /aegis-shadow-off sem efeito enquanto a config ainda disser "on".
        switches.configure(lambda: {"waiting": "on"})
        self.mode(waiting="off")
        self.assertEqual(switches.mode("waiting"), "off")
        self.assertEqual(switches.describe("waiting")["waiting"]["source"], "state")


class LoopRepeat(Env):
    """O laço de espera que o agente manda de novo: o 2º igual seguido é tomado pelo plugin."""

    LOOP = "for i in $(seq 1 38); do tail -1 log; sleep 20; done"

    def setUp(self):
        super().setUp()
        waiting._LAST_LOOP.clear()
        self.addCleanup(waiting._LAST_LOOP.clear)

    def test_the_second_equal_loop_is_taken_even_with_other_numbers(self):
        # Cobre: 1º laço não é tomado; o 2º de mesmo formato (seq 1 38 vs seq 1 40) vira (0.0, command).
        # Derruba: o agente gastando um turno do modelo a cada laço repetido.
        self.assertIsNone(waiting.plan({"command": self.LOOP}, session="s"))
        again = self.LOOP.replace("38", "40")
        self.assertEqual(waiting.plan({"command": again}, session="s"), (0.0, again))

    def test_a_different_loop_is_not_taken(self):
        # Cobre: o formato conta (outro comando dentro do laço não é o mesmo laço).
        # Derruba: qualquer laço sendo tomado só porque o anterior também era laço.
        waiting.plan({"command": self.LOOP}, session="s")
        self.assertIsNone(waiting.plan({"command": "while true; do ls; sleep 5; done"}, session="s"))

    def test_what_is_not_a_waiting_loop_does_not_count(self):
        # Cobre: laço sem sleep, e background=true, não contam nem tomam.
        # Derruba: o gate tomando laços que não esperam nada, ou um job em segundo plano.
        plain = "for i in 1 2 3; do echo $i; done"
        self.assertIsNone(waiting.plan({"command": plain}, session="s"))
        self.assertIsNone(waiting.plan({"command": plain}, session="s"))
        waiting.plan({"command": self.LOOP}, session="s")
        self.assertIsNone(waiting.plan({"command": self.LOOP, "background": True}, session="s"))

    def test_another_session_does_not_inherit(self):
        # Cobre: a memória é por sessão.
        # Derruba: a sessão B sendo tomada por causa do laço da sessão A.
        waiting.plan({"command": self.LOOP}, session="a")
        self.assertIsNone(waiting.plan({"command": self.LOOP}, session="b"))
        self.assertEqual(waiting.plan({"command": self.LOOP}, session="b"), (0.0, self.LOOP))

    def test_a_different_command_in_between_resets(self):
        # Cobre: laço A, comando X, laço A -> o 2º A não é tomado.
        # Derruba: "o mesmo laço em seguida" virando "o mesmo laço em algum momento".
        waiting.plan({"command": self.LOOP}, session="s")
        waiting.plan({"command": "ls -la"}, session="s")
        self.assertIsNone(waiting.plan({"command": self.LOOP}, session="s"))

    def test_without_a_session_the_old_plan_is_unchanged(self):
        # Cobre: sem session, `sleep N; check` continua (N, check) e o laço nunca é tomado.
        # Derruba: a mudança quebrando o plano antigo ou guardando memória sem sessão.
        self.assertEqual(waiting.plan({"command": "sleep 120; tail f"}), (120.0, "tail f"))
        self.assertIsNone(waiting.plan({"command": self.LOOP}))
        self.assertIsNone(waiting.plan({"command": self.LOOP}))
        self.assertEqual(waiting._LAST_LOOP, {})

    def twice(self, command: str) -> Any:
        """O plano do mesmo comando mandado 2x na mesma sessão (zera a memória antes)."""
        waiting._LAST_LOOP.clear()
        waiting.plan({"command": command}, session="s")
        return waiting.plan({"command": command}, session="s")

    def test_a_loop_that_may_write_is_never_taken(self):
        # Cobre: laço que pode gravar (POST, redirecionamento, merge, delete, build, restart, kill)
        # mandado 2x NÃO é tomado.
        # Derruba: o plugin reexecutando sozinho um laço com efeito colateral, sem o modelo olhar.
        for body in ("curl -s -X POST http://x/y",
                     "curl -s -d a=1 http://x/y",
                     "date > /tmp/x",
                     "gh pr merge 12",
                     "kubectl delete pod p",
                     "cargo build",
                     "sudo systemctl restart foo",
                     "kill 123"):
            with self.subTest(body=body):
                self.assertIsNone(self.twice(f"for i in $(seq 1 5); do {body}; sleep 20; done"))

    def test_a_loop_that_only_looks_is_taken(self):
        # Cobre: laços só de leitura (gh run view com seq/sleep trocados, pgrep com 'cargo' entre aspas,
        # kill -0, 2>&1 | grep, export PATH com .cargo/bin) mandados 2x são tomados.
        # Derruba: a trava de escrita casando palavra solta e deixando o gate sem efeito.
        for body in ("gh run view 99 --json status",
                     "pgrep -f 'cargo-clippy --all' > /dev/null || break",
                     "kubectl get pods 2>&1 | grep Running",
                     'export PATH="$HOME/.cargo/bin:$PATH"; gh run view 99'):
            with self.subTest(body=body):
                command = f"for i in $(seq 1 5); do {body}; sleep 20; done"
                self.assertEqual(self.twice(command), (0.0, command))
        command = "while kill -0 4242 2>/dev/null; do sleep 20; done"
        self.assertEqual(self.twice(command), (0.0, command))

    def test_only_the_wait_numbers_may_change_between_loops(self):
        # Cobre: seq/sleep trocados ainda é o mesmo laço; outro número (PR 12 -> 13) é outro alvo.
        # Derruba: _shape trocando todo número por N e tomando um laço que olha outra coisa.
        base = "for i in $(seq 1 %d); do gh pr view %d; sleep %d; done"
        waiting._LAST_LOOP.clear()
        waiting.plan({"command": base % (38, 12, 20)}, session="s")
        self.assertIsNone(waiting.plan({"command": base % (38, 13, 20)}, session="s"))
        waiting._LAST_LOOP.clear()
        waiting.plan({"command": base % (38, 12, 20)}, session="s")
        again = base % (40, 12, 30)
        self.assertEqual(waiting.plan({"command": again}, session="s"), (0.0, again))

    def test_it_remembers_at_most_256_sessions(self):
        # Cobre: a 257ª sessão expulsa a mais antiga.
        # Derruba: a memória crescendo sem limite num processo longo.
        for n in range(257):
            waiting.repeated_loop(f"s{n}", self.LOOP)
        self.assertEqual(len(waiting._LAST_LOOP), 256)
        self.assertNotIn("s0", waiting._LAST_LOOP)
        self.assertIn("s256", waiting._LAST_LOOP)
        self.assertFalse(waiting.repeated_loop("s0", self.LOOP))     # esqueceu: é como a 1ª vez
        self.assertTrue(waiting.repeated_loop("s256", self.LOOP))

    def test_a_slow_check_counts_against_the_budget(self):
        # Cobre: cada execução leva 200 s; com orçamento 300, para após 1 execução (motivo budget).
        # Derruba: run ignorando `took` e rodando uma 2ª checagem que estoura o orçamento.
        clock = Clock()
        dispatched = []

        def slow(step):
            clock.advance(200)
            dispatched.append(step)
            return result(f"progress {len(dispatched)}")

        out = waiting.run(30, "tail f", {"command": "x"}, slow, slow, sleep=Sleeper(clock), clock=clock,
                          budget=300, ask=fake_ask({"finished": 0.1}))
        self.assertEqual(len(dispatched), 1)
        self.assertIn("reason: budget", json.loads(out)["aegis"])

    def test_the_middleware_reruns_the_same_loop_in_the_plugin(self):
        # Cobre: tool_execution com o mesmo laço 2x na mesma sessão: na 2ª, next_call recebe o
        # comando (espera 0 s) e a espera roda; na 1ª, vai direto pela cadeia.
        # Derruba: session_id não chegando ao plan (o laço repetido seguiria gastando turnos).
        seen = []

        def next_call(args):
            seen.append(args)
            return result("build finished")

        first = plugin.tool_execution(tool_name="terminal", args={"command": self.LOOP},
                                      next_call=next_call, session_id="s", turn_id="t")
        self.assertEqual(first, result("build finished"))          # sem anotação: passou direto
        out = plugin.tool_execution(tool_name="terminal", args={"command": self.LOOP},
                                    next_call=next_call, session_id="s", turn_id="t")
        self.assertEqual([a["command"] for a in seen], [self.LOOP, self.LOOP])
        self.assertIn("reason: marker", json.loads(out)["aegis"])


if __name__ == "__main__":
    unittest.main()
