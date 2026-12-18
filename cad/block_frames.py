"""Find sheet borders owned by INSERTs; surrounding CAD stays in layout space."""
import re

from ezdxf.math import Matrix44
from cad.catalog import text_of

TITLE_WORDS = (
    'CÔNG TY', 'TÊN SẢN PHẨM', 'KHUNG TÊN', 'KHUNGTEN', 'KHUNG_TEN', 'BẢN VẼ', 'DRAWING', 'TITLE', 'PROJECT',
    'TITLE_BLOCK', 'NGƯỜI VẼ', 'THIẾT KẾ', 'KÝ DUYỆT', 'SỐ BẢN VẼ', 'DWG NO', 'DWG. NO', 'DRAWING NO',
    'SCALE', 'DATE', 'DESIGN', 'DRAWN', 'CHECKED', 'APPROVED', 'MATERIAL', 'VẬT LIỆU', 'CHI TIẾT', 'PART',
    'ASSEMBLY', 'DETAIL', 'MODEL', 'REVISION', 'MÃ SẢN PHẨM', 'MÃ TP', 'MÃ BTP', 'QUY CÁCH', 'KÍCH THƯỚC',
    'A4', 'A3', 'A2', 'A1', 'A0', 'TỜ', 'SHEET', 'PAGE', 'SPECIFICATION',
    'CT', 'CỤM', 'YCKT', 'HDCV', 'DNTN', 'TỔ PHÔI', 'TỔ HÀN', 'TỔ BẢN LỀ', 'TỔ NHÁM', 'KHUNG', 'GIA CÔNG', 'LẮP RÁP', 'MÃ KH', 'ST/TST'
)


def _close_gap_ok(p0, p1, pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
    tol = max(0.015 * span, 5.0)
    return ((p0[0] - p1[0]) ** 2 + (p0[1] - p1[1]) ** 2) ** 0.5 <= tol


def _merge_collinear_spans(segments, corner_tol=4.0):
    """Merge collinear axis-aligned spans (coord -> sorted list of (lo, hi, handle))."""
    merged = {}
    for coord, lo, hi, handle in segments:
        bucket = round(coord * 2.0) / 2.0
        merged.setdefault(bucket, []).append((lo, hi, handle))
    out = {}
    for bucket, spans in merged.items():
        spans.sort(key=lambda x: x[0])
        cur_lo, cur_hi, cur_h = spans[0]
        res = []
        for lo, hi, h in spans[1:]:
            if lo <= cur_hi + corner_tol:
                if hi > cur_hi:
                    cur_hi = hi
            else:
                res.append((cur_lo, cur_hi, cur_h))
                cur_lo, cur_hi, cur_h = lo, hi, h
        res.append((cur_lo, cur_hi, cur_h))
        out[bucket] = res
    return out


def rectangles(entities):
    """Native rectangular polylines, four-LINE borders, and near-closed/split sheet borders."""
    lines = []
    yielded_boxes = []

    def _emit_if_new(handle, pts):
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
        box = (min(xs), min(ys), max(xs), max(ys))
        for eb in yielded_boxes:
            if max(abs(box[i] - eb[i]) for i in range(4)) <= 1.0:
                return False
        yielded_boxes.append(box)
        return True

    for entity in entities:
        kind = entity.dxftype()
        points = None
        if kind == 'LWPOLYLINE':
            pts = list(entity.get_points('xyb'))
            if len(pts) == 4 and (entity.closed or _close_gap_ok(pts[0], pts[3], pts)):
                if not any(abs(p[2]) > 1e-4 for p in pts):
                    points = [(p[0], p[1], 0) for p in pts]
            elif len(pts) == 5 and (entity.closed or _close_gap_ok(pts[0], pts[4], pts[:4])):
                if not any(abs(p[2]) > 1e-4 for p in pts[:4]):
                    points = [(p[0], p[1], 0) for p in pts[:4]]
        elif kind == 'POLYLINE' and (entity.is_closed or len(list(entity.vertices)) in (4, 5)):
            verts = list(entity.vertices)
            if len(verts) == 4:
                pts4 = [list(v.dxf.location)[:3] for v in verts]
                if (entity.is_closed or _close_gap_ok(pts4[0], pts4[3], pts4)) and not any(abs(v.dxf.get('bulge', 0)) > 1e-4 for v in verts):
                    points = pts4
            elif len(verts) == 5:
                pts5 = [list(v.dxf.location)[:3] for v in verts]
                if (entity.is_closed or _close_gap_ok(pts5[0], pts5[4], pts5[:4])) and not any(abs(v.dxf.get('bulge', 0)) > 1e-4 for v in verts[:4]):
                    points = pts5[:4]
        elif kind == 'LINE':
            a, b = entity.dxf.start, entity.dxf.end
            if (a-b).magnitude > 1e-4:
                lines.append((entity.dxf.handle, a, b))
        if points is not None and rectangular(points):
            if _emit_if_new(entity.dxf.handle, points):
                yield entity.dxf.handle, points
    # 1. Exact connected 4-LINE sides
    horizontal, vertical = {}, set()
    h_raw, v_raw = [], []
    key = lambda v: round(float(v) * 2) / 2
    for handle, a, b in lines:
        dx, dy = abs(a.x - b.x), abs(a.y - b.y)
        if dy <= max(0.005 * dx, 0.5) and dx > 10:
            x_lo, x_hi = sorted((float(a.x), float(b.x)))
            y_mid = (float(a.y) + float(b.y)) * 0.5
            ends = (key(x_lo), key(x_hi))
            horizontal.setdefault(ends, []).append((key(y_mid), handle))
            if dx >= 80.0:
                h_raw.append((y_mid, x_lo, x_hi, handle))
        elif dx <= max(0.005 * dy, 0.5) and dy > 10:
            y_lo, y_hi = sorted((float(a.y), float(b.y)))
            x_mid = (float(a.x) + float(b.x)) * 0.5
            vertical.add((key(x_mid), key(y_lo), key(y_hi)))
            if dy >= 80.0:
                v_raw.append((x_mid, y_lo, y_hi, handle))
    for (x1, x2), rows in horizontal.items():
        for i, (y1, handle) in enumerate(rows):
            for y2, _ in rows[i+1:]:
                lo, hi = sorted((y1, y2))
                if hi-lo > 10 and (x1,lo,hi) in vertical and (x2,lo,hi) in vertical:
                    pts = [(x1,lo,0),(x2,lo,0),(x2,hi,0),(x1,hi,0)]
                    if _emit_if_new(handle, pts):
                        yield handle, pts

    # 2. Split / overshot / near-closed sheet-scale 4-LINE borders (w >= 150, h >= 100)
    if h_raw and v_raw:
        h_merged = _merge_collinear_spans(h_raw, corner_tol=4.0)
        v_merged = _merge_collinear_spans(v_raw, corner_tol=4.0)
        long_hs = [(y, x1, x2, h) for y, spans in h_merged.items() for x1, x2, h in spans if x2 - x1 >= 150.0]
        long_vs = [(x, y1, y2, h) for x, spans in v_merged.items() for y1, y2, h in spans if y2 - y1 >= 100.0]
        if 2 <= len(long_hs) <= 250 and 2 <= len(long_vs) <= 250:
            v_tol = 5.0
            long_hs.sort(key=lambda t: t[0])
            for i, (y1, hx1a, hx1b, h_bot) in enumerate(long_hs):
                for y2, hx2a, hx2b, _ in long_hs[i + 1:]:
                    h_span = y2 - y1
                    if h_span < 100.0:
                        continue
                    # Overlap in X between top and bottom borders
                    ox_lo = max(hx1a, hx2a)
                    ox_hi = min(hx1b, hx2b)
                    if ox_hi - ox_lo < 150.0:
                        continue
                    if abs(hx1a - hx2a) > v_tol or abs(hx1b - hx2b) > v_tol:
                        continue
                    left_x = (hx1a + hx2a) * 0.5
                    right_x = (hx1b + hx2b) * 0.5
                    has_left = any(
                        abs(vx - left_x) <= v_tol and vy1 <= y1 + v_tol and vy2 >= y2 - v_tol
                        for vx, vy1, vy2, _ in long_vs
                    )
                    if not has_left:
                        continue
                    has_right = any(
                        abs(vx - right_x) <= v_tol and vy1 <= y1 + v_tol and vy2 >= y2 - v_tol
                        for vx, vy1, vy2, _ in long_vs
                    )
                    if not has_right:
                        continue
                    pts = [(left_x, y1, 0), (right_x, y1, 0), (right_x, y2, 0), (left_x, y2, 0)]
                    if _emit_if_new(h_bot, pts):
                        yield h_bot, pts


def rectangular(points):
    # Block-local borders are axis-aligned; INSERT placement may rotate/scale.
    if len(points) != 4:
        return False
    unique = {(round(p[0], 1), round(p[1], 1)) for p in points}
    if len(unique) != 4:
        return False
    for i in range(4):
        dx = abs(points[i][0] - points[(i+1)%4][0])
        dy = abs(points[i][1] - points[(i+1)%4][1])
        span = max(dx, dy)
        tol = max(0.01 * span, 0.5)
        if min(dx, dy) > tol:
            return False
    return True


def placed_frames(doc, space):
    from cad.sheets import anchor, inside
    definitions = {}

    def placed_texts(entities, matrix, ancestors=()):
        for entity in entities:
            value=text_of(entity);point=anchor(entity)
            if value and point is not None:
                yield value,matrix.transform(point)
            if entity.dxftype()=='INSERT' and entity.dxf.name not in ancestors and len(ancestors)<6:
                for attribute in entity.attribs:
                    if text_of(attribute):yield text_of(attribute),matrix.transform(attribute.dxf.insert)
                block=doc.blocks.get(entity.dxf.name)
                if block is not None:
                    yield from placed_texts(block,entity.matrix44()*matrix,ancestors+(entity.dxf.name,))

    def definition(name):
        if name not in definitions:
            block = doc.blocks.get(name)
            entities = list(block) if block is not None else []
            texts = list(placed_texts(entities,Matrix44(),(name,)))
            definitions[name] = (entities, list(rectangles(entities)), texts)
        return definitions[name]

    def visit(insert, parent, path, ancestors):
        name = insert.dxf.name
        if name in ancestors or len(ancestors) >= 6:
            return
        matrix = insert.matrix44() * parent
        entities, borders, texts = definition(name)
        for handle, points in borders:
            local = [min(p[0] for p in points),min(p[1] for p in points),max(p[0] for p in points),max(p[1] for p in points)]
            content = [t for t,p in texts if p is not None and inside(p,local)]
            if not any(any(word in t.upper() for word in TITLE_WORDS) for t in content):
                continue
            corners = list(matrix.transform_vertices(points))
            box = [min(p.x for p in corners),min(p.y for p in corners),max(p.x for p in corners),max(p.y for p in corners)]
            w,h = box[2]-box[0],box[3]-box[1]
            if w < 100 or h < 50 or not .35 < w/h < 3:
                continue
            yield dict(id='frame_'+'_'.join(path+[handle]),kind='sheet',layout=space.name,
                       name='Khung '+name, bbox=box, texts=content,
                       border_ref='/'.join(path+[handle]),frame_insert=path[0],
                       detection='insert_border',read_status='needs_confirmation',
                       warning='Khung trong block; phạm vi bao gồm hình và bảng rời nằm trong khung. Cần đối chiếu preview.')
        for child in entities:
            if child.dxftype() == 'INSERT':
                yield from visit(child,matrix,path+[child.dxf.handle],ancestors+(name,))

    for insert in space.query('INSERT'):
        yield from visit(insert,Matrix44(),[insert.dxf.handle],())


IGNORE_STARTS = (
    'công ty', 'dntn', 'người lập', 'kiểm tra', 'duyệt', 'ngày', 'yckt',
    'dung sai', 'mục đích', 'tỷ lệ', 'vật liệu', 'số lượng', 'nội dung',
    'người sửa', 'ngày sửa', 'lần', 'ss400', 'f.03', 'mã tp', 'mã btp',
    'tên sản phẩm', 'tên chi tiết', 'plot', 'sheet', 'tolerance', 'khung tên',
    'bảo quản', 'cắt bằng', 'nhám sạch', 'yêu cầu', 'gò nắn', 'đảm bảo',
    'không', 'hàn', 'sơn', 'thử lỗ', 'lỗ lã', '*', '*yckt'
)


def extract_drawing_codes(texts):
    """Generic extraction of engineering drawing/part/product codes from text tokens."""
    codes = []
    # 1. Explicit labeled codes
    label_pattern = re.compile(
        r'(?:mã\s*(?:tp|btp|sp|sản phẩm|chi tiết|hàng|vật tư|số)?|số\s*bản\s*vẽ|ký\s*hiệu|drawing\s*no\.?|dwg\s*no\.?|part\s*no\.?|item\s*no\.?|model)\s*[:.]\s*([A-Za-z0-9][\w./-]{2,})',
        re.I
    )
    for t in texts:
        for m in label_pattern.finditer(t):
            val = m.group(1).strip().rstrip('.,;:')
            if len(val) >= 2 and not re.match(r'^\d{1,2}/\d{1,2}/\d{2,4}$', val):
                codes.append(val)

    # 2. Structured drawing codes (e.g. 9.1.00911, 8.1.00349, M06-05-0195, HW-09-042L-PBL, SP-2024-001)
    code_pattern = re.compile(
        r'(?<![\w./-])([A-Za-z0-9]+(?:[-./_][A-Za-z0-9]+){1,5})(?![\w./-])'
    )
    for t in texts:
        for m in code_pattern.finditer(t.strip()):
            val = m.group(1).strip()
            if re.match(r'^\d{1,2}/\d{1,2}/\d{2,4}$', val) or re.match(r'^\d{1,2}/\d{1,2}$', val):
                continue
            if re.match(r'^\d+[:xX]\d+', val):
                continue
            if val.lower() in ('a4', 'a3', 'a2', 'a1', 'a0', 'dwg', 'dxf', 'pdf', 'rev'):
                continue
            if re.match(r'^f\.\d+|^pkt|^rev\d+$', val, re.I):
                continue
            if re.search(r'\d+[xX]\d+', val):
                continue
            if any(c.isdigit() for c in val) and len(val) >= 4:
                codes.append(val)

    # 3. CT / Chi tiết / Cụm / Part designations
    ct_pattern = re.compile(r'\b(CT\s*[-_.]?\s*\d+[A-Za-z]?|Chi\s*tiết\s*\d+[A-Za-z]?|Cụm\s*\d+[A-Za-z]?|Part\s*[-_.]?\s*\d+)\b', re.I)
    for t in texts:
        for m in ct_pattern.finditer(t):
            codes.append(m.group(0).strip())

    return list(dict.fromkeys(codes))


def extract_sheet_title(sheet):
    """Generate human-readable drawing title with part name, CT, code, and sheet number."""
    texts = sheet.get('texts', [])
    codes = sheet.get('source_codes', [])
    if not codes:
        codes = extract_drawing_codes(texts)

    ct_str = ""
    for t in texts:
        m = re.search(r'\b(CT\s*\d+|Cụm\s*\d+|Chi\s+tiết\s*\d+|Part\s*\d+)\b', t, re.I)
        if m:
            ct_str = m.group(1).title()
            break

    page_str = ""
    for t in texts:
        m = re.search(r'(?:Số\s+tờ|ST/TST|Sheet|Page)\s*:?\s*(\d+/\d+)', t, re.I)
        if m:
            page_str = f"Tờ {m.group(1)}"
            break
        if not page_str:
            m2 = re.search(r'(?<!\d/)\b(\d{2}/\d{2})\b(?!\s*/\s*\d{4})', t)
            if m2 and any(k in t.lower() for k in ('tờ', 'st', 'bản vẽ', 'sheet', 'page')):
                page_str = f"Tờ {m2.group(1)}"

    part_code = ""
    for c in codes:
        if any(c.startswith(pfx) for pfx in ('8.1.', '9.1.', '3.8.', '3.1.', 'M', 'HW', 'CT', 'SP')):
            part_code = c
            break
    if not part_code and codes:
        part_code = codes[0]

    part_name = ""
    name_label = re.compile(r'(?:tên\s*(?:sản\s*phẩm|chi\s*tiết|gọi|hàng)|part\s*name|drawing\s*title|title)\s*[:.]\s*([^\n\r,;]{3,50})', re.I)
    for t in texts:
        m = name_label.search(t)
        if m:
            candidate = m.group(1).strip()
            if candidate and not any(candidate.lower().startswith(ig) for ig in IGNORE_STARTS):
                part_name = candidate
                break

    if not part_name:
        kw_regex = re.compile(
            r'^(?:Cụm\s+[\w\s]+|Khung\s+[\w\s\d.x]+|La\s+[\w\s]+|Tấm\s+[\w\s]+|Bas\s+[\w\s]+|Pat\s+[\w\s]+|Bát\s+[\w\s]+|'
            r'Chân\s+[\w\s]+|Thanh\s+[\w\s]+|Vòng\s+[\w\s]+|Giằng\s+[\w\s]+|Nắp\s+[\w\s]+|Đế\s+[\w\s]+|Hộp\s+[\w\s]+|Ống\s+[\w\s]+|'
            r'Trục\s+[\w\s]+|Bản\s+mã\s+[\w\s]+|Cột\s+[\w\s]+|Dầm\s+[\w\s]+|Bích\s+[\w\s]+|Vỏ\s+[\w\s]+|Cánh\s+[\w\s]+|'
            r'Tay\s+nắm\s+[\w\s]+|Bản\s+lề\s+[\w\s]+|Xốp\s+[\w\s]+|Thùng\s+[\w\s]+|Pallet\s+[\w\s]+|Lót\s+[\w\s]+|Bìa\s+[\w\s]+|'
            r'Assembly\s+[\w\s]+|Part\s+[\w\s]+|Plate\s+[\w\s]+|Bracket\s+[\w\s]+|'
            r'Cover\s+[\w\s]+|Shaft\s+[\w\s]+|Beam\s+[\w\s]+|Flange\s+[\w\s]+|Base\s+[\w\s]+|Frame\s+[\w\s]+)'
            # Giữ số thập phân trong quy cách ("Bas sắt 2x25.6x45mm" không bị cắt thành "Bas sắt 2x25": các bas khác
            # kích thước phải là các chi tiết khác nhau)
            .replace(r'[\w\s]+', r'(?:[\w\s]|(?<=\d)[.,](?=\d))+'),
            re.I
        )
        for t in texts:
            t_clean = t.strip().lstrip('*').strip()
            t_norm = t_clean.lower()
            if any(t_norm.startswith(ig) for ig in IGNORE_STARTS):
                continue
            if re.search(r'\d{2}/\d{2}/\d{4}', t_clean) or re.search(r'\b[A-Z][a-z]+\.[A-Z]{2}-\d+', t_clean):
                continue
            clean_text = re.sub(r'\(.*?\)', '', t_clean).strip()
            clean_prefix = clean_text.split('-')[0].strip()
            m_kw = kw_regex.match(clean_prefix)
            if m_kw:
                candidate = m_kw.group(0).strip()
                if 3 <= len(candidate) <= 50:
                    part_name = candidate
                    break

    if not part_name:
        for t in texts:
            t_clean = t.strip().lstrip('*').strip()
            t_norm = t_clean.lower()
            if any(t_norm.startswith(ig) for ig in IGNORE_STARTS):
                continue
            if re.search(r'\d{2}/\d{2}/\d{4}', t_clean) or re.search(r'\b[A-Z][a-z]+\.[A-Z]{2}-\d+', t_clean):
                continue
            if '-' in t_clean and len(t_clean) >= 5:
                prefix = t_clean.split('-')[0].strip()
                prefix = re.sub(r'\(.*?\)', '', prefix).strip()
                if 3 <= len(prefix) <= 40 and not any(prefix.lower().startswith(ig) for ig in IGNORE_STARTS):
                    part_name = prefix
                    break

    dwg_type = ""
    for t in texts:
        m = re.search(r'(Bản\s+vẽ\s+(?:Tổ\s+\w+|bảng\s+kê|chi\s+tiết|lắp\s*ráp)|Assembly\s+Drawing|Detail\s+Drawing)', t, re.I)
        if m:
            dwg_type = m.group(1).strip()
            break

    sid = sheet.get('id', '')
    title_main = part_name or dwg_type or sheet.get('name', '')
    if not title_main or re.match(r'^(?:tên sản phẩm|sheet|khung bản vẽ|bản vẽ)\s*:?$', title_main.strip(), re.I):
        title_main = f"Khung #{sid}"

    info_parts = []
    if ct_str:
        info_parts.append(ct_str)
    if part_code:
        info_parts.append(part_code)
    if page_str:
        info_parts.append(page_str)

    if info_parts:
        return f"{title_main} ({' · '.join(info_parts)})"
    return f"{title_main} (#{sid})"


def describe_frame(sheet):
    """Prefer source identifiers to the generic printed 'Tên sản phẩm' label."""
    from bom.reader import normalized
    texts = sheet.get('texts', [])
    codes = extract_drawing_codes(texts)
    real_codes = [c for c in codes if not re.match(r'^f\.\d+|^pkt', c, re.I)]
    sheet['source_codes'] = real_codes if real_codes else codes
    rich_name = extract_sheet_title(sheet)
    if rich_name:
        sheet['name'] = rich_name
    elif real_codes:
        sheet['name'] = ' · '.join(real_codes[:3])
    elif codes:
        sheet['name'] = ' · '.join(codes[:3])
    all_text = ' '.join(texts).upper()
    is_ref = (
        not real_codes and (
            sheet.get('detection') == 'insert_border' or
            any(word in all_text for word in ('TIÊU CHUẨN', 'KHUNG TÊN', 'TC ĐƯỜNG NÉT', 'VÍ DỤ', 'HƯỚNG DẪN', 'LOẠI VÍT', 'BULONG'))
        )
    )
    norm_name = normalized(sheet.get('name', ''))
    is_dummy_name = any(p in norm_name for p in ('part name', 'ten chi tiet', 'customer-name', 'a3-1/1', 'a4-1/1', 'part code', 'khung #')) and not any(k in norm_name for k in ('8.1.', '9.1.', '3.8.', '3.1.', 'cum', 'mr-', 'hw-', 'ct'))
    if is_dummy_name and not real_codes:
        sheet['category'] = 'blank_template'
    elif is_ref:
        sheet['category'] = 'reference'
    else:
        sheet['category'] = 'drawing'
    return sheet
