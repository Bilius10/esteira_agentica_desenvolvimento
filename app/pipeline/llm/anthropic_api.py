"""Provedor ``anthropic_api``: a API Messages da Anthropic, sem SDK, sobre o transporte comum.

* ``AnthropicClient`` (``ModelClient``): traduz instruções, histórico e ferramentas para
  ``system``/``messages``/``tools``, com ``stream: true`` e ``cache_control`` ephemeral no
  nível superior, e os eventos SSE para ``TextDelta``/``ToolCall``/``StreamEnd``. O ``raw`` de
  cada resposta volta à API sem alteração (raciocínio com assinatura e ``redacted_thinking``
  inclusive), menos os blocos de texto vazios, que a API recusa. Com ``allow_tools=False``
  vai ``tool_choice: none``, com a lista de ferramentas igual;
* ``AnthropicApiProvider`` (``Provider``): roda o loop do harness (``LoopProvider``) com a
  chave da conexão da tarefa (``request.connection``), testa a conexão e lista os modelos por
  ``GET /v1/models`` (sem gastar tokens) e tira de lá ``max_tokens``, a janela de contexto e
  os níveis de esforço aceitos. Uma chave com caractere inválido vira ``AuthError`` no começo
  de ``run``, ``test_connection`` e ``list_models``, sem nenhum pedido;
* avisos (esforço reduzido ou não enviado, capacidades não lidas, arquivo não aceito) vão ao
  log do servidor e, por ``request.on_warning``, ao log da etapa, uma vez por execução;
* ``classify_http_error``/``classify_stream_error``: traduzem as falhas da API para os tipos
  de ``errors.py``, com limite temporário (``RateLimitError``) e falta de saldo
  (``NoCreditError``) sempre separados.

A chave nunca vai para log nem para mensagem de erro: o transporte limpa os corpos.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import json
import logging
import math
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Optional, Sequence

from app.pipeline.llm import transport as transport_mod
from app.pipeline.llm.base import (
    ActivityCallback,
    AgentRequest,
    AgentResult,
    AssistantMessage,
    ConnectionConfig,
    ConnectionTestResult,
    Message,
    ModelClient,
    ModelEvent,
    ModelInfo,
    Provider,
    StopReason,
    StreamEnd,
    TextDelta,
    ToolCall,
    ToolOutput,
    ToolResultsMessage,
    Usage,
    UserMessage,
)
from app.pipeline.llm.errors import (
    AuthError,
    NoCreditError,
    PermanentError,
    ProviderError,
    RateLimitError,
    TransientError,
)
from app.pipeline.llm.loop import LoopProvider
from app.pipeline.llm.transport import HttpStatusError, HttpTransport

# ── Constantes do módulo (os testes trocam com monkeypatch) ──
# Endereço da API. Lido a cada chamada, nunca copiado na importação.
API_BASE_URL = "https://api.anthropic.com"
API_VERSION = "2026-10-21"
# Tamanho máximo da resposta quando o modelo não informa ``max_tokens``: alto e seguro.
DEFAULT_MAX_TOKENS = 32_000
# Modelos por página de ``GET /v1/models``.
MODELS_PAGE_LIMIT = 1000
# Níveis de esforço, do menor ao maior.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")

logger = logging.getLogger("esteira")

MESSAGES_PATH = "/v1/messages"
MODELS_PATH = "/v1/models"

# Marcadores (minúsculos) de uma mensagem que fala do limite de gasto definido pelo usuário.
_SPEND_LIMIT_MARKERS = ("spend limit", "spending limit", "usage limit")
# Marcadores (minúsculos) da mensagem documentada de falta de saldo.
_NO_CREDIT_MARKERS = ("credit balance is too low",)
_SPEND_LIMIT_CODE = "enforced_spend_limit_reached"
_MESSAGE_MAX = 300
_UNSUPPORTED_FILE_NOTE = "[arquivo não enviado: o modelo não aceita este tipo de arquivo]"
_NO_KEY = "a conexão da tarefa não tem chave de API: cadastre a chave na conexão"
_NO_KEY_CONNECTION = "a conexão não tem chave de API: cadastre a chave na conexão"
_NO_KEY_TEST = "Informe a chave de API da conexão."
_STREAM_CUT = "o stream do provedor terminou antes do fim da resposta"

_TRANSIENT_STREAM_TYPES = ("overloaded_error", "api_error", "timeout_error")
_AUTH_STREAM_TYPES = ("authentication_error", "permission_error")

_USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                 "cache_creation_input_tokens")

_STOP_REASONS = {
    "end_turn": StopReason.END,
    "stop_sequence": StopReason.END,
    "tool_use": StopReason.TOOL_USE,
    "max_tokens": StopReason.MAX_TOKENS,
    "refusal": StopReason.REFUSAL,
    "model_context_window_exceeded": StopReason.CONTEXT_FULL,
}

WarningCallback = Callable[[str], None]


# ──────────────────────────── utilidades ────────────────────────────
def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _positive_int(value: Any) -> Optional[int]:
    number = _int(value)
    return number if number is not None and number > 0 else None


def _json_object(data: Any) -> Optional[dict]:
    """``data`` decodificado quando é um objeto JSON; ``None`` nos outros casos."""
    if not isinstance(data, str) or not data:
        return None
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _short(text: str) -> str:
    """Texto numa linha só, cortado em cerca de ``_MESSAGE_MAX`` caracteres."""
    flat = " ".join(str(text or "").split())
    if len(flat) > _MESSAGE_MAX:
        return flat[:_MESSAGE_MAX] + "…"
    return flat


def _headers(api_key: str) -> dict[str, str]:
    """Cabeçalhos fixos da API."""
    return {"x-api-key": api_key, "anthropic-version": API_VERSION,
            "content-type": "application/json"}


def _transport(api_key: str) -> HttpTransport:
    """Transporte da API com a chave, que é limpa de toda mensagem de erro."""
    return HttpTransport(API_BASE_URL, _headers(api_key), secrets=[api_key])


def _check_key(api_key: str) -> None:
    """``AuthError`` com a mensagem fixa do transporte quando a chave tem caractere inválido.

    Uma chave antiga ou editada à mão no arquivo não passa pelo cadastro: a checagem aqui faz
    ela sair tipada, não repetível e sem nenhum pedido HTTP. A mensagem nunca leva a chave.
    """
    if not transport_mod.is_valid_secret(api_key):
        raise AuthError(transport_mod.INVALID_KEY_MESSAGE)


def _notify(callback: Optional[WarningCallback], message: str) -> None:
    """Repassa o aviso ao callback da etapa; um erro no callback nunca derruba o agente."""
    if callback is None:
        return
    try:
        callback(message)
    except Exception as exc:
        logger.warning("falha no aviso da etapa: %s", type(exc).__name__)


# ──────────────────────────── modelos ────────────────────────────
@dataclass(frozen=True)
class ModelCapabilities:
    """O que ``GET /v1/models`` informa de um modelo.

    Limites ``None`` quando a API não informa (ou informa algo que não é inteiro > 0).
    ``effort_levels`` tem só os níveis com ``supported`` verdadeiro. ``image_input`` e
    ``pdf_input`` ficam ``None`` quando a API não informa, e então contam como aceitos.
    """

    id: str
    max_input_tokens: Optional[int] = None
    max_tokens: Optional[int] = None
    effort_supported: bool = False
    effort_levels: frozenset = field(default_factory=frozenset)
    image_input: Optional[bool] = None
    pdf_input: Optional[bool] = None
    deprecated: bool = False


def _supported(entry: Any) -> Optional[bool]:
    value = _dict(entry).get("supported")
    return value if isinstance(value, bool) else None


def parse_model(entry: Any) -> Optional[ModelCapabilities]:
    """Capacidades de um item de ``data[]``; ``None`` quando o item não tem ``id``.

    Aceita ``capabilities`` e limites nulos ou ausentes. Esforço nulo ou ausente conta como
    não aceito.
    """
    item = _dict(entry)
    model_id = item.get("id")
    if not isinstance(model_id, str) or not model_id:
        return None
    capabilities = _dict(item.get("capabilities"))
    effort = _dict(capabilities.get("effort"))
    levels = frozenset(level for level in EFFORT_LEVELS
                       if _dict(effort.get(level)).get("supported") is True)
    return ModelCapabilities(
        id=model_id,
        max_input_tokens=_positive_int(item.get("max_input_tokens")),
        max_tokens=_positive_int(item.get("max_tokens")),
        effort_supported=effort.get("supported") is True,
        effort_levels=levels,
        image_input=_supported(capabilities.get("image_input")),
        pdf_input=_supported(capabilities.get("pdf_input")),
        deprecated=item.get("lifecycle") == "deprecated",
    )


async def fetch_models(transport: HttpTransport) -> list[ModelCapabilities]:
    """Todos os modelos da conta, na ordem da API, seguindo a paginação.

    Pede ``limit=MODELS_PAGE_LIMIT`` e, enquanto ``has_more`` vier verdadeiro, a página
    seguinte com ``after_id=last_id``. Para se faltar ``last_id`` ou se ele repetir (sem laço
    infinito). ``HttpStatusError`` e ``TransientError`` sobem como estão.
    """
    models: list[ModelCapabilities] = []
    params: dict[str, Any] = {"limit": MODELS_PAGE_LIMIT}
    seen: set[str] = set()
    while True:
        page = _dict(await transport.get_json(MODELS_PATH, params=params))
        data = page.get("data")
        for entry in data if isinstance(data, list) else []:
            parsed = parse_model(entry)
            if parsed is not None:
                models.append(parsed)
        if page.get("has_more") is not True:
            break
        last_id = page.get("last_id")
        if not isinstance(last_id, str) or not last_id or last_id in seen:
            break
        seen.add(last_id)
        params = {"limit": MODELS_PAGE_LIMIT, "after_id": last_id}
    return models


# ──────────────────────────── classificação de erros ────────────────────────────
def _error_parts(payload: Any) -> tuple[str, str, str]:
    """(``error.type``, ``error.message``, ``error.details.error_code``) do corpo de erro."""
    error = _dict(_dict(payload).get("error"))
    details = _dict(error.get("details"))
    return _text(error.get("type")), _text(error.get("message")), _text(details.get("error_code"))


def _mentions_spend_limit(message: str) -> bool:
    low = (message or "").lower()
    return any(marker in low for marker in _SPEND_LIMIT_MARKERS)


def _mentions_no_credit(message: str) -> bool:
    """A mensagem é a de falta de saldo (``Your credit balance is too low...``)?"""
    low = (message or "").lower()
    return any(marker in low for marker in _NO_CREDIT_MARKERS)


def _retry_after(headers: dict[str, str]) -> Optional[float]:
    """Cabeçalho ``retry-after`` em segundos (float >= 0), ou ``None`` se ausente ou inválido."""
    raw = (headers or {}).get("retry-after")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def _describe(prefix: str, error_type: str, message: str) -> str:
    text = prefix
    if error_type:
        text += f" ({error_type})"
    if message:
        text += f": {_short(message)}"
    return text


def classify_http_error(err: HttpStatusError) -> ProviderError:
    """Traduz uma resposta HTTP de erro da API para o tipo de ``errors.py``.

    * 401/403: ``AuthError``; 402: ``NoCreditError``;
    * 400 que cita o limite de gasto ou a falta de saldo (``Your credit balance is too
      low...``): ``NoCreditError``; os demais 400/404/413/422: ``PermanentError``;
    * 429 com ``error_code`` ``enforced_spend_limit_reached``: ``NoCreditError``; os demais
      429: ``RateLimitError`` com o ``retry-after`` (ou ``None``);
    * 5xx (500, 502, 503, 504, 529 e os demais): ``TransientError``;
    * os outros status: ``PermanentError``.

    Com ``x-should-retry: false``, a instância fica com ``retryable = False``. O corpo pode
    não ser JSON (vira a mensagem, cortada) e já chega limpo pelo transporte.
    """
    status = err.status
    body = err.body or ""
    try:
        payload = json.loads(body) if body else None
    except (ValueError, RecursionError):
        payload = None
    error_type, message, code = _error_parts(payload)
    if not error_type and not message and not isinstance(payload, dict):
        message = body
    text = _describe(f"a API da Anthropic respondeu HTTP {status}", error_type, message)
    error: ProviderError
    if status in (401, 403):
        error = AuthError(text)
    elif status == 402:
        error = NoCreditError(text)
    elif status == 400:
        no_credit = _mentions_spend_limit(message) or _mentions_no_credit(message)
        error = NoCreditError(text) if no_credit else PermanentError(text)
    elif status in (404, 413, 422):
        error = PermanentError(text)
    elif status == 429:
        if code == _SPEND_LIMIT_CODE:
            error = NoCreditError(text)
        else:
            error = RateLimitError(text, retry_after=_retry_after(err.headers))
    elif 500 <= status <= 599:
        error = TransientError(text)
    else:
        error = PermanentError(text)
    if (err.headers or {}).get("x-should-retry", "").strip().lower() == "false":
        error.retryable = False
    return error


def classify_stream_error(payload: Any) -> ProviderError:
    """Traduz o ``event: error`` recebido no meio do stream (com HTTP 200).

    overloaded_error/api_error/timeout_error: ``TransientError``; rate_limit_error:
    ``RateLimitError`` sem espera, ou ``NoCreditError`` com ``enforced_spend_limit_reached``;
    billing_error: ``NoCreditError``; authentication_error/permission_error: ``AuthError``;
    invalid_request_error: ``PermanentError``, ou ``NoCreditError`` quando cita o limite de
    gasto ou a falta de saldo (``Your credit balance is too low...``); tipo desconhecido:
    ``TransientError``.
    """
    error_type, message, code = _error_parts(payload)
    text = _describe("a API da Anthropic falhou no meio da resposta", error_type, message)
    if error_type in _TRANSIENT_STREAM_TYPES:
        return TransientError(text)
    if error_type == "rate_limit_error":
        if code == _SPEND_LIMIT_CODE:
            return NoCreditError(text)
        return RateLimitError(text, retry_after=None)
    if error_type == "billing_error":
        return NoCreditError(text)
    if error_type in _AUTH_STREAM_TYPES:
        return AuthError(text)
    if error_type == "invalid_request_error":
        no_credit = _mentions_spend_limit(message) or _mentions_no_credit(message)
        return NoCreditError(text) if no_credit else PermanentError(text)
    return TransientError(text)


# ──────────────────────────── stream ────────────────────────────
def _index(payload: dict) -> Optional[int]:
    return _int(payload.get("index"))


def _is_empty_text(block: Any) -> bool:
    """Bloco ``text`` com texto vazio ou ausente (a API recusa reenviar esse bloco)."""
    return isinstance(block, dict) and block.get("type") == "text" and not _text(block.get("text"))


class _StreamState:
    """Estado de uma resposta em stream: blocos por índice, JSON das ferramentas, usage e
    motivo de parada."""

    def __init__(self) -> None:
        self.blocks: dict[int, dict] = {}
        self.json_parts: dict[int, list[str]] = {}
        self.tool_arguments: dict[int, Any] = {}
        self.usage_fields = {name: 0 for name in _USAGE_FIELDS}
        self.stop_reason: Optional[str] = None
        self.finished = False

    @property
    def usage(self) -> Usage:
        fields = self.usage_fields
        return Usage(input_tokens=fields["input_tokens"],
                     output_tokens=fields["output_tokens"],
                     cache_read_tokens=fields["cache_read_input_tokens"],
                     cache_write_tokens=fields["cache_creation_input_tokens"])

    def _update_usage(self, usage: Any) -> None:
        """Substitui os campos que vierem (o usage da API é cumulativo: não soma)."""
        values = _dict(usage)
        for name in _USAGE_FIELDS:
            number = _int(values.get(name))
            if number is not None and number >= 0:
                self.usage_fields[name] = number

    def handle(self, kind: str, payload: dict) -> list[ModelEvent]:
        """Aplica um evento e devolve os eventos neutros que ele produz agora."""
        handlers = {
            "message_start": self._on_message_start,
            "content_block_start": self._on_block_start,
            "content_block_delta": self._on_block_delta,
            "content_block_stop": self._on_block_stop,
            "message_delta": self._on_message_delta,
            "message_stop": self._on_message_stop,
        }
        handler = handlers.get(kind)
        return handler(payload) if handler is not None else []

    def _on_message_start(self, payload: dict) -> list[ModelEvent]:
        self._update_usage(_dict(payload.get("message")).get("usage"))
        return []

    def _on_block_start(self, payload: dict) -> list[ModelEvent]:
        index = _index(payload)
        block = payload.get("content_block")
        if index is None or not isinstance(block, dict):
            return []
        block = copy.deepcopy(block)
        self.blocks[index] = block
        if block.get("type") == "tool_use":
            self.json_parts[index] = []
        initial = block.get("text")
        if block.get("type") == "text" and isinstance(initial, str) and initial:
            return [TextDelta(initial)]
        return []

    def _on_block_delta(self, payload: dict) -> list[ModelEvent]:
        index = _index(payload)
        block = self.blocks.get(index) if index is not None else None
        if block is None:
            return []
        delta = _dict(payload.get("delta"))
        delta_type = delta.get("type")
        if delta_type == "text_delta":
            text = delta.get("text")
            if isinstance(text, str):
                block["text"] = _text(block.get("text")) + text
                if text:
                    return [TextDelta(text)]
        elif delta_type == "input_json_delta":
            part = delta.get("partial_json")
            if isinstance(part, str):
                self.json_parts.setdefault(index, []).append(part)
        elif delta_type == "thinking_delta":
            thinking = delta.get("thinking")
            if isinstance(thinking, str):
                block["thinking"] = _text(block.get("thinking")) + thinking
        elif delta_type == "signature_delta":
            signature = delta.get("signature")
            if isinstance(signature, str):
                block["signature"] = _text(block.get("signature")) + signature
        return []

    def _on_block_stop(self, payload: dict) -> list[ModelEvent]:
        index = _index(payload)
        block = self.blocks.get(index) if index is not None else None
        if block is not None and block.get("type") == "tool_use":
            self._close_tool(index, block)
        return []

    def _on_message_delta(self, payload: dict) -> list[ModelEvent]:
        reason = _dict(payload.get("delta")).get("stop_reason")
        if isinstance(reason, str) and reason:
            self.stop_reason = reason
        self._update_usage(payload.get("usage"))
        return []

    def _on_message_stop(self, payload: dict) -> list[ModelEvent]:
        self.finished = True
        return []

    def _close_tool(self, index: int, block: dict) -> None:
        """Interpreta o JSON juntado do ``tool_use``.

        Vazio vira ``{}``. Um objeto válido entra no ``input`` do bloco e no ``ToolCall``. Um
        JSON inválido (ou que não é objeto) deixa o ``ToolCall`` com o valor bruto ou
        decodificado e ``input: {}`` no bloco, porque a API exige um objeto.
        """
        joined = "".join(self.json_parts.get(index, []))
        arguments: Any
        if not joined.strip():
            arguments = {}
        else:
            try:
                arguments = json.loads(joined)
            except (ValueError, RecursionError):
                arguments = joined
        block["input"] = copy.deepcopy(arguments) if isinstance(arguments, dict) else {}
        self.tool_arguments[index] = arguments

    def finish(self) -> list[ModelEvent]:
        """Os ``ToolCall`` (só com ``tool_use``) e o ``StreamEnd`` com o ``raw``.

        O ``raw`` traz os blocos na ordem dos índices, intactos (thinking e redacted_thinking
        inclusive, mesmo vazios), menos: os ``tool_use`` quando o motivo não é ``tool_use``
        (incompletos, não podem ser reenviados) e os blocos ``text`` vazios, que a API recusa.
        Sem nenhum bloco, o ``raw`` fica ``[]`` e a mensagem é omitida no histórico.
        """
        reason = _STOP_REASONS.get(self.stop_reason or "")
        if reason is None:
            logger.warning("motivo de parada desconhecido da API da Anthropic: %s; tratado como fim",
                           self.stop_reason)
            reason = StopReason.END
        ordered = sorted(self.blocks)
        events: list[ModelEvent] = []
        if reason == StopReason.TOOL_USE:
            for index in ordered:
                block = self.blocks[index]
                if block.get("type") != "tool_use":
                    continue
                if index not in self.tool_arguments:
                    self._close_tool(index, block)
                events.append(ToolCall(_text(block.get("id")), _text(block.get("name")),
                                       self.tool_arguments[index]))
            raw = [self.blocks[index] for index in ordered]
        else:
            # Um tool_use incompleto (resposta cortada) não pode ser reenviado.
            raw = [self.blocks[index] for index in ordered
                   if self.blocks[index].get("type") != "tool_use"]
        # Um bloco de texto vazio (ex.: corte logo depois de abrir o bloco) é recusado pela API.
        raw = [block for block in raw if not _is_empty_text(block)]
        events.append(StreamEnd(reason, self.usage, raw))
        return events


# ──────────────────────────── cliente ────────────────────────────
class AnthropicClient(ModelClient):
    """``ModelClient`` da API Messages da Anthropic.

    ``caps`` são as capacidades do modelo (``None`` quando não foi possível ler a lista de
    modelos: valem ``DEFAULT_MAX_TOKENS`` e nenhum esforço). O ``raw`` de cada resposta volta
    intacto, menos os blocos de texto vazios, que a API recusa. ``on_warning`` (opcional)
    recebe os avisos (esforço reduzido ou não enviado, arquivo não aceito), cada um uma vez
    por cliente; o cliente é novo a cada execução, então o aviso sai uma vez por execução.
    """

    def __init__(self, transport: HttpTransport, caps: Optional[ModelCapabilities],
                 on_warning: Optional[WarningCallback] = None) -> None:
        self.transport = transport
        self.caps = caps
        self.on_warning = on_warning
        self._efforts: dict[tuple[str, str], Optional[str]] = {}
        self._warned: set = set()

    # ---- avisos ----
    def _warn(self, key: Any, message: str) -> None:
        """Aviso no log do servidor e no callback da etapa, uma vez por ``key``."""
        if key in self._warned:
            return
        self._warned.add(key)
        logger.warning("%s", message)
        _notify(self.on_warning, message)

    # ---- esforço ----
    def _resolve_effort(self, model: str, effort: str) -> Optional[str]:
        """Nível de esforço a enviar, ou ``None``. O aviso sai uma vez por cliente."""
        key = (str(model), str(effort))
        if key not in self._efforts:
            self._efforts[key] = self._pick_effort(model, effort)
        return self._efforts[key]

    def _pick_effort(self, model: str, effort: str) -> Optional[str]:
        level = effort.strip().lower() if isinstance(effort, str) else ""
        if level not in EFFORT_LEVELS:
            return None
        caps = self.caps
        if caps is None or not caps.effort_supported:
            self._warn(("effort", model, level),
                       f"esforço {level} não enviado: o modelo {model} não informa suporte a "
                       f"esforço")
            return None
        if level in caps.effort_levels:
            return level
        below = EFFORT_LEVELS[:EFFORT_LEVELS.index(level)]
        for candidate in reversed(below):
            if candidate in caps.effort_levels:
                self._warn(("effort", model, level),
                           f"esforço {level} não aceito pelo modelo {model}; usando {candidate}")
                return candidate
        self._warn(("effort", model, level),
                   f"esforço {level} não aceito pelo modelo {model}; nenhum nível menor aceito, "
                   f"enviando sem esforço")
        return None

    # ---- histórico ----
    def _file_kind(self, media_type: str) -> Optional[str]:
        """Tipo do bloco de arquivo (``image``/``document``), ou ``None`` se não vai."""
        caps = self.caps
        if media_type.startswith("image/"):
            return None if caps is not None and caps.image_input is False else "image"
        if media_type == "application/pdf":
            return None if caps is not None and caps.pdf_input is False else "document"
        return None

    def _tool_result_block(self, output: ToolOutput) -> dict:
        """Bloco ``tool_result`` de um resultado; imagem e PDF vão em base64 no ``content``.

        Um arquivo que o modelo não aceita vai só como texto, com uma nota fixa. O aviso sai
        uma vez por tipo de arquivo (``media_type``) neste cliente, para não repetir a cada
        chamada.
        """
        result = output.result
        text = result.text if isinstance(result.text, str) else ""
        data = getattr(result, "data", None)
        content: Any = text
        if data:
            media_type = getattr(result, "media_type", "") or ""
            kind = self._file_kind(media_type)
            if kind is None:
                label = media_type or "sem tipo"
                self._warn(("file", label),
                           f"arquivo {label} não enviado ao modelo: o modelo não aceita este "
                           f"tipo de arquivo")
                content = (text + "\n\n" if text else "") + _UNSUPPORTED_FILE_NOTE
            else:
                content = [{"type": "text", "text": text}] if text else []
                content.append({"type": kind, "source": {
                    "type": "base64", "media_type": media_type,
                    "data": base64.b64encode(bytes(data)).decode("ascii")}})
        return {"type": "tool_result", "tool_use_id": output.call_id, "content": content,
                "is_error": bool(result.is_error)}

    def build_messages(self, history: Sequence[Message]) -> list[dict]:
        """Tradução determinística do histórico (mantém estável o prefixo do cache).

        * ``UserMessage``: mensagem ``user`` com um bloco de texto;
        * ``AssistantMessage``: o ``raw`` sem alteração nenhuma quando é uma lista não vazia;
          sem ``raw``, um bloco de texto; uma resposta vazia é omitida;
        * ``ToolResultsMessage``: UMA mensagem ``user`` só com os ``tool_result``, na ordem.
          Um aviso do loop logo depois vira outra mensagem ``user``, sem misturar.
        """
        messages: list[dict] = []
        for message in history:
            if isinstance(message, UserMessage):
                messages.append({"role": "user",
                                 "content": [{"type": "text", "text": message.text}]})
            elif isinstance(message, AssistantMessage):
                if isinstance(message.raw, list) and message.raw:
                    messages.append({"role": "assistant", "content": message.raw})
                elif message.text:
                    messages.append({"role": "assistant",
                                     "content": [{"type": "text", "text": message.text}]})
            elif isinstance(message, ToolResultsMessage):
                blocks = [self._tool_result_block(output) for output in message.outputs]
                if blocks:
                    messages.append({"role": "user", "content": blocks})
        return messages

    def build_body(self, *, instructions: str, history: Sequence[Message],
                   tools: Sequence[Any], model: str, effort: str,
                   allow_tools: bool) -> dict:
        """Corpo de ``POST /v1/messages``.

        Nunca envia temperature/top_p/top_k/thinking nem ``tool_choice`` any/tool. Com
        ``allow_tools=False`` e ferramentas, vai ``tool_choice: {"type": "none"}``, aceito por
        todos os modelos, que mantém válidos os blocos de raciocínio. A lista de ferramentas
        é sempre a mesma (omitida só quando vazia). Nos outros casos o campo não vai.
        """
        caps = self.caps
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": caps.max_tokens if caps is not None and caps.max_tokens
            else DEFAULT_MAX_TOKENS,
        }
        if instructions:
            body["system"] = instructions
        body["messages"] = self.build_messages(history)
        tool_defs = [{"name": spec.name, "description": spec.description,
                      "input_schema": spec.parameters} for spec in tools]
        if tool_defs:
            body["tools"] = tool_defs
            if not allow_tools:
                body["tool_choice"] = {"type": "none"}
        body["stream"] = True
        body["cache_control"] = {"type": "ephemeral"}
        level = self._resolve_effort(model, effort)
        if level:
            body["output_config"] = {"effort": level}
        return body

    # ---- stream ----
    async def stream(self, *, instructions: str, history: Sequence[Message],
                     tools: Sequence[Any], model: str, effort: str,
                     allow_tools: bool) -> AsyncIterator[ModelEvent]:
        """Uma chamada à API em stream, traduzida para eventos neutros.

        Emite ``TextDelta`` conforme o texto chega e, no fim, os ``ToolCall`` (só quando o
        motivo é ``tool_use``) e o ``StreamEnd`` com o usage e o ``raw`` dos blocos na ordem
        dos índices. Todo ``ProviderError`` sai com ``add_usage`` do que já foi gasto. O
        cancelamento passa sem captura e o transporte fecha a conexão.
        """
        body = self.build_body(instructions=instructions, history=history, tools=tools,
                               model=model, effort=effort, allow_tools=allow_tools)
        state = _StreamState()
        try:
            async with contextlib.aclosing(
                    self.transport.stream_sse(MESSAGES_PATH, body)) as events:
                async for sse in events:
                    payload = _json_object(sse.data)
                    if payload is None:
                        continue
                    kind = payload.get("type")
                    if not isinstance(kind, str) or not kind:
                        kind = sse.event
                    if kind == "error":
                        clean = _json_object(self.transport.redact(sse.data)) or {}
                        raise classify_stream_error(clean)
                    for event in state.handle(kind, payload):
                        yield event
                    if state.finished:
                        break
            if state.stop_reason is None:
                raise TransientError(_STREAM_CUT)
            for event in state.finish():
                yield event
        except HttpStatusError as exc:
            usage = state.usage
            raise classify_http_error(exc).add_usage(usage.input_total,
                                                     usage.output_tokens) from None
        except ProviderError as exc:
            usage = state.usage
            exc.add_usage(usage.input_total, usage.output_tokens)
            raise


# ──────────────────────────── provedor ────────────────────────────
class AnthropicApiProvider(Provider):
    """Provedor da API Messages da Anthropic, sobre o loop do harness.

    Contrato de ``run``: a chave vem de ``request.connection`` (a conexão da tarefa, com a
    chave lida do keystore); sem ela, ou com caractere inválido, ``AuthError`` sem nenhum
    pedido. Antes de rodar, lê as capacidades do modelo em ``GET /v1/models``
    (``max_tokens``, janela de contexto e esforço). Se a lista falhar, valem
    ``DEFAULT_MAX_TOKENS``, janela desconhecida e nenhum esforço, com aviso. Os avisos vão
    também para ``request.on_warning``, uma vez por execução. A correção de formato e as
    novas tentativas acontecem dentro do loop. O modelo ``default`` vai como veio: a API
    responde 400, que vira ``PermanentError``.
    """

    kind = "anthropic_api"
    handles_format_correction = True
    handles_retries = True

    async def test_connection(self, config: ConnectionConfig) -> ConnectionTestResult:
        """Uma página de ``GET /v1/models``: confere a chave sem gastar tokens."""
        api_key = config.api_key
        if not api_key:
            return ConnectionTestResult(False, _NO_KEY_TEST)
        _check_key(api_key)
        try:
            await _transport(api_key).get_json(MODELS_PATH, params={"limit": MODELS_PAGE_LIMIT})
        except HttpStatusError as exc:
            raise classify_http_error(exc) from None
        return ConnectionTestResult(True)

    async def list_models(self, config: ConnectionConfig) -> list[ModelInfo]:
        """Todos os modelos da conta (deprecated inclusive), na ordem da API."""
        api_key = config.api_key
        if not api_key:
            raise AuthError(_NO_KEY_CONNECTION)
        _check_key(api_key)
        try:
            models = await fetch_models(_transport(api_key))
        except HttpStatusError as exc:
            raise classify_http_error(exc) from None
        return [ModelInfo(name=caps.id, context_window=caps.max_input_tokens,
                          max_output_tokens=caps.max_tokens) for caps in models]

    async def _capabilities(self, api_key: str, model: str,
                            on_warning: Optional[WarningCallback] = None
                            ) -> Optional[ModelCapabilities]:
        """Capacidades do modelo, ou ``None`` (com aviso) quando a lista falha ou não o tem.

        O aviso vai ao log do servidor e a ``on_warning``. Ele leva só o tipo do erro, nunca
        a mensagem. Como roda uma vez por ``run``, o aviso sai uma vez por execução.
        """
        try:
            models = await asyncio.wait_for(fetch_models(_transport(api_key)),
                                            transport_mod.SHORT_TIMEOUT_S)
        except (ProviderError, HttpStatusError, asyncio.TimeoutError, TimeoutError) as exc:
            message = (f"não foi possível ler as capacidades do modelo {model} "
                       f"({type(exc).__name__}); usando os padrões")
            logger.warning("%s", message)
            _notify(on_warning, message)
            return None
        for caps in models:
            if caps.id == model:
                return caps
        message = f"modelo {model} não encontrado na lista da conexão; usando os padrões"
        logger.warning("%s", message)
        _notify(on_warning, message)
        return None

    async def run(self, request: AgentRequest,
                  on_activity: Optional[ActivityCallback] = None) -> AgentResult:
        connection = request.connection
        api_key = connection.api_key if connection is not None else None
        if not api_key:
            raise AuthError(_NO_KEY)
        _check_key(api_key)
        caps = await self._capabilities(api_key, request.model, request.on_warning)
        client = AnthropicClient(_transport(api_key), caps, on_warning=request.on_warning)
        loop_provider = LoopProvider(client, self.kind,
                                     context_window=caps.max_input_tokens if caps else None)
        return await loop_provider.run(request, on_activity)
