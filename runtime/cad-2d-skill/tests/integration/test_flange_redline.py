"""Regression: a second group redline must update dimensions of mixed-size holes."""
from pathlib import Path

import ezdxf
import pytest

from cad_skill_core.revision.nl_revise import execute_nl_region_revision
from cad_skill_core.web_assets import resolve_public_asset_file


def test_partial_then_group_redline_keeps_native_dimensions_in_sync(tmp_path: Path):
    source = resolve_public_asset_file("flange-redline/flange.dxf")
    assert source is not None
    original = ezdxf.readfile(source).modelspace()
    holes = list(original.query('CIRCLE[layer=="FLANGE_BOLTS"]'))
    handles = [hole.dxf.handle for hole in holes]
    assert len(handles) == 4
    subset = execute_nl_region_revision(source, tmp_path / "first", "直径改为 18 mm", candidate_handles=handles[:1])
    all_holes = execute_nl_region_revision(
        Path(subset["output_path"]), tmp_path / "second", "直径改为 16 mm", candidate_handles=handles
    )
    for result, expected in [(subset, [18, 12, 12, 12]), (all_holes, [16] * 4)]:
        drawing = ezdxf.readfile(result["output_path"])
        for hole, diameter in zip(holes, expected, strict=True):
            actual = drawing.entitydb[hole.dxf.handle]
            assert actual.dxf.center == hole.dxf.center
            assert 2 * actual.dxf.radius == pytest.approx(diameter)
        dimensions = drawing.modelspace().query("DIMENSION")
        assert len(dimensions) == 4
        for dim in dimensions:
            center = (dim.dxf.defpoint + dim.dxf.defpoint4) / 2
            target = next(i for i, hole in enumerate(holes) if hole.dxf.center.isclose(center))
            assert dim.get_measurement() == pytest.approx(expected[target])
