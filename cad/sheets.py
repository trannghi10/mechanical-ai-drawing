"""Heuristic rectangular sheet discovery, distinct from block definitions."""
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
from functools import lru_cache
from pathlib import Path
from ezdxf import bbox
from ezdxf.addons.drawing import Frontend, RenderContext, svg, layout
from ezdxf.addons.drawing.config import Configuration, ColorPolicy, BackgroundPolicy, HatchPolicy
from ezdxf.math import BoundingBox2d
from cad.catalog import text_of, load_document
import cad.renderer_patch

SHEET_VERSION = 34

_LEGEND_KEYWORDS = (
    'tc keo kich thuoc', 'tieu chuan keo kich thuoc',
    'dung cho khung ten', 'tc duong net', 'tieu chuan duong net',
    'standard line', 'khung ten khuon sat', 'khung ten hdcv', 'khung ten mau',
    'vi du', 'lay khuon may', 'go insert', 'nhap ten block',
    'loai vit-bulong', 'loai vit', 'bulong ong canh', 'goc dinh vi', 'chot duc',
    'huong dan', 'lich su thay doi', 'height: 5', 'height: 10', 'height: 15',
    'assy wcut grind pol emd', 'saw mill weld',
    'tem barcode', 'carton 1 of', 'carton 1/1', 'gw lbs', 'gw kgs',
    'destination: patterson', 'tsca title vi'
)


def _is_drafting_legend(texts):
    from bom.reader import normalized
    all_text_norm = " ".join(normalized(t) for t in texts if t)
    if any(k in all_text_norm for k in _LEGEND_KEYWORDS):
        return True
    if len(texts) <= 3 and any(t.strip().lower().startswith('dim') for t in texts):
        return True
    return False


def inside(point, box):
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def red(entity, doc):
    try:
        color = getattr(entity.dxf, 'color', 256)
        rgb = getattr(entity.dxf, 'true_color', None)
        if color == 256:
            layer_name = getattr(entity.dxf, 'layer', None)
            layer = doc.layers.get(layer_name) if layer_name else None
            if layer:
                color = abs(getattr(layer.dxf, 'color', 7))
                rgb = getattr(layer.dxf, 'true_color', rgb)
        if rgb is not None:
            return (rgb >> 16 & 255) > 180 and (rgb >> 8 & 255) < 100 and (rgb & 255) < 100
        return color == 1
    except Exception:
        return False


def excluded_regions(doc):
    result = []
    for space in doc.layouts:
        diagonals = []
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
                segments = [(e.dxf.start, e.dxf.end)]
            elif e.dxftype() == 'LWPOLYLINE':
                points = list(e.get_points('xy'))
                segments = list(zip(points, points[1:]))
            else:
                continue
            is_red = red(e, doc)
            for a,b in segments:
                dx,dy=b[0]-a[0],b[1]-a[1]
                w_seg, h_seg = abs(dx), abs(dy)
                if w_seg < 100 or h_seg < 50:
                    continue
                diagonals.append(([min(a[0],b[0]),min(a[1],b[1]),max(a[0],b[0]),max(a[1],b[1])],dx*dy>0,is_red,e.dxf.handle))
        diagonals.sort(key=lambda d: d[0][0])
        for i,(box,direction,is_red,h1) in enumerate(diagonals):
            max_x = box[0] + max(.05 * (box[2] - box[0]), 25.0)
            for other,opposite,o_red,h2 in diagonals[i+1:]:
                if other[0] > max_x:
                    break
                if direction==opposite:
                    continue
                tol=max(.05*min(box[2]-box[0],box[3]-box[1]),25.0)
                if max(abs(a-b) for a,b in zip(box,other))<=tol:
                    rbox=[min(box[0],other[0]),min(box[1],other[1]),max(box[2],other[2]),max(box[3],other[3])]
                    reason='red_cross' if (is_red or o_red) else 'cross_mark'
                    w_d, h_d = rbox[2] - rbox[0], rbox[3] - rbox[1]
                    if not (is_red or o_red) and not (0.15 < w_d / h_d < 6.0):
                        continue
                    region={'layout':space.name,'bbox':list(map(float,rbox)),'reason':reason,'mark_ref':f"{h1}/{h2}"}
                    if not any(r['layout']==space.name and max(abs(a-b) for a,b in zip(r['bbox'],rbox))<10 for r in result):
                        result.append(region)
    from cad.discard_marks import single_slash_regions
    for s in single_slash_regions(doc):
        if not any(r['layout']==s['layout'] and max(abs(a-b) for a,b in zip(r['bbox'],s['bbox']))<10 for r in result):
            result.append(s)
    result.extend(r for r in _slashed_sheet_groups(doc) if not any(
        q['layout'] == r['layout'] and max(abs(a - b) for a, b in zip(q['bbox'], r['bbox'])) < 10 for q in result))
    return result


def _slashed_sheet_groups(doc):
    """Một khung bao nhiều tờ, gạch chéo đúng từ góc này sang góc kia = bỏ cả cụm, không chỉ tờ mà nét gạch đi qua.
    Khung bao cụm có thể rất dài nên không giới hạn tỉ lệ cạnh như khung của một tờ."""
    from cad.block_frames import placed_frames, rectangles
    out = []
    for space in doc.layouts:
        slashes = []
        for e in space.query('LINE LWPOLYLINE'):
            if e.dxftype() == 'LINE':
                p, q = e.dxf.start, e.dxf.end
            else:
                pts = list(e.get_points('xy'))
                if e.closed or len(pts) != 2:
                    continue
                p, q = pts
            x0, x1 = sorted((float(p[0]), float(q[0])))
            y0, y1 = sorted((float(p[1]), float(q[1])))
            if x1 - x0 < 100 or y1 - y0 < 50:
                continue
            layer = doc.layers.get(e.dxf.layer) if e.dxf.layer in doc.layers else None
            if (layer and (layer.is_off() or layer.is_frozen())) or e.dxf.get('invisible', 0):
                continue
            slashes.append(((x0, y0, x1, y1), e.dxf.handle))
        if not slashes:
            continue
        frames = [f['bbox'] for f in placed_frames(doc, space) if f.get('bbox')]
        for handle, points in rectangles(space):
            box = [min(float(p[0]) for p in points), min(float(p[1]) for p in points),
                   max(float(p[0]) for p in points), max(float(p[1]) for p in points)]
            tol = max(0.01 * min(box[2] - box[0], box[3] - box[1]), 1.0)
            mark = next((h for b, h in slashes if max(abs(u - v) for u, v in zip(b, box)) <= tol), None)
            if mark is None:
                continue
            inner = [f for f in frames if box[0] - tol <= f[0] and f[2] <= box[2] + tol and box[1] - tol <= f[1]
                     and f[3] <= box[3] + tol and (f[2] - f[0]) * (f[3] - f[1]) < 0.9 * (box[2] - box[0]) * (box[3] - box[1])]
            if inner:
                out.append({'layout': space.name, 'bbox': box, 'reason': 'sheet_group_slash', 'mark_ref': mark})
    return out


def discarded(box, space, regions):
    box_w = max(1.0, box[2] - box[0])
    box_h = max(1.0, box[3] - box[1])
    box_area = box_w * box_h
    for r in regions:
        if r['layout'] != space:
            continue
        rb = r['bbox']
        rb_w = max(1.0, rb[2] - rb[0])
        rb_h = max(1.0, rb[3] - rb[1])
        rb_area = rb_w * rb_h
        tol = max(0.02 * min(rb_w, rb_h), 10.0)
        if r.get('reason') in ('sheet_cancellation_slash', 'sheet_cancellation_strikethrough', 'sheet_cancellation_cross'):
            tol = max(tol, .08 * max(rb_w, rb_h), 50.0)
        # 1. rb encloses box - if box is inside a cancellation cross or slash region
        if rb[0] - tol <= box[0] and box[2] <= rb[2] + tol:
            if rb[1] - tol <= box[1] and box[3] <= rb[3] + tol:
                return True
        # 2. X-cross or slash drawn inside frame margins or overlapping substantial area of both
        ix_min = max(box[0], rb[0])
        iy_min = max(box[1], rb[1])
        ix_max = min(box[2], rb[2])
        iy_max = min(box[3], rb[3])
        if ix_max > ix_min and iy_max > iy_min:
            inter_area = (ix_max - ix_min) * (iy_max - iy_min)
            if inter_area / box_area >= 0.70:
                return True
            if inter_area / rb_area >= 0.70 and (rb_w >= 0.45 * box_w and rb_h >= 0.45 * box_h):
                return True
            if inter_area / box_area >= 0.60 and inter_area / rb_area >= 0.40:
                return True
    return False


@lru_cache(maxsize=32)
def _geometry_index(path, space, mtime_ns, size):
    doc=load_document(path)
    cache=bbox.Cache()
    result={}
    if space not in doc.layouts:
        return result
    for e in doc.layouts.get(space):
        try:
            h = getattr(e.dxf, 'handle', None)
            if not h:
                continue
            k = e.dxftype()
            b = None
            if k == 'LINE':
                p1, p2 = e.dxf.start, e.dxf.end
                b = [min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y)]
            elif k in ('CIRCLE', 'ARC'):
                c, r = e.dxf.center, getattr(e.dxf, 'radius', 0.0)
                b = [c.x - r, c.y - r, c.x + r, c.y + r]
            elif k == 'INSERT':
                bounds = bbox.extents([e], fast=True, cache=cache)
                if bounds.has_data:
                    b = [float(bounds.extmin.x), float(bounds.extmin.y), float(bounds.extmax.x), float(bounds.extmax.y)]
                else:
                    ins = e.dxf.insert
                    b = [ins.x, ins.y, ins.x, ins.y]
            elif k == 'LWPOLYLINE':
                pts = list(e.get_points('xy'))
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    b = [min(xs), min(ys), max(xs), max(ys)]
            elif k == 'POLYLINE':
                pts = list(e.points())
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    b = [min(xs), min(ys), max(xs), max(ys)]
            elif k == 'TOLERANCE':
                ins = getattr(e.dxf, 'insert', None)
                if ins is not None:
                    b = [ins.x - 12.0, ins.y - 6.0, ins.x + 28.0, ins.y + 8.0]
            elif k in ('DIMENSION', 'TEXT', 'MTEXT', 'SOLID', 'ELLIPSE', 'SPLINE', 'LEADER', 'MULTILEADER'):
                ins = getattr(e.dxf, 'insert', None) or getattr(e.dxf, 'defpoint', None)
                if ins is not None:
                    b = [ins.x, ins.y, ins.x, ins.y]
            if b is None:
                bounds = bbox.extents([e], fast=True, cache=cache)
                if bounds.has_data:
                    b = [bounds.extmin.x, bounds.extmin.y, bounds.extmax.x, bounds.extmax.y]
            if b is not None:
                result[h] = b
        except (ValueError,TypeError,AttributeError):
            continue
    return result


def geometry_index(path,space):
    source=Path(path).resolve();stat=source.stat()
    return _geometry_index(str(source),space,stat.st_mtime_ns,stat.st_size)


geometry_index.cache_clear=_geometry_index.cache_clear


def overlaps(a,b):
    return a[0]<=b[2] and a[2]>=b[0] and a[1]<=b[3] and a[3]>=b[1]


def anchor(entity):
    for key in ('insert', 'center', 'start', 'defpoint', 'location'):
        value = entity.dxf.get(key) if entity.dxf.is_supported(key) else None
        if value is not None:
            return value
    if entity.dxftype() == 'LWPOLYLINE' and len(entity):
        return entity[0]
    if entity.dxftype() == 'SPLINE':
        points = list(entity.control_points)
        return points[0] if points else None
    return None


# A title block is itself made of CAD primitives, so the mere existence of a
# rectangular border and title text is not enough to call it a drawing.  We
# look for geometry in the usable drawing area, away from the page border and
# the title block along the bottom edge.  This keeps empty A4/A3 templates out
# of the drawing selector while retaining line-only mechanical drawings.
DRAWING_GEOMETRY = {
    'LINE', 'LWPOLYLINE', 'POLYLINE', 'CIRCLE', 'ARC', 'ELLIPSE', 'SPLINE',
    'HATCH', 'INSERT', 'SOLID', 'TRACE', '3DFACE', 'MLINE', 'WIPEOUT',
    'VIEWPORT', 'IMAGE', 'RASTERIMAGE', 'REGION', '3DSOLID', 'BODY', 'MESH',
    'DIMENSION', 'LEADER', 'MULTILEADER', 'TOLERANCE',
}


def mechanical_geometry(space):
    """Return drawable entity extents once per layout for sheet filtering (fast analytical path)."""
    result = []
    for entity in space:
        k = entity.dxftype()
        if k not in DRAWING_GEOMETRY:
            continue
        b = None
        try:
            if k == 'LINE':
                p1, p2 = entity.dxf.start, entity.dxf.end
                b = [min(p1.x, p2.x), min(p1.y, p2.y), max(p1.x, p2.x), max(p1.y, p2.y)]
            elif k in ('CIRCLE', 'ARC'):
                c, r = entity.dxf.center, getattr(entity.dxf, 'radius', 0.0)
                b = [c.x - r, c.y - r, c.x + r, c.y + r]
            elif k == 'INSERT':
                try:
                    bounds = bbox.extents([entity], fast=True)
                    if bounds.has_data:
                        b = [float(bounds.extmin.x), float(bounds.extmin.y), float(bounds.extmax.x), float(bounds.extmax.y)]
                    else:
                        ins = entity.dxf.insert
                        b = [ins.x, ins.y, ins.x, ins.y]
                except Exception:
                    ins = entity.dxf.insert
                    b = [ins.x, ins.y, ins.x, ins.y]
            elif k == 'LWPOLYLINE':
                pts = list(entity.get_points('xy'))
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    b = [min(xs), min(ys), max(xs), max(ys)]
            elif k == 'POLYLINE':
                pts = list(entity.points())
                if pts:
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    b = [min(xs), min(ys), max(xs), max(ys)]
            elif k in ('DIMENSION', 'TEXT', 'MTEXT', 'HATCH', 'SOLID', 'ELLIPSE', 'SPLINE', 'LEADER', 'MULTILEADER'):
                ins = getattr(entity.dxf, 'insert', None) or getattr(entity.dxf, 'defpoint', None)
                if ins is not None:
                    b = [ins.x, ins.y, ins.x, ins.y]
        except Exception:
            pass
        if b is not None:
            result.append((getattr(entity.dxf, 'handle', ''), b))
    return result


def has_mechanical_cad_content(space, box, ignored_handles=(), geometry=None):
    """Return True when a sheet contains real drawing geometry, not its frame or title block."""
    w, h = box[2] - box[0], box[3] - box[1]
    if w <= 0 or h <= 0:
        return False
    # Outer margins: 5% margin to remove outer sheet borders and zone grid ticks
    mx = 0.05 * w
    my = 0.05 * h
    # Title block zone: bottom 16% full-width or bottom-right quadrant (bottom 32% on right 60%)
    tb_x_min = box[0] + 0.40 * w
    tb_y_max = box[1] + 0.32 * h
    bottom_strip_max = box[1] + 0.16 * h
    # Top revision table zone: top 12% on the right half
    rev_y_min = box[3] - 0.12 * h

    ignored = set(ignored_handles)
    active_count = 0
    for handle, entity_box in (mechanical_geometry(space) if geometry is None else geometry):
        if handle in ignored:
            continue
        cx = (entity_box[0] + entity_box[2]) / 2
        cy = (entity_box[1] + entity_box[3]) / 2
        if not (box[0] + mx <= cx <= box[2] - mx and box[1] + my <= cy <= box[3] - my):
            continue
        if cx >= tb_x_min and cy <= tb_y_max:
            continue
        if cy <= bottom_strip_max:
            continue
        if cy >= rev_y_min and cx >= tb_x_min:
            continue
        # A line spanning nearly an entire page is normally a border or zone grid.
        if ((entity_box[2] - entity_box[0]) >= 0.85 * w or
                (entity_box[3] - entity_box[1]) >= 0.85 * h):
            continue
        active_count += 1
        if active_count >= 2:
            return True
    return active_count >= 1


def preview_auxiliary_dynamic_marker(doc, entity, entity_box, sheet_box):
    """Identify tiny line-only anonymous dynamic-block helpers.

    AutoCAD keeps some dynamic block parameter graphics in anonymous ``*U``
    definitions.  They are not printable part geometry, but ezdxf renders
    their SHX-like marker strokes as stray symbols.  A small anonymous block
    can still be a real detail, so this only excludes line/point-only helpers
    whose placed extent is tiny compared with the drawing sheet.
    """
    if entity.dxftype() != 'INSERT' or not str(entity.dxf.get('name', '')).upper().startswith('*U'):
        return False
    block = doc.blocks.get(entity.dxf.name)
    if block is None:
        return False
    members = list(block)
    if not members or len(members) > 12 or any(member.dxftype() not in {'LINE', 'POINT'} for member in members):
        return False
    width, height = entity_box[2] - entity_box[0], entity_box[3] - entity_box[1]
    sheet_width, sheet_height = sheet_box[2] - sheet_box[0], sheet_box[3] - sheet_box[1]
    if sheet_width <= 0 or sheet_height <= 0:
        return False
    return width <= .025 * sheet_width and height <= .025 * sheet_height


def has_sheet_title_block(content):
    """Determine whether candidate rectangular frame content contains a genuine title block (khung tên).

    Distinguishes full drawing sheets (khung bản vẽ) from individual sub-details,
    isolated view clusters (chi tiết nhỏ trong bản vẽ), and packaging/carton stencils.
    """
    import re
    from bom.reader import normalized
    all_text = ' '.join(content).lower()
    norm = normalized(all_text)

    # Exclude packaging stencils and carton labels
    if any(k in norm for k in ('tem barcode', 'carton 1 of', 'carton 1/1', 'gw lbs', 'gw kgs', 'destination:', 'tsca title vi')):
        return False

    # 1. Engineering sign-off / approval in title block
    if any(k in norm for k in (
        'nguoi lap', 'nguoi ve', 'thiet ke', 'kiem tra', 'ky duyet',
        'designer', 'checking', 'approved', 'drawn by', 'checked by', 'approved by'
    )):
        return True

    # 2. Sheet pagination (Số tờ, Tờ xx/yy, Sheet x of y)
    if any(k in norm for k in ('so to', 'st/tst', 'to 0', 'to 1', 'to 2', 'to 3', 'to 4', 'to 5')):
        return True
    if any(re.search(r'\b(?:to|sheet|page)\s*:?\s*\d+\s*/\s*\d+', t, re.I) for t in content):
        return True
    if any(re.search(r'(?<!\d/)\b(\d{2}/\d{2})\b(?!\s*/\s*\d{4})', t) for t in content) and any(k in norm for k in ('ban ve', 'khung', 'drawing', 'scale', 'ty le')):
        return True

    # 3. Drawing / part code label
    if any(k in norm for k in ('ma tp', 'ma btp', 'ma sp', 'ma kh', 'so ban ve', 'dwg no', 'drawing no')):
        return True

    # 4. Drawing classification title
    if any(k in norm for k in (
        'ban ve to', 'ban ve chi tiet', 'ban ve gia cong', 'ban ve lap rap',
        'ban ve khach hang', 'ban ve khuon', 'assembly drawing', 'detail drawing'
    )):
        return True

    # 5. Company + product/project title
    has_co = any(k in norm for k in ('cong ty', 'quoc truong', 'co phan', 'doanh nghiep', 'dntn'))
    has_prod = any(k in norm for k in ('ten san pham', 'ten chi tiet', 'ten ban ve', 'drawing title', 'project', 'du an'))
    if has_co and has_prod:
        return True

    # 6. Assembly / Elevation / General drawing views
    if any(k in norm for k in (
        'front elevation', 'side elevation', 'top view', 'rear elevation', 'general assembly',
        'elevation view', 'section view', 'ban ve tong the', 'hinh chieu dung', 'hinh chieu bang'
    )):
        return True

    # 7. International / SolidWorks / Inventor title blocks (TITLE + SCALE/DATE/REV/DWG)
    if ('title' in norm or 'tieu de' in norm) and any(k in norm for k in ('scale', 'ty le', 'date', 'rev', 'dwg', 'size')):
        return True

    return False


def _crossed_by_geometry(box, axis, value, geo_boxes):
    """Có nét hình nào vắt NGANG qua đường này không. Đường kẻ chia tờ không bao giờ bị hình vẽ cắt qua; cạnh dài của chính sản phẩm
    (cánh cửa, khung) thì có -> không được cắt đôi hình chiếu ở đó. Nét chạy suốt cả vùng là viền giấy, không tính."""
    lo, hi, olo, ohi = box[axis], box[axis + 2], box[1 - axis], box[3 - axis]
    for gb in geo_boxes:
        if gb[axis] < value - 0.3 and gb[axis + 2] > value + 0.3 and gb[1 - axis] < ohi and gb[3 - axis] > olo:
            if gb[axis + 2] - gb[axis] < 0.9 * (hi - lo):
                return True
    return False


def _is_outline_edge(line, lines):
    """Cạnh ngoài của một hình khép kín: ở CẢ hai đầu đều có nét vuông góc nối vào góc và mọi nét đó chỉ đi về một phía. Đường
    chia tờ thì chạm giữa viền, hoặc có nét đi tiếp về cả hai phía."""
    x1, y1, x2, y2 = line
    ax = 0 if abs(x1 - x2) < 0.8 else 1
    sides = []
    for p in ((x1, y1), (x2, y2)):
        here = set()
        for q in lines:
            if q == line:
                continue
            for a, b in (((q[0], q[1]), (q[2], q[3])), ((q[2], q[3]), (q[0], q[1]))):
                if abs(a[0] - p[0]) <= 0.1 and abs(a[1] - p[1]) <= 0.1 and abs(b[ax] - a[ax]) > 1.0 and abs(b[1 - ax] - a[1 - ax]) < 0.8:
                    here.add(1 if b[ax] > a[ax] else -1)
        sides.append(here)
    return len(sides[0]) == 1 and sides[0] == sides[1]


def _split_box_by_dividers(box, lines, depth=0, geo_boxes=()):
    if depth >= 3:
        return [box]
    w = box[2] - box[0]
    h = box[3] - box[1]
    if w < 120.0 or h < 120.0:
        return [box]

    v_divs = []
    h_divs = []
    for x1, y1, x2, y2 in lines:
        if abs(x1 - x2) < 0.8:
            lo_y, hi_y = min(y1, y2), max(y1, y2)
            span_y = min(hi_y, box[3]) - max(lo_y, box[1])
            if box[0] + w * 0.15 < x1 < box[2] - w * 0.15 and span_y >= h * 0.75 and not _crossed_by_geometry(box, 0, x1, geo_boxes) and not (
                    geo_boxes and _is_outline_edge((x1, y1, x2, y2), lines)):
                v_divs.append((abs(x1 - (box[0] + box[2]) * 0.5), x1))
        elif abs(y1 - y2) < 0.8:
            lo_x, hi_x = min(x1, x2), max(x1, x2)
            span_x = min(hi_x, box[2]) - max(lo_x, box[0])
            if box[1] + h * 0.15 < y1 < box[3] - h * 0.15 and span_x >= w * 0.75 and not _crossed_by_geometry(box, 1, y1, geo_boxes) and not (
                    geo_boxes and _is_outline_edge((x1, y1, x2, y2), lines)):
                h_divs.append((abs(y1 - (box[1] + box[3]) * 0.5), y1))

    if v_divs:
        split_x = min(v_divs)[1]
        return _split_box_by_dividers([box[0], box[1], split_x, box[3]], lines, depth + 1, geo_boxes) + _split_box_by_dividers([split_x, box[1], box[2], box[3]], lines, depth + 1, geo_boxes)
    if h_divs:
        split_y = min(h_divs)[1]
        return _split_box_by_dividers([box[0], box[1], box[2], split_y], lines, depth + 1, geo_boxes) + _split_box_by_dividers([box[0], split_y, box[2], box[3]], lines, depth + 1, geo_boxes)
    return [box]


def _auto_partition_unframed_space(space, texts, geometry, dim_points, regions, describe_frame, excluded_boxes=()):
    """Tự động tách các đảo không gian & đường kẻ phân cách cho bản vẽ không có khung chữ nhật chuẩn."""
    from collections import deque

    def _in_excluded(box):
        if not excluded_boxes:
            return False
        cx = (box[0] + box[2]) * 0.5
        cy = (box[1] + box[3]) * 0.5
        bw = max(1e-3, box[2] - box[0])
        bh = max(1e-3, box[3] - box[1])
        b_area = bw * bh
        for eb in excluded_boxes:
            if eb[0] - 5.0 <= cx <= eb[2] + 5.0 and eb[1] - 5.0 <= cy <= eb[3] + 5.0:
                return True
            ix = max(0.0, min(box[2], eb[2]) - max(box[0], eb[0]))
            iy = max(0.0, min(box[3], eb[3]) - max(box[1], eb[1]))
            if ix * iy > 0.20 * min(b_area, max(1e-3, (eb[2] - eb[0]) * (eb[3] - eb[1]))):
                return True
        return False

    # Gom các bounding box hình học + anchor kích thước/chú thích ngoài vùng đã có khung
    boxes = []
    is_geom_box = []
    for _, gb in geometry:
        if gb and (gb[2] - gb[0] > 0.1 or gb[3] - gb[1] > 0.1) and not _in_excluded(gb):
            boxes.append(gb)
            is_geom_box.append(True)
    for dx, dy in dim_points:
        db = [dx - 10.0, dy - 10.0, dx + 10.0, dy + 10.0]
        if not _in_excluded(db):
            boxes.append(db)
            is_geom_box.append(False)
    for _, txt, pt in texts:
        if pt is None or not txt:
            continue
        tb = [float(pt[0]) - 10.0, float(pt[1]) - 10.0, float(pt[0]) + 10.0, float(pt[1]) + 10.0]
        if not _in_excluded(tb):
            boxes.append(tb)
            is_geom_box.append(False)
    if sum(1 for g in is_geom_box if g) < 2:
        return []

    # Bỏ qua đường kẻ bao khổng lồ bắc cầu nhiều vùng (> 8000mm) khi gom đảo, vẫn giữ chi tiết khổ lớn 1:1
    max_single_span = 8000.0
    cell_size = 160.0
    grid = {}
    for i, gb in enumerate(boxes):
        if (gb[2] - gb[0]) > max_single_span or (gb[3] - gb[1]) > max_single_span:
            continue
        gx1, gy1 = int(gb[0] // cell_size), int(gb[1] // cell_size)
        gx2, gy2 = int(gb[2] // cell_size), int(gb[3] // cell_size)
        for gx in range(gx1, gx2 + 1):
            for gy in range(gy1, gy2 + 1):
                grid.setdefault((gx, gy), []).append(i)

    n = len(boxes)
    visited = [False] * n
    islands = []
    gap = 160.0
    for i in range(n):
        if visited[i]:
            continue
        if (boxes[i][2] - boxes[i][0]) > max_single_span or (boxes[i][3] - boxes[i][1]) > max_single_span:
            visited[i] = True
            continue
        visited[i] = True
        q = deque([i])
        ib = list(boxes[i])
        count = 1
        geom_cnt = 1 if is_geom_box[i] else 0
        while q:
            cur = q.popleft()
            ca = boxes[cur]
            gx1, gy1 = int((ca[0] - gap) // cell_size), int((ca[1] - gap) // cell_size)
            gx2, gy2 = int((ca[2] + gap) // cell_size), int((ca[3] + gap) // cell_size)
            for gx in range(gx1, gx2 + 1):
                for gy in range(gy1, gy2 + 1):
                    for j in grid.get((gx, gy), ()):
                        if visited[j]:
                            continue
                        cb = boxes[j]
                        dx = max(0.0, max(ca[0] - cb[2], cb[0] - ca[2]))
                        dy = max(0.0, max(ca[1] - cb[3], cb[1] - ca[3]))
                        if dx <= gap and dy <= gap:
                            visited[j] = True
                            q.append(j)
                            count += 1
                            if is_geom_box[j]:
                                geom_cnt += 1
                            ib[0] = min(ib[0], cb[0]); ib[1] = min(ib[1], cb[1])
                            ib[2] = max(ib[2], cb[2]); ib[3] = max(ib[3], cb[3])
        if geom_cnt >= 2 and count >= 3 and (ib[2] - ib[0]) >= 35.0 and (ib[3] - ib[1]) >= 25.0:
            islands.append([ib[0] - 8.0, ib[1] - 8.0, ib[2] + 8.0, ib[3] + 8.0])

    if not islands:
        return []

    # Thu thập đoạn thẳng cho phép chia theo đường kẻ phân cách
    ortho_lines = []
    for e in space:
        if e.dxftype() == 'LINE':
            s, en = e.dxf.start, e.dxf.end
            ortho_lines.append((float(s.x), float(s.y), float(en.x), float(en.y)))

    islands.sort(key=lambda b: (round(b[0] / 200.0), -b[3]))
    split_boxes = []
    for isl in islands:
        if _in_excluded(isl):
            continue
        isl_texts = [t for _, t, pt in texts if pt is not None and inside(pt, isl) and t]
        if _is_drafting_legend(isl_texts):
            continue
        # Không gian đã có tờ khung thật: vùng còn lại thường là bảng ô mẫu, đường kẻ ô bị nét khác cắt qua vẫn là đường chia
        split_boxes.extend(_split_box_by_dividers(isl, ortho_lines, depth=0,
                                                  geo_boxes=() if excluded_boxes else [gb for _, gb in geometry if gb]))

    results = []
    idx = 1
    is_residual = bool(excluded_boxes)
    for sb in split_boxes:
        if discarded(sb, space.name, regions) or _in_excluded(sb):
            continue
        content = [t for _, t, pt in texts if pt is not None and inside(pt, sb) and t]
        if _is_drafting_legend(content):
            continue
        d_cnt = sum(1 for dx, dy in dim_points if sb[0] <= dx <= sb[2] and sb[1] <= dy <= sb[3])
        g_cnt = sum(1 for _, gb in geometry if sb[0] <= gb[0] and gb[2] <= sb[2] and sb[1] <= gb[1] and gb[3] <= sb[3])
        sb_w, sb_h = sb[2] - sb[0], sb[3] - sb[1]
        clean_lines = [ln.strip() for t in content for ln in t.splitlines() if ln.strip()]
        if is_residual:
            # Ở layout đã có khung chuẩn, chỉ nhận vùng rời thực sự là bản vẽ độc lập (có kích thước + text/khung tên)
            if len(clean_lines) < 2 or sb_w < 120.0 or sb_h < 100.0:
                continue
            if not ((d_cnt >= 1 and g_cnt >= 2) or (has_sheet_title_block(content) and g_cnt >= 2)):
                continue
        elif d_cnt == 0 and g_cnt < 5:
            continue

        # Chọn tiêu đề từ text/code đại diện trong vùng
        best_title = next((ln for ln in clean_lines if len(ln) >= 3 and not ln.lower().startswith(('dim', 'height:'))), '')
        sheet_id = f'region_{space.name}_{idx:02d}'
        raw_sheet = dict(
            id=sheet_id,
            kind='sheet',
            layout=space.name,
            name=best_title or f'Vùng bản vẽ #{idx}',
            texts=content[:30],
            bbox=sb,
            read_status='auto_partitioned',
            warning='Tự động phân vùng bản vẽ theo bố cục & đường kẻ phân cách.',
        )
        desc = describe_frame(raw_sheet)
        if is_residual and (desc.get('category') == 'blank_template' or (not has_sheet_title_block(content) and not desc.get('source_codes') and d_cnt < 2)):
            continue
        desc['category'] = 'drawing'
        if best_title and (not desc.get('name') or desc['name'].startswith('Khung #')):
            desc['name'] = best_title
        results.append(desc)
        idx += 1

    # Nếu chỉ có 1 vùng duy nhất bao trùm tất cả, giữ id rõ ràng nhưng không tạo bản sao thừa
    return results


def discover_sheets(path):
    from cad.block_frames import placed_frames, describe_frame, rectangles
    doc = load_document(str(path))
    sheets = []
    regions = excluded_regions(doc)
    TITLE_KEYWORDS = (
        'CÔNG TY', 'TNHH', 'CỔ PHẦN', 'DOANH NGHIỆP', 'DNTN',
        'TÊN SẢN PHẨM', 'SẢN PHẨM', 'TÊN BẢN VẼ', 'BẢN VẼ', 'KHUNG TÊN', 'KHUNGTEN', 'KHUNG_TEN',
        'DRAWING', 'PROJECT', 'DUNG SAI', 'TIÊU CHUẨN', 'TITLE', 'TITLE_BLOCK',
        'PART NAME', 'PART NO', 'PART NUMBER', 'PART LIST', 'NGƯỜI VẼ', 'THIẾT KẾ', 'KÝ DUYỆT',
        'SỐ BẢN VẼ', 'DWG NO', 'DWG. NO', 'DRAWING NO', 'DATE', 'DESIGN', 'DRAWN', 'CHECKED',
        'APPROVED', 'MATERIAL', 'VẬT LIỆU', 'MÃ SẢN PHẨM',
        'MÃ TP', 'MÃ BTP', 'TỔ PHÔI', 'TỔ HÀN', 'TỔ BẢN LỀ', 'TỔ NHÁM', 'TỜ', 'SỐ TỜ', 'REV', 'STEEL BASE', 'MÃ KH',
        'MODEL', 'SHEET', 'PAGE', 'ST/TST', 'BẢN VẼ TỔ', 'BẢN VẼ CHI TIẾT', 'BẢN VẼ LẮP RÁP', 'LIST VẬT TƯ'
    )
    from bom.reader import normalized
    normalized_titles = tuple(normalized(k) for k in TITLE_KEYWORDS)
    for space in doc.layouts:
        texts = [(e, text_of(e), anchor(e)) for e in space if e.dxftype() in ('TEXT', 'MTEXT')]
        # Also extract attributes of INSERT blocks in space
        for insert in space.query('INSERT'):
            for attrib in getattr(insert, 'attribs', []):
                val = text_of(attrib)
                if val:
                    pt = (attrib.dxf.insert.x, attrib.dxf.insert.y, getattr(attrib.dxf.insert, 'z', 0.0))
                    texts.append((attrib, val, pt))
            block = doc.blocks.get(insert.dxf.name)
            if block and not insert.dxf.name.startswith('*'):
                try:
                    mat = insert.matrix44()
                    for be in block:
                        if be.dxftype() in ('TEXT', 'MTEXT'):
                            val = text_of(be)
                            pt = anchor(be)
                            if val and pt is not None:
                                t_pt = mat.transform(pt)
                                texts.append((be, val, (t_pt.x, t_pt.y, t_pt.z)))
                except Exception:
                    pass

        geometry = mechanical_geometry(space)
        # Pre-index dimension anchors & curves for fast non-title frame verification
        dim_points = []
        for e in space:
            if e.dxftype() in ('DIMENSION', 'ARC_DIMENSION'):
                dp = anchor(e)
                if dp is not None:
                    dim_points.append((float(dp[0]), float(dp[1])))

        # Scan native rectangular borders (LWPOLYLINE, POLYLINE, and connected 4-LINE frames)
        raw_candidates = []
        rejected_boxes = []
        for handle, points in rectangles(space):
            xs = [float(p[0]) for p in points]
            ys = [float(p[1]) for p in points]
            box = [min(xs), min(ys), max(xs), max(ys)]
            if discarded(box, space.name, regions):
                rejected_boxes.append(box)
                continue
            w, h = box[2] - box[0], box[3] - box[1]
            if w < 100 or h < 50:
                if w >= 50 and h >= 35:
                    small_txt = [text for _, text, point in texts if point is not None and inside(point, box) and text]
                    if has_sheet_title_block(small_txt):
                        rejected_boxes.append(box)
                continue
            ratio = w / h if h > 0 else 0
            if not (0.35 < ratio < 3.0):
                continue
            content = [text for _, text, point in texts if point is not None and inside(point, box) and text]
            if _is_drafting_legend(content):
                rejected_boxes.append(box)
                continue
            has_title_kw = has_sheet_title_block(content)
            dim_count = sum(1 for dx, dy in dim_points if box[0] <= dx <= box[2] and box[1] <= dy <= box[3])
            geom_count = sum(
                1 for gh, gb in geometry
                if gh != handle and (box[0] + 1.0 <= gb[0] and gb[2] <= box[2] - 1.0 and box[1] + 1.0 <= gb[1] and gb[3] <= box[3] - 1.0)
            )
            # Accept standard titled frames OR (when drawing has no title blocks) any real CAD frame with dimensions
            if not has_title_kw and not (w >= 180 and h >= 120 and dim_count >= 1):
                if has_title_kw or len(content) >= 5:
                    rejected_boxes.append(box)
                continue
            has_sheet_no = any(any(kw in normalized(t) for kw in ('so to', 'to 0', 'to 1', 'to 2', 'to 3', 'to 4', 'ma tp', 'ten san pham')) for t in content)
            raw_candidates.append({
                'handle': handle,
                'box': box,
                'w': w,
                'h': h,
                'content': content,
                'has_title_kw': has_title_kw,
                'has_sheet_no': has_sheet_no,
                'dim_count': dim_count,
                'geom_count': geom_count,
            })

        # Collect INSERT-owned frames BEFORE filtering raw_candidates so outer wrapper rects enclosing
        # mixed rect + INSERT sheets (e.g. a layout boundary wrapping block frames) are properly detected as containers.
        insert_sheets = []
        for sheet in placed_frames(doc, space):
            box = sheet['bbox']
            if discarded(box, space.name, regions):
                continue
            sheet['texts'] = list(dict.fromkeys(sheet['texts'] + [t for _, t, p in texts if p is not None and inside(p, box) and t]))
            if _is_drafting_legend(sheet['texts']):
                continue
            dim_cnt_ins = sum(1 for dx, dy in dim_points if box[0] <= dx <= box[2] and box[1] <= dy <= box[3])
            if dim_cnt_ins == 0 and not has_mechanical_cad_content(space, box, (sheet.get('frame_insert'),), geometry):
                continue
            desc = describe_frame(sheet)
            if desc.get('category') == 'blank_template':
                continue
            norm_name = normalized(desc.get('name', ''))
            if any(p in norm_name for p in ('part name', 'ten chi tiet', 'customer-name', 'a3-1/1', 'a4-1/1', 'part code', 'khung #')) and not any(k in norm_name for k in ('8.1.', '9.1.', '3.8.', '3.1.', 'cum', 'mr-', 'hw-', 'ct')):
                continue
            # Bỏ qua các bảng quy trình công đoạn mẫu không có đường kích thước nào (vd Saw/Mill/Weld, Assy/Wcut)
            if dim_cnt_ins == 0 and not desc.get('source_codes') and not has_sheet_title_block(sheet['texts']):
                continue
            insert_sheets.append(desc)

        # Deduplicated child pools: only count genuine titled/INSERT sheets as child sheets when detecting
        # outer container wrappers (a single sheet drawing 2 dimensioned rectangular plates inside itself is NOT a container!)
        child_boxes = [c['box'] for c in raw_candidates if c.get('has_title_kw')]
        if not child_boxes:
            child_boxes = [c['box'] for c in raw_candidates]
        for ins_s in insert_sheets:
            ib = ins_s['bbox']
            iw, ih = max(1e-3, ib[2] - ib[0]), max(1e-3, ib[3] - ib[1])
            already = False
            for eb in child_boxes:
                ew, eh = max(1e-3, eb[2] - eb[0]), max(1e-3, eb[3] - eb[1])
                ix = max(0.0, min(ib[2], eb[2]) - max(ib[0], eb[0]))
                iy = max(0.0, min(ib[3], eb[3]) - max(ib[1], eb[1]))
                if ix * iy >= 0.70 * min(iw * ih, ew * eh):
                    already = True
                    break
            if not already:
                child_boxes.append(ib)

        # Count how many distinct child sheets each candidate encloses across BOTH rectangles and INSERT frames
        for c in raw_candidates:
            cb = c['box']
            c_area = c['w'] * c['h']
            distinct_children = []
            for ob in child_boxes:
                ow = max(0.0, ob[2] - ob[0])
                oh = max(0.0, ob[3] - ob[1])
                o_area = ow * oh
                if o_area <= 0 or c_area <= 1.25 * o_area:
                    continue
                if cb[0] - 10 <= ob[0] and cb[1] - 10 <= ob[1] and ob[2] <= cb[2] + 10 and ob[3] <= cb[3] + 10:
                    # Skip concentric inner frame border (inner border margin ~ 1.05..1.35x) and avoid counting duplicate overlapping refs twice
                    if any(
                        max(0.0, min(ob[2], db[2]) - max(ob[0], db[0])) * max(0.0, min(ob[3], db[3]) - max(ob[1], db[1]))
                        >= 0.70 * min(o_area, (db[2] - db[0]) * (db[3] - db[1]))
                        for db in distinct_children
                    ):
                        continue
                    distinct_children.append(ob)
            c['enclosed_count'] = len(distinct_children)

        # Filter candidate rectangles:
        # 1. An outer container enclosing >= 2 distinct sheets is a cluster/assembly boundary, not a leaf sheet.
        # 2. A child rectangle is only dropped as a nested detail view if it has NO title block/sheet number AND its parent encloses only it.
        filtered_rects = []
        for c in raw_candidates:
            if c['enclosed_count'] >= 2:
                continue
            is_nested_detail = False
            cb = c['box']
            for o in raw_candidates:
                if o['handle'] == c['handle']:
                    continue
                ob = o['box']
                if (ob[0] - 10 <= cb[0] and ob[1] - 10 <= cb[1] and
                    cb[2] <= ob[2] + 10 and cb[3] <= ob[3] + 10 and
                    o['w'] * o['h'] > 1.25 * c['w'] * c['h']):
                    if o['enclosed_count'] < 2 and not c['has_sheet_no'] and (o['has_title_kw'] or len(c['content']) < 10):
                        is_nested_detail = True
                        break
            if not is_nested_detail:
                filtered_rects.append(c)

        # First pass: collect real surviving titled sheets (excluding blank templates & dummy blocks)
        titled_layout_sheets = []
        for c in filtered_rects:
            if not c['has_title_kw']:
                continue
            handle, box = c['handle'], c['box']
            if discarded(box, space.name, regions):
                continue
            content = list(c['content'])
            if not has_mechanical_cad_content(space, box, (handle,), geometry):
                continue
            raw_sheet = dict(id=handle, kind='sheet', layout=space.name,
                             bbox=box, texts=content,
                             read_status='needs_confirmation',
                             warning='Khung được nhận diện bằng hình chữ nhật và text khung tên; cần đối chiếu preview.')
            desc = describe_frame(raw_sheet)
            if desc.get('category') == 'blank_template':
                continue
            norm_name = normalized(desc.get('name', ''))
            if any(p in norm_name for p in ('part name', 'ten chi tiet', 'customer-name', 'a3-1/1', 'a4-1/1', 'part code', 'khung #')) and not any(k in norm_name for k in ('8.1.', '9.1.', '3.8.', '3.1.', 'cum', 'mr-', 'hw-', 'ct')):
                continue
            titled_layout_sheets.append(desc)

        for ins_s in insert_sheets:
            box = ins_s['bbox']
            if any(s['layout'] == space.name and max(abs(a - b) for a, b in zip(s['bbox'], box)) < 1e-3 for s in titled_layout_sheets):
                continue
            titled_layout_sheets.append(ins_s)

        if titled_layout_sheets:
            sheets.extend(titled_layout_sheets)
        else:
            # Second pass: drawing has NO company title blocks -> accept real geometric CAD frames (A4/A3/A2...)
            for c in filtered_rects:
                handle, box, w, h = c['handle'], c['box'], c['w'], c['h']
                if not (w >= 180 and h >= 120 and c['dim_count'] >= 1):
                    continue
                if discarded(box, space.name, regions):
                    continue
                content = list(c['content'])
                top_tags = [
                    text.strip() for ent_t, text, point in texts
                    if point is not None and box[0] <= point[0] <= box[2]
                    and box[3] < point[1] <= box[3] + max(65.0, h * 0.25)
                    and 1 <= len(text.strip()) <= 24
                ]
                for tt in top_tags:
                    if tt not in content:
                        content.insert(0, tt)
                if not has_mechanical_cad_content(space, box, (handle,), geometry):
                    continue
                raw_sheet = dict(id=handle, kind='sheet', layout=space.name,
                                 bbox=box, texts=content,
                                 read_status='auto_frame',
                                 warning='Khung bản vẽ nhận diện tự động theo viền hình học và kích thước.')
                desc = describe_frame(raw_sheet)
                desc['category'] = 'drawing'
                codes = desc.get('source_codes') or []
                clean_lines = [ln.strip() for t in content for ln in t.splitlines() if ln.strip() and not ln.strip().lower().startswith(('dim', 'height:'))]
                short_header = next((ln for ln in clean_lines if 2 <= len(ln) <= 10 and ln.isupper() and ln not in codes), '')
                code_lbl = codes[0] if codes else f'#{handle}'
                title_lbl = next((ln for ln in clean_lines if len(ln) >= 6 and code_lbl not in ln and not ln.lower().startswith(('1 set', 'ngày', 'sl'))), '')
                pieces = [p for p in [code_lbl, short_header, title_lbl] if p]
                desc['name'] = ' · '.join(pieces[:3]) if pieces else desc.get('name', f'Khung #{handle}')
                sheets.append(desc)

        # Auto-partition unframed drawings: both when no framed sheets exist AND for residual unframed sheets on mixed layouts
        layout_sheets = [s for s in sheets if s['layout'] == space.name]
        # Only exclude single-sheet boxes + rejected/legend/small-card boxes (do NOT let giant wrapper rects hide unframed sheets)
        existing_boxes = [
            s['bbox'] for s in layout_sheets
            if s.get('bbox') and not any(
                c['handle'] == s.get('id') and c.get('enclosed_count', 0) >= 2 for c in raw_candidates
            )
        ] + rejected_boxes
        for c in raw_candidates:
            if c.get('enclosed_count', 0) < 2 and c.get('box') not in existing_boxes:
                existing_boxes.append(c['box'])
        if len(texts) > 0 or len(list(space)) >= 1:
            partitioned = _auto_partition_unframed_space(
                space, texts, geometry, dim_points, regions, describe_frame,
                excluded_boxes=existing_boxes,
            )
            if partitioned:
                sheets.extend(partitioned)
                layout_sheets.extend(partitioned)

        # Ultimate fallback: if auto-partitioner found nothing (e.g. minimal 2-line DXF), preserve layout extent
        if not layout_sheets and (len(texts) > 0 or len(list(space)) >= 1):
            box = None
            try:
                from ezdxf import bbox
                bounds = bbox.extents(space, fast=True)
                if bounds.has_data:
                    box = [float(bounds.extmin.x), float(bounds.extmin.y), float(bounds.extmax.x), float(bounds.extmax.y)]
            except Exception:
                box = None
            if box is None:
                xs, ys = [], []
                for e in space:
                    for attr in ('start', 'end', 'center', 'insert'):
                        if hasattr(e.dxf, attr):
                            pt = getattr(e.dxf, attr)
                            xs.append(float(pt[0])); ys.append(float(pt[1]))
                    if e.dxftype() == 'LWPOLYLINE':
                        for px, py in e.get_points('xy'):
                            xs.append(float(px)); ys.append(float(py))
                if xs and ys:
                    box = [min(xs), min(ys), max(xs), max(ys)]
            if box is not None:
                try:
                    w, h = box[2] - box[0], box[3] - box[1]
                    has_content = has_mechanical_cad_content(space, box, geometry=geometry) or len(list(space)) >= 1
                    if w > 1.0 and h > 1.0 and not discarded(box, space.name, regions) and has_content:
                        content = [t for _, t, pt in texts if pt is not None and inside(pt, box) and t]
                        sheets.append(dict(
                            id=f'layout_{space.name}',
                            kind='sheet',
                            layout=space.name,
                            name=f'Toàn bộ {space.name}',
                            texts=content,
                            bbox=box,
                            read_status='layout_extent',
                            warning='Toàn bộ layout; không tìm thấy khung tên riêng.'
                        ))
                except Exception:
                    pass

    def are_duplicate_frames(s1, s2):
        if s1.get('layout') != s2.get('layout'):
            return False
        b1, b2 = s1['bbox'], s2['bbox']
        w1, h1 = b1[2] - b1[0], b1[3] - b1[1]
        w2, h2 = b2[2] - b2[0], b2[3] - b2[1]
        if w1 <= 0 or h1 <= 0 or w2 <= 0 or h2 <= 0:
            return False
        ix_min = max(b1[0], b2[0])
        iy_min = max(b1[1], b2[1])
        ix_max = min(b1[2], b2[2])
        iy_max = min(b1[3], b2[3])
        if ix_max > ix_min and iy_max > iy_min:
            inter = (ix_max - ix_min) * (iy_max - iy_min)
            iou = inter / (w1 * h1 + w2 * h2 - inter)
            if iou >= 0.75:
                return True
            diff = max(abs(b1[k] - b2[k]) for k in range(4))
            if diff <= max(0.04 * max(w1, h1), 25.0):
                return True
        return False

    deduped = []
    for s in sheets:
        match_idx = None
        for i, existing in enumerate(deduped):
            if are_duplicate_frames(s, existing):
                match_idx = i
                break
        if match_idx is None:
            deduped.append(s)
        else:
            existing = deduped[match_idx]
            existing['texts'] = list(dict.fromkeys(existing.get('texts', []) + s.get('texts', [])))
            ew, eh = existing['bbox'][2] - existing['bbox'][0], existing['bbox'][3] - existing['bbox'][1]
            sw, sh = s['bbox'][2] - s['bbox'][0], s['bbox'][3] - s['bbox'][1]
            if sw * sh > ew * eh:
                existing['bbox'] = s['bbox']
                existing['id'] = s['id']

    def is_contained_in_larger(inner, outer):
        margin = max(0.02 * max(outer['bbox'][2]-outer['bbox'][0], outer['bbox'][3]-outer['bbox'][1]), 5.0)
        is_inside = (outer['bbox'][0] <= inner['bbox'][0] + margin and
                     outer['bbox'][1] <= inner['bbox'][1] + margin and
                     inner['bbox'][2] <= outer['bbox'][2] + margin and
                     inner['bbox'][3] <= outer['bbox'][3] + margin)
        if not is_inside:
            return False
        outer_area = (outer['bbox'][2] - outer['bbox'][0]) * (outer['bbox'][3] - outer['bbox'][1])
        inner_area = (inner['bbox'][2] - inner['bbox'][0]) * (inner['bbox'][3] - inner['bbox'][1])
        return 1.05 * inner_area < outer_area <= 1.35 * inner_area

    def _encloses_multiple_in_pool(outer, pool):
        distinct_inner = []
        ob = outer['bbox']
        o_area = max(1.0, (ob[2] - ob[0]) * (ob[3] - ob[1]))
        for inner in pool:
            if inner['id'] == outer['id'] or inner.get('layout') != outer.get('layout'):
                continue
            ib = inner['bbox']
            i_area = max(1.0, (ib[2] - ib[0]) * (ib[3] - ib[1]))
            if o_area <= 1.25 * i_area:
                continue
            if inside(ib[:2], ob) and inside(ib[2:], ob):
                if not any(
                    max(0.0, min(ib[2], db[2]) - max(ib[0], db[0])) * max(0.0, min(ib[3], db[3]) - max(ib[1], db[1]))
                    >= 0.70 * min(i_area, (db[2] - db[0]) * (db[3] - db[1]))
                    for db in distinct_inner
                ):
                    distinct_inner.append(ib)
                    if len(distinct_inner) >= 2:
                        return True
        return False

    native = [s for s in deduped if not s.get('detection')]
    native = [s for s in native if not any(t['id'] != s['id'] and t['layout'] == s['layout'] and
                is_contained_in_larger(s, t) for t in native)]
    added = [s for s in deduped if s.get('detection')]
    added = [s for s in added if not any(t['id'] != s['id'] and t['frame_insert'] == s['frame_insert'] and
             is_contained_in_larger(s, t) for t in added)]
    # Only drop an insert_border sheet in favor of a native rect when that native rect represents
    # that SAME single sheet (does NOT enclose multiple distinct sheets and is not a giant container).
    pre_pool = native + added
    native = [s for s in native if not _encloses_multiple_in_pool(s, pre_pool)]
    added = [
        s for s in added
        if not any(
            t['layout'] == s['layout']
            and inside(s['bbox'][:2], t['bbox'])
            and inside(s['bbox'][2:], t['bbox'])
            for t in native
        )
    ]
    for sheet in native:
        if sheet.get('read_status') in ('auto_frame', 'auto_partitioned'):
            continue
        description = describe_frame(dict(sheet))
        sheet['category'] = description['category']; sheet['source_codes'] = description['source_codes']; sheet['name'] = description.get('name', sheet.get('name'))
    combined = native + added

    def encloses_multiple_sheets(outer, pool):
        return _encloses_multiple_in_pool(outer, pool)

    def is_nested_detail_view(inner, outer):
        if inner.get('layout') != outer.get('layout') or inner['id'] == outer['id']:
            return False
        ib, ob = inner['bbox'], outer['bbox']
        ix_min, iy_min = max(ib[0], ob[0]), max(ib[1], ob[1])
        ix_max, iy_max = min(ib[2], ob[2]), min(ib[3], ob[3])
        if ix_max <= ix_min or iy_max <= iy_min:
            return False
        inter = (ix_max - ix_min) * (iy_max - iy_min)
        inner_area = max(1.0, (ib[2] - ib[0]) * (ib[3] - ib[1]))
        outer_area = max(1.0, (ob[2] - ob[0]) * (ob[3] - ob[1]))
        if outer_area > 1.25 * inner_area and inter >= 0.80 * inner_area:
            return True
        return False

    layout_tables = {}
    layout_segs = {}
    for space in doc.layouts:
        tbls = []
        segs = []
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
            k = e.dxftype()
            if k == 'ACAD_TABLE' and hasattr(e.dxf, 'insert'):
                tbls.append((e.dxf.insert.x, e.dxf.insert.y))
            elif k == 'LINE':
                try:
                    segs.append(((e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)))
                except Exception:
                    pass
            elif k == 'LWPOLYLINE' and not getattr(e, 'closed', False):
                try:
                    pts = list(e.get_points('xyb'))
                    for p1, p2 in zip(pts, pts[1:]):
                        if not p1[2]:
                            segs.append(((p1[0], p1[1]), (p2[0], p2[1])))
                except Exception:
                    pass
            elif k == 'POLYLINE' and not getattr(e, 'is_closed', False):
                try:
                    pts = list(e.points())
                    for p1, p2 in zip(pts, pts[1:]):
                        segs.append(((p1[0], p1[1]), (p2[0], p2[1])))
                except Exception:
                    pass
        layout_tables[space.name] = tbls
        layout_segs[space.name] = segs

    def has_free_ends(p1, p2, space_name):
        """Hai đầu nét không nối với nét nào khác: nét gạch bỏ vẽ tay. Cạnh / đường tâm của chi tiết thì có nét nối vào."""
        for p in (p1, p2):
            for q1, q2 in layout_segs.get(space_name, []):
                if (q1, q2) == (p1, p2):
                    continue
                if any(abs(q[0] - p[0]) <= 0.5 and abs(q[1] - p[1]) <= 0.5 for q in (q1, q2)):
                    return False
        return True

    def has_cancellation_slash(box, space_name, frameless=False):
        w, h = box[2] - box[0], box[3] - box[1]
        if w < 100 or h < 50: return False

        for p1, p2 in layout_segs.get(space_name, []):
            min_x, max_x = min(p1[0], p2[0]), max(p1[0], p2[0])
            min_y, max_y = min(p1[1], p2[1]), max(p1[1], p2[1])
            if max_x < box[0] or min_x > box[2] or max_y < box[1] or min_y > box[3]:
                continue
            dx, dy = p2[0] - p1[0], p2[1] - p1[1]
            seg_len_sq = dx * dx + dy * dy
            if seg_len_sq < 25.0:
                continue

            ox1 = max(box[0], min_x)
            ox2 = min(box[2], max_x)
            span_x = (ox2 - ox1) / w
            rel_y = ((min_y + max_y) / 2 - box[1]) / h

            # 1. Horizontal strike-through mark ("dấu gạch ngang"):
            # Spans horizontally >= 80% of frame width, starting and ending near frame margins,
            # nearly horizontal (dy <= max(0.08 * h, 25.0)), and within drawing body (0.25 <= rel_y <= 0.85).
            # Excludes bottom title block divider (rel_y <= 0.22) where standard title block line resides.
            if (span_x >= 0.80 and
                (min_x - box[0]) <= 0.12 * w and
                (box[2] - max_x) <= 0.12 * w and
                abs(dy) <= max(0.08 * h, 25.0) and
                0.25 <= rel_y <= 0.85 and
                # Vùng không có khung tờ ôm sát chính chi tiết: nét ngang dài suốt vùng là cạnh/đường tâm của chi tiết
                not frameless):
                return True

            # 2. Diagonal slashes across the sheet:
            if abs(dx) >= 1e-5 and abs(dy) >= 1e-5:
                t_vals = []
                for bx in (box[0], box[2]):
                    t = (bx - p1[0]) / dx
                    if 0 <= t <= 1 and box[1] - 1e-3 <= p1[1] + t * dy <= box[3] + 1e-3:
                        t_vals.append(t)
                for by in (box[1], box[3]):
                    t = (by - p1[1]) / dy
                    if 0 <= t <= 1 and box[0] - 1e-3 <= p1[0] + t * dx <= box[2] + 1e-3:
                        t_vals.append(t)
                if box[0] <= p1[0] <= box[2] and box[1] <= p1[1] <= box[3]: t_vals.append(0.0)
                if box[0] <= p2[0] <= box[2] and box[1] <= p2[1] <= box[3]: t_vals.append(1.0)
                t_vals = sorted(list(set(t_vals)))
                if len(t_vals) >= 2:
                    cp1 = (p1[0] + t_vals[0] * dx, p1[1] + t_vals[0] * dy)
                    cp2 = (p1[0] + t_vals[-1] * dx, p1[1] + t_vals[-1] * dy)
                    sx = abs(cp2[0] - cp1[0]) / w
                    sy = abs(cp2[1] - cp1[1]) / h
                    if (sx >= 0.70 and sy >= 0.20) or (sy >= 0.70 and sx >= 0.20) or (sx >= 0.45 and sy >= 0.45):
                        if not frameless or has_free_ends(p1, p2, space_name):
                            return True
        return False

    final_sheets = [s for s in combined if not encloses_multiple_sheets(s, combined) and not any(is_nested_detail_view(s, other) for other in combined)]
    final_sheets = [s for s in final_sheets if not has_cancellation_slash(
        s['bbox'], s.get('layout', 'Model'), frameless=s.get('read_status') in ('auto_partitioned', 'layout_extent'))]
    if not final_sheets:
        try:
            msp = doc.modelspace()
            bounds = bbox.extents(msp, fast=True)
            if bounds.has_data:
                box = [float(bounds.extmin.x), float(bounds.extmin.y), float(bounds.extmax.x), float(bounds.extmax.y)]
                content = [t for _, t, pt in [(e, text_of(e), anchor(e)) for e in msp if e.dxftype() in ('TEXT', 'MTEXT')] if t]
                final_sheets.append(dict(
                    id='layout_Model',
                    kind='sheet',
                    layout='Model',
                    name='Bản vẽ chính (ModelSpace)',
                    texts=content[:30],
                    bbox=box,
                    read_status='layout_extent',
                    warning='Tự động tạo khung từ ModelSpace để người dùng luôn chọn và sửa được.'
                ))
        except Exception:
            pass

    return final_sheets


def preserve_legacy_sheets(previous, discovered):
    """Upgrade unchanged uploads without altering their established loose scopes."""
    from cad.block_frames import describe_frame
    result=[]
    additions=[s for s in discovered if s.get('detection')=='insert_border']
    for old in previous:
        if old.get('read_status')=='layout_extent' and any(s['layout']==old['layout'] for s in additions):
            continue
        description=describe_frame(dict(old))
        result.append({**old,'category':description['category'],'source_codes':description['source_codes'],'name':description.get('name',old.get('name'))})
    result.extend(s for s in additions if not any(t['layout']==s['layout'] and
                  inside(s['bbox'][:2],t['bbox']) and inside(s['bbox'][2:],t['bbox']) for t in result))

    def encloses_multiple_sheets(outer, pool):
        count = 0
        for inner in pool:
            if inner['id'] == outer['id'] or inner.get('layout') != outer.get('layout'):
                continue
            if inside(inner['bbox'][:2], outer['bbox']) and inside(inner['bbox'][2:], outer['bbox']):
                count += 1
                if count >= 2:
                    return True
        return False

    return [s for s in result if not encloses_multiple_sheets(s, result)]


def sanitize_titleblock_and_notes(entities):
    """Sanitize title block and note texts to prevent overlaps and alignment issues.
    - Compacts wide tolerance notes (e.g. 'Dung sai độ dày vật liệu', 'YCKT') width factor and height
      so text fits cleanly inside note cells without bleeding into neighbor columns.
    - Aligns author/approver names with adequate left/right padding and column centering so they never jam against border lines.
    """
    import re
    v_lines = []
    h_lines = []
    for e in entities:
        if e.dxftype() == 'LINE':
            x1, y1 = e.dxf.start.x, e.dxf.start.y
            x2, y2 = e.dxf.end.x, e.dxf.end.y
            if abs(x1 - x2) < 0.8 and abs(y1 - y2) > 8.0:
                v_lines.append((x1, min(y1, y2), max(y1, y2)))
            elif abs(y1 - y2) < 0.8 and abs(x1 - x2) > 8.0:
                h_lines.append((y1, min(x1, x2), max(x1, x2)))

    for e in entities:
        if e.dxftype() == 'MTEXT':
            txt = e.text
            is_tolerance = any(k in txt.lower() for k in ['dung sai', 'yckt', '±', '%%p', 'khoan lã', 'bổ xung yckt', 'thêm yckt'])
            is_person = any(k in txt.lower() for k in ['khoa', 'nguyễn', 'nguyen', 'lập', 'tra', 'duyệt', 'người', 'kts', 'ks', 'h anh', 'drawn', 'checked'])
            ins_x = getattr(e.dxf.insert, 'x', 0.0) if hasattr(e.dxf, 'insert') else 0.0
            ins_y = getattr(e.dxf.insert, 'y', 0.0) if hasattr(e.dxf, 'insert') else 0.0
            z_val = getattr(e.dxf.insert, 'z', 0.0) if hasattr(e.dxf, 'insert') else 0.0

            # 1. Compact tolerance / YCKT text so it stays cleanly within its cell
            if is_tolerance:
                cleaned = re.sub(r'\{|\}|\\[^;]+;|%%[A-Za-z0-9]', '', txt)
                clean_plain = re.sub(r'\\[A-Za-z0-9_~^]', '', cleaned).strip()
                lines = [ln.strip() for ln in clean_plain.splitlines() if ln.strip()]
                max_line_len = max([len(ln) for ln in lines] or [len(clean_plain), 20])

                # Find right bounding vertical line to determine available cell width
                right_lines = [vx for vx, vy1, vy2 in v_lines if vx > ins_x and vy1 - 10.0 <= ins_y <= vy2 + 10.0]
                avail_w = (min(right_lines) - ins_x) if right_lines else 150.0

                # Calculate height to guarantee text stays with >= 10mm margin from the right border
                max_h = (avail_w - 12.0) / (max(max_line_len, 20) * 0.90)
                calc_h = max(2.6, min(3.8, max_h))

                if hasattr(e.dxf, 'char_height'):
                    e.dxf.char_height = calc_h
                if hasattr(e.dxf, 'width'):
                    e.dxf.width = max(20.0, avail_w - 8.0)

                # Keep tolerance text at clean margin from left cell border
                left_lines = [vx for vx, vy1, vy2 in v_lines if vx <= ins_x + 1.0 and vy1 - 10.0 <= ins_y <= vy2 + 10.0]
                if left_lines:
                    vx_left = max(left_lines)
                    dist = ins_x - vx_left
                    if -1.0 <= dist < 2.0:
                        e.dxf.insert = (vx_left + 2.5, ins_y, z_val)

            # 2. Check for author/checker names placed directly next to vertical border lines
            elif is_person and hasattr(e.dxf, 'insert') and v_lines:
                left_lines = [vx for vx, vy1, vy2 in v_lines if vx <= ins_x + 3.0 and vy1 - 10.0 <= ins_y <= vy2 + 10.0]
                right_lines = [vx for vx, vy1, vy2 in v_lines if vx > ins_x and vy1 - 10.0 <= ins_y <= vy2 + 10.0]
                if left_lines:
                    vx_left = max(left_lines)
                    vx_right = min(right_lines) if right_lines else vx_left + 60.0
                    col_w = vx_right - vx_left

                    if hasattr(e.dxf, 'char_height'):
                        e.dxf.char_height = min(float(e.dxf.char_height or 5.0), 4.2)

                    cleaned = re.sub(r'\{|\}|\\[^;]+;|%%[A-Za-z0-9]', '', txt)
                    clean_name = re.sub(r'\\[A-Za-z0-9_~^]', '', cleaned).strip()
                    est_w = len(clean_name) * float(getattr(e.dxf, 'char_height', 4.0)) * 0.65
                    pad = max(8.0, min(14.0, (col_w - est_w) / 2.0))
                    new_x = vx_left + pad
                    e.dxf.insert = (new_x, ins_y, z_val)

        elif e.dxftype() == 'TEXT':
            txt = e.dxf.text
            ins_x = getattr(e.dxf.insert, 'x', 0.0) if hasattr(e.dxf, 'insert') else 0.0
            ins_y = getattr(e.dxf.insert, 'y', 0.0) if hasattr(e.dxf, 'insert') else 0.0
            if 'Dung sai' in txt or 'dung sai' in txt.lower() or 'YCKT' in txt:
                right_lines = [vx for vx, vy1, vy2 in v_lines if vx > ins_x and vy1 - 10.0 <= ins_y <= vy2 + 10.0]
                avail_w = (min(right_lines) - ins_x) if right_lines else 150.0
                max_h = (avail_w - 12.0) / (max(len(txt), 20) * 0.90)
                calc_h = max(2.6, min(3.8, max_h))
                if hasattr(e.dxf, 'width'):
                    e.dxf.width = min(float(e.dxf.width or 1.0), 0.70)
                if hasattr(e.dxf, 'height'):
                    e.dxf.height = calc_h


def render_sheet(path, sheet, *, render_box=None, include_annotations=True):
    doc = load_document(str(path))
    box = render_box or sheet['bbox']
    entities = []
    temporary = []
    bounds=geometry_index(str(path),sheet['layout'])
    for entity in list(doc.layouts.get(sheet['layout'])):
        if not include_annotations and entity.dxftype() in ('DIMENSION','TEXT','MTEXT','LEADER','MLEADER','ACAD_TABLE'):
            continue
        point = anchor(entity)
        extent=bounds.get(entity.dxf.handle)
        if not ((extent is not None and overlaps(extent,box)) or (point is not None and inside(point,box))):
            continue
        if extent is not None and preview_auxiliary_dynamic_marker(doc, entity, extent, box):
            continue
        if entity.dxftype() == 'ACAD_TABLE':
            name = entity.dxf.get('geometry','')
            if name in doc.blocks:
                entity = doc.modelspace().add_blockref(name,entity.dxf.insert)
                temporary.append(entity)
        entities.append(entity)
    # Never destructively mutate entity char_height or coordinates during SVG rendering;
    # let CAD drawing text render at its authentic engineered size and position.
    backend = svg.SVGBackend()
    frontend = Frontend(RenderContext(doc),backend,config=Configuration(
        color_policy=ColorPolicy.COLOR,background_policy=BackgroundPolicy.WHITE,
        hatch_policy=HatchPolicy.NORMAL,min_hatch_line_distance=0.1))
    # draw_entities does not initialize the backend background like draw_layout.
    frontend.set_background('#ffffff')
    try:
        frontend.draw_entities(entities)
        backend.finalize()
    finally:
        for entity in temporary:
            doc.modelspace().delete_entity(entity)
    w_mm = max(10.0, abs(box[2] - box[0]))
    h_mm = max(10.0, abs(box[3] - box[1]))
    # Keep a small breathing margin around sheet borders so perimeter lines are never clipped by SVG edges,
    # and normalize physical Page size (longest side = 420mm, preserving aspect ratio) so non-scaling strokes
    # stay equally crisp whether a DWG was drafted at 1:1 (420mm), 1:10 (4200mm), or 1:100 (42000mm).
    pad_x = w_mm * 0.015
    pad_y = h_mm * 0.015
    total_w = w_mm + 2.0 * pad_x
    total_h = h_mm + 2.0 * pad_y
    norm_scale = 420.0 / max(total_w, total_h)
    page = layout.Page(total_w * norm_scale, total_h * norm_scale, margins=layout.Margins.all(0))
    raw_svg = backend.get_string(
        page,
        render_box=BoundingBox2d([
            (min(box[0], box[2]) - pad_x, min(box[1], box[3]) - pad_y),
            (max(box[0], box[2]) + pad_x, max(box[1], box[3]) + pad_y),
        ]),
        settings=layout.Settings(fit_page=True, crop_at_margins=False),
    )
    from cad.renderer_patch import enhance_svg_stroke_weights
    return enhance_svg_stroke_weights(raw_svg)

