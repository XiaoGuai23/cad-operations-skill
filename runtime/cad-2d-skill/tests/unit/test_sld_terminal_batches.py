"""Exact terminal distances for the NumPy SLD fallback, including split groups."""

import numpy as np
import pytest

from cad_skill_core.electrical import sld


@pytest.mark.parametrize("batch", [1, 3, 17, 128, 4096])
def test_cluster_distance_preserves_degenerate_segments_and_empty_clusters(monkeypatch, batch):
    rng = np.random.default_rng(412)
    geom = rng.normal(size=(97, 4))
    geom[0] = 1, 2, 1, 2
    geom[1] = 3, 4, 0.75, 0
    geom[2] = 0, 0, 0.00000001, 0
    kinds = rng.integers(1, 3, size=len(geom), dtype=np.int8)
    kinds[:3] = 1, 2, 1
    geom[kinds == 2, 2] = np.abs(geom[kinds == 2, 2])
    counts = np.array([0, 1, 1, 1, 0, 75, 4, 0, 21, 0, 1, 5, 6, 0], dtype=np.int32)
    starts = np.array([0, 0, 1, 2, 5, 3, 0, 97, 5, 2, 3, 91, 91, 97], dtype=np.int32)
    px, py = rng.normal(size=(2, len(counts)))
    px[1], py[1] = 1.0, 4.15
    px[2], py[2] = 1.0, 4.0
    expected = []
    for x, y, start, count in zip(px, py, starts, counts):
        distances = []
        for k, (x0, y0, x1, y1) in zip(kinds[start:start + count], geom[start:start + count]):
            if k == 1:
                dx, dy = x1 - x0, y1 - y0
                sq = dx * dx + dy * dy
                dot = (x - x0) * dx + (y - y0) * dy
                t = min(1.0, max(0.0, dot / sq)) if sq > 1e-12 else 0.0
                a, b = x - (x0 + t * dx), y - (y0 + t * dy)
                distances.append(a * a + b * b)
            else:
                d = max(0.0, np.hypot(x - x0, y - y0) - x1)
                distances.append(d * d)
        expected.append(min(distances, default=np.inf))
    monkeypatch.setattr(sld, "_TERMINAL_BATCH", batch)
    actual = sld._cluster_distance2_np(px, py, starts, counts, kinds, geom)
    np.testing.assert_array_equal(actual, expected)


def test_empty_terminal_query_batch():
    empty = np.empty(0)
    indices = np.empty(0, dtype=np.int32)
    actual = sld._cluster_distance2_np(empty, empty, indices, indices, indices, np.empty((0, 4)))
    assert actual.shape == (0,)
