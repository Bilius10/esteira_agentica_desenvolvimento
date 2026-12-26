"""Contrato comum dos provedores de LLM.

* Pedido (``AgentRequest``), resultado (``AgentResult``), atividade ao vivo (``Activity``) e
  a interface ``Provider``, que as etapas e o prompting usam;
* os tipos neutros das conexões (``ConnectionConfig``, ``ConnectionTestResult`` e
  ``ModelInfo``), usados pelas operações de testar a conexão e listar os modelos
  (``Provider.test_connection`` e ``Provider.list_models``);
* o cliente de modelo abstrato (``ModelClient``), com os eventos neutros do stream
  (``TextDelta``, ``ToolCall`` e ``StreamEnd``, com ``StopReason`` e ``Usage``), usado pelo
  loop do harness (``loop.py``);
* as mensagens do histórico (``UserMessage``, ``AssistantMessage`` e ``ToolResultsMessage``)
  e o ``History``, que só cresce e guarda os dados brutos do provedor sem alteração;
* a checagem de formato (``FormatCheck`` e ``FormatRejected``), que faz a resposta recusada
  voltar ao modelo para correção.

Este módulo não conhece nenhum provedor específico: as etapas, o prompting e o loop dependem
só dele.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Callable, Optional, Sequence, Union

if TYPE_CHECKING:  # tools.py importa este módulo: aqui o import vale só para as anotações
    from app.pipeline.llm.tools import ToolResult, ToolSpec


@dataclass
class Activity:
    """Algo que o agente fez. Valores de ``kind``:

    * ``event``: qualquer evento válido do provedor (batimento da última atividade);
    * ``read``: ``value`` = arquivo lido;
    * ``search``: ``value`` = termo, ``tool`` = nome da ferramenta de busca que o provedor
      informou (ex.: Grep ou Glob no Claude), ``path`` = onde buscou (vazio quando o agente
      não informou);
    * ``text``: mensagem curta do agente, com espaços colapsados e truncada;
    * ``generating``: o agente começou a escrever a resposta final;
    * ``file``: ``value`` = caminho de um arquivo que aparece na resposta.
    """

    kind: str
    value: str = ""
    tool: str = ""
    path: str = ""


ActivityCallback = Callable[[Activity], None]


@dataclass
class AgentResult:
    """Texto final da resposta do agente e os tokens gastos."""

    text: str
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


# ──────────────────────────── cliente de modelo ────────────────────────────
class StopReason(str, Enum):
    """Por que o modelo parou de responder."""

    END = "end"                    # resposta final
    TOOL_USE = "tool_use"          # pediu ferramentas
    MAX_TOKENS = "max_tokens"      # cortada pelo limite de tamanho da resposta
    REFUSAL = "refusal"            # recusa do modelo ou bloqueio do provedor
    CONTEXT_FULL = "context_full"  # o contexto do modelo encheu


@dataclass(frozen=True)
class Usage:
    """Tokens de uma chamada.

    ``cache_read_tokens`` são os de entrada lidos do cache e ``cache_write_tokens`` os de
    entrada gravados no cache. Os dois fazem parte da entrada (``input_total``).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def input_total(self) -> int:
        """Entrada total: a normal mais a lida do cache mais a gravada no cache."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True)
class TextDelta:
    """Trecho novo do texto da resposta."""

    text: str


@dataclass(frozen=True)
class ToolCall:
    """Pedido de ferramenta feito pelo modelo.

    ``arguments`` é o objeto já decodificado pelo cliente, ou o valor bruto quando ele não
    decodifica (o loop devolve um erro ao modelo nesse caso).
    """

    id: str
    name: str
    arguments: Any


@dataclass(frozen=True)
class StreamEnd:
    """Fim da resposta: o motivo, os tokens e ``raw``, os dados brutos da mensagem no formato
    do provedor (devolvidos a ele sem alteração na chamada seguinte)."""

    reason: StopReason
    usage: Usage = field(default_factory=Usage)
    raw: Any = None


ModelEvent = Union[TextDelta, ToolCall, StreamEnd]


# ──────────────────────────── histórico ────────────────────────────
@dataclass(frozen=True)
class UserMessage:
    """Mensagem do lado do usuário: o pedido inicial ou um aviso do loop."""

    text: str


@dataclass(frozen=True)
class AssistantMessage:
    """Resposta do modelo.

    ``raw`` é opaco: volta ao provedor sem alteração, com os blocos de raciocínio e as
    assinaturas inclusive.
    """

    text: str
    tool_calls: tuple[ToolCall, ...] = ()
    raw: Any = None


@dataclass(frozen=True)
class ToolOutput:
    """Resultado de uma ferramenta, ligado ao ``id`` da chamada que o pediu."""

    call_id: str
    name: str
    result: ToolResult


@dataclass(frozen=True)
class ToolResultsMessage:
    """Resultados de todas as ferramentas de uma resposta, na ordem dos pedidos."""

    outputs: tuple[ToolOutput, ...]


Message = Union[UserMessage, AssistantMessage, ToolResultsMessage]


class History:
    """Histórico da conversa. Só cresce: não há como remover, inserir nem trocar mensagens."""

    def __init__(self) -> None:
        self._messages: list[Message] = []

    def append(self, message: Message) -> None:
        """Acrescenta ``message`` no fim do histórico."""
        self._messages.append(message)

    @property
    def messages(self) -> tuple[Message, ...]:
        """Cópia das mensagens, da mais antiga à mais nova."""
        return tuple(self._messages)


class ModelClient(ABC):
    """Cliente de um modelo: cada provedor real implementa esta interface."""

    @abstractmethod
    def stream(self, *, instructions: str, history: Sequence[Message],
               tools: Sequence[ToolSpec], model: str, effort: str,
               allow_tools: bool) -> AsyncIterator[ModelEvent]:
        """Uma chamada ao modelo, devolvida como stream de eventos neutros.

        Contrato:

        * ``instructions`` são as instruções do agente e ``history`` as mensagens da conversa
          (que o cliente traduz para o formato do provedor, devolvendo o ``raw`` de cada
          ``AssistantMessage`` sem alteração);
        * ``tools`` é a lista de ferramentas da conversa. Ela é a MESMA em todas as chamadas
          e nunca é esvaziada no meio: mudar a lista invalida o cache do provedor e o
          raciocínio preservado das respostas anteriores;
        * ``allow_tools=False`` quer dizer "não usar ferramentas nesta chamada". Cada cliente
          traduz isso para o jeito do seu provedor (por exemplo, ``tool_choice``) sem tirar
          as ferramentas da lista. Se o modelo ainda assim pedir uma ferramenta, o cliente
          entrega o ``ToolCall`` normalmente e o loop decide o erro;
        * emite zero ou mais ``TextDelta``/``ToolCall`` e exatamente um ``StreamEnd`` no fim;
        * falhas saem como subclasses de ``ProviderError``, de preferência com
          ``add_usage`` do que já foi gasto na chamada;
        * ``aclose()`` fecha o stream e a conexão na hora (também no cancelamento).
        """


# ──────────────────────────── checagem de formato ────────────────────────────
class FormatRejected(ValueError):
    """A resposta final não está no formato esperado.

    A mensagem é o erro exato que é mostrado ao modelo no pedido de correção.
    """


# Recebe o texto final e lança ``FormatRejected`` quando o formato não serve.
FormatCheck = Callable[[str], Any]


@dataclass(frozen=True)
class AgentRequest:
    """Uma chamada de agente.

    ``system_prompt`` são as instruções do agente (a base cognitiva), ``user_message`` o
    conteúdo montado pela etapa e ``workspace`` a pasta do repositório clonado.

    ``format_check`` e ``on_format_correction`` (opcionais, fora da comparação e do repr) são
    usados pelos provedores que fazem a correção de formato na mesma conversa
    (``Provider.handles_format_correction``): o primeiro recusa a resposta com
    ``FormatRejected`` e o segundo é avisado de cada correção com (número, erro).

    ``on_retry`` (opcional, fora da comparação e do repr) é avisado de cada nova tentativa
    com (tentativa, máximo, espera em s) pelos provedores que repetem a chamada ao modelo por
    conta própria (``Provider.handles_retries``).

    ``on_warning`` (opcional, fora da comparação e do repr) recebe avisos curtos em português
    para o log da etapa: esforço reduzido ou não enviado, capacidades do modelo que não
    puderam ser lidas e arquivo que o modelo não aceita. Cada aviso sai uma vez por execução.
    Serve para este e para os próximos provedores; quem não tem aviso (ex.: ``claude_cli``) o
    ignora. Um erro no callback nunca derruba o agente, e os avisos nunca levam a chave.

    ``connection`` (opcional, fora da comparação e do repr) leva a conexão da tarefa (tipo,
    endereço e chave lida do keystore) até ``Provider.run``. Os provedores que não usam chave
    (ex.: ``claude_cli``) o ignoram. Ele fica fora do repr e da comparação para a chave nunca
    aparecer em logs nem em comparações.
    """

    model: str
    system_prompt: str
    user_message: str
    effort: str = "medium"
    workspace: Optional[Path] = None
    format_check: Optional[FormatCheck] = field(default=None, compare=False, repr=False)
    on_format_correction: Optional[Callable[[int, str], None]] = field(
        default=None, compare=False, repr=False)
    on_retry: Optional[Callable[[int, int, float], None]] = field(
        default=None, compare=False, repr=False)
    on_warning: Optional[Callable[[str], None]] = field(
        default=None, compare=False, repr=False)
    connection: Optional[ConnectionConfig] = field(default=None, compare=False, repr=False)


# ──────────────────────────── conexões ────────────────────────────
@dataclass(frozen=True)
class ConnectionConfig:
    """Dados de uma conexão entregues ao provedor para testar ou listar os modelos.

    ``kind`` é o tipo da conexão, ``base_url`` o endereço (vazio nos tipos que não usam) e
    ``api_key`` a chave lida do keystore, ou ``None``. A chave fica fora do repr e da
    comparação.
    """

    kind: str
    base_url: str = ""
    api_key: Optional[str] = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ConnectionTestResult:
    """Resultado do teste rápido de uma conexão. ``message`` é o motivo, em português,
    quando o teste falha (nunca traz a chave)."""

    ok: bool
    message: str = ""


@dataclass(frozen=True)
class ModelInfo:
    """Um modelo oferecido pela conexão. Os limites ficam ``None`` quando o provedor não
    informa."""

    name: str
    context_window: Optional[int] = None
    max_output_tokens: Optional[int] = None


class Provider(ABC):
    """Provedor de LLM. ``kind`` é o tipo de conexão que ele atende (ex.: ``claude_cli``).

    ``handles_format_correction`` diz quem faz a correção de formato. Quando ``True``, o
    provedor recebe ``request.format_check`` e faz as correções na mesma conversa. Quando
    ``False`` (o padrão), quem faz é ``call_agent``, com chamadas novas.

    ``handles_retries`` diz quem repete as falhas repetíveis. Quando ``True``, o provedor
    repete por conta própria, dentro de ``run``, só a chamada ao modelo que falhou com erro
    repetível, e avisa ``request.on_retry``; nesse caso ``call_agent`` não envolve ``run`` em
    ``retry_agent_call``. Quando ``False`` (o padrão), quem repete é ``call_agent``.

    ``test_connection`` e ``list_models`` têm implementações padrão (conexão válida e lista
    vazia): um provedor sem essas operações continua funcionando.
    """

    kind: str
    handles_format_correction: bool = False
    handles_retries: bool = False

    @abstractmethod
    async def run(self, request: AgentRequest,
                  on_activity: Optional[ActivityCallback] = None) -> AgentResult:
        """Executa o agente e devolve o ``AgentResult`` com o texto final e os tokens.

        Contrato:

        * ``on_activity`` (opcional) recebe cada ``Activity`` assim que ela acontece; um erro
          no callback nunca derruba o agente;
        * ao ser cancelado, o provedor encerra o processo ou a conexão antes de propagar
          ``asyncio.CancelledError``;
        * falhas do provedor saem como subclasses de ``ProviderError``
          (``app/pipeline/llm/errors.py``), de preferência com ``add_usage`` dos tokens já
          gastos;
        * com ``handles_format_correction``, as correções de formato pedidas por
          ``request.format_check`` acontecem dentro desta chamada;
        * com ``handles_retries``, as novas tentativas da chamada ao modelo que falhou com erro
          repetível acontecem dentro desta chamada, com aviso em ``request.on_retry``, e os
          tokens das tentativas que falharam vão no resultado ou no erro final.
        """

    async def test_connection(self, config: ConnectionConfig) -> ConnectionTestResult:
        """Teste rápido da conexão ``config``.

        Contrato: uma consulta curta, sem gastar tokens; a chave nunca aparece nas mensagens;
        as falhas saem como ``ConnectionTestResult(ok=False, message=...)`` ou como
        ``ProviderError``. Padrão: o provedor sem teste próprio considera a conexão válida.
        """
        return ConnectionTestResult(ok=True)

    async def list_models(self, config: ConnectionConfig) -> list[ModelInfo]:
        """Modelos oferecidos pela conexão ``config``.

        Contrato: consulta curta, sem gastar tokens e sem a chave nas mensagens; falhas como
        ``ProviderError``. Padrão: lista vazia, e então a tarefa aceita qualquer nome de
        modelo.
        """
        return []
