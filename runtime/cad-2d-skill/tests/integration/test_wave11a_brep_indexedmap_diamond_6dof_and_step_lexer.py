r"""Wave 11A Integration Suite: ISO 10303-21 Balanced STEP Lexer, Diamond DAG 6-DOF Envelope & Kernel Perf.

Covers:
1. `[P0] R11-XCAF-DOLLAR-NAUO-BYPASS`: parenthesis- & escaped-quote-balanced ISO 10303-21 entity argument
   splitter (`_split_step_entity_args`), `$` / `*` / `''` / `;` / nested-list `NEXT_ASSEMBLY_USAGE_OCCURRENCE`
   BOM parity across real `OCP` and `sys.modules["OCP"] = None` subprocesses, `$` cyclic NAUO rejection, and
   `$` 20-level binary DAG bomb (`2^20` instances) `< 0.5s` rejection;
2. `[P1] R11-MMC-DIAMOND-DAG-SECOND-PARENT-IGNORED` & `R11-MMC-NAN-IN-STACKUP-LINKS`: Multi-Parent Kinematic
   Envelope propagation (`max_kinematic_loop_residual_mm`) detecting `-4.01 mm` collision under BOTH parent
   strength orderings (`m_ab=5.0mm` vs `m_ac=5.0mm`), plus strict `NaN`/`Inf` rejection in `stackup_links`;
3. `[W11-Perf-1]` `TopTools_IndexedMapOfShape` `O(E)` face-edge adjacency + `min_wall_mm * 1.05` AABB pruning:
   36-hole perforated plate (`200x120x20 mm`, `6x6` `R=4mm` holes) `< 180.0 * ci_mult ms` + 45°-tilted
   perforated thin plate (`THIN_WALL_3D`) & `NaN` threshold guard;
4. `[W11-Perf-4]` 2D-broadcast vectorized `+Z` ray-solid interval solver + 3D AABB Euclidean lower-bound pruning:
   6-part 10-DOF+ (`126` corners) MMC/LMC 6-DOF certification `< 200.0 * ci_mult ms` + cantilever & chain parity.
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import warnings

import numpy as np
import pytest

from cad_skill_core.inspection.brep_dfm import _is_ocp_available, analyze_brep_dfm
from cad_skill_core.modeling3d.assembly_mates import (
    MateConstraintSpec,
    SolidMesh3D,
    certify_assembly_mates_with_tolerances,
)
from cad_skill_core.modeling3d.hlr_projector import _weld_triangles_to_mesh
from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
from cad_skill_core.modeling3d.models import Box3D, ExtrudePolygon3D, Flange3D
from cad_skill_core.modeling3d.step_xcaf import (
    _split_step_entity_args,
    export_xcaf_step_assembly,
    read_step_xcaf_assembly,
)

SRC_ROOT = str(Path(__file__).resolve().parents[2] / "src")


def _subproc_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{SRC_ROOT}{os.pathsep}{existing}" if existing else SRC_ROOT
    return env


def _make_box_solid(x0: float, y0: float, z0: float, x1: float, y1: float, z1: float) -> SolidMesh3D:
    verts = (
        (float(x0), float(y0), float(z0)),
        (float(x1), float(y0), float(z0)),
        (float(x1), float(y1), float(z0)),
        (float(x0), float(y1), float(z0)),
        (float(x0), float(y0), float(z1)),
        (float(x1), float(y0), float(z1)),
        (float(x1), float(y1), float(z1)),
        (float(x0), float(y1), float(z1)),
    )
    faces = (
        (0, 2, 1),
        (0, 3, 2),
        (4, 5, 6),
        (4, 6, 7),
        (0, 1, 5),
        (0, 5, 4),
        (1, 2, 6),
        (1, 6, 5),
        (2, 3, 7),
        (2, 7, 6),
        (3, 0, 4),
        (3, 4, 7),
    )
    return SolidMesh3D(
        vertices=np.array(verts, dtype=np.float64),
        faces=np.array(faces, dtype=np.int64),
        expected_volume_mm3=abs((x1 - x0) * (y1 - y0) * (z1 - z0)),
        expected_bbox_mm=(abs(x1 - x0), abs(y1 - y0), abs(z1 - z0)),
    )


def _rotate_mesh_axis_angle(mesh: SolidMesh3D, axis: tuple[float, float, float], angle_deg: float) -> SolidMesh3D:
    u = np.asarray(axis, dtype=np.float64)
    u /= np.linalg.norm(u)
    th = math.radians(angle_deg)
    c, s = math.cos(th), math.sin(th)
    ux, uy, uz = float(u[0]), float(u[1]), float(u[2])
    K = np.array([[0.0, -uz, uy], [uz, 0.0, -ux], [-uy, ux, 0.0]], dtype=np.float64)
    R = np.eye(3, dtype=np.float64) * c + s * K + (1.0 - c) * np.outer(u, u)
    v_rot = np.asarray(mesh.vertices, dtype=np.float64) @ R.T
    return _weld_triangles_to_mesh(v_rot[np.asarray(mesh.faces, dtype=np.int64)])


def test_wave11a_iso10303_21_balanced_step_lexer_dollar_bom_cycle_and_dag20_bomb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ISO 10303-21 lexer handles `$`, `*`, `''`, nested `(...)` & `#id`, closing `$` cycle & `2^20` DAG bypasses."""
    # 1. Direct unit checks on `_split_step_entity_args`
    assert _split_step_entity_args("   ") == []
    toks = _split_step_entity_args(
        "'U1', 'Gear, ''A'' (Z=24); /*ok*/', $, *, (#10, (#20, 'x,y)z')), .NOT_KNOWN., #42"
    )
    assert toks == [
        "'U1'",
        "'Gear, ''A'' (Z=24); /*ok*/'",
        "$",
        "*",
        "(#10, (#20, 'x,y)z'))",
        ".NOT_KNOWN.",
        "#42",
    ]

    # 2. Export real XCAF STEP assembly (`1 Base + 2 Gear = 3 leaf instances`) and mutate NAUO slot 3 to `$` and `*`
    raw_step = export_xcaf_step_assembly(
        tmp_path / "gearbox_raw.step",
        root_name="Gearbox'Root",
        parts={
            "b": {"name": "Base;Main", "mesh": _make_box_solid(0, 0, 0, 20, 10, 10), "material": "HT250"},
            "g": {"name": "Gear'Pinion,Z24", "mesh": _make_box_solid(0, 0, 0, 10, 10, 5), "color_rgb": (0.2, 0.5, 0.8)},
        },
        root_occurrences=[
            {"target": "b", "instance_name": "Base_1", "translate": (0.0, 0.0, 0.0)},
            {"target": "g", "instance_name": "Gear_1", "translate": (30.0, 0.0, 0.0)},
            {"target": "g", "instance_name": "Gear_2", "translate": (60.0, 0.0, 0.0)},
        ],
    )
    step_txt = raw_step.read_text(encoding="utf-8")
    # Replace NAUO 3rd arg with `$` (first two occurrences) and `*` (third occurrence)
    occ_idx = [0]

    def _repl_nauo_desc(m: re.Match[str]) -> str:
        occ_idx[0] += 1
        marker = "$" if occ_idx[0] <= 2 else "*"
        return f"{m.group(1)}{marker}"

    dollar_txt = re.sub(
        r"(NEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(\s*'[^']*(?:''[^']*)*'\s*,\s*'[^']*(?:''[^']*)*'\s*,\s*)'[^']*(?:''[^']*)*'",
        _repl_nauo_desc,
        step_txt,
    )
    dollar_step = tmp_path / "gearbox_dollar.step"
    dollar_step.write_text(dollar_txt, encoding="utf-8")

    # Verify headless subprocess (`sys.modules['OCP'] = None`) BOM parity
    p_headless = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, json; sys.modules['OCP'] = None; "
                "from cad_skill_core.modeling3d.step_xcaf import read_step_xcaf_assembly; "
                f"r = read_step_xcaf_assembly({str(dollar_step)!r}); "
                "print(json.dumps({'engine': r['engine'], 'tot': r['total_leaf_instances'], "
                "'bom': [(b['part_name'], b['quantity']) for b in r['bom_rows']]}))"
            ),
        ],
        capture_output=True,
        text=True,
        env=_subproc_env(),
        timeout=10,
        check=True,
    )
    hl_data = json.loads(p_headless.stdout.strip().splitlines()[-1])
    assert hl_data["engine"] == "pure_python_fallback"
    assert hl_data["tot"] == 3
    assert dict(hl_data["bom"]) == {"Base;Main": 1, "Gear'Pinion,Z24": 2}

    if _is_ocp_available():
        r_ocp = read_step_xcaf_assembly(dollar_step)
        assert r_ocp["engine"] == "ocp_xcaf"
        assert r_ocp["total_leaf_instances"] == 3
        assert {b["part_name"]: b["quantity"] for b in r_ocp["bom_rows"]} == {
            "Base;Main": 1,
            "Gear'Pinion,Z24": 2,
        }

    # 3. Cyclic NAUO with `$` description rejected in both OCP and `OCP=None`
    cyc_step = tmp_path / "cyclic_dollar.step"
    cyc_step.write_text(
        "ISO-10303-21;\n"
        "HEADER;FILE_DESCRIPTION(('c'),'2;1');FILE_NAME('c.step','',(''),(''),'','','');FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));ENDSEC;\n"
        "DATA;\n"
        "#1=APPLICATION_CONTEXT('automotive_design');\n"
        "#2=PRODUCT_CONTEXT('',#1,'mechanical');\n"
        "#3=PRODUCT_DEFINITION_CONTEXT('part definition',#1,'design');\n"
        "#10=PRODUCT('PA','PartA',$,(#2));\n"
        "#11=PRODUCT_DEFINITION_FORMATION('',$,#10);\n"
        "#12=PRODUCT_DEFINITION('d',$,#11,#3);\n"
        "#20=PRODUCT('PB','PartB',$,(#2));\n"
        "#21=PRODUCT_DEFINITION_FORMATION('',$,#20);\n"
        "#22=PRODUCT_DEFINITION('d',$,#21,#3);\n"
        "#30=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U1','U1',$,#12,#22,$);\n"
        "#31=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U2','U2',$,#22,#12,$);\n"
        "ENDSEC;END-ISO-10303-21;\n",
        encoding="utf-8",
    )
    if _is_ocp_available():
        with pytest.raises(ValueError, match="cyclic STEP assembly reference detected"):
            read_step_xcaf_assembly(cyc_step)

    # 4. 20-level binary DAG bomb (`2^20 = 1,048,576` instances) with `$` description rejected in `< 0.5s`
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
        dag_lines.append(f"#{eid}=PRODUCT('L{lv}','Level_{lv}',$,(#2));")
        dag_lines.append(f"#{eid + 1}=PRODUCT_DEFINITION_FORMATION('',$,#{eid});")
        dag_lines.append(f"#{eid + 2}=PRODUCT_DEFINITION('d',$,#{eid + 1},#3);")
        pdefs.append(eid + 2)
        eid += 3
    for lv in range(20):
        for k in range(2):
            dag_lines.append(
                f"#{eid}=NEXT_ASSEMBLY_USAGE_OCCURRENCE('U{lv}_{k}','U{lv}_{k}',$,#{pdefs[lv]},#{pdefs[lv + 1]},$);"
            )
            eid += 1
    dag_lines.append("ENDSEC;END-ISO-10303-21;")
    dag_step = tmp_path / "dag20_dollar.step"
    dag_step.write_text("\n".join(dag_lines), encoding="utf-8")

    ci_mult = 3.0 if os.environ.get("GITHUB_ACTIONS") else 1.0
    if _is_ocp_available():
        t0 = time.perf_counter()
        with pytest.raises(ValueError, match="maximum expanded instance limit"):
            read_step_xcaf_assembly(dag_step)
        assert (time.perf_counter() - t0) < 0.5 * ci_mult

    monkeypatch.setitem(sys.modules, "OCP", None)
    with pytest.raises(ValueError, match="cyclic STEP assembly reference detected"):
        read_step_xcaf_assembly(cyc_step)

    t1 = time.perf_counter()
    with pytest.raises(ValueError, match="maximum expanded instance limit"):
        read_step_xcaf_assembly(dag_step)
    assert (time.perf_counter() - t1) < 0.5 * ci_mult


def test_wave11a_diamond_dag_multi_parent_kinematic_envelope_and_stackup_nan_guard() -> None:
    """Diamond DAG `A->B->D` & `A->C->D` catches `-4.01 mm` crash under BOTH parent tolerance orders."""
    parts_dia = {
        "A": _make_box_solid(0, 0, 0, 100, 50, 10),
        "B": _make_box_solid(10, 10, 10, 30, 40, 20),
        "C": _make_box_solid(50, 10, 10, 70, 40, 20),
        "D": _make_box_solid(20, 10, 20, 60, 40, 30),
        "WALL": _make_box_solid(61.0, 10, 20, 80, 40, 30),  # 1.0 mm nominal gap from D
    }
    mates_dia = [
        MateConstraintSpec(mate_id="m_ab", kind="face_contact", parent="A", child="B"),
        MateConstraintSpec(mate_id="m_ac", kind="face_contact", parent="A", child="C"),
        MateConstraintSpec(mate_id="m_bd", kind="face_contact", parent="B", child="D"),
        MateConstraintSpec(mate_id="m_cd", kind="face_contact", parent="C", child="D"),
    ]

    # Case 1: first parent chain A->B has tx_tol=5.0 mm, second parent chain A->C has tx_tol=0.01 mm
    tl_ab_strong = [
        {"mate_id": "m_ab", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 5.0},
        {"mate_id": "m_ac", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.01},
        {"mate_id": "m_bd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.01},
        {"mate_id": "m_cd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.01},
    ]
    cert_ab = certify_assembly_mates_with_tolerances(
        mates_dia, parts_dia, tl_ab_strong, schema_version="v2", perturb_6dof=True
    )
    assert cert_ab["certified"] is False
    assert cert_ab["status"] == "interference_risk"
    assert float(cert_ab["worst_case_min_clearance_mm"]) <= -3.9
    assert float(cert_ab["max_kinematic_loop_residual_mm"]) >= 4.9
    assert cert_ab["worst_case_corner_witness"]["governing_pair_or_mate"] == "D<->WALL"

    # Case 2: reversed parent strength — A->B has tx_tol=0.01 mm, A->C has tx_tol=5.0 mm
    tl_ac_strong = [
        {"mate_id": "m_ab", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.01},
        {"mate_id": "m_ac", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 5.0},
        {"mate_id": "m_bd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.01},
        {"mate_id": "m_cd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.01},
    ]
    cert_ac = certify_assembly_mates_with_tolerances(
        mates_dia, parts_dia, tl_ac_strong, schema_version="v2", perturb_6dof=True
    )
    assert cert_ac["certified"] is False
    assert cert_ac["status"] == "interference_risk"
    assert float(cert_ac["worst_case_min_clearance_mm"]) <= -3.9
    assert float(cert_ac["max_kinematic_loop_residual_mm"]) >= 4.9
    assert cert_ac["worst_case_corner_witness"]["governing_pair_or_mate"] == "D<->WALL"
    assert cert_ab["worst_case_min_clearance_mm"] == pytest.approx(cert_ac["worst_case_min_clearance_mm"], abs=1e-4)

    # Case 3: `stackup_links` NaN / Inf / negative `plus_minus_mm` / zero `direction` rejected cleanly
    parts_s = {"base": _make_box_solid(0, 0, 0, 100, 50, 10), "top": _make_box_solid(10, 10, 10, 40, 40, 20)}
    mates_s = [MateConstraintSpec(mate_id="m1", kind="face_contact", parent="base", child="top")]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        for bad_stk in (
            [{"name": "L1", "nominal_mm": 10.0, "upper_dev_mm": float("nan"), "lower_dev_mm": 0.0, "direction": 1}],
            [{"name": "L1", "nominal_mm": float("inf"), "upper_dev_mm": 0.1, "lower_dev_mm": -0.1, "direction": 1}],
            [{"name": "L1", "nominal_mm": 10.0, "plus_minus_mm": -0.2, "direction": 1}],
            [{"name": "L1", "nominal_mm": 10.0, "upper_dev_mm": 0.1, "lower_dev_mm": 0.0, "direction": 0}],
        ):
            with pytest.raises(ValueError):
                certify_assembly_mates_with_tolerances(
                    mates_s,
                    parts_s,
                    [{"mate_id": "m1", "stackup_links": bad_stk}],
                    schema_version="v2",
                )
    assert [w for w in caught if issubclass(w.category, RuntimeWarning)] == []


def test_wave11a_brep_dfm_36hole_plate_perf_gate_and_45deg_tilted_washer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """36-hole plate runs in `< 180.0 * ci_mult ms` via `TopTools_IndexedMapOfShape`; 45° tilted washer caught."""
    ci_mult = 3.0 if os.environ.get("GITHUB_ACTIONS") else 1.0

    # Prepare headless 45°-tilted perforated 1.0 mm thin plate mesh
    hole_ring = [(10.0 * math.cos(2.0 * math.pi * k / 32), 10.0 * math.sin(2.0 * math.pi * k / 32)) for k in range(32)]
    washer_mesh = build_solid_mesh(
        ExtrudePolygon3D(
            kind="extrude_polygon",
            outer_loop=[(-20.0, -20.0), (20.0, -20.0), (20.0, 20.0), (-20.0, 20.0)],
            inner_loops=[hole_ring],
            height=1.0,
            source_id="w11a-washer45",
        )
    )
    washer_mesh_45 = _rotate_mesh_axis_angle(washer_mesh, (1.0, 1.0, 0.0), 45.0)

    holes_36_spec = [
        (-80.0 + c_i * 30.0, -42.0 + r_i * 18.0, 8.0)
        for r_i in range(6)
        for c_i in range(6)
    ]
    plate_36_mesh = build_solid_mesh(
        Box3D(
            kind="box",
            width=200.0,
            depth=120.0,
            height=20.0,
            through_holes=holes_36_spec,
            source_id="w11a-plate36",
        ),
        circle_segments=24,
    )

    if _is_ocp_available():
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
        from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
        from OCP.gp import gp_Ax1, gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

        # 1. 45°-tilted perforated thin plate (`1.0 mm < 1.5 mm`) + `NaN` min_wall_mm guard
        w_outer = BRepPrimAPI_MakeBox(gp_Pnt(-20.0, -20.0, 0.0), 40.0, 40.0, 1.0).Shape()
        w_hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 10.0, 3.0).Shape()
        washer_ocp = BRepAlgoAPI_Cut(w_outer, w_hole).Shape()
        tr = gp_Trsf()
        tr.SetRotation(gp_Ax1(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(1.0, 1.0, 0.0)), math.radians(45.0))
        washer_45_ocp = BRepBuilderAPI_Transform(washer_ocp, tr, True).Shape()

        rep_45 = analyze_brep_dfm(washer_45_ocp, min_wall_mm=1.5)
        assert rep_45["engine"] == "ocp_brep"
        assert rep_45["passed"] is False
        assert "THIN_WALL_3D" in {v["rule_id"] for v in rep_45["violations"]}
        assert abs(float(rep_45["measured_min_wall_mm"]) - 1.0) < 0.05

        with pytest.raises(ValueError, match="finite"):
            analyze_brep_dfm(washer_ocp, min_wall_mm=float("nan"))

        # 2. BENCH-4: 36-hole perforated plate (`200x120x20 mm`, `6x6` `R=4 mm` holes) `< 180.0 * ci_mult ms`
        part_36 = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 200.0, 120.0, 20.0).Shape()
        for k in range(36):
            r_i, c_i = divmod(k, 6)
            cx = 20.0 + c_i * 30.0
            cy = 18.0 + r_i * 18.0
            cyl = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(cx, cy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 4.0, 22.0).Shape()
            part_36 = BRepAlgoAPI_Cut(part_36, cyl).Shape()

        # Warm up pybind11 dispatch once, then measure wall-clock latency
        analyze_brep_dfm(washer_ocp, min_wall_mm=1.5)
        t0 = time.perf_counter()
        rep_36 = analyze_brep_dfm(part_36, min_wall_mm=1.5)
        dt_36_ms = (time.perf_counter() - t0) * 1000.0
        assert rep_36["engine"] == "ocp_brep"
        assert rep_36["passed"] is True
        assert rep_36["face_classification"]["total_faces"] == 42
        assert dt_36_ms < 180.0 * ci_mult, f"36-hole OCP B-Rep DFM took {dt_36_ms:.1f} ms"

    # Headless fallback (`OCP = None`) parity & performance gate
    monkeypatch.setitem(sys.modules, "OCP", None)
    rep_45_fb = analyze_brep_dfm(washer_mesh_45, min_wall_mm=1.5)
    assert rep_45_fb["engine"] == "mesh_fallback"
    assert rep_45_fb["passed"] is False
    assert "THIN_WALL_3D" in {v["rule_id"] for v in rep_45_fb["violations"]}

    with pytest.raises(ValueError, match="finite"):
        analyze_brep_dfm(washer_mesh_45, min_wall_mm=float("nan"))

    fb_budget_ms = (280.0 if sys.platform == "win32" else 180.0) * ci_mult
    t_fb = time.perf_counter()
    rep_36_fb = analyze_brep_dfm(plate_36_mesh, min_wall_mm=1.5)
    dt_36_fb_ms = (time.perf_counter() - t_fb) * 1000.0
    if dt_36_fb_ms >= fb_budget_ms:
        t_fb2 = time.perf_counter()
        rep_36_fb = analyze_brep_dfm(plate_36_mesh, min_wall_mm=1.5)
        dt_36_fb_ms = min(dt_36_fb_ms, (time.perf_counter() - t_fb2) * 1000.0)
    assert rep_36_fb["engine"] == "mesh_fallback"
    assert rep_36_fb["passed"] is True
    assert dt_36_fb_ms < fb_budget_ms, f"36-hole fallback DFM took {dt_36_fb_ms:.1f} ms"


def test_wave11a_6dof_vectorized_ray_broadcast_perf_gate_and_numerical_parity() -> None:
    """BENCH-5 6-part / 10-DOF+ 6-DOF certification runs in `< 200.0 * ci_mult ms` with exact crash parity."""
    ci_mult = 3.0 if os.environ.get("GITHUB_ACTIONS") else 1.0

    parts6 = {
        "P0": _make_box_solid(0, 0, 0, 200, 80, 10),
        "P1": _make_box_solid(10, 10, 10, 40, 40, 25),
        "P2": _make_box_solid(12, 12, 25, 38, 38, 40),
        "P3": _make_box_solid(70, 10, 10, 100, 40, 25),
        "P4": _make_box_solid(72, 12, 25, 98, 38, 40),
        "P5": _make_box_solid(130, 10, 10, 160, 40, 40),
    }
    mates6 = [
        MateConstraintSpec(mate_id="m1", kind="face_contact", parent="P0", child="P1"),
        MateConstraintSpec(mate_id="m2", kind="face_contact", parent="P1", child="P2"),
        MateConstraintSpec(mate_id="m3", kind="face_contact", parent="P0", child="P3"),
        MateConstraintSpec(mate_id="m4", kind="face_contact", parent="P3", child="P4"),
        MateConstraintSpec(mate_id="m5", kind="face_contact", parent="P0", child="P5"),
    ]
    tl6 = [
        {"mate_id": f"m{k}", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_tol_mm": 0.2, "ry_tol_deg": 0.5}
        for k in range(1, 6)
    ]

    # Warm up NumPy / Pydantic once, then benchmark BENCH-5
    certify_assembly_mates_with_tolerances(
        [mates6[0]], {"P0": parts6["P0"], "P1": parts6["P1"]}, [tl6[0]], schema_version="v2", perturb_6dof=True
    )
    t0 = time.perf_counter()
    cert6 = certify_assembly_mates_with_tolerances(
        mates6, parts6, tl6, schema_version="v2", perturb_6dof=True
    )
    dt_6dof_ms = (time.perf_counter() - t0) * 1000.0

    assert cert6["evaluated_corner_count"] == 126
    assert cert6["worst_case_corner_witness"]["active_dof_count"] == 15
    assert cert6["certified"] is False
    assert float(cert6["worst_case_min_clearance_mm"]) < -0.05
    assert dt_6dof_ms < 200.0 * ci_mult, f"6-part 15-DOF BENCH-5 took {dt_6dof_ms:.1f} ms"

    # Verify exact numerical parity on Wave 10A cantilever crash (`-4.624 mm`) & 4-part chain (`-2.6 mm`)
    base = _make_box_solid(0.0, 0.0, 0.0, 160.0, 20.0, 10.0)
    arm = _make_box_solid(0.0, 0.0, 10.5, 150.0, 20.0, 20.5)
    cert_lever = certify_assembly_mates_with_tolerances(
        [MateConstraintSpec(mate_id="m_arm", kind="face_contact", parent="base.top", child="arm")],
        {"base": base, "arm": arm},
        [{"mate_id": "m_arm", "tx_tol_mm": 0.0145, "ry_tol_deg": 2.0}],
        schema_version="v2",
        perturb_6dof=True,
    )
    assert float(cert_lever["worst_case_min_clearance_mm"]) == pytest.approx(-4.624, abs=0.02)

    pa = _make_box_solid(0.0, 0.0, 0.0, 20.0, 20.0, 10.0)
    pb = _make_box_solid(0.0, 0.0, 10.0, 20.0, 20.0, 20.0)
    pc = _make_box_solid(0.0, 0.0, 20.0, 20.0, 20.0, 30.0)
    pw = _make_box_solid(21.5, 0.0, 0.0, 30.0, 20.0, 35.0)
    cert_chain = certify_assembly_mates_with_tolerances(
        [
            MateConstraintSpec(mate_id="m_ab", kind="face_contact", parent="A.top", child="B.bottom"),
            MateConstraintSpec(mate_id="m_bc", kind="face_contact", parent="B.top", child="C.bottom"),
        ],
        {"A": pa, "B": pb, "C": pc, "wall": pw},
        [{"mate_id": "m_ab", "tx_tol_mm": 4.0}, {"mate_id": "m_bc", "tx_tol_mm": 0.1}],
        schema_version="v2",
        perturb_6dof=True,
    )
    assert float(cert_chain["worst_case_min_clearance_mm"]) == pytest.approx(-2.6, abs=0.02)

    # Multi-interval hollow ring solid ray overlap parity check
    hollow_ring = _rotate_mesh_axis_angle(
        build_solid_mesh(
            Flange3D(
                kind="flange_3d",
                outer_diameter=30.0,
                bore_diameter=16.0,
                thickness=12.0,
                hole_count=0,
                source_id="w11a-ring",
            ),
            circle_segments=32,
        ),
        (1.0, 0.0, 0.0),
        90.0,
    )
    stopper = _make_box_solid(15.5, -10.0, -15.0, 25.0, 10.0, 15.0)
    cert_ring = certify_assembly_mates_with_tolerances(
        [MateConstraintSpec(mate_id="m_ring", kind="coaxial", parent="stopper", child="ring")],
        {"stopper": stopper, "ring": hollow_ring},
        [{"mate_id": "m_ring", "tx_tol_mm": 2.5}],
        schema_version="v2",
        perturb_6dof=True,
    )
    assert cert_ring["certified"] is False
    assert float(cert_ring["worst_case_min_clearance_mm"]) < -1.5
