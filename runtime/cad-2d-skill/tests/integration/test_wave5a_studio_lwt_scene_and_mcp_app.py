r"""Wave 5A integration tests: Studio 2.0 LWT plot fidelity, rotated/multiline text OBB,
redline/PaperSpace/Dry-Run state machine hardening, and embedded MCP App interaction fixes.

Covers all 4 problem groups from Round 4 Deep Quality Audit (WP-5A):
1. [Round 4 P1-#2] Plot Preview (LWT) `aci`/`aci_color` fidelity, PaperSpace `VIEWPORT` non-plot
   layer preservation (`DEFPOINTS` / `plot=0`), and explicit `0.00 mm` Hairline (`lw == 0`).
2. [Round 4 P1-#3 & P2-#3] `MTEXT` `get_rotation()` (`text_direction`), 9-point anchors, `\P`->`\n`,
   `%%%` literal `%` escape priority + `%%130..132` rebar symbols, `$INSUNITS=6` meter text height,
   twisted `VIEWPORT` (`view_twist_angle`) cropping, and Studio 2D OBB text picking.
3. [Round 4 P1-#4 & P2-#1 & P2-#2] Cross-drawing redline closeout reset, PaperSpace vs ModelSpace
   coordinate isolation, `#rlSuppInput_*` DOM input preservation + honest closeout status,
   frozen `dryRunPayloadSnapshot2D` + mutation invalidation, and clickable `LAYISO` restore banner.
4. [Round 4 P1-#5] Embedded `mcp_app_ui.py`: editing saved pin cancel/revision never pops last pin,
   exact `ARC` `[startAngle, endAngle]` bounds & click hit-test, and right-to-left green dashed
   Crossing selection.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import subprocess

import ezdxf
from ezdxf.enums import TextEntityAlignment
import pytest

from cad_skill_core.mcp.mcp_app_ui import get_mcp_app_viewer_html
from cad_skill_core.mcp.studio_ui import render_studio_html
from cad_skill_core.rendering.vector_scene import (
    _clean_mtext,
    decode_autocad_control_codes,
    extract_dxf_vector_scene,
)
from cad_skill_core.revision.dwg_ecosystem import (
    extract_paperspace_viewports,
    project_modelspace_primitives_through_viewport,
)


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available on bare Python runner; skipping JS VM sub-test")
    return node


def _run_node_json(tmp_path: Path, filename: str, script_source: str, extra_args: list[str] | None = None) -> dict:
    node = _require_node()
    script_file = tmp_path / filename
    script_file.write_text(script_source, encoding="utf-8")
    cmd = [node, str(script_file), *(extra_args or [])]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node script {filename} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    assert lines, f"Expected JSON output from {filename}, got empty stdout"
    return json.loads(lines[-1])


# ==============================================================================
# 1. [Round 4 P1-#2] LWT Color Fidelity, Viewport Non-Plot Layer & 0.00mm Hairline
# ==============================================================================


def test_wave5a_p1_2_lwt_aci_color_viewport_defpoints_and_hairline_zero(tmp_path: Path) -> None:
    dxf_path = tmp_path / "lwt_and_viewport.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = 4
    lyr_c = doc.layers.get("CENTER") if "CENTER" in doc.layers else doc.layers.add("CENTER", color=1)
    lyr_c.color = 1
    lyr_c.dxf.lineweight = 18

    lyr_h = doc.layers.add("HAIRLINE_LYR", color=3)
    lyr_h.dxf.lineweight = 0

    lyr_o = doc.layers.add("OUTLINE", color=7)
    lyr_o.dxf.lineweight = 50

    lyr_def = doc.layers.get("DEFPOINTS") if "DEFPOINTS" in doc.layers else doc.layers.add("DEFPOINTS", color=7)
    lyr_def.dxf.plot = 0

    lyr_vp = doc.layers.add("VP_NONPLOT", color=8)
    lyr_vp.dxf.lineweight = 25
    lyr_vp.dxf.plot = 0

    msp = doc.modelspace()
    msp.add_line((0, 50), (100, 50), dxfattribs={"layer": "CENTER"})
    msp.add_line((0, 20), (100, 20), dxfattribs={"layer": "HAIRLINE_LYR"})
    # Entity on OUTLINE (0.50mm) with explicit entity-level 0.00mm Hairline override & ACI=5 blue
    msp.add_line((0, 80), (100, 80), dxfattribs={"layer": "OUTLINE", "lineweight": 0, "color": 5})
    msp.add_circle((50, 50), 20.0, dxfattribs={"layer": "OUTLINE"})

    ps = doc.layouts.new("打印布局A3")
    ps.page_setup(size=(420, 297), margins=(10, 10, 10, 10), units="mm")
    ps.add_lwpolyline([(10, 10), (410, 10), (410, 287), (10, 287)], close=True, dxfattribs={"layer": "OUTLINE"})
    vp_def = ps.add_viewport(
        center=(150, 150),
        size=(160, 120),
        view_center_point=(50, 50),
        view_height=120,
        dxfattribs={"layer": "DEFPOINTS"},
    )
    vp_def.dxf.status = 1
    vp_np = ps.add_viewport(
        center=(320, 150),
        size=(120, 100),
        view_center_point=(50, 50),
        view_height=120,
        dxfattribs={"layer": "VP_NONPLOT"},
    )
    vp_np.dxf.status = 2
    doc.saveas(dxf_path)

    sc_model = extract_dxf_vector_scene(dxf_path)
    lyr_by_name = {item["name"]: item for item in sc_model["layers"]}

    # Consistent `aci` + `aci_color` and `plot` + `plottable` fields
    assert lyr_by_name["CENTER"]["aci"] == 1
    assert lyr_by_name["CENTER"]["aci_color"] == 1
    assert lyr_by_name["CENTER"]["plot"] is True
    assert lyr_by_name["CENTER"]["plottable"] is True

    # Explicit 0 (0.00mm Hairline) on layer & entity MUST stay 0.0 (never fallback to 0.25 / 0.50!)
    assert lyr_by_name["HAIRLINE_LYR"]["lineweight_mm"] == 0.0
    assert lyr_by_name["OUTLINE"]["lineweight_mm"] == 0.5
    hairline_override_seg = next(
        p for p in sc_model["primitives"] if p["k"] == "seg" and p["l"] == "OUTLINE"
    )
    assert hairline_override_seg["lw"] == 0.0
    assert hairline_override_seg["aci"] == 5

    # PaperSpace VIEWPORT borders keep real non-plot layer names (DEFPOINTS / VP_NONPLOT), never hardcoded "FRAME"
    sc_ps = extract_dxf_vector_scene(dxf_path, layout_name="打印布局A3")
    ps_layers = {item["name"]: item for item in sc_ps["layers"]}
    assert ps_layers["DEFPOINTS"]["plot"] is False
    assert ps_layers["DEFPOINTS"]["plottable"] is False
    assert ps_layers["VP_NONPLOT"]["plot"] is False
    assert ps_layers["VP_NONPLOT"]["plottable"] is False

    vp_polys = [p for p in sc_ps["primitives"] if p.get("vp_border") is True]
    assert len(vp_polys) == 2
    assert {p["l"] for p in vp_polys} == {"DEFPOINTS", "VP_NONPLOT"}
    assert all(p["l"] != "FRAME" for p in vp_polys)

    # In plot_only mode, non-plottable VIEWPORT borders are suppressed automatically
    sc_ps_plot = extract_dxf_vector_scene(dxf_path, layout_name="打印布局A3", plot_only=True)
    assert [p for p in sc_ps_plot["primitives"] if p.get("vp_border") is True] == []


def test_wave5a_p1_2_studio_js_lwt_plot_appearance_and_ctb(tmp_path: Path) -> None:
    full_html = render_studio_html()
    m_script = re.search(r"<script>(.*)</script>", full_html, flags=re.DOTALL)
    assert m_script is not None
    assembled_js = tmp_path / "studio_bundle_lwt.js"
    assembled_js.write_text(m_script.group(1), encoding="utf-8")

    out = _run_node_json(
        tmp_path,
        "verify_lwt.cjs",
        r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const elements = new Map();
function makeEl(id, tag = "DIV") {
  return {
    id, tagName: tag, value: "", textContent: "", innerHTML: "", disabled: false, checked: true,
    width: 960, height: 640, clientWidth: 960, clientHeight: 640,
    style: { display: "block" }, dataset: {},
    parentElement: { style: { display: "block" }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }) },
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, getAttribute: () => null, addEventListener() {},
    querySelector: () => null, querySelectorAll: () => [], replaceChildren() {}, appendChild() {}, append() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }),
    getContext: () => ({
      save() {}, restore() {}, scale() {}, fillRect() {}, strokeRect() {},
      beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {}, stroke() {},
      setLineDash() {}, translate() {}, rotate() {}, fillText() {}, measureText: () => ({ width: 20 }),
      createLinearGradient: () => ({ addColorStop() {} })
    })
  };
}
const sandbox = {
  console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, JSON, Promise, RegExp, Error, Date,
  URLSearchParams, parseFloat, parseInt, isFinite, NaN, Infinity,
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  fetch: async () => ({ ok: true, status: 200, text: async () => "{}", json: async () => ({}) }),
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {} },
  window: { devicePixelRatio: 1, location: { search: "" }, addEventListener() {} },
  document: {
    getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
    createElement(t) { return makeEl("dyn", t); },
    querySelectorAll: () => [],
    addEventListener() {}
  }
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), sandbox);

// 1. ByLayer ACI=1 (even if layer only has `aci: 1` without `aci_color`) keeps red #dc2626 in color LWT,
//    and turns #0f172a black under monochrome.ctb!
const centerPrim = { k: "seg", h: "C1", l: "CENTER", d: [0, 0, 100, 0] };
const centerLayerOnlyAci = { name: "CENTER", aci: 1, lineweight_mm: 0.18, plot: true };
const appColor = sandbox.resolvePrimitivePlotAppearance(centerPrim, centerLayerOnlyAci, 4.0, { plotOn: true, ctb: "" });
assert.equal(appColor.visible, true);
assert.equal(appColor.stroke, "#dc2626");
assert.equal(Math.abs(appColor.lw - 0.72) < 1e-6, true);

const appMono = sandbox.resolvePrimitivePlotAppearance(centerPrim, centerLayerOnlyAci, 4.0, { plotOn: true, ctb: "monochrome.ctb" });
assert.equal(appMono.stroke, "#0f172a");

// 2. Non-plottable DEFPOINTS / plot=false viewport border: faint dashed in normal mode, hidden in LWT mode!
const vpPrim = { k: "poly", h: "VP1", l: "DEFPOINTS", vp_border: true, pts: [[0,0],[100,0],[100,80],[0,80]], c: true };
const defLayer = { name: "DEFPOINTS", aci: 7, lineweight_mm: 0.25, plot: false };
const vpNormal = sandbox.resolvePrimitivePlotAppearance(vpPrim, defLayer, 3.0, { plotOn: false });
assert.equal(vpNormal.visible, true);
assert.equal(vpNormal.dashOverride, 2);
const vpLwt = sandbox.resolvePrimitivePlotAppearance(vpPrim, defLayer, 3.0, { plotOn: true });
assert.equal(vpLwt.visible, false);

// 3. Explicit 0.00 mm Hairline (layer lineweight_mm=0 or entity lw=0) renders as 0.75px, never 0.50mm*scale!
const hairLayer = { name: "OUTLINE", aci: 7, lineweight_mm: 0.50, plot: true };
const hairPrim = { k: "seg", h: "HL1", l: "OUTLINE", lw: 0, d: [0, 0, 50, 0] };
const hairApp = sandbox.resolvePrimitivePlotAppearance(hairPrim, hairLayer, 8.0, { plotOn: true });
assert.equal(hairApp.lwMm, 0);
assert.equal(hairApp.lw, 0.75);

console.log(JSON.stringify({ ok: true, centerColor: appColor.stroke, monoColor: appMono.stroke, hairLw: hairApp.lw }));
""",
        extra_args=[str(assembled_js)],
    )
    assert out["ok"] is True


# ==============================================================================
# 2. [Round 4 P1-#3 & P2-#3] Rotated / Right-Aligned / Multiline Text, Escapes,
#    Meter Text Height, Twisted Viewports & Studio 2D Text OBB Picking
# ==============================================================================


def test_wave5a_p1_3_and_p2_3_mtext_escapes_meter_height_and_twisted_viewport(tmp_path: Path) -> None:
    # 1. Control-code escape priority (`%%%` -> `%` BEFORE `%%c/%%p/%%d`, plus `%%130..132` rebar symbols)
    assert decode_autocad_control_codes("坡度 2.5%%%") == "坡度 2.5%"
    assert decode_autocad_control_codes("%%%c50 保持字面百分号") == "%c50 保持字面百分号"
    assert decode_autocad_control_codes("%%c48%%p0.02 %%d45") == "⌀48±0.02 °45"
    assert decode_autocad_control_codes("梁底筋 8%%13225 箍筋 %%1308@100/200 (%%13112)") == "梁底筋 8Φ25 箍筋 φ8@100/200 (Φ12)"
    assert _clean_mtext("技术要求:\\P1. 合格率100%%%\\P2. 配筋 6%%13222 (%%%c不误转)") == (
        "技术要求:\n1. 合格率100%\n2. 配筋 6Φ22 (%c不误转)"
    )

    # 2. Meter-unit ($INSUNITS = 6) drawing: 0.25m ~ 0.35m text heights + MTEXT text_direction & attachment_point
    meter_dxf = tmp_path / "road_meters.dxf"
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = 6  # Meters
    doc.layers.add("ROAD_TEXT", dxfattribs={"color": 2, "lineweight": 18})
    msp = doc.modelspace()

    t_meter = msp.add_text("K0+120.00 (坡度1.5%%%)", dxfattribs={"layer": "ROAD_TEXT", "height": 0.28})
    t_meter.set_placement((120.0, 15.0), align=TextEntityAlignment.MIDDLE_RIGHT)

    mt_dir = msp.add_mtext(
        "桩号 K0+200\\P配筋 8%%13222",
        dxfattribs={
            "layer": "ROAD_TEXT",
            "char_height": 0.32,
            "attachment_point": 6,  # MIDDLE_RIGHT -> "mr"
            "insert": (200.0, 25.0, 0.0),
            "text_direction": (0.0, 1.0, 0.0),  # 90 deg CCW via direction vector!
        },
    )
    assert mt_dir is not None
    doc.saveas(meter_dxf)

    sc_meter = extract_dxf_vector_scene(meter_dxf)
    txt_prims = [p for p in sc_meter["primitives"] if p["k"] == "text"]
    assert len(txt_prims) == 2

    p_road = next(p for p in txt_prims if "K0+120" in p["t"])
    assert p_road["t"] == "K0+120.00 (坡度1.5%)"
    assert p_road["s"] == pytest.approx(0.28, abs=1e-4)  # NOT inflated to 1.2 or 0.5!
    assert p_road["a"] == "mr"

    p_mt = next(p for p in txt_prims if "K0+200" in p["t"])
    assert p_mt["t"] == "桩号 K0+200\n配筋 8Φ22"
    assert p_mt["s"] == pytest.approx(0.32, abs=1e-4)
    assert p_mt["r"] == pytest.approx(90.0, abs=1e-3)
    assert p_mt["a"] == "mr"

    # 3. Twisted PaperSpace VIEWPORT (`view_twist_angle = 45.0`):
    #    Consider a 200x40 PaperSpace viewport centered at model (0, 0) with scale=1 and twist=45 deg.
    #    Without twist, model_crop_box would be [-100, -20, 100, 20], which would FALSELY drop an entity
    #    at (65, -65) even though rotating (65, -65) by +45 deg gives paper offset (91.92, 0) well inside [-100..100, -20..20]!
    twist_dxf = tmp_path / "twisted_road_sheet.dxf"
    tdoc = ezdxf.new("R2018", setup=True)
    tdoc.header["$INSUNITS"] = 4
    tdoc.layers.add("PIPE", dxfattribs={"color": 1, "lineweight": 35})
    tmsp = tdoc.modelspace()
    # Circle at (65, -65) sits along the -45 deg model road axis -> maps to (200 + 91.92, 150 + 0) in PaperSpace!
    c_diag = tmsp.add_circle((65.0, -65.0), 4.0, dxfattribs={"layer": "PIPE"})
    # Circle far outside at (0, 95) -> maps to paper offset (+67.18, +67.18), outside paper half-height 20 -> clipped!
    c_out = tmsp.add_circle((0.0, 95.0), 3.0, dxfattribs={"layer": "PIPE"})

    tps = tdoc.layouts.new("斜向分幅图")
    tps.page_setup(size=(420, 297), margins=(10, 10, 10, 10), units="mm")
    vp_tw = tps.add_viewport(
        center=(200.0, 150.0),
        size=(200.0, 40.0),
        view_center_point=(0.0, 0.0),
        view_height=40.0,  # scale = 1.0
        dxfattribs={"layer": "DEFPOINTS"},
    )
    vp_tw.dxf.status = 1
    vp_tw.dxf.view_twist_angle = 45.0
    tdoc.saveas(twist_dxf)

    reloaded = ezdxf.readfile(twist_dxf)
    vps = extract_paperspace_viewports(reloaded, reloaded.layouts.get("斜向分幅图"))
    assert len(vps) == 1
    vp_info = vps[0]
    assert vp_info["view_twist_deg"] == pytest.approx(45.0, abs=1e-4)
    assert len(vp_info["model_crop_polygon"]) == 4
    # Rotated crop envelope must cover y = -65 (unrotated would have stopped at y = -20!)
    assert vp_info["model_crop_box"][1] < -80.0
    assert vp_info["model_crop_box"][3] > 80.0

    sc_twisted = extract_dxf_vector_scene(twist_dxf, layout_name="斜向分幅图")
    projected_circles = [p for p in sc_twisted["primitives"] if p["k"] == "circle" and p["l"] == "PIPE"]
    projected_handles = {p["h"] for p in projected_circles}
    assert str(c_diag.dxf.handle).upper() in projected_handles
    assert str(c_out.dxf.handle).upper() not in projected_handles
    diag_prim = next(p for p in projected_circles if p["h"] == str(c_diag.dxf.handle).upper())
    assert diag_prim["d"][0] == pytest.approx(200.0 + 65.0 * math.sqrt(2.0), abs=0.05)
    assert diag_prim["d"][1] == pytest.approx(150.0, abs=0.05)

    # Direct projection helper check with 45 deg twist
    proj_direct = project_modelspace_primitives_through_viewport(
        [{"k": "seg", "h": "S1", "l": "PIPE", "lw": 0.0, "aci": 1, "d": [-50.0, 50.0, 50.0, -50.0]}],
        vp_info,
    )
    assert len(proj_direct) == 1
    assert proj_direct[0]["lw"] == 0.0
    assert proj_direct[0]["aci"] == 1


def test_wave5a_p1_3_studio_js_rotated_multiline_right_aligned_text_obb_picking(tmp_path: Path) -> None:
    full_html = render_studio_html()
    m_script = re.search(r"<script>(.*)</script>", full_html, flags=re.DOTALL)
    assert m_script is not None
    assembled_js = tmp_path / "studio_bundle_text_obb.js"
    assembled_js.write_text(m_script.group(1), encoding="utf-8")

    out = _run_node_json(
        tmp_path,
        "verify_text_obb.cjs",
        r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const textDrawCalls = [];
const elements = new Map();
function makeEl(id, tag = "DIV") {
  let curRot = 0, curAlign = "left", curBase = "alphabetic";
  return {
    id, tagName: tag, value: "", textContent: "", innerHTML: "", disabled: false, checked: true,
    width: 960, height: 640, clientWidth: 960, clientHeight: 640,
    style: { display: "block" }, dataset: {},
    parentElement: { style: { display: "block" }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }) },
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, getAttribute: () => null, addEventListener() {},
    querySelector: () => null, querySelectorAll: () => [], replaceChildren() {}, appendChild() {}, append() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }),
    getContext: () => ({
      save() { curRot = 0; curAlign = "left"; curBase = "alphabetic"; },
      restore() {}, scale() {}, fillRect() {}, strokeRect() {},
      beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {}, stroke() {},
      setLineDash() {}, translate() {},
      rotate(r) { curRot = r; },
      set textAlign(v) { curAlign = v; },
      get textAlign() { return curAlign; },
      set textBaseline(v) { curBase = v; },
      get textBaseline() { return curBase; },
      fillText(t, x, y) { textDrawCalls.push({ text: String(t), x, y, rot: curRot, align: curAlign, base: curBase }); },
      measureText: t => ({ width: String(t).length * 8 }),
      createLinearGradient: () => ({ addColorStop() {} })
    })
  };
}
const sandbox = {
  console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, JSON, Promise, RegExp, Error, Date,
  URLSearchParams, parseFloat, parseInt, isFinite, NaN, Infinity,
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  fetch: async () => ({ ok: true, status: 200, text: async () => "{}", json: async () => ({}) }),
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {} },
  window: { devicePixelRatio: 1, location: { search: "" }, addEventListener() {} },
  document: {
    getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
    createElement(t) { return makeEl("dyn", t); },
    querySelectorAll: () => [],
    addEventListener() {}
  }
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + `
;globalThis.__textApi = {
  setup(sc) { cadScene = sc; camScale = 3.0; camPanX = 50; camPanY = 500; draw2DScene(); },
  pick: (wx, wy, tol) => hitTestPoint2D(wx, wy, tol),
  marquee: (x0, y0, x1, y1, m) => hitTestMarquee2D(x0, y0, x1, y1, m),
  bounds: p => primitiveBounds2D(p),
};`, sandbox);

const api = sandbox.__textApi;
const tVert = { k: "text", h: "T_VERT90", l: "DIM", x: 100, y: 50, s: 5, r: 90, a: "", t: "VERT-DIM-80" };
const tRight = { k: "text", h: "T_MR", l: "DIM", x: 220, y: 80, s: 5, r: 0, a: "mr", t: "右对齐标签" };
const tMulti = { k: "text", h: "T_MULTI", l: "NOTE", x: 30, y: 140, s: 4, r: 0, a: "tl", t: "技术要求:\n1. 未注圆角R3\n2. 去毛刺" };

api.setup({
  dxf_path: "/ws/t.dxf",
  sha256: "1".repeat(64),
  bounds_mm: [0, 0, 300, 200],
  layers: [
    { name: "DIM", aci: 3, hex_light: "#15803d", hex_dark: "#4ade80", plot: true },
    { name: "NOTE", aci: 7, hex_light: "#0f172a", hex_dark: "#f8fafc", plot: true },
  ],
  primitives: [tVert, tRight, tMulti],
  primitive_count: 3,
});

// Canvas rendering checks: 90deg rotated (-PI/2), right-aligned ("right"), and 3 separate lines for MTEXT
assert.equal(textDrawCalls.some(c => c.text === "VERT-DIM-80" && Math.abs(c.rot + Math.PI / 2) < 1e-4), true);
assert.equal(textDrawCalls.some(c => c.text === "右对齐标签" && c.align === "right" && c.base === "middle"), true);
assert.equal(textDrawCalls.filter(c => c.text.startsWith("1. 未注圆角") || c.text.startsWith("2. 去毛刺")).length, 2);

// 1. 90-deg vertical text at (100, 50): extends UPWARD in Y [50, ~84], X in [95, 100]
const bVert = api.bounds(tVert);
assert.equal(bVert[0] >= 94.5 && bVert[2] <= 100.5, true);
assert.equal(bVert[3] > 75, true);
assert.equal(api.pick(97.5, 65.0, 2.0), "T_VERT90"); // Hits vertical stem!
assert.equal(api.pick(115.0, 52.5, 2.0), null);      // Old unrotated horizontal phantom box MISSES!

// 2. Right-aligned 'mr' text at (220, 80): extends LEFT of x=220, NOT right!
const bRight = api.bounds(tRight);
assert.equal(bRight[2] <= 220.01 && bRight[0] < 200, true);
assert.equal(api.pick(210.0, 80.0, 2.0), "T_MR");
assert.equal(api.pick(230.0, 80.0, 2.0), null);

// 3. 3-line 'tl' MTEXT at (30, 140): extends DOWNWARD from y=140 to y ~ 126
const bMulti = api.bounds(tMulti);
assert.equal(bMulti[3] <= 140.01 && bMulti[1] < 128, true);
assert.equal(api.pick(42.0, 129.0, 2.0), "T_MULTI"); // Hits 3rd line!
assert.deepEqual(JSON.parse(JSON.stringify(api.marquee(28, 124, 85, 142, "window"))), ["T_MULTI"]);
assert.deepEqual(JSON.parse(JSON.stringify(api.marquee(25, 127, 45, 131, "crossing"))), ["T_MULTI"]);

console.log(JSON.stringify({ ok: true, bVert, bRight, bMulti }));
""",
        extra_args=[str(assembled_js)],
    )
    assert out["ok"] is True


# ==============================================================================
# 3. [Round 4 P1-#4 & P2-#1 & P2-#2] Redline Isolation, PaperSpace Coordinate Guard,
#    Honest Closeout, Frozen Dry-Run Snapshot & LAYISO Banner
# ==============================================================================


def test_wave5a_p1_4_p2_1_p2_2_redline_isolation_paperspace_guard_honest_closeout_dryrun_and_layiso(
    tmp_path: Path,
) -> None:
    node_bin = _require_node()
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
        assert chk.returncode == 0, f"Syntax error in {jf.name}:\n{chk.stderr}"

    full_html = render_studio_html()
    m_script = re.search(r"<script>(.*)</script>", full_html, flags=re.DOTALL)
    assert m_script is not None
    assembled_js = tmp_path / "studio_bundle_wave5a_state.js"
    assembled_js.write_text(m_script.group(1), encoding="utf-8")

    out = _run_node_json(
        tmp_path,
        "verify_wave5a_state.cjs",
        r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const drawLog = { rects: [], strokes: [], badges: [] };
const elements = new Map();
let cardEls = [];

function makeEl(id, tag = "DIV") {
  const listeners = {};
  const clsSet = new Set();
  const obj = {
    id, tagName: String(tag).toUpperCase(), value: "", textContent: "", _html: "", title: "",
    disabled: false, checked: true, width: 960, height: 640, clientWidth: 960, clientHeight: 640,
    style: { display: id.includes("Bar") || id.includes("Banner") || id.includes("Box") ? "none" : "block" },
    dataset: {}, children: [],
    parentElement: { style: { display: "block" }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }) },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v);
      this.innerHTMLSetCount = (this.innerHTMLSetCount || 0) + 1;
      if (id === "redlineCloseoutBox") {
        // Materialize .rl-card children on full render so in-place .active toggling can be verified!
        const matches = [...this._html.matchAll(/data-rl-idx="(\d+)"/g)];
        const idxs = [...new Set(matches.map(m => Number(m[1])))];
        cardEls = idxs.map(i => {
          const c = makeEl("rlCard_" + i, "DIV");
          c.dataset.rlIdx = String(i);
          if (this._html.includes(`rl-card active" data-action="focus-redline-item" data-rl-idx="${i}"`)) {
            c.classList.add("active");
          }
          return c;
        });
      }
    },
    classList: {
      add(c) { clsSet.add(c); },
      remove(c) { clsSet.delete(c); },
      toggle(c, f) {
        if (f === undefined) { clsSet.has(c) ? clsSet.delete(c) : clsSet.add(c); }
        else if (f) clsSet.add(c);
        else clsSet.delete(c);
      },
      contains(c) { return clsSet.has(c); }
    },
    setAttribute() {}, getAttribute: () => null,
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, payload = {}) {
      const e = { target: obj, currentTarget: obj, preventDefault() {}, stopPropagation() {}, ...payload };
      for (const fn of (listeners[ev] || [])) fn(e);
    },
    click() {
      if (typeof obj.onclick === "function") obj.onclick({ target: obj, currentTarget: obj, preventDefault() {}, stopPropagation() {} });
      obj.dispatch("click");
    },
    querySelector: () => null,
    querySelectorAll(sel) {
      if (id === "redlineCloseoutBox" && sel === ".rl-card") return cardEls;
      return [];
    },
    replaceChildren() { this.children = []; this._html = ""; },
    appendChild(ch) {
      this.children.push(ch);
      if (ch && ch.id) elements.set(ch.id, ch);
      return ch;
    },
    append(...chs) { this.children.push(...chs); },
    focus() {}, select() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 960, height: 640 }),
    getContext: () => ({
      _dash: [], strokeStyle: "", fillStyle: "", lineWidth: 1, globalAlpha: 1,
      save() {}, restore() {}, scale() {},
      fillRect(x, y, w, h) { drawLog.rects.push({ kind: "fill", fillStyle: this.fillStyle, x, y, w, h }); },
      strokeRect(x, y, w, h) { drawLog.rects.push({ kind: "stroke", strokeStyle: this.strokeStyle, dash: [...this._dash], x, y, w, h }); },
      beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {},
      stroke() { drawLog.strokes.push({ strokeStyle: this.strokeStyle, dash: [...this._dash] }); },
      setLineDash(d) { this._dash = Array.isArray(d) ? [...d] : []; },
      translate() {}, rotate() {},
      fillText(t) { drawLog.badges.push(String(t)); },
      measureText: t => ({ width: String(t).length * 8 }),
      createLinearGradient: () => ({ addColorStop() {} })
    }),
  };
  return obj;
}

let fetchRouter = async () => ({ ok: true, status: 200, text: async () => "{}", json: async () => ({}) });
const winListeners = {};
const docListeners = {};

const sandbox = {
  console, Math, Number, String, Boolean, Array, Object, Set, Map, WeakMap, JSON, Promise, RegExp, Error, Date,
  URLSearchParams, parseFloat, parseInt, isFinite, NaN, Infinity,
  setTimeout: () => 1, clearTimeout: () => {}, setInterval: () => 1, clearInterval: () => {},
  fetch: (url, opts) => fetchRouter(url, opts),
  URL: { createObjectURL: () => "blob:mock", revokeObjectURL: () => {} },
  localStorage: { getItem: () => null, setItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {} },
  window: {
    devicePixelRatio: 1,
    location: { search: "" },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
  },
  document: {
    body: makeEl("body", "BODY"),
    getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
    createElement(t) { return makeEl("dyn_" + t, t); },
    querySelectorAll: () => [],
    addEventListener(ev, fn) { (docListeners[ev] = docListeners[ev] || []).push(fn); }
  }
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + `
;globalThis.__w5 = {
  loadDrawingA(sc) {
    cadScene = sc;
    revState = { dxfPath: sc.dxf_path, sha256: sc.sha256, units: "mm", entities: [{ handle: "L1", type: "LINE", layer: "OUTLINE" }] };
    initVersionStack2D(sc.dxf_path, sc, sc.sha256, "v0 原图");
  },
  seedRedlines(items) {
    redlineCloseoutItems2D = items;
    activeRedlineCardId2D = items[0]?.id || null;
    activeRedlineBox2D = items[0]?.padded_box || null;
    renderRedlineCloseoutCardsStudio({ total: items.length });
  },
  getRedlineState: () => ({
    count: redlineCloseoutItems2D.length,
    activeId: activeRedlineCardId2D,
    activeBox: activeRedlineBox2D,
    items: JSON.parse(JSON.stringify(redlineCloseoutItems2D)),
    activeLayout: activeLayoutName2D
  }),
  focusRedline: idx => focusRedlineCloseoutItemStudio(idx),
  rerunRedline: idx => rerunSingleRedlineItemStudio(idx),
  switchLayout: name => switchLayout2D(name),
  addPin(p) { savedRegionPins2D.push(p); },
  setDiff(d) { currentVectorDiff2D = d; vectorDiffActive2D = true; },
  draw: () => draw2DScene(),
  displayTask: d => displayTaskResult(d),
  execRev: (dr, snap) => executeRevision(dr, snap),
  confirmDry: () => confirmDryRunPreview2D(),
  getDrySnap: () => dryRunPayloadSnapshot2D,
  getActiveDry: () => activeDryRunPreview2D,
  selectForIso(hs) { highlightedHandleSet = new Set(hs); },
  iso: () => isolateSelectedLayers2D(),
  getHidden: () => JSON.parse(JSON.stringify(Array.from(hiddenLayers).sort())),
};`, sandbox);

const w5 = sandbox.__w5;
const el = id => sandbox.document.getElementById(id);

(async () => {
  const sceneModel = {
    dxf_path: "/ws/proj_a.dxf",
    sha256: "a".repeat(64),
    bounds_mm: [0, 0, 200, 150],
    active_layout: "Model",
    available_layouts: ["Model", "布局1"],
    layouts: [{ name: "Model", viewport_count: 0 }, { name: "布局1", viewport_count: 1 }],
    layers: [
      { name: "OUTLINE", aci: 7, hex_light: "#111827", hex_dark: "#f8fafc", plot: true },
      { name: "CENTER", aci: 1, hex_light: "#dc2626", hex_dark: "#f87171", plot: true },
      { name: "DIM", aci: 3, hex_light: "#16a34a", hex_dark: "#4ade80", plot: true },
    ],
    primitives: [
      { k: "seg", h: "L1", l: "OUTLINE", d: [20, 20, 120, 20] },
      { k: "seg", h: "C1", l: "CENTER", d: [0, 50, 140, 50] },
      { k: "seg", h: "D1", l: "DIM", d: [20, 10, 120, 10] },
    ],
    primitive_count: 3,
  };
  const scenePaper = {
    ...sceneModel,
    active_layout: "布局1",
    bounds_mm: [0, 0, 420, 297],
  };

  w5.loadDrawingA(sceneModel);
  w5.seedRedlines([
    { id: "RL-01", page: 1, status: "pending_manual_review", executed: false, text: "此处孔径请核实", padded_box: [30, 30, 70, 70], handles: ["L1"], action_summary: "" },
    { id: "RL-02", page: 1, status: "pending_manual_review", executed: false, text: "中心线伸出量调整", padded_box: [80, 40, 110, 60], handles: ["C1"], action_summary: "" },
  ]);
  assert.equal(w5.getRedlineState().count, 2);
  assert.equal(el("redlineCloseoutBox").style.display, "block");

  // --- 3.3 Preserve typed text in #rlSuppInput_0 across focusRedlineCloseoutItemStudio (NO innerHTML wipe!) ---
  const supp0 = el("rlSuppInput_0");
  supp0.value = "未提交草稿：孔径改为Ø22";
  supp0.dispatch("input");
  const htmlSetsBeforeFocus = el("redlineCloseoutBox").innerHTMLSetCount;
  await w5.focusRedline(1);
  assert.equal(el("redlineCloseoutBox").innerHTMLSetCount, htmlSetsBeforeFocus); // Zero innerHTML rebuild!
  assert.equal(el("rlSuppInput_0").value, "未提交草稿：孔径改为Ø22");
  assert.equal(cardEls[0].classList.contains("active"), false);
  assert.equal(cardEls[1].classList.contains("active"), true);

  // --- 3.3 Honest closeout status: "noop" / "inspection" / "blocked" MUST NOT set status = "passed"! ---
  fetchRouter = async (url) => {
    if (url === "/api/v1/tasks/revise-nl") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({ status: "noop", mode: "noop", scene: sceneModel, summary_zh: "缺少明确目标尺寸" })
      };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await w5.rerunRedline(0);
  assert.equal(w5.getRedlineState().items[0].status, "pending_manual_review");
  assert.equal(w5.getRedlineState().items[0].executed, false);
  assert.equal(el("rlSuppInput_0").value, "未提交草稿：孔径改为Ø22"); // Draft text STILL preserved after full card re-render!

  fetchRouter = async (url) => {
    if (url === "/api/v1/tasks/revise-nl") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({ status: "passed", mode: "inspection", scene: sceneModel, summary_zh: "仅返回审图问答结果" })
      };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await w5.rerunRedline(0);
  assert.equal(w5.getRedlineState().items[0].status, "pending_manual_review");
  assert.equal(w5.getRedlineState().items[0].executed, false);

  // Now return a real revision -> item[0].status honestly becomes "passed"!
  const sceneRev1 = { ...sceneModel, dxf_path: "/ws/proj_a_v1.dxf", sha256: "b".repeat(64) };
  fetchRouter = async (url) => {
    if (url === "/api/v1/tasks/revise-nl") {
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({
          status: "passed",
          mode: "revision",
          task_id: "t_rev1",
          output_path: "/ws/proj_a_v1.dxf",
          modified_handles: ["L1"],
          summary_zh: "已修改为 Ø22",
          artifacts: [{ name: "drawing.dxf", path: "/ws/proj_a_v1.dxf", sha256: sceneRev1.sha256 }],
          scene: sceneRev1
        })
      };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await w5.rerunRedline(0);
  assert.equal(w5.getRedlineState().items[0].status, "passed");
  assert.equal(w5.getRedlineState().items[0].executed, true);

  // --- 3.2 PaperSpace layout isolation: ModelSpace pins / redline boxes / diff NOT drawn on PaperSpace ---
  w5.addPin({ idx: 1, wx0: 25, wy0: 25, wx1: 65, wy1: 65, text: "模型批注", handles: ["L1"] });
  w5.setDiff({ added_handles: ["L1"], modified_handles: [], ghost_before_primitives: [{ k: "seg", l: "OUTLINE", d: [0, 0, 50, 0] }] });
  const layoutCalls = [];
  fetchRouter = async (url, opts) => {
    const body = opts?.body ? JSON.parse(opts.body) : {};
    if (url === "/api/v1/cad-scene") {
      layoutCalls.push(body.layout_name);
      const sc = body.layout_name === "Model" ? sceneRev1 : { ...scenePaper, dxf_path: sceneRev1.dxf_path, sha256: sceneRev1.sha256 };
      return { ok: true, status: 200, text: async () => JSON.stringify(sc) };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };
  await w5.switchLayout("布局1");
  assert.equal(w5.getRedlineState().activeLayout, "布局1");
  drawLog.rects.length = 0;
  drawLog.strokes.length = 0;
  drawLog.badges.length = 0;
  w5.draw();
  // Neither redline box (#f43f5e), nor saved pin (#1668dc / badge "1"), nor ghost diff (#ef4444) is drawn in PaperSpace!
  assert.equal(drawLog.rects.some(r => r.strokeStyle === "#f43f5e"), false);
  assert.equal(drawLog.badges.includes("1"), false);
  assert.equal(drawLog.strokes.some(s => s.strokeStyle === "#ef4444"), false);

  // Focusing a ModelSpace redline card while in PaperSpace auto-switches back to "Model"!
  await w5.focusRedline(0);
  assert.equal(w5.getRedlineState().activeLayout, "Model");
  assert.equal(layoutCalls[layoutCalls.length - 1], "Model");

  // --- 3.4 Frozen Dry-Run payload snapshot & automatic invalidation on input/selection mutation ---
  el("revOpKind").value = "set_length";
  el("ro_target").value = "L1";
  el("ro_len").value = "88";
  el("ro_fixed").value = "start";

  const reviseBodies = [];
  fetchRouter = async (url, opts) => {
    const body = opts?.body ? JSON.parse(opts.body) : {};
    if (url === "/api/v1/tasks/revise") {
      reviseBodies.push(body);
      if (body.dry_run) {
        return {
          ok: true, status: 200,
          text: async () => JSON.stringify({
            status: "dry_run_ok",
            preview_vector_diff: { ghost_before_primitives: [], preview_after_primitives: [], summary: { modified: 1 } }
          })
        };
      }
      const scAfter = { ...sceneRev1, dxf_path: "/ws/proj_a_v2.dxf", sha256: "c".repeat(64) };
      return {
        ok: true, status: 200,
        text: async () => JSON.stringify({
          task_id: "t_rev2",
          artifacts: [{ name: "drawing.dxf", path: "/ws/proj_a_v2.dxf", sha256: scAfter.sha256 }],
          scene: scAfter,
          inventory: { sha256: scAfter.sha256, units: "mm", entities: [] }
        })
      };
    }
    return { ok: true, status: 200, text: async () => "{}" };
  };

  await w5.execRev(true);
  const snap1 = w5.getDrySnap();
  assert.notEqual(snap1, null);
  assert.equal(Object.isFrozen(snap1), true);
  assert.equal(snap1.body.plan.operations[0].length, 88);
  assert.equal(snap1.body.dry_run, false);

  // Confirm via Enter -> submits frozen length=88 snapshot!
  await w5.confirmDry();
  assert.equal(reviseBodies.length, 2);
  assert.equal(reviseBodies[1].dry_run, false);
  assert.equal(reviseBodies[1].plan.operations[0].length, 88);

  // Open another Dry-Run, then mutate #revOpKind -> stale Dry-Run preview is immediately invalidated!
  await w5.execRev(true);
  assert.notEqual(w5.getActiveDry(), null);
  for (const fn of (docListeners.change || [])) {
    fn({ target: { id: "revOpKind", closest: () => null } });
  }
  assert.equal(w5.getActiveDry(), null);
  assert.equal(w5.getDrySnap(), null);

  // --- 3.5 LAYISO status banner ("已隔离图层 N 个 · 点击恢复全部图层 (LAYUNISO)") ---
  w5.selectForIso(["C1"]); // Layer CENTER
  assert.equal(w5.iso(), true);
  assert.deepEqual(w5.getHidden(), ["DIM", "OUTLINE"]);
  const isoBanner = el("layerIsoBanner2D");
  assert.equal(isoBanner.style.display, "inline-flex");
  assert.equal(isoBanner.textContent.includes("已隔离图层 1 个"), true);
  assert.equal(isoBanner.textContent.includes("点击恢复全部图层 (LAYUNISO)"), true);
  assert.equal(el("layerPanel").innerHTML.includes("点击恢复全部图层 (LAYUNISO)"), true);

  // Clicking the banner restores all layers and hides the banner!
  isoBanner.click();
  assert.deepEqual(w5.getHidden(), []);
  assert.equal(isoBanner.style.display, "none");

  // --- 3.1 Switching to a new drawing clears redline closeout items & activeRedlineBox2D ---
  assert.equal(w5.getRedlineState().count, 2); // Still had Project A's 2 redline items before switching
  const sceneProjectB = { ...sceneModel, dxf_path: "/ws/proj_b.dxf", sha256: "d".repeat(64) };
  fetchRouter = async (url) => {
    if (url.endsWith("/cad-scene")) {
      return { ok: true, status: 200, text: async () => JSON.stringify(sceneProjectB), json: async () => sceneProjectB };
    }
    return { ok: true, status: 200, text: async () => "{}", json: async () => ({}) };
  };
  await w5.displayTask({
    status: "passed",
    task_id: "task_proj_b",
    artifacts: [{ name: "drawing.dxf", path: "/ws/proj_b.dxf", sha256: sceneProjectB.sha256 }]
  });
  const afterSwitch = w5.getRedlineState();
  assert.equal(afterSwitch.count, 0);
  assert.equal(afterSwitch.activeId, null);
  assert.equal(afterSwitch.activeBox, null);
  assert.equal(el("redlineCloseoutBox").style.display, "none");

  console.log(JSON.stringify({ ok: true }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""",
        extra_args=[str(assembled_js)],
    )
    assert out["ok"] is True


# ==============================================================================
# 4. [Round 4 P1-#5] Embedded `mcp_app_ui.py` Pin Safety, ARC Clipping & Crossing
# ==============================================================================


def test_wave5a_p1_5_mcp_app_pin_edit_safety_arc_bounds_and_crossing_marquee(tmp_path: Path) -> None:
    html = get_mcp_app_viewer_html()
    # Iron Rule: preserve existing button label contract verbatim!
    assert "🟦 点选/框选提问/改图" in html
    assert "框选提问/改图" in html
    assert "savedPins.pop()" not in html

    m_script = re.search(r"<script>([\s\S]*?)</script>", html)
    assert m_script is not None
    app_js = tmp_path / "mcp_app_inline.js"
    app_js.write_text(m_script.group(1), encoding="utf-8")

    node_bin = _require_node()
    chk = subprocess.run([node_bin, "--check", str(app_js)], capture_output=True, text=True, check=False)
    assert chk.returncode == 0, f"mcp_app_ui.py script syntax error:\n{chk.stderr}"

    out = _run_node_json(
        tmp_path,
        "verify_mcp_app.cjs",
        r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const marqueeDraws = [];
const elements = new Map();
const winListeners = {};

function makeEl(id, tag = "DIV") {
  const listeners = {};
  const clsSet = new Set();
  const obj = {
    id, tagName: tag, value: "", textContent: "", placeholder: "问题一（输入...）", className: "",
    width: 800, height: 600,
    style: { display: id === "vp3d" || id === "promptPill" ? "none" : "block" },
    parentElement: { style: { display: id === "cv3d" ? "none" : "block" }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }) },
    classList: { add(c) { clsSet.add(c); }, remove(c) { clsSet.delete(c); }, toggle(c, f) { f ? clsSet.add(c) : clsSet.delete(c); } },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, payload = {}) {
      const e = { target: obj, currentTarget: obj, preventDefault() {}, stopPropagation() {}, ...payload };
      for (const fn of (listeners[ev] || [])) fn(e);
    },
    click() { if (typeof obj.onclick === "function") obj.onclick({ target: obj, currentTarget: obj }); },
    focus() {}, select() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }),
    getContext: () => ({
      _dash: [], strokeStyle: "", fillStyle: "", lineWidth: 1,
      save() {}, restore() {}, scale() {},
      fillRect() {},
      strokeRect(x, y, w, h) { marqueeDraws.push({ stroke: this.strokeStyle, dash: [...this._dash], w, h }); },
      beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, arc() {}, fill() {}, stroke() {},
      setLineDash(d) { this._dash = Array.isArray(d) ? [...d] : []; },
      translate() {}, rotate() {}, fillText() {},
    })
  };
  return obj;
}

let rpcHandler = async (method) => {
  if (method === "ui/initialize") return { hostContext: { theme: "light" } };
  return {};
};

const sandbox = {
  console, Math, Number, String, Boolean, Array, Object, Set, Map, JSON, Promise, RegExp, Error,
  parseInt, parseFloat, isFinite, NaN, Infinity,
  setTimeout: () => 1, clearTimeout: () => {},
  requestAnimationFrame: cb => cb(),
  window: {
    devicePixelRatio: 1,
    parent: {
      postMessage(msg) {
        if (msg && msg.id !== undefined && msg.method) {
          Promise.resolve(rpcHandler(msg.method, msg.params)).then(result => {
            for (const fn of (winListeners.message || [])) {
              fn({ data: { jsonrpc: "2.0", id: msg.id, result } });
            }
          });
        }
      }
    },
    addEventListener(ev, fn) { (winListeners[ev] = winListeners[ev] || []).push(fn); }
  },
  document: {
    body: makeEl("body", "BODY"),
    getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); }
  }
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + `
;globalThis.__mcp = {
  setup(sc) {
    cadScene = sc;
    currentDxfPath = "/ws/mcp.dxf";
    mcpInitialized = true;
    camScale = 2.0;
    camPanX = 50.0;
    camPanY = 450.0;
    draw2D();
  },
  seedPins(pins) { savedPins = pins; draw2D(); },
  getPins: () => JSON.parse(JSON.stringify(savedPins)),
  bounds: p => JSON.parse(JSON.stringify(primitiveBounds(p))),
  clickHit: (wx, wy) => JSON.parse(JSON.stringify(hitTestSingleClick(wx, wy))),
  regionHit: (x0, y0, x1, y1, m) => JSON.parse(JSON.stringify(hitTestRegion(x0, y0, x1, y1, m))),
  worldToScreen: (wx, wy) => JSON.parse(JSON.stringify(worldToScreen(wx, wy))),
  getActiveSel: () => activeSelection ? JSON.parse(JSON.stringify(activeSelection)) : null,
};`, sandbox);

const mcp = sandbox.__mcp;
const el = id => sandbox.document.getElementById(id);

(async () => {
  await new Promise(r => setImmediate(r));
  const scene = {
    bounds_mm: [0, 0, 260, 180],
    layers: [{ name: "OUTLINE", hex_dark: "#f8fafc", linetype: "CONTINUOUS" }],
    primitives: [
      // Quarter-arc [0 deg .. 90 deg] centered at (100, 100), R=30 -> lives ONLY in [100..130, 100..130]!
      { k: "arc", h: "ARC_Q1", l: "OUTLINE", d: [100, 100, 30, 0, 90] },
      // Long horizontal line from x=20 to x=180 at y=40
      { k: "seg", h: "SEG_LONG", l: "OUTLINE", d: [20, 40, 180, 40] },
      // Small circle fully inside [55..85, 30..60]
      { k: "circle", h: "CIR_SMALL", l: "OUTLINE", d: [70, 45, 6] },
    ],
    primitive_count: 3,
  };
  mcp.setup(scene);

  // --- 4.1 Pin Edit Cancel & Pin Edit Revision MUST NEVER pop the last unrelated pin! ---
  mcp.seedPins([
    { idx: 1, wx0: 60, wy0: 35, wx1: 80, wy1: 55, text: "第一处孔位", handles: ["CIR_SMALL"] },
    { idx: 2, wx0: 95, wy0: 95, wx1: 135, wy1: 135, text: "第二处圆角", handles: ["ARC_Q1"] },
    { idx: 3, wx0: 15, wy0: 30, wx1: 185, wy1: 50, text: "第三处底边（绝不能被误删！）", handles: ["SEG_LONG"] },
  ]);

  // Click Pin #1 on canvas -> opens pill in edit mode (editingPinIdx = 0), then click Cancel!
  const [p1Sx1, p1Sy0] = mcp.worldToScreen(80, 55);
  const cv = el("cv2d");
  cv.dispatch("mousedown", { button: 0, clientX: p1Sx1, clientY: p1Sy0 });
  assert.equal(el("promptPill").style.display, "flex");
  assert.equal(el("pillInput").value, "第一处孔位");
  el("pillCancel").click();
  const pinsAfterCancel = mcp.getPins();
  assert.equal(pinsAfterCancel.length, 3);
  assert.equal(pinsAfterCancel[2].text, "第三处底边（绝不能被误删！）");

  // Reopen Pin #1 and submit a revision (sc.mode === "revision") -> Pin #3 STILL preserved!
  const uiMessages = [];
  rpcHandler = async (method, params) => {
    if (method === "tools/call" && params?.name === "cad_revise_by_nl") {
      return {
        structuredContent: {
          mode: "revision",
          output_path: "/ws/mcp_v1.dxf",
          task_id: "mcp_t1",
          summary_zh: "已将孔位改为 Ø16",
          scene,
        }
      };
    }
    if (method === "ui/message") uiMessages.push(params);
    return {};
  };
  cv.dispatch("mousedown", { button: 0, clientX: p1Sx1, clientY: p1Sy0 });
  el("pillInput").value = "改成Ø16";
  el("pillSubmit").click();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  const pinsAfterRev = mcp.getPins();
  assert.equal(pinsAfterRev.length, 3);
  assert.equal(pinsAfterRev[0].text, "改成Ø16");
  assert.equal(pinsAfterRev[2].text, "第三处底边（绝不能被误删！）");

  // Reopen Pin #1 and submit a question -> ui/message uses Pin #1's handle ["CIR_SMALL"], NOT Pin #3's!
  rpcHandler = async (method, params) => {
    if (method === "tools/call") return { structuredContent: { mode: "inspection" } };
    if (method === "ui/message") uiMessages.push(params);
    return {};
  };
  cv.dispatch("mousedown", { button: 0, clientX: p1Sx1, clientY: p1Sy0 });
  el("pillInput").value = "请问这个孔的公差是多少？";
  el("pillSubmit").click();
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  assert.equal(mcp.getPins().length, 3);
  assert.equal(uiMessages.length, 1);
  assert.equal(uiMessages[0].content[0].text.includes("CIR_SMALL"), true);
  assert.equal(uiMessages[0].content[0].text.includes("SEG_LONG"), false);

  // --- 4.2 ARC [0..90 deg] exact bounds & angular single-click hit-testing ---
  const arcBounds = mcp.bounds(scene.primitives[0]);
  assert.equal(Math.abs(arcBounds[0] - 100) < 1e-6, true);
  assert.equal(Math.abs(arcBounds[1] - 100) < 1e-6, true);
  assert.equal(Math.abs(arcBounds[2] - 130) < 1e-6, true);
  assert.equal(Math.abs(arcBounds[3] - 130) < 1e-6, true);

  // Click at 45 deg on the arc: (100 + 30*cos45, 100 + 30*sin45) -> HITS ARC_Q1!
  const hit45 = mcp.clickHit(100 + 30 * Math.SQRT1_2, 100 + 30 * Math.SQRT1_2);
  assert.notEqual(hit45, null);
  assert.deepEqual(hit45.handles, ["ARC_Q1"]);

  // Click at 225 deg on the phantom circle: (100 - 30*cos45, 100 - 30*sin45) -> MUST MISS (null)!
  const miss225 = mcp.clickHit(100 - 30 * Math.SQRT1_2, 100 - 30 * Math.SQRT1_2);
  assert.equal(miss225, null);

  // --- 4.3 Left-to-Right Window (blue) vs Right-to-Left Crossing (green dashed) ---
  // Clear saved pins so marquee drag start doesn't click an existing pin badge!
  mcp.seedPins([]);
  // Box [55, 30, 85, 60] fully encloses CIR_SMALL, and crosses SEG_LONG (20..180, y=40)!
  const [sxLeft, syBot] = mcp.worldToScreen(55, 30);
  const [sxRight, syTop] = mcp.worldToScreen(85, 60);

  // Drag Left -> Right => Window mode: ONLY CIR_SMALL!
  cv.dispatch("mousedown", { button: 0, clientX: sxLeft, clientY: syTop });
  cv.dispatch("mousemove", { clientX: sxRight, clientY: syBot });
  assert.equal(mcp.getActiveSel().mode, "window");
  for (const fn of (winListeners.mouseup || [])) fn({ clientX: sxRight, clientY: syBot });
  assert.deepEqual(mcp.getActiveSel().handles, ["CIR_SMALL"]);
  el("pillCancel").click();

  // Drag Right -> Left => Crossing mode: BOTH SEG_LONG and CIR_SMALL, drawn in emerald green #10b981 dashed!
  marqueeDraws.length = 0;
  cv.dispatch("mousedown", { button: 0, clientX: sxRight, clientY: syTop });
  cv.dispatch("mousemove", { clientX: sxLeft, clientY: syBot });
  assert.equal(mcp.getActiveSel().mode, "crossing");
  assert.equal(marqueeDraws.some(d => d.stroke === "#10b981" && d.dash.length === 2), true);
  for (const fn of (winListeners.mouseup || [])) fn({ clientX: sxLeft, clientY: syBot });
  assert.deepEqual(mcp.getActiveSel().handles.sort(), ["CIR_SMALL", "SEG_LONG"]);

  console.log(JSON.stringify({ ok: true }));
})().catch(err => { console.error(err); process.exitCode = 1; });
""",
        extra_args=[str(app_js)],
    )
    assert out["ok"] is True
