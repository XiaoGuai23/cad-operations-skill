"""Independent CATIA STL checks. Fixtures do not require external project data."""

import struct

import numpy as np
import pytest

from cad_skill_core.modeling3d import catia_stl as stl


_VERTICES = np.array([[0., 0., 0.], [2., 0., 0.], [0., 3., 0.], [0., 0., 4.]])
_FACES = [[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]]
_LOCAL = _VERTICES[_FACES]
_ROTATION = np.array([[1., 0., 0.], [0., 0., 1.], [0., -1., 0.]])
_TRANSLATION = np.array([0., -32.10684, 288.])
_PLACED = _LOCAL @ _ROTATION.T + _TRANSLATION


def _binary(name, triangles):
    data = bytearray(struct.pack("<80sI", name.encode().ljust(80), len(triangles)))
    for face in triangles:
        normal = np.cross(face[1] - face[0], face[2] - face[0])
        data.extend(struct.pack("<12fH", *normal, *face.ravel(), 0))
    return bytes(data)


def test_read_single_and_concatenated_binary_stls_keep_instance_order(tmp_path):
    single = tmp_path / "single.stl"
    single.write_bytes(_binary("螺杆", _LOCAL))
    [(name, local)] = stl.read_catia_stl_segments(single)
    assembly = tmp_path / "assembly.stl"
    assembly.write_bytes(single.read_bytes() + _binary(name, _PLACED))
    first, second = stl.read_catia_stl_segments(assembly)
    assert first[0] == second[0] == name == "螺杆"
    np.testing.assert_array_equal(first[1], local)
    result = stl.fit_catia_stl_placement(local, second[1])
    world = np.array(result["world_transform_4x4"])
    np.testing.assert_allclose(world[:3, :3], _ROTATION, atol=1e-6)
    np.testing.assert_allclose(world[:3, 3], _TRANSLATION, atol=1e-5)
    assert np.linalg.det(world[:3, :3]) == pytest.approx(1.)
    assert result["triangle_count"] == result["vertex_count"] == 4
    assert 0 <= result["rms_error_mm"] <= result["max_error_mm"] < 1e-4


@pytest.mark.parametrize("corruption", [
    "empty", "truncated", "tail", "zero", "excess", "unnamed", "coordinate", "normal", "attribute", "degenerate",
])
def test_reject_damaged_segment_before_returning_any_partial_results(tmp_path, corruption):
    data = bytearray(_binary("pin", _LOCAL))
    if corruption == "empty":
        data.clear()
    elif corruption == "truncated":
        data = data + data[:-1]
    elif corruption == "tail":
        data.extend(b"x")
    elif corruption == "zero":
        struct.pack_into("<I", data, 80, 0)
    elif corruption == "excess":
        struct.pack_into("<I", data, 80, 0xffffffff)
    elif corruption == "unnamed":
        data[:80] = bytes(80)
    elif corruption == "coordinate":
        struct.pack_into("<f", data, 96, np.inf)
    elif corruption == "normal":
        struct.pack_into("<f", data, 84, np.nan)
    elif corruption == "attribute":
        struct.pack_into("<H", data, 132, 2)
    else:
        data[96:108] = data[108:120]
    path = tmp_path / "invalid.stl"
    path.write_bytes(data)
    with pytest.raises(ValueError):
        stl.read_catia_stl_segments(path)


@pytest.mark.parametrize("limit", ["_MAX_SEGMENTS", "_MAX_TOTAL_TRIANGLES"])
def test_cumulative_limits_apply_across_segments(tmp_path, monkeypatch, limit):
    monkeypatch.setattr(stl, limit, 1 if limit == "_MAX_SEGMENTS" else 7)
    path = tmp_path / "two.stl"
    path.write_bytes(_binary("pin", _LOCAL) * 2)
    with pytest.raises(ValueError):
        stl.read_catia_stl_segments(path)


def test_fit_rejects_open_seams_mirrors_rescaling_and_unproven_correspondence():
    seam = _PLACED.copy()
    seam[0, 0, 0] += 1e-7
    with pytest.raises(ValueError, match="seam"):
        stl.fit_catia_stl_placement(_LOCAL, seam)
    with pytest.raises(ValueError, match="reflection"):
        stl.fit_catia_stl_placement(_LOCAL, _PLACED * [-1, 1, 1])
    with pytest.raises(ValueError, match="rigid fit"):
        stl.fit_catia_stl_placement(_LOCAL, _PLACED * 1.01)
    with pytest.raises(ValueError, match="topology"):
        stl.fit_catia_stl_placement(_LOCAL, _PLACED[[1, 0, 2, 3]])
    with pytest.raises(ValueError, match="duplicate"):
        stl.fit_catia_stl_placement(_LOCAL, np.concatenate([_PLACED, _PLACED[:1]]))
    with pytest.raises(ValueError, match="tolerance"):
        stl.fit_catia_stl_placement(_LOCAL, _PLACED, tolerance_mm=np.nan)
