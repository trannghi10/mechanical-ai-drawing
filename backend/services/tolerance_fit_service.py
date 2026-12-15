"""ISO 286 / TCVN 2244 Standard Fits and Engineering Tolerances Service.

Provides automatic calculation, standard table lookups, and dynamic recalculation
of linear and geometric tolerances (GD&T) when mechanical CAD dimensions change.
Supports:
1. Standard ISO Fit Classes for Holes (H6, H7, H8, H9, JS7, P7, etc.)
2. Standard ISO Fit Classes for Shafts (h6, g6, f7, k6, m6, p6, js6, etc.)
3. Conversion between symbol representation (e.g. Ø30 H7) and numerical tolerance (+0.021 / 0)
4. Dynamic tolerance recalculation when nominal dimensions scale into higher or lower size bands
5. ISO 2768 general tolerance class evaluation (f, m, c, v) for un-toleranced nominal dimensions.
"""

import math
import re
from typing import Dict, Optional, Tuple, Union

# Size bands in mm: (min_exclusive, max_inclusive)
SIZE_BANDS = [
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
]

# Standard tolerance values IT in micrometers (µm) for each size band
IT_TABLE_UM: Dict[int, list[int]] = {
    5:  [3, 4, 4, 5, 6, 7, 8, 10, 12, 14, 16, 18, 20],
    6:  [6, 8, 9, 11, 13, 16, 19, 22, 25, 29, 32, 36, 40],
    7:  [10, 12, 15, 18, 21, 25, 30, 35, 40, 46, 52, 57, 63],
    8:  [14, 18, 22, 27, 33, 39, 46, 54, 63, 72, 81, 89, 97],
    9:  [25, 30, 36, 43, 52, 62, 74, 87, 100, 115, 130, 140, 155],
    10: [40, 48, 58, 70, 84, 100, 120, 140, 160, 185, 210, 230, 250],
    11: [60, 75, 90, 110, 130, 160, 190, 220, 250, 290, 320, 360, 400],
}

# Fundamental deviation for shafts in micrometers (µm)
SHAFT_DEVIATION_UM: Dict[str, list[int]] = {
    'g': [-2, -4, -5, -6, -7, -9, -10, -12, -14, -15, -17, -18, -20],
    'f': [-6, -10, -13, -16, -20, -25, -30, -36, -43, -50, -56, -62, -68],
    'e': [-14, -20, -25, -32, -40, -50, -60, -72, -85, -100, -110, -125, -135],
    'd': [-20, -30, -40, -50, -65, -80, -100, -120, -145, -170, -190, -210, -230],
    'h': [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    'k': [0, +1, +1, +1, +2, +2, +2, +3, +3, +4, +4, +4, +5],
    'm': [+2, +4, +6, +7, +8, +9, +11, +13, +15, +17, +20, +21, +23],
    'p': [+6, +12, +15, +18, +22, +26, +32, +37, +43, +51, +56, +62, +68],
}

# Fundamental deviation for holes in micrometers (µm)
HOLE_DEVIATION_UM: Dict[str, list[int]] = {
    'H': [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
    'G': [+2, +4, +5, +6, +7, +9, +10, +12, +14, +15, +17, +18, +20],
    'F': [+6, +10, +13, +16, +20, +25, +30, +36, +43, +50, +56, +62, +68],
    'E': [+14, +20, +25, +32, +40, +50, +60, +72, +85, +100, +110, +125, +135],
    'D': [+20, +30, +40, +50, +65, +80, +100, +120, +145, +170, +190, +210, +230],
    'P': [-6, -12, -15, -18, -22, -26, -32, -37, -43, -51, -56, -62, -68],
}

# ISO 2768-1 General Tolerances for Linear Dimensions (Class m: Medium)
ISO_2768_M = [
    (0.5, 3.0, 0.1),
    (3.0, 6.0, 0.1),
    (6.0, 30.0, 0.2),
    (30.0, 120.0, 0.3),
    (120.0, 400.0, 0.5),
    (400.0, 1000.0, 0.8),
    (1000.0, 2000.0, 1.2),
    (2000.0, 4000.0, 2.0),
]


def get_size_band_index(nominal: float) -> int:
    """Finds the index of the size band for a given nominal size."""
    if nominal <= 0:
        return 0
    for idx, (b_min, b_max) in enumerate(SIZE_BANDS):
        if b_min < nominal <= b_max:
            return idx
    return len(SIZE_BANDS) - 1


def calculate_iso_fit(nominal_d: float, fit_symbol: str) -> Optional[Tuple[float, float, str]]:
    """Calculates upper and lower deviations (in mm) for a standard ISO fit symbol.
    
    Examples:
        calculate_iso_fit(30, 'H7') -> (+0.021, 0.000, 'Ø30 H7 (+0.021/0)')
        calculate_iso_fit(60, 'H7') -> (+0.030, 0.000, 'Ø60 H7 (+0.030/0)')
        calculate_iso_fit(30, 'g6') -> (-0.007, -0.020, 'Ø30 g6 (-0.007/-0.020)')
        calculate_iso_fit(60, 'g6') -> (-0.010, -0.029, 'Ø60 g6 (-0.010/-0.029)')
    """
    m = re.match(r'^([A-Za-z]+)(\d+)$', fit_symbol.strip())
    if not m:
        return None
    letter = m.group(1)
    grade = int(m.group(2))

    if grade not in IT_TABLE_UM:
        grade = 7 if letter.isupper() else 6

    band_idx = get_size_band_index(nominal_d)
    it_val_um = IT_TABLE_UM[grade][band_idx]
    it_val_mm = it_val_um / 1000.0

    is_hole = letter.isupper()
    letter_key = letter.upper() if is_hole else letter.lower()

    if is_hole:
        # HOLE CALCULATION
        if letter_key in ('JS', 'Js'):
            upper_mm = +(it_val_mm / 2.0)
            lower_mm = -(it_val_mm / 2.0)
        else:
            ei_um = HOLE_DEVIATION_UM.get(letter_key, [0] * len(SIZE_BANDS))[band_idx]
            ei_mm = ei_um / 1000.0
            lower_mm = ei_mm
            upper_mm = lower_mm + it_val_mm
    else:
        # SHAFT CALCULATION
        if letter_key in ('js', 'JS'):
            upper_mm = +(it_val_mm / 2.0)
            lower_mm = -(it_val_mm / 2.0)
        else:
            fund_um = SHAFT_DEVIATION_UM.get(letter_key, [0] * len(SIZE_BANDS))[band_idx]
            fund_mm = fund_um / 1000.0
            if letter_key in ('k', 'm', 'p'):
                lower_mm = fund_mm
                upper_mm = lower_mm + it_val_mm
            else:
                upper_mm = fund_mm
                lower_mm = upper_mm - it_val_mm

    # Format standard text representation
    fmt_d = f"{nominal_d:g}"
    up_str = f"{upper_mm:+.3f}".rstrip('0').rstrip('.') if upper_mm != 0 else "0"
    lo_str = f"{lower_mm:+.3f}".rstrip('0').rstrip('.') if lower_mm != 0 else "0"
    text = f"Ø{fmt_d} {fit_symbol} ({up_str}/{lo_str})"

    return (round(upper_mm, 4), round(lower_mm, 4), text)


def get_iso_2768_m_tolerance(nominal: float) -> float:
    """Returns general linear tolerance (± mm) for ISO 2768-m."""
    val = abs(nominal)
    for b_min, b_max, tol in ISO_2768_M:
        if b_min <= val <= b_max:
            return tol
    return 1.0


def recalculate_tolerance_text(
    original_text: str,
    old_nominal: float,
    new_nominal: float
) -> str:
    """Recalculates dimension text containing ISO fit or tolerance limits when dimension changes.
    
    Handles:
    - Symbols: 'Ø30 H7' -> 'Ø60 H7 (+0.030/0)'
    - Stacked limits: 'Ø30 (+0.021/0)' -> 'Ø60 (+0.030/0)'
    - Tolerance ranges: '30 ±0.2' -> '60 ±0.3' (auto-scaled by ISO 2768-m)
    """
    if not original_text or old_nominal <= 0 or new_nominal <= 0:
        return f"{new_nominal:g}"

    has_diameter = 'Ø' in original_text or '%%c' in original_text.lower() or '%%C' in original_text
    prefix = "Ø" if has_diameter else ""

    # 1. Check for standard ISO Fit symbol like 'H7', 'g6', 'js6', 'k6', 'P7'
    fit_match = re.search(r'\b([A-Za-z]{1,2}\d{1,2})\b', original_text)
    if fit_match:
        fit_sym = fit_match.group(1)
        res = calculate_iso_fit(new_nominal, fit_sym)
        if res:
            upper_mm, lower_mm, formatted = res
            up_s = f"{upper_mm:+.3f}".rstrip('0').rstrip('.') if upper_mm != 0 else "0"
            lo_s = f"{lower_mm:+.3f}".rstrip('0').rstrip('.') if lower_mm != 0 else "0"
            return f"{prefix}{new_nominal:g} {fit_sym} ({up_s}/{lo_s})"

    # 2. Check for explicit deviations like '(+0.021/0)' or '(+0.02/-0.01)'
    dev_match = re.search(r'\(([+-]?\d+(?:\.\d+)?)\s*/\s*([+-]?\d+(?:\.\d+)?)\)', original_text)
    if dev_match:
        old_up = float(dev_match.group(1))
        old_lo = float(dev_match.group(2))
        # Determine if it was H-hole (lo == 0) or h-shaft (up == 0) or general
        if abs(old_lo) < 1e-5 and old_up > 0:
            res = calculate_iso_fit(new_nominal, 'H7')
        elif abs(old_up) < 1e-5 and old_lo < 0:
            res = calculate_iso_fit(new_nominal, 'h6')
        elif old_up < 0 and old_lo < old_up:
            res = calculate_iso_fit(new_nominal, 'g6')
        else:
            # Scale proportionally according to size band IT ratio
            old_band = get_size_band_index(old_nominal)
            new_band = get_size_band_index(new_nominal)
            ratio = IT_TABLE_UM[7][new_band] / float(IT_TABLE_UM[7][old_band])
            res = (round(old_up * ratio, 3), round(old_lo * ratio, 3), "")

        if res:
            up_mm, lo_mm = res[0], res[1]
            up_s = f"{up_mm:+.3f}".rstrip('0').rstrip('.') if up_mm != 0 else "0"
            lo_s = f"{lo_mm:+.3f}".rstrip('0').rstrip('.') if lo_mm != 0 else "0"
            return f"{prefix}{new_nominal:g} ({up_s}/{lo_s})"

    # 3. Check for general plus/minus tolerance e.g. '±0.2' or '± 0.2'
    pm_match = re.search(r'±\s*(\d+(?:\.\d+)?)', original_text)
    if pm_match:
        new_tol = get_iso_2768_m_tolerance(new_nominal)
        return f"{prefix}{new_nominal:g} ±{new_tol:g}"

    return f"{prefix}{new_nominal:g}"

