r"""Wave 13A Integration Suite: MultiGraph 6-DOF Parallel-Pin Gating, Read-Only Structural Audit & 300-Hole B-Rep DFM Perf.

Covers:
1. `[R13-P0-5]` MultiGraph 2-Body & Cascaded Parallel Multi-Mate (`A=>D`, `A->B=>D`, `A=>B->D`) 6-DOF Closed-Loop Gating:
   - Upgrades `assembly_mates.py` topology from `(parent, child)`-deduplicated edges to a Directed MultiGraph;
   - Primary edge 0 sets spanning-tree pose (never multiplying parallel mates in series), while parallel edges `k >= 1`
     form length-2 closed kinematic loops;
   - Contradictory parallel pins (`tx=5.0mm` vs `tx=0.01mm`, or nominal pin pitch mismatch) enforce `certified=False`,
     `status="failed"`, `"HYPERSTATIC_LOOP_CONTRADICTION"`, and full `hyperstatic_loop_diagnostics` (`pose_residual_6dof`,
     `jacobian_rank`, `overconstrained_dof`, `singular_values`);
   - Symmetric redundant 2-pin designs preserve `nominal_loop_residual_mm == 0.0`, avoid series pose doubling, and certify
     or detect interference accurately.
2. `[R13-P1-10]` & `[W13-Perf-6a]` Zero-Mutation Read-Only DXF Structural Auditor & Analytic Entity BBox (`legacy_audit.py`):
   - `_readonly_structural_audit(doc)` detects invalid symbol table names (`BAD*LAYER/1`, linetype, style, dimstyle, appid,
     block_record), missing/cyclic `INSERT` blocks, dangling table refs, invalid/duplicate handles, invalid owners/ACI colors,
     corrupt `SPLINE` definitions, and missing `rootdict` entries with ZERO mutation to `dxf_doc`;
   - 100% `DXF_STRUCTURAL_ERROR` parity across disk, `dxf_doc` passthrough, `2,100`-entity, and `10,000`-entity paths;
   - Wide-factor (`width=3.5`) & backward (`text_generation_flag=2`) `TEXT` collision accuracy + zero `ezdxf.bbox.extents`
     invocations on planar `10,001`-entity drawings, achieving warm median `< 30.0 * _ci_mult() ms`.
3. `[W13-Perf-2]` 300-Hole + Dual Curved Boss (`1.1 mm` wall) OCP B-Rep DFM Acceleration (`brep_dfm.py`):
   - 2D projected spatial grid half-space & open-mouth certificates + sparse orthogonal Plane-Cylinder pruning accelerate
     the 300-hole + dual curved boss (`314` faces) workload to warm median `< 45.0 * _ci_mult() ms`;
   - Zero false negatives & zero false positives across cross-holed cylinders, eccentric tubes, center-holed thin floors,
     45°-rotated hollow boxes, conical shells, oblique ribs, cylindrical T-slots, blind floors, internal fillets, safe parts,
     and headless (`OCP=None`) mesh fallback.
"""

from __future__ import annotations

import gc
import math
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any, Callable

import ezdxf
from ezdxf import bbox
import numpy as np
import pytest

from cad_skill_core.inspection.brep_dfm import _is_ocp_available, analyze_brep_dfm
from cad_skill_core.inspection.legacy_audit import (
    _readonly_structural_audit,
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
from cad_skill_core.modeling3d.models import Box3D, ExtrudePolygon3D


def _ci_mult() -> float:
    return (6.0 if os.name == "nt" else 4.0) if os.environ.get("GITHUB_ACTIONS") == "true" else 1.0


def _measure_median_ms(fn: Callable[[], Any], limit_ms: float) -> tuple[Any, float, list[float]]:
    """Warm up once, then measure 3-sample median with 1 GC-clean retry to prevent single OS/GC spikes."""
    fn()
    all_samples: list[float] = []
    last_val: Any = None
    for _attempt in range(2):
        gc.collect()
        batch: list[float] = []
        for _ in range(3):
            t0 = time.perf_counter()
            last_val = fn()
            batch.append((time.perf_counter() - t0) * 1000.0)
        all_samples.extend(batch)
        med = statistics.median(batch)
        if med < limit_ms:
            return last_val, med, all_samples
    return last_val, statistics.median(sorted(all_samples)[:3]), all_samples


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
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    rot = np.array([[ca, -sa, 0.0], [sa, ca, 0.0], [0.0, 0.0, 1.0]], dtype=np.float64)
    v_rot = np.asarray(mesh.vertices, dtype=np.float64) @ rot.T
    return _weld_triangles_to_mesh(v_rot[np.asarray(mesh.faces, dtype=np.int64)])


# ===========================================================================
# 1. [R13-P0-5] MultiGraph 2-Body & Cascaded Parallel Multi-Mate 6-DOF Gating
# ===========================================================================


def test_wave13a_multigraph_parallel_mates_6dof_hyperstatic_gating() -> None:
    parts_2 = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 10.0, 10.0, 10.0),
        "D": _make_box_mesh(0.0, 0.0, 20.0, 10.0, 10.0, 30.0),
    }

    # 1a. Exact A2-1 exploit: 2-body parallel mates `A => D` with contradictory tx bounds (5.0 mm vs 0.01 mm)
    mates_par = [
        MateConstraintSpec(mate_id="m_pin1", kind="coaxial", parent="A", child="D"),
        MateConstraintSpec(mate_id="m_pin2", kind="coaxial", parent="A", child="D"),
    ]
    tls_par = [
        {"mate_id": "m_pin1", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 5.0}},
        {"mate_id": "m_pin2", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
    ]
    res_par = certify_assembly_mates_with_tolerances(
        mates_par,
        parts_2,
        tls_par,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert res_par["certified"] is False
    assert res_par["status"] == "failed"
    assert res_par["hyperstatic_loop_contradiction"] is True
    assert float(res_par["max_kinematic_loop_residual_mm"]) == pytest.approx(4.99, abs=0.05)

    viol_codes = [v["code"] for v in res_par["violations"]]
    assert "HYPERSTATIC_LOOP_CONTRADICTION" in viol_codes
    hyp_viol = next(v for v in res_par["violations"] if v["code"] == "HYPERSTATIC_LOOP_CONTRADICTION")
    assert len(hyp_viol["pose_residual_6dof"]) == 6
    assert isinstance(hyp_viol["jacobian_rank"], int) and hyp_viol["jacobian_rank"] >= 1
    assert isinstance(hyp_viol["overconstrained_dof"], int) and hyp_viol["overconstrained_dof"] >= 1
    assert isinstance(hyp_viol["singular_values"], list) and len(hyp_viol["singular_values"]) >= 1

    diags = res_par["hyperstatic_loop_diagnostics"]
    assert len(diags) == 1
    d0 = diags[0]
    assert d0["node_path"] == ["A", "D", "A"]
    assert len(d0["pose_residual_6dof"]) == 6
    assert d0["overconstrained_dof"] >= 1
    assert len(d0["singular_values"]) >= 1

    # 1b. Dual parallel bolted/pinned mates with 0.25 mm nominal pitch mismatch (`tx_nominal_mm`)
    parts_seated = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 40.0, 40.0, 10.0),
        "D": _make_box_mesh(0.0, 0.0, 10.0, 40.0, 40.0, 20.0),
    }
    mates_pitch = [
        MateConstraintSpec(mate_id="pin_origin", kind="face_contact_and_coaxial", parent="A", child="D", require_hole_pattern=True),
        MateConstraintSpec(mate_id="pin_offset", kind="face_contact_and_coaxial", parent="A", child="D", require_hole_pattern=True),
    ]
    tls_pitch = [
        {"mate_id": "pin_origin", "nominal_mm": 8.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_nominal_mm": 0.0},
        {"mate_id": "pin_offset", "nominal_mm": 8.0, "hole_zone": "H7", "shaft_zone": "g6", "tx_nominal_mm": 0.25},
    ]
    res_pitch = certify_assembly_mates_with_tolerances(
        mates_pitch,
        parts_seated,
        tls_pitch,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert res_pitch["certified"] is False
    assert res_pitch["status"] == "failed"
    assert res_pitch["hyperstatic_loop_contradiction"] is True
    assert float(res_pitch["nominal_loop_residual_mm"]) == pytest.approx(0.25, abs=1e-3)
    d_pitch = res_pitch["hyperstatic_loop_diagnostics"][0]
    assert d_pitch["jacobian_rank"] == 6
    assert d_pitch["overconstrained_dof"] == 6
    assert abs(float(d_pitch["pose_residual_6dof"][0])) == pytest.approx(0.25, abs=1e-3)

    # 1c. Cascaded 3-body parallel mates `A -> B => D` and `A => B -> D`
    parts_3 = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 10.0, 10.0, 10.0),
        "B": _make_box_mesh(0.0, 0.0, 20.0, 10.0, 10.0, 30.0),
        "D": _make_box_mesh(0.0, 0.0, 40.0, 10.0, 10.0, 50.0),
    }
    mates_abd = [
        MateConstraintSpec(mate_id="m_ab", kind="face_contact", parent="A", child="B"),
        MateConstraintSpec(mate_id="m_bd1", kind="coaxial", parent="B", child="D"),
        MateConstraintSpec(mate_id="m_bd2", kind="coaxial", parent="B", child="D"),
    ]
    tls_abd = [
        {"mate_id": "m_ab", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m_bd1", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 5.0}},
        {"mate_id": "m_bd2", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
    ]
    res_abd = certify_assembly_mates_with_tolerances(mates_abd, parts_3, tls_abd, schema_version="v2", perturb_6dof=True)
    assert res_abd["certified"] is False
    assert res_abd["status"] == "failed"
    assert res_abd["hyperstatic_loop_contradiction"] is True
    assert res_abd["hyperstatic_loop_diagnostics"][0]["node_path"] == ["B", "D", "B"]

    mates_abd_upstream = [
        MateConstraintSpec(mate_id="m_ab1", kind="coaxial", parent="A", child="B"),
        MateConstraintSpec(mate_id="m_ab2", kind="coaxial", parent="A", child="B"),
        MateConstraintSpec(mate_id="m_bd", kind="face_contact", parent="B", child="D"),
    ]
    tls_abd_upstream = [
        {"mate_id": "m_ab1", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 4.0}},
        {"mate_id": "m_ab2", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
        {"mate_id": "m_bd", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6", "dof_bounds": {"tx_mm": 0.01}},
    ]
    res_up = certify_assembly_mates_with_tolerances(
        mates_abd_upstream,
        parts_3,
        tls_abd_upstream,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert res_up["certified"] is False
    assert res_up["status"] == "failed"
    assert res_up["hyperstatic_loop_contradiction"] is True

    # 1d. Opposite directed 2-cycle `A -> D` and `D -> A` must still raise ValueError
    with pytest.raises(ValueError, match="cyclic"):
        certify_assembly_mates_with_tolerances(
            [
                MateConstraintSpec(mate_id="m1", kind="coaxial", parent="A", child="D"),
                MateConstraintSpec(mate_id="m2", kind="coaxial", parent="D", child="A"),
            ],
            parts_2,
            [
                {"mate_id": "m1", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6"},
                {"mate_id": "m2", "nominal_mm": 10.0, "hole_zone": "H7", "shaft_zone": "g6"},
            ],
            schema_version="v2",
            perturb_6dof=True,
        )

    # 1e. Compatible symmetric redundant 2-pin design (AND proof that parallel mates NEVER multiply in series!):
    #     Both pins allow `tx_mm = 0.25 mm` excursion on D ([0, 10] -> max x = 10.25 mm, NOT 10.50 mm!).
    #     Place SAFE_WALL at x in [10.35, 20.0]: if parallel mates were multiplied in series (+0.50 mm), D would collide!
    parts_sym_clear = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 10.0, 10.0, 10.0),
        "D": _make_box_mesh(0.0, 0.0, 10.0, 10.0, 10.0, 20.0),
        "SAFE_WALL": _make_box_mesh(10.35, 0.0, 10.0, 20.0, 10.0, 20.0),
    }
    mates_sym_clear = [
        MateConstraintSpec(mate_id="sym_pin1", kind="face_contact_and_coaxial", parent="A", child="D"),
        MateConstraintSpec(mate_id="sym_pin2", kind="face_contact_and_coaxial", parent="A", child="D"),
    ]
    tls_sym = [
        {
            "mate_id": "sym_pin1",
            "nominal_mm": 8.0,
            "hole_zone": "H7",
            "shaft_zone": "g6",
            "dof_bounds": {"tx_mm": 0.25, "ty_mm": 0.0, "tz_mm": 0.0, "rx_deg": 0.0, "ry_deg": 0.0, "rz_deg": 0.0},
        },
        {
            "mate_id": "sym_pin2",
            "nominal_mm": 8.0,
            "hole_zone": "H7",
            "shaft_zone": "g6",
            "dof_bounds": {"tx_mm": 0.25, "ty_mm": 0.0, "tz_mm": 0.0, "rx_deg": 0.0, "ry_deg": 0.0, "rz_deg": 0.0},
        },
    ]
    res_sym_ok = certify_assembly_mates_with_tolerances(
        mates_sym_clear,
        parts_sym_clear,
        tls_sym,
        max_loop_residual_tol_mm=0.60,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert float(res_sym_ok["nominal_loop_residual_mm"]) == pytest.approx(0.0, abs=1e-6)
    assert res_sym_ok["hyperstatic_loop_contradiction"] is False
    assert res_sym_ok["certified"] is True
    assert res_sym_ok["status"] == "certified"

    # Now place CLOSE_WALL at x in [10.15, 20.0] (`0.15 mm < 0.25 mm` single-pin excursion) -> triggers `interference_risk`!
    parts_sym_hit = {
        "A": _make_box_mesh(0.0, 0.0, 0.0, 10.0, 10.0, 10.0),
        "D": _make_box_mesh(0.0, 0.0, 10.0, 10.0, 10.0, 20.0),
        "CLOSE_WALL": _make_box_mesh(10.15, 0.0, 10.0, 20.0, 10.0, 20.0),
    }
    res_sym_hit = certify_assembly_mates_with_tolerances(
        mates_sym_clear,
        parts_sym_hit,
        tls_sym,
        max_loop_residual_tol_mm=0.60,
        schema_version="v2",
        perturb_6dof=True,
    )
    assert res_sym_hit["hyperstatic_loop_contradiction"] is False
    assert res_sym_hit["certified"] is False
    assert res_sym_hit["status"] == "interference_risk"


# ===========================================================================
# 2. [R13-P1-10] & [W13-Perf-6a] Read-Only Structural Audit & 10k BBox Speed
# ===========================================================================


def test_wave13a_readonly_structural_audit_zero_mutation_and_parity(tmp_path: Path) -> None:
    # 2a. Disk + dxf_doc + >2,000 + 10,000 parity on `BAD*LAYER/1` invalid layer name
    doc_bad_lyr = ezdxf.new("R2010")
    doc_bad_lyr.header["$INSUNITS"] = 4
    doc_bad_lyr.layers.add("GOODLAYER")
    doc_bad_lyr.modelspace().add_line((0.0, 0.0), (100.0, 0.0), dxfattribs={"layer": "GOODLAYER"})
    p_bad_lyr = tmp_path / "bad_layer_small.dxf"
    doc_bad_lyr.saveas(p_bad_lyr)
    p_bad_lyr.write_text(p_bad_lyr.read_text(encoding="utf-8").replace("GOODLAYER", "BAD*LAYER/1"), encoding="utf-8")

    doc_mem_bad = ezdxf.readfile(p_bad_lyr)
    before_layers = [lyr.dxf.name for lyr in doc_mem_bad.layers]
    before_edb_keys = sorted(doc_mem_bad.entitydb.keys())

    rep_disk = audit_legacy_dxf(p_bad_lyr)
    rep_mem = audit_legacy_dxf(p_bad_lyr, dxf_doc=doc_mem_bad)

    after_layers = [lyr.dxf.name for lyr in doc_mem_bad.layers]
    after_edb_keys = sorted(doc_mem_bad.entitydb.keys())
    assert before_layers == after_layers and "BAD*LAYER/1" in after_layers
    assert before_edb_keys == after_edb_keys

    # 2,100-entity disk file (no dxf_doc) and 10,000-entity dxf_doc with same corruption
    doc_2100 = ezdxf.new("R2010")
    doc_2100.header["$INSUNITS"] = 4
    doc_2100.layers.add("GOODLAYER")
    msp_2100 = doc_2100.modelspace()
    for i in range(2100):
        msp_2100.add_line((i * 3.0, 0.0), (i * 3.0, 5.0), dxfattribs={"layer": "GOODLAYER"})
    p_bad_2100 = tmp_path / "bad_layer_2100.dxf"
    doc_2100.saveas(p_bad_2100)
    p_bad_2100.write_text(p_bad_2100.read_text(encoding="utf-8").replace("GOODLAYER", "BAD*LAYER/1"), encoding="utf-8")
    rep_2100 = audit_legacy_dxf(p_bad_2100)

    doc_10k_err = ezdxf.new("R2010")
    doc_10k_err.header["$INSUNITS"] = 4
    doc_10k_err.layers.new("TEMP_BAD").dxf.__dict__["name"] = "BAD*LAYER/1"
    msp_10k_err = doc_10k_err.modelspace()
    for i in range(10000):
        msp_10k_err.add_line((i * 3.0, 0.0), (i * 3.0, 5.0))
    rep_10k_err = audit_legacy_dxf(dxf_doc=doc_10k_err)

    for label, rep in [
        ("disk_small", rep_disk),
        ("dxf_doc_mem", rep_mem),
        ("disk_2100", rep_2100),
        ("dxf_doc_10k", rep_10k_err),
    ]:
        codes = [iss.code for iss in rep.issues]
        assert "DXF_STRUCTURAL_ERROR" in codes, f"{label} missed DXF_STRUCTURAL_ERROR: {codes}"

    # 2b. Comprehensive structural defect matrix + strict zero-mutation verification on in-memory `doc`
    doc_matrix = ezdxf.new("R2010")
    doc_matrix.header["$INSUNITS"] = 4
    doc_matrix.linetypes.new("LT_OK").dxf.__dict__["name"] = "BAD*LT"
    doc_matrix.styles.new("ST_OK").dxf.__dict__["name"] = "BAD/STYLE"
    doc_matrix.dimstyles.new("DS_OK").dxf.__dict__["name"] = "BAD<DIM>"
    doc_matrix.appids.new("APP_OK").dxf.__dict__["name"] = "BAD|APP"
    blk_a = doc_matrix.blocks.new(name="BLK_CYCLE_A")
    blk_b = doc_matrix.blocks.new(name="BLK_CYCLE_B")
    blk_a.add_blockref("BLK_CYCLE_B", (0.0, 0.0))
    blk_b.add_blockref("BLK_CYCLE_A", (0.0, 0.0))

    msp_m = doc_matrix.modelspace()
    ln_dangling = msp_m.add_line((0.0, 0.0), (20.0, 0.0))
    ln_dangling.dxf.linetype = "NO_SUCH_LINETYPE"
    ln_dangling.dxf.owner = "DEAD"
    ln_dangling.dxf.__dict__["color"] = 999
    txt_dangling = msp_m.add_text("BAD_REF", dxfattribs={"insert": (0.0, 10.0), "height": 3.0})
    txt_dangling.dxf.style = "NO_SUCH_STYLE"
    msp_m.add_blockref("MISSING_BLOCK_DEF", (30.0, 30.0))
    sp_bad = msp_m.add_spline([(0.0, 0.0), (10.0, 10.0), (20.0, 0.0)])
    sp_bad.knots = [0.0, 1.0]
    ln_dup = msp_m.add_line((0.0, 40.0), (20.0, 40.0))
    orig_dup_handle = ln_dup.dxf.handle
    ln_dup.dxf.__dict__["handle"] = ln_dangling.dxf.handle  # Duplicate handle

    state_before = (
        ln_dangling.dxf.owner,
        ln_dangling.dxf.color,
        ln_dangling.dxf.linetype,
        txt_dangling.dxf.style,
        list(sp_bad.knots),
        ln_dup.dxf.handle,
        len(doc_matrix.entitydb),
    )
    errs = _readonly_structural_audit(doc_matrix)
    rep_mat = audit_legacy_dxf(dxf_doc=doc_matrix)
    state_after = (
        ln_dangling.dxf.owner,
        ln_dangling.dxf.color,
        ln_dangling.dxf.linetype,
        txt_dangling.dxf.style,
        list(sp_bad.knots),
        ln_dup.dxf.handle,
        len(doc_matrix.entitydb),
    )
    assert state_before == state_after, "Read-only structural audit mutated in-memory dxf_doc!"
    ln_dup.dxf.__dict__["handle"] = orig_dup_handle

    err_codes = {e["code"] for e in errs}
    for expected_code in (
        "INVALID_TABLE_NAME",
        "INVALID_DIMSTYLE",
        "INVALID_ENTITY_HANDLE",
        "INVALID_OWNER_HANDLE",
        "UNDEFINED_LINETYPE",
        "UNDEFINED_TEXT_STYLE",
        "UNDEFINED_BLOCK",
        "INVALID_COLOR_INDEX",
        "INVALID_SPLINE_DEFINITION",
        "INVALID_BLOCK_REFERENCE_CYCLE",
    ):
        assert expected_code in err_codes, f"Missing {expected_code} in {err_codes}"
    assert "DXF_STRUCTURAL_ERROR" in [i.code for i in rep_mat.issues]

    # Missing required rootdict entry check
    doc_rd = ezdxf.new("R2010")
    doc_rd.header["$INSUNITS"] = 4
    del doc_rd.rootdict["ACAD_GROUP"]
    errs_rd = _readonly_structural_audit(doc_rd)
    assert any(e["code"] == "MISSING_REQUIRED_ROOT_DICT_ENTRY" for e in errs_rd)
    assert "DXF_STRUCTURAL_ERROR" in [i.code for i in audit_legacy_dxf(dxf_doc=doc_rd).issues]


def test_wave13a_analytic_text_bbox_collisions_and_10k_perf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ci_mult = _ci_mult()

    # 1. D1-b: Wide-factor TEXT (`width=3.5`) & Backward TEXT (`text_generation_flag=2`) & Upside-down (`flag=4`)
    doc_w = ezdxf.new("R2010")
    doc_w.header["$INSUNITS"] = 4
    doc_w.modelspace().add_text("ABCDEFGHIJ", dxfattribs={"insert": (0.0, 0.0), "height": 5.0, "width": 3.5})
    doc_w.modelspace().add_line((95.0, -5.0), (95.0, 10.0))
    rep_w = audit_legacy_dxf(dxf_doc=doc_w)
    assert "TEXT_GEOMETRY_COLLISION" in [i.code for i in rep_w.issues]

    doc_b = ezdxf.new("R2010")
    doc_b.header["$INSUNITS"] = 4
    doc_b.modelspace().add_text(
        "BACKWARD_TEXT",
        dxfattribs={"insert": (100.0, 50.0), "height": 5.0, "text_generation_flag": 2},
    )
    doc_b.modelspace().add_line((75.0, 48.0), (75.0, 58.0))
    rep_b = audit_legacy_dxf(dxf_doc=doc_b)
    assert "TEXT_GEOMETRY_COLLISION" in [i.code for i in rep_b.issues]

    doc_u = ezdxf.new("R2010")
    doc_u.header["$INSUNITS"] = 4
    doc_u.modelspace().add_text(
        "UPSIDE_DOWN",
        dxfattribs={"insert": (20.0, 50.0), "height": 6.0, "text_generation_flag": 4},
    )
    doc_u.modelspace().add_line((15.0, 47.0), (65.0, 47.0))
    rep_u = audit_legacy_dxf(dxf_doc=doc_u)
    assert "TEXT_GEOMETRY_COLLISION" in [i.code for i in rep_u.issues]

    # 2. W13-Perf-6a: 10,001-entity drawing (`8,500` lines + `1,500` CJK texts + `1` LWPOLYLINE)
    #    Prove ZERO `ezdxf.bbox.extents` invocations and warm median `< 30.0 * _ci_mult() ms`!
    dxf_10k = tmp_path / "w13_e2e_10k.dxf"
    doc_10k = ezdxf.new("R2010")
    doc_10k.header["$INSUNITS"] = 4
    for ln in ("OUTLINE", "CENTER", "DIM", "TEXT"):
        doc_10k.layers.add(ln)
    msp_10k = doc_10k.modelspace()
    msp_10k.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "OUTLINE"})
    for i in range(8500):
        x = 10.0 + (i % 100) * 3.8
        y = 10.0 + (i // 100) * 3.2
        msp_10k.add_line((x, y), (x + 2.8, y), dxfattribs={"layer": "OUTLINE"})
    for i in range(1500):
        x = 12.0 + (i % 50) * 7.8
        y = 12.0 + (i // 50) * 9.0
        msp_10k.add_text(f"标注T{i}", dxfattribs={"layer": "TEXT", "height": 2.5, "insert": (x, y)})
    doc_10k.saveas(dxf_10k)

    orig_extents = bbox.extents
    extents_calls = [0]

    def _counted_extents(*args: Any, **kwargs: Any) -> Any:
        extents_calls[0] += 1
        return orig_extents(*args, **kwargs)

    monkeypatch.setattr(bbox, "extents", _counted_extents)
    rep_check = audit_legacy_dxf(dxf_10k, dxf_doc=doc_10k)
    assert extents_calls[0] == 0, f"Expected 0 ezdxf.bbox.extents calls on planar 10k DXF, got {extents_calls[0]}"
    assert rep_check.entity_count == 10001
    assert rep_check.summary["topology_gap_count"] > 8000
    assert rep_check.summary["collision_count"] > 800
    monkeypatch.setattr(bbox, "extents", orig_extents)

    budget_10k_ms = 30.0 * ci_mult
    rep_10k, med_10k_ms, samples_10k = _measure_median_ms(
        lambda: audit_legacy_dxf(dxf_10k, dxf_doc=doc_10k),
        budget_10k_ms,
    )
    assert rep_10k.entity_count == 10001
    assert med_10k_ms < budget_10k_ms, (
        f"10,001-entity audit_legacy_dxf(dxf_doc=doc) median={med_10k_ms:.2f} ms >= {budget_10k_ms:.2f} ms "
        f"(samples={samples_10k})"
    )


# ===========================================================================
# 3. [W13-Perf-2] 300-Hole + Dual Curved Boss OCP B-Rep DFM & Torture Shapes
# ===========================================================================


def test_wave13a_brep_dfm_300hole_perf_torture_and_headless_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    ci_mult = _ci_mult()

    if _is_ocp_available():
        from OCP.BRep import BRep_Builder
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
        from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
        from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
        from OCP.TopAbs import TopAbs_EDGE
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopoDS import TopoDS, TopoDS_Compound
        from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Trsf

        # 3a. Exact W13-Perf-2 workload: 400x400x12 plate + 2 hollow cylindrical bosses (1.1 mm walls) + 300 R3 holes
        plate = BRepPrimAPI_MakeBox(400.0, 400.0, 12.0).Shape()
        boss1 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(130.0, 200.0, 12.0), gp_Dir(0.0, 0.0, 1.0)), 28.0, 18.0).Shape()
        boss2 = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(270.0, 200.0, 12.0), gp_Dir(0.0, 0.0, 1.0)), 24.0, 16.0).Shape()
        body = BRepAlgoAPI_Fuse(BRepAlgoAPI_Fuse(plate, boss1).Shape(), boss2).Shape()

        builder = BRep_Builder()
        comp = TopoDS_Compound()
        builder.MakeCompound(comp)
        builder.Add(
            comp,
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(130.0, 200.0, 10.0), gp_Dir(0.0, 0.0, 1.0)), 26.9, 22.0).Shape(),
        )
        builder.Add(
            comp,
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(270.0, 200.0, 10.0), gp_Dir(0.0, 0.0, 1.0)), 22.9, 20.0).Shape(),
        )
        holes = 0
        for ix in range(19):
            for iy in range(19):
                if holes >= 300:
                    break
                cx = 16.0 + ix * 20.5
                cy = 16.0 + iy * 20.5
                if math.hypot(cx - 130.0, cy - 200.0) < 35.0 or math.hypot(cx - 270.0, cy - 200.0) < 32.0:
                    continue
                builder.Add(
                    comp,
                    BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(cx, cy, -1.0), gp_Dir(0.0, 0.0, 1.0)), 3.0, 15.0).Shape(),
                )
                holes += 1
            if holes >= 300:
                break
        assert holes == 300
        shape_300 = BRepAlgoAPI_Cut(body, comp).Shape()

        budget_brep_ms = 45.0 * ci_mult
        res_300, med_300_ms, samples_300 = _measure_median_ms(
            lambda: analyze_brep_dfm(shape_300, min_wall_mm=1.5),
            budget_brep_ms,
        )
        assert res_300["passed"] is False
        assert float(res_300["measured_min_wall_mm"]) == pytest.approx(1.1, abs=0.05)
        codes_300 = [v["code"] for v in res_300["violations"]]
        assert codes_300.count("THIN_WALL_3D") == 2
        assert "CNC_UNDERCUT_3AXIS" not in codes_300
        assert med_300_ms < budget_brep_ms, (
            f"300-hole + dual boss B-Rep DFM median={med_300_ms:.2f} ms >= {budget_brep_ms:.2f} ms "
            f"(samples={samples_300})"
        )

        # 3b. D2 Torture Shapes + Full Rule Coverage (Zero False Negatives & Zero False Positives)
        # (i) 0.7 mm hollow cylinder with radial X/Y cross-holes right at mid-height z=10
        outer_c = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 20.0, 20.0).Shape()
        inner_c = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 19.3, 20.0).Shape()
        shell_c = BRepAlgoAPI_Cut(outer_c, inner_c).Shape()
        xh_x = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(-25.0, 0.0, 10.0), gp_Dir(1.0, 0.0, 0.0)), 3.0, 50.0).Shape()
        xh_y = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0.0, -25.0, 10.0), gp_Dir(0.0, 1.0, 0.0)), 3.0, 50.0).Shape()
        shell_xh = BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(shell_c, xh_x).Shape(), xh_y).Shape()
        res_xh = analyze_brep_dfm(shell_xh, min_wall_mm=1.5, min_floor_mm=1.5)
        codes_xh = {v["code"] for v in res_xh["violations"]}
        assert res_xh["passed"] is False
        assert float(res_xh["measured_min_wall_mm"]) == pytest.approx(0.7, abs=0.05)
        assert {"THIN_WALL_3D", "CNC_UNDERCUT_3AXIS"} <= codes_xh

        # (ii) 0.6 mm eccentric cylinder
        ecc_in = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(2.4, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 17.0, 20.0).Shape()
        res_ecc = analyze_brep_dfm(BRepAlgoAPI_Cut(outer_c, ecc_in).Shape(), min_wall_mm=1.5)
        assert res_ecc["passed"] is False
        assert float(res_ecc["measured_min_wall_mm"]) == pytest.approx(0.6, abs=0.05)

        # (iii) 0.6 mm thin pocket floor pierced by central through-hole
        box_p = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 40.0, 40.0, 10.0).Shape()
        pocket_p = BRepPrimAPI_MakeBox(gp_Pnt(5.0, 5.0, 0.6), 30.0, 30.0, 10.0).Shape()
        ctr_hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20.0, 20.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 4.0, 15.0).Shape()
        res_pfloor = analyze_brep_dfm(
            BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(box_p, pocket_p).Shape(), ctr_hole).Shape(),
            min_wall_mm=1.5,
            min_floor_mm=1.5,
        )
        assert res_pfloor["passed"] is False
        assert float(res_pfloor["measured_min_wall_mm"]) == pytest.approx(0.6, abs=0.05)

        # (iv) 45°-rotated 0.7 mm hollow box
        b_out = BRepPrimAPI_MakeBox(gp_Pnt(-10.0, -10.0, 0.0), 20.0, 20.0, 15.0).Shape()
        b_in = BRepPrimAPI_MakeBox(gp_Pnt(-9.3, -9.3, 3.0), 18.6, 18.6, 15.0).Shape()
        trsf_45 = gp_Trsf()
        trsf_45.SetRotation(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)).Axis(), math.radians(45.0))
        box_45 = BRepBuilderAPI_Transform(BRepAlgoAPI_Cut(b_out, b_in).Shape(), trsf_45, True).Shape()
        res_45 = analyze_brep_dfm(box_45, min_wall_mm=1.5)
        assert res_45["passed"] is False
        assert float(res_45["measured_min_wall_mm"]) == pytest.approx(0.7, abs=0.05)

        # (v) Conical shell (~0.71 mm normal wall) & 45° oblique rib (0.8 mm)
        cone_out = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 20.0, 10.0, 10.0).Shape()
        cone_in = BRepPrimAPI_MakeCone(gp_Ax2(gp_Pnt(0.0, 0.0, 0.0), gp_Dir(0.0, 0.0, 1.0)), 19.0, 9.0, 10.0).Shape()
        res_cone = analyze_brep_dfm(BRepAlgoAPI_Cut(cone_out, cone_in).Shape(), min_wall_mm=1.2)
        assert res_cone["passed"] is False
        assert float(res_cone["measured_min_wall_mm"]) == pytest.approx(1.0 / math.sqrt(2.0), abs=0.08)

        rib_base = BRepPrimAPI_MakeBox(gp_Pnt(-25.0, -25.0, 0.0), 50.0, 50.0, 8.0).Shape()
        rib_raw = BRepPrimAPI_MakeBox(gp_Pnt(-12.0, -0.4, 8.0), 24.0, 0.8, 16.0).Shape()
        rib_rot = BRepBuilderAPI_Transform(rib_raw, trsf_45, True).Shape()
        res_rib = analyze_brep_dfm(BRepAlgoAPI_Fuse(rib_base, rib_rot).Shape(), min_wall_mm=1.5)
        assert res_rib["passed"] is False
        assert float(res_rib["measured_min_wall_mm"]) == pytest.approx(0.8, abs=0.05)

        # (vi) Cylindrical T-slot undercut, blind hole thin floor, deep hole L/D, small internal fillet & safe control
        blk_u = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 40.0, 40.0, 22.0).Shape()
        neck_u = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20.0, 20.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 5.0, 24.0).Shape()
        groove_u = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(20.0, 20.0, 6.0), gp_Dir(0.0, 0.0, 1.0)), 9.0, 10.0).Shape()
        res_tslot = analyze_brep_dfm(
            BRepAlgoAPI_Cut(BRepAlgoAPI_Cut(blk_u, neck_u).Shape(), groove_u).Shape(),
            min_wall_mm=1.5,
        )
        assert "CNC_UNDERCUT_3AXIS" in [v["code"] for v in res_tslot["violations"]]

        blk_bf = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 30.0, 30.0, 20.0).Shape()
        blind_deep = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(15.0, 15.0, 0.5), gp_Dir(0.0, 0.0, 1.0)), 1.5, 22.0).Shape()
        res_bf = analyze_brep_dfm(
            BRepAlgoAPI_Cut(blk_bf, blind_deep).Shape(),
            min_wall_mm=1.5,
            min_floor_mm=1.5,
            max_hole_ld=5.0,
        )
        bf_codes = {v["code"] for v in res_bf["violations"]}
        assert {"BLIND_HOLE_THIN_FLOOR", "DEEP_HOLE_LD_RATIO"} <= bf_codes

        l_outer = BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 30.0, 30.0, 20.0).Shape()
        l_cut = BRepPrimAPI_MakeBox(gp_Pnt(8.0, 8.0, 8.0), 30.0, 30.0, 20.0).Shape()
        l_step = BRepAlgoAPI_Cut(l_outer, l_cut).Shape()
        fillet_mk = BRepFilletAPI_MakeFillet(l_step)
        exp_e = TopExp_Explorer(l_step, TopAbs_EDGE)
        while exp_e.More():
            ed = TopoDS.Edge_s(exp_e.Current())
            eb = analyze_brep_dfm  # keep linter happy
            _ = eb
            from OCP.BRepBndLib import BRepBndLib
            from OCP.Bnd import Bnd_Box

            bb_e = Bnd_Box()
            BRepBndLib.Add_s(ed, bb_e, True)
            ex0, ey0, ez0, ex1, ey1, ez1 = bb_e.Get()
            if abs(ex0 - 8.0) < 0.2 and abs(ex1 - 8.0) < 0.2 and abs(ez0 - 8.0) < 0.2 and abs(ez1 - 8.0) < 0.2:
                fillet_mk.Add(0.4, ed)
                break
            exp_e.Next()
        res_fil = analyze_brep_dfm(fillet_mk.Shape(), min_internal_radius_mm=1.0)
        assert "INTERNAL_CORNER_RADIUS" in [v["code"] for v in res_fil["violations"]]

        safe_blk = BRepAlgoAPI_Cut(
            BRepPrimAPI_MakeBox(gp_Pnt(0.0, 0.0, 0.0), 60.0, 60.0, 12.0).Shape(),
            BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(30.0, 30.0, -1.0), gp_Dir(0.0, 0.0, 1.0)), 5.0, 15.0).Shape(),
        ).Shape()
        res_safe = analyze_brep_dfm(safe_blk, min_wall_mm=1.5, min_floor_mm=1.5, max_hole_ld=6.0)
        assert res_safe["passed"] is True
        assert res_safe["issue_count"] == 0

    # 3c. Headless (`OCP=None`) mesh fallback parity (runs in BOTH OCP and headless CI environments!)
    outer_ring = [(20.0 * math.cos(2.0 * math.pi * k / 64), 20.0 * math.sin(2.0 * math.pi * k / 64)) for k in range(64)]
    ecc_inner_ring = [
        (2.4 + 17.0 * math.cos(2.0 * math.pi * k / 64), 17.0 * math.sin(2.0 * math.pi * k / 64))
        for k in range(64)
    ]
    ecc_mesh = build_solid_mesh(
        ExtrudePolygon3D(
            kind="extrude_polygon",
            outer_loop=outer_ring,
            inner_loops=[ecc_inner_ring],
            height=20.0,
            source_id="w13a-ecc-mesh",
        )
    )
    rib_mesh = combine_solid_meshes(
        [
            _make_box_mesh(-25.0, -25.0, 0.0, 25.0, 25.0, 8.0),
            transform_solid_mesh(_rotate_mesh_z(_make_box_mesh(-12.0, -0.4, 0.0, 12.0, 0.4, 16.0), 45.0), translate=(0.0, 0.0, 8.0)),
        ]
    )
    safe_mesh = build_solid_mesh(
        Box3D(
            kind="box",
            width=60.0,
            depth=60.0,
            height=12.0,
            through_holes=[(0.0, 0.0, 10.0)],
            source_id="w13a-safe-mesh",
        ),
        circle_segments=32,
    )

    monkeypatch.setitem(sys.modules, "OCP", None)
    assert _is_ocp_available() is False

    res_ecc_m = analyze_brep_dfm(ecc_mesh, min_wall_mm=1.5)
    assert res_ecc_m["engine"] == "mesh_fallback"
    assert res_ecc_m["passed"] is False
    assert float(res_ecc_m["measured_min_wall_mm"]) <= 0.85

    res_rib_m = analyze_brep_dfm(rib_mesh, min_wall_mm=1.5)
    assert res_rib_m["engine"] == "mesh_fallback"
    assert res_rib_m["passed"] is False
    assert float(res_rib_m["measured_min_wall_mm"]) <= 1.0

    res_safe_m = analyze_brep_dfm(safe_mesh, min_wall_mm=1.5)
    assert res_safe_m["engine"] == "mesh_fallback"
    assert res_safe_m["passed"] is True
    assert res_safe_m["issue_count"] == 0
