"""Exercise boolean-step against native STEP files with world placements."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from cad_skill_core.cli import main


@pytest.fixture
def boxes(tmp_path):
    pytest.importorskip('OCP.STEPControl')
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.gp import gp_Pnt

    def box(name, origin):
        writer = STEPControl_Writer()
        box = BRepPrimAPI_MakeBox(gp_Pnt(*origin), 10, 6, 4).Shape()
        assert writer.Transfer(box, STEPControl_AsIs) == IFSelect_RetDone
        destination = tmp_path / f'{name}.step'
        assert writer.Write(str(destination)) == IFSelect_RetDone
        return destination

    return box


@pytest.mark.parametrize('operation, expected', [('cut', 120), ('common', 120), ('fuse', 360)])
def test_world_space_boolean_and_result_readback(boxes, tmp_path, operation, expected):
    base = boxes('base', (20, 4, -3))
    tool = boxes('tool', (25, 4, -3))
    result = tmp_path / 'boolean output' / 'result.step'
    digest = hashlib.sha256(base.read_bytes()).digest()
    command = [sys.executable, '-m', 'cad_skill_core.cli', 'boolean-step', str(base), str(tool),
               '--op', operation, '--out', str(result), '--json']
    proc = subprocess.run(command, text=True, capture_output=True, check=True)
    report = json.loads(proc.stdout)
    assert report['status'] == 'passed'
    assert report['solid_count'] == 1
    assert report['readback_volume_mm3'] == pytest.approx(expected)
    assert hashlib.sha256(base.read_bytes()).digest() == digest
    assert result.read_bytes().startswith(b'ISO-10303-21;')


def test_empty_intersection_and_input_overwrite_do_not_replace_files(boxes, tmp_path):
    base = boxes('base', (0, 0, 0))
    tool = boxes('tool', (100, 0, 0))
    alias = tmp_path / 'alias.step'
    try:
        alias.symlink_to(base)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # A hard link also exercises samefile when creating symlinks requires
        # a Windows privilege unavailable to the current user.
        alias.hardlink_to(base)
    assert alias.samefile(base)
    digest = base.read_bytes()
    result = tmp_path / 'existing.stp'
    result.write_text('existing output')

    def run(output, operation):
        return main(['boolean-step', str(base), str(tool), '--op', operation, '--out', str(output)])

    assert run(alias, 'cut') != 0
    assert base.read_bytes() == digest
    assert run(result, 'cut') != 0
    assert result.read_text() == 'existing output'
    empty = tmp_path / 'empty.stp'
    assert run(empty, 'common') != 0
    assert not empty.exists()
