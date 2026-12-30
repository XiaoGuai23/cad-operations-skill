"""Parametric layered road pavement cross-section DXF & preview bundle generator."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import ezdxf
from ezdxf.enums import TextEntityAlignment

from cad_skill_core.drawing_effort import drawing_plan
from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.fonts.style_map import apply_generated_style_fonts, build_auto_style_font_map
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.preview import preview_file


def safe_name(s: str) -> str:
    for ch in '<>:"/\\|?*':
        s = s.replace(ch, "_")
    return s.strip() or "pavement_structure"


def fmt_th(mm: float) -> str:
    if abs(mm % 10) < 1e-9:
        cm = mm / 10
        return f"{int(cm)}cm" if abs(cm - int(cm)) < 1e-9 else f"{cm:g}cm"
    return f"{mm:g}mm"


def _ensure_dimstyle(doc: ezdxf.document.Drawing, style_name: str = "FANGSONG") -> str:
    dim_name = "PAVEMENT_DIM"
    if dim_name in doc.dimstyles:
        return dim_name
    doc.dimstyles.add(
        dim_name,
        dxfattribs={
            "dimtxsty": style_name,
            "dimtxt": 2.6,
            "dimasz": 2.0,
            "dimgap": 0.8,
            "dimexo": 0.8,
            "dimexe": 1.2,
            "dimtad": 1,
            "dimdec": 0,
            "dimclrd": 2,
            "dimclre": 2,
            "dimclrt": 2,
            # ezdxf 1.4 rounds explicit DIMRND=0 to a whole number on
            # regeneration. Match the six displayed decimal places.
            "dimrnd": 1e-6,
        },
    )
    return dim_name


def make_pavement_dxf(spec: dict[str, Any], outdir: Path) -> Path:
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    basename = safe_name(spec.get("output_basename") or spec.get("title") or "pavement_structure")
    path = outdir / f"{basename}.dxf"
    layers = spec.get("layers") or []
    if not layers:
        raise ValueError("spec.layers 不能为空")

    doc = ezdxf.new("R2010", setup=True)
    doc.units = ezdxf.units.MM
    if "FANGSONG" not in doc.styles:
        doc.styles.add("FANGSONG", font=spec.get("font", "simfang.ttf"))
    dimstyle = _ensure_dimstyle(doc, "FANGSONG")

    layer_defs = [
        ("BORDER", 7, "CONTINUOUS"),
        ("STRUCT", 7, "CONTINUOUS"),
        ("TEXT", 7, "CONTINUOUS"),
        ("DIM", 2, "CONTINUOUS"),
        ("HATCH", 8, "CONTINUOUS"),
        ("CENTER", 1, "CENTER" if "CENTER" in doc.linetypes else "CONTINUOUS"),
        ("TITLE", 7, "CONTINUOUS"),
    ]
    for name, color, linetype in layer_defs:
        if name not in doc.layers:
            doc.layers.add(name, color=color, linetype=linetype)
    msp = doc.modelspace()

    def line(x1: float, y1: float, x2: float, y2: float, layer: str = "0"):
        return msp.add_line((x1, y1), (x2, y2), dxfattribs={"layer": layer})

    def rect(x1: float, y1: float, x2: float, y2: float, layer: str = "BORDER"):
        return msp.add_lwpolyline(
            [(x1, y1), (x2, y1), (x2, y2), (x1, y2)],
            close=True,
            dxfattribs={"layer": layer},
        )

    def text(s: Any, x: float, y: float, h: float = 3.5, layer: str = "TEXT", align: str = "LEFT"):
        e = msp.add_text(str(s), dxfattribs={"layer": layer, "height": h, "style": "FANGSONG"})
        amap = {
            "LEFT": TextEntityAlignment.LEFT,
            "CENTER": TextEntityAlignment.CENTER,
            "RIGHT": TextEntityAlignment.RIGHT,
        }
        e.set_placement((x, y), align=amap.get(align, TextEntityAlignment.LEFT))
        return e

    def hatch_rect(x1: float, y_top: float, x2: float, y_bot: float, spacing: float = 4.0):
        hatch = msp.add_hatch(color=256, dxfattribs={"layer": "HATCH"})
        hatch.set_pattern_fill("ANSI31", color=256, scale=max(0.25, spacing / 3.175))
        hatch.paths.add_polyline_path(
            [(x1, y_bot), (x2, y_bot), (x2, y_top), (x1, y_top)],
            is_closed=True,
        )
        return hatch

    def dim_v(x: float, x_ref: float, y1: float, y2: float, unit: str, row: float):
        # Persist the scale on the style. Keep the suffix in the measurement
        # template because ezdxf 1.4 omits DIMPOST on R2007+ style export.
        name = f"PAVEMENT_THICKNESS_{unit.upper()}"
        if name not in doc.dimstyles:
            style = doc.dimstyles.duplicate_entry(dimstyle, name)
            style.dxf.dimlfac = (0.1 if unit == "cm" else 1.0) / vscale
            style.dxf.dimdec = 6
            style.dxf.dimzin = 8
            style.dxf.dimdsep = ord(".")
            style.dxf.dimtih = style.dxf.dimtoh = 1
            style.dxf.dimasz = 0.8
        override = msp.add_linear_dim(
            base=(x, (y1 + y2) / 2.0),
            p1=(x_ref, y1),
            p2=(x_ref, y2),
            angle=90.0,
            text=f"<>{unit}",
            dimstyle=name,
            dxfattribs={"layer": "DIM"},
        )
        override.set_location((x + (-11.0 if x < x_ref else 10.0), row), leader=True)
        override.render()
        return override.dimension

    def dim_h(x1: float, x2: float, y: float, y_ref: float, label: str):
        style = doc.dimstyles.duplicate_entry(dimstyle, "PAVEMENT_WIDTH_M")
        style.dxf.dimlfac = (width / 1000.0) / (x2 - x1)
        style.dxf.dimdec = 6
        style.dxf.dimzin = 8
        style.dxf.dimdsep = ord(".")
        override = msp.add_linear_dim(
            base=((x1 + x2) / 2.0, y),
            p1=(x1, y_ref),
            p2=(x2, y_ref),
            angle=0.0,
            text=str(label),
            dimstyle=style.dxf.name,
            dxfattribs={"layer": "DIM"},
        )
        override.render()
        return override.dimension

    rect(0, 0, 420, 297, "BORDER")
    rect(10, 10, 410, 287, "BORDER")
    rect(240, 10, 410, 42, "BORDER")
    for x in [275, 315, 350, 380]:
        line(x, 10, x, 42, "BORDER")
    line(240, 26, 410, 26, "BORDER")

    title = spec.get("title", "路面结构设计图")
    project = spec.get("project", "")
    drawing_no = spec.get("drawing_no", "LM-01")
    organization = spec.get("school") or spec.get("organization", "工程设计单位")
    text(organization, 244, 31, 3.0, "TEXT")
    text("图名", 242, 17, 2.8, "TEXT")
    text(title, 277, 17, 3.0, "TEXT")
    text("图号", 352, 17, 2.8, "TEXT")
    text(drawing_no, 383, 17, 3.0, "TEXT")
    text("设计", 317, 31, 2.8, "TEXT")
    text("审核", 352, 31, 2.8, "TEXT")
    if project:
        text(project, 35, 280, 3.2, "TEXT")
    text(title, 210, 270, 7.0, "TITLE", "CENTER")
    text(spec.get("scheme", "方案一（柔性基层方案）"), 35, 252, 4.2, "TEXT")

    x0 = float(spec.get("paper_x0", 45))
    x1 = float(spec.get("paper_x1", 235))
    ytop = float(spec.get("paper_ytop", 225))
    if not (math.isfinite(x0) and math.isfinite(x1) and math.isfinite(ytop)) or x1 <= x0:
        raise ValueError(f"路面纸面坐标必须为有效有限数且 paper_x1 > paper_x0: x0={x0}, x1={x1}, ytop={ytop}")
    raw_vex = spec.get("vertical_exaggeration")
    if raw_vex is not None:
        vex = float(raw_vex)
        if not math.isfinite(vex) or vex <= 0.0:
            raise ValueError(f"vertical_exaggeration 必须为有限正数: {raw_vex!r}")
        vscale = float(spec["paper_vscale"]) * (vex / 10.0) if "paper_vscale" in spec else (0.01 * vex)
        default_scale_note = f"注：未注明单位均为mm；竖向按放大{vex:g}倍示意，结构层厚度以标注为准。"
    else:
        vscale = float(spec.get("paper_vscale", 0.10))
        default_scale_note = "注：未注明单位均为mm；竖向按1:10放大示意，结构层厚度以标注为准。"
    if not math.isfinite(vscale) or vscale <= 0.0:
        raise ValueError(f"paper_vscale 必须为有限正数: {vscale!r}")
    label_x = float(spec.get("label_x", 252))
    dim_x = float(spec.get("dim_x", x0 - 8))
    hatch_spacing = float(spec.get("hatch_spacing", 4.0))
    if not (math.isfinite(label_x) and math.isfinite(dim_x) and math.isfinite(hatch_spacing)) or hatch_spacing <= 0.0:
        raise ValueError("label_x / dim_x / hatch_spacing 必须为有效有限正数")
    y = ytop
    total = 0.0
    last_row = math.inf
    for layer in layers:
        name = layer.get("name", "结构层")
        mat = layer.get("material", "")
        raw_th = float(layer.get("thickness", 0))
        if not math.isfinite(raw_th):
            raise ValueError(f"结构层厚度必须为有限正数(不得为NaN/Inf): {layer}")
        l_unit = str(layer.get("unit", spec.get("units", "mm"))).strip().lower()
        if l_unit == "cm":
            th = raw_th * 10.0
        elif l_unit == "m":
            th = raw_th * 1000.0
        elif l_unit == "mm":
            th = raw_th
        else:
            raise ValueError(f"unsupported pavement layer unit {l_unit!r}: {layer}")
        if not math.isfinite(th) or th <= 0:
            raise ValueError(f"结构层厚度必须大于0: {layer}")
        h = th * vscale
        y2 = y - h
        if not math.isfinite(y2) or y2 >= y:
            raise ValueError(f"结构层绘制高度超出有效范围: {layer}")
        rect(x0, y, x1, y2, "STRUCT")
        hatch_rect(x0, y, x1, y2, hatch_spacing)
        mid = (y + y2) / 2
        # Keep thin layers to scale. Spread their notes and arrow leaders,
        # preserving top-to-bottom order and the actual definition points.
        row = min(mid, last_row - 6.0)
        last_row = row
        thickness = fmt_th(th)
        text(f"{name}：{mat}，厚 {thickness}", label_x, row - 1.3, 3.0, "TEXT")
        line(x1, mid, label_x - 2, row, "TEXT")
        dim_v(dim_x, x0 if dim_x < x0 else x1, y, y2, thickness[-2:], row)
        y = y2
        total += th

    if spec.get("centerline", True):
        cx = (x0 + x1) / 2
        line(cx, ytop + 8, cx, y - 3, "CENTER")
        text("道路中心线", cx + 3, ytop + 4, 2.8, "CENTER")
    if "width" in spec and spec["width"] is not None:
        raw_width = float(spec["width"])
        w_unit = str(spec.get("width_unit", spec.get("units", "mm"))).strip().lower()
        if w_unit == "m":
            width = raw_width * 1000.0
        elif w_unit == "cm":
            width = raw_width * 10.0
        elif w_unit == "mm":
            width = raw_width
        else:
            raise ValueError(f"unsupported pavement width_unit {w_unit!r}")
    elif "width_m" in spec and spec["width_m"] is not None:
        width = float(spec["width_m"]) * 1000.0
    elif "width_cm" in spec and spec["width_cm"] is not None:
        width = float(spec["width_cm"]) * 10.0
    elif "width_mm" in spec and spec["width_mm"] is not None:
        width = float(spec["width_mm"])
    else:
        width = 10000.0
    if not math.isfinite(width) or width <= 0.0:
        raise ValueError(f"路面宽度必须大于0: {width}")
    dim_h(x0, x1, y - 10, y, "<>m（示意）")
    text(f"总厚度：{total:g}mm    路面宽度{width/1000:g}m", 45, y - 23, 3.5, "TEXT")
    text(spec.get("scale_note", default_scale_note), 45, y - 32, 3.0, "TEXT")
    for i, ann in enumerate(spec.get("annotations", [])):
        text(str(ann), 45, y - 40 - i * 7, 3.0, "TEXT")

    doc.header["$EXTMIN"] = (0, 0, 0)
    doc.header["$EXTMAX"] = (420, 297, 0)
    if "font" not in spec:
        apply_generated_style_fonts(doc, ["FANGSONG"])
    save_dxf(doc, path)
    reopened = ezdxf.readfile(path)
    auditor = reopened.audit()
    if auditor.has_errors:
        raise RuntimeError(f"DXF audit failed with {len(auditor.errors)} error(s)")
    return path


def generate_pavement_bundle(
    spec: dict[str, Any],
    output_dir: Path,
    *,
    render_lock=None,
) -> dict[str, Any]:
    """Generate audited pavement structure DXF + PNG preview + audit report."""
    output_dir = Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    dxf_path = Path(make_pavement_dxf(spec, output_dir))

    preview_dir = output_dir / "preview"
    font_map = build_auto_style_font_map(dxf_path)
    if render_lock is not None:
        with render_lock:
            prev = preview_file(dxf_path, preview_dir, font_map=font_map)
    else:
        prev = preview_file(dxf_path, preview_dir, font_map=font_map)
    png_src = preview_dir / prev["images"][0]
    png_path = output_dir / f"{dxf_path.stem}.png"
    png_path.write_bytes(png_src.read_bytes())

    reopened = ezdxf.readfile(dxf_path)
    ez_audit = reopened.audit()
    type_counts: dict[str, int] = {}
    for ent in reopened.modelspace():
        t = ent.dxftype()
        type_counts[t] = type_counts.get(t, 0) + 1

    status = "passed" if not ez_audit.has_errors else "failed"
    audit_json_path = output_dir / "audit.json"
    audit_payload = {
        "domain": "pavement",
        "drawing_time_plan": drawing_plan(reopened),
        "status": status,
        "ezdxf_audit_errors": len(ez_audit.errors),
        "entity_count": sum(type_counts.values()),
        "type_counts": type_counts,
    }
    audit_json_path.write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    artifacts = [
        {
            "name": p.name,
            "path": str(p.resolve()),
            "size": p.stat().st_size,
            "sha256": sha256_file(p),
        }
        for p in (dxf_path, png_path, audit_json_path)
    ]
    return {
        "status": status,
        "artifacts": artifacts,
        "drawing_time_plan": audit_payload["drawing_time_plan"],
        "preview_png_path": png_path,
        "audit_summary": {
            "errors": len(ez_audit.errors),
            "entity_count": sum(type_counts.values()),
            "type_counts": type_counts,
        },
    }
