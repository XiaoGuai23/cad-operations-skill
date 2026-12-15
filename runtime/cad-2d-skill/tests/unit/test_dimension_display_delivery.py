"""The cache plotted by CAD can disagree with a correct DIMENSION measurement."""

import ezdxf
import pytest

from cad_skill_core.inspection.unified_acceptance import _cross_check_geometry_associations
from cad_skill_core.inspection.legacy_audit import _measure_true_dimension_geometry
from cad_skill_core.revision.post_verify import resolve_effective_dimlfac
from cad_skill_core.web_assets import resolve_public_doc_or_example_file


def test_delivery_checks_actual_mm_dimension_blocks_for_both_placeholders():
    source = resolve_public_doc_or_example_file(
        "examples", "public-regressions/case-01-fake-dim-wrong-geometry/inputs/fixed.dxf",
    )
    doc = ezdxf.readfile(source)
    assert not _cross_check_geometry_associations(doc)  # legacy light tier
    mismatches = _cross_check_geometry_associations(doc, verify_mm_display=True)
    assert {(m["raw_text"], m["displayed_value"], m["measured_geometry_value"])
            for m in mismatches if m["code"] == "DIMENSION_TEXT_GEOMETRY_MISMATCH"} == {
        ("<>", 10000, 100), ("⌀<>", 2000, 20),
    }


@pytest.mark.parametrize("unit,factor", [(4, 1), (4, 2), (6, 1000)])
def test_explicit_conversion_is_respected(unit, factor):
    doc = ezdxf.new("R2018", setup=True)
    doc.units = unit
    msp = doc.modelspace()
    msp.add_line((0, 0), (100, 0))
    dim = msp.add_linear_dim(base=(50, -12), p1=(0, 0), p2=(100, 0), override={"dimlfac": factor})
    dim.render()
    assert resolve_effective_dimlfac(doc, dim.dimension) == factor
    assert _measure_true_dimension_geometry(dim.dimension) == 100 * factor
    assert not _cross_check_geometry_associations(doc, verify_mm_display=True)
