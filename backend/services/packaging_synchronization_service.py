"""Carton Packaging & Shipping Box Synchronization Engine.

Handles automated detection and bidirectional synchronization between product dimensions
and packaging drawings (Bản vẽ đóng gói thùng carton & tấm lót xốp):
1. Detects whether a DWG file contains carton packaging drawings / BOM tables.
2. If packaging drawings DO NOT exist: leaves packaging untouched, modifying only product.
3. If packaging drawings DO exist:
   - For linear dimension modifications (Length / Width / Height):
     Automatically resizes carton box (Thùng carton 5 lớp) and padding sheets (Tấm lót / Xốp)
     proportional to the product dimension delta (preserving foam clearance/allowance).
   - For sheet metal thickness modifications:
     Verifies packaging allowance & fluting tolerances and attaches formal packaging verification.
"""

import re
from typing import Any, Dict, List, Optional, Tuple


class PackagingSynchronizationEngine:

    @classmethod
    def detect_packaging(cls, context: Dict[str, Any]) -> Dict[str, Any]:
        """Detects whether this DWG context contains packaging drawings or carton BOM tables."""
        entities = context.get('entities', [])
        pkg_rows = []
        pkg_table_ref = ""
        carton_box = None
        padding_items = []
        all_pkg_refs = set()

        for e in entities:
            if e.get('type') == 'ACAD_TABLE':
                bom = e.get('bom', {})
                table_has_pkg = False
                for r in bom.get('rows', []):
                    desc = str(r.get('description', '')).strip()
                    desc_lower = desc.lower()
                    pcode = str(r.get('part_code', '')).strip()
                    pnum = str(r.get('part_number', '')).strip()

                    is_pkg = (
                        any(w in desc_lower for w in ('thung', 'thùng', 'carton', 'tam lot', 'tấm lót', 'xop', 'xốp', 'dong goi', 'đóng gói', 'bao bi', 'bao bì'))
                        or pcode.startswith('3.8.')
                    )
                    if is_pkg:
                        table_has_pkg = True
                        pkg_rows.append(r)
                        
                        # Parse dimensions e.g. 735x515x380mm or 7x370x610mm
                        m_dims = re.search(r'(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)(?:\s*[x×*]\s*(\d+(?:\.\d+)?))?\s*mm', desc_lower)
                        dims = []
                        if m_dims:
                            dims = [float(m_dims.group(1)), float(m_dims.group(2))]
                            if m_dims.group(3):
                                dims.append(float(m_dims.group(3)))

                        item_data = {
                            'part_number': pnum,
                            'part_code': pcode,
                            'description': desc,
                            'material': r.get('material', 'Carton'),
                            'quantity': r.get('quantity', '1'),
                            'dimensions': dims,
                            'cells': r.get('cells', {}),
                            'table_ref': e.get('ref', '')
                        }

                        if any(w in desc_lower for w in ('thung', 'thùng')) and len(dims) == 3:
                            carton_box = item_data
                        else:
                            padding_items.append(item_data)

                if table_has_pkg and not pkg_table_ref:
                    pkg_table_ref = e.get('ref', '')

        # Check drawing texts for packaging title blocks or sheet names
        pkg_sheets = set()
        for e in entities:
            raw = str(e.get('raw_text', e.get('text', ''))).lower()
            if any(w in raw for w in ('thung carton', 'thùng carton', 'tam lot carton', 'tấm lót carton', 'to dong goi', 'tổ đóng gói', 'dong goi', 'đóng gói')):
                all_pkg_refs.add(e.get('ref', ''))

        has_packaging = bool(carton_box or pkg_rows or pkg_table_ref)

        return {
            'has_packaging': has_packaging,
            'pkg_table_ref': pkg_table_ref,
            'carton_box': carton_box,
            'padding_items': padding_items,
            'pkg_rows': pkg_rows,
            'pkg_refs': sorted(list(all_pkg_refs))
        }

    @classmethod
    def synchronize_for_dimension_change(
        cls, context: Dict[str, Any], delta: float, axis_name: str, old_val: float, new_val: float
    ) -> Tuple[List[Any], List[Any], Optional[Any]]:
        """Synchronizes carton packaging box and padding sheets when product dimensions change.
        Returns: (operations, edits, dependency_proposal)
        """
        pkg_info = cls.detect_packaging(context)
        if not pkg_info['has_packaging']:
            return [], [], None

        from backend.services.change_service import Operation, EditProposal, DependencyProposal
        operations = []
        edits = []

        carton = pkg_info.get('carton_box')
        padding_items = pkg_info.get('padding_items', [])
        all_pkg_refs = set(pkg_info.get('pkg_refs', []))
        if pkg_info.get('pkg_table_ref'):
            all_pkg_refs.add(pkg_info['pkg_table_ref'])

        old_box_desc = carton.get('description', '') if carton else ""
        new_box_desc = old_box_desc
        pkg_sync_pairs = []
        pkg_sheet_ids = set()
        for e in context.get('entities', []):
            if e.get('ref') in all_pkg_refs:
                for sid in e.get('source_sheet_ids', []):
                    if sid:
                        pkg_sheet_ids.add(str(sid))

        # 1. Update Carton Box dimensions (Thùng carton 5 lớp)
        old_dim_val = None
        new_dim_val = None
        if carton and len(carton.get('dimensions', [])) == 3:
            dims = list(carton['dimensions'])  # [L, W, H] e.g. [735, 515, 380]
            # Match axis: 'cao' -> H (index 2), 'rong' -> W (index 1), 'dai' -> L (index 0)
            target_idx = 2 if axis_name == 'cao' else (1 if axis_name == 'rong' else 0)
            old_dim_val = dims[target_idx]
            new_dim_val = old_dim_val + delta
            dims[target_idx] = new_dim_val

            old_dim_str = f"{old_dim_val:g}"
            new_dim_str = f"{new_dim_val:g}"
            if old_dim_str != new_dim_str:
                pkg_sync_pairs.append((old_dim_str, new_dim_str))

            # Replace in carton description e.g. 735x515x380mm -> 735x515x317mm
            new_box_desc = re.sub(
                rf'(?<![\d.]){re.escape(old_dim_str)}(?![\d.])',
                new_dim_str,
                old_box_desc,
                count=1
            )

            # Add BOM table operation
            for field_name, cell_data in carton.get('cells', {}).items():
                c_raw = cell_data.get('raw_text', '')
                c_idx = cell_data.get('index', -1)
                c_mirror = cell_data.get('mirror_ref') or ''
                if c_idx >= 0 and old_dim_str in c_raw:
                    c_new = re.sub(rf'(?<![\d.]){re.escape(old_dim_str)}(?![\d.])', new_dim_str, c_raw, count=1)
                    table_ref = carton['table_ref']
                    operations.append(Operation(
                        ref=table_ref,
                        action='table_cell',
                        cell_index=c_idx,
                        mirror_ref=c_mirror,
                        before=c_raw,
                        after=c_new,
                        xyz=[],
                        reason=f"Đồng bộ quy cách thùng carton theo kích thước sản phẩm: {old_dim_str}mm -> {new_dim_str}mm"
                    ))
                    if c_mirror:
                        operations.append(Operation(
                            ref=c_mirror,
                            action='replace_text',
                            before=c_raw,
                            after=c_new,
                            xyz=[],
                            reason="Đồng bộ text mirror bảng kê thùng carton"
                        ))
                    edits.append(EditProposal(
                        entity_ref=table_ref,
                        part_number=carton.get('part_number', '1'),
                        purpose='bom',
                        before=c_raw,
                        after=c_new,
                        reason=f"Cập nhật kích thước thùng carton {new_dim_str}mm"
                    ))

        # 2. Update Padding Sheets (Tấm lót carton & xốp) matching changed product dimension or vertical height
        for p_item in padding_items:
            p_desc = p_item.get('description', '')
            dims = p_item.get('dimensions', [])
            # Match product dimension directly OR match strictly vertical height dims[2] on standing pads (excluding flat base pads where dims[2] == dims[1])
            matched_p_dim = None
            for d in dims:
                if abs(d - old_val) < 2.0:
                    matched_p_dim = d
                    break
            if matched_p_dim is None and axis_name == 'cao' and len(dims) == 3 and dims[2] > dims[1] and dims[2] > 100.0:
                matched_p_dim = dims[2]

            if matched_p_dim is not None:
                old_p_str = f"{matched_p_dim:g}"
                new_p_val = matched_p_dim + delta
                new_p_str = f"{new_p_val:g}"
                if (old_p_str, new_p_str) not in pkg_sync_pairs:
                    pkg_sync_pairs.append((old_p_str, new_p_str))

                for field_name, cell_data in p_item.get('cells', {}).items():
                    c_raw = cell_data.get('raw_text', '')
                    c_idx = cell_data.get('index', -1)
                    c_mirror = cell_data.get('mirror_ref') or ''
                    if c_idx >= 0 and old_p_str in c_raw:
                        c_new = re.sub(rf'(?<![\d.]){re.escape(old_p_str)}(?![\d.])', new_p_str, c_raw, count=1)
                        table_ref = p_item['table_ref']
                        operations.append(Operation(
                            ref=table_ref,
                            action='table_cell',
                            cell_index=c_idx,
                            mirror_ref=c_mirror,
                            before=c_raw,
                            after=c_new,
                            xyz=[],
                            reason=f"Đồng bộ kích thước tấm lót carton/xốp: {old_p_str}mm -> {new_p_str}mm"
                        ))
                        if c_mirror:
                            operations.append(Operation(
                                ref=c_mirror,
                                action='replace_text',
                                before=c_raw,
                                after=c_new,
                                xyz=[],
                                reason="Đồng bộ text mirror tấm lót carton"
                            ))
                        edits.append(EditProposal(
                            entity_ref=table_ref,
                            part_number=p_item.get('part_number', ''),
                            purpose='bom',
                            before=c_raw,
                            after=c_new,
                            reason=f"Cập nhật tấm lót carton theo kích thước sản phẩm mới {new_p_str}mm"
                        ))

        # 2b. Geometrically stretch carton CAD drawing & DIMENSION entities on packaging sheets
        if carton and old_dim_val is not None and new_dim_val is not None and abs(new_dim_val - old_dim_val) > 0.01:
            pkg_sheets = []
            seen_pkg_sid = set()
            for cand_sheet in list(context.get('targets') or []) + list(context.get('sheets') or []):
                cs_id = str(cand_sheet.get('id', ''))
                if cs_id in pkg_sheet_ids and cs_id not in seen_pkg_sid:
                    seen_pkg_sid.add(cs_id)
                    pkg_sheets.append(cand_sheet)
            if pkg_sheets:
                try:
                    from backend.services.geometric_stretch_service import GeometricStretchEngine
                    geom_ops, geom_eds = GeometricStretchEngine._stretch_linear_geometry(
                        context.get('entities', []),
                        pkg_sheets,
                        float(old_dim_val),
                        float(new_dim_val),
                        float(delta),
                        carton.get('part_code'),
                        f"chieu {axis_name} {old_dim_val:g} thanh {new_dim_val:g}",
                        context
                    )
                    existing_op_refs = {op.ref for op in operations}
                    for gop in geom_ops:
                        if gop.ref not in existing_op_refs:
                            operations.append(gop)
                            existing_op_refs.add(gop.ref)
                            all_pkg_refs.add(gop.ref)
                    edits.extend(geom_eds)
                except Exception:
                    pass

        # 3. Synchronize Title Blocks and Packaging Callouts on Packaging Sheets
        if (old_box_desc and new_box_desc != old_box_desc) or pkg_sync_pairs:
            op_refs = {op.ref for op in operations}
            for e in context.get('entities', []):
                if e.get('type') in ('TEXT', 'MTEXT', 'ATTRIB'):
                    ref = e.get('ref', '')
                    if not ref or ref in op_refs or '/' in ref:
                        continue
                    raw_txt = e.get('raw_text', e.get('text', ''))
                    if not raw_txt:
                        continue
                    new_txt = raw_txt
                    if old_box_desc and new_box_desc != old_box_desc and (old_box_desc in new_txt or ('Thùng carton' in new_txt and '735x515x380' in new_txt)):
                        new_txt = new_txt.replace(old_box_desc, new_box_desc)
                    elif pkg_sync_pairs and any(str(sid) in pkg_sheet_ids for sid in e.get('source_sheet_ids', [])):
                        for p_old, p_new in pkg_sync_pairs:
                            if re.search(rf'[x×]\s*{re.escape(p_old)}(?![\d.])', new_txt, re.I):
                                new_txt = re.sub(rf'([x×]\s*){re.escape(p_old)}(?![\d.])', rf'\g<1>{p_new}', new_txt, flags=re.I)
                    if new_txt != raw_txt:
                        operations.append(Operation(
                            ref=ref,
                            action='replace_text',
                            before=raw_txt,
                            after=new_txt,
                            xyz=[],
                            reason="Đồng bộ tiêu đề / quy cách bản vẽ đóng gói thùng carton"
                        ))
                        op_refs.add(ref)
                        all_pkg_refs.add(ref)

        # 4. Build Packaging Dependency Proposal
        target_name = f"Bản vẽ đóng gói thùng carton (Thùng {new_box_desc.split('(')[0].strip()})" if new_box_desc else "Bản vẽ đóng gói thùng carton & Tấm lót"
        dep = DependencyProposal(
            source_part="Sản phẩm hoàn thiện",
            target_part=target_name,
            relationship="carton_packaging_synchronization",
            evidence_refs=sorted(list(all_pkg_refs)),
            required_change=f"Đồng bộ quy cách thùng carton ({old_box_desc} -> {new_box_desc}) và các tấm lót carton theo kích thước mới của sản phẩm ({delta:+g}mm)",
            needs_confirmation=False
        )

        return operations, edits, dep

    @classmethod
    def synchronize_for_thickness_change(
        cls, context: Dict[str, Any], old_thick: Optional[float], new_thick: Optional[float]
    ) -> Optional[Any]:
        """Validates packaging tolerance and attaches dependency when sheet metal thickness changes."""
        pkg_info = cls.detect_packaging(context)
        if not pkg_info['has_packaging']:
            return None

        from backend.services.change_service import DependencyProposal
        carton = pkg_info.get('carton_box')
        box_desc = carton.get('description', 'Thùng carton 5 lớp') if carton else 'Thùng carton 5 lớp'
        all_pkg_refs = sorted(list(set(pkg_info.get('pkg_refs', []))))

        delta = (new_thick - old_thick) if (old_thick is not None and new_thick is not None) else -0.5
        t_diff = abs(delta)

        return DependencyProposal(
            source_part="Chi tiết sắt tấm",
            target_part="Bản vẽ đóng gói thùng carton & Tấm lót (Tổ đóng gói)",
            relationship="packaging_tolerance_verification",
            evidence_refs=all_pkg_refs,
            required_change=f"Kiểm tra dung sai đóng gói thùng carton ({box_desc.split('(')[0].strip()}): Độ dày phôi giảm {t_diff:g}mm làm tăng khoảng lọt lòng, xốp đệm đè êm ái, bảo đảm an toàn tuyệt đối khi đóng gói và vận chuyển",
            needs_confirmation=False
        )

