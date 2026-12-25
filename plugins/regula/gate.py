from __future__ import annotations

import ast
import base64
import fnmatch
import json
import posixpath
import re
import shlex
from typing import Any

try:
    from . import project
except ImportError:
    import project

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
_PREFIX = {
    "sudo",
    "env",
    "command",
    "exec",
    "time",
    "nohup",
    "xargs",
    "nice",
    "ionice",
    "timeout",
    "stdbuf",
    "doas",
    "then",
    "do",
    "else",
    "elif",
    "if",
    "while",
    "until",
    "!",
    "{",
    "}",
}
# options of those prefixes that take a value (`sudo -u x`, `timeout -s KILL`, `nice -n 5`, `xargs -n1` needs none)
_PREFIX_ARG = {
    "-u",
    "-g",
    "-C",
    "-h",
    "-p",
    "-r",
    "-t",
    "-s",
    "-k",
    "-n",
    "-c",
    "-I",
    "-L",
    "-P",
    "-d",
    "-E",
    "-a",
    "-i",
    "-o",
    "-e",
    "--user",
    "--group",
    "--signal",
    "--kill-after",
    "--adjustment",
    "--max-args",
}
_SHELLS = {"bash", "sh", "zsh", "dash"}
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
_GIT_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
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
# used only when execute_code is not valid Python
_LOOSE = (
    ("pr", re.compile(r"\bgh\W+(?:pr\W+(?:create|merge)|api\b.*/pulls/[^/\s]+/merge)\b")),
    ("commit", re.compile(r"\bgit\W+(?:-C\W+\S+\W+)?(?:hermes-)?commit\b")),
    ("push", re.compile(r"\bgit\W+(?:-C\W+\S+\W+)?push\b")),
)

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
    # safe.directory reads a trailing /* as every repository under the folder
    if not root.endswith("/*"):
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
def ledger():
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
        new = sh("git", "rev-list", "--reverse", "HEAD", "--not", "--remotes=origin").split()
        parent = run("git", "rev-parse", "-q", "--verify", new[0] + "^")[1] if new else ""
        # nothing on any remote yet (new repo): diff the whole history against the empty tree
        base = parent or sh("git", "hash-object", "-t", "tree", "/dev/null")
        diff = sh("git", "diff", "-U0", "--no-color", base, "HEAD") if new else ""
out(diff=diff, agent=agent, ledger=book, ledger_text=text, origin="" if origin[0] else origin[1],
    shared=shared, ledger_path=at(book) if book and at(book) != os.path.join(root, book) else None)
'''


_WORD_OR_COMMENT = re.compile(
    r"""(?sx)
    (
        (?: \\. | '[^']*' | "(?:\\.|[^"\\])*" | [^ \t\n;&|()<>#] )
        (?: \\. | '[^']*' | "(?:\\.|[^"\\])*" | [^ \t\n;&|()<>] )*
    )
    | \#[^\n]*
    """
)


def _uncomment(command: str) -> str:
    """The command without comments: a `#` starts one only at the start of a word."""
    return _WORD_OR_COMMENT.sub(lambda m: m.group(1) or "", command)


def _segments(command: str, unpaired: list[str] | None = None) -> list[list[str]]:
    """The simple commands in `command`; texts whose quotes do not pair are added to `unpaired`."""
    # in pairs: the second backslash of `\\` does not continue the line
    command = re.sub(
        r"(?s)\\.", lambda m: "" if m.group() == "\\\n" else m.group(), _uncomment(command)
    )
    toks: list[str] = []
    for quotes in ("'\"", ""):  # a here-document can leave a quote open; then read without quotes
        # a newline outside quotes ends a command; inside quotes (a multi-line --body) it is kept
        lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""  # shlex would start a comment inside a word and swallow the newline
        lex.quotes = quotes
        if not quotes:
            lex.escape = ""  # a backslash at the end of the text is an error too
        try:
            toks = list(lex)
            break
        except ValueError:
            if unpaired is not None:
                unpaired.append(command)
    segs, seg = [], []
    for tok in toks + [";"]:
        # shlex joins neighbours: `;>` is a separator and then a redirection
        glued = tok and set(tok) <= set("();<>|&\n")
        for t in re.findall(r"&>+|[<>]+[&|(]?|[;&|()\n]", tok) if glued else [tok]:
            if t and set(t) <= set(";&|()\n"):
                segs.append(seg)
                seg = []
            else:
                seg.append(t)
                # a redirection before the command does not change which command runs
                if len(seg) > 1 and re.fullmatch(r"&?[<>]+[&|]?", seg[-2]):
                    if len(seg) == 2 or (len(seg) == 3 and seg[0].isdigit()):
                        seg = []
    out: list[list[str]] = []
    for s in segs:
        bare = _strip(s)
        # `GH_REPO=o/r bash -c '...'` sets the variable for every command inside
        env = [t for t in s[: len(s) - len(bare)] if re.match(r"^\w+=", t)]
        if bare[:1] == ["eval"]:
            out += [env + inner for inner in _segments(" ".join(bare[1:]), unpaired)]
        elif (
            bare[:1]
            and posixpath.basename(bare[0]) in _SHELLS
            and len(bare) > 2
            and re.match(r"^-\w*c\w*$", bare[1])
        ):
            out += [env + inner for inner in _segments(bare[2], unpaired)]
        elif s:
            out.append(s)
    return out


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


def _gh(seg: list[str]) -> tuple[list[str], str]:
    """gh with its subcommand first; for `pr merge|create`, also the repo named and `--long=value`."""
    seg = _sub_first(seg, 1)
    if seg[1:2] != ["api"]:
        seg = _sub_first(seg, 2)
        if seg[2:3] == ["new"]:  # the alias gh and glab give to create
            seg = [*seg[:2], "create", *seg[3:]]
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


def _tool(word: str) -> str:
    """`/usr/bin/gh` is gh; an assignment such as `A=/usr/bin/env` stays whole."""
    return word if re.match(r"^\w+=", word) else posixpath.basename(word)


def _strip(seg: list[str]) -> list[str]:
    """The command under its prefixes, named without its folder."""
    while seg and (_tool(seg[0]) in _PREFIX or re.match(r"^\w+=", seg[0])):
        head, seg = _tool(seg[0]), seg[1:]
        if head not in _PREFIX or head in (
            "then",
            "do",
            "else",
            "elif",
            "if",
            "while",
            "until",
            "!",
            "{",
            "}",
        ):
            continue
        while seg and seg[0].startswith("-") and seg[0] != "--":
            flag, seg = seg[0], seg[1:]
            valued = {"-u", "-C", "--unset", "--chdir"} if head == "env" else _PREFIX_ARG
            if flag in valued and seg:
                seg = seg[1:]
        if seg and seg[0] == "--":
            seg = seg[1:]
        if head == "timeout" and seg and re.match(r"^\d+(?:\.\d+)?[smhd]?$", seg[0]):
            seg = seg[1:]
    return [_tool(seg[0]), *seg[1:]] if seg else seg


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
    endpoint, writes, fields, _, _ = _api(seg)
    if endpoint.rstrip("/").split("/")[-1] == "graphql":
        query = next((f[len("query=") :] for f in reversed(fields) if f.startswith("query=")), "")
        mutation = re.search(r"\bmutation\b.*", _GRAPHQL_TEXT.sub(" ", query), re.S)
        return endpoint if mutation and _MERGE_QUERY.search(mutation.group()) else None
    return endpoint if writes and _MERGE_PATH.search(endpoint) else None


def _one(seg: list[str]) -> str | None:
    seg = _strip(seg)
    if len(seg) < 2:
        return None
    if seg[0] == "gh":
        seg = _gh(seg)[0]
        if len(seg) < 2:
            return None
        if seg[1] == "pr" and len(seg) > 2 and seg[2] in ("create", "merge"):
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
    if seg[0] != "git":
        return None
    i = 1
    while i < len(seg) and seg[i].startswith("-"):
        i += 2 if seg[i] in _GIT_ARG else 1
    sub = seg[i] if i < len(seg) else ""
    return "commit" if sub in ("commit", "hermes-commit") else "push" if sub == "push" else None


def kinds(command: str, loose: bool = False) -> list[str]:
    if loose:
        loose_rx = (_LOOSE[0], ("status", _signed_rx(r"/statuses/.*")), *_LOOSE[1:])
        return [k for k, rx in loose_rx if rx.search(command)]
    out: list[str] = []
    for seg in _segments(command):
        k = _one(seg)
        if k and k not in out:
            out.append(k)
    return out


def unread_query(command: str) -> bool:
    """A `gh api graphql` call whose query is in a file or stdin, so a merge in it is not seen."""
    for seg in _segments(command):
        seg = _strip(seg)
        if seg[:1] != ["gh"] or (seg := _gh(seg)[0])[1:2] != ["api"]:
            continue
        endpoint, _, fields, body, _ = _api(seg)
        if endpoint.rstrip("/").split("/")[-1] == "graphql" and (
            body or any(f.startswith("query=@") for f in fields)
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
        if _UNKNOWN not in got and kinds(got):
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
        for k in kinds(t):
            if k not in out:
                out.append(k)
    return out


def kind(command: str) -> str | None:
    got = kinds(command)
    return got[0] if got else None


def where(command: str, cwd: str, kind: str) -> str:
    """The directory the gated part of a shell command runs in: `cd` before it, then `git -C`."""
    here = cwd
    for seg in _segments(command):
        seg = _strip(seg)
        if seg[:1] in (["cd"], ["pushd"]) and len(seg) > 1:
            here = _join(here, seg[1])
        elif _one(seg) == kind:
            if seg[0] == "git" and "-C" in seg[:-1]:
                return _join(here, seg[seg.index("-C") + 1])
            return here
    return here


def _join(here: str, path: str) -> str:
    # `~` is the terminal home, not a folder under `here`; the caller resolves it on the terminal
    return posixpath.normpath(
        path if path == "~" or path.startswith("~/") else posixpath.join(here, path)
    )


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
    for seg in _segments(command):
        if _one(seg) != "pr":
            continue
        seg, repo = _gh(_strip(seg))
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


def _hide_quoted(command: str) -> str:
    """The command with quoted and escaped expansions hidden, so the ones left can split a word."""
    # an inner shell expands its quoted text again, and `$'...'` has its own escapes
    # `\bash` and `"bash"` run bash too
    plain = re.sub(r"\\\n|[\\'\"]", "", command)
    if "$'" in command or any(
        _tool(w) in {*_SHELLS, "eval"} for w in re.split(r"[\s;&|()]+", f"{command}\n{plain}")
    ):
        return command
    return re.sub(
        r"""(?s)\\.|'[^']*'|"(?:\\.|[^"\\])*\"""",
        # "$@" and "${a[@]}" are several words even inside quotes
        lambda m: m.group()
        if re.search(r"\$\{?@|\[@\]", m.group())
        else re.sub(r"[$`{<>]", "_", m.group()),
        command,
    )


def _pr_args(command: str) -> dict[str, Any]:
    outside: list[str] = []  # words that can change which PR gh reads
    calls = []
    # unquoted, the shell can turn one word into several, `-R` included
    expands = any(
        re.search(
            r"[$`]|(?<!\S)[^\s{]*\{\S*(?:,|\.\.)",
            re.split(r" &?[<>]", " ".join(_strip(s)))[0],
        )
        for s in _segments(_hide_quoted(_uncomment(command)))
        if _one(s) == "pr"
    )
    # the `#` of `"$(echo "a # b")"` is text, but `_uncomment` cuts the line there
    nested = any(
        m.group(1) is None and re.search(r"[)}]\"", m.group())
        for m in _WORD_OR_COMMENT.finditer(command)
    )
    # in `5 1 > y` the 1 is an argument; only a digit glued to the `>` is a descriptor
    spaced = re.search(r"(?<!\S)[012]\s+[<>]", command)
    unpaired: list[str] = []
    for seg in _segments(command, unpaired):
        if _one(seg) == "pr":
            bare = _strip(seg)
            outside += seg[: len(seg) - len(bare)]
            calls.append(_gh(bare))
            if calls[-1][0][2:3] != ["merge"] and not _api_merge(calls[-1][0]):
                continue
            if unpaired:  # read without quotes, a quoted text can look like `-R`
                raise ValueError(
                    "the quotes in this command do not pair (an apostrophe in a here-document, or a "
                    "`\\` at the end), so the PR of its merge cannot be read; run the merge alone"
                )
            # `_segments` ends the command at `<(` and `$(`, and a redirection can hide an argument
            ops = [i for i, t in enumerate(bare) if re.fullmatch(r"[<>&|()]*[<>][<>&|()]*", t)]
            tail = " ".join(bare[ops[0] :]) if ops else ""
            if bare[-1].endswith(("$", "(")) or not re.fullmatch(
                r"(?:(?:[012] )?[<>&|)]+ [^\s<>]+(?: |$))*", tail
            ):
                raise ValueError(
                    "this merge has a `$(...)`, a `<(...)` or an argument after a redirection, so its "
                    "PR cannot be read; write the arguments as literals, before any redirection"
                )
            if calls[-1][0][1] == "api":
                continue
            args = bare[: ops[0]] if ops else bare
            if ops and re.search(rf"(?<!\S){re.escape(args[-1])}[<>]", command):
                args = args[:-1]  # the 2 of `2>&1`
            rest = _gh(args)[0][3:]
            prs = [t for t in rest if not t.startswith("-")]
            fed = any(_tool(t) == "xargs" for t in seg[: len(seg) - len(bare)])
            # a quoted expansion can still be the option itself: `-d"$X"`, `"--$X"`
            flag = any(re.match(r"-[^=]*[$`]", t) for t in rest)
            digit = spaced and re.search(r"(?<!\S)[012] [<>]", tail)
            if nested or expands or flag or digit or fed or len(prs) > 1:
                raise ValueError(
                    "this merge has more than one PR argument, an unquoted expansion or `xargs`, so its "
                    "PR cannot be read; write one literal number and quote the other values"
                )
        else:
            outside += seg
    if len(calls) > 1:
        raise ValueError("this command creates or merges more than one PR; run one per call")
    for seg, repo in calls:
        api = _api_merge(seg)
        target = _MERGE_TARGET.match(api) if api else None
        hosts = _hosts(seg) if api else []
        if target:
            named = target.group("repo")
            # gh fills {owner}/{repo} from the current folder, as an empty repo does here
            repo = "" if named[0] in "{:" else named
        repo = re.sub(r"(?i)^https?://", "", repo)
        if repo.count("/") > 1:  # [HOST/]OWNER/REPO
            host, repo = repo.split("/", 1)
            hosts.append(host)
        url = next((t for t in seg[3:] if re.match(r"(?i)https?:", t)), "")
        if url and not api and seg[2] == "merge":  # gh takes the repo from the URL, not from -R
            named = _PR_URL.match(url)
            if not named:
                raise ValueError(
                    "this PR URL cannot be read; use `gh pr merge <number> -R <owner/repo>`"
                )
            hosts.append(named.group("host"))
            repo = named.group("repo")
            seg = [named.group("number") if t == url else t for t in seg]
        # the verdicts are read from the default host, where the same repo and number is another PR
        if any(
            h.lower().removesuffix(":443") not in ("github.com", "api.github.com") for h in hosts
        ) or any(re.search(r"\bGH_HOST\b(?!=(?:github\.com)?$)", t) for t in outside):
            raise ValueError(
                "this command names a host other than github.com, or sets GH_HOST; "
                "its verdicts are not read"
            )
        if not repo and any(re.search(r"\bGH_REPO\b", t) for t in outside):
            raise ValueError(
                "this command sets GH_REPO, which may not reach gh; name the repo with `-R <owner/repo>`"
            )
        if api:
            if not target:
                raise ValueError(
                    "this API merge does not name a literal repo and PR; "
                    "use `gh pr merge <number> -R <owner/repo>`"
                )
            seg = ["gh", "pr", "merge", target.group("number")]
        rest = seg[3:]
        base, head, number, body, body_file, template, fill = "", "", "", None, None, None, False
        for t in rest:  # `_gh` wrote every value as `--long=value`
            if t.startswith("--base="):
                base = t.split("=", 1)[1]
            elif t.startswith("--head="):
                head = t.split("=", 1)[1]
            elif t.startswith("--body="):
                body = t.split("=", 1)[1]
            elif t.startswith("--body-file="):
                body_file = t.split("=", 1)[1]
            elif t.startswith("--template="):
                template = t.split("=", 1)[1]
            elif t in ("--fill", "-f", "--fill-first", "--fill-verbose"):
                fill = True
            elif not number and not t.startswith("-"):
                number = t
        plain = re.sub(r"\\\n|[\\'\"]", "", command)
        # in `merge 5>/dev/null 6` the shell takes the 5 as a file descriptor and gh merges 6
        if seg[2] == "merge" and number and re.search(rf"(?<!\S){re.escape(number)}[<>]", plain):
            raise ValueError(
                "a redirection is glued to the PR number, so the shell may not pass it to gh; "
                "put the number first and a space before the redirection"
            )
        if seg[2] == "merge":  # the merge commit body is not where a PR announces its pending items
            body, body_file, template, fill = None, None, None, False
        return {
            "merge": seg[2] == "merge",
            "base": base,
            "head": head,
            "number": number,
            "repo": repo,
            "body": body,
            "body_file": body_file,
            "template": template,
            "fill": fill,
        }
    return {
        "merge": "merge" in command,
        "base": "",
        "head": "",
        "number": "",
        "repo": "",
        "body": None,
        "body_file": None,
        "template": None,
        "fill": False,
    }


_VALUED = {
    "-m",
    "-F",
    "-C",
    "-c",
    "-t",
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
    "-S",
    "--gpg-sign",
}


def _wide(command: str) -> str:
    """`git add` before the commit, or `commit -a`, stages after this hook runs: read the working tree too."""
    for seg in _segments(command):
        seg = _strip(seg)
        if seg[:1] == ["git"] and "add" in seg:
            return "add"
        if _one(seg) == "commit":
            rest = seg[next(i for i, t in enumerate(seg) if t in ("commit", "hermes-commit")) + 1 :]
            if any(t in ("-a", "--all") or re.match(r"^-[a-zA-Z]*a[a-zA-Z]*$", t) for t in rest):
                return "all"
            # a pathspec commits those files from the working tree, staged or not
            return (
                "all"
                if any(
                    t == "--" or (not t.startswith("-") and (i == 0 or rest[i - 1] not in _VALUED))
                    for i, t in enumerate(rest)
                )
                else ""
            )
    return ""


def _remote(
    run: project.Runner, found: project.Project, mode: str, command: str, cwd: str | None = None
) -> dict[str, Any]:
    extra = (
        _pr_args(command) if mode == "pr" else {"wide": _wide(command)} if mode == "commit" else {}
    )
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
        f"cd {shlex.quote(found.root)} && python3 -E -c \"import sys; sys.path[:]=filter(None,sys.path); import base64; exec(base64.b64decode('{program}').decode())\" "
        f"{shlex.quote(json.dumps(args))}",
        project.TIMEOUT,
    )
    if code:
        raise project.ProjectError(f"exit code {code}: {(out or '').strip()[:200]}")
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


def _ledger(mode: str, data: dict[str, Any]) -> str | None:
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
    loose = sorted(
        {
            f
            for f, _ in marks
            if not any(re.search(rf"(?<![\w/.]){re.escape(f)}:", l) for l in lines)
        }
    )
    if loose:
        return (
            f"regula: {mode} blocked: shortcut in {', '.join(loose)} has no line in {data.get('ledger_path') or ledger}; add "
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
    try:
        data = _remote(run, found, kind, command, cwd)
    except Exception as exc:
        return f"{INFRA} ({type(exc).__name__}: {exc})"
    if "error" in data:
        return f"{INFRA} ({data['error']})"
    return _pr(data) if kind == "pr" else _ledger(kind, data)
