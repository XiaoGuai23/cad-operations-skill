"""Read-only, layout-aware engineering drawing policy.

Only an explicit caller choice may select presentation graphics. A drawing's
file name, layers, text, XDATA and references never grant permission.
"""
from __future__ import annotations

from collections import Counter
import math
import re
from typing import NamedTuple

from ezdxf.lldxf import const

from ..dimension_labels import NATIVE_DIMENSIONS as _DIMS, SPECIAL_DIMENSIONS, special_dimension_message
from ..drawing_modes import validate_presentation
from .native_editability import _BORDER_NAMES, _GEOMETRY, _REFERENCES
from .sheet_integrity import follows_layer

SITE_LAYERS = {
    "建筑": (7, 0.50), "道路": (7, 0.35), "绿化": (3, 0.25),
    "文字": (7, 0.25), "标注线": (3, 0.25),
}
SITE_ALIASES = {
    "BUILDING": "建筑", "BUILDINGS": "建筑", "ROAD": "道路", "ROADS": "道路",
    "GREENERY": "绿化", "PLANTING": "绿化", "TEXT": "文字", "DIM": "标注线",
    "标注": "标注线", **{name: name for name in SITE_LAYERS},
}
_SITE = {"建筑", "道路", "绿化"}
_TEXT = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}
_FILLS = {"HATCH", "MPOLYGON", "SOLID", "TRACE", "WIPEOUT"}
_INK = _GEOMETRY - _FILLS - {"POINT", "RAY", "XLINE"}
_GRID = 384
_LIMIT = 250_000
_MAX_DEPTH = 32
_FULL_SHEET = 0.82
_RGB_TEXT = re.compile(r"(?<!\\)\\c[0-9]+;")
_TITLE_ESCAPES = re.compile(r"[\\{}%^\x00-\x1f]")


def site_role(layer):
    key = layer.upper()
    return SITE_ALIASES.get(key) or next((s for s in _SITE if key.startswith(s + "-")), None)


def has_site_layers(names):
    return any(site_role(name) in _SITE for name in names)


def prepare_site_layers(doc, *, presentation=None):
    """Only for a new, template-free drawing. Do not infer a road from its shape."""
    if not has_site_layers(layer.dxf.name for layer in doc.layers):
        return False
    for old, name in SITE_ALIASES.items():
        if old == name or name not in _SITE or old not in doc.layers:
            continue
        if name in doc.layers:
            raise ValueError(f"{old} 与 {name} 同时存在，不能自动合并")
        doc.layers.get(old).rename(name)
    for name, (color, width) in SITE_LAYERS.items():
        if name not in doc.layers:
            doc.layers.add(name, color=color, lineweight=round(width*100))
        layer = doc.layers.get(name)
        if layer.is_locked() or layer.is_frozen() or layer.is_off():
            raise ValueError(f"{name} 层已锁定、冻结或关闭，请核对")
        if not presentation:
            layer.dxf.discard("true_color")
    for layout in doc.layouts:
        for e in layout:
            if e.dxf.layer.upper() in _BORDER_NAMES or e.has_xdata("CAD_TITLEBLOCK"):
                continue
            if e.dxftype() in {"TEXT", "MTEXT"}:
                e.dxf.layer = "文字"
            elif e.dxftype() in _DIMS:
                e.dxf.layer = "标注线"
    return True


def _polygons(entity, matrix):
    from ezdxf.path import from_hatch, from_hatch_boundary_path, make_path
    kind = entity.dxftype()
    if kind in {"HATCH", "MPOLYGON"}:
        style = entity.dxf.get("hatch_style", 0)
        if style == const.HATCH_STYLE_NESTED:
            paths = from_hatch(entity)
        else:
            paths = (from_hatch_boundary_path(p, entity.ocs(), elevation=entity.dxf.elevation.z)
                     for p in entity.paths.rendering_paths(style))
    elif kind == "WIPEOUT":
        paths = [entity.boundary_path_wcs()]
    elif kind in {"LWPOLYLINE", "POLYLINE"}:
        from ezdxf.render.trace import TraceBuilder
        trace = TraceBuilder.from_polyline(entity)
        z = entity.dxf.elevation if kind == "LWPOLYLINE" else entity.dxf.elevation.z
        paths = trace.faces_wcs(entity.ocs(), z)
    else:
        paths = [make_path(entity)]
    for path in paths:
        points = path.flattening(distance=0.05, segments=8) if hasattr(path, "flattening") else path
        if matrix is not None:
            points = matrix.transform_vertices(points)
        vertices = []
        for p in points:
            if len(vertices) >= _LIMIT or not (math.isfinite(p.x) and math.isfinite(p.y)):
                raise ValueError("invalid fill contour")
            vertices.append((p.x, p.y))
        if len(vertices) >= 3:
            yield vertices


def _detailed_outline(entity):
    """A traced outline may store many editable spans in a single entity."""
    kind = entity.dxftype()
    if kind == "LWPOLYLINE":
        return len(entity) >= 32
    if kind == "POLYLINE":
        return len(entity.vertices) >= 32
    if kind == "SPLINE":
        return max(len(entity.control_points), len(entity.fit_points)) >= 32
    return False


def _lw_width(entity, attrs):
    """Match LWPolyline.has_width, including an explicit zero constant."""
    if "const_width" in attrs:
        return attrs["const_width"] != 0
    points = entity.lwpoints.values
    if len(points) > 128:
        return entity.has_width
    # Iterating numpy points one scalar at a time is expensive on a sheet
    # with many small paths. Keep the conversion local to this inspection.
    for _, _, start, end, _ in points.tolist():
        if start or end:
            return True
    return False


class _PlanarEnvelope(NamedTuple):
    entity: object
    left: float
    bottom: float
    right: float
    top: float


def _sheet_bounds(entities):
    from ezdxf import bbox
    from ezdxf.math import BoundingBox

    box = BoundingBox()
    cache = bbox.Cache()
    # Avoid disassembling thousands of arcs and bulged polylines that
    # provably lie inside an already measured drawing rectangle. Include
    # the full sagitta and stroke width. Fall back for OCS and transforms.
    corners = []
    curves = []
    # Direct strokes need no per-entity transform record. Nested block
    # geometry still carries its placement through the complete bounds pass.
    for item in entities:
        if isinstance(item, tuple):
            e, matrix = item
        else:
            e, matrix = item, None
        d = e.dxf
        kind = e.dxftype()
        if matrix is None and kind == "LINE":
            corners.extend((d.start, d.end))
        elif matrix is None and kind == "LWPOLYLINE" and not d.hasattr("extrusion"):
            if not len(e):
                continue
            # Read vertices only once. The DXF constant width, if present,
            # takes precedence over both per-vertex widths.
            points = e.lwpoints.values.tolist()
            constant = d.__dict__.get("const_width")
            width = bulge = 0.0
            x0 = x1 = points[0][0]
            y0 = y1 = points[0][1]
            for x, y, start, end, arc in points:
                if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(start)
                        and math.isfinite(end) and math.isfinite(arc)):
                    raise ValueError("non-finite polyline vertex")
                if x < x0:
                    x0 = x
                if x > x1:
                    x1 = x
                if y < y0:
                    y0 = y
                if y > y1:
                    y1 = y
                if start or end:
                    width = max(width, abs(start), abs(end))
                if arc:
                    bulge = max(bulge, abs(arc))
            if not bulge and not (width if constant is None else constant):
                corners.extend(((x0, y0), (x1, y1)))
                continue
            pad = (math.hypot(x1-x0, y1-y0) * bulge + max(abs(constant or 0.0), width)) / 2
            curves.append(_PlanarEnvelope(e, x0-pad, y0-pad, x1+pad, y1+pad))
        else:
            curves.append(e if matrix is None else (e, matrix))
    if corners:
        box.extend(corners)
    for item in curves:
        if isinstance(item, _PlanarEnvelope):
            if box.has_data:
                lo, hi = box.extmin, box.extmax
                if lo.x <= item.left and item.right <= hi.x and lo.y <= item.bottom and item.top <= hi.y:
                    continue
            e, matrix = item.entity, None
        elif isinstance(item, tuple):
            e, matrix = item
        else:
            e, matrix = item, None
        if matrix is None and not e.dxf.hasattr("extrusion") and box.has_data:
            lo, hi = box.extmin, box.extmax
            if e.dxftype() in {"ARC", "CIRCLE"}:
                center, r = e.dxf.center, abs(e.dxf.radius)
                if (lo.x <= center.x - r and center.x + r <= hi.x
                        and lo.y <= center.y - r and center.y + r <= hi.y):
                    continue
        bounds = bbox.extents([e], fast=True, cache=cache)
        if bounds.has_data:
            points = bounds.cube_vertices()
            box.extend(matrix.transform_vertices(points) if matrix is not None else points)
    return box


def _has_extension(strokes, anchor, tip, offset):
    """Require plotted ink from the measured side through the dimension line."""
    leg = tip - anchor
    length = leg.magnitude_square
    if length <= 1e-18:
        return False
    for stroke in strokes:
        start, end = stroke.dxf.start - anchor, stroke.dxf.end - anchor
        if max(start.cross(leg).magnitude, end.cross(leg).magnitude) > 1e-9 * length:
            continue
        lo, hi = sorted((start.dot(leg), end.dot(leg)))
        if lo <= min(length / 2, offset * leg.magnitude + length * 1e-9) and hi >= (1.0 - 1e-9) * length:
            return True
    return False


def _same_boundary(edge, vertices):
    """Closed polyline paths may start at a different vertex. Keep order and bulges."""
    if not vertices or len(edge) != len(vertices):
        return False
    points = edge.get_points("xyb")
    if points == vertices:
        return True
    if vertices.count(points[0]) != 1:
        return False
    start = vertices.index(points[0])
    return points == vertices[start:] + vertices[:start]


def _section_dimension_lines(outlines, fills, dimensions, printable):
    """For a frameless filled section, count the ink of its own measured span.

    A linked section can cover its entire boundary while the visible drawing
    also includes a dimension outside that boundary. Never let arbitrary text,
    definition points, blocks or unrelated strokes enlarge the denominator.
    """
    if not dimensions or not outlines or not fills:
        return []
    boundaries = {}
    for item in outlines:
        entity, matrix = item if isinstance(item, tuple) else (item, None)
        if matrix is not None or entity.dxftype() != "LWPOLYLINE" or not entity.closed:
            return []
        boundaries[entity.dxf.handle] = entity
    linked = set()
    budget = _LIMIT
    for face, matrix in fills:
        if matrix is not None or face.dxftype() != "HATCH" or not face.dxf.associative:
            return []
        for path in face.paths:
            # A stale reactor or an associative flag alone does not certify
            # a section. Require the actual closed 2D boundary in the same OCS.
            if (len(path.source_boundary_objects) != 1 or not getattr(path, "is_closed", False)
                    or not hasattr(path, "vertices")):
                return []
            handle = path.source_boundary_objects[0]
            edge = boundaries.get(handle)
            budget -= len(path.vertices)
            if (edge is None or budget < 0 or edge.dxf.owner != face.dxf.owner
                    or not edge.reactors or face.dxf.handle not in edge.reactors
                    or face.dxf.extrusion != edge.dxf.extrusion or face.dxf.elevation.z != edge.dxf.elevation
                    or not _same_boundary(edge, path.vertices)):
                return []
            linked.add(handle)
    if linked != boundaries.keys():
        return []
    vertices = {}
    for handle, edge in boundaries.items():
        for vertex in edge.vertices_in_wcs():
            vertices.setdefault(vertex, set()).add(handle)
    lines = []
    for dim in dimensions:
        d = dim.dxf
        a, b = d.get("defpoint2"), d.get("defpoint3")
        if (d.get("insert", (0, 0, 0)) != (0, 0, 0) or d.extrusion != (0, 0, 1)
                or a == b or a not in vertices or b not in vertices or vertices[a].isdisjoint(vertices[b])
                or d.get("text", "") not in ("", "<>") or not printable(dim)):
            continue
        span = b - a
        if not (d.dimtype & 15):
            angle = math.radians(d.get("angle", 0))
            if abs(span.x * math.sin(angle) - span.y * math.cos(angle)) > 1e-9 * span.magnitude:
                continue
        style = dim.override()
        offset = style.get("dimexo", 0.0) * (style.get("dimscale", 1.0) or 1.0)
        # Use an actual plotted dimension line, not a stale DXF definition
        # point or the bounding box of the whole anonymous display block.
        strokes = [s for s in dim.get_geometry_block() if s.dxftype() == "LINE" and printable(s, d.layer)]
        for line in strokes:
            p, q = line.dxf.start, line.dxf.end
            if (p-q).isclose(span):
                p, q = q, p
            if ((p.isclose(d.defpoint) or q.isclose(d.defpoint)) and (q-p).isclose(span)
                    and math.isclose((p-a).dot(span), 0.0, abs_tol=span.magnitude_square * 1e-10)):
                if _has_extension(strokes, a, p, offset) and _has_extension(strokes, b, q, offset):
                    lines.append(line)
                break
    return lines


def _coverage(fills, outlines, frame):
    """Union painted areas per layout. Holes subtract only from their own fill."""
    if not fills:
        return 0.0
    from PIL import Image, ImageChops, ImageDraw

    budget = 1_000_000

    def contours(entity, matrix):
        nonlocal budget
        for idx, ring in enumerate(_polygons(entity, matrix)):
            budget -= len(ring)
            if budget < 0 or idx >= 4096:
                raise ValueError("fill boundary budget exceeded")
            yield ring

    bounds = _sheet_bounds(frame)
    if not bounds.has_data or min(bounds.size.x, bounds.size.y) <= 1e-9:
        bounds = _sheet_bounds(outlines)
    standalone = not bounds.has_data or min(bounds.size.x, bounds.size.y) <= 1e-9
    if standalone:
        # A fill with no separate sheet outline must not certify itself as
        # small merely by putting text or a remote point outside its edge.
        for e, matrix in fills:
            for ring in contours(e, matrix):
                bounds.extend(ring)
    if not bounds.has_data or min(bounds.size.x, bounds.size.y) <= 1e-9:
        raise ValueError("fill without measurable extents")
    # A single narrow stroke without a separate frame is the drawing itself.
    # Its own tiny bounding strip cannot serve as a full-sheet denominator.
    if (standalone and len(fills) == 1 and fills[0][0].dxftype() in {"POLYLINE", "LWPOLYLINE"}
            and min(bounds.size.x, bounds.size.y) < max(bounds.size.x, bounds.size.y) * .05):
        return 0.0
    x0, y0 = bounds.extmin.x, bounds.extmin.y
    sx, sy = (_GRID - 1) / bounds.size.x, (_GRID - 1) / bounds.size.y
    mask = Image.new("1", (_GRID, _GRID))
    draw = ImageDraw.Draw(mask)
    for entity, matrix in fills:
        rings = []
        for ring in contours(entity, matrix):
            rings.append([(round((x-x0)*sx), round((y-y0)*sy)) for x, y in ring])
        if not rings:
            raise ValueError("unmeasurable solid fill")
        if (len(rings) == 1 or entity.dxftype() in {"POLYLINE", "LWPOLYLINE"}
                or (entity.dxftype() in {"HATCH", "MPOLYGON"}
                    and entity.dxf.get("hatch_style", 0) == const.HATCH_STYLE_IGNORE)):
            for ring in rings:
                draw.polygon(ring, fill=1)
        else:
            local = Image.new("1", mask.size)
            for ring in rings:
                part = Image.new("1", mask.size)
                ImageDraw.Draw(part).polygon(ring, fill=1)
                local = ImageChops.logical_xor(local, part)
            mask = ImageChops.logical_or(mask, local)
            draw = ImageDraw.Draw(mask)
    return round(1.0 - mask.histogram()[0] / (_GRID * _GRID), 6)


# Look for separate drawing titles, not references to other sheets in notes.
_ASSEMBLY_TITLE = re.compile(r"(?:装配|总装|装配总)图(?=$|[\s(（\[【_\-A-Za-z0-9])|\bassembly drawing\b", re.I)
_PART_TITLE = re.compile(r"零件(?:工作)?图(?=$|[\s(（\[【_\-A-Za-z0-9])|\bpart drawing\b", re.I)
_NOTE = re.compile(r"详见|参见|参照|另见|请按|见附图|\b(?:see|refer to|according to)\b", re.I)


def inspect_engineering_style(doc, *, presentation=None, generated=False):
    """Inspect placed objects, including nested INSERTs, without exploding the drawing."""
    validate_presentation(presentation)
    counts, layer_counts, layouts = Counter(), Counter(), {}
    issues, references, warnings = [], [], []
    reported = set()
    overrides = rgb = visits = hidden_geometry = 0
    layers = {layer.dxf.name.casefold(): (layer.is_locked(),
              layer.is_off() or layer.is_frozen() or not layer.dxf.plot or layer.transparency >= 1,
              layer.dxf.hasattr("true_color")) for layer in doc.layers}
    site_keys = {key for key in layers if site_role(key) in _SITE}
    site = False
    site_mixes = {}
    sheet_roles = set()
    printable_dimension = None

    def report(code, message, *, layout=None, entity=None, advisory=False):
        key = (code, layout, advisory)
        if key not in reported:
            reported.add(key)
            item = {"code": code, "message": message, "severity": "warning" if advisory else "error",
                    "layout": layout, "handle": entity.dxf.handle if entity is not None else None}
            (warnings if advisory else issues).append(item)

    def scan(layout):
        name = layout.name
        outlines, frame, fills, arrowheads = [], [], [], []
        measured, dimension_strokes = [], []
        groups = {}
        group_items = {}
        site_categories = {}
        totals = Counter()
        layer_info = {}

        def walk(entities, *, matrix=None, trail=(), inherited="0", border=False, root=None,
                 hidden=False, locked=False, display=False, supplied_tags=()):
            nonlocal visits, overrides, rgb, hidden_geometry, site, printable_dimension
            for e in entities:
                visits += 1
                if visits > _LIMIT:
                    raise ValueError("placed entity budget exceeded")
                kind = e.dxftype()
                if kind == "VIEWPORT":
                    continue
                counts[kind] += 1
                d = e.dxf
                attrs = d.__dict__
                layer = attrs.get("layer", "0")
                if layer == "0":
                    layer = inherited
                layer_counts[layer] += 1
                if layer not in layer_info:
                    key = layer.casefold()
                    layer_info[layer] = (key, layer.upper() in _BORDER_NAMES,
                                         *layers.get(key, (False, False, False)))
                layer_key, layer_border, layer_locked, layer_off, layer_rgb = layer_info[layer]
                in_border = border or layer_border
                is_locked = locked or layer_locked
                off = (hidden or bool(attrs.get("invisible", 0)) or layer_key == "defpoints" or layer_off
                       or ("transparency" in attrs and e.transparency >= 1)
                       or (kind in {"ATTRIB", "ATTDEF"} and d.get("flags", 0) & 1))
                # Direct, visible ByLayer strokes on ordinary layers cannot
                # carry titles, fills or nested references. Keep every outline
                # for the same coverage and sheet/block tests below.
                lw_wide = kind == "LWPOLYLINE" and _lw_width(e, attrs)
                if (kind in {"LINE", "ARC", "CIRCLE", "LWPOLYLINE"} and not trail and not display
                        and not (off or in_border or is_locked or site_keys or layer_rgb)
                        and "true_color" not in attrs and "color_name" not in attrs
                        and follows_layer(attrs.get("color", 256))
                        and not lw_wide):
                    outlines.append(e if matrix is None else (e, matrix))
                    totals["direct_geometry"] += 1
                    continue
                if not off and not in_border and not display and layer_key in site_keys:
                    site = True
                if kind in _REFERENCES or kind.startswith(("TCH_", "TDB")):
                    if len(references) < 32:
                        references.append({"kind": kind, "layout": name, "handle": d.handle, "layer": layer})
                    report("NON_EDITABLE_REFERENCE", "发现图片、底图、OLE 或代理对象，请重建可编辑实体",
                           layout=name, entity=e)
                if kind in _DIMS:
                    if kind in SPECIAL_DIMENSIONS:
                        report("SPECIAL_DIMENSION_REVIEW_REQUIRED", special_dimension_message(kind, d.handle),
                               layout=name, entity=e)
                    block = e.get_geometry_block()
                    if block is not None:
                        ref = block.name.casefold()
                        if ref in trail or len(trail) >= _MAX_DEPTH:
                            report("UNRESOLVED_INSERT", "原生尺寸显示块存在循环引用", layout=name, entity=e)
                        else:
                            walk(block, matrix=matrix, trail=trail+(ref,), inherited=layer,
                                 root=root, hidden=off, locked=is_locked, display=True)
                # Inspect references and filled masks in a native dimension's
                # display block. Its arrows and strokes are not independent parts.
                wide = lw_wide or (kind == "POLYLINE" and e.is_2d_polyline and e.has_width)
                if display and kind not in _FILLS and kind != "INSERT" and not wide:
                    continue
                object_rgb = "true_color" in attrs or "color_name" in attrs
                filled_pattern = (kind == "HATCH" and e.bgcolor is not None)
                true_color = (object_rgb or layer_rgb or filled_pattern
                              or (kind == "HATCH" and e.gradient is not None)
                              or (kind == "MTEXT" and _RGB_TEXT.search(e.text)))
                if true_color:
                    rgb += 1
                    if presentation is None and not display:
                        report("TRUE_COLOR_OVERRIDE", "工程图检测到 RGB 或命名颜色，请改用索引色图层和 ByLayer",
                               layout=name, entity=e, advisory=bool(off))
                if not display and (object_rgb or (not follows_layer(attrs.get("color", 256)) and not (trail and attrs.get("color") == 0))):
                    overrides += 1
                    if presentation is None:
                        report("NOT_BYLAYER", "对象颜色未随图层，请核对固定色和 ByLayer",
                               layout=name, entity=e, advisory=not generated or bool(off))
                if kind == "INSERT":
                    block = doc.blocks.get(d.name)
                    ref = d.name.casefold()
                    if (block is None or ref in trail or len(trail) >= _MAX_DEPTH or
                            block.block.dxf.flags & (const.BLK_XREF | const.BLK_XREF_OVERLAY)):
                        report("UNRESOLVED_INSERT", "块嵌套循环、外部参照或定义缺失，无法确认实际内容",
                               layout=name, entity=e)
                        continue
                    nested_border = in_border or d.name.upper() in _BORDER_NAMES
                    if e.mcount > _LIMIT:
                        raise ValueError("insert array budget exceeded")
                    if len(e.attribs) > _LIMIT - visits:
                        raise ValueError("insert attribute budget exceeded")
                    tags = {a.dxf.tag.casefold() for a in e.attribs} if e.attribs else ()
                    for index, insert in enumerate(e.multi_insert() if e.mcount > 1 else (e,)):
                        parent = root if root is not None else (id(e), index)
                        transform = insert.matrix44()
                        if matrix is not None:
                            transform = transform @ matrix
                        walk(block, matrix=transform, trail=trail+(ref,), inherited=layer, supplied_tags=tags,
                             border=nested_border, root=parent, hidden=off, locked=is_locked, display=display)
                        if insert.attribs:
                            walk(insert.attribs, matrix=matrix, trail=trail+(ref,), inherited=layer,
                                 border=nested_border, root=parent, hidden=off, locked=is_locked, display=display)
                    continue
                if off:
                    if not in_border and not display and kind in _INK:
                        hidden_geometry += 1
                    continue
                # Title fields often sit in border blocks on paper layouts.
                # Their dimensions may be in model space. Ignore unused ATTDEFs.
                if (kind == "DIMENSION" and not trail and not in_border and not is_locked
                        and (d.dimtype & 15) in (0, 1)):
                    measured.append(e)
                if (kind in _DIMS and not is_locked and not trail and not in_border
                        and "dimension" not in sheet_roles):
                    if printable_dimension is None:
                        from ..reference_review import plot_filter
                        printable_dimension = plot_filter(doc)
                    if printable_dimension(e):
                        sheet_roles.add("dimension")
                # A placed constant field supplies its own text unless this
                # INSERT carries an actual attribute for the same tag.
                if kind in {"TEXT", "MTEXT", "ATTRIB"} or (
                    kind == "ATTDEF" and trail and e.is_const and d.tag.casefold() not in supplied_tags
                ):
                    # Most model labels are plain Unicode. Decode formatted
                    # strings, controls and attribute fields through ezdxf.
                    raw = e.text if kind == "MTEXT" else attrs.get("text") if kind == "TEXT" else None
                    label = raw if isinstance(raw, str) and not _TITLE_ESCAPES.search(raw) else e.plain_text()
                    for title in label.strip().splitlines():
                        if len(title) > 100 or _NOTE.search(title):
                            continue
                        if _ASSEMBLY_TITLE.search(title):
                            sheet_roles.add("assembly")
                        if _PART_TITLE.search(title):
                            sheet_roles.add("part")
                if kind in _FILLS:
                    if kind in {"HATCH", "MPOLYGON"} and not (
                            d.get("solid_fill", 0) or d.get("pattern_name", "").upper() == "SOLID"
                            or e.gradient or filled_pattern):
                        totals["pattern_fills"] += 1
                    elif display and kind in {"SOLID", "TRACE"}:
                        arrowheads.append((e, matrix))
                    else:
                        fills.append((e, matrix))
                if wide:
                    (dimension_strokes if display else fills).append((e, matrix))
                if display:
                    continue
                if not wide and kind in _INK:
                    (frame if in_border else outlines).append((e, matrix))
                category = ("geometry" if kind in _INK else "text" if kind in _TEXT else
                            "dimensions" if kind in _DIMS else None)
                if category and not in_border:
                    totals[("nested_" if trail else "direct_") + category] += 1
                    if root is not None:
                        groups.setdefault(root, Counter())[category] += 1
                        if category == "geometry":
                            group_items.setdefault(root, []).append((e, matrix))
                    if is_locked:
                        report("LOCKED_CONTENT", "主体、文字或尺寸位于锁定图层，无法直接编辑",
                               layout=name, entity=e)
                    if site_keys and not trail and name not in site_mixes:
                        role = site_role(layer)
                        if ((layer == "0" and category in {"text", "dimensions"}) or
                                (role in _SITE and category != "geometry") or
                                (role == "文字" and category != "text") or
                                (role == "标注线" and category != "dimensions")):
                            site_mixes[name] = e
                        elif (role is None and kind not in {"ATTDEF", "ATTRIB"}
                              and not (kind in {"TEXT", "MTEXT", "LINE"} and e.has_xdata("CAD_TITLEBLOCK"))
                              and site_categories.setdefault(layer_key, category) != category):
                            # Preserve custom names but keep directly editable
                            # geometry, text and dimensions on separate layers.
                            site_mixes[name] = e

        try:
            walk(layout)
        finally:
            # The local recursive walker closes over the sheet lists and
            # drawing. Release them on return, including malformed inputs.
            del walk
        if group_items:
            largest = max(group_items, key=lambda key: groups[key]["geometry"])
            content = groups[largest]
            others = totals["direct_geometry"] + totals["nested_geometry"] - content["geometry"]
            items = group_items[largest]
            dominant = not others or (content["geometry"] >= 8 and others <= content["geometry"] / 8)
            wrapped = dominant and (content["dimensions"] or content["geometry"] >= 32 or
                                    (content["geometry"] >= 4 and content["text"]))
            # A single detailed path or a few long lines can span a full
            # sheet even with every title and annotation outside the INSERT.
            measure = (frame and len(group_items) == 1 and others <= 1 and
                       (content["geometry"] >= 4 or any(_detailed_outline(e) for e, _ in items)))
            if frame and not content["dimensions"] and (wrapped or measure):
                page, block = _sheet_bounds(frame), _sheet_bounds(items)
                if page.has_data and block.has_data and page.size.x > 0 and page.size.y > 0:
                    x, y = block.size.x / page.size.x, block.size.y / page.size.y
                    if x < .20 and y < .20:
                        wrapped = False
                    elif measure and x >= .50 and y >= .50:
                        wrapped = True
            if wrapped:
                report("SHEET_AS_BLOCK", "主体和图面内容被封装在单个块里，请保留可单独编辑的几何、文字和尺寸",
                       layout=name)
        if not frame and layout.is_modelspace and measured and fills:
            outlines.extend(_section_dimension_lines(outlines, fills, measured, printable_dimension))
        fills.extend(dimension_strokes)
        # Without any geometry, a dimension-only sample has no sheet area
        # against which its own arrowheads can be measured.
        if frame or outlines or fills:
            fills.extend(arrowheads)
        ratio = _coverage(fills, outlines, frame)
        if ratio >= _FULL_SHEET and presentation is None:
            report("SHEET_BACKGROUND", f"实心填充或遮挡覆盖约 {ratio:.1%}，请取消整幅底色和展板装饰",
                   layout=name)
        layouts[name] = {key: totals[key] for key in (
            "direct_geometry", "direct_text", "direct_dimensions", "nested_geometry",
            "nested_text", "nested_dimensions", "pattern_fills")}
        layouts[name].update(solid_fills=len(fills), solid_coverage=ratio)

    try:
        for layout in doc.layouts:
            scan(layout)
        if site:
            for name, entity in site_mixes.items():
                report("SITE_LAYER_MIX", "请把建筑、道路、绿化、文字和原生尺寸分别放入对应专业层",
                       layout=name, entity=entity)
        if hidden_geometry and not any(s["direct_geometry"] or s["nested_geometry"] for s in layouts.values()):
            report("HIDDEN_SUBJECT", "主体几何仅位于关闭、冻结或不可打印的图层")
        if sheet_roles == {"assembly", "part"}:
            report("MECHANICAL_SET_NO_DIMENSIONS",
                   "同时发现装配图与零件图标题，但全图缺少可见、可独立编辑的原生尺寸。"
                   "请逐页核对源图并重建尺寸，文字或散线不能代替尺寸标注。")
    except Exception as exc:
        report("STYLE_INSPECTION_INCOMPLETE", f"无法完整核对图面和填充范围 ({type(exc).__name__})")
    return {"schema": "cad-engineering-style/v1", "status": "failed" if issues else "passed",
            "mode": "presentation" if presentation else "engineering", "presentation": presentation,
            "site_plan": site, "entity_types": dict(sorted(counts.items())),
            "layers": dict(sorted(layer_counts.items())), "color_overrides": overrides,
            "rgb_objects": rgb, "references": references, "layouts": layouts,
            "solid_coverage_limit": _FULL_SHEET, "issues": issues, "warnings": warnings}
