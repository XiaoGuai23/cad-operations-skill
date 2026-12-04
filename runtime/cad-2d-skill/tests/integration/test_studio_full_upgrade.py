"""End-to-end verification of the Studio 2.0 P0-P3 upgrades:
- Canonical web_assets/assets/studio consolidation & API-key-exempt /studio-assets/*
- Strict SHA-256 hash CSP & zero inline HTML event handlers
- PaperSpace layout switcher, generic annotation grip edit, external 3D upload & boolean-step
- Extended OSNAP (midpoint / quadrant / intersection), light-theme layer colors & batched 2D draw
- Layer panel search/solo/all/invert, ASCII+Binary STL 3D parser, jobs drawer & persistence
"""

from __future__ import annotations

import base64
import hashlib
from importlib.resources import files
import json
from pathlib import Path
import re
import shutil
import struct
import subprocess

from fastapi.testclient import TestClient
import pytest

from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import render_studio_html


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for Studio JS regression tests")
    return node


def _run_node(tmp_path: Path, name: str, script: str) -> dict:
    p = tmp_path / name
    p.write_text(script, encoding="utf-8")
    proc = subprocess.run([_node(), str(p)], capture_output=True, text=True, check=True)
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_p0_canonical_studio_assets_and_api_key_access(tmp_path: Path) -> None:
    # Duplicate mcp/studio_assets directory must be removed
    mcp_dir = Path(__file__).resolve().parents[2] / "src" / "cad_skill_core" / "mcp"
    assert not (mcp_dir / "studio_assets").exists()

    app = create_mcp_http_app(tmp_path / "ws", api_key="secret-studio-key")
    try:
        client = TestClient(app)
        for asset, token in (
            ("studio.css", "--bg:"),
            ("spatial_index.js", "SpatialIndex2D"),
            ("cad_tools.js", "collectAnnotationGrips2D"),
            ("measure.js", "StudioMeasurement"),
        ):
            r = client.get(f"/studio-assets/{asset}")
            assert r.status_code == 200, f"{asset}: {r.status_code} {r.text}"
            assert token in r.text
    finally:
        app.state.job_manager.shutdown()


def test_p3_zero_inline_handlers_and_matching_sha256_csp(tmp_path: Path) -> None:
    app = create_mcp_http_app(tmp_path / "ws")
    try:
        client = TestClient(app)
        resp = client.get("/studio")
        assert resp.status_code == 200
        html = resp.text
        # Zero inline event handlers in rendered Studio page (HTML + JS template literals)
        assert not re.search(r"\bon(?:click|change|input|keydown|submit)=", html)

        csp = resp.headers.get("content-security-policy", "")
        assert "script-src 'self' 'sha256-" in csp
        assert "'unsafe-inline'" not in csp.split("style-src")[0]

        script_match = re.search(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html)
        assert script_match is not None
        expected_hash = base64.b64encode(hashlib.sha256(script_match.group(1).encode("utf-8")).digest()).decode("ascii")
        assert f"'sha256-{expected_hash}'" in csp
    finally:
        app.state.job_manager.shutdown()


def test_p0_external_3d_upload_and_boolean_step_endpoint(tmp_path: Path) -> None:
    app = create_mcp_http_app(tmp_path / "ws")
    try:
        client = TestClient(app)
        stl_text = (
            "solid tri\n"
            "facet normal 0 0 1\n"
            " outer loop\n"
            "  vertex 0 0 0\n"
            "  vertex 10 0 0\n"
            "  vertex 0 10 0\n"
            " endloop\n"
            "endfacet\n"
            "endsolid tri\n"
        ).encode("utf-8")
        up = client.post(
            "/api/v1/uploads/raw?filename=bracket.stl",
            content=stl_text,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert up.status_code == 200, up.text
        body = up.json()
        assert body["source_format"] == "stl"
        assert body["is_3d_model"] is True
        assert Path(body["uploaded_path"]).is_file()

        try:
            from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
            from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
        except ImportError:
            pytest.skip("OpenCASCADE bindings not installed")

        def _write_box(dest: Path, x: float, y: float, z: float) -> Path:
            shape = BRepPrimAPI_MakeBox(x, y, z).Shape()
            writer = STEPControl_Writer()
            writer.Transfer(shape, STEPControl_AsIs)
            writer.Write(str(dest))
            return dest

        base_step = _write_box(tmp_path / "base.step", 20.0, 20.0, 10.0)
        tool_step = _write_box(tmp_path / "tool.step", 10.0, 10.0, 10.0)
        up_base = client.post(
            "/api/v1/uploads/raw?filename=base.step",
            content=base_step.read_bytes(),
            headers={"Content-Type": "application/octet-stream"},
        )
        up_tool = client.post(
            "/api/v1/uploads/raw?filename=tool.step",
            content=tool_step.read_bytes(),
            headers={"Content-Type": "application/octet-stream"},
        )
        assert up_base.status_code == 200 and up_tool.status_code == 200
        res = client.post(
            "/api/v1/tasks/boolean-step",
            json={
                "base_path": up_base.json()["uploaded_path"],
                "tool_path": up_tool.json()["uploaded_path"],
                "operation": "cut",
            },
        )
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["solid_count"] == 1
        assert data["volume_mm3"] == pytest.approx(3000.0, rel=1e-3)
        assert Path(data["output_path"]).is_file()
        assert data["artifacts"][0]["download_url"].startswith("/api/v1/tasks/")
    finally:
        app.state.job_manager.shutdown()


def test_p1_extended_osnap_midpoint_quadrant_intersection(tmp_path: Path) -> None:
    measure_js = files("cad_skill_core.web_assets").joinpath("assets/studio/measure.js").read_text(encoding="utf-8")
    res = _run_node(
        tmp_path,
        "osnap.cjs",
        measure_js
        + r"""
const primitives = [
  {k:"seg", h:"L1", l:"OUTLINE", d:[0,0,100,0]},
  {k:"seg", h:"L2", l:"OUTLINE", d:[30,-40,30,40]},
  {k:"circle", h:"C1", l:"OUTLINE", d:[200,0,20]},
  {k:"arc", h:"A1", l:"OUTLINE", d:[300,0,20,0,180]},
];
const scene = {units:4, entities_meta:{L1:{t:"LINE"},L2:{t:"LINE"},C1:{t:"CIRCLE"},A1:{t:"ARC"}}};
const tool = new StudioMeasurement(() => primitives, () => true);
const cam = {scale:2, panX:0, panY:0};
tool.start("distance", scene);
const mid = tool.nearest(50*2 + 1, 0, cam);
const inter = tool.nearest(30*2 + 1, 0, cam);
const quadC = tool.nearest(220*2 - 1, 0, cam);
const quadA = tool.nearest(300*2, -20*2 + 1, cam);
const arcEnd = tool.nearest(320*2, 0, cam); // 0 deg is arc endpoint -> must stay 端点, not 象限点
tool.pick(0, 0, cam);
tool.pick(30*2, 0, cam);
console.log(JSON.stringify({
  mid: [mid.kind, mid.x, mid.y],
  inter: [inter.kind, inter.x, inter.y],
  quadC: [quadC.kind, quadC.x, quadC.y],
  quadA: [quadA.kind, quadA.x, quadA.y],
  arcEnd: [arcEnd.kind, arcEnd.x, arcEnd.y],
  copyText: tool.copyText(),
}));
""",
    )
    assert res["mid"] == ["中点", 50, 0]
    assert res["inter"] == ["交点", 30, 0]
    assert res["quadC"] == ["象限点", 220, 0]
    assert res["quadA"] == ["象限点", 300, 20]
    assert res["arcEnd"] == ["端点", 320, 0]
    assert "距离 30 mm" in res["copyText"]


def test_p1_batched_2d_render_light_colors_and_layer_solo(tmp_path: Path) -> None:
    html = render_studio_html()
    script = html[html.index("<script>") + len("<script>") : html.rindex("</script>")]
    # Run in Node VM and inspect draw2DScene batching + hex_light + layer panel Solo + STL parser
    bin_stl = bytearray(84 + 50)
    struct.pack_into("<I", bin_stl, 80, 1)
    struct.pack_into("<12f", bin_stl, 84, 0, 0, 1, 0, 0, 0, 10, 0, 0, 0, 10, 0)
    ascii_stl_bytes = list(
        (
            "solid a\n"
            "facet normal 0 0 1\n"
            "outer loop\n"
            "vertex 0 0 0\n"
            "vertex 10 0 0\n"
            "vertex 0 10 0\n"
            "endloop\n"
            "endfacet\n"
            "endsolid a\n"
        ).encode("utf-8")
    )
    res = _run_node(
        tmp_path,
        "studio_vm.cjs",
        f"""
const vm = require("vm");
const code = {json.dumps(script)};
const strokeColors = [];
let strokeCalls = 0, saveCalls = 0;
function makeEl(id) {{
  const el = {{
    id, value: "", textContent: "", _html: "", title: "", disabled: false,
    get innerHTML() {{ return this._html; }},
    set innerHTML(v) {{ this._html = String(v); this.children = []; }},
    width: 800, height: 600, clientWidth: 800, clientHeight: 600,
    style: {{ display: "block" }}, dataset: {{}}, children: [],
    classList: {{ _s: new Set(), add(c){{this._s.add(c);}}, remove(c){{this._s.delete(c);}},
      toggle(c,f){{if(f===undefined){{this._s.has(c)?this._s.delete(c):this._s.add(c);}}else if(f)this._s.add(c);else this._s.delete(c);}},
      contains(c){{return this._s.has(c);}} }},
    setAttribute() {{}},
    addEventListener() {{}},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 800, height: 600 }}),
    getContext: () => ({{
      _strokeStyle: "",
      set strokeStyle(v) {{ this._strokeStyle = v; }},
      get strokeStyle() {{ return this._strokeStyle; }},
      save() {{ saveCalls++; }}, restore() {{}}, scale() {{}}, fillRect() {{}},
      beginPath() {{}}, moveTo() {{}}, lineTo() {{}}, arc() {{}}, closePath() {{}}, fill() {{}},
      stroke() {{ strokeCalls++; strokeColors.push(this._strokeStyle); }},
      setLineDash() {{}}, fillText() {{}}, measureText: () => ({{ width: 20 }}),
      createLinearGradient: () => ({{ addColorStop() {{}} }}), translate() {{}}, rotate() {{}},
      strokeRect() {{}},
    }}),
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    append(...chs) {{ this.children.push(...chs); }},
    replaceChildren(...chs) {{ this.children = [...chs]; }},
    _qMap: new Map(),
    querySelector(sel) {{
      if (!this._qMap.has(sel)) this._qMap.set(sel, makeEl(id + ":" + sel));
      return this._qMap.get(sel);
    }},
    querySelectorAll: () => [],
  }};
  return el;
}}
const els = new Map();
const getEl = id => {{ if (!els.has(id)) {{ const e = makeEl(id); e.parentElement = makeEl(id+"_p"); els.set(id, e); }} return els.get(id); }};
const storage = {{ _m: new Map(), getItem(k){{return this._m.has(k)?this._m.get(k):null;}}, setItem(k,v){{this._m.set(k,String(v));}}, removeItem(k){{this._m.delete(k);}} }};
const fetched = [];
const sandbox = {{
  console, setTimeout: () => 1, clearTimeout: () => {{}}, setInterval: () => 1, clearInterval: () => {{}},
  URLSearchParams, ArrayBuffer, Uint8Array, DataView, TextDecoder, TextEncoder,
  localStorage: storage, sessionStorage: storage,
  window: {{ location: {{ search: "", pathname: "/studio" }}, devicePixelRatio: 1, addEventListener: () => {{}} }},
  navigator: {{ clipboard: {{ writeText: async () => {{}} }} }},
  fetch: async (url, opts) => {{
    fetched.push({{ url, method: opts?.method || "GET", body: opts?.body ? JSON.parse(opts.body) : null }});
    if (url === "/api/v1/cad-scene") {{
      return {{ ok: true, status: 200, text: async () => JSON.stringify({{
        dxf_path: "/ws/a.dxf", sha256: "s1", bounds_mm: [0,0,100,100], active_layout: "Layout1",
        layouts: [{{name:"Model"}}, {{name:"Layout1", viewport_count:1}}],
        layers: [{{name:"OUTLINE", count:1, hex_light:"#0055aa", hex_dark:"#fff"}}],
        primitive_count: 1, primitives: [{{k:"seg", h:"H1", l:"OUTLINE", d:[0,0,10,0]}}]
      }}) }};
    }}
    if (url === "/api/v1/tasks/grip-edit") {{
      return {{ ok: true, status: 200, text: async () => JSON.stringify({{
        status: "ok", output_path: "/ws/a_grip.dxf", summary_zh: "已移动标注 #D1",
        scene: {{ dxf_path: "/ws/a_grip.dxf", sha256: "s2", bounds_mm: [0,0,100,100], active_layout: "Model", layouts: [{{name:"Model"}}], layers: [], primitive_count: 1, primitives: [] }},
        artifacts: [{{ name: "a_grip.dxf", path: "/ws/a_grip.dxf", sha256: "s2", download_url: "/dl/a_grip.dxf" }}],
      }}) }};
    }}
    if (url.startsWith("/api/v1/jobs?limit=")) {{
      return {{ ok: true, status: 200, text: async () => JSON.stringify({{
        jobs: [{{ job_id: "job_1", domain: "mech2d", status: "running" }}, {{ job_id: "job_2", domain: "sld", status: "completed", result: {{ status: "complete" }} }}],
      }}) }};
    }}
    if (url === "/api/v1/jobs/job_1/cancel") {{
      return {{ ok: true, status: 200, text: async () => JSON.stringify({{ job_id: "job_1", status: "cancelled" }}) }};
    }}
    return {{ ok: true, status: 200, text: async () => JSON.stringify({{ tool_count: 31, drivers: {{}}, jobs: [], ready: true, active_driver: "libredwg" }}) }};
  }},
  document: {{
    getElementById: id => getEl(id),
    createElement: tag => makeEl(tag),
    addEventListener: () => {{}},
    querySelectorAll: () => [],
  }},
}};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);
(async () => {{
  const res = await vm.runInContext(`(async () => {{
    // 1. Batched draw2DScene + light-theme hex_light color + relative 100% zoom
    const prims = [];
    for (let i = 0; i < 40; i++) prims.push({{ k: "seg", h: "A" + i, l: "ELEC_BUS", d: [i * 2, 0, i * 2 + 1, 10] }});
    cadScene = {{
      dxf_path: "/ws/a.dxf", sha256: "s1", bounds_mm: [0, 0, 100, 100],
      active_layout: "Model", layouts: [{{name:"Model"}}, {{name:"Layout1", viewport_count:2}}],
      layers: [{{ name: "ELEC_BUS", count: 40, hex_light: "#7c3aed", hex_dark: "#c084fc", linetype: "CONTINUOUS" }},
               {{ name: "DIM", count: 2, hex_light: "#0284c7", hex_dark: "#38bdf8", linetype: "CONTINUOUS" }}],
      primitive_count: 40, primitives: prims, entities_meta: {{}}
    }};
    darkCadTheme = false;
    fit2DCamera();
    const batchedStats = document.getElementById("sceneStats").textContent;
    const layoutDisplay = document.getElementById("selLayout2D").style.display;
    const layoutHtml = document.getElementById("selLayout2D").innerHTML;

    // 2. Layer panel Solo + search filter
    renderLayerPanel();
    const firstRow = document.getElementById("layerPanel").children[0];
    firstRow.querySelector(".lyr-solo").onclick({{ preventDefault(){{}}, stopPropagation(){{}} }});
    const hiddenAfterSolo = Array.from(hiddenLayers);
    layerFilterText2D = "dim";
    renderLayerPanel();
    const filteredRowCount = document.getElementById("layerPanel").children.length;
    layerFilterText2D = "";
    hiddenLayers.clear();

    // 3. Grip-edit mode & commit -> POST /api/v1/tasks/grip-edit
    initVersionStack2D("/ws/a.dxf", cadScene, "s1", "v0 原图", []);
    setGripEditMode2D(true);
    const gripModeOn = gripEditMode2D;
    await commitGripDrag2D({{ scene: cadScene, handle: "D1", kind: "DIMENSION", curWx: 42.5, curWy: 18.25 }});
    const gripUpdatedSha = cadScene.sha256;

    // 4. Version timeline popover shows v0 & v1 with jump/diff actions
    document.getElementById("versionHistoryPanel2D").style.display = "none";
    toggleVersionHistoryPanel2D();
    const versionPanelHtml = document.getElementById("versionHistoryPanel2D").innerHTML;

    // 5. Layout switch posts layout_name to /api/v1/cad-scene
    revState.dxfPath = "/ws/a.dxf";
    await switchLayout2D("Layout1");
    const activeLayoutAfter = cadScene.active_layout;

    // 6. Jobs drawer refresh + cancel
    document.getElementById("jobsPanel2D").style.display = "block";
    await refreshJobsDrawer2D(false);
    const jobsPanelHtml = document.getElementById("jobsPanel2D").innerHTML;
    await cancelStudioJob2D("job_1");

    // 7. Binary & ASCII STL parsing
    const binArr = new Uint8Array({json.dumps(list(bin_stl))}).buffer;
    const meshBin = parseSTLWithCreaseEdges(binArr);
    const asciiArr = new Uint8Array({json.dumps(ascii_stl_bytes)}).buffer;
    const meshAscii = parseSTLWithCreaseEdges(asciiArr);

    // 8. Pref persistence roundtrip
    studioWritePref("darkTheme", true);
    const prefOk = studioReadPref("darkTheme", false) === true;

    return {{
      batchedStats, layoutDisplay, layoutHtml, activeLayoutAfter,
      hiddenAfterSolo, filteredRowCount, gripModeOn, gripUpdatedSha,
      versionPanelHtml, jobsPanelHtml,
      binTris: meshBin?.faces?.length || 0,
      asciiTris: meshAscii?.faces?.length || 0,
      prefOk,
    }};
  }})()`, sandbox);
  console.log(JSON.stringify({{
    ...res, strokeCalls, strokeColors, saveCalls,
    fetchedLayouts: fetched.filter(f => f.url === "/api/v1/cad-scene"),
    fetchedGrips: fetched.filter(f => f.url === "/api/v1/tasks/grip-edit"),
    fetchedCancels: fetched.filter(f => f.url === "/api/v1/jobs/job_1/cancel"),
  }}));
}})();
""",
    )
    # 40 segments on the same layer must be batched into far fewer than 40 stroke() calls!
    assert res["strokeCalls"] <= 8
    assert "#7c3aed" in res["strokeColors"]
    assert "缩放: 100%" in res["batchedStats"]
    assert res["layoutDisplay"] == "inline-block"
    assert "Layout1 (2视口)" in res["layoutHtml"]
    assert res["hiddenAfterSolo"] == ["DIM"]
    assert res["filteredRowCount"] == 1
    assert res["gripModeOn"] is True
    assert res["gripUpdatedSha"] == "s2"
    assert res["fetchedGrips"][0]["body"] == {
        "dxf_path": "/ws/a.dxf",
        "handle": "D1",
        "target_xy": [42.5, 18.25],
        "expected_sha256": "s1",
    }
    assert 'data-action="jump-version"' in res["versionPanelHtml"]
    assert 'data-action="diff-version"' in res["versionPanelHtml"]
    assert res["activeLayoutAfter"] == "Layout1"
    assert res["fetchedLayouts"][0]["body"]["layout_name"] == "Layout1"
    assert 'data-action="cancel-job" data-job-id="job_1"' in res["jobsPanelHtml"]
    assert 'data-action="load-job" data-job-id="job_2"' in res["jobsPanelHtml"]
    assert len(res["fetchedCancels"]) == 1
    assert res["binTris"] == 1
    assert res["asciiTris"] == 1
    assert res["prefOk"] is True
