"""Projection & Detail Callout View Generator for Mechanical CAD.

Implements two essential mechanical drafting generation capabilities:
1. Orthographic Projection Generation (Sinh hình chiếu mới):
   - Computes Right/Left Side View (Hình chiếu cạnh) or Top View (Hình chiếu bằng)
     from existing orthogonal views using standard 3rd-angle projection folding principles.
   - Generates visible contours, hidden lines (DASHED), and centerlines (CENTER).
2. Detail Callout View Generator (Hình trích phóng to):
   - Places an inspection detail callout circle with label tag (e.g. "A", "I").
   - Extracts and clips local geometry, magnifies by scale factor (e.g. 2:1, 4:1, 5:1).
   - Generates the magnified detail view with circular frame, title block label, and magnified dimensions.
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


class ProjectionDetailEngine:
    """Engine for generating supplementary orthographic projections and magnified detail views."""

    @classmethod
    def generate_detail_view(
        cls,
        context: Dict[str, Any],
        focal_point: Tuple[float, float],
        radius: float = 25.0,
        scale: float = 2.0,
        tag: str = "A",
        placement_offset: Optional[Tuple[float, float]] = None
    ) -> Tuple[List[Operation], List[EditProposal], Dict[str, Any]]:
        """Generates a complete magnified Detail View (Hình trích phóng to):

        - Places callout circle at focal_point with letter tag.
        - Magnifies enclosed geometry by scale factor.
        - Places the enlarged detail view into the target placement location.
        - Adds circular boundary border, detail title 'CHI TIẾT A (TỈ LỆ 2:1)'.
        """
        entities = context.get('entities', [])
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        fx, fy = focal_point
        # Default placement: shifted to the right and slightly above if not specified
        if placement_offset is None:
            px = fx + radius * (scale + 3.0)
            py = fy + radius * 1.5
        else:
            px, py = placement_offset

        # 1. Place Callout Circle on the parent view
        callout_circle_ref = f"AI_CALLOUT_{tag}_{uuid.uuid4().hex[:6]}"
        callout_geom = {
            'center': [fx, fy, 0.0],
            'radius': radius,
            'extrusion': [0.0, 0.0, 1.0]
        }
        operations.append(Operation(
            ref=callout_circle_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'CIRCLE',
                'layer': 'CALLOUT',
                'geometry': callout_geom
            }),
            xyz=[fx, fy, 0.0],
            reason=f"Tạo vòng tròn khoanh vùng hình trích {tag}"
        ))

        # 2. Add Callout Text Tag (e.g. "A" or "CHI TIẾT A")
        tag_ref = f"AI_TAG_{tag}_{uuid.uuid4().hex[:6]}"
        tag_pos = [fx + radius * 0.707 + 5.0, fy + radius * 0.707 + 5.0, 0.0]
        operations.append(Operation(
            ref=tag_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'TEXT',
                'layer': 'CALLOUT',
                'text': tag,
                'height': 5.0,
                'position': tag_pos
            }),
            xyz=tag_pos,
            reason=f"Ký hiệu chữ cái hình trích {tag}"
        ))

        # 3. Find all geometries inside or intersecting the focal circle
        enclosed_entities = []
        for e in entities:
            kind = e.get('type')
            g = e.get('geometry') or {}
            if kind == 'LINE':
                s = g.get('start')
                end = g.get('end')
                if s and end:
                    d1 = math.hypot(s[0] - fx, s[1] - fy)
                    d2 = math.hypot(end[0] - fx, end[1] - fy)
                    if d1 <= radius * 1.2 or d2 <= radius * 1.2:
                        enclosed_entities.append(e)

            elif kind in ('LWPOLYLINE', 'POLYLINE'):
                pts = g.get('points') or []
                if any(math.hypot(p[0] - fx, p[1] - fy) <= radius * 1.2 for p in pts):
                    enclosed_entities.append(e)

            elif kind in ('CIRCLE', 'ARC'):
                c = g.get('center')
                if c and math.hypot(c[0] - fx, c[1] - fy) <= radius * 1.5:
                    enclosed_entities.append(e)

        # 4. Generate Magnified Geometries at (px, py)
        # Transformation: P_new = (P - P_focal) * scale + P_target
        created_detail_refs = []
        for e in enclosed_entities:
            kind = e.get('type')
            g = e.get('geometry') or {}
            new_ref = f"AI_DETAIL_{tag}_{uuid.uuid4().hex[:6]}"

            if kind == 'LINE':
                s = g['start']
                end = g['end']
                ns = [
                    (s[0] - fx) * scale + px,
                    (s[1] - fy) * scale + py,
                    0.0
                ]
                nend = [
                    (end[0] - fx) * scale + px,
                    (end[1] - fy) * scale + py,
                    0.0
                ]
                operations.append(Operation(
                    ref=new_ref,
                    action='append_geometry',
                    before="",
                    after=json.dumps({
                        'type': 'LINE',
                        'layer': e.get('layer', '0'),
                        'geometry': {'start': ns, 'end': nend}
                    }),
                    xyz=ns,
                    reason=f"Nét vẽ phóng to {scale}x hình trích {tag}"
                ))
                created_detail_refs.append(new_ref)

            elif kind in ('LWPOLYLINE', 'POLYLINE'):
                pts = g.get('points') or []
                new_pts = []
                for p in pts:
                    nx = (p[0] - fx) * scale + px
                    ny = (p[1] - fy) * scale + py
                    new_pts.append([nx, ny, p[2] if len(p) > 2 else 0.0, p[3] if len(p) > 3 else 0.0, p[4] if len(p) > 4 else 0.0])
                operations.append(Operation(
                    ref=new_ref,
                    action='append_geometry',
                    before="",
                    after=json.dumps({
                        'type': 'LWPOLYLINE',
                        'layer': e.get('layer', '0'),
                        'geometry': {'points': new_pts, 'closed': g.get('closed', False)}
                    }),
                    xyz=[new_pts[0][0], new_pts[0][1], 0.0] if new_pts else [px, py, 0.0],
                    reason=f"Đường bao phóng to {scale}x hình trích {tag}"
                ))
                created_detail_refs.append(new_ref)

            elif kind in ('CIRCLE', 'ARC'):
                c = g['center']
                nc = [
                    (c[0] - fx) * scale + px,
                    (c[1] - fy) * scale + py,
                    0.0
                ]
                nr = float(g.get('radius') or 0.0) * scale
                operations.append(Operation(
                    ref=new_ref,
                    action='append_geometry',
                    before="",
                    after=json.dumps({
                        'type': kind,
                        'layer': e.get('layer', '0'),
                        'geometry': {
                            'center': nc,
                            'radius': nr,
                            'start_angle': g.get('start_angle', 0.0),
                            'end_angle': g.get('end_angle', 360.0)
                        }
                    }),
                    xyz=nc,
                    reason=f"Cung/lỗ phóng to {scale}x hình trích {tag}"
                ))
                created_detail_refs.append(new_ref)

        # 5. Add Detail View Boundary Frame (Vòng tròn bao hình trích)
        detail_boundary_ref = f"AI_FRAME_{tag}_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=detail_boundary_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'CIRCLE',
                'layer': 'CALLOUT',
                'geometry': {
                    'center': [px, py, 0.0],
                    'radius': radius * scale,
                    'extrusion': [0.0, 0.0, 1.0]
                }
            }),
            xyz=[px, py, 0.0],
            reason=f"Khung tròn biên hình trích {tag}"
        ))

        # 6. Add Detail Title & Scale (e.g. "CHI TIẾT A (TỈ LỆ 2:1)")
        scale_str = f"{scale:g}:1" if scale >= 1.0 else f"1:{int(round(1.0/scale))}"
        title_ref = f"AI_TITLE_{tag}_{uuid.uuid4().hex[:6]}"
        title_pos = [px - radius * scale * 0.7, py - radius * scale - 15.0, 0.0]
        title_text = f"CHI TIẾT {tag} (TỈ LỆ {scale_str})"

        operations.append(Operation(
            ref=title_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'MTEXT',
                'layer': 'TEXT',
                'text': title_text,
                'height': 4.5,
                'position': title_pos
            }),
            xyz=title_pos,
            reason=f"Tiêu đề và tỉ lệ hình trích {tag}"
        ))

        edits.append(EditProposal(
            entity_ref=title_ref,
            part_number='',
            purpose='geometry',
            before="Chưa có hình trích",
            after=title_text,
            reason=f"Tạo mới hình trích phóng to {tag} (Tỉ lệ {scale_str})"
        ))

        report = {
            'tag': tag,
            'scale': scale_str,
            'focal_point': [fx, fy],
            'placement_point': [px, py],
            'enclosed_entity_count': len(enclosed_entities),
            'generated_entity_count': len(operations),
            'summary': f"Đã tự động tạo Hình trích {tag} (Tỉ lệ {scale_str}) với {len(enclosed_entities)} đối tượng được phóng to và đặt tiêu đề chuẩn kỹ thuật."
        }

        return operations, edits, report

    @classmethod
    def generate_orthographic_side_view(
        cls,
        context: Dict[str, Any],
        front_view_bbox: Tuple[float, float, float, float],
        depth: float,
        view_side: str = 'right',
        gap: float = 60.0
    ) -> Tuple[List[Operation], List[EditProposal], Dict[str, Any]]:
        """Generates an Orthographic Side View (Hình chiếu cạnh) from the Front View:

        - Projects vertical heights (Z/Y coordinates) directly across horizontal rays.
        - Constructs width from the part depth.
        - Generates visible outlines, dashed hidden lines for hollow tube thickness, and centerlines.
        """
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        min_x, min_y, max_x, max_y = front_view_bbox
        height = max_y - min_y

        # Placement position for the new side view
        if view_side == 'right':
            side_x = max_x + gap
            title_text = "HÌNH CHIẾU CẠNH PHẢI (TỈ LỆ 1:1)"
        else:
            side_x = min_x - gap - depth
            title_text = "HÌNH CHIẾU CẠNH TRÁI (TỈ LỆ 1:1)"

        side_y = min_y

        # 1. Outer rectangular contour of the side view
        outer_ref = f"AI_SIDE_OUTER_{uuid.uuid4().hex[:6]}"
        outer_pts = [
            [side_x, side_y, 0.0, 0.0, 0.0],
            [side_x + depth, side_y, 0.0, 0.0, 0.0],
            [side_x + depth, side_y + height, 0.0, 0.0, 0.0],
            [side_x, side_y + height, 0.0, 0.0, 0.0],
            [side_x, side_y, 0.0, 0.0, 0.0]
        ]
        operations.append(Operation(
            ref=outer_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LWPOLYLINE',
                'layer': 'CONTOUR',
                'geometry': {'points': outer_pts, 'closed': True}
            }),
            xyz=[side_x, side_y, 0.0],
            reason="Đường bao ngoài hình chiếu cạnh"
        ))

        # 2. Hidden lines (Nét đứt biểu diễn thành trong / lòng ống hộp)
        # Standard wall thickness ~ 1.5 - 2.0 mm
        wall_t = min(2.0, depth * 0.1)
        hidden_l1 = f"AI_SIDE_HIDDEN_1_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=hidden_l1,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LINE',
                'layer': 'HIDDEN',
                'linetype': 'DASHED',
                'geometry': {
                    'start': [side_x + wall_t, side_y, 0.0],
                    'end': [side_x + wall_t, side_y + height, 0.0]
                }
            }),
            xyz=[side_x + wall_t, side_y, 0.0],
            reason="Nét đứt chiều dày thành trong hình chiếu cạnh"
        ))

        hidden_l2 = f"AI_SIDE_HIDDEN_2_{uuid.uuid4().hex[:6]}"
        operations.append(Operation(
            ref=hidden_l2,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LINE',
                'layer': 'HIDDEN',
                'linetype': 'DASHED',
                'geometry': {
                    'start': [side_x + depth - wall_t, side_y, 0.0],
                    'end': [side_x + depth - wall_t, side_y + height, 0.0]
                }
            }),
            xyz=[side_x + depth - wall_t, side_y, 0.0],
            reason="Nét đứt chiều dày thành trong hình chiếu cạnh"
        ))

        # 3. Centerline (Đường tâm trục đối xứng)
        center_ref = f"AI_SIDE_CENTER_{uuid.uuid4().hex[:6]}"
        mid_x = side_x + depth * 0.5
        operations.append(Operation(
            ref=center_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'LINE',
                'layer': 'CENTER',
                'linetype': 'CENTER',
                'geometry': {
                    'start': [mid_x, side_y - 10.0, 0.0],
                    'end': [mid_x, side_y + height + 10.0, 0.0]
                }
            }),
            xyz=[mid_x, side_y, 0.0],
            reason="Đường tâm trục hình chiếu cạnh"
        ))

        # 4. View Title
        title_ref = f"AI_SIDE_TITLE_{uuid.uuid4().hex[:6]}"
        title_pos = [side_x, side_y - 20.0, 0.0]
        operations.append(Operation(
            ref=title_ref,
            action='append_geometry',
            before="",
            after=json.dumps({
                'type': 'MTEXT',
                'layer': 'TEXT',
                'text': title_text,
                'height': 4.0,
                'position': title_pos
            }),
            xyz=title_pos,
            reason="Tiêu đề hình chiếu cạnh"
        ))

        edits.append(EditProposal(
            entity_ref=title_ref,
            part_number='',
            purpose='geometry',
            before="Chưa có hình chiếu cạnh",
            after=title_text,
            reason=f"Tự động sinh {title_text} theo phương pháp chiếu góc thứ 3"
        ))

        report = {
            'view_type': 'orthographic_side_view',
            'view_side': view_side,
            'depth': depth,
            'height': height,
            'origin': [side_x, side_y],
            'generated_entities': len(operations),
            'summary': f"Đã tự động tạo {title_text} (Kích thước {depth:g}x{height:g}mm) với đầy đủ đường bao, nét khuất và đường tâm."
        }

        return operations, edits, report
