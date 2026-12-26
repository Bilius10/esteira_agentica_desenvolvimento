"""Aplicação FastAPI: API da esteira + streaming SSE + UI de acompanhamento."""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any, Literal

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app import database
from app.config import WEB_DIR, ensure_dirs, settings
from app.events import EventBus, global_bus
from app.models import (
    ConnectionCreateRequest,
    ConnectionUpdateRequest,
    RepoCreateRequest,
    RepoUpdateRequest,
    RepoVerifyRequest,
    TaskInput,
    TaskInputRequest,
)
from app.pipeline import lifecycle, steps  # noqa: F401  (steps registra os handlers)
from app.pipeline.engine import RUNS, RunContext, create_run, get_run, init_semaphore
from app.processes import attachments, connections, issue_sync, repos
from app.processes.runner import offload

_CONNECTIONS_PATH = "/api/connections"


@asynccontextmanager
async def _lifespan(_: FastAPI):
    """Prepara o banco e as runs, mantém os laços periódicos e os encerra com o servidor.

    Ordem: banco, vínculo das runs antigas aos repositórios, conexão inicial (instalação
    antiga sem conexão) e só então a restauração das runs, que já voltam com a conexão.
    """
    ensure_dirs()
    database.init_db()
    log = logging.getLogger("esteira")
    try:
        repos.migrate_runs()
    except Exception:
        # Uma migração com problema não pode impedir o servidor de subir.
        log.exception("falha na migração de repositórios")
    try:
        connections.migrate_initial()
    except Exception:
        log.exception("falha na migração da conexão inicial")
    init_semaphore()
    lifecycle.restore_runs()
    loops = [asyncio.create_task(lifecycle.retention_loop()),
             asyncio.create_task(issue_sync.sync_loop())]
    try:
        yield
    finally:
        for task in loops:
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)


app = FastAPI(title="Esteira Agêntica Local", version="0.3.0", lifespan=_lifespan)


class NoCacheStatic(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.endswith((".js", ".css", ".html")) or path == "/":
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return response

app.add_middleware(NoCacheStatic)


class CheckpointDecision(BaseModel):
    decision: Literal["approve", "reject"]
    feedback: str = ""


@app.exception_handler(lifecycle.RunConflict)
async def _on_conflict(_: Request, exc: lifecycle.RunConflict) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(attachments.AttachmentError)
async def _on_attachment_error(_: Request, exc: attachments.AttachmentError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)


@app.exception_handler(repos.RepoError)
async def _on_repo_error(_: Request, exc: repos.RepoError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)


@app.exception_handler(connections.ConnectionsError)
async def _on_connections_error(_: Request, exc: connections.ConnectionsError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def _on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Erros de validação do corpo. Nas rotas de conexão, sem ``input`` e ``ctx``: eles
    repetiriam o corpo enviado, que pode trazer a chave."""
    if request.url.path.startswith(_CONNECTIONS_PATH):
        errors = [{key: value for key, value in dict(error).items() if key not in ("input", "ctx")}
                  for error in exc.errors()]
        return JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)
    return await request_validation_exception_handler(request, exc)


def _live_run(task_id: str) -> RunContext:
    """Run que ainda aceita ações; 404 se não existe ou já foi concluída."""
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="tarefa não encontrada ou já encerrada")
    return ctx


def _event_stream(bus: EventBus, request: Request, last_id: int) -> EventSourceResponse:
    """Eventos de ``bus`` a partir de ``last_id`` (ou do cabeçalho de reconexão do navegador)."""
    header = request.headers.get("last-event-id", "")
    if header.isdigit():
        last_id = int(header)

    async def events():
        queue = bus.subscribe(last_id)
        try:
            while True:
                event_id, event = await queue.get()
                yield {"id": str(event_id), "data": json.dumps(event, ensure_ascii=False)}
        finally:
            bus.unsubscribe(queue)

    return EventSourceResponse(events())


# ──────────────────────────── quadro ────────────────────────────
@app.get("/api/health")
async def health() -> dict:
    """Situação do servidor. Não chama o CLI: ``has_connection`` diz se há alguma conexão."""
    return {
        "ok": True,
        "has_connection": database.count_connections() > 0,
        "max_concurrent_runs": settings.max_concurrent_runs,
        "active_runs": sum(ctx.active for ctx in RUNS.values()),
        "attachments": {
            "max_files": settings.attachments_max_files,
            "max_file_bytes": settings.attachments_max_file_bytes,
            "max_total_bytes": settings.attachments_max_total_bytes,
        },
    }


@app.get("/api/runs")
async def list_runs_endpoint(
    status: str | None = None,
    phase: str | None = None,
    repo_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> JSONResponse:
    """Runs do quadro; com ``repo_id``, só as do repositório. ``total`` é sempre global."""
    rows = database.list_runs(
        status=status, phase=phase, repo_id=repo_id, limit=limit, offset=offset,
    )
    for row in rows:
        ctx = get_run(row["id"])
        if ctx:
            row.update(ctx.card())
    return JSONResponse({
        "runs": rows,
        "total": sum(database.count_by_phase().values()),
        "last_event_id": global_bus.last_id,
    })


@app.get("/api/runs/summary")
async def runs_summary_endpoint() -> JSONResponse:
    by_status = database.count_by_status()
    return JSONResponse({
        "active": by_status.get("running", 0) + by_status.get("waiting", 0),
        "awaiting": by_status.get("waiting", 0),
        "total": sum(by_status.values()),
    })


@app.get("/api/board/events")
async def board_events(request: Request, last_id: int = 0) -> EventSourceResponse:
    return _event_stream(global_bus, request, last_id)


# ─── conexões de LLM ───
# /kinds vem antes de /{connection_id}, para não ser tomado por um id.
@app.get("/api/connections/kinds")
async def connection_kinds_endpoint() -> JSONResponse:
    """Tipos de conexão que podem ser cadastrados nesta versão."""
    return JSONResponse({"kinds": connections.available_kinds()})


@app.get("/api/connections")
async def list_connections_endpoint() -> JSONResponse:
    return JSONResponse({"connections": await offload(connections.list_all)})


@app.post("/api/connections")
async def create_connection_endpoint(body: ConnectionCreateRequest) -> JSONResponse:
    """Cadastra a conexão. A chave só entra: a resposta traz só ``has_key`` e o sufixo."""
    return JSONResponse(await offload(connections.create, body), status_code=201)


@app.get("/api/connections/{connection_id}")
async def get_connection_endpoint(connection_id: str) -> JSONResponse:
    return JSONResponse(await offload(connections.get, connection_id))


@app.put("/api/connections/{connection_id}")
async def update_connection_endpoint(connection_id: str,
                                     body: ConnectionUpdateRequest) -> JSONResponse:
    return JSONResponse(await offload(connections.update, connection_id, body))


@app.delete("/api/connections/{connection_id}")
async def delete_connection_endpoint(connection_id: str) -> JSONResponse:
    await offload(connections.remove, connection_id)
    return JSONResponse({"ok": True})


@app.post("/api/connections/{connection_id}/test")
async def check_connection_endpoint(connection_id: str) -> JSONResponse:
    """Teste rápido da conexão: ``{ok, message, connection}``."""
    return JSONResponse(await connections.test(connection_id))


@app.get("/api/connections/{connection_id}/models")
async def connection_models_endpoint(connection_id: str) -> JSONResponse:
    return JSONResponse(await connections.models(connection_id))


# ─── repositórios ───
@app.get("/api/repos")
async def list_repos_endpoint() -> JSONResponse:
    return JSONResponse({"repos": database.list_repos()})


@app.post("/api/repos/verify")
async def verify_repo_endpoint(body: RepoVerifyRequest) -> JSONResponse:
    """Confere no GitHub (sem cadastrar) se o repositório existe e aceita escrita.

    Devolve também ``issues``: as issues abertas (sem PRs), para o usuário escolher quais
    trazer ao backlog. Issues desativadas devolvem lista vazia.
    """
    return JSONResponse(await offload(repos.verify_url, body.url))


@app.post("/api/repos")
async def create_repo_endpoint(body: RepoCreateRequest) -> JSONResponse:
    """Cadastra o repositório. ``import_issues`` lista as issues abertas que viram tarefas.

    Devolve o repositório gravado mais ``imported_issues`` (quantas tarefas nasceram).
    A consulta ao GitHub e a gravação rodam no ``offload``. As tarefas importadas são
    publicadas aqui, no laço de eventos, depois do commit, porque os eventos do quadro
    (SSE) não podem sair da thread do ``offload``.
    """
    repo, ctxs = await offload(repos.register_records, body)
    repos.publish_imported(ctxs)
    return JSONResponse(repo, status_code=201)


@app.post("/api/repos/{repo_id}/sync")
async def sync_repo_endpoint(repo_id: int) -> JSONResponse:
    """Busca agora as issues novas do repositório. Devolve ``{imported, repo}``.

    Um clique durante uma busca em andamento (manual ou automática) espera essa busca
    terminar e não cria tarefas duplicadas. Nenhuma tarefa inicia sozinha.
    """
    result = await issue_sync.sync_repo(repo_id)
    return JSONResponse({"imported": result["imported"], "repo": database.get_repo(repo_id)})


@app.put("/api/repos/{repo_id}")
async def update_repo_endpoint(repo_id: int, body: RepoUpdateRequest) -> JSONResponse:
    return JSONResponse(repos.update_defaults(repo_id, body))


@app.delete("/api/repos/{repo_id}")
async def delete_repo_endpoint(repo_id: int) -> JSONResponse:
    repos.remove(repo_id)
    return JSONResponse({"ok": True})


# ──────────────────────────── runs ────────────────────────────
@app.post("/api/runs")
async def create_run_endpoint(req: TaskInputRequest) -> JSONResponse:
    req = repos.bind_task(req)
    # O nome e o tipo da conexão vêm do servidor: o corpo não consegue forjar a cópia.
    task_input = TaskInput(**req.model_dump(), **connections.snapshot(req.connection_id))
    create_run(task_input)
    return JSONResponse({"task_id": task_input.task_id})


@app.get("/api/runs/{task_id}")
async def get_run_endpoint(task_id: str) -> JSONResponse:
    """Detalhe da run. Fora da memória (tarefa concluída), lido do banco com a issue, a
    marca de incompleta, o fechamento da issue e a conexão (``connection_id``,
    ``connection_name`` e ``connection_kind``), no mesmo formato das runs vivas."""
    ctx = get_run(task_id)
    if ctx:
        data = json.loads(ctx.run.model_dump_json())
        return JSONResponse({**data, **ctx.summary(), "last_event_id": ctx.bus.last_id})
    row = database.get_run_full(task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="tarefa não encontrada")
    task_input = row.get("task_input") or {}
    row["issue"] = task_input.get("issue")
    row["needs_completion"] = bool(task_input.get("needs_completion"))
    row.update(database.issue_close_fields(row.get("outputs")))
    row.update(database.run_connection_fields(row.get("task_input")))
    return JSONResponse(row)


@app.put("/api/runs/{task_id}")
async def update_run_endpoint(task_id: str, req: TaskInputRequest) -> JSONResponse:
    ctx = _live_run(task_id)  # antes do vínculo: run inexistente continua sendo 404
    # Sem connection_id no corpo, a tarefa mantém a conexão atual.
    req = repos.bind_task(req, current_connection_id=ctx.task_input.connection_id)
    lifecycle.update(ctx, req)
    return JSONResponse({"ok": True, "task_id": task_id})


@app.delete("/api/runs/{task_id}")
async def delete_run_endpoint(task_id: str) -> JSONResponse:
    if not await lifecycle.delete(task_id):
        raise HTTPException(status_code=404, detail="tarefa não encontrada")
    return JSONResponse({"ok": True})


# ──────────────────────────── anexos ────────────────────────────
@app.post("/api/runs/{task_id}/attachments")
async def upload_attachments_endpoint(
    task_id: str, files: list[UploadFile] = File(...),
) -> JSONResponse:
    """Anexa arquivos a uma run parada no backlog (multipart, campo ``files``)."""
    ctx = _live_run(task_id)
    items: list[tuple[str, bytes]] = []
    for upload in files:
        # Lê no máximo um byte além do limite: basta para recusar sem carregar o arquivo todo.
        data = await upload.read(settings.attachments_max_file_bytes + 1)
        items.append((upload.filename or "", data))
    names = lifecycle.add_attachments(ctx, items)
    return JSONResponse({"ok": True, "attachments": names})


@app.delete("/api/runs/{task_id}/attachments/{name}")
async def delete_attachment_endpoint(task_id: str, name: str) -> JSONResponse:
    ctx = _live_run(task_id)
    if not lifecycle.remove_attachment(ctx, name):
        raise HTTPException(status_code=404, detail="anexo não encontrado")
    return JSONResponse({"ok": True, "attachments": ctx.task_input.attachments})


@app.post("/api/runs/{task_id}/start")
async def start_run_endpoint(task_id: str) -> JSONResponse:
    """Inicia a tarefa depois do teste rápido da conexão (409 com o motivo se falhar)."""
    await lifecycle.start_checked(_live_run(task_id))
    return JSONResponse({"ok": True})


@app.post("/api/runs/{task_id}/stop")
async def stop_run_endpoint(task_id: str) -> JSONResponse:
    if not _live_run(task_id).request_stop():
        raise lifecycle.RunConflict("esta tarefa não está em execução")
    return JSONResponse({"ok": True})


@app.post("/api/runs/{task_id}/retry")
async def retry_run_endpoint(task_id: str) -> JSONResponse:
    return JSONResponse({"ok": True, "step_id": lifecycle.retry(_live_run(task_id))})


@app.post("/api/runs/{task_id}/checkpoint")
async def checkpoint_endpoint(task_id: str, body: CheckpointDecision) -> JSONResponse:
    if not _live_run(task_id).resolve_checkpoint(body.model_dump()):
        raise lifecycle.RunConflict("este plano não está mais aguardando aprovação")
    return JSONResponse({"ok": True})


@app.get("/api/runs/{task_id}/context")
async def context_files_endpoint(task_id: str) -> JSONResponse:
    """Lista os arquivos .md de contexto gerados pelos agentes."""
    ctx = get_run(task_id)
    row: dict[str, Any] | None = {"outputs": ctx.run.outputs} if ctx else database.get_run(task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="tarefa não encontrada")
    prefix = "_context:"
    return JSONResponse([
        {"name": key[len(prefix):], "content": content}
        for key, content in sorted((row["outputs"] or {}).items()) if key.startswith(prefix)
    ])


@app.get("/api/runs/{task_id}/events")
async def events_endpoint(task_id: str, request: Request, last_id: int = 0) -> EventSourceResponse:
    return _event_stream(_live_run(task_id).bus, request, last_id)


app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
