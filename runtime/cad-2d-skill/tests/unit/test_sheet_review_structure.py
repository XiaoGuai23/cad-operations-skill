"""Sheet checks use DXF geometry and native dimensions, without a desktop CAD."""
from __future__ import annotations

import ezdxf
import pytest

from cad_skill_core.geometry.dxf_writer import _emit_entity
from cad_skill_core.inspection.sheet_review import inspect_sheet
from cad_skill_core.schema.models import DrawingSpec


def _part(*features, mapped=True):
    outline = dict(kind="polyline", closed=True, vertices=[[0, 0], [80, 0], [80, 60], [0, 60]])
    entities = [dict(source_id="s", layer="OUTLINE", **row) for row in (outline, *features)]
    spec = {
        "schema_version": "1.0",
        "project": {"name": "plate", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1"},
        "requirements": {"views": ["front"]},
        "geometry": {"entities": entities},
        "provenance": [{"id": "s", "file": "sample", "locator": "1", "confidence": 1}],
    }
    if mapped:
        spec["geometry"]["view_entity_indices"] = {"front": list(range(len(entities)))}
    doc = ezdxf.new("R2018")
    for item in DrawingSpec.model_validate(spec).geometry.entities:
        _emit_entity(doc.modelspace(), item)
    return doc, spec


def _codes(doc, spec, *, controlled=False):
    DrawingSpec.model_validate(spec)
    report = inspect_sheet(doc, spec, formal=True, name="part.dxf", controlled=controlled)
    return [issue["code"] for issue in report["issues"]]


@pytest.mark.parametrize("kind", ["arc", "circular"])
@pytest.mark.parametrize("field", ["center", "radius", "start_angle", "end_angle"])
def test_scaled_translated_crossing_zero_arc_preserves_actual_span(kind, field):
    arc = dict(kind=kind, radius=10, center=[35, 30], start_angle=325)
    if kind == "arc":
        arc["end_angle"] = 410
    else:
        arc["sweep"] = 85
    doc, spec = _part(arc)
    for e in doc.modelspace():
        e.scale_uniform(0.5)
        e.translate(8, 15, 0)
    actual = doc.modelspace()[1]
    actual.dxf.end_angle %= 360
    assert not _codes(doc, spec, controlled=True)
    setattr(actual.dxf, field, {"center": (30, 31), "radius": 2, "start_angle": 300, "end_angle": 25}[field])
    assert "REQUIRED_FEATURE_CHANGED" in _codes(doc, spec)


@pytest.mark.parametrize("kind", ["contour", "polyline"])
@pytest.mark.parametrize("edit", ["open", "shorter", "bulge", "vertex"])
def test_closed_edges_and_curve_direction_are_required(kind, edit):
    points = [[20, 15], [35, 15], [35, 30], [20, 30]]
    item = dict(kind=kind, closed=True, vertices=points)
    if kind == "contour":
        item = dict(kind=kind, vertices=[dict(point=p, bulge=0.25 if i == 0 else 0) for i, p in enumerate(points)])
    doc, spec = _part(item)
    assert not _codes(doc, spec)
    edge = doc.modelspace()[1]
    if edit == "open":
        edge.closed = False
    elif edit == "shorter":
        edge.set_points(points[:2])
    elif edit == "bulge":
        edge[0] = (*points[0], 0, 0, -0.25)
    else:
        edge[1] = (36, 15)
    assert "REQUIRED_FEATURE_CHANGED" in _codes(doc, spec)


def test_single_view_without_mapping_still_binds_hole_position():
    doc, spec = _part(dict(kind="circle", center=[30, 20], radius=7), mapped=False)
    assert not _codes(doc, spec)
    doc.modelspace()[1].translate(2, 0, 0)
    assert "REQUIRED_FEATURE_CHANGED" in _codes(doc, spec)


def _size(spec, value, orientation, target=1, owner="front"):
    spec.setdefault("dimensions", []).append(dict(
        source_id="s", value=value, kind="linear" if orientation in ("horizontal", "vertical", "aligned") else orientation,
        owner_view=owner, target_entity_index=target, orientation=orientation,
    ))


@pytest.mark.parametrize("orientation", ["diameter", "radius"])
def test_equal_measurement_on_another_hole_does_not_match(orientation):
    doc, spec = _part(*(dict(kind="circle", center=[x, 20], radius=5) for x in (20, 60)))
    _size(spec, 10 if orientation == "diameter" else 5, orientation)
    msp = doc.modelspace()
    add = msp.add_diameter_dim if orientation == "diameter" else msp.add_radius_dim
    dim = add(center=(20, 20), radius=5, angle=20)
    dim.render()
    assert not _codes(doc, spec)
    msp.delete_entity(dim.dimension)
    add(center=(60, 20), radius=5, angle=20).render()
    assert "REQUIRED_MEASUREMENT_MISSING" in _codes(doc, spec)


@pytest.mark.parametrize("orientation", ["horizontal", "vertical", "aligned"])
def test_equal_linear_size_must_span_its_assigned_edge(orientation):
    end = {"horizontal": [26, 20], "vertical": [20, 26], "aligned": [23.6, 24.8]}[orientation]
    doc, spec = _part(dict(kind="line", start=[20, 20], end=end))
    _size(spec, 6, orientation)
    msp = doc.modelspace()
    def draw(dx):
        dim = msp.add_aligned_dim((20 + dx, 20), (end[0] + dx, end[1]), 4)
        dim.render()
        return dim.dimension
    dim = draw(0)
    assert not _codes(doc, spec)
    msp.delete_entity(dim)
    draw(24)
    assert "REQUIRED_MEASUREMENT_MISSING" in _codes(doc, spec)


def test_non_mechanical_sheet_without_mechanical_mapping_or_dimensions():
    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (30, 0), dxfattribs={"layer": "供水管"})
    result = inspect_sheet(doc, {"requirements": {"views": ["系统原理图"]}},
                           formal=True, name="供水.dxf", controlled=False)
    assert result["issues"] == []


def test_unspecified_target_never_assumes_first_edge():
    doc, spec = _part(dict(kind="line", start=[20, 20], end=[26, 20]))
    _size(spec, 6, "horizontal", target=None, owner=None)
    doc.modelspace().add_aligned_dim((40, 30), (46, 30), 5).render()
    assert not _codes(doc, spec)


def test_linear_origins_can_be_projected_to_owner_boundary():
    doc, spec = _part(dict(kind="line", start=[20, 20], end=[26, 20]))
    _size(spec, 6, "horizontal")
    doc.modelspace().add_aligned_dim((20, 0), (26, 0), 5).render()
    assert not _codes(doc, spec)


def _two_views():
    doc, spec = _part(dict(kind="polyline", closed=True, vertices=[[0, 0], [80, 0], [80, 20], [0, 20]]))
    spec["requirements"]["views"] = ["front", "top"]
    spec["geometry"]["view_entity_indices"] = {"front": [0], "top": [1]}
    doc.modelspace()[1].translate(0, -40, 0)
    return doc, spec


def test_equal_size_wrong_owner_fails_without_a_target_index():
    doc, spec = _two_views()
    _size(spec, 80, "horizontal", target=None, owner="front")
    msp = doc.modelspace()
    dim = msp.add_aligned_dim((0, 0), (80, 0), 6)
    dim.render()
    assert not _codes(doc, spec)
    msp.delete_entity(dim.dimension)
    msp.add_aligned_dim((0, -40), (80, -40), 6).render()
    assert "REQUIRED_MEASUREMENT_MISSING" in _codes(doc, spec)


def test_explicit_first_angle_projection_cannot_be_flipped():
    doc, spec = _two_views()
    assert not _codes(doc, spec)
    doc.modelspace()[1].translate(0, 120, 0)
    assert "PROJECTION_POSITION" in _codes(doc, spec)


@pytest.mark.parametrize("item", [
    dict(kind="arc", center=[10, 15], radius=38, start_angle=35, end_angle=206),
    dict(kind="contour", vertices=[dict(point=p, bulge=-0.45 if i == 1 else 0)
                                   for i, p in enumerate([[0, 0], [50, 0], [50, 10], [0, 10]])]),
])
def test_a_view_bounded_by_arcs_uses_true_extrema(item):
    doc, spec = _part(item, mapped=False)
    del spec["geometry"]["entities"][0]
    doc.modelspace().delete_entity(doc.modelspace()[0])
    assert not _codes(doc, spec)


@pytest.mark.parametrize("feature", [
    {"kind": "ARC", "start_angle": 15, "end_angle": 90},
    {"kind": "ARC", "sweep": 300},
    {"kind": "LWPOLYLINE", "closed": True},
])
def test_explicit_external_feature_cannot_ignore_arc_or_closure(feature):
    doc = ezdxf.new()
    msp = doc.modelspace()
    msp.add_arc((0, 0), 10, 10, 90)
    msp.add_lwpolyline([(10, 0), (25, 0), (25, 20)])
    spec = {"sheet_contract": {"features": [feature]}}
    report = inspect_sheet(doc, spec, formal=True, name="part.dxf", controlled=False)
    assert "MISSING_STRUCTURE" in [issue["code"] for issue in report["issues"]]
