import math

import pytest

from cad_skill_core.civil import run_full_bridge_calculation
from cad_skill_core.civil.bridge_calc_book import generate_bridge_calculation_book_markdown


@pytest.mark.parametrize("piles", [2, 3])
def test_model_pile_counts_drive_quantities_and_book(piles):
    report = run_full_bridge_calculation({
        "preset": "wenchang",
        "n_spans": 3,
        "cap_beam": {"n_columns": piles, "column_spacing_m": 3.0},
        "substructure": {"pile_diameter_m": 1.5},
        "abutment": {"n_piles": piles, "pile_diameter_m": 1.4},
    })
    quantities = report["bill_of_quantities"]["volume_breakdown"]
    for label, model in (
        ("pier", report["substructure_checks"]["bored_pile"]),
        ("abut", report["abutment_checks"]["bored_pile"]),
    ):
        assert quantities[f"{label}_pile_count"] == 2 * piles
        volume = 2 * piles * math.pi / 4 * model["diameter_m"] ** 2 * model["design_length_m"]
        assert quantities[f"{label}_pile_m3"] == round(volume, 2)
    book = generate_bridge_calculation_book_markdown(report)
    assert f"2座桥台×{piles}根桩共{2 * piles}根" in book
