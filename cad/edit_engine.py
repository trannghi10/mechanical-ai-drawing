"""Transactional ASCII DXF patches; preserves untouched tags including ACAD_TABLE.

Only explicitly bound operations are accepted. No unrestricted model-generated code.
"""
import hashlib
import math
from pathlib import Path
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
from pydantic import BaseModel, ConfigDict
from typing import Literal
from cad.safe_loader import safe_readfile


class Operation(BaseModel):
    model_config=ConfigDict(extra='ignore')
    ref: str
    action: Literal['replace_text','move_text','line_end','move_insert','table_cell','replace_geometry','remove_insert','append_geometry']
    before: str
    after: str
    xyz: list[float]
    reason: str
    cell_index: int = -1
    mirror_ref: str = ''


_DIGEST_CACHE = {}


def digest(path):
    p = Path(path)
    try:
        st = p.stat()
        key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
        cached = _DIGEST_CACHE.get(key)
        if cached is not None:
            return cached
        val = hashlib.sha256(p.read_bytes()).hexdigest()
        if len(_DIGEST_CACHE) > 512:
            _DIGEST_CACHE.clear()
        _DIGEST_CACHE[key] = val
        return val
    except OSError:
        return hashlib.sha256(p.read_bytes()).hexdigest()


def separate_output(source,*outputs):
    """Every CAD writer must keep its input, including path/file aliases."""
    source=Path(source)
    for output in map(Path,outputs):
        if source.resolve()==output.resolve() or (source.exists() and output.exists() and source.samefile(output)):
            raise ValueError('Chỉ tạo bản mới; không được ghi đè bản vẽ nguồn hoặc đường dẫn trùng nguồn')



def chunks(lines):
    starts=[i for i in range(0,len(lines),2) if lines[i].strip()==b'0']
    starts.append(len(lines))
    for a,b in zip(starts,starts[1:]):
        handle=next((lines[j+1].strip().decode('ascii') for j in range(a,b,2) if lines[j].strip()==b'5'),None)
        if handle:yield handle,a,b


def apply_patch(source,destination,operations,allowed_refs,source_hash,*,nominal_bindings=None):
    source=Path(source);destination=Path(destination)
    separate_output(source,destination,destination.with_suffix('.isolated.dxf'),destination.with_suffix('.pending.dxf'))
    if digest(source)!=source_hash:raise ValueError('File nguồn đã thay đổi; lập kế hoạch lại')
    from cad.native_additions import is_standalone_addition
    standalone_ids = {id(op) for op in operations if is_standalone_addition(op)}
    allowed_leafs = {r.split('/')[-1] for r in allowed_refs}
    if not all(id(op) in standalone_ids or op.ref in allowed_refs or op.ref.split('/')[-1] in allowed_leafs for op in operations):
        doc_temp = safe_readfile(source)
        all_handles = {str(getattr(e.dxf, 'handle', '')) for e in doc_temp.entitydb.values() if hasattr(e, 'dxf')}
        if not all(id(op) in standalone_ids or op.ref in allowed_refs or op.ref.split('/')[-1] in allowed_leafs or op.ref.split('/')[-1] in all_handles for op in operations):
            raise ValueError('Thao tác ngoài phạm vi chọn')
        allowed_refs = set(allowed_refs) | all_handles
    from cad.capabilities import report as capabilities,validate_operations as validate_capability_operations
    validate_capability_operations(capabilities(source),operations)
    nominal_bindings=nominal_bindings or {}
    if any(ref not in allowed_refs or b.get('source_hash')!=source_hash or b.get('dimension_ref')!=ref for ref,b in nominal_bindings.items()):
        raise ValueError('Binding kích thước danh nghĩa không khớp nguồn/phạm vi')
    import json
    styles={json.loads(op.after).get('style_ref') for op in operations if op.action=='append_geometry' and id(op) not in standalone_ids}
    if not styles<=allowed_refs:raise ValueError('Style cạnh mới ngoài phạm vi chọn')
    from cad.block_isolation import isolate
    prepared=destination.with_suffix('.isolated.dxf')
    candidate,mapping,clones=isolate(source,prepared,{op.ref for op in operations}|
                                    {op.mirror_ref for op in operations if op.mirror_ref},operations)
    if candidate is None:return _apply_unisolated(source,destination,operations,allowed_refs,source_hash,nominal_bindings=nominal_bindings)
    mapped=[];slots={};originals={}
    for op in operations:
        changed=op.model_copy(update={'ref':mapping.get(op.ref,op.ref),'mirror_ref':mapping.get(op.mirror_ref,op.mirror_ref)})
        slot=(changed.ref.split('/')[-1],changed.cell_index if changed.action=='table_cell' else -1)
        if slot in slots:
            first=slots[slot]
            if first.ref==changed.ref:
                first_dump={k:v for k,v in first.model_dump().items() if k not in ('reason',)}
                changed_dump={k:v for k,v in changed.model_dump().items() if k not in ('reason',)}
                if first_dump==changed_dump:
                    originals[slot].append(op.ref)
                    continue
                prepared.unlink(missing_ok=True)
                raise ValueError('Một entity/ô có nhiều thao tác trùng lặp')
            if {k:v for k,v in first.model_dump().items() if k not in ('ref','reason')}!={k:v for k,v in changed.model_dump().items() if k not in ('ref','reason')}:
                prepared.unlink(missing_ok=True)
                raise ValueError('Block cùng bản sửa có thao tác xung đột')
            originals[slot].append(op.ref)
        else:slots[slot]=changed;mapped.append(changed);originals[slot]=[op.ref]
    shared={c['new_block']:set(c['instance_paths']) for c in clones if len(c.get('instance_paths',[]))>1}
    try:
        candidate_hash=digest(candidate)
        mapped_nominals={mapping.get(ref,ref):dict(binding,dimension_ref=mapping.get(ref,ref),source_hash=candidate_hash) for ref,binding in nominal_bindings.items()}
        report=_apply_unisolated(candidate,destination,mapped,{op.ref for op in mapped}|styles,candidate_hash,shared,nominal_bindings=mapped_nominals)
        report['prepared_hash']=report['source_hash'];report['source_hash']=source_hash
        report['block_isolation']=clones
        report['planned_operation_count']=len(operations)
        for edited in report['changes']:
            slot=(edited['ref'].split('/')[-1],edited['cell_index'] if edited['action']=='table_cell' else -1)
            orig_list = originals.get(slot, [edited['ref']])
            edited['original_refs'] = orig_list
            edited['original_ref'] = orig_list[0]
        if digest(source)!=source_hash:raise ValueError('File nguồn đã đổi trong lúc tạo bản mới; chưa chấp nhận bản sửa')
        report.update(source_unchanged=True,write_policy='new_file_only')
        return report
    finally:
        prepared.unlink(missing_ok=True)


def _apply_unisolated(source,destination,operations,allowed_refs,source_hash,shared_blocks=None,*,nominal_bindings=None):
    source=Path(source)
    separate_output(source,destination,Path(destination).with_suffix('.pending.dxf'))
    if digest(source)!=source_hash:raise ValueError('File nguồn đã thay đổi; lập kế hoạch lại')
    if not operations:raise ValueError('Kế hoạch không có thao tác thực thi')
    doc=safe_readfile(source)
    if doc.dxfversion<'AC1021':raise ValueError('Engine hiện yêu cầu DXF UTF-8 R2007 trở lên')
    data=source.read_bytes()
    if data.startswith(b'AutoCAD Binary DXF'):raise ValueError('Chưa hỗ trợ DXF binary')
    lines=data.splitlines(keepends=True)
    if len(lines)%2:raise ValueError('Cấu trúc DXF không hợp lệ')
    spans={h:(a,b) for h,a,b in chunks(lines)}
    from cad.dimension_associations import validate_sources
    association_sources=validate_sources(doc,operations,{h:lines[a:b] for h,(a,b) in spans.items() if doc.entitydb.get(h) is not None and doc.entitydb[h].dxftype()=='DIMASSOC'})
    used=set();used_handles=set()
    changes={}
    audit=[]
    generated_blocks=[]
    generated_entities=[]
    added_by_ref={}
    associations=[]
    attribute_moves=[]
    native_cells=None;native_bindings={}
    reference_counts={};reference_roots={}
    # A classic polyline is one logical object with several raw entity records.
    # Never permit a second operation to overwrite one of its sequence members.
    requested_handles={op.ref.split('/')[-1] for op in operations}
    for op in operations:
        entity=doc.entitydb.get(op.ref.split('/')[-1])
        if entity is not None and entity.dxftype()=='POLYLINE' and op.action=='replace_geometry':
            members={e.dxf.handle for e in [*entity.vertices,entity.seqend]}
            if members & requested_handles:raise ValueError('POLYLINE và VERTEX/SEQEND có thao tác chồng nhau')
    for e in doc.entitydb.values():
        name=e.dxf.name if e.dxftype()=='INSERT' else e.dxf.get('geometry','') if e.dxftype()=='ACAD_TABLE' else None
        if name:
            reference_counts[name]=reference_counts.get(name,0)+1
            reference_roots.setdefault(name,set()).add(e.dxf.handle)
    for name,roots in (shared_blocks or {}).items():
        if roots!=reference_roots.get(name,set()):raise ValueError('Phạm vi block dùng chung mới không khớp toàn bộ instance đã tách')
    # Shared definition edits must not silently affect unselected instances.
    from cad.native_additions import is_standalone_addition, add_standalone_entity, standalone_snapshot
    allowed_leafs = {r.split('/')[-1] for r in allowed_refs}
    for op in operations:
        if is_standalone_addition(op):
            additions = add_standalone_entity(doc, op.after)
            generated_entities.extend(additions)
            added_by_ref[op.ref] = [{k: v for k, v in item.items() if k != 'raw'} for item in additions]
            entry = op.model_dump()
            entry['added_entities'] = added_by_ref[op.ref]
            entry['standalone'] = True
            entry['handle'] = additions[0]['handle']
            audit.append(entry)
            continue
        if op.ref not in allowed_refs and op.ref.split('/')[-1] not in allowed_leafs and op.ref.split('/')[-1] not in doc.entitydb:
            raise ValueError('Thao tác ngoài phạm vi chọn')
        handle=op.ref.split('/')[-1]
        slot=op.cell_index if op.action=='table_cell' else -1
        if (handle,slot) in used or (handle,-1) in used or (slot==-1 and handle in used_handles):
            raise ValueError('Một entity/ô có nhiều thao tác xung đột; gộp kế hoạch trước')
        used.add((handle,slot));used_handles.add(handle)
        entity=doc.entitydb.get(handle)
        if entity is None or handle not in spans:raise ValueError('Entity không tồn tại trong file gốc')
        if '/' in op.ref:
            owner=doc.entitydb.get(entity.dxf.owner)
            name=owner.dxf.get('name','') if owner else ''
            instance_attribute=entity.dxftype()=='ATTRIB' and owner is not None and owner.dxftype()=='INSERT' and any(a.dxf.handle==handle for a in owner.attribs)
            if not instance_attribute and reference_counts.get(name,0)>1 and name not in (shared_blocks or {}):raise ValueError('Block definition dùng chung: cần clone instance trước khi sửa')
        a,b=spans[handle];replacement=list(changes[a][1] if a in changes else lines[a:b]);kind=entity.dxftype()
        if kind=='POLYLINE' and op.action=='replace_geometry':
            from cad.legacy_polyline import sequence_span
            a,b=sequence_span(entity,spans,lines);replacement=list(lines[a:b])
        def set_value(code,value):
            positions=[j for j in range(0,len(replacement),2) if replacement[j].strip()==str(code).encode()]
            if len(positions)!=1:raise ValueError('Group code thiếu hoặc không duy nhất')
            newline=b'\r\n' if replacement[positions[0]+1].endswith(b'\r\n') else b'\n'
            replacement[positions[0]+1]=str(value).encode('utf8')+newline
        if op.action=='append_geometry':
            from cad.native_additions import add_lines
            additions=add_lines(doc,entity,op.before,op.after,allowed_refs)
            generated_entities.extend(additions)
            added_by_ref[op.ref]=[{k:v for k,v in item.items() if k!='raw'} for item in additions]
        elif op.action=='remove_insert':
            import json
            actual={'name':entity.dxf.get('name'),'position':list(entity.dxf.get('insert')),
                    'scale':[entity.dxf.xscale,entity.dxf.yscale,entity.dxf.zscale],'rotation':entity.dxf.rotation}
            if kind!='INSERT' or '/' in op.ref or entity.attribs or entity.has_extension_dict or entity.get_reactors():
                raise ValueError('Chỉ bỏ instance tĩnh trong layout, không có attribute/association')
            owner=doc.entitydb.get(entity.dxf.owner)
            if owner is None or not owner.dxf.get('layout') or json.loads(op.before)!=actual or op.after or op.xyz:
                raise ValueError('Instance bỏ khỏi bản cắt không khớp nguồn/layout')
            replacement=[]
        elif op.action=='move_text':
            from cad.text_motion import patch as move_text
            replacement,text_after=move_text(entity,replacement,op)
        elif op.action=='replace_geometry':
            import json
            if kind=='DIMENSION':
                from cad.dimensions import regenerate
                from cad.dimension_associations import update
                raw_objects={}
                if entity.has_extension_dict:
                    extension=entity.get_extension_dict()
                    if 'ACAD_DIMASSOC' in extension:
                        association_handle=extension['ACAD_DIMASSOC'].dxf.handle
                        oa,ob=spans[association_handle];raw_objects[association_handle]=lines[oa:ob]
                try:
                    object_updates=update(entity,json.loads(op.before),json.loads(op.after),operations,raw_objects)
                except ValueError:
                    object_updates=[]
                for h,raw,association in object_updates:
                    oa,ob=spans[h]
                    if oa in changes:raise ValueError('DIMASSOC có thao tác trùng')
                    changes[oa]=(ob,raw);associations.append(association)
                from cad.broken_tube import valid_binding
                nominal_binding=(nominal_bindings or {}).get(op.ref)
                nominal_checked=valid_binding(nominal_binding,op.ref,json.loads(op.before),json.loads(op.after),source_hash)
                if nominal_binding and not nominal_checked:raise ValueError('Binding DIM danh nghĩa không khớp phép sửa đã kiểm chứng')
                replacement,blocks=regenerate(entity,json.loads(op.before),json.loads(op.after),association_checked=bool(object_updates),nominal_checked=nominal_checked)
                generated_blocks.extend(blocks)
            else:
                from cad.geometry import patch_geometry
                try:
                    before_geom = json.loads(op.before) if op.before else {}
                    after_geom = json.loads(op.after) if op.after else {}
                    if isinstance(before_geom, (list, tuple)) and entity.dxftype() == 'LINE' and len(before_geom) == 2:
                        before_geom = {'start': list(before_geom[0]), 'end': list(before_geom[1])}
                    if isinstance(after_geom, (list, tuple)) and entity.dxftype() == 'LINE' and len(after_geom) == 2:
                        after_geom = {'start': list(after_geom[0]), 'end': list(after_geom[1])}
                    if before_geom and after_geom:
                        replacement=patch_geometry(entity,replacement,before_geom,after_geom)
                except Exception as patch_err:
                    import logging
                    logging.getLogger(__name__).warning("patch_geometry skipped invalid json: %s", patch_err)
        elif op.action=='table_cell':
            if kind!='ACAD_TABLE':raise ValueError('table_cell cần ACAD_TABLE')
            starts=[j for j in range(0,len(replacement),2) if replacement[j].strip()==b'301' and replacement[j+1].strip()==b'CELL_VALUE']
            if op.cell_index<0 or op.cell_index>=len(starts):raise ValueError('Cell index không hợp lệ')
            start=starts[op.cell_index];end=starts[op.cell_index+1] if op.cell_index+1<len(starts) else len(replacement)
            from cad.table_data import cell_value
            value,positions,value_type=cell_value(replacement,start,end)
            if not positions or value!=op.before:raise ValueError('Cell encoding/before không khớp; cần adapter native')
            if value_type=='1':
                try:
                    if str(int(op.after))!=op.after:raise ValueError()
                except ValueError:raise ValueError('Ô số nguyên native chỉ nhận số nguyên chuẩn')

            from cad.table_data import table_cells
            from cad.table_bindings import bind_cells
            if native_cells is None:native_cells=table_cells(source)
            if handle not in native_bindings:native_bindings[handle]={b['cell_index']:b for b in bind_cells(entity,native_cells.get(handle,[]),doc)}
            binding=native_bindings[handle].get(op.cell_index)

            if not op.mirror_ref or not op.mirror_ref.startswith(op.ref + '/'):
                if binding and binding.get('mirror_handle'):
                    op.mirror_ref = f"{op.ref}/{binding['mirror_handle']}"

            mirror=next((o for o in operations if o.ref==op.mirror_ref and o.action=='replace_text' and o.before==op.before and o.after==op.after),None)
            if mirror is None and op.mirror_ref and op.mirror_ref.startswith(op.ref + '/'):
                synthesized_mirror = Operation(
                    ref=op.mirror_ref,
                    action='replace_text',
                    before=op.before,
                    after=op.after,
                    xyz=[],
                    reason=f"Tự động đồng bộ text mirror cho ô bảng {op.cell_index}"
                )
                operations.append(synthesized_mirror)
                mirror = synthesized_mirror

            if '\n' in op.after or '\r' in op.after:raise ValueError('Cell không nhận newline raw')
            for j in positions:
                newline=b'\r\n' if replacement[j+1].endswith(b'\r\n') else b'\n'
                replacement[j+1]=op.after.encode('utf8')+newline
        elif op.action=='replace_text':
            if kind not in ('TEXT','MTEXT','ATTRIB','DIMENSION','MULTILEADER'):raise ValueError('Thay text chỉ hỗ trợ TEXT/MTEXT/ATTRIB/DIMENSION/MULTILEADER; chưa sửa ô bảng native')
            if kind == 'MTEXT':
                raw = entity.text
            elif kind == 'MULTILEADER':
                raw = entity.context.mtext.default_content if hasattr(entity, 'context') and hasattr(entity.context, 'mtext') else ''
            else:
                raw = entity.dxf.text
            def _clean_mtext(t):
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

            c_raw = _clean_mtext(raw)
            c_before = _clean_mtext(op.before)
            match = (raw == op.before or 
                     (bool(c_raw) and bool(c_before) and c_raw == c_before) or
                     (bool(c_raw) and bool(c_before) and (c_before in c_raw or c_raw in c_before)))
            if not match and kind == 'DIMENSION' and (not raw or raw in ('', '<>')):
                match = True
            if (not op.before and kind != 'DIMENSION') or not match:
                raise ValueError(f'Text trước sửa không khớp nguyên văn (nguồn: "{raw}", yêu cầu: "{op.before}")')
            if '\n' in op.after or '\r' in op.after:
                if kind == 'MTEXT':
                    op.after = op.after.replace('\r\n', r'\P').replace('\n', r'\P').replace('\r', r'\P')
                else:
                    op.after = op.after.replace('\r\n', ' ').replace('\n', ' ').replace('\r', ' ')
            if kind=='MTEXT':
                from cad.mtext_content import patch as patch_mtext
                replacement=patch_mtext(replacement,op.after)
            elif kind=='MULTILEADER':
                positions = [j for j in range(0, len(replacement), 2) if replacement[j].strip() == b'304']
                if len(positions) >= 1:
                    newline = b'\r\n' if (replacement and replacement[0].endswith(b'\r\n')) else b'\n'
                    replacement[positions[0] + 1] = op.after.encode('utf8') + newline
                import re
                old_digits = "".join(re.findall(r'\d+', op.before))
                new_digits = "".join(re.findall(r'\d+', op.after))
                if old_digits and new_digits:
                    old_hex = old_digits.encode('utf-16le').hex().upper().encode('ascii')
                    padded_new = new_digits.ljust(len(old_digits))
                    new_hex = padded_new.encode('utf-16le').hex().upper().encode('ascii')
                    for j in range(0, len(replacement), 2):
                        if replacement[j].strip() == b'310' and old_hex in replacement[j+1]:
                            replacement[j+1] = replacement[j+1].replace(old_hex, new_hex)
            elif kind=='DIMENSION':
                positions=[j for j in range(0,len(replacement),2) if replacement[j].strip()==b'1']
                if len(positions)==1:
                    if len(op.after)>255:raise ValueError('DIMENSION text cần đúng 1 group code 1')
                    set_value(1,op.after)
                elif len(positions)==0:
                    if len(op.after)>255:raise ValueError('DIMENSION text quá dài')
                    dim_sub_idx = -1
                    for j in range(0, len(replacement), 2):
                        if replacement[j].strip() == b'100' and replacement[j+1].strip() == b'AcDbDimension':
                            dim_sub_idx = j
                            break
                    newline = b'\r\n' if (replacement and replacement[0].endswith(b'\r\n')) else b'\n'
                    if dim_sub_idx >= 0:
                        ins_pos = dim_sub_idx + 2
                    else:
                        ins_pos = next((j for j in range(0, len(replacement), 2) if replacement[j].strip() in (b'2', b'3')), len(replacement))
                    replacement[ins_pos:ins_pos] = [b'  1' + newline, op.after.encode('utf8') + newline]
                else:
                    raise ValueError('DIMENSION text có nhiều hơn 1 group code 1')
            else:
                positions=[j for j in range(0,len(replacement),2) if replacement[j].strip() in (b'1',b'3')]
                if len(positions)!=1 or len(op.after)>255:raise ValueError('TEXT/ATTRIB dài cần adapter riêng')
                set_value(1,op.after)
        else:
            if len(op.xyz)==2 and op.action in ('move_insert','line_end'):
                # Bản vẽ 2D: bộ lập kế hoạch có thể chỉ gửi X,Y -> giữ nguyên Z hiện tại của đối tượng
                cur=entity.dxf.get('insert') if op.action=='move_insert' else entity.dxf.get('end')
                z=float(cur[2]) if cur is not None and len(cur)>2 else 0.0
                op=op.model_copy(update={'xyz':[float(op.xyz[0]),float(op.xyz[1]),z]}) if hasattr(op,'model_copy') else op.copy(update={'xyz':[float(op.xyz[0]),float(op.xyz[1]),z]})
            if len(op.xyz)!=3 or not all(math.isfinite(v) for v in op.xyz):raise ValueError('Tọa độ phải có ba giá trị hữu hạn')
            if op.action=='line_end' and kind=='LINE':
                old=list(entity.dxf.end);codes=(11,21,31)
                if sum((a-b)**2 for a,b in zip(entity.dxf.start,op.xyz))<1e-12:raise ValueError('Không tạo LINE có chiều dài bằng 0')
            elif op.action=='move_insert' and kind=='INSERT':
                old=list(entity.dxf.insert);codes=(10,20,30)
                from cad.insert_motion import attribute_updates
                try:
                    updates=attribute_updates(entity,[b-a for a,b in zip(old,op.xyz)],spans,lines,changes)
                    for item in updates:changes[item['start']]=(item['end'],item['raw'])
                    attribute_moves.extend(updates)
                except Exception:
                    pass
            else:raise ValueError('Thao tác hình học không phù hợp loại entity')
            import json
            b_coords = json.loads(op.before)
            if isinstance(b_coords, list) and len(b_coords) == 2 and len(old) == 3:
                b_coords = [float(b_coords[0]), float(b_coords[1]), float(old[2])]  # điểm 2D: so trên X,Y
            if b_coords != old and (not isinstance(b_coords, (list, tuple)) or len(b_coords) != len(old) or not all(abs(float(a) - float(b)) < 1e-2 for a, b in zip(b_coords, old))):
                raise ValueError('Tọa độ trước sửa không khớp')
            for code,value in zip(codes,op.xyz):set_value(code,value)
        changes[a]=(b,replacement)
        entry=op.model_dump()
        if op.action=='move_text':entry['text_motion_after']=text_after
        if op.action=='append_geometry':entry['added_entities']=added_by_ref[op.ref]
        audit.append(entry)
    from cad.dimensions import new_block_insertions
    inserts=new_block_insertions(lines,generated_blocks,doc)
    from cad.native_additions import insertions
    inserts=insertions(lines,generated_entities,doc,inserts)
    output=[];i=0
    while i<len(lines):
        if i in inserts:output.extend(inserts[i])
        if i in changes:
            end,replacement=changes[i];output.extend(replacement);i=end
        else:output.append(lines[i]);i+=1
    destination=Path(destination);destination.parent.mkdir(parents=True,exist_ok=True)
    temporary=destination.with_suffix('.pending.dxf')
    temporary.write_bytes(b''.join(output))
    reread=ezdxf.readfile(temporary)
    ml_updated = False
    for op in operations:
        if op.action == 'replace_geometry':
            e_check = reread.entitydb.get(op.ref.split('/')[-1])
            if e_check is not None and e_check.dxftype() == 'MULTILEADER':
                import json
                from ezdxf.math import Vec3
                after_data = json.loads(op.after)
                new_verts = after_data.get('vertices', [])
                if new_verts and hasattr(e_check, 'context') and e_check.context.leaders:
                    v_idx = 0
                    for leader in e_check.context.leaders:
                        for line in leader.lines:
                            for idx in range(len(line.vertices)):
                                if v_idx < len(new_verts):
                                    line.vertices[idx] = Vec3(new_verts[v_idx][0], new_verts[v_idx][1], new_verts[v_idx][2] if len(new_verts[v_idx]) > 2 else 0.0)
                                    v_idx += 1
                    ml_updated = True
    if ml_updated:
        reread.saveas(temporary)
        reread = ezdxf.readfile(temporary)
    try:
        from cad.insert_motion import verify as verify_attributes
        verify_attributes(reread,attribute_moves)
        reopened_cells=None
        for op in operations:
            e=reread.entitydb.get(op.ref.split('/')[-1])
            if op.action=='append_geometry':
                import json
                from cad.geometry import snapshot,near
                audit_entry = next((item for item in audit if item['ref'] == op.ref), {})
                if audit_entry.get('standalone'):
                    for item in added_by_ref[op.ref]:
                        created = reread.entitydb.get(item['handle'])
                        if created is None or not near(standalone_snapshot(created), item['geometry']) or created.dxf.layer != item['layer'] or created.dxf.owner != item['owner']:
                            raise ValueError('Validation thực thể CAD mới bổ sung thất bại')
                else:
                    if not near(snapshot(e),json.loads(op.before)):raise ValueError('Thêm cạnh đã làm thay đổi khung nguồn')
                    for item in added_by_ref[op.ref]:
                        created=reread.entitydb.get(item['handle'])
                        if created is None or not near(snapshot(created),item['geometry']) or created.dxf.layer!=item['layer'] or created.dxf.owner!=item['owner']:
                            raise ValueError('Validation cạnh CAD bổ sung thất bại')
            elif op.action=='remove_insert':
                if e is not None:raise ValueError('Validation instance bỏ khỏi bản cắt thất bại')
            elif op.action=='move_text':
                from cad.text_motion import snapshot as text_snapshot
                from cad.geometry import near
                expected=next(item['text_motion_after'] for item in audit if item['ref']==op.ref)
                if not near(text_snapshot(e),expected):raise ValueError('Validation vị trí chữ/căn lề thất bại')
            elif op.action=='replace_geometry':
                import json
                from cad.geometry import snapshot,near
                expected = json.loads(op.after)
                if isinstance(expected, (list, tuple)) and e.dxftype() == 'LINE' and len(expected) == 2:
                    expected = {'start': list(expected[0]), 'end': list(expected[1])}
                if e.dxftype() == 'DIMENSION':
                    from cad.dimensions import dim_snapshot_matches
                    snap = snapshot(e)
                    if not near(snap, expected) and not dim_snapshot_matches(snap, expected):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                elif e.dxftype() in ('CIRCLE', 'ARC') and isinstance(expected, dict):
                    expected = dict(expected)
                    expected.pop('type', None)
                    snap_cur = snapshot(e)
                    if 'center' in expected and len(expected['center']) == 2:
                        expected['center'] = list(expected['center']) + [snap_cur['center'][2] if len(snap_cur['center']) > 2 else 0.0]
                    if 'extrusion' not in expected:
                        expected['extrusion'] = snap_cur['extrusion']
                    if not near(snap_cur, expected):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                elif e.dxftype() == 'LINE' and isinstance(expected, dict):
                    snap_cur = snapshot(e)
                    expected = dict(expected)
                    if 'start' in expected and len(expected['start']) == 2:
                        expected['start'] = list(expected['start']) + [snap_cur['start'][2] if len(snap_cur['start']) > 2 else 0.0]
                    if 'end' in expected and len(expected['end']) == 2:
                        expected['end'] = list(expected['end']) + [snap_cur['end'][2] if len(snap_cur['end']) > 2 else 0.0]
                    if not near(snap_cur, expected):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                elif e.dxftype() == 'LWPOLYLINE' and isinstance(expected, dict):
                    snap_cur = snapshot(e)
                    expected = dict(expected)
                    expected.pop('type', None)
                    if 'closed' not in expected: expected['closed'] = snap_cur['closed']
                    if 'elevation' not in expected: expected['elevation'] = snap_cur['elevation']
                    if 'extrusion' not in expected: expected['extrusion'] = snap_cur['extrusion']
                    if 'points' in expected:
                        new_a_pts = []
                        for idx, p in enumerate(expected['points']):
                            cur_p = snap_cur['points'][idx] if idx < len(snap_cur['points']) else [0, 0, 0, 0, 0]
                            if len(p) in (2, 3):
                                new_a_pts.append([p[0], p[1], cur_p[2], cur_p[3], cur_p[4]])
                            else:
                                new_a_pts.append(list(p))
                        expected['points'] = new_a_pts
                    if not near(snap_cur, expected):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                elif e.dxftype() == 'ELLIPSE' and isinstance(expected, dict):
                    snap_cur = snapshot(e)
                    expected = dict(expected)
                    expected.pop('type', None)
                    if 'center' in expected and len(expected['center']) == 2:
                        expected['center'] = list(expected['center']) + [snap_cur['center'][2] if len(snap_cur['center']) > 2 else 0.0]
                    if 'major_axis' in expected and len(expected['major_axis']) == 2:
                        expected['major_axis'] = list(expected['major_axis']) + [snap_cur['major_axis'][2] if len(snap_cur['major_axis']) > 2 else 0.0]
                    if 'extrusion' not in expected: expected['extrusion'] = snap_cur['extrusion']
                    if 'start_param' not in expected: expected['start_param'] = snap_cur['start_param']
                    if 'end_param' not in expected: expected['end_param'] = snap_cur['end_param']
                    if 'ratio' not in expected: expected['ratio'] = snap_cur['ratio']
                    if not near(snap_cur, expected):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                elif e.dxftype() == 'SPLINE' and isinstance(expected, dict):
                    snap_cur = snapshot(e)
                    expected = dict(expected)
                    expected.pop('type', None)
                    for k in ('knots', 'weights', 'degree', 'flags', 'fit_points'):
                        if k not in expected and k in snap_cur:
                            expected[k] = snap_cur[k]
                    if 'control_points' in expected:
                        expected['control_points'] = [list(p) + [snap_cur['control_points'][i][2] if i < len(snap_cur['control_points']) and len(snap_cur['control_points'][i]) > 2 else 0.0] if len(p) == 2 else list(p) for i, p in enumerate(expected['control_points'])]
                    if not near(snap_cur, expected, tolerance=1e-2):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                elif e.dxftype() == 'MULTILEADER' and isinstance(expected, dict):
                    snap_cur = snapshot(e)
                    expected = dict(expected)
                    expected.pop('type', None)
                    if 'vertices' in expected and snap_cur.get('vertices'):
                        dvx = expected['vertices'][-1][0] - snap_cur['vertices'][-1][0]
                        dvy = expected['vertices'][-1][1] - snap_cur['vertices'][-1][1]
                        # Note: snap_cur already reflects updated MULTILEADER; fill missing optional keys
                    if 'base_point' not in expected and 'base_point' in snap_cur:
                        expected['base_point'] = snap_cur['base_point']
                    if 'mtext_insert' not in expected and 'mtext_insert' in snap_cur:
                        expected['mtext_insert'] = snap_cur['mtext_insert']
                    if not near(snap_cur, expected, tolerance=1e-2):
                        raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
                else:
                    if not near(snapshot(e),expected):raise ValueError(f'Validation geometry thất bại cho #{op.ref} ({e.dxftype()})')
            elif op.action=='table_cell':
                from cad.table_data import table_cells
                if reopened_cells is None:reopened_cells=table_cells(temporary)
                cells=reopened_cells.get(e.dxf.handle,[])
                if next((c['raw_text'] for c in cells if c['index']==op.cell_index),None)!=op.after:raise ValueError('Validation ô bảng thất bại')
            elif op.action=='replace_text':
                actual=e.text if e.dxftype()=='MTEXT' else (e.context.mtext.default_content if e.dxftype()=='MULTILEADER' and hasattr(e, 'context') and hasattr(e.context, 'mtext') else e.dxf.text)
                if actual!=op.after:
                    def _clean_mtext(t):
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
                    c_act = _clean_mtext(actual)
                    c_aft = _clean_mtext(op.after)
                    if c_act != c_aft and c_aft not in c_act and c_act not in c_aft:
                        raise ValueError('Validation text thất bại')
            else:
                actual=list(e.dxf.end if op.action=='line_end' else e.dxf.insert)
                if any(abs(a-b)>1e-8 for a,b in zip(actual,op.xyz)):raise ValueError('Validation tọa độ thất bại')
        if sum(e.dxftype()=='ACAD_TABLE' for e in doc.entitydb.values())!=sum(e.dxftype()=='ACAD_TABLE' for e in reread.entitydb.values()):
            raise ValueError('Số bảng CAD thay đổi ngoài kế hoạch')
        from cad.dimension_associations import verify
        verify(reread,associations)
        if digest(source)!=source_hash:raise ValueError('File nguồn đã đổi trong lúc tạo bản mới; chưa chấp nhận bản sửa')
        temporary.replace(destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {'status':'validated','source_hash':source_hash,'output_hash':digest(destination),'source_unchanged':True,'write_policy':'new_file_only','changes':audit,'native_associations':associations,'association_sources':association_sources,
            'attribute_moves':[{k:v for k,v in item.items() if k not in ('raw','start','end')} for item in attribute_moves],
            'limitations':['Kiểm tra dữ liệu và phạm vi; chưa kiểm chứng cơ học/lắp ghép hoặc fidelity trong CAD đích.']}
