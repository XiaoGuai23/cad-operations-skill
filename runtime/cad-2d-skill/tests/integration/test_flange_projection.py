"""Check the actual sheet coordinates after view placement and DXF publication."""
import ezdxf
import pytest
from ezdxf import bbox

from cad_skill_core.documents import compile_spec_from_files
from cad_skill_core.inspection.visual_gate import run_visual_containment_gate
from cad_skill_core.pipeline import PipelineOptions, run_task


@pytest.mark.parametrize(("od", "bore", "thickness", "pitch", "holes", "diameter", "denominator"), [
    (80, 26, 12, 60, 6, 8, 1),
    (140, 46, 18, 104, 4, 12, 1),
    (140, 46, 18, 104, 6, 12, 1),
    (140, 12, 18, 104, 4, 12, 1),
    (280, 92, 36, 208, 8, 24, 2),
])
def test_flange_sheet_projection(tmp_path, od, bore, thickness, pitch, holes, diameter, denominator):
    brief = tmp_path / "flange.md"
    brief.write_text(
        f"# 法兰\n外径 {od} mm，内孔直径 {bore} mm，厚度 {thickness} mm，"
        f"螺栓孔节圆直径 {pitch} mm，{holes} 个直径 {diameter} mm 的均布通孔。材料 45钢。\n"
        f"图号：FL-{od}\n比例 1:{denominator}\n",
        encoding="utf-8",
    )
    spec = tmp_path / "spec.json"
    compile_spec_from_files([brief], enable_preferences=False, output_path=spec)
    task = tmp_path / "task"
    run_task(spec, task, options=PipelineOptions(run_autocad=False))
    path = task / "output/drawing.dxf"
    doc = ezdxf.readfile(path)
    assert doc.units == 4
    model = doc.modelspace()
    front, left = sorted(
        (bbox.extents([e]) for e in model.query('LWPOLYLINE[layer=="OUTLINE"]')),
        key=lambda box: box.extmin.x,
    )
    circles = model.query('CIRCLE[layer=="OUTLINE"]')
    assert len(circles) == 2 + holes
    top = bbox.extents([max(circles, key=lambda e: e.dxf.radius)])
    assert top.extmax.y < front.extmin.y and front.extmax.x < left.extmin.x
    assert (front.extmin.x, front.extmax.x) == pytest.approx((top.extmin.x, top.extmax.x), abs=0.01)
    assert (front.extmin.y, front.extmax.y) == pytest.approx((left.extmin.y, left.extmax.y), abs=0.01)
    assert (top.size.y, left.size.x, front.size.y) == pytest.approx(
        (od / denominator, od / denominator, thickness / denominator), abs=0.01,
    )
    dims = model.query("DIMENSION")
    assert len(dims) == 6
    assert sorted(e.get_measurement() * denominator for e in dims) == pytest.approx(
        sorted([od, od, thickness, pitch, diameter, bore]), abs=0.01,
    )
    assert sorted(e.dxf.text for e in dims) == sorted([
        f"⌀{od}", f"⌀{od}", str(thickness), f"⌀{pitch}", f"{holes}×⌀{diameter}", f"⌀{bore}",
    ])
    # Left-view hole walls are projections of the plan, including the holes
    # on the horizontal diameter. Coincident edges must be drawn only once.
    walls = {
        round((c.dxf.center.y - top.center.y) + sign * c.dxf.radius, 5)
        for c in circles if c.dxf.radius < top.size.x / 2 - 0.01
        for sign in (-1, 1)
    }
    hidden = model.query('LINE[layer=="HIDDEN"]')
    assert sorted(e.dxf.start.x - left.center.x for e in hidden) == pytest.approx(sorted(walls), abs=0.0001)
    for e in hidden:
        assert e.dxf.start.x == pytest.approx(e.dxf.end.x)
        assert (e.dxf.start.y, e.dxf.end.y) == pytest.approx((left.extmin.y, left.extmax.y))

    # Both OD callouts are part of this three-view template. The one in
    # plan must extend from circle tangencies, not its bounding-box corners.
    rim = next(d for d in dims if d.dxf.text == f"⌀{od}" and d.dxf.defpoint.y < top.extmin.y)
    for p, x in zip((rim.dxf.defpoint2, rim.dxf.defpoint3), (top.extmin.x, top.extmax.x)):
        assert (p.x, p.y) == pytest.approx((x, top.center.y))
    axes = model.query('LINE[layer=="CENTER"]')
    assert not any(abs(e.dxf.start.y - front.extmin.y) < 0.001
                   and abs(e.dxf.end.y - front.extmin.y) < 0.001 for e in axes)
    pitch_dim = next(d for d in dims if d.dxf.text == f"⌀{pitch}")
    for p in (pitch_dim.dxf.defpoint2, pitch_dim.dxf.defpoint3):
        assert any(e.dxf.start.isclose(p) and e.dxf.end.x == pytest.approx(p.x) for e in axes)
    gate = run_visual_containment_gate(path)
    assert gate["passed"], gate
    x0, y0, x1, y1 = gate["inner_border_mm"]
    bounds = bbox.extents(e for e in model if e.dxf.layer not in {"FRAME", "THIN"})
    assert x0 < bounds.extmin.x < bounds.extmax.x < x1
    assert y0 < bounds.extmin.y < bounds.extmax.y < y1
