"""Recover editable sheet geometry. All output is draft, in paper millimetres."""
import argparse
from collections import Counter
import hashlib
import io
import json
import math
from pathlib import Path

import ezdxf
import numpy as np
from PIL import Image


def matrix(a=1, b=0, c=0, d=1, e=0, f=0):
    return np.array([[a, c, e], [b, d, f], [0, 0, 1]], dtype=float)


def point(transform, x, y):
    return tuple((transform @ [float(x), float(y), 1])[:2])


def fit_arc(points, tolerance):
    """Reject near-lines, short arcs and paths doubling back."""
    p = np.asarray(points, dtype=float)
    origin = p.mean(axis=0)
    q = p - origin
    x, y, v = np.linalg.lstsq(np.column_stack((2*q, np.ones(len(q)))),
                              (q*q).sum(axis=1), rcond=None)[0]
    center = origin + (x, y)
    radius = math.sqrt(max(0, v+x*x+y*y))
    delta = p - center
    if radius <= 4*tolerance or np.max(abs(np.linalg.norm(delta, axis=1)-radius)) > tolerance:
        return None
    angles = np.unwrap(np.arctan2(delta[:, 1], delta[:, 0]))
    sweep = angles[-1]-angles[0]
    if not 0.7 <= abs(sweep) <= 2*math.pi+0.01:
        return None
    if np.abs(np.diff(angles)).sum() > abs(sweep)+0.1:
        return None
    return center, radius, math.degrees(angles[0]), math.degrees(sweep)


class Sheet:
    def __init__(self):
        self.doc = ezdxf.new("R2010", units=ezdxf.units.MM)
        self.space = self.doc.modelspace()
        self.warnings = set()
        for name, color in (("VECTOR", 7), ("DASHED_SOURCE", 3), ("SCAN_ESTIMATE", 1)):
            self.doc.layers.add(name, color=color)
        self.doc.linetypes.add("SOURCE_DASH", pattern=[6, 4, -2])
        self.doc.layers.get("DASHED_SOURCE").dxf.linetype = "SOURCE_DASH"
        self.pixels = 0

    def add(self, layer="VECTOR"):
        if len(self.space) >= 150000:
            raise ValueError("entity limit exceeded")
        return {"layer": layer}

    def line(self, a, b, layer="VECTOR"):
        if math.dist(a, b) > 1e-7:
            self.space.add_line(a, b, dxfattribs=self.add(layer))

    def arc(self, fit, layer):
        center, radius, start, sweep = fit
        if abs(abs(sweep)-360) < 0.01:
            self.space.add_circle(center, radius, dxfattribs=self.add(layer))
        else:
            a, b = sorted((start, start+sweep))
            self.space.add_arc(center, radius, a, b, dxfattribs=self.add(layer))

    def curves(self, segments, layer):
        samples = []
        for seg in segments:
            p = np.array(seg)
            samples.extend([(1-t)**3*p[0]+3*t*(1-t)**2*p[1]+3*t*t*(1-t)*p[2]+t**3*p[3]
                            for t in np.arange(8)/8])
        samples.append(segments[-1][-1])
        span = np.ptp(samples, axis=0).max()
        fit = fit_arc(samples, min(0.05, span*0.0004))
        if fit:
            # Cubic circle approximations bulge slightly between exact quadrant anchors.
            if len(segments) >= 3 and abs(abs(fit[3])-360) < .01:
                anchors = np.asarray([s[0] for s in segments])
                radius = np.linalg.norm(anchors-fit[0], axis=1).mean()
                fit = fit[0], float(radius), fit[2], fit[3]
            self.arc(fit, layer)
        elif len(segments) > 1:
            for seg in segments:
                self.curves([seg], layer)
        else:
            self.space.add_open_spline([(x, y, 0) for x, y in segments[0]],
                                       dxfattribs=self.add(layer))

    def image(self, image, transform):
        from .scan_paths import trace
        self.warnings.add("Raster centerlines are approximate; check dimensions and intersections")
        self.pixels += image.width*image.height
        if self.pixels > 40000000:
            raise ValueError("raster pixel limit exceeded")
        im = image.convert("RGBA")
        im.thumbnail((2400, 2400))
        gray = Image.new("L", im.size, 255)
        gray.paste(im.convert("L"), mask=im.getchannel("A"))
        scale = transform @ matrix(1/im.width, 0, 0, 1/im.height)
        tolerance = np.linalg.norm(scale[:2, :2], axis=0).max()*1.45
        for chain, simplified in trace(np.asarray(gray)):
            pts = [point(scale, x+.5, y+.5) for x, y in chain]
            fit = fit_arc(pts, tolerance) if len(pts) >= 14 else None
            if fit:
                self.arc(fit, "SCAN_ESTIMATE")
            else:
                vertices = [pts[i] for i in simplified]
                for a, b in zip(vertices, vertices[1:]):
                    self.line(a, b, "SCAN_ESTIMATE")


def reconstruct(source, number, destination):
    source, destination = Path(source), Path(destination)
    if number < 1 or source.stat().st_size > 128*1024**2:
        raise ValueError("invalid page or oversized input")
    data = source.read_bytes()
    sheet = Sheet()
    if source.suffix.lower() == ".pdf":
        from .sheet_pdf import extract
    elif source.suffix.lower() == ".pptx":
        from .sheet_pptx import extract
    else:
        raise ValueError("expected PDF or PPTX")
    extract(io.BytesIO(data), number, sheet)
    counts = dict(Counter(e.dxftype() for e in sheet.space))
    report = dict(source=source.name, sha256=hashlib.sha256(data).hexdigest(),
                  page=number, units="paper mm", entities=counts,
                  status="needs_visual_review" if counts else "no_geometry",
                  warnings=sorted(sheet.warnings))
    destination.mkdir(parents=True, exist_ok=False)
    if counts:
        path = destination / "draft.dxf"
        sheet.doc.saveas(path)
        reopened = ezdxf.readfile(path)
        if reopened.audit().has_errors or Counter(e.dxftype() for e in reopened.modelspace()) != counts:
            raise ValueError("DXF round-trip failed")
    (destination / "review.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("page", type=int, help="1-based page or slide")
    parser.add_argument("new_directory", type=Path)
    args = parser.parse_args()
    report = reconstruct(args.source, args.page, args.new_directory)
    print(json.dumps(report))
    return 0 if report["entities"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
