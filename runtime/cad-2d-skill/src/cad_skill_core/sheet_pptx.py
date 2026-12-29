"""Read DrawingML and embedded pictures without Office or external links."""
from io import BytesIO
import math
import posixpath
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import numpy as np
from ezdxf.math import Vec2
from ezdxf.math.clipping import ClippingRect2d
from PIL import Image

from .mechanical_trace import matrix, point

REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
STRICT_REL = "{http://purl.oclc.org/ooxml/officeDocument/relationships}"
_POINTS = {"moveTo": 1, "lnTo": 1, "cubicBezTo": 3, "quadBezTo": 2, "arcTo": 0, "close": 0}


def _relationship(el, key):
    if el is not None:
        return el.get(REL + key) or el.get(STRICT_REL + key)
    return None


def xy(el, a="x", b="y"):
    if el is None or a not in el.attrib or b not in el.attrib:
        raise ValueError("missing DrawingML coordinates")
    pair = float(el.get(a)), float(el.get(b))
    if not all(map(math.isfinite, pair)):
        raise ValueError("invalid DrawingML coordinates")
    return pair


def transform_for(xf):
    x, y = xy(xf.find("{*}off"))
    w, h = xy(xf.find("{*}ext"), "cx", "cy")
    angle = math.radians(float(xf.get("rot", 0))/60000)
    if min(w, h) < 0 or not math.isfinite(angle):
        raise ValueError("invalid DrawingML transform")
    c, s = math.cos(angle), math.sin(angle)
    sx, sy = [-1 if xf.get(k) in ("1", "true") else 1 for k in ("flipH", "flipV")]
    t = (matrix(e=x+w/2, f=y+h/2) @ matrix(c, s, -s, c)
         @ matrix(sx, 0, 0, sy, -sx*w/2, -sy*h/2))
    return t, w, h


def _group_transform(xf):
    # Some slide writers serialize the root's identity as <a:xfrm/>.
    # A partial transform, however, must never be assumed to be identity.
    if len(xf) == 0 and not xf.attrib:
        return matrix()
    local, w, h = transform_for(xf)
    ox, oy = xy(xf.find("{*}chOff"))
    cw, ch = xy(xf.find("{*}chExt"), "cx", "cy")
    if min(cw, ch) < 0 or (not cw and w) or (not ch and h):
        raise ValueError("invalid child coordinates")
    # The root shape tree commonly specifies four all-zero pairs for identity.
    return (local @ matrix(w/cw if cw else 1, 0, 0, h/ch if ch else 1)
            @ matrix(e=-ox, f=-oy))


def _inset(rect, edge):
    value = rect.get(edge, "0").strip() if rect is not None else "0"
    fraction = float(value[:-1])/100 if value.endswith("%") else float(value)/100000
    if not math.isfinite(fraction):
        raise ValueError("invalid picture inset")
    return fraction


def _crop_axis(src, dst, lo, hi, pixels):
    # Map the source window (srcRect) to the destination window (fillRect).
    # Negative insets extend a window. Clip to both the bitmap and picture
    # frame without manufacturing padded pixels or scaling the visible part.
    left, right = _inset(src, lo), 1 - _inset(src, hi)
    low, high = _inset(dst, lo), 1 - _inset(dst, hi)
    if left >= right or low >= high:
        raise ValueError("empty picture rectangle")
    scale = (high - low) / (right - left)
    origin = low - left * scale
    if not math.isfinite(origin) or not math.isfinite(scale) or scale <= 0:
        raise ValueError("invalid picture rectangle")
    start = round(max(0, left, -origin / scale) * pixels)
    end = round(min(1, right, (1 - origin) / scale) * pixels)
    if start >= end:
        raise ValueError("empty picture region")
    return start, end, origin + scale * start / pixels, scale * (end - start) / pixels


def _picture(archive, links, fill, props, transform, sheet, clip):
    path = links.get(_relationship(fill.find("{*}blip"), "embed"))
    if not path or not path.lower().endswith((".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff")):
        sheet.warnings.add("External or unsupported picture skipped")
        return
    preset = props.find("{*}prstGeom")
    if (fill.find("{*}tile") is not None or props.find("{*}custGeom") is not None
            or (preset is not None and preset.get("prst") != "rect")):
        sheet.warnings.add("Tiled or non-rectangular picture skipped; review source")
        return
    src = fill.find("{*}srcRect")
    dst = fill.find("{*}stretch/{*}fillRect")
    try:
        data = archive.read(path)
    except (KeyError, BadZipFile):
        sheet.warnings.add("Missing or damaged picture skipped")
        return
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "BMP", "TIFF")) as im:
            if im.width * im.height > 40000000:
                raise ValueError("oversized image")
            try:
                l, r, x, w = _crop_axis(src, dst, "l", "r", im.width)
                top, b, y, h = _crop_axis(src, dst, "t", "b", im.height)
            except (ValueError, OverflowError):
                sheet.warnings.add("Empty or unsupported picture crop skipped")
                return
            transform = transform @ matrix(w, 0, 0, h, x, y)
            if (l, top, r, b) == (0, 0, im.width, im.height):
                sheet.image(im, transform, clip=clip)
            else:
                with im.crop((l, top, r, b)) as cropped:
                    sheet.image(cropped, transform, clip=clip)
    except (OSError, SyntaxError):
        sheet.warnings.add("Unreadable picture skipped")


def extract(stream, number, sheet):
    with ZipFile(stream) as archive:
        if len(archive.infolist()) > 10000 or sum(e.file_size for e in archive.infolist()) > 256*1024**2:
            raise ValueError("oversized slide archive")

        def xml(name):
            data = archive.read(name)
            if b"<!DOCTYPE" in data.upper():
                raise ValueError("DTD not permitted")
            return ET.fromstring(data)

        def relationships(name):
            folder, filename = posixpath.split(name)
            path = posixpath.join(folder, "_rels", filename+".rels")
            if path not in archive.namelist():
                return {}
            return {r.get("Id"): posixpath.normpath(posixpath.join(folder, r.get("Target"))).lstrip("/")
                    for r in xml(path) if r.get("TargetMode", "Internal") == "Internal"
                    and r.get("Id") and r.get("Target")}

        name = "ppt/presentation.xml"
        presentation = xml(name)
        slides = presentation.findall("{*}sldIdLst/{*}sldId")
        if not 1 <= number <= len(slides):
            raise ValueError(f"invalid slide {number} (deck contains {len(slides)} slides)")
        slide_id = _relationship(slides[number-1], "id")
        slide = relationships(name).get(slide_id)
        if not slide or slide not in archive.namelist():
            raise ValueError(f"missing or external slide {number}")
        links = relationships(slide)
        width, height = xy(presentation.find("{*}sldSz"), "cx", "cy")
        if min(width, height) <= 0:
            raise ValueError("invalid slide size")
        base = matrix(1/36000, 0, 0, -1/36000, 0, height/36000)
        page = (0, 0, width/36000, height/36000)
        frame = ClippingRect2d(Vec2(0, 0), Vec2(page[2:]))

        def walk(group, parent, depth=0):
            if depth > 32:
                raise ValueError("excessive group nesting")
            group_xf = group.find("{*}grpSpPr/{*}xfrm")
            if group_xf is not None:
                try:
                    parent = parent @ _group_transform(group_xf)
                except ValueError:
                    sheet.warnings.add("Invalid group transform skipped; review source")
                    return
            for shape in group:
                kind = shape.tag.split("}")[-1]
                if kind in ("nvGrpSpPr", "grpSpPr", "extLst"):
                    continue
                info = shape.find("{*}*/{*}cNvPr")
                if info is not None and info.get("hidden") in ("1", "true"):
                    sheet.warnings.add("Hidden content omitted")
                    continue
                if kind == "grpSp":
                    walk(shape, parent, depth+1)
                    continue
                props = shape.find("{*}spPr")
                xf = props.find("{*}xfrm") if props is not None else None
                if xf is None or kind not in ("sp", "cxnSp", "pic"):
                    sheet.warnings.add("Unsupported shape or inherited layout")
                    continue
                try:
                    local, w, h = transform_for(xf)
                except ValueError:
                    sheet.warnings.add("Invalid shape transform skipped; review source")
                    continue
                t = parent @ local
                # Shape bounds in paper millimetres after all ancestor transforms.
                axes = t[:2, :2] * (w, h)
                low = t[:2, 2] + np.minimum(axes, 0).sum(axis=1)
                high = t[:2, 2] + np.maximum(axes, 0).sum(axis=1)
                if max(low - page[2:]) > 1e-8 or min(high) < -1e-8:
                    sheet.warnings.add("Off-slide content omitted")
                    continue
                clipped = min(low) < -1e-8 or max(high - page[2:]) > 1e-8
                if clipped:
                    sheet.warnings.add("Shape crosses slide edge; check curves and cropped content")
                if shape.find(".//{*}t") is not None:
                    sheet.warnings.add("Rebuild text and dimensions separately")
                # A picture may also be used as the fill of an ordinary shape.
                fill = (shape if kind == "pic" else props).find("{*}blipFill")
                no_line = props.find("{*}ln/{*}noFill") is not None
                no_border = props.find("{*}ln") is None and shape.find("{*}style/{*}lnRef") is None
                if fill is not None:
                    if w <= 0 or h <= 0:
                        sheet.warnings.add("Empty picture frame skipped")
                        continue
                    _picture(archive, links, fill, props, t @ matrix(w, 0, 0, h), sheet,
                             page if clipped else None)
                    if no_line or no_border:
                        continue
                elif kind == "pic":
                    sheet.warnings.add("Missing picture fill skipped")
                    continue
                nv = shape.find("{*}nvSpPr/{*}cNvSpPr")
                text_box = nv is not None and nv.get("txBox") in ("1", "true")
                if no_line and kind == "cxnSp":
                    continue
                if props.find("{*}noFill") is not None and (no_line or (text_box and no_border)):
                    continue
                geometry(props, t, w, h, sheet, frame if clipped else None)

        tree = xml(slide).find("{*}cSld/{*}spTree")
        if tree is None:
            raise ValueError(f"missing shape tree on slide {number}")
        walk(tree, base)


def geometry(props, t, w, h, sheet, frame=None):
    preset = props.find("{*}prstGeom")
    name = preset.get("prst") if preset is not None else None
    dash = props.find("{*}ln/{*}prstDash")
    layer = "DASHED_SOURCE" if dash is not None and dash.get("val") != "solid" else "VECTOR"

    def line(a, b):
        if frame is None:
            sheet.line(a, b, layer)
        else:
            for start, end in frame.clip_line(Vec2(a), Vec2(b)):
                sheet.line(start, end, layer)

    if name in ("line", "straightConnector1"):
        line(point(t, 0, 0), point(t, w, h))
    elif name == "rect":
        corners = [point(t, x, y) for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
        for a, b in zip(corners, corners[1:]+corners[:1]):
            line(a, b)
    elif name == "ellipse":
        center = point(t, w/2, h/2)
        # SVD handles rotated ellipses within non-uniformly scaled groups.
        axes, radii, _ = np.linalg.svd(t[:2, :2] @ np.diag([w/2, h/2]))
        if radii[1] <= 0:
            sheet.warnings.add("Degenerate ellipse skipped")
        elif math.isclose(*radii):
            sheet.space.add_circle(center, radii[0], dxfattribs=sheet.add(layer))
        else:
            sheet.space.add_ellipse(center, axes[:, 0]*radii[0], radii[1]/radii[0],
                                    dxfattribs=sheet.add(layer))
    else:
        paths = props.findall("{*}custGeom/{*}pathLst/{*}path")
        if not paths:
            sheet.warnings.add(f"Unsupported preset: {name}")
        for path in paths:
            try:
                pw, ph = float(path.get("w", w)), float(path.get("h", h))
                if not all(math.isfinite(n) and n >= 0 for n in (pw, ph)):
                    raise ValueError("invalid path bounds")
            except ValueError:
                sheet.warnings.add("Invalid DrawingML path bounds skipped")
                continue
            tr = t @ matrix(w/pw if pw else 1, 0, 0, h/ph if ph else 1)
            start = here = None
            for cmd in path:
                op = cmd.tag.split("}")[-1]
                try:
                    pts = [point(tr, *xy(p)) for p in cmd.findall("{*}pt")]
                    if op in _POINTS and len(pts) != _POINTS[op]:
                        raise ValueError("invalid point count")
                except ValueError:
                    sheet.warnings.add("Invalid or parametric DrawingML requires manual review")
                    here = None
                    continue
                if op == "moveTo":
                    start = here = pts[0]
                elif here is not None and op in ("lnTo", "close"):
                    end = start if op == "close" else pts[0]
                    line(here, end)
                    here = end
                elif here is not None and op == "cubicBezTo":
                    sheet.curves([(here, *pts)], layer)
                    here = pts[-1]
                elif here is not None and op == "arcTo":
                    try:
                        rx, ry = xy(cmd, "wR", "hR")
                        angle, sweep = xy(cmd, "stAng", "swAng")
                    except ValueError:
                        sheet.warnings.add("Parametric arc requires manual review")
                        here = None
                        continue
                    def offset(deg):
                        a = math.radians(deg/60000)
                        u = math.atan2(rx*math.sin(a), ry*math.cos(a))
                        return tr[:2, :2] @ [rx*math.cos(u), ry*math.sin(u)]
                    center = np.asarray(here)-offset(angle)
                    samples = [center+offset(angle+i*sweep/90) for i in range(91)]
                    from .mechanical_trace import fit_arc
                    fit = fit_arc(samples, .001)
                    if fit:
                        sheet.arc(fit, layer)
                    else:
                        sheet.warnings.add("Elliptical or short arc approximated with chords")
                        sheet.space.add_lwpolyline(samples, dxfattribs=sheet.add(layer))
                    here = tuple(samples[-1])
                elif here is not None and op == "quadBezTo":
                    sheet.space.add_open_spline([(x, y, 0) for x, y in [here, *pts]],
                                               degree=2, dxfattribs=sheet.add(layer))
                    here = pts[-1]
                else:
                    sheet.warnings.add(f"Unsupported path command: {op}")
                    here = None
