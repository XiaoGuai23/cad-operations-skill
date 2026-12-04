"""External STEP projection must preserve units, visibility and first-angle alignment."""

import json
import sys

import ezdxf
from ezdxf import bbox
import pytest

from cad_skill_core.cli import main


def test_missing_backend_preserves_destination(tmp_path, monkeypatch, capsys):
    source = tmp_path / 'input.stp'
    source.write_text('ISO-10303-21;')
    destination = tmp_path / 'views.dxf'
    destination.write_text('previous output')
    monkeypatch.setitem(sys.modules, 'OCP.STEPControl', None)
    assert main(['project-step', str(source), '--out', str(destination), '--json']) == 1
    assert 'step-hlr' in json.loads(capsys.readouterr().err)['error']
    assert destination.read_text() == 'previous output'


def test_off_center_blind_bore_in_first_angle_views(tmp_path, capsys):
    pytest.importorskip('OCP.STEPControl')
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    base = BRepPrimAPI_MakeBox(gp_Pnt(21, 34, 56), 40, 25, 12).Shape()
    axis = gp_Ax2(gp_Pnt(30, 40, 62), gp_Dir(0, 0, 1))
    cutter = BRepPrimAPI_MakeCylinder(axis, 3, 10).Shape()
    writer = STEPControl_Writer()
    assert writer.Transfer(BRepAlgoAPI_Cut(base, cutter).Shape(), STEPControl_AsIs) == IFSelect_RetDone
    source = tmp_path / 'blind bore.step'
    assert writer.Write(str(source)) == IFSelect_RetDone

    destination = tmp_path / 'drawings' / 'views.dxf'
    assert main(['project-step', str(source), '--out', str(destination), '--json']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['projection'] == 'first-angle'
    doc = ezdxf.readfile(destination)
    assert doc.units == ezdxf.units.MM
    assert not doc.audit().has_errors
    model = doc.modelspace()
    bounds = {view: bbox.extents(model.query(f'*[layer=="{view}_VISIBLE"]'))
              for view in ('FRONT', 'TOP', 'LEFT')}
    front, top, left = (bounds[k] for k in ('FRONT', 'TOP', 'LEFT'))
    for bound, dimensions in ((front, (40,12)), (top,(40,25)), (left,(25,12))):
        assert tuple(bound.size)[:2] == pytest.approx(dimensions)
    assert top.extmax.y < front.extmin.y
    assert front.extmax.x < left.extmin.x
    assert top.extmin.x == pytest.approx(front.extmin.x)
    assert front.extmin.y == pytest.approx(left.extmin.y)
    bore = model.query('CIRCLE[layer=="TOP_VISIBLE"]').first
    assert bore.dxf.radius == pytest.approx(3)
    assert bore.dxf.center.x - top.extmin.x == pytest.approx(9)
    assert bore.dxf.center.y - top.extmin.y == pytest.approx(6)
    front_hidden = model.query('LINE[layer=="FRONT_HIDDEN"]')
    assert any(abs(e.dxf.start.x - (front.extmin.x + 6)) < 1e-6 and
               abs(e.dxf.end.x - e.dxf.start.x) < 1e-6 for e in front_hidden)
    assert doc.layers.get('FRONT_HIDDEN').dxf.linetype == 'HIDDEN'


def test_tilted_cylinder_produces_discretized_ellipses(tmp_path):
    pytest.importorskip('OCP.STEPControl')
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cad_skill_core.modeling3d.step_hlr import project_step

    source = tmp_path / 'tilted.stp'
    writer = STEPControl_Writer()
    axis = gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(1, 1, 1))
    assert writer.Transfer(BRepPrimAPI_MakeCylinder(axis, 4, 15).Shape(), STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(source)) == IFSelect_RetDone
    destination = tmp_path / 'tilted.dxf'
    project_step(source, destination, chord_tolerance=0.01)
    model = ezdxf.readfile(destination).modelspace()
    assert len(model.query('LWPOLYLINE[layer=="TOP_VISIBLE"]')) > 0
    assert len(model.query('LINE[layer=="TOP_VISIBLE"]')) >= 2
