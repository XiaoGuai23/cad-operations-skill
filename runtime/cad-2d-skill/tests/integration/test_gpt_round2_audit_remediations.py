"""End-to-end regression suite for GPT Round-2 Audit Findings & Architectural Guardrails:
1. P1 DWG export blocker: R2010 3DSOLID ACIS empty-shell geometry loss rejected & entity named.
2. DWG roundtrip PaperSpace turned-off VIEWPORT revival & color gradient HATCH degradation rejected.
3. Same-sentence hole + slot (`在 (30,40) 钻 Ø10 通孔并在 (90,40) 开 20×8 长槽`) builds 1 circle + 1 slot.
4. Blind hole depth (`Ø10 盲孔，深 5 毫米` on 12 mm plate) projects 5 mm hidden walls, never 12 mm through.
5. Centimeter unit conversion (`直径 1 厘米`, `孔距 4 厘米` -> Ø10 mm, pitch 40 mm).
6. Concave L-plate rejects hole placed inside empty notch despite lying inside outer AABB.
7. Assembly relative quantity delta (`螺栓数量增加 4 个` on 8-bolt flange -> 12 bolts/nuts + independent BOM check).
8. Studio unified version binding: Undo + Before/After Diff toggle never exports revoked v1, and
   Import A -> Generate B -> nav switch to `revise` -> Export DWG never sends mismatched hash (`409`).
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import ezdxf
from ezdxf.acis import api as acis_api
from ezdxf.render import forms
import pytest

from cad_skill_core.cad_drivers.native_ops import convert_dxf_to_dwg_verified, probe_dwg_converter_status
from cad_skill_core.cad_drivers.roundtrip import verify_dxf_structural_equivalence
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.mcp.registry import call_mcp_tool
from cad_skill_core.mcp.sandbox import MCPWorkspaceSandbox
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.modeling3d.assembly_mates import (
    _verify_assembly_bom_and_quantity_intent,
    propagate_generalized_assembly_change,
)


def _make_cube_solid_dxf(path: Path, version: str) -> tuple[Path, str]:
    doc = ezdxf.new(version)
    doc.header["$INSUNITS"] = 4
    solid = doc.modelspace().add_3dsolid(dxfattribs={"layer": "0"})
    acis_api.export_dxf(solid, [acis_api.body_from_mesh(forms.cube())])
    doc.saveas(path)
    return path, str(solid.dxf.handle)


def test_p1_dwg_export_blocks_r2010_empty_3dsolid_and_allows_r2013_r2018_solids(tmp_path: Path) -> None:
    src_r2010, solid_handle = _make_cube_solid_dxf(tmp_path / "cube_r2010.dxf", "R2010")

    # Deterministic unit check: empty 3DSOLID shell with same entity count MUST fail roundtrip
    empty_shell_dxf = tmp_path / "cube_empty_shell.dxf"
    empty_doc = ezdxf.new("R2010")
    empty_doc.header["$INSUNITS"] = 4
    empty_doc.modelspace().add_3dsolid(dxfattribs={"layer": "0"})
    empty_doc.saveas(empty_shell_dxf)

    rt_rep = verify_dxf_structural_equivalence(src_r2010, empty_shell_dxf, compare_edit_geometry=True)
    assert rt_rep.status == "failed"
    acis_issues = [i for i in rt_rep.issues if i.code == "ROUNDTRIP_ACIS_GEOMETRY_LOST"]
    assert len(acis_issues) == 1
    assert f"handle=#{solid_handle}" in acis_issues[0].message
    assert "vertices=8" in acis_issues[0].message

    # Live LibreDWG verification when converter is installed on this host
    conv_status = probe_dwg_converter_status(libredwg_only=True)
    if conv_status.get("ready") and conv_status.get("active_driver") == "libredwg":
        res_10 = convert_dxf_to_dwg_verified(src_r2010, tmp_path / "out_r2010")
        assert res_10["status"] == "failed"
        assert "ROUNDTRIP_ACIS_GEOMETRY_LOST" in str(res_10.get("message_zh", ""))
        assert "3DSOLID" in str(res_10.get("message_zh", ""))
        assert not (tmp_path / "out_r2010" / "exported.dwg").exists()

        for ok_ver in ("R2013", "R2018"):
            src_ok, _ = _make_cube_solid_dxf(tmp_path / f"cube_{ok_ver}.dxf", ok_ver)
            res_ok = convert_dxf_to_dwg_verified(src_ok, tmp_path / f"out_{ok_ver}")
            assert res_ok["status"] == "succeeded", res_ok
            assert res_ok["roundtrip_verified"] is True
            assert (tmp_path / f"out_{ok_ver}" / "exported.dwg").is_file()


def test_dwg_roundtrip_catches_paperspace_hidden_viewport_revival_and_gradient_hatch_loss(tmp_path: Path) -> None:
    # 1. PaperSpace layout with turned-off detail viewport
    vp_before = tmp_path / "vp_before.dxf"
    doc_b = ezdxf.new("R2018", setup=True)
    doc_b.modelspace().add_circle((50, 25), 15)
    lay_b = doc_b.layouts.get("Layout1")
    lay_b.add_viewport(center=(100, 100), size=(160, 120), view_center_point=(50, 25), view_height=60, status=2)
    vp_hidden = lay_b.add_viewport(center=(220, 100), size=(60, 60), view_center_point=(50, 25), view_height=30, status=0)
    vp_hidden.dxf.flags = int(vp_hidden.dxf.get("flags", 0)) | 0x20000
    doc_b.saveas(vp_before)

    vp_revived = tmp_path / "vp_revived.dxf"
    doc_a = ezdxf.readfile(vp_before)
    for vp in doc_a.layouts.get("Layout1").viewports():
        if abs(vp.dxf.center.x - 220.0) < 1.0:
            vp.dxf.status = 2  # Simulates LibreDWG turning hidden viewport back ON
    doc_a.saveas(vp_revived)

    rep_vp = verify_dxf_structural_equivalence(vp_before, vp_revived, compare_edit_geometry=True)
    assert rep_vp.status == "failed"
    assert any(i.code == "ROUNDTRIP_PAPERSPACE_VIEWPORT_DRIFT" for i in rep_vp.issues)

    # 2. Color gradient HATCH degraded to black/white
    grad_before = tmp_path / "grad_before.dxf"
    doc_gb = ezdxf.new("R2018")
    hb = doc_gb.modelspace().add_hatch()
    hb.paths.add_polyline_path([(0, 0), (100, 0), (100, 50), (0, 50)], is_closed=True)
    hb.set_gradient(color1=(255, 0, 0), color2=(0, 0, 255), name="LINEAR")
    doc_gb.saveas(grad_before)

    grad_bw = tmp_path / "grad_bw.dxf"
    doc_ga = ezdxf.readfile(grad_before)
    ha = list(doc_ga.modelspace().query("HATCH"))[0]
    ha.set_gradient(color1=(0, 0, 0), color2=(255, 255, 255), name="LINEAR")
    doc_ga.saveas(grad_bw)

    rep_grad = verify_dxf_structural_equivalence(grad_before, grad_bw, compare_edit_geometry=True)
    assert rep_grad.status == "failed"
    assert any(i.code == "ROUNDTRIP_HATCH_STYLE_LOST" for i in rep_grad.issues)


def test_same_sentence_hole_and_slot_generates_one_circle_and_one_slot_and_verifies_readback(tmp_path: Path) -> None:
    sb = MCPWorkspaceSandbox(tmp_path)
    res = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "长120宽80厚12的Q235B安装板，在 (30,40) 钻 Ø10 通孔并在 (90,40) 开 20×8 长槽",
            "project_name": "孔槽同句板",
            "include_image_base64": False,
        },
    )
    assert not res["isError"], res
    dxf_path = Path(next(a["path"] for a in res["structuredContent"]["artifacts"] if a["name"] == "drawing.dxf"))
    msp = ezdxf.readfile(dxf_path).modelspace()
    front = next(
        pts
        for pl in msp.query('LWPOLYLINE[layer=="OUTLINE"]')
        if (pts := pl.get_points("xy"))
        and max(x for x, _ in pts) - min(x for x, _ in pts) == pytest.approx(120.0)
        and max(y for _, y in pts) - min(y for _, y in pts) == pytest.approx(80.0)
    )
    ox, oy = min(x for x, _ in front), min(y for _, y in front)

    circles = list(msp.query('CIRCLE[layer=="OUTLINE"]'))
    arcs = list(msp.query('ARC[layer=="OUTLINE"]'))
    assert len(circles) == 1
    assert len(arcs) == 2
    c0 = circles[0]
    assert (c0.dxf.center.x - ox, c0.dxf.center.y - oy, c0.dxf.radius * 2.0) == pytest.approx((30.0, 40.0, 10.0))
    slot_cx = 0.5 * (arcs[0].dxf.center.x + arcs[1].dxf.center.x) - ox
    slot_cy = 0.5 * (arcs[0].dxf.center.y + arcs[1].dxf.center.y) - oy
    assert (slot_cx, slot_cy, arcs[0].dxf.radius * 2.0) == pytest.approx((90.0, 40.0, 8.0))

    acc_ok = run_unified_acceptance(dxf_path, tier="light")
    assert acc_ok["status"] == "passed"

    # Independent acceptance readback must fail if the circle hole was omitted
    spec_path = Path(acc_ok["bound_artifacts"]["drawing_spec"]["path"])
    bad_dxf = tmp_path / "missing_hole.dxf"
    bad_doc = ezdxf.readfile(dxf_path)
    for c in list(bad_doc.modelspace().query('CIRCLE[layer=="OUTLINE"]')):
        bad_doc.modelspace().delete_entity(c)
    bad_doc.saveas(bad_dxf)
    acc_bad = run_unified_acceptance(bad_dxf, tier="light", drawing_spec_path=spec_path)
    assert acc_bad["status"] == "failed"


def test_blind_hole_depth_projects_partial_thickness_walls_and_blocks_missing_depth(tmp_path: Path) -> None:
    sb = MCPWorkspaceSandbox(tmp_path)
    res = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "长120宽80厚12的Q235B安装板，在 (30,40) 钻 Ø10 盲孔，深 5 毫米",
            "project_name": "盲孔测试板",
            "include_image_base64": False,
        },
    )
    assert not res["isError"], res
    dxf_path = Path(next(a["path"] for a in res["structuredContent"]["artifacts"] if a["name"] == "drawing.dxf"))
    msp = ezdxf.readfile(dxf_path).modelspace()
    hidden_lens = [round((ln.dxf.end - ln.dxf.start).magnitude, 3) for ln in msp.query('LINE[layer=="HIDDEN"]')]
    assert hidden_lens.count(5.0) == 4
    assert all(length < 11.9 for length in hidden_lens), f"Blind hole must not penetrate 12mm plate: {hidden_lens}"

    acc = run_unified_acceptance(dxf_path, tier="light")
    assert acc["status"] == "passed"

    # Blind hole without explicit depth must be rejected
    res_no_depth = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "长120宽80厚12的Q235B安装板，在 (30,40) 钻 Ø10 盲孔",
            "include_image_base64": False,
        },
    )
    assert res_no_depth["isError"]


def test_centimeter_units_in_hole_diameter_and_symmetric_pitch_convert_to_mm(tmp_path: Path) -> None:
    sb = MCPWorkspaceSandbox(tmp_path)
    res = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "长120宽80厚12的Q235B安装板，中心钻2孔，直径1厘米，沿水平方向对称，孔距4厘米",
            "include_image_base64": False,
        },
    )
    assert not res["isError"], res
    dxf_path = Path(next(a["path"] for a in res["structuredContent"]["artifacts"] if a["name"] == "drawing.dxf"))
    msp = ezdxf.readfile(dxf_path).modelspace()
    circles = sorted(msp.query('CIRCLE[layer=="OUTLINE"]'), key=lambda c: c.dxf.center.x)
    assert len(circles) == 2
    assert circles[0].dxf.radius * 2.0 == pytest.approx(10.0)
    assert circles[1].dxf.radius * 2.0 == pytest.approx(10.0)
    assert (circles[1].dxf.center.x - circles[0].dxf.center.x) == pytest.approx(40.0)


def test_concave_l_plate_blocks_hole_in_notch_and_allows_hole_in_solid_leg(tmp_path: Path) -> None:
    sb = MCPWorkspaceSandbox(tmp_path)
    bad = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "轮廓顶点 (0,0)、(100,0)、(100,40)、(40,40)、(40,80)、(0,80)，板厚12，在 (70,60) 钻 Ø10 通孔",
            "include_image_base64": False,
        },
    )
    assert bad["isError"]
    assert bad["structuredContent"]["status"] == "blocked_by_spec_validation"
    assert bad["structuredContent"]["artifacts"] == []

    good = call_mcp_tool(
        sb,
        "cad_generate_feature_graph",
        {
            "markdown_brief": "轮廓顶点 (0,0)、(100,0)、(100,40)、(40,40)、(40,80)、(0,80)，板厚12，在 (20,60) 钻 Ø10 通孔",
            "include_image_base64": False,
        },
    )
    assert not good["isError"], good


def test_assembly_relative_bolt_count_addition_produces_12_bolts_and_independent_verifier_catches_4(tmp_path: Path) -> None:
    rep = propagate_generalized_assembly_change(
        tmp_path / "flj_plus4",
        assembly_family="flange_bolted_joint",
        change_prompt="螺栓数量增加 4 个",
    )
    assert rep["status"] == "passed", rep["failure_reasons"]
    assert rep["config"]["bolt_count"] == 12
    bom_by_no = {r["item_no"]: r for r in rep["solved_state"]["bom_rows"]}
    assert bom_by_no[4]["quantity"] == 12
    assert bom_by_no[5]["quantity"] == 12
    assert rep["verification"]["bom_and_quantity_intent_check"]["expected_quantity"] == 12
    assert rep["verification"]["bom_and_quantity_intent_check"]["passed"] is True

    # Even if a broken builder emitted 4 bolts on BOM, the independent intent verifier MUST fail it!
    reopened_msp = ezdxf.readfile(rep["deliverables"]["sheet_2d_dxf_path"]).modelspace()
    bad_bom = [
        {**r, "quantity": 4} if r["item_no"] in {4, 5} else r
        for r in rep["solved_state"]["bom_rows"]
    ]
    bad_chk = _verify_assembly_bom_and_quantity_intent(
        msp=reopened_msp,
        assembly_family="flange_bolted_joint",
        base_fastener_count=8,
        change_prompt="螺栓数量增加 4 个",
        parameter_updates=None,
        bom_rows=bad_bom,
        mates_solved=rep["solved_state"]["mates"],
        pattern_mate_ids={"mate_through_bolt_holes_coaxial", "mate_nut_stack_on_upper_flange_back"},
        coupled_2d_readback=rep["verification"]["coupled_2d_readback"],
    )
    assert bad_chk["passed"] is False
    assert bad_chk["expected_quantity"] == 12
    assert any("expected=12" in m for m in bad_chk["mismatches"])


def test_studio_undo_diff_toggle_and_cross_drawing_switch_never_export_stale_or_409_hash(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "node is required for Studio JS state verification"
    html = render_studio_html()

    def section(start: str, end: str) -> str:
        s_idx = html.index(start)
        e_idx = html.index(end, s_idx)
        return html[s_idx:e_idx]

    js_slices = "\n".join(
        [
            section("function renderArtifactBar2D", "function findClickedPinIndex2D"),
            section("async function displayTaskResult", "// ===================== Step B:"),
            section("async function exportCurrentDrawingAsDwg", "function renderEntityList"),
            section("async function executeRevision", "// Send generated drawing directly"),
            section("async function ensureReviseInventorySynced2D", "async function initStudio"),
        ]
    )

    cjs_file = tmp_path / "verify_studio_state.cjs"
    cjs_file.write_text(
        """
const assert = require("node:assert/strict");
const els = new Map();
function makeEl(id) {
  return {
    id,
    style: { display: "none" },
    dataset: {},
    classList: { add(){}, remove(){}, toggle(){} },
    value: "",
    textContent: "",
    innerHTML: "",
    children: [],
    appendChild(ch) { this.children.push(ch); },
    replaceChildren() { this.children = []; },
    click() {}
  };
}
function el(id) {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
}
global.document = {
  getElementById: el,
  createElement: (tag) => makeEl(tag),
  querySelectorAll: () => []
};
global.URL = { createObjectURL: () => "blob:mock", revokeObjectURL() {} };

el("revOpKind").value = "delete_entities";
el("ro_target").value = "H1";
let activeTab = "revise", lastTaskData = null, lastNlDiffPair = null;
let currentAcceptance2D = null, highlightedHandle = null, highlightedHandleSet = null;
let savedRegionPins2D = [], editingPinIndex2D = null, savedStageStateBeforeEnv = null;
let currentVectorDiff2D = null, vectorDiffActive2D = false, legacyAuditIssues2D = [];
let versionStack2D = [], versionCursor2D = -1, hiddenLayers = new Set();
let measure2D = { mode: null };
let cadScene = { sha256: "SHA_V0", dxf_path: "v0.dxf" };
let revState = { dxfPath: "v0.dxf", units: "mm", sha256: "SHA_V0", entities: [{ handle: "H1" }] };

const exportRequests = [];
function authHeaders() { return {}; }
function renderReviseSidebar() {}
function renderSidebar() {}
function renderLayerPanel() {}
function draw2DScene() {}
function syncVersionButtons2D() {}
function setAlert() {}
function clearProcess() {}
function closePromptPill2D() {}
function renderPinChipsBar2D() {}
function fit2DCamera() {}
function resizeCanvases() {}
function closeEnvSamplePreview() {}
function appendRubricBadge() {}
function appendAcceptanceBadge() {}
async function loadProcessForTask() {}

async function fetch(url, opts = {}) {
  const body = opts.body ? JSON.parse(opts.body) : null;
  if (url === "/dl") return { ok: true, blob: async () => new Blob(["x"]) };
  if (url.endsWith("/revise")) {
    return {
      ok: true,
      json: async () => ({
        task_id: "t_v1",
        artifacts: [{ name: "drawing.dxf", path: "v1.dxf", sha256: "SHA_V1", size: 1024, download_url: "/dl" }],
        scene: { dxf_path: "v1.dxf", sha256: "SHA_V1" },
        inventory: { path: "v1.dxf", sha256: "SHA_V1", units: "mm", entities: [] }
      })
    };
  }
  if (url.endsWith("/diff")) {
    return {
      ok: true,
      json: async () => ({
        issues: [],
        artifacts: [
          { name: "before.png", download_url: "/dl" },
          { name: "after.png", download_url: "/dl" }
        ]
      })
    };
  }
  if (url.endsWith("/cad-scene")) {
    return { ok: true, json: async () => ({ dxf_path: "B.dxf", sha256: "SHA_B" }) };
  }
  if (url.endsWith("/inventory")) {
    return { ok: true, json: async () => ({ path: "B.dxf", sha256: "SHA_B", units: "mm", entities: [{ handle: "HB" }] }) };
  }
  if (url.endsWith("/export-dwg")) {
    exportRequests.push(body);
    return { ok: true, json: async () => ({ artifacts: [{ name: "out.dwg", download_url: "/dl" }] }) };
  }
  throw new Error("Unexpected URL: " + url);
}
"""
        + js_slices
        + """
(async () => {
  // Case 1: Revise v0 -> v1, Undo back to v0, open & close Before/After Diff -> MUST stay on v0!
  const v0Arts = [{ name: "v0.dxf", path: "v0.dxf", sha256: "SHA_V0", size: 512, download_url: "/dl" }];
  initVersionStack2D("v0.dxf", cadScene, "SHA_V0", "v0", v0Arts);
  await executeRevision(false);
  assert.equal(revState.dxfPath, "v1.dxf");
  assert.equal(revState.sha256, "SHA_V1");

  // Undo to v0
  applyVersionNode2D(0);
  assert.equal(revState.dxfPath, "v0.dxf");
  assert.equal(revState.sha256, "SHA_V0");
  assert.equal(lastNlDiffPair, null);

  // Even if showBeforeAfterDiff is opened and closed while at v0, artifactBar & export MUST bind to v0 (never v1)!
  await showBeforeAfterDiff({ artifacts: [] }, { artifacts: [{ name: "drawing.dxf", path: "v1.dxf", sha256: "SHA_V1", size: 1024, download_url: "/dl" }] });
  el("vpDiff").style.display = "none";
  syncActiveVersionExports2D();
  const barChips = el("artifactBar").children;
  assert.equal(barChips[0].dataset.sha256, "SHA_V0");
  await exportCurrentDrawingAsDwg();
  assert.equal(exportRequests[0].dxf_path, "v0.dxf");
  assert.equal(exportRequests[0].expected_sha256, "SHA_V0");

  // Case 2: Import A, switch to mech2d and generate B, switch directly to "revise" via top nav, and export DWG!
  revState = { dxfPath: "A.dxf", originalFilename: "A.dxf", sha256: "SHA_A", units: "mm", entities: [{ handle: "HA" }] };
  activeTab = "mech2d";
  await displayTaskResult({
    status: "complete",
    task_id: "task_B",
    artifacts: [{ name: "drawing.dxf", path: "B.dxf", sha256: "SHA_B", size: 2048, download_url: "/dl" }]
  });
  switchTab("revise");
  await exportCurrentDrawingAsDwg();
  assert.equal(exportRequests[1].dxf_path, "B.dxf");
  assert.equal(exportRequests[1].expected_sha256, "SHA_B");
})();
""",
        encoding="utf-8",
    )
    subprocess.run([node, str(cjs_file)], check=True, capture_output=True, text=True)
