"""An audit snapshot must include everything used for collision bounds."""

import ezdxf
import pytest

from cad_skill_core.inspection import legacy_audit


@pytest.mark.parametrize("oblique", [-85, 85, 87.5])
def test_text_using_style_dependent_extents_is_not_reusable(oblique):
    doc = ezdxf.new()
    text = doc.modelspace().add_text("Valve", dxfattribs={"insert": (3, 4), "oblique": oblique})
    assert legacy_audit._analytic_entity_extents_2d(text) is None
    state = legacy_audit._planar_snapshot([text])
    doc.styles.get("Standard").dxf.font = "other.ttf"
    assert state is None or not legacy_audit._matches_planar_snapshot([text], state)


def test_analytic_text_remains_reusable_until_edited():
    doc = ezdxf.new()
    text = doc.modelspace().add_text("Valve", dxfattribs={"insert": (3, 4), "oblique": 15})
    state = legacy_audit._planar_snapshot([text])
    assert state is not None and legacy_audit._matches_planar_snapshot([text], state)
    text.dxf.oblique = 85
    assert not legacy_audit._matches_planar_snapshot([text], state)
