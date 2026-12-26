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
    """Carrega pares KEY=VALUE preenchidos de um .env, sem sobrescrever o ambiente."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


_load_dotenv(ROOT_DIR / ".env")


def _env(name: str, default: str) -> str:
    """Valor da variável sem espaços nas pontas; vazia ou ausente vale ``default``."""
    return os.environ.get(name, "").strip() or default


class Settings:
    """Configurações resolvidas a partir do ambiente."""

    # Retry: número máximo de tentativas para erros transientes (LLM e git).
    max_retries: int = int(_env("ESTEIRA_MAX_RETRIES", "3"))
    # Retry: espera (s) entre tentativas por quota/rate-limit do LLM (pode ser longo).
    retry_wait_s: float = float(_env("ESTEIRA_RETRY_WAIT_S", "60"))
    # Retry: espera (s) entre tentativas por erro de rede em ops git/gh (curto).
    retry_git_wait_s: float = float(_env("ESTEIRA_RETRY_GIT_WAIT_S", "10"))
    # Agentes: segundos sem nenhum evento do CLI até avisar que o agente está sem atividade.
    # O aviso só informa e nunca interrompe. 0 = sem aviso.
    agent_idle_warn_s: float = float(_env("ESTEIRA_AGENT_IDLE_WARN_S", "180"))

    # Intervalo (s) entre consultas ao PR: CI, reviews e comentários.
    ci_poll_interval: float = max(1.0, float(_env("ESTEIRA_CI_POLL", "10")))

    # Intervalo (s) entre as buscas automáticas de issues novas, só nos repositórios com a
    # opção "Continuar trazendo issues novas" ligada. Mínimo de 30 s, para não esgotar o
    # limite de requisições do GitHub.
    issue_sync_interval: float = max(
        30.0, float(_env("ESTEIRA_ISSUE_SYNC_INTERVAL", "300")))

    # Concluída: mesclar o PR automaticamente após aprovação (ação externa — opt-in).
    auto_merge: bool = _env("ESTEIRA_AUTO_MERGE", "0").lower() in ("1", "true", "yes")

    # Multi-run: nº máximo de runs executando ao mesmo tempo. Quem espera uma
    # pessoa (aprovação do plano, review do PR) não ocupa vaga. 0 = sem limite.
    max_concurrent_runs: int = int(_env("ESTEIRA_MAX_CONCURRENT_RUNS", "3"))

    # Multi-run: dias para manter runs finalizadas (banco, workspace e imagem).
    # 0 = manter para sempre.
    run_retention_days: int = int(_env("ESTEIRA_RUN_RETENTION_DAYS", "30"))

    # Multi-run: caminho do banco SQLite das runs (':memory:' é aceito em testes).
    db_path: str = _env("ESTEIRA_DB_PATH", str(DATA_DIR / "esteira.db"))

    # Conexões de LLM: pasta das chaves, fora do repositório e do banco. Um arquivo <uuid>
    # por conexão (pasta 0700, arquivo 0600). No Windows fica na pasta do usuário. A pasta
    # não é criada em ensure_dirs(): ela só nasce quando a primeira chave é gravada
    # (app/processes/keystore.py).
    keys_dir: str = _env("ESTEIRA_KEYS_DIR", str(Path.home() / ".config" / "esteira" / "chaves"))

    # Anexos: nº máximo de arquivos anexados a uma tarefa.
    attachments_max_files: int = int(_env("ESTEIRA_ATTACHMENTS_MAX_FILES", "10"))
    # Anexos: tamanho máximo de cada arquivo, em bytes (o ambiente informa em MB).
    attachments_max_file_bytes: int = int(
        float(_env("ESTEIRA_ATTACHMENTS_MAX_FILE_MB", "10")) * 1024 * 1024)
    # Anexos: soma máxima dos arquivos de uma tarefa, em bytes (o ambiente informa em MB).
    attachments_max_total_bytes: int = int(
        float(_env("ESTEIRA_ATTACHMENTS_MAX_TOTAL_MB", "25")) * 1024 * 1024)
    # Anexos: total de caracteres dos anexos de texto colocados no prompt dos agentes.
    attachments_prompt_chars: int = int(_env("ESTEIRA_ATTACHMENTS_PROMPT_CHARS", "20000"))


settings = Settings()


def ensure_dirs() -> None:
    """Garante a existência dos diretórios de runtime."""
    for d in (DATA_DIR, RUNS_DIR, WORKSPACES_DIR):
        d.mkdir(parents=True, exist_ok=True)
