"""Integration & VM verification for multi-part hole-group attribution (`v2.16`).

Verifies the multi-part target requested in the GPT review:
1. Two 4-hole flanges on the same sheet sharing the exact same `FLANGE_BOLTS` layer:
   - Clicking the left flange (either one hole or the flange's outer contour) and saying
     '这组孔改到 Ø18' produces ONLY the left flange's 4 holes in BOTH Studio's candidate
     checkboxes (`#scopeChoices`) and backend `propose-scope` / `revise-nl` on first preview.
   - Reopening the saved DXF confirms the left 4 holes and their 4 `DIMENSION`s measure `18.0 mm`
     with zero center drift, while the right 4 holes and their 4 `DIMENSION`s remain `12.0 mm`.
2. Swapping left/right positions and rotating both flanges (`+37°` and `-22.5°`):
   - Repeating on either rotated flange still isolates ONLY that flange's 4 holes on first preview
     and updates only its holes and dimensions on disk.
3. Anti-bias learning safety:
   - Removing cross-part holes is categorized as `cross_part_attribution_fix` and never teaches
     a 'prefer left side' or `picked_only` habit into `.cad-memory/project-preferences.json`.
"""

from __future__ import annotations

import json
from math import hypot
from pathlib import Path
import re
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.benchmark.learning_eval import (
    build_dual_flange_sheet_dxf,
    run_multipart_hole_attribution_evaluation,
)
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.cad_scene import extract_dxf_vector_scene


def test_multipart_dual_flange_swap_rotation_and_anti_bias_eval(tmp_path: Path) -> None:
    """Verify reopened DXF hole diameters, hole centers, and dimensions across standard, swapped+rotated, and shared-plate sheets."""
    rep = run_multipart_hole_attribution_evaluation(tmp_path / "multipart_eval")
    assert rep["passed"] is True, rep
    assert rep["total_manual_adjustments"] == 0
    assert rep["shared_baseplate_pure_arrangement_ok"] is True
    assert rep["cross_part_anti_bias_ok"] is True


def test_studio_js_and_http_shared_hole_group_on_dual_and_swapped_rotated_flanges(tmp_path: Path) -> None:
    """Verify Studio canvas (`flangeHoles` + `previewFlangeScope`) and FastAPI backend share the exact 4-hole group
    on both standard left/right dual flanges and swapped+rotated dual flanges, then reopen saved DXFs to measure."""
    node_bin = shutil.which("node")
    if not node_bin:
        for cand in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
            if cand.is_file():
                node_bin = str(cand)
                break
    if not node_bin:
        pytest.skip("node binary not available")

    ws = tmp_path / "studio_dual_ws"
    uploads = ws / "uploads"
    uploads.mkdir(parents=True)

    std_sheet = build_dual_flange_sheet_dxf(
        uploads / "dual_std.dxf",
        flange_a_center_mm=(-110.0, 0.0),
        flange_a_rotation_deg=0.0,
        flange_b_center_mm=(110.0, 0.0),
        flange_b_rotation_deg=0.0,
    )
    swap_sheet = build_dual_flange_sheet_dxf(
        uploads / "dual_swap_rot.dxf",
        flange_a_center_mm=(125.0, 18.0),
        flange_a_rotation_deg=37.0,
        flange_b_center_mm=(-125.0, -18.0),
        flange_b_rotation_deg=-22.5,
    )

    std_scene = extract_dxf_vector_scene(std_sheet["dxf_path"])
    swap_scene = extract_dxf_vector_scene(swap_sheet["dxf_path"])

    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        studio_html = client.get("/studio").text

        # Pre-fetch real `/api/v1/tasks/propose-scope` responses from the FastAPI backend so Node VM tests real server payloads
        prop_std_hole = client.post(
            "/api/v1/tasks/propose-scope",
            json={
                "dxf_path": std_sheet["dxf_path"],
                "picked_handles": [std_sheet["flange_a"]["bolt_handles"][0]],
                "prompt_text": "这组孔改到 Ø18",
            },
        ).json()
        prop_swap_contour = client.post(
            "/api/v1/tasks/propose-scope",
            json={
                "dxf_path": swap_sheet["dxf_path"],
                "picked_handles": [swap_sheet["flange_a"]["outer_handle"]],
                "prompt_text": "这组孔改到 Ø18",
            },
        ).json()
        assert set(prop_std_hole["candidate_group_handles"]) == set(std_sheet["flange_a"]["bolt_handles"])
        assert set(prop_swap_contour["candidate_group_handles"]) == set(swap_sheet["flange_a"]["bolt_handles"])

        m = re.search(r"<script>([\s\S]*?)</script>", studio_html)
        assert m is not None
        js_file = tmp_path / "studio.js"
        js_file.write_text(m.group(1), encoding="utf-8")

        fixture_json = tmp_path / "fixtures.json"
        fixture_json.write_text(
            json.dumps(
                {
                    "std_scene": std_scene,
                    "swap_scene": swap_scene,
                    "std_sheet": std_sheet,
                    "swap_sheet": swap_sheet,
                    "prop_std_hole": prop_std_hole,
                    "prop_swap_contour": prop_swap_contour,
                }
            ),
            encoding="utf-8",
        )

        harness = tmp_path / "harness_dual.js"
        harness.write_text(
            r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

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
    width: 900,
    height: 640,
    children: [],
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, f) => { if (f === undefined) f = !classes.has(c); if (f) classes.add(c); else classes.delete(c); return !!f; },
      contains: c => classes.has(c),
    },
    addEventListener: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 900, height: 640 }),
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

const revisePayloads = [];
const sandbox = {
  console,
  fx,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  URLSearchParams,
  window: { location: { search: "", pathname: "/studio" }, devicePixelRatio: 1, addEventListener: () => {} },
  navigator: { clipboard: { writeText: () => {} } },
  fetch: async (url, opts) => {
    const body = opts?.body ? JSON.parse(opts.body) : null;
    if (url === "/api/v1/tasks/propose-scope") {
      if (body.dxf_path === fx.std_sheet.dxf_path) {
        return { ok: true, json: async () => fx.prop_std_hole };
      }
      return { ok: true, json: async () => fx.prop_swap_contour };
    }
    if (url === "/api/v1/tasks/revise-nl") {
      revisePayloads.push(body);
      return {
        ok: true,
        json: async () => ({
          mode: "revision",
          action: "resize_circle",
          task_id: "nlrev-dual",
          output_path: body.dxf_path,
          scene: cadScene,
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
globalThis.__verifyDualStudio = async () => {
  // 1) Standard dual-flange sheet: click 1 hole on Left flange -> candidate list & preview must ONLY have Left 4 holes (never 8!)
  cadScene = fx.std_scene;
  const offlineLeft = flangeHoles([fx.std_sheet.flange_a.bolt_handles[0]]).map(p => p.h);
  if (offlineLeft.length !== 4 || offlineLeft.some(h => fx.std_sheet.flange_b.bolt_handles.includes(h))) {
    throw new Error("Offline flangeHoles leaked right flange holes: " + JSON.stringify(offlineLeft));
  }

  activeMarquee2D = { wx0: -75, wy0: -10, wx1: -60, wy1: 10, handles: [fx.std_sheet.flange_a.bolt_handles[0]] };
  const ok1 = await previewFlangeScope("这组孔改到 Ø18");
  const choiceCount1 = document.getElementById("scopeChoices").children.length;
  if (!ok1 || choiceCount1 !== 4 || holeScope.holes.length !== 4 || holeScope.selected.size !== 4) {
    throw new Error("First preview did not isolate 4 left holes: choices=" + choiceCount1 + " selected=" + holeScope?.selected?.size);
  }
  for (const rh of fx.std_sheet.flange_b.bolt_handles) {
    if (holeScope.selected.has(rh) || holeScope.holes.some(p => p.h === rh)) {
      throw new Error("Right flange hole leaked into preview: " + rh);
    }
  }
  document.getElementById("scopeApply").onclick();
  await new Promise(r => setTimeout(r, 0));

  // 2) Swapped + rotated (+37°) dual-flange sheet: click outer contour of Flange A (now on right, rotated 37°) -> ONLY its 4 rotated holes!
  cadScene = fx.swap_scene;
  activeMarquee2D = { wx0: 60, wy0: -50, wx1: 190, wy1: 80, handles: [fx.swap_sheet.flange_a.outer_handle] };
  const ok2 = await previewFlangeScope("这组孔改到 Ø18");
  const choiceCount2 = document.getElementById("scopeChoices").children.length;
  if (!ok2 || choiceCount2 !== 4 || holeScope.selected.size !== 4) {
    throw new Error("Swapped+rotated contour preview failed: choices=" + choiceCount2);
  }
  document.getElementById("scopeApply").onclick();
  await new Promise(r => setTimeout(r, 0));
};
`, sandbox);

(async () => {
  sandbox.setTimeout = setTimeout;
  await sandbox.__verifyDualStudio();
  await new Promise(r => setTimeout(r, 20));
  console.log(JSON.stringify(revisePayloads));
})().catch(err => { console.error(err); process.exit(1); });
""",
            encoding="utf-8",
        )

        proc = subprocess.run(
            [node_bin, str(harness), str(js_file), str(fixture_json)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        sent_payloads = json.loads(proc.stdout.strip().splitlines()[-1])
        assert len(sent_payloads) == 2

        # Execute both Studio-produced payloads against the real FastAPI `/api/v1/tasks/revise-nl` endpoint and reopen DXFs!
        for payload, sheet in zip(sent_payloads, (std_sheet, swap_sheet), strict=True):
            r = client.post("/api/v1/tasks/revise-nl", json=payload)
            assert r.status_code == 200, r.text
            res = r.json()
            reopened = ezdxf.readfile(res["output_path"])

            for hh in sheet["flange_a"]["bolt_handles"]:
                ent = reopened.entitydb[hh]
                cx_exp, cy_exp = sheet["flange_a"]["bolt_centers_mm"][hh]
                assert 2.0 * float(ent.dxf.radius) == pytest.approx(18.0)
                assert hypot(float(ent.dxf.center.x) - cx_exp, float(ent.dxf.center.y) - cy_exp) < 1e-4
            for dh in sheet["flange_a"]["dim_handles"]:
                assert float(reopened.entitydb[dh].get_measurement()) == pytest.approx(18.0)

            for hh in sheet["flange_b"]["bolt_handles"]:
                ent = reopened.entitydb[hh]
                cx_exp, cy_exp = sheet["flange_b"]["bolt_centers_mm"][hh]
                assert 2.0 * float(ent.dxf.radius) == pytest.approx(12.0)
                assert hypot(float(ent.dxf.center.x) - cx_exp, float(ent.dxf.center.y) - cy_exp) < 1e-4
            for dh in sheet["flange_b"]["dim_handles"]:
                assert float(reopened.entitydb[dh].get_measurement()) == pytest.approx(12.0)
    finally:
        app.state.job_manager.shutdown()
