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
    "env": "uC",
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
_PREFIX_LONG = {
    "--user",
    "--group",
    "--signal",
    "--kill-after",
    "--adjustment",
    "--max-args",
    "--max-procs",
    "--max-lines",
    "--arg-file",
    "--delimiter",
    "--unset",
    "--chdir",
    "--class",
    "--classdata",
    "--input",
    "--output",
    "--error",
}
# the duration, the priority and the lock file come before the command
_PREFIX_OPERAND = {"timeout", "chrt", "flock"}
_ASSIGN = re.compile(r"\w+(?:\[.*\])?\+?=", re.S)
_SHELLS = {"bash", "sh", "zsh", "dash"}
_REPO = ("-R", "--repo")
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
# used only on text that cannot be parsed: these words in this order, whatever stands between them
_LOOSE = (
    ("pr", ("gh", "pr", "(?:create|new|merge|revert)")),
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
import json, os, re, subprocess, sys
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
LEDGERS = ["docs/pending.md", OWN + "/pending.md", "docs/MEMORIA.md"] + [d + "/PENDENCIAS.md" for d in AGENTS]
def ledger(tip=""):
    if tip:
        return next((n for n in LEDGERS if run("git", "cat-file", "-e", tip + ":" + n)[0] == 0), None)
    return next((n for n in LEDGERS if os.path.isfile(os.path.join(root, n))), None)
def ignored(name):
    return run("git", "check-ignore", "-q", name)[0] == 0
def disk(name):
    with open(os.path.join(root, name), encoding="utf-8", errors="replace") as fh:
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
        # gh also accepts --head <base owner>:<branch>, and /forks never lists the base repo itself
        if who.lower() != sh("gh", "api", "repos/" + status_repo, "--jq", ".owner.login").strip().lower():
            # match in Python: who never enters the jq program, and GitHub logins are case-insensitive
            forks = (r.partition("\t") for r in sh("gh", "api", "--paginate", "repos/" + status_repo + "/forks",
                                                   "--jq", ".[] | [.owner.login, .full_name] | @tsv").splitlines())
            status_repo = next((name for login, _, name in forks if name and login.lower() == who.lower()), "")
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
origin = run("git", "remote", "get-url", "origin")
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
text = disk(book) if book and os.path.isfile(os.path.join(root, book)) and ignored(book) else None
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
out(diff=diff, agent=agent, ledger=book, ledger_text=text, origin="" if origin[0] else origin[1])
'''


# Characters the shell reads as text here (quoted or escaped) are swapped for private-use ones, so what is
# left of `$`, a backquote or an operator is live.
_OPS = {ord(c): 0xE000 + i for i, c in enumerate(";&|()<>\n")}
_LITERAL = {**_OPS, ord("$"): 0xE010, ord("`"): 0xE011}
# ends the text of a command substitution, whose commands were already read
_END = "\ue012"
# before an expansion outside double quotes, which may become several words
_SPLIT = "\ue013"
_BACK = {**{v: k for k, v in _LITERAL.items()}, ord(_END): None, ord(_SPLIT): None}
# these become several words even inside double quotes
_MANY = re.compile(r"\$(?:@|\{!?(?:@|\w+\[@\]))")
_READ = re.compile(rf"[$`][^$`{_END}]*{_END}")
# a word that is only the output of unquoted command substitutions
_OUTPUT = re.compile(rf"(?:{_SPLIT}[$`][^{_END}]*{_END})+")
# the same, when it surely prints a word: `$(echo sudo)`
_PRINTS = re.compile(
    rf"{_SPLIT}[$`]\ue003?[ \t]*(?:echo|printf)[ \t]+\w[\w ./-]*[\ue004\ue011]{_END}"
)
# an expansion that may leave nothing of itself in the word around it
_EMPTY = re.compile(rf"{_SPLIT}?[$`](?:[^$`{_END}]*{_END}|\{{\w+\}}|\w+|[@*])")
_LIVE = re.compile(r"[$`]")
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


def _script(args: list[str]) -> str | None:
    """The text `bash -c` runs: the first word that is not an option, in whatever order they come."""
    found, i = False, 0
    while i < len(args) and args[i][:1] in ("-", "+") and args[i] not in ("-", "--"):
        flag = args[i]
        i += 1
        if flag in ("--rcfile", "--init-file") or (flag[1:2] != "-" and set(flag) & {"o", "O"}):
            i += 1
        found |= flag[0] == "-" and flag[1:2] != "-" and "c" in flag
    i += args[i : i + 1] == ["--"]
    return args[i] if found and i < len(args) else None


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


def _joined(seg: list[str]) -> list[str]:
    """seg as bash runs it when the expansions in its program and subcommand print nothing, or []."""
    bare = [
        (n, _EMPTY.sub("", t))
        for n, t in enumerate(seg)
        # an unquoted expansion that prints nothing leaves no word at all
        if t[:1] != _SPLIT or _PRINTS.fullmatch(t) or _EMPTY.sub("", t)
    ]
    words = [t for _, t in bare]
    if words == seg:
        return []
    program = _strip(words)[:1]
    if program and posixpath.basename(program[0]) in ("eval", *_SHELLS):
        return words
    if _one(seg) or not _one(words):
        return []
    # the arguments keep their expansions: a PR check refuses the ones it cannot read
    subs = ("commit", "hermes-commit", "push", "api", *_PR)
    cut = next(k for k, t in enumerate(words) if t in subs)
    joined = words[: cut + 1] + seg[bare[cut][0] + 1 :]
    return joined if _one(joined) else words


def _simple(seg: list[str]) -> list[list[str]]:
    bare = _strip(seg)
    name = posixpath.basename(bare[0]) if bare else ""
    args = bare[1:]
    script = None
    if name in ("eval", "trap"):
        args = args[args[:1] == ["--"] :]
        script = " ".join(args if name == "eval" else args[:1])
    elif name == "-c" and "flock" in seg:
        script = " ".join(args[:1])
    elif name in _SHELLS:
        script = _script(args)
    if script is None:
        program = _program(seg)
        if len(program) < len(seg):
            return [seg, *_simple(program)]
        if joined := _joined(seg):
            return [seg, *_simple(joined)]
        return [seg] if seg else []
    segs = _commands(_READ.sub("$_", script).translate(_BACK))[0]
    return [[_RUN], *(segs if name == "eval" else _scoped(segs))]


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
            word = (word or "") + s[i + 1 : i + 2].translate(_LITERAL)
            i += 2
        elif ch == "'":
            end = _single(s, i)
            word = (word or "") + s[i + 1 : end].translate(_LITERAL)
            i = end + 1
        elif m := _ANSI_QUOTED.match(s, i):
            word = (word or "") + _ESCAPE.sub(_ansi, m[1]).translate(_LITERAL)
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
    return segs


def _unseen(more: list[list[str]], segs: list[list[str]]) -> bool:
    """Whether more has a gated command that segs does not."""
    gated = [Counter(tuple(s) for s in part if _one(s)) for part in (more, segs)]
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
        or re.match(r"^(?:-X|--method=)(?!GET$)\w+$", t)
        for i, t in enumerate(seg)
    )


def _gh(seg: list[str]) -> tuple[list[str], str]:
    """gh with the -R/--repo before its subcommand removed, and the repo it named."""
    out, repo, skip = [], "", False
    for i, t in enumerate(seg):
        if skip:
            skip = False
        elif len(out) == 3:
            out.append(t)
        elif t in _REPO:
            repo, skip = (seg[i + 1] if i + 1 < len(seg) else ""), True
        elif t.startswith("--repo="):
            repo = t.split("=", 1)[1]
        elif t.startswith("-R"):
            repo = t[2:].removeprefix("=")
        else:
            out.append(t)
    # `gh pr $F merge 5` merges when the variable is empty or holds flags
    words = [i for i, t in enumerate(out) if not _LIVE.search(t)][:3]
    named = [out[i] for i in words]
    if words != [0, 1, 2] and named[1:2] == ["pr"] and named[2:] and named[2] in _PR:
        out = named + [t for i, t in enumerate(out) if i not in words]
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
        if short or flag in _PREFIX_LONG:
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


def _one(seg: list[str]) -> str | None:
    seg = _strip(seg)
    if len(seg) < 2:
        return None
    if posixpath.basename(seg[0]) == "gh":
        seg = _gh(seg)[0]
        if len(seg) < 2:
            return None
        if seg[1] == "pr" and len(seg) > 2 and seg[2] in _PR:
            return "pr"
        if seg[1] == "api" and any("/statuses/" in t for t in seg) and _writes(seg):
            return "status"
        return None
    if posixpath.basename(seg[0]) != "git":
        return None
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


def kinds(command: str, loose: bool = False) -> list[str]:
    if not loose:
        try:
            return _kinds(_parse(command))
        except ValueError:
            pass
    bare = _ANSI_QUOTED.sub(lambda m: _ESCAPE.sub(_ansi, m[1]), command)
    bare = re.sub(r"\\\n|\$(?=['\"])|['\"\\]", "", bare)
    found = [k for k, words in _LOOSE if any(_mentions(c, words) for c in (command, bare))]
    signs = any(_signed_rx(r"/statuses/.*").search(c) for c in (command, bare))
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


def code_kinds(code: str) -> list[str]:
    """Shell commands inside Python: each string literal, and each list of string literals joined, parsed as shell."""
    # shortcut: a command built from variables or concatenation is not seen; upgrade by gating the subprocess layer
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return kinds(code, loose=True)
    texts = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            texts.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            texts.append(
                "".join(str(v.value) if isinstance(v, ast.Constant) else "_" for v in node.values)
            )
        elif (
            isinstance(node, (ast.List, ast.Tuple))
            and node.elts
            and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts)
        ):
            texts.append(shlex.join(e.value for e in node.elts))
    return list(dict.fromkeys(k for t in texts for k in typed_kinds(t)))


def kind(command: str) -> str | None:
    got = kinds(command)
    return got[0] if got else None


def where(command: str, cwd: str, kind: str) -> list[str]:
    """Each directory a gated part of a shell command runs in: `cd` before it, then `git -C`.

    All of them, because the first may be text in a note and not the command that runs."""
    here, last, outer = cwd, cwd, []
    found: dict[str, None] = {}
    stack: tuple[str, ...] = ()
    for seg in _segments(command):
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
            if path is None or (seg[0] == "pushd" and "-n" in args):
                continue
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
            i, at = 1, here
            while posixpath.basename(seg[0]) == "git" and i < len(seg) and seg[i].startswith("-"):
                if seg[i] == "-C" and i + 1 < len(seg):
                    at = _join(at, seg[i + 1])
                i += 2 if seg[i] in _GIT_ARG else 1
            found[at] = None
    return list(found) or [here]


def _join(here: str, path: str) -> str:
    # `~` is the terminal home, not a folder under `here`; the caller resolves it on the terminal
    return posixpath.normpath(
        path if path == "~" or path.startswith("~/") else posixpath.join(here, path)
    )


def signed(text: Any) -> str | None:
    return sign_message() if isinstance(text, str) and _signed_rx().search(text) else None


# flags of `gh pr create` and `gh pr merge` that take a value
_CREATE = {
    "a": "--assignee",
    "B": "--base",
    "b": "--body",
    "F": "--body-file",
    "H": "--head",
    "l": "--label",
    "m": "--milestone",
    "p": "--project",
    "r": "--reviewer",
    "T": "--template",
    "t": "--title",
    "R": "--repo",
}
_MERGE = {
    "A": "--author-email",
    "b": "--body",
    "F": "--body-file",
    "t": "--subject",
    "R": "--repo",
}
_LONG_VALUED = {"--attach", "--recover", "--match-head-commit"}


def _flags(args: list[str], valued: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Positional words and flags, read as gh does: `-bTEXT`, `-db TEXT`, `--body=TEXT`."""
    plain: list[str] = []
    got: dict[str, str] = {}
    rest = iter(args)
    for t in rest:
        if t == "--":
            plain += rest
        elif t.startswith("--"):
            name, eq, value = t.partition("=")
            takes = name in _LONG_VALUED or name in valued.values()
            got[name] = value if eq or not takes else next(rest, "")
        elif t.startswith("-") and t != "-":
            for i, c in enumerate(t[1:], 2):
                if c in valued:
                    got[valued[c]] = t[i:].removeprefix("=") or next(rest, "")
                    break
                got["-" + c] = ""
                if t[i : i + 1] == "=":
                    break
        else:
            plain.append(t)
    return plain, got


def _prs(command: str) -> list[list[str]]:
    try:
        return [_strip(s) for s in _parse(command) if _one(s) == "pr"]
    except ValueError:
        return []


def _pr_args(command: str) -> dict[str, Any]:
    """What the first `gh pr create/merge` names, with the literal characters still swapped."""
    seg, repo = _gh(next(iter(_prs(command)), []))
    merge = seg[2] == "merge" if seg else "merge" in command
    words: list[str] = []
    split = False
    rest = iter(seg[3:])
    for t in rest:
        if t and set(t) <= set("<>&|"):
            next(rest, None)  # a redirect and its target are not arguments
        else:
            words.append(t.replace(_SPLIT, ""))
            split |= _SPLIT in t or bool(_MANY.search(t))
    plain, got = _flags(words, _MERGE if merge else _CREATE)
    # the merge commit body is not where a PR announces its pending items
    read = {} if merge else got
    return {
        "merge": merge,
        "base": read.get("--base", ""),
        "head": read.get("--head", ""),
        "number": plain[0] if merge and plain else "",
        "extra": " ".join(plain[1:] if merge else plain),
        "split": split,
        "repo": got.get("--repo", repo),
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
    if args["split"] or re.search(r"[$`]", args["extra"]):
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


def _takes_files(args: list[str]) -> bool:
    """Whether `git commit` with args takes files from the working tree, staged or not."""
    rest = iter(args)
    for t in rest:
        if t in ("--", "--all") or t.startswith("--pathspec-f") or not t.startswith("-"):
            return True
        if t.startswith("--"):
            if t in _VALUED:
                next(rest, None)
            continue
        for i, c in enumerate(t[1:], 2):
            if c == "a":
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
    for seg in _segments(command):
        seg = _strip(seg)
        if seg and posixpath.basename(seg[0]) == "git" and "add" in seg:
            added = "add"
        if _one(seg) == "commit":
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
        (
            f"AGENTS = {list(project.agent_dirs())!r}\nOWN = {project.own_dir()!r}\n" + _REMOTE
        ).encode()
    ).decode()
    code, out = run(
        f"cd {shlex.quote(found.root)} && python3 -c \"import base64,sys; exec(base64.b64decode('{program}').decode())\" "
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
            f"regula: {mode} blocked: shortcut in {', '.join(loose)} {lack} in {ledger}; add "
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
    if kind == "pr" and (arg := _unexpanded(_pr_args(command))):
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
