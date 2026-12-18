"""A tessellated rim must not leave orphan envelope dimensions on a checked STEP."""
import hashlib
import math
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.modeling3d import hlr_projector as hlr


def _rotated_seam_cylinder(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    # The cylinder is vertical, its angular seam is not on either paper axis.
    axis = gp_Ax2(gp_Pnt(82., -47., 5.), gp_Dir(0., 0., 1.), gp_Dir(math.cos(.5), math.sin(.5), 0.))
    path = tmp_path / "turned.step"
    writer = STEPControl_Writer()
    assert writer.Transfer(BRepPrimAPI_MakeCylinder(axis, 12.5, 54.).Shape(), STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(path)) == IFSelect_RetDone
    return path


def test_offset_cylinder_supports_all_three_views_and_keeps_the_diameter_editable(tmp_path):
    path = _rotated_seam_cylinder(tmp_path)
    before = hashlib.sha256(path.read_bytes()).digest()
    result = hlr.project_external_3d_file_to_2d(path, tmp_path / "view", project_name="定位销", drawing_number="CYL-1")
    assert result["dxf_path"], result.get("audit_path")
    assert hashlib.sha256(path.read_bytes()).digest() == before
    assert result["views"] == ["front", "top", "left"]
    assert result["dimension_metadata"]["envelope"]["step_bounds_status"] == "corroborated"
    assert result["dimension_metadata"]["circle_edge_check"]["status"] == "matched"
    doc = ezdxf.readfile(Path(result["dxf_path"]))
    model = doc.modelspace()
    assert not doc.audit().errors
    assert len(model.query('CIRCLE[layer=="OUTLINE"]')) == 1
    dims = model.query("DIMENSION")
    assert sorted(d.dimtype for d in dims) == [0, 3]
    assert sorted(float(d.get_measurement()) * d.override().get("dimlfac") for d in dims) == pytest.approx([25., 54.])
    assert result["scale"] == "1:1"
    lines = model.query('LINE[layer=="OUTLINE"]')
    widths = [abs(e.dxf.end.x - e.dxf.start.x) for e in lines if abs(e.dxf.end.y - e.dxf.start.y) < 1e-7]
    assert sum(abs(length - 25.) < .001 for length in widths) >= 4
