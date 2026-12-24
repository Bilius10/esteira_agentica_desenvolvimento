"""Task-11 (CI do PR) e fechamento da issue de origem na Concluída."""
import asyncio

import app.config as app_config
import app.processes.github as github_mod
from app import database
from app.models import LogLevel, RunStatus, StepStatus
from app.pipeline.engine import PipelineEngine
from app.pipeline.steps.step11_ci import close_source_issue
from tests.conftest import PR_URL, make_ctx, pr_info

ISSUE = {"number": 7, "url": "https://github.com/acme/api/issues/7"}
COMMENT = f"Fechada pela esteira: PR #42 mesclado ({PR_URL})."


def run(ctx):
    asyncio.run(PipelineEngine().run(ctx))
    return ctx


def test_ci_green_run_done():
    ctx = run(make_ctx())
    ci = ctx.run.outputs["ci_result.json"]
    assert ctx.run.status == RunStatus.DONE and ci["status"] == "success"
    assert {j["name"] for j in ci["jobs"]} == {"build", "test"}


def test_ci_fail_run_error(github):
    github.checks = [{"name": "build", "bucket": "pass"}, {"name": "test", "bucket": "fail"}]
    github.views = [pr_info()]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.ERROR
    assert ctx.run.outputs["ci_result.json"]["status"] == "failure"
    assert ctx.run.step("s12").extra["fail_badge"]


def test_repositorio_sem_ci_segue_para_o_review(github):
    github.checks = []
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert any("não tem CI" in l.msg for l in ctx.run.step("s12").logs)


# ── fechamento da issue de origem ──
def test_merge_pelo_usuario_fecha_a_issue_sem_mesclar_de_novo(github, monkeypatch):
    monkeypatch.setattr(app_config.settings, "auto_merge", True)
    github.views = [pr_info(state="MERGED")]
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.outputs["_pr_merged"] is True
    assert github.merges == []
    assert github.state_calls == [7]
    assert github.closed == [(7, COMMENT)]
    artifact = ctx.run.outputs["issue_close.json"]
    assert artifact["closed"] is True and artifact["error"] == ""
    assert (artifact["issue_number"], artifact["pr_number"], artifact["pr_url"]) == (7, 42, PR_URL)
    assert ctx.summary()["issue_closed"] is True
    assert ctx.summary()["issue_close_error"] == ""
    assert any("PR já mesclado no GitHub" in l.msg for l in ctx.run.step("s13").logs)
    # Sobrevive a um restart: o artefato está no banco e o quadro o lê de lá.
    saved = database.get_run(ctx.run.task_id)["outputs"]["issue_close.json"]
    assert saved["closed"] is True
    [row] = [r for r in database.list_runs() if r["id"] == ctx.run.task_id]
    assert row["issue_closed"] is True


def test_auto_merge_fecha_a_issue(github, monkeypatch):
    monkeypatch.setattr(app_config.settings, "auto_merge", True)
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert github.merges == [42]
    assert ctx.run.outputs["_pr_merged"] is True
    assert github.closed == [(7, COMMENT)]
    assert ctx.summary()["issue_closed"] is True


def test_auto_merge_que_falha_nao_fecha_a_issue(github, monkeypatch):
    monkeypatch.setattr(app_config.settings, "auto_merge", True)
    monkeypatch.setattr(github_mod, "merge_pr", lambda repo, number: (False, "not mergeable"))
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert github.state_calls == [] and github.closed == []
    assert "issue_close.json" not in ctx.run.outputs
    assert "_pr_merged" not in ctx.run.outputs
    assert ctx.summary()["issue_closed"] is False
    assert any(l.level == LogLevel.WARN and "Merge não realizado" in l.msg
               for l in ctx.run.step("s13").logs)


def test_pr_so_aprovado_nao_fecha_a_issue(github):
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert github.state_calls == [] and github.closed == [] and github.merges == []
    assert "issue_close.json" not in ctx.run.outputs
    assert ctx.summary()["issue_closed"] is False


def test_issue_ja_fechada_nao_recebe_comentario(github):
    github.views = [pr_info(state="MERGED")]
    github.issue_states = ["CLOSED"]
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert github.closed == []
    artifact = ctx.run.outputs["issue_close.json"]
    assert artifact["already_closed"] is True and artifact["closed"] is False
    assert ctx.summary()["issue_closed"] is True
    assert any("já estava fechada" in l.msg for l in ctx.run.step("s13").logs)


def test_falha_do_gh_conclui_com_aviso(github):
    github.views = [pr_info(state="MERGED")]
    github.close_result = (False, "HTTP 502")
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert ctx.run.step("s13").status == StepStatus.DONE
    warns = [l.msg for l in ctx.run.step("s13").logs if l.level == LogLevel.WARN]
    assert any("HTTP 502" in msg for msg in warns)
    artifact = ctx.run.outputs["issue_close.json"]
    assert artifact["closed"] is False and artifact["error"] == "HTTP 502"
    assert artifact["attempted"] is True
    summary = ctx.summary()
    assert summary["issue_closed"] is False and summary["issue_close_error"] == "HTTP 502"


def test_consulta_da_issue_que_falha_vira_aviso(github, monkeypatch):
    github.views = [pr_info(state="MERGED")]
    monkeypatch.setattr(github_mod, "issue_state", lambda repo, number: None)
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.DONE
    assert github.closed == []
    artifact = ctx.run.outputs["issue_close.json"]
    assert artifact["error"] == "não foi possível consultar a issue no GitHub"
    assert ctx.summary()["issue_closed"] is False


def test_pr_fechado_sem_merge_nao_fecha_a_issue(github):
    github.views = [pr_info(state="CLOSED")]
    ctx = run(make_ctx(issue=ISSUE))
    assert ctx.run.status == RunStatus.ERROR
    assert github.state_calls == [] and github.closed == []
    assert "issue_close.json" not in ctx.run.outputs


def test_tarefa_manual_mesclada_nao_mexe_em_issue(github):
    github.views = [pr_info(state="MERGED")]
    ctx = run(make_ctx())
    assert ctx.run.status == RunStatus.DONE
    assert github.state_calls == [] and github.closed == []
    assert "issue_close.json" not in ctx.run.outputs
    assert ctx.summary()["issue_closed"] is False
    pr = ctx.run.outputs["pr_result.json"]
    assert asyncio.run(close_source_issue(ctx, pr)) is None


def test_fechar_de_novo_depois_de_sucesso_nao_chama_o_gh(github):
    github.views = [pr_info(state="MERGED")]
    ctx = run(make_ctx(issue=ISSUE))
    pr = ctx.run.outputs["pr_result.json"]
    result = asyncio.run(close_source_issue(ctx, pr))
    assert result["closed"] is True
    assert github.state_calls == [7]
    assert github.closed == [(7, COMMENT)]


def test_fechar_de_novo_depois_de_falha_nao_repete_o_comentario(github):
    github.views = [pr_info(state="MERGED")]
    github.close_result = (False, "HTTP 502")
    ctx = run(make_ctx(issue=ISSUE))
    pr = ctx.run.outputs["pr_result.json"]
    github.close_result = (True, "")
    result = asyncio.run(close_source_issue(ctx, pr))
    assert github.closed == [(7, COMMENT), (7, "")]
    assert result["closed"] is True and result["error"] == ""
    assert ctx.run.outputs["issue_close.json"]["closed"] is True
    assert ctx.summary()["issue_closed"] is True


def test_issue_state_interpreta_a_saida_do_gh(monkeypatch):
    monkeypatch.undo()
    calls = []

    def gh_open(repo, *args):
        calls.append(args)
        return 0, '{"state": "open"}'
    monkeypatch.setattr(github_mod, "_gh", gh_open)
    assert github_mod.issue_state(None, 7) == "OPEN"
    assert calls[-1] == ("issue", "view", "7", "--json", "state")
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (0, '{"state": "CLOSED"}'))
    assert github_mod.issue_state(None, 7) == "CLOSED"
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (1, "HTTP 404"))
    assert github_mod.issue_state(None, 7) is None
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (0, "não é json"))
    assert github_mod.issue_state(None, 7) is None
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (0, "{}"))
    assert github_mod.issue_state(None, 7) is None


def test_close_issue_so_comenta_quando_ha_comentario(monkeypatch):
    monkeypatch.undo()
    calls = []

    def gh_ok(repo, *args):
        calls.append(args)
        return 0, " fechada \n"
    monkeypatch.setattr(github_mod, "_gh", gh_ok)
    assert github_mod.close_issue(None, 7, "Fechada pela esteira") == (True, "fechada")
    assert calls[-1] == ("issue", "close", "7", "--comment", "Fechada pela esteira")
    assert github_mod.close_issue(None, 7) == (True, "fechada")
    assert calls[-1] == ("issue", "close", "7")
    monkeypatch.setattr(github_mod, "_gh", lambda repo, *a: (1, "HTTP 502\n"))
    assert github_mod.close_issue(None, 7, "x") == (False, "HTTP 502")
