"""Link existing detected sheets using exact BOM codes and fit notes."""
import re
from bom.reader import normalized,plain


def related_scope(targets,context,sheets,request,part_graph=None,derived_codes=()):
    if part_graph is not None:
        from graph.part_graph import seed_codes,impact_graph
        from backend.services.compound_planner import request_seeds
        impact=impact_graph(part_graph,request_seeds(context,request,part_graph)|set(derived_codes))
        wanted={sheet_id for node in impact["nodes"] for sheet_id in node["detail_sheets"]}
        wanted.update(s for link in impact.get('confirmed_representation_links',[]) if not link.get('unavailable_scope_ids') for s in link['sheet_ids'])
        selected_rows=[g for g in part_graph.get('drawing_rows',{}).get('groups',[]) if g['status']=='source_row_group' and
                       ({t['id'] for t in targets}.intersection(g['sheet_ids']) or set(impact['seed_codes']).intersection(g.get('part_codes',[])))]
        row_sources={sid for g in selected_rows for sid in g['sheet_ids']}
        wanted.update(row_sources)
        wanted.update(s for node in impact['nodes'] for instance in node.get('native_instances',[]) for s in instance['sheet_ids'])
        wanted.update(s for node in impact['nodes'] for occurrence in node['bom_occurrences'] for s in occurrence['sheet_ids'])
        wanted.update(e['sheet_id'] for edge in impact['edges'] for e in edge['evidence'])
        assembly_sources={s for g in impact.get('assembly_structure',{}).get('assemblies',[]) for s in g['scope_ids']}
        wanted.update(assembly_sources)
        review_sources={r['sheet_id'] for group in impact.get('process_groups',[]) for r in group.get('assembly_references',[])}
        wanted.update(review_sources)
        packaging_sources={sid for group in impact.get('packaging_groups',[]) for sid in group['sheet_ids']}
        wanted.update(packaging_sources)
        from bom.stage_links import physical_spec
        seed_specs={physical_spec(o.get('description','')) for node in impact['nodes'] for o in node.get('bom_occurrences',[])}
        seed_specs={s for s in seed_specs if s}
        stage_sources=set()
        if seed_specs:
            for sheet in sheets:
                all_sheet_texts = list(sheet.get('texts', [])) + [sheet.get('name') or '', sheet.get('title') or '']
                if any(physical_spec(t) in seed_specs for t in all_sheet_texts):
                    stage_sources.add(sheet['id'])
        wanted.update(stage_sources)
        assembly_titles = set()
        for s in sheets:
            if s['id'] in wanted and s.get('name'):
                s_prefix = s['name'].split('(')[0].strip()
                p_lower = s_prefix.lower()
                if len(s_prefix) >= 3 and any(k in p_lower for k in ('khung', 'cum', 'cụm', 'kết cấu', 'ket cau')) and not any(k in p_lower for k in ('m.', 'cường', 'cuong', 'designer', 'người', 'nguoi', 'drafter')):
                    assembly_titles.add(s_prefix)
        for sheet in sheets:
            s_title = sheet.get('name', '').split('(')[0].strip()
            if s_title and s_title in assembly_titles:
                wanted.add(sheet['id'])
        product_codes = set()
        for s in sheets:
            if s['id'] in wanted:
                s_text = f"{s.get('name') or ''} {s.get('title') or ''} {' '.join(s.get('texts', []))}"
                for code in re.findall(r'[A-Za-z0-9]+-[A-Za-z0-9]+-[A-Za-z0-9]+|\b\d+\.\d+\.\d+(?:\.\d+)?\b', s_text):
                    if not re.match(r'^9\.\d+\.', code):
                        product_codes.add(code)
        if product_codes:
            for s in sheets:
                s_text = f"{s.get('name') or ''} {s.get('title') or ''} {' '.join(s.get('texts', []))}"
                if any(code in s_text for code in product_codes):
                    s_lower = s_text.lower()
                    if any(k in s_lower for k in ('steel', 'base', 'khung', 'cum', 'cụm', 'm06', 'san pham', 'sản phẩm')):
                        wanted.add(s['id'])
        # Match explicit transition with Vietnamese verbs: thanh, sang, thành, ->, den, đến, bang, bằng, ve, về, xuong, len
        num_match = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|thành|->|den|đến|bang|bằng|ve|về|xuong|len)\s*(\d+(?:[.,]\d+)?)', normalized(request))
        old_val_cand = None
        if num_match:
            old_val_cand = num_match.group(1).replace(',', '.')
        else:
            rel_m = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:tang|tăng|keo dai|kéo dài|giam|giảm|cat bot|cắt bớt|them|thêm|bot|bớt)', normalized(request))
            if rel_m:
                old_val_cand = rel_m.group(1).replace(',', '.')
            else:
                m_single = re.search(r'(?:kich thuoc|chieu dai|chieu cao|chieu rong|chieu day|do day|ct|chi tiet)\s*(\d+(?:[.,]\d+)?)', normalized(request))
                if m_single:
                    old_val_cand = m_single.group(1).replace(',', '.')

        if old_val_cand:
            for s in sheets:
                s_name = s.get('name') or ''
                s_title = s.get('title') or ''
                all_s = f"{s_name} {s_title} {' '.join(s.get('texts', []))}"
                if old_val_cand in all_s:
                    wanted.add(s['id'])

        pn_match = re.search(r'(?:chi tiet|ct|stt)\s*(?:so\s*)?([A-Za-z0-9_.-]+)', normalized(request))
        if pn_match:
            pn_target = pn_match.group(1).lower()
            for s in sheets:
                s_name = s.get('name') or ''
                s_title = s.get('title') or ''
                all_s = f"{s_name} {s_title} {' '.join(s.get('texts', []))}".lower()
                if pn_target in all_s:
                    wanted.add(s['id'])
        selected={t["id"] for t in targets};expanded=list(targets);links=[]
        seed_codes_set = set(impact.get('seed_codes', []))

        def _sheet_relevance(s):
            sid = s['id']
            score = 0
            all_s = f"{s.get('name') or ''} {s.get('title') or ''} {' '.join(s.get('texts', []))}"
            if old_val_cand and (f"{old_val_cand}mm" in all_s or old_val_cand in all_s):
                score += 100
            for n in impact['nodes']:
                if n['code'] in seed_codes_set:
                    if sid in n.get('detail_sheets', []):
                        score += 50
                    if any(sid in occ.get('sheet_ids', []) for occ in n.get('bom_occurrences', [])):
                        score += 40
                    if n['code'] in all_s:
                        score += 30
                else:
                    if sid in n.get('detail_sheets', []):
                        score += 45
                    if any(sid in occ.get('sheet_ids', []) for occ in n.get('bom_occurrences', [])):
                        score += 40
            s_lower = all_s.lower()
            if any(k in s_lower for k in ('khung', 'cụm', 'cum', 'tổ hàn', 'to han', 'lắp ráp', 'lap rap', 'xe đẩy', 'xe day')):
                score += 35
            return score

        candidate_sheets = [s for s in sheets if s["id"] in wanted and s["id"] not in selected]
        candidate_sheets.sort(key=_sheet_relevance, reverse=True)

        for sheet in candidate_sheets:
            score = _sheet_relevance(sheet)
            if len(expanded) >= 32 and score < 30:
                break
            codes=[node["code"] for node in impact["nodes"] if sheet["id"] in node["detail_sheets"] or
                   any(sheet['id'] in o['sheet_ids'] for o in node['bom_occurrences']) or
                   any(sheet['id'] in i['sheet_ids'] for i in node.get('native_instances',[]))]
            if not codes and old_val_cand and old_val_cand in f"{sheet.get('name') or ''} {sheet.get('title') or ''} {' '.join(sheet.get('texts', []))}":
                codes = sorted(seed_codes_set)
            reason="Liên kết mã chi tiết/chuỗi ghi chú lắp ghép: "+", ".join(codes)
            if sheet['id'] in row_sources:reason='Cùng hàng có nhãn nguồn '+', '.join(g['label'] for g in selected_rows if sheet['id'] in g['sheet_ids'])+'; đối chiếu hình chiếu/công đoạn trước khi sửa.'
            if sheet['id'] in packaging_sources:reason='Khung đóng gói cùng mã sản phẩm; kiểm tra thùng, lớp đệm, lót góc và pallet theo kích thước sau sửa.'
            if sheet['id'] in stage_sources and not codes:reason='Khung cắt phôi/công đoạn cùng quy cách chi tiết; đối chiếu quy cách trước và sau sửa.'
            if sheet['id'] in review_sources and not codes and sheet['id'] not in stage_sources:reason='Khung lắp ráp cùng mã sản phẩm; đối chiếu ghi chú công đoạn, chưa xác nhận số chi tiết với BOM.'
            if sheet['id'] in assembly_sources:reason='Cùng cây cụm từ bảng kê/STT; kiểm tra các chi tiết liên quan trước khi tính mặt lắp và mốc giữ.'
            expanded.append(dict(sheet,scope_reason=reason));selected.add(sheet["id"])
            links.append({"sheet_id":sheet["id"],"part_codes":codes,"reason":reason})
        # context_for enforces the actual parsed-entity/byte budget. Counting
        # sheets alone rejected small but well-linked assemblies unnecessarily.
        return expanded,links
    match=re.search(r'chi tiet\s*(?:so\s*)?(\d+)\b',normalized(request))
    if not match:return targets,[]
    rows=[row for e in context['entities'] for row in e.get('bom',{}).get('rows',[])
          if row['part_number']==match.group(1)]
    codes={row['part_code'].strip() for row in rows}
    if len(codes)!=1:return targets,[]
    code=codes.pop();base=code.rsplit('.',1)[0]
    pattern=re.compile(r'(?<![\d.])'+re.escape(base)+r'(?:\.\d+)?(?![\d.])')
    selected={t['id'] for t in targets};expanded=list(targets);links=[]
    dependent_codes=set()
    for sheet in sheets:
        texts=[plain(t) for t in sheet.get('texts',[])]
        if any(pattern.search(t) and 'vua khit' in normalized(t) for t in texts):
            dependent_codes.update(t for t in texts if re.fullmatch(r'\d+(?:\.\d+){3}',t))
    for sheet in sheets:
        if sheet['id'] in selected:continue
        texts=[plain(t) for t in sheet.get('texts',[])]
        direct=code in texts
        linked=any(c in texts for c in dependent_codes)
        if not direct and not linked:continue
        reason=('Mã chi tiết trùng dòng BOM '+code) if direct else ('Ghi chú lắp vừa với chi tiết '+base)
        item=dict(sheet,scope_reason=reason)
        expanded.append(item);selected.add(sheet['id'])
        links.append({'sheet_id':sheet['id'],'part_code':code,'reason':reason})
    if len(expanded)>8:
        raise ValueError('Có hơn 8 khung liên quan; cần chọn nhóm công đoạn cụ thể trước khi tạo bản sửa')
    return expanded,links
