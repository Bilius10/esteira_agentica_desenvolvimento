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
from app.models import TaskInput, TaskInputRequest


class CheckpointDecision(BaseModel):
    decision: str            # approve | reject | stop
    feedback: str = ""
from app.pipeline import steps  # noqa: F401  (registra os handlers)
from app.pipeline.agents.base import is_simulated
from app.pipeline.engine import create_run, get_run, start_pipeline

app = FastAPI(title="Esteira Agêntica Local", version="0.1.0")


@app.on_event("startup")
async def _startup() -> None:
    ensure_dirs()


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
    """Skills (system prompts) default de cada agente desta branch, para a UI
    pré-preencher os campos editáveis."""
    from app.pipeline.agents.base import default_skills
    return JSONResponse(default_skills())


@app.post("/api/runs")
async def create_run_endpoint(req: TaskInputRequest) -> JSONResponse:
    """Task-01: recebe a tarefa, monta task_input.json e inicia a esteira."""
    task_input = TaskInput(**req.model_dump())
    ctx = create_run(task_input)
    if req.agent_prompts:
        ctx._agent_prompts = req.agent_prompts  # skills customizadas por agente
    # Dispara a engine em background; a UI acompanha via SSE.
    ctx.task = asyncio.create_task(start_pipeline(ctx))
    return JSONResponse({
        "task_id": task_input.task_id,
        "task_input": json.loads(task_input.model_dump_json()),
    })


@app.get("/api/runs/{task_id}")
async def get_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    return JSONResponse(json.loads(ctx.run.model_dump_json()))


@app.post("/api/runs/{task_id}/stop")
async def stop_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    ctx.request_stop()
    return JSONResponse({"ok": True})


@app.post("/api/runs/{task_id}/checkpoint")
async def checkpoint_endpoint(task_id: str, body: CheckpointDecision) -> JSONResponse:
    """Task-04: recebe a decisão do usuário (approve | reject | stop)."""
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    ok = ctx.resolve_checkpoint({"decision": body.decision, "feedback": body.feedback})
    return JSONResponse({"ok": ok})


@app.get("/api/runs/{task_id}/events")
async def events_endpoint(task_id: str, request: Request) -> EventSourceResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")

    # Reconexão do EventSource: o browser reenvia o último id recebido, então
    # entregamos só os eventos novos (evita reprocessar o histórico inteiro).
    last_id = 0
    lei = request.headers.get("last-event-id")
    if lei:
        try:
            last_id = int(lei)
        except ValueError:
            last_id = 0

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


# UI estática (deve ser montada por último para não capturar as rotas /api).
app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
