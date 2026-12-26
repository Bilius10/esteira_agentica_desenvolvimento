"""Loop do harness com um cliente de modelo dublado.

O cliente (``FakeClient``) segue um roteiro de eventos por chamada e grava o histórico e as
ferramentas que recebeu. As ferramentas são as de verdade (``tools.run_tool``) num workspace
temporário com arquivos reais: nada sai da máquina.
"""
import asyncio
from types import SimpleNamespace

import pytest

from app.models import LogLevel
from app.pipeline.agents import prompting
from app.pipeline.llm import loop as loop_mod
from app.pipeline.llm import registry, tools
from app.pipeline.llm.base import (
    AssistantMessage,
    FormatRejected,
    ModelClient,
    StopReason,
    StreamEnd,
    TextDelta,
    ToolCall,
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
from tests.conftest import make_ctx

HANG = object()
MAIN_PY = "import os\n\nTOKEN = 'abc'\n"


class FakeClient(ModelClient):
    """Cliente dublado: uma lista de eventos (ou uma exceção, ou ``HANG``) por chamada."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.closed = []
        self.hanging = asyncio.Event()

    async def stream(self, *, instructions, history, tools, model, effort):
        index = len(self.calls)
        self.calls.append(SimpleNamespace(instructions=instructions, history=tuple(history),
                                          tools=tuple(tools), model=model, effort=effort))
        self.closed.append(False)
        try:
            if not self.script:
                raise AssertionError("chamada ao modelo fora do roteiro")
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            if item is HANG:
                self.hanging.set()
                await asyncio.Event().wait()
            for event in item:
                yield event
        finally:
            self.closed[index] = True


def end(reason=StopReason.END, *, input_tokens=0, output_tokens=0, cache=0, raw=None):
    return StreamEnd(reason, Usage(input_tokens, output_tokens, cache), raw)


def answer(text, **kwargs):
    return [TextDelta(text), end(StopReason.END, **kwargs)]


def tool_round(*calls, **kwargs):
    return [*calls, end(StopReason.TOOL_USE, **kwargs)]


def read(call_id, path="app/main.py"):
    return ToolCall(call_id, "Read", {"file_path": path})


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "app").mkdir(parents=True)
    (root / "app" / "main.py").write_text(MAIN_PY, encoding="utf-8")
    (root / "app" / "util.py").write_text("def ajuda():\n    return 1\n", encoding="utf-8")
    return root


def make_loop(client, workspace, **kwargs):
    return loop_mod.HarnessLoop(client, instructions="instruções", prompt="pergunta",
                                model="modelo", effort="medium", workspace=workspace, **kwargs)


def run_loop(client, workspace, **kwargs):
    harness = make_loop(client, workspace, **kwargs)
    return harness, asyncio.run(harness.run())


def fail_loop(client, workspace, error, **kwargs):
    harness = make_loop(client, workspace, **kwargs)
    with pytest.raises(error) as raised:
        asyncio.run(harness.run())
    return harness, raised.value


# ── leitura e resposta ──
def test_le_um_arquivo_e_responde(ws):
    client = FakeClient(tool_round(read("c1")), answer('{"ok": true}'))
    events = []
    harness, result = run_loop(client, ws, on_activity=events.append)

    assert result.text == '{"ok": true}'
    first = client.calls[0]
    assert first.tools == tuple(tools.TOOL_SPECS)
    assert (first.instructions, first.model, first.effort) == ("instruções", "modelo", "medium")
    messages = harness.history.messages
    assert messages[0] == UserMessage("pergunta")
    assert isinstance(messages[1], AssistantMessage) and messages[1].tool_calls == (read("c1"),)
    results = messages[2]
    assert isinstance(results, ToolResultsMessage)
    (output,) = results.outputs
    assert (output.call_id, output.name) == ("c1", "Read")
    assert "TOKEN = 'abc'" in output.result.text and not output.result.is_error
    assert [a.value for a in events if a.kind == "read"] == ["app/main.py"]
    assert any(a.kind == "event" for a in events)
    assert messages[3].text == '{"ok": true}'
    assert client.closed == [True, True]


def test_duas_chamadas_na_mesma_resposta_voltam_na_ordem(ws):
    client = FakeClient(tool_round(read("r1"), ToolCall("g1", "Glob", {"pattern": "**/*.py"})),
                        answer("fim"))
    harness, result = run_loop(client, ws)
    results = harness.history.messages[2]
    assert [(o.call_id, o.name) for o in results.outputs] == [("r1", "Read"), ("g1", "Glob")]
    assert "TOKEN" in results.outputs[0].result.text
    assert "app/util.py" in results.outputs[1].result.text
    assert result.text == "fim"


def test_ferramenta_desconhecida_e_argumentos_invalidos_voltam_como_erro(ws):
    client = FakeClient(
        tool_round(ToolCall("x1", "Bash", {"command": "ls"}),
                   ToolCall("x2", "Read", '{"file_path": "app/main.py"')),
        answer("fim"))
    events = []
    harness, result = run_loop(client, ws, on_activity=events.append)
    first, second = harness.history.messages[2].outputs
    assert first.call_id == "x1" and first.result.is_error
    assert first.result.text == "ferramenta desconhecida: Bash"
    assert second.call_id == "x2" and second.result.is_error
    assert second.result.text == "argumentos inválidos: esperado um objeto JSON"
    assert not [a for a in events if a.kind in ("read", "search")]
    assert result.text == "fim"


# ── corte e continuação ──
def test_resposta_cortada_continua_e_emenda(ws):
    raw = object()
    client = FakeClient([TextDelta("ab"), end(StopReason.MAX_TOKENS, raw=raw)], answer("cd"))
    harness, result = run_loop(client, ws)
    assert result.text == "abcd"
    messages = harness.history.messages
    assert messages[1].text == "ab" and messages[1].raw is raw
    assert messages[2] == UserMessage(loop_mod.CONTINUE_PROMPT)
    assert client.calls[1].history == messages[:3]


def test_cortes_alem_do_maximo_param_com_erro(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_CONTINUATIONS", 1)
    client = FakeClient([TextDelta("a"), end(StopReason.MAX_TOKENS)],
                        [TextDelta("b"), end(StopReason.MAX_TOKENS)])
    _, error = fail_loop(client, ws, IncompleteResponseError)
    assert not error.retryable and len(client.calls) == 2


# ── resposta vazia ──
def test_resposta_vazia_e_pedida_de_novo_uma_vez(ws):
    client = FakeClient(answer(""), answer("agora sim"))
    harness, result = run_loop(client, ws)
    assert result.text == "agora sim"
    assert harness.history.messages[2] == UserMessage(loop_mod.EMPTY_PROMPT)


def test_resposta_vazia_duas_vezes_e_erro(ws):
    client = FakeClient(answer(""), [end()])
    _, error = fail_loop(client, ws, IncompleteResponseError)
    assert "vazia" in str(error) and len(client.calls) == 2


# ── histórico ──
class Raw:
    """Sentinela com raciocínio e assinatura, como os dados brutos de um provedor."""

    thinking = "raciocínio"
    signature = "assinatura"


def test_historico_so_cresce_e_preserva_o_raw(ws):
    raw = Raw()
    client = FakeClient(tool_round(read("c1"), raw=raw),
                        tool_round(read("c2", "app/util.py")), answer("fim"))
    harness, _ = run_loop(client, ws)
    for previous, current in zip(client.calls, client.calls[1:]):
        assert len(current.history) > len(previous.history)
        assert all(a is b for a, b in zip(previous.history, current.history))
    assert client.calls[1].history[1].raw is raw
    assert harness.history.messages[1].raw is raw
    assert isinstance(harness.history.messages, tuple)
    assert not hasattr(harness.history, "remove") and not hasattr(harness.history, "insert")


# ── repetição e agente preso ──
def test_leitura_repetida_recebe_aviso(ws):
    client = FakeClient(tool_round(read("c1")), tool_round(read("c2", " ./app/main.py ")),
                        answer("fim"))
    harness, result = run_loop(client, ws)
    repeated = harness.history.messages[4].outputs[0]
    assert repeated.call_id == "c2" and repeated.result.is_error
    assert repeated.result.text == loop_mod.REPEATED_CALL_NOTICE
    assert result.text == "fim"


def _stuck_client(last):
    return FakeClient(tool_round(read("c1")), tool_round(read("c2")), tool_round(read("c3")), last)


def test_agente_preso_recebe_o_pedido_de_resposta_final(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_STALE_ROUNDS", 2)
    client = _stuck_client(answer("fim"))
    _, result = run_loop(client, ws)
    assert result.text == "fim"
    assert [bool(call.tools) for call in client.calls] == [True, True, True, False]
    assert client.calls[3].history[-1] == UserMessage(loop_mod.STUCK_FINAL_PROMPT)


def test_agente_que_insiste_em_ferramenta_para_com_erro(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_STALE_ROUNDS", 2)
    client = _stuck_client(tool_round(read("c4")))
    _, error = fail_loop(client, ws, AgentStuckError)
    assert not error.retryable


# ── contexto ──
def test_contexto_perto_do_limite_pede_a_resposta(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=500, output_tokens=100, cache=300),
                        answer("fim"))
    _, result = run_loop(client, ws, context_window=1000)
    second = client.calls[1]
    assert second.tools == ()
    assert isinstance(second.history[-2], ToolResultsMessage)
    assert second.history[-1] == UserMessage(loop_mod.CONTEXT_NEAR_PROMPT)
    assert result.text == "fim"


def test_sem_limite_conhecido_nao_ha_aviso(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=900_000), answer("fim"))
    run_loop(client, ws)
    assert client.calls[1].tools == tuple(tools.TOOL_SPECS)
    assert UserMessage(loop_mod.CONTEXT_NEAR_PROMPT) not in client.calls[1].history


@pytest.mark.parametrize("script", [
    [end(StopReason.CONTEXT_FULL)],
    answer("x", input_tokens=900, output_tokens=200),
])
def test_contexto_cheio_para_com_erro_claro(ws, script):
    _, error = fail_loop(FakeClient(script), ws, ContextFullError, context_window=1000)
    assert "modelo de contexto maior" in str(error)
    assert not error.retryable


def test_uso_acima_do_limite_mostra_os_numeros(ws):
    _, error = fail_loop(FakeClient(answer("x", input_tokens=900, output_tokens=200)), ws,
                         ContextFullError, context_window=1000)
    assert "1100" in str(error) and "1000" in str(error)


def test_modelo_que_insiste_em_ler_com_contexto_cheio(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=900),
                        tool_round(read("c2", "app/util.py")))
    _, error = fail_loop(client, ws, ContextFullError, context_window=1000)
    assert "modelo de contexto maior" in str(error)


# ── recusa ──
def test_recusa_vira_erro_definitivo(ws):
    _, error = fail_loop(FakeClient([end(StopReason.REFUSAL)]), ws, RefusalError)
    assert not error.retryable and isinstance(error, ProviderError)


# ── correção de formato ──
def _accepts_only(good):
    def check(text):
        if text != good:
            raise FormatRejected("faltou o campo files")
        return text
    return check


def test_correcao_de_formato_na_mesma_conversa(ws):
    client = FakeClient(answer("ruim"), answer("bom"))
    corrections = []
    harness, result = run_loop(client, ws, format_check=_accepts_only("bom"),
                               on_format_correction=lambda n, e: corrections.append((n, e)))
    assert result.text == "bom"
    assert corrections == [(1, "faltou o campo files")]
    messages = harness.history.messages
    assert messages[1].text == "ruim"
    assert messages[2] == UserMessage(loop_mod.format_correction_prompt("faltou o campo files"))
    assert "faltou o campo files" in messages[2].text
    assert len(client.calls) == 2


def test_formato_nao_entregue_depois_das_correcoes(ws):
    client = FakeClient(answer("ruim"), answer("ruim"), answer("ruim"))
    corrections = []
    _, error = fail_loop(client, ws, FormatNotDeliveredError, format_check=_accepts_only("bom"),
                         on_format_correction=lambda n, e: corrections.append(n))
    assert "outro modelo" in str(error) and "faltou o campo files" in str(error)
    assert corrections == [1, 2] and len(client.calls) == 3
    assert not error.retryable


def test_callback_de_correcao_com_erro_nao_derruba_o_loop(ws):
    def boom(n, error):
        raise ValueError("callback quebrado")
    client = FakeClient(answer("ruim"), answer("bom"))
    _, result = run_loop(client, ws, format_check=_accepts_only("bom"), on_format_correction=boom)
    assert result.text == "bom"


# ── tokens ──
def test_soma_os_tokens_de_todas_as_chamadas(ws):
    client = FakeClient(
        tool_round(read("c1"), input_tokens=10, output_tokens=5, cache=100),
        [TextDelta("ab"), end(StopReason.MAX_TOKENS, input_tokens=1, output_tokens=2)],
        answer("cd", input_tokens=20, output_tokens=7, cache=3))
    harness, result = run_loop(client, ws)
    assert result.text == "abcd"
    assert (result.input_tokens, result.output_tokens) == (134, 14)
    assert (harness.usage.input, harness.usage.output) == (134, 14)


def test_falha_no_meio_leva_os_tokens_ja_gastos(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=10, output_tokens=5, cache=2),
                        TransientError("caiu").add_usage(1, 2))
    _, error = fail_loop(client, ws, TransientError)
    assert (error.input_tokens, error.output_tokens) == (13, 7)
    assert error.retryable


def test_stream_sem_evento_final_e_falha_passageira(ws):
    _, error = fail_loop(FakeClient([TextDelta("x")]), ws, TransientError)
    assert "sem o evento final" in str(error)


# ── cancelamento ──
def test_cancelar_fecha_o_stream(ws):
    client = FakeClient(HANG)

    async def main():
        task = asyncio.create_task(make_loop(client, ws).run())
        await asyncio.wait_for(client.hanging.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(main())
    assert client.closed == [True]


def test_cancelar_chega_a_ferramenta(ws, monkeypatch):
    state = {"closed": False}
    client = FakeClient(tool_round(read("c1")))

    async def main():
        started = asyncio.Event()

        async def slow_tool(name, params, workspace, on_activity=None):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                state["closed"] = True
        monkeypatch.setattr(tools, "run_tool", slow_tool)
        task = asyncio.create_task(make_loop(client, ws).run())
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(main())
    assert state["closed"] is True
    assert client.closed == [True]


# ── LoopProvider por call_agent ──
def _install_provider(monkeypatch, client):
    provider = loop_mod.LoopProvider(client, "claude_cli")
    runs = []
    original = provider.run

    async def counted(request, on_activity=None):
        runs.append(request)
        return await original(request, on_activity)
    monkeypatch.setattr(provider, "run", counted)
    monkeypatch.setitem(registry._PROVIDERS, "claude_cli", provider)
    return provider, runs


def test_loop_provider_corrige_na_mesma_chamada_do_call_agent(ws, monkeypatch):
    client = FakeClient(answer('{"a": 0}', input_tokens=10, output_tokens=1),
                        answer('{"a": 1}', input_tokens=20, output_tokens=2))
    provider, runs = _install_provider(monkeypatch, client)
    assert provider.handles_format_correction is True and provider.kind == "claude_cli"

    def validate(data):
        if data["a"] != 1:
            raise ValueError("valor <b>errado</b>")
    ctx = make_ctx()
    ctx.workspace = ws
    data = asyncio.run(prompting.call_agent(ctx, "s7", "coder", "prompt do coder",
                                            validate=validate))

    assert data == {"a": 1}
    assert len(runs) == 1 and len(client.calls) == 2
    assert runs[0].format_check is not None and runs[0].on_format_correction is not None
    warns = [line for line in ctx.run.step("s7").logs
             if line.msg.startswith("Resposta fora do formato")]
    assert len(warns) == 1 and warns[0].level == LogLevel.WARN
    assert "(1/2)" in warns[0].msg
    assert "&lt;b&gt;errado&lt;/b&gt;" in warns[0].msg and "<b>" not in warns[0].msg
    assert "valor <b>errado</b>" in client.calls[1].history[-1].text
    assert ctx.run.tokens == 33


def test_loop_provider_esgota_as_correcoes_e_soma_os_tokens(ws, monkeypatch):
    client = FakeClient(*[answer("sem json", input_tokens=2, output_tokens=1) for _ in range(3)])
    _, runs = _install_provider(monkeypatch, client)
    ctx = make_ctx()
    ctx.workspace = ws
    with pytest.raises(FormatNotDeliveredError) as err:
        asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p"))
    assert "outro modelo" in str(err.value)
    assert len(runs) == 1 and len(client.calls) == 3
    assert ctx.run.tokens == 9
