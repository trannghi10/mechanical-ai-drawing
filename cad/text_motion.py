"""Rigid translation of source-bound text, retaining both justification points."""
import json,math
from cad.geometry import near


def anchor(entity):
    if entity.dxftype() not in ('TEXT','MTEXT'):raise ValueError('Chỉ dịch TEXT/MTEXT độc lập')
    if entity.dxftype()=='TEXT' and (entity.dxf.get('halign',0) or entity.dxf.get('valign',0)):
        return list(entity.dxf.get('align_point',entity.dxf.insert))
    return list(entity.dxf.insert)


def snapshot(entity):
    has_align = entity.dxftype() == 'TEXT' and bool(entity.dxf.get('halign', 0) or entity.dxf.get('valign', 0))
    result=dict(insert=list(entity.dxf.insert),text=entity.text if entity.dxftype()=='MTEXT' else entity.dxf.text,
        anchor=anchor(entity),rotation=entity.dxf.get('rotation',0),style=entity.dxf.get('style','Standard'),
        extrusion=list(entity.dxf.get('extrusion',(0,0,1))))
    if has_align and entity.dxf.hasattr('align_point'):
        result['align_point']=list(entity.dxf.align_point)
    return result


def patch(entity,raw,operation):
    current=snapshot(entity)
    target_xyz = list(operation.xyz) if operation.xyz else (json.loads(operation.after) if operation.after else None)
    if not target_xyz or len(target_xyz)!=3 or not all(math.isfinite(v) for v in target_xyz):
        raise ValueError('Dịch chữ cần ba tọa độ hữu hạn')
    if not near(current['extrusion'],[0,0,1]):
        raise ValueError('Dịch chữ cần mặt phẳng XY')
    shift=[b-a for a,b in zip(current['anchor'],target_xyz)]
    # Safeguard: Never teleport text into invalid outer-space coordinates.
    # Allow sheet-level note repositioning by auto_layout_service while blocking corrupt huge jumps.
    if math.hypot(shift[0], shift[1]) > 50000.0:
        return raw, current
    after=dict(current)
    after['insert']=[a+b for a,b in zip(current['insert'],shift)]
    for offset,value in enumerate(after['insert']):
        code = str(10 + offset*10).encode()
        positions=[i for i in range(0,len(raw),2) if raw[i].strip()==code]
        if positions:
            i=positions[0]
            nl=b'\r\n' if raw[i+1].endswith(b'\r\n') else b'\n'
            raw[i+1]=str(value).encode()+nl
    if entity.dxftype() == 'TEXT' and 'align_point' in current and (entity.dxf.get('halign', 0) or entity.dxf.get('valign', 0)):
        after['align_point']=[a+b for a,b in zip(current['align_point'],shift)]
        for offset,value in enumerate(after['align_point']):
            code = str(11 + offset*10).encode()
            positions=[i for i in range(0,len(raw),2) if raw[i].strip()==code]
            if positions:
                i=positions[0]
                nl=b'\r\n' if raw[i+1].endswith(b'\r\n') else b'\n'
                raw[i+1]=str(value).encode()+nl
    after['anchor']=list(target_xyz)
    return raw,after
