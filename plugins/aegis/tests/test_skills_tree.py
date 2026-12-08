"""Unit tests for hierarchical skill selection via parallel Beam Search (skills_tree.py).

Offline. Tests cover blake2b hash caching, geometric mean path scoring, tree compilation,
separation metric, batched calls per level, beam width pruning, and fail-open edge cases.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import sys
import unittest
from pathlib import Path
from unittest import mock

from aegis.core import client  # noqa: E402
from aegis.gates import skills_tree  # noqa: E402

_HOME = tempfile.TemporaryDirectory()
_ENV = mock.patch.dict("os.environ", {"HERMES_HOME": _HOME.name})


def setUpModule():  # nothing here may touch the real ~/.hermes (manifest, audit)
    _ENV.start()


def tearDownModule():
    _ENV.stop()
    _HOME.cleanup()


def mock_ask_choice(distributions):
    """Factory for fake client.ask that returns choice answers from a pre-defined map.

    distributions: dict of {question_name_substring or child_target: {child_id: prob, ...}}
    """
    call_log = []

    def fake_ask(state, questions, timeout=4.0, **kw):
        call_log.append({"state": state, "questions": questions, "kw": kw})
        answers = {}
        for q_name, q_data in questions.items():
            criteria = q_data.get("criteria", {})
            probs = {}
            # Match distribution by question prompt or criteria keys
            for key_match, dist in distributions.items():
                if key_match in q_name or any(key_match in c for c in criteria):
                    probs = dist
                    break
            if not probs:
                # Default uniform distribution if unmapped
                n = len(criteria)
                probs = {cid: 1.0 / n for cid in criteria} if n else {}

            # Pick argmax
            picked = max(probs, key=probs.get) if probs else ""
            answers[q_name] = {
                "type": "choice",
                "choice": picked,
                "probabilities": probs,
                "confidence": probs.get(picked, 1.0),
            }
        return {"answers": answers, "usage": {"cost": 0.00005}, "latency_ms": 15}

    fake_ask.calls = call_log
    return fake_ask


class SkillMarkdownParsing(unittest.TestCase):
    """Regressões sintéticas de frontmatter e descoberta offline, sem catálogo privado."""

    def test_yaml_descriptions_and_top_level_fields(self):
        # Cobre: YAML completo + falha se metadata aninhada sobrescrever campos raiz.
        cases = (
            (">\n  First line\n  second line", "First line second line"),
            ("|\n  First line\n  second line", "First line\nsecond line"),
            ("First line\n  second line", "First line second line"),
            (r'"Before --- after\nnext\t\u00e7 \"quoted\""',
             'Before --- after\nnext\tç "quoted"'),
            ("'It''s a description: before --- after'",
             "It's a description: before --- after"),
        )
        for source, expected in cases:
            text = (f"---\nname: root-name\ndescription: {source}\n"
                    "metadata:\n  name: nested-name\n  description: nested-description\n"
                    "---\n# Heading\nBody fallback\n")
            for bom_crlf in (False, True):
                with self.subTest(source=source, bom_crlf=bom_crlf):
                    document = "\ufeff" + text.replace("\n", "\r\n") if bom_crlf else text
                    parsed = skills_tree.parse_skill_markdown(document, "folder")
                    self.assertEqual(set(parsed), {"name", "description"})
                    self.assertEqual(parsed["name"], "root-name")
                    # Não fixa LF terminal; preserva conteúdo e quebras internas.
                    self.assertEqual(parsed["description"].rstrip("\n"), expected)

    def test_unusable_frontmatter_falls_back_only_to_body(self):
        # Cobre: YAML inválido/tipos errados + falha se o fallback vazar frontmatter.
        cases = (
            "metadata:\n  name: nested-name\n  description: nested-description",
            "name: front-name\ndescription: [unterminated",
            "name: 42\ndescription: front-description",
            "name: true\ndescription: front-description",
            "name: [wrong]\ndescription: front-description",
            "name: {nested: wrong}\ndescription: front-description",
            "name: front-name\ndescription: 42",
            "name: front-name\ndescription: false",
            "name: front-name\ndescription: null",
            "name: front-name\ndescription: [wrong]",
            "name: front-name\ndescription: {nested: wrong}",
            "- not\n- a mapping",
            "frontmatter scalar",
            "name: !!int abc\ndescription: front-description",
            "name: 2024-02-30\ndescription: front-description",
            "",
        )
        for frontmatter in cases:
            for body, expected in (("\n# Heading\n\nBody fallback\nSecond line", "Body fallback"),
                                   ("\n# Heading only\n", "")):
                with self.subTest(frontmatter=frontmatter, body=body):
                    text = f"---\n{frontmatter}\n---\n{body}"
                    self.assertEqual(skills_tree.parse_skill_markdown(text, "folder"),
                                     {"name": "folder", "description": expected})

    def test_python_tags_are_rejected_without_execution(self):
        # Cobre: tag Python insegura + falha se um loader executar o construtor.
        text = ("---\nname: front-name\n"
                "description: !!python/object/apply:os.system ['forbidden']\n"
                "---\n# Heading\nBody fallback\n")
        with mock.patch("os.system") as execute:
            self.assertEqual(skills_tree.parse_skill_markdown(text, "folder"),
                             {"name": "folder", "description": "Body fallback"})
            execute.assert_not_called()

    def test_without_frontmatter_uses_the_entire_body(self):
        # Cobre: corpo sem YAML + falha se '---' inline for tratado como delimitador.
        cases = (
            ("\n# Heading\n\nBody fallback\nSecond line", "Body fallback"),
            ("Intro --- still body\nname: not-frontmatter", "Intro --- still body"),
            ("---not-a-delimiter\nname: not-frontmatter\n---\nBody", "---not-a-delimiter"),
            ("\n# Heading only\n", ""),
            ("", ""),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(skills_tree.parse_skill_markdown(text, "folder"),
                                 {"name": "folder", "description": expected})

    def test_discovery_and_tree_preserve_parsed_fields_offline(self):
        # Cobre: arquivos diretos/categorizados -> árvore + falha se parser perder campos.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            documents = (
                ("direct", "root-name", "Folded first second",
                 "\ufeff---\r\nname: root-name\r\ndescription: >-\r\n"
                 "  Folded first\r\n  second\r\nmetadata:\r\n  name: nested-name\r\n---\r\nBody\r\n"),
                ("testing/grouped", "grouped-name", "Literal first\nsecond",
                 "---\nname: grouped-name\ndescription: |-\n  Literal first\n  second\n---\nBody\n"),
                ("invalid", "invalid", "Body fallback",
                 "---\nname: 42\ndescription: front-description\n---\n# Heading\nBody fallback\n"),
            )
            expected = []
            for folder, name, description, text in documents:
                path = root / folder / "SKILL.md"
                path.parent.mkdir(parents=True)
                path.write_bytes(text.encode("utf-8"))
                item = {"name": name, "description": description, "path": str(path)}
                if folder == "testing/grouped":
                    item["category"] = "testing"
                expected.append(item)
            found = skills_tree.discover_skills(root_dir=root, include_plugins=False)
            self.assertEqual(sorted(found, key=lambda item: item["name"]),
                             sorted(expected, key=lambda item: item["name"]))
            tree = skills_tree.build_tree_from_skills(found)
            self.assertEqual(tree.total_skills, len(expected))
            for item in expected:
                with self.subTest(name=item["name"]):
                    leaf = tree.root.find_node(f"skill:{item['name']}")
                    self.assertIsNotNone(leaf)
                    self.assertEqual(leaf.description, item["description"])
                    self.assertEqual(leaf.data, item)


    def test_discovery_skips_acceptance_fixtures(self):
        # Cobre: fixtures de teste do Hermes (<nome>-acceptance-<hash32>) nunca viram recomendação.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("timer-acceptance-d632cda8e60041b0acf01f500a8f5291", "real-skill",
                           "acceptance-criteria"):
                (root / folder).mkdir()
                (root / folder / "SKILL.md").write_text(f"---\nname: {folder}\ndescription: d\n---\n")
            found = sorted(s["name"] for s in skills_tree.discover_skills(root_dir=root, include_plugins=False))
            self.assertEqual(found, ["acceptance-criteria", "real-skill"])


class SkillMarkdownCache(unittest.TestCase):
    def setUp(self):
        skills_tree._PARSED.clear()

    def test_same_text_is_parsed_once_and_copies_are_independent(self):
        text = "---\nname: alpha\ndescription: first\n---\nbody\n"
        with mock.patch.object(skills_tree, "safe_load", wraps=skills_tree.safe_load) as load:
            first = skills_tree.parse_skill_markdown(text, "folder")
            first["description"] = "mutated"
            second = skills_tree.parse_skill_markdown(text, "folder")
        self.assertEqual(second, {"name": "alpha", "description": "first"})
        self.assertEqual(load.call_count, 1)

    def test_edited_text_is_parsed_again(self):
        with mock.patch.object(skills_tree, "safe_load", wraps=skills_tree.safe_load) as load:
            skills_tree.parse_skill_markdown("---\nname: alpha\ndescription: one\n---\n", "f")
            edited = skills_tree.parse_skill_markdown("---\nname: alpha\ndescription: two\n---\n", "f")
        self.assertEqual(edited["description"], "two")
        self.assertEqual(load.call_count, 2)

    def test_cache_is_bounded(self):
        with mock.patch.object(skills_tree, "_PARSED_MAX", 2):
            for name in ("a", "b", "c"):
                skills_tree.parse_skill_markdown(f"---\nname: {name}\n---\n", name)
        self.assertEqual(len(skills_tree._PARSED), 2)


class CatalogHashAndCache(unittest.TestCase):
    def setUp(self):
        skills_tree.clear_tree_cache()

    def test_hash_is_deterministic_and_order_independent(self):
        s1 = [
            {"name": "b-skill", "category": "devops", "description": "b desc"},
            {"name": "a-skill", "category": "security", "description": "a desc"},
        ]
        s2 = [
            {"name": "a-skill", "category": "security", "description": "a desc"},
            {"name": "b-skill", "category": "devops", "description": "b desc"},
        ]
        h1 = skills_tree.compute_catalog_hash(s1)
        h2 = skills_tree.compute_catalog_hash(s2)
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 32)  # 16 bytes hex

    def test_hash_changes_if_any_field_changes(self):
        base = [{"name": "skill-1", "category": "sec", "description": "desc"}]
        h_base = skills_tree.compute_catalog_hash(base)
        self.assertNotEqual(h_base, skills_tree.compute_catalog_hash([{"name": "skill-2", "category": "sec", "description": "desc"}]))
        self.assertNotEqual(h_base, skills_tree.compute_catalog_hash([{"name": "skill-1", "category": "ops", "description": "desc"}]))
        self.assertNotEqual(h_base, skills_tree.compute_catalog_hash([{"name": "skill-1", "category": "sec", "description": "diff desc"}]))

    def test_cache_returns_identical_tree_object_in_memory(self):
        skills = [{"name": "exploit-x", "description": "test exploit"}]
        tree1 = skills_tree.get_or_build_tree(skills)
        tree2 = skills_tree.get_or_build_tree(skills)
        self.assertIs(tree1, tree2)

    def test_cache_rebuilds_when_skill_list_changes(self):
        tree1 = skills_tree.get_or_build_tree([{"name": "skill-1"}])
        tree2 = skills_tree.get_or_build_tree([{"name": "skill-2"}])
        self.assertIsNot(tree1, tree2)
        self.assertNotEqual(tree1.catalog_hash, tree2.catalog_hash)


class GeometricPathScore(unittest.TestCase):
    def test_empty_probs_returns_unit_score(self):
        cand = skills_tree.PathCandidate(node=mock.Mock(), probs=[])
        self.assertEqual(cand.path_score, 1.0)

    def test_single_transition_equals_probability(self):
        cand = skills_tree.PathCandidate(node=mock.Mock(), probs=[0.85])
        self.assertAlmostEqual(cand.path_score, 0.85, places=5)

    def test_depth_two_geometric_mean(self):
        # sqrt(0.9 * 0.4) = sqrt(0.36) = 0.6
        cand = skills_tree.PathCandidate(node=mock.Mock(), probs=[0.9, 0.4])
        self.assertAlmostEqual(cand.path_score, 0.6, places=5)

    def test_depth_three_geometric_mean(self):
        # (0.8 * 0.8 * 0.8) ** (1/3) = 0.8
        cand = skills_tree.PathCandidate(node=mock.Mock(), probs=[0.8, 0.8, 0.8])
        self.assertAlmostEqual(cand.path_score, 0.8, places=5)

    def test_zero_probability_uses_epsilon_without_crashing(self):
        cand = skills_tree.PathCandidate(node=mock.Mock(), probs=[0.0, 0.8])
        self.assertTrue(math.isfinite(cand.path_score))
        self.assertGreater(cand.path_score, 0.0)
        self.assertLess(cand.path_score, 0.01)


class TreeTaxonomyBuilder(unittest.TestCase):
    def test_explicit_categories_form_hierarchy(self):
        skills = [
            {"name": "pytest-runner", "category": "software-development/testing", "description": "run pytest"},
            {"name": "debugger", "category": "software-development/debug", "description": "debug code"},
            {"name": "docker-build", "category": "devops", "description": "build containers"},
        ]
        tree = skills_tree.build_tree_from_skills(skills)
        self.assertEqual(tree.total_skills, 3)

        # Root has software-development and devops
        macro_ids = set(tree.root.children.keys())
        self.assertIn("macro:software-development", macro_ids)
        self.assertIn("macro:devops", macro_ids)

        # Subdomains under software-development
        sd = tree.root.children["macro:software-development"]
        self.assertIn("sub:software-development/testing", sd.children)
        self.assertIn("sub:software-development/debug", sd.children)

        # Leaf skills
        sub_test = sd.children["sub:software-development/testing"]
        self.assertIn("skill:pytest-runner", sub_test.children)
        leaf = sub_test.children["skill:pytest-runner"]
        self.assertTrue(leaf.is_leaf)
        self.assertEqual(leaf.name, "pytest-runner")

    def test_security_prefix_heuristics(self):
        skills = [
            {"name": "analyzing-malware", "description": "analyze binary"},
            {"name": "detecting-lateral-movement", "description": "detect attack"},
            {"name": "hunting-cobalt-strike", "description": "hunt beacons"},
        ]
        tree = skills_tree.build_tree_from_skills(skills)
        self.assertIn("macro:security", tree.root.children)
        sec = tree.root.children["macro:security"]
        self.assertIn("sub:security/forensics-analysis", sec.children)
        self.assertIn("sub:security/detection-hunting", sec.children)

    def test_names_without_category_or_security_prefix_land_in_general_tools(self):
        skills = [
            {"name": "brainstorming", "description": "design work"},
            {"name": "writing-plans", "description": "plan implementation"},
            {"name": "delegate-bot", "description": "delegate task"},
        ]
        tree = skills_tree.build_tree_from_skills(skills)
        self.assertEqual(list(tree.root.children), ["macro:general"])
        general = tree.root.children["macro:general"]
        self.assertIn("General-purpose", general.description)
        self.assertEqual(list(general.children), ["sub:general/tools"])
        self.assertEqual(sorted(general.children["sub:general/tools"].children),
                         ["skill:brainstorming", "skill:delegate-bot", "skill:writing-plans"])

    def test_the_category_alone_places_a_skill_and_curated_descriptions_come_by_category(self):
        skills = [{"name": "delegate-bot", "category": "autonomous-ai-agents/agent-management", "description": "d"},
                  {"name": "brainstorming", "category": "software-development", "description": "d"}]
        tree = skills_tree.build_tree_from_skills(skills)
        agents = tree.root.children["macro:autonomous-ai-agents"]
        self.assertIn("Orchestrating AI agents", agents.description)
        self.assertIn("Hermes Agent configuration",
                      agents.children["sub:autonomous-ai-agents/agent-management"].description)
        self.assertIn("skill:brainstorming",
                      tree.root.children["macro:software-development"].children["sub:software-development/general"].children)

    def test_a_name_in_no_fixed_list_is_not_classified_by_its_name(self):
        for name in ("superpowers:brainstorming", "ponytail:review", "whatsapp-bridge"):
            with self.subTest(name=name):
                tree = skills_tree.build_tree_from_skills([{"name": name, "description": "d"}])
                self.assertEqual(list(tree.root.children), ["macro:general"])


class BeamSearchTraversal(unittest.TestCase):
    def setUp(self):
        # Construct a controlled 3-level taxonomy
        self.skills = [
            # Security -> AD -> DCSync
            {"name": "hunting-dcsync", "category": "security/active-directory", "description": "hunt dcsync replication"},
            # Security -> AD -> Kerberoasting
            {"name": "exploiting-kerberoasting", "category": "security/active-directory", "description": "kerberoast service tickets"},
            # Security -> Cloud -> S3 audit
            {"name": "auditing-s3-buckets", "category": "security/cloud", "description": "audit s3 bucket permissions"},
            # Dev -> Testing -> TDD
            {"name": "test-driven-development", "category": "dev/testing", "description": "write tests before code"},
        ]
        self.tree = skills_tree.build_tree_from_skills(self.skills)

    def test_clear_winner_beam_search(self):
        # User asks: "audit Active Directory for DCSync attacks"
        # Level 1: macro:security vs macro:dev -> security 0.95, dev 0.05
        # Level 2: sub:security/active-directory vs sub:security/cloud -> AD 0.90, cloud 0.10
        # Level 3: hunting-dcsync vs exploiting-kerberoasting -> dcsync 0.92, kerberoast 0.08
        dist = {
            "macro:security": {"macro:security": 0.95, "macro:dev": 0.05},
            "sub:security/active-directory": {"sub:security/active-directory": 0.90, "sub:security/cloud": 0.10},
            "skill:hunting-dcsync": {"skill:hunting-dcsync": 0.92, "skill:exploiting-kerberoasting": 0.08},
        }
        ask = mock_ask_choice(dist)
        res = skills_tree.traverse_beam_search(self.tree, "audit Active Directory for DCSync",
                                               beam_width=2, threshold=0.5, ask=ask)
        self.assertTrue(res.ok)
        self.assertEqual(len(res.selected), 1)
        top = res.top()
        self.assertEqual(top.name, "hunting-dcsync")
        # geometric mean: (0.95 * 0.90 * 0.92) ** (1/3) ~ 0.923
        expected_score = (0.95 * 0.90 * 0.92) ** (1 / 3)
        self.assertAlmostEqual(top.path_score, expected_score, places=2)
        self.assertGreater(res.separation, 1.5)
        # Verify batched call count: exactly 3 calls (1 for Level 1, 1 for Level 2, 1 for Level 3)
        self.assertEqual(res.total_calls, 3)

    def test_ambiguity_retains_both_candidates_in_beam(self):
        # Ambiguous query spanning AD: dcsync and kerberoasting both relevant
        dist = {
            "macro:security": {"macro:security": 0.92, "macro:dev": 0.08},
            "sub:security/active-directory": {"sub:security/active-directory": 0.88, "sub:security/cloud": 0.12},
            # Close scores at leaf level: 0.55 vs 0.45
            "skill:hunting-dcsync": {"skill:hunting-dcsync": 0.55, "skill:exploiting-kerberoasting": 0.45},
        }
        ask = mock_ask_choice(dist)
        res = skills_tree.traverse_beam_search(self.tree, "Active Directory credential attacks",
                                               beam_width=2, threshold=0.4, ask=ask)
        self.assertTrue(res.ok)
        self.assertEqual(len(res.selected), 2)
        names = [s.name for s in res.selected]
        self.assertEqual(names, ["hunting-dcsync", "exploiting-kerberoasting"])
        # Separation ratio is close to 1.x due to ambiguity
        self.assertLess(res.separation, 1.4)
        self.assertGreaterEqual(res.separation, 1.0)

    def test_threshold_pruning_drops_weak_matches(self):
        # High threshold drops secondary weak match
        dist = {
            "macro:security": {"macro:security": 0.90, "macro:dev": 0.10},
            "sub:security/active-directory": {"sub:security/active-directory": 0.85, "sub:security/cloud": 0.15},
            "skill:hunting-dcsync": {"skill:hunting-dcsync": 0.90, "skill:exploiting-kerberoasting": 0.10},
        }
        ask = mock_ask_choice(dist)
        # With threshold 0.8, dcsync passes (~0.88) while kerberoasting (~0.42) is filtered out
        res = skills_tree.traverse_beam_search(self.tree, "hunt dcsync",
                                               beam_width=2, threshold=0.8, ask=ask)
        self.assertEqual(len(res.selected), 1)
        self.assertEqual(res.selected[0].name, "hunting-dcsync")

    def test_single_child_is_deterministic_without_extra_api_call(self):
        # A tree branch with a single child skips client.choice for that node
        skills = [
            {"name": "only-test", "category": "dev/testing", "description": "sole test skill"},
            {"name": "other-skill", "category": "ops/deploy", "description": "ops deploy skill"},
        ]
        tree = skills_tree.build_tree_from_skills(skills)
        # ops/deploy has only 1 child: "only-test" in testing has 1 child
        dist = {
            "macro:dev": {"macro:dev": 0.90, "macro:ops": 0.10},
        }
        ask = mock_ask_choice(dist)
        res = skills_tree.traverse_beam_search(tree, "run test", beam_width=1, threshold=0.5, ask=ask)
        self.assertTrue(res.ok)
        # Root has 2 children (dev, ops) -> 1 call.
        # Dev has 1 child (testing) -> deterministic, no call.
        # Testing has 1 child (only-test) -> deterministic, no call.
        # Total calls = 1!
        self.assertEqual(res.total_calls, 1)
        self.assertEqual(len(res.selected), 1)
        self.assertEqual(res.selected[0].name, "only-test")

    def test_beam_search_recovers_from_early_greedy_mistake(self):
        # Demonstrates why Beam Search (K=2) beats Greedy Search (K=1):
        # Tree with 2 branches in dev and 2 branches in security.
        # Level 1: macro:dev starts slightly ahead at 0.52 vs macro:security at 0.48.
        # Level 2: inside dev, the choice is split evenly (0.50 / 0.50).
        # Level 2: inside security, active-directory is a strong match (0.95 vs 0.05).
        # Level 3: dcsync is confident (0.95 vs 0.05).
        # Path scores:
        #   dev path: (0.52 * 0.50 * 0.50) ** (1/3) ~ 0.506
        #   security path: (0.48 * 0.95 * 0.95) ** (1/3) ~ 0.757
        # Greedy (K=1) would commit to dev and pick the wrong skill.
        # Beam Search (K=2) preserves both and correctly surfaces hunting-dcsync!
        skills = [
            {"name": "hunting-dcsync", "category": "security/active-directory", "description": "hunt dcsync replication"},
            {"name": "exploiting-kerberoasting", "category": "security/active-directory", "description": "kerberoast service tickets"},
            {"name": "auditing-s3-buckets", "category": "security/cloud", "description": "audit s3 bucket permissions"},
            {"name": "tdd-unit", "category": "dev/testing", "description": "unit tests"},
            {"name": "tdd-integ", "category": "dev/testing", "description": "integration tests"},
            {"name": "doc-gen", "category": "dev/docs", "description": "docs"},
            {"name": "doc-lint", "category": "dev/docs", "description": "doc lint"},
        ]
        tree = skills_tree.build_tree_from_skills(skills)
        dist = {
            "macro:dev": {"macro:dev": 0.52, "macro:security": 0.48},
            "sub:dev/testing": {"sub:dev/testing": 0.50, "sub:dev/docs": 0.50},
            "skill:tdd-unit": {"skill:tdd-unit": 0.50, "skill:tdd-integ": 0.50},
            "sub:security/active-directory": {"sub:security/active-directory": 0.95, "sub:security/cloud": 0.05},
            "skill:hunting-dcsync": {"skill:hunting-dcsync": 0.95, "skill:exploiting-kerberoasting": 0.05},
        }
        ask = mock_ask_choice(dist)
        res = skills_tree.traverse_beam_search(tree, "DCSync attack", beam_width=2, threshold=0.5, ask=ask)
        self.assertTrue(res.ok)
        self.assertEqual(res.top().name, "hunting-dcsync")

    def test_beam_width_pruning_limits_active_candidates(self):
        # 4 branches under root, beam_width=2 must strictly prune to 2
        skills = [{"name": f"skill-{i}", "category": f"cat-{i}", "description": f"desc {i}"} for i in range(4)]
        tree = skills_tree.build_tree_from_skills(skills)
        # Root has 4 children
        dist = {
            "macro:cat-0": {f"macro:cat-{i}": (0.4 if i == 0 else 0.3 if i == 1 else 0.2 if i == 2 else 0.1) for i in range(4)}
        }
        ask = mock_ask_choice(dist)
        res = skills_tree.traverse_beam_search(tree, "query", beam_width=2, threshold=0.01, ask=ask)
        # Even with threshold=0.01 allowing all leaves, beam_width=2 means at most 2 branches survived
        self.assertLessEqual(len(res.selected), 2)
        self.assertEqual(len(res.selected), 2)

    def test_max_selected_caps_output_independently_of_beam_width(self):
        # beam keeps 4 paths open, but only the top 2 are shown, best first
        skills = [{"name": f"skill-{i}", "category": f"cat-{i}", "description": f"desc {i}"} for i in range(4)]
        tree = skills_tree.build_tree_from_skills(skills)
        dist = {"macro:cat-0": {f"macro:cat-{i}": p for i, p in enumerate((0.4, 0.3, 0.2, 0.1))}}
        res = skills_tree.traverse_beam_search(tree, "query", beam_width=4, threshold=0.01, max_selected=2,
                                               ask=mock_ask_choice(dist))
        self.assertEqual([s.name for s in res.selected], ["skill-0", "skill-1"])
        wide = skills_tree.traverse_beam_search(tree, "query", beam_width=4, threshold=0.01, max_selected=10,
                                                ask=mock_ask_choice(dist))
        self.assertEqual(len(wide.selected), 4)
    def test_empty_and_sensitive_requests_fail_open_instantly(self):
        ask = mock.Mock()
        r1 = skills_tree.traverse_beam_search(self.tree, "   ", ask=ask)
        self.assertEqual((r1.ok, r1.reason, len(r1.selected)), (False, "empty", 0))

        r2 = skills_tree.traverse_beam_search(self.tree, "my secret key is sk-1234567890123456", ask=ask)
        self.assertEqual((r2.ok, r2.reason, len(r2.selected)), (False, "sensitive", 0))
        ask.assert_not_called()

    def test_model_decision_error_fails_open(self):
        def boom(*a, **kw):
            raise client.DecisionError("timeout")
        res = skills_tree.traverse_beam_search(self.tree, "do something", ask=boom)
        self.assertEqual((res.ok, res.reason, len(res.selected)), (False, "timeout", 0))



class NeedsSkill(unittest.TestCase):
    """Small talk gets no skills: the first request also asks whether the request needs one."""

    def setUp(self):
        self.tree = skills_tree.build_tree_from_skills([
            {"name": "hunting-dcsync", "category": "security/active-directory", "description": "hunt dcsync"},
            {"name": "test-driven-development", "category": "dev/testing", "description": "write tests first"},
        ])

    def ask(self, need):
        base = mock_ask_choice({})
        calls = []

        def ask(state, questions, **kw):
            calls.append(sorted(questions))
            out = base(state, {k: v for k, v in questions.items() if k != "needs_skill"}, **kw)
            if "needs_skill" in questions:
                out["answers"]["needs_skill"] = {"type": "noul", "noul": need}
            return out
        ask.calls = calls
        return ask

    def test_small_talk_stops_after_the_first_request(self):
        ask = self.ask(0.001)
        res = skills_tree.traverse_beam_search(self.tree, "bom dia", ask=ask)
        self.assertEqual((res.ok, res.selected, res.reason, res.total_calls), (True, [], "no_skill", 1))

    def test_a_task_searches_and_the_question_rides_only_the_first_request(self):
        ask = self.ask(0.9)
        res = skills_tree.traverse_beam_search(self.tree, "write tests", ask=ask)
        self.assertTrue(res.selected)
        self.assertIn("needs_skill", ask.calls[0])
        self.assertTrue(all("needs_skill" not in c for c in ask.calls[1:]))

    def test_need_cut_none_always_searches(self):
        res = skills_tree.traverse_beam_search(self.tree, "bom dia", ask=self.ask(0.0), need_cut=None)
        self.assertTrue(res.selected)


class ManifestDiskCache(unittest.TestCase):
    def test_save_and_load_manifest_roundtrip(self):
        skills = [
            {"name": "m-skill", "category": "sec", "description": "some desc"},
            {"name": "flow:brainstorming", "category": "flow", "description": "ideation"},
        ]
        tree = skills_tree.build_tree_from_skills(skills)
        target = Path(tempfile.gettempdir()) / "test_skills_manifest.json"
        try:
            skills_tree.save_manifest(tree, target)
            self.assertTrue(target.is_file())
            loaded = skills_tree.load_manifest(tree.catalog_hash, target)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.catalog_hash, tree.catalog_hash)
            self.assertEqual(loaded.total_skills, tree.total_skills)
            self.assertIn("flow:brainstorming", [c.name for sub in loaded.root.children["macro:flow"].children.values() for c in sub.children.values()])

            # Bad hash rejects
            self.assertIsNone(skills_tree.load_manifest("badhash", target))
        finally:
            target.unlink(missing_ok=True)

    def test_version_two_manifest_roundtrip_in_temporary_directory(self):
        # Cobre: versão/hash/árvore completos + falha se save/load perderem dados.
        self.assertEqual(skills_tree.MANIFEST_VERSION, 2)
        tree = skills_tree.build_tree_from_skills([
            {"name": "root-name", "description": "First line\nsecond ç", "category": "testing"},
        ])
        tree.dirs_sig = "offline-folders"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "manifest.json"
            skills_tree.save_manifest(tree, target)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["version"], 2)
            for expected_hash in (tree.catalog_hash, None):
                with self.subTest(expected_hash=expected_hash):
                    self.assertEqual(skills_tree.load_manifest(expected_hash, target), tree)
            self.assertIsNone(skills_tree.load_manifest("badhash", target))

    def test_missing_or_different_manifest_version_is_always_rejected(self):
        # Cobre: invalidação de manifesto antigo + falha se hash=None ignorar versão.
        tree = skills_tree.build_tree_from_skills([{"name": "root-name", "description": "desc"}])
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "manifest.json"
            skills_tree.save_manifest(tree, target)
            payload = json.loads(target.read_text(encoding="utf-8"))
            payload["version"] = 2
            target.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(skills_tree.load_manifest(None, target), tree)
            for version in ("missing", 1, 3, None, "2"):
                invalid = dict(payload)
                if version == "missing":
                    invalid.pop("version")
                else:
                    invalid["version"] = version
                target.write_text(json.dumps(invalid), encoding="utf-8")
                for expected_hash in (tree.catalog_hash, None):
                    with self.subTest(version=version, expected_hash=expected_hash):
                        self.assertIsNone(skills_tree.load_manifest(expected_hash, target))

class DirsSignature(unittest.TestCase):
    def test_changes_on_in_place_edit_and_is_stable_without_one(self):
        with tempfile.TemporaryDirectory() as d:
            md = Path(d) / "alpha" / "SKILL.md"
            md.parent.mkdir()
            md.write_text("v1", encoding="utf-8")
            tree = skills_tree.build_tree_from_skills(
                [{"name": "alpha", "description": "d", "path": str(md)}])
            before = skills_tree.dirs_signature(tree)
            self.assertEqual(skills_tree.dirs_signature(tree), before)
            st = md.stat()  # same name, same folder listing: only the mtime moves
            os.utime(md, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            self.assertNotEqual(skills_tree.dirs_signature(tree), before)


if __name__ == "__main__":
    unittest.main()
