"""Rendered radial text must stay readable over a projected view's hidden edges."""

from dataclasses import replace

import ezdxf
from ezdxf import bbox
import pytest

from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.inspection import inspect_drawing
from cad_skill_core.layout.annotations import apply_annotations
from cad_skill_core.layout.plan import plan_layout
from cad_skill_core.pipeline import PipelineOptions, _resolve_fonts
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards.profile import load_standard
from cad_skill_core.web_assets import resolve_knowledge_dir


@pytest.mark.parametrize("kind,value", [("diameter", 14.2876), ("radius", 7.1438)])
def test_hidden_edge_reroutes_radial_text_and_is_checked_on_readback(tmp_path, kind, value):
    spec = DrawingSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "Projection", "drawing_number": "P-01", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "en"},
        "requirements": {"views": ["front"], "technical_notes": [], "material": None},
        "geometry": {
            "parameters": {"projected_from_3d_file": "sample.step"},
            "entities": [
                {"kind": "circle", "layer": "OUTLINE", "center": [0, 0], "radius": 7.1438, "source_id": "s"},
                {"kind": "polyline", "layer": "OUTLINE", "closed": True, "source_id": "s",
                 "vertices": [[-60, -50], [60, -50], [60, 50], [-60, 50]]},
                {"kind": "line", "layer": "HIDDEN", "start": [5, 16.4], "end": [55, 16.4], "source_id": "s"},
            ],
            "view_entity_indices": {"front": [0, 1, 2]},
        },
        "dimensions": [{"kind": kind, "orientation": kind, "value": value, "owner_view": "front",
                        "source_id": "s", "target_entity_index": 0, "origin": "derived"}],
        "annotations": [],
        "parts_list": [],
        "provenance": [{"id": "s", "file": "sample.step", "locator": "mesh", "confidence": 1.0}],
        "validation": {"missing": [], "conflicts": [], "assumptions": []},
    })
    std = load_standard(resolve_knowledge_dir() / "standards" / "gb-mechanical.yaml")
    fonts = _resolve_fonts(spec, PipelineOptions())
    source = tmp_path / "source.dxf"
    write_dxf(spec, std, fonts, source)
    doc = ezdxf.readfile(source)
    plan = plan_layout(spec, std)
    # The first candidate's text lies on the hidden segment to the right.
    plan = replace(plan, annotations=tuple(
        replace(a, points=(a.points[0], (45.0, 16.0))) if a.kind == "dimension" else a
        for a in plan.annotations
    ))
    final = apply_annotations(doc, plan, spec, std, fonts)
    clean = tmp_path / "clean.dxf"
    doc.saveas(clean)
    assert inspect_drawing(spec, clean, final, std, fonts).passed
    doc = ezdxf.readfile(clean)
    model = doc.modelspace()
    dim, = model.query("DIMENSION")
    edge, = model.query('LINE[layer=="HIDDEN"]')
    circle, = model.query("CIRCLE")
    text, = (e for e in dim.virtual_entities() if e.dxftype() == "MTEXT")
    box = bbox.extents([text])
    assert dim.get_measurement() == pytest.approx(value)
    assert str(value) in text.text
    assert (edge.dxf.start - circle.dxf.center).xy.isclose((5, 16.4))
    assert (edge.dxf.end - circle.dxf.center).xy.isclose((55, 16.4))
    assert box.extmin.y < edge.dxf.start.y < box.extmax.y
    assert box.extmax.x < edge.dxf.start.x

    # Reflect only the hidden segment, recreating the collision in a saved DXF.
    edge.translate(-60, 0, 0)
    assert edge.dxf.start.x < box.extmin.x < box.extmax.x < edge.dxf.end.x
    bad = tmp_path / "crossing.dxf"
    doc.saveas(bad)
    issues = inspect_drawing(spec, bad, final, std, fonts).issues
    assert any(issue.code == "LAYOUT_VIEW_COLLISION" and issue.repairable for issue in issues)
