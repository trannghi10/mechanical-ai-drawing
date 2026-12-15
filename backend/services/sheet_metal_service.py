"""Sheet Metal K-Factor, Bend Allowance & CNC Deformation Service.
Calculates mechanical neutral axis deformation, Bend Allowance (BA),
Outside Setback (OSSB), Bend Deduction (BD), and developed flat pattern length (L_flat)
for CNC press brake manufacturing according to DIN 6935 / standard manufacturing formulas.
"""

import math
import logging
from typing import Any, Dict, List, Optional, Tuple, Union
from pydantic import BaseModel, ConfigDict

LOG = logging.getLogger(__name__)

# Standard Material Presets with typical K-Factors
MATERIAL_PRESETS = {
    "SPCC": {
        "name": "Thép cán nguội SPCC / SS400",
        "default_k": 0.40,
        "default_r_ratio": 1.0,
        "description": "Thép tấm kết cấu thông dụng, K-Factor trung bình 0.38 - 0.42"
    },
    "SUS304": {
        "name": "Thép không gỉ Inox SUS304 / SUS316",
        "default_k": 0.45,
        "default_r_ratio": 1.2,
        "description": "Thép không gỉ độ cứng cao, K-Factor 0.44 - 0.47"
    },
    "A5052": {
        "name": "Nhôm tấm hợp kim A5052 / A6061",
        "default_k": 0.42,
        "default_r_ratio": 1.5,
        "description": "Nhôm dẻo chấn dập, K-Factor 0.40 - 0.44"
    },
    "SGCC": {
        "name": "Thép mạ kẽm SGCC / Tôn mạ màu",
        "default_k": 0.38,
        "default_r_ratio": 1.0,
        "description": "Thép lá mạ kẽm chống ăn mòn, K-Factor 0.36 - 0.40"
    },
    "CUSTOM": {
        "name": "Tùy chỉnh hệ số K theo khuôn chấn xưởng",
        "default_k": 0.40,
        "default_r_ratio": 1.0,
        "description": "K-Factor tùy chọn từ 0.25 đến 0.50"
    }
}


class BendCalculationResult(BaseModel):
    model_config = ConfigDict(extra="ignore")
    material: str
    thickness: float
    inner_radius: float
    bend_angle_deg: float
    k_factor: float
    neutral_axis_offset: float
    bend_allowance: float
    outside_setback: float
    bend_deduction: float
    flanges: List[float]
    nominal_sum: float
    developed_length: float
    elongation_saved: float
    summary: str


class SheetMetalEngine:
    """Computes exact CNC bending parameters and updates CAD flat patterns."""

    @classmethod
    def calculate_bend(
        cls,
        thickness: float,
        flanges: List[float],
        inner_radius: Optional[float] = None,
        bend_angle_deg: float = 90.0,
        material: str = "SPCC",
        k_factor: Optional[float] = None,
    ) -> BendCalculationResult:
        """Calculates Bend Allowance (BA), Bend Deduction (BD) and Flat Pattern Length."""
        mat_key = material.upper().strip()
        preset = MATERIAL_PRESETS.get(mat_key, MATERIAL_PRESETS["SPCC"])

        T = float(thickness)
        if T <= 0:
            raise ValueError("Chiều dày tấm phải lớn hơn 0")

        # Determine K-Factor
        K = float(k_factor) if k_factor is not None else float(preset["default_k"])
        if not (0.20 <= K <= 0.60):
            raise ValueError(f"Hệ số K-Factor ({K}) nằm ngoài phạm vi hợp lý (0.20 - 0.60)")

        # Determine Inside Bend Radius R
        if inner_radius is not None and inner_radius > 0:
            R = float(inner_radius)
        else:
            R = round(T * preset["default_r_ratio"], 2)

        theta = float(bend_angle_deg)
        if theta <= 0 or theta >= 180:
            raise ValueError("Góc uốn phải nằm trong khoảng (0°, 180°)")

        rad = math.radians(theta)

        # 1. Neutral Axis Offset: t_n = K * T
        neutral_axis_offset = round(K * T, 4)

        # 2. Bend Allowance (BA): Chiều dài cung uốn dọc trục trung hòa
        # BA = pi * (R + K * T) * (theta / 180)
        bend_allowance = round(math.pi * (R + K * T) * (theta / 180.0), 4)

        # 3. Outside Setback (OSSB): Khoảng cách từ đỉnh uốn ngoài đến điểm tiếp xúc uốn
        # OSSB = (R + T) * tan(theta / 2)
        outside_setback = round((R + T) * math.tan(rad / 2.0), 4)

        # 4. Bend Deduction (BD): Hệ số trừ uốn (độ dãn dài tổng khi chấn)
        # BD = 2 * OSSB - BA
        bend_deduction = round(2.0 * outside_setback - bend_allowance, 4)

        # 5. Developed Length (L_flat): Chiều dài phôi phẳng trước khi chấn
        # L_flat = sum(flanges) - (num_bends * BD)
        num_bends = max(1, len(flanges) - 1) if len(flanges) > 1 else 1
        nominal_sum = sum(flanges)
        developed_length = round(nominal_sum - (num_bends * bend_deduction), 3)
        elongation_saved = round(nominal_sum - developed_length, 3)

        summary = (
            f"Vật liệu {preset['name']} (t={T:g}mm, R={R:g}mm, K={K:g}): "
            f"Góc chấn {theta:g}° -> Độ dãn dài BD = {bend_deduction:g}mm/góc chấn. "
            f"Chiều dài phôi trải cắt CNC thực tế: {developed_length:g}mm "
            f"(tiết kiệm {elongation_saved:g}mm so với kích thước hình học)."
        )

        return BendCalculationResult(
            material=mat_key,
            thickness=T,
            inner_radius=R,
            bend_angle_deg=theta,
            k_factor=K,
            neutral_axis_offset=neutral_axis_offset,
            bend_allowance=bend_allowance,
            outside_setback=outside_setback,
            bend_deduction=bend_deduction,
            flanges=flanges,
            nominal_sum=round(nominal_sum, 3),
            developed_length=developed_length,
            elongation_saved=elongation_saved,
            summary=summary,
        )

    @classmethod
    def update_bom_specification_with_k_factor(
        cls,
        current_spec: str,
        thickness: float,
        flanges: List[float],
        material: str = "SPCC",
        k_factor: Optional[float] = None,
    ) -> str:
        """Generates updated BOM specification including K-Factor and developed flat cut length."""
        calc = cls.calculate_bend(thickness, flanges, material=material, k_factor=k_factor)
        # E.g. "Thép tấm SPCC t=2.0 (Phôi trải CNC: L=146.4mm, K=0.40)"
        return f"{calc.material} t={thickness:g} (Phôi CNC L={calc.developed_length:g}mm · K={calc.k_factor:g})"

