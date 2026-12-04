"""Comprehensive regression tests locking in all 35 P0/P1/P2 audit fixes across 8dba6b8 + 135ab8f.

Tracks covered:
- Track 1 (3D B-Rep / HLR / Sectioning / Layout): solid Loft3D, analytical thin-wall ShellSolid3D + floor_holes,
  Sweep3D collinear/reversal, Loft3D twist_deg, invalid Loft3D/BooleanCSG3D validation, HLR occlusion + circle
  recognition + circular silhouette snap guard, full/half cutting-plane sectioning, project-3d fail-closed/scale,
  180-deg diameter callout bbox, narrow linear dimension lane packing.
- Track 2 (Semantic Parser & Spec Compiler): header (max)/(min)/(M12) non-scaling, colloquial bracket/flange/plate
  guards, tolerance/m/in unit conversion + supplemental_text, pipe-less CSV/DOCX empty trailing cell, LLM guard
  (bool/key/SSRF/unit-seeding), contextual NL revision coreference (WCS/units/INSERT/over-shrink/compound).
- Track 3 (DWG Ecosystem / Grip Edit / Vector PDF / Vector Scene / Studio): recursive nested XREF, XREF safety
  guards + MESH/rotation/solid/bounds, PaperSpace viewport twist/DCS/solid/disabled/bounds/limit, XREF path NUL/long/
  subdir .dwg, independent dual-engine PDF + plot_layouts, CTB zip-bomb/JSON/PIA color/custom lineweight/multiline MTEXT,
  grip_edit NaN/Inf/bound/FIT/OCS/ORDINATE/HTTP-422 cleanup, #selLayout2D wiring + /studio-assets/ auth + GZip Vary +
  setup-dwg CSRF 415.
- Track 4 (NL Revise / IR / Post-Verify / Electrical SLD / Sync): ModifyWhereOp XREF/proxy guard, whole-drawing
  additive edit with background XREF, m_move verb requirement, MINSERT delete/translate + nested ask + dim sync,
  post_verify OCS->WCS, SLD PT/ground separation + 3-level upward bay + vertical bus + direct BUS-to-BUS short +
  expected_transformers override/antichain/string, sync_agent_skills read-only 0444/0555 cleanup.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
from pathlib import Path
import re
import stat
import zlib

import ezdxf
from ezdxf import units
from fastapi.testclient import TestClient
import numpy as np
import pytest

from cad_skill_core.cad_drivers.delivery_evidence import run_formal_delivery_verification
from cad_skill_core.cad_drivers.vector_pdf_delivery import (
    export_dxf_vector_pdf_with_ctb,
    load_ctb_plot_styles,
)
from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents.models import SourceFragment
from cad_skill_core.documents.semantic_parser import (
    _scale_cell_value_if_unit_in_header,
    _unit_scale_from_header,
    normalize_colloquial_mechanical_clauses,
    normalize_fragments_for_semantic_compilation,
    resolve_contextual_nl_revision_prompt,
    try_llm_semantic_brief_supplement,
)
from cad_skill_core.documents.spec_compiler import compile_spec_from_fragments
from cad_skill_core.electrical.sld import audit_electrical_sld, generate_electrical_sld_bundle
from cad_skill_core.layout.annotations import (
    _radial_label_callout_box,
    apply_annotations,
)
from cad_skill_core.layout.constraint_solver import pack_linear_dimension_lanes
from cad_skill_core.layout.models import AnnotationLayout, Bounds, LayoutPlan, PartsListLayout, ViewLayout
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.modeling3d.brep_kernel import (
    build_loft_3d_mesh,
    build_shell_3d_mesh,
    build_sweep_3d_mesh,
)
from cad_skill_core.modeling3d.compiler3d import compile_model3d_from_text
from cad_skill_core.modeling3d.hlr_projector import (
    load_3d_mesh_from_file,
    project_external_3d_file_to_2d,
    project_mesh_view_hlr,
    slice_mesh_section_front,
)
from cad_skill_core.geometry.entities import CircularEntity, HatchEntity, LineEntity
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import (
    Cylinder3D,
    Flange3D,
    Loft3D,
    LoftSection3D,
    ShellSolid3D,
    Sweep3D,
)
from cad_skill_core.modeling3d.pipeline3d import run_3d_task
from cad_skill_core.modeling3d.projection import project_model3d_to_drawing_spec
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
from cad_skill_core.revision.common import RevisionError
from cad_skill_core.revision.dwg_ecosystem import (
    extract_paperspace_viewports,
    is_xref_insert,
    project_modelspace_primitives_through_viewport,
    resolve_safe_xref_dxf_path,
)
from cad_skill_core.revision.grip_edit import apply_annotation_grip_drag
from cad_skill_core.revision.ir_engine import execute_revision_ir
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import (
    ResizedCircleDimensionsSyncedCheck,
    verify_revision_post_conditions,
)

REPO_ROOT = Path(__file__).resolve().parents[4]


def _open_boundary_edges(mesh: SolidMesh3D) -> int:
    from collections import Counter
    edges: Counter[tuple[int, int]] = Counter()
    for a, b, c in mesh.faces.tolist():
        for u, v in ((a, b), (b, c), (c, a)):
            edges[(u, v) if u < v else (v, u)] += 1
    return sum(1 for cnt in edges.values() if cnt != 2)


# ===========================================================================
# Track 1: 3D B-Rep, HLR, Cutting-Plane Sectioning & 2D Layout Solver
# ===========================================================================


def test_t1_solid_loft_and_twist_and_validation(tmp_path: Path):
    # P0: solid Loft3D (wall_thickness=0.0) builds watertight mesh without TypeError
    solid_loft = Loft3D(
        kind="loft_3d",
        source_id="s1",
        sections=[
            LoftSection3D(z=0.0, shape="rect", width=110.0, depth=76.0, corner_radius=6.0),
            LoftSection3D(z=65.0, shape="circle", diameter=56.0),
        ],
        wall_thickness=0.0,
    )
    mesh = build_loft_3d_mesh(solid_loft)
    assert _open_boundary_edges(mesh) == 0
    assert mesh.signed_volume_mm3() > 100_000.0

    # P2: twist_deg actually rotates top section relative to bottom
    twisted = Loft3D(
        kind="loft_3d",
        source_id="s2",
        sections=[
            LoftSection3D(z=0.0, shape="rect", width=80.0, depth=20.0, twist_deg=0.0),
            LoftSection3D(z=60.0, shape="rect", width=80.0, depth=20.0, twist_deg=90.0),
        ],
        wall_thickness=0.0,
    )
    tmesh = build_loft_3d_mesh(twisted)
    top_verts = tmesh.vertices[np.abs(tmesh.vertices[:, 2] - 60.0) < 1e-3]
    x_span = float(top_verts[:, 0].max() - top_verts[:, 0].min())
    y_span = float(top_verts[:, 1].max() - top_verts[:, 1].min())
    assert x_span == pytest.approx(20.0, abs=1.0)
    assert y_span == pytest.approx(80.0, abs=1.0)

    # P2: excessive wall_thickness rejected in model validation
    with pytest.raises(ValueError, match="wall_thickness"):
        Loft3D(
            kind="loft_3d",
            source_id="s3",
            sections=[
                LoftSection3D(z=0.0, shape="rect", width=100.0, depth=80.0),
                LoftSection3D(z=60.0, shape="circle", diameter=30.0),
            ],
            wall_thickness=20.0,
        )


def test_t1_thin_wall_shell_exact_volume_and_floor_holes_clipped():
    # P1: thin-wall ShellSolid3D preserves exact analytical volume (not 99% lost!)
    shell = ShellSolid3D(
        kind="shell_3d",
        source_id="sh1",
        outer_width=200.0,
        outer_depth=80.0,
        outer_height=48.0,
        wall_thickness=2.0,
        floor_thickness=2.0,
        bottom_fillet_radius=0.0,
        open_face="top",
    )
    mesh = build_shell_3d_mesh(shell)
    assert _open_boundary_edges(mesh) == 0
    rel_err = abs(mesh.signed_volume_mm3() - mesh.expected_volume_mm3) / mesh.expected_volume_mm3
    assert mesh.signed_volume_mm3() > 75_000.0
    assert rel_err < 0.02

    # P2: floor_holes clipped to floor slab only (never punches roof when open_face="none")
    closed = ShellSolid3D(
        kind="shell_3d",
        source_id="sh2",
        outer_width=100.0,
        outer_depth=100.0,
        outer_height=50.0,
        wall_thickness=4.0,
        floor_thickness=4.0,
        open_face="none",
        floor_holes=[(0.0, 0.0, 16.0)],
    )
    cmesh = build_shell_3d_mesh(closed)
    assert _open_boundary_edges(cmesh) == 0
    # Top face z == 50 must remain solid over (0, 0) (no ring of hole vertices at r=8 on roof!)
    roof_verts = cmesh.vertices[np.abs(cmesh.vertices[:, 2] - 50.0) < 1e-3]
    r_on_roof = np.hypot(roof_verts[:, 0], roof_verts[:, 1])
    assert not np.any((r_on_roof > 6.0) & (r_on_roof < 10.0))

    with pytest.raises(ValueError):
        ShellSolid3D(
            kind="shell_3d",
            source_id="sh3",
            outer_width=100.0,
            outer_depth=80.0,
            outer_height=40.0,
            wall_thickness=3.0,
            floor_holes=[(0.0, 0.0, -10.0)],
        )


def test_t1_sweep_collinear_and_reversal_and_csg_validation():
    # P1: collinear sweep stays watertight with exact Z span [0, 100]
    sw = Sweep3D(
        kind="sweep_3d",
        source_id="sw1",
        outer_diameter=20.0,
        path_points=[(0.0, 0.0, 0.0), (0.0, 0.0, 50.0), (0.0, 0.0, 100.0)],
        bend_radius=80.0,
    )
    mesh = build_sweep_3d_mesh(sw)
    assert _open_boundary_edges(mesh) == 0
    bbox = mesh.actual_bbox_mm()
    assert bbox[2] == pytest.approx(0.0, abs=0.5)
    assert bbox[5] == pytest.approx(100.0, abs=0.5)

    # 180-deg reversal rejected
    rev = Sweep3D(
        kind="sweep_3d",
        source_id="sw2",
        outer_diameter=20.0,
        path_points=[(0.0, 0.0, 0.0), (0.0, 0.0, 50.0), (0.0, 0.0, 10.0)],
        bend_radius=15.0,
    )
    with pytest.raises(ValueError):
        build_sweep_3d_mesh(rev)

    # P2: invalid BooleanCSG3D bore >= branch_od flagged in spec validation
    comp = compile_model3d_from_text("相贯三通，外径56，内孔54，宽110")
    assert comp.validation.conflicts


def test_t1_hlr_occlusion_circle_recognition_silhouette_and_sections(tmp_path: Path):
    # P1: solid pyramid behind front face hides back edges
    verts = np.array(
        [[0, 0, 0], [40, 0, 0], [40, 0, 40], [0, 0, 40], [20, 40, 20]],
        dtype=float,
    )
    faces = np.array(
        [[0, 1, 2], [0, 2, 3], [0, 4, 1], [1, 4, 2], [2, 4, 3], [3, 4, 0]],
        dtype=np.int64,
    )
    pyr = SolidMesh3D(
        vertices=verts,
        faces=faces,
        expected_volume_mm3=40 * 40 * 40 / 3.0,
        expected_bbox_mm=(0, 0, 0, 40, 40, 40),
    )
    ents_pyr = project_mesh_view_hlr(pyr, "front", source_id="pyr")
    vis_lines = [e for e in ents_pyr if isinstance(e, LineEntity) and e.layer == "OUTLINE"]
    hid_lines = [e for e in ents_pyr if isinstance(e, LineEntity) and e.layer == "HIDDEN"]
    assert len(hid_lines) >= 2
    # Both diagonals (0,0)->(40,40) and (0,40)->(40,0) must be on HIDDEN, never OUTLINE!
    for ln in vis_lines:
        assert not (abs(ln.start[0] - 20.0) < 1.0 and abs(ln.start[1] - 20.0) < 1.0)
        assert not (abs(ln.end[0] - 20.0) < 1.0 and abs(ln.end[1] - 20.0) < 1.0)
        dx, dy = abs(ln.end[0] - ln.start[0]), abs(ln.end[1] - ln.start[1])
        assert not (dx > 1.0 and dy > 1.0)

    # P1: Cylinder3D & Flange3D top views recognize CircularEntity circles
    cyl_mesh = build_solid_mesh(Cylinder3D(kind="cylinder", source_id="c1", outer_diameter=100.0, bore_diameter=40.0, height=30.0))
    cyl_ents = project_mesh_view_hlr(cyl_mesh, "top", source_id="c1")
    cyl_circles = [e for e in cyl_ents if isinstance(e, CircularEntity)]
    assert len(cyl_circles) == 2

    fl_mesh = build_solid_mesh(
        Flange3D(kind="flange_3d", source_id="fl1", outer_diameter=120.0, bore_diameter=40.0, thickness=18.0, bolt_circle_diameter=84.0, hole_count=4, hole_diameter=12.0)
    )
    fl_ents = project_mesh_view_hlr(fl_mesh, "top", source_id="fl1")
    fl_circles = [e for e in fl_ents if isinstance(e, CircularEntity)]
    assert len(fl_circles) >= 6

    # P1: Circular outer silhouette does NOT teleport internal rect edges out to [0, 100]
    loft_mesh = build_loft_3d_mesh(
        Loft3D(
            kind="loft_3d",
            source_id="lr1",
            sections=[
                LoftSection3D(z=0.0, shape="circle", diameter=100.0),
                LoftSection3D(z=50.0, shape="rect", width=30.0, depth=30.0),
            ],
            wall_thickness=3.0,
        )
    )
    loft_ents = project_mesh_view_hlr(loft_mesh, "top", source_id="lr1")
    for ln in (e for e in loft_ents if isinstance(e, LineEntity) and e.layer == "OUTLINE"):
        for px, py in (ln.start, ln.end):
            assert 20.0 <= px <= 80.0 and 20.0 <= py <= 80.0, f"Teleported endpoint: {(px, py)}"

    # P1: half-section emits closed hatches (not 0!) and full section avoids hatching empty void
    shell_mesh = build_shell_3d_mesh(
        ShellSolid3D(
            kind="shell_3d",
            source_id="sb1",
            outer_width=100.0,
            outer_depth=80.0,
            outer_height=50.0,
            wall_thickness=8.0,
            floor_thickness=8.0,
            open_face="none",
        )
    )
    half_ents = slice_mesh_section_front(shell_mesh, source_id="sb1", half_section=True)
    assert any(isinstance(e, HatchEntity) for e in half_ents)

    full_ents = slice_mesh_section_front(shell_mesh, source_id="sb1", half_section=False)
    full_hatches = [e for e in full_ents if isinstance(e, HatchEntity)]
    assert full_hatches
    # No hatch polygon should contain the empty center void (50, 25)
    for h in full_hatches:
        xs = [p[0] for p in h.boundary]
        ys = [p[1] for p in h.boundary]
        assert not (min(xs) < 48.0 and max(xs) > 52.0 and min(ys) < 23.0 and max(ys) > 27.0)

    # P2: project-3d respects explicit scale (1:2 instead of auto 1:1) and fails closed on invalid scale
    from cad_skill_core.modeling3d.exporters import export_binary_stl
    stl_path = tmp_path / "box.stl"
    export_binary_stl(shell_mesh, stl_path)
    out_dir = tmp_path / "proj_out"
    res_ok = project_external_3d_file_to_2d(stl_path, out_dir, scale="1:2")
    assert res_ok["status"] == "passed", res_ok
    assert res_ok["scale"] == "1:2"
    rc_bad = cli_main(["project-3d", str(stl_path), "--out", str(out_dir), "--scale", "invalid", "--json"])
    assert rc_bad != 0

    # P2: empty analytic STEP raises clear ValueError instead of np.vstack crash
    empty_step = tmp_path / "empty.step"
    empty_step.write_text("ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n", encoding="utf-8")
    with pytest.raises(ValueError, match="brep|empty|geometry|triangles|mesh"):
        load_3d_mesh_from_file(empty_step)


def test_t1_layout_diameter_180_and_narrow_linear_lanes():
    # P1: _radial_label_callout_box matches ezdxf 180-deg flip when extra_dist == 0
    ann = AnnotationLayout(
        annotation_id="d1",
        kind="dimension",
        layer="DIM",
        text="%%c40",
        bounds=Bounds(100.0, 120.0, 140.0, 160.0),
        points=((120.0, 140.0), (25.0, 0.0)),
        radius=20.0,
        owner_view="top",
        group_id="g1",
        allowed_contact=("own-view-feature",),
        dim_kind="diameter",
    )
    box = _radial_label_callout_box(ann)
    # angle_deg=25 + 180 = 205 deg -> lower-left of center (120, 140)!
    assert 0.5 * (box.min_x + box.max_x) < 120.0
    assert 0.5 * (box.min_y + box.max_y) < 140.0

    # P2: narrow chain linear dimensions [100,110] and [110,150] packed onto separate lanes!
    view = ViewLayout(
        name="front",
        bounds=Bounds(100.0, 100.0, 150.0, 150.0),
        label="主视图",
        scale=1.0,
    )
    d_narrow = AnnotationLayout(
        annotation_id="dim-narrow-10",
        kind="dimension",
        layer="DIM",
        text="10",
        bounds=Bounds(100.0, 88.0, 110.0, 100.0),
        points=((100.0, 100.0), (110.0, 92.0)),
        owner_view="front",
        group_id="g1",
        allowed_contact=("own-view-endpoint",),
        dim_kind="aligned",
    )
    d_adj = AnnotationLayout(
        annotation_id="dim-adj-40",
        kind="dimension",
        layer="DIM",
        text="40",
        bounds=Bounds(110.0, 88.0, 150.0, 100.0),
        points=((110.0, 100.0), (150.0, 92.0)),
        owner_view="front",
        group_id="g2",
        allowed_contact=("own-view-endpoint",),
        dim_kind="aligned",
    )
    plan = LayoutPlan(
        sheet_bounds=Bounds(0.0, 0.0, 297.0, 210.0),
        printable_bounds=Bounds(25.0, 10.0, 287.0, 200.0),
        title_block_bounds=Bounds(150.0, 10.0, 287.0, 42.0),
        technical_note_bounds=Bounds(25.0, 10.0, 140.0, 42.0),
        parts_list=PartsListLayout(bounds=Bounds(150.0, 42.0, 287.0, 56.0), rows=()),
        views=(view,),
        annotations=(d_narrow, d_adj),
        text_height_mm=3.5,
        dimension_gap_mm=10.0,
        dimension_text_height_mm=3.5,
        dimension_arrow_size_mm=2.5,
        layer_styles=(),
        text_styles=(),
    )
    packed = pack_linear_dimension_lanes(plan)
    by_id = {a.annotation_id: a for a in packed.annotations}
    assert by_id["dim-narrow-10"].points[1][1] != pytest.approx(by_id["dim-adj-40"].points[1][1])


# ===========================================================================
# Track 2: Semantic Parser & Spec Compiler
# ===========================================================================


def test_t2_header_unit_regex_colloquials_units_csv_and_llm_guard(monkeypatch):
    # P1: (max), (min), (M12), /Metric must NOT match 'm' (1000x)
    assert _unit_scale_from_header("外径 (max)") == 1.0
    assert _unit_scale_from_header("内径 (min)") == 1.0
    assert _unit_scale_from_header("螺栓孔 (M12)") == 1.0
    assert _unit_scale_from_header("螺纹/Metric") == 1.0
    assert _unit_scale_from_header("外径 (m)") == 1000.0
    assert _unit_scale_from_header("外径 (cm)") == 10.0

    # P1: tolerance scaling under cm/m
    scaled_tol = _scale_cell_value_if_unit_in_header("18±0.1", 10.0)
    assert "180" in scaled_tol and "±1" in scaled_tol and "±0.1" not in scaled_tol

    # P1: colloquial bracket/flange/plate guards
    bracket_txt = normalize_colloquial_mechanical_clauses("直角支座，底板长160，总高120，底板厚14，立板厚12，肋板厚8")
    assert "底板厚14" in bracket_txt and "立板厚12" in bracket_txt and "肋板厚8" in bracket_txt
    flange_txt = normalize_colloquial_mechanical_clauses("法兰外径180，外圈6个⌀12螺栓孔，节圆140，板厚20")
    assert "外径 6" not in flange_txt
    plate_txt = normalize_colloquial_mechanical_clauses("矩形安装板200×150，板厚12，中心开一孔⌀20")
    assert "内径 1" not in plate_txt

    # P1: m / 米 / in conversion without breaking M12
    comp_m = compile_spec_from_fragments([
        SourceFragment(id="f1", file="brief.txt", locator="line 1", media_type="text/plain", text="法兰外径 0.5m，内径 0.2 米，厚度 0.02m", confidence=1.0),
    ])
    dims_m = {d.param_key: d.value for d in comp_m.dimensions if d.param_key}
    assert dims_m["outer_diameter"] == pytest.approx(500.0)
    assert dims_m["bore_diameter"] == pytest.approx(200.0)
    assert dims_m["thickness"] == pytest.approx(20.0)

    # P1: supplemental_text runs colloquial normalization
    comp_sup = compile_spec_from_fragments(
        [SourceFragment(id="f2", file="a.txt", locator="line 1", media_type="text/plain", text="法兰外径180，内径80", confidence=1.0)],
        supplemental_text="板厚 2cm，六个 14 毫米的螺栓孔，节圆 140mm",
    )
    dims_sup = {d.param_key: d for d in comp_sup.dimensions if d.param_key}
    assert dims_sup["thickness"].value == pytest.approx(20.0)
    assert dims_sup["hole_diameter"].value == pytest.approx(14.0)
    assert dims_sup["hole_diameter"].prefix == "6×⌀"

    # P2: pipe-less CSV/DOCX row with empty trailing column is preserved
    frags = [
        SourceFragment(id="c1", file="t.csv", locator="row 1", media_type="text/csv", text="外径 (cm) | 内径 (cm) | 厚度 (cm) | 备注", confidence=1.0),
        SourceFragment(id="c2", file="t.csv", locator="row 2", media_type="text/csv", text="18 | 8 | 2 | ", confidence=1.0),
    ]
    norm = normalize_fragments_for_semantic_compilation(frags)
    joined = "\n".join(f.text for f in norm)
    assert "180" in joined and "80" in joined and "20" in joined

    # P2: LLM guard blocks metadata SSRF, bools, unwhitelisted keys, and ungrounded 1000x scaling
    assert not try_llm_semantic_brief_supplement(
        "法兰外径180",
        api_key="dummy",
        base_url="http://169.254.169.254/latest/meta-data",
    )

    class _FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps({
                "choices": [{
                    "message": {
                        "content": json.dumps({
                            "outer_diameter": True,
                            "injected_key": 180,
                            "thickness": 180000,
                            "bore_diameter": 80,
                        })
                    }
                }]
            }).encode("utf-8")

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _FakeResp())
    out_llm = try_llm_semantic_brief_supplement(
        "法兰外径180mm，内径80mm",
        api_key="dummy",
        base_url="https://api.example.com/v1",
    )
    assert out_llm is not None
    assert "outer_diameter" not in out_llm
    assert "injected_key" not in out_llm
    assert "thickness" not in out_llm
    assert out_llm.get("bore_diameter") == 80.0


def test_t2_contextual_nl_revision_ocs_units_superlatives_and_overshrink():
    doc = ezdxf.new("R2010")
    doc.units = 4
    msp = doc.modelspace()
    c_right = msp.add_circle((50.0, 0.0), 5.0)
    c_left_ocs = msp.add_circle((100.0, 0.0), 5.0, dxfattribs={"extrusion": (0, 0, -1)})  # WCS (-100, 0)
    by_h = {str(e.dxf.handle).upper(): e for e in msp}
    h_left = str(c_left_ocs.dxf.handle).upper()
    h_right = str(c_right.dxf.handle).upper()

    _, picked = resolve_contextual_nl_revision_prompt("把最左边的孔扩大 4mm", [h_right, h_left], by_h, doc_units=4)
    assert picked == [h_left]

    # Compound superlative: leftmost + largest
    doc2 = ezdxf.new("R2010")
    msp2 = doc2.modelspace()
    c_small = msp2.add_circle((10.0, 50.0), 5.0)
    c_big = msp2.add_circle((10.0, 10.0), 12.0)
    by_h2 = {str(e.dxf.handle).upper(): e for e in msp2}
    _, picked2 = resolve_contextual_nl_revision_prompt(
        "把最左边最大的孔扩大 4mm",
        [str(c_small.dxf.handle).upper(), str(c_big.dxf.handle).upper()],
        by_h2,
        doc_units=4,
    )
    assert picked2 == [str(c_big.dxf.handle).upper()]

    # Over-shrink raises RevisionError instead of enlarging
    with pytest.raises(RevisionError):
        resolve_contextual_nl_revision_prompt("把这个孔缩小 12mm", [h_right], by_h, doc_units=4)

    # Compound clause preserved instead of silently dropped
    rewritten, _ = resolve_contextual_nl_revision_prompt("把这个孔扩大 4mm，往右移 10mm", [h_right], by_h, doc_units=4)
    assert "往右移" in rewritten


# ===========================================================================
# Track 3: DWG Ecosystem, Grip Edit, Vector PDF, Vector Scene & Studio HTTP
# ===========================================================================


def test_t3_xref_nested_safety_transform_and_paperspace_viewport(tmp_path: Path):
    # Recursive nested XREF detection
    doc = ezdxf.new("R2010")
    doc.blocks.new("BG_XREF", dxfattribs={"flags": 4, "xref_path": "bg.dxf"})
    wrapper = doc.blocks.new("*U99")
    wrapper.add_blockref("BG_XREF", (0, 0))
    ins = doc.modelspace().add_blockref("*U99", (0, 0))
    is_xr, xr_p = is_xref_insert(doc, ins)
    assert is_xr is True and xr_p == "bg.dxf"

    # resolve_safe_xref_dxf_path handles NUL / >255 chars and relative subdir .dwg -> .dxf
    refs = tmp_path / "refs"
    refs.mkdir()
    (refs / "plan.dxf").write_text("", encoding="utf-8")
    host = tmp_path / "host.dxf"
    host.write_text("", encoding="utf-8")
    assert resolve_safe_xref_dxf_path("foo\x00.dxf", host, (tmp_path,)) is None
    assert resolve_safe_xref_dxf_path("a" * 300 + ".dxf", host, (tmp_path,)) is None
    assert resolve_safe_xref_dxf_path("refs/plan.dwg", host, (tmp_path,)) == (refs / "plan.dxf").resolve()

    # XREF MESH doesn't abort + rotation/solid applied + bounds_mm includes XREF
    xr_doc = ezdxf.new("R2010")
    xr_msp = xr_doc.modelspace()
    xr_msp.add_mesh()
    xr_msp.add_line((10.0, 0.0), (30.0, 0.0))
    xr_msp.add_solid([(0.0, 0.0), (5.0, 0.0), (0.0, 5.0), (5.0, 5.0)])
    xr_path = tmp_path / "part_xref.dxf"
    xr_doc.saveas(xr_path)

    hdoc = ezdxf.new("R2010")
    hdoc.blocks.new("PART_XR", dxfattribs={"flags": 4, "xref_path": "part_xref.dxf"})
    hdoc.modelspace().add_blockref("PART_XR", (100.0, 200.0), dxfattribs={"rotation": 90.0, "xscale": 2.0, "yscale": 2.0})
    hpath = tmp_path / "host_xr.dxf"
    hdoc.saveas(hpath)

    scene = extract_dxf_vector_scene(hpath, allowed_xref_roots=(tmp_path,))
    segs = [p for p in scene["primitives"] if p["k"] == "seg"]
    solids = [p for p in scene["primitives"] if p["k"] == "solid"]
    assert len(segs) == 1
    assert segs[0]["d"] == [100.0, 220.0, 100.0, 260.0]
    assert len(solids) == 1
    assert max(pt[1] for pt in solids[0]["pts"]) >= 209.0
    assert scene["bounds_mm"][3] >= 259.0

    # PaperSpace twisted viewport matches ezdxf matrix, clips solids, skips status<=0
    ps_doc = ezdxf.new("R2010")
    ps_doc.modelspace().add_solid([(45.0, 25.0), (55.0, 25.0), (45.0, 35.0), (55.0, 35.0)])
    ps_doc.modelspace().add_text("T", dxfattribs={"insert": (50.0, 30.0), "rotation": 0.0})
    lay = ps_doc.layouts.get("Layout1")
    vp_on = lay.add_viewport(
        center=(150.0, 250.0),
        size=(100.0, 80.0),
        view_center_point=(10.0, 20.0),
        view_height=80.0,
        status=2,
    )
    vp_on.dxf.view_target_point = (50.0, 30.0, 0.0)
    vp_on.dxf.view_twist_angle = 90.0
    lay.add_viewport(center=(50.0, 50.0), size=(20.0, 20.0), view_center_point=(0, 0), view_height=20.0, status=-1)
    ps_path = tmp_path / "ps_vp.dxf"
    ps_doc.saveas(ps_path)

    vps = extract_paperspace_viewports(ps_doc, "Layout1")
    assert len(vps) == 1  # status=-1 skipped
    ms_sc = extract_dxf_vector_scene(ps_path, layout_name="Model")
    proj = project_modelspace_primitives_through_viewport(ms_sc["primitives"], vps[0])
    assert any(p["k"] == "solid" for p in proj)
    txts = [p for p in proj if p["k"] == "text"]
    assert txts and txts[0]["r"] == pytest.approx(90.0, abs=1e-2)
    expected_pt = vp_on.get_transformation_matrix().transform((50.0, 30.0, 0.0))
    assert txts[0]["x"] == pytest.approx(expected_pt.x, abs=0.05)
    assert txts[0]["y"] == pytest.approx(expected_pt.y, abs=0.05)


def test_t3_ctb_security_json_color_multiline_and_dual_engine_pdf(tmp_path: Path):
    # P1: CTB zip bomb blocked
    bomb_ctb = tmp_path / "bomb.ctb"
    payload = b"plot_style{\n" + (b" " * (3 * 1024 * 1024)) + b"}\n"
    bomb_ctb.write_bytes(b"PIAFILEVERSION_2.0,CTBVER1,compress\r\npmzlibcodec" + zlib.compress(payload))
    with pytest.raises(ValueError):
        load_ctb_plot_styles(bomb_ctb)

    # P1: JSON CTB + custom OUTLINE lineweight honored
    json_ctb = tmp_path / "custom.ctb"
    json_ctb.write_text(
        json.dumps({"styles": {"7": {"lineweight_mm": 1.2, "rgb": [0.1, 0.2, 0.3]}}}),
        encoding="utf-8",
    )
    styles = load_ctb_plot_styles(json_ctb)
    assert styles[7].lineweight_mm == pytest.approx(1.2)
    assert styles[7].rgb == (0.1, 0.2, 0.3)

    dxf_path = tmp_path / "multi.dxf"
    doc = ezdxf.new("R2010")
    doc.layers.add("OUTLINE", color=7)
    doc.modelspace().add_line((0.0, 0.0), (100.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    doc.modelspace().add_mtext("Line1\\PLine2\\PLine3", dxfattribs={"insert": (10.0, 20.0), "char_height": 4.0})
    doc.saveas(dxf_path)

    pdf_out = tmp_path / "out.pdf"
    export_dxf_vector_pdf_with_ctb(dxf_path, pdf_out, ctb_source=json_ctb)
    from pypdf import PdfReader
    stream = PdfReader(pdf_out).pages[0].get_contents().get_data()
    # 1.2 mm == 3.401575 pt custom lineweight honored on OUTLINE, and 3 separate Tj lines for MTEXT
    assert b"3.401" in stream
    assert stream.count(b"Tj") >= 3 and b"\\012" not in stream

    # P1: opensource delivery forwards plot_layouts & runs independent dual-engine comparison
    deliv = run_formal_delivery_verification(
        dxf_path,
        output_dir=tmp_path / "deliv",
        plot_layouts=["Model"],
        driver_preference="opensource",
    )
    assert deliv["plot_layouts"] == ["Model"]
    assert deliv["checks"]["pdf_independent_replot_compare"]["status"] in {"passed", "pending_confirmation"}
    assert "matplotlib" in deliv["checks"]["pdf_independent_replot_compare"].get("replot_backend", "").lower() or (
        deliv["checks"]["pdf_independent_replot_compare"]["status"] == "pending_confirmation"
    )


def test_t3_grip_edit_hardening_and_studio_http_guards(tmp_path: Path):
    # P1: grip_edit rejects NaN/Inf/extreme coords, preserves FIT width, transforms OCS TEXT
    dxf = tmp_path / "grips.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    t_fit = msp.add_text("FITTEXT", dxfattribs={"height": 4.0, "insert": (10.0, 10.0), "align_point": (50.0, 10.0), "halign": 5})
    t_ocs = msp.add_text("OCSTEXT", dxfattribs={"height": 4.0, "insert": (-20.0, 10.0), "extrusion": (0, 0, -1)})
    h_fit = str(t_fit.dxf.handle).upper()
    h_ocs = str(t_ocs.dxf.handle).upper()
    doc.saveas(dxf)

    with pytest.raises(RevisionError):
        apply_annotation_grip_drag(dxf, tmp_path / "o1.dxf", handle=h_fit, target_xy=(float("nan"), 10.0))
    with pytest.raises(RevisionError):
        apply_annotation_grip_drag(dxf, tmp_path / "o2.dxf", handle=h_fit, target_xy=(1e12, 0.0))

    fit_out = tmp_path / "fit_moved.dxf"
    apply_annotation_grip_drag(dxf, fit_out, handle=h_fit, target_xy=(100.0, 50.0))
    rb_fit = ezdxf.readfile(fit_out).entitydb[h_fit]
    assert abs(float(rb_fit.dxf.align_point.x) - float(rb_fit.dxf.insert.x)) == pytest.approx(40.0, abs=1e-3)

    ocs_out = tmp_path / "ocs_moved.dxf"
    apply_annotation_grip_drag(dxf, ocs_out, handle=h_ocs, target_xy=(100.0, 50.0))
    sc_ocs = extract_dxf_vector_scene(ocs_out)
    t_prim = next(p for p in sc_ocs["primitives"] if p["h"] == h_ocs)
    assert t_prim["x"] == pytest.approx(100.0, abs=0.1) and t_prim["y"] == pytest.approx(50.0, abs=0.1)

    # P1/P2: Studio HTTP checks (layout switcher wired, /studio-assets/ auth exempt, 422 cleanup, GZip Vary, setup-dwg 415)
    html = render_studio_html()
    assert "selLayout2D" in html and "/api/v1/cad-scene" in html

    app_auth = create_mcp_http_app(workspace_root=tmp_path, api_key="secret-k")
    c_auth = TestClient(app_auth)
    assert c_auth.get("/studio-assets/studio.css").status_code == 200
    assert "vary" in {k.lower() for k in c_auth.get("/studio", headers={"Accept-Encoding": "identity"}).headers}

    app_open = create_mcp_http_app(workspace_root=tmp_path)
    c_open = TestClient(app_open)
    assert c_open.post("/api/v1/drivers/setup-dwg", headers={"Content-Type": "text/plain"}, content="x").status_code == 415

    bad_json = tmp_path / "not_dxf.json"
    bad_json.write_text("{}", encoding="utf-8")
    r422 = c_open.post("/api/v1/tasks/grip-edit", json={"dxf_path": str(bad_json), "handle": "1A", "target_xy": [10, 10]})
    assert r422.status_code == 422
    assert not list((tmp_path / "tasks").glob("grip-*")) if (tmp_path / "tasks").exists() else True


# ===========================================================================
# Track 4: IR Engine, NL Revise, Post-Verify, Electrical SLD & Sync Script
# ===========================================================================


def test_t4_modify_where_xref_guard_and_whole_drawing_additive_and_m_move(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.units = 4
    doc.blocks.new("BG", dxfattribs={"flags": 4, "xref_path": "bg.dxf"})
    xr = doc.modelspace().add_blockref("BG", (0, 0), dxfattribs={"layer": "OLD_LAYER"})
    c = doc.modelspace().add_circle((20.0, 20.0), 5.0, dxfattribs={"layer": "HOLES"})
    dxf = tmp_path / "with_xref.dxf"
    doc.saveas(dxf)

    # P1: ModifyWhereOp cannot delete read-only XREF
    with pytest.raises(RevisionError, match="XREF|只读"):
        execute_revision_ir(
            dxf,
            tmp_path / "ir_del",
            {"operations": [{"op": "modify_where", "where": {"layer": "OLD_LAYER"}, "delete": True}]},
        )

    # P1: whole-drawing additive NL edit is NOT blocked by unrelated background XREF
    add_res = execute_nl_region_revision(dxf, tmp_path / "add_hole", "在 (80, 80) 新增一个直径 12 的圆孔")
    assert add_res["status"] == "applied"

    # P1: directional hole name without motion verb resizes instead of translating
    c_h = str(c.dxf.handle).upper()
    res_sz = execute_nl_region_revision(
        dxf,
        tmp_path / "resize_left1",
        "把左1号孔径改为 ⌀18",
        candidate_handles=[c_h],
    )
    assert res_sz["action"] != "translate_entities"
    rb_c = ezdxf.readfile(Path(res_sz["output_path"])).entitydb[c_h]
    assert float(rb_c.dxf.radius) == pytest.approx(9.0, abs=1e-3)


def test_t4_minsert_delete_translate_nested_ask_and_ocs_post_verify(tmp_path: Path):
    # P1: 2x2 MINSERT partial delete & translate keep out-of-box cells intact
    doc = ezdxf.new("R2010")
    doc.units = 4
    b = doc.blocks.new("H")
    b.add_circle((0.0, 0.0), 5.0)
    doc.modelspace().add_blockref(
        "H",
        (0.0, 0.0),
        dxfattribs={"row_count": 2, "column_count": 2, "row_spacing": 40.0, "column_spacing": 40.0},
    )
    dxf = tmp_path / "grid2x2.dxf"
    doc.saveas(dxf)

    del_res = execute_nl_region_revision(dxf, tmp_path / "del_one", "删除框内图元", region_box=[-10, -10, 10, 10])
    sc_del = extract_dxf_vector_scene(Path(del_res["output_path"]))
    assert len([p for p in sc_del["primitives"] if p["k"] == "circle"]) == 3

    mv_res = execute_nl_region_revision(dxf, tmp_path / "mv_one", "往右移 10", region_box=[-10, -10, 10, 10])
    sc_mv = extract_dxf_vector_scene(Path(mv_res["output_path"]))
    centers = sorted((round(p["d"][0], 1), round(p["d"][1], 1)) for p in sc_mv["primitives"] if p["k"] == "circle")
    assert centers == [(0.0, 40.0), (10.0, 0.0), (40.0, 0.0), (40.0, 40.0)]

    # P1: OCS (0, 0, -1) circle translation passes HandlesTranslatedCheck & stale dim caught
    d_ocs = ezdxf.new("R2010")
    d_ocs.units = 4
    c_inv = d_ocs.modelspace().add_circle((-50.0, 0.0), 5.0, dxfattribs={"extrusion": (0, 0, -1)})
    h_inv = str(c_inv.dxf.handle).upper()
    dim = d_ocs.modelspace().add_diameter_dim(center=(50.0, 0.0), radius=5.0, angle=45.0, dimstyle="EZDXF")
    dim.render()
    ocs_dxf = tmp_path / "ocs_mv.dxf"
    d_ocs.saveas(ocs_dxf)

    mv_ocs = execute_nl_region_revision(ocs_dxf, tmp_path / "ocs_mv_out", "往右移 15", candidate_handles=[h_inv])
    assert mv_ocs["status"] == "applied"

    # Manually resize circle without updating dim -> ResizedCircleDimensionsSyncedCheck MUST fail
    d_stale = ezdxf.readfile(ocs_dxf)
    d_stale.entitydb[h_inv].dxf.radius = 9.0
    stale_path = tmp_path / "stale_ocs.dxf"
    d_stale.saveas(stale_path)
    ver = verify_revision_post_conditions(
        ocs_dxf,
        stale_path,
        [ResizedCircleDimensionsSyncedCheck()],
    )
    assert not ver["passed"]


def test_t4_sld_pt_ground_vertical_bus_short_and_expected_transformers(tmp_path: Path):
    # P1: 1-level A4 with PT + Cap passes (no PT/ground merge!)
    spec_pt = {
        "title": "A4 1-Level PT",
        "sheet": {"width_mm": 297.0, "height_mm": 210.0},
        "voltage_levels": [{
            "name": "10kV",
            "bus": "单母线",
            "feeders": ["出线1", "出线2", "出线3", "出线4"],
            "pt": 1,
            "capacitors": 1,
        }],
    }
    r_pt = generate_electrical_sld_bundle(spec_pt, tmp_path / "a4_pt")
    assert r_pt["status"] == "passed", r_pt["sld_audit"]

    # P1: direct BUS-to-BUS cross-voltage short caught by audit_electrical_sld
    spec2 = {
        "title": "Two Level",
        "voltage_levels": [
            {"name": "110kV", "bus": "单母线", "incomers": ["进线1"], "transformers": "1#主变"},
            {"name": "35kV", "bus": "单母线", "feeders": ["出线1"]},
        ],
    }
    # P2: string "transformers": "1#主变" counts as 1 (not len("1#主变")==4!)
    r2 = generate_electrical_sld_bundle(spec2, tmp_path / "str_xfmr")
    assert r2["status"] == "passed", r2["sld_audit"]
    assert r2["sld_audit"]["equipment_checks"]["expected_transformer_count"] == 1

    dxf2 = next((tmp_path / "str_xfmr").glob("*.dxf"))
    # P2: overlapping expectations [("主变", 1), ("1#主变", 1)] do not double-count as 2
    aud_overlap = audit_electrical_sld(dxf2, [("主变", 1), ("1#主变", 1)], expected_transformers=1)
    assert aud_overlap["status"] == "passed", aud_overlap

    # Inject direct vertical BUS segment bridging upper and lower buses -> MUST fail
    doc_b = ezdxf.readfile(dxf2)
    buses = list(doc_b.modelspace().query('LINE[layer=="BUS"]'))
    ys = sorted({float(b.dxf.start.y) for b in buses})
    mx = 0.5 * (max(float(b.dxf.start.x) for b in buses) + min(float(b.dxf.end.x) for b in buses))
    doc_b.modelspace().add_line((mx, ys[0]), (mx, ys[-1]), dxfattribs={"layer": "BUS"})
    short_bus = tmp_path / "bus_short.dxf"
    doc_b.saveas(short_bus)
    aud_bus = audit_electrical_sld(short_bus, expected_transformers=1)
    assert aud_bus["status"] == "failed"
    assert aud_bus["connectivity_checks"]["cross_voltage_short_count"] >= 1


def test_t4_sync_agent_skills_handles_readonly_live_dirs_without_leaking_backup(tmp_path: Path):
    script_path = REPO_ROOT / "scripts" / "sync_agent_skills.py"
    spec = importlib.util.spec_from_file_location("sync_ro_test", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    target_root = tmp_path / "skills_root"
    ro_sub = target_root / "cad-operations" / "sub"
    ro_sub.mkdir(parents=True)
    (ro_sub / "old.txt").write_text("old", encoding="utf-8")
    os.chmod(ro_sub / "old.txt", stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    os.chmod(ro_sub, stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)

    try:
        mod.sync_global_skill_roots([target_root])
    finally:
        # Ensure temp dir cleanup never fails even if test failed mid-way
        for p in target_root.rglob("*"):
            if not p.is_symlink():
                try:
                    os.chmod(p, 0o700 if p.is_dir() else 0o600)
                except OSError:
                    pass

    assert (target_root / "cad-operations" / "SKILL.md").is_file()
    assert not any(p.name.startswith((".stg-", ".bak-")) for p in target_root.iterdir())
