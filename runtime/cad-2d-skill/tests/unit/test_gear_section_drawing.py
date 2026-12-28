"""Section regressions: the material cut and the retained projection differ."""

from __future__ import annotations

from math import cos, radians, sin, sqrt

import ezdxf
import pytest

from cad_skill_core.dxf_metadata import save_dxf
from cad_skill_core.geometry.entities import CircularEntity, HatchEntity, LineEntity
from cad_skill_core.geometry.parametric import (
    GearSectionParameters,
    SpurGearParameters,
    build_gear_geometry,
    build_gear_section,
    build_spur_gear_geometry,
    draw_gear_section,
    verify_orthographic_consistency,
)


def wheel(**updates):
    size = dict(module_mm=4, teeth=41, face_width=60, bore_diameter=40,
                hub_diameter=68, hub_width=68, rim_inner_diameter=128,
                web_thickness=16, web_hole_count=6, web_hole_diameter=14,
                web_hole_pcd=98, web_hole_angle_deg=0)
    return SpurGearParameters(**{**size, **updates})


def spans(space, axial, axis="horizontal"):
    """Take the union of all continuous outline edges on a face station."""
    lines = []
    for ent in space:
        if ent.dxf.layer not in ("粗实线", "OUTLINE"):
            continue
        if ent.dxftype() == "LINE":
            pts = [ent.dxf.start, ent.dxf.end]
        elif ent.dxftype() == "LWPOLYLINE":
            pts = list(ent.get_points("xy"))
            if ent.closed:
                pts += pts[:1]
        else:
            continue
        for a, b in zip(pts, pts[1:]):
            if axis == "vertical":
                a, b = (a[1]-110, a[0]-150), (b[1]-110, b[0]-150)
            else:
                a, b = (a[0]-150, a[1]-110), (b[0]-150, b[1]-110)
            if a[0] == b[0] == axial:
                lines.append(sorted((a[1], b[1])))
    result = []
    for lo, hi in sorted(lines):
        if result and lo == result[-1][1]:
            result[-1][1] = hi
        else:
            assert not result or lo > result[-1][1], "overlapping boundary lines"
            result.append([lo, hi])
    return result


@pytest.mark.parametrize("assembly", [True, False])
@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
@pytest.mark.parametrize("hub_width", [52, 60, 68])
def test_visible_rear_edges_in_saved_part_and_assembly(tmp_path, assembly, axis, hub_width):
    doc = ezdxf.new("R2018")
    p = wheel(hub_width=hub_width)
    span = (-51, 51) if assembly else None
    draw_gear_section(doc.modelspace(), p, origin=(150, 110), axis=axis, shaft_span=span)
    path = tmp_path / "section.dxf"
    save_dxf(doc, path)
    reopened = ezdxf.readfile(path)
    audit = reopened.audit()
    assert not audit.errors and not audit.fixes
    m = reopened.modelspace()
    assert len(m.query("HATCH")) == 4
    assert all(e.dxf.color == 256 for e in m)
    assert all(e.dxf.linetype == "BYLAYER" for e in m)
    assert all(e.dxf.layer in {"粗实线", "中心线", "剖面线"} for e in m)
    for sign in [-1, 1]:
        rim = spans(m, sign * 30, axis)
        hub = spans(m, sign * hub_width / 2, axis)
        web = spans(m, sign * 8, axis)
        assert web == [[-64, -34], [34, 64]]
        if hub_width > 60:
            assert rim == [[-86, -34], [34, 86]]
        else:
            assert rim == ([[-86, -20], [20, 86]] if assembly else [[-86, 86]])
        if hub_width != 60:
            assert hub == ([[-34, -20], [20, 34]] if assembly else [[-34, 34]])
    # Exact hatches stop at the roots and at each opening. Their polygon
    # areas independently verify the recessed web and the free bore.
    from ezdxf.math import area
    cut = sum(area([(x, y) for x, y, _ in h.paths[0].vertices]) for h in m.query("HATCH"))
    assert cut == pytest.approx(2 * ((77-64)*60 + (64-34-14)*16 + (34-20)*hub_width))


@pytest.mark.parametrize("count, angle, openings", [(6, 0, 2), (6, 30, 0), (5, 0, 1), (6, 5, 2)])
def test_only_holes_intersected_by_the_cut_plane_interrupt_the_hatch(count, angle, openings):
    p = wheel(web_hole_count=count, web_hole_angle_deg=angle)
    entities = build_gear_section(p)
    hatches = [e for e in entities if isinstance(e, HatchEntity)]
    assert len(hatches) == 2 + openings
    if angle == 5:
        middle = 49*cos(radians(5))
        half_chord = sqrt(7**2 - (49*sin(radians(5)))**2)
        for side in (-8, 8):
            assert any(
                isinstance(e, LineEntity) and e.layer == "OUTLINE" and
                e.start[0] == e.end[0] == side and
                sorted([e.start[1], e.end[1]]) == pytest.approx([middle-half_chord, middle+half_chord])
                for e in entities
            )
    built = build_spur_gear_geometry(p)
    assert not verify_orthographic_consistency(built.entities, built.view_entity_indices)
    face = [built.entities[i] for i in built.view_entity_indices["left"]]
    holes = [e for e in face if isinstance(e, CircularEntity) and e.radius == 7]
    assert len(holes) == count
    assert holes[0].center == pytest.approx((-49*sin(radians(angle)), 49*cos(radians(angle))))
    assert all(d["target_entity_index"] is None or d["target_entity_index"] in
               built.view_entity_indices[d["owner_view"]] for d in built.dimensions)


def test_invalid_sizes_and_missing_inputs_do_not_create_drawings():
    for change in [
        {"hub_width": None}, {"hub_width": 16}, {"web_thickness": 60},
        {"rim_inner_diameter": 154}, {"hub_diameter": 40}, {"web_hole_diameter": None},
        {"web_hole_count": 0}, {"web_hole_count": 50}, {"web_hole_pcd": 82},
        {"web_hole_angle_deg": float("nan")}, {"web_hole_pcd": 114},
        {"keyway_width": 8}, {"keyway_depth": 5}, {"keyway_width": 40, "keyway_depth": 4},
        {"keyway_width": 12, "keyway_depth": 14},
    ]:
        with pytest.raises(ValueError):
            wheel(**change)
    p = wheel()
    doc = ezdxf.new()
    for change in [{"shaft_span": (-30, 51)}, {"origin": (0, float("nan"))}, {"axis": "auto"}]:
        with pytest.raises(ValueError):
            draw_gear_section(doc.modelspace(), p, **change)
        assert not list(doc.modelspace())


def test_explicit_transverse_diameters_do_not_imply_a_spur_gear_or_recompute_the_radii():
    body = wheel(hub_width=52).model_dump(exclude={"module_mm", "teeth"})
    p = GearSectionParameters(tip_diameter=176.185, pitch_diameter=163.442, root_diameter=151.75, **body)
    gear = build_gear_geometry(p)
    assert gear.parameters["part_family"] == "gear-section"
    assert "module_mm" not in gear.parameters and "teeth" not in gear.parameters
    assert not verify_orthographic_consistency(gear.entities, gear.view_entity_indices)
    end_circles = {e.radius * 2 for i in gear.view_entity_indices["left"]
                   if isinstance(e := gear.entities[i], CircularEntity)}
    assert {176.185, 163.442, 151.75} <= end_circles
    cut = [e for e in build_gear_section(p) if isinstance(e, HatchEntity)]
    assert max(abs(radial) for hatch in cut for _, radial in hatch.boundary) == 151.75 / 2
    with pytest.raises(ValueError):
        GearSectionParameters(tip_diameter=170, pitch_diameter=135, root_diameter=155, **body)


def test_plain_disk_has_no_unrequested_keyway_holes_or_hub_outline():
    result = build_spur_gear_geometry(SpurGearParameters())
    circles = [result.entities[i] for i in result.view_entity_indices["top"]
               if isinstance(result.entities[i], CircularEntity)]
    assert len(circles) == 4
    assert all(e.is_full_circle and e.center == (0, 0) for e in circles)
    assert {e.radius for e in circles} == {12, 38.25, 42, 45}
    assert len([e for e in result.entities if isinstance(e, HatchEntity)]) == 2


@pytest.mark.parametrize("dimensions", [{}, {"keyway_width": 8, "keyway_depth": 3}])
def test_3d_projection_uses_only_the_modeled_slot_and_matches_the_mesh(dimensions):
    from cad_skill_core.modeling3d.mesh_kernel import build_solid_mesh
    from cad_skill_core.modeling3d.models import Model3DSpec
    from cad_skill_core.modeling3d.projection import project_model3d_to_drawing_spec

    model = Model3DSpec.model_validate({
        "schema_version": "1.0",
        "project": {"name": "gear", "drawing_number": "G-01"},
        "body": {"kind": "spur_gear_3d", "teeth": 24, "module_mm": 3,
                 "bore_diameter": 20, "source_id": "src1", **dimensions},
        "provenance": [{"id": "src1", "file": "gear.json", "locator": "L1"}],
    })
    mesh = build_solid_mesh(model.body, circle_segments=48)
    spec = project_model3d_to_drawing_spec(model, scale="1:1")
    part = spec.geometry
    top = [part.entities[i] for i in part.view_entity_indices["top"]]
    assert len([e for e in top if isinstance(e, CircularEntity)]) == 4
    bore = next(e for e in top if isinstance(e, CircularEntity) and e.radius == 10)
    assert 180 < bore.sweep < 360
    slot = next(e for e in top if e.kind == "polyline")
    assert not slot.closed
    for u, v in slot.vertices:
        assert any(x == pytest.approx(u) and y == pytest.approx(v) for x, y, _ in mesh.vertices)
    assert not verify_orthographic_consistency(part.entities, part.view_entity_indices)


def test_webbed_gear_preserves_three_view_orientation_and_dimension_targets():
    params = wheel(keyway_width=10, keyway_depth=4)
    part = build_spur_gear_geometry(params)
    assert part.parameters["section_axis"] == "horizontal"
    assert part.views == ["front", "top", "left"]
    dims = {d["param_key"]: d for d in part.dimensions}
    assert len(dims) == len(part.dimensions), "do not repeat the tip dimension"
    for key, value in {
        "root_diameter":154, "pitch_diameter":164, "tip_diameter":172,
        "hub_width":68, "hub_diameter":68, "bore_diameter":40, "web_thickness":16,
        "rim_inner_diameter":128, "web_hole_pcd":98, "web_hole_diameter":14, "face_width":60,
    }.items():
        assert dims[key]["value"] == value
        owner = dims[key]["owner_view"]
        index = dims[key]["target_entity_index"]
        if index is None:
            continue
        assert index in part.view_entity_indices[owner]
        obj = part.entities[index]
        if isinstance(obj, CircularEntity):
            assert obj.radius * 2 == value
        else:
            points = [obj.start, obj.end] if isinstance(obj, LineEntity) else obj.vertices
            axis = 1 if dims[key]["orientation"] == "vertical" else 0
            extent = [p[axis] for p in points]
            assert max(extent) - min(extent) == value
    assert dims["web_hole_diameter"]["prefix"] == "6×⌀"
    hole = part.entities[dims["web_hole_diameter"]["target_entity_index"]]
    assert hole.center[0] > 0 and hole.center[1] < 0
    assert dims["keyway_width"]["owner_view"] == "left"
    assert dims["keyway_width"]["orientation"] == "horizontal"
    keyway = part.entities[dims["keyway_width"]["target_entity_index"]]
    assert max(y for x, y in keyway.vertices) == 24


def test_template_layer_names_styles_and_hatch_directions_are_preserved():
    doc = ezdxf.new("R2018", setup=["linetypes"])
    layers = {"OUTLINE":"A-visible", "CENTER":"A-axis", "HATCH":"A-hatch"}
    for name in layers.values():
        doc.layers.add(name, color=5, lineweight=40)
    prior = [e.dxf.name for e in doc.layers]
    members = draw_gear_section(doc.modelspace(), wheel(), layer_map=layers, hatch_angle=-45)
    assert [e.dxf.name for e in doc.layers] == prior
    assert all(doc.layers.get(name).color == 5 for name in layers.values())
    assert all(e.dxf.layer in layers.values() and e.dxf.color == 256 for e in members)
    for hatch in doc.modelspace().query("HATCH"):
        assert (hatch.dxf.pattern_angle + 45) % 180 == 135


def test_a_keyway_behind_a_through_shaft_stops_at_its_outer_wall():
    doc = ezdxf.new()
    p = wheel(keyway_width=10, keyway_depth=4)
    draw_gear_section(doc.modelspace(), p, origin=(150, 110), shaft_span=(-50, 51))
    for end in (-34, 34):
        assert spans(doc.modelspace(), end) == [[-34, -20], [20, 34]]
    # The shaft fills the bore without hiding the slot above the shaft.
    assert any(
        e.dxf.layer == "粗实线" and e.dxf.start.xy == (116, 130) and e.dxf.end.xy == (184, 130)
        for e in doc.modelspace().query("LINE")
    )


def _fitted_dimension(scale, *, diameter=False, family="gear-section", actual=40, label="⌀40H7(+0.025/0)"):
    from types import SimpleNamespace
    from cad_skill_core.layout.annotations import _set_sheet_measurement_factors
    from cad_skill_core.schema.models import Dimension, Geometry

    doc = ezdxf.new("R2018", units=4)
    doc.dimstyles.new("DIM", dxfattribs={"dimdec": 2, "dimzin": 8, "dimdsep": 44})
    space = doc.modelspace()
    if diameter:
        fit = space.add_diameter_dim(center=(0, 0), radius=actual*scale/2, angle=45, dimstyle="DIM", text=label)
    else:
        fit = space.add_linear_dim(base=(0, 6), p1=(0, 0), p2=(actual*scale, 0), dimstyle="DIM", text=label)
    fit.render()
    space.add_linear_dim(base=(0, 16), p1=(0, 0), p2=(163.442*scale, 0), dimstyle="DIM", text="⌀163.442").render()
    spec = SimpleNamespace(
        geometry=Geometry(parameters={
            "part_family": family, "section_axis": "horizontal", "bore_diameter_mm": 40,
            "iso_tolerance_zones": {"bore_diameter": "H7"}, "pitch_diameter_mm": 163.442,
        }),
        dimensions=[
            Dimension(kind="diameter", prefix="⌀", param_key="bore_diameter", source_id="gear", value=40,
                      tolerance_upper=0.025, tolerance_lower=0),
            Dimension(kind="diameter", prefix="⌀", param_key="pitch_diameter", source_id="gear", value=163.442),
        ],
    )
    plan = SimpleNamespace(
        views=[SimpleNamespace(name="front", scale=scale)],
        annotations=[SimpleNamespace(kind="dimension", owner_view="front", shaft_diameter=False)] * 2,
    )
    _set_sheet_measurement_factors(doc, plan, [(0, 1), (1, 2)], spec)
    return doc


@pytest.mark.parametrize("scale,diameter", [(1, False), (0.5, False), (0.5, True)])
def test_gear_dimensions_keep_fit_and_decimal_precision_after_regeneration(tmp_path, scale, diameter):
    doc = _fitted_dimension(scale, diameter=diameter)
    path = tmp_path / "fit.dxf"
    save_dxf(doc, path)
    reopened = ezdxf.readfile(path)
    fit, pitch = reopened.modelspace().query("DIMENSION")
    assert fit.dxf.text == ("" if diameter else "⌀") + "<>H7(+0.025/0)"
    assert pitch.dxf.text == "⌀<>"
    for dim, nominal, text in [(fit, 40, "⌀40H7(+0.025/0)"), (pitch, 163.442, "⌀163.442")]:
        assert dim.get_measurement() * dim.override().get("dimlfac", 1) == pytest.approx(nominal)
        dim.override().render()
        displayed, = dim.get_geometry_block().query("TEXT MTEXT")
        assert displayed.dxf.text.replace("%%c", "⌀") == text


@pytest.mark.parametrize("options", [
    {"actual": 39}, {"label": "⌀40H8(+0.039/0)"}, {"family": "flange"},
])
def test_unconfirmed_override_and_non_gear_dimension_remain_unchanged(options):
    doc = _fitted_dimension(0.5, **options)
    fit = doc.modelspace().query("DIMENSION").first
    assert fit.dxf.text == options.get("label", "⌀40H7(+0.025/0)")


@pytest.mark.parametrize("hub", [52, 60, 68])
def test_gear_width_lanes_and_fit_orientation(hub):
    part = build_gear_geometry(wheel(hub_width=hub))
    widths = [d["value"] for d in part.dimensions
              if d["owner_view"] == "front" and d["orientation"] == "horizontal"]
    assert widths == sorted({16, 60, hub})
    by_key = {d["param_key"]: d for d in part.dimensions}
    # The face-width extensions begin at the near tip and stay out of the cut.
    edge = part.entities[by_key["face_width"]["target_entity_index"]]
    assert edge.start[1] == edge.end[1] == -86
    assert by_key["bore_diameter"]["orientation"] != by_key["rim_inner_diameter"]["orientation"]


@pytest.mark.parametrize("width", [10, 16])
def test_gear_short_text_clears_other_extension_lines(width):
    from types import SimpleNamespace
    from ezdxf import bbox
    from cad_skill_core.layout.annotations import _emit
    from cad_skill_core.layout.models import AnnotationLayout, Bounds

    doc = ezdxf.new("R2018")
    doc.dimstyles.new("DIM", dxfattribs={"dimtxt": 3.5, "dimasz": 3.5})
    # Scale 1:2. A narrow label can sit between outside arrows, or clear
    # both the 60 and 68 mm extension lines on the right if it will not fit.
    labels = [
        AnnotationLayout("dimension", str(value), Bounds(-20, -36, 20, 0), "DIM",
                         points=((-value/4, 0), (value/4, -12*i)), owner_view="front")
        for i, value in enumerate((width, 60, 68), 1)
    ]
    plan = SimpleNamespace(annotations=labels, dimension_arrow_size_mm=3.5, dimension_text_height_mm=3.5)
    for label in labels:
        _emit(doc.modelspace(), label, plan, gear=True)
    inside, *others = doc.modelspace().query("DIMENSION")
    box = bbox.extents(inside.get_geometry_block().query("TEXT MTEXT"))
    for other in others:
        for line in other.get_geometry_block().query("LINE"):
            if abs(line.dxf.start.x - line.dxf.end.x) < 1e-7:
                assert not box.extmin.x - 0.5 <= line.dxf.start.x <= box.extmax.x + 0.5
