"""Polling: a foreground ``sleep N; <check>`` costs a model turn just to wait.

Covers the gate (aegis.gates/polling.py, pure regex, no I/O) and the wiring in the plugin's ``pre_tool_call``:
with polling on (it turns itself on, with no config), the terminal call is refused;
the kill switch and the ``off`` mode let it through.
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
    """polling.check: pure regex, no I/O and without touching HERMES_HOME."""

    def refusal(self, command, **extra):
        return polling.check({"command": command, **extra})

    def test_a_foreground_wait_is_refused(self):
        # Covers: `sleep N; <check>` in the foreground is refused, with the reason and the alternative path.
        # Breaks: the gate accepting the wait and the model spending a turn just to sleep.
        for command in (
            "sleep 120; tail f",
            "sleep 120",
            "cd x && sleep 2m && ls",
            "echo a\nsleep 45\ncat f",
        ):
            with self.subTest(command=command):
                message = self.refusal(command)
                self.assertIsNotNone(message)
                self.assertIn("sleep", message)
                self.assertIn("background=true", message)

    def test_thirty_seconds_is_the_line(self):
        # Covers: 30 s (and 0.5m, which is the same 30 s) block; 29 s does not.
        # Breaks: the threshold switching sides (29 s blocking, or 30 s passing).
        for command in ("sleep 29; ls", "sleep 29s", "sleep 5", "sleep 2"):
            with self.subTest(command=command):
                self.assertIsNone(self.refusal(command))
        for command in ("sleep 30", "sleep 30s", "sleep 0.5m", "sleep 2m", "sleep 1h", "sleep 1d"):
            with self.subTest(command=command):
                self.assertIsNotNone(self.refusal(command))

    def test_the_refusal_names_the_sleep_it_refused(self):
        # Covers: the message says which `sleep` was refused (the number and unit as written).
        # Breaks: a generic message that does not help the agent fix the command.
        self.assertIn("sleep 120", self.refusal("sleep 120; tail f"))
        self.assertIn("sleep 0.5m", self.refusal("sleep 0.5m"))

    def test_sleep_as_an_argument_is_not_a_wait(self):
        # Covers: `sleep` that is not a command word (argument of echo/ls) is not a wait.
        # Breaks: the gate refusing any text that contains "sleep".
        for command in ("echo sleep 120", "ls /tmp/sleep 120", "grep -r sleep 120 ."):
            with self.subTest(command=command):
                self.assertIsNone(self.refusal(command))

    def test_a_loop_waits_inside_one_call(self):
        # Covers: while/until/for resolve the wait inside one call, which is the right form.
        # Breaks: the gate refusing the command that in fact does not spend a model turn.
        # In the last three the `sleep` comes after `;`: without the loop exemption, the gate would refuse them.
        for command in (
            "until test -f done; do sleep 60; done",
            "while true; do sleep 120; done",
            "for i in 1 2; do sleep 30; done",
            "while true; sleep 120; done",
            "until test -f x; sleep 60",
            "for i in 1; sleep 30; done",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.refusal(command))

    def test_background_is_left_alone(self):
        # Covers: with background=true the wait is the shell's job, not a model turn.
        # Breaks: the gate refusing precisely the command the agent should use.
        self.assertIsNone(self.refusal("sleep 120; tail f", background=True))
        self.assertIsNone(polling.check({"command": "sleep 120; tail f", "background": True}))

    def test_args_that_are_not_a_call_are_ignored(self):
        # Covers: check() never raises, whatever the args: non-dict, non-str command, no command.
        # Breaks: an exception in the hook taking down the agent's turn.
        for args in (None, "sleep 120", ["sleep 120"], {}, {"command": 5}, {"command": None}, 42):
            with self.subTest(args=args):
                self.assertIsNone(polling.check(args))


class PollingHook(Env):
    """The pre_tool_call wiring: the gate only acts on the terminal, and the kill switch always wins."""

    def terminal(self, command, **extra):
        return plugin.pre_tool_call("terminal", {"command": command, **extra}, "s", "t")

    def test_a_foreground_wait_is_blocked_without_any_config(self):
        # Covers: with no config at all polling turns itself on and the terminal call comes back blocked.
        # Breaks: the gate off by default (the agent going back to sleeping in the foreground).
        # Without the waiting middleware (which takes over the wait), polling refuses as always.
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertEqual(switches.mode("polling"), "on")
        out = self.terminal("sleep 120; tail f")
        self.assertEqual(out["action"], "block")
        self.assertIn("sleep 120", out["message"])
        self.assertEqual(
            [(e["plugin"], e["ev"], e["reason"], e["mode"]) for e in self.refusals()],
            [("aegis", "block", "polling", "on")],
        )
        self.assertEqual([e for e in self.events("gates") if e["ev"] == "block"], [])

    def test_the_kill_switch_wins(self):
        # Covers: <root>/aegis/POLLING_OFF present turns the gate off, even with the state at `on`.
        # Breaks: an emergency switch that does not take the gate out of the way.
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
        # Covers: polling off (by command and by profile config) lets the call through.
        # Breaks: an off mode that still refuses, or that only works by config and not by command.
        self.mode(polling="off")
        self.assertIsNone(self.terminal("sleep 120; tail f"))
        switches.reset()
        switches.configure(lambda: {"polling": "off"})
        self.assertEqual(switches.mode("polling"), "off")
        self.assertIsNone(self.terminal("sleep 120; tail f"))

    def test_other_tools_and_a_terminal_without_sleep_pass(self):
        # Covers: only the terminal is looked at, and only when there is a foreground wait.
        # Breaks: the gate blocking a file read or a command that does not wait.
        self.assertIsNone(
            plugin.pre_tool_call("write_file", {"path": "m.py", "content": "sleep 120"}, "s", "t")
        )
        self.assertIsNone(self.terminal("ls -la"))
        self.assertIsNone(self.terminal("tail -n 5 out.log"))
        self.assertEqual(self.events("gates"), [])

    def test_cmd_status_lists_polling(self):
        # Covers: /aegis-status shows polling and where the mode came from.
        # Breaks: a feature that disappears from the status (the operator without visibility to turn it off).
        self.assertIn("polling : on (default)", plugin.cmd_status())
        self.mode(polling="off")
        self.assertIn("polling : off (command)", plugin.cmd_status())
        marker = switches.kill_switch("polling")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertIn("polling : off (KILL SWITCH ON)", plugin.cmd_status())


class PollingSwitch(Env):
    """The polling switch: off|on, on by default, and the state wins over the config."""

    def test_polling_takes_only_off_or_on(self):
        # Covers: polling has no shadow mode (there is no way to silently observe what it refuses).
        # Breaks: a "shadow" that is accepted and stored, and nobody knows what it would do.
        self.assertEqual(switches.allowed("polling"), ("off", "on"))
        with self.assertRaises(ValueError):
            switches.set_mode("polling", "shadow")

    def test_it_is_on_without_any_config(self):
        # Covers: DEFAULT_ON turns polling on by itself; without state.json or config the mode is "on".
        # Breaks: a new gate that only acts after someone configures the profile.
        self.assertEqual(switches.mode("polling"), "on")
        self.assertEqual(switches.describe("polling")["polling"]["source"], "default")

    def test_the_state_wins_over_the_config(self):
        # Covers: state.json (command) wins over the profile config.
        # Breaks: /aegis-shadow-off (or a command) having no effect while the config still says "on".
        switches.configure(lambda: {"polling": "on"})
        self.mode(polling="off")
        self.assertEqual(switches.mode("polling"), "off")
        self.assertEqual(switches.describe("polling")["polling"]["source"], "state")
        self.assertIsNone(
            plugin.pre_tool_call("terminal", {"command": "sleep 120; tail f"}, "s", "t")
        )

    def test_a_configured_off_turns_the_gate_off(self):
        # Covers: modes.polling=off in the profile config turns the gate off.
        # Breaks: the profile config being read, but polling refusing anyway.
        switches.configure(lambda: {"polling": "off"})
        self.assertEqual(switches.mode("polling"), "off")
        self.assertIsNone(
            plugin.pre_tool_call("terminal", {"command": "sleep 120; tail f"}, "s", "t")
        )


if __name__ == "__main__":
    unittest.main()
