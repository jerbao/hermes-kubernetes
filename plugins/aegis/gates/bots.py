"""Rank the specialist bots for one request, and recommend; never require.

The bots are Hermes profiles. Each has a one-line job and a yes/no question that says when
it applies. One System One call scores every question against the request. Nothing here
blocks anything: a recommendation is advice, and ``Pick.p`` is the probability behind it.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ..core import client, privacy, switches
from ..fundamentum.config import setting

# Each question names a role's job and excludes look-alikes that otherwise score high: a sales
# team's "performance", a fix in the user's own repo framed as research. Profiles are tied to a
# role by AEGIS_BOTS ("role=profile,..."); a profile with no role is described by its SOUL.
ROLE_SPECS: Dict[str, Dict[str, str]] = {
    "reviewer": {
        "does": "code review: traces what a change reaches beyond the diff, returns facts",
        "when": "Does the request ask to review code, a diff, a pull request or a merge request, or to check a "
                "finished change before it is merged?",
    },
    "tester": {
        "does": "writes or fixes automated tests in the repo's framework and runs them",
        "when": "Does the request ask to write, change or fix automated software tests (unit, integration "
                "or end-to-end)?",
    },
    "tester-background": {
        "does": "writes extra tests in the background, for coverage or regression nobody waits for",
        "when": "Does the request ask for extra automated tests (more coverage, a regression test) that the "
                "current work does not wait for and that can run in the background?",
    },
    "research": {
        "does": "multi-source research with cited primary sources",
        "when": "Does the request ask to look things up on the web (current versions, release notes, prices, "
                "news, public documentation or articles) and report back with cited sources, rather than to "
                "act on the user's own code, systems or data?",
    },
    "acceptance": {
        "does": "acceptance-tests a change in its real environment (shadow, baseline, off-target cases) before it goes live",
        "when": "Does the request ask to validate, accept or roll out a change (plugin, hook, config, service, "
                "manifest) in a real or staging environment, checking that it does not break what it should "
                "not touch, rather than to write unit tests or review a diff?",
    },
    "security": {
        "does": "defensive security: audits dependency changes (CVEs, typosquats, drift) and security questions",
        "when": "Does the request add, upgrade, downgrade, replace, remove or audit a software package "
                "dependency of a project, or ask a defensive security question about the user's systems?",
    },
    "reverse-engineering": {
        "does": "reverse engineering: binaries, decompilation, undocumented protocols",
        "when": "Does the request ask to reverse engineer a compiled binary, decompile or disassemble code, or "
                "decode an undocumented network protocol or file format, rather than to read, write or "
                "review source code or documents the user already has?",
    },
    "performance": {
        "does": "finds where code spends time, memory or network calls, with executable evidence",
        "when": "Does the request ask why software, a service or a build is slow or uses too much CPU, "
                "memory or network, or ask to measure or optimise that?",
    },
}


def roles() -> Dict[str, str]:
    """role -> profile, from AEGIS_BOTS; unknown roles and malformed entries are dropped."""
    out: Dict[str, str] = {}
    for item in (setting("AEGIS_BOTS", "") or "").split(","):
        role, _, profile = item.partition("=")
        if role.strip() in ROLE_SPECS and profile.strip():
            out[role.strip()] = profile.strip()
    return out


def bot_for(role: str) -> Optional[str]:
    return roles().get(role)


def default_specs() -> Dict[str, Dict[str, str]]:
    """The configured roles' specs keyed by profile name."""
    return {profile: dict(ROLE_SPECS[role]) for role, profile in roles().items()}


def mesh_members() -> Optional[List[str]]:
    """agent-mesh's members; None when it is not configured (then nothing is filtered)."""
    try:
        value = _members_from_config()
    except ImportError as error:  # no ruamel: the filter is off, say so once instead of failing silently
        if not _CONFIG_CACHE.get("import_logged"):
            _CONFIG_CACHE["import_logged"] = True
            from . import audit
            audit.write("bots-skip", {"why": "mesh_members_unreadable", "error": str(error)[:200]})
        return None
    except Exception:          # a broken config reads as no filter, never as a crash in a hook
        return None
    return [str(v) for v in value] if isinstance(value, (list, tuple)) and value else None


_CONFIG_CACHE: Dict[str, Any] = {}


def _members_from_config() -> Any:
    """``plugins.entries.agent-mesh.settings.members`` of this profile's config.yaml, reread on mtime change."""
    from ruamel.yaml import YAML  # shipped with Hermes
    path = switches.home() / "config.yaml"
    stamp = path.stat().st_mtime
    if _CONFIG_CACHE.get("stamp") != (str(path), stamp):
        data = YAML(typ="safe").load(path.read_text(encoding="utf-8")) or {}
        entry = ((data.get("plugins") or {}).get("entries") or {}).get("agent-mesh") or {}
        _CONFIG_CACHE.update(stamp=(str(path), stamp), members=(entry.get("settings") or {}).get("members"))
    return _CONFIG_CACHE["members"]


def _profiles_root() -> Path:
    return switches.home() / "profiles"


def _inside_a_bot_profile() -> bool:
    """The Hermes home is ``<root>/profiles/<name>``: the process runs a named profile, i.e. a bot."""
    return switches.home().resolve().parent.name == "profiles"


def discover_profiles(profiles_dir: Optional[Path] = None) -> List[str]:
    """List directory names under profiles/ excluding 'default' and dotfiles."""
    root = profiles_dir or _profiles_root()
    if not root.is_dir():
        return []
    try:
        return sorted(p.name for p in root.iterdir()
                      if p.is_dir() and not p.name.startswith(".") and p.name != "default")
    except OSError:
        return []


def _parse_profile_desc(profile_dir: Path) -> str:
    """Read description from profile.yaml or first heading of SOUL.md."""
    yaml_file = profile_dir / "profile.yaml"
    if yaml_file.is_file():
        try:
            for line in yaml_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("description:"):
                    desc = line.split(":", 1)[1].strip().strip('"\'')
                    if desc:
                        return desc
        except OSError:
            pass
    soul_file = profile_dir / "SOUL.md"
    if soul_file.is_file():
        try:
            for line in soul_file.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if line.startswith("#"):
                    return line.lstrip("# ").strip()
        except OSError:
            pass
    return ""


def get_active_bots(profiles_dir: Optional[Path] = None,
                    specs_override: Optional[Mapping[str, Mapping[str, str]]] = None,
                    members: Optional[Sequence[str]] = None) -> Dict[str, Dict[str, str]]:
    """Return dictionary of active bot specs matching profiles existing on disk.

    Uses curated question specs when available; falls back to SOUL/profile.yaml for new profiles.
    Falls back to the configured roles' specs if no profiles directory exists.
    ``members`` (agent-mesh's allowlist) keeps only bots agent_spawn accepts: recommending a profile
    the mesh refuses sends the model to a dead end.
    """
    if members is None:
        members = mesh_members()
    keep = (lambda name: name in members) if members else (lambda name: True)
    if specs_override is not None:
        return {k: dict(v) for k, v in specs_override.items() if keep(k)}
    root = profiles_dir or _profiles_root()
    installed = discover_profiles(root)
    if not installed:
        if profiles_dir is None and specs_override is None and not members and _inside_a_bot_profile():
            # A bot's own HERMES_HOME has neither profiles/ nor the mesh: it cannot start bots (agent_spawn
            # belongs to the main assistant), so recommending one is noise.
            return {}
        return {k: v for k, v in default_specs().items() if keep(k)}

    curated = default_specs()
    active: Dict[str, Dict[str, str]] = {}
    for name in installed:
        if not keep(name):
            continue
        if name in curated:
            active[name] = curated[name]
        else:
            # Dynamic profile found on disk
            desc = _parse_profile_desc(root / name)
            does_text = desc if desc else f"specialist bot for {name} workflows"
            active[name] = {
                "does": does_text,
                "when": f"Does the request specifically require or benefit from the '{name}' specialist profile?",
            }
    return active


MAX_TEXT = 2500
# 0.5 -> 0.7: on 18 live requests nothing expected was lost up to 0.8, and 0.7 drops the one
# vague-request false positive (a bare "improve this" scored 0.53 for performance).
DEFAULT_THRESHOLD = 0.7

REVIEW_DEPTH_LEVELS = [
    "trivial: typo, comment, or single-line isolated edit with no behavioral risk",
    "bounded: bugfix or feature scoped inside a single function or file",
    "cross-module: architectural, interface, API contract, or multi-file change",
    "security-sensitive: auth, cryptography, permissions, payment, or infra mutation",
]


@dataclass
class Pick:
    bot: str
    p: float
    does: str


@dataclass
class Ranking:
    picks: List[Pick]          # every bot, best first
    ok: bool                   # False when System One did not answer (picks are then empty)
    reason: str = "ok"
    latency_ms: Optional[int] = None
    cost: float = 0.0          # usd, when the provider reported it
    review_depth: Optional[str] = None   # low | medium | high
    review_score: Optional[float] = None # numeric 0..3

    def recommended(self, threshold: float = DEFAULT_THRESHOLD) -> List[Pick]:
        return [p for p in self.picks if p.p >= threshold]


def _questions(bots: Mapping[str, Mapping[str, str]], include_depth: bool = True) -> Dict[str, Dict[str, Any]]:
    qs = {name: client.noul(spec["when"]) for name, spec in bots.items()}
    if include_depth:
        qs["review_depth"] = client.score(
            "How complex, architecturally broad, or risk-critical is the requested code change?",
            REVIEW_DEPTH_LEVELS,
        )
    return qs


def rank(
    request: str,
    bots: Optional[Mapping[str, Mapping[str, str]]] = None,
    *,
    ask: Callable[..., Dict[str, Any]] = client.ask,
    profiles_dir: Optional[Path] = None,
    **ask_kwargs: Any,
) -> Ranking:
    """Score each bot against ``request``. Fails open: no answer means no recommendation."""
    if not request or not request.strip():
        return Ranking([], False, "empty")
    if privacy.is_sensitive(request):
        return Ranking([], False, "sensitive")
    active_bots = bots if bots is not None else get_active_bots(profiles_dir)
    if not active_bots:
        return Ranking([], False, "no_bots")
    try:
        out = ask(privacy.redact(request, limit=MAX_TEXT), _questions(active_bots), **ask_kwargs)
    except client.DecisionError as error:
        return Ranking([], False, error.code)
    picks = [Pick(name, out["answers"][name]["noul"], active_bots[name]["does"]) for name in active_bots if name in out.get("answers", {})]
    picks.sort(key=lambda p: (-p.p, p.bot))
    cost = (out.get("usage") or {}).get("cost")
    depth_ans = out.get("answers", {}).get("review_depth")
    r_depth, r_score = None, None
    if isinstance(depth_ans, dict) and "score" in depth_ans:
        r_score = float(depth_ans["score"])
        r_depth = "low" if r_score < 1.5 else ("medium" if r_score < 2.5 else "high")
    return Ranking(picks, True, "ok", out.get("latency_ms"),
                   float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 else 0.0,
                   review_depth=r_depth, review_score=r_score)


def advice(ranking: Ranking, threshold: float = DEFAULT_THRESHOLD) -> Optional[str]:
    """The block to put in front of the model, or None when nothing clears the bar."""
    chosen = ranking.recommended(threshold)
    if not ranking.ok or not chosen:
        return None
    lines = [f"- {p.bot} ({p.p:.2f}): {p.does}" for p in chosen]
    chosen_names = {p.bot for p in chosen}
    if chosen_names & {bot_for("reviewer"), bot_for("tester")} and ranking.review_depth:
        lines.append(f"  (suggested review depth: {ranking.review_depth})")
    return ("Aegis - bots that may help with this request (a recommendation, not a requirement; "
            "ignore it if it does not apply):\n" + "\n".join(lines))
