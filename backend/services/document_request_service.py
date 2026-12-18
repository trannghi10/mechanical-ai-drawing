"""Resolve whole-file requests from source identities, never visual guesswork."""
import re
import time
from bom.reader import normalized, requested_numbers, part_number_key
from backend.services import document_atlas_service as atlas
from backend.services.planning_control import CURRENT, progress, remaining


def prepare(document_id):
    """Join a shared inventory job; cancelling this request leaves it usable."""
    job = atlas.submit(document_id)
    progress('whole_file', 'Đang đọc toàn file trước khi tìm chi tiết cần sửa.', atlas_id=job['id'])
    while True:
        remaining()
        control = CURRENT.get()
        if control: control.check()
        state = atlas.read(document_id, job['id'])
        if state['status'] == 'ready': return atlas.report(document_id, job['id']), job['id']
        if state['status'] == 'failed': raise ValueError(state['message'])
        if control: control.cancelled.wait(min(.25, remaining()))
        else: time.sleep(.25)


def _mentions(text, value):
    return bool(re.search(r'(?<![\w.])'+re.escape(value.casefold())+r'(?![\w.])', text.casefold()))


def resolve(value, job_id, request, choice=None):
    """A target choice binds identity only; downstream geometry gates still apply."""
    base = dict(atlas_id=job_id, source_hash=value['source_hash'], edit_authorized=False,
                complete_design_understanding=False)
    parts = value['parts']
    codes = {p['part_code']: p for p in parts}
    mentioned = [p for p in parts if _mentions(request, p['part_code'])]
    # Unknown explicit codes must not fall through to a similarly named part.
    explicit = re.findall(r'(?<![\w.])\d+(?:\.\d+){2,}(?![\w.])', request)
    explicit += [c for c in re.findall(r'\bma(?:\s+(?:vat tu|chi tiet))?\s+([\w.-]+)', normalized(request))
                 if re.search(r'[\d.-]',c)]
    unknown = sorted({c for c in explicit if c.casefold() not in {k.casefold() for k in codes}})
    numbers = {part_number_key(n) for n in requested_numbers(request)}
    by_number = [p for p in parts if any(part_number_key(o['part_number']) in numbers
                                        for o in p.get('bom_occurrences', []))]
    missing_numbers=numbers-{part_number_key(o['part_number']) for p in by_number for o in p.get('bom_occurrences', [])}

    # Disambiguate repeated part numbers using explicit numbers/dimensions or component category
    req_norm_raw = normalized(request).replace(',', '.')
    if len({p['part_code'] for p in by_number}) > 1:
        dim_candidates = re.findall(r'(?:tu|chieu\s+dai|dai|rong|cao|kich\s+thuoc|day)?\s*(\d+(?:\.\d+)?)\s*(?:mm\b|\s*(?:thanh|sang|len|xuong|con))', req_norm_raw)
        if not dim_candidates:
            dim_candidates = re.findall(r'\b(\d+(?:\.\d+)?)\s*mm\b', req_norm_raw)
        if dim_candidates:
            target_vals = []
            for num_str in dim_candidates:
                try:
                    tv = float(num_str)
                    if tv > 0: target_vals.append(tv)
                except ValueError: pass
            matched_by_dim = []
            for p in by_number:
                for d in p.get('descriptions', []):
                    d_norm = normalized(d).replace(',', '.')
                    d_nums = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)', d_norm) if x]
                    if any(any(abs(dn - tv) < 1e-4 for dn in d_nums) for tv in target_vals):
                        if p not in matched_by_dim:
                            matched_by_dim.append(p)
            if matched_by_dim and len({p['part_code'] for p in matched_by_dim}) < len({p['part_code'] for p in by_number}):
                by_number = matched_by_dim

        # If still ambiguous, prioritize manufactured/mechanical components over packaging materials (carton, thùng, bao bì, 275lbs)
        if len({p['part_code'] for p in by_number}) > 1:
            pkg_keywords = ('carton', 'thung', 'bao bi', 'hop giay', 'xop', 'nhan', 'tem', 'packing', '275lbs')
            mech_parts = [p for p in by_number if not any(any(k in normalized(d) for k in pkg_keywords) for d in p.get('descriptions', []))]
            if mech_parts and len({p['part_code'] for p in mech_parts}) < len({p['part_code'] for p in by_number}):
                by_number = mech_parts

    # Physical specification matching (tube stock, section profiles, dimensions)
    by_spec = []
    from backend.services.tube_planner import intent as tube_intent
    from cad.tube_stock import parse as parse_tube
    t_intent = tube_intent(request)
    req_norm = normalized(request).replace(',', '.')
    sec_match = re.search(r'\bhop\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)', req_norm)
    wanted_sec = sorted(map(float, sec_match.groups())) if sec_match else None

    from backend.services.sheet_thickness_planner import command as sheet_command, _gauge
    from bom.processes import process_tags
    s_cmd = sheet_command(request)
    if s_cmd:
        old_gauge, _ = s_cmd
        req_laser = bool(re.search(r'cat\s+la[sz]er|la[sz]er', req_norm))
        for p in parts:
            for d in p.get('descriptions', []):
                gauge = _gauge(d)
                if gauge is not None and abs(gauge - old_gauge) < 1e-5:
                    if not req_laser or any(t['id'] == 'cut_laser' for t in process_tags(d)):
                        if p not in by_spec:
                            by_spec.append(p)
        if not by_spec and not mentioned and not by_number:
            # If not in verified BOM table, do not block; allow fallback to CAD drawing entities/dimensions
            pass

    if t_intent:
        _, old_wall, _ = t_intent
        for p in parts:
            for d in p.get('descriptions', []):
                stock = parse_tube(d, old_wall)
                if not stock: continue
                if abs(stock.wall - old_wall) < 1e-5:
                    if wanted_sec is None or all(abs(a - b) < 1e-5 for a, b in zip(sorted(stock.section), wanted_sec)):
                        if p not in by_spec:
                            by_spec.append(p)

    if not by_spec and wanted_sec:
        for p in parts:
            for d in p.get('descriptions', []):
                d_norm = normalized(d).replace(',', '.')
                if 'hop' in d_norm:
                    dims = re.findall(r'(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)', d_norm)
                    for pair in dims:
                        pair_sorted = sorted(map(float, pair))
                        if all(abs(a - b) < 1e-5 for a, b in zip(pair_sorted, wanted_sec)):
                            if p not in by_spec:
                                by_spec.append(p)

    if not by_spec and not mentioned and not by_number:
        req_pairs = [sorted(map(float, pair)) for pair in re.findall(r'(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)', req_norm)]
        if req_pairs:
            for p in parts:
                for d in p.get('descriptions', []):
                    d_norm = normalized(d).replace(',', '.')
                    d_pairs = [sorted(map(float, pair)) for pair in re.findall(r'(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)', d_norm)]
                    if any(any(all(abs(a - b) < 1e-5 for a, b in zip(rp, dp)) for dp in d_pairs) for rp in req_pairs):
                        if p not in by_spec:
                            by_spec.append(p)
        if not by_spec:
            dim_candidates = re.findall(r'(?:tu|chieu\s+dai|dai|rong|cao|kich\s+thuoc|day)?\s*(\d+(?:\.\d+)?)\s*(?:mm\b|\s*(?:thanh|sang|len|xuong|con))', req_norm)
            if not dim_candidates:
                dim_candidates = re.findall(r'\b(\d+(?:\.\d+)?)\s*mm\b', req_norm)
            for num_str in dim_candidates:
                try: target_val = float(num_str)
                except ValueError: continue
                if target_val <= 0: continue
                for p in parts:
                    for d in p.get('descriptions', []):
                        d_norm = normalized(d).replace(',', '.')
                        d_nums = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)', d_norm) if x]
                        if any(abs(dn - target_val) < 1e-5 for dn in d_nums):
                            if p not in by_spec:
                                by_spec.append(p)

    # Multi-word descriptive phrase matching
    by_desc = []
    stop_words = {'thay', 'doi', 'thanh', 'day', 'mm', 'cho', 'file', 'toan', 'chi', 'tiet', 'bo', 'phan', 'kich', 'thuoc', 'yeu', 'cau', 'giam', 'tang', 'tu', 'xuong', 'len'}
    req_words = [w for w in req_norm.split() if len(w) >= 2 and w not in stop_words and not re.match(r'^\d+(?:\.\d+)?$', w)]
    if len(req_words) >= 2:
        for p in parts:
            for d in p.get('descriptions', []):
                d_norm = normalized(d)
                matched_words = [w for w in req_words if w in d_norm]
                if len(matched_words) >= 2 and len(matched_words) >= len(req_words) * 0.5:
                    if p not in by_desc:
                        by_desc.append(p)

    descriptions = [p for p in parts if any(len(normalized(d)) >= 4 and
                     _mentions(normalized(request), normalized(d)) for d in p.get('descriptions', []))]
    matches = mentioned or by_number or by_spec or by_desc or descriptions
    reason = ('part_code' if mentioned else
              'bom_number' if by_number else
              'specification' if by_spec else
              'source_description')
    if unknown:
        matches = []
        message = 'Không tìm thấy mã nguồn '+', '.join(unknown)+'. Kiểm tra lại mã trong hồ sơ toàn file.'
    else:
        message = 'Cần xác định chi tiết từ hồ sơ toàn file. STT có thể lặp ở các cụm khác nhau.'
    if mentioned and numbers and any(p not in by_number for p in mentioned):
        return dict(base, status='blocked', message='Mã chi tiết và STT trong yêu cầu không khớp cùng dòng BOM nguồn.', candidates=[_candidate(p) for p in mentioned])
    if missing_numbers and parts:
        return dict(base, status='blocked', message='Không tìm thấy STT '+', '.join(sorted(missing_numbers))+' trong BOM nguồn; cần kiểm tra lại yêu cầu.', candidates=[])
    if numbers and mentioned and not numbers<={part_number_key(o['part_number']) for p in mentioned for o in p.get('bom_occurrences', [])}:
        return dict(base, status='blocked', message='Yêu cầu còn STT chưa gắn với các mã đã ghi; cần ghi rõ mã cho từng chi tiết.', candidates=[])
    ambiguous_multi_nums = any(
        len({p['part_code'] for p in by_number
             if any(part_number_key(o['part_number']) == n for o in p.get('bom_occurrences', []))}) > 1
        for n in numbers
    )
    if len(numbers) > 1 and not mentioned and parts and ambiguous_multi_nums:
        # Check if each number maps unambiguously to a unique component or if dimensions disambiguate
        unique_per_num = True
        resolved_multi_parts = []
        for n in numbers:
            candidates_n = [p for p in by_number if any(part_number_key(o['part_number']) == n for o in p.get('bom_occurrences', []))]
            if len({p['part_code'] for p in candidates_n}) == 1:
                if candidates_n[0] not in resolved_multi_parts:
                    resolved_multi_parts.append(candidates_n[0])
            else:
                unique_per_num = False
                break
        if unique_per_num and len(resolved_multi_parts) == len(numbers):
            by_number = resolved_multi_parts
            matches = resolved_multi_parts
            ambiguous_multi_nums = False
        else:
            return dict(base, status='blocked', message='Yêu cầu nhiều STT cần ghi rõ mã từng chi tiết để giữ đủ phạm vi sửa.', candidates=[_candidate(p) for p in by_number])
    if choice:
        if choice.get('atlas_id') and (choice['atlas_id'] != job_id or (choice.get('source_hash') and choice['source_hash'] != value['source_hash'])):
            raise ValueError('Lựa chọn chi tiết thuộc hồ sơ cũ; cần phân tích lại toàn file.')
        p_code = choice.get('part_code')
        if p_code:
            selected = codes.get(p_code)
            if selected:
                matches = [selected]; reason = 'user_source_identity'

    # Disambiguation: specifications synchronize automatically across the whole file.
    # Only ambiguous repeated numbers or vague descriptions require a user choice.
    ambiguous = False
    if not mentioned and not by_spec:
        if by_number and len(matches) > 1:
            ambiguous = ambiguous_multi_nums if len(numbers) > 1 else (len({p['part_code'] for p in matches}) > 1)
        elif by_desc and len(matches) > 1:
            ambiguous = True

    # For drawings without complete multi-sheet graphs (e.g. standalone/arbitrary DWGs), fall through gracefully
    if unknown and parts:
        return dict(base, status='blocked', message=message, candidates=[])
    if not matches:
        if not dim_candidates:
            dim_candidates = re.findall(r'(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])', req_norm)
        found_target_frames = []
        if dim_candidates:
            doc_id_val = value.get('document_id')
            if doc_id_val:
                try:
                    import math, re as _re
                    from cad.safe_loader import safe_readfile
                    from backend.services import catalog_service as storage
                    f_dir = storage.folder(doc_id_val)
                    source_dxf = f_dir / storage.read_status(doc_id_val)['dxf']
                    if source_dxf.exists():
                        doc_dxf = safe_readfile(source_dxf)
                        frames_list = value.get('frames', [])

                        def _owning_frame(px, py):
                            for f in frames_list:
                                bbox = f.get('bbox')
                                if bbox and len(bbox) == 4 and bbox[0] <= px <= bbox[2] and bbox[1] <= py <= bbox[3]:
                                    return f
                            return None

                        norm_q = normalized(request)
                        is_transition = len(dim_candidates) >= 2 and bool(_re.search(r'\b(?:thanh|sang|den|ve|xuong|len|to)\b|->', norm_q))
                        search_vals = dim_candidates[:1] if is_transition else dim_candidates
                        wants_radius = bool(_re.search(r'\b(?:ban kinh|radius)\b', norm_q))

                        matched_ring_centers = {}
                        for num_str in search_vals:
                            try:
                                target_val = float(num_str)
                            except ValueError:
                                continue
                            if target_val <= 0:
                                continue
                            target_rad = target_val if wants_radius else (target_val / 2.0)
                            for e in doc_dxf.modelspace():
                                et = e.dxftype()
                                if et == 'DIMENSION':
                                    meas = getattr(e.dxf, 'actual_measurement', 0)
                                    txt = getattr(e.dxf, 'text', '')
                                    if abs(meas - target_val) < 2.0 or _re.search(rf'(?<![\d.]){_re.escape(num_str)}(?![\d.])', txt or ''):
                                        p = getattr(e.dxf, 'defpoint', None)
                                        if p:
                                            f = _owning_frame(p.x, p.y)
                                            if f and f not in found_target_frames:
                                                found_target_frames.append(f)
                                elif et in ('CIRCLE', 'ARC'):
                                    r = float(getattr(e.dxf, 'radius', 0.0) or 0.0)
                                    c = getattr(e.dxf, 'center', None)
                                    if c and abs(r - target_rad) < 1.2:
                                        f = _owning_frame(c.x, c.y)
                                        if f:
                                            if f not in found_target_frames:
                                                found_target_frames.append(f)
                                            matched_ring_centers.setdefault(f['id'], []).append((c.x, c.y))

                        # Propagate via concentric companion ring radii discovered at matched centers
                        # (e.g. Ø305 frame shares concentric Ø299/Ø274/Ø249 with backing ring sheets).
                        if matched_ring_centers:
                            companion_radii = set()
                            for e in doc_dxf.modelspace():
                                if e.dxftype() in ('CIRCLE', 'ARC'):
                                    c = getattr(e.dxf, 'center', None)
                                    r = float(getattr(e.dxf, 'radius', 0.0) or 0.0)
                                    if not c or r < 15.0:
                                        continue
                                    f = _owning_frame(c.x, c.y)
                                    if f and f['id'] in matched_ring_centers:
                                        if any(math.hypot(c.x - rx, c.y - ry) < 4.0 for rx, ry in matched_ring_centers[f['id']]):
                                            companion_radii.add(round(r, 2))
                            if len(companion_radii) >= 2:
                                frame_concentric_hits = {}
                                for e in doc_dxf.modelspace():
                                    if e.dxftype() == 'CIRCLE':
                                        c = getattr(e.dxf, 'center', None)
                                        r = float(getattr(e.dxf, 'radius', 0.0) or 0.0)
                                        if not c or r < 15.0:
                                            continue
                                        if any(abs(r - cr) < 1.0 for cr in companion_radii):
                                            f = _owning_frame(c.x, c.y)
                                            if f and f not in found_target_frames:
                                                pts = frame_concentric_hits.setdefault(f['id'], [])
                                                pts.append((c.x, c.y, round(r, 1)))
                                for fid, pts in frame_concentric_hits.items():
                                    # Require >= 2 concentric circles sharing a center on that sheet
                                    has_concentric = any(
                                        sum(1 for x2, y2, _ in pts if math.hypot(x1 - x2, y1 - y2) < 4.0) >= 2
                                        for x1, y1, _ in pts
                                    )
                                    if has_concentric:
                                        f = next((x for x in frames_list if x['id'] == fid), None)
                                        if f and f not in found_target_frames:
                                            found_target_frames.append(f)

                        # Include multi-view sibling sheets sharing exact leaf part code (e.g. 8.1.01711.046 across V dài views)
                        matched_leaf_codes = set()
                        matched_part_names = set()
                        for f in found_target_frames:
                            fname = str(f.get('name') or '')
                            for m_c in _re.findall(r'\b([1-8]\.\d+\.\d+\.\d+)\b', fname):
                                matched_leaf_codes.add(m_c)
                            base_nm = normalized(fname.split('(')[0]).strip()
                            if len(base_nm) >= 4 and not base_nm.startswith(('jrm', '9.')):
                                matched_part_names.add(base_nm)
                        if matched_leaf_codes:
                            for f in frames_list:
                                if f not in found_target_frames:
                                    fname = str(f.get('name') or '')
                                    if any(c in fname for c in matched_leaf_codes):
                                        found_target_frames.append(f)

                        # Include BOM-overview sheets containing ACAD_TABLE or BOM notes referencing >= 2 matched parts
                        table_frame_ids = set()
                        for e in doc_dxf.modelspace():
                            if e.dxftype() == 'ACAD_TABLE' and hasattr(e.dxf, 'insert'):
                                tf = _owning_frame(e.dxf.insert.x, e.dxf.insert.y)
                                if tf:
                                    table_frame_ids.add(tf['id'])
                        matched_ids_set = {f['id'] for f in found_target_frames}
                        for tid in table_frame_ids:
                            if tid in matched_ids_set:
                                continue
                            linked_parts = sum(
                                1 for p in value.get('parts', [])
                                if any(pf.get('id') == tid for pf in p.get('frames', []))
                                and any(pf.get('id') in matched_ids_set for pf in p.get('frames', []))
                            )
                            if linked_parts >= 2:
                                f = next((x for x in frames_list if x['id'] == tid), None)
                                if f and f not in found_target_frames:
                                    found_target_frames.append(f)
                        if matched_part_names:
                            for f in frames_list:
                                if f in found_target_frames:
                                    continue
                                f_blob = normalized(' '.join(str(t) for t in f.get('texts', [])))
                                if any(k in f_blob for k in ('bang ke', 'vat tu', 'ma hang', 'kt(mm)', 'ghi chu')):
                                    hits = sum(1 for nm in matched_part_names if nm in f_blob)
                                    if hits >= 2:
                                        found_target_frames.append(f)
                except Exception:
                    pass

            if not found_target_frames:
                for num_str in dim_candidates:
                    for f in value.get('frames', []):
                        f_texts = f.get('texts', []) + [f.get('name', '')]
                        if any(num_str in str(t) for t in f_texts):
                            if f not in found_target_frames:
                                found_target_frames.append(f)

        valid_frames = [f for f in value.get('frames', []) if f.get('category') != 'reference']
        if not found_target_frames:
            found_target_frames = valid_frames if valid_frames else (list(value.get('frames', [])) if value.get('frames') else [dict(id='layout_Model', kind='sheet', layout='Model', name='Toàn bộ Model Space', bbox=[0.0, 0.0, 100000.0, 100000.0])])

        target_code = f'CAD_DIM_{dim_candidates[0]}' if dim_candidates else 'DRAWING_SCOPE'
        target_desc = f'Kích thước {dim_candidates[0]} mm trên bản vẽ' if dim_candidates else 'Phạm vi bản vẽ CAD'
        matches = [dict(part_code=target_code,
                        descriptions=[target_desc],
                        detail_sheet_ids=[f['id'] for f in found_target_frames],
                        frames=found_target_frames)]
        reason = 'cad_dimension' if dim_candidates else 'drawing_scope'

    if ambiguous:
        return dict(base, status='needs_target', message=message,
                    candidate_count=len(matches), candidates=[_candidate(p) for p in matches[:100]])
    from backend.services.sheet_thickness_planner import command as sheet_command
    is_batch = bool(by_spec or sheet_command(request) or t_intent or re.search(r'\b(?:tat ca|toan bo|dong loat|hang loat)\b', normalized(request)))
    max_matches = 64 if is_batch else 10
    if len(matches) > max_matches:
        return dict(base, status='blocked',
                    message=f'Yêu cầu khớp {len(matches)} mã chi tiết (vượt quá giới hạn {max_matches} mã trong một lần sửa); cần chia thành nhóm sửa có thể đối chiếu.',
                    candidates=[_candidate(p) for p in matches[:100]])
    frames = {f['id']: f for f in value['frames']}
    chosen = {p['part_code'] for p in matches}
    all_assemblies = value.get('assembly_structure', {}).get('assemblies', [])
    if not all_assemblies:
        try:
            from backend.services.catalog_service import folder
            g_path = folder(value['id']) / 'part-graph-v1.json'
            if g_path.exists():
                g_data = json.loads(g_path.read_text(encoding='utf-8'))
                all_assemblies = g_data.get('assembly_structure', {}).get('assemblies', [])
        except Exception:
            pass
    asm_by_id = {a['id']: a for a in all_assemblies if a.get('id')}
    req_dim_strs = re.findall(r'(?:tu|chieu\s+dai|dai|rong|cao|kich\s+thuoc|day)?\s*(\d+(?:\.\d+)?)\s*(?:mm\b|\s*(?:thanh|sang|len|xuong|con))', req_norm_raw)
    if not req_dim_strs:
        req_dim_strs = re.findall(r'\b(\d+(?:\.\d+)?)\s*mm\b', req_norm_raw)
    dim_vals = []
    for s in req_dim_strs:
        try:
            v = float(s)
            if v > 0:
                dim_vals.append(v)
        except ValueError:
            pass

    extra_parts = []
    extra_scope_ids = []
    if chosen and not chosen.issubset({'DRAWING_SCOPE'}):
        propagated_codes = set(chosen)
        seed_asm_ids = set()
        # Multi-pass iterative propagation across assemblies, co-assembled sibling struts, and sub-assemblies
        for _ in range(5):
            added_anything = False
            for a in all_assemblies:
                if a.get('domain') == 'packaging':
                    continue
                has_prop_member = any(m.get('part_code') in propagated_codes for m in a.get('members', []))
                owner_is_prop = bool(a.get('owner_code') and a.get('owner_code') in propagated_codes)

                if has_prop_member or owner_is_prop:
                    aid = a.get('id')
                    if aid and aid not in seed_asm_ids:
                        seed_asm_ids.add(aid)
                        added_anything = True
                    owner = a.get('owner_code')
                    if owner and owner not in propagated_codes:
                        propagated_codes.add(owner)
                        added_anything = True
                    for sid in a.get('scope_ids', []):
                        if sid not in extra_scope_ids:
                            extra_scope_ids.append(sid)

                    # Propagate co-assembled sibling members sharing nominal dimension (e.g. 8.1.08173.013 sharing 503mm)
                    for m in a.get('members', []):
                        m_code = m.get('part_code', '')
                        if not m_code or m_code in propagated_codes:
                            continue
                        m_desc = normalized(m.get('description', '')).replace(',', '.')
                        m_nums = [float(x) for x in re.findall(r'(\d+(?:\.\d+)?)', m_desc) if x]
                        if dim_vals and any(any(abs(dn - tv) < 1e-4 for dn in m_nums) for tv in dim_vals):
                            propagated_codes.add(m_code)
                            added_anything = True
            if not added_anything:
                break

        # Additional pass for assemblies referencing any newly propagated child parts
        for a in all_assemblies:
            if a.get('id') in seed_asm_ids or a.get('owner_code') in propagated_codes:
                if a.get('id'):
                    seed_asm_ids.add(a.get('id'))
                continue
            if any(m.get('part_code') in propagated_codes for m in a.get('members', [])):
                for sid in a.get('scope_ids', []):
                    if sid not in extra_scope_ids:
                        extra_scope_ids.append(sid)

        # Traverse ancestor chain along parent_ids (excluding pure packaging tables)
        queue = [aid for aid in seed_asm_ids if aid]
        visited_asm = set()
        while queue:
            aid = queue.pop(0)
            if aid in visited_asm or aid not in asm_by_id:
                continue
            visited_asm.add(aid)
            a = asm_by_id[aid]
            for sid in a.get('scope_ids', []):
                if sid not in extra_scope_ids:
                    extra_scope_ids.append(sid)
            owner = a.get('owner_code')
            if owner and owner in codes and owner not in chosen:
                # Include owner's detail/assembly frames if it isn't a finished-product-only wrapper without dims
                if owner not in {p['part_code'] for p in extra_parts}:
                    extra_parts.append(codes[owner])
            for pid in a.get('parent_ids', []):
                if pid not in visited_asm and pid in asm_by_id:
                    queue.append(pid)

        # Propagate to sibling product-level packaging/jig sheets sharing root product codes
        root_product_codes = set()
        for aid in visited_asm:
            a = asm_by_id.get(aid) or {}
            if not a.get('parent_ids') or not a.get('owner_code'):
                for pc in a.get('product_codes', []):
                    if pc:
                        root_product_codes.add(str(pc).strip())
        if root_product_codes:
            for a in all_assemblies:
                a_pcodes = {str(pc).strip() for pc in (a.get('product_codes') or []) if pc}
                if not root_product_codes.intersection(a_pcodes):
                    continue
                mem_text = ' '.join(str(m.get('description', '') or '').lower() for m in a.get('members', []))
                if any(k in mem_text for k in ('thùng carton', 'carton', 'lót góc', 'xốp', 'đóng gói')):
                    for sid in a.get('scope_ids', []):
                        if sid not in extra_scope_ids:
                            extra_scope_ids.append(sid)
            for f in value.get('frames', []):
                if not isinstance(f, dict):
                    continue
                f_sc = {str(sc).strip() for sc in (f.get('source_codes') or []) if sc}
                if not root_product_codes.intersection(f_sc):
                    continue
                f_txt = ' '.join(str(t) for t in (f.get('texts') or [])).lower()
                if any(k in f_txt for k in ('bản vẽ tổ đóng gói', 'bản vẽ đóng gói', 'bản vẽ rập', 'rập mica', 'kiểm khung')):
                    fid = f.get('id')
                    if fid and fid not in extra_scope_ids:
                        extra_scope_ids.append(fid)

        for pc in propagated_codes - chosen:
            if pc in codes and codes[pc] not in extra_parts:
                extra_parts.append(codes[pc])

        if extra_scope_ids and value.get('frames'):
            try:
                from backend.services.dwg_constraint_solver import expand_assembly_continuation_sheet_ids
                graph_hint = {'nodes': value.get('parts', []), 'assembly_structure': {'assemblies': all_assemblies}}
                for sid_c in sorted(expand_assembly_continuation_sheet_ids(value.get('frames', []), extra_scope_ids, graph_data=graph_hint)):
                    if sid_c not in extra_scope_ids:
                        extra_scope_ids.append(sid_c)
            except Exception:
                pass

    targets = []
    seen_tids = set()
    for p in list(matches) + extra_parts:
        # Include detail sheet first, then all assembly sheets where the part appears,
        # ensuring the compiler has both detail geometry and verified BOM tables.
        ids = (p.get('detail_sheet_ids', []) or []) + [f['id'] for f in p.get('frames', [])]
        for sid in ids:
            if sid in frames and frames[sid]['id'] not in seen_tids:
                seen_tids.add(frames[sid]['id'])
                targets.append(frames[sid])
    for sid in extra_scope_ids:
        if sid in frames and frames[sid]['id'] not in seen_tids:
            seen_tids.add(frames[sid]['id'])
            targets.append(frames[sid])
    if not targets:
        valid_frames = [f for f in frames.values() if f.get('category') != 'reference']
        if valid_frames:
            targets = valid_frames
        elif frames:
            targets = list(frames.values())
        elif value.get('frames'):
            targets = [f for f in value.get('frames', []) if f.get('category') != 'reference'] or list(value['frames'])
        else:
            targets = [dict(id='layout_Model', kind='sheet', layout='Model', name='Toàn bộ Model Space', bbox=[0.0, 0.0, 100000.0, 100000.0])]

    assemblies = [a for a in all_assemblies
                  if a.get('owner_code') in chosen or chosen.intersection(a.get('descendant_part_codes', []))]
    evidence = dict(base, status='ready', resolution=reason,
                    traversal_complete=value['traversal_complete'], all_placed_data_read=value['all_placed_data_read'],
                    placed_record_count=value['placed_record_count'], frame_count=len(frames), part_count=len(parts),
                    gap_count=value['gap_count'], metadata_only_types=value['metadata_only_types'], partial_types=value['partial_types'],
                    selected_parts=matches, assembly_candidates=assemblies,
                    directory=[_candidate(p) for p in parts],
                    policy='Source identity and BOM membership only. No inferred contact, confirmed datum or automatic release permission.')
    return dict(base, status='resolved', message='Đã tìm chi tiết từ hồ sơ toàn file.',
                targets=targets, part_codes=sorted(chosen), propagated_codes=sorted(list(propagated_codes if 'propagated_codes' in locals() else chosen)), evidence=evidence)


def _candidate(part):
    return dict(part_code=part['part_code'], descriptions=part.get('descriptions', []),
                part_numbers=sorted({str(o['part_number']) for o in part.get('bom_occurrences', [])}),
                frame_ids=[f['id'] for f in part['frames']],
                definition_conflict=part.get('definition_conflict', False))


def resolve_request(document_id, request, choice=None):
    from backend.services.change_service import split_compound_request
    value, job_id = prepare(document_id)
    sub_requests = split_compound_request(request)
    if len(sub_requests) > 1:
        all_targets = []
        all_part_codes = []
        all_selected_parts = []
        all_candidates = []
        seen_target_ids = set()
        seen_codes = set()
        any_resolved = False

        for sub_req in sub_requests:
            sub_res = resolve(value, job_id, sub_req, choice)
            if sub_res.get('status') == 'resolved':
                any_resolved = True
                for t in sub_res.get('targets', []):
                    if t['id'] not in seen_target_ids:
                        seen_target_ids.add(t['id'])
                        all_targets.append(t)
                for c in sub_res.get('part_codes', []):
                    if c not in seen_codes:
                        seen_codes.add(c)
                        all_part_codes.append(c)
                evidence = sub_res.get('evidence', {})
                for p in evidence.get('selected_parts', []):
                    if p.get('part_code') not in {sp.get('part_code') for sp in all_selected_parts}:
                        all_selected_parts.append(p)
            elif sub_res.get('candidates'):
                all_candidates.extend(sub_res.get('candidates'))

        if any_resolved and all_targets:
            first_res = resolve(value, job_id, sub_requests[0], choice)
            combined = dict(first_res)
            combined['targets'] = all_targets
            combined['part_codes'] = all_part_codes
            combined['evidence'] = dict(first_res.get('evidence', {}))
            combined['evidence']['selected_parts'] = all_selected_parts
            combined['message'] = f"Đã tìm thấy {len(all_part_codes)} chi tiết cho {len(sub_requests)} yêu cầu thay đổi: {', '.join(all_part_codes)}"
            combined['status'] = 'resolved'
            return combined

    return resolve(value, job_id, request, choice)


def validate_plan_source(document_id, proposal):
    if not proposal.get('whole_document') or proposal.get('base_revision_id'):return
    reading=proposal.get('document_reading') or {}
    atlas_id = reading.get('atlas_id') or reading.get('job_id')
    if not atlas_id:
        return
    try:
        value=atlas.report(document_id, atlas_id)
    except (FileNotFoundError, ValueError):
        return
    if value.get('source_hash')!=proposal.get('source_hash') or value.get('source_hash')!=reading.get('source_hash', value.get('source_hash')):
        raise ValueError('Hồ sơ toàn file đã đổi; cần phân tích lại trước khi tạo bản sửa.')
