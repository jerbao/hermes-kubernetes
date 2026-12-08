"""Hierarchical skill selection over deep taxonomies using System One Beam Search.

Implements Section 6 of REFERENCES.md based on TypeSafe Hierarchical Classification [8a]:
  - Coarse-to-fine top-down taxonomic pruning (Macro -> Subdomain -> Leaf Skill).
  - Parallel Beam Search with depth-normalized geometric mean scoring:
      path_score(e_1..e_d) = exp( 1/d * sum(ln max(p_i, eps)) )
  - Separation ratio metric between top-1 and top-2 paths.
  - blake2b catalog caching in memory (~0.15ms check).
  - Batched requests per tree level via core.client.ask.
"""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..core import client, privacy, switches

try:
    from hermes_yaml import YAMLError, safe_load
except ImportError:
    from yaml import YAMLError, safe_load

EPSILON = 1e-7
# Measured on 33 real requests (evals/SCORECARD-skills.md): with 3 skills shown, beam 3 finds the
# same skills as beam 5 for two thirds of the cost; a 0.5 cut throws away hits, 0.3 keeps them.
# Beam width = paths kept open per level (extra paths ride the same batched request);
# max_selected = skills shown to the LLM.
DEFAULT_BEAM_WIDTH = 3
DEFAULT_MAX_SELECTED = 3
DEFAULT_THRESHOLD = 0.3
# Asked with the first level, at no extra latency: without it every message, "bom dia" included,
# gets the three least-bad skills of the catalog.
NEEDS_SKILL = client.noul(
    "Does answering this need the assistant to check, look up or do something, rather than reply at once "
    "from general knowledge?",
    {"true": "It must check or do something: operate a tool, service or device; answer about the assistant's "
             "own setup, configuration, skills or errors; look up current information; review, change, debug, "
             "test or document code or systems",
     "false": "General conversation answered at once: small talk, a definition of a general concept, "
              "arithmetic, a translation, or a short text written directly"},
)
# On 33 real and 69 labelled requests small talk scored <= 0.011 and every task >= 0.023: the cut
# sits in that gap, and anything the model is unsure about still gets searched.
DEFAULT_NEED_CUT = 0.02
MAX_TREE_CACHE = 16
MANIFEST_VERSION = 2


@dataclass
class SkillNode:
    """A node in the skill taxonomy tree. May be a domain category or a leaf skill."""
    id: str
    name: str
    description: str
    children: Dict[str, SkillNode] = field(default_factory=dict)
    is_leaf: bool = False
    data: Dict[str, Any] = field(default_factory=dict)

    def add_child(self, child: SkillNode) -> SkillNode:
        self.children[child.id] = child
        return child

    def find_node(self, node_id: str) -> Optional[SkillNode]:
        if self.id == node_id:
            return self
        for child in self.children.values():
            found = child.find_node(node_id)
            if found is not None:
                return found
        return None

    def leaf_count(self) -> int:
        if self.is_leaf:
            return 1
        return sum(child.leaf_count() for child in self.children.values())

    def max_depth(self) -> int:
        if not self.children:
            return 1
        return 1 + max(child.max_depth() for child in self.children.values())


@dataclass
class SkillTree:
    root: SkillNode
    catalog_hash: str
    total_skills: int
    depth: int
    dirs_sig: str = ""  # dirs_signature: changes on add/remove/rename and on any SKILL.md edit


@dataclass
class PathCandidate:
    node: SkillNode
    probs: List[float] = field(default_factory=list)
    path_ids: List[str] = field(default_factory=list)

    @property
    def path_score(self) -> float:
        """Depth-normalized geometric mean of transition probabilities."""
        if not self.probs:
            return 1.0
        d = len(self.probs)
        log_sum = sum(math.log(max(p, EPSILON)) for p in self.probs)
        return float(math.exp(log_sum / d))


@dataclass
class SelectedSkill:
    id: str
    name: str
    description: str
    path_score: float
    path: List[str]
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TreeSelectionResult:
    selected: List[SelectedSkill]
    separation: float
    total_calls: int
    catalog_hash: str
    latency_ms: int
    cost: float
    ok: bool
    reason: str = "ok"

    def top(self) -> Optional[SelectedSkill]:
        return self.selected[0] if self.selected else None


# discover_skills reparses every SKILL.md whenever the catalog may have changed, and Hermes'
# YAML parser is pure Python on 3.14 (~10 ms per document, ~9 s for ~1000 skills). Keyed by a
# digest of the text, an entry cannot go stale.
_PARSED: Dict[Tuple[bytes, str], Dict[str, str]] = {}
_PARSED_MAX = 4096
_PARSED_LOCK = threading.Lock()


def parse_skill_markdown(text: str, fallback_name: str = "") -> Dict[str, str]:
    """Read top-level YAML fields; unusable metadata falls back to the body only."""
    key = (hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=16).digest(), fallback_name)
    with _PARSED_LOCK:
        cached = _PARSED.get(key)
    if cached is None:
        cached = _parse_skill_markdown(text, fallback_name)
        with _PARSED_LOCK:
            if len(_PARSED) >= _PARSED_MAX:
                _PARSED.pop(next(iter(_PARSED)))
            _PARSED[key] = cached
    return dict(cached)


def _parse_skill_markdown(text: str, fallback_name: str) -> Dict[str, str]:
    text = text.removeprefix("\ufeff")
    body = text
    fields: Dict[str, Any] = {}
    opening = re.match(r"\A---[ \t]*\r?\n", text)
    if opening:
        tail = text[opening.end():]
        closing = re.search(r"(?m)^---[ \t]*\r?$", tail)
        body = tail[closing.end():] if closing else ""
        if closing:
            try:
                parsed = safe_load(tail[:closing.start()])
            except (YAMLError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                fields = parsed

    name = fields.get("name", fallback_name)
    description = fields.get("description", "")
    if not isinstance(name, str) or not isinstance(description, str):
        name, description = fallback_name, ""
    if not description.strip():
        description = next((line.strip() for line in body.splitlines()
                            if line.strip() and not line.strip().startswith("#")), "")
    return {"name": name.strip() or fallback_name, "description": description.strip()}


def discover_skills(root_dir: Optional[Path] = None, include_plugins: bool = True) -> List[Dict[str, Any]]:
    """Scan root_dir (default <hermes_home>/skills) and active plugins for SKILL.md files."""
    home = switches.home()
    root = Path(root_dir or (home / "skills"))
    found: List[Dict[str, Any]] = []
    seen_names = set()

    if root.is_dir():
        try:
            entries = sorted(root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            direct_md = entry / "SKILL.md"
            if direct_md.is_file():
                try:
                    data = parse_skill_markdown(direct_md.read_text(encoding="utf-8", errors="replace"), entry.name)
                    name = data["name"]
                    if name not in seen_names:
                        seen_names.add(name)
                        found.append({"name": name, "description": data["description"], "path": str(direct_md)})
                except OSError:
                    continue
            else:
                try:
                    sub_entries = sorted(entry.iterdir())
                except OSError:
                    sub_entries = []
                for sub in sub_entries:
                    sub_md = sub / "SKILL.md"
                    if sub.is_dir() and sub_md.is_file():
                        try:
                            data = parse_skill_markdown(sub_md.read_text(encoding="utf-8", errors="replace"), sub.name)
                            name = data["name"]
                            if name not in seen_names:
                                seen_names.add(name)
                                found.append({"name": name, "category": entry.name,
                                              "description": data["description"], "path": str(sub_md)})
                        except OSError:
                            continue

    if include_plugins and root_dir is None:
        plugins_dir = home / "plugins"
        if plugins_dir.is_dir():
            try:
                p_entries = sorted(plugins_dir.iterdir())
            except OSError:
                p_entries = []
            for p_dir in p_entries:
                p_skills = p_dir / "skills"
                if p_dir.is_dir() and p_skills.is_dir():
                    try:
                        s_subs = sorted(p_skills.iterdir())
                    except OSError:
                        s_subs = []
                    for s_sub in s_subs:
                        s_md = s_sub / "SKILL.md"
                        if s_sub.is_dir() and s_md.is_file():
                            try:
                                data = parse_skill_markdown(s_md.read_text(encoding="utf-8", errors="replace"), s_sub.name)
                                raw_name = data["name"]
                                qual_name = f"{p_dir.name}:{raw_name}" if not raw_name.startswith(f"{p_dir.name}:") else raw_name
                                if qual_name not in seen_names:
                                    seen_names.add(qual_name)
                                    found.append({"name": qual_name, "category": p_dir.name,
                                                  "description": data["description"], "path": str(s_md)})
                            except OSError:
                                continue
    return [skill for skill in found if not _ACCEPTANCE_FIXTURE.search(skill["name"])]


# Hermes' own acceptance tests leave skills named <name>-acceptance-<uuid hex>; they match every
# request about Hermes and crowd out real skills.
_ACCEPTANCE_FIXTURE = re.compile(r"-acceptance-[0-9a-f]{32}$")


# ── Catalog hashing and tree cache ──────────────────────────────────────────

_TREE_CACHE: Dict[str, SkillTree] = {}
_TREE_CACHE_LOCK = threading.Lock()


def compute_catalog_hash(skills: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic blake2b digest (16 bytes hex) over ordered skill entries."""
    ordered = sorted(skills, key=lambda s: str(s.get("name", "")))
    parts = []
    for s in ordered:
        name = str(s.get("name", "")).strip()
        cat = str(s.get("category", "")).strip()
        desc = str(s.get("description", "")).strip()
        parts.append(f"{name}\0{cat}\0{desc}")
    raw = "\0".join(parts).encode("utf-8")
    return hashlib.blake2b(raw, digest_size=16).hexdigest()


def clear_tree_cache() -> None:
    with _TREE_CACHE_LOCK:
        _TREE_CACHE.clear()


# ── Taxonomic grouping and tree building ─────────────────────────────────────

_MACRO_DESCRIPTIONS: Dict[str, str] = {
    "software-development": "Writing, debugging, reviewing, refactoring, planning, and testing code, architecture, and Git workflows.",
    "security": "Cybersecurity, threat detection, penetration testing, vulnerability scanning, incident response, digital forensics, hardening, and malware analysis.",
    "devops": "Docker, containers, Kubernetes, CI/CD pipelines, shell debugging, server administration, deployment, and infrastructure operations.",
    "autonomous-ai-agents": "Orchestrating AI agents, subagents, multi-agent delegation, Hermes Agent management, plugins, bots, and CLI agents.",
    "productivity": "Documents, markdown, Office files, spreadsheets, note taking, presentations, calendars, email, and task organization.",
    "research": "Academic paper discovery, literature review, web scraping, data extraction, competitor intelligence, and citations.",
    "mlops": "Machine learning operations, model evaluation, fine-tuning, training, LLM serving, and embeddings.",
    "social-media": "Interacting with social platforms, Twitter/X, and social media posting or monitoring.",
    "smart-home": "Controlling smart home devices, IoT, lights, sensors, and home automation.",
    "media": "Audio, video, image generation, transcription, spectrograms, and creative media processing.",
    "creative": "ASCII art, diagrams, infographics, visual design, sketching, and creative ideation.",
    "general": "General-purpose tools, system utilities, and miscellaneous helper skills.",
}

_SUBDOMAIN_DESCRIPTIONS: Dict[Tuple[str, str], str] = {
    ("software-development", "general"): "General software engineering, languages, frameworks, APIs, databases, and debugging.",
    ("security", "offensive-operations"): "Exploitation, privilege escalation, credential abuse, AD attacks, C2, and lateral movement.",
    ("security", "forensics-analysis"): "Memory forensics, malware reverse engineering, packet capture, disk images, and artifact extraction.",
    ("security", "detection-hunting"): "Threat hunting, detecting C2 beaconing, intrusion detection, SIEM rules, and log monitoring.",
    ("security", "defense-hardening"): "Zero trust, encryption, IAM boundaries, container/OS hardening, firewalls, and security policies.",
    ("security", "testing-assessments"): "API security testing, web app penetration testing, mobile/wireless auditing, and red teaming.",
    ("security", "auditing-compliance"): "CIS benchmarks, RBAC audits, cloud compliance, code security, and SBOM verification.",
    ("security", "security-engineering"): "Building threat intelligence pipelines, MISP integration, SIEM rules, SOAR, and automation.",
    ("security", "incident-response"): "Active breach containment, ransomware triage, malware eradication, and forensics playbooks.",
    ("autonomous-ai-agents", "agent-management"): "Hermes Agent configuration, multi-agent delegation, profile management, and subagent coordination.",
    ("autonomous-ai-agents", "general"): "Autonomous AI agent operations, tools, and integration.",
}

_PREFIX_SUBDOMAINS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("abusing-", "attacking-", "bypassing-", "coercing-", "exploiting-", "escaping-",
      "moving-", "operating-", "relaying-", "post-exploiting-", "red-teaming-",
      "orchestrating-", "enumerating-"), "offensive-operations"),
    (("analyzing-", "evaluating-", "extracting-", "parsing-", "profiling-", "reverse-",
      "acquiring-", "deobfuscating-", "generating-forensic-"), "forensics-analysis"),
    (("detecting-", "hunting-", "monitoring-", "tracking-", "correlating-", "fleet-"), "detection-hunting"),
    (("implementing-", "configuring-", "deploying-", "securing-", "hardening-",
      "defending-"), "defense-hardening"),
    (("performing-", "executing-", "conducting-", "testing-", "emulating-", "assessing-",
      "continuous-", "intercepting-"), "testing-assessments"),
    (("auditing-", "achieving-", "benchmarking-", "validating-", "verifying-",
      "prioritizing-", "scanning-"), "auditing-compliance"),
    (("building-", "automating-", "managing-", "modeling-", "operationalizing-",
      "processing-", "mapping-", "migrating-", "generating-", "integrating-",
      "collecting-", "designing-"), "security-engineering"),
    (("containing-", "eradicating-", "recovering-", "remediating-", "triaging-",
      "investigating-"), "incident-response"),
)


def _infer_macro_and_subdomain(name: str, category: Optional[str]) -> Tuple[str, str]:
    """Classify a skill into (macro_domain, subdomain)."""
    name_clean = name.strip().lower()
    if category:
        cat_clean = category.strip().lower()
        if "/" in cat_clean:
            parts = [p.strip() for p in cat_clean.split("/", 1)]
            return parts[0], parts[1]
        return cat_clean, "general"

    # Flat name inspection for security skills
    for prefixes, sub in _PREFIX_SUBDOMAINS:
        if any(name_clean.startswith(p) for p in prefixes):
            return "security", sub

    return "general", "tools"


def build_tree_from_skills(
    skills: Sequence[Mapping[str, Any]],
    catalog_hash: Optional[str] = None,
) -> SkillTree:
    """Compile a 3-level taxonomy tree (Root -> Macro Domain -> Subdomain -> Leaf Skill)."""
    h = catalog_hash or compute_catalog_hash(skills)
    root = SkillNode(id="root", name="Catalog Root", description="Universal skill root catalog")

    macro_nodes: Dict[str, SkillNode] = {}
    sub_nodes: Dict[Tuple[str, str], SkillNode] = {}

    for item in skills:
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        desc = str(item.get("description", "")).strip()
        cat = item.get("category")
        macro, sub = _infer_macro_and_subdomain(name, cat)

        if macro not in macro_nodes:
            macro_title = macro.replace("-", " ").title()
            macro_desc = _MACRO_DESCRIPTIONS.get(macro, f"Skills for {macro_title.lower()} workflows and tasks")
            macro_nodes[macro] = root.add_child(
                SkillNode(id=f"macro:{macro}", name=macro_title, description=macro_desc)
            )
        macro_node = macro_nodes[macro]

        sub_key = (macro, sub)
        if sub_key not in sub_nodes:
            sub_title = sub.replace("-", " ").title()
            sub_desc = _SUBDOMAIN_DESCRIPTIONS.get(sub_key, f"{sub_title} tools and operations within {macro_title.lower()}")
            sub_nodes[sub_key] = macro_node.add_child(
                SkillNode(id=f"sub:{macro}/{sub}", name=f"{sub_title} ({macro_title})", description=sub_desc)
            )
        sub_node = sub_nodes[sub_key]

        leaf_id = f"skill:{name}"
        sub_node.add_child(
            SkillNode(id=leaf_id, name=name, description=desc or name,
                      is_leaf=True, data=dict(item))
        )

    tree = SkillTree(
        root=root,
        catalog_hash=h,
        total_skills=root.leaf_count(),
        depth=root.max_depth(),
    )
    return tree


def dirs_signature(tree: SkillTree) -> str:
    """blake2b over the visible entries of every folder that holds a skill, the plugins folder,
    and the mtime of every SKILL.md in the tree.

    Listings catch an added, removed or renamed skill; the SKILL.md mtimes catch an edit made in
    place, by the agent or by hand. Folder mtimes are not enough: Hermes rewrites
    skills/.usage.json by rename on every skill_view, which moves the folder's mtime without
    changing any skill. Only stats, no file is opened (167 skills: 0.5 ms on the terminal's btrfs).
    """
    folders = {str(Path(n.data["path"]).parent.parent) for n in _leaves(tree.root) if n.data.get("path")}
    home = switches.home()
    folders |= {str(home / "skills"), str(home / "plugins")}
    parts = []
    for folder in sorted(folders):
        try:
            with os.scandir(folder) as entries:
                names = sorted(entry.name for entry in entries if not entry.name.startswith("."))
            parts.append(folder + "\0" + "\0".join(names))
        except OSError:
            parts.append(f"{folder}\0-")
    for leaf in sorted(n.data["path"] for n in _leaves(tree.root) if n.data.get("path")):
        try:
            parts.append(f"{leaf}\0{os.stat(leaf).st_mtime_ns}")
        except OSError:
            parts.append(f"{leaf}\0-")
    return hashlib.blake2b("\0".join(parts).encode("utf-8"), digest_size=16).hexdigest()


def _leaves(node: SkillNode):
    if node.is_leaf:
        yield node
    for child in node.children.values():
        yield from _leaves(child)


def _manifest_path() -> Path:
    # per profile: each profile has its own skills, and a shared file would be rebuilt by each in turn
    return switches.state_dir(False) / "skills_manifest.json"


def _node_to_dict(node: SkillNode) -> Dict[str, Any]:
    return {
        "id": node.id,
        "name": node.name,
        "description": node.description,
        "is_leaf": node.is_leaf,
        "data": node.data,
        "children": {cid: _node_to_dict(child) for cid, child in node.children.items()},
    }


def _dict_to_node(d: Dict[str, Any]) -> SkillNode:
    node = SkillNode(
        id=d["id"],
        name=d["name"],
        description=d["description"],
        is_leaf=d.get("is_leaf", False),
        data=d.get("data", {}),
    )
    for cid, cd in d.get("children", {}).items():
        node.children[cid] = _dict_to_node(cd)
    return node


def save_manifest(tree: SkillTree, target_path: Optional[Path] = None) -> None:
    """Save serialized tree and hash to disk for instant cold startup."""
    import json
    path = target_path or _manifest_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": MANIFEST_VERSION,
            "catalog_hash": tree.catalog_hash,
            "total_skills": tree.total_skills,
            "depth": tree.depth,
            "dirs_sig": tree.dirs_sig,
            "root": _node_to_dict(tree.root),
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def load_manifest(expected_hash: Optional[str], target_path: Optional[Path] = None) -> Optional[SkillTree]:
    """Load serialized tree from disk if expected_hash matches."""
    import json
    path = target_path or _manifest_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != MANIFEST_VERSION):
            return None
        # expected_hash=None accepts stale content, never an obsolete parser version.
        if expected_hash is not None and data.get("catalog_hash") != expected_hash:
            return None
        expected_hash = data.get("catalog_hash", "")
        root = _dict_to_node(data["root"])
        return SkillTree(
            root=root,
            catalog_hash=expected_hash,
            total_skills=data.get("total_skills", root.leaf_count()),
            depth=data.get("depth", root.max_depth()),
            dirs_sig=data.get("dirs_sig", ""),
        )
    except (OSError, ValueError, KeyError):
        return None


def get_or_build_tree(skills: Sequence[Mapping[str, Any]], persist: bool = True) -> SkillTree:
    """Retrieve cached tree by blake2b hash (RAM first, disk manifest second, or build)."""
    h = compute_catalog_hash(skills)
    with _TREE_CACHE_LOCK:
        cached = _TREE_CACHE.get(h)
        if cached is not None:
            return cached

    # Check disk manifest
    disk_tree = load_manifest(h)
    if disk_tree is not None:
        with _TREE_CACHE_LOCK:
            _TREE_CACHE[h] = disk_tree
        return disk_tree

    tree = build_tree_from_skills(skills, catalog_hash=h)
    if persist:
        save_manifest(tree)
    with _TREE_CACHE_LOCK:
        if len(_TREE_CACHE) >= MAX_TREE_CACHE:
            _TREE_CACHE.pop(next(iter(_TREE_CACHE)))
        _TREE_CACHE[h] = tree
    return tree


# ── Hierarchical Beam Search Traversal ───────────────────────────────────────

def _format_choice_criteria(children: Mapping[str, SkillNode]) -> Dict[str, str]:
    """Format child options for client.choice; ensures at least 2 entries."""
    criteria: Dict[str, str] = {}
    for cid, node in children.items():
        desc = node.description.strip() or node.name
        # Keep criteria concise for System One state budget
        criteria[cid] = desc[:200]
    return criteria


def traverse_beam_search(
    tree: SkillTree,
    request: str,
    *,
    beam_width: int = DEFAULT_BEAM_WIDTH,
    threshold: float = DEFAULT_THRESHOLD,
    max_selected: int = DEFAULT_MAX_SELECTED,
    need_cut: Optional[float] = DEFAULT_NEED_CUT,
    ask: Callable[..., Dict[str, Any]] = client.ask,
    timeout: float = 4.0,
    **ask_kwargs: Any,
) -> TreeSelectionResult:
    """Parallel Beam Search over the taxonomy tree.

    Sends one batched client.ask request per level for all active branches in the beam.
    Returns depth-normalized geometric scores and the separation ratio. When the first level
    says the request needs no skill (``NEEDS_SKILL`` below ``need_cut``), selects nothing,
    with reason ``no_skill``; ``need_cut=None`` always searches.
    """
    if not request or not request.strip():
        return TreeSelectionResult([], 1.0, 0, tree.catalog_hash, 0, 0.0, False, "empty")
    if privacy.is_sensitive(request):
        return TreeSelectionResult([], 1.0, 0, tree.catalog_hash, 0, 0.0, False, "sensitive")

    safe_state = privacy.redact(request, limit=2500)
    beam: List[PathCandidate] = [PathCandidate(node=tree.root, probs=[], path_ids=[tree.root.id])]

    total_calls = 0
    total_cost = 0.0
    start_time = time.monotonic()

    # Continue expanding until every path in the beam is a leaf or dead-end
    while True:
        expandable = [c for c in beam if not c.node.is_leaf and c.node.children]
        if not expandable:
            break

        # Prepare one batched client.ask request for all active nodes needing choice
        questions: Dict[str, Dict[str, Any]] = {}
        deterministic_nodes: Dict[str, SkillNode] = {}

        for i, cand in enumerate(expandable):
            q_name = f"branch_{i}"
            num_children = len(cand.node.children)
            if num_children == 1:
                # Single child inherits p=1.0 deterministically without calling the model
                deterministic_nodes[q_name] = next(iter(cand.node.children.values()))
            elif num_children >= 2:
                criteria = _format_choice_criteria(cand.node.children)
                prompt = (f"Which category or skill under '{cand.node.name}' best applies to this request? "
                          f"Pick the single most specific match.")
                questions[q_name] = client.choice(prompt, criteria)

        first = total_calls == 0
        if first and questions and need_cut is not None:
            questions["needs_skill"] = NEEDS_SKILL
        answers: Dict[str, Any] = {}
        if questions:
            total_calls += 1
            try:
                reply = ask(safe_state, questions, timeout=timeout, **ask_kwargs)
            except client.DecisionError as err:
                return TreeSelectionResult(
                    selected=[], separation=1.0, total_calls=total_calls,
                    catalog_hash=tree.catalog_hash,
                    latency_ms=int((time.monotonic() - start_time) * 1000),
                    cost=total_cost, ok=False, reason=err.code,
                )
            answers = reply.get("answers", {})
            call_cost = (reply.get("usage") or {}).get("cost")
            if isinstance(call_cost, (int, float)) and not isinstance(call_cost, bool) and call_cost > 0:
                total_cost += float(call_cost)
            need = (answers.get("needs_skill") or {}).get("noul")
            if first and need_cut is not None and isinstance(need, (int, float)) and need < need_cut:
                return TreeSelectionResult(
                    selected=[], separation=1.0, total_calls=total_calls, catalog_hash=tree.catalog_hash,
                    latency_ms=int((time.monotonic() - start_time) * 1000), cost=total_cost, ok=True,
                    reason="no_skill",
                )

        # Generate candidate successor paths for the beam
        next_candidates: List[PathCandidate] = []

        # Preserve leaves already finalized in previous levels
        for cand in beam:
            if cand.node.is_leaf or not cand.node.children:
                next_candidates.append(cand)

        for i, cand in enumerate(expandable):
            q_name = f"branch_{i}"
            if q_name in deterministic_nodes:
                only_child = deterministic_nodes[q_name]
                next_candidates.append(PathCandidate(
                    node=only_child,
                    probs=cand.probs + [1.0],
                    path_ids=cand.path_ids + [only_child.id],
                ))
            elif q_name in answers:
                ans = answers[q_name]
                probs_map = ans.get("probabilities", {})
                for child_id, child_node in cand.node.children.items():
                    p = float(probs_map.get(child_id, 0.0))
                    next_candidates.append(PathCandidate(
                        node=child_node,
                        probs=cand.probs + [p],
                        path_ids=cand.path_ids + [child_id],
                    ))

        # Sort all successors globally by path_score descending and prune to beam_width
        next_candidates.sort(key=lambda c: (-c.path_score, c.node.id))
        beam = next_candidates[: max(1, beam_width)]

    # Collect leaf skills
    leaves = [c for c in beam if c.node.is_leaf]
    leaves.sort(key=lambda c: (-c.path_score, c.node.id))

    # Calculate separation ratio
    if len(leaves) >= 2:
        top_score = leaves[0].path_score
        second_score = leaves[1].path_score
        separation = round(top_score / max(second_score, EPSILON), 3)
    elif len(leaves) == 1:
        separation = float("inf")
    else:
        separation = 1.0

    # Filter leaves by threshold
    selected: List[SelectedSkill] = []
    for cand in leaves:
        score_val = round(cand.path_score, 3)
        if score_val >= threshold:
            selected.append(SelectedSkill(
                id=cand.node.id.removeprefix("skill:"),
                name=cand.node.name,
                description=cand.node.description,
                path_score=score_val,
                path=cand.path_ids,
                data=cand.node.data,
            ))

    elapsed_ms = int((time.monotonic() - start_time) * 1000)
    return TreeSelectionResult(
        selected=selected[: max(0, max_selected)],
        separation=separation,
        total_calls=total_calls,
        catalog_hash=tree.catalog_hash,
        latency_ms=elapsed_ms,
        cost=total_cost,
        ok=True,
        reason="ok",
    )
