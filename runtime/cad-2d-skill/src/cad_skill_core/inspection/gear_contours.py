"""Read-only visible-edge checks for cylindrical gear axial sections.

Infer the required projections from material boundaries, shafts and tooth bands.
Check their coverage independently on plotted linework. Neither a closed hatch
nor a dimension witness line can prove that a visible edge has been drawn.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
from itertools import pairwise
from math import isfinite
from typing import Any, NamedTuple

from ezdxf.lldxf.const import DXFError

from cad_skill_core.fonts.dxf_text import decode_dxf_text


_EPS = 1e-5  # drawing units, only to absorb round-trip coordinate noise
_Point = tuple[float, float]
_Span = tuple[float, float]
_EXCLUDE = ("DIM", "TEXT", "FRAME", "BORDER", "TITLE", "HIDDEN", "THIN", "HATCH",
            "LEADER", "CONSTR", "标注", "尺寸", "文字", "图框", "虚线", "细实", "剖面", "填充", "辅助")
_CENTRE = ("CENTER", "CENTRE", "中心线", "轴线", "节线", "点画线", "分度圆")
_POLYLINES = ("LWPOLYLINE", "POLYLINE")
_CENTRE_STYLES = ("CENTER", "CENTRE", "DASHDOT", "ACAD_ISO04W", "ACAD_ISO10W")


def _has_profiles(model):
    """Do not index lines in surveys and schematics without section geometry."""
    count = 0
    for e in model:
        if e.DXFTYPE == "INSERT":
            return True  # a single block may contain several views
        if e.DXFTYPE == "HATCH":
            count += len(e.paths)
        elif e.DXFTYPE in _POLYLINES and e.is_closed:
            count += 1
        if count >= 2:
            return True
    return False


def _has_centre_style(doc, model):
    # A template often defines center layers without actually using them.
    # Explicit linetype overrides can still indicate an axis on layer 0.
    names = set()
    for layer in doc.layers:
        name = decode_dxf_text(layer.dxf.name).upper()
        if any(word in name for word in _CENTRE) or layer.dxf.linetype.upper().startswith(_CENTRE_STYLES):
            names.add(layer.dxf.name.casefold())
    count = 0
    for e in model:
        kind = e.DXFTYPE
        if kind == "INSERT":
            return True
        if kind not in ("LINE", "POLYLINE", "LWPOLYLINE"):
            continue
        # An omitted linetype has no explicit override. Avoid the DXF
        # schema lookup on every stroke, even when no centre layer exists.
        attrs = e.dxf.__dict__
        explicit = attrs.get("linetype", "")
        if ((names and attrs.get("layer", "0").casefold() in names)
                or (explicit != "" and explicit.upper().startswith(_CENTRE_STYLES))):
            count += 1
            if kind != "LINE" or count >= 2:  # at least one axis and one pitch line
                return True
    return False


def _point(point) -> _Point:
    x, y = round(float(point[0]), 6), round(float(point[1]), 6)
    if not (isfinite(x) and isfinite(y)):
        raise ValueError("non-finite section boundary")
    return x, y


def _merge(spans):
    merged = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1] + _EPS:
            merged[-1] = merged[-1][0], max(merged[-1][1], hi)
        else:
            merged.append((lo, hi))
    return merged


class _Rows:
    """Index fixed-coordinate straight edges, including split and reversed ones."""

    def __init__(self, raw):
        self.rows = {k: _merge(v) for k, v in raw.items()}
        self.keys = sorted(self.rows)

    def spans(self, at: float) -> list[_Span]:
        keys = self.keys[bisect_left(self.keys, at-_EPS):bisect_right(self.keys, at+_EPS)]
        if len(keys) == 1:
            return self.rows[keys[0]]
        return _merge(s for k in keys for s in self.rows[k])

    def gaps(self, at: float, bounds: _Span) -> list[_Span]:
        cursor, end = bounds
        gaps = []
        spans = self.spans(at)
        for i in range(max(0, bisect_left(spans, (cursor,))-1), len(spans)):
            lo, hi = spans[i]
            if lo >= end or cursor >= end:
                break
            if lo > cursor + _EPS:
                gaps.append((cursor, lo))
            cursor = max(cursor, hi)
        if cursor < end - _EPS:
            gaps.append((cursor, end))
        return gaps

    def visible(self, at: float, width: _Span):
        for a, b in self.spans(at):
            first, last = max(a, width[0]), min(b, width[1])
            if first + _EPS < last:
                yield first, last

    def joins_mouths(self, axis: float, seat: float, hub: _Span) -> bool:
        """The rear keyway edge must end at both mouths, on the slotted side."""
        low, high = sorted((axis, seat))
        for i in range(bisect_left(self.keys, low-_EPS), bisect_right(self.keys, high+_EPS)):
            at = self.keys[i]
            if abs(at-axis) <= _EPS:
                continue
            if any(abs(a-hub[0]) <= _EPS and abs(b-hub[1]) <= _EPS for a, b in self.spans(at)):
                return True
        return False

    def end_from(self, at: float, start: float, sign: int):
        """Far end of an unbroken perpendicular return starting at a tooth root."""
        for a, b in self.spans(at):
            if a-_EPS <= start <= b+_EPS:
                end = b if sign > 0 else a
                if abs(end-start) > _EPS:
                    return end
        return None

    def outside(self, at: float, sign: int, limit: float, width: _Span) -> float | None:
        """Nearest parallel line covering the face width beyond this radius."""
        i = bisect_right(self.keys, at+_EPS) if sign > 0 else bisect_left(self.keys, at-_EPS)-1
        while 0 <= i < len(self.keys):
            pos = self.keys[i]
            if abs(pos-at) > limit:
                break
            if not self.gaps(pos, width):
                return pos
            i += sign
        return None


class _Band(NamedTuple):
    """One constant axial width between two radial positions."""
    ends: _Span
    low: float
    high: float


def _bands(points: tuple[_Point, ...]) -> tuple[_Band, ...]:
    levels = set()
    segments = []
    for (x0, y0), (x1, y1) in pairwise((*points, points[0])):
        if y0 == y1:
            continue
        if x0 != x1:
            return ()
        levels.update((y0, y1))
        segments.append((x0, min(y0, y1), max(y0, y1)))
    bands = []
    for low, high in pairwise(sorted(levels)):
        ends = sorted(x for x, lo, hi in segments if lo <= low and hi >= high)
        if len(ends) != 2 or ends[1] - ends[0] <= _EPS:
            return ()
        span = (ends[0], ends[1])
        if bands and bands[-1].ends == span:
            bands[-1] = _Band(span, bands[-1].low, high)
        else:
            bands.append(_Band(span, low, high))
    return tuple(bands)


def _inside(small, large):
    return large[0] < small[0] and small[1] < large[1]


def _profiles(polygons, vertical):
    """Join facing T sections across a web hole, or keep a single uncut web."""
    halves = set()
    tees = defaultdict(set)
    for polygon in polygons:
        points = tuple((y, x) for x, y in polygon) if vertical else polygon
        parts = _bands(points)
        if len(parts) == 1:
            halves.add(parts)
        elif len(parts) == 2:
            if _inside(parts[1].ends, parts[0].ends):
                tees[parts[1].ends].add(parts)
            elif _inside(parts[0].ends, parts[1].ends):
                tees[parts[0].ends].add(parts)
        elif len(parts) == 3 and all(_inside(parts[1].ends, cap.ends) for cap in (parts[0], parts[2])):
            halves.add(parts)
    for web, items in tees.items():
        for a, b in pairwise(sorted(items, key=lambda item: (item[0].low, item))):
            if a[-1].ends == web == b[0].ends and a[-1].high < b[0].low:
                halves.add(a+b)
    groups = defaultdict(list)
    for half in sorted(halves):
        caps = tuple(sorted((half[0].ends, half[-1].ends)))
        groups[caps, half[1].ends if len(half) > 1 else ()].append(half)
    for items in groups.values():
        # Axial extents correspond, but a rotated or odd hole pattern can cut
        # the web on one side only.
        for lo, hi in pairwise(sorted(items, key=lambda item: item[0].low)):
            if lo[-1].high < hi[0].low and lo[0].ends == hi[-1].ends and lo[-1].ends == hi[0].ends:
                yield lo, hi


class _Wheel(NamedTuple):
    lo: tuple[_Band, ...]
    hi: tuple[_Band, ...]
    pitches: _Span
    tips: _Span
    shaft: _Span
    fitted: bool | None
    from_hatch: bool


def _find_wheel(lo, hi, edges, radial, centres, from_hatch):
    width = lo[0].ends
    roots = lo[0].low, hi[-1].high
    axis = sum(roots)/2
    # Without the common axis, the bore walls of two adjacent equal gears
    # can imitate a pair of root lines centered in the empty space between.
    if not lo[-1].high < axis < hi[0].low or centres.gaps(axis, width):
        return None
    if len(lo) > 1:
        if (abs(lo[0].high+hi[-1].low-2*axis) > _EPS
                or abs(lo[-1].low+hi[0].high-2*axis) > _EPS):
            return None
    limit = (roots[1] - roots[0])*0.35
    pairs = []
    pitches = []
    for root, sign in zip(roots, (-1, 1)):
        tip = edges.outside(root, sign, limit, width)
        pitch = centres.outside(root, sign, limit, width)
        if pitch is None:
            continue
        pitches.append(abs(pitch-axis))
        # A plain disc has no web signature. In a conventional spur section
        # dedendum and addendum are 1.25 m and 1 m. A centred bolt hole or a
        # frame gap, which both have equal half-widths, is not a tooth band.
        low, high = (0.52, 0.62) if len(lo) == 1 else (0.2, 0.85)
        if tip is None or not low < (pitch-root)/(tip-root) < high:
            # A missing axial tip can still be located at the common end
            # of two independently present perpendicular returns.
            a, b = (radial.end_from(end, root, sign) for end in width)
            if a is not None and b is not None and abs(a-b) <= _EPS and abs(a-root) <= limit:
                tip = a
        if tip is not None and low < (pitch-root)/(tip-root) < high:
            pairs.append((abs(tip-axis), abs(pitch-axis)))
    if not pairs or (len(lo) == 1 and len(pitches) < 2):
        return None
    tip_r, pitch_r = pairs[0]
    if any(abs(a-tip_r) > _EPS for a, _ in pairs) or any(abs(p-pitch_r) > _EPS for p in pitches):
        return None
    radius = min(axis - lo[-1].high, hi[0].low - axis)
    shaft = _point((axis - radius, axis + radius))
    hub = lo[-1].ends
    extensions = []
    for y in shaft:
        spans = edges.spans(y)
        extensions.extend([any(a < hub[0]-_EPS and b >= hub[0]-_EPS for a, b in spans),
                           any(a <= hub[1]+_EPS and b > hub[1]+_EPS for a, b in spans)])
    fitted = True if all(extensions) else None if any(extensions) else False
    # The intact side establishes the mirrored radius. Never derive a
    # missing tip from a guessed module, nominal tooth count or screenshot.
    return _Wheel(lo, hi, _point((axis-pitch_r, axis+pitch_r)),
                  _point((axis-tip_r, axis+tip_r)), shaft, fitted, from_hatch)


def _wheels(scene, axis, axial, radial, centres):
    """Recognize each half once, then index visible faces at opposite pitches."""
    used = set()
    wheels = []
    masks = [defaultdict(list), defaultdict(list)]
    foreground = [defaultdict(list), defaultdict(list)]
    for polygons in (scene.hatches, scene.contours):
        for lo, hi in _profiles(polygons, axis):
            if lo in used or hi in used:
                continue
            wheel = _find_wheel(lo, hi, axial, radial, centres, polygons is scene.hatches)
            if wheel is None:
                continue
            used.update((lo, hi))
            wheels.append(wheel)
            if not wheel.fitted:
                continue
            # Two mating wheels share a pitch line. Only the actual visible
            # portion of the opposite tip can mask this one's projection.
            for i, (pitch, tip) in enumerate(zip(wheel.pitches, wheel.tips)):
                for start, end in axial.visible(tip, lo[0].ends):
                    masks[1-i][pitch].append((start, end))
                    foreground[1-i][pitch].append((start, end, tip))
    rows = [_Rows(mask) for mask in masks]
    for wheel in wheels:
        portions = [r.gaps(p, wheel.lo[0].ends) for r, p in zip(rows, wheel.pitches)]
        yield wheel, portions, [m.get(p, ()) for m, p in zip(foreground, wheel.pitches)]


class _Scene:
    """Do not explode dimensions, leaders or hatch paths into visible evidence."""

    def __init__(self, doc):
        self.doc = doc
        self.edges = [defaultdict(list), defaultdict(list)]
        self.centres = [defaultdict(list), defaultdict(list)]
        self.hatches = set()
        self.contours = set()
        self.shaped = set()
        self.layers = {}
        self.limited = False
        self.budget = 500_000

    def _layer(self, name):
        if name not in self.layers:
            layer = self.doc.layers.get(name) if name in self.doc.layers else None
            visible = (layer is not None and name.casefold() != "defpoints" and layer.is_on()
                       and not layer.is_frozen() and layer.dxf.plot and layer.transparency < 1)
            key = decode_dxf_text(name).rsplit("|", 1)[-1].upper()
            self.layers[name] = visible, key, layer.dxf.linetype.upper() if layer else ""
        return self.layers[name]

    def _hatch(self, e):
        ocs = e.ocs()
        for path in e.paths:
            if hasattr(path, "vertices"):
                if not 4 <= len(path.vertices) <= 128 or not path.is_closed or any(v[2] for v in path.vertices):
                    continue
                vertices = path.vertices
            elif (4 <= len(path.edges) <= 128 and all(edge.type.name == "LINE" for edge in path.edges)
                  and all(_point(e1.end) == _point(e2.start)
                          for e1, e2 in pairwise((*path.edges, path.edges[0])))):
                vertices = [edge.start for edge in path.edges]
            else:
                continue
            self.budget -= len(vertices)
            if self.budget < 0:
                self.limited = True
                return
            self.hatches.add(tuple(_point(ocs.to_wcs((p[0], p[1], 0))) for p in vertices))

    def _lines(self, e, kind, centre):
        target = self.centres if centre else self.edges
        if kind == "LINE":
            pts = (_point(e.dxf.start), _point(e.dxf.end))
            curved = ()
        elif kind == "ARC":
            if not centre:
                self.shaped.update((_point(e.start_point), _point(e.end_point)))
            return
        else:
            if kind == "POLYLINE" and not e.is_2d_polyline:
                return
            self.budget -= len(e) if kind == "LWPOLYLINE" else len(e.vertices)
            if self.budget < 0:
                self.limited = True
                return
            if kind == "LWPOLYLINE":
                pts = tuple(map(_point, e.vertices_in_wcs()))
                curved = {i for i, p in enumerate(e) if p[4]}
            else:
                pts = tuple(map(_point, e.points_in_wcs()))
                curved = {i for i, v in enumerate(e.vertices) if v.dxf.bulge}
            if e.is_closed and pts:
                if not centre and not curved and 4 <= len(pts) <= 128:
                    self.contours.add(pts)
                pts += pts[:1]
        for index, (p, q) in enumerate(pairwise(pts)):
            x, y = p
            u, v = q
            if index in curved or (x != u and y != v):
                if not centre:
                    self.shaped.update((p, q))
            elif x != u:
                target[0][y].append((min(x, u), max(x, u)))
            elif y != v:
                target[1][x].append((min(y, v), max(y, v)))

    def read(self, space, parent="0", inherited="CONTINUOUS", chain=()):
        for e in space:
            self.budget -= 1
            if self.budget < 0:
                self.limited = True
                break
            kind = e.dxftype()
            if kind not in {"HATCH", "LINE", "LWPOLYLINE", "POLYLINE", "INSERT", "ARC"}:
                continue
            name = parent if e.dxf.layer == "0" else e.dxf.layer
            visible, key, bylayer = self._layer(name)
            if not visible or e.dxf.invisible or e.transparency >= 1:
                continue
            lt = e.dxf.linetype.upper()
            lt = bylayer if lt == "BYLAYER" else inherited if lt == "BYBLOCK" else lt
            if kind == "INSERT":
                block = e.dxf.name.casefold()
                if block in chain or len(chain) >= 12 or e.mcount > 2048 or e.mcount > self.budget:
                    self.limited = True
                    continue
                if e.has_extension_dict and "ACAD_FILTER" in e.get_extension_dict():
                    self.limited = True  # virtual_entities() does not apply XCLIP
                    continue
                for insert in (e.multi_insert() if e.mcount > 1 else (e,)):
                    self.budget -= 1
                    if self.budget < 0:
                        self.limited = True
                        return
                    self.read(insert.virtual_entities(), name, lt, (*chain, block))
            elif kind == "HATCH":
                self._hatch(e)
            elif not any(word in key for word in _EXCLUDE):
                centre = any(word in key for word in _CENTRE) or lt.startswith(_CENTRE_STYLES)
                if centre or lt in ("CONTINUOUS", "SOLID"):
                    self._lines(e, kind, centre)


def _material_edges(bands):
    """Yield only exterior edges, cancelling the interfaces between adjacent bands."""
    for i, band in enumerate(bands):
        for a in band.ends:
            yield False, a, band.low, band.high
        left, right = band.ends
        for pos, j in ((band.low, i-1), (band.high, i+1)):
            if j < 0 or j >= len(bands) or pos not in (bands[j].low, bands[j].high):
                yield True, pos, left, right
            elif _inside(bands[j].ends, band.ends):
                yield True, pos, left, bands[j].ends[0]
                yield True, pos, bands[j].ends[1], right


def _check_section(wheel, exposure, foreground, vertical, axial, radial, shaped, index):
    lo, hi = wheel.lo, wheel.hi
    face, hub = lo[0].ends, lo[-1].ends
    bore = lo[-1].high, hi[0].low
    axis = (lo[0].low+hi[-1].high)/2
    shaft = wheel.shaft

    def xy(a, r):
        return [r, a] if vertical else [a, r]

    assembly = wheel.fitted is True
    view = "assembly" if assembly else "part"
    issues = []
    checked = 0

    def add(code, text, first, last, pending=False):
        issues.append({"code": code, "message_zh": text, "severity": "pending" if pending else "error",
                       "section_index": index, "view": view, "start": first, "end": last})

    def require(at, start, end, name, label, *, along=False):
        nonlocal checked
        if end-start <= _EPS:
            return
        checked += 1
        rows = axial if along else radial
        for t0, t1 in rows.gaps(at, (start, end)):
            p, q = (xy(t0, at), xy(t1, at)) if along else (xy(at, t0), xy(at, t1))
            if tuple(p) in shaped or tuple(q) in shaped:
                add("GEAR_SECTION_UNVERIFIED", f"{label}附近有倒角或曲线，请按实际投影复核。", p, q, True)
            else:
                add(f"GEAR_{name}_CONTOUR_MISSING", f"齿轮剖视图缺少{label}可见轮廓。", p, q)

    uncertain = wheel.fitted is None
    if uncertain:
        add("GEAR_SECTION_UNVERIFIED", "轴身延伸证据不完整，请复核轴肩和相邻件遮挡。",
            xy(hub[0], bore[0]), xy(hub[0], bore[1]), True)
    if not uncertain:
        # At a keyway the hatch ends at the bottom of the slot. A shaft
        # has a known radius, but a loose part shows the far intersection
        # with the bore, whose exact position depends on the slot width.
        for wall, seat in zip(bore, shaft):
            if abs(wall - seat) <= _EPS:
                continue
            if assembly:
                require(seat, *hub, "SHAFT", "键槽侧轴身的", along=True)
            else:
                checked += 1
                if not axial.joins_mouths(axis, seat, hub):
                    add("GEAR_SECTION_UNVERIFIED", "轴孔两侧不对称，未找到连接两端孔口的键槽后缘，请对照端视图复核。",
                        xy(hub[0], axis), xy(hub[1], seat), True)
    for i, a in enumerate(hub):
        if not uncertain:
            if assembly:
                require(a, bore[0], shaft[0], "BORE", "键槽孔口")
                require(a, shaft[1], bore[1], "BORE", "键槽孔口")
            else:
                require(a, *bore, "BORE", "轴孔孔口")
        lip = face[i]
        overhang = lip < a-_EPS if i == 0 else lip > a+_EPS
        if len(lo) > 1 and (not overhang or not uncertain):
            left = (shaft[0] if assembly else axis) if overhang else lo[-1].low
            right = (shaft[1] if assembly else axis) if overhang else hi[0].high
            require(lip, lo[0].high, left, "RIM", "轮缘端部")
            require(lip, right, hi[-1].low, "RIM", "轮缘端部")
        if assembly:
            for stop in sorted({a, lip} if overhang else {a}):
                checked += 1
                if not radial.gaps(stop, shaft):
                    add("GEAR_SHAFT_CROSSING", "总装剖视的齿轮端线贯穿轴身，应在可见边界处结束。",
                        xy(stop, shaft[0]), xy(stop, shaft[1]))
    for i, body in enumerate((lo, hi)):
        if len(body) == 4:
            for a in body[1].ends:
                require(a, body[1].high, body[2].low, "WEB_HOLE", "腹板孔口")
        root = lo[0].low if i == 0 else hi[-1].high
        tip = wheel.tips[i]
        inside, outside = sorted((root, tip))
        visible = exposure[i] if assembly else [face]
        if assembly and visible != [face]:
            # The mating wheel already has a visible tooth tip along the
            # masked span. An extra solid line here does not make that span
            # exposed. Flag the shared interval without guessing which of
            # the two wheels was intended to be in front.
            exposed = _Rows({tip: visible})
            for segment in axial.visible(tip, face):
                for first, last in exposed.gaps(tip, segment):
                    add("GEAR_SECTION_UNVERIFIED", "啮合处两轮齿顶实线同时可见，请核对前后遮挡。",
                        xy(first, tip), xy(last, tip), True)
        if assembly and visible == [face] and axial.gaps(tip, face):
            # An unrecognized pinion or adjacent component can obscure the
            # whole band. With insufficient evidence never close across it.
            sign = -1 if i == 0 else 1
            obstruction = axial.outside(root, sign, abs(tip-root)-_EPS, face)
            no_returns = all(radial.end_from(a, root, sign) is None for a in face)
            if obstruction is not None or (no_returns and not list(axial.visible(tip, face))):
                add("GEAR_SECTION_UNVERIFIED", "总装齿顶可能被相邻件遮挡，请核对啮合范围。",
                    xy(face[0], tip), xy(face[1], tip), True)
                visible = []
        for start, end in visible:
            require(tip, start, end, "TIP", "齿顶线的", along=True)
            if abs(start-face[0]) <= _EPS:
                require(face[0], inside, outside, "TOOTH_END", "齿根至齿顶的端部")
            if abs(end-face[1]) <= _EPS:
                require(face[1], inside, outside, "TOOTH_END", "齿根至齿顶的端部")
        if assembly and foreground[i]:
            # A tooth in front can hide part of an end return but the
            # clearance from the rear root to that tooth is still visible.
            for j, at in enumerate(face):
                if any(abs(segment[j]-at) <= _EPS for segment in visible):
                    continue
                stops = {stop for l, h, stop in foreground[i]
                         if l-_EPS <= at <= h+_EPS and inside+_EPS < stop < outside-_EPS}
                if len(stops) == 1:
                    low, high = sorted((root, stops.pop()))
                    require(at, low, high, "TOOTH_END", "啮合处未被遮挡的端部")
        if wheel.from_hatch:
            for along, pos, start, end in _material_edges(body):
                portions = visible if along and pos == root else [(start, end)]
                for a, b in portions:
                    require(pos, a, b, "MATERIAL", "剖切材料边界的", along=along)
    info = {"section_index": index, "view": view, "axis": "vertical" if vertical else "horizontal",
            "origin": list(_point(xy(sum(face)/2, axis))), "checked_edges": checked}
    return info, issues


def audit_gear_contours(doc, *, required: bool = False, expected_count: int | None = None) -> dict[str, Any]:
    """Find horizontal and vertical axial sections in model space without editing.

    Set required for a known gear drawing, or supply the minimum number of
    sectioned wheels on a sheet. Recognition needs a common axis, pitch and
    tip evidence and rectilinear HATCH boundaries or closed contours. When a
    requested view cannot be established, return pending_confirmation.
    """
    if expected_count is not None and (type(expected_count) is not int or expected_count < 0):
        raise ValueError("expected_count must be a nonnegative integer")
    scene = _Scene(doc)
    sections = []
    issues = []
    try:
        model = doc.modelspace()
        # Short-circuit line-only surveys before materializing any segment
        # coordinates or indices. Still report missing evidence if required.
        if _has_profiles(model) and _has_centre_style(doc, model):
            scene.read(model)
        if any(scene.centres) and (scene.hatches or scene.contours):
            edges = [_Rows(rows) for rows in scene.edges]
            for axis in (0, 1):
                centres = _Rows(scene.centres[axis])
                if not centres.keys:
                    continue
                axial, radial = edges[axis], edges[1-axis]
                for wheel, exposure, foreground in _wheels(scene, axis, axial, radial, centres):
                    info, found = _check_section(wheel, exposure, foreground, axis, axial, radial,
                                                 scene.shaped, len(sections)+1)
                    sections.append(info)
                    issues.extend(found)
    except (ValueError, ArithmeticError, DXFError, IndexError):
        scene.limited = True
    minimum = max(int(required), expected_count or 0)
    if len(sections) < minimum or (scene.limited and sections):
        issues.append({"code": "GEAR_SECTION_UNVERIFIED", "severity": "pending", "section_index": None,
                       "message_zh": "不能完整识别齿轮轴向剖视，请核对剖切位置、可见轮廓和遮挡。",
                       "view": None, "start": [], "end": []})
    status = ("failed" if any(i["severity"] == "error" for i in issues)
              else "pending_confirmation" if issues else "passed" if sections else "not_applicable")
    return {"status": status, "detected": len(sections), "sections": sections, "issues": issues}
