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
