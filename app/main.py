"""Aplicação FastAPI: API da esteira + streaming SSE + UI de acompanhamento."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from pydantic import BaseModel

from app.config import WEB_DIR, ensure_dirs, settings
from app.models import StepStatus, TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.agents.base import is_simulated
from app.pipeline.engine import RUNS, STEP_DEFS, create_run, get_run, load_persisted_runs, start_pipeline

app = FastAPI(title="Esteira Agêntica Local", version="0.2.0")


class CheckpointDecision(BaseModel):
    decision: str
    feedback: str = ""


@app.on_event("startup")
async def _startup() -> None:
    ensure_dirs()
    load_persisted_runs()


@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True,
        "simulated": is_simulated(),
        "default_model": settings.default_model,
        "default_effort": settings.default_effort,
    }


@app.get("/api/agents/skills")
async def agent_skills() -> JSONResponse:
    from app.pipeline.agents.base import default_skills
    return JSONResponse(default_skills())


@app.post("/api/runs")
async def create_run_endpoint(req: TaskInputRequest) -> JSONResponse:
    task_input = TaskInput(**req.model_dump())
    ctx = create_run(task_input)
    if req.agent_prompts:
        ctx._agent_prompts = req.agent_prompts
    ctx.task = asyncio.create_task(start_pipeline(ctx))
    return JSONResponse({
        "task_id": task_input.task_id,
        "task_input": json.loads(task_input.model_dump_json()),
    })


@app.get("/api/runs")
async def list_runs_endpoint() -> JSONResponse:
    """Lista todos os runs (ativos e históricos carregados do disco)."""
    runs = []
    for ctx in RUNS.values():
        r = ctx.run
        runs.append({
            "task_id": r.task_id,
            "title": r.title,
            "status": r.status.value,
            "tokens": r.tokens,
            "started_at": r.started_at,
            "ended_at": r.ended_at,
            "model": r.model,
            "repo_url": r.repo_url,
            "base_branch": r.base_branch,
        })
    runs.sort(key=lambda x: x["started_at"], reverse=True)
    return JSONResponse(runs)


@app.get("/api/runs/{task_id}")
async def get_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    data = json.loads(ctx.run.model_dump_json())
    data["last_event_id"] = ctx.bus._seq
    return JSONResponse(data)


@app.post("/api/runs/{task_id}/rerun")
async def rerun_endpoint(task_id: str) -> JSONResponse:
    """Cria uma nova execução com os mesmos parâmetros de um run anterior."""
    old_ctx = get_run(task_id)
    if old_ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    old = old_ctx.task_input
    new_input = TaskInput(
        title=old.title,
        description=old.description,
        attachments=old.attachments,
        repo_url=old.repo_url,
        base_branch=old.base_branch,
        model=old.model,
        effort=old.effort,
        cognitive_base_url=old.cognitive_base_url,
        agent_prompts=old.agent_prompts,
        settings=old.settings,
    )
    ctx = create_run(new_input)
    if old_ctx._agent_prompts:
        ctx._agent_prompts = old_ctx._agent_prompts
    ctx.task = asyncio.create_task(start_pipeline(ctx))
    return JSONResponse({
        "task_id": new_input.task_id,
        "task_input": json.loads(new_input.model_dump_json()),
    })


@app.post("/api/runs/{task_id}/resume/{step_id}")
async def resume_endpoint(task_id: str, step_id: str) -> JSONResponse:
    """Cria novo run retomando a partir de um step específico, reaproveitando o workspace."""
    old_ctx = get_run(task_id)
    if old_ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    order = [d["id"] for d in STEP_DEFS]
    if step_id not in order:
        raise HTTPException(status_code=400, detail="step_id inválido")

    old = old_ctx.task_input
    new_input = TaskInput(
        title=old.title, description=old.description, attachments=old.attachments,
        repo_url=old.repo_url, base_branch=old.base_branch, model=old.model,
        effort=old.effort, cognitive_base_url=old.cognitive_base_url,
        agent_prompts=old.agent_prompts, settings=old.settings,
    )
    ctx = create_run(new_input)

    # Herda workspace existente (preservado por não ter sido deletado em erro)
    if old_ctx.workspace and old_ctx.workspace.exists():
        ctx.workspace = old_ctx.workspace

    # Copia outputs e contextos do run anterior
    ctx.run.outputs.update({
        k: v for k, v in old_ctx.run.outputs.items()
        if not k.startswith("_") or k.startswith("_context:")
    })
    ctx._cognitive_base = old_ctx._cognitive_base
    ctx._agent_prompts = old_ctx._agent_prompts

    # Marca steps anteriores como SKIPPED
    start_idx = order.index(step_id)
    for step in ctx.run.steps:
        if step.id in order[:start_idx]:
            step.status = StepStatus.SKIPPED

    ctx.start_at = step_id
    ctx.task = asyncio.create_task(start_pipeline(ctx))
    return JSONResponse({
        "task_id": new_input.task_id,
        "task_input": json.loads(new_input.model_dump_json()),
    })


@app.post("/api/runs/{task_id}/stop")
async def stop_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    ctx.request_stop()
    return JSONResponse({"ok": True})


@app.post("/api/runs/{task_id}/checkpoint")
async def checkpoint_endpoint(task_id: str, body: CheckpointDecision) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    ok = ctx.resolve_checkpoint({"decision": body.decision, "feedback": body.feedback})
    return JSONResponse({"ok": ok})


@app.get("/api/runs/{task_id}/context")
async def context_files_endpoint(task_id: str) -> JSONResponse:
    """Lista os arquivos .md de contexto gerados pelos agentes."""
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    return JSONResponse(ctx.list_context_files())


@app.get("/api/runs/{task_id}/events")
async def events_endpoint(task_id: str, request: Request, last_id: int = 0) -> EventSourceResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")

    lei = request.headers.get("last-event-id")
    if lei:
        try:
            last_id = int(lei)
        except ValueError:
            pass

    async def gen():
        q = ctx.bus.subscribe(last_id)
        try:
            while True:
                eid, event = await q.get()
                yield {
                    "id": str(eid),
                    "event": "message",
                    "data": json.dumps(event, ensure_ascii=False),
                }
                if event.get("type") == "end":
                    break
        finally:
            ctx.bus.unsubscribe(q)

    return EventSourceResponse(gen())


app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
