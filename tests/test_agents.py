"""Chamada ao CLI do Claude e leitura da resposta do modelo."""
import asyncio

import pytest

import app.pipeline.agents.base as base
from app.models import RunStatus
from app.pipeline.engine import PipelineEngine
from tests.conftest import make_ctx, planner_answer

REAL_RUN_AGENT = base.run_agent_async


# ── linha de comando ──
def test_agente_roda_no_repositorio_e_so_com_leitura(monkeypatch, tmp_path):
    cli = tmp_path / "claude"
    cli.write_text('#!/bin/sh\nprintf \'{"subtype":"success","result":"%s","usage":{"input_tokens":3,"output_tokens":4}}\' "$PWD"\n')
    cli.chmod(0o755)
    monkeypatch.setattr(base, "claude_cli_path", lambda: str(cli))
    args, _ = base._build_agent_args("opus", "prompt", "high")
    assert args[args.index("--tools") + 1] == "Read,Grep,Glob"
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert args[args.index("--model") + 1] == "opus" and args[args.index("--effort") + 1] == "high"

    repo = tmp_path / "repo"
    repo.mkdir()
    result = asyncio.run(REAL_RUN_AGENT("default", "s", "u", workspace=repo))
    assert result.text == str(repo) and result.total_tokens == 7


def test_sem_workspace_o_agente_nao_roda_em_outra_pasta(tmp_path):
    for workspace in (None, tmp_path / "apagado"):
        with pytest.raises(RuntimeError, match="não existe mais"):
            asyncio.run(REAL_RUN_AGENT("default", "s", "u", workspace=workspace))


# ── JSON da resposta ──
def test_extract_json_com_bloco_de_codigo_dentro_do_conteudo():
    text = 'Pronto:\n```json\n{"files": [{"path": "README.md", "content": "```json\\n{\\"a\\": 1}\\n```"}]}\n```'
    assert base.extract_json(text)["files"][0]["path"] == "README.md"


@pytest.mark.parametrize("text, expected", [
    ('{"a": 1}', {"a": 1}),
    ('Troque {id} por isto: {"a": "x\ny"} fim', {"a": "x\ny"}),
    ('{"a": null, "b": [{"c": null, "d": 1}]}', {"b": [{"d": 1}]}),
    ("sem json", None),
    ('{"a": ', None),
])
def test_extract_json(text, expected):
    assert base.extract_json(text) == expected


# ── campos nulos e tipos errados ──
def test_campos_nulos_do_planner_nao_derrubam_a_run(agents):
    agents.sequence("planner", {**planner_answer(""), "steps": [{"order": 1, "action": "x", "file": None}]})
    ctx = make_ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.DONE


@pytest.mark.parametrize("agent, step, answer", [
    ("analyst", "s2", "não sei"),
    ("analyst", "s2", {"impacted_files": "app/x.py", "scope": "y"}),
    ("planner", "s4", {"steps": [{"action": "sem ordem"}]}),
    ("coder", "s7", {"files": [{"path": "a.py"}]}),
    ("reviewer", "s9", "ok, aprovado"),
])
def test_resposta_invalida_para_na_etapa_com_erro(agents, agent, step, answer):
    agents.sequence(agent, answer)
    ctx = make_ctx()
    asyncio.run(PipelineEngine().run(ctx))
    assert ctx.run.status == RunStatus.ERROR
    assert ctx.failed_step().id == step
    assert ctx.run.outputs.get("pr_result.json") is None
