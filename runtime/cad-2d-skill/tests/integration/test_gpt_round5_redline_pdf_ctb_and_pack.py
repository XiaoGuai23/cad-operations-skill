"""GPT-6.2 Round 5 Remediation Integration Tests (Track 1):
1. `revision/redline_pdf.py`:
   - 80% centered external PDF print without `CAD_SKILL_SHEET_FRAME` auto-detects drawn sheet frame
     and modifies the left hole (`x=30`) to `Ø18` while preserving neighbor hole (`x=66`) at `Ø8`;
   - Frameless / uncalibrated external PDFs mark `status="pending_confirmation"` (`checks_passed=False`,
     `reason="uncalibrated_pdf_registration"`) and never blindly mutate geometry unless calibrated;
   - Hybrid same-page native `/Annots` + flattened vector red boxes/circles (`re`, `m`/`l`/`h`, Bézier `c`,
     `RG`/`K` colors, `q`/`Q` + `cm` transforms, `cm @ tm` text placement) + non-stealing bipartite label pairing;
   - Unlabeled / unparseable / ambiguous-multi-hole red boxes surface `status="pending_confirmation"`;
   - Independent final-artifact & neighbor verification re-reads disk DXF.
2. `cad_drivers/vector_pdf_delivery.py`:
   - Entity-level effective ACI (`color=1` vs `color=5` on layer `"0"`), TrueColor (`group 420`),
     entity lineweight (`0.05 mm` ultra-fine floor `>= 0.05 pt`), and entity linetype (`HIDDEN`/`CENTER`);
   - Stateful PDF content-stream readback (`verify_pdf_ctb_plot_styles`) catches missing CTB RGB / `w` pens.
3. `standards/enterprise_pack.py`:
   - Frameless DXFs preserve 100% of user geometry/text (`"G1/4"`, `"0"`/`"THIN"` lines) with
     `removed_legacy_entities == 0`, flagging `FRAMELESS_TITLE_BLOCK_OVERLAP` (`passed=False`, `status="failed"`)
     on overlap while allowing clean idempotent framing when non-overlapping;
   - Framed DXFs with an `INSERT` title block preserve `"0"`-layer part lines in the corner when no loose
     title-block grid/caption evidence exists.
"""

from __future__ import annotations

import json
from math import isclose
from pathlib import Path

import ezdxf
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject, StreamObject, TextStringObject
import pytest
from reportlab.pdfgen import canvas as rl_canvas

from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    MM_TO_PT,
    _extract_pdf_page_painted_styles,
    export_dxf_vector_pdf_with_ctb,
    run_opensource_vector_delivery_verification,
    verify_pdf_ctb_plot_styles,
)
from cad_skill_core.revision.redline_pdf import (
    closeout_redline_pdf,
    create_redline_pdf_from_dxf,
    extract_redline_markups_from_pdf,
    register_pdf_to_dxf_transform,
    run_redline_pdf_to_closeout,
)
from cad_skill_core.standards.enterprise_pack import (
    apply_enterprise_pack,
    apply_enterprise_pack_to_dxf,
    audit_against_enterprise_pack,
    create_enterprise_pack,
)


def _make_a3_two_hole_dxf(path: Path, *, with_frame: bool = True) -> tuple[Path, str, str]:
    """Create A3 DXF (`420 x 297 mm`) with two `Ø8` (`R=4`) holes at `x=30` and `x=66`, `y=150`."""
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    for lyr in ("FRAME", "OUTLINE", "THIN", "TEXT"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    if with_frame:
        msp.add_lwpolyline(
            [(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0)],
            close=True,
            dxfattribs={"layer": "FRAME"},
        )
    msp.add_lwpolyline(
        [(15.0, 120.0), (95.0, 120.0), (95.0, 180.0), (15.0, 180.0)],
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    c_left = msp.add_circle((30.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"})
    c_right = msp.add_circle((66.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(path)
    return path, str(c_left.dxf.handle).upper(), str(c_right.dxf.handle).upper()


# ==============================================================================
# 1. Redline PDF 80% Centered Registration, Uncalibrated Guard & Hybrid Markups
# ==============================================================================


@pytest.mark.parametrize("frame_draw_mode", ["re_rect", "closed_mlh_path", "four_lines"])
def test_bug1a_80pct_centered_external_pdf_modifies_left_hole_and_preserves_right_hole(
    tmp_path: Path,
    frame_draw_mode: str,
) -> None:
    """80% centered print without `CAD_SKILL_SHEET_FRAME` detects drawn sheet border and edits `x=30` (`Ø18`), keeping `x=66` (`Ø8`)."""
    dxf_path, h_left, h_right = _make_a3_two_hole_dxf(tmp_path / f"a3_plate_{frame_draw_mode}.dxf", with_frame=True)

    page_w = 420.0 * MM_TO_PT
    page_h = 297.0 * MM_TO_PT
    scale_80 = 0.80 * MM_TO_PT
    off_x = 0.10 * page_w  # 80% centered -> 10% margin on each side (~119.055 pt = 42 mm!)
    off_y = 0.10 * page_h

    raw_pdf = tmp_path / f"printed_80pct_{frame_draw_mode}_raw.pdf"
    c = rl_canvas.Canvas(str(raw_pdf), pagesize=(page_w, page_h), invariant=1)
    # Apply `q` + `cm` 80% centered transform for the printed drawing (NO custom `/NM` metadata!)
    c.saveState()
    c.transform(scale_80, 0.0, 0.0, scale_80, off_x, off_y)
    c.setStrokeColorRGB(0.10, 0.10, 0.10)
    c.setLineWidth(0.5 / scale_80)
    if frame_draw_mode == "re_rect":
        c.rect(0.0, 0.0, 420.0, 297.0, stroke=1, fill=0)
    elif frame_draw_mode == "closed_mlh_path":
        p = c.beginPath()
        p.moveTo(0.0, 0.0)
        p.lineTo(420.0, 0.0)
        p.lineTo(420.0, 297.0)
        p.lineTo(0.0, 297.0)
        p.close()
        c.drawPath(p, stroke=1, fill=0)
    else:
        c.line(0.0, 0.0, 420.0, 0.0)
        c.line(420.0, 0.0, 420.0, 297.0)
        c.line(420.0, 297.0, 0.0, 297.0)
        c.line(0.0, 297.0, 0.0, 0.0)

    c.rect(15.0, 120.0, 80.0, 60.0, stroke=1, fill=0)
    c.circle(30.0, 150.0, 4.0, stroke=1, fill=0)
    c.circle(66.0, 150.0, 4.0, stroke=1, fill=0)
    c.restoreState()
    c.showPage()
    c.save()

    # Reviewer circles ONLY the LEFT hole (x=30, y=150) in 80%-centered PDF space (NO CAD_SKILL_SHEET_FRAME!)
    lx0 = off_x + (30.0 - 8.0) * scale_80
    ly0 = off_y + (150.0 - 8.0) * scale_80
    lx1 = off_x + (30.0 + 8.0) * scale_80
    ly1 = off_y + (150.0 + 8.0) * scale_80

    marked_pdf = tmp_path / f"printed_80pct_{frame_draw_mode}_marked.pdf"
    reader = PdfReader(str(raw_pdf))
    writer = PdfWriter()
    page = reader.pages[0]
    mk_annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Square"),
            NameObject("/Rect"): ArrayObject([FloatObject(lx0), FloatObject(ly0), FloatObject(lx1), FloatObject(ly1)]),
            NameObject("/C"): ArrayObject([FloatObject(0.95), FloatObject(0.10), FloatObject(0.10)]),
            NameObject("/Contents"): TextStringObject("改为 Ø18"),
        }
    )
    page[NameObject("/Annots")] = ArrayObject([writer._add_object(mk_annot)])
    writer.add_page(page)
    with marked_pdf.open("wb") as fh:
        writer.write(fh)

    res = closeout_redline_pdf(dxf_path, marked_pdf, tmp_path / f"out_{frame_draw_mode}")
    assert res["registration_confidence"] == "detected_drawn_frame"
    assert res["status"] == "checks_passed", res
    assert res["checks_passed"] is True
    assert res["executed_count"] == 1
    assert res["artifact_neighbor_verification"]["passed"] is True
    assert h_right in res["artifact_neighbor_verification"]["verified_unchanged_neighbor_handles"]

    # Independent readback of output DXF from disk: left hole is Ø18, right hole is untouched Ø8!
    after_doc = ezdxf.readfile(res["revised_dxf"])
    by_h = {str(e.dxf.handle).upper(): e for e in after_doc.modelspace() if e.is_alive}
    assert isclose(float(by_h[h_left].dxf.center.x), 30.0, abs_tol=1e-4)
    assert isclose(2.0 * float(by_h[h_left].dxf.radius), 18.0, abs_tol=1e-3)
    assert isclose(float(by_h[h_right].dxf.center.x), 66.0, abs_tol=1e-4)
    assert isclose(2.0 * float(by_h[h_right].dxf.radius), 8.0, abs_tol=1e-4)


def test_bug1a_frameless_uncalibrated_pdf_blocks_blind_edit_and_explicit_calibration_passes(tmp_path: Path) -> None:
    """Frameless snippet printed at unknown scale/offset returns `pending_confirmation` (`uncalibrated_pdf_registration`); explicit `calibration_points` executes cleanly."""
    dxf_path, h_left, h_right = _make_a3_two_hole_dxf(tmp_path / "frameless_snippet.dxf", with_frame=False)

    page_w, page_h = 841.89, 595.28  # A4 landscape
    arb_scale = 2.15  # arbitrary unknown print scale
    arb_ox, arb_oy = 140.0, 95.0

    def _to_pdf(cx: float, cy: float) -> tuple[float, float]:
        return arb_ox + cx * arb_scale, arb_oy + cy * arb_scale

    snippet_pdf = tmp_path / "frameless_snippet_redline.pdf"
    c = rl_canvas.Canvas(str(snippet_pdf), pagesize=(page_w, page_h), invariant=1)
    c.setStrokeColorRGB(0.15, 0.15, 0.15)
    c.setLineWidth(0.7)
    p1 = _to_pdf(30.0, 150.0)
    p2 = _to_pdf(66.0, 150.0)
    c.circle(p1[0], p1[1], 4.0 * arb_scale, stroke=1, fill=0)
    c.circle(p2[0], p2[1], 4.0 * arb_scale, stroke=1, fill=0)

    # Flattened red box circling left hole (30, 150)
    c.setStrokeColorRGB(0.92, 0.08, 0.08)
    c.setFillColorRGB(0.92, 0.08, 0.08)
    c.rect(p1[0] - 12.0, p1[1] - 12.0, 24.0, 24.0, stroke=1, fill=0)
    c.setFont("Helvetica", 10.0)
    c.drawString(p1[0] - 12.0, p1[1] + 16.0, "Phi 18")
    c.showPage()
    c.save()

    # Attach `/Annot` with Chinese instruction `"改为 Ø18"` (still zero sheet frame or calibration!)
    reader = PdfReader(str(snippet_pdf))
    writer = PdfWriter()
    pg = reader.pages[0]
    pg[NameObject("/Annots")] = ArrayObject(
        [
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Square"),
                        NameObject("/Rect"): ArrayObject(
                            [FloatObject(p1[0] - 12.0), FloatObject(p1[1] - 12.0), FloatObject(p1[0] + 12.0), FloatObject(p1[1] + 12.0)]
                        ),
                        NameObject("/Contents"): TextStringObject("改为 Ø18"),
                    }
                )
            )
        ]
    )
    writer.add_page(pg)
    uncal_pdf = tmp_path / "frameless_uncalibrated.pdf"
    with uncal_pdf.open("wb") as fh:
        writer.write(fh)

    # 1. Without calibration -> MUST NOT blindly execute!
    tf_check = register_pdf_to_dxf_transform([0.0, 0.0, page_w, page_h], ezdxf.readfile(dxf_path))
    assert tf_check["registration_confidence"] == "uncalibrated_page_fallback"

    res_uncal = run_redline_pdf_to_closeout(dxf_path, uncal_pdf, tmp_path / "out_uncal")
    assert res_uncal["registration_confidence"] == "uncalibrated_page_fallback"
    assert res_uncal["status"] == "pending_confirmation"
    assert res_uncal["checks_passed"] is False
    assert res_uncal["executed_count"] == 0
    for c_item in res_uncal["comment_report"]["comments"]:
        assert c_item["status"] == "pending_confirmation"
        assert c_item.get("reason") == "uncalibrated_pdf_registration"

    uncal_after = ezdxf.readfile(res_uncal["revised_dxf"])
    uncal_by_h = {str(e.dxf.handle).upper(): e for e in uncal_after.modelspace() if e.is_alive}
    assert isclose(2.0 * float(uncal_by_h[h_left].dxf.radius), 8.0, abs_tol=1e-4)
    assert isclose(2.0 * float(uncal_by_h[h_right].dxf.radius), 8.0, abs_tol=1e-4)

    # 2. Supplying explicit `calibration_points` (even 2 collinear horizontal hole centers!) succeeds accurately
    res_cal = run_redline_pdf_to_closeout(
        dxf_path,
        uncal_pdf,
        tmp_path / "out_calibrated",
        calibration_points=[
            {"pdf": list(p1), "cad": [30.0, 150.0]},
            {"pdf": list(p2), "cad": [66.0, 150.0]},
        ],
    )
    assert res_cal["registration_confidence"] == "explicit_calibration"
    assert res_cal["status"] == "checks_passed", res_cal
    assert res_cal["checks_passed"] is True
    assert res_cal["executed_count"] == 1
    cal_after = ezdxf.readfile(res_cal["revised_dxf"])
    cal_by_h = {str(e.dxf.handle).upper(): e for e in cal_after.modelspace() if e.is_alive}
    assert isclose(2.0 * float(cal_by_h[h_left].dxf.radius), 18.0, abs_tol=1e-3)
    assert isclose(2.0 * float(cal_by_h[h_right].dxf.radius), 8.0, abs_tol=1e-4)


def test_bug1b_hybrid_same_page_native_annot_and_flattened_cm_markups_plus_unparsed_guard(tmp_path: Path) -> None:
    """Single PDF page with BOTH native `/Annots` AND flattened multi-op `cm` red paths/circles extracts & executes all distinct items without label stealing."""
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    for lyr in ("FRAME", "OUTLINE"):
        doc.layers.add(lyr)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (420.0, 0.0), (420.0, 297.0), (0.0, 297.0)], close=True, dxfattribs={"layer": "FRAME"})
    h1 = str(msp.add_circle((60.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
    h2 = str(msp.add_circle((160.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
    h3 = str(msp.add_circle((260.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
    h4_keep = str(msp.add_circle((350.0, 150.0), 4.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
    dxf_path = tmp_path / "four_holes_a3.dxf"
    doc.saveas(dxf_path)

    page_w, page_h = 420.0 * MM_TO_PT, 297.0 * MM_TO_PT
    sc = 0.85 * MM_TO_PT
    ox, oy = 0.075 * page_w, 0.075 * page_h

    from cad_skill_core.cad_drivers.vector_pdf_delivery import _ensure_cjk_pdf_font_info

    font_name, _ = _ensure_cjk_pdf_font_info()
    vis_pdf = tmp_path / "hybrid_vis.pdf"
    c = rl_canvas.Canvas(str(vis_pdf), pagesize=(page_w, page_h), invariant=1)

    # Draw sheet border & 4 holes under `cm` scale+translate
    c.saveState()
    c.transform(sc, 0.0, 0.0, sc, ox, oy)
    c.setStrokeColorRGB(0.15, 0.15, 0.15)
    c.setLineWidth(0.5 / sc)
    c.rect(0.0, 0.0, 420.0, 297.0, stroke=1, fill=0)
    for x_c in (60.0, 160.0, 260.0, 350.0):
        c.circle(x_c, 150.0, 4.0, stroke=1, fill=0)

    # Flattened Markup #2 on Hole 2 (`x=160`) inside `cm`-transformed space using CMYK red + closed 4-segment `m/l/h` path
    c.setStrokeColorCMYK(0.0, 0.92, 0.92, 0.0)
    c.setFillColorRGB(0.92, 0.08, 0.08)
    c.setLineWidth(1.5 / sc)
    p_box2 = c.beginPath()
    p_box2.moveTo(150.0, 140.0)
    p_box2.lineTo(170.0, 140.0)
    p_box2.lineTo(170.0, 160.0)
    p_box2.lineTo(150.0, 160.0)
    p_box2.close()
    c.drawPath(p_box2, stroke=1, fill=0)
    c.saveState()
    c.translate(150.0, 163.0)
    c.setFont(font_name, 10.0 / sc)
    c.drawString(0.0, 0.0, "改为 Φ20")
    c.restoreState()

    # Flattened Markup #3 on Hole 3 (`x=260`) drawn as a Bézier circle (`c` curves) + translated text
    c.setStrokeColorRGB(0.92, 0.08, 0.08)
    c.circle(260.0, 150.0, 10.0, stroke=1, fill=0)
    c.saveState()
    c.translate(250.0, 163.0)
    c.setFont(font_name, 10.0 / sc)
    c.drawString(0.0, 0.0, "改为 Φ24")
    c.restoreState()
    c.restoreState()
    c.showPage()
    c.save()

    # Add Native `/Annot` Markup #1 on Hole 1 (`x=60`) onto the SAME page!
    reader = PdfReader(str(vis_pdf))
    writer = PdfWriter()
    pg = reader.pages[0]
    a1_x0, a1_y0 = ox + 50.0 * sc, oy + 140.0 * sc
    a1_x1, a1_y1 = ox + 70.0 * sc, oy + 160.0 * sc
    pg[NameObject("/Annots")] = ArrayObject(
        [
            writer._add_object(
                DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Annot"),
                        NameObject("/Subtype"): NameObject("/Square"),
                        NameObject("/Rect"): ArrayObject(
                            [FloatObject(a1_x0), FloatObject(a1_y0), FloatObject(a1_x1), FloatObject(a1_y1)]
                        ),
                        NameObject("/C"): ArrayObject([FloatObject(0.92), FloatObject(0.10), FloatObject(0.10)]),
                        NameObject("/Contents"): TextStringObject("改为 Ø18"),
                    }
                )
            )
        ]
    )
    writer.add_page(pg)
    hybrid_pdf = tmp_path / "hybrid_same_page.pdf"
    with hybrid_pdf.open("wb") as fh:
        writer.write(fh)

    ext = extract_redline_markups_from_pdf(hybrid_pdf)
    assert ext["markup_count"] == 3, ext

    res = run_redline_pdf_to_closeout(dxf_path, hybrid_pdf, tmp_path / "hybrid_out")
    assert res["status"] == "checks_passed", res
    assert res["checks_passed"] is True
    assert res["total_pdf_markup_count"] == 3
    assert res["executed_count"] == 3
    assert res["artifact_neighbor_verification"]["passed"] is True

    after_doc = ezdxf.readfile(res["revised_dxf"])
    by_h = {str(e.dxf.handle).upper(): e for e in after_doc.modelspace() if e.is_alive}
    assert isclose(2.0 * float(by_h[h1].dxf.radius), 18.0, abs_tol=1e-3)
    assert isclose(2.0 * float(by_h[h2].dxf.radius), 20.0, abs_tol=1e-3)
    assert isclose(2.0 * float(by_h[h3].dxf.radius), 24.0, abs_tol=1e-3)
    assert isclose(2.0 * float(by_h[h4_keep].dxf.radius), 8.0, abs_tol=1e-4)

    # Unlabeled red box & ambiguous multi-hole red box MUST surface `status="pending_confirmation"` and prevent `checks_passed`!
    ambig_pdf = tmp_path / "ambig_and_unlabeled.pdf"
    create_redline_pdf_from_dxf(
        dxf_path,
        ambig_pdf,
        markups=[
            # Covers BOTH Hole 1 (60, 150) and Hole 2 (160, 150) with singular instruction -> ambiguous target!
            {"id": "RL-01", "bounds_cad": [45.0, 135.0, 175.0, 165.0], "text": "此处孔改为 Ø18"},
        ],
    )
    res_ambig = run_redline_pdf_to_closeout(dxf_path, ambig_pdf, tmp_path / "ambig_out")
    assert res_ambig["status"] == "pending_confirmation"
    assert res_ambig["checks_passed"] is False
    assert res_ambig["executed_count"] == 0
    assert res_ambig["comment_report"]["comments"][0]["status"] == "pending_confirmation"


# ==============================================================================
# 2. Vector PDF Entity-Level CTB Colors, Lineweights, TrueColor & Stream Readback
# ==============================================================================


def test_bug2_vector_pdf_entity_ctb_colors_lineweights_truecolor_and_stream_verification(tmp_path: Path) -> None:
    """Two LINEs on layer `'0'` with `color=1` and `color=5` plot with distinct custom CTB RGB & `w` lineweights, verified by PDF stream readback."""
    dxf_path = tmp_path / "entity_ctb_lines.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    doc.linetypes.add("HIDDEN", pattern=[1.0, 0.5, -0.5])
    msp = doc.modelspace()

    # Both lines live on layer "0" (whose layer color is ACI 7), with entity-level color overrides!
    msp.add_line((10.0, 20.0), (160.0, 20.0), dxfattribs={"layer": "0", "color": 1})
    msp.add_line((10.0, 50.0), (160.0, 50.0), dxfattribs={"layer": "0", "color": 5})
    # Ultra-fine 0.05 mm pen via ACI 2 (`0.1417 pt < 0.25 pt` old clamp!)
    msp.add_line((10.0, 80.0), (160.0, 80.0), dxfattribs={"layer": "0", "color": 2})
    # Entity TrueColor (`0x00AA44`) + explicit entity lineweight `0.35 mm` (`35`) + entity linetype `HIDDEN`
    tc_line = msp.add_line(
        (10.0, 110.0),
        (160.0, 110.0),
        dxfattribs={"layer": "0", "lineweight": 35, "linetype": "HIDDEN"},
    )
    tc_line.dxf.true_color = 0x00AA44
    doc.saveas(dxf_path)

    custom_ctb = tmp_path / "entity_test.ctb"
    custom_ctb.write_text(
        json.dumps(
            {
                "styles": {
                    "1": {"rgb": [1.0, 0.0, 0.0], "lineweight_mm": 0.18},
                    "5": {"rgb": [0.0, 0.0, 1.0], "lineweight_mm": 0.80},
                    "2": {"rgb": [0.8, 0.4, 0.0], "lineweight_mm": 0.05},
                    "7": {"rgb": [0.0, 0.0, 0.0], "lineweight_mm": 0.50},
                }
            }
        ),
        encoding="utf-8",
    )

    pdf_out = tmp_path / "entity_ctb_out.pdf"
    info = export_dxf_vector_pdf_with_ctb(dxf_path, pdf_out, ctb_source=custom_ctb)
    assert info["ctb_stream_verification"]["status"] == "passed", info["ctb_stream_verification"]

    # Independently parse raw PDF content stream via pypdf
    reader = PdfReader(str(pdf_out))
    painted = _extract_pdf_page_painted_styles(reader.pages[0])
    strokes = painted["strokes"]

    def _has_stroke(r: float, g: float, b: float, lw_mm: float) -> bool:
        exp_pt = lw_mm * MM_TO_PT
        return any(
            abs(sr - r) <= 0.01 and abs(sg - g) <= 0.01 and abs(sb - b) <= 0.01 and abs(sw - exp_pt) <= 0.02
            for sr, sg, sb, sw in strokes
        )

    assert _has_stroke(1.0, 0.0, 0.0, 0.18), strokes
    assert _has_stroke(0.0, 0.0, 1.0, 0.80), strokes
    assert _has_stroke(0.8, 0.4, 0.0, 0.05), strokes
    assert _has_stroke(0.0, 0xAA / 255.0, 0x44 / 255.0, 0.35), strokes
    # Layer "0" default ACI 7 black 0.50 mm MUST NOT have been used for any of the 4 overridden lines!
    assert not _has_stroke(0.0, 0.0, 0.0, 0.50), strokes

    # Raw stream also contains dash operator `d` for entity-level `HIDDEN` linetype on layer "0"
    raw_stream = reader.pages[0].get_contents().get_data()
    assert b"[4 2.2] 0 d" in raw_stream or b"2.2] 0 d" in raw_stream

    # Choosing a CTB cannot silently opt the source into RGB presentation.
    with pytest.raises(ValueError, match="RGB"):
        run_opensource_vector_delivery_verification(
            dxf_path, tmp_path / "reject_rgb", plot_layouts=["Model"], ctb_source=custom_ctb,
        )
    assert not list((tmp_path / "reject_rgb").glob("*.pdf"))
    # An explicit presentation still requires exact custom CTB stream checks.
    ev = run_opensource_vector_delivery_verification(
        dxf_path,
        tmp_path / "deliv_ctb",
        plot_layouts=["Model"],
        ctb_source=custom_ctb,
        presentation="汇报展板",
    )
    assert ev["checks"]["pdf_independent_replot_compare"]["status"] == "passed", ev
    assert ev["checks"]["pdf_independent_replot_compare"]["ctb_stream_verification"]["status"] == "passed"

    # Negative tamper check: if a broken plotter plotted everything in layer "0"'s black 0.50mm, `verify_pdf_ctb_plot_styles` FAILS!
    tampered_pdf = tmp_path / "tampered_mono.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_path, tampered_pdf, ctb_source="monochrome.ctb")
    # Strip TrueColor RGB in tampered_pdf stream so even TrueColor becomes black
    t_reader = PdfReader(str(tampered_pdf))
    t_writer = PdfWriter()
    t_page = t_reader.pages[0]
    t_data = t_page.get_contents().get_data().replace(b"0 0.6667 0.2667 RG", b"0 0 0 RG")
    new_stream = StreamObject()
    new_stream._data = t_data
    t_page[NameObject("/Contents")] = t_writer._add_object(new_stream)
    t_writer.add_page(t_page)
    with tampered_pdf.open("wb") as fh:
        t_writer.write(fh)

    bad_ver = verify_pdf_ctb_plot_styles(dxf_path, tampered_pdf, layout_names=["Model"], ctb_source=custom_ctb)
    assert bad_ver["status"] == "failed"
    assert bad_ver["passed"] is False
    assert bad_ver["issues"][0]["code"] == "CTB_PLOT_STYLE_STREAM_MISMATCH"
    assert len(bad_ver["issues"][0]["missing_strokes"]) >= 3


# ==============================================================================
# 3. Frameless Enterprise `.cad-pack` Entity Preservation & Overlap Detection
# ==============================================================================


def test_bug3_enterprise_pack_frameless_preserves_all_entities_and_flags_overlap(tmp_path: Path) -> None:
    """Frameless DXFs never lose `"0"`/`"THIN"` geometry or `"G1/4"` text; overlap flags `FRAMELESS_TITLE_BLOCK_OVERLAP` (`passed=False`)."""
    pack_res = create_enterprise_pack(
        tmp_path / "inst_round5.cad-pack.zip",
        pack_id="inst-r5",
        organization_name="中机标准设计院",
        org_code="CMDI",
    )
    pack_zip = Path(pack_res["pack_path"])

    # Case A: Frameless part DXF whose geometry & "G1/4" callout lie inside `[230, 410] x [10, 66]`
    frameless_overlap_dxf = tmp_path / "frameless_valve_block.dxf"
    doc_ov = ezdxf.new("R2018")
    doc_ov.header["$INSUNITS"] = 4
    for lyr in ("THIN", "OUTLINE", "TEXT"):
        doc_ov.layers.add(lyr)
    msp_ov = doc_ov.modelspace()
    h_poly = str(
        msp_ov.add_lwpolyline(
            [(245.0, 18.0), (395.0, 18.0), (395.0, 58.0), (245.0, 58.0)],
            close=True,
            dxfattribs={"layer": "0"},
        ).dxf.handle
    ).upper()
    h_thin_line = str(msp_ov.add_line((245.0, 38.0), (395.0, 38.0), dxfattribs={"layer": "THIN"}).dxf.handle).upper()
    h_port_cir = str(msp_ov.add_circle((310.0, 38.0), 8.5, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
    t_g14 = msp_ov.add_text("G1/4", dxfattribs={"layer": "0", "height": 3.5})
    t_g14.set_placement((322.0, 36.0))
    h_g14 = str(t_g14.dxf.handle).upper()
    doc_ov.saveas(frameless_overlap_dxf)

    out_ov = tmp_path / "frameless_valve_block_packed.dxf"
    res_ov = apply_enterprise_pack(frameless_overlap_dxf, pack_zip, out_ov)
    assert res_ov["has_legacy_frame"] is False
    assert res_ov["removed_legacy_entities"] == 0
    assert res_ov["cleaned_loose_title_entities"] == 0
    assert res_ov["passed"] is False
    assert res_ov["status"] == "failed"
    assert any(iss["code"] == "FRAMELESS_TITLE_BLOCK_OVERLAP" for iss in res_ov["audit_issues"])
    ov_handles = {ov["handle"] for ov in res_ov["title_block_overlaps"]}
    assert {h_poly, h_thin_line, h_port_cir, h_g14} <= ov_handles

    # Independently re-read output DXF: EVERY single original user entity survived 100% intact!
    re_ov = ezdxf.readfile(out_ov)
    re_by_h = {str(e.dxf.handle).upper(): e for e in re_ov.modelspace() if e.is_alive}
    for must_keep_h in (h_poly, h_thin_line, h_port_cir, h_g14):
        assert must_keep_h in re_by_h, f"Frameless user entity {must_keep_h} was deleted!"
    assert str(re_by_h[h_g14].dxf.text) == "G1/4"

    audit_rep = audit_against_enterprise_pack(out_ov, pack_zip)
    assert audit_rep["passed"] is False
    assert audit_rep["status"] == "failed"
    assert any(iss["code"] == "FRAMELESS_TITLE_BLOCK_OVERLAP" for iss in audit_rep["issues"])

    # Case B: Frameless part DXF whose geometry at `[70..190] x [90..210]` does NOT overlap title block or countersign bar
    frameless_clean_dxf = tmp_path / "frameless_clean_part.dxf"
    doc_cl = ezdxf.new("R2018")
    doc_cl.header["$INSUNITS"] = 4
    msp_cl = doc_cl.modelspace()
    h_cl_poly = str(
        msp_cl.add_lwpolyline([(70.0, 90.0), (190.0, 90.0), (190.0, 210.0), (70.0, 210.0)], close=True).dxf.handle
    ).upper()
    t_cl = msp_cl.add_text("G1/4", dxfattribs={"height": 3.5})
    t_cl.set_placement((115.0, 145.0))
    h_cl_txt = str(t_cl.dxf.handle).upper()
    doc_cl.saveas(frameless_clean_dxf)

    out_cl = tmp_path / "frameless_clean_packed.dxf"
    res_cl_1 = apply_enterprise_pack_to_dxf(frameless_clean_dxf, pack_zip, out_cl)
    assert res_cl_1["status"] == "passed"
    assert res_cl_1["passed"] is True
    assert res_cl_1["removed_legacy_entities"] == 0
    assert res_cl_1["title_block_overlaps"] == []

    # Re-apply in-place to verify idempotency on newly framed drawing
    cnt_1 = len([e for e in ezdxf.readfile(out_cl).modelspace() if e.is_alive])
    res_cl_2 = apply_enterprise_pack_to_dxf(out_cl, pack_zip, out_cl, sequence_no=2)
    assert res_cl_2["status"] == "passed" and res_cl_2["passed"] is True
    re_cl = ezdxf.readfile(out_cl)
    alive_cl = {str(e.dxf.handle).upper(): e for e in re_cl.modelspace() if e.is_alive}
    assert len(alive_cl) == cnt_1
    assert h_cl_poly in alive_cl and h_cl_txt in alive_cl
    assert str(alive_cl[h_cl_txt].dxf.text) == "G1/4"

    # Case C: Framed DXF with an old `INSERT` title block + `"0"`-layer user part lines in bottom-right corner
    framed_ins_dxf = tmp_path / "framed_with_insert_tb.dxf"
    doc_fi = ezdxf.new("R2018")
    doc_fi.layers.add("FRAME")
    old_blk = doc_fi.blocks.new("OLD_INST_TITLE_BLK")
    old_blk.add_lwpolyline([(-180.0, 0.0), (0.0, 0.0), (0.0, 56.0), (-180.0, 56.0)], close=True)
    msp_fi = doc_fi.modelspace()
    msp_fi.add_lwpolyline([(25.0, 10.0), (410.0, 10.0), (410.0, 287.0), (25.0, 287.0)], close=True, dxfattribs={"layer": "FRAME"})
    msp_fi.add_blockref("OLD_INST_TITLE_BLK", (410.0, 10.0), dxfattribs={"layer": "FRAME"})
    # User `"0"`-layer geometry in `[250..320] x [25..50]` (not a loose title block!) MUST NOT be wiped!
    h_u_line = str(msp_fi.add_line((250.0, 30.0), (320.0, 30.0), dxfattribs={"layer": "0"}).dxf.handle).upper()
    t_u_port = msp_fi.add_text("G1/4", dxfattribs={"layer": "0", "height": 3.5})
    t_u_port.set_placement((270.0, 35.0))
    h_u_port = str(t_u_port.dxf.handle).upper()
    doc_fi.saveas(framed_ins_dxf)

    out_fi = tmp_path / "framed_with_insert_tb_packed.dxf"
    res_fi = apply_enterprise_pack_to_dxf(framed_ins_dxf, pack_zip, out_fi)
    assert res_fi["status"] == "failed"
    assert any(iss["code"] == "ENTERPRISE_ZONE_GEOMETRY_OVERLAP" for iss in res_fi["audit_issues"])
    assert res_fi["cleaned_loose_title_entities"] == 0
    re_fi = ezdxf.readfile(out_fi)
    fi_by_h = {str(e.dxf.handle).upper(): e for e in re_fi.modelspace() if e.is_alive}
    assert h_u_line in fi_by_h and h_u_port in fi_by_h
    assert list(re_fi.modelspace().query('INSERT[name=="OLD_INST_TITLE_BLK"]')) == []
    assert len(list(re_fi.modelspace().query('INSERT[name=="CMDI_TITLEBLOCK"]'))) == 1
