from __future__ import annotations

from pathlib import Path

import ezdxf
from matplotlib.font_manager import findfont
from pydantic import ValidationError
import pytest

from cad_skill_core.fonts.metrics import measure_text_width_mm
from cad_skill_core.fonts.models import ResolvedFont, ResolvedFontRun
from cad_skill_core.geometry.dxf_writer import write_dxf
from cad_skill_core.inspection.checks import inspect_drawing
from cad_skill_core.layout import apply_annotations, plan_layout
from cad_skill_core.schema.models import Dimension, DrawingSpec
from cad_skill_core.standards.profile import load_standard
from tests.helpers import RUNTIME_ROOT

PROFILE_PATH = RUNTIME_ROOT / "knowledge/standards/gb-mechanical.yaml"


def _fonts() -> dict[str, ResolvedFont]:
    fp = Path(findfont("DejaVu Sans")).resolve()
    return {
        role: ResolvedFont(
            primary=fp.name,
            fallbacks=(),
            missing_characters=(),
            requires_render_verification=False,
            resolved_runs=(ResolvedFontRun(0, 1, "A", "latin", fp.name),),
            primary_path=fp,
        )
        for role in ("TEXT", "DIM")
    }


def test_feature_bound_horizontal_vertical_aligned_diameter_and_radius_dimensions_round_trip(tmp_path):
    spec = DrawingSpec.model_validate(
        {
            "schema_version": "1.0",
            "project": {"name": "Feature Bound Plate", "drawing_number": "FB-01", "drawing_type": "part"},
            "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
            "sheet": {"size": "A3", "orientation": "landscape", "scale": "1:1"},
            "requirements": {"views": ["front"]},
            "geometry": {
                "view_entity_indices": {"front": [0, 1, 2, 3]},
                "entities": [
                    {
                        "kind": "polyline",
                        "layer": "OUTLINE",
                        "vertices": [[-60.0, -40.0], [60.0, -40.0], [60.0, 40.0], [-60.0, 40.0]],
                        "closed": True,
                        "source_id": "src",
                    },
                    {
                        "kind": "circular",
                        "layer": "OUTLINE",
                        "center": [0.0, 0.0],
                        "radius": 20.0,
                        "source_id": "src",
                    },
                    {
                        "kind": "circular",
                        "layer": "OUTLINE",
                        "center": [45.0, 25.0],
                        "radius": 8.0,
                        "start_angle": 0.0,
                        "sweep": 90.0,
                        "source_id": "src",
                    },
                    {
                        "kind": "line",
                        "layer": "OUTLINE",
                        "start": [-60.0, 20.0],
                        "end": [-40.0, 40.0],
                        "source_id": "src",
                    },
                ],
            },
            "dimensions": [
                {
                    "kind": "linear",
                    "value": 120.0,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 0,
                    "orientation": "horizontal",
                    "tolerance_upper": 0.1,
                    "tolerance_lower": -0.1,
                },
                {
                    "kind": "linear",
                    "value": 80.0,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 0,
                    "orientation": "vertical",
                    "tolerance_upper": 0.05,
                    "tolerance_lower": -0.02,
                },
                {
                    "kind": "diameter",
                    "value": 40.0,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 1,
                    "orientation": "diameter",
                },
                {
                    "kind": "radius",
                    "value": 8.0,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 2,
                    "orientation": "radius",
                },
                {
                    "kind": "aligned",
                    "value": (20.0**2 + 20.0**2) ** 0.5,
                    "source_id": "src",
                    "owner_view": "front",
                    "target_entity_index": 3,
                    "orientation": "aligned",
                },
            ],
            "provenance": [{"id": "src", "file": "brief.md", "locator": "line 1", "confidence": 1.0}],
        }
    )

    standard = load_standard(PROFILE_PATH)
    fonts = _fonts()
    src = write_dxf(spec, standard, fonts, tmp_path / "src.dxf")
    doc = ezdxf.readfile(src.path)
    finalized = apply_annotations(doc, plan_layout(spec, standard), spec, standard, fonts)
    out = tmp_path / "final.dxf"
    doc.saveas(out)

    report = inspect_drawing(spec, out, finalized, standard, fonts)
    assert report.passed, report.issues

    reopened = ezdxf.readfile(out)
    dims = list(reopened.modelspace().query("DIMENSION"))
    assert len(dims) == 5
    override_texts = {d.dxf.text for d in dims}
    assert {"120±0.1", "80 (+0.05/-0.02)", "⌀40", "R8"} <= override_texts


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"kind": "linear", "value": 50.0, "source_id": "s"}, "50"),
        ({"kind": "diameter", "value": 32.0, "source_id": "s", "orientation": "diameter"}, "⌀32"),
        ({"kind": "radius", "value": 6.5, "source_id": "s", "orientation": "radius"}, "R6.5"),
        ({"kind": "linear", "value": 20.0, "source_id": "s", "tolerance_upper": 0.05}, "20 +0.05"),
        ({"kind": "linear", "value": 20.0, "source_id": "s", "tolerance_lower": -0.05}, "20 -0.05"),
    ],
)
def test_dimension_format_label_variants(kwargs, expected):
    assert Dimension(**kwargs).format_label() == expected


@pytest.mark.parametrize(
    ("bad_dim", "err_match"),
    [
        ({"kind": "linear", "value": 20.0, "source_id": "src", "owner_view": "ghost"}, "owner_view"),
        ({"kind": "linear", "value": 20.0, "source_id": "src", "target_entity_index": 9}, "target_entity_index"),
    ],
)
def test_drawing_spec_rejects_invalid_dimension_view_or_entity_reference(bad_dim, err_match):
    with pytest.raises(ValidationError, match=err_match):
        DrawingSpec.model_validate(
            {
                "schema_version": "1.0",
                "project": {"name": "Invalid", "drawing_type": "part"},
                "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
                "sheet": {"size": "A4", "orientation": "landscape", "scale": "1:1"},
                "requirements": {"views": ["front"]},
                "geometry": {
                    "entities": [
                        {"kind": "circle", "layer": "OUTLINE", "center": [0.0, 0.0], "radius": 10.0, "source_id": "src"}
                    ]
                },
                "dimensions": [bad_dim],
                "provenance": [{"id": "src", "file": "b.md", "locator": "1", "confidence": 1.0}],
            }
        )


def test_font_glyph_metrics_distinguish_narrow_latin_from_fullwidth_cjk_and_validate_inputs():
    fp = Path(findfont("DejaVu Sans")).resolve()
    narrow = measure_text_width_mm("iiii1111", 3.5, font_path=fp)
    wide_latin = measure_text_width_mm("WWWWMMMM", 3.5, font_path=fp)
    cjk = measure_text_width_mm("技术要求未注公差", 3.5)
    multiline = measure_text_width_mm("SHORT\n技术要求未注公差", 3.5)

    assert narrow < wide_latin < cjk
    assert cjk == pytest.approx(8 * 3.5, rel=0.05)
    assert multiline == pytest.approx(cjk)

    with pytest.raises(ValueError, match="height_mm"):
        measure_text_width_mm("abc", 0.0)
    with pytest.raises(ValueError, match="width_factor"):
        measure_text_width_mm("abc", 3.5, width_factor=-1.0)


def _render_projected_profile(tmp_path, scale, shape, *, width=100, external=True):
    common = {"layer": "OUTLINE", "source_id": "src"}
    if shape == "circles":
        entities = [dict(common, kind="circle", radius=10, center=p) for p in [[15, 8], [95, 48]]]
    else:
        vertices = ([(10, 0), (85, 0), (100, 15), (100, 45), (85, 60), (5, 60), (0, 55), (0, 10)]
                    if shape == "bevels" else
                    [(0, 0), (100, 0), (100, 52), (85, 52), (85, 60), (65, 60), (65, 52), (0, 52)])
        if shape == "roundoff":
            vertices = [(100.003 if x == 100 else x, y) for x, y in vertices]
        entities = [dict(common, kind="line", start=list(a), end=list(b))
                    for a, b in zip(vertices, vertices[1:] + vertices[:1])]
    # Hidden features at fictitious corners must not override visible extrema.
    if shape == "bevels":
        entities.append(dict(kind="line", layer="HIDDEN", source_id="src", start=[0, 0], end=[100, 0]))
    spec = DrawingSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "Projected profile", "drawing_number": "EXT-01", "drawing_type": "part"},
        "standard": {"family": "GB/T", "units": "mm", "projection": "first-angle"},
        "sheet": {"size": "A2" if scale == "2:1" else "A3", "orientation": "landscape", "scale": scale},
        "requirements": {"views": ["front"]},
        "geometry": {"view_entity_indices": {"front": list(range(len(entities)))}, "entities": entities,
                     "parameters": {"projected_from_3d_file": "example.step"} if external else {}},
        "dimensions": [dict(kind="linear", source_id="src", owner_view="front", orientation=axis, value=value)
                       for axis, value in [("horizontal", width), ("vertical", 60)]],
        "provenance": [{"id": "src", "file": "example.step", "locator": "test", "confidence": 1.0}],
    })
    standard = load_standard(PROFILE_PATH)
    fonts = _fonts()
    doc = ezdxf.readfile(write_dxf(spec, standard, fonts, tmp_path / "raw.dxf").path)
    plan = apply_annotations(doc, plan_layout(spec, standard), spec, standard, fonts)
    file = tmp_path / "sheet.dxf"
    doc.saveas(file)
    return file, plan, spec


@pytest.mark.parametrize("scale", ["1:2", "1:1", "2:1"])
@pytest.mark.parametrize("shape", ["bevels", "boss", "circles"])
def test_projected_extents_start_at_the_drawn_features_after_centering(tmp_path, scale, shape):
    """The box corners of a bevelled plate or raised boss can lie in empty space."""
    from cad_skill_core.inspection.unified_acceptance import run_unified_acceptance

    file, plan, _ = _render_projected_profile(tmp_path, scale, shape)
    reopened = ezdxf.readfile(file)
    view, = plan.views
    dims = list(reopened.modelspace().query("DIMENSION"))
    assert len(dims) == 2
    expected = {
        "bevels": [((0, 10), (100, 15)), ((85, 0), (85, 60))],
        "boss": [((0, 0), (100, 0)), ((100, 0), (85, 60))],
        "circles": [((5, 8), (105, 48)), ((15, -2), (95, 58))],
    }[shape]
    for dim, nominal, pair in zip(dims, [100, 60], expected):
        assert dim.dxf.text == "<>"
        assert dim.get_measurement() / view.scale == pytest.approx(nominal)
        for actual, (x, y) in zip((dim.dxf.defpoint2, dim.dxf.defpoint3), pair):
            assert tuple(actual)[:2] == pytest.approx((view.translation[0] + view.scale * x,
                                                     view.translation[1] + view.scale * y), abs=1e-7)
    rules = tmp_path / "quality.json"
    rules.write_text('{"schema":"cad-drawing-quality/v1","dimensions":{"absolute_mm":0.01,'
                     '"relative":0,"minimum_count":2}}', encoding="utf8")
    report = run_unified_acceptance(file, quality_rules=rules, run_native_delivery=False)
    quality = report["checks_by_id"]["drawing_quality"]
    assert quality["status"] == "passed", quality["evidence"]
    assert all(row["local_feature_support"] == [True, True] for row in quality["evidence"]["observations"]["dimensions"])


@pytest.mark.parametrize("external,width", [(False, 100), (True, 98)])
def test_exterior_points_are_not_inferred_for_other_linear_dimensions(tmp_path, external, width):
    file, plan, _ = _render_projected_profile(tmp_path, "1:1", "boss", width=width, external=external)
    first = next(a for a in plan.annotations if a.kind == "dimension")
    assert not first.projection_extrema
    dim = ezdxf.readfile(file).modelspace().query("DIMENSION").first
    assert dim.get_measurement() == pytest.approx(width)


@pytest.mark.parametrize("hit", ["text", "arrow", "dimension_line"])
def test_projected_extensions_cannot_cross_protected_dimension_ink(tmp_path, hit):
    from cad_skill_core.layout.annotations import allowed_annotation_pair

    file, plan, _ = _render_projected_profile(tmp_path, "1:1", "bevels")
    first, second = [a for a in plan.annotations if a.kind == "dimension"]
    assert first.projection_extrema and second.projection_extrema
    doc = ezdxf.readfile(file)
    horizontal, vertical = list(doc.modelspace().query("DIMENSION"))
    block = doc.blocks.get(vertical.dxf.geometry)
    if hit == "text":
        point = block.query("MTEXT").first.dxf.insert
    elif hit == "arrow":
        point = block.query("INSERT").first.dxf.insert
    else:
        line = next(e for e in block.query("LINE") if abs(e.dxf.start.x - e.dxf.end.x) < 1e-6)
        point = (line.dxf.start + line.dxf.end) * .5
    # Only the extension is added. Text and the two dimension line bodies
    # remain disjoint, so a bounding-box exception alone would miss it.
    doc.blocks.get(horizontal.dxf.geometry).add_line((point.x, point.y - 4), (point.x, point.y + 4))
    assert not allowed_annotation_pair(first, second, first_entity=horizontal, second_entity=vertical)


def test_nominal_rounding_keeps_exact_projected_measurement_and_detects_sub_decimal_edit(tmp_path):
    file, plan, spec = _render_projected_profile(tmp_path, "1:2", "roundoff")
    doc = ezdxf.readfile(file)
    dimension = doc.modelspace().query("DIMENSION").first
    assert dimension.dxf.text == "<>"
    scale = plan.views[0].scale
    assert dimension.get_measurement() / scale == pytest.approx(100.003, abs=1e-8)

    def dimension_errors(path):
        audit = inspect_drawing(spec, path, plan, load_standard(PROFILE_PATH), _fonts())
        return [issue for issue in audit.issues if issue.code == "SEMANTIC_DIMENSION_VALUE"]

    assert not dimension_errors(file)
    # Both values display as 100.00. A 0.001 mm change in the geometric
    # measurement must still be detected using the unrounded reference.
    dimension.dxf.defpoint3 += (0.001 * scale, 0, 0)
    altered = tmp_path / "altered.dxf"
    doc.saveas(altered)
    assert dimension_errors(altered)


@pytest.mark.parametrize("edit", ["off_feature", "translated", "off_plane", "multiplier", "mirrored_z"])
def test_projected_extrema_reject_equal_readings_detached_from_the_plan(tmp_path, edit):
    file, plan, spec = _render_projected_profile(tmp_path, "1:2", "bevels")
    doc = ezdxf.readfile(file)
    dim = doc.modelspace().query("DIMENSION").first
    initial = dim.get_measurement()

    def dimension_errors(path):
        audit = inspect_drawing(spec, path, plan, load_standard(PROFILE_PATH), _fonts())
        return [issue for issue in audit.issues if issue.code == "SEMANTIC_DIMENSION_VALUE"]

    assert not dimension_errors(file)
    if edit == "off_feature":
        dim.dxf.defpoint2 += (0., 0.123, 0.)
    elif edit == "translated":
        dim.dxf.defpoint2 += (1., 0., 0.)
        dim.dxf.defpoint3 += (1., 0., 0.)
    elif edit == "off_plane":
        dim.dxf.defpoint3 += (0., 0., 1.)
    elif edit == "mirrored_z":
        dim.dxf.extrusion = (0., 0., -1.)
    else:
        override = dim.override()
        override["dimlfac"] = 1.5
        override.commit()
    assert abs(dim.get_measurement()) == pytest.approx(initial)
    altered = tmp_path / "detached.dxf"
    doc.saveas(altered)
    assert dimension_errors(altered)
