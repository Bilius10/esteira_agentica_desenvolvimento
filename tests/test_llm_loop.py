"""Loop do harness com um cliente de modelo dublado.

O cliente (``FakeClient``) segue um roteiro de eventos por chamada e grava o histórico, as
ferramentas e o ``allow_tools`` que recebeu. As ferramentas são as de verdade
(``tools.run_tool``) num workspace temporário com arquivos reais: nada sai da máquina.
"""
import asyncio
import math
from types import SimpleNamespace

import pytest

import app.config as app_config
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
    RateLimitError,
    RefusalError,
    TransientError,
)
from tests.conftest import make_ctx

HANG = object()
MAIN_PY = "import os\n\nTOKEN = 'abc'\n"
SPECS = tuple(tools.TOOL_SPECS)


class FakeClient(ModelClient):
    """Cliente dublado: uma lista de eventos (ou uma exceção, ou ``HANG``) por chamada."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls = []
        self.closed = []
        self.hanging = asyncio.Event()

    async def stream(self, *, instructions, history, tools, model, effort, allow_tools):
        index = len(self.calls)
        self.calls.append(SimpleNamespace(instructions=instructions, history=tuple(history),
                                          tools=tuple(tools), model=model, effort=effort,
                                          allow_tools=allow_tools))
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


def end(reason=StopReason.END, *, input_tokens=0, output_tokens=0, cache=0, cache_write=0,
        raw=None):
    return StreamEnd(reason, Usage(input_tokens, output_tokens, cache, cache_write), raw)


def answer(text, **kwargs):
    return [TextDelta(text), end(StopReason.END, **kwargs)]


def tool_round(*calls, **kwargs):
    return [*calls, end(StopReason.TOOL_USE, **kwargs)]


def read(call_id, path="app/main.py"):
    return ToolCall(call_id, "Read", {"file_path": path})


def missing(call_id, number):
    """Leitura de um arquivo que não existe, com um nome diferente por ``number``."""
    return read(call_id, f"app/nao_existe_{number}.py")


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    """Sem nova tentativa e sem espera, a menos que o teste diga outra coisa."""
    monkeypatch.setattr(app_config.settings, "max_retries", 1)
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)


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
    assert first.tools == SPECS and first.allow_tools is True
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
    assert [c.allow_tools for c in client.calls] == [True, True, True, False]
    assert all(c.tools == SPECS for c in client.calls)
    assert client.calls[3].history[-1] == UserMessage(loop_mod.STUCK_FINAL_PROMPT)


def test_agente_que_insiste_em_ferramenta_para_com_erro(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_STALE_ROUNDS", 2)
    client = _stuck_client(tool_round(read("c4")))
    _, error = fail_loop(client, ws, AgentStuckError)
    assert not error.retryable


# ── item 1: lista de ferramentas estável ──
def test_lista_de_ferramentas_nao_muda_e_allow_tools_bloqueia(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_STALE_ROUNDS", 2)

    stuck = _stuck_client(answer("fim"))
    run_loop(stuck, ws)
    assert all(c.tools == SPECS for c in stuck.calls)
    assert all(c.allow_tools is True for c in stuck.calls[:-1])
    assert stuck.calls[-1].allow_tools is False

    near = FakeClient(tool_round(read("c1"), input_tokens=900), answer("fim"))
    run_loop(near, ws, context_window=1000)
    assert [c.tools for c in near.calls] == [SPECS, SPECS]
    assert [c.allow_tools for c in near.calls] == [True, False]

    insist = _stuck_client(tool_round(read("c4")))
    fail_loop(insist, ws, AgentStuckError)
    assert all(c.tools == SPECS for c in insist.calls)
    assert insist.calls[-1].allow_tools is False

    insist_ctx = FakeClient(tool_round(read("c1"), input_tokens=900),
                            tool_round(read("c2", "app/util.py")))
    fail_loop(insist_ctx, ws, ContextFullError, context_window=1000)
    assert all(c.tools == SPECS for c in insist_ctx.calls)
    assert [c.allow_tools for c in insist_ctx.calls] == [True, False]


# ── contexto ──
def test_contexto_perto_do_limite_pede_a_resposta(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=500, output_tokens=100, cache=300),
                        answer("fim"))
    _, result = run_loop(client, ws, context_window=1000)
    second = client.calls[1]
    assert second.tools == SPECS
    assert second.allow_tools is False
    assert isinstance(second.history[-2], ToolResultsMessage)
    assert second.history[-1] == UserMessage(loop_mod.CONTEXT_NEAR_PROMPT)
    assert result.text == "fim"


def test_sem_limite_conhecido_nao_ha_aviso(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=900_000), answer("fim"))
    run_loop(client, ws)
    assert client.calls[1].tools == SPECS
    assert client.calls[1].allow_tools is True
    assert UserMessage(loop_mod.CONTEXT_NEAR_PROMPT) not in client.calls[1].history


@pytest.mark.parametrize("script", [
    [end(StopReason.CONTEXT_FULL)],
    tool_round(read("c1"), input_tokens=900, output_tokens=200),
])
def test_contexto_cheio_para_com_erro_claro(ws, script):
    _, error = fail_loop(FakeClient(script), ws, ContextFullError, context_window=1000)
    assert "modelo de contexto maior" in str(error)
    assert not error.retryable


def test_uso_acima_do_limite_mostra_os_numeros(ws):
    client = FakeClient([TextDelta("x"), end(StopReason.MAX_TOKENS, input_tokens=900,
                                             output_tokens=200)])
    _, error = fail_loop(client, ws, ContextFullError, context_window=1000)
    assert "1100" in str(error) and "1000" in str(error)


def test_modelo_que_insiste_em_ler_com_contexto_cheio(ws):
    client = FakeClient(tool_round(read("c1"), input_tokens=900),
                        tool_round(read("c2", "app/util.py")))
    _, error = fail_loop(client, ws, ContextFullError, context_window=1000)
    assert "modelo de contexto maior" in str(error)


# ── item 2: tokens gravados no cache ──
def test_tokens_gravados_no_cache_contam_na_entrada_e_no_contexto(ws):
    assert Usage(2, 0, 649, 2336).input_total == 2987
    assert Usage(2, 0, 649).cache_write_tokens == 0

    client = FakeClient(answer("fim", input_tokens=2, cache=649, cache_write=2336,
                               output_tokens=1))
    harness, result = run_loop(client, ws)
    assert (result.input_tokens, result.output_tokens) == (2987, 1)
    assert harness.usage.input == 2987

    client = FakeClient(tool_round(read("c1"), input_tokens=100, cache_write=800),
                        answer("fim"))
    run_loop(client, ws, context_window=1000)
    second = client.calls[1]
    assert second.allow_tools is False
    assert second.history[-1] == UserMessage(loop_mod.CONTEXT_NEAR_PROMPT)


# ── item 3: estimativa e corte dos resultados novos ──
def _big_reads(monkeypatch):
    async def big_tool(name, params, workspace, on_activity=None):
        return tools.ToolResult("x" * 50_000)
    monkeypatch.setattr(tools, "run_tool", big_tool)
    return [read(f"r{i}", f"app/grande_{i}.py") for i in range(6)]


# Imagem de cerca de 150 KB: a estimativa não depende do tamanho em bytes.
IMG = b"\x89PNG" + b"\0" * 150_000


def _pdf(pages: int) -> bytes:
    """PDF sintético com ``pages`` objetos de página e o ``/Count`` na árvore de páginas."""
    kids = " ".join(f"{3 + i} 0 R" for i in range(pages))
    parts = [
        b"%PDF-1.4\n",
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {pages} >>\nendobj\n".encode(),
    ]
    for i in range(pages):
        parts.append(f"{3 + i} 0 obj\n<< /Type /Page /Parent 2 0 R >>\nendobj\n".encode())
    parts.append(b"%%EOF")
    return b"".join(parts)


def _binary_tool(monkeypatch, files, text="x" * 300):
    """Troca ``run_tool``: os caminhos de ``files`` devolvem o binário; os outros, ``text``."""
    async def fake(name, params, workspace, on_activity=None):
        path = params.get("file_path")
        if path in files:
            data, media_type = files[path]
            return tools.ToolResult(f"{path} ({media_type}, {len(data)} bytes)", data=data,
                                    media_type=media_type)
        return tools.ToolResult(text)
    monkeypatch.setattr(tools, "run_tool", fake)


def test_resultados_grandes_sao_cortados_e_avisam_na_mesma_rodada(ws, monkeypatch):
    reads = _big_reads(monkeypatch)
    client = FakeClient(tool_round(*reads, input_tokens=20_000), answer("fim"))
    harness, result = run_loop(client, ws, context_window=32_000)
    assert result.text == "fim"

    second = client.calls[1]
    assert second.allow_tools is False
    assert second.history[-1] == UserMessage(loop_mod.CONTEXT_NEAR_PROMPT)
    results = second.history[-2]
    assert isinstance(results, ToolResultsMessage) and len(results.outputs) == 6
    first = results.outputs[0].result
    assert first.text.endswith(loop_mod.TRUNCATED_RESULT_NOTICE)
    assert len(first.text) < 50_000
    assert all(o.result.text.endswith(loop_mod.TRUNCATED_RESULT_NOTICE)
               for o in results.outputs)
    reserve = min(loop_mod.RESPONSE_RESERVE_TOKENS, 32_000 // 4)
    room = (32_000 - 20_000 - reserve) * loop_mod.CHARS_PER_TOKEN
    notices = 6 * (len(loop_mod.TRUNCATED_RESULT_NOTICE) + 2)
    assert sum(len(o.result.text) for o in results.outputs) <= room + notices
    # O histórico antigo nunca muda: as mensagens anteriores são os mesmos objetos.
    assert all(a is b for a, b in zip(client.calls[0].history, second.history))
    assert second.history[1] is harness.history.messages[1]


def test_sem_janela_os_resultados_grandes_nao_sao_cortados(ws, monkeypatch):
    reads = _big_reads(monkeypatch)
    client = FakeClient(tool_round(*reads, input_tokens=20_000), answer("fim"))
    harness, _ = run_loop(client, ws)
    results = harness.history.messages[2]
    assert [len(o.result.text) for o in results.outputs] == [50_000] * 6
    assert client.calls[1].allow_tools is True


def test_binario_que_nao_cabe_e_descartado(ws, monkeypatch):
    async def image_tool(name, params, workspace, on_activity=None):
        return tools.ToolResult("foto.png (image/png, 9000 bytes)", data=b"\x89" * 9000,
                                media_type="image/png")
    monkeypatch.setattr(tools, "run_tool", image_tool)
    # Sobram 1.000 tokens (8.000 - 5.000 - 2.000 de reserva), menos que IMAGE_TOKENS.
    client = FakeClient(tool_round(read("i1", "foto.png"), input_tokens=5_000), answer("fim"))
    harness, _ = run_loop(client, ws, context_window=8_000)
    (output,) = harness.history.messages[2].outputs
    assert output.result.data is None and output.result.media_type == ""
    assert output.result.text.startswith("foto.png (image/png, 9000 bytes)")
    assert output.result.text.endswith(loop_mod.OMITTED_FILE_NOTICE)
    assert loop_mod.TRUNCATED_RESULT_NOTICE not in output.result.text


def test_tres_imagens_em_rodadas_seguidas_chegam_ao_modelo(ws, monkeypatch):
    _binary_tool(monkeypatch, {path: (IMG, "image/png") for path in ("a.png", "b.png", "c.png")})
    client = FakeClient(tool_round(read("i1", "a.png"), input_tokens=20_000),
                        tool_round(read("i2", "b.png"), input_tokens=20_000),
                        tool_round(read("i3", "c.png"), input_tokens=20_000),
                        answer("fim"))
    harness, result = run_loop(client, ws, context_window=64_000)

    assert result.text == "fim"
    assert [c.allow_tools for c in client.calls] == [True] * 4
    assert all(UserMessage(loop_mod.CONTEXT_NEAR_PROMPT) not in c.history
               for c in client.calls)
    rounds = [m for m in harness.history.messages if isinstance(m, ToolResultsMessage)]
    assert len(rounds) == 3
    for results in rounds:
        (output,) = results.outputs
        assert output.result.data == IMG
        assert output.result.media_type == "image/png"
        assert loop_mod.OMITTED_FILE_NOTICE not in output.result.text
        assert loop_mod.TRUNCATED_RESULT_NOTICE not in output.result.text


def test_imagem_que_nao_cabe_e_omitida_com_aviso_proprio(ws, monkeypatch):
    _binary_tool(monkeypatch, {"a.png": (IMG, "image/png")})
    # Sobram 3.904 tokens (64.000 - 56.000 - 4.096), menos que os 5.000 da imagem.
    client = FakeClient(tool_round(read("i1", "a.png"), read("t1", "app/x.py"),
                                   input_tokens=56_000),
                        answer("fim"))
    harness, result = run_loop(client, ws, context_window=64_000)
    assert result.text == "fim"
    image, text = harness.history.messages[2].outputs
    assert image.result.data is None and image.result.media_type == ""
    assert image.result.text.startswith("a.png (image/png,")
    assert image.result.text.endswith(loop_mod.OMITTED_FILE_NOTICE)
    assert loop_mod.TRUNCATED_RESULT_NOTICE not in image.result.text
    # A omissão não zera o espaço: o texto pequeno seguinte chega intacto.
    assert text.result.text == "x" * 300

    # A constante é trocável: com uma estimativa maior, a imagem é omitida com folga ampla.
    monkeypatch.setattr(loop_mod, "IMAGE_TOKENS", 50_000)
    client = FakeClient(tool_round(read("i2", "a.png"), input_tokens=20_000), answer("fim"))
    harness, _ = run_loop(client, ws, context_window=64_000)
    (output,) = harness.history.messages[2].outputs
    assert output.result.data is None and output.result.media_type == ""
    assert output.result.text.endswith(loop_mod.OMITTED_FILE_NOTICE)


def test_pdf_pequeno_chega_ao_modelo(ws, monkeypatch):
    small = _pdf(2)
    assert loop_mod._pdf_pages(small) == 2
    assert loop_mod._pdf_pages(b"<< /Type/Page >> << /Type/Page >> /Count -5") == 2
    _binary_tool(monkeypatch, {"doc.pdf": (small, "application/pdf")})
    client = FakeClient(tool_round(read("p1", "doc.pdf"), input_tokens=20_000), answer("fim"))
    harness, result = run_loop(client, ws, context_window=64_000)
    assert result.text == "fim"
    (output,) = harness.history.messages[2].outputs
    assert output.result.data == small
    assert output.result.media_type == "application/pdf"
    assert client.calls[1].allow_tools is True

    # Fallback: sem marcadores de página (ex.: objetos comprimidos), valem PDF_FALLBACK_PAGES.
    packed = b"%PDF-1.5\n" + b"\x78\x9c" * 5000 + b"%%EOF"
    assert loop_mod._pdf_pages(packed) == 0
    sample = tools.ToolResult("doc.pdf", data=packed, media_type="application/pdf")
    expected = (loop_mod.PDF_TOKENS_PER_PAGE * loop_mod.PDF_FALLBACK_PAGES
                + math.ceil(len("doc.pdf") / loop_mod.CHARS_PER_TOKEN))
    assert loop_mod._result_tokens(sample) == expected

    _binary_tool(monkeypatch, {"comprimido.pdf": (packed, "application/pdf")})
    client = FakeClient(tool_round(read("p2", "comprimido.pdf"), input_tokens=20_000),
                        answer("fim"))
    harness, result = run_loop(client, ws, context_window=64_000)
    assert result.text == "fim"
    (output,) = harness.history.messages[2].outputs
    assert output.result.data == packed
    assert output.result.media_type == "application/pdf"
    assert client.calls[1].allow_tools is True
    assert UserMessage(loop_mod.CONTEXT_NEAR_PROMPT) not in client.calls[1].history


def test_pdf_com_muitas_paginas_e_omitido_com_aviso_proprio(ws, monkeypatch):
    big = _pdf(60)
    assert loop_mod._pdf_pages(big) == 60
    _binary_tool(monkeypatch, {"livro.pdf": (big, "application/pdf")})
    client = FakeClient(tool_round(read("p1", "livro.pdf"), input_tokens=20_000), answer("fim"))
    harness, result = run_loop(client, ws, context_window=64_000)
    assert result.text == "fim"
    (output,) = harness.history.messages[2].outputs
    assert output.result.data is None and output.result.media_type == ""
    assert output.result.text.endswith(loop_mod.OMITTED_FILE_NOTICE)
    assert loop_mod.TRUNCATED_RESULT_NOTICE not in output.result.text


def test_estimativa_de_imagem_nao_depende_do_tamanho():
    small = tools.ToolResult("a.png", data=b"\x89PNG" + b"\0" * 1_000, media_type="image/png")
    big = tools.ToolResult("b.png", data=IMG, media_type="image/png")
    assert loop_mod._binary_tokens(small) == loop_mod.IMAGE_TOKENS
    assert loop_mod._binary_tokens(big) == loop_mod.IMAGE_TOKENS

    text = tools.ToolResult("y" * 1_000)
    assert loop_mod._binary_tokens(text) == 0
    assert loop_mod._result_tokens(text) == math.ceil(1_000 / loop_mod.CHARS_PER_TOKEN)
    assert loop_mod._result_chars(big) == len("b.png")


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


# ── item 4: resposta final acima da janela ──
def test_resposta_final_valida_acima_da_janela_e_entregue(ws):
    good = '{"ok": true}'
    client = FakeClient(answer(good, input_tokens=900, output_tokens=200))
    _, result = run_loop(client, ws, context_window=1000, format_check=_accepts_only(good))
    assert result.text == good
    assert (result.input_tokens, result.output_tokens) == (900, 200)

    client = FakeClient(answer("fim", input_tokens=900, output_tokens=200))
    _, result = run_loop(client, ws, context_window=1000)
    assert result.text == "fim" and len(client.calls) == 1


@pytest.mark.parametrize("script, kwargs", [
    (answer("", input_tokens=900, output_tokens=200), {}),
    (answer("ruim", input_tokens=900, output_tokens=200),
     {"format_check": _accepts_only("bom")}),
])
def test_resposta_que_pediria_outra_chamada_acima_da_janela_e_erro(ws, script, kwargs):
    client = FakeClient(script)
    _, error = fail_loop(client, ws, ContextFullError, context_window=1000, **kwargs)
    assert "1100" in str(error) and "modelo de contexto maior" in str(error)
    assert len(client.calls) == 1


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


# ── item 5: retry só da chamada que falhou ──
def test_limite_temporario_repete_so_a_chamada_que_falhou(ws, monkeypatch):
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    client = FakeClient(tool_round(read("c1"), input_tokens=10, output_tokens=5),
                        RateLimitError("429", retry_after=0).add_usage(1, 2),
                        TransientError("caiu").add_usage(3, 4),
                        answer("fim", input_tokens=20, output_tokens=3))
    events = []
    retries = []
    harness, result = run_loop(client, ws, on_activity=events.append,
                               on_retry=lambda a, m, w: retries.append((a, m, w)))

    assert result.text == "fim"
    assert len(client.calls) == 4
    assert client.calls[1].history == client.calls[2].history == client.calls[3].history
    assert len(client.calls[1].history) > 1
    assert [a.value for a in events if a.kind == "read"] == ["app/main.py"]
    assert retries == [(1, 3, 0), (2, 3, 0)]
    assert (result.input_tokens, result.output_tokens) == (34, 14)
    assert (harness.usage.input, harness.usage.output) == (34, 14)
    assert len(harness.history.messages) == 4


def test_contador_de_tentativas_recomeca_depois_de_uma_chamada_que_deu_certo(ws, monkeypatch):
    monkeypatch.setattr(app_config.settings, "max_retries", 2)

    def boom(a, m, w):
        raise ValueError("callback quebrado")
    client = FakeClient(tool_round(read("c1")),
                        RateLimitError("429", retry_after=0),
                        tool_round(read("c2", "app/util.py")),
                        RateLimitError("429", retry_after=0),
                        answer("fim"))
    _, result = run_loop(client, ws, on_retry=boom)
    assert result.text == "fim" and len(client.calls) == 5


def test_limite_temporario_esgotado_leva_os_tokens_uma_vez(ws, monkeypatch):
    monkeypatch.setattr(app_config.settings, "max_retries", 2)
    client = FakeClient(tool_round(read("c1"), input_tokens=10, output_tokens=5),
                        RateLimitError("429", retry_after=0).add_usage(1, 1),
                        RateLimitError("429", retry_after=0).add_usage(2, 2))
    harness, error = fail_loop(client, ws, RateLimitError)
    assert (error.input_tokens, error.output_tokens) == (13, 8)
    assert (harness.usage.input, harness.usage.output) == (13, 8)
    assert len(client.calls) == 3


def test_erro_definitivo_nao_e_repetido_pelo_loop(ws, monkeypatch):
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    client = FakeClient(tool_round(read("c1")), RefusalError("bloqueado"))
    fail_loop(client, ws, RefusalError)
    assert len(client.calls) == 2


# ── item 6: falhas novas não são repetição ──
def test_leituras_novas_que_falham_nao_contam_como_repeticao(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_STALE_ROUNDS", 2)
    client = FakeClient(tool_round(missing("m1", 1)), tool_round(missing("m2", 2)),
                        tool_round(missing("m3", 3)), answer("fim"))
    harness, result = run_loop(client, ws)
    assert result.text == "fim"
    assert all(c.allow_tools is True for c in client.calls)
    assert all(UserMessage(loop_mod.STUCK_FINAL_PROMPT) not in c.history for c in client.calls)
    rounds = [m for m in harness.history.messages if isinstance(m, ToolResultsMessage)]
    assert len(rounds) == 3 and all(r.outputs[0].result.is_error for r in rounds)
    assert all(r.outputs[0].result.text != loop_mod.REPEATED_CALL_NOTICE for r in rounds)


def test_falhas_novas_tem_limite_proprio(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_STALE_ROUNDS", 2)
    monkeypatch.setattr(loop_mod, "MAX_FAILED_CALLS", 3)
    client = FakeClient(*[tool_round(missing(f"m{n}", n)) for n in range(1, 4)], answer("fim"))
    _, result = run_loop(client, ws)
    assert result.text == "fim"
    assert [c.allow_tools for c in client.calls] == [True, True, True, False]
    assert client.calls[3].history[-1] == UserMessage(loop_mod.STUCK_FINAL_PROMPT)
    assert all(c.tools == SPECS for c in client.calls)

    insist = FakeClient(*[tool_round(missing(f"m{n}", n)) for n in range(1, 5)])
    _, error = fail_loop(insist, ws, AgentStuckError)
    assert "falharam" in str(error) and not error.retryable


def test_leitura_nova_bem_sucedida_zera_as_falhas(ws, monkeypatch):
    monkeypatch.setattr(loop_mod, "MAX_FAILED_CALLS", 3)
    client = FakeClient(tool_round(missing("m1", 1)), tool_round(missing("m2", 2)),
                        tool_round(read("c1")), tool_round(missing("m3", 3)), answer("fim"))
    _, result = run_loop(client, ws)
    assert result.text == "fim"
    assert all(c.allow_tools is True for c in client.calls)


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


def test_loop_provider_repete_so_a_chamada_pelo_call_agent(ws, monkeypatch):
    monkeypatch.setattr(app_config.settings, "max_retries", 3)
    monkeypatch.setattr(app_config.settings, "retry_wait_s", 0)
    assert loop_mod.LoopProvider.handles_retries is True
    client = FakeClient(tool_round(read("c1"), input_tokens=10, output_tokens=5),
                        RateLimitError("429", retry_after=0).add_usage(1, 2),
                        answer('{"a": 1}', input_tokens=20, output_tokens=3))
    provider, runs = _install_provider(monkeypatch, client)
    assert provider.handles_retries is True
    ctx = make_ctx()
    ctx.workspace = ws
    data = asyncio.run(prompting.call_agent(ctx, "s7", "coder", "p"))

    assert data == {"a": 1}
    assert len(runs) == 1 and len(client.calls) == 3
    assert runs[0].on_retry is not None
    assert client.calls[1].history == client.calls[2].history
    warns = [line for line in ctx.run.step("s7").logs
             if line.msg.startswith("Limite temporário ou falha passageira do provedor")]
    assert len(warns) == 1 and warns[0].level == LogLevel.WARN
    assert "(tentativa 1/3)" in warns[0].msg
    assert ctx.run.tokens == 15 + 3 + 23
