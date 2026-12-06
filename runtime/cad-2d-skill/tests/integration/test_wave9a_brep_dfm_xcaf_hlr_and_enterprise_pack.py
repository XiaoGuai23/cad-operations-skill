"""Wave 9A Integration Suite: Pillar 2 Full + Pillar 3 Full.

Covers:
1. 3D OCP B-Rep Feature-DFM (`analyze_brep_dfm`) + autonomous closed-loop `apply_dfm_remediation_patches`
   across 3D STEP/B-Rep solids, 2D DXF drawings, and 3D `FixtureChangeEngine` configurations;
2. Full 3D 6-DOF worst-case MMC/LMC mate tolerance certification (`cad-mate-tolerance-certificate/v2`),
   including `2^k` exact corner enumeration (`k <= 8`), `k > 8` extreme-axis + deterministic LHS,
   actual 3D solid clearance/collision witness transforms, sensitivity ranking, and `v1` compatibility;
3. Multi-level XCAF STEP assembly reader (`read_step_xcaf_assembly`, `cad-xcaf-bom/v1`) preserving
   UTF-8 / `\\X2\\...\\X0\\` CJK names, sRGB colors, materials, `4x4` transforms, and rolled-up BOM counts;
4. Analytic OCP HLR & section-cut projection (`project_step_analytic_views`) emitting native DXF
   `CIRCLE` / `ARC` / `ELLIPSE` / `LINE` / `SPLINE` + closed section `HATCH` (`ANSI31`);
5. Compliance-by-construction enterprise pack integration (`PipelineOptions.enterprise_pack_path` +
   `strict_by_construction=True`) achieving `constructed_compliant == True` and `post_hoc_repairs == 0`;
6. Full headless CI parity (`monkeypatch.setitem(sys.modules, "OCP", None)`) across all 3D engines.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys

import ezdxf
import pytest

from cad_skill_core.inspection.brep_dfm import (
    _is_ocp_available,
    analyze_brep_dfm,
    apply_dfm_remediation_patches as apply_3d_or_auto_dfm_patches,
)
from cad_skill_core.inspection.tolerance_and_dfm import (
    apply_dfm_remediation_patches,
    audit_mechanical_dfm,
)
from cad_skill_core.modeling3d.assembly_mates import (
    AssemblyMateSpec,
    DAGStepSpec,
    FastenerStackRule,
    MateConstraintSpec,
    certify_assembly_mates_with_tolerances,
)
from cad_skill_core.modeling3d.exporters import (
    combine_solid_meshes,
    export_step,
    export_xcaf_step_assembly,
    read_step_xcaf_assembly,
    transform_solid_mesh,
)
from cad_skill_core.modeling3d.fixture_change_engine import (
    DrillingJigConfig,
    apply_fixture_dfm_remediation_patches,
)
from cad_skill_core.modeling3d.hlr_projector import _weld_triangles_to_mesh, project_step_analytic_views
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, ExtrudePolygon3D, Flange3D
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.standards.enterprise_pack import (
    EnterprisePackManifest,
    audit_enterprise_pack,
    create_enterprise_pack,
    load_enterprise_pack,
)
from tests.helpers import copy_example


def _make_rect_solid(x0: float, x1: float, y0: float, y1: float, h: float):
    return build_solid_mesh(
        ExtrudePolygon3D(
            kind="extrude_polygon",
            outer_loop=[(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
            height=h,
            source_id="src-w9a",
        )
    )


def _build_5_defect_ocp_step(step_path: Path) -> Path:
    """Build a real 3D OCP STEP solid with 0.8mm thin wall, 0.5mm blind floor, L/D=8 hole, 0.4mm fillet & T-slot."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopAbs import TopAbs_EDGE
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    block = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 80.0, 50.0, 30.0).Shape()
    # 1. Pocket leaving a 0.8 mm thin wall on X=0 (pocket X in [0.8, 22], Y in [8, 42], Z in [6, 31])
    pocket = BRepPrimAPI_MakeBox(gp_Pnt(0.8, 8.0, 6.0), 21.2, 34.0, 25.0).Shape()
    shape = BRepAlgoAPI_Cut(block, pocket).Shape()

    # 2. Concave internal fillet R=0.4 mm (< 1.0 mm) on vertical pocket corner (X=22.0, Y=8.0)
    fillet = BRepFilletAPI_MakeFillet(shape)
    eexp = TopExp_Explorer(shape, TopAbs_EDGE)
    added_fillet = False
    while eexp.More():
        edge = TopoDS.Edge_s(eexp.Current())
        from OCP.BRepAdaptor import BRepAdaptor_Curve

        ca = BRepAdaptor_Curve(edge)
        p0 = ca.Value(ca.FirstParameter())
        p1 = ca.Value(ca.LastParameter())
        if (
            abs(p0.X() - 22.0) < 1e-3
            and abs(p1.X() - 22.0) < 1e-3
            and abs(p0.Y() - 8.0) < 1e-3
            and abs(p1.Y() - 8.0) < 1e-3
        ):
            fillet.Add(0.4, edge)
            added_fillet = True
            break
        eexp.Next()
    if added_fillet:
        shape = fillet.Shape()

    # 3. Blind hole leaving a 0.5 mm thin floor above Z=0 (`D=8 mm`, `Z in [0.5, 31]`, `L=29.5`, `L/D=3.6875`)
    blind_thin = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(38.0, 16.0, 0.5), gp_Dir(0.0, 0.0, 1.0)),
        4.0,
        30.5,
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, blind_thin).Shape()

    # 4. Deep hole with L/D = 8.0 (`D=3.0 mm`, `R=1.5 mm`, `Z in [6.0, 31.0]`, inside solid `[6.0, 30.0]` -> `L=24.0 mm`, `L/D = 8.0`)
    deep_hole = BRepPrimAPI_MakeCylinder(
        gp_Ax2(gp_Pnt(38.0, 36.0, 6.0), gp_Dir(0.0, 0.0, 1.0)),
        1.5,
        25.0,
    ).Shape()
    shape = BRepAlgoAPI_Cut(shape, deep_hole).Shape()

    # 5. 3-axis CNC T-slot undercut along Z (`neck` width 6 mm X in [57, 63], `wide` cavity width 14 mm X in [53, 67] buried at Z in [8, 15])
    neck = BRepPrimAPI_MakeBox(gp_Pnt(57.0, 10.0, 15.0), 6.0, 30.0, 16.0).Shape()
    cavity = BRepPrimAPI_MakeBox(gp_Pnt(53.0, 10.0, 8.0), 14.0, 30.0, 7.0).Shape()
    shape = BRepAlgoAPI_Cut(shape, neck).Shape()
    shape = BRepAlgoAPI_Cut(shape, cavity).Shape()

    writer = STEPControl_Writer()
    writer.WS().TransferWriter().FinderProcess().SetMessenger(
        Message_Messenger(Message_PrinterOStream(Message_Fail))
    )
    writer.Transfer(shape, STEPControl_AsIs)
    writer.Write(str(step_path))
    return step_path


def _build_defect_mesh_solid() -> SolidMesh3D:
    """Pure-Python watertight manifold solid with 0.8mm thin wall, 0.5mm blind floor, L/D=8 hole & T-slot undercut."""
    import numpy as np

    # Sub-solid 1: Box (`30 x 30 x 24`) with a `D=3.0 mm`, `L=24.0 mm` (`L/D = 8.0`) Z through-hole
    deep_hole_block = build_solid_mesh(
        Box3D(
            kind="box",
            width=30.0,
            depth=30.0,
            height=24.0,
            through_holes=[(0.0, 0.0, 3.0)],
            source_id="s-deep",
        ),
        circle_segments=32,
    )

    # Sub-solid 2: Extruded XZ profile (`Y in [0, 28]`) with `0.8 mm` thin vertical wall + T-slot 3-axis Z undercut
    # CCW profile in `(u=X, v=Z)`: outer `X in [0, 40], Z in [0, 24]`, pocket `X in [0.8, 12], Z in [6, 24]` (0.8mm wall),
    # T-slot neck `X in [24, 30], Z in [15, 24]` opening into buried cavity `X in [20, 34], Z in [8, 15]`.
    xz_profile = [
        (0.0, 0.0),
        (40.0, 0.0),
        (40.0, 24.0),
        (30.0, 24.0),
        (30.0, 15.0),
        (34.0, 15.0),
        (34.0, 8.0),
        (20.0, 8.0),
        (20.0, 15.0),
        (24.0, 15.0),
        (24.0, 24.0),
        (12.0, 24.0),
        (12.0, 6.0),
        (0.8, 6.0),
        (0.8, 24.0),
        (0.0, 24.0),
    ]
    extruded_xz = build_solid_mesh(
        ExtrudePolygon3D(kind="extrude_polygon", outer_loop=xz_profile, height=28.0, source_id="s-tslot")
    )
    # Map `(u, v, w) -> (X = u + 30, Y = -w + 14, Z = v)` (det = +1 right-handed rotation, preserves outward normals!)
    v_ts = extruded_xz.vertices.copy()
    verts_mapped = np.column_stack([v_ts[:, 0] + 30.0, 14.0 - v_ts[:, 2], v_ts[:, 1]])
    tslot_mesh = _weld_triangles_to_mesh(verts_mapped[extruded_xz.faces])

    # Sub-solid 3: Cylindrical cup (`R_outer=12`, `Z in [0, 15]`) with blind hole (`R_inner=4`, `Z in [0.5, 15]` -> `0.5 mm` floor!)
    n_seg = 32
    angs = np.linspace(0.0, 2.0 * math.pi, n_seg, endpoint=False)
    cx0, cy0 = -35.0, 0.0
    r_out, r_in = 12.0, 4.0
    z_bot, z_flr, z_top = 0.0, 0.5, 15.0
    cup_tris: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]] = []
    for k in range(n_seg):
        c0, s0 = math.cos(float(angs[k])), math.sin(float(angs[k]))
        c1, s1 = math.cos(float(angs[(k + 1) % n_seg])), math.sin(float(angs[(k + 1) % n_seg]))
        # Bottom disk at z=0 (outward normal -Z)
        cup_tris.append(((cx0, cy0, z_bot), (cx0 + r_out * c1, cy0 + r_out * s1, z_bot), (cx0 + r_out * c0, cy0 + r_out * s0, z_bot)))
        # Outer cylinder wall (outward normal +radial)
        cup_tris.append(((cx0 + r_out * c0, cy0 + r_out * s0, z_bot), (cx0 + r_out * c1, cy0 + r_out * s1, z_bot), (cx0 + r_out * c1, cy0 + r_out * s1, z_top)))
        cup_tris.append(((cx0 + r_out * c0, cy0 + r_out * s0, z_bot), (cx0 + r_out * c1, cy0 + r_out * s1, z_top), (cx0 + r_out * c0, cy0 + r_out * s0, z_top)))
        # Top annular rim at z=15 (outward normal +Z)
        cup_tris.append(((cx0 + r_in * c0, cy0 + r_in * s0, z_top), (cx0 + r_out * c0, cy0 + r_out * s0, z_top), (cx0 + r_out * c1, cy0 + r_out * s1, z_top)))
        cup_tris.append(((cx0 + r_in * c0, cy0 + r_in * s0, z_top), (cx0 + r_out * c1, cy0 + r_out * s1, z_top), (cx0 + r_in * c1, cy0 + r_in * s1, z_top)))
        # Inner blind hole wall z in [0.5, 15] (outward solid normal points INWARD toward hole axis!)
        cup_tris.append(((cx0 + r_in * c0, cy0 + r_in * s0, z_flr), (cx0 + r_in * c0, cy0 + r_in * s0, z_top), (cx0 + r_in * c1, cy0 + r_in * s1, z_top)))
        cup_tris.append(((cx0 + r_in * c0, cy0 + r_in * s0, z_flr), (cx0 + r_in * c1, cy0 + r_in * s1, z_top), (cx0 + r_in * c1, cy0 + r_in * s1, z_flr)))
        # Blind hole floor disk at z=0.5 (outward solid normal +Z)
        cup_tris.append(((cx0, cy0, z_flr), (cx0 + r_in * c0, cy0 + r_in * s0, z_flr), (cx0 + r_in * c1, cy0 + r_in * s1, z_flr)))
    blind_cup = _weld_triangles_to_mesh(np.asarray(cup_tris, dtype=np.float64))

    return combine_solid_meshes([deep_hole_block, tslot_mesh, blind_cup])


@pytest.mark.skipif(not _is_ocp_available(), reason="OCP B-Rep kernel not installed in this environment")
def test_pillar2_ocp_brep_dfm_exact_detection_and_closed_loop_step_healing(tmp_path: Path) -> None:
    """Pillar 2 Gate (OCP): Detect 0.8mm wall, 0.5mm floor, L/D=8 hole, 0.4mm fillet & T-slot undercut, then heal to 0 violations."""
    step_in = _build_5_defect_ocp_step(tmp_path / "defective_bracket.step")

    report = analyze_brep_dfm(
        step_in,
        min_wall_mm=1.5,
        min_floor_mm=1.5,
        max_hole_ld=6.0,
        min_internal_radius_mm=1.0,
        tool_axis=(0.0, 0.0, 1.0),
    )
    assert report["schema_version"] == "cad-brep-dfm-report/v1"
    assert report["engine"] == "ocp_brep"
    assert report["ocp_available"] is True
    assert report["face_classification"]["Plane"] >= 6
    assert report["face_classification"]["Cylinder"] >= 3

    codes = {v["code"] for v in report["violations"]}
    assert {
        "THIN_WALL_3D",
        "BLIND_HOLE_THIN_FLOOR",
        "DEEP_HOLE_LD_RATIO",
        "INTERNAL_CORNER_RADIUS",
        "CNC_UNDERCUT_3AXIS",
    }.issubset(codes)

    assert abs(float(report["measured_min_wall_mm"]) - 0.8) <= 1e-3
    assert abs(float(report["measured_min_floor_mm"]) - 0.5) <= 1e-3
    assert abs(float(report["measured_max_hole_ld"]) - 8.0) <= 1e-2
    assert abs(float(report["measured_min_internal_radius_mm"]) - 0.4) <= 1e-3
    assert int(report["undercut_count"]) >= 1
    assert len(report["remediation_patches"]) >= 5

    healed_step = tmp_path / "healed_bracket.step"
    heal_res = apply_dfm_remediation_patches(
        step_in,
        report["remediation_patches"],
        mode="auto",
        output_path=healed_step,
    )
    assert heal_res["status"] == "passed"
    assert healed_step.is_file()
    assert heal_res["after_violation_count"] == 0

    recheck = analyze_brep_dfm(
        healed_step,
        min_wall_mm=1.5,
        min_floor_mm=1.5,
        max_hole_ld=6.0,
        min_internal_radius_mm=1.0,
        tool_axis=(0.0, 0.0, 1.0),
    )
    assert recheck["violations"] == []


def test_pillar2_mesh_fallback_brep_dfm_parity_without_ocp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Headless CI Gate: `analyze_brep_dfm` with `OCP=None` detects thin wall, blind floor, L/D=8 & 3-axis undercut."""
    monkeypatch.setitem(sys.modules, "OCP", None)
    mesh = _build_defect_mesh_solid()
    step_fb = export_step(mesh, tmp_path / "faceted_defects.step", part_name="defective_part")

    report = analyze_brep_dfm(
        step_fb,
        min_wall_mm=1.5,
        min_floor_mm=1.5,
        max_hole_ld=6.0,
        min_internal_radius_mm=1.0,
        tool_axis=(0.0, 0.0, 1.0),
    )
    assert report["schema_version"] == "cad-brep-dfm-report/v1"
    assert report["engine"] == "mesh_fallback"
    assert report["ocp_available"] is False

    codes = {v["code"] for v in report["violations"]}
    assert "THIN_WALL_3D" in codes
    assert "BLIND_HOLE_THIN_FLOOR" in codes
    assert "DEEP_HOLE_LD_RATIO" in codes
    assert "CNC_UNDERCUT_3AXIS" in codes
    assert len(report["remediation_patches"]) >= 4


def test_pillar2_closed_loop_2d_dxf_and_3d_fixture_auto_remediation(tmp_path: Path) -> None:
    """Closed-loop `apply_dfm_remediation_patches` heals both 2D DXF thin-edge holes and 3D `DrillingJigConfig`."""
    # 1. 2D DXF plate with hole 0.6 mm from left outer edge (`x=0`, hole center `(5.6, 25)`, `R=5` -> ligament = 0.6 mm < 2.0 mm)
    dxf_in = tmp_path / "thin_edge_plate.dxf"
    doc = ezdxf.new("R2010", units=ezdxf.units.MM)
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7, lineweight=50)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (80.0, 0.0), (80.0, 50.0), (0.0, 50.0)], close=True, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((5.6, 25.0), 5.0, dxfattribs={"layer": "OUTLINE"})
    doc.saveas(dxf_in)

    dfm_before = audit_mechanical_dfm(dxf_path=dxf_in, min_wall_thickness_mm=2.0)
    assert dfm_before["issue_count"] >= 1
    assert len(dfm_before["remediation_patches"]) >= 1

    dxf_healed = tmp_path / "healed_plate.dxf"
    res_2d = apply_dfm_remediation_patches(
        dxf_in,
        dfm_before["remediation_patches"],
        mode="2d_dxf",
        output_path=dxf_healed,
    )
    assert res_2d["status"] == "passed"
    assert dxf_healed.is_file()
    dfm_after = audit_mechanical_dfm(dxf_path=dxf_healed, min_wall_thickness_mm=2.0)
    assert dfm_after["issue_count"] == 0

    # 2. 3D parametric DrillingJigConfig closed-loop remediation via `FixtureChangeEngine`
    # M8 counterbore depth = 8.5 mm on base_thickness = 12.0 mm leaves 3.5 mm web; heal with min_floor_mm=4.5!
    jig_cfg = DrillingJigConfig(base_thickness=12.0, base_width=140.0, base_depth=100.0)
    fixture_patches = [
        {
            "patch_id": "fix_01",
            "target_feature": "base_floor",
            "patch_type": "thicken_blind_hole_floor",
            "param_delta_mm": 3.0,
            "expected_resolved_rule": "BLIND_HOLE_THIN_FLOOR",
        },
        {
            "patch_id": "fix_02",
            "target_feature": "outer_envelope",
            "patch_type": "expand_outer_plate",
            "param_delta_mm": 6.0,
            "expected_resolved_rule": "THIN_WALL_3D",
        },
    ]
    res_fix = apply_fixture_dfm_remediation_patches(jig_cfg, fixture_patches, min_floor_mm=4.5)
    assert res_fix["status"] == "passed"
    assert res_fix["after_violation_count"] == 0
    healed_cfg = res_fix["healed_config"]
    assert float(healed_cfg["base_thickness"]) >= 13.5
    assert float(healed_cfg["base_width"]) >= 140.0

    res_auto = apply_3d_or_auto_dfm_patches(jig_cfg, fixture_patches, mode="auto", min_floor_mm=4.5)
    assert res_auto["status"] == "passed"
    assert res_auto["after_violation_count"] == 0


def test_pillar2_6dof_mmc_lmc_worst_case_corner_collision_and_v1_compat() -> None:
    """Pillar 2 Gate: 6-DOF `2^k` & `k > 8` MMC/LMC mate tolerance v2 catches worst-case corner collision (< 0 mm)."""
    base_box = _make_rect_solid(0.0, 100.0, 0.0, 40.0, 20.0)
    slider_box = transform_solid_mesh(_make_rect_solid(60.0, 100.0, 5.0, 35.0, 20.0), translate=(0.0, 0.0, 20.0))
    # Stop wall placed at X in [100.15, 120.0], clear of slider_box by +0.15 mm nominally;
    # H11/c11 loose fit passes 1D MMC virtual condition (+0.030 mm > 0), yet LMC play + MMC bonus shifts slider +0.245 mm -> collision!
    close_wall = _make_rect_solid(100.15, 120.0, 0.0, 40.0, 50.0)

    spec_v2 = AssemblyMateSpec(
        assembly_family="drilling_jig",
        title_zh="滑块限位工装",
        dag_nodes=(DAGStepSpec(step_id="s1", title_zh="安装滑块"),),
        mates=(
            MateConstraintSpec(
                mate_id="slider_on_base",
                kind="face_contact",
                parent="base.top",
                child="slider.bottom",
            ),
        ),
        fastener_rule=FastenerStackRule(standard_kind="blind_socket_cap_gbt70"),
        tolerance_links=(
            {
                "mate_id": "slider_on_base",
                "nominal_mm": 10.0,
                "hole_zone": "H11",
                "shaft_zone": "c11",
                "position_tol_mm": 0.05,
                "material_condition": "MMC",
                "perpendicularity_tol_mm": 0.02,
                "datum_length_mm": 30.0,
            },
        ),
    )

    cert_fail = certify_assembly_mates_with_tolerances(
        spec_v2,
        {"base": base_box, "slider": slider_box, "stop_wall": close_wall},
    )
    assert cert_fail["schema_version"] == "cad-mate-tolerance-certificate/v2"
    assert cert_fail["nominal_3d_collision_check"]["passed"] is True
    assert cert_fail["nominal_min_clearance_mm"] > 0.05
    assert cert_fail["worst_case_min_clearance_mm"] < 0.0
    assert cert_fail["certified"] is False
    assert cert_fail["status"] == "interference_risk"
    witness = cert_fail["worst_case_corner_witness"]
    assert witness["enumeration_strategy"] == "exact_2_pow_k"
    assert witness["evaluated_corner_count"] == 2 ** witness["active_dof_count"]
    assert witness["governing_pair_or_mate"] == "slider<->stop_wall"
    assert "slider" in witness["part_transforms_4x4"]
    assert len(cert_fail["sensitivity_ranking"]) == witness["active_dof_count"]

    # Relocate stop wall to x=101.00 (+1.0 mm nominal gap) -> certified across all 2^k corners!
    safe_wall = _make_rect_solid(101.00, 120.0, 0.0, 40.0, 50.0)
    cert_pass = certify_assembly_mates_with_tolerances(
        spec_v2,
        {"base": base_box, "slider": slider_box, "stop_wall": safe_wall},
    )
    assert cert_pass["schema_version"] == "cad-mate-tolerance-certificate/v2"
    assert cert_pass["certified"] is True
    assert cert_pass["status"] == "certified"
    assert cert_pass["worst_case_min_clearance_mm"] > 0.0

    # k > 8 deterministic extreme-axis + LHS enumeration check
    stage2_box = transform_solid_mesh(_make_rect_solid(62.0, 95.0, 8.0, 32.0, 15.0), translate=(0.0, 0.0, 40.0))
    stage3_box = transform_solid_mesh(_make_rect_solid(64.0, 90.0, 10.0, 30.0, 12.0), translate=(0.0, 0.0, 55.0))
    spec_k_gt_8 = AssemblyMateSpec(
        assembly_family="drilling_jig",
        title_zh="三级精密叠台",
        dag_nodes=(DAGStepSpec(step_id="s1", title_zh="三级装配"),),
        mates=(
            MateConstraintSpec(mate_id="m1", kind="face_contact", parent="base.top", child="slider.bottom"),
            MateConstraintSpec(mate_id="m2", kind="face_contact", parent="slider.top", child="stage2.bottom"),
            MateConstraintSpec(mate_id="m3", kind="face_contact", parent="stage2.top", child="stage3.bottom"),
        ),
        fastener_rule=FastenerStackRule(standard_kind="blind_socket_cap_gbt70"),
        tolerance_links=(
            {"mate_id": "m1", "nominal_mm": 10.0, "hole_zone": "H8", "shaft_zone": "f7", "position_tol_mm": 0.1, "perpendicularity_tol_mm": 0.08, "rz_tol_deg": 0.2},
            {"mate_id": "m2", "nominal_mm": 10.0, "hole_zone": "H8", "shaft_zone": "f7", "position_tol_mm": 0.1, "perpendicularity_tol_mm": 0.08, "rz_tol_deg": 0.2},
            {"mate_id": "m3", "nominal_mm": 10.0, "hole_zone": "H8", "shaft_zone": "f7", "position_tol_mm": 0.1, "perpendicularity_tol_mm": 0.08, "rz_tol_deg": 0.2},
        ),
    )
    meshes_k = {"base": base_box, "slider": slider_box, "stage2": stage2_box, "stage3": stage3_box, "stop_wall": safe_wall}
    cert_lhs_a = certify_assembly_mates_with_tolerances(spec_k_gt_8, meshes_k)
    cert_lhs_b = certify_assembly_mates_with_tolerances(spec_k_gt_8, meshes_k)
    assert cert_lhs_a["worst_case_corner_witness"]["active_dof_count"] > 8
    assert cert_lhs_a["worst_case_corner_witness"]["enumeration_strategy"] == "extreme_axes_plus_deterministic_lhs"
    assert cert_lhs_a["certificate_sha256"] == cert_lhs_b["certificate_sha256"]

    # Wave 8A `v1` backward compatibility when called without `AssemblyMateSpec.tolerance_links` or `v2` flags
    cert_v1 = certify_assembly_mates_with_tolerances(
        [MateConstraintSpec(mate_id="m1", kind="face_contact", parent="base.top", child="slider.bottom")],
        {"base": base_box, "slider": slider_box},
        tolerance_links={"m1": "H7/g6"},
    )
    assert cert_v1["schema_version"] == "cad-mate-tolerance-certificate/v1"


def test_pillar3_multilevel_xcaf_step_assembly_utf8_bom_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pillar 3 Gate: Multi-level UTF-8 (`主轴箱装配`) instanced STEP assembly BOM in both OCP XCAF and fallback modes."""
    housing = _make_rect_solid(0.0, 90.0, 0.0, 60.0, 40.0)
    shaft = _make_rect_solid(0.0, 20.0, 0.0, 20.0, 60.0)
    bearing = _make_rect_solid(0.0, 16.0, 0.0, 16.0, 10.0)

    step_asm = export_xcaf_step_assembly(
        tmp_path / "spindle_assembly.step",
        root_name="主轴箱装配",
        parts={
            "箱体底座": {"mesh": housing, "color_rgb": (0.35, 0.45, 0.65), "material": "HT250"},
            "主轴": {"mesh": shaft, "color_rgb": (0.75, 0.78, 0.82), "material": "40Cr"},
            "轴承_6205": {"mesh": bearing, "color_rgb": (0.85, 0.65, 0.20), "material": "GCr15"},
        },
        subassemblies={
            "主轴分总成": [
                {"target": "主轴", "instance_name": "主轴_1", "translation": (15.0, 20.0, 5.0)},
                {"target": "轴承_6205", "instance_name": "前端轴承", "translation": (15.0, 20.0, 10.0)},
                {"target": "轴承_6205", "instance_name": "后端轴承", "translation": (15.0, 20.0, 48.0)},
            ]
        },
        root_occurrences=[
            {"target": "箱体底座", "instance_name": "箱体_1", "translation": (0.0, 0.0, 0.0)},
            {"target": "主轴分总成", "instance_name": "主轴单元_A", "translation": (20.0, 10.0, 12.0)},
            {"target": "轴承_6205", "instance_name": "副轴支撑轴承", "translation": (65.0, 30.0, 12.0)},
        ],
    )

    if _is_ocp_available():
        bom_ocp = read_step_xcaf_assembly(step_asm)
        assert bom_ocp["schema_version"] == "cad-xcaf-bom/v1"
        assert bom_ocp["engine"] == "ocp_xcaf"
        assert bom_ocp["ocp_available"] is True
        assert bom_ocp["root_name"] == "主轴箱装配"
        assert bom_ocp["total_leaf_instances"] == 5
        by_part_ocp = {r["part_name"]: r for r in bom_ocp["bom_rows"]}
        assert by_part_ocp["轴承_6205"]["quantity"] == 3
        assert by_part_ocp["轴承_6205"]["material"] == "GCr15"
        assert by_part_ocp["轴承_6205"]["color_rgb"] == [0.85, 0.65, 0.2]
        # Verify nested world transform composition (`(20,10,12) + (15,20,48) = (35,30,60)`)
        rear_occ = next(o for o in bom_ocp["occurrences"] if o["instance_name"] == "后端轴承")
        w_mat = rear_occ["world_transform_4x4"]
        assert (w_mat[0][3], w_mat[1][3], w_mat[2][3]) == pytest.approx((35.0, 30.0, 60.0), abs=1e-4)

    monkeypatch.setitem(sys.modules, "OCP", None)
    bom_fb = read_step_xcaf_assembly(step_asm)
    assert bom_fb["schema_version"] == "cad-xcaf-bom/v1"
    assert bom_fb["engine"] == "pure_python_fallback"
    assert bom_fb["ocp_available"] is False
    assert bom_fb["root_name"] == "主轴箱装配"
    assert bom_fb["total_leaf_instances"] == 5
    by_part_fb = {r["part_name"]: r for r in bom_fb["bom_rows"]}
    assert by_part_fb["轴承_6205"]["quantity"] == 3
    assert by_part_fb["轴承_6205"]["material"] == "GCr15"
    assert by_part_fb["轴承_6205"]["color_rgb"] == [0.85, 0.65, 0.2]


def test_pillar3_analytic_hlr_native_curves_and_section_hatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pillar 3 Gate: Analytic `CIRCLE`/`ARC`/`ELLIPSE` radius error `< 1e-4 mm` + closed section `HATCH` + CI fallback."""
    if _is_ocp_available():
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
        from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
        from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
        from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

        outer = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 32.5, 40.0).Shape()
        bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 13.75, 42.0).Shape()
        flange = BRepAlgoAPI_Cut(outer, bore).Shape()
        # Add full-height D-flat cut on outer cylinder to produce an analytic `ARC` (`< 360 deg`) alongside inner full `CIRCLE`
        notch = BRepPrimAPI_MakeBox(gp_Pnt(26.0, -35.0, -1.0), 15.0, 70.0, 42.0).Shape()
        part = BRepAlgoAPI_Cut(flange, notch).Shape()

        step_p = tmp_path / "analytic_flange.step"
        writer = STEPControl_Writer()
        writer.WS().TransferWriter().FinderProcess().SetMessenger(
            Message_Messenger(Message_PrinterOStream(Message_Fail))
        )
        writer.Transfer(part, STEPControl_AsIs)
        writer.Write(str(step_p))

        dxf_ocp = tmp_path / "analytic_ocp.dxf"
        res_ocp = project_step_analytic_views(
            step_p,
            views=("front", "top", "right", "iso"),
            section_plane={"origin": (0.0, 0.0, 0.0), "normal": (0.0, -1.0, 0.0), "target_view": "front"},
            output_dxf_path=dxf_ocp,
        )
        assert res_ocp["engine"] == "ocp_hlr"
        assert res_ocp["ocp_available"] is True
        assert res_ocp["section_applied"] is True
        assert res_ocp["audit_error_count"] == 0
        assert res_ocp["entity_summary"].get("CIRCLE", 0) >= 1
        assert res_ocp["entity_summary"].get("ARC", 0) >= 1
        assert res_ocp["entity_summary"].get("ELLIPSE", 0) >= 1
        assert res_ocp["entity_summary"].get("HATCH", 0) >= 2

        top_circles = [c for c in res_ocp["views"]["top"]["circles"] if c["visibility"] == "visible"]
        bore_circle = min(top_circles, key=lambda c: c["radius"])
        assert abs(float(bore_circle["radius"]) - 13.75) < 1e-4
        top_arcs = [a for a in res_ocp["views"]["top"]["arcs"] if a["visibility"] == "visible"]
        assert any(abs(float(a["radius"]) - 32.5) < 1e-4 for a in top_arcs)

        reopened = ezdxf.readfile(dxf_ocp)
        assert len(reopened.audit().errors) == 0
        dxf_types = {e.dxftype() for e in reopened.modelspace()}
        assert {"CIRCLE", "ARC", "ELLIPSE", "LINE", "HATCH"}.issubset(dxf_types)
    else:
        flange_mesh = build_solid_mesh(
            Flange3D(
                kind="flange_3d",
                outer_diameter=65.0,
                bore_diameter=27.5,
                thickness=40.0,
                hole_count=0,
                source_id="s-flg",
            ),
            circle_segments=64,
        )
        step_p = export_step(flange_mesh, tmp_path / "faceted_flange.step", part_name="flange")

    # Headless CI fallback check (`OCP = None`)
    monkeypatch.setitem(sys.modules, "OCP", None)
    dxf_fb = tmp_path / "analytic_fb.dxf"
    res_fb = project_step_analytic_views(
        step_p,
        views=("front", "top", "right"),
        section_plane={"origin": (0.0, 0.0, 0.0), "normal": (0.0, -1.0, 0.0), "target_view": "front"},
        output_dxf_path=dxf_fb,
    )
    assert res_fb["engine"] == "mesh_fallback"
    assert res_fb["ocp_available"] is False
    assert res_fb["section_applied"] is True
    assert res_fb["audit_error_count"] == 0
    assert res_fb["entity_summary"].get("CIRCLE", 0) >= 1
    assert res_fb["entity_summary"].get("HATCH", 0) >= 1
    top_fb_circles = [c for c in res_fb["views"]["top"]["circles"] if c["visibility"] == "visible"]
    assert any(abs(float(c["radius"]) - 13.75) < 1e-3 for c in top_fb_circles)
    assert len(ezdxf.readfile(dxf_fb).audit().errors) == 0


def test_pillar3_enterprise_pack_compliant_by_construction_zero_post_hoc_repairs(tmp_path: Path) -> None:
    """Pillar 3 Gate: `PipelineOptions(enterprise_pack_path=..., strict_by_construction=True)` achieves `post_hoc_repairs == 0`."""
    pack_info = create_enterprise_pack(
        tmp_path / "institute_std.cad-pack.zip",
        pack_id="inst-heavy-2026",
        organization_name="中国重型机械工程设计研究院",
        org_code="CHMEDI",
        base_standard_profile="gb-heavy-machinery",
        include_countersign_bar=True,
    )
    pack_zip = Path(pack_info["pack_path"])
    manifest, pack_std = load_enterprise_pack(pack_zip)
    assert isinstance(manifest, EnterprisePackManifest)

    task_dir = copy_example("simple-flange", tmp_path)
    res = run_task(
        task_dir,
        PipelineOptions(
            run_autocad=False,
            enterprise_pack_path=pack_zip,
            strict_by_construction=True,
        ),
    )
    assert res.status == "partial"
    assert res.enterprise_compliance_report is not None
    assert res.enterprise_compliance_report["passed"] is True
    assert res.enterprise_compliance_report["constructed_compliant"] is True
    assert res.enterprise_compliance_report["post_hoc_repairs"] == 0
    assert res.enterprise_compliance_report["pre_layout_applied"] is True
    assert res.enterprise_compliance_report["strict_by_construction"] is True

    dxf_out = task_dir / "output" / "drawing.dxf"
    indep = audit_enterprise_pack(dxf_out, pack_zip)
    assert indep["passed"] is True
    assert indep["issues"] == []
    assert indep["title_block_overlaps"] == []

    # Verify canonical layer colors & lineweights were constructed directly from the enterprise pack
    doc = ezdxf.readfile(dxf_out)
    for lname, lstyle in pack_std.layers.items():
        lay = doc.layers.get(lname)
        assert abs(int(lay.color)) == int(lstyle.color)
        assert int(lay.dxf.lineweight) == int(round(lstyle.lineweight_mm * 100.0))

    audit_payload = json.loads(res.audit_path.read_text(encoding="utf-8"))
    assert audit_payload["enterprise_compliance_report"]["constructed_compliant"] is True
    assert audit_payload["enterprise_compliance_report"]["post_hoc_repairs"] == 0
