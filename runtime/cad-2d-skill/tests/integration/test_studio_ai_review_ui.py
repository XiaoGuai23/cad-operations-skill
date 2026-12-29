"""Studio AI uses the normal revision preview and a separately confirmed commit."""
from pathlib import Path
import shutil
import subprocess

import pytest

from cad_skill_core.mcp.studio_ui import render_studio_html


def test_ai_review_modes_and_scope(tmp_path: Path):
    html = render_studio_html(initial_tab="revise")
    assert 'id="studioAiOpen"' in html and 'id="aiRevisionEntry"' in html
    assert 'id="aiSecret" type="password" autocomplete="off"' in html
    assert "if (activeDryRunPreview2D.snapshot?.aiReview) return;" in html
    assert "/* AI_REVISION_JS */" not in html
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    module = html.split("// Model output is a proposal only.", 1)[1].split("\n", 1)[1].split("    })();", 1)[0]
    assert not any(token in module for token in ("localStorage", "sessionStorage", "innerHTML", "eval("))
    runner = tmp_path / "test.cjs"
    runner.write_text(r"""
const assert = require('node:assert/strict');
const items = {};
const get = id => items[id] ??= {
  dataset:{}, value:"", setAttribute(){}, showModal(){}, scrollIntoView(){},
  addEventListener(type, cb){this["on"+type]=cb}, close(){this.onclose()},
  replaceChildren(...children){this.children=children}
};
const document = {getElementById:get, createElement:()=>({})};
const window = {location:{origin:"http://127.0.0.1:12345"}};
const sha = "a".repeat(64), cadScene = {sha256:sha}, activeTab = "revise";
const revState = {boxSelectedHandles:["5A"],sha256:sha,dxfPath:"private.dxf",units:"mm",entities:[{text:"PRIVATE"}]};
const plan = {baseline_sha256:sha, operations:[{op:"resize_hole",new_diameter:20,handles:["5A"]}]};
const authHeaders=()=>({}), readJsonSafe=async r=>r.data, isPaperSpaceLayoutActive2D=()=>false;
const _freezePayloadSnapshot2D = structuredClone, invalidateDryRunIfMutated2D=()=>{}, setAlert=()=>{};
const requests = [], applied = [];
let confirm, poll, payload;
const setTimeout=fn=>{poll=fn}, clearTimeout=()=>{poll=null};
function openDryRunPreview2D(diff, text, fn, snapshot) {confirm=()=>fn(snapshot)}
function executeRevision(dryRun,snap) {applied.push([dryRun,snap])}
async function fetch(url, opts) {
  requests.push([url, opts.body && JSON.parse(opts.body)]);
  return {ok:true,data:payload};
}
""" + module + r"""
    })();
(async () => {
  get("studioParameterDrawer").hidden=true;
  get("studioAiOpen").onclick();
  get("aiInstruction").value="resize hole to 20";
  get("aiIndependent").onclick();
  get("aiModel").value="custom";
  get("aiProvider").value="openai";
  get("aiSecret").value="test-only";
  payload = {plan};
  await get("aiGenerate").onclick();
  assert.equal(get("aiSecret").value,"");
  assert.equal(requests[0][0],"/api/studio/ai/plan");
  assert.equal(requests[0][1].api_key,"test-only");
  assert.doesNotMatch(JSON.stringify(requests[0]),/PRIVATE|private\.dxf/);
  assert.equal(get("aiResult").hidden,false);
  assert.match(get("aiOperations").children[0].textContent,/20/);
  payload = {status:"simulated",baseline_sha256:sha};
  await get("aiPreview").onclick();
  assert.equal(confirm,undefined);
  payload.preview_vector_diff={summary:{total_changed:1},preview_after_primitives:[{}]};
  await get("aiPreview").onclick();
  assert.equal(applied.length,0);
  assert.equal(requests.at(-1)[0],"/api/v1/tasks/revise-ir");
  assert.equal(requests.at(-1)[1].dry_run,true);
  assert.deepEqual(requests.at(-1)[1].authorized_handles,["5A"]);
  revState.boxSelectedHandles=["6B"]; confirm(); assert.equal(applied.length,0);
  revState.boxSelectedHandles=["5A"]; revState.sha256="b".repeat(64); confirm(); assert.equal(applied.length,0);
  revState.sha256=sha;
  get("studioAiOpen").onclick(); get("aiCodex").onclick();
  payload={task_id:"task1",prompt:"test",status:"pending"};
  await get("aiGenerate").onclick();
  assert.match(get("aiTaskText").value,/cad_studio_submit_plan/);
  assert.match(get("aiTaskText").value,/\/api\/studio\/ai\/mcp/);
  payload={status:"ready",plan};
  await poll();
  assert.equal(requests.at(-1)[0],"/api/studio/ai/tasks/task1");
  assert.equal(get("aiResult").hidden,false);
  get("aiPaste").value=JSON.stringify(plan);
  await get("aiImport").onclick();
  assert.equal(requests.at(-1)[0],"/api/studio/ai/validate");
  payload={status:"simulated",baseline_sha256:sha,preview_vector_diff:{summary:{total_changed:1},preview_after_primitives:[{}]}};
  await get("aiPreview").onclick();
  assert.equal(applied.length,0);
  confirm();
  assert.equal(applied.length,1);
  assert.equal(applied[0][1].body.dry_run,false);
  assert.equal(applied[0][1].aiReview,true);
  assert.deepEqual(applied[0][1].body.ir,plan);
  assert.doesNotMatch(JSON.stringify(requests.slice(1)),/test-only/);
})().catch(err=>{console.error(err); process.exitCode=1});
""",encoding="utf-8")
    proc = subprocess.run([node, str(runner)], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
