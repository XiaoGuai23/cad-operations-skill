"""Exercise conversion UI states in the assembled Studio page, with no desktop or network."""

from importlib.resources import files
from pathlib import Path
import shutil
import subprocess

import pytest

from cad_skill_core.mcp.studio_ui import render_studio_html


@pytest.fixture
def run_sidebar(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for Studio interaction tests")
    page = render_studio_html(initial_tab="revise")

    def section(start, end):
        i = page.index(start)
        return page[i:page.index(end, i)]

    handlers = "\n".join((
        files("cad_skill_core.web_assets").joinpath("assets/studio/core-utils.js").read_text(encoding="utf8"),
        section("let pendingDwgUploadFile", "async function createStudioCheckpoint"),
        section("const MAX_STUDIO_UPLOAD_BYTES", 'document.getElementById("btnRunSync").onclick'),
    ))
    context = r"""
const assert = require("node:assert/strict");
const calls = [], alerts = [], badges = [], uploads = [];
let downloads = 0;
const row = {}, sidebar = {}, elements = {
  sidebarBody: sidebar, revDwgStatusRow: row, btnProbeDrivers: {},
  driverResults: {appendChild: el => badges.push(el)},
};
const document = {
  getElementById: id => elements[id],
  createElement: () => ({click(){ downloads++; }}),
};
let activeTab = "revise", revState = {entities:[]};
const URL = {createObjectURL: () => "/local", revokeObjectURL(){}};
const authHeaders = () => ({"Content-Type":"application/json",Authorization:"Bearer studio-test"});
const setAlert = (msg, kind) => alerts.push({msg,kind});
const renderEntityList = () => {}, renderRevOpParams = () => {};
let activeBinding = {dxfPath:"part.dxf", sha256:"base"};
const getActiveVersionBinding2D = () => activeBinding;
const dwg = "/api/v1/drivers/dwg-status", install = "/api/v1/drivers/setup-dwg";
const pair = {read:true,write:true};
const none = {read:false,write:false};
const full = {
  bundled:true, ready:true, import_ready:true, export_ready:true,
  can_auto_install:false, active_driver:"libredwg",
  offline_engines:{libredwg:pair,"libredwg-alt":pair,acadsharp:pair},
  available_engines:["libredwg","libredwg-alt","acadsharp"]
};
const missing = {
  bundled:true, ready:false, import_ready:false, export_ready:false, can_auto_install:false,
  offline_engines:{libredwg:none,"libredwg-alt":none,acadsharp:none},
  available_engines:[], hint_zh:"<img src=x onerror=bad()>"
};
const standalone = {...missing, bundled:false, can_auto_install:true};
const response = (body, status=200) => ({ok:status<400, status, json: async()=>body});
let state = full, setup = () => response(full);
let driver = () => response({drivers:{autocad:{status:"not-installed"}}});
let upload = () => response({status:"dwg_converter_unavailable"},422);
let exported = () => response({status:"exported",roundtrip_verified:false,
  artifacts:[{name:"part.dwg",download_url:"/artifact"}]});
async function fetch(url, options={}) {
  assert.equal(options.headers.Authorization, "Bearer studio-test");
  calls.push(url);
  if (url === dwg) return typeof state === "function" ? state() : response(state);
  if (url === install) { assert.equal(options.method,"POST"); return setup(); }
  if (url === "/api/v1/drivers") return driver();
  if (url.includes("/uploads/raw?")) { uploads.push(options.body); return upload(); }
  if (url.endsWith("/export-dwg")) return exported();
  if (url === "/artifact") return {ok:true,blob:async()=>({})};
  throw Error(url);
}
const tick = () => new Promise(resolve=>setImmediate(resolve));
const panel = () => row.innerHTML;
const noInstall = () => assert.doesNotMatch(panel(), /install-dwg|下载并配置|<img/);
"""

    def run(scenario):
        path = tmp_path / "studio-dwg.cjs"
        path.write_text(handlers + context + "\n(async()=>{\n" + scenario +
                        "\n})().catch(err=>{ console.error(err);process.exitCode=1; });", encoding="utf8")
        result = subprocess.run([node, str(path)], capture_output=True, text=True, encoding="utf8", timeout=20)
        assert result.returncode == 0, result.stderr

    return run


def test_ready_and_degraded_bundles_never_offer_install(run_sidebar):
    run_sidebar(r"""
renderReviseSidebar();
assert.doesNotMatch(sidebar.innerHTML,/install-dwg|下载并配置/);
await tick();
assert.deepEqual(calls,[dwg]); // no desktop probe, setup or external URL
assert.match(panel(),/内置/);
assert.match(panel(),/优先.*LibreDWG/);
assert.match(panel(),/自动.*ACadSharp/);
assert.match(panel(),/回读/);
noInstall();
state = {...full,can_auto_install:true,active_driver:"acadsharp",available_engines:["acadsharp"],
  offline_engines:{libredwg:none,"libredwg-alt":none,acadsharp:pair}};
await refreshDwgStatus();
assert.match(panel(),/ACadSharp/);
assert.match(panel(),/修复/);
assert.doesNotMatch(panel(),/优先.*LibreDWG/);
noInstall();
state = {...full,offline_engines:{libredwg:{read:false,write:true},
  "libredwg-alt":{read:true,write:false},acadsharp:none},available_engines:["libredwg","libredwg-alt"]};
await refreshDwgStatus();
assert.match(panel(),/读.*LibreDWG 备用程序/);
assert.match(panel(),/写.*LibreDWG/);
noInstall();
state = {...missing,import_ready:true,offline_engines:{libredwg:{read:true,write:false}}};
await refreshDwgStatus();
assert.match(panel(),/仅可导入/);
noInstall();
state = {...missing,can_auto_install:true,offline_engines:{libredwg:{read:false,write:true}}};
await refreshDwgStatus();
assert.match(panel(),/读取/);
assert.match(panel(),/DXF/);
noInstall();
await installDwgConverterStudio();
assert.ok(calls.every(c=>c===dwg));
""")


def test_failed_probes_stale_responses_and_denied_install_are_safe(run_sidebar):
    run_sidebar(r"""
let finish;
state = () => new Promise(resolve=>{finish=resolve;});
renderReviseSidebar();
noInstall();
driver = async () => { throw Error("desktop unavailable"); };
state = full;
await probeStudioDrivers();
assert.ok(badges.some(b=>b.textContent.includes("LibreDWG")));
finish(response(standalone));
await tick();
assert.match(panel(),/可读写/);
noInstall();
for (const invalid of [
  {...standalone,bundled:undefined}, {...standalone,can_auto_install:false}, {...standalone,ready:"false"},
  () => response(standalone,403), async () => { throw Error("private-path"); }
]) {
  state = invalid;
  await refreshDwgStatus();
  noInstall();
  assert.doesNotMatch(panel(), /private-path/);
  await installDwgConverterStudio();
}
assert.match(panel(),/重新检测/);
assert.ok(!calls.includes(install));
""")


def test_explicit_standalone_setup_only_retries_current_upload(run_sidebar):
    run_sidebar(r"""
state = standalone;
renderReviseSidebar();
await tick();
const file = {name:"<img src=x onerror=bad()>.dwg",size:20};
await loadStudioFile(file);
await tick();
assert.match(panel(),/install-dwg/);
assert.doesNotMatch(panel(),/<img/);
assert.ok(!calls.includes(install));
// The bundle became available after rendering the standalone download option.
state = full;
await installDwgConverterStudio(false);
noInstall();
assert.ok(!calls.includes(install));
assert.match(panel(),/retry-dwg/);
state = standalone;
await refreshDwgStatus();
setup = () => response({...standalone,status:"manual_action_required"});
await installDwgConverterStudio();
assert.equal(uploads.length,1);
assert.notEqual(alerts.at(-1).kind,"ok");
let complete;
setup = () => new Promise(resolve=>{complete=resolve;});
const waiting = installDwgConverterStudio();
await tick();
await installDwgConverterStudio();
assert.equal(calls.filter(c=>c===install).length,2);
upload = () => response({status:"error",detail:"Invalid DXF"},422);
await loadStudioFile({name:"another.dxf",size:21});
state = full;
complete(response(full));
await waiting;
assert.deepEqual(uploads.map(f=>f.name), [file.name,"another.dxf"]);
assert.equal(alerts.at(-1).msg,"Invalid DXF");
noInstall();
""")


def test_checked_setup_resumes_once_and_rejects_unverified_dwg(run_sidebar):
    run_sidebar(r"""
state = standalone;
const file = {name:"齿轮.dwg",size:20};
await loadStudioFile(file);
await tick();
setup = () => { state = full; return response(full); };
upload = () => response({status:"dwg_conversion_failed",detail:"格式错误",
  engine_attempts:[{engine_id:"libredwg",status:"unavailable"},{engine_id:"acadsharp",status:"failed"}]},422);
await installDwgConverterStudio();
assert.deepEqual(uploads,[file,file]);
assert.match(alerts.at(-1).msg,/格式错误/);
assert.match(alerts.at(-1).msg,/已尝试 ACadSharp/);
assert.doesNotMatch(alerts.at(-1).msg,/已尝试 LibreDWG/);
await exportCurrentDrawingAsDwg();
assert.equal(downloads,0);
assert.match(alerts.at(-1).msg,/回读/);
assert.ok(!calls.includes("/artifact"));
""")


def test_manual_retry_and_timeout_preserve_the_original_selection(run_sidebar):
    run_sidebar(r"""
state = missing;
const file = {name:"<img src=x onerror=bad()>.dwg",size:20};
await loadStudioFile(file);
await tick();
noInstall();
assert.doesNotMatch(panel(),/retry-dwg/);
state = async () => { throw new DOMException("private-path","TimeoutError"); };
await refreshDwgStatus();
assert.match(panel(),/未能检测/);
assert.doesNotMatch(panel(),/retry-dwg|private-path/);
state = full;
await refreshDwgStatus();
assert.match(panel(),/retry-dwg/);
assert.match(panel(),/&lt;img/);
noInstall();
upload = () => response({status:"dwg_conversion_failed",detail:"无法读取"},422);
await Promise.all([retryDwgUpload(),retryDwgUpload()]);
assert.deepEqual(uploads,[file,file]);
assert.doesNotMatch(panel(),/retry-dwg/);
assert.ok(!calls.includes(install));
""")


def test_stale_export_and_failed_validation_never_download(run_sidebar):
    run_sidebar(r"""
let resolveExport;
exported = () => new Promise(resolve=>{resolveExport=resolve;});
const late = exportCurrentDrawingAsDwg();
const valid = {status:"exported",roundtrip_verified:true,engine_id:"libredwg",
  readback_engine_id:"acadsharp",fallback_used:true,artifacts:[{name:"part.dwg",download_url:"/artifact"}]};
activeBinding = {dxfPath:"new.dxf",sha256:"another"};
resolveExport(response(valid));
await late;
for (const invalid of [
  {...valid,roundtrip_verified:undefined}, {...valid,roundtrip_verified:"true"},
  {...valid,status:"dwg_conversion_failed"},
  {...valid,artifacts:[{name:"part.dwg",download_url:"https://external.invalid/"}]}
]) {
  exported = () => response(invalid);
  await exportCurrentDrawingAsDwg();
}
assert.equal(downloads,0);
assert.ok(calls.every(c=>c==="/api/v1/tasks/export-dwg"));
exported = () => response(valid);
await exportCurrentDrawingAsDwg();
assert.equal(downloads,1);
assert.match(alerts.at(-1).msg,/LibreDWG 写出.*ACadSharp 回读.*自动切换.*回读校验通过/);
""")
