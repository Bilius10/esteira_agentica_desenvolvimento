"""Contrato comum de provedor de LLM: erros tipados, retry por tipo, registro, fachada,
reexportações de compatibilidade, bases cognitivas neutras, teste da conexão e lista de
modelos. Nada aqui chama o CLI real."""
import asyncio
import logging
import os
import re
import uuid
from pathlib import Path

import pytest

import app.config as app_config
import app.pipeline.agents.base as base
from app import database
from app.models import LogLevel
from app.pipeline.agents import prompting, stream
from app.pipeline.llm import anthropic_api, claude_cli, registry
from app.pipeline.llm import base as llm_base
from app.pipeline.llm.errors import (
    AgentStuckError,
    AuthError,
    ContextFullError,
    FormatNotDeliveredError,
    IncompleteResponseError,
    NoCreditError,
    PermanentError,
    ProviderError,
    RateLimitError,
    RefusalError,
    TransientError,
)
from app.pipeline.retry import retry_agent_call
from app.processes import connections, keystore
from tests.conftest import connection_fields, make_ctx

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
    assert "Disponíveis: anthropic_api, claude_cli" in str(err.value)
    assert not err.value.retryable


def test_registro_lista_so_os_tipos_com_provedor():
    assert set(registry.CONNECTION_KINDS) == {"claude_cli", "codex_cli", "anthropic_api",
                                              "openai_api", "gemini_api", "ollama"}
    assert registry.CONNECTION_KINDS["ollama"] == {"label": "Ollama", "uses_base_url": True}
    assert registry.available_kinds() == [
        {"kind": "claude_cli", "label": "Claude (CLI)", "uses_base_url": False},
        {"kind": "anthropic_api", "label": "Anthropic (API)", "uses_base_url": False}]
    assert registry.is_available("claude_cli") and registry.is_available(" claude_cli ")
    assert registry.is_available("anthropic_api")
    assert not registry.is_available("openai_api") and not registry.is_available("xpto")
    assert not registry.is_available("") and not registry.is_available(None)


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


def test_claude_cli_continua_com_o_retry_do_call_agent(monkeypatch, tmp_path):
    assert claude_cli.ClaudeCliProvider.handles_retries is False
    assert llm_base.Provider.handles_retries is False
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    outcomes = [RateLimitError("limite").add_usage(1, 1), llm_base.AgentResult('{"a": 1}', 4, 5)]
    requests = []

    async def fake_run(model, system_prompt, user_message, effort, workspace, on_activity):
        requests.append(user_message)
        item = outcomes.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
    monkeypatch.setattr(claude_cli, "run_agent_async", fake_run)
    provider = claude_cli.ClaudeCliProvider()
    runs = []
    original = provider.run

    async def counted(request, on_activity=None):
        runs.append(request)
        return await original(request, on_activity)
    monkeypatch.setattr(provider, "run", counted)
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", provider)
    ctx = make_ctx()
    ctx.workspace = tmp_path
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    assert len(runs) == 2 and requests == ["p", "p"]
    assert all(request.on_retry is None for request in runs)
    warns = [line for line in ctx.run.step("s7").logs
             if line.msg.startswith("Limite temporário ou falha passageira do provedor")]
    assert len(warns) == 1 and warns[0].level == LogLevel.WARN
    assert "(tentativa 1/3)" in warns[0].msg
    assert ctx.run.tokens == 11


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


# ── correção de formato no call_agent ──
def _ctx(tmp_path):
    ctx = make_ctx()
    ctx.workspace = tmp_path
    return ctx


def _corrections(ctx, step_id="s7"):
    return [line for line in ctx.run.step(step_id).logs
            if line.msg.startswith("Resposta fora do formato")]


def _cli_answers(monkeypatch, *texts):
    """Claude por CLI no registro, com ``run_agent_async`` dublado: um texto por chamada."""
    queue = list(texts)
    seen = []

    async def fake_run(model, system_prompt, user_message, effort, workspace, on_activity):
        seen.append(user_message)
        text = queue.pop(0) if len(queue) > 1 else queue[0]
        return llm_base.AgentResult(text, 4, 5)
    monkeypatch.setattr(claude_cli, "run_agent_async", fake_run)
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", claude_cli.ClaudeCliProvider())
    return seen


def test_claude_cli_corrige_o_formato_numa_chamada_nova(monkeypatch, tmp_path):
    seen = _cli_answers(monkeypatch, "sem json", '{"a": 1}')
    ctx = _ctx(tmp_path)
    data = asyncio.run(prompting.call_agent(ctx, "s7", "coder", "prompt original"))
    assert data == {"a": 1}
    assert len(seen) == 2 and seen[0] == "prompt original"
    second = seen[1]
    assert second.startswith("prompt original")
    assert "sem json" in second
    assert "a resposta não veio no formato JSON esperado" in second
    assert "Correção de formato (tentativa 1 de 2)" in second
    (warn,) = _corrections(ctx)
    assert warn.level == LogLevel.WARN and "(1/2)" in warn.msg
    assert ctx.run.tokens == 18


def test_validador_da_etapa_pede_correcao(monkeypatch, tmp_path):
    recorder = Recorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    seen = []

    def validate(data):
        seen.append(data)
        if len(seen) == 1:
            raise ValueError("faltou o campo b")
        return data
    ctx = _ctx(tmp_path)
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p", validate=validate)) == {"a": 1}
    assert len(recorder.requests) == 2
    assert "faltou o campo b" in recorder.requests[1].user_message
    assert recorder.requests[1].format_check is None
    assert len(_corrections(ctx)) == 1


def test_formato_nao_entregue_sugere_outro_modelo_e_soma_os_tokens(monkeypatch, tmp_path):
    recorder = Recorder(text="sem json")
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    ctx = _ctx(tmp_path)
    with pytest.raises(FormatNotDeliveredError) as err:
        asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p"))
    assert "outro modelo" in str(err.value) and not err.value.retryable
    assert len(recorder.requests) == 3
    assert len(_corrections(ctx)) == 2
    assert ctx.run.tokens == 9


def test_erro_de_validacao_aparece_escapado_no_log(monkeypatch, tmp_path):
    recorder = Recorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)

    def validate(data):
        raise ValueError("campo <b>x</b> inválido")
    ctx = _ctx(tmp_path)
    with pytest.raises(FormatNotDeliveredError):
        asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p", validate=validate))
    msgs = [line.msg for line in _corrections(ctx)]
    assert len(msgs) == 2
    assert all("&lt;b&gt;x&lt;/b&gt;" in m and "<b>" not in m for m in msgs)


def test_erro_de_provedor_no_validador_sobe_sem_correcao(monkeypatch, tmp_path):
    recorder = Recorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)

    def validate(data):
        raise AuthError("login ausente")
    ctx = _ctx(tmp_path)
    with pytest.raises(AuthError):
        asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p", validate=validate))
    assert len(recorder.requests) == 1 and _corrections(ctx) == []


# ── tokens ──
def test_tokens_de_cache_contam_na_entrada():
    result = claude_cli._result_from_stream(
        {"type": "result", "subtype": "success", "result": "x",
         "usage": {"input_tokens": 3, "cache_read_input_tokens": 40,
                   "cache_creation_input_tokens": 500, "output_tokens": 7}}, "", "", 0)
    assert (result.input_tokens, result.output_tokens) == (543, 7)
    real = claude_cli._result_from_stream(
        {"type": "result", "subtype": "success", "result": "x",
         "usage": {"input_tokens": 2, "cache_creation_input_tokens": 2336,
                   "cache_read_input_tokens": 649, "output_tokens": 5}}, "", "", 0)
    assert real.input_tokens == 2987 and real.output_tokens == 5


def test_erro_do_cli_leva_os_tokens_gastos():
    usage = {"input_tokens": 2, "cache_read_input_tokens": 3,
             "cache_creation_input_tokens": 10, "output_tokens": 4}
    with pytest.raises(NoCreditError) as err:
        claude_cli._result_from_stream(
            {"type": "result", "is_error": True, "result": "Credit balance is too low",
             "usage": usage}, "", "", 0)
    assert (err.value.input_tokens, err.value.output_tokens) == (15, 4)
    assert str(err.value) == "CLI do Claude retornou erro: Credit balance is too low"
    with pytest.raises(RateLimitError) as err:
        claude_cli._result_from_stream({"type": "result", "result": "rate limit", "usage": usage},
                                       "", "", 1)
    assert (err.value.input_tokens, err.value.output_tokens) == (15, 4)


def test_tokens_de_uma_chamada_que_falhou_no_meio_sao_somados(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    recorder = Recorder(text='{"a": 1}', errors=[RateLimitError("x").add_usage(5, 6)])
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    ctx = _ctx(tmp_path)
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    assert ctx.run.tokens == 14


def test_add_usage_acumula_e_devolve_o_proprio_erro():
    err = TransientError("x")
    assert (err.input_tokens, err.output_tokens) == (0, 0)
    assert err.add_usage(1, 2) is err
    err.add_usage(3, -5)
    assert (err.input_tokens, err.output_tokens) == (4, 2)
    assert (ProviderError.input_tokens, ProviderError.output_tokens) == (0, 0)
    limited = RateLimitError("y", retry_after=3).add_usage(1, 1)
    assert limited.retry_after == 3 and limited.input_tokens == 1


@pytest.mark.parametrize("kind", [ContextFullError, FormatNotDeliveredError, AgentStuckError,
                                  RefusalError, IncompleteResponseError])
def test_erros_novos_sao_definitivos(kind):
    err = kind("msg")
    assert isinstance(err, PermanentError) and isinstance(err, ProviderError)
    assert err.retryable is False and str(err) == "msg"


def test_pedido_com_checagem_de_formato_continua_igual(tmp_path):
    plain = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                  workspace=tmp_path)
    checked = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                    workspace=tmp_path, format_check=lambda text: text,
                                    on_format_correction=lambda n, error: None)
    assert checked == plain
    assert "format_check" not in repr(checked) and "on_format_correction" not in repr(checked)


def test_pedido_com_on_retry_continua_igual():
    # Caminho fixo: o da fixture tmp_path leva o nome do teste (com "on_retry") e sujaria o repr.
    workspace = Path("/repo")
    plain = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                  workspace=workspace)
    with_retry = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                       workspace=workspace, on_retry=lambda a, m, w: None)
    assert with_retry == plain
    assert repr(with_retry) == repr(plain)
    assert "on_retry" not in repr(with_retry)
    assert plain.on_retry is None


def test_pedido_com_on_warning_continua_igual():
    # Caminho fixo: o da fixture tmp_path leva o nome do teste (com "on_warning").
    workspace = Path("/repo")
    plain = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                  workspace=workspace)
    with_warning = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                         workspace=workspace, on_warning=lambda message: None)
    assert with_warning == plain
    assert repr(with_warning) == repr(plain)
    assert "on_warning" not in repr(with_warning)
    assert plain.on_warning is None


class WarningRecorder(Recorder):
    """Gravador que manda um aviso pela etapa (``request.on_warning``) antes de responder."""

    async def run(self, request, on_activity=None):
        request.on_warning("esforço <max> reduzido")
        return await super().run(request, on_activity)


class SameConversationWarningRecorder(WarningRecorder):
    """O mesmo gravador, corrigindo o formato na mesma conversa (pedido refeito por replace)."""

    handles_format_correction = True


@pytest.mark.parametrize("recorder_class", [WarningRecorder, SameConversationWarningRecorder])
def test_call_agent_leva_os_avisos_do_provedor_ao_log_da_etapa(monkeypatch, tmp_path,
                                                              recorder_class):
    recorder = recorder_class(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    ctx = _ctx(tmp_path)
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    (request,) = recorder.requests
    assert callable(request.on_warning)
    warns = [line for line in ctx.run.step("s7").logs if line.level == LogLevel.WARN]
    assert len(warns) == 1
    assert warns[0].msg == prompting.esc("esforço <max> reduzido")
    assert "&lt;max&gt;" in warns[0].msg and "<max>" not in warns[0].msg


def test_claude_cli_nao_corrige_na_mesma_conversa():
    assert claude_cli.ClaudeCliProvider.handles_format_correction is False
    assert llm_base.Provider.handles_format_correction is False


# ── conexões: operações padrão do Provider ──
def test_provedor_sem_operacoes_novas_usa_os_padroes():
    config = llm_base.ConnectionConfig("gravador", api_key="sk-segredo")
    assert asyncio.run(Recorder().test_connection(config)) == llm_base.ConnectionTestResult(True, "")
    assert asyncio.run(Recorder().list_models(config)) == []
    assert "sk-segredo" not in repr(config)
    assert config == llm_base.ConnectionConfig("gravador")


# ── teste da conexão do claude_cli (sem gastar tokens) ──
EMAIL = "pessoa@exemplo.com"
ORG = "Organizacao Secreta"


def _fake_cli(tmp_path, body):
    """Script que faz as vezes do CLI: registra os argv recebidos e roda ``body``."""
    log = tmp_path / "argv.log"
    script = tmp_path / "claude"
    script.write_text("#!/bin/sh\n" + f'echo "$@" >> "{log}"\n' + body + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script, log


def _case_cli(tmp_path, auth_body):
    """CLI dublado que responde ``--version`` e roda ``auth_body`` em ``claude auth ...``."""
    body = (
        'case "$1" in\n'
        '--version) echo "2.1.0 (Claude Code)";;\n'
        "auth)\n"
        + auth_body + "\n"
        ";;\n"
        "esac"
    )
    return _fake_cli(tmp_path, body)


def _test_cli(monkeypatch, script, markers):
    monkeypatch.setattr(claude_cli, "claude_cli_path", lambda: str(script))
    monkeypatch.setattr(claude_cli, "_LOGIN_MARKERS", tuple(markers))
    config = llm_base.ConnectionConfig("claude_cli")
    return asyncio.run(claude_cli.ClaudeCliProvider().test_connection(config))


def _assert_never_prompted(log):
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines and all(line in {"--version", "auth status"} for line in lines)
    assert not any("-p" in line.split() for line in lines)


def _assert_asked_auth_status(log):
    assert "auth status" in log.read_text(encoding="utf-8").splitlines()


def test_claude_cli_nao_instalado(monkeypatch):
    monkeypatch.setattr(claude_cli, "claude_cli_path", lambda: None)
    result = asyncio.run(claude_cli.ClaudeCliProvider().test_connection(
        llm_base.ConnectionConfig("claude_cli")))
    assert result.ok is False and "CLI do Claude não instalado" in result.message


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_antigo_sem_auth_status_usa_a_heuristica(monkeypatch, tmp_path):
    """CLI antigo: ``auth status`` não existe (sem o JSON), então vale a heurística."""
    script, log = _case_cli(tmp_path, "echo \"error: unknown command 'auth'\" >&2; exit 1")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    missing = tmp_path / "nao-existe.json"
    result = _test_cli(monkeypatch, script, [missing])
    assert result.ok is False and "sem login" in result.message

    marker = tmp_path / ".credentials.json"
    marker.write_text("{}", encoding="utf-8")
    assert _test_cli(monkeypatch, script, [missing, marker]) == llm_base.ConnectionTestResult(True, "")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    assert _test_cli(monkeypatch, script, [missing]).ok is True
    _assert_never_prompted(log)
    _assert_asked_auth_status(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_logged_in_false_reprova_mesmo_com_claude_json(monkeypatch, tmp_path):
    script, log = _case_cli(tmp_path, "echo '{\"loggedIn\": false, \"authMethod\": \"none\"}'; exit 1")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    claude_json = tmp_path / ".claude.json"
    claude_json.write_text("{}", encoding="utf-8")
    result = _test_cli(monkeypatch, script, [claude_json])
    assert result == llm_base.ConnectionTestResult(False, claude_cli._NO_LOGIN)
    _assert_never_prompted(log)
    _assert_asked_auth_status(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_logged_in_false_nao_expoe_email_nem_organizacao(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    script, log = _case_cli(
        tmp_path,
        f"echo '{{\"loggedIn\": false, \"email\": \"{EMAIL}\", \"orgName\": \"{ORG}\"}}'; exit 1",
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")      # não salva: loggedIn decide
    result = _test_cli(monkeypatch, script, [])
    assert result == llm_base.ConnectionTestResult(False, claude_cli._NO_LOGIN)
    for secret in (EMAIL, ORG):
        assert secret not in result.message and secret not in repr(result)
        assert secret not in caplog.text
    _assert_never_prompted(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_logged_in_true_aprova_sem_expor_email_nem_organizacao(
        monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    auth_body = (
        "cat <<'EOF'\n"
        "{\n"
        '  "loggedIn": true,\n'
        '  "authMethod": "claude.ai",\n'
        f'  "email": "{EMAIL}",\n'
        f'  "orgName": "{ORG}"\n'
        "}\n"
        "EOF\n"
        'echo "aviso: versão nova disponível" >&2\n'
        "exit 0"
    )
    script, log = _case_cli(tmp_path, auth_body)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    result = _test_cli(monkeypatch, script, [tmp_path / "nao-existe.json"])
    assert result == llm_base.ConnectionTestResult(True, "")
    for secret in (EMAIL, ORG):
        assert secret not in repr(result) and secret not in result.message
        assert secret not in caplog.text
    _assert_never_prompted(log)
    _assert_asked_auth_status(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_logged_in_com_tipo_errado_cai_na_heuristica(monkeypatch, tmp_path):
    script, log = _case_cli(tmp_path, "echo '{\"loggedIn\": \"true\"}'; exit 0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    missing = tmp_path / "nao-existe.json"
    result = _test_cli(monkeypatch, script, [missing])
    assert result == llm_base.ConnectionTestResult(False, claude_cli._NO_LOGIN)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    assert _test_cli(monkeypatch, script, [missing]) == llm_base.ConnectionTestResult(True, "")
    _assert_never_prompted(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_auth_status_que_nao_responde_a_tempo(monkeypatch, tmp_path):
    script, log = _case_cli(tmp_path, "exec sleep 30")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")      # a heurística não pode aprovar
    monkeypatch.setattr(claude_cli, "_TEST_TIMEOUT_S", 0.3)
    result = _test_cli(monkeypatch, script, [])
    assert result == llm_base.ConnectionTestResult(False, claude_cli._NO_ANSWER)
    _assert_never_prompted(log)
    _assert_asked_auth_status(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_com_codigo_de_erro(monkeypatch, tmp_path):
    script, log = _fake_cli(tmp_path, "exit 1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    result = _test_cli(monkeypatch, script, [])
    assert result.ok is False and "código 1" in result.message
    _assert_never_prompted(log)


@pytest.mark.skipif(os.name == "nt", reason="script de shell")
def test_claude_cli_que_nao_responde_a_tempo(monkeypatch, tmp_path):
    script, log = _fake_cli(tmp_path, "exec sleep 30")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-x")
    monkeypatch.setattr(claude_cli, "_TEST_TIMEOUT_S", 0.3)
    result = _test_cli(monkeypatch, script, [])
    assert result.ok is False and "não respondeu a tempo" in result.message
    _assert_never_prompted(log)


def test_logged_in_le_so_o_campo_booleano():
    assert claude_cli._logged_in(b'{"loggedIn": true}') is True
    assert claude_cli._logged_in(b'aviso\n{"loggedIn": false}\nfim') is False
    assert claude_cli._logged_in(b'{"loggedIn": "true"}') is None
    assert claude_cli._logged_in(b'{"loggedIn": 1}') is None
    assert claude_cli._logged_in(b"[true]") is None
    assert claude_cli._logged_in(b"error: unknown command 'auth'") is None
    assert claude_cli._logged_in(b"") is None
    assert claude_cli._logged_in(b"\xff{") is None


def test_claude_cli_lista_modelos_fixos():
    models = asyncio.run(claude_cli.ClaudeCliProvider().list_models(
        llm_base.ConnectionConfig("claude_cli")))
    assert [m.name for m in models] == ["default", "opus", "sonnet", "haiku"]
    assert all(m.context_window is None and m.max_output_tokens is None for m in models)


# ── call_agent escolhe o provedor pelo tipo da conexão ──
def test_call_agent_usa_o_provedor_do_tipo_da_conexao(monkeypatch, tmp_path):
    gravador = Recorder(text='{"a": 1}')
    padrao = Recorder(text='{"b": 2}')
    monkeypatch.setitem(registry._PROVIDERS, "gravador", gravador)
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", padrao)
    ctx = _ctx(tmp_path)
    ctx.task_input = ctx.task_input.model_copy(update={"connection_kind": "gravador"})
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    assert len(gravador.requests) == 1 and padrao.requests == []

    old = make_ctx(connection=False)
    old.workspace = tmp_path
    assert old.task_input.connection_kind == ""
    assert asyncio.run(prompting.call_agent(old, "s7", "coder", "p")) == {"b": 2}
    assert len(padrao.requests) == 1 and len(gravador.requests) == 1


# ── provedor anthropic_api e a conexão da tarefa até Provider.run ──
CONNECTION_KEY = "sk-ant-teste-SEGREDO-9876"


def _anthropic_connection():
    """Conexão anthropic_api gravada no banco, com a chave no keystore do teste."""
    connection = database.create_connection({"id": str(uuid.uuid4()), "kind": "anthropic_api",
                                             "name": "Anthropic", "base_url": ""})
    keystore.save(connection["id"], CONNECTION_KEY)
    return connection


class LoopRecorder(Recorder):
    """Gravador que, como o loop do harness, corrige o formato e repete por conta própria."""

    kind = "anthropic_api"
    handles_format_correction = True
    handles_retries = True


def test_registro_devolve_o_provedor_da_anthropic():
    provider = registry.get_provider("anthropic_api")
    assert isinstance(provider, anthropic_api.AnthropicApiProvider)
    assert provider.kind == "anthropic_api"
    assert provider.handles_retries is True and provider.handles_format_correction is True


def test_call_agent_entrega_a_conexao_com_a_chave_ao_provedor(monkeypatch, tmp_path):
    connection = _anthropic_connection()
    recorder = Recorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "anthropic_api", recorder)
    ctx = make_ctx(connection=False)
    ctx.task_input = ctx.task_input.model_copy(update=connection_fields(connection))
    ctx.workspace = tmp_path
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    (request,) = recorder.requests
    assert request.connection.kind == "anthropic_api"
    assert request.connection.api_key == CONNECTION_KEY
    assert CONNECTION_KEY not in repr(request) and "SEGREDO" not in repr(request)


def test_call_agent_mantem_a_conexao_na_correcao_e_no_retry(monkeypatch, tmp_path):
    connection = _anthropic_connection()
    recorder = LoopRecorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "anthropic_api", recorder)
    ctx = make_ctx(connection=False)
    ctx.task_input = ctx.task_input.model_copy(update=connection_fields(connection))
    ctx.workspace = tmp_path
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    (request,) = recorder.requests
    assert request.format_check is not None and request.on_retry is not None
    assert request.connection.api_key == CONNECTION_KEY


def test_call_agent_com_a_conexao_padrao_continua_rodando(tmp_path):
    ctx = _ctx(tmp_path)
    data = asyncio.run(prompting.call_agent(ctx, "s7", "coder", "prompt do coder"))
    assert [item["path"] for item in data["files"]] == ["app/auth.py", "tests/test_auth.py"]


def test_call_agent_leva_a_conexao_padrao_sem_chave(monkeypatch, tmp_path):
    recorder = Recorder(text='{"a": 1}')
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", recorder)
    ctx = _ctx(tmp_path)
    assert asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p")) == {"a": 1}
    (request,) = recorder.requests
    assert request.connection == llm_base.ConnectionConfig("claude_cli")
    assert request.connection.api_key is None


def test_pedido_com_e_sem_conexao_e_igual():
    workspace = Path("/repo")
    plain = llm_base.AgentRequest(model="m", system_prompt="s", user_message="u",
                                  workspace=workspace)
    with_connection = llm_base.AgentRequest(
        model="m", system_prompt="s", user_message="u", workspace=workspace,
        connection=llm_base.ConnectionConfig("anthropic_api", api_key=CONNECTION_KEY))
    assert with_connection == plain
    assert repr(with_connection) == repr(plain)
    assert CONNECTION_KEY not in repr(with_connection)
    assert plain.connection is None


def test_connection_config_le_a_chave_do_keystore():
    connection = _anthropic_connection()
    config = connections.connection_config(connection["id"])
    assert config == llm_base.ConnectionConfig("anthropic_api")
    assert config.api_key == CONNECTION_KEY
    assert connections.connection_config(None) is None
    assert connections.connection_config("") is None
    assert connections.connection_config("nao-e-uuid") is None
    assert connections.connection_config(str(uuid.uuid4())) is None
    without_key = database.create_connection({"id": str(uuid.uuid4()), "kind": "claude_cli",
                                              "name": "Sem chave", "base_url": ""})
    assert connections.connection_config(without_key["id"]).api_key is None


def test_connection_config_com_falha_no_keystore_vira_auth_error(monkeypatch):
    connection = _anthropic_connection()

    def failing(connection_id):
        raise keystore.KeyStoreError("falha")
    monkeypatch.setattr(connections.keystore, "load", failing)
    with pytest.raises(AuthError) as err:
        connections.connection_config(connection["id"])
    assert str(err.value) == "não foi possível ler a chave da conexão"
    assert err.value.__cause__ is None
