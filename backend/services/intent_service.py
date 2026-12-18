"""Intelligent Semantic Intent Understanding Service for CAD Mechanical Requests.

Transforms freeform natural language (Vietnamese workshop slang, colloquialisms,
misspellings, abbreviations, diverse phrasing) into structured, executable CAD intents:
1. "dimension_resize": Stretch / shrink linear dimensions or diameters.
2. "thickness": Change metal plate / sheet thickness (ly, mm, dem).
3. "bom_quantity": Change item quantities in BOM tables.
4. "title_block": Update drawing author, date, or drawing name.
5. "material": Change material specifications (Inox 304, SS400, Nhôm 6061...).
6. "auto_layout": Automated drawing re-layout and collision avoidance.
7. "projection_detail": Supplementary orthographic views and magnified detail views.
8. "structural_fea": Mechanical stress, beam deflection, and load safety factor analysis.
9. "mechanism_cad": Nonlinear transmission generation (Gears, Sprockets, Metric Threads, Cams).
"""

import os
import re
import json
import math
import logging
from typing import Dict, Any, Optional, Tuple, Literal
from pydantic import BaseModel, ConfigDict, Field
from bom.reader import normalized

LOG = logging.getLogger(__name__)

# Vietnamese accent stripping table
ACCENT_MAP = {
    'á': 'a', 'à': 'a', 'ả': 'a', 'ã': 'a', 'ạ': 'a', 'ă': 'a', 'ắ': 'a', 'ằ': 'a', 'ẳ': 'a', 'ẵ': 'a', 'ặ': 'a',
    'â': 'a', 'ấ': 'a', 'ầ': 'a', 'ẩ': 'a', 'ẫ': 'a', 'ậ': 'a',
    'đ': 'd',
    'é': 'e', 'è': 'e', 'ẻ': 'e', 'ẽ': 'e', 'ẹ': 'e', 'ê': 'e', 'ế': 'e', 'ề': 'e', 'ể': 'e', 'ễ': 'e', 'ệ': 'e',
    'í': 'i', 'ì': 'i', 'ỉ': 'i', 'ĩ': 'i', 'ị': 'i',
    'ó': 'o', 'ò': 'o', 'ỏ': 'o', 'õ': 'o', 'ọ': 'o', 'ô': 'o', 'ố': 'o', 'ồ': 'o', 'ổ': 'o', 'ỗ': 'o', 'ộ': 'o',
    'ơ': 'o', 'ớ': 'o', 'ờ': 'o', 'ở': 'o', 'ỡ': 'o', 'ợ': 'o',
    'ú': 'u', 'ù': 'u', 'ủ': 'u', 'ũ': 'u', 'ụ': 'u', 'ư': 'u', 'ứ': 'u', 'ừ': 'u', 'ử': 'u', 'ữ': 'u', 'ự': 'u',
    'ý': 'y', 'ỳ': 'y', 'ỷ': 'y', 'ỹ': 'y', 'ỵ': 'y',
}


def strip_accents(text: str) -> str:
    s = text.lower()
    for k, v in ACCENT_MAP.items():
        s = s.replace(k, v)
    return s


def normalize_mechanical_slang(text: str) -> str:
    """Pre-processes Vietnamese mechanical workshop slang, units, and colloquialisms."""
    s = text.lower().strip()
    s = re.sub(r'\bđối\b', 'đổi', s)
    s = re.sub(r'\btừu\b', 'từ', s)
    s = re.sub(r'\btuu\b', 'tu', s)
    s = re.sub(r'\bdừ\b', 'từ', s)
    s = re.sub(r'\bdu\b(?=\s*\d+)', 'tu', s)
    s = re.sub(r'\bdộ\s*dày\b|\bdo\s*day\b', 'độ dày', s)
    s = re.sub(r'\bchieu\s*cso\b|\bchieu\s*co\b', 'chieu cao', s)
    s = re.sub(r'\bchieu\s*dsi\b', 'chieu dai', s)
    s = re.sub(r'\blazer\b', 'laser', s)
    s = re.sub(r'\blaze\b', 'laser', s)
    s = re.sub(r'\bkeo\s+gian\b|\bkeo\s+dan\b|\bgian\s+ra\b', 'keo dai', s)
    s = re.sub(r'\brut\s+ngan\b|\bcat\s+ngan\b|\bngan\s+lai\b', 'thu ngan', s)

    # Common drafting / mechanical abbreviations & English terms
    s = re.sub(r'\bkc\b', 'khoang cach', s)
    s = re.sub(r'\bdk\b', 'duong kinh', s)
    s = re.sub(r'\bbk\b', 'ban kinh', s)
    s = re.sub(r'\bchieu\s*l\b', 'chieu dai', s)
    s = re.sub(r'\bchieu\s*w\b', 'chieu rong', s)
    s = re.sub(r'\bchieu\s*h\b', 'chieu cao', s)
    s = re.sub(r'\bchieu\s*t\b', 'do day', s)

    # English mechanical drafting vocabulary mapping
    s = re.sub(r'\blength\b', 'chieu dai', s)
    s = re.sub(r'\bwidth\b', 'chieu rong', s)
    s = re.sub(r'\bheight\b', 'chieu cao', s)
    s = re.sub(r'\bthickness\b', 'do day', s)
    s = re.sub(r'\bdiameter\b', 'duong kinh', s)
    s = re.sub(r'\bradius\b', 'ban kinh', s)
    s = re.sub(r'\bincrease\s*(?:by)?\b', 'tang them ', s)
    s = re.sub(r'\bdecrease\s*(?:by)?\b|\breduce\s*(?:by)?\b', 'giam di ', s)
    s = re.sub(r'\bchange\b|\bmodify\b', 'thay doi', s)
    s = re.sub(r'\bfrom\b', 'tu', s)
    s = re.sub(r'\bto\b|\binto\b', 'thanh', s)
    s = re.sub(r'\bdimension\b|\bdimensions\b', 'kich thuoc', s)
    s = re.sub(r'\bpart\b|\bparts\b', 'chi tiet', s)

    # Unit normalizations
    s = re.sub(r'(\d+(?:[.,]\d+)?)\s*(?:ly|dem|li)\b', r'\1mm', s)

    # Symmetric stretch normalization
    s = re.sub(r'\b(?:deu\s*)?sang\s*2\s*ben\s*moi\s*ben\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', r'sang hai ben moi ben \1mm', s)
    s = re.sub(r'\bve\s*2\s*(?:phia|dau)\s*moi\s*(?:ben|phia|dau)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', r'sang hai ben moi ben \1mm', s)

    def _phan_sub(m):
        try:
            val = float(m.group(1).replace(',', '.'))
            res = val * 10
            return f"{int(res) if res.is_integer() else res}mm"
        except Exception:
            return m.group(0)
    s = re.sub(r'(\d+(?:[.,]\d+)?)\s*ph[aâ]n\b', _phan_sub, s)

    def _tac_sub(m):
        try:
            val = float(m.group(1).replace(',', '.'))
            res = val * 100
            return f"{int(res) if res.is_integer() else res}mm"
        except Exception:
            return m.group(0)
    s = re.sub(r'(\d+(?:[.,]\d+)?)\s*t[aấ]c\b', _tac_sub, s)

    return s


# Common mechanical workshop components ordered by length descending
KNOWN_COMPONENTS = sorted([
    'chan ban sat', 'tam op uon cong', 'khung chan c1', 'khung chan',
    'chan ban', 'khung ban', 'khung do', 'thanh la dai', 'thanh la',
    'op uon cong', 'tam op', 'op trong', 'op ngoai', 'thanh giang',
    'thanh dung', 'thanh ngang', 'mat ban', 'banh xe', 'tay day',
    'tan rut', 'tan', 'bulong', 'bu long', 'oc vit', 'vit', 'long den',
    'thanh vuong', 'sat vuong', 'thep hop', 'sat hop', 'ong tron',
    'tay nam', 'nap chup', 'de tang dua', 'chan de', 'ban le',
    'ray truot', 'ke goc', 'bas tam giac', 'bas', 'pat', 'chot dinh vi', 'chot',
    'chan', 'khung', 'giang', 'op'
], key=len, reverse=True)


def extract_part(text: str) -> str:
    # 1. Explicit part codes like 8.1.00498.008 (preserve all if multiple)
    codes = list(dict.fromkeys(re.findall(r'\b([0-9]\.[0-9]\.[0-9a-zA-Z.-]+)\b', text)))
    if codes:
        return ', '.join(codes)
    # Check if text is a chamfer or fillet modification (e.g. "vát mép C2 thành C5", "bo góc R10")
    # In this case, C2 and C5 are chamfer values, not part labels!
    is_chamfer_or_fillet = bool(re.search(r'\b(?:vat\s*mep|chamfer|bo\s*tron|bo\s*goc|fillet)\b', text, re.I))
    if not is_chamfer_or_fillet:
        from bom.reader import requested_numbers
        nums = requested_numbers(text)
        if nums:
            return ', '.join(nums)
    m = re.search(r'\b(?:chi\s*tiet|ct|part|stt|muc|so)\b\s*(?:so|#)?\s*([a-zA-Z0-9_.-]+)\b', text, re.I)
    if m:
        c = m.group(1).lower()
        if c not in ('cao', 'dai', 'rong', 'sau', 'day', 'so', 'luong', 'vat', 'lieu', 'san', 'pham', 'ban', 've', 'sang', 'thanh', 'la', 'cho', 'cua', 'nay', 'do', 'cac', 'tat', 'ca', 'toan', 'bo', 'kia', 'tren', 'duoi', 'trong', 'ngoai', 'giua', 've', 'den', 'moi', 'len', 'xuong', 'giam', 'tang', 'bot', 'them', 'tru', 'cong'):
            return m.group(1)
    if not is_chamfer_or_fillet:
        m_c1 = re.findall(r'\b([cCpP]\d+)\b', text)
        if m_c1:
            return ', '.join(dict.fromkeys(m_c1))
    # 3. Known mechanical component name using word boundaries
    text_clean = strip_accents(text)
    for comp in KNOWN_COMPONENTS:
        if re.search(rf'\b{re.escape(comp)}\b', text_clean):
            return comp
    return ''


def extract_axis(text: str) -> str:
    s = strip_accents(normalize_mechanical_slang(text))
    if any(w in s for w in ('ban kinh', 'duong kinh', 'phi', 'uon cong', 'cung cong', 'radius', 'pcd', 'vanh ngoai', 'vanh trong', 'diameter')) or re.search(r'(?:\b[øo]|\br|\bd)\s*\d+', s):
        return 'duong_kinh'
    # Từ chỉ phương rõ ràng (dày / cao / dài / rộng) quyết định trước; tên vật liệu, chi tiết ("tấm", "tôn", "ống")
    # chỉ là gợi ý độ dày khi câu không nêu phương nào ("tấm đế dài thêm 10" là chiều dài, không phải độ dày).
    if re.search(r'\b(?:do\s*day|chieu\s*day|day|be\s*day|thickness|gauge|t\s*=|t\d+|ly|dem)\b', s):
        return 'day'
    if re.search(r'\b(?:doc|chieu\s*doc|cao|chieu\s*cao|ha|nang|thap|lun|chieu\s*dung|dung|than\s*doc|truc\s*y|height|tall|vertical)\b', s):
        return 'doc'
    if re.search(r'\b(?:dai|chieu\s*dai|ke\s*dai|thu\s*ngan|ngan|cat\s*bot|length|long)\b', s):
        return 'dai'
    if re.search(r'\b(?:ngang|chieu\s*ngang|be\s*ngang|rong|hep|chieu\s*rong|sau|chieu\s*sau|truc\s*x|width|wide|horizontal|depth)\b', s):
        return 'ngang'
    if re.search(r'\b(?:ton|tam|phoi\s*tam|thanh\s*ong)\b', s):
        return 'day'
    return 'ngang'


def _extract_single_intent_local(raw_req: str, context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Robust, deterministic local mechanical parser for 100% of single Vietnamese workshop requests."""
    slang_norm = normalize_mechanical_slang(raw_req)
    unaccented = strip_accents(slang_norm)

    # 1. TITLE BLOCK INTENT
    if any(w in unaccented for w in ('nguoi ve', 've lai boi', 'thiet ke boi', 'tac gia', 'drawn by', 'designer', 'author', 'drafter')):
        m_auth = re.search(r'(?:thanh|thành|sang|la|=|:|to)\s+([\w\sÀ-ỹ]+)$', raw_req, re.IGNORECASE)
        if not m_auth:
            m_auth = re.search(r'(?:nguoi\s*ve|thiet\s*ke|tac\s*gia|drawn\s*by|author|designer)\s+(?:la|thanh|thành|sang|=|:|to)?\s*([\w\sÀ-ỹ]+)$', raw_req, re.IGNORECASE)
        if m_auth:
            auth_val = m_auth.group(1).strip()
            return {
                'category': 'title_block',
                'field': 'author',
                'action': 'set',
                'new_value': auth_val,
                'canonical_command': f"đổi người vẽ thành {auth_val}"
            }

    if any(w in unaccented for w in ('ngay ve', 'ngay hoan thanh', 'ngay phat hanh', 'date')):
        m_date = re.search(r'(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})', raw_req)
        if m_date:
            return {
                'category': 'title_block',
                'field': 'date',
                'action': 'set',
                'new_value': m_date.group(1).strip(),
                'canonical_command': f"đổi ngày vẽ thành {m_date.group(1).strip()}"
            }
        elif any(w in unaccented for w in ('hom nay', 'ngay hom nay', 'today')):
            from datetime import datetime
            today_str = datetime.now().strftime('%d/%m/%Y')
            return {
                'category': 'title_block',
                'field': 'date',
                'action': 'set',
                'new_value': today_str,
                'canonical_command': f"đổi ngày vẽ thành {today_str}"
            }

    if any(w in unaccented for w in ('ten ban ve', 'ten san pham', 'tieu de ban ve', 'tieu de san pham', 'drawing title', 'drawing name', 'title')):
        m_name = re.search(r'(?:la|thanh|thành|sang|=|:|to)\s+([\w\sÀ-ỹ-]+)$', raw_req, re.IGNORECASE)
        if m_name:
            return {
                'category': 'title_block',
                'field': 'drawing_name',
                'action': 'set',
                'new_value': m_name.group(1).strip(),
                'canonical_command': f"đổi tên bản vẽ thành {m_name.group(1).strip()}"
            }

    if any(w in unaccented for w in ('ma tp', 'ma thanh pham', 'product code')):
        m_matp = re.search(r'(?:ma\s*tp|ma\s*thanh\s*pham)\s*(?:la|thanh|sang|=|:)?\s*([a-zA-Z0-9_.-]+)', unaccented, re.I)
        if m_matp:
            matp_val = m_matp.group(1).strip()
            return {
                'category': 'title_block',
                'field': 'product_code',
                'action': 'set',
                'new_value': matp_val,
                'canonical_command': f"đổi mã TP thành {matp_val}"
            }

    if any(w in unaccented for w in ('ma btp', 'ma ban thanh pham')):
        m_mabtp = re.search(r'(?:ma\s*btp|ma\s*ban\s*thanh\s*pham)\s*(?:la|thanh|sang|=|:)?\s*([a-zA-Z0-9_.-]+)', unaccented, re.I)
        if m_mabtp:
            mabtp_val = m_mabtp.group(1).strip()
            return {
                'category': 'title_block',
                'field': 'semi_product_code',
                'action': 'set',
                'new_value': mabtp_val,
                'canonical_command': f"đổi mã BTP thành {mabtp_val}"
            }

    if any(w in unaccented for w in ('ty le', 'ti le', 'scale')):
        m_scale = re.search(r'(?:ty\s*le|ti\s*le|scale)\s*(?:la|thanh|sang|=|:)?\s*(\d+\s*[/:]\s*\d+)', unaccented, re.I)
        if not m_scale:
            m_scale = re.search(r'(\d+\s*[/:]\s*\d+)', unaccented)
        if m_scale:
            scale_val = m_scale.group(1).replace(' ', '')
            return {
                'category': 'title_block',
                'field': 'scale',
                'action': 'set',
                'new_value': scale_val,
                'canonical_command': f"đổi tỷ lệ thành {scale_val}"
            }

    if any(w in unaccented for w in ('muc dich su dung', 'muc dich')):
        m_md = re.search(r'(?:muc\s*dich\s*(?:su\s*dung)?)\s*(?:la|thanh|sang|=|:)?\s*([a-zA-Z0-9_\sÀ-ỹ-]+)$', raw_req, re.I)
        if not m_md:
            m_md = re.search(r'(?:muc\s*dich\s*(?:su\s*dung)?)\s*(?:la|thanh|sang|=|:)?\s*([a-zA-Z0-9_\s-]+)$', unaccented, re.I)
        if m_md:
            md_val = m_md.group(1).strip()
            return {
                'category': 'title_block',
                'field': 'purpose',
                'action': 'set',
                'new_value': md_val,
                'canonical_command': f"đổi mục đích sử dụng thành {md_val}"
            }

    if any(w in unaccented for w in ('so to', 'tong so to')):
        m_st = re.search(r'(?:so\s*to|tong\s*so\s*to)\s*(?:la|thanh|thành|sang|=|:)?\s*(\d+\s*/\s*\d+)', raw_req, re.I)
        if m_st:
            st_val = m_st.group(1).replace(' ', '')
            return {
                'category': 'title_block',
                'field': 'sheet_no',
                'action': 'set',
                'new_value': st_val,
                'canonical_command': f"đổi số tờ thành {st_val}"
            }

    is_explicit_thick = bool(re.search(r'\b(?:do\s*day|chieu\s*day|day|mong|lam\s*mong|mong\s*di|day\s*len|thickness|gauge|t\s*=|t\d+|sat\s*tam|thep\s*tam|ton)\b', unaccented))

    # Mask part identifiers (e.g. "chi tiết 3", "ct 8", "stt 1") before numeric extraction
    val_text = re.sub(r'\b(?:chi\s*tiet|ct|part|stt|muc)\s*(?:so|#)?\s*[a-zA-Z0-9_.-]+\b', ' ', unaccented)
    val_text = re.sub(r'\s+', ' ', val_text).strip()

    # 2. MATERIAL INTENT
    is_mat = any(w in unaccented for w in ('vat lieu', 'material', 'chat lieu', 'ss400', 'inox', 'sus304', 'sus201', 'thep ct3', 'nhom 6061'))
    mat_kw_pat = r'(?:inox\s*\d*|ss\s*\d*|sus\s*\d*|ct\d*|thep\s*[a-zA-Z0-9]*|nhom\s*\d*|q\d+|c\d+|sat|ton|dong|nhua)'
    has_mat_target = bool(re.search(rf'(?:doi\s*vat\s*lieu|vat\s*lieu|chat\s*lieu|(?:thanh|sang|qua|chuyen\s*(?:het\s*)?(?:qua|sang|thanh|ve))\s+{mat_kw_pat}\b)', unaccented))
    if is_mat and (not is_explicit_thick or has_mat_target):
        m_mat_ts = re.search(r'(?:tu\s+([a-zA-Z0-9_\s-]+?)\s+(?:sang|thanh|thành|to)|(?:thanh|thành|sang|=|bang|dung|chuyen\s*(?:het\s*)?(?:qua|sang|thanh|thành|ve|về)|qua|thanh\s*vat\s*lieu|to))\s+([a-zA-Z0-9_\s-]+)', raw_req, re.IGNORECASE)
        if not m_mat_ts:
            m_mat_ts = re.search(r'(?:tu\s+([a-zA-Z0-9_\s-]+?)\s+(?:sang|thanh|to)|(?:thanh|sang|=|bang|dung|chuyen\s*(?:het\s*)?(?:qua|sang|thanh|ve)|qua|thanh\s*vat\s*lieu|to))\s+([a-zA-Z0-9_\s-]+)', unaccented, re.IGNORECASE)
        if m_mat_ts:
            new_mat = m_mat_ts.group(2).strip()
            if not re.fullmatch(r'\d+(?:[.,]\d+)?\s*(?:mm|cm|m|ly|dem)?', new_mat, re.IGNORECASE):
                part = extract_part(unaccented) or 'all'
                return {
                    'category': 'material',
                    'target_part': part,
                    'field': 'material',
                    'action': 'set',
                    'new_value': new_mat,
                    'canonical_command': f"đổi vật liệu thành {new_mat}"
                }
        m_mat_direct = re.search(r'\b(inox\s*\d+|ss\s*\d+|sus\s*\d+|thep\s*[a-zA-Z0-9]+|nhom\s*\d+)\b', unaccented)
        if m_mat_direct and not is_explicit_thick:
            new_mat = m_mat_direct.group(1).upper()
            part = extract_part(unaccented) or 'all'
            return {
                'category': 'material',
                'target_part': part,
                'field': 'material',
                'action': 'set',
                'new_value': new_mat,
                'canonical_command': f"đổi vật liệu thành {new_mat}"
            }

    # 2.5 SURFACE TREATMENT / COATING INTENT
    m_surf = re.search(r'\b(son\s*tinh\s*dien(?:\s*[a-zA-Z0-9_\s-]+)?|ma\s*kem(?:\s*nhung\s*nong)?|xi\s*ma(?:\s*[a-zA-Z0-9_\s-]+)?|anodize(?:\s*[a-zA-Z0-9_\s-]+)?|son\s*dau(?:\s*[a-zA-Z0-9_\s-]+)?)\b', unaccented)
    if m_surf:
        surf_val = m_surf.group(1).strip()
        part = extract_part(unaccented) or 'all'
        return {
            'category': 'material',
            'target_part': part,
            'field': 'surface_treatment',
            'action': 'set',
            'new_value': surf_val,
            'canonical_command': f"xử lý bề mặt {surf_val}"
        }

    # 2.8 FASTENER / HARDWARE SUBSTITUTION (e.g. "thay ốc M6 bằng bu lông M8", "thay bu lông M8 bằng M10")
    m_hw_swap = re.search(r'\bthay\s+(?:con\s*)?(?:oc|bu\s*long|bulong|vit|dai\s*oc)\s*([a-zA-Z0-9xX_.-]+)\s*(?:bang|thanh|sang)\s*(?:(?:con\s*)?(?:oc|bu\s*long|bulong|vit|dai\s*oc)\s*)?([a-zA-Z0-9xX_.-]+)', unaccented)
    if m_hw_swap:
        old_hw = m_hw_swap.group(1).strip().upper()
        new_hw = m_hw_swap.group(2).strip().upper()
        return {
            'category': 'bom_quantity',
            'target_part': f"{old_hw} -> {new_hw}",
            'action': 'replace_hardware',
            'old_value': old_hw,
            'new_value': new_hw,
            'unit': 'con',
            'canonical_command': f"thay thế bu lông/ốc {old_hw} bằng {new_hw}"
        }

    # 2.9 HOLE DRILLING / ADDITION INTENT (e.g. "khoan thêm 2 lỗ phi 12", "đục 4 lỗ phi 16", "thêm 2 lỗ phi 10")
    m_hole_add = re.search(r'\b(?:khoan|duc|them|tao)\s*(?:them\s*)?(\d+)\s*(?:lo|lo\s*khoan)\s*(?:phi|d|ø|o)?\s*(\d+(?:[.,]\d+)?)', unaccented)
    if m_hole_add:
        h_qty = int(m_hole_add.group(1))
        h_dia = float(m_hole_add.group(2).replace(',', '.'))
        part = extract_part(unaccented) or ''
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': 'duong_kinh',
            'action': 'add_holes',
            'quantity': h_qty,
            'new_value': h_dia,
            'unit': 'mm',
            'canonical_command': f"khoan thêm {h_qty} lỗ phi {h_dia:g}mm"
        }

    # 3. BOM QUANTITY & COMPONENT ADD/REMOVE INTENT
    m_comp = re.search(r'\b(them|bo|xoa|bot|bo\s*sung)\s*(\d+)?\s*(?:cai|chiec|thanh)?\s*(thanh\s*(?:ngang\s*)?giua|thanh\s*tang\s*cung|thanh\s*giang|gan\s*tang\s*cung|bas\s*tam\s*giac|thanh\s*ngang)\b', unaccented)
    if m_comp:
        verb = m_comp.group(1)
        qty = int(m_comp.group(2)) if m_comp.group(2) else 1
        target_name = m_comp.group(3).strip()
        direction = 'decrease_by' if any(k in verb for k in ('bo', 'xoa', 'bot')) else 'increase_by'
        return {
            'category': 'bom_quantity',
            'target_part': target_name,
            'action': direction,
            'delta': qty,
            'new_value': None,
            'unit': 'cái',
            'canonical_command': f"{verb} {qty} {target_name}"
        }

    has_explicit_qty_kw = bool(re.search(r'\b(?:so luong|sl|quantity|qty)\b', unaccented))
    has_qty_unit = bool(re.search(r'\b\d+\s*(?:cai|chiec|con|bo|pcs)\b', unaccented))
    has_hardware_noun = bool(re.search(r'\b(?:con\s*oc|bulong|bu\s*long|oc|dai\s*oc|banh\s*xe|vit|bulon)\b', unaccented))
    is_part_leading_dim = bool(re.search(r'\b(?:chi\s*tiet|ct|part|stt)\s*(?:so|#)?\s*[a-zA-Z0-9_.-]+\s+(?:giam|tang|ha|nang|keo|thu|cat|rut)\b', unaccented))
    has_dim_unit_or_word = bool(re.search(r'(?:(?<=\d)|\b)(?:mm|cm|m|ly|dem|phan|tac|%)\b|\b(?:chieu\s*cao|chieu\s*dai|chieu\s*rong|chieu\s*day|do\s*day|cao|dai|rong|day|phi|kich\s*thuoc)\b', unaccented))
    
    if (has_explicit_qty_kw or has_qty_unit or has_hardware_noun) and not is_part_leading_dim and not has_dim_unit_or_word:
        m_rel_qty = re.search(r'\b(bot|giam|them|tang)\s+(\d+)\s*(?:con|cai|chiec|bo|pcs)?\s*(?:con\s*oc|bulong|bu\s*long|oc|dai\s*oc|banh\s*xe)?\s*(?:chi\s*tiet|ct|part|stt)?\s*(?:so|#)?\s*([a-zA-Z0-9_.-]+)', unaccented)
        if m_rel_qty:
            target_name = m_rel_qty.group(3)
            if target_name.lower() not in ('mm', 'cm', 'm', 'ly', 'dem', 'phan', 'tac'):
                direction = 'decrease_by' if m_rel_qty.group(1) in ('bot', 'giam') else 'increase_by'
                delta = int(m_rel_qty.group(2))
                return {
                    'category': 'bom_quantity',
                    'target_part': target_name,
                    'action': direction,
                    'delta': delta,
                    'new_value': None,
                    'unit': 'cái',
                    'canonical_command': f"{m_rel_qty.group(1)} {delta} chi tiết {target_name}"
                }

    if (has_explicit_qty_kw or has_qty_unit):
        m_qty_val = re.search(r'(?:thanh|sang|len|xuong|=|:|(?:so\s*luong|sl|quantity)\s*(?:la|thanh|sang|len|xuong|=|:)?)\s*(\d+)\s*(?:cai|chiec|con|bo|pcs)?', unaccented)
        m_part_qty = re.search(r'\b(?:chi\s*tiet|ct|con\s*oc|bulong|bu\s*long|bulon|oc|part)\s*(?:so|#)?\s*([a-zA-Z0-9_.-]+)\b', unaccented)
        if m_qty_val:
            qty_num = int(m_qty_val.group(1))
            part_name = m_part_qty.group(1).lower() if m_part_qty else ''
            if part_name in ('len', 'xuong', 'thanh', 'sang', 'la', 'nhieu', 'it', 'them', 'bot', 'nay', 'do', 'kia', 'tren', 'duoi', 'giam', 'tang', 'tru', 'cong'):
                m_part_qty = None
            if m_part_qty:
                return {
                    'category': 'bom_quantity',
                    'target_part': m_part_qty.group(1),
                    'action': 'set',
                    'new_value': qty_num,
                    'unit': 'cái',
                    'canonical_command': f"đổi số lượng chi tiết {m_part_qty.group(1)} thành {qty_num}"
                }
            else:
                return {
                    'category': 'title_block',
                    'field': 'quantity',
                    'target_part': 'drawing_title_block',
                    'action': 'set',
                    'new_value': qty_num,
                    'unit': 'cái',
                    'canonical_command': f"đổi số lượng thành {qty_num}"
                }

    # 3.8. MULTI-DIMENSION TRANSITION INTENT (e.g. 5x225x378 -> 6x225x378 or 12x12x586.5mm -> 12x12x600mm)
    m_spec_trans = re.search(
        r'(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?(?:\s*(?:mm|cm|m|ly|dem))?\s*(?:(?:doi|đổi|thay|chuyen|chuyển)?\s*(?:thanh|thành|sang|ve|về)|->|→)\s*(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?(?:\s*(?:mm|cm|m|ly|dem))?',
        raw_req,
        re.I
    )
    if m_spec_trans:
        old_nums = [float(x.replace(',', '.')) for x in [m_spec_trans.group(1), m_spec_trans.group(2), m_spec_trans.group(3)] if x is not None]
        new_nums = [float(x.replace(',', '.')) for x in [m_spec_trans.group(4), m_spec_trans.group(5), m_spec_trans.group(6)] if x is not None]
        if len(old_nums) == len(new_nums):
            diffs = [(i, o, n) for i, (o, n) in enumerate(zip(old_nums, new_nums)) if abs(o - n) > 0.001]
            part = extract_part(unaccented)
            if len(diffs) == 1:
                idx, o_val, n_val = diffs[0]
                if o_val <= 25.0 and o_val == min(old_nums):
                    return {
                        'category': 'thickness',
                        'target_part': part or 'all',
                        'action': 'set',
                        'old_value': o_val,
                        'new_value': n_val,
                        'unit': 'mm',
                        'canonical_command': f"đổi độ dày chi tiết {part or ''} từ {o_val:g}mm thành {n_val:g}mm"
                    }
                else:
                    axis_name = 'dai' if o_val == max(old_nums) else 'ngang'
                    return {
                        'category': 'dimension_resize',
                        'target_part': part,
                        'axis': axis_name,
                        'action': 'set',
                        'old_value': o_val,
                        'new_value': n_val,
                        'delta': n_val - o_val,
                        'unit': 'mm',
                        'canonical_command': f"thay đổi chi tiết {part or ''} từ {o_val:g}mm thành {n_val:g}mm"
                    }
            elif len(diffs) >= 2:
                subs = []
                for idx, o_val, n_val in diffs:
                    axis_name = 'dai' if o_val == max(old_nums) else ('day' if (o_val <= 25.0 and o_val == min(old_nums) and len(old_nums) == 3) else 'ngang')
                    if axis_name == 'day':
                        subs.append({
                            'category': 'thickness',
                            'target_part': part or 'all',
                            'action': 'set',
                            'old_value': o_val,
                            'new_value': n_val,
                            'unit': 'mm',
                            'canonical_command': f"đổi độ dày chi tiết {part or ''} từ {o_val:g}mm thành {n_val:g}mm"
                        })
                    else:
                        subs.append({
                            'category': 'dimension_resize',
                            'target_part': part,
                            'axis': axis_name,
                            'action': 'set',
                            'old_value': o_val,
                            'new_value': n_val,
                            'delta': n_val - o_val,
                            'unit': 'mm',
                            'canonical_command': f"thay đổi chi tiết {part or ''} từ {o_val:g}mm thành {n_val:g}mm"
                        })
                cmd_str = ' đồng thời '.join(s.get('canonical_command', '') for s in subs)
                return {
                    'category': 'compound',
                    'sub_intents': subs,
                    'canonical_command': cmd_str or raw_req
                }

    # 3.9. TUBE / BOX PROFILE TRANSITIONS (SẮT HỘP, THÉP HỘP, ỐNG TRÒN)
    m_box = re.search(
        r'(?:hop|thep\s*hop|sat\s*hop)\s*(\d+)\s*[x*×]\s*(\d+)(?:\s*(?:day|chieu\s*day|do\s*day)?\s*(\d+(?:[.,]\d+)?)\s*(?:ly|mm|dem)?)?\s*(?:thanh|sang|bang|ve|sang\s*loai)\s*(?:hop|thep\s*hop|sat\s*hop)?\s*(\d+)\s*[x*×]\s*(\d+)(?:\s*(?:day|chieu\s*day|do\s*day)?\s*(\d+(?:[.,]\d+)?)\s*(?:ly|mm|dem)?)?',
        unaccented,
        re.I
    )
    if m_box:
        o_w, o_h = float(m_box.group(1)), float(m_box.group(2))
        o_t = float(m_box.group(3).replace(',', '.')) if m_box.group(3) else None
        n_w, n_h = float(m_box.group(4)), float(m_box.group(5))
        n_t = float(m_box.group(6).replace(',', '.')) if m_box.group(6) else None
        part = extract_part(unaccented)
        thk_str = f" dày {n_t:g}mm" if n_t else ""
        return {
            'category': 'dimension_resize',
            'feature_type': 'box_profile',
            'target_part': part,
            'action': 'set',
            'old_value': o_w,
            'new_value': n_w,
            'old_profile': f"{int(o_w)}x{int(o_h)}{('x' + str(o_t)) if o_t else ''}",
            'new_profile': f"{int(n_w)}x{int(n_h)}{('x' + str(n_t)) if n_t else ''}",
            'wall_thickness': n_t,
            'unit': 'mm',
            'canonical_command': f"thay sắt hộp {int(o_w)}x{int(o_h)} bằng {int(n_w)}x{int(n_h)}{thk_str} cho {part or 'khung'}"
        }

    has_hole_kw = bool(re.search(r'\b(?:lo|lo\s*khoan|duong\s*kinh\s*lo|phi\s*lo)\b', unaccented))
    m_tube = None
    if not has_hole_kw:
        m_tube = re.search(
            r'(?:ong|ong\s*tron|phi|d)\s*(\d+(?:[.,]\d+)?)(?:\s*(?:day|chieu\s*day|do\s*day)?\s*(\d+(?:[.,]\d+)?)\s*(?:ly|mm|dem)?)?\s*(?:thanh|sang|bang|ve|sang\s*loai)\s*(?:ong|ong\s*tron|phi|d)?\s*(\d+(?:[.,]\d+)?)(?:\s*(?:day|chieu\s*day|do\s*day)?\s*(\d+(?:[.,]\d+)?)\s*(?:ly|mm|dem)?)?',
            unaccented,
            re.I
        )
    if m_tube:
        o_d = float(m_tube.group(1).replace(',', '.'))
        o_t = float(m_tube.group(2).replace(',', '.')) if m_tube.group(2) else None
        n_d = float(m_tube.group(3).replace(',', '.'))
        n_t = float(m_tube.group(4).replace(',', '.')) if m_tube.group(4) else None
        part = extract_part(unaccented)
        thk_str = f" dày {n_t:g}mm" if n_t else ""
        return {
            'category': 'dimension_resize',
            'feature_type': 'tube_profile',
            'target_part': part,
            'axis': 'duong_kinh',
            'action': 'set',
            'old_value': o_d,
            'new_value': n_d,
            'wall_thickness': n_t,
            'unit': 'mm',
            'canonical_command': f"đổi ống tròn Ø{o_d:g} thành Ø{n_d:g}{thk_str} cho chi tiết {part or ''}".strip()
        }

    # 3.10. PERCENTAGE RESIZING & SCALING (THU NHỎ / PHÓNG TO %)
    m_pct = re.search(r'\b(thu\s*nho|phong\s*to|tang|giam|scale|ti\s*le|ty\s*le)\s*(?:kich\s*thuoc|toan\s*bo)?\s*(\d+(?:[.,]\d+)?)\s*(?:%|\bphan\s*tram\b)', unaccented)
    if m_pct:
        verb = m_pct.group(1)
        pct_val = float(m_pct.group(2).replace(',', '.'))
        is_down = any(k in verb for k in ('thu', 'giam'))
        scale_ratio = 1.0 - (pct_val / 100.0) if is_down else 1.0 + (pct_val / 100.0)
        part = extract_part(unaccented) or 'all'
        axis = extract_axis(unaccented)
        cmd_v = f"thu nhỏ {pct_val:g}%" if is_down else f"tăng kích thước {pct_val:g}%"
        cmd_p = f" cho chi tiết {part}" if part != 'all' else ""
        return {
            'category': 'dimension_resize',
            'action': 'scale_percent',
            'target_part': part,
            'axis': axis,
            'scale_ratio': scale_ratio,
            'delta_percent': -pct_val if is_down else pct_val,
            'canonical_command': f"{cmd_v}{cmd_p}"
        }

    # 3.11. CHAMFER & FILLET (VÁT MÉP & BO TRÒN GÓC)
    m_chamfer = re.search(r'\b(?:vat\s*mep|chamfer)\s*(?:c)?(\d+(?:[.,]\d+)?)\s*(?:thanh|sang|len|xuong|ve|den|->|→)\s*(?:c)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if not m_chamfer:
        m_chamfer = re.search(r'\b(?:vat\s*mep|chamfer)\s*(?:c)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_chamfer:
        c1 = float(m_chamfer.group(1).replace(',', '.'))
        c2 = float(m_chamfer.group(2).replace(',', '.')) if len(m_chamfer.groups()) > 1 and m_chamfer.group(2) else c1
        part = extract_part(unaccented)
        return {
            'category': 'dimension_resize',
            'feature_type': 'chamfer',
            'target_part': part,
            'axis': 'vat_mep',
            'action': 'set',
            'old_value': c1 if len(m_chamfer.groups()) > 1 and m_chamfer.group(2) else None,
            'new_value': c2,
            'unit': 'mm',
            'canonical_command': f"vát mép C{c2:g} cho chi tiết {part or ''}".strip()
        }

    m_fillet = re.search(r'\b(?:bo\s*tron|bo\s*goc|luon\s*goc|fillet|ban\s*kinh\s*goc)\s*(?:r)?(\d+(?:[.,]\d+)?)\s*(?:thanh|sang|len|xuong|ve|den|->|→)\s*(?:r)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if not m_fillet:
        m_fillet = re.search(r'\b(?:bo\s*tron|bo\s*goc|luon\s*goc|fillet)\s*(?:r)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_fillet:
        r1 = float(m_fillet.group(1).replace(',', '.'))
        r2 = float(m_fillet.group(2).replace(',', '.')) if len(m_fillet.groups()) > 1 and m_fillet.group(2) else r1
        part = extract_part(unaccented)
        return {
            'category': 'dimension_resize',
            'feature_type': 'fillet',
            'target_part': part,
            'axis': 'bo_goc',
            'action': 'set',
            'old_value': r1 if len(m_fillet.groups()) > 1 and m_fillet.group(2) else None,
            'new_value': r2,
            'unit': 'mm',
            'canonical_command': f"bo góc tròn R{r2:g} cho chi tiết {part or ''}".strip()
        }

    # 3.12. HOLE DIAMETER & HOLE PITCH (ĐƯỜNG KÍNH LỖ & KHOẢNG CÁCH TÂM LỖ)
    m_hole_dia = re.search(r'\b(?:duong\s*kinh\s*lo|phi\s*lo|lo\s*khoan|lo)\s*(?:phi|d|ø)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong|ve|den|->|→)\s*(?:phi|d|ø)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_hole_dia:
        h1 = float(m_hole_dia.group(1).replace(',', '.'))
        h2 = float(m_hole_dia.group(2).replace(',', '.'))
        part = extract_part(unaccented)
        return {
            'category': 'dimension_resize',
            'feature_type': 'hole_diameter',
            'target_part': part,
            'axis': 'duong_kinh',
            'action': 'set',
            'old_value': h1,
            'new_value': h2,
            'delta': h2 - h1,
            'unit': 'mm',
            'canonical_command': f"thay đổi đường kính lỗ chi tiết {part or ''} từ Ø{h1:g} thành Ø{h2:g}mm".strip()
        }

    m_hole_pitch = re.search(r'\b(?:khoang\s*cach\s*(?:tam\s*)?lo|tam\s*lo|buoc\s*lo)\s*(?:tu\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong|ve|den|->|→)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_hole_pitch:
        p1 = float(m_hole_pitch.group(1).replace(',', '.'))
        p2 = float(m_hole_pitch.group(2).replace(',', '.'))
        part = extract_part(unaccented)
        return {
            'category': 'dimension_resize',
            'feature_type': 'hole_pitch',
            'target_part': part,
            'axis': 'ngang',
            'action': 'set',
            'old_value': p1,
            'new_value': p2,
            'delta': p2 - p1,
            'unit': 'mm',
            'canonical_command': f"thay đổi khoảng cách tâm lỗ từ {p1:g}mm thành {p2:g}mm"
        }

    # 3.13. SYMMETRIC STRETCH (MỞ RỘNG ĐỀU SANG 2 BÊN)
    m_sym = re.search(r'\b(?:sang\s*(?:hai|2)\s*ben|ve\s*(?:hai|2)\s*phia|(?:hai|2)\s*dau)\s*(?:moi\s*ben)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_sym:
        half_amt = float(m_sym.group(1).replace(',', '.'))
        total_amt = half_amt * 2.0
        part = extract_part(unaccented)
        axis = extract_axis(unaccented)
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': axis,
            'action': 'increase_by',
            'fixed_anchor': 'center',
            'delta': total_amt,
            'delta_per_side': half_amt,
            'unit': 'mm',
            'canonical_command': f"mở rộng đều sang 2 bên mỗi bên {half_amt:g}mm (tổng cộng +{total_amt:g}mm)"
        }

    # 4. THICKNESS INTENT
    trans_words = r'(?:thanh|thành|sang|xuong|xuống|len|lên|con|còn|ve|về|la|là|=|den|đến|->|→|bang|bằng|(?:sua|sửa|chinh|chỉnh|thay|doi|đổi)\s*(?:kich\s*thuoc|kích\s*thước)?|(?:thay\s*)?(?:bang|bằng)\s*(?:loai\s*)?(?:ton|thep|sat|tam)?)'
    m_from_to = re.search(rf'(?:tu|từ\s*)?(?:[dDøØrR]|phi\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm|ly|dem)?\s*{trans_words}\s*(?:ban\s*kinh|r|phi|do\s*day|chieu\s*day|[dDøØrR]|ton|thep|sat|tam)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm|ly|dem)?', val_text)
    m_single_val = re.search(rf'{trans_words}\s*(?:ban\s*kinh|r|phi|chieu\s*(?:cao|dai|rong)|do\s*day|[dDøØrR]|ton|thep|sat|tam)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm|ly|dem)?', val_text)

    if is_explicit_thick:
        new_t = None
        old_t = None
        if m_from_to:
            old_t = float(m_from_to.group(1).replace(',', '.'))
            new_t = float(m_from_to.group(2).replace(',', '.'))
        elif m_single_val:
            new_t = float(m_single_val.group(1).replace(',', '.'))
        if new_t is not None and new_t <= 35.0:
            is_all = any(w in unaccented for w in ('tat ca', 'toan bo', 'het', 'tat ca lieu'))
            part = 'all' if is_all else extract_part(unaccented)
            has_plate_kw = any(w in unaccented for w in ('sat tam', 'thep tam', 'ton', 'tam'))
            if is_all or part == 'all':
                cmd_p = 'tất cả sắt tấm' if has_plate_kw else 'tất cả độ dày'
            elif part:
                cmd_p = f"chi tiết {part}"
            else:
                cmd_p = "sắt tấm" if has_plate_kw else "độ dày"
            from_part = f"từ {old_t:g}mm " if old_t is not None else ""
            return {
                'category': 'thickness',
                'target_part': 'all' if is_all else part,
                'action': 'set',
                'old_value': old_t,
                'new_value': new_t,
                'unit': 'mm',
                'canonical_command': f"đổi {cmd_p} {from_part}thành {new_t:g}mm"
            }

    # 5. AUTO-LAYOUT & COLLISION AVOIDANCE INTENT (NEW)
    is_layout = any(w in unaccented for w in (
        'tai bo cuc', 'bo tri lai', 'sap xep lai', 'tranh de khung ten', 'tranh de bang',
        'tranh va cham', 'auto layout', 'layout lai', 'don dep ban ve', 'chong de net', 'canh chinh lai'
    ))
    if is_layout:
        return {
            'category': 'auto_layout',
            'action': 're_layout',
            'target_part': extract_part(unaccented) or 'all',
            'canonical_command': 'tự động tái bố cục bản vẽ và chống đè nét khung tên / bảng BOM'
        }

    # 6. PROJECTION & DETAIL VIEW INTENT (NEW)
    is_detail_view = any(w in unaccented for w in ('trich phong to', 'hinh trich', 'phong to chi tiet', 'detail view', 'trich chi tiet'))
    is_projection_view = any(w in unaccented for w in ('sinh hinh chieu', 'tao hinh chieu', 'them hinh chieu', 'hinh chieu canh', 'hinh chieu dung', 'hinh chieu bang'))
    if is_detail_view or is_projection_view:
        m_scale = re.search(r'(?:ti\s*le|ty\s*le|scale)\s*(\d+)(?:\s*[:/]\s*(\d+))?', unaccented)
        scale_val = 2.0
        if m_scale:
            num = float(m_scale.group(1))
            den = float(m_scale.group(2)) if m_scale.group(2) else 1.0
            scale_val = num / max(den, 1.0)
        m_tag = re.search(r'\b(?:chi\s*tiet|hinh\s*trich|hinh)?\s*([A-Za-z]|[IVX]+)\b', unaccented)
        tag_val = m_tag.group(1).upper() if m_tag and m_tag.group(1).upper() not in ('TI', 'TY', 'LE', 'TO', 'THEM', 'SINH') else 'A'
        part = extract_part(unaccented)

        if is_detail_view:
            return {
                'category': 'projection_detail',
                'sub_type': 'detail_view',
                'target_part': part,
                'scale': scale_val,
                'tag': tag_val,
                'canonical_command': f"tạo hình trích phóng to chi tiết {part or tag_val} tỉ lệ {scale_val:g}:1"
            }
        else:
            side = 'left' if 'trai' in unaccented else 'right'
            return {
                'category': 'projection_detail',
                'sub_type': 'orthographic_side_view',
                'target_part': part,
                'view_side': side,
                'canonical_command': f"sinh hình chiếu cạnh {side} cho chi tiết {part or 'khung chân'}"
            }

    # 7. STRUCTURAL MECHANICS / FEA STRESS ANALYSIS INTENT (NEW)
    is_fea = any(w in unaccented for w in (
        'kiem tra do ben', 'tinh toan do vong', 'do vong', 'ung suat', 'tai trong',
        'kiem nghiem co hoc', 'tinh ben', 'safety factor', 'fea', 'stress', 'chiu tai'
    ))
    if is_fea:
        m_load = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:kg|tan|tấn|kn|n)\b', unaccented)
        payload = float(m_load.group(1).replace(',', '.')) if m_load else 100.0
        m_prof = re.search(r'(\d+[x*×]\d+(?:[x*×]\d+(?:\.\d+)?)?|d\d+(?:[x*×]\d+(?:\.\d+)?)?)', unaccented)
        profile_req = m_prof.group(1) if m_prof else "30x30x1.2"
        mat = 'inox304' if any(k in unaccented for k in ('inox', 'sus304')) else 'sat'
        part = extract_part(unaccented)
        return {
            'category': 'structural_fea',
            'target_part': part,
            'payload_kg': payload,
            'profile': profile_req,
            'material': mat,
            'canonical_command': f"kiểm nghiệm độ bền và độ võng tải trọng {payload:g}kg ({profile_req})"
        }

    # 8. MECHANISM CAD (GEARS, SPROCKETS, THREADS, CAMS) INTENT (NEW)
    is_gear = bool(re.search(r'\b(?:banh\s*rang|gear|banh\s*rang\s*tru|banh\s*rang\s*thang)\b', unaccented))
    is_sprocket = bool(re.search(r'\b(?:dia\s*xich|sprocket|nhong\s*xich|banh\s*xich)\b', unaccented))
    is_thread = bool(re.search(r'\b(?:ve\s*ren|tao\s*ren|sinh\s*ren|tien\s*ren|ren\s*metric|ren\s*m\d*|bulong\s*ren|ti\s*ren|ren\s*tieu\s*chuan)\b', unaccented))
    if is_gear or is_sprocket or is_thread:
        if is_gear:
            m_mod = re.search(r'(?:module|modul|mod|m)\s*[:=]?\s*(\d+(?:[.,]\d+)?)', unaccented)
            module_val = float(m_mod.group(1).replace(',', '.')) if m_mod else 2.0
            m_teeth = re.search(r'(\d+)\s*(?:rang|teeth|z)\b', unaccented)
            teeth_val = int(m_teeth.group(1)) if m_teeth else 24
            return {
                'category': 'mechanism_cad',
                'sub_type': 'gear',
                'module': module_val,
                'teeth': teeth_val,
                'canonical_command': f"sinh biên dạng bánh răng thân khai m={module_val:g}, Z={teeth_val}"
            }
        elif is_sprocket:
            m_pitch = re.search(r'(?:buoc|pitch|p)\s*[:=]?\s*(\d+(?:[.,]\d+)?)', unaccented)
            pitch_val = float(m_pitch.group(1).replace(',', '.')) if m_pitch else 12.7
            m_teeth = re.search(r'(\d+)\s*(?:rang|teeth|z)\b', unaccented)
            teeth_val = int(m_teeth.group(1)) if m_teeth else 18
            return {
                'category': 'mechanism_cad',
                'sub_type': 'sprocket',
                'pitch': pitch_val,
                'teeth': teeth_val,
                'canonical_command': f"sinh biên dạng đĩa xích tiêu chuẩn p={pitch_val:g}mm, Z={teeth_val}"
            }
        elif is_thread:
            m_dia = re.search(r'\bm(\d+)(?:[x*×](\d+))?', unaccented)
            dia_val = float(m_dia.group(1)) if m_dia else 10.0
            if m_dia and m_dia.group(2):
                len_val = float(m_dia.group(2))
            else:
                m_len = re.search(r'(?:dai|l)\s*[:=]?\s*(\d+(?:[.,]\d+)?)', unaccented)
                len_val = float(m_len.group(1).replace(',', '.')) if m_len else 40.0
            return {
                'category': 'mechanism_cad',
                'sub_type': 'thread',
                'nominal_dia': dia_val,
                'length': len_val,
                'canonical_command': f"sinh biên dạng ren tiêu chuẩn M{dia_val:g} dài {len_val:g}mm"
            }

    # 9. GEOMETRIC DIMENSION RESIZE
    has_from_to = bool(m_from_to)
    m_rel_dim = re.search(
        r'\b(tang|tăng|keo\s*dai|kéo\s*dài|keo\s*rong|kéo\s*rộng|them|thêm|giam|giảm|ha|hạ|nang|nâng|cat\s*bot|cắt\s*bớt|thu\s*ngan|thu\s*ngắn|thu\s*hep|thu\s*hẹp|bot|bớt|rut|rút)\s*(?:them|thêm|di|đi|len|lên|xuong|xuống)?\s*(?:kich\s*thuoc|kích\s*thước|chieu\s*(?:dai|dài|rong|rộng|cao|doc|dọc))?\s*(?:[a-zA-ZÀ-ỹ\s]{0,20}?)\s*(?:them|thêm|len|lên|di|đi|xuong|xuống)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm|ly)?\b',
        val_text,
        re.I
    )
    is_absolute_target = False
    if m_single_val:
        sv = float(m_single_val.group(1).replace(',', '.'))
        has_set_prep = bool(re.search(r'\b(?:thanh|thành|sang|=|la|là|ve|về|con|còn|den|đến)\b', unaccented))
        if has_set_prep or (sv >= 150.0 and any(w in unaccented for w in ('len', 'xuong'))):
            is_absolute_target = True

    if m_rel_dim and not has_from_to and not is_absolute_target:
        verb_norm = strip_accents(m_rel_dim.group(1).lower())
        amt = float(m_rel_dim.group(2).replace(',', '.'))
        is_down = verb_norm in ('giam', 'ha', 'cat bot', 'thu ngan', 'thu hep', 'bot', 'rut')
        action = 'decrease_by' if is_down else 'increase_by'
        delta = -amt if is_down else amt
        part = extract_part(unaccented)
        axis = extract_axis(unaccented)
        if any(k in verb_norm for k in ('keo rong', 'thu hep')):
            axis = 'ngang'
        elif any(k in verb_norm for k in ('nang', 'ha')):
            axis = 'doc'
        elif any(k in verb_norm for k in ('keo dai', 'thu ngan', 'cat bot', 'rut')):
            axis = 'dai'

        cmd_dir = f"hạ chiều {axis}" if is_down else f"tăng chiều {axis}"
        cmd_p = f" {part}" if part else ""
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': axis,
            'action': action,
            'delta': delta,
            'new_value': None,
            'unit': 'mm',
            'canonical_command': f"{cmd_dir}{cmd_p} {amt:g}mm"
        }

    if m_from_to:
        v1 = float(m_from_to.group(1).replace(',', '.'))
        v2 = float(m_from_to.group(2).replace(',', '.'))
        part = extract_part(unaccented)
        axis = extract_axis(unaccented)
        cmd_p = f"chi tiết {part} " if part else ""
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': axis,
            'action': 'set',
            'old_value': v1,
            'new_value': v2,
            'delta': v2 - v1,
            'unit': 'mm',
            'canonical_command': f"thay đổi {cmd_p}từ {v1:g}mm thành {v2:g}mm"
        }

    if m_single_val:
        v = float(m_single_val.group(1).replace(',', '.'))
        part = extract_part(unaccented)
        axis = extract_axis(unaccented)
        cmd_p = f" {part}" if part else ""
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': axis,
            'action': 'set',
            'old_value': None,
            'new_value': v,
            'unit': 'mm',
            'canonical_command': f"chiều {axis}{cmd_p} thành {v:g}mm"
        }

    # 10. DIRECT DIMENSION ASSIGNMENT (e.g. "chi tiết 5 dài 510", "chi tiết 18: dài 400", "chi tiết 5 cao 510")
    m_direct_dim = re.search(r'\b(?:chieu\s*(?:dai|rong|cao|sau)|dai|rong|cao|sau|duong\s*kinh|phi|do\s*day|day)\s*[:=]?\s*(?:[dDøØrR]|phi\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_direct_dim:
        v = float(m_direct_dim.group(1).replace(',', '.'))
        part = extract_part(unaccented)
        axis = extract_axis(unaccented)
        cmd_p = f" chi tiết {part}" if part else ""
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': axis,
            'action': 'set',
            'old_value': None,
            'new_value': v,
            'unit': 'mm',
            'canonical_command': f"chiều {axis}{cmd_p} thành {v:g}mm"
        }

    # 11. SHORTHAND COLON / EQUALS ASSIGNMENT (e.g. "chi tiết 1: 500", "ct 2 = 300", "chi tiết 3 là 250", "chi tiết 1: 500mm")
    m_colon_assign = re.search(r'\b(?:chi\s*tiet|ct|part|stt|muc|so)\b\s*(?:so|#)?\s*([a-zA-Z0-9_.-]+)\s*[:=]\s*(?:[dDøØrR]|phi\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if not m_colon_assign:
        m_colon_assign = re.search(r'\b(?:chi\s*tiet|ct|part|stt|muc|so)\b\s*(?:so|#)?\s*([a-zA-Z0-9_.-]+)\s+(?:la|thanh|sang|=|con)\s+(?:[dDøØrR]|phi\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\b', unaccented)
    if m_colon_assign:
        part = m_colon_assign.group(1)
        v = float(m_colon_assign.group(2).replace(',', '.'))
        axis = extract_axis(unaccented)
        return {
            'category': 'dimension_resize',
            'target_part': part,
            'axis': axis,
            'action': 'set',
            'old_value': None,
            'new_value': v,
            'unit': 'mm',
            'canonical_command': f"chi tiết {part} chiều {axis} thành {v:g}mm"
        }

    return None


def extract_intent_local(raw_req: str, context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Robust, deterministic local mechanical parser supporting both single and compound requests."""
    raw_s = raw_req.strip()
    if not raw_s:
        return None

    try:
        from backend.services.change_service import split_compound_request
        clauses = split_compound_request(raw_s)
    except Exception:
        clauses = [raw_s]

    if len(clauses) >= 2:
        parsed_subs = []
        for cl in clauses:
            cl_clean = cl.strip()
            if not cl_clean:
                continue
            sub_res = _extract_single_intent_local(cl_clean, context)
            if sub_res:
                parsed_subs.append(sub_res)

        if len(parsed_subs) >= 2:
            commands = [s.get('canonical_command', '') for s in parsed_subs if s.get('canonical_command')]
            return {
                'category': 'compound',
                'sub_intents': parsed_subs,
                'canonical_command': ' đồng thời '.join(commands) if commands else raw_s
            }
        elif len(parsed_subs) == 1:
            return parsed_subs[0]

    return _extract_single_intent_local(raw_s, context)


def extract_intent_llm(raw_req: str, context: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Intelligent fallback for complex, colloquial, or ambiguous natural language requests
    using the configured AI provider (Gemini / OpenAI / Ollama).
    """
    try:
        from backend.services.ai_provider import generate_plan, settings
        provider, model = settings()
    except Exception as e:
        LOG.warning("AI provider not available for intent fallback: %s", e)
        return None

    class LLMIntentResult(BaseModel):
        category: Literal[
            'dimension_resize', 'thickness', 'material', 'bom_quantity',
            'title_block', 'auto_layout', 'projection_detail', 'structural_fea', 'mechanism_cad'
        ] = 'dimension_resize'
        target_part: str = ''
        action: Literal['set', 'increase_by', 'decrease_by', 'scale_percent', 're_layout'] = 'set'
        axis: Optional[Literal['dai', 'rong', 'cao', 'day', 'duong_kinh', 'vat_mep', 'bo_goc']] = 'dai'
        old_value: Optional[float] = None
        new_value: Optional[float] = None
        delta: Optional[float] = None
        scale_ratio: Optional[float] = None
        field: Optional[str] = None
        canonical_command: str = ''

    prompt = (
        "Bạn là chuyên gia phân tích yêu cầu bản vẽ CAD cơ khí.\n"
        "Nhiệm vụ: Phân tích yêu cầu tự do thành JSON có các trường: category, target_part, action, axis, old_value, new_value, delta, scale_ratio, canonical_command.\n"
        "Các category chuẩn:\n"
        "- dimension_resize: đổi kích thước, đường kính, lỗ, vát mép, bo góc, phóng to/thu nhỏ\n"
        "- thickness: đổi độ dày sắt tấm/tôn (ly, mm, dem)\n"
        "- material: đổi vật liệu (Inox 304, SS400, SUS201, Nhôm 6061...)\n"
        "- bom_quantity: tăng/giảm/đổi số lượng chi tiết hoặc bu lông ốc vít\n"
        "- title_block: đổi người vẽ, ngày vẽ, tên bản vẽ trong khung tên\n"
        "- auto_layout: tái bố cục bản vẽ, chống đè nét khung tên\n"
        "- projection_detail: tạo hình trích phóng to chi tiết hoặc sinh hình chiếu cạnh\n"
        "- structural_fea: kiểm nghiệm độ bền, độ võng, tải trọng\n"
        "- mechanism_cad: sinh biên dạng bánh răng, đĩa xích, ren tiêu chuẩn"
    )
    parts = [{'text': f"Yêu cầu: {raw_req}"}]
    try:
        res = generate_plan(prompt, parts, LLMIntentResult)
        if res and res.category:
            d = res.model_dump()
            if not d.get('canonical_command'):
                d['canonical_command'] = raw_req
            d['llm_parsed'] = True
            LOG.info("LLM intent successfully interpreted: '%s' -> [%s] %s", raw_req, d.get('category'), d.get('canonical_command'))
            return d
    except Exception as llm_err:
        LOG.warning("LLM intent fallback skipped or timed out: %s", llm_err)
    return None


def understand_intent(raw_req: str, context: Optional[Dict[str, Any]] = None, source: Any = None, document_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Primary intent understanding entry point."""
    if not raw_req or not raw_req.strip():
        return None

    local_intent = extract_intent_local(raw_req, context)
    if local_intent:
        LOG.info("Local mechanical intent matched: %s -> %s", raw_req, local_intent.get('canonical_command'))
        return local_intent

    # Intelligent fallback to LLM when heuristic rules cannot parse the freeform prompt
    llm_intent = extract_intent_llm(raw_req, context)
    if llm_intent:
        return llm_intent

    return None


class ResizeIntent(BaseModel):
    model_config = ConfigDict(extra='ignore')
    operation: Literal['linear_resize', 'unsupported'] = 'unsupported'
    part_code: str = ''
    axis: str | None = None
    source_measurement: float | None = None
    measurement_mode: Literal['absolute', 'decrease_by', 'increase_by'] | None = None
    requested_measurement: float | None = None
    fixed_side: Literal['left', 'right', 'top', 'bottom', 'center', 'unspecified'] | None = None
    evidence_refs: list[str] = Field(default_factory=list, max_length=8)
    reason: str = Field(default='', max_length=200)


def compile_intent(context, request, clarifications, root_targets, source):
    """Fallback legacy vision intent compiler."""
    # Fast path: check local intent
    parsed = extract_intent_local(request, context)
    if parsed:
        return None, parsed
    return None, None
