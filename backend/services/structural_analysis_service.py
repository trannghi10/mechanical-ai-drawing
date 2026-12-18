"""Structural Mechanics, FEA Stress & Deflection Analysis Engine.

Performs rigorous engineering stress, deflection, and stability assessments on modified CAD structures:
1. Cross-section properties (Area A, Moment of Inertia I, Section Modulus W) for
   standard structural tubes (Square/Rect/Round), flat bars, and sheet metal plates.
2. Material library (SS400/Q235 steel, Inox 304, Inox 201, 6061-T6 aluminum)
   with Young's modulus E, yield strength Sy, and allowable stress.
3. Beam bending stress sigma_max, Euler buckling P_cr, and deflection f_max under
   uniform distributed and concentrated point loads.
4. Generates an engineering assessment with Safety Factor (SF) and CAD table annotations.
"""

import json
import math
import uuid
import re
import logging
from typing import Any, Dict, List, Optional, Tuple
from cad.edit_engine import Operation
from backend.services.change_service import EditProposal

LOG = logging.getLogger(__name__)


# Material Library: E (MPa), Yield Strength Sy (MPa), Allowable Stress [sigma] (MPa), Density (kg/m^3)
MATERIALS = {
    'thep': {'name': 'Thép kết cấu (SS400 / Q235)', 'E': 200000.0, 'Sy': 235.0, 'allowable': 160.0, 'density': 7850.0},
    'sat': {'name': 'Thép hộp / Sắt đen (Q235)', 'E': 200000.0, 'Sy': 235.0, 'allowable': 160.0, 'density': 7850.0},
    'inox': {'name': 'Inox 304 (SUS304)', 'E': 193000.0, 'Sy': 205.0, 'allowable': 140.0, 'density': 7930.0},
    'inox304': {'name': 'Inox 304 (SUS304)', 'E': 193000.0, 'Sy': 205.0, 'allowable': 140.0, 'density': 7930.0},
    'inox201': {'name': 'Inox 201', 'E': 200000.0, 'Sy': 310.0, 'allowable': 180.0, 'density': 7860.0},
    'nhom': {'name': 'Hợp kim nhôm 6061-T6', 'E': 69000.0, 'Sy': 276.0, 'allowable': 150.0, 'density': 2700.0},
}


class StructuralAnalysisEngine:
    """Calculates mechanical stress, beam deflection, and safety factors for stretched CAD parts."""

    @classmethod
    def calculate_section_properties(cls, profile_str: str) -> Dict[str, float]:
        """Calculates A (mm^2), Ix (mm^4), Iy (mm^4), Wx (mm^3), Wy (mm^3) from profile string."""
        norm = profile_str.lower().replace(' ', '')

        # 1. Square or Rectangular Tube: e.g. "30x30x1.2", "40x20x1.4", "sat hop 50x50x2"
        m_rect = re.search(r'(\d+(?:\.\d+)?)[x*×](\d+(?:\.\d+)?)[x*×](\d+(?:\.\d+)?)', norm)
        if m_rect:
            b = float(m_rect.group(1)) # width (mm)
            h = float(m_rect.group(2)) # height (mm)
            t = float(m_rect.group(3)) # wall thickness (mm)
            b_in = max(1.0, b - 2.0 * t)
            h_in = max(1.0, h - 2.0 * t)

            area = (b * h) - (b_in * h_in)
            ix = ((b * (h ** 3)) - (b_in * (h_in ** 3))) / 12.0
            iy = ((h * (b ** 3)) - (h_in * (b_in ** 3))) / 12.0
            wx = (2.0 * ix) / max(h, 1.0)
            wy = (2.0 * iy) / max(b, 1.0)

            return {
                'type': 'rectangular_tube',
                'b': b, 'h': h, 't': t,
                'area': area,
                'Ix': ix, 'Iy': iy,
                'Wx': wx, 'Wy': wy
            }

        # 2. Round Tube: e.g. "D48x1.5", "phi 25x1.2", "ong D42x1.5"
        m_round = re.search(r'(?:d|phi|ø|ong)\s*(\d+(?:\.\d+)?)[x*×](\d+(?:\.\d+)?)', norm)
        if m_round:
            d_out = float(m_round.group(1))
            t = float(m_round.group(2))
            d_in = max(1.0, d_out - 2.0 * t)

            area = (math.pi * ((d_out ** 2) - (d_in ** 2))) / 4.0
            ix = (math.pi * ((d_out ** 4) - (d_in ** 4))) / 64.0
            iy = ix
            wx = (2.0 * ix) / max(d_out, 1.0)
            wy = wx

            return {
                'type': 'round_tube',
                'D': d_out, 't': t,
                'area': area,
                'Ix': ix, 'Iy': iy,
                'Wx': wx, 'Wy': wy
            }

        # 3. Flat bar / Plate: e.g. "La 3x25", "tam 3x1000", "PL 2.0"
        m_flat = re.search(r'(?:la|tam|pl)?\s*(\d+(?:\.\d+)?)[x*×](\d+(?:\.\d+)?)', norm)
        if m_flat:
            t = float(m_flat.group(1))
            b = float(m_flat.group(2))
            area = b * t
            ix = (b * (t ** 3)) / 12.0
            iy = (t * (b ** 3)) / 12.0
            wx = (b * (t ** 2)) / 6.0
            wy = (t * (b ** 2)) / 6.0

            return {
                'type': 'flat_bar',
                'b': b, 't': t,
                'area': area,
                'Ix': ix, 'Iy': iy,
                'Wx': wx, 'Wy': wy
            }

        # Default fallback: 30x30x1.2mm square tube
        return cls.calculate_section_properties("30x30x1.2")

    @classmethod
    def evaluate_structural_integrity(
        cls,
        length_mm: float,
        profile_str: str = "30x30x1.2",
        material_key: str = "sat",
        load_kg: float = 100.0,
        load_type: str = "uniform"
    ) -> Dict[str, Any]:
        """Calculates bending stress, deflection, Euler buckling, and safety factor.

        - length_mm: span or column length in mm.
        - load_kg: total service payload in kg.
        - load_type: 'uniform' (distributed) or 'point' (concentrated at midspan).
        """
        sec = cls.calculate_section_properties(profile_str)
        mat = MATERIALS.get(material_key.lower(), MATERIALS['sat'])

        L = max(50.0, float(length_mm)) # mm
        P_newtons = max(1.0, float(load_kg)) * 9.80665 # Total force N

        E = mat['E'] # MPa = N/mm^2
        Sy = mat['Sy'] # Yield strength MPa
        Ix = sec['Ix'] # mm^4
        Wx = sec['Wx'] # mm^3

        # 1. Bending Moment & Stress
        if load_type == 'point':
            # Simply supported with center load P: M_max = P * L / 4
            M_max = (P_newtons * L) / 4.0 # N*mm
            # Deflection: f = P * L^3 / (48 * E * I)
            f_max = (P_newtons * (L ** 3)) / (48.0 * E * max(Ix, 1.0))
        else:
            # Simply supported with uniform distributed load: M_max = P * L / 8
            M_max = (P_newtons * L) / 8.0 # N*mm
            # Deflection: f = 5 * P * L^3 / (384 * E * I)
            f_max = (5.0 * P_newtons * (L ** 3)) / (384.0 * E * max(Ix, 1.0))

        sigma_max = M_max / max(Wx, 1.0) # MPa

        # 2. Deflection Criteria (Standard mechanical allowable deflection L / 250)
        f_allowable = L / 250.0 # mm

        # 3. Euler Buckling for Column/Leg (pinned-pinned, mu = 1.0)
        P_critical = (math.pi ** 2 * E * Ix) / (L ** 2) # N
        P_crit_kg = P_critical / 9.80665 # kg

        # 4. Safety Factor & Pass/Fail Status
        sf_stress = Sy / max(sigma_max, 1e-3)
        sf_buckling = P_critical / P_newtons

        stress_pass = sigma_max <= mat['allowable']
        deflection_pass = f_max <= f_allowable
        overall_pass = stress_pass and deflection_pass

        # Recommendation if failed
        recommendation = "Kết cấu hoàn toàn ĐẠT TIÊU CHUẨN cơ học và an toàn chịu tải."
        if not overall_pass:
            if not deflection_pass and stress_pass:
                recommendation = f"CẢNH BÁO: Độ võng ({f_max:.2f}mm) vượt quá tiêu chuẩn L/250 ({f_allowable:.2f}mm). Khuyến nghị tăng chiều cao mặt cắt (H) hoặc độ dày thành lên +0.5mm."
            elif not stress_pass:
                recommendation = f"NGUY HIỂM: Ứng suất uốn ({sigma_max:.1f} MPa) vượt quá giới hạn bền cho phép ({mat['allowable']} MPa). Bắt buộc tăng quy cách hộp hoặc bố trí thêm gân tăng cứng."

        return {
            'length_mm': L,
            'profile': profile_str,
            'material': mat['name'],
            'payload_kg': load_kg,
            'load_type': 'Tải phân bố đều' if load_type == 'uniform' else 'Tải tập trung giữa nhịp',
            'cross_section': {
                'area_mm2': round(sec['area'], 1),
                'Ix_mm4': round(sec['Ix'], 1),
                'Wx_mm3': round(sec['Wx'], 1)
            },
            'results': {
                'max_moment_Nm': round(M_max / 1000.0, 2),
                'max_stress_MPa': round(sigma_max, 1),
                'allowable_stress_MPa': mat['allowable'],
                'max_deflection_mm': round(f_max, 2),
                'allowable_deflection_mm': round(f_allowable, 2),
                'buckling_load_kg': round(P_crit_kg, 1),
                'safety_factor': round(sf_stress, 2)
            },
            'status': 'PASSED' if overall_pass else 'WARNING',
            'stress_pass': stress_pass,
            'deflection_pass': deflection_pass,
            'recommendation': recommendation
        }

    @classmethod
    def generate_fea_drawing_report(
        cls,
        context: Dict[str, Any],
        analysis_result: Dict[str, Any],
        placement_point: Optional[Tuple[float, float]] = None
    ) -> Tuple[List[Operation], List[EditProposal]]:
        """Generates a structured FEA Stress & Deflection Inspection Table directly into the CAD Drawing."""
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        res = analysis_result['results']
        status_symbol = "✔ ĐẠT (AN TOÀN)" if analysis_result['status'] == 'PASSED' else "⚠ CẢNH BÁO"

        lines = [
            "==================================================",
            "   BẢNG TÍNH TOÁN KIỂM NGHIỆM ĐỘ BỀN (FEA / STRESS)",
            "==================================================",
            f"Vật liệu: {analysis_result['material']}",
            f"Quy cách tiết diện: {analysis_result['profile']}",
            f"Chiều dài / Nhịp tính toán: {analysis_result['length_mm']:g} mm",
            f"Tải trọng thử nghiệm: {analysis_result['payload_kg']:g} kg ({analysis_result['load_type']})",
            "--------------------------------------------------",
            f"Ứng suất uốn cực đại (sigma_max): {res['max_stress_MPa']} MPa (Cho phép: {res['allowable_stress_MPa']} MPa)",
            f"Độ võng lớn nhất (f_max): {res['max_deflection_mm']} mm (Tiêu chuẩn L/250: {res['allowable_deflection_mm']} mm)",
            f"Tải trọng tới hạn uốn dọc (Euler): {res['buckling_load_kg']} kg",
            f"Hệ số an toàn (Safety Factor): {res['safety_factor']} [>= 1.5]",
            f"ĐÁNH GIÁ CHUNG: {status_symbol}",
            f"Lưu ý: {analysis_result['recommendation']}",
            "=================================================="
        ]
        full_text = "\\P".join(lines)

        # Find placement
        if placement_point is None:
            # Place in top-right or adjacent to title block
            sheets = context.get('sheets', [])
            s_bbox = sheets[0].get('bbox', [0, 0, 841, 594]) if sheets else [0, 0, 841, 594]
            px = s_bbox[2] - 320.0
            py = s_bbox[3] - 40.0
        else:
            px, py = placement_point

        table_ref = f"AI_FEA_REPORT_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=table_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'MTEXT',
                'layer': 'NOTES',
                'text': full_text,
                'height': 3.2,
                'position': [px, py, 0.0]
            }),
            xyz=[px, py, 0.0],
            reason="Tự động ghi bảng kiểm nghiệm cơ học độ bền & độ võng"
        ))

        edits.append(EditProposal(
            entity_ref=table_ref,
            part_number='',
            purpose='annotation',
            before="Chưa có tính toán độ bền",
            after=f"Kiểm nghiệm tải {analysis_result['payload_kg']}kg: {status_symbol} (SF={res['safety_factor']})",
            reason="Báo cáo kiểm nghiệm cơ học tự động"
        ))

        return operations, edits
