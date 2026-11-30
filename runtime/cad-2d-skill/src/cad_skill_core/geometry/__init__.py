"""Declarative 2D geometry and deterministic DXF output."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .entities import DrawingEntity

if TYPE_CHECKING:
    from .dxf_writer import Bounds, GenerationResult, save_dxf_deterministic, write_dxf

__all__ = [
    "Bounds",
    "DrawingEntity",
    "GenerationResult",
    "save_dxf_deterministic",
    "write_dxf",
]

_LAZY_WRITER_EXPORTS = frozenset({"Bounds", "GenerationResult", "save_dxf_deterministic", "write_dxf"})


def __getattr__(name: str) -> Any:
    if name in _LAZY_WRITER_EXPORTS:
        from . import dxf_writer

        return getattr(dxf_writer, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
