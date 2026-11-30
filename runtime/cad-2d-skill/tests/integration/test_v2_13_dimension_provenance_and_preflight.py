"""End-to-end tests for Pre-Drafting Dimension Provenance, Schematic Readiness, and One-Shot Mating Completion."""

from __future__ import annotations

import json
from math import isclose
from pathlib import Path
import re
import shutil
import subprocess

import ezdxf
from fastapi.testclient import TestClient
import pytest

from cad_skill_core.cli import main as cli_main
from cad_skill_core.documents import compile_spec_from_files
from cad_skill_core.inspection import run_unified_acceptance
from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.registry import list_mcp_tools
from cad_skill_core.modeling3d import compile_model3d_from_text
from cad_skill_core.mcp.registry import TOOLS


def test_spur_gear_partial_brief_preflight_schematic_and_one_shot_completion(tmp_path, capsys):
    # Preserve strict full tool contract
    assert len(list_mcp_tools()) == len(TOOLS)

    brief = tmp_path / "gear_brief.md"
    brief.write_text("画一个直齿圆柱齿轮，模数 3，齿数 28\n", encoding="utf-8")
    spec_out = tmp_path / "gear_spec.json"

    # 1. Pre-drafting compile distinguishes user_specified vs derived vs unconfirmed mating defaults
    spec = compile_spec_from_files([brief], output_path=spec_out)
    assert spec.validation.missing == []
    assert spec.validation.conflicts == []
    assert spec.validation.readiness == "schematic_only"
    assert spec.validation.unconfirmed_mating_params == ["face_width", "bore_diameter"]

    msg = spec.validation.preflight_message_zh or ""
    assert "模数 3、齿数 28，已算得分度圆 84 mm" in msg
    assert "齿宽和轴孔还未指定" in msg
    assert "可以先出示意图；如果要出配合图，请补这两个尺寸" in msg

    prov_by_name = {p.name: p for p in spec.validation.parameter_provenance}
    assert prov_by_name["module_mm"].origin == "user_specified"
    assert prov_by_name["module_mm"].source_file == "gear_brief.md"
    assert prov_by_name["teeth"].origin == "user_specified"
    assert prov_by_name["pitch_diameter"].origin == "derived"
    assert prov_by_name["pitch_diameter"].value == pytest.approx(84.0)
    assert prov_by_name["face_width"].origin == "system_assumed"
    assert prov_by_name["face_width"].affects_mating is True
    assert prov_by_name["face_width"].value == pytest.approx(27.0)
    assert prov_by_name["bore_diameter"].origin == "system_assumed"
    assert prov_by_name["bore_diameter"].affects_mating is True
    assert prov_by_name["bore_diameter"].value == pytest.approx(21.8)

    dim_origin_by_key = {d.param_key: d.origin for d in spec.dimensions if d.param_key}
    assert dim_origin_by_key["pitch_diameter"] == "derived"
    assert dim_origin_by_key["face_width"] == "system_assumed"
    assert dim_origin_by_key["bore_diameter"] == "system_assumed"

    # 2. 3D brief compiler surfaces the exact same provenance & schematic warning
    spec3d = compile_model3d_from_text("画一个直齿圆柱齿轮，模数 3，齿数 28")
    assert spec3d.validation.readiness == "schematic_only"
    assert spec3d.validation.unconfirmed_mating_params == ["face_width", "bore_diameter"]
    assert "模数 3、齿数 28，已算得分度圆 84 mm" in (spec3d.validation.preflight_message_zh or "")

    # 3. CLI `compile-spec --supplement` completes missing mating dimensions in ONE step
    capsys.readouterr()
    fit_spec_out = tmp_path / "gear_fit_spec.json"
    rc = cli_main(
        [
            "compile-spec",
            str(brief),
            "--supplement",
            "齿宽 32，轴孔 25",
            "--out",
            str(fit_spec_out),
            "--json",
        ]
    )
    assert rc == 0
    cli_res = json.loads(capsys.readouterr().out)
    assert cli_res["readiness"] == "fit_ready"
    assert cli_res["unconfirmed_mating_params"] == []
    cli_prov = {p["name"]: p for p in cli_res["parameter_provenance"]}
    assert cli_prov["face_width"]["origin"] == "user_specified"
    assert cli_prov["face_width"]["value"] == pytest.approx(32.0)
    assert cli_prov["face_width"]["source_file"] == "user-supplement.md"
    assert cli_prov["bore_diameter"]["origin"] == "user_specified"
    assert cli_prov["bore_diameter"]["value"] == pytest.approx(25.0)
    assert cli_prov["bore_diameter"]["source_file"] == "user-supplement.md"


def test_http_and_acceptance_traceability_from_schematic_to_confirmed_fit_drawing(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        prompt = "画一个直齿圆柱齿轮，模数 3，齿数 28"

        # A. `require_fit_ready=True` stops BEFORE first drafting and asks for the 2 missing mating dims once
        guard_resp = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "mechanical_2d",
                "markdown_brief": prompt,
                "require_fit_ready": True,
            },
        )
        assert guard_resp.status_code == 200
        guard_data = guard_resp.json()
        assert guard_data["status"] == "needs_mating_confirmation"
        assert guard_data["drawing_readiness"] == "schematic_only"
        assert guard_data["unconfirmed_mating_params"] == ["face_width", "bore_diameter"]
        assert guard_data["artifacts"] == []

        # B. Schematic generation (`require_fit_ready=False`) succeeds AND marks acceptance `pending_confirmation`
        schem_resp = client.post(
            "/api/v1/tasks/generate",
            json={"domain": "mechanical_2d", "markdown_brief": prompt},
        )
        assert schem_resp.status_code == 200
        schem_data = schem_resp.json()
        assert schem_data["drawing_readiness"] == "schematic_only"
        schem_acc = schem_data["unified_acceptance"]
        assert schem_acc["status"] == "pending_confirmation"
        prov_chk = schem_acc["checks_by_id"]["dimension_provenance_and_assumptions"]
        assert prov_chk["status"] == "pending_confirmation"
        assert "confirm_mating_dimension:face_width" in schem_acc["summary"]["missing_evidence"]
        assert "confirm_mating_dimension:bore_diameter" in schem_acc["summary"]["missing_evidence"]

        # Verify the schematic DXF physically carries the schematic disclosure note
        schem_dxf_art = next(a for a in schem_data["artifacts"] if a["name"] == "drawing.dxf")
        schem_doc = ezdxf.readfile(schem_dxf_art["path"])
        schem_texts = " | ".join(
            str(e.dxf.text) for e in schem_doc.modelspace() if e.dxftype() == "TEXT"
        )
        assert "示意图" in schem_texts

        # C. One-shot completion via `confirmed_parameters` produces `fit_ready` DXF + `passed` acceptance
        fit_resp = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "mechanical_2d",
                "markdown_brief": prompt,
                "confirmed_parameters": {"face_width": 30, "bore_diameter": 24},
                "require_fit_ready": True,
            },
        )
        assert fit_resp.status_code == 200
        fit_data = fit_resp.json()
        assert fit_data["drawing_readiness"] == "fit_ready"
        assert fit_data["unconfirmed_mating_params"] == []

        fit_acc = fit_data["unified_acceptance"]
        assert fit_acc["status"] == "passed"
        assert fit_acc["checks_by_id"]["dimension_provenance_and_assumptions"]["status"] == "passed"
        user_spec_map = {
            p["name"]: p for p in fit_acc["dimension_provenance"]["user_specified"]
        }
        assert user_spec_map["module_mm"]["source_file"] == "project.md"
        assert user_spec_map["teeth"]["source_file"] == "project.md"
        assert user_spec_map["face_width"]["value"] == pytest.approx(30.0)
        assert user_spec_map["face_width"]["source_file"] == "confirmed-parameters"
        assert user_spec_map["face_width"]["source_locator"] == "confirmed_parameters.face_width"
        assert user_spec_map["bore_diameter"]["value"] == pytest.approx(24.0)
        assert user_spec_map["bore_diameter"]["source_file"] == "confirmed-parameters"

        # Reopen generated fit DXF: physical bore circle is 24.0 mm (r=12.0), no schematic note
        fit_dxf_art = next(a for a in fit_data["artifacts"] if a["name"] == "drawing.dxf")
        fit_doc = ezdxf.readfile(fit_dxf_art["path"])
        radii = [float(c.dxf.radius) for c in fit_doc.modelspace().query("CIRCLE")]
        assert any(isclose(r, 12.0, abs_tol=1e-3) for r in radii)
        fit_texts = " | ".join(
            str(e.dxf.text) for e in fit_doc.modelspace() if e.dxftype() == "TEXT"
        )
        assert "示意图：" not in fit_texts

        # Standalone `run_unified_acceptance` on the task's DXF also resolves `work/drawing-spec.json` identically
        re_acc = run_unified_acceptance(fit_dxf_art["path"], tier="light", supersede_stale_acceptance=True)
        assert re_acc["status"] == "passed"
        assert re_acc["checks_by_id"]["dimension_provenance_and_assumptions"]["status"] == "passed"
    finally:
        app.state.job_manager.shutdown()


@pytest.mark.parametrize(
    ("brief_text", "expected_unconfirmed", "confirmed_patch"),
    [
        (
            "画一个连接法兰，外径 150",
            ["bore_diameter", "thickness"],
            {"bore_diameter": 52, "thickness": 22},
        ),
        (
            "画一个减速器轴承透盖，外径 130",
            ["spigot_diameter", "bore_diameter", "bolt_circle_diameter", "hole_count", "hole_diameter"],
            {
                "spigot_diameter": 90,
                "bore_diameter": 42,
                "bolt_circle_diameter": 110,
                "hole_count": 6,
                "hole_diameter": 9,
            },
        ),
        (
            "做一个带加强筋L型直角支座，底板长 130，总高 92",
            ["depth", "boss_hole_diameter", "hole_diameter"],
            {"depth": 84, "boss_hole_diameter": 28, "hole_diameter": 12},
        ),
    ],
)
def test_other_mechanical_families_discover_missing_mating_dims_before_first_draft(
    tmp_path, brief_text, expected_unconfirmed, confirmed_patch
):
    p = tmp_path / "brief.md"
    p.write_text(brief_text + "\n", encoding="utf-8")

    initial = compile_spec_from_files([p])
    assert initial.validation.readiness == "schematic_only"
    assert initial.validation.unconfirmed_mating_params == expected_unconfirmed

    completed = compile_spec_from_files([p], confirmed_parameters=confirmed_patch)
    assert completed.validation.readiness == "fit_ready"
    assert completed.validation.unconfirmed_mating_params == []

    # Blind flange explicit intent ("盲法兰") derives bore_diameter=0 without asking for bore
    blind_p = tmp_path / "blind.md"
    blind_p.write_text("画一个盲法兰，外径 150，厚度 20\n", encoding="utf-8")
    blind_spec = compile_spec_from_files([blind_p])
    assert blind_spec.validation.readiness == "fit_ready"
    assert blind_spec.validation.unconfirmed_mating_params == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node required for Studio JS execution")
def test_studio_ui_intercepts_before_first_draft_and_completes_in_one_step(tmp_path):
    ws = tmp_path / "ws_ui"
    ws.mkdir()
    app = create_mcp_http_app(ws)
    client = TestClient(app)
    try:
        html = client.get("/studio").text
        m = re.search(r"<script>([\s\S]+)</script>", html)
        assert m is not None
        js_code = m.group(1)

        # Grab real backend responses to feed into Studio's fetch calls
        compile_partial = client.post(
            "/api/v1/tasks/compile",
            json={"markdown_text": "画一个直齿圆柱齿轮，模数 3，齿数 28"},
        ).json()
        compile_confirmed = client.post(
            "/api/v1/tasks/compile",
            json={
                "markdown_text": "画一个直齿圆柱齿轮，模数 3，齿数 28",
                "confirmed_parameters": {"face_width": 30, "bore_diameter": 24},
            },
        ).json()
        generate_confirmed = client.post(
            "/api/v1/tasks/generate",
            json={
                "domain": "mechanical_2d",
                "markdown_brief": "画一个直齿圆柱齿轮，模数 3，齿数 28",
                "confirmed_parameters": {"face_width": 30, "bore_diameter": 24},
            },
        ).json()
    finally:
        app.state.job_manager.shutdown()

    script_file = tmp_path / "studio_code.js"
    script_file.write_text(js_code, encoding="utf-8")
    fixtures_file = tmp_path / "fixtures.json"
    fixtures_file.write_text(
        json.dumps(
            {
                "compile_partial": compile_partial,
                "compile_confirmed": compile_confirmed,
                "generate_confirmed": generate_confirmed,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    harness = tmp_path / "run_studio_preflight.js"
    harness.write_text(
        f"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync({json.dumps(str(script_file))}, "utf8");
const fx = JSON.parse(fs.readFileSync({json.dumps(str(fixtures_file))}, "utf8"));

function makeEl(id) {{
  const classes = new Set();
  return {{
    id,
    dataset: {{}},
    style: {{ display: "block" }},
    innerHTML: "",
    textContent: "",
    value: "",
    checked: true,
    width: 800,
    height: 600,
    children: [],
    classList: {{
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, f) => {{ if (f === undefined) {{ if (classes.has(c)) {{ classes.delete(c); return false; }} classes.add(c); return true; }} if (f) classes.add(c); else classes.delete(c); return !!f; }},
      contains: c => classes.has(c),
    }},
    focus: function() {{ this.focused = true; }},
    addEventListener: () => {{}},
    getBoundingClientRect: () => ({{ left: 0, top: 0, width: 800, height: 600 }}),
    getContext: () => new Proxy({{}}, {{ get: () => () => ({{ width: 20, addColorStop: () => {{}} }}) }}),
    appendChild: function(ch) {{ this.children.push(ch); return ch; }},
    querySelectorAll: () => [],
  }};
}}

const elements = new Map();
function getEl(id) {{
  if (!elements.has(id)) {{
    const el = makeEl(id);
    elements.set(id, el);
    if (id === "viewer3d") el.parentElement = getEl("vp3d");
    else if (id === "canvas2d") el.parentElement = getEl("vp2d");
    else el.parentElement = {{ style: {{ display: "block" }} }};
  }}
  return elements.get(id);
}}

const calls = [];
const sandbox = {{
  console,
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  setInterval: () => 1,
  clearInterval: () => {{}},
  URLSearchParams,
  window: {{ location: {{ search: "?zone=mech&tab=mech2d", pathname: "/studio" }}, devicePixelRatio: 1, addEventListener: () => {{}} }},
  navigator: {{ clipboard: {{ writeText: () => {{}} }} }},
  fetch: async (url, opts) => {{
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    calls.push({{ url, body }});
    if (url === "/api/v1/tasks/compile") {{
      const resp = (body && body.confirmed_parameters) ? fx.compile_confirmed : fx.compile_partial;
      return {{ ok: true, json: async () => resp }};
    }}
    if (url === "/api/v1/tasks/generate") {{
      return {{ ok: true, json: async () => fx.generate_confirmed }};
    }}
    return {{ ok: false, json: async () => ({{}}) }};
  }},
  document: {{
    getElementById: id => getEl(id),
    createElement: tag => makeEl(tag),
    addEventListener: () => {{}},
    querySelectorAll: () => [],
  }},
}};

vm.createContext(sandbox);
vm.runInContext(code + "\\nglobalThis.__studio = {{ submitOneShotMatingConfirm2D }};", sandbox);

(async () => {{
  calls.length = 0;
  getEl("m2dBrief").value = "画一个直齿圆柱齿轮，模数 3，齿数 28";

  // 1. User clicks Generate (`btnRunSync`): Studio intercepts BEFORE `/api/v1/tasks/generate`!
  await getEl("btnRunSync").onclick();
  const genCallsBeforeConfirm = calls.filter(c => c.url === "/api/v1/tasks/generate");
  if (genCallsBeforeConfirm.length !== 0) {{
    throw new Error("Expected 0 generate calls before confirming missing mating dimensions, got " + genCallsBeforeConfirm.length);
  }}
  if (!getEl("preflightCard2D").innerHTML.includes("pfInput_face_width") || !getEl("preflightCard2D").innerHTML.includes("pfInput_bore_diameter")) {{
    throw new Error("Preflight card did not render one-shot inputs for face_width and bore_diameter");
  }}
  if (!getEl("alertBox").textContent.includes("已算得分度圆 84 mm")) {{
    throw new Error("Preflight alert missing derived pitch diameter feedback: " + getEl("alertBox").textContent);
  }}

  // 2. User fills both inputs ONCE and clicks Confirm & Generate Fit Drawing
  getEl("pfInput_face_width").value = "30";
  getEl("pfInput_bore_diameter").value = "24";
  await sandbox.__studio.submitOneShotMatingConfirm2D();

  const genCallsAfter = calls.filter(c => c.url === "/api/v1/tasks/generate");
  if (genCallsAfter.length !== 1) {{
    throw new Error("Expected exactly 1 generate call after one-shot confirmation, got " + genCallsAfter.length);
  }}
  const sentConfirmed = genCallsAfter[0].body.confirmed_parameters;
  if (!sentConfirmed || sentConfirmed.face_width !== 30 || sentConfirmed.bore_diameter !== 24) {{
    throw new Error("Unexpected confirmed_parameters payload: " + JSON.stringify(sentConfirmed));
  }}
  const badgeTexts = getEl("auditBadges").children.map(c => c.textContent).join(" | ");
  if (!badgeTexts.includes("配合图就绪")) {{
    throw new Error("Expected fit-ready provenance badge in auditBadges, got: " + badgeTexts);
  }}
  console.log("STUDIO_PREFLIGHT_ONESHOT_OK");
}})().catch(err => {{
  console.error(err);
  process.exit(1);
}});
""",
        encoding="utf-8",
    )

    proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node VM failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "STUDIO_PREFLIGHT_ONESHOT_OK" in proc.stdout
