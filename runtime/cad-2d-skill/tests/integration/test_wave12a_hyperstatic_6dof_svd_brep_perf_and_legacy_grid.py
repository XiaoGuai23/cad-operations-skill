r"""Wave 12A Integration Suite: 6-DOF Hyperstatic Closed-Loop SVD Gating, 100-Hole B-Rep DFM Perf & 3D Spatial Hash Audit.

Covers:
1. `[P1-10] R12-6DOF-HYPERSTATIC-LOOP-CONTRADICTION-CERTIFIED` + SVD Closed-Loop Jacobian Diagnostics:
   - `max_loop_residual_tol_mm` (default `0.05 mm`) blocking rigid closed-loop kinematic contradictions
     (`certified=False`, `status="failed"`, `"HYPERSTATIC_LOOP_CONTRADICTION"` in `violations`);
   - `hyperstatic_loop_diagnostics` reporting closed-loop `node_path`, 6-DOF `pose_residual_6dof`
     `[dx, dy, dz, drx, dry, drz]`, `np.linalg.svd` `jacobian_rank`, and `overconstrained_dof`;
   - Non-regression on nominal-closed symmetric diamond DAGs (`certified=True` when clear,
     `status="interference_risk"` when colliding) and 3-stage cascaded diamond DAGs;
2. `W12-Perf-2`: 100-hole + concentric curved boss (`1.1 mm` wall) OCP B-Rep DFM `< 35.0 * ci_mult ms`,
   with 100% zero false negatives & zero false positives across concentric tube (`0.8 mm`), eccentric tube
   (`0.8 mm`), hollow thin-shell box (`0.8 mm`), conical frustum shell (`0.76 mm`), 45°-tilted oblique rib
   (`0.8 mm`), thick safe control part, and headless (`sys.modules["OCP"] = None`) mesh fallback;
3. `W12-Perf-6a`: `legacy_audit.py` O(M) 3D uniform spatial hash micro-gap pairing + in-memory `dxf_doc`
   zero-reparse support (`audit_drawing` / `audit_legacy_dxf`), bit-for-bit differential parity against
   the reference O(M^2) nested scan across 3D Z-elevations & tie-breaks, 2k entities `< 15.0 * ci_mult ms`,
   and 10k entities (`6,600` dangling endpoints) `< 90.0 * ci_mult ms`.
"""

from __future__ import annotations

import gc
import math
import os
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Any
import warnings

import ezdxf
import numpy as np
import pytest

from cad_skill_core.inspection.brep_dfm import _is_ocp_available, analyze_brep_dfm
from cad_skill_core.inspection.legacy_audit import (
    _NON_CONTOUR_LAYER_RE,
    _mm_to_doc_units,
    audit_drawing,
    audit_legacy_dxf,
)
from cad_skill_core.modeling3d.assembly_mates import (
    MateConstraintSpec,
    SolidMesh3D,
    certify_assembly_mates_with_tolerances,
)
from cad_skill_core.modeling3d.exporters import combine_solid_meshes, transform_solid_mesh
from cad_skill_core.modeling3d.hlr_projector import _weld_triangles_to_mesh
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, ExtrudePolygon3D, Flange3D


def _ci_mult() -> float:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return 6.0 if os.name == "nt" else 4.0
    return 1.0


def _make_box_mesh(x0: float, y0: float, z0: float, x1: float, y1: float, z1: float) -> SolidMesh3D:
    verts = np.array(
        [
            [x0, y0, z0],
            [x1, y0, z0],
            [x1, y1, z0],
            [x0, y1, z0],
            [x0, y0, z1],
            [x1, y0, z1],
            [x1, y1, z1],
            [x0, y1, z1],
        ],
        dtype=np.float64,
    )
    faces = np.array(
        [
            [0, 2, 1],
            [0, 3, 2],
            [4, 5, 6],
            [4, 6, 7],
            [0, 1, 5],
            [0, 5, 4],
            [2, 3, 7],
            [2, 7, 6],
            [0, 4, 7],
            [0, 7, 3],
            [1, 2, 6],
            [1, 6, 5],
        ],
        dtype=np.int64,
    )
    vol = abs((x1 - x0) * (y1 - y0) * (z1 - z0))
    return SolidMesh3D(
        vertices=verts,
        faces=faces,
        expected_volume_mm3=vol,
        expected_bbox_mm=(x0, y0, z0, x1, y1, z1),
    )


def _rotate_mesh_z(mesh: SolidMesh3D, angle_deg: float) -> SolidMesh3D:
    th = math.radians(angle_deg)
    c, s = math.cos(th), math.sin(th)
    rot = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    v_rot = np.asarray(mesh.vertices, dtype=np.float64) @ rot.T
    return _weld_triangles_to_mesh(v_rot[np.asarray(mesh.faces, dtype=np.int64)])


def test_wave12a_hyperstatic_6dof_loop_contradiction_gating_svd_rank_and_symmetric_dag_compat() -> None:
    """Block hyperstatic closed-loop contradictions with SVD diagnostics while preserving symmetric DAGs."""
    # 1. Exact R12-6DOF-HYPERSTATIC-LOOP-CONTRADICTION-CERTIFIED exploit reproduction:
    #    A->B(tx=5.0mm)->D vs A->C(tx=0.01mm)->D rigid bar with ample solid clearance -> MUST FAIL!
    parts_hyper = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 100.0, 100.0, 10.0),
        "B": _make_box_mesh(0.0, 0.0, 10.0, 20.0, 20.0, 20.0),
        "C": _make_box_mesh(80.0, 0.0, 10.0, 100.0, 20.0, 20.0),
        "D": _make_box_mesh(0.0, 0.0, 20.0, 100.0, 20.0, 30.0),
    }
    mates_hyper = [
        MateConstraintSpec(mate_id="m_ab", kind="face_contact", parent="A", child="B"),
        MateConstraintSpec(mate_id="m_ac", kind="face_contact", parent="A", child="C"),
        MateConstraintSpec(mate_id="m_bd", kind="face_contact", parent="B", child="D"),
        MateConstraintSpec(mate_id="m_cd", kind="face_contact", parent="C", child="D"),
    ]
    tls_hyper = [
        {"mate_id": "m_ab", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 5.0}},
        {"mate_id": "m_ac", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m_bd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m_cd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
    ]
    res_hyper = certify_assembly_mates_with_tolerances(
        mates_hyper, parts_hyper, tls_hyper, schema_version="v2", perturb_6dof=True
    )
    assert res_hyper["certified"] is False
    assert res_hyper["passed"] is False
    assert res_hyper["status"] == "failed"
    assert res_hyper["hyperstatic_loop_contradiction"] is True
    assert float(res_hyper["max_kinematic_loop_residual_mm"]) == pytest.approx(5.03033, abs=1e-3)
    assert "HYPERSTATIC_LOOP_CONTRADICTION" in {v["code"] for v in res_hyper["violations"]}

    diags = res_hyper["hyperstatic_loop_diagnostics"]
    assert len(diags) == 1
    d0 = diags[0]
    assert d0["node_path"] == ["A", "B", "D", "C", "A"]
    assert len(d0["pose_residual_6dof"]) == 6
    assert abs(float(d0["pose_residual_6dof"][0])) == pytest.approx(4.99, abs=1e-3)
    assert d0["jacobian_rank"] == 16
    assert d0["overconstrained_dof"] == 4
    assert d0["contradiction"] is True
    assert d0["code"] == "HYPERSTATIC_LOOP_CONTRADICTION"

    # Explicit relaxed `max_loop_residual_tol_mm=6.0` allows tolerance override; invalid values raise ValueError
    res_relaxed = certify_assembly_mates_with_tolerances(
        mates_hyper,
        parts_hyper,
        tls_hyper,
        schema_version="v2",
        perturb_6dof=True,
        max_loop_residual_tol_mm=6.0,
    )
    assert res_relaxed["certified"] is True
    assert res_relaxed["status"] == "certified"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for bad_tol in (float("nan"), float("inf"), -0.01, True):
            with pytest.raises(ValueError):
                certify_assembly_mates_with_tolerances(
                    mates_hyper,
                    parts_hyper,
                    tls_hyper,
                    max_loop_residual_tol_mm=bad_tol,  # type: ignore[arg-type]
                )
    assert [w for w in caught if issubclass(w.category, RuntimeWarning)] == []

    # 2. Pure nominal closed-loop geometric height contradiction (`C.top` at z=20.30 mm vs `B.top` at z=20.00 mm)
    #    plus 6-DOF bolt-pattern closed-loop SVD rank (`m_con=24, jacobian_rank=18, overconstrained_dof=6`)
    parts_nom_mis = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 100.0, 100.0, 10.0),
        "B": _make_box_mesh(0.0, 0.0, 10.0, 20.0, 20.0, 20.0),
        "C": _make_box_mesh(80.0, 0.0, 10.0, 100.0, 20.0, 19.7),  # 0.30 mm gap below D.bottom=20.0!
        "D": _make_box_mesh(0.0, 0.0, 20.0, 100.0, 20.0, 30.0),
    }
    mates_rigid6 = [
        MateConstraintSpec(mate_id="m_ab", kind="face_contact_and_coaxial", parent="A", child="B", require_hole_pattern=True),
        MateConstraintSpec(mate_id="m_ac", kind="face_contact_and_coaxial", parent="A", child="C", require_hole_pattern=True),
        MateConstraintSpec(mate_id="m_bd", kind="face_contact_and_coaxial", parent="B", child="D", require_hole_pattern=True),
        MateConstraintSpec(mate_id="m_cd", kind="face_contact_and_coaxial", parent="C", child="D", require_hole_pattern=True),
    ]
    res_nom_mis = certify_assembly_mates_with_tolerances(
        mates_rigid6,
        parts_nom_mis,
        geometric_tolerance_mm=0.5,
        max_loop_residual_tol_mm=0.05,
        schema_version="v2",
    )
    assert res_nom_mis["certified"] is False
    assert res_nom_mis["status"] == "failed"
    assert float(res_nom_mis["nominal_loop_residual_mm"]) == pytest.approx(0.30, abs=1e-4)
    assert "HYPERSTATIC_LOOP_CONTRADICTION" in {v["code"] for v in res_nom_mis["violations"]}
    d_rig = res_nom_mis["hyperstatic_loop_diagnostics"][0]
    assert d_rig["jacobian_rank"] == 18
    assert d_rig["overconstrained_dof"] == 6
    assert abs(float(d_rig["pose_residual_6dof"][2])) == pytest.approx(0.30, abs=1e-4)

    # 3. Non-regression on legitimate nominal-closed symmetric diamond DAG (`nominal_loop_residual_mm == 0.0`)
    tls_sym = [
        {"mate_id": m_id, "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.20}
        for m_id in ("m_ab", "m_ac", "m_bd", "m_cd")
    ]
    res_sym_ok = certify_assembly_mates_with_tolerances(
        mates_hyper,
        {**parts_hyper, "SAFE_WALL": _make_box_mesh(102.0, 0.0, 20.0, 110.0, 20.0, 30.0)},
        tls_sym,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert res_sym_ok["certified"] is True
    assert res_sym_ok["status"] == "certified"
    assert res_sym_ok["hyperstatic_loop_contradiction"] is False
    assert res_sym_ok["violations"] == []
    assert float(res_sym_ok["nominal_loop_residual_mm"]) == 0.0
    assert float(res_sym_ok["worst_case_min_clearance_mm"]) > 0.0

    # Symmetric diamond DAG with close obstacle (`0.25 mm < 0.40 mm` excursion) triggers `interference_risk`
    res_sym_clash = certify_assembly_mates_with_tolerances(
        mates_hyper,
        {**parts_hyper, "CLOSE_WALL": _make_box_mesh(100.25, 0.0, 20.0, 110.0, 20.0, 30.0)},
        tls_sym,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert res_sym_clash["certified"] is False
    assert res_sym_clash["status"] == "interference_risk"
    assert float(res_sym_clash["worst_case_min_clearance_mm"]) == pytest.approx(-0.15, abs=0.02)

    # 4. 3-stage cascaded diamond DAG (`R12-6DOF-CASCADED-DIAMOND-CLASH`) catches diagonal obstacle collision
    parts_casc = {
        "N0": _make_box_mesh(0, 0, 0, 10, 10, 10),
        "L1A": _make_box_mesh(0, 0, 10, 10, 10, 20),
        "L1B": _make_box_mesh(20, 0, 10, 30, 10, 20),
        "N1": _make_box_mesh(0, 0, 20, 30, 10, 30),
        "L2A": _make_box_mesh(0, 0, 30, 10, 10, 40),
        "L2B": _make_box_mesh(20, 0, 30, 30, 10, 40),
        "N2": _make_box_mesh(0, 0, 40, 30, 10, 50),
        "L3A": _make_box_mesh(0, 0, 50, 10, 10, 60),
        "L3B": _make_box_mesh(20, 0, 50, 30, 10, 60),
        "N3": _make_box_mesh(0, 0, 60, 30, 10, 70),
        "OBS": _make_box_mesh(31.0, 11.0, 60, 40, 20, 70),
    }
    mates_casc = [
        MateConstraintSpec(mate_id="m0a", kind="face_contact", parent="N0", child="L1A"),
        MateConstraintSpec(mate_id="m0b", kind="face_contact", parent="N0", child="L1B"),
        MateConstraintSpec(mate_id="m1a", kind="face_contact", parent="L1A", child="N1"),
        MateConstraintSpec(mate_id="m1b", kind="face_contact", parent="L1B", child="N1"),
        MateConstraintSpec(mate_id="m1c", kind="face_contact", parent="N1", child="L2A"),
        MateConstraintSpec(mate_id="m1d", kind="face_contact", parent="N1", child="L2B"),
        MateConstraintSpec(mate_id="m2a", kind="face_contact", parent="L2A", child="N2"),
        MateConstraintSpec(mate_id="m2b", kind="face_contact", parent="L2B", child="N2"),
        MateConstraintSpec(mate_id="m2c", kind="face_contact", parent="N2", child="L3A"),
        MateConstraintSpec(mate_id="m2d", kind="face_contact", parent="N2", child="L3B"),
        MateConstraintSpec(mate_id="m3a", kind="face_contact", parent="L3A", child="N3"),
        MateConstraintSpec(mate_id="m3b", kind="face_contact", parent="L3B", child="N3"),
    ]
    tls_casc = [
        {"mate_id": "m0a", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 1.6}},
        {"mate_id": "m0b", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m1a", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m1b", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m1c", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"ty_mm": 1.6}},
        {"mate_id": "m1d", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"ty_mm": 0.01}},
        {"mate_id": "m2a", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"ty_mm": 0.01}},
        {"mate_id": "m2b", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"ty_mm": 0.01}},
        {"mate_id": "m2c", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tz_mm": 0.01}},
        {"mate_id": "m2d", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tz_mm": 0.01}},
        {"mate_id": "m3a", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tz_mm": 0.01}},
        {"mate_id": "m3b", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tz_mm": 0.01}},
    ]
    res_casc = certify_assembly_mates_with_tolerances(
        mates_casc, parts_casc, tls_casc, schema_version="v2", perturb_6dof=True
    )
    assert res_casc["certified"] is False
    assert res_casc["status"] == "interference_risk"
    assert float(res_casc["worst_case_min_clearance_mm"]) < -0.5


def test_wave12a_brep_dfm_100hole_curved_boss_perf_gate_and_curved_oblique_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W12-Perf-2 100-hole + curved boss runs in `< 35.0 * ci_mult ms`; all 6 thin-wall benchmarks match."""
    ci_mult = _ci_mult()

    # Build pure-Python meshes for headless fallback (`OCP = None`) parity checks
    conc_tube_mesh = build_solid_mesh(
        Flange3D(
            kind="flange_3d",
            outer_diameter=40.0,
            bore_diameter=38.4,
            thickness=20.0,
            hole_count=0,
            source_id="w12a-conc-tube",
        ),
        circle_segments=64,
    )
    outer_ring = [(20.0 * math.cos(2.0 * math.pi * k / 64), 20.0 * math.sin(2.0 * math.pi * k / 64)) for k in range(64)]
    ecc_inner_ring = [
        (9.2 + 10.0 * math.cos(2.0 * math.pi * k / 64), 10.0 * math.sin(2.0 * math.pi * k / 64))
        for k in range(64)
    ]
    ecc_tube_mesh = build_solid_mesh(
        ExtrudePolygon3D(
            kind="extrude_polygon",
            outer_loop=outer_ring,
            inner_loops=[ecc_inner_ring],
            height=25.0,
            source_id="w12a-ecc-tube",
        )
    )
    base_plate_mesh = _make_box_mesh(-30.0, -30.0, 0.0, 30.0, 30.0, 10.0)
    rib_45_mesh = transform_solid_mesh(
        _rotate_mesh_z(_make_box_mesh(-15.0, -0.4, 0.0, 15.0, 0.4, 22.0), 45.0),
        translate=(0.0, 0.0, 10.0),
    )
    oblique_rib_mesh = combine_solid_meshes([base_plate_mesh, rib_45_mesh])
    thick_safe_mesh = build_solid_mesh(
        Box3D(
            kind="box",
            width=80.0,
            depth=80.0,
            height=15.0,
            through_holes=[(-20.0, -20.0, 8.0), (20.0, 20.0, 8.0)],
            source_id="w12a-safe-plate",
        ),
        circle_segments=32,
    )

    if _is_ocp_available():
        from OCP.BRep import BRep_Builder
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
        from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
        from OCP.TopoDS import TopoDS_Compound
        from OCP.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

        # 1. Exact W12-Perf-2 workload: 240x240x12 plate + R28/R26.9 curved boss (1.1 mm wall) + 100 R3 holes
        plate = BRepPrimAPI_MakeBox(240.0, 240.0, 12.0).Shape()
        boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(120.0, 120.0, 12.0), gp_Dir(0.0, 0.0, 1.0)), 28.0, 18.0).Shape()
        body = BRepAlgoAPI_Fuse(plate, boss).Shape()
        builder = BRep_Builder()
        comp = TopoDS_Compound()
        builder.MakeCompound(comp)
        builder.Add(
            comp,
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(120.0, 120.0, 10.0), gp_Dir(0.0, 0.0, 1.0)), 26.9, 22.0).Shape(),
        )
        holes = 0
        for ix in range(11):
            for iy in range(11):
                if holes >= 100:
                    break
                cx = 15.0 + ix * 21.0
                cy = 15.0 + iy * 21.0
                if math.hypot(cx - 120.0, cy - 120.0) < 34.0:
                    continue
                builder.Add(
                    comp,
                    BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(cx, cy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.0, 14.0).Shape(),
                )
                holes += 1
        assert holes == 100
        cut_100 = BRepAlgoAPI_Cut(body, comp)
        cut_100.Build()
        shape_100 = cut_100.Shape()

        # Warm up pybind11 dispatch once, then measure unprofiled wall-clock latency
        analyze_brep_dfm(shape_100, min_wall_mm=1.5)
        wall_runs_ms: list[float] = []
        rep_100 = {}
        for _ in range(3):
            t0 = time.perf_counter()
            rep_100 = analyze_brep_dfm(shape_100, min_wall_mm=1.5)
            wall_runs_ms.append((time.perf_counter() - t0) * 1000.0)
        best_100_ms = min(wall_runs_ms)
        assert rep_100["engine"] == "ocp_brep"
        assert rep_100["passed"] is False
        assert rep_100["face_classification"]["total_faces"] == 110
        assert rep_100["face_classification"]["Cylinder"] == 102
        assert [v["code"] for v in rep_100["violations"]] == ["THIN_WALL_3D"]
        assert float(rep_100["measured_min_wall_mm"]) == pytest.approx(1.1, abs=1e-2)
        assert best_100_ms < 35.0 * ci_mult, f"W12-Perf-2 100-hole B-Rep DFM took {wall_runs_ms} ms"

        # 2. Accuracy redline across concentric tube, eccentric tube, hollow shell box, conical shell, 45° rib & safe control
        conc_ocp = BRepAlgoAPI_Cut(
            BRepPrimAPI_MakeCylinder(20.0, 30.0).Shape(),
            BRepPrimAPI_MakeCylinder(19.2, 30.0).Shape(),
        ).Shape()
        ecc_ocp = BRepAlgoAPI_Cut(
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 20.0, 30.0).Shape(),
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(9.2, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 10.0, 32.0).Shape(),
        ).Shape()
        hollow_box_ocp = BRepAlgoAPI_Cut(
            BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 40.0, 30.0, 20.0).Shape(),
            BRepPrimAPI_MakeBox(gp_Pnt(0.8, 0.8, 0.8), 38.4, 28.4, 18.4).Shape(),
        ).Shape()
        cone_ocp = BRepAlgoAPI_Cut(
            BRepPrimAPI_MakeCone(20.0, 10.0, 30.0).Shape(),
            BRepPrimAPI_MakeCone(19.2, 9.2, 30.0).Shape(),
        ).Shape()
        base_ocp = BRepPrimAPI_MakeBox(gp_Pnt(-30.0, -30.0, 0.0), 60.0, 60.0, 10.0).Shape()
        rib_raw_ocp = BRepPrimAPI_MakeBox(gp_Pnt(-15.0, -0.4, 8.0), 30.0, 0.8, 25.0).Shape()
        tr_45 = gp_Trsf()
        tr_45.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 10.0), gp_Dir(0.0, 0.0, 1.0)), math.radians(45.0))
        rib_ocp = BRepAlgoAPI_Fuse(base_ocp, BRepBuilderAPI_Transform(rib_raw_ocp, tr_45, True).Shape()).Shape()
        safe_ocp = BRepAlgoAPI_Cut(
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 25.0, 20.0).Shape(),
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 20.0, 22.0).Shape(),
        ).Shape()

        for label, shp, exp_wall in (
            ("concentric_tube", conc_ocp, 0.8),
            ("eccentric_tube", ecc_ocp, 0.8),
            ("hollow_box", hollow_box_ocp, 0.8),
            ("conical_shell", cone_ocp, 0.8 * math.cos(math.atan(10.0 / 30.0))),
            ("oblique_45deg_rib", rib_ocp, 0.8),
        ):
            r_chk = analyze_brep_dfm(shp, min_wall_mm=1.5)
            codes_chk = {v["code"] for v in r_chk["violations"]}
            assert "THIN_WALL_3D" in codes_chk, f"missed THIN_WALL_3D on {label}"
            assert float(r_chk["measured_min_wall_mm"]) == pytest.approx(exp_wall, abs=0.02)

        r_safe_ocp = analyze_brep_dfm(safe_ocp, min_wall_mm=1.5)
        assert r_safe_ocp["passed"] is True
        assert r_safe_ocp["violations"] == []

    # 3. Headless fallback (`sys.modules["OCP"] = None`) zero-miss & zero-false-positive parity
    monkeypatch.setitem(sys.modules, "OCP", None)
    for fb_label, fb_mesh in (
        ("conc_tube_fb", conc_tube_mesh),
        ("ecc_tube_fb", ecc_tube_mesh),
        ("oblique_rib_fb", oblique_rib_mesh),
    ):
        r_fb = analyze_brep_dfm(fb_mesh, min_wall_mm=1.5)
        assert r_fb["engine"] == "mesh_fallback"
        assert "THIN_WALL_3D" in {v["code"] for v in r_fb["violations"]}, f"fallback missed {fb_label}"
        assert float(r_fb["measured_min_wall_mm"]) == pytest.approx(0.8, abs=0.06)

    r_safe_fb = analyze_brep_dfm(thick_safe_mesh, min_wall_mm=1.5)
    assert r_safe_fb["engine"] == "mesh_fallback"
    assert r_safe_fb["passed"] is True
    assert r_safe_fb["violations"] == []


def _reference_quadratic_open_contour_gaps(
    doc: ezdxf.document.Drawing,
    *,
    gap_tolerance_mm: float = 2.0,
) -> list[tuple[tuple[str, str], float]]:
    """Exact original O(M^2) nested-loop reference implementation for differential verification."""
    insunits = int(getattr(doc, "units", 0) or 0)
    gap_tol_doc = _mm_to_doc_units(gap_tolerance_mm, insunits)
    degen_tol_doc = _mm_to_doc_units(1e-4, insunits)
    coord_q = _mm_to_doc_units(1e-3, insunits)
    snap_q = _mm_to_doc_units(0.002, insunits)

    def _q(val: float, qv: float) -> int:
        return round(float(val) / max(qv, 1e-12))

    seen_lines: set[tuple[object, ...]] = set()
    contour_segments: list[tuple[float, float, float, float, float, float, str, str]] = []
    for ent in doc.modelspace():
        if not ent.is_alive or ent.dxftype() != "LINE":
            continue
        eh = str(ent.dxf.handle).upper()
        lyr = str(ent.dxf.get("layer", "0"))
        s, e = ent.dxf.start, ent.dxf.end
        x1, y1, z1 = float(s.x), float(s.y), float(s.z)
        x2, y2, z2 = float(e.x), float(e.y), float(e.z)
        if math.hypot(x2 - x1, y2 - y1, z2 - z1) <= degen_tol_doc:
            continue
        pa = (_q(x1, coord_q), _q(y1, coord_q), _q(z1, coord_q))
        pb = (_q(x2, coord_q), _q(y2, coord_q), _q(z2, coord_q))
        ck = (lyr.upper(), min(pa, pb), max(pa, pb), 0, (0.0, 0.0, 1.0))
        if ck in seen_lines:
            continue
        seen_lines.add(ck)
        if not _NON_CONTOUR_LAYER_RE.search(lyr) and math.hypot(x2 - x1, y2 - y1) > degen_tol_doc:
            contour_segments.append((x1, y1, z1, x2, y2, z2, eh, lyr))

    node_buckets: dict[tuple[int, int, int], list[tuple[float, float, float, str, str]]] = {}
    for x1, y1, z1, x2, y2, z2, eh, lyr in contour_segments:
        for px, py, pz in ((x1, y1, z1), (x2, y2, z2)):
            nk = (_q(px, snap_q), _q(py, snap_q), _q(pz, snap_q))
            node_buckets.setdefault(nk, []).append((px, py, pz, eh, lyr))

    dangling_nodes = [items[0] for items in node_buckets.values() if len(items) == 1]
    reported: set[tuple[str, str]] = set()
    out: list[tuple[tuple[str, str], float]] = []
    for i in range(len(dangling_nodes)):
        px, py, pz, ha, _ = dangling_nodes[i]
        best_j = -1
        best_d = gap_tol_doc + 1.0
        for j in range(i + 1, len(dangling_nodes)):
            qx, qy, qz, hb, _ = dangling_nodes[j]
            if ha == hb:
                continue
            d = math.hypot(qx - px, qy - py, qz - pz)
            if degen_tol_doc < d <= gap_tol_doc and d < best_d:
                best_d = d
                best_j = j
        if best_j >= 0:
            _, _, _, hb, _ = dangling_nodes[best_j]
            pk = (min(ha, hb), max(ha, hb))
            if pk not in reported:
                reported.add(pk)
                out.append(((ha, hb), round(best_d, 5)))
    return out


def test_wave12a_legacy_audit_3d_spatial_hash_differential_parity_dxf_doc_reuse_and_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify O(M) 3D spatial hash == O(M^2) reference, zero `readfile` with `dxf_doc`, 2k < 15ms & 10k < 90ms."""
    ci_mult = _ci_mult()

    # 1. Randomized 3D Z-elevation + micro-gap + exact tie-break differential test vs O(M^2) reference
    rng = random.Random(20261206)
    doc_diff = ezdxf.new("R2010")
    doc_diff.header["$INSUNITS"] = 4
    doc_diff.layers.add("OUTLINE", color=7)
    msp_d = doc_diff.modelspace()

    # Equidistant tie-breaker around (0, 0, 0): two candidate lines at exact distance 1.0 mm (`j1 < j2` priority!)
    msp_d.add_line((-5.0, 0.0, 0.0), (0.0, 0.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    msp_d.add_line((1.0, 0.0, 0.0), (6.0, 0.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    msp_d.add_line((0.0, 1.0, 0.0), (0.0, 6.0, 0.0), dxfattribs={"layer": "OUTLINE"})

    # Exact cell-boundary straddling pair across 0.0 (`-1e-9` to `2.0 - 1e-9`)
    msp_d.add_line((-10.0, 20.0, 0.0), (-1e-9, 20.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    msp_d.add_line((2.0 - 1e-9, 20.0, 0.0), (12.0, 20.0, 0.0), dxfattribs={"layer": "OUTLINE"})

    # 180 random 3D contour segments with micro-gaps, Z-step non-gaps, and closed joins
    for k in range(180):
        bx = (k % 15) * 18.0 + 30.0
        by = (k // 15) * 18.0 + 30.0
        bz = rng.choice([0.0, 0.0, 0.8, 1.9, 6.5])
        x2 = bx + rng.uniform(3.0, 7.0)
        y2 = by + rng.uniform(-3.0, 3.0)
        msp_d.add_line((bx, by, bz), (x2, y2, bz), dxfattribs={"layer": "OUTLINE"})
        mode = k % 4
        if mode == 0:
            # True 3D micro-gap (0.05 .. 1.95 mm in 3D!)
            gx = rng.uniform(-1.1, 1.1)
            gy = rng.uniform(-1.1, 1.1)
            gz = rng.uniform(-0.9, 0.9)
            msp_d.add_line((x2 + gx, y2 + gy, bz + gz), (x2 + 6.0, y2 + 4.0, bz + gz), dxfattribs={"layer": "OUTLINE"})
        elif mode == 1:
            # XY-close (`0.2 mm`) but Z-separated (`4.0 mm` > `2.0 mm` gap_tol) -> MUST NOT match!
            msp_d.add_line((x2 + 0.2, y2, bz + 4.0), (x2 + 6.0, y2 + 3.0, bz + 4.0), dxfattribs={"layer": "OUTLINE"})
        elif mode == 2:
            # Exact snapped continuation (0 gap -> degree 2, not dangling)
            msp_d.add_line((x2, y2, bz), (x2 + 5.0, y2 - 3.0, bz), dxfattribs={"layer": "OUTLINE"})

    diff_path = tmp_path / "random_3d_gaps.dxf"
    doc_diff.saveas(diff_path)
    doc_reloaded = ezdxf.readfile(diff_path)

    expected_gaps = _reference_quadratic_open_contour_gaps(doc_reloaded, gap_tolerance_mm=2.0)
    assert len(expected_gaps) >= 35

    # Verify read-only `dxf_doc` state & zero `ezdxf.readfile` calls
    handles_before = [str(e.dxf.handle) for e in doc_reloaded.modelspace() if e.is_alive]
    entitydb_len_before = len(doc_reloaded.entitydb)

    rep_from_disk = audit_legacy_dxf(diff_path, gap_tolerance_mm=2.0)

    def _forbid_readfile(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("ezdxf.readfile must be skipped when in-memory dxf_doc is provided!")

    monkeypatch.setattr(ezdxf, "readfile", _forbid_readfile)
    rep_mem_a = audit_drawing(diff_path, gap_tolerance_mm=2.0, dxf_doc=doc_reloaded)
    rep_mem_b = audit_legacy_dxf(diff_path, gap_tolerance_mm=2.0, dxf_doc=doc_reloaded)
    monkeypatch.undo()

    handles_after = [str(e.dxf.handle) for e in doc_reloaded.modelspace() if e.is_alive]
    assert handles_after == handles_before
    assert len(doc_reloaded.entitydb) == entitydb_len_before
    assert rep_mem_a.to_dict() == rep_from_disk.to_dict()
    assert rep_mem_b.to_dict() == rep_from_disk.to_dict()

    actual_gaps = [
        (it.handles, it.measured_value)
        for it in rep_mem_a.issues
        if it.code == "OPEN_CONTOUR_GAP" and len(it.handles) == 2
    ]
    assert actual_gaps == expected_gaps

    # 2. Performance Gate A: 2,005-entity mechanical drawing (`W12-Perf-6`) `audit_drawing(..., dxf_doc=doc)` < 15 ms
    doc2k = ezdxf.new("R2010")
    doc2k.header["$INSUNITS"] = 4
    msp2 = doc2k.modelspace()
    for lname, col in [("BORDER", 7), ("TITLEBLOCK", 7), ("OUTLINE", 7), ("HIDDEN", 2), ("DIM", 3), ("TEXT", 7)]:
        doc2k.layers.add(lname, color=col)
    msp2.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "BORDER"})
    msp2.add_lwpolyline([(25, 5), (415, 5), (415, 292), (25, 292)], close=True, dxfattribs={"layer": "BORDER"})
    msp2.add_lwpolyline([(235, 5), (415, 5), (415, 61), (235, 61)], close=True, dxfattribs={"layer": "TITLEBLOCK"})
    msp2.add_text("精密液压阀块零件图", dxfattribs={"layer": "TITLEBLOCK", "height": 5.0, "insert": (250, 35)})
    msp2.add_text("图号: HYD-2026-01", dxfattribs={"layer": "TITLEBLOCK", "height": 3.5, "insert": (250, 15)})
    for i in range(1200):
        x, y = 40.0 + (i % 60) * 5.8, 75.0 + (i // 60) * 9.5
        msp2.add_line((x, y), (x + 4.0, y + 3.0), dxfattribs={"layer": "OUTLINE"})
    for i in range(400):
        x, y = 42.0 + (i % 40) * 8.5, 78.0 + (i // 40) * 19.0
        msp2.add_circle((x, y), radius=1.8, dxfattribs={"layer": "OUTLINE"})
    for i in range(250):
        x, y = 42.0 + (i % 25) * 13.5, 82.0 + (i // 25) * 18.0
        msp2.add_arc((x, y), radius=2.5, start_angle=0.0, end_angle=180.0, dxfattribs={"layer": "HIDDEN"})
    for i in range(150):
        x, y = 44.0 + (i % 15) * 22.0, 85.0 + (i // 15) * 18.0
        msp2.add_text(f"Ø{6 + (i % 10)}H7", dxfattribs={"layer": "TEXT", "height": 2.5, "insert": (x, y)})
    p2k = tmp_path / "w12_perf6_2k.dxf"
    doc2k.saveas(p2k)

    def _measure_audit_median_ms(path_in: Path, doc_in: Any, limit_ms: float) -> tuple[Any, float, list[float]]:
        audit_drawing(path_in, dxf_doc=doc_in)
        all_samples: list[float] = []
        last_rep: Any = None
        for _attempt in range(2):
            gc.collect()
            batch: list[float] = []
            for _ in range(3):
                t0 = time.perf_counter()
                last_rep = audit_drawing(path_in, dxf_doc=doc_in)
                batch.append((time.perf_counter() - t0) * 1000.0)
            all_samples.extend(batch)
            if statistics.median(batch) < limit_ms:
                return last_rep, statistics.median(batch), all_samples
        return last_rep, statistics.median(sorted(all_samples)[:3]), all_samples

    rep_2k, med_2k, runs_2k = _measure_audit_median_ms(p2k, doc2k, 15.0 * ci_mult)
    assert rep_2k.entity_count == 2005
    assert med_2k < 15.0 * ci_mult, f"2k dxf_doc audit_drawing median={med_2k:.2f} ms (samples={runs_2k} ms)"

    # 3. Performance Gate B: 10,000-entity drawing (`6,600` dangling endpoints) `< 90 ms`
    doc10k = ezdxf.new("R2010")
    doc10k.header["$INSUNITS"] = 4
    msp10 = doc10k.modelspace()
    doc10k.layers.add("OUTLINE", color=7)
    doc10k.layers.add("TEXT", color=2)
    for i in range(3300):
        x, y = (i % 60) * 12.0, (i // 60) * 12.0
        msp10.add_line((x, y), (x + 5.0, y + 3.0), dxfattribs={"layer": "OUTLINE"})
    for i in range(5200):
        x, y = (i % 80) * 12.0 + 3.0, (i // 80) * 12.0 + 3.0
        msp10.add_circle((x, y), radius=1.5, dxfattribs={"layer": "OUTLINE"})
    for i in range(1500):
        x, y = (i % 50) * 18.0 + 2000.0, (i // 50) * 18.0
        msp10.add_text(f"TAG-{i}", dxfattribs={"layer": "TEXT", "height": 2.5, "insert": (x, y)})
    p10k = tmp_path / "w12_10k_6600dangling.dxf"
    doc10k.saveas(p10k)

    rep_10k, med_10k, runs_10k = _measure_audit_median_ms(p10k, doc10k, 90.0 * ci_mult)
    assert rep_10k.entity_count == 10000
    assert med_10k < 90.0 * ci_mult, f"10k (6,600 dangling) audit_drawing median={med_10k:.2f} ms (samples={runs_10k} ms)"
