"""Deterministic 10-Skill Trigger, Multi-Step Toolchain Routing & Context-Token Efficiency Benchmark.

Evaluates:
1. Skill trigger precision (`top1_skill_accuracy` & `top2_skill_recall`) across all 10 `SKILL.md` files
   (`cad-operations` router + 9 specialized companion skills) on single-discipline and cross-discipline queries;
2. Multi-step toolchain coverage (`toolchain_coverage`) verifying every benchmark workflow maps cleanly to
   registered `cad_*` tools;
3. Domain-scoped toolset token reduction (`domain_token_reduction_pct`) comparing single-domain tool exposure
   against the full catalog.

Strictly zero imports from `cad_skill_core.mcp` to preserve clean layered architecture (`#A4`).
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
from typing import Any


EVAL_SCENARIOS: tuple[dict[str, Any], ...] = (
    {
        "id": "S01_mech_brief_plan",
        "query": "解析这份法兰项目书 Markdown 参数表，检查缺失配合尺寸并生成 drawing-spec.json",
        "expected_skills": ("cad-2d-planner", "cad-operations"),
        "domain": "mechanical",
        "expected_tools": ("cad_compile_spec", "cad_validate_spec"),
    },
    {
        "id": "S02_mech_from_scratch_3view",
        "query": "从零绘制非标多孔安装板主俯左三视图与全剖视图，标注公差与表面粗糙度 Ra 3.2",
        "expected_skills": ("cad-2d-geometry", "cad-operations"),
        "domain": "mechanical",
        "expected_tools": ("cad_generate_feature_graph", "cad_generate_mechanical_2d"),
    },
    {
        "id": "S03_gb_sheet_titleblock",
        "query": "配置 A3 图幅留边、GB/T 14665 图层颜色、2:1 粗细线宽与 180×56 国标标题栏",
        "expected_skills": ("cad-gb-standard", "cad-2d-geometry"),
        "domain": "standards",
        "expected_tools": ("cad_learn_standard", "cad_manage_enterprise_pack"),
    },
    {
        "id": "S04_shx_font_garbled",
        "query": "排查 AutoCAD 打开 DXF 后中文乱码问号、SHX 大字体 gbenor/gbcbig 配对与 %%c 直径符号",
        "expected_skills": ("cad-font-annotation", "cad-revision-and-acceptance"),
        "domain": "standards",
        "expected_tools": ("cad_audit_legacy_drawing", "cad_doctor"),
    },
    {
        "id": "S05_surgical_marquee_revise",
        "query": "在存量 DWG/DXF 图纸局部框选把最左边的孔扩大 4mm，保留未改图元哈希并生成红绿叠图对比",
        "expected_skills": ("cad-revision-and-acceptance", "cad-operations"),
        "domain": "revision",
        "expected_tools": ("cad_inventory_dxf", "cad_revise_by_nl", "cad_vector_diff"),
    },
    {
        "id": "S06_opensource_delivery_acceptance",
        "query": "在无 AutoCAD 的 Linux 服务器上加载院标 .ctb 打印样式表，运行 delivery 级开源双引擎矢量 PDF 正式交付验收",
        "expected_skills": ("cad-revision-and-acceptance", "cad-operations"),
        "domain": "revision",
        "expected_tools": ("cad_run_acceptance",),
    },
    {
        "id": "S07_redline_pdf_closeout",
        "query": "导入审图中心下发的带红圈云线批注 PDF，自动配准回原 DXF 坐标生成审查台账并逐条改图输出销项回复单",
        "expected_skills": ("cad-revision-and-acceptance", "cad-operations"),
        "domain": "revision",
        "expected_tools": ("cad_redline_closeout", "cad_run_acceptance"),
    },
    {
        "id": "S08_grip_edit_dim",
        "query": "视觉自检发现某个尺寸标注文字与轮廓紧凑，不改变测量值微调拖拽该标注夹点位置",
        "expected_skills": ("cad-revision-and-acceptance", "cad-operations"),
        "domain": "revision",
        "expected_tools": ("cad_grip_edit",),
    },
    {
        "id": "S09_external_step_hlr_section",
        "query": "读取外部 STEP 三维实体模型，自动消隐投射第一角主俯左三视图并作全剖面线 HATCH 出 2D DXF",
        "expected_skills": ("cad-operations", "cad-2d-geometry"),
        "domain": "3d",
        "expected_tools": ("cad_project_external_3d",),
    },
    {
        "id": "S10_brep_loft_shell_fixture",
        "query": "建立带抽壳 shell_3d 与放样 loft_3d 的三维壳体模型，并联动更新钻模夹具装配体螺栓长度与剖视图",
        "expected_skills": ("cad-operations",),
        "domain": "3d",
        "expected_tools": ("cad_generate_3d", "cad_propagate_fixture_change"),
    },
    {
        "id": "S11_iso_fit_stackup_dfm",
        "query": "按 GB/T 1800 解算 Ø40 H7/g6 孔轴配合上下偏差，执行一维装配尺寸链极值/均方根校核与阶梯轴退刀槽 DFM 审查",
        "expected_skills": ("cad-2d-planner", "cad-2d-geometry", "cad-operations"),
        "domain": "mechanical",
        "expected_tools": ("cad_tolerance_and_dfm",),
    },
    {
        "id": "S12_enterprise_cad_pack",
        "query": "打包设计院自定义属性块图框、会签栏、.ctb 样式表和常用轴承螺栓 BLOCK 符号库为 .cad-pack 并套用到图纸",
        "expected_skills": ("cad-gb-standard", "cad-operations"),
        "domain": "standards",
        "expected_tools": ("cad_manage_enterprise_pack",),
    },
    {
        "id": "S13_bridge_continuous_box_seismic",
        "query": "计算 3×30m 先简支后连续小箱梁平曲线斜交桥内力包络、JTG E1/E2 抗震延性验算并出 A3 桥梁施工图册与论文",
        "expected_skills": ("cad-civil-bridge-road", "cad-operations"),
        "domain": "civil",
        "expected_tools": ("cad_civil_bridge_calc", "cad_generate_civil_bridge"),
    },
    {
        "id": "S14_road_pavement",
        "query": "绘制高速公路沥青混凝土路面结构分层断面图与基层厚度标注",
        "expected_skills": ("cad-civil-bridge-road", "cad-operations"),
        "domain": "civil",
        "expected_tools": ("cad_generate_pavement",),
    },
    {
        "id": "S15_electrical_3_2_short_circuit",
        "query": "绘制 220kV 3/2 断路器接线与 110kV 内桥主接线图，执行 IEC 60909 三相短路电流动热稳定校验及二次防跳端子排图",
        "expected_skills": ("cad-electrical-sld", "cad-operations"),
        "domain": "electrical",
        "expected_tools": ("cad_generate_electrical_sld", "cad_electrical_analysis"),
    },
    {
        "id": "S16_wwtp_yard_and_storm",
        "query": "生成污水处理厂水力高程剖面、厂区总平管综交叉净距防碰撞检查井表与暴雨非恒定流溢流调蓄模拟",
        "expected_skills": ("cad-environmental-water", "cad-operations"),
        "domain": "environmental",
        "expected_tools": ("cad_generate_wwtp",),
    },
    {
        "id": "S17_hvac_tianzheng",
        "query": "还原天正建筑 PROXYGRAPHICS=0 代理墙柱门窗底图，按 GB/T 50114 生成综合楼供暖平面图、正面斜二测系统轴测图及设备材料表并执行暖通审图",
        "expected_skills": ("cad-hvac-heating", "cad-operations"),
        "domain": "hvac",
        "expected_tools": ("cad_reconstruct_tianzheng", "cad_generate_hvac", "cad_audit_hvac"),
    },
    {
        "id": "S18_highway_retaining_wall",
        "query": "按 JTG 公路与道路土木工程规范验算重力式及悬臂式挡土墙库仑主动土压力与抗滑抗倾覆稳定性，并生成带分层 HATCH 与 DIMENSION 标注的断面图",
        "expected_skills": ("cad-civil-bridge-road", "cad-operations"),
        "domain": "civil",
        "expected_tools": ("cad_civil_bridge_calc",),
    },
    {
        "id": "S19_multicell_box_girder_torsion",
        "query": "计算公路现浇箱梁与先简支后连续小箱梁 box_girder_section 多室箱梁闭口截面 Bredt 抗扭惯性矩与悬臂翼缘扭转刚度",
        "expected_skills": ("cad-civil-bridge-road", "cad-operations"),
        "domain": "civil",
        "expected_tools": ("cad_civil_bridge_calc",),
    },
    {
        "id": "S20_drawing_process_live_replay",
        "query": "读取机械零件三视图的 step-by-step process journals 分阶段落图日志与坐标检查标记，并逐步回放实时绘制到窗口",
        "expected_skills": ("cad-2d-geometry", "cad-operations"),
        "domain": "core",
        "expected_tools": ("cad_get_drawing_process", "cad_live_draw"),
    },
)


def _find_repo_root(explicit_root: Path | str | None = None) -> Path:
    if explicit_root is not None:
        resolved = Path(explicit_root).expanduser().resolve()
        if (resolved / "SKILL.md").is_file() and (resolved / "companion-skills").is_dir():
            return resolved
        bundled_in_explicit = (
            resolved / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "web_assets" / "docs_bundle"
        )
        if (bundled_in_explicit / "SKILL.md").is_file() and (bundled_in_explicit / "companion-skills").is_dir():
            return bundled_in_explicit
        return resolved

    for p in Path(__file__).resolve().parents:
        if (p / "SKILL.md").is_file() and (p / "companion-skills").is_dir():
            return p

    docs_bundle = Path(__file__).resolve().parents[1] / "web_assets" / "docs_bundle"
    if (docs_bundle / "SKILL.md").is_file() and (docs_bundle / "companion-skills").is_dir():
        return docs_bundle

    return Path(__file__).resolve().parents[5]


def _parse_skill_docs(repo_root: Path) -> list[dict[str, str]]:
    paths = [repo_root / "SKILL.md", *sorted((repo_root / "companion-skills").glob("*/SKILL.md"))]
    docs: list[dict[str, str]] = []
    for p in paths:
        if not p.is_file():
            continue
        raw = p.read_text(encoding="utf-8")
        m_fm = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", raw, re.DOTALL)
        fm_txt = m_fm.group(1) if m_fm else ""
        body_txt = m_fm.group(2) if m_fm else raw
        m_name = re.search(r"^name:\s*(.+)$", fm_txt, re.MULTILINE)
        m_desc = re.search(r"^description:\s*(.+)$", fm_txt, re.MULTILINE)
        docs.append(
            {
                "name": m_name.group(1).strip() if m_name else p.parent.name,
                "description": m_desc.group(1).strip() if m_desc else "",
                "body": body_txt,
                "path": str(p),
            }
        )
    return docs


def _resolve_registry_py(repo_root: Path) -> Path:
    in_repo = repo_root / "runtime" / "cad-2d-skill" / "src" / "cad_skill_core" / "mcp" / "registry.py"
    if in_repo.is_file():
        return in_repo
    # Out-of-tree / wheel-installed fallback (`repo_root` == `<pkg>/web_assets/docs_bundle`)
    pkg_reg = Path(__file__).resolve().parents[1] / "mcp" / "registry.py"
    if pkg_reg.is_file():
        return pkg_reg
    return in_repo


def _extract_registered_tools_ast(repo_root: Path) -> tuple[dict[str, str], dict[str, set[str]]]:
    """AST-extract tool `(name -> description)` and `DOMAIN_TOOL_GROUPS` from `mcp/registry.py` without importing `mcp`."""
    reg_path = _resolve_registry_py(repo_root)
    source = reg_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(reg_path))
    tools: dict[str, str] = {}
    domain_groups: dict[str, set[str]] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ToolDefinition":
            if len(node.args) >= 2 and isinstance(node.args[0], ast.Constant) and isinstance(node.args[1], ast.Constant):
                tools[str(node.args[0].value)] = str(node.args[1].value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == "DOMAIN_TOOL_GROUPS" and isinstance(node.value, ast.Dict):
                    for k_node, v_node in zip(node.value.keys, node.value.values):
                        if isinstance(k_node, ast.Constant) and isinstance(v_node, ast.Call):
                            if v_node.args and isinstance(v_node.args[0], (ast.Set, ast.Tuple, ast.List)):
                                names = {
                                    str(elt.value)
                                    for elt in v_node.args[0].elts
                                    if isinstance(elt, ast.Constant)
                                }
                                domain_groups[str(k_node.value)] = names
    return tools, domain_groups


def _tokenize_bilingual(text: str) -> list[str]:
    low = text.lower()
    en_tokens = re.findall(r"[a-z0-9_./+-]{2,}", low)
    zh_runs = re.findall(r"[\u4e00-\u9fff]{2,}", low)
    zh_bigrams: list[str] = []
    for run in zh_runs:
        if len(run) == 2:
            zh_bigrams.append(run)
        else:
            for i in range(len(run) - 1):
                zh_bigrams.append(run[i : i + 2])
    return en_tokens + zh_bigrams


def run_skill_routing_evaluation(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Run deterministic 10-skill routing & MCP toolset efficiency evaluation."""
    root = _find_repo_root(repo_root)
    skills = _parse_skill_docs(root)
    tools_map, domain_groups = _extract_registered_tools_ast(root)

    skill_tokens = {
        s["name"]: {
            "desc": set(_tokenize_bilingual(s["description"])),
            "body": set(_tokenize_bilingual(s["body"])),
        }
        for s in skills
    }

    top1_hits = 0
    top2_hits = 0
    toolchain_hits = 0
    scenario_results: list[dict[str, Any]] = []

    for sc in EVAL_SCENARIOS:
        q_toks = _tokenize_bilingual(sc["query"])
        scored: list[tuple[float, str]] = []
        for s in skills:
            sname = s["name"]
            d_set = skill_tokens[sname]["desc"]
            b_set = skill_tokens[sname]["body"]
            raw_score = sum(2.8 if t in d_set else (1.0 if t in b_set else 0.0) for t in q_toks)
            specificity = 1.08 if sname != "cad-operations" else 0.92
            scored.append((raw_score * specificity, sname))
        scored.sort(key=lambda x: -x[0])
        ranked_names = [name for _, name in scored]

        exp_skills = tuple(sc["expected_skills"])
        top1_ok = ranked_names[0] in exp_skills
        top2_ok = any(r in exp_skills for r in ranked_names[:2])
        if top1_ok:
            top1_hits += 1
        if top2_ok:
            top2_hits += 1

        dom = sc["domain"]
        dom_tools = domain_groups.get(dom, set(tools_map.keys()))
        exp_tools = tuple(sc["expected_tools"])
        tools_ok = all((t in tools_map) and (t in dom_tools) for t in exp_tools)
        if tools_ok:
            toolchain_hits += 1

        scenario_results.append(
            {
                "id": sc["id"],
                "domain": dom,
                "top2_predicted_skills": ranked_names[:2],
                "expected_skills": list(exp_skills),
                "top1_ok": top1_ok,
                "top2_ok": top2_ok,
                "expected_tools": list(exp_tools),
                "toolchain_covered_in_domain": tools_ok,
            }
        )

    n_sc = len(EVAL_SCENARIOS)
    full_chars = sum(len(k) + len(v) + 260 for k, v in tools_map.items())
    avg_dom_chars = (
        sum(
            sum(len(t) + len(tools_map.get(t, "")) + 260 for t in grp)
            for grp in domain_groups.values()
        )
        / max(len(domain_groups), 1)
    )
    reduction_pct = (1.0 - (avg_dom_chars / max(full_chars, 1))) * 100.0 if domain_groups else 0.0

    top1_acc = top1_hits / max(n_sc, 1)
    top2_rec = top2_hits / max(n_sc, 1)
    tc_cov = toolchain_hits / max(n_sc, 1)

    return {
        "status": "passed" if (top1_acc >= 0.85 and top2_rec >= 0.95 and tc_cov == 1.0) else "failed",
        "skill_count": len(skills),
        "registered_tool_count": len(tools_map),
        "domain_group_count": len(domain_groups),
        "scenario_count": n_sc,
        "top1_skill_accuracy": round(top1_acc, 4),
        "top2_skill_recall": round(top2_rec, 4),
        "toolchain_coverage": round(tc_cov, 4),
        "domain_token_reduction_pct": round(reduction_pct, 2),
        "scenarios": scenario_results,
    }
