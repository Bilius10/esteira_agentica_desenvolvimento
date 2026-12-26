"""Conexões de LLM: regras de cadastro, edição, remoção, teste, lista de modelos, cópia para
as tarefas e migração inicial.

* Só os tipos com provedor nesta versão podem ser cadastrados (``registry.available_kinds``).
* A chave só entra: vai para o keystore (``app/processes/keystore.py``) e nunca volta nas
  respostas, que trazem só ``has_key`` e os 4 últimos caracteres (``public``). Editar sem
  chave (ou com chave em branco) mantém a atual.
* A chave com espaço, caractere de controle ou caractere fora do ASCII imprimível é recusada
  com 422 em todos os tipos, no cadastro e na edição, antes de gravar qualquer coisa. A
  mensagem nunca repete a chave.
* O resultado do último teste é limpo quando uma chave nova é gravada ou o endereço muda
  (a conexão nova ainda não foi testada); mudar só o nome mantém o resultado.
* O teste rápido (``test``) chama ``Provider.test_connection`` com tempo limite e traduz as
  falhas para português (``reason_for``); o resultado fica gravado na conexão. Por defesa, a
  chave é trocada por ``****`` na mensagem antes do corte em ``_MESSAGE_MAX``.
* A remoção é recusada (409) enquanto uma tarefa não concluída ou um repositório usa a
  conexão. Ao remover, o arquivo de chave dela é apagado antes da linha do banco: se ele não
  puder ser apagado, a remoção responde erro (500) e a conexão é mantida.
* ``snapshot`` devolve a cópia do nome e do tipo gravada na tarefa.

Nunca registra em log o corpo das requisições nem a chave.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Optional

from pydantic import SecretStr

from app import database
from app.models import ConnectionCreateRequest, ConnectionUpdateRequest
from app.pipeline.llm import registry
from app.pipeline.llm.base import ConnectionConfig
from app.pipeline.llm.errors import (
    AuthError,
    NoCreditError,
    ProviderError,
    RateLimitError,
    TransientError,
)
from app.pipeline.llm.transport import is_valid_secret
from app.processes import keystore

logger = logging.getLogger("esteira")

INITIAL_NAME = "Claude (CLI)"
_INITIAL_KIND = "claude_cli"

# Tempo máximo (s) do teste rápido e da lista de modelos.
_TEST_TIMEOUT_S = 20
_MESSAGE_MAX = 300
_MASK = "****"

_NOT_FOUND = "Conexão não encontrada."
_NOT_FOUND_CHOOSE = "Conexão não encontrada: escolha uma conexão da lista."
_KEY_NOT_SAVED = "Não foi possível gravar a chave da conexão."
_KEY_NOT_DELETED = "Não foi possível apagar a chave da conexão; a conexão foi mantida."
_KEY_NOT_READ = "não foi possível ler a chave da conexão"
_KEY_INVALID = ("A chave tem caracteres inválidos (espaço, quebra de linha, acento ou caractere "
                "de controle). Cole a chave de novo, sem espaços.")
_EMPTY_SNAPSHOT = {"connection_name": "", "connection_kind": ""}


class ConnectionsError(Exception):
    """Falha de uma operação com conexão, com o status HTTP correspondente."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


# ──────────────────────────── leitura ────────────────────────────
def _valid_uuid(value: Any) -> bool:
    """``value`` é um uuid na forma canônica (o mesmo formato aceito pelo keystore)?"""
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return str(parsed) == value.lower()


def _kind_label(kind: str) -> str:
    meta = registry.CONNECTION_KINDS.get(kind)
    return meta["label"] if meta else kind


def public(row: dict) -> dict:
    """Conexão como devolvida pela API: sem a chave, só ``has_key`` e ``key_suffix``."""
    connection_id = row["id"]
    try:
        has_key = keystore.has_key(connection_id)
        key_suffix = keystore.suffix(connection_id) if has_key else ""
    except keystore.KeyStoreError:
        has_key, key_suffix = False, ""
    return {
        "id": connection_id,
        "kind": row["kind"],
        "kind_label": _kind_label(row["kind"]),
        "name": row["name"],
        "base_url": row.get("base_url") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "last_test": {
            "at": row.get("last_test_at"),
            "ok": row.get("last_test_ok"),
            "message": row.get("last_test_message") or "",
        },
        "has_key": has_key,
        "key_suffix": key_suffix,
    }


def _get_row(connection_id: str) -> dict:
    """Linha da conexão; 404 para id fora do formato uuid ou inexistente."""
    if not _valid_uuid(connection_id):
        raise ConnectionsError(404, _NOT_FOUND)
    row = database.get_connection(connection_id)
    if row is None:
        raise ConnectionsError(404, _NOT_FOUND)
    return row


def list_all() -> list[dict]:
    """Todas as conexões, em ordem alfabética, sem as chaves."""
    return [public(row) for row in database.list_connections()]


def get(connection_id: str) -> dict:
    """Uma conexão, sem a chave; 404 se não existir."""
    return public(_get_row(connection_id))


def available_kinds() -> list[dict]:
    """Tipos que podem ser cadastrados nesta versão."""
    return registry.available_kinds()


# ──────────────────────────── validações ────────────────────────────
def _kind_meta(kind: str) -> dict:
    meta = registry.CONNECTION_KINDS.get(kind)
    if meta is None:
        raise ConnectionsError(422, "Tipo de conexão desconhecido.")
    if not registry.is_available(kind):
        raise ConnectionsError(422, f"O tipo {meta['label']} ainda não está disponível nesta versão.")
    return meta


def _clean_name(name: Optional[str]) -> str:
    cleaned = (name or "").strip()
    if not cleaned:
        raise ConnectionsError(422, "Informe o nome da conexão.")
    return cleaned


def _clean_base_url(meta: dict, base_url: Optional[str]) -> str:
    url = (base_url or "").strip()
    if not meta.get("uses_base_url"):
        if url:
            raise ConnectionsError(422, f"O tipo {meta['label']} não usa endereço.")
        return ""
    if not url.lower().startswith(("http://", "https://")):
        raise ConnectionsError(422, "Informe um endereço que comece com http:// ou https://.")
    return url


def _secret(value: Optional[SecretStr]) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def _check_key(key: str) -> None:
    """422 se a chave (já sem os espaços das pontas) tem caractere inválido.

    A string vazia passa: ela continua significando "sem chave" ou "manter a atual". A
    mensagem nunca leva a chave nem um pedaço dela.
    """
    if key and not is_valid_secret(key):
        raise ConnectionsError(422, _KEY_INVALID)


def _save_key(connection_id: str, key: str) -> None:
    try:
        keystore.save(connection_id, key)
    except keystore.KeyStoreError:
        raise ConnectionsError(500, _KEY_NOT_SAVED) from None


# ──────────────────────────── cadastro e edição ────────────────────────────
def create(req: ConnectionCreateRequest) -> dict:
    """Cadastra a conexão e, se veio chave, grava no keystore. Devolve ``public``.

    A chave com caractere inválido é recusada (422) antes de criar a conexão: nada é gravado.
    """
    kind = (req.kind or "").strip()
    meta = _kind_meta(kind)
    name = _clean_name(req.name)
    base_url = _clean_base_url(meta, req.base_url)
    key = _secret(req.api_key)
    _check_key(key)
    connection_id = str(uuid.uuid4())
    database.create_connection({"id": connection_id, "kind": kind, "name": name,
                                "base_url": base_url})
    if key:
        try:
            keystore.save(connection_id, key)
        except keystore.KeyStoreError:
            database.delete_connection(connection_id)
            raise ConnectionsError(500, _KEY_NOT_SAVED) from None
    return public(_get_row(connection_id))


def update(connection_id: str, req: ConnectionUpdateRequest) -> dict:
    """Edita nome, endereço e chave. Campo ausente mantém o valor; o tipo não muda.

    Uma chave nova (não vazia) ou um endereço diferente do atual ainda não foram testados:
    nesses casos o resultado do último teste (``last_test_*``) é limpo. Mudar só o nome, ou
    mandar o mesmo endereço sem chave nova, mantém o resultado. A chave com caractere inválido
    é recusada (422) antes de gravar: a chave, o nome e o resultado do teste atuais ficam.
    """
    row = _get_row(connection_id)
    meta = registry.CONNECTION_KINDS.get(row["kind"]) or {
        "label": row["kind"], "uses_base_url": bool(row.get("base_url"))}
    data: dict[str, Any] = {}
    if req.name is not None:
        data["name"] = _clean_name(req.name)
    if req.base_url is not None:
        data["base_url"] = _clean_base_url(meta, req.base_url)
    key = _secret(req.api_key)
    _check_key(key)
    reset = bool(key) or ("base_url" in data and data["base_url"] != (row.get("base_url") or ""))
    if key:
        _save_key(connection_id, key)
    updated = database.update_connection(connection_id, data, reset_test=reset)
    if updated is None:
        raise ConnectionsError(404, _NOT_FOUND)
    return public(updated)


def remove(connection_id: str) -> None:
    """Remove a conexão; recusa (409) enquanto tarefas não concluídas ou repositórios a usam.

    O arquivo de chave é apagado antes da linha do banco. Se ele não puder ser apagado,
    responde 500 e a conexão é mantida, sem deixar uma chave órfã em disco. Nada da chave é
    registrado em log.
    """
    row = _get_row(connection_id)
    usage = database.connection_usage(connection_id)
    if usage["runs"] or usage["repos"]:
        parts = []
        if usage["runs"]:
            parts.append("tarefas: " + ", ".join(
                f"'{run['title']}' ({run['id']})" for run in usage["runs"]))
        if usage["repos"]:
            parts.append("repositórios: " + ", ".join(repo["full_name"] for repo in usage["repos"]))
        raise ConnectionsError(
            409,
            f"A conexão {row['name']} está em uso e não pode ser removida "
            f"({'; '.join(parts)}). Troque a conexão delas antes de remover.",
        )
    try:
        keystore.delete(connection_id)
    except keystore.KeyStoreError:
        raise ConnectionsError(500, _KEY_NOT_DELETED) from None
    database.delete_connection(connection_id)


# ──────────────────────────── teste e modelos ────────────────────────────
def _config(row: dict) -> ConnectionConfig:
    """Configuração entregue ao provedor, com a chave lida do keystore."""
    return ConnectionConfig(kind=row["kind"], base_url=row.get("base_url") or "",
                            api_key=keystore.load(row["id"]))


def connection_config(connection_id: Optional[str]) -> Optional[ConnectionConfig]:
    """Configuração da conexão de uma tarefa, com a chave lida do keystore.

    Usada pela execução das tarefas para levar a conexão até ``Provider.run``. Sem id, com id
    fora do formato uuid ou com conexão inexistente, devolve ``None``. Sem chave cadastrada,
    ``api_key`` fica ``None``. Uma falha ao ler a chave vira ``AuthError``. A chave nunca vai
    para log nem para mensagem.
    """
    if not connection_id or not _valid_uuid(connection_id):
        return None
    row = database.get_connection(connection_id)
    if row is None:
        return None
    try:
        return _config(row)
    except keystore.KeyStoreError:
        raise AuthError(_KEY_NOT_READ) from None


def reason_for(exc: BaseException) -> str:
    """Motivo em português de uma falha do provedor."""
    if isinstance(exc, AuthError):
        return "Chave inválida ou sem login."
    if isinstance(exc, NoCreditError):
        return "Conta sem saldo."
    if isinstance(exc, (TransientError, RateLimitError, TimeoutError, asyncio.TimeoutError)):
        return "Servidor fora do ar ou sem resposta."
    return "Falha ao testar a conexão."


def _mask(text: str, key: Optional[str]) -> str:
    """Por defesa, troca a chave por ``****`` se ela aparecer na mensagem e corta o texto.

    A troca é feita no texto inteiro antes do corte em ``_MESSAGE_MAX``: se a chave estivesse
    em cima do corte, sobraria um pedaço dela que já não seria igual à chave.
    """
    text = text or ""
    if key:
        text = text.replace(key, _MASK)
    return text[:_MESSAGE_MAX]


def _log_unexpected(action: str, connection_id: str, exc: BaseException) -> None:
    """Registra só o tipo de uma falha inesperada (nunca a mensagem, que poderia ter a chave)."""
    if not isinstance(exc, (ProviderError, TimeoutError, asyncio.TimeoutError)):
        logger.warning("falha inesperada ao %s da conexão %s: %s",
                       action, connection_id, type(exc).__name__)


async def test(connection_id: str) -> dict:
    """Teste rápido da conexão. Grava o resultado e devolve ``{ok, message, connection}``."""
    row = _get_row(connection_id)
    key: Optional[str] = None
    try:
        config = _config(row)
        key = config.api_key
        provider = registry.get_provider(row["kind"])
        result = await asyncio.wait_for(provider.test_connection(config), timeout=_TEST_TIMEOUT_S)
        ok = bool(result.ok)
        message = (result.message or "") if ok else (result.message or "Falha ao testar a conexão.")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        ok, message = False, reason_for(exc)
        _log_unexpected("testar", connection_id, exc)
    message = _mask(message, key)
    database.set_connection_test(connection_id, time.time(), ok, message)
    return {"ok": ok, "message": message, "connection": public(_get_row(connection_id))}


async def models(connection_id: str) -> dict:
    """Modelos da conexão: ``{models: [...], free_text}``; ``free_text`` quando a lista é vazia."""
    row = _get_row(connection_id)
    key: Optional[str] = None
    try:
        config = _config(row)
        key = config.api_key
        provider = registry.get_provider(row["kind"])
        items = await asyncio.wait_for(provider.list_models(config), timeout=_TEST_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log_unexpected("listar os modelos", connection_id, exc)
        raise ConnectionsError(502, _mask(reason_for(exc), key)) from None
    listed = [
        {"name": item.name, "context_window": item.context_window,
         "max_output_tokens": item.max_output_tokens}
        for item in items or []
    ]
    return {"models": listed, "free_text": not listed}


# ──────────────────────────── vínculo das tarefas ────────────────────────────
def snapshot(connection_id: Optional[str], strict: bool = True) -> dict:
    """Cópia do nome e do tipo da conexão para a tarefa.

    Sem id, devolve campos vazios. Com um id que não existe, ``strict`` responde 422 e o
    modo não estrito devolve campos vazios.
    """
    if not connection_id:
        return dict(_EMPTY_SNAPSHOT)
    row = database.get_connection(connection_id) if _valid_uuid(connection_id) else None
    if row is None:
        if strict:
            raise ConnectionsError(422, _NOT_FOUND_CHOOSE)
        return dict(_EMPTY_SNAPSHOT)
    return {"connection_name": row["name"], "connection_kind": row["kind"]}


def validate_id(connection_id: str) -> None:
    """422 se a conexão não existir."""
    if not _valid_uuid(connection_id) or database.get_connection(connection_id) is None:
        raise ConnectionsError(422, _NOT_FOUND_CHOOSE)


# ──────────────────────────── migração ────────────────────────────
def migrate_initial() -> Optional[dict]:
    """Cria uma única vez a conexão 'Claude (CLI)' numa instalação antiga e vincula tudo a ela."""
    created = database.migrate_initial_connection(str(uuid.uuid4()), INITIAL_NAME, _INITIAL_KIND)
    if created is not None:
        logger.info("conexão inicial '%s' criada e vinculada às tarefas e repositórios existentes",
                    created["name"])
    return created
