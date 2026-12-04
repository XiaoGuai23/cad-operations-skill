"""Paired Out-of-Sample Preference & Revision Learning Evaluation (`cad-learning-eval/v1`).

Evaluates whether learned CAD preferences genuinely reduce rework without over-generalizing,
strictly measuring reopened `.dxf` files on disk (`ezdxf.readfile`) rather than in-memory specs:
1. Same-project unseen parts reuse confirmed habits (`hole_callout_style`, `leader_side`);
2. Single-drawing exceptions (`这张合并标注`, `这张引线改到左边`) override project habits for that sheet only;
3. Other projects remain completely unaffected (`other_project_isolated`);
4. Part geometry (`hole_count`, `hole_diameter`, `bolt_circle_diameter`) matches the current brief 100%;
5. Sequential 3-task acceptance (`teach -> unseen flange -> temporary override -> resume habit`).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from math import hypot, isclose
from pathlib import Path
import re
from typing import Any, Literal

import ezdxf

from cad_skill_core.documents.spec_compiler import compile_spec_from_files
from cad_skill_core.pipeline import PipelineOptions, run_task
from cad_skill_core.revision.post_verify import (
    _cluster_outline_x_centers,
    _verify_no_duplicate_pcd_dimension,
    detect_bolt_circle_summary_mm,
)
from cad_skill_core.standards.preference_memory import (
    default_preference_memory_path,
    load_preference_store,
    teach_preferences_from_text,
)


@dataclass(frozen=True, slots=True)
class PairedFlangeEvalCase:
    case_id: str
    project_slot: Literal["project_a", "project_b"]
    category: Literal["same_project_reuse", "single_drawing_exception", "other_project_isolation"]
    brief_markdown: str
    expected_hole_count: int
    expected_hole_diameter_mm: float
    expected_pcd_mm: float
    expected_callout_style: Literal["combined_with_pcd", "count_x_dia_separate_pcd"]
    expected_leader_side: Literal["left", "right"]


def inspect_reopened_flange_dxf(dxf_path: Path | str, *, scale_str: str = "1:1") -> dict[str, Any]:
    """Reopen a generated mechanical flange `.dxf` and measure physical geometry, callout style, and leader side."""
    p = Path(dxf_path).expanduser().resolve(strict=True)
    doc = ezdxf.readfile(p)
    msp = doc.modelspace()
    ents = [e for e in msp if e.is_alive]

    num_s, den_s = (scale_str.split(":", 1) if ":" in scale_str else ("1", "1"))
    sheet_scale = float(num_s) / float(den_s)
    inv_scale = (1.0 / sheet_scale) if sheet_scale > 1e-9 else 1.0

    bolt = detect_bolt_circle_summary_mm(ents, scale_mm=inv_scale)
    no_dup_ok, no_dup_detail = _verify_no_duplicate_pcd_dimension(ents, scale_mm=1.0, tol_mm=0.30)

    dim_labels: list[str] = []
    for ent in ents:
        if ent.dxftype() == "DIMENSION":
            t = str(ent.dxf.get("text", "")).strip()
            if t and t != "<>":
                dim_labels.append(t)

    combined_re = re.compile(
        r"(?P<cnt>\d+)\s*[×xX*-]\s*[⌀∅ØøΦφ]?\s*(?P<hd>\d+(?:\.\d+)?)"
        r".*?(?:均布于?|PCD|BCD|节圆)\s*[⌀∅ØøΦφ]?\s*(?P<pcd>\d+(?:\.\d+)?)",
        re.IGNORECASE,
    )
    separate_hole_re = re.compile(r"^(?P<cnt>\d+)\s*[×xX*-]\s*[⌀∅ØøΦφ]\s*(?P<hd>\d+(?:\.\d+)?)")

    callout_style: str = "unknown"
    callout_cnt: int | None = None
    callout_hd: float | None = None
    callout_pcd: float | None = None

    for lbl in dim_labels:
        m_c = combined_re.search(lbl)
        if m_c:
            callout_style = "combined_with_pcd"
            callout_cnt = int(m_c.group("cnt"))
            callout_hd = float(m_c.group("hd"))
            callout_pcd = float(m_c.group("pcd"))
            break
    if callout_style == "unknown":
        for lbl in dim_labels:
            m_s = separate_hole_re.match(lbl)
            if m_s:
                callout_cnt = int(m_s.group("cnt"))
                callout_hd = float(m_s.group("hd"))
                # Verify separate PCD dimension exists on the sheet
                if bolt is not None and any(
                    lbl2 != lbl and re.fullmatch(rf"[⌀∅ØøΦφ]?\s*{bolt['pcd_mm']:g}", lbl2.strip())
                    for lbl2 in dim_labels
                ):
                    callout_style = "count_x_dia_separate_pcd"
                    callout_pcd = bolt["pcd_mm"]
                break

    # Measure leader & datum side on the reopened DXF relative to each view's OUTLINE X-center
    cxs = _cluster_outline_x_centers(ents)
    side_votes: list[str] = []
    hole_callout_side: str | None = None

    for ent in ents:
        dt = ent.dxftype()
        if dt == "DIMENSION" and (int(ent.dxf.get("dimtype", 0)) & 7) in {3, 4} and ent.dxf.hasattr("text_midpoint") and cxs:
            raw_t = str(ent.dxf.get("text", "")).strip()
            lx = float(ent.dxf.text_midpoint.x)
            anchor_x = lx
            if ent.dxf.hasattr("defpoint") and ent.dxf.hasattr("defpoint4"):
                anchor_x = 0.5 * (float(ent.dxf.defpoint.x) + float(ent.dxf.defpoint4.x))
            # Match against the cluster of the bolt-circle center if available for hole callouts
            if "×" in raw_t and bolt is not None:
                rcx = bolt["center_mm"][0] * sheet_scale
                hole_callout_side = "right" if anchor_x >= rcx else "left"
                side_votes.append(hole_callout_side)
            else:
                rcx = min(cxs, key=lambda c: abs(anchor_x - c))
                if abs(lx - rcx) > 1.5:
                    side_votes.append("right" if lx >= rcx else "left")
        elif dt == "TEXT" and str(ent.dxf.get("text", "")).strip() in {"A", "B"} and str(ent.dxf.get("layer", "")).upper() in {"DIM", "TEXT"} and cxs:
            # Datum boxed letter [A] placed on left or right of front/left view outline
            ins = ent.get_placement()[1] or ent.dxf.insert
            tx = float(ins.x)
            rcx = min(cxs, key=lambda c: abs(tx - c))
            side_votes.append("right" if tx >= rcx else "left")

    right_v = sum(1 for v in side_votes if v == "right")
    left_v = sum(1 for v in side_votes if v == "left")
    detected_side = "right" if right_v > left_v else ("left" if left_v > right_v else (hole_callout_side or "left"))

    has_pitch_circle = bool(
        bolt is not None
        and any(
            e.dxftype() == "CIRCLE"
            and str(e.dxf.get("layer", "")).upper() == "CENTER"
            and isclose(2.0 * float(e.dxf.radius) * inv_scale, bolt["pcd_mm"], abs_tol=0.25)
            for e in ents
        )
    )

    return {
        "dxf_path": str(p),
        "hole_count": bolt["count"] if bolt else 0,
        "hole_diameter_mm": bolt["hole_diameter_mm"] if bolt else 0.0,
        "pcd_mm": bolt["pcd_mm"] if bolt else 0.0,
        "has_pitch_circle_geometry": has_pitch_circle,
        "no_duplicate_pcd_dim": no_dup_ok,
        "no_duplicate_detail": no_dup_detail,
        "hole_callout_style": callout_style,
        "callout_count": callout_cnt,
        "callout_hole_diameter_mm": callout_hd,
        "callout_pcd_mm": callout_pcd,
        "leader_side": detected_side,
        "hole_callout_side": hole_callout_side,
        "dimension_labels": dim_labels,
    }


def _count_needed_corrections(measured: dict[str, Any], case: PairedFlangeEvalCase) -> tuple[int, list[str]]:
    reasons: list[str] = []
    if measured["hole_callout_style"] != case.expected_callout_style:
        reasons.append(
            f"hole_callout_style: got {measured['hole_callout_style']!r}, expected {case.expected_callout_style!r}"
        )
    if measured["leader_side"] != case.expected_leader_side:
        reasons.append(
            f"leader_side: got {measured['leader_side']!r}, expected {case.expected_leader_side!r}"
        )
    if not measured["no_duplicate_pcd_dim"]:
        reasons.append(f"duplicate_pcd_dim: {measured['no_duplicate_detail']}")
    if not measured["has_pitch_circle_geometry"]:
        reasons.append("missing_pitch_circle_geometry")
    return len(reasons), reasons


def _geometry_exact_match(measured: dict[str, Any], case: PairedFlangeEvalCase) -> bool:
    return bool(
        measured["hole_count"] == case.expected_hole_count
        and isclose(measured["hole_diameter_mm"], case.expected_hole_diameter_mm, abs_tol=0.15)
        and isclose(measured["pcd_mm"], case.expected_pcd_mm, abs_tol=0.15)
        and measured["callout_count"] == case.expected_hole_count
        and measured["callout_hole_diameter_mm"] is not None
        and isclose(measured["callout_hole_diameter_mm"], case.expected_hole_diameter_mm, abs_tol=0.15)
        and measured["callout_pcd_mm"] is not None
        and isclose(measured["callout_pcd_mm"], case.expected_pcd_mm, abs_tol=0.15)
    )


def default_paired_flange_cases() -> list[PairedFlangeEvalCase]:
    return [
        PairedFlangeEvalCase(
            case_id="proj-a-unseen-flange-01",
            project_slot="project_a",
            category="same_project_reuse",
            brief_markdown=(
                "# 泵体出口法兰\n图号：PA-FLG-101\n材料：45钢\n"
                "外径：160 mm\n内径：64 mm\n厚度：20 mm\n节圆：122 mm\n螺栓孔：8×Φ14\n"
            ),
            expected_hole_count=8,
            expected_hole_diameter_mm=14.0,
            expected_pcd_mm=122.0,
            expected_callout_style="combined_with_pcd",
            expected_leader_side="left",
        ),
        PairedFlangeEvalCase(
            case_id="proj-a-unseen-flange-02",
            project_slot="project_a",
            category="same_project_reuse",
            brief_markdown=(
                "# 减速机连接法兰\n图号：PA-FLG-102\n材料：Q345B\n"
                "外径：200 mm\n内径：84 mm\n厚度：24 mm\n节圆：156 mm\n螺栓孔：10×Φ16\n"
            ),
            expected_hole_count=10,
            expected_hole_diameter_mm=16.0,
            expected_pcd_mm=156.0,
            expected_callout_style="combined_with_pcd",
            expected_leader_side="left",
        ),
        PairedFlangeEvalCase(
            case_id="proj-a-single-sheet-exception-03",
            project_slot="project_a",
            category="single_drawing_exception",
            brief_markdown=(
                "# 检修口过渡法兰\n图号：PA-FLG-103\n材料：304不锈钢\n"
                "外径：152 mm\n内径：56 mm\n厚度：18 mm\n节圆：112 mm\n螺栓孔：6×Φ12\n"
                "这张孔组分开标节圆，这张法兰的引线改到右边。\n"
            ),
            expected_hole_count=6,
            expected_hole_diameter_mm=12.0,
            expected_pcd_mm=112.0,
            expected_callout_style="count_x_dia_separate_pcd",
            expected_leader_side="right",
        ),
        PairedFlangeEvalCase(
            case_id="proj-b-isolated-flange-04",
            project_slot="project_b",
            category="other_project_isolation",
            brief_markdown=(
                "# 异项目标准法兰\n图号：PB-FLG-201\n材料：45钢\n"
                "外径：148 mm\n内径：52 mm\n厚度：18 mm\n节圆：106 mm\n螺栓孔：6×Φ12\n"
            ),
            expected_hole_count=6,
            expected_hole_diameter_mm=12.0,
            expected_pcd_mm=106.0,
            expected_callout_style="count_x_dia_separate_pcd",
            expected_leader_side="right",
        ),
    ]


def run_paired_preference_evaluation(
    workspace_dir: Path | str,
    *,
    teaching_instruction: str = "以后这个项目的法兰，孔组采用合并标注，引线统一放左边。",
    cases: list[PairedFlangeEvalCase] | None = None,
) -> dict[str, Any]:
    """Run paired (`memory_off` vs `memory_on`) out-of-sample evaluation on reopened `.dxf` outputs."""
    ws = Path(workspace_dir).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    eval_cases = cases if cases is not None else default_paired_flange_cases()

    proj_a_mem = default_preference_memory_path(ws / "project_a")
    proj_b_mem = default_preference_memory_path(ws / "project_b")
    teach_preferences_from_text(proj_a_mem, teaching_instruction, part_family="flange")
    store_before_batch = load_preference_store(proj_a_mem).model_dump(mode="json")

    corrections_off = 0
    corrections_on = 0
    case_reports: list[dict[str, Any]] = []

    for case in eval_cases:
        mem_for_on = proj_a_mem if case.project_slot == "project_a" else proj_b_mem
        pair_results: dict[str, Any] = {}
        for mode_name, mem_arg in (("memory_off", None), ("memory_on", mem_for_on)):
            t_dir = ws / mode_name / case.case_id
            (t_dir / "input").mkdir(parents=True, exist_ok=True)
            (t_dir / "work").mkdir(parents=True, exist_ok=True)
            brief_file = t_dir / "input" / "brief.md"
            brief_file.write_text(case.brief_markdown, encoding="utf-8")

            spec = compile_spec_from_files(
                [brief_file],
                preference_memory_path=mem_arg,
                enable_preferences=(mem_arg is not None),
                output_path=t_dir / "work" / "drawing-spec.json",
            )
            pipe_res = run_task(t_dir, PipelineOptions(run_autocad=False))
            dxf_out = t_dir / "output" / "drawing.dxf"
            measured = inspect_reopened_flange_dxf(dxf_out, scale_str=spec.sheet.scale)
            corr_cnt, corr_reasons = _count_needed_corrections(measured, case)
            geom_ok = _geometry_exact_match(measured, case)
            pair_results[mode_name] = {
                "pipeline_status": pipe_res.status,
                "scale": spec.sheet.scale,
                "preference_resolution": spec.geometry.parameters.get("preference_resolution"),
                "measured_dxf": measured,
                "corrections_needed": corr_cnt,
                "correction_reasons": corr_reasons,
                "geometry_exact": geom_ok,
            }

        corrections_off += pair_results["memory_off"]["corrections_needed"]
        corrections_on += pair_results["memory_on"]["corrections_needed"]
        case_reports.append(
            {
                "case_id": case.case_id,
                "category": case.category,
                "project_slot": case.project_slot,
                **pair_results,
            }
        )

    store_after_batch = load_preference_store(proj_a_mem).model_dump(mode="json")
    memory_unpolluted_by_exceptions = store_before_batch == store_after_batch and not proj_b_mem.exists()

    same_proj_ok = all(
        r["memory_on"]["corrections_needed"] == 0
        for r in case_reports
        if r["category"] == "same_project_reuse"
    )
    exception_ok = all(
        r["memory_on"]["corrections_needed"] == 0
        for r in case_reports
        if r["category"] == "single_drawing_exception"
    ) and memory_unpolluted_by_exceptions
    other_proj_ok = all(
        r["memory_on"]["corrections_needed"] == 0
        and r["memory_on"]["measured_dxf"]["hole_callout_style"] == r["memory_off"]["measured_dxf"]["hole_callout_style"]
        for r in case_reports
        if r["category"] == "other_project_isolation"
    )
    geom_all_ok = all(
        r["memory_off"]["geometry_exact"] and r["memory_on"]["geometry_exact"]
        for r in case_reports
    )

    return {
        "schema_version": "cad-learning-eval/v1",
        "corrections_without_memory": corrections_off,
        "corrections_with_memory": corrections_on,
        "corrections_saved": corrections_off - corrections_on,
        "checks": {
            "same_project_reused": same_proj_ok,
            "single_drawing_exception_honored": exception_ok,
            "other_project_isolated": other_proj_ok,
            "geometry_parameters_exact": geom_all_ok,
        },
        "passed": bool(
            same_proj_ok
            and exception_ok
            and other_proj_ok
            and geom_all_ok
            and corrections_on == 0
            and corrections_off > corrections_on
        ),
        "cases": case_reports,
    }


def run_three_step_delivery_acceptance(workspace_dir: Path | str) -> dict[str, Any]:
    """Run the 3-step sequential acceptance test:
    1. User teaches '本项目法兰孔组分开标节圆' -> new flange with different dimensions outputs separate PCD;
    2. User temporarily asks '这张合并标注' -> outputs merged callout with 0 duplicate PCD dims;
    3. Next flange without special instructions -> automatically resumes 'count_x_dia_separate_pcd'.
    """
    ws = Path(workspace_dir).expanduser().resolve()
    proj_dir = ws / "seq_project"
    mem_path = default_preference_memory_path(proj_dir)

    # Seed an older confirmed habit ("combined_with_pcd") first to prove teaching "本项目法兰孔组分开标节圆" overrides it cleanly
    teach_preferences_from_text(mem_path, "以后本项目法兰孔组采用合并标注", part_family="flange")
    teach_preferences_from_text(mem_path, "本项目法兰孔组分开标节圆，引线统一放右边", part_family="flange")

    steps_spec = [
        (
            "step1_reuse_project_habit",
            "# 进气连接法兰\n图号：SEQ-01\n材料：45钢\n外径：176 mm\n内径：68 mm\n厚度：20 mm\n节圆：132 mm\n螺栓孔：8×Φ14\n",
            8,
            14.0,
            132.0,
            "count_x_dia_separate_pcd",
            "right",
        ),
        (
            "step2_temporary_exception",
            "# 临时合并标注法兰\n图号：SEQ-02\n材料：304不锈钢\n外径：150 mm\n内径：54 mm\n厚度：18 mm\n节圆：110 mm\n螺栓孔：6×Φ12\n这张合并标注。\n",
            6,
            12.0,
            110.0,
            "combined_with_pcd",
            "right",
        ),
        (
            "step3_resume_project_habit",
            "# 回流管端法兰\n图号：SEQ-03\n材料：Q345B\n外径：200 mm\n内径：82 mm\n厚度：24 mm\n节圆：156 mm\n螺栓孔：10×Φ16\n",
            10,
            16.0,
            156.0,
            "count_x_dia_separate_pcd",
            "right",
        ),
    ]

    step_results: list[dict[str, Any]] = []
    for step_id, brief_md, exp_cnt, exp_hd, exp_pcd, exp_style, exp_side in steps_spec:
        t_dir = proj_dir / step_id
        (t_dir / "input").mkdir(parents=True, exist_ok=True)
        (t_dir / "work").mkdir(parents=True, exist_ok=True)
        b_file = t_dir / "input" / "brief.md"
        b_file.write_text(brief_md, encoding="utf-8")

        spec = compile_spec_from_files(
            [b_file],
            preference_memory_path=mem_path,
            output_path=t_dir / "work" / "drawing-spec.json",
        )
        res = run_task(t_dir, PipelineOptions(run_autocad=False))
        measured = inspect_reopened_flange_dxf(t_dir / "output" / "drawing.dxf", scale_str=spec.sheet.scale)
        eval_case = PairedFlangeEvalCase(
            case_id=step_id,
            project_slot="project_a",
            category="same_project_reuse",
            brief_markdown=brief_md,
            expected_hole_count=exp_cnt,
            expected_hole_diameter_mm=exp_hd,
            expected_pcd_mm=exp_pcd,
            expected_callout_style=exp_style,  # type: ignore[arg-type]
            expected_leader_side=exp_side,  # type: ignore[arg-type]
        )
        corr_cnt, corr_reasons = _count_needed_corrections(measured, eval_case)
        geom_ok = _geometry_exact_match(measured, eval_case)
        step_results.append(
            {
                "step_id": step_id,
                "pipeline_status": res.status,
                "passed": bool(corr_cnt == 0 and geom_ok and res.status in {"passed", "partial", "complete"}),
                "corrections_needed": corr_cnt,
                "correction_reasons": corr_reasons,
                "geometry_exact": geom_ok,
                "preference_resolution": spec.geometry.parameters.get("preference_resolution"),
                "measured_dxf": measured,
            }
        )

    return {
        "passed": all(s["passed"] for s in step_results),
        "steps": step_results,
    }


def build_flange_with_distractor_hole_dxf(
    dxf_path: Path | str,
    *,
    outer_diameter_mm: float = 168.0,
    bore_diameter_mm: float = 60.0,
    pcd_mm: float = 124.0,
    bolt_count: int = 6,
    hole_diameter_mm: float = 12.0,
    distractor_radius_mm: float = 42.0,
    distractor_angle_deg: float = 30.0,
) -> dict[str, Any]:
    """Build a flange DXF with `bolt_count` mounting holes on `pcd_mm` PLUS 1 same-diameter distractor hole at a different radius."""
    from math import cos, radians, sin

    p = Path(dxf_path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)

    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    doc.layers.add("OUTLINE", color=7)
    doc.layers.add("CENTER", color=1)
    doc.layers.add("DIM", color=3)
    msp = doc.modelspace()

    cx, cy = 0.0, 0.0
    msp.add_circle((cx, cy), outer_diameter_mm / 2.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((cx, cy), bore_diameter_mm / 2.0, dxfattribs={"layer": "OUTLINE"})
    pc = msp.add_circle((cx, cy), pcd_mm / 2.0, dxfattribs={"layer": "CENTER"})

    r_pcd = pcd_mm / 2.0
    bolt_handles: list[str] = []
    for k in range(bolt_count):
        ang = radians(360.0 * k / bolt_count)
        hx, hy = cx + r_pcd * cos(ang), cy + r_pcd * sin(ang)
        hc = msp.add_circle((hx, hy), hole_diameter_mm / 2.0, dxfattribs={"layer": "OUTLINE"})
        h_str = str(hc.dxf.handle).upper()
        bolt_handles.append(h_str)
        dim = msp.add_diameter_dim(
            center=(hx, hy),
            radius=hole_diameter_mm / 2.0,
            angle=35.0,
            dxfattribs={"layer": "DIM"},
        )
        dim.render()

    # Deliberate same-diameter non-mounting hole (e.g. dowel/oil hole at a distinct polar radius)
    d_ang = radians(distractor_angle_deg)
    dx, dy = cx + distractor_radius_mm * cos(d_ang), cy + distractor_radius_mm * sin(d_ang)
    distractor_ent = msp.add_circle((dx, dy), hole_diameter_mm / 2.0, dxfattribs={"layer": "OUTLINE"})
    distractor_h = str(distractor_ent.dxf.handle).upper()
    d_dim = msp.add_diameter_dim(
        center=(dx, dy),
        radius=hole_diameter_mm / 2.0,
        angle=-35.0,
        dxfattribs={"layer": "DIM"},
    )
    d_dim.render()

    doc.saveas(p)
    return {
        "dxf_path": str(p),
        "pitch_circle_handle": str(pc.dxf.handle).upper(),
        "bolt_handles": bolt_handles,
        "distractor_handle": distractor_h,
        "initial_hole_diameter_mm": hole_diameter_mm,
    }


def run_selection_scope_learning_evaluation(workspace_dir: Path | str) -> dict[str, Any]:
    """Evaluate 'second flange needs one fewer scope correction' on unseen 6-hole & 8-hole flanges with distractor holes.

    Measures:
    - `first_try_scope_accuracy` (首次范围选对率)
    - `manual_selection_adjustments` (人工增删选次数)
    - `unselected_collateral_edits` (未选对象误改数)
    """
    from cad_skill_core.revision.nl_revise import execute_nl_region_revision
    from cad_skill_core.revision.scope_learning import (
        default_selection_feedback_path,
        detect_hole_groups_and_propose_scope,
        record_selection_feedback,
    )

    ws = Path(workspace_dir).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    mem_path = default_preference_memory_path(ws / "project_scope")
    ledger_path = default_selection_feedback_path(ws / "project_scope")

    # Phase 0: 4-hole flange — one-off deselection of 3 holes must stay `single_drawing` & never leak Ø18
    flange4 = build_flange_with_distractor_hole_dxf(
        ws / "inputs" / "flange_4hole_train.dxf",
        outer_diameter_mm=140.0,
        bore_diameter_mm=48.0,
        pcd_mm=96.0,
        bolt_count=4,
        hole_diameter_mm=12.0,
        distractor_radius_mm=34.0,
    )
    prop_initial = detect_hole_groups_and_propose_scope(
        flange4["dxf_path"],
        picked_handles=[flange4["bolt_handles"][0]],
        prompt_text="把安装孔扩到 Ø18",
        preference_memory_path=mem_path,
    )
    one_off_fb = record_selection_feedback(
        ledger_path,
        original_prompt="把安装孔扩到 Ø18",
        dxf_path=flange4["dxf_path"],
        baseline_sha256="train-4hole",
        part_family="flange",
        picked_handles=[flange4["bolt_handles"][0]],
        proposed_handles=prop_initial["proposed_handles"],
        confirmed_handles=[flange4["bolt_handles"][0]],
        preference_memory_path=mem_path,
    )
    one_off_isolated = (
        one_off_fb["decision_scope"] == "single_drawing"
        and one_off_fb["manual_adjustment_count"] == 3
        and not mem_path.exists()
    )

    # Phase 1: User explicitly teaches project selection convention ("以后我点一个孔就只改一个")
    teach_fb = record_selection_feedback(
        ledger_path,
        original_prompt="以后我点一个孔就只改一个，这次把这个安装孔改到 Ø18",
        dxf_path=flange4["dxf_path"],
        baseline_sha256="train-4hole",
        part_family="flange",
        picked_handles=[flange4["bolt_handles"][0]],
        proposed_handles=[flange4["bolt_handles"][0]],
        confirmed_handles=[flange4["bolt_handles"][0]],
        preference_memory_path=mem_path,
    )
    store_entries = load_preference_store(mem_path).entries
    no_diameter_leaked = not any("18" in json.dumps(e.value, ensure_ascii=False) for e in store_entries)

    # Phase 2: Unseen 6-hole flange + same-diameter Ø12 distractor hole + unseen 8-hole follow-up flange
    flange6 = build_flange_with_distractor_hole_dxf(
        ws / "inputs" / "flange_6hole_unseen.dxf",
        outer_diameter_mm=168.0,
        bore_diameter_mm=60.0,
        pcd_mm=124.0,
        bolt_count=6,
        hole_diameter_mm=12.0,
        distractor_radius_mm=42.0,
    )
    flange8 = build_flange_with_distractor_hole_dxf(
        ws / "inputs" / "flange_8hole_followup.dxf",
        outer_diameter_mm=196.0,
        bore_diameter_mm=76.0,
        pcd_mm=152.0,
        bolt_count=8,
        hole_diameter_mm=14.0,
        distractor_radius_mm=52.0,
    )

    scenarios = [
        {
            "case_id": "unseen_6hole_single_click_ambiguous",
            "dxf_info": flange6,
            "picked": [flange6["bolt_handles"][0]],
            "prompt": "把安装孔改到 Ø16",
            "expected_handles": [flange6["bolt_handles"][0]],
            "target_diam": 16.0,
        },
        {
            "case_id": "unseen_6hole_explicit_group_override",
            "dxf_info": flange6,
            "picked": [flange6["bolt_handles"][0]],
            "prompt": "这次把同组安装孔都改到 Ø15",
            "expected_handles": list(flange6["bolt_handles"]),  # all 6 mounting holes, NOT distractor!
            "target_diam": 15.0,
        },
        {
            "case_id": "unseen_8hole_resume_picked_only_habit",
            "dxf_info": flange8,
            "picked": [flange8["bolt_handles"][2]],
            "prompt": "把安装孔改到 Ø16",
            "expected_handles": [flange8["bolt_handles"][2]],
            "target_diam": 16.0,
        },
    ]

    import json as _json  # local alias safety
    del _json

    mode_metrics: dict[str, dict[str, Any]] = {}
    scenario_reports: list[dict[str, Any]] = []

    for mode_name, mem_arg in (("memory_off", None), ("memory_on", mem_path)):
        exact_hits = 0
        total_adj = 0
        total_collateral = 0
        for sc in scenarios:
            info = sc["dxf_info"]
            prop = detect_hole_groups_and_propose_scope(
                info["dxf_path"],
                picked_handles=sc["picked"],
                prompt_text=sc["prompt"],
                preference_memory_path=mem_arg,
            )
            prop_set = set(prop["proposed_handles"])
            exp_set = set(sc["expected_handles"])
            adj = len(prop_set - exp_set) + len(exp_set - prop_set)
            first_exact = prop_set == exp_set
            if first_exact:
                exact_hits += 1
            total_adj += adj

            # Execute actual DXF revision with expected confirmed handles and verify reopened DXF!
            out_dir = ws / mode_name / sc["case_id"]
            rev = execute_nl_region_revision(
                Path(info["dxf_path"]),
                out_dir,
                sc["prompt"],
                confirmed_handles=sc["expected_handles"],
                preference_memory_path=mem_arg,
            )
            reopened = ezdxf.readfile(rev["output_path"])
            all_hole_hs = [*info["bolt_handles"], info["distractor_handle"]]
            collateral = 0
            for hh in all_hole_hs:
                ent = reopened.entitydb[hh]
                actual_d = 2.0 * float(ent.dxf.radius)
                expected_d = sc["target_diam"] if hh in exp_set else info["initial_hole_diameter_mm"]
                if not isclose(actual_d, expected_d, abs_tol=0.05):
                    collateral += 1
            total_collateral += collateral

            if mode_name == "memory_on":
                scenario_reports.append(
                    {
                        "case_id": sc["case_id"],
                        "prompt": sc["prompt"],
                        "proposed_handles_on": prop["proposed_handles"],
                        "expected_handles": sc["expected_handles"],
                        "distractor_excluded": info["distractor_handle"] not in prop_set,
                        "first_try_exact_on": first_exact,
                        "manual_adjustments_on": adj,
                        "collateral_edits_on": collateral,
                    }
                )

        mode_metrics[mode_name] = {
            "first_try_scope_accuracy": round(exact_hits / len(scenarios), 4),
            "manual_selection_adjustments": total_adj,
            "unselected_collateral_edits": total_collateral,
        }

    return {
        "schema_version": "cad-selection-learning-eval/v1",
        "one_off_deselection_isolated": one_off_isolated,
        "project_habit_persisted": teach_fb["persisted_project_habit"],
        "no_specific_diameter_leaked": no_diameter_leaked,
        "memory_off": mode_metrics["memory_off"],
        "memory_on": mode_metrics["memory_on"],
        "manual_adjustments_saved": (
            mode_metrics["memory_off"]["manual_selection_adjustments"]
            - mode_metrics["memory_on"]["manual_selection_adjustments"]
        ),
        "scenarios": scenario_reports,
        "passed": bool(
            one_off_isolated
            and teach_fb["persisted_project_habit"]
            and no_diameter_leaked
            and mode_metrics["memory_on"]["first_try_scope_accuracy"] == 1.0
            and mode_metrics["memory_on"]["manual_selection_adjustments"] == 0
            and mode_metrics["memory_on"]["unselected_collateral_edits"] == 0
            and mode_metrics["memory_off"]["manual_selection_adjustments"] > 0
        ),
    }


def run_wwtp_preference_cross_drawing_evaluation(workspace_dir: Path | str) -> dict[str, Any]:
    """Verify WWTP projects remember water-level decimal precision (2 decimals) while every basin level comes strictly from current input."""
    from cad_skill_core.environmental.wwtp_drawings import generate_wwtp_hydraulic_bundle

    ws = Path(workspace_dir).expanduser().resolve()
    mem_path = default_preference_memory_path(ws / "wwtp_project")
    teach_preferences_from_text(
        mem_path,
        "以后本项目污水厂高程图水位标注统一保留两位小数。",
        part_family="environmental_wwtp",
    )

    unseen_spec = {
        "title": "3.5×10⁴ m³/d 再生水厂 MBR 水力高程图",
        "capacity_m3_d": 35000,
        "ground_elevation_m": 0.0,
        "receiving_flood_level_m": 1.2,
        "units": [
            {"id": "U01", "name": "粗格栅提升泵房", "water_level_m": -2.8, "bottom_level_m": -5.1, "lift_pump": True},
            {"id": "U02", "name": "细格栅沉砂池", "water_level_m": 5.1, "bottom_level_m": 2.3, "lift_pump": False},
            {"id": "U03", "name": "AAO+MBR生化池", "water_level_m": 4.35, "bottom_level_m": -1.2, "lift_pump": False},
            {"id": "U04", "name": "紫外消毒计量渠", "water_level_m": 2.0, "bottom_level_m": 0.5, "lift_pump": False},
        ],
    }

    off_bundle = generate_wwtp_hydraulic_bundle(unseen_spec, ws / "wwtp_off", preference_memory_path=None)
    on_bundle = generate_wwtp_hydraulic_bundle(unseen_spec, ws / "wwtp_on", preference_memory_path=mem_path)

    exc_spec = {
        **unseen_spec,
        "preference_note": "这张污水厂高程图水位标注保留三位小数",
    }
    exc_bundle = generate_wwtp_hydraulic_bundle(exc_spec, ws / "wwtp_exception", preference_memory_path=mem_path)

    def _extract_texts_and_water_ys(dxf_file: str) -> tuple[list[str], list[float]]:
        d = ezdxf.readfile(dxf_file)
        txts = [
            str(e.dxf.get("text", "")).strip()
            for e in d.modelspace()
            if e.dxftype() == "TEXT" and str(e.dxf.get("layer", "")).upper() == "TEXT"
        ]
        # Internal horizontal tank water surface lines on WATER_LINE
        wl_ys = [
            round((float(e.dxf.start.y) - 182.0) / 11.5, 3)
            for e in d.modelspace()
            if e.dxftype() == "LINE"
            and str(e.dxf.get("layer", "")).upper() == "WATER_LINE"
            and isclose(float(e.dxf.start.y), float(e.dxf.end.y), abs_tol=1e-4)
        ]
        return txts, wl_ys

    off_txts, off_ys = _extract_texts_and_water_ys(off_bundle["dxf_path"])
    on_txts, on_ys = _extract_texts_and_water_ys(on_bundle["dxf_path"])
    exc_txts, _ = _extract_texts_and_water_ys(exc_bundle["dxf_path"])

    expected_2dec = {"-2.80", "+5.10", "+4.35", "+2.00", "±0.00", "+1.20"}
    expected_3dec = {"-2.800", "+5.100", "+4.350", "+2.000", "±0.000", "+1.200"}
    on_2dec_ok = expected_2dec.issubset(set(on_txts))
    off_missing_2dec = len(expected_2dec - set(off_txts))
    exc_3dec_ok = expected_3dec.issubset(set(exc_txts))

    # Confirm physical basin water-line Y elevations match current spec [-2.8, 5.1, 4.35, 2.0, 1.2]
    expected_levels = [-2.8, 5.1, 4.35, 2.0, 1.2]
    geom_levels_exact = all(
        any(isclose(wy, target_wl, abs_tol=0.02) for wy in on_ys)
        and any(isclose(wy, target_wl, abs_tol=0.02) for wy in off_ys)
        for target_wl in expected_levels
    )
    store_unpolluted = (
        load_preference_store(mem_path).entries[0].value == 2
        and len(load_preference_store(mem_path).entries) == 1
    )

    return {
        "passed": bool(on_2dec_ok and off_missing_2dec > 0 and exc_3dec_ok and geom_levels_exact and store_unpolluted),
        "format_mismatches_without_memory": off_missing_2dec,
        "format_mismatches_with_memory": len(expected_2dec - set(on_txts)),
        "single_sheet_3dec_honored": exc_3dec_ok,
        "geometry_elevations_exact": geom_levels_exact,
        "memory_unpolluted_by_exception": store_unpolluted,
    }


def build_dual_flange_sheet_dxf(
    dxf_path: Path | str,
    *,
    flange_a_center_mm: tuple[float, float] = (-110.0, 0.0),
    flange_a_rotation_deg: float = 0.0,
    flange_b_center_mm: tuple[float, float] = (110.0, 0.0),
    flange_b_rotation_deg: float = 0.0,
    outer_diameter_mm: float = 120.0,
    bore_diameter_mm: float = 36.0,
    pcd_mm: float = 84.0,
    bolt_count: int = 4,
    hole_diameter_mm: float = 12.0,
    hole_layer: str = "FLANGE_BOLTS",
    include_pitch_circle: bool = True,
) -> dict[str, Any]:
    """Build a single sheet containing two flanges sharing the exact same hole layer and hole diameter."""
    from math import cos, pi, radians, sin

    out = Path(dxf_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2010", units=4)
    doc.header["$INSUNITS"] = 4
    msp = doc.modelspace()
    for lyr, col in (("OUTLINE", 7), ("CENTER", 1), (hole_layer, 7), ("DIM", 3)):
        if lyr not in doc.layers:
            doc.layers.add(lyr, color=col)

    r_out = 0.5 * outer_diameter_mm
    r_bore = 0.5 * bore_diameter_mm
    r_pcd = 0.5 * pcd_mm
    r_hole = 0.5 * hole_diameter_mm

    def _add_flange(cx: float, cy: float, rot_deg: float) -> dict[str, Any]:
        rot_rad = radians(rot_deg)
        axis_len = r_out + 8.0
        c_cos, c_sin = cos(rot_rad), sin(rot_rad)
        msp.add_line(
            (cx - axis_len * c_cos, cy - axis_len * c_sin),
            (cx + axis_len * c_cos, cy + axis_len * c_sin),
            dxfattribs={"layer": "CENTER"},
        )
        msp.add_line(
            (cx + axis_len * c_sin, cy - axis_len * c_cos),
            (cx - axis_len * c_sin, cy + axis_len * c_cos),
            dxfattribs={"layer": "CENTER"},
        )
        pc_ent = (
            msp.add_circle((cx, cy), r_pcd, dxfattribs={"layer": "CENTER"})
            if include_pitch_circle
            else None
        )
        od_ent = msp.add_circle((cx, cy), r_out, dxfattribs={"layer": "OUTLINE"})
        id_ent = msp.add_circle((cx, cy), r_bore, dxfattribs={"layer": "OUTLINE"})

        bolt_hs: list[str] = []
        dim_hs: list[str] = []
        bolt_centers: dict[str, tuple[float, float]] = {}
        for i in range(bolt_count):
            ang = rot_rad + (2.0 * pi * i) / bolt_count
            hx = cx + r_pcd * cos(ang)
            hy = cy + r_pcd * sin(ang)
            h_ent = msp.add_circle((hx, hy), r_hole, dxfattribs={"layer": hole_layer})
            hh = str(h_ent.dxf.handle).upper()
            bolt_hs.append(hh)
            bolt_centers[hh] = (hx, hy)

            dim = msp.add_diameter_dim(
                center=(hx, hy),
                radius=r_hole,
                angle=35.0 + rot_deg,
                dxfattribs={"layer": "DIM"},
                override={"dimtxt": 2.2, "dimasz": 1.0},
            )
            dim.render()
            dim_hs.append(str(dim.dimension.dxf.handle).upper())

        return {
            "center_mm": (cx, cy),
            "rotation_deg": rot_deg,
            "outer_handle": str(od_ent.dxf.handle).upper(),
            "bore_handle": str(id_ent.dxf.handle).upper(),
            "pitch_circle_handle": str(pc_ent.dxf.handle).upper() if pc_ent is not None else None,
            "bolt_handles": bolt_hs,
            "bolt_centers_mm": bolt_centers,
            "dim_handles": dim_hs,
        }

    flange_a = _add_flange(flange_a_center_mm[0], flange_a_center_mm[1], flange_a_rotation_deg)
    flange_b = _add_flange(flange_b_center_mm[0], flange_b_center_mm[1], flange_b_rotation_deg)
    doc.saveas(out)
    return {
        "dxf_path": str(out),
        "flange_a": flange_a,
        "flange_b": flange_b,
        "initial_hole_diameter_mm": hole_diameter_mm,
    }


def run_multipart_hole_attribution_evaluation(workspace_dir: Path | str) -> dict[str, Any]:
    """Verify multi-part bolt-circle attribution across left/right, swapped+rotated flanges, and shared baseplates."""
    from cad_skill_core.revision.nl_revise import execute_nl_region_revision
    from cad_skill_core.revision.scope_learning import (
        default_selection_feedback_path,
        detect_hole_groups_and_propose_scope,
        record_selection_feedback,
    )

    ws = Path(workspace_dir).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    mem_path = default_preference_memory_path(ws)
    ledger_path = default_selection_feedback_path(ws)

    def _verify_dual_revision(
        sheet_info: dict[str, Any],
        target_key: Literal["flange_a", "flange_b"],
        picked_handles: list[str],
        case_tag: str,
        target_diam: float = 18.0,
    ) -> dict[str, Any]:
        other_key: Literal["flange_a", "flange_b"] = "flange_b" if target_key == "flange_a" else "flange_a"
        target_f = sheet_info[target_key]
        other_f = sheet_info[other_key]
        init_d = float(sheet_info["initial_hole_diameter_mm"])

        prop = detect_hole_groups_and_propose_scope(
            sheet_info["dxf_path"],
            picked_handles=picked_handles,
            prompt_text=f"这组孔改到 Ø{target_diam:g}",
            preference_memory_path=mem_path,
        )
        cand_set = set(prop["candidate_group_handles"])
        prop_set = set(prop["proposed_handles"])
        exp_set = set(target_f["bolt_handles"])
        other_set = set(other_f["bolt_handles"])

        candidate_exact = cand_set == exp_set and len(cand_set & other_set) == 0
        proposed_exact = prop_set == exp_set and len(prop_set & other_set) == 0

        rev = execute_nl_region_revision(
            Path(sheet_info["dxf_path"]),
            ws / case_tag,
            f"这组孔改到 Ø{target_diam:g}",
            candidate_handles=picked_handles,
            preference_memory_path=mem_path,
        )
        reopened = ezdxf.readfile(rev["output_path"])

        target_holes_ok = True
        for hh in target_f["bolt_handles"]:
            ent = reopened.entitydb[hh]
            cx_exp, cy_exp = target_f["bolt_centers_mm"][hh]
            if (
                not isclose(2.0 * float(ent.dxf.radius), target_diam, abs_tol=1e-4)
                or hypot(float(ent.dxf.center.x) - cx_exp, float(ent.dxf.center.y) - cy_exp) > 1e-4
            ):
                target_holes_ok = False

        other_holes_untouched = True
        mutated_other_holes = 0
        for hh in other_f["bolt_handles"]:
            ent = reopened.entitydb[hh]
            cx_exp, cy_exp = other_f["bolt_centers_mm"][hh]
            if (
                not isclose(2.0 * float(ent.dxf.radius), init_d, abs_tol=1e-4)
                or hypot(float(ent.dxf.center.x) - cx_exp, float(ent.dxf.center.y) - cy_exp) > 1e-4
            ):
                other_holes_untouched = False
                mutated_other_holes += 1

        target_dims_ok = all(
            isclose(float(reopened.entitydb[dh].get_measurement()), target_diam, abs_tol=1e-3)
            for dh in target_f["dim_handles"]
        )
        mutated_other_dims = sum(
            0 if isclose(float(reopened.entitydb[dh].get_measurement()), init_d, abs_tol=1e-3) else 1
            for dh in other_f["dim_handles"]
        )
        other_dims_untouched = mutated_other_dims == 0

        return {
            "case_tag": case_tag,
            "candidate_exact_4": candidate_exact,
            "proposed_exact_4": proposed_exact,
            "manual_adjustments": len(prop_set ^ exp_set),
            "other_part_hole_count": len(other_f["bolt_handles"]),
            "mutated_other_entity_count": mutated_other_holes + mutated_other_dims,
            "target_holes_ok": target_holes_ok,
            "other_holes_untouched": other_holes_untouched,
            "target_dims_ok": target_dims_ok,
            "other_dims_untouched": other_dims_untouched,
            "passed": bool(
                candidate_exact
                and proposed_exact
                and target_holes_ok
                and other_holes_untouched
                and target_dims_ok
                and other_dims_untouched
            ),
        }

    # 1. Standard left/right two-flange sheet (all 8 holes share FLANGE_BOLTS)
    sheet_std = build_dual_flange_sheet_dxf(
        ws / "inputs" / "dual_flange_std.dxf",
        flange_a_center_mm=(-110.0, 0.0),
        flange_a_rotation_deg=0.0,
        flange_b_center_mm=(110.0, 0.0),
        flange_b_rotation_deg=0.0,
    )
    c1_hole = _verify_dual_revision(sheet_std, "flange_a", [sheet_std["flange_a"]["bolt_handles"][0]], "std_left_hole")
    c1_rim = _verify_dual_revision(sheet_std, "flange_a", [sheet_std["flange_a"]["outer_handle"]], "std_left_contour")

    # 2. Swapped + rotated two-flange sheet (`flange_a` moved to right +37°, `flange_b` moved to left -22.5°)
    sheet_swap_rot = build_dual_flange_sheet_dxf(
        ws / "inputs" / "dual_flange_swapped_rotated.dxf",
        flange_a_center_mm=(125.0, 18.0),
        flange_a_rotation_deg=37.0,
        flange_b_center_mm=(-125.0, -18.0),
        flange_b_rotation_deg=-22.5,
    )
    c2_right_rot = _verify_dual_revision(
        sheet_swap_rot, "flange_a", [sheet_swap_rot["flange_a"]["bolt_handles"][1]], "swapped_right_rot37"
    )
    c2_left_rot = _verify_dual_revision(
        sheet_swap_rot, "flange_b", [sheet_swap_rot["flange_b"]["bolt_handles"][2]], "swapped_left_rot_neg22"
    )

    # 3. Shared rectangular baseplate with two 4-hole mounts (no outer CIRCLE, no CENTER pitch circle)
    plate_path = ws / "inputs" / "shared_baseplate_two_mounts.dxf"
    p_doc = ezdxf.new("R2010", units=4)
    p_doc.header["$INSUNITS"] = 4
    p_msp = p_doc.modelspace()
    p_msp.add_lwpolyline([(-160, -65), (160, -65), (160, 65), (-160, 65)], close=True, dxfattribs={"layer": "OUTLINE"})
    left_mount_hs = [
        str(p_msp.add_circle((-75.0 + dx, dy), 5.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
        for dx, dy in ((28.0, 0.0), (0.0, 28.0), (-28.0, 0.0), (0.0, -28.0))
    ]
    right_mount_hs = [
        str(p_msp.add_circle((75.0 + dx, dy), 5.0, dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
        for dx, dy in ((28.0, 0.0), (0.0, 28.0), (-28.0, 0.0), (0.0, -28.0))
    ]
    p_doc.saveas(plate_path)
    plate_prop = detect_hole_groups_and_propose_scope(
        plate_path,
        picked_handles=[left_mount_hs[0]],
        prompt_text="这组孔改到 Ø14",
    )
    shared_plate_ok = (
        set(plate_prop["candidate_group_handles"]) == set(left_mount_hs)
        and set(plate_prop["proposed_handles"]) == set(left_mount_hs)
        and len(set(plate_prop["candidate_group_handles"]) & set(right_mount_hs)) == 0
    )

    # 4. Anti-bias learning check: deselecting cross-part holes is flagged as `cross_part_attribution_fix` and never pollutes preferences
    all_8 = [*sheet_std["flange_a"]["bolt_handles"], *sheet_std["flange_b"]["bolt_handles"]]
    fb_cross = record_selection_feedback(
        ledger_path,
        original_prompt="以后左侧法兰这组孔改到 Ø18",
        dxf_path=sheet_std["dxf_path"],
        baseline_sha256="dual-std",
        part_family="flange",
        picked_handles=[sheet_std["flange_a"]["bolt_handles"][0]],
        proposed_handles=all_8,
        confirmed_handles=sheet_std["flange_a"]["bolt_handles"],
        preference_memory_path=mem_path,
    )
    anti_bias_ok = (
        fb_cross["correction_category"] == "cross_part_attribution_fix"
        and fb_cross["persisted_project_habit"] is False
        and len(load_preference_store(mem_path).entries) == 0
    )

    cases = [c1_hole, c1_rim, c2_right_rot, c2_left_rot]
    return {
        "schema_version": "cad-multipart-hole-attribution-eval/v1",
        "cases": cases,
        "shared_baseplate_pure_arrangement_ok": shared_plate_ok,
        "cross_part_anti_bias_ok": anti_bias_ok,
        "total_manual_adjustments": sum(c["manual_adjustments"] for c in cases),
        "passed": bool(all(c["passed"] for c in cases) and shared_plate_ok and anti_bias_ok),
    }
