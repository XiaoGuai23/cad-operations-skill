import ezdxf
import pytest

from cad_skill_core.revision.ir_engine import execute_revision_ir


def test_batch_resizes_only_exact_nominal_in_selection_and_syncs_native_dimension(tmp_path):
    doc = ezdxf.new("R2018", setup=True)
    doc.units = 4
    msp = doc.modelspace()
    cases = [(0, 100), (120, 100.05), (240, 100)]
    circles = []
    dims = []
    for x, diameter in cases:
        circles.append(msp.add_circle((x, 0), diameter / 2).dxf.handle)
        dim = msp.add_diameter_dim(center=(x, 0), radius=diameter / 2, angle=0)
        dim.render()
        dims.append(dim.dimension.dxf.handle)
    original = tmp_path / "original.dxf"
    doc.saveas(original)
    op = {"op": "modify_where", "where": {"dxftype": "CIRCLE", "diameter_eq": 100}, "set_diameter": 110}
    result = execute_revision_ir(original, tmp_path / "out", {"operations": [op]}, region_box=(-60, -60, 180, 60))
    assert result["verification"]["passed"]
    revised = ezdxf.readfile(result["output_path"])
    assert [2 * revised.entitydb[h].dxf.radius for h in circles] == pytest.approx([110, 100.05, 100])
    assert [revised.entitydb[h].get_measurement() for h in dims] == pytest.approx([110, 100.05, 100])
