"""Repeated engineering checks must be equivalent to checking a freshly loaded drawing."""
import copy
import gc
import weakref

import ezdxf
import pytest

from cad_skill_core.inspection import legacy_audit as audit


def _drawing():
    doc = ezdxf.new("R2018")
    doc.units = 4
    doc.layers.add("OUTLINE")
    doc.layers.add("NOTES")
    msp = doc.modelspace()
    for i in range(2000):
        msp.add_line((0, i * 4), (5, i * 4), dxfattribs={"layer": "OUTLINE"})
    msp.add_text("Φ10", dxfattribs={"insert": (1, 0), "layer": "NOTES", "height": 2.5})
    msp.add_lwpolyline([(10, 0), (12, 0), (12, 4)], dxfattribs={"layer": "OUTLINE"})
    return doc


def test_cached_audit_cannot_be_modified_by_caller_and_does_not_retain_document():
    doc = _drawing()
    before = audit.audit_legacy_dxf(dxf_doc=doc)
    counts = before.summary.copy()
    before.summary["errors"] = 1_000_000
    before.drawing_structure.clear()
    after = audit.audit_legacy_dxf(dxf_doc=doc)
    assert after.summary == counts and after.drawing_structure
    ref = weakref.ref(doc)
    del doc
    gc.collect()
    assert ref() is None


@pytest.mark.parametrize("change", ["endpoint", "layer", "text", "vertex", "units", "tolerance", "structure", "dimension"])
def test_cached_and_cold_audit_match_after_unsaved_edit(change, tmp_path):
    doc = _drawing()
    original = audit.audit_legacy_dxf(dxf_doc=doc)
    assert audit.audit_legacy_dxf(dxf_doc=doc) == original
    msp = doc.modelspace()
    opts = {}
    if change == "endpoint":
        msp[0].dxf.end = msp[0].dxf.start
    elif change == "layer":
        msp[0].dxf.layer = "NOTES"
    elif change == "text":
        msp[-2].dxf.text = "技术说明 " * 10
        msp[-2].dxf.insert = (1000, 1000)
    elif change == "vertex":
        msp[-1][0] = (5.5, 0)
    elif change == "units":
        doc.units = 0
    elif change == "tolerance":
        opts["gap_tolerance_mm"] = 5
    elif change == "structure":
        msp[0].dxf.linetype = "MISSING-TYPE"
    elif change == "dimension":
        msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(5, 0), text="900").render()
    current = audit.audit_legacy_dxf(dxf_doc=doc, **opts)
    independent = audit.audit_legacy_dxf(dxf_doc=copy.deepcopy(doc), **opts)
    assert current.to_dict() == independent.to_dict()
    if change in ("endpoint", "text", "vertex", "units", "structure", "dimension"):
        assert current.issues != original.issues


def _two_segment_gap(first, second, *, extra, units=4):
    doc = ezdxf.new("R2018")
    doc.units = units
    msp = doc.modelspace()
    factor = 1000.0 if units == 6 else 1.0
    for a, b in (first, second):
        msp.add_line(tuple(v / factor for v in a), tuple(v / factor for v in b))
    # Exercise both the scalar and vectorized endpoint searches.
    for i in range(extra):
        msp.add_line((0, 500 + 10 * i), (25, 500 + 10 * i))
    before = [(e.dxf.start, e.dxf.end) for e in msp]
    report = audit.audit_legacy_dxf(dxf_doc=doc, gap_tolerance_mm=2.0)
    assert [(e.dxf.start, e.dxf.end) for e in msp] == before
    return [i for i in report.issues if i.code == "OPEN_CONTOUR_GAP"]


@pytest.mark.parametrize("extra", [0, 65])
@pytest.mark.parametrize("units", [4, 6])
def test_gap_marker_is_stable_across_decimal_readback(extra, units):
    # A symmetric equipment mark from a saved DXF and its DWG readback.
    def audit_mark(y):
        return _two_segment_gap(
            ((105.8644, 138.2324), (107.6356, y)),
            ((105.8644, y), (107.6356, 138.2324)),
            extra=extra, units=units,
        )

    left, right = audit_mark(140.00360000000003), audit_mark(140.0036)
    assert len(left) == len(right) == 1
    assert left[0].handles == right[0].handles
    assert left[0].measured_value == pytest.approx(right[0].measured_value)
    assert left[0].location_box == pytest.approx(right[0].location_box, abs=1e-9)
    x0, y0, x1, y1 = left[0].location_box
    assert x1 - x0 < y1 - y0  # Equal distances prefer the earlier endpoint.


@pytest.mark.parametrize("extra", [0, 65])
@pytest.mark.parametrize("delta", [-1e-12, 0.0, 1e-12])
def test_gap_marker_does_not_flicker_between_equal_distance_entities(extra, delta):
    doc = ezdxf.new("R2018")
    doc.units = 4
    msp = doc.modelspace()
    a = msp.add_line((0, 0), (-10, 0))
    b = msp.add_line((1 + delta, 0), (10, 0))
    msp.add_line((0, 1), (0, 10))
    for i in range(extra):
        msp.add_line((40, 10 * i), (50, 10 * i))
    report = audit.audit_legacy_dxf(dxf_doc=doc)
    matches = [i for i in report.issues if i.code == "OPEN_CONTOUR_GAP" and a.dxf.handle in i.handles]
    assert len(matches) == 1
    assert matches[0].handles == (a.dxf.handle, b.dxf.handle)


@pytest.mark.parametrize("extra", [0, 65])
def test_gap_ranking_keeps_real_differences_and_exact_cutoff(extra):
    first = ((0, 0), (-10, 0))
    for farther, nearer in [(1.00000005, 1.0), (2.000000000001, 2.0)]:
        found = _two_segment_gap(first, ((farther, 0), (0, nearer)), extra=extra)
        assert len(found) == 1
        assert found[0].location_box == pytest.approx((-3, -3, 3, 3 + nearer))
        assert found[0].measured_value == pytest.approx(nearer)
    assert not _two_segment_gap(first, ((2.000000000001, 0), (0, 3)), extra=extra)
