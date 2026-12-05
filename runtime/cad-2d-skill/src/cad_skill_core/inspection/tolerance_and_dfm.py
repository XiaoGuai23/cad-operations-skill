"""GB/T 1800 / ISO 286 Limits & Fits Solver, GD&T / Fit DXF Auditor, 1D Stack-Up & Mechanical DFM Auditor.

Provides four deterministic mechanical design & review engines:
1. `solve_iso_fit` / `lookup_iso286_limit_deviations`: Exact ISO 286-1 & ISO 286-2 / GB/T 1800.1–1800.2 hole & shaft
   tolerance zone calculation (`0 < D <= 500 mm`, `IT01..IT18`, full zones `A..ZC` / `a..zc` including dedicated
   hole `J6..J8` tables), fit classification (`clearance` / `transition` / `interference`), and synchronized callouts;
2. `audit_fit_and_gdt_on_dxf`: Audits fit/tolerance callouts (including parenthesized deviations like `Φ40H7(+0.025/0)`,
   `%%c50H7/k6`, `INSERT` `ATTRIB`s, and nested block text) plus datum-box vs GD&T feature-control-frame consistency;
3. `analyze_tolerance_stackup_1d`: Worst-case (极值法) and RSS statistical (均方根法) 1D tolerance chain solver
   with contributor variance sensitivity ranking;
4. `audit_mechanical_dfm`: Shop-floor DFM manufacturability checks on `DrawingSpec`, `Model3DSpec`, or `.dxf` files
   (`$INSUNITS` scaling, OCS->WCS mirror handling, recursive `INSERT` block expansion, hole-to-edge margin ratio,
   hole-to-hole thin ligaments, blind-hole drill tip, deep-hole L/D ratio, and wrench clearance).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import math
from pathlib import Path
import re
from typing import Any

import ezdxf

# ISO 286-1 / GB/T 1800.1 main nominal diameter steps (mm): (lower_exclusive, upper_inclusive)
_DIAMETER_STEPS: tuple[tuple[float, float], ...] = (
    (0.0, 3.0),
    (3.0, 6.0),
    (6.0, 10.0),
    (10.0, 18.0),
    (18.0, 30.0),
    (30.0, 50.0),
    (50.0, 80.0),
    (80.0, 120.0),
    (120.0, 180.0),
    (180.0, 250.0),
    (250.0, 315.0),
    (315.0, 400.0),
    (400.0, 500.0),
)

# ISO 286-1 / ISO 286-2 fine nominal diameter sub-steps (25 steps in (0, 500] mm for a, b and r..zc)
_FINE_DIAMETER_STEPS: tuple[tuple[float, float], ...] = (
    (0.0, 3.0),
    (3.0, 6.0),
    (6.0, 10.0),
    (10.0, 14.0),
    (14.0, 18.0),
    (18.0, 24.0),
    (24.0, 30.0),
    (30.0, 40.0),
    (40.0, 50.0),
    (50.0, 65.0),
    (65.0, 80.0),
    (80.0, 100.0),
    (100.0, 120.0),
    (120.0, 140.0),
    (140.0, 160.0),
    (160.0, 180.0),
    (180.0, 200.0),
    (200.0, 225.0),
    (225.0, 250.0),
    (250.0, 280.0),
    (280.0, 315.0),
    (315.0, 355.0),
    (355.0, 400.0),
    (400.0, 450.0),
    (450.0, 500.0),
)

# Exact ISO 286-1 Table 1 standard tolerance grades (um, 13 main diameter steps, IT01..IT18)
# Keys: -1 represents IT01, 0 represents IT0, 1..18 represent IT1..IT18.
_IT_TABLE_UM: dict[int, tuple[float, ...]] = {
    -1: (0.3, 0.4, 0.4, 0.5, 0.6, 0.6, 0.8, 1.0, 1.2, 2.0, 2.5, 3.0, 4.0),
    0: (0.5, 0.6, 0.6, 0.8, 1.0, 1.0, 1.2, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0),
    1: (0.8, 1.0, 1.0, 1.2, 1.5, 1.5, 2.0, 2.5, 3.5, 4.5, 6.0, 7.0, 8.0),
    2: (1.2, 1.5, 1.5, 2.0, 2.5, 2.5, 3.0, 4.0, 5.0, 7.0, 8.0, 9.0, 10.0),
    3: (2.0, 2.5, 2.5, 3.0, 4.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 13.0, 15.0),
    4: (3.0, 4.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0),
    5: (4, 5, 6, 8, 9, 11, 13, 15, 18, 20, 23, 25, 27),
    6: (6, 8, 9, 11, 13, 16, 19, 22, 25, 29, 32, 36, 40),
    7: (10, 12, 15, 18, 21, 25, 30, 35, 40, 46, 52, 57, 63),
    8: (14, 18, 22, 27, 33, 39, 46, 54, 63, 72, 81, 89, 97),
    9: (25, 30, 36, 43, 52, 62, 74, 87, 100, 115, 130, 140, 155),
    10: (40, 48, 58, 70, 84, 100, 120, 140, 160, 185, 210, 230, 250),
    11: (60, 75, 90, 110, 130, 160, 190, 220, 250, 290, 320, 360, 400),
    12: (100, 120, 150, 180, 210, 250, 300, 350, 400, 460, 520, 570, 630),
    13: (140, 180, 220, 270, 330, 390, 460, 540, 630, 720, 810, 890, 970),
    14: (250, 300, 360, 430, 520, 620, 740, 870, 1000, 1150, 1300, 1400, 1550),
    15: (400, 480, 580, 700, 840, 1000, 1200, 1400, 1600, 1850, 2100, 2300, 2500),
    16: (600, 750, 900, 1100, 1300, 1600, 1900, 2200, 2500, 2900, 3200, 3600, 4000),
    17: (1000, 1200, 1500, 1800, 2100, 2500, 3000, 3500, 4000, 4600, 5200, 5700, 6300),
    18: (1400, 1800, 2200, 2700, 3300, 3900, 4600, 5400, 6300, 7200, 8100, 8900, 9700),
}

# Exact ISO 286-1 / ISO 286-2 large-clearance shaft upper deviations `es` (um, 25 fine steps)
_SHAFT_ES_AB_FINE_UM: dict[str, tuple[float, ...]] = {
    "a": (
        -270, -270, -280, -290, -290, -300, -300, -310, -320,
        -340, -360, -380, -410, -460, -520, -580, -660, -740,
        -820, -920, -1050, -1200, -1350, -1500, -1650,
    ),
    "b": (
        -140, -140, -150, -150, -150, -160, -160, -170, -180,
        -190, -200, -220, -240, -260, -280, -310, -340, -380,
        -420, -480, -540, -600, -680, -760, -840,
    ),
}

# Exact ISO 286-2 shaft upper deviations `es` for c..h (um, 13 main steps; cd/ef/fg defined for <= 10 mm)
_SHAFT_ES_C_TO_H_UM: dict[str, tuple[float, ...]] = {
    "c": (-60, -70, -80, -95, -110, -125, -145, -170, -190, -210, -230, -250, -270),
    "d": (-20, -30, -40, -50, -65, -80, -100, -120, -145, -170, -190, -210, -230),
    "e": (-14, -20, -25, -32, -40, -50, -60, -72, -85, -100, -110, -125, -135),
    "f": (-6, -10, -13, -16, -20, -25, -30, -36, -43, -50, -56, -62, -68),
    "g": (-2, -4, -5, -6, -7, -9, -10, -12, -14, -15, -17, -18, -20),
    "h": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
}

_SHAFT_ES_SMALL_INTERMEDIATE_UM: dict[str, tuple[float, float, float]] = {
    "cd": (-34, -46, -56),
    "ef": (-10, -14, -18),
    "fg": (-4, -6, -8),
}

# Exact ISO 286-2 shaft lower deviations `ei` for k, m, n, p (um, 13 main steps)
_SHAFT_EI_K_TO_P_UM: dict[str, tuple[float, ...]] = {
    "k_4_7": (0, 1, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4, 5),
    "k_other": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    "m": (2, 4, 6, 7, 8, 9, 11, 13, 15, 17, 20, 21, 23),
    "n": (4, 8, 10, 12, 15, 17, 20, 23, 27, 31, 34, 37, 40),
    "p": (6, 12, 15, 18, 22, 26, 32, 37, 43, 50, 56, 62, 68),
}

# Exact ISO 286-1 / ISO 286-2 shaft lower deviations `ei` for r..zc (um, 25 fine steps)
_SHAFT_EI_R_TO_ZC_FINE_UM: dict[str, tuple[float, ...]] = {
    "r": (
        10, 15, 19, 23, 23, 28, 28, 34, 34,
        41, 43, 51, 54, 63, 65, 68, 77, 80,
        84, 94, 98, 108, 114, 126, 132,
    ),
    "s": (
        14, 19, 23, 28, 28, 35, 35, 43, 43,
        53, 59, 71, 79, 92, 100, 108, 122, 130,
        140, 158, 170, 190, 208, 232, 252,
    ),
    "t": (
        16, 21, 26, 31, 31, 38, 41, 48, 54,
        66, 75, 91, 104, 122, 134, 146, 166, 180,
        196, 218, 240, 268, 294, 330, 360,
    ),
    "u": (
        18, 23, 28, 33, 33, 41, 48, 60, 70,
        87, 102, 124, 144, 170, 190, 210, 236, 258,
        284, 315, 350, 390, 435, 490, 540,
    ),
    "v": (
        19, 25, 32, 36, 39, 47, 55, 68, 81,
        102, 120, 146, 172, 202, 228, 252, 284, 310,
        340, 385, 425, 475, 530, 595, 660,
    ),
    "x": (
        20, 28, 34, 40, 45, 54, 64, 80, 97,
        122, 146, 178, 210, 248, 280, 310, 350, 385,
        425, 475, 525, 590, 660, 740, 820,
    ),
    "y": (
        23, 31, 38, 45, 52, 63, 75, 94, 114,
        144, 174, 214, 254, 300, 340, 380, 425, 470,
        520, 580, 650, 730, 810, 910, 1000,
    ),
    "z": (
        26, 35, 42, 50, 60, 73, 88, 112, 136,
        172, 210, 258, 310, 365, 415, 465, 520, 580,
        640, 710, 790, 890, 1000, 1100, 1250,
    ),
    "za": (
        32, 42, 52, 64, 77, 98, 118, 148, 180,
        226, 274, 335, 400, 470, 535, 600, 670, 740,
        820, 920, 1000, 1150, 1300, 1450, 1600,
    ),
    "zb": (
        40, 50, 67, 90, 108, 136, 160, 200, 242,
        300, 360, 445, 525, 620, 700, 780, 880, 960,
        1050, 1200, 1300, 1500, 1650, 1850, 2100,
    ),
    "zc": (
        60, 80, 97, 130, 150, 188, 218, 274, 330,
        405, 480, 585, 690, 800, 900, 1000, 1150, 1250,
        1350, 1550, 1700, 1900, 2100, 2400, 2600,
    ),
}

# Exact ISO 286-2 shaft `j` lower deviations `ei` (um, 13 main steps, grades j5..j8)
_SHAFT_J_EI_UM: dict[int, tuple[float, ...]] = {
    5: (-2, -2, -2, -3, -4, -5, -7, -9, -11, -13, -16, -18, -20),
    6: (-2, -2, -2, -3, -4, -5, -7, -9, -11, -13, -16, -18, -20),
    7: (-4, -4, -5, -6, -8, -10, -12, -15, -18, -21, -26, -28, -32),
    8: (-6, -8, -10, -12, -15, -18, -20, -22, -26, -29, -32, -36, -39),
}

# Dedicated ISO 286-2 / GB/T 1800.2 Table 1 hole `J` upper deviations `ES` (um, 13 main steps, grades J6..J8)
# Example: D = 40 mm in (30, 50] (index 5) -> J7 has ES = +14 um, IT7 = 25 um -> EI = -11 um (+0.014 / -0.011 mm).
_HOLE_J_ES_UM: dict[int, tuple[float, ...]] = {
    6: (2, 5, 5, 6, 8, 10, 13, 16, 18, 22, 25, 29, 33),
    7: (4, 6, 8, 10, 12, 14, 18, 22, 26, 30, 36, 39, 43),
    8: (6, 10, 12, 15, 20, 24, 28, 34, 41, 47, 55, 60, 66),
}

# AutoCAD DXF `$INSUNITS` code -> scale factor to millimetres (mm)
_INSUNITS_TO_MM: dict[int, float] = {
    0: 1.0,          # Unitless (default GB/T mm)
    1: 25.4,         # Inches
    2: 304.8,        # Feet
    3: 1_609_344.0,  # Miles
    4: 1.0,          # Millimetres
    5: 10.0,         # Centimetres
    6: 1000.0,       # Metres
    7: 1_000_000.0,  # Kilometres
    8: 0.0000254,    # Microinches
    9: 0.0254,       # Mils
    10: 914.4,       # Yards
    13: 0.001,       # Microns
    14: 100.0,       # Decimetres
}

_VALID_ZONE_LETTERS: frozenset[str] = frozenset(
    {
        "a", "b", "c", "cd", "d", "e", "ef", "f", "fg", "g", "h",
        "js", "j", "k", "m", "n", "p", "r", "s", "t", "u", "v", "x", "y", "z",
        "za", "zb", "zc",
    }
)


def _step_index_and_dmean(nominal_mm: float) -> tuple[int, float]:
    if not math.isfinite(nominal_mm) or not (0.0 < nominal_mm <= 500.0):
        raise ValueError(f"nominal_mm must be in (0, 500] mm for GB/T 1800 / ISO 286, got {nominal_mm}")
    for idx, (lo, hi) in enumerate(_DIAMETER_STEPS):
        if lo < nominal_mm <= hi:
            d_low = 1.0 if lo == 0.0 else lo
            return idx, math.sqrt(d_low * hi)
    raise ValueError(f"nominal_mm out of range: {nominal_mm}")


def _fine_step_index(nominal_mm: float) -> int:
    if not math.isfinite(nominal_mm) or not (0.0 < nominal_mm <= 500.0):
        raise ValueError(f"nominal_mm must be in (0, 500] mm for GB/T 1800 / ISO 286, got {nominal_mm}")
    for idx, (lo, hi) in enumerate(_FINE_DIAMETER_STEPS):
        if lo < nominal_mm <= hi:
            return idx
    raise ValueError(f"nominal_mm out of range: {nominal_mm}")


def _it_tolerance_um(nominal_mm: float, grade_key: int) -> float:
    idx, _ = _step_index_and_dmean(nominal_mm)
    if grade_key in _IT_TABLE_UM:
        return float(_IT_TABLE_UM[grade_key][idx])
    label = "IT01" if grade_key == -1 else f"IT{grade_key}"
    raise ValueError(f"unsupported IT grade: {label}")


def _parse_zone_token(zone_str: str) -> tuple[str, int, str, bool]:
    m = re.fullmatch(r"\s*([A-Za-z]{1,2})(01|\d{1,2})\s*", zone_str)
    if not m:
        raise ValueError(f"invalid ISO/GB tolerance zone token: {zone_str!r} (expected e.g. 'H7', 'g6', 'js6')")
    letters = m.group(1)
    grade_raw = m.group(2)
    if len(letters) == 2 and letters[0].isupper() != letters[1].isupper():
        raise ValueError(f"mixed-case ISO/GB tolerance zone token: {zone_str!r} (use e.g. 'JS7' or 'js7')")
    is_hole = letters[0].isupper()
    grade_key = -1 if grade_raw == "01" else int(grade_raw)
    if grade_key not in _IT_TABLE_UM:
        raise ValueError(f"unsupported IT grade in zone {zone_str!r}: IT{grade_raw}")
    return letters, grade_key, grade_raw, is_hole


def solve_single_zone_um(nominal_mm: float, zone_str: str) -> dict[str, Any]:
    """Return exact `(upper_um, lower_um)` for a single hole (`H7`, `J7`, `T7`) or shaft (`g6`, `a11`, `u6`) zone."""
    letters, grade_key, grade_label, is_hole = _parse_zone_token(zone_str)
    idx, _ = _step_index_and_dmean(nominal_mm)
    fine_idx = _fine_step_index(nominal_mm)
    it_um = _it_tolerance_um(nominal_mm, grade_key)
    low_let = letters.lower()

    if low_let == "js":
        half = 0.5 * it_um
        upper_um, lower_um = +half, -half
    elif not is_hole:
        # Shaft zone (lowercase)
        if low_let in _SHAFT_ES_AB_FINE_UM:
            es = float(_SHAFT_ES_AB_FINE_UM[low_let][fine_idx])
            upper_um, lower_um = es, es - it_um
        elif low_let in _SHAFT_ES_C_TO_H_UM:
            es = float(_SHAFT_ES_C_TO_H_UM[low_let][idx])
            upper_um, lower_um = es, es - it_um
        elif low_let in _SHAFT_ES_SMALL_INTERMEDIATE_UM:
            if idx > 2:
                raise ValueError(f"ISO 286-2 defines shaft zone {letters!r} only for nominal_mm <= 10 mm")
            es = float(_SHAFT_ES_SMALL_INTERMEDIATE_UM[low_let][idx])
            upper_um, lower_um = es, es - it_um
        elif low_let == "j":
            if grade_key not in _SHAFT_J_EI_UM:
                raise ValueError(f"ISO 286-2 defines shaft zone 'j' only for j5..j8 (got {zone_str!r}); use 'js' instead")
            ei = float(_SHAFT_J_EI_UM[grade_key][idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let == "k":
            tbl = _SHAFT_EI_K_TO_P_UM["k_4_7"] if 4 <= grade_key <= 7 else _SHAFT_EI_K_TO_P_UM["k_other"]
            ei = float(tbl[idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_EI_K_TO_P_UM:
            ei = float(_SHAFT_EI_K_TO_P_UM[low_let][idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_EI_R_TO_ZC_FINE_UM:
            ei = float(_SHAFT_EI_R_TO_ZC_FINE_UM[low_let][fine_idx])
            upper_um, lower_um = ei + it_um, ei
        else:
            raise ValueError(f"unsupported shaft fundamental deviation letter: {letters!r}")
    else:
        # Hole zone (uppercase) via ISO 286-1 / ISO 286-2 dedicated J table & Delta rules (Delta = 0 for D <= 3 mm)
        delta = (
            (_it_tolerance_um(nominal_mm, grade_key) - _it_tolerance_um(nominal_mm, grade_key - 1))
            if (nominal_mm > 3.0 and 3 <= grade_key <= 8)
            else 0.0
        )
        if low_let in _SHAFT_ES_AB_FINE_UM:
            ei = -float(_SHAFT_ES_AB_FINE_UM[low_let][fine_idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_ES_C_TO_H_UM:
            ei = -float(_SHAFT_ES_C_TO_H_UM[low_let][idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_ES_SMALL_INTERMEDIATE_UM:
            if idx > 2:
                raise ValueError(f"ISO 286-2 defines hole zone {letters!r} only for nominal_mm <= 10 mm")
            ei = -float(_SHAFT_ES_SMALL_INTERMEDIATE_UM[low_let][idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let == "j":
            if grade_key not in _HOLE_J_ES_UM:
                raise ValueError(f"ISO 286-2 defines hole zone 'J' only for J6, J7, J8 (got {zone_str!r}); use 'JS' instead")
            es = float(_HOLE_J_ES_UM[grade_key][idx])
            upper_um, lower_um = es, es - it_um
        elif low_let == "k":
            if grade_key <= 8:
                es = -float(_SHAFT_EI_K_TO_P_UM["k_4_7"][idx]) + (delta if grade_key >= 3 else 0.0)
            else:
                es = 0.0
            upper_um, lower_um = es, es - it_um
        elif low_let in {"m", "n"}:
            if low_let == "n" and nominal_mm <= 3.0 and grade_key >= 9:
                es = 0.0
            else:
                es = -float(_SHAFT_EI_K_TO_P_UM[low_let][idx]) + (delta if grade_key <= 8 else 0.0)
            upper_um, lower_um = es, es - it_um
        elif low_let in _SHAFT_EI_K_TO_P_UM:
            es = -float(_SHAFT_EI_K_TO_P_UM[low_let][idx]) + (delta if grade_key <= 7 else 0.0)
            upper_um, lower_um = es, es - it_um
        elif low_let in _SHAFT_EI_R_TO_ZC_FINE_UM:
            es = -float(_SHAFT_EI_R_TO_ZC_FINE_UM[low_let][fine_idx]) + (delta if grade_key <= 7 else 0.0)
            upper_um, lower_um = es, es - it_um
        else:
            raise ValueError(f"unsupported hole fundamental deviation letter: {letters!r}")

    zone_canon = f"{letters.upper() if is_hole else letters.lower()}{grade_label}"
    return {
        "zone": zone_canon,
        "kind": "hole" if is_hole else "shaft",
        "it_grade": grade_label if grade_key == -1 else grade_key,
        "it_um": round(it_um, 2) + 0.0,
        "upper_um": round(upper_um, 2) + 0.0,
        "lower_um": round(lower_um, 2) + 0.0,
        "upper_mm": round(upper_um / 1000.0, 4) + 0.0,
        "lower_mm": round(lower_um / 1000.0, 4) + 0.0,
    }


def lookup_iso286_limit_deviations(nominal_mm: float, zone_str: str) -> dict[str, Any]:
    """Alias for `solve_single_zone_um`: look up exact GB/T 1800.2 / ISO 286-2 limit deviations."""
    return solve_single_zone_um(nominal_mm, zone_str)


def _fmt_dev_mm(val_mm: float) -> str:
    if abs(val_mm) < 1e-7:
        return "0"
    s = f"{val_mm:+.4f}".rstrip("0").rstrip(".")
    return s


def parse_fit_callout(callout: str) -> tuple[float, str, str]:
    """Parse `'Ø40 H7/g6'`, `'%%c50H7/k6'`, `'⌀50H7/p6'`, or `'25 H8/f7'` into `(nominal_mm, hole_zone, shaft_zone)`."""
    cleaned = callout.strip()
    m = re.search(
        r"(?:%%[cC]|[⌀∅ΦφØø])?\s*(\d+(?:\.\d+)?)\s*([A-Z]{1,2}(?:01|\d{1,2}))\s*/\s*([a-z]{1,2}(?:01|\d{1,2}))",
        cleaned,
    )
    if not m:
        raise ValueError(f"cannot parse fit callout {callout!r}; expected e.g. 'Ø40 H7/g6'")
    return float(m.group(1)), m.group(2), m.group(3)


def solve_iso_fit(
    *,
    callout: str | None = None,
    nominal_mm: float | None = None,
    hole_zone: str = "H7",
    shaft_zone: str = "g6",
) -> dict[str, Any]:
    """Compute exact GB/T 1800 / ISO 286 hole-shaft fit deviations, clearance/interference & CAD dimension callouts."""
    if callout:
        nom, h_zone, s_zone = parse_fit_callout(callout)
    else:
        if nominal_mm is None:
            raise ValueError("provide either `callout` (e.g. 'Ø40 H7/g6') or `nominal_mm`")
        nom, h_zone, s_zone = float(nominal_mm), hole_zone, shaft_zone

    hole = solve_single_zone_um(nom, h_zone)
    shaft = solve_single_zone_um(nom, s_zone)
    if hole["kind"] != "hole" or shaft["kind"] != "shaft":
        raise ValueError(f"expected uppercase hole zone and lowercase shaft zone, got {h_zone}/{s_zone}")

    max_clear_um = hole["upper_um"] - shaft["lower_um"]
    min_clear_um = hole["lower_um"] - shaft["upper_um"]

    if min_clear_um >= 0.0:
        fit_type = "clearance"
        fit_type_zh = "间隙配合"
    elif max_clear_um <= 0.0:
        fit_type = "interference"
        fit_type_zh = "过盈配合"
    else:
        fit_type = "transition"
        fit_type_zh = "过渡配合"

    nom_s = f"{nom:g}"
    hole_call = f"⌀{nom_s} {hole['zone']}({_fmt_dev_mm(hole['upper_mm'])}/{_fmt_dev_mm(hole['lower_mm'])})"
    shaft_call = f"⌀{nom_s} {shaft['zone']}({_fmt_dev_mm(shaft['upper_mm'])}/{_fmt_dev_mm(shaft['lower_mm'])})"
    asm_call = f"⌀{nom_s} {hole['zone']}/{shaft['zone']}"

    return {
        "standard": "GB/T 1800.2 / ISO 286-2",
        "nominal_mm": nom,
        "fit_designation": f"{hole['zone']}/{shaft['zone']}",
        "fit_type": fit_type,
        "fit_type_zh": fit_type_zh,
        "hole": hole,
        "shaft": shaft,
        "max_clearance_mm": round(max_clear_um / 1000.0, 4),
        "min_clearance_mm": round(min_clear_um / 1000.0, 4),
        "synchronized_callouts": {
            "assembly_drawing": asm_call,
            "hole_part_drawing": hole_call,
            "shaft_part_drawing": shaft_call,
        },
    }


# ---------------------------------------------------------------------------
# Fit Callout & GD&T / Datum Consistency Auditor on DXF
# ---------------------------------------------------------------------------

_FGDT_MAP: dict[str, str] = {
    "a": "angularity",
    "b": "perpendicularity",
    "c": "flatness",
    "e": "roundness",
    "f": "parallelism",
    "g": "cylindricity",
    "h": "runout",
    "i": "symmetry",
    "j": "position",
    "r": "coaxiality",
    "t": "total_runout",
    "u": "straightness",
}

_GDT_UNICODE_MAP: dict[str, str] = {
    "⊥": "perpendicularity",
    "∥": "parallelism",
    "//": "parallelism",
    "∠": "angularity",
    "◎": "coaxiality",
    "⌖": "position",
    "⊕": "position",
    "↗": "runout",
    "⌰": "total_runout",
    "▱": "flatness",
    "□": "flatness",
    "—": "straightness",
    "―": "straightness",
    "○": "roundness",
    "⌭": "cylindricity",
    "⌯": "symmetry",
    "≡": "symmetry",
}

_GDT_FORM_KINDS: frozenset[str] = frozenset({"flatness", "straightness", "roundness", "cylindricity", "profile_line", "profile_surface"})
_GDT_DATUM_REQUIRED_KINDS: frozenset[str] = frozenset(
    {"perpendicularity", "parallelism", "angularity", "coaxiality", "concentricity", "symmetry", "runout", "total_runout"}
)

_MTEXT_STACK_RE = re.compile(r"\\S([^;^/#]+)[\^/#]([^;]+);")
_MTEXT_FGDT_RE = re.compile(r"\{\\Fgdt[^;]*;([A-Za-z])\}")
_MTEXT_STRIP_RE = re.compile(r"\\[A-Za-z][^;]*;|[{}]|\\P")

_ASM_FIT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:%%[cC]|[⌀∅ΦφØø])?\s*(\d+(?:\.\d+)?)\s*"
    r"([A-Za-z]{1,2}(?:01|\d{1,2}))\s*/\s*([A-Za-z]{1,2}(?:01|\d{1,2}))(?![A-Za-z0-9])"
)

_PART_ZONE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-])(?:(?:\d+\s*[xX×\-]\s*)?(?:%%[cC]|[⌀∅ΦφØø])\s*(\d+(?:\.\d+)?)|(?<![MmRr])(\d+(?:\.\d+)?))\s*"
    r"([A-Za-z]{1,2}(?:01|\d{1,2}))(?![A-Za-z0-9/])"
    r"(?:\s*\(\s*([^)]+?)\s*\))?"
)

_TITLEBLOCK_SKIP_TAGS: frozenset[str] = frozenset(
    {"ORG_NAME", "PROJECT_NAME", "DRAWING_TITLE", "DRAWING_NO", "SCALE", "MATERIAL", "DESIGNER", "CHECKER", "APPROVER", "DATE"}
)


def _normalize_cad_text(raw: str) -> str:
    if not raw:
        return ""
    s = _MTEXT_FGDT_RE.sub(lambda m: f"[{_FGDT_MAP.get(m.group(1).lower(), 'position')}|", raw)
    s = _MTEXT_STACK_RE.sub(lambda m: f"({m.group(1).strip()}/{m.group(2).strip()})", s)
    s = (
        s.replace("%%c", "⌀")
        .replace("%%C", "⌀")
        .replace("%%p", "±")
        .replace("%%P", "±")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("\\P", " ")
    )
    s = _MTEXT_STRIP_RE.sub("", s)
    s = re.sub(r"\(\s*\(([^()]+)\)\s*\)", r"(\1)", s)
    return s.strip()


def _extract_datum_letters_from_cell(cell: str) -> list[str]:
    c = re.sub(r"\([MLPSF]\)|\[[MLPSF]\]|[ⓂⓁⓅ]", "", cell.strip().upper())
    c = c.strip("-[] ")
    if not c:
        return []
    parts = [p.strip() for p in c.split("-") if p.strip()]
    if parts and all(re.fullmatch(r"[A-Z]{1,2}", p) for p in parts):
        return parts
    return []


def _classify_gdt_symbol(sym_raw: str) -> str | None:
    s = sym_raw.strip()
    if not s:
        return None
    if s in _GDT_UNICODE_MAP:
        return _GDT_UNICODE_MAP[s]
    low = s.lower()
    known = {
        "perpendicularity", "parallelism", "angularity", "coaxiality", "concentricity",
        "position", "symmetry", "runout", "total_runout", "flatness", "straightness",
        "roundness", "circularity", "cylindricity",
    }
    if low in known:
        return "roundness" if low == "circularity" else ("coaxiality" if low == "concentricity" else low)
    zh_map = {
        "垂直度": "perpendicularity",
        "平行度": "parallelism",
        "倾斜度": "angularity",
        "同轴度": "coaxiality",
        "同心度": "coaxiality",
        "位置度": "position",
        "对称度": "symmetry",
        "圆跳动": "runout",
        "全跳动": "total_runout",
        "平面度": "flatness",
        "直线度": "straightness",
        "圆度": "roundness",
        "圆柱度": "cylindricity",
    }
    return zh_map.get(s)


def _parse_bracket_deviations_mm(bracket_str: str) -> tuple[float, float] | None:
    b = bracket_str.strip().replace(" ", "")
    m_sym = re.fullmatch(r"(?:±|\+/-)([0-9]*\.?[0-9]+)", b)
    if m_sym:
        v = abs(float(m_sym.group(1)))
        return (+v, -v)
    if "/" in b:
        parts = b.split("/", 1)
        try:
            return (float(parts[0]), float(parts[1]))
        except ValueError:
            return None
    return None


def _dxf_unit_scale_mm(doc: ezdxf.document.Drawing) -> tuple[int, float]:
    try:
        insunits = int(doc.header.get("$INSUNITS", 0) or 0)
    except Exception:
        insunits = 0
    return insunits, _INSUNITS_TO_MM.get(insunits, 1.0)


def _wcs_lwpolyline_points(ent: Any) -> list[tuple[float, float]]:
    try:
        return [(float(v.x), float(v.y)) for v in ent.vertices_in_wcs()]
    except Exception:
        ocs = ent.ocs()
        elev = float(ent.dxf.get("elevation", 0.0) or 0.0)
        out: list[tuple[float, float]] = []
        for pt in ent.get_points("xy"):
            w = ocs.to_wcs((float(pt[0]), float(pt[1]), elev))
            out.append((float(w.x), float(w.y)))
        return out


def audit_fit_and_gdt_on_dxf(
    dxf_path: Path | str | ezdxf.document.Drawing,
    *,
    max_block_depth: int = 4,
    deviation_tol_mm: float = 5e-4,
) -> dict[str, Any]:
    """Audit ISO 286 / GB/T 1800 fit & limit-deviation callouts and datum-to-GD&T frame consistency on a DXF.

    Scans modelspace entities, `INSERT` `ATTRIB`s, and nested block entities up to `max_block_depth`.
    """
    if isinstance(dxf_path, ezdxf.document.Drawing):
        doc = dxf_path
    else:
        p = Path(dxf_path).expanduser().resolve(strict=True)
        doc = ezdxf.readfile(p)

    _, unit_scale_mm = _dxf_unit_scale_mm(doc)
    msp = doc.modelspace()

    text_records: list[dict[str, Any]] = []
    tolerance_entities: list[tuple[str, str, bool]] = []
    closed_boxes: list[tuple[str, float, float, float, float, bool]] = []
    vert_lines: list[tuple[float, float, float]] = []
    positioned_texts: list[tuple[str, str, float, float, bool]] = []
    defined_datums: dict[str, list[str]] = {}
    gdt_frames: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    def _record_datum(letter: str, handle: str) -> None:
        let = letter.strip().upper()
        if re.fullmatch(r"[A-Z]{1,2}", let):
            defined_datums.setdefault(let, []).append(handle)

    def _parse_gdt_compartments(cells: Sequence[str], handle: str, *, in_block: bool) -> bool:
        cleaned_cells = [c.strip() for c in cells if c.strip() != ""]
        if not cleaned_cells:
            return False
        if len(cleaned_cells) == 1:
            d_lets = _extract_datum_letters_from_cell(cleaned_cells[0])
            if len(d_lets) == 1:
                _record_datum(d_lets[0], handle)
                return True
            return False
        sym_kind = _classify_gdt_symbol(cleaned_cells[0])
        if sym_kind is None:
            return False
        tol_cell = cleaned_cells[1]
        m_num = re.search(r"([+-]?\d+(?:\.\d+)?)", tol_cell)
        tol_val = float(m_num.group(1)) if m_num else None
        ref_letters: list[str] = []
        raw_ref_cells = list(cleaned_cells[2:])
        for rc in raw_ref_cells:
            ref_letters.extend(_extract_datum_letters_from_cell(rc))
        gdt_frames.append(
            {
                "handle": handle,
                "characteristic": sym_kind,
                "tolerance_text": tol_cell,
                "tolerance_mm": tol_val,
                "datum_refs": ref_letters,
                "in_block": in_block,
            }
        )
        return True

    def _collect_entity(ent: Any, owner_handle: str, *, in_block: bool, depth: int, ancestors: frozenset[str]) -> None:
        dt = ent.dxftype()
        if dt == "TEXT":
            raw = str(ent.dxf.get("text", "") or "")
            norm = _normalize_cad_text(raw)
            if norm:
                text_records.append({"handle": owner_handle, "raw": raw, "text": norm, "in_block": in_block, "kind": "TEXT"})
                try:
                    ins_pt = ent.dxf.get("align_point") if ent.dxf.hasattr("align_point") and (ent.dxf.get("halign", 0) or ent.dxf.get("valign", 0)) else ent.dxf.insert
                    wpt = ent.ocs().to_wcs(ins_pt)
                    positioned_texts.append((owner_handle, norm, float(wpt.x) * unit_scale_mm, float(wpt.y) * unit_scale_mm, in_block))
                except Exception:
                    pass
        elif dt == "MTEXT":
            raw = str(getattr(ent, "text", "") or ent.dxf.get("text", "") or "")
            norm = _normalize_cad_text(raw)
            if norm:
                text_records.append({"handle": owner_handle, "raw": raw, "text": norm, "in_block": in_block, "kind": "MTEXT"})
                try:
                    wpt = ent.dxf.insert
                    positioned_texts.append((owner_handle, norm, float(wpt.x) * unit_scale_mm, float(wpt.y) * unit_scale_mm, in_block))
                except Exception:
                    pass
        elif dt == "DIMENSION":
            raw = str(ent.dxf.get("text", "") or "")
            meas_str = ""
            try:
                meas = ent.get_measurement()
                val_num = float(meas.magnitude if hasattr(meas, "magnitude") else meas)
                dimlfac = 1.0
                if hasattr(ent, "get_dim_style"):
                    ds = ent.get_dim_style()
                    if ds is not None and ds.dxf.hasattr("dimlfac"):
                        lf = float(ds.dxf.dimlfac)
                        if math.isfinite(lf) and abs(lf) > 1e-6:
                            dimlfac = abs(lf)
                meas_str = f"{val_num * dimlfac * unit_scale_mm:g}"
            except Exception:
                pass
            expanded = raw.replace("<>", meas_str) if "<>" in raw and meas_str else raw
            norm = _normalize_cad_text(expanded)
            if norm:
                text_records.append({"handle": owner_handle, "raw": raw, "text": norm, "in_block": in_block, "kind": "DIMENSION"})
        elif dt in {"MULTILEADER", "MLEADER"}:
            try:
                ctx = ent.context
                raw = str(ctx.mtext.default_content or "") if ctx.mtext is not None else ""
            except Exception:
                raw = ""
            norm = _normalize_cad_text(raw)
            if norm:
                text_records.append({"handle": owner_handle, "raw": raw, "text": norm, "in_block": in_block, "kind": "MULTILEADER"})
        elif dt == "TOLERANCE":
            raw = str(ent.dxf.get("content", "") or "")
            tolerance_entities.append((owner_handle, raw, in_block))
        elif dt == "LWPOLYLINE":
            pts = _wcs_lwpolyline_points(ent)
            is_closed = bool(ent.closed) or (len(pts) >= 4 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-3)
            if is_closed and len(pts) >= 4:
                xs = [p[0] * unit_scale_mm for p in pts]
                ys = [p[1] * unit_scale_mm for p in pts]
                bw, bh = max(xs) - min(xs), max(ys) - min(ys)
                if 2.5 <= bh <= 20.0 and 2.5 <= bw <= 160.0:
                    closed_boxes.append((owner_handle, min(xs), min(ys), max(xs), max(ys), in_block))
        elif dt == "LINE":
            sx, sy = float(ent.dxf.start.x) * unit_scale_mm, float(ent.dxf.start.y) * unit_scale_mm
            ex, ey = float(ent.dxf.end.x) * unit_scale_mm, float(ent.dxf.end.y) * unit_scale_mm
            if abs(sx - ex) <= 0.15 and 2.5 <= abs(ey - sy) <= 20.0:
                vert_lines.append((0.5 * (sx + ex), min(sy, ey), max(sy, ey)))
        elif dt == "INSERT":
            bname = str(ent.dxf.get("name", "") or "")
            b_upper = bname.upper()
            # Scan attached ATTRIB entities on INSERT
            attribs = list(getattr(ent, "attribs", ()))
            attr_map: dict[str, str] = {}
            for att in attribs:
                tag_u = str(att.dxf.get("tag", "") or "").strip().upper()
                raw_a = str(att.dxf.get("text", "") or "")
                norm_a = _normalize_cad_text(raw_a)
                if not norm_a:
                    continue
                attr_map[tag_u] = norm_a
                if tag_u in {"DATUM", "DATUM_LETTER", "DATUM_ID", "基准"} or (
                    ("DATUM" in b_upper or "基准" in b_upper) and re.fullmatch(r"[A-Z]{1,2}", norm_a.upper())
                ):
                    _record_datum(norm_a, owner_handle)
                elif tag_u not in _TITLEBLOCK_SKIP_TAGS:
                    text_records.append({"handle": owner_handle, "raw": raw_a, "text": norm_a, "in_block": True, "kind": "ATTRIB", "tag": tag_u})

            # Structured GD&T block via ATTRIB tags (e.g., SYM/CHARACTERISTIC + TOL/TOLERANCE + DATUM1/DATUM_A/REF)
            sym_att = attr_map.get("SYM") or attr_map.get("SYMBOL") or attr_map.get("CHARACTERISTIC") or attr_map.get("GDT_SYM")
            tol_att = attr_map.get("TOL") or attr_map.get("TOLERANCE") or attr_map.get("GDT_TOL")
            if sym_att and tol_att:
                ref_atts = [
                    v
                    for k, v in sorted(attr_map.items())
                    if any(rk in k for rk in ("DATUM", "REF", "PRI", "SEC", "TER")) and v
                ]
                _parse_gdt_compartments([sym_att, tol_att, *ref_atts], owner_handle, in_block=True)

            if depth < max_block_depth and bname and b_upper not in ancestors and not bname.startswith("*D"):
                if not any(tb_kw in b_upper for tb_kw in ("TITLEBLOCK", "TITLE_BLOCK", "COUNTERSIGN")):
                    try:
                        for ve in ent.virtual_entities():
                            _collect_entity(ve, owner_handle, in_block=True, depth=depth + 1, ancestors=ancestors | {b_upper})
                    except Exception:
                        pass

    for top_ent in msp:
        if not top_ent.is_alive:
            continue
        h_str = str(top_ent.dxf.handle).upper()
        _collect_entity(top_ent, h_str, in_block=False, depth=0, ancestors=frozenset())

    # 1. Parse native AutoCAD TOLERANCE entities
    for th, raw_tol, in_blk in tolerance_entities:
        mapped = _MTEXT_FGDT_RE.sub(lambda m: _FGDT_MAP.get(m.group(1).lower(), "position"), raw_tol)
        mapped = mapped.replace("%%c", "⌀").replace("%%C", "⌀")
        for line in re.split(r"\\P|\r?\n", mapped):
            sep = "%%v" if "%%v" in line.lower() else ("|" if "|" in line else None)
            if sep is None:
                continue
            cells = [_MTEXT_STRIP_RE.sub("", c).strip() for c in re.split(r"%%[vV]|\|", line)]
            _parse_gdt_compartments(cells, th, in_block=in_blk)

    # 2. Reconstruct vector-drawn datum boxes & multi-compartment GD&T frames (`_emit_datum_symbol` / `_emit_gdt_frame`)
    used_text_positions: set[int] = set()
    for b_handle, bx0, by0, bx1, by1, b_in_blk in closed_boxes:
        bw = bx1 - bx0
        bh = by1 - by0
        inner_divs = sorted(
            vx
            for vx, vy0, vy1 in vert_lines
            if bx0 + 1.0 < vx < bx1 - 1.0 and vy0 <= by0 + 0.6 and vy1 >= by1 - 0.6
        )
        dedup_divs: list[float] = []
        for vx in inner_divs:
            if not dedup_divs or abs(vx - dedup_divs[-1]) > 0.5:
                dedup_divs.append(vx)

        inside_txts = [
            (t_idx, th, txt, tx, ty)
            for t_idx, (th, txt, tx, ty, _) in enumerate(positioned_texts)
            if bx0 - 0.3 <= tx <= bx1 + 0.3 and by0 - 0.3 <= ty <= by1 + 0.3
        ]
        if not dedup_divs and abs(bw - bh) <= 2.5 and 3.0 <= bw <= 14.0 and len(inside_txts) == 1:
            t_idx, _, txt, _, _ = inside_txts[0]
            if re.fullmatch(r"[A-Z]{1,2}", txt.strip()):
                _record_datum(txt.strip(), b_handle)
                used_text_positions.add(t_idx)
        elif len(dedup_divs) >= 1 and bw > bh * 1.6 and inside_txts:
            edges_x = [bx0, *dedup_divs, bx1]
            comp_texts: list[str] = []
            for c_i in range(len(edges_x) - 1):
                cx0, cx1 = edges_x[c_i], edges_x[c_i + 1]
                c_matches = [item for item in inside_txts if cx0 - 0.2 <= item[3] <= cx1 + 0.2]
                for item in c_matches:
                    used_text_positions.add(item[0])
                comp_texts.append(" ".join(item[2] for item in c_matches).strip())
            # First compartment in vector `_emit_gdt_frame` contains geometric primitives when text is empty
            sym_c0 = _classify_gdt_symbol(comp_texts[0]) or "perpendicularity"
            if len(comp_texts) >= 2 and re.search(r"\d", comp_texts[1]):
                _parse_gdt_compartments([sym_c0, *comp_texts[1:]], b_handle, in_block=b_in_blk)

    # 3. Parse text-based datum markers (`[A]`, `[-A-]`, `基准A`) & pipe-delimited GD&T frames + Fit/Zone callouts
    fit_callouts: list[dict[str, Any]] = []
    for rec in text_records:
        txt = rec["text"]
        h = rec["handle"]
        in_blk = bool(rec["in_block"])

        # Pipe-delimited GD&T frame in text/MTEXT/ATTRIB (e.g. `[⊥|0.02|A|B]`, `◎|⌀0.015|A`)
        if "|" in txt:
            stripped_f = txt.strip("[]{} ")
            if _parse_gdt_compartments(stripped_f.split("|"), h, in_block=in_blk):
                continue

        # Explicit bracketed datum symbol `[A]` / `[-A-]`
        for dm in re.finditer(r"\[\s*-?\s*([A-Z]{1,2})\s*-?\s*\]", txt):
            _record_datum(dm.group(1), h)

        # Track spans consumed by assembly fit `H7/k6` so single-zone regex doesn't double-parse `50H7`
        consumed_spans: list[tuple[int, int]] = []
        for fm in _ASM_FIT_TOKEN_RE.finditer(txt):
            nom_s, z1_s, z2_s = fm.group(1), fm.group(2), fm.group(3)
            l1, l2 = re.sub(r"01|\d+", "", z1_s).lower(), re.sub(r"01|\d+", "", z2_s).lower()
            if l1 not in _VALID_ZONE_LETTERS or l2 not in _VALID_ZONE_LETTERS:
                continue
            consumed_spans.append((fm.start(), fm.end()))
            nom_val = float(nom_s)
            try:
                solved = solve_iso_fit(nominal_mm=nom_val, hole_zone=z1_s, shaft_zone=z2_s)
                fit_callouts.append(
                    {
                        "kind": "assembly_fit",
                        "handle": h,
                        "in_block": in_blk,
                        "source_kind": rec["kind"],
                        "raw_callout": fm.group(0).strip(),
                        "nominal_mm": nom_val,
                        "designation": solved["fit_designation"],
                        "fit_type": solved["fit_type"],
                        "max_clearance_mm": solved["max_clearance_mm"],
                        "min_clearance_mm": solved["min_clearance_mm"],
                        "valid": True,
                    }
                )
            except ValueError as exc:
                fit_callouts.append(
                    {
                        "kind": "assembly_fit",
                        "handle": h,
                        "in_block": in_blk,
                        "source_kind": rec["kind"],
                        "raw_callout": fm.group(0).strip(),
                        "nominal_mm": nom_val,
                        "designation": f"{z1_s}/{z2_s}",
                        "valid": False,
                    }
                )
                issues.append(
                    {
                        "code": "FIT_INVALID_DESIGNATION",
                        "severity": "error",
                        "handle": h,
                        "callout": fm.group(0).strip(),
                        "message_zh": f"配合标注「{fm.group(0).strip()}」不符合 GB/T 1800 / ISO 286 标准：{exc}",
                    }
                )

        # Single hole/shaft tolerance zone callouts (e.g. `Φ40H7(+0.025/0)`, `%%c40J7(+0.014/-0.011)`)
        for pm in _PART_ZONE_TOKEN_RE.finditer(txt):
            if any(not (pm.end() <= cs or pm.start() >= ce) for cs, ce in consumed_spans):
                continue
            nom_s = pm.group(1) or pm.group(2)
            zone_s = pm.group(3)
            bracket_s = pm.group(4)
            let_part = re.sub(r"01|\d+", "", zone_s).lower()
            if let_part not in _VALID_ZONE_LETTERS:
                continue
            # Avoid false-matching sheet size tokens like `A3` / `A4` when preceded by unrelated text unless diameter symbol or bracket exists
            has_dia_sym = pm.group(1) is not None
            if not has_dia_sym and bracket_s is None and pm.start() > 0 and txt[pm.start() - 1] in "/-×xX":
                continue
            nom_val = float(nom_s)
            try:
                zone_info = solve_single_zone_um(nom_val, zone_s)
            except ValueError as exc:
                issues.append(
                    {
                        "code": "FIT_INVALID_DESIGNATION",
                        "severity": "error",
                        "handle": h,
                        "callout": pm.group(0).strip(),
                        "message_zh": f"公差带标注「{pm.group(0).strip()}」无效：{exc}",
                    }
                )
                continue

            entry: dict[str, Any] = {
                "kind": "part_zone",
                "handle": h,
                "in_block": in_blk,
                "source_kind": rec["kind"],
                "raw_callout": pm.group(0).strip(),
                "nominal_mm": nom_val,
                "zone": zone_info["zone"],
                "expected_upper_mm": zone_info["upper_mm"],
                "expected_lower_mm": zone_info["lower_mm"],
                "valid": True,
            }
            if bracket_s is not None:
                parsed_devs = _parse_bracket_deviations_mm(bracket_s)
                if parsed_devs is not None:
                    ann_up, ann_lo = parsed_devs
                    entry["annotated_upper_mm"] = ann_up
                    entry["annotated_lower_mm"] = ann_lo
                    if ann_up < ann_lo - 1e-7:
                        entry["valid"] = False
                        issues.append(
                            {
                                "code": "FIT_BRACKET_ORDER_INVERTED",
                                "severity": "error",
                                "handle": h,
                                "callout": pm.group(0).strip(),
                                "message_zh": f"公差括注上下偏差顺序颠倒（上偏差 {ann_up:g} < 下偏差 {ann_lo:g}）。",
                            }
                        )
                    elif (
                        abs(ann_up - zone_info["upper_mm"]) > deviation_tol_mm
                        or abs(ann_lo - zone_info["lower_mm"]) > deviation_tol_mm
                    ):
                        entry["valid"] = False
                        issues.append(
                            {
                                "code": "FIT_DEVIATION_MISMATCH",
                                "severity": "error",
                                "handle": h,
                                "callout": pm.group(0).strip(),
                                "annotated_mm": [ann_up, ann_lo],
                                "expected_mm": [zone_info["upper_mm"], zone_info["lower_mm"]],
                                "message_zh": (
                                    f"标注「{pm.group(0).strip()}」括注极限偏差 ({ann_up:+g}/{ann_lo:+g} mm) 与 "
                                    f"GB/T 1800.2 标准值 ({_fmt_dev_mm(zone_info['upper_mm'])}/{_fmt_dev_mm(zone_info['lower_mm'])} mm) 不一致。"
                                ),
                            }
                        )
            fit_callouts.append(entry)

    # 4. Validate Datum-to-GD&T Feature Control Frame Consistency (GB/T 1182 / ISO 1101 / ISO 5459)
    referenced_datums: set[str] = set()
    for frame in gdt_frames:
        fh = frame["handle"]
        char = frame["characteristic"]
        tval = frame["tolerance_mm"]
        refs = frame["datum_refs"]
        referenced_datums.update(refs)

        if tval is None or tval <= 0.0:
            issues.append(
                {
                    "code": "GDT_INVALID_TOLERANCE_VALUE",
                    "severity": "error",
                    "handle": fh,
                    "message_zh": f"形位公差框格 #{fh} ({char}) 公差值「{frame['tolerance_text']}」无效（须 > 0）。",
                }
            )
        if char in _GDT_FORM_KINDS and refs:
            issues.append(
                {
                    "code": "GDT_FORM_TOLERANCE_WITH_DATUM",
                    "severity": "error",
                    "handle": fh,
                    "datum_refs": refs,
                    "message_zh": f"形状公差框格 #{fh} ({char}) 按 GB/T 1182 不应引用基准字母 {refs}。",
                }
            )
        if char in _GDT_DATUM_REQUIRED_KINDS and not refs:
            issues.append(
                {
                    "code": "GDT_DATUM_REQUIRED_MISSING",
                    "severity": "error",
                    "handle": fh,
                    "message_zh": f"方向/位置/跳动公差框格 #{fh} ({char}) 缺少关联基准字母引用。",
                }
            )
        if len(refs) != len(set(refs)):
            issues.append(
                {
                    "code": "GDT_DUPLICATE_DATUM_IN_FRAME",
                    "severity": "error",
                    "handle": fh,
                    "datum_refs": refs,
                    "message_zh": f"形位公差框格 #{fh} 内存在重复基准引用 {refs}。",
                }
            )
        for r_let in refs:
            if r_let not in defined_datums:
                issues.append(
                    {
                        "code": "GDT_UNDEFINED_DATUM_REF",
                        "severity": "error",
                        "handle": fh,
                        "missing_datum": r_let,
                        "message_zh": f"形位公差框格 #{fh} ({char}) 引用了图面未定义的基准字母「{r_let}」。",
                    }
                )

    for d_let, d_handles in sorted(defined_datums.items()):
        if d_let not in referenced_datums:
            issues.append(
                {
                    "code": "GDT_ORPHAN_DATUM_SYMBOL",
                    "severity": "warning",
                    "handle": d_handles[0],
                    "datum": d_let,
                    "message_zh": f"基准字母框格「{d_let}」(#{d_handles[0]}) 未被任何形位公差框格引用。",
                }
            )

    has_err = any(i["severity"] == "error" for i in issues)
    return {
        "status": "failed" if has_err else ("warnings" if issues else "passed"),
        "issue_count": len(issues),
        "issues": issues,
        "fit_callouts": fit_callouts,
        "defined_datums": sorted(defined_datums.keys()),
        "referenced_datums": sorted(referenced_datums),
        "gdt_frames": gdt_frames,
    }


def analyze_tolerance_stackup_1d(
    chain: Sequence[Mapping[str, Any]],
    *,
    target_min_mm: float | None = None,
    target_max_mm: float | None = None,
) -> dict[str, Any]:
    """Solve 1D assembly tolerance stack-up via Worst-Case (极值法) and 3-sigma RSS (统计均方根法).

    Each contributor in `chain` supports:
      - `name`: str
      - `nominal_mm`: float
      - `upper_dev_mm` & `lower_dev_mm`: asymmetric deviations in mm (OR `plus_minus_mm`: symmetric)
      - `direction`: `+1` (increasing gap) or `-1` (decreasing gap), default `+1`
      - `cpk`: process capability (default `1.0` -> `3 sigma = half_tol`)
    """
    if not chain:
        raise ValueError("tolerance stackup chain must contain at least 1 contributor")

    mean_gap = 0.0
    wc_half_sum = 0.0
    rss_var_sum = 0.0
    breakdown: list[dict[str, Any]] = []

    for idx, item in enumerate(chain):
        name = str(item.get("name", f"dim_{idx + 1}"))
        nom = float(item["nominal_mm"])
        sign = float(item.get("direction", 1.0))
        if abs(sign) < 1e-6:
            raise ValueError(f"contributor {name!r} direction cannot be 0")
        if "plus_minus_mm" in item and item["plus_minus_mm"] is not None:
            pm = abs(float(item["plus_minus_mm"]))
            up, lo = +pm, -pm
        else:
            up = float(item.get("upper_dev_mm", 0.0))
            lo = float(item.get("lower_dev_mm", 0.0))
        if up < lo:
            raise ValueError(f"contributor {name!r} has upper_dev_mm ({up}) < lower_dev_mm ({lo})")
        cpk = max(0.33, float(item.get("cpk", 1.0)))
        mid_shift = 0.5 * (up + lo)
        half_tol = 0.5 * (up - lo)
        eff_mean = sign * (nom + mid_shift)
        eff_half = abs(sign) * half_tol
        sigma_3 = eff_half / cpk  # 3-sigma spread scaled by Cpk

        mean_gap += eff_mean
        wc_half_sum += eff_half
        rss_var_sum += sigma_3**2
        breakdown.append(
            {
                "name": name,
                "nominal_mm": nom,
                "direction": sign,
                "mean_contribution_mm": round(eff_mean, 5),
                "half_tolerance_mm": round(eff_half, 5),
                "var_term": sigma_3**2,
            }
        )

    rss_half = math.sqrt(rss_var_sum)
    for b in breakdown:
        pct = (100.0 * b.pop("var_term") / rss_var_sum) if rss_var_sum > 1e-12 else 0.0
        b["variance_share_pct"] = round(pct, 2)
    breakdown.sort(key=lambda r: r["variance_share_pct"], reverse=True)

    wc_min, wc_max = mean_gap - wc_half_sum, mean_gap + wc_half_sum
    rss_min, rss_max = mean_gap - rss_half, mean_gap + rss_half

    wc_ok = True
    rss_ok = True
    if target_min_mm is not None:
        wc_ok = wc_ok and (wc_min >= target_min_mm - 1e-7)
        rss_ok = rss_ok and (rss_min >= target_min_mm - 1e-7)
    if target_max_mm is not None:
        wc_ok = wc_ok and (wc_max <= target_max_mm + 1e-7)
        rss_ok = rss_ok and (rss_max <= target_max_mm + 1e-7)

    return {
        "status": "passed" if wc_ok else ("statistical_only" if rss_ok else "failed"),
        "contributor_count": len(chain),
        "nominal_closing_mm": round(mean_gap, 4),
        "worst_case": {
            "min_mm": round(wc_min, 4),
            "max_mm": round(wc_max, 4),
            "total_band_mm": round(2.0 * wc_half_sum, 4),
            "passed": bool(wc_ok),
        },
        "rss_3sigma": {
            "min_mm": round(rss_min, 4),
            "max_mm": round(rss_max, 4),
            "total_band_mm": round(2.0 * rss_half, 4),
            "passed": bool(rss_ok),
        },
        "sensitivity_ranking": breakdown,
    }


_DFM_SKIP_LAYERS: frozenset[str] = frozenset(
    {"FRAME", "BORDER", "TITLE", "TITLEBLOCK", "CENTER", "HIDDEN", "DIM", "DIMS", "TEXT", "HATCH", "DEFPOINTS"}
)
_DFM_SKIP_LINETYPES: frozenset[str] = frozenset(
    {"CENTER", "CENTER2", "CENTERX2", "HIDDEN", "HIDDEN2", "DASHED", "DASHED2", "DASHDOT", "DIVIDE", "PHANTOM"}
)


def _parse_view_scale_factor(value: float | str | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        fv = float(value)
        return fv if (math.isfinite(fv) and fv > 0.0) else None
    text = str(value).strip()
    if not text:
        return None
    if ":" in text:
        left, right = text.split(":", 1)
        try:
            num, den = float(left.strip()), float(right.strip())
            if math.isfinite(num) and math.isfinite(den) and num > 0.0 and den > 0.0:
                return num / den
        except ValueError:
            return None
    try:
        fv2 = float(text)
        return fv2 if (math.isfinite(fv2) and fv2 > 0.0) else None
    except ValueError:
        return None


_SCALE_INLINE_RE = re.compile(r"(?:比例|SCALE)\s*[:：]?\s*(\d+(?:\.\d+)?\s*:\s*\d+(?:\.\d+)?)", re.IGNORECASE)
_SCALE_CELL_RE = re.compile(r"^\s*(\d+(?:\.\d+)?\s*:\s*\d+(?:\.\d+)?)\s*$")


def _detect_dxf_view_scale(doc: ezdxf.document.Drawing) -> float:
    """Detect paper-space drawing scale (`1:5 -> 0.2`, `2:1 -> 2.0`) from DXF titleblock text or `$DIMLFAC`."""
    msp = doc.modelspace()
    has_scale_header = False
    ratio_cells: list[float] = []

    def _inspect_text(txt: str) -> float | None:
        nonlocal has_scale_header
        s = txt.strip()
        if not s:
            return None
        m_in = _SCALE_INLINE_RE.search(s)
        if m_in:
            return _parse_view_scale_factor(m_in.group(1))
        if s.upper() in {"比例", "SCALE"}:
            has_scale_header = True
            return None
        m_cell = _SCALE_CELL_RE.match(s)
        if m_cell:
            parsed = _parse_view_scale_factor(m_cell.group(1))
            if parsed is not None:
                ratio_cells.append(parsed)
        return None

    for ent in msp:
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        if dt == "TEXT":
            found = _inspect_text(str(ent.dxf.get("text", "") or ""))
            if found is not None:
                return found
        elif dt == "MTEXT":
            found = _inspect_text(ent.plain_text())
            if found is not None:
                return found
        elif dt == "INSERT":
            for att in getattr(ent, "attribs", ()):
                found = _inspect_text(str(att.dxf.get("text", "") or ""))
                if found is not None:
                    return found
            bname = str(ent.dxf.get("name", "") or "")
            if bname and bname in doc.blocks and not bname.startswith("*D"):
                for bent in doc.blocks.get(bname):
                    if bent.dxftype() == "TEXT":
                        found = _inspect_text(str(bent.dxf.get("text", "") or ""))
                        if found is not None:
                            return found
                    elif bent.dxftype() == "MTEXT":
                        found = _inspect_text(bent.plain_text())
                        if found is not None:
                            return found

    if has_scale_header and ratio_cells:
        return ratio_cells[-1]
    if len(ratio_cells) == 1:
        return ratio_cells[0]

    try:
        dimlfac = float(doc.header.get("$DIMLFAC", 1.0))
        if math.isfinite(dimlfac) and dimlfac > 0.0 and not math.isclose(dimlfac, 1.0, rel_tol=1e-4):
            return 1.0 / dimlfac
    except Exception:
        pass
    return 1.0


def _extract_dfm_geometry_wcs_mm(
    doc: ezdxf.document.Drawing,
    *,
    unit_scale_mm: float,
    default_view_scale: float = 1.0,
    view_by_handle: Mapping[str, tuple[str, float]] | None = None,
    max_block_depth: int = 4,
) -> dict[
    str,
    tuple[
        list[tuple[str, float, float, float]],
        list[tuple[float, float, float, float]],
        list[tuple[float, float, float, float]],
    ],
]:
    """Extract WCS-transformed, inverse-view-scaled physical-mm `CIRCLE`s and boundary segments grouped by view."""
    msp = doc.modelspace()
    groups: dict[
        str,
        tuple[
            list[tuple[str, float, float, float]],
            list[tuple[float, float, float, float]],
            list[tuple[float, float, float, float]],
        ],
    ] = {}

    def _group_lists(
        vname: str,
    ) -> tuple[
        list[tuple[str, float, float, float]],
        list[tuple[float, float, float, float]],
        list[tuple[float, float, float, float]],
    ]:
        if vname not in groups:
            groups[vname] = ([], [], [])
        return groups[vname]

    def _visit(
        ent: Any,
        owner_handle: str,
        vname: str,
        phys_scale: float,
        inherited_layer: str,
        depth: int,
        ancestors: frozenset[str],
    ) -> None:
        raw_lay = str(ent.dxf.get("layer", "0") or "0").strip().upper()
        eff_lay = inherited_layer if (raw_lay == "0" and inherited_layer) else raw_lay
        if eff_lay in _DFM_SKIP_LAYERS:
            return
        ltype = str(ent.dxf.get("linetype", "") or "").strip().upper()
        if ltype in _DFM_SKIP_LINETYPES:
            return

        circles, closed_segs, all_segs = _group_lists(vname)
        dt = ent.dxftype()
        if dt == "CIRCLE":
            r_raw = float(ent.dxf.radius)
            if r_raw <= 1e-9 or not math.isfinite(r_raw):
                return
            w_center = ent.ocs().to_wcs(ent.dxf.center)
            circles.append(
                (
                    owner_handle,
                    float(w_center.x) * phys_scale,
                    float(w_center.y) * phys_scale,
                    r_raw * phys_scale,
                )
            )
        elif dt == "ARC":
            r_raw = float(ent.dxf.radius)
            if r_raw <= 1e-9 or not math.isfinite(r_raw):
                return
            sa = float(ent.dxf.start_angle)
            ea = float(ent.dxf.end_angle)
            sweep = (ea - sa) % 360.0
            ocs = ent.ocs()
            if sweep <= 1e-4 or sweep >= 359.9:
                w_center = ocs.to_wcs(ent.dxf.center)
                circles.append(
                    (
                        owner_handle,
                        float(w_center.x) * phys_scale,
                        float(w_center.y) * phys_scale,
                        r_raw * phys_scale,
                    )
                )
            else:
                cx_o, cy_o, cz_o = float(ent.dxf.center.x), float(ent.dxf.center.y), float(ent.dxf.center.z)
                n_steps = max(8, int(math.ceil(sweep / 15.0)))
                arc_pts: list[tuple[float, float]] = []
                for k in range(n_steps + 1):
                    ang = math.radians(sa + sweep * (k / n_steps))
                    wp = ocs.to_wcs((cx_o + r_raw * math.cos(ang), cy_o + r_raw * math.sin(ang), cz_o))
                    arc_pts.append((float(wp.x) * phys_scale, float(wp.y) * phys_scale))
                for p0, p1 in zip(arc_pts, arc_pts[1:]):
                    all_segs.append((p0[0], p0[1], p1[0], p1[1]))
        elif dt == "LINE":
            all_segs.append(
                (
                    float(ent.dxf.start.x) * phys_scale,
                    float(ent.dxf.start.y) * phys_scale,
                    float(ent.dxf.end.x) * phys_scale,
                    float(ent.dxf.end.y) * phys_scale,
                )
            )
        elif dt == "LWPOLYLINE":
            is_closed = bool(ent.closed)
            has_bulge = any(abs(float(b)) > 1e-6 for _, _, b in ent.get_points("xyb"))
            if has_bulge:
                try:
                    before_len = len(all_segs)
                    for sub_e in ent.virtual_entities():
                        _visit(sub_e, owner_handle, vname, phys_scale, eff_lay, depth, ancestors)
                    if is_closed and len(all_segs) > before_len:
                        closed_segs.extend(all_segs[before_len:])
                    return
                except Exception:
                    pass
            pts_w = _wcs_lwpolyline_points(ent)
            pts = [(px * phys_scale, py * phys_scale) for px, py in pts_w]
            new_segs: list[tuple[float, float, float, float]] = []
            for a, b in zip(pts, pts[1:]):
                new_segs.append((a[0], a[1], b[0], b[1]))
            if is_closed and len(pts) >= 3:
                new_segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
            all_segs.extend(new_segs)
            if is_closed:
                closed_segs.extend(new_segs)
        elif dt == "POLYLINE":
            if getattr(ent, "is_2d_polyline", False) or getattr(ent, "is_3d_polyline", False):
                try:
                    for sub_e in ent.virtual_entities():
                        _visit(sub_e, owner_handle, vname, phys_scale, eff_lay, depth, ancestors)
                except Exception:
                    pass
        elif dt == "INSERT":
            if depth >= max_block_depth:
                return
            bname = str(ent.dxf.get("name", "") or "").strip()
            b_upper = bname.upper()
            if not bname or b_upper in ancestors or bname.startswith("*D"):
                return
            if any(skip_kw in b_upper for skip_kw in ("TITLEBLOCK", "TITLE_BLOCK", "COUNTERSIGN", "FRAME", "BORDER")):
                return
            try:
                for ve in ent.virtual_entities():
                    _visit(ve, owner_handle, vname, phys_scale, eff_lay, depth + 1, ancestors | {b_upper})
            except Exception:
                pass

    safe_default_vs = default_view_scale if (math.isfinite(default_view_scale) and default_view_scale > 0.0) else 1.0
    for top_ent in msp:
        if not top_ent.is_alive:
            continue
        top_h = str(top_ent.dxf.handle).upper()
        top_lay = str(top_ent.dxf.get("layer", "0") or "0").strip().upper()
        if view_by_handle is not None and top_h in view_by_handle:
            v_name, v_sc = view_by_handle[top_h]
            eff_vs = v_sc if (math.isfinite(v_sc) and v_sc > 0.0) else safe_default_vs
        else:
            v_name = "default"
            eff_vs = safe_default_vs
        phys_scale = unit_scale_mm / eff_vs
        _visit(top_ent, top_h, v_name, phys_scale, top_lay, 0, frozenset())

    return groups


def _extract_spec_geometry_groups_mm(
    spec_dict: Mapping[str, Any],
) -> dict[
    str,
    tuple[
        list[tuple[str, float, float, float]],
        list[tuple[float, float, float, float]],
        list[tuple[float, float, float, float]],
    ],
]:
    """Extract unscaled physical-mm circles & boundary segments directly from a `DrawingSpec` dictionary."""
    geom = spec_dict.get("geometry")
    if not isinstance(geom, Mapping):
        return {}
    raw_ents = geom.get("entities")
    if not isinstance(raw_ents, Sequence):
        return {}
    view_map = geom.get("view_entity_indices")
    ent_to_view: dict[int, str] = {}
    if isinstance(view_map, Mapping):
        for v_name, idxs in view_map.items():
            if isinstance(idxs, Sequence):
                for idx in idxs:
                    if isinstance(idx, int):
                        ent_to_view[idx] = str(v_name)

    groups: dict[
        str,
        tuple[
            list[tuple[str, float, float, float]],
            list[tuple[float, float, float, float]],
            list[tuple[float, float, float, float]],
        ],
    ] = {}
    for idx, ent in enumerate(raw_ents):
        if not isinstance(ent, Mapping):
            continue
        lay = str(ent.get("layer", "OUTLINE") or "OUTLINE").strip().upper()
        if lay in _DFM_SKIP_LAYERS:
            continue
        vname = ent_to_view.get(idx, "front")
        if vname not in groups:
            groups[vname] = ([], [], [])
        circles, closed_segs, all_segs = groups[vname]
        kind = str(ent.get("kind", "") or "")
        hid = f"E{idx}"
        if kind == "circle" or (kind == "circular" and float(ent.get("sweep", 360.0)) >= 359.9):
            ctr = ent.get("center") or (0.0, 0.0)
            r = float(ent.get("radius") or 0.0)
            if r > 1e-9:
                circles.append((hid, float(ctr[0]), float(ctr[1]), r))
        elif kind == "line":
            s = ent.get("start") or (0.0, 0.0)
            e = ent.get("end") or (0.0, 0.0)
            all_segs.append((float(s[0]), float(s[1]), float(e[0]), float(e[1])))
        elif kind == "polyline":
            verts = ent.get("vertices") or []
            pts: list[tuple[float, float]] = []
            for v in verts:
                if isinstance(v, Mapping):
                    pts.append((float(v["x"]), float(v["y"])))
                elif isinstance(v, Sequence) and len(v) >= 2:
                    pts.append((float(v[0]), float(v[1])))
            is_closed = bool(ent.get("closed", False))
            segs_p: list[tuple[float, float, float, float]] = []
            for a, b in zip(pts, pts[1:]):
                segs_p.append((a[0], a[1], b[0], b[1]))
            if is_closed and len(pts) >= 3:
                segs_p.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
            all_segs.extend(segs_p)
            if is_closed:
                closed_segs.extend(segs_p)
    return groups


def _evaluate_dfm_view_groups(
    groups: Mapping[
        str,
        tuple[
            list[tuple[str, float, float, float]],
            list[tuple[float, float, float, float]],
            list[tuple[float, float, float, float]],
        ],
    ],
    *,
    min_wall_thickness_mm: float,
    min_edge_margin_ratio: float,
    ignore_concentric_steps: bool = False,
    issues_out: list[dict[str, Any]],
) -> None:
    for _vname, (circles, closed_segments, all_segments) in groups.items():
        edge_segments = closed_segments if closed_segments else all_segments
        for i in range(len(circles)):
            hi, xi, yi, ri = circles[i]
            di = 2.0 * ri
            for j in range(i + 1, len(circles)):
                hj, xj, yj, rj = circles[j]
                cdist = math.hypot(xi - xj, yi - yj)
                outer_r, inner_r = max(ri, rj), min(ri, rj)
                pair_handles = [hi] if hi == hj else [hi, hj]
                if cdist <= 1e-3:
                    if not ignore_concentric_steps:
                        wall_c = outer_r - inner_r
                        if 0.05 < wall_c < min_wall_thickness_mm:
                            issues_out.append(
                                {
                                    "code": "DFM_THIN_WALL_RISK",
                                    "severity": "error",
                                    "handles": pair_handles,
                                    "wall_mm": round(wall_c, 3),
                                    "message_zh": f"同心圆特征 ({hi}/{hj}) 径向壁厚仅 {wall_c:.2f}mm < {min_wall_thickness_mm:g}mm。",
                                }
                            )
                elif cdist <= outer_r - inner_r + 1e-4:
                    # Eccentric circle inside (or internally tangent to) an outer circular flange/end-cap rim
                    rim_ligament = max(0.0, outer_r - cdist - inner_r)
                    if rim_ligament < min_wall_thickness_mm:
                        issues_out.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": pair_handles,
                                "wall_mm": round(rim_ligament, 3),
                                "message_zh": f"偏心孔/外缘圆特征 ({hi}/{hj}) 净壁厚仅 {rim_ligament:.2f}mm < {min_wall_thickness_mm:g}mm。",
                            }
                        )
                elif cdist < outer_r + inner_r - 1e-4:
                    # Intersecting / broken-wall breach between hole and rim or two overlapping holes!
                    breach_mm = max(outer_r - cdist - inner_r, cdist - (ri + rj))
                    issues_out.append(
                        {
                            "code": "DFM_THIN_WALL_RISK",
                            "severity": "error",
                            "handles": pair_handles,
                            "wall_mm": round(breach_mm, 3),
                            "message_zh": f"孔/圆特征 ({hi}/{hj}) 发生穿壁/干涉破壁（净壁厚 {breach_mm:.2f}mm <= 0mm < {min_wall_thickness_mm:g}mm）。",
                        }
                    )
                else:
                    ligament = max(0.0, cdist - (ri + rj))
                    if ligament < min_wall_thickness_mm:
                        issues_out.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": pair_handles,
                                "wall_mm": round(ligament, 3),
                                "message_zh": f"相邻孔/圆特征 ({hi}/{hj}) 净壁厚仅 {ligament:.2f}mm < {min_wall_thickness_mm:g}mm，钻削易穿壁变形。",
                            }
                        )
                    if 2.5 <= inner_r <= 14.0 and outer_r >= 2.2 * inner_r and cdist > outer_r + inner_r:
                        wrench_need = 0.85 * inner_r
                        actual_clear = cdist - outer_r - inner_r
                        if actual_clear < wrench_need:
                            issues_out.append(
                                {
                                    "code": "DFM_WRENCH_CLEARANCE_INTERFERENCE",
                                    "severity": "warning",
                                    "handles": pair_handles,
                                    "clear_mm": round(actual_clear, 2),
                                    "required_mm": round(wrench_need, 2),
                                    "message_zh": f"螺栓孔 (⌀{2*inner_r:g}) 距相邻凸台外壁净距 {actual_clear:.2f}mm < 套筒扳手最小空间 {wrench_need:.2f}mm。",
                                }
                            )

            # Check hole distance to straight/curved plate edges AND enclosing circular flange/cap outer rims
            if 1.5 <= ri <= 20.0:
                min_seg_d = float("inf")
                for sx1, sy1, sx2, sy2 in edge_segments:
                    dx, dy = sx2 - sx1, sy2 - sy1
                    l2 = dx * dx + dy * dy
                    if l2 < 1e-9:
                        continue
                    t = max(0.0, min(1.0, ((xi - sx1) * dx + (yi - sy1) * dy) / l2))
                    d_pt = math.hypot(xi - (sx1 + t * dx), yi - (sy1 + t * dy))
                    if d_pt > ri + 1e-4:
                        min_seg_d = min(min_seg_d, d_pt)
                for k_idx, (_, xk, yk, rk) in enumerate(circles):
                    if k_idx == i or rk < 2.5 * ri:
                        continue
                    cd_k = math.hypot(xi - xk, yi - yk)
                    if cd_k > 1e-3 and cd_k + ri <= rk + 1e-4:
                        min_seg_d = min(min_seg_d, rk - cd_k)

                if min_seg_d < float("inf"):
                    edge_ligament = min_seg_d - ri
                    req_lig = max(min_wall_thickness_mm, (min_edge_margin_ratio - 0.5) * di)
                    if edge_ligament < req_lig - 1e-6:
                        issues_out.append(
                            {
                                "code": "DFM_HOLE_EDGE_MARGIN_LOW",
                                "severity": "warning",
                                "handles": [hi],
                                "edge_ligament_mm": round(edge_ligament, 3),
                                "required_mm": round(req_lig, 3),
                                "recommended_mm": round(req_lig, 3),
                                "message_zh": (
                                    f"孔 ({hi}, ⌀{di:g}) 距板边/外缘净距仅 {edge_ligament:.2f}mm < "
                                    f"最小要求 {req_lig:.2f}mm，存在孔边鼓包开裂风险。"
                                ),
                            }
                        )


def audit_mechanical_dfm(
    *,
    dxf_path: Path | str | None = None,
    spec_dict: Mapping[str, Any] | None = None,
    view_scale: float | str | None = None,
    view_by_handle: Mapping[str, tuple[str, float]] | None = None,
    ignore_concentric_steps: bool = False,
    min_wall_thickness_mm: float = 2.0,
    min_edge_margin_ratio: float = 1.2,
    max_hole_ld_ratio: float = 8.0,
    max_block_depth: int = 4,
) -> dict[str, Any]:
    """Audit a mechanical DXF drawing and/or spec dictionary for shop-floor DFM manufacturability risks."""
    issues: list[dict[str, Any]] = []
    notes_blob = ""
    insunits = 4
    unit_scale_mm = 1.0
    eff_view_scale = _parse_view_scale_factor(view_scale)

    if spec_dict is not None:
        if eff_view_scale is None and isinstance(spec_dict.get("sheet"), Mapping):
            eff_view_scale = _parse_view_scale_factor(spec_dict["sheet"].get("scale"))
        notes_list = spec_dict.get("technical_notes") or spec_dict.get("notes") or (
            spec_dict.get("requirements", {}).get("technical_notes")
            if isinstance(spec_dict.get("requirements"), Mapping)
            else []
        ) or []
        if isinstance(notes_list, Sequence) and not isinstance(notes_list, (str, bytes)):
            notes_blob += " ".join(
                str(x.get("text", "")) if isinstance(x, Mapping) else str(x)
                for x in notes_list
            )
        # Check explicit features / blind holes / stepped shaft / shell thickness
        part_t = float(spec_dict.get("thickness_mm") or spec_dict.get("height_mm") or 0.0)
        for feat in spec_dict.get("features") or []:
            if not isinstance(feat, Mapping):
                continue
            d_val = float(feat.get("diameter_mm") or feat.get("diameter") or 0.0)
            depth_val = feat.get("depth_mm") or feat.get("depth")
            if depth_val is not None and d_val > 0:
                dep = float(depth_val)
                if part_t <= 0 or dep < part_t - 0.1:
                    if not feat.get("drill_tip_angle_deg") and not re.search(r"钻尖|118°|120°|平底|锪平", notes_blob):
                        issues.append(
                            {
                                "code": "DFM_BLIND_HOLE_DRILL_TIP_MISSING",
                                "severity": "warning",
                                "message_zh": f"盲孔 (⌀{d_val:g}×深{dep:g}mm) 未注明麻花钻 118°/120° 钻尖角或端铣平底工艺说明。",
                            }
                        )
                if dep / d_val > max_hole_ld_ratio:
                    issues.append(
                        {
                            "code": "DFM_DEEP_HOLE_RATIO_HIGH",
                            "severity": "warning",
                            "message_zh": f"深孔长径比 L/D={dep/d_val:.1f} > {max_hole_ld_ratio:g}，建议改为阶梯孔或注明深孔分级排屑钻削。",
                        }
                    )
            elif part_t > 0 and d_val > 0 and (part_t / d_val) > max_hole_ld_ratio:
                issues.append(
                    {
                        "code": "DFM_DEEP_HOLE_RATIO_HIGH",
                        "severity": "warning",
                        "message_zh": f"通孔长径比 L/D={part_t/d_val:.1f} > {max_hole_ld_ratio:g}，加工易偏斜。",
                    }
                )

        # Stepped shaft grinding relief groove check
        steps = spec_dict.get("steps") or []
        has_fine_finish = bool(
            re.search(
                r"Ra\s*(?:0\.4|0\.8|1\.6)",
                json.dumps(dict(spec_dict), ensure_ascii=False, default=str),
            )
        )
        if len(steps) >= 2 and has_fine_finish and not re.search(r"退刀槽|越程槽|圆角|R\d", notes_blob):
            issues.append(
                {
                    "code": "DFM_SHAFT_SHOULDER_RELIEF_MISSING",
                    "severity": "warning",
                    "message_zh": "精磨阶梯轴配合轴肩未发现砂轮越程槽/车削退刀槽（GB/T 6403.5）或过渡圆角要求。",
                }
            )

        # Shell wall thickness check
        wall_t = spec_dict.get("wall_thickness_mm") or spec_dict.get("wall_thickness")
        if wall_t is not None and float(wall_t) < min_wall_thickness_mm:
            issues.append(
                {
                    "code": "DFM_THIN_WALL_RISK",
                    "severity": "error",
                    "message_zh": f"壳体壁厚 {float(wall_t):g}mm 小于最小工艺壁厚阈值 {min_wall_thickness_mm:g}mm，易产生装夹变形或浇不足。",
                }
            )

        if dxf_path is None:
            spec_groups = _extract_spec_geometry_groups_mm(spec_dict)
            if spec_groups:
                _evaluate_dfm_view_groups(
                    spec_groups,
                    min_wall_thickness_mm=min_wall_thickness_mm,
                    min_edge_margin_ratio=min_edge_margin_ratio,
                    ignore_concentric_steps=ignore_concentric_steps,
                    issues_out=issues,
                )

    if dxf_path is not None:
        p = Path(dxf_path).expanduser().resolve(strict=True)
        doc = ezdxf.readfile(p)
        insunits, unit_scale_mm = _dxf_unit_scale_mm(doc)
        resolved_vs = eff_view_scale if eff_view_scale is not None else _detect_dxf_view_scale(doc)
        dxf_groups = _extract_dfm_geometry_wcs_mm(
            doc,
            unit_scale_mm=unit_scale_mm,
            default_view_scale=resolved_vs,
            view_by_handle=view_by_handle,
            max_block_depth=max_block_depth,
        )
        _evaluate_dfm_view_groups(
            dxf_groups,
            min_wall_thickness_mm=min_wall_thickness_mm,
            min_edge_margin_ratio=min_edge_margin_ratio,
            ignore_concentric_steps=ignore_concentric_steps,
            issues_out=issues,
        )
    else:
        resolved_vs = eff_view_scale if eff_view_scale is not None else 1.0

    has_err = any(i["severity"] == "error" for i in issues)
    result: dict[str, Any] = {
        "status": "failed" if has_err else ("warnings" if issues else "passed"),
        "issue_count": len(issues),
        "issues": issues,
    }
    if dxf_path is not None:
        result["dxf_insunits"] = insunits
        result["unit_scale_to_mm"] = unit_scale_mm
        result["view_scale"] = round(resolved_vs, 6)
        result["physical_scale_to_mm"] = round(unit_scale_mm / resolved_vs, 6)
    return result
