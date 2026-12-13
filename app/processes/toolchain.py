"""Detecção de toolchain e execução de build + testes + lint.

Detecta a stack do repositório clonado pelos arquivos-marcadores e devolve os
comandos apropriados. Usado pelas etapas de testes (task-07) e lint (task-09).
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional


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
    if has("Cargo.toml"):
        return {"name": "cargo", "build": ["cargo", "build"], "test": ["cargo", "test"],
                "format": ["cargo", "fmt"], "lint": ["cargo", "clippy", "--fix", "--allow-dirty"]}
    return None


def parse_coverage(output: str) -> float:
    """Extrai um percentual de cobertura do output, se houver."""
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", output)
    return float(m.group(1)) if m else 0.0
