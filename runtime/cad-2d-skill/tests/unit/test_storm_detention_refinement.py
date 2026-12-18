"""Long storm results from the original full fine-grid integrations."""

import pytest

from cad_skill_core.environmental.wwtp_yard_and_storm import optimize_storm_detention_and_outfall


@pytest.mark.parametrize(
    "minutes, feasible, energy_kwh, peak_m",
    [
        (1440, 16, 329.0804, 4.6186),  # Same subdivisions throughout.
        (900, 16, 326.6483, 3.6755),  # Finer subdivisions throughout.
        (1443, 3, 276.0563, 4.3904),  # Only the final three minutes differ.
    ],
)
def test_refinement_preserves_water_balance_and_pump_energy(minutes, feasible, energy_kwh, peak_m):
    report = optimize_storm_detention_and_outfall(
        {
            "storm_duration_min": minutes,
            "dt_min": 5.0,
            "receiving_stage_m": [1.0, 6.0, 2.0],
            "top_wall_m": 5.0,
            "bottom_level_m": 0.0,
        }
    )
    assert report["feasible_count"] == feasible
    design = report["optimal_design"]
    assert design["mass_balance_error_m3"] < 1e-4
    assert design["backflow_volume_m3"] == 0.0
    assert report["baseline_without_flap_gate"]["backflow_volume_m3"] > 0.0
    assert design["pumping_energy_kwh"] == pytest.approx(energy_kwh, abs=1e-4)
    assert design["peak_water_level_m"] == pytest.approx(peak_m, abs=1e-4)
    if minutes == 1443:
        # The coarse pass alone overestimates this volume by about 1.5 m³.
        assert design["gravity_outfall_volume_m3"] == pytest.approx(4665.4467, abs=1e-4)
