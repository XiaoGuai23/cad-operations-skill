"""Lossless DWG <-> DXF structural equivalence verifier and round-trip audit builder."""

from __future__ import annotations

from collections import Counter
import hashlib
import json
from math import isclose
from pathlib import Path
from typing import Any

from .models import DWGRoundTripIssue, DWGRoundTripReport

_SYSTEM_LAYERS = frozenset({"0", "defpoints"})
_BUILTIN_STYLES = frozenset({"standard", "annotative"})
_BUILTIN_DIMSTYLES = frozenset({"standard", "iso-25", "annotative", "ezdxf"})
_ACIS_ENTITY_TYPES = frozenset({"3DSOLID", "BODY", "REGION"})


def _inspect_acis_entity(entity) -> dict[str, Any]:
    """Extract ACIS geometry presence, vertex count (when parseable), and payload digest."""
    sab_bytes = bytes(getattr(entity, "sab", b"") or b"")
    sat_lines = [str(ln).strip() for ln in (getattr(entity, "sat", ()) or ()) if str(ln).strip()]
    has_raw_payload = bool(sab_bytes) or bool(sat_lines)
    body_count = 0
    vertex_count = 0
    if has_raw_payload:
        try:
            from ezdxf.acis import api as acis_api

            bodies = list(acis_api.load_dxf(entity))
            body_count = len(bodies)
            for body in bodies:
                meshes = acis_api.mesh_from_body(body)
                vertex_count += sum(len(m.vertices) for m in meshes)
        except Exception:
            pass
    has_geometry = bool(vertex_count > 0 or body_count > 0 or has_raw_payload)
    if sab_bytes:
        digest = hashlib.sha256(sab_bytes).hexdigest()[:16]
    elif sat_lines:
        digest = hashlib.sha256("\n".join(sat_lines).encode("utf-8")).hexdigest()[:16]
    else:
        digest = "empty"
    return {
        "type": entity.dxftype(),
        "handle": str(getattr(entity.dxf, "handle", "")),
        "layer": str(entity.dxf.get("layer", "0")),
        "has_geometry": has_geometry,
        "body_count": body_count,
        "vertex_count": vertex_count,
        "payload_digest": digest,
    }


def _hatch_style_signature(entity) -> dict[str, Any]:
    """Capture HATCH fill/color/gradient fidelity so monochrome/gradient degradation is caught."""
    grad_obj = getattr(entity, "gradient", None)
    grad_sig: dict[str, Any] | None = None
    if grad_obj is not None and int(getattr(grad_obj, "kind", 0) or 0) > 0:
        c1 = getattr(grad_obj, "color1", None)
        c2 = getattr(grad_obj, "color2", None)
        grad_sig = {
            "kind": int(getattr(grad_obj, "kind", 1)),
            "name": str(getattr(grad_obj, "name", "")).upper(),
            "one_color": int(getattr(grad_obj, "one_color", 0)),
            "color1": tuple(int(v) for v in c1) if c1 is not None else None,
            "aci1": getattr(grad_obj, "aci1", None),
            "color2": tuple(int(v) for v in c2) if c2 is not None else None,
            "aci2": getattr(grad_obj, "aci2", None),
        }
    rgb_val = getattr(entity, "rgb", None)
    return {
        "layer": str(entity.dxf.get("layer", "0")).upper(),
        "pattern_name": str(entity.dxf.get("pattern_name", "SOLID")).upper(),
        "solid_fill": int(entity.dxf.get("solid_fill", 1)),
        "color": int(entity.dxf.get("color", 256)),
        "rgb": tuple(int(v) for v in rgb_val) if rgb_val is not None else None,
        "gradient": grad_sig,
    }


def _viewport_signature(entity) -> dict[str, Any]:
    """Capture PaperSpace VIEWPORT clipping frame, model view height, and ON/OFF visibility state."""
    center = entity.dxf.get("center", (0.0, 0.0, 0.0))
    view_center = entity.dxf.get("view_center_point", (0.0, 0.0, 0.0))
    status_code = int(entity.dxf.get("status", 1))
    flags = int(entity.dxf.get("flags", 0))
    frozen = sorted(str(lyr).upper() for lyr in getattr(entity, "frozen_layers", ()))
    return {
        "center": [round(float(center[0]), 3), round(float(center[1]), 3)],
        "width": round(float(entity.dxf.get("width", 0.0)), 3),
        "height": round(float(entity.dxf.get("height", 0.0)), 3),
        "view_center": [round(float(view_center[0]), 3), round(float(view_center[1]), 3)],
        "view_height": round(float(entity.dxf.get("view_height", 0.0)), 3),
        "is_on": bool(status_code > 0 and not (flags & 0x20000)),
        "status_on": bool(status_code > 0),
        "flag_turned_off": bool(flags & 0x20000),
        "frozen_layers": frozen,
    }


def _edit_geometry_digest(doc) -> str:
    """Compare common editable geometry without relying on entity handles or serialization order."""

    def point(coords):
        return tuple(round(float(v), 6) or 0.0 for v in coords)

    spaces = [(("layout", layout.name.casefold()), layout) for layout in doc.layouts]
    spaces.extend(
        (("block", block.name.casefold()), block)
        for block in doc.blocks if not block.name.startswith("*")
    )
    records = []
    for scope, entities in spaces:
        for entity in entities:
            kind = entity.dxftype()
            if kind == "LINE":
                geometry = sorted([point(entity.dxf.start), point(entity.dxf.end)])
            elif kind in {"CIRCLE", "ARC"}:
                geometry = [point(entity.dxf.center), round(entity.dxf.radius, 6), point(entity.dxf.extrusion)]
                if kind == "ARC":
                    geometry.extend([round(entity.dxf.start_angle % 360, 6), round(entity.dxf.end_angle % 360, 6)])
            elif kind == "LWPOLYLINE":
                geometry = [entity.closed, round(entity.dxf.elevation, 6), [point(v) for v in entity.get_points("xyseb")]]
            elif kind == "INSERT":
                geometry = [
                    entity.dxf.name.casefold(), point(entity.dxf.insert), round(entity.dxf.rotation % 360, 6),
                    point((entity.dxf.xscale, entity.dxf.yscale, entity.dxf.zscale)),
                    sorted((a.dxf.tag.casefold(), a.dxf.text, point(a.dxf.insert)) for a in entity.attribs),
                ]
            elif kind == "TEXT":
                geometry = [point(entity.dxf.insert), entity.dxf.text]
            elif kind == "MTEXT":
                geometry = [point(entity.dxf.insert), entity.plain_text()]
            elif kind == "DIMENSION":
                geometry = [point(entity.dxf.defpoint), entity.dxf.get("text", "") or "<>"]
                for name in ("defpoint2", "defpoint3", "defpoint4"):
                    if entity.dxf.hasattr(name):
                        geometry.append(point(entity.dxf.get(name)))
            elif kind in _ACIS_ENTITY_TYPES:
                acis_info = _inspect_acis_entity(entity)
                geometry = [acis_info["has_geometry"], acis_info["body_count"], acis_info["vertex_count"]]
            elif kind == "HATCH":
                geometry = [_hatch_style_signature(entity), len(entity.paths)]
            elif kind == "VIEWPORT":
                geometry = [_viewport_signature(entity)]
            else:
                continue
            records.append(json.dumps([scope, kind, entity.dxf.layer.casefold(), geometry], separators=(",", ":")))
    return hashlib.sha256("\n".join(sorted(records)).encode()).hexdigest()


def _summarize_dxf_structure(path: Path, compare_edit_geometry: bool) -> tuple[dict[str, Any], list[DWGRoundTripIssue]]:
    import ezdxf
    from ezdxf import bbox

    doc = ezdxf.readfile(path)
    audit = doc.audit()
    issues: list[DWGRoundTripIssue] = []
    if audit.has_errors:
        issues.append(
            DWGRoundTripIssue(
                code="DXF_AUDIT_ERRORS",
                severity="error",
                category="audit",
                message=f"DXF audit reported {len(audit.errors)} error(s) in {path.name}",
                details={"error_count": len(audit.errors)},
            )
        )

    layers: dict[str, dict[str, Any]] = {}
    for layer in doc.layers:
        name = str(layer.dxf.name)
        if name.casefold() in _SYSTEM_LAYERS:
            continue
        layers[name.upper()] = {
            "name": name,
            "color": int(layer.color),
            "linetype": str(layer.dxf.linetype).upper(),
            "lineweight": int(layer.dxf.lineweight),
        }

    user_blocks = sorted(
        str(blk.name).upper()
        for blk in doc.blocks
        if not str(blk.name).startswith("*")
    )
    layouts = sorted(str(layout.name) for layout in doc.layouts)
    text_styles = sorted(
        str(st.dxf.name).upper()
        for st in doc.styles
        if str(st.dxf.name).casefold() not in _BUILTIN_STYLES
    )
    dim_styles = sorted(
        str(ds.dxf.name).upper()
        for ds in doc.dimstyles
        if str(ds.dxf.name).casefold() not in _BUILTIN_DIMSTYLES
        and not str(ds.dxf.name).upper().startswith("EZ_")
    )

    msp = doc.modelspace()
    entity_counts = dict(sorted(Counter(ent.dxftype() for ent in msp).items()))
    ext = bbox.extents(msp)
    extents_mm: list[float] | None = None
    if ext.has_data:
        extents_mm = [
            round(float(ext.extmin.x), 4),
            round(float(ext.extmin.y), 4),
            round(float(ext.extmax.x), 4),
            round(float(ext.extmax.y), 4),
        ]

    acis_entities: list[dict[str, Any]] = []
    hatch_styles: list[dict[str, Any]] = []
    paperspace_layouts: dict[str, dict[str, Any]] = {}

    for layout in doc.layouts:
        lname = str(layout.name)
        is_model = lname.casefold() == "model"
        for ent in layout:
            kind = ent.dxftype()
            if kind in _ACIS_ENTITY_TYPES:
                acis_entities.append({"scope": f"layout:{lname}", **_inspect_acis_entity(ent)})
            elif kind == "HATCH":
                hatch_styles.append({"scope": f"layout:{lname.casefold()}", **_hatch_style_signature(ent)})
        if not is_model:
            ps_counts = dict(sorted(Counter(e.dxftype() for e in layout if e.dxftype() != "VIEWPORT").items()))
            vps = sorted(
                (_viewport_signature(vp) for vp in layout.viewports()),
                key=lambda item: (item["center"][0], item["center"][1], item["width"], item["height"]),
            )
            paperspace_layouts[lname] = {
                "entity_counts": ps_counts,
                "viewports": vps,
            }

    for blk in doc.blocks:
        bname = str(blk.name)
        if bname.startswith("*"):
            continue
        for ent in blk:
            kind = ent.dxftype()
            if kind in _ACIS_ENTITY_TYPES:
                acis_entities.append({"scope": f"block:{bname}", **_inspect_acis_entity(ent)})
            elif kind == "HATCH":
                hatch_styles.append({"scope": f"block:{bname.casefold()}", **_hatch_style_signature(ent)})

    summary = {
        "dxf_version": doc.dxfversion,
        "units": int(doc.header.get("$INSUNITS", 0)),
        "layers": layers,
        "user_blocks": user_blocks,
        "layouts": layouts,
        "paperspace_layouts": paperspace_layouts,
        "text_styles": text_styles,
        "dim_styles": dim_styles,
        "entity_counts": entity_counts,
        "total_entities": sum(entity_counts.values()),
        "extents_mm": extents_mm,
        "acis_entities": acis_entities,
        "hatch_styles": hatch_styles,
    }
    if compare_edit_geometry:
        summary["edit_geometry_digest"] = _edit_geometry_digest(doc)
    return summary, issues


def verify_dxf_structural_equivalence(
    before_dxf: Path,
    after_dxf: Path,
    *,
    bbox_tolerance_mm: float = 0.5,
    compare_edit_geometry: bool = False,
    output_report_path: Path | None = None,
) -> DWGRoundTripReport:
    """Verify that layers, blocks, layouts, styles, entities, and extents survive DWG <-> DXF round-trip."""

    before_resolved = Path(before_dxf).expanduser().resolve(strict=True)
    after_resolved = Path(after_dxf).expanduser().resolve(strict=True)

    before_sum, before_issues = _summarize_dxf_structure(before_resolved, compare_edit_geometry)
    after_sum, after_issues = _summarize_dxf_structure(after_resolved, compare_edit_geometry)
    issues: list[DWGRoundTripIssue] = [*before_issues, *after_issues]

    if compare_edit_geometry and (
        before_sum["units"] != after_sum["units"]
        or before_sum["edit_geometry_digest"] != after_sum["edit_geometry_digest"]
    ):
        issues.append(DWGRoundTripIssue(
            code="ROUNDTRIP_EDIT_GEOMETRY_CHANGED", severity="error", category="entities",
            message="Drawing units or editable geometry changed during DWG round-trip",
        ))

    # 1. Layer table check
    b_layers: dict[str, dict[str, Any]] = before_sum["layers"]
    a_layers: dict[str, dict[str, Any]] = after_sum["layers"]
    missing_layers = sorted(set(b_layers) - set(a_layers))
    if missing_layers:
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_MISSING_LAYERS",
                severity="error",
                category="layers",
                message=f"Round-tripped DXF lost {len(missing_layers)} user layer(s): {missing_layers}",
                details={"missing_layers": missing_layers},
            )
        )
    for lyr_key in sorted(set(b_layers) & set(a_layers)):
        b_l, a_l = b_layers[lyr_key], a_layers[lyr_key]
        if b_l["color"] != a_l["color"] or b_l["linetype"] != a_l["linetype"]:
            issues.append(
                DWGRoundTripIssue(
                    code="ROUNDTRIP_LAYER_STYLE_DRIFT",
                    severity="warning",
                    category="layers",
                    message=f"Layer {b_l['name']} color/linetype drifted: before={b_l} vs after={a_l}",
                    details={"layer": b_l["name"], "before": b_l, "after": a_l},
                )
            )

    # 2. User block definitions
    missing_blocks = sorted(set(before_sum["user_blocks"]) - set(after_sum["user_blocks"]))
    if missing_blocks:
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_MISSING_BLOCKS",
                severity="error",
                category="blocks",
                message=f"Round-tripped DXF lost user block definition(s): {missing_blocks}",
                details={"missing_blocks": missing_blocks},
            )
        )

    # 3. Paperspace / modelspace layouts
    missing_layouts = sorted(set(before_sum["layouts"]) - set(after_sum["layouts"]))
    if missing_layouts:
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_MISSING_LAYOUTS",
                severity="error",
                category="layouts",
                message=f"Round-tripped DXF lost layout(s): {missing_layouts}",
                details={"missing_layouts": missing_layouts},
            )
        )

    # 4. Text styles & DimStyles
    missing_styles = sorted(set(before_sum["text_styles"]) - set(after_sum["text_styles"]))
    missing_dimstyles = sorted(set(before_sum["dim_styles"]) - set(after_sum["dim_styles"]))
    if missing_styles or missing_dimstyles:
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_MISSING_STYLES",
                severity="warning",
                category="styles",
                message=f"Style drift across round-trip: missing text_styles={missing_styles}, dim_styles={missing_dimstyles}",
                details={"missing_text_styles": missing_styles, "missing_dim_styles": missing_dimstyles},
            )
        )

    # 5. Modelspace entity counts per DXF type
    b_counts: dict[str, int] = before_sum["entity_counts"]
    a_counts: dict[str, int] = after_sum["entity_counts"]
    all_types = sorted(set(b_counts) | set(a_counts))
    count_diffs = {
        t: {"before": b_counts.get(t, 0), "after": a_counts.get(t, 0)}
        for t in all_types
        if b_counts.get(t, 0) != a_counts.get(t, 0)
    }
    if count_diffs:
        # Losing primary entities is an error; pure auxiliary additions are warnings
        lost_any = any(v["after"] < v["before"] for v in count_diffs.values())
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_ENTITY_COUNT_CHANGED",
                severity="error" if lost_any else "warning",
                category="entities",
                message=f"Modelspace entity counts changed across round-trip: {count_diffs}",
                details={"differences": count_diffs},
            )
        )

    # 5b. ACIS 3DSOLID / BODY / REGION geometry payload preservation
    b_acis = [item for item in before_sum.get("acis_entities", []) if item.get("has_geometry")]
    a_acis_all = after_sum.get("acis_entities", [])
    a_acis = [item for item in a_acis_all if item.get("has_geometry")]
    b_acis_verts = sum(int(item.get("vertex_count", 0)) for item in b_acis)
    a_acis_verts = sum(int(item.get("vertex_count", 0)) for item in a_acis)
    if len(a_acis) < len(b_acis) or (b_acis_verts > 0 and a_acis_verts < b_acis_verts):
        empty_after = [item for item in a_acis_all if not item.get("has_geometry")]
        lost_labels = [
            f"{item['type']}(handle=#{item['handle']}, layer={item['layer']}, scope={item['scope']}, vertices={item['vertex_count']})"
            for item in b_acis
        ]
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_ACIS_GEOMETRY_LOST",
                severity="error",
                category="entities",
                message=(
                    f"ACIS solid geometry became empty or lost vertices across round-trip "
                    f"(before={len(b_acis)} solid(s)/{b_acis_verts} verts -> after={len(a_acis)} solid(s)/{a_acis_verts} verts); "
                    f"source entities: {', '.join(lost_labels)}"
                ),
                details={
                    "source_solids": b_acis,
                    "readback_solids": a_acis_all,
                    "empty_readback_solids": empty_after,
                    "lost_entities": lost_labels,
                },
            )
        )

    # 5c. PaperSpace layout entity counts & VIEWPORT ON/OFF visibility fidelity
    b_ps: dict[str, dict[str, Any]] = before_sum.get("paperspace_layouts", {})
    a_ps: dict[str, dict[str, Any]] = after_sum.get("paperspace_layouts", {})
    for lname in sorted(set(b_ps) & set(a_ps)):
        b_lay, a_lay = b_ps[lname], a_ps[lname]
        if b_lay["entity_counts"] != a_lay["entity_counts"]:
            issues.append(
                DWGRoundTripIssue(
                    code="ROUNDTRIP_PAPERSPACE_ENTITIES_CHANGED",
                    severity="error",
                    category="layouts",
                    message=(
                        f"PaperSpace layout '{lname}' entity counts changed across round-trip: "
                        f"before={b_lay['entity_counts']} vs after={a_lay['entity_counts']}"
                    ),
                    details={"layout": lname, "before": b_lay["entity_counts"], "after": a_lay["entity_counts"]},
                )
            )
        b_vps = b_lay["viewports"]
        a_vps = a_lay["viewports"]
        vp_mismatch = len(b_vps) != len(a_vps)
        if not vp_mismatch:
            for b_vp, a_vp in zip(b_vps, a_vps, strict=True):
                if (
                    b_vp["status_on"] != a_vp["status_on"]
                    or b_vp["is_on"] != a_vp["is_on"]
                    or b_vp["frozen_layers"] != a_vp["frozen_layers"]
                    or abs(b_vp["center"][0] - a_vp["center"][0]) > bbox_tolerance_mm
                    or abs(b_vp["center"][1] - a_vp["center"][1]) > bbox_tolerance_mm
                    or abs(b_vp["width"] - a_vp["width"]) > bbox_tolerance_mm
                    or abs(b_vp["height"] - a_vp["height"]) > bbox_tolerance_mm
                ):
                    vp_mismatch = True
                    break
        if vp_mismatch:
            issues.append(
                DWGRoundTripIssue(
                    code="ROUNDTRIP_PAPERSPACE_VIEWPORT_DRIFT",
                    severity="error",
                    category="layouts",
                    message=(
                        f"PaperSpace layout '{lname}' VIEWPORT visibility/clipping changed across round-trip: "
                        f"before={b_vps} vs after={a_vps}"
                    ),
                    details={"layout": lname, "before_viewports": b_vps, "after_viewports": a_vps},
                )
            )

    # 5d. HATCH gradient & true-color fidelity
    def _hatch_counter(items: list[dict[str, Any]]) -> Counter[str]:
        return Counter(json.dumps(it, sort_keys=True, separators=(",", ":")) for it in items)

    b_hatches = before_sum.get("hatch_styles", [])
    a_hatches = after_sum.get("hatch_styles", [])
    if _hatch_counter(b_hatches) != _hatch_counter(a_hatches):
        b_has_grad_or_rgb = any(it.get("gradient") is not None or it.get("rgb") is not None for it in b_hatches)
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_HATCH_STYLE_LOST",
                severity="error" if b_has_grad_or_rgb or len(a_hatches) < len(b_hatches) else "warning",
                category="entities",
                message="HATCH gradient or color style changed/degraded across DWG round-trip",
                details={"before_hatches": b_hatches, "after_hatches": a_hatches},
            )
        )

    # 6. Bounding box extents check
    b_ext = before_sum["extents_mm"]
    a_ext = after_sum["extents_mm"]
    if b_ext is not None and a_ext is not None:
        max_delta = max(abs(bv - av) for bv, av in zip(b_ext, a_ext, strict=True))
        if not isclose(max_delta, 0.0, abs_tol=bbox_tolerance_mm) and max_delta > bbox_tolerance_mm:
            issues.append(
                DWGRoundTripIssue(
                    code="ROUNDTRIP_EXTENTS_DRIFT",
                    severity="error",
                    category="extents",
                    message=(
                        f"Modelspace extents drifted by {max_delta:.4f} mm "
                        f"(limit {bbox_tolerance_mm} mm): before={b_ext}, after={a_ext}"
                    ),
                    details={"before_extents_mm": b_ext, "after_extents_mm": a_ext, "max_delta_mm": round(max_delta, 4)},
                )
            )
    elif (b_ext is None) != (a_ext is None):
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_EXTENTS_MISSING",
                severity="error",
                category="extents",
                message=f"Modelspace extents presence changed: before={b_ext}, after={a_ext}",
            )
        )

    has_error = any(i.severity == "error" for i in issues)
    report = DWGRoundTripReport(
        status="failed" if has_error else "passed",
        before_path=str(before_resolved),
        after_path=str(after_resolved),
        before_summary=before_sum,
        after_summary=after_sum,
        issues=tuple(issues),
    )

    if output_report_path is not None:
        out = Path(output_report_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return report
