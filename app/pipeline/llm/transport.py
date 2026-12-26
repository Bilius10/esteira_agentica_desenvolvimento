"""Transporte HTTP assíncrono comum dos provedores de API, sobre ``httpx``.

* ``HttpTransport``: ``get_json`` (consulta curta, com ``short_timeout``) e os geradores
  assíncronos ``stream_sse``/``stream_ndjson`` (POST em stream, com ``stream_timeout``).
  Cada chamada abre o seu próprio ``httpx.AsyncClient`` e, no fim normal, no erro, no
  ``aclose()`` ou no cancelamento, fecha a resposta e o client antes de propagar;
* tempo limite: só para conectar (``CONNECT_TIMEOUT_S``). No stream não há tempo limite de
  leitura nem de escrita, porque o modelo pode pensar por muito tempo antes do primeiro byte.
  Também não há nenhum atraso artificial;
* proxy: ``trust_env=True`` respeita ``HTTP_PROXY``/``HTTPS_PROXY``/``NO_PROXY``;
* leitura em pedaços: ``SSEParser`` e ``NDJSONParser`` aceitam linhas e caracteres UTF-8
  partidos entre pedaços, os comentários do SSE e as quebras LF, CRLF e CR;
* erros: status fora de 2xx vira ``HttpStatusError`` (com o corpo já limpo por ``redact``) e
  falha de rede vira ``TransientError``, sem a exceção original, que poderia trazer a chave.

Nada aqui registra em log corpo, cabeçalho ou chave.
"""
from __future__ import annotations

import codecs
import contextlib
import json
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Iterable, Optional

import httpx

from app.pipeline.llm.errors import TransientError

# ── Tempos em segundos (lidos a cada chamada; os testes trocam com monkeypatch) ──
# Tempo máximo para conectar (e para pegar uma conexão do pool).
CONNECT_TIMEOUT_S = 10.0
# Tempo total das consultas curtas (lista de modelos, teste da conexão).
SHORT_TIMEOUT_S = 20.0

_MASK = "****"
_NEWLINE = re.compile(r"\r\n|\r|\n")


def redact(text: Any, secrets: Optional[Iterable[Optional[str]]]) -> str:
    """``text`` com cada segredo não vazio de ``secrets`` trocado por ``****``."""
    result = "" if text is None else str(text)
    for secret in secrets or ():
        if secret:
            result = result.replace(secret, _MASK)
    return result


def _client_kwargs(timeout: httpx.Timeout) -> dict[str, Any]:
    """Argumentos comuns do ``httpx.AsyncClient``: o tempo limite e o proxy do sistema."""
    return {"timeout": timeout, "trust_env": True}


def stream_timeout() -> httpx.Timeout:
    """Tempo limite do stream: só para conectar; sem limite de leitura nem de escrita."""
    return httpx.Timeout(connect=CONNECT_TIMEOUT_S, read=None, write=None,
                         pool=CONNECT_TIMEOUT_S)


def short_timeout() -> httpx.Timeout:
    """Tempo limite das consultas curtas."""
    return httpx.Timeout(SHORT_TIMEOUT_S, connect=CONNECT_TIMEOUT_S)


# ──────────────────────────── leitura em pedaços ────────────────────────────
class _LineSplitter:
    """Recebe bytes em pedaços e devolve as linhas completas, já decodificadas em UTF-8.

    Aceita LF, CRLF e CR sozinho. Um CR no fim de um pedaço seguido de LF no começo do
    próximo conta como uma quebra só. Um caractere UTF-8 partido entre pedaços espera o resto
    no decodificador incremental; bytes inválidos viram ``�``. ``flush`` devolve o resto.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._parts: list[str] = []
        self._pending_cr = False

    def feed(self, chunk: bytes) -> list[str]:
        """Linhas completas depois de acrescentar ``chunk``."""
        return self._split(self._decoder.decode(bytes(chunk or b"")))

    def flush(self) -> list[str]:
        """Fim do stream: as linhas que faltavam, inclusive a última sem quebra."""
        lines = self._split(self._decoder.decode(b"", final=True))
        self._pending_cr = False
        if self._parts:
            lines.append("".join(self._parts))
            self._parts = []
        return lines

    def _split(self, text: str) -> list[str]:
        if not text:
            return []
        if self._pending_cr:
            self._pending_cr = False
            if text.startswith("\n"):
                text = text[1:]
        lines: list[str] = []
        start = 0
        for match in _NEWLINE.finditer(text):
            self._parts.append(text[start:match.start()])
            lines.append("".join(self._parts))
            self._parts = []
            start = match.end()
            if match.group() == "\r" and start == len(text):
                self._pending_cr = True
        if start < len(text):
            self._parts.append(text[start:])
        return lines


@dataclass(frozen=True)
class SSEEvent:
    """Um evento SSE: o nome (``message`` quando o servidor não informa) e os dados."""

    event: str
    data: str


class SSEParser:
    """Interpreta Server-Sent Events recebidos em pedaços.

    * linhas que começam com ``:`` são comentários e são ignoradas;
    * ``event:`` e ``data:`` perdem um espaço opcional depois do ``:``; várias linhas
      ``data`` se juntam com ``\\n``; ``id``, ``retry`` e campos desconhecidos são ignorados;
    * a linha vazia despacha o evento; um evento sem ``data`` é descartado;
    * um evento incompleto no fim do stream (sem a linha vazia) é descartado.
    """

    def __init__(self) -> None:
        self._lines = _LineSplitter()
        self._event = ""
        self._data: list[str] = []

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        """Eventos completos depois de acrescentar ``chunk``."""
        return self._process(self._lines.feed(chunk))

    def close(self) -> list[SSEEvent]:
        """Fim do stream: despacha o que estiver completo e descarta o evento incompleto."""
        events = self._process(self._lines.flush())
        self._reset()
        return events

    def _reset(self) -> None:
        self._event = ""
        self._data = []

    def _process(self, lines: list[str]) -> list[SSEEvent]:
        events: list[SSEEvent] = []
        for line in lines:
            if not line:
                if self._data:
                    events.append(SSEEvent(self._event or "message", "\n".join(self._data)))
                self._reset()
                continue
            if line.startswith(":"):
                continue
            name, separator, value = line.partition(":")
            if separator and value.startswith(" "):
                value = value[1:]
            if name == "event":
                self._event = value
            elif name == "data":
                self._data.append(value)
        return events


class NDJSONParser:
    """Interpreta JSON por linha (NDJSON) recebido em pedaços.

    Cada linha não vazia vira um ``json.loads``; linhas vazias ou inválidas são ignoradas,
    sem lançar.
    """

    def __init__(self) -> None:
        self._lines = _LineSplitter()

    def feed(self, chunk: bytes) -> list[Any]:
        """Valores completos depois de acrescentar ``chunk``."""
        return self._parse(self._lines.feed(chunk))

    def close(self) -> list[Any]:
        """Fim do stream: interpreta a última linha, mesmo sem quebra."""
        return self._parse(self._lines.flush())

    @staticmethod
    def _parse(lines: list[str]) -> list[Any]:
        values: list[Any] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                values.append(json.loads(line))
            except (ValueError, RecursionError):
                continue
        return values


# ──────────────────────────── erros ────────────────────────────
class HttpStatusError(Exception):
    """Resposta com status fora de 2xx.

    ``headers`` tem as chaves em minúsculas e ``body`` já chega limpo por ``redact``. O texto
    da exceção traz só o status.
    """

    def __init__(self, status: int, headers: Optional[dict] = None, body: str = "") -> None:
        super().__init__(f"HTTP {status}")
        self.status = int(status)
        self.headers = {str(name).lower(): str(value) for name, value in (headers or {}).items()}
        self.body = body or ""


# ──────────────────────────── transporte ────────────────────────────
class HttpTransport:
    """Cliente HTTP de um provedor: endereço base, cabeçalhos fixos e os segredos a limpar.

    O repr não mostra os cabeçalhos (que levam a chave).
    """

    def __init__(self, base_url: str, headers: Optional[dict[str, str]] = None,
                 secrets: Optional[Iterable[Optional[str]]] = None) -> None:
        self.base_url = base_url
        self._headers = dict(headers or {})
        self._secrets = tuple(secret for secret in (secrets or ()) if secret)

    def __repr__(self) -> str:
        return f"HttpTransport({self.base_url!r})"

    def redact(self, text: Any) -> str:
        """``text`` sem os segredos deste transporte."""
        return redact(text, self._secrets)

    def _client(self, timeout: httpx.Timeout) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, headers=self._headers,
                                 **_client_kwargs(timeout))

    def _network_error(self, exc: BaseException) -> TransientError:
        detail = self.redact(str(exc) or type(exc).__name__)
        return TransientError(f"falha de rede ao falar com o provedor: {detail}")

    async def _check_status(self, response: httpx.Response) -> None:
        """Status fora de 2xx: lê o corpo, limpa os segredos e lança ``HttpStatusError``."""
        if 200 <= response.status_code < 300:
            return
        raw = await response.aread()
        body = self.redact(raw.decode("utf-8", errors="replace"))
        headers = {name: self.redact(value) for name, value in response.headers.items()}
        raise HttpStatusError(response.status_code, headers, body)

    async def get_json(self, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        """GET curto (``short_timeout``) que devolve o JSON da resposta."""
        client = self._client(short_timeout())
        try:
            try:
                response = await client.get(path, params=params)
                await self._check_status(response)
            except httpx.HTTPError as exc:
                raise self._network_error(exc) from None
            try:
                return response.json()
            except ValueError:
                raise TransientError("a resposta do provedor não é um JSON válido") from None
        finally:
            await client.aclose()

    async def _stream_bytes(self, path: str, json_body: Any) -> AsyncIterator[bytes]:
        """POST em stream: devolve os bytes como chegam e sempre fecha resposta e client."""
        client = self._client(stream_timeout())
        try:
            try:
                async with client.stream("POST", path, json=json_body) as response:
                    await self._check_status(response)
                    async for chunk in response.aiter_bytes():
                        if chunk:
                            yield chunk
            except httpx.HTTPError as exc:
                raise self._network_error(exc) from None
        finally:
            await client.aclose()

    async def stream_sse(self, path: str, json_body: Any) -> AsyncIterator[SSEEvent]:
        """POST que devolve os eventos SSE da resposta, conforme chegam."""
        parser = SSEParser()
        async with contextlib.aclosing(self._stream_bytes(path, json_body)) as chunks:
            async for chunk in chunks:
                for event in parser.feed(chunk):
                    yield event
        for event in parser.close():
            yield event

    async def stream_ndjson(self, path: str, json_body: Any) -> AsyncIterator[Any]:
        """POST que devolve os valores NDJSON da resposta, conforme chegam."""
        parser = NDJSONParser()
        async with contextlib.aclosing(self._stream_bytes(path, json_body)) as chunks:
            async for chunk in chunks:
                for value in parser.feed(chunk):
                    yield value
        for value in parser.close():
            yield value
