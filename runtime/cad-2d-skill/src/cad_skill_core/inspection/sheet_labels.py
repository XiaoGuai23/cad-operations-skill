"""Read-only layout instances for project layer, text and title field checks."""
from __future__ import annotations

from math import isfinite

from ezdxf.math import Matrix44, Vec3

from cad_skill_core.dxf_safety import (
    DEFAULT_MAX_DXF_ENTITIES, DEFAULT_MAX_INSERT_ARRAY_CELLS, DXFBombError,
)
from cad_skill_core.inspection.project_editability import _layer


def _array_cells(insert, world, handle, cells):
    """Place MINSERT cells without copying entities or losing their source handles."""
    dxf = insert.dxf
    rows, cols = max(1, dxf.row_count), max(1, dxf.column_count)
    if rows * cols == 1:
        yield handle, world, cells
        return
    cells *= rows * cols
    if cells > DEFAULT_MAX_INSERT_ARRAY_CELLS:
        raise DXFBombError(f"Nested MINSERT cell limit exceeded at #{handle}")
    # Spacing is in the insert OCS, rotated with the grid but not scaled.
    for row in range(rows if dxf.row_spacing else 1):
        for col in range(cols if dxf.column_spacing else 1):
            outer = None
            if world is not None:
                offset = Vec3(col * dxf.column_spacing, row * dxf.row_spacing).rotate_deg(dxf.rotation)
                delta = insert.ocs().to_wcs(offset)
                outer = Matrix44.translate(*delta) @ world
            yield f"{handle}[{row},{col}]", outer, cells


def iter_sheet_entities(doc, *, title_layouts, audit_all):
    """Walk only referenced contents, preserving each instance and its effective layer.

    A dimension's display block participates in the layer and damage audits,
    but its generated labels are never independent title field evidence.
    """
    printable = {
        layer.dxf.name.casefold() for layer in doc.layers
        if layer.is_on() and not layer.is_frozen() and layer.dxf.plot
        and layer.dxf.name.casefold() != "defpoints" and layer.transparency < 1
    }
    remaining = DEFAULT_MAX_DXF_ENTITIES

    def consume(count):
        nonlocal remaining
        remaining -= count
        if remaining < 0:
            raise DXFBombError("Sheet inspection exceeded the expanded DXF entity limit")

    def walk(entities, parent_layer, world, path, ancestors, cells):
        for entity in entities:
            if not entity.is_alive:
                continue
            kind = entity.dxftype()
            consume(max(1, entity.mcount) if kind == "INSERT" else 1)
            handle = entity.dxf.handle
            layer = _layer(entity)
            if layer == "0":
                layer = parent_layer
            at = {"layout": layout.name, "layer": layer, "handle": handle,
                  "instance_path": [*path, handle]}
            # A missing matrix means this branch cannot supply plotted title fields.
            matrix = world
            if matrix is not None and kind in {"INSERT", "TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
                if (layer.casefold() not in printable or entity.dxf.get("invisible", 0)
                        or getattr(entity, "is_invisible", False) or entity.transparency >= 1):
                    matrix = None
            yield entity, at, matrix
            if kind not in {"INSERT", "DIMENSION"}:
                continue
            name = entity.dxf.name if kind == "INSERT" else entity.dxf.get("geometry", "")
            block = doc.blocks.get(name) if name else None
            if block is not None:
                # The file-level INSERT graph guard does not cover DIMENSION edges.
                if name.casefold() in ancestors or len(ancestors) >= 64:
                    raise DXFBombError(f"Cyclic or over-deep sheet block reference at #{handle}")
                chain = ancestors | {name.casefold()}
            if kind == "DIMENSION":
                if block is not None and audit_all:
                    yield from walk(block, layer, None, (*path, handle), chain, cells)
                continue
            local = entity.matrix44() if matrix is not None else None
            for key, outer, count in _array_cells(entity, matrix, handle, cells):
                # Attached ATTRIBs already carry the reference's own placement.
                child_path = (*path, key)
                yield from walk(entity.attribs, layer, outer, child_path, ancestors, count)
                if block is not None:
                    child = local @ outer if local is not None else None
                    yield from walk(block, layer, child, child_path, chain, count)

    for layout in doc.layouts:
        titles = layout.name.casefold() in title_layouts
        if titles or audit_all:
            yield from walk(layout, "0", Matrix44() if titles else None, (), set(), 1)


def title_anchors_mm(entity, matrix, factor):
    """Resolve alignment points in model space, including both ends of FIT/ALIGNED text."""
    if getattr(entity, "has_embedded_mtext_entity", False):
        entity = entity.virtual_mtext_entity()
    if entity.dxftype() == "MTEXT":
        points = [entity.dxf.insert]
    else:
        _, start, end = entity.get_placement()
        points = [entity.ocs().to_wcs(p) for p in (start, end) if p is not None]
    anchors = [[p.x * factor, p.y * factor] for p in matrix.transform_vertices(points)]
    if not all(isfinite(x) and isfinite(y) for x, y in anchors):
        raise DXFBombError("Non-finite title field coordinates")
    return anchors
