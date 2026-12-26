"""Ferramentas de leitura próprias da esteira (Read, Grep e Glob).

O git é de verdade e as buscas rodam nos backends Python puro, git e rg (este só quando
instalado). Os testes conferem a definição neutra das ferramentas, os limites com aviso de
corte, as fugas do workspace (``..``, absoluto, symlinks e ``.git``), a Activity emitida e a
interrupção de uma regex catastrófica sem travar o event loop.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.pipeline.llm import tools
from app.pipeline.llm.base import Activity
from tests.conftest import git

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16 + b"IHDR"
PDF_BYTES = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<<>>\nendobj\n"

MAIN_PY = (
    "import os\n"
    "\n"
    "TOKEN = 'abc'\n"
    "\n"
    "def main():\n"
    "    return TOKEN\n"
)


@pytest.fixture
def ws(tmp_path):
    """Workspace git com um projeto pequeno e, ao lado, uma pasta de fora com um segredo."""
    root = tmp_path / "ws"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "app").mkdir()
    (root / "app" / "main.py").write_text(MAIN_PY, encoding="utf-8")
    (root / "app" / "util.py").write_text("def ajuda():\n    return 1\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "readme.md").write_text("# Leia-me\n\nUse o TOKEN com cuidado.\n",
                                             encoding="utf-8")
    (root / "-dir").mkdir()
    (root / "-dir" / "dentro.txt").write_text("TOKEN no -dir\n", encoding="utf-8")
    (root / "flags.txt").write_text("--files e -e literal\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SEGREDO TOKEN\n", encoding="utf-8")
    return SimpleNamespace(root=root, outside=outside)


@pytest.fixture(params=["python", "git", "rg"])
def backend(request, monkeypatch):
    if request.param == "rg" and shutil.which("rg") is None:
        pytest.skip("rg não instalado")
    monkeypatch.setattr(tools, "_find_backend", lambda root: request.param)
    return request.param


def run(name, params, workspace, events=None):
    return asyncio.run(tools.run_tool(
        name, params, workspace, on_activity=events.append if events is not None else None))


def commit_links(ws):
    """Symlinks para fora (pasta e arquivo), comitados no git."""
    (ws.root / "linkdir").symlink_to(ws.outside, target_is_directory=True)
    (ws.root / "leak.txt").symlink_to(ws.outside / "secret.txt")
    git(ws.root, "add", "-A")
    git(ws.root, "commit", "-q", "-m", "links")


def assert_no_leak(result, ws):
    assert str(ws.outside) not in result.text
    assert "SEGREDO" not in result.text


# ── definição das ferramentas ──
def test_definicoes_neutras_das_ferramentas():
    assert [spec.name for spec in tools.TOOL_SPECS] == ["Read", "Grep", "Glob"]
    required = {"Read": ["file_path"], "Grep": ["pattern"], "Glob": ["pattern"]}
    for spec in tools.TOOL_SPECS:
        assert spec.description.strip()
        assert spec.parameters["type"] == "object"
        assert spec.parameters["required"] == required[spec.name]
        assert set(spec.parameters["required"]) <= set(spec.parameters["properties"])
        assert spec.parameters["additionalProperties"] is False
    json.dumps([{"name": s.name, "description": s.description, "parameters": s.parameters}
                for s in tools.TOOL_SPECS])
    assert tools.get_spec("Read") is tools.TOOL_SPECS[0]
    assert tools.get_spec("X") is None


# ── Read ──
def test_read_devolve_linhas_numeradas(ws):
    result = run("Read", {"file_path": "app/main.py"}, ws.root)
    assert not result.is_error
    assert result.text.startswith("     1\timport os")
    assert "     3\tTOKEN = 'abc'" in result.text
    assert result.data is None


def test_read_com_offset_e_limit(ws):
    result = run("Read", {"file_path": "app/main.py", "offset": 3, "limit": 2}, ws.root)
    assert "     3\tTOKEN" in result.text
    assert "     4\t" in result.text
    assert "     2\t" not in result.text
    assert "     5\t" not in result.text
    assert "offset=5" in result.text


def test_read_de_arquivo_grande_vem_em_partes(ws, monkeypatch):
    monkeypatch.setattr(tools, "READ_DEFAULT_LIMIT", 10)
    (ws.root / "grande.txt").write_text("".join(f"linha {i}\n" for i in range(1, 26)))
    result = run("Read", {"file_path": "grande.txt"}, ws.root)
    assert "    10\tlinha 10" in result.text
    assert "    11\t" not in result.text
    assert "offset=11" in result.text and "limit=10" in result.text


def test_read_corta_pelo_tamanho_do_resultado(ws, monkeypatch):
    monkeypatch.setattr(tools, "MAX_RESULT_CHARS", 40)
    result = run("Read", {"file_path": "app/main.py"}, ws.root)
    assert "[parte: linhas 1–" in result.text
    assert "offset=" in result.text
    assert "     6\t" not in result.text


def test_read_corta_linha_longa(ws, monkeypatch):
    monkeypatch.setattr(tools, "MAX_LINE_CHARS", 20)
    (ws.root / "longa.txt").write_text("x" * 100 + "\nfim\n")
    result = run("Read", {"file_path": "longa.txt"}, ws.root)
    first, second = result.text.splitlines()[:2]
    assert first.endswith("[linha cortada]")
    assert first.startswith("     1\t" + "x" * 20)
    assert second == "     2\tfim"


def test_read_arquivo_vazio(ws):
    (ws.root / "vazio.txt").write_text("")
    result = run("Read", {"file_path": "vazio.txt"}, ws.root)
    assert "arquivo vazio" in result.text
    assert not result.is_error


def test_read_encoding_invalido_nao_lanca(ws):
    (ws.root / "latin.txt").write_bytes(b"ol\xe1\n")
    result = run("Read", {"file_path": "latin.txt"}, ws.root)
    assert "\ufffd" in result.text
    assert "encoding inválido" in result.text


def test_read_binario_vira_mensagem(ws):
    (ws.root / "dados.bin").write_bytes(b"abc\x00def")
    result = run("Read", {"file_path": "dados.bin"}, ws.root)
    assert "arquivo binário" in result.text
    assert result.data is None


def test_read_imagem_e_pdf_voltam_como_binario(ws):
    (ws.root / "img.png").write_bytes(PNG_BYTES)
    (ws.root / "doc.pdf").write_bytes(PDF_BYTES)
    image = run("Read", {"file_path": "img.png"}, ws.root)
    assert not image.is_error
    assert image.data == PNG_BYTES and image.media_type == "image/png"
    pdf = run("Read", {"file_path": "doc.pdf"}, ws.root)
    assert pdf.data == PDF_BYTES and pdf.media_type == "application/pdf"


def test_read_imagem_grande_demais(ws, monkeypatch):
    monkeypatch.setattr(tools, "MAX_BINARY_BYTES", 10)
    (ws.root / "img.png").write_bytes(PNG_BYTES)
    result = run("Read", {"file_path": "img.png"}, ws.root)
    assert "grande demais" in result.text
    assert result.data is None and result.is_error


def test_read_pasta_e_inexistente(ws):
    folder = run("Read", {"file_path": "app"}, ws.root)
    assert "é uma pasta" in folder.text and folder.is_error
    missing = run("Read", {"file_path": "nao_existe.py"}, ws.root)
    assert "não encontrado" in missing.text and missing.is_error


def test_read_aceita_caminho_absoluto_dentro_do_repositorio(ws):
    result = run("Read", {"file_path": str(ws.root / "app" / "main.py")}, ws.root)
    assert not result.is_error
    assert "TOKEN" in result.text


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                    reason="root lê qualquer arquivo")
def test_read_sem_permissao(ws):
    target = ws.root / "fechado.txt"
    target.write_text("segredo local\n")
    target.chmod(0)
    try:
        result = run("Read", {"file_path": "fechado.txt"}, ws.root)
    finally:
        target.chmod(0o644)
    assert "sem permissão" in result.text and result.is_error


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="sem suporte a FIFO")
def test_read_fifo_nao_trava(ws):
    os.mkfifo(ws.root / "fila")
    start = time.monotonic()
    result = run("Read", {"file_path": "fila"}, ws.root)
    assert "não é um arquivo comum" in result.text and result.is_error
    assert time.monotonic() - start < 5


@pytest.mark.parametrize("params, trecho", [
    ({}, "file_path"),
    ({"file_path": 3}, "file_path"),
    ({"file_path": "app/main.py", "offset": "2"}, "offset"),
    ({"file_path": "app/main.py", "offset": True}, "offset"),
    ({"file_path": "app/main.py", "limit": 0}, "limit"),
    ("app/main.py", "parâmetros inválidos"),
])
def test_read_parametros_invalidos_viram_texto(ws, params, trecho):
    result = run("Read", params, ws.root)
    assert result.is_error
    assert trecho in result.text


# ── fugas no Read ──
@pytest.mark.parametrize("case", ["dotdot", "absoluto", "link_arquivo", "link_pasta",
                                  "git", "GIT"])
def test_read_recusa_fuga_do_workspace(ws, case):
    if case == "dotdot":
        raw = "../outside/secret.txt"
    elif case == "absoluto":
        raw = str(ws.outside / "secret.txt")
    elif case == "link_arquivo":
        (ws.root / "leak.txt").symlink_to(ws.outside / "secret.txt")
        raw = "leak.txt"
    elif case == "link_pasta":
        (ws.root / "linkdir").symlink_to(ws.outside, target_is_directory=True)
        raw = "linkdir/secret.txt"
    elif case == "git":
        raw = ".git/config"
    else:
        raw = ".GIT/config"
    result = run("Read", {"file_path": raw}, ws.root)
    assert result.is_error
    assert_no_leak(result, ws)


def test_read_aceita_symlink_interno(ws):
    (ws.root / "alias.py").symlink_to(ws.root / "app" / "main.py")
    result = run("Read", {"file_path": "alias.py"}, ws.root)
    assert not result.is_error
    assert "TOKEN = 'abc'" in result.text


def test_workspace_ausente_vira_texto(tmp_path):
    for workspace in (None, tmp_path / "nao-existe"):
        result = run("Read", {"file_path": "a.py"}, workspace)
        assert result.is_error
        assert result.text == "workspace indisponível"


# ── Grep ──
def test_grep_formato_das_ocorrencias(ws, backend):
    result = run("Grep", {"pattern": "TOKEN"}, ws.root)
    assert not result.is_error
    lines = result.text.splitlines()
    assert "app/main.py:3: TOKEN = 'abc'" in lines
    assert "app/main.py:6:     return TOKEN" in lines
    assert "docs/readme.md:3: Use o TOKEN com cuidado." in lines
    assert not any(line.startswith("./") for line in lines)


def test_grep_ignore_case(ws, backend):
    assert "nenhuma ocorrência" in run("Grep", {"pattern": "token"}, ws.root).text
    result = run("Grep", {"pattern": "token", "ignore_case": True}, ws.root)
    assert "app/main.py:3:" in result.text


def test_grep_filtra_por_glob(ws, backend):
    only_py = run("Grep", {"pattern": "TOKEN", "glob": "*.py"}, ws.root)
    lines = only_py.text.splitlines()
    assert lines and all(line.startswith("app/main.py:") for line in lines)
    braces = run("Grep", {"pattern": "TOKEN", "glob": "**/*.{py,md}"}, ws.root)
    assert "app/main.py:3:" in braces.text
    assert "docs/readme.md:3:" in braces.text
    assert "-dir/" not in braces.text


def test_grep_restringe_ao_path(ws, backend):
    result = run("Grep", {"pattern": "TOKEN", "path": "app"}, ws.root)
    lines = result.text.splitlines()
    assert lines and all(line.startswith("app/") for line in lines)


def test_grep_path_com_hifen_nao_vira_opcao(ws, backend):
    result = run("Grep", {"pattern": "TOKEN", "path": "-dir"}, ws.root)
    assert result.text.splitlines() == ["-dir/dentro.txt:1: TOKEN no -dir"]


def test_grep_padrao_com_hifen_nao_vira_opcao(ws, backend):
    files = run("Grep", {"pattern": "--files"}, ws.root)
    assert "flags.txt:1: --files e -e literal" in files.text
    dash_e = run("Grep", {"pattern": "-e"}, ws.root)
    assert not dash_e.is_error
    assert "flags.txt:1:" in dash_e.text


def test_grep_regex_invalida(ws, backend):
    result = run("Grep", {"pattern": "("}, ws.root)
    assert result.is_error
    assert "regex inválida" in result.text


def test_grep_ignora_symlinks_para_fora(ws, backend):
    commit_links(ws)
    result = run("Grep", {"pattern": "TOKEN"}, ws.root)
    assert "app/main.py:3:" in result.text
    assert "linkdir" not in result.text and "leak.txt" not in result.text
    assert_no_leak(result, ws)


def test_grep_nao_busca_no_git(ws, backend):
    (ws.root / ".git" / "marca.txt").write_text("MARCA_INTERNA_GIT\n")
    assert "nenhuma ocorrência" in run("Grep", {"pattern": "MARCA_INTERNA_GIT"}, ws.root).text
    result = run("Grep", {"pattern": "Unnamed repository"}, ws.root)
    assert "Unnamed" not in result.text


def test_grep_pula_binario(ws, backend):
    (ws.root / "bin.dat").write_bytes(b"TOKEN\x00binario\n")
    result = run("Grep", {"pattern": "TOKEN"}, ws.root)
    assert "bin.dat" not in result.text
    assert "app/main.py:3:" in result.text


def test_grep_limite_de_resultados(ws, backend, monkeypatch):
    monkeypatch.setattr(tools, "MAX_RESULTS", 2)
    (ws.root / "many.txt").write_text("REPETE\n" * 5)
    result = run("Grep", {"pattern": "REPETE"}, ws.root)
    matches = [line for line in result.text.splitlines() if line.startswith("many.txt:")]
    assert len(matches) == 2
    assert "resultado cortado" in result.text


def test_grep_corta_linha_longa(ws, backend, monkeypatch):
    monkeypatch.setattr(tools, "MAX_LINE_CHARS", 10)
    result = run("Grep", {"pattern": "TOKEN", "path": "docs"}, ws.root)
    assert result.text.startswith("docs/readme.md:3: Use o TOKE")
    assert "[linha cortada]" in result.text


def test_grep_sem_ocorrencia(ws, backend):
    result = run("Grep", {"pattern": "NADA_DISSO_AQUI"}, ws.root)
    assert result.text == "nenhuma ocorrência encontrada"
    assert not result.is_error


def test_grep_path_fora_do_repositorio(ws, backend):
    result = run("Grep", {"pattern": "TOKEN", "path": "../outside"}, ws.root)
    assert result.is_error
    assert_no_leak(result, ws)


# ── Glob ──
def test_glob_devolve_caminhos_relativos_ordenados(ws, backend):
    result = run("Glob", {"pattern": "**/*.py"}, ws.root)
    assert result.text.splitlines() == ["app/main.py", "app/util.py"]


def test_glob_com_path(ws, backend):
    result = run("Glob", {"pattern": "*.py", "path": "app"}, ws.root)
    assert result.text.splitlines() == ["app/main.py", "app/util.py"]


def test_glob_nao_lista_git(ws, backend):
    lines = run("Glob", {"pattern": "**/*"}, ws.root).text.splitlines()
    assert "flags.txt" in lines and "-dir/dentro.txt" in lines
    assert not any(line.lower().startswith(".git") for line in lines)


def test_glob_ignora_symlink_de_pasta_para_fora(ws, backend):
    commit_links(ws)
    result = run("Glob", {"pattern": "**/*"}, ws.root)
    lines = result.text.splitlines()
    assert "app/main.py" in lines
    assert not any(line.startswith("linkdir") or line == "leak.txt" for line in lines)
    assert_no_leak(result, ws)


@pytest.mark.parametrize("pattern", ["../*", "/etc/*"])
def test_glob_recusa_padrao_de_fora(ws, backend, pattern):
    result = run("Glob", {"pattern": pattern}, ws.root)
    assert result.is_error
    assert "padrão de glob inválido" in result.text


def test_glob_path_precisa_ser_pasta(ws, backend):
    result = run("Glob", {"pattern": "*", "path": "flags.txt"}, ws.root)
    assert result.is_error
    assert "precisa ser uma pasta" in result.text


def test_glob_limite_de_resultados(ws, backend, monkeypatch):
    monkeypatch.setattr(tools, "MAX_RESULTS", 1)
    result = run("Glob", {"pattern": "**/*"}, ws.root)
    lines = result.text.splitlines()
    assert len([line for line in lines if not line.startswith("[")]) == 1
    assert "resultado cortado" in result.text


def test_glob_sem_resultado(ws, backend):
    result = run("Glob", {"pattern": "**/*.rs"}, ws.root)
    assert result.text == "nenhum arquivo encontrado"


# ── Activity e robustez ──
def test_read_emite_activity(ws):
    events = []
    run("Read", {"file_path": "app/main.py"}, ws.root, events)
    assert events == [Activity("read", "app/main.py")]


def test_grep_e_glob_emitem_activity_de_busca(ws):
    events = []
    run("Grep", {"pattern": "TOKEN", "path": "app"}, ws.root, events)
    run("Grep", {"pattern": "TOKEN"}, ws.root, events)
    run("Glob", {"pattern": "*.py"}, ws.root, events)
    assert events == [
        Activity("search", "TOKEN", tool="Grep", path="app"),
        Activity("search", "TOKEN", tool="Grep", path=""),
        Activity("search", "*.py", tool="Glob", path=""),
    ]


def test_callback_com_erro_nao_derruba_a_ferramenta(ws):
    def boom(_activity):
        raise RuntimeError("callback quebrado")

    result = asyncio.run(tools.run_tool("Read", {"file_path": "app/main.py"}, ws.root,
                                        on_activity=boom))
    assert not result.is_error
    assert "TOKEN = 'abc'" in result.text


def test_ferramenta_desconhecida(ws):
    result = run("Write", {"file_path": "x"}, ws.root)
    assert result.is_error
    assert "ferramenta desconhecida" in result.text


def test_regex_catastrofica_e_interrompida_sem_travar(ws, monkeypatch):
    monkeypatch.setattr(tools, "_find_backend", lambda root: "python")
    (ws.root / "redos.txt").write_text(("a" * 40 + "b\n") * 5)

    async def main():
        await asyncio.wait_for(tools.run_tool("Grep", {"pattern": "(a+)+$"}, ws.root), 0.5)

    start = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(main())
    assert time.monotonic() - start < 10


def test_importar_o_pacote_llm_nao_carrega_as_ferramentas():
    project_root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        [sys.executable, "-c",
         "import sys, app.pipeline.llm; print('app.pipeline.llm.tools' in sys.modules)"],
        cwd=project_root, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "False"
