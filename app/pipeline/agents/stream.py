"""Módulo mantido por compatibilidade.

``Activity`` agora faz parte do contrato comum dos provedores (``app/pipeline/llm/base.py``)
e o parser do ``stream-json`` (``StreamParser`` e ``parse_line``) é do provedor
``claude_cli`` (``app/pipeline/llm/claude_cli.py``). Os nomes continuam importáveis daqui,
com a mesma identidade de classe.
"""
from app.pipeline.llm.base import Activity
from app.pipeline.llm.claude_cli import StreamParser, parse_line

__all__ = ["Activity", "StreamParser", "parse_line"]
