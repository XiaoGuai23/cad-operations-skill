"""Special dimensions are native objects, never proof of a verified measurement."""

from math import pi
from types import SimpleNamespace

import ezdxf
import pytest

from cad_skill_core import cad_cn
from cad_skill_core.delivery_copy import check_drawing_style, delivery_copy
from cad_skill_core.dimension_labels import definition_distance, dimension_summary, use_measured_text
from cad_skill_core.inspection import rubric_scorer, unified_acceptance
from cad_skill_core.inspection.native_editability import inspect_native_editability
from cad_skill_core.inspection.sheet_review import inspect_sheet
from cad_skill_core.inspection.workflow import review_drawing


def _special(layout, kind):
    # Populate the stored display block directly. No desktop renderer is needed.
    display = layout.doc.blocks.new_anonymous_block("D")
    arc = kind == "ARC_DIMENSION"
    display.add_text("31.42" if arc else "R50", height=2, dxfattribs={"insert": (12, 25)})
    attrs = dict(geometry=display.name, dimtype=32 | (8 if arc else 4), text="<>",
                 defpoint=(0, 0), text_midpoint=(12, 25), dimstyle="Standard")
    if arc:
        attrs.update(defpoint2=(20, 0), defpoint3=(0, 20), defpoint4=(0, 0),
                     start_angle=0, end_angle=pi / 2, is_partial=0, has_leader=0)
    else:
        attrs.update(chord_point=(0, 50), override_center=(0, 2), jog_point=(1, 20), unknown2=0)
    return layout.new_entity(kind, dxfattribs=attrs)


@pytest.mark.parametrize("version, kind, subtype, name, label", [
    ("R2013", "ARC_DIMENSION", 5, "arc_length", "弧长"),
    ("R2018", "ARC_DIMENSION", 8, "arc_length", "弧长"),
    ("R2018", "LARGE_RADIAL_DIMENSION", 4, "large_radius", "大半径"),
])
def test_readback_recognizes_entity_before_numeric_subtype(tmp_path, version, kind, subtype, name, label):
    doc = ezdxf.new(version, units=4)
    doc.modelspace().add_arc((0, 0), 20, 0, 90)
    _special(doc.modelspace(), kind)
    source = tmp_path / "special.dxf"
    doc.saveas(source)
    opened = ezdxf.readfile(source)
    dim = opened.modelspace()[-1]
    assert dim.dxf.dimtype & 15 == subtype
    native = inspect_native_editability(opened)
    assert native["native_entity_counts"][kind] == 1
    assert not native["passed"]
    finding, = native["findings"]
    assert finding["code"] == "special_dimension_requires_review"
    assert finding["handle"] == dim.dxf.handle and label in finding["message_zh"]
    summary = native["native_dimensions"]
    assert summary["count"] == summary["top_level"] == summary["unverified"] == 1
    assert summary["types"] == {name: 1} and summary["measured"] == 0
    assert definition_distance(dim) is None
    assert not use_measured_text(dim) and dim.dxf.text == "<>"


def test_stored_dimensions_in_reused_blocks_and_layouts():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(20, 0)).render()
    _special(doc.blocks.new("unused"), "ARC_DIMENSION")
    assert dimension_summary(doc) == {
        "count": 1, "top_level": 1, "in_blocks": 0, "types": {"linear": 1},
        "measured": 1, "overridden": 0, "suppressed": 0, "geometry_association": "not_verified",
    }
    _special(doc.blocks.new("inner"), "ARC_DIMENSION")
    doc.blocks.new("outer").add_blockref("inner", (0, 0))
    for x in (0, 100):
        msp.add_blockref("outer", (x, 0))
    _special(doc.layout(), "LARGE_RADIAL_DIMENSION")
    summary = dimension_summary(doc)
    assert summary["count"] == 3 and summary["in_blocks"] == 1 and summary["top_level"] == 2
    assert summary["types"] == {"linear": 1, "arc_length": 1, "large_radius": 1}
    assert summary["measured"] == 1 and summary["unverified"] == 2


@pytest.mark.parametrize("kind", ["ARC_DIMENSION", "LARGE_RADIAL_DIMENSION"])
def test_special_cannot_satisfy_minimum_or_measurement(kind, monkeypatch):
    doc = ezdxf.new("R2018", units=4)
    doc.modelspace().add_line((0, 0), (20, 0))
    _special(doc.modelspace(), kind)
    monkeypatch.setattr(rubric_scorer, "_effective_dim_measurement",
                        lambda e: pytest.fail("special dimension reached ordinary measurement check"))
    spec = {"sheet_contract": {"minimum_dimensions": 1, "required_measurements": [20]}}
    result = inspect_sheet(doc, spec, formal=True, name="sheet", controlled=False)
    assert result["native_dimensions"] == 1
    assert {"MISSING_DIMENSIONS", "REQUIRED_MEASUREMENT_MISSING"} <= {i["code"] for i in result["issues"]}


@pytest.mark.parametrize("kind, label, presentation", [
    ("ARC_DIMENSION", "弧长", None), ("LARGE_RADIAL_DIMENSION", "大半径", "彩平图"),
])
def test_special_blocks_copy_review_and_formal_delivery(tmp_path, monkeypatch, kind, label, presentation):
    monkeypatch.setenv("CAD_ALLOW_NATIVE", "0")
    monkeypatch.setenv("CAD_DISABLE_USER_TOOLS", "1")
    monkeypatch.setattr(unified_acceptance, "run_formal_delivery_verification",
                        lambda *a, **kw: pytest.fail("blocked source reached CAD"))
    monkeypatch.setattr(cad_cn, "convert_dxf_to_dwg_verified",
                        lambda *a, **kw: pytest.fail("blocked source reached DWG export"))
    monkeypatch.setattr(cad_cn, "font_check", lambda *a, **kw: {})
    doc = ezdxf.new("R2018", units=4)
    doc.modelspace().add_line((0, 0), (20, 0))
    _special(doc.modelspace(), kind)
    source = tmp_path / "special.dxf"
    doc.saveas(source)
    out = tmp_path / "out"
    report = cad_cn.run(SimpleNamespace(input=source, out=out, frame=None, generated=False, dwg=True,
                                        minimum=0, require=[], presentation=presentation))
    assert report["status"] == "blocked" and not (out / "sheet.dwg").exists()
    assert report["drawing"]["dimensions"] == 0 and report["drawing"]["native_dimensions"]["count"] == 1
    assert any(label in s and "人工复核" in s for s in report["errors"])
    style = check_drawing_style(source, presentation=presentation)
    assert style["status"] == "failed"
    assert any(i["code"] == "SPECIAL_DIMENSION_REVIEW_REQUIRED" and label in i["message"]
               for i in style["issues"])
    copy = delivery_copy(source, tmp_path / "copy", presentation=presentation)
    assert copy["status"] == "failed" and not (tmp_path / "copy").exists()
    review = review_drawing(source, formal=True, presentation=presentation)
    assert not review["delivery_allowed"]
    assert "SPECIAL_DIMENSION_REVIEW_REQUIRED" in {i["code"] for i in review["issues"]}
    result = unified_acceptance.run_unified_acceptance(source, tier="delivery", run_native_delivery=True,
                                                        presentation=presentation)
    assert result["status"] == "failed" and not result["delivery_allowed"]
    assert result["checks_by_id"]["native_editability"]["status"] == "failed"


def test_hidden_special_on_paper_cannot_use_dimension_sample_exception(tmp_path):
    doc = ezdxf.new("R2018")
    dim = _special(doc.layout(), "ARC_DIMENSION")
    dim.dxf.invisible = 1
    native = inspect_native_editability(doc, allow_dimension_sample=True)
    assert not native["passed"] and native["requires_native_geometry"]
    assert {i["code"] for i in native["findings"]} == {
        "no_native_geometry", "special_dimension_requires_review",
    }
    source = tmp_path / "hidden.dxf"
    doc.saveas(source)
    result = delivery_copy(source, tmp_path / "copy", presentation="汇报展板")
    assert result["status"] == "failed" and not (tmp_path / "copy").exists()
    assert "SPECIAL_DIMENSION_REVIEW_REQUIRED" in {i["code"] for i in result["engineering_style"]["issues"]}
