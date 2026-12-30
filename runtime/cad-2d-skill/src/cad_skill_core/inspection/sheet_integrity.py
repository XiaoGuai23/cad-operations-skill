"""Shared, read-only checks for plotted labels and mechanical sheet conventions.

Automatic style checks are deliberately limited to the complete default Chinese
mechanical profile. Explicit customer templates can opt out of profile checks.
"""
from __future__ import annotations

from collections import defaultdict
from math import floor, hypot
import re
from typing import Any

from ezdxf.lldxf.encoding import decode_dxf_unicode

from ..dimension_labels import NATIVE_DIMENSIONS
from .dimension_evidence import is_plottable


LAYERS = {
    "OUTLINE": ("粗实线", 7), "THIN": ("细实线", 3), "DIM": ("标注线", 3),
    "CENTER": ("中心线", 1), "HIDDEN": ("虚线", 2), "HATCH": ("剖面线", 3),
    "TEXT": ("文字", 7), "FRAME": ("图框", 7),
}
LINETYPES = {name: role if role in {"CENTER", "HIDDEN"} else "CONTINUOUS"
             for role, (name, _) in LAYERS.items()}
DIM_COLORS = ("dimclrd", "dimclre", "dimclrt")
_PLACED = NATIVE_DIMENSIONS | {"INSERT", "TEXT", "MTEXT", "ATTDEF", "ATTRIB", "LINE"}
_DIM_LAYERS = {"DIM", "DIMS", "DIMENSION", "标注线", "尺寸", "尺寸标注"}
_BROKEN = re.compile(r"[\ufffd\ud800-\udfff]|\?{2,}|(?<=[\u3400-\u9fff])\?\s*(?=[\d\u3400-\u9fff])")
_NOMINAL = re.compile(r"(?:[⌀ΦφØRr∅]|%%[Cc])?\s*([+-]?\d+(?:[.,]\d+)?)\s*(?:mm|[Hh]\d+|±.+)?")


def follows_layer(value: int | None) -> bool:
    """Accept ACI and the signed/unsigned packed DWG representation of ByLayer."""
    return value in (256, -1073741568, 0xC0000100)


def default_mechanical_sheet(doc) -> bool:
    return all(name in doc.layers and doc.layers.get(name).color == color
               and not doc.layers.get(name).dxf.hasattr("true_color")
               for name, color in LAYERS.values())


def placed_graphics(doc, *, plotted_only: bool = False):
    """Walk layouts and reachable definitions once, without expanding repeated blocks.

    Unused library definitions do not prove that a required inscription was
    placed. DIMENSION graphics are displayed with their parent, never treated
    as detached dimension fragments.
    """
    pending = [(layout.name, layout, "0", False) for layout in doc.layouts]
    seen = set()
    while pending:
        scope, container, parent, dimension_part = pending.pop()
        key = (container.block_record_handle, parent if plotted_only else "", dimension_part)
        if key in seen:
            continue
        seen.add(key)
        for entity in container:
            kind = entity.dxftype()
            if kind not in _PLACED:
                continue
            if plotted_only and not is_plottable(doc, entity, parent):
                continue
            if kind == "ATTDEF" and (not entity.is_const or entity.is_invisible):
                continue
            layer = entity.dxf.layer if entity.dxf.layer != "0" else parent
            if kind == "INSERT":
                for attr in entity.attribs:
                    if not plotted_only or (not attr.is_invisible and is_plottable(doc, attr, layer)):
                        yield scope, attr, dimension_part
                block = entity.block()
                if block is not None:
                    pending.append((f"block:{block.name}", block, layer, dimension_part))
            elif kind in NATIVE_DIMENSIONS:
                block = entity.get_geometry_block()
                if block is not None:
                    pending.append((scope, block, layer, True))
            yield scope, entity, dimension_part


def plotted_texts(doc):
    for _, e, _ in placed_graphics(doc, plotted_only=True):
        if e.dxftype() in {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}:
            # ezdxf's plain_text maps %%c to Ø. Preserve the engineering
            # diameter sign ⌀ separately from the distinct literal glyph Ø.
            raw = e.text if e.dxftype() == "MTEXT" else e.dxf.text
            raw = re.sub(r"%%[cC]", "⌀", raw)
            if e.dxftype() == "MTEXT":
                from ezdxf.tools.text import plain_mtext

                raw = plain_mtext(raw)
            yield decode_dxf_unicode(raw)


def dimension_formats(dim):
    """Read effective text templates, including entity overrides hidden by a stale cache."""
    style = dim.override()
    for key in ("dimpost", "dimapost"):
        if key == "dimapost" and not style.get("dimalt", 0):
            continue
        value = style.get(key, "")
        if value:
            yield key.upper(), str(value)


def _linear_display_difference(dim):
    """Compare a simple decimal prefix/suffix with the current displayed text.

    Compute the value read-only. Calling DIMENSION.render() on the user's
    drawing would replace *D references and could conceal a stale cache.
    Rich text, alternate units and separate tolerances require other checks.
    """
    if dim.dimtype not in (0, 1):
        return None
    style = dim.override()
    post = style.get("dimpost", "") or "<>"
    text = dim.dxf.get("text", "") or "<>"
    if ((post == "<>" and text == "<>") or post.count("<>") != 1 or text.count("<>") != 1
            or any(c in post + text for c in "\\{}%")
            or any(style.get(k, 0) for k in ("dimalt", "dimtol", "dimlim"))
            or style.get("dimlunit", 2) != 2):
        return None
    block = dim.get_geometry_block()
    labels = [e for e in block if e.dxftype() in {"TEXT", "MTEXT"}] if block is not None else []
    if len(labels) != 1:
        return None
    from ezdxf.render.dim_base import format_text

    try:
        factor = float(style.get("dimlfac", 1.0))
        decimals = int(style.get("dimdec", 2))
        if factor <= 0 or not 0 <= decimals <= 8:
            return None
        number = format_text(
            dim.get_measurement() * factor, dimrnd=style.get("dimrnd", 0) or None,
            dimdec=decimals, dimzin=style.get("dimzin", 0), dimdsep=style.get_decimal_separator(),
        )
    except (ArithmeticError, TypeError, ValueError, AttributeError):
        return None
    expected = text.replace("<>", post.replace("<>", number)).strip()
    shown = decode_dxf_unicode(labels[0].plain_text()).strip()
    if expected != shown:
        return expected, shown
    return None


def _detached_labels(lines, labels):
    """Look for cross-layer numbers by a dimension shaft with two inward arrow strokes.

    Avoid guessing from a nearby number alone (e.g. a table or a title block).
    Restrict comparisons to the same layout/block and a local spatial bucket.
    """
    if not lines or not labels:
        return

    def endpoint(point):
        return tuple(round(float(v), 5) for v in point)

    ends = defaultdict(list)
    cell = max(height for _, _, _, height in labels) * 2
    cells = {(floor(p.x / cell) + i, floor(p.y / cell) + j)
             for _, _, p, _ in labels for i in (-1, 0, 1) for j in (-1, 0, 1)}
    candidates = []
    for line in lines:
        a, b = line.dxf.start, line.dxf.end
        mid = a.lerp(b)
        key = (floor(mid.x / cell), floor(mid.y / cell))
        if key in cells and abs(a.z - b.z) <= 1e-5:
            candidates.append((key, mid, line))
            ends[endpoint(a)]
            ends[endpoint(b)]
    if not candidates:
        return
    for line in lines:
        a, b = line.dxf.start, line.dxf.end
        for start, end in ((a, b), (b, a)):
            nearby = ends.get(endpoint(start))
            if nearby is not None:
                nearby.append(end)

    def inward(a, b):
        dx, dy = b.x - a.x, b.y - a.y
        sq = dx * dx + dy * dy
        for q in ends[endpoint(a)]:
            vx, vy = q.x - a.x, q.y - a.y
            forward = dx * vx + dy * vy
            if 0 < forward < 0.3 * sq and 0.02 * forward < abs(dx * vy - dy * vx) < forward:
                return True
        return False

    grid = defaultdict(list)
    for key, mid, line in candidates:
        a, b = line.dxf.start, line.dxf.end
        if inward(a, b) and inward(b, a):
            grid[key].append((mid, line))
    for text, value, anchor, height in labels:
        cx, cy = floor(anchor.x / cell), floor(anchor.y / cell)
        nearby_lines = (pair for i in (cx - 1, cx, cx + 1) for j in (cy - 1, cy, cy + 1)
                        for pair in grid.get((i, j), ()))
        possible = None
        for mid, line in nearby_lines:
            if abs(anchor.z - mid.z) > 1e-5 or hypot(anchor.x - mid.x, anchor.y - mid.y) > 2 * height:
                continue
            length = line.dxf.start.distance(line.dxf.end)
            if abs(length - value) <= max(0.01, length * 0.005):
                yield text, line, True
                break
            if line.dxf.layer.upper() in _DIM_LAYERS:
                possible = line
        else:
            if possible is not None:
                yield text, possible, False


def inspect_sheet_integrity(doc, *, mechanical: bool | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return definite errors and items that require a human decision, without modifying doc."""
    faults, reviews = [], []
    managed = default_mechanical_sheet(doc) if mechanical is None else mechanical

    def record(bucket, code, e, message, scope="", layer=None):
        bucket.append({"code": code, "handle": str(e.dxf.handle or ""),
                       "layer": layer if layer is not None else e.dxf.layer,
                       "layout": scope, "message_zh": message})

    if managed:
        if not follows_layer(doc.header.get("$CECOLOR", 256)):
            reviews.append({"code": "MECHANICAL_DEFAULT_COLOR", "handle": "", "layout": "", "layer": "",
                            "message_zh": "新对象默认色 CECOLOR 未设置为随层"})
        if str(doc.header.get("$CELTYPE", "BYLAYER")).upper() != "BYLAYER":
            reviews.append({"code": "MECHANICAL_DEFAULT_LINETYPE", "handle": "", "layout": "", "layer": "",
                            "message_zh": "新对象默认线型 CELTYPE 未设置为随层"})
        for name, expected in LINETYPES.items():
            if name not in doc.layers:
                continue  # The generation profile checks required layer presence.
            layer = doc.layers.get(name)
            actual = layer.dxf.linetype.upper()
            if actual != expected or expected not in doc.linetypes:
                record(faults, "MECHANICAL_LAYER_LINETYPE", layer,
                       f"{name} 层应使用 {expected}，实际为 {actual}，请核对线型定义", layer=name)
            elif expected in {"CENTER", "HIDDEN"} and not doc.linetypes.get(expected).simplified_line_pattern():
                record(faults, "MECHANICAL_LAYER_PATTERN", layer,
                       f"{name} 层的 {expected} 线型缺少可识别的间隔，实际可能显示为连续实线", layer=name)
            if not layer.dxf.plot or layer.is_off() or layer.is_frozen():
                record(reviews, "MECHANICAL_LAYER_VISIBILITY", layer,
                       f"{name} 层关闭、冻结或不打印，请确认图纸内容完整", layer=name)
            weight = 70 if name in {"粗实线", "图框"} else 35
            if layer.dxf.lineweight != weight:
                record(reviews, "MECHANICAL_LAYER_LINEWEIGHT", layer,
                       f"{name} 层线宽未采用默认 {weight / 100:g} mm，请按打印要求复核", layer=name)
        for layout in doc.layouts:
            for e in layout:
                name = e.dxf.get("layer", "0")
                if name not in LINETYPES:
                    continue
                if e.dxf.get("linetype", "BYLAYER").upper() not in {"BYLAYER", LINETYPES[name]}:
                    record(faults, "MECHANICAL_OBJECT_LINETYPE", e,
                           f"#{e.dxf.handle} 在{name}层上单独指定了不同线型", layout.name)
                if e.dxf.color != 256 or e.dxf.hasattr("true_color") or e.dxf.hasattr("color_name"):
                    record(reviews, "MECHANICAL_OBJECT_COLOR", e,
                           f"#{e.dxf.handle} 在{name}层的颜色未随层", layout.name)
                if e.dxf.lineweight != -1:
                    record(reviews, "MECHANICAL_OBJECT_LINEWEIGHT", e,
                           f"#{e.dxf.handle} 在{name}层单独指定了线宽，请按打印要求复核", layout.name)

    lines = defaultdict(list)
    labels = defaultdict(list)
    for scope, e, dimension_part in placed_graphics(doc):
        kind = e.dxftype()
        if kind == "LINE":
            # Imported or exploded dimension strokes can be on layer 0 or
            # any customer layer. Never use a native dimension's display block.
            if not dimension_part:
                lines[scope].append(e)
            continue
        if kind == "INSERT":
            continue
        raw = e.text if kind == "MTEXT" else e.dxf.get("text", "")
        fields = [("TEXT", raw)]
        if kind == "DIMENSION":
            fields.extend(dimension_formats(e))
            difference = _linear_display_difference(e)
            if difference:
                expected, shown = difference
                record(faults, "DIMENSION_FORMAT_CACHE_MISMATCH", e,
                       f"#{e.dxf.handle} 尺寸格式按定义应显示 {expected!r}，缓存显示 {shown!r}，请核对原文和定义点", scope)
            if managed and any(not follows_layer(e.override().get(c, 0)) for c in DIM_COLORS):
                record(reviews, "MECHANICAL_DIMENSION_COLOR", e,
                       f"#{e.dxf.handle} 标注线、界线或文字颜色未随层", scope)
        for field, value in fields:
            text = decode_dxf_unicode(value or "")
            if (_BROKEN.search(text) or (text.strip() == "?" and (kind == "DIMENSION" or dimension_part))
                    or (kind == "DIMENSION" and ("?<>" in text or "<>?" in text))):
                record(faults, "DAMAGED_DIMENSION_FORMAT" if field != "TEXT" else "DAMAGED_SHEET_TEXT", e,
                       f"#{e.dxf.handle} 的 {field} 含连续问号、损坏字符或异常尺寸占位符，请核对原文", scope)
        if not dimension_part and kind in {"TEXT", "MTEXT"} and len(raw) <= 128:
            text = e.plain_text().strip()
            match = _NOMINAL.fullmatch(text)
            if match:
                height = e.dxf.height if kind == "TEXT" else e.dxf.char_height
                labels[scope].append((e, abs(float(match[1].replace(",", "."))), e.dxf.insert,
                                      max(float(height), 1e-6)))
    for scope, linework in lines.items():
        for text, shaft, matched in _detached_labels(linework, labels.get(scope, [])):
            record(faults if matched else reviews, "DETACHED_DIMENSION_LABEL", text,
                   f"文字 #{text.dxf.handle} 与带箭头的标注线 #{shaft.dxf.handle} 分离，请按尺寸清单核对并重建原生标注",
                   scope)
    return faults, reviews
