"""Registration of orthographic views produced by the external 3D projector."""

import pytest

from cad_skill_core.layout import LayoutOverflowError, plan_layout
from cad_skill_core.schema.models import DrawingSpec
from cad_skill_core.standards import load_standard


def _projection(width, depth, height, scale, *, circular_plan=False):
    entities, indices = [], {}
    for name, w, h in (("front", width, height), ("top", width, depth), ("left", depth, height)):
        start = len(entities)
        if name == "top" and circular_plan:
            entities.append(dict(kind="circular", center=[w / 2, h / 2], radius=w / 2))
        else:
            corners = [(0, 0), (w, 0), (w, h), (0, h), (0, 0)]
            entities.extend(dict(kind="line", start=a, end=b) for a, b in zip(corners, corners[1:]))
        indices[name] = list(range(start, len(entities)))
    return DrawingSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "Projected part", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": scale},
        "requirements": {"views": list(indices), "technical_notes": [{"text": "Check drawing.", "source_id": "p"}]},
        "geometry": {
            "parameters": {"projected_from_3d_file": "part.step"},
            "entities": [dict(e, source_id="p", layer="OUTLINE") for e in entities],
            "view_entity_indices": indices,
        },
        "dimensions": [
            dict(kind="linear", source_id="p", value=w, owner_view=view, orientation=orientation, origin="derived")
            for view, orientation, w in (
                ("front", "horizontal", width), ("front", "vertical", height), ("left", "horizontal", depth)
            )
        ],
        "provenance": [{"id": "p", "file": "part.step", "locator": "3D-BRep/Mesh", "confidence": 1.0}],
    })


@pytest.mark.parametrize(("width", "depth", "height", "scale", "circle"), [
    (304.8, 97.79, 247.65, "1:2", False),
    (311.6059, 135.89, 222.7059, "1:2", False),
    (90, 90, 45, "1:1", True),
])
def test_projected_views_keep_shared_axes_after_title_clearance(width, depth, height, scale, circle):
    spec = _projection(width, depth, height, scale, circular_plan=circle)
    standard = load_standard("gb-mechanical")
    plan = plan_layout(spec, standard)
    views = {view.name: view for view in plan.views}
    front, top, left = (views[name].geometry_bounds for name in ("front", "top", "left"))
    assert (front.min_y, front.max_y) == pytest.approx((left.min_y, left.max_y), abs=1e-8)
    assert (front.min_x, front.max_x) == pytest.approx((top.min_x, top.max_x), abs=1e-8)
    assert left.min_x > front.max_x and top.max_y < front.min_y
    for view in plan.views:
        for zone in (plan.title_block_bounds, plan.technical_note_bounds, plan.parts_list.bounds):
            assert view.bounds.clearance_to(zone) >= standard.spacing.view_gap_mm - 1e-9


@pytest.mark.parametrize("size", [(175, 188, 25), (195, 22, 185)])
def test_fixed_scale_rejects_unaligned_side_and_suggests_feasible_scale(size):
    spec = _projection(*size, "1:1")
    standard = load_standard("gb-mechanical")
    with pytest.raises(LayoutOverflowError) as caught:
        plan_layout(spec, standard)
    assert spec.sheet.scale == "1:1"
    assert caught.value.suggested_scale == "1:2"
    spec.sheet.scale = caught.value.suggested_scale
    views = {v.name: v for v in plan_layout(spec, standard).views}
    assert views["front"].geometry_bounds.min_y == pytest.approx(views["left"].geometry_bounds.min_y)
