"""Product Anatomy, Assembly Component Coupling, and Envelope/Chain Conflict Analyzer.

Phân tích bản vẽ lắp ráp (đặc biệt bản vẽ không tách riêng chi tiết hoặc cụm nhiều biến thể/chi tiết rời):
1. Nhận diện tên sản phẩm & liệt kê các bộ phận / hình chiếu trong bản vẽ.
2. Phân loại từng cụm / hình chiếu thành 3 nhóm:
   - `target`: Bộ phận / kích thước người dùng yêu cầu sửa trực tiếp.
   - `coupled_mating`: Bộ phận dính liền / lắp ghép / chiếu thẳng góc bắt buộc đổi theo để lắp khít.
   - `independent_unchanged`: Chi tiết tách rời, biến thể quy cách khác, phụ kiện không liên quan — giữ nguyên tuyệt đối.
3. Bảo toàn kích thước phủ bì không được yêu cầu sửa (`envelope_protection` & `chain_conflicts`):
   - Khi thay đổi chi tiết nội bộ (vd độ dày / khe nhỏ) mà không yêu cầu tăng phủ bì:
     + Nếu trong chuỗi còn khoảng tự do (`slack`), neo mặt ngoài cố định để co bù nội bộ.
     + Nếu các kích thước được yêu cầu cộng dồn vượt kích thước phủ bì (vd `2.5→3 + 9→10 + 2.5→3 = 16 > 14`),
       chặn việc tự ý kéo giãn phủ bì (`14→16`) hay kéo theo chi tiết khác (`4, 7, 12, 20, 23...`) và báo rõ xung đột.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Set, Tuple

from backend.services.dwg_constraint_solver import norm_vn


_GENERIC_STOPWORDS: Set[str] = {
    "chieu", "dai", "rong", "cao", "day", "kich", "thuoc", "duong", "kinh",
    "ban", "thanh", "tang", "giam", "them", "bot", "sua", "doi", "cap", "nhat",
    "chinh", "dung", "sai", "thep", "sat", "nhom", "inox", "chi", "tiet",
    "bo", "phan", "muc", "to", "so", "tu", "sang", "den", "len", "xuong",
    "mm", "cm", "m", "va", "voi", "cho", "cua", "trong", "ngoai", "han", "cat",
    "laser", "nham", "son", "ma", "rev", "ly", "dem", "li", "phan", "tac",
    "ve", "dwg", "cad", "file", "hinh", "chieu", "lap", "rap", "san", "pham",
    "cum", "hien", "tai", "nay", "giup", "toi", "can", "thay", "khong", "co",
    "cac", "nhieu", "it", "hay", "hoac", "con", "bi", "thanh", "lai", "ra",
    "vao", "tu", "ve", "phia", "ben", "trai", "phai", "tren", "duoi", "giua",
    "stt", "ct", "model", "sheet", "view",
    "dong", "thoi", "phu", "bi", "giu", "nguyen", "mo", "rong", "cho", "phep",
}

_FASTENER_KEYWORDS: Tuple[str, ...] = (
    "screw", "vis", "vit", "bulong", "bu long", "bolt", "nut", "tan rut", "tan",
    "washer", "long den", "rivet", "pin", "chot", "khoan o", "la o",
)

_FASTENER_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(fk) for fk in _FASTENER_KEYWORDS) + r")\b"
)


def _is_fastener_label(text: str) -> bool:
    """Khớp từ khóa phụ kiện (vít, bulong, tán...) theo ranh giới từ để không nhầm 'tán' với 'tăng'."""
    t_norm = norm_vn(text or "")
    if not t_norm:
        return False
    # Bỏ qua ghi chú tổng hợp bộ sản phẩm (vd "1 SET BAO GỒM 2 KHÓA VÀ 4 CON VIS") dính cạnh khung cụm chính
    if any(k in t_norm for k in ("bao gom", "table lock", "bo khoa", "1 set")):
        return False
    return bool(_FASTENER_RE.search(t_norm))


def classify_dimension_semantic_role(
    dim_info: Dict[str, Any],
    view_bbox: Optional[Dict[str, Any]] = None,
) -> str:
    """Phân loại vai trò hình học thực tế của đường Dim: thickness vs outer_height vs outer_length vs length vs internal_clearance."""
    ori = str(dim_info.get("orientation") or "").lower()
    etype = str(dim_info.get("entity_type") or "").lower()
    raw_txt = str(dim_info.get("text_override") or "").lower()
    if "diam" in ori or "diam" in etype or "%%c" in raw_txt or "ø" in raw_txt:
        return "diameter"
    if "rad" in ori or "rad" in etype:
        return "radius"

    try:
        meas = float(dim_info.get("measurement") or 0.0)
    except Exception:
        meas = 0.0
    ep1 = dim_info.get("ext_point_1") or dim_info.get("p1") or []
    ep2 = dim_info.get("ext_point_2") or dim_info.get("p2") or []
    is_vert = ori.startswith("vert") or (len(ep1) >= 2 and len(ep2) >= 2 and abs(float(ep2[1]) - float(ep1[1])) > abs(float(ep2[0]) - float(ep1[0])))

    vw = vh = 0.0
    vmn = vmx = None
    if isinstance(view_bbox, dict):
        vmn = view_bbox.get("min")
        vmx = view_bbox.get("max")
    elif isinstance(view_bbox, (list, tuple)) and len(view_bbox) >= 4:
        vmn = [view_bbox[0], view_bbox[1]]
        vmx = [view_bbox[2], view_bbox[3]]
    if vmn and vmx and len(vmn) >= 2 and len(vmx) >= 2:
        vw = max(0.0, float(vmx[0]) - float(vmn[0]))
        vh = max(0.0, float(vmx[1]) - float(vmn[1]))

    if is_vert:
        if vh > 0.0 and meas >= 0.58 * vh and meas >= 8.0:
            return "outer_height"
        if len(ep1) >= 2 and len(ep2) >= 2 and vmn and vmx and vh > 10.0:
            y0, y1 = min(float(ep1[1]), float(ep2[1])), max(float(ep1[1]), float(ep2[1]))
            touches_outer = abs(y0 - float(vmn[1])) <= 3.0 or abs(y1 - float(vmx[1])) <= 3.0
            if touches_outer and meas <= 6.5:
                return "thickness"
            if (y0 > float(vmn[1]) + 1.0 and y1 < float(vmx[1]) - 1.0) and meas <= 15.0 and meas <= 0.52 * vh:
                return "internal_clearance"
        if meas <= 6.0 or (vh > 10.0 and meas <= 12.0 and meas <= 0.32 * vh):
            return "thickness"
        return "height"

    # Horizontal / Aligned
    if vw > 0.0 and meas >= 0.58 * vw and meas >= 15.0:
        return "outer_length"
    if meas <= 6.0 or (vw > 10.0 and meas <= 12.0 and meas <= 0.30 * vw):
        return "thickness"
    return "length"


def _extract_meaningful_part_tokens(text: str) -> Set[str]:
    """Rút trích các từ khóa mang nghĩa tên bộ phận / chi tiết từ câu lệnh hoặc nhãn CAD."""
    s = norm_vn(text or "")
    s = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mm|cm|m|do|deg|x)?\b", " ", s)
    s = re.sub(r"[^a-z0-9_.-]+", " ", s)
    tokens = set()
    for tok in s.split():
        if len(tok) < 2 or tok in _GENERIC_STOPWORDS or tok.isdigit():
            continue
        tokens.add(tok)
    return tokens


def _extract_part_designators(text: str) -> Set[str]:
    """Nhận diện mã hiệu chi tiết gắn nhãn như CT1, P2, B03, VT-1..."""
    out: Set[str] = set()
    s = (text or "").upper()
    for m in re.finditer(r"\b(?:CT|VT|PK|MK|CN|KH|PT|PART|ITEM)[-_]?\d+[A-Z]?\b", s):
        out.add(m.group(0))
    for m in re.finditer(r"(?:CHI\s*TIẾT|CHI\s*TIET|MỤC|MUC|SỐ|SO)\s*([A-Z]?\d+[A-Z]?)\b", s):
        out.add(m.group(1))
    return out


def _boxes_overlap_or_touch(
    b1: Tuple[float, float, float, float],
    b2: Tuple[float, float, float, float],
    gap_tol: float = 14.0,
) -> bool:
    return not (
        b1[2] + gap_tol < b2[0]
        or b2[2] + gap_tol < b1[0]
        or b1[3] + gap_tol < b2[1]
        or b2[3] + gap_tol < b1[1]
    )


def _orthographically_aligned(
    b1: Tuple[float, float, float, float],
    b2: Tuple[float, float, float, float],
) -> bool:
    """Hai hình chiếu thẳng góc của cùng chi tiết có dải X hoặc Y chiếu thẳng vào nhau."""
    w1, h1 = max(1e-3, b1[2] - b1[0]), max(1e-3, b1[3] - b1[1])
    w2, h2 = max(1e-3, b2[2] - b2[0]), max(1e-3, b2[3] - b2[1])
    ov_x = max(0.0, min(b1[2], b2[2]) - max(b1[0], b2[0]))
    ov_y = max(0.0, min(b1[3], b2[3]) - max(b1[1], b2[1]))
    horiz_proj = ov_x >= 0.45 * min(w1, w2) and abs(w1 - w2) <= max(25.0, 0.25 * max(w1, w2))
    vert_proj = ov_y >= 0.45 * min(h1, h2) and abs(h1 - h2) <= max(25.0, 0.25 * max(h1, h2))
    return horiz_proj or vert_proj


def _extract_view_bboxes_and_labels(
    sheet_records: List[Dict[str, Any]],
    all_msp_texts_raw: List[Dict[str, Any]],
) -> Tuple[
    Dict[str, Tuple[float, float, float, float]],
    Dict[str, str],
    Dict[str, str],
    Dict[str, List[str]],
    Dict[str, str],
]:
    """Lập bảng bbox, sheet_id, sheet_name, nhãn văn bản lân cận cho từng view_id."""
    view_bboxes: Dict[str, Tuple[float, float, float, float]] = {}
    view_to_sheet_id: Dict[str, str] = {}
    view_to_sheet_name: Dict[str, str] = {}
    view_labels: Dict[str, List[str]] = {}
    view_tags: Dict[str, str] = {}

    for idx_rec, rec in enumerate(sheet_records):
        sh_id = str((rec.get("sheet") or {}).get("id") or f"sheet_{idx_rec + 1}")
        sh_name = str((rec.get("sheet") or {}).get("name") or sh_id)
        sbb = rec.get("bbox") or [0, 0, 0, 0]
        sheet_texts = [
            t for t in all_msp_texts_raw
            if sbb[0] <= t["x"] <= sbb[2] and sbb[1] <= t["y"] <= sbb[3] and t.get("plain")
        ]
        for v in rec.get("views") or []:
            vid = str(v.get("view_id") or "").strip()
            if not vid:
                continue
            vbb = v.get("bounding_box") or {}
            vmn, vmx = vbb.get("min") or [], vbb.get("max") or []
            if len(vmn) < 2 or len(vmx) < 2:
                continue
            box = (float(vmn[0]), float(vmn[1]), float(vmx[0]), float(vmx[1]))
            view_bboxes[vid] = box
            view_to_sheet_id[vid] = sh_id
            view_to_sheet_name[vid] = sh_name
            if v.get("view_tag"):
                view_tags[vid] = str(v["view_tag"])
            vw = box[2] - box[0]
            local_lbls: List[str] = []
            for t in sheet_texts:
                tx, ty = t["x"], t["y"]
                if box[0] - 25.0 <= tx <= box[2] + 25.0 and box[1] - 55.0 <= ty <= box[3] + 35.0:
                    pt = t["plain"].strip()
                    if 2 <= len(pt) <= 80 and not re.fullmatch(r"[\d.,/\s-]+", pt):
                        local_lbls.append(pt)
            local_lbls.sort(key=lambda s: (len(s) > 45, len(s)))
            view_labels[vid] = list(dict.fromkeys(local_lbls))[:6]
            if not local_lbls and vw < 110.0 and (box[3] - box[1]) < 110.0:
                view_labels[vid] = [f"Cụm chi tiết ({vid})"]

    return view_bboxes, view_to_sheet_id, view_to_sheet_name, view_labels, view_tags


def _resolve_tag_to_view_ids(
    drawing_map: Optional[Dict[str, Any]],
    views_all: List[Dict[str, Any]],
    tagged_lookup: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    tag_to_vid: Dict[str, str] = {}
    for vt, v in ((tagged_lookup or {}).get("views") or {}).items():
        if isinstance(v, dict):
            vid = str(v.get("view_id") or "")
            if vt and vid:
                tag_to_vid[str(vt).upper()] = vid
    for v in views_all:
        vid = str(v.get("view_id") or "")
        vt = str(v.get("view_tag") or "").upper()
        if vt and vid and vt not in tag_to_vid:
            tag_to_vid[vt] = vid
    for ar in (drawing_map or {}).get("auto_regions") or []:
        ar_views = ar.get("views")
        if isinstance(ar_views, dict):
            iter_views = ar_views.items()
        elif isinstance(ar_views, list):
            iter_views = (
                (str((v or {}).get("view_tag") or ""), v)
                for v in ar_views
                if isinstance(v, dict)
            )
        else:
            iter_views = ()
        for k, v in iter_views:
            if not isinstance(v, dict):
                continue
            vt = str(k or v.get("view_tag") or "").upper()
            vid = str(v.get("view_id") or "")
            if vt and vid and vt not in tag_to_vid:
                tag_to_vid[vt] = vid
    return tag_to_vid


def _infer_product_name(
    ai_raw: Dict[str, Any],
    sheet_records: List[Dict[str, Any]],
    all_msp_texts_raw: List[Dict[str, Any]],
) -> str:
    pname = str(ai_raw.get("product_name") or "").strip()
    if pname:
        return pname
    for rec in sheet_records:
        nm = str((rec.get("sheet") or {}).get("name") or "").strip()
        if nm and not nm.lower().startswith("sheet"):
            return nm
    return "Cụm sản phẩm lắp ráp CAD"


def analyze_assembly_components(
    sheet_records: List[Dict[str, Any]],
    request_text: str,
    all_msp_texts_raw: List[Dict[str, Any]],
    drawing_map: Optional[Dict[str, Any]] = None,
    ai_raw: Optional[Dict[str, Any]] = None,
    explicit_edit_handles: Optional[Set[str]] = None,
    base_transitions: Optional[List[Dict[str, Any]]] = None,
    all_rules: Optional[List[Dict[str, Any]]] = None,
    tagged_lookup: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Phân tích sản phẩm & xác định bộ phận mục tiêu / liên đới / tách rời giữ nguyên."""
    ai_raw = ai_raw or {}
    req_norm = norm_vn(request_text or "")
    explicit_global_req = any(
        k in req_norm
        for k in ("toan bo", "tat ca", "dong loat", "all parts", "ca bo")
    )

    views_all: List[Dict[str, Any]] = []
    for rec in sheet_records:
        views_all.extend(rec.get("views") or [])
    tag_to_vid = _resolve_tag_to_view_ids(drawing_map, views_all, tagged_lookup=tagged_lookup)
    view_bboxes, view_to_sheet_id, view_to_sheet_name, view_labels, view_tags = _extract_view_bboxes_and_labels(
        sheet_records, all_msp_texts_raw
    )

    is_unseparated_assembly = len(sheet_records) <= 2 and len(view_bboxes) >= 2
    product_name = _infer_product_name(ai_raw, sheet_records, all_msp_texts_raw)

    ai_components = list(ai_raw.get("assembly_components") or [])
    normalized_components: List[Dict[str, Any]] = []
    target_vids: Set[str] = set()
    coupled_vids: Set[str] = set()
    independent_vids: Set[str] = set()

    # Thu thập dim -> vid & dim measurements theo vid để dùng cho cả phân tích biến thể & label
    explicit_edit_handles = {str(h).upper() for h in (explicit_edit_handles or set()) if h}
    dim_to_vid: Dict[str, str] = {}
    dim_vals_by_vid: Dict[str, List[float]] = {}
    for rec in sheet_records:
        for d in rec.get("dims") or []:
            dh = str(d.get("handle") or "").upper()
            cl = (rec.get("dim_to_cluster") or {}).get(dh) or {}
            v_obj = cl.get("view") or {}
            vid_c = str(v_obj.get("view_id") or "")
            if not vid_c:
                pt = d.get("mid") or d.get("anchor")
                if pt:
                    best_a = 1e18
                    for v_cand_id, b in view_bboxes.items():
                        if b[0] - 12.0 <= pt[0] <= b[2] + 12.0 and b[1] - 12.0 <= pt[1] <= b[3] + 12.0:
                            a_v = (b[2] - b[0]) * (b[3] - b[1])
                            if a_v < best_a:
                                best_a = a_v
                                vid_c = v_cand_id
            if dh and vid_c:
                dim_to_vid[dh] = vid_c
                dim_vals_by_vid.setdefault(vid_c, []).append(float(d.get("measurement") or 0.0))
                if dh in explicit_edit_handles:
                    target_vids.add(vid_c)

    # 1. Đọc phân tích ngữ nghĩa từ Vision AI nếu có
    if ai_components:
        for comp in ai_components:
            cname = str(comp.get("component_name") or "").strip() or "Chi tiết bản vẽ"
            rel_raw = str(comp.get("relation_to_request") or "").strip().lower()
            if rel_raw not in ("target", "coupled_mating", "independent_unchanged"):
                rel_raw = "coupled_mating"
            vtags = [str(t).strip().upper() for t in (comp.get("view_tags") or []) if str(t).strip()]
            vids = [tag_to_vid[t] for t in vtags if t in tag_to_vid]
            sh_names = sorted({view_to_sheet_name[v] for v in vids if v in view_to_sheet_name})

            if rel_raw == "target":
                target_vids.update(vids)
                rel_lbl = "Chi tiết mục tiêu"
            elif rel_raw == "coupled_mating":
                coupled_vids.update(vids)
                rel_lbl = "Liên đới lắp ghép (đổi theo)"
            else:
                independent_vids.update(vids)
                rel_lbl = "Tách rời độc lập (giữ nguyên)"

            normalized_components.append(
                {
                    "component_name": cname,
                    "view_tags": vtags,
                    "view_ids": vids,
                    "sheet_names": sh_names,
                    "relation_to_request": rel_raw,
                    "relation_label": rel_lbl,
                    "contact_or_mating_with": str(comp.get("contact_or_mating_with") or "").strip(),
                    "reason": str(comp.get("reason") or "").strip(),
                    "edit_count": 0,
                }
            )

    # 2. Phân tích biến thể / quy cách khác nhau giữa các cụm (Multi-Transition Variant Guard)
    # Ví dụ user yêu cầu "2.5->3, 9->10": nếu 1 cụm/biến thể chỉ có 9 và ĐÃ dùng vách 3mm (không có 2.5mm nào),
    # không được mù quáng kéo 9->10 ở biến thể 3mm (vd bản QT 3mm trên M05-05-0061)!
    bt_list = list(base_transitions or [])
    variant_blocked_vids: Set[str] = set()
    if len(bt_list) >= 2 and all(float(t.get("old") or 0.0) < 35.0 for t in bt_list) and not explicit_global_req:
        # Tìm transition nhỏ nhất (ví dụ độ dày vách 2.5 -> 3.0) làm dấu hiệu phân biệt biến thể
        wall_trs = [t for t in bt_list if float(t.get("old") or 0.0) <= 6.0]
        if wall_trs:
            primary_wall = min(wall_trs, key=lambda x: float(x["old"]))
            w_old = float(primary_wall["old"])
            w_new = float(primary_wall["new"])
            other_olds = [float(t["old"]) for t in bt_list if t is not primary_wall]

            # Bước 2a: Kiểm tra trực tiếp từng view đơn lẻ (tránh gộp nhầm biến thể QT 3mm nằm thẳng hàng trên cùng tờ)
            vid_list = list(view_bboxes.keys())
            for vid in vid_list:
                v_vals = dim_vals_by_vid.get(vid, [])
                has_w_old = any(abs(mv - w_old) <= 0.25 for mv in v_vals)
                has_w_new = any(abs(mv - w_new) <= 0.25 for mv in v_vals)
                has_other = any(any(abs(mv - oo) <= 0.4 for mv in v_vals) for oo in other_olds)
                if has_other and has_w_new and not has_w_old:
                    variant_blocked_vids.add(vid)

            # Bước 2b: Gom các hình chiếu thẳng góc lân cận thuộc CÙNG quy cách (bỏ qua view đã bị cô lập biến thể)
            rem_vids = [v for v in vid_list if v not in variant_blocked_vids]
            parent_vg = {v: v for v in rem_vids}

            def _find_vg(x: str) -> str:
                while parent_vg[x] != x:
                    parent_vg[x] = parent_vg[parent_vg[x]]
                    x = parent_vg[x]
                return x

            for i in range(len(rem_vids)):
                for j in range(i + 1, len(rem_vids)):
                    va, vb = rem_vids[i], rem_vids[j]
                    if view_to_sheet_id.get(va) == view_to_sheet_id.get(vb):
                        ba, bb = view_bboxes[va], view_bboxes[vb]
                        gap_x = max(0.0, max(ba[0], bb[0]) - min(ba[2], bb[2]))
                        gap_y = max(0.0, max(ba[1], bb[1]) - min(ba[3], bb[3]))
                        if max(gap_x, gap_y) <= 180.0 and (_boxes_overlap_or_touch(ba, bb, gap_tol=25.0) or _orthographically_aligned(ba, bb)):
                            ra, rb = _find_vg(va), _find_vg(vb)
                            if ra != rb:
                                parent_vg[ra] = rb

            vg_groups: Dict[str, List[str]] = {}
            for v in rem_vids:
                vg_groups.setdefault(_find_vg(v), []).append(v)

            for _, g_vids in vg_groups.items():
                g_vals = [mv for v in g_vids for mv in dim_vals_by_vid.get(v, [])]
                has_w_old = any(abs(mv - w_old) <= 0.25 for mv in g_vals)
                has_w_new = any(abs(mv - w_new) <= 0.25 for mv in g_vals)
                has_other = any(any(abs(mv - oo) <= 0.4 for mv in g_vals) for oo in other_olds)
                if has_other and not has_w_old and has_w_new:
                    for gv in g_vids:
                        variant_blocked_vids.add(gv)

    # 3. Phân tích hình học + nhãn cục bộ khi offline hoặc bổ sung view tách rời
    req_part_tokens = _extract_meaningful_part_tokens(request_text)
    req_designators = _extract_part_designators(request_text)
    has_part_name_signal = bool(req_part_tokens or req_designators) and not explicit_global_req

    if not ai_components and has_part_name_signal and len(view_bboxes) >= 2:
        matched_vids_by_label: Set[str] = set()
        for vid, lbls in view_labels.items():
            if vid in variant_blocked_vids:
                continue
            joined = " ".join(lbls)
            lbl_tokens = _extract_meaningful_part_tokens(joined)
            lbl_desigs = _extract_part_designators(joined)
            desig_hit = bool(req_designators and (req_designators & lbl_desigs))
            token_overlap = len(req_part_tokens & lbl_tokens)
            joined_norm = norm_vn(joined)
            phrase_hit = (
                bool(req_part_tokens)
                and any(tok in joined_norm for tok in req_part_tokens if len(tok) >= 3)
                and (
                    token_overlap >= 1
                    or sum(1 for tok in req_part_tokens if tok in joined_norm) >= min(2, len(req_part_tokens))
                )
            )
            if desig_hit or phrase_hit:
                matched_vids_by_label.add(vid)

        if matched_vids_by_label and len(matched_vids_by_label) < len(view_bboxes):
            target_vids.update(matched_vids_by_label)
            spanning_pairs: Set[Tuple[str, str]] = set()
            for rec in sheet_records:
                for d in rec.get("dims") or []:
                    p1, p2 = d.get("p1"), d.get("p2")
                    if not p1 or not p2:
                        continue
                    touch1 = [
                        vid for vid, b in view_bboxes.items()
                        if b[0] - 20.0 <= p1[0] <= b[2] + 20.0 and b[1] - 20.0 <= p1[1] <= b[3] + 20.0
                    ]
                    touch2 = [
                        vid for vid, b in view_bboxes.items()
                        if b[0] - 20.0 <= p2[0] <= b[2] + 20.0 and b[1] - 20.0 <= p2[1] <= b[3] + 20.0
                    ]
                    for v1 in touch1:
                        for v2 in touch2:
                            if v1 != v2:
                                spanning_pairs.add((v1, v2))
                                spanning_pairs.add((v2, v1))

            rule_vals = [float(r.get("old") or 0.0) for r in (all_rules or base_transitions or []) if float(r.get("old") or 0.0) > 0]
            changed = True
            while changed:
                changed = False
                active_pool = target_vids | coupled_vids
                for vid, vbb in view_bboxes.items():
                    if vid in active_pool or vid in variant_blocked_vids:
                        continue
                    v_lbl_toks = _extract_meaningful_part_tokens(" ".join(view_labels.get(vid) or []))
                    v_has_distinct_label = bool(v_lbl_toks) and not bool(v_lbl_toks & req_part_tokens)
                    for tv in active_pool:
                        tbb = view_bboxes.get(tv)
                        if not tbb:
                            continue
                        is_spanning = (tv, vid) in spanning_pairs
                        is_touching = _boxes_overlap_or_touch(tbb, vbb, gap_tol=12.0)
                        is_ortho = _orthographically_aligned(tbb, vbb)
                        has_mating_dim = any(
                            any(abs(dv - rv) <= 0.6 for rv in rule_vals)
                            for dv in dim_vals_by_vid.get(vid, [])
                        )
                        if is_spanning or is_touching or (is_ortho and not v_has_distinct_label):
                            coupled_vids.add(vid)
                            changed = True
                            break
                        ov_x = max(0.0, min(tbb[2], vbb[2]) - max(tbb[0], vbb[0]))
                        ov_y = max(0.0, min(tbb[3], vbb[3]) - max(tbb[1], vbb[1]))
                        loose_ortho = (
                            ov_x >= 0.35 * min(tbb[2] - tbb[0], vbb[2] - vbb[0])
                            or ov_y >= 0.35 * min(tbb[3] - tbb[1], vbb[3] - vbb[1])
                        )
                        if loose_ortho and has_mating_dim and not v_has_distinct_label:
                            coupled_vids.add(vid)
                            changed = True
                            break

            active_pool = target_vids | coupled_vids
            for vid in view_bboxes:
                if vid not in active_pool:
                    independent_vids.add(vid)

    # 4. Đưa thêm các cụm biến thể / chi tiết phụ kiện tách rời (ví dụ Vít / Khác quy cách 3mm) vào bảng components
    if variant_blocked_vids:
        target_vids -= variant_blocked_vids
        coupled_vids -= variant_blocked_vids
        independent_vids.update(variant_blocked_vids)

    # Bổ sung phân tách theo giá trị dim cho các view còn lại (khi AI chưa liệt kê đủ)
    if not normalized_components and (target_vids or independent_vids or view_bboxes):
        rule_olds = [float(t.get("old") or 0.0) for t in bt_list if float(t.get("old") or 0.0) > 0]
        for vid in sorted(view_bboxes.keys()):
            if vid in variant_blocked_vids:
                rel = "independent_unchanged"
                rel_lbl = "Biến thể khác quy cách (giữ nguyên)"
                contact = "Cụm đã ở quy cách mục tiêu / không dùng thông số gốc yêu cầu"
                reason = "Không chứa kích thước gốc cần đổi (đã khác quy cách) nên giữ nguyên toàn bộ."
            elif vid in target_vids:
                rel = "target"
                rel_lbl = "Chi tiết mục tiêu"
                contact = "Chứa kích thước mục tiêu trực tiếp"
                reason = "Chi tiết được yêu cầu chỉnh sửa."
            elif vid in coupled_vids:
                rel = "coupled_mating"
                rel_lbl = "Liên đới lắp ghép (đổi theo)"
                contact = "Chiếu thẳng góc hoặc lắp ghép tiếp xúc với chi tiết mục tiêu"
                reason = "Gắn liền kết cấu với chi tiết mục tiêu nên đồng bộ theo."
            elif vid in independent_vids:
                rel = "independent_unchanged"
                rel_lbl = "Tách rời độc lập (giữ nguyên)"
                contact = "Tách rời độc lập khỏi bộ phận yêu cầu sửa"
                reason = "Chi tiết rời không liên kết trực tiếp với phần cần sửa — giữ nguyên."
            else:
                # Kiểm tra xem view có chứa dim nào khớp yêu cầu hoặc nhãn phụ kiện (Vít/Screw) không
                vvals = dim_vals_by_vid.get(vid, [])
                hits_req = bool(rule_olds) and any(any(abs(mv - ro) <= 0.4 for ro in rule_olds) for mv in vvals)
                lbl_joined = " ".join(view_labels.get(vid) or [])
                is_fastener = _is_fastener_label(lbl_joined)
                if is_fastener or (rule_olds and not hits_req):
                    independent_vids.add(vid)
                    rel = "independent_unchanged"
                    rel_lbl = "Chi tiết rời không liên quan (giữ nguyên)"
                    contact = "Chi tiết phụ kiện / kích thước độc lập"
                    reason = "Không chứa kích thước yêu cầu chỉnh sửa — giữ nguyên 100%."
                elif hits_req:
                    target_vids.add(vid)
                    rel = "target"
                    rel_lbl = "Chi tiết mục tiêu"
                    contact = "Chứa kích thước trong yêu cầu"
                    reason = "Chứa thông số người dùng yêu cầu thay đổi."
                else:
                    continue

            lbl = (view_labels.get(vid) or [f"Cụm {vid}"])[0]
            normalized_components.append(
                {
                    "component_name": lbl,
                    "view_tags": [view_tags[vid]] if vid in view_tags else [vid],
                    "view_ids": [vid],
                    "sheet_names": [view_to_sheet_name.get(vid, "")],
                    "relation_to_request": rel,
                    "relation_label": rel_lbl,
                    "contact_or_mating_with": contact,
                    "reason": reason,
                    "edit_count": 0,
                }
            )

    # Khi Vision AI gom quá nhiều view (vd V1..V19) vào cùng một nhóm target/coupled trên bản vẽ lắp ghép gộp,
    # tinh lọc lại theo thực tế hình học: chỉ view nào thực sự chứa kích thước khớp rule mới là `target`,
    # view khớp chiều chiếu trực giao không thuộc biến thể khác là `coupled_mating`, còn lại (lỗ vít, biến thể khác, chi tiết rời) chuyển sang `independent_unchanged`.
    filter_rule_olds = [float(r.get("old") or 0.0) for r in (all_rules or bt_list or []) if float(r.get("old") or 0.0) > 0]
    if is_unseparated_assembly and ai_components and filter_rule_olds and not explicit_global_req:
        def _vid_hits_rules(vid_chk: str) -> bool:
            if _is_fastener_label(" ".join(view_labels.get(vid_chk) or [])):
                return False
            if vid_chk in variant_blocked_vids:
                return False
            return any(
                any(abs(mv - ro) <= (0.6 if ro >= 30.0 else 0.25) for ro in filter_rule_olds)
                for mv in dim_vals_by_vid.get(vid_chk, [])
            )

        direct_hit_vids = {v for v in (target_vids | coupled_vids) if _vid_hits_rules(v)}
        if not direct_hit_vids:
            direct_hit_vids = {v for v in view_bboxes if _vid_hits_rules(v)}
        if direct_hit_vids and len((target_vids | coupled_vids) - direct_hit_vids) > 0:
            re_target: Set[str] = set(direct_hit_vids)
            re_coupled: Set[str] = set()
            re_indep: Set[str] = set(independent_vids)
            for vid_c in list((target_vids | coupled_vids) - direct_hit_vids):
                if vid_c in variant_blocked_vids or _is_fastener_label(" ".join(view_labels.get(vid_c) or [])):
                    re_indep.add(vid_c)
                    continue
                vbb_c = view_bboxes.get(vid_c)
                is_ortho_neighbor = False
                if vbb_c:
                    for dh_v in direct_hit_vids:
                        dbb_h = view_bboxes.get(dh_v)
                        if not dbb_h or view_to_sheet_id.get(vid_c) != view_to_sheet_id.get(dh_v):
                            continue
                        gap_x = max(0.0, max(vbb_c[0], dbb_h[0]) - min(vbb_c[2], dbb_h[2]))
                        gap_y = max(0.0, max(vbb_c[1], dbb_h[1]) - min(vbb_c[3], dbb_h[3]))
                        if max(gap_x, gap_y) <= 150.0 and (_boxes_overlap_or_touch(vbb_c, dbb_h, gap_tol=15.0) or _orthographically_aligned(vbb_c, dbb_h)):
                            is_ortho_neighbor = True
                            break
                if is_ortho_neighbor:
                    re_coupled.add(vid_c)
                else:
                    re_indep.add(vid_c)

            target_vids = re_target
            coupled_vids = re_coupled
            independent_vids = re_indep
            refined_components: List[Dict[str, Any]] = []
            extra_indep_vids: List[str] = []
            for comp in normalized_components:
                rel_c = comp.get("relation_to_request")
                if rel_c == "independent_unchanged":
                    refined_components.append(comp)
                    continue
                kept_vids = [v for v in (comp.get("view_ids") or []) if v in (target_vids | coupled_vids)]
                dropped_vids = [v for v in (comp.get("view_ids") or []) if v not in (target_vids | coupled_vids)]
                extra_indep_vids.extend(dropped_vids)
                if kept_vids:
                    comp_t_vids = [v for v in kept_vids if v in target_vids]
                    comp_c_vids = [v for v in kept_vids if v in coupled_vids]
                    if comp_t_vids:
                        refined_components.append({
                            **comp,
                            "view_ids": comp_t_vids,
                            "view_tags": [view_tags.get(v, v) for v in comp_t_vids],
                            "sheet_names": sorted({view_to_sheet_name[v] for v in comp_t_vids if v in view_to_sheet_name}),
                            "relation_to_request": "target",
                            "relation_label": "Chi tiết mục tiêu",
                        })
                    if comp_c_vids:
                        refined_components.append({
                            **comp,
                            "component_name": f"Hình chiếu liên đới ({len(comp_c_vids)} cụm)",
                            "view_ids": comp_c_vids,
                            "view_tags": [view_tags.get(v, v) for v in comp_c_vids],
                            "sheet_names": sorted({view_to_sheet_name[v] for v in comp_c_vids if v in view_to_sheet_name}),
                            "relation_to_request": "coupled_mating",
                            "relation_label": "Liên đới lắp ghép (đổi theo)",
                        })
            if extra_indep_vids:
                uniq_drop = list(dict.fromkeys(extra_indep_vids))
                refined_components.append({
                    "component_name": f"Chi tiết rời / biến thể không chứa kích thước sửa ({len(uniq_drop)} cụm)",
                    "view_tags": [view_tags.get(v, v) for v in uniq_drop],
                    "view_ids": uniq_drop,
                    "sheet_names": sorted({view_to_sheet_name[v] for v in uniq_drop if v in view_to_sheet_name}),
                    "relation_to_request": "independent_unchanged",
                    "relation_label": "Tách rời độc lập (giữ nguyên)",
                    "contact_or_mating_with": "Không chứa kích thước yêu cầu / thuộc cụm độc lập",
                    "reason": "Không chứa kích thước được yêu cầu chỉnh sửa — hệ thống giữ nguyên 100%.",
                    "edit_count": 0,
                })
            if refined_components:
                normalized_components = refined_components

    allowed_view_ids = (target_vids | coupled_vids) - variant_blocked_vids
    # Trên bản vẽ lắp ghép nhiều tờ riêng biệt (multi_sheet_assembly), bộ phân tích cây BOM/quan hệ nhiều cấp
    # đã tính sẵn danh sách quy tắc dây chuyền (`all_rules`, vd Ct2 225->230 => C1/C3/C6 247->252 => Khung tổng 250->255).
    # Nếu Vision AI gắn nhầm cụm cha kế thừa đó là `independent_unchanged`, mở khóa lại các view chứa dim khớp `all_rules`.
    explicit_requested_only_confirmed = any(
        k in req_norm
        for k in (
            "ap dung truc tiep",
            "khong dong bo chi tiet khac",
            "khong doi chi tiet khac",
            "bo qua canh bao phu bi",
        )
    )
    all_rule_olds = [float(r.get("old") or 0.0) for r in (all_rules or base_transitions or []) if float(r.get("old") or 0.0) > 0]
    if (not is_unseparated_assembly) and (not explicit_requested_only_confirmed) and all_rule_olds:
        cascade_promoted_vids: Set[str] = set()
        for vid in list(independent_vids):
            if vid in variant_blocked_vids:
                continue
            lbl_joined = " ".join(view_labels.get(vid) or [])
            if _is_fastener_label(lbl_joined):
                continue
            vvals = dim_vals_by_vid.get(vid, [])
            if any(any(abs(mv - ro) <= (0.6 if ro >= 30.0 else 0.25) for ro in all_rule_olds) for mv in vvals):
                cascade_promoted_vids.add(vid)
        if cascade_promoted_vids:
            independent_vids -= cascade_promoted_vids
            coupled_vids.update(cascade_promoted_vids)
            allowed_view_ids.update(cascade_promoted_vids)
            for comp in normalized_components:
                comp_vids = set(comp.get("view_ids") or [])
                if comp_vids & cascade_promoted_vids and comp.get("relation_to_request") == "independent_unchanged":
                    comp["relation_to_request"] = "coupled_mating"
                    comp["relation_label"] = "Liên đới lắp ghép (đổi theo)"
                    comp["reason"] = "Đồng bộ theo dây chuyền kích thước nhiều tờ."

    # Chốt chặn Vision AI: hình chiếu chứa ĐỦ mọi thông số người dùng yêu cầu (vd cả 2.5 và 9) chính là
    # hình thể hiện bộ phận mục tiêu -> không được xếp "tách rời / không liên quan" để chặn sửa.
    # (Hình lắp trong số đó vẫn được giữ nguyên bởi quy tắc hình lắp ở resolve_envelope_and_chain_constraints.)
    req_bt_olds = [float(t.get("old") or 0.0) for t in (bt_list or []) if float(t.get("old") or 0.0) > 0]
    # Chỉ dùng khi có >= 2 thông số khác nhau: một số đơn lẻ (vd 800) trùng trên chi tiết tách rời là chuyện thường.
    # Không áp dụng khi người dùng tự nói về phủ bì (họ đã chỉ rõ phạm vi đổi tổng).
    if len({round(v, 2) for v in req_bt_olds}) >= 2 and not explicit_requested_only_confirmed and "phu bi" not in req_norm:
        full_target_vids = {
            vid
            for vid, vvals in dim_vals_by_vid.items()
            if all(any(abs(float(mv) - ro) <= (0.6 if ro >= 30.0 else 0.25) for mv in vvals) for ro in req_bt_olds)
        }
        rescued = full_target_vids & independent_vids
        if rescued:
            independent_vids -= rescued
            allowed_view_ids.update(rescued)

    blocked_view_ids: Set[str] = set()
    if independent_vids and not explicit_global_req:
        for vid in independent_vids:
            if vid in allowed_view_ids:
                continue
            vbb = view_bboxes.get(vid)
            overlaps_active = False
            if vbb and allowed_view_ids:
                for av in allowed_view_ids:
                    abb = view_bboxes.get(av)
                    if abb and _boxes_overlap_or_touch(vbb, abb, gap_tol=0.0):
                        overlaps_active = True
                        break
            if not overlaps_active:
                blocked_view_ids.add(vid)

    # Xác định chính sách đồng bộ phủ bì & chi tiết liên quan tùy theo bản chất sản phẩm
    ai_env_behavior = str(ai_raw.get("envelope_behavior") or "").strip().lower()
    explicit_sync_envelope_kw = any(
        k in req_norm
        for k in ("dong bo phu bi", "tang phu bi", "tang kich thuoc phu bi", "cho phep tang phu bi", "mo rong phu bi", "keo phu bi", "doi phu bi", "tang chieu cao phu bi", "tang chieu ngang phu bi")
    )
    has_multi_sheet_cascade = (not is_unseparated_assembly) and len(all_rules or []) > len(bt_list) and any(
        float(t.get("old") or 0.0) >= 30.0 for t in bt_list
    )
    explicit_preserve_kw = any(
        k in req_norm
        for k in ("giu nguyen", "chi tiet roi", "khong doi phu bi", "khong thay doi kich thuoc tong", "tach roi")
    )
    has_multi_small_variant_signal = bool(variant_blocked_vids) or (
        len(bt_list) >= 2 and all(float(t.get("old") or 0.0) < 30.0 for t in bt_list)
    )
    # Khi user chỉ yêu cầu sửa ĐỘ DÀY tấm mỏng (< 15mm, không sửa chiều cao/chiều dài/ống kết cấu),
    # mặc định giữ nguyên chiều cao phủ bì bên ngoài (đẩy độ dày ăn vào phần khe/bậc nội bộ nếu có)
    is_pure_thickness_request = (
        bool(bt_list)
        and all(
            (t.get("role") == "thickness" or any(k in req_norm for k in ("do day", "be day", "chieu day", "tam day")))
            and float(t.get("old") or 0.0) < 15.0
            for t in bt_list
        )
        and not any(k in req_norm for k in ("chieu cao", "chieu dai", "duong kinh", "vanh", "ong", "khung"))
    )
    has_large_structural_req = any(
        float(t.get("old") or 0.0) >= 30.0 or t.get("role") in ("length", "height", "diameter", "outer_radius")
        for t in bt_list
    )
    if explicit_requested_only_confirmed:
        envelope_behavior = "requested_only"
    elif explicit_sync_envelope_kw:
        envelope_behavior = "propagate_to_related_parts"
    elif (explicit_preserve_kw or has_multi_small_variant_signal or is_pure_thickness_request) and (
        explicit_preserve_kw or not has_large_structural_req
    ):
        # Không cho phép Vision AI tự bật propagate_to_related_parts làm vượt rào kiểm tra phủ bì với các thông số nhỏ < 30mm
        envelope_behavior = "preserve_outer_envelope"
    elif has_multi_sheet_cascade and ai_env_behavior == "preserve_outer_envelope":
        envelope_behavior = "propagate_to_related_parts"
    elif ai_env_behavior in ("propagate_to_related_parts", "preserve_outer_envelope"):
        envelope_behavior = ai_env_behavior
    else:
        envelope_behavior = "propagate_to_related_parts"

    return {
        "product_name": product_name,
        "analysis_mode": "unseparated_assembly" if is_unseparated_assembly else ("multi_sheet_assembly" if len(sheet_records) > 2 else "single_part"),
        "is_unseparated_assembly": is_unseparated_assembly,
        "envelope_behavior": envelope_behavior,
        "reasoning": str(ai_raw.get("reasoning_summary") or "").strip(),
        "components": normalized_components,
        "chain_conflicts": [] if explicit_requested_only_confirmed else list(ai_raw.get("chain_conflicts") or []),
        "allowed_view_ids": sorted(allowed_view_ids),
        "blocked_view_ids": sorted(blocked_view_ids),
    }


def attach_dimension_body_connectivity(
    sheet_records: List[Dict[str, Any]],
    doc: Any,
    requested_olds: List[float],
    foot_tol: float = 1.5,
) -> None:
    """Gắn cho mỗi kích thước thẳng tập "khối liền" (connected body) mà 2 chân đường gióng chạm vào.

    Khối liền = tập nét LINE/ARC/POLYLINE... chạm nhau (touch-connected) trên cùng tờ. Hai kích thước chỉ
    liên đới hình học khi chúng đo trên CÙNG một khối liền; khe/khoảng cách tới chi tiết tách rời không
    tạo thành chuỗi cứng, nên đổi nó không được kéo theo phủ bì của chi tiết khác.

    Ghi vào ``rec["dim_feet_bodies"] = {handle: [set_bodies_p1, set_bodies_p2]}``. Chỉ tính cho tờ có
    kích thước khớp giá trị được yêu cầu (tiết kiệm thời gian trên bản vẽ lớn).
    """
    if doc is None or not requested_olds:
        return
    try:
        from backend.services.vlm_constraint_graph_service import extract_spatial_clusters
        from shapely.geometry import Point
    except Exception:
        return

    for rec in sheet_records:
        dims = [d for d in (rec.get("dims") or []) if d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular")]
        if not dims:
            continue
        if not any(abs(float(d.get("measurement") or 0.0) - ro) <= 0.6 for d in dims for ro in requested_olds):
            continue
        sbb = rec.get("bbox") or ((rec.get("sheet") or {}).get("bbox") or [])[:4]
        if not sbb or len(sbb) < 4:
            continue
        try:
            sc = extract_spatial_clusters(doc, tuple(float(x) for x in sbb[:4]))
        except Exception:
            continue
        clusters = sc.get("clusters") or []
        recs_by_h = sc.get("records_by_handle") or {}

        def _bodies_at(pt: Any) -> Set[str]:
            if not pt or len(pt) < 2:
                return set()
            x, y = float(pt[0]), float(pt[1])
            p = Point(x, y)
            out: Set[str] = set()
            for cl in clusters:
                bx = cl["bbox"]
                if x < bx[0] - foot_tol or x > bx[2] + foot_tol or y < bx[1] - foot_tol or y > bx[3] + foot_tol:
                    continue
                for h in cl["handles"]:
                    r = recs_by_h.get(h)
                    if r is not None and float(r["geom"].distance(p)) <= foot_tol:
                        out.add(str(cl["cluster_id"]))
                        break
            return out

        # Hình chiếu có chèn block của bộ phận khác (núm vặn, vít...) => dấu hiệu hình lắp nhiều chi tiết
        flags: Dict[str, bool] = {}
        for vid_s, ent_hs in (rec.get("view_scope_map") or {}).items():
            has_ins = False
            for eh in ent_hs or []:
                try:
                    ent = doc.entitydb.get(str(eh))
                except Exception:
                    ent = None
                if ent is not None and ent.dxftype() == "INSERT":
                    has_ins = True
                    break
            flags[str(vid_s)] = has_ins
        rec["view_insert_flags"] = flags

        rec["dim_feet_bodies"] = {
            str(d.get("handle") or "").upper(): [_bodies_at(d.get("p1")), _bodies_at(d.get("p2"))] for d in dims
        }


def dims_share_rigid_body(rec: Dict[str, Any], parent: Dict[str, Any], seg: Dict[str, Any]) -> Optional[bool]:
    """True nếu `parent` (vd phủ bì 14) đo trên chính khối liền chứa `seg` (vd khe 9 / độ dày 2.5).

    Điều kiện: có một khối liền chứa CẢ HAI chân của parent và ít nhất một chân của seg. Nếu parent nối
    hai chi tiết tách rời, hoặc seg nằm trên chi tiết khác, thì không liên đới.
    Trả về None khi không đủ dữ liệu hình học (để caller dùng luật dự phòng).
    """
    feet = rec.get("dim_feet_bodies") or {}
    pf = feet.get(str(parent.get("handle") or "").upper())
    sf = feet.get(str(seg.get("handle") or "").upper())
    if not pf or not sf or not pf[0] or not pf[1] or not (sf[0] or sf[1]):
        return None
    parent_bodies = pf[0] & pf[1]
    return bool(parent_bodies & (sf[0] | sf[1]))


def resolve_envelope_and_chain_constraints(
    sheet_records: List[Dict[str, Any]],
    base_transitions: List[Dict[str, Any]],
    all_rules: List[Dict[str, Any]],
    blocked_view_ids: Set[str],
    request_text: str = "",
    envelope_behavior: str = "propagate_to_related_parts",
) -> Dict[str, Any]:
    """Kiểm tra chuỗi kích thước nội bộ khi sản phẩm dùng chính sách bảo toàn phủ bì (`preserve_outer_envelope`).

    - Với sản phẩm lắp ghép cứng cần kéo theo các chi tiết liên quan (`propagate_to_related_parts`),
      cho phép đồng bộ kích thước liên đới và phủ bì theo kết cấu sản phẩm.
    - Với sản phẩm / yêu cầu ở chế độ `preserve_outer_envelope`:
      + Nếu trong chuỗi còn khoảng tự do (`unmatched_slack`), neo cạnh ngoài của `P` cố định để co bù nội bộ.
      + Nếu toàn bộ các đoạn trong chuỗi đều bị khóa và tổng mới != `P`, ghi nhận `chain_conflicts`
        và chặn co giãn chồng lấn làm biến dạng `P`.
    """
    req_norm = norm_vn(request_text or "")
    explicit_preserve_req = any(
        k in req_norm
        for k in ("giu nguyen", "khong doi", "khong thay doi", "bao toan")
    )
    explicit_expand_req = any(
        k in req_norm
        for k in ("dong bo phu bi", "tang phu bi", "tang kich thuoc phu bi", "cho phep tang phu bi", "mo rong phu bi", "keo phu bi", "doi phu bi", "tang chieu cao phu bi", "tang chieu ngang phu bi")
    )
    has_large_or_explicit_envelope_req = explicit_expand_req or any(
        float(t.get("old") or 0.0) >= 30.0
        or t.get("role") in ("length", "height", "diameter", "outer_radius")
        for t in (base_transitions or [])
    ) or (
        not explicit_preserve_req
        and any(k in req_norm for k in ("phu bi", "chieu cao tong", "chieu dai tong", "kich thuoc tong"))
    )

    chain_conflicts: List[Dict[str, Any]] = []
    conflict_blocked_handles: Set[str] = set()
    anchor_overrides: Dict[str, Dict[str, Any]] = {}
    protected_envelope_handles: Set[str] = set()

    if (
        envelope_behavior != "preserve_outer_envelope"
        or not base_transitions
        or has_large_or_explicit_envelope_req
    ):
        return {
            "chain_conflicts": chain_conflicts,
            "conflict_blocked_handles": conflict_blocked_handles,
            "anchor_overrides": anchor_overrides,
            "protected_envelope_handles": protected_envelope_handles,
        }

    req_olds = [float(t["old"]) for t in base_transitions if float(t.get("old") or 0.0) > 0]
    req_rules = [t for t in base_transitions if float(t.get("old") or 0.0) > 0]

    def _find_matching_rule(m_val: float) -> Optional[Dict[str, Any]]:
        for r in req_rules:
            tol = 0.6 if r["old"] >= 30.0 else 0.25
            if abs(m_val - float(r["old"])) <= tol:
                return r
        return None

    views_with_values: List[Tuple[str, str, Set[float]]] = []
    view_blocks: Dict[Tuple[str, str], Set[str]] = {}
    for rec in sheet_records:
        sh_name = str((rec.get("sheet") or {}).get("name") or (rec.get("sheet") or {}).get("id") or "")
        dims = rec.get("dims") or []
        dims_by_view: Dict[str, List[Dict[str, Any]]] = {}
        sheet_odims_by_ori: Dict[str, List[Dict[str, Any]]] = {"Horizontal": [], "Vertical": []}
        for d in dims:
            if d.get("is_circular") or d.get("orientation") not in ("Horizontal", "Vertical"):
                continue
            dh = str(d.get("handle") or "").upper()
            vid = str(((rec.get("dim_to_cluster") or {}).get(dh) or {}).get("view", {}).get("view_id") or "_sheet")
            if vid in blocked_view_ids:
                continue
            dims_by_view.setdefault(vid, []).append(d)
            sheet_odims_by_ori[d["orientation"]].append(d)

        for vid, vdims in dims_by_view.items():
            v_vals = {round(float(mr["old"]), 2) for d in vdims for mr in [_find_matching_rule(float(d["measurement"]))] if mr is not None}
            if v_vals:
                views_with_values.append((sh_name, vid, v_vals))
            for ori in ("Horizontal", "Vertical"):
                ax = 0 if ori == "Horizontal" else 1
                odims = [d for d in vdims if d.get("orientation") == ori]
                if len(odims) < 2:
                    continue
                # Duyệt từng kích thước bao phủ lớn hơn mọi thông số trong yêu cầu
                # (ưu tiên kích thước ngay trong view, sau đó tới kích thước chiếu vuông góc đồng trục trên cùng tờ)
                seen_parent_h = set()
                parents: List[Dict[str, Any]] = []
                # Phủ bì từ hình chiếu khác trên tờ chỉ được xét khi có dữ liệu khối liền để kiểm chứng;
                # thiếu dữ liệu thì chỉ dùng phủ bì cùng hình chiếu (tránh gán nhầm 14 của chi tiết khác).
                parent_sources = (odims, sheet_odims_by_ori.get(ori) or []) if rec.get("dim_feet_bodies") else (odims,)
                for src_list in parent_sources:
                    for d in sorted(src_list, key=lambda x: -float(x["measurement"])):
                        dh_p = str(d.get("handle") or "").upper()
                        if dh_p in seen_parent_h:
                            continue
                        if all(abs(float(d["measurement"]) - ro) > 0.6 for ro in req_olds) and float(d["measurement"]) > max(req_olds) + 0.5:
                            seen_parent_h.add(dh_p)
                            parents.append(d)
                for p in parents:
                    p0 = min(float(p["p1"][ax]), float(p["p2"][ax]))
                    p1 = max(float(p["p1"][ax]), float(p["p2"][ax]))
                    p_meas = float(p["measurement"])
                    if p1 - p0 <= 1e-3:
                        continue

                    # Tìm các dim con nằm trong [p0, p1] và sắp theo chuỗi liên tiếp không chồng nhau
                    inside_cands = []
                    for c in odims:
                        if c is p:
                            continue
                        c0 = min(float(c["p1"][ax]), float(c["p2"][ax]))
                        c1 = max(float(c["p1"][ax]), float(c["p2"][ax]))
                        if c0 >= p0 - 0.8 and c1 <= p1 + 0.8 and (c1 - c0) < (p1 - p0) - 0.5:
                            inside_cands.append((c0, c1, c))
                    inside_cands.sort(key=lambda x: (round(x[0], 2), x[1] - x[0]))

                    # Chia thành các làn chuỗi (chain lanes) đi trọn từ p0 -> p1
                    def _find_complete_chains(start_coord: float, used_indices: List[int]) -> List[List[Dict[str, Any]]]:
                        if abs(start_coord - p1) <= 1.0 and len(used_indices) >= 2:
                            return [[inside_cands[i][2] for i in used_indices]]
                        chains_out: List[List[Dict[str, Any]]] = []
                        for idx_c, (c0, c1, c_obj) in enumerate(inside_cands):
                            if idx_c in used_indices:
                                continue
                            if abs(c0 - start_coord) <= 1.0:
                                chains_out.extend(_find_complete_chains(c1, used_indices + [idx_c]))
                                if len(chains_out) >= 4:
                                    break
                        return chains_out

                    chains = _find_complete_chains(p0, [])
                    for ch in chains:
                        matched = []
                        slack = []
                        for seg in ch:
                            mr = _find_matching_rule(float(seg["measurement"]))
                            if mr is not None:
                                matched.append((seg, mr))
                            else:
                                slack.append(seg)
                        if not matched:
                            continue
                        # Chỉ coi là chuỗi cứng khi phủ bì P và đoạn được sửa nằm trên CÙNG một khối liền.
                        # Chi tiết tách rời (không chạm nhau) => đổi đoạn này không kéo theo / không ép P.
                        p_in_view = any(p is od for od in odims)
                        shares = [dims_share_rigid_body(rec, p, seg) for seg, _ in matched]
                        if any(s is False for s in shares):
                            continue
                        # Phủ bì mượn từ hình chiếu khác: chỉ dùng khi hình học XÁC NHẬN cùng khối (không đoán theo tọa độ)
                        if not p_in_view and not all(s is True for s in shares):
                            continue

                        protected_envelope_handles.add(str(p["handle"]).upper())
                        sum_new = sum(float(mr["new"]) for _, mr in matched) + sum(float(s["measurement"]) for s in slack)
                        delta_total = sum(float(mr["delta"]) for _, mr in matched)

                        has_spacious_slack = any(float(s["measurement"]) >= 6.0 for s in slack)
                        can_absorb_into_slack = bool(slack) and (sum(float(mr["new"]) for _, mr in matched) < p_meas - 0.4) and (
                            explicit_preserve_req or has_spacious_slack or delta_total <= 0.0
                        )
                        if can_absorb_into_slack:
                            # Có khoảng trống nội bộ chưa khóa => neo sát biên ngoài của P để co bù vào slack
                            for seg, mr in matched:
                                sh_seg = str(seg["handle"]).upper()
                                s0 = min(float(seg["p1"][ax]), float(seg["p2"][ax]))
                                s1 = max(float(seg["p1"][ax]), float(seg["p2"][ax]))
                                ep1_v = float(seg["p1"][ax])
                                # Neo cạnh nào gần biên ngoài p0 hoặc p1 nhất để không làm dịch cạnh phủ bì P
                                dist_p0 = abs(s0 - p0)
                                dist_p1 = abs(s1 - p1)
                                if dist_p0 <= dist_p1:
                                    anchor_mode_ov = "xline1" if abs(ep1_v - s0) <= 0.5 else "xline2"
                                else:
                                    anchor_mode_ov = "xline2" if abs(ep1_v - s0) <= 0.5 else "xline1"
                                anchor_overrides[sh_seg] = {
                                    "anchor_mode": anchor_mode_ov,
                                    "protected_parent_handle": str(p["handle"]).upper(),
                                    "protected_parent_meas": p_meas,
                                    "protected_parent_span": [p0, p1],
                                    "inward_axis": ori,
                                    "anchor_at_lo": dist_p0 <= dist_p1,
                                    "delta": float(mr["delta"]),
                                    "seg_span": [s0, s1],
                                    "slack_absorber_handles": [str(sl["handle"]).upper() for sl in slack],
                                }
                        elif abs(sum_new - p_meas) > 0.25:
                            # Toàn bộ các đoạn trong chuỗi đều bị khóa và tổng mới != phủ bì P đang giữ nguyên => Xung đột chuỗi!
                            parts_expr = " + ".join(f"{float(mr['new']):g}" for _, mr in matched)
                            if slack:
                                parts_expr += " + " + " + ".join(f"{float(s['measurement']):g}" for s in slack)
                            c_handles = [str(seg["handle"]).upper() for seg, _ in matched]
                            conflict_blocked_handles.update(c_handles)
                            view_blocks.setdefault((sh_name, vid), set()).update(c_handles)
                            v_lo = min(min(float(dv["p1"][ax]), float(dv["p2"][ax])) for dv in odims)
                            v_hi = max(max(float(dv["p1"][ax]), float(dv["p2"][ax])) for dv in odims)
                            chain_conflicts.append(
                                {
                                    "view_id": vid,
                                    "sheet_name": sh_name,
                                    # P bao trọn chiều cao/ngang của cả hình chiếu + có block bộ phận khác => hình lắp
                                    "spans_full_view": abs(p0 - v_lo) <= 0.8 and abs(p1 - v_hi) <= 0.8,
                                    "view_has_component_insert": bool((rec.get("view_insert_flags") or {}).get(vid)),
                                    "orientation": ori,
                                    "protected_dim_handle": str(p["handle"]).upper(),
                                    "protected_value": round(p_meas, 2),
                                    "requested_sum": round(sum_new, 2),
                                    "conflict_delta": round(sum_new - p_meas, 2),
                                    "conflicting_dim_handles": c_handles,
                                    "matched_values": sorted({round(float(mr["old"]), 2) for _, mr in matched}),
                                    "reason": (
                                        f"Trên bản vẽ {sh_name}: tổng chuỗi kích thước sau sửa ({parts_expr} = {sum_new:g} mm) "
                                        f"vượt kích thước phủ bì đang giữ nguyên {p_meas:g} mm "
                                        f"(chênh {sum_new - p_meas:+g} mm). Đã giữ nguyên {p_meas:g} mm, chưa tự ý kéo giãn."
                                    ),
                                }
                            )

                # Nếu view đó đã có xung đột với chuỗi tổng (vd 2.5 + 9 + 2.5 = 14 bị ép thành 16 trên cùng cụm),
                # bảo vệ toàn bộ các kích thước trong chuỗi song song còn lại trên view đó không bị cắt kéo sai (vd 2.5 + 11.5 = 14)
                if any(cc["view_id"] == vid for cc in chain_conflicts):
                    for d_v in odims:
                        if _find_matching_rule(float(d_v["measurement"])) is not None:
                            conflict_blocked_handles.add(str(d_v["handle"]).upper())
                            view_blocks.setdefault((sh_name, vid), set()).add(str(d_v["handle"]).upper())

                # Fallback cho cụm hình chiếu phụ khi người vẽ lược bỏ dim tổng P (vd chỉ ghi 2.5 + 11.5 hoặc 2.5 + 9 + 2.5 không ghi 14):
                # Nếu một đoạn bề dày nằm sát biên ngoài của cụm và tiếp giáp trực tiếp một khoảng slack nội bộ, neo mặt ngoài co vào slack.
                v_min = min(min(float(dv["p1"][ax]), float(dv["p2"][ax])) for dv in odims)
                v_max = max(max(float(dv["p1"][ax]), float(dv["p2"][ax])) for dv in odims)
                if (v_max - v_min) > max(req_olds) + 0.5:
                    for dv in odims:
                        sh_dv = str(dv.get("handle") or "").upper()
                        if sh_dv in anchor_overrides or sh_dv in conflict_blocked_handles:
                            continue
                        mr_dv = _find_matching_rule(float(dv["measurement"]))
                        if mr_dv is None:
                            continue
                        s0 = min(float(dv["p1"][ax]), float(dv["p2"][ax]))
                        s1 = max(float(dv["p1"][ax]), float(dv["p2"][ax]))
                        ep1_v = float(dv["p1"][ax])
                        at_lo_edge = abs(s0 - v_min) <= 0.8
                        at_hi_edge = abs(s1 - v_max) <= 0.8
                        if not (at_lo_edge ^ at_hi_edge):
                            continue
                        adj_slack = []
                        for ds in odims:
                            if ds is dv or _find_matching_rule(float(ds["measurement"])) is not None:
                                continue
                            c0 = min(float(ds["p1"][ax]), float(ds["p2"][ax]))
                            c1 = max(float(ds["p1"][ax]), float(ds["p2"][ax]))
                            if at_lo_edge and abs(c0 - s1) <= 0.8 and c1 > s1 + 1.0:
                                adj_slack.append(ds)
                            elif at_hi_edge and abs(c1 - s0) <= 0.8 and c0 < s0 - 1.0:
                                adj_slack.append(ds)
                        if adj_slack:
                            if at_lo_edge:
                                anchor_mode_fb = "xline1" if abs(ep1_v - s0) <= 0.5 else "xline2"
                            else:
                                anchor_mode_fb = "xline2" if abs(ep1_v - s0) <= 0.5 else "xline1"
                            anchor_overrides[sh_dv] = {
                                "anchor_mode": anchor_mode_fb,
                                "protected_parent_handle": "",
                                "protected_parent_meas": round(v_max - v_min, 2),
                                "protected_parent_span": [v_min, v_max],
                                "inward_axis": ori,
                                "anchor_at_lo": at_lo_edge,
                                "delta": float(mr_dv["delta"]),
                                "seg_span": [s0, s1],
                                "slack_absorber_handles": [str(sl["handle"]).upper() for sl in adj_slack],
                            }

    # Hình lắp vs hình chi tiết: nếu mọi thông số được sửa trong chuỗi xung đột còn xuất hiện ở hình chiếu khác
    # KHÔNG xung đột (hình chi tiết của bộ phận), thì sửa ở hình chi tiết; hình lắp này giữ nguyên toàn bộ
    # (phủ bì + các đoạn trong chuỗi vẫn bị chặn qua conflict_blocked_handles), không hỏi người dùng.
    #
    # Quy tắc (đã xác nhận với người dùng trên bộ khóa M05):
    #  - Hình CHI TIẾT (một chi tiết): chuỗi đổi thì kích thước bao của CHÍNH chi tiết đó đổi theo
    #    (vd chân móc 9→10 + tai 2.5→3 => 11.5→13), không hỏi.
    #  - Hình LẮP (P bao trọn cả hình chiếu và có block bộ phận khác như núm/vít): giữ nguyên toàn bộ
    #    (14, 11.5, 2.5, 9 trong hình lắp) khi thông số đã được sửa ở hình chi tiết.
    #  - Chỉ hỏi người dùng khi hình lắp là nơi DUY NHẤT thể hiện thông số đó.
    asm_views = {
        (cf["sheet_name"], cf["view_id"])
        for cf in chain_conflicts
        # P bao trọn cả hình chiếu + có block bộ phận khác => hình lắp. Hình chi tiết có kèm núm/chốt
        # (P không bao trọn) vẫn sửa, các bộ phận kèm theo được khóa đứng yên lúc co giãn.
        if cf.get("spans_full_view") and cf.get("view_has_component_insert")
    }
    propagated_detail_chains: List[Dict[str, Any]] = []
    asm_conflicts: List[Dict[str, Any]] = []
    for cf in chain_conflicts:
        if (cf["sheet_name"], cf["view_id"]) in asm_views:
            asm_conflicts.append(cf)
        else:
            propagated_detail_chains.append(cf)
    # Bỏ chặn các đoạn trong hình chi tiết để chúng co giãn và kích thước bao tự cập nhật theo
    keep_blocked: Set[str] = set()
    for key, hs in view_blocks.items():
        if key in asm_views:
            keep_blocked |= hs
    for key, hs in view_blocks.items():
        if key not in asm_views:
            conflict_blocked_handles -= (hs - keep_blocked)
    # Kích thước bao của hình chi tiết đã được cho đổi theo => bỏ mọi neo "co vào khoảng trống để giữ phủ bì"
    # gắn với chính phủ bì đó (nếu giữ lại, đoạn 2.5 sẽ co ngược vào trong và ép đoạn 9 kề bên còn 9.5).
    released_parents = {str(cf["protected_dim_handle"]).upper() for cf in propagated_detail_chains}
    for h_ov in [h for h, ov in anchor_overrides.items() if str(ov.get("protected_parent_handle") or "").upper() in released_parents]:
        anchor_overrides.pop(h_ov, None)
        protected_envelope_handles.discard(h_ov)
    protected_envelope_handles -= released_parents

    free_values: Set[float] = set()
    for sh_v, vid_v, vals in views_with_values:
        if (sh_v, vid_v) not in asm_views:
            free_values |= vals
    kept_assembly_views: List[Dict[str, Any]] = []
    remaining_conflicts: List[Dict[str, Any]] = []
    for cf in asm_conflicts:
        mv = set(cf.get("matched_values") or [])
        if mv and mv <= free_values:
            kept_assembly_views.append(cf)
        else:
            remaining_conflicts.append(cf)
    chain_conflicts = remaining_conflicts

    # Khử trùng lặp chain_conflicts theo (view_id, protected_value, requested_sum)
    dedup_conflicts: List[Dict[str, Any]] = []
    seen_cf = set()
    for cf in chain_conflicts:
        ck = (cf["view_id"], cf["protected_value"], cf["requested_sum"])
        if ck not in seen_cf:
            seen_cf.add(ck)
            dedup_conflicts.append(cf)

    return {
        "chain_conflicts": dedup_conflicts,
        "kept_assembly_views": kept_assembly_views,
        "propagated_detail_chains": propagated_detail_chains,
        "conflict_blocked_handles": conflict_blocked_handles,
        "anchor_overrides": anchor_overrides,
        "protected_envelope_handles": protected_envelope_handles,
    }


def collect_blocked_only_entity_handles(
    rec: Dict[str, Any],
    blocked_view_ids: Set[str],
    allowed_view_ids: Optional[Set[str]] = None,
) -> Set[str]:
    """Thu thập các entity handles CHỈ thuộc view tách rời (blocked), không dùng chung với view target/coupled."""
    if not blocked_view_ids:
        return set()
    vsm = rec.get("view_scope_map") or {}
    blocked_h: Set[str] = set()
    active_h: Set[str] = set()
    for vid, handles in vsm.items():
        if vid in blocked_view_ids:
            blocked_h.update(str(h).upper() for h in handles if h)
        elif not allowed_view_ids or vid in allowed_view_ids:
            active_h.update(str(h).upper() for h in handles if h)
    return blocked_h - active_h
