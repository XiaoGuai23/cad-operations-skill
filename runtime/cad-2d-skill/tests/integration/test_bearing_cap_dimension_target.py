"""The bearing cap spigot is dimensioned on its existing shoulder."""
from collections import Counter
import json

import ezdxf
import pytest

from cad_skill_core.documents.spec_compiler import compile_spec_from_files
from cad_skill_core.geometry.parametric import verify_orthographic_consistency
from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance
from cad_skill_core.pipeline import PipelineOptions, run_task


def test_bearing_cap_keeps_one_closed_outline_and_one_spigot_target(tmp_path):
    source = tmp_path / "input" / "brief.md"
    source.parent.mkdir()
    (tmp_path / "work").mkdir()
    source.write_text(
        "# 轴承透盖\n图号：CAP-DIM\n材料：HT200\n外径：130 mm\n止口直径：90 mm\n内孔：42 mm\n"
        "高度：32 mm\n厚度：12 mm\n节圆直径：110 mm\n安装孔：6×Φ9\n",
        encoding="utf-8",
    )
    spec = compile_spec_from_files([source], output_path=tmp_path / "work/drawing-spec.json")
    geometry = spec.geometry
    assert verify_orthographic_consistency(geometry.entities, geometry.view_entity_indices) == []
    spigot, = [d for d in spec.dimensions if d.param_key == "spigot_diameter"]
    assert spigot.owner_view == "left" and spigot.orientation == "horizontal"
    assert spigot.target_entity_index in geometry.view_entity_indices["left"]
    target = geometry.entities[spigot.target_entity_index]
    assert (target.start, target.end) == ((-45, 12), (45, 12))

    run_task(tmp_path, PipelineOptions(run_autocad=False))
    path = tmp_path / "output/drawing.dxf"
    doc = ezdxf.readfile(path)
    msp = doc.modelspace()
    dims = list(msp.query("DIMENSION"))
    assert len(dims) == 6
    dim, = [e for e in dims if e.dxf.text == "⌀90"]
    p, q = dim.dxf.defpoint2, dim.dxf.defpoint3
    assert dim.dxf.angle == 0 and dim.get_measurement() == pytest.approx(90)
    assert (q.x - p.x, q.y - p.y) == pytest.approx((90, 0))
    # Read the projected left view independently of the source model and handles.
    outlines = msp.query('LWPOLYLINE[layer=="OUTLINE"]')
    left = max(outlines, key=lambda poly: min(x for x, _ in poly.get_points("xy")))
    assert left.closed and len(left) == 8
    segments = Counter()
    for line in [*left.virtual_entities(), *msp.query('LINE[layer=="OUTLINE"]')]:
        segments[tuple(sorted((tuple(line.dxf.start), tuple(line.dxf.end))))] += 1
    assert segments[tuple(p), tuple(q)] == 1
    assert segments[((p.x, p.y + 20, 0), (q.x, q.y + 20, 0))] == 1
    low = min(y for _, y in left.get_points("xy"))
    assert p.y - low == pytest.approx(12)
    style = dim.get_dim_style().dxf
    assert low - dim.dxf.defpoint.y > style.dimtxt
    extensions = [e for e in dim.get_geometry_block().query("LINE") if e.dxf.start.x == e.dxf.end.x]
    assert sorted(e.dxf.start.x for e in extensions) == pytest.approx([p.x, q.x])
    for edge in extensions:
        assert p.y - edge.dxf.start.y == pytest.approx(style.dimexo)
        assert dim.dxf.defpoint.y - edge.dxf.end.y == pytest.approx(style.dimexe)
    rules = tmp_path / "quality.json"
    rules.write_text(json.dumps({
        "schema": "cad-drawing-quality/v1", "visual_gate": True,
        "dimensions": {"minimum_count": 6, "absolute_mm": 0.01, "relative": 0},
    }), encoding="utf-8")
    report = run_unified_acceptance(path, quality_rules=rules, run_native_delivery=False)
    evidence = report["checks_by_id"]["drawing_quality"]["evidence"]
    assert report["status"] == "passed", (report["summary"], evidence)
    row, = [d for d in evidence["observations"]["dimensions"] if d["handle"] == dim.dxf.handle]
    assert len(row["edge_candidates"]) == 1
    assert doc.entitydb[row["edge_candidates"][0]].dxftype() == "LINE"
