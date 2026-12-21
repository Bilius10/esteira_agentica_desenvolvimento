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
from app.pipeline import steps  # noqa: F401
from app.pipeline.agents.base import is_simulated
from app.pipeline.engine import create_run, get_run, start_pipeline, resume_pipeline

app = FastAPI(title="Esteira Agêntica Local", version="0.2.0")


class CheckpointDecision(BaseModel):
    decision: str
    feedback: str = ""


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


@app.get("/api/runs/{task_id}")
async def get_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    data = json.loads(ctx.run.model_dump_json())
    data["last_event_id"] = ctx.bus._seq
    return JSONResponse(data)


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


@app.post("/api/runs/{task_id}/retry/{step_id}")
async def retry_step_endpoint(task_id: str, step_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    step = ctx.run.step(step_id)
    if step is None:
        raise HTTPException(status_code=404, detail=f"step {step_id} não encontrado")
    if step.status.value != "error":
        raise HTTPException(status_code=400, detail=f"step {step_id} não está em erro (status: {step.status.value})")
    if ctx.run.status.value == "running":
        raise HTTPException(status_code=409, detail="run já está em execução")
    ctx.task = asyncio.create_task(resume_pipeline(ctx, step_id))
    return JSONResponse({"ok": True, "task_id": task_id, "step_id": step_id})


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
