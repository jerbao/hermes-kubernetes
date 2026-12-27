from __future__ import annotations

import ast
import base64
import fnmatch
import functools
import json
import posixpath
import re
import shlex
from collections import Counter
from typing import Any

try:
    from . import project
    from .fundamentum import shell
except ImportError:
    import project
    from fundamentum import shell

INFRA = "regula: could not evaluate the gate"


def signers() -> tuple[str, str]:
    """Commit status contexts the reviewer and the acceptance tester write on the head commit."""
    return (
        project.setting("REGULA_REVIEW_STATUS", "regula/review"),
        project.setting("REGULA_ACCEPTANCE_STATUS", "regula/acceptance"),
    )


def _signed_rx(prefix: str = "") -> re.Pattern[str]:
    return re.compile(prefix + "(?:" + "|".join(map(re.escape, signers())) + r")(?![\w/-])")


def sign_message() -> str:
    review, acceptance = signers()
    return f"regula: only the reviewer and the acceptance tester sign {review} and {acceptance}; ask them for the verdict"


MARK = re.compile(r"(?:#|//|/\*)\s?shortcut:\s*(.*)")
BARE = re.compile(r"^\[t_[0-9a-f]{8}\]\s*(?:\*/)?\s*$")
# Wording that announces a pending item, in the Hermes UI locales; a PR body or a reply with it
# must come with a ledger line. Phrases, not single words, so ordinary descriptions do not match.
_BODY_TERMS = {
    "en": [
        r"known (?:limit\w*|issues?)",
        r"follow[- ]ups?",
        r"out of scope",
        r"deferred to (?:later|a later \w+|a follow[- ]?up)",
        r"left for later",
    ],
    "pt": [
        r"pend[êe]ncias?",
        r"ainda pendente",
        r"fica(?:m|r)? para depois",
        r"limita[çc][õo]es conhecidas",
        r"problemas conhecidos",
        r"fora do escopo",
    ],
    "es": [
        r"limitaciones conocidas",
        r"problemas conocidos",
        r"fuera de(?:l)? (?:alcance|ámbito)",
        r"queda(?:n)? pendientes?",
        r"tareas pendientes",
        r"para más adelante",
    ],
    "fr": [
        r"limitations connues",
        r"probl[èe]mes connus",
        r"hors (?:p[ée]rim[èe]tre|du champ)",
        r"reste [àa] faire",
        r"en suspens",
    ],
    "de": [
        r"bekannte (?:einschr[äa]nkungen|probleme)",
        r"au(?:ß|ss)erhalb des umfangs",
        r"offene punkte",
        r"noch offen",
    ],
    "it": [
        r"limitazioni note",
        r"problemi noti",
        r"fuori (?:ambito|perimetro)",
        r"ancora in sospeso",
        r"da fare in seguito",
    ],
    "ru": [
        r"известные (?:ограничения|проблемы)",
        r"вне рамок",
        r"осталось сделать",
        r"отложено на потом",
    ],
    "uk": [
        r"відомі (?:обмеження|проблеми)",
        r"поза межами",
        r"залишилося зробити",
        r"відкладено на потім",
    ],
    "tr": [
        r"bilinen (?:sınırlamalar|kısıtlamalar|sorunlar)",
        r"kapsam dışı",
        r"sonraya bırakıldı",
        r"kalan işler",
    ],
    "hu": [
        r"ismert (?:korlátozások|korlátok|hibák|problémák)",
        r"hatókörön kívül",
        r"későbbre halasztva",
    ],
    "af": [r"bekende (?:beperkings|probleme)", r"buite (?:die )?omvang", r"nog hangende"],
    "ga": [r"teorainneacha aitheanta", r"fadhbanna aitheanta", r"lasmuigh den raon"],
    # Arabic attaches the article and some prepositions to the word, so \b alone misses "القيود" or "بخطر"
    "ar": [
        r"(?:ال)?قيود (?:ال)?معروفة",
        r"(?:ال)?مشكلات (?:ال)?معروفة",
        r"(?:ال)?مشاكل (?:ال)?معروفة",
        r"خارج النطاق",
        r"مؤجل(?:ة)? لاحق(?:ا|اً)",
        r"أعمال متبقية",
    ],
}
# CJK has no word boundaries, so these match as plain substrings
_BODY_CJK = {
    "ja": ["既知の制限", "既知の問題", "対象外", "未対応", "今後の課題", "保留中"],
    "ko": ["알려진 제한", "알려진 문제", "범위 밖", "범위 외", "미해결", "추후 작업", "보류 중"],
    "zh": ["已知限制", "已知问题", "不在范围内", "超出范围", "待办事项", "遗留问题", "后续工作"],
    "zh-hant": [
        "已知限制",
        "已知問題",
        "不在範圍內",
        "超出範圍",
        "待辦事項",
        "遺留問題",
        "後續工作",
    ],
}
_REPLY_TERMS = {
    "en": [r"not (?:yet )?verified", r"unverified", r"caveats?", r"risks?"],
    "pt": [
        r"fica(?:m|r)? para",
        r"ficou para",
        r"n[ãa]o[- ]verificad[oa]s?",
        r"riscos?",
        r"ressalvas?",
    ],
    "es": [r"no verificad[oa]s?", r"riesgos?", r"salvedad(?:es)?"],
    "fr": [r"non v[ée]rifi[ée]e?s?", r"risques?", r"r[ée]serves?"],
    "de": [r"nicht (?:gepr[üu]ft|verifiziert)", r"unverifiziert", r"risik(?:o|en)", r"vorbehalte?"],
    "it": [r"non verificat[oaie]", r"rischi(?:o)?", r"riserve?"],
    "ru": [r"не проверено", r"не проверен[аоы]?", r"риск(?:и|а|ов)?", r"оговорк[аи]"],
    "uk": [r"не перевірено", r"ризик(?:и|у|ів)?", r"застереження"],
    "tr": [r"doğrulanmadı", r"doğrulanmamış", r"risk(?:ler)?i?", r"çekince"],
    "hu": [r"nem ellenőrzött", r"ellenőrizetlen", r"kockázat\w*", r"fenntartás\w*"],
    "af": [r"nie geverifieer nie", r"risiko'?s?", r"voorbehoud"],
    "ga": [r"gan fíorú", r"riosca\w*"],
    "ar": [
        r"لم يتم التحقق",
        r"غير متحقق",
        r"(?:ال|ب|و|ل)?مخاطر",
        r"(?:ال|ب|و|ل)?خطر",
        r"(?:ال|ب|و|ل)?تحفظ(?:ات)?",
    ],
}
_REPLY_CJK = {
    "ja": ["未検証", "未確認", "リスク", "注意点"],
    "ko": ["검증되지 않", "미검증", "위험", "주의 사항"],
    "zh": ["未验证", "未经验证", "风险", "注意事项"],
    "zh-hant": ["未驗證", "未經驗證", "風險", "注意事項"],
}


def _alt(terms: dict[str, list[str]], cjk: dict[str, list[str]]) -> str:
    words = sorted({t for ts in terms.values() for t in ts}, key=len, reverse=True)
    chars = sorted({re.escape(t) for ts in cjk.values() for t in ts}, key=len, reverse=True)
    return r"(?i:\b(?:" + "|".join(words) + r")\b|" + "|".join(chars) + ")"


PENDING_BODY = re.compile(
    # "limitations" counts only as a heading or label: "fixes the limitations of X" is a description
    r"(?im:^\s*[#*>-]*\s*(?:limitations?|limitações|limitaciones|einschränkungen|limitazioni|ограничения)\b)"
    # TODO is matched only in capitals: "todo" is an everyday Portuguese and Spanish word
    r"|\bTODO\b|\bFIXME\b|" + _alt(_BODY_TERMS, _BODY_CJK)
)
LEDGER_LINE = "`- [ ] YYYY-MM-DD <file>:<line>: <pending>. limit: … trigger: … origin: … card: t_x`"
PENDING_REPLY = re.compile(
    r"\bshortcut\b|" + _alt(_BODY_TERMS, _BODY_CJK) + "|" + _alt(_REPLY_TERMS, _REPLY_CJK)
)
_KEYWORDS = {"then", "do", "else", "elif", "if", "while", "until", "!", "{", "}"}
# programs that run the command after them, and their short options that take a value
_PREFIX = {
    "sudo": "ugChprtTDRU",
    "doas": "uC",
    "env": "uCa",
    "command": "",
    "builtin": "",
    "exec": "a",
    "time": "fo",
    "nohup": "",
    "setsid": "",
    "xargs": "adEILnPs",
    "nice": "n",
    "ionice": "cnpPu",
    "chrt": "TPD",
    "timeout": "ks",
    "stdbuf": "ioe",
    "flock": "wE",
}
_IN_SHELL = {"command", "builtin", "time"}
# their long options that take the next word; `--opt[=value]` never does
_PREFIX_LONG = {
    "sudo": (
        "--user",
        "--group",
        "--chdir",
        "--chroot",
        "--close-from",
        "--command-timeout",
        "--host",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
    ),
    "env": ("--unset", "--chdir", "--argv0"),
    "time": ("--format", "--output"),
    "xargs": (
        "--arg-file",
        "--delimiter",
        "--max-args",
        "--max-chars",
        "--max-procs",
        "--process-slot-var",
    ),
    "nice": ("--adjustment",),
    "ionice": ("--class", "--classdata", "--pid", "--pgid", "--uid"),
    "chrt": ("--sched-runtime", "--sched-period", "--sched-deadline"),
    "timeout": ("--signal", "--kill-after"),
    "stdbuf": ("--input", "--output", "--error"),
    "flock": ("--wait", "--timeout", "--conflict-exit-code", "--start", "--length"),
}
# the duration, the priority and the lock file come before the command
_PREFIX_OPERAND = {"timeout", "chrt", "flock"}
_ASSIGN = re.compile(r"\w+(?:\[.*\])?\+?=", re.S)
_SHELLS = {"bash", "sh", "zsh", "dash"}
_PR = ("create", "new", "merge", "revert")
_DECLARE = {"export", "local", "declare", "typeset", "readonly"}
_INTO_VARIABLE = {"read", "mapfile", "readarray"}
_GIT_ARG = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--shallow-file",
    "--attr-source",
}
# `gh pr` options that take a value, by their short name
_PR_VALUED = {
    "merge": {
        "R": "repo",
        "A": "author-email",
        "b": "body",
        "F": "body-file",
        "t": "subject",
        "match-head-commit": "match-head-commit",
    },
    "create": {
        "R": "repo",
        "a": "assignee",
        "B": "base",
        "b": "body",
        "F": "body-file",
        "H": "head",
        "l": "label",
        "m": "milestone",
        "p": "project",
        "r": "reviewer",
        "T": "template",
        "t": "title",
        "recover": "recover",
        "attach": "attach",
    },
}
_MERGE_PATH = re.compile(r"/pulls/[^/?]+/merge/?(?:\?.*)?$")
_PR_URL = re.compile(
    r"(?i)https?://(?P<host>[^/]+)/(?P<repo>[^/]+/[^/]+)/pull/(?P<number>\d+)(?:[/?#].*)?$"
)
_MERGE_TARGET = re.compile(
    r"(?:https?://[^/]+/(?:api/v3/)?|/)?repos/"
    r"(?P<repo>[\w.-]+/[\w.-]+|\{owner\}/\{repo\}|:owner/:repo)/pulls/(?P<number>\d+)/merge/?(?:\?.*)?$"
)
_MERGE_QUERY = re.compile(r"\b(?:mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest)\b")
# block strings, strings and comments; an unclosed one runs to the end, so a scan stays linear
_GRAPHQL_TEXT = re.compile(r'"""(?:\\"""|.)*?(?:"""|\Z)|"(?:\\.|[^"\\])*\\?(?:"|\Z)|#[^\n]*', re.S)
# `gh api` and `glab api` options that take a value, by their short name
_API_VALUED = {
    "form": "F",
    "output": "output",
    "placeholder": "placeholder",
    "repo": "R",
    "method": "X",
    "raw-field": "f",
    "field": "F",
    "input": "input",
    "header": "H",
    "jq": "q",
    "template": "t",
    "preview": "p",
    "cache": "cache",
    "hostname": "hostname",
}
# used only on text that cannot be parsed: these words in this order, whatever stands between them
_LOOSE = (
    ("pr", ("gh", "pr", "(?:create|new|merge|revert)")),
    ("pr", ("gh", "api", rf"(?:pulls/[^/\s]+/merge|{_MERGE_QUERY.pattern})")),
    ("commit", ("git", "(?:hermes-)?commit")),
    ("push", ("git", "push")),
)
# programs that never run a file or the text they are given; a here-document next to any other may be a script
_READERS = set(
    "cat tee echo printf cd pushd popd ls grep egrep fgrep head tail uniq wc cut tr mkdir cp mv rm "
    "touch test [ [[ true false : pwd export local read set unset sleep date diff cmp stat wait exit return jq "
    "base64 basename dirname for select case esac done fi break continue ( )".split()
)
_OPENERS = {"{", "if", "while", "until", "for", "select", "case"}
_CLOSERS = {"}", "fi", "done", "esac"}
_REMOTE = r'''
import json, os, re, shlex, subprocess, sys
a = json.loads(sys.argv[1])
root = a["root"]
def run(*c):
    r = subprocess.run(c, cwd=root, capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})
    return r.returncode, (r.stdout if r.returncode == 0 else r.stderr or r.stdout).strip()
def out(**d):
    print("REGULA-GATE " + json.dumps(d))
    return 0
def sh(*c):
    code, text = run(*c)
    if code:
        raise SystemExit(out(error=" ".join(c[:3]) + ": " + text[:200]))
    return text
code, text = run("git", "rev-parse", "--git-dir")
if code and "detected dubious ownership" in text:
    why = "this repository belongs to another user, so git refuses to read it"
    # safe.directory reads a trailing /* as every repository under the folder; the name is the
    # other owner's, and shlex.quote leaves \\r, \\n and ESC raw in the command to be copied
    if root.isprintable() and not root.endswith("/*"):
        why += (". Only if the user trusts this repository, they can allow it with this command:\n"
                "git config --global --add safe.directory " + shlex.quote(root) + "\n")
    raise SystemExit(out(error=why))
origin = run("git", "remote", "get-url", "origin")
LEDGERS = ["docs/pending.md", OWN + "/pending.md", "docs/MEMORIA.md"] + [d + "/PENDENCIAS.md" for d in AGENTS]
if classify("" if origin[0] else origin[1], OWNERS) == "third-party":
    LEDGERS.insert(0, LEDGERS.pop(1))
shared = main_checkout(root, OWN)
def at(name):
    p = os.path.join(shared, name) if shared and name == OWN + "/pending.md" else ""
    return p if os.path.isfile(p) else os.path.join(root, name)
def ledger(tip=""):
    if tip:
        return next((n for n in LEDGERS if run("git", "cat-file", "-e", tip + ":" + n)[0] == 0), None)
    return next((n for n in LEDGERS if os.path.isfile(at(n))), None)
def ignored(name):
    return run("git", "check-ignore", "-q", name)[0] == 0
def disk(name):
    with open(at(name), encoding="utf-8", errors="replace") as fh:
        return fh.read(1000000)
def default_branch():
    code, text = run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if code == 0:
        return text.removeprefix("origin/")
    # a clone of an empty repo never gets origin/HEAD; ask the remote
    head = sh("git", "ls-remote", "--symref", "origin", "HEAD").splitlines()[:1]
    if not head or not head[0].startswith("ref: refs/heads/"):
        raise SystemExit(out(error="cannot find the default branch of origin; pass --base"))
    return head[0].split("\t")[0].removeprefix("ref: refs/heads/")
def _typed(o):
    if isinstance(o, dict):
        return [(k, _typed(v)) for k, v in o.items()]
    if isinstance(o, list):
        return [_typed(v) for v in o]
    return (type(o).__name__, o)
def _fmt(cmd, s):
    import shutil
    if not shutil.which(cmd[0]):
        raise ValueError(cmd[0] + " missing")
    r = subprocess.run(cmd, input=s, capture_output=True, text=True, timeout=20)
    if r.returncode:
        raise ValueError(r.stderr[:200])
    return r.stdout
def _yaml(s):
    import yaml
    def node(n):
        if isinstance(n, yaml.ScalarNode):
            return (n.tag, n.value)
        if isinstance(n, yaml.SequenceNode):
            return (n.tag, [node(x) for x in n.value])
        return (n.tag, [(node(k), node(v)) for k, v in n.value])
    return [node(d) for d in yaml.compose_all(s)]
def _ini(s):
    import configparser
    p = configparser.ConfigParser(interpolation=None)
    p.optionxform = str
    p.read_string(s)
    return [(k, list(v.items())) for k, v in p.items()]
def _xml(s):
    import xml.etree.ElementTree as ET
    root = ET.fromstring(ET.canonicalize(s))
    for e in root.iter():
        e.text = e.text if e.text and e.text.strip() else None
        e.tail = e.tail if e.tail and e.tail.strip() else None
    return ET.tostring(root)
def _py(s):
    import ast, io, tokenize
    notes = [t.string.lstrip("#").strip() for t in tokenize.generate_tokens(io.StringIO(s).readline) if t.type == tokenize.COMMENT]
    return ast.dump(ast.parse(s)), notes
# each reader keeps what the consumer sees and drops only layout: YAML keeps resolved tags (`on`, `1.10`),
# Python keeps comments (shebang, coding, noqa, type: ignore), XML keeps text that is not only whitespace
SAME = {
    ".py": _py, ".pyi": _py,
    ".json": lambda s: json.loads(s, object_pairs_hook=list, parse_float=lambda x: ("f", x), parse_int=lambda x: ("i", x)),
    ".toml": lambda s: _typed(__import__("tomllib").loads(s)),
    ".yaml": _yaml, ".yml": _yaml, ".ini": _ini, ".cfg": _ini, ".xml": _xml, ".svg": _xml,
    ".go": lambda s: _fmt(["gofmt"], s), ".rs": lambda s: _fmt(["rustfmt", "--edition", "2021", "--emit", "stdout", "-q"], s),
}
def changed(old, new):
    """The first file that reads differently between two commits, with why; None when only layout moved."""
    raw = sh("git", "diff", "--raw", "-z", "--no-renames", old, new).split("\0")
    for meta, f in zip(raw[0::2], raw[1::2]):
        if f.endswith((".md", ".mdx", ".rst")):
            continue
        mode_a, mode_b = meta.lstrip(":").split()[:2]
        if mode_a != mode_b or mode_b not in ("100644", "100755"):
            return f + " (mode or file type)"
        norm = SAME.get(os.path.splitext(f)[1].lower())
        if norm is None:
            return f + " (no layout-only check for this file type)"
        a_, b_ = run("git", "show", old + ":" + f), run("git", "show", new + ":" + f)
        try:
            if a_[0] or b_[0] or norm(a_[1]) != norm(b_[1]):
                return f + " (content)"
        except Exception as exc:
            return f + " (" + type(exc).__name__ + ")"
    return None
def unpushed(tip):
    new = sh("git", "rev-list", "--reverse", tip, "--not", "--remotes=origin").split()
    parent = run("git", "rev-parse", "-q", "--verify", new[0] + "^")[1] if new else ""
    # nothing on any remote yet (new repo): diff the whole history against the empty tree
    base = parent or sh("git", "hash-object", "-t", "tree", "/dev/null")
    return sh("git", "diff", "-U0", "--no-color", base, tip) if new else ""
if a["mode"] == "pr":
    repo = ["--repo", a["repo"]] if a["repo"] else []
    if a["merge"]:
        v = json.loads(sh("gh", "pr", "view", *([a["number"]] if a["number"] else []), *repo, "--json", "headRefOid,baseRefName"))
        sha, base, files = v["headRefOid"], v["baseRefName"], None
        if run("git", "cat-file", "-e", sha + "^{commit}")[0]:
            sh("git", "fetch", "-q", "origin", sha)
    else:
        sha, files = sh("git", "rev-parse", "HEAD"), None
        base = a["base"] or default_branch()
    if files is None:
        files = sh("git", "diff", "--name-only", "origin/" + base + "..." + sha).splitlines()
    seen = {}
    status_repo = a["repo"] or "{owner}/{repo}"
    if ":" in a.get("head", ""):  # cross-fork PR: the verdicts live on the fork, same sha
        # the fork may be renamed and --head is the agent's word: take only a fork of this very repo
        who = a["head"].split(":", 1)[0]
        # gh also accepts --head <base owner>:<branch>, and the base repo is not a fork of itself
        upstream = sh("gh", "api", "repos/" + status_repo, "--jq", ".full_name").strip().lower()
        if who.lower() != upstream.split("/", 1)[0]:
            # who's own forks, not the upstream's: a popular upstream has thousands. who goes in as a variable.
            query = ("query($w:String!,$endCursor:String){repositoryOwner(login:$w){repositories(first:100,after:$endCursor,"
                     "isFork:true,ownerAffiliations:OWNER){pageInfo{hasNextPage endCursor} nodes{nameWithOwner parent{nameWithOwner}}}}}")
            forks = (r.partition("\t") for r in sh("gh", "api", "graphql", "--paginate", "-f", "query=" + query, "-f", "w=" + who, "--jq",
                                                   ".data.repositoryOwner.repositories.nodes[]? | [.parent.nameWithOwner, .nameWithOwner] | @tsv").splitlines())
            status_repo = next((name for parent, _, name in forks if name and parent.lower() == upstream), "")
            if not status_repo:
                raise SystemExit(out(error="no fork of this repo owned by " + who))
    revs = [sha] + sh("git", "rev-list", "--first-parent", "--max-count=20", sha, "--not", "origin/" + base).split()[1:]
    owner, name = status_repo.split("/", 1)
    # one GraphQL call for the head and its ancestors; -F only expands {owner}/{repo}, -f keeps a name like "123" a string
    query = "query($o:String!,$n:String!){repository(owner:$o,name:$n){" + " ".join(
        "c%d:object(oid:\"%s\"){...on Commit{status{contexts{context state}}}}" % (i, r) for i, r in enumerate(revs)) + "}}"
    reply = json.loads(sh("gh", "api", "graphql", "-f", "query=" + query,
                          "-F" if "{" in owner else "-f", "o=" + owner, "-F" if "{" in name else "-f", "n=" + name))
    if reply.get("errors") or not (reply.get("data") or {}).get("repository"):
        raise SystemExit(out(error="gh api graphql: " + json.dumps(reply.get("errors") or reply)[:200]))
    commits = reply["data"]["repository"]
    if commits.get("c0") is None:
        raise SystemExit(out(error="gh api graphql: commit " + sha[:7] + " is not on " + status_repo))
    def verdicts(i):
        got = {}
        for s in ((commits.get("c%d" % i) or {}).get("status") or {}).get("contexts") or []:
            got.setdefault(s["context"], s["state"].lower())
        return got
    seen = verdicts(0)
    inherited = None
    if any(c not in seen for c in a["signers"]):
        for i, rev in enumerate(revs[1:], 1):
            got = verdicts(i)
            if got.get(a["signers"][0]) == "success":
                # MARK's own pattern instead of a line cap: a large diff is scanned whole and stays small
                mark = re.compile(r"(?:#|//|/\*)\s?shortcut:")
                inherited = {"sha": rev, "statuses": got, "changed": changed(rev, sha), "added": [
                    l[1:] for l in sh("git", "diff", "-U0", "--no-color", rev, sha).splitlines()
                    if l.startswith("+") and not l.startswith("+++") and mark.search(l)]}
                break
    text = None
    for d in [a["agent"]] + AGENTS:
        if d:
            code, got = run("git", "show", sha + ":" + d + "/homologacao.md")
            if code == 0:
                text = got
                break
    body = a.get("body")
    # stdin and the editor give a body this hook cannot see; it is checked as absent.
    # gh takes -T as a template name: the basename or `name:` of a file in .github/PULL_REQUEST_TEMPLATE
    tdir = os.path.join(root, ".github", "PULL_REQUEST_TEMPLATE")
    for f in sorted(os.listdir(tdir)) if a.get("template") and os.path.isdir(tdir) else []:
        try:
            with open(os.path.join(tdir, f), encoding="utf-8", errors="replace") as fh:
                tpl = fh.read()
        except OSError:
            continue
        head = tpl.split("\n---", 1)[0].splitlines()[1:] if tpl.startswith("---") else []
        named = next((l.split(":", 1)[1].strip().strip("'\"") for l in head if l.startswith("name:")), None)
        if a["template"] in (f, named):
            body = (body or "") + "\n" + tpl
            break
    for name in [n for n in (a.get("body_file"),) if n and n != "-"]:
        try:
            with open(os.path.join(a["cwd"], os.path.expanduser(name)), encoding="utf-8", errors="replace") as fh:
                body = (body or "") + "\n" + fh.read()
        except OSError as exc:
            raise SystemExit(out(error="cannot read " + name + ": " + str(exc)))
    if a.get("fill"):
        body = (body or "") + "\n" + sh("git", "log", "--format=%B", "origin/" + base + ".." + sha)
    booked = [l[1:] for l in sh("git", "diff", "-U0", "--no-color", "origin/" + base + "..." + sha, "--", *LEDGERS).splitlines()
              if l.startswith("+- [ ]")]
    book = ledger()
    if book and ignored(book):
        booked += [l for l in disk(book).splitlines() if l.startswith("- [ ]")]
    raise SystemExit(out(sha=sha, files=files, statuses=seen, inherited=inherited, homolog=text, body=body, booked=booked))
if a["mode"] == "push" and run("git", "rev-parse", "--is-inside-work-tree")[1] != "true":
    # root is a git folder without files: read the ledger from the commits, and every ref, since --mirror sends all
    tips = sh("git", "rev-list", "--no-walk", "--exclude=refs/remotes/*", "--all").split()
    # a release tag is usually part of a branch already
    tips = sh("git", "merge-base", "--independent", *tips).split() if tips else []
    tips = [{"diff": unpushed(t), "ledger": ledger(t)} for t in tips]
    raise SystemExit(out(tips=tips, origin="" if origin[0] else origin[1]))
agent = next((d for d in AGENTS if os.path.isdir(os.path.join(root, d))), None)
# a repo with an agent folder but no ledger yet books into that folder's pending.md
book = ledger() or (agent and agent + "/pending.md")
# an excluded ledger never shows in a diff, so the gate reads the file itself
text = disk(book) if book and os.path.isfile(at(book)) and ignored(book) else None
if a["mode"] == "commit":
    diff = sh("git", "diff", "--cached", "-U0", "--no-color")
    if a.get("wide"):
        diff = sh("git", "diff", "HEAD", "-U0", "--no-color") if run("git", "rev-parse", "-q", "--verify", "HEAD")[0] == 0 else diff
        for f in (sh("git", "ls-files", "--others", "--exclude-standard", "-z").split("\0") if a["wide"] == "add" else []):
            p = os.path.join(root, f)
            if f and os.path.isfile(p) and os.path.getsize(p) < 1000000:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    diff += "\n+++ b/" + f + "\n" + "".join("+" + l for l in fh.read().splitlines(True))
else:
    if origin[0]:
        raise SystemExit(out(error="no remote named origin to compare the push against"))
    if run("git", "rev-parse", "-q", "--verify", "HEAD")[0]:
        # no commit yet: a commit in the same command is checked by the commit gate
        diff = ""
    elif run("git", "rev-parse", "--abbrev-ref", "@{upstream}")[0] == 0:
        diff = sh("git", "diff", "-U0", "--no-color", "@{upstream}..HEAD")
    else:
        diff = unpushed("HEAD")
out(diff=diff, agent=agent, ledger=book, ledger_text=text, origin="" if origin[0] else origin[1],
    shared=shared, ledger_path=at(book) if book and at(book) != os.path.join(root, book) else None)
'''


# Characters the shell reads as text here (quoted or escaped) are swapped for private-use ones, so what is
# left of `$`, a backquote or an operator is live.
_LITERAL = {ord(c): 0xE000 + i for i, c in enumerate(";&|()<>\n")}
# in double quotes, where `$` and a backquote stay live
_OPS = {**_LITERAL, ord("{"): 0xE014}
_LITERAL |= {ord("$"): 0xE010, ord("`"): 0xE011}
_TEXT = {**_LITERAL, ord("{"): 0xE014}
# ends the text of a command substitution, whose commands were already read
_END = "\ue012"
# before an expansion outside double quotes, which may become several words
_SPLIT = "\ue013"
# braces inside a `${...}`, so that its own `}` is the first one left
_INNER = {**_TEXT, ord("}"): 0xE015}
_BACK = {**{v: k for k, v in _INNER.items()}, ord(_END): None, ord(_SPLIT): None}
# these become several words even inside double quotes
_MANY = re.compile(r"\$(?:@|\{!?(?:@|\w+\[@\]))")
_READ = re.compile(rf"[$`][^$`{_END}]*{_END}")
# a word that is only the output of unquoted command substitutions
_OUTPUT = re.compile(rf"(?:{_SPLIT}(?:\$\ue003|`)[^{_END}]*{_END})+")
# the same, when it surely prints a word: `$(echo sudo)`
_PRINTS = re.compile(
    rf"{_SPLIT}[$`]\ue003?[ \t]*(?:echo|printf)[ \t]+\w[\w ./-]*[\ue004\ue011]{_END}"
)
# an expansion that may leave nothing of itself in the word around it
_EMPTY = re.compile(rf"{_SPLIT}?[$`](?:[^$`{_END}]*{_END}|\{{[^{{}}]*\}}|\d|[A-Za-z_]\w*|[@*!])")
_LIVE = re.compile(r"[$`]")
_ESCAPED_LIVE = re.compile(rf"(?<!\\)((?:\\\\)*)\\(?={_SPLIT}?[$`])")
# `{a,b}` outside quotes, which becomes several words; read from the first `{` of a line, once
_BRACES = re.compile(r"^(?:[^{\n]|(?<=\$)\{)*+\{.*(?:,|\.\.)", re.M)
# where a sourced here-document is read from
_STDIN = re.compile(r"/dev/(?:stdin|fd/\d+)|/proc/[^/]+/fd/\d+")
# first word of the pseudo-commands for a here-document body and for text run as a script
_DOC, _RUN = "\ue020", "\ue021"
_MARKS = re.compile("[\ue000-\ue021]")
_REDIRECT = re.compile(r"&>>?|<<<|<>|>>|>\||[<>]&?")
_CONTROL = re.compile(r"\|\||&&|\|&|[;&|()\n]")
# only delimiters that lose nothing but their quotes; any other is refused as unreadable
_HEREDOC = re.compile(
    r"""<<(-?+)[ \t]*+((?:\\[^\n]|\$?'[^'"\\\n]*'|\$?"[^'"\\\n]*"|\$(?!\()|[^ \t\n;&|()<>'"\\`$])++)"""
    r"""(?=[ \t\n;&|()<>]|\Z)"""
)
_DELIM_QUOTE = re.compile(r"""(\$\$)|\\(.)|\$?'([^']*)'|\$?"([^"]*)\"""")
_HEREDOC_OP = re.compile(r"<(?:\\\n)*<(?!<)")
_SPLIT_DOLLAR = re.compile(r"\$(?:\\\n)+[({\[]")
_CR_IN_WORD = re.compile(r"\r++[^ \t\n;&|()<>]")
_BLANK = re.compile(r"\r+|[ \t]+")
_ANSI_QUOTED = re.compile(r"\$'((?:\\.|[^'\\])*)'", re.S)
_ESCAPE = re.compile(
    r"\\(x[\da-fA-F]{1,2}|u[\da-fA-F]{1,4}|U[\da-fA-F]{1,8}|[0-7]{1,3}|c.|.)", re.S
)
_PLAIN = re.compile(r"""[^\s\\'"$`<>#;&|()\[}]+""")
_PLAIN_QUOTED = re.compile(r'[^\\$`"]+')
# `${x/a/b}`, `${x#a}` and the like: single quotes in the pattern quote even inside double quotes
_PATTERN = re.compile(r"!?(?:\w+|[@*])(?:\[[^\]]*\])?[/#%^,]")


class _Unsplit(ValueError):
    """Valid shell that this reader cannot split as bash does."""


def _ansi(m: re.Match[str]) -> str:
    c = m[1]
    if c[0] in "xuU" and len(c) > 1:
        return _MARKS.sub("?", chr(min(int(c[1:], 16), 0x10FFFF)))
    if c[0] in "01234567":
        return chr(int(c, 8) & 255)
    if len(c) > 1:
        return chr(ord(c[1]) & 31)
    return "?" if c == "?" else shell._ANSI.get(c, "\\" + c)


def _scoped(segs: list[list[str]]) -> list[list[str]]:
    # a `cd` in a subshell does not move the commands after it
    return [["("], *segs, [")"]] if segs else []


def _single(s: str, i: int) -> int:
    end = s.find("'", i + 1)
    if end < 0:
        raise ValueError("unbalanced '")
    return end


def _index(s: str, i: int) -> tuple[list[list[str]], int]:
    """The commands run by the arithmetic text from s[i] to its `]`, and the index after it."""
    segs: list[list[str]] = []
    depth = 0
    while i < len(s):
        if s[i] == "]" and not depth:
            return segs, i + 1
        if s[i] == "\\":
            i += 2
        elif s[i] == "'":
            i = _single(s, i) + 1
        elif s[i] == '"':
            _, sub, i = _quoted(s, i + 1, '"')
            segs += sub
        elif s[i] in "$`":
            _, sub, i = _dollar(s, i)
            segs += sub
        else:
            depth += (s[i] == "[") - (s[i] == "]")
            i += 1
    raise ValueError("unbalanced [")


@functools.lru_cache(maxsize=None)
def _arithmetic(s: str, i: int) -> tuple[list[list[str]], int] | None:
    """Like _index, for the text after `((`; None when it is a subshell inside another."""
    segs: list[list[str]] = []
    depth = 0
    if s.find("))", i) < 0:
        return None
    try:
        while i < len(s):
            if s[i] == ")" and not depth:
                return (segs, i + 2) if s.startswith("))", i) else None
            if s[i] == "\\":
                i += 2
            elif s[i] == "'":
                i = _single(s, i) + 1
            elif s[i] == '"':
                _, sub, i = _quoted(s, i + 1, '"')
                segs += sub
            elif s[i] in "$`":
                _, sub, i = _dollar(s, i)
                segs += sub
            else:
                depth += (s[i] == "(") - (s[i] == ")")
                i += 1
    except ValueError:
        pass
    return None


def _braces(s: str, i: int, quoted: bool) -> tuple[list[list[str]], int]:
    """The commands run by the `${...}` whose text starts at s[i], and the index after it."""
    segs: list[list[str]] = []
    literal = not quoted or bool(_PATTERN.match(s, i))
    while i < len(s) and s[i] != "}":
        if s[i] == "\\":
            i += 2
        elif s[i] == "'":
            end = _single(s, i)
            if not literal:
                segs += _quoted(s[i + 1 : end])[1]
            i = end + 1
        elif s[i] == '"':
            _, sub, i = _quoted(s, i + 1, '"')
            segs += sub
        elif s[i] in "$`":
            _, sub, i = _dollar(s, i, quoted)
            segs += sub
        else:
            i += 1
    if i >= len(s):
        raise ValueError("unbalanced ${")
    return segs, i + 1


@functools.lru_cache(maxsize=None)
def _read_once(s: str, i: int, close: str) -> tuple[list[list[str]], int, ValueError | None]:
    try:
        return *_commands(s, i, close, stop=close), None
    except ValueError as exc:
        return [], i, exc


def _substitution(s: str, i: int, close: str) -> tuple[list[list[str]], int]:
    segs, end, error = _read_once(s, i, close)
    if error:
        raise type(error)(str(error))
    return segs, end


def _dollar(s: str, i: int, quoted: bool = False) -> tuple[str, list[list[str]], int]:
    """The `$` or backquote at s[i] as typed, the commands it runs, and the index after it."""
    segs: list[list[str]] = []
    end, mark = i + 1, ""
    if _SPLIT_DOLLAR.match(s, i):
        raise _Unsplit("a line break after $")
    if s[i] == "`":
        while end < len(s) and s[end] != "`":
            end += 2 if s[end] == "\\" else 1
        if end >= len(s):
            raise ValueError("unbalanced `")
        segs = _scoped(_commands(re.sub(r"\\([\\`$])", r"\1", s[i + 1 : end]))[0])
        end, mark = end + 1, _END
    elif s.startswith("$((", i) and (found := _arithmetic(s, i + 3)):
        (segs, end), mark = found, _END
    elif s.startswith("$(", i):
        segs, end = _substitution(s, i + 2, ")")
        segs, mark = _scoped(segs), _END
    elif re.compile(r"\$\{[ \t\n|]").match(s, i):
        # `${ command; }` runs in the current shell
        segs, end = _substitution(s, i + 3, "}")
        mark = _END
    elif s.startswith("${", i):
        segs, end = _braces(s, i + 2, quoted)
        return "${" + s[i + 2 : end - 1].translate(_INNER) + "}", segs, end
    elif s.startswith("$[", i):
        segs, end = _index(s, i + 2)
    elif s.startswith("$$", i):
        end = i + 2
    return s[i] + s[i + 1 : end].translate(_LITERAL) + mark, segs, end


def _quoted(s: str, i: int = 0, close: str = "") -> tuple[str, list[list[str]], int]:
    """Double-quoted text from s[i], the commands it runs, and the index after it."""
    out, segs = [], []
    while i < len(s) and s[i] != close:
        if m := _PLAIN_QUOTED.match(s, i):
            out.append(m.group().translate(_OPS))
            i = m.end()
        elif s[i] == "\\" and i + 1 < len(s):
            pair = s[i : i + 2]
            if pair[1] in '$`"\\':
                out.append(pair[1].translate(_LITERAL))
            elif pair[1] != "\n":
                out.append(pair.translate(_OPS))
            i += 2
        elif s[i] in "$`":
            text, sub, i = _dollar(s, i, True)
            out.append(text)
            segs += sub
        else:
            out.append(s[i])
            i += 1
    if close and i >= len(s):
        raise ValueError("unbalanced " + close)
    return "".join(out), segs, i + 1


def _heredoc(
    s: str, i: int, delim: str, tabs: bool, literal: bool, stop: str = ""
) -> tuple[str, int, bool]:
    """The body from s[i], the index after it, and whether its end was found; bash runs it either way.

    `stop` closes the substitution around it: bash also ends the body at a line that starts with the
    delimiter and has `stop` after it, and reads the rest of that line as commands."""
    body = []
    while i < len(s):
        text, start = "", i
        while True:
            end = s.find("\n", i)
            end = len(s) if end < 0 else end
            text += s[i:end].lstrip("\t") if tabs else s[i:end]
            i = end + 1
            # an unquoted delimiter joins continued lines before it is looked for
            if literal or i >= len(s) or (len(text) - len(text.rstrip("\\"))) % 2 == 0:
                break
            text = text[:-1]
        if text == delim:
            # the newline after the delimiter still ends the command
            return "\n".join(body), min(i, len(s)), True
        if stop and text.startswith(delim) and stop in text[len(delim) :]:
            if s.find("\n", start, end) >= 0:
                raise _Unsplit("a continued line at the end of a here-document")
            return "\n".join(body), end - len(text) + len(delim), True
        body.append(text)
    return "\n".join(body), len(s), False


def _script(args: list[str]) -> int | None:
    """The index of the text `bash -c` runs: the first word that is not an option, in any order."""
    found, i = False, 0
    while i < len(args) and args[i][:1] in ("-", "+") and args[i] not in ("-", "--"):
        flag = args[i]
        i += 1
        if flag in ("--rcfile", "--init-file") or (flag[1:2] != "-" and set(flag) & {"o", "O"}):
            i += 1
        found |= flag[0] == "-" and flag[1:2] != "-" and "c" in flag
    i += args[i : i + 1] == ["--"]
    return i if found and i < len(args) else None


def _program(seg: list[str]) -> list[str]:
    """seg without the substitutions before its program: one that prints nothing leaves the next word to run."""
    i = _skip(seg)
    before = seg[:i]
    while i < len(seg) and _OUTPUT.fullmatch(seg[i]) and not _PRINTS.fullmatch(seg[i]):
        start = i + 1
        i = _skip(seg, start)
        before += seg[start:i]
    return before + seg[i:] if i < len(seg) else seg


def _sourced(seg: list[str]) -> str:
    """The name of the file that `.` or `source` reads, without its folder."""
    bare = _strip(_program(seg))
    if bare[:1] not in (["."], ["source"]) or len(bare) < 2:
        return ""
    return posixpath.basename(bare[1].replace(_SPLIT, ""))


def _feeds(seg: list[str]) -> bool:
    """Whether seg may run, in the current shell, lines it takes from the input of the block around it."""
    bare = _strip(_program(seg))
    if bare[:1] in (["."], ["source"]):
        return any(_STDIN.fullmatch(t.replace(_SPLIT, "")) for t in bare)
    return bool(_LIVE.search(" ".join(bare) if bare[:1] == ["eval"] else "".join(bare[:1])))


def _written(seg: list[str]) -> list[str]:
    """The names of the files seg writes, without their folders; `>>` before a name means it appends."""
    names = [(a, b) for a, b in zip(seg, seg[1:]) if a in (">", ">>", ">|", "&>", "&>>")]
    bare = _strip(seg)
    if bare[:1] == ["tee"]:
        mode = ">>" if {"-a", "--append"} & set(bare) else ">"
        names += [(mode, t) for t in bare[1:] if not t.startswith("-")]
    return [
        (">>" if a.endswith(">>") else "") + posixpath.basename(t.replace(_SPLIT, ""))
        for a, t in names
    ]


_BEFORE_SUB = {*_GIT_ARG, "-R", "--repo", "--hostname"}


def _joined(seg: list[str]) -> list[str]:
    """seg as bash runs it when the expansions in its program and subcommand print nothing, or []."""
    # an expansion after an option may be its value, which bash keeps, or an empty word, which it drops
    for valued in (_BEFORE_SUB, None, set()):
        if joined := _dropped(seg, valued):
            return joined
    return []


def _dropped(seg: list[str], valued: set[str] | None) -> list[str]:
    """_joined, keeping the words after the options in valued, or after any option when it is None."""
    bare = []
    for n, t in enumerate(seg):
        before = seg[n - 1] if n else ""
        if before in valued if valued is not None else before.startswith("-"):
            bare.append((n, _EMPTY.sub("", t) or t))
        elif not _blank(t):
            bare.append((n, _EMPTY.sub("", t)))
    words = [t for _, t in bare]
    if words == seg:
        return []
    at = _skip(words)
    program = posixpath.basename(words[at]) if at < len(words) else ""
    if program in ("eval", "trap", *_SHELLS):
        return words
    if program in ("cd", "pushd", "popd"):
        moved = words[: at + 1] + seg[bare[at][0] + 1 :]
        return moved if _strip(seg)[:1] != [program] else []
    if _one(seg) or not _one(words):
        return []
    # the arguments keep their expansions: a PR check refuses the ones it cannot read
    subs = ("commit", "hermes-commit", "push", "api", *_PR)
    cut = next(k for k, t in enumerate(words) if t in subs)
    joined = words[: cut + 1] + seg[bare[cut][0] + 1 :]
    return joined if _one(joined) else words


def _blank(word: str) -> bool:
    """Whether word is only unquoted expansions, which leave no word at all when they print nothing."""
    return word[:1] == _SPLIT and not _PRINTS.fullmatch(word) and not _EMPTY.sub("", word)


def _simple(seg: list[str]) -> list[list[str]]:
    bare = _strip(seg)
    name = posixpath.basename(bare[0]) if bare else ""
    args = bare[1:]
    script, at = None, 0
    if name in ("eval", "trap"):
        args = args[args[:1] == ["--"] :]
        script = " ".join(args if name == "eval" else args[:1])
        if sum(t.endswith("eval") for t in script.split()) > 32:
            raise _Unsplit("too many nested evals")
    elif name in ("-c", "--command") and any(posixpath.basename(t) == "flock" for t in seg):
        script = " ".join(args[:1])
    elif name in _SHELLS:
        at = _script(args)
        script = None if at is None else args[at]
    if script is None:
        program = _program(seg)
        if len(program) < len(seg):
            return [seg, *_simple(program)]
        if joined := _joined(seg):
            return [seg, *_simple(joined)]
        return [seg] if seg else []
    # an unquoted expansion that prints nothing is no word, so the next one is the script
    rest = []
    if name != "eval" and _blank(script):
        after = next((n for n in range(at, len(args)) if not _blank(args[n])), len(args))
        rest = _simple([*seg[: len(seg) - len(args)], *args[:at], *args[after:]])
    # the outer shell already expanded what is live here, so a backslash left before it escapes nothing
    script = _ESCAPED_LIVE.sub(r"\1", _READ.sub("${_}", script))
    segs = _commands(script.translate(_BACK))[0]
    # `GH_REPO=o/r bash -c '...'` sets the variable for the commands inside
    before = seg[: len(seg) - len(bare)]
    return [[_RUN, *before], *(segs if name == "eval" else _scoped(segs)), *rest]


def _prose(seg: list[str]) -> bool:
    """Whether seg is a gh or git command whose arguments and input are text, never commands."""
    if _one(seg) in ("commit", "pr"):
        return True
    bare = _strip(seg)
    name = posixpath.basename(bare[0]) if bare else ""
    if name == "gh":
        return _gh(bare)[0][1:2] in (["issue"], ["pr"], ["release"], ["gist"], ["label"])
    if name != "git":
        return False
    i = 1
    while i < len(bare) and bare[i].startswith("-"):
        i += 2 if bare[i] in _GIT_ARG else 1
    return bare[i : i + 1] in (["tag"], ["stash"], ["notes"], ["merge"])


def _settle(seg: list[str], inner: list[list[str]]) -> list[list[str]]:
    """`inner`, the commands substituted into seg, with its here-documents marked by what seg does with them."""
    if not any(s[0] == _DOC for s in inner):
        return inner
    # seg is looked at first: inner is read again at every level of nesting
    if _prose(seg):
        use = "text"
    elif _strip(_program(seg))[:1] in (["eval"], ["."], ["source"]):
        use = "source"
    elif all(_ASSIGN.match(t) or t in _DECLARE for t in seg):
        use = "kept"
    else:
        return inner
    if not all(
        s[0] in ("(", ")", _DOC) or (_strip(s)[:1] == ["cat"] and not _written(s)) for s in inner
    ):
        return inner
    # sourced or kept text runs in the current shell, outside the subshell that printed it
    return [
        [*s[:3], use] if s[0] == _DOC else s
        for s in inner
        if use == "text" or s[0] not in ("(", ")")
    ]


def _uncalled(segs: list[list[str]], command: str) -> list[list[str]]:
    """Scope the body of each function that is never called: its `cd` moves nothing."""
    if not any(s[:1] == ["("] and len(s) == 2 for s in segs):
        return segs
    heads = {s[0] for s in map(_strip, segs) if s}
    # a name built when the command runs may be any function
    if any(_LIVE.search(h) or ("{" in h and re.search(r",|\.\.", h)) for h in heads):
        return [
            s[:1] if s[:1] in (["("], [")"]) else s
            for s in segs
            if s[:1] not in (["("], [")"]) or len(s) == 1
        ]
    bare = _ANSI_QUOTED.sub(lambda m: _ESCAPE.sub(_ansi, m[1]), command)
    bare = re.sub(r"\\\n|['\"\\]", "", bare)
    words = Counter(re.findall(r"[\w-]+", command)) | Counter(re.findall(r"[\w-]+", bare))

    odd: set[str] = set()

    @functools.lru_cache(maxsize=None)
    def once(name: str) -> bool:
        if re.fullmatch(r"[\w-]+", name):
            return words[name] == 1
        odd.add(name)
        # each of these names is searched for in the whole command
        if len(odd) * len(command) > 200_000_000:
            raise ValueError("too many functions")
        return max(command.count(name), bare.count(name)) == 1

    return [s[:1] if s[:1] in (["("], [")"]) and len(s) == 2 and once(s[1]) else s for s in segs]


def _named(seg: list[str]) -> bool:
    """Whether `coproc` at the start of seg is followed by a name and then a compound command."""
    return seg[1:2] != [] and seg[1] not in _OPENERS and seg[2:3] != [] and seg[2] in _OPENERS


def _functions(segs: list[list[str]]) -> set[str]:
    return {s[1] for s in segs if s[0] == "(" and len(s) == 2}


def _blocks(seg: list[str], frames: list[list[Any]], segs: list[list[str]], fn: str) -> set[str]:
    """Open and close the compound commands named at the start of seg; returns the functions it ended.

    A frame is its keyword, where its current list and pipeline element start, whether that element
    runs in a subshell, the function it is the body of, and where it starts."""
    i, at = 0, len(segs)
    ended: set[str] = set()
    while i < len(seg):
        t = seg[i]
        if t in _CLOSERS:
            if len(frames) > 1:
                *_, name, start = frames.pop()
                # `_uncalled` decides on the whole command whether this body is ever run
                if name and segs[start:]:
                    segs[start:] = [["(", name], *segs[start:], [")", name]]
                    at = len(segs)
                    ended.add(name)
        elif t == "{" and frames[-1][0] in ("for", "select"):
            frames[-1][0] = t
        elif t in _OPENERS:
            if t != "case" or seg[-1] != "esac":
                frames.append([t, at, at, False, fn, at])
                fn = ""
            if t in ("for", "select", "case"):
                return ended
        elif t == "do":
            frames[-1][0] = t
        elif t == "coproc":
            frames[-1][3] = True
            i += _named(seg[i:])
        elif t == "function":
            i += 1
            fn = "".join(seg[i : i + 1])
        elif t not in ("then", "else", "elif", "!", "time", "-p"):
            return ended
        i += 1
    return ended


def _commands(
    s: str,
    i: int = 0,
    close: str = "",
    outer: list[Any] | None = None,
    array: bool = False,
    stop: str = "",
) -> tuple[list[list[str]], int]:
    """The simple commands of s from i up to an unquoted `close`, in order, and the index after it.

    A here-document still without its body at `close` goes to `outer`. `array` is the text of `a=(...)`, whose
    words may be run later as `"${a[@]}"`. `stop` is the `close` of the innermost substitution around s[i].
    Raises ValueError on unbalanced quoting, and on text it cannot split as bash does."""
    segs: list[list[str]] = []
    seg: list[str] = []
    word: str | None = None
    docs: list[Any] = []
    frames: list[list[Any]] = [["", 0, 0, False, "", 0]]
    fn = ""
    begin = fresh = assigned = 0
    settled = closed = fed = False
    wrote: list[str] = []
    named: set[str] = set()
    while i < len(s):
        ch = s[i]
        if word is None:
            begin = i
            if ch == close == "}" and not seg and len(frames) == 1:
                closed = True
                break
        while not settled and assigned < len(seg):
            if seg[assigned] in _KEYWORDS or _ASSIGN.match(seg[assigned]):
                assigned += 1
            else:
                settled = True
        if m := _PLAIN.match(s, i):
            word = (word or "") + m.group()
            i = m.end()
        elif s.startswith("\\\n", i):
            i += 2
        elif ch == "\\":
            word = (word or "") + s[i + 1 : i + 2].translate(_TEXT)
            i += 2
        elif ch == "'":
            end = _single(s, i)
            word = (word or "") + s[i + 1 : end].translate(_TEXT)
            i = end + 1
        elif m := _ANSI_QUOTED.match(s, i):
            word = (word or "") + _ESCAPE.sub(_ansi, m[1]).translate(_TEXT)
            i = m.end()
        elif ch == '"' or s.startswith('$"', i):
            text, sub, i = _quoted(s, i + (2 if ch == "$" else 1), '"')
            word = (word or "") + text
            segs += sub
        elif ch in "$`":
            text, sub, i = _dollar(s, i)
            word = (word or "") + _SPLIT + text
            segs += sub
        elif ch in "<>" and s.startswith("(", i + 1):
            sub, end = _commands(s, i + 2, ")", stop=")")
            word = (word or "") + s[i:end].translate(_LITERAL)
            segs += _scoped(sub)
            i = end
        elif _CR_IN_WORD.match(s, i):
            raise _Unsplit("a carriage return inside a word")
        elif ch == "#" and word is None:
            end = s.find("\n", i)
            i = len(s) if end < 0 else end
        elif ch == "[" and (
            (array and word is None)
            or (
                word
                and word.isidentifier()
                and (assigned := _resume(seg, assigned)) >= 0
                and _skip(seg, assigned) == len(seg)
            )
        ):
            # `a[1<<2]=x` and `a=([1<<2]=x)`: what is between the brackets is arithmetic
            sub, end = _index(s, i + 1)
            word = (word or "") + s[i:end].translate(_LITERAL)
            segs += sub
            i = end
        elif ch not in " \t\r\n;&|()<>":
            word = (word or "") + ch
            i += 1
        else:
            fd = ch in "<>" and re.fullmatch(r"\d+|\{\w+\}", s[begin:i])
            if word is not None and not fd:
                seg.append(word)
            word = None
            if _HEREDOC_OP.match(s, i):
                if not (m := _HEREDOC.match(s, i)):
                    raise _Unsplit("an unusual here-document delimiter")
                raw = m[2]
                delim = _DELIM_QUOTE.sub(lambda q: q[1] or q[2] or q[3] or q[4] or "", raw)
                docs.append((delim, bool(m[1]), delim != raw, seg))
                seg += ["<<", delim]
                i = m.end()
            elif m := _REDIRECT.match(s, i):
                seg.append(m.group())
                i = m.end()
            elif ch in " \t\r":
                # a run of `\r` is read once: _CR_IN_WORD looks at all of it
                i = _BLANK.match(s, i).end()
            else:
                m = _CONTROL.match(s, i)
                op = m.group() if m else ch
                first = _strip(seg)[:1]
                segs[fresh:] = _settle(seg, segs[fresh:])
                fed = fed or _feeds(seg)
                wrote += _written(seg)
                if not array:
                    named |= _blocks(seg, frames, segs, fn)
                segs += _simple(seg)
                frame = frames[-1]
                # a newline right after an operator does not end the list
                if op != "(" and (op != "\n" or seg or len(segs) > frame[2]):
                    # each side of a pipe, and a list sent to the background, runs in a subshell
                    if frame[3] or op in ("|", "|&"):
                        segs[frame[2] :] = _scoped(segs[frame[2] :])
                    if op == "&":
                        segs[frame[1] :] = _scoped(segs[frame[1] :])
                    frame[2:4] = [len(segs), op in ("|", "|&")]
                    if op not in ("|", "|&", "&&", "||"):
                        frame[1] = len(segs)
                fn = "" if seg else fn
                last, seg, assigned, settled = "".join(seg[-1:]), [], 0, False
                i += len(op)
                if op == close and frame[0] != "case":
                    closed = True
                    i -= 1
                    break
                if op == "(":
                    fn = ""
                    math = s.startswith("(", i) and first in ([], ["for"])
                    if math and s.startswith("(" * 64, i):
                        raise ValueError("nested too deeply")
                    if math and (found := _arithmetic(s, i + 1)):
                        sub, i = found
                    else:
                        values = bool(_ASSIGN.fullmatch(last))
                        if last and not values and re.compile(r"[ \t]*\)").match(s, i):
                            fn = last
                        sub, i = _commands(s, i, ")", docs, values, stop)
                        if math:
                            # bash runs the body of a here-document opened after a `((` that is not arithmetic
                            sub = [[*x[:3], "run"] if x[0] == _DOC else x for x in sub]
                    segs += _scoped(sub)
                elif op == "\n":
                    start = len(segs)
                    if docs:
                        named |= _functions(segs[fresh:])
                    uses: dict[int, str] = {}
                    files = "\n".join(wrote)
                    for delim, tabs, literal, owner in docs:
                        body, i, ended = _heredoc(s, i, delim, tabs, literal, stop)
                        if id(owner) not in uses:
                            head = "".join(_strip(owner)[:1])
                            if (_sourced(owner) and _feeds(owner)) or (
                                fed and owner[0] in _CLOSERS
                            ):
                                use = "source"
                            elif _prose(owner):
                                use = "text"
                            else:
                                use = "kept" if head in _INTO_VARIABLE or head in named else ""
                            uses[id(owner)] = use
                        text = uses[id(owner)]
                        if not ended and text != "source":
                            text = "run"
                        segs.append([_DOC, body, "literal" if literal else "", text, files])
                    if not frame[3]:
                        # the bodies belong to the line that ended, not to the next pipeline
                        frame[1:3] = [len(segs) if at == start else at for at in frame[1:3]]
                    docs, wrote = [], []
                named |= _functions(segs[fresh:])
                fresh = len(segs)
    if close and not closed:
        raise ValueError("unbalanced " + close)
    if docs and outer is not None:
        outer += docs
    # otherwise bash gives the here-document an empty body and runs the lines after `close`
    if word is not None:
        seg.append(word)
    if seg:
        segs[fresh:] = _settle(seg, segs[fresh:])
    if not array:
        _blocks(seg, frames, segs, fn)
    segs += _simple(seg)
    if frames[-1][3]:
        segs[frames[-1][2] :] = _scoped(segs[frames[-1][2] :])
    return segs, i + 1


def _runs(seg: list[str]) -> bool:
    """Whether the command may run text it is given: anything but a known reader."""
    if seg[0] == _DOC:
        return False
    if any(t.startswith("PATH=") for t in seg):
        return True
    name = _strip(seg)[:1]
    # `sudo -s` and the like, with no program after them, start a shell
    return name[0] not in _READERS if name else any(t in _PREFIX for t in seg)


def _rough(text: str) -> list[list[str]]:
    """Commands of text that is not valid shell: whatever starts a line or follows an operator."""
    return [re.findall(r"[^ \t]+", p.strip()) for p in re.split(r"[;&|()`\n]+", text)]


def _closed_lines(text: str, depth: int) -> list[list[str]]:
    """Commands of the lines of text that are valid shell alone: bash runs those before the one that is not."""
    segs: list[list[str]] = []
    for line in text.replace("\\\n", "").split("\n"):
        try:
            segs += _documents(_commands(line)[0], True, depth)
        except ValueError as exc:
            if isinstance(exc, _Unsplit) and kinds(line, loose=True):
                raise
    whole = _whole_commands(text, depth)
    return segs + (_scoped(whole) if _unseen(whole, segs) else [])


def _whole_commands(text: str, depth: int) -> list[list[str]]:
    """Commands of text as bash reads a script: lines are joined until the command they start closes."""
    segs: list[list[str]] = []
    held, spent = "", 0
    for line in text.split("\n"):
        held += line + "\n"
        # only these can close what the lines before left open
        if held != line + "\n" and not re.search(r"[\"'`)}]", line):
            continue
        spent += len(held)
        if spent > 2_000_000:
            if kinds(text, loose=True):
                raise _Unsplit("a quote left open in a long script")
            break
        try:
            segs += _documents(_commands(held)[0], True, depth)
        except _Unsplit:
            if kinds(held, loose=True):
                raise
        except ValueError:
            continue
        held = ""
    return segs


def _unseen(more: list[list[str]], segs: list[list[str]]) -> bool:
    """Whether more has a gated command that segs does not."""
    gated = [
        Counter(tuple(s) for s in part if s[0] in ("cd", "pushd", "popd") or _one(s))
        for part in (more, segs)
    ]
    return bool(gated[0] - gated[1])


@functools.lru_cache(maxsize=None)
def _body(text: str, literal: bool, depth: int) -> list[list[str]]:
    """The commands of a here-document that is run. Cached: an unquoted one is read twice at each level."""
    if depth > 32:
        raise RecursionError
    try:
        sub = _documents(_commands(text)[0], True, depth)
    except ValueError as exc:
        if isinstance(exc, _Unsplit) and kinds(text, loose=True):
            raise
        sub = [p for p in _rough(text) if p]
        lines = _closed_lines(text, depth)
        if _unseen(lines, sub):
            sub = _scoped(lines) + sub
    if not literal:
        # single quotes in the body do not stop the substitutions of an unquoted here-document
        try:
            expanded = _documents(_quoted(text)[1], False, depth)
        except ValueError as exc:
            if isinstance(exc, _Unsplit) and kinds(text, loose=True):
                raise
            return sub
        if _unseen(expanded, sub):
            sub += expanded
    return sub


@functools.lru_cache(maxsize=256)
def _files(names: str) -> tuple[frozenset[str], frozenset[str]]:
    """The files a here-document line writes, one per line of names, and those it appends to."""
    every = names.split("\n") if names else []
    return (
        frozenset(n.removeprefix(">>") for n in every),
        frozenset(n[2:] for n in every if n.startswith(">>")),
    )


def _documents(segs: list[list[str]], run: bool = False, depth: int = 0) -> list[list[str]]:
    """Here-document bodies are text, unless something in the command can run them."""
    run = run or any(map(_runs, segs))
    # text kept in a variable, or given to a function, runs here only if something here runs such text
    feeds = any(s[0] != _DOC and _feeds(s) for s in segs)
    segs = [
        [*s[:3], "source" if feeds else "", *s[4:]] if s[0] == _DOC and s[3] == "kept" else s
        for s in segs
    ]
    out: list[list[str]] = []
    read = {_sourced(s) for s in segs if s[0] != _DOC} - {""}
    # bodies written to a file that `.` reads run where it is read, not where they are written
    held: dict[str, list[list[str]]] = {}
    waiting: list[list[str]] = []
    count = 0
    for seg in segs:
        if seg[0] != _DOC:
            out.append(seg)
            for doc in held.get(_sourced(seg), []) if held else []:
                count += 1
                if count > 64:
                    raise ValueError("too many sourced files")
                out += _body(doc[1], bool(doc[2]), depth + 1)
                waiting = [w for w in waiting if w is not doc]
        elif names := read & _files("".join(seg[4:]))[0]:
            if len(names) > 64:
                raise ValueError("too many sourced files")
            waiting.append(seg)
            for name in names:
                if name not in _files(seg[4])[1]:
                    held[name] = []
                held.setdefault(name, []).append(seg)
        elif seg[3] == "source":
            out += _body(seg[1], bool(seg[2]), depth + 1)
        elif seg[3] == "run" or (run and not seg[3]):
            out += _scoped(_body(seg[1], bool(seg[2]), depth + 1))
        elif not seg[2]:
            out += _documents(_quoted(seg[1])[1], False, depth)
    for doc in waiting:
        out += _scoped(_body(doc[1], bool(doc[2]), depth + 1))
    return out


@functools.lru_cache(maxsize=8)
def _parsed(command: str) -> tuple[list[list[str]], ValueError | None]:
    if _MARKS.search(command):
        return [], ValueError("private-use characters")
    try:
        return _uncalled(_documents(_commands(command)[0]), command), None
    except RecursionError:
        return [], ValueError("nested too deeply")
    except ValueError as exc:
        return [], exc
    finally:
        # unbounded while one command is read: an eviction would read nested text again at every level
        for cached in (_arithmetic, _read_once, _body):
            cached.cache_clear()


def _parse(command: str) -> list[list[str]]:
    segs, error = _parsed(command)
    if error:
        raise type(error)(str(error))
    return segs


def _segments(command: str) -> list[list[str]]:
    try:
        return [[t.translate(_BACK) for t in s] for s in _parse(command)]
    except ValueError:
        return []


def _writes(seg: list[str]) -> bool:
    return any(
        t in ("-f", "-F", "--field", "--raw-field", "--input")
        or re.match(r"^-[fF]\S", t)
        or t.startswith(("--field=", "--raw-field=", "--input="))
        or (t in ("-X", "--method") and i + 1 < len(seg) and seg[i + 1].upper() != "GET")
        or re.match(r"^(?:-X=?|--method=)(?!GET$)\w+$", t)
        for i, t in enumerate(seg)
    )


def _sub_first(seg: list[str], at: int) -> list[str]:
    """Options before the subcommand moved right after it, in order: the last one given wins.

    Like cobra, only `-X` and `--long` take the next word; `-XPUT` and `--long=v` do not.
    """
    i = at
    while i < len(seg) and seg[i].startswith("-"):
        glued = "=" in seg[i] or (not seg[i].startswith("--") and len(seg[i]) > 2)
        i += 1 if glued else 2
    return [*seg[:at], seg[i], *seg[at:i], *seg[i + 1 :]] if i < len(seg) else seg


def _verb(seg: list[str]) -> list[str]:
    seg = _sub_first(seg, 1)
    if seg[1:2] != ["api"]:
        seg = _sub_first(seg, 2)
        if seg[2:3] == ["new"]:  # the alias gh and glab give to create
            seg = [*seg[:2], "create", *seg[3:]]
    return seg


def _pr_verb(seg: list[str]) -> bool:
    return seg[1:2] == ["pr"] and "".join(seg[2:3]) in _PR


def _gh(seg: list[str]) -> tuple[list[str], str]:
    """gh with its subcommand first; for `pr merge|create`, also the repo named and `--long=value`."""
    given, seg = seg, _verb(seg)
    if not _pr_verb(seg):
        # `gh pr $F merge 5` merges when the variable is empty or holds flags
        plain = _verb([t for t in given if not _LIVE.search(t)])
        if _pr_verb(plain):
            seg = [*plain[:3], *(t for t in given if _LIVE.search(t)), *plain[3:]]
    valued = _PR_VALUED.get(seg[2]) if seg[1:2] == ["pr"] and len(seg) > 2 else None
    if not valued:
        return seg, ""
    out, repo, args = seg[:3], "", iter(seg[3:])
    for t in args:
        long, value = "", ""
        if t == "--":
            out += [t, *args]
        elif t.startswith("--"):
            name, eq, value = t[2:].partition("=")
            if name in valued.values():
                long, value = name, value if eq else next(args, "")
            else:
                out.append(t)
        elif t.startswith("-"):
            for at, c in enumerate(t[1:], 2):
                if c in valued:
                    # like pflag, `-b=x` is x but `-b=` is a literal `=`
                    glued = t[at + 1 :] if t[at : at + 1] == "=" and t[at + 1 :] else t[at:]
                    long, value = valued[c], glued or next(args, "")
                    break
                if c == "=":
                    break
                out.append("-" + c)
        else:
            out.append(t)
        if long == "repo":
            repo = value
        elif long:
            out.append(f"--{long}={value}")
    return out, repo


def _strip(seg: list[str]) -> list[str]:
    """The command without what may stand before its program."""
    return seg[_skip(seg) :]


def _skip(seg: list[str], i: int = 0) -> int:
    """The index of the program of the command that starts at seg[i]."""
    while i < len(seg) and (to := _step(seg, i)) > i:
        i = to
    return min(i, len(seg))


def _step(seg: list[str], i: int) -> int:
    """The index after what stands before the program at seg[i]; i when that is the program."""
    head = seg[i]
    if posixpath.basename(head) in _PREFIX:
        head = posixpath.basename(head)
    if head[:1] in tuple("<>&|") and set(head) <= set("<>&|"):
        return i + 2
    if head in _KEYWORDS or _ASSIGN.match(head):
        return i + 1
    if head == "function":
        return i + 2
    if head == "coproc":
        return i + (2 if _named(seg[i : i + 3]) else 1)
    if head not in _PREFIX:
        return i
    i += 1
    while i < len(seg) and seg[i].startswith("-") and seg[i] != "--":
        flag = seg[i]
        i += 1
        at = next((n for n, c in enumerate(flag) if n and c in _PREFIX[head]), 0)
        short = not flag.startswith("--") and at and at == len(flag) - 1
        # getopt takes any unambiguous start of a long option; a lone `-` is `env -i`
        long = flag != "-" and any(o.startswith(flag) for o in _PREFIX_LONG.get(head, ()))
        if short or long:
            i += 1
    if seg[i : i + 1] == ["--"]:
        i += 1
    return i + (head in _PREFIX_OPERAND)


def _resume(seg: list[str], i: int) -> int:
    """Where the next `_skip` of a seg still being read may start, so that no word is walked twice."""
    while i < len(seg) and (to := _step(seg, i)) > i:
        # the words still to come may be options of a prefix, or show that `coproc` has a name
        if seg[i] == "coproc":
            settled = i + 3 <= len(seg)
        elif posixpath.basename(seg[i]) in _PREFIX:
            settled = to < len(seg)
            # these options are walked again for each word that follows
            if to - i > 200:
                raise ValueError("too many options before a program")
        else:
            settled = to <= len(seg)
        if not settled:
            break
        i = to
    return i


def _words(seg: list[str]) -> list[str]:
    """seg without its redirections: bash takes them, and their targets, out of the arguments."""
    out, rest = [], iter(seg)
    for t in rest:
        if t[:1] in tuple("<>&|") and set(t) <= set("<>&|"):
            next(rest, None)
        else:
            out.append(t)
    return out


def _typed(seg: list[str]) -> list[str]:
    """seg with its literal characters back and a `$` for each expansion."""
    return [_EMPTY.sub("$", t).translate(_BACK) for t in seg]


def _api(seg: list[str]) -> tuple[str, bool, list[str], bool, str]:
    """A `gh api` call: endpoint without its host, whether it writes, fields, --input, method."""
    endpoint, method, body = "", "", False
    fields: list[str] = []
    args = iter(seg[2:])
    for t in args:
        if t.startswith("--"):
            long, eq, value = t[2:].partition("=")
            name = _API_VALUED.get(long)
            if name and not eq:
                value = next(args, "")
        elif t.startswith("-"):
            m = re.match(r"-[^XfFHqtpR]*([XfFHqtpR])(?:=(?=.))?(.*)", t, re.S)
            name, value = (m.group(1), m.group(2) or next(args, "")) if m else (None, "")
        else:
            endpoint = endpoint or re.sub(r"(?i)^(?:https?://[^/]+/(?:api/v3/)?|/)", "", t)
            continue
        if name == "X":
            method = value.upper()
        elif name in ("f", "F"):
            fields.append(value)
        elif name == "input":
            body = True
    writes = method != "GET" if method else body or bool(fields)
    return endpoint, writes, fields, body, method


def _api_merge(seg: list[str]) -> str | None:
    """The endpoint of a `gh api` call that merges a PR."""
    if seg[1:2] != ["api"]:
        return None
    endpoint, writes, fields, _, _ = _api(_typed(seg))
    if endpoint.rstrip("/").split("/")[-1] == "graphql":
        query = next((f[len("query=") :] for f in reversed(fields) if f.startswith("query=")), "")
        texts = [_GRAPHQL_TEXT.sub(" ", query)]
        # the text inside `$(...)` is searched whole: its quotes belong to the shell, not to GraphQL
        given = _api(seg)[2]
        # a field whose name holds an expansion may be the query
        texts += [f.translate(_BACK) for f in given if _LIVE.search(f.partition("=")[0])]
        raw = next((f for f in reversed(given) if f.startswith("query=")), "")
        # a plain `$x` or `${x}` prints no text of this command
        if _LIVE.search(re.sub(r"\$(?:\w+|\{\w+\})", "", raw)):
            texts.append(raw.translate(_BACK))
        mutations = (re.search(r"\bmutation\b.*", t, re.S) for t in texts)
        return endpoint if any(m and _MERGE_QUERY.search(m.group()) for m in mutations) else None
    return endpoint if writes and _MERGE_PATH.search(endpoint) else None


def _one(seg: list[str]) -> str | None:
    seg = _strip(seg)
    if len(seg) < 2:
        return None
    if posixpath.basename(seg[0]) == "gh":
        seg = _gh(_words(seg))[0]
        if len(seg) < 2:
            return None
        if seg[1] == "pr" and len(seg) > 2 and seg[2] in _PR:
            return "pr"
        if _api_merge(seg):
            return "pr"
        if (
            seg[1] == "api"
            and any("/statuses/" in t for t in seg)
            and (_writes(seg) or _api(seg)[1])
        ):
            return "status"
        return None
    if posixpath.basename(seg[0]) != "git":
        return None
    seg = _words(seg)
    i = 1
    while i < len(seg) and seg[i].startswith("-"):
        i += 2 if seg[i] in _GIT_ARG else 1
    sub = seg[i] if i < len(seg) else ""
    return "commit" if sub in ("commit", "hermes-commit") else "push" if sub == "push" else None


def _kinds(segs: list[list[str]]) -> list[str]:
    return list(dict.fromkeys(k for k in map(_one, segs) if k))


def _mentions(text: str, words: tuple[str, ...]) -> bool:
    at = 0
    for word in words:
        m = re.compile(rf"\b{word}\b").search(text, at)
        if not m:
            return False
        at = m.end()
    return True


def _unquoted(command: str) -> str:
    bare = _ANSI_QUOTED.sub(lambda m: _ESCAPE.sub(_ansi, m[1]), command)
    return re.sub(r"\\\n|\$(?=['\"])|['\"\\]", "", bare)


def kinds(command: str, loose: bool = False) -> list[str]:
    if not loose:
        try:
            return _kinds(_parse(command))
        except ValueError:
            pass
    bare = _unquoted(command)
    found = [k for k, words in _LOOSE if any(_mentions(c, words) for c in (command, bare))]
    found = list(dict.fromkeys(found))
    # one search per line: `/statuses/.*` would start again at each `/statuses/`
    signs = any(
        _signed_rx().search(line.partition("/statuses/")[2])
        for c in (command, bare)
        for line in c.split("\n")
    )
    return found + ["status"] * signs


def _lines(text: str) -> list[list[str]]:
    """Commands of text whose quoting does not close: line by line, roughly where a line fails too."""
    segs = []
    for line in text.replace("\\\n", "").split("\n"):
        try:
            segs += _parse(line)
        except _Unsplit:
            raise
        except ValueError:
            segs += _rough(line)
    return segs


def typed_kinds(text: str) -> list[str]:
    """What is typed into a running program may be prose, so only a command position counts."""
    try:
        try:
            return _kinds(_parse(text))
        except _Unsplit:
            raise
        except ValueError:
            return _kinds(_lines(text))
    except _Unsplit:
        return kinds(text, loose=True)


def unread_query(command: str) -> bool:
    """A `gh api graphql` call whose query is in a file or stdin, so a merge in it is not seen."""
    try:
        _parse(command)
    except ValueError:
        # bash runs the lines before the one it cannot read
        bare = _unquoted(command)
        return any(
            _mentions(t, ("gh", "api", "graphql")) and re.search("query=@|--input", t)
            for t in (bare, _EMPTY.sub("", re.sub(r"\$\([^()]*\)|`[^`]*`", "", bare)))
        )
    parsed = _parse(command)
    # an expansion inside a word may print nothing: `query=$x@q.gql`
    for raw in _segments(command) + [
        [_EMPTY.sub("", t) for t in s if not _blank(t)] for s in parsed
    ]:
        seg = _strip([t.translate(_BACK) for t in raw])
        if not seg or posixpath.basename(seg[0]) != "gh":
            continue
        if (seg := _gh(seg)[0])[1:2] != ["api"]:
            continue
        endpoint, _, fields, body, _ = _api(seg)
        if endpoint.rstrip("/").split("/")[-1] == "graphql" and (
            body or any(f.startswith("query=@") for f in fields)
        ):
            return True
    # `{-F,query=@q.gql}` becomes several arguments; only `parsed` still tells a quoted brace apart
    for raw in parsed:
        # neither `$(...)` nor gh's own `{owner}` is a brace list
        words = [re.sub(r"\{\w+\}", "", _EMPTY.sub("", t)) for t in raw]
        seg = _strip([t.translate(_BACK) for t in raw])
        if not seg or posixpath.basename(seg[0]) != "gh":
            continue
        # `gh >log $x api`, `gh --hostname $h api`: an expansion may print nothing or be a value
        plain = [t.translate(_BACK) for t in _words(_strip(raw)) if not _LIVE.search(t)]
        subs = ["".join(_gh(p)[0][1:2]) for p in (_words(seg), plain)]
        if (
            any(sub == "api" or _BRACES.search(sub) for sub in subs)
            and any("graphql" in t for t in seg)
            and any(_BRACES.search(t) for t in words)
        ):
            return True
    return False


_UNKNOWN = "\0"  # stands for a value only known when the code runs


def code_commands(code: str) -> list[str]:
    """Shell commands inside Python: each string and list, whole, with `_UNKNOWN` for what is not literal.

    Unless a whole literal text is a gated command, its parts are read on their own too.
    """
    # shortcut: a command held in a variable is not seen; upgrade by gating the subprocess layer
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return []
    covered: set[int] = set()

    def leaves(node: ast.AST) -> list[ast.AST]:
        out, todo = [], [node]
        while todo:  # a loop, because a long `+` chain is as deep as it is long
            n = todo.pop()
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                inner = [n.left, n.right]
            elif isinstance(n, ast.JoinedStr):
                inner = n.values
            else:
                out.append(n)
                continue
            covered.add(id(n))
            todo += reversed(inner)
        return out

    def text(parts: list[ast.AST]) -> str:
        return "".join(
            p.value if isinstance(p, ast.Constant) and isinstance(p.value, str) else _UNKNOWN
            for p in parts
        )

    texts = []
    for node in ast.walk(tree):  # parents come before their parts
        if id(node) in covered or not isinstance(
            node, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.List, ast.Tuple)
        ):
            continue
        parts = leaves(node)
        if any(isinstance(p, (ast.List, ast.Tuple)) for p in parts):
            words: list[str] = []
            for p in parts:
                if isinstance(p, (ast.List, ast.Tuple)):
                    words += [text(leaves(e)) for e in p.elts]
                    covered.difference_update(id(e) for e in p.elts)  # each may be a command
                else:
                    words.append(_UNKNOWN)
            # [*prefix, "gh", ...]
            start = next((i for i, w in enumerate(words) if w != _UNKNOWN), len(words))
            got = shlex.join(words[start:])
        else:
            got = text(parts)
        # parsing every text of a large data literal would outlast the hook limit
        if not re.search("git|gh", re.sub(r"\\\n|[\\'\"]", "", got)):
            continue
        if _UNKNOWN not in got and typed_kinds(got):
            covered.update(id(p) for p in parts)
        texts.append(got)
    return texts


def code_kinds(code: str) -> list[str]:
    try:
        ast.parse(code)
    except (SyntaxError, ValueError):
        return kinds(code, loose=True)
    out: list[str] = []
    for t in code_commands(code):
        for k in typed_kinds(t):
            if k not in out:
                out.append(k)
    return out


def kind(command: str) -> str | None:
    got = kinds(command)
    return got[0] if got else None


def where(command: str, cwd: str, kind: str) -> list[str]:
    """Each directory a gated part of a shell command runs in: `cd` before it, then `git -C`.

    All of them, because the first may be text in a note and not the command that runs."""
    here, last, outer = cwd, cwd, []
    found: dict[str, None] = {}
    stack: tuple[str, ...] = ()
    home = "~"
    segs = _segments(command)
    # a loop, a function, a trap or a script file may run an earlier `cd` after a later HOME
    late = re.search(r"\b(?:for|while|until|select|function|trap)\b|\(\s*\)|<<", command)
    sets = re.compile(r"(?:^|,|(?<!\$)\{)HOME(?:[]+=[,}{$`]|$)")
    if late and any(sets.search(t) for seg in segs for t in seg):
        home = "$HOME"
    for seg in segs:
        # once HOME may be set, only the shell knows where a bare `cd` goes
        if any(re.search(r"(?<!\$)(?<!\$\{)\bHOME\b", t) for t in seg):
            home = "$HOME"
        # `env cd x` and the like run in another process and leave the shell where it was
        moves = not any(
            posixpath.basename(t) in _PREFIX and t not in _IN_SHELL
            for t in seg[: -len(_strip(seg)) or None]
        )
        seg = _strip(seg)
        if seg == ["("]:
            outer.append((here, last, stack))
        elif seg == [")"] and outer:
            here, last, stack = outer.pop()
        elif seg[:1] in (["cd"], ["pushd"], ["popd"]) and not moves:
            continue
        elif seg[:1] in (["cd"], ["pushd"]):
            args = [
                a
                for before, a in zip(seg, seg[1:])
                if not any(t and set(t) <= set("<>&|") for t in (before, a))
            ]
            path = next((a for a in args if a == "-" or not a.startswith("-")), None)
            if seg[0] == "pushd" and (path is None or "-n" in args):
                continue
            path = home if path is None else path
            if seg[0] == "pushd":
                stack += (here,)
            to = last if path == "-" else _join(here, path)
            # git cannot run in a folder whose path is longer than PATH_MAX
            here, last = to if len(to) <= 4096 else here, here
        elif seg[:1] == ["popd"] and stack:
            n = next((a for a in seg[1:] if re.fullmatch(r"[+-]\d+", a)), "+0")
            # entry 0 is the current folder, and the last one is the oldest
            at = int(n) if n[0] == "+" else len(stack) + int(n)
            if at == 0 and "-n" not in seg:
                here, last, stack = stack[-1], here, stack[:-1]
            elif 0 <= at <= len(stack):
                cut = len(stack) - max(at, 1)
                stack = stack[:cut] + stack[cut + 1 :]
        elif _one(seg) == kind:
            seg = _words(seg)
            i, at = 1, here
            while posixpath.basename(seg[0]) == "git" and i < len(seg) and seg[i].startswith("-"):
                if seg[i] == "-C" and i + 1 < len(seg):
                    at = _join(at, seg[i + 1])
                i += 2 if seg[i] in _GIT_ARG else 1
            found[at] = None
    return list(found) or [here]


def _join(here: str, path: str) -> str:
    # `~` is the terminal home, not a folder under `here`; the caller resolves it on the terminal
    to = path if path == "~" or path.startswith("~/") else posixpath.join(here, path)
    # `$D/..` is not `here`, so what the shell expands stays in the path for the caller to refuse
    if re.search(r"[$`*?\[{]|(?:^|/)~[^/]", to):
        return to
    flat = posixpath.normpath(to)
    # `~/..` is above the home, which only the terminal knows
    return to if to[0] == "~" and flat[0] != "~" else flat


def signed(text: Any) -> str | None:
    return sign_message() if isinstance(text, str) and _signed_rx().search(text) else None


def _hosts(seg: list[str]) -> list[str]:
    """Hosts a `gh api` call names, in `--hostname` or in the URL of the endpoint."""
    named = [v for t, v in zip(seg, seg[1:]) if t == "--hostname"]
    named += [t.partition("=")[2] for t in seg if t.startswith("--hostname=")]
    urls = (re.match(r"(?i)https?://([^/]+)/.*/pulls/", t) for t in seg)
    return named + [m.group(1) for m in urls if m]


def code_pr(command: str) -> None:
    """Refuse a PR command that cannot be checked by reading the code that builds it."""
    for seg in _parse(command):
        if _one(seg) != "pr":
            continue
        seg, repo = _gh(_words(_strip(seg)))
        if seg[1] == "api" or seg[2] == "merge":
            raise ValueError(
                "code can change a merge command before running it, so its PR cannot be checked; "
                "run the merge in the terminal"
            )
        checked = ("--base=", "--head=", "--body-file=")
        if _UNKNOWN in repo or any(
            _UNKNOWN in (t if t.startswith(checked) else t.split("=", 1)[0]) for t in seg[3:]
        ):
            raise ValueError(
                "this code sets the repo, branch, body file or an option of the PR with a variable; "
                "write it as a literal, or run the command in the terminal"
            )


def _prs(command: str) -> list[list[str]]:
    try:
        return [_words(_strip(s)) for s in _parse(command) if _one(s) == "pr"]
    except ValueError:
        return []


def _pr_args(command: str) -> dict[str, Any]:
    """What the one `gh pr create/merge` names, with the literal characters still swapped."""
    outside: list[str] = []  # words that can change which PR gh reads
    calls = []
    fed = False
    for s in _parse(command):
        if _one(s) == "pr":
            bare = _strip(s)
            before = s[: len(s) - len(bare)]
            outside += before
            fed |= any(posixpath.basename(t) == "xargs" for t in before)
            calls.append(_words(bare))
        else:
            outside += s
    if len(calls) > 1:
        raise ValueError("this command creates or merges more than one PR; run one per call")
    words = calls[0] if calls else []
    split = fed or any(_SPLIT in t or _MANY.search(t) or _BRACES.search(t) for t in words)
    seg, repo = _gh([t.replace(_SPLIT, "") for t in words])
    api = _api_merge(seg)
    hosts = []
    if api:
        hosts = _hosts(_typed(seg))
        target = _MERGE_TARGET.match(api)
        if target:
            # gh fills {owner}/{repo} from the current folder, as an empty repo does here
            repo = "" if target["repo"][0] in "{:" else target["repo"]
            seg = ["gh", "pr", "merge", target["number"]]
    merge = bool(api) or seg[2:3] == ["merge"]
    plain: list[str] = []
    got: dict[str, str] = {}
    rest = iter(seg[3:])
    for t in rest:  # `_gh` wrote every value as `--long=value`
        if t == "--":
            plain += rest
        elif t.startswith("-"):
            name, _, value = t.partition("=")
            got[name] = value
            # a quoted expansion can still be the option itself: `-d"$X"`, `"--$X"`
            split |= bool(_LIVE.search(name))
        else:
            plain.append(t)
    if not _LIVE.search(repo):
        repo = re.sub(r"(?i)^https?://", "", repo)
        if repo.count("/") > 1:  # [HOST/]OWNER/REPO
            host, repo = repo.split("/", 1)
            hosts.append(host)
    if merge and not api and plain and re.match(r"(?i)https?:", plain[0]):
        # gh takes the repo from the URL, not from -R
        named = _PR_URL.match(plain[0])
        if not named:
            raise ValueError(
                "this PR URL cannot be read; use `gh pr merge <number> -R <owner/repo>`"
            )
        hosts.append(named["host"])
        repo, plain[0] = named["repo"], named["number"]
    # the verdicts are read from the default host, where the same repo and number is another PR
    if any(
        h.lower().removesuffix(":443") not in ("github.com", "api.github.com") for h in hosts
    ) or (calls and any(re.search(r"\bGH_HOST\b(?!=(?:github\.com)?$)", t) for t in outside)):
        raise ValueError(
            "this command names a host other than github.com, or sets GH_HOST; "
            "its verdicts are not read"
        )
    if calls and not repo and any(re.search(r"\bGH_REPO\b", t) for t in outside):
        raise ValueError(
            "this command sets GH_REPO, which may not reach gh; name the repo with `-R <owner/repo>`"
        )
    if api and not target:
        raise ValueError(
            "this API merge does not name a literal repo and PR; "
            "use `gh pr merge <number> -R <owner/repo>`"
        )
    # the merge commit body is not where a PR announces its pending items
    read = {} if merge else got
    return {
        "merge": merge,
        "base": read.get("--base", ""),
        "head": read.get("--head", ""),
        "number": plain[0] if merge and plain else "",
        "extra": " ".join(plain[1:] if merge else plain),
        "split": split,
        "repo": repo,
        "body": read.get("--body"),
        "body_file": read.get("--body-file"),
        "template": read.get("--template"),
        "fill": any(
            read.get(f, "false").lower() not in ("false", "f", "0")
            for f in ("--fill", "-f", "--fill-first", "--fill-verbose")
        ),
    }


# shortcut: a --body with $(...) or with text around $VAR is read as typed; upgrade by checking in a gh wrapper
_ONLY_VARS = re.compile(r"\s*(?:\$(?:\w+|[@*]|\{(?:[^{}]|\{[^{}]*\})*\})\s*)+")


def _unexpanded(args: dict[str, Any]) -> str | None:
    """The first argument this gate reads whose value only exists after the shell expands it."""
    for name in ("repo", "number", "base", "head", "body_file", "template"):
        if re.search(r"[$`]", args[name] or ""):
            return "the PR number" if name == "number" else "--" + name.replace("_", "-")
    if _ONLY_VARS.fullmatch(args["body"] or ""):
        return "--body"
    # `gh pr merge 5 $F`: the variable may hold flags
    if args["split"] or re.search(r"[$`]", args["extra"]) or (args["merge"] and args["extra"]):
        return "an unquoted or extra argument"
    return None


_VALUED = {
    "--message",
    "--file",
    "--author",
    "--date",
    "--template",
    "--fixup",
    "--squash",
    "--cleanup",
    "--trailer",
    "--reuse-message",
    "--reedit-message",
}


_FROM_DISK = ("--all", "--patch", "--interactive", "--pathspec-from-file")
_STAGES = {"add", "stage", "update-index"}
_LATE = {"for", "while", "until", "select", "function"}


def _takes_files(args: list[str]) -> bool:
    """Whether `git commit` with args takes files from the working tree, staged or not."""
    rest = iter(args)
    for t in rest:
        # git takes the start of a long option too; `--` matches them all
        if not t.startswith("-") or (
            t.startswith("--") and any(o.startswith(t.split("=")[0]) for o in _FROM_DISK)
        ):
            return True
        # the shell may turn an expansion into any option
        if t.startswith("--"):
            if re.search(r"[$`]", t.split("=")[0]):
                return True
            if t in _VALUED:
                next(rest, None)
            continue
        for i, c in enumerate(t[1:], 2):
            if c in "ap$`":
                return True
            if c in "mFCctSu":
                # the rest of the group is the value; -S and -u never take the next word
                if i == len(t) and c not in "Su":
                    next(rest, None)
                break
    return False


def _wide(command: str) -> str:
    """`git add` before the commit, or `commit -a`, stages after this hook runs: read the working tree too."""
    added = wide = ""
    parsed = _parsed(command)[0]
    # a loop, a function or a trap may run a commit after an `add` written below it
    late = bool(re.search(r"(?:^|[;&|\n{(])[ \t]*trap\s", command)) or any(
        (s[0] == "(" and len(s) > 1) or not _LATE.isdisjoint(s[: _skip(s) + 1]) for s in parsed
    )
    seen = False
    groups: list[bool] = []
    for raw in parsed:
        if raw[0] == "(":
            groups.append(seen)
        elif raw[0] == ")" and groups:
            groups.pop()
        # redirections go first: once translated back, a quoted `>` looks like one
        seg = [t.translate(_BACK) for t in _words(_strip(raw))]
        if seg and posixpath.basename(seg[0]) == "git" and not _STAGES.isdisjoint(seg):
            added = "add"
            # a substitution in a redirection is listed after its command, but bash runs it before
            if seen and (late or any(groups)):
                wide = "add"
        if _one(seg) == "commit":
            seen = True
            rest = seg[next(i for i, t in enumerate(seg) if t in ("commit", "hermes-commit")) + 1 :]
            wide = added or wide or ("all" if _takes_files(rest) else "")
    return wide


def _remote(
    run: project.Runner, found: project.Project, mode: str, command: str, cwd: str | None = None
) -> dict[str, Any]:
    extra: dict[str, Any] = {"wide": _wide(command)} if mode == "commit" else {}
    if mode == "pr":
        extra = {
            k: v.translate(_BACK) if isinstance(v, str) else v for k, v in _pr_args(command).items()
        }
    args = {
        "root": found.root,
        "mode": mode,
        "agent": found.agent_dir,
        "cwd": cwd or found.root,
        "signers": list(signers()),
        **extra,
    }
    program = base64.b64encode(
        (project.remote_prelude() + f"AGENTS = {list(project.agent_dirs())!r}\n" + _REMOTE).encode()
    ).decode()
    code, out = run(
        f"cd {shlex.quote(found.root)} && {project.PYTHON} -c \"import sys; sys.path[:]=filter(None,sys.path); import base64; exec(base64.b64decode('{program}').decode())\" "
        f"{shlex.quote(json.dumps(args))}",
        project.TIMEOUT,
    )
    if code:
        # a traceback names its cause on the last line
        raise project.ProjectError(f"exit code {code}: {(out or '').strip()[-200:]}")
    line = next(l for l in (out or "").splitlines() if l.startswith("REGULA-GATE "))
    return json.loads(line[len("REGULA-GATE ") :])


def _doc(path: str) -> bool:
    return path.endswith((".md", ".mdx", ".rst"))


def _globs(text: str | None) -> list[str]:
    return [
        g
        for m in re.finditer(r"(?m)^\s*`?gate:\s*(.+?)`?\s*$", text or "")
        for g in m.group(1).split()
    ]


def _pr(data: dict[str, Any]) -> str | None:
    files, sha, seen = data["files"], data["sha"], data["statuses"]
    said = PENDING_BODY.search(data.get("body") or "")
    if said and not data.get("booked"):
        return (
            f"regula: PR blocked: the body names a pending item ({said.group(0)!r}) and this PR adds no "
            f"{LEDGER_LINE} line to the ledger (pending.md in docs/ or the agent folder). Record it with "
            "its card first, or drop the wording if nothing is pending."
        )
    if all(_doc(f) for f in files):
        return None
    review, acceptance = signers()
    need = [review]
    globs = _globs(data.get("homolog"))
    if not globs or any(fnmatch.fnmatch(f, g) for f in files for g in globs):
        need.append(acceptance)
    missing = [f"{c} ({seen.get(c, 'missing')})" for c in need if seen.get(c) != "success"]
    if not missing:
        return None
    old = data.get("inherited")
    if old and all(
        seen.get(c) == "success" or (c not in seen and old["statuses"].get(c) == "success")
        for c in need
    ):
        if any(MARK.search(l) for l in old["added"]):
            return (
                f"regula: PR blocked: commit {sha[:7]} adds a `shortcut:` comment after the verdicts on "
                f"{old['sha'][:7]}; a comment can change what reviewers accepted, so ask for new verdicts."
            )
        if old["changed"]:
            return (
                f"regula: PR blocked: commit {sha[:7]} lacks {', '.join(missing)}. The verdicts on "
                f"{old['sha'][:7]} do not carry over: {old['changed']} changed after it in a way the "
                "layout-only check cannot rule out; ask for new verdicts."
            )
        return None
    return (
        f"regula: PR blocked: commit {sha[:7]} lacks {', '.join(missing)}. The reviewer and the "
        "acceptance tester sign the head commit; a new commit needs new verdicts."
    )


def _added(diff: str) -> dict[str, list[str]]:
    files: dict[str, list[str]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif current and line.startswith("+"):
            files.setdefault(current, []).append(line[1:])
    return files


def _ledger(mode: str, data: dict[str, Any], whole: bool = False) -> str | None:
    """whole: the diff may start at the first commit, since what the remote has is unknown."""
    added = _added(data["diff"])
    ledger = data.get("ledger")
    marks = [
        (f, m.group(1))
        for f, lines in added.items()
        if f != ledger
        for l in lines
        if (m := MARK.search(l))
    ]
    if not marks:
        return None
    if ledger is None:
        own = project.own_dir()
        kind = project.ownership(data["origin"])
        if kind == "third-party":
            if data.get("shared"):
                own = f"{data['shared']}/{own}"
            return (
                f"regula: {mode} blocked: a shortcut needs a ledger line and this repo has none; create "
                f"{own}/pending.md with the line and add {own}/ to .git/info/exclude (never .gitignore)"
            )
        if kind == "personal":
            return (
                f"regula: {mode} blocked: a shortcut needs a ledger line and this repo has none; ask the user "
                f"once whether docs/pending.md or {own}/pending.md, then create it with the line"
            )
        return (
            f"regula: {mode} blocked: a shortcut needs a ledger line and this work repo has no ledger; "
            "ask the user before creating docs/pending.md"
        )
    text = data.get("ledger_text")
    lines = text.splitlines() if text is not None else added.get(ledger, [])
    need = Counter(f for f, _ in marks)
    if whole:
        # the diff also holds lines pushed long ago, which must not cover a new shortcut
        lines = [l for l in lines if l.startswith("- [ ]")]
    else:
        need = dict.fromkeys(need, 1)
    loose = sorted(
        f
        for f, n in need.items()
        if sum(bool(re.search(rf"(?<![\w/.]){re.escape(f)}:", l)) for l in lines) < n
    )
    if loose:
        lack = "has fewer open lines than shortcuts" if whole else "has no line"
        return (
            f"regula: {mode} blocked: shortcut in {', '.join(loose)} {lack} in {data.get('ledger_path') or ledger}; add "
            f"{LEDGER_LINE} in the same commit"
        )
    bare = sorted({f for f, text in marks if BARE.match(text.strip())})
    if mode == "push" and bare:
        return (
            f"regula: push blocked: {', '.join(bare)} has only `shortcut: [t_…]`; write "
            "`shortcut: <limit>, <trigger>` before pushing"
        )
    return None


def check(
    kind: str, command: str, run: project.Runner, found: project.Project, cwd: str | None = None
) -> str | None:
    if kind == "status":
        # a context read from a file (--input, -F context=@f) cannot be checked here
        unread = re.search(r"--input\b|\bcontext=['\"]?[@$`]", command) or not re.search(
            r"context=", command
        )
        return sign_message() if unread or _signed_rx(r"context=['\"]?").search(command) else None
    if kind == "pr" and len(_prs(command)) > 1:
        return (
            "regula: PR blocked: the command has more than one `gh pr create/merge` and this check reads "
            "one; run them one at a time, and write a file that mentions them in a separate command"
        )
    if kind == "pr" and any(_gh(s)[0][2] == "revert" for s in _prs(command)):
        return (
            "regula: PR blocked: gh pr revert opens a PR from a new commit that has no verdicts; run "
            "git revert in a branch and open the PR with gh pr create"
        )
    try:
        arg = _unexpanded(_pr_args(command)) if kind == "pr" else None
    except ValueError as exc:
        return f"regula: PR blocked: {exc}"
    if arg:
        return (
            f"regula: PR blocked: {arg} holds a shell variable or substitution, and this check reads the "
            "command before the shell expands it; write the literal value"
            + (", or quote the variable if it is a flag's value" if "unquoted" in arg else "")
            + (", or put the text in a file and pass --body-file" if arg == "--body" else "")
        )
    try:
        data = _remote(run, found, kind, command, cwd)
    except Exception as exc:
        return f"{INFRA} ({type(exc).__name__}: {exc})"
    if "error" in data:
        return f"{INFRA} ({data['error']})"
    if "tips" in data:
        found_in = (_ledger(kind, {**data, **tip}, whole=True) for tip in data["tips"])
        return next(filter(None, found_in), None)
    return _pr(data) if kind == "pr" else _ledger(kind, data)


def unreadable(command: str) -> str | None:
    """The refusal for a gated command whose quoting this gate cannot follow."""
    try:
        _parse(command)
    except ValueError as exc:
        return (
            f"regula: blocked: this check could not read the command ({exc}), so it cannot tell which PR "
            "or folder it acts on; run the gh or git command alone, with simpler quoting"
        )
    return None
