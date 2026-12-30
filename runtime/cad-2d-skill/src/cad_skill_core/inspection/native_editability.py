"""Check stored, reachable CAD content without modifying the source drawing."""
from collections import Counter

from ezdxf.lldxf import const

from ..dimension_labels import SPECIAL_DIMENSIONS, dimension_summary, special_dimension_message

_GEOMETRY = frozenset({
    "LINE", "RAY", "XLINE", "ARC", "CIRCLE", "ELLIPSE", "LWPOLYLINE",
    "POLYLINE", "SPLINE", "HATCH", "MPOLYGON", "SOLID", "TRACE", "3DFACE",
    "MESH", "REGION", "BODY", "3DSOLID", "HELIX", "POINT",
})
_ANNOTATION = frozenset({
    "TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION", "LEADER", "MLEADER",
    "MULTILEADER", "TOLERANCE", "TABLE", "ACAD_TABLE",
})
_REFERENCES = frozenset({
    "IMAGE", "PDFUNDERLAY", "DWFUNDERLAY", "DGNUNDERLAY", "OLEFRAME",
    "OLE2FRAME", "ACAD_PROXY_ENTITY",
})
_BORDER_NAMES = frozenset({
    "FRAME", "TITLE_BLOCK", "TITLEBLOCK", "TITLE-BLOCK", "图框", "图签", "标题栏", "图框线",
})


def check_viewport_content(doc, scenes):
    """Look for actual model geometry projected into the plotted paper window.

    This checks for an empty projection, not agreement with an unseen source.
    A paper border, viewport edge, title or caption alone cannot pass it.
    """
    from cad_skill_core.revision.dwg_ecosystem import extract_paperspace_viewports

    pages = []
    for name, scene in scenes.items():
        if name.casefold() == "model":
            continue
        viewports = extract_paperspace_viewports(doc, name)
        if not viewports:
            continue
        if not any(e.dxftype() in _GEOMETRY or e.dxftype() == "INSERT" for e in doc.modelspace()):
            continue
        window = (scene.get("paper_setup") or {}).get("ps_window")
        visible = set()
        for viewport in viewports:
            x0, y0, x1, y1 = viewport["paper_clip_box"]
            if window and (x1 <= window[0] or x0 >= window[2] or y1 <= window[1] or y0 >= window[3]):
                continue
            visible.add(viewport["handle"])
        count = sum(
            1 for primitive in scene.get("primitives", ())
            if primitive.get("vp") in visible and not primitive.get("vp_border")
            and primitive.get("k") != "text"
            and str(primitive.get("l", "0")).upper() not in _BORDER_NAMES
        )
        pages.append({"layout": name, "visible_viewports": len(visible), "projected_geometry": count})
    return pages


def matches_viewport_evidence(doc, path, delivery):
    """Re-evaluate the current sheet before accepting saved open-source plot evidence."""
    if delivery.get("verification_backend") != "opensource_vector_closed_loop":
        return True
    from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
    from cad_skill_core.revision.dwg_ecosystem import extract_paperspace_viewports

    scenes = {}
    names = delivery.get("plot_layouts")
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        return False
    for name in names:
        if name.casefold() == "model":
            continue
        if name not in doc.layouts:
            return False
        if extract_paperspace_viewports(doc, name):
            scenes[name] = extract_dxf_vector_scene(
                path, layout_name=name, plot_only=True, doc=doc, include_entity_meta=False,
            )
    actual = check_viewport_content(doc, scenes)
    if not actual:
        return True
    checks = delivery.get("checks")
    record = checks.get("pdf_independent_replot_compare") if isinstance(checks, dict) else None
    return bool(isinstance(record, dict) and record.get("viewport_content") == actual
                and all(page["projected_geometry"] > 0 for page in actual))


def inspect_native_editability(doc, *, require_geometry: bool = True, allow_dimension_sample: bool = False):
    """Inspect all layouts and reachable block definitions, without expanding INSERTs.

    Counts describe unique stored entities, not insert instances or source pixels.
    Unused block definitions and non-content viewports are excluded.
    """
    counts = Counter()
    native = Counter()
    findings = []
    geometries = set()
    border_geometry = set()
    visited = set()
    seen_blocks = set()
    stack = [(layout.name, layout, False) for layout in doc.layouts]

    while stack:
        container, entities, parent_border = stack.pop()
        for entity in entities:
            kind = entity.dxftype()
            if kind == "VIEWPORT":
                continue
            # A reused block can occur both on a drawing border and on a part.
            # Traverse each context at most once, count the stored object once.
            key = id(entity)
            border = parent_border or entity.dxf.get("layer", "0").upper() in _BORDER_NAMES
            if kind in _GEOMETRY:
                (border_geometry if border else geometries).add(key)
            if key in visited and kind != "INSERT":
                continue
            visited.add(key)
            location = {"container": container, "handle": entity.dxf.handle,
                        "entity_type": kind}
            if kind == "INSERT":
                block = doc.blocks.get(entity.dxf.name)
                if block is None or block.block.dxf.flags & (const.BLK_XREF | const.BLK_XREF_OVERLAY):
                    counts[kind] += 1
                    findings.append({**location, "code": "unresolved_or_external_block"})
                    continue
                border = border or block.name.upper() in _BORDER_NAMES
                context = (block.name.casefold(), border)
                if context not in seen_blocks:
                    seen_blocks.add(context)
                    stack.append((block.name, block, border))
                if entity.attribs:
                    stack.append((container, entity.attribs, border))
                continue
            counts[kind] += 1
            if kind in _REFERENCES or kind.startswith(("TCH_", "TDB")):
                findings.append({**location, "code": "non_native_reference"})
            elif kind in SPECIAL_DIMENSIONS:
                native[kind] += 1
                findings.append({**location, "code": "special_dimension_requires_review",
                                 "message_zh": special_dimension_message(kind, entity.dxf.handle)})
            elif kind in _GEOMETRY or kind in _ANNOTATION:
                native[kind] += 1
            else:
                findings.append({**location, "code": "unsupported_entity_type"})

    total = sum(counts.values())
    if allow_dimension_sample and set(counts) == {"DIMENSION"}:
        # A standalone dimension is itself editable, but it cannot stand in
        # for the referenced part in a reconstruction or formal delivery.
        require_geometry = False
    if not geometries and (require_geometry or not native):
        findings.append({"code": "no_native_geometry"})
    return {
        "passed": not findings,
        "native_dimensions": dimension_summary(doc),
        "count_basis": "unique_reachable_stored_entities",
        "entity_counts": dict(counts),
        "native_entity_counts": dict(native),
        "native_geometry_count": len(geometries),
        "frame_geometry_count": len(border_geometry - geometries),
        "requires_native_geometry": require_geometry,
        "native_entity_ratio": sum(native.values()) / total if total else 0.0,
        "source_geometry_coverage": None,
        "findings": findings,
    }
