"""Annotation Collision Avoidance & Auto-Reposition Service.
When CAD dimensions shrink or geometric parts shift closer, annotations
(TEXT, MTEXT, LEADER balloons, and DIMENSION values) can overlap.
This engine detects collisions and repositions annotations smoothly:
1. Detects text-on-text, text-on-leader, and text-on-line intersections.
2. For shrunken dimensions where the text exceeds available space between witness lines,
   automatically moves the text outside the dimension line with a leader extension.
3. Calculates non-overlapping repulsion offsets (nudging) to clear cluttered regions.
"""

import json
import math
import logging
from typing import Any, Dict, List, Optional, Tuple
from cad.edit_engine import Operation
from backend.services.change_service import EditProposal

LOG = logging.getLogger(__name__)


def get_entity_pos(entity: Dict[str, Any]) -> Optional[List[float]]:
    """Extracts valid [x, y, z] insertion coordinates for an entity."""
    etype = entity.get('type')
    g = entity.get('geometry')
    if etype == 'DIMENSION' and isinstance(g, dict):
        tmp = g.get('text_midpoint')
        if tmp and (abs(float(tmp[0])) > 1e-4 or abs(float(tmp[1])) > 1e-4):
            return [float(tmp[0]), float(tmp[1]), float(tmp[2]) if len(tmp) > 2 else 0.0]
        dp = g.get('defpoint')
        dp2 = g.get('defpoint2')
        dp3 = g.get('defpoint3')
        if dp2 and dp3:
            if abs(dp2[1] - dp3[1]) <= abs(dp2[0] - dp3[0]):
                # Horizontal
                x_mid = (dp2[0] + dp3[0]) / 2.0
                y_mid = dp[1] if dp else dp2[1]
                return [float(x_mid), float(y_mid), 0.0]
            else:
                # Vertical
                x_mid = dp[0] if dp else dp2[0]
                y_mid = (dp2[1] + dp3[1]) / 2.0
                return [float(x_mid), float(y_mid), 0.0]

    if isinstance(g, dict):
        p = g.get('insert') or g.get('point') or g.get('start') or g.get('position')
        if p and (abs(float(p[0])) > 1e-4 or abs(float(p[1])) > 1e-4):
            return [float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0]
            
    tp = entity.get('text_placement')
    if isinstance(tp, dict):
        p = tp.get('anchor') or tp.get('insert') or tp.get('point') or tp.get('position')
        if p and (abs(float(p[0])) > 1e-4 or abs(float(p[1])) > 1e-4):
            return [float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0]

    p = entity.get('position') or entity.get('insert') or entity.get('point')
    if p and (abs(float(p[0])) > 1e-4 or abs(float(p[1])) > 1e-4):
        return [float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0]

    return None


def is_balloon_or_callout(entity: Dict[str, Any]) -> bool:
    """Identifies item callout numbers (e.g. 01, 02, 1..99) that must NEVER be moved away from balloons."""
    raw_text = str(entity.get('text') or entity.get('raw_text') or entity.get('plain_text') or '').strip()
    import re
    # Strip MTEXT formatting tags
    clean_text = re.sub(r'[{}\\][a-zA-Z0-9^~|;=,.\-+*# ]*;?', '', raw_text)
    clean_text = re.sub(r'%%[a-zA-Z0-9]', '', clean_text).strip()
    if not clean_text:
        clean_text = raw_text.split(';')[-1].replace('}', '').replace('{', '').strip()

    layer = str(entity.get('layer', '')).lower()
    
    # 1. Any layer designated for balloons / callouts (layer 'from' is standard for cart assembly balloons)
    if any(k in layer for k in ('from', 'ball', 'callout', 'stt', 'item', 'pos', 'tag', 'so_ct', 'chitiet')):
        return True

    # 2. Pure item numbers (01, 02, 1, 2, ... 999)
    if clean_text.isdigit() and len(clean_text) <= 3:
        return True

    # 3. Short alphanumeric hardware / part callouts (e.g. M8, C1, CT1)
    if len(clean_text) <= 4 and clean_text.isalnum():
        return True

    return False


def estimate_text_bbox(entity: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    """Estimates [min_x, min_y, max_x, max_y] for a TEXT, MTEXT, or DIMENSION entity. Returns None if no real position."""
    pos = get_entity_pos(entity)
    if not pos:
        return None
    px, py = pos[0], pos[1]
    
    import re
    etype = entity.get('type')
    if etype == 'DIMENSION':
        dim_h = float(entity.get('dimtxt') or 2.5) * float(entity.get('dimscale') or 1.0)
        dim_text = str((entity.get('geometry') or {}).get('text') or entity.get('text') or '')
        if not dim_text or dim_text in ('', '<>', '%%C<>'):
            val = entity.get('scaled_measurement') or entity.get('measurement') or 0.0
            dim_text = f"{float(val):g}"
        clean_text = re.sub(r'[{}\\][a-zA-Z0-9^~|;=,.\-+*# ]*;?', '', dim_text)
        clean_text = re.sub(r'%%[a-zA-Z0-9]', '', clean_text).strip()
        width = max(1, len(clean_text)) * dim_h * 0.75 + 4.0
        return (px - width / 2.0, py - dim_h / 2.0, px + width / 2.0, py + dim_h / 2.0)

    # Text height & content length
    height = float(entity.get('height') or (entity.get('geometry') or {}).get('height') or (entity.get('text_placement') or {}).get('height') or 2.5)
    text_content = str(entity.get('text') or entity.get('raw_text') or entity.get('plain_text') or '')
    char_count = max(1, len(text_content))
    
    # In mechanical CAD drawings, text character width is typically 0.65 to 0.75 * height
    width = float((entity.get('geometry') or {}).get('width') or (char_count * height * 0.72))
    
    rotation_deg = float(entity.get('rotation') or (entity.get('geometry') or {}).get('rotation') or 0.0)
    rad = math.radians(rotation_deg)
    
    # 4 corners before rotation
    corners = [
        (0.0, 0.0),
        (width, 0.0),
        (width, height),
        (0.0, height)
    ]
    
    # Rotate and translate
    cos_r = math.cos(rad)
    sin_r = math.sin(rad)
    
    transformed_x = []
    transformed_y = []
    for cx, cy in corners:
        rx = cx * cos_r - cy * sin_r + px
        ry = cx * sin_r + cy * cos_r + py
        transformed_x.append(rx)
        transformed_y.append(ry)
        
    return (min(transformed_x), min(transformed_y), max(transformed_x), max(transformed_y))


def bboxes_intersect(b1: Tuple[float, float, float, float], b2: Tuple[float, float, float, float], margin: float = 1.0) -> bool:
    """Checks if two AABB bounding boxes overlap with an optional buffer margin."""
    return not (
        b1[2] + margin < b2[0] or  # b1 is to the left of b2
        b1[0] - margin > b2[2] or  # b1 is to the right of b2
        b1[3] + margin < b2[1] or  # b1 is below b2
        b1[1] - margin > b2[3]     # b1 is above b2
    )


class AnnotationCollisionResolver:
    """Resolves overlapping text, leader balloons, and dimension text crowding."""

    @classmethod
    def resolve_sheet_collisions(
        cls,
        sheet_entities: List[Dict[str, Any]],
        modified_refs: set,
        sheet_id: str = "",
        min_clearance: float = 2.0,
        target_sheets: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Operation], List[EditProposal]]:
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        # If target sheets provided, restrict collision avoidance strictly to target sheets
        if target_sheets:
            filtered_entities = []
            for e in sheet_entities:
                pos = get_entity_pos(e)
                if not pos:
                    continue
                in_target = False
                for ts in target_sheets:
                    bbox = ts.get('bbox')
                    if bbox and len(bbox) >= 4:
                        if (bbox[0] - 50.0 <= pos[0] <= bbox[2] + 50.0 and
                            bbox[1] - 50.0 <= pos[1] <= bbox[3] + 50.0):
                            in_target = True
                            break
                if in_target:
                    filtered_entities.append(e)
            sheet_entities = filtered_entities

        # 1. Gather all text and dimension entities in this sheet
        text_entities: List[Dict[str, Any]] = []
        dim_entities: List[Dict[str, Any]] = []
        leader_entities: List[Dict[str, Any]] = []
        
        for e in sheet_entities:
            etype = e.get('type')
            ref = e.get('ref', '')
            if not ref or '/' in ref:
                continue
            if etype in ('TEXT', 'MTEXT'):
                text_entities.append(e)
            elif etype == 'DIMENSION':
                dim_type = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                if dim_type in (0, 1):
                    dim_entities.append(e)
            elif etype in ('LEADER', 'MULTILEADER'):
                leader_entities.append(e)

        # 2. Check DIMENSION text fit:
        # If dimension measurement is too tight for text, flip dimension text to outside
        for d in dim_entities:
            dg = d.get('geometry', {})
            d_ref = d.get('ref', '')
            if 'defpoint2' not in dg or 'defpoint3' not in dg:
                continue
                
            p2 = dg['defpoint2']
            p3 = dg['defpoint3']
            meas_dist = math.hypot(p2[0] - p3[0], p2[1] - p3[1])
            
            # Text length & height
            dim_val = d.get('scaled_measurement') or d.get('measurement') or meas_dist
            text_str = f"{float(dim_val):g}"
            char_len = len(text_str)
            text_h = float(d.get('dimtxt') or 2.5)
            required_space = char_len * text_h * 0.75 + 2 * (float(d.get('dimasz') or 2.5) * 1.5)
            
            # If distance is too small to fit the text inside witness lines:
            if meas_dist < required_space and 'text_midpoint' in dg:
                tmp = dg.get('text_midpoint')
                if tmp:
                    # Direction of dimension line
                    dx = p2[0] - p3[0]
                    dy = p2[1] - p3[1]
                    dist = math.hypot(dx, dy)
                    if dist > 1e-4:
                        ux = dx / dist
                        uy = dy / dist
                        
                        # Move text outside of defpoint2 along dimension line
                        offset_dist = (required_space * 0.6) + min_clearance
                        new_text_pos = [
                            round(p2[0] + ux * offset_dist, 4),
                            round(p2[1] + uy * offset_dist, 4),
                            tmp[2] if len(tmp) > 2 else 0.0
                        ]
                        
                        if d_ref not in modified_refs:
                            modified_refs.add(d_ref)
                            new_dg = dict(dg)
                            new_dg['text_midpoint'] = new_text_pos
                            operations.append(Operation(
                                ref=d_ref,
                                action='replace_geometry',
                                before=json.dumps(dg),
                                after=json.dumps(new_dg),
                                xyz=new_text_pos,
                                reason=f"Tự động dời chữ kích thước {text_str} ra ngoài chân gióng tránh đè nét khi co ngắn"
                            ))
                            edits.append(EditProposal(
                                entity_ref=d_ref,
                                part_number='',
                                purpose='annotation',
                                before=f"Chữ đè nét ({meas_dist:g}mm)",
                                after=f"Dời ra ngoài (+{offset_dist:g}mm)",
                                reason="Tự động chống đè nét kích thước hẹp"
                            ))

        # 3. Text-to-Text, Dimension & Leader Collision Detection & Repulsion
        # Include TEXT, MTEXT, and DIMENSION entities so dimension texts do not collide
        valid_text_pairs = []
        for t in text_entities + dim_entities:
            if is_balloon_or_callout(t):
                continue
            bb = estimate_text_bbox(t)
            if bb is not None:
                valid_text_pairs.append((t, bb))

        if len(valid_text_pairs) >= 2:
            import copy
            moved_indices = set()
            
            for i in range(len(valid_text_pairs)):
                t_i, bb_i = valid_text_pairs[i]
                for j in range(i + 1, len(valid_text_pairs)):
                    t_j, bb_j = valid_text_pairs[j]
                    # Collision avoidance applies if at least one entity is part of the edit or targets
                    if t_i.get('ref') not in modified_refs and t_j.get('ref') not in modified_refs:
                        continue

                    if bboxes_intersect(bb_i, bb_j, margin=min_clearance):
                        # Collision detected between text i and text j!
                        is_dim_i = t_i.get('type') == 'DIMENSION'
                        is_dim_j = t_j.get('type') == 'DIMENSION'
                        if is_dim_i and is_dim_j:
                            dg_i = t_i.get('geometry', {})
                            dg_j = t_j.get('geometry', {})
                            dp2_i = dg_i.get('defpoint2', [0, 0])
                            dp3_i = dg_i.get('defpoint3', [0, 0])
                            dp2_j = dg_j.get('defpoint2', [0, 0])
                            dp3_j = dg_j.get('defpoint3', [0, 0])
                            is_vert_i = abs(dp2_i[1] - dp3_i[1]) > abs(dp2_i[0] - dp3_i[0])
                            is_vert_j = abs(dp2_j[1] - dp3_j[1]) > abs(dp2_j[0] - dp3_j[0])

                            # Nếu cả 2 đều là đường kích thước song song (cùng là vertical hoặc cùng là horizontal)
                            # nằm trên 2 đường chân gióng khác nhau: theo chuẩn vẽ kỹ thuật cơ khí, chữ số
                            # của chúng PHẢI NẰM NGAY VỚI NHAU (cùng cao độ Y), TUYỆT ĐỐI không dời so le lệch hàng.
                            if is_vert_i and is_vert_j:
                                dp_i = dg_i.get('defpoint', dp2_i)
                                dp_j = dg_j.get('defpoint', dp2_j)
                                if abs(dp_i[0] - dp_j[0]) > 2.0:
                                    continue  # Hai đường đứng song song cạnh nhau -> giữ nguyên gióng ngang
                            elif (not is_vert_i) and (not is_vert_j):
                                dp_i = dg_i.get('defpoint', dp2_i)
                                dp_j = dg_j.get('defpoint', dp2_j)
                                if abs(dp_i[1] - dp_j[1]) > 2.0:
                                    continue  # Hai đường ngang song song cạnh nhau -> giữ nguyên gióng thẳng cột

                            span_i = math.hypot(dp2_i[0] - dp3_i[0], dp2_i[1] - dp3_i[1])
                            span_j = math.hypot(dp2_j[0] - dp3_j[0], dp2_j[1] - dp3_j[1])
                            target_idx = i if span_i >= span_j else j
                        elif is_dim_i:
                            target_idx = i
                        elif is_dim_j:
                            target_idx = j
                        else:
                            target_idx = j if j not in moved_indices else i

                        if target_idx in moved_indices:
                            continue
                            
                        target_e, b_tgt = valid_text_pairs[target_idx]
                        t_ref = target_e.get('ref', '')
                        if t_ref in modified_refs and target_e.get('type') != 'DIMENSION':
                            continue
                            
                        # Compute shift vector away from other text
                        _, b_other = valid_text_pairs[i if target_idx == j else j]
                        
                        center_tgt_y = (b_tgt[1] + b_tgt[3]) / 2.0
                        center_oth_y = (b_other[1] + b_other[3]) / 2.0
                        
                        pos = get_entity_pos(target_e)
                        if not pos or (abs(pos[0]) < 1e-4 and abs(pos[1]) < 1e-4):
                            continue

                        if target_e.get('type') == 'DIMENSION':
                            dg = target_e.get('geometry', {})
                            new_dg = copy.deepcopy(dg)
                            dp = list(dg.get('defpoint', [0, 0, 0]))
                            dp2 = list(dg.get('defpoint2', [0, 0, 0]))
                            dp3 = list(dg.get('defpoint3', [0, 0, 0]))
                            is_horiz = abs(dp2[1] - dp3[1]) <= abs(dp2[0] - dp3[0])
                            dim_h = float(target_e.get('dimtxt') or 2.5) * float(target_e.get('dimscale') or 1.0)
                            
                            if is_horiz:
                                # Push dimension line and text outward in Y to clear
                                shift_y = (abs(b_other[3] - b_other[1]) + dim_h + min_clearance + 18.0)
                                target_y = round(b_other[3] + shift_y if center_tgt_y >= center_oth_y else b_other[1] - shift_y, 4)
                                new_dg['defpoint'][1] = target_y
                                new_dg['text_midpoint'] = [pos[0], target_y, pos[2] if len(pos) > 2 else 0.0]
                            else:
                                shift_x = (abs(b_other[2] - b_other[0]) + dim_h + min_clearance + 18.0)
                                target_x = round(b_other[2] + shift_x if pos[0] >= (b_other[0] + b_other[2]) / 2.0 else b_other[0] - shift_x, 4)
                                new_dg['defpoint'][0] = target_x
                                new_dg['text_midpoint'] = [target_x, pos[1], pos[2] if len(pos) > 2 else 0.0]

                            modified_refs.add(t_ref)
                            moved_indices.add(target_idx)
                            operations.append(Operation(
                                ref=t_ref,
                                action='replace_geometry',
                                before=json.dumps(dg),
                                after=json.dumps(new_dg),
                                xyz=new_dg['defpoint'],
                                reason=f"Tự động nâng/dời đường kích thước tránh va chạm đè nét trên tờ #{sheet_id}"
                            ))
                            edits.append(EditProposal(
                                entity_ref=t_ref,
                                part_number='',
                                purpose='annotation',
                                before="Va chạm đè nét kích thước",
                                after="Nâng cao độ đường kích thước (+khoảng hở chuẩn)",
                                reason="Tự động chống va chạm nét kích thước"
                            ))
                        else:
                            text_h = float(target_e.get('height') or (target_e.get('geometry') or {}).get('height') or 2.5)
                            shift_amount = (text_h * 1.3) + min_clearance
                            shift_y = shift_amount if center_tgt_y >= center_oth_y else -shift_amount
                            new_pos = [round(pos[0], 4), round(pos[1] + shift_y, 4), pos[2] if len(pos) > 2 else 0.0]
                            
                            modified_refs.add(t_ref)
                            moved_indices.add(target_idx)
                            
                            operations.append(Operation(
                                ref=t_ref,
                                action='move_text',
                                before=json.dumps(pos),
                                after=json.dumps(new_pos),
                                xyz=new_pos,
                                reason=f"Tự động dời vị trí ghi chú tránh đè nét chữ trên tờ #{sheet_id}"
                            ))
                            edits.append(EditProposal(
                                entity_ref=t_ref,
                                part_number='',
                                purpose='annotation',
                                before=f"Tọa độ Y: {pos[1]:g}",
                                after=f"Tọa độ Y: {new_pos[1]:g}",
                                reason="Tự động dời ghi chú chống va chạm nét chữ"
                            ))

        # 4. Dimension Text-to-Arrow Collision Avoidance (e.g. cross-brace text under vertical thickness arrow)
        for d in dim_entities:
            d_ref = d.get('ref', '')
            dg = d.get('geometry', {})
            dp = dg.get('defpoint')
            dp2 = dg.get('defpoint2')
            dp3 = dg.get('defpoint3')
            if not dp or not dp2 or not dp3:
                continue
            d_pos = get_entity_pos(d)
            if not d_pos:
                continue
            is_horiz = abs(dp2[1] - dp3[1]) <= abs(dp2[0] - dp3[0])
            if not is_horiz:
                continue

            # Check if any perpendicular (vertical) dimension arrow lies right at this horizontal text
            for other_d in dim_entities:
                if other_d.get('ref') == d_ref:
                    continue
                o_dg = other_d.get('geometry', {})
                o_dp = o_dg.get('defpoint')
                o_dp2 = o_dg.get('defpoint2')
                o_dp3 = o_dg.get('defpoint3')
                if not o_dp or not o_dp2 or not o_dp3:
                    continue
                o_is_vert = abs(o_dp2[0] - o_dp3[0]) <= abs(o_dp2[1] - o_dp3[1])
                if not o_is_vert:
                    continue
                
                # Check arrow positions of vertical dimension:
                # Vertical dimension line is at x = o_dp[0]. Extension points are at y = o_dp2[1], o_dp3[1]
                arrow_x = o_dp[0]
                arrow_y1 = o_dp2[1]
                arrow_y2 = o_dp3[1]
                
                for arr_y in (arrow_y1, arrow_y2):
                    dist_to_text = math.hypot(d_pos[0] - arrow_x, d_pos[1] - arr_y)
                    if dist_to_text < 20.0:  # Collision or near-collision with arrowhead!
                        # Shift horizontal dimension text midpoint to center between dp2 and dp3 or away from arrow
                        xc_dim = (dp2[0] + dp3[0]) / 2.0
                        if abs(xc_dim - arrow_x) > 25.0:
                            new_text_x = round(xc_dim, 4)
                        else:
                            # Shift away from arrow along X by 30mm
                            shift_dir = 1.0 if d_pos[0] >= arrow_x else -1.0
                            new_text_x = round(arrow_x + shift_dir * 30.0, 4)
                        
                        import copy
                        new_dg = copy.deepcopy(dg)
                        new_dg['text_midpoint'] = [new_text_x, d_pos[1], d_pos[2] if len(d_pos) > 2 else 0.0]
                        modified_refs.add(d_ref)
                        operations.append(Operation(
                            ref=d_ref,
                            action='replace_geometry',
                            before=json.dumps(dg),
                            after=json.dumps(new_dg),
                            xyz=new_dg['text_midpoint'],
                            reason=f"Tự động dời chữ kích thước tránh đè mũi tên kích thước lân cận trên tờ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=d_ref,
                            part_number='',
                            purpose='annotation',
                            before="Chữ đè mũi tên kích thước",
                            after=f"Căn giữa/dời cách mũi tên ({new_text_x:g})",
                            reason="Tự động chống đè mũi tên kích thước"
                        ))
                        break

        return operations, edits

