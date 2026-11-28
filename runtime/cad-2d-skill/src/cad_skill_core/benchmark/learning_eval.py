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
