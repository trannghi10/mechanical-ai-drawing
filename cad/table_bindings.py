"""Evidence-based links between native cell slots and rendered table text."""


def bind_cells(table,cells,doc):
    from collections import defaultdict
    geometry=doc.blocks.get(table.dxf.get('geometry',''))
    if geometry is None:return []
    text_entities=[e for e in geometry if e.dxftype() in ('MTEXT','TEXT')]
    result=[]
    bound_cells=set()
    bound_handles=set()
    for cell in cells:
        before=cell['raw_text']
        if not before:continue
        matches=[e for e in text_entities if (e.text if e.dxftype()=='MTEXT' else e.dxf.text)==before]
        native=[c for c in cells if c['raw_text']==before]
        matched=None;method=None
        if len(matches)==1 and len(native)==1:
            matched=matches[0];method='unique_exact_text'
        elif len(matches)==len(native) and len(matches)>1:
            indices=[c['index'] for c in native];steps={b-a for a,b in zip(indices,indices[1:])}
            x_values=[e.dxf.insert.x for e in matches]
            y_values=[e.dxf.insert.y for e in matches]
            if len(steps)==1 and max(x_values)-min(x_values)<1e-6 and len(set(round(y,6) for y in y_values))==len(matches):
                ordered=sorted(matches,key=lambda e:e.dxf.insert.y,reverse=True)
                matched=ordered[indices.index(cell['index'])];method='same_column_row_order'
        if matched is not None:
            result.append({'cell_index':cell['index'],'mirror_handle':matched.dxf.handle,
                           'mirror_ref':table.dxf.handle+'/'+matched.dxf.handle,'method':method})
            bound_cells.add(cell['index'])
            bound_handles.add(matched.dxf.handle)

    # Column sequence alignment for remaining repeated cells (e.g., duplicated quantities or parts)
    x_clusters = defaultdict(list)
    for e in text_entities:
        if e.dxf.handle in bound_handles: continue
        x_val = round(e.dxf.insert.x, 1)
        found_k = next((k for k in x_clusters if abs(k - x_val) < 2.0), None)
        if found_k is None: found_k = x_val
        x_clusters[found_k].append(e)

    for col_x, cluster_ents in x_clusters.items():
        ordered_ents = sorted(cluster_ents, key=lambda e: e.dxf.insert.y, reverse=True)
        if not ordered_ents: continue
        for c in cells:
            if c['index'] in bound_cells or not c['raw_text']: continue
            first_txt = ordered_ents[0].text if ordered_ents[0].dxftype()=='MTEXT' else ordered_ents[0].dxf.text
            if c['raw_text'] == first_txt:
                for step in (5, 6, 7, 8, 4, 9, 10, 11, 12):
                    cand_cells = []
                    for i in range(len(ordered_ents)):
                        target_idx = c['index'] + i * step
                        cell_i = next((x for x in cells if x['index'] == target_idx), None)
                        if cell_i is None: break
                        cand_cells.append(cell_i)
                    if len(cand_cells) == len(ordered_ents):
                        texts_match = all(
                            cand['raw_text'] == (ent.text if ent.dxftype()=='MTEXT' else ent.dxf.text)
                            for cand, ent in zip(cand_cells, ordered_ents)
                        )
                        if texts_match:
                            for cand, ent in zip(cand_cells, ordered_ents):
                                if cand['index'] not in bound_cells:
                                    result.append({'cell_index': cand['index'], 'mirror_handle': ent.dxf.handle,
                                                   'mirror_ref': table.dxf.handle+'/'+ent.dxf.handle, 'method': 'col_sequence'})
                                    bound_cells.add(cand['index'])
                                    bound_handles.add(ent.dxf.handle)
                            break
    return result
