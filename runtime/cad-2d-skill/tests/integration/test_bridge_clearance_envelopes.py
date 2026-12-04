"""Regression cases for project-specific flood clearance and seismic displacement envelopes."""

import pytest

from cad_skill_core.civil.bridge_calc import run_full_bridge_calculation
from cad_skill_core.civil.bridge_calc_book import generate_bridge_calculation_book_markdown


@pytest.mark.parametrize(
    "flood,required,status,available",
    [(81.20, 0.80, "passed", 3.37), (83.77, 0.80, "passed", 0.80),
     (84.00, 0.80, "failed", 0.57), (87.50, 0.80, "failed", -2.93)],
)
def test_calculated_soffit_controls_clearance_and_report(flood, required, status, available):
    calc = run_full_bridge_calculation({
        "preset": "wenchang",
        "survey_data": {
            "river_cross_section": {"flood_elevation_m": flood},
            "route_profile": {"deck_elevation_m": 86.5, "min_freeboard_m": required},
        },
    })
    check = calc["hydrology"]["vertical_clearance"]
    assert check["status"] == status
    assert check["available_m"] == pytest.approx(available)
    assert check["soffit_elevation_m"] == pytest.approx(84.57)
    assert calc["calculation_status"] == status
    assert any(c["check_key"] == "hydrology.vertical_clearance" for c in calc["failed_checks"]) == (status == "failed")
    text = generate_bridge_calculation_book_markdown(calc)
    assert f"{available:.3f} m" in text
    assert check["note"] in text


def test_freeboard_requirement_is_project_specific():
    alternate = run_full_bridge_calculation({
        "preset": "wenchang",
        "survey_data": {"route_profile": {"min_freeboard_m": 4}},
    })
    assert alternate["hydrology"]["vertical_clearance"]["status"] == "failed"
    generic = run_full_bridge_calculation({})
    assert generic["hydrology"]["vertical_clearance"]["status"] == "pending_confirmation"
    assert generic["graduation_readiness_status"] != "ready"


def test_signed_seismic_displacement_and_missing_review():
    seismic = {
        "status": "completed",
        "checked_by": "test reviewer",
        "e1": {"demand": 40, "capacity": 100, "unit": "mm"},
        "e2": {"demand": -200, "capacity": 100, "unit": "mm"},
    }
    cfg = {"preset": "wenchang", "seismic_checks": seismic}
    calc = run_full_bridge_calculation(cfg)
    assert calc["seismic_verification"]["failed_case"] == "E2"
    assert calc["seismic_verification"]["verified"] is False
    assert calc["calculation_status"] == "failed"

    seismic["e2"]["demand"] = -80
    del seismic["checked_by"]
    assert run_full_bridge_calculation(cfg)["seismic_verification"]["status"] == "pending"
