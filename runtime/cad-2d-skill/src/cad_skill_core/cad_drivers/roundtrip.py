"""Lossless DWG <-> DXF structural equivalence verifier and round-trip audit builder."""

from __future__ import annotations

from collections import Counter, OrderedDict
import copy
import hashlib
import json
from math import hypot, isclose, isfinite, tau, ulp
from pathlib import Path
import re
import threading
from typing import Any

from cad_skill_core.dxf_safety import BINARY_DXF_SENTINEL, read_dxf_private
from cad_skill_core.revision.common import atomic_write_text, sha256_file

from .models import DWGRoundTripIssue, DWGRoundTripReport

EDIT_GEOMETRY_SCHEMA = "cad-edit-geometry/v1"
_SYSTEM_LAYERS = frozenset({"0", "defpoints"})
_BUILTIN_STYLES = frozenset({"standard", "annotative"})
_BUILTIN_DIMSTYLES = frozenset({"standard", "iso-25", "annotative", "ezdxf"})
_ACIS_ENTITY_TYPES = frozenset({"3DSOLID", "BODY", "REGION"})
_INSUNITS_TO_MM: dict[int, float] = {
    1: 25.4,
    2: 304.8,
    3: 1_609_344.0,
    4: 1.0,
    5: 10.0,
    6: 1000.0,
    7: 1_000_000.0,
    8: 0.0000254,
    9: 0.0254,
    10: 914.4,
    12: 1e-6,
    13: 0.001,
    14: 100.0,
}


def _collect_visible_texts(entities) -> list[str]:
    texts: list[str] = []
    for ent in entities:
        kind = ent.dxftype()
        if kind == "TEXT":
            val = str(ent.dxf.get("text", ""))
            if val:
                texts.append(val)
        elif kind == "MTEXT":
            val = ent.plain_text()
            if val:
                texts.append(val)
        elif kind in {"ATTRIB", "ATTDEF"}:
            val = str(ent.dxf.get("text", ""))
            if val:
                texts.append(val)
        elif kind == "INSERT":
            for att in getattr(ent, "attribs", ()):
                val = str(att.dxf.get("text", ""))
                if val:
                    texts.append(val)
        elif kind == "DIMENSION":
            val = str(ent.dxf.get("text", ""))
            if val and val != "<>":
                texts.append(val)
    return texts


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


def _layer_states(doc) -> dict[str, dict[str, Any]]:
    """Compare saved layer settings even when a plotter hides the same ink."""
    # Layer 0 can own geometry directly and is inherited by block entities.
    # Defpoints is intrinsically nonprinting in CAD regardless of its plot bit.
    return {
        str(layer.dxf.name).upper(): {
            "name": str(layer.dxf.name),
            "plottable": bool(layer.dxf.plot),
            "off": bool(layer.is_off()),
            "frozen": bool(layer.is_frozen()),
            "locked": bool(layer.is_locked()),
            "lineweight": int(layer.dxf.lineweight),
            "color_aci": int(layer.color),
            "true_color": layer.dxf.get("true_color"),
            "transparency": layer.transparency,
            "linetype": str(layer.dxf.linetype).upper(),
        }
        for layer in doc.layers if str(layer.dxf.name).casefold() != "defpoints"
    }


def _layer_state_check(report: DWGRoundTripReport) -> dict[str, Any]:
    """Compact, reusable proof for the native and open-source evidence files."""
    before = report.before_summary["layer_states"]
    after = report.after_summary["layer_states"]
    return {
        "source_layers": len(before),
        "compared_layers": len(before.keys() & after.keys()),
        "changes": [i.details for i in report.issues if i.code == "ROUNDTRIP_LAYER_STATE_CHANGED"],
    }


def _edit_geometry_check(report: DWGRoundTripReport) -> dict[str, Any]:
    """Keep the compared units and both content digests in portable delivery evidence."""
    before, after = report.before_summary, report.after_summary
    return {
        "schema": EDIT_GEOMETRY_SCHEMA,
        "source_units": before["units"],
        "readback_units": after["units"],
        "source_digest": before["edit_geometry_digest"],
        "readback_digest": after["edit_geometry_digest"],
        "text_styles": {
            "source_styles": len(before["used_text_styles"]),
            "readback_styles": len(after["used_text_styles"]),
            "changes": [i.details for i in report.issues if i.code == "ROUNDTRIP_TEXT_STYLE_CHANGED"],
        },
        "dimension_precision": {
            "changes": [i.details for i in report.issues if i.code == "ROUNDTRIP_DIMENSION_PRECISION_CHANGED"],
        },
    }


def _implicit_main_viewport(layout):
    """Describe CAD's implicit paper view without adding anything to the drawing."""
    from ezdxf.entities import Viewport

    viewports = layout.viewports()
    if not viewports or any(int(v.dxf.id) <= 1 for v in viewports):
        return None
    center, (width, height) = layout.default_viewport_config()
    return Viewport.new(dxfattribs={
        "id": 1, "status": 1, "flags": 557088, "layer": "0", "center": center,
        "width": width, "height": height, "view_center_point": center, "view_height": height,
    })


def _paper_plot_setup(layout) -> dict[str, Any] | None:
    """Compare effective page geometry, independent of plotter names and media labels."""
    if not len(layout):
        return None  # Unused default Layout1 can vary across CAD installations.
    from cad_skill_core.rendering.vector_scene import resolve_layout_paper_setup_mm

    dxf = layout.dxf
    setup = resolve_layout_paper_setup_mm(layout.doc, layout.name)
    if setup is None:
        return None
    setup.pop("paper_size_name", None)
    setup["ps_window"] = [v or 0.0 for v in setup["ps_window"]]
    for field in ("left_margin", "bottom_margin", "right_margin", "top_margin",
                  "plot_origin_x_offset", "plot_origin_y_offset"):
        setup[field] = round(float(dxf.get(field, 0.0)), 6) or 0.0
    if setup["plot_type"] == 4:
        for field in ("plot_window_x1", "plot_window_y1", "plot_window_x2", "plot_window_y2"):
            setup[field] = round(float(dxf.get(field, 0.0)), 6) or 0.0
    elif setup["plot_type"] == 3:
        setup["plot_view_name"] = str(dxf.get("plot_view_name", "") or "").casefold()
    return setup


def _append_paper_setup(records, scope, setup) -> None:
    if setup is not None:
        records.append(json.dumps([scope, "PLOTSETTINGS", setup], sort_keys=True, separators=(",", ":")))


def _paperspace_summary(layout, implicit) -> dict[str, Any]:
    counts = Counter(e.dxftype() for e in layout if e.dxftype() != "VIEWPORT")
    views = layout.viewports()
    if implicit is not None:
        views = [implicit, *views]
    return {
        "entity_counts": dict(sorted(counts.items())),
        "implicit_main": implicit is not None,
        "plot_setup": _paper_plot_setup(layout),
        "viewports": sorted(
            (_viewport_signature(vp) for vp in views),
            key=lambda item: (item["center"][0], item["center"][1], item["width"], item["height"]),
        ),
    }


def _viewport_signature(entity) -> dict[str, Any]:
    """Capture PaperSpace VIEWPORT clipping frame, model view height, and ON/OFF visibility state."""
    from ezdxf.lldxf.const import VSF_VIEWPORT_ZOOM_LOCKING

    center = entity.dxf.get("center", (0.0, 0.0, 0.0))
    view_center = entity.dxf.get("view_center_point", (0.0, 0.0, 0.0))
    status_code = int(entity.dxf.get("status", 1))
    flags = int(entity.dxf.get("flags", 0))
    floating = int(entity.dxf.id) > 1
    height = float(entity.dxf.get("view_height", 0.0))
    frozen = sorted(str(lyr).upper() for lyr in getattr(entity, "frozen_layers", ()))
    direction = entity.dxf.get("view_direction_vector", (0, 0, 1))
    length = hypot(*direction) or 1.0
    target = entity.dxf.get("view_target_point", (0, 0, 0))
    twist = float(entity.dxf.get("view_twist_angle", 0.0))
    return {
        "center": [round(float(center[0]), 3), round(float(center[1]), 3)],
        "width": round(float(entity.dxf.get("width", 0.0)), 3),
        "height": round(float(entity.dxf.get("height", 0.0)), 3),
        "view_center": [round(float(view_center[0]), 3), round(float(view_center[1]), 3)],
        "view_height": round(height, 3),
        "view_direction": [round(float(v) / length, 9) or 0.0 for v in direction],
        "view_target": [round(float(v), 6) or 0.0 for v in target],
        "view_twist": round(twist % 360, 6) % 360 or 0.0,
        "floating": floating,
        "layer": str(entity.dxf.layer).upper(),
        "zoom_locked": bool(flags & VSF_VIEWPORT_ZOOM_LOCKING),
        "scale": float(entity.dxf.height) / height if floating and height > 0 else 0.0,
        "is_on": bool(status_code > 0 and not (flags & 0x20000)),
        "status_on": bool(status_code > 0),
        "flag_turned_off": bool(flags & 0x20000),
        "frozen_layers": frozen,
    }


def _dimension_display(dim, used_styles: set[str], precision: dict | None = None) -> list[Any]:
    """Compare how a dimension plots now and what regeneration will measure.

    A DIMENSION can retain the same definition points and '<>' text while
    either its effective style or the visible text in its *D block changes.
    Compare effective values so an equivalent copied style remains valid.
    """
    style = dim.override()
    decimals = int(style.get("dimdec", 2))
    if precision is not None:
        precision[str(dim.dxf.handle)] = {
            "style": dim.dxf.dimstyle, "value": decimals,
            "explicit": "dimdec" in style.dimstyle_attribs or style.dimstyle.dxf.hasattr("dimdec"),
        }
    block = dim.get_geometry_block()
    # Regeneration and the cached label can use different text styles.
    used_styles.add(str(style.get("dimtxsty") or "Standard").casefold())
    if block is not None:
        used_styles.update(e.dxf.style.casefold() for e in block if e.dxftype() in {"TEXT", "MTEXT"})
    labels = sorted(
        e.plain_text() for e in block if e.dxftype() in {"TEXT", "MTEXT"}
    ) if block is not None else []
    return [
        round(float(style.get("dimlfac", 1.0)), 12),
        round(float(style.get("dimrnd", 0.0)), 12),
        decimals, int(style.get("dimzin", 8)),
        int(style.get("dimdsep", 44)), int(style.get("dimlunit", 2)),
        style.get("dimpost", "") or "", labels,
    ]


def _edit_length(value: float) -> float:
    """Keep the v1 six-decimal grid stable at decimal conversion midpoints."""
    value = float(value)
    if not value:
        return 0.0
    rounded = round(value, 6)
    # A DWG writer can emit 127.2766875 for 127.27668750000001.
    # Canonicalize only the immediate float neighbours of a half step.
    # The absolute cap prevents large world coordinates widening the band.
    if abs(value - rounded) >= 0.5e-6 - 1e-12:
        midpoint = round(value, 7)
        if abs(value - midpoint) <= min(4 * ulp(midpoint), 1e-12):
            rounded = round(midpoint, 6)
    return rounded or 0.0


def _hatch_boundary_signature(hatch, point) -> list[Any]:
    """Capture closed boundaries and association links independently of handles."""
    from ezdxf.entities.boundary_paths import EdgeType

    def edge_record(edge):
        if edge.type == EdgeType.LINE:
            return ("line", *sorted((point(edge.start), point(edge.end))))
        if edge.type in (EdgeType.ARC, EdgeType.ELLIPSE):
            axis = (_edit_length(edge.radius),) if edge.type == EdgeType.ARC else (
                point(edge.major_axis), round(edge.ratio, 9),
            )
            return (edge.type.name, point(edge.center), axis,
                    round(edge.start_angle, 6), round(edge.end_angle, 6), bool(edge.ccw))
        if edge.type == EdgeType.SPLINE:
            return ("spline", edge.degree, bool(edge.periodic), point(edge.knot_values),
                    point(edge.weights), tuple(map(point, edge.control_points)), tuple(map(point, edge.fit_points)))
        raise ValueError(f"Unsupported HATCH boundary edge: {edge.type}")

    loops = []
    for path in hatch.paths:
        sources = []
        for handle in path.source_boundary_objects:
            source = hatch.doc.entitydb.get(handle)
            if source is None or not source.is_alive:
                sources.append(("missing",))
            else:
                sources.append((source.dxftype(), str(source.dxf.get("layer", "0")).casefold(),
                                source.dxf.owner == hatch.dxf.owner, hatch.dxf.handle in source.get_reactors()))
        if hasattr(path, "vertices"):
            vertices = [point(v) for v in path.vertices]
            # The first vertex of a closed loop can rotate during export.
            edges = []
            for a, b in zip(vertices, vertices[1:] + (vertices[:1] if path.is_closed else [])):
                start, end, bulge = a[:2], b[:2], a[2] if len(a) > 2 else 0.0
                if start > end:
                    start, end, bulge = end, start, -bulge
                edges.append((start, end, bulge or 0.0))
            shape = ("polyline", bool(path.is_closed), sorted(edges))
        else:
            shape = ("edges", sorted(edge_record(edge) for edge in path.edges))
        loops.append((shape, sorted(sources)))
    dxf = hatch.dxf
    pattern = None if dxf.solid_fill else [
        round(float(dxf.pattern_scale), 9), round(float(dxf.pattern_angle) % 360, 6), bool(dxf.pattern_double),
    ]
    return [bool(dxf.associative), dxf.hatch_style, point(dxf.elevation), point(dxf.extrusion), pattern, sorted(loops)]


def _used_text_styles(doc, names: set[str]) -> dict[str, dict[str, Any]]:
    """Compare STYLE declarations without resolving or opening any referenced files."""
    styles = {}
    for entry in doc.styles:
        dxf = entry.dxf
        name = dxf.name.casefold()
        if name in names:
            styles[name] = {
                "font": (dxf.font or "").strip().replace("\\", "/").casefold(),
                "bigfont": (dxf.bigfont or "").strip().replace("\\", "/").casefold(),
                "width": round(float(dxf.width), 6),
                "height": round(float(dxf.height), 6),
                "oblique": round(float(dxf.oblique), 6),
                "generation_flags": int(dxf.generation_flags),
            }
    return styles


def _spline_geometry(entity, point):
    """Preserve both editable definitions, including rational B-spline shape."""
    dxf = entity.dxf
    # CAD writers may recompute the advisory PLANAR and LINEAR bits.
    flags = dxf.flags & (entity.CLOSED | entity.PERIODIC | entity.RATIONAL)
    weights = [round(float(w), 12) for w in entity.weights]
    if len(weights) == len(entity.control_points) and all(w == 1.0 for w in weights):
        weights = []  # Omitted group 41 values default to unit weights.
    return [
        flags, dxf.degree, point(dxf.extrusion),
        [point(p) for p in entity.control_points], [point(p) for p in entity.fit_points],
        [round(float(k), 12) or 0.0 for k in entity.knots], weights,
        point(dxf.start_tangent) if dxf.start_tangent is not None else None,
        point(dxf.end_tangent) if dxf.end_tangent is not None else None,
    ]


def _classic_polyline_geometry(entity, point, angle):
    """VERTEX order, unlike the ordering of entities, defines connectivity."""
    dxf = entity.dxf
    vertices = []
    for vertex in entity.vertices:
        v = vertex.dxf
        record = [point(v.location), v.flags, _edit_length(v.start_width), _edit_length(v.end_width),
                  round(float(v.bulge), 9) or 0.0]
        if v.flags & vertex.CURVE_FIT_TANGENT:
            record.append(angle(v.tangent or 0.0))
        if vertex.is_face_record:
            # Signed face indices also encode invisible edges on polyface meshes.
            record.append([v.vtx0 or 0, v.vtx1 or 0, v.vtx2 or 0, v.vtx3 or 0])
        vertices.append(record)
    return [
        dxf.flags, point(dxf.elevation), point(dxf.extrusion), _edit_length(dxf.thickness),
        _edit_length(dxf.default_start_width), _edit_length(dxf.default_end_width),
        dxf.m_count, dxf.n_count, dxf.m_smooth_density, dxf.n_smooth_density, dxf.smooth_type,
        vertices,
    ]


def _edit_record_writer(records: list[str], used_styles: set[str], precision: dict | None = None):
    """Use the same handle-independent records in both structural audit paths."""
    from functools import lru_cache

    layer_names: dict[str, tuple[str, str]] = {}
    encode = json.JSONEncoder(separators=(",", ":")).encode
    # Only reuse scalar conversions within this writer. A repeated or edited
    # entity must always produce a new record with its current geometry.
    length = lru_cache(maxsize=4096)(_edit_length)
    line_number = lru_cache(maxsize=4096)(str)

    def point(coords):
        return tuple(map(length, coords))

    @lru_cache(maxsize=512)
    def angle(degrees):
        return round(float(degrees) % 360, 6) % 360 or 0.0

    @lru_cache(maxsize=4096)
    def length_json(value):
        value = length(value)
        return str(value) if isfinite(value) else encode(value)

    @lru_cache(maxsize=512)
    def angle_json(value):
        return encode(angle(value))

    def point_json(coords):
        return "[" + ",".join(map(length_json, coords)) + "]"

    @lru_cache(maxsize=256)
    def prefix(scope, kind, name):
        # Keep JSON escaping for scope and layer names, including non-ASCII.
        return encode([scope, kind, name])[:-1]

    def append(scope, scope_json, entity, kind, *, pre_mtext=None, pre_hsig=None):
        dxf = entity.dxf
        raw = dxf.__dict__
        layer = str(raw.get("layer", "0") or "0")
        if layer not in layer_names:
            folded = layer.casefold()
            layer_names[layer] = (folded, json.dumps(folded))
        folded, layer_json = layer_names[layer]
        # Bind explicit presentation overrides to their geometry, not just
        # a count of hidden or heavy entities on the same layer.
        weight = raw.get("lineweight", -1)
        hidden = bool(raw.get("invisible"))
        color, rgb = raw.get("color", 256), raw.get("true_color")
        ltype = str(raw["linetype"]).upper() if raw.get("linetype") else "BYLAYER"
        # Group 440 distinguishes BYBLOCK and explicit opacity from BYLAYER,
        # even when all three happen to plot identically on the current layer.
        transparency = raw.get("transparency", 0)
        overrides = None
        if hidden or weight != -1 or color != 256 or rgb is not None or ltype != "BYLAYER" or transparency:
            overrides = [hidden, weight, color, rgb, ltype]
            if transparency:
                overrides.append(transparency)
        if kind in {"TEXT", "MTEXT", "ATTDEF", "ATTRIB"}:
            style = raw.get("style", "Standard").casefold()
            used_styles.add(style)
        if kind == "LINE":
            a, b = point(dxf.start), point(dxf.end)
            if a > b:
                a, b = b, a
            if not overrides:
                # Avoid one JSON encoder per line in large plans.
                records.append(f'[{scope_json},"LINE",{layer_json},'
                               f'[[{line_number(a[0])},{line_number(a[1])},{line_number(a[2])}],'
                               f'[{line_number(b[0])},{line_number(b[1])},{line_number(b[2])}]]]')
                return
            geometry = [a, b]
        elif kind in {"CIRCLE", "ARC", "LWPOLYLINE"}:
            # The v1 payloads here contain only coordinate arrays, scalars
            # and the closed bit. Reuse numeric encodings on dense plans.
            axis = point_json(raw["extrusion"]) if "extrusion" in raw else "[0.0,0.0,1.0]"
            if kind == "LWPOLYLINE":
                points = getattr(getattr(entity, "lwpoints", None), "values", None)
                vertices = points.tolist() if hasattr(points, "tolist") else entity.get_points("xyseb")
                closed = "true" if entity.closed else "false"
                elevation = length_json(raw.get("elevation", 0))
                width = length_json(raw.get("const_width", 0))
                coords = ",".join(map(point_json, vertices))
                values = f"{closed},{elevation},[{coords}],{width},{axis}"
            else:
                values = f"{point_json(dxf.center)},{length_json(dxf.radius)},{axis}"
                if kind == "ARC":
                    values += f",{angle_json(dxf.start_angle)},{angle_json(dxf.end_angle)}"
            head = prefix(scope, kind, folded) if isinstance(scope, tuple) else encode([scope, kind, folded])[:-1]
            tail = "," + encode(overrides) if overrides else ""
            records.append(f"{head},[{values}]{tail}]")
            return
        elif kind == "ELLIPSE":
            from ezdxf.math import arc_angle_span_rad

            # Parameters are in radians. Reducing both endpoints modulo 2π
            # alone would conflate an entire ellipse with an empty arc.
            span = round(arc_angle_span_rad(dxf.start_param, dxf.end_param), 12)
            start = round(dxf.start_param % tau, 12)
            if span == round(tau, 12) or start == round(tau, 12):
                start = 0.0
            geometry = [point(dxf.center), point(dxf.major_axis), round(float(dxf.ratio), 12),
                        point(dxf.extrusion), start, span]
        elif kind == "SPLINE":
            geometry = _spline_geometry(entity, point)
        elif kind == "POLYLINE":
            geometry = _classic_polyline_geometry(entity, point, angle)
        elif kind == "INSERT":
            used_styles.update(a.dxf.style.casefold() for a in entity.attribs)
            geometry = [
                dxf.name.casefold(), point(dxf.insert), angle(dxf.rotation), point((dxf.xscale, dxf.yscale, dxf.zscale)),
                sorted((a.dxf.tag.casefold(), a.dxf.text, point(a.dxf.insert)) for a in entity.attribs),
            ]
        elif kind == "TEXT":
            # Left-baseline text does not use its second alignment point. A
            # converter may replace that unused coordinate with the origin.
            halign, valign = raw.get("halign", 0), raw.get("valign", 0)
            alignment = raw.get("align_point") if halign or valign else None
            geometry = [point(dxf.insert), dxf.text, length(dxf.height), angle(raw.get("rotation", 0)),
                        round(float(raw.get("width", 1)), 6), halign, valign,
                        point(alignment) if alignment is not None else None,
                        round(float(raw.get("oblique", 0)), 6), raw.get("text_generation_flag", 0), style]
        elif kind == "MTEXT":
            text = entity.plain_text() if pre_mtext is None else pre_mtext
            # Absent group 41 and zero both mean there is no wrapping width.
            geometry = [point(dxf.insert), text, length(dxf.char_height),
                        length(raw.get("width") or 0), raw.get("attachment_point", 1),
                        angle(entity.get_rotation()), style]
            # Keep omitted and explicit defaults equivalent across DWG writers.
            spacing = (round(float(raw.get("line_spacing_factor", 1)), 6), int(raw.get("line_spacing_style", 1)))
            if spacing != (1.0, 1):
                geometry.append(spacing)
        elif kind == "DIMENSION":
            geometry = [point(dxf.defpoint), dxf.get("text", "") or "<>", entity.dimtype]
            geometry.append(_dimension_display(entity, used_styles, precision))
            for name in ("defpoint2", "defpoint3", "defpoint4", "text_midpoint"):
                if dxf.hasattr(name):
                    geometry.append(point(dxf.get(name)))
        elif kind in _ACIS_ENTITY_TYPES:
            info = _inspect_acis_entity(entity)
            geometry = [info["has_geometry"], info["body_count"], info["vertex_count"]]
        elif kind == "HATCH":
            geometry = [pre_hsig if pre_hsig is not None else _hatch_style_signature(entity),
                        _hatch_boundary_signature(entity, point)]
        elif kind == "VIEWPORT":
            geometry = [_viewport_signature(entity)]
        else:
            return
        record = [scope, kind, folded, geometry]
        if overrides:
            record.append(overrides)
        records.append(encode(record))

    return append


def _edit_geometry_digest(doc, *, used_styles: set[str] | None = None, precision: dict | None = None) -> str:
    """Compare common editable geometry without relying on handles or serialization order."""
    spaces = [(("layout", layout.name.casefold()), layout) for layout in doc.layouts]
    spaces.extend(
        (("block", block.name.casefold()), block)
        for block in doc.blocks if not block.name.startswith("*")
    )
    records: list[str] = []
    append = _edit_record_writer(records, used_styles if used_styles is not None else set(), precision)
    for scope, entities in spaces:
        scope_json = json.dumps(scope, separators=(",", ":"))
        if scope[0] == "layout" and entities.is_any_paperspace:
            _append_paper_setup(records, scope, _paper_plot_setup(entities))
            implicit = _implicit_main_viewport(entities)
            if implicit is not None:
                append(scope, scope_json, implicit, "VIEWPORT")
        for entity in entities:
            append(scope, scope_json, entity, entity.dxftype())
    return hashlib.sha256("\n".join(sorted(records)).encode()).hexdigest()


_SUMMARY_CACHE_LOCK = threading.Lock()
_SUMMARY_CACHE: OrderedDict[tuple[str, bool], tuple[dict[str, Any], list[DWGRoundTripIssue]]] = OrderedDict()


def _fast_msp_extents_mm(msp: Any) -> list[float] | None:
    """Fast pure-Python extents over pure LINE/CIRCLE layouts; returns None to fall back to `ezdxf.bbox`."""
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")
    has_any = False
    for ent in msp:
        dt = ent.dxftype()
        if dt == "LINE":
            s = ent.dxf.start
            e = ent.dxf.end
            sx, sy = float(s.x), float(s.y)
            ex, ey = float(e.x), float(e.y)
            if sx < min_x:
                min_x = sx
            if ex < min_x:
                min_x = ex
            if sx > max_x:
                max_x = sx
            if ex > max_x:
                max_x = ex
            if sy < min_y:
                min_y = sy
            if ey < min_y:
                min_y = ey
            if sy > max_y:
                max_y = sy
            if ey > max_y:
                max_y = ey
            has_any = True
        else:
            return None
    if not has_any:
        return None
    return [round(min_x, 6), round(min_y, 6), round(max_x, 6), round(max_y, 6)]


def _unique_ascii_handles(data: bytes) -> bool:
    """Prove uniqueness on canonical DXF pairs, or defer to the original tag reader.

    Every identity is a group 5 or 105. Consider *all* of them, including
    non-identities like $HANDSEED, DIMSTYLE arrow names and sort keys.
    A collision in this superset requires a record-aware check, never a rejection.
    """
    import numpy as np

    if not data.endswith(b"\n"):
        return False
    raw = np.frombuffer(data, dtype=np.uint8)
    cr = int(data.endswith(b"\r\n"))
    # Bound the index array even for untrusted files made of empty lines.
    newlines = raw == 10
    if np.count_nonzero(newlines) > 2_000_000:
        return False
    lf = np.flatnonzero(newlines)
    del newlines
    if lf.size % 2 or lf[0] != 3 + cr:
        return False
    # TextIOWrapper treats bare CR as another newline. Reject mixed line
    # endings, including hidden CRs in value lines, before relying on parity.
    if np.count_nonzero(raw == 13) != cr * lf.size or (cr and not (raw[lf - 1] == 13).all()):
        return False
    if (lf[2::2] - lf[1:-1:2] != 4 + cr).any():
        return False
    # Only right-aligned three-byte decimal codes. Value lines that look
    # like group codes must never shift or change the selected positions.
    pos = lf[::2] - cr
    hundreds, tens, units = raw[pos - 3], raw[pos - 2], raw[pos - 1]
    space, zero, nine = ord(" "), ord("0"), ord("9")
    invalid = (
        ((hundreds != space) & ((hundreds <= zero) | (hundreds > nine)))
        | ((tens != space) & ((tens < zero) | (tens > nine)))
        | ((tens == space) & (hundreds != space)) | ((tens == zero) & (hundreds == space))
        | (units < zero) | (units > nine)
    )
    if invalid.any():
        return False
    selected = (units == ord("5")) & ((tens == space) | ((hundreds == ord("1")) & (tens == zero)))
    if np.count_nonzero(selected) > 200_000:  # Also bound the temporary Python objects.
        return False
    starts = lf[::2][selected] + 1
    ends = lf[1::2][selected] - cr
    if (starts >= ends).any() or (raw[starts] == zero).any():
        return False
    handles = [data[i:j] for i, j in zip(starts.tolist(), ends.tolist())]
    # With no lowercase, whitespace or leading zeros, byte equality exactly
    # matches the normalized identity comparisons in the fallback below.
    return not b"".join(handles).translate(None, b"0123456789ABCDEF") and len(set(handles)) == len(handles)


def _duplicate_handle_issue(path: Path) -> DWGRoundTripIssue | None:
    """Check serialized identities before a DXF reader merges duplicate table records."""
    from io import TextIOWrapper
    from ezdxf.lldxf.tagger import ascii_tags_loader, binary_tags_loader

    def raw_tags():
        with path.open("rb") as stream:
            binary = stream.read(len(BINARY_DXF_SENTINEL)) == BINARY_DXF_SENTINEL
            stream.seek(0)
            if binary:
                yield from binary_tags_loader(stream.read())
            else:
                # Bound array allocations. Retain streaming parsing for small,
                # oversized or noncanonical files and all potential collisions.
                size = stream.seek(0, 2)
                stream.seek(0)
                if 128 * 1024 <= size <= 8 * 1024 * 1024:
                    data = stream.read(size + 1)
                    if len(data) == size and _unique_ascii_handles(data):
                        return
                    del data
                    stream.seek(0)
                # Only ASCII record names and hexadecimal IDs are inspected.
                with TextIOWrapper(stream, encoding="utf-8-sig", errors="surrogateescape") as text:
                    yield from ascii_tags_loader(text)

    seen: set[str] = set()
    record = ""
    for code, value in raw_tags():
        if code == 0:
            record = value.strip().upper()
        elif code == 331 and record == "SORTENTSTABLE":
            # Each 331 entity reference is paired with a group 5 sort key.
            # Only the table's own header handle belongs in the identity set.
            record = ""
        elif code in (5, 105) and record and record != "SECTION":
            # Skip $HANDSEED, DIMSTYLE arrow names (5), and reference tags.
            if code != (105 if record == "DIMSTYLE" else 5):
                continue
            handle = value.strip().upper().lstrip("0") or "0"
            if handle in seen:
                return DWGRoundTripIssue(
                    code="DXF_DUPLICATE_HANDLE", severity="error", category="audit",
                    message=f"Repeated DXF handle {handle} on {record} in {path.name}",
                    details={"handle": handle, "record": record},
                )
            seen.add(handle)
            if record == "XRECORD":
                record = ""  # Its arbitrary data is not a second record header.
    return None


def _summarize_dxf_structure(
    path: Path,
    compare_edit_geometry: bool,
    *,
    file_sha256: str | None = None,
) -> tuple[dict[str, Any], list[DWGRoundTripIssue]]:
    from ezdxf import bbox

    f_sha = file_sha256 or (sha256_file(path) if path.is_file() else "")
    cache_key = (f_sha, bool(compare_edit_geometry))
    if f_sha:
        with _SUMMARY_CACHE_LOCK:
            hit = _SUMMARY_CACHE.get(cache_key)
            if hit is None and not compare_edit_geometry:
                hit = _SUMMARY_CACHE.get((f_sha, True))
            if hit is not None:
                _SUMMARY_CACHE.move_to_end(cache_key if cache_key in _SUMMARY_CACHE else (f_sha, True))
                return copy.deepcopy(hit[0]), list(hit[1])

    # A supplied Drawing can be unsaved or belong to a different file. Never
    # cache its audit under an on-disk digest. audit() also repairs in place.
    duplicate = _duplicate_handle_issue(path)
    doc = read_dxf_private(path)
    if sha256_file(path) != f_sha:
        raise ValueError("DXF changed while reading the round-trip drawing")
    audit = doc.audit()
    issues: list[DWGRoundTripIssue] = []
    if duplicate is not None:
        issues.append(duplicate)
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
    extents_mm: list[float] | None = (
        _fast_msp_extents_mm(msp) if set(entity_counts.keys()) <= {"LINE"} else None
    )
    if extents_mm is None and entity_counts:
        ext = bbox.extents(msp)
        if ext.has_data:
            extents_mm = [
                round(float(ext.extmin.x), 6),
                round(float(ext.extmin.y), 6),
                round(float(ext.extmax.x), 6),
                round(float(ext.extmax.y), 6),
            ]

    acis_entities: list[dict[str, Any]] = []
    hatch_styles: list[dict[str, Any]] = []
    paperspace_layouts: dict[str, dict[str, Any]] = {}
    visible_texts: list[str] = []

    for layout in doc.layouts:
        lname = str(layout.name)
        is_model = lname.casefold() == "model"
        visible_texts.extend(_collect_visible_texts(layout))
        for ent in layout:
            kind = ent.dxftype()
            if kind in _ACIS_ENTITY_TYPES:
                acis_entities.append({"scope": f"layout:{lname}", **_inspect_acis_entity(ent)})
            elif kind == "HATCH":
                hatch_styles.append({"scope": f"layout:{lname.casefold()}", **_hatch_style_signature(ent)})
        if not is_model:
            paperspace_layouts[lname] = _paperspace_summary(layout, _implicit_main_viewport(layout))

    for blk in doc.blocks:
        bname = str(blk.name)
        if bname.startswith("*"):
            continue
        visible_texts.extend(_collect_visible_texts(blk))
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
        "layer_states": _layer_states(doc),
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
        "visible_texts": visible_texts,
    }
    if compare_edit_geometry:
        used_styles: set[str] = set()
        precision = {}
        summary["edit_geometry_digest"] = _edit_geometry_digest(doc, used_styles=used_styles, precision=precision)
        summary["dimension_precision"] = precision
        summary["used_text_styles"] = _used_text_styles(doc, used_styles)
    if f_sha:
        with _SUMMARY_CACHE_LOCK:
            _SUMMARY_CACHE[cache_key] = (copy.deepcopy(summary), list(issues))
            _SUMMARY_CACHE.move_to_end(cache_key)
            while len(_SUMMARY_CACHE) > 32:
                _SUMMARY_CACHE.popitem(last=False)
    return summary, issues


def verify_dxf_structural_equivalence(
    before_dxf: Path,
    after_dxf: Path,
    *,
    bbox_tolerance_mm: float = 0.5,
    compare_edit_geometry: bool = False,
    output_report_path: Path | None = None,
    before_doc: Any | None = None,
    after_doc: Any | None = None,
) -> DWGRoundTripReport:
    """Verify saved drawings. Legacy document arguments remain accepted.

    Only summaries bound to the file contents can bypass a private audit.
    """

    if not isfinite(bbox_tolerance_mm) or bbox_tolerance_mm < 0:
        raise ValueError("Round-trip tolerance must be finite and nonnegative")
    before_resolved = Path(before_dxf).expanduser().resolve(strict=True)
    after_resolved = Path(after_dxf).expanduser().resolve(strict=True)
    if output_report_path is not None:
        from cad_skill_core.autocad.models import _reject_reparse_components

        output = Path(output_report_path).expanduser()
        _reject_reparse_components(output, "output_report_path")
        if (output.resolve() in (before_resolved, after_resolved) or ":" in output.name
                or output.suffix.casefold() in {".dxf", ".dwg", ".dwt", ".dws", ".dwf", ".dwfx", ".dgn", ".pdf", ".bak", ".sv$"}):
            raise ValueError("Round-trip JSON report must be separate from drawings and plots")

    before_sha = sha256_file(before_resolved)
    after_sha = sha256_file(after_resolved)
    before_sum, before_issues = _summarize_dxf_structure(
        before_resolved, compare_edit_geometry, file_sha256=before_sha
    )
    after_sum, after_issues = _summarize_dxf_structure(
        after_resolved, compare_edit_geometry, file_sha256=after_sha
    )
    issues: list[DWGRoundTripIssue] = [*before_issues, *after_issues]

    # 0a. Unconditional $INSUNITS consistency check
    if before_sum["units"] != after_sum["units"]:
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_UNITS_CHANGED",
                severity="error",
                category="audit",
                message=(
                    f"Drawing $INSUNITS changed across DWG round-trip: "
                    f"before={before_sum['units']} vs after={after_sum['units']}"
                ),
                details={"before_units": before_sum["units"], "after_units": after_sum["units"]},
            )
        )

    # 0b. Unconditional visible text non-garbled / non-question-mark corruption check
    b_texts: list[str] = before_sum.get("visible_texts", [])
    a_texts: list[str] = after_sum.get("visible_texts", [])
    b_ufffd = sum(s.count("\ufffd") for s in b_texts)
    a_ufffd = sum(s.count("\ufffd") for s in a_texts)
    b_qmarks = sum(s.count("?") for s in b_texts)
    a_qmarks = sum(s.count("?") for s in a_texts)
    b_multi_q = sum(len(re.findall(r"\?{2,}", s)) for s in b_texts)
    a_multi_q = sum(len(re.findall(r"\?{2,}", s)) for s in a_texts)
    if (
        a_ufffd > b_ufffd
        or a_multi_q > b_multi_q
        or (a_qmarks > b_qmarks and Counter(b_texts) != Counter(a_texts))
    ):
        garbled_samples = [
            s for s in a_texts if ("\ufffd" in s or "?" in s) and s not in set(b_texts)
        ][:10]
        issues.append(
            DWGRoundTripIssue(
                code="ROUNDTRIP_TEXT_GARBLED",
                severity="error",
                category="entities",
                message=(
                    f"Text content became garbled with '?' or replacement characters across DWG round-trip: "
                    f"samples={garbled_samples}"
                ),
                details={
                    "before_question_marks": b_qmarks,
                    "after_question_marks": a_qmarks,
                    "before_replacement_chars": b_ufffd,
                    "after_replacement_chars": a_ufffd,
                    "garbled_samples": garbled_samples,
                },
            )
        )

    if compare_edit_geometry and (
        before_sum["units"] != after_sum["units"]
        or before_sum["edit_geometry_digest"] != after_sum["edit_geometry_digest"]
    ):
        issues.append(DWGRoundTripIssue(
            code="ROUNDTRIP_EDIT_GEOMETRY_CHANGED", severity="error", category="entities",
            message="Drawing units or editable geometry changed during DWG round-trip",
        ))
        # Handles only locate the mismatch. They never participate in the
        # geometry digest, which also handles equivalent renumbered drawings.
        before_precision = before_sum["dimension_precision"]
        after_precision = after_sum["dimension_precision"]
        for handle in sorted(before_precision.keys() & after_precision.keys()):
            old, new = before_precision[handle], after_precision[handle]
            if old["value"] == new["value"]:
                continue
            omitted = "" if new["explicit"] else "（回读 DXF 缺组码 271，使用默认值）"
            issues.append(DWGRoundTripIssue(
                code="ROUNDTRIP_DIMENSION_PRECISION_CHANGED", severity="error", category="styles",
                message=(f"标注 #{handle} 样式 {old['style']} 的 DIMDEC 从 {old['value']} "
                         f"变为 {new['value']}{omitted}，请复核 DWG 的标注精度。"),
                details={"style": old["style"], "readback_style": new["style"], "handle": handle,
                         "field": "DIMDEC", "before": old["value"], "after": new["value"],
                         "after_explicit": new["explicit"]},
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
    before_states, after_states = before_sum["layer_states"], after_sum["layer_states"]
    for key in sorted(before_states.keys() & after_states.keys()):
        old, new = before_states[key], after_states[key]
        changed = [field for field in old if field != "name" and old[field] != new[field]
                   and (compare_edit_geometry or field not in {"color_aci", "linetype", "true_color"})]
        if changed:
            issues.append(DWGRoundTripIssue(
                code="ROUNDTRIP_LAYER_STATE_CHANGED", severity="error", category="layers",
                message=f"Layer {old['name']} changed: " + ", ".join(
                    f"{field}={old[field]} -> {new[field]}" for field in changed
                ),
                details={"layer": old["name"], "fields": changed, "before": old, "after": new},
            ))
    for lyr_key in sorted(set(b_layers) & set(a_layers)):
        b_l, a_l = b_layers[lyr_key], a_layers[lyr_key]
        if not compare_edit_geometry and (b_l["color"] != a_l["color"] or b_l["linetype"] != a_l["linetype"]):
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
    if compare_edit_geometry:
        old_styles = before_sum["used_text_styles"]
        new_styles = after_sum["used_text_styles"]
        for name in sorted(old_styles.keys() | new_styles.keys()):
            old_style, new_style = old_styles.get(name), new_styles.get(name)
            if old_style == new_style:
                continue
            fields = ["usage"] if old_style is None or new_style is None else [
                k for k in old_style if old_style[k] != new_style[k]
            ]
            issues.append(DWGRoundTripIssue(
                code="ROUNDTRIP_TEXT_STYLE_CHANGED", severity="error", category="styles",
                message=f"Referenced text style {name!r} changed: {', '.join(fields)}",
                details={"style": name, "fields": fields},
            ))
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
        b_setup, a_setup = b_lay["plot_setup"], a_lay["plot_setup"]
        if b_setup != a_setup:
            old, new = b_setup or {}, a_setup or {}
            fields = sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))
            issues.append(DWGRoundTripIssue(
                code="ROUNDTRIP_PAPERSPACE_SETUP_DRIFT",
                severity="error",
                category="layouts",
                message=f"PaperSpace layout '{lname}' plot settings changed: {', '.join(fields)}",
                details={"layout": lname, "fields": fields, "before": b_setup, "after": a_setup},
            ))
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
        vp_mismatch = len(b_vps) != len(a_vps) or (a_lay["implicit_main"] and not b_lay["implicit_main"])
        if not vp_mismatch:
            for b_vp, a_vp in zip(b_vps, a_vps, strict=True):
                if (
                    b_vp["status_on"] != a_vp["status_on"]
                    or b_vp["is_on"] != a_vp["is_on"]
                    or b_vp["frozen_layers"] != a_vp["frozen_layers"]
                    or b_vp["floating"] != a_vp["floating"]
                    or (b_vp["floating"] and (
                        b_vp["layer"] != a_vp["layer"]
                        or b_vp["zoom_locked"] != a_vp["zoom_locked"]
                        or b_vp["view_direction"] != a_vp["view_direction"]
                        or b_vp["view_target"] != a_vp["view_target"]
                        or b_vp["view_twist"] != a_vp["view_twist"]
                        or not isclose(b_vp["scale"], a_vp["scale"], rel_tol=1e-8)
                        or any(abs(a - b) > bbox_tolerance_mm for a, b in zip(
                            b_vp["view_center"], a_vp["view_center"], strict=True
                        ))
                    ))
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
                        f"PaperSpace layout '{lname}' VIEWPORT settings changed across round-trip: "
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

    # 6. Bounding box extents check (scaled from drawing units to physical mm via $INSUNITS)
    b_ext = before_sum["extents_mm"]
    a_ext = after_sum["extents_mm"]
    units_code = int(before_sum["units"] or after_sum["units"] or 0)
    unit_to_mm = _INSUNITS_TO_MM.get(units_code, 1.0)
    if b_ext is not None and a_ext is not None:
        max_delta_doc = max(abs(bv - av) for bv, av in zip(b_ext, a_ext, strict=True))
        max_delta_mm = max_delta_doc * unit_to_mm
        if not isclose(max_delta_mm, 0.0, abs_tol=bbox_tolerance_mm) and max_delta_mm > bbox_tolerance_mm:
            issues.append(
                DWGRoundTripIssue(
                    code="ROUNDTRIP_EXTENTS_DRIFT",
                    severity="error",
                    category="extents",
                    message=(
                        f"Modelspace extents drifted by {max_delta_mm:.4f} mm "
                        f"({max_delta_doc:.6f} drawing units, limit {bbox_tolerance_mm} mm): "
                        f"before={b_ext}, after={a_ext}"
                    ),
                    details={
                        "before_extents_mm": b_ext,
                        "after_extents_mm": a_ext,
                        "max_delta_doc_units": round(max_delta_doc, 6),
                        "max_delta_mm": round(max_delta_mm, 4),
                        "units": units_code,
                    },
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

    if sha256_file(before_resolved) != before_sha or sha256_file(after_resolved) != after_sha:
        raise ValueError("DXF changed during round-trip verification")
    if output_report_path is not None:
        atomic_write_text(
            Path(output_report_path),
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return report
