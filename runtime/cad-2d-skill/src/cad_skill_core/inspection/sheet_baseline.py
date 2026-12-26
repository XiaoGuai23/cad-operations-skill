"""Checks that depend on a separate approved mechanical drawing or template.

Operate only on loaded drawings. Never open drawings, render native entities in
place, or follow xrefs. Identity of geometry is independent of DXF handles.
"""
from __future__ import annotations

from collections import Counter
from math import isfinite

from ezdxf.lldxf.encoding import decode_dxf_unicode

from .dimension_evidence import is_plottable


_OUTLINES = frozenset({
    "LINE", "ARC", "CIRCLE", "ELLIPSE", "LWPOLYLINE", "POLYLINE", "SPLINE",
    "SOLID", "TRACE", "HATCH", "3DFACE", "MESH",
})
_AUXILIARY = {"FRAME", "BORDER", "TITLE", "TITLEBLOCK", "TITLE_BLOCK", "DIM", "图框", "图签", "标题栏", "标注线"}


def _new_outlines(doc, layout, protected, pending):
    from ezdxf import bbox

    budget = 100_000

    def visit(items, parent="0", ancestors=()):
        nonlocal budget
        for entity in items:
            if budget <= 0:
                pending.append(f"{layout.name} 模板上图元较多，需在打印预览中复查边界")
                break
            budget -= 1
            kind = entity.dxftype()
            if (not ancestors and entity.dxf.handle in protected) or kind not in _OUTLINES | {"INSERT"}:
                continue
            layer = parent if entity.dxf.layer == "0" else entity.dxf.layer
            if layer.upper() in _AUXILIARY or not is_plottable(doc, entity, parent):
                continue
            if kind == "INSERT":
                key = entity.dxf.name.casefold()
                if key in ancestors or len(ancestors) >= 8 or entity.mcount > 1:
                    pending.append(f"{layout.name} 的组合块 {entity.dxf.name} 需复核实际打印范围")
                    continue
                yield from visit(entity.virtual_entities(), layer, (*ancestors, key))
                continue
            bounds = bbox.extents([entity], fast=True)
            if bounds.has_data and max(bounds.size.x, bounds.size.y) > 1e-8:
                yield layer.casefold(), bounds.extmin, bounds.extmax

    yield from visit(layout)


def _coverage(limits, low, high):
    """0 for disjoint, 1 for possible clipping and 2 for full containment."""
    xmin, ymin, xmax, ymax = limits
    eps = 1e-6
    if high.x < xmin - eps or high.y < ymin - eps or low.x > xmax + eps or low.y > ymax + eps:
        return 0
    return 1 + int(low.x >= xmin - eps and low.y >= ymin - eps and high.x <= xmax + eps and high.y <= ymax + eps)


def frame_geometry_check(doc, protected, model_border, errors, pending):
    """Check that new, printable part geometry reaches the protected template.

    Viewport bounds are conservative for curves. A clipped or non-plan view
    always requires a plot review, even when its enclosing rectangle overlaps.
    """
    from ezdxf.lldxf import const
    from ezdxf.math import BoundingBox2d, Z_AXIS

    model = list(_new_outlines(doc, doc.modelspace(), protected, pending))
    paper = [layout for layout in doc.layouts if layout.is_any_paperspace]
    if not model:
        if not any(next(_new_outlines(doc, layout, protected, pending), None) for layout in paper):
            (pending if pending else errors).append("模板中未发现新增的可打印零件轮廓，请复核图层、底图和套框结果")
        return

    if model_border:
        states = [_coverage(model_border, lo, hi) for _, lo, hi in model]
        if not any(states):
            errors.append("新增模型几何全部位于本次图框以外")
        elif min(states) != 2:
            pending.append("部分新增模型几何可能超出本次图框，需复核打印预览")

    projections = []
    unsupported = False
    has_viewport = False
    for layout in paper:
        for viewport in layout.viewports():
            data = viewport.dxf
            if data.id <= 1:
                continue
            has_viewport = True
            if (data.status <= 0 or data.flags & const.VSF_TURN_VIEWPORT_OFF
                    or min(data.width, data.height, data.view_height) <= 1e-8):
                continue
            if (not data.view_direction_vector.isclose(Z_AXIS)
                    or data.flags & (const.VSF_PERSPECTIVE_MODE | const.VSF_FRONT_CLIPPING |
                                     const.VSF_BACK_CLIPPING | const.VSF_NON_RECTANGULAR_CLIPPING)
                    or data.clipping_boundary_handle not in (None, "0", "")):
                unsupported = True
                pending.append(f"{layout.name} 视口 #{data.handle} 使用特殊投影或裁剪，需核对打印预览")
                continue
            limits = (data.center.x - data.width / 2, data.center.y - data.height / 2,
                      data.center.x + data.width / 2, data.center.y + data.height / 2)
            if layout.dxf.plot_type == 4:  # explicit plot window in paper coordinates
                window = (layout.dxf.plot_window_x1, layout.dxf.plot_window_y1,
                          layout.dxf.plot_window_x2, layout.dxf.plot_window_y2)
                limits = (max(limits[0], window[0]), max(limits[1], window[1]),
                          min(limits[2], window[2]), min(limits[3], window[3]))
                if limits[2] <= limits[0] or limits[3] <= limits[1]:
                    continue
            frozen = {str(name).casefold() for name in viewport.frozen_layers}
            projections.append((viewport.get_transformation_matrix(), limits, frozen))
    if not has_viewport:
        if not model_border and any(any(e.dxf.handle in protected and e.dxftype() != "VIEWPORT" for e in layout)
                                    for layout in paper):
            pending.append("图框在布局中，未发现连通模型的视口，请核对实际打印范围")
        return
    if not projections:
        if not unsupported:
            errors.append("本次图框没有有效、开启并位于打印区域内的视口")
        return
    states = []
    for name, low, high in model:
        result = 0
        for matrix, limits, frozen in projections:
            if name in frozen:
                continue
            box = BoundingBox2d(matrix.transform_vertices(
                ((low.x, low.y), (low.x, high.y), (high.x, low.y), (high.x, high.y))))
            result = max(result, _coverage(limits, box.extmin, box.extmax))
            if result == 2:
                break
        states.append(result)
    if not any(states) and not unsupported:
        errors.append("新增模型几何未进入任何有效视口，请核对视口范围、打印窗口和冻结层")
    elif min(states) != 2:
        pending.append("部分新增几何可能被视口裁切或冻结，请核对成品 PDF")


def _coordinate(value):
    numbers = tuple(float(v) for v in value)
    if not all(isfinite(v) for v in numbers):
        raise ValueError("尺寸中存在无效坐标")
    return tuple(round(v, 6) for v in numbers)


def _dimension_signature(layout, dim):
    """Match on the definition, not a cached number or a possibly renumbered handle."""
    dxf = dim.dxf
    points = tuple((field, _coordinate(dxf.get(field)))
                   for field in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5")
                   if dxf.hasattr(field))
    measured = dim.get_measurement()
    if isinstance(measured, (float, int)):
        measured = _coordinate((measured,))
    else:
        measured = _coordinate(measured)
    style = dim.override()
    block = dim.get_geometry_block()
    labels = tuple(sorted(
        decode_dxf_unicode(e.plain_text()) for e in block
        if e.dxftype() in ("TEXT", "MTEXT") and is_plottable(dim.doc, e, dxf.layer)
    )) if block is not None else ()
    return (
        layout.name.casefold(), dim.dimtype, points, measured, labels,
        round(float(dxf.get("angle", 0.0)) % 360, 6) % 360,
        _coordinate(dxf.extrusion), round(float(style.get("dimlfac", 1.0)), 10),
        decode_dxf_unicode(dxf.get("text", "") or "<>"),
        decode_dxf_unicode(style.get("dimpost", "") or ""),
        bool(is_plottable(dim.doc, dim)),
    )


def compare_dimensions(doc, baseline, errors: list[str]) -> int:
    """Compare an approved drawing's top-level native dimensions as a multiset.

    Include the space, definition and displayed values. This detects a missing
    dimension replaced with a second copy of another one even when totals match.
    """
    def inventory(drawing):
        result = Counter()
        for layout in drawing.layouts:
            for dim in layout.query("DIMENSION"):
                try:
                    key = _dimension_signature(layout, dim)
                except (ValueError, TypeError, AttributeError, ArithmeticError, NotImplementedError) as exc:
                    errors.append(f"{layout.name} 尺寸 #{dim.dxf.handle} 定义点或测量值无法核对 ({type(exc).__name__})")
                    continue
                if not key[4] or not key[-1]:
                    errors.append(f"{layout.name} 尺寸 #{dim.dxf.handle} 不可打印或缺可见读数")
                result[key] += 1
        return result

    if doc.units != baseline.units:
        errors.append("尺寸基准与成图的绘图单位不一致")
    expected = inventory(baseline)
    if not expected:
        errors.append("尺寸基准缺少布局顶层可核对的原生尺寸")
        return 0
    actual = inventory(doc)
    for label, delta in (("缺少", expected - actual), ("多出", actual - expected)):
        if not delta:
            continue
        examples = []
        for key in delta:
            space, kind, points, _, labels = key[:5]
            anchor = points[0][1] if points else ()
            examples.append(f"{space} 类型 {kind} {''.join(labels)[:60]!r} 定义点 {anchor}")
            if len(examples) == 5:
                break
        errors.append(f"与尺寸基准相比{label} {sum(delta.values())} 条，核对位置、类型及读数。"
                      + "，".join(examples))
    return sum(expected.values())
