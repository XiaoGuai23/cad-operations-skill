"""Hydraulic parity at low storage, high tide and identical refinement grids."""

import sys

import pytest

from cad_skill_core.environmental.wwtp_yard_and_storm import optimize_storm_detention_and_outfall as optimize


def test_explicit_storm_boundary_aliases_are_applied_and_validated():
    spec = {
        "top_wall_m": 2.6, "bottom_level_m": 0.5, "initial_level_m": 2.2,
        "inflow_m3_s": [0.2, 5.0, 0.1, 0.2, 0.001, 3.0, 0.1], "dt_min": 12,
    }
    stages = [1.0, 2.4, 0.7, 1.1, 1.7, 2.8, 1.3]
    report = optimize(dict(spec, freeboard_min_m=0.25, tide_levels_m=stages))
    assert report == optimize(dict(spec, min_required_freeboard_m=0.25, receiving_stage_m=stages))
    # Explicit canonical fields take precedence over older alternative names.
    assert report == optimize(dict(
        spec, min_required_freeboard_m=0.25, receiving_stage_m=stages, freeboard_min_m=0.9, tide_levels_m=[0.0],
    ))
    assert report["tidal_boundary"] == {"high_tide_m": 2.8, "low_tide_m": 0.7}
    assert report["feasible_count"] == 314
    assert report["optimal_design"]["pumping_energy_kwh"] == pytest.approx(64.0595)
    assert report["optimal_design"]["gravity_outfall_volume_m3"] == pytest.approx(1654.4116)
    with pytest.raises(ValueError, match="finite"):
        optimize(dict(spec, tide_levels_m=[1.0, float("nan")]))
    with pytest.raises(ValueError, match="freeboard"):
        optimize(dict(spec, freeboard_min_m=-0.01))


def test_scalar_fallback_keeps_its_original_discharge_and_energy(monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy", None)
    report = optimize({
        "top_wall_m": 2.6, "bottom_level_m": 0.5, "initial_level_m": 2.2,
        "inflow_m3_s": [0.2, 5.0, 0.1, 0.2, 0.001, 3.0, 0.1], "dt_min": 12,
        "receiving_stage_m": [1.0, 2.4, 0.7, 1.1, 1.7, 2.8, 1.3],
        "min_required_freeboard_m": 0.25,
    })
    assert report["feasible_count"] == 314
    design = report["optimal_design"]
    assert design["pumping_energy_kwh"] == pytest.approx(64.0595)
    assert design["gravity_outfall_volume_m3"] == pytest.approx(1651.6036)
    assert design["mass_balance_error_m3"] < 1e-4


def test_outflow_cannot_drain_a_small_tank_below_the_bottom():
    report = optimize({
        "top_wall_m": 4.7, "bottom_level_m": 0.5, "initial_level_m": 2.6,
        "min_required_freeboard_m": 0.2, "inflow_m3_s": [0.0] * 18 + [0.1] + [0.0] * 3,
        "dt_min": 25, "receiving_stage_m": [-3.0, -3.0],
    })
    design = report["optimal_design"]
    assert design["basin_area_m2"] == 10.0
    assert design["gravity_outfall_volume_m3"] == pytest.approx(150.0 + 10.0 * 2.1)
    assert design["pumped_volume_m3"] == 0.0
    assert design["mass_balance_error_m3"] < 1e-4


def test_identical_time_grids_preserve_distinct_gate_diameters_and_costs():
    report = optimize({
        "top_wall_m": 4.5, "bottom_level_m": 0.5, "initial_level_m": 1.2,
        "inflow_m3_s": [0.08] * 290, "dt_min": 5.0, "receiving_stage_m": [8.0, 8.0],
    })
    assert report["evaluated_candidates"] == 480
    assert report["feasible_count"] == 19
    assert report["pareto_count"] == 8
    design = report["optimal_design"]
    assert design["flap_gate_dn_mm"] == 600
    assert design["capex_cny"] == pytest.approx(2161970.0)
    assert design["gravity_outfall_volume_m3"] == 0.0
    assert design["pumping_energy_kwh"] == pytest.approx(119.8491)
    assert design["mass_balance_error_m3"] < 1e-4
