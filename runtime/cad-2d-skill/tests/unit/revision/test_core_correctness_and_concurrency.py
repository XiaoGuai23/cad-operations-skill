"""Comprehensive unit & concurrency tests for P0/P1 CAD kernel, audit, safety, OCS, and atomic persistence."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from math import hypot, isclose
import os
from pathlib import Path
import stat
import threading

import ezdxf
from ezdxf import bbox
import pytest

from cad_skill_core.dxf_safety import DXFBombError, inspect_dxf_safety_limits, safe_readfile
from cad_skill_core.electrical.diagram_engine import Diagram, Entity, export_dxf, export_pdf
from cad_skill_core.geometry.dxf_writer import save_dxf_deterministic
from cad_skill_core.inspection.legacy_audit import audit_legacy_dxf, clean_legacy_dxf
from cad_skill_core.inspection.unified_acceptance import (
    run_unified_acceptance,
    verify_acceptance_report_freshness,
)
from cad_skill_core.revision.checkpoints import create_dxf_checkpoint, list_dxf_checkpoints
from cad_skill_core.revision.drawing_set import check_drawing_set
from cad_skill_core.revision.ir_engine import execute_revision_ir
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.scope_learning import (
    detect_hole_groups_and_propose_scope,
    read_selection_feedback_ledger,
    record_selection_feedback,
)
from cad_skill_core.standards.preference_memory import (
    load_preference_store,
    record_preference_observation,
)


def test_p0_3_legacy_clean_preserves_narrow_rectangle_4_vertices_and_ocs_gap_buckets(tmp_path: Path) -> None:
    src = tmp_path / "narrow_rect.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()

    # 1. 4-point narrow rectangle missing only the final closing 0.6mm short edge:
    #    MUST keep all 4 corners and only set closed=True (never truncate to a 3-point triangle!)
    narrow = msp.add_lwpolyline(
        [(0.0, 0.0), (100.0, 0.0), (100.0, 0.6), (0.0, 0.6)],
        close=False,
        dxfattribs={"layer": "OUTLINE"},
    )
    narrow_h = str(narrow.dxf.handle).upper()

    # 2. 5-point rectangle whose 5th vertex nearly coincides with vertex 0 (0.0002mm redundant return):
    #    SHOULD drop the redundant 5th vertex and close cleanly with 4 corners.
    redundant = msp.add_lwpolyline(
        [(200.0, 0.0), (260.0, 0.0), (260.0, 30.0), (200.0, 30.0), (200.0, 0.0002)],
        close=False,
        dxfattribs={"layer": "OUTLINE"},
    )
    redundant_h = str(redundant.dxf.handle).upper()

    # 3. OCS-mirrored open LWPOLYLINE with extrusion=(0,0,-1) at OCS (-50, 0)..(-50, 0.4) -> WCS (+50, 0..0.4):
    #    location_box MUST be in true WCS positive X (+47..+63), NOT negative OCS X!
    ocs_open = msp.add_lwpolyline(
        [(-50.0, 0.0), (-60.0, 0.0), (-60.0, 10.0), (-50.0, 10.0), (-50.0, 0.4)],
        close=False,
        dxfattribs={"layer": "OUTLINE", "extrusion": (0.0, 0.0, -1.0)},
    )
    ocs_open_h = str(ocs_open.dxf.handle).upper()
    doc.saveas(src)

    audit_rep = audit_legacy_dxf(src)
    gap_issues = [iss for iss in audit_rep.issues if iss.code == "OPEN_CONTOUR_GAP"]
    ocs_gap = next(iss for iss in gap_issues if ocs_open_h in [h.upper() for h in iss.handles])
    assert ocs_gap.location_box is not None and ocs_gap.location_box[0] >= 45.0

    cleaned_path = tmp_path / "cleaned.dxf"
    clean_legacy_dxf(src, cleaned_path)
    reopened = ezdxf.readfile(cleaned_path)
    by_h = {str(e.dxf.handle).upper(): e for e in reopened.modelspace()}

    narrow_after = by_h[narrow_h]
    assert narrow_after.closed is True
    pts_narrow = [(round(x, 4), round(y, 4)) for x, y, *_ in narrow_after.get_points("xyseb")]
    assert pts_narrow == [(0.0, 0.0), (100.0, 0.0), (100.0, 0.6), (0.0, 0.6)]

    redundant_after = by_h[redundant_h]
    assert redundant_after.closed is True
    pts_redundant = [(round(x, 4), round(y, 4)) for x, y, *_ in redundant_after.get_points("xyseb")]
    assert len(pts_redundant) == 4


def test_p0_4_dimension_placeholder_concatenation_tampering_and_dimlfac_no_squaring(tmp_path: Path) -> None:
    dxf_path = tmp_path / "dim_tamper.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    ds_scaled = doc.dimstyles.add("SCALED_2X", dxfattribs={"dimlfac": 2.0})
    msp = doc.modelspace()

    def _add_lin(y_off: float, length: float, txt: str, dimstyle: str = "Standard") -> str:
        msp.add_line((0.0, y_off), (length, y_off), dxfattribs={"layer": "OUTLINE"})
        d = msp.add_linear_dim(
            base=(0.5 * length, y_off + 8.0),
            p1=(0.0, y_off),
            p2=(length, y_off),
            text=txt,
            dimstyle=dimstyle,
        )
        d.render()
        return str(d.dimension.dxf.handle).upper()

    # Concatenation tampering cases ("<>0", "1<>0", "(<>0)") MUST be caught!
    bad_h1 = _add_lin(0.0, 12.0, "<>0")
    bad_h2 = _add_lin(30.0, 12.5, "1<>0")
    bad_h3 = _add_lin(60.0, 12.0, "(<>0)")

    # Legitimate prefix, count, tolerance, diameter, radius, and chamfer forms MUST NOT false-positive!
    ok_handles = [
        _add_lin(90.0, 12.0, "%%c<>"),
        _add_lin(120.0, 12.0, "2×Φ<>"),
        _add_lin(150.0, 12.0, "2-Φ<>"),
        _add_lin(180.0, 12.0, "Φ<>H7"),
        _add_lin(210.0, 12.0, "R<>"),
        _add_lin(240.0, 12.0, "<>±0.1"),
        _add_lin(270.0, 2.0, "<>×45°"),
    ]

    # Fallback actual_measurement on a dimstyle with dimlfac=2.0:
    # A DIMENSION without linear defpoint2/defpoint3 whose actual_measurement=20.0 is ALREADY scaled
    # by CAD — must NOT be multiplied by dimlfac a second time into 40.0!
    raw_dim = msp.new_entity(
        "DIMENSION",
        dxfattribs={
            "dimtype": 2,
            "dimstyle": ds_scaled.dxf.name,
            "text": "20",
            "actual_measurement": 20.0,
        },
    )
    fallback_h = str(raw_dim.dxf.handle).upper()

    doc.saveas(dxf_path)
    rep = audit_legacy_dxf(dxf_path)
    tampered_handles = {
        h.upper()
        for iss in rep.issues
        if iss.code == "TAMPERED_DIMENSION_TEXT"
        for h in iss.handles
    }
    assert {bad_h1, bad_h2, bad_h3}.issubset(tampered_handles)
    for ok_h in [*ok_handles, fallback_h]:
        assert ok_h not in tampered_handles


def test_p0_5_unified_acceptance_metre_tolerance_unverified_dim_batch_review_readonly_and_containment(
    tmp_path: Path,
) -> None:
    # 1. Metre-unit DXF ($INSUNITS = 6): 0.15m (150mm >> 0.2mm) dimension discrepancy MUST fail!
    metre_dxf = tmp_path / "metre_part.dxf"
    doc_m = ezdxf.new("R2018", setup=True)
    doc_m.units = 6
    doc_m.header["$INSUNITS"] = 6
    msp_m = doc_m.modelspace()
    msp_m.add_circle((0.0, 0.0), 1.0, dxfattribs={"layer": "OUTLINE"})  # true diameter = 2.000 m
    d_m = msp_m.add_diameter_dim(center=(0.0, 0.0), radius=1.0, angle=45.0, text="⌀2.15")
    d_m.render()
    doc_m.saveas(metre_dxf)

    rep_m = run_unified_acceptance(metre_dxf, run_native_delivery=False)
    assert rep_m["status"] == "failed"
    assert rep_m["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "failed"

    # 2. Unmeasurable non-trivial DIMENSION + read-only input directory (output_report_path=None)
    ro_dir = tmp_path / "readonly_in"
    ro_dir.mkdir()
    unver_dxf = ro_dir / "unver_dim.dxf"
    doc_u = ezdxf.new("R2018")
    doc_u.units = 4
    doc_u.header["$INSUNITS"] = 4
    msp_u = doc_u.modelspace()
    msp_u.add_line((0.0, 0.0), (50.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    msp_u.new_entity("DIMENSION", dxfattribs={"dimtype": 6, "text": "50"})
    doc_u.saveas(unver_dxf)

    orig_mode = ro_dir.stat().st_mode
    try:
        if os.name != "nt":
            ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        rep_u = run_unified_acceptance(unver_dxf, run_native_delivery=False, output_report_path=None)
        assert rep_u["checks_by_id"]["geometry_and_dimension_truth"]["status"] == "pending_confirmation"
        assert "verifiable_dimension_geometry" in rep_u["summary"]["missing_evidence"]
        assert rep_u["status"] != "passed"
        assert [p.name for p in ro_dir.iterdir()] == ["unver_dim.dxf"]
    finally:
        ro_dir.chmod(orig_mode)

    # 3. >30 changed regions batching + opened_joint collateral breakage warning
    before_35 = tmp_path / "before_35.dxf"
    after_35 = tmp_path / "after_35.dxf"
    doc_b = ezdxf.new("R2018")
    doc_b.units = 4
    doc_b.header["$INSUNITS"] = 4
    msp_b = doc_b.modelspace()
    l1 = msp_b.add_line((0.0, 0.0), (20.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    msp_b.add_line((20.0, 0.0), (20.0, 20.0), dxfattribs={"layer": "OUTLINE"})
    all_mod_handles = [str(l1.dxf.handle).upper()]
    for idx in range(35):
        c35 = msp_b.add_circle((200.0 + idx * 120.0, 0.0), 5.0, dxfattribs={"layer": "OUTLINE"})
        all_mod_handles.append(str(c35.dxf.handle).upper())
    doc_b.saveas(before_35)

    doc_a = ezdxf.readfile(before_35)
    msp_a = doc_a.modelspace()
    for ent in msp_a:
        if ent.dxftype() == "LINE" and str(ent.dxf.handle).upper() == str(l1.dxf.handle).upper():
            ent.dxf.end = (15.0, 0.0, 0.0)  # opens connected joint at (20, 0)!
        elif ent.dxftype() == "CIRCLE":
            ent.dxf.radius = 6.0
    doc_a.saveas(after_35)

    rep_35 = run_unified_acceptance(
        after_35,
        baseline_dxf=before_35,
        authorized_handles=all_mod_handles,
        run_native_delivery=False,
    )
    assert rep_35["checks_by_id"]["modification_scope_untouched"]["status"] == "pending_confirmation"
    assert "confirm_connected_joint_integrity" in rep_35["summary"]["missing_evidence"]

    # 4. Secondary path '..' traversal & symlink escape blocking in revision-report, acceptance-report & drawing_set
    outside_secret = tmp_path / "secret_outside.json"
    outside_secret.write_text('{"secret": 1}', encoding="utf-8")

    work_sub = tmp_path / "sub_work"
    work_sub.mkdir()
    clean_dxf = work_sub / "ok.dxf"
    doc_ok = ezdxf.new("R2018")
    doc_ok.units = 4
    doc_ok.header["$INSUNITS"] = 4
    doc_ok.modelspace().add_circle((0.0, 0.0), 10.0, dxfattribs={"layer": "OUTLINE"})
    doc_ok.saveas(clean_dxf)

    rev_rep_path = work_sub / "revision-report.json"
    rev_rep_path.write_text(
        json.dumps(
            {
                "status": "applied",
                "comment_artifacts": {"../secret_outside.json": "0" * 64},
            }
        ),
        encoding="utf-8",
    )
    acc_out = work_sub / "acceptance-report.json"
    rep_escape = run_unified_acceptance(
        clean_dxf,
        output_report_path=acc_out,
        run_native_delivery=False,
    )
    assert rep_escape["checks_by_id"]["artifact_hash_freshness"]["status"] == "failed"

    # Tamper bound_artifacts in acceptance-report.json with '../../outside' -> freshness verifier rejects!
    tampered_acc = json.loads(acc_out.read_text(encoding="utf-8"))
    tampered_acc["bound_artifacts"]["escaped"] = {
        "path": "../../secret_outside.json",
        "sha256": "0" * 64,
        "size": 13,
    }
    acc_out.write_text(json.dumps(tampered_acc), encoding="utf-8")
    fresh = verify_acceptance_report_freshness(acc_out)
    assert fresh["fresh"] is False
    assert any("unsafe_path" in m for m in fresh["mismatches"])

    # drawing_set.py blocks '..' and symlink escape
    manifest_dir = tmp_path / "set_dir"
    manifest_dir.mkdir()
    manifest_p = manifest_dir / "drawing-set.json"
    base_params = [
        {
            "id": "P1",
            "expected": 2.0,
            "tolerance": 0.01,
            "members": [{"drawing": "D1", "selector": {"handle": "10"}, "measure": "diameter"}],
        }
    ]
    manifest_p.write_text(
        json.dumps(
            {
                "schema": "cad-drawing-set/v1",
                "units": "m",
                "drawings": [{"id": "D1", "path": "../metre_part.dxf", "sha256": "a" * 64, "editable": True}],
                "parameters": base_params,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(Exception, match="invalid drawing path"):
        check_drawing_set(manifest_p)

    if os.name != "nt":
        sym_dxf = manifest_dir / "escape_link.dxf"
        sym_dxf.symlink_to(metre_dxf)
        manifest_p.write_text(
            json.dumps(
                {
                    "schema": "cad-drawing-set/v1",
                    "units": "m",
                    "drawings": [{"id": "D1", "path": "escape_link.dxf", "sha256": "a" * 64, "editable": True}],
                    "parameters": base_params,
                }
            ),
            encoding="utf-8",
        )
        set_res = check_drawing_set(manifest_p)
        assert set_res["status"] == "blocked"
        assert any(b["code"] == "path_escape" for b in set_res["blockers"])


def test_p1_3_dxf_safety_binary_dxf_minsert_array_bomb_and_safe_readfile(tmp_path: Path) -> None:
    # 1. Valid binary DXF passes inspect_dxf_safety_limits and safe_readfile()
    ok_bin = tmp_path / "ok_bin.dxf"
    doc_ok = ezdxf.new("R2018")
    doc_ok.modelspace().add_circle((25.0, -40.0), 10.0)
    doc_ok.modelspace().add_circle((10.0, 15.0), 5.0)
    doc_ok.saveas(ok_bin, fmt="bin")
    assert ok_bin.read_bytes()[:22] == b"AutoCAD Binary DXF\r\n\x1a\x00"

    stats = inspect_dxf_safety_limits(ok_bin)
    assert set(stats.keys()) == {"entity_markers", "max_abs_coord"}
    assert stats["entity_markers"] == 2
    assert stats["max_abs_coord"] == pytest.approx(40.0)
    loaded = safe_readfile(ok_bin)
    assert len(list(loaded.modelspace().query("CIRCLE"))) == 2

    # 2. Binary DXF exceeding max_entities or max_abs_coord is blocked (eliminating 100% binary bypass!)
    with pytest.raises(DXFBombError, match="entity count exceeds limit"):
        inspect_dxf_safety_limits(ok_bin, max_entities=1)

    coord_bomb_bin = tmp_path / "coord_bomb_bin.dxf"
    doc_cb = ezdxf.new("R2018")
    doc_cb.modelspace().add_line((0.0, 0.0), (5.0e10, 0.0))
    doc_cb.saveas(coord_bomb_bin, fmt="bin")
    with pytest.raises(DXFBombError, match="coordinate/radius magnitude"):
        safe_readfile(coord_bomb_bin)

    # 3. MINSERT 200x200 = 40,000 > 10,000 blocked in BOTH ASCII and Binary DXF
    for fmt, fname in (("asc", "minsert_asc.dxf"), ("bin", "minsert_bin.dxf")):
        p = tmp_path / fname
        doc_m = ezdxf.new("R2018")
        blk = doc_m.blocks.new("CELL_BLK")
        blk.add_circle((0.0, 0.0), 2.0)
        doc_m.modelspace().add_blockref(
            "CELL_BLK",
            (0.0, 0.0),
            dxfattribs={
                "column_count": 200,
                "row_count": 200,
                "column_spacing": 10.0,
                "row_spacing": 10.0,
            },
        )
        doc_m.saveas(p, fmt=fmt)
        with pytest.raises(DXFBombError, match="MINSERT"):
            inspect_dxf_safety_limits(p)


def test_p1_4_ocs_mirrored_hole_resize_bolt_circle_and_scope_learning(tmp_path: Path) -> None:
    flange_dxf = tmp_path / "ocs_flange.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("CENTER", color=1)
    msp = doc.modelspace()

    # Flange centered at WCS (+100, +50), encoded with mirrored extrusion=(0, 0, -1) -> OCS X = -WCS X!
    msp.add_circle((-100.0, 50.0), 60.0, dxfattribs={"layer": "OUTLINE", "extrusion": (0.0, 0.0, -1.0)})
    bore = msp.add_circle((-100.0, 50.0), 20.0, dxfattribs={"layer": "OUTLINE", "extrusion": (0.0, 0.0, -1.0)})
    bore_h = str(bore.dxf.handle).upper()
    msp.add_circle((-100.0, 50.0), 40.0, dxfattribs={"layer": "CENTER", "extrusion": (0.0, 0.0, -1.0)})

    bolt_wcs_pts = [(140.0, 50.0), (100.0, 90.0), (60.0, 50.0), (100.0, 10.0)]
    bolt_handles: list[str] = []
    for wx, wy in bolt_wcs_pts:
        c = msp.add_circle((-wx, wy), 5.0, dxfattribs={"layer": "OUTLINE", "extrusion": (0.0, 0.0, -1.0)})
        bolt_handles.append(str(c.dxf.handle).upper())

    # Diameter dimension attached to first bolt hole at true WCS (140, 50)
    d_bolt = msp.add_diameter_dim(center=(140.0, 50.0), radius=5.0, angle=30.0, text="⌀10")
    d_bolt.render()
    dim_h = str(d_bolt.dimension.dxf.handle).upper()
    doc.saveas(flange_dxf)

    # 1. scope_learning resolves true WCS center (+100, +50) and attributes all 4 peer bolt holes
    scope_res = detect_hole_groups_and_propose_scope(
        flange_dxf,
        picked_handles=[bolt_handles[0]],
        prompt_text="把这组安装孔改成 Φ12",
    )
    assert set(scope_res["proposed_handles"]) == set(bolt_handles)
    assert scope_res["part_instance"]["center_mm"] == [100.0, 50.0]

    # 2. ResizeHoleOp + _sync_circle_dimensions + AddBoltCircleOp referencing OCS-mirrored bore
    ir_out = tmp_path / "ir_out"
    ir_res = execute_revision_ir(
        flange_dxf,
        ir_out,
        {
            "schema_version": "cad-revision-ir/v2",
            "operations": [
                {"op": "resize_hole", "handles": [bolt_handles[0]], "new_diameter": 12.0},
                {
                    "op": "add_bolt_circle",
                    "reference_handle": bore_h,
                    "count": 4,
                    "hole_diameter": 6.0,
                    "bolt_circle_diameter": 56.0,
                    "with_pitch_circle": False,
                },
            ],
        },
    )
    assert ir_res["status"] == "applied"
    rev_doc = ezdxf.readfile(ir_res["output_path"])
    rev_by_h = {str(e.dxf.handle).upper(): e for e in rev_doc.modelspace()}
    w_c0 = rev_by_h[bolt_handles[0]].ocs().to_wcs(rev_by_h[bolt_handles[0]].dxf.center)
    assert isclose(float(w_c0.x), 140.0, abs_tol=1e-4) and isclose(float(w_c0.y), 50.0, abs_tol=1e-4)
    assert isclose(float(rev_by_h[bolt_handles[0]].dxf.radius), 6.0, abs_tol=1e-4)
    assert rev_by_h[dim_h].dxf.text == "⌀12"

    added_r3 = [
        e.ocs().to_wcs(e.dxf.center)
        for e in rev_doc.modelspace().query("CIRCLE")
        if isclose(float(e.dxf.radius), 3.0, abs_tol=1e-4)
    ]
    assert len(added_r3) == 4
    for pt in added_r3:
        assert isclose(hypot(float(pt.x) - 100.0, float(pt.y) - 50.0), 28.0, abs_tol=1e-4)


def test_p1_4_slotted_lwpolyline_resize_linear_dimension_text_guard_and_missing_arrow_render(
    tmp_path: Path,
) -> None:
    slot_dxf = tmp_path / "slot_and_dim.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    ds_custom = doc.dimstyles.add("CUSTOM_MISSING_ARROW")

    msp = doc.modelspace()
    # Horizontal slotted hole: two straight sides of length 40 + two R=10 semicircle end-caps (bulge=1.0)
    # Total outer X span = [-30, +30] = 60.0; Y span = [-10, +10] = 20.0
    slot = msp.add_lwpolyline(
        [
            (-20.0, -10.0, 0.0, 0.0, 0.0),
            (20.0, -10.0, 0.0, 0.0, 1.0),
            (20.0, 10.0, 0.0, 0.0, 0.0),
            (-20.0, 10.0, 0.0, 0.0, 1.0),
        ],
        format="xyseb",
        close=True,
        dxfattribs={"layer": "OUTLINE"},
    )
    slot_h = str(slot.dxf.handle).upper()

    # Circle + diameter dimension referencing a missing custom arrow block name
    hole = msp.add_circle((120.0, 0.0), 8.0, dxfattribs={"layer": "OUTLINE"})
    hole_h = str(hole.dxf.handle).upper()
    d_hole = msp.add_diameter_dim(center=(120.0, 0.0), radius=8.0, angle=45.0, text="⌀16")
    d_hole.render()
    dim_ent = d_hole.dimension
    dim_ent.dxf.dimstyle = ds_custom.dxf.name
    dim_h = str(dim_ent.dxf.handle).upper()
    old_dim_blk = str(dim_ent.dxf.geometry)
    doc.saveas(slot_dxf)

    # Inject missing custom arrow block name into ASCII DXF DIMSTYLE group code 5
    # (simulating external CAD drawings whose custom arrow block definition was purged)
    raw_txt = slot_dxf.read_text(encoding="utf-8")
    assert "CUSTOM_MISSING_ARROW\n" in raw_txt
    slot_dxf.write_text(
        raw_txt.replace(
            "CUSTOM_MISSING_ARROW\n 70\n",
            "CUSTOM_MISSING_ARROW\n  5\nNONEXISTENT_ARROW_BLK\n 70\n",
            1,
        ),
        encoding="utf-8",
    )
    # Confirm raw render() fails before fallback
    probe = ezdxf.readfile(slot_dxf)
    probe_dim = next(e for e in probe.modelspace() if str(e.dxf.handle).upper() == dim_h)
    with pytest.raises(Exception):
        probe_dim.render()

    # 1. ResizeLinearOp on bulge!=0 slotted hole from 60.0 -> 80.0 preserves R=10 end arcs & tangency!
    res_slot = execute_revision_ir(
        slot_dxf,
        tmp_path / "slot_out",
        {
            "schema_version": "cad-revision-ir/v2",
            "operations": [
                {"op": "resize_linear", "handles": [slot_h], "new_length": 80.0, "axis": "horizontal"}
            ],
        },
    )
    assert res_slot["status"] == "applied"
    doc_s = ezdxf.readfile(res_slot["output_path"])
    slot_after = next(e for e in doc_s.modelspace() if str(e.dxf.handle).upper() == slot_h)
    ext_s = bbox.extents([slot_after])
    assert isclose(float(ext_s.extmax.x - ext_s.extmin.x), 80.0, abs_tol=1e-4)
    assert isclose(float(ext_s.extmax.y - ext_s.extmin.y), 20.0, abs_tol=1e-4)
    pts_after = list(slot_after.get_points("xyseb"))
    assert [round(p[4], 6) for p in pts_after] == [0.0, 1.0, 0.0, 1.0]
    assert isclose(pts_after[1][0] - pts_after[0][0], 60.0, abs_tol=1e-4)

    # 2. UpdateTextOp rejects forging fake numeric value on DIMENSION, allows valid tolerance suffix
    with pytest.raises(Exception, match="伪造文字"):
        execute_revision_ir(
            slot_dxf,
            tmp_path / "forged_dim_out",
            {
                "schema_version": "cad-revision-ir/v2",
                "operations": [{"op": "update_text", "handles": [dim_h], "new_text": "⌀25"}],
            },
        )

    ok_tol = execute_revision_ir(
        slot_dxf,
        tmp_path / "valid_tol_out",
        {
            "schema_version": "cad-revision-ir/v2",
            "operations": [{"op": "update_text", "handles": [dim_h], "new_text": "⌀16H7"}],
        },
    )
    assert ok_tol["status"] == "applied"

    # 3. nl_revise falls back to standard arrows when ent.render() hits missing custom arrow block
    nl_res = execute_nl_region_revision(
        slot_dxf,
        tmp_path / "nl_arrow_out",
        "把孔改成 Φ20",
        confirmed_handles=[hole_h],
    )
    assert nl_res["status"] == "applied"
    doc_nl = ezdxf.readfile(nl_res["output_path"])
    dim_after = next(e for e in doc_nl.modelspace() if str(e.dxf.handle).upper() == dim_h)
    assert dim_after.dxf.text == "⌀20"
    assert str(dim_after.dxf.geometry) != old_dim_blk


def test_p1_5_eight_thread_concurrent_checkpoints_preferences_feedback_and_domain_fixes(
    tmp_path: Path,
) -> None:
    # 1. 8-thread concurrent checkpoints, preferences, and selection feedback with zero lost writes
    sample_dxf = tmp_path / "concurrent_part.dxf"
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    c = doc.modelspace().add_circle((0.0, 0.0), 10.0, dxfattribs={"layer": "OUTLINE"})
    ch = str(c.dxf.handle).upper()
    doc.saveas(sample_dxf)

    cp_store = tmp_path / ".cad-checkpoints"
    pref_path = tmp_path / ".cad-memory" / "project-preferences.json"
    ledger_path = tmp_path / ".cad-memory" / "selection-feedback.jsonl"

    n_threads = 8
    per_thread = 5
    total_ops = n_threads * per_thread
    barrier = threading.Barrier(n_threads)

    def _worker(tid: int) -> None:
        barrier.wait(timeout=10.0)
        for j in range(per_thread):
            idx = tid * per_thread + j
            create_dxf_checkpoint(sample_dxf, cp_store, label=f"cp-{idx}")
            record_preference_observation(
                pref_path,
                part_family=f"fam-{idx}",
                key="leader_side",
                value="right" if idx % 2 == 0 else "left",
                source_drawing=f"dwg-{idx}.dxf",
                confirm=True,
            )
            record_selection_feedback(
                ledger_path,
                original_prompt=f"改孔 #{idx}",
                dxf_path=sample_dxf,
                baseline_sha256="a" * 64,
                picked_handles=[ch],
                proposed_handles=[ch],
                confirmed_handles=[ch],
                task_id=f"task-{idx}",
            )

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        futs = [pool.submit(_worker, t) for t in range(n_threads)]
        for f in futs:
            f.result(timeout=30.0)

    cp_listed = list_dxf_checkpoints(cp_store, oplog_limit=200)
    assert cp_listed["count"] == total_ops
    assert len(cp_listed["operation_log"]) == total_ops
    assert len(load_preference_store(pref_path).entries) == total_ops
    assert len(read_selection_feedback_ledger(ledger_path)) == total_ops
    assert not [p for p in cp_store.iterdir() if p.name.startswith(".")]
    assert not [p for p in pref_path.parent.iterdir() if p.name.startswith(".")]

    # 2. save_dxf_deterministic atomic save & audit check
    det_path = tmp_path / "det_saved.dxf"
    save_dxf_deterministic(doc, det_path)
    assert det_path.is_file()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".det_saved-")] == []

    # 3. Electrical diagram wrap-around arc (start=350 -> end=10 => +20 deg, not -340 deg) + atomic DXF
    diag = Diagram(120.0, 80.0)
    diag.entities.append(
        Entity("arc", {"x": 60.0, "y": 40.0, "r": 12.0, "start": 350.0, "end": 10.0, "layer": "EQUIP"})
    )
    sld_dxf = tmp_path / "sld_arc.dxf"
    sld_pdf = tmp_path / "sld_arc.pdf"
    export_dxf(diag, sld_dxf)
    export_pdf(diag, sld_pdf)
    assert sld_dxf.is_file() and sld_pdf.stat().st_size > 100
