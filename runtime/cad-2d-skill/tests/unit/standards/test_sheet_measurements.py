from __future__ import annotations

import ezdxf
import pytest

from cad_skill_core.standards import learn_dxf_album_profile, learn_standard_from_dxf


def _sample(path, *, units=4, scale=1.0, layer="图框", origin=(31, -82), title_layer=None):
    doc = ezdxf.new("R2010", units=units)
    for name in {layer, title_layer or layer}:
        doc.layers.add(name, color=2, lineweight=35)
    doc.styles.add("HZ", font="simsun.ttc", dxfattribs={"height": 4.5 / scale, "width": 0.8})
    doc.dimstyles.add("CUSTOM", dxfattribs={
        "dimtxt": 4 / scale, "dimgap": 1.2 / scale, "dimasz": 3 / scale,
    })

    def rectangle(x0, y0, x1, y1, target):
        doc.modelspace().add_lwpolyline(
            [((x + origin[0]) / scale, (y + origin[1]) / scale)
             for x, y in [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]],
            close=True, dxfattribs={"layer": target},
        )

    rectangle(0, 0, 594, 420, layer)
    rectangle(20, 8, 586, 412, layer)
    rectangle(480, 8, 586, 30, title_layer or layer)
    rectangle(396, 8, 586, 74, title_layer or layer)
    doc.saveas(path)
    return path


@pytest.mark.parametrize(("units", "scale", "layer", "title"), [
    (4, 1, "FRAME", None), (4, 1, "图框", None), (6, 1000, "FRAME", None),
    (6, 1000, "图框", "标题栏"), (5, 10, "TK", "TITLEBLOCK"), (1, 25.4, "border", "Title"),
])
def test_frame_aliases_and_lengths_share_one_scale(tmp_path, units, scale, layer, title):
    path = _sample(tmp_path / "ref.dxf", units=units, scale=scale, layer=layer, title_layer=title)
    single = learn_standard_from_dxf(path)
    album = learn_dxf_album_profile(path)
    assert single.detected_sheet == album.sheet_size == "A2"
    assert single.sample_extents_mm == (594, 420)
    zone = single.standard.protected_zones["title_block"]
    assert (zone.width_mm, zone.height_mm) == (190, 66)
    assert (album.title_block_width_mm, album.title_block_height_mm) == (190, 66)
    assert (album.margin_left_mm, album.margin_other_mm) == (20, 8)
    assert single.standard.text_styles["normal"].height_mm == 4.5
    assert single.standard.text_styles["normal"].width_factor == 0.8
    assert single.standard.dimension.text_height_mm == album.dim_text_height_mm == 4
    assert single.standard.dimension.gap_mm == album.dim_gap_mm == 1.2
    assert single.standard.dimension.arrow_size_mm == album.dim_arrow_size_mm == 3
    assert single.standard.layers["FRAME"].lineweight_mm == album.layer_lineweights_mm["FRAME"] == 0.35


@pytest.mark.parametrize("unit", [4, 6])
def test_bare_geometry_is_not_a_sheet(tmp_path, unit):
    path = _sample(tmp_path / "site.dxf", units=unit, layer="OUTLINE")
    single = learn_standard_from_dxf(path)
    assert single.detected_sheet is None
    assert single.sample_extents_mm == ((594000, 420000) if unit == 6 else (594, 420))
    assert learn_dxf_album_profile(path).title_block_width_mm is None


def test_unitless_geometry_does_not_vote_on_lengths(tmp_path):
    path = _sample(tmp_path / "unknown.dxf", units=0)
    with pytest.warns(UserWarning, match="INSUNITS"):
        single = learn_standard_from_dxf(path)
        album = learn_dxf_album_profile(path)
    assert single.detected_sheet is single.sample_extents_mm is None
    assert single.standard.text_styles["normal"].height_mm != 4.5
    assert album.title_block_width_mm is None
    assert album.dim_text_height_mm == 2.4


def test_default_meter_header_with_exact_mm_frame_warns(tmp_path):
    path = _sample(tmp_path / "legacy.dxf", units=6)
    with pytest.warns(UserWarning, match="INSUNITS"):
        single = learn_standard_from_dxf(path)
        album = learn_dxf_album_profile(path)
    assert single.detected_sheet == album.sheet_size == "A2"
    assert single.sample_extents_mm == (594, 420)
    assert single.standard.protected_zones["title_block"].height_mm == 66
    assert album.title_block_width_mm == 190


@pytest.mark.parametrize(("points", "normal"), [
    ([(0, 0), (594, 0), (594, 420), (594, 420)], (0, 0, 1)),
    ([(0, 0), (594, 0), (594, 420), (0, 420), (0, 0)], (0, 0, 1)),
    ([(0, 0), (594, 0), (410, 0), (120, 0)], (0, 0, 1)),
    ([(0, 0), (594, 420), (594, 0), (0, 420)], (0, 0, 1)),
    ([(0, 0), (594, 0), (594, 420), (594, 200)], (0, 0, 1)),
    ([(0, 0), (594, 0), (594, 525), (0, 525)], (0, 0.6, 0.8)),
    ([(0, 0), (594.1, 0), (594.1, 420), (0, 420)], (0, 0, 1)),
])
def test_non_frame_cannot_override_declared_metres(tmp_path, points, normal):
    path = tmp_path / "invalid.dxf"
    doc = ezdxf.new("R2010", units=6)
    doc.layers.add("FRAME")
    doc.modelspace().add_lwpolyline(points, close=True, dxfattribs={"layer": "FRAME", "extrusion": normal})
    doc.saveas(path)
    single = learn_standard_from_dxf(path)
    assert single.detected_sheet is None
    if single.sample_extents_mm is not None:
        assert single.sample_extents_mm[0] >= 594000


@pytest.mark.parametrize("code", [-1, 99, 9999])
def test_invalid_unit_code_keeps_default_lengths(tmp_path, code):
    path = _sample(tmp_path / "invalid-code.dxf")
    doc = ezdxf.readfile(path)
    doc.header["$INSUNITS"] = code
    doc.saveas(path)
    with pytest.warns(UserWarning, match="INSUNITS"):
        single = learn_standard_from_dxf(path)
        album = learn_dxf_album_profile(path)
    assert single.detected_sheet is single.sample_extents_mm is None
    assert album.title_block_width_mm is None
