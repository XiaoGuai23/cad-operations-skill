"""Wave 3A integration suite: layout/inspection collision parity, stepped-shaft & ISO 286 fits,
housing counterbore disambiguation, ribbed-bracket interference, inverse-scale DFM, and GD&T fonts.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import ezdxf
from fontTools.ttLib import TTFont
import pytest

from cad_skill_core.documents.spec_compiler import compile_spec_from_files
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.geometry.parametric import (
    RibbedBracketParameters,
    verify_orthographic_consistency,
)
from cad_skill_core.inspection import GenerationContext, inspect_drawing, run_repair_loop
from cad_skill_core.inspection.tolerance_and_dfm import (
    audit_fit_and_gdt_on_dxf,
    audit_mechanical_dfm,
)
from cad_skill_core.layout.annotations import (
    allowed_annotation_pair,
    apply_annotations,
    dimension_text_overlaps_unrelated_view_contour,
)
from cad_skill_core.layout.models import AnnotationLayout, Bounds
from cad_skill_core.layout.plan import plan_layout
from cad_skill_core.pipeline import PipelineOptions, _resolve_fonts, run_task
from cad_skill_core.schema.io import save_spec
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import load_standard
from cad_skill_core.web_assets import resolve_knowledge_dir


def _standard():
    return load_standard(resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml")


# ===========================================================================
# 1. 【P1-3】 Unified Collision Rules, DIMENSION Avoidance & Scale Step-Down
# ===========================================================================


def test_p1_3_unified_allowed_pair_blocks_text_or_dimline_collisions_and_allows_clean_stagger() -> None:
    # 1. Staggered horizontal linear dimensions (>= 7.5 mm track delta) with disjoint text/dimline -> allowed
    d_inner = AnnotationLayout(
        kind="dimension",
        text="60",
        bounds=Bounds(100.0, 82.0, 160.0, 90.0),
        layer="DIM",
        points=((100.0, 90.0), (160.0, 82.0)),
        annotation_id="dimension-1",
        group_id="dimension-1",
        owner_view="front",
        dim_kind="aligned",
    )
    d_outer_clean = AnnotationLayout(
        kind="dimension",
        text="120",
        bounds=Bounds(70.0, 72.0, 190.0, 90.0),
        layer="DIM",
        points=((70.0, 90.0), (190.0, 72.0)),
        annotation_id="dimension-2",
        group_id="dimension-2",
        owner_view="front",
        dim_kind="aligned",
    )
    assert allowed_annotation_pair(d_inner, d_outer_clean) is True

    # 2. Concentric radial dimensions: >= 18 deg separation with clean callouts -> allowed; < 18 deg -> rejected
    r1 = AnnotationLayout(
        kind="dimension",
        text="⌀40",
        bounds=Bounds(80.0, 80.0, 130.0, 130.0),
        layer="DIM",
        points=((100.0, 100.0), (25.0, 18.0)),
        radius=20.0,
        annotation_id="dimension-3",
        group_id="dimension-3",
        owner_view="top",
        dim_kind="diameter",
    )
    r2_clean = replace(
        r1,
        text="⌀80",
        points=((100.0, 100.0), (135.0, 18.0)),
        radius=40.0,
        annotation_id="dimension-4",
        group_id="dimension-4",
    )
    r2_too_close_angle = replace(
        r2_clean,
        points=((100.0, 100.0), (32.0, 18.0)),  # delta = 7 deg < 18 deg
    )
    assert allowed_annotation_pair(r1, r2_clean) is True
    assert allowed_annotation_pair(r1, r2_too_close_angle) is False

    # 3. Rendered DXF DIMENSION entities where outer MTEXT overlaps inner dimension line body -> rejected!
    doc_pair = ezdxf.new("R2018")
    msp_pair = doc_pair.modelspace()
    dim_a = msp_pair.add_aligned_dim((100.0, 90.0), (160.0, 90.0), -8.0, text="60")
    dim_a.render()
    dim_b = msp_pair.add_aligned_dim((70.0, 90.0), (190.0, 90.0), -16.0, text="120")
    dim_b.set_location((130.0, 82.0), leader=False)  # Force outer MTEXT right onto inner dim line y=82!
    dim_b.render()
    ents_pair = list(msp_pair)
    assert (
        allowed_annotation_pair(
            d_inner,
            d_outer_clean,
            first_entity=ents_pair[0],
            second_entity=ents_pair[1],
        )
        is False
    )


def test_p1_3_repair_loop_auto_steps_down_standard_scale_on_overflow_without_mutating_payload(
    tmp_path: Path,
) -> None:
    task_dir = tmp_path / "overflow_stepdown"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)

    # Large 360 x 220 x 130 part forced onto A3 @ 1:1 -> must overflow iter 01 and auto-step down scale!
    brief = task_dir / "input" / "brief.md"
    brief.write_text(
        "# 大型轴承座\n"
        "图号：OVF-W3A-01\n"
        "图幅：A3\n"
        "比例：1:1\n"
        "材料：HT250\n"
        "底板长：360 mm\n"
        "底板宽：220 mm\n"
        "高度：130 mm\n"
        "底板厚：26 mm\n"
        "轴承孔：Φ70H7\n"
        "安装孔：4×Φ16，沉孔Φ24深10\n",
        encoding="utf-8",
    )
    spec = compile_spec_from_files([brief], output_path=task_dir / "work" / "drawing-spec.json")
    assert spec.sheet.size == "A3"
    assert spec.sheet.scale == "1:1"
    orig_dims = [d.model_dump(mode="json") for d in spec.dimensions]

    std = _standard()
    fonts = _resolve_fonts(spec, PipelineOptions())
    res = run_repair_loop(GenerationContext(spec, std, fonts, task_dir / "work" / "repair_run"), max_iterations=3)
    assert res.status == "passed"
    assert res.iterations >= 2
    assert res.spec.sheet.scale != "1:1"
    assert [d.model_dump(mode="json") for d in res.spec.dimensions] == orig_dims

    iter1_audit = json.loads(
        (task_dir / "work" / "repair_run" / "iterations" / "01" / "audit.json").read_text(encoding="utf-8")
    )
    assert any(iss["code"] == "LAYOUT_SCALE_OVERFLOW" for iss in iter1_audit["issues"])


def test_p1_3_repair_dimension_adjustment_preserves_exact_defpoint_measurements(tmp_path: Path) -> None:
    task_dir = tmp_path / "dim_avoid"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    brief = task_dir / "input" / "brief.md"
    brief.write_text(
        "# 法兰盘\n材料：45钢\n外径：160 mm\n内孔：50 mm\n厚度：20 mm\n节圆直径：120 mm\n安装孔：4×Φ14\n",
        encoding="utf-8",
    )
    spec = compile_spec_from_files([brief], output_path=task_dir / "work" / "drawing-spec.json")
    std = _standard()
    fonts = _resolve_fonts(spec, PipelineOptions())
    src_dxf = tmp_path / "src.dxf"
    write_dxf(spec, std, fonts, src_dxf)
    doc = ezdxf.readfile(src_dxf)
    plan = plan_layout(spec, std)
    finalized = apply_annotations(doc, plan, spec, std, fonts)

    from cad_skill_core.inspection.repair import _apply_dimension_adjustment, _step_dimension_adjustment

    aligned_dim = next(a for a in finalized.annotations if a.kind == "dimension" and a.dim_kind == "aligned")
    adj = _step_dimension_adjustment(aligned_dim, {}, 1.0)
    moved_dim = _apply_dimension_adjustment(aligned_dim, finalized, adj)
    # Measured X span (engineering payload) stays 100% identical while track Y steps outward
    assert abs(moved_dim.points[1][0] - moved_dim.points[0][0]) == pytest.approx(
        abs(aligned_dim.points[1][0] - aligned_dim.points[0][0])
    )
    assert moved_dim.points[1][1] != aligned_dim.points[1][1]


# ===========================================================================
# 2. 【P1-4】 Stepped-Shaft Fits, ISO 286 Auto-Lookup & Housing Counterbores
# ===========================================================================


def test_p1_4_stepped_shaft_parses_toleranced_steps_bore_and_total_length_end_to_end(
    tmp_path: Path,
) -> None:
    task_dir = tmp_path / "stepped_shaft_tol"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    brief = task_dir / "input" / "shaft.md"
    brief.write_text(
        "# 精密减速器输出阶梯轴\n"
        "图号：SHF-W3A-01\n"
        "材料：40Cr\n"
        "轴段1：Φ30k6×50\n"
        "轴段2：Φ42(+0.025/0)×65\n"
        "轴段3：Φ25g6×45±0.05\n"
        "中心通孔：Φ14(+0.027/0)\n"
        "总长：160±0.1 mm\n"
        "技术要求：调质处理 HRC28-32，其余表面粗糙度 Ra 3.2。\n",
        encoding="utf-8",
    )

    spec = compile_spec_from_files([brief], output_path=task_dir / "work" / "drawing-spec.json")
    assert spec.validation.missing == []
    assert spec.validation.conflicts == []
    assert spec.geometry.parameters["bore_diameter_mm"] == pytest.approx(14.0)
    assert spec.geometry.parameters["iso_tolerance_zones"]["step_1_dia"] == "k6"
    assert spec.geometry.parameters["iso_tolerance_zones"]["step_3_dia"] == "g6"

    by_pkey = {d.param_key: d for d in spec.dimensions if d.param_key}
    assert by_pkey["step_1_dia"].tolerance_upper == pytest.approx(0.015)
    assert by_pkey["step_1_dia"].tolerance_lower == pytest.approx(0.002)
    assert by_pkey["step_2_dia"].tolerance_upper == pytest.approx(0.025)
    assert by_pkey["step_2_dia"].tolerance_lower == pytest.approx(0.0)
    assert by_pkey["step_3_dia"].tolerance_upper == pytest.approx(-0.007)
    assert by_pkey["step_3_dia"].tolerance_lower == pytest.approx(-0.02)
    assert by_pkey["step_3_len"].tolerance_upper == pytest.approx(0.05)
    assert by_pkey["step_3_len"].tolerance_lower == pytest.approx(-0.05)
    assert by_pkey["bore_diameter"].tolerance_upper == pytest.approx(0.027)
    assert by_pkey["bore_diameter"].tolerance_lower == pytest.approx(0.0)
    assert by_pkey["width"].tolerance_upper == pytest.approx(0.1)
    assert by_pkey["width"].tolerance_lower == pytest.approx(-0.1)

    res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert res.status == "partial"
    audit = json.loads(res.audit_path.read_text(encoding="utf-8"))
    assert audit["summary"]["errors"] == 0

    dxf_doc = ezdxf.readfile(task_dir / "output" / "drawing.dxf")
    dim_texts = [str(e.dxf.get("text", "")) for e in dxf_doc.modelspace() if e.dxftype() == "DIMENSION"]
    joined_dims = " | ".join(dim_texts)
    assert "⌀30k6(+0.015/+0.002)" in joined_dims
    assert "⌀25g6(-0.007/-0.02)" in joined_dims
    assert "⌀42" in joined_dims
    assert "⌀14" in joined_dims

    fit_audit = audit_fit_and_gdt_on_dxf(task_dir / "output" / "drawing.dxf")
    assert fit_audit["status"] == "passed"


def test_p1_4_iso_hole_zone_unparenthesized_tol_and_bolt_hole_tolerance_upgrade(
    tmp_path: Path,
) -> None:
    task_dir = tmp_path / "flange_iso_upgrade"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    brief = task_dir / "input" / "flange.md"
    brief.write_text(
        "# 高精度连接法兰\n"
        "图号：FLG-W3A-02\n"
        "材料：304不锈钢\n"
        "外径：Φ160 0/-0.025\n"
        "内孔：Φ40H7\n"
        "厚度：20 +0.05/-0.02\n"
        "节圆直径：Φ120±0.1\n"
        "安装孔：6×Φ12\n"
        "螺栓孔径：Φ12±0.1\n",
        encoding="utf-8",
    )

    spec = compile_spec_from_files([brief], output_path=task_dir / "work" / "drawing-spec.json")
    assert spec.validation.missing == []
    assert spec.validation.conflicts == []

    by_pkey = {d.param_key: d for d in spec.dimensions if d.param_key}
    # Φ40H7 -> +0.025 / 0
    assert by_pkey["bore_diameter"].tolerance_upper == pytest.approx(0.025)
    assert by_pkey["bore_diameter"].tolerance_lower == pytest.approx(0.0)
    # Unparenthesized deviations
    assert by_pkey["outer_diameter"].tolerance_upper == pytest.approx(0.0)
    assert by_pkey["outer_diameter"].tolerance_lower == pytest.approx(-0.025)
    assert by_pkey["thickness"].tolerance_upper == pytest.approx(0.05)
    assert by_pkey["thickness"].tolerance_lower == pytest.approx(-0.02)
    # Upgraded from (None, None) on `6×Φ12` to (+0.1, -0.1) from `螺栓孔径：Φ12±0.1`!
    assert by_pkey["hole_diameter"].tolerance_upper == pytest.approx(0.1)
    assert by_pkey["hole_diameter"].tolerance_lower == pytest.approx(-0.1)

    res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert res.status == "partial"
    dxf_doc = ezdxf.readfile(task_dir / "output" / "drawing.dxf")
    dim_texts = [str(e.dxf.get("text", "")) for e in dxf_doc.modelspace() if e.dxftype() == "DIMENSION"]
    joined_dims = " | ".join(dim_texts)
    assert "⌀40H7(+0.025/0)" in joined_dims
    assert "6×⌀12±0.1" in joined_dims


def test_p1_4_bearing_housing_counterbore_never_conflicts_with_base_depth(tmp_path: Path) -> None:
    task_dir = tmp_path / "bearing_housing"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    brief = task_dir / "input" / "housing.md"
    brief.write_text(
        "# 轴承座零件图\n"
        "图号：HSG-W3A-03\n"
        "材料：HT200\n"
        "底板长：160 mm\n"
        "底板宽：110 mm\n"
        "高度：75 mm\n"
        "底板厚：18 mm\n"
        "轴承孔：Φ50H7\n"
        "安装孔：4×Φ12，沉孔Φ18深6\n",
        encoding="utf-8",
    )

    spec = compile_spec_from_files([brief], output_path=task_dir / "work" / "drawing-spec.json")
    assert spec.validation.conflicts == []
    assert spec.validation.missing == []
    assert spec.geometry.parameters["part_family"] == "compound-plate"
    assert spec.geometry.parameters["depth"] == pytest.approx(110.0)
    assert spec.geometry.parameters["counterbore_diameter"] == pytest.approx(18.0)
    assert spec.geometry.parameters["counterbore_depth"] == pytest.approx(6.0)
    assert verify_orthographic_consistency(spec.geometry.entities, spec.geometry.view_entity_indices) == []

    res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert res.status == "partial"
    audit = json.loads(res.audit_path.read_text(encoding="utf-8"))
    assert audit["summary"]["errors"] == 0

    dxf_doc = ezdxf.readfile(task_dir / "output" / "drawing.dxf")
    dim_texts = [str(e.dxf.get("text", "")) for e in dxf_doc.modelspace() if e.dxftype() == "DIMENSION"]
    joined_dims = " | ".join(dim_texts)
    assert "⌀50H7(+0.025/0)" in joined_dims
    assert "沉孔⌀18深6" in joined_dims


# ===========================================================================
# 3. 【P2-1】 Ribbed Bracket Interference, Broken-Wall DFM & Inverse View Scale
# ===========================================================================


def test_p2_1_ribbed_bracket_rejects_oversized_boss_hole_and_rib_hole_interference(
    tmp_path: Path,
) -> None:
    # 1. boss_hole_diameter (95 mm) > base_width (80 mm)
    with pytest.raises(ValueError, match="boss_hole_diameter"):
        RibbedBracketParameters(
            base_length=130.0,
            base_width=80.0,
            total_height=120.0,
            boss_hole_diameter=95.0,
        )

    # 2. Base mounting hole (22 mm) collides with central stiffening rib (24 mm) on base_width=60 mm
    with pytest.raises(ValueError, match="interferes with central stiffening rib"):
        RibbedBracketParameters(
            base_length=130.0,
            base_width=60.0,
            total_height=92.0,
            rib_thickness=24.0,
            mount_hole_diameter=22.0,
        )

    # 3. Compiler surfaces conflict cleanly in `spec.validation.conflicts`
    brief = tmp_path / "bad_bracket.md"
    brief.write_text(
        "# 带加强筋直角支座\n材料：Q235B\n底板长：130 mm\n底板宽：60 mm\n总高：92 mm\n筋厚：24 mm\n安装孔径：22 mm\n",
        encoding="utf-8",
    )
    bad_spec = compile_spec_from_files([brief])
    assert any("ribbed-bracket geometric constraint violation" in c for c in bad_spec.validation.conflicts)


def test_p2_1_dfm_catches_0_5mm_thin_rim_and_broken_wall_and_pipeline_emits_dfm_audit(
    tmp_path: Path,
) -> None:
    # 1. Eccentric 0.5 mm thin wall (R_outer=70, x_hole=63.5, r_hole=6 -> 70 - 63.5 - 6 = 0.5 mm < 2.0 mm)
    thin_dxf = tmp_path / "eccentric_0_5mm.dxf"
    doc1 = ezdxf.new("R2018")
    doc1.header["$INSUNITS"] = 4
    msp1 = doc1.modelspace()
    msp1.add_circle((0.0, 0.0), 70.0, dxfattribs={"layer": "OUTLINE"})
    msp1.add_circle((63.5, 0.0), 6.0, dxfattribs={"layer": "OUTLINE"})
    doc1.saveas(thin_dxf)

    res_thin = audit_mechanical_dfm(dxf_path=thin_dxf, min_wall_thickness_mm=2.0)
    assert res_thin["status"] == "failed"
    thin_hits = [i for i in res_thin["issues"] if i["code"] == "DFM_THIN_WALL_RISK"]
    assert any(abs(i["wall_mm"] - 0.5) < 1e-3 for i in thin_hits)

    # 2. Broken-through intersecting rim (R_outer=70, x_hole=65.0, r_hole=6 -> wall = -1.0 mm <= 0 mm!)
    breach_dxf = tmp_path / "eccentric_breach.dxf"
    doc2 = ezdxf.new("R2018")
    doc2.header["$INSUNITS"] = 4
    msp2 = doc2.modelspace()
    msp2.add_circle((0.0, 0.0), 70.0, dxfattribs={"layer": "OUTLINE"})
    msp2.add_circle((65.0, 0.0), 6.0, dxfattribs={"layer": "OUTLINE"})
    doc2.saveas(breach_dxf)

    res_breach = audit_mechanical_dfm(dxf_path=breach_dxf, min_wall_thickness_mm=2.0)
    assert res_breach["status"] == "failed"
    assert any(i["code"] == "DFM_THIN_WALL_RISK" and i["wall_mm"] < 0.0 for i in res_breach["issues"])

    # 3. Pipeline integration: `run_task` records `audit["dfm_audit"]` and `category="dfm"` warning
    task_dir = tmp_path / "pipe_dfm_task"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    spec_dict = {
        "schema_version": "1.0",
        "project": {"name": "偏心薄壁盘", "drawing_number": "DFM-W3A-01", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "zh"},
        "requirements": {
            "material": {"text": "45钢", "source_id": "s1"},
            "views": ["front"],
            "technical_notes": [{"text": "材料：45钢", "source_id": "s1"}],
        },
        "geometry": {
            "parameters": {},
            "entities": [
                {"kind": "circle", "layer": "OUTLINE", "center": [0.0, 0.0], "radius": 70.0, "source_id": "s1"},
                {"kind": "circle", "layer": "OUTLINE", "center": [63.5, 0.0], "radius": 6.0, "source_id": "s1"},
            ],
            "view_entity_indices": {"front": [0, 1]},
        },
        "dimensions": [
            {
                "kind": "diameter",
                "value": 140.0,
                "source_id": "s1",
                "owner_view": "front",
                "target_entity_index": 0,
                "orientation": "diameter",
                "prefix": "⌀",
            }
        ],
        "annotations": [],
        "parts_list": [],
        "provenance": [{"id": "s1", "file": "spec.md", "locator": "line 1", "confidence": 1.0}],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    }
    save_spec(DrawingSpec.model_validate(spec_dict), task_dir / "work" / "drawing-spec.json")
    (task_dir / "input" / "spec.md").write_text("材料：45钢\n", encoding="utf-8")

    pipe_res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert pipe_res.status == "partial"
    audit = json.loads(pipe_res.audit_path.read_text(encoding="utf-8"))
    assert "dfm_audit" in audit
    assert audit["dfm_audit"]["status"] == "failed"
    assert any(iss["code"] == "DFM_THIN_WALL_RISK" and iss["category"] == "dfm" for iss in audit["issues"])
    report_md = (task_dir / "output" / "audit-report.md").read_text(encoding="utf-8")
    assert "可制造性（DFM）审查" in report_md


def test_p2_1_inverse_view_scale_1_to_5_restores_5mm_true_wall_without_false_positive(
    tmp_path: Path,
) -> None:
    # Real cylinder: OD = 600 mm (R=300), ID = 590 mm (R=295) -> true wall = 5.0 mm >= 2.0 mm!
    # Drawn at 1:5 paper scale -> DXF circles have radii 60.0 mm and 59.0 mm (paper delta = 1.0 mm).
    scaled_dxf = tmp_path / "cylinder_600_590_1to5.dxf"
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    msp.add_circle((200.0, 150.0), 60.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((200.0, 150.0), 59.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_text("比例", dxfattribs={"layer": "TEXT", "height": 3.5}).set_placement((340.0, 20.0))
    msp.add_text("1:5", dxfattribs={"layer": "TEXT", "height": 3.5}).set_placement((360.0, 20.0))
    doc.saveas(scaled_dxf)

    # Auto-detected from titleblock ("比例" + "1:5")
    res_auto = audit_mechanical_dfm(dxf_path=scaled_dxf, min_wall_thickness_mm=2.0)
    assert res_auto["view_scale"] == pytest.approx(0.2)
    assert res_auto["physical_scale_to_mm"] == pytest.approx(5.0)
    assert res_auto["status"] == "passed", res_auto
    assert res_auto["issues"] == []

    # Also verify full pipeline `run_task` at scale="1:5" has zero false-positive DFM warnings
    task_dir = tmp_path / "cyl_1to5_task"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)
    spec_dict = {
        "schema_version": "1.0",
        "project": {"name": "大直径筒体", "drawing_number": "CYL-600", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:5", "title_block_language": "zh"},
        "requirements": {
            "material": {"text": "Q345B", "source_id": "s1"},
            "views": ["front"],
            "technical_notes": [{"text": "材料：Q345B", "source_id": "s1"}],
        },
        "geometry": {
            "parameters": {},
            "entities": [
                {"kind": "circle", "layer": "OUTLINE", "center": [0.0, 0.0], "radius": 300.0, "source_id": "s1"},
                {"kind": "circle", "layer": "OUTLINE", "center": [0.0, 0.0], "radius": 295.0, "source_id": "s1"},
            ],
            "view_entity_indices": {"front": [0, 1]},
        },
        "dimensions": [
            {
                "kind": "diameter",
                "value": 600.0,
                "source_id": "s1",
                "owner_view": "front",
                "target_entity_index": 0,
                "orientation": "diameter",
                "prefix": "⌀",
            }
        ],
        "annotations": [],
        "parts_list": [],
        "provenance": [{"id": "s1", "file": "cyl.md", "locator": "line 1", "confidence": 1.0}],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    }
    save_spec(DrawingSpec.model_validate(spec_dict), task_dir / "work" / "drawing-spec.json")
    (task_dir / "input" / "cyl.md").write_text("材料：Q345B\n", encoding="utf-8")

    pipe_res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert pipe_res.status == "partial"
    audit = json.loads(pipe_res.audit_path.read_text(encoding="utf-8"))
    assert audit["dfm_audit"]["status"] == "passed"
    assert not any(iss["category"] == "dfm" for iss in audit["issues"])


# ===========================================================================
# 4. 【P2-2】 Narrow `own-view-feature` Contour Check & Pure-English GD&T Fonts
# ===========================================================================


def test_p2_2_narrow_own_view_feature_rejects_mtext_overlapping_enclosing_outline_contour(
    tmp_path: Path,
) -> None:
    # Inner bore r=30 (`⌀60`) enclosed by outer circle r=42: default `extra_dist=0` places MTEXT right across r=42!
    spec_dict = {
        "schema_version": "1.0",
        "project": {"name": "Concentric Ring", "drawing_number": "RNG-01", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "en"},
        "requirements": {
            "material": {"text": "Steel 45", "source_id": "s1"},
            "views": ["front"],
            "technical_notes": [{"text": "Material: Steel 45", "source_id": "s1"}],
        },
        "geometry": {
            "parameters": {},
            "entities": [
                {"kind": "circle", "layer": "OUTLINE", "center": [0.0, 0.0], "radius": 42.0, "source_id": "s1"},
                {"kind": "circle", "layer": "OUTLINE", "center": [0.0, 0.0], "radius": 30.0, "source_id": "s1"},
            ],
            "view_entity_indices": {"front": [0, 1]},
        },
        "dimensions": [
            {
                "kind": "diameter",
                "value": 60.0,
                "source_id": "s1",
                "owner_view": "front",
                "target_entity_index": 1,
                "orientation": "diameter",
                "prefix": "⌀",
            }
        ],
        "annotations": [],
        "parts_list": [],
        "provenance": [{"id": "s1", "file": "ring.md", "locator": "line 1", "confidence": 1.0}],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    }
    spec = DrawingSpec.model_validate(spec_dict)
    std = _standard()
    fonts = _resolve_fonts(spec, PipelineOptions())

    # 1. Planner automatically steps `extra_dist > 0` outside the r=42 contour so `inspect_drawing` passes cleanly
    planned = plan_layout(spec, std)
    bore_ann = next(a for a in planned.annotations if a.kind == "dimension")
    assert bore_ann.points[1][1] > 0.0  # stepped outside enclosing contour!

    src_dxf = tmp_path / "ring_src.dxf"
    clean_dxf = tmp_path / "ring_clean.dxf"
    write_dxf(spec, std, fonts, src_dxf)
    doc = ezdxf.readfile(src_dxf)
    finalized = apply_annotations(doc, planned, spec, std, fonts)
    doc.saveas(clean_dxf)
    clean_rep = inspect_drawing(spec, clean_dxf, finalized, std, fonts)
    assert clean_rep.passed

    # 2. If forced back to `extra_dist=0` so MTEXT sits right on the outer r=42 circle, `checks.py` flags it!
    bad_doc = ezdxf.readfile(src_dxf)
    from cad_skill_core.layout.annotations import (
        _center_measured_source_geometry,
        _emit_measure,
        _install_missing_resources,
        _measure_document,
        _transform_source_entities,
    )

    _install_missing_resources(bad_doc, planned, fonts)
    _transform_source_entities(bad_doc, planned, spec)
    centered_plan = _center_measured_source_geometry(bad_doc, planned)
    forced_plan = replace(
        centered_plan,
        annotations=tuple(
            replace(a, points=(a.points[0], (45.0, 0.0))) if a.kind == "dimension" else a
            for a in centered_plan.annotations
        ),
    )
    bad_measured, bad_spans = _emit_measure(bad_doc, forced_plan)
    bad_final = _measure_document(bad_doc, bad_measured, bad_spans, capture_handles=True)
    bad_dxf = tmp_path / "ring_bad.dxf"
    bad_doc.saveas(bad_dxf)

    msp_list = list(bad_doc.modelspace())
    dim_idx = next(i for i, a in enumerate(bad_final.annotations) if a.kind == "dimension")
    s0, s1 = bad_spans[dim_idx]
    v_front = bad_final.views[0]
    assert dimension_text_overlaps_unrelated_view_contour(
        bad_final.annotations[dim_idx],
        msp_list[s0:s1],
        view=v_front,
        source_entities_with_indices=[(si, msp_list[si]) for si in v_front.source_indices],
        spec=spec,
    )
    bad_rep = inspect_drawing(spec, bad_dxf, bad_final, std, fonts)
    assert any(iss.code == "LAYOUT_VIEW_COLLISION" and iss.repairable for iss in bad_rep.issues)


def test_p2_2_pure_english_spec_with_gdt_and_roughness_selects_engineering_unicode_font(
    tmp_path: Path,
) -> None:
    task_dir = tmp_path / "en_gdt_part"
    (task_dir / "input").mkdir(parents=True)
    (task_dir / "work").mkdir(parents=True)

    spec_dict = {
        "schema_version": "1.0",
        "project": {"name": "Precision Spindle", "drawing_number": "SPD-EN-01", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "en"},
        "requirements": {
            "material": {"text": "42CrMo", "source_id": "s1"},
            "views": ["front"],
            "technical_notes": [{"text": "Material: 42CrMo", "source_id": "s1"}],
        },
        "geometry": {
            "parameters": {},
            "entities": [
                {
                    "kind": "polyline",
                    "layer": "OUTLINE",
                    "vertices": [[0.0, -25.0], [120.0, -25.0], [120.0, 25.0], [0.0, 25.0]],
                    "closed": True,
                    "source_id": "s1",
                }
            ],
            "view_entity_indices": {"front": [0]},
        },
        "dimensions": [
            {
                "kind": "linear",
                "value": 120.0,
                "source_id": "s1",
                "owner_view": "front",
                "target_entity_index": 0,
                "orientation": "horizontal",
            }
        ],
        "annotations": [],
        "parts_list": [],
        "surface_finishes": [
            {
                "value": "Ra 1.6",
                "source_id": "s1",
                "machining_required": True,
                "is_general": True,
                "target_surface": "General",
            }
        ],
        "datums": [
            {"letter": "A", "source_id": "s1", "owner_view": "front", "placement": "left-center"}
        ],
        "gdt_frames": [
            {
                "symbol": "perpendicularity",
                "tolerance": "⌀0.02",
                "datum_refs": ["A"],
                "source_id": "s1",
                "owner_view": "front",
                "placement": "above-label",
            },
            {
                "symbol": "coaxiality",
                "tolerance": "⌀0.015",
                "datum_refs": ["A"],
                "source_id": "s1",
                "owner_view": "front",
                "placement": "above-label",
            },
        ],
        "provenance": [{"id": "s1", "file": "spindle.md", "locator": "line 1", "confidence": 1.0}],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    }
    spec = DrawingSpec.model_validate(spec_dict)
    fonts = _resolve_fonts(spec, PipelineOptions())
    text_font = fonts["TEXT"]
    assert text_font.primary is not None
    assert text_font.missing_characters == ()
    if text_font.primary_path is not None and text_font.primary_path.suffix.casefold() in {".ttf", ".otf", ".ttc"}:
        with TTFont(
            text_font.primary_path,
            lazy=True,
            fontNumber=0 if text_font.primary_path.suffix.casefold() == ".ttc" else -1,
        ) as tt:
            cmap = {
                int(cp)
                for tbl in tt["cmap"].tables
                if tbl.isUnicode()
                for cp in tbl.cmap
            }
        for sym_ch in ("⊥", "◎", "⌀"):
            assert ord(sym_ch) in cmap, f"selected TEXT font {text_font.primary} missing {sym_ch!r}"

    save_spec(spec, task_dir / "work" / "drawing-spec.json")
    (task_dir / "input" / "spindle.md").write_text("Material: 42CrMo\n", encoding="utf-8")
    res = run_task(task_dir, PipelineOptions(run_autocad=False))
    assert res.status == "partial"
    audit = json.loads(res.audit_path.read_text(encoding="utf-8"))
    assert audit["summary"]["errors"] == 0
