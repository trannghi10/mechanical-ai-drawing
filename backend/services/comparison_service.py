"""Material review and CAD differences bound to the immutable revision hashes."""
import json
import re
import uuid
from functools import lru_cache
from pathlib import Path
from ezdxf import bbox
from cad.catalog import load_document
from cad.edit_engine import digest
from cad.sheets import render_sheet, inside
from cad.svg_comparison import overlay
from cad.renderer_patch import RENDER_VERSION
from cad.table_data import table_cells
from backend.services import catalog_service as storage
from backend.services.revision_service import read_revision, safe_id


def plain(value):
    return re.sub(r'\s+', ' ', re.sub(r'\\[A-Za-z][^;]*;', '', str(value).replace('\\P', ' ')).replace('{', '').replace('}', '')).strip()


def natural(value):
    return tuple((0, int(p)) if p.isdigit() else (1, p.casefold()) for p in re.split(r'(\d+)', str(value)))


def applied_material_plan(proposal,revision):
    """A partial revision uses its executable snapshot, not the blocked full plan."""
    if proposal['plan'].get('operations'):return proposal
    preview=proposal.get('checked_preview_plan')
    if not preview or revision.get('complete_product_backup') is not False:return proposal
    if proposal.get('source_hash')!=revision['validation'].get('source_hash'):
        raise ValueError('Kế hoạch xem trước thuộc nguồn CAD khác.')
    return dict(proposal,plan=preview)


def revision_inputs(document_id, revision_id):
    path, revision = read_revision(document_id, revision_id)
    base = storage.folder(document_id)
    proposal = json.loads((base / 'change-plans' / (safe_id(revision['plan_id']) + '.json')).read_text(encoding='utf8'))
    source = base / storage.read_status(document_id)['dxf']
    modified = path / 'modified.dxf'
    if digest(source) != revision['validation']['source_hash'] or digest(modified) != revision['validation']['output_hash']:
        raise ValueError('CAD đã thay đổi sau validation; cần tạo lại bản sửa để đối chiếu')
    return path, revision, proposal, source, modified


def material_rows(proposal, root_id, cells, text_values=None):
    edits = proposal['plan']['edits']
    ops = proposal['plan']['operations']
    rows = []
    for node in proposal.get('impact_graph', {}).get('nodes', []):
        occurrences = [o for o in node['bom_occurrences'] if root_id in o.get('sheet_ids', [])]
        # Include detail sheet part or any part modified in BOM
        if not occurrences and (
            root_id in node.get('detail_sheets', [])
            or any(e.get('purpose') == 'bom' and str(e.get('part_number')) in (str(o.get('part_number', '')), node.get('code')) for o in node.get('bom_occurrences', []) for e in edits)
        ):
            occurrences = node['bom_occurrences'][:1]
        seen = set()
        for occurrence in occurrences:
            number = str(occurrence['part_number'])
            if number in seen:
                continue
            seen.add(number)
            graphic=occurrence.get('source_kind')=='graphic_grid'
            cell=occurrence.get('description_cell',{})
            matches = [e for e in edits if e['purpose'] == 'bom' and str(e['part_number']) in (number,node['code'])
                       and (e['entity_ref']==cell.get('mirror_ref') if graphic else e['entity_ref'].split('/')[0] == occurrence['table_ref'])]
            values = {(plain(e['before']), plain(e['after'])) for e in matches}
            if len(values) > 1:
                raise ValueError(f'Chi tiết {number} có nhiều quy cách đề xuất khác nhau')
            before, after = next(iter(values), (occurrence['description'], occurrence['description']))
            bound = [op for op in ops if (op['action']=='replace_text' and op['ref']==cell.get('mirror_ref') if graphic
                     else op['action'] == 'table_cell' and op['ref'] == occurrence['table_ref'])
                     and plain(op['after']) == after] if before != after else []
            if before != after and not bound:
                raise ValueError(f'Chưa có ô bảng kê native đã sửa cho chi tiết {number}')
            for op in bound:
                actual = (text_values or {}).get(op['ref']) if graphic else next((c['raw_text'] for c in cells.get(op['ref'], []) if c['index'] == op['cell_index']), None)
                if actual is None or plain(actual) != after:
                    raise ValueError(f'Bảng kê CAD của chi tiết {number} chưa khớp bản sửa')
            rows.append(dict(part_number=number, code=node['code'], before=before, after=after,
                             changed=before != after, material=occurrence.get('material', ''),
                             detail_ids=node.get('detail_sheets', [])))
    return sorted(rows, key=lambda r: (natural(r['part_number']), natural(r['code'])))


def focus_region(proposal, revision, source, row):
    """Use a changed native dimension or rounded section, never guessed block ownership."""
    doc = load_document(str(source))
    refs = {e['entity_ref'] for e in proposal['plan']['edits']
            if e['purpose'] == 'geometry' and str(e['part_number']) in (row['part_number'],row.get('code'))}
    targets = {s['id']: s for s in revision['targets'] if s['kind'] == 'sheet'}
    for detail_id in row['detail_ids']:
        sheet = targets.get(detail_id)
        if sheet is None:
            continue
        # A changed R2 annotation has a smaller picture than the whole part.
        # Focus the audited source contour, not the smallest native DIM arrow.
        recipes=[r for key in ('resize_recipes','hole_recipes','curved_wall_recipes') for r in proposal['plan'].get(key,[])
                 if r.get('part_code')==row.get('code') and r.get('outline_refs')]
        shapes=[];extra=0.
        from ezdxf.math import Matrix44
        from cad.nested_scope_export import path_entity
        for recipe in recipes:
            group=[]
            try:
                for ref in recipe['outline_refs']:
                    parts=ref.split('/');matrix=Matrix44()
                    for i in range(1,len(parts)):
                        parent=path_entity(doc,'/'.join(parts[:i]));matrix=parent.matrix44()*matrix
                    entity=path_entity(doc,ref)
                    if entity.dxftype() not in ('LINE','ARC','CIRCLE','LWPOLYLINE','POLYLINE','ELLIPSE','SPLINE'):raise ValueError('Unsupported focus contour')
                    copy=entity.copy();copy.transform(matrix);group.append(copy)
                bound=bbox.extents(group,fast=True)
                if not bound.has_data or not inside(bound.center,sheet['bbox']):continue
                shapes.extend(group)
                dim=doc.entitydb.get(recipe.get('dimension_ref','').split('/')[-1])
                if dim is not None and recipe.get('new_measurement') is not None:
                    extra=max(extra,abs(recipe['new_measurement']-dim.get_measurement())/max(1e-8,abs(dim.override().get('dimlfac',1))))
            except (ValueError,KeyError,AttributeError,TypeError):continue
        if shapes:
            bounds=bbox.extents(shapes,fast=True);pad=max(3.,max(bounds.size.x,bounds.size.y)*.18,extra+3.)
            return sheet,[bounds.extmin.x-pad,bounds.extmin.y-pad,bounds.extmax.x+pad,bounds.extmax.y+pad]
        entities = []
        for ref in refs:
            entity = doc.entitydb.get(ref) if '/' not in ref else None
            if entity is None or entity.get_layout() != doc.layouts.get(sheet['layout']):
                continue
            bounds = bbox.extents([entity], fast=True)
            if bounds.has_data and inside(bounds.center, sheet['bbox']):
                entities.append(entity)
        arcs = [e for e in entities if e.dxftype() == 'ARC']
        dimensions = [e for e in entities if e.dxftype() == 'DIMENSION']
        chosen = arcs
        if not chosen and dimensions:
            chosen = [min(dimensions, key=lambda e: abs(e.get_measurement()))]
        if not chosen and entities:
            chosen = [min(entities, key=lambda e: bbox.extents([e], fast=True).size.magnitude)]
        if not chosen:
            continue
        bounds = bbox.extents(chosen, fast=True)
        w, h = bounds.size.x, bounds.size.y
        pad = max(3., min(max(w, h) * .18, 12.))
        box = [bounds.extmin.x-pad, bounds.extmin.y-pad, bounds.extmax.x+pad, bounds.extmax.y+pad]
        return sheet, box
    return None, None


@lru_cache(maxsize=8)
def cached_materials(plan_path, modified_path, output_hash, graph_path, graph_hash, root_id):
    proposal = json.loads(Path(plan_path).read_text(encoding='utf8'))
    proposal['impact_graph'] = json.loads(Path(graph_path).read_text(encoding='utf8'))
    revision=json.loads((Path(modified_path).parent/'revision.json').read_text(encoding='utf8'))
    proposal=applied_material_plan(proposal,revision)
    remap={ref:change['ref'] for change in revision['validation']['changes']
           for ref in change.get('original_refs',[change.get('original_ref',change['ref'])])}
    from cad.catalog import text_of
    doc=load_document(modified_path);texts={}
    for op in proposal['plan']['operations']:
        if op['action']!='replace_text':continue
        entity=doc.entitydb.get(remap.get(op['ref'],op['ref']).split('/')[-1])
        if entity is not None:texts[op['ref']]=entity.text if entity.dxftype()=='MTEXT' else text_of(entity)
    return material_rows(proposal, root_id, table_cells(Path(modified_path)),texts)


def material_review(document_id, revision_id, root_id=None):
    path, revision, proposal, source, modified = revision_inputs(document_id, revision_id)
    root_id = root_id or revision['root_target_ids'][0]
    if root_id not in {t['id'] for t in revision['targets']}:
        raise ValueError('Bản vẽ không thuộc bản sửa đã chọn')
    from backend.services.part_graph_service import document_graph
    document_graph(document_id)
    graph_path = path.parent.parent / 'part-graph-v1.json'
    rows = cached_materials(str(path.parent.parent / 'change-plans' / (revision['plan_id'] + '.json')),
                            str(modified), revision['validation']['output_hash'], str(graph_path), digest(graph_path), root_id)
    from backend.services.assembly_relationship_service import AssemblyRelationshipEngine
    from backend.services.change_service import context_for
    sheet_cache = path.parent.parent / 'sheets-v3.json'
    sheet_items = json.loads(sheet_cache.read_text(encoding='utf-8')).get('items', []) if sheet_cache.exists() else []
    ctx = context_for(source, sheet_items)

    # Collect all modified parts across revision, proposal, and plan
    plan_obj = proposal.get('plan') or revision.get('plan') or proposal or revision or {}
    req_interp = revision.get('request_interpretation') or plan_obj.get('request_interpretation') or proposal.get('request_interpretation') or {}
    dim_info = revision.get('dimension_info') or plan_obj.get('dimension_info') or proposal.get('dimension_info') or {}
    old_val = dim_info.get('old_val') or dim_info.get('nominal_before_mm') or dim_info.get('before_val') or req_interp.get('measured_before_mm')
    new_val = dim_info.get('new_val') or dim_info.get('nominal_after_mm') or dim_info.get('after_val') or req_interp.get('target_mm')
    dim_type = dim_info.get('dimension') or dim_info.get('dimension_kind') or dim_info.get('dimension_category') or req_interp.get('dimension')
    dim_name = dim_info.get('dimension_name') or req_interp.get('dimension_name')

    # Harvest all table and part changes directly from revision operations and edits
    op_part_changes = {}
    for op in revision.get('operations', []):
        if op.get('action') == 'table_cell' and op.get('before') and op.get('after'):
            b = plain(op['before'])
            a = plain(op['after'])
            m = re.search(r'chi tiết\s+([a-zA-Z0-9_.-]+)', op.get('reason', ''), re.I)
            if m:
                p_key = m.group(1).lower()
                op_part_changes[p_key] = {'before': b, 'after': a, 'reason': op.get('reason', '')}
        elif op.get('action') == 'replace_text' and op.get('before') and op.get('after'):
            b = plain(op['before'])
            a = plain(op['after'])
            m = re.search(r'chi tiết\s+([a-zA-Z0-9_.-]+)', op.get('reason', ''), re.I)
            if m:
                p_key = m.group(1).lower()
                if p_key not in op_part_changes:
                    op_part_changes[p_key] = {'before': b, 'after': a, 'reason': op.get('reason', '')}

    for ed in proposal.get('plan', {}).get('edits', []):
        p_num = str(ed.get('part_number', '')).strip().lower()
        if p_num and ed.get('before') and ed.get('after'):
            b = plain(ed['before'])
            a = plain(ed['after'])
            if p_num not in op_part_changes and b != a:
                op_part_changes[p_num] = {'before': b, 'after': a, 'reason': ed.get('reason', '')}

    mod_parts = []
    # Primary part codes from plan / revision / proposal
    for pc in (revision.get('part_codes') or proposal.get('part_codes') or plan_obj.get('part_codes') or []):
        if pc and str(pc) not in mod_parts and not str(pc).startswith('3.8.'):
            mod_parts.append(str(pc))

    for aff in (revision.get('affected_components') or plan_obj.get('affected_components') or []):
        aff_code = aff.get('part_code')
        role = aff.get('role', '')
        if aff_code and aff_code not in mod_parts and not aff_code.startswith('3.8.') and 'Chi tiết gốc' in role:
            mod_parts.append(aff_code)

    for p_num in (proposal.get('request_interpretation') or {}).get('part_numbers', []):
        if p_num and str(p_num) not in mod_parts:
            mod_parts.append(str(p_num))

    # Include all parts modified across any table / operation
    for p_key in op_part_changes:
        if p_key and p_key not in mod_parts and not str(p_key).startswith('3.8.'):
            mod_parts.append(p_key)

    # Add changed row codes (prefer code over part_number to avoid carton/wrench STT collision)
    for r in rows:
        if r.get('changed'):
            c = r.get('code')
            if c and c not in mod_parts and not c.startswith('3.8.'):
                mod_parts.append(c)

    prim_codes = []
    if proposal.get('target_part_codes'):
        prim_codes.extend([c for c in proposal['target_part_codes'] if c and not str(c).startswith('3.8.')])
    if (proposal.get('request_interpretation') or {}).get('part_code'):
        pc = proposal['request_interpretation']['part_code']
        if pc and pc not in prim_codes and not str(pc).startswith('3.8.'):
            prim_codes.append(str(pc))
    for aff in (revision.get('affected_components') or plan_obj.get('affected_components') or []):
        if 'Chi tiết gốc' in aff.get('role', ''):
            ac = aff.get('part_code')
            if ac and ac not in prim_codes and not str(ac).startswith('3.8.'):
                prim_codes.append(str(ac))
    if not prim_codes:
        for p_num in (proposal.get('request_interpretation') or {}).get('part_numbers', []):
            if p_num and str(p_num) not in prim_codes:
                prim_codes.append(str(p_num))

    # Multi-intent compound requests: collect all primary part codes from sub_request_details
    sub_req_details = revision.get('sub_request_details') or proposal.get('sub_request_details') or plan_obj.get('sub_request_details') or []
    for srd in sub_req_details:
        sc = srd.get('part_code')
        if sc and sc not in mod_parts and not str(sc).startswith(('3.8.', 'Chi tiết STT')):
            mod_parts.append(str(sc))
            if str(sc) not in prim_codes:
                prim_codes.append(str(sc))
        for s_pnum in srd.get('part_numbers', []):
            if s_pnum and str(s_pnum) not in mod_parts:
                mod_parts.append(str(s_pnum))
                if str(s_pnum) not in prim_codes:
                    prim_codes.append(str(s_pnum))
        if srd.get('stt') and str(srd['stt']) not in mod_parts:
            mod_parts.append(str(srd['stt']))
            if str(srd['stt']) not in prim_codes:
                prim_codes.append(str(srd['stt']))

    related_parts = AssemblyRelationshipEngine.analyze_assembly_context(
        ctx, mod_parts, old_val=old_val, new_val=new_val, dim_type=dim_type, dim_name=dim_name,
        primary_target_codes=prim_codes
    )

    # Cross-reference with authoritative operation and edit changes to guarantee before/after numbers
    def _norm_pkey(k):
        s = str(k or '').strip().lower()
        return re.sub(r'^(?:ct|chi\s*tiet)\s*', '', s)

    existing_pkeys = set()
    for rp in related_parts:
        p_num = str(rp.get('part_number', '')).strip().lower()
        p_code = str(rp.get('part_code', '')).strip().lower()
        p_num_n = _norm_pkey(p_num)
        if p_num:
            existing_pkeys.add(p_num)
            existing_pkeys.add(p_num_n)
            existing_pkeys.add(f'ct{p_num_n}')
        if p_code:
            existing_pkeys.add(p_code)
        ch = (
            op_part_changes.get(p_num)
            or op_part_changes.get(p_num_n)
            or op_part_changes.get(f'ct{p_num_n}')
            or op_part_changes.get(p_code)
        )
        if ch:
            rp['is_modified'] = True
            rp['before'] = ch['before']
            rp['after'] = ch['after']
            if not rp.get('impact') or 'Dung sai' in rp.get('impact', '') or 'vỏ ốp' in rp.get('impact', ''):
                rp['impact'] = f"Quy cách cập nhật: {ch['before']} ➔ {ch['after']}"
        elif rp.get('is_modified'):
            if not rp.get('before') and old_val is not None and new_val is not None:
                rp['before'] = f"{old_val:g} mm"
                rp['after'] = f"{new_val:g} mm"

    for p_key, ch in op_part_changes.items():
        if p_key not in existing_pkeys and _norm_pkey(p_key) not in existing_pkeys:
            related_parts.append({
                'part_number': p_key.upper(),
                'part_code': p_key if '.' in p_key else '',
                'description': f"Cụm chi tiết {p_key.upper()}",
                'material': 'Sắt / Kim loại',
                'quantity': '1',
                'is_modified': True,
                'role': 'Cụm lắp ráp chi tiết (Sub-assembly)' if 'c' in p_key.lower() else 'Chi tiết gia công cơ khí',
                'relationship': 'Đã cập nhật bảng kê và quy cách kỹ thuật',
                'impact': f"Quy cách cập nhật: {ch['before']} ➔ {ch['after']}",
                'before': ch['before'],
                'after': ch['after'],
                'status': 'PASSED'
            })

    # Attach detail_ids to related_parts for one-click CAD sheet navigation
    code_to_sheets = {}
    for s_item in sheet_items:
        s_id = s_item.get('id')
        s_name = s_item.get('name', '')
        s_code = s_item.get('part_code') or ''
        if s_code:
            code_to_sheets.setdefault(s_code, []).append(s_id)
        for rp in related_parts:
            p_code = rp.get('part_code')
            p_num = rp.get('part_number')
            if p_code and p_code in s_name:
                code_to_sheets.setdefault(p_code, []).append(s_id)
            elif p_num and (f"Ct{p_num}" in s_name or f"STT {p_num}" in s_name or f"Tờ {p_num}/" in s_name):
                code_to_sheets.setdefault(p_code or p_num, []).append(s_id)

    for rp in related_parts:
        p_code = rp.get('part_code')
        p_num = rp.get('part_number')
        s_ids = list(code_to_sheets.get(p_code) or code_to_sheets.get(p_num) or [])
        for r in rows:
            if (p_code and r.get('code') == p_code) or (p_num and r.get('part_number') == p_num):
                s_ids.extend(r.get('detail_ids', []))
        rp['detail_ids'] = list(dict.fromkeys(s_ids))

    deps = []
    for d in proposal.get('plan', {}).get('dependencies', []):
        if isinstance(d, dict):
            deps.append(d)
        elif hasattr(d, '__dict__'):
            deps.append(d.__dict__)

    return {
        'root_id': root_id,
        'rows': rows,
        'changed_count': sum(r['changed'] for r in rows),
        'related_parts': related_parts,
        'dependencies': deps,
        'summary': proposal.get('plan', {}).get('summary', '')
    }


def comparison_preview(document_id, revision_id, sheet_id, part_number=None, mode='overlay', part_code=None):
    if mode not in ('overlay', 'before', 'after'):
        raise ValueError('Chế độ đối chiếu không hợp lệ')
    path, revision, proposal, source, modified = revision_inputs(document_id, revision_id)
    sheet = next((t for t in revision['targets'] if t['id'] == sheet_id and t['kind'] == 'sheet'), None)
    if sheet is None:
        raise ValueError('Khung không thuộc bản sửa đã chọn')
    box = None
    key = digest(source)[:16] + '-' + revision['validation']['output_hash'][:16]
    suffix = re.sub(r'[^A-Za-z0-9_-]', '_', part_number or 'full')
    cache_key = f'compare-v{RENDER_VERSION}-focus2-{key}-{sheet_id}-{suffix}-{mode}'
    from backend.services.database_service import get_svg_cache, set_svg_cache
    if part_number is not None:
        rows = material_review(document_id, revision_id, sheet_id)['rows']
        candidates = [r for r in rows if r['part_number'] == part_number and r['changed']]
        matches = [r for r in candidates if part_code is None or r['code'] == part_code]
        if not matches:
            raise ValueError('Chi tiết không có thay đổi trong bảng kê đang chọn')
        if len(matches) != 1:
            raise ValueError('STT thuộc nhiều mã vật tư; cần chọn đúng mã chi tiết để đối chiếu')
        row = matches[0]
        if len(candidates) > 1:
            suffix += '-' + re.sub(r'[^A-Za-z0-9_-]', '_', row['code'])
            cache_key = f'compare-v{RENDER_VERSION}-focus2-{key}-{sheet_id}-{suffix}-{mode}'
        cached_sql = get_svg_cache(cache_key)
        if cached_sql:
            return cached_sql
        sheet, box = focus_region(proposal, revision, source, row)
        if sheet is None:
            raise ValueError('Chưa có vùng hình học đã xác định cho chi tiết này')
    # Cache visualization only. It cannot approve a revision or mark an entire sheet reviewed.
    cached_sql = get_svg_cache(cache_key)
    if cached_sql:
        return cached_sql
    before = render_sheet(source, sheet, render_box=box, include_annotations=box is None)
    after = render_sheet(modified, sheet, render_box=box, include_annotations=box is None)
    marked, _ = overlay(before, after)
    for name, s_cnt in [('before', before), ('after', after), ('overlay', marked)]:
        target_key = f'compare-v{RENDER_VERSION}-focus2-{key}-{sheet_id}-{suffix}-{name}'
        set_svg_cache(target_key, s_cnt, document_id=document_id, sheet_or_item_id=sheet_id)
    return {'before': before, 'after': after, 'overlay': marked}[mode]
