"""Contrato comum dos provedores de LLM.

Pedido (``AgentRequest``), resultado (``AgentResult``), atividade ao vivo (``Activity``) e a
interface ``Provider``. Este módulo não conhece nenhum provedor específico: as etapas e o
prompting dependem só dele.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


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


@dataclass(frozen=True)
class AgentRequest:
    """Uma chamada de agente.

    ``system_prompt`` são as instruções do agente (a base cognitiva), ``user_message`` o
    conteúdo montado pela etapa e ``workspace`` a pasta do repositório clonado.
    """

    model: str
    system_prompt: str
    user_message: str
    effort: str = "medium"
    workspace: Optional[Path] = None


class Provider(ABC):
    """Provedor de LLM. ``kind`` é o tipo de conexão que ele atende (ex.: ``claude_cli``)."""

    kind: str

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
          (``app/pipeline/llm/errors.py``).
        """
