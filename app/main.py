"""Aplicação FastAPI: API da esteira + streaming SSE + UI de acompanhamento."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from sse_starlette.sse import EventSourceResponse

from pydantic import BaseModel

from app.config import WEB_DIR, ensure_dirs, settings
from app.models import TaskInput, TaskInputRequest
from app.pipeline import steps  # noqa: F401
from app.pipeline.agents.base import is_simulated
from app import database
from app.events import global_bus
from app.models import RunStatus
from app.pipeline.engine import (
    RUNS, create_run, get_run, init_semaphore, restore_runs,
    start_pipeline, resume_pipeline,
)

app = FastAPI(title="Esteira Agêntica Local", version="0.2.0")


class NoCacheStatic(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path.endswith((".js", ".css", ".html")) or path == "/":
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return response

app.add_middleware(NoCacheStatic)


class CheckpointDecision(BaseModel):
    decision: str
    feedback: str = ""


@app.on_event("startup")
async def _startup() -> None:
    ensure_dirs()
    database.init_db()
    init_semaphore()
    restore_runs()
    if settings.run_retention_days > 0:
        asyncio.create_task(_cleanup_loop())


async def _cleanup_loop() -> None:
    while True:
        await asyncio.sleep(86400)
        database.delete_old_runs(settings.run_retention_days)


@app.get("/api/health")
async def health() -> dict:
    return {
        "ok": True,
        "simulated": is_simulated(),
        "default_model": settings.default_model,
        "default_effort": settings.default_effort,
        "max_concurrent_runs": settings.max_concurrent_runs,
        "active_runs": len([c for c in RUNS.values() if c.run.status == RunStatus.RUNNING]),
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
    return JSONResponse({
        "task_id": task_input.task_id,
        "task_input": json.loads(task_input.model_dump_json()),
    })


@app.get("/api/runs/summary")
async def runs_summary_endpoint() -> JSONResponse:
    by_phase = database.count_by_phase()
    awaiting = database.count_awaiting()
    total = sum(by_phase.values())
    done = by_phase.get("concluida", 0)
    return JSONResponse({
        "backlog": by_phase.get("backlog", 0),
        "ambiente": by_phase.get("ambiente", 0),
        "analise": by_phase.get("analise", 0),
        "aprovacao": by_phase.get("aprovacao", 0),
        "desenvolvimento": by_phase.get("desenvolvimento", 0),
        "validacao": by_phase.get("validacao", 0),
        "entrega": by_phase.get("entrega", 0),
        "concluida": done,
        "total": total,
        "active": total - done,
        "awaiting": awaiting,
    })


@app.get("/api/runs/awaiting")
async def runs_awaiting_endpoint() -> JSONResponse:
    rows = database.list_runs(status="waiting")
    return JSONResponse({
        "count": len(rows),
        "runs": [{"task_id": r["id"], "title": r["title"], "waiting_since": r["started_at"]} for r in rows],
    })


@app.get("/api/runs/{task_id}")
async def get_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx:
        data = json.loads(ctx.run.model_dump_json())
        data["last_event_id"] = ctx.bus._seq
        return JSONResponse(data)
    row = database.get_run_full(task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    return JSONResponse(row)


@app.post("/api/runs/{task_id}/start")
async def start_run_endpoint(task_id: str) -> JSONResponse:
    ctx = get_run(task_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    if ctx.run.status != RunStatus.IDLE:
        raise HTTPException(status_code=409, detail=f"run já iniciada (status: {ctx.run.status.value})")
    ctx.task = asyncio.create_task(start_pipeline(ctx))
    return JSONResponse({"ok": True, "task_id": task_id})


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
        raise HTTPException(
            status_code=404,
            detail="O servidor foi reiniciado e esta run não pode ser retomada. Crie a tarefa de novo.",
        )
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
    if ctx:
        return JSONResponse(ctx.list_context_files())
    row = database.get_run(task_id)
    if row is None:
        raise HTTPException(status_code=404, detail="run não encontrado")
    prefix = "_context:"
    return JSONResponse([
        {"name": key[len(prefix):], "content": content}
        for key, content in sorted((row["outputs"] or {}).items()) if key.startswith(prefix)
    ])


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



# ---- multi-run routes ----

@app.get("/api/runs")
async def list_runs_endpoint(
    status: str | None = None,
    phase: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> JSONResponse:
    rows = database.list_runs(status=status, phase=phase, limit=limit, offset=offset)
    for row in rows:
        outputs = row.pop("outputs") or {}
        row["pr_url"] = (outputs.get("pr_result.json") or {}).get("pr_url", "")
        ctx = get_run(row["id"])
        if ctx:
            row.update(ctx.card())
            for s in ctx.run.steps:
                if s.status.value == "running":
                    row["current_step"] = {"step_id": s.id, "title": s.title, "status": s.status.value}
                    break
    total_rows = database._fetchall("SELECT COUNT(*) FROM runs")
    total = total_rows[0][0] if total_rows else 0
    return JSONResponse({"runs": rows, "total": total, "last_event_id": global_bus._seq})




@app.get("/api/board/events")
async def board_events(request: Request, last_id: int = 0) -> EventSourceResponse:
    lei = request.headers.get("last-event-id")
    if lei:
        try:
            last_id = int(lei)
        except ValueError:
            pass

    async def gen():
        q = global_bus.subscribe(last_id)
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    eid, event = await asyncio.wait_for(q.get(), timeout=30)
                    yield {"id": str(eid), "event": "message", "data": json.dumps(event, ensure_ascii=False)}
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": ""}
        finally:
            global_bus.unsubscribe(q)

    return EventSourceResponse(gen())


app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
