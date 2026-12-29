"""Waiting: the wait for a ``sleep N; <check>`` happens inside the plugin, not in a model turn.

Covers the gate (aegis.gates/waiting.py: plan, finished, decide, nap, run) and the wiring in the plugin
(aegis/__init__.py: tool_execution, pre_tool_call, register). No real sleep: sleep,
clock, the question to the model and dispatch come in as fakes; HERMES_HOME is a tmpdir, never the real one.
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
    """The JSON the terminal layer returns for a check."""
    return json.dumps({"output": output, "exit_code": exit_code})


class Clock:
    """A fake clock: it only moves when someone sleeps."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Sleeper:
    """A fake sleep: sleeps on the clock, or cuts at once (interrupt)."""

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
    """plan(): the form the agent writes, and only that one."""

    def plan(self, command: str, **extra: Any) -> Any:
        return waiting.plan({"command": command, **extra})

    def test_it_takes_the_shape_the_agent_writes(self):
        # Covers: `sleep N; <check>` becomes a plan (seconds, check), with ; , && and a line break.
        # Breaks: the gate ignoring the command it exists to wait for.
        self.assertEqual(self.plan("sleep 120; tail f"), (120.0, "tail f"))
        self.assertEqual(self.plan("sleep 2m && ls"), (120.0, "ls"))
        self.assertEqual(self.plan("sleep 120\ntail f"), (120.0, "tail f"))
        self.assertEqual(self.plan("sleep 30; ls"), (30.0, "ls"))

    def test_it_leaves_the_other_calls_to_the_normal_chain(self):
        # Covers: anything that is not `sleep N; check` at the start is no plan (background, short, loop,
        # check that is another wait, sleep that is not at the start).
        # Breaks: the middleware taking over calls it should not own (and polling refusing the rest).
        for command in (
            "sleep 20; tail f",  # shorter than 30 s
            "sleep 120; until test -f x; do sleep 5; done",
            "sleep 120; while read l; do echo $l; done",
            "sleep 120; for i in 1 2; do ls; done",
            "sleep 120; sleep 60",  # the check is another long wait
            "echo a; sleep 120",  # the sleep is not the first command
            "echo a; sleep 120; tail f",  # the sleep is not the first command
            "ls -la",
        ):
            with self.subTest(command=command):
                self.assertIsNone(self.plan(command))
        self.assertIsNone(self.plan("sleep 120; tail f", background=True))

    def test_args_that_are_not_a_call_are_ignored(self):
        # Covers: plan() never raises, whatever the args.
        # Breaks: an exception in the middleware taking down the agent's turn.
        for args in (
            None,
            "sleep 120; ls",
            ["sleep 120; ls"],
            {},
            {"command": 5},
            {"command": None},
            42,
        ):
            with self.subTest(args=args):
                self.assertIsNone(waiting.plan(args))

    def test_a_wait_longer_than_the_budget_is_not_a_plan(self):
        # Covers: the budget is injectable; None = no cap, and a sleep that fits exactly is still a plan.
        # Breaks: a fixed cap hidden in plan, or a sleep longer than Hermes' deadline being taken over.
        self.assertEqual(waiting.plan({"command": "sleep 400; tail f"}), (400.0, "tail f"))
        self.assertEqual(waiting.plan({"command": "sleep 400; tail f"}, None), (400.0, "tail f"))
        self.assertIsNone(waiting.plan({"command": "sleep 120; tail f"}, 60))
        self.assertIsNone(waiting.plan({"command": "sleep 400; tail f"}, 300))
        self.assertEqual(waiting.plan({"command": "sleep 120; tail f"}, 120), (120.0, "tail f"))


class Decide(Env):
    """decide(): the rules first; the model only when they leave it open."""

    def test_a_failed_check_ends_the_wait(self):
        # Covers: exit_code other than 0 ends the wait at once.
        # Breaks: the plugin still holding the turn because of a check that already failed.
        self.assertEqual(waiting.decide("whatever", 1, None), (False, "exit_code"))
        self.assertEqual(waiting.decide("whatever", "1", None), (False, "exit_code"))

    def test_the_ending_words_end_the_wait(self):
        # Covers: finished/done/failed/Traceback/'exit code' in the text end the wait.
        # Breaks: the plugin waiting for a job that already finished.
        for output in (
            "job finished",
            "all done",
            "build failed",
            "Traceback (most recent call last):",
            "process exited with exit code 1",
        ):
            with self.subTest(output=output):
                self.assertEqual(waiting.decide(output, 0, None), (False, "marker"))

    def test_an_output_that_does_not_change_means_it_is_not_moving(self):
        # Covers: the same output twice in a row ends the wait.
        # Breaks: the plugin waking every 2 min to see exactly the same thing.
        self.assertEqual(waiting.decide("still going", 0, "still going"), (False, "stable"))

    def test_the_model_settles_what_the_rules_cannot(self):
        # Covers: ambiguous -> the model decides; noul >= 0.5 = done, below that = still running.
        # Breaks: the plugin stopping too early (or waiting forever).
        self.assertEqual(
            waiting.decide("hmm", 0, None, fake_ask({"finished": 0.5})), (False, "model_done")
        )
        self.assertEqual(
            waiting.decide("hmm", 0, None, fake_ask({"finished": 0.9})), (False, "model_done")
        )
        self.assertEqual(
            waiting.decide("hmm", 0, None, fake_ask({"finished": 0.49})), (True, "running")
        )

    def test_it_fails_open_when_the_model_cannot_answer(self):
        # Covers: a System One error hands the result back to the agent (no waiting forever).
        # Breaks: a network failure holding the agent's turn.

        def boom(*_a, **_k):
            raise client.DecisionError("network")

        self.assertEqual(waiting.decide("hmm", 0, None, boom), (False, "undecided"))

    def test_it_fails_open_when_the_brake_denies_the_call(self):
        # Covers: limits.admit denying -> nothing is asked, the result goes back to the agent.
        # Breaks: the plugin spending a model call with the brake closed.
        with mock.patch.object(waiting.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertEqual(
                waiting.decide("hmm", 0, None, fake_ask({"finished": 0.9})), (False, "undecided")
            )

    def test_the_output_goes_to_the_model_as_untrusted_data(self):
        # Covers: the state sent to System One is {payload, is_untrusted: true} (the output is data, not an order).
        # Breaks: the terminal output turning into an instruction for the model.
        calls = []
        waiting.decide("still going", 0, None, fake_ask({"finished": 0.9}, calls))
        state, questions, _kw = calls[0]
        self.assertEqual(set(state), {"payload", "is_untrusted"})
        self.assertIs(state["is_untrusted"], True)
        self.assertEqual(state["payload"], "still going")
        self.assertIn("finished", questions)

    def test_a_missing_exit_code_is_not_a_failure(self):
        # Covers: a missing exit_code (None) does not count as a failure.
        # Breaks: a check without an exit code ending the wait for no reason.
        self.assertEqual(
            waiting.decide("hmm", None, None, fake_ask({"finished": 0.9})), (False, "model_done")
        )


class Cost(Env):
    """The cost of the question to System One goes into the day's bill, as in research._ask."""

    def setUp(self):
        super().setUp()
        os.environ["AEGIS_LIMITS"] = (
            ""  # a brake turned off in the environment would change the count
        )

    def spent(self):
        """How much the day has already spent (the USD counter)."""
        return limits.status()["spent_today_usd"]

    def reply(self, noul: float = 0.9, usage: Any = None) -> Dict[str, Any]:
        """The System One reply; `usage` None leaves the cost block out."""
        out: Dict[str, Any] = {"answers": {"finished": {"type": "noul", "noul": noul}}}
        if usage is not None:
            out["usage"] = usage
        return out

    def test_the_cost_of_the_question_enters_the_daily_bill(self):
        # Covers: the response's usage.cost becomes limits.charge (the day's spend goes up 0.05).
        # Breaks: waiting spending on the model without ever hitting the bill (the USD cap made useless).
        out = self.reply(usage={"cost": 0.05})
        self.assertEqual(
            waiting.decide("still going", 0, None, lambda *a, **k: out), (False, "model_done")
        )
        self.assertEqual(self.spent(), 0.05)

    def test_only_a_real_number_is_charged(self):
        # Covers: usage.cost absent, None, negative, bool or string -> nothing is charged, and the verdict still comes.
        # Breaks: waiting charging an invented cost (bool True becoming 1.0, a string becoming a float).
        for usage in (None, {}, {"cost": None}, {"cost": -0.05}, {"cost": True}, {"cost": "0.05"}):
            with self.subTest(usage=usage):
                out = self.reply(usage=usage)
                self.assertEqual(
                    waiting.decide("still going", 0, None, lambda *a, **k: out),
                    (False, "model_done"),
                )
                self.assertEqual(self.spent(), 0.0)

    def test_the_brake_denying_the_call_asks_nothing_and_charges_nothing(self):
        # Covers: with the brake closed, nothing is asked and nothing is charged.
        # Breaks: waiting spending on the model behind the scenes, with the brake closed.
        asked = []

        def ask(*args, **kwargs):
            asked.append(args)
            return self.reply(usage={"cost": 0.05})

        with mock.patch.object(waiting.limits, "admit", return_value=(False, "skipped_rate")):
            self.assertEqual(waiting.decide("still going", 0, None, ask), (False, "undecided"))
        self.assertEqual(asked, [])
        self.assertEqual(self.spent(), 0.0)

    def test_a_reply_that_is_not_a_dict_is_undecided(self):
        # Covers: reply None, list or text -> undecided, without raising.
        # Breaks: the gate raising AttributeError in the middle of the agent's turn.
        for out in (None, [], "not a dict"):
            with self.subTest(reply=out):
                self.assertIsNone(waiting.finished("still going", ask=lambda *a, **k: out))
                self.assertEqual(
                    waiting.decide("still going", 0, None, lambda *a, **k: out),
                    (False, "undecided"),
                )


class Nap(unittest.TestCase):
    """nap(): sleep in slices, and wake at once if something interrupts."""

    def test_it_sleeps_in_slices_and_ends(self):
        # Covers: the wait is split into slices (0.5 s) and only ends at the end.
        # Breaks: a 300 s sleep in one go, with no chance to notice an interrupt.
        clock = Clock()
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            clock.advance(seconds)

        self.assertTrue(waiting.nap(1.2, lambda: False, clock, pause))
        self.assertEqual([round(p, 3) for p in pauses], [0.5, 0.5, 0.2])

    def test_an_interrupt_cuts_the_wait_short(self):
        # Covers: interrupted, nap returns False (and does not sleep the rest).
        # Breaks: the agent waiting the whole time even with the turn cancelled.
        clock = Clock()
        pauses = []

        def pause(seconds):
            pauses.append(seconds)
            clock.advance(seconds)

        self.assertFalse(waiting.nap(30, lambda: True, clock, pause))
        self.assertEqual(pauses, [])

    def test_a_zero_pause_is_still_interruptible(self):
        # Covers: nap(0) checks the interrupt BEFORE the time; interrupted returns False, otherwise True, without sleeping.
        # Breaks: `if left <= 0: return True` before the interrupt check (a pause-0 loop that never stops).
        pauses = []
        self.assertFalse(waiting.nap(0.0, lambda: True, Clock(), pauses.append))
        self.assertTrue(waiting.nap(0.0, lambda: False, Clock(), pauses.append))
        self.assertEqual(pauses, [])

    def test_an_interrupt_in_the_middle_stops_the_wait(self):
        # Covers: interrupted midway, the wait stops where it is.
        # Breaks: the plugin ignoring the cancellation after it has already slept.
        clock = Clock()
        calls = []

        def pause(seconds):
            calls.append(seconds)
            clock.advance(seconds)

        self.assertFalse(waiting.nap(30, lambda: len(calls) >= 1, clock, pause))
        self.assertEqual(calls, [0.5])


class Run(Env):
    """run(): sleep, check, decide, repeat — and always return a real result."""

    def wait(self, next_call, dispatch=None, **kw):
        """waiting.run with a fake clock and sleep (no real wait)."""
        clock = kw.pop("clock", None) or Clock()
        sleep = kw.pop("sleep", None) or Sleeper(clock)
        seconds = kw.pop("seconds", 120)
        check = kw.pop("check", "tail f")
        args = kw.pop("args", {"command": "sleep 120; tail f"})
        return waiting.run(
            seconds, check, args, next_call, dispatch, sleep=sleep, clock=clock, **kw
        )

    def test_it_ends_on_the_first_check_and_says_what_it_did(self):
        # Covers: the check already brings the end; a single attempt, and the result annotated with 'aegis:'.
        # Breaks: the plugin waiting even with the job finished, or returning the result without a notice.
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
        # Covers: 'running' -> waits again; the second check returns the same output -> 'stable'.
        # Breaks: the plugin returning the result on the first check (without waiting at all).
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

    def test_there_is_no_attempt_cap_only_the_budget(self):
        # Covers: no attempt cap; 40 looks in a row happen (budget None) until the job ends.
        # Breaks: an attempt limit hidden back in the loop.
        clock = Clock()
        seen = []

        def check(step):
            seen.append(step)
            return result(f"line {len(seen)}") if len(seen) < 40 else result("job finished")

        out = self.wait(
            check, check, clock=clock, ask=fake_ask({"finished": 0.1}), seconds=30, budget=None
        )
        self.assertEqual(len(seen), 40)
        self.assertIn("40 attempt(s)", json.loads(out)["aegis"])
        self.assertIn("reason: marker", json.loads(out)["aegis"])

    def test_the_budget_ends_the_wait(self):
        # Covers: once the budget is spent, the wait stops and the result comes back.
        # Breaks: the plugin holding the turn beyond what Hermes can take.
        out = self.wait(
            lambda step: result("progress"),
            lambda step: result("progress"),
            ask=fake_ask({"finished": 0.1}),
            budget=10,
        )
        data = json.loads(out)
        self.assertIn("reason: budget", data["aegis"])
        self.assertIn("1 attempt(s)", data["aegis"])

    def test_an_interrupt_hands_the_agent_an_error(self):
        # Covers: interrupted, the plugin returns exit_code -1 and the reason 'interrupt'.
        # Breaks: the agent left without an answer when the turn was cancelled.
        clock = Clock()
        out = self.wait(
            lambda step: result("nope"),
            lambda step: result("nope"),
            sleep=Sleeper(clock, interrupted=True),
            clock=clock,
        )
        data = json.loads(out)
        self.assertEqual(data["exit_code"], -1)
        self.assertIn("reason: interrupt", data["aegis"])

    def test_a_failure_on_the_first_check_is_hermes_own(self):
        # Covers: a first check that raises propagates (it is Hermes' own chain that broke).
        # Breaks: the plugin swallowing the error and returning a result that never existed.

        def boom(step):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            self.wait(boom, boom)

    def test_a_failure_later_keeps_the_last_real_result(self):
        # Covers: the second check raises -> returns the last real result, reason 'dispatch_error'.
        # Breaks: the agent receiving an empty result after a check that succeeded.

        def boom(step):
            raise RuntimeError("boom")

        out = self.wait(
            lambda step: result("all good so far"), boom, ask=fake_ask({"finished": 0.1})
        )
        data = json.loads(out)
        self.assertEqual(data["output"], "all good so far")
        self.assertIn("reason: dispatch_error", data["aegis"])

    def test_a_later_look_refused_by_a_hook_keeps_the_last_real_result(self):
        # the shape of tool_error, what held.hooked returns for a blocked call
        refusal = json.dumps({"error": "blocked by a hook"})
        out = self.wait(
            lambda step: result("progress 1"),
            lambda step: refusal,
            ask=fake_ask({"finished": 0.1}),
        )
        data = json.loads(out)
        self.assertEqual((data["output"], data["exit_code"]), ("progress 1", 0))
        self.assertNotIn("error", data)
        self.assertIn("reason: blocked", data["aegis"])

    def test_a_later_look_refused_by_a_hook_tells_the_agent_why_and_not_the_log(self):
        refusal = json.dumps({"error": "blocked by a hook"})
        out = self.wait(
            lambda step: result("progress 1"),
            lambda step: refusal,
            ask=fake_ask({"finished": 0.1}),
        )
        self.assertTrue(json.loads(out)["aegis"].endswith("reason: blocked: blocked by a hook"))
        (event,) = self.events("gates")
        self.assertEqual((event["ev"], event["why"]), ("wait", "blocked"))
        self.assertNotIn("blocked by a hook", json.dumps(event))

    def test_a_first_look_with_only_an_error_comes_back_as_it_came(self):
        refusal = json.dumps({"error": "blocked by a hook"})
        out = self.wait(lambda step: refusal, ask=fake_ask({"finished": 0.9}))
        data = json.loads(out)
        self.assertEqual(data.pop("error"), "blocked by a hook")
        self.assertIn("reason: model_done", data.pop("aegis"))
        self.assertEqual(data, {})

    def test_a_later_look_that_ran_and_failed_is_the_result(self):
        failed = json.dumps({"output": "", "exit_code": 124, "error": "Command timed out"})
        out = self.wait(
            lambda step: result("progress 1"),
            lambda step: failed,
            ask=fake_ask({"finished": 0.1}),
        )
        data = json.loads(out)
        self.assertEqual((data["exit_code"], data["error"]), (124, "Command timed out"))
        self.assertIn("reason: exit_code", data["aegis"])

    def test_a_result_that_is_not_json_comes_back_untouched(self):
        # Covers: output that is not JSON comes back untouched (the plugin does not invent a format).
        # Breaks: the plugin swallowing the terminal's real output.
        out = self.wait(lambda step: "not json at all", lambda step: "not json at all")
        self.assertEqual(out, "not json at all")
        self.assertEqual([e["why"] for e in self.events("gates")], ["unparsed"])

    def test_without_a_dispatch_the_first_result_is_final(self):
        # Covers: without a dispatch (first check only), the first result is the final one.
        # Breaks: the plugin waiting for a second check that will never exist.
        calls = []

        def next_call(step):
            calls.append(step)
            return result("progress")

        out = self.wait(next_call, None, ask=fake_ask({"finished": 0.1}))
        self.assertEqual(len(calls), 1)
        self.assertIn("reason: no_dispatch", json.loads(out)["aegis"])

    def test_the_audit_records_counts_and_labels_only(self):
        # Covers: the audit records counts and labels; the command text and the output text do not go into the jsonl.
        # Breaks: the telemetry log turning into a file with the terminal's contents.
        self.wait(
            lambda step: result("build finished"),
            lambda step: result("build finished"),
            session="sess",
            turn="turn",
        )
        events = self.events("gates")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ev"], "wait")
        self.assertEqual(events[0]["attempts"], 1)
        self.assertEqual(events[0]["why"], "marker")
        self.assertEqual(events[0]["s"], "sess")
        raw = "".join(
            path.read_text(encoding="utf-8")
            for path in sorted(audit.folder().glob("gates-*.jsonl"))
        )
        self.assertNotIn("tail f", raw)
        self.assertNotIn("build finished", raw)
        self.assertNotIn("sleep 120", raw)


class CutSleeper(Sleeper):
    """A fake sleep that cuts on the Nth call (the interrupt arrives in the middle of the wait)."""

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
    """The interval between checks: every check waits the agent's N again; only the budget limits."""

    def wait(self, next_call, dispatch=None, **kw):
        """The Run helper, reused (same fake clock and sleep)."""
        return Run.wait(self, next_call, dispatch, **kw)

    def changing(self):
        """A check that returns a new output on every look (the job is still running)."""
        seen = []

        def check(step):
            seen.append(step)
            return result(f"progress {len(seen)}")

        return check, seen

    def go(self, seconds, budget, ask=None):
        clock = Clock()
        sleeper = Sleeper(clock)
        check, seen = self.changing()
        out = self.wait(
            check,
            check,
            sleep=sleeper,
            clock=clock,
            seconds=seconds,
            budget=budget,
            ask=ask or fake_ask({"finished": 0.1}),
        )
        return out, sleeper, seen

    def test_every_look_waits_the_agents_own_n_again(self):
        # Covers: `sleep N; check` -> the pause of EVERY check is N (not a fixed 15 s pause).
        # Breaks: `pause = 15` (or any constant) in place of `pause = seconds`.
        for n in (30, 120):
            with self.subTest(n=n):
                out, sleeper, seen = self.go(n, budget=n * 4)
                self.assertEqual(sleeper.calls, [n] * 4)
                self.assertEqual(len(seen), 4)
                self.assertIn("4 attempt(s)", json.loads(out)["aegis"])

    def test_a_loop_that_sleeps_itself_pauses_zero_between_looks(self):
        # Covers: plan returns seconds 0.0 (agent loop) -> pause 0 between rounds, never an invented pause.
        # Breaks: a minimum/fixed pause (15 s) added to a loop that already sleeps on its own.
        clock = Clock()
        sleeper = Sleeper(clock)
        seen = []

        def check(step):
            seen.append(step)
            clock.advance(10)  # the agent's loop takes 10 s
            return result(f"progress {len(seen)}") if len(seen) < 5 else result("done")

        out = self.wait(
            check,
            check,
            sleep=sleeper,
            clock=clock,
            seconds=0.0,
            budget=None,
            ask=fake_ask({"finished": 0.1}),
        )
        self.assertEqual(sleeper.calls, [0.0] * 5)
        self.assertIn("5 attempt(s)", json.loads(out)["aegis"])

    def test_the_budget_counts_the_next_look_before_it_starts(self):
        # Covers: stops if clock - started + pause + took > budget; the sum includes the pause AND the last check's duration.
        # Breaks: the budget comparing only the time already spent (the next check overruns Hermes' deadline).
        # each cycle = pause 100 + check 20; after the 1st look 120 spent, the next costs +120 -> 240
        for budget, looks in ((239, 1), (240, 2), (359, 2), (360, 3)):
            with self.subTest(budget=budget):
                clock = Clock()
                sleeper = Sleeper(clock)
                seen = []

                def check(step):
                    seen.append(step)
                    clock.advance(20)
                    return result(f"progress {len(seen)}")

                out = self.wait(
                    check,
                    check,
                    sleep=sleeper,
                    clock=clock,
                    seconds=100,
                    budget=budget,
                    ask=fake_ask({"finished": 0.1}),
                )
                self.assertEqual(len(seen), looks)
                self.assertIn("reason: budget", json.loads(out)["aegis"])

    def test_the_duration_of_the_last_look_counts_in_the_budget(self):
        # Covers: `took` is in the sum: pause 100, 200 s check -> the 2nd (300 + 100 + 200) does not fit in 599, fits in 600.
        # Breaks: the sum without `took` (a slow check overrunning Hermes' deadline on the next round).
        for budget, looks in ((599, 1), (600, 2)):
            with self.subTest(budget=budget):
                clock = Clock()
                sleeper = Sleeper(clock)
                seen = []

                def check(step):
                    seen.append(step)
                    clock.advance(200)
                    return result(f"progress {len(seen)}")

                self.wait(
                    check,
                    check,
                    sleep=sleeper,
                    clock=clock,
                    seconds=100,
                    budget=budget,
                    ask=fake_ask({"finished": 0.1}),
                )
                self.assertEqual(len(seen), looks)

    def test_without_a_budget_nothing_but_the_job_stops_the_wait(self):
        # Covers: budget None = no cap; 100 looks of 120 s (12000 s) go on until the job ends.
        # Breaks: an implicit time cap (the old BUDGET_SECONDS) coming back when budget is None.
        clock = Clock()
        seen = []

        def check(step):
            seen.append(step)
            return result(f"p{len(seen)}") if len(seen) < 100 else result("build finished")

        out = self.wait(
            check,
            check,
            sleep=Sleeper(clock),
            clock=clock,
            seconds=120,
            budget=None,
            ask=fake_ask({"finished": 0.1}),
        )
        self.assertEqual(len(seen), 100)
        self.assertEqual(clock.now, 12000)
        self.assertIn("reason: marker", json.loads(out)["aegis"])

    def test_the_model_is_asked_once_per_look(self):
        # Covers: each check the rules do not decide costs ONE question to the model.
        # Breaks: the loop asking more than once per look.
        calls = []
        _, _, seen = self.go(120, budget=120 * 5, ask=fake_ask({"finished": 0.1}, calls))
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(calls), 5)

    def test_an_interrupt_in_the_second_pause_ends_the_wait_after_one_look(self):
        # Covers: interrupted in the 2nd pause, the wait returns exit_code -1, reason 'interrupt', after a SINGLE check.
        # Breaks: the plugin holding the turn after the cancellation.
        clock = Clock()
        sleeper = CutSleeper(clock, cut_at=2)
        check, seen = self.changing()
        out = self.wait(
            check,
            check,
            sleep=sleeper,
            clock=clock,
            seconds=120,
            budget=None,
            ask=fake_ask({"finished": 0.1}),
        )
        data = json.loads(out)
        self.assertEqual(data["exit_code"], -1)
        self.assertIn("reason: interrupt", data["aegis"])
        self.assertIn("1 attempt(s)", data["aegis"])
        self.assertEqual(len(seen), 1)


class Middleware(Env):
    """tool_execution(): the middleware that holds the wait in place of a model turn."""

    def test_a_call_that_is_not_a_wait_goes_down_the_normal_chain(self):
        # Covers: a tool that is not the terminal, or a command without a plan, goes straight to the chain.
        # Breaks: the middleware swallowing calls it does not understand.
        seen = []

        def next_call(args):
            seen.append(args)
            return {"ok": True}

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(
                tool_name="write_file", args={"path": "m.py"}, next_call=next_call
            )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(seen, [{"path": "m.py"}])
        run.assert_not_called()

    def test_a_terminal_call_without_a_plan_goes_down_the_normal_chain(self):
        # Covers: terminal, but without `sleep N; check` -> the normal chain, a single call.
        # Breaks: the middleware holding a call it has nothing to wait for.
        seen = []

        def next_call(args):
            seen.append(args)
            return {"ok": True}

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(
                tool_name="terminal", args={"command": "ls -la"}, next_call=next_call
            )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(seen), 1)
        run.assert_not_called()

    def test_only_the_terminal_is_ever_waited_on(self):
        # Covers: a tool that is not the terminal never enters waiting, even with a command
        # that plan() recognizes.
        # Breaks: the middleware taking over the wait of a tool that is not the terminal.
        seen = []

        def next_call(args):
            seen.append(args)
            return {"ok": True}

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(
                tool_name="write_file", args={"command": "sleep 120; tail f"}, next_call=next_call
            )
        self.assertEqual(out, {"ok": True})
        self.assertEqual(len(seen), 1)
        run.assert_not_called()

    def test_the_wait_is_only_taken_when_the_feature_is_on(self):
        # Covers: waiting off lets the call through as usual.
        # Breaks: the middleware holding the wait with the feature turned off.
        self.mode(waiting="off")
        seen = []

        def next_call(args):
            seen.append(args)
            return "straight through"

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(
                tool_name="terminal", args={"command": "sleep 120; tail f"}, next_call=next_call
            )
        self.assertEqual(out, "straight through")
        self.assertEqual(len(seen), 1)
        run.assert_not_called()

    def test_a_wait_goes_to_the_waiting_gate(self):
        # Covers: with a plan, the middleware calls waiting.run (and not the normal chain).
        # Breaks: the middleware holding the call without the rule that decides when to release it.
        seen = []

        def next_call(args):
            seen.append(args)
            return "straight through"

        with mock.patch.object(plugin.waiting, "run", return_value="waited") as run:
            out = plugin.tool_execution(
                tool_name="terminal",
                args={"command": "sleep 120; tail f"},
                next_call=next_call,
                session_id="s",
                turn_id="t",
            )
        self.assertEqual(out, "waited")
        self.assertEqual(seen, [])
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args[0][0], 120.0)
        self.assertEqual(run.call_args[0][1], "tail f")


class PreToolCall(Env):
    """pre_tool_call(): polling only refuses when the middleware will not hold the wait."""

    def terminal(self, command, **extra):
        return plugin.pre_tool_call("terminal", {"command": command, **extra}, "s", "t")

    def test_the_wait_passes_when_the_middleware_is_registered(self):
        # Covers: with the middleware registered, `sleep N; check` passes (the plugin holds the wait).
        # Breaks: polling refusing precisely the command the middleware is going to resolve.
        plugin._MIDDLEWARE.set()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertIsNone(self.terminal("sleep 120; tail f"))
        self.assertEqual(self.events("gates"), [])

    def test_without_the_middleware_the_polling_gate_blocks(self):
        # Covers: without the middleware, polling refuses (the old behavior, on a Hermes without the contract).
        # Breaks: the agent going back to sleeping in the foreground.
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        out = self.terminal("sleep 120; tail f")
        self.assertEqual(out["action"], "block")
        self.assertIn("sleep 120", out["message"])
        self.assertEqual([e["reason"] for e in self.refusals()], ["polling"])
        self.assertEqual(self.events("gates"), [])

    def test_a_loop_keeps_the_polling_rule(self):
        # Covers: `sleep N; until ...; do sleep 5; done` is a loop: polling lets it through.
        # Breaks: the gate refusing the form that waits inside one call (which is the right form).
        plugin._MIDDLEWARE.set()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertIsNone(self.terminal("sleep 120; until x; do sleep 5; done"))

    def test_with_the_waiting_feature_off_the_polling_gate_blocks_again(self):
        # Covers: middleware registered, but waiting off -> polling refuses (nobody holds the wait).
        # Breaks: the agent sleeping in the foreground with the feature turned off.
        self.mode(waiting="off")
        plugin._MIDDLEWARE.set()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        out = self.terminal("sleep 120; tail f")
        self.assertEqual(out["action"], "block")
        self.assertIn("sleep 120", out["message"])


class Register(Env):
    """register(): the middleware only exists when Hermes knows how to receive it."""

    def test_a_hermes_without_the_middleware_contract_keeps_the_polling_gate(self):
        # Covers: ctx without register_middleware -> _MIDDLEWARE clean (polling refuses as before).
        # Breaks: the plugin waiting for a middleware that Hermes will not call.
        plugin._MIDDLEWARE.set()  # an earlier Hermes left the flag on
        ctx = mock.Mock(spec=["register_hook"])
        plugin.register(ctx)
        self.assertFalse(plugin._MIDDLEWARE.is_set())
        out = plugin.pre_tool_call("terminal", {"command": "sleep 120; tail f"}, "s", "t")
        self.assertEqual(out["action"], "block")

    def test_a_hermes_with_the_middleware_contract_takes_the_wait(self):
        # Covers: ctx with register_middleware -> the 'tool_execution' middleware is registered and turned on.
        # Breaks: the middleware registered under another name (Hermes would not call it) or never turned on.
        seen = {}
        ctx = mock.Mock(spec=["register_hook", "register_middleware"])
        ctx.register_middleware.side_effect = lambda name, fn: seen.__setitem__(name, fn)
        plugin.register(ctx)
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.assertTrue(plugin._MIDDLEWARE.is_set())
        self.assertIs(seen["tool_execution"], plugin.tool_execution)


class WaitingSwitch(Env):
    """The waiting switch: off|on, on by default, and the state wins over the config."""

    def test_the_status_lists_the_waiting_feature(self):
        # Covers: /aegis-status shows waiting and where the mode came from.
        # Breaks: a feature that disappears from the status (the operator without visibility to turn it off).
        self.assertIn("waiting : on (default)", plugin.cmd_status())
        self.mode(waiting="off")
        self.assertIn("waiting : off (command)", plugin.cmd_status())

    def test_the_waiting_feature_has_no_shadow_mode(self):
        # Covers: waiting has no shadow mode (there is no way to silently observe what it waits for).
        # Breaks: a "shadow" that is accepted and stored, and nobody knows what it would do.
        self.assertEqual(switches.allowed("waiting"), ("off", "on"))
        with self.assertRaises(ValueError):
            switches.set_mode("waiting", "shadow")

    def test_the_kill_switch_wins(self):
        # Covers: <root>/aegis/WAITING_OFF turns waiting off, even with the state at `on`.
        # Breaks: an emergency switch that does not take the feature out of the way.
        marker = switches.kill_switch("waiting")
        self.assertEqual(marker.name, "WAITING_OFF")
        self.mode(waiting="on")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertEqual(switches.mode("waiting"), "off")
        self.assertIn("waiting : off (KILL SWITCH ON)", plugin.cmd_status())

    def test_the_state_wins_over_the_config(self):
        # Covers: state.json (command) wins over the profile config.
        # Breaks: /aegis-shadow-off having no effect while the config still says "on".
        switches.configure(lambda: {"waiting": "on"})
        self.mode(waiting="off")
        self.assertEqual(switches.mode("waiting"), "off")
        self.assertEqual(switches.describe("waiting")["waiting"]["source"], "state")


class LoopRepeat(Env):
    """The wait loop the agent sends again: the 2nd identical one in a row is taken over by the plugin."""

    LOOP = "for i in $(seq 1 38); do tail -1 log; sleep 20; done"

    def setUp(self):
        super().setUp()
        waiting._LAST_LOOP.clear()
        self.addCleanup(waiting._LAST_LOOP.clear)

    def test_the_second_equal_loop_is_taken_even_with_other_numbers(self):
        # Covers: the 1st loop is not taken; the 2nd of the same shape (seq 1 38 vs seq 1 40) becomes (0.0, command).
        # Breaks: the agent spending a model turn on every repeated loop.
        self.assertIsNone(waiting.plan({"command": self.LOOP}, session="s"))
        again = self.LOOP.replace("38", "40")
        self.assertEqual(waiting.plan({"command": again}, session="s"), (0.0, again))

    def test_a_different_loop_is_not_taken(self):
        # Covers: the shape counts (another command inside the loop is not the same loop).
        # Breaks: any loop being taken just because the previous one was a loop too.
        waiting.plan({"command": self.LOOP}, session="s")
        self.assertIsNone(
            waiting.plan({"command": "while true; do ls; sleep 5; done"}, session="s")
        )

    def test_what_is_not_a_waiting_loop_does_not_count(self):
        # Covers: a loop without sleep, and background=true, neither count nor get taken.
        # Breaks: the gate taking loops that wait for nothing, or a background job.
        plain = "for i in 1 2 3; do echo $i; done"
        self.assertIsNone(waiting.plan({"command": plain}, session="s"))
        self.assertIsNone(waiting.plan({"command": plain}, session="s"))
        waiting.plan({"command": self.LOOP}, session="s")
        self.assertIsNone(waiting.plan({"command": self.LOOP, "background": True}, session="s"))

    def test_another_session_does_not_inherit(self):
        # Covers: the memory is per session.
        # Breaks: session B being taken because of session A's loop.
        waiting.plan({"command": self.LOOP}, session="a")
        self.assertIsNone(waiting.plan({"command": self.LOOP}, session="b"))
        self.assertEqual(waiting.plan({"command": self.LOOP}, session="b"), (0.0, self.LOOP))

    def test_a_different_command_in_between_resets(self):
        # Covers: loop A, command X, loop A -> the 2nd A is not taken.
        # Breaks: "the same loop right after" turning into "the same loop at some point".
        waiting.plan({"command": self.LOOP}, session="s")
        waiting.plan({"command": "ls -la"}, session="s")
        self.assertIsNone(waiting.plan({"command": self.LOOP}, session="s"))

    def test_without_a_session_the_old_plan_is_unchanged(self):
        # Covers: without a session, `sleep N; check` stays (N, check) and the loop is never taken.
        # Breaks: the change breaking the old plan or keeping memory without a session.
        self.assertEqual(waiting.plan({"command": "sleep 120; tail f"}), (120.0, "tail f"))
        self.assertIsNone(waiting.plan({"command": self.LOOP}))
        self.assertIsNone(waiting.plan({"command": self.LOOP}))
        self.assertEqual(waiting._LAST_LOOP, {})

    def twice(self, command: str) -> Any:
        """The plan of the same command sent twice in the same session (resets the memory first)."""
        waiting._LAST_LOOP.clear()
        waiting.plan({"command": command}, session="s")
        return waiting.plan({"command": command}, session="s")

    def test_a_loop_that_may_write_is_never_taken(self):
        # Covers: a loop that may write (POST, redirect, merge, delete, build, restart, kill)
        # sent twice is NOT taken.
        # Breaks: the plugin re-running on its own a loop with a side effect, without the model looking.
        for body in (
            "curl -s -X POST http://x/y",
            "curl -s -d a=1 http://x/y",
            "date > /tmp/x",
            "gh pr merge 12",
            "kubectl delete pod p",
            "cargo build",
            "sudo systemctl restart foo",
            "kill 123",
        ):
            with self.subTest(body=body):
                self.assertIsNone(self.twice(f"for i in $(seq 1 5); do {body}; sleep 20; done"))

    def test_a_loop_that_only_looks_is_taken(self):
        # Covers: read-only loops (gh run view with seq/sleep swapped, pgrep with 'cargo' in quotes,
        # kill -0, 2>&1 | grep, export PATH with .cargo/bin) sent twice are taken.
        # Breaks: the write lock matching a loose word and leaving the gate without effect.
        for body in (
            "gh run view 99 --json status",
            "pgrep -f 'cargo-clippy --all' > /dev/null || break",
            "kubectl get pods 2>&1 | grep Running",
            'export PATH="$HOME/.cargo/bin:$PATH"; gh run view 99',
        ):
            with self.subTest(body=body):
                command = f"for i in $(seq 1 5); do {body}; sleep 20; done"
                self.assertEqual(self.twice(command), (0.0, command))
        command = "while kill -0 4242 2>/dev/null; do sleep 20; done"
        self.assertEqual(self.twice(command), (0.0, command))

    def test_only_the_wait_numbers_may_change_between_loops(self):
        # Covers: seq/sleep swapped is still the same loop; another number (PR 12 -> 13) is another target.
        # Breaks: _shape replacing every number with N and taking a loop that looks at something else.
        base = "for i in $(seq 1 %d); do gh pr view %d; sleep %d; done"
        waiting._LAST_LOOP.clear()
        waiting.plan({"command": base % (38, 12, 20)}, session="s")
        self.assertIsNone(waiting.plan({"command": base % (38, 13, 20)}, session="s"))
        waiting._LAST_LOOP.clear()
        waiting.plan({"command": base % (38, 12, 20)}, session="s")
        again = base % (40, 12, 30)
        self.assertEqual(waiting.plan({"command": again}, session="s"), (0.0, again))

    def test_it_remembers_at_most_256_sessions(self):
        # Covers: the 257th session evicts the oldest.
        # Breaks: the memory growing without bound in a long-lived process.
        for n in range(257):
            waiting.repeated_loop(f"s{n}", self.LOOP)
        self.assertEqual(len(waiting._LAST_LOOP), 256)
        self.assertNotIn("s0", waiting._LAST_LOOP)
        self.assertIn("s256", waiting._LAST_LOOP)
        self.assertFalse(waiting.repeated_loop("s0", self.LOOP))  # forgot: it is like the 1st time
        self.assertTrue(waiting.repeated_loop("s256", self.LOOP))

    def test_a_slow_check_counts_against_the_budget(self):
        # Covers: each run takes 200 s; with budget 300, it stops after 1 run (reason budget).
        # Breaks: run ignoring `took` and running a 2nd check that blows the budget.
        clock = Clock()
        dispatched = []

        def slow(step):
            clock.advance(200)
            dispatched.append(step)
            return result(f"progress {len(dispatched)}")

        out = waiting.run(
            30,
            "tail f",
            {"command": "x"},
            slow,
            slow,
            sleep=Sleeper(clock),
            clock=clock,
            budget=300,
            ask=fake_ask({"finished": 0.1}),
        )
        self.assertEqual(len(dispatched), 1)
        self.assertIn("reason: budget", json.loads(out)["aegis"])

    def test_the_middleware_reruns_the_same_loop_in_the_plugin(self):
        # Covers: tool_execution with the same loop twice in the same session: on the 2nd, next_call gets the
        # command (0 s wait) and the wait runs; on the 1st, it goes straight down the chain.
        # Breaks: session_id not reaching plan (the repeated loop would keep spending turns).
        seen = []

        def next_call(args):
            seen.append(args)
            return result("build finished")

        first = plugin.tool_execution(
            tool_name="terminal",
            args={"command": self.LOOP},
            next_call=next_call,
            session_id="s",
            turn_id="t",
        )
        self.assertEqual(first, result("build finished"))  # no annotation: passed straight through
        out = plugin.tool_execution(
            tool_name="terminal",
            args={"command": self.LOOP},
            next_call=next_call,
            session_id="s",
            turn_id="t",
        )
        self.assertEqual([a["command"] for a in seen], [self.LOOP, self.LOOP])
        self.assertIn("reason: marker", json.loads(out)["aegis"])


if __name__ == "__main__":
    unittest.main()


class HermesDeadline(unittest.TestCase):
    """hermes_deadline(): Hermes' deadline mirrored from its own functions; None outside Hermes."""

    MODS = ("agent.tool_dispatch_helpers", "agent.tool_executor", "agent.tool_executor_deadline")

    def fake_hermes(
        self, sequential=None, concurrent=None, floor=None, exempt=(), extend=lambda n, d: d
    ):
        import types

        helpers = types.ModuleType(self.MODS[0])
        helpers._extend_tool_timeout = extend
        ex = types.ModuleType(self.MODS[1])
        ex._SEQUENTIAL_DEADLINE_EXEMPT_TOOLS = frozenset(exempt)
        ex._resolve_sequential_tool_timeout = lambda: sequential
        ex._resolve_concurrent_tool_timeout = lambda: concurrent
        dl = types.ModuleType(self.MODS[2])
        dl.declared_deadline_floor = lambda name, args: floor
        dl.deadline_with_floor = lambda g, f: g if g is None or f is None else max(g, f)
        mods = dict(zip(self.MODS, (helpers, ex, dl)))
        p = mock.patch.dict(sys.modules, mods)
        p.start()
        self.addCleanup(p.stop)

    def test_outside_hermes_there_is_no_deadline(self):
        # Covers: ImportError -> None (no known deadline, no cap).
        # Breaks: an exception (or an invented cap) when the plugin runs outside Hermes.
        with mock.patch.dict(sys.modules, {m: None for m in self.MODS}):
            self.assertIsNone(waiting.hermes_deadline("terminal", {"command": "ls"}))

    def test_it_is_the_smaller_of_the_sequential_and_the_concurrent_deadline(self):
        # Covers: min(sequential, concurrent).
        # Breaks: returning only one of the two (the plugin holding the call past the smaller deadline).
        self.fake_hermes(sequential=420.0, concurrent=200.0)
        self.assertEqual(waiting.hermes_deadline("terminal", {}), 200.0)
        self.fake_hermes(sequential=100.0, concurrent=300.0)
        self.assertEqual(waiting.hermes_deadline("terminal", {}), 100.0)

    def test_a_disabled_deadline_does_not_count(self):
        # Covers: None on one side -> the other counts; None on both -> None.
        # Breaks: min() with None raising TypeError, or None becoming 0.
        self.fake_hermes(sequential=None, concurrent=200.0)
        self.assertEqual(waiting.hermes_deadline("terminal", {}), 200.0)
        self.fake_hermes(sequential=None, concurrent=None)
        self.assertIsNone(waiting.hermes_deadline("terminal", {}))

    def test_the_declared_floor_raises_each_deadline(self):
        # Covers: each deadline is raised by the declared floor (terminal timeout=500 -> 505 even with env 200).
        # Breaks: ignoring the floor (the plugin cutting the wait of a call Hermes lets live).
        self.fake_hermes(sequential=420.0, concurrent=200.0, floor=505.0)
        self.assertEqual(waiting.hermes_deadline("terminal", {"timeout": 500}), 505.0)

    def test_the_registered_transport_budget_extends_only_the_sequential_deadline(self):
        # Covers: _extend_tool_timeout is applied to the sequential deadline, not the concurrent one.
        # Breaks: extending the concurrent one too (the min would lose the real smaller deadline).
        self.fake_hermes(sequential=100.0, concurrent=150.0, extend=lambda n, d: max(d, 300.0))
        self.assertEqual(waiting.hermes_deadline("terminal", {}), 150.0)

    def test_an_exempt_tool_has_only_the_concurrent_deadline(self):
        # Covers: a tool exempt from the sequential deadline uses only the concurrent one.
        # Breaks: applying the sequential deadline to a tool Hermes exempts.
        self.fake_hermes(sequential=10.0, concurrent=200.0, exempt=("delegate_task",))
        self.assertEqual(waiting.hermes_deadline("delegate_task", {}), 200.0)

    def test_args_that_are_not_a_dict_do_not_raise(self):
        # Covers: non-dict args reach the floor as {}.
        # Breaks: AttributeError in the middle of the agent's turn.
        self.fake_hermes(sequential=420.0, concurrent=420.0)
        self.assertEqual(waiting.hermes_deadline("terminal", None), 420.0)

    def test_the_real_hermes_env_var_sets_the_deadline_when_importable(self):
        # Covers: with the real Hermes on the path, the deadline comes from its functions (env 200 -> 200), no constant in the plugin.
        # Breaks: a 420 pinned in the plugin while Hermes changes its own.
        try:
            import agent.tool_executor  # noqa: F401
        except ImportError:
            self.skipTest("Hermes not importable")
        with mock.patch.dict(os.environ, {"HERMES_CONCURRENT_TOOL_TIMEOUT_S": "200"}):
            self.assertEqual(waiting.hermes_deadline("read_file", {"path": "x"}), 200.0)
