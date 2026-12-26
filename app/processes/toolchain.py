"""Detecção de toolchain e execução de build + testes + lint.

Detecta a stack do repositório clonado pelos arquivos-marcadores e devolve os
comandos apropriados (argv). O Coder (task-06) usa ``detect()`` como palpite e
DECIDE a toolchain, gravando-a em ``coder_output.json`` (``toolchain``); as etapas
de testes (task-07) e lint (task-09) consomem essa decisão via ``resolve()``.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Optional

# Chaves de comando (valores são argv: list[str]) + "name".
_CMD_KEYS = ("build", "test", "format", "lint")

# Onde um projeto Python declara o que instala.
_PYTHON_DEPS = ("requirements*.txt", "requirements/*.txt", "pyproject.toml", "setup.py", "setup.cfg",
                "tox.ini", "Pipfile", "Dockerfile")


def _uses_pytest_cov(repo: Path) -> bool:
    """O projeto declara o pytest-cov? Sem o plugin, ``pytest --cov`` nem começa."""
    return any(
        re.search(r"pytest[-_]cov", path.read_text(encoding="utf-8", errors="replace"), re.IGNORECASE)
        for pattern in _PYTHON_DEPS for path in repo.glob(pattern) if path.is_file())


def _find_in_subdir(repo: Path) -> Optional[dict]:
    """Procura build files em subdiretórios de primeiro nível."""
    if not repo or not repo.is_dir():
        return None
    for sub in sorted(repo.iterdir()):
        if not sub.is_dir() or sub.name.startswith("."):
            continue
        if (sub / "pom.xml").exists():
            prefix = sub.name
            if (sub / "mvnw").exists():
                build_cmd = ["sh", f"./{prefix}/mvnw", "compile", "-f", f"{prefix}/pom.xml"]
                test_cmd  = ["sh", f"./{prefix}/mvnw", "test",    "-f", f"{prefix}/pom.xml"]
            else:
                build_cmd = ["mvn", "compile", "-f", f"{prefix}/pom.xml"]
                test_cmd  = ["mvn", "test",    "-f", f"{prefix}/pom.xml"]
            return {"name": "maven", "build": build_cmd, "test": test_cmd,
                    "format": None, "lint": None}
        if (sub / "build.gradle").exists() or (sub / "build.gradle.kts").exists():
            prefix = sub.name
            if (sub / "gradlew").exists():
                build_cmd = ["sh", f"./{prefix}/gradlew", "-p", prefix, "build", "-x", "test"]
                test_cmd  = ["sh", f"./{prefix}/gradlew", "-p", prefix, "test"]
            else:
                build_cmd = ["gradle", "-p", prefix, "build", "-x", "test"]
                test_cmd  = ["gradle", "-p", prefix, "test"]
            return {"name": "gradle", "build": build_cmd, "test": test_cmd,
                    "format": None, "lint": None}
        if (sub / "package.json").exists():
            return {"name": "node",
                    "build": ["npm", "run", "build", "--if-present", "--prefix", sub.name],
                    "test": ["npm", "test", "--prefix", sub.name],
                    "format": None, "lint": None}
    return None


def detect(repo: Path) -> Optional[dict]:
    """Detecta o toolchain. Retorna dict com nome + comandos, ou None."""
    def has(*names: str) -> bool:
        return any((repo / n).exists() for n in names)

    if has("package.json"):
        return {
            "name": "node",
            "build": ["npm", "run", "build", "--if-present"],
            "test": ["npm", "test", "--", "--coverage"],
            "format": ["npx", "prettier", "--write"],
            "lint": ["npx", "eslint", "--fix"],
        }
    if has("pyproject.toml", "setup.py", "requirements.txt", "pytest.ini", "tox.ini"):
        return {
            "name": "python",
            "build": ["python", "-m", "compileall", "-q", "."],
            "test": ["pytest", "-q", *(["--cov"] if _uses_pytest_cov(repo) else [])],
            "format": ["black"],
            "lint": ["ruff", "check", "--fix"],
        }
    if has("go.mod"):
        return {
            "name": "go",
            "build": ["go", "build", "./..."],
            "test": ["go", "test", "-cover", "./..."],
            "format": ["gofmt", "-w"],
            "lint": ["go", "vet", "./..."],
        }
    if has("pom.xml"):
        return {"name": "maven", "build": ["mvn", "-q", "compile"],
                "test": ["mvn", "-q", "test"], "format": None, "lint": None}
    if has("build.gradle", "build.gradle.kts"):
        gradle = ["sh", "./gradlew"] if has("gradlew") else ["gradle"]
        return {"name": "gradle", "build": [*gradle, "build", "-x", "test"],
                "test": [*gradle, "test"], "format": None, "lint": None}
    if has("Cargo.toml"):
        return {"name": "cargo", "build": ["cargo", "build"], "test": ["cargo", "test"],
                "format": ["cargo", "fmt"], "lint": ["cargo", "clippy", "--fix", "--allow-dirty"]}
    # Só depois da raiz: um subprojeto não pode esconder a stack principal.
    return _find_in_subdir(repo)


def _as_argv(value) -> Optional[list[str]]:
    """Normaliza um comando: aceita list[str] ou uma string ('npm test')."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            parts = shlex.split(value)   # respeita aspas: pytest -k "a or b"
        except ValueError:
            parts = value.split()
        return parts or None
    if isinstance(value, list):
        parts = [str(x) for x in value if str(x).strip()]
        return parts or None
    return None


def choose(detected: Optional[dict], chosen: Optional[dict]) -> Optional[dict]:
    """Combina a detecção com a DECISÃO do Coder (``chosen`` prevalece por chave).

    ``chosen`` pode trazer comandos como string ('pytest -q') ou lista de argv.
    Retorna None apenas quando não há nem detecção nem decisão utilizável.
    """
    if not detected and not chosen:
        return None
    result: dict = dict(detected) if detected else {}
    if chosen:
        if chosen.get("name"):
            result["name"] = chosen["name"]
        for key in _CMD_KEYS:
            if key in chosen:
                argv = _as_argv(chosen[key])
                if argv is not None:
                    result[key] = argv
    result.setdefault("name", "desconhecida")
    for key in _CMD_KEYS:
        result.setdefault(key, None)
    return result


def resolve(coder_output: Optional[dict], repo: Optional[Path]) -> Optional[dict]:
    """Toolchain efetiva para rodar testes/lint: decisão do Coder, senão detecção."""
    chosen = (coder_output or {}).get("toolchain") or None
    if chosen and any(chosen.get(k) for k in _CMD_KEYS):
        return choose(detect(repo) if repo else None, chosen)
    return detect(repo) if repo else None


def parse_coverage(output: str) -> Optional[float]:
    """Cobertura total informada pelo runner; None se ele não informou.

    Só lê as linhas de total conhecidas. Um percentual qualquer da saída (o ``[100%]``
    de progresso do pytest, por exemplo) não é cobertura.
    """
    for pattern in (
        r"^TOTAL\s.*?(\d+(?:\.\d+)?)%\s*$",          # pytest-cov / coverage.py
        r"^\s*All files\s*\|\s*(\d+(?:\.\d+)?)",    # Jest / Istanbul
    ):
        found = re.findall(pattern, output, re.MULTILINE)
        if found:
            return float(found[-1])
    # Go informa por pacote e não dá um total: só vale quando há um pacote.
    packages = re.findall(r"coverage: (\d+(?:\.\d+)?)% of statements", output)
    return float(packages[0]) if len(packages) == 1 else None


# ──────────────────────────── format / lint ────────────────────────────
_JS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue")
_FILE_TYPES = {
    "black": (".py", ".pyi"), "ruff": (".py", ".pyi"), "isort": (".py", ".pyi"),
    "flake8": (".py", ".pyi"), "gofmt": (".go",), "rustfmt": (".rs",), "eslint": _JS,
    "prettier": (*_JS, ".json", ".css", ".scss", ".html", ".md", ".yml", ".yaml"),
}
# Ferramentas que trabalham no projeto inteiro: não recebem a lista de arquivos.
_PROJECT_WIDE = {"cargo", "mvn", "gradle", "npm", "yarn", "pnpm", "make", "dotnet"}
_LAUNCHERS = ("npx", "python", "python3", "sh", "bash")


def _tool_name(cmd: list[str]) -> str:
    """Nome da ferramenta, sem ``npx``, ``python -m`` e ``sh``."""
    words = [w for w in cmd if not w.startswith("-") and w not in _LAUNCHERS]
    return Path(words[0]).name if words else ""


def file_command(cmd: list[str], files: list[str]) -> Optional[list[str]]:
    """Comando de format/lint para os arquivos da entrega; None se nenhum se aplica."""
    # Sem --no-install o npx baixaria a ferramenta e reformataria um projeto que não a usa.
    if cmd[0] == "npx" and "--no-install" not in cmd:
        cmd = ["npx", "--no-install", *cmd[1:]]
    tool = _tool_name(cmd)
    if tool in _PROJECT_WIDE or tool.endswith(("mvnw", "gradlew")) or "./..." in cmd or "." in cmd:
        return cmd
    types = _FILE_TYPES.get(tool)
    selected = [f for f in files if types is None or f.endswith(types)]
    return [*cmd, *selected] if selected else None


def tool_missing(code: int, output: str) -> bool:
    """A ferramenta não existe na imagem (diferente de ter apontado problemas)?"""
    return code in (125, 126, 127) or (code != 0 and any(
        m in output for m in ("No module named", "missing packages", "could not determine executable")))
