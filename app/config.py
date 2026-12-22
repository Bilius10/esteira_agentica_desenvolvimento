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

    default_model: str = os.environ.get("ESTEIRA_DEFAULT_MODEL", "default").strip()
    default_effort: str = os.environ.get("ESTEIRA_DEFAULT_EFFORT", "medium").strip()
    github_token: str = os.environ.get("GITHUB_TOKEN", "").strip()
    port: int = int(os.environ.get("ESTEIRA_PORT", "8000"))

    # Os passos de processo (git/testes/lint/push) executam de verdade sobre o
    # repositório clonado, usando git/gh autenticados do ambiente (ver README:
    # preparação do ambiente). É o padrão — a esteira realmente sobe o código.
    # Apenas a suíte de testes desliga isto (conftest) para rodar offline.
    execute: bool = os.environ.get("ESTEIRA_EXECUTE", "1").strip() in ("1", "true", "yes")

    # Demo: nº de tentativas iniciais que "falham" nos testes simulados, para
    # exercitar o laço de retry do Reviewer na UI. 0 = sempre passa.
    force_fail: int = int(os.environ.get("ESTEIRA_FORCE_FAIL", "0") or "0")

    # Demo: força o CI simulado a falhar (para exercitar o desfecho de erro).
    force_ci_fail: bool = os.environ.get("ESTEIRA_CI_FAIL", "0").strip() in ("1", "true", "yes")

    # Retry: número máximo de tentativas para erros transientes (LLM e git).
    max_retries: int = int(os.environ.get("ESTEIRA_MAX_RETRIES", "3") or "3")
    # Retry: espera (s) entre tentativas por quota/rate-limit do LLM (pode ser longo).
    retry_wait_s: float = float(os.environ.get("ESTEIRA_RETRY_WAIT_S", "60") or "60")
    # Retry: espera (s) entre tentativas por erro de rede em ops git/gh (curto).
    retry_git_wait_s: float = float(os.environ.get("ESTEIRA_RETRY_GIT_WAIT_S", "10") or "10")

    # Intervalo de polling do CI (segundos) no modo real.
    ci_poll_interval: float = float(os.environ.get("ESTEIRA_CI_POLL", "10") or "10")

    # Validação: tempo máximo (s) aguardando a decisão de review do PR no modo real.
    review_timeout: float = float(os.environ.get("ESTEIRA_REVIEW_TIMEOUT", "1200") or "1200")

    # Concluída: mesclar o PR automaticamente após aprovação (ação externa — opt-in).
    auto_merge: bool = os.environ.get("ESTEIRA_AUTO_MERGE", "0").strip() in ("1", "true", "yes")

    # Multi-run: nº máximo de runs executando simultaneamente (usado em fase futura).
    max_concurrent_runs: int = int(os.environ.get("ESTEIRA_MAX_CONCURRENT_RUNS", "3") or "3")

    # Multi-run: dias de retenção de runs finalizadas no banco. 0 = manter para sempre.
    run_retention_days: int = int(os.environ.get("ESTEIRA_RUN_RETENTION_DAYS", "30") or "30")

    # Multi-run: caminho do banco SQLite das runs (':memory:' é aceito em testes).
    db_path: str = os.environ.get("ESTEIRA_DB_PATH", "").strip() or str(DATA_DIR / "esteira.db")


settings = Settings()


def ensure_dirs() -> None:
    """Garante a existência dos diretórios de runtime."""
    for d in (DATA_DIR, RUNS_DIR, WORKSPACES_DIR):
        d.mkdir(parents=True, exist_ok=True)
