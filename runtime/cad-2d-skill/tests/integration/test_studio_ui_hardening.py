"""Regression tests for the Studio front-end hardening pass (XSS escaping, error handling, deep links)."""

from __future__ import annotations

from importlib.resources import files
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from cad_skill_core.mcp.studio_ui import render_studio_html

CORE_UTILS_JS = files("cad_skill_core.web_assets").joinpath("assets/studio/core-utils.js").read_text(encoding="utf-8")


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for Studio JS regression tests")
    return node


def _section(html: str, start: str, end: str) -> str:
    i = html.index(start)
    j = html.index(end, i)
    return html[i:j]


def _run_node(tmp_path: Path, script: str) -> dict:
    path = tmp_path / "run.js"
    path.write_text(script, encoding="utf-8")
    out = subprocess.run([_node(), str(path)], capture_output=True, text=True, check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_core_utils_escape_and_error_text(tmp_path: Path) -> None:
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + r"""
(async () => {
  const fakeRes = (status, text) => ({ ok: status < 400, status, text: async () => text });
  console.log(JSON.stringify({
    esc: esc(`<img src=x onerror="alert('1')">&`),
    escNull: esc(null),
    detailList: apiErrorText({ detail: [{ loc: ["body", "approved_diameter"], msg: "Input should be greater than 0" }] }),
    detailStr: apiErrorText({ detail: "Unauthorized" }),
    errorWins: apiErrorText({ error: "boom", detail: "x" }),
    emptyWithStatus: apiErrorText(null, 502),
    fromError: apiErrorText(new Error("network down")),
    htmlPage: await readJsonSafe(fakeRes(502, "<html>Bad Gateway</html>")),
    jsonBody: await readJsonSafe(fakeRes(200, '{"a": 1}')),
    emptyBody: await readJsonSafe(fakeRes(204, "")),
    mockJsonOnly: await readJsonSafe({ ok: true, status: 200, json: async () => ({ b: 2 }) }),
  }));
})();
""",
    )
    assert res["esc"] == "&lt;img src=x onerror=&quot;alert(&#39;1&#39;)&quot;&gt;&amp;"
    assert res["escNull"] == ""
    assert res["detailList"] == "approved_diameter: Input should be greater than 0"
    assert res["detailStr"] == "Unauthorized"
    assert res["errorWins"] == "boom"
    assert "502" in res["emptyWithStatus"]
    assert res["fromError"] == "network down"
    assert res["htmlPage"]["status"] == "error" and "502" in res["htmlPage"]["error"]
    assert res["jsonBody"] == {"a": 1}
    assert res["emptyBody"] == {}
    assert res["mockJsonOnly"] == {"b": 2}


def test_layer_panel_and_entity_names_from_dxf_are_escaped(tmp_path: Path) -> None:
    html = render_studio_html()
    layer_fn = _section(html, "function renderLayerPanel()", "// 2D Canvas Wheel Zoom")
    evil = '<img src=x onerror="window.pwned=1">'
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + "\n"
        + layer_fn
        + r"""
function makeEl() {
  return { innerHTML: "", children: [], style: {}, className: "",
    appendChild(c) { this.children.push(c); }, querySelector() { return { onchange: null }; } };
}
const panel = makeEl();
global.document = { getElementById: () => panel, createElement: () => makeEl() };
let darkCadTheme = false; const hiddenLayers = new Set();
function draw2DScene() {}
let cadScene = { layers: [{ name: """
        + json.dumps(evil)
        + r""", count: 3, hex_light: 'red;background-image:url(javascript:1)"', hex_dark: "#fff" }] };
renderLayerPanel();
console.log(JSON.stringify({ row: panel.children[0].innerHTML }));
""",
    )
    assert "<img" not in res["row"]
    assert "&lt;img src=x onerror=&quot;window.pwned=1&quot;&gt;" in res["row"]
    assert 'url(javascript:1)"' not in res["row"]


def test_compile_check_failure_is_not_shown_as_fit_ready(tmp_path: Path) -> None:
    html = render_studio_html()
    fn = _section(html, "async function checkCompile2D()", "// ===================== Interactive 2D Vector CAD Canvas")
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + "\n"
        + fn
        + r"""
let alerts = [], rendered = 0, pendingSchematicContext2D = null;
function setAlert(msg, kind) { alerts.push({ msg, kind }); }
function renderPreflightCard2D() { rendered += 1; }
function buildGeneratePayload() { return { markdown_brief: "齿轮 m=3 z=28" }; }
function resolveEffectiveBriefWithContinuation2D(t) { return { markdown_text: t, supplemental_text: null, merged_brief_display: t, was_continued: false }; }
function authHeaders() { return {}; }
global.document = { getElementById: () => null };
global.fetch = async () => ({ ok: false, status: 401, text: async () => '{"detail": "Invalid or missing API key"}' });
(async () => {
  const out = await checkCompile2D();
  console.log(JSON.stringify({ out, rendered, alerts }));
})();
""",
    )
    assert res["out"] is None
    assert res["rendered"] == 0
    assert res["alerts"][-1]["kind"] == "error"
    assert "Invalid or missing API key" in res["alerts"][-1]["msg"]
    assert "fit_ready" not in json.dumps(res["alerts"], ensure_ascii=False)


def test_assembly_card_escapes_server_text_and_avoids_inline_json_handlers() -> None:
    html = render_studio_html()
    card_fn = _section(html, "function renderCoupledAssemblyImpactCard(res)", "async function runCoupledAssemblyChangeStudio(")
    assert "onclick='applyEngineerDecisionOverride(" not in card_fn
    assert "esc(opt.label_zh)" in card_fn
    assert "esc(ci.engineer_question_zh)" in card_fn


@pytest.mark.parametrize(
    ("zone", "tab", "expected_zone"),
    [
        ("mech", "sld", "elec"),
        ("civil", "envsci", "env"),
        ("env", "revise", "env"),
        ("bogus", "bridge", "civil"),
        ("all", "sld", "all"),
    ],
)
def test_deep_link_zone_follows_requested_tab(zone: str, tab: str, expected_zone: str) -> None:
    html = render_studio_html(initial_zone=zone, initial_tab=tab)
    active_tabs = re.findall(r'<button class="tab-btn active"[^>]*data-tab="(\w+)"', html)
    assert active_tabs == [tab]
    assert f'let activeZone = "{expected_zone}";' in html
    assert f'let activeTab = "{tab}";' in html
    assert len(re.findall(r'class="zone-pill active"', html)) == 1


def test_studio_render_is_cached_and_inlines_core_utils() -> None:
    a = render_studio_html(initial_zone="civil")
    b = render_studio_html(initial_zone="civil")
    assert a is b
    assert "/* CORE_UTILS_JS */" not in a
    assert "function readJsonSafe(r)" in a
    # Helpers must be defined before any other studio script uses them.
    assert a.index("function esc(s)") < a.index("let activeZone")


def test_canvas_input_hardening_present() -> None:
    html = render_studio_html()
    assert "function requestDraw2D()" in html
    assert 'cv2d.addEventListener("contextmenu"' in html
    assert "e.isComposing || e.keyCode === 229" in html
    assert 'window.addEventListener("blur"' in html
    # Async job polling no longer uses an unbounded setInterval.
    run_async = _section(html, 'document.getElementById("btnRunAsync").onclick', "function applySldPreset")
    assert "setInterval" not in run_async
    assert "encodeURIComponent(poll.jobId)" in run_async



def test_studio_modular_asset_bundle_checks_individually_with_node() -> None:
    node = _node()
    studio_assets = files("cad_skill_core.web_assets").joinpath("assets/studio")
    expected_files = (
        "studio-shell.html",
        "studio.css",
        "core-utils.js",
        "measure.js",
        "cad_tools.js",
        "spatial_index.js",
        "forms-and-compile.js",
        "canvas-renderer.js",
        "scene-index.js",
        "canvas-selection-and-scope.js",
        "dimension-drag.js",
        "canvas-events.js",
        "acceptance-3d-process.js",
        "revise-and-upload.js",
    )
    for name in expected_files:
        asset_path = Path(str(studio_assets.joinpath(name)))
        assert asset_path.is_file(), f"missing Studio asset: {name}"
        if name.endswith(".js"):
            chk = subprocess.run([node, "--check", str(asset_path)], capture_output=True, text=True, check=False)
            assert chk.returncode == 0, f"{name} failed node --check: {chk.stderr}"


def test_studio_driver_checks_are_explicit_and_dwg_failure_offers_dxf(tmp_path: Path) -> None:
    html = render_studio_html()
    assert 'id="btnProbeDrivers"' in html
    script = "\n".join([
        CORE_UTILS_JS,
        _section(html, "let pendingDwgUploadFile", "function renderReviseSidebar()"),
        _section(html, "async function initStudio()", "    initStudio();"),
        _section(html, "async function exportCurrentDrawingAsDwg", "async function createStudioCheckpoint"),
        _section(html, "const MAX_STUDIO_UPLOAD_BYTES", 'document.getElementById("btnRunSync").onclick'),
    ])
    res = _run_node(tmp_path, script + r"""
const calls = [], badges = [], alerts = [], activeTab = "revise", activeZone = "all";
const elements = {btnProbeDrivers: {}, driverResults: {appendChild: b => badges.push(b.textContent)}, healthBadge: {}};
global.document = {getElementById: id => elements[id], createElement: () => ({})};
global.window = {location: {search: ""}};
function bindStudioDelegatedEvents() {}
function loadBuiltinStandardsStudio() {}
function filterStudioZone() {}
function bindProcessControls() {}
function resizeCanvases() {}
function refreshJobsDrawer2D() {}
function renderReviseSidebar() {}
function authHeaders() { return {}; }
function setAlert(message) { alerts.push(message); }
function getActiveVersionBinding2D() { return {dxfPath: "/part.dxf"}; }
global.fetch = async url => {
  calls.push(url);
  const fail = url.includes("/uploads/") || url.endsWith("export-dwg");
  return {ok: !fail, json: async () => fail ? {status: "dwg_converter_unavailable"}
    : {drivers: {autocad: {status: "available"}}, ready: true, active_driver: "LibreDWG"}};
};
(async () => {
  await initStudio();
  await loadStudioFile({name: "part.dwg", size: 128});
  await exportCurrentDrawingAsDwg();
  const normal = calls.splice(0);
  await elements.btnProbeDrivers.onclick();
  console.log(JSON.stringify({normal, diagnostics: calls, badges, alerts}));
})();
""")
    assert res["normal"] == ["/api/v1/health", "/api/v1/uploads/raw?filename=part.dwg", "/api/v1/tasks/export-dwg"]
    assert res["diagnostics"] == ["/api/v1/drivers", "/api/v1/drivers/dwg-status"]
    assert "AUTOCAD" in res["badges"][0] and "LibreDWG" in res["badges"][1]
    assert sum("DXF" in msg and "不可用" in msg for msg in res["alerts"]) == 2


def test_studio_generation_and_light_checks_disable_native_cad(tmp_path: Path) -> None:
    html = render_studio_html()
    drivers = _section(html, '<select id="selAcceptanceDriver"', "</select>")
    assert re.findall(r'<option value="([^"]+)" selected', drivers) == ["opensource"]
    assert all(f'value="{driver}"' in drivers for driver in ("auto", "autocad", "zwcad", "gstarcad"))
    script = "\n".join([
        CORE_UTILS_JS,
        _section(html, "function buildGeneratePayload()", "function applyBridgePreset("),
        _section(html, "async function runStudioUnifiedAcceptance", "function toggleOrRunActiveAcceptance2D"),
    ])
    change_driver = _section(html, 'const selAccDrv = document.getElementById("selAcceptanceDriver")', 'const selAccCtb =')
    res = _run_node(tmp_path, script + r"""
const activeTab = "model3d", versionStack2D = [], requests = [];
const mode = {value: "brief_3d"}, driver = {value: "opensource"};
const fields = {m3dMode: mode, chk3DWith2D: {checked: true}, m3dBriefTxt: {value: "part"}, selAcceptanceTier: {value: "light"}, selAcceptanceDriver: driver};
global.document = {getElementById: id => fields[id]};
function numField() { return 10; }
function getActiveVersionBinding2D() { return {dxfPath: "/part.dxf"}; }
function authHeaders() { return {}; }
function setAlert() {}
global.fetch = async (url, options) => {
  requests.push(JSON.parse(options.body));
  return {ok: false, status: 400, json: async () => ({})};
};
""" + change_driver + r"""
(async () => {
  const brief = buildGeneratePayload();
  mode.value = "flange_3d";
  const parametric = buildGeneratePayload();
  await driver.onchange();
  await runStudioUnifiedAcceptance();
  delete fields.selAcceptanceDriver;
  await runStudioUnifiedAcceptance("delivery");
  fields.selAcceptanceDriver = driver;
  fields.selAcceptanceTier.value = "delivery";
  driver.value = "autocad";
  await driver.onchange();
  console.log(JSON.stringify({brief, parametric, requests}));
})();
""")
    assert res["brief"]["run_native_cad"] is res["parametric"]["run_native_cad"] is False
    light, default_delivery, delivery = res["requests"]
    assert light["tier"] == "light" and light["run_native_delivery"] is False
    assert default_delivery["driver_preference"] == "opensource" and default_delivery["run_native_delivery"] is True
    assert delivery["driver_preference"] == "autocad" and delivery["run_native_delivery"] is None


def test_projection_reports_catia_read_errors_and_passes_section_coordinates(tmp_path: Path) -> None:
    html = render_studio_html()
    assert ".catpart,.catproduct" in html.lower()
    script = _section(html, "function syncProjectionFields()", "async function runStepBooleanStudio()")
    res = _run_node(tmp_path, CORE_UTILS_JS + "\n" + script + r"""
const external3DState = {primaryPath: "/part.CATPart", primaryName: "part.CATPart"};
const fields = {ext3dAction: {value: "project_analytic_hlr"}, ext3dSection: {value: "half"},
                ext3dY: {value: "0"}, ext3dScale: {value: "1:2"}, ext3dSheet: {value: "A2"}};
global.document = {getElementById: id => fields[id]};
const alerts = [], calls = [];
function authHeaders() { return {}; }
function setAlert(message, kind) { alerts.push({message, kind}); }
function displayTaskResult() { throw new Error("unexpected success"); }
global.fetch = async (url, options) => {
  calls.push(JSON.parse(options.body));
  return {ok: calls.length === 1, json: async () => ({status: "failed", detail: "CATIA reader unavailable"})};
};
(async () => {
  syncProjectionFields();
  await runExternal3DProjectStudio();
  fields.ext3dAction.value = "project_hlr";
  fields.ext3dSection.value = "none";
  syncProjectionFields();
  await runExternal3DProjectStudio();
  console.log(JSON.stringify({alerts, calls}));
})();
""")
    analytic, sheet = res["calls"]
    assert analytic["action"] == "project_analytic_hlr" and analytic["y_plane"] == 0
    assert "scale" not in analytic and "sheet_size" not in analytic
    assert sheet["y_plane"] is None and sheet["scale"] == "1:2" and sheet["sheet_size"] == "A2"
    assert sum(a.get("kind") == "error" and "reader unavailable" in a["message"] for a in res["alerts"]) == 2


def test_studio_companion_and_read_only_preflight_keep_partial_status(tmp_path: Path) -> None:
    html = render_studio_html()
    assert 'id="ext3dCompanion" type="file" accept=".step,.stp"' in html
    script = _section(html, "function syncProjectionFields()", "async function runStepBooleanStudio()")
    result = _run_node(tmp_path, CORE_UTILS_JS + "\n" + script + r"""
const external3DState = {primaryPath: "/part.CATProduct", primaryName: "part.CATProduct"};
const MAX_STUDIO_UPLOAD_BYTES = 32 * 1024 * 1024;
const fields = {ext3dAction: {value: "project_hlr"}, ext3dSection: {value: "none"}, ext3dY: {},
                ext3dCompanion: {files: [{name: "frame.StP", size: 32}]}, ext3dCompanionGroup: {},
                ext3dPreflightResult: {}, ext3dPreflight: {}, ext3dBooleanGroup: {}, ext3dAnalyticOption: {},
                ext3dScale: {value: "auto"}, ext3dSheet: {value: "A3"}};
global.document = {getElementById: id => fields[id]};
const alerts = [], calls = [], shown = [];
function authHeaders() { return {}; }
function setAlert(message, kind) { alerts.push({message, kind}); }
function displayTaskResult(d) { shown.push(d.status); }
global.fetch = async (url, options) => {
  if (url.startsWith("/api/v1/uploads/raw?")) {
    calls.push(options.body.name);
    return {ok: true, json: async () => ({uploaded_path: "/uploads/assembly.StP"})};
  }
  const args = JSON.parse(options.body);
  calls.push(args);
  const payload = args.action === "read_xcaf_bom"
    ? {status: "partial", assembly_name: "frame", instance_count: 7, reference_count: 2}
    : args.action === "inspect_catpart" ? {status: "partial", conversion_status: "blocked",
                                           entity_counts: {faces: 17, bodies: 1}}
    : {status: "partial", task_status: "passed", artifacts: [{name: "sheet.dxf"}], scale: "1:1"};
  return {ok: true, json: async () => payload};
};
(async () => {
  syncProjectionFields();
  const before = [fields.ext3dCompanionGroup.hidden, fields.ext3dBooleanGroup.hidden, fields.ext3dPreflight.hidden];
  await inspectCatiaProduct();
  const report = fields.ext3dPreflightResult.textContent;
  const disabled = fields.ext3dAnalyticOption.disabled;
  await runExternal3DProjectStudio();
  fields.ext3dCompanion.files = [];
  await runExternal3DProjectStudio();
  external3DState.primaryPath = "/piece.CATPart";
  fields.ext3dAction.value = "project_analytic_hlr";
  syncProjectionFields();
  await inspectCatiaProduct();
  await runExternal3DProjectStudio();
  console.log(JSON.stringify({calls, alerts, shown, before, report, after: fields.ext3dCompanionGroup.hidden,
                              options: [disabled, fields.ext3dAnalyticOption.disabled, fields.ext3dPreflight.hidden],
                              partReport: fields.ext3dPreflightResult.textContent}));
})();
""")
    assert result["before"] == [False, True, False] and result["after"] is True
    preflight, upload, sheet, part, analytic = result["calls"]
    assert result["options"] == [True, False, False]
    assert part == {"input_3d_path": "/piece.CATPart", "action": "inspect_catpart"}
    assert "17 个面" in result["partReport"] and "请提供同版 STEP" in result["partReport"]
    assert any("选择同版本的装配 STEP" in a["message"] for a in result["alerts"])
    assert preflight == {"input_3d_path": "/part.CATProduct", "action": "read_xcaf_bom"}
    assert "partial" in result["report"] and "7 个实例名称" in result["report"]
    assert upload == "frame.StP" and sheet["companion_step_path"] == "/uploads/assembly.StP"
    assert "companion_step_path" not in analytic
    assert result["shown"] == ["partial", "partial"]
    assert sum(a.get("kind") == "warn" and "待复核" in a["message"] for a in result["alerts"]) == 2


def test_raw_binary_upload_and_size_precheck_in_studio_js(tmp_path: Path) -> None:
    html = render_studio_html()
    upload_fn = _section(html, "const MAX_STUDIO_UPLOAD_BYTES", 'document.getElementById("btnRunSync").onclick')
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + "\n"
        + upload_fn
        + r"""
let alerts = [], requests = [], activeTab = "revise", revState = {}, cadScene = null, lastTaskData = null, lastNlDiffPair = null;
let savedRegionPins2D = [], editingPinIndex2D = null, highlightedHandle = null, highlightedHandleSet = null;
let legacyAuditIssues2D = [], hiddenLayers = new Set(), savedStageStateBeforeEnv = null, currentAcceptance2D = null;
let pendingDwgUploadFile = null, dwgConverterStatus = { ready: true };
function setAlert(msg, kind) { alerts.push({ msg, kind }); }
function authHeaders() { return { Authorization: "Bearer k1" }; }
function renderReviseSidebar() {}
function switchTab(t) { activeTab = t; }
global.document = { getElementById: () => ({ style: {}, replaceChildren() {}, classList: { remove() {} }, innerHTML: "" }) };
global.fetch = async (url, opts) => {
  requests.push({ url, method: opts.method, ct: opts.headers["Content-Type"], auth: opts.headers["Authorization"], bodyIsFile: opts.body?.name === "法兰.dxf" });
  return { ok: true, status: 200, text: async () => JSON.stringify({ status: "uploaded", uploaded_path: "/ws/a.dxf", inventory: { sha256: "s1", units: "mm", entities: [] } }) };
};
(async () => {
  await loadStudioFile({ name: "huge.dwg", size: 40 * 1024 * 1024 });
  await loadStudioFile({ name: "法兰.dxf", size: 1024 });
  console.log(JSON.stringify({ alerts, requests }));
})();
""",
    )
    assert len(res["requests"]) == 1
    req = res["requests"][0]
    assert req["url"] == "/api/v1/uploads/raw?filename=%E6%B3%95%E5%85%B0.dxf"
    assert req["ct"] == "application/octet-stream"
    assert req["auth"] == "Bearer k1"
    assert req["bodyIsFile"] is True
    assert res["alerts"][0]["kind"] == "error" and "32 MiB" in res["alerts"][0]["msg"]


def test_live_stream_detaches_without_overwriting_switched_drawing(tmp_path: Path) -> None:
    html = render_studio_html()
    stream_fn = _section(html, "function handleStreamStage(evt)", "async function runLiveDrawInCad")
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + "\n"
        + stream_fn
        + r"""
let procLive = true, procJournal = { stages: [] }, procSceneRef = null, cadScene = null;
let procHandleStage = new Map(), procStageIndexById = new Map(), procStep = -1, hiddenLayers = new Set();
function procBoxOfPrims() { return [0, 0, 10, 10]; }
function syncProcessUI() {}
function draw2DScene() {}
function resizeCanvases() {}
function fit2DCamera() {}
global.document = { getElementById: () => ({ style: {} }) };

// First stage creates live scene
handleStreamStage({ id: "s1", index: 0, key: "frame", title: "图框", primitives: [{ k: "seg", h: "1A", d: [0,0,10,0] }] });
const liveScene = cadScene;
// User opens another drawing mid-stream!
const userDrawing = { dxf_name: "user.dxf", primitives: [{ k: "circle", h: "9F", d: [0,0,20] }] };
cadScene = userDrawing;
// Subsequent stream stage must NOT overwrite userDrawing
handleStreamStage({ id: "s2", index: 1, key: "body", title: "轮廓", primitives: [{ k: "seg", h: "2B", d: [0,0,0,10] }] });
console.log(JSON.stringify({ preservedUserScene: cadScene === userDrawing, userPrimCount: cadScene.primitives.length, detached: streamDetached2D, livePrimCount: liveScene.primitives.length }));
""",
    )
    assert res["preservedUserScene"] is True
    assert res["userPrimCount"] == 1
    assert res["detached"] is True
    assert res["livePrimCount"] == 1


def test_hole_group_solver_scales_and_obj_triangulates_quads_and_neg_indices(tmp_path: Path) -> None:
    html = render_studio_html()
    hole_fn = _section(html, "function circumcircle2D(", "function holeSeatLabel2D(")
    obj_fn = _section(html, "function parseOBJWithCreaseEdges(txt)", "function set3DView")
    res = _run_node(
        tmp_path,
        hole_fn
        + "\n"
        + obj_fn
        + r"""
const prims = [
  { k: "circle", h: "RIM", l: "OUTLINE", d: [0, 0, 120] },
  { k: "circle", h: "BORE", l: "OUTLINE", d: [0, 0, 40] },
  { k: "circle", h: "PC", l: "CENTER", d: [0, 0, 90] },
];
for (let i = 0; i < 6; i++) {
  const a = (i * Math.PI) / 3;
  prims.push({ k: "circle", h: "H" + i, l: "FLANGE_BOLTS", d: [90 * Math.cos(a), 90 * Math.sin(a), 7] });
}
for (let i = 0; i < 900; i++) {
  prims.push({ k: "circle", h: "D" + i, l: "OUTLINE", d: [300 + (i % 30) * 25, Math.floor(i / 30) * 25, 4] });
}
for (let i = 0; i < 40; i++) {
  prims.push({ k: "circle", h: "C" + i, l: "CENTER", d: [500 + i * 20, 500, 30] });
}
global.cadScene = { primitives: prims };
const t0 = Date.now();
const grp = resolveLocalPartHoleGroup2D(["H0"]);
const elapsedMs = Date.now() - t0;

const obj = [
  "v 0 0 0",
  "v 10 0 0",
  "v 10 10 0",
  "v 0 10 0",
  "f -4 -3 -2 -1",
].join("\n");
const mesh = parseOBJWithCreaseEdges(obj);
console.log(JSON.stringify({ holeCount: grp.holes.length, elapsedMs, triCount: mesh.faces.length }));
""",
    )
    assert res["holeCount"] == 6
    assert res["elapsedMs"] < 500
    assert res["triCount"] == 2


def test_num_field_rejects_blank_input_and_sidebar_state_roundtrips(tmp_path: Path) -> None:
    html = render_studio_html()
    num_fn = _section(html, "function numField(id)", "function buildGeneratePayload()")
    res = _run_node(
        tmp_path,
        num_fn
        + r"""
const fields = {
  g_m: { id: "g_m", tagName: "INPUT", type: "number", value: "", closest: () => ({ querySelector: () => ({ textContent: "模数 m" }) }) },
  m2dBrief: { id: "m2dBrief", tagName: "TEXTAREA", type: "textarea", value: "自定义齿轮说明" },
};
const sidebarBody = { querySelectorAll: () => Object.values(fields) };
global.document = { getElementById: id => id === "sidebarBody" ? sidebarBody : fields[id] };
let blankErr = null;
try { numField("g_m"); } catch (e) { blankErr = e.message; }
snapshotSidebarForm2D("mech2d");
fields.m2dBrief.value = "被重置的默认文案";
restoreSidebarForm2D("mech2d");
console.log(JSON.stringify({ blankErr, restoredBrief: fields.m2dBrief.value }));
""",
    )
    assert res["blankErr"] and "模数 m" in res["blankErr"]
    assert res["restoredBrief"] == "自定义齿轮说明"
