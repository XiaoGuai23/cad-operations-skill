"""Integration & release tests for the unified 4-Zone Showcase Portal, Studio deep-links, canvas restore, and wheel assets."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import parse_qs, urljoin, urlparse
import zipfile

from fastapi.testclient import TestClient
import pytest

from cad_skill_core.mcp import create_mcp_http_app
from cad_skill_core.mcp.showcase_ui import render_showcase_html

REPO_ROOT = Path(__file__).resolve().parents[4]
RUNTIME_ROOT = Path(__file__).resolve().parents[2]


def test_unified_showcase_portal_bilingual_switch_and_zero_404_links(tmp_path):
    # 1. Static `docs/index.html` must stay byte-for-byte synced with `render_showcase_html()`
    docs_index = REPO_ROOT / "docs" / "index.html"
    assert docs_index.is_file()
    assert docs_index.read_text(encoding="utf-8") == render_showcase_html(initial_lang="zh")

    # Enable api_key to verify public portal, docs, examples & showcase media still load cleanly
    app = create_mcp_http_app(tmp_path / "web_v2_12_ws", api_key="secret-test-key")
    client = TestClient(app)
    try:
        # 2. `/` and `/showcase` share one authoritative Showcase Portal
        root_resp = client.get("/")
        showcase_resp = client.get("/showcase")
        assert root_resp.status_code == 200
        assert showcase_resp.status_code == 200
        assert root_resp.text == showcase_resp.text
        sh_html = showcase_resp.text
        assert "机械、土木、环保与电气 CAD 出图和改图" in sh_html
        assert "Mechanical, civil, environmental and electrical CAD drafting and revision" in sh_html
        assert "项目定制" in sh_html
        assert "Custom by Project" in sh_html

        # 3. `?lang=en` translates all 4 discipline sections, not just the hero header
        en_resp = client.get("/showcase?lang=en")
        assert en_resp.status_code == 200
        en_html = en_resp.text
        for expected_en in (
            "⚙️ Mechanical Drafting: 2D Parts/Assemblies, 3D Solids &amp; Surgical Revision",
            "🌉 Civil Engineering: Highway Bridge Checks, 22-Sheet Album &amp; Pavement Sections",
            "💧 Environmental Science: WWTP Hydraulic Elevation Tour &amp; Custom Piping Revision",
            "⚡ Electrical Engineering: Substation Main SLD Generation, Symbols &amp; Bay Audit",
            "Sample Available",
            "Custom by Project",
        ):
            assert expected_en in en_html, f"missing translated English section in /showcase?lang=en: {expected_en}"

        # 4. Every `href` and `src` in `/showcase` (zone Studio deep-links, 7 guide/example links, media) resolves 200 OK
        attr_re = re.compile(r'(?:href|src)="([^"]+)"')
        seen_studio_zones: set[tuple[str, str]] = set()
        seen_doc_paths: set[str] = set()

        for raw_ref in attr_re.findall(sh_html):
            ref = raw_ref.replace("&amp;", "&").strip()
            if not ref or ref.startswith(("#", "http://", "https://", "mailto:", "javascript:")):
                continue
            resolved_url = urljoin("http://testserver/showcase", ref)
            parsed = urlparse(resolved_url)
            req_target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            resp = client.get(req_target)
            assert resp.status_code == 200, f"broken link or asset {raw_ref!r} -> {req_target!r} ({resp.status_code})"
            assert len(resp.content) > 64

            if parsed.path == "/studio":
                qs = parse_qs(parsed.query)
                z = (qs.get("zone") or ["all"])[0]
                t = (qs.get("tab") or ["mech2d"])[0]
                seen_studio_zones.add((z, t))
                # Verify `/studio?zone=...&tab=...` activates the exact requested zone pill and tab!
                assert f'class="zone-pill active" data-zone="{z}"' in resp.text
                assert f'class="tab-btn active" data-zone="' in resp.text and f'data-tab="{t}"' in resp.text
                assert f'let activeTab = "{t}";' in resp.text
            elif parsed.path.startswith(("/references/", "/companion-skills/", "/examples/")):
                seen_doc_paths.add(parsed.path)
            elif parsed.path.endswith(".gif"):
                assert resp.headers["content-type"] == "image/gif"
                assert len(resp.content) < 3 * 1024 * 1024

        # Confirm all 4 engineering disciplines route to distinct Studio workbenches (not all defaulting to mechanical!)
        assert ("mech", "mech2d") in seen_studio_zones
        assert ("civil", "bridge") in seen_studio_zones
        assert ("env", "envsci") in seen_studio_zones
        assert ("elec", "sld") in seen_studio_zones
        # Confirm all 7 workflow & example links on `/showcase` were exercised and returned 200
        assert len(seen_doc_paths) >= 7, f"expected >=7 guide/example links, saw {seen_doc_paths}"

        # 5. Unsafe paths & non-doc extensions are rejected while API endpoints still enforce Bearer auth
        assert client.get("/assets/showcase/$bad$.png").status_code in {400, 403, 404}
        assert client.get("/references/$bad$.md").status_code == 400
        assert client.get("/references/unlisted.py").status_code == 404
        assert client.get("/references/../../pyproject.toml").status_code in {400, 401, 403, 404}
        assert client.get("/api/v1/drivers").status_code == 401
        assert client.get("/api/v1/drivers", headers={"Authorization": "Bearer secret-test-key"}).status_code == 200
    finally:
        app.state.job_manager.shutdown()


def _resolve_node_cmd() -> tuple[list[str], dict[str, str]] | None:
    import os

    direct = shutil.which("node")
    if direct:
        return ([direct], dict(os.environ))
    for cand in (
        Path("/opt/homebrew/bin/node"),
        Path("/usr/local/bin/node"),
        *sorted(Path.home().glob(".nvm/versions/node/*/bin/node"), reverse=True),
        *sorted(Path.home().glob(".local/share/fnm/node-versions/*/installation/bin/node"), reverse=True),
    ):
        if cand.is_file():
            return ([str(cand)], dict(os.environ))
    acp_node = os.environ.get("T3_ACP_MCP_NODE")
    if acp_node and Path(acp_node).is_file():
        env = dict(os.environ)
        env["ELECTRON_RUN_AS_NODE"] = "1"
        return ([acp_node], env)
    return None


def test_studio_env_sample_preview_uses_isolated_viewport_and_restores_2d_3d_and_diff(tmp_path):
    app = create_mcp_http_app(tmp_path / "studio_vp_ws")
    client = TestClient(app)
    try:
        studio_html = client.get("/studio").text
    finally:
        app.state.job_manager.shutdown()

    # Structural assertions: isolated `#vpEnvSample` container exists and `previewEnvAsset` never touches `#diffGrid`
    assert 'id="vpEnvSample"' in studio_html
    assert 'id="envSampleGrid"' in studio_html
    assert "function closeEnvSamplePreview()" in studio_html

    node_resolved = _resolve_node_cmd()
    if node_resolved is None:
        pytest.skip("no node binary found for JS VM execution")
    node_cmd, node_env = node_resolved

    script_match = re.search(r"<script>([\s\S]*?)</script>", studio_html)
    assert script_match is not None
    studio_js = script_match.group(1)

    harness_js = tmp_path / "verify_studio_viewport_restore.js"
    harness_js.write_text(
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
    width: 800,
    height: 600,
    children: [],
    classList: {
      add: (...cs) => cs.forEach(c => classes.add(c)),
      remove: (...cs) => cs.forEach(c => classes.delete(c)),
      toggle: (c, force) => {
        if (force === undefined) {
          if (classes.has(c)) { classes.delete(c); return false; }
          classes.add(c); return true;
        }
        if (force) classes.add(c); else classes.delete(c);
        return !!force;
      },
      contains: c => classes.has(c),
    },
    addEventListener: () => {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 800, height: 600 }),
    getContext: () => new Proxy({}, { get: () => () => ({ width: 20, addColorStop: () => {} }) }),
    appendChild: function(ch) { this.children.push(ch); return ch; },
    querySelectorAll: () => [],
  };
}

const elements = new Map();
function getEl(id) {
  if (!elements.has(id)) {
    const el = makeEl(id);
    elements.set(id, el);
    if (id === "viewer3d") el.parentElement = getEl("vp3d");
    else if (id === "canvas2d") el.parentElement = getEl("vp2d");
    else el.parentElement = { style: { display: "block" } };
  }
  return elements.get(id);
}

const zonePills = ["all", "mech", "civil", "env", "elec"].map(z => {
  const el = makeEl("zp_" + z);
  el.dataset = { zone: z };
  return el;
});
const tabSpecs = [
  ["mech", "mech2d"], ["mech", "model3d"], ["elec", "sld"],
  ["civil", "pavement"], ["civil", "bridge"], ["env", "envsci"], ["mech", "revise"]
];
const tabBtns = tabSpecs.map(([z, t]) => {
  const el = makeEl("tb_" + t);
  el.dataset = { zone: z, tab: t };
  return el;
});

const sandbox = {
  console,
  setTimeout: () => 1,
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  URLSearchParams,
  window: {
    location: { search: "?zone=civil&tab=bridge", pathname: "/studio" },
    devicePixelRatio: 1,
    addEventListener: () => {},
  },
  navigator: { clipboard: { writeText: () => {} } },
  fetch: async () => ({ ok: true, json: async () => ({ tool_count: 28, drivers: {} }) }),
  document: {
    getElementById: id => getEl(id),
    createElement: tag => makeEl(tag),
    addEventListener: () => {},
    querySelectorAll: sel => {
      if (sel.includes(".zone-pill")) return zonePills;
      if (sel.includes(".tab-btn")) return tabBtns;
      return [];
    },
  },
};
vm.createContext(sandbox);
vm.runInContext(code + "\nglobalThis.__test = { getState: () => ({ activeZone, activeTab }), setTask: d => { lastTaskData = d; }, previewEnvAsset, closeEnvSamplePreview, filterStudioZone, switchTab };", sandbox);

// 1. Deep-link query `?zone=civil&tab=bridge` landed on Civil Bridge tab
const initSt = sandbox.__test.getState();
if (initSt.activeZone !== "civil" || initSt.activeTab !== "bridge") {
  throw new Error("Deep link failed: " + JSON.stringify(initSt));
}

// 2. Active 2D drawing task -> open Env sample -> switch back to Mechanical -> restores vp2d!
sandbox.__test.switchTab("mech2d");
sandbox.__test.setTask({ status: "passed", task_id: "task-2d" });
getEl("vp2d").style.display = "block";
getEl("vp3d").style.display = "none";
getEl("vpDiff").style.display = "none";
getEl("stage").classList.remove("split");

sandbox.__test.switchTab("envsci");
sandbox.__test.previewEnvAsset("/assets/showcase/demo-environmental-tour.gif", "WWTP Sample");
if (getEl("vpEnvSample").style.display !== "block" || getEl("vp2d").style.display !== "none") {
  throw new Error("Env sample did not activate isolated vpEnvSample");
}
sandbox.__test.filterStudioZone("mech", "mech2d");
if (getEl("vpEnvSample").style.display !== "none" || getEl("vp2d").style.display !== "block") {
  throw new Error("2D canvas failed to restore after leaving envsci");
}

// 3. Active 3D+2D split task -> open Env sample -> switch back to model3d -> restores split + vp3d + vp2d!
getEl("vp2d").style.display = "block";
getEl("vp3d").style.display = "block";
getEl("stage").classList.add("split");
sandbox.__test.switchTab("envsci");
sandbox.__test.previewEnvAsset("/assets/showcase/municipal-elevation-2d.png", "WWTP Static");
sandbox.__test.switchTab("model3d");
if (
  getEl("vpEnvSample").style.display !== "none" ||
  getEl("vp2d").style.display !== "block" ||
  getEl("vp3d").style.display !== "block" ||
  !getEl("stage").classList.contains("split")
) {
  throw new Error("3D+2D split view failed to restore after leaving envsci");
}

// 4. Active Before/After Revision Diff -> open Env sample -> diffGrid untouched & vpDiff restored!
getEl("vp2d").style.display = "none";
getEl("vp3d").style.display = "none";
getEl("stage").classList.remove("split");
getEl("vpDiff").style.display = "block";
getEl("diffGrid").innerHTML = "<div id='realDiffMarker'>REAL_REVISION_DIFF</div>";

sandbox.__test.switchTab("envsci");
sandbox.__test.previewEnvAsset("/assets/showcase/demo-environmental-tour.gif", "WWTP Sample");
if (!getEl("diffGrid").innerHTML.includes("REAL_REVISION_DIFF")) {
  throw new Error("Env sample overwrote real revision diffGrid!");
}
sandbox.__test.switchTab("revise");
if (getEl("vpEnvSample").style.display !== "none" || getEl("vpDiff").style.display !== "block") {
  throw new Error("Revision vpDiff failed to restore after leaving envsci");
}
console.log("STUDIO_VIEWPORT_RESTORE_OK");
""",
        encoding="utf-8",
    )
    script_file = tmp_path / "studio_inline.js"
    script_file.write_text(studio_js, encoding="utf-8")

    proc = subprocess.run(
        [*node_cmd, str(harness_js), str(script_file)],
        env=node_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Studio JS harness failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    assert "STUDIO_VIEWPORT_RESTORE_OK" in proc.stdout


def test_built_wheel_serves_showcase_portal_gifs_and_guide_docs_without_repo_checkout(tmp_path):
    wheel_dir = tmp_path / "wheelhouse"
    wheel_dir.mkdir(parents=True)
    build_cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        str(RUNTIME_ROOT),
        "--no-deps",
        "--no-build-isolation",
        "-w",
        str(wheel_dir),
    ]
    res = subprocess.run(build_cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"pip wheel failed:\n{res.stdout}\n{res.stderr}"

    wheels = list(wheel_dir.glob("cad_2d_skill-*.whl"))
    assert len(wheels) == 1
    isolated_site = tmp_path / "isolated_site"
    with zipfile.ZipFile(wheels[0]) as zf:
        zf.extractall(isolated_site)

    # Run inside an isolated working directory outside the repository so `_candidate_repo_root()` is None
    isolated_cwd = tmp_path / "isolated_run_cwd"
    isolated_cwd.mkdir(parents=True)
    probe_py = tmp_path / "probe_wheel_app.py"
    probe_py.write_text(
        """
import os, sys, sysconfig
from pathlib import Path

isolated_site = Path(sys.argv[1]).resolve()
# Keep installed dependencies even if the virtual environment lives inside the checkout.
repo = Path(sys.argv[2]).resolve()
dependency_dirs = {Path(sysconfig.get_path(key)).resolve() for key in ("purelib", "platlib")}
sys.path = [str(isolated_site)] + [
    path for path in sys.path
    if Path(path).resolve() in dependency_dirs or not Path(path).resolve().is_relative_to(repo)
]

import cad_skill_core
from cad_skill_core.web_assets import _candidate_repo_root
from cad_skill_core.mcp import create_mcp_http_app
from fastapi.testclient import TestClient

assert Path(cad_skill_core.__file__).resolve().is_relative_to(isolated_site)
assert _candidate_repo_root() is None, f"expected None outside repo, got {_candidate_repo_root()}"

app = create_mcp_http_app(Path.cwd() / "ws")
client = TestClient(app)
try:
    sh = client.get("/showcase")
    assert sh.status_code == 200
    assert "四大工程专业分区入口" in sh.text
    assert "CAD Operations Studio 2.0" not in sh.text  # Must serve real Showcase Portal, not Studio fallback!

    studio = client.get("/studio")
    assert studio.status_code == 200
    for module in ("function createSceneIndex(", "class StudioMeasurement", "function installDimensionDrag("):
        assert module in studio.text

    for path in (
        "/assets/showcase/demo-mechanical-revise.gif",
        "/assets/showcase/demo-civil-album.gif",
        "/assets/showcase/demo-environmental-tour.gif",
        "/assets/showcase/demo-electrical-sld.gif",
        "/assets/showcase/bridge-03-elevation-2d.png",
        "/assets/showcase/bridge-05-cross-section-2d.png",
        "/assets/showcase/bridge-15-pier-general-2d.png",
        "/assets/showcase/bridge-calc-figures-grid.png",
        "/assets/showcase/demo-mechanical-revise-result.png",
        "/assets/showcase/electrical-sld-2d.png",
        "/assets/showcase/jig-assembly-2d.png",
        "/assets/showcase/municipal-elevation-2d.png",
        "/assets/showcase/zone-civil-cover.png",
        "/assets/showcase/zone-electrical-cover.png",
        "/assets/showcase/zone-environmental-cover.png",
        "/assets/showcase/zone-mechanical-cover.png",
        "/companion-skills/cad-2d-geometry/references/new-drawing-workflow.md",
        "/references/solidworks-mcp.md",
        "/references/revision-tools.md",
        "/references/civil-bridge-engineering.md",
        "/references/pavement-structure-cad.md",
        "/references/electrical-main-sld.md",
        "/examples/electrical_sld_spec.json",
    ):
        r = client.get(path)
        assert r.status_code == 200, f"wheel app returned {r.status_code} for {path}"
        assert len(r.content) > 64
finally:
    app.state.job_manager.shutdown()
print("WHEEL_ISOLATION_OK")
""",
        encoding="utf-8",
    )
    env = {k: v for k, v in subprocess.os.environ.items() if k != "PYTHONPATH"}
    probe_res = subprocess.run(
        [sys.executable, "-B", str(probe_py), str(isolated_site), str(RUNTIME_ROOT.parents[1])],
        cwd=str(isolated_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe_res.returncode == 0, f"wheel isolation check failed:\n{probe_res.stdout}\n{probe_res.stderr}"
    assert "WHEEL_ISOLATION_OK" in probe_res.stdout


def test_bilingual_readme_four_zone_links_and_assets_all_exist():
    link_re = re.compile(r'(?:href|src|srcset)="([^"#?]+)"|\]\(([^)#?]+)\)')
    for doc_name in ("README_ZH.md", "README.md"):
        doc_path = REPO_ROOT / doc_name
        text = doc_path.read_text(encoding="utf-8")
        assert "Star History" not in text and "Star 趋势" not in text
        if doc_name == "README_ZH.md":
            for h in ("## 机械制图", "## 土木工程", "## 环境科学", "## 电气工程", "## 通用能力与接入"):
                assert h in text
            assert "项目定制" in text
        else:
            for h in (
                "## Mechanical Drafting",
                "## Civil Engineering",
                "## Environmental Science",
                "## Electrical Engineering",
                "## Shared Capabilities &amp; Access",
            ):
                assert h in text
            assert "Custom by Project" in text

        for m in link_re.finditer(text):
            raw = (m.group(1) or m.group(2) or "").strip()
            if not raw or raw.startswith(("http://", "https://", "mailto:")):
                continue
            target = (REPO_ROOT / raw).resolve()
            assert target.exists(), f"broken local reference {raw!r} in {doc_name}"
