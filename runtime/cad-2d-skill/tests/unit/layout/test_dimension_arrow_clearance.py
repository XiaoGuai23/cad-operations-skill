"""A radial leader can meet a linear arrow without touching either text or line body."""

import ezdxf
import pytest

from cad_skill_core.layout.annotations import allowed_annotation_pair, extract_dimension_text_and_line_geometry
from cad_skill_core.layout.models import AnnotationLayout, Bounds


def _dimensions(y: float):
    msp = ezdxf.new("R2018", setup=True).modelspace()
    overrides = {"dimscale": 1.0, "dimasz": 3.5, "dimtxt": 3.5, "dimtmove": 1, "dimtoh": 1}
    linear = msp.add_linear_dim(base=(76, 0), p1=(0, 7), p2=(152, 7), dimstyle="Standard", override=overrides.copy())
    radial = msp.add_diameter_dim(center=(24, 31), radius=12, location=(2.32, y), text="⌀24",
                                 dimstyle="Standard", override=overrides.copy())
    linear.render()
    radial.render()
    a = AnnotationLayout("dimension", "152", Bounds(-2, -3, 153, 8), "DIM", owner_view="front", dim_kind="aligned")
    b = AnnotationLayout("dimension", "⌀24", Bounds(-15, -3, 25, 32), "DIM", owner_view="front", dim_kind="diameter")
    return a, b, linear.dimension, radial.dimension


@pytest.mark.parametrize(("y", "clear"), [(0.04, False), (4.0, True)])
def test_radial_leader_keeps_clear_of_rendered_linear_arrow(y: float, clear: bool) -> None:
    linear, radial, length, diameter = _dimensions(y)
    # Contour checks ask for text alone before and after pairwise validation.
    original = extract_dimension_text_and_line_geometry(length, linear)
    assert len(original[0]) == 1
    assert allowed_annotation_pair(linear, radial, first_entity=length, second_entity=diameter) is clear
    assert allowed_annotation_pair(radial, linear, first_entity=diameter, second_entity=length) is clear
    assert extract_dimension_text_and_line_geometry(length, linear) == original
