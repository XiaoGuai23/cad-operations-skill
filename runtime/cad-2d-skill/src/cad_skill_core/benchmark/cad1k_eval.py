"""Compatibility re-export wrapper for `cad_skill_core.benchmark.cad1k_harness`."""

from __future__ import annotations

from .cad1k_harness import (
    BUILTIN_CAD1K_TASKS,
    CAD1KTaskBundle,
    load_cad1k_task_bundle,
    run_cad1k_benchmark,
)

__all__ = [
    "BUILTIN_CAD1K_TASKS",
    "CAD1KTaskBundle",
    "load_cad1k_task_bundle",
    "run_cad1k_benchmark",
]
