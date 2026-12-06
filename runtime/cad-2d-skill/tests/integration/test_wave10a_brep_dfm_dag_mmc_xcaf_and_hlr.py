r"""Wave 10A Integration Suite: Pillar 2 & Pillar 3 Adversarial Hardening & Kernel Upgrades.

Covers all 8 P0 + 3 P1 adversarial defects and architectural upgrades across both real `OCP`
and headless (`sys.modules["OCP"] = None`) execution modes:
1. `DFM-P0-WASHER-THIN-PLATE-MISSED`: perforated thin plates & round washers (`40x40x1.0 mm` with `Ø20` hole)
   detected via witness-pair & interior UV normal projection without central-hole midpoint cancellation;
2. `DFM-P0-HEAL-CLEAN-DXF-CRASH`: zero-patch clean DXF / in-memory `ezdxf.Drawing` & directory `output_path`
   handling in `apply_dfm_remediation_patches(..., mode="2d_dxf")`;
3. `DFM-P0-MULTI-UNDERCUT-UNION-AABB`: Union-Find spatial connected-component clustering for disjoint 3-axis
   CNC T-slot undercuts with localized per-slot remediation patches preserving middle part geometry;
4. `MMC-P0-2PART-MATED-LEVER-CLASH` + `NAN/INF/NEG` validation + Kahn DAG topological order invariance + `LMC` bonus;
5. `XCAF-P0-SEMICOLON-CYCLIC-AND-DAG-BOMB` + `\X4\FFFFFFFF\X0\` safe Unicode guard + multi-solid parity;
6. `HLR-P0-FALLBACK-UBRACKET-ZERO-HATCH` + partial-arc fillet mesh synthesis + native `"left"` view projection;
7. `ENT_STD_TEXT` variable height (`0.0`), enterprise drawing-number encoding, compact `120x30` titleblock,
   and assembly BOM zero-repair `strict_by_construction=True` synthesis.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import time
import warnings

import ezdxf
import pytest

from cad_skill_core.inspection.brep_dfm import (
    _is_ocp_available,
    analyze_brep_dfm,
    apply_dfm_remediation_patches,
)
from cad_skill_core.inspection.tolerance_and_dfm import audit_mechanical_dfm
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
    transform_solid_mesh,
)
from cad_skill_core.modeling3d.hlr_projector import _weld_triangles_to_mesh, project_step_analytic_views
from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D, build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, ExtrudePolygon3D, Flange3D
from cad_skill_core.modeling3d.step_hlr import _extract_analytic_step_fallback_mesh
from cad_skill_core.modeling3d.step_xcaf import (
    MAX_XCAF_EXPANDED_INSTANCES,
    decode_step_string,
    read_step_xcaf_assembly,
)
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.standards.enterprise_pack import (
    apply_enterprise_pack_to_dxf,
    audit_enterprise_pack,
    create_enterprise_pack,
)
from tests.helpers import copy_example


def _make_rect_solid(x0: float, x1: float, y0: float, y1: float, h: float, z0: float = 0.0) -> SolidMesh3D:
    m = build_solid_mesh(
        ExtrudePolygon3D(
            kind="extrude_polygon",
            outer_loop=[(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
            height=h,
            source_id="w10a-rect",
        )
    )
    return transform_solid_mesh(m, translate=(0.0, 0.0, z0)) if abs(z0) > 1e-9 else m


def _extrude_xz_profile_along_y(xz_loop: list[tuple[float, float]], depth_y: float) -> SolidMesh3D:
    raw = build_solid_mesh(
        ExtrudePolygon3D(kind="extrude_polygon", outer_loop=xz_loop, height=depth_y, source_id="w10a-xz")
    )
    tris = raw.vertices[raw.faces].copy()
    # Map (x, y_old=z, z_old=y_ext) -> (x, depth_y - z_old, y_old), which has det = +1 (preserves outward normals)
    mapped = tris.copy()
    mapped[:, :, 1] = depth_y - tris[:, :, 2]
    mapped[:, :, 2] = tris[:, :, 1]
    return _weld_triangles_to_mesh(mapped)


def _write_ocp_step(shape: object, dest: Path) -> Path:
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Message import Message_Fail, Message_Messenger, Message_PrinterOStream
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    writer.WS().TransferWriter().FinderProcess().SetMessenger(
        Message_Messenger(Message_PrinterOStream(Message_Fail))
    )
    writer.Transfer(shape, STEPControl_AsIs)
    assert writer.Write(str(dest)) == IFSelect_RetDone
    return dest


def test_wave10a_dfm_perforated_thin_washer_ocp_and_headless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Square `40x40x1.0` perforated plate & round `OD40/ID20/H1.0` washer must report `THIN_WALL_3D`."""
    round_washer_mesh = build_solid_mesh(
        Flange3D(
            kind="flange_3d",
            outer_diameter=40.0,
            bore_diameter=20.0,
            thickness=1.0,
            hole_count=0,
            source_id="w10a-washer",
        ),
        circle_segments=48,
    )
    hole_pts = [
        (10.0 * math.cos(2.0 * math.pi * k / 32), 10.0 * math.sin(2.0 * math.pi * k / 32))
        for k in range(32)
    ]
    square_washer_mesh = build_solid_mesh(
        ExtrudePolygon3D(
            kind="extrude_polygon",
            outer_loop=[(-20.0, -20.0), (20.0, -20.0), (20.0, 20.0), (-20.0, 20.0)],
            inner_loops=[hole_pts],
            height=1.0,
            source_id="w10a-sq-washer",
        )
    )

    if _is_ocp_available():
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
        from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

        plate = BRepPrimAPI_MakeBox(gp_Pnt(-20.0, -20.0, 0.0), 40.0, 40.0, 1.0).Shape()
        bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 10.0, 3.0).Shape()
        sq_step = _write_ocp_step(BRepAlgoAPI_Cut(plate, bore).Shape(), tmp_path / "sq_washer.step")

        outer_cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 20.0, 1.0).Shape()
        rnd_step = _write_ocp_step(BRepAlgoAPI_Cut(outer_cyl, bore).Shape(), tmp_path / "rnd_washer.step")

        for st_p in (sq_step, rnd_step):
            rep = analyze_brep_dfm(st_p, min_wall_mm=1.5)
            assert rep["engine"] == "ocp_brep"
            assert rep["passed"] is False
            thin = [v for v in rep["violations"] if v["rule_id"] == "THIN_WALL_3D"]
            assert len(thin) >= 1
            assert abs(float(thin[0]["measured_mm"]) - 1.0) < 0.05

        # Countersunk Ø6 through-hole in 20 mm thick block must NOT false-positive as blind-hole floor
        blk = BRepPrimAPI_MakeBox(gp_Pnt(-15.0, -15.0, 0.0), 30.0, 30.0, 20.0).Shape()
        thru = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.0, 22.0).Shape()
        csk = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(0.0, 0.0, 17.0), gp_Dir(0.0, 0.0, 1.0)), 3.0, 6.0, 3.01).Shape()
        csk_shape = BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(blk, thru).Shape(), csk).Shape()
        rep_csk = analyze_brep_dfm(csk_shape, min_wall_mm=1.5, min_floor_mm=1.0)
        assert rep_csk["passed"] is True
        assert rep_csk["violations"] == []

    # Headless fallback parity (`OCP = None`)
    monkeypatch.setitem(sys.modules, "OCP", None)
    for mesh_w in (square_washer_mesh, round_washer_mesh):
        rep_fb = analyze_brep_dfm(mesh_w, min_wall_mm=1.5)
        assert rep_fb["engine"] == "mesh_fallback"
        assert rep_fb["passed"] is False
        assert any(v["rule_id"] == "THIN_WALL_3D" for v in rep_fb["violations"])


def test_wave10a_dfm_clean_dxf_empty_patches_and_dir_output(tmp_path: Path) -> None:
    """Zero-patch clean 2D DXF & directory `output_path` heal cleanly without `UnboundLocalError`."""
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0.0, 0.0), (80.0, 0.0), (80.0, 50.0), (0.0, 50.0)], close=True)
    msp.add_circle((40.0, 25.0), 6.0)

    out_dir = tmp_path / "heal_out_dir"
    out_dir.mkdir()
    res_mem = apply_dfm_remediation_patches(doc, [], output_path=out_dir, mode="2d_dxf")
    assert res_mem["status"] == "passed"
    assert res_mem["after_violation_count"] == 0
    assert Path(res_mem["output_path"]) == (out_dir / "remediated.dxf").resolve()
    assert Path(res_mem["output_path"]).is_file()

    clean_dxf = tmp_path / "clean_plate.dxf"
    doc.saveas(clean_dxf)
    res_file = apply_dfm_remediation_patches(clean_dxf, [], output_path=out_dir, mode="2d_dxf")
    assert res_file["status"] == "passed"
    assert Path(res_file["output_path"]).is_file()

    with pytest.raises(ValueError, match="finite"):
        audit_mechanical_dfm(clean_dxf, min_wall_thickness_mm=float("nan"))
    with pytest.raises(ValueError, match="> 0"):
        analyze_brep_dfm(_make_rect_solid(0.0, 20.0, 0.0, 20.0, 10.0), min_wall_mm=-1.0)


def test_wave10a_dfm_multi_undercut_spatial_clustering_and_local_healing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two widely separated T-slots (`x=5..15` & `x=105..115`) emit 2 local patches without middle-span corruption."""
    # Construct 120x30x28 block along X with two independent T-slots open at top Z=28 (extruded along Y=0..30)
    # Cross-section in XZ (extruded in Y by building XZ polygon then rotating +90 deg around X)
    xz_poly = [
        (0.0, 0.0),
        (120.0, 0.0),
        (120.0, 28.0),
        # Right T-slot neck x=107..113, cavity x=104..116 at z=12..18
        (113.0, 28.0),
        (113.0, 18.0),
        (116.0, 18.0),
        (116.0, 12.0),
        (104.0, 12.0),
        (104.0, 18.0),
        (107.0, 18.0),
        (107.0, 28.0),
        # Untouched solid middle span x=15..105!
        (13.0, 28.0),
        (13.0, 18.0),
        (16.0, 18.0),
        (16.0, 12.0),
        (4.0, 12.0),
        (4.0, 18.0),
        (7.0, 18.0),
        (7.0, 28.0),
        (0.0, 28.0),
    ]
    tslot_mesh = _extrude_xz_profile_along_y(xz_poly, 30.0)
    orig_vol = abs(tslot_mesh.signed_volume_mm3())

    if _is_ocp_available():
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCP.BRepGProp import BRepGProp
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.GProp import GProp_GProps
        from OCP.gp import gp_Pnt
        from cad_skill_core.modeling3d.step_brep import read_step

        blk = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 120.0, 30.0, 28.0).Shape()
        for cx in (10.0, 110.0):
            neck = BRepPrimAPI_MakeBox(gp_Pnt(cx - 3.0, -1.0, 18.0), 6.0, 32.0, 12.0).Shape()
            cav = BRepPrimAPI_MakeBox(gp_Pnt(cx - 6.0, -1.0, 12.0), 12.0, 32.0, 6.0).Shape()
            blk = BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(blk, neck).Shape(), cav).Shape()
        step_in = _write_ocp_step(blk, tmp_path / "two_tslots_ocp.step")

        gp_orig = GProp_GProps()
        BRepGProp.VolumeProperties_s(blk, gp_orig)
        vol0 = float(gp_orig.Mass())

        rep_ocp = analyze_brep_dfm(step_in, tool_axis=(0.0, 0.0, 1.0))
        uc_patches = [
            p for p in rep_ocp["remediation_patches"] if p.get("expected_resolved_rule") == "CNC_UNDERCUT_3AXIS"
        ]
        assert len(uc_patches) == 2
        # Verify each patch is localized (`dx < 25 mm`), not a 112 mm union AABB
        for up in uc_patches:
            bb = up["geometry_hint"]["undercut_bbox_mm"]
            assert (bb[3] - bb[0]) < 25.0

        healed_step = tmp_path / "two_tslots_healed.step"
        heal_res = apply_dfm_remediation_patches(step_in, uc_patches, output_path=healed_step, mode="3d_brep")
        assert heal_res["status"] == "passed"
        gp_new = GProp_GProps()
        BRepGProp.VolumeProperties_s(read_step(healed_step), gp_new)
        vol1 = float(gp_new.Mass())
        assert abs(vol1 - vol0) / vol0 < 0.06

    monkeypatch.setitem(sys.modules, "OCP", None)
    rep_fb = analyze_brep_dfm(tslot_mesh, tool_axis=(0.0, 0.0, 1.0))
    uc_fb = [
        p for p in rep_fb["remediation_patches"] if p.get("expected_resolved_rule") == "CNC_UNDERCUT_3AXIS"
    ]
    assert len(uc_fb) == 2
    for up in uc_fb:
        bb = up["geometry_hint"]["undercut_bbox_mm"]
        assert (bb[3] - bb[0]) < 25.0
    assert uc_fb[0]["geometry_hint"]["undercut_bbox_mm"][3] < 25.0
    assert uc_fb[1]["geometry_hint"]["undercut_bbox_mm"][0] > 95.0
    assert orig_vol > 80_000.0


def test_wave10a_mmc_lmc_6dof_strict_validation_dag_order_lever_clash_and_lmc_bonus() -> None:
    """6-DOF mate certifier enforces finite >=0 tolerances, Kahn DAG invariance, direct lever clash & LMC bonus."""
    base = _make_rect_solid(0.0, 160.0, 0.0, 20.0, 10.0, z0=0.0)
    arm = _make_rect_solid(0.0, 150.0, 0.0, 20.0, 10.0, z0=10.5)
    m_arm = MateConstraintSpec(mate_id="m_arm", kind="face_contact", parent="base.top", child="arm")

    # 1. Direct-mated 2-part cantilever lever crash (`0.5 mm` gap, `150 mm * sin(2 deg) = 5.23 mm` crash)
    cert_lever = certify_assembly_mates_with_tolerances(
        [m_arm],
        {"base": base, "arm": arm},
        [{"mate_id": "m_arm", "tx_tol_mm": 0.0145, "ry_tol_deg": 2.0}],
        schema_version="v2",
        perturb_6dof=True,
    )
    assert cert_lever["certified"] is False
    assert cert_lever["status"] == "interference_risk"
    assert float(cert_lever["worst_case_min_clearance_mm"]) < -4.0
    assert cert_lever["worst_case_corner_witness"]["governing_pair_or_mate"] == "arm<->base"
    assert cert_lever["sensitivity_ranking"][0]["parameter"] == "m_arm.ry"
    assert float(cert_lever["sensitivity_ranking"][0]["contribution_pct"]) > 99.0

    # 2. Strict finite & non-negative validation with zero RuntimeWarnings
    with warnings.catch_warnings(record=True) as caught_warns:
        warnings.simplefilter("always")
        for bad_link in (
            {"mate_id": "m_arm", "tx_tol_mm": float("nan")},
            {"mate_id": "m_arm", "tx_tol_mm": float("inf")},
            {"mate_id": "m_arm", "tx_tol_mm": -5.0},
            {"mate_id": "m_arm", "ry_tol_deg": -0.5},
            {"mate_id": "m_arm", "nominal_mm": -10.0},
            {"mate_id": "m_arm", "actual_mm": float("nan")},
        ):
            with pytest.raises(ValueError):
                certify_assembly_mates_with_tolerances(
                    [m_arm], {"base": base, "arm": arm}, [bad_link], schema_version="v2", perturb_6dof=True
                )
        with pytest.raises(ValueError):
            certify_assembly_mates_with_tolerances(
                [m_arm],
                {"base": base, "arm": arm},
                [{"mate_id": "m_arm", "tx_tol_mm": 0.1}],
                required_min_clearance_mm=float("nan"),
                schema_version="v2",
            )
    runtime_warns = [w for w in caught_warns if issubclass(w.category, RuntimeWarning)]
    assert runtime_warns == []

    # 3. Cyclic mate graph rejection + Kahn topological order invariance (`[A->B, B->C]` == `[B->C, A->B]`)
    pa = _make_rect_solid(0.0, 20.0, 0.0, 20.0, 10.0, z0=0.0)
    pb = _make_rect_solid(0.0, 20.0, 0.0, 20.0, 10.0, z0=10.0)
    pc = _make_rect_solid(0.0, 20.0, 0.0, 20.0, 10.0, z0=20.0)
    pw = _make_rect_solid(21.5, 30.0, 0.0, 20.0, 35.0, z0=0.0)
    m_ab = MateConstraintSpec(mate_id="m_ab", kind="face_contact", parent="A.top", child="B.bottom")
    m_bc = MateConstraintSpec(mate_id="m_bc", kind="face_contact", parent="B.top", child="C.bottom")
    tlinks_chain = [
        {"mate_id": "m_ab", "tx_tol_mm": 4.0},
        {"mate_id": "m_bc", "tx_tol_mm": 0.1},
    ]
    parts_4 = {"A": pa, "B": pb, "C": pc, "wall": pw}
    cert_fwd = certify_assembly_mates_with_tolerances(
        [m_ab, m_bc], parts_4, tlinks_chain, schema_version="v2", perturb_6dof=True
    )
    cert_rev = certify_assembly_mates_with_tolerances(
        [m_bc, m_ab], parts_4, tlinks_chain, schema_version="v2", perturb_6dof=True
    )
    assert cert_fwd["certified"] is False
    assert cert_rev["certified"] is False
    assert cert_fwd["worst_case_min_clearance_mm"] == cert_rev["worst_case_min_clearance_mm"]
    assert cert_fwd["worst_case_corner_witness"]["part_transforms_4x4"] == (
        cert_rev["worst_case_corner_witness"]["part_transforms_4x4"]
    )

    m_ba = MateConstraintSpec(mate_id="m_ba", kind="face_contact", parent="B.top", child="A.bottom")
    with pytest.raises(ValueError, match="cyclic"):
        certify_assembly_mates_with_tolerances([m_ab, m_ba], {"A": pa, "B": pb})

    # 4. LMC bonus (`bonus_lmc = abs(actual - lmc)` / ISO fit LMC bonus) distinct from RFS & MMC
    c_rfs = certify_assembly_mates_with_tolerances(
        [m_ab],
        {"A": pa, "B": pb},
        [{"mate_id": "m_ab", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "position_tol_mm": 0.05, "material_condition": "RFS"}],
        schema_version="v2",
    )
    c_lmc = certify_assembly_mates_with_tolerances(
        [m_ab],
        {"A": pa, "B": pb},
        [{"mate_id": "m_ab", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "position_tol_mm": 0.05, "material_condition": "LMC"}],
        schema_version="v2",
    )
    c_lmc_act = certify_assembly_mates_with_tolerances(
        [m_ab],
        {"A": pa, "B": pb},
        [
            {
                "mate_id": "m_ab",
                "nominal_mm": 10.0,
                "hole_zone": "H7",
                "shaft_zone": "g6",
                "position_tol_mm": 0.05,
                "material_condition": "LMC",
                "hole_actual_mm": 10.005,
                "shaft_actual_mm": 9.991,
            }
        ],
        schema_version="v2",
    )
    vc_rfs = c_rfs["mate_certificates"][0]["virtual_condition_clearance_mm"]
    vc_lmc = c_lmc["mate_certificates"][0]["virtual_condition_clearance_mm"]
    vc_lmc_act = c_lmc_act["mate_certificates"][0]["virtual_condition_clearance_mm"]
    assert vc_lmc < vc_rfs
    assert c_lmc["mate_certificates"][0]["lmc_bonus_at_mmc_mm"] > 0.0
    assert vc_lmc < vc_lmc_act < vc_rfs


def test_wave10a_xcaf_quote_aware_semicolon_cycle_dag_bomb_x4_and_unnamed_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """STEP XCAF preserves `;` & `/*...*/` inside strings, rejects cycles & 2^20 DAG bombs in <100ms, guards \\X4\\."""
    # 1. Out-of-range & UTF-16 surrogate \X4\ codepoints decode safely to \uFFFD
    assert decode_step_string("\\X4\\FFFFFFFF\\X0\\") == "\uFFFD"
    assert decode_step_string("\\X4\\0000D800\\X0\\") == "\uFFFD"
    assert decode_step_string("\\X4\\0001F680\\X0\\") == "\U0001F680"

    # 2. Semicolons and comment-like tokens inside single-quoted part names
    semi_step = tmp_path / "semicolon_part.step"
    semi_step.write_text(
        """ISO-10303-21;
HEADER;FILE_DESCRIPTION(('test;hdr'),'2;1');FILE_NAME('s.step','',(''),(''),'','','');FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));ENDSEC;
DATA;
/* outer comment with ; and #999 = FAKE(); */
#1=APPLICATION_CONTEXT('automotive_design');
#2=PRODUCT_CONTEXT('',#1,'mechanical');
#3=PRODUCT_DEFINITION_CONTEXT('part definition',#1,'design');
#10=PRODUCT('G1','Gear;Z=24/*keep*/','',(#2));
#11=PRODUCT_DEFINITION_FORMATION('','',#10);
#12=PRODUCT_DEFINITION('design','',#11,#3);
#20=PRODUCT('ASM','Root;Asm','',(#2));
#21=PRODUCT_DEFINITION_FORMATION('','',#20);
#22=PRODUCT_DEFINITION('design','',#21,#3);
#30=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U1','Inst;1','',#22,#12,$);
ENDSEC;END-ISO-10303-21;
""",
        encoding="utf-8",
    )

    # 3. Cyclic NAUO (`A -> B -> A`)
    cyc_step = tmp_path / "cyclic_nauo.step"
    cyc_step.write_text(
        """ISO-10303-21;
HEADER;FILE_DESCRIPTION(('cyc'),'2;1');FILE_NAME('c.step','',(''),(''),'','','');FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));ENDSEC;
DATA;
#1=APPLICATION_CONTEXT('automotive_design');
#2=PRODUCT_CONTEXT('',#1,'mechanical');
#3=PRODUCT_DEFINITION_CONTEXT('part definition',#1,'design');
#10=PRODUCT('PA','PA','',(#2));
#11=PRODUCT_DEFINITION_FORMATION('','',#10);
#12=PRODUCT_DEFINITION('d','',#11,#3);
#20=PRODUCT('PB','PB','',(#2));
#21=PRODUCT_DEFINITION_FORMATION('','',#20);
#22=PRODUCT_DEFINITION('d','',#21,#3);
#30=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U1','U1','',#12,#22,$);
#31=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U2','U2','',#22,#12,$);
ENDSEC;END-ISO-10303-21;
""",
        encoding="utf-8",
    )

    # 4. 20-level acyclic binary DAG bomb (`2^20 = 1,048,576 > MAX_XCAF_EXPANDED_INSTANCES`)
    assert MAX_XCAF_EXPANDED_INSTANCES == 20_000
    dag_lines = [
        "ISO-10303-21;",
        "HEADER;FILE_DESCRIPTION(('dag'),'2;1');FILE_NAME('d.step','',(''),(''),'','','');FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));ENDSEC;",
        "DATA;",
        "#1=APPLICATION_CONTEXT('automotive_design');",
        "#2=PRODUCT_CONTEXT('',#1,'mechanical');",
        "#3=PRODUCT_DEFINITION_CONTEXT('part definition',#1,'design');",
    ]
    eid = 10
    pdefs: list[int] = []
    for lv in range(21):
        p_id, f_id, d_id = eid, eid + 1, eid + 2
        eid += 3
        dag_lines.append(f"#{p_id}=PRODUCT('L{lv}','Level_{lv}','',(#2));")
        dag_lines.append(f"#{f_id}=PRODUCT_DEFINITION_FORMATION('','',#{p_id});")
        dag_lines.append(f"#{d_id}=PRODUCT_DEFINITION('d','',#{f_id},#3);")
        pdefs.append(d_id)
    for lv in range(20):
        for k in range(2):
            dag_lines.append(
                f"#{eid}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U{lv}_{k}','U{lv}_{k}','',#{pdefs[lv]},#{pdefs[lv + 1]},$);"
            )
            eid += 1
    dag_lines.append("ENDSEC;END-ISO-10303-21;")
    dag_step = tmp_path / "dag_bomb_20.step"
    dag_step.write_text("\n".join(dag_lines), encoding="utf-8")

    # Test under current environment (OCP if installed) AND headless (`OCP = None`)
    unnamed_step: Path | None = None
    ocp_unnamed_tot: int | None = None
    if _is_ocp_available():
        from OCP.BRep import BRep_Builder
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.TopoDS import TopoDS_Compound
        from OCP.gp import gp_Pnt

        with pytest.raises(ValueError, match="cyclic STEP assembly reference detected"):
            read_step_xcaf_assembly(cyc_step)
        import os as _os
        _ci_mult = 2.5 if _os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
        t0 = time.perf_counter()
        with pytest.raises(ValueError, match="maximum expanded instance limit"):
            read_step_xcaf_assembly(dag_step)
        assert (time.perf_counter() - t0) * 1000.0 < 100.0 * _ci_mult

        comp = TopoDS_Compound()
        bb = BRep_Builder()
        bb.MakeCompound(comp)
        bb.Add(comp, BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 10.0, 10.0, 10.0).Shape())
        bb.Add(comp, BRepPrimAPI_MakeBox(gp_Pnt(30.0, 0.0, 0.0), 10.0, 10.0, 10.0).Shape())
        unnamed_step = _write_ocp_step(comp, tmp_path / "two_unnamed_solids.step")
        ocp_unnamed_tot = int(read_step_xcaf_assembly(unnamed_step)["total_leaf_instances"])
        assert ocp_unnamed_tot == 2

    monkeypatch.setitem(sys.modules, "OCP", None)
    r_semi = read_step_xcaf_assembly(semi_step)
    assert [b["part_name"] for b in r_semi["bom_rows"]] == ["Gear;Z=24/*keep*/"]
    assert r_semi["root_name"] == "Root;Asm"

    with pytest.raises(ValueError, match="cyclic STEP assembly reference detected"):
        read_step_xcaf_assembly(cyc_step)

    import os as _os
    _ci_mult = 2.5 if _os.environ.get("GITHUB_ACTIONS") == "true" else 1.0
    t1 = time.perf_counter()
    with pytest.raises(ValueError, match="maximum expanded instance limit"):
        read_step_xcaf_assembly(dag_step)
    assert (time.perf_counter() - t1) * 1000.0 < 100.0 * _ci_mult

    if unnamed_step is not None:
        py_unnamed_tot = int(read_step_xcaf_assembly(unnamed_step)["total_leaf_instances"])
        assert py_unnamed_tot == ocp_unnamed_tot == 2


def test_wave10a_hlr_ubracket_multi_island_hatches_partial_fillet_and_left_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """U-bracket section emits 2 hatches (`200 mm2`), 90-deg fillet avoids 360-deg cylinder, and `left` view works."""
    # Build U-bracket mesh: base [-20..20]x[0..10]x[0..10] + two arms [-20..-10] and [10..20] up to Z=30
    u_xz = [
        (-20.0, 0.0),
        (20.0, 0.0),
        (20.0, 30.0),
        (10.0, 30.0),
        (10.0, 10.0),
        (-10.0, 10.0),
        (-10.0, 30.0),
        (-20.0, 30.0),
    ]
    u_mesh = _extrude_xz_profile_along_y(u_xz, 10.0)
    u_step = export_step(u_mesh, tmp_path / "u_bracket_faceted.step", part_name="u_bracket")

    fillet_step: Path | None = None
    if _is_ocp_available():
        from OCP.BRepAdaptor import BRepAdaptor_Curve
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.TopAbs import TopAbs_EDGE
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopoDS import TopoDS
        from OCP.gp import gp_Pnt

        u_full = BRepPrimAPI_MakeBox(gp_Pnt(-20.0, 0.0, 0.0), 40.0, 10.0, 30.0).Shape()
        u_slot = BRepPrimAPI_MakeBox(gp_Pnt(-10.0, -1.0, 10.0), 20.0, 12.0, 25.0).Shape()
        u_step = _write_ocp_step(BRepAlgoAPI_Cut(u_full, u_slot).Shape(), tmp_path / "u_bracket_ocp.step")

        res_ocp = project_step_analytic_views(
            u_step,
            views=("front", "top", "left"),
            section_plane={"origin": (0.0, 5.0, 20.0), "normal": (0.0, 0.0, 1.0), "target_view": "top"},
            output_dxf_path=tmp_path / "u_ocp.dxf",
        )
        assert res_ocp["engine"] == "ocp_hlr"
        assert "left" in res_ocp["views"]
        assert res_ocp["views"]["left"]["visible_count"] > 0
        assert res_ocp["views"]["left"]["bbox_mm"][0] > res_ocp["views"]["front"]["bbox_mm"][2]
        assert sum(float(h["area_mm2"]) for h in res_ocp["section_hatches"]) == pytest.approx(200.0, abs=0.5)

        fbox = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 40.0, 40.0, 15.0).Shape()
        mkf = BRepFilletAPI_MakeFillet(fbox)
        exp = TopExp_Explorer(fbox, TopAbs_EDGE)
        while exp.More():
            ed = TopoDS.Edge_s(exp.Current())
            ac = BRepAdaptor_Curve(ed)
            p0, p1 = ac.Value(ac.FirstParameter()), ac.Value(ac.LastParameter())
            if abs(p0.X() - 40.0) < 0.1 and abs(p0.Y() - 40.0) < 0.1 and abs(p1.Z() - p0.Z()) > 10.0:
                mkf.Add(8.0, ed)
                break
            exp.Next()
        mkf.Build()
        fillet_step = _write_ocp_step(mkf.Shape(), tmp_path / "fillet90.step")

    # Headless fallback (`OCP = None`)
    monkeypatch.setitem(sys.modules, "OCP", None)
    dxf_fb = tmp_path / "u_fb.dxf"
    res_fb = project_step_analytic_views(
        u_step,
        views=("front", "top", "left"),
        section_plane={"origin": (0.0, 5.0, 20.0), "normal": (0.0, 0.0, 1.0), "target_view": "top"},
        output_dxf_path=dxf_fb,
    )
    assert res_fb["engine"] == "mesh_fallback"
    assert "left" in res_fb["views"]
    assert res_fb["views"]["left"]["visible_count"] > 0
    assert res_fb["views"]["left"]["bbox_mm"][0] > res_fb["views"]["front"]["bbox_mm"][2]
    assert len(res_fb["section_hatches"]) == 2
    assert sum(float(h["area_mm2"]) for h in res_fb["section_hatches"]) == pytest.approx(200.0, abs=0.5)
    assert len(ezdxf.readfile(dxf_fb).audit().errors) == 0

    if fillet_step is not None:
        m_fillet = _extract_analytic_step_fallback_mesh(str(fillet_step))
        phantom = [
            v
            for v in m_fillet.vertices
            if v[0] < 31.9 and v[1] < 31.9 and abs((v[0] - 32.0) ** 2 + (v[1] - 32.0) ** 2 - 64.0) < 0.5
        ]
        assert phantom == []


def test_wave10a_enterprise_pack_ent_std_text_zero_height_encoded_dwg_no_and_assembly_bom(
    tmp_path: Path,
) -> None:
    """`ENT_STD_TEXT` has `height=0.0`, `encoded_drawing_no` writes to titleblock, and compact/BOM drawings pass."""
    pack_dir = tmp_path / "pack_dir_mode"
    pack_dir.mkdir()
    pack_info = create_enterprise_pack(
        pack_dir,
        pack_id="W10A-INST",
        company_name="Wave10机械设计研究院",
        org_code="W10MI",
        drawing_no_template="{org_code}-{project_code}-{discipline}-{seq:04d}",
    )
    pack_manifest_json = Path(pack_info["pack_path"])
    assert pack_manifest_json.is_file()

    # 1. Part drawing via `run_task(spec_json, out_dir, options=...)` + compact 120x30 titleblock
    flange_copy = copy_example("simple-flange", tmp_path)
    spec_json = flange_copy / "input" / "drawing-spec.json"
    if not spec_json.is_file():
        spec_json = next(flange_copy.rglob("*.json"))

    res_std = run_task(
        spec_json,
        tmp_path / "out_std",
        options=PipelineOptions(enterprise_pack_path=pack_manifest_json, strict_by_construction=True),
    )
    assert res_std.passed is True
    ecr = res_std.enterprise_compliance_report
    assert ecr is not None
    assert ecr["constructed_compliant"] is True
    assert ecr["post_hoc_repairs"] == 0
    assert str(ecr["encoded_drawing_no"]).startswith("W10MI-")

    doc_std = ezdxf.readfile(res_std.dxf_path)
    assert abs(float(doc_std.styles.get("ENT_STD_TEXT").dxf.height)) < 1e-9
    tb_ins = [e for e in doc_std.modelspace() if e.dxftype() == "INSERT" and e.dxf.name == "W10MI_TITLEBLOCK"][0]
    att_map = {a.dxf.tag: a.dxf.text for a in tb_ins.attribs}
    assert att_map["DRAWING_NO"] == ecr["encoded_drawing_no"]
    assert audit_enterprise_pack(res_std.dxf_path, pack_manifest_json)["passed"] is True

    # Tampering ENT_STD_TEXT.height to 3.5 must be caught by audit_enterprise_pack
    tampered_dxf = tmp_path / "tampered_height.dxf"
    doc_std.styles.get("ENT_STD_TEXT").dxf.height = 3.5
    doc_std.saveas(tampered_dxf)
    tampered_audit = audit_enterprise_pack(tampered_dxf, pack_manifest_json)
    assert tampered_audit["passed"] is False
    assert any(it["code"] == "ENTERPRISE_TEXT_STYLE_FIXED_HEIGHT" for it in tampered_audit["issues"])

    # Re-applying enterprise pack resets ENT_STD_TEXT.height back to 0.0
    healed_pack_dxf = tmp_path / "reapplied_pack.dxf"
    apply_enterprise_pack_to_dxf(tampered_dxf, pack_manifest_json, healed_pack_dxf)
    assert abs(float(ezdxf.readfile(healed_pack_dxf).styles.get("ENT_STD_TEXT").dxf.height)) < 1e-9

    # 2. Compact 120x30 mm enterprise titleblock
    compact_cfg = json.loads(pack_manifest_json.read_text(encoding="utf-8"))
    compact_cfg["title_block"]["width_mm"] = 120.0
    compact_cfg["title_block"]["height_mm"] = 30.0
    compact_json = pack_dir / "compact_pack.json"
    compact_json.write_text(json.dumps(compact_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    res_cmp = run_task(
        spec_json,
        tmp_path / "out_cmp",
        options=PipelineOptions(enterprise_pack_path=compact_json, strict_by_construction=True),
    )
    assert res_cmp.passed is True
    assert res_cmp.enterprise_compliance_report["constructed_compliant"] is True
    assert res_cmp.enterprise_compliance_report["post_hoc_repairs"] == 0

    # 3. Assembly drawing with BOM (`flange-assembly`) zero-repair compliance
    asm_dir = copy_example("flange-assembly", tmp_path)
    res_asm = run_task(
        asm_dir,
        PipelineOptions(run_autocad=False, enterprise_pack_path=compact_json, strict_by_construction=True),
    )
    assert res_asm.passed is True
    assert res_asm.enterprise_compliance_report["constructed_compliant"] is True
    assert res_asm.enterprise_compliance_report["post_hoc_repairs"] == 0
    assert str(res_asm.enterprise_compliance_report["encoded_drawing_no"]).startswith("W10MI-")
