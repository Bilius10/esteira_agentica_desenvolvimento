"""Busca de issues novas nos repositórios já cadastrados (botão e busca automática).

Fluxo e decisões:

1. **Consulta periódica, sem webhook.** A esteira lista as issues abertas do repositório
   pelo ``gh`` (``github.list_open_issues``, a mesma chamada do cadastro), sempre no
   ``offload``. O botão "Buscar issues agora" chama ``sync_repo`` na hora; o laço
   ``sync_loop`` (iniciado no startup) passa pelos repositórios com a opção
   "Continuar trazendo issues novas" ligada a cada ``ESTEIRA_ISSUE_SYNC_INTERVAL``.
2. **Só issue sem nenhuma linha em ``repo_issues`` vira tarefa.** As ``ignored``
   (desmarcadas no cadastro) e as ``deleted`` (tarefa excluída) nunca voltam. A tarefa
   nasce no backlog, ``idle``, incompleta e com os padrões do repositório; a run e o
   registro ``imported`` são gravados na mesma transação.
3. **Issues já importadas.** Título ou corpo alterados no GitHub atualizam a tarefa que
   o usuário nunca salvou, ou só ligam a marca "issue alterada" na que ele já salvou.
   Um registro antigo sem ``seen_hash`` só ganha a referência, sem aviso falso. Uma
   issue que some da lista de abertas é tratada como fechada (marca "issue fechada"; a
   tarefa e o registro nunca são excluídos); uma issue reaberta perde a marca. Só
   tarefas paradas no backlog (``idle``, fora da fila) mudam.
4. **Nenhuma tarefa inicia sozinha.** Nada aqui chama ``lifecycle.start``.

Uma trava por repositório (uma por laço de eventos) faz um clique durante uma busca em
andamento esperar essa busca terminar. Junto com o ``UNIQUE(repo_id, issue_number)`` e a
checagem dentro da transação de ``database.import_repo_issues``, isso impede tarefas
duplicadas. Uma falha do GitHub fica registrada no próprio repositório
(``last_sync_error``) e nunca vira uma lista vazia: uma lista vazia falsa marcaria todas
as tarefas como fechadas. Os eventos do quadro e as alterações das tarefas acontecem no
laço de eventos, como no cadastro (``register_records`` + ``publish_imported``).
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import Any

from app import config, database
from app.events import global_bus
from app.pipeline import lifecycle
from app.pipeline.engine import RUNS, RunContext
from app.processes import github, repos
from app.processes.runner import offload

logger = logging.getLogger("esteira")

_ISSUES_DISABLED = "As issues estão desativadas neste repositório no GitHub."

# Cada laço de eventos tem as suas travas: um ``asyncio.Lock`` usado em outro laço dá erro
# (os testes rodam cada corrotina num ``asyncio.run`` próprio).
_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[int, asyncio.Lock]] = (
    weakref.WeakKeyDictionary()
)


def _lock_for(repo_id: int) -> asyncio.Lock:
    """Trava do repositório para o laço de eventos em execução."""
    loop = asyncio.get_running_loop()
    per_loop = _locks.get(loop)
    if per_loop is None:
        per_loop = {}
        _locks[loop] = per_loop
    lock = per_loop.get(repo_id)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[repo_id] = lock
    return lock


# ──────────────────────────── consulta ao GitHub ────────────────────────────
def fetch_open_issues_for_sync(repo: dict) -> list[dict]:
    """Issues abertas do repositório cadastrado (sem PRs, todas as páginas). Bloqueante.

    Diferente do cadastro, aqui nenhuma falha vira lista vazia: issues desativadas
    (HTTP 410) lançam ``RepoError(409)`` e as outras falhas lançam o ``RepoError`` com a
    mensagem de ``repos._classify_failure``.
    """
    full_name = str(repo["full_name"])
    owner, _, name = full_name.partition("/")
    code, out = github.list_open_issues(owner, name)
    out = out or ""
    if code != 0:
        if "HTTP 410" in out:
            raise repos.RepoError(409, _ISSUES_DISABLED)
        raise repos._classify_failure(repos.RepoRef(owner, name), code, out)
    try:
        return github.parse_issues(out)
    except ValueError:
        raise repos.RepoError(
            502, f"Resposta inesperada do GitHub ao listar as issues de {full_name}.") from None


# ──────────────────────────── issues novas ────────────────────────────
def import_unknown(repo: dict, issues: list[dict]) -> list[RunContext]:
    """Grava como tarefas do backlog as issues abertas sem registro. Bloqueante.

    Devolve só os contextos das runs gravadas (ainda fora da memória e do quadro: quem
    chama os publica com ``repos.publish_imported`` no laço de eventos).
    """
    repo_id = repo["id"]
    known = {record["issue_number"] for record in database.list_repo_issues(repo_id)}
    ctxs: list[RunContext] = []
    items: list[tuple[Any, Any, str]] = []
    for issue in issues:
        if issue["number"] in known:
            continue
        ctx = RunContext(repos.issue_task_input(issue, repo, repo_id))
        ctxs.append(ctx)
        items.append((ctx.run, ctx.task_input,
                      database.issue_fingerprint(issue["title"], issue["body"])))
    if not items:
        return []
    saved = set(database.import_repo_issues(repo_id, items))
    return [ctx for ctx in ctxs if ctx.run.task_id in saved]


# ──────────────────────────── issues já importadas ────────────────────────────
def _apply_record(repo_id: int, record: dict, issue: dict | None) -> None:
    """Aplica a uma tarefa importada o que a busca viu da issue dela (None = fechada)."""
    ctx = RUNS.get(record["run_id"])
    ctx_issue = ctx.task_input.issue if ctx is not None else None
    if issue is None:
        if ctx is not None and ctx_issue is not None and not ctx_issue.closed:
            lifecycle.apply_issue_sync(ctx, closed=True)
        return

    updates: dict[str, Any] = {}
    if ctx_issue is not None and ctx_issue.closed:
        updates["closed"] = False   # reaberta
    fingerprint = database.issue_fingerprint(issue["title"], issue["body"])
    seen_hash = record.get("seen_hash")
    hash_changed = seen_hash is not None and seen_hash != fingerprint
    if hash_changed and ctx is not None:
        if lifecycle.was_user_edited(ctx.task_input):
            updates["changed"] = True
        else:
            updates["title"] = issue["title"]
            updates["description"] = issue["body"]
    if updates and ctx is not None:
        lifecycle.apply_issue_sync(ctx, **updates)
    if seen_hash is None or hash_changed:
        # Registro antigo sem referência: só grava o hash, sem aviso falso.
        database.update_repo_issue_seen(repo_id, record["issue_number"], issue["title"],
                                        fingerprint)


def _apply_known(repo_id: int, issues: list[dict]) -> None:
    """Atualiza as tarefas das issues já importadas. Roda no laço de eventos, sem await.

    Sem ``await`` entre a checagem e a gravação, nada disputa com um PUT simultâneo da
    mesma tarefa. Nunca apaga tarefa nem registro, e uma tarefa fora do backlog (ou fora
    da memória) não muda: ``lifecycle.apply_issue_sync`` devolve False.
    """
    open_by_number = {issue["number"]: issue for issue in issues}
    for record in database.list_repo_issues(repo_id):
        if record["state"] != database.ISSUE_IMPORTED or not record["run_id"]:
            continue
        try:
            _apply_record(repo_id, record, open_by_number.get(record["issue_number"]))
        except Exception:
            logger.exception("não foi possível atualizar a tarefa %s da issue #%s",
                             record["run_id"], record["issue_number"])


# ──────────────────────────── busca ────────────────────────────
def _finish(repo_id: int, imported: int, error: str) -> None:
    """Grava o resultado da busca no repositório e avisa o quadro (evento ``repo_synced``)."""
    database.set_repo_sync_result(repo_id, time.time(), error)
    global_bus.publish({"type": "repo_synced", "repo_id": repo_id,
                        "imported": imported, "error": error})


async def sync_repo(repo_id: int) -> dict:
    """Busca agora as issues do repositório. Devolve ``{"imported": n}``.

    Uma busca já em andamento no mesmo repositório faz esta esperar. Repositório
    inexistente lança ``RepoError(404)``. Uma falha do GitHub é gravada em
    ``last_sync_error``, publicada no evento ``repo_synced`` e relançada.
    """
    async with _lock_for(repo_id):
        repo = database.get_repo(repo_id)
        if repo is None:
            raise repos.RepoError(404, "Repositório não encontrado.")
        try:
            issues = await offload(fetch_open_issues_for_sync, repo)
        except repos.RepoError as exc:
            _finish(repo_id, 0, str(exc))
            raise
        ctxs = await offload(import_unknown, repo, issues)
        repos.publish_imported(ctxs)   # no laço de eventos, por causa do SSE
        _apply_known(repo_id, issues)
        _finish(repo_id, len(ctxs), "")
        return {"imported": len(ctxs)}


async def sync_enabled_repos() -> None:
    """Uma passada pelos repositórios com a busca automática ligada.

    A falha de um repositório fica no log (e em ``last_sync_error``) e não interrompe os
    demais.
    """
    for repo in database.list_sync_repos():
        try:
            await sync_repo(repo["id"])
        except Exception:
            logger.exception("não foi possível buscar as issues de %s", repo.get("full_name"))


async def sync_loop() -> None:
    """Busca automática: ao subir e depois a cada ``ESTEIRA_ISSUE_SYNC_INTERVAL`` segundos."""
    while True:
        try:
            await sync_enabled_repos()
        except Exception:
            logger.exception("falha na busca automática de issues")
        await asyncio.sleep(config.settings.issue_sync_interval)
