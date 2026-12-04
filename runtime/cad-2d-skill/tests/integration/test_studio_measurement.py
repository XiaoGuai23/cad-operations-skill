"""Exercise the snap/measure controller embedded in the served Studio page."""

from importlib.resources import files
import shutil
import subprocess

import pytest

from cad_skill_core.mcp.studio_ui import render_studio_html


def test_canvas_measurement_in_drawing_units(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Studio JavaScript behavior requires Node.js")
    module = files("cad_skill_core.web_assets").joinpath("assets/studio/measure.js").read_text(encoding="utf-8")
    assert module in render_studio_html()
    harness = tmp_path / "measure.cjs"
    harness.write_text(module + r"""
const assert = require("node:assert/strict");
const primitives = [
  {k:"seg", h:"A", l:"visible", d:[0,0,30,40]},
  {k:"circle", h:"B", l:"visible", d:[30,0,2]},
  {k:"arc", h:"C", l:"visible", d:[35,40,5,90,180]},
  {k:"poly", h:"D", l:"visible", pts:[[20,60],[20,70]]},
  {k:"poly", h:"E", l:"visible", pts:[[80,80],[80,81]]},
  {k:"seg", h:"F", l:"hidden", d:[60,60,70,70]}
];
const scene = {units:1, entities_meta:{A:{t:"LINE"},B:{t:"CIRCLE"},C:{t:"ARC"},
    D:{t:"LWPOLYLINE"},E:{t:"SPLINE"},F:{t:"LINE"}}};
const tool = new StudioMeasurement(() => primitives, p => p.l !== "hidden");
const cam = {scale:3, panX:60, panY:200};
tool.start("distance", scene);
const point = (x,y,c=cam) => tool.pick(x,y,c);
assert.equal(point(64,204),true); // within 9 CSS px of (0,0), despite inverted Y
assert.equal(point(167,80),true); // snaps near ARC center (35,40)
assert.deepEqual(tool.points.map(p=>[p.x,p.y]), [[0,0],[35,40]]);
assert.match(tool.readout(), /53\.151 in/);
assert.equal(point(64,204),true); // begin another measurement
assert.equal(point(150,80),true);
assert.match(tool.readout(), /50 in/);
tool.start("angle",scene);
const zoom = {scale:10,panX:100,panY:300};
point(100,300,zoom); point(400,300,zoom);
assert.equal(point(400,300,zoom),false); // degenerate angle
point(400,-100,zoom);
assert.match(tool.readout(), /90°/);
tool.start("distance",scene);
assert.equal(point(100,310,zoom),false); // outside the 9 CSS pixel tolerance
assert.equal(point(700,-300,zoom),false); // hidden layer
assert.equal(point(900,-500,zoom),false); // tessellated spline sample, not a vertex
assert.equal(point(300,-300,zoom),true); // polyline vertex
assert.equal(point(450,-150,zoom),true); // arc endpoint at 90 degrees
assert.deepEqual(tool.points.map(p=>[p.x,p.y]), [[20,60],[35,45]]);
tool.syncScene({...scene}); // new version must drop stale measurements
assert.equal(tool.mode,null);
assert.equal(tool.points.length,0);
""", encoding="utf-8")
    subprocess.run([node, str(harness)], check=True)
