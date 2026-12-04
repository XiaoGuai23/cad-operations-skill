"""Public Out-of-Sample & Coupled-Change Evidence Aggregator (`cad-public-evidence/v1`).

Produces a transparent machine- and human-readable regression benchmark report that:
1. Computes every sample denominator directly from per-case records (never hardcoded);
2. Strictly separates **measured entity / case outcomes** (reopened DXF/STEP entities & pass/fail case counts)
   from **heuristic proxy rework estimates** (rule-based counts of uncoupled/unmemorized parameter or hole adjustments);
3. Publishes the exact applicable sample count (`N`) for each metric alongside capability boundaries.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from cad_skill_core.benchmark.learning_eval import (
    run_multipart_hole_attribution_evaluation,
    run_paired_preference_evaluation,
    run_selection_scope_learning_evaluation,
    run_wwtp_preference_cross_drawing_evaluation,
)
from cad_skill_core.modeling3d.fixture_change_engine import (
    run_three_round_fixture_change_acceptance,
)


def run_public_out_of_sample_evidence_suite(workspace_dir: Path | str) -> dict[str, Any]:
    """Run all unseen-drawing & multi-round coupled-change benchmarks and emit JSON + Markdown evidence."""
    ws = Path(workspace_dir).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)

    flange_callout = run_paired_preference_evaluation(ws / "01_flange")
    scope_single_vs_group = run_selection_scope_learning_evaluation(ws / "02_scope")
    multipart_dual = run_multipart_hole_attribution_evaluation(ws / "03_dual")
    wwtp_cross = run_wwtp_preference_cross_drawing_evaluation(ws / "04_wwtp")
    fixture_3round = run_three_round_fixture_change_acceptance(ws / "05_jig_3r")

    # Compute denominators dynamically from per-case records
    flange_cases = list(flange_callout.get("cases") or [])
    scope_cases = list(scope_single_vs_group.get("scenarios") or [])
    dual_rev_cases = list(multipart_dual.get("cases") or [])
    dual_plate_cases = 1 if "shared_baseplate_pure_arrangement_ok" in multipart_dual else 0
    wwtp_sheet_records = [
        {"case_id": "wwtp_project_2dec", "passed_with_skill": int(wwtp_cross["format_mismatches_with_memory"]) == 0, "passed_baseline": int(wwtp_cross["format_mismatches_without_memory"]) == 0},
        {"case_id": "wwtp_single_sheet_3dec", "passed_with_skill": bool(wwtp_cross["single_sheet_3dec_honored"]), "passed_baseline": True},
    ]
    fixture_rounds = list(fixture_3round.get("rounds") or [])

    sample_breakdown = {
        "flange_callout_cases": len(flange_cases),
        "distractor_scope_cases": len(scope_cases),
        "multipart_dual_revision_cases": len(dual_rev_cases),
        "multipart_shared_baseplate_cases": dual_plate_cases,
        "wwtp_elevation_cases": len(wwtp_sheet_records),
        "fixture_coupled_change_rounds": len(fixture_rounds),
    }
    total_sheets = sum(sample_breakdown.values())

    first_try_correct_with_skill = (
        sum(1 for c in flange_cases if int(c["memory_on"]["corrections_needed"]) == 0)
        + sum(1 for s in scope_cases if bool(s["first_try_exact_on"]))
        + sum(1 for c in dual_rev_cases if bool(c["passed"]))
        + (1 if multipart_dual.get("shared_baseplate_pure_arrangement_ok") else 0)
        + sum(1 for w in wwtp_sheet_records if bool(w["passed_with_skill"]))
        + sum(1 for r in fixture_rounds if bool(r["passed"]) and int(r["manual_geometric_patches_needed"]) == 0)
    )
    first_try_failed_with_skill = total_sheets - first_try_correct_with_skill

    # Baseline direct memory-off run subset (cases that actually execute a paired memory_off pass)
    paired_baseline_sample_count = len(flange_cases) + len(scope_cases) + len(wwtp_sheet_records)
    first_try_correct_paired_baseline = (
        sum(1 for c in flange_cases if int(c["memory_off"]["corrections_needed"]) == 0)
        + sum(1 for s in scope_cases if bool(s.get("first_try_exact_off", False)))
        + sum(1 for w in wwtp_sheet_records if bool(w["passed_baseline"]))
    )

    # Measured out-of-scope collateral mutations (reopened DXF entity count vs failed case count)
    collateral_sample_count = len(scope_cases) + len(dual_rev_cases)
    measured_collateral_entities = int(scope_single_vs_group["memory_on"]["unselected_collateral_edits"]) + sum(
        int(c.get("mutated_other_entity_count", 0)) for c in dual_rev_cases
    )
    collateral_failed_cases = sum(
        1 for s in scope_cases if int(s.get("collateral_edits_on", 0)) > 0
    ) + sum(
        0 if (bool(c["other_holes_untouched"]) and bool(c["other_dims_untouched"])) else 1
        for c in dual_rev_cases
    )

    # Formula-estimated manual rework proxy counts (explicitly disclosed as heuristic proxy, NOT human study)
    dual_unattributed_hole_proxy = sum(int(c.get("other_part_hole_count", 4)) for c in dual_rev_cases)
    estimated_rework_ops_baseline = (
        int(flange_callout["corrections_without_memory"])
        + int(scope_single_vs_group["memory_off"]["manual_selection_adjustments"])
        + dual_unattributed_hole_proxy
        + int(wwtp_cross["format_mismatches_without_memory"])
        + int(fixture_3round["total_uncoupled_missed_updates_prevented"])
    )
    estimated_rework_ops_with_skill = (
        int(flange_callout["corrections_with_memory"])
        + int(scope_single_vs_group["memory_on"]["manual_selection_adjustments"])
        + int(multipart_dual["total_manual_adjustments"])
        + int(wwtp_cross["format_mismatches_with_memory"])
        + int(fixture_3round["total_manual_geometric_patches_needed"])
    )

    measured_metrics: dict[str, Any] = {
        "evaluated_case_count": total_sheets,
        "sample_breakdown": sample_breakdown,
        "first_try_passed_cases_with_skill": first_try_correct_with_skill,
        "first_try_failed_cases_with_skill": first_try_failed_with_skill,
        "first_try_pass_rate_with_skill": round(first_try_correct_with_skill / max(1, total_sheets), 4),
        "paired_memory_off_subset": {
            "applicable_sample_count": paired_baseline_sample_count,
            "first_try_passed_cases": first_try_correct_paired_baseline,
            "first_try_failed_cases": paired_baseline_sample_count - first_try_correct_paired_baseline,
        },
        "collateral_scope_audit": {
            "applicable_sample_count": collateral_sample_count,
            "measured_mutated_entity_count": measured_collateral_entities,
            "failed_case_count": collateral_failed_cases,
        },
    }

    estimated_proxy_metrics: dict[str, Any] = {
        "applicable_sample_count": total_sheets,
        "estimated_manual_rework_ops_baseline": estimated_rework_ops_baseline,
        "estimated_manual_rework_ops_with_skill": estimated_rework_ops_with_skill,
        "avg_estimated_rework_ops_per_case_baseline": round(estimated_rework_ops_baseline / max(1, total_sheets), 3),
        "avg_estimated_rework_ops_per_case_with_skill": round(estimated_rework_ops_with_skill / max(1, total_sheets), 3),
        "baseline_components": {
            "flange_style_mismatches": int(flange_callout["corrections_without_memory"]),
            "distractor_scope_checkbox_toggles": int(scope_single_vs_group["memory_off"]["manual_selection_adjustments"]),
            "dual_part_unattributed_other_holes_proxy": dual_unattributed_hole_proxy,
            "wwtp_decimal_format_mismatches": int(wwtp_cross["format_mismatches_without_memory"]),
            "fixture_uncoupled_missed_updates_proxy": int(fixture_3round["total_uncoupled_missed_updates_prevented"]),
        },
        "methodology_note_zh": (
            "本组为规则推算代理指标（按未启用项目记忆、局部零件归属或特征依赖图联动时需手动取消勾选或补改的参数/孔位项求和），"
            "仅用于固定回归集对比，不等同于真人用户操作实验统计。"
        ),
    }

    report: dict[str, Any] = {
        "schema_version": "cad-public-evidence/v1",
        "measured_metrics": measured_metrics,
        "estimated_proxy_metrics": estimated_proxy_metrics,
        "metric_sample_sizes": {
            "first_try_with_skill": total_sheets,
            "paired_memory_off_baseline": paired_baseline_sample_count,
            "collateral_entity_and_case_audit": collateral_sample_count,
            "estimated_manual_rework_proxy": total_sheets,
        },
        # Backward-compatible summary mirror with explicit proxy/measured provenance
        "headline_metrics": {
            "total_evaluated_sheets": total_sheets,
            "first_try_correct_sheets": first_try_correct_with_skill,
            "first_try_failed_sheets": first_try_failed_with_skill,
            "first_try_accuracy": round(first_try_correct_with_skill / max(1, total_sheets), 4),
            "total_manual_corrections_baseline": estimated_rework_ops_baseline,
            "total_manual_corrections_with_skill": estimated_rework_ops_with_skill,
            "avg_manual_corrections_per_sheet_baseline": round(estimated_rework_ops_baseline / max(1, total_sheets), 3),
            "avg_manual_corrections_per_sheet_with_skill": round(estimated_rework_ops_with_skill / max(1, total_sheets), 3),
            "out_of_scope_collateral_edits": measured_collateral_entities,
            "out_of_scope_collateral_failed_cases": collateral_failed_cases,
        },
        "suites": {
            "flange_callout_and_leader": flange_callout,
            "unseen_6_and_8_hole_distractor_scope": scope_single_vs_group,
            "multipart_dual_flange_swap_and_rotation": multipart_dual,
            "wwtp_cross_drawing_precision": wwtp_cross,
            "drilling_jig_3round_coupled_change": fixture_3round,
        },
        "disclosed_scope_and_limitations": {
            "sample_size_and_complexity": (
                f"当前回归集按逐案例动态汇总共 {total_sheets} 份合成测试交付件（含单/双旋转法兰、同底板双孔阵、"
                "再生水厂水力高程及 5 零件钻孔夹具连续 3 轮变更），复杂度聚焦于 2.5D 参数化机械件、组合夹具与代表性行业图种，"
                "尚未开展第三方外部图库或 200+ 自由异形曲面零件盲测。"
            ),
            "measured_vs_proxy_separation": estimated_proxy_metrics["methodology_note_zh"],
            "assembly_mates_boundary": (
                "已支持夹具/支座类同轴（coaxial）与平面贴合（face_contact）参数联动及国标紧固件自动重选长；"
                "尚非通用六自由度空间机构约束求解器（如任意斜向连杆/球铰链式求解）。"
            ),
            "environmental_hydraulics_boundary": (
                "污水厂高程校核基于给定设计水位的稳态重力水头跌落与尾水防洪标高检查；"
                "涉及暴雨过程线顶托、厂外管网时变流量与上游溢流节点排序的任务需配合 EPA SWMM 等水动力模型。"
            ),
            "native_cad_boundary": (
                "所有案例均通过落盘 DXF/STEP 重读实测几何、剖面填充、尺寸测量值与 BOM 文本；"
                "Windows 原生 AutoCAD/ZWCAD 夹点编辑与多页 PDF 重打比对需在目标机执行 delivery 级验收。"
            ),
        },
        "passed": bool(
            flange_callout["passed"]
            and scope_single_vs_group["passed"]
            and multipart_dual["passed"]
            and wwtp_cross["passed"]
            and fixture_3round["passed"]
            and first_try_correct_with_skill == total_sheets
            and estimated_rework_ops_with_skill == 0
            and measured_collateral_entities == 0
            and collateral_failed_cases == 0
        ),
    }

    json_path = ws / "public-evidence-report.json"
    md_path = ws / "public-evidence-summary.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(_render_evidence_markdown(report), encoding="utf-8")
    report["report_json_path"] = str(json_path)
    report["report_markdown_path"] = str(md_path)
    return report


def _render_evidence_markdown(rep: dict[str, Any]) -> str:
    mm = rep["measured_metrics"]
    pm = rep["estimated_proxy_metrics"]
    col = mm["collateral_scope_audit"]
    pbase = mm["paired_memory_off_subset"]
    fx = rep["suites"]["drilling_jig_3round_coupled_change"]
    lim = rep["disclosed_scope_and_limitations"]
    lines = [
        "# 回归评测证据报告：实测指标与规则推算代理指标分表披露 (`cad-public-evidence/v1`)",
        "",
        "## 1A. 重开落盘 DXF / STEP 实测指标（Measured Outcomes）",
        "",
        "| 实测指标 | 统计类型 | 适用样本数 (`N`) | 对照组实测结果 | 启用当前 Skill 实测结果 |",
        "| :--- | :---: | :---: | :---: | :---: |",
        f"| **首次即通过案例数 (`first_try_passed_cases`)** | 实测案例数 | `N = {mm['evaluated_case_count']}`（成对记忆对照子集 `N = {pbase['applicable_sample_count']}`） | `{pbase['first_try_passed_cases']} / {pbase['applicable_sample_count']}`（仅成对记忆对照子集） | **`{mm['first_try_passed_cases_with_skill']} / {mm['evaluated_case_count']}` (`{mm['first_try_pass_rate_with_skill']*100:.1f}%`)** |",
        f"| **首次未通过案例数 (`first_try_failed_cases`)** | 实测案例数 | `N = {mm['evaluated_case_count']}` | `{pbase['first_try_failed_cases']}`（仅成对记忆对照子集） | **`{mm['first_try_failed_cases_with_skill']}`** |",
        f"| **授权范围外误改图元数 (`measured_mutated_entity_count`)** | 实测图元数 | `N = {col['applicable_sample_count']}` 份局部改图案例 | — | **`{col['measured_mutated_entity_count']}` 个图元** |",
        f"| **发生范围越界的失败案例数 (`collateral_failed_cases`)** | 实测案例数 | `N = {col['applicable_sample_count']}` 份局部改图案例 | — | **`{col['failed_case_count']}` 个案例** |",
        "",
        "## 1B. 规则推算人工补改代理指标（Formula-Estimated Proxy Metrics，非真人实验）",
        "",
        f"> **口径声明**：{pm['methodology_note_zh']}",
        "",
        "| 代理估算指标 | 统计类型 | 适用样本数 (`N`) | 未启用耦合/记忆代理估算值 | 启用当前 Skill 代理估算值 |",
        "| :--- | :---: | :---: | :---: | :---: |",
        f"| **推算需补改/去选操作总数 (`estimated_manual_rework_ops`)** | 规则推算代理值 | `N = {pm['applicable_sample_count']}` | `{pm['estimated_manual_rework_ops_baseline']}` | **`{pm['estimated_manual_rework_ops_with_skill']}`** |",
        f"| **推算每案例平均补改操作数** | 规则推算代理值 | `N = {pm['applicable_sample_count']}` | `{pm['avg_estimated_rework_ops_per_case_baseline']}` | **`{pm['avg_estimated_rework_ops_per_case_with_skill']}`** |",
        "",
        "## 2. 导向支架钻孔夹具 (`JZ-03-00`) 连续三轮工程变更验收",
        "",
        "| 轮次 | 工程变更指令 | 重算特征节点 (`rebuilt`) | 复用未变节点 (`reused`) | 紧固件与沉孔自动联动结果 | 需工程师确认项 | 漏改数 |",
        "| :---: | :--- | :--- | :--- | :--- | :---: | :---: |",
    ]
    for r in fx["rounds"]:
        lines.append(
            f"| 第 {r['round']} 轮 | `{r['change_prompt']}` | `{len(r['rebuilt_steps'])}` 项 | `{len(r['reused_steps'])}` 项 | "
            f"`{r['fastener_spec_after']}` · `{r['cbore_callout_after']}` · 总高 `{r['total_height_mm_after']:g}mm` | "
            f"`{r['engineer_confirmation_count']}` 项 | **`{r['manual_geometric_patches_needed']}`** |"
        )
    lines.extend(
        [
            "",
            "## 3. 样本复杂度与能力边界公开披露",
            "",
            f"- **样本规模与复杂度**：{lim['sample_size_and_complexity']}",
            f"- **实测与代理估算边界**：{lim['measured_vs_proxy_separation']}",
            f"- **三维装配配合边界**：{lim['assembly_mates_boundary']}",
            f"- **环境水力计算边界**：{lim['environmental_hydraulics_boundary']}",
            f"- **原生 CAD 签发边界**：{lim['native_cad_boundary']}",
            "",
        ]
    )
    return "\n".join(lines)
