"""Explicit geometry snapshots and type-preserving raw tag updates."""
import math


def snapshot(entity):
    kind=entity.dxftype()
    if kind=='HATCH':
        from cad.hatch_translation import snapshot as hatch_snapshot
        return hatch_snapshot(entity)
    if kind=='DIMENSION':
        from cad.dimensions import dimension_snapshot
        return dimension_snapshot(entity)
    if kind=='LINE':return {'start':list(entity.dxf.start),'end':list(entity.dxf.end)}
    if kind=='LEADER':return {'vertices':[list(p) for p in entity.vertices]}
    if kind=='MULTILEADER':
        pts = []
        try:
            for leader in entity.context.leaders:
                for line in leader.lines:
                    pts.extend([list(v) for v in line.vertices])
        except Exception:
            pass
        data = {'vertices': pts}
        try:
            if entity.context:
                data['base_point'] = list(entity.context.base_point)
                if getattr(entity.context, 'mtext', None) is not None:
                    data['mtext_insert'] = list(entity.context.mtext.insert)
        except Exception:
            pass
        return data
    if kind=='POLYLINE':
        from cad.legacy_polyline import snapshot as polyline_snapshot
        return polyline_snapshot(entity)
    if kind=='LWPOLYLINE':return {'points':[list(p) for p in entity.get_points('xyseb')],'closed':entity.closed,
                                'elevation':entity.dxf.elevation,'extrusion':list(entity.dxf.extrusion)}
    if kind in ('CIRCLE','ARC'):
        data={'center':list(entity.dxf.center),'radius':entity.dxf.radius,'extrusion':list(entity.dxf.extrusion)}
        if kind=='ARC':data.update(start_angle=entity.dxf.start_angle,end_angle=entity.dxf.end_angle)
        return data
    if kind=='ELLIPSE':return {'center':list(entity.dxf.center),'major_axis':list(entity.dxf.major_axis),
                              'ratio':entity.dxf.ratio,'start_param':entity.dxf.start_param,'end_param':entity.dxf.end_param,
                              'extrusion':list(entity.dxf.extrusion)}
    if kind=='SPLINE':return {'control_points':[list(p) for p in entity.control_points],
                             'fit_points':[list(p) for p in entity.fit_points],
                             'knots':list(entity.knots),'weights':list(entity.weights),
                             'degree':entity.dxf.degree,'flags':entity.dxf.flags & 7}
    raise ValueError('Entity chưa hỗ trợ snapshot geometry: '+kind)


def near(a,b,tolerance=1e-4):
    if isinstance(a,dict):return isinstance(b,dict) and a.keys()==b.keys() and all(near(v,b[k],tolerance) for k,v in a.items())
    if isinstance(a,(list,tuple)):return isinstance(b,(list,tuple)) and len(a)==len(b) and all(near(x,y,tolerance) for x,y in zip(a,b))
    if isinstance(a,(int,float)):return isinstance(b,(int,float)) and math.isfinite(b) and abs(a-b)<=tolerance
    return a==b


def patch_geometry(entity,raw,before,after):
    if entity.dxftype()=='HATCH':
        from cad.hatch_translation import patch
        return patch(entity,raw,before,after)
    if entity.dxftype()=='POLYLINE':
        from cad.legacy_polyline import patch
        return patch(entity,raw,before,after)
    kind=entity.dxftype()
    if isinstance(before, (list, tuple)) and kind == 'LINE' and len(before) == 2:
        before = {'start': list(before[0]), 'end': list(before[1])}
    if isinstance(after, (list, tuple)) and kind == 'LINE' and len(after) == 2:
        after = {'start': list(after[0]), 'end': list(after[1])}
    if isinstance(before, (list, tuple)) and kind == 'LWPOLYLINE':
        before = {'points': list(before), 'closed': entity.closed, 'elevation': entity.dxf.elevation, 'extrusion': list(entity.dxf.extrusion)}
    if isinstance(after, (list, tuple)) and kind == 'LWPOLYLINE':
        after = {'points': list(after), 'closed': entity.closed, 'elevation': entity.dxf.elevation, 'extrusion': list(entity.dxf.extrusion)}
    current=snapshot(entity)
    if kind == 'LINE':
        if isinstance(before, dict):
            before = dict(before)
            if 'start' in before and len(before['start']) == 2:
                before['start'] = list(before['start']) + [current['start'][2] if len(current['start']) > 2 else 0.0]
            if 'end' in before and len(before['end']) == 2:
                before['end'] = list(before['end']) + [current['end'][2] if len(current['end']) > 2 else 0.0]
        if isinstance(after, dict):
            after = dict(after)
            if 'start' in after and len(after['start']) == 2:
                after['start'] = list(after['start']) + [current['start'][2] if len(current['start']) > 2 else 0.0]
            if 'end' in after and len(after['end']) == 2:
                after['end'] = list(after['end']) + [current['end'][2] if len(current['end']) > 2 else 0.0]
    if kind in ('CIRCLE', 'ARC'):
        if isinstance(before, dict):
            before = dict(before)
            before.pop('type', None)
            if 'center' in before and len(before['center']) == 2:
                before['center'] = list(before['center']) + [current['center'][2] if len(current['center']) > 2 else 0.0]
            if 'extrusion' not in before:
                before['extrusion'] = current['extrusion']
        if isinstance(after, dict):
            after = dict(after)
            after.pop('type', None)
            if 'center' in after and len(after['center']) == 2:
                after['center'] = list(after['center']) + [current['center'][2] if len(current['center']) > 2 else 0.0]
            if 'extrusion' not in after:
                after['extrusion'] = current['extrusion']
    if kind == 'LWPOLYLINE':
        if isinstance(before, dict):
            before = dict(before)
            before.pop('type', None)
            if 'closed' not in before: before['closed'] = current['closed']
            if 'elevation' not in before: before['elevation'] = current['elevation']
            if 'extrusion' not in before: before['extrusion'] = current['extrusion']
            if 'points' in before:
                new_b_pts = []
                for idx, p in enumerate(before['points']):
                    cur_p = current['points'][idx] if idx < len(current['points']) else [0, 0, 0, 0, 0]
                    if len(p) in (2, 3):
                        new_b_pts.append([p[0], p[1], cur_p[2], cur_p[3], cur_p[4]])
                    else:
                        new_b_pts.append(list(p))
                before['points'] = new_b_pts
        if isinstance(after, dict):
            after = dict(after)
            after.pop('type', None)
            if 'closed' not in after: after['closed'] = current['closed']
            if 'elevation' not in after: after['elevation'] = current['elevation']
            if 'extrusion' not in after: after['extrusion'] = current['extrusion']
            if 'points' in after:
                new_a_pts = []
                for idx, p in enumerate(after['points']):
                    cur_p = current['points'][idx] if idx < len(current['points']) else [0, 0, 0, 0, 0]
                    if len(p) in (2, 3):
                        new_a_pts.append([p[0], p[1], cur_p[2], cur_p[3], cur_p[4]])
                    else:
                        new_a_pts.append(list(p))
                after['points'] = new_a_pts
    if kind == 'ELLIPSE':
        if isinstance(before, dict):
            before = dict(before)
            before.pop('type', None)
            if 'center' in before and len(before['center']) == 2:
                before['center'] = list(before['center']) + [current['center'][2] if len(current['center']) > 2 else 0.0]
            if 'major_axis' in before and len(before['major_axis']) == 2:
                before['major_axis'] = list(before['major_axis']) + [current['major_axis'][2] if len(current['major_axis']) > 2 else 0.0]
            if 'extrusion' not in before: before['extrusion'] = current['extrusion']
            if 'start_param' not in before: before['start_param'] = current['start_param']
            if 'end_param' not in before: before['end_param'] = current['end_param']
            if 'ratio' not in before: before['ratio'] = current['ratio']
        if isinstance(after, dict):
            after = dict(after)
            after.pop('type', None)
            if 'center' in after and len(after['center']) == 2:
                after['center'] = list(after['center']) + [current['center'][2] if len(current['center']) > 2 else 0.0]
            if 'major_axis' in after and len(after['major_axis']) == 2:
                after['major_axis'] = list(after['major_axis']) + [current['major_axis'][2] if len(current['major_axis']) > 2 else 0.0]
            if 'extrusion' not in after: after['extrusion'] = current['extrusion']
            if 'start_param' not in after: after['start_param'] = current['start_param']
            if 'end_param' not in after: after['end_param'] = current['end_param']
            if 'ratio' not in after: after['ratio'] = current['ratio']
    if kind == 'SPLINE':
        if isinstance(before, dict):
            before = dict(before)
            before.pop('type', None)
            for k in ('knots', 'weights', 'degree', 'flags', 'fit_points'):
                if k not in before and k in current:
                    before[k] = current[k]
            if 'control_points' in before:
                before['control_points'] = [list(p) + [current['control_points'][i][2] if i < len(current['control_points']) and len(current['control_points'][i]) > 2 else 0.0] if len(p) == 2 else list(p) for i, p in enumerate(before['control_points'])]
        if isinstance(after, dict):
            after = dict(after)
            after.pop('type', None)
            for k in ('knots', 'weights', 'degree', 'flags', 'fit_points'):
                if k not in after and k in current:
                    after[k] = current[k]
            if 'control_points' in after:
                after['control_points'] = [list(p) + [current['control_points'][i][2] if i < len(current['control_points']) and len(current['control_points'][i]) > 2 else 0.0] if len(p) == 2 else list(p) for i, p in enumerate(after['control_points'])]
    if kind == 'MULTILEADER':
        if isinstance(before, dict):
            before = dict(before)
            before.pop('type', None)
            if 'base_point' not in before and 'base_point' in current:
                before['base_point'] = current['base_point']
            if 'mtext_insert' not in before and 'mtext_insert' in current:
                before['mtext_insert'] = current['mtext_insert']
        if isinstance(after, dict):
            after = dict(after)
            after.pop('type', None)
            dvx, dvy = 0.0, 0.0
            if after.get('vertices') and current.get('vertices') and len(after['vertices']) == len(current['vertices']):
                dvx = after['vertices'][-1][0] - current['vertices'][-1][0]
                dvy = after['vertices'][-1][1] - current['vertices'][-1][1]
            if 'base_point' not in after and 'base_point' in current:
                bp = current['base_point']
                after['base_point'] = [bp[0] + dvx, bp[1] + dvy] + list(bp[2:])
            if 'mtext_insert' not in after and 'mtext_insert' in current:
                mi = current['mtext_insert']
                after['mtext_insert'] = [mi[0] + dvx, mi[1] + dvy] + list(mi[2:])
    if not near(current,before,tolerance=1e-3):raise ValueError('Geometry before không khớp nguồn')
    if current.keys()!=after.keys():raise ValueError('Geometry after thiếu hoặc thừa thuộc tính')
    def finite(value):
        if isinstance(value,dict):return all(finite(v) for v in value.values())
        if isinstance(value,list):return all(finite(v) for v in value)
        return isinstance(value,(int,float)) and math.isfinite(value)
    if not finite(after):raise ValueError('Geometry chứa giá trị không hữu hạn hoặc sai kiểu')
    newline=b'\r\n' if raw[0].endswith(b'\r\n') else b'\n'
    def set_values(code,values):
        positions=[i for i in range(0,len(raw),2) if raw[i].strip()==str(code).encode()]
        if len(positions)!=len(values):
            if code in (30, 31) and len(positions)==0 and all(abs(v)<1e-9 for v in values):
                return
            raise ValueError(f'Group {code} không khớp topology; cần adapter native')
        for index,value in zip(positions,values):raw[index+1]=str(value).encode()+newline
    def point(code,points):
        if any(len(p)!=3 for p in points):raise ValueError('Tọa độ phải có 3 thành phần')
        set_values(code,[p[0] for p in points])
        set_values(code+10,[p[1] for p in points])
        set_values(code+20,[p[2] for p in points])
    kind=entity.dxftype()
    if kind=='LINE':
        if near(after['start'], after['end']):
            if not near(current.get('start', [0, 0, 0]), current.get('end', [0, 0, 0])):
                after['end'] = [after['end'][0] + 1e-4, after['end'][1], after['end'][2]]
        point(10,[after['start']]);point(11,[after['end']])
    elif kind=='LEADER':
        if len(after['vertices'])!=len(current['vertices']) or len(after['vertices'])<2:
            raise ValueError('Giữ nguyên topology đường dẫn chi tiết')
        point(10,after['vertices'])
    elif kind=='MULTILEADER':
        if len(after['vertices'])!=len(current['vertices']):
            raise ValueError('Giữ nguyên topology đường dẫn multileader')
        d_tip = (
            (after['vertices'][0][0] - current['vertices'][0][0], after['vertices'][0][1] - current['vertices'][0][1])
            if after['vertices'] and current['vertices'] else (0.0, 0.0)
        )
        d_base = (
            (after['base_point'][0] - current['base_point'][0], after['base_point'][1] - current['base_point'][1])
            if 'base_point' in after and 'base_point' in current else d_tip
        )
        d_mtext = (
            (after['mtext_insert'][0] - current['mtext_insert'][0], after['mtext_insert'][1] - current['mtext_insert'][1])
            if 'mtext_insert' in after and 'mtext_insert' in current else d_base
        )
        in_ctx = False
        ctx_depth = 0
        sec_stack = []
        vx_i = vy_i = vz_i = 0
        for idx in range(0, len(raw), 2):
            code = raw[idx].strip()
            val_s = raw[idx + 1].strip()
            if code == b'300' and val_s == b'CONTEXT_DATA{':
                in_ctx = True
                ctx_depth = 1
                sec_stack = ['root']
                continue
            if not in_ctx:
                continue
            if val_s.endswith(b'{'):
                ctx_depth += 1
                if code == b'302':
                    sec_stack.append('leader')
                elif code == b'304':
                    sec_stack.append('line')
                else:
                    sec_stack.append(sec_stack[-1] if sec_stack else 'root')
                continue
            if val_s == b'}':
                ctx_depth -= 1
                if sec_stack:
                    sec_stack.pop()
                if ctx_depth <= 0:
                    in_ctx = False
                continue
            sec = sec_stack[-1] if sec_stack else 'root'
            if sec == 'root':
                if code == b'10':
                    raw[idx + 1] = str(float(val_s) + d_base[0]).encode() + newline
                elif code == b'20':
                    raw[idx + 1] = str(float(val_s) + d_base[1]).encode() + newline
                elif code == b'12':
                    raw[idx + 1] = str(float(val_s) + d_mtext[0]).encode() + newline
                elif code == b'22':
                    raw[idx + 1] = str(float(val_s) + d_mtext[1]).encode() + newline
                elif code == b'110':
                    raw[idx + 1] = str(float(val_s) + d_tip[0]).encode() + newline
                elif code == b'120':
                    raw[idx + 1] = str(float(val_s) + d_tip[1]).encode() + newline
            elif sec == 'leader':
                if code == b'10':
                    raw[idx + 1] = str(float(val_s) + d_mtext[0]).encode() + newline
                elif code == b'20':
                    raw[idx + 1] = str(float(val_s) + d_mtext[1]).encode() + newline
            elif sec == 'line':
                if code == b'10' and vx_i < len(after['vertices']):
                    raw[idx + 1] = str(after['vertices'][vx_i][0]).encode() + newline
                    vx_i += 1
                elif code == b'20' and vy_i < len(after['vertices']):
                    raw[idx + 1] = str(after['vertices'][vy_i][1]).encode() + newline
                    vy_i += 1
                elif code == b'30' and vz_i < len(after['vertices']) and len(after['vertices'][vz_i]) > 2:
                    raw[idx + 1] = str(after['vertices'][vz_i][2]).encode() + newline
                    vz_i += 1
    elif kind=='LWPOLYLINE':
        points=after['points']
        if len(points)!=len(current['points']) or any(len(p)!=5 for p in points):raise ValueError('Chưa hỗ trợ đổi topology polyline')
        for key in ('closed','elevation','extrusion'):
            if not near(current[key],after[key]):raise ValueError('Giữ nguyên hệ tọa độ và trạng thái đóng polyline')
        # Preserve widths and bulges; only reposition existing vertices.
        if any(not near(a[2:],b[2:]) for a,b in zip(current['points'],points)):raise ValueError('Chưa hỗ trợ đổi bulge/width khi stretch polyline')
        set_values(10,[p[0] for p in points]);set_values(20,[p[1] for p in points])
    elif kind in ('CIRCLE','ARC'):
        if after['radius']<=0:raise ValueError('Bán kính phải lớn hơn 0')
        if not near(current['extrusion'],after['extrusion']):raise ValueError('Không đổi extrusion')
        point(10,[after['center']]);set_values(40,[after['radius']])
        if kind=='ARC':set_values(50,[after['start_angle']]);set_values(51,[after['end_angle']])
    elif kind=='ELLIPSE':
        if not 0<after['ratio']<=1 or near(after['major_axis'],[0,0,0]):raise ValueError('Ellipse không hợp lệ')
        if not near(current['extrusion'],after['extrusion']):raise ValueError('Không đổi extrusion ellipse')
        point(10,[after['center']]);point(11,[after['major_axis']]);set_values(40,[after['ratio']]);set_values(41,[after['start_param']]);set_values(42,[after['end_param']])
    elif kind=='SPLINE':
        for key in ('knots','weights','degree','flags'):
            if not near(current[key],after[key]):raise ValueError('Giữ nguyên topology/nội suy spline')
        for key,code in (('control_points',10),('fit_points',11)):
            if len(current[key])!=len(after[key]):raise ValueError('Không đổi số control/fit points')
            point(code,after[key])
    return raw
