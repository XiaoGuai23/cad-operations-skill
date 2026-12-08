"""Shell/layout regressions for the canvas-first workspace."""
from html.parser import HTMLParser
from importlib.resources import files
from pathlib import Path
import shutil
import subprocess

import pytest

from cad_skill_core.mcp.studio_ui import render_studio_html


class StudioShell(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        item = dict(attrs)
        if item.get("id"):
            self.nodes.setdefault(item["id"], []).append((tag, item))


def test_canvas_first_keeps_one_of_each_existing_control():
    html = render_studio_html(initial_zone="civil", initial_tab="bridge")
    shell = StudioShell(html)
    assert shell.nodes["studioDrawerToggle"][0][1]["aria-controls"] == "studioParameterDrawer"
    assert shell.nodes["studioDrawerToggle"][0][1]["aria-expanded"] == "false"
    assert "hidden" in shell.nodes["studioParameterDrawer"][0][1]
    assert shell.nodes["studioDrawerClose"][0][0] == "button"
    assert "aria-label" in shell.nodes["studioToolDock"][0][1]
    assert shell.nodes["studioDriverStatus"][0][0] == "details"
    assert "open" not in shell.nodes["studioDriverStatus"][0][1]
    assert len(shell.nodes["driverBadges"]) == 1
    for control in ("canvas2d", "viewer3d", "btnToggleLayers", "btnMeasure2D",
                    "btnMarquee2D", "btnFit2D", "sidebarBody", "btnDownloadActiveDxf2D"):
        assert len(shell.nodes[control]) == 1
    assert 'data-tab="bridge"' in html
    assert "/* WORKBENCH_LAYOUT_JS */" not in html


def test_drawer_toggle_and_escape_restore_focus():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    js = files("cad_skill_core.web_assets").joinpath("assets/studio/workbench-layout.js")
    code = """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
let active;
function target() {
  return {
    hidden: true, attrs: {}, events: {},
    addEventListener(type, fn) { this.events[type] = fn; },
    setAttribute(k,v) { this.attrs[k] = v; },
    focus() { active = this; }
  };
}
const drawer = target(), toggle = target(), close = target();
const ids = {studioParameterDrawer: drawer, studioDrawerToggle: toggle, studioDrawerClose: close};
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"),
                   {document: {getElementById: id => ids[id]}});
toggle.events.click();
assert.equal(drawer.hidden, false);
assert.equal(toggle.attrs["aria-expanded"], "true");
assert.equal(active, close);
drawer.events.keydown({key: "Tab"});
assert.equal(drawer.hidden, false);
drawer.events.keydown({key: "Escape", defaultPrevented: true});
assert.equal(drawer.hidden, false);
let stopped = false;
drawer.events.keydown({key: "Escape", preventDefault() {}, stopPropagation(){stopped=true;}});
assert.equal(drawer.hidden, true);
assert.equal(toggle.attrs["aria-expanded"], "false");
assert.equal(active, toggle);
assert.ok(stopped);
toggle.events.click();
close.events.click();
assert.equal(drawer.hidden, true);
assert.equal(active, toggle);
"""
    proc = subprocess.run([node, "-e", code, str(Path(str(js)))], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr


def test_fit_leaves_visible_geometry_above_the_floating_dock():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    js = files("cad_skill_core.web_assets").joinpath("assets/studio/canvas-renderer.js")
    code = """
const fs = require("node:fs");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");
const start = source.indexOf("    let fitCamScale2D =");
const end = source.indexOf("    function drawBlueSpeechBadge2D", start);
const canvas = {width:800,height:600,getBoundingClientRect:()=>({top:20,bottom:620,height:600})};
let shown = true;
const dock = {getBoundingClientRect:()=>shown ? {top:500,bottom:550,height:50} : {top:0,bottom:0,height:0}};
const sandbox = {cadScene:{bounds_mm:[-40,-40,40,40]}, camScale:1, camPanX:0, camPanY:0,
  window:{devicePixelRatio:1}, document:{getElementById:id=>id==="canvas2d"?canvas:dock},
  clampCamScale2D:s=>s, draw2DScene(){}};
vm.runInNewContext(source.slice(start,end)+"\\nfit2DCamera()",sandbox);
assert.ok(20 + sandbox.camPanY + 40 * sandbox.camScale < 500);
shown=false;
vm.runInNewContext("fit2DCamera()",sandbox);
assert.equal(sandbox.camPanY,300);
"""
    proc = subprocess.run([node,"-e",code,str(Path(str(js)))], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
