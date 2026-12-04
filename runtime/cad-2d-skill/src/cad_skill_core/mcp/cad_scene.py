"""Re-export interactive 2D CAD vector scene & diff extractors from `cad_skill_core.rendering.vector_scene`."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ezdxf import bbox
from cad_skill_core.rendering import vector_scene as _vs
from cad_skill_core.rendering.vector_scene import (
    _ACI_DARK_HEX,
    _ACI_LIGHT_HEX,
    _aci_colors,
    _arc_extent_points,
    _describe_root_entity,
    _extract_primitive_items,
    _primitive_bounds,
    _referenced_block_signature,
    _snapshot_block_tree,
    compute_dxf_vector_diff,
    depth_guard_ok,
)

_SCENE_PRIMITIVE_LIMIT = _vs._SCENE_PRIMITIVE_LIMIT


def extract_dxf_vector_scene(
    dxf_path: Path,
    *,
    sha256: str | None = None,
    layout_name: str = "Model",
    allowed_xref_roots: tuple[Path, ...] = (),
    xref_validator: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Read a DXF and return layer metadata, millimetre extents, entity metadata, and interactive vector primitives."""
    return _vs.extract_dxf_vector_scene(
        dxf_path,
        sha256=sha256,
        layout_name=layout_name,
        allowed_xref_roots=allowed_xref_roots,
        primitive_limit=_SCENE_PRIMITIVE_LIMIT,
        xref_validator=xref_validator,
    )


__all__ = [
    "_ACI_DARK_HEX",
    "_ACI_LIGHT_HEX",
    "_SCENE_PRIMITIVE_LIMIT",
    "_aci_colors",
    "_arc_extent_points",
    "_describe_root_entity",
    "_extract_primitive_items",
    "_primitive_bounds",
    "_referenced_block_signature",
    "_snapshot_block_tree",
    "bbox",
    "compute_dxf_vector_diff",
    "depth_guard_ok",
    "extract_dxf_vector_scene",
]
