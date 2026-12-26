"""Convert a traceable Model3DSpec into a cad-skill.sw/1 feature history."""

from __future__ import annotations

import re
from math import dist, fsum, hypot
from typing import Any

from pydantic import ValidationError

from .models import (
    Box3D,
    CompoundSolid3D,
    Cylinder3D,
    CylinderBoss3D,
    ExtrudePolygon3D,
    Flange3D,
    Model3DSpec,
    SlottedBracket3D,
    SteppedShaft3D,
)

_Point = tuple[float, float]
_Loop = list[_Point]
_MAX_FEATURES = 64
_MAX_MM = 50_000
_MIN_MM = 0.01


def _validate_input(source: dict) -> Model3DSpec:
    if not isinstance(source, dict) or not isinstance(source.get("body"), dict):
        raise ValueError("需要包含 body 的 Model3DSpec 对象")
    try:
        spec = Model3DSpec.model_validate(source)
    except ValidationError as exc:
        error = exc.errors(include_input=False, include_url=False)[0]
        field = ".".join(map(str, error["loc"])) or "Model3DSpec"
        raise ValueError(f"三维输入无效，{field} {error['msg']}") from exc

    # compiler3d can return a valid placeholder box when the real geometry failed.
    status = spec.validation
    if status.conflicts or status.missing:
        issues = status.conflicts + status.missing
        raise ValueError("三维参数存在冲突或缺失，请先修正 " + "、".join(issues)[:240])
    pending = set(status.unconfirmed_mating_params)
    pending.update(p.name for p in status.parameter_provenance if p.affects_mating and p.origin == "system_assumed")
    if pending:
        raise ValueError("请先确认配合参数 " + "、".join(sorted(pending)))
    if status.readiness != "fit_ready":
        raise ValueError(f"不能将示意或不完整的模型转为工作树，当前状态为 {status.readiness}")

    # A manually supplied JSON body can omit dimensions with illustrative
    # defaults in the old schema. Do not silently choose a size for a part.
    body = spec.body
    required = set()
    if isinstance(body, Flange3D):
        required.add("thickness")
        if not body.hub_height and body.hub_diameter:
            raise ValueError("指定轮毂直径时需要正数 hub_height")
        if not body.hole_count and (body.hole_diameter or body.bolt_circle_diameter):
            raise ValueError("指定螺栓孔径或节圆时需要正整数 hole_count")
    elif isinstance(body, SlottedBracket3D):
        required.update(("thickness", "slot_length", "slot_width", "corner_radius"))
        if body.hole_diameter is not None:
            required.add("hole_inset")
    elif isinstance(body, CompoundSolid3D):
        required.add("base_height")
        if body.base_shape == "box":
            required.update(("width", "depth"))
        else:
            required.add("outer_diameter")
            if body.corner_radius:
                raise ValueError("圆柱基体不支持 corner_radius 圆角")
    missing = required - body.model_fields_set
    if missing:
        raise ValueError("请补全实体尺寸 " + "、".join(sorted(missing)))
    return spec


def _cross(a: _Point, b: _Point, c: _Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _intersect(a: _Point, b: _Point, c: _Point, d: _Point) -> bool:
    """Closed segments, including endpoint contact and collinear overlap."""
    for i in (0, 1):
        if max(a[i], b[i]) + 1e-9 < min(c[i], d[i]) or max(c[i], d[i]) + 1e-9 < min(a[i], b[i]):
            return False
    return _cross(a, b, c) * _cross(a, b, d) <= 1e-14 and _cross(c, d, a) * _cross(c, d, b) <= 1e-14


def _loop(points: _Loop, label: str) -> _Loop:
    loop = points[:-1] if points[0] == points[-1] else points[:]
    if not 3 <= len(loop) <= 128 or len(set(loop)) != len(loop):
        raise ValueError(f"{label}需要 3 至 128 个互异顶点")
    if any(abs(v) > _MAX_MM for pt in loop for v in pt):
        raise ValueError(f"{label}坐标超出 ±50000 mm")
    for i, b in enumerate(loop):
        a, c = loop[i - 1], loop[(i + 1) % len(loop)]
        if dist(a, b) < _MIN_MM:
            raise ValueError(f"{label}边长小于 0.01 mm")
        forward = (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1])
        if abs(_cross(a, b, c)) < 1e-9 and forward <= 0:
            raise ValueError(f"{label}存在折返边")
        for j in range(i + 2, len(loop)):
            if i == 0 and j == len(loop) - 1:
                continue
            if _intersect(a, b, loop[j - 1], loop[j]):
                raise ValueError(f"{label}自交或自接触")
    area2 = fsum(_cross(loop[0], loop[i - 1], loop[i]) for i in range(2, len(loop)))
    if abs(area2) <= 1e-7:
        raise ValueError(f"{label}面积为零或过小")
    if area2 < 0:
        loop[1:] = reversed(loop[1:])
    return loop


def _inside(point: _Point, loop: _Loop) -> bool:
    """Odd-even ray test. The calling code separately rejects touching edges."""
    x, y = point
    inside = False
    for i, (x2, y2) in enumerate(loop):
        x1, y1 = loop[i - 1]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _touch(a: _Loop, b: _Loop) -> bool:
    for axis in (0, 1):
        av, bv = [p[axis] for p in a], [p[axis] for p in b]
        if max(av) + 1e-9 < min(bv) or max(bv) + 1e-9 < min(av):
            return False
    return any(_intersect(a[i - 1], p, b[j - 1], q) for i, p in enumerate(a) for j, q in enumerate(b))


class _Tree:
    def __init__(self) -> None:
        self.features: list[dict[str, Any]] = []
        self.contours = 0
        self.tops: dict[str, float] = {}

    def add(self, name: str, op: str, profile: str, **params: Any) -> str:
        if len(self.features) >= _MAX_FEATURES:
            raise ValueError("工作树最多支持 64 个特征")
        pattern = params.get("pattern", {})
        count = pattern.get("count", pattern.get("nx", 1) * pattern.get("ny", 1))
        if count > 64:
            raise ValueError("一组最多支持 64 个孔")
        self.contours += count
        if self.contours > 256:
            raise ValueError("工作树最多支持 256 个轮廓")
        for key in ("x", "y"):
            if abs(params.get(key, 0)) > _MAX_MM:
                raise ValueError(f"{name} 的 {key} 坐标超出 ±50000 mm")
        for key in ("width", "height", "depth", "diameter", "radius", "pcd", "pitch_x", "pitch_y"):
            value = params.get(key, pattern.get(key))
            if value is None or (key == "radius" and value == 0):
                continue
            if not _MIN_MM <= value <= _MAX_MM:
                raise ValueError(f"{name} 的 {key} 必须介于 0.01 和 50000 mm 之间")
        if profile == "slot" and params["width"] <= params["height"] + 1e-6:
            raise ValueError("长圆槽的槽长必须大于槽宽，且应保留可建模的直边")
        if profile == "rect" and 2 * params.get("radius", 0) >= min(params["width"], params["height"]) - 1e-6:
            raise ValueError("圆角半径过大，矩形短边剩余直线段过短")
        fid = f"f{len(self.features) + 1}"
        if op == "boss":
            top = self.tops[params["support"]] if "support" in params else 0.0
            self.tops[fid] = top + params["depth"]
            if self.tops[fid] > _MAX_MM:
                raise ValueError(f"{name} 的总高度超过 50000 mm")
        self.features.append(dict(id=fid, name=name, op=op, profile=profile, **params))
        return fid

    def hole(self, name: str, diameter: float, x: float = 0, y: float = 0, **kwargs: Any) -> str:
        return self.add(name, "cut", "circle", diameter=diameter, through=True, x=x, y=y, **kwargs)

    def through_holes(self, holes: list[tuple[float, float, float]]) -> None:
        for i, (x, y, dia) in enumerate(holes, 1):
            self.hole(f"通孔{i}", dia, x, y)


def _flange(tree: _Tree, body: Flange3D) -> None:
    base = tree.add("基盘", "boss", "circle", diameter=body.outer_diameter, depth=body.thickness)
    if body.hub_height:
        tree.add("轮毂", "boss", "circle", diameter=body.hub_diameter, depth=body.hub_height, support=base)
    if body.bore_diameter:
        tree.hole("中心通孔", body.bore_diameter)
    if body.hole_count:
        pcd, dia = body.bolt_circle_diameter, body.hole_diameter
        if pcd is None or dia is None:
            raise ValueError("缺少节圆直径或安装孔直径")
        if body.hole_count == 1:
            tree.hole("安装孔", dia, x=pcd / 2)
        else:
            pattern = dict(kind="polar", count=body.hole_count, pcd=pcd, angle=0)
            tree.hole("安装孔组", dia, pattern=pattern)


def _bracket(tree: _Tree, body: SlottedBracket3D) -> None:
    tree.add("圆角底板", "boss", "rect", width=body.width, height=body.height,
             radius=body.corner_radius, depth=body.thickness)
    tree.add("长圆槽", "cut", "slot", width=body.slot_length, height=body.slot_width, through=True)
    if body.hole_diameter is not None:
        # The source validator checks straight margins but not the corner arcs.
        offset = body.corner_radius - body.hole_inset
        if offset > 0 and hypot(offset, offset) + body.hole_diameter / 2 >= body.corner_radius:
            raise ValueError("安装孔接触或穿出底板圆角")
        pattern = dict(kind="grid", nx=2, ny=2, pitch_x=body.width - 2 * body.hole_inset,
                       pitch_y=body.height - 2 * body.hole_inset)
        tree.hole("安装孔组", body.hole_diameter, pattern=pattern)


def _compound(tree: _Tree, body: CompoundSolid3D) -> None:
    if body.base_shape == "box":
        base = tree.add("基板", "boss", "rect", width=body.width, height=body.depth,
                        radius=body.corner_radius, depth=body.base_height)
    else:
        base = tree.add("基盘", "boss", "circle", diameter=body.outer_diameter, depth=body.base_height)
    for i, boss in enumerate(body.bosses, 1):
        if isinstance(boss, CylinderBoss3D):
            tree.add(f"圆凸台{i}", "boss", "circle", diameter=boss.diameter, depth=boss.height,
                     x=boss.x, y=boss.y, support=base)
        else:
            tree.add(f"矩形凸台{i}", "boss", "rect", width=boss.width, height=boss.depth,
                     depth=boss.height, x=boss.x, y=boss.y, support=base)
    for i, boss in enumerate(body.bosses, 1):
        if isinstance(boss, CylinderBoss3D) and boss.bore_diameter:
            tree.hole(f"凸台通孔{i}", boss.bore_diameter, boss.x, boss.y)
    tree.through_holes(body.through_holes)
    for i, cb in enumerate(body.counterbores, 1):
        pilot = tree.hole(f"沉孔底孔{i}", cb.through_diameter, cb.x, cb.y)
        tree.add(f"沉孔台阶{i}", "cut", "circle", diameter=cb.cbore_diameter,
                 through=False, support=base, depth=cb.cbore_depth, counterbore_of=pilot)


def _polygon(tree: _Tree, body: ExtrudePolygon3D) -> None:
    if len(body.inner_loops) >= _MAX_FEATURES:
        raise ValueError("工作树最多支持 64 个特征")
    outer = _loop(body.outer_loop, "外轮廓")
    tree.add("外轮廓拉伸", "boss", "polygon", points=[list(p) for p in outer], depth=body.height)
    holes: list[_Loop] = []
    for i, points in enumerate(body.inner_loops, 1):
        loop = _loop(points, f"内轮廓{i}")
        if not _inside(loop[0], outer) or _touch(loop, outer):
            raise ValueError(f"内轮廓{i}必须完全位于外轮廓内部且不能相切")
        if any(_inside(loop[0], h) or _inside(h[0], loop) or _touch(loop, h) for h in holes):
            raise ValueError(f"内轮廓{i}与其他孔相交、相切或嵌套")
        holes.append(loop)
        tree.add(f"内轮廓切除{i}", "cut", "polygon", points=[list(p) for p in loop], through=True)


def convert_model3d(source: dict) -> dict:
    """Return independent editable sketches and features. Never approximate other solids."""
    spec = _validate_input(source)
    body = spec.body
    tree = _Tree()
    if isinstance(body, Box3D):
        tree.add("基板", "boss", "rect", width=body.width, height=body.depth, depth=body.height)
        tree.through_holes(body.through_holes)
    elif isinstance(body, Cylinder3D):
        tree.add("圆柱", "boss", "circle", diameter=body.outer_diameter, depth=body.height)
        if body.bore_diameter:
            tree.hole("中心通孔", body.bore_diameter)
    elif isinstance(body, Flange3D):
        _flange(tree, body)
    elif isinstance(body, SteppedShaft3D):
        previous = None
        for i, (length, diameter) in enumerate(body.steps, 1):
            support = {"support": previous} if previous else {}
            previous = tree.add(f"轴段{i}", "boss", "circle", diameter=diameter, depth=length, **support)
        if body.bore_diameter:
            tree.hole("轴向通孔", body.bore_diameter)
    elif isinstance(body, SlottedBracket3D):
        _bracket(tree, body)
    elif isinstance(body, CompoundSolid3D):
        _compound(tree, body)
    elif isinstance(body, ExtrudePolygon3D):
        _polygon(tree, body)
    else:
        raise ValueError(f"工作树尚不支持 {body.kind}，请保留原始模型")
    name = re.sub(r"[^A-Za-z0-9\u3400-\u9fff _.-]+", "_", spec.project.name).strip(" ._")
    return {"schema": "cad-skill.sw/1", "units": "mm", "name": name[:36].rstrip(" .") or "零件",
            "features": tree.features}
