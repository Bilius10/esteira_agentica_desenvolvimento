"""Remoção do que uma run deixa em disco: workspace, imagem Docker e artefatos."""
from __future__ import annotations

import shutil

from app import config
from app.processes import docker_ops


def remove_workspace(task_id: str) -> None:
    """Apaga o clone e a imagem. Os artefatos continuam disponíveis na UI."""
    workspace = config.WORKSPACES_DIR / task_id
    if workspace.exists():
        docker_ops.reclaim(docker_ops.image_tag(task_id), workspace)
        shutil.rmtree(workspace, ignore_errors=True)
    docker_ops.remove_images(task_id)


def remove_run(task_id: str) -> None:
    remove_workspace(task_id)
    shutil.rmtree(config.RUNS_DIR / task_id, ignore_errors=True)
