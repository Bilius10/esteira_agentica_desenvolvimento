"""Ajuste pedido no PR volta ao Analyst, com o contexto anterior e sem repetir pedidos."""
import asyncio
import json
from types import SimpleNamespace

import pytest

import app.processes.github as github_mod
from app import database
from app.models import RunStatus, StepStatus
from app.pipeline import lifecycle, pr_feedback
from app.pipeline.engine import PipelineEngine
from tests.conftest import git, make_ctx, pr_info

PEDIDO = "Traga o crm do médico também"


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def comment(text=PEDIDO, id="c1", **extra):
    return {"id": id, "body": text, **extra}


def pending(info, seen=None):
    outputs = {pr_feedback.OUTPUT: {"seen": seen}} if seen is not None else {}
    return pr_feedback.pending_request(SimpleNamespace(run=SimpleNamespace(outputs=outputs)), info)


# ── rodada completa ──
def test_comentario_no_pr_volta_ao_analyst_com_o_contexto_anterior(agents, github):
    github.views = [pr_info(), pr_info(comments=[comment()]), pr_info("APPROVED", comments=[comment()])]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert agents.names() == ["analyst", "planner", "coder", "reviewer"] * 2
    for agent in ("analyst", "planner", "coder", "reviewer"):
        first, second = agents.prompts(agent)
        assert PEDIDO not in first and PEDIDO in second
    for agent in ("analyst", "planner"):
        second = agents.prompts(agent)[1]
        assert "MODO AJUSTE DE PR" in second
        assert "# Análise da Tarefa" in second and "# Plano de Implementação" in second
        assert "def verify_token" in second                    # código já entregue
    assert "NÃO é gap" in agents.prompts("reviewer")[1]
    assert ctx.run.step("s2").extra["pr_round"] == 1
    assert github.created == [ctx.branch_name]                 # um PR só


def test_ajuste_do_pr_reinicia_as_tentativas_do_reviewer(agents, github):
    github.views = [pr_info(), pr_info(comments=[comment()]), pr_info("APPROVED", comments=[comment()])]
    ok = {"complete": True}
    agents.sequence("reviewer", {"complete": False, "gaps": ["falta x"]}, ok)
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE and ctx.attempt == 1


def test_commit_feito_no_pr_entra_na_rodada_seguinte(origin, github, tmp_path):
    ctx = make_ctx()

    def pessoa_corrige_e_comenta():
        path = tmp_path / "pessoa"
        git(tmp_path, "clone", "-q", "-b", ctx.branch_name, str(origin), str(path))
        (path / "NOTAS.md").write_text("da pessoa\n")
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", "ajuste manual")
        git(path, "push", "-q", "origin", ctx.branch_name)
        return pr_info(comments=[comment()])

    github.views = [pr_info(), pessoa_corrige_e_comenta, pr_info("APPROVED", comments=[comment()])]
    run(ctx)
    assert ctx.run.status == RunStatus.DONE
    assert git(origin, "show", f"{ctx.branch_name}:NOTAS.md") == "da pessoa"
    assert "versão 2" in git(origin, "show", f"{ctx.branch_name}:app/auth.py")


def test_falha_ao_atualizar_o_workspace_nao_consome_o_pedido(github, origin):
    ctx = make_ctx()

    def remoto_some():
        origin.rename(origin.with_suffix(".fora"))
        return pr_info(comments=[comment()])

    github.views = [pr_info(), remoto_some, pr_info(comments=[comment()])]
    run(ctx)
    assert ctx.failed_step().id == "s12" and not pr_feedback.rounds(ctx)

    origin.with_suffix(".fora").rename(origin)
    github.views = [pr_info(comments=[comment()]), pr_info("APPROVED", comments=[comment()])]

    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE and pr_feedback.rounds(ctx) == [PEDIDO]


# ── CI ──
def test_ci_vermelho_com_pedido_abre_uma_rodada(github):
    github.checks = [{"name": "test", "bucket": "fail", "link": "https://ci/1"}]

    def pede_e_conserta():
        github.checks = [{"name": "test", "bucket": "pass"}]
        return pr_info(comments=[comment()])

    github.views = [pr_info(), pede_e_conserta, pr_info("APPROVED", comments=[comment()])]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE and pr_feedback.rounds(ctx) == [PEDIDO]


def test_ci_vermelho_sem_pedido_para_e_o_retry_le_o_comentario_feito_depois(github):
    github.checks = [{"name": "test", "bucket": "fail", "link": "https://ci/1"}]
    github.views = [pr_info()]
    ctx = run(make_ctx())
    assert ctx.failed_step().id == "s12"
    assert any("test falhou https://ci/1" in l.msg for l in ctx.run.step("s12").logs)

    github.checks = [{"name": "test", "bucket": "pass"}]
    github.views = [pr_info(comments=[comment()]), pr_info("APPROVED", comments=[comment()])]

    async def main():
        lifecycle.retry(ctx)
        await ctx.task
    asyncio.run(main())
    assert ctx.run.status == RunStatus.DONE and pr_feedback.rounds(ctx) == [PEDIDO]


# ── desfecho do PR ──
def test_pr_mesclado_conclui(github):
    github.views = [pr_info(state="MERGED")]
    assert run(make_ctx()).run.status == RunStatus.DONE


def test_pr_fechado_sem_merge_e_erro_e_mantem_o_workspace(github):
    github.views = [pr_info(), pr_info(state="CLOSED")]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.ERROR and ctx.failed_step().id == "s12"
    assert ctx.workspace.is_dir()


def test_github_fora_do_ar_avisa_uma_vez(github):
    github.views = [pr_info(), *[None] * 8, pr_info("APPROVED")]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    msgs = [l.msg for l in ctx.run.step("s12").logs]
    assert sum("Sem resposta do GitHub" in m for m in msgs) == 1
    assert sum("restabelecida" in m for m in msgs) == 1


# ── o que conta como pedido ──
def test_pedido_ja_tratado_nao_se_repete():
    review = {"id": "r1", "state": "CHANGES_REQUESTED", "body": PEDIDO}
    info = pr_info("CHANGES_REQUESTED", reviews=[review])
    seen = pr_feedback.seen_ids(info)
    assert pending(info) == PEDIDO
    assert pending(info, seen) == ""
    novo = pr_info("CHANGES_REQUESTED", reviews=[review, {"id": "r2", "state": "CHANGES_REQUESTED"}])
    assert pending(novo, seen) == "Ajustes solicitados no review do PR."


def test_apagar_comentario_nao_esconde_o_seguinte():
    antes = pr_info(comments=[comment("um", "1"), comment("dois", "2")])
    depois = pr_info(comments=[comment("dois", "2"), comment("três", "3")])
    assert pending(depois, pr_feedback.seen_ids(antes)) == "três"


def test_formato_antigo_de_pedidos_lidos_continua_valendo():
    info = pr_info(comments=[comment("antigo", "1"), comment("um", "2"), comment("dois", "3")])
    assert pending(info, {"reviews": 0, "comments": 1}) == "um\n\ndois"


def test_comentario_em_linha_leva_o_arquivo_e_a_linha():
    info = pr_info(reviews=[{"id": "r1", "state": "COMMENTED"}],
                   inline=[comment("use Optional", "9", path="app/a.py", line=12)])
    assert pending(info) == "Em `app/a.py`, linha 12: use Optional"


@pytest.mark.parametrize("info", [
    pr_info(comments=[comment(trusted=False)]),
    pr_info(reviews=[{"id": "r", "state": "PENDING", "body": "rascunho"}]),
    pr_info(reviews=[{"id": "r", "state": "APPROVED", "body": "LGTM"}]),
], ids=["desconhecido", "rascunho", "aprovacao"])
def test_nao_e_pedido(info):
    assert pending(info) == ""


def test_rascunho_vira_pedido_quando_e_publicado():
    draft = pr_info(reviews=[{"id": "r1", "state": "PENDING", "body": PEDIDO}])
    sent = pr_info(reviews=[{"id": "r1", "state": "COMMENTED", "body": PEDIDO}])
    assert pending(sent, pr_feedback.seen_ids(draft)) == PEDIDO


# ── leitura do GitHub ──
def _gh(monkeypatch, view, inline="", inline_code=0):
    def fake(repo, *args):
        return (inline_code, inline) if args[0] == "api" else (0, json.dumps(view))
    monkeypatch.undo()
    monkeypatch.setattr(github_mod, "_gh", fake)
    return github_mod.review_decision(None, 1)


def test_review_decision_reconhece_quem_pode_pedir(monkeypatch):
    def by(login, association, **author):
        return {"id": login, "author": {"login": login, **author}, "authorAssociation": association, "body": "x"}

    info = _gh(monkeypatch, {
        "author": {"login": "autor"}, "state": "OPEN", "reviewDecision": None, "reviews": [],
        "comments": [by("dono", "OWNER"), by("autor", "NONE"), by("estranho", "NONE"),
                     by("robo", "MEMBER", is_bot=True)],
    }, inline='{"id": 7, "path": "a.py", "line": null, "body": "y", "state": "", '
              '"authorAssociation": "COLLABORATOR", "author": {"login": "colega", "is_bot": false}}\n')
    assert [c["trusted"] for c in info["comments"]] == [True, True, False, False]
    assert info["inline"][0]["trusted"] and info["inline"][0]["id"] == "7"


def test_leitura_parcial_do_pr_conta_como_falha(monkeypatch):
    view = {"author": {}, "state": "OPEN", "reviews": [], "comments": []}
    assert _gh(monkeypatch, view, inline_code=1) is None


def test_link_do_pr_e_artefatos_ficam_no_banco():
    ctx = run(make_ctx())
    outputs = database.get_run(ctx.run.task_id)["outputs"]
    assert outputs["pr_result.json"]["pr_url"] == "https://github.com/acme/api/pull/42"
    assert "verify_token" in outputs["_diff"]
    assert ctx.card()["pr_url"] == database.list_runs()[0]["pr_url"] == outputs["pr_result.json"]["pr_url"]
    assert ctx.run.step("s6").status == StepStatus.DONE
