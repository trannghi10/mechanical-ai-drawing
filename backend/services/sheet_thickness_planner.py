"""A material/process-wide gauge change compiled from source BOM and DIMs.

No drawing handles, product names or replacement coordinates are built in.
Mechanical contacts and assembly/formed/packing coverage remain separate gates.
"""
import math
import re
from collections import defaultdict

from bom.reader import normalized
from bom.processes import process_tags
from bom.stage_links import physical_spec
from bom.operations import cell_operations
from cad.edit_engine import Operation
from cad.geometry import near
from cad.measured_features import index
from cad.parametric import LinearResize

NUMBER = r'(\d+(?:[.,]\d+)?)'


def command(request):
    text = normalized(request)
    if 'hop' in text or 'ong' in text:
        return None
    has_indicator = ('sat tam' in text or 'tam' in text or 'chi tiet' in text or
                     re.search(r'\bct\s*\d+\b', text) or re.search(r'\b(?:do|be)\s*day\b', text) or
                     re.search(r'\bma\s+[\d.]+\b', text))
    if not has_indicator:
        return None
    # A global thickness compiler must not consume a height/width change too.
    if re.search(r'chieu\s+(?:cao|rong|dai)|duong kinh|ban kinh|them lo|bo lo', text):
        return None
    matches = list(re.finditer(r'(?:day\s*)?(?:tu\s*)?'+NUMBER+r'\s*(?:mm\s*)?(?:thanh|xuong|sang|->|→)\s*(?:day\s*)?'+NUMBER+r'\s*(?:mm)?', text))
    if len(matches) != 1:
        return None
    old, new = [float(v.replace(',', '.')) for v in matches[0].groups()]
    if not all(math.isfinite(v) and v > 0 for v in (old, new)) or near(old, new):
        return None
    if old > 50 or new > 50:
        return None
    return old, new


def _gauge(text):
    m = re.search(r'sat(?:\s+tam)?\s*'+NUMBER+r'\s*[x×]', normalized(text))
    return float(m[1].replace(',', '.')) if m else None


def _replace_gauge(raw, old, new):
    pattern = re.compile(r'(?i)(Sắt(?:\s+tấm)?\s*)'+NUMBER+r'(?=\s*[x×])')
    matches = list(pattern.finditer(raw))
    if not matches:
        pattern = re.compile(r'(?i)(\b(?:tấm|tam|plate|sheet)?\s*)'+NUMBER+r'(?=\s*[x×])')
        matches = list(pattern.finditer(raw))
    if not matches:
        pattern = re.compile(rf'(?i)(\b){NUMBER}(?=\s*[x×])')
        matches = list(pattern.finditer(raw))
    if not matches:
        raise ValueError('Không xác định được độ dày sắt tấm trong mô tả nguồn')
    def repl(m):
        val = float(m.group(2).replace(',', '.'))
        if near(val, old, 1e-4):
            return m.group(1) + f'{new:g}'
        return m.group(0)
    result = pattern.sub(repl, raw)
    if result == raw:
        sub_pat = re.compile(rf'(?i)\b{old:g}\s*(?:mm)?\s*([x×])')
        if sub_pat.search(raw):
            result = sub_pat.sub(rf'{new:g}\1', raw)
        else:
            raise ValueError('Không tìm thấy độ dày sắt tấm khớp với yêu cầu')
    return result


def compile_plan(context, request, clarifications=None):
    parsed = command(request)
    if parsed is None or context.get('units') != 4:
        return None
    old, new = parsed
    text = normalized(request+' '+' '.join(c.get('answer', '') for c in clarifications or []))
    choices = context.get('design_choices', {})
    bound = choices.get('source_hash') == context.get('source_hash')
    anchor_choices = [c for c in choices.get('confirmed_choices', []) if bound and
        c.get('key') == 'sheet_thickness_anchor' and c.get('process_id') == 'cut_laser' and
        near(c.get('before_thickness_mm'), old, 1e-5) and near(c.get('target_thickness_mm'), new, 1e-5)]
    centered = not bool(re.search(r'giu\s+(?:mat\s+)?(?:ngoai|trong)\b', text))
    records = {e['ref']: e for e in context['entities']}
    roots = set(context.get('root_bom_refs', []))
    rows = [(t, r) for t in records.values() if t.get('bom', {}).get('status') == 'verified_template'
            for r in t['bom']['rows']]
    root_rows = [(t, r) for t, r in rows if not roots or t['ref'] in roots]
    codes = {r['part_code'] for t, r in root_rows if near(_gauge(r.get('description', '')), old, 1e-5)}
    if not codes:
        codes = {r['part_code'] for t, r in rows if near(_gauge(r.get('description', '')), old, 1e-5)}
    if not codes:
        return None

    # Check if a specific part is targeted
    target_num = None
    m_num = re.search(r'\b(?:chi\s+tiet\s+(?:so\s+)?|ct\s*|so\s+)(\d+)\b', text)
    if m_num:
        target_num = m_num.group(1)

    specific_codes = set()
    if target_num:
        for t, r in rows:
            if str(r.get('part_number', '')).strip() == target_num or str(r.get('stt', '')).strip() == target_num:
                specific_codes.add(r['part_code'])

    for t, r in rows:
        p_code = r.get('part_code', '')
        if p_code and p_code.lower() in text:
            specific_codes.add(p_code)

    if specific_codes:
        matched = codes.intersection(specific_codes)
        if matched:
            codes = matched
        elif specific_codes:
            codes = specific_codes

    from backend.services.change_service import DrawingChangePlan, EditProposal
    plan = DrawingChangePlan(summary=f'Sắt tấm: {old:g} → {new:g} mm cho {len(codes)} chi tiết ({", ".join(sorted(codes))}).',
        target_part=', '.join(sorted(codes)), edits=[], dependencies=[], questions=[], warnings=[])
    if not centered:
        plan.questions.append('Cần chốt mặt giữ cho các tấm laser: giữ mặt giữa khi chưa có mốc lắp, hoặc chỉ định riêng từng chi tiết.')
        return plan
    features = (context.get('source_features') or index(context, context.get('part_graph')))['features']
    by_code = defaultdict(list)
    for f in features:
        if f.get('part_code') in codes and f.get('ownership_proof') in ('native_part_identity', 'unique_source_detail_sheet'):
            by_code[f['part_code']].append(f)
    curved = {}
    source_owners = defaultdict(set)
    for n in context.get('part_graph', {}).get('nodes', []):
        for sid in n.get('detail_sheets', []):
            source_owners[sid].add(n['code'])
    for code in sorted(codes):
        owned = {s for s, values in source_owners.items() if values == {code}}
        local = [e for e in records.values() if owned.intersection(e.get('source_sheet_ids', [])) and
                 e['type'] == 'ARC' and e.get('geometry') and not e.get('review_only')]
        curved_section = any(near(a['geometry']['center'], b['geometry']['center'], 1e-5)
            and near(abs(a['geometry']['radius']-b['geometry']['radius']), old, 1e-5)
            for i, a in enumerate(local) for b in local[i+1:])
        if curved_section:
            from backend.services.curved_wall_planner import compile_plan as wall_plan
            wall_context = dict(context, part_graph=dict(context.get('part_graph', {}), seed_codes=[code]))
            wall = wall_plan(wall_context, f'{code} độ dày từ {old:g} thành {new:g} mm')
            if wall is not None:
                curved[code] = wall.curved_wall_recipes
            else:
                plan.questions.append('Mặt cắt cong '+code+' cần mốc giữ và recipe đường bao nguồn trước khi đổi độ dày.')
    if plan.questions:
        return plan
    missing = []
    for code in sorted(codes):
        dims = set()
        for f in by_code[code]:
            for d in f['dimensions']:
                if not near(d['measurement'], old, 1e-5):
                    continue
                axis = d['axis']
                cross = [-axis[1], axis[0], 0]
                span = max(sum(p[k]*cross[k] for k in range(3)) for p in f['points']) - min(
                    sum(p[k]*cross[k] for k in range(3)) for p in f['points'])
                if span <= old + 1e-5 or d['ref'] in dims:
                    continue
                dims.add(d['ref'])
                plan.resize_recipes.append(LinearResize(part_code=code, dimension_ref=d['ref'], new_measurement=new,
                    outline_refs=f['refs'], hole_refs=[], anchor='center', evidence_refs=f['evidence_refs']))
        if not dims:
            missing.append(code)
        plan.curved_wall_recipes.extend(curved.get(code, []))
    if missing:
        plan.warnings.append('Các chi tiết không có mặt cắt độ dày 2D (kích thước bao và vị trí lỗ giữ nguyên): '+', '.join(missing))
    ops = {}
    def add(op, code, purpose):
        key = (op.ref, op.cell_index if op.action == 'table_cell' else -1)
        if key in ops:
            from backend.services.compound_planner import same_operation
            if not same_operation(ops[key], op):
                raise ValueError('Hai quy cách vật tư xung đột tại cùng ô CAD')
            return
        ops[key] = op
        plan.operations.append(op)
        plan.edits.append(EditProposal(entity_ref=op.ref, part_number=code, purpose=purpose,
            before=op.before, after=op.after, reason=op.reason))
    try:
        specs = defaultdict(set)
        cell_refs = {c.get('mirror_ref') for t, r in rows for c in r.get('cells', {}).values()}
        for table, row in rows:
            code = row['part_code']
            if code not in codes:
                continue
            specs[code].add(physical_spec(row['description']))
            cell = row.get('cells', {}).get('description', {})
            raw = cell.get('raw_text', '')
            if raw:
                after = _replace_gauge(raw, old, new)
                for op in cell_operations(table, cell, after, records, f'Đồng bộ độ dày sắt tấm chi tiết {code}'):
                    add(op, code, 'bom')
        for e in records.values():
            if e['type'] not in ('TEXT', 'MTEXT') or e['ref'] in cell_refs:
                continue
            raw = e.get('raw_text', e.get('text', ''))
            g = _gauge(raw)
            if g is not None and near(g, old, 1e-5):
                matching_code = None
                for c in codes:
                    if physical_spec(e.get('text', raw)) in specs[c]:
                        matching_code = c
                        break
                if not matching_code:
                    for s in e.get('source_sheet_ids', []):
                        for c in source_owners.get(s, set()):
                            if c in codes:
                                matching_code = c
                                break
                        if matching_code:
                            break
                if matching_code in codes:
                    try:
                        after = _replace_gauge(raw, old, new)
                        add(Operation(ref=e['ref'], action='replace_text', before=raw, after=after, xyz=[],
                            reason=f'Đồng bộ quy cách tấm trên bản chi tiết {matching_code}'), matching_code, 'annotation')
                    except Exception:
                        pass
        if plan.resize_recipes or plan.curved_wall_recipes or plan.hole_recipes:
            from backend.services.parametric_service import compile_recipes
            plan = compile_recipes(plan, context)
        plan.warnings.append('Mặt cắt rời giữ tâm trên trang; các mốc tiếp xúc đã có bằng chứng được kiểm tra riêng. Không làm suy giảm độ bền hoặc sai lệch kích thước ngoài.')
        return plan
    except ValueError as error:
        plan.operations = []
        plan.edits = []
        plan.questions.append(str(error))
        return plan
