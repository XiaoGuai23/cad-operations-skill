"""Whole-entity duplicate checks on selected model layers."""
import json

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance


@pytest.fixture
def model():
    doc = ezdxf.new("R2010", units=4)
    doc.layers.add("CUT")
    doc.layers.add("OTHER")
    return doc.modelspace()


def _check(tmp_path, model, expected):
    target = tmp_path / "drawing.dxf"
    model.doc.saveas(target)
    rules = tmp_path / "quality.json"
    rules.write_text(json.dumps({"schema": "cad-drawing-quality/v1", "reject_duplicates_on": ["cut"]}))
    report = run_unified_acceptance(target, quality_rules=rules, run_native_delivery=False)
    quality = report["checks_by_id"]["drawing_quality"]
    assert report["status"] == quality["status"] == expected, quality
    return quality["evidence"]


_CUT = {"layer": "CUT"}
_RECT = [(0, 0), (20, 0), (20, 10), (0, 10)]


@pytest.mark.parametrize("kind", ["arc", "ellipse", "closed", "reverse", "classic", "open", "bulge", "line"])
def test_exact_repeats_have_both_handles(tmp_path, model, kind):
    for n in range(2):
        if kind == "arc":
            model.add_arc((5, 10), 4, -30 if n else 330, 45, dxfattribs=_CUT)
        elif kind == "ellipse":
            model.add_ellipse((5, 10), (10, 0), 0.6, dxfattribs=_CUT)
        elif kind == "classic" and n:
            model.add_polyline2d(_RECT, close=True, dxfattribs=_CUT)
        elif kind == "open":
            model.add_lwpolyline(_RECT[::-1] if n else _RECT, dxfattribs=_CUT)
        elif kind == "bulge":
            points = [(5, 0, 2, 1, -0.5), (0, 0)] if n else [(0, 0, 1, 2, 0.5), (5, 0)]
            model.add_lwpolyline(points, dxfattribs=_CUT)
        elif kind == "line":
            model.add_line((0, 0), (1, 0), dxfattribs=_CUT)
        else:
            points = _RECT[2:] + _RECT[:2] if n and kind == "reverse" else _RECT
            model.add_lwpolyline(points[::-1] if n and kind == "reverse" else points,
                                 close=True, dxfattribs=_CUT)
    evidence = _check(tmp_path, model, "failed")
    issue, = evidence["findings"]
    assert issue["code"] == "DUPLICATE_OVERLAPPING_ENTITY"
    assert issue["handles"] == [e.dxf.handle for e in model]
    assert issue["layout"] == "Model" and issue["layers"] == ["CUT"]
    assert not evidence["pending"]


def test_nonidentical_contours_and_other_layers_do_not_collide(tmp_path, model):
    for attrs in ({}, {"const_width": 2}, {"thickness": 2}, {"elevation": 2},
                  {"extrusion": (0, 0, -1)}, {"layer": "OTHER"}):
        model.add_lwpolyline(_RECT, close=True, dxfattribs={**_CUT, **attrs})
    model.add_lwpolyline(_RECT, close=False, dxfattribs=_CUT)
    model.add_lwpolyline([(0, 0, 0, 0, 1), *_RECT[1:]], close=True, dxfattribs=_CUT)
    model.add_lwpolyline([(0, 0, 0, 0, -1), *_RECT[1:]], close=True, dxfattribs=_CUT)
    for start, end in [(0, 90), (90, 0), (0, 89.99999)]:
        model.add_arc((10, 5), 4, start, end, dxfattribs=_CUT)
    model.add_arc((10, 5, 1), 4, 0, 90, dxfattribs=_CUT)
    model.doc.layout().add_lwpolyline(_RECT, close=True, dxfattribs=_CUT)
    model.add_spline(_RECT, dxfattribs={"layer": "OTHER"})
    _check(tmp_path, model, "passed")


def test_unverified_curve_is_not_proof_of_a_duplicate_or_a_clear_layer(tmp_path, model):
    curve = model.add_spline(_RECT, dxfattribs=_CUT)
    evidence = _check(tmp_path, model, "pending_confirmation")
    assert not evidence["findings"]
    issue, = evidence["pending"]
    assert issue["code"] == "unverified_duplicate_geometry"
    assert issue["handles"] == [curve.dxf.handle] and issue["dxftype"] == "SPLINE"
    default = run_unified_acceptance(tmp_path / "drawing.dxf", run_native_delivery=False)
    assert default["status"] == "passed" and "drawing_quality" not in default["checks_by_id"]


def test_repeats_reference_first_match_and_remain_failures_with_unsupported_geometry(tmp_path, model):
    copies = [model.add_arc((5, 10), 4, 0, 90, dxfattribs=_CUT).dxf.handle for _ in range(4)]
    unknown = model.add_polyline3d([(0, 0, 0), (10, 0, 4)], dxfattribs=_CUT)
    evidence = _check(tmp_path, model, "failed")
    assert [row["handles"] for row in evidence["findings"]] == [[copies[0], h] for h in copies[1:]]
    assert evidence["pending"][0]["handles"] == [unknown.dxf.handle]
