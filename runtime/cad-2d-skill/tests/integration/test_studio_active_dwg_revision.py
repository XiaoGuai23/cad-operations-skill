"""Exercise Studio's active DXF selection through its actual revision and export handlers."""

import shutil
import subprocess

from cad_skill_core.mcp.studio_ui import render_studio_html


def test_current_dwg_tracks_formal_revision_undo_redo_and_checkpoint_rollback(tmp_path):
    html = render_studio_html()

    def section(start, end):
        return html[html.index(start):html.index(end, html.index(start))]

    handlers = "\n".join([
        section("function selectRevisedDrawing2D", "function findClickedPinIndex2D"),
        section("async function exportCurrentDrawingAsDwg", "function renderEntityList"),
        section("async function executeRevision", "async function showBeforeAfterDiff"),
    ])
    script = tmp_path / "active-dwg.cjs"
    script.write_text(
        """
const assert = require("node:assert/strict");
const elements = new Map();
function el(id) {
  if (!elements.has(id)) elements.set(id, {style:{}, replaceChildren(){}, value:""});
  return elements.get(id);
}
let downloads = 0;
global.document = { getElementById:el, createElement:()=>({click(){downloads++;}}) };
el("revOpKind").value = "delete_entities";
el("ro_target").value = "AF";
let activeTab = "revise", lastTaskData = null, lastNlDiffPair = null;
let currentAcceptance2D, highlightedHandle, highlightedHandleSet, savedRegionPins2D;
let currentVectorDiff2D, vectorDiffActive2D, legacyAuditIssues2D;
let versionStack2D = [], versionCursor2D = -1;
let cadScene = {sha256:"base", dxf_path:"base.dxf"};
const baseEntities = [{handle:"AF"}];
let revState = {dxfPath:"base.dxf", units:"mm", sha256:"base", entities:baseEntities};
const exported = [], restored = [];
let allowRollback = false;
let displayedArtifacts = [];
function renderArtifactBar2D(arts){displayedArtifacts = arts;}
function authHeaders(){return {};}
function renderReviseSidebar(){} function renderLayerPanel(){} function draw2DScene(){}
function syncVersionButtons2D(){} function setAlert(){} function clearProcess(){}
function closePromptPill2D(){} function renderPinChipsBar2D(){} function fit2DCamera(){}
function resizeCanvases(){} function showBeforeAfterDiff(){}
function response(body, ok=true){return {ok,json:async()=>body};}
async function fetch(url, opts={}) {
  const body = opts.body && JSON.parse(opts.body);
  if (url === "/download") return {ok:true,blob:async()=>new Blob(["dwg"])};
  if (url.endsWith("/export-dwg")) {
    assert.equal(body.expected_sha256, revState.sha256);
    exported.push(body.dxf_path);
    return response({status:"exported",roundtrip_verified:true,artifacts:[{name:"rev.dwg",download_url:"/download"}]});
  }
  if (url.endsWith("/revise")) return response({
    task_id:"v1", artifacts:[{name:"drawing.dxf",path:"v1.dxf",sha256:"rev"}],
    scene:{sha256:"rev",dxf_path:"v1.dxf"}, inventory:{sha256:"rev",units:"mm",entities:[]},
  });
  if (url.endsWith("/diff")) return response({});
  if (url.endsWith("/checkpoints")) {
    assert.equal(body.action, "list");
    return response({checkpoints:[
      {checkpoint_id:"unrelated", source_dxf_path:"other.dxf"},
      {checkpoint_id:"cp", source_dxf_path:"base.dxf"}
    ]});
  }
  if (url.endsWith("/revise-ir")) {
    restored.push(body.dxf_path);
    assert.equal(body.rollback_checkpoint_id, "cp");
    return response({task_id:"v2", output_path:"v2.dxf", restored_dxf_path:"v2.dxf", restored_sha256:"base",
                     artifacts:[],
                     scene:{dxf_path:"v2.dxf",sha256:"base"},
                     inventory:{sha256:"base",units:"mm",entities:baseEntities}}, allowRollback);
  }
  throw Error(url);
}
"""
        + handlers
        + """
(async()=>{
  initVersionStack2D("base.dxf",cadScene,"base","v0",[]);
  await executeRevision(false);
  assert.equal(revState.sha256,"rev");
  await exportCurrentDrawingAsDwg();
  applyVersionNode2D(0);
  await exportCurrentDrawingAsDwg();
  assert.deepEqual(revState.entities,baseEntities);
  applyVersionNode2D(1);
  await exportCurrentDrawingAsDwg();
  assert.deepEqual(revState.entities,[]);
  await rollbackLatestStudioCheckpoint(); // Backend declined. Keep the edited version.
  await exportCurrentDrawingAsDwg();
  allowRollback = true;
  await rollbackLatestStudioCheckpoint();
  await exportCurrentDrawingAsDwg();
  assert.deepEqual(exported,["v1.dxf","base.dxf","v1.dxf","v1.dxf","v2.dxf"]);
  assert.deepEqual(restored,["v1.dxf","v1.dxf"]);
  assert.deepEqual(revState.entities,baseEntities);
  assert.equal(revState.sha256,"base");
  assert.equal(versionStack2D.length,3);
  assert.deepEqual(displayedArtifacts,[]);
  assert.equal(downloads,5);
})().catch(err=>{console.error(err);process.exitCode=1;});
""",
        encoding="utf-8",
    )
    node = shutil.which("node")
    assert node, "node is required for Studio JS regression tests"
    subprocess.run([node, str(script)], check=True, capture_output=True, text=True)
