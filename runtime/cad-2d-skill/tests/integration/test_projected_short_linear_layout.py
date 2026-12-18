"""A short projected dimension can put its rendered text back inside the view."""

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


def test_projected_text_clears_contour_without_moving_the_measured_features(tmp_path):
    # The broad end is at the top. The short bottom edge sits under the
    # automatic text location of a 23.92 dimension on its first track.
    depth = 23.9165
    entities, indices = [], {}
    for name, vertices in (
        ("front", [(7, 0), (17, 0), (24, 30), (0, 30)]),
        ("top", [(0, 0), (24, 0), (24, depth), (0, depth)]),
        ("left", [(7, 0), (17, 0), (depth, 30), (0, 30)]),
    ):
        indices[name] = [len(entities)]
        entities.append(dict(kind="polyline", layer="OUTLINE", closed=True, vertices=vertices, source_id="s"))
    spec = DrawingSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "Projection", "drawing_number": "P-01", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1", "title_block_language": "en"},
        "requirements": {"views": list(indices), "technical_notes": [], "material": None},
        "geometry": {
            "parameters": {"projected_from_3d_file": "part.step"},
            "entities": entities, "view_entity_indices": indices,
        },
        "dimensions": [
            dict(kind="linear", orientation=axis, value=value, owner_view=view, source_id="s", origin="derived")
            for view, axis, value in (
                ("front", "horizontal", 24), ("front", "vertical", 30), ("left", "horizontal", 23.92),
            )
        ],
        "provenance": [{"id": "s", "file": "part.step", "locator": "mesh", "confidence": 1.0}],
    })
    std = load_standard("gb-mechanical")
    fonts = _resolve_fonts(spec, PipelineOptions(run_autocad=False))
    source = tmp_path / "source.dxf"
    write_dxf(spec, std, fonts, source)
    doc = ezdxf.readfile(source)
    plan = plan_layout(spec, std)
    final = apply_annotations(doc, plan, spec, std, fonts)
    clean = tmp_path / "clean.dxf"
    doc.saveas(clean)
    assert inspect_drawing(spec, clean, final, std, fonts).passed
    assert all(v.scale == 1 for v in final.views)
    for before, after in zip(plan.annotations, final.annotations, strict=True):
        if before.owner_view == "front" and before.kind == "dimension":
            assert after.points == before.points

    doc = ezdxf.readfile(clean)
    _, _, side = doc.modelspace().query("DIMENSION")
    contour = bbox.extents([doc.modelspace().query('LWPOLYLINE[layer=="OUTLINE"]')[-1]])
    assert side.dxf.text == "<>"
    assert side.get_measurement() == pytest.approx(depth)
    assert tuple(side.dxf.defpoint2)[:2] == pytest.approx((contour.extmin.x, contour.extmax.y))
    assert tuple(side.dxf.defpoint3)[:2] == pytest.approx((contour.extmax.x, contour.extmax.y))
    text, = (e for e in side.virtual_entities() if e.dxftype() == "MTEXT")
    assert text.text == "23.92"
    assert bbox.extents([text]).extmax.y < contour.extmin.y

    # Put only the glyphs back across the contour. A fresh audit must reject it.
    label, = doc.blocks[side.dxf.geometry].query("MTEXT")
    label.translate(0, contour.extmin.y - text.dxf.insert.y, 0)
    bad = tmp_path / "crossing.dxf"
    doc.saveas(bad)
    report = inspect_drawing(spec, bad, final, std, fonts)
    assert any(issue.code == "LAYOUT_VIEW_COLLISION" for issue in report.issues)
