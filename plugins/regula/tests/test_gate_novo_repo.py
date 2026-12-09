"""regula: gate.where com `~` e push em repo novo / branch nova, com repos git reais e remote bare."""

import subprocess

import pytest

import gate
from test_gate import pre, setup
from test_gate_pr import Run, commit, found, git, mkrepo, write
from test_hooks import hooks  # noqa: F401  (fixture)

LEDGER = ".nyra/PENDENCIAS.md"
SHORTCUT = {"a.py": "x = 1  # short" "cut: x, y\n"}


@pytest.mark.parametrize("command,want", [
    ("cd ~/code-repos/h/s && git hermes-commit -q -m x", "~/code-repos/h/s"),
    ("cd ~ && git commit -m x", "~"),
    ("pushd ~/r && git commit -m x", "~/r"),
    ("git -C ~/r commit -m x", "~/r"),
    ("git -C ~ commit -m x", "~"),
    ("cd sub && git commit -m x", "/cwd/sub"),
    ("git -C sub commit -m x", "/cwd/sub"),
    ("cd /abs && git commit -m x", "/abs"),
    ("git commit -m x", "/cwd"),
])
def test_where_til_nao_e_juntado_ao_cwd(command, want):
    assert gate.where(command, "/cwd", "commit") == want


def test_gate_resolve_til_do_cd_no_terminal(hooks, monkeypatch, tmp_path):  # HOME == tmp_path (fixture)
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    write(repo, {**SHORTCUT, ".nyra/.keep": ""})
    git(repo, "add", "-A")

    def runner(task_id, cwd):
        return lambda command, timeout: (lambda r: (r.returncode, r.stdout))(
            subprocess.run(command, shell=True, cwd=cwd or tmp_path, capture_output=True, text=True))

    setup(hooks, cwd=str(tmp_path / "elsewhere"), warm=False)
    hooks._runner = runner
    monkeypatch.setattr(hooks, "_live", lambda task_id: True)
    got = pre(hooks, "terminal", command="cd ~/repo && git commit -m x")
    assert got and got["action"] == "block" and ".nyra/pending.md" in got["message"], got


def remote(tmp_path, root):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    git(root, "remote", "add", "origin", str(bare))


def push_data(root):
    return gate._remote(Run(root), found(root), "push", "git push")


def test_push_repo_novo_sem_commit_tem_diff_vazio(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    remote(tmp_path, root)
    data = push_data(root)
    assert data["diff"] == "" and "error" not in data


def test_push_repo_novo_com_dois_commits_nunca_enviados_diff_tem_os_dois(tmp_path):
    root = mkrepo(tmp_path, {"first.txt": "um\n"}, bare=False)
    remote(tmp_path, root)
    commit(root, {"second.txt": "dois\n"})
    diff = push_data(root)["diff"]
    assert "+um" in diff and "+dois" in diff


def test_push_repo_novo_barra_shortcut_sem_livro(tmp_path):
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"}, bare=False)
    remote(tmp_path, root)
    commit(root, SHORTCUT)
    msg = gate.check("push", "git push", Run(root), found(root))
    assert msg and LEDGER in msg and not msg.startswith(gate.INFRA)


def test_push_repo_novo_sem_shortcut_libera(tmp_path):
    root = mkrepo(tmp_path, bare=False)
    remote(tmp_path, root)
    commit(root, {"a.py": "x = 1\n"})
    assert gate.check("push", "git push", Run(root), found(root)) is None


def test_push_branch_nova_sem_upstream_diff_so_com_o_commit_novo(tmp_path):
    root = mkrepo(tmp_path, {"old.txt": "historico\n"})
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"new.txt": "novo\n"})
    diff = push_data(root)["diff"]
    assert "+novo" in diff and "historico" not in diff


def test_push_branch_nova_barra_shortcut_do_commit_novo(tmp_path):
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, SHORTCUT)
    msg = gate.check("push", "git push", Run(root), found(root))
    assert msg and LEDGER in msg


def test_push_com_upstream_diff_e_so_o_que_falta_enviar(tmp_path):
    root = mkrepo(tmp_path, {"old.txt": "historico\n"})
    commit(root, {"sent.txt": "enviado\n"})
    git(root, "push", "-q")
    commit(root, {"pend.txt": "pendente\n"})
    diff = push_data(root)["diff"]
    assert "+pendente" in diff and "enviado" not in diff and "historico" not in diff


def test_push_com_upstream_sem_commit_novo_diff_vazio(tmp_path):
    root = mkrepo(tmp_path)
    assert push_data(root)["diff"] == ""


def sem_origin_head(tmp_path, head="main"):
    root = mkrepo(tmp_path, {"a.py": "x = 1\n"}, bare=False)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", head, str(bare)], check=True)
    git(root, "remote", "add", "origin", str(bare))
    git(root, "push", "-q", "origin", "main")
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, {"b.py": "y = 2\n"})
    git(root, "push", "-q", "origin", "feat")
    assert subprocess.run(["git", "-C", str(root), "symbolic-ref", "-q", "refs/remotes/origin/HEAD"]).returncode != 0
    return root


def test_pr_clone_de_repo_vazio_acha_a_base_no_remoto(tmp_path):
    root = sem_origin_head(tmp_path)
    msg = gate.check("pr", "gh pr create --fill", Run(root), found(root))
    assert msg and "lacks regula/review" in msg and not msg.startswith(gate.INFRA)


def test_pr_base_explicita_nao_consulta_o_remoto(tmp_path):
    root = sem_origin_head(tmp_path, head="nada")
    msg = gate.check("pr", "gh pr create --base main --fill", Run(root), found(root))
    assert msg and "lacks regula/review" in msg


def test_push_sem_upstream_considera_so_o_origin_e_barra_commit_que_so_outro_remoto_tem(tmp_path):
    root = mkrepo(tmp_path, {LEDGER: "# Pendencias\n"})
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(other)], check=True)
    git(root, "remote", "add", "other", str(other))
    git(root, "checkout", "-q", "-b", "feat")
    commit(root, SHORTCUT)
    git(root, "push", "-q", "other", "feat")
    msg = gate.check("push", "git push origin feat", Run(root), found(root))
    assert msg and LEDGER in msg


def test_pr_remoto_sem_head_da_erro_claro(tmp_path):
    root = sem_origin_head(tmp_path, head="nada")
    msg = gate.check("pr", "gh pr create --fill", Run(root), found(root))
    assert msg and msg.startswith(gate.INFRA) and "default branch of origin" in msg and "--base" in msg
