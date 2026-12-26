"""Loop do harness: conversa com um cliente de modelo abstrato até a resposta final.

O loop não conhece nenhum provedor. Ele fala só com ``ModelClient`` (``base.py``): manda as
instruções, o histórico e as ferramentas oferecidas, consome os eventos neutros
(``TextDelta``, ``ToolCall`` e ``StreamEnd``) e decide o próximo passo:

* chamadas de ferramenta: executa em sequência, na ordem dos pedidos, com
  ``tools.run_tool`` (que já emite as ``Activity`` de leitura e de busca), e devolve todos
  os resultados numa única ``ToolResultsMessage``. Ferramenta desconhecida, argumentos que
  não são objeto e leitura repetida voltam como erro para o modelo;
* resposta cortada (``MAX_TOKENS``): pede para continuar do ponto do corte e emenda as
  partes, até ``MAX_CONTINUATIONS``;
* resposta vazia: pede de novo, até ``MAX_EMPTY_RETRIES``;
* agente preso: depois de ``MAX_STALE_ROUNDS`` rodadas seguidas sem nada novo, para de
  oferecer ferramentas e pede a resposta final;
* contexto: perto do limite (``CONTEXT_WARN_FRACTION`` da janela, quando ela é conhecida),
  para de oferecer ferramentas e pede a resposta; acima dele, ``ContextFullError``;
* formato: com ``format_check``, a resposta recusada volta ao modelo na mesma conversa, até
  ``MAX_FORMAT_CORRECTIONS``.

Toda mensagem nova vai para o fim do histórico, que só cresce e guarda o ``raw`` de cada
resposta sem alteração. Os tokens de todas as chamadas (continuações e correções inclusive)
são somados e, numa falha, vão junto no erro (``ProviderError.add_usage``). O cancelamento
fecha o stream e a ferramenta em andamento antes de subir. Não há espera nem timeout aqui.

``LoopProvider`` é o adaptador neutro que transforma um ``ModelClient`` em ``Provider``.
"""
from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from app.pipeline.llm import tools as _tools
from app.pipeline.llm.activity import AnswerTracker
from app.pipeline.llm.base import (
    Activity,
    ActivityCallback,
    AgentRequest,
    AgentResult,
    AssistantMessage,
    FormatCheck,
    FormatRejected,
    History,
    ModelClient,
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
    AgentStuckError,
    ContextFullError,
    FormatNotDeliveredError,
    IncompleteResponseError,
    ProviderError,
    RefusalError,
    TransientError,
)

# ── Limites (constantes do módulo; os testes trocam com monkeypatch) ──
# Pedidos de continuação, no máximo, para uma resposta cortada pelo limite de tamanho.
MAX_CONTINUATIONS = 3
# Vezes, no máximo, que uma resposta vazia é pedida de novo.
MAX_EMPTY_RETRIES = 1
# Rodadas seguidas de ferramentas sem nada novo antes de pedir a resposta final.
MAX_STALE_ROUNDS = 3
# Fração da janela de contexto a partir da qual o loop para de oferecer ferramentas.
CONTEXT_WARN_FRACTION = 0.85
# Correções de formato, no máximo, antes de desistir da resposta.
MAX_FORMAT_CORRECTIONS = 2

# ── Textos enviados ao modelo (sempre como mensagem nova no fim do histórico) ──
CONTINUE_PROMPT = (
    "Sua resposta foi cortada pelo limite de tamanho. Continue exatamente do ponto em que "
    "ela parou, sem repetir nada do que já escreveu e sem comentários."
)
EMPTY_PROMPT = "Sua resposta veio vazia. Entregue agora a resposta final."
REPEATED_CALL_NOTICE = (
    "Essa leitura já foi feita com os mesmos argumentos. Use o resultado anterior, que "
    "continua no histórico."
)
STUCK_FINAL_PROMPT = (
    "Pare de ler arquivos e entregue agora a resposta final com o que você já leu."
)
CONTEXT_NEAR_PROMPT = (
    "O contexto está perto do limite. Responda agora com o que você já leu, sem novas "
    "leituras."
)

_REFUSAL_MESSAGE = "o modelo recusou a resposta ou o provedor a bloqueou"
_STUCK_MESSAGE = "o agente repetiu as mesmas leituras e não entregou a resposta final"
_BIGGER_MODEL = "Vale criar a tarefa com um modelo de contexto maior."
_NO_END_MESSAGE = "o stream do modelo terminou sem o evento final"
# Caracteres no máximo do último erro citado na mensagem de formato não entregue.
_ERROR_IN_MESSAGE_MAX = 500

_STOP_REPEAT = "repetição"
_STOP_CONTEXT = "contexto"
_PATH_KEYS = ("file_path", "path")


def format_correction_prompt(error: Any) -> str:
    """Pedido de correção: mostra o erro exato e pede a resposta inteira de novo."""
    return (
        "Sua resposta não está no formato esperado. Erro exato:\n"
        f"{error}\n\n"
        "Entregue a resposta inteira de novo, somente no formato pedido, sem texto fora dele."
    )


def format_not_delivered_message(last_error: str) -> str:
    """Mensagem da falha final de formato, que sugere criar a tarefa com outro modelo."""
    error = str(last_error)
    if len(error) > _ERROR_IN_MESSAGE_MAX:
        error = error[:_ERROR_IN_MESSAGE_MAX] + "…"
    return (
        "o modelo não conseguiu entregar a resposta no formato esperado depois de "
        f"{MAX_FORMAT_CORRECTIONS} correções (último erro: {error}). "
        "Vale criar a tarefa com outro modelo."
    )


def _normalize(value: Any, key: Optional[str] = None) -> Any:
    """Argumentos comparáveis: strings sem espaço nas pontas e caminhos sem './' no começo."""
    if isinstance(value, str):
        text = value.strip()
        if key in _PATH_KEYS:
            while text.startswith("./"):
                text = text[2:]
        return text
    if isinstance(value, dict):
        return {k: _normalize(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(v) for v in value]
    return value


def _call_key(name: str, arguments: dict) -> str:
    """Chave de uma chamada: o nome mais os argumentos normalizados, em JSON ordenado."""
    normalized = _normalize(arguments)
    try:
        encoded = json.dumps(normalized, sort_keys=True, default=str)
    except (TypeError, ValueError):
        encoded = repr(normalized)
    return f"{name}:{encoded}"


def _closing(stream: Any) -> Any:
    """Fecha o stream ao sair (também no erro e no cancelamento), quando ele sabe fechar."""
    if hasattr(stream, "aclose"):
        return contextlib.aclosing(stream)
    return contextlib.nullcontext(stream)


def _emit(callback: Optional[ActivityCallback], activities: Sequence[Activity]) -> None:
    """Entrega as ``Activity``; um erro no callback nunca derruba o loop."""
    if callback is None:
        return
    for activity in activities:
        try:
            callback(activity)
        except Exception:
            pass


@dataclass
class LoopUsage:
    """Tokens somados de todas as chamadas do loop (a entrada inclui a lida do cache)."""

    input: int = 0
    output: int = 0

    def add(self, usage: Usage) -> None:
        self.input += max(0, int(usage.input_total))
        self.output += max(0, int(usage.output_tokens))


class HarnessLoop:
    """Uma conversa com o modelo até a resposta final.

    ``tools`` são as ferramentas oferecidas (``None`` = ``tools.TOOL_SPECS``) e
    ``context_window`` o tamanho da janela de contexto do modelo (``None`` = desconhecido,
    sem aviso nem checagem de limite). ``history`` começa com o pedido (``prompt``) e
    ``usage`` soma os tokens de todas as chamadas.
    """

    def __init__(self, client: ModelClient, *, instructions: str, prompt: str, model: str,
                 effort: str, workspace: Optional[Path], tools: Optional[Sequence[Any]] = None,
                 context_window: Optional[int] = None,
                 on_activity: Optional[ActivityCallback] = None,
                 format_check: Optional[FormatCheck] = None,
                 on_format_correction: Optional[Callable[[int, str], None]] = None) -> None:
        self.client = client
        self.instructions = instructions
        self.model = model
        self.effort = effort
        self.workspace = workspace
        self.tools = tuple(_tools.TOOL_SPECS if tools is None else tools)
        self.context_window = context_window
        self.on_activity = on_activity
        self.format_check = format_check
        self.on_format_correction = on_format_correction
        self.history = History()
        self.history.append(UserMessage(prompt))
        self.usage = LoopUsage()
        self._tracker = AnswerTracker()
        self._offer_tools = True
        self._stop_reason: Optional[str] = None
        self._parts: list[str] = []
        self._continuations = 0
        self._empty_retries = 0
        self._stale_rounds = 0
        self._corrections = 0
        self._context_warned = False
        self._seen_calls: set[str] = set()

    async def run(self) -> AgentResult:
        """Conversa até a resposta final e devolve o texto com os tokens somados.

        Qualquer ``ProviderError`` (do cliente ou do próprio loop) sai com ``add_usage`` dos
        tokens já somados. ``asyncio.CancelledError`` não é capturado: o stream e a
        ferramenta em andamento são fechados e o cancelamento sobe.
        """
        try:
            return await self._run()
        except ProviderError as exc:
            exc.add_usage(self.usage.input, self.usage.output)
            raise

    # ---- conversa ----
    async def _run(self) -> AgentResult:
        while True:
            text, calls, end = await self._respond()
            self.usage.add(end.usage)
            self.history.append(AssistantMessage(text, tuple(calls), raw=end.raw))
            used = end.usage.input_total + end.usage.output_tokens
            if end.reason == StopReason.REFUSAL:
                raise RefusalError(_REFUSAL_MESSAGE)
            if end.reason == StopReason.CONTEXT_FULL or self._over_context(used):
                raise ContextFullError(self._context_full_message(used))
            if calls:
                await self._tool_round(calls)
                self._watch_context(used)
                continue
            if end.reason == StopReason.MAX_TOKENS:
                self._continue_cut(text)
                continue
            result = self._finish(text)
            if result is not None:
                return result

    async def _respond(self) -> tuple[str, list[ToolCall], StreamEnd]:
        """Uma chamada ao modelo: texto, chamadas de ferramenta (na ordem) e o evento final."""
        offered = self.tools if self._offer_tools else ()
        self._tracker.start_block()
        if self._continuations:
            # Continuação de uma resposta cortada: já é a resposta final.
            _emit(self.on_activity, self._tracker.mark_generating())
        stream = self.client.stream(instructions=self.instructions,
                                    history=self.history.messages, tools=tuple(offered),
                                    model=self.model, effort=self.effort)
        pieces: list[str] = []
        calls: list[ToolCall] = []
        end: Optional[StreamEnd] = None
        async with _closing(stream) as events:
            async for event in events:
                _emit(self.on_activity, [Activity("event")])
                if isinstance(event, StreamEnd):
                    end = event
                    break
                if isinstance(event, ToolCall):
                    calls.append(event)
                elif isinstance(event, TextDelta) and isinstance(event.text, str) and event.text:
                    pieces.append(event.text)
                    _emit(self.on_activity, self._tracker.delta(event.text))
        if end is None:
            raise TransientError(_NO_END_MESSAGE)
        text = "".join(pieces)
        if text.strip() and not self._tracker.generating:
            _emit(self.on_activity, self._tracker.whole(text))
        return text, calls, end

    # ---- ferramentas ----
    async def _tool_round(self, calls: list[ToolCall]) -> None:
        """Executa as chamadas em sequência e devolve os resultados numa única mensagem."""
        if not self._offer_tools:
            if self._stop_reason == _STOP_CONTEXT:
                raise ContextFullError(
                    "o modelo continuou pedindo leituras com o contexto perto do limite. "
                    + _BIGGER_MODEL)
            raise AgentStuckError(_STUCK_MESSAGE)
        offered = {spec.name for spec in self.tools}
        outputs: list[ToolOutput] = []
        fresh = False
        for call in calls:
            result, new = await self._execute(call, offered)
            outputs.append(ToolOutput(call.id, call.name, result))
            fresh = fresh or new
        self.history.append(ToolResultsMessage(tuple(outputs)))
        self._parts.clear()
        self._continuations = 0
        if fresh:
            self._stale_rounds = 0
            return
        self._stale_rounds += 1
        if self._stale_rounds >= MAX_STALE_ROUNDS:
            self._stop_tools(_STOP_REPEAT)
            self.history.append(UserMessage(STUCK_FINAL_PROMPT))

    async def _execute(self, call: ToolCall, offered: set[str]) -> tuple[Any, bool]:
        """Resultado de uma chamada e se ele é novo (executado agora e sem erro)."""
        if call.name not in offered:
            return _tools.ToolResult(f"ferramenta desconhecida: {call.name}", is_error=True), False
        if not isinstance(call.arguments, dict):
            return _tools.ToolResult("argumentos inválidos: esperado um objeto JSON",
                                     is_error=True), False
        key = _call_key(call.name, call.arguments)
        if key in self._seen_calls:
            return _tools.ToolResult(REPEATED_CALL_NOTICE, is_error=True), False
        self._seen_calls.add(key)
        result = await _tools.run_tool(call.name, call.arguments, self.workspace,
                                       self.on_activity)
        return result, not result.is_error

    def _stop_tools(self, reason: str) -> None:
        self._offer_tools = False
        self._stop_reason = reason

    # ---- contexto ----
    def _over_context(self, used: int) -> bool:
        return bool(self.context_window) and used > self.context_window

    def _context_full_message(self, used: int) -> str:
        message = "o contexto do modelo encheu"
        if self.context_window:
            message += f" ({used} tokens usados de {self.context_window})"
        return f"{message}. {_BIGGER_MODEL}"

    def _watch_context(self, used: int) -> None:
        """Perto do limite, para de oferecer ferramentas e pede a resposta (uma vez)."""
        if not self.context_window or not self._offer_tools or self._context_warned:
            return
        if used >= CONTEXT_WARN_FRACTION * self.context_window:
            self._context_warned = True
            self._stop_tools(_STOP_CONTEXT)
            self.history.append(UserMessage(CONTEXT_NEAR_PROMPT))

    # ---- resposta ----
    def _continue_cut(self, text: str) -> None:
        """Resposta cortada sem ferramentas: guarda a parte e pede a continuação."""
        if self._continuations >= MAX_CONTINUATIONS:
            raise IncompleteResponseError(
                "a resposta foi cortada pelo limite de tamanho além do máximo de "
                f"continuações ({MAX_CONTINUATIONS})")
        self._parts.append(text)
        self._continuations += 1
        self.history.append(UserMessage(CONTINUE_PROMPT))

    def _finish(self, text: str) -> Optional[AgentResult]:
        """Resposta final, ou ``None`` quando o loop pediu outra (vazia ou fora do formato)."""
        final = "".join(self._parts) + text
        if not final.strip():
            if self._empty_retries >= MAX_EMPTY_RETRIES:
                raise IncompleteResponseError("o modelo devolveu uma resposta vazia")
            self._empty_retries += 1
            self.history.append(UserMessage(EMPTY_PROMPT))
            return None
        if self.format_check is not None:
            try:
                self.format_check(final)
            except FormatRejected as err:
                error = str(err)
                if self._corrections >= MAX_FORMAT_CORRECTIONS:
                    raise FormatNotDeliveredError(format_not_delivered_message(error)) from err
                self._corrections += 1
                self._notify_correction(self._corrections, error)
                self.history.append(UserMessage(format_correction_prompt(error)))
                self._parts.clear()
                self._continuations = 0
                return None
        return AgentResult(final, self.usage.input, self.usage.output)

    def _notify_correction(self, number: int, error: str) -> None:
        if self.on_format_correction is None:
            return
        try:
            self.on_format_correction(number, error)
        except Exception:
            pass


class LoopProvider(Provider):
    """Provedor neutro que roda o loop do harness sobre um ``ModelClient``.

    Faz a correção de formato na mesma conversa (``handles_format_correction``).
    """

    handles_format_correction = True

    def __init__(self, client: ModelClient, kind: str, *,
                 context_window: Optional[int] = None) -> None:
        self.client = client
        self.kind = kind
        self.context_window = context_window

    async def run(self, request: AgentRequest,
                  on_activity: Optional[ActivityCallback] = None) -> AgentResult:
        loop = HarnessLoop(
            self.client,
            instructions=request.system_prompt,
            prompt=request.user_message,
            model=request.model,
            effort=request.effort,
            workspace=request.workspace,
            context_window=self.context_window,
            on_activity=on_activity,
            format_check=request.format_check,
            on_format_correction=request.on_format_correction,
        )
        return await loop.run()
