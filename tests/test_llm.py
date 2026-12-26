"""Contrato comum de provedor de LLM: erros tipados, retry por tipo, registro, fachada,
reexportações de compatibilidade e bases cognitivas neutras. Nada aqui chama o CLI real."""
import asyncio
import re

import pytest

import app.config as app_config
import app.pipeline.agents.base as base
from app.models import LogLevel
from app.pipeline.agents import prompting, stream
from app.pipeline.llm import base as llm_base
from app.pipeline.llm import claude_cli, registry
from app.pipeline.llm.errors import (
    AuthError,
    NoCreditError,
    PermanentError,
    ProviderError,
    RateLimitError,
    TransientError,
)
from app.pipeline.retry import retry_agent_call
from tests.conftest import make_ctx

# Capturada no import, antes de os fixtures dublarem ``base.run_agent_async``.
REAL_FACADE = base.run_agent_async


# ── classificação do texto de erro do CLI ──
@pytest.mark.parametrize("detail, kind, retryable", [
    ("Error: rate limit reached", RateLimitError, True),
    ("rate_limit_error", RateLimitError, True),
    ("Too Many Requests", RateLimitError, True),
    ("quota exceeded", RateLimitError, True),
    ("Claude AI usage limit reached", RateLimitError, True),
    ('API Error: 529 {"type":"overloaded_error"}', TransientError, True),
    ("Overloaded", TransientError, True),
    ("Invalid API key · Please run /login", AuthError, False),
    ("Not logged in", AuthError, False),
    ("authentication_error", AuthError, False),
    ("Credit balance is too low", NoCreditError, False),
    ("boom", PermanentError, False),
    ("API Error: exceeded the output token maximum", PermanentError, False),
])
def test_classifica_o_erro_do_cli_pelo_tipo(detail, kind, retryable):
    err = claude_cli.classify_cli_error("msg", detail)
    assert type(err) is kind
    assert err.retryable is retryable
    assert str(err) == "msg"
    assert isinstance(err, RuntimeError) and isinstance(err, ProviderError)
    if kind is RateLimitError:
        assert err.retry_after is None


def test_rc_diferente_de_zero_vira_limite_temporario():
    with pytest.raises(RateLimitError) as err:
        claude_cli._result_from_stream(None, "Error: rate limit reached", "", 2)
    assert str(err.value).startswith("CLI do Claude falhou (rc=2)")


def test_resultado_com_erro_sem_saldo_vira_no_credit():
    with pytest.raises(NoCreditError) as err:
        claude_cli._result_from_stream(
            {"type": "result", "is_error": True, "result": "Credit balance is too low"}, "", "", 0)
    assert str(err.value) == "CLI do Claude retornou erro: Credit balance is too low"


def test_resultado_ausente_e_erro_definitivo():
    with pytest.raises(PermanentError) as err:
        claude_cli._result_from_stream(None, "", "", 0)
    assert str(err.value) == "resposta do CLI do Claude não é JSON válido"


def test_cli_ausente_e_erro_definitivo(monkeypatch, tmp_path):
    monkeypatch.setattr(claude_cli, "claude_cli_path", lambda: None)
    with pytest.raises(PermanentError, match="CLI do Claude não encontrado"):
        asyncio.run(claude_cli.run_agent_async("default", "s", "u", workspace=tmp_path))
    with pytest.raises(PermanentError, match="não existe mais"):
        asyncio.run(claude_cli.run_agent_async("default", "s", "u", workspace=None))


# ── retry_agent_call decide pelo tipo ──
def _factory(*outcomes):
    """Uma saída por chamada (a última se repete); exceções são lançadas."""
    calls = []

    async def factory():
        item = outcomes[min(len(calls), len(outcomes) - 1)]
        calls.append(item)
        if isinstance(item, BaseException):
            raise item
        return item
    return factory, calls


def _run_retry(factory, max_attempts=3, wait_s=0):
    retries = []
    result = asyncio.run(retry_agent_call(factory, max_attempts=max_attempts, wait_s=wait_s,
                                          on_retry=lambda a, m, w: retries.append((a, m, w))))
    return result, retries


def test_retry_repete_limite_temporario_ate_dar_certo():
    factory, calls = _factory(RateLimitError("limite"), RateLimitError("limite"), "ok")
    result, retries = _run_retry(factory, max_attempts=3, wait_s=0)
    assert result == "ok" and len(calls) == 3
    assert retries == [(1, 3, 0), (2, 3, 0)]


def test_retry_usa_a_espera_informada_pelo_erro():
    factory, calls = _factory(RateLimitError("limite", retry_after=0.01), "ok")
    result, retries = _run_retry(factory, max_attempts=3, wait_s=5)
    assert result == "ok" and len(calls) == 2
    assert retries == [(1, 3, 0.01)]


def test_retry_ignora_espera_negativa_e_usa_o_padrao():
    factory, calls = _factory(RateLimitError("limite", retry_after=-1), "ok")
    result, retries = _run_retry(factory, max_attempts=3, wait_s=0)
    assert result == "ok" and retries == [(1, 3, 0)]


def test_retry_repete_falha_passageira():
    factory, calls = _factory(TransientError("sobrecarga"), "ok")
    result, retries = _run_retry(factory, max_attempts=3, wait_s=0)
    assert result == "ok" and len(calls) == 2
    assert retries == [(1, 3, 0)]


@pytest.mark.parametrize("error", [
    AuthError("login ausente"),
    NoCreditError("sem saldo"),
    PermanentError("definitivo"),
    RuntimeError("a resposta não veio no formato JSON esperado"),
])
def test_retry_relanca_na_hora_o_que_nao_se_repete(error):
    factory, calls = _factory(error, "ok")
    retries = []
    with pytest.raises(type(error)) as raised:
        asyncio.run(retry_agent_call(factory, max_attempts=3, wait_s=0,
                                     on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert raised.value is error
    assert len(calls) == 1 and retries == []


def test_retry_desiste_depois_da_ultima_tentativa():
    factory, calls = _factory(RateLimitError("limite"))
    retries = []
    with pytest.raises(RateLimitError):
        asyncio.run(retry_agent_call(factory, max_attempts=2, wait_s=0,
                                     on_retry=lambda a, m, w: retries.append((a, m, w))))
    assert len(calls) == 2 and retries == [(1, 2, 0)]


# ── registro ──
def test_registro_devolve_o_provedor_do_claude(monkeypatch):
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", claude_cli.ClaudeCliProvider())
    provider = registry.get_provider("claude_cli")
    assert isinstance(provider, claude_cli.ClaudeCliProvider)
    assert provider.kind == "claude_cli"
    assert registry.get_provider() is provider
    assert registry.get_provider("  claude_cli  ") is provider
    assert registry.DEFAULT_CONNECTION == "claude_cli"


@pytest.mark.parametrize("kind", ["ollama", "", None])
def test_registro_com_tipo_desconhecido_para_com_erro_claro(kind):
    with pytest.raises(PermanentError, match="tipo de conexão desconhecido") as err:
        registry.get_provider(kind)
    assert "Disponíveis: claude_cli" in str(err.value)
    assert not err.value.retryable


def test_provedor_do_claude_repassa_o_pedido(monkeypatch, tmp_path):
    seen = {}

    async def fake_run(model, system_prompt, user_message, effort, workspace, on_activity):
        seen.update(model=model, system=system_prompt, user=user_message, effort=effort,
                    workspace=workspace, on_activity=on_activity)
        return llm_base.AgentResult("pronto", 4, 5)
    monkeypatch.setattr(claude_cli, "run_agent_async", fake_run)

    def cb(act):
        pass
    request = llm_base.AgentRequest(model="opus", system_prompt="s", user_message="u",
                                    effort="high", workspace=tmp_path)
    result = asyncio.run(claude_cli.ClaudeCliProvider().run(request, cb))
    assert seen == {"model": "opus", "system": "s", "user": "u", "effort": "high",
                    "workspace": tmp_path, "on_activity": cb}
    assert result.text == "pronto" and result.total_tokens == 9


# ── fachada e call_agent sobre o registro ──
class Recorder(llm_base.Provider):
    """Provedor gravador: guarda cada pedido e callback; lança ``errors`` na ordem."""

    kind = "gravador"

    def __init__(self, text="ok", errors=()):
        self.text = text
        self.errors = list(errors)
        self.requests = []
        self.callbacks = []

    async def run(self, request, on_activity=None):
        self.requests.append(request)
        self.callbacks.append(on_activity)
        if self.errors:
            raise self.errors.pop(0)
        return llm_base.AgentResult(self.text, 1, 2)


def test_fachada_monta_o_pedido_e_usa_o_registro(monkeypatch, tmp_path):
    recorder = Recorder()
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)

    def cb(act):
        pass
    result = asyncio.run(REAL_FACADE("opus", "s", "u", effort="high", workspace=tmp_path,
                                     on_activity=cb))
    (request,) = recorder.requests
    assert request == llm_base.AgentRequest(model="opus", system_prompt="s", user_message="u",
                                            effort="high", workspace=tmp_path)
    assert recorder.callbacks == [cb]
    assert result.text == "ok" and result.total_tokens == 3


def test_fachada_com_conexao_desconhecida_para_com_erro(tmp_path):
    with pytest.raises(PermanentError, match="tipo de conexão desconhecido"):
        asyncio.run(REAL_FACADE("opus", "s", "u", workspace=tmp_path, connection="ollama"))


def test_call_agent_usa_o_provedor_do_registro(monkeypatch, tmp_path):
    recorder = Recorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    ctx = make_ctx()
    ctx.workspace = tmp_path
    data = asyncio.run(prompting.call_agent(ctx, "s7", "coder", "prompt do coder"))
    assert data == {"a": 1}
    (request,) = recorder.requests
    assert request.user_message == "prompt do coder" and request.workspace == tmp_path
    assert request.model == ctx.task_input.model and request.effort == ctx.task_input.effort
    assert "você é o **coder**" in request.system_prompt.lower()
    assert recorder.callbacks == [None]
    assert ctx.run.tokens == 3


def test_call_agent_repete_limite_temporario_e_registra_aviso(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    recorder = Recorder(text='{"a": 1}', errors=[RateLimitError("limite")])
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    ctx = make_ctx()
    ctx.workspace = tmp_path
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    assert len(recorder.requests) == 2
    warns = [line for line in ctx.run.step("s7").logs
             if line.msg.startswith("Limite temporário ou falha passageira do provedor")]
    assert len(warns) == 1 and warns[0].level == LogLevel.WARN
    assert "(tentativa 1/3)" in warns[0].msg


# ── compatibilidade ──
def test_reexportacoes_mantem_a_identidade():
    assert stream.Activity is llm_base.Activity
    assert stream.StreamParser is claude_cli.StreamParser
    assert stream.parse_line is claude_cli.parse_line
    assert base.AgentResult is llm_base.AgentResult
    assert base.AgentRequest is llm_base.AgentRequest


# ── bases cognitivas neutras ──
@pytest.mark.parametrize("agent", ["analyst", "planner", "coder", "reviewer"])
def test_bases_cognitivas_nao_citam_ferramentas_do_claude(agent):
    text = (app_config.AGENTS_DIR / agent / "CLAUDE.md").read_text(encoding="utf-8")
    assert not re.search(r"\b(Read|Grep|Glob)\b", text)
    assert "ler arquivo" in text or "leitura de arquivo" in text
