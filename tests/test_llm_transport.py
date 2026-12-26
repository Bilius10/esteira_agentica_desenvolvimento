"""Transporte HTTP comum dos provedores de API: SSE e NDJSON em pedaços, limpeza da chave,
proxy do sistema, tempo limite só para conectar, fechamento da conexão no cancelamento e
chave com caracteres inválidos (``AuthError`` antes do pedido).

Os testes de integração usam um servidor HTTP local da stdlib (127.0.0.1, porta livre, numa
thread daemon): nada sai da máquina.
"""
import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from app.pipeline.llm import transport
from app.pipeline.llm.errors import AuthError, TransientError
from app.pipeline.llm.transport import (
    HttpStatusError,
    HttpTransport,
    NDJSONParser,
    SSEEvent,
    SSEParser,
)

KEY = "sk-ant-teste-SEGREDO-1234"
SECRET = "SEGREDO"
NEWLINE_KEY = "sk-ant-abc\nSEGREDO-1"
ACCENT_KEY = "sk-ant-SEGREDO-ação"
INVALID_KEYS = [NEWLINE_KEY, "sk-ant abc-SEGREDO", ACCENT_KEY, "sk-ant-\x01-SEGREDO"]
INVALID_IDS = ["quebra", "espaco", "acento", "controle"]


@pytest.fixture(autouse=True)
def _sem_proxy(monkeypatch):
    """Sem proxy do ambiente: o servidor local é acessado direto."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


# ── servidor local ──
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.owner.dispatch(self)

    def do_POST(self):
        self.server.owner.dispatch(self)

    def log_message(self, format, *args):
        pass


class LocalServer:
    """Servidor HTTP local: grava cada pedido e entrega a resposta a ``handler``."""

    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.daemon_threads = True
        self._httpd.owner = self
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def dispatch(self, request):
        length = int(request.headers.get("Content-Length") or 0)
        raw = request.rfile.read(length) if length else b""
        parsed = urlsplit(request.path)
        self.requests.append({
            "method": request.command, "path": parsed.path, "query": parse_qs(parsed.query),
            "headers": {name.lower(): value for name, value in request.headers.items()},
            "body": raw,
        })
        try:
            self.handler(request)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def serve():
    servers = []

    def start(handler):
        server = LocalServer(handler)
        servers.append(server)
        return server
    yield start
    for server in servers:
        server.close()


def start_stream(request, status=200, content_type="text/event-stream"):
    request.send_response(status)
    request.send_header("Content-Type", content_type)
    request.send_header("Transfer-Encoding", "chunked")
    request.send_header("Connection", "close")
    request.end_headers()


def send_chunk(request, data):
    request.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
    request.wfile.flush()


def end_stream(request):
    request.wfile.write(b"0\r\n\r\n")
    request.wfile.flush()


def send_json(request, status, payload, headers=None):
    data = json.dumps(payload).encode()
    request.send_response(status)
    request.send_header("Content-Type", "application/json")
    request.send_header("Content-Length", str(len(data)))
    for name, value in (headers or {}).items():
        request.send_header(name, value)
    request.send_header("Connection", "close")
    request.end_headers()
    request.wfile.write(data)


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _collect(stream):
    return [item async for item in stream]


def feed_all(parser, chunks):
    out = []
    for chunk in chunks:
        out.extend(parser.feed(chunk))
    out.extend(parser.close())
    return out


def byte_by_byte(data):
    return [data[i:i + 1] for i in range(len(data))]


# ── SSE ──
def test_sse_com_linha_partida_entre_pedacos():
    events = feed_all(SSEParser(), [b"event: a\nda", b"ta: x", b"y\n", b"\n"])
    assert events == [SSEEvent("a", "xy")]


def test_sse_com_utf8_partido_byte_a_byte():
    data = "event: texto\ndata: ação 🎉\n\n".encode("utf-8")
    assert feed_all(SSEParser(), byte_by_byte(data)) == [SSEEvent("texto", "ação 🎉")]


def test_sse_ignora_comentarios_e_linhas_vazias_extras():
    data = b": ping\n\n\n\n: outro comentario\ndata: a\n\n\n\n"
    assert feed_all(SSEParser(), [data]) == [SSEEvent("message", "a")]


def test_sse_aceita_crlf_e_cr_sozinho():
    assert feed_all(SSEParser(), [b"data: a\r\n\r\n"]) == [SSEEvent("message", "a")]
    assert feed_all(SSEParser(), [b"data: b\r\r"]) == [SSEEvent("message", "b")]


def test_sse_cr_no_fim_do_pedaco_e_lf_no_proximo_contam_como_uma_quebra():
    events = feed_all(SSEParser(), [b"data: a\r", b"\ndata: b\r", b"\n\r", b"\n"])
    assert events == [SSEEvent("message", "a\nb")]


def test_sse_junta_varias_linhas_data_e_tira_um_espaco_opcional():
    events = feed_all(SSEParser(), [b"data: a\ndata:b\ndata:  c\n\n"])
    assert events == [SSEEvent("message", "a\nb\n c")]


def test_sse_descarta_evento_sem_data_e_campos_desconhecidos():
    data = b"event: ping\n\nid: 1\nretry: 5\nfoo: bar\nsemdoispontos\ndata: z\n\n"
    assert feed_all(SSEParser(), [data]) == [SSEEvent("message", "z")]


def test_sse_descarta_evento_incompleto_no_fim():
    parser = SSEParser()
    assert parser.feed(b"data: completo\n\nevent: x\ndata: meio\n") == [
        SSEEvent("message", "completo")]
    assert parser.close() == []


# ── NDJSON ──
def test_ndjson_com_linhas_partidas():
    parser = NDJSONParser()
    assert parser.feed(b'{"a": 1}\n{"b"') == [{"a": 1}]
    assert parser.feed(b": 2}\n") == [{"b": 2}]
    assert parser.feed(b'{"c": 3}') == []
    assert parser.close() == [{"c": 3}]


def test_ndjson_com_utf8_partido():
    data = '{"t": "ção 🎉"}\n'.encode("utf-8")
    assert feed_all(NDJSONParser(), byte_by_byte(data)) == [{"t": "ção 🎉"}]


def test_ndjson_ignora_linhas_vazias_e_invalidas_e_aceita_crlf():
    data = b'\n   \nnao e json\n{"ok": true}\r\n[1, 2]\r\n{quebrado\n'
    assert feed_all(NDJSONParser(), [data]) == [{"ok": True}, [1, 2]]


# ── utilidades ──
def test_redact_troca_cada_segredo_nao_vazio():
    assert transport.redact(f"chave {KEY} e {KEY}", [KEY, "", None]) == "chave **** e ****"
    assert transport.redact(None, [KEY]) == ""
    assert transport.redact("sem segredo", None) == "sem segredo"


def _escaped_forms(key):
    return [key, repr(key)[1:-1], repr(key.encode())[2:-1], json.dumps(key)[1:-1],
            json.dumps(key, ensure_ascii=False)[1:-1]]


def test_redact_troca_as_formas_escapadas():
    for key in (NEWLINE_KEY, ACCENT_KEY):
        for form in _escaped_forms(key):
            cleaned = transport.redact(f"erro: {form}", [key])
            assert SECRET not in cleaned, form
            assert "****" in cleaned
        header = transport.redact(f"Illegal header value {key.encode()!r}", [key])
        assert SECRET not in header and "****" in header


def test_is_valid_secret():
    assert transport.is_valid_secret(KEY) is True
    for bad in ("", "a b", "a\nb", "a\tb", "a\x01b", "a\x7fb", "ação", "chave\U0001F389", None, 5):
        assert transport.is_valid_secret(bad) is False, repr(bad)


def test_cliente_respeita_o_proxy_do_sistema_e_so_tem_tempo_para_conectar():
    assert transport._client_kwargs(transport.stream_timeout())["trust_env"] is True
    timeout = transport.stream_timeout()
    assert timeout.read is None and timeout.write is None
    assert timeout.connect == transport.CONNECT_TIMEOUT_S
    short = transport.short_timeout()
    assert short.read == transport.SHORT_TIMEOUT_S
    assert short.connect == transport.CONNECT_TIMEOUT_S


def test_repr_do_transporte_nao_mostra_a_chave():
    client = HttpTransport("http://127.0.0.1:1", {"x-api-key": KEY}, [KEY])
    assert SECRET not in repr(client)
    assert client.redact(f"x {KEY}") == "x ****"


def test_http_status_error_traz_so_o_status_no_texto():
    err = HttpStatusError(503, {"Retry-After": "2"}, "corpo")
    assert str(err) == "HTTP 503" and err.headers == {"retry-after": "2"}
    assert err.body == "corpo"


# ── integração com o servidor local ──
def test_stream_sse_le_os_eventos_enviados_em_pedacos(serve):
    def handler(request):
        start_stream(request)
        for piece in (b'event: a\ndata: {"x"', b": 1}\n", b"\n: comentario\n\nevent: b\ndata: \xc3",
                      b"\xa7\n\n"):
            send_chunk(request, piece)
            time.sleep(0.01)
        end_stream(request)
    server = serve(handler)
    client = HttpTransport(server.url, {"x-api-key": KEY}, [KEY])
    events = asyncio.run(_collect(client.stream_sse("/v1/stream", {"pergunta": "oi"})))
    assert events == [SSEEvent("a", '{"x": 1}'), SSEEvent("b", "ç")]
    (request,) = server.requests
    assert request["method"] == "POST" and request["path"] == "/v1/stream"
    assert request["headers"]["x-api-key"] == KEY
    assert json.loads(request["body"]) == {"pergunta": "oi"}


def test_stream_ndjson_le_os_valores_enviados_em_pedacos(serve):
    def handler(request):
        start_stream(request, content_type="application/x-ndjson")
        for piece in (b'{"a": 1}\n{"b', b'": 2}\n', b'{"c": 3}'):
            send_chunk(request, piece)
        end_stream(request)
    server = serve(handler)
    client = HttpTransport(server.url, {}, [])
    values = asyncio.run(_collect(client.stream_ndjson("/api/chat", {})))
    assert values == [{"a": 1}, {"b": 2}, {"c": 3}]


def test_status_de_erro_lanca_http_status_error_sem_a_chave(serve):
    def handler(request):
        send_json(request, 500, {"error": {"message": f"a chave {KEY} foi recusada"}},
                  headers={"X-Request-Id": "req-1"})
    server = serve(handler)
    client = HttpTransport(server.url, {"x-api-key": KEY}, [KEY])
    with pytest.raises(HttpStatusError) as err:
        asyncio.run(_collect(client.stream_sse("/v1/messages", {})))
    assert err.value.status == 500
    assert err.value.headers["x-request-id"] == "req-1"
    assert KEY not in err.value.body and SECRET not in err.value.body
    assert "****" in err.value.body
    assert str(err.value) == "HTTP 500"
    with pytest.raises(HttpStatusError) as err_get:
        asyncio.run(client.get_json("/v1/models"))
    assert err_get.value.status == 500 and SECRET not in err_get.value.body


def test_porta_fechada_vira_falha_passageira_sem_a_chave():
    client = HttpTransport(f"http://127.0.0.1:{_free_port()}", {"x-api-key": KEY}, [KEY])
    with pytest.raises(TransientError) as err:
        asyncio.run(_collect(client.stream_sse(f"/v1/{KEY}", {})))
    assert "falha de rede" in str(err.value)
    assert SECRET not in str(err.value)
    assert err.value.retryable is True
    assert err.value.__cause__ is None and err.value.__suppress_context__ is True
    with pytest.raises(TransientError) as err_get:
        asyncio.run(client.get_json("/v1/models"))
    assert SECRET not in str(err_get.value)


# ── chave com caracteres inválidos ──
def _ok_handler(request):
    send_json(request, 200, {"ok": True})


def _each_call(client):
    """As três operações do transporte, cada uma como uma fábrica de corrotina."""
    return [
        lambda: client.get_json("/v1/models"),
        lambda: _collect(client.stream_sse("/v1/messages", {})),
        lambda: _collect(client.stream_ndjson("/api/chat", {})),
    ]


@pytest.mark.parametrize("key", INVALID_KEYS, ids=INVALID_IDS)
def test_chave_invalida_vira_auth_error_antes_do_pedido(serve, key):
    server = serve(_ok_handler)
    client = HttpTransport(server.url, {"x-api-key": key}, [key])
    for call in _each_call(client):
        with pytest.raises(AuthError) as err:
            asyncio.run(call())
        assert not isinstance(err.value, TransientError)
        assert err.value.retryable is False
        assert str(err.value) == transport.INVALID_KEY_MESSAGE
        assert SECRET not in str(err.value)
    assert server.requests == []


@pytest.mark.parametrize("key", [NEWLINE_KEY, ACCENT_KEY], ids=["quebra", "acento"])
def test_cabecalho_ilegal_do_httpx_vira_auth_error_sem_a_chave(serve, monkeypatch, key):
    # Sem a checagem antecipada: vale a defesa no caminho do httpx (LocalProtocolError do
    # cabeçalho com quebra de linha e UnicodeEncodeError do cabeçalho com acento).
    monkeypatch.setattr(HttpTransport, "_check_secrets", lambda self: None)
    server = serve(_ok_handler)
    client = HttpTransport(server.url, {"x-api-key": key}, [key])
    for call in _each_call(client):
        with pytest.raises(AuthError) as err:
            asyncio.run(call())
        assert not isinstance(err.value, TransientError)
        assert err.value.retryable is False
        assert str(err.value) == transport.INVALID_KEY_MESSAGE
        assert SECRET not in str(err.value)


def test_stream_sem_tempo_limite_de_leitura(serve, monkeypatch):
    monkeypatch.setattr(transport, "CONNECT_TIMEOUT_S", 0.5)

    def handler(request):
        time.sleep(1.5)
        start_stream(request)
        send_chunk(request, b"data: depois da espera\n\n")
        end_stream(request)
    server = serve(handler)
    client = HttpTransport(server.url, {}, [])
    events = asyncio.run(_collect(client.stream_sse("/v1/messages", {})))
    assert events == [SSEEvent("message", "depois da espera")]


def _endless(serve):
    """Servidor que manda o primeiro evento, espera ``release`` e escreve até a conexão cair."""
    release = threading.Event()
    closed = threading.Event()

    def handler(request):
        start_stream(request)
        send_chunk(request, b"data: primeiro\n\n")
        release.wait(5)
        deadline = time.monotonic() + 5
        try:
            while time.monotonic() < deadline:
                send_chunk(request, b": mantendo a conexao\n\n")
                time.sleep(0.01)
        except (BrokenPipeError, ConnectionResetError, OSError):
            closed.set()
    return serve(handler), release, closed


def test_aclose_do_gerador_fecha_a_conexao(serve):
    server, release, closed = _endless(serve)
    client = HttpTransport(server.url, {}, [])

    async def scenario():
        stream = client.stream_sse("/v1/messages", {})
        first = await stream.__anext__()
        await stream.aclose()
        release.set()
        was_closed = await asyncio.to_thread(closed.wait, 5)
        return first, was_closed
    first, was_closed = asyncio.run(scenario())
    assert first == SSEEvent("message", "primeiro")
    assert was_closed is True


def test_cancelamento_fecha_a_conexao(serve):
    server, release, closed = _endless(serve)
    client = HttpTransport(server.url, {}, [])

    async def scenario():
        received = asyncio.Event()

        async def consume():
            async for _event in client.stream_sse("/v1/messages", {}):
                received.set()
        task = asyncio.create_task(consume())
        await asyncio.wait_for(received.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        return await asyncio.to_thread(closed.wait, 5)
    assert asyncio.run(scenario()) is True


def test_get_json_devolve_o_json_e_repassa_os_params(serve):
    def handler(request):
        send_json(request, 200, {"data": [{"id": "m"}], "has_more": False})
    server = serve(handler)
    client = HttpTransport(server.url, {"x-api-key": KEY}, [KEY])
    result = asyncio.run(client.get_json("/v1/models", params={"limit": 1000, "after_id": "m0"}))
    assert result == {"data": [{"id": "m"}], "has_more": False}
    (request,) = server.requests
    assert request["method"] == "GET" and request["path"] == "/v1/models"
    assert request["query"] == {"limit": ["1000"], "after_id": ["m0"]}
    assert request["headers"]["x-api-key"] == KEY
