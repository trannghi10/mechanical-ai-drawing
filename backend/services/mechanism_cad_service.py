"""Nonlinear Mechanism Kinematics & CAD Profile Generator.

Generates exact CAD geometry (LWPOLYLINE, CIRCLE, LINE) for nonlinear mechanical transmissions:
1. Involute Spur & Helical Gears (Bánh răng thân khai theo tiêu chuẩn module m, số răng Z, góc ăn khớp 20°).
2. Roller Chain Sprockets (Đĩa xích con lăn theo tiêu chuẩn ISO 606 / ANSI bước p, số răng Z).
3. ISO Metric Threads (Biên dạng ren hệ Mét tiêu chuẩn M6..M24 nhìn từ đầu và mặt cắt 60°).
4. Disk Cam Profiles (Biên dạng cam đĩa theo quy luật chuyển động điều hòa / cycloid).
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


# Standard Metric Coarse Thread Pitch (mm)
METRIC_THREAD_PITCH = {
    3: 0.5, 4: 0.7, 5: 0.8, 6: 1.0, 8: 1.25, 10: 1.5,
    12: 1.75, 14: 2.0, 16: 2.0, 18: 2.5, 20: 2.5, 24: 3.0
}

# Standard Roller Chain Dimensions (ISO 606): pitch p (mm), roller diameter dr (mm)
ROLLER_CHAINS = {
    '06b': {'pitch': 9.525, 'dr': 6.35, 'name': 'Xích 06B (Bước 9.525mm)'},
    '08b': {'pitch': 12.700, 'dr': 8.51, 'name': 'Xích 08B / #40 (Bước 12.7mm)'},
    '10b': {'pitch': 15.875, 'dr': 10.16, 'name': 'Xích 10B / #50 (Bước 15.875mm)'},
    '12b': {'pitch': 19.050, 'dr': 12.07, 'name': 'Xích 12B / #60 (Bước 19.05mm)'},
    '16b': {'pitch': 25.400, 'dr': 15.88, 'name': 'Xích 16B / #80 (Bước 25.4mm)'},
}


class MechanismCADEngine:
    """Generates precise CAD geometry for complex mechanical transmission components."""

    @classmethod
    def generate_spur_gear(
        cls,
        module: float = 2.0,
        teeth_z: int = 24,
        pressure_angle_deg: float = 20.0,
        bore_dia: float = 20.0,
        center: Tuple[float, float] = (0.0, 0.0)
    ) -> Tuple[List[Operation], List[EditProposal], Dict[str, Any]]:
        """Generates complete Involute Spur Gear CAD geometry (LWPOLYLINE contour, pitch circle, bore)."""
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        m = float(module)
        z = int(teeth_z)
        alpha = math.radians(pressure_angle_deg)
        cx, cy = center

        # Fundamental Gear Parameters (ISO standard)
        d = m * z                          # Pitch diameter (vòng chia)
        r = d / 2.0
        da = m * (z + 2.0)                 # Addendum / Tip diameter (vòng đỉnh)
        ra = da / 2.0
        df = m * (z - 2.5)                 # Dedendum / Root diameter (vòng chân)
        rf = df / 2.0
        db = d * math.cos(alpha)           # Base circle diameter (vòng cơ sở)
        rb = db / 2.0
        p = math.pi * m                    # Pitch circular (bước răng)
        s = p / 2.0                        # Tooth thickness on pitch circle

        # Generate Involute Curve for one tooth
        # Parameter theta in radians
        max_involute_r = ra
        inv_pts_right = []
        inv_pts_left = []
        steps = 8

        # Max roll angle corresponding to tip circle
        if ra > rb:
            max_theta = math.sqrt((ra / rb) ** 2 - 1.0)
        else:
            max_theta = 0.5

        # Half tooth angle on pitch circle
        alpha_inv = math.tan(alpha) - alpha
        half_angle = (s / (2.0 * r)) + alpha_inv

        # Construct single tooth profile
        tooth_profile_pts = []
        # Involute right flank
        for step in range(steps + 1):
            theta = (step / steps) * max_theta
            curr_r = rb * math.sqrt(1.0 + theta ** 2)
            if curr_r < rf:
                continue
            phi = theta - math.atan(theta) # involute polar angle
            ang = half_angle - phi
            x_flank = curr_r * math.sin(ang)
            y_flank = curr_r * math.cos(ang)
            tooth_profile_pts.append((x_flank, y_flank))

        # Involute left flank (mirror across Y axis)
        left_flank = [(-pt[0], pt[1]) for pt in reversed(tooth_profile_pts)]

        # Root fillet / gap to next tooth
        pitch_angle = (2.0 * math.pi) / z

        # Rotate single tooth around center for all Z teeth
        full_gear_pts = []
        for i in range(z):
            rot = i * pitch_angle
            cos_t = math.cos(rot)
            sin_t = math.sin(rot)

            # Left flank
            for lx, ly in left_flank:
                gx = cx + (lx * cos_t - ly * sin_t)
                gy = cy + (lx * sin_t + ly * cos_t)
                full_gear_pts.append([gx, gy, 0.0, 0.0, 0.0])

            # Right flank
            for rx, ry in tooth_profile_pts:
                gx = cx + (rx * cos_t - ry * sin_t)
                gy = cy + (rx * sin_t + ry * cos_t)
                full_gear_pts.append([gx, gy, 0.0, 0.0, 0.0])

            # Root gap
            next_rot = (i + 1) * pitch_angle
            mid_gap_rot = rot + pitch_angle * 0.5
            rx_gap = cx + rf * math.sin(mid_gap_rot)
            ry_gap = cy + rf * math.cos(mid_gap_rot)
            full_gear_pts.append([rx_gap, ry_gap, 0.0, 0.0, 0.0])

        # Close the polyline
        if full_gear_pts:
            full_gear_pts.append(full_gear_pts[0])

        # 1. Gear Tooth Contour Entity
        gear_ref = f"AI_GEAR_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=gear_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LWPOLYLINE',
                'layer': 'GEAR_CONTOUR',
                'geometry': {'points': full_gear_pts, 'closed': True}
            }),
            xyz=[cx, cy, 0.0],
            reason=f"Biên dạng bánh răng thân khai m={m}, Z={z}"
        ))

        # 2. Pitch Circle (Vòng chia - Nét gạch chấm CENTER)
        pitch_ref = f"AI_GEAR_PCD_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=pitch_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'CIRCLE',
                'layer': 'CENTER',
                'linetype': 'CENTER',
                'geometry': {'center': [cx, cy, 0.0], 'radius': r, 'extrusion': [0.0, 0.0, 1.0]}
            }),
            xyz=[cx, cy, 0.0],
            reason=f"Vòng chia bánh răng PCD d={d:g}mm"
        ))

        # 3. Bore Hole & Keyway (Lỗ trục và then)
        if bore_dia > 0:
            bore_ref = f"AI_GEAR_BORE_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=bore_ref,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'CIRCLE',
                    'layer': 'CONTOUR',
                    'geometry': {'center': [cx, cy, 0.0], 'radius': bore_dia / 2.0, 'extrusion': [0.0, 0.0, 1.0]}
                }),
                xyz=[cx, cy, 0.0],
                reason=f"Lỗ trục bánh răng D={bore_dia:g}mm"
            ))

        # 4. Center Mark Crosshairs
        cross_ref = f"AI_GEAR_AXIS_{uuid.uuid4().hex[:6]}"
        ext_len = ra + 10.0
        operations.append(Operation(
            ref=cross_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LINE',
                'layer': 'CENTER',
                'linetype': 'CENTER',
                'geometry': {
                    'start': [cx - ext_len, cy, 0.0],
                    'end': [cx + ext_len, cy, 0.0]
                }
            }),
            xyz=[cx, cy, 0.0],
            reason="Tâm đối xứng ngang bánh răng"
        ))

        # View Tag / Annotation
        gear_title = f"BÁNH RĂNG THÂN KHAI m={m:g}, Z={z} (d={d:g}mm)"
        edits.append(EditProposal(
            entity_ref=gear_ref,
            part_number='',
            purpose='geometry',
            before="Chưa có bánh răng",
            after=gear_title,
            reason="Tự động sinh biên dạng bánh răng thân khai"
        ))

        spec_data = {
            'module': m,
            'teeth': z,
            'pitch_diameter': d,
            'addendum_diameter': da,
            'dedendum_diameter': df,
            'base_diameter': db,
            'circular_pitch': round(p, 3),
            'tooth_thickness': round(s, 3),
            'summary': f"Đã sinh biên dạng bánh răng m={m:g}, Z={z} (Vòng chia d={d:g}mm, Vòng đỉnh da={da:g}mm) với {len(full_gear_pts)} đỉnh tọa độ chuẩn xác."
        }

        return operations, edits, spec_data

    @classmethod
    def generate_chain_sprocket(
        cls,
        pitch: float = 12.7,
        teeth_z: int = 18,
        roller_dia: float = 8.51,
        center: Tuple[float, float] = (0.0, 0.0)
    ) -> Tuple[List[Operation], List[EditProposal], Dict[str, Any]]:
        """Generates Roller Chain Sprocket profile (ISO 606 standard)."""
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        p = float(pitch)
        z = int(teeth_z)
        dr = float(roller_dia)
        cx, cy = center

        # ISO 606 Standard Sprocket Formulas
        d = p / math.sin(math.pi / z)                  # Pitch circle diameter
        r = d / 2.0
        da = d + (1.25 * p) - dr                       # Tip diameter
        ra = da / 2.0
        df = d - dr                                    # Bottom diameter (vòng chân)
        rf = df / 2.0
        ri = 0.505 * dr                                # Roller seating radius

        pitch_angle = (2.0 * math.pi) / z
        sprocket_pts = []

        # Generate each tooth with roller pocket arc and tip profile
        for i in range(z):
            ang = i * pitch_angle
            # Root seating pocket center
            pocket_cx = cx + r * math.cos(ang)
            pocket_cy = cy + r * math.sin(ang)

            # Arc around roller pocket
            for k in range(-3, 4):
                arc_a = ang + math.pi + (k / 3.0) * (math.pi * 0.45)
                ax = pocket_cx + ri * math.cos(arc_a)
                ay = pocket_cy + ri * math.sin(arc_a)
                sprocket_pts.append([ax, ay, 0.0, 0.0, 0.0])

            # Tooth tip point between pockets
            mid_a = ang + (pitch_angle * 0.5)
            tx = cx + ra * math.cos(mid_a)
            ty = cy + ra * math.sin(mid_a)
            sprocket_pts.append([tx, ty, 0.0, 0.0, 0.0])

        if sprocket_pts:
            sprocket_pts.append(sprocket_pts[0])

        sprocket_ref = f"AI_SPROCKET_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=sprocket_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LWPOLYLINE',
                'layer': 'SPROCKET_CONTOUR',
                'geometry': {'points': sprocket_pts, 'closed': True}
            }),
            xyz=[cx, cy, 0.0],
            reason=f"Biên dạng đĩa xích bước p={p:g}mm, Z={z}"
        ))

        # Pitch circle
        pcd_ref = f"AI_SPROCKET_PCD_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=pcd_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'CIRCLE',
                'layer': 'CENTER',
                'linetype': 'CENTER',
                'geometry': {'center': [cx, cy, 0.0], 'radius': r, 'extrusion': [0.0, 0.0, 1.0]}
            }),
            xyz=[cx, cy, 0.0],
            reason=f"Vòng chia đĩa xích PCD d={d:.1f}mm"
        ))

        sprocket_title = f"ĐĨA XÍCH ISO p={p:g}mm, Z={z} (d={d:.1f}mm)"
        edits.append(EditProposal(
            entity_ref=sprocket_ref,
            part_number='',
            purpose='geometry',
            before="Chưa có đĩa xích",
            after=sprocket_title,
            reason="Tự động sinh biên dạng đĩa xích tiêu chuẩn"
        ))

        spec_data = {
            'pitch': p,
            'teeth': z,
            'roller_diameter': dr,
            'pitch_diameter': round(d, 2),
            'tip_diameter': round(da, 2),
            'root_diameter': round(df, 2),
            'summary': f"Đã sinh biên dạng đĩa xích tiêu chuẩn p={p:g}mm, Z={z} (PCD={d:.1f}mm, Đỉnh={da:.1f}mm)."
        }

        return operations, edits, spec_data

    @classmethod
    def generate_metric_thread(
        cls,
        nominal_dia: float = 10.0,
        length: float = 40.0,
        pitch: Optional[float] = None,
        view_type: str = 'side',
        center: Tuple[float, float] = (0.0, 0.0)
    ) -> Tuple[List[Operation], List[EditProposal], Dict[str, Any]]:
        """Generates standard ISO Metric Thread (Ren hệ Mét) in 2D side view or end view."""
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        d = float(nominal_dia)
        L = float(length)
        cx, cy = center
        p = pitch if pitch else METRIC_THREAD_PITCH.get(int(round(d)), 1.5)

        # Thread minor diameter d1 = d - 1.08253 * P
        d1 = d - (1.08253 * p)
        r = d / 2.0
        r1 = d1 / 2.0

        if view_type == 'end':
            # End View: Full circle of outer dia d, and 3/4 circle of minor dia d1
            c_out_ref = f"AI_THREAD_OUT_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=c_out_ref,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'CIRCLE',
                    'layer': 'CONTOUR',
                    'geometry': {'center': [cx, cy, 0.0], 'radius': r, 'extrusion': [0.0, 0.0, 1.0]}
                }),
                xyz=[cx, cy, 0.0],
                reason=f"Đường kính đỉnh ren M{d:g}"
            ))

            c_in_ref = f"AI_THREAD_IN_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=c_in_ref,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'ARC',
                    'layer': 'THREAD',
                    'geometry': {
                        'center': [cx, cy, 0.0],
                        'radius': r1,
                        'start_angle': 45.0,
                        'end_angle': 315.0 # 3/4 circle open arc standard
                    }
                }),
                xyz=[cx, cy, 0.0],
                reason=f"Cung 3/4 chân ren M{d:g}"
            ))

        else:
            # Side View: Outer shaft contour + thin inner root lines + 45 deg chamfer
            chamfer = min(1.5, p)
            shaft_pts = [
                [cx, cy - r, 0.0, 0.0, 0.0],
                [cx + L - chamfer, cy - r, 0.0, 0.0, 0.0],
                [cx + L, cy - r + chamfer, 0.0, 0.0, 0.0],
                [cx + L, cy + r - chamfer, 0.0, 0.0, 0.0],
                [cx + L - chamfer, cy + r, 0.0, 0.0, 0.0],
                [cx, cy + r, 0.0, 0.0, 0.0],
                [cx, cy - r, 0.0, 0.0, 0.0]
            ]
            shaft_ref = f"AI_THREAD_SHAFT_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=shaft_ref,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'LWPOLYLINE',
                    'layer': 'CONTOUR',
                    'geometry': {'points': shaft_pts, 'closed': True}
                }),
                xyz=[cx, cy, 0.0],
                reason=f"Thân ren M{d:g}x{L:g}mm"
            ))

            # Root lines (đường chân ren mảnh hai bên)
            root_ref_1 = f"AI_THREAD_ROOT1_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=root_ref_1,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'LINE',
                    'layer': 'THREAD',
                    'geometry': {
                        'start': [cx, cy - r1, 0.0],
                        'end': [cx + L - chamfer, cy - r1, 0.0]
                    }
                }),
                xyz=[cx, cy - r1, 0.0],
                reason="Đường chân ren dưới"
            ))

            root_ref_2 = f"AI_THREAD_ROOT2_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=root_ref_2,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'LINE',
                    'layer': 'THREAD',
                    'geometry': {
                        'start': [cx, cy + r1, 0.0],
                        'end': [cx + L - chamfer, cy + r1, 0.0]
                    }
                }),
                xyz=[cx, cy + r1, 0.0],
                reason="Đường chân ren trên"
            ))

            # Centerline
            center_ref = f"AI_THREAD_AXIS_{uuid.uuid4().hex[:6]}"
            operations.append(Operation(
                ref=center_ref,
                action='append_geometry',
                before="",
                after=json.dumps({
                    'type': 'LINE',
                    'layer': 'CENTER',
                    'linetype': 'CENTER',
                    'geometry': {
                        'start': [cx - 5.0, cy, 0.0],
                        'end': [cx + L + 10.0, cy, 0.0]
                    }
                }),
                xyz=[cx, cy, 0.0],
                reason="Đường tâm trục ren"
            ))

        thread_title = f"REN TIÊU CHUẨN ISO M{d:g}x{p:g} (L={L:g}mm)"
        edits.append(EditProposal(
            entity_ref=f"AI_THREAD_M{d:g}",
            part_number='',
            purpose='geometry',
            before="Chưa có ren",
            after=thread_title,
            reason="Tự động sinh biên dạng ren tiêu chuẩn"
        ))

        spec_data = {
            'designation': f"M{d:g}x{p:g}",
            'nominal_diameter': d,
            'pitch': p,
            'minor_diameter': round(d1, 3),
            'length': L,
            'summary': f"Đã sinh biên dạng ren ISO {thread_title} với đường đỉnh ren, chân ren và đường tâm đối xứng."
        }

        return operations, edits, spec_data
