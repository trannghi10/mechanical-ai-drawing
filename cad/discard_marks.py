"""Sheet-sized cancellation slashes, independent of display colour.

A short diagonal can be a mechanical edge.  A long diagonal that crosses a
title frame from one page side to the other is an intentional discard mark.
"""
from ezdxf.math import Matrix44
from cad.catalog import text_of


def single_slash_regions(doc):
    from cad.block_frames import placed_frames,TITLE_WORDS
    from cad.sheets import anchor,inside
    result=[]

    def clipped_segment(a, b, box):
        """Return the visible section of a segment inside a frame rectangle."""
        ax, ay, bx, by = float(a.x), float(a.y), float(b.x), float(b.y)
        dx, dy = bx - ax, by - ay
        points = []
        for x in (box[0], box[2]):
            if abs(dx) > 1e-9:
                t = (x - ax) / dx
                y = ay + t * dy
                if 0 <= t <= 1 and box[1] <= y <= box[3]:
                    points.append((x, y))
        for y in (box[1], box[3]):
            if abs(dy) > 1e-9:
                t = (y - ay) / dy
                x = ax + t * dx
                if 0 <= t <= 1 and box[0] <= x <= box[2]:
                    points.append((x, y))
        if box[0] <= ax <= box[2] and box[1] <= ay <= box[3]:
            points.append((ax, ay))
        if box[0] <= bx <= box[2] and box[1] <= by <= box[3]:
            points.append((bx, by))
        unique = list(dict.fromkeys((round(x, 8), round(y, 8)) for x, y in points))
        if len(unique) < 2:
            return None
        return max(((p, q) for i, p in enumerate(unique) for q in unique[i + 1:]),
                   key=lambda pair: (pair[0][0] - pair[1][0]) ** 2 + (pair[0][1] - pair[1][1]) ** 2)
    for space in doc.layouts:
        frames=list(placed_frames(doc,space));texts=[]
        for e in space:
            t=text_of(e);p=anchor(e)
            if t and p is not None:texts.append((t,p))
        for e in space.query('LWPOLYLINE'):
            if not e.closed or len(e)!=4:continue
            q=list(e.get_points('xyb'))
            if any(p[2] for p in q):continue
            is_orthogonal = True
            for i in range(4):
                dx = abs(q[(i+1)%4][0] - q[i][0])
                dy = abs(q[(i+1)%4][1] - q[i][1])
                if min(dx, dy) > max(0.01 * max(dx, dy), 1.0):
                    is_orthogonal = False
                    break
            if not is_orthogonal:continue
            b=[min(p[0] for p in q),min(p[1] for p in q),max(p[0] for p in q),max(p[1] for p in q)]
            content=[t for t,p in texts if inside(p,b)]
            if any(any(w in t.upper() for w in TITLE_WORDS) for t in content):
                frames.append(dict(id=e.dxf.handle,layout=space.name,bbox=b))
        from cad.block_frames import rectangles
        for handle, points in rectangles(space):
            xs = [float(p[0]) for p in points]
            ys = [float(p[1]) for p in points]
            b = [min(xs), min(ys), max(xs), max(ys)]
            w, h = b[2] - b[0], b[3] - b[1]
            if w >= 100 and h >= 50 and 0.35 < w / h < 3.0:
                if not any(f['bbox'] == b for f in frames):
                    frames.append(dict(id=handle, layout=space.name, bbox=b))

        def segments(entities, matrix, path=(), ancestors=()):
            for e in entities:
                try:
                    layer_name = getattr(e.dxf, 'layer', None)
                    layer = doc.layers.get(layer_name) if layer_name else None
                    if layer and (layer.is_off() or layer.is_frozen()):
                        continue
                    if getattr(e.dxf, 'invisible', 0):
                        continue
                except Exception:
                    pass
                handle = getattr(e.dxf, 'handle', '') or str(id(e))
                ref = '/'.join(path + (handle,))
                kind = e.dxftype()
                pairs = []
                if kind == 'LINE':
                    try:
                        pairs = [(e.dxf.start, e.dxf.end)]
                    except Exception:
                        pairs = []
                elif kind == 'LWPOLYLINE' and not getattr(e, 'closed', False):
                    try:
                        elevation = getattr(e.dxf, 'elevation', 0.0)
                        q = list(e.get_points('xyb'))
                        pairs = [([a[0], a[1], elevation], [b[0], b[1], elevation]) for a, b in zip(q, q[1:]) if not a[2]]
                    except Exception:
                        pairs = []
                elif kind == 'POLYLINE' and not getattr(e, 'is_closed', False):
                    try:
                        q = list(e.points())
                        pairs = list(zip(q, q[1:]))
                    except Exception:
                        pairs = []
                elif kind == 'SPLINE' and getattr(e.dxf, 'degree', 0) == 1:
                    try:
                        q = list(e.control_points)
                        pairs = list(zip(q, q[1:]))
                    except Exception:
                        pairs = []
                elif kind == 'LEADER':
                    try:
                        q = list(e.vertices)
                        pairs = list(zip(q, q[1:]))
                    except Exception:
                        pairs = []
                for a, b in pairs:
                    try:
                        a, b = matrix.transform(a), matrix.transform(b)
                        if (abs(a.x - b.x) > 1e-5 or abs(a.y - b.y) > 1e-5) and ((a.x - b.x)**2 + (a.y - b.y)**2 >= 25.0):
                            yield ref, a, b
                    except Exception:
                        pass
                if kind == 'INSERT' and hasattr(e.dxf, 'name') and e.dxf.name not in ancestors and len(ancestors) < 128:
                    try:
                        block = doc.blocks.get(e.dxf.name)
                        if block is not None:
                            yield from segments(block, e.matrix44() * matrix, path + (handle,), ancestors + (e.dxf.name,))
                    except Exception:
                        pass
        if frames:
            min_fx = min(f['bbox'][0] for f in frames)
            max_fx = max(f['bbox'][2] for f in frames)
            min_fy = min(f['bbox'][1] for f in frames)
            max_fy = max(f['bbox'][3] for f in frames)
        else:
            min_fx = max_fx = min_fy = max_fy = 0
        for ref,a,b in segments(space,Matrix44()):
            if not frames or '/' in ref:
                continue
            seg_min_x, seg_max_x = min(a.x, b.x), max(a.x, b.x)
            seg_min_y, seg_max_y = min(a.y, b.y), max(a.y, b.y)
            if seg_max_x < min_fx or seg_min_x > max_fx or seg_max_y < min_fy or seg_min_y > max_fy:
                continue
            seg_w, seg_h = seg_max_x - seg_min_x, seg_max_y - seg_min_y
            if seg_w < 50 and seg_h < 30:
                continue
            for f in frames:
                box=f['bbox']
                if seg_max_x < box[0] or seg_min_x > box[2] or seg_max_y < box[1] or seg_min_y > box[3]:
                    continue
                w,h=box[2]-box[0],box[3]-box[1]
                if w<100 or h<50 or not .35<w/h<3:continue
                if seg_w < 0.35 * w and seg_h < 0.35 * h:
                    continue
                visible=clipped_segment(a,b,box)
                if visible is None:continue
                p,q=[((v[0]-box[0])/w,(v[1]-box[1])/h) for v in visible]
                span_x = abs(p[0] - q[0])
                span_y = abs(p[1] - q[1])
                mid_y = (p[1] + q[1]) / 2

                # 1. Purely horizontal cancellation mark ("dấu gạch ngang") across sheet:
                # Must cross the main body of the drawing (0.25 <= mid_y <= 0.85),
                # NOT the bottom title block area (rel_y <= 0.22) where standard title block dividers reside.
                is_horizontal_strikethrough = (
                    span_x >= 0.80 and
                    min(p[0], q[0]) <= 0.12 and
                    max(p[0], q[0]) >= 0.88 and
                    (span_y <= 0.06 or seg_h <= max(0.05 * h, 20.0)) and
                    0.25 <= mid_y <= 0.85
                )

                # 2. Slanted strikethrough traversing across the sheet ("dấu gạch chéo ngang toàn bản vẽ"):
                # E.g. cancellation line crossing multiple frames or full frame width with a tilt
                is_slanted_strikethrough = (
                    span_x >= 0.70 and
                    min(p[0], q[0]) <= 0.15 and
                    max(p[0], q[0]) >= 0.85 and
                    span_y >= 0.06 and
                    0.15 <= mid_y <= 0.88
                )

                # 3. Diagonal slashes across corners or major diagonals ("dấu gạch chéo góc/đường chéo"):
                def corner(v):
                    return (0 if v[0] <= .25 else 1 if v[0] >= .75 else -1,
                            0 if v[1] <= .25 else 1 if v[1] >= .75 else -1)
                c, d = corner(p), corner(q)
                opposite_corners = (-1 not in c + d and c[0] != d[0] and c[1] != d[1])
                crosses_horizontal = (min(p[0], q[0]) <= .15 and max(p[0], q[0]) >= .85 and span_x >= .65 and span_y >= .08)
                crosses_vertical = (min(p[1], q[1]) <= .15 and max(p[1], q[1]) >= .85 and span_y >= .65 and span_x >= .08)
                is_diagonal_slash = (
                    max(span_x, span_y) >= .45 and min(span_x, span_y) >= .20 and
                    (opposite_corners or 
                     (crosses_horizontal and span_y >= .25) or 
                     (crosses_vertical and span_x >= .25) or 
                     (span_x >= .50 and span_y >= .50))
                )

                if not (is_horizontal_strikethrough or is_slanted_strikethrough or is_diagonal_slash):
                    continue
                reason = 'sheet_cancellation_strikethrough' if is_horizontal_strikethrough else 'sheet_cancellation_slash'
                region=dict(layout=space.name,bbox=box,reason=reason,mark_ref=ref,frame_id=f['id'])
                if f.get('frame_insert'):region['frame_insert']=f['frame_insert']
                if not any(r['layout']==space.name and r['bbox']==box for r in result):result.append(region)

        # 3. Detect multi-frame / column-spanning X-cross cancellation marks
        diags_in_space = []
        for e in space:
            try:
                layer_name = getattr(e.dxf, 'layer', None)
                layer = doc.layers.get(layer_name) if layer_name else None
                if layer and (layer.is_off() or layer.is_frozen()):
                    continue
                if getattr(e.dxf, 'invisible', 0):
                    continue
            except Exception:
                pass
            if e.dxftype() == 'LINE':
                try:
                    p1, p2 = e.dxf.start, e.dxf.end
                    dx, dy = p2.x - p1.x, p2.y - p1.y
                    if abs(dx) > 150 and abs(dy) > 150:
                        box_d = [min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y)]
                        diags_in_space.append((getattr(e.dxf, 'handle', ''), box_d, dx * dy > 0))
                except Exception:
                    pass
        diags_in_space.sort(key=lambda d: d[1][0])
        for i, (h1, b1, dir1) in enumerate(diags_in_space):
            max_x = b1[0] + max(0.12 * (b1[2] - b1[0]), 50.0)
            for h2, b2, dir2 in diags_in_space[i + 1:]:
                if b2[0] > max_x:
                    break
                if dir1 == dir2:
                    continue
                w1, h1_val = b1[2] - b1[0], b1[3] - b1[1]
                w2, h2_val = b2[2] - b2[0], b2[3] - b2[1]
                tol_x = max(0.12 * min(w1, w2), 50.0)
                tol_y = max(0.12 * min(h1_val, h2_val), 50.0)
                if (abs(b1[0] - b2[0]) <= tol_x and abs(b1[2] - b2[2]) <= tol_x and
                    abs(b1[1] - b2[1]) <= tol_y and abs(b1[3] - b2[3]) <= tol_y):
                    xbox = [min(b1[0], b2[0]), min(b1[1], b2[1]), max(b1[2], b2[2]), max(b1[3], b2[3])]
                    mark_ref = f"{h1}/{h2}"
                    if not any(r['layout'] == space.name and max(abs(a - b) for a, b in zip(r['bbox'], xbox)) < 10 for r in result):
                        result.append(dict(layout=space.name, bbox=xbox, reason='sheet_cancellation_cross', mark_ref=mark_ref))

    return result
