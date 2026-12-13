"""Configuração central e caminhos do projeto.

Lê variáveis de ambiente (opcionalmente de um arquivo .env na raiz) e expõe os
diretórios usados em tempo de execução.
"""
from __future__ import annotations

import os
from pathlib import Path

# Raiz do repositório (dois níveis acima: app/config.py -> app -> raiz).
ROOT_DIR = Path(__file__).resolve().parent.parent

WEB_DIR = ROOT_DIR / "web"
AGENTS_DIR = ROOT_DIR / "agents"          # bases cognitivas (CLAUDE.md por agente)
DATA_DIR = ROOT_DIR / "data"
RUNS_DIR = DATA_DIR / "runs"              # artefatos JSON de cada execução
WORKSPACES_DIR = DATA_DIR / "workspaces"  # repositórios clonados por execução


def _load_dotenv(path: Path) -> None:
    """Carrega pares KEY=VALUE de um .env simples, sem sobrescrever o ambiente."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(ROOT_DIR / ".env")


class Settings:
    """Configurações resolvidas a partir do ambiente."""

    anthropic_api_key: str = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    default_model: str = os.environ.get("ESTEIRA_DEFAULT_MODEL", "claude-sonnet-4-5").strip()
    github_token: str = os.environ.get("GITHUB_TOKEN", "").strip()
    port: int = int(os.environ.get("ESTEIRA_PORT", "8000"))

    # Quando "1", os passos de processo (git/testes/lint/push) executam de verdade
    # sobre o repositório clonado. Por padrão (0) eles simulam — seguro para demo/testes.
    execute: bool = os.environ.get("ESTEIRA_EXECUTE", "0").strip() in ("1", "true", "yes")

    # Demo: nº de tentativas iniciais que "falham" nos testes simulados, para
    # exercitar o laço de retry do Reviewer na UI. 0 = sempre passa.
    force_fail: int = int(os.environ.get("ESTEIRA_FORCE_FAIL", "0") or "0")

    # Demo: força o CI simulado a falhar (para exercitar o desfecho de erro).
    force_ci_fail: bool = os.environ.get("ESTEIRA_CI_FAIL", "0").strip() in ("1", "true", "yes")

    # Intervalo de polling do CI (segundos) no modo real.
    ci_poll_interval: float = float(os.environ.get("ESTEIRA_CI_POLL", "10") or "10")

    @property
    def simulated(self) -> bool:
        """Quando não há chave da Anthropic, os agentes rodam em modo simulado."""
        return not self.anthropic_api_key


settings = Settings()


def ensure_dirs() -> None:
    """Garante a existência dos diretórios de runtime."""
    for d in (DATA_DIR, RUNS_DIR, WORKSPACES_DIR):
        d.mkdir(parents=True, exist_ok=True)
