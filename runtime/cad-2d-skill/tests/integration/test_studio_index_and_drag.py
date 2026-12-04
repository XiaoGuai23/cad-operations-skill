"""Verify spatial queries and the actual canvas dimension-drag request end to end."""

import base64
import json
import shutil
import subprocess
from importlib.resources import files
from pathlib import Path

import ezdxf
import pytest
from fastapi.testclient import TestClient

from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.studio_ui import render_studio_html


def test_spatial_queries_preserve_stacking_order_and_crossing_entities(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Studio interaction requires Node.js")
    html = render_studio_html()
    js = html[html.index("function createSceneIndex("):html.index("const sceneIndexes")]
    harness = tmp_path / "index.cjs"
    harness.write_text(js + """
const assert = require('node:assert/strict');
const items = Array.from({length:100000}, (_,i) => ({k:"seg",d:[i%400,i/400|0,i%400+0.2,(i/400|0)+0.1]}));
items.push({k:"seg",d:[-4,10,405,10]}, {k:"arc",d:[12,11,3,0,60]},
           {k:"poly",pts:[[10,9],[11,15]]});
const query = createSceneIndex(items);
const hits = query(11,10,12,11);
assert.ok(hits.length < 10);
assert.deepEqual(hits.slice(-3), items.slice(-3));
assert.ok(hits.includes(items[4011]));
assert.deepEqual(query(-10000,-10000,-9000,-9000), []);
assert.equal(query(-100,-100,1000,1000).length,items.length);
""", encoding="utf-8")
    subprocess.run([node, str(harness)], check=True)


def test_canvas_dimension_drag_moves_only_dimension_line(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Studio interaction requires Node.js")
    src = tmp_path / "part.dxf"
    doc = ezdxf.new("R2010", setup=True)
    doc.units = 4
    dim = doc.modelspace().add_linear_dim(base=(0,10), p1=(0,0), p2=(30,0))
    dim.render()
    handle = dim.dimension.dxf.handle
    doc.saveas(src)
    app = create_mcp_http_app(tmp_path / "ws")
    try:
        client = TestClient(app)
        upload = client.post("/api/v1/uploads", json={
            "filename": src.name, "content_base64": base64.b64encode(src.read_bytes()).decode()
        })
        upload.raise_for_status()
        scene = upload.json()["scene"]
        html = render_studio_html()
        js = html[html.index("function installDimensionDrag("):html.index('const cv2d = document.getElementById("canvas2d");')]
        runner = tmp_path / "grip.cjs"
        harness = """
const window = {addEventListener(name, cb){this[name]=cb;}};
const canvas = {...window, getBoundingClientRect(){return {left:0, top:0,right:500,bottom:300};}};
const document = {getElementById(){return {};}};
const camPanX=10, camPanY=100, camScale=2, spaceHeld2D=false, holeScope=null;
function hitTestPoint2D(){return HANDLE;}
function authHeaders(){return {};}
function setAlert(){}
async function fetch(url,opts) {process.stdout.write(opts.body);return {ok:false,json:async()=>({})};}
installDimensionDrag(canvas);
canvas.mousedown({altKey:true,button:0,clientX:30,clientY:80,stopImmediatePropagation(){},preventDefault(){}});
window.mouseup({button:0,clientX:30,clientY:50});
"""
        runner.write_text("const cadScene=" + json.dumps(scene) + ";\n" + js
                          + harness.replace("HANDLE", json.dumps(handle)), encoding="utf-8")
        payload = json.loads(subprocess.check_output([node, str(runner)]))
        res = client.post("/api/v1/tasks/revise", json=payload)
        assert res.status_code == 200, res.text
        updated = ezdxf.readfile(res.json()["revision_result"]["output_path"]).entitydb[handle]
        assert updated.dxf.defpoint.y == pytest.approx(25)
        assert updated.get_measurement() == pytest.approx(30)
        assert ezdxf.readfile(Path(scene["dxf_path"])).entitydb[handle].dxf.defpoint.y == pytest.approx(10)
    finally:
        app.state.job_manager.shutdown()


_DRAG_HARNESS = r"""
const assert = require("node:assert/strict");
let cadScene = {dxf_path:"/x.dxf", sha256:"abc", units:4, entities_meta:{
  L:{t:"DIMENSION", desc:"尺寸标注「30.00」"},
  R:{t:"DIMENSION", desc:"尺寸标注「R5.00」"},
  A:{t:"DIMENSION", desc:"尺寸标注「30.00」", dimtype:2},
  M:{t:"DIMENSION", desc:"尺寸标注「30.00」", dimtype:128},
  I:{t:"INSERT", desc:"INSERT"}}};
const listeners = {};
const window = {addEventListener(name, cb){listeners[name]=cb;}};
const canvas = {addEventListener(name, cb){listeners["canvas:"+name]=cb;},
  getBoundingClientRect(){return {left:0, top:0, right:500, bottom:300};}};
const readoutEl = {textContent:""};
const document = {getElementById(){return readoutEl;}};
const camPanX=10, camPanY=100, camScale=2, spaceHeld2D=false, holeScope=null;
let HIT = null;
function hitTestPoint2D(){return HIT;}
function authHeaders(){return {};}
const alerts = [];
function setAlert(msg, kind){alerts.push([msg, kind]);}
let fetches = 0, respond = null;
async function fetch(url, opts){fetches++; return respond();}
function selectRevisedDrawing2D(){}
function renderArtifactBar2D(){}
function renderLayerPanel(){}
function draw2DScene(){}
const revState = {};
process.on("unhandledRejection", err => { console.error("UNHANDLED", err); process.exit(3); });
installDimensionDrag(canvas);
function down(handle) {
  HIT = handle;
  const ev = {altKey:true, button:0, clientX:30, clientY:80, stopped:false, prevented:false,
    stopImmediatePropagation(){this.stopped=true;}, preventDefault(){this.prevented=true;}};
  listeners["canvas:mousedown"](ev);
  return ev;
}
const up = () => listeners.mouseup({button:0, clientX:30, clientY:50});
const tick = () => new Promise(r => setTimeout(r, 0));
"""


def _run_drag(tmp_path, name, body):
    node = shutil.which("node")
    if not node:
        pytest.skip("Studio interaction requires Node.js")
    module = files("cad_skill_core.web_assets").joinpath("assets/studio/dimension-drag.js").read_text(encoding="utf-8")
    assert module in render_studio_html()
    runner = tmp_path / name
    runner.write_text(module + _DRAG_HARNESS + "(async () => {\n" + body + "\n})();\n", encoding="utf-8")
    subprocess.run([node, str(runner)], check=True)


def test_dimension_drag_only_intercepts_draggable_dimensions(tmp_path):
    _run_drag(tmp_path, "intercept.cjs", r"""
for (const handle of [null, "I"]) {           // empty space or a block: let the click through
  const ev = down(handle);
  assert.equal(ev.stopped, false); assert.equal(ev.prevented, false);
}
assert.deepEqual(alerts, []);
let ev = down("R");                             // radial: explain, never send
assert.equal(ev.stopped, false);
assert.match(alerts.pop()[0], /半径尺寸不支持拖动.*线性或对齐/);
up(); await tick();
ev = down("A");                                 // explicit angular dimtype from metadata
assert.match(alerts.pop()[0], /角度尺寸不支持拖动/);
up(); await tick();
ev = down("M");                                 // manually positioned text flag (128)
assert.match(alerts.pop()[0], /手动定位/);
up(); await tick();
assert.equal(fetches, 0);
assert.equal(dimensionKind2D({t:"DIMENSION", desc:"尺寸标注「Ø10.00」"}), "diameter");
assert.equal(dimensionKind2D({t:"DIMENSION", desc:"尺寸标注「%%c10」"}), "diameter");
assert.equal(dimensionKind2D({t:"DIMENSION", desc:"尺寸标注「45°」"}), "angular");
assert.equal(dimensionKind2D({t:"DIMENSION", dimtype:33}), "aligned");
assert.equal(dimensionKind2D({t:"DIMENSION", desc:"尺寸标注「30.00」"}), "unknown");
ev = down("L");                                 // linear: intercepted and dragged
assert.equal(ev.stopped, true); assert.equal(ev.prevented, true);
assert.match(readoutEl.textContent, /松开鼠标放置尺寸线/);
""")


def test_dimension_drag_reports_saving_and_non_json_errors(tmp_path):
    _run_drag(tmp_path, "errors.cjs", r"""
let release;
respond = () => new Promise(r => { release = r; });
down("L"); up(); await tick();
assert.equal(fetches, 1);
assert.match(readoutEl.textContent, /正在保存尺寸线 #L/);
let ev = down("L");                             // second drag while saving: say so
assert.equal(ev.stopped, true);
assert.match(alerts.pop()[0], /正在保存…/);
up(); await tick();
assert.equal(fetches, 1);
release({ok:false, status:500, text:async () =>
  "<html><head><style>h1{}</style></head><body><h1>Internal Server Error</h1></body></html>"});
await tick(); await tick();
let [msg, kind] = alerts.pop();
assert.equal(kind, "error");
assert.equal(msg, "尺寸线保存失败（HTTP 500）：Internal Server Error");
assert.equal(readoutEl.textContent, "");
respond = async () => ({ok:false, status:409, text:async () => JSON.stringify({detail:"baseline changed"})});
down("L"); up(); await tick(); await tick();
assert.equal(alerts.pop()[0], "尺寸线保存失败（HTTP 409）：baseline changed");
respond = async () => ({ok:true, status:200, text:async () => "<html>proxy</html>"});
down("L"); up(); await tick(); await tick();
assert.match(alerts.pop()[0], /无法解析/);
respond = async () => { throw new TypeError("Failed to fetch"); };
down("L"); up(); await tick(); await tick();
assert.equal(alerts.pop()[0], "Failed to fetch");
respond = async () => ({ok:true, status:200, text:async () => JSON.stringify({
  revision_result:{output_path:"/y.dxf"}, scene:{}, inventory:{}, artifacts:[]})});
down("L"); up(); await tick(); await tick();
assert.deepEqual(alerts.pop(), ["尺寸线已移至新位置，可撤销或下载修改后的图纸。", "ok"]);
assert.equal(fetches, 5);
""")
