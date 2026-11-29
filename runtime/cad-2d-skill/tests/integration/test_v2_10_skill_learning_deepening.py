"""Integration & acceptance tests for deepening CAD Skill learning capabilities:

1. Feedback scope separation ('这张' single-drawing vs '以后/本项目' project habit) & SHA-256 sample deduplication on rename;
2. Explicit per-task style overrides (`hole_callout_style`, `leader_side`) + transparent `preference_resolution` attribution;
3. Transferable revision experience ('合并孔组标注后残留重复尺寸'): error detection on reopened DXF, dual-drawing verification on a distinct flange (different hole count, diameter & handles), promotion, and automatic reuse;
4. Paired out-of-sample evaluation (`memory_off` vs `memory_on`) + 3-step sequential delivery acceptance (`teach -> unseen flange -> single-sheet override -> resume project habit`).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import ezdxf
from fastapi.testclient import TestClient

from cad_skill_core.benchmark.learning_eval import (
    run_paired_preference_evaluation,
    run_three_step_delivery_acceptance,
)
from cad_skill_core.benchmark.regression_flywheel import (
    query_similar_regression_cases,
    record_regression_case,
    verify_and_promote_regression_case,
)
from cad_skill_core.cli import main as cli_main
from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import verify_revision_post_conditions
from cad_skill_core.standards.preference_memory import (
    classify_feedback_scope,
    default_preference_memory_path,
    learn_preferences_from_sample_dxf,
    load_preference_store,
    teach_preferences_from_text,
    teach_preferences_with_scope_report,
)
from cad_skill_core.mcp.registry import TOOLS


def _make_flange_dxf_with_separate_pcd(
    path: Path,
    *,
    outer_dia: float,
    pcd: float,
    hole_count: int,
    hole_dia: float,
    leader_on_right: bool = True,
) -> dict[str, str]:
    """Create a realistic flange DXF with bolt-hole array, CENTER pitch circle, hole dim & standalone PCD dim."""
    from math import cos, pi, sin

    doc = ezdxf.new("R2010")
    doc.units = 4
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("CENTER", color=1)
    doc.layers.add("DIM", color=3)
    msp = doc.modelspace()

    cx, cy = 120.0, 120.0
    msp.add_circle((cx, cy), outer_dia / 2.0, dxfattribs={"layer": "OUTLINE"})
    pc = msp.add_circle((cx, cy), pcd / 2.0, dxfattribs={"layer": "CENTER"})

    r_pcd = pcd / 2.0
    hole_handles: list[str] = []
    for k in range(hole_count):
        ang = 2.0 * pi * k / hole_count
        hx, hy = cx + r_pcd * cos(ang), cy + r_pcd * sin(ang)
        hc = msp.add_circle((hx, hy), hole_dia / 2.0, dxfattribs={"layer": "OUTLINE"})
        hole_handles.append(str(hc.dxf.handle).upper())

    dim_hole = msp.add_diameter_dim(
        center=(cx, cy),
        radius=outer_dia / 2.0,
        angle=25.0 if leader_on_right else 155.0,
        text=f"{hole_count}×⌀{hole_dia:g}",
        dxfattribs={"layer": "DIM"},
    )
    dim_hole.render()
    dim_hole.dimension.dxf.text_midpoint = (
        (cx + outer_dia * 0.65, cy + 20.0, 0.0)
        if leader_on_right
        else (cx - outer_dia * 0.65, cy + 20.0, 0.0)
    )

    dim_pcd = msp.add_diameter_dim(
        center=(cx, cy),
        radius=r_pcd,
        angle=-35.0 if leader_on_right else -145.0,
        text=f"⌀{pcd:g}",
        dxfattribs={"layer": "DIM"},
    )
    dim_pcd.render()
    dim_pcd.dimension.dxf.text_midpoint = (
        (cx + r_pcd * 0.85, cy - 18.0, 0.0)
        if leader_on_right
        else (cx - r_pcd * 0.85, cy - 18.0, 0.0)
    )

    msp.add_text("连接法兰", dxfattribs={"layer": "OUTLINE", "height": 3.5}).set_placement((cx - 10.0, 20.0))
    doc.saveas(path)
    return {
        "pitch_circle_handle": str(pc.dxf.handle).upper(),
        "hole_dim_handle": str(dim_hole.dimension.dxf.handle).upper(),
        "pcd_dim_handle": str(dim_pcd.dimension.dxf.handle).upper(),
        "first_hole_handle": hole_handles[0],
    }


def test_feedback_scope_separation_and_sample_sha256_deduplication(tmp_path: Path) -> None:
    """1. '这张法兰的引线改到左边' revises current DXF without writing project memory;
    2. '以后这个项目的法兰，引线统一放右边' confirms project memory, while bare '改成' stays candidate;
    3. Renaming/copying the exact same sample DXF counts as 1 evidence item (never falsely auto-confirming).
    """
    ws = tmp_path / "scope_ws"
    ws.mkdir()
    mem_path = default_preference_memory_path(ws)

    # Row 1: Single-drawing utterance -> ephemeral only, zero project-memory mutation
    assert classify_feedback_scope("这张法兰的引线改到左边。")["scope"] == "single_drawing"
    rep_single = teach_preferences_with_scope_report(mem_path, "这张法兰的引线改到左边。")
    assert rep_single["scope"] == "single_drawing"
    assert rep_single["persisted_to_project_memory"] is False
    assert rep_single["entries"] == []
    assert rep_single["ephemeral_overrides"][0]["key"] == "leader_side"
    assert rep_single["ephemeral_overrides"][0]["value"] == "left"
    assert not mem_path.exists()

    # Execute single-drawing leader revision on an actual flange DXF -> verified on reopened DXF, memory still untouched!
    cur_flange = ws / "current_flange.dxf"
    _make_flange_dxf_with_separate_pcd(
        cur_flange, outer_dia=140.0, pcd=100.0, hole_count=6, hole_dia=12.0, leader_on_right=True
    )
    rev_res = execute_nl_region_revision(cur_flange, ws / "rev_left", "这张法兰的引线改到左边。")
    assert rev_res["status"] == "applied"
    assert rev_res["action"] == "reposition_leader_side"
    assert rev_res["feedback_scope"] == "single_drawing"
    assert rev_res["verification"]["passed"] is True
    assert not mem_path.exists()

    # Bare "改成" without "以后/统一/本项目" must NOT auto-confirm as project-wide rule
    cand_entries = teach_preferences_from_text(mem_path, "法兰引线改到左边")
    assert len(cand_entries) == 1
    assert cand_entries[0].status == "candidate"

    # Row 2: Project-wide utterance -> confirmed in project memory
    proj_entries = teach_preferences_from_text(mem_path, "以后这个项目的法兰，引线统一放右边。")
    assert any(e.key == "leader_side" and e.value == "right" and e.status == "confirmed" for e in proj_entries)

    # Row 3: Sample DXF rename deduplication by SHA-256
    mem_sample = ws / ".cad-memory" / "sample-dedup-prefs.json"
    sample_orig = ws / "FLG-SAMPLE-ORIG.dxf"
    _make_flange_dxf_with_separate_pcd(
        sample_orig, outer_dia=150.0, pcd=110.0, hole_count=6, hole_dia=12.0, leader_on_right=True
    )
    sample_renamed = ws / "FLG-SAMPLE-RENAMED-COPY.dxf"
    shutil.copy2(sample_orig, sample_renamed)

    learn_preferences_from_sample_dxf(sample_orig, mem_sample)
    learn_preferences_from_sample_dxf(sample_renamed, mem_sample)
    dedup_store = load_preference_store(mem_sample)
    by_key = {e.key: e for e in dedup_store.entries}
    assert by_key["hole_callout_style"].occurrences == 1
    assert by_key["hole_callout_style"].status == "candidate"
    assert len(by_key["hole_callout_style"].evidence) == 1


def test_revision_experience_transfer_merge_hole_callout_and_dual_drawing_promotion(tmp_path: Path) -> None:
    """Record '合并孔组标注后残留重复尺寸', verify check catches faulty DXF, promote via a distinct flange, and reuse."""
    ws = tmp_path / "exp_ws"
    vault = ws / ".cad-memory" / "regressions"
    ws.mkdir()

    # Original case baseline: 6×⌀10 on ⌀90 PCD
    orig_dxf = ws / "flange_6x10_pcd90.dxf"
    orig_handles = _make_flange_dxf_with_separate_pcd(
        orig_dxf, outer_dia=130.0, pcd=90.0, hole_count=6, hole_dia=10.0
    )

    # Simulate the historical bug: hole callout merged to "6×⌀10 均布于⌀90", but standalone "⌀90" DIMENSION left behind!
    faulty_dxf = ws / "faulty_leftover_pcd.dxf"
    faulty_doc = ezdxf.readfile(orig_dxf)
    for ent in faulty_doc.modelspace():
        if str(ent.dxf.handle).upper() == orig_handles["hole_dim_handle"]:
            ent.dxf.text = "6×⌀10 均布于⌀90"
            ent.render()
    faulty_doc.saveas(faulty_dxf)

    portable_checks = [
        {"check": "no_duplicate_pcd_dimension"},
        {"check": "pitch_circle_geometry_preserved"},
    ]
    bad_ver = verify_revision_post_conditions(orig_dxf, faulty_dxf, portable_checks)
    assert bad_ver["passed"] is False
    assert any(not it["passed"] and it["check"] == "no_duplicate_pcd_dimension" for it in bad_ver["items"])

    # Also verify PitchCircleGeometryPreservedCheck catches accidental deletion of CENTER pitch circle!
    missing_pc_dxf = ws / "faulty_missing_pitch_circle.dxf"
    missing_pc_doc = ezdxf.readfile(orig_dxf)
    for ent in list(missing_pc_doc.modelspace()):
        eh = str(ent.dxf.handle).upper()
        if eh == orig_handles["hole_dim_handle"]:
            ent.dxf.text = "6×⌀10 均布于⌀90"
        elif eh in {orig_handles["pcd_dim_handle"], orig_handles["pitch_circle_handle"]}:
            missing_pc_doc.modelspace().delete_entity(ent)
    missing_pc_doc.saveas(missing_pc_dxf)
    bad_pc_ver = verify_revision_post_conditions(orig_dxf, missing_pc_dxf, portable_checks)
    assert bad_pc_ver["passed"] is False
    assert any(not it["passed"] and it["check"] == "pitch_circle_geometry_preserved" for it in bad_pc_ver["items"])

    # Record the corrected experience into the regression vault
    rec = record_regression_case(
        vault,
        case_id="flange-merge-hole-callout-no-dup-pcd",
        title="合并孔组标注后清理残留独立节圆尺寸并保留节圆几何",
        source_dxf_path=orig_dxf,
        faulty_dxf_path=faulty_dxf,
        prompt="把孔组改成合并标注",
        part_family="flange",
        operation_type="merge_hole_pcd_callout",
        error_condition="孔组改成合并标注后，旧的独立节圆直径 DIMENSION 仍残留在图上或节圆 CENTER 圆被误删",
        remediation_step="将孔组标注更新为 N×⌀d 均布于⌀PCD，同时仅删除关联节圆的独立 DIMENSION，保留 CENTER 节圆圆",
        transferable_checks=portable_checks,
    )
    assert rec["promotion_status"] == "recorded"

    # Attempting to promote using the SAME baseline DXF must be rejected!
    same_prom = verify_and_promote_regression_case(rec["case_dir"], transfer_dxf_path=orig_dxf)
    assert same_prom["promoted"] is False

    # Build a distinct transfer flange DXF: 8×⌀14 on ⌀130 PCD (with extra entities so handles also differ!)
    transfer_dxf = ws / "flange_8x14_pcd130.dxf"
    _make_flange_dxf_with_separate_pcd(
        transfer_dxf, outer_dia=180.0, pcd=130.0, hole_count=8, hole_dia=14.0
    )

    prom = verify_and_promote_regression_case(rec["case_dir"], transfer_dxf_path=transfer_dxf)
    assert prom["promoted"] is True
    assert prom["promotion_status"] == "promoted"
    assert prom["original_replay"]["faulty_caught"] is True
    assert prom["transfer_verification"]["baseline_bolt_circle"]["count"] == 6
    assert prom["transfer_verification"]["transfer_bolt_circle"]["count"] == 8

    # Query promoted cases for (flange, merge_hole_pcd_callout)
    promoted_cases = query_similar_regression_cases(
        vault, part_family="flange", operation_type="merge_hole_pcd_callout", promoted_only=True
    )
    assert len(promoted_cases) == 1
    assert promoted_cases[0]["case_id"] == "flange-merge-hole-callout-no-dup-pcd"

    # Now revise a THIRD unseen flange (10×⌀12 on ⌀150 PCD) inside `ws` -> promoted experience checks auto-attach!
    third_dxf = ws / "flange_10x12_pcd150.dxf"
    _make_flange_dxf_with_separate_pcd(
        third_dxf, outer_dia=196.0, pcd=150.0, hole_count=10, hole_dia=12.0
    )
    third_res = execute_nl_region_revision(third_dxf, ws / "out_third", "把孔组改成合并标注")
    assert third_res["status"] == "applied"
    assert len(third_res["applied_experience_checks"]) == 2
    reopened_third = ezdxf.readfile(third_res["output_path"])
    dim_txts = [
        str(e.dxf.get("text", "")).strip()
        for e in reopened_third.modelspace()
        if e.dxftype() == "DIMENSION"
    ]
    assert "10×⌀12 均布于⌀150" in dim_txts
    assert "⌀150" not in dim_txts


def test_three_step_sequential_acceptance_and_paired_evaluation(tmp_path: Path) -> None:
    """Verify the 3-step sequential acceptance standard and paired out-of-sample evaluation via Python, CLI & MCP."""
    seq = run_three_step_delivery_acceptance(tmp_path / "seq_accept")
    assert seq["passed"] is True, seq
    s1, s2, s3 = seq["steps"]
    assert s1["measured_dxf"]["hole_callout_style"] == "count_x_dia_separate_pcd"
    assert s1["measured_dxf"]["hole_count"] == 8 and s1["measured_dxf"]["hole_diameter_mm"] == 14.0
    assert s1["preference_resolution"]["applied_preferences"]

    assert s2["measured_dxf"]["hole_callout_style"] == "combined_with_pcd"
    assert s2["measured_dxf"]["hole_count"] == 6 and s2["measured_dxf"]["hole_diameter_mm"] == 12.0
    assert any(
        o["key"] == "hole_callout_style" and o["task_value"] == "combined_with_pcd"
        for o in s2["preference_resolution"]["overridden_preferences"]
    )

    assert s3["measured_dxf"]["hole_callout_style"] == "count_x_dia_separate_pcd"
    assert s3["measured_dxf"]["hole_count"] == 10 and s3["measured_dxf"]["hole_diameter_mm"] == 16.0

    # Paired evaluation (`memory_off` vs `memory_on`) on unseen drawings
    paired = run_paired_preference_evaluation(tmp_path / "paired_eval")
    assert paired["passed"] is True, paired
    assert paired["corrections_without_memory"] == 4
    assert paired["corrections_with_memory"] == 0
    assert paired["corrections_saved"] == 4
    assert paired["checks"] == {
        "same_project_reused": True,
        "single_drawing_exception_honored": True,
        "other_project_isolated": True,
        "geometry_parameters_exact": True,
    }

    # Verify CLI `preferences teach` scope report + MCP full tool contract & new actions
    cli_mem = tmp_path / "cli_ws" / ".cad-memory" / "project-preferences.json"
    assert cli_main(["preferences", "teach", "--memory", str(cli_mem), "--text", "这张法兰的引线改到左边。", "--json"]) == 0
    assert not cli_mem.exists()

    mcp_ws = tmp_path / "mcp_ws"
    mcp_ws.mkdir()
    app = create_mcp_http_app(mcp_ws)
    with TestClient(app) as client:
        tools_resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).json()
        assert len(tools_resp["result"]["tools"]) == len(TOOLS)

        r_ephem = client.post(
            "/api/v1/preferences",
            json={"action": "teach", "instruction_text": "这张合并标注。"},
        )
        assert r_ephem.status_code == 200
        assert r_ephem.json()["scope"] == "single_drawing"
        assert r_ephem.json()["persisted_to_project_memory"] is False
