"""Numerical regression tests for the continuous-beam moving-load solver."""

from __future__ import annotations

import numpy as np
import pytest

from cad_skill_core.civil import bridge_advanced as bridge


@pytest.mark.parametrize("size", [1, 2, 3, 4, 27])
def test_band_factorization_matches_dense_solution_for_multiple_loads(size: int) -> None:
    rng = np.random.default_rng(700 + size)
    lower = np.tril(np.triu(rng.normal(size=(size, size)), -3), -1) + 3.0 * np.eye(size)
    stiffness = lower @ lower.T
    rhs = rng.normal(size=(size, 13))
    result = bridge._solve_beam_load_cases(stiffness, rhs.copy())
    np.testing.assert_allclose(result, np.linalg.solve(stiffness, rhs), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(stiffness @ result, rhs, rtol=1e-12, atol=1e-12)


def test_nonpositive_pivot_retries_original_system_before_modifying_rhs() -> None:
    k = np.array([[2.0, 1.0], [1.0, 0.0]])
    rhs = np.array([[1.0, 3.0], [2.0, 4.0]])
    expected = np.linalg.solve(k, rhs)
    np.testing.assert_allclose(bridge._solve_beam_load_cases(k, rhs), expected)
    with pytest.raises(np.linalg.LinAlgError):
        bridge._solve_beam_load_cases(np.ones((2, 2)), rhs)


@pytest.mark.parametrize("method", ["full_continuous", "precast_then_continuous", "simply_supported_to_continuous"])
def test_unequal_spans_match_dense_moving_load_envelopes(method: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def solve():
        return bridge.solve_continuous_bridge_superstructure(
            spans_m=(19.5, 40.2, 27.0, 33.1), elements_per_span=9, construction_method=method, load_grade="highway-II"
        )

    actual = solve()
    banded = bridge._solve_beam_load_cases

    def dense(stiffness, loads):
        reference = np.linalg.solve(stiffness, loads)
        np.testing.assert_allclose(banded(stiffness, loads.copy()), reference, rtol=1e-10, atol=1e-13)
        return reference

    monkeypatch.setattr(bridge, "_solve_beam_load_cases", dense)
    reference = solve()
    assert actual.keys() == reference.keys()
    for key, expected in reference.items():
        if key in {"support_envelopes", "span_summaries"}:
            for got, item in zip(actual[key], expected, strict=True):
                assert got == pytest.approx(item, rel=1e-10, abs=1e-7)
        elif isinstance(expected, (str, bool)):
            assert actual[key] == expected
        elif isinstance(expected, list):
            # Rounding nodal forces to six decimals may straddle a half-unit.
            assert actual[key] == pytest.approx(expected, rel=1e-10, abs=1.00001e-6)
        else:
            assert actual[key] == pytest.approx(expected, rel=1e-10, abs=1e-7)


def test_single_span_odd_mesh_recovers_mid_element_peak() -> None:
    span = 19.0
    result = bridge.solve_continuous_bridge_superstructure(
        spans_m=(span,), elements_per_span=5, construction_method="full_continuous", m_cq=0.8, m_oq=0.0,
        safety_factor_gamma0=1.0,
    )
    dead = (result["g1_dead_kn_m"] + result["g2_dead_kn_m"]) * span**2 / 8
    pk = 270.0 + 2.0 * (span - 5.0)
    # Recover the live scale from the first interior station to avoid using
    # the rounded impact coefficient in the midspan analytical comparison.
    x = span / 5.0
    live_scale = result["m_live_max_kNm"][1] / (10.5 * x * (span - x) / 2 + pk * x * (span - x) / span)
    midspan = 1.2 * dead + 1.4 * live_scale * (10.5 * span**2 / 8 + pk * span / 4)
    assert result["span_summaries"][0]["max_sagging_dead_knm"] == pytest.approx(dead, abs=1e-6)
    assert result["max_sagging_uls_knm"] == pytest.approx(midspan, abs=1e-4)
