"""
Welding Calculation & AWS D1.1 / ISO 2553 CAD Symbol Generator.

Provides:
1. Fillet Weld Design (Hàn góc): calculates required throat thickness (a), leg size (z),
   allowable shear stress for E70XX electrodes, and required weld length (L).
2. Butt / Groove Weld Design (Hàn giáp mối chữ V, U): calculates groove angle, root opening,
   root face, and required weld passes.
3. CAD Weld Symbol Generator: formats standard ISO 2553 / AWS symbols with leader lines,
   reference line, weld type glyph, and dimensions (a/z, length).
"""

import math
import logging
from typing import Dict, Any, List, Optional, Tuple

LOG = logging.getLogger(__name__)

# Allowable shear stress on weld throat (MPa) for standard electrode classes
ELECTRODE_STRENGTH: Dict[str, float] = {
    'e60xx': 120.0,  # 60 ksi tensile (~415 MPa), tau_allow ~= 120 MPa
    'e70xx': 145.0,  # 70 ksi tensile (~485 MPa), tau_allow ~= 145 MPa
    'e80xx': 170.0,  # 80 ksi tensile (~550 MPa), tau_allow ~= 170 MPa
    'er70s-6': 145.0, # Standard MIG/MAG CO2 wire
    'ss308l': 135.0, # Stainless steel electrode
}


class WeldCalculationEngine:

    @classmethod
    def calculate_fillet_weld(
        cls,
        load_n: float,
        plate_thickness_mm: float,
        electrode: str = "e70xx",
        weld_count: int = 2,
        safety_factor: float = 1.5,
        target_leg_mm: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Calculates fillet weld sizing according to AWS D1.1 / TCVN 6834:
        - Minimum leg size z_min based on base metal thickness.
        - Maximum leg size z_max = plate_thickness - 1.5mm (for t >= 6mm) or plate_thickness.
        - Effective throat thickness a = 0.707 * z.
        - Required weld length L_req = F / (n * a * tau_allow).
        """
        # Minimum leg size per AWS D1.1 Table 5.8
        if plate_thickness_mm <= 6.0:
            z_min = 3.0
        elif plate_thickness_mm <= 12.0:
            z_min = 5.0
        elif plate_thickness_mm <= 20.0:
            z_min = 6.0
        else:
            z_min = 8.0

        # Maximum leg size
        z_max = plate_thickness_mm if plate_thickness_mm < 6.0 else (plate_thickness_mm - 1.5)

        # Chosen leg size z
        if target_leg_mm:
            z = max(z_min, min(target_leg_mm, z_max))
        else:
            z = max(z_min, round(plate_thickness_mm * 0.7, 1))

        throat_a = round(z * math.sin(math.radians(45.0)), 2)  # ~0.707 * z
        tau_allow = (ELECTRODE_STRENGTH.get(electrode.lower(), 145.0)) / safety_factor

        # Required effective length in mm
        # Total force = load_n
        # F = tau * (weld_count * throat_a * L_eff)
        # L_eff = load_n / (weld_count * throat_a * tau_allow)
        l_eff = load_n / (weld_count * throat_a * tau_allow)
        l_req = round(l_eff + 2 * z, 1)  # add 2*z for start/stop craters

        symbol_text = f"a{throat_a:g} ({z:g}) x {l_req:g}"
        iso_symbol = f"△ a{throat_a:g} - {l_req:g}"

        return {
            "weld_type": "fillet",
            "standard": "AWS D1.1 / TCVN 6834 / ISO 2553",
            "electrode": electrode.upper(),
            "allowable_shear_stress_mpa": round(tau_allow, 2),
            "leg_size_z_mm": z,
            "throat_thickness_a_mm": throat_a,
            "min_leg_size_mm": z_min,
            "max_leg_size_mm": z_max,
            "weld_count": weld_count,
            "effective_length_mm": round(l_eff, 1),
            "total_weld_length_mm": l_req,
            "iso_weld_symbol": iso_symbol,
            "summary": f"Mối hàn góc fillet {symbol_text}: Que hàn {electrode.upper()}, chiều cao z={z}mm, chiều dày tính toán a={throat_a}mm, tổng chiều dài L={l_req}mm."
        }

    @classmethod
    def calculate_butt_groove_weld(
        cls,
        plate_thickness_mm: float,
        groove_type: str = "v",  # 'v', 'u', 'bevel', 'square'
        penetration: str = "cjp"  # 'cjp' (complete joint penetration) or 'pjp'
    ) -> Dict[str, Any]:
        """
        Calculates joint preparation geometry for butt welds:
        - Included groove angle alpha (độ).
        - Root opening b (khe hở đáy).
        - Root face c (độ cùn mép).
        """
        gt = groove_type.lower()
        if gt == "square":
            angle = 0.0
            root_opening = min(3.0, plate_thickness_mm / 2.0)
            root_face = plate_thickness_mm
            weld_passes = 1 if plate_thickness_mm <= 4.0 else 2
        elif gt == "u":
            angle = 20.0
            root_opening = 2.0
            root_face = 2.0
            weld_passes = max(3, int(plate_thickness_mm / 3.0))
        else:  # Standard V-groove
            angle = 60.0
            root_opening = 2.0 if plate_thickness_mm <= 12.0 else 3.0
            root_face = 1.5 if plate_thickness_mm <= 12.0 else 2.0
            weld_passes = max(2, int(plate_thickness_mm / 2.5))

        symbol = "V" if gt == "v" else "U" if gt == "u" else "I"
        return {
            "weld_type": f"butt_{gt}_groove",
            "penetration": penetration.upper(),
            "groove_angle_deg": angle,
            "root_opening_b_mm": root_opening,
            "root_face_c_mm": root_face,
            "estimated_passes": weld_passes,
            "iso_symbol": f"[{symbol}] {angle}° b={root_opening} c={root_face}",
            "summary": f"Mối hàn giáp mối rãnh {symbol} ({penetration.upper()}): Góc vát {angle}°, khe đáy b={root_opening}mm, mép cùn c={root_face}mm, số lớp hàn ước tính: {weld_passes} pass."
        }

