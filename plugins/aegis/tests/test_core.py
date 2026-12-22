"""aegis.core, offline. Every reply is faked through ``transport``; every file is in a temp dir."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from aegis.core import client, keystore, limits, privacy, switches  # noqa: E402

KEY = "k" * 32
_ENV = ("HERMES_HOME", "OPENROUTER_API_KEY", "AEGIS_LIMITS")


class Isolated(unittest.TestCase):
    """No test may read or write the real ~/.hermes or a real key."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if k not in _ENV}
        env["HERMES_HOME"] = str(self.tmp / "hermes")
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        # Stand-ins for the host's modules, so the result is the same with or without Hermes importable.
        constants = types.ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: Path(os.environ["HERMES_HOME"])
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name, default=None: os.environ.get(name, default)
        agent = types.ModuleType("agent")
        agent.secret_scope = scope
        mods = mock.patch.dict(
            sys.modules,
            {"hermes_constants": constants, "agent": agent, "agent.secret_scope": scope},
        )
        mods.start()
        self.addCleanup(mods.stop)


def reply(answers, **extra):
    return json.dumps({"answers": answers, **extra}).encode()


class Scripted:
    """Transport that returns queued bytes or raises queued errors."""

    def __init__(self, *steps):
        self.steps, self.bodies, self.headers = list(steps), [], []

    def __call__(self, body, headers, timeout):
        self.bodies.append(body)
        self.headers.append(headers)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


NOUL = {"risky": client.noul("Is it risky?")}
CHOICE = {"pick": client.choice("Which one?", {"a": "first", "b": "second"})}
SCORE = {"hard": client.score("How hard?", ["easy", "medium", "hard"])}
OK = reply({"risky": {"type": "noul", "noul": 0.5}})


def ask(questions, transport, **kw):
    return client.ask(
        "state", questions, api_key=KEY, transport=transport, timeout=kw.pop("timeout", 2), **kw
    )


class Replies(Isolated):
    def test_metadata_comes_back(self):
        out = ask(
            NOUL,
            Scripted(
                reply(
                    {"risky": {"type": "noul", "noul": 0.25}},
                    model="jev-1.13.0",
                    usage={"input_tokens": 12},
                )
            ),
        )
        self.assertEqual(out["answers"]["risky"], {"type": "noul", "noul": 0.25})
        self.assertEqual(
            (out["answered_by"], out["input_tokens"], out["provider"]),
            ("jev-1.13.0", 12, "openrouter"),
        )

    def test_missing_metadata_is_none(self):
        out = ask(NOUL, Scripted(OK))
        self.assertIsNone(out["answered_by"])
        self.assertIsNone(out["input_tokens"])

    def test_one_request_carries_every_question_and_the_bearer_key(self):
        t = Scripted(
            reply(
                {
                    "risky": {"type": "noul", "noul": 0.1},
                    "pick": {
                        "type": "choice",
                        "choice": "a",
                        "probabilities": {"a": 0.9, "b": 0.1},
                        "confidence": 0.9,
                    },
                }
            )
        )
        ask({**NOUL, **CHOICE}, t)
        self.assertEqual(len(t.bodies), 1)
        self.assertEqual(set(json.loads(t.bodies[0])["questions"]), {"risky", "pick"})
        self.assertEqual(t.headers[0]["Authorization"], f"Bearer {KEY}")

    def test_choice_below_the_top_option_is_refused(self):
        t = Scripted(
            reply(
                {
                    "pick": {
                        "type": "choice",
                        "choice": "b",
                        "probabilities": {"a": 0.9, "b": 0.1},
                        "confidence": 0.9,
                    }
                }
            )
        )
        with self.assertRaises(client.DecisionError) as cm:
            ask(CHOICE, t)
        self.assertEqual(cm.exception.invariant, "choice_is_argmax")

    def test_choice_outside_the_options_is_malformed(self):
        t = Scripted(
            reply(
                {
                    "pick": {
                        "type": "choice",
                        "choice": "z",
                        "probabilities": {"a": 0.5, "b": 0.5},
                        "confidence": 0.5,
                    }
                }
            )
        )
        with self.assertRaises(client.DecisionError) as cm:
            ask(CHOICE, t)
        self.assertEqual(cm.exception.code, "malformed")

    def test_probabilities_that_do_not_add_up_are_refused(self):
        t = Scripted(
            reply(
                {
                    "pick": {
                        "type": "choice",
                        "choice": "a",
                        "probabilities": {"a": 0.9, "b": 0.5},
                        "confidence": 0.9,
                    }
                }
            )
        )
        with self.assertRaises(client.DecisionError) as cm:
            ask(CHOICE, t)
        self.assertEqual(cm.exception.invariant, "choice_probability_key_set")

    def test_score_that_contradicts_its_spread_is_refused(self):
        t = Scripted(
            reply(
                {
                    "hard": {
                        "type": "score",
                        "score": 2.0,
                        "probabilities": {"0": 1 / 3, "1": 1 / 3, "2": 1 / 3},
                    }
                }
            )
        )
        with self.assertRaises(client.DecisionError) as cm:
            ask(SCORE, t)
        self.assertEqual(cm.exception.invariant, "score_matches_its_distribution")

    def test_score_without_a_spread_is_kept_and_flagged(self):
        out = ask(SCORE, Scripted(reply({"hard": {"type": "score", "score": 1.0}})))
        self.assertFalse(out["answers"]["hard"]["spread_reported"])

    def test_score_off_the_rubric_is_malformed(self):
        with self.assertRaises(client.DecisionError):
            ask(SCORE, Scripted(reply({"hard": {"type": "score", "score": 9}})))

    def test_wrong_answer_type_and_non_json_are_malformed(self):
        for raw in (
            reply({"risky": {"type": "choice", "choice": "a"}}),
            b"<html>502</html>",
            b'{"x": 1}',
        ):
            with self.subTest(raw=raw[:20]), self.assertRaises(client.DecisionError) as cm:
                ask(NOUL, Scripted(raw))
            self.assertEqual(cm.exception.code, "malformed")

    def test_noul_outside_zero_one_is_malformed(self):
        for bad in (1.5, -0.1, "0.5", True, None):
            with self.subTest(bad=bad), self.assertRaises(client.DecisionError):
                ask(NOUL, Scripted(reply({"risky": {"type": "noul", "noul": bad}})))


class Boundaries(Isolated):
    def test_no_key_fails_before_any_request(self):
        with self.assertRaises(client.DecisionError) as cm:
            client.ask("s", NOUL, timeout=2)
        self.assertEqual(cm.exception.code, "no_key")

    def test_key_is_read_from_the_environment(self):
        os.environ["OPENROUTER_API_KEY"] = KEY
        t = Scripted(OK)
        client.ask("s", NOUL, transport=t, timeout=2)
        self.assertEqual(t.headers[0]["Authorization"], f"Bearer {KEY}")

    def test_no_questions_and_oversized_state(self):
        with self.assertRaises(ValueError):
            ask({}, Scripted())
        with self.assertRaises(client.DecisionError) as cm:
            client.ask(
                "x" * (client.MAX_STATE_CHARS + 1),
                NOUL,
                api_key=KEY,
                transport=Scripted(),
                timeout=2,
            )
        self.assertEqual(cm.exception.code, "state_too_large")

    def test_a_bad_question_never_reaches_the_wire(self):
        t = Scripted()
        bad = (
            {"type": "noul"},
            {"type": "wat", "instructions": "x"},
            "not a dict",
            {"type": "choice", "instructions": "Which?", "criteria": {"only": "one"}},
            {"type": "score", "instructions": "How?", "criteria": ["a", ""]},
        )
        for q in bad:
            with self.subTest(q=q), self.assertRaises(ValueError):
                ask({"q": q}, t)
        self.assertEqual(t.bodies, [])

    def test_instructions_that_repeat_the_name_ask_nothing(self):
        with self.assertRaises(ValueError):
            client.check_question("is_risky", {"type": "noul", "instructions": "Is risky"})

    def test_option_and_level_limits(self):
        many = {f"o{i}": "x" for i in range(client.MAX_CHOICE_OPTIONS + 1)}
        with self.assertRaises(ValueError):
            client.check_question(
                "q", {"type": "choice", "instructions": "Which?", "criteria": many}
            )
        levels = [str(i) for i in range(client.MAX_SCORE_LEVELS + 1)]
        with self.assertRaises(ValueError):
            client.check_question(
                "q", {"type": "score", "instructions": "How?", "criteria": levels}
            )

    def test_noul_criteria_are_true_false_or_nothing(self):
        for bad in (["yes", "no"], {"yes": "a"}, {}, {"true": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                client.check_question(
                    "q", {"type": "noul", "instructions": "Is it late?", "criteria": bad}
                )
        ok = client.check_question(
            "q",
            {
                "type": "noul",
                "instructions": "Is it late?",
                "criteria": {"true": "after the deadline"},
            },
        )
        self.assertEqual(ok["criteria"], {"true": "after the deadline"})

    def test_builders_need_two_options(self):
        with self.assertRaises(ValueError):
            client.choice("Which?", {"a": "x"})
        with self.assertRaises(ValueError):
            client.score("How?", ["only"])


class Retry(Isolated):
    def test_a_retryable_error_is_retried_once(self):
        t = Scripted(client.DecisionError("http_503"), OK)
        with mock.patch.object(client.time, "sleep"):
            out = ask(NOUL, t, timeout=5)
        self.assertEqual((len(t.bodies), out["answers"]["risky"]["noul"]), (2, 0.5))

    def test_other_errors_are_raised_at_once(self):
        t = Scripted(client.DecisionError("http_401"), OK)
        with self.assertRaises(client.DecisionError) as cm:
            ask(NOUL, t, timeout=5)
        self.assertEqual((cm.exception.code, len(t.bodies)), ("http_401", 1))

    def test_retries_are_bounded(self):
        t = Scripted(*[client.DecisionError("network")] * 3)
        with mock.patch.object(client.time, "sleep"), self.assertRaises(client.DecisionError):
            ask(NOUL, t, timeout=5, retries=1)
        self.assertEqual(len(t.bodies), 2)

    def test_only_a_patient_caller_waits_out_retry_after(self):
        slept = []
        with mock.patch.object(client.time, "sleep", slept.append):
            ask(
                NOUL,
                Scripted(client.DecisionError("rate_limited", retry_after=1.5), OK),
                timeout=5,
                patient=True,
            )
            ask(
                NOUL, Scripted(client.DecisionError("rate_limited", retry_after=1.5), OK), timeout=5
            )
        self.assertEqual(slept, [1.5, 0.25])

    def test_a_retry_after_past_the_budget_stops_at_once(self):
        t = Scripted(client.DecisionError("rate_limited", retry_after=60), OK)
        with self.assertRaises(client.DecisionError):
            ask(NOUL, t, timeout=2, patient=True)
        self.assertEqual(len(t.bodies), 1)

    def test_status_codes_map_to_error_codes(self):
        self.assertEqual(client._status_error(429, "2").code, "rate_limited")
        self.assertEqual(client._status_error(429, "2").retry_after, 2.0)
        self.assertEqual(client._status_error(529, None).code, "overloaded")
        self.assertEqual(client._status_error(503, "soon").retry_after, None)
        self.assertEqual(client._status_error(401, None).code, "http_401")


class Privacy(unittest.TestCase):
    def test_secrets_and_contacts_are_masked(self):
        out = privacy.redact("mail a@b.com call +1 415 555 0134 key sk-abcdefghijklmnopqrstuv")
        for leaked in ("a@b.com", "415 555 0134", "sk-abcdefghijklmnopqrstuv"):
            self.assertNotIn(leaked, out)

    def test_assignment_keeps_the_name_and_masks_the_value(self):
        out = privacy.redact("DB_PASSWORD=hunter2hunter2")
        self.assertEqual(out, "DB_PASSWORD=[secret]")

    def test_cards_need_luhn(self):
        self.assertIn("[card]", privacy.redact("card 4111 1111 1111 1111"))
        self.assertIn("1234567890123456", privacy.redact("order 1234567890123456"))

    def test_tracking_numbers_survive_and_hex_is_marked(self):
        self.assertIn("1Z999AA10123456784", privacy.redact("track 1Z999AA10123456784"))
        self.assertEqual(privacy.redact("sha " + "a" * 40), "sha [hex]")

    def test_cap_cuts_the_middle(self):
        out = privacy.redact("x" * 100 + "y" * 100, limit=20)
        self.assertTrue(out.startswith("x" * 10) and out.endswith("y" * 10) and "[…]" in out)
        self.assertEqual(privacy.redact("head tail", limit=0), "\n[…]\n")

    def test_is_sensitive(self):
        for text in (
            "my password is x",
            "Authorization: Bearer abcdefgh12345",
            "AWS_SECRET_ACCESS_KEY=abc",
            "token ghp_" + "a" * 24,
            "-----BEGIN RSA " + "PRIVATE KEY-----",
        ):
            with self.subTest(text=text):
                self.assertTrue(privacy.is_sensitive(text))
        self.assertFalse(privacy.is_sensitive("rename the helper and add a docstring"))

    def test_lookalike_and_invisible_characters_do_not_dodge_it(self):
        self.assertTrue(privacy.is_sensitive("\uff50\uff41\uff53\uff53\uff57\uff4f\uff52\uff44"))
        self.assertTrue(privacy.is_sensitive("pass\u200bword"))


class Keystore(Isolated):
    """The key comes from fundamentum.config.setting only: no .env reader of its own."""

    def test_absent(self):
        self.assertIsNone(keystore.resolve())
        self.assertEqual(keystore.describe(), {"present": False, "length": 0})

    def test_environment_is_read_through_the_setting(self):
        os.environ["OPENROUTER_API_KEY"] = "from-env"
        self.assertEqual(keystore.resolve(), "from-env")

    def test_a_blank_variable_is_no_key(self):
        os.environ["OPENROUTER_API_KEY"] = "   "
        self.assertIsNone(keystore.resolve())
        self.assertFalse(keystore.describe()["present"])

    def test_a_dotenv_in_the_home_is_not_read(self):
        home = Path(os.environ["HERMES_HOME"])
        home.mkdir(parents=True)
        (home / ".env").write_text("OPENROUTER_API_KEY=from-file\n")
        self.assertIsNone(keystore.resolve())
        self.assertFalse(hasattr(keystore, "env_file") or hasattr(keystore, "parse_dotenv"))

    def _hermes(self, get_secret):
        agent = type(sys)("agent")
        scope = type(sys)("agent.secret_scope")
        scope.get_secret = get_secret
        patch = mock.patch.dict(sys.modules, {"agent": agent, "agent.secret_scope": scope})
        patch.start()
        self.addCleanup(patch.stop)

    def test_hermes_profile_scope_beats_the_environment(self):
        self._hermes(lambda name, default=None: "from-profile")
        os.environ["OPENROUTER_API_KEY"] = "from-env"
        self.assertEqual(keystore.resolve(), "from-profile")

    def test_unscoped_hermes_thread_has_no_key_instead_of_another_profiles(self):
        def unscoped(name, default=None):
            raise RuntimeError("no profile secret scope")

        self._hermes(unscoped)
        os.environ["OPENROUTER_API_KEY"] = "from-env"
        self.assertIsNone(keystore.resolve())

    def test_describe_never_holds_the_key(self):
        os.environ["OPENROUTER_API_KEY"] = "SECRET" + "t" * 30
        info = keystore.describe()
        self.assertNotIn("SECRET", json.dumps(info))
        self.assertEqual(info, {"present": True, "length": 36})


class Switches(Isolated):
    def _home_outside_hermes(self, *dirs):
        home = Path(tempfile.mkdtemp(dir=self.tmp))
        for d in dirs:
            (home / d).mkdir()
        with (
            mock.patch.dict(os.environ, {"HOME": str(home)}),
            mock.patch.dict(sys.modules, {"hermes_constants": None}),
        ):
            return switches.home(), home

    def test_home_outside_hermes_uses_nyra_when_only_nyra_exists(self):
        got, home = self._home_outside_hermes(".nyra")
        self.assertEqual(got, home / ".nyra")

    def test_home_outside_hermes_uses_hermes_when_only_hermes_exists(self):
        got, home = self._home_outside_hermes(".hermes")
        self.assertEqual(got, home / ".hermes")

    def test_home_outside_hermes_prefers_nyra_over_hermes(self):
        got, home = self._home_outside_hermes(".nyra", ".hermes")
        self.assertEqual(got, home / ".nyra")

    def test_defaults_to_off(self):
        self.assertEqual(switches.mode("anything"), "off")

    def test_set_then_read(self):
        switches.set_mode("routing", "shadow")
        self.assertEqual(switches.mode("routing"), "shadow")

    def test_unknown_value_is_refused_and_a_misspelt_one_reads_off(self):
        with self.assertRaises(ValueError):
            switches.set_mode("routing", "block")
        path = switches.state_dir(False) / "state.json"
        path.parent.mkdir(parents=True)
        for text in (json.dumps({"routing": "ON!!"}), "{not json", "[]"):
            path.write_text(text)
            self.assertEqual(switches.mode("routing"), "off", text)

    def test_the_kill_switch_always_wins(self):
        switches.set_mode("routing", "on")
        marker = switches.kill_switch("routing")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        self.assertEqual(switches.mode("routing"), "off")
        self.assertEqual(
            switches.describe("routing"),
            {"routing": {"mode": "off", "source": "kill_switch", "kill_switch": True}},
        )

    def test_a_feature_can_register_its_own_modes(self):
        with mock.patch.dict(switches.MODES, {"gate": ("off", "ask", "block")}):
            switches.set_mode("gate", "block")
            self.assertEqual(switches.mode("gate"), "block")
            with self.assertRaises(ValueError):
                switches.set_mode("gate", "shadow")

    def test_the_profile_config_applies_until_a_command_sets_a_mode(self):
        self.addCleanup(switches.configure, None)
        switches.configure(lambda: {"gates": "on", "waiting": "nonsense"})
        self.assertEqual(switches.mode("gates"), "on")
        self.assertEqual(switches.mode("waiting"), "off")
        self.assertEqual(switches.describe("gates")["gates"]["source"], "config")
        switches.set_mode("gates", "shadow")
        self.assertEqual(
            switches.describe("gates")["gates"],
            {"mode": "shadow", "source": "state", "kill_switch": False},
        )
        switches.reset()
        self.assertEqual(switches.mode("gates"), "on")

    def test_yaml_booleans_are_on_and_off(self):
        self.addCleanup(switches.configure, None)
        switches.configure(lambda: {"gates": True, "verify": False})
        self.assertEqual((switches.mode("gates"), switches.mode("verify")), ("on", "off"))

    def test_a_config_that_breaks_reads_as_no_config(self):
        self.addCleanup(switches.configure, None)
        switches.configure(lambda: 1 / 0)
        self.assertEqual(switches.mode("gates"), "off")
        switches.configure(lambda: ["gates"])
        self.assertEqual(switches.mode("gates"), "off")

    def test_profile_setting_overrides_the_shared_one(self):
        home = Path(os.environ["HERMES_HOME"])
        os.environ["HERMES_HOME"] = str(home / "profiles" / "work")
        self.assertEqual(switches.root(), home)
        switches.set_mode("routing", "on", shared=True)
        self.assertEqual(switches.mode("routing"), "on")
        switches.set_mode("routing", "shadow")
        self.assertEqual(switches.mode("routing"), "shadow")


class Limits(Isolated):
    def _config(self, **values):
        limits.root().mkdir(parents=True, exist_ok=True)
        (limits.root() / "limits.json").write_text(json.dumps(values))

    def test_defaults_admit(self):
        self.assertEqual(limits.admit(shadow=False), (True, "ok"))

    def test_the_rate_ceiling_counts_only_admitted_calls(self):
        self._config(rpm=2)
        self.assertTrue(limits.admit(False)[0] and limits.admit(False)[0])
        self.assertEqual(limits.admit(False), (False, "skipped_rate"))
        self.assertEqual(limits.status()["this_minute"], 2)

    def test_shadow_is_refused_before_live(self):
        self._config(rpm=10, shadow_share=0.5)
        self.assertTrue(all(limits.admit(shadow=True)[0] for _ in range(5)))
        self.assertEqual(limits.admit(shadow=True), (False, "skipped_rate"))
        self.assertEqual(limits.admit(shadow=False), (True, "ok"))

    def test_the_daily_budget(self):
        self._config(daily_usd=0.01)
        limits.charge(0.02)
        self.assertEqual(limits.admit(False), (False, "skipped_budget"))
        self.assertEqual(limits.status()["spent_today_usd"], 0.02)
        limits.charge(0)
        self.assertEqual(limits.status()["spent_today_usd"], 0.02)

    def test_the_counters_reset_when_the_clock_moves_on(self):
        self._config(rpm=1)
        with mock.patch.object(limits.time, "time", return_value=1_000_000.0):
            self.assertTrue(limits.admit(False)[0])
            self.assertFalse(limits.admit(False)[0])
        with mock.patch.object(limits.time, "time", return_value=1_000_000.0 + 60):
            self.assertTrue(limits.admit(False)[0])

    def test_bad_config_falls_back_to_defaults(self):
        self._config(rpm=-5, daily_usd="lots", shadow_share=True)
        self.assertEqual(limits.config(), limits.DEFAULTS)

    def test_the_env_switch_disables_the_brakes(self):
        self._config(rpm=0)
        os.environ["AEGIS_LIMITS"] = "off"
        self.assertEqual(limits.admit(False), (True, "limits_off"))

    def test_an_unwritable_counter_lets_the_call_through(self):
        with mock.patch.object(limits, "_locked", side_effect=OSError("disk")):
            self.assertEqual(limits.admit(False), (True, "limits_unreadable"))
            limits.charge(1.0)
            self.assertEqual(limits.status()["error"], "counter unreadable")


class RealHttp(Isolated):
    """The pooled transport against a throwaway local server (no network, no real key)."""

    def setUp(self):
        super().setUp()
        import http.server
        import threading

        seen = self.seen = {"conns": set(), "bodies": [], "status": [200]}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(handler):
                n = int(handler.headers["Content-Length"])
                seen["bodies"].append(handler.rfile.read(n))
                seen["conns"].add(handler.client_address[1])
                status = seen["status"].pop(0) if len(seen["status"]) > 1 else seen["status"][0]
                data = OK if status == 200 else b"{}"
                handler.send_response(status)
                handler.send_header("Content-Length", str(len(data)))
                if status == 429:
                    handler.send_header("retry-after", "3")
                handler.end_headers()
                handler.wfile.write(data)

            def log_message(handler, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/decisions"
        client._POOL.clear()
        self.addCleanup(self._close_pool)

    @staticmethod
    def _close_pool():
        for conn in client._POOL.values():
            conn.close()
        client._POOL.clear()

    def send(self):
        return client._http(b"{}", {"Content-Type": "application/json"}, 2, self.url)

    def test_two_calls_share_one_connection(self):
        self.assertEqual(json.loads(self.send())["answers"]["risky"]["noul"], 0.5)
        self.send()
        self.assertEqual(len(self.seen["conns"]), 1)

    def test_a_socket_the_server_closed_is_replaced_once(self):
        self.send()
        for conn in client._POOL.values():
            conn.sock.close()
        self.assertEqual(json.loads(self.send())["answers"]["risky"]["noul"], 0.5)

    def test_error_statuses_carry_retry_after(self):
        self.seen["status"][:] = [429]
        with self.assertRaises(client.DecisionError) as cm:
            self.send()
        self.assertEqual((cm.exception.code, cm.exception.retry_after), ("rate_limited", 3.0))
        self.assertEqual(client._POOL, {})

    def test_a_refused_connection_is_a_network_error(self):
        self.server.shutdown()
        self.server.server_close()
        with self.assertRaises(client.DecisionError) as cm:
            self.send()
        self.assertEqual(cm.exception.code, "network")

    def test_ask_end_to_end_over_http(self):
        def to_local(body, headers, timeout):
            return client._http(body, headers, timeout, self.url)

        out = client.ask("s", NOUL, api_key=KEY, transport=to_local, timeout=2)
        self.assertEqual(out["answers"]["risky"]["noul"], 0.5)
        self.assertEqual(json.loads(self.seen["bodies"][0])["questions"]["risky"]["type"], "noul")


class PrimaryAndBackupFallback(Isolated):
    def test_primary_model_is_sent_by_default(self):
        t = Scripted(reply({"risky": {"type": "noul", "noul": 0.5}}, model="decision-1"))
        out = client.ask("s", NOUL, api_key=KEY, transport=t, timeout=2)
        sent = json.loads(t.bodies[0])
        self.assertEqual(sent["model"], client.PRIMARY_MODEL)
        self.assertEqual(out["answered_by"], "decision-1")

    def test_backup_model_is_attempted_when_primary_fails(self):
        # Step 1: primary fails with 503
        # Step 2: primary retry fails with 503
        # Step 3: backup model is called and succeeds!
        t = Scripted(
            client.DecisionError("http_503"),
            client.DecisionError("http_503"),
            reply({"risky": {"type": "noul", "noul": 0.7}}, model="jev-1.13"),
        )
        with mock.patch.object(client.time, "sleep"):
            out = client.ask("s", NOUL, api_key=KEY, transport=t, timeout=5, retries=1)
        self.assertEqual(len(t.bodies), 3)
        self.assertEqual(json.loads(t.bodies[0])["model"], client.PRIMARY_MODEL)
        self.assertEqual(json.loads(t.bodies[2])["model"], client.BACKUP_MODEL)
        self.assertEqual(out["answered_by"], "jev-1.13")
        self.assertEqual(out["answers"]["risky"]["noul"], 0.7)

    def test_backup_model_is_attempted_when_primary_times_out(self):
        # Step 1: primary times out
        # Step 2: backup model runs and succeeds with remaining budget
        t = Scripted(
            client.DecisionError("timeout"),
            reply({"risky": {"type": "noul", "noul": 0.3}}, model="jev-1.13"),
        )
        with mock.patch.object(client.time, "sleep"):
            out = client.ask("s", NOUL, api_key=KEY, transport=t, timeout=5.0, retries=0)
        self.assertEqual(len(t.bodies), 2)
        self.assertEqual(json.loads(t.bodies[0])["model"], client.PRIMARY_MODEL)
        self.assertEqual(json.loads(t.bodies[1])["model"], client.BACKUP_MODEL)
        self.assertEqual(out["answered_by"], "jev-1.13")


if __name__ == "__main__":
    unittest.main()
