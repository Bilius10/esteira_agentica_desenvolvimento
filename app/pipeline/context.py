"""Geração de arquivos .md de contexto para handoff entre agentes.

Cada agente produz um arquivo .md na pasta de contexto do run — o artefato
canônico do handoff (legível e exibido na UI). O orquestrador lê esse .md e
injeta o conteúdo no prompt do próximo agente, citando o arquivo de origem.
"""
from __future__ import annotations


def analyst_to_md(data: dict) -> str:
    files = "\n".join(f"- `{f}`" for f in data.get("impacted_files", [])) or "- (nenhum)"
    deps = "\n".join(f"- {d}" for d in data.get("dependencies", [])) or "- (nenhuma)"
    constraints = "\n".join(f"- {c}" for c in data.get("constraints", [])) or "- (nenhuma)"
    return f"""# Análise da Tarefa

**Task ID:** {data.get("task_id", "")}
**Complexidade:** {data.get("complexity", "média")}

## Escopo
{data.get("scope", "")}

## Arquivos impactados
{files}

## Dependências
{deps}

## Restrições
{constraints}

## Base Cognitiva
{data.get("cognitive_base", "")}
"""


def planner_to_md(data: dict) -> str:
    steps_md = ""
    for s in data.get("steps", []):
        steps_md += f"{s.get('order', '')}. **{s.get('action', '')}**\n"
        if s.get("file"):
            steps_md += f"   - Arquivo: `{s['file']}`\n"
        if s.get("why"):
            steps_md += f"   - Motivo: {s['why']}\n"
    return f"""# Plano de Implementação

**Task ID:** {data.get("task_id", "")}
**Branch:** `{data.get("branch_name", "")}`
**Aprovado por:** {data.get("approved_by", "pendente")}

## Passos
{steps_md or "(nenhum passo definido)"}

## Descrição do PR
{data.get("pr_description", "")}

## Base Cognitiva
{data.get("cognitive_base", "")}
"""


def coder_to_md(data: dict) -> str:
    files = "\n".join(f"- `{f}`" for f in data.get("files_changed", [])) or "- (nenhum)"
    tests = "\n".join(f"- `{f}`" for f in data.get("tests_written", [])) or "- (nenhum)"
    tc = data.get("toolchain", {})
    tc_section = ""
    if tc:
        tc_section = f"""## Toolchain
- **Nome:** {tc.get("name", "—")}
- **Build:** {" ".join(tc.get("build") or []) or "—"}
- **Test:** {" ".join(tc.get("test") or []) or "—"}
- **Format:** {" ".join(tc.get("format") or []) or "—"}
- **Lint:** {" ".join(tc.get("lint") or []) or "—"}
"""
    return f"""# Resultado da Implementação

**Task ID:** {data.get("task_id", "")}
**Tentativa:** {data.get("attempt", 1)}
**Status dos testes:** {data.get("test_result", "pendente")}

## Arquivos modificados
{files}

## Testes escritos
{tests}

{tc_section}
## Descrição do PR
{data.get("pr_description", "")}

## Base Cognitiva
{data.get("cognitive_base", "")}
"""


def pr_feedback_to_md(rounds: list[str]) -> str:
    body = "\n\n".join(f"## Rodada {i}\n{text}" for i, text in enumerate(rounds, 1))
    return f"""# Ajustes solicitados no PR

Pedidos feitos pelo usuário no PR, do mais antigo para o mais recente. Eles fazem
parte da tarefa e prevalecem sobre a descrição original em caso de conflito.

{body}
"""
