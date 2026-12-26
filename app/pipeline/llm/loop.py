"""Loop do harness: conversa com um cliente de modelo abstrato até a resposta final.

O loop não conhece nenhum provedor. Ele fala só com ``ModelClient`` (``base.py``): manda as
instruções, o histórico e as ferramentas, consome os eventos neutros (``TextDelta``,
``ToolCall`` e ``StreamEnd``) e decide o próximo passo:

* lista de ferramentas estável: ``tools`` é a mesma em todas as chamadas da conversa e nunca
  é esvaziada no meio (mudar a lista invalida o cache e o raciocínio preservado). Para
  bloquear as leituras, o loop manda ``allow_tools=False``, que cada cliente traduz para o
  seu provedor. Se o modelo ainda assim pedir uma leitura, vale o erro do loop;
* chamadas de ferramenta: executa em sequência, na ordem dos pedidos, com
  ``tools.run_tool`` (que já emite as ``Activity`` de leitura e de busca), e devolve todos
  os resultados numa única ``ToolResultsMessage``. Ferramenta desconhecida, argumentos que
  não são objeto e leitura repetida voltam como erro para o modelo;
* resposta cortada (``MAX_TOKENS``): pede para continuar do ponto do corte e emenda as
  partes, até ``MAX_CONTINUATIONS``;
* resposta vazia: pede de novo, até ``MAX_EMPTY_RETRIES``;
* repetição: só conta como repetição a chamada já feita antes, com a mesma chave. Depois de
  ``MAX_STALE_ROUNDS`` rodadas seguidas só com repetições, bloqueia as leituras e pede a
  resposta final. Leituras novas que falham têm um limite próprio e maior
  (``MAX_FAILED_CALLS`` falhas novas seguidas, sem nenhuma leitura nova bem-sucedida), com o
  mesmo desfecho;
* contexto: com a janela conhecida, soma ao uso informado uma estimativa do tamanho dos
  resultados novos (``CHARS_PER_TOKEN``, conservadora). Um resultado que não cabe no espaço
  restante vai cortado, com aviso ao modelo (``TRUNCATED_RESULT_NOTICE``), deixando
  ``RESPONSE_RESERVE_TOKENS`` para a resposta; o histórico antigo nunca muda. Perto do limite
  (``CONTEXT_WARN_FRACTION`` da janela), bloqueia as leituras e pede a resposta. Uma resposta
  final completa e válida é entregue mesmo acima da janela informada (que pode estar
  cadastrada menor que a real): ``ContextFullError`` só sai quando ainda seria preciso outra
  chamada;
* formato: com ``format_check``, a resposta recusada volta ao modelo na mesma conversa, até
  ``MAX_FORMAT_CORRECTIONS``;
* retry por chamada: ``RateLimitError`` e ``TransientError`` repetem só a chamada ao modelo
  que falhou, com o mesmo histórico e a mesma política de ``call_agent`` (``max_retries``,
  ``retry_wait_s`` e ``retry_after``, por ``retry_agent_call``). A resposta parcial é
  descartada, os tokens dela são contados uma vez e o contador de tentativas recomeça
  depois de cada chamada bem-sucedida.

Toda mensagem nova vai para o fim do histórico, que só cresce e guarda o ``raw`` de cada
resposta sem alteração. Os tokens de todas as chamadas (continuações, correções e tentativas
que falharam inclusive) são somados e, numa falha, vão junto no erro
(``ProviderError.add_usage``). O cancelamento fecha o stream, a ferramenta em andamento e a
espera do retry antes de subir. A única espera permitida é a do retry entre tentativas
(``asyncio.sleep``); não há timeout aqui.

``LoopProvider`` é o adaptador neutro que transforma um ``ModelClient`` em ``Provider``.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from app.config import settings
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
from app.pipeline.retry import retry_agent_call

# ── Limites (constantes do módulo; os testes trocam com monkeypatch) ──
# Pedidos de continuação, no máximo, para uma resposta cortada pelo limite de tamanho.
MAX_CONTINUATIONS = 3
# Vezes, no máximo, que uma resposta vazia é pedida de novo.
MAX_EMPTY_RETRIES = 1
# Rodadas seguidas só com chamadas repetidas antes de pedir a resposta final.
MAX_STALE_ROUNDS = 3
# Chamadas novas que falharam seguidas (sem nenhuma leitura nova bem-sucedida entre elas)
# antes de pedir a resposta final. Maior que MAX_STALE_ROUNDS e sem base em tempo.
MAX_FAILED_CALLS = 8
# Fração da janela de contexto a partir da qual o loop bloqueia as leituras.
CONTEXT_WARN_FRACTION = 0.85
# Correções de formato, no máximo, antes de desistir da resposta.
MAX_FORMAT_CORRECTIONS = 2
# Caracteres por token na estimativa dos resultados novos. Conservadora: o comum é cerca de
# 4, então a estimativa sobra para cima.
CHARS_PER_TOKEN = 3
# Tokens guardados para a resposta do modelo ao cortar resultados que não cabem (no máximo
# um quarto da janela).
RESPONSE_RESERVE_TOKENS = 4096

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
TRUNCATED_RESULT_NOTICE = (
    "[Resultado cortado para caber no contexto do modelo: o restante não foi enviado. "
    "Responda com o que já tem.]"
)

_REFUSAL_MESSAGE = "o modelo recusou a resposta ou o provedor a bloqueou"
_STUCK_MESSAGE = "o agente repetiu as mesmas leituras e não entregou a resposta final"
_FAILED_MESSAGE = "o agente insistiu em leituras que falharam e não entregou a resposta final"
_BIGGER_MODEL = "Vale criar a tarefa com um modelo de contexto maior."
_NO_END_MESSAGE = "o stream do modelo terminou sem o evento final"
# Caracteres no máximo do último erro citado na mensagem de formato não entregue.
_ERROR_IN_MESSAGE_MAX = 500

_STOP_REPEAT = "repetição"
_STOP_CONTEXT = "contexto"
_STOP_FAILED = "falhas"
_PATH_KEYS = ("file_path", "path")

# Tipo de cada chamada de ferramenta numa rodada.
_CALL_NEW = "new"
_CALL_REPEAT = "repeat"
_CALL_FAILED = "failed"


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


def _call_key(name: Any, arguments: Any) -> str:
    """Chave de uma chamada: o nome mais os argumentos normalizados, em JSON ordenado.

    Aceita qualquer valor de argumentos (inclusive os que não são objeto): o que não vira
    JSON usa o ``repr``.
    """
    normalized = _normalize(arguments)
    try:
        encoded = json.dumps(normalized, sort_keys=True, default=str)
    except (TypeError, ValueError):
        encoded = repr(normalized)
    return f"{name}:{encoded}"


def _result_chars(result: Any) -> int:
    """Tamanho de um resultado em caracteres: o texto mais o binário, quando há.

    Cada byte binário conta como um caractere: é uma estimativa por cima e sem valores de
    nenhum provedor.
    """
    text = getattr(result, "text", "")
    chars = len(text) if isinstance(text, str) else 0
    data = getattr(result, "data", None)
    if data:
        chars += len(data)
    return chars


def _estimated_tokens(chars: int) -> int:
    """Tokens estimados para ``chars`` caracteres (``CHARS_PER_TOKEN``, arredondado para cima)."""
    return math.ceil(max(0, chars) / CHARS_PER_TOKEN)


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
    """Tokens somados de todas as chamadas do loop (a entrada inclui a lida e a gravada no
    cache)."""

    input: int = 0
    output: int = 0

    def add(self, usage: Usage) -> None:
        self.input += max(0, int(usage.input_total))
        self.output += max(0, int(usage.output_tokens))


class HarnessLoop:
    """Uma conversa com o modelo até a resposta final.

    ``tools`` são as ferramentas da conversa (``None`` = ``tools.TOOL_SPECS``): a lista é a
    mesma em todas as chamadas e o bloqueio das leituras vai por ``allow_tools``.
    ``context_window`` é o tamanho da janela de contexto do modelo (``None`` = desconhecido,
    sem estimativa, corte, aviso nem checagem de limite). ``history`` começa com o pedido
    (``prompt``) e ``usage`` soma os tokens de todas as chamadas.

    ``max_attempts`` e ``retry_wait_s`` (``None`` = ``settings.max_retries`` e
    ``settings.retry_wait_s``, lidos na construção) controlam o retry de cada chamada ao
    modelo, e ``on_retry`` é avisado de cada nova tentativa com (tentativa, máximo, espera).
    """

    def __init__(self, client: ModelClient, *, instructions: str, prompt: str, model: str,
                 effort: str, workspace: Optional[Path], tools: Optional[Sequence[Any]] = None,
                 context_window: Optional[int] = None,
                 on_activity: Optional[ActivityCallback] = None,
                 format_check: Optional[FormatCheck] = None,
                 on_format_correction: Optional[Callable[[int, str], None]] = None,
                 max_attempts: Optional[int] = None,
                 retry_wait_s: Optional[float] = None,
                 on_retry: Optional[Callable[[int, int, float], None]] = None) -> None:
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
        attempts = settings.max_retries if max_attempts is None else max_attempts
        self.max_attempts = max(1, int(attempts))
        self.retry_wait_s = settings.retry_wait_s if retry_wait_s is None else retry_wait_s
        self.on_retry = on_retry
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
        self._failed_calls = 0
        self._corrections = 0
        self._context_warned = False
        self._last_used = 0
        self._seen_calls: set[str] = set()

    async def run(self) -> AgentResult:
        """Conversa até a resposta final e devolve o texto com os tokens somados.

        Qualquer ``ProviderError`` (do cliente ou do próprio loop) sai com ``add_usage`` dos
        tokens já somados. ``asyncio.CancelledError`` não é capturado: o stream, a
        ferramenta em andamento e a espera do retry são fechados e o cancelamento sobe.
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
            self._last_used = used
            if end.reason == StopReason.REFUSAL:
                raise RefusalError(_REFUSAL_MESSAGE)
            if end.reason == StopReason.CONTEXT_FULL:
                raise ContextFullError(self._context_full_message(used))
            if calls:
                self._ensure_room()
                estimated = await self._tool_round(calls, used)
                self._watch_context(estimated)
                continue
            if end.reason == StopReason.MAX_TOKENS:
                self._continue_cut(text)
                continue
            result = self._finish(text)
            if result is not None:
                return result

    async def _respond(self) -> tuple[str, list[ToolCall], StreamEnd]:
        """Uma chamada ao modelo, repetida (só ela) nas falhas repetíveis.

        Cada chamada abre um ``retry_agent_call`` novo: o contador de tentativas recomeça
        depois de cada chamada bem-sucedida.
        """
        return await retry_agent_call(self._attempt, max_attempts=self.max_attempts,
                                      wait_s=self.retry_wait_s, on_retry=self._notify_retry)

    async def _attempt(self) -> tuple[str, list[ToolCall], StreamEnd]:
        """Uma tentativa. Numa falha, os tokens dela vão para ``usage`` e saem do erro.

        Assim ``run`` (que soma ``usage`` no erro) propaga um total igual a ``usage``, sem
        contar duas vezes. O texto parcial e as chamadas de ferramenta da tentativa que
        falhou são descartados: nada entra no histórico.
        """
        try:
            return await self._respond_once()
        except ProviderError as exc:
            self.usage.input += max(0, int(exc.input_tokens or 0))
            self.usage.output += max(0, int(exc.output_tokens or 0))
            exc.input_tokens = 0
            exc.output_tokens = 0
            raise

    async def _respond_once(self) -> tuple[str, list[ToolCall], StreamEnd]:
        """Uma chamada ao modelo: texto, chamadas de ferramenta (na ordem) e o evento final."""
        self._tracker.start_block()
        if self._continuations:
            # Continuação de uma resposta cortada: já é a resposta final.
            _emit(self.on_activity, self._tracker.mark_generating())
        stream = self.client.stream(instructions=self.instructions,
                                    history=self.history.messages, tools=self.tools,
                                    model=self.model, effort=self.effort,
                                    allow_tools=self._offer_tools)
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

    def _notify_retry(self, attempt: int, max_attempts: int, wait: float) -> None:
        """Repassa o aviso de nova tentativa; um erro no callback nunca derruba o loop."""
        if self.on_retry is None:
            return
        try:
            self.on_retry(attempt, max_attempts, wait)
        except Exception:
            pass

    # ---- ferramentas ----
    async def _tool_round(self, calls: list[ToolCall], used: int) -> int:
        """Executa as chamadas em sequência e devolve os resultados numa única mensagem.

        Os resultados novos que não cabem no contexto são cortados antes de entrar no
        histórico (o histórico antigo nunca muda). Devolve o uso estimado: ``used`` mais a
        estimativa dos resultados acrescentados.
        """
        if not self._offer_tools:
            if self._stop_reason == _STOP_CONTEXT:
                raise ContextFullError(
                    "o modelo continuou pedindo leituras com o contexto perto do limite. "
                    + _BIGGER_MODEL)
            if self._stop_reason == _STOP_FAILED:
                raise AgentStuckError(_FAILED_MESSAGE)
            raise AgentStuckError(_STUCK_MESSAGE)
        offered = {spec.name for spec in self.tools}
        outputs: list[ToolOutput] = []
        kinds: list[str] = []
        for call in calls:
            result, kind = await self._execute(call, offered)
            outputs.append(ToolOutput(call.id, call.name, result))
            kinds.append(kind)
        fitted, added = self._fit_outputs(outputs, used)
        self.history.append(ToolResultsMessage(tuple(fitted)))
        self._parts.clear()
        self._continuations = 0
        self._track_progress(kinds)
        return used + _estimated_tokens(added)

    def _track_progress(self, kinds: list[str]) -> None:
        """Conta rodadas sem nada novo e falhas novas seguidas; no limite, pede a resposta."""
        if _CALL_NEW in kinds:
            self._stale_rounds = 0
            self._failed_calls = 0
            return
        failed = kinds.count(_CALL_FAILED)
        if failed:
            # Falhas novas não contam como rodada sem nada novo: têm limite próprio.
            self._failed_calls += failed
            if self._failed_calls >= MAX_FAILED_CALLS:
                self._stop_tools(_STOP_FAILED)
                self.history.append(UserMessage(STUCK_FINAL_PROMPT))
            return
        self._stale_rounds += 1
        if self._stale_rounds >= MAX_STALE_ROUNDS:
            self._stop_tools(_STOP_REPEAT)
            self.history.append(UserMessage(STUCK_FINAL_PROMPT))

    async def _execute(self, call: ToolCall, offered: set[str]) -> tuple[Any, str]:
        """Resultado de uma chamada e o tipo dela: ``new``, ``repeat`` ou ``failed``.

        A chave é calculada primeiro para toda chamada: só é repetição a chamada já feita
        antes, com a mesma chave.
        """
        key = _call_key(call.name, call.arguments)
        if key in self._seen_calls:
            return _tools.ToolResult(REPEATED_CALL_NOTICE, is_error=True), _CALL_REPEAT
        self._seen_calls.add(key)
        if call.name not in offered:
            return (_tools.ToolResult(f"ferramenta desconhecida: {call.name}", is_error=True),
                    _CALL_FAILED)
        if not isinstance(call.arguments, dict):
            return (_tools.ToolResult("argumentos inválidos: esperado um objeto JSON",
                                      is_error=True), _CALL_FAILED)
        result = await _tools.run_tool(call.name, call.arguments, self.workspace,
                                       self.on_activity)
        return result, (_CALL_FAILED if result.is_error else _CALL_NEW)

    def _stop_tools(self, reason: str) -> None:
        self._offer_tools = False
        self._stop_reason = reason

    # ---- contexto ----
    def _fit_outputs(self, outputs: list[ToolOutput],
                     used: int) -> tuple[list[ToolOutput], int]:
        """Corta os resultados novos que não cabem no espaço restante da janela.

        Sem janela conhecida, devolve os resultados sem mudança e 0. Com a janela, guarda
        espaço para a resposta (``RESPONSE_RESERVE_TOKENS``, no máximo um quarto da janela)
        e percorre os resultados na ordem: o que cabe fica como está; o primeiro que não
        cabe é cortado com ``TRUNCATED_RESULT_NOTICE`` (o binário é descartado) e os
        seguintes ficam só com o aviso. Devolve os resultados e o total de caracteres
        acrescentados.
        """
        if not self.context_window:
            return outputs, 0
        reserve = min(RESPONSE_RESERVE_TOKENS, self.context_window // 4)
        room = max(0, int((self.context_window - used - reserve) * CHARS_PER_TOKEN))
        fitted: list[ToolOutput] = []
        added = 0
        for output in outputs:
            size = _result_chars(output.result)
            if size <= room:
                fitted.append(output)
                room -= size
                added += size
                continue
            keep = max(0, room - len(TRUNCATED_RESULT_NOTICE) - 2)
            text = output.result.text if isinstance(output.result.text, str) else ""
            cut = dataclasses.replace(output.result,
                                      text=text[:keep] + "\n\n" + TRUNCATED_RESULT_NOTICE,
                                      data=None, media_type="")
            fitted.append(ToolOutput(output.call_id, output.name, cut))
            added += _result_chars(cut)
            room = 0
        return fitted, added

    def _over_context(self, used: int) -> bool:
        return bool(self.context_window) and used > self.context_window

    def _ensure_room(self) -> None:
        """Antes de algo que exige outra chamada: acima da janela, ``ContextFullError``."""
        if self._over_context(self._last_used):
            raise ContextFullError(self._context_full_message(self._last_used))

    def _context_full_message(self, used: int) -> str:
        message = "o contexto do modelo encheu"
        if self.context_window:
            message += f" ({used} tokens usados de {self.context_window})"
        return f"{message}. {_BIGGER_MODEL}"

    def _watch_context(self, used: int) -> None:
        """Perto do limite, bloqueia as leituras e pede a resposta (uma vez)."""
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
        self._ensure_room()
        self._parts.append(text)
        self._continuations += 1
        self.history.append(UserMessage(CONTINUE_PROMPT))

    def _finish(self, text: str) -> Optional[AgentResult]:
        """Resposta final, ou ``None`` quando o loop pediu outra (vazia ou fora do formato).

        Uma resposta completa e aceita é entregue mesmo acima da janela informada.
        """
        final = "".join(self._parts) + text
        if not final.strip():
            if self._empty_retries >= MAX_EMPTY_RETRIES:
                raise IncompleteResponseError("o modelo devolveu uma resposta vazia")
            self._ensure_room()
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
                self._ensure_room()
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

    Faz a correção de formato na mesma conversa (``handles_format_correction``) e repete só
    a chamada ao modelo que falhou com erro repetível (``handles_retries``), com a política
    de ``settings`` e o aviso em ``request.on_retry``: ``call_agent`` não repete de novo. A
    lista de ferramentas é estável (bloqueio por ``allow_tools``), os resultados novos são
    estimados e cortados para caber na janela, a resposta final válida é entregue mesmo
    acima da janela e as falhas novas seguidas têm limite próprio (``MAX_FAILED_CALLS``).
    """

    handles_format_correction = True
    handles_retries = True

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
            on_retry=request.on_retry,
        )
        return await loop.run()
