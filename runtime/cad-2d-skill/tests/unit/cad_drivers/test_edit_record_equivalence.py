"""The editable-geometry v1 record bytes are a persisted part of delivery evidence."""
from __future__ import annotations

import hashlib
import json
from math import inf, nextafter

import ezdxf
import pytest

from cad_skill_core.cad_drivers import roundtrip as rt


def _write(doc, *, precomputed=False):
    records, styles, precision = [], set(), {}
    append = rt._edit_record_writer(records, styles, precision)
    scope = ("layout", "model")
    for e in doc.modelspace():
        kind = e.dxftype()
        append(scope, '["layout","model"]', e, kind,
               pre_mtext=e.plain_text() if kind == "MTEXT" and precomputed else None,
               pre_hsig=rt._hatch_style_signature(e) if kind == "HATCH" and precomputed else None)
    return records, styles, precision


def _mixed():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    doc.layers.add("粗实线")
    msp.add_line((3, 1), (1, -0.0), dxfattribs={"layer": "粗实线"})
    line = msp.add_line((2, 1), (5, 3), dxfattribs={"color": 2, "lineweight": 50})
    line.transparency = 1.0
    msp.add_circle((3.25, 6), 0.000003)
    msp.add_arc((1, 5), 2, -15, 721, dxfattribs={"extrusion": (0, 0, -1)})
    msp.add_lwpolyline([(2, 3, 1, 2, 0.25), (4, 5, 0, 1, -0.25)], close=True)
    msp.add_lwpolyline([(2, 4), (6, 8)], dxfattribs={"const_width": 1.5, "elevation": -4})
    msp.add_text("Ø12.5")
    msp.add_text("测量", dxfattribs={"insert": (2, 3), "rotation": -5, "width": 0.5,
                                    "halign": 1, "valign": 2, "align_point": (3, 4),
                                    "text_generation_flag": 2, "oblique": 5})
    msp.add_mtext("中文\\Ptext")
    msp.add_mtext("A", dxfattribs={"char_height": 3.0, "rotation": 20, "text_direction": (0, 1, 0),
                                  "width": 12.0, "attachment_point": 3, "line_spacing_factor": 1.25,
                                  "line_spacing_style": 2})
    msp.add_ellipse((1, 2), (4, 2), 0.68, -0.25, 2.125)
    msp.add_rational_spline([(0, 0), (2, 7), (9, 5), (12, 0)], [1, 2, 3, 1])
    msp.add_polyline3d([(0, 0, 8), (2, 7, 2), (9, 5, 2), (12, 0, 1)])
    hatch = msp.add_hatch(color=256)
    hatch.paths.add_polyline_path([(1, 1), (6, 1), (6, 7), (1, 7)], is_closed=True)
    return doc


def test_mixed_v1_records_keep_wire_bytes_with_or_without_precomputed_values():
    doc = _mixed()
    records, styles, precision = _write(doc)
    assert _write(doc, precomputed=True) == (records, styles, precision)
    assert styles == {"standard"} and not precision
    assert len(records) == 14
    # Hash exact record bytes, including JSON escaping, floats and attribute order.
    assert hashlib.sha256("\n".join(records).encode()).hexdigest() == (
        "6e53c62c45632ec3b1379e87c004aa829441975454903127720c7097f8a8636a"
    )
    assert rt._edit_geometry_digest(doc) == "fc7ea4835cbec536a4735898b6b23a91e36c0d1c3645fd6e89cd55991678a108"


def test_six_decimal_boundary_records_match_independent_scalar_rounding():
    doc = ezdxf.new("R2018")
    points = [v for mid in (127.2766875, -127.2766875, 0.0000005, 1.9999995, 987654321.1111115)
              for v in (nextafter(mid, -inf), mid, nextafter(mid, inf))]
    points.extend((1e-18, -0.0, 0.0, 1e20))
    expected = []
    for x in points + list(reversed(points)):
        doc.modelspace().add_line((x, -x), (-x, x))
        m, n = rt._edit_length(x), rt._edit_length(-x)
        ends = sorted([[m, n, 0.0], [n, m, 0.0]])
        expected.append(json.dumps([["layout", "model"], "LINE", "0", ends], separators=(",", ":")))
    assert _write(doc)[0] == expected


@pytest.mark.parametrize("scope", [("block", '孔"左\\上'), ["layout", "装配"]])
def test_numeric_records_keep_json_escapes_nonfinite_spelling_and_explicit_overrides(scope):
    arc = ezdxf.new("R2018").modelspace().add_arc((0, 0), 2, -90, 720)
    arc.dxf.layer = "中心线"
    arc.dxf.center = (float("nan"), inf, -inf)
    arc.dxf.linetype = "ByBlock"
    arc.dxf.true_color = 0xABCDEF
    arc.dxf.invisible = 1
    arc.transparency = 0.3
    records = []
    append = rt._edit_record_writer(records, set())
    append(scope, json.dumps(scope), arc, "ARC")
    expected = [scope, "ARC", "中心线", [[float("nan"), inf, -inf], 2.0, [0.0, 0.0, 1.0], 270.0, 0.0],
                [True, -1, 256, 0xABCDEF, "BYBLOCK", arc.dxf.transparency]]
    assert records == [json.dumps(expected, separators=(",", ":"))]


def test_repeating_values_after_scalar_cache_eviction_are_byte_identical():
    circle = ezdxf.new("R2018").modelspace().add_circle((0, 0), 1)
    records = []
    append = rt._edit_record_writer(records, set())
    scope = ("layout", "model")
    for index in [*range(4200), 0]:
        circle.dxf.center = (index + 0.0000005, -index, 0)
        append(scope, '["layout","model"]', circle, "CIRCLE")
    assert len(records) == 4201 and records[0] == records[-1]
    assert len(set(records)) == 4200


@pytest.mark.parametrize("kind", ["LINE", "TEXT", "CIRCLE", "LWPOLYLINE", "MTEXT"])
def test_same_entity_revisions_never_reuse_old_geometry_or_presentation(kind):
    doc = _mixed()
    e = doc.modelspace().query(kind)[0]
    records = []
    append = rt._edit_record_writer(records, set())
    scope = ("layout", "model")
    for offset in (0, 1, 2):
        if offset == 1:
            e.translate(4, 1, 0)
        if offset == 2:
            e.dxf.color = 3
            e.transparency = 0.5
        append(scope, '["layout","model"]', e, kind)
    assert len(set(records)) == 3
    assert json.loads(records[1])[3] == json.loads(records[2])[3]
