"""Regressions of the review backlog: timeouts, sensitive text and what counts as a write."""

from __future__ import annotations

import http.client
import json
import os
import time
import unittest
from unittest import mock

from aegis.core import client, limits, privacy
from aegis.gates import activation, effects, gate, held, waiting

from .test_gates import Tmp, git_baseline

SECRET = "PASSWORD=hunter2"


def never(*args, **kwargs):
    raise AssertionError("the model was asked")


class Admitted(unittest.TestCase):
    def setUp(self):
        self.charged: list = []
        self.patch(limits, "admit", lambda shadow=False: (True, "ok"))
        self.patch(limits, "charge", self.charged.append)

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)


class Timeout(Admitted):
    def test_timeout_on_a_reused_connection_is_not_sent_again(self):
        conn = mock.Mock()
        conn.getresponse.side_effect = TimeoutError()
        fresh = mock.Mock(side_effect=AssertionError("sent again on a new connection"))
        self.patch(http.client, "HTTPConnection", fresh)
        with mock.patch.dict(client._POOL, {("http", "h:1"): conn}, clear=True):
            with self.assertRaises(client.DecisionError) as caught:
                client._http(b"{}", {}, 1, "http://h:1/x")
        self.assertEqual(caught.exception.code, "timeout")
        conn.request.assert_called_once()


class Unresolved(Admitted):
    def test_call_the_limits_refuse_is_a_write_without_asking(self):
        self.patch(limits, "admit", lambda shadow=False: (False, "skipped_budget"))
        self.assertEqual(gate.disambiguate_unresolved({}, ask=never), (True, 1.0))

    def test_reply_cost_is_charged(self):
        reply = {"answers": {"is_write": {"noul": 0.1}}, "usage": {"cost": 0.25}}
        got = gate.disambiguate_unresolved({}, ask=lambda *a, **k: reply)
        self.assertEqual((got, self.charged), ((False, 0.1), [0.25]))


class UnresolvedInARepo(Tmp):
    def setUp(self):
        super().setUp()
        self.repo = self.dir / "proj"
        self.repo.mkdir()
        (self.repo / "a.py").write_text("x = 1\n")
        git_baseline(self.repo)

    def shell(self, command):
        asked: list = []

        def ask(*args, **kwargs):
            asked.append(args)
            return {"answers": {"is_write": {"noul": 0.99}}}

        with mock.patch.object(limits, "admit", lambda shadow=False: (True, "ok")):
            args = {"command": command, "workdir": str(self.repo)}
            return gate._check_shell(args, set(), ask=ask), asked

    def test_scratch_target_does_not_clear_an_unresolved_write_beside_it(self):
        scratch = self.dir / "scratch"
        os.environ["AEGIS_SCRATCH_DIRS"] = str(scratch)  # Tmp restores the environment
        verdict, asked = self.shell(f'echo a > {scratch}/x.log; echo b > "$OUT"')
        self.assertFalse(verdict.allow)
        self.assertEqual(len(asked), 1)

    def test_sensitive_command_never_reaches_the_model_and_counts_as_a_write(self):
        verdict, asked = self.shell(f'{SECRET} ./run; echo b > "$OUT"')
        self.assertFalse(verdict.allow)
        self.assertEqual(asked, [])


class Sensitive(Admitted):
    def test_waiting_output_never_reaches_the_model(self):
        self.assertIsNone(waiting.finished(f"boot\n{SECRET}\n", ask=never))

    def test_held_message_never_reaches_the_model(self):
        asked: list = []

        def ask(*args, **kwargs):
            asked.append(args)
            raise client.DecisionError("network")

        self.assertEqual(held.decide(f"boom {SECRET}", ask=ask), (False, "undecided"))
        self.assertEqual(asked, [])

    def test_a_check_that_writes_is_not_repeated(self):
        self.assertIsNone(waiting.plan({"command": "sleep 120; ./deploy.sh"}))


class Writes(unittest.TestCase):
    def test_unknown_commands_and_acting_find_are_writes(self):
        for command in (
            "./deploy.sh",
            "python3 migrate.py",
            "find . -name '*.pyc' -delete",
            "find . -exec rm {} +",
        ):
            with self.subTest(command=command):
                self.assertTrue(effects.writes(command))

    def test_polling_loops_of_read_and_inert_commands_are_not(self):
        for command in (
            "until grep -q done /x/log; do sleep 5; done; tail /x/log",
            "for i in $(seq 3); do if [ -f /x ]; then echo ok; break; fi; sleep 1; done",
            "while ! test -e /x; do date; sleep 2; done",
            "find /x -name done",
        ):
            with self.subTest(command=command):
                self.assertFalse(effects.writes(command))


USER = "-u"  # apart from "curl", so gitleaks reads no credential


class Privacy(unittest.TestCase):
    def test_credentials_are_sensitive_and_redacted(self):
        for text in (
            "TOKEN=hunter2",
            "password=hunter2",
            "DB_PASS=hunter2",
            "PGPASSWORD=hunter2 psql",
            f"curl {USER} bob:hunter2 http://x",
            f"curl -s{USER[1]} bob:hunter2 http://x",
            "postgres://bob:hunter2@h/db",
        ):
            with self.subTest(text=text):
                self.assertTrue(privacy.is_sensitive(text))
                self.assertNotIn("hunter2", privacy.redact(text))

    def test_look_alikes_are_not_sensitive(self):
        for text in (
            "docker run -u 1000:1000 img",
            "token: 5",
            "https://h:8080/a",
            "git push -u origin main",
        ):
            with self.subTest(text=text):
                self.assertFalse(privacy.is_sensitive(text))


class WritesTable(unittest.TestCase):
    CASES = {
        "psql -c 'select 1'": False,
        "psql -c 'drop table x'": True,
        "psql -f x.sql": True,
        "sqlite3 a.db 'select 1'": False,
        "sqlite3 a.db 'delete from t'": True,
        "redis-cli -h h get k": False,
        "redis-cli flushall": True,
        "docker compose -f a.yml ps": False,
        "docker compose up -d": True,
        "sort a.txt": False,
        "sort -o a.txt a.txt": True,
        "date": False,
        "date +%s": False,
        "date -s 2026-01-01": True,
        "awk '{print $1}' a": False,
        "awk 'BEGIN{system(\"rm x\")}'": True,
        "nc -z h 80": False,
        "glab ci status": False,
        "glab mr merge 3": True,
        "nvidia-smi": False,
        "curl -XPOST http://x": True,
        "curl -sd a=b http://x": True,
        "curl -s http://x": False,
        "curl -fsSL http://x": False,
        "curl -X GET http://x": False,
        "gh api -XDELETE repos/o/r": True,
    }

    def test_writes(self):
        for command, want in self.CASES.items():
            with self.subTest(command=command):
                self.assertEqual(effects.writes(command), want)


class ReadersAndWriters(unittest.TestCase):
    READS = (
        "kubectl get pods | awk '$4 > 0'",
        "cat a | awk -F'|' '{print $2}'",
        "df -h | awk 'NR>1'",
        "tail a | awk '/not-found/'",
        "awk '/a|b/ {print $1}' f",
        "awk '$1 ~ /a|b/' f",
        "awk '$1 || $2' f",
        "sqlite3 a.db .tables",
        "sqlite3 -readonly a.db 'select 1'",
        "psql -h h -U u -d d -Atc 'select 1'",
        "psql -c '\\dt'",
        "mysql -uroot -phunter2 -e 'show tables'",
        "redis-cli -h h dbsize",
        "gh -R o/r run view 1",
        "curl -X HEAD http://x",
        "curl -uadmin:x http://x",
        "curl -uFrank:x http://x",
        "curl -fsSL http://x",
        "curl --request-target /a http://x",
        "docker-compose ps",
        "tail a | column -t",
        "set -e; tail a",
        "sed -n '2,5p' f",
        "sed 's/a/we/' f",
        "sed 's/a/b/g' f",
        "git reflog",
        "yq .a f.yml",
        "date -u +%s",
    )
    WRITES = (
        "awk '{print > \"x\"}' f",
        "awk '{print $1 | \"sh\"}' f",
        "awk -f p.awk f",
        "awk -i inplace '{print}' f",
        "awk 'BEGIN{system(\"rm x\")}'",
        "psql -c 'select 1' -f evil.sql",
        "psql -c 'select 1' -c 'drop table t'",
        "psql -c 'select 1 \\! rm x'",
        "psql -o out -c 'select 1'",
        "psql",
        "mysql -e 'select 1 into outfile \"/x\"'",
        "sqlite3 a.db '.shell rm x'",
        "sqlite3 a.db 'select writefile(1,2)'",
        "sqlite3 a.db",
        "redis-cli flushall",
        "gh -R o/r run cancel 1",
        "curl -sXPOST http://x",
        "curl -sd a=b http://x",
        "curl --data-raw a http://x",
        "curl -T f http://x",
        "docker-compose up -d",
        "sed -i s/a/b/ f",
        "sed -ni s/a/b/ f",
        "sed 'w out' f",
        "sed 's/a/b/w out' f",
        "sed -n '1e rm x' f",
        "git reflog expire --all",
        "yq -i .a=1 f.yml",
    )

    def test_reads(self):
        for command in self.READS:
            with self.subTest(command=command):
                self.assertFalse(effects.writes(command))

    def test_writes(self):
        for command in self.WRITES:
            with self.subTest(command=command):
                self.assertTrue(effects.writes(command))


class PasswordForms(unittest.TestCase):
    def test_secrets_are_sensitive_and_redacted(self):
        for text in (
            "mysql -phunter2 db",
            "mysql -u root -phunter2 db",
            "sshpass -p hunter2 ssh h",
            "sshpass -phunter2 ssh h",
            "MYSQL_PWD=hunter2 mysql",
            '{"token": "hunter2"}',
            "{'db_password': 'hunter2'}",
            f"curl {USER}  admin:hunter2 http://x",
            f"curl -s{USER[1]} admin:hunter2 http://x",
            "DB_PASS=hunter2",
            "postgres://bob:hunter2@h/db",
            "AWS_SECRET_ACCESS_KEY=hunter2",
        ):
            with self.subTest(text=text):
                self.assertTrue(privacy.is_sensitive(text))
                self.assertNotIn("hunter2", privacy.redact(text))

    def test_plain_text_is_left_alone(self):
        for text in (
            "PWD=/home/x",
            "OLDPWD=/home/x",
            "docker run -u 1000:1000 img",
            "token: 5",
            "first-pass: ok",
            "https://h:8080/a",
            "git push -u origin main",
            "mysql -h h -P 3306 db",
            "mkdir -p a/b",
            "ssh -p 2222 h",
        ):
            with self.subTest(text=text):
                self.assertFalse(privacy.is_sensitive(text))
                self.assertEqual(privacy.redact(text), text)

    def test_long_repetitive_text_is_cheap(self):
        for name, text in (("a-", "a-" * 20000), ("-uuu", "-" + "u" * 40000)):
            for run in (privacy.is_sensitive, privacy.redact):
                with self.subTest(text=name, run=run.__name__):
                    start = time.perf_counter()
                    run(text)
                    self.assertLess(time.perf_counter() - start, 5)


FAKE = "zq9" + "secret"


class MoreSecretForms(unittest.TestCase):
    def test_secrets_are_sensitive_and_redacted(self):
        for form in (
            "tool --token {}",
            "docker login -u bob -p {}",
            "redis-cli -a {} get x",
            "curl -H 'Token: {}' http://x",
            "MYKEY={} ./x",
            'curl -d "{{\\"token\\": \\"{}\\"}}" http://x',
        ):
            with self.subTest(form=form):
                text = form.format(FAKE)
                self.assertTrue(privacy.is_sensitive(text))
                self.assertNotIn(FAKE, privacy.redact(text))

    def test_ordinary_text_stays_plain(self):
        for text in (
            "token: 5",
            "first-pass: ok",
            "docker run -p 3306:3306 mysql",
            "git push -u origin main:main",
        ):
            with self.subTest(text=text):
                self.assertFalse(privacy.is_sensitive(text))
                self.assertEqual(privacy.redact(text), text)


class MoreEffects(unittest.TestCase):
    def test_writes(self):
        for command in (
            "sed 's|a|b|w out' a",
            "sed 's#a#b#e' a",
            "sed -e's/a/b/w out' a",
            "sed -es/a/b/e a",
            "sed -n '/x/Iw out' a",
            'awk \'{n++} /"/{print > "o"}\' a',
            "psql -c 'select pg_reload_conf()'",
            "mysql -e 'select 1; system rm x'",
            "curl -Q 'DELE x' ftp://h",
            "curl -K cfg http://x",
            "git log --output=f",
            "hostname new",
            "journalctl --vacuum-time=1s",
            "ss -K dst 10.0.0.1",
            "date 010100002027",
        ):
            with self.subTest(command=command):
                self.assertTrue(effects.writes(command))

    def test_reads(self):
        for command in (
            "sed -n '/error/p' a",
            "sed 's/a/e b/' a",
            "sed -n '1,5p' a",
            "git log",
            "hostname",
            "journalctl -u x",
            "psql -c 'select 1;'",
        ):
            with self.subTest(command=command):
                self.assertFalse(effects.writes(command))

    def test_long_sed_script_is_cheap(self):
        start = time.perf_counter()
        effects.writes("sed '" + "\n" * 400 + "p' a")
        self.assertLess(time.perf_counter() - start, 2)

    def test_oversized_program_counts_as_writing(self):
        for command in ("sed '" + "p;" * 2001 + "' a", "awk '{" + "n++;" * 1001 + "}' a"):
            with self.subTest(command=command[:3]):
                self.assertTrue(effects.writes(command))


class SedScriptsAndDates(unittest.TestCase):
    def test_reads(self):
        for command in (
            "sed 's/pods/p/;s/events/x/' a",
            "sed 's/cats/b/; s/example/x/' a",
            "date -d 20261223 +%s",
            "date --date=20261223 +%s",
        ):
            with self.subTest(command=command):
                self.assertFalse(effects.writes(command))

    def test_writes(self):
        for command in (
            "sed 's|a|b|w out' a",
            "sed 's/a/b/;s/c/d/w out' a",
            "sed '/x/Is/a/b/w out' a",
            "date 010100002027",
        ):
            with self.subTest(command=command):
                self.assertTrue(effects.writes(command))


class ActivationSecrets(Admitted):
    CREDENTIAL = "PASS" + "WORD=" + FAKE

    def setUp(self):
        super().setUp()
        activation._USER.clear()
        self.addCleanup(activation._USER.clear)

    def test_sensitive_message_is_left_out_of_the_state(self):
        sent = []

        def ask(state, questions, **kwargs):
            sent.append(state)
            raise client.DecisionError("down")

        activation.record_user("s", "turn on the plugin quota, " + self.CREDENTIAL)
        activation.record_user("s", "enable the plugin quota")
        activation.asked("s", "quota", ask=ask)
        self.assertEqual(sent[0]["messages"], ["enable the plugin quota"])

    def test_only_sensitive_messages_means_not_asked(self):
        activation.record_user("s", "turn on the plugin quota, " + self.CREDENTIAL)
        self.assertEqual(activation.asked("s", "quota", ask=never), (False, 0.0))


class ActivationOrder(Admitted):
    def setUp(self):
        super().setUp()
        activation._USER.clear()
        self.addCleanup(activation._USER.clear)

    def test_request_older_than_a_sensitive_message_is_not_asked(self):
        activation.record_user("s", "enable the plugin quota")
        activation.record_user("s", ActivationSecrets.CREDENTIAL)
        self.assertEqual(activation.asked("s", "quota", ask=never), (False, 0.0))


class SedAddressesAndDownloads(unittest.TestCase):
    def test_reads(self):
        for command in (
            "sed 's/^s/x/;s/e$//' a",
            "sed 's/ s/x/;s/we/y/' a",
            "sed ':a;N;$!ba;s/x/y/g' a",
            "sed 's|/s|/w|; s,a,b,' a",
            "date -Rd 20261223",
            "wget -qO- http://x",
            "wget -T 5 -qO- http://x",
            "curl -so- http://x",
        ):
            with self.subTest(command=command):
                self.assertFalse(effects.writes(command))

    def test_writes(self):
        for command in (
            "sed '/x/MIs/a/b/w out' a",
            "sed '\\,x,w out' a",
            "sed 's/[/]/b/w out' a",
            "sed 'p;w out' a",
            "wget -qOout http://x",
            "curl -soout http://x",
            "curl -sO http://x/f",
        ):
            with self.subTest(command=command):
                self.assertTrue(effects.writes(command))


class Jwt(unittest.TestCase):
    TOKEN = "ey" + "J" + "a1" * 8 + "." + "b2" * 8 + "." + "c3" * 8

    def test_jwt_is_sensitive_and_masked(self):
        for prefix in ("", "x-", "ey" + "J-"):
            with self.subTest(prefix=prefix):
                text = prefix + self.TOKEN
                self.assertTrue(privacy.is_sensitive(text))
                self.assertNotIn(self.TOKEN, privacy.redact(text))

    def test_repeated_prefix_is_cheap(self):
        text = ("ey" + "J-") * 10000
        for run in (privacy.is_sensitive, privacy.redact):
            with self.subTest(run=run.__name__):
                start = time.perf_counter()
                run(text)
                self.assertLess(time.perf_counter() - start, 1)


# split literals, so gitleaks reads no credential
PW = "PASS" + "WORD"
FLAG = "--pass" + "word"
KEY = "pass" + "word"
WORDS = ("zq9", "alpha", "bravo")
VALUE = " ".join(WORDS)


class QuotedSecrets(unittest.TestCase):
    def masked(self, text, *kept):
        out = privacy.redact(text)
        for word in WORDS:
            self.assertNotIn(word, out)
        self.assertIn("[secret]", out)
        for part in kept:
            self.assertIn(part, out)

    def test_quoted_value_with_spaces_is_masked_whole(self):
        for form, kept in (
            (PW + "={q}{v}{q} ./run", "./run"),
            ("DB_" + PW + "={q}{v}{q} ./run", "./run"),
            ("tool " + FLAG + " {q}{v}{q} ./run", "./run"),
            ("curl " + USER + " {q}bob:{v}{q} http://h", "http://h"),
            ("sshpass -p {q}{v}{q} ssh h", "ssh h"),
            ("curl -H {q}X-Token: {v}{q} http://h", "http://h"),
        ):
            for q in ('"', "'"):
                text = form.format(q=q, v=VALUE)
                with self.subTest(text=text):
                    self.masked(text, kept)

    def test_json_value_with_spaces_is_masked_whole(self):
        for q in ('"', "'"):
            text = f"{{{q}{KEY}{q}: {q}{VALUE}{q}, {q}user{q}: {q}bob{q}}}"
            with self.subTest(text=text):
                self.masked(text, "bob")

    def test_escaped_quote_inside_the_value(self):
        value = 'zq9 \\"alpha bravo'
        for text, kept in (
            (f'{PW}="{value}" ./run', "./run"),
            (f'DB_{PW}="{value}" ./run', "./run"),
            (f'tool {FLAG} "{value}" ./run', "./run"),
            (f'{{"{KEY}": "{value}", "user": "bob"}}', "bob"),
        ):
            with self.subTest(text=text):
                self.masked(text, kept)

    def test_unclosed_quote_is_masked_to_the_end(self):
        for form in (
            PW + '="{}',
            "DB_" + PW + "='{}",
            "tool " + FLAG + ' "{}',
            "sshpass -p '{}",
        ):
            text = form.format(VALUE)
            with self.subTest(text=text):
                self.masked(text)

    def test_quote_that_closes_a_flag_keeps_the_later_commands(self):
        tail = 'rm -rf build; echo "done"'
        for q in ('"', "'"):
            text = f"grep {q}mysql {FLAG}={q} deploy.sh; {tail}"
            with self.subTest(text=text):
                self.assertIn(tail, privacy.redact(text))

    def test_quoted_flag_value_after_equals_is_masked_whole(self):
        for text, kept in (
            (f'tool {FLAG}="{VALUE}" run', " run"),
            (f"sh -c \"tool {FLAG}='{VALUE}'\" ; rm b", " ; rm b"),
        ):
            with self.subTest(text=text):
                self.masked(text, kept)

    def test_quote_that_closes_a_key_does_not_swallow_the_next_command(self):
        for form in (
            "grep '\"{}\":' f; rm -rf build",
            "grep \"'{}':\" f; rm -rf build",
            'grep "\\"{}\\":" f; rm -rf build',
        ):
            text = form.format(KEY)
            with self.subTest(text=text):
                self.assertIn("rm -rf build", privacy.redact(text))

    def test_json_value_that_starts_with_a_space_is_masked(self):
        data = {"tok" + "en": " " + VALUE, "a": "KEEP"}
        for text in (
            json.dumps(data),
            json.dumps(data, separators=(",", ":")),
            repr(data),
            json.dumps({"body": json.dumps(data)}),
        ):
            with self.subTest(text=text):
                self.masked(text, "KEEP")
                self.assertTrue(privacy.is_sensitive(text))

    def test_next_query_parameter_stays(self):
        out = privacy.redact("http://h/p?tok" + "en=zq9&x=1")
        self.assertNotIn("zq9", out)
        self.assertIn("&x=1", out)

    def test_hostile_quoted_input_is_cheap(self):
        for name, text in (
            ("backslashes", PW + '="' + "\\" * 40000),
            ("quoted assignments", ("DB_" + PW + '="\\') * 2500),
            ("headers", '-H "' * 10000),
            ("logins", "login -p '" * 4000),
            ("users", (USER + ' "a:') * 6000),
        ):
            for run in (privacy.is_sensitive, privacy.redact):
                with self.subTest(text=name, run=run.__name__):
                    start = time.perf_counter()
                    run(text)
                    self.assertLess(time.perf_counter() - start, 10)


class ForgeRepoFlag(unittest.TestCase):
    def test_reads(self):
        for command in (
            "glab -R g/x ci status",
            "glab ci -R g/x status",
            "glab --repo g/x mr list",
            "gh pr -R o/r view 1",
        ):
            with self.subTest(command=command):
                self.assertEqual(effects.judge(command), (False, True))

    def test_writes(self):
        for command in (
            "glab -R g/x mr merge 1",
            "glab mr -R g/x merge 1",
            "gh pr -R o/r merge 1",
        ):
            with self.subTest(command=command):
                self.assertEqual(effects.judge(command), (True, False))


class SpacedAssignments(unittest.TestCase):
    def test_flag_with_a_spaced_separator_is_masked(self):
        for flag in ("--db-" + KEY, "--api-tok" + "en"):
            for sep in ("=", ":"):
                for q in ("", '"', "'"):
                    value = VALUE if q else WORDS[0]
                    text = f"tool {flag} {sep} {q}{value}{q} ./run"
                    with self.subTest(text=text):
                        out = privacy.redact(text)
                        for word in WORDS:
                            self.assertNotIn(word, out)
                        self.assertIn("[secret]", out)
                        self.assertIn("./run", out)

    def test_quote_that_closes_an_argument_does_not_swallow_the_next_command(self):
        for q in ('"', "'"):
            text = f"grep {q}DB_{PW}={q} .env; rm -rf /srv/x"
            with self.subTest(text=text):
                self.assertIn("rm -rf /srv/x", privacy.redact(text))


class DashValueAfterSeparator(unittest.TestCase):
    def test_value_that_starts_with_a_dash_is_masked(self):
        for sep in ("=", " ="):
            text = "tool --tok" + "en" + sep + " -V ./run"
            with self.subTest(text=text):
                self.assertTrue(privacy.is_sensitive(text))
                out = privacy.redact(text)
                self.assertNotIn("-V", out)
                self.assertIn("[secret]", out)
                self.assertIn("./run", out)

    def test_next_flag_is_not_a_value(self):
        text = "tool --tok" + "en --verbose"
        self.assertFalse(privacy.is_sensitive(text))
        self.assertEqual(privacy.redact(text), text)
