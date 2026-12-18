"""Integration & evaluation tests for v2.15 Skill Learning Deepening (GPT conversation roadmap):

1. Gap 1 Closed — Promoted experience vault (`regression_vault_dir`) wired into `resize_circle`
   (and all `_atomic_doc_mutation` paths) + portable `ResizedCircleDimensionsSyncedCheck`
   verifying mixed-diameter hole group resizing on reopened DXF (diameter, center, associated
   dimension sync, and untouched holes).
2. Gap 2 Closed — Full scope-correction telemetry (`original_prompt` + `proposed_handles` +
   `confirmed_handles` + `undone`) in `.cad-memory/selection-feedback.jsonl` + `/api/v1/tasks/propose-scope`
   + `/api/v1/selection-feedback` (`mark_undone` rollback) + Studio JS harness verification.
3. Gap 3 & North-Star Closed — Unseen 6-hole flange + deliberate same-diameter distractor hole
   evaluation ('第二张法兰少纠正一次选区': first-try scope accuracy, manual adjustment count,
   collateral edits) + cross-discipline WWTP water-level 2-decimal preference reuse.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.benchmark.learning_eval import (
    build_flange_with_distractor_hole_dxf,
    run_paired_preference_evaluation,
    run_selection_scope_learning_evaluation,
    run_wwtp_preference_cross_drawing_evaluation,
)
from cad_skill_core.benchmark.regression_flywheel import (
    record_regression_case,
    verify_and_promote_regression_case,
)
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.revision.post_verify import verify_revision_post_conditions
from cad_skill_core.revision.scope_learning import read_selection_feedback_ledger
from cad_skill_core.standards.preference_memory import (
    default_preference_memory_path,
    load_preference_store,
)
from cad_skill_core.web_assets import resolve_public_asset_file


def test_resize_circle_loads_promoted_experience_and_verifies_mixed_hole_sync(tmp_path: Path) -> None:
    """Verify `resize_circle` loads promoted experience checks from `.cad-memory/regressions`
    and catches stale mixed-size hole dimensions on reopened DXFs.
    """
    ws = tmp_path / "exp_hole_ws"
    vault = ws / ".cad-memory" / "regressions"
    ws.mkdir(parents=True)

    source = resolve_public_asset_file("flange-redline/flange.dxf")
    assert source is not None
    base_dxf = ws / "flange_base.dxf"
    shutil.copy2(source, base_dxf)

    orig_msp = ezdxf.readfile(base_dxf).modelspace()
    holes = list(orig_msp.query('CIRCLE[layer=="FLANGE_BOLTS"]'))
    handles = [str(h.dxf.handle).upper() for h in holes]
    assert len(handles) == 4

    # Step 1: Resize 1 hole to Ø18 -> produces mixed-diameter [18, 12, 12, 12] baseline
    step1 = execute_nl_region_revision(
        base_dxf,
        ws / "step1_one_hole",
        "把这个孔改为 Ø18",
        confirmed_handles=handles[:1],
    )
    mixed_dxf = ws / "flange_mixed_18_12.dxf"
    shutil.copy2(step1["output_path"], mixed_dxf)

    # Simulate historical bug: all 4 circles resized to Ø16, but only the first hole's dimension updated (other 3 dims left at 12!)
    faulty_dxf = ws / "faulty_stale_dims.dxf"
    faulty_doc = ezdxf.readfile(mixed_dxf)
    first_ctr = holes[0].dxf.center
    for ent in faulty_doc.modelspace():
        eh = str(ent.dxf.handle).upper()
        if eh in set(handles):
            ent.dxf.radius = 8.0  # Ø16 circle geometry
        elif ent.dxftype() == "DIMENSION":
            c = (ent.dxf.defpoint + ent.dxf.defpoint4) / 2
            if first_ctr.isclose(c):
                p1, p4 = ent.dxf.defpoint, ent.dxf.defpoint4
                mx, my = 0.5 * float(p1.x + p4.x), 0.5 * float(p1.y + p4.y)
                scale = 8.0 / 9.0
                ent.dxf.defpoint = (mx + (float(p1.x) - mx) * scale, my + (float(p1.y) - my) * scale, 0.0)
                ent.dxf.defpoint4 = (mx + (float(p4.x) - mx) * scale, my + (float(p4.y) - my) * scale, 0.0)
                ent.render()
    faulty_doc.saveas(faulty_dxf)

    portable_check = [{"check": "resized_circle_dimensions_synced"}]
    bad_ver = verify_revision_post_conditions(mixed_dxf, faulty_dxf, portable_check)
    assert bad_ver["passed"] is False
    assert "DIM#" in bad_ver["items"][0]["detail"]

    # Record & promote the transferable experience on a distinct 6-hole flange
    rec = record_regression_case(
        vault,
        case_id="flange-mixed-hole-resize-dim-sync",
        title="混合孔径整组扩孔时逐孔同步关联标注与孔心核验",
        source_dxf_path=mixed_dxf,
        faulty_dxf_path=faulty_dxf,
        prompt="这四个安装孔都改到 Ø16",
        candidate_handles=handles,
        part_family="flange",
        operation_type="resize_circle",
        transferable_checks=portable_check,
    )
    assert rec["promotion_status"] == "recorded"

    distinct_6hole = build_flange_with_distractor_hole_dxf(
        ws / "distinct_6hole.dxf",
        outer_diameter_mm=172.0,
        bore_diameter_mm=62.0,
        pcd_mm=128.0,
        bolt_count=6,
        hole_diameter_mm=12.0,
    )
    prom = verify_and_promote_regression_case(
        rec["case_dir"],
        transfer_dxf_path=distinct_6hole["dxf_path"],
        transfer_prompt="这六个安装孔都改到 Ø15",
        transfer_candidate_handles=distinct_6hole["bolt_handles"],
    )
    assert prom["promoted"] is True, prom

    # Now execute group resize [18, 12, 12, 12] -> [16, 16, 16, 16]: promoted experience MUST load & pass!
    step2 = execute_nl_region_revision(
        mixed_dxf,
        ws / "step2_group_to_16",
        "这四个安装孔都改到 Ø16",
        confirmed_handles=handles,
        regression_vault_dir=vault,
    )
    assert step2["status"] == "applied"
    assert step2["action"] == "resize_circle"
    assert any(
        it["source_case_id"] == "flange-mixed-hole-resize-dim-sync"
        for it in step2["applied_experience_checks"]
    )
    assert step2["verification"]["passed"] is True

    reopened = ezdxf.readfile(step2["output_path"])
    for hole in holes:
        act = reopened.entitydb[hole.dxf.handle]
        assert act.dxf.center.isclose(hole.dxf.center)
        assert 2.0 * float(act.dxf.radius) == pytest.approx(16.0)
    for dim in reopened.modelspace().query("DIMENSION"):
        assert dim.get_measurement() == pytest.approx(16.0)


def test_selection_feedback_telemetry_undo_rollback_and_propose_scope_api(tmp_path: Path) -> None:
    """Verify HTTP scope proposal, original utterance + proposed/confirmed scope logging, and undo rollback."""
    ws = tmp_path / "studio_scope_ws"
    uploads = ws / "uploads"
    uploads.mkdir(parents=True)

    source = resolve_public_asset_file("flange-redline/flange.dxf")
    assert source is not None
    flange4_path = uploads / "flange4.dxf"
    # A fresh upload gets a new timestamp even when the sample predates retention.
    shutil.copyfile(source, flange4_path)
    holes4 = [str(e.dxf.handle).upper() for e in ezdxf.readfile(flange4_path).modelspace().query('CIRCLE[layer=="FLANGE_BOLTS"]')]

    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        # 1. Before learning: clicking 1 mounting hole with "把安装孔扩到 Ø18" proposes all 4 peer mounting holes
        p1 = client.post(
            "/api/v1/tasks/propose-scope",
            json={
                "dxf_path": str(flange4_path),
                "picked_handles": [holes4[0]],
                "prompt_text": "把安装孔扩到 Ø18",
            },
        )
        assert p1.status_code == 200, p1.text
        prop1 = p1.json()
        assert set(prop1["proposed_handles"]) == set(holes4)

        # 2. User unchecks 3 holes and confirms only 1 hole (one-off decision)
        r1 = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "dxf_path": str(flange4_path),
                "prompt_text": "把安装孔扩到 Ø18",
                "approved_diameter": 18.0,
                "picked_handles": [holes4[0]],
                "proposed_handles": prop1["proposed_handles"],
                "confirmed_handles": [holes4[0]],
                "candidate_handles": [holes4[0]],
            },
        )
        assert r1.status_code == 200, r1.text
        res1 = r1.json()
        sfb1 = res1["selection_feedback"]
        assert sfb1["original_prompt"] == "把安装孔扩到 Ø18"
        assert set(sfb1["proposed_handles"]) == set(holes4)
        assert sfb1["confirmed_handles"] == [holes4[0]]
        assert len(sfb1["removed_handles"]) == 3
        assert sfb1["manual_adjustment_count"] == 3
        assert sfb1["decision_scope"] == "single_drawing"
        assert sfb1["undone"] is False
        # One-off deselection must NOT create project preference or store Ø18!
        assert not default_preference_memory_path(ws).exists()

        # 3. User clicks Undo -> marks `undone=True` in selection-feedback.jsonl
        u1 = client.post(
            "/api/v1/selection-feedback",
            json={"action": "mark_undone", "feedback_id": sfb1["feedback_id"]},
        )
        assert u1.status_code == 200
        assert u1.json()["undone"] is True
        ledger_rows = read_selection_feedback_ledger(ws / ".cad-memory" / "selection-feedback.jsonl")
        assert ledger_rows[-1]["undone"] is True

        # 4. User explicitly teaches "以后我点一个孔就只改一个，这次把这个孔改到 Ø18"
        r2 = client.post(
            "/api/v1/tasks/revise-nl",
            json={
                "dxf_path": str(flange4_path),
                "prompt_text": "以后我点一个孔就只改一个，这次把这个孔改到 Ø18",
                "approved_diameter": 18.0,
                "picked_handles": [holes4[0]],
                "proposed_handles": [holes4[0]],
                "confirmed_handles": [holes4[0]],
                "candidate_handles": [holes4[0]],
            },
        )
        assert r2.status_code == 200, r2.text
        res2 = r2.json()
        assert res2["selection_feedback"]["decision_scope"] == "project"
        store = load_preference_store(default_preference_memory_path(ws))
        assert any(
            e.key == "hole_revision_scope" and e.value == "picked_only" and e.status == "confirmed"
            for e in store.entries
        )
        assert not any("18" in json.dumps(e.value, ensure_ascii=False) for e in store.entries)

        # 5. Unseen 6-hole flange + distractor hole via HTTP `/api/v1/tasks/propose-scope` -> first preview proposes ONLY 1 hole!
        flange6 = build_flange_with_distractor_hole_dxf(
            uploads / "unseen_6hole.dxf",
            outer_diameter_mm=168.0,
            bore_diameter_mm=60.0,
            pcd_mm=124.0,
            bolt_count=6,
            hole_diameter_mm=12.0,
            distractor_radius_mm=42.0,
        )
        p2 = client.post(
            "/api/v1/tasks/propose-scope",
            json={
                "dxf_path": flange6["dxf_path"],
                "picked_handles": [flange6["bolt_handles"][1]],
                "prompt_text": "把安装孔改到 Ø16",
            },
        )
        assert p2.status_code == 200
        prop2 = p2.json()
        assert prop2["proposed_handles"] == [flange6["bolt_handles"][1]]
        assert prop2["scope_source"] == "project_preference:picked_only"
        assert flange6["distractor_handle"] in prop2["distractor_hole_handles"]
    finally:
        app.state.job_manager.shutdown()


def test_studio_js_generalized_hole_scope_and_undo_feedback_hook(tmp_path: Path) -> None:
    """Execute Studio inline JS in Node VM to verify generalized 6-hole + distractor detection,
    original prompt preservation, and Undo -> `/api/v1/selection-feedback` hook.
    """
    node_bin = shutil.which("node")
    if not node_bin:
        for cand in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
            if cand.is_file():
                node_bin = str(cand)
                break
    if not node_bin:
        pytest.skip("node binary not available")

    app = create_mcp_http_app(tmp_path / "js_ws")
    client = TestClient(app)
    try:
        studio_html = client.get("/studio").text
    finally:
        app.state.job_manager.shutdown()

    m = re.search(r"<script>([\s\S]*?)</script>", studio_html)
    assert m is not None
    js_file = tmp_path / "studio.js"
    js_file.write_text(m.group(1), encoding="utf-8")

    harness = tmp_path / "harness.js"
    harness.write_text(
        r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");

function makeEl(id = "") {
  const classes = new Set();
  return {
    id,
    style: { display: id === "vp2d" ? "block" : "none" },
    dataset: {},
    innerHTML: "",
    textContent: "",
    value: "",
    checked: true,
    disabled: false,
    width: 800,
    height: 600,
    children: [],
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, f) => { if (f === undefined) f = !classes.has(c); if (f) classes.add(c); else classes.delete(c); return !!f; },
      contains: c => classes.has(c),
    },
    addEventListener: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }),
    getContext: () => new Proxy({}, { get: () => () => ({ width: 20, addColorStop: () => {} }) }),
    appendChild: function(ch) { this.children.push(ch); return ch; },
    append: function(...chs) { this.children.push(...chs); },
    replaceChildren: function(...chs) { this.children = [...chs]; },
    querySelector: () => makeEl("q"),
    querySelectorAll: () => [],
  };
}
const els = new Map();
function getEl(id) {
  if (!els.has(id)) {
    const e = makeEl(id);
    els.set(id, e);
    e.parentElement = Object.assign(makeEl(id + "_parent"), { style: { display: "block" } });
  }
  return els.get(id);
}

const fetchCalls = [];
const sixHoleScene = {
  dxf_path: "/ws/unseen_6hole.dxf",
  sha256: "abc123",
  bounds_mm: [-90, -90, 90, 90],
  layers: [{ name: "OUTLINE", color: "#fff" }, { name: "CENTER", color: "#f00" }],
  primitives: [
    { k: "circle", h: "OD", l: "OUTLINE", d: [0, 0, 84] },
    { k: "circle", h: "ID", l: "OUTLINE", d: [0, 0, 30] },
    { k: "circle", h: "PC", l: "CENTER", d: [0, 0, 62] },
    { k: "circle", h: "B1", l: "OUTLINE", d: [62, 0, 6] },
    { k: "circle", h: "B2", l: "OUTLINE", d: [31, 53.69, 6] },
    { k: "circle", h: "B3", l: "OUTLINE", d: [-31, 53.69, 6] },
    { k: "circle", h: "B4", l: "OUTLINE", d: [-62, 0, 6] },
    { k: "circle", h: "B5", l: "OUTLINE", d: [-31, -53.69, 6] },
    { k: "circle", h: "B6", l: "OUTLINE", d: [31, -53.69, 6] },
    { k: "circle", h: "DISTRACTOR", l: "OUTLINE", d: [40, 0, 6] }
  ]
};

const sandbox = {
  console,
  sixHoleScene,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  URLSearchParams,
  window: { location: { search: "", pathname: "/studio" }, devicePixelRatio: 1, addEventListener: () => {} },
  navigator: { clipboard: { writeText: () => {} } },
  fetch: async (url, opts) => {
    const body = opts?.body ? JSON.parse(opts.body) : null;
    fetchCalls.push({ url, body });
    if (url === "/api/v1/tasks/propose-scope") {
      return { ok: true, json: async () => ({ proposed_handles: ["B1"] }) };
    }
    if (url === "/api/v1/tasks/revise-nl") {
      return {
        ok: true,
        json: async () => ({
          mode: "revision",
          action: "resize_circle",
          task_id: "nlrev-001",
          output_path: "/ws/revised.dxf",
          scene: { ...sixHoleScene, dxf_path: "/ws/revised.dxf", sha256: "def456" },
          selection_feedback: { feedback_id: "sfb-test-001" },
          artifacts: []
        })
      };
    }
    return { ok: true, json: async () => ({ tool_count: 30, drivers: {} }) };
  },
  document: {
    getElementById: id => getEl(id),
    createElement: tag => makeEl(tag),
    addEventListener: () => {},
    querySelectorAll: () => [],
  },
};
vm.createContext(sandbox);
vm.runInContext(code + `
globalThis.__run = async () => {
  initVersionStack2D(sixHoleScene.dxf_path, sixHoleScene, "abc123", "v0");
  cadScene = sixHoleScene;
  const peers = flangeHoles(["B1"]).map(p => p.h);
  if (peers.length !== 6 || peers.includes("DISTRACTOR")) {
    throw new Error("Distractor not excluded or 6 bolts not found: " + JSON.stringify(peers));
  }
  activeMarquee2D = { wx0: 55, wy0: -8, wx1: 69, wy1: 8, handles: ["B1"] };
  const intercepted = await previewFlangeScope("把安装孔改到 Ø16");
  if (!intercepted || holeScope.selected.size !== 1 || !holeScope.selected.has("B1")) {
    throw new Error("Learned picked_only scope did not highlight single hole B1 on first preview!");
  }
  document.getElementById("scopeApply").onclick();
  await new Promise(r => setTimeout(r, 0));
};
`, sandbox);

(async () => {
  // Replace sandbox setTimeout with real microtask-friendly timer for async await
  sandbox.setTimeout = setTimeout;
  await sandbox.__run();
  await new Promise(r => setTimeout(r, 20));
  const revCall = fetchCalls.find(c => c.url === "/api/v1/tasks/revise-nl");
  if (!revCall || revCall.body.prompt_text !== "把安装孔改到 Ø16" || revCall.body.approved_diameter !== 16) {
    throw new Error("Original prompt_text or approved_diameter lost: " + JSON.stringify(revCall));
  }
  // Undo → redo must keep the edit recorded as accepted: no rejection signal yet.
  getEl("btnUndo2D").onclick();
  getEl("btnRedo2D").onclick();
  getEl("btnUndo2D").onclick();
  await new Promise(r => setTimeout(r, 10));
  if (fetchCalls.some(c => c.url === "/api/v1/selection-feedback")) {
    throw new Error("Undo/redo must not mark the edit undone before the branch is discarded");
  }
  // A new edit after undo discards the undone branch -> mark_undone for the abandoned revision.
  sandbox.pushVersionNode2D("/ws/other.dxf", { ...sixHoleScene, dxf_path: "/ws/other.dxf", sha256: "zzz" }, null, "next");
  await new Promise(r => setTimeout(r, 10));
  const undoCall = fetchCalls.find(c => c.url === "/api/v1/selection-feedback");
  if (!undoCall || undoCall.body.action !== "mark_undone" || undoCall.body.feedback_id !== "sfb-test-001") {
    throw new Error("Discarding the undone branch did not fire mark_undone feedback hook: " + JSON.stringify(undoCall));
  }
  console.log("STUDIO_SCOPE_AND_UNDO_OK");
})().catch(err => { console.error(err); process.exit(1); });
""",
        encoding="utf-8",
    )
    proc = subprocess.run([node_bin, str(harness), str(js_file)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "STUDIO_SCOPE_AND_UNDO_OK" in proc.stdout


def test_unseen_6hole_distractor_scope_benchmark_and_wwtp_cross_drawing_eval(tmp_path: Path) -> None:
    """Run out-of-sample selection-scope & WWTP water-level precision evaluations on reopened DXFs."""
    # 1. Existing 4-case paired flange callout/leader evaluation still passes (4 -> 0 corrections)
    paired_rep = run_paired_preference_evaluation(tmp_path / "paired_callout")
    assert paired_rep["passed"] is True
    assert paired_rep["corrections_without_memory"] == 4
    assert paired_rep["corrections_with_memory"] == 0

    # 2. Unseen 6-hole flange + same-diameter distractor hole + unseen 8-hole follow-up evaluation
    scope_rep = run_selection_scope_learning_evaluation(tmp_path / "scope_eval")
    assert scope_rep["passed"] is True, scope_rep
    assert scope_rep["one_off_deselection_isolated"] is True
    assert scope_rep["no_specific_diameter_leaked"] is True
    assert scope_rep["memory_on"]["first_try_scope_accuracy"] == 1.0
    assert scope_rep["memory_on"]["manual_selection_adjustments"] == 0
    assert scope_rep["memory_on"]["unselected_collateral_edits"] == 0
    assert scope_rep["manual_adjustments_saved"] == 12  # 5 on 6-hole + 7 on 8-hole saved!
    assert all(s["distractor_excluded"] for s in scope_rep["scenarios"])

    # 3. Cross-discipline WWTP water-level decimal precision reuse without tank-level carry-over
    wwtp_rep = run_wwtp_preference_cross_drawing_evaluation(tmp_path / "wwtp_eval")
    assert wwtp_rep["passed"] is True, wwtp_rep
    assert wwtp_rep["format_mismatches_without_memory"] > 0
    assert wwtp_rep["format_mismatches_with_memory"] == 0
    assert wwtp_rep["single_sheet_3dec_honored"] is True
    assert wwtp_rep["geometry_elevations_exact"] is True
    assert wwtp_rep["memory_unpolluted_by_exception"] is True
