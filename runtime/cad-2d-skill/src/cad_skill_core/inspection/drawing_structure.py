"""Inspect the host drawing's block relationships and paper views without resolving xrefs."""
from __future__ import annotations

from typing import Any

from ezdxf import dynblkhelper
from ezdxf.document import Drawing
from ezdxf.entities import Viewport
from ezdxf.lldxf import const


def _viewport_record(viewport: Viewport) -> dict[str, Any]:
    data = viewport.dxf
    return {
        "handle": data.handle,
        "id": data.id,
        "role": "paper_overall" if data.id == 1 else "model_view",
        "layer": data.layer,
        "status": data.status,
        "paper_center": list(data.center)[:2],
        "paper_size": [data.width, data.height],
        "model_view_center_dcs": list(data.view_center_point)[:2],
        "view_direction_wcs": list(data.view_direction_vector),
        "view_target_wcs": list(data.view_target_point),
        "view_height": data.view_height,
        "view_twist_degrees": data.view_twist_angle,
        "model_to_paper_scale": viewport.get_scale() if data.view_height > 0 else None,
        "locked": bool(data.flags & const.VSF_LOCK_ZOOM),
        "clipping_boundary_handle": data.get("clipping_boundary_handle"),
        "frozen_layers": list(viewport.frozen_layers),
    }


def inspect_drawing_structure(doc: Drawing) -> dict[str, Any]:
    """List direct INSERT edges once per owning container, including unused definitions."""
    blocks: dict[str, dict[str, Any]] = {}
    for block in doc.blocks:
        if block.is_any_layout:
            continue
        record = block.block_record
        entry: dict[str, Any] = {
            "name": block.name,
            "block_record_handle": record.dxf.handle,
            "base_point": list(block.block.dxf.base_point),
            "references": [],
        }
        blocks[block.name.lower()] = entry
        if block.block.is_xref or block.block.is_xref_overlay:
            entry["xref"] = {
                "path": block.block.dxf.get("xref_path", ""),
                "mode": "overlay" if block.block.is_xref_overlay else "attachment",
            }
        if dynblkhelper.is_dynamic_block_definition(record):
            entry["dynamic"] = {"role": "definition", "marker": dynblkhelper.AcDbDynamicBlockGUID}
        elif record.has_xdata(dynblkhelper.AcDbBlockRepBTag):
            handle = dynblkhelper.get_dynamic_block_record_handle(record)
            target = doc.entitydb.get(handle.upper()) if handle else None
            entry["dynamic"] = {
                "role": "representation",
                "marker": dynblkhelper.AcDbBlockRepBTag,
                "definition_handle": handle or None,
                "definition_name": target.dxf.name if target is not None and target.dxftype() == "BLOCK_RECORD" else None,
            }

    layouts = {layout.block_record_handle: layout for layout in doc.layouts}
    unresolved = []
    for block in doc.blocks:
        layout = layouts.get(block.block_record_handle)
        for insert in block.query("INSERT"):
            name = insert.dxf.name
            edge = {
                "handle": insert.dxf.handle,
                "owner_kind": "layout" if layout is not None else "block",
                "owner_name": layout.name if layout is not None else block.name,
                "insert_ocs": list(insert.dxf.insert),
                "extrusion": list(insert.dxf.extrusion),
                "rotation_degrees": insert.dxf.rotation,
                "scale_xyz": [insert.dxf.xscale, insert.dxf.yscale, insert.dxf.zscale],
                "row_spacing": insert.dxf.row_spacing,
                "column_spacing": insert.dxf.column_spacing,
                "row_count": insert.dxf.row_count,
                "column_count": insert.dxf.column_count,
            }
            definition = blocks.get(name.lower())
            if definition is None:
                unresolved.append({"target_name": name, **edge})
            else:
                definition["references"].append(edge)

    return {
        "blocks": list(blocks.values()),
        "unresolved_inserts": unresolved,
        "paper_layouts": [
            {
                "name": layout.name,
                "viewports": [_viewport_record(viewport) for viewport in layout.query("VIEWPORT")],
            }
            for layout in doc.layouts if not layout.is_modelspace
        ],
    }
