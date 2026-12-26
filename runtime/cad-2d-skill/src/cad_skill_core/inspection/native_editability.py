"""Read-only proof of native CAD content, not fidelity to an external source."""
from collections import Counter

from ezdxf.lldxf import const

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


def inspect_native_editability(doc, *, require_geometry: bool = True):
    """Inspect all layouts and reachable block definitions, without expanding INSERTs.

    Counts describe unique stored entities, not insert instances or source pixels.
    Unused block definitions and non-content viewports are excluded.
    """
    counts = Counter()
    native = Counter()
    findings = []
    geometry = 0
    seen_blocks = set()
    stack = [(layout.name, layout) for layout in doc.layouts]

    while stack:
        container, entities = stack.pop()
        for entity in entities:
            kind = entity.dxftype()
            if kind == "VIEWPORT":
                continue
            location = {"container": container, "handle": entity.dxf.handle,
                        "entity_type": kind}
            if kind == "INSERT":
                block = doc.blocks.get(entity.dxf.name)
                if block is None or block.block.dxf.flags & (const.BLK_XREF | const.BLK_XREF_OVERLAY):
                    counts[kind] += 1
                    findings.append({**location, "code": "unresolved_or_external_block"})
                    continue
                name = block.name.casefold()
                if name not in seen_blocks:
                    seen_blocks.add(name)
                    stack.append((block.name, block))
                if entity.attribs:
                    stack.append((container, entity.attribs))
                continue
            counts[kind] += 1
            if kind in _REFERENCES or kind.startswith(("TCH_", "TDB")):
                findings.append({**location, "code": "non_native_reference"})
            elif kind in _GEOMETRY or kind in _ANNOTATION:
                native[kind] += 1
                geometry += kind in _GEOMETRY
            else:
                findings.append({**location, "code": "unsupported_entity_type"})

    total = sum(counts.values())
    if not geometry and (require_geometry or not native):
        findings.append({"code": "no_native_geometry"})
    return {
        "passed": not findings,
        "count_basis": "unique_reachable_stored_entities",
        "entity_counts": dict(counts),
        "native_entity_counts": dict(native),
        "native_geometry_count": geometry,
        "requires_native_geometry": require_geometry,
        "native_entity_ratio": sum(native.values()) / total if total else 0.0,
        "source_geometry_coverage": None,
        "findings": findings,
    }
