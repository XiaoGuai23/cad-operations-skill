"""Code-only readback of retained solid geometry and separate planar review shells."""

from hashlib import sha256
import math
import re

import pytest

from cad_skill_core.modeling3d import catia_fill_export as writer
from cad_skill_core.modeling3d.catia_input import _solid_evidence
from cad_skill_core.modeling3d.catia_input import _report_values


def test_proof_values_reach_python_mcp_and_http_with_consistent_json_types():
    evidence = {"carriers": {34: (1, 2, 3.)}}
    assert _report_values(evidence) == {"carriers": {"34": [1, 2, 3.]}}
    assert evidence["carriers"][34] == (1, 2, 3.)
    with pytest.raises(ValueError, match="重复"):
        _report_values({"carriers": {34: "changed", "34": "original"}})
    with pytest.raises(ValueError):
        _report_values({"length": math.nan})


def _augment_fixture(data):
    """Add one independent construction circle to a generated STEP box."""
    head, body = data.split("\nDATA;\n")
    body, tail = body.split("\nENDSEC;\n")
    body = re.sub(r"\n(?!#)", "", body)
    (brep, frame, context), = re.findall(
        r"^(#\d+) = ADVANCED_BREP_SHAPE_REPRESENTATION\('',\((#\d+),#\d+\),(#\d+)\);$", body, re.M
    )
    assert re.search(rf"^{frame} = AXIS2_PLACEMENT_3D\(", body, re.M)
    aux = [
        f"#5010 = CIRCLE('',{frame},2.);",
        "#5011 = GEOMETRIC_CURVE_SET('',(#5010));",
        f"#5012 = SHAPE_REPRESENTATION('',(#5011),{context});",
        f"#5013 = SHAPE_REPRESENTATION_RELATIONSHIP('','',{brep},#5012);",
    ]
    return "\n".join([head, "DATA;", body, *aux, "ENDSEC;", tail]).encode("ascii")


@pytest.fixture
def box_step(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.IFSelect import IFSelect_RetDone

    path = tmp_path / "input.step"
    engine = STEPControl_Writer()
    assert engine.Transfer(BRepPrimAPI_MakeBox(10., 10., 10.).Shape(), STEPControl_AsIs) == IFSelect_RetDone
    assert engine.Write(str(path)) == IFSelect_RetDone
    raw = _augment_fixture(path.read_text("ascii"))
    step = tmp_path / "checked.step"
    step.write_bytes(raw)
    return step, raw, _solid_evidence(step)


def _sheet(**overrides):
    return {"native_id": "sheet:test", "normal": (0., 0., 1.), "u_axis": (1., 0., 0.),
            "evidence": {"synthetic": True}, **overrides}


def _quad(z=12):
    return _sheet(points=[(0, 0, z), (2, 0, z), (2, 3, z), (0, 3, z)])


def _disc(r=0., z=10):
    return _sheet(center=(5., 5., z), outer_radius=3.2, inner_radius=r)


@pytest.mark.parametrize("p,area,contact", [
    (_quad(), 6., False), (_disc(), math.pi * 3.2 ** 2, True),
    (_disc(1.4), math.pi * (3.2 ** 2 - 1.4 ** 2), True),
    (_disc(0., 5.), math.pi * 3.2 ** 2, True),
    ({**_disc(), "center": (1., 5., 5.)}, math.pi * 3.2 ** 2, True),
    (_disc(1.4, 12.), math.pi * (3.2 ** 2 - 1.4 ** 2), False),
])
def test_readback_preserves_solid_and_existing_construction_circle(box_step, p, area, contact):
    step, raw, geo = box_step
    out, verified = writer._append_profiles(step, sha256(raw).hexdigest(), [p], geo)
    assert out != step and step.read_bytes() == raw
    assert verified["auxiliary_curve_count"] == verified["solid_count"] == verified["sheet_count"] == 1
    assert verified["sheet_within_solid_tolerance"] is contact
    assert verified["sheet_intersection_classified"] is False
    assert (verified["sheet_min_distance_mm"] <= 1e-6) is contact
    assert verified["sheet_area_mm2"] == pytest.approx(area)
    assert verified["face_count"] == 7 and verified["solid_face_count"] == 6
    assert verified["solid_region_topology"] == [6, 12, 8]
    assert verified["volume_mm3"] == pytest.approx(1000.)
    assert verified["mass_properties_scope"] == "solid_only"
    with pytest.raises(ValueError):
        _solid_evidence(out)
    data = out.read_bytes()
    for line in raw.splitlines():
        if line.startswith(b"#") and b" = SHAPE_REPRESENTATION(" not in line:
            assert line in data


@pytest.mark.parametrize("changes", [
    {"center": (math.nan, 1., 2.)}, {"center": (0., 1.)},
    {"outer_radius": float("inf")}, {"inner_radius": -1.}, {"inner_radius": 3.2},
    {"normal": (1., 0., 0.)}, {"normal": (0., 0., 1.0001)}, {"u_axis": (0., 0., 0.)},
    {"points": [(0, 0, 0)] * 3}, {"native_id": ""}, {"evidence": {}},
])
def test_reject_invalid_profiles(changes):
    with pytest.raises(ValueError):
        writer._profile({**_disc(), **changes})


@pytest.mark.parametrize("bad", [
    [(0, 0, 1), (1, 0, 1)], [(0, 0, 1), (1, 0, 1), (1, 2, 1.1)],
    [(0, 0, 1), (1, 0, 1), (2, 0, 1)], [(0, 0, 1), (0, 1, 1), (1, 1, 1)],
    [(0, 0, 1), (2, 0, 1), (0, 1, 1), (2, 1, 1)],
])
def test_reject_invalid_planar_loop(bad):
    with pytest.raises(ValueError):
        writer._profile(_sheet(points=bad))


@pytest.mark.parametrize("fault", ["solid", "axis", "contact", "radius", "duplicate", "link", "digest"])
def test_malformed_candidates_are_not_accepted(box_step, fault, monkeypatch):
    step, raw, geo = box_step
    digest = sha256(raw).hexdigest()
    prof = [_disc(1.4)]
    if fault == "solid":
        geo["volume_mm3"] *= 1.001
    elif fault == "axis":
        original = writer._supplement
        monkeypatch.setattr(writer, "_supplement",
                            lambda data, p: original(data.replace(b",2.);\n#5011", b",5.);\n#5011"), p))
        assert b",2.);\n#5011" in raw
    elif fault == "contact":
        prof = [_quad(10)]
    elif fault == "radius":
        original = writer._supplement
        monkeypatch.setattr(writer, "_supplement",
                            lambda data, p: original(data, [{**p[0], "inner_radius": 1.3}]))
    elif fault == "duplicate":
        prof *= 2
    elif fault == "link":
        step.write_bytes(raw.replace(b"#5011),", b"#5010),"))
        digest = sha256(step.read_bytes()).hexdigest()
    else:
        digest = "0" * 64
    with pytest.raises(ValueError):
        writer._append_profiles(step, digest, prof, geo)
    assert not (step.parent / "review-with-fills.step").exists()
