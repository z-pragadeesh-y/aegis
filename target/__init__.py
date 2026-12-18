"""Target backend selector driven by AEGIS_TARGET=sim|docker (default: sim)."""

import os
from typing import Optional

from target.base import TargetBackend
from target.docker_target import DockerTarget
from target.sim_target import SimTarget


def get_target(target_mode: Optional[str] = None) -> TargetBackend:
    mode = (target_mode if target_mode is not None else os.getenv("AEGIS_TARGET", "sim")).strip().lower()
    if mode == "sim":
        return SimTarget()
    if mode == "docker":
        return DockerTarget()
    raise ValueError(f"Invalid AEGIS_TARGET '{mode}'. Expected 'sim' or 'docker'.")


__all__ = ["TargetBackend", "SimTarget", "DockerTarget", "get_target"]
