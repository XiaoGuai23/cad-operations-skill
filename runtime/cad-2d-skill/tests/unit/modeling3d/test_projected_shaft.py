"""A straight visible pair and a section are independent requirements."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from cad_skill_core.geometry.entities import LineEntity
from cad_skill_core.modeling3d import projected_shaft as shaft
from cad_skill_core.modeling3d.hlr_projector import project_external_3d_file_to_2d
from cad_skill_core.modeling3d.step_integrity import StepIntegrityError
from cad_skill_core.revision.common import sha256_file


def _pair(width=15.0):
    band = shaft._Band(10., 55., width / 2, (1,), (10., 55.), False, True)
    lines = [
        LineEntity(kind="line", layer="OUTLINE", start=(x, 10.), end=(x, 55.), source_id="s")
        for x in (20 - width / 2, 20 + width / 2)
    ]
    return band, lines


def _measured(band, lines):
    return shaft._visible_pair(lines, range(len(lines)), "front", [0., 0.], [20., 20., 30.], 2, band)


@pytest.mark.parametrize("width", [15., 14.75, 20.024, 20.026])
def test_visible_generators_are_ordered_and_bound_to_a_midsection(width):
    band, lines = _pair(width)
    lines.reverse()
    proof = _measured(band, lines)
    assert proof["entity_indices"] == [1, 0]
    assert proof["orientation"] == "horizontal" and proof["inside_at_mm"] == 32.5
    assert proof["span_mm"] == pytest.approx(width)
    assert proof["placement"] == "bottom"


@pytest.mark.parametrize("width", [20.025, 20.02499999, 20.02500001, 15.005])
def test_do_not_attach_dynamic_label_at_a_rounding_boundary(width):
    # A sheet translation may change the last bit. Never publish two
    # different readings or force an unresponsive numeric override.
    assert _measured(*_pair(width)) is None


@pytest.mark.parametrize("change", ["hidden", "square", "duplicate", "taper", "short", "shift", "outside"])
def test_missing_or_ambiguous_outlines_cannot_be_used(change):
    band, lines = _pair()
    if change == "hidden":
        lines[0].layer = "HIDDEN"
    elif change == "square":
        # Even a perfectly straight extension into a same-width square
        # would place the second endpoint on the wrong face.
        for e in lines:
            e.end = (e.end[0], 80.)
    elif change == "duplicate":
        lines.append(lines[1])
    elif change == "taper":
        lines[0].end = (lines[0].end[0] + 0.002, 55.)
    elif change == "short":
        band = replace(band, lo=5., wall=(5., 55.))
    elif change == "shift":
        for e in lines:
            e.start = (e.start[0] + 1., 10.)
            e.end = (e.end[0] + 1., 55.)
    else:
        lines.append(LineEntity(kind="line", layer="OUTLINE", start=(9., 10.), end=(9., 55.), source_id="s"))
    assert _measured(band, lines) is None


@pytest.mark.parametrize("options", [
    {"views": ("front", "top")}, {"section_mode": "full"}, {"review_shaft_diameter": 1},
])
def test_incompatible_requests_do_not_publish(tmp_path, options):
    model = tmp_path / "input.step"
    model.write_bytes(b"no attempt to read a mesh")
    target = tmp_path / "out"
    with pytest.raises(ValueError, match="Shaft review|review_shaft_diameter"):
        project_external_3d_file_to_2d(model, target, **{"review_shaft_diameter": True, **options})
    assert not target.exists()


@pytest.mark.parametrize("scenario", ["before", "during", "integrity", "optional_reader", "native", "access"])
def test_stale_source_and_integrity_failures_are_not_optional(tmp_path, monkeypatch, scenario):
    from cad_skill_core.modeling3d import step_brep

    source = tmp_path / "input.step"
    source.write_bytes(b"original")
    expected = sha256_file(source)

    def reader(path: Path):
        if scenario == "integrity":
            raise StepIntegrityError("placement")
        if scenario == "native":
            raise type("Standard_Failure", (Exception,), {"__module__": "OCP.OCP.Standard"})()
        if scenario == "access":
            raise PermissionError("access denied")
        if scenario == "during":
            path.write_bytes(b"changed")
        if scenario == "before":
            pytest.fail("stale file was read again")
        raise RuntimeError("no optional reader")

    monkeypatch.setattr(step_brep, "read_step", reader)
    monkeypatch.setattr(shaft, "_projected_axis", lambda *args: True)
    if scenario == "before":
        source.write_bytes(b"changed")
    if scenario == "access":
        with pytest.raises(PermissionError, match="access denied"):
            shaft.review_shaft(source, expected, {}, [], [], {})
        return
    if scenario in {"optional_reader", "native"}:
        proof = shaft.review_shaft(source, expected, {}, [], [], {})
        assert proof["reason"] == "section_unavailable" and proof["status"] == "skipped"
        return
    with pytest.raises(StepIntegrityError if scenario == "integrity" else ValueError,
                       match="placement" if scenario == "integrity" else "STEP changed"):
        shaft.review_shaft(source, expected, {}, [], [], {})
