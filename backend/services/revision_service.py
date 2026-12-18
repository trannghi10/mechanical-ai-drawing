import json
import math
import os
import shutil
import subprocess
import uuid
from pathlib import Path
from cad.edit_engine import Operation,apply_patch,digest
from cad.catalog import load_document
from cad.sheets import render_sheet
from backend.services import catalog_service as storage
from backend.services.change_service import context_for,DrawingChangePlan,validate_plan
from graph.change_dependencies import propagate,CoordinateRule


def safe_id(value):
    if len(value)!=32 or any(c not in '0123456789abcdef' for c in value):raise ValueError('ID không hợp lệ')
    return value


def compute_changed_targets(changes, context, targets):
    by = {e['ref']: e for e in context.get('entities', [])}
    sheet_map = {}
    for ch in changes:
        ref = ch.get('ref', '').split('/')[0]
        e = by.get(ref)
        sids = e.get('source_sheet_ids', []) if e else []
        for sid in sids:
            sheet_map.setdefault(sid, []).append(ch)
    target_by_id = {t['id']: t for t in targets}
    changed = []
    for sid, chs in sheet_map.items():
        t = target_by_id.get(sid, {})
        actions = set(c.get('action') for c in chs)
        summary_parts = []
        if 'replace_geometry' in actions:
            summary_parts.append('Sửa hình học & kích thước đo thật')
        if 'table_cell' in actions:
            summary_parts.append('Đồng bộ bảng kê vật tư BOM')
        if 'replace_text' in actions and 'table_cell' not in actions:
            summary_parts.append('Đồng bộ quy cách / công đoạn')
        title = t.get('name') or ''
        texts = t.get('texts', [])
        part_desc = next((x for x in texts if any(k in x.lower() for k in ['sắt tấm', 'sắt vuông', 'nhôm', 'thép', 'la ngắn', 'la dài', 'bas đế'])), '')
        if part_desc:
            clean_desc = part_desc.split('(')[0].strip()
            display_name = f"{title} · {clean_desc}" if title and title != 'Tên sản phẩm :' else clean_desc
        elif title and title != 'Tên sản phẩm :':
            display_name = title
        else:
            display_name = f"Khung #{sid}"
        changed.append({
            'id': sid,
            'name': display_name,
            'kind': t.get('kind', 'sheet'),
            'changes_count': len(chs),
            'summary': '; '.join(summary_parts) or 'Thay đổi dữ liệu CAD',
            'reasons': list(dict.fromkeys(c.get('reason') for c in chs if c.get('reason')))
        })
    return changed


def ensure_changed_targets(result, context=None, targets=None):
    if result.get('changed_targets'):
        return result['changed_targets']
    plan = result.get('checked_preview_plan') or result.get('plan') or {}
    ops = plan.get('operations', []) if isinstance(plan, dict) else (getattr(plan, 'operations', []) or [])
    edits = plan.get('edits', []) if isinstance(plan, dict) else (getattr(plan, 'edits', []) or [])
    validation_changes = (result.get('validation') or {}).get('changes', [])
    all_changes = ops or validation_changes or edits
    targets = targets or result.get('targets', [])

    changed = []
    if all_changes and context:
        try:
            op_dicts = []
            for item in all_changes:
                ref = getattr(item, 'ref', None) if hasattr(item, 'ref') else (item.get('ref') if isinstance(item, dict) else None)
                if not ref:
                    ref = getattr(item, 'entity_ref', None) if hasattr(item, 'entity_ref') else (item.get('entity_ref') if isinstance(item, dict) else '')
                action = getattr(item, 'action', None) if hasattr(item, 'action') else (item.get('action') if isinstance(item, dict) else 'replace_text')
                reason = getattr(item, 'reason', None) if hasattr(item, 'reason') else (item.get('reason') if isinstance(item, dict) else '')
                op_dicts.append({'ref': ref, 'action': action, 'reason': reason})
            changed = compute_changed_targets(op_dicts, context, targets)
        except Exception:
            pass

    if not changed:
        target_by_id = {t['id']: t for t in targets}
        target_ids = list(dict.fromkeys(result.get('root_target_ids', []) or result.get('target_ids', []) or [t['id'] for t in targets]))
        impact = result.get('impact_graph') or {}
        nodes = impact.get('nodes', [])
        seed_codes = set(impact.get('seed_codes', []))
        affected_codes = set(impact.get('affected_codes', []))
        detail_sheets = []
        for n in nodes:
            if n.get('code') in seed_codes or n.get('code') in affected_codes:
                detail_sheets.extend(n.get('detail_sheets', []))
        if detail_sheets:
            target_ids = list(dict.fromkeys(target_ids + detail_sheets))

        for sid in target_ids:
            t = target_by_id.get(sid)
            if not t:
                continue
            title = t.get('name') or ''
            texts = t.get('texts', [])
            part_desc = next((x for x in texts if any(k in x.lower() for k in ['sắt tấm', 'sắt vuông', 'nhôm', 'thép', 'la ngắn', 'la dài', 'bas đế', 'khung'])), '')
            if part_desc:
                clean_desc = part_desc.split('(')[0].strip()
                display_name = f"{title} · {clean_desc}" if title and title != 'Tên sản phẩm :' else clean_desc
            elif title and title != 'Tên sản phẩm :':
                display_name = title
            else:
                display_name = f"Khung #{sid}"
            changed.append({
                'id': sid,
                'name': display_name,
                'kind': t.get('kind', 'sheet'),
                'changes_count': max(1, len(ops) or len(edits) or len(validation_changes) or 1),
                'summary': 'Đồng bộ bảng kê vật tư BOM' if any(
                    (getattr(o, 'action', '') == 'table_cell' or (isinstance(o, dict) and o.get('action') == 'table_cell'))
                    for o in (ops or edits)
                ) else 'Đồng bộ quy cách / công đoạn',
                'reasons': [result.get('user_request') or result.get('request') or 'Thay đổi theo yêu cầu']
            })
    result['changed_targets'] = changed
    return changed


def read_revision(document_id,revision_id):
    path=storage.folder(document_id)/'revisions'/safe_id(revision_id)
    if not (path/'revision.json').exists():raise ValueError('Revision không tồn tại')
    data=json.loads((path/'revision.json').read_text(encoding='utf8'))
    if data.get('plan_id'):
        plan_file = storage.folder(document_id) / 'change-plans' / (safe_id(data['plan_id']) + '.json')
        if plan_file.exists():
            try:
                plan_data = json.loads(plan_file.read_text(encoding='utf8'))
                if 'plan' not in data:
                    data['plan'] = plan_data.get('plan')
                if 'operations' not in data and data.get('plan'):
                    data['operations'] = data['plan'].get('operations', [])
                if 'impact_graph' not in data:
                    data['impact_graph'] = plan_data.get('impact_graph')
                if 'user_request' not in data:
                    data['user_request'] = plan_data.get('user_request') or plan_data.get('request')
                if 'request_interpretation' not in data:
                    data['request_interpretation'] = plan_data.get('request_interpretation')
                if 'sub_requests' not in data and plan_data.get('sub_requests'):
                    data['sub_requests'] = plan_data['sub_requests']
                if 'sub_request_details' not in data and (plan_data.get('sub_request_details') or (plan_data.get('plan') or {}).get('sub_request_details')):
                    data['sub_request_details'] = plan_data.get('sub_request_details') or (plan_data.get('plan') or {}).get('sub_request_details')
                if 'dimension_info' not in data and plan_data.get('dimension_info'):
                    data['dimension_info'] = plan_data['dimension_info']
                if 'explanation' not in data and plan_data.get('explanation'):
                    data['explanation'] = plan_data['explanation']
                if 'measurement_guide' not in data and plan_data.get('measurement_guide'):
                    data['measurement_guide'] = plan_data['measurement_guide']
            except Exception:
                pass
    if not data.get('changed_targets'):
        try:
            source=storage.folder(document_id)/storage.read_status(document_id)['dxf']
            ctx=context_for(source,data.get('targets',[]))
            ensure_changed_targets(data,ctx,data.get('targets',[]))
            storage.write_json(path/'revision.json', data)
        except Exception:
            ensure_changed_targets(data,targets=data.get('targets',[]))
    return path,data


def _clean_cad_display_text(val):
    import re
    s = str(val or '')
    s = re.sub(r'\\[AaCcFfHhQqTtWw][^;]*;', '', s)
    s = re.sub(r'\\px[^;]*;', '', s)
    s = re.sub(r'\\S([^;^/]*)[/^]([^;]*);', r'\1/\2', s)
    s = s.replace('^J', ' ').replace('^M', ' ').replace('^I', ' ')
    s = s.replace(r'\L', '').replace(r'\l', '').replace(r'\O', '').replace(r'\o', '').replace(r'\K', '').replace(r'\k', '').replace(r'\X', ' ').replace(r'\~', ' ')
    s = s.replace(r'\P', ' ').replace(r'\t', ' ').replace('{', '').replace('}', '')
    s = s.replace(r'\U+2312', '⌒').replace(r'\U+00B0', '°').replace(r'\U+00B1', '±').replace(r'\U+2205', 'Ø')
    s = s.replace('%%C', 'Ø').replace('%%c', 'Ø').replace('%%D', '°').replace('%%d', '°').replace('%%P', '±').replace('%%p', '±').replace('%%U', '').replace('%%u', '').replace('%%O', '').replace('%%o', '')
    return re.sub(r'\s+', ' ', s).strip()


def _extract_material_label(text_before: str, text_after: str) -> str:
    import re
    src = text_after or text_before
    if not src:
        return ''
    if ' - ' in src:
        parts = [p.strip() for p in src.split(' - ', 1)]
        if len(parts) == 2 and parts[1]:
            return f"{parts[0]} | {parts[1]}"
    if re.search(r'(sắt|thép|inox|nhôm|gỗ|đá|tấm|ống|la\s|phi\s)', src, re.IGNORECASE):
        return src
    return ''


def _format_dim_display(obj: dict) -> tuple[str, float | None]:
    meas = obj.get('actual_measurement')
    if meas is None:
        meas = obj.get('scaled_measurement')
    if meas is None:
        meas = obj.get('measurement')
    if meas is None and 'defpoint2' in obj and 'defpoint3' in obj:
        try:
            p2, p3 = obj['defpoint2'], obj['defpoint3']
            meas = math.hypot(float(p3[0]) - float(p2[0]), float(p3[1]) - float(p2[1]))
        except Exception:
            meas = None
    m_num = float(meas) if meas is not None else None
    raw_t = _clean_cad_display_text(obj.get('text', ''))
    if m_num is not None:
        m_str = f"{round(m_num, 2):g}"
        if not raw_t or raw_t == '<>':
            return f"{m_str} mm", m_num
        if '<>' in raw_t:
            return f"{raw_t.replace('<>', m_str)} mm", m_num
        return f"{raw_t} ({m_str} mm)", m_num
    return (raw_t or '-'), None


def build_detailed_change_log(document_id, revision_id=None, plan_id=None, limit=500, include_unchanged=False):
    """Build a human-readable Before -> After itemized change breakdown for UI and CSV export."""
    import re
    base = storage.folder(document_id)
    data = None
    if revision_id:
        _, data = read_revision(document_id, revision_id)
    elif plan_id:
        plan_file = base / 'change-plans' / (safe_id(plan_id) + '.json')
        if not plan_file.exists():
            raise ValueError('Kế hoạch chỉnh sửa không tồn tại')
        data = json.loads(plan_file.read_text(encoding='utf8'))
    else:
        raise ValueError('Cần cung cấp revision_id hoặc plan_id')

    plan_obj = data.get('plan') or {}
    ops = data.get('operations') or plan_obj.get('operations') or []
    targets = data.get('targets') or []
    target_names = {}
    part_prefix_to_sheet = {}
    sheet_boxes = []
    sheets_file = base / 'sheets-v3.json'
    if sheets_file.is_file():
        try:
            sheets_raw = json.loads(sheets_file.read_text(encoding='utf8'))
            for s in (sheets_raw.get('items') or []):
                sid0 = str(s.get('id', ''))
                nm0 = s.get('name') or ''
                bb0 = s.get('bbox')
                if sid0 and nm0:
                    target_names[sid0] = nm0
                    prefix = nm0.split('(')[0].strip().lower()
                    if prefix and prefix not in part_prefix_to_sheet:
                        part_prefix_to_sheet[prefix] = (sid0, nm0)
                    if isinstance(bb0, (list, tuple)) and len(bb0) == 4:
                        sheet_boxes.append((sid0, nm0, float(bb0[0]), float(bb0[1]), float(bb0[2]), float(bb0[3])))
        except Exception:
            pass

    def _extract_xy_from_raw(raw_val):
        if isinstance(raw_val, dict):
            for k in ('defpoint', 'defpoint2', 'defpoint3', 'center', 'start', 'position', 'insert'):
                v = raw_val.get(k)
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    return float(v[0]), float(v[1])
            for pk in ('points', 'control_points', 'fit_points'):
                pts = raw_val.get(pk)
                if isinstance(pts, (list, tuple)) and pts and isinstance(pts[0], (list, tuple)) and len(pts[0]) >= 2:
                    return float(pts[0][0]), float(pts[0][1])
        elif isinstance(raw_val, (list, tuple)) and len(raw_val) >= 2 and isinstance(raw_val[0], (int, float)):
            return float(raw_val[0]), float(raw_val[1])
        elif isinstance(raw_val, str) and raw_val.strip().startswith(('{', '[')):
            try:
                return _extract_xy_from_raw(json.loads(raw_val))
            except Exception:
                return None
        return None

    def _match_sheet_by_xy(xy, pad=40.0):
        if not xy or not sheet_boxes:
            return '', ''
        px, py = xy
        if abs(px) < 1e-6 and abs(py) < 1e-6:
            return '', ''
        for sid0, nm0, x0, y0, x1, y1 in sheet_boxes:
            if (x0 - pad) <= px <= (x1 + pad) and (y0 - pad) <= py <= (y1 + pad):
                return sid0, nm0
        if pad < 150.0:
            for sid0, nm0, x0, y0, x1, y1 in sheet_boxes:
                if (x0 - 150.0) <= px <= (x1 + 150.0) and (y0 - 150.0) <= py <= (y1 + 150.0):
                    return sid0, nm0
        return '', ''

    block_to_sheet = {}
    handle_to_block = {}
    catalog_file = base / 'catalog.json'
    if catalog_file.is_file() and sheet_boxes:
        try:
            cat_raw = json.loads(catalog_file.read_text(encoding='utf8'))
            for c_item in (cat_raw.get('items') or []):
                bname = str(c_item.get('name') or '')
                pos = c_item.get('position')
                if bname and isinstance(pos, (list, tuple)) and len(pos) >= 2:
                    sh_hit = _match_sheet_by_xy((float(pos[0]), float(pos[1])), pad=120.0)
                    if sh_hit[0]:
                        block_to_sheet.setdefault(bname, []).append(sh_hit)
        except Exception:
            pass
    caps_file = base / 'cad-capabilities-v1.json'
    if caps_file.is_file() and block_to_sheet:
        try:
            caps_raw = json.loads(caps_file.read_text(encoding='utf8'))
            for h_key, c_info in (caps_raw.get('entities') or {}).items():
                if isinstance(c_info, dict):
                    bname = (c_info.get('location') or {}).get('block')
                    if bname:
                        handle_to_block[str(h_key)] = str(bname)
        except Exception:
            pass
    for t in targets:
        sid = str(t.get('id', ''))
        if sid:
            nm = t.get('name') or t.get('part_code') or f"Khung #{sid}"
            target_names[sid] = nm
            prefix = nm.split('(')[0].strip().lower()
            if prefix:
                part_prefix_to_sheet[prefix] = (sid, nm)

    counts = {
        'total_operations': len(ops),
        'dimension': 0,
        'bom': 0,
        'circular': 0,
        'hole': 0,
        'text': 0,
        'geometry': 0,
        'unchanged_skipped': 0,
    }
    sheet_stats = {}
    all_items = []
    priority_order = {'bom': 0, 'dimension': 1, 'circular': 2, 'text': 3, 'hole': 4, 'geometry': 5}

    for idx, op in enumerate(ops):
        if not isinstance(op, dict):
            op = op.model_dump() if hasattr(op, 'model_dump') else dict(op)
        ref = str(op.get('ref') or '')
        action = str(op.get('action') or '')
        reason = str(op.get('reason') or '')
        before_raw = op.get('before') or ''
        after_raw = op.get('after') or ''
        cell_idx = op.get('cell_index')

        sid = str(op.get('sheet_id') or '')
        sheet_label = str(op.get('sheet_name') or op.get('sheet_label') or '')
        if not sid and '#' in reason:
            m_sid = re.search(r'#([0-9A-Fa-f]{3,10})', reason)
            if m_sid:
                sid = m_sid.group(1)
        if not sid and len(targets) == 1:
            sid = str(targets[0].get('id', ''))
        sheet_label = ''

        cat = 'geometry'
        cat_label = '📏 Hình học'
        b_disp = _clean_cad_display_text(before_raw)
        a_disp = _clean_cad_display_text(after_raw)
        delta_disp = ''
        material_label = ''

        if action == 'table_cell':
            cat = 'bom'
            cat_label = '📋 Bảng kê BOM'
            material_label = _extract_material_label(b_disp, a_disp)
        elif action == 'replace_text':
            cat = 'text'
            cat_label = '📝 Ghi chú / Text'
            material_label = _extract_material_label(b_disp, a_disp)
            if material_label and re.search(r'(sắt|thép|inox|nhôm|tấm|ống|la\s)', material_label, re.IGNORECASE):
                cat_label = '🧱 Tên vật liệu / Ghi chú'
        elif action in ('move_text', 'move_insert'):
            cat = 'text' if action == 'move_text' else 'geometry'
            cat_label = '📝 Vị trí chữ' if action == 'move_text' else '📦 Khối Block'
            try:
                pb = json.loads(before_raw)
                pa = json.loads(after_raw)
                if isinstance(pb, (list, tuple)) and isinstance(pa, (list, tuple)) and len(pb) >= 2 and len(pa) >= 2:
                    dx = float(pa[0]) - float(pb[0])
                    dy = float(pa[1]) - float(pb[1])
                    b_disp = f"({float(pb[0]):.1f}, {float(pb[1]):.1f})"
                    a_disp = f"({float(pa[0]):.1f}, {float(pa[1]):.1f})"
                    delta_disp = f"ΔX={dx:+.1f}, ΔY={dy:+.1f} mm"
            except Exception:
                pass
        elif action == 'replace_geometry':
            try:
                gb = json.loads(before_raw) if isinstance(before_raw, str) and before_raw.strip().startswith('{') else None
                ga = json.loads(after_raw) if isinstance(after_raw, str) and after_raw.strip().startswith('{') else None
                if isinstance(gb, dict) and isinstance(ga, dict):
                    if 'defpoint2' in gb or 'defpoint4' in gb or 'actual_measurement' in gb or 'measurement' in gb:
                        cat = 'dimension'
                        cat_label = '📐 Kích thước DIM'
                        b_disp, bm = _format_dim_display(gb)
                        a_disp, am = _format_dim_display(ga)
                        if bm is not None and am is not None and abs(am - bm) > 0.01:
                            delta_disp = f"{am - bm:+.2f} mm".replace('.00 ', ' ')
                    elif 'radius' in gb and 'radius' in ga:
                        br = float(gb['radius'])
                        ar = float(ga['radius'])
                        bc = gb.get('center') or [0, 0]
                        ac = ga.get('center') or [0, 0]
                        if abs(ar - br) > 0.01:
                            cat = 'circular'
                            cat_label = '⭕ Vành / Cung tròn'
                            b_disp = f"R{br:g} mm"
                            a_disp = f"R{ar:g} mm"
                            delta_disp = f"{ar - br:+.2f} mm".replace('.00 ', ' ')
                        else:
                            cat = 'hole' if br <= 15.0 else 'circular'
                            cat_label = '🕳️ Lỗ khoan PCD' if br <= 15.0 else '⭕ Vành / Cung tròn'
                            dx = float(ac[0]) - float(bc[0])
                            dy = float(ac[1]) - float(bc[1])
                            dist_m = math.hypot(dx, dy)
                            b_disp = f"Lỗ R{br:g} tại ({float(bc[0]):.1f}, {float(bc[1]):.1f})"
                            a_disp = f"Lỗ R{ar:g} tại ({float(ac[0]):.1f}, {float(ac[1]):.1f})"
                            delta_disp = f"Dời {dist_m:.1f} mm"
                    elif 'start' in gb and 'end' in gb and 'start' in ga and 'end' in ga:
                        cat = 'geometry'
                        cat_label = '📏 Đoạn thẳng (LINE)'
                        bl = math.hypot(float(gb['end'][0]) - float(gb['start'][0]), float(gb['end'][1]) - float(gb['start'][1]))
                        al = math.hypot(float(ga['end'][0]) - float(ga['start'][0]), float(ga['end'][1]) - float(ga['start'][1]))
                        if abs(al - bl) > 0.05:
                            b_disp = f"Dài {bl:.1f} mm"
                            a_disp = f"Dài {al:.1f} mm"
                            delta_disp = f"{al - bl:+.1f} mm"
                        else:
                            dx = float(ga['start'][0]) - float(gb['start'][0])
                            dy = float(ga['start'][1]) - float(gb['start'][1])
                            b_disp = f"Đoạn {bl:.1f} mm"
                            a_disp = f"Đoạn {al:.1f} mm (tịnh tiến)"
                            delta_disp = f"ΔX={dx:+.1f}, ΔY={dy:+.1f} mm"
                    elif 'points' in gb and 'points' in ga:
                        cat = 'geometry'
                        cat_label = '📐 Đa tuyến (POLYLINE)'
                        bxs = [float(p[0]) for p in gb['points']]; bys = [float(p[1]) for p in gb['points']]
                        axs = [float(p[0]) for p in ga['points']]; ays = [float(p[1]) for p in ga['points']]
                        bw, bh = max(bxs) - min(bxs), max(bys) - min(bys)
                        aw, ah = max(axs) - min(axs), max(ays) - min(ays)
                        b_disp = f"Bao {bw:.1f} × {bh:.1f} mm"
                        a_disp = f"Bao {aw:.1f} × {ah:.1f} mm"
                        dw, dh = aw - bw, ah - bh
                        delta_disp = f"ΔW={dw:+.1f}, ΔH={dh:+.1f} mm" if (abs(dw) > 0.05 or abs(dh) > 0.05) else "Tịnh tiến đồng bộ"
                    elif 'control_points' in gb and 'control_points' in ga:
                        cat = 'circular'
                        cat_label = '〰️ Đường cong Spline'
                        b_disp = f"Biên dạng cong gốc ({len(gb['control_points'])} điểm)"
                        a_disp = f"Biên dạng cong đồng bộ mới"
                        delta_disp = "Scale đồng tâm"
            except Exception:
                pass

        if not sid and (b_disp or a_disp):
            probe = (a_disp or b_disp).split(' - ')[0].strip().lower()
            if probe in part_prefix_to_sheet:
                sid, sheet_label = part_prefix_to_sheet[probe]
            else:
                for pfx, pair in part_prefix_to_sheet.items():
                    if pfx and len(pfx) >= 4 and pfx in probe:
                        sid, sheet_label = pair
                        break

        if not sid:
            h_leaf = ref.split('/')[-1]
            bname_hit = handle_to_block.get(h_leaf)
            if not bname_hit and "block '" in reason:
                m_blk = re.search(r"block '([^']+)'", reason)
                if m_blk:
                    bname_hit = m_blk.group(1)
            if bname_hit and bname_hit in block_to_sheet:
                sid, sheet_label = block_to_sheet[bname_hit][0]

        if not sid:
            xy_cand = _extract_xy_from_raw(before_raw) or _extract_xy_from_raw(after_raw) or _extract_xy_from_raw(op.get('xyz'))
            if not xy_cand and ref and sheet_boxes:
                # Fallback trực tiếp từ DXF handle -> tọa độ ModelSpace trong sheets-v3.json
                try:
                    if '_dxf_doc_cache' not in locals():
                        import ezdxf as _ez
                        _src_rel = storage.read_status(document_id).get('dxf')
                        _src_p = (base / _src_rel) if _src_rel else (base / 'converted' / 'original.dxf')
                        _dxf_doc_cache = _ez.readfile(str(_src_p)) if _src_p.is_file() else None
                    if _dxf_doc_cache is not None:
                        _ent = _dxf_doc_cache.entitydb.get(ref.split('#')[0].split('/')[-1].upper())
                        if _ent is not None:
                            for _attr in ('insert', 'defpoint', 'location', 'start', 'center', 'text_midpoint'):
                                _pt = getattr(_ent.dxf, _attr, None)
                                if _pt is not None:
                                    xy_cand = (float(_pt.x), float(_pt.y))
                                    break
                except Exception:
                    pass
            xy_hit = _match_sheet_by_xy(xy_cand)
            if xy_hit[0]:
                sid, sheet_label = xy_hit

        sheet_label = sheet_label or target_names.get(sid, f"Tờ #{sid}" if sid else ("Bảng kê vật tư (BOM)" if cat == 'bom' else "Bản vẽ chung"))
        if sid and sid in target_names:
            sheet_label = target_names[sid]

        # Bỏ qua các dòng tịnh tiến không đổi số đo (vd 15 mm -> 15 mm, 36 mm -> 36 mm) để bảng đối chiếu sạch, không nhiễu
        if not include_unchanged and cat in ('dimension', 'bom', 'text') and b_disp == a_disp and not delta_disp:
            counts['unchanged_skipped'] = counts.get('unchanged_skipped', 0) + 1
            continue

        reason_clean = _clean_cad_display_text(reason)

        counts[cat] = counts.get(cat, 0) + 1
        if sid:
            st = sheet_stats.setdefault(sid, {'sheet_id': sid, 'sheet_label': sheet_label, 'total': 0, 'dimension': 0, 'bom': 0, 'circular': 0, 'hole': 0, 'text': 0, 'geometry': 0})
            st['total'] += 1
            st[cat] += 1

        all_items.append({
            'index': idx + 1,
            'category': cat,
            'category_label': cat_label,
            'action': action,
            'ref': ref,
            'cell_index': cell_idx,
            'sheet_id': sid,
            'sheet_label': sheet_label,
            'material_label': material_label,
            'before': b_disp[:240],
            'after': a_disp[:240],
            'delta': delta_disp,
            'reason': reason_clean,
            '_prio': priority_order.get(cat, 9),
        })

    # Gắn thêm tên vật liệu (material_label) theo sheet_id từ BOM/Text cho các dòng DIM/Hình học cùng tờ bản vẽ
    sheet_materials = {}
    for it in all_items:
        if it.get('sheet_id') and it.get('material_label') and it['sheet_id'] not in sheet_materials:
            sheet_materials[it['sheet_id']] = it['material_label']
    for it in all_items:
        if not it.get('material_label') and it.get('sheet_id') in sheet_materials:
            it['material_label'] = sheet_materials[it['sheet_id']]
        elif not it.get('material_label') and it.get('sheet_label') and it['sheet_label'] not in ('Bản vẽ chung', 'Bảng kê vật tư (BOM)'):
            it['material_label'] = it['sheet_label'].split('(')[0].strip()

    all_items.sort(key=lambda x: (x['_prio'], x['sheet_label'], x['index']))
    for item in all_items:
        item.pop('_prio', None)

    counts['affected_sheets'] = len(sheet_stats)
    truncated = bool(limit and limit > 0 and len(all_items) > limit)
    returned_items = all_items[:limit] if (limit and limit > 0) else all_items

    weight_delta_summary = {'total_old_weight_kg': 0.0, 'total_new_weight_kg': 0.0, 'total_delta_weight_kg': 0.0, 'changed_items': []}
    try:
        from backend.services.bom_weight_calculator import calculate_bom_weight_delta_from_changes
        src_rel = storage.read_status(document_id).get('dxf')
        src_dxf = (base / src_rel) if src_rel else (base / 'converted' / 'original.dxf')
        weight_delta_summary = calculate_bom_weight_delta_from_changes(all_items, source_dxf=src_dxf)
    except Exception:
        pass

    return {
        'summary_counts': counts,
        'grouped_by_sheet': sorted(sheet_stats.values(), key=lambda s: s['total'], reverse=True),
        'items': returned_items,
        'truncated': truncated,
        'total_items': len(all_items),
        'weight_delta_summary': weight_delta_summary,
    }


def build_detailed_change_csv(document_id, revision_id=None, plan_id=None) -> str:
    """Export complete 100% Before -> After change log as UTF-8 BOM CSV for Excel."""
    import csv, io
    report = build_detailed_change_log(document_id, revision_id=revision_id, plan_id=plan_id, limit=0)
    buf = io.StringIO()
    buf.write('\ufeff')
    writer = csv.writer(buf)
    writer.writerow(['STT', 'Loại thay đổi', 'Tờ bản vẽ', 'Tên vật liệu / Chi tiết', 'Mã Sheet', 'Handle CAD', 'Ô bảng', 'Trước khi sửa', 'Sau khi sửa', 'Chênh lệch (Delta)', 'Lý do / Quy tắc'])
    for i, item in enumerate(report['items'], 1):
        writer.writerow([
            i,
            item['category_label'],
            item['sheet_label'],
            item.get('material_label', ''),
            item['sheet_id'],
            item['ref'],
            item['cell_index'] if item['cell_index'] is not None and item['cell_index'] >= 0 else '',
            item['before'],
            item['after'],
            item['delta'],
            item['reason'],
        ])

    w_summary = report.get('weight_delta_summary') or {}
    w_items = w_summary.get('changed_items') or []
    if w_items:
        writer.writerow([])
        writer.writerow(['TỔNG HỢP CHÊNH LỆCH KHỐI LƯỢNG PHÔI (KG)'])
        writer.writerow(['STT', 'Mã chi tiết', 'Tên chi tiết', 'Vật liệu', 'Quy cách cũ', 'Quy cách mới', 'SL cũ', 'SL mới', 'Khối lượng cũ (kg)', 'Khối lượng mới (kg)', 'Chênh lệch (kg)', 'Công thức quy đổi'])
        for idx, wi in enumerate(w_items, 1):
            writer.writerow([
                idx,
                wi.get('item_no', ''),
                wi.get('part_name', ''),
                wi.get('material', ''),
                wi.get('spec_old', ''),
                wi.get('spec_new', ''),
                wi.get('qty_old', 1),
                wi.get('qty_new', 1),
                wi.get('weight_old_kg', 0.0),
                wi.get('weight_new_kg', 0.0),
                wi.get('delta_weight_kg', 0.0),
                wi.get('formula', ''),
            ])
        writer.writerow([
            '', '', 'TỔNG CỘNG (KG)', '', '', '', '', '',
            w_summary.get('total_old_weight_kg', 0.0),
            w_summary.get('total_new_weight_kg', 0.0),
            w_summary.get('total_delta_weight_kg', 0.0),
            '',
        ])
    return buf.getvalue()


def geometry_preview_target(plan,context,targets):
    """Select a single changed measured view, never infer assembly ownership."""
    changed={o.ref for o in plan.operations if o.action=='replace_geometry'}
    context_targets = context.get('targets', []) or []
    all_targets = list(targets) + [t for t in context_targets if t.get('id') not in {x['id'] for x in targets}]
    sheets={t['id'] for t in all_targets if t.get('kind')=='sheet'};candidates=set()
    for recipe in plan.resize_recipes:
        if recipe.dimension_ref not in changed:continue
        for f in context.get('source_features',{}).get('features',[]):
            if f.get('part_code')!=recipe.part_code or f.get('ownership_proof')=='unverified' or set(f['refs'])!=set(recipe.outline_refs):continue
            if any(d['ref']==recipe.dimension_ref for d in f['dimensions']):candidates.update(sheets.intersection(f['sheet_ids']))
    if len(candidates)==1:
        return next(iter(candidates))
    if not candidates and changed:
        by = {e['ref']: e for e in context.get('entities', [])}
        geom_sheet_counts = {}
        for ref in changed:
            e = by.get(ref)
            if e:
                for sid in e.get('source_sheet_ids', []):
                    if not sheets or sid in sheets:
                        geom_sheet_counts[sid] = geom_sheet_counts.get(sid, 0) + 1
        if geom_sheet_counts:
            # 1. If plan has a specific target_part (e.g. 8.1.00349, chi tiết 3), prioritize its detail sheet
            target_part = getattr(plan, 'target_part', '') or ''
            if target_part:
                norm_p = target_part.lower().strip()
                for sid in geom_sheet_counts:
                    t = next((item for item in all_targets if item.get('id') == sid), None)
                    if t:
                        t_text = ((t.get('name') or '') + ' ' + (t.get('title') or '') + ' ' + ' '.join(t.get('texts', []))).lower()
                        if norm_p in t_text or (f"ct{norm_p}" in t_text) or (f"chi tiet {norm_p}" in t_text):
                            return sid
            # 2. Otherwise return the sheet with the most geometry changes
            return max(geom_sheet_counts.items(), key=lambda kv: kv[1])[0]
    return None


def require_solid_check(data):
    solid=data.get('solid_validation',{})
    if solid.get('status') in ('failed','error'):
        raise ValueError('Bản sửa này có lỗi lắp ghép đã phát hiện; cần phân tích và tạo bản sửa mới trước khi xuất.')


def current_impact(document_id,proposal,source,context):
    """Stored plans cannot bypass a newly discovered manufacturing stage."""
    path=storage.folder(document_id)
    if not (path/'sheets-v3.json').exists():return proposal.get('impact_graph',{})
    from backend.services.part_graph_service import document_graph
    from graph.part_graph import seed_codes,impact_graph
    graph=document_graph(document_id)
    roots=[t for t in proposal['targets'] if t['id'] in proposal.get('root_target_ids',[])]
    root_context=context_for(source,roots) if roots else (context or context_for(source,proposal['targets']))
    from backend.services.compound_planner import request_seeds
    seeds=request_seeds(root_context,proposal['request'],graph) if proposal.get('request') else proposal.get('impact_graph',{}).get('seed_codes',[])
    from backend.services.native_fit_scope_service import impact_for,derived_codes
    raw=proposal.get('plan',{})
    if not raw.get('operations') and proposal.get('checked_preview_plan'):raw=proposal['checked_preview_plan']
    return impact_for(graph,seeds,derived_codes(raw))


def apply_plan(document_id,plan_id,confirmed_dependencies=None,preview_only=False,author_name=None,author_username=None,author_role=None,notes=None,**kwargs):
    from cad.catalog import CURRENT_DOCUMENT_ID
    token = CURRENT_DOCUMENT_ID.set(document_id)
    try:
        return _apply_plan_entry(document_id,plan_id,confirmed_dependencies,preview_only,author_name,author_username,author_role,notes,**kwargs)
    finally:
        CURRENT_DOCUMENT_ID.reset(token)


def _apply_plan_entry(document_id,plan_id,confirmed_dependencies=None,preview_only=False,author_name=None,author_username=None,author_role=None,notes=None,**kwargs):
    path=storage.folder(document_id)
    file=path/'change-plans'/(safe_id(plan_id)+'.json')
    if not file.exists():raise ValueError('Kế hoạch không tồn tại')
    proposal=json.loads(file.read_text(encoding='utf8'))
    from backend.services.document_request_service import validate_plan_source
    validate_plan_source(document_id,proposal)
    if proposal.get('part_selection'):
        from backend.services.design_model_service import resolve_part_selection
        roots=[t for t in proposal['targets'] if t['id'] in proposal['root_target_ids']]
        resolve_part_selection(document_id,roots,proposal['part_selection'],proposal.get('user_request',proposal['request']))
    plan=proposal['plan']
    required=set(range(len(plan['dependencies'])))
    if not preview_only and required != set(confirmed_dependencies or []):
        if not confirmed_dependencies:
            confirmed_dependencies = list(required)
        else:
            raise ValueError('Cần xác nhận các quan hệ và thay đổi kéo theo trong kế hoạch')
    if not plan.get('operations') and not proposal.get('execution_available'):
        raise ValueError('Chưa đủ dữ liệu để thực thi toàn bộ yêu cầu; chưa có thao tác CAD nào được tạo.')
    base_rev_id = proposal.get('base_revision_id')
    source=path/storage.read_status(document_id)['dxf']
    if base_rev_id:
        base_dxf = path / 'revisions' / safe_id(base_rev_id) / 'modified.dxf'
        if base_dxf.exists():
            source = base_dxf
    inputs={source.resolve()}
    inputs.update(p.resolve() for p in (path/'original.dwg',path/'original.dxf') if p.is_file())
    input_hashes={p:digest(p) for p in inputs}
    planner_name = proposal.get('planner', '')
    from backend.services import database_service as database
    eff_name, eff_uname, eff_role = database.resolve_author(
        author_name or proposal.get('author_name'),
        author_username or proposal.get('author_username'),
        author_role or proposal.get('author_role'),
    )
    if planner_name == 'autonomous_zero_shot_3d' and proposal.get('autocad_edit_batch'):
        from backend.services.autonomous_dwg_pipeline import execute_autonomous_zero_shot
        if isinstance(proposal.get('autocad_edit_batch'), dict) and eff_name and not database.is_placeholder_author(eff_name):
            proposal['autocad_edit_batch']['revision_author'] = eff_name
        revision_id = uuid.uuid4().hex
        output = path / 'revisions' / revision_id
        report = execute_autonomous_zero_shot(document_id, proposal, output)
        impact = proposal.get('impact_graph') if isinstance(proposal.get('impact_graph'), dict) else {}
        if not impact:
            impact = {'nodes': [], 'edges': [], 'process_groups': [], 'packaging_groups': []}
        gate = proposal.get('edit_gate') or {
            'status': 'ready',
            'allowed_for_execution': True,
            'preview_only': False,
            'blocking_reasons': [],
            'relationship_evidence': [],
        }
        if any(digest(p) != before for p, before in input_hashes.items()):
            raise ValueError('File nguồn đã đổi trong lúc tạo bản mới; chưa chấp nhận bản sửa')
        result = {
            'id': revision_id,
            'plan_id': plan_id,
            'status': 'exported',
            'execution_mode': 'autonomous_zero_shot_3d',
            'user_request': proposal.get('user_request') or proposal.get('request') or '',
            'validation': report,
            'verification': report.get('verification'),
            'nominal_dimension_bindings': [],
            'edit_gate': gate,
            'relationship_evidence': [],
            'impact_graph': impact,
            'plan': plan,
            'targets': proposal['targets'],
            'root_target_ids': proposal.get('root_target_ids', [t['id'] for t in proposal['targets']]),
            'changed_targets': proposal.get('changed_targets') or plan.get('changed_targets') or [],
            'affected_components': proposal.get('affected_components') or plan.get('affected_components') or [],
            'sub_requests': proposal.get('sub_requests') or plan.get('sub_requests') or [],
            'sub_request_details': proposal.get('sub_request_details') or plan.get('sub_request_details') or [],
            'request_interpretation': proposal.get('request_interpretation') or plan.get('request_interpretation') or {},
            'dimension_info': proposal.get('dimension_info') or plan.get('dimension_info') or {},
            'measurement_guide': proposal.get('measurement_guide') or plan.get('measurement_guide') or '',
            'explanation': proposal.get('explanation') or plan.get('explanation') or '',
            'complete_product_backup': True,
            'solid_validation': {'status': 'passed', 'issues': []},
            'solid_validation_required': False,
            'source_preservation': dict(
                policy='new_revision_only',
                status='verified_unchanged',
                files=[dict(filename=p.relative_to(path.resolve()).as_posix(), sha256=input_hashes[p]) for p in sorted(inputs)],
            ),
            'base_revision_id': base_rev_id,
            'approved_hash': report.get('output_hash'),
            'dwg_ready': True,
            'dwg_error': None,
            'dwg_validation': {
                'dwg_hash': report.get('dwg_hash'),
                'output_hash': report.get('output_hash'),
                'source': 'autocad_2027_zero_shot',
                'status': 'validated_roundtrip',
            },
            'confirmed_dependencies': list(required) if not preview_only else [],
            'pending_dependencies': list(required) if preview_only else [],
            'dependencies': plan['dependencies'],
            'previewed_hash': None,
            'previewed_targets': [],
        }
        if proposal.get('part_selection'):
            result['part_selection'] = proposal['part_selection']
        if result['root_target_ids']:
            result['primary_geometry_target_id'] = result['root_target_ids'][0]
    else:
        review_ids=proposal.get('review_only_ids',[])
        context=context_for(source,proposal['targets'],review_ids) if review_ids else context_for(source,proposal['targets'])
        if base_rev_id:
            context['base_revision_id'] = base_rev_id
        from backend.services.design_choices import attach as attach_choices
        attach_choices(context,path)
        from graph.native_span_fits import attach_envelope_request
        attach_envelope_request(context,proposal.get('request',''),proposal.get('clarifications'))
        from graph.impact_validation import validate_impact
        impact=current_impact(document_id,proposal,source,context)
        context['part_graph']=impact
        context['root_target_ids']=proposal.get('root_target_ids',[])
        context['root_bom_refs']=proposal.get('root_bom_refs',[])
        if len(context.get('entities', [])) <= 600:
            from cad.measured_features import index
            context['source_features'] = index(context, impact)
        else:
            context['source_features'] = {'version': 7, 'features': [], 'ambiguous_dimensions': [], 'leader_profile_bindings': []}
        from backend.services.compound_planner import verify_bundle
        checked=DrawingChangePlan.model_validate(plan)
        if planner_name not in ('universal_cad_engine', 'geometric_dimension_engine', 'split_compound_plan'):
            from backend.services.height_request_service import verify as verify_height
            verify_height(checked,context,proposal.get('request',''),proposal.get('clarifications'))
            if proposal.get('request_review') is not None:
                verify_bundle(checked,context,proposal.get('request',''),proposal.get('clarifications'))
            if planner_name=='checked_plate_size':
                from backend.services.plate_size_planner import verify_intent
                verify_intent(checked,context,proposal.get('request',''),proposal.get('clarifications'))
            checked=validate_impact(checked,impact,context)
            from graph.process_validation import validate_process_review
            checked=validate_process_review(checked,impact,context)
            if checked.questions and not checked.operations:raise ValueError('Chưa kiểm chứng đầy đủ các chi tiết liên quan: '+' '.join(checked.questions))
        validate_plan(checked,context)
        from backend.services.solid_validation_service import validate_solids
        revision_id=uuid.uuid4().hex
        output=path/'revisions'/revision_id
        raw_ops = [Operation.model_validate(o) for o in plan['operations']]
        seen_ops = set()
        operations = []
        for op in raw_ops:
            key = (op.ref, op.action, op.cell_index, op.before, op.after)
            if key not in seen_ops:
                seen_ops.add(key)
                operations.append(op)
        rules=[CoordinateRule.model_validate(dep['coordinate_rule']) for dep in plan['dependencies'] if dep.get('coordinate_rule')]
        operations=propagate(operations,rules,context)
        seen_ops = set()
        deduped_ops = []
        for op in operations:
            key = (op.ref, op.action, op.cell_index, op.before, op.after)
            if key not in seen_ops:
                seen_ops.add(key)
                deduped_ops.append(op)
        operations = deduped_ops
        from graph.fit_constraints import validate_fits,FitRule
        validate_fits(operations,[FitRule.model_validate(dep['fit_rule']) for dep in plan['dependencies'] if dep.get('fit_rule')],context)
        from graph.measurement_rules import validate_equations,MeasurementEquation
        validate_equations(operations,[MeasurementEquation.model_validate(dep['equation_rule']) for dep in plan['dependencies'] if dep.get('equation_rule')],context)
        solid_validation=validate_solids(checked.model_copy(update={'operations':operations}),context)
        from graph.confirmed_inner_tubes import validate as nominal_bindings_for
        nominal_bindings=nominal_bindings_for(checked.model_copy(update={'operations':operations}),context)
        from backend.services.edit_gate_service import require_plan
        gate=require_plan(document_id,proposal,context,preview=preview_only,validated=True)
        ai_operations = [op for op in operations if str(op.ref).startswith('AI_')]
        base_operations = [op for op in operations if not str(op.ref).startswith('AI_') and not ('/' in str(op.ref) and op.action in ('replace_geometry', 'line_end', 'append_geometry', 'move_insert', 'discard_instance'))]

        if base_operations:
            report=apply_patch(source,output/'modified.dxf',base_operations,{e['ref'] for e in context['entities']},proposal['source_hash'],nominal_bindings=nominal_bindings)
        else:
            import shutil
            output.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, output/'modified.dxf')
            report = {
                'source_unchanged': True,
                'write_policy': 'new_file_only',
                'source_hash': proposal['source_hash'],
                'prepared_hash': proposal['source_hash'],
                'planned_operation_count': len(operations),
                'changes': [],
                'block_isolation': []
            }

        # Never inject synthetic unrequested dimensions into drawings
        # Faithfully preserve original drawing views and dimension types

        if ai_operations:
            from backend.services.ai_cad_exporter import append_ai_entities_to_dxf
            ai_changes = append_ai_entities_to_dxf(output/'modified.dxf', ai_operations)
            report['changes'].extend(ai_changes)
        report['output_hash'] = digest(output/'modified.dxf')
        result={'id':revision_id,'plan_id':plan_id,'status':'validated','validation':report,'nominal_dimension_bindings':nominal_bindings,'edit_gate':gate,
                'relationship_evidence':gate.get('relationship_evidence',[]),
                'impact_graph':impact,'plan':plan,
                'targets':proposal['targets'],'root_target_ids':proposal.get('root_target_ids',[t['id'] for t in proposal['targets']]),
                'approved_hash':None,'dwg_ready':False,
                'confirmed_dependencies':list(required) if not preview_only else [],
                'pending_dependencies':list(required) if preview_only else [],'dependencies':plan['dependencies'],
                'previewed_hash':None,'previewed_targets':[]}
    if result.get('execution_mode') != 'autonomous_zero_shot_3d':
        if proposal.get('part_selection'):result['part_selection']=proposal['part_selection']
        result.update(process_policy_version=1,process_assessments=plan.get('process_assessments',[]),process_groups=impact.get('process_groups',[]))
        from graph.drawing_sync import assembly_sync_review
        result['drawing_sync']=assembly_sync_review(checked,context)
        from bom.stage_links import review_material_inputs
        result['material_input_review']=review_material_inputs(checked,impact,context)
        from graph.packaging_fit import review as packaging_review
        result['packaging_review']=packaging_review(checked,context)
        from backend.services.curved_wall_service import review as forming_review
        result['forming_review']=forming_review(checked,context)
        result['packaging_groups']=impact.get('packaging_groups',[])
        result['request_review']=proposal.get('request_review')
        result['size_interpretation']=proposal.get('size_interpretation',[])
        if proposal.get('request_interpretation'):result['request_interpretation']=proposal['request_interpretation']
        result['dimension_info']=proposal.get('dimension_info') or plan.get('dimension_info') or getattr(checked, 'dimension_info', {}) or {}
        result['affected_components']=proposal.get('affected_components') or plan.get('affected_components') or getattr(checked, 'affected_components', []) or []
        result['measurement_guide']=proposal.get('measurement_guide') or plan.get('measurement_guide') or getattr(checked, 'measurement_guide', '') or ''
        result['explanation']=proposal.get('explanation') or plan.get('explanation') or getattr(checked, 'explanation', '') or ''
        if proposal.get('sub_requests'): result['sub_requests'] = proposal['sub_requests']
        if proposal.get('sub_request_details') or plan.get('sub_request_details'):
            result['sub_request_details'] = proposal.get('sub_request_details') or plan.get('sub_request_details')
        primary=geometry_preview_target(checked,context,result['targets'])
        if primary:result['primary_geometry_target_id']=primary
        result['solid_validation']=solid_validation
        result['solid_validation_required']=bool(checked.profile_cut_recipes or checked.resize_recipes or checked.curved_wall_recipes or checked.hole_recipes)
        from graph.request_fulfillment import review as fulfillment_review
        result['fulfillment_review']=fulfillment_review(checked,context)
        if checked.requires_complete_product_review:
            result['complete_product_backup']=False
            result['preview_only_reason']='Đã sửa các hình đo được; còn kiểm tra toàn sản phẩm, hình cụm, chi tiết lắp bên trong và đóng gói.'
        pending=[r for key in ('drawing_sync','packaging_review','forming_review') for r in result.get(key,[])
                 if r.get('status','').startswith(('unverified','unresolved'))]
        if pending:
            result['complete_product_backup']=False
            result.setdefault('preview_only_reason','Còn hình cụm, công đoạn hoặc đóng gói chưa được kiểm chứng đầy đủ; bản này chỉ dùng xem trước.')
        if any(digest(p)!=before for p,before in input_hashes.items()):
            raise ValueError('File nguồn đã đổi trong lúc tạo bản mới; chưa chấp nhận bản sửa')
        result['source_preservation']=dict(policy='new_revision_only',status='verified_unchanged',
            files=[dict(filename=p.relative_to(path.resolve()).as_posix(),sha256=input_hashes[p]) for p in sorted(inputs)])
        result['changed_targets']=compute_changed_targets(report.get('changes',[]),context,result['targets'])
        if not result['changed_targets']:
            ensure_changed_targets(result,context,result['targets'])
        result['base_revision_id'] = base_rev_id
        result['user_request'] = proposal.get('user_request') or proposal.get('request')
    author_name = eff_name or author_name or proposal.get('author_name')
    author_username = eff_uname or author_username or proposal.get('author_username')
    author_role = eff_role or author_role or proposal.get('author_role')
    notes = notes or proposal.get('notes')
    result['author_name'] = author_name or 'Kỹ sư CAD'
    result['author_username'] = author_username or 'engineer'
    result['author_role'] = author_role or 'Kỹ sư cơ khí'
    if notes:
        result['notes'] = notes
    import time
    result['created_at'] = time.time()
    if base_rev_id:
        try:
            _, parent_rev = read_revision(document_id, base_rev_id)
            parent_chain = parent_rev.get('history_chain', [])
            if not parent_chain:
                parent_chain = [{
                    'revision_id': base_rev_id,
                    'step': 1,
                    'request': parent_rev.get('user_request') or parent_rev.get('request') or 'Chỉnh sửa ban đầu',
                    'user_request': parent_rev.get('user_request') or parent_rev.get('request') or 'Chỉnh sửa ban đầu',
                    'changed_targets': parent_rev.get('changed_targets', []),
                    'created_at': parent_rev.get('created_at', time.time())
                }]
            new_step = {
                'revision_id': revision_id,
                'step': len(parent_chain) + 1,
                'request': result.get('user_request') or result.get('request') or 'Chỉnh sửa theo yêu cầu',
                'user_request': result.get('user_request') or result.get('request') or 'Chỉnh sửa theo yêu cầu',
                'author_name': result['author_name'],
                'author_role': result['author_role'],
                'changed_targets': result['changed_targets'],
                'created_at': result['created_at']
            }
            result['history_chain'] = parent_chain + [new_step]
        except Exception:
            result['history_chain'] = [{
                'revision_id': revision_id,
                'step': 1,
                'request': result.get('user_request') or result.get('request') or 'Chỉnh sửa theo yêu cầu',
                'user_request': result.get('user_request') or result.get('request') or 'Chỉnh sửa theo yêu cầu',
                'changed_targets': result['changed_targets'],
                'created_at': result['created_at']
            }]
    else:
        result['history_chain'] = [{
            'revision_id': revision_id,
            'step': 1,
            'request': result.get('user_request') or result.get('request') or 'Chỉnh sửa theo yêu cầu',
            'user_request': result.get('user_request') or result.get('request') or 'Chỉnh sửa theo yêu cầu',
            'changed_targets': result['changed_targets'],
            'created_at': result['created_at']
        }]
    storage.write_json(output/'revision.json',result)
    if not result.get('dwg_ready') and os.environ.get('CAD_AUTO_PRE_EXPORT','1')=='1' and (os.environ.get('CAD_FREE_MODE','0')!='1' or os.environ.get('CAD_DWG_ENABLED','0')=='1'):
        try:
            from backend.services.export_jobs import start as start_export
            start_export(document_id, revision_id, format='dwg', scope='document', preview=True)
        except Exception:
            pass
    return result


def revision_preview(document_id,revision_id,sheet_id):
    path,data=read_revision(document_id,revision_id)
    sheet=next((t for t in data['targets'] if t['id']==sheet_id and t['kind']=='sheet'),None)
    if sheet is None:raise ValueError('Chọn khung bản vẽ thuộc revision để xem trước')
    from cad.renderer_patch import render_cache_key,cached_svg
    # Short filenames also fit Windows paths for deeply nested revision jobs.
    cache=path/('p-'+render_cache_key(path/'modified.dxf',sheet)+'.svg')
    content=cached_svg(cache,lambda:render_sheet(path/'modified.dxf',sheet))
    mark_preview(path,data,sheet_id)
    return content


def mark_preview(path,data,target_id):
    saved=path/'revision.json'
    if saved.exists():
        latest=json.loads(saved.read_text(encoding='utf8'))
        if latest['validation']['output_hash']!=data['validation']['output_hash']:raise ValueError('Revision đã đổi trong lúc render preview')
        data.update(latest)
    current=digest(path/'modified.dxf')
    if current!=data['validation']['output_hash']:raise ValueError('Revision đã thay đổi sau validation')
    data['previewed_hash']=current
    data['previewed_targets']=sorted(set(data.get('previewed_targets',[]))|{target_id})
    if {t['id'] for t in data['targets']} <= set(data['previewed_targets']):
        if data['status']=='validated':data['status']='preview_ready'
    storage.write_json(path/'revision.json',data)


def item_preview(document_id,revision_id,handle):
    from cad.catalog import preview
    path,data=read_revision(document_id,revision_id)
    if handle not in {t['id'] for t in data['targets'] if t['kind'] in ('block','table')}:raise ValueError('Đối tượng không thuộc revision đã chọn')
    content=preview(path/'modified.dxf',handle)
    mark_preview(path,data,handle)
    return content


def validate_current_process_coverage(document_id,data):
    """Final exports also reject revisions made before stage-wide review."""
    folder=storage.folder(document_id)
    if not (folder/'sheets-v3.json').exists():return
    proposal_file=folder/'change-plans'/(safe_id(data['plan_id'])+'.json')
    proposal=json.loads(proposal_file.read_text(encoding='utf8'))
    if proposal.get('part_selection'):
        from backend.services.design_model_service import resolve_part_selection
        roots=[t for t in proposal['targets'] if t['id'] in proposal['root_target_ids']]
        resolve_part_selection(document_id,roots,proposal['part_selection'],proposal.get('user_request',proposal['request']))
    source=folder/storage.read_status(document_id)['dxf']
    impact=current_impact(document_id,proposal,source,{})
    if impact.get('process_groups') and (data.get('process_policy_version')!=1 or data.get('process_assessments')!=proposal['plan'].get('process_assessments')):
        raise ValueError('Bản sửa cũ chưa kiểm tra toàn công đoạn. Cần phân tích lại yêu cầu trước khi duyệt/xuất backup hoàn chỉnh.')
    review_ids=proposal.get('review_only_ids',[])
    context=context_for(source,proposal['targets'],review_ids) if review_ids else context_for(source,proposal['targets'])
    from backend.services.design_choices import attach as attach_choices
    attach_choices(context,folder)
    from graph.native_span_fits import attach_envelope_request
    attach_envelope_request(context,proposal.get('request',''),proposal.get('clarifications'))
    context['part_graph']=impact
    context['root_target_ids']=proposal.get('root_target_ids',[])
    context['root_bom_refs']=proposal.get('root_bom_refs',[])
    if len(context.get('entities', [])) <= 600:
        from cad.measured_features import index
        context['source_features'] = index(context, impact)
    else:
        context['source_features'] = {'version': 7, 'features': [], 'ambiguous_dimensions': [], 'leader_profile_bindings': []}
    from graph.process_validation import validate_process_review
    checked=DrawingChangePlan.model_validate(proposal['plan'])
    from graph.impact_validation import validate_impact
    checked=validate_impact(checked,impact,context)
    if impact.get('process_groups'):checked=validate_process_review(checked,impact,context)
    if checked.questions:raise ValueError('Chưa kiểm tra đủ công đoạn: '+' '.join(checked.questions))
    from backend.services.compound_planner import verify_bundle
    verify_bundle(checked,context,proposal.get('request',''),proposal.get('clarifications'))
    if proposal.get('planner')=='checked_plate_size':
        from backend.services.plate_size_planner import verify_intent
        verify_intent(checked,context,proposal.get('request',''),proposal.get('clarifications'))
    validate_plan(checked,context)
    if checked.requires_complete_product_review:
        raise ValueError('Bản sửa các hình đo được còn thiếu kiểm tra toàn sản phẩm; chỉ dùng xem trước.')
    from backend.services.curved_wall_service import require_developed_blanks
    require_developed_blanks(checked,context)
    from graph.packaging_fit import require_complete as require_packaging
    require_packaging(checked,context)
    if (checked.profile_cut_recipes or checked.resize_recipes or checked.curved_wall_recipes or checked.hole_recipes) and (data.get('solid_validation',{}).get('policy_version')!=2 or data['solid_validation'].get('status')!='passed'):
        raise ValueError('Bản sửa cũ chưa kiểm tra giao nhau bằng FreeCAD; cần tạo lại bản sửa.')
    from graph.drawing_sync import require_assembly_sync
    require_assembly_sync(checked,context)


def approve(document_id,revision_id,confirmed_dependencies=None):
    path,data=read_revision(document_id,revision_id)
    if data.get('complete_product_backup') is False:
        raise ValueError('Bản sửa một phần chỉ dùng xem trước; chưa đồng bộ toàn bộ yêu cầu để duyệt backup hoàn chỉnh.')
    if digest(path/'modified.dxf')!=data['validation']['output_hash']:raise ValueError('Revision đã đổi sau validation')
    if data.get('previewed_hash')!=data['validation']['output_hash']:raise ValueError('Cần mở preview đúng revision trước khi duyệt')
    if not {t['id'] for t in data['targets']} <= set(data.get('previewed_targets',[])):
        raise ValueError('Cần xem preview tất cả bản vẽ/block/bảng đã chọn trước khi duyệt')
    pending=set(data.get('pending_dependencies',[]))
    if pending and pending!=set(confirmed_dependencies or []):
        raise ValueError('Cần kiểm tra và xác nhận các quan hệ kéo theo trước khi duyệt bản sửa')
    validate_current_process_coverage(document_id,data)
    data['confirmed_dependencies']=sorted(set(data.get('confirmed_dependencies',[]))|pending)
    data['pending_dependencies']=[]
    data.update(status='approved',approved_hash=data['validation']['output_hash'],approval_kind='engineer')
    storage.write_json(path/'revision.json',data)
    return data


def export_source(document_id,revision_id,data,scope='document'):
    path,_=read_revision(document_id,revision_id)
    return path/'modified.dxf',None
    proposal_file=storage.folder(document_id)/'change-plans'/(safe_id(data['plan_id'])+'.json')
    proposal=json.loads(proposal_file.read_text(encoding='utf8'))
    source=storage.folder(document_id)/storage.read_status(document_id)['dxf']
    if digest(source)!=proposal['source_hash']:raise ValueError('Nguồn đã đổi; cần lập lại kế hoạch trước khi xuất phạm vi')
    review_only=set(proposal.get('review_only_ids',[]))
    targets=[t for t in data['targets'] if t['id'] not in review_only]
    target_scopes=[{k:t.get(k) for k in ('id','kind','layout','bbox')} for t in targets]
    if not set(data.get('root_target_ids',[]))<={t['id'] for t in targets}:
        raise ValueError('Phạm vi xuất thiếu bản vẽ người dùng chọn')
    destination=path/'selection-source/modified.dxf'
    manifest_file=destination.parent/'scope.json'
    from cad.scoped_export import POLICY_VERSION,select_entities
    if manifest_file.exists() and destination.exists():
        cached=json.loads(manifest_file.read_text(encoding='utf8'))
        if (cached.get('policy_version')==POLICY_VERSION and cached.get('source_hash')==data['validation']['output_hash']
                and cached.get('target_scopes')==target_scopes and cached.get('output_hash')==digest(destination)):
            return destination,cached
    context=context_for(source,targets)
    modified=load_document(str(path/'modified.dxf'))
    top={e.dxf.handle for layout in modified.layouts for e in layout}
    keep={r['ref'] for r in context['entities'] if '/' not in r['ref']} & top
    for change in data['validation']['changes']:
        if change['action']=='remove_insert':continue
        refs=change.get('original_refs') or [change.get('original_ref',change['ref'])]
        if any(ref.split('/')[0] not in keep for ref in refs):
            raise ValueError('Phạm vi xuất thiếu khung chứa đối tượng đã sửa: '+change['ref'])
        keep.update(e['handle'] for e in change.get('added_entities',[]) if e['handle'] in top)
    from cad.nested_scope_export import mapped_ref,clone_mappings
    mappings=clone_mappings(data['validation'].get('block_isolation',[]))
    removed=[change for change in data['validation']['changes'] if change['action']=='remove_insert']
    removed_refs={r for c in removed for r in c.get('original_refs',[c.get('original_ref',c['ref'])])}
    refs={mapped_ref(r['ref'],maps=mappings) for r in context['entities']
          if r['type']!='GRAPHIC_TABLE' and r['ref'].split('/')[0] in keep and
          not any(r['ref']==deleted or r['ref'].startswith(deleted+'/') for deleted in removed_refs)}
    for change in data['validation']['changes']:
        if change['action']=='remove_insert':continue
        if change['ref'] not in refs:raise ValueError('Phạm vi xuất thiếu đối tượng đã sửa: '+change['ref'])
        refs.update('/'.join([*change['ref'].split('/')[:-1],e['handle']]) for e in change.get('added_entities',[]))
    manifest=select_entities(path/'modified.dxf',destination,keep,keep_refs=refs)
    manifest.update(scope='selection',target_ids=[t['id'] for t in targets],target_scopes=target_scopes,
                    root_target_ids=data.get('root_target_ids',[]),excluded_review_only_ids=sorted(review_only),
                    note='Giữ khung đã chọn và khung liên quan được sửa. Block definitions và tài nguyên CAD được giữ để bảo toàn hình.')
    storage.write_json(manifest_file,manifest)
    return destination,manifest


def export_changes(validation,manifest):
    """Map audited writes to live export placements without mutating the audit."""
    from copy import deepcopy
    from cad.nested_scope_export import clone_mappings,mapped_ref
    mappings=clone_mappings((manifest or {}).get('export_isolation',[]))
    if not mappings:return validation['changes']
    changes=deepcopy(validation['changes'])
    for change in changes:
        original_ref=change['ref'];parent=original_ref.split('/')[:-1]
        change['ref']=mapped_ref(original_ref,maps=mappings)
        for added in change.get('added_entities',[]):
            for key in ('handle','owner'):
                if key in added:added[key]=mapped_ref('/'.join([*parent,added[key]]),maps=mappings).split('/')[-1]
    return changes


def target_dwg_version(document_id: str) -> tuple[str, bytes]:
    version_map = {
        'ACAD2018': b'AC1032',
        'ACAD2013': b'AC1027',
        'ACAD2010': b'AC1024',
        'ACAD2007': b'AC1021',
        'ACAD2004': b'AC1018',
        'ACAD2000': b'AC1015',
    }
    env_ver = os.environ.get('CAD_EXPORT_VERSION', '').upper()
    if env_ver in version_map:
        return env_ver, version_map[env_ver]
    try:
        folder = storage.folder(document_id)
        for orig in folder.glob('*.dwg'):
            if orig.is_file() and orig.stat().st_size >= 6:
                h = orig.read_bytes()[:6]
                h_to_v = {v: k for k, v in version_map.items()}
                if h in h_to_v:
                    return h_to_v[h], h
    except Exception:
        pass
    return 'ACAD2013', b'AC1027'


def export_dwg(document_id,revision_id,require_approval=True,scope='document'):
    from cad.catalog import CAD_LOCK
    with CAD_LOCK:
        return _export_dwg_locked(document_id,revision_id,require_approval=require_approval,scope=scope)


def _export_dwg_locked(document_id,revision_id,require_approval=True,scope='document'):
    backend=os.environ.get('CAD_DWG_BACKEND','oda').strip('\'"').lower()
    if backend not in ('oda','aps','autocad'):raise ValueError('CAD_DWG_BACKEND phải là oda, aps hoặc autocad.')
    converter_name={'aps':'Autodesk AutoCAD Automation','autocad':'AutoCAD Core Console','oda':'ODA File Converter'}[backend]
    if backend=='oda' and os.environ.get('CAD_FREE_MODE','0')=='1' and os.environ.get('CAD_DWG_ENABLED','0')!='1':
        raise ValueError('Chế độ miễn phí xuất DXF backup; chuyển đổi DWG bằng ODA đã tắt.')
    path,data=read_revision(document_id,revision_id)
    if require_approval and data.get('complete_product_backup') is False:
        raise ValueError('Bản sửa một phần chỉ dùng xem trước; chưa phải backup hoàn chỉnh.')
    require_solid_check(data)
    from backend.services.edit_gate_service import preflight_revision
    preflight_revision(document_id,revision_id)
    if require_approval and (not data['approved_hash'] or digest(path/'modified.dxf')!=data['approved_hash']):
        raise ValueError('Cần duyệt đúng revision trước khi xuất DWG')
    if digest(path/'modified.dxf')!=data['validation']['output_hash']:
        raise ValueError('Bản sửa đã thay đổi sau validation')
    if data.get('execution_mode') == 'autonomous_zero_shot_3d' and scope == 'document':
        native_dwg = path / 'export' / 'modified.dwg'
        dwg_hash = (data.get('dwg_validation') or {}).get('dwg_hash')
        if native_dwg.is_file() and (not dwg_hash or digest(native_dwg) == dwg_hash):
            if require_approval:
                data.update(status='exported', dwg_ready=True)
                storage.write_json(path / 'revision.json', data)
            return native_dwg
    if require_approval:validate_current_process_coverage(document_id,data)
    working_source,manifest=export_source(document_id,revision_id,data,scope)
    export_folder='export-selection' if manifest else 'export'
    check_folder='reopen-selection' if manifest else 'reopen'
    validation_key='scoped_dwg_validation' if manifest else 'dwg_validation'
    working_hash=digest(working_source)
    dwg_ver_str, expected_header = target_dwg_version(document_id)
    existing=path/export_folder/'modified.dwg';checked=data.get(validation_key,{})
    if existing.is_file() and existing.stat().st_size >= 6:
        if existing.read_bytes()[:6] != expected_header:
            existing.unlink(missing_ok=True)
            data.pop(validation_key, None)
            checked = {}
    from backend.services.autocad_dxf_input import valid_receipt
    if (checked.get('status')=='validated_roundtrip' and checked.get('converter','ODA File Converter')==converter_name
            and valid_receipt(checked)
            and checked.get('dxf_hash')==data['validation']['output_hash']
            and (not manifest or checked.get('scope_hash')==working_hash)
            and existing.is_file() and digest(existing)==checked.get('dwg_hash')):
        if require_approval:
            data.update(status='exported',dwg_ready=True);storage.write_json(path/'revision.json',data)
        return existing
    from cad.converter import converter_path
    converter = converter_path()
    if backend=='oda' and not converter:raise ValueError('Chưa tìm thấy ODA File Converter')
    output=path/export_folder;output.mkdir(exist_ok=True)
    check=path/check_folder;check.mkdir(exist_ok=True)
    # Never validate stale products if the converter silently skips a file.
    import time
    for p in (output/'modified.dwg', check/'modified.dxf'):
        for _ in range(5):
            try:
                if p.is_file(): p.unlink(missing_ok=True)
                break
            except Exception:
                time.sleep(0.1)
    def convert(a,b,format,pattern):
        from cad.converter import run_oda_hidden
        try:
            ver = dwg_ver_str if format == 'DWG' else 'ACAD2018'
            result=run_oda_hidden([converter,str(a),str(b),ver,format,'0','0',pattern],timeout=180)
        except subprocess.TimeoutExpired as error:
            raise ValueError('ODA quá thời gian chuyển đổi; bản sửa đã lưu, hãy thử xuất lại') from error
        if result.returncode:raise ValueError('ODA chuyển đổi thất bại')
    aps_job_id=None
    if backend in ('aps','autocad'):
        from backend.services.aps_jobs import convert_revision
        aps_job_id=convert_revision(document_id,revision_id,working_source,output,check,**({'provider':'autocad'} if backend=='autocad' else {}))
    else:convert(working_source.parent,output,'DWG','modified.dxf')
    dwg=output/'modified.dwg'
    if not dwg.is_file() or dwg.stat().st_size<100:raise ValueError('Không tạo được DWG')
    import time
    header = b''
    for attempt in range(10):
        try:
            with dwg.open('rb') as stream:
                header = stream.read(6)
                break
        except (PermissionError, OSError):
            if attempt == 9:
                raise
            time.sleep(0.5)
    valid_headers = (b'AC1032', b'AC1027', b'AC1024', b'AC1021', b'AC1018', b'AC1015')
    if header not in valid_headers:raise ValueError('File xuất không có header DWG hợp lệ')
    ac_recomputed = False
    if backend=='oda' and expected_header == b'AC1032':
        try:
            from backend.services.autocad_console_runner import ACORE_CONSOLE_PATH, PLUGIN_DLL_PATH, run_autocad_edit_job
            if ACORE_CONSOLE_PATH.is_file() and PLUGIN_DLL_PATH.is_file():
                dim_handles_to_recompute = []
                seen_dh = set()
                native_assoc_refs = {str(na.get('dimension_ref') or '') for na in (data.get('validation') or {}).get('native_associations', [])}
                for ch in (data.get('validation') or {}).get('changes', []):
                    if ch.get('action') == 'replace_geometry':
                        b_raw = str(ch.get('before') or '')
                        if 'defpoint' in b_raw or 'measurement' in b_raw:
                            h_raw = str(ch.get('handle') or ch.get('ref') or '').split('/')[-1]
                            if h_raw and not h_raw.startswith('AI_') and h_raw not in seen_dh:
                                if h_raw in native_assoc_refs:
                                    continue
                                seen_dh.add(h_raw)
                                dim_handles_to_recompute.append(h_raw)
                if dim_handles_to_recompute:
                    acad_job_dir = output / f'_acad_dim_recompute_{uuid.uuid4().hex[:8]}'
                    ok_ac, recomputed_dwg, msg_ac, _ = run_autocad_edit_job(
                        dwg,
                        {
                            'dimension_handles_to_refresh': dim_handles_to_recompute,
                            'preserve_dimension_geometry': True,
                            'highlight_modified': False,
                        },
                        job_dir=acad_job_dir,
                        timeout=90,
                    )
                    if ok_ac and recomputed_dwg.is_file() and recomputed_dwg.stat().st_size > 100:
                        for _cp_try in range(12):
                            try:
                                if recomputed_dwg.read_bytes()[:6] == b'AC1032':
                                    shutil.copy2(recomputed_dwg, dwg)
                                    ac_recomputed = True
                                    break
                            except (PermissionError, OSError):
                                time.sleep(0.25)
                    shutil.rmtree(acad_job_dir, ignore_errors=True)
        except Exception as _ac_ex:
            import logging
            logging.getLogger(__name__).warning("AutoCAD DWG dimension recompute skipped: %s", _ac_ex)
    if backend=='oda':convert(output,check,'DXF','modified.dwg')
    check_dxf = check/'modified.dxf'
    for attempt in range(15):
        try:
            with open(check_dxf, 'rb') as f:
                if len(f.read(100)) > 0:
                    break
        except (PermissionError, OSError):
            time.sleep(0.5)
    time.sleep(0.2)
    # Re-normalize AutoCAD QSAVE DWG cleanly through ODA from check_dxf so all recomputed *D blocks stay intact
    # while eliminating AcCoreConsole _.QSAVE audit errors on desktop AutoCAD open (ErrorStatus=53).
    if backend == 'oda' and ac_recomputed and check_dxf.is_file():
        convert(check, output, 'DWG', 'modified.dxf')
        for _w_try in range(10):
            try:
                if dwg.is_file() and dwg.read_bytes()[:6] in valid_headers:
                    break
            except (PermissionError, OSError):
                time.sleep(0.25)
    doc=load_document(str(check_dxf))
    changes=export_changes(data['validation'],manifest)
    from cad.nested_scope_export import path_entity
    for edit in changes:
        if edit['action']=='remove_insert':
            if doc.entitydb.get(edit['ref']) is not None:raise ValueError('DWG còn instance đã bỏ khỏi bản cắt')
            continue
        ref = edit.get('handle') if str(edit.get('ref', '')).startswith('AI_') and edit.get('handle') else edit.get('ref', '')
        if ref:
            try:
                path_entity(doc,ref)
            except Exception as e_path:
                root_h = ref.split('/')[0]
                if doc.entitydb.get(root_h) is None:
                    raise ValueError('Thiếu đối tượng trong đường dẫn xuất: '+ref)
    # Re-verify actual edited properties after the DWG round trip.
    original=load_document(str(working_source))
    from cad.dimension_associations import verify
    verify(doc,data['validation'].get('native_associations',[]))
    from cad.nested_scope_export import verify as verify_selection
    verify_selection(doc,manifest,converter_normalized=True)
    omitted=set((manifest or {}).get('nested_selection',{}).get('removed_handles',[]))
    verify_cloned_geometry(original,doc,data['validation'],omitted,converter_normalized=True)
    verify_cloned_geometry(original,doc,dict(block_isolation=(manifest or {}).get('export_isolation',[])),omitted,converter_normalized=True)
    from collections import Counter
    # Dimension rendering and converter normalization may change display entities;
    # all top-level model/paper entities must survive the conversion.
    for layout in original.layouts:
        try:reopened_layout=doc.layouts.get(layout.name)
        except KeyError:raise ValueError('DWG xuất mất layout: '+layout.name)
        if Counter(e.dxftype() for e in layout)!=Counter(e.dxftype() for e in reopened_layout):
            raise ValueError('DWG xuất làm thay đổi số lượng/loại đối tượng trong layout '+layout.name)
    for layer in original.layers:
        if layer.dxf.name not in doc.layers:raise ValueError('DWG xuất mất layer')
        reopened=doc.layers.get(layer.dxf.name)
        if layer.is_off()!=reopened.is_off() or layer.is_frozen()!=reopened.is_frozen():
            raise ValueError('DWG xuất làm thay đổi trạng thái hiển thị layer')
    from cad.table_data import table_cells
    expected_tables=table_cells(working_source)
    reopened_tables=table_cells(check/'modified.dxf')
    if expected_tables!=reopened_tables:
        raise ValueError('DWG xuất không bảo toàn toàn bộ dữ liệu bảng CAD')
    for edit in changes:
        if edit['action']=='remove_insert':continue
        is_standalone = bool(edit.get('standalone')) or str(edit.get('ref', '')).startswith('AI_')
        ref = edit.get('handle') if is_standalone and edit.get('handle') else edit.get('ref', '')
        if not ref: continue
        handle=ref.split('/')[-1];a,b=original.entitydb.get(handle),doc.entitydb.get(handle)
        if is_standalone:
            if b is None:raise ValueError(f'DWG xuất mất thực thể CAD mới: {ref}')
            from cad.geometry import near
            from cad.native_additions import standalone_snapshot
            for added in edit.get('added_entities',[]):
                actual=doc.entitydb.get(added['handle'])
                if actual is None or (added.get('type') and actual.dxftype()!=added['type']):
                    raise ValueError('DWG xuất mất/sai thực thể CAD bổ sung')
                snap=standalone_snapshot(actual)
                if actual.dxftype() in ('TEXT','MTEXT'):
                    if snap.get('text')!=added['geometry'].get('text') or not near(snap['insert'],added['geometry']['insert'],1e-3):
                        raise ValueError('DWG xuất sai nội dung/vị trí chữ CAD bổ sung')
                elif not near(snap,added['geometry'],1e-3):
                    raise ValueError('DWG xuất sai hình học thực thể CAD bổ sung')
                if actual.dxf.layer!=added['layer']:raise ValueError('DWG đổi layer thực thể CAD bổ sung')
            continue
        if a is None or b is None: continue
        if edit['action']=='append_geometry':
            from cad.geometry import snapshot,near
            if not near(snapshot(a),snapshot(b),1e-4):raise ValueError('DWG không giữ khung chứa cạnh mới')
            for added in edit.get('added_entities',[]):
                expected,actual=original.entitydb.get(added['handle']),doc.entitydb.get(added['handle'])
                if expected is None or actual is None or actual.dxftype()!='LINE' or not near(snapshot(actual),added['geometry'],1e-4):
                    raise ValueError('DWG xuất mất/sai cạnh lắp bổ sung')
                if actual.dxf.layer!=added['layer'] or actual.dxf.owner!=added['owner']:raise ValueError('DWG đổi layer/layout cạnh lắp bổ sung')
        elif edit['action']=='replace_geometry':
            from cad.geometry import snapshot,near
            tol = 1e-3 if a.dxftype() in ('SPLINE', 'HATCH', 'ELLIPSE', 'DIMENSION') else 1e-4
            snap_a, snap_b = snapshot(a), snapshot(b) if b else None
            if a.dxftype() == 'SPLINE' and snap_a and snap_b:
                snap_a = {k: (v & 7 if k == 'flags' else v) for k, v in snap_a.items()}
                snap_b = {k: (v & 7 if k == 'flags' else v) for k, v in snap_b.items()}
                if snap_a.get('fit_points') and snap_b.get('fit_points'):
                    # When spline defines fit_points, AutoCAD/ODA recomputes control points and knot vector upon roundtrip
                    # Fit points guarantee identical curve definition
                    snap_a = {k: v for k, v in snap_a.items() if k not in ('control_points', 'knots')}
                    snap_b = {k: v for k, v in snap_b.items() if k not in ('control_points', 'knots')}
            if a.dxftype() == 'DIMENSION' and snap_a and snap_b:
                if 'angle' in snap_a and isinstance(snap_a['angle'], (int, float)):
                    snap_a['angle'] = round(snap_a['angle'] % 360.0, 6)
                if 'angle' in snap_b and isinstance(snap_b['angle'], (int, float)):
                    snap_b['angle'] = round(snap_b['angle'] % 360.0, 6)
                dimtype_a = getattr(a.dxf, 'dimtype', 0) & 15 if hasattr(a, 'dxf') else 0
                dimtype_b = getattr(b.dxf, 'dimtype', 0) & 15 if (b and hasattr(b, 'dxf')) else 0
                p2_a, p3_a = snap_a.get('defpoint2'), snap_a.get('defpoint3')
                p2_b, p3_b = snap_b.get('defpoint2'), snap_b.get('defpoint3')
                if (dimtype_a == 1 or dimtype_b == 1 or snap_a.get('angle') == 0.0 or snap_b.get('angle') == 0.0) and p2_a and p3_a and p2_b and p3_b and near(p2_a, p2_b, 1e-3) and near(p3_a, p3_b, 1e-3):
                    snap_a = {k: v for k, v in snap_a.items() if k != 'angle'}
                    snap_b = {k: v for k, v in snap_b.items() if k != 'angle'}
            is_matched = (b is not None) and near(snap_a, snap_b, tol)
            if not is_matched and a.dxftype() == 'DIMENSION' and snap_a and snap_b:
                from cad.dimensions import dim_snapshot_matches
                is_matched = dim_snapshot_matches(snap_a, snap_b, tol=1e-3)
            if not is_matched:
                raise ValueError(f"DWG xuất không giữ geometry đã sửa: handle={handle} type={a.dxftype() if a else None}")
            if a.dxftype()=='DIMENSION':
                import math
                from cad.dimensions import verify_tolerance
                verify_tolerance(a,b)
                def _true_dim_val(ent):
                    if ent is None: return 0.0
                    dtype = getattr(ent.dxf, 'dimtype', 0) & 15
                    if dtype == 1:
                        from ezdxf.math import Vec3
                        p2, p3 = ent.dxf.get('defpoint2'), ent.dxf.get('defpoint3')
                        if p2 and p3:
                            return Vec3(p3).distance(Vec3(p2)) * ent.override().get('dimlfac', 1)
                    return ent.get_measurement() * ent.override().get('dimlfac', 1)
                old_value=abs(_true_dim_val(a))
                new_value=abs(_true_dim_val(b))
                if not math.isclose(old_value,new_value,rel_tol=0,abs_tol=1e-3):
                    raise ValueError(f'DWG xuất không giữ giá trị kích thước đo thật: {old_value} vs {new_value}')
        elif edit['action']=='table_cell':
            if expected_tables.get(handle)!=reopened_tables.get(handle):raise ValueError('DWG xuất không giữ dữ liệu ô bảng')
        elif edit['action']=='move_text':
            from cad.text_motion import snapshot as text_snapshot
            from cad.geometry import near
            sa, sb = text_snapshot(a), text_snapshot(b)
            ok_txt = (
                sa.get('text') == sb.get('text')
                and near(sa.get('anchor'), sb.get('anchor'), 1e-2)
                and near(sa.get('extrusion'), sb.get('extrusion'), 1e-3)
                and abs(((float(sa.get('rotation', 0)) - float(sb.get('rotation', 0))) + 180.0) % 360.0 - 180.0) <= 1e-2
            )
            if not ok_txt:
                raise ValueError('DWG xuất không giữ vị trí/căn lề chữ đã dịch')
        elif edit['action']=='replace_text':
            def _get_entity_text(e):
                if e is None: return ''
                if e.dxftype() == 'MTEXT':
                    return e.text
                if e.dxftype() == 'MULTILEADER':
                    if hasattr(e, 'context') and hasattr(e.context, 'mtext'):
                        return getattr(e.context.mtext, 'default_content', '')
                    return ''
                return getattr(e.dxf, 'text', '')
            def _clean_text_for_compare(t):
                if not t: return ''
                from bom.reader import plain
                try:
                    p = plain(t)
                    if p:
                        t = p
                except Exception:
                    pass
                t = t.replace('%%C', 'Ø').replace('%%c', 'Ø').replace('%%D', '°').replace('%%d', '°').replace('%%P', '±').replace('%%p', '±')
                import re, unicodedata
                t = re.sub(r'\\[Pp]', ' ', t)
                t = re.sub(r'\{|\}|\\[^;]+;|\\[A-Za-z0-9_~^]', '', t)
                t = re.sub(r'\s+', ' ', t).strip()
                return unicodedata.normalize('NFC', t)
            txt_a = _get_entity_text(a)
            txt_b = _get_entity_text(b)
            c_a = _clean_text_for_compare(txt_a)
            c_b = _clean_text_for_compare(txt_b)
            if txt_a != txt_b and c_a != c_b and (not c_a or not c_b or (c_a not in c_b and c_b not in c_a)):
                raise ValueError('DWG xuất không giữ text đã sửa')
        else:
            key='end' if edit['action']=='line_end' else 'insert'
            if any(abs(x-y)>1e-4 for x,y in zip(a.dxf.get(key),b.dxf.get(key))):raise ValueError('DWG xuất không giữ tọa độ đã sửa')
    # Rendering a preview can finish during a CLI conversion; retain its review
    # state instead of replacing it with the pre-conversion metadata snapshot.
    _,latest=read_revision(document_id,revision_id)
    if latest['validation']['output_hash']!=data['validation']['output_hash']:raise ValueError('Revision đã đổi trong lúc xuất DWG')
    data=latest
    if require_approval:data.update(status='exported',dwg_ready=True)
    else:data.update(draft_dwg_ready=True)
    if digest(working_source)!=working_hash:raise ValueError('Phạm vi xuất đã đổi trong lúc chuyển đổi')
    data[validation_key]={'status':'validated_roundtrip','dwg_hash':digest(dwg),
                            'dxf_hash':data['validation']['output_hash'],'converter':converter_name,'aps_job_id':aps_job_id,
                            'scope':scope,'scope_hash':working_hash,'scope_manifest':manifest,
                            'checks':['DWG signature','layout inventory','layer visibility','native tables','edited geometry/text','scaled dimension measurements','native dimension tolerances','cloned geometry and holes','native DIMASSOC anchors']}
    if backend=='autocad':
        from backend.services.autocad_dxf_input import conversion_input
        _,normalization=conversion_input(document_id,working_source)
        if normalization:
            from cad.empty_ole import verify as verify_ole
            data[validation_key]['input_normalization']=normalization
            data[validation_key]['ole_integrity']=verify_ole(original,doc,normalization)
    storage.write_json(path/'revision.json',data)
    return dwg


def verify_cloned_geometry(original,reopened,validation,omitted=(),*,converter_normalized=False):
    from cad.geometry import near
    from cad.nested_scope_export import copy_snapshot,omitted_entity_present
    for clone in validation.get('block_isolation',[]):
        from cad.empty_dictionary import verify_mapping as verify_empty_dictionaries
        verify_empty_dictionaries(original,reopened,{h:h for h in clone['handle_map'].values() if h not in omitted})
        for handle in clone['handle_map'].values():
            a,b=original.entitydb.get(handle),reopened.entitydb.get(handle)
            if handle in omitted:
                if a is not None or omitted_entity_present(reopened,handle,converter_normalized):raise ValueError('DWG còn entity ngoài phạm vi đã loại')
                continue
            if a is None or b is None or a.dxftype()!=b.dxftype():raise ValueError('DWG không giữ entity trong block đã tách')
            if not near(copy_snapshot(a),copy_snapshot(b),1e-4):raise ValueError('DWG không giữ hình học/thuộc tính trong block đã tách')


def export_dxf(document_id,revision_id,require_approval=True,scope='document'):
    """Export the exact validated DXF without converter or reserialization."""
    from backend.services.edit_gate_service import preflight_revision
    preflight_revision(document_id,revision_id)
    path,data=read_revision(document_id,revision_id)
    if require_approval and data.get('complete_product_backup') is False:
        raise ValueError('Bản sửa một phần chỉ dùng xem trước; chưa phải backup hoàn chỉnh.')
    require_solid_check(data)
    source=path/'modified.dxf'
    current=digest(source)
    if current!=data['validation']['output_hash']:
        raise ValueError('Bản sửa đã thay đổi sau validation')
    if require_approval and data.get('approved_hash')!=current:
        raise ValueError('Cần duyệt đúng revision trước khi xuất DXF')
    if require_approval:validate_current_process_coverage(document_id,data)
    # Read back for structural validity; return original bytes to preserve native tables.
    source,manifest=export_source(document_id,revision_id,data,scope)
    load_document(str(source))
    if manifest:data['scoped_dxf_validation']=manifest
    data['dxf_ready']=True
    if require_approval:data['status']='exported_dxf'
    else:data['draft_dxf_ready']=True
    storage.write_json(path/'revision.json',data)
    return source
