"""Operações git contra um remoto de verdade: nada do que uma pessoa fez no PR se perde."""
import subprocess

import pytest

from app.processes import git_ops
from tests.conftest import git

BRANCH = "feat/tarefa-abc123"


@pytest.fixture
def repo(tmp_path, origin):
    """Workspace com uma entrega já enviada na branch da tarefa."""
    path = tmp_path / "ws"
    assert git_ops.clone("github.com/acme/api", path, branch="main")[0]
    assert git_ops.checkout_new_branch(path, BRANCH)[0]
    deliver(path, "app/a.py", "a = 1\n")
    assert git_ops.push(path, BRANCH)[0]
    return path


def deliver(repo, name, content):
    (repo / name).write_text(content)
    assert git_ops.stage(repo, [name]) == []
    assert git_ops.commit_staged(repo, f"altera {name}")[0]


@pytest.fixture
def person(tmp_path, origin):
    """Clone de outra pessoa, que trabalha direto na branch do PR."""
    def commit(name, content, branch=BRANCH, rewrite=False):
        path = tmp_path / "pessoa"
        if not path.exists():
            subprocess.run(["git", "clone", "-q", str(origin), str(path)], check=True)
        git(path, "fetch", "-q", "origin")
        git(path, "checkout", "-q", "-B", branch, f"origin/{branch}")
        (path / name).write_text(content)
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", f"pessoa: {name}", *(["--amend"] if rewrite else []))
        git(path, "push", "-q", *(["--force"] if rewrite else []), "origin", branch)
    return commit


def remote_file(origin, name, branch=BRANCH):
    return git(origin, "show", f"{branch}:{name}")


# ── caminhos ──
@pytest.mark.parametrize("raw", ["../fora.py", "/etc/passwd", ".git/hooks/pre-commit", "sub/.git/config", "", "."])
def test_safe_path_recusa(tmp_path, raw):
    with pytest.raises(git_ops.UnsafePathError):
        git_ops.safe_path(tmp_path, raw)


def test_safe_path_recusa_link_para_fora(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "link").symlink_to(tmp_path)
    with pytest.raises(git_ops.UnsafePathError):
        git_ops.safe_path(repo, "link/x.py")


def test_safe_path_aceita_absoluto_do_repositorio_e_nomes_parecidos(tmp_path):
    assert git_ops.relative_path(tmp_path, f"{tmp_path}/app/x.py") == "app/x.py"
    assert git_ops.relative_path(tmp_path, ".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert git_ops.relative_path(tmp_path, ".gitignore") == ".gitignore"


# ── clone e commit ──
def test_clone_descarta_clone_incompleto(tmp_path, origin):
    dest = tmp_path / "parcial"
    dest.mkdir()
    (dest / "lixo").touch()
    ok, out = git_ops.clone("x", dest, branch="main")
    assert ok, out
    assert (dest / "app").is_dir() and not (dest / "lixo").exists()


def test_so_arquivos_da_entrega_entram_no_commit(repo):
    (repo / ".gitignore").write_text("*.log\n")
    (repo / ".coverage").write_text("artefato de teste")
    (repo / "x.log").write_text("ignorado")
    (repo / "[id].py").write_text("ok = 1\n")
    assert git_ops.stage(repo, ["x.log", "[id].py"]) == ["x.log"]
    assert git_ops.commit_staged(repo, "entrega")[0]
    assert git(repo, "show", "--name-only", "--format=", "HEAD") == "[id].py"


def test_commit_sem_nada_preparado_da_certo_e_nao_cria_commit(repo):
    before = git_ops.head_sha(repo)
    assert git_ops.commit_staged(repo, "vazio") == (True, "")
    assert git_ops.head_sha(repo) == before


# ── push e sincronização ──
def test_push_incorpora_commit_feito_no_pr(repo, origin, person):
    person("b.py", "da pessoa\n")
    deliver(repo, "app/c.py", "c = 1\n")
    ok, out = git_ops.push(repo, BRANCH)
    assert ok, out
    assert remote_file(origin, "b.py") == "da pessoa"
    assert remote_file(origin, "app/c.py") == "c = 1"


def test_push_com_conflito_para_sem_perder_nenhum_lado(repo, origin, person):
    person("app/a.py", "a = 'pessoa'\n")
    deliver(repo, "app/a.py", "a = 'esteira'\n")
    ok, out = git_ops.push(repo, BRANCH)
    assert not ok and "conflitam" in out
    assert remote_file(origin, "app/a.py") == "a = 'pessoa'"
    assert (repo / "app/a.py").read_text() == "a = 'esteira'\n"     # merge desfeito


def test_sincronizar_traz_commits_e_aceita_historico_reescrito(repo, person):
    pushed = git_ops.head_sha(repo)
    person("b.py", "um\n")
    assert git_ops.sync_with_remote(repo, BRANCH, "main", pushed)[0]
    assert (repo / "b.py").read_text() == "um\n"

    pushed = git_ops.head_sha(repo)
    person("b.py", "reescrito\n", rewrite=True)
    assert git_ops.sync_with_remote(repo, BRANCH, "main", pushed)[0]
    assert (repo / "b.py").read_text() == "reescrito\n"


def test_arquivos_alterados_ignoram_o_que_entrou_na_base(repo, person):
    person("outro.py", "x\n", branch="main")
    pushed = git_ops.head_sha(repo)
    assert git_ops.sync_with_remote(repo, BRANCH, "main", pushed)[0]
    assert git_ops.changed_files(repo, "main") == ["app/a.py"]
    git(repo, "merge", "-q", "--no-edit", "origin/main")             # "Update branch" no GitHub
    assert git_ops.changed_files(repo, "main") == ["app/a.py"]


# ── leitura para os prompts ──
def test_read_files_nao_corta_arquivo_grande(tmp_path):
    (tmp_path / "grande.py").write_text("x" * 500)
    (tmp_path / "pequeno.py").write_text("ok")
    (tmp_path / "binario").write_bytes(b"\0\1")
    text = git_ops.read_files(tmp_path, ["grande.py", "pequeno.py", "binario", "../fora", "nao_existe"],
                              max_file_chars=100)
    assert "ok" in text and "xxx" not in text
    assert "abra com Read" in text and "- grande.py" in text
    assert "binario" not in text and "fora" not in text
