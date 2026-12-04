"""End-to-end integration tests verifying all 4 Skill optimizations (`v2.18`):
1. Global companion skill relative-link rewriting (`verify_no_broken_markdown_links`) + CWD-independent `cad-skill` CLI subcommands (`generate-sld`, `audit-sld`, `generate-pavement`, `generate-wwtp`, `bridge-suite`);
2. External real-world DXF `INSERT` block-hole scope confirmation (`ask` -> `single_instance` vs `block_definition`), in-place `ATTRIB` text editing, and `DIMLFAC` scaled-modelspace hole/dimension revision;
3. Declarative `AssemblyMateSpec` across `flange_bolted_joint` (`GB/T 5782`), `bearing_cap_assembly` (`GB/T 70.1`), and `drilling_jig` interactive engineer decision overrides;
4. Studio UI `<script>` syntax validation, `resolveEffectiveBriefWithContinuation2D` multi-turn `schematic_only` continuation, and `renderCoupledAssemblyImpactCard` rendering.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core import cli
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import render_studio_html
from importlib.resources import files as _resource_files

# Shared Studio helpers (esc / apiErrorText / readJsonSafe) that extracted JS snippets depend on.
STUDIO_CORE_UTILS_JS = (
    _resource_files("cad_skill_core.web_assets").joinpath("assets/studio/core-utils.js").read_text(encoding="utf-8")
)
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.scope_learning import detect_hole_groups_and_propose_scope

REPO_ROOT = Path(__file__).resolve().parents[4]


def _load_sync_script():
    p = REPO_ROOT / "scripts" / "sync_agent_skills.py"
    spec = importlib.util.spec_from_file_location("_test_sync_agent_skills", p)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_opt1_global_skill_zero_broken_links_and_external_cwd_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify flattened global skills have 0 broken links and CLI subcommands succeed from an external CWD."""
    sync_mod = _load_sync_script()
    mock_global_root = tmp_path / "mock_codex_skills"
    installed = sync_mod.sync_global_skill_roots([mock_global_root])
    names = installed[str(mock_global_root)]
    assert "cad-operations" in names
    assert len(names) == 10  # router + 9 companion skills

    for skill_name in names:
        broken = sync_mod.verify_no_broken_markdown_links(mock_global_root / skill_name)
        assert broken == [], f"Broken links in {skill_name}: {broken}"

    # Run CLI subcommands from an external project directory with NO `scripts/` or `examples/`
    ext_cwd = tmp_path / "external_engineering_project"
    ext_cwd.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(ext_cwd)

    assert cli.main(["generate-sld", "--out", str(ext_cwd / "sld_out"), "--stem", "station_sld", "--json"]) == 0
    assert (ext_cwd / "sld_out" / "station_sld.dxf").is_file()
    assert cli.main(["audit-sld", str(ext_cwd / "sld_out" / "station_sld.dxf"), "--expect", "110kV=6", "--expect", "主变=2", "--json"]) == 0

    assert cli.main(["generate-pavement", "--out", str(ext_cwd / "pav_out"), "--json"]) == 0
    assert (ext_cwd / "pav_out" / "主干路沥青混凝土路面结构图.dxf").is_file()

    assert cli.main(["generate-wwtp", "--out", str(ext_cwd / "wwtp_out"), "--json"]) == 0
    assert (ext_cwd / "wwtp_out" / "wwtp_hydraulic_elevation.dxf").is_file()

    assert cli.main(["bridge-suite", "--out", str(ext_cwd / "bridge_out"), "--json"]) == 0
    assert (ext_cwd / "bridge_out" / "bridge_calculation_book.md").is_file()
    assert len(list((ext_cwd / "bridge_out").rglob("*.dxf"))) >= 15


def test_opt2_external_dxf_insert_holes_attrib_and_dimlfac(tmp_path: Path) -> None:
    """Verify INSERT block hole confirmation/explode/def-update, ATTRIB in-place edit, and DIMLFAC=2.0 hole resize."""
    # 2A. INSERT block referenced twice (`ask` -> `single_instance` vs `block_definition`)
    blk_dxf = tmp_path / "dual_insert_pads.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    blk = doc.blocks.new("STD_MOUNT_PAD")
    blk.add_lwpolyline([(-25, -25), (25, -25), (25, 25), (-25, 25)], close=True, dxfattribs={"layer": "OUTLINE"})
    blk.add_circle((0.0, 0.0), 6.0, dxfattribs={"layer": "OUTLINE"})  # Ø12 hole inside block
    msp = doc.modelspace()
    ins_left = msp.add_blockref("STD_MOUNT_PAD", (-80.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    ins_right = msp.add_blockref("STD_MOUNT_PAD", (80.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    h_left = str(ins_left.dxf.handle).upper()
    h_right = str(ins_right.dxf.handle).upper()
    doc.saveas(blk_dxf)

    scope_info = detect_hole_groups_and_propose_scope(blk_dxf, picked_handles=[h_left], prompt_text="把孔扩到 Ø18")
    assert scope_info["block_reference_info"] is not None
    assert scope_info["block_reference_info"]["total_instances"] == 2
    assert scope_info["block_reference_info"]["requires_block_scope_choice"] is True

    # Default `ask` must request confirmation instead of mutating silently
    ask_res = execute_nl_region_revision(
        blk_dxf,
        tmp_path / "blk_ask",
        "把安装孔扩到 Ø18",
        candidate_handles=[h_left],
    )
    assert ask_res["mode"] == "block_scope_confirmation"
    assert ask_res["status"] == "confirmation_required"
    assert ask_res["output_path"] is None

    # `single_instance`: explodes ONLY left instance -> Ø18, right instance stays unexploded INSERT @ Ø12
    single_res = execute_nl_region_revision(
        blk_dxf,
        tmp_path / "blk_single",
        "把安装孔扩到 Ø18",
        candidate_handles=[h_left],
        block_edit_mode="single_instance",
    )
    assert single_res["status"] == "applied"
    d_single = ezdxf.readfile(single_res["output_path"])
    assert h_left not in {str(e.dxf.handle).upper() for e in d_single.modelspace()}
    right_still_ins = d_single.entitydb[h_right]
    assert right_still_ins.dxftype() == "INSERT"
    right_virt_d = [2.0 * float(ve.dxf.radius) for ve in right_still_ins.virtual_entities() if ve.dxftype() == "CIRCLE"]
    assert right_virt_d == [pytest.approx(12.0)]
    exploded_circles = [2.0 * float(e.dxf.radius) for e in d_single.modelspace().query("CIRCLE")]
    assert exploded_circles == [pytest.approx(18.0)]

    # `block_definition`: updates block definition so BOTH instances stay INSERT and measure Ø18
    def_res = execute_nl_region_revision(
        blk_dxf,
        tmp_path / "blk_def",
        "把安装孔扩到 Ø18",
        candidate_handles=[h_left],
        block_edit_mode="block_definition",
    )
    assert def_res["status"] == "applied"
    d_def = ezdxf.readfile(def_res["output_path"])
    for ih in (h_left, h_right):
        ie = d_def.entitydb[ih]
        assert ie.dxftype() == "INSERT"
        vd = [2.0 * float(ve.dxf.radius) for ve in ie.virtual_entities() if ve.dxftype() == "CIRCLE"]
        assert vd == [pytest.approx(18.0)]

    # 2B. ATTRIB in-place text replacement on unexploded title block INSERT
    tb_dxf = tmp_path / "title_attrib.dxf"
    doc_tb = ezdxf.new("R2018", setup=True)
    doc_tb.units = 4
    tb_blk = doc_tb.blocks.new("GB_TITLE_BLOCK")
    tb_blk.add_lwpolyline([(0, 0), (180, 0), (180, 56), (0, 56)], close=True)
    tb_ins = doc_tb.modelspace().add_blockref("GB_TITLE_BLOCK", (230.0, 10.0))
    tb_ins.add_attrib("DWG_NO", "OLD-01", (260.0, 20.0))
    tb_ins.add_attrib("MATERIAL", "Q235B", (340.0, 20.0))
    tb_ins.add_attrib("TITLE", "定位支座", (260.0, 40.0))
    tb_h = str(tb_ins.dxf.handle).upper()
    doc_tb.saveas(tb_dxf)

    r_dwg = execute_nl_region_revision(tb_dxf, tmp_path / "tb_rev1", "图号改为 JZ-99-08", candidate_handles=[tb_h])
    assert r_dwg["status"] == "applied"
    r_mat = execute_nl_region_revision(
        Path(r_dwg["output_path"]),
        tmp_path / "tb_rev2",
        "把 Q235B 改成 42CrMo",
        candidate_handles=[tb_h],
    )
    assert r_mat["status"] == "applied"
    re_tb = ezdxf.readfile(r_mat["output_path"]).entitydb[tb_h]
    assert re_tb.dxftype() == "INSERT"
    att_map = {str(a.dxf.tag): str(a.dxf.text) for a in re_tb.attribs}
    assert att_map == {"DWG_NO": "JZ-99-08", "MATERIAL": "42CrMo", "TITLE": "定位支座"}

    # 2C. 1:2 scaled modelspace DXF with `dimlfac = 2.0` (Ø12 hole drawn as r=3.0 -> resize to Φ18 => r=4.5, text='⌀18')
    sc_dxf = tmp_path / "half_scale_dimlfac.dxf"
    doc_sc = ezdxf.new("R2018", setup=True)
    doc_sc.units = 4
    doc_sc.header["$INSUNITS"] = 4
    doc_sc.header["$DIMLFAC"] = 2.0
    doc_sc.dimstyles.add("HALF_SCALE", dxfattribs={"dimlfac": 2.0})
    msp_sc = doc_sc.modelspace()
    c_sc = msp_sc.add_circle((50.0, 40.0), 3.0, dxfattribs={"layer": "OUTLINE"})  # geom d=6.0 -> nominal Ø12
    c_sc_h = str(c_sc.dxf.handle).upper()
    dim_sc = msp_sc.add_diameter_dim(
        center=(50.0, 40.0),
        radius=3.0,
        angle=35.0,
        text="⌀12",
        dimstyle="HALF_SCALE",
        dxfattribs={"layer": "DIM"},
    )
    dim_sc.render()
    dim_sc_h = str(dim_sc.dimension.dxf.handle).upper()
    doc_sc.saveas(sc_dxf)

    r_sc = execute_nl_region_revision(sc_dxf, tmp_path / "sc_rev", "把孔改成 Φ18", candidate_handles=[c_sc_h])
    assert r_sc["status"] == "applied"
    re_sc = ezdxf.readfile(r_sc["output_path"])
    assert float(re_sc.entitydb[c_sc_h].dxf.radius) == pytest.approx(4.5)  # 2 * 4.5 * dimlfac(2.0) == 18.0!
    assert str(re_sc.entitydb[dim_sc_h].dxf.text) == "⌀18"


def test_opt3_declarative_assembly_families_and_engineer_decision_override(tmp_path: Path) -> None:
    """Verify `flange_bolted_joint`, `bearing_cap_assembly`, and 1-click engineer decision override via HTTP."""
    app = create_mcp_http_app(tmp_path / "asm_ws")
    client = TestClient(app)
    try:
        # 1. Dual-Flange Through-Bolted Joint (`GB/T 5782` hex bolt + `GB/T 6170` nut)
        f0 = client.post("/api/v1/fixture/propagate-change", json={"assembly_family": "flange_bolted_joint"}).json()
        assert f0["status"] == "passed"
        assert f0["solved_state"]["fastener_spec_str"] == "GB/T 5782 M12×65"

        f1 = client.post(
            "/api/v1/fixture/propagate-change",
            json={
                "baseline_task_id": f0["task_id"],
                "change_prompt": "把法兰盘加厚 4 mm",
            },
        ).json()
        assert f1["status"] == "passed"
        assert f1["assembly_family"] == "flange_bolted_joint"
        assert "bolt_circle_pattern" in f1["reused_steps"]
        assert f1["solved_state"]["fastener_spec_str"] == "GB/T 5782 M12×75"
        assert len(f1["engineer_confirmation_required"][0]["decision_options"]) == 2

        # 2. Bearing Housing + Through-Cap Assembly (`GB/T 70.1` socket cap screws + shim)
        b0 = client.post("/api/v1/fixture/propagate-change", json={"assembly_family": "bearing_cap_assembly"}).json()
        assert b0["status"] == "passed"
        assert b0["solved_state"]["fastener_spec_str"] == "GB/T 70.1 M8×25"

        b1 = client.post(
            "/api/v1/fixture/propagate-change",
            json={
                "baseline_task_id": b0["task_id"],
                "change_prompt": "把轴承透盖凸缘加厚 5 mm",
            },
        ).json()
        assert b1["status"] == "passed"
        assert "cap_screw_bolt_circle" in b1["reused_steps"]
        assert b1["solved_state"]["fastener_spec_str"] == "GB/T 70.1 M8×30"

        # 3. Drilling Jig 1-click Engineer Decision Override: deepen counterbore 8.5 -> 13.5 mm to keep stock M8×30!
        j0 = client.post("/api/v1/fixture/propagate-change", json={"assembly_family": "drilling_jig"}).json()
        j1 = client.post(
            "/api/v1/fixture/propagate-change",
            json={"baseline_task_id": j0["task_id"], "change_prompt": "把这套夹具的底板加厚 5 mm"},
        ).json()
        assert j1["solved_state"]["fastener_spec_str"] == "GB/T 70.1 M8×35"
        opt_deepen = j1["engineer_confirmation_required"][0]["decision_options"][1]
        assert opt_deepen["option_id"] == "deepen_cbore_keep_stock_screw"

        j2 = client.post(
            "/api/v1/fixture/propagate-change",
            json={
                "baseline_task_id": j1["task_id"],
                "parameter_updates": opt_deepen["parameter_updates"],
            },
        ).json()
        assert j2["status"] == "passed"
        assert j2["solved_state"]["fastener_spec_str"] == "GB/T 70.1 M8×30"
        assert j2["solved_state"]["cbore_depth_mm"] == pytest.approx(13.5)
    finally:
        app.state.job_manager.shutdown()


def test_opt4_studio_js_syntax_continuation_and_coupled_impact_card(tmp_path: Path) -> None:
    """Verify `/studio` JS syntax (`node --check`), multi-turn `schematic_only` continuation, and coupled impact card."""
    node = shutil.which("node")
    assert node is not None, "node is required to validate Studio frontend JS"

    html = render_studio_html()
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL)
    main_js = max(scripts, key=len)
    js_file = tmp_path / "studio_check.js"
    js_file.write_text(main_js, encoding="utf-8")

    chk = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, check=False)
    assert chk.returncode == 0, chk.stderr

    # Extract and test `resolveEffectiveBriefWithContinuation2D` and `renderCoupledAssemblyImpactCard` in Node
    harness = tmp_path / "run_opt4_vm.js"
    harness.write_text(
        f"""
const fs = require('fs');
const src = fs.readFileSync({json.dumps(str(js_file))}, 'utf8');
const iStart = src.indexOf('let lastPreflightCompile2D = null;');
const iEnd = src.indexOf('function fmtProvVal2D(p)');
const snippet = {json.dumps(STUDIO_CORE_UTILS_JS + chr(10))} + src.slice(iStart, iEnd);

const decisionBtns = [{{ dataset: {{ ci: '0', opt: '0' }}, onclick: null }}];
const dom = {{
  asmCoupledImpactCard: {{ style: {{ display: 'none' }}, className: '', innerHTML: '', querySelectorAll: () => decisionBtns }},
  m2dBrief: {{ value: '' }}
}};
global.document = {{ getElementById: (id) => dom[id] || null }};
eval(snippet + `
  pendingSchematicContext2D = {{ baseBrief: '画一个直齿圆柱齿轮，模数 3，齿数 28', unconfirmedParams: ['face_width', 'bore_diameter'] }};
  const rFollow = resolveEffectiveBriefWithContinuation2D('齿宽 30，轴孔 25');
  const rNewPart = resolveEffectiveBriefWithContinuation2D('画一个连接法兰，外径 150，内孔 50');
  renderCoupledAssemblyImpactCard({{
    rebuilt_steps: ['base_plate_solid', 'fastener_mates_and_selection'],
    reused_steps: ['mounting_hole_pattern'],
    solved_state: {{ fastener_spec_str: 'GB/T 70.1 M8×35', total_assembled_height_mm: 45 }},
    auto_updated_items: [{{ before: '18 mm', after: '23 mm', detail_zh: '底板加厚' }}],
    engineer_confirmation_required: [{{
      affected_feature: '沉孔深度策略',
      current_handling_zh: '保持 8.5 mm',
      engineer_question_zh: '是否加深沉孔？',
      decision_options: [{{ option_id: 'deepen', label_zh: '加深沉孔至 13.5 mm', parameter_updates: {{ cbore_depth_override_mm: 13.5 }} }}]
    }}]
  }});
  let captured = null;
  applyEngineerDecisionOverride = (u, l) => {{ captured = {{ u, l }}; }};
  if (typeof decisionBtns[0].onclick === 'function') decisionBtns[0].onclick();
  console.log(JSON.stringify({{
    rFollow,
    rNewPart,
    cardDisplay: dom.asmCoupledImpactCard.style.display,
    cardHasReused: dom.asmCoupledImpactCard.innerHTML.includes('mounting_hole_pattern'),
    cardHasDecisionBtn: dom.asmCoupledImpactCard.innerHTML.includes('data-ci="0"') && !dom.asmCoupledImpactCard.innerHTML.includes("onclick='"),
    captured
  }}));
`);
""",
        encoding="utf-8",
    )
    out = subprocess.run([node, str(harness)], capture_output=True, text=True, check=True)
    res = json.loads(out.stdout.strip())
    assert res["rFollow"]["was_continued"] is True
    assert res["rFollow"]["markdown_text"] == "画一个直齿圆柱齿轮，模数 3，齿数 28"
    assert res["rFollow"]["supplemental_text"] == "齿宽 30，轴孔 25"
    assert res["rNewPart"]["was_continued"] is False
    assert res["cardDisplay"] == "block"
    assert res["cardHasReused"] is True
    assert res["cardHasDecisionBtn"] is True
    # Decision buttons are bound via closures (no JSON serialised into inline onclick attributes).
    assert res["captured"] == {"u": {"cbore_depth_override_mm": 13.5}, "l": "加深沉孔至 13.5 mm"}


def test_gpt_p1_fastener_table_overflow_blocks_acceptance(tmp_path: Path) -> None:
    """GPT Review P1-1: flange_thickness=55 mm exceeds GB/T 5782 M12 max length (120 mm vs 136.275 mm needed) -> must fail, never pass."""
    from cad_skill_core.modeling3d.assembly_mates import verify_fastener_stack_independently

    app = create_mcp_http_app(tmp_path / "overflow_ws")
    client = TestClient(app)
    try:
        r_over = client.post(
            "/api/v1/fixture/propagate-change",
            json={
                "assembly_family": "flange_bolted_joint",
                "baseline_config": {"flange_thickness": 55.0},
            },
        )
        assert r_over.status_code == 200, r_over.text
        d_over = r_over.json()
        assert d_over["status"] == "failed"
        assert d_over["solved_state"]["fastener_available"] is False
        assert d_over["solved_state"]["selected_length_mm"] is None
        assert d_over["solved_state"]["fastener_spec_str"] == "无可用规格"
        assert d_over["solved_state"]["actual_engagement_or_protrusion_mm"] == pytest.approx(-11.9, abs=0.05)
        assert d_over["verification"]["fastener_spec_available_ok"] is False
        assert d_over["verification"]["fastener_engagement_or_protrusion_ok"] is False
        assert d_over["verification"]["passed"] is False
        assert any("无可用" in msg or "120" in msg for msg in d_over["failure_reasons"])

        # Independent check must also catch a forced short length (120 mm on 113 mm grip -> -11.9 mm protrusion)
        ind_bad = verify_fastener_stack_independently(
            standard_kind="through_hex_bolt_gbt5782",
            fastener_spec_str="GB/T 5782 M12×120",
            selected_length_mm=120,
            grip_thickness_mm=113.0,
            washer_stack_mm=8.1,
            nut_height_mm=10.8,
            min_required_engagement_or_protrusion_mm=4.375,
        )
        assert ind_bad["passed"] is False
        assert ind_bad["recomputed_engagement_or_protrusion_mm"] == pytest.approx(-11.9, abs=0.05)

        # Applying the suggested M20 remedy brings required length (142.35 mm) within M20 table max (150 mm) -> passes!
        remedy_opt = d_over["engineer_confirmation_required"][0]["decision_options"][0]
        r_fixed = client.post(
            "/api/v1/fixture/propagate-change",
            json={
                "baseline_task_id": d_over["task_id"],
                "parameter_updates": remedy_opt["parameter_updates"],
            },
        ).json()
        assert r_fixed["status"] == "passed"
        assert r_fixed["solved_state"]["fastener_spec_str"] == "GB/T 5782 M20×150"
    finally:
        app.state.job_manager.shutdown()


def test_gpt_p1_mates_measured_from_reopened_multipart_3d_and_single_body_flagged(tmp_path: Path) -> None:
    """GPT Review P1-2: mate verifier must measure contact gap & coaxiality from reopened multi-part 3D files and flag single-body exports."""
    from cad_skill_core.modeling3d.assembly_mates import (
        FLANGE_JOINT_MATE_SPEC,
        FlangeBoltedJointConfig,
        _build_flange_joint_3d_parts,
        propagate_generalized_assembly_change,
        solve_fastener_stack,
        verify_mates_from_exported_3d,
    )
    from cad_skill_core.modeling3d.exporters import export_assembly_glb, export_glb, transform_solid_mesh
    from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
    from cad_skill_core.modeling3d.models import Flange3D

    # 1. Multi-part export contains all 4 independent solids in both GLB and STEP with measured 0.0 residual
    rep = propagate_generalized_assembly_change(tmp_path / "flj_multi", assembly_family="flange_bolted_joint")
    assert rep["status"] == "passed"
    mv = rep["solved_state"]["mate_verification"]
    assert mv["verified"] is True
    assert mv["exported_glb_parts"] == ["gasket", "lower_flange", "upper_flange", "washer_and_nut"]
    assert mv["exported_step_parts"] == ["gasket", "lower_flange", "upper_flange", "washer_and_nut"]
    assert all(m["verified"] is True and m["residual_mm"] == pytest.approx(0.0, abs=1e-4) for m in rep["solved_state"]["mates"])

    # 2. Single merged `Flange3D` export must NOT report verified zero-residual mates!
    single_mesh = build_solid_mesh(
        Flange3D(
            kind="flange_3d",
            outer_diameter=205.0,
            bore_diameter=89.0,
            thickness=39.0,
            hub_diameter=112.0,
            hub_height=40.0,
            bolt_circle_diameter=160.0,
            hole_count=8,
            hole_diameter=14.0,
            source_id="s1",
        )
    )
    single_glb = export_glb(single_mesh, tmp_path / "merged_single.glb", name="FLJ_MERGED")
    single_ver = verify_mates_from_exported_3d(single_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert single_ver["verified"] is False
    assert single_ver["passed"] is False
    assert single_ver["status"] == "unverified_equivalent_single_body"
    assert "装配配合未验证" in single_ver["summary_zh"]

    # 3. Perturbing `gasket` in exported GLB (+0.75 mm Z gap, +0.40 mm X coaxial shift) must be caught from disk!
    cfg = FlangeBoltedJointConfig()
    fstack = solve_fastener_stack(FLANGE_JOINT_MATE_SPEC.fastener_rule, cfg.fastener_size, grip_thickness_mm=39.0)
    parts = _build_flange_joint_3d_parts(cfg, fstack, circle_segments=48)
    perturbed = [
        (name, transform_solid_mesh(mesh, translate=(0.40, 0.0, 0.75)), rgba) if name == "gasket" else (name, mesh, rgba)
        for name, mesh, rgba in parts
    ]
    bad_glb = export_assembly_glb(perturbed, tmp_path / "perturbed.glb")
    bad_ver = verify_mates_from_exported_3d(bad_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert bad_ver["verified"] is True
    assert bad_ver["passed"] is False
    m0 = bad_ver["mates"][0]  # lower_flange.raised_face <-> gasket.bottom_face
    assert m0["contact_gap_mm"] == pytest.approx(0.75, abs=1e-3)
    assert m0["axis_offset_mm"] == pytest.approx(0.40, abs=1e-3)


def test_gpt_p1_studio_block_revision_syncs_download_bar_and_verifies_sha256(tmp_path: Path) -> None:
    """GPT Review P1-3: block confirmation revision must update `#artifactBar`, diff pair, and detect hash mismatch."""
    node = shutil.which("node")
    assert node is not None
    html = render_studio_html()
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.DOTALL)
    main_js = max(scripts, key=len)
    js_file = tmp_path / "studio_p1_3.js"
    js_file.write_text(main_js, encoding="utf-8")

    vm_script = tmp_path / "run_p1_3_vm.js"
    vm_script.write_text(
        f"""
const fs = require('fs');
const src = fs.readFileSync({json.dumps(str(js_file))}, 'utf8');
const i0 = src.indexOf('function syncVersionButtons2D()');
const i1 = src.indexOf('function findClickedPinIndex2D');
const snippet = {json.dumps(STUDIO_CORE_UTILS_JS + chr(10))} + src.slice(i0, i1);

function makeEl() {{
  return {{
    style: {{ display: 'none', opacity: '1' }},
    className: '',
    _html: '',
    set innerHTML(v) {{ this._html = v; if (v === '') this.children = []; }},
    get innerHTML() {{ return this._html; }},
    textContent: '',
    disabled: false,
    dataset: {{}},
    children: [],
    classList: {{ toggle: () => {{}} }},
    appendChild(ch) {{ this.children.push(ch); }}
  }};
}}
const els = {{
  artifactBar: makeEl(),
  auditBadges: makeEl(),
  btnQuickDiff2D: makeEl(),
  btnLegacyClean2D: makeEl(),
  versionBadge2D: makeEl(),
  btnUndo2D: makeEl(),
  btnRedo2D: makeEl(),
  btnVectorDiff2D: makeEl()
}};
global.document = {{
  getElementById: (id) => els[id] || null,
  createElement: (tag) => makeEl()
}};
let cadScene = null, lastTaskData = null, revState = {{}}, activeTab = 'mech2d', lastNlDiffPair = null;
let versionStack2D = [], versionCursor2D = -1, currentVectorDiff2D = null, vectorDiffActive2D = false;
let legacyAuditIssues2D = [], highlightedHandle = null, highlightedHandleSet = null;
let lastAlert = null;
function setAlert(msg, kind) {{ lastAlert = {{ msg, kind }}; }}
function renderLayerPanel() {{}}
function draw2DScene() {{}}
function closePromptPill2D() {{}}
function appendRubricBadge() {{}}
function authHeaders() {{ return {{}}; }}

eval(snippet + `
  // Seed v0 with an old download chip
  const v0Art = [{{ name: 'base.dxf', size: 2048, sha256: 'sha_v0_old', download_url: '/dl/v0' }}];
  renderArtifactBar2D(v0Art, 'sha_v0_old');
  initVersionStack2D('/ws/base.dxf', {{ sha256: 'sha_v0_old', primitives: [] }}, 'sha_v0_old', 'v0 原图', v0Art);

  // Simulate block-confirmation revision response (res2)
  const syncOk = applyNlRevisionResultToStudio2D({{
    task_id: 'task_blk_v1',
    action: 'resize_single_insert_circle',
    source_dxf_path: '/ws/base.dxf',
    output_path: '/ws/rev1.dxf',
    summary_zh: '块改图成功',
    scene: {{ sha256: 'sha_v1_new', primitives: [] }},
    inventory: {{ sha256: 'sha_v1_new', units: 'mm', entities: [] }},
    artifacts: [{{ name: 'revised.dxf', size: 4096, sha256: 'sha_v1_new', download_url: '/dl/v1' }}]
  }}, {{ defaultActionLabel: '块改图', upsertPinFn: () => 1 }});

  const v1ChipSha = els.artifactBar.children[0]?.dataset?.sha256;
  const diffBtnShown = els.btnQuickDiff2D.style.display === 'inline-block';

  // Undo back to v0 -> download bar must switch back to v0's artifact sha256!
  applyVersionNode2D(0);
  const undoChipSha = els.artifactBar.children[0]?.dataset?.sha256;

  // Simulate out-of-sync artifact sha256 -> must warn!
  const syncBad = applyNlRevisionResultToStudio2D({{
    task_id: 'task_mismatch',
    output_path: '/ws/rev2.dxf',
    scene: {{ sha256: 'sha_canvas_2', primitives: [] }},
    artifacts: [{{ name: 'revised.dxf', size: 4096, sha256: 'sha_stale_wrong', download_url: '/dl/stale' }}]
  }});

  console.log(JSON.stringify({{ syncOk, v1ChipSha, diffBtnShown, undoChipSha, syncBad, lastAlert }}));
`);
""",
        encoding="utf-8",
    )
    out = subprocess.run([node, str(vm_script)], capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    res = json.loads(out.stdout.strip())
    assert res["syncOk"]["synced"] is True
    assert res["v1ChipSha"] == "sha_v1_new"
    assert res["diffBtnShown"] is True
    assert res["undoChipSha"] == "sha_v0_old"
    assert res["syncBad"]["synced"] is False
    assert res["lastAlert"]["kind"] == "warn"


def test_gpt_p2_multi_select_insert_blocks_updates_every_selected_block(tmp_path: Path) -> None:
    """GPT Review P2-4: selecting A and B block instances together must update BOTH A and B, never only [0]."""
    # Case A: Two distinct block definitions A and B with Ø10 holes -> both must become Ø18
    ab_dxf = tmp_path / "two_blocks_ab.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    for bname in ("BLK_A", "BLK_B"):
        blk = doc.blocks.new(bname)
        blk.add_lwpolyline([(-20, -20), (20, -20), (20, 20), (-20, 20)], close=True, dxfattribs={"layer": "OUTLINE"})
        blk.add_circle((0.0, 0.0), 5.0, dxfattribs={"layer": "OUTLINE"})  # Ø10
    msp = doc.modelspace()
    ins_a = msp.add_blockref("BLK_A", (-50.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    ins_b = msp.add_blockref("BLK_B", (50.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    ha, hb = str(ins_a.dxf.handle).upper(), str(ins_b.dxf.handle).upper()
    doc.saveas(ab_dxf)

    res_ab = execute_nl_region_revision(
        ab_dxf,
        tmp_path / "ab_out",
        "把孔径改为 Ø18",
        candidate_handles=[ha, hb],
    )
    assert res_ab["status"] == "applied"
    d_ab = ezdxf.readfile(res_ab["output_path"])
    for h in (ha, hb):
        ent = d_ab.entitydb[h]
        v_diams = [2.0 * float(ve.dxf.radius) for ve in ent.virtual_entities() if ve.dxftype() == "CIRCLE"]
        assert v_diams == [pytest.approx(18.0)]

    # Case B: 4 instances of `STD_PAD` (Ø10), selecting 2 instances (`h1`, `h2`) while `h3`, `h4` remain unselected
    quad_dxf = tmp_path / "quad_pads.dxf"
    doc_q = ezdxf.new("R2018", setup=True)
    doc_q.units = 4
    doc_q.header["$INSUNITS"] = 4
    blk_q = doc_q.blocks.new("STD_PAD")
    blk_q.add_circle((0.0, 0.0), 5.0, dxfattribs={"layer": "OUTLINE"})
    msp_q = doc_q.modelspace()
    q_handles = [
        str(msp_q.add_blockref("STD_PAD", (x * 40.0, 0.0), dxfattribs={"layer": "OUTLINE"}).dxf.handle).upper()
        for x in range(4)
    ]
    doc_q.saveas(quad_dxf)

    ask_q = execute_nl_region_revision(
        quad_dxf,
        tmp_path / "quad_ask",
        "把孔扩到 Ø18",
        candidate_handles=q_handles[:2],
    )
    assert ask_q["mode"] == "block_scope_confirmation"
    assert ask_q["block_reference_info"]["selected_insert_handles"] == q_handles[:2]

    single_q = execute_nl_region_revision(
        quad_dxf,
        tmp_path / "quad_single",
        "把孔扩到 Ø18",
        candidate_handles=q_handles[:2],
        block_edit_mode="single_instance",
    )
    assert single_q["status"] == "applied"
    d_sq = ezdxf.readfile(single_q["output_path"])
    # Both selected instances exploded to Ø18 circles; both unselected instances stay INSERT @ Ø10
    exp_diams = sorted(2.0 * float(c.dxf.radius) for c in d_sq.modelspace().query("CIRCLE"))
    assert exp_diams == [pytest.approx(18.0), pytest.approx(18.0)]
    for uh in q_handles[2:]:
        uent = d_sq.entitydb[uh]
        assert uent.dxftype() == "INSERT"
        assert [2.0 * float(ve.dxf.radius) for ve in uent.virtual_entities() if ve.dxftype() == "CIRCLE"] == [
            pytest.approx(10.0)
        ]


def test_gpt_p2_dag_dirty_closure_permutation_invariant_and_validates_graph() -> None:
    """GPT Review P2-5: declaring dependent steps before upstream steps or shuffling nodes must produce identical results."""
    import random

    from cad_skill_core.modeling3d.assembly_mates import (
        DAGStepSpec,
        FLANGE_JOINT_MATE_SPEC,
        compute_dag_dirty_closure,
        validate_and_sort_dag,
    )

    # Reverse declaration order: `bom` declared BEFORE `body`
    reversed_dag = [
        DAGStepSpec(step_id="deliverables", title_zh="出图", depends_on_steps=("bom", "body")),
        DAGStepSpec(step_id="bom", title_zh="明细表", depends_on_steps=("body",)),
        DAGStepSpec(step_id="body", title_zh="本体", param_inputs=("thickness",)),
        DAGStepSpec(step_id="hole_grid", title_zh="孔阵", param_inputs=("pitch",)),
    ]
    res_rev = compute_dag_dirty_closure(reversed_dag, ["thickness"])
    assert set(res_rev["rebuilt_steps"]) == {"body", "bom", "deliverables"}
    assert res_rev["reused_steps"] == ["hole_grid"]
    assert res_rev["rebuilt_steps"].index("body") < res_rev["rebuilt_steps"].index("bom") < res_rev["rebuilt_steps"].index("deliverables")

    # Shuffling `FLANGE_JOINT_MATE_SPEC.dag_nodes` across 20 random permutations must yield identical output
    baseline = compute_dag_dirty_closure(FLANGE_JOINT_MATE_SPEC.dag_nodes, ["flange_thickness"])
    rng = random.Random(20261130)
    nodes_list = list(FLANGE_JOINT_MATE_SPEC.dag_nodes)
    for _ in range(20):
        shuffled = list(nodes_list)
        rng.shuffle(shuffled)
        assert compute_dag_dirty_closure(shuffled, ["flange_thickness"]) == baseline

    # Unknown dependency and cycle must raise ValueError
    with pytest.raises(ValueError, match="unknown step"):
        validate_and_sort_dag([DAGStepSpec(step_id="bom", title_zh="明细表", depends_on_steps=("missing_body",))])
    with pytest.raises(ValueError, match="cycle"):
        validate_and_sort_dag(
            [
                DAGStepSpec(step_id="a", title_zh="A", depends_on_steps=("b",)),
                DAGStepSpec(step_id="b", title_zh="B", depends_on_steps=("a",)),
            ]
        )


def test_gpt_run25_all_five_adversarial_verifications(tmp_path: Path) -> None:
    """GPT Run-25 adversarial acceptance suite covering P1-1, P1-2, P1-3, P2-4, and P2-5."""
    import math
    import shutil
    import struct
    import subprocess

    from cad_skill_core.cli import main as cli_main
    from cad_skill_core.modeling3d.assembly_mates import (
        FLANGE_JOINT_MATE_SPEC,
        FlangeBoltedJointConfig,
        _build_flange_joint_3d_parts,
        verify_mates_from_exported_3d,
    )
    from cad_skill_core.modeling3d.exporters import export_assembly_glb, export_assembly_step, transform_solid_mesh
    from cad_skill_core.modeling3d.fixture_change_engine import propagate_fixture_engineering_change
    from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
    from cad_skill_core.modeling3d.models import Flange3D

    def _mutate_glb_json(src_glb: Path, dst_glb: Path, mutator_fn) -> None:
        raw = src_glb.read_bytes()
        json_len, _ = struct.unpack_from("<II", raw, 12)
        gltf = json.loads(raw[20 : 20 + json_len].decode("utf-8"))
        bin_chunk = raw[20 + json_len :]
        mutator_fn(gltf)
        new_json = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
        new_json += b" " * ((4 - (len(new_json) % 4)) % 4)
        total_len = 20 + len(new_json) + len(bin_chunk)
        hdr = struct.pack("<III", 0x46546C67, 2, total_len) + struct.pack("<II", len(new_json), 0x4E4F534A)
        dst_glb.write_bytes(hdr + new_json + bin_chunk)

    fl_res = propagate_fixture_engineering_change(tmp_path / "fl_base", assembly_family="flange_bolted_joint")
    assert fl_res["status"] == "passed"
    assert fl_res["verification"]["deliverable_format_checks"]["glb"]["mates_passed"] is True
    assert fl_res["verification"]["deliverable_format_checks"]["step"]["mates_passed"] is True

    base_glb = Path(fl_res["deliverables"]["glb_3d_path"])

    # ------------------------------------------------------------------
    # 1) P1-1: 22.5 deg whole-ring rotation of 8 nuts around (0, 0) + hole-count mismatch
    # ------------------------------------------------------------------
    rot_glb = tmp_path / "fl_rot_22_5deg.glb"
    half_rad = math.radians(22.5) / 2.0

    def _rotate_nuts(gltf: dict) -> None:
        for nd in gltf.get("nodes", []):
            if nd.get("name") == "washer_and_nut":
                nd["rotation"] = [0.0, math.sin(half_rad), 0.0, math.cos(half_rad)]

    _mutate_glb_json(base_glb, rot_glb, _rotate_nuts)
    ver_rot = verify_mates_from_exported_3d(rot_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert ver_rot["verified"] is True
    assert ver_rot["passed"] is False
    nut_mate = next(m for m in ver_rot["mates"] if m["mate_id"] == "mate_nut_stack_on_upper_flange_back")
    cfg_def = FlangeBoltedJointConfig()
    exp_chord = 2.0 * (cfg_def.bolt_circle_diameter / 2.0) * math.sin(math.radians(22.5 / 2.0))
    assert nut_mate["status"] == "failed"
    assert nut_mate["axis_offset_mm"] == pytest.approx(exp_chord, abs=0.25)

    # Un-drilled upper flange (0 bolt holes) vs 8 nuts -> must report unverified, NEVER pass via (0,0) fallback
    parts_valid = _build_flange_joint_3d_parts(cfg_def, fl_res["solved_state"])
    z_gasket_top = round(cfg_def.hub_height + cfg_def.flange_thickness + cfg_def.gasket_thickness, 6)
    undrilled_upper = transform_solid_mesh(
        build_solid_mesh(
            Flange3D(
                kind="flange_3d",
                outer_diameter=cfg_def.outer_diameter,
                bore_diameter=cfg_def.bore_diameter,
                thickness=cfg_def.flange_thickness,
                hub_diameter=cfg_def.hub_diameter,
                hub_height=cfg_def.hub_height,
                bolt_circle_diameter=cfg_def.bolt_circle_diameter,
                hole_count=0,
                hole_diameter=0.0,
                source_id="src-undrilled",
            ),
            circle_segments=48,
        ),
        translate=(0.0, 0.0, z_gasket_top),
    )
    parts_undrilled = [
        (pn, undrilled_upper if pn == "upper_flange" else pm, col)
        for pn, pm, col in parts_valid
    ]
    undrilled_glb = export_assembly_glb(parts_undrilled, tmp_path / "fl_undrilled.glb")
    ver_unver = verify_mates_from_exported_3d(undrilled_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert ver_unver["verified"] is False
    assert ver_unver["passed"] is False
    assert ver_unver["status"] == "unverified_hole_pattern_mismatch"

    # ------------------------------------------------------------------
    # 2) P1-2: glTF node `translation` & parent-child `matrix` without touching vertex buffer
    # ------------------------------------------------------------------
    tr_glb = tmp_path / "fl_gasket_tr10.glb"
    _mutate_glb_json(
        base_glb,
        tr_glb,
        lambda g: [nd.update({"translation": [0.0, 0.01, 0.0]}) for nd in g["nodes"] if nd.get("name") == "gasket"],
    )
    ver_tr = verify_mates_from_exported_3d(tr_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert ver_tr["passed"] is False
    assert max(m["contact_gap_mm"] for m in ver_tr["mates"]) == pytest.approx(10.0, abs=1e-3)

    mat_glb = tmp_path / "fl_gasket_parent_mat10.glb"

    def _wrap_gasket_in_parent_matrix(gltf: dict) -> None:
        g_idx = next(i for i, nd in enumerate(gltf["nodes"]) if nd.get("name") == "gasket")
        p_idx = len(gltf["nodes"])
        gltf["nodes"].append(
            {
                "name": "gasket_parent_xform",
                "matrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0.01, 0, 1],
                "children": [g_idx],
            }
        )
        gltf["scenes"][0]["nodes"] = [p_idx if idx == g_idx else idx for idx in gltf["scenes"][0]["nodes"]]

    _mutate_glb_json(base_glb, mat_glb, _wrap_gasket_in_parent_matrix)
    ver_mat = verify_mates_from_exported_3d(mat_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert ver_mat["passed"] is False
    assert max(m["contact_gap_mm"] for m in ver_mat["mates"]) == pytest.approx(10.0, abs=1e-3)

    # ------------------------------------------------------------------
    # 3) P1-3: Missing STEP file + STEP-only +10 mm gasket shift while GLB stays valid
    # ------------------------------------------------------------------
    ver_missing_step = verify_mates_from_exported_3d(
        base_glb,
        FLANGE_JOINT_MATE_SPEC.mates,
        step_path=tmp_path / "nonexistent.step",
    )
    assert ver_missing_step["format_verifications"]["glb"]["mates_passed"] is True
    assert ver_missing_step["format_verifications"]["step"]["file_exists"] is False
    assert ver_missing_step["verified"] is False
    assert ver_missing_step["passed"] is False

    bad_step = export_assembly_step(
        [
            (pn, transform_solid_mesh(pm, translate=(0.0, 0.0, 10.0)) if pn == "gasket" else pm)
            for pn, pm, _ in parts_valid
        ],
        tmp_path / "gasket_shifted_only_in_step.step",
    )
    ver_step_div = verify_mates_from_exported_3d(base_glb, FLANGE_JOINT_MATE_SPEC.mates, step_path=bad_step)
    assert ver_step_div["format_verifications"]["glb"]["mates_passed"] is True
    assert ver_step_div["format_verifications"]["step"]["file_exists"] is True
    assert ver_step_div["format_verifications"]["step"]["parts_complete"] is True
    assert ver_step_div["format_verifications"]["step"]["geometry_measured"] is True
    assert ver_step_div["format_verifications"]["step"]["mates_passed"] is False
    assert ver_step_div["passed"] is False
    assert max(m["step_residual_mm"] for m in ver_step_div["mates"]) == pytest.approx(10.0, abs=1e-3)

    # ------------------------------------------------------------------
    # 4) P2-4: CLI `--baseline-state` inherits `assembly_family` without `--family`
    # ------------------------------------------------------------------
    r0_dir = tmp_path / "cli_flange_r0"
    r1_dir = tmp_path / "cli_flange_r1"
    assert cli_main(["fixture-change", "--family", "flange_bolted_joint", "--out", str(r0_dir), "--json"]) == 0
    assert (
        cli_main(
            [
                "fixture-change",
                "--baseline-state",
                str(r0_dir / "fixture-state.json"),
                "--set",
                "flange_thickness=22",
                "--out",
                str(r1_dir),
                "--json",
            ]
        )
        == 0
    )
    r1_state = json.loads((r1_dir / "fixture-state.json").read_text(encoding="utf-8"))
    assert r1_state["assembly_family"] == "flange_bolted_joint"
    assert r1_state["config"]["flange_thickness"] == 22.0
    assert r1_state["solved_state"]["fastener_spec_str"] == "GB/T 5782 M12×75"

    # Conflicting explicit --family vs baseline-state must fail validation (exit code 2)
    assert (
        cli_main(
            [
                "fixture-change",
                "--family",
                "bearing_cap_assembly",
                "--baseline-state",
                str(r0_dir / "fixture-state.json"),
                "--set",
                "flange_thickness=12",
                "--out",
                str(tmp_path / "cli_conflict"),
                "--json",
            ]
        )
        == 2
    )

    # ------------------------------------------------------------------
    # 5) P2-5: Studio `_repostBlk` stale-scene switch guard (Drawing A -> Drawing B)
    # ------------------------------------------------------------------
    node = shutil.which("node")
    assert node is not None
    studio_html = render_studio_html()
    i_art = studio_html.index("function syncVersionButtons2D()")
    j_art = studio_html.index("function findClickedPinIndex2D")
    i_sub = studio_html.index("async function submitPromptPill2D(")
    j_sub = studio_html.index('document.getElementById("btnQuickDiff2D").onclick')

    js_snip = tmp_path / "studio_p25_snippet.js"
    js_snip.write_text(
        STUDIO_CORE_UTILS_JS + "\n" + studio_html[i_art:j_art] + "\n" + studio_html[i_sub:j_sub],
        encoding="utf-8",
    )
    runner_js = tmp_path / "run_p25_guard.js"
    runner_js.write_text(
        r"""
const fs = require("fs");
const snippet = fs.readFileSync(process.argv[2], "utf8");
function makeEl() {
  return {
    _html: "",
    get innerHTML() { return this._html; },
    set innerHTML(v) { this._html = String(v); if (v === "") this.children = []; },
    textContent: "",
    value: "把孔径改为 Ø18",
    style: { display: "none" },
    disabled: false,
    dataset: {},
    children: [],
    onclick: null,
    classList: { toggle: () => {} },
    appendChild(ch) { this.children.push(ch); }
  };
}
const els = {
  artifactBar: makeEl(),
  auditBadges: makeEl(),
  alertBox: makeEl(),
  pillInput2D: makeEl(),
  btnBlkSingle2D: makeEl(),
  btnBlkAll2D: makeEl(),
  btnQuickDiff2D: makeEl(),
  btnLegacyClean2D: makeEl(),
  versionBadge2D: makeEl(),
  btnUndo2D: makeEl(),
  btnRedo2D: makeEl(),
  btnVectorDiff2D: makeEl()
};
global.document = {
  getElementById: (id) => els[id] || null,
  createElement: () => makeEl()
};
let cadScene = null, lastTaskData = null, revState = {}, activeTab = "mech2d", lastNlDiffPair = null;
let versionStack2D = [], versionCursor2D = -1, currentVectorDiff2D = null, vectorDiffActive2D = false;
let legacyAuditIssues2D = [], highlightedHandle = null, highlightedHandleSet = null;
let activeMarquee2D = null, editingPinIndex2D = null, savedRegionPins2D = [];
let lastAlert = null, fetchCount = 0, resolveSecondFetch = null;
function setAlert(msg, kind) { lastAlert = { msg, kind }; }
function renderLayerPanel() {}
function draw2DScene() {}
function closePromptPill2D() { activeMarquee2D = null; }
function appendRubricBadge() {}
function authHeaders() { return {}; }
async function previewFlangeScope() { return false; }
function renderPinChipsBar2D() {}
function hitTestMarquee2D() { return ["AA1"]; }

global.fetch = async () => {
  fetchCount += 1;
  if (fetchCount === 1) {
    return {
      ok: true,
      json: async () => ({
        mode: "block_scope_confirmation",
        summary_zh: "确认块范围",
        block_reference_info: {
          selected_insert_handles: ["AA1"],
          total_instances: 4,
          all_instance_handles: ["AA1", "AA2", "AA3", "AA4"]
        }
      })
    };
  }
  return await new Promise((resolve) => { resolveSecondFetch = resolve; });
};

eval(snippet + `
(async () => {
  const sceneA = { sha256: "sha_A_v0", dxf_path: "/ws/A.dxf", primitives: [] };
  const artA0 = [{ name: "A.dxf", size: 1024, sha256: "sha_A_v0", download_url: "/dl/A0" }];
  cadScene = sceneA;
  renderArtifactBar2D(artA0, "sha_A_v0");
  initVersionStack2D("/ws/A.dxf", sceneA, "sha_A_v0", "A原图", artA0);

  activeMarquee2D = { wx0: 0, wy0: 0, wx1: 20, wy1: 20, handles: ["AA1"], exactHandles: true };
  await submitPromptPill2D(18);

  // User clicks confirm on Drawing A, firing fetch #2 (in-flight)
  const pendingClick = els.btnBlkSingle2D.onclick();

  // While fetch #2 is pending, user switches canvas to Drawing B!
  const sceneB = { sha256: "sha_B_v0", dxf_path: "/ws/B.dxf", primitives: [] };
  const artB0 = [{ name: "B.dxf", size: 2048, sha256: "sha_B_v0", download_url: "/dl/B0" }];
  cadScene = sceneB;
  renderArtifactBar2D(artB0, "sha_B_v0");
  initVersionStack2D("/ws/B.dxf", sceneB, "sha_B_v0", "B原图", artB0);

  // Drawing A's stale response arrives after canvas switched to B
  resolveSecondFetch({
    ok: true,
    json: async () => ({
      task_id: "task_A_stale",
      action: "resize_single_insert_circle",
      source_dxf_path: "/ws/A.dxf",
      output_path: "/ws/A_rev1.dxf",
      scene: { sha256: "sha_A_v1", primitives: [] },
      inventory: { sha256: "sha_A_v1", units: "mm", entities: [] },
      artifacts: [{ name: "revised.dxf", size: 1500, sha256: "sha_A_v1", download_url: "/dl/A1" }]
    })
  });
  await pendingClick;

  const afterInFlightSwitch = {
    canvasSha: cadScene.sha256,
    chipSha: els.artifactBar.children[0]?.dataset?.sha256,
    stackLen: versionStack2D.length,
    stackTopSha: versionStack2D[versionCursor2D]?.sha256,
    fetchCount
  };

  // Also test clicking stale confirmation button AFTER switching to B -> must not even call fetch!
  await els.btnBlkAll2D.onclick();
  const afterPreFetchAbort = {
    fetchCountAfter: fetchCount,
    alertKind: lastAlert?.kind
  };

  console.log(JSON.stringify({ afterInFlightSwitch, afterPreFetchAbort }));
})();
`);
""",
        encoding="utf-8",
    )
    out = subprocess.run([node, str(runner_js), str(js_snip)], capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    js_res = json.loads(out.stdout.strip())
    assert js_res["afterInFlightSwitch"] == {
        "canvasSha": "sha_B_v0",
        "chipSha": "sha_B_v0",
        "stackLen": 1,
        "stackTopSha": "sha_B_v0",
        "fetchCount": 2,
    }
    assert js_res["afterPreFetchAbort"] == {
        "fetchCountAfter": 2,
        "alertKind": "warn",
    }


def test_gpt_run26_all_five_adversarial_verifications(tmp_path: Path) -> None:
    """GPT Run-26 adversarial acceptance suite covering all 4 P1s and P2-5a/5b."""
    import math
    import struct

    import numpy as np

    from cad_skill_core.modeling3d.assembly_mates import (
        FLANGE_JOINT_MATE_SPEC,
        FlangeBoltedJointConfig,
        _build_flange_joint_3d_parts,
        verify_2d_coupled_parameters_from_dxf,
        verify_mates_from_exported_3d,
    )
    from cad_skill_core.modeling3d.exporters import export_assembly_step
    from cad_skill_core.modeling3d.fixture_change_engine import propagate_fixture_engineering_change
    from cad_skill_core.modeling3d.mesh_kernel import SolidMesh3D
    from cad_skill_core.revision.common import RevisionError
    from cad_skill_core.revision.nl_revise import _atomic_doc_mutation

    def _mutate_glb_json(src_glb: Path, dst_glb: Path, mutator_fn) -> None:
        raw = src_glb.read_bytes()
        json_len, _ = struct.unpack_from("<II", raw, 12)
        gltf = json.loads(raw[20 : 20 + json_len].decode("utf-8"))
        bin_chunk = raw[20 + json_len :]
        mutator_fn(gltf)
        new_json = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
        new_json += b" " * ((4 - (len(new_json) % 4)) % 4)
        total_len = 20 + len(new_json) + len(bin_chunk)
        hdr = struct.pack("<III", 0x46546C67, 2, total_len) + struct.pack("<II", len(new_json), 0x4E4F534A)
        dst_glb.write_bytes(hdr + new_json + bin_chunk)

    def _iter_nested_virt_diams(ins_ent) -> list[float]:
        diams: list[float] = []
        for ve in ins_ent.virtual_entities():
            if ve.dxftype() == "CIRCLE" and str(ve.dxf.get("layer", "")).upper() != "CENTER":
                diams.append(2.0 * float(ve.dxf.radius))
            elif ve.dxftype() == "INSERT":
                diams.extend(_iter_nested_virt_diams(ve))
        return diams

    # ------------------------------------------------------------------
    # 1) P1-1: Standalone hole INSERT + unselected assembly INSERT referencing same HOLE_BLK
    # ------------------------------------------------------------------
    nested_dxf = tmp_path / "nested_hole_asm.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    hole_blk = doc.blocks.new("HOLE_BLK")
    hole_blk.add_circle((0.0, 0.0), 5.0, dxfattribs={"layer": "OUTLINE"})  # Ø10

    asm_blk = doc.blocks.new("SUB_ASM_BLK")
    asm_blk.add_lwpolyline([(-25, -25), (25, -25), (25, 25), (-25, 25)], close=True, dxfattribs={"layer": "OUTLINE"})
    asm_blk.add_blockref("HOLE_BLK", (10.0, 0.0), dxfattribs={"layer": "OUTLINE"})

    msp = doc.modelspace()
    ins_standalone = msp.add_blockref("HOLE_BLK", (-40.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    ins_asm = msp.add_blockref("SUB_ASM_BLK", (50.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    h_standalone = str(ins_standalone.dxf.handle).upper()
    h_asm = str(ins_asm.dxf.handle).upper()
    doc.saveas(nested_dxf)

    # Default `ask` mode MUST NOT mutate HOLE_BLK behind user's back; must ask confirmation naming unselected `h_asm`
    res_ask = execute_nl_region_revision(
        nested_dxf,
        tmp_path / "nested_ask",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_standalone],
    )
    assert res_ask["mode"] == "block_scope_confirmation"
    assert res_ask["status"] == "confirmation_required"
    assert res_ask["output_path"] is None
    assert h_asm in res_ask["block_reference_info"]["unselected_instance_handles"]
    assert h_asm in res_ask["block_reference_info"]["nested_carrier_handles"]

    # `single_instance` mode MUST update standalone hole to Ø18 while leaving `SUB_ASM_BLK` at Ø10!
    res_single = execute_nl_region_revision(
        nested_dxf,
        tmp_path / "nested_single",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_standalone],
        block_edit_mode="single_instance",
    )
    assert res_single["status"] == "applied"
    d_single = ezdxf.readfile(res_single["output_path"])
    assert [2.0 * float(c.dxf.radius) for c in d_single.modelspace().query("CIRCLE")] == [pytest.approx(18.0)]
    asm_after = d_single.entitydb[h_asm]
    assert asm_after.dxftype() == "INSERT"
    assert _iter_nested_virt_diams(asm_after) == [pytest.approx(10.0)]

    # Reverse nested case: selecting ONLY `[h_asm]` in `single_instance` mode updates `h_asm` to Ø18 while `h_standalone` stays Ø10!
    res_rev_single = execute_nl_region_revision(
        nested_dxf,
        tmp_path / "nested_rev_single",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_asm],
        block_edit_mode="single_instance",
    )
    assert res_rev_single["status"] == "applied"
    d_rev = ezdxf.readfile(res_rev_single["output_path"])
    assert [2.0 * float(c.dxf.radius) for c in d_rev.modelspace().query("CIRCLE")] == [pytest.approx(18.0)]
    standalone_after = d_rev.entitydb[h_standalone]
    assert standalone_after.dxftype() == "INSERT"
    assert _iter_nested_virt_diams(standalone_after) == [pytest.approx(10.0)]

    # Second-line `snapshot_modelspace` guard: rogue block mutation without `h_asm` in allowed handles MUST rollback!
    with pytest.raises(RevisionError, match="未授权图元"):
        _atomic_doc_mutation(
            src_path=nested_dxf,
            doc=ezdxf.readfile(nested_dxf),
            out_dxf=tmp_path / "rogue.dxf",
            dry_run=False,
            baseline_sha="dummy",
            prompt="rogue",
            action="rogue_block_edit",
            handles=[h_standalone],
            mutator=lambda d, _hs: setattr(next(iter(d.blocks.get("HOLE_BLK"))), "dxf", next(iter(d.blocks.get("HOLE_BLK"))).dxf) or setattr(next(iter(d.blocks.get("HOLE_BLK"))).dxf, "radius", 9.0),
            summary_zh="rogue",
        )

    # ------------------------------------------------------------------
    # 2) P1-2: Gasket-only prompt NEVER alters flange_thickness (`10 mm` and `5 mm`)
    # ------------------------------------------------------------------
    fl_base = propagate_fixture_engineering_change(tmp_path / "fl_r26_base", assembly_family="flange_bolted_joint")
    assert fl_base["status"] == "passed"

    fl_g10 = propagate_fixture_engineering_change(
        tmp_path / "fl_g10",
        assembly_family="flange_bolted_joint",
        baseline_config=fl_base["config"],
        change_prompt="垫片厚度改为10毫米",
    )
    assert fl_g10["status"] == "passed"
    assert fl_g10["config"]["gasket_thickness"] == pytest.approx(10.0)
    assert fl_g10["config"]["flange_thickness"] == pytest.approx(18.0)
    assert fl_g10["changed_parameters"] == {"gasket_thickness": {"before": 3.0, "after": 10.0}}

    fl_g5 = propagate_fixture_engineering_change(
        tmp_path / "fl_g5",
        assembly_family="flange_bolted_joint",
        baseline_config=fl_base["config"],
        change_prompt="垫片厚度改为5毫米",
    )
    assert fl_g5["status"] == "passed"
    assert fl_g5["config"]["gasket_thickness"] == pytest.approx(5.0)
    assert fl_g5["config"]["flange_thickness"] == pytest.approx(18.0)
    assert fl_g5["changed_parameters"] == {"gasket_thickness": {"before": 3.0, "after": 5.0}}

    # ------------------------------------------------------------------
    # 3) P1-3: Rotating ONLY `lower_flange` by 22.5 deg while upper_flange & nuts stay aligned
    # ------------------------------------------------------------------
    base_glb = Path(fl_base["deliverables"]["glb_3d_path"])
    rot_lower_glb = tmp_path / "fl_lower_rot225.glb"
    half_rad = math.radians(22.5) / 2.0
    _mutate_glb_json(
        base_glb,
        rot_lower_glb,
        lambda g: [
            nd.update({"rotation": [0.0, math.sin(half_rad), 0.0, math.cos(half_rad)]})
            for nd in g["nodes"]
            if nd.get("name") == "lower_flange"
        ],
    )

    cfg_def = FlangeBoltedJointConfig()
    parts_valid = _build_flange_joint_3d_parts(cfg_def, fl_base["solved_state"])
    ang_rad = math.radians(22.5)
    rot_z_mat = np.array(
        [
            [math.cos(ang_rad), -math.sin(ang_rad), 0.0],
            [math.sin(ang_rad), math.cos(ang_rad), 0.0],
            [0.0, 0.0, 1.0],
        ],
        dtype=np.float64,
    )
    rot_lower_step = export_assembly_step(
        [
            (
                pn,
                SolidMesh3D(
                    vertices=(pm.vertices @ rot_z_mat.T),
                    faces=pm.faces.copy(),
                    expected_volume_mm3=pm.expected_volume_mm3,
                    expected_bbox_mm=pm.expected_bbox_mm,
                )
                if pn == "lower_flange"
                else pm,
            )
            for pn, pm, _ in parts_valid
        ],
        tmp_path / "fl_lower_rot225.step",
    )
    ver_lower_rot = verify_mates_from_exported_3d(
        rot_lower_glb,
        FLANGE_JOINT_MATE_SPEC.mates,
        step_path=rot_lower_step,
    )
    assert ver_lower_rot["passed"] is False
    assert ver_lower_rot["format_verifications"]["glb"]["mates_passed"] is False
    assert ver_lower_rot["format_verifications"]["step"]["mates_passed"] is False
    th_mate = next(m for m in ver_lower_rot["mates"] if m["mate_id"] == "mate_through_bolt_holes_coaxial")
    exp_chord = 2.0 * (cfg_def.bolt_circle_diameter / 2.0) * math.sin(math.radians(22.5 / 2.0))
    assert th_mate["status"] == "failed"
    assert th_mate["axis_offset_mm"] == pytest.approx(exp_chord, abs=0.25)

    # ------------------------------------------------------------------
    # 4) P1-4: Modifying `hub_diameter` (112 -> 125 mm) updates 2D DXF + PNG and validates 2D readback
    # ------------------------------------------------------------------
    fl_hub125 = propagate_fixture_engineering_change(
        tmp_path / "fl_hub125",
        assembly_family="flange_bolted_joint",
        baseline_config=fl_base["config"],
        change_prompt="将法兰颈外径从 112 改为 125 mm",
    )
    assert fl_hub125["status"] == "passed"
    assert fl_hub125["changed_parameters"] == {"hub_diameter": {"before": 112.0, "after": 125.0}}
    assert fl_hub125["deliverables"]["sheet_2d_sha256"] != fl_base["deliverables"]["sheet_2d_sha256"]
    assert (
        Path(fl_hub125["deliverables"]["sheet_2d_png_path"]).read_bytes()
        != Path(fl_base["deliverables"]["sheet_2d_png_path"]).read_bytes()
    )
    assert fl_hub125["verification"]["coupled_2d_readback"]["parameters"]["hub_diameter"]["passed"] is True

    # Stale 2D DXF (`112 mm` contour) against `125 mm` declared parameter MUST fail 2D readback!
    stale_chk = verify_2d_coupled_parameters_from_dxf(
        Path(fl_base["deliverables"]["sheet_2d_dxf_path"]),
        inv_sheet_scale=2.0,
        expected_checks=[{"param_name": "hub_diameter", "kind": "step_diameter", "expected": 125.0}],
        changed_keys=["hub_diameter"],
    )
    assert stale_chk["passed"] is False
    assert stale_chk["changed_parameters_verified"] is False
    assert "hub_diameter" in stale_chk["missing_or_stale_parameters"]

    # ------------------------------------------------------------------
    # 5) P2-5: Orphan GLB node excluded from active scene + corrupt STEP per-mate status
    # ------------------------------------------------------------------
    orphan_glb = tmp_path / "fl_orphan_gasket.glb"

    def _remove_gasket_from_scene(gltf: dict) -> None:
        g_idx = next(i for i, nd in enumerate(gltf["nodes"]) if nd.get("name") == "gasket")
        gltf["scenes"][0]["nodes"] = [idx for idx in gltf["scenes"][0]["nodes"] if idx != g_idx]

    _mutate_glb_json(base_glb, orphan_glb, _remove_gasket_from_scene)
    ver_orphan = verify_mates_from_exported_3d(orphan_glb, FLANGE_JOINT_MATE_SPEC.mates)
    assert "gasket" not in ver_orphan["exported_glb_parts"]
    assert ver_orphan["format_verifications"]["glb"]["parts_complete"] is False
    assert ver_orphan["verified"] is False
    assert ver_orphan["passed"] is False
    assert ver_orphan["status"] == "missing_independent_parts"

    corrupt_step = tmp_path / "corrupt_unparseable.step"
    corrupt_step.write_text("ISO-10303-21;\nDATA;\n#1 = BROKEN_ENTITY(;\nENDSEC;\n", encoding="ascii")
    ver_corrupt = verify_mates_from_exported_3d(
        base_glb,
        FLANGE_JOINT_MATE_SPEC.mates,
        step_path=corrupt_step,
    )
    assert ver_corrupt["verified"] is False
    assert ver_corrupt["passed"] is False
    assert ver_corrupt["status"] == "parse_error"
    assert len(ver_corrupt["mates"]) == len(FLANGE_JOINT_MATE_SPEC.mates)
    assert all(m["verified"] is False and m["status"] == "parse_error" for m in ver_corrupt["mates"])

    # Bonus cross-family check: `bearing_cap_assembly` shim-only prompt + spigot 2D contour sync + housing hole alignment
    bca_base = propagate_fixture_engineering_change(tmp_path / "bca_base", assembly_family="bearing_cap_assembly")
    assert bca_base["status"] == "passed"
    bca_shim = propagate_fixture_engineering_change(
        tmp_path / "bca_shim",
        assembly_family="bearing_cap_assembly",
        baseline_config=bca_base["config"],
        change_prompt="调整垫片厚度改为1.2毫米",
    )
    assert bca_shim["status"] == "passed"
    assert bca_shim["config"]["shim_thickness"] == pytest.approx(1.2)
    assert bca_shim["config"]["flange_thickness"] == pytest.approx(10.0)

    bca_spigot = propagate_fixture_engineering_change(
        tmp_path / "bca_spigot",
        assembly_family="bearing_cap_assembly",
        baseline_config=bca_base["config"],
        change_prompt="止口外径改为100毫米",
    )
    assert bca_spigot["status"] == "passed"
    assert bca_spigot["changed_parameters"] == {"spigot_diameter": {"before": 95.0, "after": 100.0}}
    assert bca_spigot["deliverables"]["sheet_2d_sha256"] != bca_base["deliverables"]["sheet_2d_sha256"]
    assert bca_spigot["verification"]["coupled_2d_readback"]["parameters"]["spigot_diameter"]["passed"] is True


def test_gpt_run27_all_three_adversarial_verifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GPT Run-27 adversarial acceptance suite covering unpunctuated multi-edit binding, 12-layer nested blocks + fail-closed ceiling, and exact 2D hole count & positions."""
    import math

    import cad_skill_core.revision.nl_revise as nl_rev_mod
    from cad_skill_core.modeling3d.assembly_mates import verify_2d_coupled_parameters_from_dxf
    from cad_skill_core.modeling3d.fixture_change_engine import propagate_fixture_engineering_change
    from cad_skill_core.revision.common import RevisionError

    def _iter_deep_virt_diams(ins_ent, depth: int = 0) -> list[float]:
        if depth >= 256:
            return []
        diams: list[float] = []
        for ve in ins_ent.virtual_entities():
            if ve.dxftype() == "CIRCLE" and str(ve.dxf.get("layer", "")).upper() != "CENTER":
                diams.append(2.0 * float(ve.dxf.radius))
            elif ve.dxftype() == "INSERT":
                diams.extend(_iter_deep_virt_diams(ve, depth + 1))
        return diams

    # ------------------------------------------------------------------
    # 1) P1-1: Single unpunctuated sentence modifying multiple parameters (`并将` / `同时` / `并且`)
    # ------------------------------------------------------------------
    fl0 = propagate_fixture_engineering_change(tmp_path / "r27_fl0", assembly_family="flange_bolted_joint")
    assert fl0["status"] == "passed"

    fl_dual = propagate_fixture_engineering_change(
        tmp_path / "r27_fl_dual",
        assembly_family="flange_bolted_joint",
        baseline_config=fl0["config"],
        change_prompt="法兰厚度改为22毫米并将垫片厚度改为5毫米",
    )
    assert fl_dual["status"] == "passed"
    assert fl_dual["config"]["flange_thickness"] == pytest.approx(22.0)
    assert fl_dual["config"]["gasket_thickness"] == pytest.approx(5.0)
    assert fl_dual["changed_parameters"] == {
        "flange_thickness": {"before": 18.0, "after": 22.0},
        "gasket_thickness": {"before": 3.0, "after": 5.0},
    }

    # Reversed order + 3rd parameter in a single unpunctuated sentence
    fl_triple = propagate_fixture_engineering_change(
        tmp_path / "r27_fl_triple",
        assembly_family="flange_bolted_joint",
        baseline_config=fl0["config"],
        change_prompt="垫片厚度改为4.5毫米并将法兰颈外径改为122毫米同时法兰盘加厚4毫米",
    )
    assert fl_triple["status"] == "passed"
    assert fl_triple["config"]["gasket_thickness"] == pytest.approx(4.5)
    assert fl_triple["config"]["hub_diameter"] == pytest.approx(122.0)
    assert fl_triple["config"]["flange_thickness"] == pytest.approx(22.0)

    # Cross-family unpunctuated multi-edit (`bearing_cap_assembly` and `drilling_jig`)
    bca_dual = propagate_fixture_engineering_change(
        tmp_path / "r27_bca_dual",
        assembly_family="bearing_cap_assembly",
        change_prompt="止口外径改为100毫米并将调整垫片厚度改为1.2毫米",
    )
    assert bca_dual["status"] == "passed"
    assert bca_dual["config"]["spigot_diameter"] == pytest.approx(100.0)
    assert bca_dual["config"]["shim_thickness"] == pytest.approx(1.2)
    assert bca_dual["config"]["flange_thickness"] == pytest.approx(10.0)

    jig_triple = propagate_fixture_engineering_change(
        tmp_path / "r27_jig_triple",
        assembly_family="drilling_jig",
        change_prompt="把孔距改为112×64毫米并将底板加厚5毫米同时钻套内径改为14毫米",
    )
    assert jig_triple["status"] == "passed"
    assert jig_triple["config"]["hole_pitch_x"] == pytest.approx(112.0)
    assert jig_triple["config"]["hole_pitch_y"] == pytest.approx(64.0)
    assert jig_triple["config"]["base_thickness"] == pytest.approx(23.0)
    assert jig_triple["config"]["bushing_bore_diameter"] == pytest.approx(14.0)

    # ------------------------------------------------------------------
    # 2) P1-2: 12-layer deep nested assembly (`> 10` layers) + fail-closed ceiling guard
    # ------------------------------------------------------------------
    deep_dxf = tmp_path / "deep_12_layer_asm.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    doc.header["$INSUNITS"] = 4
    hole_blk = doc.blocks.new("SHARED_HOLE_BLK")
    hole_blk.add_circle((0.0, 0.0), 5.0, dxfattribs={"layer": "OUTLINE"})  # Ø10

    prev_bname = "SHARED_HOLE_BLK"
    for lvl in range(1, 13):
        cur_bname = f"ASM_LVL_{lvl}"
        bdef = doc.blocks.new(cur_bname)
        bdef.add_lwpolyline([(-30, -30), (30, -30), (30, 30), (-30, 30)], close=True, dxfattribs={"layer": "OUTLINE"})
        bdef.add_blockref(prev_bname, (2.0, 0.0), dxfattribs={"layer": "OUTLINE"})
        prev_bname = cur_bname

    msp = doc.modelspace()
    ins_solo = msp.add_blockref("SHARED_HOLE_BLK", (-60.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    ins_deep12 = msp.add_blockref("ASM_LVL_12", (60.0, 0.0), dxfattribs={"layer": "OUTLINE"})
    h_solo = str(ins_solo.dxf.handle).upper()
    h_deep12 = str(ins_deep12.dxf.handle).upper()
    doc.saveas(deep_dxf)

    # Default `ask` mode MUST detect 12-layer unselected reference `h_deep12` and NEVER mutate SHARED_HOLE_BLK
    deep_ask = execute_nl_region_revision(
        deep_dxf,
        tmp_path / "deep_ask",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_solo],
    )
    assert deep_ask["mode"] == "block_scope_confirmation"
    assert deep_ask["status"] == "confirmation_required"
    assert deep_ask["output_path"] is None
    assert h_deep12 in deep_ask["block_reference_info"]["unselected_instance_handles"]
    assert h_deep12 in deep_ask["block_reference_info"]["nested_carrier_handles"]

    # `single_instance` mode resizes standalone hole to Ø18 while 12-layer assembly hole remains Ø10
    deep_single = execute_nl_region_revision(
        deep_dxf,
        tmp_path / "deep_single",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_solo],
        block_edit_mode="single_instance",
    )
    assert deep_single["status"] == "applied"
    d_deep_after = ezdxf.readfile(deep_single["output_path"])
    assert [2.0 * float(c.dxf.radius) for c in d_deep_after.modelspace().query("CIRCLE")] == [pytest.approx(18.0)]
    assert _iter_deep_virt_diams(d_deep_after.entitydb[h_deep12]) == [pytest.approx(10.0)]

    # Fail-closed ceiling check: even if `_MAX_BLOCK_NESTING_DEPTH` is artificially lowered to 5 (< 12),
    # hitting the ceiling MUST NOT be treated as "no references"; must preserve block definition!
    monkeypatch.setattr(nl_rev_mod, "_MAX_BLOCK_NESTING_DEPTH", 5)
    trunc_ask = execute_nl_region_revision(
        deep_dxf,
        tmp_path / "trunc_ask",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_solo],
    )
    assert trunc_ask["mode"] == "block_scope_confirmation"
    assert trunc_ask["status"] == "confirmation_required"
    assert trunc_ask["output_path"] is None
    assert trunc_ask["block_reference_info"]["reference_scan_incomplete"] is True
    assert trunc_ask["block_reference_info"]["options"] == ["single_instance"]

    with pytest.raises(RevisionError, match="single_instance"):
        execute_nl_region_revision(
            deep_dxf,
            tmp_path / "trunc_blk_def",
            "把孔径从 Ø10 改为 Ø18",
            candidate_handles=[h_solo],
            block_edit_mode="block_definition",
        )

    trunc_single = execute_nl_region_revision(
        deep_dxf,
        tmp_path / "trunc_single",
        "把孔径从 Ø10 改为 Ø18",
        candidate_handles=[h_solo],
        block_edit_mode="single_instance",
    )
    assert trunc_single["status"] == "applied"
    d_trunc_after = ezdxf.readfile(trunc_single["output_path"])
    assert _iter_deep_virt_diams(d_trunc_after.entitydb[h_deep12]) == [pytest.approx(10.0)]
    monkeypatch.undo()

    # ------------------------------------------------------------------
    # 3) P1-3: 2D `top`-view exact hole count + exact polar hole center positions
    # ------------------------------------------------------------------
    valid_sheet = Path(fl0["deliverables"]["sheet_2d_dxf_path"])
    through_d = float(fl0["solved_state"]["through_diameter_mm"])
    full_flange_2d_checks = [
        {"param_name": "outer_diameter", "kind": "circle_and_dim", "expected": fl0["config"]["outer_diameter"]},
        {"param_name": "bore_diameter", "kind": "circle_and_dim", "expected": fl0["config"]["bore_diameter"]},
        {"param_name": "hub_diameter", "kind": "step_diameter", "expected": fl0["config"]["hub_diameter"]},
        {"param_name": "hub_height", "kind": "linear_and_callout", "expected": fl0["config"]["hub_height"], "text_token": f"颈高 {fl0['config']['hub_height']:g}"},
        {"param_name": "flange_thickness", "kind": "linear_and_dim", "expected": fl0["config"]["flange_thickness"]},
        {"param_name": "gasket_thickness", "kind": "linear_and_callout", "expected": fl0["config"]["gasket_thickness"], "text_token": f"×{fl0['config']['gasket_thickness']:g}"},
        {"param_name": "bolt_circle_diameter", "kind": "circle_and_dim", "expected": fl0["config"]["bolt_circle_diameter"]},
        {
            "param_name": "bolt_count",
            "kind": "hole_pattern",
            "expected": fl0["config"]["bolt_count"],
            "hole_diameter_mm": through_d,
            "bolt_circle_diameter_mm": fl0["config"]["bolt_circle_diameter"],
            "outer_diameter_mm": fl0["config"]["outer_diameter"],
        },
        {"param_name": "total_assembled_height", "kind": "linear_and_dim", "expected": fl0["solved_state"]["total_assembled_height_mm"]},
    ]
    inv_sc = 2.0
    assert verify_2d_coupled_parameters_from_dxf(
        valid_sheet, inv_sheet_scale=inv_sc, expected_checks=full_flange_2d_checks
    )["passed"] is True

    # Mutation A (GPT reproduction): add a 9th OUTLINE circle of exact hole diameter to `top` view -> MUST FAIL!
    d9 = ezdxf.readfile(valid_sheet)
    bcd_c = next(
        c
        for c in d9.modelspace().query("CIRCLE")
        if str(c.dxf.get("layer", "")).upper() == "CENTER"
        and math.isclose(2.0 * float(c.dxf.radius) * inv_sc, fl0["config"]["bolt_circle_diameter"], abs_tol=0.25)
    )
    vx0, vy0 = float(bcd_c.dxf.center.x), float(bcd_c.dxf.center.y)
    r_bcd_sheet = (fl0["config"]["bolt_circle_diameter"] / 2.0) / inv_sc
    r_hole_sheet = (through_d / 2.0) / inv_sc
    d9.modelspace().add_circle(
        (vx0 + r_bcd_sheet * math.cos(math.radians(22.5)), vy0 + r_bcd_sheet * math.sin(math.radians(22.5))),
        r_hole_sheet,
        dxfattribs={"layer": "OUTLINE"},
    )
    extra9_dxf = tmp_path / "extra_9th_hole.dxf"
    d9.saveas(extra9_dxf)
    chk9 = verify_2d_coupled_parameters_from_dxf(
        extra9_dxf, inv_sheet_scale=inv_sc, expected_checks=full_flange_2d_checks
    )
    assert chk9["passed"] is False
    assert "bolt_count" in chk9["missing_or_stale_parameters"]

    # Mutation B: keep exact count = 8, shift 1 bolt hole center by +4 mm in X -> MUST FAIL!
    d_shift = ezdxf.readfile(valid_sheet)
    first_hole = next(
        c
        for c in d_shift.modelspace().query("CIRCLE")
        if str(c.dxf.get("layer", "")).upper() == "OUTLINE"
        and math.isclose(2.0 * float(c.dxf.radius) * inv_sc, through_d, abs_tol=0.25)
    )
    first_hole.dxf.center = (float(first_hole.dxf.center.x) + (4.0 / inv_sc), float(first_hole.dxf.center.y), 0.0)
    shifted_hole_dxf = tmp_path / "shifted_8th_hole.dxf"
    d_shift.saveas(shifted_hole_dxf)
    chk_shift = verify_2d_coupled_parameters_from_dxf(
        shifted_hole_dxf, inv_sheet_scale=inv_sc, expected_checks=full_flange_2d_checks
    )
    assert chk_shift["passed"] is False
    assert "bolt_count" in chk_shift["missing_or_stale_parameters"]

    # Mutation C: keep exact count = 8 on exact BCD, rotate all 8 holes by 22.5 deg in `top` view -> MUST FAIL!
    d_rot2d = ezdxf.readfile(valid_sheet)
    ca, sa = math.cos(math.radians(22.5)), math.sin(math.radians(22.5))
    for hc in d_rot2d.modelspace().query("CIRCLE"):
        if str(hc.dxf.get("layer", "")).upper() == "OUTLINE" and math.isclose(
            2.0 * float(hc.dxf.radius) * inv_sc, through_d, abs_tol=0.25
        ):
            dx_s = float(hc.dxf.center.x) - vx0
            dy_s = float(hc.dxf.center.y) - vy0
            hc.dxf.center = (vx0 + dx_s * ca - dy_s * sa, vy0 + dx_s * sa + dy_s * ca, 0.0)
    rot2d_dxf = tmp_path / "rotated_8_holes_2d.dxf"
    d_rot2d.saveas(rot2d_dxf)
    chk_rot2d = verify_2d_coupled_parameters_from_dxf(
        rot2d_dxf, inv_sheet_scale=inv_sc, expected_checks=full_flange_2d_checks
    )
    assert chk_rot2d["passed"] is False
    assert "bolt_count" in chk_rot2d["missing_or_stale_parameters"]






def test_assembly_change_converts_centimeters_before_solving(tmp_path: Path) -> None:
    from cad_skill_core.modeling3d.fixture_change_engine import (
        DrillingJigConfig,
        parse_fixture_change_request,
        propagate_fixture_engineering_change,
    )

    result = propagate_fixture_engineering_change(
        tmp_path / "flange",
        assembly_family="flange_bolted_joint",
        change_prompt="垫片厚度改为1厘米并将法兰加厚0.2CM",
    )
    assert result["status"] == "passed"
    assert result["changed_parameters"] == {
        "gasket_thickness": {"before": 3.0, "after": 10.0},
        "flange_thickness": {"before": 18.0, "after": 20.0},
    }

    base = DrillingJigConfig()
    for pitch in ("10×6.5厘米", "10cm×65毫米"):
        cfg, _ = parse_fixture_change_request(base, change_prompt=f"孔距改为{pitch}并将底板减薄0.1厘米")
        assert (cfg.hole_pitch_x, cfg.hole_pitch_y) == (100, 65)
        assert cfg.base_thickness == pytest.approx(base.base_thickness - 1)
