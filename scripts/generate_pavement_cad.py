#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a CAD-ready DXF pavement structure cross-section from a JSON spec.

Uses ezdxf (R2010 audited DXF with native HATCH/DIMENSION/LWPOLYLINE) when
available, and falls back to standards-compliant AC1009 (R12) ASCII DXF when
running in a pure-stdlib environment without third-party packages.
"""
from __future__ import annotations

import argparse
import codecs
import json
import math
import os
import re
import subprocess
import sys
import warnings
from datetime import date
from pathlib import Path
from typing import Any, Iterable

try:
    import ezdxf  # type: ignore
    from ezdxf.enums import TextEntityAlignment  # type: ignore
except Exception:  # pragma: no cover
    ezdxf = None
    TextEntityAlignment = None

DEFAULT_AUTOCAD = os.environ.get("AUTOCAD_EXE", "acad.exe")

ACI_COLORS = [1, 30, 3, 5, 6, 2, 4, 8, 9, 140]


def clean_basename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name.strip())
    return name or "pavement_structure"


def mm_label(mm: float) -> str:
    if abs(mm % 10) < 1e-9:
        cm = mm / 10
        if abs(cm - round(cm)) < 1e-9:
            return f"{int(round(cm))}cm"
        return f"{cm:g}cm"
    return f"{mm:g}mm"


def _length_mm(value: Any, unit: str, field: str) -> float:
    """Normalize geometry before laying out either the R2010 or stdlib drawing."""
    factor = {"mm": 1.0, "cm": 10.0, "m": 1000.0}.get(str(unit).strip().lower())
    if factor is None:
        raise ValueError(f"unsupported pavement {field} unit {unit!r}")
    length = float(value) * factor
    if not math.isfinite(length) or length <= 0.0:
        raise ValueError(f"{field} 必须为有限正数")
    return length


def esc_dxf_text(s: Any) -> str:
    # Keep Unicode text directly; escape DXF-sensitive control chars.
    return str(s).replace("\r", " ").replace("\n", " ").replace("\\", "\\\\")


def _r12_unicode_escape(error: UnicodeEncodeError) -> tuple[str, int]:
    """Keep characters outside GBK as DXF escapes, one per UTF-16 code unit."""
    units = error.object[error.start:error.end].encode("utf-16-be")
    escaped = "".join("\\U+" + units[i:i + 2].hex().upper() for i in range(0, len(units), 2))
    return escaped, error.end


class DXF:
    """Dual-backend DXF builder (ezdxf R2010 primary + stdlib AC1009 R12 fallback)."""

    def __init__(self, *, font: str | None = None) -> None:
        # Both writers store a STYLE filename. In R12 the value occupies one
        # raw group-code line, so reject paths and record delimiters up front.
        if font is not None and (
            not isinstance(font, str) or not font or not font.isprintable()
            or font != font.strip() or font.endswith(".") or re.search(r'[<>:"/\\|?*]', font)
        ):
            raise ValueError("font 必须是单个字库文件名，不能包含路径或控制字符")
        self.font = font
        self.entities: list[str] = []
        self._r12_edges: set[tuple[str, str, str]] = set()
        self._records: list[tuple[str, dict[str, Any]]] = []
        self.layers: dict[str, int] = {
            "0": 7,
            "OUTLINE": 7,
            "HATCH": 8,
            "TEXT": 7,
            "DIM": 2,
            "CENTER": 1,
            "TITLE": 7,
        }

    def layer(self, name: str, color: int = 7) -> str:
        self.layers.setdefault(name, int(color))
        return name

    def _r12_edge(self, x1: float, y1: float, x2: float, y2: float, layer: str) -> None:
        # Adjacent layers share one outline and one dimension extension.
        # Only merge identical R12 primitives on the same layer. Native
        # closed outlines and DIMENSION records remain independently editable.
        a, b = f"{x1:.3f},{y1:.3f}", f"{x2:.3f},{y2:.3f}"
        key = (layer, min(a, b), max(a, b))
        if key in self._r12_edges:
            return
        self._r12_edges.add(key)
        self.entities.append(
            f"0\nLINE\n8\n{layer}\n10\n{x1:.3f}\n20\n{y1:.3f}\n30\n0\n11\n{x2:.3f}\n21\n{y2:.3f}\n31\n0\n"
        )

    def line(self, x1: float, y1: float, x2: float, y2: float, layer: str = "0", color: int | None = None) -> None:
        if color is not None:
            self.layer(layer, color)
        self._records.append(("line", {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "layer": layer}))
        self._r12_edge(x1, y1, x2, y2, layer)

    def rect(self, x: float, y: float, w: float, h: float, layer: str = "OUTLINE") -> None:
        pts = [(x, y), (x + w, y), (x + w, y - h), (x, y - h)]
        self.polyline(pts, layer=layer, closed=True)

    def text(self, x: float, y: float, text: Any, height: float = 120, layer: str = "TEXT", align: str = "L") -> None:
        halign = {"L": 0, "C": 1, "R": 2}.get(align.upper(), 0)
        self._records.append(
            ("text", {"x": x, "y": y, "text": str(text), "height": height, "layer": layer, "align": align.upper()})
        )
        parts = [
            "0", "TEXT", "8", layer, "10", f"{x:.3f}", "20", f"{y:.3f}", "30", "0",
            "40", f"{height:.3f}", "1", esc_dxf_text(text), "7", "CNSTYLE",
        ]
        if halign:
            parts += ["72", str(halign), "11", f"{x:.3f}", "21", f"{y:.3f}", "31", "0"]
        self.entities.append("\n".join(parts) + "\n")

    def polyline(self, pts: Iterable[tuple[float, float]], layer: str = "OUTLINE", closed: bool = False) -> None:
        pts_list = [(float(px), float(py)) for px, py in pts]
        if len(pts_list) < 2:
            return
        self._records.append(("polyline", {"pts": pts_list, "layer": layer, "closed": closed}))
        # R12-compatible segment emission (AC1009 does not support LWPOLYLINE)
        pairs = list(zip(pts_list, pts_list[1:]))
        if closed and len(pts_list) >= 3:
            pairs.append((pts_list[-1], pts_list[0]))
        for (x1, y1), (x2, y2) in pairs:
            self._r12_edge(x1, y1, x2, y2, layer)

    def arrow(self, x: float, y: float, angle: float, size: float = 90, layer: str = "DIM") -> None:
        for da in (math.radians(150), -math.radians(150)):
            x2 = x + size * math.cos(angle + da)
            y2 = y + size * math.sin(angle + da)
            self.line(x, y, x2, y2, layer)

    def dim_horizontal(
        self, x1: float, x2: float, y: float, label: str, ext_top: float, layer: str = "DIM",
        *, template: str | None = None,
    ) -> None:
        self._records.append(
            ("dim_h", {"x1": x1, "x2": x2, "y": y, "label": template or str(label), "ext_top": ext_top, "layer": layer})
        )
        # Fallback R12 primitives
        for px, py, qx, qy in [(x1, ext_top, x1, y), (x2, ext_top, x2, y), (x1, y, x2, y)]:
            self.entities.append(
                f"0\nLINE\n8\n{layer}\n10\n{px:.3f}\n20\n{py:.3f}\n30\n0\n11\n{qx:.3f}\n21\n{qy:.3f}\n31\n0\n"
            )
        for ax, ay, ang in [(x1, y, 0.0), (x2, y, math.pi)]:
            for da in (math.radians(150), -math.radians(150)):
                bx = ax + 90.0 * math.cos(ang + da)
                by = ay + 90.0 * math.sin(ang + da)
                self.entities.append(
                    f"0\nLINE\n8\n{layer}\n10\n{ax:.3f}\n20\n{ay:.3f}\n30\n0\n11\n{bx:.3f}\n21\n{by:.3f}\n31\n0\n"
                )
        tx, ty = (x1 + x2) / 2.0, y + 70.0
        self.entities.append(
            f"0\nTEXT\n8\n{layer}\n10\n{tx:.3f}\n20\n{ty:.3f}\n30\n0\n40\n120.000\n1\n{esc_dxf_text(label)}\n7\nCNSTYLE\n72\n1\n11\n{tx:.3f}\n21\n{ty:.3f}\n31\n0\n"
        )

    def dim_vertical(
        self, x: float, y_top: float, y_bot: float, label: str, layer: str = "DIM",
        x_ref: float | None = None, *, exaggeration: float | None = None, row: float | None = None,
    ) -> None:
        mid = (y_top + y_bot) / 2.0
        left_side = x_ref is not None and x < x_ref
        location = None if row is None else (x + (-480.0 if left_side else 480.0), row)
        self._records.append(
            ("dim_v", {"x": x, "x_ref": x if x_ref is None else x_ref, "y_top": y_top, "y_bot": y_bot,
                       "label": str(label), "layer": layer, "exaggeration": exaggeration, "location": location})
        )
        # Fallback R12 primitives
        self.entities.append(
            f"0\nLINE\n8\n{layer}\n10\n{x:.3f}\n20\n{y_top:.3f}\n30\n0\n11\n{x:.3f}\n21\n{y_bot:.3f}\n31\n0\n"
        )
        for ay, ang in [(y_top, -math.pi / 2), (y_bot, math.pi / 2)]:
            for da in (math.radians(150), -math.radians(150)):
                bx = x + 90.0 * math.cos(ang + da)
                by = ay + 90.0 * math.sin(ang + da)
                self.entities.append(
                    f"0\nLINE\n8\n{layer}\n10\n{x:.3f}\n20\n{ay:.3f}\n30\n0\n11\n{bx:.3f}\n21\n{by:.3f}\n31\n0\n"
                )
        tx, ty = x + 80.0, mid - 45.0
        align = ""
        if location is not None:
            # Only R12 uses these lines. Keep them out of the native builder's records.
            tx, ty = location[0], location[1] - 45.0
            align = f"72\n1\n11\n{tx:.3f}\n21\n{ty:.3f}\n31\n0\n"
            tip = tx + (290.0 if left_side else -290.0)
            segments = [(x, mid, tip, location[1])]
            if x_ref is not None:
                segments.extend((x, y, x_ref, y) for y in (y_top, y_bot))
            for x1, y1, x2, y2 in segments:
                self._r12_edge(x1, y1, x2, y2, layer)
        self.entities.append(
            f"0\nTEXT\n8\n{layer}\n10\n{tx:.3f}\n20\n{ty:.3f}\n30\n0\n40\n100.000\n1\n{esc_dxf_text(label)}\n7\nCNSTYLE\n{align}"
        )

    def hatch_diagonal(self, x: float, y_top: float, w: float, h: float, spacing: float = 180, layer: str = "HATCH") -> None:
        self._records.append(
            ("hatch", {"x": x, "y_top": y_top, "w": w, "h": h, "spacing": spacing, "layer": layer})
        )
        # Fallback R12 clipped hatch lines
        y_bot = y_top - h
        c_min = y_bot - (x + w)
        c_max = y_top - x
        if not all(math.isfinite(v) and v + spacing > v for v in (c_min, c_max)):
            raise ValueError("填充边界或间距超出有效范围")
        c = c_min
        while c <= c_max + 1e-6:
            candidates: list[tuple[float, float]] = []
            yl = x + c
            if y_bot <= yl <= y_top:
                candidates.append((x, yl))
            yr = x + w + c
            if y_bot <= yr <= y_top:
                candidates.append((x + w, yr))
            xt = y_top - c
            if x <= xt <= x + w:
                candidates.append((xt, y_top))
            xb = y_bot - c
            if x <= xb <= x + w:
                candidates.append((xb, y_bot))
            if len(candidates) >= 2:
                p1, p2 = candidates[0], candidates[-1]
                if abs(p1[0] - p2[0]) > 1e-6 or abs(p1[1] - p2[1]) > 1e-6:
                    self.entities.append(
                        f"0\nLINE\n8\n{layer}\n10\n{p1[0]:.3f}\n20\n{p1[1]:.3f}\n30\n0\n11\n{p2[0]:.3f}\n21\n{p2[1]:.3f}\n31\n0\n"
                    )
            c += spacing

    def _write_ezdxf(self, path: Path) -> None:
        doc = ezdxf.new("R2010", setup=True)
        doc.units = ezdxf.units.MM
        if "CNSTYLE" not in doc.styles:
            doc.styles.add("CNSTYLE", font=self.font or "simsun.ttc")
        dimstyle = "PAVEMENT_MODEL_DIM"
        if dimstyle not in doc.dimstyles:
            doc.dimstyles.add(
                dimstyle,
                dxfattribs={
                    "dimtxsty": "CNSTYLE",
                    "dimtxt": 100.0,
                    "dimasz": 80.0,
                    "dimgap": 35.0,
                    "dimexo": 30.0,
                    "dimexe": 45.0,
                    "dimtad": 1,
                    "dimdec": 6,
                    "dimrnd": 1e-6,  # Keep fractions when a saved style is reloaded and rendered.
                    "dimzin": 8,
                    "dimdsep": ord("."),
                    "dimclrd": 2,
                    "dimclre": 2,
                    "dimclrt": 2,
                },
            )
        for name, color in self.layers.items():
            if name not in doc.layers:
                ltype = "CENTER" if name == "CENTER" and "CENTER" in doc.linetypes else "CONTINUOUS"
                doc.layers.add(name, color=color, linetype=ltype)
        msp = doc.modelspace()
        amap = {
            "L": TextEntityAlignment.LEFT,
            "C": TextEntityAlignment.CENTER,
            "R": TextEntityAlignment.RIGHT,
        }
        for kind, data in self._records:
            layer = data["layer"]
            if kind == "line":
                msp.add_line((data["x1"], data["y1"]), (data["x2"], data["y2"]), dxfattribs={"layer": layer})
            elif kind == "polyline":
                msp.add_lwpolyline(data["pts"], close=data["closed"], dxfattribs={"layer": layer})
            elif kind == "text":
                ent = msp.add_text(
                    data["text"],
                    dxfattribs={"layer": layer, "height": data["height"], "style": "CNSTYLE"},
                )
                ent.set_placement((data["x"], data["y"]), align=amap.get(data["align"], TextEntityAlignment.LEFT))
            elif kind == "hatch":
                hatch = msp.add_hatch(color=self.layers.get(layer, 8), dxfattribs={"layer": layer})
                hatch.set_pattern_fill("ANSI31", scale=max(1.0, data["spacing"] / 3.175))
                x, y_top, w, h = data["x"], data["y_top"], data["w"], data["h"]
                hatch.paths.add_polyline_path(
                    [(x, y_top - h), (x + w, y_top - h), (x + w, y_top), (x, y_top)],
                    is_closed=True,
                )
            elif kind == "dim_h":
                ov = msp.add_linear_dim(
                    base=((data["x1"] + data["x2"]) / 2.0, data["y"]),
                    p1=(data["x1"], data["ext_top"]),
                    p2=(data["x2"], data["ext_top"]),
                    angle=0.0,
                    text=data["label"],
                    dimstyle=dimstyle,
                    dxfattribs={"layer": layer},
                )
                ov.render()
            elif kind == "dim_v":
                name = dimstyle
                label = data["label"]
                if data["exaggeration"] is not None:
                    unit = label[-2:]
                    name = f"PAVEMENT_MODEL_THICKNESS_{unit.upper()}"
                    if name not in doc.dimstyles:
                        style = doc.dimstyles.duplicate_entry(dimstyle, name)
                        style.dxf.dimlfac = (0.1 if unit == "cm" else 1.0) / data["exaggeration"]
                        style.dxf.dimtih = style.dxf.dimtoh = 1
                        style.dxf.dimasz = 36.0
                    label = f"<>{unit}"
                ov = msp.add_linear_dim(
                    base=(data["x"], (data["y_top"] + data["y_bot"]) / 2.0),
                    p1=(data["x_ref"], data["y_top"]),
                    p2=(data["x_ref"], data["y_bot"]),
                    angle=90.0,
                    text=label,
                    dimstyle=name,
                    dxfattribs={"layer": layer},
                )
                if data["location"] is not None:
                    ov.set_location(data["location"], leader=True)
                ov.render()
        self._save_model(doc, path)
        reopened = ezdxf.readfile(path)
        auditor = reopened.audit()
        if auditor.has_errors:
            raise RuntimeError(f"DXF audit failed with {len(auditor.errors)} error(s)")

    def _save_model(self, doc: Any, path: Path) -> None:
        # Prefer this checkout over a different installed version. The standalone
        # generator remains usable with ezdxf alone and in stdlib-only R12 mode.
        src = Path(__file__).resolve().parents[1] / "runtime" / "cad-2d-skill" / "src"
        local = src.is_dir() and (not sys.path or sys.path[0] != str(src))
        if local:
            sys.path.insert(0, str(src))
        try:
            if self.font is None:
                try:
                    from cad_skill_core.fonts.style_map import apply_generated_style_fonts
                except ImportError as exc:
                    warnings.warn(f"Cannot verify CNSTYLE glyph coverage: {exc}", stacklevel=2)
                else:
                    apply_generated_style_fonts(doc, ["CNSTYLE"])
            try:
                from cad_skill_core.dxf_metadata import save_dxf
            except ModuleNotFoundError as exc:
                # A standalone copy can run with ezdxf alone. Never mask a
                # broken dependency or a save failure in the shared writer.
                if exc.name not in {"cad_skill_core", "cad_skill_core.dxf_metadata"}:
                    raise
                doc.saveas(path)
            else:
                save_dxf(doc, path)
        finally:
            if local:
                sys.path.remove(str(src))

    def _write_r12_ascii(self, path: Path) -> None:
        # Valid AC1009 (R12) DXF requires no handles (5), owners (330), subclass markers (100), or OBJECTS section.
        layer_defs = "".join(
            f"0\nLAYER\n2\n{name}\n70\n0\n62\n{color}\n6\nCONTINUOUS\n"
            for name, color in self.layers.items()
        )
        content = f"""0
SECTION
2
HEADER
9
$ACADVER
1
AC1009
9
$DWGCODEPAGE
3
ANSI_936
0
ENDSEC
0
SECTION
2
TABLES
0
TABLE
2
LTYPE
70
1
0
LTYPE
2
CONTINUOUS
70
0
3
Solid line
72
65
73
0
40
0.0
0
ENDTAB
0
TABLE
2
STYLE
70
2
0
STYLE
2
STANDARD
70
0
40
0.0
41
1.0
50
0.0
71
0
42
2.5
3
txt
4

0
STYLE
2
CNSTYLE
70
0
40
0.0
41
1.0
50
0.0
71
0
42
2.5
3
{self.font or "simsun.ttc"}
4

0
ENDTAB
0
TABLE
2
LAYER
70
{len(self.layers)}
{layer_defs}0
ENDTAB
0
ENDSEC
0
SECTION
2
ENTITIES
{''.join(self.entities)}0
ENDSEC
0
EOF
"""
        # Before R2007, readers decode bytes using the declared $DWGCODEPAGE.
        codecs.register_error("cad_pavement_r12", _r12_unicode_escape)
        path.write_text(content, encoding="gbk", errors="cad_pavement_r12")

    def write(self, path: Path, *, force_stdlib: bool = False) -> None:
        if ezdxf is not None and not force_stdlib:
            self._write_ezdxf(path)
        else:
            self._write_r12_ascii(path)


def make_drawing(spec: dict[str, Any], outdir: Path, *, force_stdlib: bool = False) -> Path:
    layers = spec.get("layers") or []
    if not layers:
        raise ValueError("spec.layers 不能为空")

    outdir.mkdir(parents=True, exist_ok=True)
    basename = clean_basename(spec.get("output_basename") or spec.get("title") or "pavement_structure")
    dxf_path = outdir / f"{basename}.dxf"

    units = spec.get("units", "mm")
    if spec.get("width") is not None:
        width = _length_mm(spec["width"], spec.get("width_unit", units), "width")
    else:
        width = next(
            (_length_mm(spec[f"width_{u}"], u, "width")
             for u in ("m", "cm", "mm") if spec.get(f"width_{u}") is not None),
            10000.0,
        )
    vex = float(spec.get("vertical_exaggeration", 5))
    if not math.isfinite(vex) or vex <= 0:
        raise ValueError("vertical_exaggeration 必须为有限正数")
    title = spec.get("title", "路面结构图")

    left = 1000.0
    top = 0.0
    label_x = left + width + 700
    dim_x = left - 300

    d = DXF(font=spec.get("font"))
    d.layer("PAVEMENT", 7)
    d.layer("HATCH", 8)
    d.layer("DIM", 2)
    d.layer("TEXT", 7)
    d.layer("CENTER", 1)
    d.layer("TITLE", 7)

    # Title and project block
    d.text(left + width / 2, top + 900, title, 300, "TITLE", "C")
    meta = []
    for key, label in [("project", "工程"), ("drawing_no", "图号"), ("designer", "设计"), ("reviewer", "复核")]:
        if spec.get(key):
            meta.append(f"{label}: {spec[key]}")
    meta.append(f"日期: {spec.get('date') or date.today().isoformat()}")
    d.text(left, top + 520, "    ".join(meta), 120, "TEXT", "L")

    # Optional crowned surface slope
    slope = float(spec.get("surface_slope_percent", 0) or 0)
    if slope:
        crown_x = left + width / 2
        edge_drop = (width / 2) * slope / 100.0
        d.line(left, top - edge_drop * 0.25, crown_x, top, "PAVEMENT")
        d.line(crown_x, top, left + width, top - edge_drop * 0.25, "PAVEMENT")
        d.text(crown_x - 100, top + 170, f"路拱横坡 {slope:g}%", 110, "TEXT", "R")
    else:
        d.line(left, top, left + width, top, "PAVEMENT")

    y = top
    total = 0.0
    last_row = math.inf
    for idx, layer in enumerate(layers):
        th = _length_mm(layer.get("thickness", 0), layer.get("unit", units), f"第 {idx+1} 层 thickness")
        draw_h = th * vex
        if not math.isfinite(y - draw_h) or y - draw_h >= y:
            raise ValueError(f"第 {idx+1} 层绘制高度超出有效范围")
        color = int(layer.get("color", ACI_COLORS[idx % len(ACI_COLORS)]))
        d.layer(f"LAYER_{idx+1:02d}", color)
        d.rect(left, y, width, draw_h, "PAVEMENT")
        d.hatch_diagonal(left, y, width, draw_h, max(120.0, min(260.0, draw_h / 2)), "HATCH")

        material = layer.get("material", "")
        name = layer.get("name", f"结构层{idx+1}")
        note = layer.get("note", "")
        label = f"{material} {name}".strip()
        label = f"{label}  厚 {mm_label(th)}"
        if note:
            label += f"（{note}）"
        mid = y - draw_h / 2
        row = min(mid, last_row - 210.0)
        last_row = row
        d.text(label_x, row - 45, label, 115, "TEXT", "L")
        d.line(left + width, mid, label_x - 100, row, "TEXT")
        d.dim_vertical(dim_x, y, y - draw_h, mm_label(th), "DIM", x_ref=left, exaggeration=vex, row=row)

        y -= draw_h
        total += th

    bottom = y

    # Centerline
    if spec.get("centerline", True):
        cx = left + width / 2
        d.line(cx, top + 300, cx, bottom - 150, "CENTER")
        d.text(cx + 80, top + 170, "道路中心线", 110, "CENTER", "L")

    # Dimensions and notes
    d.dim_horizontal(left, left + width, bottom - 380, f"路面宽度 {width:g}mm", bottom, "DIM", template="路面宽度 <>mm")
    d.text(left, bottom - 760, f"总结构厚度：{mm_label(total)}；竖向放大：{vex:g} 倍。", 130, "TEXT", "L")
    scale_note = spec.get("scale_note") or ("水平按实际尺寸绘制，竖向放大示意。" if vex != 1 else "按实际尺寸绘制。")
    d.text(left, bottom - 980, scale_note, 110, "TEXT", "L")
    ann_y = bottom - 1200
    for ann in spec.get("annotations", []):
        d.text(left, ann_y, f"注：{ann}", 105, "TEXT", "L")
        ann_y -= 180

    # Simple border around used area
    right = label_x + 5200
    low = min(ann_y - 200, bottom - 1300, last_row - 300)
    # Include the title cap height and leave space on the left for dimensions.
    d.rect(left - 1450, top + 1450, right - left + 1850, (top + 1450) - low, "OUTLINE")

    d.write(dxf_path, force_stdlib=force_stdlib)
    return dxf_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate pavement structure DXF from JSON spec")
    ap.add_argument("spec", help="Path to JSON spec")
    ap.add_argument("--out", default="output", help="Output directory")
    ap.add_argument("--open", action="store_true", help="Open generated DXF in AutoCAD if available")
    ap.add_argument("--acad", default=DEFAULT_AUTOCAD, help="AutoCAD acad.exe path")
    args = ap.parse_args()

    spec_path = Path(args.spec).resolve()
    spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    outdir = Path(args.out).resolve()
    dxf = make_drawing(spec, outdir)
    print(str(dxf))

    if args.open:
        acad = Path(args.acad)
        if acad.exists():
            subprocess.Popen([str(acad), str(dxf)], cwd=str(outdir))
        else:
            print(f"WARN: AutoCAD executable not found: {acad}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
