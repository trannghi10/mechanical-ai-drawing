"""Parse the verified six-column Vietnamese material schedule template.

Cells and source indexes remain authoritative. Unsupported headings do not
produce speculative BOM rows.
"""
import unicodedata
import re
from functools import lru_cache
from ezdxf.tools.text import plain_mtext


@lru_cache(maxsize=8192)
def plain(value):
    if not value:
        return ""
    return plain_mtext(str(value)).strip()


@lru_cache(maxsize=8192)
def normalized(value):
    val_str = plain(value).lower().replace('đ', 'd')
    val_norm = unicodedata.normalize('NFD', val_str)
    return ' '.join(''.join(c for c in val_norm if unicodedata.category(c) != 'Mn').split())


def part_number_key(value):
    """Compare numeric balloon 07 with local BOM 7; keep lettered IDs literal."""
    value=plain(str(value)).upper()
    return str(int(value)) if re.fullmatch(r'[0-9]+',value) else value


def requested_numbers(request):
    """Explicit local BOM labels, including lettered assemblies; never codes."""
    text = normalized(request)
    prefix = r'(?:chi tiet\s*(?:so\s*)?|ct\s*(?:so\s*)?|stt\s*|cum\s*(?:khung\s*(?:chan\s*)?)?|khung\s*(?:chan\s*)?|bo phan\s*)'
    token = r'(?:[a-z]\d*|\d+[a-z]?)(?![\w.]|\s*mm\b)'
    group_pat = rf'\b{prefix}({token}(?:\s*(?:,|&|\+|/|\bva\b)\s*(?:{prefix})?{token})*)\b'
    results = []
    seen = set()
    for group in re.findall(group_pat, text):
        cleaned = re.sub(rf'\b{prefix}', ' ', group)
        for part in re.split(r'\s*(?:,|&|\+|/|\bva\b)\s*', cleaned):
            m = re.fullmatch(r'[a-z]\d*|\d+[a-z]?', part.strip())
            if not m:
                continue
            val = m.group(0)
            if val.isdigit() and int(val) >= 50:
                continue
            up = val.upper()
            if up not in seen:
                seen.add(up)
                results.append(up)
    return results


def read_bom(cells, bindings):
    by_index = {c['index']: c for c in cells}
    by_binding = {b['cell_index']: b for b in bindings}
    aliases = {
        'number': {'stt', 'so tt', 'so thu tu', 'no', 'no.', 'item', 'item no', 'pos', 'pos.', 'ref', 'ref no', 'ref.no.', 'n0'},
        'code': {'ma', 'ma hang', 'ma vat tu', 'ma chi tiet', 'ky hieu', 'ma sp', 'ma btp', 'ma hieu', 'part no', 'part number', 'drawing no', 'dwg no', 'code', 'item code'},
        'description': {'ten', 'vat tu', 'ten vat tu', 'ten chi tiet', 'ten hang', 'ten goi', 'ten phu tung', 'mo ta', 'quy cach', 'quy cach phoi', 'kich thuoc', 'description', 'part name', 'name', 'spec', 'specification'},
        'dimension': {'kt', 'kt(mm)', 'kt (mm)', 'kich thuoc(mm)', 'kich thuoc (mm)', 'k.thuoc', 'size', 'dim', 'dimensions'},
        'material': {'vl', 'vat lieu', 'chat lieu', 'v.lieu', 'material', 'mat', 'nl', 'nguyen lieu'},
        'quantity': {'sl', 'so luong', 'qty', 'quantity', 'sl/bo', 'so luong / bo', 'total', 'total part'},
        'unit': {'don vi', 'dvt', 'd.vi', 'unit'},
        'weight': {'khoi luong', 'trong luong', 'don trong', 'kl', 'tl', 'weight', 'mass'},
        'notes': {'ghi chu', 'note', 'notes', 'remark', 'remarks', 'yckt', 'tieu chuan'},
    }
    canonical = {alias: key for key, values in aliases.items() for alias in values}
    starts = [c['index'] for c in cells if normalized(c['raw_text']) in aliases['number']]
    if not by_index:
        return {'status': 'unsupported', 'rows': [], 'warning': 'Bảng không có dữ liệu ô.'}

    max_idx = max(by_index)
    best_result = None

    # Try widths from standard 6, 5, 4 up to 10 columns
    for width in (6, 5, 4, 7, 8, 9, 10):
        for start in starts:
            labels = [normalized(by_index.get(start + i, {}).get('raw_text', '')) for i in range(width)]
            keys = [canonical.get(label) for label in labels]
            known = [k for k in keys if k]
            if 'number' not in known:
                continue
            if not ({'description', 'code', 'material'} & set(known)):
                continue
            if len(known) != len(set(known)):
                continue

            columns = {k: i for i, k in enumerate(keys) if k}
            col_num = columns['number']
            col_code = columns.get('code')
            col_desc = columns.get('description')
            col_mat = columns.get('material')
            col_qty = columns.get('quantity')
            col_notes = columns.get('notes')

            rows = []
            placeholder_rows = []

            row_start = start + width
            while row_start <= max_idx:
                num_cell = by_index.get(row_start + col_num)
                if not num_cell:
                    break
                num_text = plain(num_cell['raw_text'])
                if not re.fullmatch(r'(?:\d+|[A-Za-z]\d*)', num_text):
                    break

                desc_text = plain(by_index.get(row_start + col_desc, {}).get('raw_text', '')) if col_desc is not None else ''
                mat_text = plain(by_index.get(row_start + col_mat, {}).get('raw_text', '')) if col_mat is not None else ''
                qty_text = plain(by_index.get(row_start + col_qty, {}).get('raw_text', '')) if col_qty is not None else '1'
                notes_text = plain(by_index.get(row_start + col_notes, {}).get('raw_text', '')) if col_notes is not None else ''

                if col_code is not None:
                    code_text = plain(by_index.get(row_start + col_code, {}).get('raw_text', ''))
                else:
                    from cad.block_frames import extract_drawing_codes
                    ext_codes = extract_drawing_codes([desc_text])
                    code_text = ext_codes[0] if ext_codes else f"CT{num_text}"

                if code_text.strip() in ('!!', '?', '??', '-', '...'):
                    placeholder_rows.append(row_start)
                    row_start += width
                    continue

                from bom.processes import process_tags
                cell_dict = {}
                for k, col_i in columns.items():
                    c_idx = row_start + col_i
                    c_raw = by_index.get(c_idx, {}).get('raw_text', '')
                    cell_dict[k] = {'index': c_idx, 'raw_text': c_raw, 'mirror_ref': by_binding.get(c_idx, {}).get('mirror_ref')}

                rows.append({
                    'part_number': num_text,
                    'part_code': code_text,
                    'description': desc_text,
                    'processes': process_tags(desc_text),
                    'material': mat_text,
                    'quantity_text': qty_text,
                    'notes': notes_text,
                    'cells': cell_dict
                })
                row_start += width

            if rows:
                status = 'verified_template' if (col_code is not None or width >= 5) else 'readable_schedule'
                result = {
                    'status': status,
                    'rows': rows,
                    'columns': width,
                    'header_start': start,
                    'column_mapping': columns,
                    'header_labels': labels,
                    'placeholder_rows': placeholder_rows,
                    'warning': 'Bảng vật tư native; các dòng đã được trích xuất.'
                }
                if col_code is not None and width == 6:
                    return result
                if best_result is None or len(rows) > len(best_result['rows']):
                    best_result = result

    if best_result:
        return best_result

    return {'status': 'unsupported', 'rows': [], 'warning': 'Chưa tìm được cấu trúc bảng kê STT, mã/mô tả và số lượng với ánh xạ phù hợp.'}
