"""End-to-end integration tests for Wave 2 Studio 2.0 UX upgrades, MCP/HTTP fixes, and race elimination."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any

import ezdxf
from ezdxf.enums import TextEntityAlignment
from fastapi.testclient import TestClient

from cad_skill_core.mcp import MCPWorkspaceSandbox, call_mcp_tool, create_mcp_http_app
from cad_skill_core.mcp.mcp_app_ui import get_mcp_app_viewer_html
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.rendering.vector_scene import extract_dxf_vector_scene
from cad_skill_core.revision.common import sha256_file
from cad_skill_core.revision.redline_pdf import create_redline_pdf_from_dxf
from cad_skill_core.documents.spec_compiler import compile_spec_from_files
from cad_skill_core.standards.preference_memory import (
    load_preference_store,
    record_preference_observation,
)


def _find_node_binary() -> str:
    found = shutil.which("node")
    if found:
        return found
    fallback = Path("/Users/xiaoguai/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node")
    if fallback.is_file():
        return str(fallback)
    raise AssertionError("node binary is required for Studio / MCP App JS verification")


def _make_flange_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 4
    for lyr, lw in (("FRAME", 50), ("OUTLINE", 50), ("FLANGE_BOLTS", 35), ("CENTER", 18), ("DIM", 18)):
        if lyr not in doc.layers:
            doc.layers.add(lyr, dxfattribs={"lineweight": lw})
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True, dxfattribs={"layer": "FRAME"})
    msp.add_circle((200, 150), 70.0, dxfattribs={"layer": "OUTLINE"})
    msp.add_circle((200, 150), 24.0, dxfattribs={"layer": "OUTLINE"})
    for deg in (0, 90, 180, 270):
        rad = math.radians(deg)
        msp.add_circle(
            (200.0 + 50.0 * math.cos(rad), 150.0 + 50.0 * math.sin(rad)),
            6.0,
            dxfattribs={"layer": "FLANGE_BOLTS"},
        )
    doc.saveas(path)
    return path


def test_hvac_dynamic_flow_delta_t_and_tianzheng_dwg_passthrough(tmp_path: Path, monkeypatch: Any) -> None:
    ws = tmp_path / "hvac_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    sb = app.state.sandbox
    try:
        # 1. Supply/return temperature validation: supply_temp_c must exceed return_temp_c + 2.0
        for bad_sup, bad_ret in ((50.0, 50.0), (51.8, 50.0), (45.0, 55.0)):
            r_bad = client.post(
                "/api/v1/hvac/generate",
                json={"mode": "axonometric", "riser_count": 2, "floors": 3, "supply_temp_c": bad_sup, "return_temp_c": bad_ret},
            )
            assert r_bad.status_code == 400, r_bad.text
            assert "2.0" in r_bad.json()["error"]

            mcp_bad = call_mcp_tool(
                sb,
                "cad_generate_hvac",
                {"mode": "axonometric", "riser_count": 2, "floors": 3, "supply_temp_c": bad_sup, "return_temp_c": bad_ret},
            )
            assert mcp_bad["isError"] is True
            assert "2.0" in mcp_bad["structuredContent"]["error"]

        # 2. GB 50736 dynamic water flow G = 3600 * Q_kW / (4.187 * Δt) across Δt = 25 K vs Δt = 10 K
        r_dt25 = client.post(
            "/api/v1/hvac/generate",
            json={"mode": "axonometric", "riser_count": 2, "floors": 4, "supply_temp_c": 85.0, "return_temp_c": 60.0},
        )
        assert r_dt25.status_code == 200, r_dt25.text
        d25 = r_dt25.json()

        r_dt10 = client.post(
            "/api/v1/hvac/generate",
            json={"mode": "axonometric", "riser_count": 2, "floors": 4, "supply_temp_c": 55.0, "return_temp_c": 45.0},
        )
        assert r_dt10.status_code == 200, r_dt10.text
        d10 = r_dt10.json()

        # North riser: 18 * 4 = 72 sections -> Q = 5.904 kW; South riser: 14 * 4 = 56 sections -> Q = 4.592 kW
        # Total = 128 sections -> Q = 10.50 kW
        q_tot_kw = round(128 * 0.082, 2)
        expected_g25 = round(3600.0 * q_tot_kw / (4.187 * 25.0))
        expected_g10 = round(3600.0 * q_tot_kw / (4.187 * 10.0))
        assert d25["design_flow_kg_h"] == expected_g25
        assert d10["design_flow_kg_h"] == expected_g10
        assert d10["design_flow_kg_h"] > d25["design_flow_kg_h"] * 2.3
        assert d10["riser_flows_kg_h"]["L1"] == round(3600.0 * (72 * 0.082) / (4.187 * 10.0))
        assert d25["riser_flows_kg_h"]["L1"] == round(3600.0 * (72 * 0.082) / (4.187 * 25.0))

        # Verify MCP tool cad_generate_hvac matches exact GB 50736 formula as well
        mcp_dt15 = call_mcp_tool(
            sb,
            "cad_generate_hvac",
            {"mode": "axonometric", "riser_count": 2, "floors": 4, "supply_temp_c": 60.0, "return_temp_c": 45.0},
        )
        assert mcp_dt15["isError"] is False, mcp_dt15
        sc15 = mcp_dt15["structuredContent"]
        expected_g15 = round(3600.0 * q_tot_kw / (4.187 * 15.0))
        assert sc15["design_flow_kg_h"] == expected_g15
        assert sc15["parameters"]["design_flow_kg_h"] == expected_g15

        # 3. Tianzheng .dwg pass-through via reconstruct_tianzheng_file (no direct ezdxf.readfile on .dwg!)
        arch_dxf = ws / "arch_seed.dxf"
        arch_doc = ezdxf.new("R2018")
        arch_doc.modelspace().add_line((0, 0), (6000, 0), dxfattribs={"layer": "WALL"})
        arch_doc.saveas(arch_dxf)

        fake_dwg = ws / "tianzheng_plan.dwg"
        fake_dwg.write_bytes(b"AC1027" + b"\x00" * 128)

        import cad_skill_core.cad_drivers.native_ops as native_ops_mod

        def _mock_convert_dwg_to_dxf_verified(dwg_path: Path, out_dir: Path, output_stem: str = "converted", **_: Any) -> dict[str, Any]:
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"{output_stem}.dxf"
            shutil.copy2(arch_dxf, dst)
            return {"status": "succeeded", "dxf_path": str(dst), "dwg_version": "AC1027", "driver_id": "libredwg"}

        monkeypatch.setattr(native_ops_mod, "convert_dwg_to_dxf_verified", _mock_convert_dwg_to_dxf_verified)

        r_tz_ded = client.post("/api/v1/hvac/reconstruct-tianzheng", json={"dxf_path": str(fake_dwg)})
        assert r_tz_ded.status_code == 200, r_tz_ded.text
        tz_body = r_tz_ded.json()
        assert tz_body["status"] == "reconstructed"
        assert Path(tz_body["dxf_path"]).is_file()
        assert tz_body["scene"] is not None

        r_tz_gen = client.post(
            "/api/v1/hvac/generate",
            json={"mode": "reconstruct_tianzheng", "dxf_path": str(fake_dwg)},
        )
        assert r_tz_gen.status_code == 200, r_tz_gen.text
        assert r_tz_gen.json()["status"] == "reconstructed"
    finally:
        app.state.job_manager.shutdown()


def test_preference_memory_8_thread_concurrency_and_precision_teaching(tmp_path: Path) -> None:
    mem_path = tmp_path / ".cad-memory" / "project-preferences.json"
    barrier = threading.Barrier(8)

    def _worker(tid: int) -> None:
        barrier.wait(timeout=5.0)
        for step in range(6):
            record_preference_observation(
                mem_path,
                part_family=f"family_{tid}",
                key="linear_dimension_decimals" if step % 2 == 0 else "hole_callout_style",
                value=(tid % 3) + 1 if step % 2 == 0 else "nx_phi",
                source_drawing=f"thread-{tid}-step-{step}.dxf",
                note=f"thread-{tid}-step-{step}",
                confirm=True,
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_worker, i) for i in range(8)]
        for f in futs:
            f.result(timeout=15.0)

    # Zero leftover .tmp files and all 16 distinct (part_family, key) rules preserved with exact 3 occurrences each
    leftovers = list(mem_path.parent.glob("*.tmp"))
    assert leftovers == []
    store = load_preference_store(mem_path)
    assert len(store.entries) == 16
    assert sum(p.occurrences for p in store.entries) == 8 * 6

    # Verify HTTP teaching of Studio default phrase & 0.01 precision phrase + compiler application
    ws = tmp_path / "pref_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        r1 = client.post(
            "/api/v1/preferences",
            json={
                "action": "teach",
                "instruction_text": "本项目所有法兰线性尺寸精度保留1位小数",
                "confirm": True,
            },
        )
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["persisted_to_project_memory"] is True
        assert len(b1["entries"]) >= 1
        dec_rule = next(e for e in b1["entries"] if e["key"] == "linear_dimension_decimals")
        assert dec_rule["value"] == 1
        assert dec_rule["part_family"] == "flange"

        r2 = client.post(
            "/api/v1/preferences",
            json={
                "action": "teach",
                "instruction_text": "以后本项目尺寸精度 0.01",
                "confirm": True,
            },
        )
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["persisted_to_project_memory"] is True
        dec_rule_2 = next(e for e in b2["entries"] if e["key"] == "linear_dimension_decimals")
        assert dec_rule_2["value"] == 2

        brief_md = ws / "flange_brief.md"
        brief_md.write_text("画一个304不锈钢连接法兰，外径150内孔48厚20，在112节圆上均布6个14的螺栓孔\n", encoding="utf-8")
        compiled = compile_spec_from_files([brief_md], preference_memory_path=ws / ".cad-memory" / "project-preferences.json")
        # Family-specific flange rule (1 decimal) takes priority over wildcard '*' rule (2 decimals)
        assert compiled.geometry.parameters["linear_dimension_decimals"] == 1
    finally:
        app.state.job_manager.shutdown()


def test_vector_scene_autocad_control_codes_and_chinese_multi_layout(tmp_path: Path) -> None:
    ws = tmp_path / "scene_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    sb = app.state.sandbox
    try:
        dxf_p = ws / "control_and_layouts.dxf"
        doc = ezdxf.new("R2018", setup=True)
        doc.header["$INSUNITS"] = 4
        doc.layers.add("OUTLINE", dxfattribs={"color": 7, "lineweight": 50})
        doc.layers.add("DIM", dxfattribs={"color": 3, "lineweight": 18})
        msp = doc.modelspace()
        msp.add_circle((100, 80), 24.0, dxfattribs={"layer": "OUTLINE"})
        t1 = msp.add_text("%%c48%%p0.02", dxfattribs={"layer": "DIM", "height": 4.0})
        t1.set_placement((70, 120), align=TextEntityAlignment.LEFT)
        mt = msp.add_mtext("%%C112 均布 %%D60 %%u基准A%%u %%o外圆%%o", dxfattribs={"layer": "DIM", "char_height": 4.0})
        mt.set_location((70, 132))
        dim = msp.add_linear_dim(base=(100, 40), p1=(76, 80), p2=(124, 80), text="%%c48%%p0.05", dxfattribs={"layer": "DIM"})
        dim.render()

        # Rename default Layout1 or create Chinese PaperSpace layout "布局1" with border + active VIEWPORT
        cn_layout = doc.layouts.new("布局1")
        cn_layout.page_setup(size=(420, 297), margins=(10, 10, 10, 10), units="mm")
        cn_layout.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True, dxfattribs={"layer": "OUTLINE"})
        t_ps = cn_layout.add_text("图框标题：%%c48 法兰详图 (布局1)", dxfattribs={"layer": "OUTLINE", "height": 6.0})
        t_ps.set_placement((280, 22), align=TextEntityAlignment.LEFT)
        vp = cn_layout.add_viewport(
            center=(180, 150),
            size=(240, 180),
            view_center_point=(100, 90),
            view_height=140,
        )
        vp.dxf.status = 1
        doc.saveas(dxf_p)

        # 1. Model space control code decoding & available_layouts list
        sc_model = extract_dxf_vector_scene(dxf_p)
        assert sc_model["active_layout"] == "Model"
        assert "Model" in sc_model["available_layouts"]
        assert "布局1" in sc_model["available_layouts"]
        text_strings = [p["t"] for p in sc_model["primitives"] if p["k"] == "text"]
        joined = " | ".join(text_strings)
        assert "⌀48±0.02" in joined
        assert "⌀112" in joined and "°60" in joined
        assert "⌀48±0.05" in joined
        assert "%%" not in joined

        outline_lyr = next(l for l in sc_model["layers"] if l["name"] == "OUTLINE")
        assert math.isclose(outline_lyr["lineweight_mm"], 0.50, abs_tol=1e-3)

        # 2. Paper space "布局1" rendering via POST /api/v1/cad-scene, GET /api/v1/tasks/{id}/cad-scene, and MCP tool
        r_ps = client.post("/api/v1/cad-scene", json={"dxf_path": str(dxf_p), "layout_name": "布局1"})
        assert r_ps.status_code == 200, r_ps.text
        ps_scene = r_ps.json()
        assert ps_scene["active_layout"] == "布局1"
        assert "布局1" in ps_scene["available_layouts"]
        ps_texts = " | ".join(p["t"] for p in ps_scene["primitives"] if p["k"] == "text")
        assert "图框标题：⌀48 法兰详图 (布局1)" in ps_texts
        # Viewport also projects ModelSpace circle/text into "布局1"!
        assert any(p["k"] == "circle" for p in ps_scene["primitives"])

        # Allocate a task so GET /api/v1/tasks/{task_id}/cad-scene?layout_name=布局1 is also verified
        tid, tdir = sb.allocate_task_dir("layouttest")
        out_sub = tdir / "output"
        out_sub.mkdir(parents=True, exist_ok=True)
        task_dxf = out_sub / "drawing.dxf"
        shutil.copy2(dxf_p, task_dxf)
        sb.write_task_metadata(tid, {"task_id": tid, "artifacts": [{"name": "drawing.dxf", "path": str(task_dxf)}]})

        r_get_ps = client.get(f"/api/v1/tasks/{tid}/cad-scene", params={"layout_name": "布局1"})
        assert r_get_ps.status_code == 200, r_get_ps.text
        assert r_get_ps.json()["active_layout"] == "布局1"

        mcp_ps = call_mcp_tool(sb, "cad_app_load_scene", {"task_id": tid, "layout_name": "布局1"})
        assert mcp_ps["isError"] is False
        assert mcp_ps["structuredContent"]["cad_scene"]["active_layout"] == "布局1"
    finally:
        app.state.job_manager.shutdown()


def test_mcp_app_ui_ghost_before_primitives_and_space_input_guard(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    viewer_html = get_mcp_app_viewer_html()
    assert "🟦 点选/框选提问/改图" in viewer_html
    assert "ghost_before_primitives" in viewer_html

    m = re.search(r"<script>(.*)</script>", viewer_html, flags=re.DOTALL)
    assert m is not None
    raw_js = m.group(1)

    chk_file = tmp_path / "mcp_app_check.js"
    chk_file.write_text(raw_js, encoding="utf-8")
    chk = subprocess.run([node_bin, "--check", str(chk_file)], capture_output=True, text=True, check=False)
    assert chk.returncode == 0, chk.stderr

    harness = tmp_path / "mcp_app_runtime.cjs"
    harness.write_text(
        """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");

const strokes = [];
const ctx2d = {
  save() {}, restore() {}, scale() {}, clearRect() {}, fillRect() {}, strokeRect() {},
  beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {},
  stroke() { strokes.push({ strokeStyle: this.strokeStyle, dash: [...(this._dash || [])] }); },
  setLineDash(d) { this._dash = d || []; },
  translate() {}, rotate() {}, fillText() {}, quadraticCurveTo() {},
  measureText(t) { return { width: String(t).length * 7 }; },
};

const winListeners = {};
const elements = new Map();
function makeEl(id, tag = "DIV") {
  const listeners = {};
  return {
    id, tagName: tag, style: { display: id === "cv3d" ? "none" : "block" }, value: "", textContent: "",
    parentElement: {
      style: { display: id === "cv3d" ? "none" : "block" },
      getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; },
    },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; },
    getContext() { return ctx2d; },
    clientWidth: 800, clientHeight: 600, width: 800, height: 600,
    _listeners: listeners,
  };
}
["cv2d", "cv3d", "vp2d", "vp3d", "stage", "promptPill", "pillHits", "pillSubmit", "pillCancel",
 "btn2D", "btn3D", "btnSplit", "btnFit", "btnMarquee", "btnPan", "btnTheme", "btnUndo", "btnVecDiff", "coordInfo"
].forEach(id => elements.set(id, makeEl(id, id.startsWith("cv") ? "CANVAS" : "DIV")));
elements.set("pillInput", makeEl("pillInput", "INPUT"));

const sandbox = {
  console, Math, Number, String, Boolean, Array, Object, Set, Map, JSON, Promise,
  setTimeout: () => 1, clearTimeout: () => {}, requestAnimationFrame: fn => fn(),
  devicePixelRatio: 1,
  parent: { postMessage() {} },
  window: {
    devicePixelRatio: 1,
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  },
  document: {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeEl(id));
      return elements.get(id);
    },
  },
};
vm.createContext(sandbox);
const src = fs.readFileSync(process.argv[2], "utf8") + `
;globalThis.__testHook = {
  setDiffState(scene, diff) { cadScene = scene; currentVectorDiff = diff; vecDiffActive = true; draw2D(); },
  getSpacePressed() { return spacePressed; },
};`;
vm.runInContext(src, sandbox);

// 1. Verify Space inside <input> or <textarea> does NOT lock spacePressed
for (const fn of (winListeners.keydown || [])) {
  fn({ code: "Space", target: { tagName: "INPUT", isContentEditable: false } });
  fn({ code: "Space", target: { tagName: "TEXTAREA", isContentEditable: false } });
}
assert.equal(sandbox.__testHook.getSpacePressed(), false);

// Pressing Space on canvas/body DOES engage spacePressed, and keyup clears it
for (const fn of (winListeners.keydown || [])) {
  fn({ code: "Space", target: { tagName: "BODY", isContentEditable: false } });
}
assert.equal(sandbox.__testHook.getSpacePressed(), true);
for (const fn of (winListeners.keyup || [])) {
  fn({ code: "Space", target: { tagName: "BODY", isContentEditable: false } });
}
assert.equal(sandbox.__testHook.getSpacePressed(), false);

// 2. Verify ghost_before_primitives renders crimson red dashed (#dc2626)
strokes.length = 0;
sandbox.__testHook.setDiffState(
  { bounds_mm: [0, 0, 100, 100], layers: [{ name: "OUTLINE", hex_light: "#111827" }], primitives: [] },
  {
    added_handles: [],
    modified_handles: ["A1"],
    ghost_before_primitives: [
      { k: "circle", l: "OUTLINE", h: "A1", d: [50, 50, 12] },
      { k: "seg", l: "OUTLINE", h: "A2", d: [10, 10, 90, 10] },
    ],
  }
);
const redDashed = strokes.filter(s => s.strokeStyle === "#dc2626" && s.dash.length === 2);
assert.equal(redDashed.length, 2);
""",
        encoding="utf-8",
    )
    res = subprocess.run([node_bin, str(harness), str(chk_file)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"MCP App runtime check failed:\n{res.stdout}\n{res.stderr}"


def test_checkpoint_rollback_appends_new_version_without_overwriting_history(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    ws = tmp_path / "cp_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        v0_dxf = _make_flange_dxf(ws / "uploads" / "flange_v0.dxf")
        v0_sha = sha256_file(v0_dxf)

        # Create manual checkpoint on v0
        r_cp = client.post("/api/v1/checkpoints", json={"action": "create", "dxf_path": str(v0_dxf), "label": "v0-snap"})
        assert r_cp.status_code == 200, r_cp.text
        cp_id = r_cp.json()["checkpoint_id"]

        # Create v1 via formal IR revision (adds a center pilot hole)
        r_v1 = client.post(
            "/api/v1/tasks/revise-ir",
            json={
                "dxf_path": str(v0_dxf),
                "ir": {
                    "schema_version": "cad-revision-ir/v2",
                    "baseline_sha256": v0_sha,
                    "operations": [{"op": "add_circle_hole", "center": [120.0, 150.0], "diameter": 10.0}],
                },
            },
        )
        assert r_v1.status_code == 200, r_v1.text
        v1_body = r_v1.json()
        v1_dxf = Path(v1_body["output_path"])
        v1_sha = sha256_file(v1_dxf)
        assert v1_sha != v0_sha

        # Rollback checkpoint via /api/v1/tasks/revise-ir while currently on v1
        r_rb = client.post(
            "/api/v1/tasks/revise-ir",
            json={"dxf_path": str(v1_dxf), "rollback_checkpoint_id": cp_id},
        )
        assert r_rb.status_code == 200, r_rb.text
        rb_body = r_rb.json()
        v2_dxf = Path(rb_body["output_path"])
        assert v2_dxf.is_file()
        assert v2_dxf.resolve() != v0_dxf.resolve()
        assert v2_dxf.resolve() != v1_dxf.resolve()
        # Content restored to v0's exact SHA-256, while v1 file on disk is 100% untouched!
        assert sha256_file(v2_dxf) == v0_sha
        assert sha256_file(v1_dxf) == v1_sha
        assert rb_body["vector_diff"] is not None

        # Verify Studio JS rollbackLatestStudioCheckpoint pushes v2 onto versionStack2D without clearing v0/v1!
        html = render_studio_html()
        s1 = html[html.index("function selectRevisedDrawing2D") : html.index("function findClickedPinIndex2D")]
        s2 = html[html.index("async function exportCurrentDrawingAsDwg") : html.index("function renderEntityList")]
        js_payload = json.dumps({"cp_id": cp_id, "v0_path": str(v0_dxf), "v0_sha": v0_sha, "v1_body": v1_body, "rb_body": rb_body})

        script = tmp_path / "cp_rollback_studio.cjs"
        script.write_text(
            f"const FIX = {js_payload};\n"
            + """
const assert = require("node:assert/strict");
const els = new Map();
function el(id) {
  if (!els.has(id)) els.set(id, { style: {}, replaceChildren() {}, classList: { toggle() {}, add() {}, remove() {} } });
  return els.get(id);
}
global.document = { getElementById: el, createElement: () => ({ click() {} }) };
let activeTab = "revise", lastTaskData = null, lastNlDiffPair = null;
let currentAcceptance2D = null, highlightedHandle = null, highlightedHandleSet = null, savedRegionPins2D = [];
let currentVectorDiff2D = null, vectorDiffActive2D = false, legacyAuditIssues2D = [];
let versionStack2D = [], versionCursor2D = -1;
let cadScene = { dxf_path: FIX.v0_path, sha256: FIX.v0_sha };
let revState = { dxfPath: FIX.v0_path, sha256: FIX.v0_sha, units: "mm", entities: [{ handle: "10" }] };
const calls = [];
function authHeaders() { return {}; }
function setAlert() {} function clearProcess() {} function closePromptPill2D() {}
function renderPinChipsBar2D() {} function renderLayerPanel() {} function resizeCanvases() {}
function fit2DCamera() {} function draw2DScene() {} function renderReviseSidebar() {}
function syncVersionButtons2D() {} function renderArtifactBar2D() { return { synced: true }; }
async function fetch(url, opts = {}) {
  const body = opts.body ? JSON.parse(opts.body) : {};
  calls.push({ url, body });
  if (url === "/api/v1/checkpoints" && body.action === "list") {
    return { ok: true, json: async () => ({ checkpoints: [{ checkpoint_id: FIX.cp_id, source_dxf_path: FIX.v0_path }] }) };
  }
  if (url === "/api/v1/tasks/revise-ir" && body.rollback_checkpoint_id === FIX.cp_id) {
    return { ok: true, json: async () => FIX.rb_body };
  }
  throw new Error("Unexpected URL: " + url);
}
"""
            + s1
            + "\n"
            + s2
            + """
(async () => {
  initVersionStack2D(FIX.v0_path, cadScene, FIX.v0_sha, "v0 原图", []);
  selectRevisedDrawing2D({ ...FIX.v1_body, output_path: FIX.v1_body.output_path }, "v1 改图");
  assert.equal(versionStack2D.length, 2);
  assert.equal(versionCursor2D, 1);

  await rollbackLatestStudioCheckpoint();

  // Must call /api/v1/tasks/revise-ir (NOT in-place /api/v1/checkpoints rollback) and APPEND v2!
  assert.equal(calls.some(c => c.url === "/api/v1/tasks/revise-ir" && c.body.rollback_checkpoint_id === FIX.cp_id), true);
  assert.equal(calls.some(c => c.url === "/api/v1/checkpoints" && c.body.action === "rollback"), false);
  assert.equal(versionStack2D.length, 3);
  assert.equal(versionCursor2D, 2);
  assert.equal(revState.dxfPath, FIX.rb_body.output_path);
  assert.equal(revState.sha256, FIX.v0_sha);

  // Undo back to v1 still works because versionStack2D was NOT wiped!
  applyVersionNode2D(1);
  assert.equal(versionCursor2D, 1);
  assert.equal(revState.dxfPath, FIX.v1_body.output_path);
})().catch(err => { console.error(err); process.exitCode = 1; });
""",
            encoding="utf-8",
        )
        run_cp = subprocess.run([node_bin, str(script)], capture_output=True, text=True, check=False)
        assert run_cp.returncode == 0, f"Studio checkpoint rollback test failed:\n{run_cp.stdout}\n{run_cp.stderr}"
    finally:
        app.state.job_manager.shutdown()


def test_dry_run_preview_diff_and_redline_closeout_items_contracts(tmp_path: Path) -> None:
    ws = tmp_path / "ux_api_ws"
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        flange_dxf = _make_flange_dxf(ws / "flange_dryrun.dxf")
        orig_sha = sha256_file(flange_dxf)
        inv = client.post("/api/v1/tasks/inventory", json={"dxf_path": str(flange_dxf)}).json()
        bolt_circles = [
            e for e in inv["entities"] if e["type"] == "CIRCLE" and e["layer"] == "FLANGE_BOLTS"
        ]
        assert len(bolt_circles) == 4
        first_bolt = bolt_circles[0]["handle"]

        # 1. Dry-Run on /api/v1/tasks/revise returns preview_vector_diff without mutating source DXF
        r_dr_plan = client.post(
            "/api/v1/tasks/revise",
            json={
                "dxf_path": str(flange_dxf),
                "dry_run": True,
                "plan": {
                    "schema": "cad-revision/v1",
                    "baseline_sha256": orig_sha,
                    "units": "mm",
                    "tolerance": 1e-4,
                    "operations": [{"id": "op-del", "type": "delete_entities", "targets": [{"handle": first_bolt}]}],
                },
            },
        )
        assert r_dr_plan.status_code == 200, r_dr_plan.text
        dr_plan_diff = r_dr_plan.json()["preview_vector_diff"]
        assert dr_plan_diff is not None
        assert first_bolt in dr_plan_diff["deleted_handles"]
        assert len(dr_plan_diff["ghost_before_primitives"]) >= 1
        assert sha256_file(flange_dxf) == orig_sha

        # 2. Dry-Run on /api/v1/tasks/revise-ir returns preview_after_primitives in preview_vector_diff
        r_dr_ir = client.post(
            "/api/v1/tasks/revise-ir",
            json={
                "dxf_path": str(flange_dxf),
                "dry_run": True,
                "ir": {
                    "schema_version": "cad-revision-ir/v2",
                    "baseline_sha256": orig_sha,
                    "operations": [{"op": "add_circle_hole", "center": [120.0, 150.0], "diameter": 16.0}],
                },
            },
        )
        assert r_dr_ir.status_code == 200, r_dr_ir.text
        dr_ir_diff = r_dr_ir.json()["preview_vector_diff"]
        assert dr_ir_diff is not None
        assert len(dr_ir_diff["preview_after_primitives"]) >= 1
        assert dr_ir_diff["impact_bounds_mm"] is not None
        assert sha256_file(flange_dxf) == orig_sha

        # 3. Dry-Run on /api/v1/tasks/revise-nl returns preview_vector_diff with both ghost_before & preview_after
        r_dr_nl = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "dxf_path": str(flange_dxf),
                "prompt_text": "把孔改成Φ18",
                "region_box": [240.0, 140.0, 260.0, 160.0],
                "candidate_handles": [first_bolt],
                "dry_run": True,
            },
        )
        assert r_dr_nl.status_code == 200, r_dr_nl.text
        dr_nl_diff = r_dr_nl.json()["preview_vector_diff"]
        assert dr_nl_diff is not None
        assert len(dr_nl_diff["ghost_before_primitives"]) >= 1
        assert len(dr_nl_diff["preview_after_primitives"]) >= 1
        assert sha256_file(flange_dxf) == orig_sha

        # 4. Redline PDF closeout returns structured closeout_items ([RL-01]...[RL-02]) with padded_box & handles
        redline_pdf = ws / "flange_review_2items.pdf"
        create_redline_pdf_from_dxf(
            flange_dxf,
            redline_pdf,
            markups=[
                {"id": "RL-01", "bounds_cad": [242.0, 142.0, 258.0, 158.0], "text": "将此处通孔直径改为 Ø18"},
                {"id": "RL-02", "bounds_cad": [142.0, 142.0, 158.0, 158.0], "text": "此处孔位请核对加工公差"},
            ],
        )
        r_rl = client.post(
            "/api/v1/tasks/redline-closeout",
            json={"dxf_path": str(flange_dxf), "redline_pdf_path": str(redline_pdf), "auto_execute": True},
        )
        assert r_rl.status_code == 200, r_rl.text
        rl_data = r_rl.json()
        items = rl_data["closeout_items"]
        assert len(items) == 2
        assert items[0]["id"] == "RL-01" and items[0]["page"] == 1
        assert isinstance(items[0]["padded_box"], list) and len(items[0]["padded_box"]) == 4
        assert len(items[0]["handles"]) >= 1
        assert items[1]["id"] == "RL-02"
    finally:
        app.state.job_manager.shutdown()


def test_studio_csp_syntax_races_and_four_ux_upgrades_in_node(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    studio_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "cad_skill_core"
        / "web_assets"
        / "assets"
        / "studio"
    )
    js_files = sorted(studio_dir.glob("*.js"))
    assert len(js_files) >= 12
    for jf in js_files:
        chk = subprocess.run([node_bin, "--check", str(jf)], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, f"Syntax error in {jf.name}: {chk.stderr}"

    # Strict zero-inline-event CSP check across all zones + assembled Studio bundle syntax check
    for zone in ("all", "mech", "civil", "env", "elec"):
        html_z = render_studio_html(initial_zone=zone)
        markup = re.sub(r"<script\b[^>]*>.*?</script>", "", html_z, flags=re.DOTALL | re.IGNORECASE)
        markup = re.sub(r"<style\b[^>]*>.*?</style>", "", markup, flags=re.DOTALL | re.IGNORECASE)
        inline_attrs = re.findall(r"\bon[a-z]+\s*=", markup, flags=re.IGNORECASE)
        assert inline_attrs == [], f"CSP violation in zone={zone}: {inline_attrs}"

    full_html = render_studio_html()
    assert 'onclick="' not in full_html
    assert 'onchange="' not in full_html
    assert 'oninput="' not in full_html
    for expected_ctrl in ("btnPlotPreview2D", "dryRunPreviewBar2D", "layoutTabsBar2D", "pillDryRun2D"):
        assert expected_ctrl in full_html

    m_script = re.search(r"<script>(.*)</script>", full_html, flags=re.DOTALL)
    assert m_script is not None
    assembled_js = tmp_path / "studio_assembled.js"
    assembled_js.write_text(m_script.group(1), encoding="utf-8")
    chk_full = subprocess.run([node_bin, "--check", str(assembled_js)], capture_output=True, text=True, check=False)
    assert chk_full.returncode == 0, f"Assembled Studio script syntax error:\n{chk_full.stderr}"

    # Run comprehensive VM harness exercising all 4 Studio 2.0 UX upgrades + race & warning fixes
    vm_test = tmp_path / "studio_wave2_vm.cjs"
    vm_test.write_text(
        """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");

const drawLog = { strokes: [], rects: [] };
const ctx2d = {
  _dash: [], strokeStyle: "", fillStyle: "", lineWidth: 1, globalAlpha: 1,
  save() {}, restore() {}, scale() {}, clearRect() {},
  fillRect(x, y, w, h) { drawLog.rects.push({ kind: "fill", fillStyle: this.fillStyle, x, y, w, h }); },
  strokeRect(x, y, w, h) {
    drawLog.rects.push({ kind: "stroke", strokeStyle: this.strokeStyle, dash: [...this._dash], lw: this.lineWidth, x, y, w, h });
  },
  beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {},
  stroke() {
    drawLog.strokes.push({ strokeStyle: this.strokeStyle, lw: this.lineWidth, dash: [...this._dash], alpha: this.globalAlpha });
  },
  setLineDash(d) { this._dash = Array.isArray(d) ? [...d] : []; },
  translate() {}, rotate() {}, fillText() {}, quadraticCurveTo() {},
  measureText(t) { return { width: String(t).length * 7 }; },
};

const elements = new Map();
const execButtons = [];
function makeEl(id, tag = "DIV") {
  const listeners = {};
  const obj = {
    id, tagName: tag, style: { display: "none" }, dataset: {}, value: "", textContent: "", innerHTML: "",
    parentElement: {
      style: { display: id === "viewer3d" ? "none" : "block" },
      clientWidth: 960,
      clientHeight: 640,
      getBoundingClientRect() { return { left: 0, top: 0, width: 960, height: 640 }; },
    },
    disabled: false, checked: true, width: 960, height: 640, clientWidth: 960, clientHeight: 640,
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      toggle(c, f) { if (f === undefined) { if (this._s.has(c)) this._s.delete(c); else this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    setAttribute(k, v) { this[k] = v; },
    getAttribute(k) { return this[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    replaceChildren() { this.innerHTML = ""; },
    appendChild() {},
    append() {},
    focus() {},
    select() {},
    click() { if (typeof this.onclick === "function") this.onclick({ currentTarget: this, preventDefault() {}, stopPropagation() {} }); },
    getBoundingClientRect() { return { left: 0, top: 0, width: 960, height: 640 }; },
    getContext() { return ctx2d; },
    _listeners: listeners,
  };
  return obj;
}

const bDry = makeEl("btnFooterRevDryRun", "BUTTON");
const bApp = makeEl("btnFooterRevApply", "BUTTON");
execButtons.push(bDry, bApp);
elements.set("btnFooterRevDryRun", bDry);
elements.set("btnFooterRevApply", bApp);
elements.set("canvas2d", makeEl("canvas2d", "CANVAS"));
elements.set("viewer3d", makeEl("viewer3d", "CANVAS"));
elements.set("measureOverlay2D", {
  ...makeEl("measureOverlay2D", "SVG"),
  querySelectorAll() { return [makeEl("c0"), makeEl("c1"), makeEl("c2")]; },
  querySelector() { return makeEl("poly"); },
});

const winListeners = {};
const docListeners = {};
let fetchHandler = async (url) => ({ ok: true, status: 200, text: async () => "{}", json: async () => ({}) });

const sandbox = {
  console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, JSON, Promise, RegExp, Error, Date,
  URLSearchParams, parseFloat, parseInt, isFinite, NaN, Infinity,
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  fetch: (url, opts) => fetchHandler(url, opts),
  URL: { createObjectURL: () => "blob:mock", revokeObjectURL: () => {} },
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {} },
  window: {
    devicePixelRatio: 1,
    location: { search: "" },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); },
  },
  document: {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeEl(id));
      return elements.get(id);
    },
    createElement(tag) { return makeEl("dyn", String(tag).toUpperCase()); },
    querySelectorAll(sel) {
      if (sel === '[data-action="exec-revision"]') return execButtons;
      return [];
    },
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); },
  },
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);

const bundleSrc = fs.readFileSync(process.argv[2], "utf8") + `
;globalThis.__api = {
  setScene(sc) { cadScene = sc; lastLayoutSceneRef2D = null; },
  setHidden(arr) { hiddenLayers = new Set(arr); },
  getMarqueeBounds() { return getMarqueeEntityBounds2D(); },
  hitMarquee(x0, y0, x1, y1, mode) { return hitTestMarquee2D(x0, y0, x1, y1, mode); },
  mergeShift(base, delta) { return mergeShiftSelection2D(base, delta); },
  setMarqueeState(m) { activeMarquee2D = m; isSelectingBox2D = true; draw2DScene(); isSelectingBox2D = false; },
  syncLayouts(sc) { lastLayoutSceneRef2D = null; syncLayoutSelector2D(sc); },
  setPlotPreview(on) { setPlotPreviewMode2D(on); },
  setCamScale(s) { camScale = s; draw2DScene(); },
  getCam() { return { camScale, camPanX, camPanY }; },
  getHighlighted() { return highlightedHandleSet ? Array.from(highlightedHandleSet) : []; },
  teachPref: () => teachPreferenceStudio(),
  setRev(st) { revState = st; },
  execRev: (dr) => executeRevision(dr),
  getDryRun: () => activeDryRunPreview2D,
  confirmDry: () => confirmDryRunPreview2D(),
  dismissDry: () => dismissDryRunPreview2D(false),
  setRedlineItems(items) { redlineCloseoutItems2D = items; renderRedlineCloseoutCardsStudio({ total: items.length }); },
  getRedlineItems: () => redlineCloseoutItems2D,
  focusRedline: (i) => focusRedlineCloseoutItemStudio(i),
  rerunRedline: (i) => rerunSingleRedlineItemStudio(i),
  getVersionLen: () => versionStack2D.length,
  initVer: (p, sc, sha) => initVersionStack2D(p, sc, sha, "v0"),
  bumpToken: (ch) => nextStudioReqToken(ch),
};`;
vm.runInContext(bundleSrc, sandbox);
const api = sandbox.__api;
const plain = v => JSON.parse(JSON.stringify(v));

(async () => {
  const testScene = {
    dxf_path: "/ws/flange.dxf",
    sha256: "a".repeat(64),
    bounds_mm: [0, 0, 200, 150],
    active_layout: "Model",
    available_layouts: ["Model", "布局1", "详图A"],
    layouts: [{ name: "Model", viewport_count: 0 }, { name: "布局1", viewport_count: 2 }, { name: "详图A", viewport_count: 1 }],
    layers: [
      { name: "A,B", aci: 7, hex_light: "#111827", hex_dark: "#f8fafc", lineweight_mm: 0.60, plottable: true },
      { name: "C", aci: 3, hex_light: "#16a34a", hex_dark: "#4ade80", lineweight_mm: 0.25, plottable: true },
      { name: "A", aci: 1, hex_light: "#dc2626", hex_dark: "#f87171", lineweight_mm: 0.35, plottable: true },
      { name: "B,C", aci: 5, hex_light: "#2563eb", hex_dark: "#60a5fa", lineweight_mm: 0.18, plottable: true },
      { name: "HATCH", aci: 8, hex_light: "#94a3b8", hex_dark: "#64748b", lineweight_mm: 0.13, plottable: true },
      { name: "DEFPOINTS", aci: 7, hex_light: "#94a3b8", hex_dark: "#94a3b8", lineweight_mm: 0.25, plottable: false },
    ],
    primitives: [
      { k: "circle", h: "H_IN", l: "A,B", d: [50, 50, 8] },        // fully inside [30, 30, 70, 70]
      { k: "seg", h: "H_CROSS", l: "C", d: [10, 50, 120, 50] },     // crosses [30, 30, 70, 70], extends outside!
      { k: "circle", h: "H_OUT", l: "A", d: [160, 120, 6] },        // completely outside [30, 30, 70, 70]
      { k: "seg", h: "H_GRAY", l: "HATCH", d: [20, 20, 40, 20] },   // ACI 8 gray hatch
      { k: "seg", h: "H_DEF", l: "DEFPOINTS", d: [0, 140, 200, 140] } // non-plottable DEFPOINTS
    ],
    primitive_count: 5,
  };
  api.setScene(testScene);
  api.initVer("/ws/flange.dxf", testScene, testScene.sha256);

  // 1. hiddenKey JSON.stringify collision immunity: ["A,B", "C"] vs ["A", "B,C"]
  api.setHidden(["A,B", "C"]);
  const b1 = plain(api.getMarqueeBounds()).map(e => e.h);
  assert.equal(b1.includes("H_IN"), false);
  assert.equal(b1.includes("H_OUT"), true);

  api.setHidden(["A", "B,C"]);
  const b2 = plain(api.getMarqueeBounds()).map(e => e.h);
  assert.equal(b2.includes("H_IN"), true);
  assert.equal(b2.includes("H_OUT"), false);
  api.setHidden([]);

  // 2. AutoCAD Window (left->right) vs Crossing (right->left) + Shift add/subtract
  const winHits = plain(api.hitMarquee(30, 30, 70, 70, "window"));
  assert.deepEqual(winHits, ["H_IN"]); // H_CROSS excluded in Window mode!

  const crossHits = plain(api.hitMarquee(30, 30, 70, 70, "crossing"));
  assert.deepEqual(crossHits, ["H_IN", "H_CROSS"]); // H_CROSS included in Crossing mode!

  // Check canvas marquee visual styles: Window = solid blue (#1668dc, dash []), Crossing = dashed green (#10b981, dash [6,4])
  drawLog.rects.length = 0;
  api.setMarqueeState({ wx0: 30, wy0: 30, wx1: 70, wy1: 70, mode: "window", handles: winHits });
  assert.equal(drawLog.rects.some(r => r.kind === "stroke" && r.strokeStyle === "#1668dc" && r.dash.length === 0), true);

  drawLog.rects.length = 0;
  api.setMarqueeState({ wx0: 30, wy0: 30, wx1: 70, wy1: 70, mode: "crossing", handles: crossHits });
  assert.equal(drawLog.rects.some(r => r.kind === "stroke" && r.strokeStyle === "#10b981" && r.dash.length === 2), true);

  // Shift selection add & subtract
  assert.deepEqual(plain(api.mergeShift(["H_IN"], ["H_OUT"])), ["H_IN", "H_OUT"]);
  assert.deepEqual(plain(api.mergeShift(["H_IN", "H_OUT"], ["H_IN"])), ["H_OUT"]);

  // 3. Bottom Multi-Layout Tabs ([Model] [布局1] [详图A]) + Top Plot Preview (LWT) physical lineweight scaling
  api.syncLayouts(testScene);
  const tabsBar = elements.get("layoutTabsBar2D");
  assert.equal(tabsBar.style.display, "flex");
  assert.equal(tabsBar.innerHTML.includes('data-layout="Model"'), true);
  assert.equal(tabsBar.innerHTML.includes('data-layout="布局1"'), true);
  assert.equal(tabsBar.innerHTML.includes('data-layout="详图A"'), true);

  api.setPlotPreview(true);
  drawLog.strokes.length = 0;
  api.setCamScale(2.0);
  const strokesScale2 = [...drawLog.strokes];
  // Primary ink #0f172a with lw = 0.60 * 2.0 = 1.2, grayscale #64748b for ACI 8, and DEFPOINTS skipped!
  assert.equal(strokesScale2.some(s => s.strokeStyle === "#0f172a" && Math.abs(s.lw - 1.2) < 1e-6), true);
  assert.equal(strokesScale2.some(s => s.strokeStyle === "#64748b"), true);

  drawLog.strokes.length = 0;
  api.setCamScale(5.0);
  const strokesScale5 = [...drawLog.strokes];
  // At camScale = 5.0, 0.60 mm physical lineweight scales proportionally to 3.0 px!
  assert.equal(strokesScale5.some(s => s.strokeStyle === "#0f172a" && Math.abs(s.lw - 3.0) < 1e-6), true);
  api.setPlotPreview(false);

  // 4. teachPreferenceStudio honest yellow warning when 0 rules or persisted_to_project_memory === false
  const el = id => sandbox.document.getElementById(id);
  el("prefTeachInput").value = "随便聊一句无关的话";
  const prefBox = el("prefResultBox");
  fetchHandler = async () => ({
    ok: true, status: 200,
    text: async () => JSON.stringify({ entries: [], persisted_to_project_memory: false, scope: "task_only" }),
    json: async () => ({ entries: [], persisted_to_project_memory: false, scope: "task_only" }),
  });
  await api.teachPref();
  assert.equal(prefBox.textContent.includes("⚠️"), true);
  assert.equal(prefBox.style.color, "#fbbf24");

  // 5. executeRevision inFlight lock, button disable, Visual Dry-Run Overlay + Enter/Esc, and stale-token drop
  el("revOpKind").value = "delete_entities";
  el("ro_target").value = "H_IN";
  api.setRev({ dxfPath: "/ws/flange.dxf", sha256: testScene.sha256, units: "mm", entities: [{ handle: "H_IN" }] });

  let resolveRev = null;
  let revCalls = 0;
  fetchHandler = (url, opts) => {
    revCalls++;
    return new Promise(r => { resolveRev = r; });
  };
  const p1 = api.execRev(true);
  const p2 = api.execRev(true); // Concurrent duplicate must be blocked by _inFlight!
  assert.equal(revCalls, 1);
  assert.equal(bDry.disabled, true);
  assert.equal(bApp.disabled, true);

  drawLog.strokes.length = 0;
  resolveRev({
    ok: true, status: 200,
    text: async () => JSON.stringify({
      status: "dry_run_ok",
      preview_vector_diff: {
        ghost_before_primitives: [{ k: "circle", l: "A,B", h: "H_IN", d: [50, 50, 8] }],
        preview_after_primitives: [{ k: "circle", l: "A,B", h: "H_NEW", d: [50, 50, 12] }],
        impact_bounds_mm: [38, 38, 62, 62],
        summary: { added: 1, modified: 0, deleted: 1 },
      },
    }),
  });
  await p1;
  await p2;
  assert.equal(bDry.disabled, false);
  assert.notEqual(api.getDryRun(), null);
  assert.equal(el("dryRunPreviewBar2D").style.display, "flex");
  // Red dashed ghost (#ef4444) + Cyan dashed after (#06b6d4) rendered on 2D canvas!
  assert.equal(drawLog.strokes.some(s => s.strokeStyle === "#ef4444" && s.dash.length === 2), true);
  assert.equal(drawLog.strokes.some(s => s.strokeStyle === "#06b6d4" && s.dash.length === 2), true);

  // Esc cancels Dry-Run overlay cleanly
  for (const fn of (winListeners.keydown || [])) {
    fn({ key: "Escape", preventDefault() {}, target: { tagName: "BODY" } });
  }
  assert.equal(api.getDryRun(), null);
  assert.equal(el("dryRunPreviewBar2D").style.display, "none");

  // Stale response after nextStudioReqToken("exec-revision") bump is ignored
  let resolveStale = null;
  fetchHandler = () => new Promise(r => { resolveStale = r; });
  const pStale = api.execRev(false);
  api.bumpToken("exec-revision"); // Newer request invalidates pStale!
  resolveStale({
    ok: true, status: 200,
    text: async () => JSON.stringify({
      task_id: "stale",
      artifacts: [{ name: "drawing.dxf", path: "/ws/stale.dxf", sha256: "b".repeat(64) }],
      scene: { ...testScene, dxf_path: "/ws/stale.dxf", sha256: "b".repeat(64) },
      inventory: { sha256: "b".repeat(64), units: "mm", entities: [] },
    }),
  });
  await pStale;
  assert.equal(api.getVersionLen(), 1); // Stale response dropped!

  // 6. Redline PDF interactive [RL-01] closeout sidebar: focus zoom/highlight + single-item rerun
  api.setRedlineItems([
    {
      id: "RL-01",
      page: 2,
      status: "pending_manual_review",
      executed: false,
      text: "此处安装孔孔径偏小",
      padded_box: [40, 40, 60, 60],
      handles: ["H_IN"],
      action_summary: "待设计师补充具体孔径",
    },
  ]);
  const rlBox = el("redlineCloseoutBox");
  assert.equal(rlBox.style.display, "block");
  assert.equal(rlBox.innerHTML.includes("[RL-01]"), true);
  assert.equal(rlBox.innerHTML.includes("第 2 页"), true);

  api.focusRedline(0);
  assert.deepEqual(plain(api.getHighlighted()), ["H_IN"]);
  const camAfterFocus = api.getCam();
  // Camera centered at (50, 50): sx = camPanX + 50 * camScale == 480, sy = camPanY - 50 * camScale == 320
  assert.equal(Math.abs((camAfterFocus.camPanX + 50 * camAfterFocus.camScale) - 480) < 1e-4, true);
  assert.equal(Math.abs((camAfterFocus.camPanY - 50 * camAfterFocus.camScale) - 320) < 1e-4, true);

  el("rlSuppInput_0").value = "把孔改成Ø18";
  let rerunBody = null;
  fetchHandler = async (url, opts) => {
    rerunBody = JSON.parse(opts.body);
    return {
      ok: true, status: 200,
      text: async () => JSON.stringify({
        mode: "revision",
        status: "applied",
        task_id: "rl_rerun_1",
        output_path: "/ws/flange_rl1.dxf",
        new_sha256: "c".repeat(64),
        modified_handles: ["H_IN"],
        summary_zh: "已将 #H_IN 孔径修改为 Ø18",
        artifacts: [{ name: "drawing.dxf", path: "/ws/flange_rl1.dxf", sha256: "c".repeat(64) }],
        scene: { ...testScene, dxf_path: "/ws/flange_rl1.dxf", sha256: "c".repeat(64) },
      }),
    };
  };
  await api.rerunRedline(0);
  assert.equal(rerunBody.prompt_text.includes("此处安装孔孔径偏小"), true);
  assert.equal(rerunBody.prompt_text.includes("把孔改成Ø18"), true);
  assert.deepEqual(plain(rerunBody.region_box), [40, 40, 60, 60]);
  assert.equal(api.getRedlineItems()[0].status, "passed");
  assert.equal(api.getVersionLen(), 2);
})().catch(err => { console.error(err); process.exitCode = 1; });
""",
        encoding="utf-8",
    )
    run_vm = subprocess.run([node_bin, str(vm_test), str(assembled_js)], capture_output=True, text=True, check=False)
    assert run_vm.returncode == 0, f"Studio Wave 2 VM test failed:\n{run_vm.stdout}\n{run_vm.stderr}"
