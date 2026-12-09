"""Polling: um ``sleep N; <checagem>`` em primeiro plano custa uma rodada do modelo só para esperar.

Cobre o gate (aegis.gates/polling.py, regex pura, sem I/O) e a fiação no ``pre_tool_call`` do
plugin: com o polling ligado (ele liga sozinho, sem config), a chamada de terminal é recusada;
o kill switch e o modo ``off`` a deixam passar.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import aegis as plugin  # noqa: E402
from aegis.core import switches  # noqa: E402
from aegis.gates import polling  # noqa: E402
from .test_plugin import Env  # noqa: E402


class PollingGate(unittest.TestCase):
    """polling.check: regex pura, sem I/O e sem tocar o HERMES_HOME."""

    def refusal(self, command, **extra):
        return polling.check({"command": command, **extra})

    def test_a_foreground_wait_is_refused(self):
        # Cobre: `sleep N; <checagem>` em primeiro plano é recusado, com o motivo e o caminho alternativo.
        # Derruba: o gate aceitando a espera e o modelo gastando uma rodada só para dormir.
        for command in ("sleep 120; tail f", "sleep 120", "cd x && sleep 2m && ls", "echo a\nsleep 45\ncat f"):
            with self.subTest(command=command):
                message = self.refusal(command)
                self.assertIsNotNone(message)
                self.assertIn("sleep", message)
                self.assertIn("background=true", message)

    def test_thirty_seconds_is_the_line(self):
        # Cobre: 30 s (e 0.5m, que são os mesmos 30 s) bloqueiam; 29 s não.
        # Derruba: o limiar mudando de lado (29 s bloqueando, ou 30 s passando).
        for command in ("sleep 29; ls", "sleep 29s", "sleep 5", "sleep 2"):
            with self.subTest(command=command):
                self.assertIsNone(self.refusal(command))
        for command in ("sleep 30", "sleep 30s", "sleep 0.5m", "sleep 2m", "sleep 1h", "sleep 1d"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.refusal(command))

    def test_the_refusal_names_the_sleep_it_refused(self):
        # Cobre: a mensagem diz qual `sleep` foi recusado (o número e a unidade como foram escritos).
        # Derruba: uma mensagem genérica que não ajuda o agente a corrigir o comando.
        self.assertIn("sleep 120", self.refusal("sleep 120; tail f"))
        self.assertIn("sleep 0.5m", self.refusal("sleep 0.5m"))

    def test_sleep_as_an_argument_is_not_a_wait(self):
        # Cobre: `sleep` que não é palavra de comando (argumento de echo/ls) não é espera.
        # Derruba: o gate recusando qualquer texto que contenha "sleep".
        for command in ("echo sleep 120", "ls /tmp/sleep 120", "grep -r sleep 120 ."):
            with self.subTest(command=command):
                self.assertIsNone(self.refusal(command))

    def test_a_loop_waits_inside_one_call(self):
        # Cobre: while/until/for resolvem a espera dentro de uma chamada, que é a forma certa.
        # Derruba: o gate recusando o comando que de fato não gasta uma rodada do modelo.
        # Nos três últimos o `sleep` vem depois de `;`: sem a isenção do loop, o gate os recusaria.
        for command in ("until test -f done; do sleep 60; done", "while true; do sleep 120; done",
                        "for i in 1 2; do sleep 30; done",
                        "while true; sleep 120; done", "until test -f x; sleep 60",
                        "for i in 1; sleep 30; done"):
            with self.subTest(command=command):
                self.assertIsNone(self.refusal(command))

    def test_background_is_left_alone(self):
        # Cobre: com background=true a espera é o trabalho do shell, não uma rodada do modelo.
        # Derruba: o gate recusando justamente o comando que o agente deve usar.
        self.assertIsNone(self.refusal("sleep 120; tail f", background=True))
        self.assertIsNone(polling.check({"command": "sleep 120; tail f", "background": True}))

    def test_args_that_are_not_a_call_are_ignored(self):
        # Cobre: check() nunca levanta, qualquer que seja o args: não-dict, comando não-str, sem comando.
        # Derruba: uma exceção no hook derrubando o turno do agente.
        for args in (None, "sleep 120", ["sleep 120"], {}, {"command": 5}, {"command": None}, 42):
            with self.subTest(args=args):
                self.assertIsNone(polling.check(args))


class PollingHook(Env):
    """A fiação no pre_tool_call: o gate só age no terminal, e o kill switch sempre vence."""

    def terminal(self, command, **extra):
        return plugin.pre_tool_call("terminal", {"command": command, **extra}, "s", "t")

    def test_a_foreground_wait_is_blocked_without_any_config(self):
        # Cobre: sem config nenhuma o polling liga sozinho e a chamada de terminal volta bloqueada.
        # Derruba: o gate desligado por padrão (o agente voltando a dormir em primeiro plano).
        # Sem o middleware do waiting (que assume a espera), o polling recusa como sempre.
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertEqual(switches.mode("polling"), "on")
        out = self.terminal("sleep 120; tail f")
        self.assertEqual(out["action"], "block")
        self.assertIn("sleep 120", out["message"])
        self.assertEqual([(e["plugin"], e["ev"], e["reason"], e["mode"]) for e in self.refusals()],
                         [("aegis", "block", "polling", "on")])
        self.assertEqual([e for e in self.events("gates") if e["ev"] == "block"], [])

    def test_the_kill_switch_wins(self):
        # Cobre: <root>/aegis/POLLING_OFF presente desliga o gate, mesmo com o estado em `on`.
        # Derruba: um switch de emergência que não tira o gate do caminho.
        marker = switches.kill_switch("polling")
        self.assertEqual(marker.name, "POLLING_OFF")
        self.assertEqual(marker.parent.name, "aegis")
        self.mode(polling="on")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertEqual(switches.mode("polling"), "off")
        self.assertIsNone(self.terminal("sleep 120; tail f"))
        self.assertEqual(self.events("gates"), [])

    def test_the_mode_off_lets_the_call_through(self):
        # Cobre: polling off (por comando e por config do perfil) deixa a chamada passar.
        # Derruba: um modo desligado que ainda recusa, ou que só funciona por config e não por comando.
        self.mode(polling="off")
        self.assertIsNone(self.terminal("sleep 120; tail f"))
        switches.reset()
        switches.configure(lambda: {"polling": "off"})
        self.assertEqual(switches.mode("polling"), "off")
        self.assertIsNone(self.terminal("sleep 120; tail f"))

    def test_other_tools_and_a_terminal_without_sleep_pass(self):
        # Cobre: só o terminal é olhado, e só quando há espera em primeiro plano.
        # Derruba: o gate bloqueando uma leitura de arquivo ou um comando que não espera.
        self.assertIsNone(plugin.pre_tool_call("write_file", {"path": "m.py", "content": "sleep 120"}, "s", "t"))
        self.assertIsNone(self.terminal("ls -la"))
        self.assertIsNone(self.terminal("tail -n 5 out.log"))
        self.assertEqual(self.events("gates"), [])

    def test_cmd_status_lists_polling(self):
        # Cobre: /aegis-status mostra o polling e de onde o modo veio.
        # Derruba: uma feature que some do status (o operador sem visibility para desligá-la).
        self.assertIn("polling : on (default)", plugin.cmd_status())
        self.mode(polling="off")
        self.assertIn("polling : off (command)", plugin.cmd_status())
        marker = switches.kill_switch("polling")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertIn("polling : off (KILL SWITCH ON)", plugin.cmd_status())


class PollingSwitch(Env):
    """O switch do polling: off|on, ligado por padrão, e o estado manda sobre a config."""

    def test_polling_takes_only_off_or_on(self):
        # Cobre: o polling não tem modo shadow (não dá para observar em silêncio o que ele recusa).
        # Derruba: um "shadow" aceito e guardado, que ninguém sabe o que faria.
        self.assertEqual(switches.allowed("polling"), ("off", "on"))
        with self.assertRaises(ValueError):
            switches.set_mode("polling", "shadow")

    def test_it_is_on_without_any_config(self):
        # Cobre: DEFAULT_ON liga o polling sozinho; sem state.json nem config o modo é "on".
        # Derruba: um gate novo que só age depois de alguém configurar o perfil.
        self.assertEqual(switches.mode("polling"), "on")
        self.assertEqual(switches.describe("polling")["polling"]["source"], "default")

    def test_the_state_wins_over_the_config(self):
        # Cobre: o estado.json (command) manda sobre a config do perfil.
        # Derruba: o /aegis-shadow-off (ou um comando) sem efeito enquanto a config ainda disser "on".
        switches.configure(lambda: {"polling": "on"})
        self.mode(polling="off")
        self.assertEqual(switches.mode("polling"), "off")
        self.assertEqual(switches.describe("polling")["polling"]["source"], "state")
        self.assertIsNone(plugin.pre_tool_call("terminal", {"command": "sleep 120; tail f"}, "s", "t"))

    def test_a_configured_off_turns_the_gate_off(self):
        # Cobre: modes.polling=off na config do perfil desliga o gate.
        # Derruba: a config do perfil sendo lida, mas o polling recusando mesmo assim.
        switches.configure(lambda: {"polling": "off"})
        self.assertEqual(switches.mode("polling"), "off")
        self.assertIsNone(plugin.pre_tool_call("terminal", {"command": "sleep 120; tail f"}, "s", "t"))


if __name__ == "__main__":
    unittest.main()
