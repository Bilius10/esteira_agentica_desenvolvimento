"""Runner de agente LLM com sessão isolada.

Cada invocação é uma sessão nova: recebe apenas o *system prompt* (a base
cognitiva ``agents/<agente>/CLAUDE.md``) e o conteúdo de entrada (o JSON da etapa
anterior). Nenhum histórico é compartilhado entre agentes.

A invocação usa o **CLI do Claude** (``claude -p``) já autenticado no ambiente,
reaproveitando o login/assinatura do usuário — não há chave de API no projeto.
Sem o CLI disponível, cada etapa cai na sua função de simulação determinística,
o que permite rodar/demonstrar a esteira inteira sem chamar agentes.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from app.config import AGENTS_DIR


@dataclass
class AgentResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def load_cognitive_base(agent: str) -> str:
    """Lê a base cognitiva isolada do agente (agents/<agent>/CLAUDE.md)."""
    path = AGENTS_DIR / agent / "CLAUDE.md"
    if path.exists():
        return path.read_text(encoding="utf-8")
    return f"Você é o agente {agent}. (base cognitiva não encontrada em {path})"


def cognitive_base_path(agent: str) -> str:
    return f"agents/{agent}/CLAUDE.md"


def resolve_system_prompt(agent: str, overrides: Optional[dict] = None) -> str:
    """System prompt do agente: usa a skill customizada do usuário se houver,
    senão cai no default (``agents/<agent>/CLAUDE.md``). Isso evita chumbar o
    prompt em código — o usuário escolhe pela UI."""
    if overrides:
        custom = (overrides.get(agent) or "").strip()
        if custom:
            return custom
    return load_cognitive_base(agent)


def default_skills() -> dict:
    """Mapa {agente: system_prompt_default} para os agentes que existem nesta
    branch (um diretório agents/<nome>/CLAUDE.md por agente). Serve a UI para
    pré-preencher os campos de skill editáveis."""
    result: dict[str, str] = {}
    if AGENTS_DIR.exists():
        for d in sorted(AGENTS_DIR.iterdir()):
            md = d / "CLAUDE.md"
            if d.is_dir() and md.exists():
                result[d.name] = md.read_text(encoding="utf-8")
    return result


_VALID_EFFORT = {"low", "medium", "high", "xhigh", "max"}


def claude_cli_path() -> Optional[str]:
    """Resolve o binário do CLI do Claude (o PATH de alguns shells não inclui
    ~/node/bin ou ~/.local/bin)."""
    found = shutil.which("claude")
    if found:
        return found
    for cand in (
        Path.home() / "node" / "bin" / "claude",
        Path.home() / ".local" / "bin" / "claude",
        Path.home() / ".claude" / "local" / "claude",
    ):
        if cand.exists():
            return str(cand)
    return None


def run_agent(
    model: str,
    system_prompt: str,
    user_message: str,
    effort: str = "medium",
    max_tokens: int = 4096,  # mantido por compat; o CLI gerencia a saída
) -> AgentResult:
    """Invoca um agente via CLI do Claude (``claude -p``) numa sessão isolada.

    Usa a autenticação do próprio CLI (login/assinatura do usuário no ambiente).
    Lança RuntimeError se o CLI não estiver disponível ou a chamada falhar — o
    chamador deve cair no modo simulado nesse caso.
    """
    claude = claude_cli_path()
    if not claude:
        raise RuntimeError("CLI do Claude indisponível — use o modo simulado.")

    args = [
        claude, "-p",
        "--system-prompt", system_prompt,
        "--output-format", "json",
    ]
    # "default" (ou vazio) => não passa --model: o CLI usa o modelo padrão da
    # conta. Aliases (opus/sonnet/haiku) resolvem sempre para a versão atual do
    # tier, então não há nome de versão fixo que possa ficar obsoleto.
    if model and model != "default":
        args += ["--model", model]
    if effort in _VALID_EFFORT:
        args += ["--effort", effort]

    proc = subprocess.run(
            args,
            input=user_message,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": os.environ.get("PATH", "") + ":" + str(Path(claude).parent)},
        )

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(f"CLI do Claude falhou (rc={proc.returncode}): {err}")

    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("resposta do CLI do Claude não é JSON válido") from exc

    if envelope.get("is_error") or envelope.get("subtype") not in (None, "success"):
        raise RuntimeError(f"CLI do Claude retornou erro: {str(envelope.get('result', ''))[:200]}")

    usage = envelope.get("usage") or {}
    return AgentResult(
        text=envelope.get("result", "") or "",
        input_tokens=int(usage.get("input_tokens", 0) or 0),
        output_tokens=int(usage.get("output_tokens", 0) or 0),
    )


def _build_agent_args(model: str, system_prompt: str, effort: str) -> tuple[list[str], dict[str, str]]:
    claude = claude_cli_path()
    if not claude:
        raise RuntimeError("CLI do Claude indisponível.")
    args = [claude, "-p", "--system-prompt", system_prompt, "--output-format", "json"]
    if model and model != "default":
        args += ["--model", model]
    if effort in _VALID_EFFORT:
        args += ["--effort", effort]
    env = {**os.environ, "PATH": os.environ.get("PATH", "") + ":" + str(Path(claude).parent)}
    return args, env


def _parse_agent_output(stdout: str, stderr: str, returncode: int) -> AgentResult:
    if returncode != 0:
        err = (stderr or stdout or "").strip()[:300]
        raise RuntimeError(f"CLI do Claude falhou (rc={returncode}): {err}")
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("resposta do CLI do Claude não é JSON válido") from exc
    if envelope.get("is_error") or envelope.get("subtype") not in (None, "success"):
        raise RuntimeError(f"CLI do Claude retornou erro: {str(envelope.get('result', ''))[:200]}")
    usage = envelope.get("usage") or {}
    return AgentResult(
        text=envelope.get("result", "") or "",
        input_tokens=int(usage.get("input_tokens", 0) or 0),
        output_tokens=int(usage.get("output_tokens", 0) or 0),
    )


async def run_agent_async(
    model: str,
    system_prompt: str,
    user_message: str,
    effort: str = "medium",
    max_tokens: int = 4096,
    ctx: Any = None,
) -> AgentResult:
    """Versão assíncrona de run_agent que permite cancelamento via ctx.request_stop()."""
    args, env = _build_agent_args(model, system_prompt, effort)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    if ctx is not None:
        ctx._agent_proc = proc
    try:
        stdout_bytes, stderr_bytes = await proc.communicate(input=user_message.encode())
    except asyncio.CancelledError:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=5)
        except (ProcessLookupError, asyncio.TimeoutError):
            proc.kill()
        raise
    finally:
        if ctx is not None:
            ctx._agent_proc = None
    stdout = stdout_bytes.decode(errors="replace")
    stderr = stderr_bytes.decode(errors="replace")
    return _parse_agent_output(stdout, stderr, proc.returncode)


def extract_json(text: str) -> Optional[dict]:
    """Extrai o primeiro objeto JSON de uma resposta do modelo."""
    text = text.strip()
    # bloco cercado ```json ... ```
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            candidate = text[start:end + 1]
    if candidate is None:
        return None
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


def is_simulated() -> bool:
    """True quando o CLI do Claude não está disponível no ambiente — nesse caso
    os agentes rodam em modo simulado (determinístico, sem chamadas reais)."""
    return claude_cli_path() is None


def estimate_tokens(*texts: str) -> int:
    """Estimativa grosseira (~4 chars/token) para o contador em modo simulado."""
    chars = sum(len(t) for t in texts)
    return max(1, chars // 4)
