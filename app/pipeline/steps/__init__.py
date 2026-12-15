"""Registro das etapas implementadas.

Cada import executa o ``@register(...)`` do módulo, populando ``HANDLERS`` na
engine. À medida que novas tasks são construídas, novos imports são adicionados.
"""
from app.pipeline.steps import step01_input  # noqa: F401
from app.pipeline.steps import step02_analyst  # noqa: F401
from app.pipeline.steps import step03_planner  # noqa: F401
from app.pipeline.steps import step04_checkpoint  # noqa: F401
from app.pipeline.steps import step05_branch  # noqa: F401
from app.pipeline.steps import step05b_docker  # noqa: F401
from app.pipeline.steps import step06_coder  # noqa: F401
from app.pipeline.steps import step07_tests  # noqa: F401
from app.pipeline.steps import step08_reviewer  # noqa: F401
from app.pipeline.steps import step09_lint  # noqa: F401
from app.pipeline.steps import step10_push_pr  # noqa: F401
from app.pipeline.steps import step11_ci  # noqa: F401
