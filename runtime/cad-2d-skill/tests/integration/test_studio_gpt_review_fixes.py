"""Regression tests for GPT's Studio review findings (state binding, concurrency, scale sync, replay labels, and UX)."""

from __future__ import annotations

import hashlib
from importlib.resources import files
import json
from pathlib import Path
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.mcp.http_app import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import build_studio_csp_header, render_studio_html

CORE_UTILS_JS = (
    files("cad_skill_core.web_assets").joinpath("assets/studio/core-utils.js").read_text(encoding="utf-8")
)


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for Studio JS regression tests")
    return node


def _section(html: str, start: str, end: str) -> str:
    i = html.index(start)
    j = html.index(end, i)
    return html[i:j]


def _run_node(tmp_path: Path, js_body: str, name: str = "case.mjs") -> dict:
    script = tmp_path / name
    script.write_text(js_body, encoding="utf-8")
    proc = subprocess.run([_node(), str(script)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    return json.loads(lines[-1])


def test_export_dxf_endpoint_enforces_sha256_and_sandbox(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.dxf"
    doc_out = ezdxf.new("R2010")
    doc_out.saveas(outside)

    app = create_mcp_http_app(workspace_root=ws, retention_days=0)
    try:
        client = TestClient(app)

        up_dir = ws / "uploads"
        up_dir.mkdir(parents=True, exist_ok=True)
        inside = up_dir / "sample_part.dxf"
        doc = ezdxf.new("R2010")
        doc.modelspace().add_circle((20, 30), radius=10)
        doc.saveas(inside)
        sha = hashlib.sha256(inside.read_bytes()).hexdigest()

        ok_resp = client.post(
            "/api/v1/tasks/export-dxf",
            json={"dxf_path": str(inside), "expected_sha256": sha, "output_filename": "法兰-v0"},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.headers["X-CAD-SHA256"] == sha
        assert ok_resp.content == inside.read_bytes()

        stale_resp = client.post(
            "/api/v1/tasks/export-dxf",
            json={"dxf_path": str(inside), "expected_sha256": "0" * 64},
        )
        assert stale_resp.status_code == 409

        blocked_resp = client.post(
            "/api/v1/tasks/export-dxf",
            json={"dxf_path": str(outside)},
        )
        assert blocked_resp.status_code == 403

        missing_resp = client.post(
            "/api/v1/tasks/export-dxf",
            json={"dxf_path": str(up_dir / "missing_inside.dxf")},
        )
        assert missing_resp.status_code == 404
    finally:
        app.state.job_manager.shutdown(wait=False)


def test_unified_acceptance_drops_stale_cross_drawing_and_version_switch_responses(tmp_path: Path) -> None:
    html = render_studio_html()
    csp = build_studio_csp_header(html)
    assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]

    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + r"""
const els = new Map();
function makeEl(id) {
  return {
    id,
    value: id === "selAcceptanceTier" ? "light" : "",
    textContent: "",
    innerHTML: "",
    className: "",
    title: "",
    dataset: {},
    children: [],
    style: { display: "none" },
    classList: { toggle() {}, add() {}, remove() {} },
    appendChild(c) { this.children.push(c); },
    replaceChildren() { this.children = []; },
    addEventListener() {},
  };
}
function getEl(id) {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
}
global.document = { getElementById: getEl, createElement: tag => makeEl(tag) };
"""
        + "\n".join(
            [
                _section(html, "function syncVersionButtons2D()", "function findClickedPinIndex2D("),
                _section(html, "function renderAcceptancePanel2D(acc)", "// ===================== Industrial Crease-Edge 3D Viewer"),
            ]
        )
        + r"""
let activeTab = "revise", lastTaskData = null, lastNlDiffPair = null;
let cadScene = null, revState = { dxfPath: null, sha256: null, entities: [] };
let versionStack2D = [], versionCursor2D = -1;
let currentVectorDiff2D = null, vectorDiffActive2D = false, legacyAuditIssues2D = [];
let currentAcceptance2D = null, highlightedHandle = null, highlightedHandleSet = null;
function authHeaders() { return {}; }
function setAlert() {}
function renderReviseSidebar() {}
function renderLayerPanel() {}
function draw2DScene() {}
function closePromptPill2D() {}
function resizeCanvases() {}
function exportCurrentDrawingAsDwg() {}

let pendingAcceptanceResolvers = [];
global.fetch = (url, opts = {}) => {
  if (url === "/api/v1/tasks/acceptance") {
    const body = JSON.parse(opts.body);
    return new Promise(resolve => {
      pendingAcceptanceResolvers.push({ body, resolve });
    });
  }
  return Promise.resolve({ ok: true, json: async () => ({}), text: async () => "{}" });
};

(async () => {
  // 1. Load Drawing A and start acceptance (in-flight)
  cadScene = { dxf_path: "/ws/partA.dxf", sha256: "aaa111" };
  revState = { dxfPath: "/ws/partA.dxf", originalFilename: "partA.dxf", sha256: "aaa111", entities: [] };
  initVersionStack2D("/ws/partA.dxf", cadScene, "aaa111", "v0 导入");
  const pAccA = runStudioUnifiedAcceptance("light");

  // 2. User switches to Drawing B BEFORE A's acceptance finishes
  cadScene = { dxf_path: "/ws/partB.dxf", sha256: "bbb222" };
  revState = { dxfPath: "/ws/partB.dxf", originalFilename: "partB.dxf", sha256: "bbb222", entities: [] };
  initVersionStack2D("/ws/partB.dxf", cadScene, "bbb222", "v0 导入");

  // 3. Drawing A's acceptance resolves late as "passed" -> MUST NOT pop up on B!
  pendingAcceptanceResolvers[0].resolve({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({
      status: "passed",
      tier: "light",
      target_dxf: { path: "/ws/partA.dxf", sha256: "aaa111" },
      summary: { passed_count: 5, failed_count: 0, pending_confirmation_count: 0 },
      checks: []
    })
  });
  await pAccA;
  const stalePanelHidden = getEl("acceptancePanel2D").style.display === "none";
  const bBadgeBefore = getEl("activeAcceptanceBadge2D").textContent;
  const bFileBadge = getEl("activeFileBadge2D").textContent;

  // 4. Run acceptance on B v0 -> opens with B's filename, version, and tier
  const pAccB0 = runStudioUnifiedAcceptance("delivery");
  pendingAcceptanceResolvers[1].resolve({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({
      status: "passed",
      tier: "delivery",
      target_dxf: { path: "/ws/partB.dxf", sha256: "bbb222" },
      summary: { passed_count: 6, failed_count: 0, pending_confirmation_count: 0 },
      checks: []
    })
  });
  await pAccB0;
  const titleB0 = getEl("acceptanceTitle2D").textContent;
  const bodyB0 = getEl("acceptanceBody2D").innerHTML;
  const topBadgeB0 = getEl("activeAcceptanceBadge2D").textContent;

  // 5. Push edited version v1 on B -> acceptance panel closes and status resets to 待核验
  const sceneB1 = { dxf_path: "/ws/partB_v1.dxf", sha256: "bbb333" };
  cadScene = sceneB1;
  revState = { ...revState, dxfPath: "/ws/partB_v1.dxf", sha256: "bbb333" };
  pushVersionNode2D("/ws/partB_v1.dxf", sceneB1, null, "改图", { artifacts: [] });
  const panelClosedOnNewVer = getEl("acceptancePanel2D").style.display === "none";
  const topBadgeB1 = getEl("activeAcceptanceBadge2D").textContent;

  // Clicking #btnUnifiedAcceptance2D on v1 must trigger a new request for v1 (not reuse v0's report!)
  getEl("btnUnifiedAcceptance2D").onclick();
  const requestedV1Path = pendingAcceptanceResolvers[2]?.body?.dxf_path;

  // Switching back to v0 restores v0's cached delivery acceptance badge!
  applyVersionNode2D(0);
  const restoredBadgeV0 = getEl("activeAcceptanceBadge2D").textContent;

  console.log(JSON.stringify({
    stalePanelHidden,
    bBadgeBefore,
    bFileBadge,
    titleB0,
    bodyHasMeta: bodyB0.includes("partB.dxf") && bodyB0.includes("v0 导入") && bodyB0.includes("delivery"),
    topBadgeB0,
    panelClosedOnNewVer,
    topBadgeB1,
    requestedV1Path,
    restoredBadgeV0,
  }));
})();
""",
    )
    assert res["stalePanelHidden"] is True
    assert res["bBadgeBefore"] == "🛡️ 验收: 待核验"
    assert "partB.dxf" in res["bFileBadge"]
    assert "partB.dxf" in res["titleB0"] and "v0 导入" in res["titleB0"] and "delivery" in res["titleB0"]
    assert res["bodyHasMeta"] is True
    assert "通过" in res["topBadgeB0"]
    assert res["panelClosedOnNewVer"] is True
    assert res["topBadgeB1"] == "🛡️ 验收: 待核验"
    assert res["requestedV1Path"] == "/ws/partB_v1.dxf"
    assert "通过" in res["restoredBadgeV0"]


def test_concurrent_file_open_last_selected_wins_and_corrupt_brief_shows_retry_card(tmp_path: Path) -> None:
    html = render_studio_html()
    upload_fn = _section(html, "const MAX_STUDIO_UPLOAD_BYTES", 'document.getElementById("btnRunSync").onclick')
    version_fn = _section(html, "function syncVersionButtons2D()", "function findClickedPinIndex2D(")
    res = _run_node(
        tmp_path,
        "\n".join([CORE_UTILS_JS, version_fn, upload_fn])
        + r"""
const els = new Map();
function makeEl(id) {
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    dataset: {},
    children: [],
    style: { display: "none" },
    classList: { remove() {}, add() {}, toggle() {} },
    appendChild(c) { this.children.push(c); },
    replaceChildren() { this.children = []; },
  };
}
function getEl(id) {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
}
global.document = { getElementById: getEl, createElement: tag => makeEl(tag) };

let alerts = [], activeTab = "mech2d", uploadMode = "dxf";
let revState = {}, cadScene = null, lastTaskData = null, lastNlDiffPair = null;
let versionStack2D = [], versionCursor2D = -1, currentVectorDiff2D = null, vectorDiffActive2D = false;
let savedRegionPins2D = [], editingPinIndex2D = null, highlightedHandle = null, highlightedHandleSet = null;
let legacyAuditIssues2D = [], hiddenLayers = new Set(), savedStageStateBeforeEnv = null, currentAcceptance2D = null;
let pendingDwgUploadFile = null, dwgConverterStatus = { ready: true };
function setAlert(msg, kind) { alerts.push({ msg, kind }); }
function authHeaders() { return {}; }
function clearProcess() {}
function renderPinChipsBar2D() {}
function closePromptPill2D() {}
function renderLayerPanel() {}
function resizeCanvases() {}
function fit2DCamera() {}
function renderReviseSidebar() {}
function switchTab(t) { activeTab = t; }
function exportCurrentDrawingAsDwg() {}

const uploadResolvers = {};
global.fetch = (url, opts = {}) => {
  if (url.startsWith("/api/v1/uploads/raw?filename=")) {
    const fn = decodeURIComponent(url.split("filename=")[1]);
    return new Promise(resolve => { uploadResolvers[fn] = resolve; });
  }
  if (url === "/api/v1/tasks/compile") {
    return Promise.resolve({
      ok: false,
      status: 400,
      text: async () => JSON.stringify({ error: "损坏的 DOCX 压缩包：无法读取 word/document.xml" })
    });
  }
  return Promise.resolve({ ok: true, status: 200, text: async () => "{}" });
};

(async () => {
  // 1. Concurrent open: start slow A.dxf, then immediately start fast B.dxf
  const pA = loadStudioFile({ name: "slow_A.dxf", size: 512 });
  const pB = loadStudioFile({ name: "fast_B.dxf", size: 512 });

  // B finishes first
  uploadResolvers["fast_B.dxf"]({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({
      status: "uploaded",
      uploaded_path: "/ws/fast_B.dxf",
      scene: { dxf_path: "/ws/fast_B.dxf", sha256: "sha_B", primitives: [] },
      inventory: { sha256: "sha_B", units: "mm", entities: [{ handle: "HB" }] },
    })
  });
  await pB;

  // Slow A finishes AFTER B -> must NOT overwrite B!
  uploadResolvers["slow_A.dxf"]({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({
      status: "uploaded",
      uploaded_path: "/ws/slow_A.dxf",
      scene: { dxf_path: "/ws/slow_A.dxf", sha256: "sha_A", primitives: [] },
      inventory: { sha256: "sha_A", units: "mm", entities: [{ handle: "HA" }] },
    })
  });
  await pA;

  const activeAfterRace = {
    dxfPath: revState.dxfPath,
    sha256: revState.sha256,
    badge: getEl("activeFileBadge2D").textContent,
    stackLen: versionStack2D.length,
  };

  // 2. Corrupt brief (.docx): upload succeeds (200), /api/v1/tasks/compile fails (400)
  uploadMode = "doc";
  const pDoc = loadStudioFile({ name: "corrupt_brief.docx", size: 1024 });
  uploadResolvers["corrupt_brief.docx"]({
    ok: true,
    status: 200,
    text: async () => JSON.stringify({ status: "uploaded", uploaded_path: "/ws/corrupt_brief.docx" })
  });
  await pDoc;

  const errCard = getEl("briefUploadStatus2D");
  console.log(JSON.stringify({
    activeAfterRace,
    errCardDisplay: errCard.style.display,
    errCardHtml: errCard.innerHTML,
    lastAlert: alerts[alerts.length - 1],
  }));
})();
""",
    )
    assert res["activeAfterRace"]["dxfPath"] == "/ws/fast_B.dxf"
    assert res["activeAfterRace"]["sha256"] == "sha_B"
    assert "fast_B.dxf" in res["activeAfterRace"]["badge"]
    assert res["activeAfterRace"]["stackLen"] == 1
    assert res["errCardDisplay"] == "block"
    assert "corrupt_brief.docx" in res["errCardHtml"]
    assert "项目书解析失败" in res["errCardHtml"]
    assert "word/document.xml" in res["errCardHtml"]
    assert 'data-action="trigger-upload"' in res["errCardHtml"]
    assert res["lastAlert"]["kind"] == "error"
    assert "正在安全上传" not in res["lastAlert"]["msg"]


def test_legacy_clean_syncs_cleaned_artifact_and_late_diff_is_dropped(tmp_path: Path) -> None:
    html = render_studio_html()
    version_fn = _section(html, "function syncVersionButtons2D()", "function findClickedPinIndex2D(")
    clean_fn = _section(
        html,
        'document.getElementById("btnLegacyClean2D").onclick',
        "function renderAcceptancePanel2D",
    )
    quick_diff_fn = _section(
        html,
        'document.getElementById("btnQuickDiff2D").onclick',
        'document.getElementById("pillSubmit2D").onclick',
    )
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + r"""
const els = new Map();
function makeEl(id) {
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    dataset: {},
    children: [],
    style: { display: "none" },
    classList: { toggle() {}, add() {}, remove() {} },
    appendChild(c) { this.children.push(c); },
    replaceChildren() { this.children = []; },
  };
}
function getEl(id) {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
}
global.document = { getElementById: getEl, createElement: tag => makeEl(tag) };
"""
        + "\n".join([version_fn, clean_fn, quick_diff_fn])
        + r"""

let activeTab = "revise", lastTaskData = null, lastNlDiffPair = null;
let cadScene = { dxf_path: "/ws/dirty.dxf", sha256: "sha_dirty" };
let revState = { dxfPath: "/ws/dirty.dxf", originalFilename: "dirty.dxf", sha256: "sha_dirty", entities: [{ handle: "10" }] };
let versionStack2D = [], versionCursor2D = -1, currentVectorDiff2D = null, vectorDiffActive2D = false;
let legacyAuditIssues2D = [], currentAcceptance2D = null;
let highlightedHandle = null, highlightedHandleSet = null;
let diffShownCount = 0;

function authHeaders() { return {}; }
function setAlert() {}
function renderLayerPanel() {}
function draw2DScene() {}
function renderReviseSidebar() {}
function closePromptPill2D() {}
function resizeCanvases() {}
function exportCurrentDrawingAsDwg() {}
async function showBeforeAfterDiff() { diffShownCount++; getEl("vpDiff").style.display = "block"; }

let diffResolver = null;
global.fetch = (url, opts = {}) => {
  if (url === "/api/v1/tasks/legacy-audit") {
    return Promise.resolve({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        task_id: "legclean-001",
        output_path: "/ws/tasks/legclean-001/output/cleaned.dxf",
        after_sha256: "sha_cleaned_999",
        before_health_score: 68,
        after_health_score: 96,
        after_grade: "A",
        scene: { dxf_path: "/ws/tasks/legclean-001/output/cleaned.dxf", sha256: "sha_cleaned_999" },
        inventory: { sha256: "sha_cleaned_999", units: "mm", entities: [] },
        artifacts: [{
          name: "cleaned.dxf",
          path: "/ws/tasks/legclean-001/output/cleaned.dxf",
          size: 4096,
          sha256: "sha_cleaned_999",
          download_url: "/api/v1/tasks/legclean-001/artifacts/cleaned.dxf"
        }]
      })
    });
  }
  if (url === "/api/v1/tasks/diff") {
    return new Promise(resolve => { diffResolver = resolve; });
  }
  return Promise.resolve({ ok: true, status: 200, text: async () => "{}" });
};

(async () => {
  initVersionStack2D("/ws/dirty.dxf", cadScene, "sha_dirty", "v0 导入");
  await getEl("btnLegacyClean2D").onclick();
  const afterCleanChipSha = getEl("artifactBar").children[0]?.dataset?.sha256;
  const afterCleanTopDlSha = getEl("btnDownloadActiveDxf2D").dataset.sha256;

  // Start quick diff on v1, then switch to another drawing before diff returns
  const pDiff = getEl("btnQuickDiff2D").onclick();
  const otherScene = { dxf_path: "/ws/other.dxf", sha256: "sha_other" };
  cadScene = otherScene;
  revState = { dxfPath: "/ws/other.dxf", originalFilename: "other.dxf", sha256: "sha_other", entities: [] };
  initVersionStack2D("/ws/other.dxf", otherScene, "sha_other", "v0 导入");

  diffResolver({ ok: true, status: 200, json: async () => ({ artifacts: [] }) });
  await pDiff;

  console.log(JSON.stringify({
    afterCleanChipSha,
    afterCleanTopDlSha,
    diffShownCount,
    vpDiffDisplay: getEl("vpDiff").style.display,
  }));
})();
""",
    )
    assert res["afterCleanChipSha"] == "sha_cleaned_999"
    assert res["afterCleanTopDlSha"] == "sha_cleaned_999"
    assert res["diffShownCount"] == 0
    assert res["vpDiffDisplay"] == "none"


def test_wwtp_scale_auto_syncs_title_and_blocks_contradictory_dual_scale(tmp_path: Path) -> None:
    html = render_studio_html()
    form_fn = _section(html, "function numField(id)", "function applyBridgePreset(")
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + "\n"
        + form_fn
        + r"""
const els = new Map();
function makeEl(id, val = "") {
  const classes = new Set();
  return {
    id,
    value: val,
    checked: true,
    innerHTML: "",
    textContent: "",
    style: { display: "none" },
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      has(c) { return classes.has(c); }
    },
    _classes: classes,
    focus() {},
  };
}
els.set("envTitle", makeEl("envTitle", "2.5×10⁴ m³/d 城镇污水处理厂水力及污泥流程高程图"));
els.set("envCap", makeEl("envCap", "2.5"));
els.set("envProc", makeEl("envProc", "AAO"));
els.set("envOutWl", makeEl("envOutWl", "1.85"));
els.set("envFlood", makeEl("envFlood", "1.45"));
els.set("envScaleConflictBox", makeEl("envScaleConflictBox", ""));
global.document = { getElementById: id => els.get(id) || null };
let activeTab = "envsci", pavLayers = [], alerts = [];
function setAlert(msg, kind) { alerts.push({ msg, kind }); }

// 1. Changing #envCap from 2.5 -> 5 auto-updates #envTitle!
els.get("envCap").value = "5";
onEnvCapInput2D();
const syncedTitle = els.get("envTitle").value;
const payload5 = buildGeneratePayload();

// 2. User manually edits #envTitle to conflicting 2.5×10⁴ m³/d while #envCap is 5
els.get("envTitle").value = "2.5×10⁴ m³/d 城镇污水处理厂水力高程图";
onEnvTitleInput2D();
const conflictHighlighted = els.get("envTitle")._classes.has("input-conflict") && els.get("envCap")._classes.has("input-conflict");
const conflictBoxHtml = els.get("envScaleConflictBox").innerHTML;
let blockedErr = "";
try {
  buildGeneratePayload();
} catch (e) {
  blockedErr = e.message;
}

// 3. One-click sync resolves conflict
syncEnvTitleScale2D();
const resolvedPayload = buildGeneratePayload();

console.log(JSON.stringify({
  syncedTitle,
  payload5Cap: payload5.spec.capacity_m3_d,
  payload5Title: payload5.spec.title,
  conflictHighlighted,
  conflictBoxShowsBoth: conflictBoxHtml.includes("25000") && conflictBoxHtml.includes("50000"),
  blockedErr,
  resolvedCap: resolvedPayload.spec.capacity_m3_d,
  resolvedTitle: resolvedPayload.spec.title,
}));
""",
    )
    assert res["syncedTitle"].startswith("5×10⁴ m³/d")
    assert res["payload5Cap"] == 50000
    assert res["payload5Title"].startswith("5×10⁴ m³/d")
    assert res["conflictHighlighted"] is True
    assert res["conflictBoxShowsBoth"] is True
    assert "25000" in res["blockedErr"] and "50000" in res["blockedErr"]
    assert res["resolvedCap"] == 50000
    assert res["resolvedTitle"].startswith("5×10⁴ m³/d")


def test_stream_process_labels_and_mode_footer_and_entity_search_focus(tmp_path: Path) -> None:
    html = render_studio_html()
    proc_fn = _section(html, "// ===================== Drafting Process:", "async function runLiveDrawInCad")
    rev_fn = _section(html, "let revEntitySearch2D", "function renderRevOpParams()")
    footer_fn = _section(html, "function syncActionFooterForMode2D()", "// ===================== Async Jobs Queue Drawer")
    res = _run_node(
        tmp_path,
        CORE_UTILS_JS
        + r"""
const els = new Map();
function makeEl(id) {
  return {
    id,
    value: "",
    checked: true,
    disabled: false,
    textContent: "",
    innerHTML: "",
    className: "",
    title: "",
    dataset: {},
    children: [],
    style: { display: "none" },
    classList: { toggle() {}, add() {}, remove() {} },
    appendChild(c) { this.children.push(c); },
    replaceChildren() { this.children = []; },
    querySelectorAll() { return []; },
    querySelector() { return null; },
  };
}
function getEl(id) {
  if (!els.has(id)) els.set(id, makeEl(id));
  return els.get(id);
}
global.document = {
  getElementById: getEl,
  createElement: tag => makeEl(tag),
  querySelectorAll: () => [],
};
"""
        + "\n".join([proc_fn, rev_fn, footer_fn])
        + r"""

let activeTab = "envsci", cadScene = null, hiddenLayers = new Set();
let procJournal = null, procChecks = null, procSceneRef = null;
let procHandleStage = new Map(), procStageIndexById = new Map();
let procStep = -1, procTimer = null, procShowChecks = true, procLive = false;
let procFocusMarkerId = null, procTaskId = null;
let camScale = 1.0, camPanX = 0, camPanY = 0;
let highlightedHandle = null, highlightedHandleSet = null;
let measure2D = { mode: null };
function clampCamScale2D(s) { return s; }
function resizeCanvases() {}
function fit2DCamera() {}
function draw2DScene() {}
function setAlert() {}
function closeEnvSamplePreview() {}
function renderSidebar() {}
function renderReviseSidebar() {}
function ensureReviseInventorySynced2D() {}
function renderRevOpParams() {}
function getActiveVersionBinding2D() { return { dxfPath: revState.dxfPath, sha256: revState.sha256, diffPair: null }; }
getEl("canvas2d").width = 800;
getEl("canvas2d").height = 600;
global.window = { devicePixelRatio: 1 };

// 1. Stream phases: pre-stage -> inferred replay -> live stage
procLive = true;
procJournal = { schema: "live", stages: [], inferred: false, streamMode: "generating" };
syncProcessUI();
const tagGenerating = getEl("procTag").textContent;

handleStreamStage({
  id: "s0", index: 0, key: "frame", title: "图框与标题栏", group: "sheet",
  live: false, replay: true, inferred: true, entity_count: 12,
  sheet_bounds: [0, 0, 420, 297], layers: ["FRAME"], primitives: [{ k: "seg", h: "A1", d: [0, 0, 100, 0] }]
});
const tagInferredReplay = getEl("procTag").textContent;
const basisInferred = getEl("procBasis").innerHTML;

procSceneRef = null;
procJournal = { schema: "live", stages: [], inferred: false, streamMode: "generating" };
handleStreamStage({
  id: "s0", index: 0, key: "bus", title: "高压母线", group: "hv",
  live: true, replay: false, inferred: false, entity_count: 4,
  sheet_bounds: [0, 0, 420, 297], layers: ["BUS"], primitives: [{ k: "seg", h: "B1", d: [10, 10, 90, 10] }]
});
const tagTrueLive = getEl("procTag").textContent;

// 2. Mode-specific footer buttons
let revState = { dxfPath: null, sha256: null, entities: [] };
switchTab("envsci");
const envAsyncDisplay = getEl("btnRunAsync").style.display;
const envSyncDisplay = getEl("btnRunSync").style.display;

switchTab("revise");
const revGenRowDisplay = getEl("actionRow").style.display;
const revDedicatedRowDisplay = getEl("reviseActionRow").style.display;
const revApplyDisabledBeforeLoad = getEl("btnFooterRevApply").disabled;
revState = {
  dxfPath: "/ws/big.dxf",
  sha256: "sha_big",
  entities: Array.from({ length: 250 }, (_, idx) => ({
    handle: `E${idx + 1}`,
    type: idx % 2 === 0 ? "CIRCLE" : "LINE",
    layer: idx === 249 ? "TARGET_HOLE" : "OUTLINE",
    geometry: { center: [320, 210], radius: 9 }
  }))
};
syncActionFooterForMode2D();
const revApplyDisabledAfterLoad = getEl("btnFooterRevApply").disabled;

// 3. Large entity list: 120 / 250 count, load more, search, and click-to-focus camera
getEl("revTypeFilter").value = "ALL";
renderEntityList();
const initialCountText = getEl("revEntityCountInfo").textContent;
const initialRows = getEl("revEntityList").children.length; // 120 rows + 1 load-more wrapper

revEntityLimit2D += 120;
renderEntityList();
const afterMoreCountText = getEl("revEntityCountInfo").textContent;

getEl("revEntitySearch").value = "#E250";
revEntityLimit2D = 120;
renderEntityList();
const searchCountText = getEl("revEntityCountInfo").textContent;
const matchedRow = getEl("revEntityList").children[0];
matchedRow.onclick();
const centeredScreenX = camPanX + 320 * camScale;
const centeredScreenY = camPanY - 210 * camScale;

console.log(JSON.stringify({
  tagGenerating,
  tagInferredReplay,
  basisHasInferred: basisInferred.includes("按图层重建"),
  tagTrueLive,
  envAsyncDisplay,
  envSyncDisplay,
  revGenRowDisplay,
  revDedicatedRowDisplay,
  revApplyDisabledBeforeLoad,
  revApplyDisabledAfterLoad,
  initialCountText,
  initialRows,
  afterMoreCountText,
  searchCountText,
  selectedHandle: revState.selectedEntity?.handle,
  centeredScreenX: Math.round(centeredScreenX),
  centeredScreenY: Math.round(centeredScreenY),
}));
""",
    )
    assert res["tagGenerating"] == "⏳ 正在生成"
    assert res["tagInferredReplay"] == "成图回放 · 按图层重建"
    assert res["basisHasInferred"] is True
    assert res["tagTrueLive"] == "● 实时绘制"
    assert res["envAsyncDisplay"] == "none"
    assert res["envSyncDisplay"] == "inline-block"
    assert res["revGenRowDisplay"] == "none"
    assert res["revDedicatedRowDisplay"] == "flex"
    assert res["revApplyDisabledBeforeLoad"] is True
    assert res["revApplyDisabledAfterLoad"] is False
    assert "已列出 120 / 250" in res["initialCountText"]
    assert res["initialRows"] == 121
    assert "已列出 240 / 250" in res["afterMoreCountText"]
    assert "已列出 1 / 1" in res["searchCountText"]
    assert res["selectedHandle"] == "E250"
    assert res["centeredScreenX"] == 400
    assert res["centeredScreenY"] == 300
