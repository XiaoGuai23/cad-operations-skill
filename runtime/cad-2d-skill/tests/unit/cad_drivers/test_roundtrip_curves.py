"""Read back real DXFs whose counts and overall extents cannot reveal lost detail."""

from math import tau

import ezdxf
import pytest

from cad_skill_core.cad_drivers import roundtrip


def _pair(tmp_path, draw):
    paths = [tmp_path / name for name in ("source.dxf", "readback.dxf")]
    for changed, path in enumerate(paths):
        doc = ezdxf.new("R2018")
        doc.layers.add("Outline")
        doc.layers.add("Thin")
        doc.modelspace().add_line((-1000, -1000), (1000, 1000))
        draw(doc, bool(changed))
        doc.saveas(path)
    report = roundtrip.verify_dxf_structural_equivalence(*paths, compare_edit_geometry=True)
    for field in ("entity_counts", "extents_mm"):
        assert report.before_summary[field] == report.after_summary[field]
    return report


def _require_changed(report):
    assert report.status == "failed"
    assert any(issue.code == "ROUNDTRIP_EDIT_GEOMETRY_CHANGED" and issue.severity == "error"
               for issue in report.issues)
    assert report.before_summary["edit_geometry_digest"] != report.after_summary["edit_geometry_digest"]


def test_collapsed_ellipse_array_fails_with_same_count_and_frame(tmp_path):
    def draw(doc, changed):
        for i in range(120):
            center = (0, 0) if changed else (10 * (i % 12), 10 * (i // 12))
            doc.modelspace().add_ellipse(center, (3, 0), ratio=0.5)

    _require_changed(_pair(tmp_path, draw))


@pytest.mark.parametrize("end", [0.0, tau])
def test_ellipse_full_turn_is_distinct_from_zero_sweep(tmp_path, end):
    def draw(doc, changed):
        block = doc.blocks.new("Guide")
        block.add_ellipse((0, 0), (6, 0), 0.5, 0.0, end if changed else tau)

    report = _pair(tmp_path, draw)
    if end == 0.0:
        _require_changed(report)
    else:
        assert report.status == "passed"


@pytest.mark.parametrize("field", ["axis", "ratio", "start", "end", "normal", "layer"])
def test_elliptical_arcs_in_named_block(tmp_path, field):
    def draw(doc, changed):
        block = doc.blocks.new("Hub")
        ellipse = block.add_ellipse((10, 10), (4, 0), 0.5, 0.2, 4.0, dxfattribs={"layer": "Outline"})
        doc.modelspace().add_blockref("Hub", (100, 100))
        if changed:
            key, value = {
                "axis": ("major_axis", (0, 4)), "ratio": ("ratio", 0.6),
                "start": ("start_param", 0.3), "end": ("end_param", 3.0),
                "normal": ("extrusion", (0, 0, -1)), "layer": ("layer", "Thin"),
            }[field]
            setattr(ellipse.dxf, key, value)

    _require_changed(_pair(tmp_path, draw))


@pytest.mark.parametrize("field", ["control", "fit", "knot", "weight", "tangent", "closed", "layer"])
def test_spline_shape_and_edit_controls(tmp_path, field):
    def draw(doc, changed):
        space = doc.layouts.get("Layout1")
        points = [(0, 0, 0), (1, 2, 0), (3, 3, 0), (5, 0, 0), (6, 2, 0)]
        if changed and field in {"control", "fit"}:
            points[2] = (3, 4, 0)
        if field in {"fit", "tangent"}:
            spline = space.add_spline(points)
            if field == "tangent":
                spline.dxf.start_tangent = (0, 1, 0) if changed else (1, 0, 0)
                spline.dxf.end_tangent = (1, 0, 0)
        else:
            spline = space.add_rational_spline(points, [1, 1, 2, 1, 1])
            if changed and field == "knot":
                spline.knots[4] = 0.75
            if changed and field == "weight":
                spline.weights[2] = 1.5
            if changed and field == "closed":
                spline.closed = True
            if changed and field == "layer":
                spline.dxf.layer = "Thin"

    _require_changed(_pair(tmp_path, draw))


@pytest.mark.parametrize("field", ["vertex", "z", "bulge", "width", "default_width", "elevation",
                                   "thickness", "closed", "layer", "face"])
def test_classic_polyline_preserves_vertices_and_connectivity(tmp_path, field):
    def draw(doc, changed):
        space = doc.modelspace()
        if field == "face":
            face = space.add_polyface()
            face.append_face([(0, 0, 0), (4, 0, 0), (4, 4, 0), (0, 4, 0)])
            if changed:
                face.vertices[-1].dxf.vtx1 = -2  # Same vertex, edge is now invisible.
        elif field == "z":
            space.add_polyline3d([(0, 0, 0), (1, 2, 1 if changed else 0), (3, 2, 0)])
        else:
            poly = space.add_polyline2d([(0, 0), (2, 3), (4, 0)])
            if changed:
                owner, key, value = {
                    "vertex": (poly.vertices[1], "location", (2, 4)),
                    "bulge": (poly.vertices[0], "bulge", 0.25),
                    "width": (poly.vertices[0], "end_width", 1.25),
                    "default_width": (poly, "default_start_width", 1.25),
                    "elevation": (poly, "elevation", (0, 0, 2)),
                    "thickness": (poly, "thickness", 2),
                    "closed": (poly, "flags", 1),
                    "layer": (poly, "layer", "Thin"),
                }[field]
                setattr(owner.dxf, key, value)

    _require_changed(_pair(tmp_path, draw))


@pytest.mark.parametrize("kind", ["LINE", "ELLIPSE", "POLYLINE", "SPLINE", "INSERT", "DIMENSION"])
def test_transparency_bound_to_geometry_not_just_count(tmp_path, kind):
    def draw(doc, changed):
        msp = doc.modelspace()
        if kind == "INSERT":
            doc.blocks.new("Part").add_circle((0, 0), 1)
        for i, x in enumerate((0, 40)):
            if kind == "LINE":
                ent = msp.add_line((x, 0), (x, 10))
            elif kind == "ELLIPSE":
                ent = msp.add_ellipse((x, 0), (8, 0), 0.5)
            elif kind == "POLYLINE":
                ent = msp.add_polyline2d([(x, 0), (x, 10)])
            elif kind == "SPLINE":
                ent = msp.add_spline([(x, 0), (x + 1, 2), (x + 5, 3)])
            elif kind == "INSERT":
                ent = msp.add_blockref("Part", (x, 0))
            else:
                dim = msp.add_linear_dim(base=(x, 15), p1=(x, 0), p2=(x + 10, 0))
                dim.render()
                ent = dim.dimension
            if i == changed:
                ent.transparency = 1.0

    _require_changed(_pair(tmp_path, draw))


@pytest.mark.parametrize("name", ["0", "Outline"])
def test_layer_transparency_is_part_of_layer_state(tmp_path, name):
    def draw(doc, changed):
        doc.modelspace().add_circle((10, 10), 2, dxfattribs={"layer": name})
        if changed:
            doc.layers.get(name).transparency = 1.0

    report = _pair(tmp_path, draw)
    assert report.status == "failed"
    assert any(i.code == "ROUNDTRIP_LAYER_STATE_CHANGED" and "transparency" in i.details["fields"]
               for i in report.issues)


@pytest.mark.parametrize("mode", ["byblock", "opaque"])
def test_transparency_inheritance_must_survive(tmp_path, mode):
    def draw(doc, changed):
        block = doc.blocks.new("Guide")
        line = block.add_line((0, 0), (10, 0))
        doc.modelspace().add_blockref("Guide", (0, 0))
        if changed:
            if mode == "byblock":
                line.dxf.transparency = ezdxf.colors.TRANSPARENCY_BYBLOCK
            else:
                line.transparency = 0.0

    _require_changed(_pair(tmp_path, draw))


def test_permuted_entities_and_explicit_defaults_are_equivalent(tmp_path):
    def draw(doc, changed):
        msp = doc.modelspace()
        for x in ((40, 0) if changed else (0, 40)):
            style = {"layer": "OUTLINE" if changed else "Outline"}
            ell = msp.add_ellipse((x, 1), (3, 0), 0.7, dxfattribs=style)
            msp.add_polyline2d([(x, 2), (x + 2, 0)], dxfattribs=style)
            curve = msp.add_open_spline([(x, 3), (x + 1, 8), (x + 2, 1), (x + 4, 2)], dxfattribs=style)
            if changed:
                doc.layers.get("Outline").transparency = 0.0
                ell.dxf.start_param, ell.dxf.end_param = -tau / 2, tau / 2
                ell.dxf.extrusion = (0, 0, 1)
                curve.dxf.flags |= curve.PLANAR
                curve.weights = [1.0] * 4

    report = _pair(tmp_path, draw)
    assert report.status == "passed", report.issues
