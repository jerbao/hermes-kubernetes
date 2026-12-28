"""Skill selector, part 1: tokenizer, BM25 index with a per-skill cache, and the deduplicated catalog.

Covers aegis.gates.skills (tokens, Index.load/top, catalog). Hermes' live catalog
(tools.skills_tool) is replaced by a fake module in sys.modules; nothing touches HERMES_HOME.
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
        # Covers: lowercase, accents stripped, alphanumeric runs of 2+ characters.
        # Breaks if: "revisão" became "revis" + "o", or a lone "#" or "a" entered the index.
        self.assertEqual(
            skills.tokens("Revisão de Código, PR #12"), ["revisao", "de", "codigo", "pr", "12"]
        )
        self.assertEqual(skills.tokens("a b c"), [])


class Ranking(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "aegis" / "skills-index.json"

    def test_body_repeating_the_query_words_ranks_first(self):
        # Covers: BM25 ranks first the skill whose body repeats the query words.
        # Breaks if: ascending order, or idf/tf ignored.
        top = skills.Index.load(self.path, THREE).top("deploy kubernetes")
        self.assertEqual(top[0][0], "deploy")
        self.assertEqual([n for n, _ in top], ["deploy"])
        self.assertGreater(top[0][1], 0)

    def test_scores_descend_and_k_limits(self):
        # Covers: descending order and the cut at k.
        # Breaks if: sorted without the negative key, or k ignored.
        rows = THREE + [row("misto", "deploy code review")]
        idx = skills.Index.load(self.path, rows)
        top = idx.top("deploy code review", k=2)
        self.assertEqual(len(top), 2)
        self.assertGreaterEqual(top[0][1], top[1][1])
        self.assertEqual(len(idx.top("deploy code review")), 3)

    def test_scores_match_bm25_k1_1_5_b_0_75(self):
        # Covers: score = idf * tf*(k1+1)/(tf + k1*(1-b+b*len/avg)), idf = ln(1+(N-df+.5)/(df+.5)), rounded to 3.
        # Values computed by hand from the plan's formula (1-letter names: the tokenizer drops them).
        # Breaks if: k1 or b swapped, idf without log, length normalization missing.
        rows = [row("a", "x1 x1 x1 y1 z1 z1"), row("b", "x1 w1"), row("c", "q1 " * 10)]
        idx = skills.Index.load(self.path, rows)
        self.assertEqual(idx.top("x1"), [("a", 0.783), ("b", 0.671)])
        self.assertEqual(idx.top("x1 y1")[0], ("a", 1.764))

    def test_unknown_words_return_nothing(self):
        # Covers: a query with no known word returns [] (a score of 0 does not count).
        # Breaks if: returning the first k skills with score 0.
        self.assertEqual(skills.Index.load(self.path, THREE).top("xyzzy plugh"), [])

    def test_name_and_description_are_indexed(self):
        # Covers: the indexed text is "name description body".
        # Breaks if: indexing only the body.
        rows = [row("alpha", "nada", description="gerencia cronograma"), row("beta", "nada")]
        idx = skills.Index.load(self.path, rows)
        self.assertEqual([n for n, _ in idx.top("cronograma")], ["alpha"])
        self.assertEqual([n for n, _ in idx.top("beta")], ["beta"])

    def test_empty_catalog(self):
        # Covers: an empty index does not raise (n=0, avg=0).
        # Breaks if: ZeroDivisionError.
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
        # Covers: with one changed skill (body + mtime), only that one is re-tokenized.
        # Breaks if: rebuilding everything on each load, or reusing the cache of a changed skill.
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
        # Covers: a new mtime with the same text (same sha) reuses the tokenization and stores the new mtime.
        # Breaks if: re-tokenizing by mtime without checking the sha, or not updating the mtime (re-hash every turn).
        self.load(THREE)
        touched = [row("deploy", THREE[0]["body"], mtime=9.0)] + THREE[1:]
        _, n = self.load(touched)
        self.assertEqual(n, 0)
        self.assertEqual(json.loads(self.path.read_text())["deploy"]["mtime"], 9.0)

    def test_unchanged_mtime_does_not_read_the_skill_file(self):
        # Covers: an mtime equal to the cached one skips reading the file (the path need not even exist).
        # Breaks if: re-reading and re-hashing every skill on each turn.
        self.load(THREE)
        gone = [
            {"name": r["name"], "description": "", "path": "/nao/existe.md", "mtime": r["mtime"]}
            for r in THREE
        ]
        idx, n = self.load(gone)
        self.assertEqual(n, 0)
        self.assertEqual(idx.top("whisper")[0][0], "speech")

    def test_removed_skill_disappears(self):
        # Covers: a skill that left the catalog disappears from the index and the file.
        # Breaks if: keeping orphans in the cache.
        self.load(THREE)
        idx, _ = self.load(THREE[:2])
        self.assertEqual(idx.top("whisper"), [])
        self.assertNotIn("speech", json.loads(self.path.read_text()))

    def test_disk_holds_counts_and_sha_not_body(self):
        # Covers: the JSON stores counts and sha256, never the body text.
        # Breaks if: writing the skill body into the state.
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
        # Covers: unreadable JSON becomes a fresh index, not an exception.
        # Breaks if: the turn failing because of the cache.
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{não é json")
        idx, n = self.load(THREE)
        self.assertEqual(n, 3)
        self.assertEqual(idx.top("whisper")[0][0], "speech")

    def test_unwritable_cache_does_not_fail(self):
        # Covers: failing to write the cache only costs a re-read.
        # Breaks if: OSError rising from Index.load.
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
        # Covers: `x` and `plugin:x` become one entry, named with the prefix, in any listing order.
        # Breaks if: two rows for the same skill, or the unprefixed name winning.
        for listed in (
            ["brainstorming", "superpowers:brainstorming", "outra"],
            ["superpowers:brainstorming", "brainstorming", "outra"],
        ):
            with (
                self.subTest(listed=listed),
                tempfile.TemporaryDirectory() as tmp,
                self.fake_hermes(listed, tmp),
            ):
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
        # Covers: an intact SKILL.md (same mtime_ns and size) does not pay locate_skill again.
        # Breaks if: calling locate_skill per skill on every turn (~25 ms each).
        first = skills.catalog()
        self.assertEqual(sorted(self.calls), ["alpha", "beta"])
        self.calls.clear()
        self.assertEqual(skills.catalog(), first)
        self.assertEqual(self.calls, [])

    def test_size_change_with_restored_mtime_relocates_and_reindexes(self):
        # Covers: size changes with mtime_ns restored -> locate_skill runs and Index.load reindexes.
        # Breaks if: keying the cache by mtime only (an edit that keeps the mtime would be invisible).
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
        # Covers: a skill that vanished from find_all_skills leaves _LOCATED and the catalog.
        # Breaks if: _LOCATED growing with orphans, or a removed skill still suggested.
        skills.catalog()
        self.listed.remove("beta")
        self.assertEqual([r["name"] for r in skills.catalog()], ["alpha"])
        self.assertEqual(set(skills._LOCATED), {("alpha", "")})

    def test_a_key_another_session_already_dropped_does_not_raise(self):
        # Breaks if: the orphan cleanup using del/[] on a key that a concurrent catalog() removed first.
        class Racy(dict):
            def __iter__(self):
                return iter([*super().__iter__(), ("ghost", "")])

        with mock.patch.object(skills, "_LOCATED", Racy()):
            self.assertEqual([r["name"] for r in skills.catalog()], ["alpha", "beta"])

    def test_deleted_skill_file_leaves_catalog_and_is_relocated(self):
        # Covers: a deleted SKILL.md forces a new lookup; without the file the skill leaves the catalog and _LOCATED.
        # Breaks if: serving the old path of a file that no longer exists.
        skills.catalog()
        (self.tmp / "beta.md").unlink()
        self.calls.clear()
        self.assertEqual([r["name"] for r in skills.catalog()], ["alpha"])
        self.assertEqual(self.calls, ["beta"])
        self.assertNotIn(("beta", ""), skills._LOCATED)


# -- part 2: the turn (intent, suggest, pre_llm_call, register) --------------------------------

REVIEWS = [
    row("review", "code review pull request comments"),
    row("pr-helper", "pull request template code"),
    row("lint", "code lint style review"),
    row("speech", "audio transcription whisper microphone"),
]
REQUEST = (
    "SEGREDOXYZ whisper microphone"  # matches only `speech`; the text must not leak into the audit
)
INTENT = "code review pull request"


class FakeLLM:
    """ctx.llm: records the calls; `reply` is text, an exception, or a function that blocks."""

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
        # Without Hermes importable, switches.home() would fall back to the real ~/.hermes; same pattern as test_core.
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
        switches.configure(None)
        self.addCleanup(switches.configure, None)
        plugin._REMINDED.clear()
        plugin._TESTED.clear()
        plugin._LOOKED.clear()
        self.catalog = mock.patch.object(skills, "catalog", return_value=REVIEWS)
        self.catalog_mock = self.catalog.start()
        self.addCleanup(self.catalog.stop)
        self.release = threading.Event()
        self.addCleanup(
            self.release.set
        )  # releases a sleeping llm.complete so no worker is left over

    def events(self):
        return list(audit.read("skills"))

    def raw_audit(self):
        return "".join(p.read_text() for p in audit.folder().glob("skills-*.jsonl"))

    def suggest(self, llm, mode="on", text=REQUEST, history=()):
        return skills.suggest(text, list(history), "sess", "turn", mode, llm)


class Intent(Turn):
    def test_returns_the_first_line_stripped_and_empty_when_there_is_no_text(self):
        # Covers: one line of keywords; a model that explains or answers does not leak into the query.
        # Breaks if: the whole out.text becoming the query, or [0] on empty text (IndexError).
        self.assertEqual(
            skills.intent("x", [], FakeLLM("code review\nI will answer the request")), "code review"
        )
        self.assertEqual(skills.intent("x", [], FakeLLM("")), "")
        self.assertEqual(skills.intent("x", [], FakeLLM(None)), "")

    def test_a_model_error_reaches_the_caller(self):
        # Covers: intent does not swallow errors; suggest decides the fallback.
        with self.assertRaises(RuntimeError):
            skills.intent("x", [], FakeLLM(RuntimeError("boom")))

    def test_blocks_reach_the_model_in_order_as_data_with_temperature_zero(self):
        # Covers: format <history><user/><agent/></history><text>, task, max_tokens, temperature=0, no provider/model.
        # Breaks if: blocks swapped or in another format, wrong role, temperature missing, provider/model pinned.
        llm = FakeLLM()
        skills.intent("PEDIDO", [("user", "U1"), ("agent", "A1"), ("user", "U2")], llm)
        ((messages, kw),) = llm.calls
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(
            messages[-1],
            {
                "role": "user",
                "content": "<history>\n<user>U1</user>\n<agent>A1</agent>\n<user>U2</user>\n</history>\n<text>PEDIDO</text>",
            },
        )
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
        # Breaks if: the old cut at 500, cutting from the start of the request (loses the end), a cap other than 12000.
        self.assertEqual(skills.CONTEXT_CHARS, 12000)
        self.assertIn("<text>" + "A" * 5000 + "</text>", self.sent("A" * 5000, []))
        user = self.sent("HEAD" + "A" * 12000 + "TAIL", [])
        body = user.split("<text>")[1][: -len("</text>")]
        self.assertEqual(len(body), 12000)
        self.assertTrue(body.endswith("TAIL"))
        self.assertNotIn("HEAD", user)

    def test_history_is_cut_from_the_start_so_the_oldest_goes_first(self):
        # Covers: request + history <= 12000, the history loses its start.
        # Breaks if: cutting from the end (the newest goes), cap exceeded, history ignoring the request size.
        text = "T" * 100
        user = self.sent(text, [("user", "OLDEST"), ("agent", "M" * 20000), ("user", "NEWEST")])
        past = user.split("<history>\n")[1].split("</history>\n<text>")[0]
        self.assertEqual(len(past) + len(text), skills.CONTEXT_CHARS)
        self.assertTrue(past.endswith("<user>NEWEST</user>\n"))
        self.assertNotIn("OLDEST", past)

    def test_a_request_filling_the_ceiling_leaves_no_history(self):
        # Breaks if: len(text) < CONTEXT_CHARS becoming <=, slice [-0:] returning the whole history.
        full = "T" * skills.CONTEXT_CHARS
        hist = [("user", "U1"), ("agent", "A1")]
        self.assertEqual(self.sent(full, hist), "<history>\n</history>\n<text>" + full + "</text>")
        self.assertEqual(
            self.sent("X" + full, hist), "<history>\n</history>\n<text>" + full + "</text>"
        )
        one = self.sent(full[:-1], hist)  # 1 char left over: not even the empty tag fits
        self.assertEqual(one.split("<history>\n")[1].split("</history>")[0], "")

    def past(self, room, history):
        user = self.sent("T" * (skills.CONTEXT_CHARS - room), history)
        return user.split("<history>\n")[1].split("</history>\n<text>")[0]

    def test_a_cut_never_splits_a_tag_and_the_oldest_kept_ends_with_its_body_end(self):
        # Breaks if: per-character cut on the built history (broken tag), losing the end of the body instead of the start, cap exceeded.
        import re

        hist = [("user", "x" * 300), ("agent", "b" * 5000 + "END"), ("user", "N" * 10)]
        past = self.past(100, hist)
        msgs = re.findall(r"<(user|agent)>(.*?)</\1>\n", past)
        self.assertEqual("".join(f"<{r}>{b}</{r}>\n" for r, b in msgs), past)
        self.assertEqual([r for r, _ in msgs], ["agent", "user"])
        self.assertTrue(msgs[0][1].endswith("bbEND"))
        self.assertEqual(msgs[1][1], "N" * 10)
        self.assertEqual(len(past), 100)

    def test_an_empty_body_is_skipped_and_a_room_below_the_empty_tag_drops_that_message_and_older(
        self,
    ):
        # Breaks if: an empty message becoming an empty tag, a bodiless tag that exceeds the cap, an older message left over after one that did not fit.
        hist = [("user", "U"), ("agent", "A"), ("user", "")]
        self.assertEqual(self.past(500, hist), "<user>U</user>\n<agent>A</agent>\n")
        empty_agent = len("<agent></agent>\n")
        self.assertEqual(self.past(empty_agent, hist), "")
        self.assertEqual(self.past(empty_agent + 1, hist), "<agent>A</agent>\n")
        self.assertEqual(self.past(empty_agent - 1, hist), "")

    def test_the_skills_language_is_a_setting_defaulting_to_english(self):
        # Covers: AEGIS_SKILLS_LANGUAGE reaches the system prompt; without a value, English.
        # Breaks if: fixed language in the prompt, wrong default.
        llm = FakeLLM()
        skills.intent("x", [], llm)
        self.assertIn("English", llm.calls[0][0][0]["content"])
        with mock.patch.object(skills, "setting", lambda name, default=None: "Portuguese"):
            skills.intent("x", [], llm)
        self.assertIn("Portuguese", llm.calls[1][0][0]["content"])
        self.assertNotIn("English", llm.calls[1][0][0]["content"])


class Suggest(Turn):
    def test_the_history_reaches_the_intent_prompt(self):
        # Breaks if: suggest passing [] or the text instead of the history to intent.
        llm = FakeLLM()
        self.suggest(llm, history=[("user", "U1"), ("agent", "A1")])
        self.assertIn(
            "<history>\n<user>U1</user>\n<agent>A1</agent>\n</history>",
            llm.calls[0][0][-1]["content"],
        )

    def test_intent_decides_the_query_not_the_request(self):
        # Covers: with intent, the query is the model's line; the context names the best skill and says to use skill_view.
        # Breaks if: query = request text (would return `speech`), top unsorted, context without skill_view.
        out = self.suggest(FakeLLM())
        self.assertIn("review", out)
        self.assertIn("skill_view", out)
        self.assertNotIn("speech", out)
        (ev,) = self.events()
        self.assertEqual(ev["q"], "intent")
        self.assertEqual(ev["top"][0][0], "review")
        self.assertEqual(sorted(n for n, _ in ev["top"]), ["lint", "pr-helper", "review"])

    def test_audit_has_session_turn_mode_scores_latency_and_never_the_request(self):
        # Covers: s, t, q, mode, top [[name, score>0]], integer ms; no snippet of the request or of the intent line.
        # Breaks if: request text written, fields missing, zero score in the list.
        self.suggest(FakeLLM("code review SEGREDO-DA-INTENT"), text=REQUEST + " " + "SEGREDOXYZ-2")
        (ev,) = self.events()
        self.assertEqual((ev["s"], ev["t"], ev["mode"]), ("sess", "turn", "on"))
        self.assertIsInstance(ev["ms"], int)
        self.assertGreaterEqual(ev["ms"], 0)
        self.assertTrue(all(isinstance(s, float) and s > 0 for _, s in ev["top"]))
        self.assertNotIn("SEGREDOXYZ", self.raw_audit())
        self.assertNotIn("SEGREDO-DA-INTENT", self.raw_audit())

    def test_at_most_three_names_each_above_zero(self):
        # Covers: top 3 even with more candidates; nothing with score 0 (`speech` does not match the query).
        # Breaks if: k other than 3, score 0 listed.
        rows = REVIEWS + [row("extra", "code review pull request code review")]
        self.catalog_mock.return_value = rows
        out = self.suggest(FakeLLM())
        (ev,) = self.events()
        self.assertEqual(len(ev["top"]), 3)
        self.assertNotIn("speech", [n for n, _ in ev["top"]])

    def test_no_match_returns_none_in_on_and_still_audits(self):
        # Covers: mode on with no skill above zero injects no context; the audit records an empty top.
        # Breaks if: context "Skills that may apply: ." for an empty list.
        self.assertIsNone(self.suggest(FakeLLM("zzzz qqqq")))
        (ev,) = self.events()
        self.assertEqual(ev["top"], [])

    def test_shadow_audits_and_returns_nothing(self):
        # Covers: shadow writes the event and returns no context.
        # Breaks if: shadow injecting context, or not auditing.
        self.assertIsNone(self.suggest(FakeLLM(), mode="shadow"))
        (ev,) = self.events()
        self.assertEqual((ev["mode"], ev["q"]), ("shadow", "intent"))
        self.assertEqual(ev["top"][0][0], "review")

    def test_llm_comes_from_the_module_when_not_passed(self):
        # Covers: register() puts ctx.llm in skills.LLM and suggest uses it by default.
        # Breaks if: `llm or LLM` lost (always fallback).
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
        self.assertEqual([n for n, _ in ev["top"]], ["deploy"])  # BM25 over the request as written
        self.assertIn("deploy", out)

    def setUp(self):
        super().setUp()
        self.catalog_mock.return_value = THREE

    def test_model_error(self):
        # Breaks if: a model exception failing the turn, or audited as intent.
        self.check(FakeLLM(RuntimeError("boom")))

    def test_empty_line(self):
        # Breaks if: an empty line becoming the query (no results) instead of falling back to the request.
        self.check(FakeLLM(""))

    def test_no_llm_at_all(self):
        # Breaks if: llm None breaking the turn (profile without ctx.llm).
        self.check(None)

    def test_a_model_slower_than_the_budget(self):
        # Covers: a model that takes over 4 s; the turn returns in ~4 s, not 5.
        # Breaks if: result() without a timeout (waits for the model), budget above 4.5 s.
        self.check(FakeLLM(lambda: (self.release.wait(5), types.SimpleNamespace(text=INTENT))[1]))

    def test_the_request_is_cut_at_500_chars_in_the_fallback(self):
        # Covers: the fallback uses only the first 500 characters of the request.
        # Breaks if: the whole request as the query (would find `deploy` at the end).
        self.catalog_mock.return_value = THREE
        out = self.suggest(FakeLLM(""), text="x" * 500 + " deploy")
        self.assertIsNone(out)
        self.assertEqual(self.events()[0]["top"], [])

    def test_without_a_model_in_the_module_no_model_is_called(self):
        # Covers: skills.LLM None (register without skills_model) -> suggest calls no model, BM25 over the request, q="fallback".
        # Breaks if: intent submitted with LLM None, q="intent" in the audit, a query that is not the request text.
        with mock.patch.object(skills, "LLM", None), mock.patch.object(skills, "intent") as intent:
            out = skills.suggest(self.REQUEST, [], "sess", "turn", "on")
        intent.assert_not_called()
        (ev,) = self.events()
        self.assertEqual(ev["q"], "fallback")
        self.assertEqual([n for n, _ in ev["top"]], ["deploy"])
        self.assertIn("deploy", out)

    def test_without_a_model_in_the_module_the_request_is_cut_at_500_chars(self):
        # Breaks if: the 500-character cut applying only when a model answered empty.
        with mock.patch.object(skills, "LLM", None):
            out = skills.suggest("x" * 500 + " deploy", [], "sess", "turn", "on")
        self.assertIsNone(out)
        self.assertEqual(self.events()[0]["top"], [])


class PreLlmCall(Turn):
    def call(self, text=REQUEST, session="s", history=None):
        return plugin.pre_llm_call(
            user_message=text, session_id=session, turn_id="t", conversation_history=history
        )

    def setUp(self):
        super().setUp()
        p = mock.patch.object(skills, "LLM", FakeLLM())
        p.start()
        self.addCleanup(p.stop)

    def test_skills_is_a_feature_with_the_usual_modes(self):
        # Covers: `skills` in FEATURES (status, shadow-off) and accepted as off/shadow/on.
        # Breaks if: feature missing from FEATURES (/aegis-shadow-off does not turn it off).
        self.assertIn("skills", plugin.FEATURES)
        for value in ("off", "shadow", "on"):
            switches.set_mode("skills", value)
            self.assertEqual(switches.mode("skills"), value)
        plugin.cmd_shadow_off()
        self.assertEqual(switches.mode("skills"), "off")

    def test_off_never_touches_the_catalog_or_the_model(self):
        # Covers: default is off; no catalog, model or audit.
        # Breaks if: suggest called before looking at the mode.
        self.assertIsNone(self.call())
        self.catalog_mock.assert_not_called()
        self.assertEqual(skills.LLM.calls, [])
        self.assertEqual(self.events(), [])

    def test_on_returns_the_context_and_shadow_only_audits(self):
        # Covers: on injects {"context": ...}; shadow (also from the profile config) only audits.
        switches.set_mode("skills", "on")
        out = self.call()
        self.assertIn("review", out["context"])
        self.assertIn("skill_view", out["context"])
        switches.set_mode("skills", "shadow")
        self.assertIsNone(self.call())
        self.shadow_settled()
        self.assertEqual([e["mode"] for e in self.events()], ["on", "shadow"])
        switches.reset()
        switches.configure(lambda: {"skills": "shadow"})
        self.assertIsNone(self.call())
        self.shadow_settled()
        self.assertEqual(self.events()[-1]["mode"], "shadow")

    def shadow_settled(self):
        # the shadow run holds _SKILLS_SHADOW until it has audited
        self.assertTrue(plugin._SKILLS_SHADOW.acquire(timeout=5))
        plugin._SKILLS_SHADOW.release()

    def test_shadow_returns_without_waiting_and_a_busy_run_skips_the_turn(self):
        # Breaks if: shadow running suggest inline (the turn waits), or a second run starting while one is busy.
        switches.set_mode("skills", "shadow")
        calls = []

        def slow(*args):
            calls.append(args)
            self.release.wait(5)

        with mock.patch.object(skills, "suggest", slow):
            start = time.monotonic()
            self.assertIsNone(self.call())
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertIsNone(self.call(session="s2"))
            self.release.set()
            self.shadow_settled()
        self.assertEqual(len(calls), 1)

    def test_shadow_lock_is_released_when_the_worker_never_starts(self):
        switches.set_mode("skills", "shadow")
        for name, broken in (
            ("history", mock.patch.object(plugin, "_history", side_effect=RuntimeError)),
            ("start", mock.patch.object(threading.Thread, "start", side_effect=RuntimeError)),
        ):
            with self.subTest(name):
                with broken:
                    try:
                        self.call(session=name)
                    except RuntimeError:
                        pass  # the leak below is what fails the test
                free = plugin._SKILLS_SHADOW.acquire(blocking=False)
                plugin._SKILLS_SHADOW.release()  # also unsticks the other tests on failure
                self.assertTrue(free)
                self.assertEqual(self.events()[-1]["ev"], "error")

    def test_runtime_notices_and_empty_messages_are_not_requests(self):
        # Covers: a runtime notice and an empty message query nothing.
        # Breaks if: suggest before the _RUNTIME_NOTICE filter.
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
        # Breaks if: taking only the last answer, more than 2 exchanges, reversed order, block content becoming "".
        h = [
            {"role": "user", "content": "U0"},
            {"role": "assistant", "content": "A0"},
            {"role": "user", "content": "U1"},
            {"role": "assistant", "content": [{"type": "text", "text": "A1"}]},
            {"role": "user", "content": "U2"},
            {"role": "assistant", "content": "A2"},
            {"role": "user", "content": "ATUAL"},
        ]
        self.assertEqual(
            self.history_sent(h),
            "<user>U1</user>\n<agent>A1</agent>\n<user>U2</user>\n<agent>A2</agent>\n",
        )

    def test_the_current_request_is_dropped_only_when_it_is_the_last_user_message(self):
        # Breaks if: current request repeated in the history; dropping the last message even when it is the assistant's.
        self.assertEqual(
            self.history_sent(
                [
                    {"role": "user", "content": "U1"},
                    {"role": "assistant", "content": "A1"},
                    {"role": "user", "content": REQUEST},
                ]
            ),
            "<user>U1</user>\n<agent>A1</agent>\n",
        )
        self.assertEqual(
            self.history_sent(
                [{"role": "user", "content": "U1"}, {"role": "assistant", "content": "A1"}],
                session="h2",
            ),
            "<user>U1</user>\n<agent>A1</agent>\n",
        )

    def test_tool_turns_empty_assistant_and_runtime_notices_are_skipped(self):
        # Breaks if: role tool in the history, an assistant with only tool_calls, a runtime notice counted as an exchange.
        h = [
            {"role": "user", "content": "U1"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "content": "TOOLOUT"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "[agent-mesh] bot done after 3m"},
            {"role": "user", "content": "[IMPORTANT: background process finished]"},
            {"role": "user", "content": "ATUAL"},
        ]
        self.assertEqual(self.history_sent(h), "<user>U1</user>\n<agent>A1</agent>\n")
        h = [
            {"role": "user", "content": "U1"},
            {"role": "assistant", "content": "A1"},
            {"role": "user", "content": "U2"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
            {"role": "tool", "content": "TOOLOUT"},
            {"role": "user", "content": "ATUAL"},
        ]
        self.assertEqual(
            self.history_sent(h, session="h2"),
            "<user>U1</user>\n<agent>A1</agent>\n<user>U2</user>\n",
        )
        h = [
            {"role": "user", "content": "U1"},
            {"role": "assistant", "content": "FINAL"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
            {"role": "user", "content": "ATUAL"},
        ]
        self.assertEqual(
            self.history_sent(h, session="h3"), "<user>U1</user>\n<agent>FINAL</agent>\n"
        )

    def test_the_reply_to_a_runtime_notice_leaves_with_it(self):
        # Breaks if: "resp aviso" in place of "final A"; a notice without a reply erasing the previous final answer.
        m = lambda r, c: {"role": r, "content": c}
        h = [
            m("user", "pede A"),
            m("assistant", "final A"),
            m("user", "[System: aviso]"),
            m("assistant", "resp aviso"),
            m("user", "pede B"),
            m("assistant", "final B"),
            m("user", "ATUAL"),
        ]
        self.assertEqual(
            self.history_sent(h),
            "<user>pede A</user>\n<agent>final A</agent>\n"
            "<user>pede B</user>\n<agent>final B</agent>\n",
        )
        h = [
            m("user", "pede A"),
            m("assistant", "final A"),
            m("user", "[System: aviso]"),
            m("user", "ATUAL"),
        ]
        self.assertEqual(
            self.history_sent(h, session="h2"), "<user>pede A</user>\n<agent>final A</agent>\n"
        )
        h = [
            m("user", "pede A"),
            m("assistant", "final A"),
            m("user", "[System: aviso]"),
            m("user", "pede B"),
            m("user", "ATUAL"),
        ]
        self.assertEqual(
            self.history_sent(h, session="h3"),
            "<user>pede A</user>\n<agent>final A</agent>\n<user>pede B</user>\n",
        )

    def test_between_two_assistant_messages_only_the_last_one_stays(self):
        # Breaks if: narration between tools entering the history, keeping the first instead of the last.
        h = [
            {"role": "user", "content": "U1"},
            {"role": "assistant", "content": "NARRACAO"},
            {"role": "tool", "content": "x"},
            {"role": "assistant", "content": "FINAL"},
            {"role": "user", "content": "ATUAL"},
        ]
        self.assertEqual(self.history_sent(h), "<user>U1</user>\n<agent>FINAL</agent>\n")

    def test_fewer_than_two_exchanges_and_no_history_do_not_fail(self):
        # Breaks if: IndexError/None on a short, empty or None history.
        self.assertEqual(self.history_sent([{"role": "user", "content": "ATUAL"}], session="a"), "")
        self.assertEqual(self.history_sent([], session="b"), "")
        self.assertEqual(self.history_sent(None, session="c"), "")
        self.assertEqual(
            self.history_sent(
                [{"role": "assistant", "content": "A1"}, {"role": "user", "content": "X"}],
                session="d",
            ),
            "<agent>A1</agent>\n",
        )

    def test_a_broken_catalog_leaves_the_research_advice_unchanged(self):
        # Covers: the selector never fails the turn and does not touch the research advice; the audit records the error.
        # Breaks if: a catalog exception rising, advice lost, `parts` with None becoming "None".
        answers = mock.patch.multiple(plugin.research, needs_source=lambda text, **k: (0.97, 0.0))
        switches.set_mode("research", "on")
        with answers:
            baseline = self.call(session="a")  # skills still off: only the research advice
        self.assertIn("Do not answer from memory", baseline["context"])
        switches.set_mode("skills", "on")
        self.catalog_mock.side_effect = RuntimeError("catalog down")
        with answers:
            out = self.call(session="b")
        self.assertEqual(out, baseline)
        self.assertEqual(self.events()[-1]["ev"], "error")
        self.assertNotIn("SEGREDOXYZ", self.raw_audit())

    def test_the_advice_and_the_suggestion_are_joined(self):
        # Covers: research and skills in the same context, research first.
        # Breaks if: one overwriting the other.
        switches.set_mode("research", "on")
        switches.set_mode("skills", "on")
        with mock.patch.multiple(plugin.research, needs_source=lambda text, **k: (0.97, 0.0)):
            out = self.call()
        ctx = out["context"]
        self.assertLess(ctx.index("Do not answer from memory"), ctx.index("review"))


class Register(unittest.TestCase):
    _SEM = object()  # ctx without get_config

    def setUp(self):
        plugin._MIDDLEWARE.clear()
        self.addCleanup(plugin._MIDDLEWARE.clear)
        self.addCleanup(switches.configure, None)
        self.addCleanup(setattr, skills, "LLM", skills.LLM)

    def ctx(self, model=_SEM):
        """register() ctx: `model` is what get_config("skills_model") returns; no get_config when absent."""
        ctx = types.SimpleNamespace(
            register_hook=lambda name, fn: None, llm=object(), register_auxiliary_task=mock.Mock()
        )
        if model is not self._SEM:
            ctx.get_config = lambda key: model if key == "skills_model" else None
        return ctx

    def test_register_pins_the_aux_task_and_hands_over_llm(self):
        # Covers: with skills_model, the aegis_skill_intent task gets defaults={"model": <model without spaces>} and skills.LLM = ctx.llm.
        # Breaks if: defaults without the model, task name changed, LLM not assigned (always fallback in production).
        for model in ("claude-haiku-5-5", "  claude-haiku-5-5  "):
            with self.subTest(model=model):
                ctx = self.ctx(model)
                plugin.register(ctx)
                args, kwargs = ctx.register_auxiliary_task.call_args
                self.assertEqual(args[0], "aegis_skill_intent")
                self.assertEqual(kwargs["defaults"], {"model": "claude-haiku-5-5"})
                self.assertIs(skills.LLM, ctx.llm)

    def test_without_a_model_the_task_has_no_defaults_and_no_llm(self):
        # Covers: ctx without get_config, or with None, "", "   " or a non-string value -> defaults=None and skills.LLM None.
        # Breaks if: defaults with an empty model, LLM handed over with no model configured.
        for label, ctx in (
            ("no get_config", self.ctx()),
            ("None", self.ctx(None)),
            ("empty", self.ctx("")),
            ("spaces", self.ctx("   ")),
            ("number", self.ctx(123)),
            ("lista", self.ctx(["claude-haiku-5-5"])),
        ):
            with self.subTest(model=label):
                plugin.register(ctx)
                args, kwargs = ctx.register_auxiliary_task.call_args
                self.assertEqual(args[0], "aegis_skill_intent")
                self.assertIsNone(kwargs["defaults"])
                self.assertIsNone(skills.LLM)

    def test_an_older_hermes_without_the_aux_api_still_registers(self):
        # Covers: a ctx without register_auxiliary_task or llm does not break register (hasattr/getattr).
        # Breaks if: a direct call to ctx.register_auxiliary_task / ctx.llm.
        hooks = {}
        ctx = types.SimpleNamespace(register_hook=lambda name, fn: hooks.__setitem__(name, fn))
        self.addCleanup(setattr, skills, "LLM", skills.LLM)
        plugin.register(ctx)
        self.assertIn("pre_llm_call", hooks)
        self.assertIsNone(skills.LLM)

    def test_the_manifest_lists_the_language_setting(self):
        # Covers: AEGIS_SKILLS_LANGUAGE in optional_env with default English.
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text()
        self.assertIn("AEGIS_SKILLS_LANGUAGE", text)
        self.assertIn('default: "English"', text)

    def test_the_manifest_requires_the_skills_model(self):
        # Covers: config_schema.skills_model with type: str and required: true.
        # Breaks if: field missing from config_schema, type changed, required false or absent.
        text = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text()
        self.assertIn("config_schema:", text)
        block = text.split("config_schema:", 1)[1]
        self.assertIn("skills_model:", block)
        field = []
        for ln in block.split("skills_model:", 1)[1].splitlines():
            if ln.strip() and not ln.startswith("    "):  # another field of config_schema
                break
            field.append(ln.strip())
        self.assertIn("type: str", field)
        self.assertIn("required: true", field)


class CallerContext(Turn):
    def test_a_contextvar_set_by_the_caller_is_visible_inside_intent(self):
        # Covers: the intent call runs in a copy of the caller's context (the host reads its session from it).
        # Breaks if: the pool ran intent without copy_context (the value would be None).
        import contextvars

        var = contextvars.ContextVar("aegis_test_session", default=None)
        seen = []

        def reply():
            seen.append(var.get())
            return types.SimpleNamespace(text=INTENT)

        var.set("sess-42")
        self.suggest(FakeLLM(reply))
        self.assertEqual(seen, ["sess-42"])


if __name__ == "__main__":
    unittest.main()
