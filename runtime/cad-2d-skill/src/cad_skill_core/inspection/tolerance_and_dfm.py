"""GB/T 1800 / ISO 286 Limits & Fits Solver, GD&T / Fit DXF Auditor, 1D Stack-Up & Mechanical DFM Auditor.

Provides four deterministic mechanical design & review engines:
1. `solve_iso_fit` / `lookup_iso286_limit_deviations`: Exact ISO 286-1 & ISO 286-2 / GB/T 1800.1–1800.2 hole & shaft
   tolerance zone calculation (`0 < D <= 3150 mm`, `IT01..IT18` for `D <= 500 mm` and `IT6..IT18` for `(500, 3150] mm`,
   full zones `A..ZC` / `a..zc` including dedicated hole `J6..J8`, `N9..N18` `ES=0`, and odd `JS7..JS11` rounding),
   fit classification (`clearance` / `transition` / `interference`), and synchronized callouts;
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
import numpy as np

# ISO 286-1 / GB/T 1800.1 main nominal diameter steps (mm): 21 steps across (0, 3150] mm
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
    (500.0, 630.0),
    (630.0, 800.0),
    (800.0, 1000.0),
    (1000.0, 1250.0),
    (1250.0, 1600.0),
    (1600.0, 2000.0),
    (2000.0, 2500.0),
    (2500.0, 3150.0),
)

# ISO 286-1 / ISO 286-2 fine nominal diameter sub-steps: 25 steps in (0, 500] mm + 16 steps in (500, 3150] mm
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
    (500.0, 560.0),
    (560.0, 630.0),
    (630.0, 710.0),
    (710.0, 800.0),
    (800.0, 900.0),
    (900.0, 1000.0),
    (1000.0, 1120.0),
    (1120.0, 1250.0),
    (1250.0, 1400.0),
    (1400.0, 1600.0),
    (1600.0, 1800.0),
    (1800.0, 2000.0),
    (2000.0, 2240.0),
    (2240.0, 2500.0),
    (2500.0, 2800.0),
    (2800.0, 3150.0),
)

# Exact ISO 286-1:2010 Table 1 standard tolerance grades (um):
# IT01..IT5 have 13 steps in (0, 500] mm; IT6..IT18 have all 21 steps in (0, 3150] mm.
_IT_TABLE_UM: dict[int, tuple[float, ...]] = {
    -1: (0.3, 0.4, 0.4, 0.5, 0.6, 0.6, 0.8, 1.0, 1.2, 2.0, 2.5, 3.0, 4.0),
    0: (0.5, 0.6, 0.6, 0.8, 1.0, 1.0, 1.2, 1.5, 2.0, 3.0, 4.0, 5.0, 6.0),
    1: (0.8, 1.0, 1.0, 1.2, 1.5, 1.5, 2.0, 2.5, 3.5, 4.5, 6.0, 7.0, 8.0),
    2: (1.2, 1.5, 1.5, 2.0, 2.5, 2.5, 3.0, 4.0, 5.0, 7.0, 8.0, 9.0, 10.0),
    3: (2.0, 2.5, 2.5, 3.0, 4.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0, 13.0, 15.0),
    4: (3.0, 4.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0, 12.0, 14.0, 16.0, 18.0, 20.0),
    5: (4, 5, 6, 8, 9, 11, 13, 15, 18, 20, 23, 25, 27),
    6: (6, 8, 9, 11, 13, 16, 19, 22, 25, 29, 32, 36, 40, 44, 50, 56, 66, 78, 92, 110, 135),
    7: (10, 12, 15, 18, 21, 25, 30, 35, 40, 46, 52, 57, 63, 70, 80, 90, 105, 125, 150, 175, 210),
    8: (14, 18, 22, 27, 33, 39, 46, 54, 63, 72, 81, 89, 97, 110, 125, 140, 165, 195, 230, 280, 330),
    9: (25, 30, 36, 43, 52, 62, 74, 87, 100, 115, 130, 140, 155, 175, 200, 230, 260, 310, 370, 440, 540),
    10: (40, 48, 58, 70, 84, 100, 120, 140, 160, 185, 210, 230, 250, 280, 320, 360, 420, 500, 600, 700, 860),
    11: (60, 75, 90, 110, 130, 160, 190, 220, 250, 290, 320, 360, 400, 440, 500, 560, 660, 780, 920, 1100, 1350),
    12: (100, 120, 150, 180, 210, 250, 300, 350, 400, 460, 520, 570, 630, 700, 800, 900, 1050, 1250, 1500, 1750, 2100),
    13: (140, 180, 220, 270, 330, 390, 460, 540, 630, 720, 810, 890, 970, 1100, 1250, 1400, 1650, 1950, 2300, 2800, 3300),
    14: (250, 300, 360, 430, 520, 620, 740, 870, 1000, 1150, 1300, 1400, 1550, 1750, 2000, 2300, 2600, 3100, 3700, 4400, 5400),
    15: (400, 480, 580, 700, 840, 1000, 1200, 1400, 1600, 1850, 2100, 2300, 2500, 2800, 3200, 3600, 4200, 5000, 6000, 7000, 8600),
    16: (600, 750, 900, 1100, 1300, 1600, 1900, 2200, 2500, 2900, 3200, 3600, 4000, 4400, 5000, 5600, 6600, 7800, 9200, 11000, 13500),
    17: (1000, 1200, 1500, 1800, 2100, 2500, 3000, 3500, 4000, 4600, 5200, 5700, 6300, 7000, 8000, 9000, 10500, 12500, 15000, 17500, 21000),
    18: (1400, 1800, 2200, 2700, 3300, 3900, 4600, 5400, 6300, 7200, 8100, 8900, 9700, 11000, 12500, 14000, 16500, 19500, 23000, 28000, 33000),
}

# Exact ISO 286-1 / ISO 286-2 large-clearance shaft upper deviations `es` (um, 25 fine steps in (0, 500] mm)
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

# Exact ISO 286-1 / ISO 286-2 shaft upper deviations `es` for c..h (um):
# `c` is defined up to 500 mm (13 steps); `d..h` span all 21 steps up to 3150 mm.
_SHAFT_ES_C_TO_H_UM: dict[str, tuple[float, ...]] = {
    "c": (-60, -70, -80, -95, -110, -125, -145, -170, -190, -210, -230, -250, -270),
    "d": (-20, -30, -40, -50, -65, -80, -100, -120, -145, -170, -190, -210, -230, -260, -290, -320, -350, -390, -430, -480, -520),
    "e": (-14, -20, -25, -32, -40, -50, -60, -72, -85, -100, -110, -125, -135, -145, -160, -170, -195, -220, -240, -260, -290),
    "f": (-6, -10, -13, -16, -20, -25, -30, -36, -43, -50, -56, -62, -68, -76, -80, -86, -98, -110, -120, -130, -145),
    "g": (-2, -4, -5, -6, -7, -9, -10, -12, -14, -15, -17, -18, -20, -22, -24, -26, -28, -30, -32, -34, -38),
    "h": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
}

_SHAFT_ES_SMALL_INTERMEDIATE_UM: dict[str, tuple[float, float, float]] = {
    "cd": (-34, -46, -56),
    "ef": (-10, -14, -18),
    "fg": (-4, -6, -8),
}

# Exact ISO 286-1 / ISO 286-2 shaft lower deviations `ei` for k, m, n, p (um, 21 main steps up to 3150 mm; k=0 for D > 500 mm)
_SHAFT_EI_K_TO_P_UM: dict[str, tuple[float, ...]] = {
    "k_4_7": (0, 1, 1, 1, 2, 2, 2, 3, 3, 4, 4, 4, 5, 0, 0, 0, 0, 0, 0, 0, 0),
    "k_other": (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    "m": (2, 4, 6, 7, 8, 9, 11, 13, 15, 17, 20, 21, 23, 26, 30, 34, 40, 48, 55, 66, 78),
    "n": (4, 8, 10, 12, 15, 17, 20, 23, 27, 31, 34, 37, 40, 44, 50, 56, 66, 78, 92, 110, 135),
    "p": (6, 12, 15, 18, 22, 26, 32, 37, 43, 50, 56, 62, 68, 78, 88, 100, 120, 140, 170, 195, 240),
}

# Exact ISO 286-1 / ISO 286-2 shaft lower deviations `ei` for r..zc (um):
# `r, s, t, u` span all 41 fine steps in (0, 3150] mm; `v..zc` span 25 fine steps in (0, 500] mm.
# Note: small-diameter blanks (`t <= 24 mm`, `v <= 14 mm`, `y <= 18 mm`) are explicitly rejected in `solve_single_zone_um`.
_SHAFT_EI_R_TO_ZC_FINE_UM: dict[str, tuple[float | None, ...]] = {
    "r": (
        10, 15, 19, 23, 23, 28, 28, 34, 34,
        41, 43, 51, 54, 63, 65, 68, 77, 80,
        84, 94, 98, 108, 114, 126, 132,
        150, 155, 175, 185, 210, 220, 250, 260,
        300, 330, 370, 400, 440, 460, 550, 580,
    ),
    "s": (
        14, 19, 23, 28, 28, 35, 35, 43, 43,
        53, 59, 71, 79, 92, 100, 108, 122, 130,
        140, 158, 170, 190, 208, 232, 252,
        280, 310, 340, 380, 430, 470, 520, 580,
        640, 720, 820, 920, 1000, 1100, 1250, 1400,
    ),
    "t": (
        None, None, None, None, None, None, 41, 48, 54,
        66, 75, 91, 104, 122, 134, 146, 166, 180,
        196, 218, 240, 268, 294, 330, 360,
        400, 450, 500, 560, 620, 680, 780, 840,
        960, 1050, 1200, 1350, 1500, 1650, 1900, 2100,
    ),
    "u": (
        18, 23, 28, 33, 33, 41, 48, 60, 70,
        87, 102, 124, 144, 170, 190, 210, 236, 258,
        284, 315, 350, 390, 435, 490, 540,
        600, 660, 740, 840, 940, 1050, 1150, 1300,
        1450, 1600, 1850, 2000, 2300, 2500, 2900, 3200,
    ),
    "v": (
        None, None, None, None, 39, 47, 55, 68, 81,
        102, 120, 146, 172, 202, 228, 252, 284, 310,
        340, 385, 425, 475, 530, 595, 660,
    ),
    "x": (
        20, 28, 34, 40, 45, 54, 64, 80, 97,
        122, 146, 178, 210, 248, 280, 310, 350, 385,
        425, 475, 525, 590, 660, 740, 820,
    ),
    "y": (
        None, None, None, None, None, 63, 75, 94, 114,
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


_LARGE_DIAMETER_LETTERS: frozenset[str] = frozenset(
    {"d", "e", "f", "g", "h", "js", "k", "m", "n", "p", "r", "s", "t", "u"}
)


def _step_index_and_dmean(nominal_mm: float) -> tuple[int, float]:
    if not math.isfinite(nominal_mm) or not (0.0 < nominal_mm <= 3150.0):
        raise ValueError(f"nominal_mm must be in (0, 3150] mm for GB/T 1800 / ISO 286, got {nominal_mm}")
    for idx, (lo, hi) in enumerate(_DIAMETER_STEPS):
        if lo < nominal_mm <= hi:
            d_low = 1.0 if lo == 0.0 else lo
            return idx, math.sqrt(d_low * hi)
    raise ValueError(f"nominal_mm out of range: {nominal_mm}")


def _fine_step_index(nominal_mm: float) -> int:
    if not math.isfinite(nominal_mm) or not (0.0 < nominal_mm <= 3150.0):
        raise ValueError(f"nominal_mm must be in (0, 3150] mm for GB/T 1800 / ISO 286, got {nominal_mm}")
    for idx, (lo, hi) in enumerate(_FINE_DIAMETER_STEPS):
        if lo < nominal_mm <= hi:
            return idx
    raise ValueError(f"nominal_mm out of range: {nominal_mm}")


def _it_tolerance_um(nominal_mm: float, grade_key: int) -> float:
    idx, _ = _step_index_and_dmean(nominal_mm)
    if grade_key in _IT_TABLE_UM:
        row = _IT_TABLE_UM[grade_key]
        if idx >= len(row):
            label = "IT01" if grade_key == -1 else f"IT{grade_key}"
            raise ValueError(f"ISO 286-1 defines only IT6..IT18 for nominal_mm > 500 mm (got {label} at {nominal_mm:g} mm)")
        return float(row[idx])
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


def _validate_iso286_zone_bounds(nominal_mm: float, letters: str, low_let: str, grade_key: int, is_hole: bool, zone_str: str) -> None:
    """Reject ISO 286-1 / ISO 286-2 undefined small-diameter and ultra-precise interference combinations."""
    if nominal_mm > 500.0:
        if grade_key < 6:
            raise ValueError(
                f"ISO 286-1 defines standard tolerance grades IT6..IT18 for nominal_mm > 500 mm (got {zone_str!r} at {nominal_mm:g} mm)"
            )
        if low_let not in _LARGE_DIAMETER_LETTERS:
            raise ValueError(
                f"ISO 286-1 does not define tolerance zone {letters!r} for nominal_mm > 500 mm (got {nominal_mm:g} mm)"
            )

    if low_let == "t" and nominal_mm <= 24.0:
        raise ValueError(f"ISO 286-2 does not define tolerance zone {letters!r} for nominal_mm <= 24 mm (got {nominal_mm:g} mm)")
    if low_let == "v" and nominal_mm <= 14.0:
        raise ValueError(f"ISO 286-2 does not define tolerance zone {letters!r} for nominal_mm <= 14 mm (got {nominal_mm:g} mm)")
    if low_let == "y" and nominal_mm <= 18.0:
        raise ValueError(f"ISO 286-2 does not define tolerance zone {letters!r} for nominal_mm <= 18 mm (got {nominal_mm:g} mm)")

    # Standard grade lower bounds for interference & transition zones (ISO 286-1 Table 2 & ISO 286-2)
    if low_let == "p" and grade_key < 6:
        raise ValueError(f"ISO 286-2 defines interference zone {letters!r} only for IT6 and coarser (got {zone_str!r})")
    if low_let in _SHAFT_EI_R_TO_ZC_FINE_UM:
        min_grade = 6 if (is_hole or low_let in {"v", "y", "z", "za", "zb", "zc"}) else 5
        if grade_key < min_grade:
            raise ValueError(
                f"ISO 286-2 does not define ultra-precise interference zone {zone_str!r} (requires IT{min_grade} or coarser)"
            )
    if low_let in {"m", "n"} and grade_key < 3:
        raise ValueError(f"ISO 286-1/286-2 does not define zone {zone_str!r} below IT3")
    if low_let == "k" and is_hole:
        if grade_key < 3:
            raise ValueError(f"ISO 286-1/286-2 does not define hole zone {zone_str!r} below IT3")
        if nominal_mm > 3.0 and grade_key > 8:
            raise ValueError(
                f"ISO 286-1/286-2 defines hole zone 'K' only up to K8 for nominal_mm > 3 mm (got {zone_str!r} at {nominal_mm:g} mm)"
            )
        if nominal_mm <= 3.0 and grade_key > 10:
            raise ValueError(
                f"ISO 286-2 defines hole zone 'K' only up to K10 for nominal_mm <= 3 mm (got {zone_str!r} at {nominal_mm:g} mm)"
            )
    if low_let == "a":
        if nominal_mm <= 1.0:
            raise ValueError(f"ISO 286-2 does not define tolerance zone {letters!r} for nominal_mm <= 1 mm (got {nominal_mm:g} mm)")
        if not (9 <= grade_key <= 13):
            raise ValueError(f"ISO 286-2 defines large-clearance zone {letters!r} only for IT9..IT13 (got {zone_str!r})")
    if low_let == "b":
        if nominal_mm <= 1.0:
            raise ValueError(f"ISO 286-1/286-2 does not define tolerance zone {letters!r} for nominal_mm <= 1 mm (got {nominal_mm:g} mm)")
        if not (8 <= grade_key <= 13):
            raise ValueError(f"ISO 286-2 defines large-clearance zone {letters!r} only for IT8..IT13 (got {zone_str!r})")


def solve_single_zone_um(nominal_mm: float, zone_str: str) -> dict[str, Any]:
    """Return exact `(upper_um, lower_um)` for a single hole (`H7`, `J7`, `N9`, `T7`) or shaft (`g6`, `js7`, `u6`) zone."""
    letters, grade_key, grade_label, is_hole = _parse_zone_token(zone_str)
    low_let = letters.lower()
    if low_let not in _VALID_ZONE_LETTERS:
        raise ValueError(f"unsupported fundamental deviation letter: {letters!r}")
    idx, _ = _step_index_and_dmean(nominal_mm)
    fine_idx = _fine_step_index(nominal_mm)
    _validate_iso286_zone_bounds(nominal_mm, letters, low_let, grade_key, is_hole, zone_str)
    it_um = _it_tolerance_um(nominal_mm, grade_key)
    is_large = nominal_mm > 500.0

    if low_let == "js":
        # ISO 286-1:2010 §5.3: for IT7..IT11, odd integer IT values in um round down to floor((IT - 1) / 2)
        it_int = int(round(it_um))
        if 7 <= grade_key <= 11 and abs(it_um - it_int) < 1e-6 and (it_int % 2 == 1):
            half = float((it_int - 1) // 2)
        else:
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
            if is_large:
                ei = 0.0
            else:
                tbl = _SHAFT_EI_K_TO_P_UM["k_4_7"] if 4 <= grade_key <= 7 else _SHAFT_EI_K_TO_P_UM["k_other"]
                ei = float(tbl[idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_EI_K_TO_P_UM:
            ei = float(_SHAFT_EI_K_TO_P_UM[low_let][idx])
            upper_um, lower_um = ei + it_um, ei
        elif low_let in _SHAFT_EI_R_TO_ZC_FINE_UM:
            raw_ei = _SHAFT_EI_R_TO_ZC_FINE_UM[low_let][fine_idx]
            if raw_ei is None:
                raise ValueError(f"ISO 286-2 does not define shaft zone {letters!r} at nominal_mm={nominal_mm:g} mm")
            ei = float(raw_ei)
            upper_um, lower_um = ei + it_um, ei
        else:
            raise ValueError(f"unsupported shaft fundamental deviation letter: {letters!r}")
    else:
        # Hole zone (uppercase) via ISO 286-1 / ISO 286-2 dedicated J table & Delta rules
        # Note: Delta = 0 for D <= 3 mm AND for D > 500 mm per ISO 286-1:2010 Table 2!
        delta = (
            (_it_tolerance_um(nominal_mm, grade_key) - _it_tolerance_um(nominal_mm, grade_key - 1))
            if (3.0 < nominal_mm <= 500.0 and 3 <= grade_key <= 8)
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
            if is_large or grade_key >= 9:
                es = 0.0
            else:
                es = -float(_SHAFT_EI_K_TO_P_UM["k_4_7"][idx]) + (delta if grade_key >= 3 else 0.0)
            upper_um, lower_um = es, es - it_um
        elif low_let in {"m", "n"}:
            if is_large:
                # ISO 286-1:2010 Table 2: for 500 < D <= 3150 mm, M -> ES = -ei and N -> ES = -ei (Delta = 0)
                es = -float(_SHAFT_EI_K_TO_P_UM[low_let][idx])
            elif low_let == "m" and idx == 10 and grade_key == 6:
                # ISO 286-1:2010 Table 2 Note b & ISO 286-2 Table 14 special case: 250 < D <= 315 mm M6 has ES = -9 um
                es = -9.0
            elif low_let == "n" and nominal_mm > 3.0 and grade_key >= 9:
                # ISO 286-1:2010 Table 2 & ISO 286-2 Table 15: for 3 < D <= 500 mm, N9..N18 have ES = 0!
                es = 0.0
            else:
                es = -float(_SHAFT_EI_K_TO_P_UM[low_let][idx]) + (delta if grade_key <= 8 else 0.0)
            upper_um, lower_um = es, es - it_um
        elif low_let in _SHAFT_EI_K_TO_P_UM:
            es = -float(_SHAFT_EI_K_TO_P_UM[low_let][idx]) + (delta if (not is_large and grade_key <= 7) else 0.0)
            upper_um, lower_um = es, es - it_um
        elif low_let in _SHAFT_EI_R_TO_ZC_FINE_UM:
            raw_ei_h = _SHAFT_EI_R_TO_ZC_FINE_UM[low_let][fine_idx]
            if raw_ei_h is None:
                raise ValueError(f"ISO 286-2 does not define hole zone {letters!r} at nominal_mm={nominal_mm:g} mm")
            es = -float(raw_ei_h) + (delta if (not is_large and grade_key <= 7) else 0.0)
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
    "d": "profile_surface",
    "e": "roundness",
    "f": "parallelism",
    "g": "cylindricity",
    "h": "runout",
    "i": "symmetry",
    "j": "position",
    "k": "profile_line",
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
    "⏥": "flatness",
    "□": "flatness",
    "—": "straightness",
    "―": "straightness",
    "⏤": "straightness",
    "○": "roundness",
    "◯": "roundness",
    "〇": "roundness",
    "⌭": "cylindricity",
    "⌒": "profile_line",
    "⌓": "profile_surface",
    "⌯": "symmetry",
    "≡": "symmetry",
}

_FGDT_MODIFIER_MAP: dict[str, str] = {
    "l": "Ⓛ",
    "m": "Ⓜ",
    "n": "⌀",
    "p": "Ⓟ",
    "s": "(S)",
    "v": "⌴",
    "w": "⌵",
    "x": "↧",
}
# profile tolerances (`profile_line`, `profile_surface`) and `position` legally allow 0 or more datums.
_GDT_STRICT_FORM_KINDS: frozenset[str] = frozenset({"flatness", "straightness", "roundness", "cylindricity"})
_GDT_FORM_KINDS: frozenset[str] = frozenset(
    {"flatness", "straightness", "roundness", "cylindricity", "profile_line", "profile_surface"}
)
_GDT_DATUM_REQUIRED_KINDS: frozenset[str] = frozenset(
    {"perpendicularity", "parallelism", "angularity", "coaxiality", "concentricity", "symmetry", "runout", "total_runout"}
)

_MTEXT_STACK_RE = re.compile(r"\\S([^;^/#]+)[\^/#]([^;]+);")
_MTEXT_FGDT_RE = re.compile(
    r"\{(?:\\[A-Za-z0-9]+[^;]*;)*\\Fgdt[^;]*;(?:\\[A-Za-z0-9]+[^;]*;)*([A-Za-z])\}",
    re.IGNORECASE,
)
_MTEXT_STRIP_RE = re.compile(r"\\[A-Za-z][^;]*;|[{}]|\\P")

_ASM_FIT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-:：/])(?:%%[cC]|[⌀∅ΦφØø])?\s*(\d+(?:\.\d+)?)\s*"
    r"([A-Za-z]{1,2}(?:01|\d{1,2}))\s*/\s*([A-Za-z]{1,2}(?:01|\d{1,2}))(?![A-Za-z0-9²³⁰¹⁴⁵⁶⁷⁸⁹])"
)

_PART_ZONE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.\-:：/])(?:(?:\d+\s*[xX×\-]\s*)?(?:%%[cC]|[⌀∅ΦφØø])\s*(\d+(?:\.\d+)?)|(?<![MmRr])(\d+(?:\.\d+)?))([ \t]*)"
    r"([A-Za-z]{1,2}(?:01|\d{1,2}))(?![A-Za-z0-9/²³⁰¹⁴⁵⁶⁷⁸⁹])"
    r"(?:\s*\(\s*([^)]+?)\s*\))?"
)

_SHEET_SIZE_TOKENS: frozenset[str] = frozenset({"A0", "A1", "A2", "A3", "A4", "A5"})
_SI_EXP_UNIT_TOKENS: frozenset[str] = frozenset({"m2", "m3", "s2"})
_CIVIL_CONTEXT_KEYWORDS: tuple[str, ...] = (
    "面积",
    "建筑",
    "占地",
    "绿化",
    "池容",
    "容积",
    "体积",
    "库容",
    "流量",
    "水量",
    "风量",
    "比例",
    "scale",
    "图幅",
    "图纸",
    "混凝土",
    "砼",
    "标号",
    "强度等级",
    "抗渗",
    "抗冻",
    "垫层",
    "标高",
    "桩",
    "里程",
    "坡度",
    "跨径",
    "荷载",
)
_CONCRETE_OR_CIVIL_GRADE_RE = re.compile(r"^(?:C(?:10|15|20|25|30|35|40|45|50|55|60|65|70|75|80)|P(?:6|8|10|12)|F(?:50|100|150|200|250|300))$")

_TITLEBLOCK_SKIP_TAGS: frozenset[str] = frozenset(
    {"ORG_NAME", "PROJECT_NAME", "DRAWING_TITLE", "DRAWING_NO", "SCALE", "MATERIAL", "DESIGNER", "CHECKER", "APPROVER", "DATE"}
)


def _normalize_cad_text(raw: str) -> str:
    if not raw:
        return ""

    def _sub_fgdt(m: re.Match[str]) -> str:
        ch = m.group(1).lower()
        if ch in _FGDT_MAP:
            return f"[{_FGDT_MAP[ch]}|"
        return _FGDT_MODIFIER_MAP.get(ch, "")

    s = _MTEXT_FGDT_RE.sub(_sub_fgdt, raw)
    s = _MTEXT_STACK_RE.sub(lambda m: f"({m.group(1).strip()}/{m.group(2).strip()})", s)
    s = (
        s.replace("%%c", "⌀")
        .replace("%%C", "⌀")
        .replace("%%p", "±")
        .replace("%%P", "±")
        .replace("%%d", "°")
        .replace("%%D", "°")
        .replace("%%v", "|")
        .replace("%%V", "|")
        .replace("\\P", " ")
    )
    s = _MTEXT_STRIP_RE.sub("", s)
    s = re.sub(r"\|{2,}", "|", s)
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
        "roundness", "circularity", "cylindricity", "profile_line", "profile_surface",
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
        "线轮廓度": "profile_line",
        "面轮廓度": "profile_surface",
    }
    return zh_map.get(s)


def _infer_vector_gdt_symbol_in_cell(
    cx0: float,
    cy0: float,
    cx1: float,
    cy1: float,
    vec_prims: Sequence[tuple[str, float, float, float, float, dict[str, Any]]],
) -> str | None:
    """Infer ISO 1101 / GB/T 1182 geometric characteristic from vector primitives inside compartment 1."""
    cell_w = cx1 - cx0
    cell_h = cy1 - cy0
    circles: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    closed_polys: list[dict[str, Any]] = []
    open_polys: list[dict[str, Any]] = []

    for kind, px0, py0, px1, py1, meta in vec_prims:
        pw = px1 - px0
        ph = py1 - py0
        if pw > cell_w * 0.96 and ph > cell_h * 0.96:
            continue  # outer frame box itself
        if not (cx0 - 0.3 <= px0 and px1 <= cx1 + 0.3 and cy0 - 0.3 <= py0 and py1 <= cy1 + 0.3):
            continue
        if kind == "LINE":
            if pw <= 0.2 and ph >= cell_h * 0.82 and (abs(px0 - cx0) <= 0.35 or abs(px1 - cx1) <= 0.35):
                continue  # compartment border / divider
            lines.append(meta)
        elif kind == "CIRCLE":
            circles.append(meta)
        elif kind == "ARC":
            arcs.append(meta)
        elif kind == "LWPOLYLINE":
            if meta.get("closed"):
                closed_polys.append(meta)
            else:
                open_polys.append(meta)

    if len(circles) >= 2:
        return "coaxiality"
    if len(circles) == 1:
        horiz = [ln for ln in lines if abs(ln["ey"] - ln["sy"]) <= 0.25 and abs(ln["ex"] - ln["sx"]) >= 0.8]
        vert = [ln for ln in lines if abs(ln["ex"] - ln["sx"]) <= 0.25 and abs(ln["ey"] - ln["sy"]) >= 0.8]
        slanted = [ln for ln in lines if abs(ln["ex"] - ln["sx"]) > 0.35 and abs(ln["ey"] - ln["sy"]) > 0.35]
        if horiz and vert:
            return "position"
        if len(slanted) >= 2:
            return "cylindricity"
        if not lines and not closed_polys and not open_polys and not arcs:
            return "roundness"
        return "position"
    if arcs:
        horiz = [ln for ln in lines if abs(ln["ey"] - ln["sy"]) <= 0.25 and abs(ln["ex"] - ln["sx"]) >= 0.8]
        return "profile_surface" if (horiz or closed_polys) else "profile_line"
    if closed_polys:
        return "flatness"
    if lines or open_polys:
        horiz = [ln for ln in lines if abs(ln["ey"] - ln["sy"]) <= 0.25 and abs(ln["ex"] - ln["sx"]) >= 0.8]
        vert = [ln for ln in lines if abs(ln["ex"] - ln["sx"]) <= 0.25 and abs(ln["ey"] - ln["sy"]) >= 0.8]
        slanted = [ln for ln in lines if abs(ln["ex"] - ln["sx"]) > 0.3 and abs(ln["ey"] - ln["sy"]) > 0.3]
        if len(lines) == 1 and len(horiz) == 1 and not open_polys:
            return "straightness"
        if len(horiz) >= 3 and not vert and not slanted:
            return "symmetry"
        if len(horiz) == 1 and len(vert) == 1 and not open_polys:
            return "perpendicularity"
        if open_polys and slanted:
            return "total_runout" if len(slanted) >= 2 else "runout"
        if len(slanted) == 2 and not horiz and not vert:
            return "parallelism"
        if len(horiz) == 1 and len(slanted) == 1:
            return "angularity"
        if len(lines) == 4:
            return "flatness"
    return None


def _parse_bracket_deviations_mm(bracket_str: str) -> tuple[float, float] | None:
    b = (
        bracket_str.strip()
        .replace(" ", "")
        .replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\uff0d", "-")
    )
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
    vec_prims: list[tuple[str, float, float, float, float, dict[str, Any]]] = []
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
        tol_cell = cleaned_cells[1].replace("\u2212", "-").replace("\u2013", "-").replace("\uff0d", "-")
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
            if pts:
                xs = [p[0] * unit_scale_mm for p in pts]
                ys = [p[1] * unit_scale_mm for p in pts]
                bw, bh = max(xs) - min(xs), max(ys) - min(ys)
                if is_closed and len(pts) >= 4 and 2.5 <= bh <= 20.0 and 2.5 <= bw <= 160.0:
                    closed_boxes.append((owner_handle, min(xs), min(ys), max(xs), max(ys), in_block))
                if bw <= 16.0 and bh <= 16.0:
                    has_bulge = any(abs(float(b)) > 1e-5 for _, _, b in ent.get_points("xyb"))
                    if has_bulge:
                        try:
                            for sub_v in ent.virtual_entities():
                                _collect_entity(sub_v, owner_handle, in_block=in_block, depth=depth, ancestors=ancestors)
                        except Exception:
                            pass
                    else:
                        vec_prims.append(("LWPOLYLINE", min(xs), min(ys), max(xs), max(ys), {"closed": is_closed}))
        elif dt == "LINE":
            sx, sy = float(ent.dxf.start.x) * unit_scale_mm, float(ent.dxf.start.y) * unit_scale_mm
            ex, ey = float(ent.dxf.end.x) * unit_scale_mm, float(ent.dxf.end.y) * unit_scale_mm
            if abs(sx - ex) <= 0.15 and 2.5 <= abs(ey - sy) <= 20.0:
                vert_lines.append((0.5 * (sx + ex), min(sy, ey), max(sy, ey)))
            if abs(ex - sx) <= 16.0 and abs(ey - sy) <= 16.0:
                vec_prims.append(("LINE", min(sx, ex), min(sy, ey), max(sx, ex), max(sy, ey), {"sx": sx, "sy": sy, "ex": ex, "ey": ey}))
        elif dt == "CIRCLE":
            r_mm = float(ent.dxf.radius) * unit_scale_mm
            if 0.2 <= r_mm <= 9.0:
                wc = ent.ocs().to_wcs(ent.dxf.center)
                cx_m, cy_m = float(wc.x) * unit_scale_mm, float(wc.y) * unit_scale_mm
                vec_prims.append(("CIRCLE", cx_m - r_mm, cy_m - r_mm, cx_m + r_mm, cy_m + r_mm, {"r": r_mm}))
        elif dt == "ARC":
            r_mm = float(ent.dxf.radius) * unit_scale_mm
            if 0.2 <= r_mm <= 9.0:
                wc = ent.ocs().to_wcs(ent.dxf.center)
                cx_m, cy_m = float(wc.x) * unit_scale_mm, float(wc.y) * unit_scale_mm
                vec_prims.append(("ARC", cx_m - r_mm, cy_m - r_mm, cx_m + r_mm, cy_m + r_mm, {"r": r_mm}))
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
        mapped = _MTEXT_FGDT_RE.sub(
            lambda m: _FGDT_MAP.get(m.group(1).lower()) or _FGDT_MODIFIER_MAP.get(m.group(1).lower(), ""),
            raw_tol,
        )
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
            sym_c0 = _classify_gdt_symbol(comp_texts[0])
            if sym_c0 is None and comp_texts[0] == "":
                sym_c0 = _infer_vector_gdt_symbol_in_cell(edges_x[0], by0, edges_x[1], by1, vec_prims)
            if sym_c0 is not None and len(comp_texts) >= 2 and re.search(r"\d", comp_texts[1]):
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
            sep_ws = pm.group(3) or ""
            zone_s = pm.group(4)
            bracket_s = pm.group(5)
            let_part = re.sub(r"01|\d+", "", zone_s).lower()
            if let_part not in _VALID_ZONE_LETTERS:
                continue
            has_dia_sym = pm.group(1) is not None
            if not has_dia_sym and bracket_s is None:
                if pm.start() > 0 and txt[pm.start() - 1] in "/-×xX:：":
                    continue
                if zone_s in _SI_EXP_UNIT_TOKENS or zone_s.upper() in _SHEET_SIZE_TOKENS:
                    continue
                if _CONCRETE_OR_CIVIL_GRADE_RE.match(zone_s):
                    continue
                prefix_ctx = txt[: pm.start()].lower()
                if any(kw in prefix_ctx for kw in _CIVIL_CONTEXT_KEYWORDS):
                    continue
                if sep_ws:
                    grade_digits = re.sub(r"^[A-Za-z]+", "", zone_s)
                    grade_num = -1 if grade_digits == "01" else int(grade_digits)
                    if grade_num not in _IT_TABLE_UM or any(kw in txt.lower() for kw in _CIVIL_CONTEXT_KEYWORDS):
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
        if char in _GDT_STRICT_FORM_KINDS and refs:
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

    if target_min_mm is not None and not math.isfinite(float(target_min_mm)):
        raise ValueError(f"target_min_mm must be finite, got {target_min_mm!r}")
    if target_max_mm is not None and not math.isfinite(float(target_max_mm)):
        raise ValueError(f"target_max_mm must be finite, got {target_max_mm!r}")

    mean_gap = 0.0
    wc_half_sum = 0.0
    rss_var_sum = 0.0
    has_nonpositive_cpk = False
    breakdown: list[dict[str, Any]] = []

    for idx, item in enumerate(chain):
        name = str(item.get("name", f"dim_{idx + 1}"))
        nom = float(item["nominal_mm"])
        sign = float(item.get("direction", 1.0))
        if not (math.isfinite(nom) and math.isfinite(sign)):
            raise ValueError(f"contributor {name!r} nominal_mm and direction must be finite")
        if abs(sign) < 1e-6:
            raise ValueError(f"contributor {name!r} direction cannot be 0")
        if "plus_minus_mm" in item and item["plus_minus_mm"] is not None:
            raw_pm = float(item["plus_minus_mm"])
            if not math.isfinite(raw_pm):
                raise ValueError(f"contributor {name!r} plus_minus_mm must be finite, got {raw_pm!r}")
            pm = abs(raw_pm)
            up, lo = +pm, -pm
        else:
            up = float(item.get("upper_dev_mm", 0.0))
            lo = float(item.get("lower_dev_mm", 0.0))
            if not (math.isfinite(up) and math.isfinite(lo)):
                raise ValueError(f"contributor {name!r} upper_dev_mm/lower_dev_mm must be finite")
        if up < lo:
            raise ValueError(f"contributor {name!r} has upper_dev_mm ({up}) < lower_dev_mm ({lo})")
        raw_cpk = float(item.get("cpk", 1.0))
        if not math.isfinite(raw_cpk):
            raise ValueError(f"contributor {name!r} cpk must be finite, got {raw_cpk!r}")
        mid_shift = 0.5 * (up + lo)
        half_tol = 0.5 * (up - lo)
        eff_mean = sign * (nom + mid_shift)
        eff_half = abs(sign) * half_tol
        if raw_cpk <= 0.0:
            has_nonpositive_cpk = True
            sigma_3 = eff_half * (2.0 + abs(raw_cpk)) if eff_half > 0.0 else (1.0 + abs(raw_cpk))
        else:
            sigma_3 = eff_half / raw_cpk  # 3-sigma spread scaled by true Cpk

        mean_gap += eff_mean
        wc_half_sum += eff_half
        rss_var_sum += sigma_3**2
        breakdown.append(
            {
                "name": name,
                "nominal_mm": nom,
                "direction": sign,
                "cpk": round(raw_cpk, 5),
                "mean_contribution_mm": round(eff_mean, 5),
                "half_tolerance_mm": round(eff_half, 5),
                "var_term": sigma_3**2,
            }
        )

    rss_half = math.sqrt(rss_var_sum)
    for b in breakdown:
        vt = float(b.pop("var_term"))
        pct = (100.0 * vt / rss_var_sum) if rss_var_sum > 1e-12 else 0.0
        b["variance_share_pct"] = round(pct, 2)
    breakdown.sort(key=lambda r: r["variance_share_pct"], reverse=True)

    wc_min, wc_max = mean_gap - wc_half_sum, mean_gap + wc_half_sum
    rss_min, rss_max = mean_gap - rss_half, mean_gap + rss_half

    wc_ok = True
    rss_ok = not has_nonpositive_cpk
    if target_min_mm is not None:
        wc_ok = wc_ok and (wc_min >= target_min_mm - 1e-7)
        rss_ok = rss_ok and (rss_min >= target_min_mm - 1e-7)
    if target_max_mm is not None:
        wc_ok = wc_ok and (wc_max <= target_max_mm + 1e-7)
        rss_ok = rss_ok and (rss_max <= target_max_mm + 1e-7)

    return {
        "status": "passed" if (wc_ok and rss_ok) else ("statistical_only" if rss_ok else "failed"),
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
_NON_GLOBAL_SCALE_CONTEXT_RE = re.compile(
    r"锥度|斜度|坡度|局部|放大|剖视|剖面|断面|向视|斜视|辅助|旋转|展开"
    r"|(?<![A-Za-z0-9])(?:[A-Z]\s*向|[主俯左右仰后]视图)"
    r"|(?<![A-Za-z0-9-])([A-Z])\s*-\s*\1(?![A-Za-z0-9-])"
    r"|\b(?:taper|slope|detail|section|auxiliary)\b",
    re.IGNORECASE,
)
_TITLE_SCALE_LAYERS: frozenset[str] = frozenset(
    {"TITLE", "TITLEBLOCK", "TITLE_BLOCK", "TB", "FRAME", "BORDER", "TK", "标题栏", "图签"}
)


def _is_title_scale_layer(lay_u: str) -> bool:
    if lay_u in _TITLE_SCALE_LAYERS:
        return True
    return any(kw in lay_u for kw in ("TITLE", "FRAME", "BORDER", "标题", "图签"))


def _detect_dxf_view_scale(doc: ezdxf.document.Drawing) -> float:
    """Detect paper-space drawing scale (`1:5 -> 0.2`, `2:1 -> 2.0`) from DXF titleblock text or `$DIMLFAC`."""
    msp = doc.modelspace()
    title_inline_scales: list[float] = []
    general_inline_scales: list[float] = []
    scale_headers: list[tuple[float, float, str]] = []
    ratio_cells: list[tuple[float, float, str, float]] = []

    def _record_text(txt: str, layer_name: str, px: float, py: float, *, in_title_block: bool = False) -> None:
        raw_full = txt.strip()
        if not raw_full:
            return
        lay_u = layer_name.strip().upper()
        is_tb = in_title_block or _is_title_scale_layer(lay_u)
        sub_lines = [ln.strip() for ln in raw_full.splitlines() if ln.strip()] or [raw_full]
        for s in sub_lines:
            if _NON_GLOBAL_SCALE_CONTEXT_RE.search(s):
                continue
            m_in = _SCALE_INLINE_RE.search(s)
            if m_in:
                parsed_in = _parse_view_scale_factor(m_in.group(1))
                if parsed_in is not None:
                    if is_tb:
                        title_inline_scales.append(parsed_in)
                    else:
                        general_inline_scales.append(parsed_in)
                continue
            if s.upper() in {"比例", "SCALE"}:
                scale_headers.append((px, py, lay_u))
                continue
            m_cell = _SCALE_CELL_RE.match(s)
            if m_cell:
                parsed_c = _parse_view_scale_factor(m_cell.group(1))
                if parsed_c is not None:
                    ratio_cells.append((px, py, lay_u, parsed_c))

    def _ent_xy(ent: Any) -> tuple[float, float]:
        try:
            ins = ent.dxf.insert
            return float(ins.x), float(ins.y)
        except Exception:
            return 0.0, 0.0

    for ent in msp:
        if not ent.is_alive:
            continue
        dt = ent.dxftype()
        lay_e = str(ent.dxf.get("layer", "0") or "0")
        if dt == "TEXT":
            ex, ey = _ent_xy(ent)
            _record_text(str(ent.dxf.get("text", "") or ""), lay_e, ex, ey)
        elif dt == "MTEXT":
            ex, ey = _ent_xy(ent)
            _record_text(ent.plain_text(), lay_e, ex, ey)
        elif dt == "INSERT":
            bname = str(ent.dxf.get("name", "") or "")
            b_upper = bname.upper()
            is_tb_ins = any(kw in b_upper for kw in ("TITLE", "TB", "标题", "图签", "FRAME"))
            for att in getattr(ent, "attribs", ()):
                tag_u = str(att.dxf.get("tag", "") or "").strip().upper()
                att_txt = str(att.dxf.get("text", "") or "").strip()
                if tag_u in {"SCALE", "比例", "BL"} and not _NON_GLOBAL_SCALE_CONTEXT_RE.search(att_txt):
                    direct_sc = _parse_view_scale_factor(att_txt)
                    if direct_sc is not None:
                        return direct_sc
                ax, ay = _ent_xy(att)
                _record_text(att_txt, str(att.dxf.get("layer", lay_e) or lay_e), ax, ay, in_title_block=is_tb_ins)
            if bname and bname in doc.blocks and not bname.startswith("*D"):
                ix, iy = _ent_xy(ent)
                for bent in doc.blocks.get(bname):
                    b_lay = str(bent.dxf.get("layer", lay_e) or lay_e)
                    bx, by = _ent_xy(bent)
                    if bent.dxftype() == "TEXT":
                        _record_text(str(bent.dxf.get("text", "") or ""), b_lay, ix + bx, iy + by, in_title_block=is_tb_ins)
                    elif bent.dxftype() == "MTEXT":
                        _record_text(bent.plain_text(), b_lay, ix + bx, iy + by, in_title_block=is_tb_ins)

    if title_inline_scales:
        return title_inline_scales[0]

    if scale_headers and ratio_cells:
        best_pair: tuple[float, float] | None = None
        for hx, hy, hlay in scale_headers:
            for rx, ry, rlay, rval in ratio_cells:
                if rlay == "DIM" and hlay != "DIM":
                    continue
                dx = rx - hx
                dy = abs(ry - hy)
                if -8.0 <= dx <= 90.0 and dy <= 24.0:
                    score = math.hypot(max(0.0, dx), dy * 2.5) + (0.0 if rlay == hlay else 15.0)
                    if best_pair is None or score < best_pair[0]:
                        best_pair = (score, rval)
        if best_pair is not None:
            return best_pair[1]
        non_dim_cells = [rval for _rx, _ry, rlay, rval in ratio_cells if rlay != "DIM"]
        if non_dim_cells:
            return non_dim_cells[0]

    if general_inline_scales:
        return general_inline_scales[0]

    title_cells = [rval for _rx, _ry, rlay, rval in ratio_cells if _is_title_scale_layer(rlay)]
    if len(title_cells) == 1:
        return title_cells[0]
    non_dim_only = [rval for _rx, _ry, rlay, rval in ratio_cells if rlay not in {"DIM", "DIMS", "TEXT"}]
    if len(non_dim_only) == 1:
        return non_dim_only[0]

    try:
        dimlfac = float(doc.header.get("$DIMLFAC", 1.0))
        if math.isfinite(dimlfac) and dimlfac > 0.0 and not math.isclose(dimlfac, 1.0, rel_tol=1e-4):
            return 1.0 / dimlfac
    except Exception:
        pass
    return 1.0


_STEP_EXEMPT_LAYER_KEYWORDS: tuple[str, ...] = (
    "HIDDEN",
    "DASH",
    "THIN",
    "CBORE",
    "COUNTERBORE",
    "COUNTERSINK",
    "CSINK",
    "CHAMFER",
    "SPOTFACE",
    "STEP",
    "沉孔",
    "锪",
    "倒角",
    "细实线",
    "虚线",
)

# Oval record: (handle, cx_mm, cy_mm, r_major_mm, r_minor_mm, theta_rad, layer_name)
_OvalRecord = tuple[str, float, float, float, float, float, str]
_EdgeMM = tuple[float, float, float, float]


def _extract_dfm_geometry_wcs_mm(
    doc: ezdxf.document.Drawing,
    *,
    unit_scale_mm: float,
    default_view_scale: float = 1.0,
    view_by_handle: Mapping[str, tuple[str, float]] | None = None,
    max_block_depth: int = 4,
    curved_out: dict[str, list[tuple[float, float, float, float]]] | None = None,
) -> dict[
    str,
    tuple[
        list[_OvalRecord],
        list[tuple[float, float, float, float]],
        list[tuple[float, float, float, float]],
    ],
]:
    """Extract WCS-transformed, inverse-view-scaled physical-mm circles/ellipses and boundary segments grouped by view."""
    msp = doc.modelspace()
    groups: dict[
        str,
        tuple[
            list[_OvalRecord],
            list[tuple[float, float, float, float]],
            list[tuple[float, float, float, float]],
        ],
    ] = {}

    curved_segs_by_view = curved_out if curved_out is not None else {}

    def _group_lists(
        vname: str,
    ) -> tuple[
        list[_OvalRecord],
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

        ovals, closed_segs, all_segs = _group_lists(vname)
        dt = ent.dxftype()
        if dt == "CIRCLE":
            r_raw = float(ent.dxf.radius)
            if r_raw <= 1e-9 or not math.isfinite(r_raw):
                return
            w_center = ent.ocs().to_wcs(ent.dxf.center)
            r_mm = r_raw * phys_scale
            ovals.append(
                (
                    owner_handle,
                    float(w_center.x) * phys_scale,
                    float(w_center.y) * phys_scale,
                    r_mm,
                    r_mm,
                    0.0,
                    eff_lay,
                )
            )
        elif dt == "ELLIPSE":
            # Handles both native ELLIPSE entities AND CIRCLE/ARC inside non-uniformly scaled INSERT blocks (`xscale != yscale`)!
            mx = float(ent.dxf.major_axis.x) * phys_scale
            my = float(ent.dxf.major_axis.y) * phys_scale
            a_raw = math.hypot(mx, my)
            ratio = abs(float(ent.dxf.get("ratio", 1.0) or 1.0))
            b_raw = a_raw * ratio
            if a_raw <= 1e-9 or b_raw <= 1e-9 or not (math.isfinite(a_raw) and math.isfinite(b_raw)):
                return
            cx_mm = float(ent.dxf.center.x) * phys_scale
            cy_mm = float(ent.dxf.center.y) * phys_scale
            theta = math.atan2(my, mx)
            sp = float(ent.dxf.get("start_param", 0.0) or 0.0)
            ep = float(ent.dxf.get("end_param", math.tau) or math.tau)
            ext_z = float(getattr(ent.dxf, "extrusion", (0.0, 0.0, 1.0))[2]) if ent.dxf.hasattr("extrusion") else 1.0
            minor_sign = -1.0 if ext_z < 0.0 else 1.0
            raw_span = abs(ep - sp)
            if raw_span <= 1e-4 or raw_span >= math.tau - 1e-3:
                if a_raw >= b_raw:
                    ovals.append((owner_handle, cx_mm, cy_mm, a_raw, b_raw, theta, eff_lay))
                else:
                    ovals.append((owner_handle, cx_mm, cy_mm, b_raw, a_raw, theta + 0.5 * math.pi, eff_lay))
            else:
                psweep = (ep - sp) % math.tau
                if psweep <= 1e-4:
                    psweep = math.tau
                n_steps = max(32, int(math.ceil(math.degrees(psweep) / 5.0)))
                ct, st = math.cos(theta), math.sin(theta)
                e_pts: list[tuple[float, float]] = []
                for k in range(n_steps + 1):
                    t_p = sp + psweep * (k / n_steps)
                    lx, ly = a_raw * math.cos(t_p), minor_sign * b_raw * math.sin(t_p)
                    e_pts.append((cx_mm + lx * ct - ly * st, cy_mm + lx * st + ly * ct))
                c_list = curved_segs_by_view.setdefault(vname, [])
                for p0, p1 in zip(e_pts, e_pts[1:]):
                    seg_e = (p0[0], p0[1], p1[0], p1[1])
                    all_segs.append(seg_e)
                    c_list.append(seg_e)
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
                r_mm = r_raw * phys_scale
                ovals.append(
                    (
                        owner_handle,
                        float(w_center.x) * phys_scale,
                        float(w_center.y) * phys_scale,
                        r_mm,
                        r_mm,
                        0.0,
                        eff_lay,
                    )
                )
            else:
                cx_o, cy_o, cz_o = float(ent.dxf.center.x), float(ent.dxf.center.y), float(ent.dxf.center.z)
                n_steps = max(24, int(math.ceil(sweep / 5.0)))
                arc_pts: list[tuple[float, float]] = []
                for k in range(n_steps + 1):
                    ang = math.radians(sa + sweep * (k / n_steps))
                    wp = ocs.to_wcs((cx_o + r_raw * math.cos(ang), cy_o + r_raw * math.sin(ang), cz_o))
                    arc_pts.append((float(wp.x) * phys_scale, float(wp.y) * phys_scale))
                c_list_a = curved_segs_by_view.setdefault(vname, [])
                for p0, p1 in zip(arc_pts, arc_pts[1:]):
                    seg_a = (p0[0], p0[1], p1[0], p1[1])
                    all_segs.append(seg_a)
                    c_list_a.append(seg_a)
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
                    added = all_segs[before_len:]
                    if added and (
                        is_closed
                        or math.hypot(added[0][0] - added[-1][2], added[0][1] - added[-1][3]) <= 0.05
                    ):
                        closed_segs.extend(added)
                    return
                except Exception:
                    pass
            pts_w = _wcs_lwpolyline_points(ent)
            pts = [(px * phys_scale, py * phys_scale) for px, py in pts_w]
            geom_closed = len(pts) >= 4 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 0.05
            new_segs: list[tuple[float, float, float, float]] = []
            for a, b in zip(pts, pts[1:]):
                if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-6:
                    new_segs.append((a[0], a[1], b[0], b[1]))
            if is_closed and not geom_closed and len(pts) >= 3:
                if math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) > 1e-6:
                    new_segs.append((pts[-1][0], pts[-1][1], pts[0][0], pts[0][1]))
            all_segs.extend(new_segs)
            if is_closed or geom_closed:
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
    *,
    keyway_arcs: dict[str, list[_EdgeMM]] | None = None,
) -> dict[
    str,
    tuple[
        list[_OvalRecord],
        list[tuple[float, float, float, float]],
        list[tuple[float, float, float, float]],
    ],
]:
    """Extract unscaled physical-mm circles/ellipses & boundary segments directly from a `DrawingSpec` dictionary."""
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
            list[_OvalRecord],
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
        ovals, closed_segs, all_segs = groups[vname]
        kind = str(ent.get("kind", "") or "")
        hid = f"E{idx}"
        if kind == "circle" or (kind == "circular" and float(ent.get("sweep", 360.0)) >= 359.9):
            ctr = ent.get("center") or (0.0, 0.0)
            r = float(ent.get("radius") or 0.0)
            if r > 1e-9:
                ovals.append((hid, float(ctr[0]), float(ctr[1]), r, r, 0.0, lay))
        elif kind == "circular" and keyway_arcs is not None:
            # Two half-sweep chords preserve the endpoints and angular span of a
            # major arc for matching. They are not straight edges for DFM distances.
            try:
                cx, cy = map(float, ent["center"])
                r = float(ent["radius"])
                start = math.radians(float(ent["start_angle"]))
                sweep = math.radians(float(ent["sweep"]))
            except (KeyError, TypeError, ValueError):
                continue
            if not math.isfinite(start) or not 0 < sweep < math.tau or not r > 0:
                continue
            pts = [
                (cx + r * math.cos(t), cy + r * math.sin(t))
                for t in (start, start + sweep / 2, start + sweep)
            ]
            keyway_arcs.setdefault(vname, []).extend((*a, *b) for a, b in zip(pts, pts[1:]))
        elif kind == "ellipse":
            ctr = ent.get("center") or (0.0, 0.0)
            maj = ent.get("major_axis")
            if isinstance(maj, Sequence) and len(maj) >= 2:
                mx, my = float(maj[0]), float(maj[1])
                a_v = math.hypot(mx, my)
                b_v = a_v * abs(float(ent.get("ratio", 1.0) or 1.0))
                th_v = math.atan2(my, mx)
            else:
                a_v = float(ent.get("rx") or ent.get("semi_major") or 0.0)
                b_v = float(ent.get("ry") or ent.get("semi_minor") or a_v)
                th_v = math.radians(float(ent.get("rotation", 0.0) or 0.0))
            if a_v > 1e-9 and b_v > 1e-9:
                if a_v >= b_v:
                    ovals.append((hid, float(ctr[0]), float(ctr[1]), a_v, b_v, th_v, lay))
                else:
                    ovals.append((hid, float(ctr[0]), float(ctr[1]), b_v, a_v, th_v + 0.5 * math.pi, lay))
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


def _point_in_closed_segments(px: float, py: float, closed_segments: Sequence[tuple[float, float, float, float]]) -> bool:
    if len(closed_segments) < 3:
        return False
    inside = False
    for x1, y1, x2, y2 in closed_segments:
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_int:
                inside = not inside
    return inside


def _pt_to_poly_min_dist(px: float, py: float, poly_pts: Sequence[tuple[float, float]]) -> float:
    best = float("inf")
    n = len(poly_pts)
    for k in range(n):
        x1, y1 = poly_pts[k]
        x2, y2 = poly_pts[(k + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        l2 = dx * dx + dy * dy
        if l2 < 1e-12:
            d = math.hypot(px - x1, py - y1)
        else:
            t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
            d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
        if d < best:
            best = d
    return best


def _point_to_ellipse_signed_clearance(
    px: float,
    py: float,
    cx: float,
    cy: float,
    a: float,
    b: float,
    theta: float,
) -> float:
    """Exact signed normal distance from `(px, py)` to ellipse `(cx, cy, a >= b, theta)` (`+` inside, `-` outside)."""
    dx, dy = px - cx, py - cy
    if abs(a - b) <= 1e-6:
        return a - math.hypot(dx, dy)
    ct, st = math.cos(theta), math.sin(theta)
    lx = abs(dx * ct + dy * st)
    ly = abs(-dx * st + dy * ct)
    a_maj = max(a, b)
    b_min = min(a, b)
    if a < b:
        lx, ly = ly, lx
    r2_norm = (lx / a_maj) ** 2 + (ly / b_min) ** 2
    if abs(r2_norm - 1.0) <= 1e-12:
        return 0.0
    if ly <= 1e-12:
        c2 = a_maj * a_maj - b_min * b_min
        if lx * a_maj < c2:
            u = (a_maj * lx) / c2
            ex = a_maj * u
            ey = b_min * math.sqrt(max(0.0, 1.0 - u * u))
            dist = math.hypot(lx - ex, ey)
        else:
            dist = abs(a_maj - lx)
    elif lx <= 1e-12:
        dist = abs(b_min - ly)
    else:
        lo = -b_min * b_min + b_min * ly
        hi = -b_min * b_min + math.hypot(a_maj * lx, b_min * ly)
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            g = (a_maj * lx / (mid + a_maj * a_maj)) ** 2 + (b_min * ly / (mid + b_min * b_min)) ** 2 - 1.0
            if g > 0.0:
                lo = mid
            else:
                hi = mid
        s_root = 0.5 * (lo + hi)
        ex = a_maj * a_maj * lx / (s_root + a_maj * a_maj)
        ey = b_min * b_min * ly / (s_root + b_min * b_min)
        dist = math.hypot(lx - ex, ly - ey)
    return dist if r2_norm < 1.0 else -dist


def _oval_pair_wall_mm(o1: _OvalRecord, o2: _OvalRecord) -> tuple[str, float]:
    """Compute exact `(relation, net_wall_mm)` between two ovals where at least one is an ellipse."""
    _, x1, y1, a1, b1, th1, _ = o1
    _, x2, y2, a2, b2, th2, _ = o2
    is_circ_1 = abs(a1 - b1) <= 1e-4
    is_circ_2 = abs(a2 - b2) <= 1e-4
    if is_circ_1 and not is_circ_2 and a1 < b2:
        clr = _point_to_ellipse_signed_clearance(x1, y1, x2, y2, a2, b2, th2)
        if clr > a1 + 1e-5:
            return "nested", clr - a1
        if clr > -a1 + 1e-5:
            return "breach", clr - a1
        return "external", (-clr) - a1
    if is_circ_2 and not is_circ_1 and a2 < b1:
        clr = _point_to_ellipse_signed_clearance(x2, y2, x1, y1, a1, b1, th1)
        if clr > a2 + 1e-5:
            return "nested", clr - a2
        if clr > -a2 + 1e-5:
            return "breach", clr - a2
        return "external", (-clr) - a2

    c1, s1 = math.cos(th1), math.sin(th1)
    c2, s2 = math.cos(th2), math.sin(th2)
    n_samples = 180
    ang = np.linspace(0.0, math.tau, n_samples, endpoint=False, dtype=np.float64)
    ca = np.cos(ang)
    sa = np.sin(ang)
    p1x = x1 + a1 * ca * c1 - b1 * sa * s1
    p1y = y1 + a1 * ca * s1 + b1 * sa * c1
    p2x = x2 + a2 * ca * c2 - b2 * sa * s2
    p2y = y2 + a2 * ca * s2 + b2 * sa * c2

    dx12, dy12 = p1x - x2, p1y - y2
    r2_1_in_2 = ((dx12 * c2 + dy12 * s2) / a2) ** 2 + ((-dx12 * s2 + dy12 * c2) / b2) ** 2
    dx21, dy21 = p2x - x1, p2y - y1
    r2_2_in_1 = ((dx21 * c1 + dy21 * s1) / a1) ** 2 + ((-dx21 * s1 + dy21 * c1) / b1) ** 2

    def _pts_to_poly_d2(qx: np.ndarray, qy: np.ndarray, vx: np.ndarray, vy: np.ndarray) -> np.ndarray:
        vx_n = np.roll(vx, -1)
        vy_n = np.roll(vy, -1)
        sdx = vx_n - vx
        sdy = vy_n - vy
        l2 = np.maximum(sdx * sdx + sdy * sdy, 1e-12)
        ddx = qx[:, None] - vx[None, :]
        ddy = qy[:, None] - vy[None, :]
        tp = np.clip((ddx * sdx[None, :] + ddy * sdy[None, :]) / l2[None, :], 0.0, 1.0)
        rx_d = ddx - tp * sdx[None, :]
        ry_d = ddy - tp * sdy[None, :]
        return np.min(rx_d * rx_d + ry_d * ry_d, axis=1)

    d2_12 = _pts_to_poly_d2(p1x, p1y, p2x, p2y)
    d2_21 = _pts_to_poly_d2(p2x, p2y, p1x, p1y)
    min_d = float(math.sqrt(min(float(np.min(d2_12)), float(np.min(d2_21)))))

    if float(np.max(r2_1_in_2)) < 1.0 - 1e-4:
        return "nested", min_d
    if float(np.max(r2_2_in_1)) < 1.0 - 1e-4:
        return "nested", min_d
    if float(np.min(r2_1_in_2)) <= 1.0 + 1e-4 or float(np.min(r2_2_in_1)) <= 1.0 + 1e-4:
        # Curves touch or intersect -> wall breach <= 0!
        c1_in_2 = (((x1 - x2) * c2 + (y1 - y2) * s2) / a2) ** 2 + ((-(x1 - x2) * s2 + (y1 - y2) * c2) / b2) ** 2 < 1.0
        c2_in_1 = (((x2 - x1) * c1 + (y2 - y1) * s1) / a1) ** 2 + ((-(x2 - x1) * s1 + (y2 - y1) * c1) / b1) ** 2 < 1.0
        if c1_in_2:
            m_out = r2_1_in_2 > 1.0
            overshoot = float(math.sqrt(float(np.max(d2_12[m_out])))) if np.any(m_out) else 0.0
        elif c2_in_1:
            m_out = r2_2_in_1 > 1.0
            overshoot = float(math.sqrt(float(np.max(d2_21[m_out])))) if np.any(m_out) else 0.0
        else:
            m_in = r2_1_in_2 < 1.0
            overshoot = float(math.sqrt(float(np.max(d2_12[m_in])))) if np.any(m_in) else 0.0
        return "breach", -overshoot
    return "external", min_d


def _extract_closed_loops_from_segments(
    segments: Sequence[tuple[float, float, float, float]],
    *,
    snap_tol_mm: float = 0.05,
) -> list[tuple[float, float, float, float]]:
    """Recover true union boundary edges from planar segments (epsilon-clustered, T-junction split, internal creases removed)."""
    if len(segments) < 3:
        return []
    tol = max(1e-4, float(snap_tol_mm))
    inv_cell = 1.0 / tol
    nodes: list[tuple[float, float]] = []
    buckets: dict[tuple[int, int], list[int]] = {}

    def _cluster_pt(px: float, py: float) -> int:
        bx, by = int(math.floor(px * inv_cell)), int(math.floor(py * inv_cell))
        for dx_b in (-1, 0, 1):
            for dy_b in (-1, 0, 1):
                for nid in buckets.get((bx + dx_b, by + dy_b), ()):
                    nx, ny = nodes[nid]
                    if math.hypot(px - nx, py - ny) <= tol:
                        return nid
        nid = len(nodes)
        nodes.append((px, py))
        buckets.setdefault((bx, by), []).append(nid)
        return nid

    raw_edges: list[tuple[int, int]] = []
    for x1, y1, x2, y2 in segments:
        u = _cluster_pt(x1, y1)
        v = _cluster_pt(x2, y2)
        if u != v:
            raw_edges.append((u, v))
    if len(raw_edges) < 3:
        return []

    # Split edges at mid-segment T-junction vertices when `len(nodes) <= 600`
    split_edges: set[tuple[int, int]] = set()
    if len(nodes) <= 600:
        nodes_arr = np.asarray(nodes, dtype=np.float64)
        for u, v in raw_edges:
            x1, y1 = nodes[u]
            x2, y2 = nodes[v]
            dx, dy = x2 - x1, y2 - y1
            l2 = dx * dx + dy * dy
            if l2 <= tol * tol:
                continue
            lo_x, hi_x = min(x1, x2) - tol, max(x1, x2) + tol
            lo_y, hi_y = min(y1, y2) - tol, max(y1, y2) + tol
            cand_m = (
                (nodes_arr[:, 0] >= lo_x)
                & (nodes_arr[:, 0] <= hi_x)
                & (nodes_arr[:, 1] >= lo_y)
                & (nodes_arr[:, 1] <= hi_y)
            )
            cand_ids = np.flatnonzero(cand_m)
            splits_t: list[tuple[float, int]] = [(0.0, u), (1.0, v)]
            for wid_np in cand_ids:
                wid = int(wid_np)
                if wid == u or wid == v:
                    continue
                wx, wy = nodes[wid]
                t_p = ((wx - x1) * dx + (wy - y1) * dy) / l2
                if 0.0 < t_p < 1.0:
                    perp = math.hypot(wx - (x1 + t_p * dx), wy - (y1 + t_p * dy))
                    if perp <= tol:
                        splits_t.append((t_p, wid))
            splits_t.sort(key=lambda it: it[0])
            for (_, a_id), (_, b_id) in zip(splits_t, splits_t[1:]):
                if a_id != b_id:
                    split_edges.add((a_id, b_id) if a_id < b_id else (b_id, a_id))
    else:
        for u, v in raw_edges:
            split_edges.add((u, v) if u < v else (v, u))

    # Iterative degree-1 dead-end pruning
    cur_edges = list(split_edges)
    while len(cur_edges) >= 3:
        deg: dict[int, int] = {}
        for u, v in cur_edges:
            deg[u] = deg.get(u, 0) + 1
            deg[v] = deg.get(v, 0) + 1
        nxt_edges = [(u, v) for u, v in cur_edges if deg[u] >= 2 and deg[v] >= 2]
        if len(nxt_edges) == len(cur_edges):
            break
        cur_edges = nxt_edges
    if len(cur_edges) < 3:
        return []

    # Planar minimal-face walking: eliminate internal step creases traversed by two bounded CCW faces
    adj: dict[int, list[int]] = {}
    for u, v in cur_edges:
        adj.setdefault(u, []).append(v)
        adj.setdefault(v, []).append(u)
    for u, nbrs in adj.items():
        ux, uy = nodes[u]
        nbrs.sort(key=lambda w: math.atan2(nodes[w][1] - uy, nodes[w][0] - ux))

    visited_he: set[tuple[int, int]] = set()
    bounded_face_edge_counts: dict[tuple[int, int], int] = {}
    for u, v in cur_edges:
        for he_start in ((u, v), (v, u)):
            if he_start in visited_he:
                continue
            cycle_he: list[tuple[int, int]] = []
            cur_he = he_start
            valid_cycle = False
            for _ in range(len(cur_edges) * 2 + 4):
                if cur_he in visited_he:
                    valid_cycle = cur_he == he_start
                    break
                visited_he.add(cur_he)
                cycle_he.append(cur_he)
                cu, cv = cur_he
                nbrs_v = adj[cv]
                idx_u = nbrs_v.index(cu)
                nxt_w = nbrs_v[(idx_u - 1) % len(nbrs_v)]
                cur_he = (cv, nxt_w)
                if cur_he == he_start:
                    valid_cycle = True
                    break
            if valid_cycle and len(cycle_he) >= 3:
                area2 = 0.0
                for hu, hv in cycle_he:
                    x0, y0 = nodes[hu]
                    x1, y1 = nodes[hv]
                    area2 += x0 * y1 - x1 * y0
                if area2 > 1e-4:
                    for hu, hv in cycle_he:
                        ek = (hu, hv) if hu < hv else (hv, hu)
                        bounded_face_edge_counts[ek] = bounded_face_edge_counts.get(ek, 0) + 1

    if bounded_face_edge_counts:
        return [
            (nodes[u][0], nodes[u][1], nodes[v][0], nodes[v][1])
            for (u, v), cnt in bounded_face_edge_counts.items()
            if cnt % 2 == 1
        ]
    return [(nodes[u][0], nodes[u][1], nodes[v][0], nodes[v][1]) for u, v in cur_edges]


def _gear_keyway_boundaries(
    params: Mapping[str, Any] | None,
    ovals: Sequence[_OvalRecord],
    edges: Sequence[_EdgeMM],
    curved: set[_EdgeMM],
) -> dict[int, tuple[set[_EdgeMM], float | None]]:
    """Match a generated end view in physical mm before reversing the hole-to-edge test.

    A keyed bore is an arc plus three lines, not a complete circle. Its enclosing
    hub (or root on a plain gear) is material outside the slot. Identify just
    these outline/edge pairs, leaving web holes and all other edges in the audit.
    """
    if not params or params.get("part_family") not in ("spur-gear", "gear-section") or not curved:
        return {}
    axis = params.get("section_axis")
    try:
        tip, root, bore = (float(params[name + "_diameter_mm"]) / 2 for name in ("tip", "root", "bore"))
        half = float(params["keyway_width_mm"]) / 2
        depth = float(params["keyway_depth_mm"])
        radii = [tip, root]
        if "hub_diameter_mm" in params or "rim_inner_diameter_mm" in params:
            radii.extend((float(params["rim_inner_diameter_mm"]) / 2, float(params["hub_diameter_mm"]) / 2))
    except (KeyError, TypeError, ValueError):
        return {}
    ordered = [*radii, bore]
    if (
        axis not in ("horizontal", "vertical") or not 0 < half < bore or depth <= 0
        or not all(math.isfinite(v) for v in (*ordered, half, depth))
        or not all(a > b for a, b in zip(ordered, ordered[1:]))
    ):
        return {}

    eps = 1e-4
    chord = math.sqrt(bore * bore - half * half)
    end = bore + depth
    local = ((chord, half), (end, half), (end, -half), (chord, -half))
    for _, cx, cy, a, b, _, _ in ovals:
        if abs(a - tip) > eps or abs(b - tip) > eps:
            continue
        matched = {
            i: radius
            for i, (_, x, y, ra, rb, _, _) in enumerate(ovals)
            for radius in radii
            if math.hypot(x - cx, y - cy) <= eps and abs(ra - radius) <= eps and abs(rb - radius) <= eps
        }
        if set(matched.values()) != set(radii) or len(matched) != len(radii):
            continue
        slot = [(cx - y, cy + x) if axis == "horizontal" else (cx + x, cy + y) for x, y in local]
        lines = {
            edge for edge in edges if edge not in curved
            for start, stop in zip(slot, slot[1:])
            if (math.dist(start, edge[:2]) <= eps and math.dist(stop, edge[2:]) <= eps)
            or (math.dist(stop, edge[:2]) <= eps and math.dist(start, edge[2:]) <= eps)
        }
        if len(lines) != 3:
            continue
        arc = {
            edge for edge in curved
            if abs(math.dist((cx, cy), edge[:2]) - bore) <= eps
            and abs(math.dist((cx, cy), edge[2:]) - bore) <= eps
        }
        if not all(
            any(math.dist(pt, e[:2]) <= eps or math.dist(pt, e[2:]) <= eps for e in arc)
            for pt in (slot[0], slot[-1])
        ):
            continue
        sweep = sum(2 * math.asin(min(1.0, math.dist(e[:2], e[2:]) / (2 * bore))) for e in arc)
        if abs(sweep - (math.tau - 2 * math.asin(half / bore))) > eps:
            continue
        inner_edges = lines | arc
        corner = max(math.dist((cx, cy), pt) for e in lines for pt in (e[:2], e[2:]))
        return {
            i: (inner_edges, ovals[i][3] - corner if radius == radii[-1] else None)
            for i, radius in matched.items()
        }
    return {}


def _evaluate_dfm_view_groups(
    groups: Mapping[
        str,
        tuple[
            list[_OvalRecord],
            list[tuple[float, float, float, float]],
            list[tuple[float, float, float, float]],
        ],
    ],
    *,
    min_wall_thickness_mm: float,
    min_edge_margin_ratio: float,
    ignore_concentric_steps: bool = False,
    curved_by_view: Mapping[str, Sequence[tuple[float, float, float, float]]] | None = None,
    gear_params: Mapping[str, Any] | None = None,
    issues_out: list[dict[str, Any]],
    patches_out: list[dict[str, Any]] | None = None,
) -> None:
    for _vname, (ovals, raw_closed_segments, all_segments) in groups.items():
        if len(all_segments) >= 3:
            extracted_closed = _extract_closed_loops_from_segments(all_segments)
            closed_segments = extracted_closed if extracted_closed else list(raw_closed_segments)
        else:
            closed_segments = list(raw_closed_segments)
        curved_set = set(curved_by_view.get(_vname, ())) if curved_by_view is not None else set()
        edge_segments = list(all_segments) if all_segments else list(closed_segments)
        keyway_matches = _gear_keyway_boundaries(gear_params, ovals, edge_segments, curved_set)
        seg_xs = [coord for sx1, _, sx2, _ in edge_segments for coord in (sx1, sx2)]
        seg_ys = [coord for _, sy1, _, sy2 in edge_segments for coord in (sy1, sy2)]
        seg_bbox = (min(seg_xs), min(seg_ys), max(seg_xs), max(seg_ys)) if seg_xs else None

        # Pre-count identical concentric circle pairs (`cdist < 0.05 mm`) to recognize multi-bolt counterbore patterns
        concentric_pair_counts: dict[tuple[float, float], int] = {}
        for i_c in range(len(ovals)):
            _, x1_c, y1_c, a1_c, b1_c, _, _ = ovals[i_c]
            if abs(a1_c - b1_c) > 1e-4:
                continue
            for j_c in range(i_c + 1, len(ovals)):
                _, x2_c, y2_c, a2_c, b2_c, _, _ = ovals[j_c]
                if abs(a2_c - b2_c) > 1e-4:
                    continue
                if math.hypot(x1_c - x2_c, y1_c - y2_c) < 0.05:
                    key_c = (round(min(a1_c, a2_c), 2), round(max(a1_c, a2_c), 2))
                    concentric_pair_counts[key_c] = concentric_pair_counts.get(key_c, 0) + 1

        for i in range(len(ovals)):
            hi, xi, yi, ai, bi, thi, lay_i = ovals[i]
            is_ellipse_i = abs(ai - bi) > 1e-4
            di = 2.0 * ai
            in_closed_poly_i = _point_in_closed_segments(xi, yi, closed_segments)
            in_seg_frame_i = (
                seg_bbox is not None
                and (seg_bbox[2] - seg_bbox[0]) > 2.5 * ai
                and (seg_bbox[3] - seg_bbox[1]) > 2.5 * bi
                and seg_bbox[0] <= xi - ai + 1e-4
                and seg_bbox[2] >= xi + ai - 1e-4
                and seg_bbox[1] <= yi - bi + 1e-4
                and seg_bbox[3] >= yi + bi - 1e-4
            )
            in_outer_oval_i = any(
                k != i
                and ovals[k][4] >= 2.0 * ai
                and abs(xi - ovals[k][1]) <= ovals[k][3]
                and abs(yi - ovals[k][2]) <= ovals[k][3]
                and _point_to_ellipse_signed_clearance(
                    xi, yi, ovals[k][1], ovals[k][2], ovals[k][3], ovals[k][4], ovals[k][5]
                )
                >= ai + min_wall_thickness_mm
                for k in range(len(ovals))
            )

            for j in range(i + 1, len(ovals)):
                hj, xj, yj, aj, bj, thj, lay_j = ovals[j]
                is_ellipse_j = abs(aj - bj) > 1e-4
                cdist = math.hypot(xi - xj, yi - yj)
                pair_handles = [hi] if hi == hj else [hi, hj]

                if is_ellipse_i or is_ellipse_j:
                    if cdist < 0.05 and ignore_concentric_steps:
                        continue
                    # Opt-O2: exact outer-bounding-circle prefilter (`O(1)` rejection for disjoint ellipses)
                    if cdist - (ai + aj) >= min_wall_thickness_mm:
                        continue
                    rel_e, wall_e = _oval_pair_wall_mm(ovals[i], ovals[j])
                    if rel_e == "breach" or wall_e < min_wall_thickness_mm - 1e-6:
                        issues_out.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": pair_handles,
                                "wall_mm": round(wall_e, 3),
                                "message_zh": (
                                    f"椭圆/非均匀缩放孔特征 ({hi}/{hj}) 最小净壁厚仅 {wall_e:.2f}mm < "
                                    f"{min_wall_thickness_mm:g}mm。"
                                ),
                            }
                        )
                        if patches_out is not None:
                            gain = round(max(0.0, min_wall_thickness_mm - wall_e), 4)
                            patches_out.append(
                                {
                                    "issue_code": "DFM_THIN_WALL_RISK",
                                    "handles": pair_handles,
                                    "target_handle": hi if ai <= aj else hj,
                                    "action": "expand_outer_or_shrink_inner_semi_axis" if rel_e == "nested" else "increase_feature_spacing_or_shrink_radius",
                                    "current_wall_mm": round(wall_e, 3),
                                    "target_wall_mm": round(min_wall_thickness_mm, 3),
                                    "required_wall_gain_mm": gain,
                                    "suggested_radius_delta_mm": round(-gain if rel_e == "nested" else -0.5 * gain, 4),
                                }
                            )
                    continue

                outer_r, inner_r = max(ai, aj), min(ai, aj)
                outer_h, inner_h = (hi, hj) if ai >= aj else (hj, hi)
                if cdist < 0.05:
                    if ignore_concentric_steps:
                        continue
                    wall_c = outer_r - inner_r
                    is_step_layer = any(
                        kw in lay_name for lay_name in (lay_i, lay_j) for kw in _STEP_EXEMPT_LAYER_KEYWORDS
                    )
                    outer_poly_clear_ok = True
                    if edge_segments:
                        for sx1_c, sy1_c, sx2_c, sy2_c in edge_segments:
                            dx_c, dy_c = sx2_c - sx1_c, sy2_c - sy1_c
                            l2_c = dx_c * dx_c + dy_c * dy_c
                            if l2_c < 1e-9:
                                continue
                            tc = max(0.0, min(1.0, ((xi - sx1_c) * dx_c + (yi - sy1_c) * dy_c) / l2_c))
                            d_c = math.hypot(xi - (sx1_c + tc * dx_c), yi - (sy1_c + tc * dy_c))
                            if d_c - outer_r < min_wall_thickness_mm - 1e-4:
                                outer_poly_clear_ok = False
                                break
                    is_enclosed_feature = (
                        ((in_closed_poly_i or in_seg_frame_i) and outer_poly_clear_ok)
                        or (
                            not edge_segments
                            and seg_bbox is not None
                            and (seg_bbox[2] - seg_bbox[0]) > 2.5 * outer_r
                            and (seg_bbox[3] - seg_bbox[1]) > 2.5 * outer_r
                            and seg_bbox[0] <= xi - outer_r - min_wall_thickness_mm + 1e-4
                            and seg_bbox[2] >= xi + outer_r + min_wall_thickness_mm - 1e-4
                            and seg_bbox[1] <= yi - outer_r - min_wall_thickness_mm + 1e-4
                            and seg_bbox[3] >= yi + outer_r + min_wall_thickness_mm - 1e-4
                        )
                        or any(
                            k not in (i, j)
                            and ovals[k][4] > outer_r + min_wall_thickness_mm
                            and abs(xi - ovals[k][1]) <= ovals[k][3]
                            and abs(yi - ovals[k][2]) <= ovals[k][3]
                            and _point_to_ellipse_signed_clearance(
                                xi, yi, ovals[k][1], ovals[k][2], ovals[k][3], ovals[k][4], ovals[k][5]
                            )
                            >= outer_r + min_wall_thickness_mm - 1e-4
                            for k in range(len(ovals))
                        )
                    )
                    dia_ratio = (outer_r / inner_r) if inner_r > 1e-6 else 999.0
                    pair_cnt = concentric_pair_counts.get((round(inner_r, 2), round(outer_r, 2)), 1)
                    is_bolt_cbore_step = (
                        is_enclosed_feature
                        and (
                            (
                                is_step_layer
                                and 0.8 - 1e-6 <= wall_c <= 6.0 + 1e-6
                                and 1.2 <= inner_r <= 20.0
                                and outer_r <= 24.0
                                and 1.15 <= dia_ratio <= 2.50
                            )
                            or (
                                pair_cnt >= 2
                                and 1.2 - 1e-6 <= wall_c <= 6.0 + 1e-6
                                and 1.5 <= inner_r <= 13.0
                                and outer_r <= 20.0
                                and 1.32 <= dia_ratio <= 2.35
                            )
                            or (
                                pair_cnt == 1
                                and 2.0 - 1e-6 <= wall_c <= 6.0 + 1e-6
                                and 1.5 <= inner_r <= 13.0
                                and outer_r <= 20.0
                                and 1.45 <= dia_ratio <= 2.35
                            )
                        )
                    )
                    if not is_bolt_cbore_step and 0.05 < wall_c < min_wall_thickness_mm:
                        issues_out.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": pair_handles,
                                "wall_mm": round(wall_c, 3),
                                "message_zh": f"同心圆特征 ({hi}/{hj}) 径向壁厚仅 {wall_c:.2f}mm < {min_wall_thickness_mm:g}mm。",
                            }
                        )
                        if patches_out is not None:
                            gain = round(min_wall_thickness_mm - wall_c, 4)
                            patches_out.append(
                                {
                                    "issue_code": "DFM_THIN_WALL_RISK",
                                    "handles": pair_handles,
                                    "target_handle": outer_h,
                                    "action": "expand_outer_or_shrink_inner_radius",
                                    "current_wall_mm": round(wall_c, 3),
                                    "target_wall_mm": round(min_wall_thickness_mm, 3),
                                    "required_wall_gain_mm": gain,
                                    "suggested_radius_delta_mm": gain,
                                    "suggested_outer_radius_mm": round(outer_r + gain, 4),
                                    "suggested_inner_radius_mm": round(max(0.5, inner_r - gain), 4),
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
                        if patches_out is not None:
                            gain = round(min_wall_thickness_mm - rim_ligament, 4)
                            ix_c, iy_c = (xi, yi) if ai <= aj else (xj, yj)
                            ox_c, oy_c = (xj, yj) if ai <= aj else (xi, yi)
                            ux_e = (ox_c - ix_c) / cdist if cdist > 1e-6 else 0.0
                            uy_e = (oy_c - iy_c) / cdist if cdist > 1e-6 else 0.0
                            patches_out.append(
                                {
                                    "issue_code": "DFM_THIN_WALL_RISK",
                                    "handles": pair_handles,
                                    "target_handle": inner_h,
                                    "action": "shift_eccentric_hole_inward_or_expand_rim",
                                    "current_wall_mm": round(rim_ligament, 3),
                                    "target_wall_mm": round(min_wall_thickness_mm, 3),
                                    "required_wall_gain_mm": gain,
                                    "suggested_center_shift_mm": [round(ux_e * gain, 4), round(uy_e * gain, 4)],
                                    "suggested_radius_delta_mm": round(-gain, 4),
                                }
                            )
                elif cdist < outer_r + inner_r - 1e-4:
                    # Intersecting / broken-wall breach between hole and rim or two overlapping holes!
                    breach_mm = max(outer_r - cdist - inner_r, cdist - (ai + aj))
                    issues_out.append(
                        {
                            "code": "DFM_THIN_WALL_RISK",
                            "severity": "error",
                            "handles": pair_handles,
                            "wall_mm": round(breach_mm, 3),
                            "message_zh": f"孔/圆特征 ({hi}/{hj}) 发生穿壁/干涉破壁（净壁厚 {breach_mm:.2f}mm <= 0mm < {min_wall_thickness_mm:g}mm）。",
                        }
                    )
                    if patches_out is not None:
                        gain = round(min_wall_thickness_mm - breach_mm, 4)
                        ux_p = (xj - xi) / cdist if cdist > 1e-6 else 1.0
                        uy_p = (yj - yi) / cdist if cdist > 1e-6 else 0.0
                        patches_out.append(
                            {
                                "issue_code": "DFM_THIN_WALL_RISK",
                                "handles": pair_handles,
                                "target_handle": inner_h,
                                "action": "separate_overlapping_holes_or_shrink_radius",
                                "current_wall_mm": round(breach_mm, 3),
                                "target_wall_mm": round(min_wall_thickness_mm, 3),
                                "required_wall_gain_mm": gain,
                                "suggested_pitch_delta_mm": gain,
                                "suggested_center_shift_mm": [round(ux_p * gain, 4), round(uy_p * gain, 4)],
                                "suggested_radius_delta_mm": round(-0.5 * gain, 4),
                            }
                        )
                else:
                    ligament = max(0.0, cdist - (ai + aj))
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
                        if patches_out is not None:
                            gain = round(min_wall_thickness_mm - ligament, 4)
                            ux_p = (xj - xi) / cdist if cdist > 1e-6 else 1.0
                            uy_p = (yj - yi) / cdist if cdist > 1e-6 else 0.0
                            patches_out.append(
                                {
                                    "issue_code": "DFM_THIN_WALL_RISK",
                                    "handles": pair_handles,
                                    "target_handle": inner_h,
                                    "action": "increase_hole_pitch_or_shrink_radius",
                                    "current_wall_mm": round(ligament, 3),
                                    "target_wall_mm": round(min_wall_thickness_mm, 3),
                                    "required_wall_gain_mm": gain,
                                    "suggested_pitch_delta_mm": gain,
                                    "suggested_center_shift_mm": [round(ux_p * gain, 4), round(uy_p * gain, 4)],
                                    "suggested_radius_delta_mm": round(-0.5 * gain, 4),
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

            # The outermost slot corners, not the closest bore chords, set the radial wall.
            keyway_edges, keyway_wall = keyway_matches.get(i, (None, None))
            if keyway_wall is not None and keyway_wall < min_wall_thickness_mm - 1e-6:
                issues_out.append({
                    "code": "DFM_THIN_WALL_RISK",
                    "severity": "error",
                    "handles": [hi],
                    "wall_mm": round(keyway_wall, 3),
                    "message_zh": (
                        f"键槽外角至齿轮轮毂或齿根圆 ({hi}) 的径向净壁厚仅 "
                        f"{keyway_wall:.2f}mm < {min_wall_thickness_mm:g}mm。"
                    ),
                })
            # Check hole/ellipse distance to straight/curved plate edges AND enclosing circular flange/cap outer rims
            is_enclosed_large_bore = (
                in_outer_oval_i
                or (
                    (in_closed_poly_i or in_seg_frame_i)
                    and seg_bbox is not None
                    and (seg_bbox[2] - seg_bbox[0]) > 2.0 * ai + 1e-3
                    and (seg_bbox[3] - seg_bbox[1]) > 2.0 * bi + 1e-3
                )
            )
            if 1.0 <= bi and (ai <= 25.0 or is_enclosed_large_bore):
                min_edge_lig = float("inf")
                best_inward_dir = (0.0, 1.0)
                for seg_item in edge_segments:
                    if keyway_edges is not None and seg_item in keyway_edges:
                        continue
                    sx1, sy1, sx2, sy2 = seg_item
                    dx, dy = sx2 - sx1, sy2 - sy1
                    l2 = dx * dx + dy * dy
                    if l2 < 1e-9:
                        continue
                    t = max(0.0, min(1.0, ((xi - sx1) * dx + (yi - sy1) * dy) / l2))
                    qx, qy = sx1 + t * dx, sy1 + t * dy
                    d_pt = math.hypot(xi - qx, yi - qy)
                    if d_pt > 1e-6:
                        phi = math.atan2(yi - qy, xi - qx)
                        cand_dir = ((xi - qx) / d_pt, (yi - qy) / d_pt)
                    else:
                        phi = math.atan2(-dx, dy)
                        sl = math.sqrt(l2)
                        cand_dir = (-dy / sl, dx / sl)
                    alpha = phi - thi
                    r_sup = math.hypot(ai * math.cos(alpha), bi * math.sin(alpha))
                    cand_lig = d_pt - r_sup
                    is_curved_seg = seg_item in curved_set
                    if cand_lig > 1e-4:
                        if cand_lig < min_edge_lig:
                            min_edge_lig = cand_lig
                            best_inward_dir = cand_dir
                    elif (
                        (is_curved_seg and cand_lig <= 1e-4)
                        or (in_closed_poly_i and cand_lig <= 1e-4 and d_pt > 1e-3)
                        or (1e-3 < d_pt < r_sup - 1e-3)
                    ):
                        # Hole/ellipse touches or breaches a curved/straight boundary edge (`d_pt <= ri`)!
                        if cand_lig < min_edge_lig:
                            min_edge_lig = cand_lig
                            best_inward_dir = cand_dir

                for k_idx, (_, xk, yk, ak, bk, thk, _) in enumerate(ovals):
                    if k_idx == i or bk < 2.5 * ai:
                        continue
                    cd_k = math.hypot(xi - xk, yi - yk)
                    if cd_k > 1e-3 and cd_k <= ak + ai + min_wall_thickness_mm + 20.0:
                        clr_k = _point_to_ellipse_signed_clearance(xi, yi, xk, yk, ak, bk, thk)
                        if clr_k >= -ai - 1e-4 and (clr_k - ai) < min_edge_lig:
                            min_edge_lig = clr_k - ai
                            best_inward_dir = ((xk - xi) / cd_k, (yk - yi) / cd_k)

                if min_edge_lig < float("inf"):
                    emitted_thin_wall = False
                    if min_edge_lig <= 1e-4 or (
                        min_edge_lig < min_wall_thickness_mm - 1e-6
                        and (in_closed_poly_i or in_seg_frame_i or is_ellipse_i)
                    ):
                        if in_closed_poly_i or in_seg_frame_i or not in_outer_oval_i:
                            emitted_thin_wall = True
                            issues_out.append(
                                {
                                    "code": "DFM_THIN_WALL_RISK",
                                    "severity": "error",
                                    "handles": [hi],
                                    "wall_mm": round(min_edge_lig, 3),
                                    "message_zh": (
                                        f"孔/椭圆特征 ({hi}) 距板边/外边界净壁厚仅 {min_edge_lig:.2f}mm < "
                                        f"{min_wall_thickness_mm:g}mm（含破壁风险）。"
                                    ),
                                }
                            )
                            if patches_out is not None:
                                gain = round(min_wall_thickness_mm - min_edge_lig, 4)
                                can_shrink = (bi - gain) >= 0.8
                                patches_out.append(
                                    {
                                        "issue_code": "DFM_THIN_WALL_RISK",
                                        "handles": [hi],
                                        "target_handle": hi,
                                        "action": "shift_feature_inward_or_shrink_radius" if can_shrink else "shift_feature_inward",
                                        "current_wall_mm": round(min_edge_lig, 3),
                                        "target_wall_mm": round(min_wall_thickness_mm, 3),
                                        "required_wall_gain_mm": gain,
                                        "suggested_center_shift_mm": [
                                            round(best_inward_dir[0] * gain, 4),
                                            round(best_inward_dir[1] * gain, 4),
                                        ],
                                        "suggested_radius_delta_mm": round(-gain, 4) if can_shrink else None,
                                        "suggested_radius_mm": round(ai - gain, 4) if can_shrink else None,
                                    }
                                )
                    if 1.5 <= ai <= 20.0:
                        req_lig = max(min_wall_thickness_mm, (min_edge_margin_ratio - 0.5) * di)
                        if min_edge_lig < req_lig - 1e-6:
                            issues_out.append(
                                {
                                    "code": "DFM_HOLE_EDGE_MARGIN_LOW",
                                    "severity": "warning",
                                    "handles": [hi],
                                    "edge_ligament_mm": round(min_edge_lig, 3),
                                    "required_mm": round(req_lig, 3),
                                    "recommended_mm": round(req_lig, 3),
                                    "message_zh": (
                                        f"孔 ({hi}, ⌀{di:g}) 距板边/外缘净距仅 {min_edge_lig:.2f}mm < "
                                        f"最小要求 {req_lig:.2f}mm，存在孔边鼓包开裂风险。"
                                    ),
                                }
                            )
                            if patches_out is not None and (not emitted_thin_wall or req_lig > min_wall_thickness_mm + 1e-6):
                                gain_m = round(req_lig - min_edge_lig, 4)
                                can_shrink_m = (bi - gain_m) >= 0.8
                                patches_out.append(
                                    {
                                        "issue_code": "DFM_HOLE_EDGE_MARGIN_LOW",
                                        "handles": [hi],
                                        "target_handle": hi,
                                        "action": "increase_hole_edge_margin",
                                        "current_wall_mm": round(min_edge_lig, 3),
                                        "target_wall_mm": round(req_lig, 3),
                                        "required_wall_gain_mm": gain_m,
                                        "suggested_center_shift_mm": [
                                            round(best_inward_dir[0] * gain_m, 4),
                                            round(best_inward_dir[1] * gain_m, 4),
                                        ],
                                        "suggested_radius_delta_mm": round(-gain_m, 4) if can_shrink_m else None,
                                    }
                                )


def audit_mechanical_dfm(
    dxf_path: Path | str | Any | None = None,
    *,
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
    remediation_patches: list[dict[str, Any]] = []
    notes_blob = ""
    insunits = 4
    unit_scale_mm = 1.0
    eff_view_scale = _parse_view_scale_factor(view_scale)
    gear_params: Mapping[str, Any] | None = None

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

        # Shell wall thickness & hollow stepped-shaft radial wall-to-bore check
        geo_meta = spec_dict.get("geometry") if isinstance(spec_dict.get("geometry"), Mapping) else None
        geo_params_m = geo_meta.get("parameters") if isinstance(geo_meta, Mapping) and isinstance(geo_meta.get("parameters"), Mapping) else {}
        # Preserve an explicitly supplied zero and the typed DrawingSpec's
        # nested wall requirement. One spelling must not hide a tighter one.
        walls = [values[key] for values in (spec_dict, geo_params_m)
                 for key in ("wall_thickness_mm", "wall_thickness") if values.get(key) is not None]
        if any(isinstance(v, bool) or not math.isfinite(float(v)) for v in walls):
            raise ValueError("Wall thickness must be a finite number")
        wall_t = min(map(float, walls), default=None)
        if wall_t is not None and float(wall_t) < min_wall_thickness_mm:
            cur_wt = float(wall_t)
            issues.append(
                {
                    "code": "DFM_THIN_WALL_RISK",
                    "severity": "error",
                    "handles": [],
                    "wall_mm": round(cur_wt, 3),
                    "message_zh": f"壳体壁厚 {cur_wt:g}mm 小于最小工艺壁厚阈值 {min_wall_thickness_mm:g}mm，易产生装夹变形或浇不足。",
                }
            )
            remediation_patches.append(
                {
                    "issue_code": "DFM_THIN_WALL_RISK",
                    "handles": [],
                    "target_handle": None,
                    "action": "update_spec_parameter",
                    "current_wall_mm": round(cur_wt, 3),
                    "target_wall_mm": round(min_wall_thickness_mm, 3),
                    "required_wall_gain_mm": round(min_wall_thickness_mm - cur_wt, 4),
                    "suggested_parameter_updates": {"wall_thickness_mm": round(min_wall_thickness_mm, 3)},
                }
            )
        if geo_params_m.get("part_family") in ("spur-gear", "gear-section") and geo_params_m.get("keyway_width_mm"):
            gear_params = geo_params_m
        if str(geo_params_m.get("part_family") or "") == "stepped-shaft":
            bore_d_sh = float(geo_params_m.get("bore_diameter_mm") or 0.0)
            if bore_d_sh > 0.0 and isinstance(geo_meta, Mapping):
                step_dias: list[float] = []
                for ent_d in geo_meta.get("entities") or ():
                    if isinstance(ent_d, Mapping) and ent_d.get("kind") in {"circle", "circular"} and ent_d.get("layer") == "OUTLINE":
                        d_ent = 2.0 * float(ent_d.get("radius") or 0.0)
                        if d_ent > bore_d_sh + 1e-4:
                            step_dias.append(d_ent)
                if step_dias:
                    min_shaft_wall = 0.5 * (min(step_dias) - bore_d_sh)
                    if min_shaft_wall < min_wall_thickness_mm - 1e-6:
                        issues.append(
                            {
                                "code": "DFM_THIN_WALL_RISK",
                                "severity": "error",
                                "handles": [],
                                "wall_mm": round(min_shaft_wall, 3),
                                "message_zh": (
                                    f"空心阶梯轴最小轴段外径 (⌀{min(step_dias):g}) 与中心通孔 (⌀{bore_d_sh:g}) "
                                    f"单边壁厚仅 {min_shaft_wall:.2f}mm < {min_wall_thickness_mm:g}mm。"
                                ),
                            }
                        )
                        remediation_patches.append(
                            {
                                "issue_code": "DFM_THIN_WALL_RISK",
                                "handles": [],
                                "target_handle": None,
                                "action": "update_spec_parameter",
                                "current_wall_mm": round(min_shaft_wall, 3),
                                "target_wall_mm": round(min_wall_thickness_mm, 3),
                                "required_wall_gain_mm": round(min_wall_thickness_mm - min_shaft_wall, 4),
                                "suggested_radius_delta_mm": round(min_wall_thickness_mm - min_shaft_wall, 4),
                                "suggested_parameter_updates": {
                                    "min_step_diameter_mm": round(bore_d_sh + 2.0 * min_wall_thickness_mm, 3)
                                },
                            }
                        )

        if dxf_path is None:
            keyway_arcs: dict[str, list[_EdgeMM]] | None = {} if gear_params else None
            spec_groups = _extract_spec_geometry_groups_mm(spec_dict, keyway_arcs=keyway_arcs)
            if spec_groups:
                _evaluate_dfm_view_groups(
                    spec_groups,
                    min_wall_thickness_mm=min_wall_thickness_mm,
                    min_edge_margin_ratio=min_edge_margin_ratio,
                    ignore_concentric_steps=ignore_concentric_steps,
                    curved_by_view=keyway_arcs,
                    gear_params=gear_params,
                    issues_out=issues,
                    patches_out=remediation_patches,
                )

    for tname, tval in (
        ("min_wall_thickness_mm", min_wall_thickness_mm),
        ("min_edge_margin_ratio", min_edge_margin_ratio),
        ("max_hole_ld_ratio", max_hole_ld_ratio),
    ):
        fv = float(tval)
        if isinstance(tval, bool) or not math.isfinite(fv) or fv <= 0.0:
            raise ValueError(f"{tname} must be finite and > 0, got {tval!r}")

    if dxf_path is not None:
        if isinstance(dxf_path, ezdxf.document.Drawing):
            doc = dxf_path
        else:
            p = Path(dxf_path).expanduser().resolve(strict=True)
            doc = ezdxf.readfile(p)
        insunits, unit_scale_mm = _dxf_unit_scale_mm(doc)
        resolved_vs = eff_view_scale if eff_view_scale is not None else _detect_dxf_view_scale(doc)
        dxf_curved: dict[str, list[tuple[float, float, float, float]]] = {}
        dxf_groups = _extract_dfm_geometry_wcs_mm(
            doc,
            unit_scale_mm=unit_scale_mm,
            default_view_scale=resolved_vs,
            view_by_handle=view_by_handle,
            max_block_depth=max_block_depth,
            curved_out=dxf_curved,
        )
        _evaluate_dfm_view_groups(
            dxf_groups,
            min_wall_thickness_mm=min_wall_thickness_mm,
            min_edge_margin_ratio=min_edge_margin_ratio,
            ignore_concentric_steps=ignore_concentric_steps,
            curved_by_view=dxf_curved,
            gear_params=gear_params,
            issues_out=issues,
            patches_out=remediation_patches,
        )
    else:
        resolved_vs = eff_view_scale if eff_view_scale is not None else 1.0

    has_err = any(i["severity"] == "error" for i in issues)
    result: dict[str, Any] = {
        "status": "failed" if has_err else ("warnings" if issues else "passed"),
        "issue_count": len(issues),
        "issues": issues,
        "remediation_patches": remediation_patches,
    }
    if dxf_path is not None:
        result["dxf_insunits"] = insunits
        result["unit_scale_to_mm"] = unit_scale_mm
        result["view_scale"] = round(resolved_vs, 6)
        result["physical_scale_to_mm"] = round(unit_scale_mm / resolved_vs, 6)
    return result


def apply_dfm_remediation_patches(
    target: Any,
    patches: Sequence[Mapping[str, Any]],
    *,
    mode: str = "auto",
    output_path: Path | str | None = None,
    min_wall_mm: float = 1.5,
    min_floor_mm: float = 1.5,
    max_hole_ld: float = 6.0,
    min_internal_radius_mm: float = 1.0,
    tool_axis: Sequence[float] = (0.0, 0.0, 1.0),
    min_wall_thickness_mm: float = 2.0,
    min_edge_margin_ratio: float = 1.2,
    max_hole_ld_ratio: float = 8.0,
) -> dict[str, Any]:
    """Closed-loop self-healing DFM patch applier for 2D DXF drawings, parametric specs, and 3D B-Rep solids."""
    from cad_skill_core.inspection.brep_dfm import (
        apply_dfm_remediation_patches as _apply_patches,
    )

    return _apply_patches(
        target,
        patches,
        mode=mode,
        output_path=output_path,
        min_wall_mm=min_wall_mm,
        min_floor_mm=min_floor_mm,
        max_hole_ld=max_hole_ld,
        min_internal_radius_mm=min_internal_radius_mm,
        tool_axis=tool_axis,
        min_wall_thickness_mm=min_wall_thickness_mm,
        min_edge_margin_ratio=min_edge_margin_ratio,
        max_hole_ld_ratio=max_hole_ld_ratio,
    )

