"""Recover painted PDF paths, including nested Form XObjects."""
from dataclasses import dataclass, field, replace
from functools import partial
import math

import numpy as np
from pypdf import PageObject, PdfReader
from pypdf.generic import ContentStream, DictionaryObject, NameObject

from .mechanical_trace import matrix, point

_MAX_MASK_EDGES = 65536


@dataclass
class _ClipBudget:
    # Shared by q/Q and all nested forms. PDF operator counts alone do not
    # bound repeated edge intersections or the size of expanded curve masks.
    remaining: int = 256_000_000

    def use(self, count):
        self.remaining -= count
        if self.remaining < 0:
            raise ValueError("PDF clipping work limit exceeded")


@dataclass
class _Graphics:
    transform: np.ndarray
    clip: tuple | None
    masks: tuple = ()
    mask_edges: int = 0
    budget: _ClipBudget = field(default_factory=_ClipBudget)
    dashed: bool = False
    stroke: bool = True
    fill: bool = True
    white_fill: bool = False


def _bounds(points):
    x, y = zip(*points)
    return min(x), min(y), max(x), max(y)


def _intersection(a, b):
    if a is None or b is None:
        return None
    box = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return box if box[0] < box[2] and box[1] < box[3] else None


def _contains(a, b):
    return a[0] <= b[0] and a[1] <= b[1] and a[2] >= b[2] and a[3] >= b[3]


def _corners(transform, box):
    x, y, u, v = map(float, box)
    return [point(transform, i, j) for i, j in ((x, y), (u, y), (u, v), (x, v))]


def _is_rectangle(points):
    return len(points) == 4 and len(set(points)) == 4 and all(
        abs(a[0]-b[0]) < 1e-9 or abs(a[1]-b[1]) < 1e-9
        for a, b in zip(points, points[1:] + points[:1])
    )


def _polygon(path, sheet):
    """Flatten only the clipping contour. Painted curves stay cubic."""
    if len(path) > _MAX_MASK_EDGES:
        raise ValueError("PDF clipping path too complex")
    vertices = [path[0][0]]
    for seg in path:
        if len(seg) == 2:
            vertices.append(seg[-1])
            continue
        # Piecewise linear interpolation error <= max|C''|/(8*n*n).
        # C'' is linear, so its norm is bounded by the two endpoint norms.
        p, q, r, s = np.asarray(seg)
        curvature = 6*max(np.linalg.norm(p-2*q+r), np.linalg.norm(q-2*r+s))
        steps = max(2, math.ceil(math.sqrt(curvature/(8*.005))))
        if len(vertices)+steps > _MAX_MASK_EDGES:
            raise ValueError("PDF clipping path too complex")
        t = (np.arange(1, steps)/steps)[:, None]
        samples = (1-t)**3*p + 3*t*(1-t)**2*q + 3*t**2*(1-t)*r + t**3*s
        vertices.extend(map(tuple, samples))
        vertices.append(seg[-1])
        sheet.warnings.add("Curved clipping paths approximated within 0.005 paper mm")
    if vertices[-1] == vertices[0]:
        vertices.pop()
    return vertices


def _restrict(state, contours, even_odd=False):
    """Intersect one W/W* path or transformed Form BBox with the current clip."""
    polygons = []
    size = state.mask_edges
    for polygon in contours:
        size += len(polygon)
        if size > _MAX_MASK_EDGES:
            raise ValueError("PDF clipping path too complex")
        polygons.append(polygon)
    if not polygons:
        state.clip = None
        return
    bounds = _bounds(p for polygon in polygons for p in polygon)
    state.clip = _intersection(state.clip, bounds)
    if state.clip is None or (len(polygons) == 1 and _is_rectangle(polygons[0])):
        return
    # Each subpath is implicitly closed. Keep edge directions for nonzero
    # winding, and keep successive masks separate: their interiors intersect.
    edges = np.array([(*p, *q) for poly in polygons
                      for p, q in zip(poly, poly[1:]+poly[:1]) if p != q], dtype=float).T
    if not edges.size:
        state.clip = None
        return
    state.mask_edges += edges.shape[1]
    state.budget.use(state.mask_edges)
    state.masks += ((edges, even_odd),)


def _inside(position, edges, even_odd):
    x, y = position
    a, b, c, d = edges
    side = (c-a)*(y-b) - (d-b)*(x-a)
    winding = (np.count_nonzero((b <= y) & (d > y) & (side > 0)) -
               np.count_nonzero((b > y) & (d <= y) & (side < 0)))
    return winding % 2 if even_odd else winding


def _mask_pixels(masks, scale, size, visible):
    """Scan directed edges in thumbnail coordinates, at pixel centres."""
    width, height = size
    if visible is None:
        visible = np.ones((height, width), dtype=bool)
    inverse = np.linalg.inv(scale)
    # Accumulate signed crossings once per scanline, not an image per edge.
    events = np.zeros((height, width+1), dtype=np.int32)
    for edges, even_odd in masks:
        events.fill(0)
        for a, b, c, d in edges.T:
            x, y = point(inverse, a, b)
            u, v = point(inverse, c, d)
            lo = max(0, math.ceil(min(y, v)-.5))
            hi = min(height, math.ceil(max(y, v)-.5))
            if hi <= lo:
                continue
            rows = np.arange(lo, hi)
            cols = np.ceil(x+(rows+.5-y)*(u-x)/(v-y)-.5)
            events[rows, np.clip(cols, 0, width).astype(int)] += 1 if v > y else -1
        np.cumsum(events, axis=1, out=events)
        if even_odd:
            events &= 1
        visible &= events[:, :width] != 0
        if not visible.any():
            break
    return visible


def _line_spans(p, delta, lo, hi, masks):
    """Sweep all crossings once, even if a line intersects hundreds of holes."""
    cuts = [lo, hi]
    sweeps = []
    dx, dy = delta
    axis = int(abs(dy) > abs(dx))
    epsilon = 1e-10*abs(delta[axis])
    for edges, even_odd in masks:
        x, y, u, v = edges
        a = (x-p[0])*dy - (y-p[1])*dx
        b = (u-p[0])*dy - (v-p[1])*dx
        a[abs(a) < epsilon] = 0
        b[abs(b) < epsilon] = 0
        # Check both sides of the centreline so a stroke lying exactly on
        # the boundary remains visible. Each side counts vertices only once.
        jumps = np.column_stack(((a > 0).astype(int)-(b > 0),
                                 (a >= 0).astype(int)-(b >= 0)))
        hits = np.any(jumps, axis=1)
        if not hits.any():
            return
        start, stop = edges[axis, hits], edges[axis+2, hits]
        t = (start-p[axis] + (stop-start)*a[hits]/(a[hits]-b[hits])) / delta[axis]
        order = np.argsort(t)
        t = t[order]
        counts = np.cumsum(jumps[hits][order], axis=0)
        if even_odd:
            counts &= 1
        sweeps.append((t, np.vstack(((False, False), counts != 0))))
        cuts.extend(t[(lo < t) & (t < hi)])
    cuts = np.unique(cuts)
    mid = (cuts[1:]+cuts[:-1])/2
    visible = np.ones((len(mid), 2), dtype=bool)
    for t, inside in sweeps:
        visible &= inside[np.searchsorted(t, mid)]
    ends = np.flatnonzero(np.diff(visible.any(axis=1), prepend=False, append=False))
    for i, j in ends.reshape(-1, 2):
        yield cuts[i], cuts[j]


def _visible_intervals(cuts, pos, box, masks):
    """Coalesce adjacent visible spans, e.g. nested same-winding contours."""
    cuts = sorted(cuts)
    start = None
    for lo, hi in zip(cuts, cuts[1:]):
        if hi-lo < 1e-10:
            continue
        x, y = pos((lo+hi)/2)
        if (box[0] <= x <= box[2] and box[1] <= y <= box[3] and
                all(_inside((x, y), *mask) for mask in masks)):
            if start is None:
                start = lo
        elif start is not None:
            yield start, lo
            start = None
    if start is not None:
        yield start, cuts[-1]


def _clip_segment(seg, state):
    """Trim lines and cubic Beziers without drawing artificial borders at the crop."""
    box, masks = state.clip, state.masks
    bounds = _bounds(seg)
    if not masks and _contains(box, bounds):
        yield seg
        return
    if any(bounds[i] > box[i+2] or bounds[i+2] < box[i] for i in (0, 1)):
        return
    if masks:
        state.budget.use(state.mask_edges)
    if len(seg) == 2:
        p, end = np.asarray(seg)
        delta = end - p
        lo, hi = 0., 1.
        for i in (0, 1):
            if delta[i]:
                a, b = sorted((edge-p[i])/delta[i] for edge in (box[i], box[i+2]))
                lo, hi = max(lo, a), min(hi, b)
        if hi <= lo:
            return
        spans = _line_spans(p, delta, lo, hi, masks) if masks else [(lo, hi)]
        for lo, hi in spans:
            yield tuple(p+lo*delta), tuple(p+hi*delta)
        return

    p, q, r, s = np.asarray(seg)
    a, b, c = s-3*r+3*q-p, 3*(r-2*q+p), 3*(q-p)

    def pos(t):
        return ((a*t+b)*t+c)*t+p

    def tangent(t):
        return (3*a*t+2*b)*t+c

    cuts = {0., 1.}
    for i in (0, 1):
        for edge in (box[i], box[i+2]):
            if bounds[i] < edge < bounds[i+2]:
                for t in np.roots((a[i], b[i], c[i], p[i]-edge)):
                    if abs(t.imag) < 1e-9 and 0 < t.real < 1:
                        cuts.add(float(t.real))

    for edges, _ in masks:
        x, y, u, v = edges
        overlap = ((np.maximum(x, u) >= bounds[0]) & (np.minimum(x, u) <= bounds[2]) &
                   (np.maximum(y, v) >= bounds[1]) & (np.minimum(y, v) <= bounds[3]))
        for x, y, u, v in edges.T[overlap]:
            # Dot the path polynomial with the normal of this mask edge.
            normal = np.array([v-y, x-u])
            offset = (p-(x, y)) @ normal
            slope = c @ normal
            for t in np.roots((a @ normal, b @ normal, slope, offset)):
                if abs(t.imag) < 1e-9 and 0 < t.real < 1:
                    i, j = pos(t.real)
                    if (min(x, u)-1e-9 <= i <= max(x, u)+1e-9 and
                            min(y, v)-1e-9 <= j <= max(y, v)+1e-9):
                        cuts.add(float(t.real))

    state.budget.use((len(cuts)-1)*state.mask_edges)
    for lo, hi in _visible_intervals(cuts, pos, box, masks):
        if lo == 0 and hi == 1:
            yield seg
        else:
            # Endpoint tangents recover the exact subcurve control polygon.
            start, end = pos(lo), pos(hi)
            scale = (hi-lo)/3
            yield (tuple(start), tuple(start+scale*tangent(lo)),
                   tuple(end-scale*tangent(hi)), tuple(end))


def _has_area(path):
    """Reject collinear fill paths without cancelling self-intersecting lobes."""
    x, y = path[0][0]
    dx = dy = 0.
    for seg in path:
        for u, v in seg[1:]:
            if dx == dy == 0:
                dx, dy = u-x, v-y
            elif not math.isclose(dx*(v-y), dy*(u-x), rel_tol=1e-12, abs_tol=1e-12):
                return True
    return False


def _paint(paths, op, state, sheet):
    stroke = state.stroke and op in (b"S", b"s", b"B", b"B*", b"b", b"b*")
    fill = state.fill and op not in (b"s", b"S", b"n")
    if state.clip is None or not (stroke or fill):
        return
    if fill:
        sheet.warnings.add("Fills represented as boundaries; verify hatching and masks")
    layer = "DASHED_SOURCE" if stroke and state.dashed else "VECTOR"
    for n, path in enumerate(paths):
        if not path:
            continue
        # Filling closes every subpath independently. A stroke 's' only
        # closes the current subpath.
        filled = fill and _has_area(path)
        if not stroke and not filled:
            continue
        if filled or (n == len(paths)-1 and op in (b"s", b"b", b"b*")):
            start, end = path[0][0], path[-1][-1]
            if start != end:
                path.append((end, start))
        if state.white_fill and not stroke and not sheet.space and len(paths) == 1:
            corners = [seg[0] for seg in path if len(seg) == 2]
            if len(path) == 4 and _is_rectangle(corners) and _contains(_bounds(corners), state.clip):
                continue  # White paper behind text is not a drawing frame.
        curves = []
        for original in path:
            for seg in _clip_segment(original, state):
                if curves and (len(seg) != 4 or seg[0] != curves[-1][-1] or len(curves) >= 16):
                    sheet.curves(curves, layer)
                    curves = []
                if len(seg) == 4:
                    curves.append(seg)
                else:
                    sheet.line(*seg, layer)
        if curves:
            sheet.curves(curves, layer)


def _image(reader, resources, state, sheet, settings, *, inline=None, name=None):
    if state.clip is None or not state.fill:
        return
    transform = state.transform @ matrix(1, 0, 0, -1, 0, 1)
    bounds = _bounds(_corners(transform, (0, 0, 1, 1)))
    if _intersection(state.clip, bounds) is None or np.linalg.det(transform[:2, :2]) == 0:
        return
    width = int(settings["/Width"] if "/Width" in settings else settings["/W"])
    height = int(settings["/Height"] if "/Height" in settings else settings["/H"])
    if min(width, height) < 1 or sheet.pixels + width*height > 40000000:
        raise ValueError("raster pixel limit exceeded")
    if state.masks:
        state.budget.use(min(width, 2400)*min(height, 2400)*len(state.masks))
    # PageObject.images resolves named images relative to the current Form's
    # resources and eagerly decodes all inline images on a page. Isolate the
    # current inline image so the size check above precedes every decode.
    owner = PageObject(pdf=reader)
    owner[NameObject("/Resources")] = resources
    if inline is not None:
        content = ContentStream(None, reader)
        content.operations = [(inline, b"INLINE IMAGE")]
        owner[NameObject("/Contents")] = content
        name = "~0~"
    image = owner.images[name].image
    if image is None:
        raise ValueError("unable to decode PDF image")
    clip = None if _contains(state.clip, bounds) else state.clip
    mask = partial(_mask_pixels, state.masks) if state.masks else None
    sheet.image(image, transform, clip=clip, mask=mask)


def extract(stream, number, sheet):
    reader = PdfReader(stream)
    if not 1 <= number <= len(reader.pages):
        raise ValueError("invalid PDF page number")
    page = reader.pages[number-1]
    box = _intersection(tuple(map(float, page.cropbox)), tuple(map(float, page.mediabox)))
    k = float(page.user_unit)*25.4/72
    if box is None or not all(map(math.isfinite, (*box, k))) or k <= 0:
        raise ValueError("invalid PDF page dimensions or UserUnit")
    # Apply /Rotate in the initial transform. Rewriting a reader-owned page
    # reserializes every content stream, including binary inline images.
    x, y, u, v = box
    rotation = page.rotation % 360
    if rotation % 90:
        raise ValueError("invalid PDF page rotation")
    base = {
        0: matrix(k, 0, 0, k, -x*k, -y*k),
        90: matrix(0, -k, k, 0, -y*k, u*k),
        180: matrix(-k, 0, 0, -k, u*k, v*k),
        270: matrix(0, k, -k, 0, v*k, -x*k),
    }[rotation]
    viewport = _bounds(_corners(base, box))
    remaining = 1000000

    def walk(content, resources, state, depth=0):
        nonlocal remaining
        if depth > 16:
            raise ValueError("excessive PDF form nesting")
        stack, paths = [], []
        clipping = None
        here = start = None

        def pt(values):
            return point(state.transform, *values)

        def line(end):
            nonlocal here
            if here is not None and here != end:
                paths[-1].append((here, end))
            here = end

        for args, op in content.operations:
            remaining -= 1
            if remaining < 0:
                raise ValueError("PDF operation limit exceeded")
            if op == b"q":
                stack.append(replace(state))
            elif op == b"Q" and stack:
                state = stack.pop()
            elif op == b"cm":
                state.transform = state.transform @ matrix(*args)
            elif op == b"d":
                state.dashed = bool(args[0])
            elif op == b"gs":
                style = resources["/ExtGState"][args[0]]
                if "/CA" in style:
                    state.stroke = float(style["/CA"]) > 0
                if "/ca" in style:
                    state.fill = float(style["/ca"]) > 0
            elif op in (b"g", b"rg", b"k", b"cs", b"sc", b"scn"):
                state.white_fill = (op in (b"g", b"rg") and all(v == 1 for v in args)
                                    or op == b"k" and all(v == 0 for v in args))
            elif op == b"m":
                paths.append([])
                start = here = pt(args)
            elif op == b"l" and here is not None:
                line(pt(args))
            elif op == b"re":
                x, y, w, h = map(float, args)
                paths.append([])
                start = here = pt((x, y))
                for p in ((x+w, y), (x+w, y+h), (x, y+h), (x, y)):
                    line(pt(p))
            elif op in (b"c", b"v", b"y") and here is not None:
                end = pt(args[-2:])
                first = here if op == b"v" else pt(args[:2])
                last = end if op == b"y" else pt(args[-4:-2])
                if not here == first == last == end:
                    paths[-1].append((here, first, last, end))
                here = end
            elif op == b"h" and start is not None:
                line(start)
            elif op in (b"S", b"s", b"B", b"B*", b"b", b"b*", b"n", b"f", b"F", b"f*"):
                _paint(paths, op, state, sheet)
                if clipping and state.clip is not None:
                    polygons = (_polygon(path, sheet) for path in paths if path and _has_area(path))
                    _restrict(state, polygons, even_odd=clipping == b"W*")
                clipping = None
                paths.clear()
                start = here = None
            elif op == b"Do":
                obj = resources["/XObject"][args[0]]
                if obj["/Subtype"] == "/Form":
                    form = replace(state, transform=state.transform @ matrix(*obj.get("/Matrix", [])))
                    if "/BBox" in obj:
                        corners = _corners(form.transform, obj["/BBox"])
                        _restrict(form, [corners])
                    if form.clip is not None:
                        local = obj["/Resources"] if "/Resources" in obj else resources
                        walk(ContentStream(obj, reader), local, form, depth+1)
                elif obj["/Subtype"] == "/Image":
                    _image(reader, resources, state, sheet, obj, name=args[0])
            elif op in (b"W", b"W*"):
                clipping = op
                sheet.warnings.add("Clipping requires visual review")
            elif op == b"INLINE IMAGE":
                _image(reader, resources, state, sheet, args["settings"], inline=args)
            elif op in (b"Tj", b"TJ", b"'", b'"'):
                sheet.warnings.add("Rebuild text and dimensions separately")

    content = page.get_contents()
    if content is not None:
        resources = page["/Resources"] if "/Resources" in page else DictionaryObject()
        walk(content, resources, _Graphics(base, viewport))
