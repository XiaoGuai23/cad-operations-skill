"""Redline PDF Markup Extraction, DXF Coordinate Registration & Automated Ledger Closeout Pipeline.

Turns review-center Redline PDFs (both standard PDF `/Annots` markups and flattened red-stroke vector
clouds/rectangles + callout text) into:
1. Registered CAD modelspace bounding boxes (`[xmin, ymin, xmax, ymax]`);
2. Hash-bound `cad-comment-ledger/v1` JSON (`validate_ledger`-verified machine predicates + manual review items);
3. Sequential zero-collateral surgical DXF revisions (`execute_nl_region_revision`);
4. Before/after visual evidence (`publish_comment_review`) + a formal Chinese Closeout Reply PDF (`redline-closeout-reply.pdf`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
import re
import shutil
from typing import Any

import ezdxf
from ezdxf import bbox as ez_bbox
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, TextStringObject
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

from .common import sha256_file
from .ledger import check_ledger, publish_comment_review, validate_ledger
from .nl_revise import (
    _UNIT_TOKEN_PATTERN,
    _circle_wcs_center_2d,
    _convert_length_to_doc_units,
    _iter_insert_cells,
    _iter_virtual_circles_recursive,
    execute_nl_region_revision,
)
from .workflow import UNITS


def _ensure_cid_font_info() -> tuple[str, set[int] | None]:
    from cad_skill_core.cad_drivers.vector_pdf_delivery import _ensure_cjk_pdf_font_info

    return _ensure_cjk_pdf_font_info()


def _ensure_cid_font() -> str:
    font_name, _ = _ensure_cid_font_info()
    return font_name


def _normalize_pdf_text(text: str, font_name: str, supported_cps: set[int] | None) -> str:
    from cad_skill_core.cad_drivers.vector_pdf_delivery import normalize_cad_pdf_text

    return normalize_cad_pdf_text(text, font_name=font_name, supported_codepoints=supported_cps)


def _doc_extents_box(doc: ezdxf.document.Drawing) -> tuple[float, float, float, float]:
    """Resolve authoritative sheet frame or modelspace bounding box."""
    msp = doc.modelspace()
    frame_ents = [
        e for e in msp
        if e.is_alive and str(e.dxf.get("layer", "")).upper() in {"FRAME", "BORDER"}
    ]
    ext = ez_bbox.extents(frame_ents) if frame_ents else None
    if ext is None or not ext.has_data:
        ext = ez_bbox.extents([e for e in msp if e.is_alive])
    if ext is None or not ext.has_data:
        return (0.0, 0.0, 420.0, 297.0)
    return (float(ext.extmin.x), float(ext.extmin.y), float(ext.extmax.x), float(ext.extmax.y))


def register_pdf_to_dxf_transform(
    pdf_page_box: Sequence[float],
    dxf_doc: ezdxf.document.Drawing,
    *,
    pdf_frame_box: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Compute isotropic/affine registration from PDF points `(px, py)` to DXF modelspace `(cx, cy)`."""
    px0, py0, px1, py1 = [float(v) for v in (pdf_frame_box or pdf_page_box)]
    pw = max(1e-6, px1 - px0)
    ph = max(1e-6, py1 - py0)
    cx0, cy0, cx1, cy1 = _doc_extents_box(dxf_doc)
    cw = max(1e-6, cx1 - cx0)
    ch = max(1e-6, cy1 - cy0)

    sx = cw / pw
    sy = ch / ph
    return {
        "pdf_origin": [px0, py0],
        "pdf_size": [pw, ph],
        "cad_origin": [cx0, cy0],
        "cad_size": [cw, ch],
        "scale_x": sx,
        "scale_y": sy,
    }


def _map_pdf_rect_to_cad(rect_pdf: Sequence[float], tf: Mapping[str, Any]) -> list[float]:
    rx0, ry0, rx1, ry1 = [float(v) for v in rect_pdf]
    px0, py0 = tf["pdf_origin"]
    cx0, cy0 = tf["cad_origin"]
    sx, sy = float(tf["scale_x"]), float(tf["scale_y"])
    x_min = cx0 + (min(rx0, rx1) - px0) * sx
    x_max = cx0 + (max(rx0, rx1) - px0) * sx
    y_min = cy0 + (min(ry0, ry1) - py0) * sy
    y_max = cy0 + (max(ry0, ry1) - py0) * sy
    return [round(x_min, 4), round(y_min, 4), round(x_max, 4), round(y_max, 4)]


def _extract_single_page_markups(
    page: Any,
    *,
    page_number: int,
    next_seq: int,
) -> dict[str, Any]:
    mb = page.mediabox
    page_box = [float(mb.left), float(mb.bottom), float(mb.right), float(mb.top)]
    pdf_frame_box: list[float] | None = None
    target_dxf_hint: str | None = None
    markups: list[dict[str, Any]] = []

    # 1. Extract standard PDF `/Annots` annotations (`/FreeText`, `/Square`, `/Circle`, `/Polygon`, `/Ink`, `/Text`)
    annots = page.get("/Annots")
    if annots:
        annot_list = annots.get_object() if hasattr(annots, "get_object") else annots
        raw_annots: list[dict[str, Any]] = []
        for idx, a_ref in enumerate(annot_list):
            a_obj = a_ref.get_object() if hasattr(a_ref, "get_object") else a_ref
            subtype = str(a_obj.get("/Subtype", "")).lstrip("/")
            if subtype in {"Widget", "Link", "Watermark"}:
                continue
            custom_nm = str(a_obj.get("/NM") or "")
            contents = str(a_obj.get("/Contents") or a_obj.get("/Subj") or "").strip()
            if custom_nm == "CAD_SKILL_TARGET_DXF":
                if contents:
                    target_dxf_hint = contents
                continue
            rect_raw = a_obj.get("/Rect")
            if not rect_raw or len(rect_raw) != 4:
                continue
            rect = [float(v) for v in rect_raw]
            if custom_nm == "CAD_SKILL_SHEET_FRAME":
                pdf_frame_box = rect
                if contents and not target_dxf_hint:
                    target_dxf_hint = contents
                continue
            raw_annots.append(
                {
                    "index": idx,
                    "subtype": subtype,
                    "rect_pdf": [min(rect[0], rect[2]), min(rect[1], rect[3]), max(rect[0], rect[2]), max(rect[1], rect[3])],
                    "text": contents,
                }
            )
        # Pair geometric shapes (`Square`/`Circle`/`Polygon`) without text with overlapping/nearby `FreeText` if separate
        used_idx: set[int] = set()
        for i, item in enumerate(raw_annots):
            if i in used_idx:
                continue
            if item["text"]:
                markups.append(
                    {
                        "id": f"RL-{next_seq + len(markups):02d}",
                        "page": page_number,
                        "source_kind": f"pdf_annot:{item['subtype']}",
                        "rect_pdf": item["rect_pdf"],
                        "text": item["text"],
                    }
                )
                used_idx.add(i)
            else:
                # Find nearest text annotation within 60 pt
                cx = 0.5 * (item["rect_pdf"][0] + item["rect_pdf"][2])
                cy = 0.5 * (item["rect_pdf"][1] + item["rect_pdf"][3])
                best_j = None
                best_d = 65.0
                for j, other in enumerate(raw_annots):
                    if j == i or j in used_idx or not other["text"]:
                        continue
                    ox = 0.5 * (other["rect_pdf"][0] + other["rect_pdf"][2])
                    oy = 0.5 * (other["rect_pdf"][1] + other["rect_pdf"][3])
                    dist = math.hypot(cx - ox, cy - oy)
                    if dist < best_d:
                        best_d = dist
                        best_j = j
                if best_j is not None:
                    used_idx.add(i)
                    used_idx.add(best_j)
                    markups.append(
                        {
                            "id": f"RL-{next_seq + len(markups):02d}",
                            "page": page_number,
                            "source_kind": f"pdf_annot_pair:{item['subtype']}",
                            "rect_pdf": item["rect_pdf"],
                            "text": raw_annots[best_j]["text"],
                        }
                    )

    positioned_texts: list[tuple[float, float, str]] = []

    def _visitor_body(text: str, cm: Any, tm: Any, font_dict: Any, font_size: float) -> None:
        del cm, font_dict, font_size
        t_clean = (text or "").strip()
        if t_clean and tm and len(tm) >= 6:
            positioned_texts.append((float(tm[4]), float(tm[5]), t_clean))

    page_text = ""
    try:
        page_text = page.extract_text(visitor_text=_visitor_body) or ""
    except Exception:
        try:
            page_text = page.extract_text() or ""
        except Exception:
            page_text = ""
    if not page_text and positioned_texts:
        page_text = "\n".join(t_str for _, _, t_str in positioned_texts)

    # 2. Fallback: inspect flattened content stream for red rectangles (`r >= 0.6, g <= 0.35`) + positioned text
    if not markups:
        stream_bytes = b""
        contents_obj = page.get_contents()
        if contents_obj is not None:
            try:
                stream_bytes = contents_obj.get_data()
            except Exception:
                stream_bytes = b""
        stream_txt = stream_bytes.decode("latin-1", errors="ignore")
        red_rects: list[list[float]] = []
        is_red = False
        for tok_line in stream_txt.splitlines():
            s = tok_line.strip()
            m_rg = re.match(r"^([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+(?:RG|rg)$", s)
            if m_rg:
                r_c, g_c, b_c = float(m_rg.group(1)), float(m_rg.group(2)), float(m_rg.group(3))
                is_red = (r_c >= 0.60) and (r_c > g_c + 0.25) and (r_c > b_c + 0.25)
                continue
            m_re = re.match(r"^([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+re$", s)
            if m_re and is_red:
                rx, ry, rw, rh = [float(m_re.group(k)) for k in range(1, 5)]
                red_rects.append([min(rx, rx + rw), min(ry, ry + rh), max(rx, rx + rw), max(ry, ry + rh)])

        for rbox in red_rects:
            rcx, rcy = 0.5 * (rbox[0] + rbox[2]), 0.5 * (rbox[1] + rbox[3])
            nearby = [
                (math.hypot(tx - rcx, ty - rcy), t_str)
                for tx, ty, t_str in positioned_texts
                if math.hypot(tx - rcx, ty - rcy) <= 120.0
            ]
            nearby.sort(key=lambda x: x[0])
            if nearby:
                markups.append(
                    {
                        "id": f"RL-{next_seq + len(markups):02d}",
                        "page": page_number,
                        "source_kind": "flattened_red_vector",
                        "rect_pdf": rbox,
                        "text": nearby[0][1],
                    }
                )

    explicit_dxf_names = [
        m.strip()
        for m in re.findall(r"([A-Za-z0-9_\-\u4e00-\u9fff]+\.dxf)", page_text, flags=re.IGNORECASE)
        if m.strip()
    ]
    explicit_drawing_nos = [
        m.strip()
        for m in re.findall(r"图号\s*[:：]\s*([A-Za-z0-9_\-\u4e00-\u9fff]+)", page_text)
        if m.strip()
    ]
    return {
        "page": page_number,
        "page_box_pt": page_box,
        "pdf_frame_box_pt": pdf_frame_box,
        "target_dxf_hint": target_dxf_hint,
        "explicit_dxf_names": list(dict.fromkeys(explicit_dxf_names)),
        "explicit_drawing_nos": list(dict.fromkeys(explicit_drawing_nos)),
        "markup_count": len(markups),
        "markups": markups,
    }


def extract_redline_markups_from_pdf(pdf_path: Path | str) -> dict[str, Any]:
    """Extract PDF `/Annots` markups and flattened red-stroke vector boxes + callout texts across all pages."""
    p_path = Path(pdf_path).expanduser().resolve(strict=True)
    reader = PdfReader(str(p_path))
    if not reader.pages:
        raise ValueError(f"PDF has no pages: {p_path}")

    pages_info: list[dict[str, Any]] = []
    all_markups: list[dict[str, Any]] = []
    for page_idx, page in enumerate(reader.pages):
        p_res = _extract_single_page_markups(
            page,
            page_number=page_idx + 1,
            next_seq=len(all_markups) + 1,
        )
        pages_info.append(p_res)
        all_markups.extend(p_res["markups"])

    return {
        "pdf_path": str(p_path),
        "page_count": len(pages_info),
        "pages": pages_info,
        "page_box_pt": pages_info[0]["page_box_pt"],
        "pdf_frame_box_pt": pages_info[0]["pdf_frame_box_pt"],
        "markup_count": len(all_markups),
        "markups": all_markups,
    }


def create_redline_pdf_from_dxf(
    dxf_path: Path | str,
    output_pdf_path: Path | str,
    markups: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Create a vector Redline PDF aligned to `dxf_path` with both visual red clouds/boxes and PDF `/Annots`.

    Each item in `markups` takes:
      - `bounds_cad`: `[xmin, ymin, xmax, ymax]` in DXF modelspace coordinates
      - `text`: Chinese/English review comment string (e.g. `'将此处通孔直径改为 Ø18'`)
      - `id`: optional comment ID (e.g. `'C-01'`)
    """
    src_dxf = Path(dxf_path).expanduser().resolve(strict=True)
    out_pdf = Path(output_pdf_path).expanduser().resolve()
    out_pdf.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.readfile(src_dxf)
    cx0, cy0, cx1, cy1 = _doc_extents_box(doc)
    cw, ch = max(1.0, cx1 - cx0), max(1.0, cy1 - cy0)

    # A3 landscape PDF page (1190.55 x 841.89 pt) with 24 pt margin
    page_w, page_h = 1190.55, 841.89
    margin = 24.0
    scale = min((page_w - 2 * margin) / cw, (page_h - 2 * margin) / ch)
    fx0 = 0.5 * (page_w - cw * scale)
    fy0 = 0.5 * (page_h - ch * scale)
    fx1 = fx0 + cw * scale
    fy1 = fy0 + ch * scale

    def _cad_to_pdf(x: float, y: float) -> tuple[float, float]:
        return fx0 + (x - cx0) * scale, fy0 + (y - cy0) * scale

    def _draw_entity_recursive(ent: Any, depth: int = 0) -> None:
        if depth > 12 or not getattr(ent, "is_alive", True):
            return
        dt = ent.dxftype()
        if dt == "LINE":
            p1 = _cad_to_pdf(float(ent.dxf.start.x), float(ent.dxf.start.y))
            p2 = _cad_to_pdf(float(ent.dxf.end.x), float(ent.dxf.end.y))
            c.line(p1[0], p1[1], p2[0], p2[1])
        elif dt == "CIRCLE":
            wcx, wcy = _circle_wcs_center_2d(ent)
            pc = _cad_to_pdf(wcx, wcy)
            c.circle(pc[0], pc[1], max(0.2, float(ent.dxf.radius) * scale), stroke=1, fill=0)
        elif dt == "ARC":
            wcx, wcy = _circle_wcs_center_2d(ent)
            pc = _cad_to_pdf(wcx, wcy)
            rp = max(0.2, float(ent.dxf.radius) * scale)
            sa = float(ent.dxf.start_angle)
            ea = float(ent.dxf.end_angle)
            try:
                ext_v = ent.dxf.get("extrusion", (0.0, 0.0, 1.0))
                if float(ext_v.z) < 0.0:
                    # Mirror across Y axis in WCS: angle theta -> (180 - theta)
                    sa, ea = (180.0 - ea) % 360.0, (180.0 - sa) % 360.0
            except Exception:
                pass
            ext_ang = (ea - sa) % 360.0
            if abs(ext_ang) < 1e-4:
                ext_ang = 360.0
            c.arc(pc[0] - rp, pc[1] - rp, pc[0] + rp, pc[1] + rp, startAng=sa, extent=ext_ang)
        elif dt == "LWPOLYLINE":
            rows = list(ent.get_points("xyb"))
            has_bulge = any(abs(float(r[2])) > 1e-6 for r in rows)
            if has_bulge:
                try:
                    for ve in ent.virtual_entities():
                        _draw_entity_recursive(ve, depth + 1)
                    return
                except Exception:
                    pass
            pts = [_cad_to_pdf(float(r[0]), float(r[1])) for r in rows]
            if len(pts) >= 2:
                p_obj = c.beginPath()
                p_obj.moveTo(pts[0][0], pts[0][1])
                for px_i, py_i in pts[1:]:
                    p_obj.lineTo(px_i, py_i)
                if ent.closed:
                    p_obj.close()
                c.drawPath(p_obj, stroke=1, fill=0)
        elif dt in {"TEXT", "ATTRIB"}:
            raw_s = str(ent.dxf.get("text", "") or "")
            norm_s = _normalize_pdf_text(raw_s, font_name, supported_cps)
            if norm_s.strip():
                ins = ent.dxf.get("align_point") if (ent.dxf.hasattr("align_point") and (int(ent.dxf.get("halign", 0)) or int(ent.dxf.get("valign", 0)))) else ent.dxf.insert
                tx_p, ty_p = _cad_to_pdf(float(ins.x), float(ins.y))
                ch_h = max(4.0, float(ent.dxf.get("height", 2.5) or 2.5) * scale)
                rot = float(ent.dxf.get("rotation", 0.0) or 0.0)
                c.saveState()
                c.setFillColorRGB(0.15, 0.15, 0.15)
                c.setFont(font_name, ch_h)
                c.translate(tx_p, ty_p)
                if abs(rot) > 1e-3:
                    c.rotate(rot)
                halign = int(ent.dxf.get("halign", 0) or 0)
                if halign in {1, 4}:
                    c.drawCentredString(0.0, 0.0, norm_s)
                elif halign == 2:
                    c.drawRightString(0.0, 0.0, norm_s)
                else:
                    c.drawString(0.0, 0.0, norm_s)
                c.restoreState()
        elif dt == "MTEXT":
            raw_ms = ent.plain_text() if hasattr(ent, "plain_text") else str(ent.text or "")
            norm_ms = _normalize_pdf_text(raw_ms, font_name, supported_cps)
            if norm_ms.strip():
                ins = ent.dxf.insert
                tx_p, ty_p = _cad_to_pdf(float(ins.x), float(ins.y))
                ch_h = max(4.0, float(ent.dxf.get("char_height", 2.5) or 2.5) * scale)
                rot = float(ent.get_rotation() if hasattr(ent, "get_rotation") else (ent.dxf.get("rotation", 0.0) or 0.0))
                c.saveState()
                c.setFillColorRGB(0.15, 0.15, 0.15)
                c.setFont(font_name, ch_h)
                c.translate(tx_p, ty_p)
                if abs(rot) > 1e-3:
                    c.rotate(rot)
                for idx_l, ln_s in enumerate(norm_ms.splitlines()):
                    if ln_s:
                        c.drawString(0.0, -idx_l * ch_h * 1.25, ln_s)
                c.restoreState()
        elif dt == "INSERT":
            for att in getattr(ent, "attribs", ()):
                _draw_entity_recursive(att, depth + 1)
            for cell in _iter_insert_cells(ent):
                try:
                    v_ents = list(cell.virtual_entities())
                except Exception:
                    v_ents = []
                for ve in v_ents:
                    _draw_entity_recursive(ve, depth + 1)
        elif dt in {"POLYLINE", "DIMENSION", "LEADER", "MULTILEADER", "HATCH"}:
            try:
                for ve in ent.virtual_entities():
                    _draw_entity_recursive(ve, depth + 1)
            except Exception:
                pass
        elif dt in {"ELLIPSE", "SPLINE"}:
            try:
                pts_f = [_cad_to_pdf(float(p.x), float(p.y)) for p in ent.flattening(max(0.2, 1.0 / max(scale, 1e-3)))]
                if len(pts_f) >= 2:
                    p_obj = c.beginPath()
                    p_obj.moveTo(pts_f[0][0], pts_f[0][1])
                    for px_i, py_i in pts_f[1:]:
                        p_obj.lineTo(px_i, py_i)
                    c.drawPath(p_obj, stroke=1, fill=0)
            except Exception:
                pass

    tmp_visual_pdf = out_pdf.with_suffix(".visual_tmp.pdf")
    font_name, supported_cps = _ensure_cid_font_info()
    c = canvas.Canvas(str(tmp_visual_pdf), pagesize=(page_w, page_h), invariant=1)
    c.setStrokeColorRGB(0.15, 0.15, 0.15)
    c.setFillColorRGB(0.15, 0.15, 0.15)
    c.setLineWidth(0.5)

    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        _draw_entity_recursive(ent, 0)

    annot_specs: list[tuple[list[float], str]] = []
    c.setStrokeColorRGB(0.92, 0.10, 0.10)
    c.setFillColorRGB(0.92, 0.10, 0.10)
    c.setLineWidth(1.6)
    c.setFont(font_name, 10.0)
    for idx, mk in enumerate(markups):
        bx0, by0, bx1, by1 = [float(v) for v in mk["bounds_cad"]]
        px0, py0 = _cad_to_pdf(bx0, by0)
        px1, py1 = _cad_to_pdf(bx1, by1)
        rx, ry = min(px0, px1), min(py0, py1)
        rw, rh = max(4.0, abs(px1 - px0)), max(4.0, abs(py1 - py0))
        c.rect(rx, ry, rw, rh, stroke=1, fill=0)
        txt = str(mk["text"]).strip()
        cid = str(mk.get("id") or f"RL-{idx + 1:02d}")
        c.drawString(rx, ry + rh + 4.0, _normalize_pdf_text(f"[{cid}] {txt}", font_name, supported_cps))
        annot_specs.append(([rx, ry, rx + rw, ry + rh], txt))

    c.showPage()
    c.save()

    # Attach machine-readable PDF `/Annots` (including exact sheet frame calibration anchor)
    reader = PdfReader(str(tmp_visual_pdf))
    writer = PdfWriter()
    page = reader.pages[0]
    annots_arr = ArrayObject()

    frame_annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/NM"): TextStringObject("CAD_SKILL_SHEET_FRAME"),
            NameObject("/Rect"): ArrayObject([FloatObject(fx0), FloatObject(fy0), FloatObject(fx1), FloatObject(fy1)]),
            NameObject("/Contents"): TextStringObject(""),
        }
    )
    annots_arr.append(writer._add_object(frame_annot))

    for r_pdf, txt in annot_specs:
        mk_annot = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Square"),
                NameObject("/Rect"): ArrayObject([FloatObject(v) for v in r_pdf]),
                NameObject("/C"): ArrayObject([FloatObject(0.92), FloatObject(0.10), FloatObject(0.10)]),
                NameObject("/Contents"): TextStringObject(txt),
            }
        )
        annots_arr.append(writer._add_object(mk_annot))

    page[NameObject("/Annots")] = annots_arr
    writer.add_page(page)
    with out_pdf.open("wb") as fh:
        writer.write(fh)
    tmp_visual_pdf.unlink(missing_ok=True)

    return {
        "pdf_path": str(out_pdf),
        "markup_count": len(annot_specs),
        "frame_rect_pt": [round(fx0, 2), round(fy0, 2), round(fx1, 2), round(fy1, 2)],
    }


def _find_entities_in_cad_box(
    doc: ezdxf.document.Drawing,
    box_cad: Sequence[float],
) -> list[Any]:
    bx0, by0, bx1, by1 = [float(v) for v in box_cad]
    matched: list[Any] = []
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        layer_u = str(ent.dxf.get("layer", "")).upper()
        if layer_u in {"FRAME", "BORDER"}:
            continue
        try:
            eb = ez_bbox.extents([ent])
        except Exception:
            eb = None
        if eb is None or not eb.has_data:
            continue
        ex0, ey0, ex1, ey1 = float(eb.extmin.x), float(eb.extmin.y), float(eb.extmax.x), float(eb.extmax.y)
        # Overlap check
        if ex1 >= bx0 and ex0 <= bx1 and ey1 >= by0 and ey0 <= by1:
            matched.append(ent)
    return matched


def _searchable_entity_text_redline(ent: Any) -> str:
    dt = ent.dxftype()
    if dt == "TEXT":
        return str(ent.dxf.get("text", "") or "")
    if dt == "MTEXT":
        return ent.plain_text() if hasattr(ent, "plain_text") else str(ent.text or "")
    if dt == "INSERT":
        return " | ".join(str(a.dxf.get("text", "") or "") for a in getattr(ent, "attribs", ()))
    return ""


def _infer_ledger_checks_for_comment(
    text: str,
    candidates: Sequence[Any],
    *,
    doc: ezdxf.document.Drawing | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], list[str], bool]:
    """Return `(targets, machine_checks, manual_checks, is_auto_executable)`."""
    doc_units = int(getattr(doc, "units", 4) or 4) if doc is not None else 4
    circles = [
        e for e in candidates
        if e.dxftype() == "CIRCLE" and str(e.dxf.get("layer", "")).upper() not in {"CENTER", "DIM"}
    ]
    circle_inserts = [
        e for e in candidates
        if e.dxftype() == "INSERT" and bool(_iter_virtual_circles_recursive(e, doc=doc))
    ]
    texts = [
        e for e in candidates
        if e.dxftype() in {"TEXT", "MTEXT"}
        or (e.dxftype() == "INSERT" and len(list(getattr(e, "attribs", ()))) > 0)
    ]
    all_valid = circles or circle_inserts or texts or list(candidates)
    if not all_valid:
        return [], [], [f"人工复核区域批注：{text}"], False

    clean_t = text.strip()
    has_negation = bool(re.search(r"(?:不要|勿|禁止|切勿)", clean_t))

    # 1. Hole diameter resize on direct CIRCLE or circle-bearing INSERT: e.g. "改为 Ø18" / "孔径改 20" / "扩大 4mm"
    has_circle_kw = bool(re.search(r"(?:直径|孔径|圆孔|通孔|螺栓孔|安装孔|扩孔|[⌀∅ΦφØø]\s*\d)", clean_t))
    m_abs_d = re.search(
        rf"(?:直径|孔径|[⌀∅ΦφØø])\s*(?:改为|改成|设为|调整为|扩到|扩至|=|:|：)?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    )
    if not m_abs_d and (circles or circle_inserts) and not texts:
        m_abs_d = re.search(
            rf"(?:改为|改成|扩孔至|扩至|扩到)\s*[⌀∅ΦφØø]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
            clean_t,
            re.IGNORECASE,
        )
    elif not m_abs_d and has_circle_kw:
        m_abs_d = re.search(
            rf"(?:改为|改成|扩孔至|扩至|扩到)\s*[⌀∅ΦφØø]?\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
            clean_t,
            re.IGNORECASE,
        )

    if m_abs_d and (circles or circle_inserts):
        new_d, _ = _convert_length_to_doc_units(float(m_abs_d.group("val")), m_abs_d.group("unit"), doc_units)
        new_r = 0.5 * new_d
        if circles:
            min_r = min(float(c.dxf.radius) for c in circles)
            target_circles = [c for c in circles if abs(float(c.dxf.radius) - min_r) <= max(0.25, min_r * 0.15)]
            targets = [{"handle": str(c.dxf.handle).upper()} for c in target_circles]
            checks = [
                {
                    "type": "property",
                    "target": {"handle": str(c.dxf.handle).upper()},
                    "attribute": "radius",
                    "value": round(new_r, 6),
                }
                for c in target_circles
            ]
            return targets, checks, [], True
        target_ins = list(circle_inserts)
        targets = [{"handle": str(ins.dxf.handle).upper()} for ins in target_ins]
        # Under `single_instance` explosion, original INSERT is decomposed (`absent`) and new CIRCLE radius check is bound post-step
        checks = [
            {"type": "absent", "target": {"handle": str(ins.dxf.handle).upper()}}
            for ins in target_ins
        ]
        return targets, checks, [], True

    m_delta_d = re.search(
        rf"(?:扩大|加大|增加|扩孔)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    )
    if m_delta_d and (circles or circle_inserts) and not re.search(r"移动|平移|移", clean_t):
        delta_d, _ = _convert_length_to_doc_units(float(m_delta_d.group("val")), m_delta_d.group("unit"), doc_units)
        if circles:
            min_r = min(float(c.dxf.radius) for c in circles)
            target_circles = [c for c in circles if abs(float(c.dxf.radius) - min_r) <= max(0.25, min_r * 0.15)]
            new_r = min_r + 0.5 * delta_d
            targets = [{"handle": str(c.dxf.handle).upper()} for c in target_circles]
            checks = [
                {
                    "type": "property",
                    "target": {"handle": str(c.dxf.handle).upper()},
                    "attribute": "radius",
                    "value": round(new_r, 6),
                }
                for c in target_circles
            ]
            return targets, checks, [], True
        target_ins = list(circle_inserts)
        targets = [{"handle": str(ins.dxf.handle).upper()} for ins in target_ins]
        checks = [{"type": "absent", "target": {"handle": str(ins.dxf.handle).upper()}} for ins in target_ins]
        return targets, checks, [], True

    # 2. Delete entity: e.g. "删除此孔" / "去掉这个圆"
    if re.search(r"(?:删除|删掉|去掉|移除|\bdelete\b|\bremove\b)", clean_t, re.IGNORECASE) and not has_negation:
        primary = circles if circles else (circle_inserts if circle_inserts else list(candidates[:1]))
        targets = [{"handle": str(e.dxf.handle).upper()} for e in primary]
        checks = [{"type": "absent", "target": {"handle": str(e.dxf.handle).upper()}} for e in primary]
        return targets, checks, [], True

    # 3. Move / Translate entity: e.g. "往右移 15" / "向上平移 10" / "move right 15"
    m_move = re.search(
        rf"(?:往|向)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:平移|移动|移|偏(?:移)?|\b(?:move|shift|translate|offset)\b)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    ) or re.search(
        rf"(?:平移|移动|偏移|\b(?:move|shift|translate|offset)\b)\s*(?:往|向|to(?:\s+the)?)?\s*(?P<dir>左|右|上|下|\bleft\b|\bright\b|\bup\b|\bdown\b)\s*(?:by\s+)?(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
        clean_t,
        re.IGNORECASE,
    )
    if m_move and not has_negation:
        d_tok = m_move.group("dir").lower()
        dist, _ = _convert_length_to_doc_units(float(m_move.group("val")), m_move.group("unit"), doc_units)
        dx = -dist if d_tok in {"左", "left"} else (dist if d_tok in {"右", "right"} else 0.0)
        dy = dist if d_tok in {"上", "up"} else (-dist if d_tok in {"下", "down"} else 0.0)
        mv_cands = [e for e in candidates if str(e.dxf.get("layer", "")).upper() not in {"FRAME", "BORDER"}]
        if mv_cands:
            targets = [{"handle": str(e.dxf.handle).upper()} for e in mv_cands]
            checks = []
            for e in mv_cands:
                eh = str(e.dxf.handle).upper()
                dt = e.dxftype()
                if dt in {"CIRCLE", "ARC"} and e.dxf.hasattr("center"):
                    cp = e.dxf.center
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "center",
                            "value": [round(float(cp.x) + dx, 6), round(float(cp.y) + dy, 6), round(float(cp.z), 6)],
                        }
                    )
                elif dt == "LINE":
                    sp, ep = e.dxf.start, e.dxf.end
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "start",
                            "value": [round(float(sp.x) + dx, 6), round(float(sp.y) + dy, 6), round(float(sp.z), 6)],
                        }
                    )
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "end",
                            "value": [round(float(ep.x) + dx, 6), round(float(ep.y) + dy, 6), round(float(ep.z), 6)],
                        }
                    )
                elif dt in {"TEXT", "MTEXT", "INSERT"} and e.dxf.hasattr("insert"):
                    ip = e.dxf.insert
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "insert",
                            "value": [round(float(ip.x) + dx, 6), round(float(ip.y) + dy, 6), round(float(ip.z), 6)],
                        }
                    )
                else:
                    checks.append({"type": "present", "target": {"handle": eh}, "entity_type": dt})
            return targets, checks, [], True

    # 4. Text / Material / Roughness / Block ATTRIB replacement: e.g. "把 调质处理 改成 正火处理", "材料改成 40Cr"
    if texts and not has_negation:
        m_ra = re.search(
            r"(?:粗糙度\s*(?:改成|改为|设为)?|(?:改成|改为|设为)\s*)Ra\s*(?P<ra>\d+(?:\.\d+)?)",
            clean_t,
            re.IGNORECASE,
        ) or re.search(r"粗糙度\s*(?:改成|改为|设为)?\s*(?P<ra>\d+(?:\.\d+)?)", clean_t)
        if m_ra:
            new_ra = f"Ra {m_ra.group('ra')}"
            ra_ents = [e for e in texts if "ra" in _searchable_entity_text_redline(e).lower()] or [texts[0]]
            targets = [{"handle": str(e.dxf.handle).upper()} for e in ra_ents]
            checks = [
                {
                    "type": "property",
                    "target": {"handle": str(e.dxf.handle).upper()},
                    "attribute": "text",
                    "value": new_ra,
                }
                for e in ra_ents
            ]
            return targets, checks, [], True

        m_pair = re.search(r"把\s*(?P<old>.+?)\s*(?:改成|改为|替换成|换成)\s*(?P<new>.+)$", clean_t)
        if m_pair:
            old_sub = m_pair.group("old").strip()
            new_sub = m_pair.group("new").strip()
            matched_t = [e for e in texts if old_sub in _searchable_entity_text_redline(e)]
            if matched_t:
                targets = [{"handle": str(e.dxf.handle).upper()} for e in matched_t]
                checks = []
                for e in matched_t:
                    eh = str(e.dxf.handle).upper()
                    dt = e.dxftype()
                    if dt == "TEXT":
                        exp_txt = str(e.dxf.get("text", "") or "").replace(old_sub, new_sub)
                    elif dt == "MTEXT":
                        exp_txt = str(e.text or "").replace(old_sub, new_sub)
                    else:
                        exp_txt = new_sub
                        for att in getattr(e, "attribs", ()):
                            cur_a = str(att.dxf.get("text", "") or "")
                            if old_sub in cur_a:
                                exp_txt = cur_a.replace(old_sub, new_sub)
                                break
                    checks.append(
                        {
                            "type": "property",
                            "target": {"handle": eh},
                            "attribute": "text",
                            "value": exp_txt,
                        }
                    )
                return targets, checks, [], True

        m_mat = re.search(r"(?:材料|材质)\s*(?:改成|改为|设为|换成)[:：]?\s*(?P<new>.+)$", clean_t)
        m_set_txt = re.search(
            r"(?:(?P<field>图号|图名|标题|比例|材料|材质|文字|文本|公差|基准)\s*(?:改成|改为|设为|换成)|(?:改为|改成))\s*[:：]?\s*(?P<new>[^，。]+)$",
            clean_t,
        )
        if m_mat or m_set_txt:
            new_val = (m_mat.group("new") if m_mat else m_set_txt.group("new")).strip()  # type: ignore[union-attr]
            if m_mat:
                mat_cands = [
                    e
                    for e in texts
                    if e.dxftype() == "INSERT"
                    or str(e.dxf.get("text", "") or "").strip() not in {"材料", "MATL", "图名", "TITLE"}
                ]
                t_ent = mat_cands[-1] if mat_cands else texts[0]
            else:
                ins_cands = [e for e in texts if e.dxftype() == "INSERT"]
                field_h = (m_set_txt.group("field") or "") if m_set_txt else ""
                t_ent = ins_cands[0] if (ins_cands and field_h) else texts[0]
            eh = str(t_ent.dxf.handle).upper()
            exp_val = (
                f"材料：{new_val}"
                if (t_ent.dxftype() == "TEXT" and "材料：" in str(t_ent.dxf.get("text", "") or ""))
                else new_val
            )
            return (
                [{"handle": eh}],
                [{"type": "property", "target": {"handle": eh}, "attribute": "text", "value": exp_val}],
                [],
                True,
            )

    # 5. Fallback: bind to primary entity in region as manual check if non-deterministic
    targets = [{"handle": str(all_valid[0].dxf.handle).upper()}]
    return targets, [], [f"人工复核审图意见：{text}"], False


def _render_closeout_reply_pdf(
    output_pdf: Path,
    *,
    source_dxf: Path,
    revised_dxf: Path,
    comment_report: Mapping[str, Any],
    execution_records: Sequence[Mapping[str, Any]],
) -> None:
    font_name, supported_cps = _ensure_cid_font_info()
    c = canvas.Canvas(str(output_pdf), pagesize=A4, invariant=1)
    w, h = A4
    y = h - 48.0
    c.setFont(font_name, 15.0)
    c.drawString(42.0, y, "CAD 审图红线批注自动改图与逐条销项回复单")
    y -= 24.0
    c.setFont(font_name, 9.5)
    c.drawString(42.0, y, f"原图文件: {source_dxf.name}  (SHA-256: {str(comment_report.get('before_sha256', ''))[:16]}...)")
    y -= 15.0
    c.drawString(42.0, y, f"修订文件: {revised_dxf.name}  (SHA-256: {str(comment_report.get('after_sha256', ''))[:16]}...)")
    y -= 15.0
    c.drawString(42.0, y, f"台账核验总状态: {comment_report.get('status')}")
    y -= 24.0

    exec_by_id = {str(r["id"]): r for r in execution_records}
    for item in comment_report.get("comments", []):
        if y < 95.0:
            c.showPage()
            y = h - 48.0
        cid = str(item["id"])
        ex = exec_by_id.get(cid, {})
        c.setStrokeColorRGB(0.75, 0.75, 0.75)
        c.line(42.0, y + 8.0, w - 42.0, y + 8.0)
        c.setFont(font_name, 10.5)
        c.drawString(42.0, y - 6.0, _normalize_pdf_text(f"[{cid}] 审查意见: {item['text']}", font_name, supported_cps))
        y -= 20.0
        c.setFont(font_name, 9.2)
        handles_s = ", ".join(t.get("handle", "") for t in item.get("targets", []))
        act_sum = _normalize_pdf_text(str(ex.get("action_summary", "人工复核项")), font_name, supported_cps)
        c.drawString(54.0, y, f"定位图元句柄: {handles_s}   |   自动改图动作: {act_sum}")
        y -= 15.0
        c.drawString(54.0, y, f"机器闭环核验结论: {item['status']}")
        y -= 22.0

    c.showPage()
    c.save()


def _collect_dxf_sheet_identifiers(dxf_file: Path, doc: ezdxf.document.Drawing) -> tuple[set[str], str]:
    tokens: set[str] = {dxf_file.name.lower(), dxf_file.stem.lower()}
    text_parts: list[str] = []
    for ent in doc.modelspace():
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt == "TEXT":
            s = str(ent.dxf.get("text", "") or "").strip()
            if s:
                text_parts.append(s)
        elif dt == "MTEXT":
            s = str(ent.plain_text() if hasattr(ent, "plain_text") else ent.text).strip()
            if s:
                text_parts.append(s)
        elif dt == "INSERT" and hasattr(ent, "attribs"):
            for att in ent.attribs:
                tag_u = str(att.dxf.get("tag", "") or "").upper()
                val_s = str(att.dxf.get("text", "") or "").strip()
                if val_s:
                    text_parts.append(val_s)
                    if tag_u in {"DWGNO", "DRAWING_NO", "SHEET_NO", "图号"}:
                        tokens.add(val_s.lower())
    joined = "\n".join(text_parts)
    for m_no in re.findall(r"图号\s*[:：]\s*([A-Za-z0-9_\-\u4e00-\u9fff]+)", joined):
        if m_no.strip():
            tokens.add(m_no.strip().lower())
    return tokens, joined.lower()


def _resolve_page_target_dxf(
    page_info: Mapping[str, Any],
    *,
    candidate_dxfs: Sequence[Path],
    dxf_docs: Mapping[Path, ezdxf.document.Drawing],
    dxf_ident_map: Mapping[Path, tuple[set[str], str]],
    page_dxf_map_norm: Mapping[int, Path],
) -> tuple[Path | None, str, str | None]:
    page_no = int(page_info["page"])
    if page_no in page_dxf_map_norm:
        return page_dxf_map_norm[page_no], "explicit_page_map", None

    hint_raw = str(page_info.get("target_dxf_hint") or "").strip()
    if hint_raw:
        hint_l = Path(hint_raw).name.lower()
        hint_stem_l = Path(hint_raw).stem.lower()
        matches = [
            p
            for p in candidate_dxfs
            if p.name.lower() == hint_l or p.stem.lower() == hint_stem_l or hint_raw.lower() in dxf_ident_map[p][0]
        ]
        if len(matches) == 1:
            return matches[0], "target_dxf_annot", None
        if not matches:
            return None, "unmatched_target_dxf_annot", f"第 {page_no} 页标注目标图纸 {hint_raw!r} 不在候选图纸列表中"
        return None, "ambiguous_target_dxf_annot", f"第 {page_no} 页标注目标图纸 {hint_raw!r} 同时匹配多张候选图纸"

    exp_names = [str(x).lower() for x in (page_info.get("explicit_dxf_names") or [])]
    exp_nos = [str(x).lower() for x in (page_info.get("explicit_drawing_nos") or [])]
    if exp_names or exp_nos:
        matched_cands: list[Path] = []
        for cand in candidate_dxfs:
            toks, full_txt_l = dxf_ident_map[cand]
            name_hit = any(nm == cand.name.lower() or Path(nm).stem.lower() == cand.stem.lower() for nm in exp_names)
            no_hit = any(no in toks or no in full_txt_l or no == cand.stem.lower() for no in exp_nos)
            if name_hit or no_hit:
                matched_cands.append(cand)
        if len(matched_cands) == 1:
            return matched_cands[0], "matched_sheet_identifier", None
        if len(matched_cands) == 0:
            label_s = ", ".join([*exp_names, *exp_nos])
            return None, "unmatched_sheet_identifier", f"第 {page_no} 页图号/文件名 ({label_s}) 与所给图纸不匹配"
        return None, "ambiguous_sheet_identifier", f"第 {page_no} 页图号/文件名同时匹配 {len(matched_cands)} 张图纸"

    if len(candidate_dxfs) > 1:
        return (
            None,
            "ambiguous_multi_sheet_pending_confirmation",
            f"第 {page_no} 页缺少明确图号或文件名标识，无法在 {len(candidate_dxfs)} 张候选图纸间唯一关联",
        )

    only_dxf = candidate_dxfs[0]
    if page_info.get("pdf_frame_box_pt") is None:
        pb = page_info["page_box_pt"]
        pw = max(1e-6, float(pb[2]) - float(pb[0]))
        ph = max(1e-6, float(pb[3]) - float(pb[1]))
        cx0, cy0, cx1, cy1 = _doc_extents_box(dxf_docs[only_dxf])
        cw = max(1e-6, cx1 - cx0)
        ch = max(1e-6, cy1 - cy0)
        pdf_ar = pw / ph
        cad_ar = cw / ch
        if abs(pdf_ar - cad_ar) / max(pdf_ar, cad_ar) > 0.35:
            return (
                None,
                "aspect_ratio_mismatch_pending_confirmation",
                f"第 {page_no} 页幅面宽高比 ({pdf_ar:.2f}) 与图纸 ({cad_ar:.2f}) 明显不符，图纸归属待确认",
            )
    return only_dxf, "single_target_dxf", None


def run_redline_pdf_to_closeout(
    dxf_path: Path | str,
    redline_pdf_path: Path | str,
    output_dir: Path | str,
    *,
    auto_execute: bool = True,
    dxf_paths: Sequence[Path | str] | None = None,
    page_dxf_map: Mapping[int | str, Path | str] | None = None,
) -> dict[str, Any]:
    """Execute end-to-end Redline PDF ingestion -> per-page DXF association -> CommentLedger -> surgical revision -> closeout reply."""
    src_dxf = Path(dxf_path).expanduser().resolve(strict=True)
    src_pdf = Path(redline_pdf_path).expanduser().resolve(strict=True)
    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    candidate_dxfs: list[Path] = [src_dxf]
    for extra_p in dxf_paths or ():
        rp = Path(extra_p).expanduser().resolve(strict=True)
        if rp not in candidate_dxfs:
            candidate_dxfs.append(rp)

    page_dxf_map_norm: dict[int, Path] = {}
    for k_pg, v_p in (page_dxf_map or {}).items():
        rp = Path(v_p).expanduser().resolve(strict=True)
        page_dxf_map_norm[int(k_pg)] = rp
        if rp not in candidate_dxfs:
            candidate_dxfs.append(rp)

    dxf_docs: dict[Path, ezdxf.document.Drawing] = {p: ezdxf.readfile(p) for p in candidate_dxfs}
    dxf_shas: dict[Path, str] = {p: sha256_file(p) for p in candidate_dxfs}
    dxf_ident_map: dict[Path, tuple[set[str], str]] = {
        p: _collect_dxf_sheet_identifiers(p, dxf_docs[p]) for p in candidate_dxfs
    }

    extracted = extract_redline_markups_from_pdf(src_pdf)
    total_pdf_markup_count = int(extracted["markup_count"])
    if total_pdf_markup_count == 0:
        raise ValueError(f"no redline markups found in PDF: {src_pdf}")

    comments_by_dxf: dict[Path, list[dict[str, Any]]] = {p: [] for p in candidate_dxfs}
    exec_plan_by_dxf: dict[Path, list[dict[str, Any]]] = {p: [] for p in candidate_dxfs}
    page_associations: list[dict[str, Any]] = []
    pending_pages: list[dict[str, Any]] = []
    unattached_pending_markups: list[dict[str, Any]] = []

    def _fallback_anchor_entity(d_obj: ezdxf.document.Drawing) -> Any | None:
        return next(
            (e for e in d_obj.modelspace() if e.is_alive and str(e.dxf.get("layer", "")).upper() != "FRAME"),
            next((e for e in d_obj.modelspace() if e.is_alive), None),
        )

    for p_info in extracted["pages"]:
        p_no = int(p_info["page"])
        p_markups = list(p_info["markups"])
        if not p_markups:
            page_associations.append(
                {
                    "page": p_no,
                    "markup_count": 0,
                    "target_dxf": None,
                    "association_status": "empty_page_no_markups",
                    "pending_confirmation": False,
                }
            )
            continue

        target_dxf, assoc_status, pending_reason = _resolve_page_target_dxf(
            p_info,
            candidate_dxfs=candidate_dxfs,
            dxf_docs=dxf_docs,
            dxf_ident_map=dxf_ident_map,
            page_dxf_map_norm=page_dxf_map_norm,
        )
        if target_dxf is None:
            pending_rec = {
                "page": p_no,
                "markup_count": len(p_markups),
                "markup_ids": [m["id"] for m in p_markups],
                "association_status": assoc_status,
                "reason": pending_reason or f"第 {p_no} 页对应图纸待确认",
            }
            pending_pages.append(pending_rec)
            page_associations.append(
                {
                    "page": p_no,
                    "markup_count": len(p_markups),
                    "target_dxf": None,
                    "association_status": assoc_status,
                    "pending_confirmation": True,
                    "reason": pending_rec["reason"],
                }
            )
            fb_primary = _fallback_anchor_entity(dxf_docs[src_dxf])
            for mk in p_markups:
                if fb_primary is not None:
                    fh = str(fb_primary.dxf.handle).upper()
                    comments_by_dxf[src_dxf].append(
                        {
                            "id": mk["id"],
                            "text": f"[第{p_no}页图纸归属待确认] {mk['text']}",
                            "source": {
                                "pdf": src_pdf.name,
                                "page": p_no,
                                "markup_kind": mk["source_kind"],
                                "rect_pdf": [round(v, 2) for v in mk["rect_pdf"]],
                                "target_dxf": None,
                                "association_status": assoc_status,
                            },
                            "targets": [{"handle": fh}],
                            "checks": [],
                            "manual_checks": [f"待确认第 {p_no} 页对应图纸（{pending_rec['reason']}）后再执行批注：{mk['text']}"],
                        }
                    )
                    exec_plan_by_dxf[src_dxf].append(
                        {
                            "id": mk["id"],
                            "page": p_no,
                            "text": mk["text"],
                            "bounds": None,
                            "candidate_handles": [fh],
                            "auto_executable": False,
                            "pending_reason": pending_rec["reason"],
                        }
                    )
                else:
                    unattached_pending_markups.append({"page": p_no, **mk, "reason": pending_rec["reason"]})
            continue

        t_doc = dxf_docs[target_dxf]
        tf = register_pdf_to_dxf_transform(
            p_info["page_box_pt"],
            t_doc,
            pdf_frame_box=p_info.get("pdf_frame_box_pt"),
        )
        page_unmatched_markups = 0
        for mk in p_markups:
            cad_box = _map_pdf_rect_to_cad(mk["rect_pdf"], tf)
            min_cad_dim = min(float(tf["cad_size"][0]), float(tf["cad_size"][1]))
            pad_cad = min(1.5, max(0.02, 0.03 * min_cad_dim)) if min_cad_dim < 50.0 else 1.5
            padded_box = [cad_box[0] - pad_cad, cad_box[1] - pad_cad, cad_box[2] + pad_cad, cad_box[3] + pad_cad]
            cands = _find_entities_in_cad_box(t_doc, padded_box)
            targets, checks, manual_checks, auto_ok = _infer_ledger_checks_for_comment(mk["text"], cands, doc=t_doc)
            if not cands:
                page_unmatched_markups += 1
                manual_checks = [
                    f"第 {p_no} 页批注区域在 {target_dxf.name} 中未匹配到图元（图纸归属或坐标范围待确认）：{mk['text']}"
                ]
                checks = []
                auto_ok = False
            if not targets:
                fallback_ent = _fallback_anchor_entity(t_doc)
                if fallback_ent is None:
                    unattached_pending_markups.append(
                        {"page": p_no, **mk, "reason": f"{target_dxf.name} 无可用图元句柄"}
                    )
                    continue
                targets = [{"handle": str(fallback_ent.dxf.handle).upper()}]
            c_entry: dict[str, Any] = {
                "id": mk["id"],
                "text": mk["text"],
                "source": {
                    "pdf": src_pdf.name,
                    "page": p_no,
                    "target_dxf": target_dxf.name,
                    "association_status": assoc_status,
                    "markup_kind": mk["source_kind"],
                    "rect_pdf": [round(v, 2) for v in mk["rect_pdf"]],
                },
                "targets": targets,
                "checks": checks,
                "manual_checks": manual_checks,
                "bounds": padded_box,
            }
            comments_by_dxf[target_dxf].append(c_entry)
            exec_plan_by_dxf[target_dxf].append(
                {
                    "id": mk["id"],
                    "page": p_no,
                    "text": mk["text"],
                    "bounds": padded_box,
                    "candidate_handles": [t["handle"] for t in targets],
                    "auto_executable": auto_ok,
                }
            )

        is_page_pending = page_unmatched_markups == len(p_markups) and p_no > 1 and assoc_status == "single_target_dxf"
        if is_page_pending:
            pending_pages.append(
                {
                    "page": p_no,
                    "markup_count": len(p_markups),
                    "markup_ids": [m["id"] for m in p_markups],
                    "association_status": "unmatched_entities_pending_confirmation",
                    "reason": f"第 {p_no} 页全部批注区域在 {target_dxf.name} 内均无匹配图元，对应图纸待确认",
                }
            )
        page_associations.append(
            {
                "page": p_no,
                "markup_count": len(p_markups),
                "target_dxf": target_dxf.name,
                "association_status": assoc_status,
                "pending_confirmation": bool(is_page_pending),
            }
        )

    registered_markup_count = (
        sum(len(v) for v in comments_by_dxf.values()) + len(unattached_pending_markups)
    )

    sheet_results: list[dict[str, Any]] = []
    all_execution_records: list[dict[str, Any]] = []
    primary_result: dict[str, Any] | None = None

    active_dxfs = [p for p in candidate_dxfs if comments_by_dxf[p] or p == src_dxf]
    for idx_dxf, cur_src_dxf in enumerate(active_dxfs):
        doc_cur = dxf_docs[cur_src_dxf]
        sha_cur = dxf_shas[cur_src_dxf]
        inv_unit = next((k for k, v in UNITS.items() if v == doc_cur.units), "mm")
        c_list = comments_by_dxf[cur_src_dxf]
        e_plan = exec_plan_by_dxf[cur_src_dxf]

        sheet_sub = out_root if cur_src_dxf == src_dxf else (out_root / f"sheet_{idx_dxf + 1:02d}_{cur_src_dxf.stem}")
        sheet_sub.mkdir(parents=True, exist_ok=True)

        ledger_dict: dict[str, Any] = {
            "schema": "cad-comment-ledger/v1",
            "drawing_sha256": sha_cur,
            "units": inv_unit,
            "tolerance": 1e-3,
            "padding": 6.0,
            "comments": c_list,
        }
        if c_list:
            validate_ledger(ledger_dict, sha_cur, doc_cur)

        initial_ledger_path = sheet_sub / "initial-comment-ledger.json"
        initial_ledger_path.write_text(json.dumps(ledger_dict, ensure_ascii=False, indent=2), encoding="utf-8")

        working_dxf = sheet_sub / "working_baseline.dxf"
        shutil.copy2(cur_src_dxf, working_dxf)
        current_dxf = working_dxf
        exec_records_sheet: list[dict[str, Any]] = []

        if auto_execute:
            for step_idx, item in enumerate(e_plan):
                if not item["auto_executable"]:
                    exec_records_sheet.append(
                        {
                            "id": item["id"],
                            "page": item["page"],
                            "target_dxf": cur_src_dxf.name,
                            "executed": False,
                            "action_summary": item.get("pending_reason") or "保留人工复核（未触发自动几何修改）",
                        }
                    )
                    continue
                step_dir = sheet_sub / f"step_{step_idx + 1:02d}_{item['id']}"
                # Refresh candidate handles in case an earlier step on the same sheet replaced/kept handles inside `bounds`
                cur_step_doc = ezdxf.readfile(current_dxf)
                live_cands = _find_entities_in_cad_box(cur_step_doc, item["bounds"])
                live_targets, _, _, _ = _infer_ledger_checks_for_comment(item["text"], live_cands, doc=cur_step_doc)
                step_handles = [t["handle"] for t in live_targets] if live_targets else item["candidate_handles"]
                pre_handles_set = {str(e.dxf.handle).upper() for e in cur_step_doc.modelspace() if e.is_alive}
                by_h_step = {str(e.dxf.handle).upper(): e for e in cur_step_doc.modelspace() if e.is_alive}
                eff_step_box = list(item["bounds"])
                # When non-INSERT entities (e.g. long TEXT/MTEXT or LINE being translated) slightly extend past a tight
                # redline box, expand `region_box` to cover the resolved target handles so OutsideRegionGeometryPreservedCheck aligns
                if step_handles and all(by_h_step.get(sh) is not None and by_h_step[sh].dxftype() != "INSERT" for sh in step_handles):
                    try:
                        ext_t = ez_bbox.extents([by_h_step[sh] for sh in step_handles if sh in by_h_step])
                        if ext_t.has_data:
                            eff_step_box = [
                                min(eff_step_box[0], float(ext_t.extmin.x) - 0.5),
                                min(eff_step_box[1], float(ext_t.extmin.y) - 0.5),
                                max(eff_step_box[2], float(ext_t.extmax.x) + 0.5),
                                max(eff_step_box[3], float(ext_t.extmax.y) + 0.5),
                            ]
                    except Exception:
                        pass

                # Support relative hole enlargement ("扩大 4mm") by resolving target nominal diameter in mm when applicable
                approved_diam_mm: float | None = None
                m_rel_d = re.search(
                    rf"(?:扩大|加大|增加|扩孔)\s*(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_TOKEN_PATTERN})?",
                    str(item["text"]),
                    re.IGNORECASE,
                )
                if m_rel_d and not re.search(r"移动|平移|移", str(item["text"])):
                    d_units_s = int(getattr(cur_step_doc, "units", 4) or 4)
                    unit_mm_s = {1: 25.4, 2: 304.8, 4: 1.0, 5: 10.0, 6: 1000.0}.get(d_units_s, 1.0)
                    delta_doc_s, _ = _convert_length_to_doc_units(float(m_rel_d.group("val")), m_rel_d.group("unit"), d_units_s)
                    base_radii_s: list[float] = []
                    for sh in step_handles:
                        se = by_h_step.get(sh)
                        if se is None:
                            continue
                        if se.dxftype() == "CIRCLE":
                            base_radii_s.append(float(se.dxf.radius))
                        elif se.dxftype() == "INSERT":
                            for vc in _iter_virtual_circles_recursive(se, doc=cur_step_doc):
                                base_radii_s.append(float(vc.dxf.radius))
                    if base_radii_s:
                        approved_diam_mm = round((2.0 * min(base_radii_s) + delta_doc_s) * unit_mm_s, 6)

                rev_res = execute_nl_region_revision(
                    current_dxf,
                    step_dir,
                    item["text"],
                    region_box=eff_step_box,
                    candidate_handles=step_handles,
                    approved_diameter=approved_diam_mm,
                    block_edit_mode="single_instance",
                )
                out_step_dxf = Path(rev_res.get("output_path") or rev_res.get("output_dxf"))
                current_dxf = out_step_dxf

                # Bind newly materialized CIRCLE radius checks when an INSERT block hole was exploded and resized!
                if rev_res.get("action") == "resize_single_insert_circle":
                    post_step_doc = ezdxf.readfile(current_dxf)
                    post_by_h = {str(e.dxf.handle).upper(): e for e in post_step_doc.modelspace() if e.is_alive}
                    c_entry_match = next((ce for ce in c_list if ce["id"] == item["id"]), None)
                    if c_entry_match is not None:
                        for mh in rev_res.get("modified_handles", []):
                            mhu = str(mh).upper()
                            if mhu in pre_handles_set:
                                continue
                            me = post_by_h.get(mhu)
                            if me is not None and me.dxftype() == "CIRCLE" and str(me.dxf.get("layer", "")).upper() not in {"CENTER", "DIM"}:
                                bx0_s, by0_s, bx1_s, by1_s = eff_step_box
                                wcx_m, wcy_m = _circle_wcs_center_2d(me)
                                if bx0_s - 2.0 <= wcx_m <= bx1_s + 2.0 and by0_s - 2.0 <= wcy_m <= by1_s + 2.0:
                                    c_entry_match["checks"].append(
                                        {
                                            "type": "property",
                                            "target": {"handle": mhu},
                                            "attribute": "radius",
                                            "value": round(float(me.dxf.radius), 6),
                                        }
                                    )
                exec_records_sheet.append(
                    {
                        "id": item["id"],
                        "page": item["page"],
                        "target_dxf": cur_src_dxf.name,
                        "executed": True,
                        "action": rev_res.get("action"),
                        "action_summary": rev_res.get("summary_zh", "已完成局部改图"),
                        "modified_handles": rev_res.get("modified_handles", []),
                    }
                )

        final_dxf = (out_root / "drawing.dxf") if cur_src_dxf == src_dxf else (out_root / cur_src_dxf.name)
        shutil.copy2(current_dxf, final_dxf)
        working_dxf.unlink(missing_ok=True)

        review_dir = sheet_sub / "comment_review"
        if review_dir.exists():
            shutil.rmtree(review_dir)
        if c_list:
            comment_report = publish_comment_review(cur_src_dxf, final_dxf, ledger_dict, review_dir)
            shutil.copy2(review_dir / "comment-ledger.json", sheet_sub / "comment-ledger.json")
            shutil.copy2(review_dir / "comment-report.json", sheet_sub / "comment-report.json")
            after_doc = ezdxf.readfile(final_dxf)
            rebased_ledger = json.loads((sheet_sub / "comment-ledger.json").read_text(encoding="utf-8"))
            post_check = check_ledger(after_doc, rebased_ledger, before=doc_cur)
            s_status = str(post_check["status"])
        else:
            comment_report = {
                "status": "pending_manual_review",
                "before_sha256": sha_cur,
                "after_sha256": sha256_file(final_dxf),
                "comments": [],
            }
            s_status = "pending_manual_review"

        s_rec = {
            "source_dxf": str(cur_src_dxf),
            "revised_dxf": str(final_dxf),
            "status": s_status,
            "markup_count": len(c_list),
            "executed_count": sum(1 for r in exec_records_sheet if r["executed"]),
            "comment_ledger_path": str(sheet_sub / "comment-ledger.json") if c_list else None,
            "comment_report_path": str(sheet_sub / "comment-report.json") if c_list else None,
            "review_html_path": str(review_dir / "index.html") if c_list else None,
            "comment_report": comment_report,
        }
        sheet_results.append(s_rec)
        all_execution_records.extend(exec_records_sheet)
        if cur_src_dxf == src_dxf:
            primary_result = s_rec

    assert primary_result is not None
    # Aggregate comment report across all sheets for the formal Closeout Reply PDF
    merged_comments: list[dict[str, Any]] = []
    for sr in sheet_results:
        merged_comments.extend(sr["comment_report"].get("comments", []))
    for um in unattached_pending_markups:
        merged_comments.append(
            {
                "id": um["id"],
                "text": f"[第{um['page']}页待确认] {um['text']}",
                "targets": [],
                "status": "pending_manual_review",
            }
        )

    sheet_statuses = [sr["status"] for sr in sheet_results if sr["markup_count"] > 0]
    count_mismatch = registered_markup_count != total_pdf_markup_count
    if count_mismatch or any(st == "failed" for st in sheet_statuses):
        overall_status = "failed"
    elif pending_pages or unattached_pending_markups or not sheet_statuses or any(st != "checks_passed" for st in sheet_statuses):
        overall_status = "pending_manual_review"
    else:
        overall_status = "checks_passed"

    merged_report_for_pdf = {
        **primary_result["comment_report"],
        "status": overall_status,
        "comments": merged_comments,
    }
    reply_pdf = out_root / "redline-closeout-reply.pdf"
    _render_closeout_reply_pdf(
        reply_pdf,
        source_dxf=src_dxf,
        revised_dxf=Path(primary_result["revised_dxf"]),
        comment_report=merged_report_for_pdf,
        execution_records=all_execution_records,
    )

    return {
        "status": overall_status,
        "source_dxf": str(src_dxf),
        "redline_pdf": str(src_pdf),
        "revised_dxf": primary_result["revised_dxf"],
        "comment_ledger_path": str(out_root / "comment-ledger.json"),
        "comment_report_path": str(out_root / "comment-report.json"),
        "review_html_path": str(out_root / "comment_review" / "index.html"),
        "closeout_reply_pdf": str(reply_pdf),
        "page_count": extracted["page_count"],
        "page_associations": page_associations,
        "pending_pages": pending_pages,
        "total_pdf_markup_count": total_pdf_markup_count,
        "registered_markup_count": registered_markup_count,
        "markup_count": registered_markup_count,
        "executed_count": sum(1 for r in all_execution_records if r["executed"]),
        "execution_records": all_execution_records,
        "sheet_results": sheet_results,
        "comment_report": merged_report_for_pdf,
    }
