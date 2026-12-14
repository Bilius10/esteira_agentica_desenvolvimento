"""Configuração compartilhada dos testes.

Os testes exercitam a lógica da esteira de forma determinística e offline.
Como o ambiente de dev tem o CLI do Claude instalado, ``is_simulated()`` seria
``False`` e os passos de agente fariam chamadas **reais** (lentas, não
determinísticas e que consomem tokens). O fixture abaixo força o modo simulado
em toda a suíte, neutralizando ``claude_cli_path()`` — assim os agentes usam
sempre o caminho heurístico que os testes verificam.
"""
import pytest

import app.pipeline.agents.base as agent_base


@pytest.fixture(autouse=True)
def _force_simulated(monkeypatch):
    # claude_cli_path() -> None faz is_simulated() retornar True em todo o código.
    monkeypatch.setattr(agent_base, "claude_cli_path", lambda: None)
