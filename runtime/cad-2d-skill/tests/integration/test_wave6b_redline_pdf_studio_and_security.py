"""Wave 6B integration & regression tests:
- R7-P1-5: Redline PDF preview_ready, question/uncertain callouts, /CropBox + /Rotate (90/180/270), and $DIMLFAC != 1.0
- R7-P1-6: Vector PDF monochrome.ctb TrueColor convergence, BYLAYER explicit layer lineweights, and text/MTEXT anchors
- R7-P1-7: Vector scene per-layout preview_truncated isolation between ModelSpace and PaperSpace
- R7-P1-8 & R7-P2-4: Studio LWT $INSUNITS px/mm scaling, MCP viewer ghost pts + postMessage source/origin guard,
  Studio redline rerun candidate_handles=null, Ctrl+Z/Redo redline rollback, and grip drag bbox alignment
- R6-P1-4, R6-P1-5, R6-P1-6, R7-P2-5: CLI stem-isolated delivery evidence, external SHA-256 oracle prevention,
  HTTP --domain gates + uniform 403 sandbox errors, and pure-ASGI Host/CORS/streaming body-size security
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

import ezdxf
import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
    StreamObject,
    TextStringObject,
)
from starlette.testclient import TestClient

from cad_skill_core import cli
from cad_skill_core.cad_drivers.delivery_evidence import verify_delivery_evidence_freshness
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    MM_TO_PT,
    _extract_pdf_page_painted_styles,
    export_dxf_vector_pdf_with_ctb,
    verify_pdf_ctb_plot_styles,
)
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp import security as mcp_security
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.mcp_app_ui import get_mcp_app_viewer_html
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.redline_pdf import run_redline_pdf_to_closeout

STUDIO_ASSETS_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "cad_skill_core" / "web_assets" / "assets" / "studio"
)


def _make_two_hole_a3_dxf(path: Path, *, dimlfac: float = 1.0, hole_r: float = 6.0) -> tuple[str, str]:
    doc = ezdxf.new("R2010", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.header["$DIMLFAC"] = dimlfac
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "BORDER"})
    tl_hole = msp.add_circle((60.0, 240.0), hole_r, dxfattribs={"layer": "OUTLINE"})
    br_hole = msp.add_circle((360.0, 60.0), hole_r, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(path)
    return str(tl_hole.dxf.handle).upper(), str(br_hole.dxf.handle).upper()


def _make_simple_part_dxf(path: Path, width: float = 100.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2000", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (width, 0), (width, 50), (0, 50)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((width * 0.5, 25.0), 8.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(path)


def _add_freetext_annot(
    writer: PdfWriter,
    page_idx: int,
    rect_pt: tuple[float, float, float, float],
    text: str,
) -> None:
    page = writer.pages[page_idx]
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/FreeText"),
            NameObject("/Rect"): ArrayObject([FloatObject(v) for v in rect_pt]),
            NameObject("/Contents"): TextStringObject(text),
        }
    )
    annot_ref = writer._add_object(annot)
    if "/Annots" not in page:
        page[NameObject("/Annots")] = ArrayObject()
    page[NameObject("/Annots")].append(annot_ref)


def _build_rotated_cropped_pdf_from_upright(
    upright_pdf: Path,
    out_pdf: Path,
    *,
    rotate_cw: int,
    crop_offset: tuple[float, float] = (0.0, 0.0),
    upright_annot_rect: tuple[float, float, float, float],
    annot_text: str,
) -> None:
    """Wrap an upright PDF page stream into a `/CropBox`-offset + `/Rotate` (`90/180/270` CW) page."""
    rd = PdfReader(str(upright_pdf))
    src_page = rd.pages[0]
    vw = float(src_page.mediabox.width)
    vh = float(src_page.mediabox.height)
    cx0, cy0 = crop_offset
    rot = rotate_cw % 360
    if rot in (90, 270):
        uw, uh = vh, vw
    else:
        uw, uh = vw, vh
    ux0, uy0, ux1, uy1 = cx0, cy0, cx0 + uw, cy0 + uh

    # Inverse map from upright `(vx, vy)` in `[0, vw] x [0, vh]` to raw PDF user `(ux, uy)`:
    # Forward (`M_norm`):
    #   rot=0:   vx = ux - ux0, vy = uy - uy0       -> ux = vx + ux0, uy = vy + uy0
    #   rot=90:  vx = uy - uy0, vy = ux1 - ux       -> ux = ux1 - vy, uy = vx + uy0
    #   rot=180: vx = ux1 - ux, vy = uy1 - uy       -> ux = ux1 - vx, uy = uy1 - vy
    #   rot=270: vx = uy1 - uy, vy = ux - ux0       -> ux = vy + ux0, uy = uy1 - vx
    if rot == 90:
        cm_inv = (0.0, 1.0, -1.0, 0.0, ux1, uy0)
    elif rot == 180:
        cm_inv = (-1.0, 0.0, 0.0, -1.0, ux1, uy1)
    elif rot == 270:
        cm_inv = (0.0, -1.0, 1.0, 0.0, ux0, uy1)
    else:
        cm_inv = (1.0, 0.0, 0.0, 1.0, ux0, uy0)

    def _inv_pt(vx: float, vy: float) -> tuple[float, float]:
        return (
            cm_inv[0] * vx + cm_inv[2] * vy + cm_inv[4],
            cm_inv[1] * vx + cm_inv[3] * vy + cm_inv[5],
        )

    src_stream = src_page.get_contents().get_data()
    cm_prefix = f"q {cm_inv[0]:.6f} {cm_inv[1]:.6f} {cm_inv[2]:.6f} {cm_inv[3]:.6f} {cm_inv[4]:.6f} {cm_inv[5]:.6f} cm\n".encode(
        "ascii"
    )
    wrapped_bytes = cm_prefix + src_stream + b"\nQ\n"

    writer = PdfWriter()
    # Make MediaBox wider than CropBox to verify `/CropBox` origin & size precedence over `/MediaBox`
    new_page = writer.add_blank_page(width=ux1 + 80.0, height=uy1 + 80.0)
    new_page.cropbox.lower_left = (ux0, uy0)
    new_page.cropbox.upper_right = (ux1, uy1)
    if rot:
        new_page[NameObject("/Rotate")] = NumberObject(rot)
    if "/Resources" in src_page:
        new_page[NameObject("/Resources")] = writer._add_object(src_page["/Resources"].clone(writer))
    stream_obj = StreamObject()
    stream_obj._data = wrapped_bytes
    new_page[NameObject("/Contents")] = writer._add_object(stream_obj)

    vx0, vy0, vx1, vy1 = upright_annot_rect
    raw_pts = [_inv_pt(vx0, vy0), _inv_pt(vx1, vy0), _inv_pt(vx1, vy1), _inv_pt(vx0, vy1)]
    rx0 = min(p[0] for p in raw_pts)
    ry0 = min(p[1] for p in raw_pts)
    rx1 = max(p[0] for p in raw_pts)
    ry1 = max(p[1] for p in raw_pts)
    _add_freetext_annot(writer, 0, (rx0, ry0, rx1, ry1), annot_text)
    with out_pdf.open("wb") as fh:
        writer.write(fh)


def test_r7_p1_5_redline_preview_question_crop_rotate_and_dimlfac(tmp_path: Path) -> None:
    """Verify R7-P1-5: auto_execute=False preview_ready, question callout safety, /CropBox+/Rotate, and $DIMLFAC."""
    dxf_p = tmp_path / "two_holes.dxf"
    tl_h, br_h = _make_two_hole_a3_dxf(dxf_p)
    base_pdf = tmp_path / "base.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_p, base_pdf, margin_mm=6.0)

    rd = PdfReader(str(base_pdf))
    pw = float(rd.pages[0].mediabox.width)
    ph = float(rd.pages[0].mediabox.height)
    # Exact PDF position of top-left hole `(60, 240)` with 6mm margin on 420x297 sheet
    tl_x = (60.0 + 6.0) * MM_TO_PT
    tl_y = (240.0 + 6.0) * MM_TO_PT
    assert 0 < tl_x < pw and 0 < tl_y < ph

    # 1. `auto_execute=False` returns `preview_ready` (never `failed`) while preserving extracted ledger checks
    w_prev = PdfWriter()
    w_prev.add_page(rd.pages[0])
    _add_freetext_annot(w_prev, 0, (tl_x - 18, tl_y - 14, tl_x + 18, tl_y + 14), "将此处通孔改为 Ø18")
    pdf_prev = tmp_path / "redline_preview.pdf"
    with pdf_prev.open("wb") as fh:
        w_prev.write(fh)

    res_prev = run_redline_pdf_to_closeout(dxf_p, pdf_prev, tmp_path / "out_preview", auto_execute=False)
    assert res_prev["status"] == "preview_ready"
    assert res_prev["checks_passed"] is False
    assert res_prev["executed_count"] == 0
    assert res_prev["execution_records"][0]["status"] == "preview_ready"
    assert res_prev["comment_report"]["status"] == "preview_ready"
    ledger_prev = json.loads(Path(res_prev["comment_ledger_path"]).read_text(encoding="utf-8"))
    assert len(ledger_prev["comments"][0]["checks"]) == 1
    assert sha256_file(Path(res_prev["revised_dxf"])) == sha256_file(dxf_p)

    # 2. Question / uncertain callouts ("此处孔径改为 Ø18？") never crash with Path(None) TypeError
    w_q = PdfWriter()
    w_q.add_page(PdfReader(str(base_pdf)).pages[0])
    _add_freetext_annot(w_q, 0, (tl_x - 18, tl_y - 14, tl_x + 18, tl_y + 14), "此处孔径改为 Ø18？")
    pdf_q = tmp_path / "redline_question.pdf"
    with pdf_q.open("wb") as fh:
        w_q.write(fh)

    res_q = run_redline_pdf_to_closeout(dxf_p, pdf_q, tmp_path / "out_question", auto_execute=True)
    assert res_q["status"] == "pending_confirmation"
    assert res_q["executed_count"] == 0
    assert res_q["execution_records"][0]["executed"] is False
    assert sha256_file(Path(res_q["revised_dxf"])) == sha256_file(dxf_p)

    # 3a. Blank portrait MediaBox with `/Rotate 90` matches landscape A3 aspect ratio (no aspect_ratio_mismatch)
    w_blank90 = PdfWriter()
    p90 = w_blank90.add_blank_page(width=ph, height=pw)
    p90[NameObject("/Rotate")] = NumberObject(90)
    _add_freetext_annot(w_blank90, 0, (50, 50, 120, 90), "将此处通孔改为 Ø18")
    pdf_blank90 = tmp_path / "blank_rot90.pdf"
    with pdf_blank90.open("wb") as fh:
        w_blank90.write(fh)
    res_blank90 = run_redline_pdf_to_closeout(dxf_p, pdf_blank90, tmp_path / "out_blank90", auto_execute=True)
    assert res_blank90["page_associations"][0]["association_status"] == "single_target_dxf"

    # 3b. Calibrated drawn-frame PDFs with `/CropBox` offset + `/Rotate` 0 / 90 / 180 / 270 hit exact TL hole
    for rot_deg, crop_off in ((0, (120.0, 85.0)), (90, (40.0, 90.0)), (180, (60.0, 30.0)), (270, (75.0, 55.0))):
        rot_pdf = tmp_path / f"redline_rot_{rot_deg}.pdf"
        _build_rotated_cropped_pdf_from_upright(
            base_pdf,
            rot_pdf,
            rotate_cw=rot_deg,
            crop_offset=crop_off,
            upright_annot_rect=(tl_x - 18, tl_y - 14, tl_x + 18, tl_y + 14),
            annot_text="将此处通孔改为 Ø18",
        )
        res_rot = run_redline_pdf_to_closeout(dxf_p, rot_pdf, tmp_path / f"out_rot_{rot_deg}", auto_execute=True)
        assert res_rot["status"] == "checks_passed", (rot_deg, res_rot)
        rev_doc = ezdxf.readfile(res_rot["revised_dxf"])
        by_h = {str(e.dxf.handle).upper(): e for e in rev_doc.modelspace() if e.is_alive}
        assert abs(float(by_h[tl_h].dxf.radius) - 9.0) < 1e-4
        assert abs(float(by_h[br_h].dxf.radius) - 6.0) < 1e-4

    # 4. `$DIMLFAC = 2.0` (1 drawing unit = 2 nominal mm): nominal Ø18 -> geometric r=4.5; relative +4mm -> r=4.0
    dxf_lfac = tmp_path / "two_holes_lfac2.dxf"
    tl_lfac_h, br_lfac_h = _make_two_hole_a3_dxf(dxf_lfac, dimlfac=2.0, hole_r=3.0)
    base_lfac_pdf = tmp_path / "base_lfac2.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_lfac, base_lfac_pdf, margin_mm=6.0)

    w_abs = PdfWriter()
    w_abs.add_page(PdfReader(str(base_lfac_pdf)).pages[0])
    _add_freetext_annot(w_abs, 0, (tl_x - 18, tl_y - 14, tl_x + 18, tl_y + 14), "将此处通孔改为 Ø18")
    pdf_abs_lfac = tmp_path / "lfac_abs.pdf"
    with pdf_abs_lfac.open("wb") as fh:
        w_abs.write(fh)
    res_lfac_abs = run_redline_pdf_to_closeout(dxf_lfac, pdf_abs_lfac, tmp_path / "out_lfac_abs", auto_execute=True)
    assert res_lfac_abs["status"] == "checks_passed", res_lfac_abs
    doc_after_abs = ezdxf.readfile(res_lfac_abs["revised_dxf"])
    by_h_abs = {str(e.dxf.handle).upper(): e for e in doc_after_abs.modelspace() if e.is_alive}
    assert abs(float(by_h_abs[tl_lfac_h].dxf.radius) - 4.5) < 1e-4
    assert abs(float(by_h_abs[br_lfac_h].dxf.radius) - 3.0) < 1e-4

    w_rel = PdfWriter()
    w_rel.add_page(PdfReader(str(base_lfac_pdf)).pages[0])
    _add_freetext_annot(w_rel, 0, (tl_x - 18, tl_y - 14, tl_x + 18, tl_y + 14), "此处扩孔 4mm")
    pdf_rel_lfac = tmp_path / "lfac_rel.pdf"
    with pdf_rel_lfac.open("wb") as fh:
        w_rel.write(fh)
    res_lfac_rel = run_redline_pdf_to_closeout(dxf_lfac, pdf_rel_lfac, tmp_path / "out_lfac_rel", auto_execute=True)
    assert res_lfac_rel["status"] == "checks_passed", res_lfac_rel
    doc_after_rel = ezdxf.readfile(res_lfac_rel["revised_dxf"])
    by_h_rel = {str(e.dxf.handle).upper(): e for e in doc_after_rel.modelspace() if e.is_alive}
    assert abs(float(by_h_rel[tl_lfac_h].dxf.radius) - 4.0) < 1e-4


def test_r7_p1_6_and_p1_7_ctb_monochrome_layer_lw_text_align_and_scene_truncation(tmp_path: Path) -> None:
    """Verify R7-P1-6 (monochrome TrueColor, explicit layer LW, text/MTEXT anchors) & R7-P1-7 (PaperSpace truncation)."""
    dxf_ctb = tmp_path / "ctb_mono_and_lw.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("HEAVY", color=3, lineweight=90)  # 0.90 mm explicit layer LW
    msp = doc.modelspace()
    ln_rgb = msp.add_line((0, 0), (120, 0), dxfattribs={"layer": "0"})
    ln_rgb.rgb = (255, 0, 0)
    msp.add_line((0, 25), (120, 25), dxfattribs={"layer": "HEAVY"})
    t_right = msp.add_text("RIGHT-END-TAG", dxfattribs={"height": 5.0, "layer": "0"})
    t_right.set_placement((120.0, 50.0), align=ezdxf.enums.TextEntityAlignment.RIGHT)
    mt_tr = msp.add_mtext("LINE-ONE\\PLINE-TWO", dxfattribs={"char_height": 4.0, "layer": "0"})
    mt_tr.set_location((120.0, 80.0), attachment_point=3)  # Top-Right -> 'tr'
    doc.saveas(dxf_ctb)

    mono_pdf = tmp_path / "mono_out.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_ctb, mono_pdf, ctb_source="monochrome.ctb", margin_mm=6.0)
    ver_mono = verify_pdf_ctb_plot_styles(dxf_ctb, mono_pdf, layout_names=["Model"], ctb_source="monochrome.ctb")
    assert ver_mono["status"] == "passed", ver_mono

    rd = PdfReader(str(mono_pdf))
    content_str = rd.pages[0].get_contents().get_data().decode("latin1", errors="ignore")
    assert "1 0 0 RG" not in content_str and "1.0 0.0 0.0 RG" not in content_str
    painted = _extract_pdf_page_painted_styles(rd.pages[0])
    strokes = painted["strokes"]
    # Every stroke under monochrome.ctb is pure black (0, 0, 0)
    assert all(abs(r) <= 1e-3 and abs(g) <= 1e-3 and abs(b) <= 1e-3 for r, g, b, _w in strokes), strokes
    # Layer HEAVY (`lineweight=90` -> 0.90mm) emits `0.90 * MM_TO_PT` stroke width
    exp_heavy_pt = 0.90 * MM_TO_PT
    assert any(abs(w - exp_heavy_pt) <= 0.03 for _r, _g, _b, w in strokes), strokes

    # Verify right-aligned TEXT ('r') and top-right MTEXT ('tr') begin strictly to the left of anchor x=120mm
    anchor_x_pt = (120.0 + 6.0) * MM_TO_PT
    anchor_tr_y_pt = (80.0 + 6.0) * MM_TO_PT
    text_positions: list[tuple[str, float, float]] = []

    def _visit_txt(text: str, cm: Any, tm: Any, _fd: Any, _fs: float) -> None:
        if text and text.strip():
            # ReportLab translates to anchor with `cm` and offsets `drawRightString` via `tm`
            tx = float(cm[4]) + float(tm[4])
            ty = float(cm[5]) + float(tm[5])
            text_positions.append((text.strip(), tx, ty))

    rd.pages[0].extract_text(visitor_text=_visit_txt)
    right_hits = [(tx, ty) for t, tx, ty in text_positions if "RIGHT-END-TAG" in t]
    tr_hits = [(tx, ty) for t, tx, ty in text_positions if "LINE-ONE" in t or "LINE-TWO" in t]
    assert right_hits and right_hits[0][0] < anchor_x_pt - 8.0, right_hits
    assert len(tr_hits) >= 2 and all(tx < anchor_x_pt - 5.0 and ty < anchor_tr_y_pt for tx, ty in tr_hits), tr_hits

    # R7-P1-7: ModelSpace > primitive_limit must NOT truncate PaperSpace Layout1 after 1st entity
    dxf_ps = tmp_path / "ps_trunc_isolated.dxf"
    doc_ps = ezdxf.new("R2010", setup=True)
    msp_ps = doc_ps.modelspace()
    for i in range(65):
        msp_ps.add_line((float(i), 0.0), (float(i), 10.0))
    ps = doc_ps.layouts.get("Layout1")
    for j in range(12):
        ps.add_line((0.0, float(j * 5)), (100.0, float(j * 5)))
    doc_ps.saveas(dxf_ps)

    sc_ms = extract_dxf_vector_scene(dxf_ps, layout_name="Model", primitive_limit=50)
    assert sc_ms["preview_truncated"] is True
    assert len(sc_ms["primitives"]) == 50

    sc_ps = extract_dxf_vector_scene(dxf_ps, layout_name="Layout1", primitive_limit=50)
    ps_only = [p for p in sc_ps["primitives"] if "vp" not in p and not p.get("vp_border")]
    assert len(ps_only) == 12
    assert sc_ps["preview_truncated"] is False


def test_r7_p1_8_and_p2_4_studio_js_and_mcp_app_viewer(tmp_path: Path) -> None:
    """Verify Studio LWT $INSUNITS px/mm scaling, MCP App UI ghost/postMessage guards, redline rerun/undo, and grips."""
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node runtime not found on PATH")

    viewer_html = get_mcp_app_viewer_html()
    assert "Array.isArray(p.p)" not in viewer_html
    assert "Array.isArray(p.pts || p.p)" in viewer_html
    assert "ev.source !== window.parent" in viewer_html

    m_script_start = viewer_html.find("<script>")
    m_script_end = viewer_html.rfind("</script>")
    assert m_script_start != -1 and m_script_end != -1
    viewer_js_file = tmp_path / "mcp_viewer_extracted.js"
    viewer_js_file.write_text(viewer_html[m_script_start + len("<script>") : m_script_end], encoding="utf-8")

    harness_js = tmp_path / "wave6b_js_harness.js"
    harness_js.write_text(
        r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const studioDir = process.argv[2];
const viewerJsPath = process.argv[3];

// 1. Test MCP App Viewer ghost `pts` rendering + `postMessage` source & origin validation
{
  const winListeners = {};
  const ghostOps = [];
  const makeCtx = () => ({
    save() {}, restore() {}, scale() {}, translate() {}, rotate() {},
    clearRect() {}, fillRect() {}, strokeRect() {}, setLineDash() {},
    beginPath() { ghostOps.push("begin"); },
    moveTo(x, y) { ghostOps.push(["M", Math.round(x), Math.round(y)]); },
    lineTo(x, y) { ghostOps.push(["L", Math.round(x), Math.round(y)]); },
    closePath() { ghostOps.push("close"); },
    stroke() { ghostOps.push("stroke"); },
    fill() { ghostOps.push("fill"); },
    arc() {}, fillText() {},
    measureText(s) { return { width: String(s).length * 7 }; }
  });
  const elements = new Map();
  const makeEl = (id) => ({
    id, width: 800, height: 600, value: "", textContent: "", innerHTML: "",
    style: { display: "block" }, dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    parentElement: { style: { display: "block" }, getBoundingClientRect: () => ({ width: 800, height: 600 }) },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }),
    getContext: () => makeCtx(),
    addEventListener() {}, setAttribute() {}
  });
  const parentWin = { postMessage() {} };
  const sb = {
    console, Math, Number, String, Boolean, Array, Object, Set, Map, JSON, Promise, RegExp, Error,
    parseInt, parseFloat, isFinite, NaN, Infinity,
    setTimeout: () => 1, clearTimeout: () => {},
    requestAnimationFrame: cb => cb(),
    window: {
      devicePixelRatio: 1,
      parent: parentWin,
      addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
    },
    document: {
      body: makeEl("body"),
      getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); }
    }
  };
  sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(
    fs.readFileSync(viewerJsPath, "utf8") + `
    ;globalThis.__probe = {
      drawGhostPolyAndSolid() {
        cadScene = { bounds_mm: [0, 0, 100, 100], layers: [{ name: "OUTLINE", hex_dark: "#fff", hex_light: "#000" }], primitives: [] };
        currentVectorDiff = {
          added_handles: [],
          modified_handles: [],
          ghost_before_primitives: [
            { k: "poly", l: "OUTLINE", c: true, pts: [[10, 10], [30, 10], [30, 25]] },
            { k: "solid", l: "OUTLINE", pts: [[40, 10], [50, 10], [45, 20]] }
          ]
        };
        vecDiffActive = true;
        camScale = 2.0; camPanX = 0; camPanY = 200;
        draw2D();
      },
      getDarkUi() { return isTrustedHostMessage; }
    };`,
    sb
  );
  ghostOps.length = 0;
  sb.__probe.drawGhostPolyAndSolid();
  assert(ghostOps.some(op => Array.isArray(op) && op[0] === "M" && op[1] === 20), "poly ghost p.pts was not drawn!");
  assert(ghostOps.includes("fill"), "solid ghost p.pts was not filled!");

  const checkMsg = sb.__probe.getDarkUi();
  assert.strictEqual(checkMsg({ source: {}, origin: "https://evil.example", data: {} }), false);
  assert.strictEqual(checkMsg({ source: null, origin: "https://host.local", data: {} }), false);
  assert.strictEqual(checkMsg({ source: parentWin, origin: "javascript:alert(1)", data: {} }), false);
  assert.strictEqual(checkMsg({ source: parentWin, origin: "https://claude.ai", data: {} }), true);
  // Subsequent message claiming a different origin is rejected once locked to trustedHostOrigin
  assert.strictEqual(checkMsg({ source: parentWin, origin: "https://spoofed.example", data: {} }), false);
}

// 2. Test Studio LWT `$INSUNITS=6` (meters) px/mm conversion, grip drag bbox, redline rerun & Ctrl+Z/Redo
{
  const elements = new Map();
  const makeEl = (id) => ({
    id, width: 900, height: 650, value: "", textContent: "", innerHTML: "",
    style: { display: "block" }, dataset: {}, disabled: false, children: [],
    appendChild(ch) { this.children.push(ch); },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    parentElement: { getBoundingClientRect: () => ({ width: 900, height: 650 }) },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 900, height: 650 }),
    querySelectorAll: () => [],
    getContext: () => ({
      save() {}, restore() {}, scale() {}, translate() {}, rotate() {},
      fillRect() {}, strokeRect() {}, clearRect() {}, setLineDash() {},
      beginPath() {}, moveTo() {}, lineTo() {}, closePath() {}, stroke() {}, fill() {}, arc() {}, fillText() {},
      measureText: (s) => ({ width: String(s).length * 7 })
    }),
    addEventListener() {}, setAttribute() {}
  });
  let capturedBodies = [];
  const sb = {
    console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, JSON, Promise, RegExp, Error, Date,
    parseInt, parseFloat, isFinite, NaN, Infinity,
    setTimeout: () => 1, clearTimeout: () => {},
    requestAnimationFrame: cb => { cb(); return 1; },
    window: { devicePixelRatio: 1, addEventListener() {} },
    document: {
      addEventListener() {},
      querySelectorAll: () => [],
      getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
      createElement(tag) { return makeEl(tag); }
    },
    cadScene: null,
    revState: { dxfPath: "/ws/base.dxf", sha256: "aaa111", units: "mm", entities: [] },
    lastTaskData: null,
    activeTab: "revise",
    darkCadTheme: false,
    showCadGrid: false,
    plotPreviewMode2D: true,
    camScale: 40.0,
    camPanX: 0,
    camPanY: 500,
    hiddenLayers: new Set(),
    highlightedHandle: null,
    highlightedHandleSet: null,
    hoverHandle2D: null,
    vectorDiffActive2D: false,
    currentVectorDiff2D: null,
    versionStack2D: [],
    versionCursor2D: -1,
    savedRegionPins2D: [],
    legacyAuditIssues2D: [],
    redlineCloseoutItems2D: [],
    activeRedlineCardId2D: null,
    activeRedlineBox2D: null,
    activeDryRunPreview2D: null,
    dryRunPayloadSnapshot2D: null,
    activeLayoutName2D: "Model",
    savedLayerIsolationSnapshot2D: null,
    lastNlDiffPair: null,
    activeMarquee2D: null,
    isSelectingBox2D: false,
    holeScope: null,
    procOverlayActive: () => false,
    procStep: -1,
    procHandleStage: new Map(),
    measure2D: { mode: null, syncScene() {} },
    StudioMeasurement: { unit: () => "mm" },
    createSceneIndex: (prims) => () => prims,
    renderLayerPanel() {},
    renderEntityList() {},
    renderRevOpParams() {},
    syncVersionButtons2D() {},
    syncActiveVersionExports2D() {},
    syncAcceptanceToActiveVersion2D() {},
    syncClearCanvasButton2D() {},
    closePromptPill2D() {},
    draw3D() {},
    setAlert() {},
    esc: s => String(s ?? ""),
    authHeaders: () => ({ "Content-Type": "application/json" }),
    fetch: async (_url, opts) => {
      const parsed = opts && opts.body ? JSON.parse(opts.body) : null;
      capturedBodies.push(parsed);
      return {
        ok: true,
        status: 200,
        async text() {
          return JSON.stringify({
            status: "revised",
            mode: "revision",
            output_path: "/ws/rev2.dxf",
            modified_handles: ["C99"],
            summary_zh: "已将孔径改为 Ø20",
            scene: { dxf_path: "/ws/rev2.dxf", sha256: "ccc333", units: 4, bounds_mm: [0, 0, 100, 100], layers: [], primitives: [] },
            inventory: { sha256: "ccc333", units: "mm", entities: [] },
            artifacts: []
          });
        }
      };
    },
    readJsonSafe: async (r) => JSON.parse(await r.text())
  };
  sb.globalThis = sb;
  vm.createContext(sb);
  for (const fname of ["canvas-renderer.js", "cad_tools.js", "canvas-selection-and-scope.js", "revise-and-upload.js"]) {
    let code = fs.readFileSync(path.join(studioDir, fname), "utf8");
    if (fname === "revise-and-upload.js") {
      const cut = code.indexOf("async function initStudio()");
      if (cut !== -1) code = code.slice(0, cut);
    }
    vm.runInContext(code, sb, { filename: fname });
  }

  // 2a. LWT on $INSUNITS=6 (meters): camScale=40 px/m => 0.04 px/mm => 0.50mm line stays 0.50px (NOT 20px!)
  sb.cadScene = { units: 6, bounds_mm: [0, 0, 20, 15], layers: [{ name: "OUTLINE", aci_color: 7, lineweight_mm: 0.50 }], primitives: [] };
  const appMeterFit = sb.resolvePrimitivePlotAppearance(
    { k: "seg", l: "OUTLINE", d: [0, 0, 10, 0] },
    { name: "OUTLINE", aci_color: 7, lineweight_mm: 0.50 },
    40.0,
    { plotOn: true }
  );
  assert.strictEqual(appMeterFit.lw, 0.50, `Expected 0.50px at 40 px/m, got ${appMeterFit.lw}`);
  const appMeterZoom = sb.resolvePrimitivePlotAppearance(
    { k: "seg", l: "OUTLINE", d: [0, 0, 10, 0] },
    { name: "OUTLINE", aci_color: 7, lineweight_mm: 0.50 },
    4000.0,
    { plotOn: true }
  );
  assert(Math.abs(appMeterZoom.lw - 2.0) < 1e-6, `Expected 2.0px at 4000 px/m (4 px/mm), got ${appMeterZoom.lw}`);

  // 2b. Grip drag preview bbox translates original left-aligned text bounds without half-width jump!
  const gripScene = {
    units: 4,
    bounds_mm: [0, 0, 300, 200],
    layers: [{ name: "DIM", aci_color: 3 }],
    entities_meta: { T1: { t: "TEXT", l: "DIM", ro: false } },
    primitives: [{ k: "text", h: "T1", l: "DIM", x: 100, y: 50, s: 5, t: "NOTE-TEXT", a: "" }]
  };
  const grips = sb.StudioCadTools2D.collectAnnotationGrips2D(gripScene, new Set());
  assert.strictEqual(grips.length, 1);
  assert(Math.abs(grips[0].bounds[0] - 100) < 1e-6 && grips[0].bounds[2] > 120, `Unexpected left-aligned grip bounds: ${grips[0].bounds}`);
  const dragRects = [];
  const mockCtx = {
    save() {}, restore() {}, setLineDash() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
    fillRect(x, y, w, h) { dragRects.push([x, y, w, h]); },
    strokeRect() {}
  };
  // Dragging by delta (10, 0) with camScale=2, camPanX=0, camPanY=200 -> left edge of preview rect must be at (100+10)*2 = 220!
  sb.StudioCadTools2D.drawGripsOverlay2D(
    mockCtx,
    grips,
    { handle: "T1", origWx: 100, origWy: 50, curWx: 110, curWy: 50, bounds: grips[0].bounds },
    0,
    200,
    2.0
  );
  const previewRect = dragRects[dragRects.length - 1];
  assert(Math.abs(previewRect[0] - 220.0) < 1e-3, `Grip preview jumped horizontally: x=${previewRect[0]} vs expected 220.0`);

  // 2c. Redline single-item rerun passes `candidate_handles: null` when handles=[] + Ctrl+Z/Redo rolls back cards!
  (async () => {
    const sc0 = { dxf_path: "/ws/v0.dxf", sha256: "sha0", units: 4, bounds_mm: [0, 0, 100, 100], layers: [], primitives: [] };
    const sc1 = { dxf_path: "/ws/v1.dxf", sha256: "sha1", units: 4, bounds_mm: [0, 0, 100, 100], layers: [], primitives: [] };
    sb.cadScene = sc0;
    vm.runInContext(`initVersionStack2D("/ws/v0.dxf", cadScene, "sha0", "v0 原图");`, sb);
    sb.redlineCloseoutItems2D = [
      { id: "RL-01", page: 1, status: "checks_passed", executed: true, text: "孔径改为Ø18", padded_box: [10, 10, 30, 30], handles: ["H1"], action_summary: "已销项" },
      { id: "RL-02", page: 1, status: "pending_confirmation", executed: false, text: "孔径改为Ø20", padded_box: [50, 10, 70, 30], handles: [], action_summary: "待确认" }
    ];
    vm.runInContext(`selectRevisedDrawing2D({ output_path: "/ws/v1.dxf", scene: ${JSON.stringify(sc1)}, inventory: { sha256: "sha1", units: "mm", entities: [] }, artifacts: [] }, "红线PDF销项"); syncActiveVersionRedlineSnapshot2D(); renderRedlineCloseoutCardsStudio();`, sb);

    capturedBodies = [];
    await vm.runInContext(`rerunSingleRedlineItemStudio(1)`, sb);
    assert.strictEqual(capturedBodies.length, 1);
    assert.strictEqual(capturedBodies[0].candidate_handles, null, "Empty handles must send candidate_handles=null, not []!");
    assert.strictEqual(sb.redlineCloseoutItems2D[1].status, "passed");
    assert(elements.get("redlineCloseoutBox").innerHTML.includes("已核销 2 条"));

    // Undo (v2 -> v1): RL-02 rolls back to pending_confirmation (1/2 executed)
    vm.runInContext(`applyVersionNode2D(1);`, sb);
    assert.strictEqual(sb.redlineCloseoutItems2D[1].status, "pending_confirmation");
    assert(elements.get("redlineCloseoutBox").innerHTML.includes("已核销 1 条"));

    // Undo (v1 -> v0): redline cards clear back to empty pre-upload state
    vm.runInContext(`applyVersionNode2D(0);`, sb);
    assert.strictEqual(sb.redlineCloseoutItems2D.length, 0);
    assert.strictEqual(elements.get("redlineCloseoutBox").style.display, "none");

    // Redo (v0 -> v2): RL-02 restores to passed
    vm.runInContext(`applyVersionNode2D(2);`, sb);
    assert.strictEqual(sb.redlineCloseoutItems2D.length, 2);
    assert.strictEqual(sb.redlineCloseoutItems2D[1].status, "passed");
  })().catch(err => { console.error(err); process.exit(1); });
}
""",
        encoding="utf-8",
    )

    proc = subprocess.run(
        [node_bin, str(harness_js), str(STUDIO_ASSETS_DIR), str(viewer_js_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_r6_p1_4_and_p1_6_cli_evidence_isolation_and_external_sha256_oracle(tmp_path: Path) -> None:
    """Verify sibling DXF CLI delivery evidence isolation and out-of-sandbox SHA-256 oracle prevention."""
    from cad_skill_core.cad_drivers.native_ops import probe_dwg_converter_status

    ready = probe_dwg_converter_status(libredwg_only=True)["export_ready"]
    shared_dir = tmp_path / "shared_deliverables"
    shared_dir.mkdir()
    part_a = shared_dir / "part_a.dxf"
    part_b = shared_dir / "part_b.dxf"
    _make_simple_part_dxf(part_a, 100.0)
    _make_simple_part_dxf(part_b, 140.0)

    rep_a_path = tmp_path / "report_a.json"
    rep_b_path = tmp_path / "report_b.json"
    def check_sibling(dxf: Path, report_path: Path) -> Path:
        rc = cli.main(["acceptance", str(dxf), "--tier", "delivery", "--driver", "opensource",
                       "--out", str(report_path), "--json"])
        report = json.loads(report_path.read_bytes())
        out_dir = shared_dir / f"{dxf.stem}_delivery"
        assert out_dir.is_dir() and not (shared_dir / "delivery-evidence.json").exists()
        companion = dxf.with_suffix(".delivery-evidence.json")
        receipt = out_dir / "delivery-evidence.json"
        binding = report["bound_artifacts"]["delivery_evidence"]
        assert Path(binding["path"]) == receipt and sha256_file(receipt) == binding["sha256"]
        assert verify_delivery_evidence_freshness(
            receipt, expected_dxf_sha256=sha256_file(dxf), allowed_roots=[shared_dir]
        )["fresh"] is True
        if ready:
            assert rc == 0 and report["status"] == "passed" and report["delivery_allowed"] is True
            assert companion.is_file() and sha256_file(companion) == sha256_file(receipt)
        else:
            assert rc == 1 and report["status"] == "pending_confirmation"
            assert report["delivery_allowed"] is False and report["summary"]["failed_count"] == 0
            assert not companion.exists() and not list(out_dir.glob("*.dwg"))
            evidence = json.loads(receipt.read_bytes())
            assert evidence["driver"]["status"] == "pdf-only" and evidence["artifact_role"] == "preview"
            assert evidence["delivery_allowed"] is False and evidence["bound_files"]["delivered_dwg"] is None
            preview = out_dir / f"{dxf.stem}.preview.pdf"
            assert Path(evidence["bound_files"]["delivered_pdf"]["path"]) == preview
            assert preview.read_bytes().startswith(b"%PDF-")
        return receipt

    receipt_a = check_sibling(part_a, rep_a_path)
    first_hash = sha256_file(receipt_a)
    receipt_b = check_sibling(part_b, rep_b_path)
    assert sha256_file(receipt_a) == first_hash != sha256_file(receipt_b)
    rep_b = json.loads(rep_b_path.read_text(encoding="utf-8"))
    deliv_chk_b = rep_b["checks_by_id"]["formal_dwg_pdf_delivery"]
    assert "target_mismatch" not in deliv_chk_b["summary_zh"]

    # Out-of-sandbox `bound_files` path must NEVER be hashed or have its SHA-256 prefix leaked
    outside_dir = tmp_path / "outside_secret_dir"
    outside_dir.mkdir()
    secret_file = outside_dir / "host_secret.txt"
    secret_file.write_text("TOP_SECRET_HOST_CONTENT_WAVE6B", encoding="utf-8")
    secret_sha12 = sha256_file(secret_file)[:12]

    ws_dir = tmp_path / "workspace_dir"
    ws_dir.mkdir()
    dxf_p = ws_dir / "drawing.dxf"
    _make_simple_part_dxf(dxf_p, 80.0)
    dxf_sha = sha256_file(dxf_p)

    crafted_ev = {
        "schema": "cad-delivery-evidence/v1",
        "status": "passed",
        "missing_evidence": [],
        "checks": {
            "dwg_reopen_audit": {"status": "passed", "missing_evidence": []},
            "representative_object_editability": {"status": "passed", "missing_evidence": []},
            "dxf_readback_equivalence": {"status": "passed", "missing_evidence": []},
            "pdf_independent_replot_compare": {"status": "passed", "missing_evidence": []},
        },
        "bound_files": {
            "source_dxf": {"path": str(dxf_p), "sha256": dxf_sha},
            "delivered_dwg": {"path": str(dxf_p), "sha256": dxf_sha},
            "delivered_pdf": {"path": str(secret_file), "sha256": "0" * 64},
        },
    }
    ev_path = ws_dir / "delivery-evidence.json"
    ev_path.write_text(json.dumps(crafted_ev), encoding="utf-8")

    fresh = verify_delivery_evidence_freshness(ev_path, expected_dxf_sha256=dxf_sha, allowed_roots=[ws_dir])
    assert fresh["fresh"] is False
    assert any("path_outside_allowed_roots" in m for m in fresh["mismatches"])
    assert secret_sha12 not in json.dumps(fresh)

    rep = run_unified_acceptance(dxf_p, tier="delivery", run_native_delivery=False)
    summary_txt = rep["checks_by_id"]["formal_dwg_pdf_delivery"]["summary_zh"]
    assert rep["status"] == "failed"
    assert secret_sha12 not in summary_txt
    assert "actual=" not in summary_txt


def test_r6_p1_5_and_r7_p2_5_http_domain_gates_403_and_pure_asgi_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify HTTP --domain isolation, uniform 403 sandbox errors, and pure-ASGI Host/CORS/streaming body caps."""
    sec_src = Path(mcp_security.__file__).read_text(encoding="utf-8")
    assert "BaseHTTPMiddleware" not in sec_src
    assert "testserver" not in mcp_security._LOOPBACK_HOSTS

    ws = tmp_path / "ws_elec_only"
    ws.mkdir()
    sample_dxf = ws / "plate.dxf"
    _make_simple_part_dxf(sample_dxf, 80.0)
    outside_dxf = tmp_path / "outside_escape.dxf"
    _make_simple_part_dxf(outside_dxf, 90.0)

    app_dom = create_mcp_http_app(workspace_root=ws, domains=["electrical"])
    with TestClient(app_dom) as client:
        # 1. Previously unguarded business routes now enforce domain policy with HTTP 403
        assert client.post(
            "/api/v1/tasks/propose-scope",
            json={"dxf_path": str(sample_dxf), "picked_handles": [], "prompt_text": "把孔改为12"},
        ).status_code == 403
        assert client.post("/api/v1/checkpoints", json={"action": "list"}).status_code == 403
        assert client.post("/api/v1/selection-feedback", json={"action": "list"}).status_code == 403
        assert client.post("/api/v1/process", json={"dxf_path": str(sample_dxf)}).status_code == 403
        assert client.get("/api/v1/tasks/task-0001/process").status_code == 403

        # 2. All blocked domain routes return 403 (never 400 or 422)
        assert client.post("/api/v1/civil/generate", json={"drawing_type": "bridge_elevation", "spec": {}}).status_code == 403
        assert client.post("/api/v1/tasks/revise-nl", json={"dxf_path": str(sample_dxf), "prompt_text": "删除圆孔"}).status_code == 403
        assert client.post("/api/v1/preferences", json={"action": "list"}).status_code == 403
        assert client.post("/api/v1/regressions", json={"action": "list"}).status_code == 403
        assert client.post("/api/v1/tasks/score", json={"dxf_path": str(sample_dxf)}).status_code == 403
        assert client.post("/api/v1/tasks/acceptance", json={"dxf_path": str(sample_dxf)}).status_code == 403

        # 3. Path-escape attempts on direct routes return 403 (never 404)
        assert client.post("/api/v1/cad-scene", json={"dxf_path": str(outside_dxf)}).status_code == 403
        assert client.post("/api/v1/tasks/export-dxf", json={"dxf_path": str(outside_dxf)}).status_code == 403

    # 4. Host: testserver:8765 rejected; real TCP scope Host: testserver rejected; CORS on 401/403/413; streaming 413
    monkeypatch.setenv("CAD_MAX_API_BODY_BYTES", "2048")
    ws_sec = tmp_path / "ws_sec"
    ws_sec.mkdir()
    app_no_key = create_mcp_http_app(workspace_root=ws_sec, cors_origins=["http://example.local:3000"])
    with TestClient(app_no_key) as c_nk:
        r_port_ts = c_nk.post("/mcp", headers={"Host": "testserver:8765"}, json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert r_port_ts.status_code == 403

    # Direct ASGI call simulating real TCP socket client=("127.0.0.1", 54321) with Host: testserver -> 403!
    async def _run_asgi_probes() -> tuple[int, dict[str, str], int, int]:
        sent_1: list[dict[str, Any]] = []

        async def _recv_empty() -> dict[str, Any]:
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def _send_1(msg: dict[str, Any]) -> None:
            sent_1.append(msg)

        tcp_scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp",
            "raw_path": b"/mcp",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"origin", b"http://example.local:3000"),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 54321),
            "server": ("127.0.0.1", 8765),
        }
        await app_no_key(tcp_scope, _recv_empty, _send_1)
        st_host = int(sent_1[0]["status"])
        hdrs_host = {k.decode("latin1").lower(): v.decode("latin1") for k, v in sent_1[0].get("headers", [])}

        # Chunked streaming POST without Content-Length exceeding 2048 bytes -> 413 Payload Too Large!
        chunks = [b'{"action":"' + (b"x" * 1200), b"y" * 1200 + b'"}']
        idx = 0
        sent_2: list[dict[str, Any]] = []

        async def _recv_chunked() -> dict[str, Any]:
            nonlocal idx
            if idx < len(chunks):
                c = chunks[idx]
                idx += 1
                return {"type": "http.request", "body": c, "more_body": idx < len(chunks)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send_2(msg: dict[str, Any]) -> None:
            sent_2.append(msg)

        stream_scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/v1/preferences",
            "raw_path": b"/api/v1/preferences",
            "query_string": b"",
            "headers": [(b"host", b"localhost:8765"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 54322),
            "server": ("127.0.0.1", 8765),
        }
        await app_no_key(stream_scope, _recv_chunked, _send_2)
        st_chunked = int(sent_2[0]["status"])
        return st_host, hdrs_host, st_chunked, idx

    st_host, hdrs_host, st_chunked, chunks_read = asyncio.run(_run_asgi_probes())
    assert st_host == 403
    assert hdrs_host.get("access-control-allow-origin") == "http://example.local:3000"
    assert st_chunked == 413
    assert chunks_read == 2
    app_no_key.state.job_manager.shutdown()

    # 5. Authenticated app: 401 and Content-Length 413 both carry Access-Control-Allow-Origin
    app_auth = create_mcp_http_app(
        workspace_root=ws_sec,
        cors_origins=["http://example.local:3000"],
        api_key="topsecret",
    )
    with TestClient(app_auth) as c_auth:
        r_401 = c_auth.post(
            "/api/v1/preferences",
            json={"action": "list"},
            headers={"Origin": "http://example.local:3000", "X-API-Key": "wrong"},
        )
        assert r_401.status_code == 401
        assert r_401.headers.get("access-control-allow-origin") == "http://example.local:3000"

        r_413 = c_auth.post(
            "/api/v1/preferences",
            content=b'{"action":"' + (b"z" * 3000) + b'"}',
            headers={
                "Origin": "http://example.local:3000",
                "X-API-Key": "topsecret",
                "Content-Type": "application/json",
            },
        )
        assert r_413.status_code == 413
        assert r_413.headers.get("access-control-allow-origin") == "http://example.local:3000"
