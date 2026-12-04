"""GB/T 50114-2010 HVAC CAD layers, parametric blocks, collision-free label placer, and PDF/PNG exporter."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import os
from pathlib import Path
from typing import Any, Literal
import warnings

import ezdxf
from ezdxf.document import Drawing
from ezdxf.enums import TextEntityAlignment
from ezdxf.layouts import Modelspace
from pypdf import PdfReader, PdfWriter

from cad_skill_core.fonts.style_map import build_auto_style_font_map_for_doc


HVAC_LAYER_TABLE: tuple[tuple[str, int, str, int], ...] = (
    # Architectural base map layers (muted gray, thin lineweights 0.13-0.20 mm)
    ("ARCH-AXIS", 8, "CENTER", 13),
    ("ARCH-WALL", 8, "CONTINUOUS", 18),
    ("ARCH-COLUMN", 8, "CONTINUOUS", 20),
    ("ARCH-WINDOW", 9, "CONTINUOUS", 13),
    ("ARCH-DOOR", 9, "CONTINUOUS", 13),
    ("ARCH-STAIR", 8, "CONTINUOUS", 13),
    ("ARCH-FIXTURE", 9, "CONTINUOUS", 13),
    ("ARCH-GROUND", 9, "CONTINUOUS", 13),
    ("ARCH-DIM", 8, "CONTINUOUS", 13),
    ("ARCH-TEXT", 9, "CONTINUOUS", 15),
    # HVAC heating layers (distinct colors AND distinct linetypes + 2:1 lineweights for B&W print)
    ("HVAC-PIPE-SUPP", 1, "CONTINUOUS", 60),       # Supply main: Red, thick solid 0.60mm
    ("HVAC-PIPE-RETN", 5, "DASHED", 60),           # Return main: Blue, thick dashed 0.60mm
    ("HVAC-PIPE-RETN-TOTAL", 4, "DASHDOT", 60),    # Reverse-return Z1: Cyan, thick dash-dot 0.60mm
    ("HVAC-RISER-SUPP", 1, "CONTINUOUS", 35),      # Supply riser: Red, medium solid 0.35mm
    ("HVAC-RISER-RETN", 5, "DASHED", 35),          # Return riser: Blue, medium dashed 0.35mm
    ("HVAC-BRANCH-SUPP", 1, "CONTINUOUS", 25),     # Supply branch: Red, solid 0.25mm
    ("HVAC-BRANCH-RETN", 5, "DASHED", 25),         # Return branch: Blue, dashed 0.25mm
    ("HVAC-RADIATOR", 3, "CONTINUOUS", 35),        # Radiator: Green, 0.35mm
    ("HVAC-VALVE", 6, "CONTINUOUS", 25),           # Valves & vents: Magenta, 0.25mm
    ("HVAC-EQUIP", 30, "CONTINUOUS", 40),          # Equipment (entrance, pump, tank): Orange, 0.40mm
    ("HVAC-ANNO", 7, "CONTINUOUS", 18),            # Leaders & callouts: Black/White, 0.18mm
    ("HVAC-TEXT", 7, "CONTINUOUS", 20),            # Editable HVAC text: Black/White, 0.20mm
    ("HVAC-DIM", 3, "CONTINUOUS", 18),             # Positioning dimensions: 0.18mm
    ("FRAME", 7, "CONTINUOUS", 50),                # Sheet border & title block: 0.50mm
    ("THIN", 8, "CONTINUOUS", 15),                 # Table grid & outer trim: 0.15mm
)


def select_verified_cjk_font_filenames() -> tuple[str, str]:
    """Select locally available body and title Unicode TTF/TTC filenames for clean cross-platform CAD styles."""
    candidates_body = [
        Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
        Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "simfang.ttf",
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "msyh.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ]
    candidates_title = [
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
        Path("/System/Library/Fonts/STHeiti Medium.ttc"),
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "simhei.ttf",
    ]
    body = next((p.name for p in candidates_body if p.is_file()), "Arial Unicode.ttf")
    title = next((p.name for p in candidates_title if p.is_file()), body)
    return body, title


def ensure_hvac_linetypes_layers_and_styles(doc: Drawing, *, scale_denom: float = 100.0) -> None:
    """Configure GB/T 50114-2010 linetypes, layers, text styles, dimstyles, and blocks on `doc`."""
    doc.units = ezdxf.units.MM
    doc.header["$INSUNITS"] = 4
    doc.header["$MEASUREMENT"] = 1
    doc.header["$LTSCALE"] = max(1.0, float(scale_denom) * 0.32)

    # Ensure standard metric linetypes exist
    lt_defs = {
        "DASHED": ("Dashed __ __ __", [18.0, 12.0, -6.0]),
        "DASHDOT": ("Dash dot __ . __ .", [24.0, 14.0, -4.0, 0.0, -4.0]),
        "CENTER": ("Center ____ _ ____", [32.0, 20.0, -5.0, 2.0, -5.0]),
    }
    for lt_name, (desc, pat) in lt_defs.items():
        if lt_name not in doc.linetypes:
            doc.linetypes.add(lt_name, pattern=pat, description=desc)

    body_font, title_font = select_verified_cjk_font_filenames()
    for st_name, f_name, wf in (
        ("HVAC_TEXT", body_font, 0.82),
        ("HVAC_TITLE", title_font, 0.90),
        ("ARCH_STYLE", body_font, 0.80),
    ):
        if st_name not in doc.styles:
            st = doc.styles.add(st_name, font=f_name)
            st.dxf.width = wf
        else:
            st = doc.styles.get(st_name)
            st.dxf.font = f_name
            st.dxf.bigfont = ""

    for lname, col, ltype, lw in HVAC_LAYER_TABLE:
        eff_lt = ltype if ltype in doc.linetypes else "CONTINUOUS"
        if lname not in doc.layers:
            doc.layers.add(lname, color=col, linetype=eff_lt, lineweight=lw)
        else:
            lyr = doc.layers.get(lname)
            lyr.color = col
            lyr.dxf.linetype = eff_lt
            lyr.dxf.lineweight = lw

    s = float(scale_denom)
    if "HVAC_ARCH_DIM" not in doc.dimstyles:
        doc.dimstyles.add(
            "HVAC_ARCH_DIM",
            dxfattribs={
                "dimtxsty": "HVAC_TEXT",
                "dimblk": ezdxf.ARROWS.architectural_tick,
                "dimtxt": 2.5 * s,
                "dimasz": 1.8 * s,
                "dimgap": 0.8 * s,
                "dimexo": 1.0 * s,
                "dimexe": 1.5 * s,
                "dimtad": 1,
                "dimdec": 0,
                "dimlfac": 1.0,
                "dimclrd": 8,
                "dimclre": 8,
                "dimclrt": 7,
            },
        )

    _ensure_hvac_blocks(doc)


def _ensure_hvac_blocks(doc: Drawing) -> None:
    """Create unit-sized (`1.0` nominal unit) parametric GB/T 50114 HVAC symbol blocks."""
    # 1. Gate / Shutoff valve (bowtie)
    if "HVAC_VALVE_GATE" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_VALVE_GATE")
        blk.add_lwpolyline(
            [(-0.5, -0.32), (-0.5, 0.32), (0.5, -0.32), (0.5, 0.32)],
            close=True,
            dxfattribs={"layer": "0"},
        )

    # 2. Thermostatic Radiator Valve (TRV: bowtie + T actuator)
    if "HVAC_VALVE_TRV" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_VALVE_TRV")
        blk.add_lwpolyline(
            [(-0.45, -0.28), (-0.45, 0.28), (0.45, -0.28), (0.45, 0.28)],
            close=True,
            dxfattribs={"layer": "0"},
        )
        blk.add_line((0.0, 0.0), (0.0, 0.55), dxfattribs={"layer": "0"})
        blk.add_lwpolyline(
            [(-0.26, 0.55), (0.26, 0.55), (0.26, 0.78), (-0.26, 0.78)],
            close=True,
            dxfattribs={"layer": "0"},
        )

    # 3. Lockshield Valve (bowtie + cap)
    if "HVAC_VALVE_LOCK" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_VALVE_LOCK")
        blk.add_lwpolyline(
            [(-0.42, -0.26), (-0.42, 0.26), (0.42, -0.26), (0.42, 0.26)],
            close=True,
            dxfattribs={"layer": "0"},
        )
        blk.add_line((0.0, 0.0), (0.0, 0.42), dxfattribs={"layer": "0"})
        blk.add_line((-0.22, 0.42), (0.22, 0.42), dxfattribs={"layer": "0"})

    # 4. Self-operated Balancing Valve (bowtie + diagonal arrow/circle)
    if "HVAC_VALVE_BAL" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_VALVE_BAL")
        blk.add_lwpolyline(
            [(-0.5, -0.32), (-0.5, 0.32), (0.5, -0.32), (0.5, 0.32)],
            close=True,
            dxfattribs={"layer": "0"},
        )
        blk.add_circle((0.0, 0.55), 0.22, dxfattribs={"layer": "0"})
        blk.add_line((0.0, 0.0), (0.0, 0.33), dxfattribs={"layer": "0"})

    # 5. Automatic Air Vent (stem + upward triangle/float chamber)
    if "HVAC_AIR_VENT" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_AIR_VENT")
        blk.add_line((0.0, 0.0), (0.0, 0.45), dxfattribs={"layer": "0"})
        blk.add_circle((0.0, 0.72), 0.27, dxfattribs={"layer": "0"})
        blk.add_line((0.0, 0.99), (0.0, 1.22), dxfattribs={"layer": "0"})
        blk.add_line((-0.15, 1.12), (0.0, 1.25), dxfattribs={"layer": "0"})
        blk.add_line((0.15, 1.12), (0.0, 1.25), dxfattribs={"layer": "0"})

    # 6. Fixed Pipe Anchor (crossed bracket X on pipe)
    if "HVAC_ANCHOR_FIXED" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_ANCHOR_FIXED")
        blk.add_line((-0.38, -0.45), (0.38, 0.45), dxfattribs={"layer": "0"})
        blk.add_line((-0.38, 0.45), (0.38, -0.45), dxfattribs={"layer": "0"})
        blk.add_line((-0.45, -0.45), (0.45, -0.45), dxfattribs={"layer": "0"})

    # 7. Square Expansion Compensator (Π-shaped loop)
    if "HVAC_SQUARE_COMP" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_SQUARE_COMP")
        blk.add_lwpolyline(
            [(-0.65, 0.0), (-0.45, 0.0), (-0.45, 0.85), (0.45, 0.85), (0.45, 0.0), (0.65, 0.0)],
            close=False,
            dxfattribs={"layer": "0"},
        )

    # 8. Y-Type Strainer (inline body + angled strainer pocket)
    if "HVAC_STRAINER" not in doc.blocks:
        blk = doc.blocks.new(name="HVAC_STRAINER")
        blk.add_line((-0.5, 0.0), (0.5, 0.0), dxfattribs={"layer": "0"})
        blk.add_line((0.0, 0.0), (0.35, -0.45), dxfattribs={"layer": "0"})
        blk.add_line((0.20, -0.55), (0.50, -0.35), dxfattribs={"layer": "0"})


def add_hvac_text(
    msp: Modelspace,
    text: str,
    x: float,
    y: float,
    *,
    height: float,
    layer: str = "HVAC-TEXT",
    style: str = "HVAC_TEXT",
    align: Literal["LEFT", "CENTER", "RIGHT", "MIDDLE_CENTER"] = "LEFT",
    rotation: float = 0.0,
    width_factor: float = 0.82,
):
    """Add editable CAD `TEXT` entity with explicit alignment."""
    ent = msp.add_text(
        str(text),
        dxfattribs={
            "layer": layer,
            "style": style,
            "height": float(height),
            "width": float(width_factor),
            "rotation": float(rotation),
        },
    )
    align_map = {
        "LEFT": TextEntityAlignment.LEFT,
        "CENTER": TextEntityAlignment.CENTER,
        "RIGHT": TextEntityAlignment.RIGHT,
        "MIDDLE_CENTER": TextEntityAlignment.MIDDLE_CENTER,
    }
    ent.set_placement((float(x), float(y)), align=align_map[align])
    return ent


def estimate_text_box_mm(
    text: str,
    x: float,
    y: float,
    height: float,
    *,
    align: Literal["LEFT", "CENTER", "RIGHT", "MIDDLE_CENTER"] = "LEFT",
    width_factor: float = 0.82,
    pad: float = 0.0,
) -> tuple[float, float, float, float]:
    """Conservative rendered bounding box `(xmin, ymin, xmax, ymax)` for CJK + ASCII CAD text."""
    w_total = 0.0
    for ch in str(text):
        if ord(ch) > 127:
            w_total += height * 1.02
        else:
            w_total += height * 0.62 * width_factor
    h_total = height * 1.18
    if align == "LEFT":
        x0, x1 = x, x + w_total
        y0, y1 = y - 0.12 * height, y + h_total
    elif align == "RIGHT":
        x0, x1 = x - w_total, x
        y0, y1 = y - 0.12 * height, y + h_total
    elif align == "CENTER":
        x0, x1 = x - 0.5 * w_total, x + 0.5 * w_total
        y0, y1 = y - 0.12 * height, y + h_total
    else:  # MIDDLE_CENTER
        x0, x1 = x - 0.5 * w_total, x + 0.5 * w_total
        y0, y1 = y - 0.55 * h_total, y + 0.55 * h_total
    return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)


@dataclass(slots=True)
class _Obstacle:
    box: tuple[float, float, float, float]
    kind: str
    penalty: float


class SmartLabelPlacer:
    """Deterministic spatial collision solver preventing text-text and text-geometry overlaps."""

    def __init__(self) -> None:
        self._obstacles: list[_Obstacle] = []

    def add_box(self, box: tuple[float, float, float, float], kind: str = "geom", penalty: float = 40.0) -> None:
        x0, y0, x1, y1 = box
        self._obstacles.append(_Obstacle((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)), kind, penalty))

    def add_segment(self, x1: float, y1: float, x2: float, y2: float, half_width: float, kind: str = "pipe", penalty: float = 35.0) -> None:
        # Subdivide diagonal or long segments into AABB chunks so oblique/corridor pipes don't block whole rooms
        dist = math.hypot(x2 - x1, y2 - y1)
        steps = max(1, min(16, int(dist // max(half_width * 6.0, 400.0)) + 1))
        for i in range(steps):
            t0, t1 = i / steps, (i + 1) / steps
            sx, sy = x1 + (x2 - x1) * t0, y1 + (y2 - y1) * t0
            ex, ey = x1 + (x2 - x1) * t1, y1 + (y2 - y1) * t1
            self.add_box(
                (min(sx, ex) - half_width, min(sy, ey) - half_width, max(sx, ex) + half_width, max(sy, ey) + half_width),
                kind=kind,
                penalty=penalty,
            )

    def score_box(self, box: tuple[float, float, float, float]) -> float:
        bx0, by0, bx1, by1 = box
        cost = 0.0
        for obs in self._obstacles:
            ox0, oy0, ox1, oy1 = obs.box
            ix = min(bx1, ox1) - max(bx0, ox0)
            iy = min(by1, oy1) - max(by0, oy0)
            if ix > 0.0 and iy > 0.0:
                # Hard penalty for text-text overlap, weighted area penalty for geometry
                if obs.kind == "text":
                    cost += 1e6 + ix * iy * 100.0
                else:
                    cost += obs.penalty * (1.0 + ix * iy * 0.01)
        return cost

    def place_callout(
        self,
        msp: Modelspace,
        text: str,
        anchor_x: float,
        anchor_y: float,
        *,
        height: float,
        candidates_dx_dy: Sequence[tuple[float, float]],
        layer: str = "HVAC-TEXT",
        leader_layer: str = "HVAC-ANNO",
        align: Literal["LEFT", "CENTER", "RIGHT", "MIDDLE_CENTER"] = "MIDDLE_CENTER",
        draw_leader_above_dist: float | None = None,
        pad: float = 40.0,
    ) -> tuple[float, float]:
        cands = list(candidates_dx_dy) or [(0.0, 0.0)]
        best_xy = (anchor_x + cands[0][0], anchor_y + cands[0][1])
        best_box = estimate_text_box_mm(text, best_xy[0], best_xy[1], height, align=align, pad=pad)
        best_cost = float("inf")

        for idx, (dx, dy) in enumerate(cands):
            cx, cy = anchor_x + dx, anchor_y + dy
            cbox = estimate_text_box_mm(text, cx, cy, height, align=align, pad=pad)
            # Slight preference for earlier (closer) candidates when collision-free
            c_score = self.score_box(cbox) + idx * 0.5
            if c_score < best_cost:
                best_cost = c_score
                best_xy = (cx, cy)
                best_box = cbox
                if c_score < 1.0:
                    break

        add_hvac_text(msp, text, best_xy[0], best_xy[1], height=height, layer=layer, align=align)
        self.add_box(best_box, kind="text", penalty=1e6)

        if draw_leader_above_dist is not None:
            dist = math.hypot(best_xy[0] - anchor_x, best_xy[1] - anchor_y)
            if dist >= draw_leader_above_dist:
                # Connect anchor to nearest edge of text box with small clearance
                bx0, by0, bx1, by1 = best_box
                tx = min(max(anchor_x, bx0), bx1)
                ty = by0 if best_xy[1] >= anchor_y else by1
                msp.add_line((anchor_x, anchor_y), (tx, ty), dxfattribs={"layer": leader_layer})
        return best_xy


def draw_radiator_plan_symbol(
    msp: Modelspace,
    cx: float,
    cy: float,
    *,
    sections: int,
    groups: Sequence[int],
    orientation: Literal["horizontal", "vertical"] = "horizontal",
    scale_factor: float = 1.0,
    layer: str = "HVAC-RADIATOR",
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float, float, float]]:
    """Draw multi-fin GB/T 50114 radiator symbol (single or series-paired groups) and return `(supp_pt, retn_pt, bbox)`."""
    # Physical length 60mm/section, clamped slightly for crisp 1:100 visibility while proportional to section count
    depth = 240.0 * scale_factor
    gap = 160.0 * scale_factor
    group_lengths = [max(420.0 * scale_factor, min(1350.0 * scale_factor, g * 65.0 * scale_factor)) for g in groups]
    total_len = sum(group_lengths) + max(0, len(group_lengths) - 1) * gap

    if orientation == "horizontal":
        x_cur = cx - 0.5 * total_len
        y0, y1 = cy - 0.5 * depth, cy + 0.5 * depth
        prev_end_x: float | None = None
        for g_sec, g_len in zip(groups, group_lengths):
            gx0, gx1 = x_cur, x_cur + g_len
            msp.add_lwpolyline([(gx0, y0), (gx1, y0), (gx1, y1), (gx0, y1)], close=True, dxfattribs={"layer": layer})
            n_fins = max(3, min(10, g_sec // 2))
            for fi in range(1, n_fins):
                fx = gx0 + (g_len * fi) / n_fins
                msp.add_line((fx, y0), (fx, y1), dxfattribs={"layer": layer})
            if prev_end_x is not None:
                # DN20 series tie-pipe between two groups
                msp.add_line((prev_end_x, cy), (gx0, cy), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
            prev_end_x = gx1
            x_cur = gx1 + gap
        bbox = (cx - 0.5 * total_len, y0, cx + 0.5 * total_len, y1)
        supp_pt = (bbox[0], cy + 0.22 * depth)
        retn_pt = (bbox[2] if len(groups) > 1 else bbox[0], cy - 0.22 * depth)
        return supp_pt, retn_pt, bbox
    else:
        y_cur = cy - 0.5 * total_len
        x0, x1 = cx - 0.5 * depth, cx + 0.5 * depth
        prev_end_y: float | None = None
        for g_sec, g_len in zip(groups, group_lengths):
            gy0, gy1 = y_cur, y_cur + g_len
            msp.add_lwpolyline([(x0, gy0), (x1, gy0), (x1, gy1), (x0, gy1)], close=True, dxfattribs={"layer": layer})
            n_fins = max(3, min(10, g_sec // 2))
            for fi in range(1, n_fins):
                fy = gy0 + (g_len * fi) / n_fins
                msp.add_line((x0, fy), (x1, fy), dxfattribs={"layer": layer})
            if prev_end_y is not None:
                msp.add_line((cx, prev_end_y), (cx, gy0), dxfattribs={"layer": "HVAC-BRANCH-SUPP"})
            prev_end_y = gy1
            y_cur = gy1 + gap
        bbox = (x0, cy - 0.5 * total_len, x1, cy + 0.5 * total_len)
        supp_pt = (cx + 0.22 * depth, bbox[1])
        retn_pt = (cx - 0.22 * depth, bbox[3] if len(groups) > 1 else bbox[1])
        return supp_pt, retn_pt, bbox


def export_hvac_sheet_pdf_png(
    dxf_path: Path,
    pdf_path: Path | None,
    png_path: Path,
    *,
    bounds: tuple[float, float, float, float] | None = None,
    paper_size_mm: tuple[float, float] = (841.0, 594.0),
    color_mode: Literal["monochrome", "color"] = "monochrome",
    dpi: int = 200,
) -> dict[str, Any]:
    """Render an arbitrary-scale 1:1 CAD DXF sheet to vector PDF + high-DPI PNG with glyph verification."""
    from ezdxf import bbox as ez_bbox
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.config import BackgroundPolicy, ColorPolicy, Configuration
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from ezdxf.fonts import fonts
    from ezdxf.fonts.font_manager import get_ttf_font_face
    from matplotlib import pyplot as plt

    from cad_skill_core.rendering.preview import (
        _FONT_RENDER_LOCK,
        _bind_exact_backend_font,
        _restore_font_caches,
        _snapshot_font_caches,
    )
    from cad_skill_core.revision.preview import _VerifiedTextRenderer, _prepare

    src = Path(dxf_path).expanduser().resolve(strict=True)
    out_png = Path(png_path).expanduser().resolve()
    out_png.parent.mkdir(parents=True, exist_ok=True)
    out_pdf = Path(pdf_path).expanduser().resolve() if pdf_path is not None else None
    if out_pdf is not None:
        out_pdf.parent.mkdir(parents=True, exist_ok=True)

    raw_doc = ezdxf.readfile(src)
    if bounds is not None:
        x0, y0, x1, y1 = [float(v) for v in bounds]
    else:
        extmin = raw_doc.header.get("$EXTMIN", None)
        extmax = raw_doc.header.get("$EXTMAX", None)
        if extmin is not None and extmax is not None and float(extmax[0]) > float(extmin[0]) and float(extmax[1]) > float(extmin[1]):
            x0, y0, x1, y1 = float(extmin[0]), float(extmin[1]), float(extmax[0]), float(extmax[1])
        else:
            calc = ez_bbox.extents(raw_doc.modelspace())
            x0, y0, x1, y1 = float(calc.extmin.x), float(calc.extmin.y), float(calc.extmax.x), float(calc.extmax.y)

    pw_mm, ph_mm = float(paper_size_mm[0]), float(paper_size_mm[1])
    font_map = build_auto_style_font_map_for_doc(raw_doc)

    with _FONT_RENDER_LOCK:
        prepared_doc, bindings, evidence = _prepare(raw_doc, font_map)
        snapshots = _snapshot_font_caches(bindings)
        matches = dict(fonts.font_manager._match_cache)
        try:
            fonts.font_manager._match_cache.clear()
            for bnd in bindings:
                _bind_exact_backend_font(bnd)

            fig = plt.figure(figsize=(pw_mm / 25.4, ph_mm / 25.4), dpi=dpi, frameon=False)
            try:
                ax = fig.add_axes((0.0, 0.0, 1.0, 1.0))
                ax.set_axis_off()
                cfg = Configuration(
                    color_policy=ColorPolicy.BLACK if color_mode == "monochrome" else ColorPolicy.COLOR,
                    background_policy=BackgroundPolicy.WHITE,
                    lineweight_scaling=1.35 if color_mode == "monochrome" else 1.55,
                    min_lineweight=0.28,
                )
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    ctx = RenderContext(prepared_doc)
                    for bnd in bindings:
                        if ":inline:" not in bnd.role and bnd.font:
                            ctx.fonts.setdefault(bnd.font.casefold(), get_ttf_font_face(bnd.path))
                    fe = Frontend(ctx, MatplotlibBackend(ax, adjust_figure=False), config=cfg)
                    fe.pipeline.text_engine = _VerifiedTextRenderer(bindings)
                    fe.draw_layout(prepared_doc.modelspace(), finalize=True)
                ax.set_xlim(x0, x1)
                ax.set_ylim(y0, y1)
                ax.set_aspect("equal", adjustable="box")
                if out_pdf is not None:
                    fig.savefig(out_pdf, format="pdf", facecolor="white")
                fig.savefig(out_png, format="png", dpi=dpi, facecolor="white")
            finally:
                plt.close(fig)
        finally:
            _restore_font_caches(snapshots, bindings)
            fonts.font_manager._match_cache.clear()
            fonts.font_manager._match_cache.update(matches)

    return {
        "pdf_path": str(out_pdf) if out_pdf else None,
        "png_path": str(out_png),
        "bounds": [x0, y0, x1, y1],
        "paper_size_mm": [pw_mm, ph_mm],
        "color_mode": color_mode,
        "dpi": dpi,
        "font_evidence": evidence,
    }


def merge_pdf_sheets(pdf_paths: Sequence[Path], output_pdf: Path) -> Path:
    """Combine per-sheet vector PDFs into a multi-page construction drawing album PDF."""
    writer = PdfWriter()
    for p in pdf_paths:
        reader = PdfReader(str(p))
        for page in reader.pages:
            writer.add_page(page)
    out = Path(output_pdf).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("wb") as stream:
        writer.write(stream)
    return out
