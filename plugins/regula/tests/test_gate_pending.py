"""regula: gate.check('pr') with a body that names a pending item and no new ledger line."""

import json
import re
import sys
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
import gate  # noqa: E402
from test_gate_pr import CODE, INFRA, Run, commit, feature, found, git, mkrepo, pr, statuses, write  # noqa: E402


def test_body_with_known_limit_blocks_naming_the_term(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = pr(root, "gh pr create --body 'Known limit: no GPU in the sandbox'")
    assert msg and "Known limit" in msg and "pending.md" in msg and not msg.startswith(INFRA)


def test_body_in_repo_relative_file_blocks(tmp_path):
    root, _ = feature(tmp_path, CODE)
    write(root, {"body.md": "Known limit: no GPU in the sandbox\n"})
    msg = pr(root, "gh pr create --body-file body.md")
    assert msg and "Known limit" in msg and not msg.startswith(INFRA)


def test_body_in_absolute_file_blocks(tmp_path):
    root, _ = feature(tmp_path, CODE)
    outside = tmp_path / "body-abs.md"
    outside.write_text("TODO: document the limit\n")
    msg = pr(root, f"gh pr create --body-file={outside}")
    assert msg and "TODO" in msg and not msg.startswith(INFRA)


def test_body_with_follow_up_blocks(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = pr(root, "gh pr create --body='Follow-up: x'")
    assert msg and "Follow-up" in msg and not msg.startswith(INFRA)


def test_body_with_todo_blocks(tmp_path):
    root, _ = feature(tmp_path, CODE)
    msg = pr(root, "gh pr create --body 'TODO: x'")
    assert msg and "TODO" in msg and not msg.startswith(INFRA)


def test_new_ledger_line_in_same_diff_allows(tmp_path):
    root, sha = feature(
        tmp_path,
        {**CODE, ".nyra/PENDENCIAS.md": "# Pendencias\n- [ ] 2026-12-07 x.go:1: no GPU\n"},
    )
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create --body 'Known limit: no GPU'") is None


def test_body_without_pending_word_allows_without_ledger_line(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create --body 'Adds sandbox up/run/down'") is None


def test_pr_merge_without_body_still_requires_only_statuses(tmp_path):
    root, sha = feature(tmp_path, CODE)
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d["pr"]["5"] = {"headRefOid": sha, "baseRefName": "main"}
    f.write_text(json.dumps(d))
    msg = pr(root, "gh pr merge 5 --squash")
    assert msg and "regula/review" in msg and "pending item" not in msg
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr merge 5 --squash") is None


def test_docs_only_diff_with_pending_body_blocks(tmp_path):
    root, _ = feature(tmp_path, {"README.md": "y\n", "docs/guia.md": "g\n"})
    msg = pr(root, "gh pr create --body 'TODO: document'")
    assert msg and "TODO" in msg and not msg.startswith(INFRA)


@pytest.mark.parametrize(
    "text",
    [
        "Known limit: x",
        "known limits: x",
        "KNOWN LIMITATION x",
        "Follow-up: x",
        "follow up depois",
        "FOLLOW-UPS",
        "Pendência: x",
        "pendências abertas",
        "PENDÊNCIA",
        "Ainda pendente",
        "ainda PENDENTE",
        "TODO: x",
        "FIXME: x",
        "## Limitations",
        "Limitations: x",
        "- Limitation",
        "> Limitation",
        "Limitation",
        "LIMITATIONS",
        "  * limitations",
        "Known issue: x",
        "known issues",
        "Out of scope",
        "OUT OF SCOPE",
        "fica para depois",
        "Ficam para depois",
        "ficar para depois",
    ],
)
def test_pending_body_matches(text):
    assert gate.PENDING_BODY.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "Revisei todo o fluxo",
        "todo: x",
        "fixme",
        "Pending review by the team",
        "pending",
        "pendente",
        "WIP",
        "Fixes the scope of out-of-band messages",
        "fixes the limitations of X",
        "removes a limitation in parser",
        "sem limitations",
        "Não coberto",
        "nao coberto",
        "NÃO COBERTO",
        "o caso não coberto antes agora é tratado",
    ],
)
def test_pending_body_no_match(text):
    assert not gate.PENDING_BODY.search(text)


@pytest.mark.parametrize(
    "flag", ["-b 'TODO: x'", "--body 'Known limit: x'", "-F body.md", "--body-file body.md"]
)
def test_merge_with_pending_body_requires_only_statuses(tmp_path, flag):
    root, sha = feature(tmp_path, CODE)
    write(root, {"body.md": "TODO: x\n"})
    f = tmp_path / "gh.json"
    d = json.loads(f.read_text())
    d["pr"]["5"] = {"headRefOid": sha, "baseRefName": "main"}
    f.write_text(json.dumps(d))
    msg = pr(root, f"gh pr merge 5 --squash {flag}")
    assert msg and "regula/review" in msg and "pending item" not in msg
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, f"gh pr merge 5 --squash {flag}") is None


def test_body_file_stdin_and_missing_body_not_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create -F -") is None
    assert pr(root, "gh pr create --body-file -") is None


def test_body_file_tilde_expands_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "body.md").write_text("Known limit: x\n")
    monkeypatch.setenv("HOME", str(home))
    root, _ = feature(tmp_path, CODE)
    msg = pr(root, "gh pr create --body-file ~/body.md")
    assert msg and "Known limit" in msg and not msg.startswith(INFRA)


def test_relative_body_file_resolves_against_cwd_different_from_root(tmp_path):
    root, _ = feature(tmp_path, CODE)
    write(root, {"sub/body.md": "Known limit: x\n"})
    msg = gate.check(
        "pr", "gh pr create --body-file body.md", Run(root), found(root), cwd=str(root / "sub")
    )
    assert msg and "Known limit" in msg and not msg.startswith(INFRA)
    # the same command without cwd looks in the root, where the file does not exist
    assert gate.check("pr", "gh pr create --body-file body.md", Run(root), found(root)).startswith(
        INFRA
    )


def _feature_with_commit(tmp_path, msg, files=CODE):
    root = mkrepo(tmp_path)
    git(root, "checkout", "-q", "-b", "feat")
    sha = commit(root, files, msg)
    git(root, "push", "-q", "origin", "feat")
    return root, sha


@pytest.mark.parametrize("flag", ["--fill", "-f", "--fill-first", "--fill-verbose"])
def test_fill_reads_commit_bodies_and_blocks(tmp_path, flag):
    root, _ = _feature_with_commit(tmp_path, "feat: x\n\nKnown limit: no GPU")
    msg = pr(root, f"gh pr create {flag}")
    assert msg and "Known limit" in msg and not msg.startswith(INFRA)


def test_fill_with_clean_commit_allows(tmp_path):
    root, sha = _feature_with_commit(tmp_path, "feat: x\n\nAdds sandbox")
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create --fill") is None


def test_fill_with_ledger_line_allows(tmp_path):
    files = {**CODE, ".nyra/PENDENCIAS.md": "- [ ] 2026-12-07 x.go:1: no GPU\n"}
    root, sha = _feature_with_commit(tmp_path, "feat: x\n\nKnown limit: no GPU", files)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create --fill") is None


TPLDIR = ".github/PULL_REQUEST_TEMPLATE"


@pytest.mark.parametrize("flag", ["-T bug.md", "--template bug.md", "--template=bug.md"])
def test_template_by_basename_reads_file_and_blocks(tmp_path, flag):
    root, _ = feature(tmp_path, CODE)
    write(root, {f"{TPLDIR}/bug.md": "## Known limit\n"})
    msg = pr(root, f"gh pr create {flag} --title t")
    assert msg and "Known limit" in msg and not msg.startswith(INFRA)


@pytest.mark.parametrize(
    "flag", ['-T "Bug report"', '--template "Bug report"', '--template="Bug report"']
)
def test_template_by_frontmatter_name_blocks(tmp_path, flag):
    root, _ = feature(tmp_path, CODE)
    write(
        root,
        {
            f"{TPLDIR}/a.md": "---\nname: Bug report\n---\n## Follow-up\n",
            f"{TPLDIR}/b.md": "clean\n",
        },
    )
    msg = pr(root, f"gh pr create {flag} --title t")
    assert msg and "Follow-up" in msg and not msg.startswith(INFRA)


@pytest.mark.parametrize("flag", ["-T tpl.md", "--template=tpl.md", "-T missing", "-T bug.md"])
def test_template_outside_dir_or_missing_is_absent_body(tmp_path, flag):
    root, sha = feature(tmp_path, CODE)
    write(root, {"tpl.md": "## Follow-up\n", f"{TPLDIR}/other.md": "## Follow-up\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, f"gh pr create {flag} --title t") is None


def test_template_without_templates_dir_is_absent_body(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {"tpl.md": "## Follow-up\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create -T tpl.md --title t") is None


@pytest.mark.parametrize("tpl", ["other.md", "matches.md"])
def test_template_does_not_override_acceptance_and_does_not_require_acceptor(tmp_path, tpl):
    root, _ = feature(tmp_path, {**CODE, ".nyra/homologacao.md": "gate: cmd/** deploy/**\n"})
    sha = git(root, "rev-parse", "HEAD")
    write(
        root,
        {
            f"{TPLDIR}/other.md": "## Summary\n",
            f"{TPLDIR}/matches.md": "---\nname: Casa\n---\nok\n",
        },
    )
    statuses(root, sha, reviewer="success")
    assert pr(root, f"gh pr create -T {tpl} --title t") is None


def test_template_dir_subdirectory_is_skipped_and_still_blocks(tmp_path):
    root, _ = feature(tmp_path, CODE)
    write(root, {f"{TPLDIR}/aaa/x.md": "x\n", f"{TPLDIR}/bug.md": "Known limit: x\n"})
    msg = pr(root, "gh pr create -T bug.md --title t")
    assert msg and "Known limit" in msg and not msg.startswith(INFRA)


def test_template_with_only_subdirectory_allows_not_infra(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {f"{TPLDIR}/sub/x.md": "Known limit\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, "gh pr create -T x --title t") is None


def test_template_name_in_body_without_frontmatter_does_not_count(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {f"{TPLDIR}/a.md": "name: Bug report\nKnown limit\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, 'gh pr create -T "Bug report" --title t') is None


def test_template_name_after_frontmatter_does_not_count(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {f"{TPLDIR}/a.md": "---\ntitle: x\n---\nname: Bug report\nKnown limit\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, 'gh pr create -T "Bug report" --title t') is None


def test_template_only_in_cwd_is_not_read(tmp_path):
    root, sha = feature(tmp_path, CODE)
    write(root, {"sub/tpl.md": "## Follow-up\n"})
    statuses(root, sha, reviewer="success", acceptor="success")
    assert (
        gate.check("pr", "gh pr create -T tpl.md", Run(root), found(root), cwd=str(root / "sub"))
        is None
    )


def test_ledger_counts_only_new_open_line(tmp_path):
    root, sha = feature(
        tmp_path, {**CODE, ".nyra/PENDENCIAS.md": "- [x] 2026-12-07 x.go:1: resolved\n"}
    )
    statuses(root, sha, reviewer="success", acceptor="success")
    msg = pr(root, "gh pr create --body 'Known limit: x'")
    assert msg and "Known limit" in msg


LEDGER_OK = {**CODE, ".nyra/PENDENCIAS.md": "- [ ] 2026-12-07 x.go:1: y\n"}
MULTI = [
    'gh pr create -b "intro\nLimitations\n- a"',
    'gh pr create --body "## Summary\nx\n## Limitations\n- y"',
    "gh pr create --body \"$(cat <<'EOF'\n## Summary\nx\n## Limitations\n- y\nEOF\n)\"",
    'gh pr create -b "intro\r\nLimitations\r\n- a"',
]


@pytest.mark.parametrize("cmd", MULTI)
def test_multiline_body_with_limitations_past_first_line_blocks(tmp_path, cmd):
    root, _ = feature(tmp_path, CODE)
    msg = pr(root, cmd)
    assert msg and "imitation" in msg and not msg.startswith(INFRA)


@pytest.mark.parametrize("cmd", MULTI)
def test_multiline_body_with_ledger_line_allows(tmp_path, cmd):
    root, sha = feature(tmp_path, LEDGER_OK)
    statuses(root, sha, reviewer="success", acceptor="success")
    assert pr(root, cmd) is None


@pytest.mark.parametrize(
    "cmd, expected",
    [
        ("cd x\ngit push", [["cd", "x"], ["git", "push"]]),
        ("cd x\r\ngit push", [["cd", "x"], ["git", "push"]]),
        (
            "git add a \\\n  b && git commit -m x",
            [["git", "add", "a", "b"], ["git", "commit", "-m", "x"]],
        ),
        ('echo a; gh pr create -b "ok"', [["echo", "a"], ["gh", "pr", "create", "-b", "ok"]]),
        ('gh pr create -b "a\nb"', [["gh", "pr", "create", "-b", "a\nb"]]),
    ],
)
def test_segments_split_on_newline_outside_quotes_and_keep_inside(cmd, expected):
    assert gate._segments(cmd) == expected


def test_multiline_commit_still_blocks_shortcut_without_ledger(tmp_path):
    root = mkrepo(tmp_path, {".nyra/PENDENCIAS.md": "# Pendencias\n"})
    write(root, {"a.py": "x = 1  # " + "shortcut: x, y\n"})
    git(root, "add", "-A")
    run = Run(root)
    msg = gate.check("commit", "cd repo\ngit commit -m x", run, found(root))
    assert msg and ".nyra/PENDENCIAS.md" in msg and not msg.startswith(INFRA)


def test_pr_message_uses_ledger_format(tmp_path):
    root, _ = feature(tmp_path, CODE)
    assert gate.LEDGER_LINE in pr(root, "gh pr create --body 'TODO: x'")


BODY_MATCH = [
    ("en", "Known limit: x"),
    ("en", "deferred to a follow-up"),
    ("en", "Deferred to later"),
    ("tr", "Kalan işler: x"),
    ("ar", "القيود المعروفة"),
    ("pt", "Pendência: x"),
    ("es", "Limitaciones conocidas: x"),
    ("es", "## Limitaciones\n- x"),
    ("fr", "Hors périmètre"),
    ("de", "Bekannte Einschränkungen"),
    ("it", "Limitazioni note"),
    ("ru", "Известные ограничения"),
    ("uk", "Відомі обмеження"),
    ("tr", "Bilinen sorunlar"),
    ("hu", "Ismert korlátozások"),
    ("af", "Bekende beperkings"),
    ("ga", "Teorainneacha aitheanta"),
    ("ar", "قيود معروفة"),
    ("ja", "既知の制限があります"),
    ("ko", "알려진 제한"),
    ("zh", "已知问题：无 GPU"),
    ("zh-hant", "已知問題"),
]
BODY_NO_MATCH = [
    ("pt", "Revisei todo o fluxo"),
    ("es", "Corrige todo el flujo"),
    ("fr", "Ajoute le bac à sable"),
    ("de", "Fügt Tests hinzu"),
    ("zh", "添加沙箱"),
    ("en", "Removes risk of crash"),
    ("fr", "Le risque de crash est corrigé"),
    ("en", "The undeferred queue"),
    ("en", "Deferred rendering now lazy"),
    ("en", "deferred import"),
    ("tr", "yapılacaklar listesi"),
    ("it", "Aggiunge i test"),
    ("ru", "Добавляет тесты"),
    ("uk", "Додає тести"),
    ("tr", "Testleri ekler"),
    ("hu", "Teszteket ad hozzá"),
    ("af", "Voeg toetse by"),
    ("ga", "Cuireann sé tástálacha leis"),
    ("ar", "يضيف اختبارات"),
    ("ja", "サンドボックスを追加"),
    ("ko", "샌드박스 추가"),
    ("zh-hant", "新增沙箱"),
]
REPLY_MATCH = [
    ("en", "Not verified: the error path"),
    ("en", "There is a risk of regression"),
    ("en", "Caveat: timeout"),
    ("en", "Used a shortcut in the parser"),
    ("en", "Known limit: x"),
    ("ar", "الخطر كبير"),
    ("ar", "بخطر"),
    ("pt", "Não verificado"),
    ("es", "No verificado"),
    ("es", "Riesgo de regresión"),
    ("fr", "Non vérifié"),
    ("de", "Nicht geprüft"),
    ("it", "Non verificato"),
    ("ru", "Не проверено"),
    ("uk", "Не перевірено"),
    ("tr", "Doğrulanmadı"),
    ("hu", "Nem ellenőrzött"),
    ("af", "Nie geverifieer nie"),
    ("ga", "Gan fíorú"),
    ("ar", "لم يتم التحقق"),
    ("ja", "未検証"),
    ("ko", "미검증"),
    ("zh", "未验证"),
    ("zh", "存在风险"),
    ("zh-hant", "未驗證"),
]
REPLY_NO_MATCH = [
    ("en", "Done. All 36 tests pass."),
    ("en", "Brisk refactor of the parser"),
    ("en", "A riskless change"),
    ("pt", "Pronto, 36 testes passaram."),
    ("es", "Listo, pasan las 36 pruebas."),
    ("zh", "完成，36 个测试通过。"),
    ("ja", "テストは全部通りました。"),
    ("fr", "Terminé, 36 tests passent."),
    ("de", "Fertig, alle 36 Tests bestehen."),
    ("it", "Fatto, 36 test superati."),
    ("ru", "Готово, 36 тестов прошли."),
    ("uk", "Готово, 36 тестів пройшли."),
    ("tr", "Bitti, 36 test geçti."),
    ("hu", "Kész, mind a 36 teszt átment."),
    ("af", "Klaar, al 36 toetse slaag."),
    ("ga", "Déanta, rith na 36 tástáil."),
    ("ar", "تم، نجحت جميع الاختبارات."),
    ("ko", "완료, 36개 테스트 통과."),
    ("zh-hant", "完成，36 個測試通過。"),
]


def _texts(cases):
    return [pytest.param(t, id=f"{lang}-{t[:20]}") for lang, t in cases]


@pytest.mark.parametrize("text", _texts(BODY_MATCH))
def test_pending_body_per_language_matches(text):
    assert gate.PENDING_BODY.search(text)


@pytest.mark.parametrize("text", _texts(BODY_NO_MATCH))
def test_pending_body_per_language_no_match(text):
    assert not gate.PENDING_BODY.search(text)


@pytest.mark.parametrize("text", _texts(REPLY_MATCH))
def test_pending_reply_per_language_matches(text):
    assert gate.PENDING_REPLY.search(text)


@pytest.mark.parametrize("text", _texts(REPLY_NO_MATCH))
def test_pending_reply_per_language_no_match(text):
    assert not gate.PENDING_REPLY.search(text)


def test_every_table_language_has_match_and_no_match_case():
    body = set(gate._BODY_TERMS) | set(gate._BODY_CJK)
    reply = set(gate._REPLY_TERMS) | set(gate._REPLY_CJK)
    assert body - {lang for lang, _ in BODY_MATCH} == set()
    assert body - {lang for lang, _ in BODY_NO_MATCH} == set()
    assert reply - {lang for lang, _ in REPLY_MATCH} == set()
    assert reply - {lang for lang, _ in REPLY_NO_MATCH} == set()


def test_ledger_line_has_limit_trigger_origin():
    assert all(k in gate.LEDGER_LINE for k in ("limit:", "trigger:", "origin:"))


def _only_key_pattern(key, terms, cjk):
    # one language's terms alone, built like gate._alt (\b for word scripts, plain substring for CJK)
    if key in terms:
        return re.compile(r"(?i:\b(?:" + "|".join(terms[key]) + r")\b)")
    return re.compile("|".join(map(re.escape, cjk[key])))


@pytest.mark.parametrize(
    "cases, terms, cjk",
    [
        (BODY_MATCH, gate._BODY_TERMS, gate._BODY_CJK),
        (REPLY_MATCH, gate._REPLY_TERMS, gate._REPLY_CJK),
    ],
)
def test_every_key_has_a_matching_case_only_its_own_terms_catch(cases, terms, cjk):
    keys = {*terms, *cjk}
    pats = {k: _only_key_pattern(k, terms, cjk) for k in keys}
    for key in sorted(keys):
        others = [p for k, p in pats.items() if k != key]
        assert any(
            lang == key and pats[key].search(text) and not any(o.search(text) for o in others)
            for lang, text in cases
        ), key
