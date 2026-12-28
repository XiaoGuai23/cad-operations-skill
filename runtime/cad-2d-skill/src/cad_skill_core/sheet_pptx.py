"""Read DrawingML and embedded pictures without Office or external links."""
from io import BytesIO
import math

import numpy as np
import posixpath
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from PIL import Image

from .mechanical_trace import matrix, point

REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def xy(el, a="x", b="y"):
    return float(el.get(a)), float(el.get(b))


def transform_for(xf):
    x, y = xy(xf.find("{*}off"))
    w, h = xy(xf.find("{*}ext"), "cx", "cy")
    angle = math.radians(float(xf.get("rot", 0))/60000)
    c, s = math.cos(angle), math.sin(angle)
    sx, sy = [-1 if xf.get(k) in ("1", "true") else 1 for k in ("flipH", "flipV")]
    t = (matrix(e=x+w/2, f=y+h/2) @ matrix(c, s, -s, c)
         @ matrix(sx, 0, 0, sy, -sx*w/2, -sy*h/2))
    return t, w, h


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
                    for r in xml(path) if r.get("TargetMode") != "External"}

        name = "ppt/presentation.xml"
        presentation = xml(name)
        slide_id = presentation.find("{*}sldIdLst")[number-1].get(REL+"id")
        slide = relationships(name)[slide_id]
        links = relationships(slide)
        height = float(presentation.find("{*}sldSz").get("cy"))
        base = matrix(1/36000, 0, 0, -1/36000, 0, height/36000)

        def walk(group, parent, depth=0):
            if depth > 32:
                raise ValueError("excessive group nesting")
            for shape in group:
                kind = shape.tag.split("}")[-1]
                if kind in ("nvGrpSpPr", "grpSpPr", "extLst"):
                    continue
                props = shape.find("{*}grpSpPr" if kind == "grpSp" else "{*}spPr")
                xf = props.find("{*}xfrm") if props is not None else None
                if xf is None:
                    sheet.warnings.add("Unsupported shape or inherited layout")
                    continue
                local, w, h = transform_for(xf)
                t = parent @ local
                if kind == "grpSp":
                    ox, oy = xy(xf.find("{*}chOff"))
                    cw, ch = xy(xf.find("{*}chExt"), "cx", "cy")
                    walk(shape, t @ matrix(w/cw if cw else 1, 0, 0, h/ch if ch else 1)
                         @ matrix(e=-ox, f=-oy), depth+1)
                elif kind == "pic":
                    blip = shape.find(".//{*}blip")
                    path = links.get(blip.get(REL+"embed")) if blip is not None else None
                    if not path or not path.lower().endswith((".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff")):
                        sheet.warnings.add("External or unsupported picture skipped")
                        continue
                    with Image.open(BytesIO(archive.read(path))) as im:
                        crop = shape.find(".//{*}srcRect")
                        if crop is not None:
                            l, top, r, b = [float(crop.get(key, 0))/100000 for key in "ltrb"]
                            if min(l, top, r, b) < 0 or l+r >= 1 or top+b >= 1:
                                sheet.warnings.add("Unsupported crop skipped")
                                continue
                            if im.width*im.height > 40000000:
                                raise ValueError("oversized image")
                            im = im.crop((l*im.width, top*im.height, (1-r)*im.width, (1-b)*im.height))
                        sheet.image(im, t @ matrix(w, 0, 0, h))
                else:
                    if shape.find(".//{*}t") is not None:
                        sheet.warnings.add("Rebuild text and dimensions separately")
                    geometry(props, t, w, h, sheet)
        walk(xml(slide).find("{*}cSld/{*}spTree"), base)


def geometry(props, t, w, h, sheet):
    preset = props.find("{*}prstGeom")
    name = preset.get("prst") if preset is not None else None
    dash = props.find("{*}ln/{*}prstDash")
    layer = "DASHED_SOURCE" if dash is not None and dash.get("val") != "solid" else "VECTOR"
    if name in ("line", "straightConnector1"):
        sheet.line(point(t, 0, 0), point(t, w, h), layer)
    elif name == "rect":
        corners = [point(t, x, y) for x, y in ((0, 0), (w, 0), (w, h), (0, h))]
        for a, b in zip(corners, corners[1:]+corners[:1]):
            sheet.line(a, b, layer)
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
            pw, ph = float(path.get("w", w)), float(path.get("h", h))
            tr = t @ matrix(w/pw if pw else 1, 0, 0, h/ph if ph else 1)
            start = here = None
            for cmd in path:
                op = cmd.tag.split("}")[-1]
                try:
                    pts = [point(tr, *xy(p)) for p in cmd.findall("{*}pt")]
                except ValueError:
                    sheet.warnings.add("Parametric DrawingML requires manual review")
                    here = None
                    continue
                if op == "moveTo":
                    start = here = pts[0]
                elif here is not None and op in ("lnTo", "close"):
                    end = start if op == "close" else pts[0]
                    sheet.line(here, end, layer)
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
