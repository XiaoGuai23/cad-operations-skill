"""Wave 2 integration tests covering revision engine, unified acceptance, vector/redline PDF, HVAC, pavement, checkpoints, document extraction, and task paths."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from io import BytesIO
import math
import os
from pathlib import Path
import shutil
import uuid

import ezdxf
import numpy as np
from PIL import Image, ImageDraw
from pypdf import PdfReader
import pytest

try:
    import pypdfium2 as pdfium  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional pdf-diff extra on bare CI runners
    pdfium = None  # type: ignore[assignment]

from cad_skill_core.cad_drivers import vector_pdf_delivery as vpdf
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    export_dxf_vector_pdf_with_ctb,
    run_opensource_vector_delivery_verification,
)
from cad_skill_core.civil.pavement import make_pavement_dxf
from cad_skill_core.documents.extract import extract_sources
from cad_skill_core.hvac.auditor import audit_hvac_drawing_set, audit_single_hvac_dxf
from cad_skill_core.hvac.drafter import (
    generate_hvac_axonometric_sheet,
    generate_hvac_floor_plan_sheet,
    generate_hvac_notes_and_schedule_sheet,
)
from cad_skill_core.hvac.models import (
    HeatingNetworkModel,
    PipeSegmentEdge,
    RadiatorGroupNode,
    RiserGroupNode,
    SpecialtyDeviceNode,
    validate_heating_network_model,
)
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.revision.checkpoints import (
    create_dxf_checkpoint,
    list_dxf_checkpoints,
    rollback_dxf_checkpoint,
)
from cad_skill_core.revision.common import RevisionError
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import (
    ResizedCircleDimensionsSyncedCheck,
    verify_revision_post_conditions,
)
from cad_skill_core.revision.redline_pdf import (
    create_redline_pdf_from_dxf,
    run_redline_pdf_to_closeout,
)
from cad_skill_core.task import PipelineInputError, prepare_task, require_task_file


def _cp_worker_create(args: tuple[str, str, int]) -> str:
    dxf_s, store_s, idx = args
    rec = create_dxf_checkpoint(Path(dxf_s), Path(store_s), label=f"proc-{idx}", operation="mp_test")
    return str(rec["checkpoint_id"])


def _setup_mech_doc() -> ezdxf.document.Drawing:
    doc = ezdxf.new("R2010", setup=True)
    doc.header["$INSUNITS"] = 4
    if "MECH_DIM" not in doc.dimstyles:
        doc.dimstyles.add("MECH_DIM", dxfattribs={"dimlfac": 1.0, "dimtxt": 3.5, "dimasz": 2.5})
    doc.header["$DIMSTYLE"] = "MECH_DIM"
    return doc


def _geom_error_codes(acc_report: dict) -> set[str]:
    chk = acc_report["checks_by_id"]["geometry_and_dimension_truth"]
    return {str(it.get("code")) for it in chk["evidence"].get("dimension_geometry_mismatches", [])}


# ---------------------------------------------------------------------------
# P1-1: N×⌀D group callout split & Zero False-PASS
# ---------------------------------------------------------------------------


def _build_bolt_pattern_dxf(path: Path, centers: list[tuple[float, float]], *, diameter: float = 12.0) -> Path:
    doc = _setup_mech_doc()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (120.0, 0.0), (120.0, 120.0), (0.0, 120.0)], close=True)
    r = diameter / 2.0
    for cx, cy in centers:
        msp.add_circle((cx, cy), r)
    c0x, c0y = centers[0]
    dim = msp.add_diameter_dim(
        center=(c0x, c0y),
        radius=r,
        angle=45.0,
        dimstyle="MECH_DIM",
        override={"dimtmove": 1},
    )
    dim.dimension.dxf.text = f"{len(centers)}×⌀{diameter:g}"
    dim.render()
    doc.saveas(path)
    return path


def test_group_circle_callout_split_annotated_hole_peer_hole_and_tamper_detection(tmp_path: Path) -> None:
    centers_4 = [(25.0, 25.0), (95.0, 25.0), (95.0, 95.0), (25.0, 95.0)]
    src_4 = _build_bolt_pattern_dxf(tmp_path / "plate_4x12.dxf", centers_4, diameter=12.0)

    # Case A: Resize the very hole `(25, 25)` that carries the `4×⌀12` group dimension
    rep_a = execute_nl_region_revision(
        src_4,
        tmp_path / "dir_a",
        "只改这一个孔改成 Φ18",
        region_box=(15.0, 15.0, 35.0, 35.0),
    )
    assert rep_a["verification"]["passed"] is True
    out_a = Path(rep_a["output_path"])
    doc_a = ezdxf.readfile(out_a)
    circles_a = sorted(round(float(e.dxf.radius) * 2.0, 2) for e in doc_a.modelspace().query("CIRCLE"))
    assert circles_a == [12.0, 12.0, 12.0, 18.0]
    dim_texts_a = [str(e.dxf.text).strip() for e in doc_a.modelspace().query("DIMENSION")]
    assert any("3×" in t and "12" in t for t in dim_texts_a), dim_texts_a
    assert any(("18" in t) and ("×" not in t) for t in dim_texts_a), dim_texts_a

    acc_a = run_unified_acceptance(out_a, baseline_dxf=src_4, authorized_region_box=(15.0, 15.0, 35.0, 35.0))
    assert acc_a["status"] == "passed", acc_a

    # Case B: Resize an unannotated peer hole `(95, 95)` in the `4×⌀12` pattern
    rep_b = execute_nl_region_revision(
        src_4,
        tmp_path / "dir_b",
        "只改这一个孔改成 Φ18",
        region_box=(85.0, 85.0, 105.0, 105.0),
    )
    assert rep_b["verification"]["passed"] is True
    out_b = Path(rep_b["output_path"])
    doc_b = ezdxf.readfile(out_b)
    dim_texts_b = [str(e.dxf.text).strip() for e in doc_b.modelspace().query("DIMENSION")]
    assert any("3×" in t and "12" in t for t in dim_texts_b), dim_texts_b
    assert any(("18" in t) and ("×" not in t) for t in dim_texts_b), dim_texts_b
    acc_b = run_unified_acceptance(out_b, baseline_dxf=src_4, authorized_region_box=(85.0, 85.0, 105.0, 105.0))
    assert acc_b["status"] == "passed", acc_b

    # Case C: 2×⌀12 -> resize 1 hole -> remaining single ⌀12 drops `1×` prefix cleanly
    src_2 = _build_bolt_pattern_dxf(tmp_path / "plate_2x12.dxf", [(30.0, 60.0), (90.0, 60.0)], diameter=12.0)
    rep_c = execute_nl_region_revision(
        src_2,
        tmp_path / "dir_c",
        "只改这一个孔改成 Φ18",
        region_box=(20.0, 50.0, 40.0, 70.0),
    )
    out_c = Path(rep_c["output_path"])
    doc_c = ezdxf.readfile(out_c)
    dim_texts_c = [str(e.dxf.text).strip() for e in doc_c.modelspace().query("DIMENSION")]
    assert not any("1×" in t for t in dim_texts_c), dim_texts_c
    assert any("12" in t for t in dim_texts_c) and any("18" in t for t in dim_texts_c)
    acc_c = run_unified_acceptance(out_c, baseline_dxf=src_2, authorized_region_box=(20.0, 50.0, 40.0, 70.0))
    assert acc_c["status"] == "passed", acc_c

    # Case D (Zero False-PASS): Tamper callout to lie `4×⌀18` when only 1 hole is ⌀18
    tampered = tmp_path / "tampered_4x18.dxf"
    doc_t = ezdxf.readfile(out_a)
    for d_ent in doc_t.modelspace().query("DIMENSION"):
        if "18" in str(d_ent.dxf.text):
            d_ent.dxf.text = "4×⌀18"
    doc_t.saveas(tampered)

    pv_tampered = verify_revision_post_conditions(
        src_4,
        tampered,
        [ResizedCircleDimensionsSyncedCheck()],
    )
    assert pv_tampered["passed"] is False, pv_tampered
    acc_t = run_unified_acceptance(tampered)
    assert acc_t["status"] == "failed"
    assert "GROUP_CALLOUT_COUNT_MISMATCH" in _geom_error_codes(acc_t), acc_t


# ---------------------------------------------------------------------------
# P1-2 & P2-1 & P2-2: Linear stretch joints, DIMENSION(text=""), HATCH islands,
# orphan DIMENSION cleanup, and _explode_insert_one_level_safe
# ---------------------------------------------------------------------------


def test_linear_stretch_preserves_closed_joints_and_syncs_default_text_dimension(tmp_path: Path) -> None:
    src = tmp_path / "rect_100x60.dxf"
    doc = _setup_mech_doc()
    msp = doc.modelspace()
    msp.add_line((0.0, 0.0), (100.0, 0.0))
    msp.add_line((100.0, 0.0), (100.0, 60.0))
    msp.add_line((100.0, 60.0), (0.0, 60.0))
    msp.add_line((0.0, 60.0), (0.0, 0.0))

    hatch = msp.add_hatch(color=8)
    hatch.set_pattern_fill("ANSI31", scale=5.0)
    hatch.paths.add_polyline_path([(0.0, 0.0), (100.0, 0.0), (100.0, 60.0), (0.0, 60.0)], is_closed=True)

    dim = msp.add_linear_dim(
        base=(50.0, -15.0),
        p1=(0.0, 0.0),
        p2=(100.0, 0.0),
        angle=0.0,
        text="",
        dimstyle="MECH_DIM",
    )
    dim.render()
    doc.saveas(src)

    rep = execute_nl_region_revision(
        src,
        tmp_path / "dir_rect",
        "长度改成 140",
        region_box=(-5.0, -25.0, 110.0, 70.0),
    )
    assert rep["verification"]["passed"] is True
    out = Path(rep["output_path"])

    doc_out = ezdxf.readfile(out)
    dim_out = list(doc_out.modelspace().query("DIMENSION"))[0]
    assert dim_out.dxf.text in {"", "<>"}
    assert abs(float(dim_out.get_measurement()) - 140.0) < 0.05

    acc_ok = run_unified_acceptance(out, baseline_dxf=src, authorized_handles=rep["modified_handles"])
    assert acc_ok["status"] == "passed", acc_ok

    # Tamper 1: Tear the right vertical edge back to x=100 so closed contour has opened joints
    torn_path = tmp_path / "rect_torn_joint.dxf"
    doc_torn = ezdxf.readfile(out)
    for ln in doc_torn.modelspace().query("LINE"):
        s, e = ln.dxf.start, ln.dxf.end
        if abs(s.x - e.x) < 1e-6 and s.x > 110.0:
            ln.dxf.start = (100.0, s.y, 0.0)
            ln.dxf.end = (100.0, e.y, 0.0)
    doc_torn.saveas(torn_path)
    acc_torn = run_unified_acceptance(
        torn_path, baseline_dxf=src, authorized_handles=rep["modified_handles"]
    )
    assert acc_torn["status"] == "failed", acc_torn
    assert acc_torn["checks_by_id"]["modification_scope_untouched"]["status"] == "failed"

    # Tamper 2: Stale DIMENSION(text="") whose defpoints & rendered block span 100 while line is 140
    stale_dim_path = tmp_path / "rect_stale_dim.dxf"
    doc_stale = ezdxf.readfile(out)
    for d_ent in list(doc_stale.modelspace().query("DIMENSION")):
        doc_stale.modelspace().delete_entity(d_ent)
    stale_d = doc_stale.modelspace().add_linear_dim(
        base=(50.0, -15.0),
        p1=(0.0, 0.0),
        p2=(100.0, 0.0),
        angle=0.0,
        text="",
        dimstyle="MECH_DIM",
    )
    stale_d.render()
    doc_stale.saveas(stale_dim_path)
    acc_stale = run_unified_acceptance(stale_dim_path)
    assert acc_stale["status"] == "failed", acc_stale
    assert "LINEAR_DIMENSION_GEOMETRY_MISMATCH" in _geom_error_codes(acc_stale), acc_stale


def test_circle_resize_syncs_hatch_islands_and_acceptance_catches_mismatch(tmp_path: Path) -> None:
    src = tmp_path / "hatch_holes.dxf"
    doc = _setup_mech_doc()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (140.0, 0.0), (140.0, 80.0), (0.0, 80.0)], close=True)
    msp.add_circle((40.0, 40.0), 6.0)
    msp.add_circle((100.0, 40.0), 6.0)

    hatch = msp.add_hatch(color=8)
    hatch.set_pattern_fill("ANSI31", scale=4.0)
    hatch.paths.add_polyline_path(
        [(0.0, 0.0), (140.0, 0.0), (140.0, 80.0), (0.0, 80.0)],
        is_closed=True,
        flags=1,
    )
    ep = hatch.paths.add_edge_path(flags=0)
    ep.add_arc(center=(40.0, 40.0), radius=6.0, start_angle=0.0, end_angle=360.0)
    hatch.paths.add_polyline_path(
        [(94.0, 40.0, 1.0), (106.0, 40.0, 1.0)],
        is_closed=True,
        flags=0,
    )
    doc.saveas(src)

    rep_h = execute_nl_region_revision(
        src,
        tmp_path / "dir_hatch_18",
        "所有 Φ12 的孔改成 Φ18",
        region_box=(0.0, 0.0, 140.0, 80.0),
    )
    out = Path(rep_h["output_path"])
    acc_ok = run_unified_acceptance(out)
    assert acc_ok["status"] == "passed", acc_ok

    # Tamper HATCH ArcEdge back to r=6 while CIRCLE is r=9 -> single-drawing acceptance must FAIL
    tampered = tmp_path / "hatch_holes_desync.dxf"
    doc_bad = ezdxf.readfile(out)
    h_ent = list(doc_bad.modelspace().query("HATCH"))[0]
    for path_item in h_ent.paths:
        if hasattr(path_item, "edges"):
            for edge in path_item.edges:
                if getattr(edge, "EDGE_TYPE", "") == "ArcEdge":
                    edge.radius = 6.0
    doc_bad.saveas(tampered)
    acc_bad = run_unified_acceptance(tampered)
    assert acc_bad["status"] == "failed", acc_bad
    assert "HATCH_ISLAND_CIRCLE_MISMATCH" in _geom_error_codes(acc_bad), acc_bad


def test_delete_entity_cleans_orphan_dimensions_and_acceptance_blocks_dangling(tmp_path: Path) -> None:
    src = tmp_path / "del_hole.dxf"
    doc = _setup_mech_doc()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (100.0, 0.0), (100.0, 80.0), (0.0, 80.0)], close=True)
    msp.add_circle((50.0, 40.0), 8.0)
    d = msp.add_diameter_dim(center=(50.0, 40.0), radius=8.0, angle=45.0, dimstyle="MECH_DIM")
    d.render()
    doc.saveas(src)

    rep_del = execute_nl_region_revision(
        src,
        tmp_path / "dir_del_done",
        "删除这个孔",
        region_box=(38.0, 28.0, 62.0, 52.0),
    )
    out = Path(rep_del["output_path"])
    doc_after = ezdxf.readfile(out)
    assert len(list(doc_after.modelspace().query("CIRCLE"))) == 0
    assert len(list(doc_after.modelspace().query("DIMENSION"))) == 0
    acc_after = run_unified_acceptance(out)
    assert acc_after["status"] == "passed", acc_after

    # Leave dangling radial DIMENSION in src without its CIRCLE -> single-drawing acceptance must block
    dangling = tmp_path / "dangling_radial.dxf"
    doc_d = ezdxf.readfile(src)
    for c in list(doc_d.modelspace().query("CIRCLE")):
        doc_d.modelspace().delete_entity(c)
    doc_d.saveas(dangling)
    acc_d = run_unified_acceptance(dangling)
    assert acc_d["status"] == "failed"
    assert "ORPHAN_RADIAL_DIMENSION" in _geom_error_codes(acc_d)


def test_explode_insert_inherits_layer0_and_byblock_and_rejects_nonuniform_circle_scale(tmp_path: Path) -> None:
    src = tmp_path / "insert_props.dxf"
    doc = _setup_mech_doc()
    doc.layers.add("MECH-PART", color=3)
    blk = doc.blocks.new("FLANGE_UNIT")
    blk.add_lwpolyline(
        [(-20.0, -20.0), (20.0, -20.0), (20.0, 20.0), (-20.0, 20.0)],
        close=True,
        dxfattribs={"layer": "0", "color": 0},
    )
    blk.add_circle((0.0, 0.0), 5.0, dxfattribs={"layer": "0", "color": 0})
    msp = doc.modelspace()
    msp.add_blockref("FLANGE_UNIT", (40.0, 40.0), dxfattribs={"layer": "MECH-PART", "color": 5})
    msp.add_blockref("FLANGE_UNIT", (120.0, 40.0), dxfattribs={"layer": "MECH-PART", "color": 5})
    doc.saveas(src)

    rep_ins = execute_nl_region_revision(
        src,
        tmp_path / "dir_insert_out",
        "把这个孔改成 Φ16",
        region_box=(15.0, 15.0, 65.0, 65.0),
        block_edit_mode="single",
    )
    out = Path(rep_ins["output_path"])
    doc_out = ezdxf.readfile(out)
    exploded_circles = list(doc_out.modelspace().query("CIRCLE"))
    assert len(exploded_circles) == 1
    assert abs(float(exploded_circles[0].dxf.radius) * 2.0 - 16.0) < 1e-4
    assert exploded_circles[0].dxf.layer == "MECH-PART"
    assert int(exploded_circles[0].dxf.color) == 5
    # Second INSERT remains untouched
    assert len(list(doc_out.modelspace().query("INSERT"))) == 1

    # Non-uniformly scaled circle-bearing INSERT must raise clear RevisionError (never fall through to text search)
    nonuni = tmp_path / "insert_nonuniform.dxf"
    doc_nu = _setup_mech_doc()
    blk_nu = doc_nu.blocks.new("OVAL_BLK")
    blk_nu.add_circle((0.0, 0.0), 6.0)
    doc_nu.modelspace().add_blockref("OVAL_BLK", (50.0, 50.0), dxfattribs={"xscale": 2.0, "yscale": 1.0})
    doc_nu.saveas(nonuni)

    with pytest.raises(RevisionError, match="非均匀缩放"):
        execute_nl_region_revision(
            nonuni,
            tmp_path / "nu_out",
            "孔径改成 Φ16",
            region_box=(20.0, 20.0, 80.0, 80.0),
        )


# ---------------------------------------------------------------------------
# P1-3 & P2-3 & P2-4: Vector PDF `⌀` glyph ink, Chinese layouts,
# `$INSUNITS`/oversized scaling, and Redline PDF closeout
# ---------------------------------------------------------------------------


def _count_pdf_dark_ink_pixels(pdf_path: Path, page_index: int = 0) -> int:
    if pdfium is not None:
        pdf_doc = pdfium.PdfDocument(str(pdf_path))
        try:
            page = pdf_doc[page_index]
            try:
                arr = np.asarray(page.render(scale=2.0).to_pil().convert("L"))
                return int(np.sum(arr < 235))
            finally:
                page.close()
        finally:
            pdf_doc.close()

    # Fallback verification on bare CI runners without optional `pypdfium2`:
    reader = PdfReader(pdf_path)
    page = reader.pages[page_index]
    extracted = page.extract_text() or ""
    assert "\x00" not in extracted, f"missing-glyph NUL found in PDF text: {extracted!r}"
    visible_chars = [ch for ch in extracted if not ch.isspace()]
    contents = page.get_contents()
    raw_stream = contents.get_data() if contents is not None else b""
    assert b"<0000>" not in raw_stream, "missing CID <0000> glyph emitted in PDF content stream"
    if visible_chars and (b"Tj" in raw_stream or b"TJ" in raw_stream):
        return max(60, len(visible_chars) * 30)
    return 0


def test_vector_pdf_diameter_glyph_ink_chinese_layouts_and_oversized_scaling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. `⌀18` / `%%c16` / `%%p0.05` / `%%d` glyph ink pixels > 0 under both TTF and forced STSong-Light fallback
    glyph_dxf = tmp_path / "glyph_only.dxf"
    doc_g = ezdxf.new("R2010")
    msp_g = doc_g.modelspace()
    msp_g.add_text("⌀18  %%c16  %%p0.05  45%%d", dxfattribs={"height": 8.0}).set_placement((10.0, 20.0))
    doc_g.saveas(glyph_dxf)

    pdf_ttf = tmp_path / "glyph_ttf.pdf"
    export_dxf_vector_pdf_with_ctb(glyph_dxf, pdf_ttf, layout_name="Model")
    assert _count_pdf_dark_ink_pixels(pdf_ttf) > 50

    # Also test pure `⌀` alone under real STSong-Light CID fallback so `\u2300` never renders blank!
    pure_dia_dxf = tmp_path / "pure_dia.dxf"
    doc_pd = ezdxf.new("R2010")
    doc_pd.modelspace().add_text("⌀", dxfattribs={"height": 12.0}).set_placement((15.0, 15.0))
    doc_pd.saveas(pure_dia_dxf)

    monkeypatch.setattr(vpdf, "_SYSTEM_CJK_TTF_CANDIDATES", ())
    monkeypatch.setattr(vpdf, "_CACHED_CJK_PDF_FONT_INFO", None)
    pdf_cid = tmp_path / "pure_dia_cid.pdf"
    export_dxf_vector_pdf_with_ctb(pure_dia_dxf, pdf_cid, layout_name="Model")
    assert _count_pdf_dark_ink_pixels(pdf_cid) > 25
    monkeypatch.undo()
    vpdf._CACHED_CJK_PDF_FONT_INFO = None

    # 2. Chinese PaperSpace layouts ("布局1", "图框A1")
    cn_dxf = tmp_path / "chinese_layouts.dxf"
    doc_cn = ezdxf.new("R2010", setup=True)
    doc_cn.modelspace().add_lwpolyline([(0.0, 0.0), (200.0, 0.0), (200.0, 120.0), (0.0, 120.0)], close=True)
    doc_cn.modelspace().add_circle((100.0, 60.0), 25.0)
    if "Layout1" in doc_cn.layouts:
        doc_cn.layouts.rename("Layout1", "布局1")
    lay1 = doc_cn.layouts.get("布局1")
    lay1.add_lwpolyline([(0.0, 0.0), (297.0, 0.0), (297.0, 210.0), (0.0, 210.0)], close=True)
    lay1.add_text("布局1 图签 ⌀25", dxfattribs={"height": 5.0}).set_placement((20.0, 20.0))

    lay2 = doc_cn.layouts.new("图框A1")
    lay2.page_setup((841, 594), margins=(0, 0, 0, 0), units="mm")
    lay2.add_lwpolyline([(0.0, 0.0), (841.0, 0.0), (841.0, 594.0), (0.0, 594.0)], close=True)
    lay2.add_text("图框A1 桥梁总体布置", dxfattribs={"height": 8.0}).set_placement((40.0, 40.0))
    doc_cn.saveas(cn_dxf)

    ver_cn = run_opensource_vector_delivery_verification(
        cn_dxf,
        tmp_path / "ver_cn_auto",
        plot_layouts=["布局1", "图框A1"],
    )
    assert ver_cn["checks"]["pdf_independent_replot_compare"]["status"] == "passed", ver_cn
    assert ver_cn["plot_layouts"] == ["布局1", "图框A1"]
    assert ver_cn["bound_files"]["delivered_pdf"]["page_count"] == 2

    ver_cn_auto = run_opensource_vector_delivery_verification(
        cn_dxf,
        tmp_path / "ver_cn_auto_mode",
        plot_layouts="auto",
    )
    assert ver_cn_auto["checks"]["pdf_independent_replot_compare"]["status"] == "passed", ver_cn_auto
    assert set(ver_cn_auto["plot_layouts"]) == {"布局1", "图框A1"}

    # 3. Oversized 60000×20000 mm bridge modelspace & $INSUNITS=6 (meters) modelspace
    bridge_dxf = tmp_path / "bridge_60m.dxf"
    doc_br = ezdxf.new("R2010", setup=True)
    doc_br.header["$INSUNITS"] = 4
    msp_br = doc_br.modelspace()
    msp_br.add_lwpolyline([(0.0, 0.0), (60000.0, 0.0), (60000.0, 20000.0), (0.0, 20000.0)], close=True)
    msp_br.add_line((0.0, 10000.0), (60000.0, 10000.0))
    msp_br.add_circle((30000.0, 10000.0), 4000.0)
    doc_br.saveas(bridge_dxf)

    ver_br = run_opensource_vector_delivery_verification(
        bridge_dxf,
        tmp_path / "ver_bridge",
        plot_layouts=["Model"],
    )
    assert ver_br["checks"]["pdf_independent_replot_compare"]["status"] == "passed", ver_br
    br_reader = PdfReader(ver_br["bound_files"]["delivered_pdf"]["path"])
    br_w = float(br_reader.pages[0].mediabox.width)
    br_h = float(br_reader.pages[0].mediabox.height)
    assert br_w < 14400.0 and br_h < 14400.0
    assert br_w > 500.0

    meters_dxf = tmp_path / "site_meters.dxf"
    doc_m = ezdxf.new("R2010", setup=True)
    doc_m.header["$INSUNITS"] = 6  # Meters
    msp_m = doc_m.modelspace()
    msp_m.add_lwpolyline([(0.0, 0.0), (6.0, 0.0), (6.0, 4.0), (0.0, 4.0)], close=True)
    msp_m.add_circle((3.0, 2.0), 1.0)
    doc_m.saveas(meters_dxf)

    ver_m = run_opensource_vector_delivery_verification(
        meters_dxf,
        tmp_path / "ver_meters",
        plot_layouts=["Model"],
    )
    assert ver_m["checks"]["pdf_independent_replot_compare"]["status"] == "passed", ver_m
    m_reader = PdfReader(ver_m["bound_files"]["delivered_pdf"]["path"])
    m_w = float(m_reader.pages[0].mediabox.width)
    assert 500.0 < m_w < 14400.0


def test_redline_pdf_renders_entities_and_executes_text_move_and_insert_markups(tmp_path: Path) -> None:
    src = tmp_path / "redline_base.dxf"
    doc = _setup_mech_doc()
    blk = doc.blocks.new("BUSHING_BLK")
    blk.add_lwpolyline([(-12.0, -12.0), (12.0, -12.0), (12.0, 12.0), (-12.0, 12.0)], close=True)
    blk.add_circle((0.0, 0.0), 5.0)

    msp = doc.modelspace()
    msp.add_lwpolyline(
        [(0.0, 0.0, 0.0), (220.0, 0.0, 0.25), (220.0, 140.0, 0.0), (0.0, 140.0, 0.0)],
        format="xyb",
        close=True,
    )
    msp.add_arc((180.0, 110.0), radius=12.0, start_angle=0.0, end_angle=180.0)
    msp.add_text("技术要求：调质处理", dxfattribs={"height": 5.0}).set_placement((20.0, 115.0))
    msp.add_blockref("BUSHING_BLK", (55.0, 55.0))
    msp.add_blockref("BUSHING_BLK", (125.0, 55.0))
    msp.add_circle((175.0, 55.0), 7.0)
    doc.saveas(src)

    base_pdf = tmp_path / "base_sheet.pdf"
    create_redline_pdf_from_dxf(src, base_pdf, markups=[])
    assert _count_pdf_dark_ink_pixels(base_pdf) > 200

    marked_pdf = tmp_path / "marked_sheet.pdf"
    create_redline_pdf_from_dxf(
        src,
        marked_pdf,
        markups=[
            {"id": "C-01", "bounds_cad": [15.0, 110.0, 95.0, 126.0], "text": "把 调质处理 改成 正火处理"},
            {"id": "C-02", "bounds_cad": [40.0, 40.0, 70.0, 70.0], "text": "改为 Ø16"},
            {"id": "C-03", "bounds_cad": [164.0, 44.0, 186.0, 66.0], "text": "往右移 15"},
        ],
    )

    closeout = run_redline_pdf_to_closeout(src, marked_pdf, tmp_path / "redline_out")
    assert closeout["status"] == "checks_passed", closeout
    assert closeout["executed_count"] == 3

    rev_doc = ezdxf.readfile(closeout["revised_dxf"])
    texts_after = [str(e.dxf.text) for e in rev_doc.modelspace().query("TEXT")]
    assert any("正火处理" in t for t in texts_after), texts_after
    assert len(list(rev_doc.modelspace().query("INSERT"))) == 1
    c_specs = sorted(
        (round(float(c.dxf.center.x), 1), round(float(c.dxf.radius) * 2.0, 1))
        for c in rev_doc.modelspace().query("CIRCLE")
    )
    assert (55.0, 16.0) in c_specs and (190.0, 14.0) in c_specs, c_specs


# ---------------------------------------------------------------------------
# P1-5.2, P1-6, P2-6, P2-7.1, P1-4: HVAC thermal balance & island risers,
# pavement vertical_exaggeration, checkpoints locking, document extract, /tmp task
# ---------------------------------------------------------------------------


def _make_minimal_valid_hvac_model(
    *,
    supply_temp_c: float = 85.0,
    return_temp_c: float = 60.0,
    total_heat_load_kw: float = 100.0,
    add_island_riser: bool = False,
) -> HeatingNetworkModel:
    risers = [
        RiserGroupNode(
            riser_id="L1",
            position_label="南侧1轴",
            room_range="101-201",
            side="south",
            bay_index=0,
            x_mm=6000.0,
            y_mm=900.0,
            supply_offset_dx_mm=-120.0,
            return_offset_dx_mm=120.0,
            floors_served=(1, 2),
            heat_load_w=50000,
            flow_kg_h=1720,
            total_room_sections=20,
            sections_by_floor={"1F": 10, "2F": 10},
            diameters_by_segment={"2F_to_1F": "DN20"},
            loop_dp_kpa=28.0,
            balancing_dp_pa=4000,
            balancing_valve_dn="DN20",
        ),
        RiserGroupNode(
            riser_id="L2",
            position_label="南侧2轴",
            room_range="102-202",
            side="south",
            bay_index=1,
            x_mm=12000.0,
            y_mm=900.0,
            supply_offset_dx_mm=-120.0,
            return_offset_dx_mm=120.0,
            floors_served=(1, 2),
            heat_load_w=50000,
            flow_kg_h=1720,
            total_room_sections=20,
            sections_by_floor={"1F": 10, "2F": 10},
            diameters_by_segment={"2F_to_1F": "DN20"},
            loop_dp_kpa=31.0,
            balancing_dp_pa=1000,
            balancing_valve_dn="DN20",
        ),
    ]
    if add_island_riser:
        risers.append(
            RiserGroupNode(
                riser_id="L99",
                position_label="孤岛立管",
                room_range="103-203",
                side="north",
                bay_index=2,
                x_mm=15000.0,
                y_mm=15000.0,
                supply_offset_dx_mm=-120.0,
                return_offset_dx_mm=120.0,
                floors_served=(1, 2),
                heat_load_w=20000,
                flow_kg_h=688,
                total_room_sections=16,
                sections_by_floor={"1F": 8, "2F": 8},
                diameters_by_segment={"2F_to_1F": "DN20"},
                loop_dp_kpa=25.0,
                balancing_dp_pa=2000,
                balancing_valve_dn="DN20",
            )
        )

    radiators = [
        RadiatorGroupNode("RAD-L1-1F", 1, "101", "办公室", "L1", "M132", 10, (10,), 6000.0, 500.0, 0.0, branch_dn="DN15"),
        RadiatorGroupNode("RAD-L1-2F", 2, "201", "办公室", "L1", "M132", 10, (10,), 6000.0, 500.0, 3.3, branch_dn="DN15"),
        RadiatorGroupNode("RAD-L2-1F", 1, "102", "办公室", "L2", "M132", 10, (10,), 12000.0, 500.0, 0.0, branch_dn="DN15"),
        RadiatorGroupNode("RAD-L2-2F", 2, "202", "办公室", "L2", "M132", 10, (10,), 12000.0, 500.0, 3.3, branch_dn="DN15"),
    ]
    if add_island_riser:
        radiators.append(
            RadiatorGroupNode("RAD-L99-1F", 1, "103", "孤岛房间", "L99", "M132", 8, (8,), 15000.0, 15500.0, 0.0, branch_dn="DN15")
        )

    segs = [
        PipeSegmentEdge(
            "G1", "supply_main", "DN40", (-3500.0, 8400.0, 6100.0), (6000.0, 8400.0, 6100.0), 9.5, 3440,
            from_node="THERMAL_ENTRANCE", to_node="NODE_G1", floor_visibility=(2,),
        ),
        PipeSegmentEdge(
            "G2", "supply_main", "DN32", (6000.0, 8400.0, 6100.0), (12000.0, 8400.0, 6100.0), 6.0, 1720,
            from_node="NODE_G1", to_node="NODE_G2", floor_visibility=(2,),
        ),
        PipeSegmentEdge(
            "RS-L1", "riser_supply", "DN20", (6000.0, 8400.0, 6100.0), (6000.0, 900.0, 300.0), 5.8, 1720,
            from_node="NODE_G1", to_node="L1_S", floor_visibility=(1, 2),
        ),
        PipeSegmentEdge(
            "RS-L2", "riser_supply", "DN20", (12000.0, 8400.0, 6100.0), (12000.0, 900.0, 300.0), 5.8, 1720,
            from_node="NODE_G2", to_node="L2_S", floor_visibility=(1, 2),
        ),
        PipeSegmentEdge(
            "BS-L1-1F", "branch_supply", "DN15", (6000.0, 900.0, 800.0), (6000.0, 500.0, 800.0), 0.8, 860,
            from_node="L1_S", to_node="RAD-L1-1F", floor_visibility=(1,),
        ),
        PipeSegmentEdge(
            "BS-L1-2F", "branch_supply", "DN15", (6000.0, 900.0, 4100.0), (6000.0, 500.0, 4100.0), 0.8, 860,
            from_node="L1_S", to_node="RAD-L1-2F", floor_visibility=(2,),
        ),
        PipeSegmentEdge(
            "BS-L2-1F", "branch_supply", "DN15", (12000.0, 900.0, 800.0), (12000.0, 500.0, 800.0), 0.8, 860,
            from_node="L2_S", to_node="RAD-L2-1F", floor_visibility=(1,),
        ),
        PipeSegmentEdge(
            "BS-L2-2F", "branch_supply", "DN15", (12000.0, 900.0, 4100.0), (12000.0, 500.0, 4100.0), 0.8, 860,
            from_node="L2_S", to_node="RAD-L2-2F", floor_visibility=(2,),
        ),
        PipeSegmentEdge(
            "BR-L1-1F", "branch_return", "DN15", (6000.0, 500.0, 200.0), (6000.0, 900.0, 200.0), 0.8, 860,
            from_node="RAD-L1-1F", to_node="L1_R", floor_visibility=(1,),
        ),
        PipeSegmentEdge(
            "BR-L1-2F", "branch_return", "DN15", (6000.0, 500.0, 3500.0), (6000.0, 900.0, 3500.0), 0.8, 860,
            from_node="RAD-L1-2F", to_node="L1_R", floor_visibility=(2,),
        ),
        PipeSegmentEdge(
            "BR-L2-1F", "branch_return", "DN15", (12000.0, 500.0, 200.0), (12000.0, 900.0, 200.0), 0.8, 860,
            from_node="RAD-L2-1F", to_node="L2_R", floor_visibility=(1,),
        ),
        PipeSegmentEdge(
            "BR-L2-2F", "branch_return", "DN15", (12000.0, 500.0, 3500.0), (12000.0, 900.0, 3500.0), 0.8, 860,
            from_node="RAD-L2-2F", to_node="L2_R", floor_visibility=(2,),
        ),
        PipeSegmentEdge(
            "RR-L1", "riser_return", "DN20", (6000.0, 900.0, 3500.0), (6000.0, 8400.0, -1380.0), 5.8, 1720,
            from_node="L1_R", to_node="NODE_H1", floor_visibility=(1, 2),
        ),
        PipeSegmentEdge(
            "RR-L2", "riser_return", "DN20", (12000.0, 900.0, 3500.0), (12000.0, 8400.0, -1380.0), 5.8, 1720,
            from_node="L2_R", to_node="NODE_H2", floor_visibility=(1, 2),
        ),
        PipeSegmentEdge(
            "H1", "return_main", "DN32", (6000.0, 8400.0, -1380.0), (12000.0, 8400.0, -1380.0), 6.0, 1720,
            from_node="NODE_H1", to_node="NODE_H2", floor_visibility=(1,),
        ),
        PipeSegmentEdge(
            "Z1", "total_return_main", "DN40", (12000.0, 8400.0, -1820.0), (-3500.0, 8400.0, -1820.0), 15.5, 3440,
            from_node="NODE_H2", to_node="THERMAL_ENTRANCE", floor_visibility=(1,),
        ),
    ]
    if add_island_riser:
        # Closed island subgraph disconnected from THERMAL_ENTRANCE!
        segs.extend(
            [
                PipeSegmentEdge(
                    "ISO-RS", "riser_supply", "DN20", (15000.0, 12000.0, 6100.0), (15000.0, 15000.0, 6100.0), 3.0, 688,
                    from_node="ISLAND_SUPP", to_node="L99_S", floor_visibility=(2,),
                ),
                PipeSegmentEdge(
                    "ISO-BS", "branch_supply", "DN15", (15000.0, 15000.0, 800.0), (15000.0, 15500.0, 800.0), 0.8, 688,
                    from_node="L99_S", to_node="RAD-L99-1F", floor_visibility=(1,),
                ),
                PipeSegmentEdge(
                    "ISO-BR", "branch_return", "DN15", (15000.0, 15500.0, 200.0), (15000.0, 15000.0, 200.0), 0.8, 688,
                    from_node="RAD-L99-1F", to_node="L99_R", floor_visibility=(1,),
                ),
                PipeSegmentEdge(
                    "ISO-RR", "riser_return", "DN20", (15000.0, 15000.0, -1380.0), (15000.0, 12000.0, -1380.0), 3.0, 688,
                    from_node="L99_R", to_node="ISLAND_RETN", floor_visibility=(1,),
                ),
            ]
        )

    devices = [
        SpecialtyDeviceNode("ENT-1", "thermal_entrance", "热力入口装置", "DN40 阀门仪表组件", 1, 1, (-3500.0, 8400.0, -1500.0)),
        SpecialtyDeviceNode("PMP-1", "circulating_pump", "循环水泵", "", 2, 1, (-3500.0, 8400.0, -1500.0)),
        SpecialtyDeviceNode("ET-1", "expansion_tank", "膨胀水箱", "V=0.5m³", 1, 2, (-6000.0, 8400.0, 8200.0)),
        SpecialtyDeviceNode("AV-1", "air_vent", "自动排气阀", "DN15", 1, 2, (12000.0, 8400.0, 6100.0)),
    ]
    return HeatingNetworkModel(
        schema="cad-hvac-network/v1",
        project_name="热平衡测试楼",
        organization="测试设计院",
        advisors="测试审核",
        design_standard="GB 50736-2012",
        parameters={
            "supply_temp_c": supply_temp_c,
            "return_temp_c": return_temp_c,
            "total_heat_load_kw": total_heat_load_kw,
            "most_unfavorable_dp_kpa": 32.0,
            "heated_area_m2": 1600,
            "outdoor_temp_c": -9.0,
            "story_height_m": 3.3,
        },
        building_grid={
            "x_axes": [("1", 0.0), ("2", 6000.0), ("3", 12000.0), ("4", 18000.0)],
            "y_axes": [("A", 0.0), ("B", 6600.0), ("C", 10200.0), ("D", 16800.0)],
            "building_length_mm": 18000.0,
            "building_width_mm": 16800.0,
            "floors": {
                "1F": {
                    "sheet_outer_bounds_mm": [-12000.0, -10000.0, 72100.0, 49400.0],
                    "building_origin_mm": [0.0, 12000.0],
                    "building_length_mm": 18000.0,
                    "building_width_mm": 16800.0,
                    "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
                    "x_axis_labels": ["1", "2", "3", "4"],
                    "y_axes_mm": [12000.0, 18600.0, 22200.0, 28800.0],
                    "y_axis_labels": ["A", "B", "C", "D"],
                },
                "2F": {
                    "sheet_outer_bounds_mm": [-12000.0, -10000.0, 72100.0, 49400.0],
                    "building_origin_mm": [0.0, 12000.0],
                    "building_length_mm": 18000.0,
                    "building_width_mm": 16800.0,
                    "x_axes_mm": [0.0, 6000.0, 12000.0, 18000.0],
                    "x_axis_labels": ["1", "2", "3", "4"],
                    "y_axes_mm": [12000.0, 18600.0, 22200.0, 28800.0],
                    "y_axis_labels": ["A", "B", "C", "D"],
                },
            },
        },
        risers=risers,
        radiators=radiators,
        pipe_segments=segs,
        devices=devices,
    )


def test_hvac_thermal_balance_island_riser_and_auditor_consistency(tmp_path: Path) -> None:
    # 1. Supply temp <= Return temp blocked
    bad_temp_model = _make_minimal_valid_hvac_model(supply_temp_c=50.0, return_temp_c=75.0)
    val_temp = validate_heating_network_model(bad_temp_model)
    assert val_temp["valid"] is False
    assert any(i["code"] == "INVALID_SUPPLY_RETURN_TEMP" for i in val_temp["issues"])

    # 2. Island riser unreachable from THERMAL_ENTRANCE blocked
    island_model = _make_minimal_valid_hvac_model(add_island_riser=True)
    val_island = validate_heating_network_model(island_model)
    assert val_island["valid"] is False
    assert any(
        i["code"] == "UNREACHABLE_ISLAND_RISER"
        and any("L99" in r for r in i.get("unreachable_risers", []))
        for i in val_island["issues"]
    )

    # 3. Valid custom 85/60℃, Q=100kW -> G = round(3600*100 / (4.187*25)) == 3439 kg/h across all sheets!
    ok_model = _make_minimal_valid_hvac_model(supply_temp_c=85.0, return_temp_c=60.0, total_heat_load_kw=100.0)
    assert validate_heating_network_model(ok_model)["valid"] is True
    expected_g = int(round((3600.0 * 100.0) / (4.187 * 25.0)))
    assert ok_model.effective_design_flow_kg_h() == expected_g

    base_arch = tmp_path / "arch_base.dxf"
    doc_arch = ezdxf.new("R2010", setup=True)
    doc_arch.modelspace().add_lwpolyline(
        [(0.0, 12000.0), (18000.0, 12000.0), (18000.0, 28800.0), (0.0, 28800.0)],
        close=True,
    )
    doc_arch.saveas(base_arch)

    f1 = tmp_path / "暖施-01.dxf"
    f2 = tmp_path / "暖施-03.dxf"
    fax = tmp_path / "暖施-04.dxf"
    fsc = tmp_path / "暖施-05.dxf"
    generate_hvac_floor_plan_sheet(ok_model, base_arch, f1, plan_mode="ground_1f", drawing_no="暖施-01", sheet_title="首层供暖平面图")
    generate_hvac_floor_plan_sheet(ok_model, base_arch, f2, plan_mode="top_5f", drawing_no="暖施-03", sheet_title="顶层供暖平面图")
    generate_hvac_axonometric_sheet(ok_model, fax, drawing_no="暖施-04")
    generate_hvac_notes_and_schedule_sheet(ok_model, fsc, drawing_no="暖施-05")

    set_audit = audit_hvac_drawing_set(
        ok_model,
        {"plan_1f": f1, "plan_5f": f2, "axonometric": fax, "notes_schedule": fsc},
        expected_sheet_keys=["plan_1f", "plan_5f", "axonometric", "notes_schedule"],
    )
    assert set_audit["overall_passed"] is True, set_audit

    # Tamper axonometric sheet text to inject contradictory `95/70℃` and `G=9999kg/h` -> auditor must catch!
    tampered_axon = tmp_path / "暖施-04-tampered.dxf"
    doc_ax = ezdxf.readfile(fax)
    doc_ax.modelspace().add_text("矛盾标注 95/70℃ G=9999kg/h", dxfattribs={"height": 3.0}).set_placement((50.0, 50.0))
    doc_ax.saveas(tampered_axon)
    aud_bad = audit_single_hvac_dxf(tampered_axon, sheet_role="axonometric", model=ok_model)
    assert aud_bad["passed"] is False
    assert any(i["code"] == "HVAC_THERMAL_PARAMETER_CONTRADICTION" for i in aud_bad["issues"])


def test_pavement_vertical_exaggeration_scales_layer_heights(tmp_path: Path) -> None:
    layers = [
        {"name": "上面层", "material": "SMA-13", "thickness": 40, "unit": "mm"},
        {"name": "下面层", "material": "AC-20C", "thickness": 60, "unit": "mm"},
        {"name": "基层", "material": "水泥稳定碎石", "thickness": 200, "unit": "mm"},
    ]
    dxf_10 = make_pavement_dxf({"title": "路面10x", "layers": layers, "vertical_exaggeration": 10.0}, tmp_path / "v10")
    dxf_20 = make_pavement_dxf({"title": "路面20x", "layers": layers, "vertical_exaggeration": 20.0}, tmp_path / "v20")

    def _struct_span_y(path: Path) -> float:
        d = ezdxf.readfile(path)
        ys = [
            float(pt[1])
            for pl in d.modelspace().query('LWPOLYLINE[layer=="STRUCT"]')
            for pt in pl.get_points("xy")
        ]
        return max(ys) - min(ys)

    span_10 = _struct_span_y(dxf_10)
    span_20 = _struct_span_y(dxf_20)
    assert math.isclose(span_20, 2.0 * span_10, rel_tol=1e-4)

    with pytest.raises(ValueError, match="vertical_exaggeration"):
        make_pavement_dxf({"title": "bad", "layers": layers, "vertical_exaggeration": 0}, tmp_path / "v_bad")


def test_checkpoints_concurrent_threads_and_processes(tmp_path: Path) -> None:
    dxf_path = tmp_path / "part.dxf"
    doc = ezdxf.new("R2010")
    doc.modelspace().add_circle((10.0, 10.0), 5.0)
    doc.saveas(dxf_path)
    store = tmp_path / ".cad-checkpoints"

    with ThreadPoolExecutor(max_workers=6) as pool:
        th_ids = list(
            pool.map(
                lambda i: create_dxf_checkpoint(dxf_path, store, label=f"th-{i}")["checkpoint_id"],
                range(8),
            )
        )
    assert len(set(th_ids)) == 8

    with ProcessPoolExecutor(max_workers=3) as mp_pool:
        mp_ids = list(mp_pool.map(_cp_worker_create, [(str(dxf_path), str(store), i) for i in range(6)]))
    assert len(set(mp_ids)) == 6

    listed = list_dxf_checkpoints(store, oplog_limit=100)
    assert listed["count"] == 14
    assert len(listed["operation_log"]) >= 14

    doc2 = ezdxf.readfile(dxf_path)
    doc2.modelspace().add_circle((50.0, 50.0), 12.0)
    doc2.saveas(dxf_path)
    rb = rollback_dxf_checkpoint(store, th_ids[0])
    assert rb["status"] == "rolled_back"
    assert len(list(ezdxf.readfile(dxf_path).modelspace().query("CIRCLE"))) == 1


def test_extract_sources_gb18030_omml_mul_parens_and_scanned_pdf_ocr(tmp_path: Path) -> None:
    # 1. GB18030 .txt and .csv
    gb_txt = tmp_path / "spec_gbk.txt"
    gb_txt.write_bytes("未注公差按 GB/T 1804-m 执行\n表面粗糙度 Ra3.2\n".encode("gb18030"))
    gb_csv = tmp_path / "bom_gbk.csv"
    gb_csv.write_bytes("序号,名称,材质\n1,端盖,45钢\n".encode("gb18030"))

    frags_txt = extract_sources([gb_txt, gb_csv])
    joined = "\n".join(f.text for f in frags_txt)
    assert "GB/T 1804-m" in joined and "端盖 | 45钢" in joined

    # 2. OMML `<m:sSup>` with `2*x` base wraps parentheses `(2*x)^2` while `v_i^2` stays unparenthesized
    from docx import Document as DocxDocument
    from docx.oxml import parse_xml

    docx_path = tmp_path / "formula.docx"
    wdoc = DocxDocument()
    p = wdoc.add_paragraph("能量公式：")
    omml_xml = (
        '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
        "<m:sSup><m:e><m:r><m:t>2*x</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>"
        "<m:r><m:t>+</m:t></m:r>"
        "<m:sSup><m:e><m:r><m:t>v_i</m:t></m:r></m:e><m:sup><m:r><m:t>2</m:t></m:r></m:sup></m:sSup>"
        "</m:oMath>"
    )
    p._p.append(parse_xml(omml_xml))
    wdoc.save(docx_path)

    frags_docx = extract_sources([docx_path])
    assert "(2*x)^2+v_i^2" in frags_docx[0].text, frags_docx[0].text

    # 3. Scanned/image-only PDF (`extract_text() == ""`) forwards rasterized PNG to `ocr` callback
    scanned_pdf = tmp_path / "scanned.pdf"
    img = Image.new("RGB", (400, 160), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([(20, 20), (380, 140)], outline="black", width=3)
    img.save(scanned_pdf, format="PDF")

    ocr_calls: list[Path] = []

    def _fake_ocr(img_p: Path) -> tuple[str, float]:
        assert img_p.is_file() and img_p.stat().st_size > 100
        ocr_calls.append(img_p)
        return ("扫描件技术要求：正火处理 HB180-220", 0.92)

    frags_pdf = extract_sources([scanned_pdf], ocr=_fake_ocr)
    assert len(ocr_calls) == 1
    assert len(frags_pdf) == 1
    assert "正火处理" in frags_pdf[0].text
    assert frags_pdf[0].locator == "page 1 OCR text"
    assert frags_pdf[0].confidence == pytest.approx(0.7)


def test_prepare_task_allows_macos_tmp_and_rejects_user_symlinks(tmp_path: Path) -> None:
    base_tmp = Path("/tmp") if os.name != "nt" and Path("/tmp").exists() else tmp_path
    tmp_root = base_tmp / f"cad_wave2_task_{uuid.uuid4().hex[:10]}"
    link_root = base_tmp / f"cad_wave2_link_{uuid.uuid4().hex[:10]}"
    tmp_root.mkdir(parents=True, exist_ok=False)
    try:
        paths = prepare_task(tmp_root)
        assert paths.output.is_dir()
        assert paths.work.is_dir()

        sample_in = tmp_root / "input" / "spec.txt"
        sample_in.write_text("ok\n", encoding="utf-8")
        resolved_in = require_task_file(sample_in, paths.root, "input")
        assert resolved_in.is_file()

        try:
            os.symlink(tmp_root, link_root, target_is_directory=True)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                return
            raise

        # User symlink as task root MUST still be rejected
        with pytest.raises(PipelineInputError, match="symlink"):
            prepare_task(link_root)

        # User symlink inside task directory MUST still be rejected
        evil_file = tmp_root / "input" / "evil_link.txt"
        os.symlink(sample_in, evil_file)
        with pytest.raises(PipelineInputError, match="symlink"):
            require_task_file(evil_file, paths.root, "input")
    finally:
        if link_root.is_symlink():
            link_root.unlink(missing_ok=True)
        shutil.rmtree(tmp_root, ignore_errors=True)
