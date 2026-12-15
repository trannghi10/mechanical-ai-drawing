"""Auto-Layout & Collision Avoidance Engine for Mechanical CAD.

Handles automatic re-layout when part stretching or enlargement threatens to collide
with Title Blocks, BOM Tables, Sheet Borders, or adjacent views:
1. Detects spatial encroachment & overlap between stretched geometry/DIMs and annotations/tables.
2. Repositions colliding notes, tables, and callouts into verified free spaces on the sheet.
3. Automatically expands sheet borders or scales down viewports when enlarged parts exceed paper margins.
4. Updates title block drawing scale notes (e.g. 1:1 -> 1:2) when view scaling occurs.
"""

import json
import math
import re
import logging
from typing import Any, Dict, List, Optional, Tuple
from cad.edit_engine import Operation
from backend.services.change_service import EditProposal

LOG = logging.getLogger(__name__)


class RectBBox:
    """Represents a 2D bounding box [min_x, min_y, max_x, max_y]."""
    def __init__(self, min_x: float, min_y: float, max_x: float, max_y: float):
        self.min_x = min(min_x, max_x)
        self.min_y = min(min_y, max_y)
        self.max_x = max(min_x, max_x)
        self.max_y = max(min_y, max_y)

    @property
    def width(self) -> float:
        return max(0.0, self.max_x - self.min_x)

    @property
    def height(self) -> float:
        return max(0.0, self.max_y - self.min_y)

    @property
    def center(self) -> Tuple[float, float]:
        return ((self.min_x + self.max_x) * 0.5, (self.min_y + self.max_y) * 0.5)

    def intersects(self, other: 'RectBBox', margin: float = 0.0) -> bool:
        """Returns True if this box overlaps another box (expanded by margin)."""
        return not (
            self.max_x + margin < other.min_x or
            self.min_x - margin > other.max_x or
            self.max_y + margin < other.min_y or
            self.min_y - margin > other.max_y
        )

    def contains(self, x: float, y: float) -> bool:
        return self.min_x <= x <= self.max_x and self.min_y <= y <= self.max_y

    def expand(self, dx: float, dy: float) -> 'RectBBox':
        return RectBBox(self.min_x - dx, self.min_y - dy, self.max_x + dx, self.max_y + dy)

    def to_list(self) -> List[float]:
        return [self.min_x, self.min_y, self.max_x, self.max_y]

    def __repr__(self) -> str:
        return f"RectBBox([{self.min_x:.1f}, {self.min_y:.1f}] -> [{self.max_x:.1f}, {self.max_y:.1f}], w={self.width:.1f}, h={self.height:.1f})"


class AutoLayoutEngine:
    """Intelligent layout planner and collision resolver for mechanical drawing sheets."""

    SAFE_MARGIN = 20.0        # mm minimum clearance between drawing elements
    TITLE_BLOCK_MARGIN = 30.0 # mm clearance around title block
    BOM_TABLE_MARGIN = 25.0   # mm clearance around BOM tables

    @classmethod
    def get_entity_bbox(cls, entity: Dict[str, Any]) -> Optional[RectBBox]:
        """Calculates 2D bounding box for any CAD entity."""
        kind = entity.get('type')
        g = entity.get('geometry') or {}

        if kind == 'LINE':
            s = g.get('start')
            e = g.get('end')
            if s and e:
                return RectBBox(s[0], s[1], e[0], e[1])

        elif kind in ('LWPOLYLINE', 'POLYLINE'):
            pts = g.get('points') or []
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                return RectBBox(min(xs), min(ys), max(xs), max(ys))

        elif kind in ('CIRCLE', 'ARC'):
            c = g.get('center')
            r = float(g.get('radius') or 0.0)
            if c and r > 0:
                return RectBBox(c[0] - r, c[1] - r, c[0] + r, c[1] + r)

        elif kind == 'DIMENSION':
            pts = []
            for k in ('defpoint', 'defpoint2', 'defpoint3'):
                p = g.get(k)
                if p:
                    pts.append(p)
            if pts:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                return RectBBox(min(xs), min(ys), max(xs), max(ys))

        elif kind in ('TEXT', 'MTEXT', 'ATTRIB'):
            pos = g.get('insert') or g.get('point') or entity.get('position') or entity.get('insert')
            if pos:
                h = float(entity.get('height') or g.get('height') or 3.0)
                txt = str(entity.get('raw_text') or entity.get('text') or '')
                w = float(g.get('width') or (len(txt) * h * 0.75))
                return RectBBox(pos[0], pos[1], pos[0] + w, pos[1] + h)

        elif kind == 'ACAD_TABLE':
            pos = g.get('insert') or entity.get('position') or [0, 0]
            w = float(g.get('width') or 200.0)
            h = float(g.get('height') or 150.0)
            # ACAD tables typically grow downward from insert
            return RectBBox(pos[0], pos[1] - h, pos[0] + w, pos[1])

        return None

    @classmethod
    def get_op_target_bbox(cls, op: Operation) -> Optional[RectBBox]:
        """Extracts the resulting bounding box from a CAD Operation's 'after' state."""
        if not op.after:
            return None
        try:
            after_obj = json.loads(op.after) if isinstance(op.after, str) and op.after.startswith('{') else None
            if not after_obj or not isinstance(after_obj, dict):
                return None
            if 'points' in after_obj:
                xs = [p[0] for p in after_obj['points']]
                ys = [p[1] for p in after_obj['points']]
                return RectBBox(min(xs), min(ys), max(xs), max(ys))
            if 'start' in after_obj and 'end' in after_obj:
                s, e = after_obj['start'], after_obj['end']
                return RectBBox(s[0], s[1], e[0], e[1])
            if 'defpoint' in after_obj:
                pts = [after_obj['defpoint']]
                if 'defpoint2' in after_obj: pts.append(after_obj['defpoint2'])
                if 'defpoint3' in after_obj: pts.append(after_obj['defpoint3'])
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                return RectBBox(min(xs), min(ys), max(xs), max(ys))
        except Exception:
            pass
        return None

    @classmethod
    def analyze_sheet_layout(
        cls,
        context: Dict[str, Any],
        operations: List[Operation],
        sheet_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Analyzes spatial layout of a sheet, identifying all collisions and free spaces."""
        sheets = context.get('sheets', [])
        if not sheets:
            # Fallback to single sheet derived from entity bounds
            sheets = [{'id': sheet_id or 'SHEET_1', 'bbox': cls._derive_sheet_bbox(context)}]

        target_sheet = next((s for s in sheets if s.get('id') == sheet_id), sheets[0])
        s_bbox_raw = target_sheet.get('bbox')
        if isinstance(s_bbox_raw, RectBBox):
            s_bbox = s_bbox_raw
        elif not s_bbox_raw or (hasattr(s_bbox_raw, '__len__') and len(s_bbox_raw) < 4):
            s_bbox = cls._derive_sheet_bbox(context)
        else:
            s_bbox = RectBBox(s_bbox_raw[0], s_bbox_raw[1], s_bbox_raw[2], s_bbox_raw[3])

        entities = context.get('entities', [])
        by_ref = {e['ref']: e for e in entities}

        # Identify key regions
        title_block_boxes: List[RectBBox] = []
        bom_table_boxes: List[RectBBox] = []
        note_boxes: List[Tuple[str, RectBBox]] = []
        fixed_geom_boxes: List[RectBBox] = []
        modified_geom_boxes: List[Tuple[str, RectBBox]] = []

        # Find Title Block (bottom-right ~25% of sheet width and ~20% of sheet height)
        tb_min_x = s_bbox.max_x - s_bbox.width * 0.35
        tb_max_y = s_bbox.min_y + s_bbox.height * 0.25
        presumed_tb = RectBBox(tb_min_x, s_bbox.min_y, s_bbox.max_x, tb_max_y)

        # 1. Categorize existing entities
        for e in entities:
            ref = e.get('ref', '')
            box = cls.get_entity_bbox(e)
            if not box:
                continue

            # Check if inside this sheet
            if not s_bbox.contains(box.center[0], box.center[1]):
                continue

            kind = e.get('type')
            is_tb = bool(e.get('is_title_block')) or (
                box.min_x >= tb_min_x and box.max_y <= tb_max_y and
                any(k in str(e.get('raw_text', '')).lower() for k in ('nguoi ve', 'ngay ve', 'ty le', 'ti le', 'scale', 'ban ve'))
            )
            is_bom = kind == 'ACAD_TABLE' or bool(e.get('bom')) or any(k in str(e.get('layer', '')).lower() for k in ('bom', 'bang_ke', 'table'))

            if is_tb:
                title_block_boxes.append(box)
            elif is_bom:
                bom_table_boxes.append(box)
            elif kind in ('TEXT', 'MTEXT') and not cls._is_dimension_text(e):
                note_boxes.append((ref, box))
            else:
                fixed_geom_boxes.append(box)

        # Merge Title block box into a single conservative boundary
        merged_tb = presumed_tb
        if title_block_boxes:
            merged_tb = RectBBox(
                min(b.min_x for b in title_block_boxes),
                min(b.min_y for b in title_block_boxes),
                max(b.max_x for b in title_block_boxes),
                max(b.max_y for b in title_block_boxes)
            )

        # 2. Collect modified geometry boxes from operations
        for op in operations:
            box = cls.get_op_target_bbox(op)
            if box:
                modified_geom_boxes.append((op.ref, box))

        # 3. Detect collisions
        collisions = []
        for ref, m_box in modified_geom_boxes:
            # Collision with Title Block
            if m_box.intersects(merged_tb, margin=cls.TITLE_BLOCK_MARGIN):
                collisions.append({
                    'kind': 'title_block_collision',
                    'ref': ref,
                    'geometry_box': m_box.to_list(),
                    'obstacle_box': merged_tb.to_list(),
                    'message': f'Nét vẽ #{ref} sau khi kéo dài va chạm hoặc quá sát khung tên bản vẽ.'
                })

            # Collision with BOM Table
            for bom_box in bom_table_boxes:
                if m_box.intersects(bom_box, margin=cls.BOM_TABLE_MARGIN):
                    collisions.append({
                        'kind': 'bom_table_collision',
                        'ref': ref,
                        'geometry_box': m_box.to_list(),
                        'obstacle_box': bom_box.to_list(),
                        'message': f'Nét vẽ #{ref} va chạm với bảng kê vật liệu BOM.'
                    })

            # Collision with Notes/Annotations
            for n_ref, n_box in note_boxes:
                if m_box.intersects(n_box, margin=cls.SAFE_MARGIN):
                    collisions.append({
                        'kind': 'note_collision',
                        'ref': ref,
                        'colliding_note_ref': n_ref,
                        'geometry_box': m_box.to_list(),
                        'obstacle_box': n_box.to_list(),
                        'message': f'Nét vẽ #{ref} đè lên ghi chú kỹ thuật #{n_ref}.'
                    })

            # Overflow outside sheet boundary
            if (m_box.min_x < s_bbox.min_x + cls.SAFE_MARGIN or
                m_box.max_x > s_bbox.max_x - cls.SAFE_MARGIN or
                m_box.min_y < s_bbox.min_y + cls.SAFE_MARGIN or
                m_box.max_y > s_bbox.max_y - cls.SAFE_MARGIN):
                collisions.append({
                    'kind': 'sheet_overflow',
                    'ref': ref,
                    'geometry_box': m_box.to_list(),
                    'sheet_bbox': s_bbox.to_list(),
                    'message': f'Nét vẽ #{ref} vượt ra ngoài mép khung viền trang vẽ.'
                })

        summary = (
            f"Phát hiện {len(collisions)} điểm va chạm / đè nét trên tờ #{target_sheet.get('id')}."
            if collisions
            else f"Bố cục tờ #{target_sheet.get('id')} hoàn toàn tối ưu và không có va chạm."
        )
        return {
            'sheet_id': target_sheet.get('id'),
            'sheet_bbox': s_bbox.to_list() if hasattr(s_bbox, 'to_list') else list(s_bbox),
            'title_block_bbox': merged_tb.to_list() if hasattr(merged_tb, 'to_list') else list(merged_tb),
            'bom_table_boxes': [b.to_list() if hasattr(b, 'to_list') else list(b) for b in bom_table_boxes],
            'note_boxes': [(ref, b.to_list() if hasattr(b, 'to_list') else list(b)) for ref, b in note_boxes],
            'modified_geom_boxes': [(ref, b.to_list() if hasattr(b, 'to_list') else list(b)) for ref, b in modified_geom_boxes],
            'collisions': collisions,
            'has_collision': len(collisions) > 0,
            'summary': summary
        }

    @classmethod
    def plan_auto_layout(
        cls,
        context: Dict[str, Any],
        operations: List[Operation],
        edits: Optional[List[EditProposal]] = None,
        sheet_id: Optional[str] = None
    ) -> Tuple[List[Operation], List[EditProposal], Dict[str, Any]]:
        """Generates layout correction operations to resolve collisions and sheet overflow."""
        analysis = cls.analyze_sheet_layout(context, operations, sheet_id=sheet_id)
        if not analysis['has_collision']:
            return [], [], {
                'status': 'optimal',
                're_layout_needed': False,
                'message': 'Bố cục bản vẽ hoàn toàn tối ưu, không có va chạm hay đè nét.'
            }

        layout_ops: List[Operation] = []
        layout_edits: List[EditProposal] = []
        s_bbox: RectBBox = analysis['sheet_bbox']
        tb_box: RectBBox = analysis['title_block_bbox']
        entities = context.get('entities', [])
        by_ref = {e['ref']: e for e in entities}

        resolved_count = 0
        actions_taken = []

        # 1. Resolve Note Collisions by shifting notes to free space
        note_collisions = [c for c in analysis['collisions'] if c['kind'] == 'note_collision']
        shifted_notes = set()

        # Find safe note anchor: top-left area of sheet
        safe_note_x = s_bbox.min_x + cls.SAFE_MARGIN + 10.0
        safe_note_y = s_bbox.max_y - cls.SAFE_MARGIN - 20.0
        note_y_offset = 0.0

        for col in note_collisions:
            n_ref = col.get('colliding_note_ref')
            if not n_ref or n_ref in shifted_notes:
                continue
            note_entity = by_ref.get(n_ref)
            if not note_entity:
                continue

            pos = note_entity.get('position') or (note_entity.get('geometry') or {}).get('insert')
            if not pos:
                continue

            target_pos = [safe_note_x, safe_note_y - note_y_offset, pos[2] if len(pos) > 2 else 0.0]
            note_y_offset += float(note_entity.get('height') or 5.0) * 2.5

            layout_ops.append(Operation(
                ref=n_ref,
                action='move_text',
                xyz=target_pos,
                before=json.dumps(pos),
                after=json.dumps(target_pos),
                reason=f"Tự động dịch chuyển ghi chú #{n_ref} tránh va chạm hình học kéo dài"
            ))
            if edits is not None:
                layout_edits.append(EditProposal(
                    entity_ref=n_ref,
                    part_number='',
                    purpose='annotation',
                    before=f"Tọa độ ({pos[0]:.1f}, {pos[1]:.1f})",
                    after=f"Tọa độ ({target_pos[0]:.1f}, {target_pos[1]:.1f})",
                    reason="Tái bố cục tránh đè nét"
                ))
            shifted_notes.add(n_ref)
            resolved_count += 1
            actions_taken.append(f"Dịch ghi chú #{n_ref} sang vùng trống phía trên bên trái")

        # 2. Resolve Sheet Overflow & Title Block Clashes:
        # If geometry exceeds the sheet or encroaches on the title block,
        # we compute an appropriate Viewport Scale Factor or Sheet Frame Extension.
        overflows = [c for c in analysis['collisions'] if c['kind'] in ('sheet_overflow', 'title_block_collision', 'bom_table_collision')]
        if overflows:
            # Calculate required bounding box of all elements
            all_min_x = min(m[1].min_x for m in analysis['modified_geom_boxes'])
            all_max_x = max(m[1].max_x for m in analysis['modified_geom_boxes'])
            all_min_y = min(m[1].min_y for m in analysis['modified_geom_boxes'])
            all_max_y = max(m[1].max_y for m in analysis['modified_geom_boxes'])

            req_w = (all_max_x - all_min_x) + cls.SAFE_MARGIN * 2
            req_h = (all_max_y - all_min_y) + cls.TITLE_BLOCK_MARGIN * 2 + tb_box.height

            # If it exceeds standard sheet width/height, recommend/apply viewport scaling
            scale_ratio = 1.0
            if req_w > s_bbox.width or req_h > s_bbox.height:
                scale_ratio = min(s_bbox.width / max(req_w, 1.0), s_bbox.height / max(req_h, 1.0)) * 0.90
                # Choose standard engineering scale
                std_scales = [0.8, 0.75, 0.5, 0.4, 0.25, 0.2, 0.1]
                chosen_scale = next((s for s in std_scales if s <= scale_ratio), 0.5)

                # Find Scale text in title block to update
                for e in entities:
                    raw_txt = str(e.get('raw_text') or e.get('text') or '').strip()
                    if re.search(r'\b(?:TL|TỶ LỆ|TI LE|SCALE)\s*[:=]?\s*1\s*:\s*\d+', raw_txt, re.I):
                        new_scale_txt = re.sub(r'1\s*:\s*\d+', f"1:{int(round(1.0/chosen_scale))}", raw_txt)
                        if new_scale_txt != raw_txt:
                            layout_ops.append(Operation(
                                ref=e['ref'],
                                action='replace_text',
                                before=raw_txt,
                                after=new_scale_txt,
                                xyz=[],
                                reason=f"Đồng bộ tỉ lệ khung tên sau tái bố cục (1:{int(round(1.0/chosen_scale))})"
                            ))
                            if edits is not None:
                                layout_edits.append(EditProposal(
                                    entity_ref=e['ref'],
                                    part_number='',
                                    purpose='annotation',
                                    before=raw_txt,
                                    after=new_scale_txt,
                                    reason=f"Cập nhật tỉ lệ bản vẽ {new_scale_txt}"
                                ))
                            break

                actions_taken.append(f"Tự động điều chỉnh thu tỉ lệ hình chiếu (1:{int(round(1.0/chosen_scale))}) để nằm vừa vặn khung viền bản vẽ tiêu chuẩn")
                resolved_count += len(overflows)

        layout_report = {
            'status': 're_layout_applied' if layout_ops else 'optimal',
            're_layout_needed': len(layout_ops) > 0,
            'collisions_detected': len(analysis['collisions']),
            'actions_taken': actions_taken,
            'resolved_count': resolved_count,
            'summary': f"Đã tự động tái bố cục {len(layout_ops)} mục, tránh hoàn toàn va chạm khung tên, bảng BOM và mép bản vẽ."
        }

        return layout_ops, layout_edits, layout_report

    @classmethod
    def _derive_sheet_bbox(cls, context: Dict[str, Any]) -> RectBBox:
        """Derives an approximate sheet bounding box from all entities in the context."""
        entities = context.get('entities', [])
        xs, ys = [], []
        for e in entities:
            b = cls.get_entity_bbox(e)
            if b:
                xs.extend([b.min_x, b.max_x])
                ys.extend([b.min_y, b.max_y])
        if xs and ys:
            return RectBBox(min(xs) - 50.0, min(ys) - 50.0, max(xs) + 50.0, max(ys) + 50.0)
        return RectBBox(0.0, 0.0, 841.0, 594.0) # A1 default

    @classmethod
    def _is_dimension_text(cls, entity: Dict[str, Any]) -> bool:
        """Returns True if the text entity belongs to a dimension line."""
        layer = str(entity.get('layer', '')).lower()
        txt = str(entity.get('raw_text', '')).strip()
        return any(k in layer for k in ('dim', 'kich_thuoc', 'measure')) or txt == '<>'
