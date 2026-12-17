"""Detecção de toolchain e execução de build + testes + lint.

Detecta a stack do repositório clonado pelos arquivos-marcadores e devolve os
comandos apropriados (argv). O Coder (task-06) usa ``detect()`` como palpite e
DECIDE a toolchain, gravando-a em ``coder_output.json`` (``toolchain``); as etapas
de testes (task-07) e lint (task-09) consomem essa decisão via ``resolve()``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

# Chaves de comando (valores são argv: list[str]) + "name".
_CMD_KEYS = ("build", "test", "format", "lint")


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
            "test": ["pytest", "-q", "--cov"],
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
        return {"name": "gradle", "build": ["./gradlew", "build", "-x", "test"],
                "test": ["./gradlew", "test"], "format": None, "lint": None}
    # Procurar em subdiretórios comuns (api/, app/, backend/, server/, service/)
    sub = _find_in_subdir(repo)
    if sub:
        return sub
    if has("Cargo.toml"):
        return {"name": "cargo", "build": ["cargo", "build"], "test": ["cargo", "test"],
                "format": ["cargo", "fmt"], "lint": ["cargo", "clippy", "--fix", "--allow-dirty"]}
    return None


def _as_argv(value) -> Optional[list[str]]:
    """Normaliza um comando: aceita list[str] ou uma string ('npm test')."""
    if value is None:
        return None
    if isinstance(value, str):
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


def parse_coverage(output: str) -> float:
    """Extrai um percentual de cobertura do output, se houver."""
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", output)
    return float(m.group(1)) if m else 0.0
