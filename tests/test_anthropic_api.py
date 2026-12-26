"""Provedor anthropic_api (API Messages da Anthropic) contra um servidor HTTP local.

O servidor (``FakeAnthropic``, stdlib, 127.0.0.1) responde ``GET /v1/models`` e
``POST /v1/messages`` a partir de filas roteiradas (status, cabeçalhos e corpo SSE em pedaços,
ou JSON) e grava cada pedido. As ferramentas são as de verdade, num workspace temporário:
nada sai da máquina.
"""
import asyncio
import base64
import json
import logging
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
from app import database
from app.main import app
from app.models import LogLevel, RunStatus
from app.pipeline import lifecycle
from app.pipeline.agents import prompting
from app.pipeline.engine import PipelineEngine
from app.pipeline.llm import anthropic_api, tools
from app.pipeline.llm import loop as loop_mod
from app.pipeline.llm import transport as transport_mod
from app.pipeline.llm.base import (
    AgentRequest,
    AssistantMessage,
    ConnectionConfig,
    ConnectionTestResult,
    ModelInfo,
    StopReason,
    StreamEnd,
    ToolCall,
    ToolOutput,
    ToolResultsMessage,
    UserMessage,
)
from app.pipeline.llm.errors import (
    AuthError,
    ContextFullError,
    NoCreditError,
    PermanentError,
    RateLimitError,
    RefusalError,
    TransientError,
)
from app.pipeline.llm.tools import ToolResult
from app.pipeline.llm.transport import HttpStatusError
from app.processes import connections, keystore
from tests.conftest import (
    analyst_answer,
    coder_answer,
    connection_fields,
    make_ctx,
    planner_answer,
    reviewer_answer,
)

KEY = "sk-ant-teste-SEGREDO-ABCD1234"
SECRET = "SEGREDO"
MODEL = "claude-teste-1"
SYSTEM = "instruções do agente"
MAIN_PY = "import os\n\nTOKEN = 'abc'\n"
FORBIDDEN = ("temperature", "top_p", "top_k", "thinking", "tool_choice")
EFFORT_CAPS = {"supported": True, "low": {"supported": True}, "medium": {"supported": True},
               "high": {"supported": False}, "xhigh": {"supported": None},
               "max": {"supported": True}}
# Modelo que aceita esforço só até high.
HIGH_CAPS = {"supported": True, "low": {"supported": True}, "medium": {"supported": True},
             "high": {"supported": True}, "xhigh": {"supported": False},
             "max": {"supported": False}}
NO_CREDIT_MESSAGE = ("Your credit balance is too low to access the Anthropic API. Please go to "
                     "Plans & Billing to upgrade or purchase credits.")
NEWLINE_KEY = "sk-ant-abc\nSEGREDO-1"
ACCENT_KEY = "sk-ant-SEGREDO-ação"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 10


# ── respostas roteiradas ──
def json_response(status, body, headers=None):
    return {"status": status, "headers": dict(headers or {}), "json": body}


def api_error(status, error_type, message, code=None, headers=None):
    error = {"type": error_type, "message": message}
    if code:
        error["details"] = {"error_code": code}
    return json_response(status, {"type": "error", "error": error, "request_id": "req_1"},
                         headers)


def model_entry(model_id=MODEL, *, max_input=200_000, max_tokens=64_000, effort=None,
                image=True, pdf=True, lifecycle_state="active", capabilities=True):
    entry = {"type": "model", "id": model_id, "display_name": model_id,
             "max_input_tokens": max_input, "max_tokens": max_tokens,
             "lifecycle": lifecycle_state}
    entry["capabilities"] = {
        "effort": effort if effort is not None else {"supported": False},
        "image_input": {"supported": image},
        "pdf_input": {"supported": pdf},
    } if capabilities else None
    return entry


def page(entries, has_more=False, last_id=None):
    last = last_id if last_id is not None else (entries[-1]["id"] if entries else None)
    return json_response(200, {"data": entries, "has_more": has_more,
                               "first_id": entries[0]["id"] if entries else None,
                               "last_id": last})


def sse(kind, data):
    return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def sse_start(input_tokens=10, output_tokens=1, cache_read=0, cache_write=0):
    usage = {"input_tokens": input_tokens, "output_tokens": output_tokens,
             "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": cache_write}
    return [sse("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": MODEL, "content": [],
        "stop_reason": None, "usage": usage}})]


def sse_block_start(index, block):
    return sse("content_block_start", {"type": "content_block_start", "index": index,
                                       "content_block": block})


def sse_delta(index, delta):
    return sse("content_block_delta", {"type": "content_block_delta", "index": index,
                                       "delta": delta})


def sse_block_stop(index):
    return sse("content_block_stop", {"type": "content_block_stop", "index": index})


def sse_block(index, block):
    return [sse_block_start(index, block), sse_block_stop(index)]


def sse_text(index, *parts):
    return [sse_block_start(index, {"type": "text", "text": ""}),
            *[sse_delta(index, {"type": "text_delta", "text": part}) for part in parts],
            sse_block_stop(index)]


def sse_tool(index, call_id, name, *parts):
    return [sse_block_start(index, {"type": "tool_use", "id": call_id, "name": name,
                                    "input": {}}),
            *[sse_delta(index, {"type": "input_json_delta", "partial_json": part})
              for part in parts],
            sse_block_stop(index)]


def sse_thinking(index, *parts, signature=""):
    events = [sse_block_start(index, {"type": "thinking", "thinking": "", "signature": ""})]
    events += [sse_delta(index, {"type": "thinking_delta", "thinking": part}) for part in parts]
    if signature:
        events.append(sse_delta(index, {"type": "signature_delta", "signature": signature}))
    events.append(sse_block_stop(index))
    return events


def sse_finish(reason, output_tokens=5, **usage):
    return [sse("message_delta", {"type": "message_delta",
                                  "delta": {"stop_reason": reason, "stop_sequence": None},
                                  "usage": {"output_tokens": output_tokens, **usage}}),
            sse("message_stop", {"type": "message_stop"})]


def sse_ping():
    return [sse("ping", {"type": "ping"})]


def sse_error(error_type, message, code=None):
    error = {"type": error_type, "message": message}
    if code:
        error["details"] = {"error_code": code}
    return [sse("error", {"type": "error", "error": error})]


def stream_response(*parts, piece=11):
    """Resposta SSE em pedaços pequenos (linhas e UTF-8 partidos entre os pedaços)."""
    data = b"".join(chunk for part in parts for chunk in part)
    return {"status": 200, "headers": {"Content-Type": "text/event-stream"},
            "chunks": [data[i:i + piece] for i in range(0, len(data), piece)]}


def answer_response(text, input_tokens=10, output_tokens=5):
    return stream_response(sse_start(input_tokens, 1), sse_text(0, text),
                           sse_finish("end_turn", output_tokens))


def read_response(call_id="toolu_1", path="app/main.py"):
    """Uma rodada em que o modelo pede um Read de ``path``."""
    return stream_response(sse_start(), sse_tool(0, call_id, "Read",
                                                 json.dumps({"file_path": path})),
                           sse_finish("tool_use"))


# ── servidor local ──
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.fake.respond(self)

    def do_POST(self):
        self.server.fake.respond(self)

    def log_message(self, format, *args):
        pass


def _write(handler, response):
    try:
        handler.send_response(response["status"])
        for name, value in response.get("headers", {}).items():
            handler.send_header(name, value)
        handler.send_header("Connection", "close")
        if "json" in response:
            data = json.dumps(response["json"]).encode("utf-8")
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for chunk in response["chunks"]:
            handler.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            handler.wfile.flush()
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass


class FakeAnthropic:
    """Imita a API: filas de respostas por rota e o registro de cada pedido.

    ``models``: respostas de ``GET /v1/models`` (a última se repete). ``messages``: respostas
    de ``POST /v1/messages``, na ordem. ``on_message`` (opcional) escolhe a resposta pelo
    corpo JSON do pedido.
    """

    def __init__(self):
        self.models = [page([model_entry()])]
        self.messages = []
        self.on_message = None
        self.requests = []
        self._lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.fake = self
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def posts(self):
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == "/v1/messages"]

    def gets(self):
        return [r for r in self.requests if r["method"] == "GET" and r["path"] == "/v1/models"]

    def respond(self, handler):
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        parsed = urlsplit(handler.path)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        record = {"method": handler.command, "path": parsed.path,
                  "query": parse_qs(parsed.query),
                  "headers": {name.lower(): value for name, value in handler.headers.items()},
                  "raw": raw, "json": body}
        with self._lock:
            self.requests.append(record)
            response = self._next(record)
        _write(handler, response)

    def _next(self, record):
        if record["method"] == "GET" and record["path"] == "/v1/models":
            return self.models.pop(0) if len(self.models) > 1 else self.models[0]
        if record["method"] == "POST" and record["path"] == "/v1/messages":
            if self.on_message is not None:
                return self.on_message(record["json"])
            if self.messages:
                return self.messages.pop(0)
            return api_error(400, "invalid_request_error", "chamada fora do roteiro")
        return api_error(404, "not_found_error", "rota desconhecida")

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(autouse=True)
def _sem_proxy(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


@pytest.fixture
def api(monkeypatch):
    fake = FakeAnthropic()
    monkeypatch.setattr(anthropic_api, "API_BASE_URL", fake.url)
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    yield fake
    fake.close()


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text(MAIN_PY, encoding="utf-8")
    return root


# ── execução ──
def make_request(workspace, **overrides):
    fields = {"model": MODEL, "system_prompt": SYSTEM, "user_message": "pergunta",
              "effort": "medium", "workspace": workspace,
              "connection": ConnectionConfig("anthropic_api", api_key=KEY)}
    fields.update(overrides)
    return AgentRequest(**fields)


def run(request, on_activity=None):
    return asyncio.run(anthropic_api.AnthropicApiProvider().run(request, on_activity))


def assert_no_key(error, caplog, request=None):
    assert KEY not in str(error) and SECRET not in str(error)
    assert SECRET not in caplog.text
    if request is not None:
        assert KEY not in repr(request) and SECRET not in repr(request)


def run_error(request, kind, caplog):
    with pytest.raises(kind) as raised:
        run(request)
    assert_no_key(raised.value, caplog, request)
    return raised.value


def reads_of(activities):
    return [act.value for act in activities if act.kind == "read"]


def new_client(caps=None):
    return anthropic_api.AnthropicClient(anthropic_api._transport(KEY), caps)


def collect_client(client, history=None, effort="medium"):
    async def go():
        stream = client.stream(instructions=SYSTEM, history=history or [UserMessage("oi")],
                               tools=tools.TOOL_SPECS, model=MODEL, effort=effort,
                               allow_tools=True)
        return [event async for event in stream]
    return asyncio.run(go())


def build_body(client, effort="medium", history=None, allow_tools=True):
    return client.build_body(instructions=SYSTEM, history=history or [UserMessage("oi")],
                             tools=tools.TOOL_SPECS, model=MODEL, effort=effort,
                             allow_tools=allow_tools)


def anthropic_connection(key=KEY):
    """Conexão anthropic_api gravada no banco, com a chave direto no keystore (sem cadastro)."""
    connection = database.create_connection({"id": str(uuid.uuid4()), "kind": "anthropic_api",
                                             "name": "Anthropic", "base_url": ""})
    keystore.save(connection["id"], key)
    return connection


def task_ctx(workspace, connection, **task_fields):
    """Run que usa ``connection``, com o workspace de teste."""
    ctx = make_ctx(connection=False)
    ctx.task_input = ctx.task_input.model_copy(update={**connection_fields(connection),
                                                       **task_fields})
    ctx.workspace = workspace
    return ctx


def step_lines(ctx):
    return [line.msg for step in ctx.run.steps for line in step.logs]


# ── critérios principais ──
def test_resposta_simples(api, ws):
    api.messages.append(stream_response(
        sse_start(input_tokens=5, output_tokens=1, cache_read=100, cache_write=20),
        sse_ping(), sse_text(0, "Olá, ", "mundo"), sse_finish("end_turn", output_tokens=7)))
    result = run(make_request(ws))
    assert result.text == "Olá, mundo"
    assert (result.input_tokens, result.output_tokens) == (125, 7)
    (post,) = api.posts()
    body = post["json"]
    assert body["model"] == MODEL and body["max_tokens"] == 64_000
    assert body["stream"] is True and body["cache_control"] == {"type": "ephemeral"}
    assert body["system"] == SYSTEM
    assert body["messages"] == [{"role": "user", "content": [{"type": "text", "text": "pergunta"}]}]
    assert body["tools"] == [{"name": spec.name, "description": spec.description,
                              "input_schema": spec.parameters} for spec in tools.TOOL_SPECS]
    for forbidden in FORBIDDEN:
        assert forbidden not in body
    assert "output_config" not in body
    assert post["headers"]["x-api-key"] == KEY
    assert post["headers"]["anthropic-version"] == "2026-10-21"
    assert post["headers"]["content-type"].startswith("application/json")
    (get,) = api.gets()
    assert get["headers"]["x-api-key"] == KEY and get["query"] == {"limit": ["1000"]}


def test_ferramenta_e_resposta(api, ws):
    api.messages += [
        stream_response(sse_start(), sse_text(0, "Vou ler."),
                        sse_tool(1, "toolu_1", "Read", '{"file_', 'path": "app/', 'main.py"}'),
                        sse_finish("tool_use")),
        answer_response("pronto"),
    ]
    activities = []
    result = run(make_request(ws), on_activity=activities.append)
    assert result.text == "pronto"
    assert reads_of(activities) == ["app/main.py"]
    first, second = api.posts()
    messages = second["json"]["messages"]
    assert len(messages) == 3
    assert messages[0] == {"role": "user", "content": [{"type": "text", "text": "pergunta"}]}
    assert messages[1] == {"role": "assistant", "content": [
        {"type": "text", "text": "Vou ler."},
        {"type": "tool_use", "id": "toolu_1", "name": "Read",
         "input": {"file_path": "app/main.py"}}]}
    assert messages[2]["role"] == "user"
    (block,) = messages[2]["content"]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "toolu_1"
    assert block["is_error"] is False and "TOKEN = 'abc'" in block["content"]
    assert second["json"]["tools"] == first["json"]["tools"]


def test_raciocinio_volta_byte_a_byte(api, ws):
    api.messages += [
        stream_response(sse_start(),
                        sse_thinking(0, "Pensando ", "no caso", signature="sig-abc=="),
                        sse_block(1, {"type": "redacted_thinking", "data": "cifrado=="}),
                        sse_thinking(2, signature="sig-vazia"),
                        sse_block(3, {"type": "redacted_thinking", "data": ""}),
                        sse_tool(4, "toolu_9", "Read", '{"file_path": "app/main.py"}'),
                        sse_finish("tool_use")),
        answer_response("fim"),
    ]
    assert run(make_request(ws)).text == "fim"
    expected = [
        {"type": "thinking", "thinking": "Pensando no caso", "signature": "sig-abc=="},
        {"type": "redacted_thinking", "data": "cifrado=="},
        {"type": "thinking", "thinking": "", "signature": "sig-vazia"},
        {"type": "redacted_thinking", "data": ""},
        {"type": "tool_use", "id": "toolu_9", "name": "Read",
         "input": {"file_path": "app/main.py"}},
    ]
    second = api.posts()[1]["json"]
    assert second["messages"][1] == {"role": "assistant", "content": expected}
    assert json.dumps(second["messages"][1]["content"], sort_keys=True) == json.dumps(
        expected, sort_keys=True)


def test_resposta_cortada_nao_reenvia_tool_use_incompleto(api, ws):
    api.messages += [
        stream_response(sse_start(), sse_text(0, "parte um, "),
                        sse_tool(1, "toolu_2", "Read", '{"file_path": "app/ma'),
                        sse_finish("max_tokens")),
        answer_response("parte dois"),
    ]
    activities = []
    result = run(make_request(ws), on_activity=activities.append)
    assert result.text == "parte um, parte dois"
    assert reads_of(activities) == []
    posts = api.posts()
    assert len(posts) == 2
    messages = posts[1]["json"]["messages"]
    assert messages[1] == {"role": "assistant", "content": [{"type": "text", "text": "parte um, "}]}
    assert messages[-1] == {"role": "user",
                            "content": [{"type": "text", "text": loop_mod.CONTINUE_PROMPT}]}


def test_resposta_cortada_depois_de_texto_vazio_nao_reenvia_o_bloco(api, ws):
    api.messages += [
        stream_response(sse_start(), sse_thinking(0, "pensando", signature="sig-1"),
                        [sse_block_start(1, {"type": "text", "text": ""})],
                        sse_finish("max_tokens")),
        answer_response("resposta"),
    ]
    assert run(make_request(ws)).text == "resposta"
    posts = api.posts()
    assert len(posts) == 2
    messages = posts[1]["json"]["messages"]
    assert messages[1] == {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "pensando", "signature": "sig-1"}]}
    for message in messages:
        assert {"type": "text", "text": ""} not in message["content"]
    assert messages[-1]["role"] == "user"


def test_corte_so_com_texto_vazio_omite_a_mensagem(api):
    api.messages.append(stream_response(
        sse_start(), [sse_block_start(0, {"type": "text", "text": ""})],
        sse_finish("max_tokens")))
    events = collect_client(new_client())
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.MAX_TOKENS
    assert end.raw == []
    messages = new_client().build_messages(
        [UserMessage("p"), AssistantMessage("", raw=[]), UserMessage("continue")])
    assert [message["role"] for message in messages] == ["user", "user"]


def test_erro_no_meio_do_stream_repete_e_conta_os_tokens(api, ws):
    api.messages += [
        stream_response(sse_start(input_tokens=30, output_tokens=1),
                        [sse_block_start(0, {"type": "text", "text": ""}),
                         sse_delta(0, {"type": "text_delta", "text": "parcial"})],
                        sse_error("overloaded_error", "Overloaded")),
        answer_response("ok", input_tokens=10, output_tokens=5),
    ]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok"
    assert retries == [(1, 3, 0)]
    assert (result.input_tokens, result.output_tokens) == (40, 6)
    assert len(api.posts()) == 2


@pytest.mark.parametrize("status, error_type", [(401, "authentication_error"),
                                                (403, "permission_error")])
def test_chave_recusada_e_auth_error(api, ws, caplog, status, error_type):
    caplog.set_level(logging.DEBUG)
    api.messages.append(api_error(status, error_type, f"invalid x-api-key: {KEY}"))
    err = run_error(make_request(ws), AuthError, caplog)
    assert str(status) in str(err) and error_type in str(err)
    assert len(api.posts()) == 1


def test_402_e_sem_saldo(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.messages.append(api_error(402, "billing_error", "Your credit balance is too low"))
    run_error(make_request(ws), NoCreditError, caplog)
    assert len(api.posts()) == 1


def test_400_sem_saldo_nao_repete(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.messages.append(api_error(400, "invalid_request_error", NO_CREDIT_MESSAGE))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, NoCreditError, caplog)
    assert err.retryable is False
    assert retries == [] and len(api.posts()) == 1


def test_sem_saldo_no_meio_do_stream_conta_os_tokens(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    api.messages.append(stream_response(
        sse_start(input_tokens=30, output_tokens=1),
        [sse_block_start(0, {"type": "text", "text": ""}),
         sse_delta(0, {"type": "text_delta", "text": "parcial"})],
        sse_error("invalid_request_error", NO_CREDIT_MESSAGE)))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, NoCreditError, caplog)
    assert err.input_tokens >= 30
    assert retries == [] and len(api.posts()) == 1


def test_429_com_retry_after_repassa_a_espera(api, ws):
    api.messages += [api_error(429, "rate_limit_error", "devagar", headers={"retry-after": "0.01"}),
                     answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0.01)]


def test_429_sem_retry_after_usa_a_espera_padrao(api, ws):
    api.messages += [api_error(429, "rate_limit_error", "devagar"), answer_response("ok")]
    retries = []
    result = run(make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert result.text == "ok" and retries == [(1, 3, 0)]
    body = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": "x"}})
    err = anthropic_api.classify_http_error(HttpStatusError(429, {}, body))
    assert isinstance(err, RateLimitError) and err.retry_after is None


def test_429_teto_de_gasto_nao_repete(api, ws, caplog):
    api.messages.append(api_error(429, "rate_limit_error", "limite de gasto atingido",
                                  code="enforced_spend_limit_reached"))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    run_error(request, NoCreditError, caplog)
    assert retries == [] and len(api.posts()) == 1


def test_529_repete_ate_o_maximo(api, ws, caplog):
    api.messages += [api_error(529, "overloaded_error", "Overloaded")] * 3
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, TransientError, caplog)
    assert err.retryable is True
    assert retries == [(1, 3, 0), (2, 3, 0)] and len(api.posts()) == 3


def test_529_com_x_should_retry_false_nao_repete(api, ws, caplog):
    api.messages.append(api_error(529, "overloaded_error", "Overloaded",
                                  headers={"x-should-retry": "false"}))
    retries = []
    request = make_request(ws, on_retry=lambda a, m, w: retries.append((a, m, w)))
    err = run_error(request, TransientError, caplog)
    assert err.retryable is False and TransientError.retryable is True
    assert retries == [] and len(api.posts()) == 1


def test_400_de_limite_de_gasto_e_outro_400(api, ws, caplog):
    api.messages.append(api_error(400, "invalid_request_error",
                                  "You have reached your specified API usage limits."))
    run_error(make_request(ws), NoCreditError, caplog)
    api.messages.append(api_error(400, "invalid_request_error", "max_tokens: muito grande"))
    err = run_error(make_request(ws), PermanentError, caplog)
    assert not isinstance(err, NoCreditError)
    assert len(api.posts()) == 2


# ── chave com caracteres inválidos ──
@pytest.mark.parametrize("key", [NEWLINE_KEY, ACCENT_KEY], ids=["quebra", "acento"])
def test_chave_invalida_na_conexao_e_auth_error_sem_pedido(api, ws, caplog, key):
    caplog.set_level(logging.DEBUG)
    config = ConnectionConfig("anthropic_api", api_key=key)
    with pytest.raises(AuthError) as err:
        run(make_request(ws, connection=config))
    assert str(err.value) == transport_mod.INVALID_KEY_MESSAGE
    assert err.value.retryable is False
    assert api.requests == []
    assert "capacidades" not in caplog.text
    assert SECRET not in str(err.value) and SECRET not in caplog.text

    provider = anthropic_api.AnthropicApiProvider()
    for operation in (provider.test_connection, provider.list_models):
        with pytest.raises(AuthError) as op_err:
            asyncio.run(operation(config))
        assert str(op_err.value) == transport_mod.INVALID_KEY_MESSAGE
        assert SECRET not in str(op_err.value)
    assert api.requests == []
    assert SECRET not in caplog.text


def test_chave_editada_a_mao_nao_vaza_no_log_da_tarefa(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    connection = anthropic_connection(NEWLINE_KEY)
    ctx = task_ctx(ws, connection)
    with pytest.raises(AuthError) as err:
        asyncio.run(prompting.call_agent(ctx, "s2", "analyst", "p"))
    assert str(err.value) == transport_mod.INVALID_KEY_MESSAGE
    escaped = [NEWLINE_KEY, repr(NEWLINE_KEY)[1:-1], repr(NEWLINE_KEY.encode())[2:-1],
               json.dumps(NEWLINE_KEY)[1:-1]]
    for text in [str(err.value), caplog.text, *step_lines(ctx)]:
        assert SECRET not in text
        for form in escaped:
            assert form not in text
    assert api.requests == []

    result = asyncio.run(connections.test(connection["id"]))
    assert result["ok"] is False and result["message"] == "Chave inválida ou sem login."
    assert api.requests == []
    assert SECRET not in caplog.text


# ── stream ──
def test_usage_do_message_delta_substitui_sem_somar(api, ws):
    api.messages.append(stream_response(
        sse_start(input_tokens=5, output_tokens=1, cache_read=100, cache_write=20),
        sse_text(0, "ok"),
        sse_finish("end_turn", output_tokens=9, input_tokens=50, cache_read_input_tokens=3)))
    result = run(make_request(ws))
    assert (result.input_tokens, result.output_tokens) == (50 + 3 + 20, 9)


def test_json_invalido_no_tool_use_vira_valor_bruto(api):
    api.messages.append(stream_response(
        sse_start(), sse_tool(0, "toolu_x", "Read", '{"file_path": '),
        sse_tool(1, "toolu_y", "Glob", "[1, 2]"), sse_tool(2, "toolu_z", "Grep"),
        sse_finish("tool_use")))
    events = collect_client(new_client())
    calls = [event for event in events if isinstance(event, ToolCall)]
    assert calls == [ToolCall("toolu_x", "Read", '{"file_path": '),
                     ToolCall("toolu_y", "Glob", [1, 2]), ToolCall("toolu_z", "Grep", {})]
    end = events[-1]
    assert isinstance(end, StreamEnd) and end.reason == StopReason.TOOL_USE
    assert [block["input"] for block in end.raw] == [{}, {}, {}]


@pytest.mark.parametrize("reason, kind", [("refusal", RefusalError),
                                          ("model_context_window_exceeded", ContextFullError)])
def test_motivos_de_parada_que_sao_erro(api, ws, caplog, reason, kind):
    api.messages.append(stream_response(sse_start(), sse_text(0, "não"), sse_finish(reason)))
    run_error(make_request(ws), kind, caplog)


def test_motivo_desconhecido_vira_fim_com_aviso(api, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.messages.append(stream_response(sse_start(), sse_text(0, "oi"), sse_finish("novo_motivo")))
    events = collect_client(new_client())
    assert events[-1].reason == StopReason.END and events[-1].raw == [{"type": "text", "text": "oi"}]
    assert "novo_motivo" in caplog.text


def test_stream_que_termina_sem_motivo_e_falha_passageira_com_os_tokens(api):
    api.messages.append(stream_response(sse_start(input_tokens=7, output_tokens=2),
                                        sse_text(0, "meio")))
    with pytest.raises(TransientError) as err:
        collect_client(new_client())
    assert "terminou antes do fim" in str(err.value)
    assert (err.value.input_tokens, err.value.output_tokens) == (7, 2)


# ── modelos e teste da conexão ──
def test_list_models_com_paginacao(api):
    api.models = [
        page([model_entry("modelo-a")], has_more=True, last_id="modelo-a"),
        page([model_entry("modelo-b", max_input=None, max_tokens=None, capabilities=False),
              model_entry("modelo-c", lifecycle_state="deprecated")]),
    ]
    models = asyncio.run(anthropic_api.AnthropicApiProvider().list_models(
        ConnectionConfig("anthropic_api", api_key=KEY)))
    assert models == [ModelInfo("modelo-a", 200_000, 64_000), ModelInfo("modelo-b", None, None),
                      ModelInfo("modelo-c", 200_000, 64_000)]
    first, second = api.gets()
    assert first["query"] == {"limit": ["1000"]}
    assert second["query"] == {"limit": ["1000"], "after_id": ["modelo-a"]}
    assert all(get["headers"]["x-api-key"] == KEY for get in api.gets())
    assert api.posts() == []


def test_list_models_sem_chave_e_auth_error(api):
    with pytest.raises(AuthError):
        asyncio.run(anthropic_api.AnthropicApiProvider().list_models(
            ConnectionConfig("anthropic_api")))
    assert api.requests == []


def test_fetch_models_para_quando_o_last_id_se_repete_ou_falta(api):
    api.models = [page([model_entry("a")], has_more=True, last_id="a")]
    models = asyncio.run(anthropic_api.fetch_models(anthropic_api._transport(KEY)))
    assert [caps.id for caps in models] == ["a", "a"] and len(api.gets()) == 2
    api.requests.clear()
    api.models = [json_response(200, {"data": [model_entry("b")], "has_more": True})]
    models = asyncio.run(anthropic_api.fetch_models(anthropic_api._transport(KEY)))
    assert [caps.id for caps in models] == ["b"] and len(api.gets()) == 1


def test_parse_model_aceita_capacidades_e_limites_nulos():
    caps = anthropic_api.parse_model({"id": "m", "capabilities": None,
                                      "max_input_tokens": None, "max_tokens": None})
    assert caps == anthropic_api.ModelCapabilities("m")
    assert caps.effort_supported is False and caps.effort_levels == frozenset()
    partial = anthropic_api.parse_model({
        "id": "m", "max_input_tokens": 0, "max_tokens": "10", "lifecycle": "deprecated",
        "capabilities": {"effort": None, "image_input": None, "pdf_input": {"supported": False}}})
    assert partial.max_input_tokens is None and partial.max_tokens is None
    assert partial.image_input is None and partial.pdf_input is False and partial.deprecated
    levels = anthropic_api.parse_model(model_entry(effort=EFFORT_CAPS))
    assert levels.effort_supported is True
    assert levels.effort_levels == frozenset({"low", "medium", "max"})
    assert anthropic_api.parse_model({"display_name": "sem id"}) is None


def test_test_connection_sem_gastar_tokens(api):
    provider = anthropic_api.AnthropicApiProvider()
    ok = asyncio.run(provider.test_connection(ConnectionConfig("anthropic_api", api_key=KEY)))
    assert ok == ConnectionTestResult(True, "")
    (get,) = api.gets()
    assert get["query"] == {"limit": ["1000"]} and get["headers"]["x-api-key"] == KEY
    assert api.posts() == []
    empty = asyncio.run(provider.test_connection(ConnectionConfig("anthropic_api")))
    assert empty == ConnectionTestResult(False, "Informe a chave de API da conexão.")
    assert len(api.requests) == 1


def test_test_connection_com_chave_recusada(api, caplog):
    caplog.set_level(logging.DEBUG)
    api.models = [api_error(401, "authentication_error", f"invalid x-api-key {KEY}")]
    with pytest.raises(AuthError) as err:
        asyncio.run(anthropic_api.AnthropicApiProvider().test_connection(
            ConnectionConfig("anthropic_api", api_key=KEY)))
    assert connections.reason_for(err.value) == "Chave inválida ou sem login."
    assert_no_key(err.value, caplog)
    assert api.posts() == []


# ── esforço ──
@pytest.mark.parametrize("effort, sent, warned", [
    ("medium", "medium", False),
    ("max", "max", False),
    ("low", "low", False),
    ("high", "medium", True),
    ("xhigh", "medium", True),
    ("default", None, False),
    ("", None, False),
    ("turbo", None, False),
])
def test_esforco_enviado_so_quando_o_modelo_aceita(caplog, effort, sent, warned):
    caplog.set_level(logging.WARNING, logger="esteira")
    client = new_client(anthropic_api.parse_model(model_entry(effort=EFFORT_CAPS)))
    body = build_body(client, effort=effort)
    if sent is None:
        assert "output_config" not in body
    else:
        assert body["output_config"] == {"effort": sent}
    assert ("não aceito pelo modelo" in caplog.text) is warned
    if warned:
        assert f"esforço {effort} não aceito pelo modelo {MODEL}; usando {sent}" in caplog.text
    assert SECRET not in caplog.text


def test_esforco_sem_nivel_abaixo_nulo_ou_sem_capacidades_nao_vai(caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    only_high = new_client(anthropic_api.parse_model(model_entry(
        effort={"supported": True, "high": {"supported": True}})))
    assert "output_config" not in build_body(only_high, effort="low")
    assert "nenhum nível menor aceito" in caplog.text
    caplog.clear()
    null_support = new_client(anthropic_api.parse_model(model_entry(
        effort={"supported": None, "medium": {"supported": True}})))
    assert "output_config" not in build_body(null_support, effort="medium")
    assert "não informa suporte a esforço" in caplog.text
    caplog.clear()
    assert "output_config" not in build_body(new_client(None), effort="high")
    assert "não informa suporte a esforço" in caplog.text


def test_aviso_de_esforco_sai_uma_vez_por_cliente(caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    client = new_client(anthropic_api.parse_model(model_entry(effort=EFFORT_CAPS)))
    for _ in range(3):
        assert build_body(client, effort="high")["output_config"] == {"effort": "medium"}
    assert caplog.text.count("não aceito pelo modelo") == 1


def test_esforco_nao_aceito_cai_para_o_mais_proximo_na_execucao(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.models = [page([model_entry(effort=EFFORT_CAPS)])]
    api.messages.append(answer_response("ok"))
    assert run(make_request(ws, effort="high")).text == "ok"
    assert api.posts()[0]["json"]["output_config"] == {"effort": "medium"}
    assert f"esforço high não aceito pelo modelo {MODEL}; usando medium" in caplog.text


def test_lista_de_modelos_que_falha_usa_os_padroes(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.models = [api_error(500, "api_error", "falhou")]
    api.messages.append(answer_response("ok"))
    assert run(make_request(ws, effort="high")).text == "ok"
    body = api.posts()[0]["json"]
    assert body["max_tokens"] == anthropic_api.DEFAULT_MAX_TOKENS
    assert "output_config" not in body
    assert "HttpStatusError" in caplog.text and SECRET not in caplog.text


def test_modelo_fora_da_lista_usa_os_padroes(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    api.messages.append(answer_response("ok"))
    assert run(make_request(ws, model="outro-modelo")).text == "ok"
    body = api.posts()[0]["json"]
    assert body["model"] == "outro-modelo"
    assert body["max_tokens"] == anthropic_api.DEFAULT_MAX_TOKENS
    assert "não encontrado" in caplog.text


# ── avisos no log da etapa ──
def test_aviso_de_esforco_reduzido_sai_uma_vez_por_execucao(api, ws):
    api.models = [page([model_entry(effort=HIGH_CAPS)])]
    api.messages += [read_response(), answer_response("ok")]
    avisos = []
    assert run(make_request(ws, effort="max", on_warning=avisos.append)).text == "ok"
    assert avisos == [f"esforço max não aceito pelo modelo {MODEL}; usando high"]
    posts = api.posts()
    assert len(posts) == 2
    assert all(post["json"]["output_config"] == {"effort": "high"} for post in posts)


def test_aviso_de_capacidades_sai_uma_vez(api, ws):
    api.models = [api_error(500, "api_error", "falhou")]
    api.messages += [read_response(), answer_response("ok")]
    avisos = []
    assert run(make_request(ws, effort="default", on_warning=avisos.append)).text == "ok"
    assert len(api.posts()) == 2
    assert len(avisos) == 1
    assert "capacidades" in avisos[0] and "HttpStatusError" in avisos[0]
    assert SECRET not in avisos[0]

    api.models = [page([model_entry()])]
    api.messages.append(answer_response("ok"))
    outros = []
    request = make_request(ws, model="outro-modelo", effort="default", on_warning=outros.append)
    assert run(request).text == "ok"
    assert len(outros) == 1 and "não encontrado" in outros[0]


def test_aviso_de_arquivo_nao_aceito_sai_uma_vez(api, ws):
    (ws / "app" / "img.png").write_bytes(PNG)
    api.models = [page([model_entry(image=False)])]
    api.messages += [read_response("toolu_1", "app/img.png"),
                     read_response("toolu_2", "app/img.png"),
                     answer_response("ok")]
    avisos = []
    assert run(make_request(ws, on_warning=avisos.append)).text == "ok"
    assert len(api.posts()) == 3
    file_warnings = [aviso for aviso in avisos if "não aceita este tipo de arquivo" in aviso]
    assert len(file_warnings) == 1 and "image/png" in file_warnings[0]


def test_callback_de_aviso_com_erro_nao_derruba_o_agente(api, ws, caplog):
    caplog.set_level(logging.WARNING, logger="esteira")

    def broken(message):
        raise RuntimeError("o callback falhou")
    api.messages.append(answer_response("ok"))
    assert run(make_request(ws, model="outro-modelo", on_warning=broken)).text == "ok"
    assert "falha no aviso da etapa: RuntimeError" in caplog.text


def test_call_agent_leva_o_aviso_de_esforco_ao_log_da_etapa(api, ws, caplog):
    caplog.set_level(logging.DEBUG)
    connection = anthropic_connection(KEY)
    ctx = task_ctx(ws, connection, model=MODEL, effort="max")
    api.models = [page([model_entry(effort=HIGH_CAPS)])]
    api.messages += [read_response(), answer_response('{"a": 1}')]
    assert asyncio.run(prompting.call_agent(ctx, "s2", "analyst", "p")) == {"a": 1}
    warns = [line for line in ctx.run.step("s2").logs if "esforço max não aceito" in line.msg]
    assert len(warns) == 1 and warns[0].level == LogLevel.WARN
    assert SECRET not in warns[0].msg
    assert all(SECRET not in line for line in step_lines(ctx))
    assert SECRET not in caplog.text


# ── histórico e mídia ──
def test_imagem_do_read_vai_em_base64_no_tool_result(api, ws):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    (ws / "app" / "img.png").write_bytes(png)
    api.messages += [
        stream_response(sse_start(), sse_tool(0, "toolu_i", "Read", '{"file_path": "app/img.png"}'),
                        sse_finish("tool_use")),
        answer_response("vi a imagem"),
    ]
    assert run(make_request(ws)).text == "vi a imagem"
    (block,) = api.posts()[1]["json"]["messages"][2]["content"]
    assert block["tool_use_id"] == "toolu_i"
    text, image = block["content"]
    assert text["type"] == "text" and "image/png" in text["text"]
    assert image == {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                 "data": base64.b64encode(png).decode()}}


def _media_history(*results):
    calls = tuple(ToolCall(f"t{i}", "Read", {"file_path": f"f{i}"}) for i in range(len(results)))
    raw = [{"type": "tool_use", "id": call.id, "name": "Read", "input": call.arguments}
           for call in calls]
    outputs = tuple(ToolOutput(call.id, "Read", result) for call, result in zip(calls, results))
    return [UserMessage("pergunta"), AssistantMessage("", calls, raw=raw),
            ToolResultsMessage(outputs)]


def test_pdf_vai_como_document_e_tipo_nao_aceito_vai_so_com_o_texto(caplog):
    caplog.set_level(logging.WARNING, logger="esteira")
    pdf = ToolResult("doc.pdf (application/pdf, 8 bytes)", data=b"%PDF-1.4",
                     media_type="application/pdf")
    png = ToolResult("a.png (image/png, 4 bytes)", data=b"\x89PNG", media_type="image/png")
    zipped = ToolResult("a.zip", data=b"PK", media_type="application/zip")
    history = _media_history(pdf, png, zipped)

    accepted = new_client(anthropic_api.parse_model(model_entry())).build_messages(history)
    pdf_block, png_block, zip_block = accepted[-1]["content"]
    assert pdf_block == {"type": "tool_result", "tool_use_id": "t0", "is_error": False, "content": [
        {"type": "text", "text": pdf.text},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                         "data": base64.b64encode(b"%PDF-1.4").decode()}}]}
    assert png_block["content"][1]["type"] == "image"
    assert zip_block["content"] == "a.zip\n\n" + anthropic_api._UNSUPPORTED_FILE_NOTE

    caplog.clear()
    no_image = new_client(anthropic_api.parse_model(model_entry(image=False, pdf=False)))
    blocks = no_image.build_messages(history)[-1]["content"]
    assert blocks[0]["content"] == pdf.text + "\n\n" + anthropic_api._UNSUPPORTED_FILE_NOTE
    assert blocks[1]["content"] == png.text + "\n\n" + anthropic_api._UNSUPPORTED_FILE_NOTE
    assert "não aceita este tipo de arquivo" in caplog.text

    caplog.clear()
    no_image.build_messages([*history, UserMessage("continue")])
    assert "não aceita este tipo de arquivo" not in caplog.text


def test_aviso_depois_dos_resultados_vira_outra_mensagem_user():
    raw = [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a"}}]
    history = [
        UserMessage("pergunta"),
        AssistantMessage("", (ToolCall("t1", "Read", {"file_path": "a"}),), raw=raw),
        ToolResultsMessage((ToolOutput("t1", "Read", ToolResult("conteúdo")),)),
        UserMessage("aviso do loop"),
        AssistantMessage("", raw=[]),
        AssistantMessage("só texto"),
    ]
    messages = new_client().build_messages(history)
    assert messages == [
        {"role": "user", "content": [{"type": "text", "text": "pergunta"}]},
        {"role": "assistant", "content": raw},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                      "content": "conteúdo", "is_error": False}]},
        {"role": "user", "content": [{"type": "text", "text": "aviso do loop"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "só texto"}]},
    ]
    assert messages[1]["content"] is raw


def test_allow_tools_false_envia_tool_choice_none():
    client = new_client(anthropic_api.parse_model(model_entry()))
    blocked = build_body(client, allow_tools=False)
    allowed = build_body(client, allow_tools=True)
    assert blocked["tool_choice"] == {"type": "none"}
    assert blocked["tools"] == allowed["tools"]
    assert {name: value for name, value in blocked.items() if name != "tool_choice"} == allowed
    assert "tool_choice" not in allowed
    for forbidden in ("temperature", "top_p", "top_k", "thinking"):
        assert forbidden not in blocked
    empty = client.build_body(instructions=SYSTEM, history=[UserMessage("oi")], tools=[],
                              model=MODEL, effort="medium", allow_tools=False)
    assert "tool_choice" not in empty and "tools" not in empty


@pytest.mark.parametrize("connection", [None, ConnectionConfig("anthropic_api"),
                                        ConnectionConfig("anthropic_api", api_key="")])
def test_run_sem_conexao_ou_sem_chave(api, ws, caplog, connection):
    err = run_error(make_request(ws, connection=connection), AuthError, caplog)
    assert "cadastre a chave" in str(err)
    assert api.requests == []


# ── classificação dos erros ──
def _status_error(status, error_type="api_error", message="falhou", code=None, headers=None):
    error = {"type": error_type, "message": message}
    if code:
        error["details"] = {"error_code": code}
    return HttpStatusError(status, headers or {}, json.dumps({"type": "error", "error": error}))


@pytest.mark.parametrize("status, error_type, message, code, kind", [
    (401, "authentication_error", "chave inválida", None, AuthError),
    (403, "permission_error", "sem permissão", None, AuthError),
    (402, "billing_error", "sem saldo", None, NoCreditError),
    (400, "invalid_request_error", "You have reached your specified API usage limits", None,
     NoCreditError),
    (400, "invalid_request_error", "Monthly Spend Limit reached", None, NoCreditError),
    (400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API",
     None, NoCreditError),
    (400, "invalid_request_error", "max_tokens: muito grande", None, PermanentError),
    (404, "not_found_error", "modelo não existe", None, PermanentError),
    (413, "request_too_large", "grande demais", None, PermanentError),
    (422, "invalid_request_error", "inválido", None, PermanentError),
    (429, "rate_limit_error", "devagar", None, RateLimitError),
    (429, "rate_limit_error", "teto", "enforced_spend_limit_reached", NoCreditError),
    (500, "api_error", "interno", None, TransientError),
    (502, "api_error", "gateway", None, TransientError),
    (503, "api_error", "indisponível", None, TransientError),
    (504, "timeout_error", "demorou", None, TransientError),
    (529, "overloaded_error", "Overloaded", None, TransientError),
    (507, "api_error", "outro 5xx", None, TransientError),
    (418, "teapot_error", "bule", None, PermanentError),
])
def test_classifica_os_erros_http(status, error_type, message, code, kind):
    err = anthropic_api.classify_http_error(_status_error(status, error_type, message, code))
    assert type(err) is kind
    assert str(status) in str(err) and error_type in str(err) and message in str(err)


@pytest.mark.parametrize("header, expected", [
    ({"retry-after": "3"}, 3.0), ({"retry-after": "0.5"}, 0.5), ({"retry-after": "abc"}, None),
    ({"retry-after": "-1"}, None), ({"retry-after": "inf"}, None), ({}, None),
])
def test_retry_after_do_429(header, expected):
    err = anthropic_api.classify_http_error(_status_error(429, "rate_limit_error", headers=header))
    assert isinstance(err, RateLimitError) and err.retry_after == expected


def test_x_should_retry_false_vale_so_para_a_instancia():
    err = anthropic_api.classify_http_error(_status_error(503, headers={"x-should-retry": "false"}))
    assert isinstance(err, TransientError) and err.retryable is False
    assert TransientError.retryable is True
    assert anthropic_api.classify_http_error(_status_error(503)).retryable is True


def test_corpo_que_nao_e_json_e_mensagem_longa():
    err = anthropic_api.classify_http_error(HttpStatusError(503, {}, "<html>fora do ar</html>"))
    assert isinstance(err, TransientError) and "fora do ar" in str(err)
    long_message = anthropic_api.classify_http_error(_status_error(400, message="x" * 5000))
    assert len(str(long_message)) < 400


@pytest.mark.parametrize("error_type, message, code, kind", [
    ("overloaded_error", "Overloaded", None, TransientError),
    ("api_error", "interno", None, TransientError),
    ("timeout_error", "demorou", None, TransientError),
    ("rate_limit_error", "devagar", None, RateLimitError),
    ("rate_limit_error", "teto", "enforced_spend_limit_reached", NoCreditError),
    ("billing_error", "sem saldo", None, NoCreditError),
    ("authentication_error", "chave", None, AuthError),
    ("permission_error", "permissão", None, AuthError),
    ("invalid_request_error", "campo inválido", None, PermanentError),
    ("invalid_request_error", "spending limit reached", None, NoCreditError),
    ("invalid_request_error", "Your credit balance is too low to access the Anthropic API", None,
     NoCreditError),
    ("tipo_novo", "desconhecido", None, TransientError),
])
def test_classifica_o_erro_no_meio_do_stream(error_type, message, code, kind):
    error = {"type": error_type, "message": message}
    if code:
        error["details"] = {"error_code": code}
    err = anthropic_api.classify_stream_error({"type": "error", "error": error})
    assert type(err) is kind
    if kind is RateLimitError:
        assert err.retry_after is None
    assert isinstance(anthropic_api.classify_stream_error(None), TransientError)


# ── ponta a ponta pela API ──
ROLES = {"analyst": analyst_answer, "planner": planner_answer, "coder": coder_answer,
         "reviewer": reviewer_answer}


def test_fluxo_criar_conexao_criar_tarefa_executar_pela_api(api, agents, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    roles = []

    def answer_by_role(body):
        system = (body.get("system") or "").lower()
        role = next(name for name in ROLES if f"você é o **{name}**" in system)
        roles.append(role)
        prompt = body["messages"][-1]["content"][0]["text"]
        return answer_response(json.dumps(ROLES[role](prompt), ensure_ascii=False))
    api.on_message = answer_by_role

    client = TestClient(app)              # sem "with": o startup do servidor não roda
    created = client.post("/api/connections",
                          json={"kind": "anthropic_api", "name": "Anthropic", "api_key": KEY})
    assert created.status_code == 201, created.text
    assert SECRET not in created.text
    connection_id = created.json()["id"]

    new_run = client.post("/api/runs", json={
        "title": "Adicionar auth JWT", "description": "Token RS256, expira em 24h.",
        "repo_url": "https://github.com/acme/api", "connection_id": connection_id,
        "model": MODEL,
        "settings": {"checkpoint_enabled": False, "lint_enabled": True, "retry_max": 3}})
    assert new_run.status_code == 200, new_run.text
    run_id = new_run.json()["task_id"]

    launched = []
    monkeypatch.setattr(lifecycle, "_launch", lambda ctx, start_at=None: launched.append(ctx))
    started = client.post(f"/api/runs/{run_id}/start")
    assert started.status_code == 200, started.text
    assert api.gets() and api.posts() == []         # o teste da conexão não gasta tokens
    (ctx,) = launched
    asyncio.run(PipelineEngine().run(ctx))

    assert ctx.run.status == RunStatus.DONE
    assert set(roles) == {"analyst", "planner", "coder", "reviewer"}
    assert agents.calls == []                       # o dublê do CLI não foi usado
    assert all(post["headers"]["x-api-key"] == KEY for post in api.posts())
    assert all(get["headers"]["x-api-key"] == KEY for get in api.gets())

    for step in ctx.run.steps:
        for line in step.logs:
            assert SECRET not in line.msg
    artifacts = [path for path in app_config.RUNS_DIR.rglob("*") if path.is_file()]
    assert artifacts
    for path in artifacts:
        assert SECRET.encode() not in path.read_bytes()
    db_path = Path(app_config.settings.db_path)
    for path in [db_path, *db_path.parent.glob(db_path.name + "-*")]:
        assert SECRET.encode() not in path.read_bytes()
    detail = client.get(f"/api/runs/{run_id}")
    assert detail.status_code == 200 and SECRET not in detail.text
    assert SECRET not in client.get(f"/api/connections/{connection_id}").text
    assert SECRET not in caplog.text
