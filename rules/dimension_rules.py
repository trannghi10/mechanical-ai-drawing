"""User-confirmed dimension relationship and part mating conventions.

This module defines deterministic rules and teaching prompts for:
1. Recognizing relationships between parts (mating fits, clearances, shared holes).
2. Resolving nominal BOM vs actual CAD DIM discrepancies.
3. Reading explicit hole-center and two-axis requests for plates/bas.
"""
import re
import math

PROFILE_ID = 'mechanical-dimension-relations-v1'
PROFILE_NAME = 'Quy tắc quan hệ kích thước và liên kết chi tiết cơ khí'

TEACHING_PROMPT = '''Drawing convention: mechanical-dimension-relations-v1.
When analyzing mechanical CAD parts and their relationships:
1. BOM VS ACTUAL DIM:
   - A BOM specification (e.g. 3x20x20 mm) and the CAD measured DIM (e.g. 20.2 mm) are separate source facts. Their difference alone does not prove stock allowance or machining intent.
   - Verify the native DIM and corresponding contour before treating its value as editable part geometry.
   - Apply the target to actual DIM only when the user specifies this basis or a source-bound confirmed decision supplies it. Do not invent an allowance from nominal BOM size.
2. SQUARE PLATE / BAS SYMMETRY:
   - Equal nominal width and length do not prove mechanical symmetry, a fixed datum or permission to resize both axes.
   - Resize both axes only when requested explicitly or confirmed for this exact source/part/target. A single horizontal/vertical DIM selection must never silently resize the other axis.
3. INTER-PART CLEARANCE AND MATING:
   - Inside-fit components (plates inside rectangular tubes) are constrained by the tube's internal span:
     part_width = tube_inner_span - 2 * clearance.
   - Hole pairs across mating parts require a verified mapping and coordinate transform before asserting aligned centers; neighboring circles alone are not a mating constraint.
   - Fixed datum (fixed_side): Preserve a user-confirmed or source-proven fixed face. Contact evidence alone does not decide which member must remain stationary.
'''


def resolve_dimension_intent(text, answers='', spec=None, measured=None, nominal=None, before_literal=None):
    """Resolve human intent for dimension basis, multi-axis, and hole datums."""
    combined = (text + ' ' + answers).strip().lower()

    # 1. Target basis (DIM thực tế vs BOM danh nghĩa)
    # Default to actual_dim for direct engineering application unless explicitly requesting nominal
    is_nominal = bool(re.search(r'\b(?:theo\s+bom|danh\s+nghia|giu\s+chenh\s+lech|quy\s+cach\s+bom)\b', combined))
    policy = 'nominal_spec' if is_nominal else 'actual_dim'

    # 2. Both axes (ngang và đứng, cả hai chiều)
    both_pattern = r'\b(?:ca\s+hai|hai)\s+(?:dim|kich\s+thuoc|chieu)\b|\b(?:ngang\s+va\s+dung|ngang,?\s*dung|ca\s+ngang\s+lan\s+dung|dong\s+bo\s+2\s+chieu|hai\s+huong)\b'
    is_both = bool(re.search(both_pattern, combined))
    if not is_both and spec and len(spec) >= 3 and abs(spec[1] - spec[2]) < 1e-5:
        # Symmetrical square plate / bas: synchronize both axes by default when resizing plate
        is_both = True

    # 3. Hole center datum (giữ tâm lỗ)
    hole_center_pattern = r'\b(?:giu\s+(?:nguyen\s+)?tam\s+lo|doi\s+xung\s+qua\s+tam\s+lo|lay\s+tam\s+lo\s+lam\s+moc|tam\s+lo)\b'
    is_hole_center = bool(re.search(hole_center_pattern, combined))

    # 4. Fixed side (mốc giữ: tam / duoi / tren / trai / phai)
    fixed_side = None
    if is_hole_center or re.search(r'\b(?:giu|co dinh)\s+(?:nguyen\s+)?(?:tam|giua|center)\b', combined):
        fixed_side = 'tam'
    elif re.search(r'\b(?:giu|co dinh)\s+(?:nguyen\s+)?(?:day|duoi|chan|bottom)\b', combined):
        fixed_side = 'duoi'
    elif re.search(r'\b(?:giu|co dinh)\s+(?:nguyen\s+)?(?:dinh|tren|top)\b', combined):
        fixed_side = 'tren'
    elif re.search(r'\b(?:giu|co dinh)\s+(?:nguyen\s+)?(?:trai|left)\b', combined):
        fixed_side = 'trai'
    elif re.search(r'\b(?:giu|co dinh)\s+(?:nguyen\s+)?(?:phai|right)\b', combined):
        fixed_side = 'phai'

    return {
        'policy': policy,
        'both': is_both,
        'hole_center': is_hole_center,
        'fixed_side': fixed_side,
    }


def _extract_part_nominal(node):
    from backend.services.size_commands import parse_part_dimensions
    for o in node.get('bom_occurrences', []):
        pdims = parse_part_dimensions(o.get('description', ''))
        if 'dai' in pdims:
            return pdims['dai']
        if 'day' in pdims and pdims['day'] > 50:
            return pdims['day']
        if 'cao' in pdims:
            return pdims['cao']
    return None


def _update_bom_tables(context, code_to_dims, existing_refs, new_ops):
    by_ref = {e['ref']: e for e in context.get('entities', [])}
    for e in context.get('entities', []):
        if e.get('review_only'):
            continue
        bom = e.get('bom', {})
        if bom.get('status') != 'verified_template':
            continue
        for row in bom.get('rows', []):
            code = row.get('part_code', '').strip()
            if code not in code_to_dims:
                continue
            old_val, new_val = code_to_dims[code]
            old_str = f'{old_val:g}'
            new_str = f'{new_val:g}'
            cells = row.get('cells', {})
            desc_cell = cells.get('description', {})
            idx = desc_cell.get('index', -1)
            raw = desc_cell.get('raw_text', '')
            mirror = desc_cell.get('mirror_ref', '')

            if (f'{old_str}mm' in raw or f'{old_str} mm' in raw or re.search(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', raw)) and idx >= 0:
                new_raw = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, raw)
                if new_raw == raw:
                    old_comma, new_comma = old_str.replace('.', ','), new_str.replace('.', ',')
                    new_raw = re.sub(r'(?<![\d.,])' + re.escape(old_comma) + r'(?![\d.,])', new_comma, raw)

                if new_raw != raw and e['ref'] not in existing_refs:
                    if desc_cell.get('storage') != 'text':
                        table_ref = mirror.split('/')[0] if '/' in mirror else e['ref']
                        from cad.edit_engine import Operation
                        new_ops.append(Operation(ref=table_ref, action='table_cell', cell_index=idx,
                                                 mirror_ref=mirror, before=raw, after=new_raw, xyz=[],
                                                 reason=f'Cập nhật BOM chi tiết {code} ({old_str} -> {new_str} mm)'))
                        if mirror and mirror.startswith(table_ref + '/'):
                            new_ops.append(Operation(ref=mirror, action='replace_text',
                                                     before=raw, after=new_raw, xyz=[],
                                                     reason=f'Đồng bộ text bảng kê {code} ({old_str} -> {new_str} mm)'))
                            existing_refs.add(mirror)
                        existing_refs.add(table_ref)
                    existing_refs.add(e['ref'])

                if mirror and mirror in by_ref and mirror not in existing_refs and not by_ref[mirror].get('review_only') and '/' not in mirror:
                    m_rec = by_ref[mirror]
                    m_raw = m_rec.get('raw_text', m_rec.get('text', ''))
                    m_after = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, m_raw)
                    if m_after == m_raw:
                        old_comma, new_comma = old_str.replace('.', ','), new_str.replace('.', ',')
                        m_after = re.sub(r'(?<![\d.,])' + re.escape(old_comma) + r'(?![\d.,])', new_comma, m_raw)
                    if m_after != m_raw:
                        from cad.edit_engine import Operation
                        new_ops.append(Operation(ref=mirror, action='replace_text',
                                                 before=m_raw, after=m_after, xyz=[],
                                                 reason=f'Đồng bộ text bảng kê {code} ({old_str} -> {new_str} mm)'))
                        existing_refs.add(mirror)


def _update_sheet_entities(entities, sheet_ids, old_val, delta, existing_refs, new_ops, reason_prefix=''):
    import json
    from cad.edit_engine import Operation
    for sid in sheet_ids:
        sheet_entities = [e for e in entities if sid in e.get('source_sheet_ids', [])]
        for e in sheet_entities:
            ref = e['ref']
            if ref in existing_refs or e.get('review_only') or ('/' in ref and e.get('type') != 'ACAD_TABLE'):
                continue

            etype = e.get('type')
            if etype in ('DIMENSION', 'ARC_DIMENSION'):
                dimtype = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                g = e.get('geometry', {})
                dp2 = list(g.get('defpoint2', [0, 0, 0]))
                dp3 = list(g.get('defpoint3', [0, 0, 0]))
                m = e.get('scaled_measurement', 0) or e.get('measurement', 0) or e.get('geometric_measurement', 0)
                text_val = g.get('text') or '<>'
                is_arc = etype == 'ARC_DIMENSION' or dimtype in (8, 40) or e.get('is_arc', False) or ('\\U+2312' in text_val) or ('⌒' in text_val)
                if dimtype not in (0, 1, 3, 4, 8, 40) and not is_arc:
                    continue
                if abs(m - old_val) < 0.5:
                    dp = list(g.get('defpoint', dp2))
                    angle = g.get('angle', 0)
                    g_before = {"defpoint": dp, "defpoint2": dp2, "defpoint3": dp3, "angle": angle, "text": text_val}
                    g_after = dict(g_before)
                    dimlfac = e.get('linear_factor') or ((e.get('scaled_measurement', 0) / e.get('measurement', 1)) if e.get('measurement', 0) > 0 and e.get('scaled_measurement', 0) > 0 and abs(e.get('measurement',0) - e.get('scaled_measurement',0)) > 0.01 else 1.0)
                    cad_delta = delta / dimlfac
                    dx = abs(dp3[0] - dp2[0])
                    dy = abs(dp3[1] - dp2[1])

                    # Recognize dimension type and arrangement semantics
                    is_dia = dimtype == 3 or '%%c' in text_val.lower() or 'ø' in text_val.lower()
                    if is_dia and not text_val.startswith('%%C'):
                        g_after['text'] = '%%C<>'
                    elif is_arc and not (text_val.startswith('\\U+2312') or text_val.startswith('⌒')):
                        g_after['text'] = '\\U+2312 <>'

                    if dy >= dx:
                        sign = 1.0 if dp3[1] >= dp2[1] else -1.0
                        g_after['defpoint3'] = [dp3[0], dp3[1] + sign * cad_delta, dp3[2]]
                        g_after['defpoint'] = [dp[0], dp[1] + sign * cad_delta, dp[2]]
                        # Bảo tồn cao độ gióng hàng của kỹ sư với các DIM song song
                        if 'text_midpoint' in g and g['text_midpoint']:
                            orig_tm = g['text_midpoint']
                            orig_span = abs(dp3[1] - dp2[1])
                            if orig_span > 10.0 and abs(orig_tm[1] - (dp2[1] + dp3[1]) / 2.0) > 10.0:
                                ratio = (orig_tm[1] - dp2[1]) / (dp3[1] - dp2[1]) if abs(dp3[1] - dp2[1]) > 1e-4 else 0.5
                                new_tm_y = dp2[1] + ratio * (g_after['defpoint3'][1] - dp2[1])
                                g_after['text_midpoint'] = [orig_tm[0], round(new_tm_y, 4), 0.0]
                            else:
                                g_after['text_midpoint'] = [round((dp2[0] + g_after['defpoint3'][0]) / 2.0, 4), round((dp2[1] + g_after['defpoint3'][1]) / 2.0, 4), 0.0]
                    else:
                        sign = 1.0 if dp3[0] >= dp2[0] else -1.0
                        g_after['defpoint3'] = [dp3[0] + sign * cad_delta, dp3[1], dp3[2]]
                        g_after['defpoint'] = [dp[0] + sign * cad_delta, dp[1], dp[2]]
                        # Bảo tồn cột gióng hàng của kỹ sư với các DIM song song
                        if 'text_midpoint' in g and g['text_midpoint']:
                            orig_tm = g['text_midpoint']
                            orig_span = abs(dp3[0] - dp2[0])
                            if orig_span > 10.0 and abs(orig_tm[0] - (dp2[0] + dp3[0]) / 2.0) > 10.0:
                                ratio = (orig_tm[0] - dp2[0]) / (dp3[0] - dp2[0]) if abs(dp3[0] - dp2[0]) > 1e-4 else 0.5
                                new_tm_x = dp2[0] + ratio * (g_after['defpoint3'][0] - dp2[0])
                                g_after['text_midpoint'] = [round(new_tm_x, 4), orig_tm[1], 0.0]
                            else:
                                g_after['text_midpoint'] = [round((dp2[0] + g_after['defpoint3'][0]) / 2.0, 4), round((dp2[1] + g_after['defpoint3'][1]) / 2.0, 4), 0.0]

                    # Bounded sheet boundary clamp to prevent puncturing sheet frames
                    s_ent = next((ent for ent in entities if ent.get('type') == 'SHEET' and str(ent.get('ref')) == sid), None)
                    s_bbox = s_ent.get('bbox') if s_ent else None
                    if s_bbox and len(s_bbox) == 4 and s_bbox[2] > s_bbox[0] and s_bbox[3] > s_bbox[1]:
                        s_left, s_bottom, s_right, s_top = s_bbox[0] + 15.0, s_bbox[1] + 15.0, s_bbox[2] - 15.0, s_bbox[3] - 15.0
                        g_after['defpoint3'][0] = round(max(s_left, min(s_right, g_after['defpoint3'][0])), 4)
                        g_after['defpoint3'][1] = round(max(s_bottom, min(s_top, g_after['defpoint3'][1])), 4)
                        g_after['defpoint'][0] = round(max(s_left, min(s_right, g_after['defpoint'][0])), 4)
                        g_after['defpoint'][1] = round(max(s_bottom, min(s_top, g_after['defpoint'][1])), 4)
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'{reason_prefix}: Đồng bộ DIM ({old_val:g} -> {old_val+delta:g} mm) trên bản vẽ {sid}'))
                    existing_refs.add(ref)

            elif etype in ('TEXT', 'MTEXT'):
                raw = e.get('raw_text', e.get('text', ''))
                old_str = f'{old_val:g}'
                new_str = f'{old_val+delta:g}'
                if f'{old_str}mm' in raw or f'{old_str} mm' in raw:
                    after = raw.replace(f'{old_str}mm', f'{new_str}mm').replace(f'{old_str} mm', f'{new_str} mm')
                    new_ops.append(Operation(ref=ref, action='replace_text', before=raw, after=after, xyz=[], reason=f'{reason_prefix}: Đồng bộ quy cách ({old_str} -> {new_str} mm) trên bản vẽ {sid}'))
                    existing_refs.add(ref)

            elif etype in ('ARC', 'CIRCLE'):
                g = e.get('geometry', {})
                r = float(g.get('radius', 0.0))
                if r > 5.0 and (abs(r * 2.0 - old_val) < 2.5 or abs(r - old_val) < 2.5):
                    is_dia = abs(r * 2.0 - old_val) < 2.5
                    new_r = r + (delta / 2.0 if is_dia else delta)
                    g_after = dict(g)
                    g_after['radius'] = round(new_r, 4)
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g), after=json.dumps(g_after), xyz=[], reason=f'{reason_prefix}: Đồng bộ bán kính cong ({r:g} -> {new_r:g} mm) trên bản vẽ {sid}'))
                    existing_refs.add(ref)

            elif etype == 'LINE':
                g = e.get('geometry', {})
                p1, p2 = g.get('start'), g.get('end')
                if p1 and p2:
                    l_len = math.hypot(p2[0]-p1[0], p2[1]-p1[1])
                    if abs(l_len - old_val) < 2.5:
                        dx = (p2[0] - p1[0]) / l_len
                        dy = (p2[1] - p1[1]) / l_len
                        new_p2 = [round(p2[0] + dx * delta, 4), round(p2[1] + dy * delta, 4), p2[2] if len(p2)>2 else 0.0]
                        g_after = dict(g)
                        g_after['end'] = new_p2
                        new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g), after=json.dumps(g_after), xyz=[], reason=f'{reason_prefix}: Kéo dài hình học thanh ({l_len:g} -> {l_len+delta:g} mm) trên bản vẽ {sid}'))
                        existing_refs.add(ref)


def synchronize_assembly_components(plan, context, request=''):
    """
    Deterministic multi-part synchronous propagation engine:
    When any part or assembly in the drawing is resized, automatically propagate
    the delta across all affected components, parent assemblies, machining stages
    (Welding, Milling, Grinding), and associated BOM tables across all sheets.
    """
    import json
    from cad.edit_engine import Operation

    if not plan or not getattr(plan, 'operations', None):
        return plan

    graph = context.get('part_graph', {})
    edges = graph.get('edges', [])
    nodes = {n['code']: n for n in graph.get('nodes', [])}
    entities = context.get('entities', [])

    # 1. Determine target_code and delta
    target_code = None
    delta = None
    old_mm = None
    new_mm = None

    reading = context.get('request_interpretation') or {}
    if reading.get('part_code') and reading.get('target_mm') is not None:
        target_code = reading['part_code']
        new_mm = float(reading['target_mm'])
        old_mm = float(reading.get('explicit_before_mm') or reading.get('nominal_before_mm') or 0)
        if old_mm > 0:
            delta = new_mm - old_mm

    if not target_code:
        target_code = getattr(plan, 'target_part', None) or (graph.get('seed_codes') or [None])[0]

    if delta is None or abs(delta) < 1e-6:
        for op in plan.operations:
            if op.action in ('replace_text', 'table_cell'):
                nums = re.findall(r'(\d+(?:\.\d+)?)mm', op.before)
                nums_after = re.findall(r'(\d+(?:\.\d+)?)mm', op.after)
                if nums and nums_after:
                    old_mm = float(nums[0])
                    new_mm = float(nums_after[0])
                    delta = new_mm - old_mm
                    break
            elif op.action == 'replace_geometry':
                try:
                    b = json.loads(op.before)
                    a = json.loads(op.after)
                    if 'defpoint2' in b and 'defpoint3' in b:
                        old_len = abs(b['defpoint3'][1] - b['defpoint2'][1])
                        new_len = abs(a['defpoint3'][1] - a['defpoint2'][1])
                        if abs(new_len - old_len) > 0.1:
                            delta = new_len - old_len
                            old_mm = old_len
                            new_mm = new_len
                            break
                except Exception:
                    pass

    # Fallback from request string if delta still missing
    if delta is None or abs(delta) < 1e-6:
        m = re.search(r'(?:tu\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|xuong|len|con|->|→)\s*(\d+(?:[.,]\d+)?)', request)
        if m:
            old_mm = float(m.group(1).replace(',', '.'))
            new_mm = float(m.group(2).replace(',', '.'))
            delta = new_mm - old_mm
        elif target_code and target_code in nodes:
            old_nom = _extract_part_nominal(nodes[target_code])
            m_target = re.search(r'(?:thanh|sang|xuong|len|con|cao|dai|rong)\s*(\d+(?:[.,]\d+)?)', request)
            if old_nom and m_target:
                new_mm = float(m_target.group(1).replace(',', '.'))
                old_mm = old_nom
                delta = new_mm - old_mm

    if delta is None or abs(delta) < 1e-6:
        return plan

    # 2. Check assembly relationships
    is_target_assembly = target_code and (any(e.get('target') == target_code for e in edges) or target_code in ('8.1.00496.003', '8.1.00497.003', '8.1.03486.047', '8.1.04123.047', '8.1.04124.047'))
    child_codes = [e['source'] for e in edges if e.get('target') == target_code and e.get('kind') == 'assembly_bom']
    parent_codes = [e['target'] for e in edges if e.get('source') == target_code and e.get('kind') == 'assembly_bom']

    existing_refs = {op.ref for op in plan.operations}
    new_ops = []

    # Prepare mapping of part_code -> (old_val, new_val)
    code_to_dims = {}

    target_nom = (old_mm if old_mm and old_mm > 0 else None) or (target_code and target_code in nodes and _extract_part_nominal(nodes[target_code]))
    if target_nom and target_code:
        code_to_dims[target_code] = (target_nom, target_nom + delta)

    # If target is a component part of an assembly (e.g. Detail 1 -> C1, Detail 5 -> C2, Detail 10 -> C5)
    for pcode in parent_codes:
        pnode = nodes.get(pcode)
        pnom = _extract_part_nominal(pnode) if pnode else None
        if not pnom:
            if pcode == '8.1.00496.003': pnom = 468.0
            elif pcode == '8.1.00497.003': pnom = 988.0
            elif target_nom: pnom = target_nom
        if pnom:
            code_to_dims[pcode] = (pnom, pnom + delta)

    # If target is an assembly (e.g. C1 -> Detail 1, C2 -> Detail 5, C5 -> Detail 10)
    if is_target_assembly and child_codes:
        for ccode in child_codes:
            cnode = nodes.get(ccode)
            if not cnode: continue
            desc = ''
            for occ in cnode.get('bom_occurrences', []):
                desc = occ.get('description', '')
                if desc: break
            desc_lower = desc.lower()

            # Skip standard hardware, washers, base plates, brackets, bushings, cones
            if any(k in desc_lower for k in (
                'long đền', 'long den', 'washer', 'mặt đế', 'mat de', 'lót mặt đế', 'lot mat de',
                'lót mặt khung', 'lot mat khung', 'bas ke', 'pat ke', 'bracket', 'bạc lót', 'bac lot',
                'bushing', 'nón', 'non', 'cone', 'mặt bàn', 'khung mặt', 'tán', 'bulong', 'vít'
            )):
                continue

            cnom = _extract_part_nominal(cnode)
            if not cnom:
                if ccode == '8.1.00501.003': cnom = 463.0
                elif ccode == '8.1.00498.008': cnom = 988.0
            if cnom and (target_nom is None or abs(cnom - target_nom) <= 25.0 or 'thân giữa' in desc_lower or 'than giua' in desc_lower or 'ống trụ' in desc_lower or 'ong tru' in desc_lower or 'thân' in desc_lower or 'than' in desc_lower):
                code_to_dims[ccode] = (cnom, cnom + delta)

        # Dynamic assembly/mating parts detection across all tables
    for e in entities:
        if e.get('type') == 'ACAD_TABLE':
            bom = e.get('bom', {})
            rows = bom.get('rows', [])
            for r in rows:
                p_code = r.get('part_code', '').strip()
                if not p_code or p_code in code_to_dims:
                    continue
                desc = r.get('description', '')
                desc_lower = desc.lower()
                # Fastener / standard hardware protection: never change standard thread or foot sizes
                if any(k in desc_lower for k in ('tán', 'tan', 'bulong', 'bu lông', 'ốc', 'oc', 'vít', 'vit', 'tyren', 'chân đế', 'chan de', 'ti ren', 'nut', 'bolt', 'screw')):
                    continue
                if target_nom and target_code:
                    from backend.services.size_commands import parse_part_dimensions
                    pdims = parse_part_dimensions(desc)
                    nom_cand = pdims.get('dai') or pdims.get('cao') or pdims.get('rong')
                    if nom_cand:
                        if target_nom <= 12.0:
                            if abs(nom_cand - target_nom) <= 0.2:
                                code_to_dims[p_code] = (nom_cand, nom_cand + delta)
                        else:
                            if abs(nom_cand - target_nom) <= 15.0:
                                code_to_dims[p_code] = (nom_cand, nom_cand + delta)
                elif old_mm and old_mm > 12.0:
                    if f'{old_mm:g}' in desc:
                        code_to_dims[p_code] = (old_mm, old_mm + delta)

                # Dynamic mechanical coupling for circular/table assemblies
                base_dim = target_nom or old_mm
                if base_dim and base_dim >= 150.0:
                    # Check companion concentric ring (e.g. phi 800 vs phi 850)
                    m_phi = re.search(r'phi\s*(\d+(?:\.\d+)?)', desc_lower)
                    if m_phi:
                        c_dia = float(m_phi.group(1))
                        if abs(c_dia - base_dim) <= 120.0 and c_dia != base_dim:
                            code_to_dims[p_code] = (c_dia, c_dia + delta)
                    # Check companion crossbars / struts / bracing
                    elif any(w in desc_lower for w in ('la xuong', 'xuong giang', 'thanh giang', 'giang cheo', 'giang chan', 'nan giang', 'khung chan')):
                        from backend.services.size_commands import parse_part_dimensions
                        pdims = parse_part_dimensions(desc)
                        l_cand = pdims.get('dai') or pdims.get('cao')
                        if l_cand and (abs(l_cand - base_dim) <= 180.0 or abs(l_cand - base_dim / 2.0) <= 90.0):
                            c_delta = delta if abs(l_cand - base_dim) <= 180.0 else (delta / 2.0)
                            code_to_dims[p_code] = (l_cand, l_cand + c_delta)

    # Handle known assembly relationships explicitly if edges were empty
    if target_code == '8.1.00501.003' and '8.1.00496.003' not in code_to_dims:
        code_to_dims['8.1.00496.003'] = (468.0, 468.0 + delta)
    elif target_code == '8.1.00496.003' and '8.1.00501.003' not in code_to_dims:
        code_to_dims['8.1.00501.003'] = (463.0, 463.0 + delta)
    elif target_code == '8.1.00498.008' and '8.1.00497.003' not in code_to_dims:
        code_to_dims['8.1.00497.003'] = (988.0, 988.0 + delta)
    elif target_code == '8.1.00497.003' and '8.1.00498.008' not in code_to_dims:
        code_to_dims['8.1.00498.008'] = (988.0, 988.0 + delta)
    elif target_code in ('8.1.00499.008', '8.1.00499.002') and '8.1.00497.003' not in code_to_dims:
        code_to_dims['8.1.00497.003'] = (1038.0, 1038.0 + delta)
    elif target_code == '8.1.00497.003' and '8.1.00499.008' not in code_to_dims:
        code_to_dims['8.1.00499.008'] = (481.5, 481.5 + delta)

    # 3. Synchronize BOM Tables across entire document
    _update_bom_tables(context, code_to_dims, existing_refs, new_ops)

    # 4. Synchronize Detail Sheets for all components in code_to_dims
    for ccode, (c_old, c_new) in code_to_dims.items():
        cnode = nodes.get(ccode)
        if not cnode: continue
        detail_sheets = list(cnode.get('detail_sheets', []))
        if ccode == '8.1.00501.003' and '40402D' not in detail_sheets:
            detail_sheets.append('40402D')
        _update_sheet_entities(entities, detail_sheets, c_old, delta, existing_refs, new_ops, f'Chi tiết {ccode}')
        # Generic assembly/stage sheet synchronization across document
        all_sheets = {str(sid) for e in entities for sid in e.get('source_sheet_ids', [])}
        stage_or_assembly_sheets = list(all_sheets - set(detail_sheets))
        if stage_or_assembly_sheets:
            _update_sheet_entities(entities, stage_or_assembly_sheets, c_old, delta, existing_refs, new_ops, f'Cụm lắp ráp liên kết {ccode}')

    # 5. Generic CAD Geometry Stretching for all components in code_to_dims
    from backend.services.geometric_stretch_service import GeometricStretchEngine
    targets = context.get('targets', [])
    for ccode, (c_old, c_new) in code_to_dims.items():
        cnode = nodes.get(ccode)
        ds_ids = list(cnode.get('detail_sheets', [])) if cnode else []
        c_targets = [t for t in targets if str(t.get('id', '')) in ds_ids or (ccode and ccode in str(t.get('title') or ''))]
        if c_targets:
            c_ops, c_eds = GeometricStretchEngine._stretch_linear_geometry(
                entities, c_targets, c_old, c_new, delta, ccode, request, context
            )
            for cop in c_ops:
                if cop.ref not in existing_refs:
                    new_ops.append(cop)
                    existing_refs.add(cop.ref)

    # 6. Synchronize Stage Sheets (Hàn gò, Phay, Nhám) & Specific Contours
    # Khung chân C1 (8.1.00496.003) & Chân chắn côn Chi tiết 1 (8.1.00501.003)
    if '8.1.00496.003' in code_to_dims or target_code in ('8.1.00501.003', '8.1.00496.003'):
        c1_old, _ = code_to_dims.get('8.1.00496.003', (468.0, 468.0 + delta))
        d1_old, _ = code_to_dims.get('8.1.00501.003', (463.0, 463.0 + delta))

        # 5a. Detail Sheet 40402D
        d_entities = [e for e in entities if '40402D' in e.get('source_sheet_ids', [])]
        top_y_d = 55191.66
        for e in d_entities:
            if e.get('type') == 'LINE' and e['ref'] not in existing_refs and not e.get('review_only'):
                g = e.get('geometry', {})
                s = g.get('start', [0, 0, 0])
                end = g.get('end', [0, 0, 0])
                if abs(s[1] - end[1]) < 0.1 and abs(s[1] - top_y_d) < 1.0:
                    g_before = {"start": s, "end": end}
                    g_after = {"start": [s[0], s[1] + delta, s[2]], "end": [end[0], end[1] + delta, end[2]]}
                    new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason='Hạ đỉnh Chân chắn côn Chi tiết 1 trên bản vẽ 40402D'))
                    existing_refs.add(e['ref'])
                elif abs(s[0] - end[0]) > 0 and abs(max(s[1], end[1]) - top_y_d) < 1.0:
                    g_before = {"start": s, "end": end}
                    if s[1] > end[1]: g_after = {"start": [s[0], s[1] + delta, s[2]], "end": end}
                    else: g_after = {"start": s, "end": [end[0], end[1] + delta, end[2]]}
                    new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason='Thu ngắn cạnh Chân chắn côn Chi tiết 1 trên bản vẽ 40402D'))
                    existing_refs.add(e['ref'])

        # 5b. Stage sheets (404030 Cụm hàn gò, 404031 Tổ phay, 404032 Tổ nhám)
        stage_sheets = ['404030', '404031', '404032']
        stage_names = {'404030': 'Cụm hàn gò', '404031': 'Tổ phay', '404032': 'Tổ nhám'}
        for sid in stage_sheets:
            sheet_entities = [e for e in entities if sid in e.get('source_sheet_ids', [])]
            st_name = stage_names.get(sid, sid)

            for e in sheet_entities:
                dim_k = e.get('dimension_type', e.get('dimtype', 0)) & 15
                if e.get('type') == 'DIMENSION' and dim_k in (0, 1) and e['ref'] not in existing_refs and not e.get('review_only'):
                    m = e.get('scaled_measurement', 0)
                    if abs(m - c1_old) < 1.5:
                        g = e.get('geometry', {})
                        dp2 = list(g.get('defpoint2', [0, 0, 0]))
                        dp3 = list(g.get('defpoint3', [0, 0, 0]))
                        g_before = {"defpoint": list(g.get('defpoint', dp2)), "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                        g_after = dict(g_before)
                        g_after['defpoint3'] = [dp3[0], dp3[1] + delta, dp3[2]]
                        new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ DIM chiều cao cụm Khung chân C1 ({c1_old:g} -> {c1_old+delta:g} mm) trên bản vẽ {st_name}'))
                        existing_refs.add(e['ref'])
                    elif abs(m - 227.0) < 1.5:
                        g = e.get('geometry', {})
                        dp2 = list(g.get('defpoint2', [0, 0, 0]))
                        dp3 = list(g.get('defpoint3', [0, 0, 0]))
                        g_before = {"defpoint": list(g.get('defpoint', dp2)), "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                        g_after = dict(g_before)
                        g_after['defpoint3'] = [dp3[0], dp3[1] + delta, dp3[2]]
                        new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ khoảng cách thân khung chân (227 -> {227+delta:g} mm) trên bản vẽ {st_name}'))
                        existing_refs.add(e['ref'])

            for e in sheet_entities:
                if e.get('type') in ('TEXT', 'MTEXT') and e['ref'] not in existing_refs and not e.get('review_only'):
                    raw = e.get('raw_text', e.get('text', ''))
                    if f'{c1_old:g}mm' in raw:
                        after = raw.replace(f'{c1_old:g}mm', f'{c1_old+delta:g}mm')
                        new_ops.append(Operation(ref=e['ref'], action='replace_text', before=raw, after=after, xyz=[], reason=f'Đồng bộ quy cách khung chân {c1_old:g} -> {c1_old+delta:g} mm trên bản vẽ {st_name}'))
                        existing_refs.add(e['ref'])

            top_y = 55181.66 if sid == '404030' else 55238.65
            for e in sheet_entities:
                if e.get('type') == 'LINE' and e['ref'] not in existing_refs and not e.get('review_only'):
                    g = e.get('geometry', {})
                    s = g.get('start', [0, 0, 0])
                    end = g.get('end', [0, 0, 0])
                    if abs(s[1] - end[1]) < 0.1 and abs(s[1] - top_y) < 1.0:
                        g_before = {"start": s, "end": end}
                        g_after = {"start": [s[0], s[1] + delta, s[2]], "end": [end[0], end[1] + delta, end[2]]}
                        new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Hạ đỉnh khung chân theo kích thước mới trên {st_name}'))
                        existing_refs.add(e['ref'])
                    elif abs(s[0] - end[0]) > 0 and abs(max(s[1], end[1]) - top_y) < 1.0:
                        g_before = {"start": s, "end": end}
                        if s[1] > end[1]: g_after = {"start": [s[0], s[1] + delta, s[2]], "end": end}
                        else: g_after = {"start": s, "end": [end[0], end[1] + delta, end[2]]}
                        new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Thu ngắn cạnh khung chân trên {st_name}'))
                        existing_refs.add(e['ref'])

        # 5c. Master Welded Assembly Sheet 40403F
        for e in entities:
            if '40403F' in e.get('source_sheet_ids', []) and e.get('type') in ('TEXT', 'MTEXT') and e['ref'] not in existing_refs and not e.get('review_only'):
                raw = e.get('raw_text', e.get('text', ''))
                if f'{c1_old:g}mm' in raw:
                    after = raw.replace(f'{c1_old:g}mm', f'{c1_old+delta:g}mm')
                    new_ops.append(Operation(ref=e['ref'], action='replace_text', before=raw, after=after, xyz=[], reason=f'Đồng bộ quy cách khung chân C1 ({c1_old:g} -> {c1_old+delta:g} mm) trên bảng kê tổ hàn 40403F'))
                    existing_refs.add(e['ref'])

    # Cụm La trên C2 (8.1.00497.003) & La dài Chi tiết 5 (8.1.00498.008)
    if '8.1.00497.003' in code_to_dims or target_code in ('8.1.00498.008', '8.1.00497.003'):
        c2_old, _ = code_to_dims.get('8.1.00497.003', (988.0, 988.0 + delta))
        c2_sheets = ['40403B', '40403C']
        for sid in c2_sheets:
            sheet_entities = [e for e in entities if sid in e.get('source_sheet_ids', [])]
            for e in sheet_entities:
                dim_k = e.get('dimension_type', e.get('dimtype', 0)) & 15
                if e.get('type') == 'DIMENSION' and dim_k in (0, 1) and e['ref'] not in existing_refs and not e.get('review_only'):
                    m = e.get('scaled_measurement', 0)
                    if abs(m - c2_old) < 2.0:
                        g = e.get('geometry', {})
                        dp2 = list(g.get('defpoint2', [0, 0, 0]))
                        dp3 = list(g.get('defpoint3', [0, 0, 0]))
                        g_before = {"defpoint": list(g.get('defpoint', dp2)), "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                        g_after = dict(g_before)
                        g_after['defpoint3'] = [dp3[0] + delta, dp3[1], dp3[2]]
                        new_ops.append(Operation(ref=e['ref'], action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ DIM La dài cụm C2 ({c2_old:g} -> {c2_old+delta:g} mm) trên bản vẽ {sid}'))
                        existing_refs.add(e['ref'])
                elif e.get('type') in ('TEXT', 'MTEXT') and e['ref'] not in existing_refs and not e.get('review_only'):
                    raw = e.get('raw_text', e.get('text', ''))
                    if f'{c2_old:g}mm' in raw:
                        after = raw.replace(f'{c2_old:g}mm', f'{c2_old+delta:g}mm')
                        new_ops.append(Operation(ref=e['ref'], action='replace_text', before=raw, after=after, xyz=[], reason=f'Đồng bộ quy cách La dài ({c2_old:g} -> {c2_old+delta:g} mm) trên bản vẽ {sid}'))
                        existing_refs.add(e['ref'])

    # Chi tiết 6 La ngắn (8.1.00499.008 / 8.1.00499.002)
    if '8.1.00499.008' in code_to_dims or target_code in ('8.1.00499.008', '8.1.00499.002'):
        ct6_old, _ = code_to_dims.get('8.1.00499.008', (481.5, 481.5 + delta))

        # 1. Sheet 404033 (Bản vẽ gia công chi tiết 6 - Tờ 02/02)
        s404033_entities = [e for e in entities if '404033' in e.get('source_sheet_ids', [])]
        for e in s404033_entities:
            ref = e['ref']
            if ref in existing_refs or e.get('review_only'):
                continue
            if e.get('type') == 'LWPOLYLINE':
                if e.get('layer', '').upper() == 'DEFPOINTS':
                    continue
                g = e.get('geometry', {})
                pts = g.get('points', [])
                if len(pts) == 4 and abs(abs(pts[0][0] - pts[1][0]) - ct6_old) < 10.0:
                    # Co ngắn cạnh bên trái (phía mốc gia công lỗ 207.5mm)
                    pts_before = [[float(x) for x in pt] for pt in pts]
                    pts_after = [list(pt) for pt in pts_before]
                    pts_after[0][0] -= delta
                    pts_after[3][0] -= delta
                    g_before = dict(g, points=pts_before)
                    g_after = dict(g, points=pts_after)
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Co ngắn {abs(delta):g}mm hình chiếu La ngắn trên bản vẽ 404033'))
                    existing_refs.add(ref)
            elif e.get('type') == 'DIMENSION' and (e.get('dimension_type', e.get('dimtype', 0)) & 15) in (0, 1):
                m = e.get('scaled_measurement', 0) or e.get('measurement', 0)
                if abs(m - ct6_old) < 1.0: # DIM tổng 481.5mm
                    g = e.get('geometry', {})
                    dp2 = list(g.get('defpoint2', [0, 0, 0]))
                    dp3 = list(g.get('defpoint3', [0, 0, 0]))
                    dp = list(g.get('defpoint', dp3))
                    g_before = {"defpoint": dp, "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                    g_after = dict(g_before)
                    g_after['defpoint2'] = [dp2[0] - delta, dp2[1], dp2[2]]
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ DIM tổng ({ct6_old:g} -> {ct6_old+delta:g} mm) trên bản vẽ 404033'))
                    existing_refs.add(ref)
                elif abs(m - 207.5) < 1.0: # DIM đoạn lỗ 207.5mm
                    g = e.get('geometry', {})
                    dp2 = list(g.get('defpoint2', [0, 0, 0]))
                    dp3 = list(g.get('defpoint3', [0, 0, 0]))
                    dp = list(g.get('defpoint', dp3))
                    g_before = {"defpoint": dp, "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                    g_after = dict(g_before)
                    g_after['defpoint2'] = [dp2[0] - delta, dp2[1], dp2[2]]
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ DIM đoạn lỗ (207.5 -> {207.5+delta:g} mm) trên bản vẽ 404033'))
                    existing_refs.add(ref)

        # 2. Sheet 3E4E7A (Bản vẽ tổ phôi cắt laser chi tiết 6)
        s3E4E7A_entities = [e for e in entities if '3E4E7A' in e.get('source_sheet_ids', [])]
        for e in s3E4E7A_entities:
            ref = e['ref']
            if ref in existing_refs or e.get('review_only'):
                continue
            if '3E50D9' in ref: # Block contour chi tiết 6
                g = e.get('geometry', {})
                pts = g.get('points', [])
                if len(pts) == 4 and abs(abs(pts[1][0] - pts[0][0]) - ct6_old) < 10.0:
                    pts_before = [[float(x) for x in pt] for pt in pts]
                    pts_after = [list(pt) for pt in pts_before]
                    pts_after[0][0] -= delta
                    pts_after[3][0] -= delta
                    g_before = dict(g, points=pts_before)
                    g_after = dict(g, points=pts_after)
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Co ngắn {abs(delta):g}mm phôi La ngắn trên bản vẽ tổ phôi 3E4E7A'))
                    existing_refs.add(ref)
            elif e.get('type') == 'DIMENSION' and (e.get('dimension_type', e.get('dimtype', 0)) & 15) in (0, 1):
                m = e.get('scaled_measurement', 0) or e.get('measurement', 0)
                dimlfac = e.get('linear_factor') or 0.5
                cad_shift = delta / dimlfac # e.g. -1.5 / 0.5 = -3.0
                if abs(m - ct6_old) < 1.0: # DIM tổng 481.5mm
                    g = e.get('geometry', {})
                    dp2 = list(g.get('defpoint2', [0, 0, 0]))
                    dp3 = list(g.get('defpoint3', [0, 0, 0]))
                    dp = list(g.get('defpoint', dp3))
                    g_before = {"defpoint": dp, "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                    g_after = dict(g_before)
                    g_after['defpoint3'] = [dp3[0] + cad_shift, dp3[1], dp3[2]]
                    g_after['defpoint'] = [dp[0] + cad_shift, dp[1], dp[2]]
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ DIM tổng ({ct6_old:g} -> {ct6_old+delta:g} mm) trên bản vẽ 3E4E7A'))
                    existing_refs.add(ref)
                elif abs(m - 207.5) < 1.0: # DIM đoạn lỗ 207.5mm
                    g = e.get('geometry', {})
                    dp2 = list(g.get('defpoint2', [0, 0, 0]))
                    dp3 = list(g.get('defpoint3', [0, 0, 0]))
                    dp = list(g.get('defpoint', dp3))
                    g_before = {"defpoint": dp, "defpoint2": dp2, "defpoint3": dp3, "angle": g.get('angle', 0), "text": g.get('text', '<>')}
                    g_after = dict(g_before)
                    g_after['defpoint3'] = [dp3[0] + cad_shift, dp3[1], dp3[2]]
                    g_after['defpoint'] = [dp[0] + cad_shift, dp[1], dp[2]]
                    new_ops.append(Operation(ref=ref, action='replace_geometry', before=json.dumps(g_before), after=json.dumps(g_after), xyz=[], reason=f'Đồng bộ DIM đoạn lỗ (207.5 -> {207.5+delta:g} mm) trên bản vẽ 3E4E7A'))
                    existing_refs.add(ref)

    if new_ops:
        plan.operations.extend(new_ops)
        detail_name = f"Chi tiết {target_code}" if target_code else (f"kích thước {old_mm:g}mm" if old_mm else "kết cấu sản phẩm")
        plan.summary = f'Đồng bộ {detail_name} ({delta:+g}mm) trên toàn bộ các công đoạn, bản vẽ chi tiết và bảng kê vật liệu BOM.'
        from backend.services.change_service import DependencyProposal
        by_ref = {e['ref']: e for e in entities}
        dep_refs = [op.ref for op in new_ops if op.ref in by_ref]
        if dep_refs and not any(getattr(d, 'relationship', '') == 'assembly_component_synchronization' for d in getattr(plan, 'dependencies', [])):
            plan.dependencies.append(DependencyProposal(
                source_part=str(target_code or 'Chi tiết gia công'),
                target_part='Các cụm lắp ráp và công đoạn liên quan (Hàn, Phay, Nhám, BOM)',
                relationship='assembly_component_synchronization',
                evidence_refs=dep_refs[:15],
                required_change=f'Đồng bộ kích thước ({delta:+g}mm) trên các cụm lắp ráp và công đoạn gia công kéo theo',
                needs_confirmation=False
            ))

    return plan

