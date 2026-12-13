"""Registro das etapas implementadas.

Cada import executa o ``@register(...)`` do módulo, populando ``HANDLERS`` na
engine. À medida que novas tasks são construídas, novos imports são adicionados.
"""
from app.pipeline.steps import step01_input  # noqa: F401
