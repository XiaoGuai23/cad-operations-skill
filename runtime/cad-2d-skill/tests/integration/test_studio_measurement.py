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
  {k:"poly", h:"E", l:"visible", pts:[[78,80],[80,80],[82,80]]},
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
assert.equal(tool.nearest(920,-500,zoom).kind,"端点"); // but the spline end is real
assert.equal(point(300,-300,zoom),true); // polyline vertex
assert.equal(point(450,-150,zoom),true); // arc endpoint at 90 degrees
assert.deepEqual(tool.points.map(p=>[p.x,p.y]), [[20,60],[35,45]]);
tool.syncScene({...scene}); // new version must drop stale measurements
assert.equal(tool.mode,null);
assert.equal(tool.points.length,0);
""", encoding="utf-8")
    subprocess.run([node, str(harness)], check=True)


def _run_measure(tmp_path, name, body):
    node = shutil.which("node")
    if not node:
        pytest.skip("Studio JavaScript behavior requires Node.js")
    module = files("cad_skill_core.web_assets").joinpath("assets/studio/measure.js").read_text(encoding="utf-8")
    assert module in render_studio_html()
    harness = tmp_path / name
    harness.write_text(module + '\nconst assert = require("node:assert/strict");\n' + body, encoding="utf-8")
    subprocess.run([node, str(harness)], check=True)


def test_measurement_snaps_inside_blocks_and_dimensions_but_not_hatch_or_text(tmp_path):
    _run_measure(tmp_path, "blocks.cjs", r"""
const primitives = [
  {k:"seg", h:"I", l:"0", d:[10,10,20,10]},          // LINE inside a block reference
  {k:"poly", h:"I", l:"0", pts:[[40,40],[50,40],[50,50]]},
  {k:"circle", h:"I", l:"0", d:[70,70,3]},
  {k:"arc", h:"I", l:"0", d:[100,0,10,0,90]},
  {k:"seg", h:"D", l:"DIM", d:[0,-20,30,-20]},        // dimension line
  {k:"solid", h:"D", l:"DIM", pts:[[0,-20],[2,-19],[2,-21]]},
  {k:"seg", h:"H", l:"HATCH", d:[200,200,210,210]},   // hatch pattern stroke
  {k:"text", h:"T", l:"TXT", x:300, y:300, s:3, t:"NOTE"},
  {k:"seg", h:"T2", l:"TXT", d:[400,400,410,400]},    // stroke under a TEXT root
];
const scene = {units:4, entities_meta:{I:{t:"INSERT"}, D:{t:"DIMENSION"}, H:{t:"HATCH"},
  T:{t:"TEXT"}, T2:{t:"MTEXT"}}};
const tool = new StudioMeasurement(() => primitives, () => true);
const cam = {scale:1, panX:0, panY:0};
const at = (x, y, opts) => tool.nearest(x, -y, cam, opts);
tool.start("distance", scene);
assert.deepEqual([at(11,10).x, at(11,10).y, at(11,10).kind], [10,10,"端点"]);
assert.equal(at(11,10).primitive.h, "I");
assert.deepEqual([at(51,49).x, at(51,49).y, at(51,49).kind], [50,50,"顶点"]);
assert.equal(at(71,71).kind, "圆心");
assert.deepEqual([at(101,9).x, at(101,9).y], [100,10]);       // arc end at 90°
assert.equal(at(29,-20).x, 30);                                // dimension line end
assert.equal(at(205,205), null);
assert.equal(at(200,200), null);                               // hatch excluded
assert.equal(at(300,300), null);                               // text primitive
assert.equal(at(400,400), null);                               // TEXT/MTEXT root excluded
// Tolerance is 9 screen pixels regardless of zoom.
const zoom = {scale:100, panX:0, panY:0};
assert.equal(tool.nearest(10*100+8, -10*100, zoom).x, 10);
assert.equal(tool.nearest(10*100+10, -10*100, zoom), null);
// Measuring between block geometry and a dimension point, in drawing units.
assert.equal(tool.pick(11, -10, cam), true);
assert.match(tool.readout(), /选择终点 · 端点 #I/);
tool.hover = at(29,-20);
assert.match(tool.readout(), /距离 36\.056 mm \(ΔX 20 mm, ΔY 30 mm\)/); // live distance
assert.equal(tool.pick(29, 20, cam), true);
assert.match(tool.readout(), /^距离 36\.056 mm \(ΔX 20 mm, ΔY 30 mm\) · 点击开始下一次测量$/);
""")


def test_measurement_free_point_and_unit_labels(tmp_path):
    _run_measure(tmp_path, "free.cjs", r"""
const primitives = [{k:"seg", h:"A", l:"0", d:[0,0,10,0]}];
const scene = {units:0, entities_meta:{A:{t:"LINE"}}};
const cam = {scale:2, panX:0, panY:0};
const plain = new StudioMeasurement(() => primitives, () => true);
plain.start("distance", scene);
assert.doesNotMatch(plain.readout(), /Shift/);   // hint only when the host wires Shift
assert.equal(plain.pick(100, -100, cam), false);  // no snap, no free point by default
const tool = new StudioMeasurement(() => primitives, p => p.l !== "hidden", {freePoint:true});
tool.start("distance", scene);
assert.match(tool.readout(), /按住 Shift 取任意点/);
assert.equal(tool.pick(1, 0, cam, {free:true}).valueOf(), true); // snaps first, even with Shift
assert.deepEqual([tool.points[0].x, tool.points[0].y, tool.points[0].kind], [0, 0, "端点"]);
assert.equal(tool.pick(60, -80, cam, {free:true}), true);         // raw cursor (30,40)
assert.deepEqual([tool.points[1].x, tool.points[1].y, tool.points[1].kind, tool.points[1].primitive],
  [30, 40, "自由点", null]);
assert.match(tool.readout(), /距离 50 图纸单位/);
tool.syncScene(scene); // free points have no primitive; must not throw or drop
assert.equal(tool.points.length, 2);
tool.start("distance", scene);
tool.hover = tool.nearest(60, -80, cam, {free:true});
assert.match(tool.readout(), / · 自由点 · Esc 退出$/);
assert.equal(StudioMeasurement.unit(4), "mm");
assert.equal(StudioMeasurement.unit("4"), "mm");
assert.equal(StudioMeasurement.unit("mm"), "mm");
assert.equal(StudioMeasurement.unit("unitless"), "图纸单位");
assert.equal(StudioMeasurement.unit(0), "图纸单位");
assert.equal(StudioMeasurement.unit(undefined), "图纸单位");
""")
