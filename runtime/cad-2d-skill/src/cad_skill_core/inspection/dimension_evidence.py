"""Strict project-only evidence for native dimensions."""
from __future__ import annotations

from math import atan2, degrees, isclose, isfinite
import re

from cad_skill_core.fonts.dxf_text import decode_dxf_text, visible_dxf_text
from cad_skill_core.inspection.legacy_audit import _DOC_UNIT_TO_MM


_NUMBER = r"(?:\d+(?:\.\d+)?|\.\d+)"
_TOLERANCE = rf"(?:±|\+-?|-)\s*{_NUMBER}(?:\s*/?\s*-\s*{_NUMBER})?"
_LABEL = re.compile(
    rf"(?:(?P<count>\d+)\s*[×xX*-]\s*)?(?P<symbol>[⌀∅ØøΦφФфRrCc]|SR|S⌀|SΦ)?\s*(?P<value>{_NUMBER}|<>)"
    rf"(?:\s*(?P<tolerance>{_TOLERANCE}|\(\s*{_TOLERANCE}\s*\)))?"
    r"\s*(?P<unit>mm|毫米|cm|厘米|m|米|in|英寸)?", re.I,
)
_UNIT_MM = {"mm": 1, "毫米": 1, "cm": 10, "厘米": 10, "m": 1000, "米": 1000, "in": 25.4, "英寸": 25.4}


def _decimal(match):
    integer, _, fraction = match[0].partition(".")
    return ((integer.lstrip("0") or "0") + "." + fraction.rstrip("0")).rstrip(".")


def _qualifiers(match):
    """Compare engineering meaning without relying on glyph or decimal formatting."""
    symbol = (match["symbol"] or "").upper()
    if symbol and symbol[-1] in "⌀∅ØΦФ":
        symbol = symbol[:-1] + "⌀"
    tolerance = re.sub(r"[\s()]+", "", match["tolerance"] or "").replace("+-", "±")
    return {
        "count": (match["count"] or "1").lstrip("0") or "0",
        "symbol": symbol,
        "tolerance": re.sub(_NUMBER, _decimal, tolerance),
        "unit": _UNIT_MM.get((match["unit"] or "").casefold()),
    }


def is_plottable(doc, entity, parent_layer="0"):
    layer_name = parent_layer if entity.dxf.layer == "0" else entity.dxf.layer
    if layer_name not in doc.layers or layer_name.casefold() == "defpoints":
        return False
    layer = doc.layers.get(layer_name)
    return (layer.is_on() and not layer.is_frozen() and layer.dxf.plot and layer.transparency < 1
            and not entity.dxf.invisible and entity.transparency < 1)


def inspect_dimension_text(doc, dim, observation, pending):
    """Inspect the override and the sole plotted nominal separately.

    A blank override suppresses the value. An empty override requests automatic
    measurement. A cached numeric fragment alone cannot prove either one.
    """
    style = dim.get_dim_style()
    overrides = dim.get_acad_dstyle(style)
    comma = overrides.get("dimdsep", style.dxf.dimdsep) == ord(",")
    decimals = int(overrides.get("dimdec", style.dxf.dimdec))
    unit_mm = _DOC_UNIT_TO_MM.get(int(doc.units))
    handle = observation["handle"]

    def normalized(text):
        text = text.strip()
        if comma:
            text = text.replace(",", ".")
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1].strip()
        return text

    def parse(match, automatic):
        if not match:
            return None
        suffix = (match["unit"] or "").casefold()
        if suffix and (unit_mm is None or not isclose(unit_mm / observation["dimlfac"], _UNIT_MM[suffix])):
            return None
        if match["value"] == "<>":
            return observation["measured_geometry_value"] if automatic else None
        value = float(match["value"])
        return value if isfinite(value) else None

    raw = observation["raw_text"]
    label = normalized(visible_dxf_text(dim)) if raw else "<>"
    automatic = not raw or "<>" in label
    # Expand DIMPOST once so multiplicity from the style also reaches the
    # downstream geometric count check. Literal overrides bypass DIMPOST.
    if automatic:
        post = overrides.get("dimpost", style.dxf.dimpost) or "<>"
        label = normalized(label.replace("<>", decode_dxf_text(post)))
    source = _LABEL.fullmatch(label)
    nominal = parse(source, True)
    if automatic and source and source["value"] != "<>":
        nominal = None
    if nominal is None:
        pending.append({"code": "unverified_dimension_label", "handle": handle})
    if automatic and 0 <= decimals <= 8:
        observation["display_decimals"] = decimals

    block = doc.blocks.get(dim.dxf.get("geometry", "") or "")
    texts = []
    if block is not None and is_plottable(doc, dim) and (not raw or raw.strip()):
        texts = [e for e in block if e.dxftype() in {"TEXT", "MTEXT"} and is_plottable(doc, e, dim.dxf.layer)]
    observation["text_handles"] = [e.dxf.handle for e in texts]
    printed = normalized(visible_dxf_text(texts[0])) if len(texts) == 1 else ""
    display = _LABEL.fullmatch(printed)
    rendered = parse(display, False)
    if rendered is None:
        pending.append({"code": "unverified_dimension_display", "handle": handle,
                        "text_handles": observation["text_handles"]})
    else:
        observation["rendered_value"] = rendered
        observation["rendered_text"] = printed
    if nominal is not None and rendered is not None:
        declared, shown = _qualifiers(source), _qualifiers(display)
        native = {3: "⌀", 4: "R"}.get(observation["dimtype"])
        if native and automatic and not declared["symbol"]:
            declared["symbol"] = native
        if overrides.get("dimtol", style.dxf.dimtol):
            upper = overrides.get("dimtp", style.dxf.dimtp)
            lower = overrides.get("dimtm", style.dxf.dimtm)
            if upper != lower or declared["tolerance"]:
                pending.append({"code": "unverified_dimension_tolerance", "handle": handle})
                declared.pop("tolerance")
            else:
                declared["tolerance"] = f"±{upper:g}"
        differences = {k for k in declared if declared[k] != shown[k]}
        if native and any(q["symbol"] and not q["symbol"].endswith(native) for q in (declared, shown)):
            differences.add("symbol")
        if differences:
            observation["label_conflict"] = {
                "fields": sorted(differences), "declared": declared, "printed": shown,
            }
    if automatic:
        label = label.replace("<>", str(observation["measured_geometry_value"]))
        nominal = None
    return label, nominal, rendered


def supports_radial_point(carrier, point):
    """A partial arc only supports a radius on its swept side."""
    if carrier.dxftype() != "ARC":
        return True
    delta = carrier.ocs().from_wcs(point) - carrier.dxf.center
    angle = degrees(atan2(delta.y, delta.x))
    start, end = carrier.dxf.start_angle, carrier.dxf.end_angle
    sweep = (end - start) % 360
    offset = (angle - start) % 360
    return offset <= sweep + 1e-8 or offset >= 360 - 1e-8 or (sweep == 0 and start != end)


def overall_span_candidates(contours, circles, p1, p2, ux, uy, eps, diameter):
    """Check both definition points against one outline's projected extents.

    Overall dimensions of stepped parts can reference a pair of bounding
    corners. A parallel edge or a matching width in another view is insufficient.
    """
    lo, hi = sorted((p1.x * ux + p1.y * uy, p2.x * ux + p2.y * uy))
    side = p1.y * ux - p1.x * uy
    if abs(side - (p2.y * ux - p2.x * uy)) > eps:
        return []

    def matches(a, b, c, d):
        return (abs(lo - a) <= eps and abs(hi - b) <= eps
                and min(abs(side - c), abs(side - d)) <= eps)

    candidates = []
    if diameter:
        for handle, cx, cy, radius in circles:
            axis = cx * ux + cy * uy
            normal = cy * ux - cx * uy
            if matches(axis - radius, axis + radius, normal - radius, normal + radius):
                candidates.append((handle, 2 * radius))
    for contour in contours:
        vertices = list(contour.vertices_in_wcs())
        if len(vertices) < 3:
            continue
        along = [p.x * ux + p.y * uy for p in vertices]
        across = [p.y * ux - p.x * uy for p in vertices]
        a, b = min(along), max(along)
        if matches(a, b, min(across), max(across)):
            candidates.append((contour.dxf.handle, b - a))
    return candidates
