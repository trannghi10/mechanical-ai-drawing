from __future__ import annotations

import json
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
import logging
import os
import re
import unicodedata
from typing import Any, Dict, List, Optional

import httpx

from backend.services import catalog_service as storage

logger = logging.getLogger(__name__)


def _norm_vn(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.lower().replace("đ", "d")).strip()


def _extract_pairs(text: str) -> List[Dict[str, float]]:
    """Cặp 'cũ -> mới' trong yêu cầu: dùng CHUNG bộ đọc với bước lập kế hoạch sửa (mọi cách viết: thành / lên / còn /
    -> / => / thay A bằng B / 'B (đang A)' / AxB thành MxN) để khoanh vùng và sửa luôn khớp nhau."""
    try:
        from backend.services.dwg_constraint_solver import parse_explicit_transitions

        out: List[Dict[str, float]] = []
        for t in parse_explicit_transitions(text):
            p = {"old": float(t["old"]), "new": float(t["new"])}
            if not any(abs(q["old"] - p["old"]) < 1e-6 and abs(q["new"] - p["new"]) < 1e-6 for q in out):
                out.append(p)
        if out:
            return out
    except Exception:
        logger.debug("Shared transition parser failed; falling back", exc_info=True)
    pairs: List[Dict[str, float]] = []
    for m in re.finditer(
        r"(?:(?:từ|tu)\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thành|thanh|lên|len|xuống|xuong|sang|->|➔|→|đến|den)\s*(\d+(?:[.,]\d+)?)",
        str(text or ""),
        flags=re.IGNORECASE,
    ):
        try:
            o = float(m.group(1).replace(",", "."))
            n = float(m.group(2).replace(",", "."))
            if abs(o - n) > 1e-4:
                pairs.append({"old": o, "new": n})
        except Exception:
            pass
    return pairs


def _load_plan_context(document_id: str, plan_id: Optional[str]) -> Optional[Dict[str, Any]]:
    folder = storage.folder(document_id)
    cp_dir = folder / "change-plans"
    if not cp_dir.is_dir():
        return None
    if plan_id:
        pfile = cp_dir / f"{plan_id}.json"
        if pfile.is_file():
            try:
                return json.loads(pfile.read_text(encoding="utf-8"))
            except Exception:
                pass
    cand = sorted(
        (f for f in cp_dir.glob("*.json") if f.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for f in cand[:1]:
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def _extract_product_analysis(plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(plan, dict):
        return {}
    pa = plan.get("product_analysis")
    if isinstance(pa, dict) and pa:
        return pa
    aeb = plan.get("autocad_edit_batch")
    if isinstance(aeb, dict):
        apa = aeb.get("_product_analysis")
        if isinstance(apa, dict) and apa:
            return apa
    return {}


def _extract_conflicts(plan: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not isinstance(plan, dict):
        return []
    pa = _extract_product_analysis(plan)
    raw = plan.get("chain_conflicts") or pa.get("chain_conflicts") or []
    return [c for c in raw if isinstance(c, dict)]


def _conflict_protected_val(c: Dict[str, Any]) -> float:
    for k in ("protected_value", "preserved_dim", "outer_dim", "envelope_dim"):
        try:
            v = float(c.get(k) or 0.0)
            if v > 0:
                return v
        except Exception:
            pass
    return 0.0


def _conflict_requested_val(c: Dict[str, Any]) -> float:
    for k in ("requested_sum", "required_new_outer", "new_chain_sum", "requested_outer"):
        try:
            v = float(c.get(k) or 0.0)
            if v > 0:
                return v
        except Exception:
            pass
    return 0.0


def _load_doc_summary_context(document_id: str, plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    sheets = storage.load_fresh_sheets(document_id)
    real_sheets = [s for s in sheets if s.get("category") != "reference"]
    sh_names = [str(s.get("name") or s.get("id") or "") for s in real_sheets]
    pa = _extract_product_analysis(plan)
    prod_name = str(pa.get("product_name") or (sh_names[0] if sh_names else document_id)).strip()
    comps = [
        {
            "name": str(c.get("component_name") or "").strip(),
            "relation": str(c.get("relation_label") or c.get("relation_to_request") or "").strip(),
            "reason": str(c.get("reason") or "").strip(),
        }
        for c in (pa.get("components") or [])
        if isinstance(c, dict) and c.get("component_name")
    ]
    sample_dims: List[str] = []
    for s in real_sheets[:6]:
        for dm in (s.get("dimensions") or s.get("dims") or [])[:10]:
            s_dm = str(dm).strip()
            if s_dm and s_dm not in sample_dims:
                sample_dims.append(s_dm)
    sample_texts: List[str] = []
    for s in real_sheets[:6]:
        for tx in (s.get("texts") or [])[:8]:
            s_tx = str(tx).strip()
            if s_tx and s_tx not in sample_texts and len(s_tx) <= 120:
                sample_texts.append(s_tx)
    return {
        "product_name": prod_name,
        "sheet_names": sh_names,
        "components": comps,
        "sample_dims": sample_dims[:30],
        "sample_texts": sample_texts[:25],
    }


def _primary_conflict_info(conflicts: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not conflicts:
        return None
    best = max(
        (c for c in conflicts if isinstance(c, dict) and _conflict_protected_val(c) > 0),
        key=_conflict_protected_val,
        default=None,
    )
    if not best:
        return None
    pv = round(_conflict_protected_val(best), 2)
    rv = round(_conflict_requested_val(best), 2)
    ori = str(best.get("orientation") or "")
    ori_phrase = (
        "chiều cao phủ bì"
        if ori == "Vertical"
        else ("chiều ngang phủ bì" if ori == "Horizontal" else "kích thước phủ bì")
    )
    return {
        "p_outer": pv,
        "r_outer": rv,
        "ori": ori,
        "ori_phrase": ori_phrase,
        "sheet_name": str(best.get("sheet_name") or "").strip(),
    }


def _build_conflict_explanation_text(
    plan: Optional[Dict[str, Any]],
    current_request: str,
) -> str:
    conflicts = _extract_conflicts(plan)
    if not conflicts:
        return ""
    seen_r: List[str] = []
    lines = ["⚠️ **Ràng buộc hình học phát hiện trên bản vẽ:**"]
    for cf in conflicts[:3]:
        if isinstance(cf, dict) and cf.get("reason"):
            clean_r = re.sub(r"\bCụm\s*\[VIEW_\d+\]\s*", "", str(cf["reason"]), flags=re.IGNORECASE).strip()
            if clean_r not in seen_r:
                seen_r.append(clean_r)
                lines.append(f"• {clean_r}")
    lines.append(
        "Vì các đoạn này nối tiếp chung đường đo trong CAD, tăng đồng thời tất cả đoạn con sẽ làm kích thước tổng cùng biên tăng theo; "
        "còn các bộ phận tách rời khác không dùng chung đường đo luôn được giữ nguyên."
    )
    lines.append(
        "👉 Bạn có thể **chọn 1 phương án bên dưới** hoặc **nhắn trực tiếp yêu cầu** muốn ưu tiên giữ/sửa thông số nào."
    )
    return "\n".join(lines)


def _try_gemini_chat_answer(
    doc_ctx: Dict[str, Any],
    plan: Optional[Dict[str, Any]],
    current_request: str,
    user_message: str,
) -> Optional[str]:
    if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
        return None
    try:
        from backend.services.gemini_service import settings as gemini_settings
        key, _ = gemini_settings()
    except Exception:
        return None
    if not key:
        return None

    conflicts = _extract_conflicts(plan)
    prompt_ctx = {
        "san_pham": doc_ctx.get("product_name"),
        "cac_ban_ve": doc_ctx.get("sheet_names"),
        "bo_phan": doc_ctx.get("components"),
        "kich_thuoc_tieu_bieu": doc_ctx.get("sample_dims"),
        "ghi_chu_ban_ve": doc_ctx.get("sample_texts"),
        "yeu_cau_hien_tai": current_request,
        "xung_dot_chuoi": [c.get("reason") for c in conflicts if isinstance(c, dict) and c.get("reason")],
        "so_lenh_sua": len((plan or {}).get("edits") or []),
    }
    sys_msg = (
        "Bạn là trợ lý kỹ sư CAD cơ khí của hệ thống DWG. Trả lời bằng tiếng Việt ngắn gọn, rõ ràng, dễ hiểu "
        "(không dùng mã nội bộ như VIEW_XX hay handle hex), chỉ dựa trên dữ liệu bản vẽ được cung cấp trong JSON, "
        "không tự bịa kích thước phủ bì hay thông số không có trong bản vẽ."
    )
    user_msg = (
        f"Dữ liệu bản vẽ hiện tại:\n{json.dumps(prompt_ctx, ensure_ascii=False)}\n\n"
        f"Câu hỏi / tin nhắn của người dùng:\n{user_message}"
    )
    body = {
        "systemInstruction": {"parts": [{"text": sys_msg}]},
        "contents": [{"role": "user", "parts": [{"text": user_msg}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 450},
    }
    from backend.services.gemini_http import model_chain, post_generate
    for model_name in model_chain("gemini-2.5-flash", "gemini-2.5-flash-lite")[:4]:
        try:
            resp = post_generate(model_name, key, body, timeout=10.0, attempts=1)
            if resp.status_code in (404, 429, 500, 502, 503):
                continue
            resp.raise_for_status()
            data = resp.json()
            cands = data.get("candidates") or []
            parts = cands[0].get("content", {}).get("parts", []) if cands else []
            out = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
            if out:
                return out
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# Live chat agent: grounded Q&A + turning free-form requests into drawing edits
# ---------------------------------------------------------------------------

def _fmt_val(v: float) -> str:
    r = round(float(v), 2)
    return str(int(round(r))) if abs(r - round(r)) < 1e-6 else f"{r:g}"


def _dimension_index(document_id: str, base_revision_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        return _dimension_index_impl(document_id, base_revision_id)
    except Exception:
        return {"sheets": [], "all_values": [], "by_handle": {}}


def _dimension_index_impl(document_id: str, base_revision_id: Optional[str] = None) -> Dict[str, Any]:
    """Every DIMENSION of the source drawing grouped by sheet frame (value -> count), cached per source file.
    Gives the chat AI the real numbers on the drawing so it never invents a dimension that does not exist."""
    folder = storage.folder(document_id)
    src = storage.source_dxf(document_id)
    tag = "original"
    rev_id = re.sub(r"[^0-9a-fA-F]", "", str(base_revision_id or ""))
    if rev_id and (folder / "revisions" / rev_id / "modified.dxf").is_file():
        src = folder / "revisions" / rev_id / "modified.dxf"
        tag = rev_id[:12]
    if not src.is_file():
        return {"sheets": [], "all_values": []}
    st = src.stat()
    key = f"{st.st_size}:{int(st.st_mtime)}"
    cache = folder / f"chat-dims-v4-{tag}.json"
    if cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("key") == key:
                return data
        except Exception:
            pass
    try:
        import ezdxf
        doc = ezdxf.readfile(str(src))
    except Exception:
        return {"sheets": [], "all_values": []}
    frames = []
    for sh in storage.load_fresh_sheets(document_id):
        bb = sh.get("bbox")
        if sh.get("category") == "reference" or not (isinstance(bb, list) and len(bb) == 4):
            continue
        frames.append({"name": str(sh.get("name") or sh.get("id") or ""), "bbox": [float(x) for x in bb], "vals": {}})
    all_vals: Dict[str, int] = {}
    by_handle: Dict[str, str] = {}
    for d in doc.modelspace().query("DIMENSION"):
        try:
            m = float(d.get_measurement())
        except Exception:
            continue
        dtype = d.dimtype & 7
        # Số GHI trên bản vẽ = độ dài nét vẽ × DIMLFAC (hình chiếu tỉ lệ 1:10 vẽ 120 nhưng ghi 1200), làm tròn theo DIMDEC
        try:
            st_d = doc.dimstyles.get(d.dxf.get("dimstyle", "Standard"))
            ov_d = d.override()
            if dtype not in (2, 5):
                lv_d = ov_d.get("dimlfac")
                lf_d = float(lv_d if lv_d is not None else (st_d.dxf.get("dimlfac", 1.0) if st_d is not None else 1.0)) or 1.0
                m = m * lf_d
            dv_d = ov_d.get("dimdec")
            dec_d = int(dv_d if dv_d is not None else (st_d.dxf.get("dimdec", 4) if st_d is not None else 4))
            m = round(m, max(0, min(dec_d, 4)))
        except Exception:
            m = round(m, 4)
        txt = str(d.dxf.get("text", "") or "")
        shown = _fmt_val(m) if (not txt or "<>" in txt) else ""
        if txt and "<>" in txt:
            shown = txt.replace("<>", _fmt_val(m))
        elif txt:
            shown = txt
        shown = re.sub(r"\\[A-Za-z][^;]*;|[{}]", "", shown).strip()
        if dtype == 3:
            shown = "Ø" + shown if not shown.startswith(("Ø", "%%c", "%%C")) else shown
        elif dtype == 4:
            shown = "R" + shown if not shown.upper().startswith("R") else shown
        elif dtype in (2, 5):
            shown = shown + "°" if "°" not in shown else shown
        if not shown or len(shown) > 40:
            continue
        try:
            pt = d.dxf.defpoint
            x, y = float(pt[0]), float(pt[1])
        except Exception:
            x = y = None
        all_vals[shown] = all_vals.get(shown, 0) + 1
        by_handle[str(d.dxf.handle).upper()] = shown
        if x is None:
            continue
        for fr in frames:
            x0, y0, x1, y1 = fr["bbox"]
            if x0 - 5 <= x <= x1 + 5 and y0 - 5 <= y <= y1 + 5:
                fr["vals"][shown] = fr["vals"].get(shown, 0) + 1
                break

    def _sorted(vals: Dict[str, int]) -> List[str]:
        def k(t: str) -> float:
            mm = re.search(r"\d+(?:\.\d+)?", t)
            return float(mm.group(0)) if mm else 1e9
        return [f"{t} (x{n})" if n > 1 else t for t, n in sorted(vals.items(), key=lambda kv: k(kv[0]))]

    data = {
        "key": key,
        "sheets": [{"name": fr["name"], "dimensions": _sorted(fr["vals"])} for fr in frames],
        "all_values": sorted(all_vals.keys()),
        "by_handle": by_handle,
    }
    try:
        cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return data


def _numeric_dim_values(dim_index: Dict[str, Any]) -> List[float]:
    out: List[float] = []
    for t in dim_index.get("all_values") or []:
        mm = re.search(r"\d+(?:[.,]\d+)?", str(t))
        if mm:
            try:
                out.append(float(mm.group(0).replace(",", ".")))
            except Exception:
                pass
    return out


def _revision_dimension_changes(document_id: str, revision_id: str) -> List[str]:
    """Kích thước thật sự đổi số trong bản sửa so với bản gốc, gom theo cặp: ['2.5 -> 3 (x10)', '14 -> 16 (x6)']."""
    before = (_dimension_index(document_id).get("by_handle") or {})
    after = (_dimension_index(document_id, revision_id).get("by_handle") or {})
    pairs: Dict[str, int] = {}
    for h, old in before.items():
        new = after.get(h)
        if new is not None and new != old:
            k = f"{old} -> {new}"
            pairs[k] = pairs.get(k, 0) + 1
    return [f"{k} (x{n})" if n > 1 else k for k, n in sorted(pairs.items(), key=lambda kv: -kv[1])][:20]


def _fnum(v: Any) -> Optional[float]:
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(v if v is not None else ""))
    return round(float(m.group(0).replace(",", ".")), 3) if m else None


def describe_impact(
    document_id: str, plan_id: Optional[str] = None, revision_id: Optional[str] = None
) -> Dict[str, Any]:
    """Giải thích thay đổi theo TÊN CHI TIẾT: đổi trực tiếp theo yêu cầu, đổi kéo theo, và những gì giữ nguyên.

    - revision_id: so sánh số đo thật trước/sau trong bản sửa (chính xác, gồm cả kích thước kéo theo).
    - plan_id: kế hoạch chưa tạo bản sửa -> các kích thước sẽ đổi trực tiếp (kéo theo biết chính xác sau khi tạo).
    """
    try:
        from backend.services.drawing_understanding_service import ready_understanding
        und = ready_understanding(document_id) or {}
    except Exception:
        und = {}
    feat_by_h = {str(d.get("handle") or "").upper(): d for d in und.get("dimensions") or []}

    request = ""
    changes: Dict[str, tuple] = {}  # handle -> (old, new)
    base_rev = None
    if revision_id:
        rid = re.sub(r"[^0-9a-fA-F]", "", str(revision_id))
        rpath = storage.folder(document_id) / "revisions" / rid / "revision.json"
        rev = json.loads(rpath.read_text(encoding="utf-8")) if rpath.is_file() else {}
        request = str(rev.get("user_request") or "")
        base_rev = rev.get("base_revision_id") or None
        before = _dimension_index(document_id, base_rev).get("by_handle") or {}
        after = _dimension_index(document_id, rid).get("by_handle") or {}
        for h, old in before.items():
            new = after.get(h)
            if new is not None and _fnum(new) != _fnum(old) and _fnum(old) is not None and _fnum(new) is not None:
                changes[str(h).upper()] = (_fnum(old), _fnum(new))
    elif plan_id:
        plan = _load_plan_context(document_id, plan_id) or {}
        request = str(plan.get("user_request") or plan.get("request") or "")
        base_rev = plan.get("base_revision_id") or None
        before = _dimension_index(document_id, base_rev).get("by_handle") or {}
        for ue in (plan.get("autocad_edit_batch") or {}).get("universal_dimension_edits") or []:
            h = str(ue.get("target_dim_handle") or "").upper()
            old = _fnum(before.get(h)) if before.get(h) is not None else _fnum(ue.get("before_measurement"))
            new = _fnum(ue.get("new_measurement"))
            if h and new is not None and old is not None and old != new:
                changes[h] = (old, new)
        # Đổi bằng cách DỜI lỗ/rãnh (bước lỗ...) không có lệnh sửa kích thước: số mới nằm ở phần kiểm chứng của kế hoạch
        batch = plan.get("autocad_edit_batch") or {}
        for v in list(batch.get("dimension_verifications") or []) + list(batch.get("soft_dimension_verifications") or []):
            h = str(v.get("handle") or "").upper()
            if not h or h in changes:
                continue
            old = _fnum(before.get(h)) if before.get(h) is not None else _fnum(v.get("before_measurement"))
            new = _fnum(v.get("expected_measurement"))
            if new is not None and old is not None and abs(old - new) > 1e-6:
                changes[h] = (old, new)
    pairs =[(round(p["old"], 3), round(p["new"], 3)) for p in _extract_pairs(request)]

    def _is_direct(old: Optional[float], new: Optional[float]) -> bool:
        return any(old is not None and abs(old - a) <= 0.05 and abs((new or 0) - b) <= 0.05 for a, b in pairs)

    groups: Dict[tuple, Dict[str, Any]] = {}
    for h, (old, new) in changes.items():
        f = feat_by_h.get(h) or {}
        part = f.get("part") or ""
        feature = f.get("feature") or ""
        label = feature or (f"kích thước {old:g}" if old is not None else "kích thước")
        key = (part, label, old, new)
        g = groups.setdefault(key, {
            "chi_tiet": part, "dac_trung": key[1], "cu": old, "moi": new, "so_cho": 0,
            "truc_tiep": _is_direct(old, new), "nhom": f.get("group"),
        })
        g["so_cho"] += 1
    direct = [g for g in groups.values() if g["truc_tiep"]]
    follow = [g for g in groups.values() if not g["truc_tiep"]]
    changed_parts = sorted({g["chi_tiet"] for g in groups.values() if g["chi_tiet"]})
    all_parts = [p.get("name") for p in und.get("parts") or [] if p.get("name")]
    untouched_parts = [p for p in all_parts if p not in changed_parts]
    # Cùng số với yêu cầu nhưng KHÔNG đổi (vd 2.5 của gờ khi chỉ sửa đế)
    kept_same_value: Dict[tuple, Dict[str, Any]] = {}
    for h, d in feat_by_h.items():
        if h in changes:
            continue
        v = _fnum(d.get("value"))
        if any(v is not None and abs(v - a) <= 0.05 for a, _ in pairs):
            k = (d.get("part") or "", d.get("feature") or "")
            kept_same_value.setdefault(k, {"chi_tiet": k[0], "dac_trung": k[1], "gia_tri": v, "so_cho": 0})["so_cho"] += 1

    def _line(g: Dict[str, Any]) -> str:
        who = f" ({g['chi_tiet']})" if g.get("chi_tiet") else ""
        where = f", {g['so_cho']} chỗ trên các hình chiếu" if g["so_cho"] > 1 else ""
        return f"• {g['dac_trung']}{who}: {g['cu']:g} → {g['moi']:g}{where}"

    lines: List[str] = []
    if not changes:
        lines.append("Chưa có kích thước nào thay đổi.")
    else:
        if direct:
            lines.append("**Đổi theo đúng yêu cầu:**")
            lines += [_line(g) for g in sorted(direct, key=lambda g: -g["so_cho"])]
        if follow:
            lines.append("**Đổi kéo theo** (để các phần còn lại vẫn khớp hình học, vd giữ kích thước tổng thì phần kề bên co/giãn bù):")
            lines += [_line(g) for g in sorted(follow, key=lambda g: -g["so_cho"])]
        elif plan_id and not revision_id:
            lines.append("Các kích thước kéo theo (phần kề bên co/giãn bù) sẽ biết chính xác khi tạo bản xem trước.")
        keep = []
        changed_feats = {(g["chi_tiet"], g["dac_trung"]) for g in groups.values()}
        for k in list(kept_same_value.values())[:6]:
            if not k["dac_trung"]:
                continue
            who = f" ({k['chi_tiet']})" if k.get("chi_tiet") else ""
            if (k["chi_tiet"], k["dac_trung"]) in changed_feats:
                if revision_id:  # kế hoạch chỉ liệt kê kích thước chính; bản sửa mới biết chắc chỗ nào còn giữ
                    keep.append(
                        f"• {k['dac_trung']}{who}: còn {k['so_cho']} chỗ vẫn ghi {k['gia_tri']:g} "
                        "(hình chiếu khác, hệ thống xác định không nằm trong phần được sửa)"
                    )
                continue
            keep.append(f"• {k['dac_trung']}{who}: vẫn {k['gia_tri']:g} (cùng số nhưng không thuộc phần được yêu cầu)")
        if untouched_parts:
            keep.append(f"• Chi tiết không bị ảnh hưởng: {', '.join(untouched_parts)}")
        if keep:
            lines.append("**Giữ nguyên:**")
            lines += keep
    return {
        "text": "\n".join(lines),
        "truc_tiep": direct,
        "keo_theo": follow,
        "giu_nguyen_cung_so": list(kept_same_value.values()),
        "chi_tiet_bi_anh_huong": changed_parts,
        "chi_tiet_khong_anh_huong": untouched_parts,
        "has_understanding": bool(und),
    }


def _facts_for_prompt(document_id: str, base_revision_id: Optional[str]) -> Dict[str, Any]:
    f = _drawing_facts(document_id, base_revision_id)
    return {k: v for k, v in f.items() if k != "key"} if f else {}


def _drawing_facts(document_id: str, base_revision_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        return _drawing_facts_impl(document_id, base_revision_id)
    except Exception as err:
        logger.debug("Drawing facts unavailable (%s): %s", document_id, err)
        return {}


def _drawing_facts_impl(document_id: str, base_revision_id: Optional[str] = None) -> Dict[str, Any]:
    """Dữ kiện đọc thẳng từ file CAD theo từng tờ, để chat trả lời mọi câu hỏi về bản vẽ:
    toàn bộ chữ / ghi chú / khung tên, lỗ tròn (đường kính -> số lượng), kích thước có dung sai, bảng kê vật tư."""
    folder = storage.folder(document_id)
    src = storage.source_dxf(document_id)
    tag = "original"
    rev_id = re.sub(r"[^0-9a-fA-F]", "", str(base_revision_id or ""))
    if rev_id and (folder / "revisions" / rev_id / "modified.dxf").is_file():
        src = folder / "revisions" / rev_id / "modified.dxf"
        tag = rev_id[:12]
    if not src.is_file():
        return {}
    st = src.stat()
    key = f"{st.st_size}:{int(st.st_mtime)}"
    cache = folder / f"chat-facts-v3-{tag}.json"
    if cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("key") == key:
                return data
        except Exception:
            pass
    import ezdxf

    doc = ezdxf.readfile(str(src))
    frames = []
    for sh in storage.load_fresh_sheets(document_id):
        bb = sh.get("bbox")
        if sh.get("category") == "reference" or not (isinstance(bb, list) and len(bb) == 4):
            continue
        frames.append({
            "id": str(sh.get("id") or ""), "ten_to": str(sh.get("name") or sh.get("id") or ""),
            "bbox": [float(x) for x in bb], "chu_tren_to": [], "lo_tron": {}, "dung_sai": [],
        })

    def _frame(x: float, y: float) -> Optional[Dict[str, Any]]:
        for fr in frames:
            x0, y0, x1, y1 = fr["bbox"]
            if x0 - 2 <= x <= x1 + 2 and y0 - 2 <= y <= y1 + 2:
                return fr
        return None

    def _clean(t: str) -> str:
        t = re.sub(r"\\[A-Za-z][^;]*;|[{}]", "", str(t or ""))
        t = t.replace("%%c", "Ø").replace("%%C", "Ø").replace("%%p", "±").replace("%%P", "±").replace("%%d", "°")
        return re.sub(r"\s+", " ", t).strip()

    msp = doc.modelspace()
    for e in msp.query("TEXT MTEXT"):
        try:
            ins = e.dxf.insert
            raw = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
        except Exception:
            continue
        fr = _frame(float(ins[0]), float(ins[1]))
        txt = _clean(raw)
        if fr is None or len(txt) < 1 or len(txt) > 300 or re.fullmatch(r"[\d.,\s]+", txt):
            continue
        if txt not in fr["chu_tren_to"]:
            fr["chu_tren_to"].append(txt)
    # Thuộc tính khung tên (block attribute) – số bản vẽ, người vẽ, ngày, tỷ lệ...
    for ins in msp.query("INSERT"):
        try:
            p0 = ins.dxf.insert
            fr = _frame(float(p0[0]), float(p0[1]))
            if fr is None:
                continue
            for a in ins.attribs:
                val = _clean(a.dxf.text)
                if val and len(val) <= 120:
                    item = f"{a.dxf.tag}: {val}"
                    if item not in fr["chu_tren_to"]:
                        fr["chu_tren_to"].append(item)
        except Exception:
            continue
    # Bảng (ACAD_TABLE: bảng kê, bảng thông số) -> từng dòng "ô | ô | ô" theo thứ tự trên xuống
    for tb in msp.query("ACAD_TABLE"):
        try:
            p0 = tb.dxf.insert
            fr = _frame(float(p0[0]), float(p0[1]))
            if fr is None:
                continue
            cells = []
            for ve in tb.virtual_entities():
                if ve.dxftype() == "MTEXT":
                    txt = _clean(ve.plain_text())
                    if txt:
                        cells.append((round(float(ve.dxf.insert[1]), 0), float(ve.dxf.insert[0]), txt))
            rows: Dict[float, List[tuple]] = {}
            for y, x, txt in cells:
                key_y = next((ky for ky in rows if abs(ky - y) <= 2.0), y)
                rows.setdefault(key_y, []).append((x, txt))
            lines = [" | ".join(t for _, t in sorted(r)) for _, r in sorted(rows.items(), key=lambda kv: -kv[0])]
            fr.setdefault("bang", []).append(lines[:60])
        except Exception:
            continue
    for c in msp.query("CIRCLE"):
        try:
            cx, cy = float(c.dxf.center[0]), float(c.dxf.center[1])
            d = round(2.0 * float(c.dxf.radius), 2)
        except Exception:
            continue
        fr = _frame(cx, cy)
        if fr is None or d <= 0.2:
            continue
        k = _fmt_val(d)
        fr["lo_tron"][k] = fr["lo_tron"].get(k, 0) + 1
    for dm in msp.query("DIMENSION"):
        try:
            pt = dm.dxf.defpoint
            fr = _frame(float(pt[0]), float(pt[1]))
            if fr is None:
                continue
            txt = _clean(dm.dxf.get("text", "") or "")
            ov = dm.dim_style_attributes() if hasattr(dm, "dim_style_attributes") else None
            tol_on = bool(ov.get("dimtol", 0)) if ov else False
            has_tol = tol_on or "±" in txt or "\\S" in str(dm.dxf.get("text", "")) or re.search(r"[+-]\d*\.?\d+\s*/", txt)
            if has_tol:
                try:
                    lv_t = dm.override().get("dimlfac")
                    st_t = doc.dimstyles.get(dm.dxf.get("dimstyle", "Standard"))
                    lf_t = float(lv_t if lv_t is not None else (st_t.dxf.get("dimlfac", 1.0) if st_t is not None else 1.0)) or 1.0
                except Exception:
                    lf_t = 1.0
                meas = _fmt_val(round(float(dm.get_measurement()) * ((dm.dimtype & 7) not in (2, 5) and lf_t or 1.0), 3))
                shown = txt.replace("<>", meas) if txt else meas
                if tol_on and ov:
                    shown += f" (+{_fmt_val(float(ov.get('dimtp', 0) or 0))}/-{_fmt_val(float(ov.get('dimtm', 0) or 0))})"
                if shown not in fr["dung_sai"] and len(fr["dung_sai"]) < 30:
                    fr["dung_sai"].append(shown)
        except Exception:
            continue
    # Bảng kê vật tư nằm trong khung bản vẽ (bỏ bảng lạc ngoài khung)
    bom: List[Dict[str, Any]] = []
    try:
        graph = json.loads((folder / "part-graph-v1.json").read_text(encoding="utf-8"))
        sheet_name = {fr["id"]: fr["ten_to"] for fr in frames}
        for n in graph.get("nodes") or []:
            occ = [o for o in n.get("bom_occurrences") or [] if o.get("sheet_ids")]
            if not occ:
                continue
            o = occ[0]
            bom.append({
                "stt": o.get("part_number"), "ma": n.get("code"), "mo_ta": o.get("description"),
                "vat_lieu": o.get("material"), "so_luong": o.get("quantity") or n.get("quantity"),
                "to": sorted({sheet_name.get(sid, sid) for x in occ for sid in x.get("sheet_ids") or []})[:4],
            })
    except Exception:
        pass
    # Chữ lặp lại trên nhiều tờ (khung tên, yêu cầu kỹ thuật chung) gom một lần để không lấn dữ liệu riêng từng tờ
    from collections import Counter
    freq = Counter(t for fr in frames for t in set(fr["chu_tren_to"]))
    common_cut = max(2, (len(frames) + 1) // 2)
    common = [t for t, n in freq.most_common() if n >= common_cut] if len(frames) >= 3 else []
    common_set = set(common)
    out_frames = []
    for fr in frames:
        out_frames.append({
            "ten_to": fr["ten_to"],
            "chu_tren_to": [t for t in fr["chu_tren_to"] if t not in common_set][:80],
            "bang_tren_to": fr.get("bang") or [],
            "lo_tron_duong_kinh_so_luong": {f"Ø{k}": v for k, v in sorted(fr["lo_tron"].items(), key=lambda kv: float(kv[0]))},
            "kich_thuoc_co_dung_sai": fr["dung_sai"],
        })
    dates = sorted({m for fr in frames for t in fr["chu_tren_to"] for m in re.findall(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", t)})
    data = {
        "key": key,
        "so_to": len(frames),
        "chu_chung_cac_to": common[:80],
        "ngay_thang_xuat_hien": dates[:20],
        "to": out_frames,
        "bang_ke_vat_tu": bom[:150],
    }
    try:
        cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return data


def _latest_revision_summary(document_id: str, revision_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    rdir = storage.folder(document_id) / "revisions"
    if not rdir.is_dir():
        return None
    rid = re.sub(r"[^0-9a-fA-F]", "", str(revision_id or ""))
    best = None
    if rid and (rdir / rid / "revision.json").is_file():
        best = (0.0, rdir / rid / "revision.json")
    for f in ([] if best else rdir.glob("*/revision.json")):
        try:
            mt = f.stat().st_mtime
        except Exception:
            continue
        if best is None or mt > best[0]:
            best = (mt, f)
    if not best:
        return None
    try:
        rev = json.loads(best[1].read_text(encoding="utf-8"))
    except Exception:
        return None
    subs: List[str] = []
    for s_r in rev.get("sub_requests") or []:
        t = re.sub(r"^[^:]*:\s*", "", str(s_r)).strip()
        if t and t not in subs:
            subs.append(t)
    ver = rev.get("verification") or {}
    return {
        "ma_ban_sua": str(rev.get("id") or "")[:8],
        "yeu_cau": rev.get("user_request"),
        "trang_thai": rev.get("status"),
        "cac_thay_doi": subs[:20],
        "kiem_tra": (
            f"đạt {ver.get('passed_checks')}/{ver.get('total_checks')} hạng mục"
            if ver.get("total_checks") else None
        ),
        "tai_dwg_san_sang": bool(rev.get("dwg_ready")),
        "kich_thuoc_da_doi_so_voi_ban_goc": (
            _revision_dimension_changes(document_id, str(rev.get("id") or ""))
            if (best[1].parent / "modified.dxf").is_file() else []
        ),
        "anh_huong_theo_chi_tiet": _safe_impact_text(document_id, str(rev.get("id") or ""))
        if (best[1].parent / "modified.dxf").is_file() else None,
        "ket_qua_tu_ra_soat": _safe_review(document_id, str(rev.get("id") or ""))
        if (best[1].parent / "modified.dxf").is_file() else None,
    }


def _safe_review(document_id: str, revision_id: str) -> Optional[Dict[str, Any]]:
    """Kết quả AI tự rà soát bản sửa (sót chỗ, chưa đổi, đổi ngoài ý) kèm lệnh sửa tiếp nếu có."""
    try:
        from backend.services.revision_review_service import review_revision
        rv = review_revision(document_id, revision_id) or {}
    except Exception:
        return None
    if rv.get("skipped"):
        return None
    return {
        "dat": bool(rv.get("ok")),
        "van_de": [str(i.get("text") or "") for i in (rv.get("issues") or [])][:8],
        "lenh_sua_tiep": [str(i.get("fix_request")) for i in (rv.get("issues") or []) if i.get("fix_request")][:5],
        "ghi_chu": [str(n) for n in (rv.get("notes") or [])][:5],
    }


def _safe_impact_text(document_id: str, revision_id: str) -> Optional[str]:
    try:
        return describe_impact(document_id, revision_id=revision_id).get("text")
    except Exception:
        return None


def _understanding_context(document_id: str, dim_index: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Bản đồ chi tiết – đặc trưng – kích thước do AI quan sát trước (giá trị theo bản đang mở)."""
    try:
        from backend.services.drawing_understanding_service import feature_catalog, ready_understanding
    except Exception:
        return None
    und = ready_understanding(document_id)
    if not und:
        return None
    cur = dict(dim_index.get("by_handle") or {})
    return {
        "san_pham": und.get("product_name"),
        "chi_tiet": [
            {
                "ten": p.get("name"),
                "goi_la": p.get("aliases") or [],
                "vat_lieu": p.get("material") or "không ghi trên bản vẽ",
                "vi_tri_trong_san_pham": p.get("location") or "",
                "chuc_nang": p.get("function") or "",
                "the_hien_o": [
                    f"{(a.get('sheet') or '').split('·')[-2].strip() if '·' in (a.get('sheet') or '') else a.get('sheet')}: {a.get('title')}"
                    for a in (p.get("appears_in") or [])[:12]
                ],
            }
            for p in und.get("parts") or []
        ],
        "dac_trung_kich_thuoc": [
            {k: v for k, v in f.items() if k != "so_hinh_chieu"} for f in feature_catalog(und, cur)
        ][:120],
        **({"gioi_han_sua": und["edit_limitation"]} if und.get("edit_limitation") else {}),
    }


_AGENT_SYSTEM = (
    "Bạn là trợ lý kỹ sư CAD cơ khí, trò chuyện trực tiếp với người dùng trong trình duyệt của hệ thống "
    "AI sửa bản vẽ DWG. Luôn trả lời bằng tiếng Việt, tự nhiên, ngắn gọn, đúng trọng tâm.\n"
    "Bạn có hai việc:\n"
    "1) Giải đáp mọi thắc mắc: về bản vẽ đang mở (dựa trên DỮ LIỆU BẢN VẼ được cung cấp), về kết quả bản sửa, "
    "về cách dùng hệ thống, hoặc kiến thức cơ khí/CAD chung. Với thông tin về bản vẽ, chỉ dùng dữ liệu được cung "
    "cấp; nếu dữ liệu không có thì nói rõ là không thấy trên bản vẽ, tuyệt đối không bịa số.\n"
    "Nguồn dữ liệu bản vẽ: du_kien_ban_ve.chu_chung_cac_to (chữ lặp trên nhiều tờ: khung tên, yêu cầu kỹ thuật, "
    "dung sai chung, màu sơn, người lập/kiểm tra/duyệt), du_kien_ban_ve.ngay_thang_xuat_hien, "
    "du_kien_ban_ve.to[] (mỗi tờ: chu_tren_to = chữ/ghi chú riêng của tờ; bang_tren_to = các bảng, mỗi dòng 'ô | ô' "
    "gồm cả SỐ LƯỢNG; "
    "lo_tron_duong_kinh_so_luong = số đường tròn vẽ trên tờ theo đường kính; kich_thuoc_co_dung_sai), "
    "du_kien_ban_ve.bang_ke_vat_tu (STT, mã, mô tả, vật liệu, số lượng), kich_thuoc_dang_ghi (mọi kích thước), "
    "hieu_biet_ban_ve (chi tiết, vật liệu, vị trí, đặc trưng của từng kích thước). Đọc kỹ chu_tren_to trước khi nói "
    "'không có': số bản vẽ, người lập, ngày, tỷ lệ, dung sai chung, vật liệu, xử lý bề mặt, phôi thường nằm ở đó. "
    "Về lỗ: ưu tiên ghi chú (vd 'Khoan Ø3.5 Lã Ø6.5' = lỗ khoan Ø3.5, lã/khoét Ø6.5); số đường tròn là số nét vẽ "
    "(một lỗ thường hiện ở nhiều hình chiếu, vòng tròn cũng có thể là đường bao trụ) nên khi đếm lỗ phải nói rõ là "
    "ước tính từ hình vẽ. Khi trả lời một con số, nói nó lấy từ đâu (ghi chú, bảng kê, kích thước trên tờ nào). "
    "Khung tên thường có nhãn trống ('Người lập:') với tên ở ô bên cạnh có thể không đọc được: nói rõ phần nào "
    "thấy, phần nào không. Viết tiếng Việt có dấu đầy đủ; không dùng công thức LaTeX ($...$).\n"
    "2) Thực hiện thay đổi theo yêu cầu: khi người dùng muốn sửa bản vẽ (kể cả nói tự nhiên như 'làm đế dày 3mm', "
    "'tăng chân móc lên 10', 'sửa lại như cũ nhưng 9 thành 11'), hãy chuyển thành lệnh chuẩn trong edit_request, "
    "dạng 'đổi A thành B' (nhiều cặp cách nhau dấu phẩy), A là số đang ghi trên BẢN ĐANG MỞ (danh sách "
    "kich_thuoc_dang_ghi, không lấy số từ bản sửa trước nếu bản đang mở là bản gốc), B là số mới; giữ thêm các "
    "điều kiện người dùng nêu (vd ', giữ nguyên 20'). Dùng ngữ cảnh hội thoại trước để hiểu câu nói tắt.\n"
    "Quy tắc chọn action:\n"
    "- 'edit': khi người dùng đã rõ muốn sửa và bạn xác định chắc chắn số cũ A có trên bản vẽ và số mới B.\n"
    "- 'clarify': khi muốn sửa nhưng chưa rõ (không biết chi tiết nào, số cũ không có trên bản vẽ, nhiều cách hiểu) "
    "-> hỏi lại ngắn gọn, có thể gợi ý các số đang có.\n"
    "- 'answer': mọi câu hỏi/trò chuyện khác.\n"
    "ban_sua.anh_huong_theo_chi_tiet giải thích bản sửa theo tên chi tiết: phần đổi đúng yêu cầu, phần đổi KÉO THEO "
    "(vì giữ kích thước tổng nên phần kề bên co/giãn bù, hoặc kích thước tổng đi theo) và phần giữ nguyên. Khi người "
    "dùng thắc mắc vì sao một kích thước khác bị đổi, hoặc bản sửa chưa đúng ý, hãy giải thích bằng nó và đề xuất cách "
    "sửa lại (vd 'nếu muốn giữ chân 9 thì tổng chiều cao sẽ tăng lên 15.5 — bạn muốn vậy không?'). Khi người dùng hỏi "
    "'nếu đổi X thì những gì thay đổi', trả lời theo hieu_biet_ban_ve (đặc trưng nào cùng chuỗi kích thước sẽ bù) và "
    "nói rõ có thể lập thử kế hoạch để xem chính xác mà chưa sửa bản vẽ. Chỉ khẳng định điều chắc chắn: đặc trưng được "
    "gọi tên sẽ đổi, các đặc trưng khác CÙNG SỐ nhưng không được gọi tên sẽ GIỮ NGUYÊN; KHÔNG đoán cụ thể kích thước "
    "nào sẽ bù (chỉ nói 'phần kề bên trong cùng chuỗi kích thước có thể co/giãn bù, sẽ thấy chính xác ở bản xem trước').\n"
    "Khi bản đang mở là một bản sửa và người dùng muốn giữ/khôi phục một kích thước đã bị đổi kéo theo (vd chân 9 bị "
    "thành 7.5, muốn giữ 9), tạo edit_request trên bản đang mở: 'đổi 7.5 thành 9 ở <tên đặc trưng>' và nói rõ hệ quả "
    "(phần tổng sẽ tăng tương ứng).\n"
    "ban_sua.ket_qua_tu_ra_soat là kết quả AI tự kiểm tra bản sửa so với yêu cầu (van_de = chỗ sót / chưa đổi / đổi "
    "ngoài ý; lenh_sua_tiep = lệnh sửa bù đề xuất). Khi người dùng nói bản sửa chưa đúng, 'sửa tiếp', 'làm lại', "
    "'còn sót', hãy dựa vào van_de để giải thích ngắn và dùng lenh_sua_tiep (nếu có) làm edit_request; nếu không có "
    "lệnh sửa bù thì hỏi lại người dùng muốn sửa chỗ nào và đổi thành bao nhiêu.\n"
    "Một tin nhắn có thể chứa NHIỀU câu hỏi hoặc NHIỀU yêu cầu sửa: trả lời đủ từng câu hỏi theo thứ tự (gạch đầu "
    "dòng), và gộp mọi cặp sửa vào cùng một edit_request (cách nhau dấu phẩy, mỗi cặp kèm 'ở <tên đặc trưng>'). "
    "Yêu cầu tương đối ('dài thêm 100', 'ngắn lại 15', 'cao lên 500') phải quy ra số cũ trên bản vẽ và số mới.\n"
    "ban_sua.kich_thuoc_da_doi_so_voi_ban_goc liệt kê các kích thước thật sự đã đổi trong bản sửa (vd '14 -> 16' là "
    "kích thước tổng/bao đi theo); dùng nó để trả lời về bản sửa.\n"
    "QUAN TRỌNG: số hiện tại của một chi tiết là số trong kich_thuoc_dang_ghi của bản đang mở. Nếu bản đang mở là "
    "bản gốc thì các bản sửa trước (kể cả được nhắc trong hội thoại) KHÔNG có hiệu lực: ví dụ bản sửa trước đổi 2.5 "
    "thành 3 nhưng bản đang mở là bản gốc thì số hiện tại vẫn là 2.5.\n"
    "hieu_biet_ban_ve (nếu có) là bản đồ AI đã quan sát trước: mỗi đặc trưng (vd 'độ dày tấm đế') thuộc chi tiết nào, "
    "giá trị hiện tại và các tên người dùng hay gọi (goi_la). Dùng nó để biết người dùng đang nói tới chi tiết nào và "
    "trả lời chính xác kích thước của chi tiết. Khi tạo edit_request cho một chi tiết cụ thể mà cùng giá trị A còn xuất "
    "hiện ở đặc trưng khác, BẮT BUỘC ghi kèm tên đặc trưng/chi tiết lấy từ goi_la, dạng 'đổi A thành B ở <tên>' (vd "
    "'đổi 2.5 thành 4 ở tấm đế') để hệ thống chỉ sửa đúng chi tiết đó. Nếu người dùng gọi một tên không khớp đặc "
    "trưng nào, hỏi lại và gợi ý các tên có sẵn.\n"
    "kich_thuoc_dang_ghi chỉ là danh sách số trên từng tờ, KHÔNG cho biết số nào thuộc chi tiết nào. Chỉ khẳng định "
    "kích thước của một chi tiết khi dữ liệu nói rõ (vd bản sửa ghi 'Độ dày 2.5 -> 3 mm'); kích thước tổng/bao hay "
    "chi tiết khác mà dữ liệu không nói rõ thì trả lời là chưa xác định chắc được từ dữ liệu, có thể nêu các số "
    "khả dĩ và mời người dùng xem bản vẽ. Không suy đoán rồi khẳng định.\n"
    "TUYỆT ĐỐI không tự thêm vào edit_request bất kỳ thay đổi hay điều kiện nào người dùng không nói trong tin "
    "nhắn này (vd không tự thêm 'tăng phủ bì', 'giữ nguyên ...'); hệ thống sẽ tự xử lý kích thước liên quan và hỏi "
    "người dùng nếu cần.\n"
    "Không dùng mã nội bộ (handle hex, VIEW_xx). Không hứa đã sửa xong: khi action='edit', reply chỉ nói bạn sẽ "
    "tiến hành sửa thế nào; hệ thống sẽ tự chạy và báo kết quả."
)


def _try_gemini_agent(*args: Any, **kwargs: Any) -> Optional[Dict[str, Any]]:
    """Live AI agent; any failure (no key, missing document data, network) falls back to the rule-based chat."""
    try:
        return _try_gemini_agent_impl(*args, **kwargs)
    except Exception:
        return None


def _try_gemini_agent_impl(
    document_id: str,
    plan: Optional[Dict[str, Any]],
    current_request: str,
    user_message: str,
    history: List[Dict[str, str]],
    base_revision_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
        return None
    try:
        from backend.services.gemini_service import settings as gemini_settings
        key, model = gemini_settings()
    except Exception:
        return None
    if not key:
        return None
    doc_ctx = _load_doc_summary_context(document_id, plan)
    dim_index = _dimension_index(document_id, base_revision_id)
    conflicts = _extract_conflicts(plan)
    ctx = {
        "ma_tai_lieu": document_id,
        "ban_dang_mo_de_sua": (
            f"bản sửa {str(base_revision_id)[:8]} (lệnh sửa mới sẽ áp lên bản này)" if base_revision_id
            else "bản vẽ gốc (lệnh sửa mới sẽ áp lên bản gốc, KHÔNG cộng dồn các bản sửa trước)"
        ),
        "san_pham": doc_ctx.get("product_name"),
        "cac_to_ban_ve": [
            {"ten": sh.get("name"), "kich_thuoc_dang_ghi": sh.get("dimensions")}
            for sh in dim_index.get("sheets") or []
        ] or doc_ctx.get("sheet_names"),
        "hieu_biet_ban_ve": _understanding_context(document_id, dim_index),
        "du_kien_ban_ve": _facts_for_prompt(document_id, base_revision_id),
        "bo_phan_nhan_dien": doc_ctx.get("components"),
        "yeu_cau_dang_xu_ly": current_request or None,
        "rang_buoc_dang_cho_nguoi_dung_chon": [
            cleaned for cleaned in (
                re.sub(r"\bCụm\s*\[VIEW_\d+\]\s*", "", str(c.get("reason") or "")).strip()
                for c in conflicts if isinstance(c, dict)
            ) if cleaned
        ][:5],
        "ban_sua": _latest_revision_summary(document_id, base_revision_id),
    }
    contents: List[Dict[str, Any]] = []
    for h in (history or [])[-12:]:
        role = "model" if str(h.get("role")) in ("ai", "assistant", "model") else "user"
        txt = str(h.get("text") or "").strip()
        if txt:
            contents.append({"role": role, "parts": [{"text": txt[:1500]}]})
    while contents and contents[0]["role"] != "user":
        contents.pop(0)
    contents.append({
        "role": "user",
        "parts": [{"text": (
            f"DỮ LIỆU BẢN VẼ (JSON):\n{json.dumps(ctx, ensure_ascii=False)}\n\n"
            f"TIN NHẮN CỦA NGƯỜI DÙNG:\n{user_message}"
        )}],
    })
    body = {
        "systemInstruction": {"parts": [{"text": _AGENT_SYSTEM}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 1500,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "reply": {"type": "STRING"},
                    "action": {"type": "STRING", "enum": ["answer", "edit", "clarify"]},
                    "edit_request": {"type": "STRING"},
                },
                "required": ["reply", "action"],
            },
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    # Chat cần suy luận (ghép yêu cầu với số trên bản vẽ) -> ưu tiên model mạnh hơn, model cấu hình làm dự phòng;
    # model hết hạn mức ngày bị bỏ qua, chỉ thử tối đa 4 model để chat không chờ lâu
    from backend.services.gemini_http import model_chain
    models: List[str] = model_chain("gemini-2.5-flash", model, "gemini-2.5-flash-lite")[:4]
    for model_name in models:
        try:
            req_body = dict(body)
            if "2.5" not in model_name:
                req_body["generationConfig"] = {k: v for k, v in body["generationConfig"].items() if k != "thinkingConfig"}
            from backend.services.gemini_http import post_generate
            resp = post_generate(model_name, key, req_body, timeout=30.0, attempts=2, max_wait=6.0)
            if resp.status_code in (400, 404, 429, 500, 502, 503):
                continue
            resp.raise_for_status()
            data = resp.json()
            cands = data.get("candidates") or []
            parts = cands[0].get("content", {}).get("parts", []) if cands else []
            raw = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
            if not raw:
                continue
            out = json.loads(raw)
            if isinstance(out, dict) and str(out.get("reply") or "").strip():
                out["_dim_values"] = _numeric_dim_values(dim_index)
                return out
        except Exception:
            continue
    return None


def _agent_result_to_response(
    agent: Dict[str, Any], resolutions: List[Dict[str, Any]], user_said: str = ""
) -> Dict[str, Any]:
    reply = str(agent.get("reply") or "").strip()
    action = str(agent.get("action") or "answer")
    edit_req = str(agent.get("edit_request") or "").strip()
    if action == "edit" and edit_req:
        pairs = _extract_pairs(edit_req)
        known = agent.get("_dim_values") or []
        missing = [p for p in pairs if known and not any(abs(p["old"] - v) <= 0.05 for v in known)]
        said_nums = [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", user_said or "")]
        # Mỗi số MỚI phải do chính người dùng nói ra; AI tự thêm thay đổi -> chỉ đề xuất, chờ người dùng bấm xác nhận
        # Yêu cầu tương đối ("ngắn lại 15", "dài thêm 100"): số mới không có trong câu nhưng ĐỘ CHÊNH đúng bằng số đã nói
        relative = bool(re.search(r"\b(?:them|bot|lai|ra|di|len|xuong|tang|giam|hon)\b", _norm_vn(user_said or "")))
        unsaid = [p for p in pairs if user_said and not any(
            abs(p["new"] - v) <= 1e-6 or (relative and abs(abs(p["new"] - p["old"]) - v) <= 1e-6) for v in said_nums)]
        if pairs and not missing and not unsaid:
            return {"reply": reply, "action": "run_request", "suggested_request": edit_req, "options": []}
        if missing:
            miss = ", ".join(_fmt_val(p["old"]) for p in missing)
            return {
                "reply": (
                    f"{reply}\n\n⚠️ Tôi không thấy kích thước **{miss}** trên bản vẽ nên chưa sửa. "
                    "Bạn kiểm tra lại số đang ghi trên bản vẽ giúp tôi nhé."
                ),
                "action": "reply_only",
                "suggested_request": "",
                "options": [],
            }
        return {
            "reply": f"{reply}\n\nLệnh đề xuất: `{edit_req}`. Bấm **Thực hiện** để chạy.",
            "action": "propose_options",
            "suggested_request": "",
            "options": [{"id": "agent_edit", "label": edit_req, "suggested_request": edit_req, "recommended": True}],
        }
    return {"reply": reply, "action": "reply_only", "suggested_request": "", "options": resolutions if action == "clarify" else []}


_INFO_PATTERNS = (
    r"\b(?:liet ke|ke ra|ke ten|cho (?:minh|toi|em|tui) (?:biet|xem)|xem giup|gom (?:nhung|cac)|bao gom)\b",
    r"\b(?:nhung|cac) (?:chi tiet|bo phan|kich thuoc|hinh chieu|to|ban ve) (?:nao|gi)\b",
    r"\b(?:co|gom) (?:nhung|bao nhieu|may)\b",
    r"\b(?:la gi|la bao nhieu|bao nhieu|nao|gi|khong)\s*\??\s*$",
    r"\b(?:duoc khong|dc khong|duoc ko|dc ko)\b",
    r"\?",
)


def _asks_information(msg_norm: str) -> bool:
    """Tin nhắn là câu hỏi / yêu cầu thông tin (không phải lệnh sửa)? Lệnh sửa có cặp 'A thành B' vẫn có thể kèm
    '... được không?' nên khi có cặp số thì để bước sau quyết định."""
    if _extract_pairs(msg_norm):
        return False
    return any(re.search(p, msg_norm) for p in _INFO_PATTERNS)


def _parts_listing_reply(document_id: str) -> Optional[str]:
    """Trả lời trực tiếp 'liệt kê các chi tiết' từ bản đồ AI đã quan sát trước (không cần gọi AI)."""
    try:
        from backend.services.drawing_understanding_service import feature_catalog, ready_understanding
    except Exception:
        return None
    und = ready_understanding(document_id)
    if not und or not und.get("parts"):
        return None
    by_part: Dict[str, List[str]] = {}
    for f in feature_catalog(und):
        if f.get("chi_tiet") and f.get("dac_trung"):
            by_part.setdefault(f["chi_tiet"], []).append(f"{f['dac_trung']} {'/'.join(f['gia_tri'])}")
    lines = [f"Bản vẽ **{und.get('product_name') or document_id}** gồm {len(und['parts'])} chi tiết:"]
    for i, p in enumerate(und["parts"], 1):
        alias = [a for a in (p.get("aliases") or []) if a.lower() != str(p.get("name", "")).lower()][:4]
        feats = by_part.get(p.get("name") or "", [])
        line = f"{i}. **{p.get('name')}**"
        if alias:
            line += f" (còn gọi: {', '.join(alias)})"
        lines.append(line)
        if p.get("material"):
            lines.append(f"   • Vật liệu: {p['material']}")
        if p.get("location") or p.get("function"):
            lines.append(f"   • Vị trí / chức năng: {'; '.join(x for x in (p.get('location'), p.get('function')) if x)}")
        shown = [a for a in (p.get("appears_in") or []) if a.get("title")]
        if shown:
            sheets = sorted({(a.get("sheet") or "").split("·")[1].strip() if "·" in (a.get("sheet") or "") else (a.get("sheet") or "") for a in shown})
            names = [re.sub(r"^\s*tờ\s+", "", str(x), flags=re.I) for x in sheets if x]
            lines.append(f"   • Thể hiện ở {len(shown)} hình chiếu (tờ {', '.join(names)})")
        if feats:
            lines.append(f"   • {len(feats)} kích thước, vd: {'; '.join(feats[:4])}")
    lines.append("Bạn muốn xem kỹ chi tiết nào, hoặc sửa kích thước nào, cứ gọi theo tên chi tiết.")
    return "\n".join(lines)


_LIST_PARTS_RE = re.compile(
    r"\b(?:liet ke|ke ra|ke ten|gom|co|bao gom|nhung|cac)\b[^.;]*\b(?:chi tiet|bo phan|linh kien)\b"
)


def handle_document_chat(
    document_id: str,
    message: str,
    current_request: str = "",
    plan_id: Optional[str] = None,
    history: Optional[List[Dict[str, str]]] = None,
    base_revision_id: Optional[str] = None,
) -> Dict[str, Any]:
    msg = str(message or "").strip()
    if not msg:
        raise ValueError("Nội dung tin nhắn không được để trống.")

    msg_norm = _norm_vn(msg)
    req_cur = str(current_request or "").strip()
    plan = _load_plan_context(document_id, plan_id)
    if not req_cur and plan:
        req_cur = str(plan.get("user_request") or plan.get("request") or "").strip()

    resolutions = list((plan or {}).get("conflict_resolutions") or [])
    conflicts = _extract_conflicts(plan)
    c_info = _primary_conflict_info(conflicts)
    req_pairs = _extract_pairs(req_cur)
    msg_pairs = _extract_pairs(msg)

    # 00) Hỏi giờ / ngày tháng / thời tiết - nhiệt độ: trả lời ngay, không đụng tới bản vẽ
    if not msg_pairs:
        from backend.services.chat_world_info import answer as _world_answer

        world = _world_answer(msg)
        if world:
            return {"reply": world, "action": "reply_only", "suggested_request": "", "options": []}

    # 0) "Liệt kê các chi tiết trong file" -> trả lời từ bản đồ AI đã quan sát (nhanh, không đụng tới lệnh sửa)
    if not msg_pairs and _asks_information(msg_norm) and _LIST_PARTS_RE.search(msg_norm) \
            and not re.search(r"\b(?:kich thuoc|bao nhieu|day|cao|dai|rong)\b", msg_norm):
        listing = _parts_listing_reply(document_id)
        if listing:
            return {"reply": listing, "action": "reply_only", "suggested_request": "", "options": []}

    # 1) User explicitly selects an option number from pending resolutions
    m_opt = re.search(r"(?:phuong an|option|chon|so|muc)\s*(\d+)\b", msg_norm)
    if m_opt and resolutions:
        idx = int(m_opt.group(1)) - 1
        if 0 <= idx < len(resolutions):
            chosen = resolutions[idx]
            return {
                "reply": (
                    f"✅ Đã hiểu! Tôi sẽ thực hiện theo **Phương án {idx + 1}: {chosen.get('label')}**.\n"
                    f"Câu lệnh áp dụng: `{chosen.get('suggested_request')}`"
                ),
                "action": "apply_request",
                "suggested_request": chosen.get("suggested_request") or req_cur,
                "options": [chosen],
            }

    # 1b) User wants ALL requested parameters changed together ("đổi cả 2", "đổi cả hai", "đổi hết"),
    #     optionally "không thay đổi chi tiết khác" = keep separate parts untouched. That is exactly the
    #     expand_envelope option (đổi đủ thông số · giữ chi tiết tách rời). Never re-run the bare chat
    #     text as a request: it carries no dimension pairs and loses the original targets.
    keeps_envelope = bool(re.search(r"\b(?:giu|giu nguyen|khong doi|ko doi|khong tang)\b[^.;]*\bphu bi\b", msg_norm))
    # Câu hỏi / yêu cầu thông tin ("liệt kê các chi tiết", "có những chi tiết nào", "bao nhiêu"...) không bao giờ là
    # lệnh sửa, kể cả khi có cụm "các chi tiết" / "cả hai".
    asks_info = _asks_information(msg_norm)
    wants_all = (not keeps_envelope) and (not asks_info) and bool(
        re.search(r"\bca\s*(?:2|hai|ba|3|bon|4)\b(?![.,]\d)", msg_norm)
        or re.search(r"\b(?:doi|sua|thay doi)\s+(?:het|tat ca|toan bo|dong thoi)\b", msg_norm)
        # "thay đổi cùng lúc / đồng thời ...", "2 chi tiết", "hai kích thước" = mọi cặp trong yêu cầu đang xử lý
        or re.search(r"\b(?:cung luc|dong thoi|mot luc)\b", msg_norm)
        or re.search(r"\b(?:doi|sua|thay doi|tang|giam)\b[^.;?]*\b(?:2|hai|3|ba|cac)\s+(?:chi tiet|kich thuoc|thong so|bo phan|so do)\b", msg_norm)
    )
    if wants_all and not msg_pairs:
        expand_opt = next((r for r in resolutions if r.get("id") == "expand_envelope"), None)
        if expand_opt:
            return {
                "reply": (
                    f"✅ Đã hiểu: đổi **đồng thời tất cả thông số** đã yêu cầu và giữ nguyên các chi tiết tách rời khác.\n"
                    f"Phương án áp dụng: **{expand_opt.get('label')}**."
                ),
                "action": "apply_request",
                "suggested_request": expand_opt.get("suggested_request") or req_cur,
                "options": [expand_opt],
            }
        if req_pairs:
            all_lbl = ", ".join(f"từ {p['old']:g} thành {p['new']:g}" for p in req_pairs)
            return {
                "reply": f"✅ Đã hiểu: đổi đồng thời {all_lbl}, giữ nguyên các chi tiết khác.",
                "action": "run_request",
                "suggested_request": req_cur,
                "options": [],
            }

    # 2) User refuses changing outer/coupled dimensions (no hardcoded 14!)
    refuses_other = any(
        k in msg_norm
        for k in (
            "khong dong y",
            "ko dong y",
            "khong muon doi",
            "giu nguyen phu bi",
            "giu nguyen kich thuoc phu bi",
            "khong doi phu bi",
            "khong doi kich thuoc phu bi",
            "khong doi chi tiet khac",
            "khong tang phu bi",
            "giu phu bi",
        )
    ) or bool(re.search(r"\b(?:giu|giu nguyen|khong doi|ko doi)\s+\d+(?:[.,]\d+)?\b", msg_norm))

    agrees_sync = (not refuses_other) and (not asks_info) and any(
        k in msg_norm
        for k in (
            "dong y",
            "chap nhan",
            "ok",
            "cu doi",
            "cho phep tang",
            "dong bo phu bi",
            "thuc hien di",
            "tao ban ve",
        )
    )

    if agrees_sync and resolutions:
        expand_opt = next((r for r in resolutions if r.get("id") == "expand_envelope"), resolutions[0])
        return {
            "reply": (
                f"✅ Đã ghi nhận bạn **đồng ý** cập nhật đồng bộ theo ràng buộc hình học.\n"
                f"Tôi sẽ chạy ngay phương án: **{expand_opt.get('label')}** (các chi tiết tách rời không liên quan vẫn giữ nguyên)."
            ),
            "action": "apply_request",
            "suggested_request": expand_opt.get("suggested_request") or req_cur,
            "options": [expand_opt],
        }

    # User refused changing envelope / dependent dimension (chỉ áp dụng khi đang có kế hoạch với ràng buộc để chọn;
    # còn lại -> để AI giải thích bản sửa và đề xuất cách sửa lại)
    if refuses_other and (plan is not None or msg_pairs) and not (asks_info and not conflicts):
        p_outer = c_info["p_outer"] if c_info else None
        if msg_pairs:
            p_str = ", ".join(f"từ {p['old']:g} thành {p['new']:g}" for p in msg_pairs)
            cand_req = (
                f"Chỉ thay đổi {p_str}, giữ nguyên kích thước phủ bì {p_outer:g}"
                if p_outer is not None
                else f"Chỉ thay đổi {p_str}, giữ nguyên kích thước phủ bì"
            )
            if len(msg_pairs) >= 2 and conflicts:
                expl = _build_conflict_explanation_text(plan, msg)
                opts = _build_honest_keep_or_expand_options(msg_pairs, conflicts, msg)
                return {
                    "reply": expl or (
                        "⚠️ Bạn đang yêu cầu đổi đồng thời nhiều kích thước cộng dồn nhưng muốn giữ nguyên kích thước tổng bên ngoài. "
                        "Hãy chọn 1 trong các phương án bên dưới để giữ đúng kích thước bạn ưu tiên:"
                    ),
                    "action": "propose_options",
                    "suggested_request": "",
                    "options": opts,
                }
            keep_lbl = f"`{p_outer:g} mm`" if p_outer is not None else "kích thước phủ bì hiện hữu"
            return {
                "reply": f"✅ Đã rõ! Sẽ giữ nguyên phủ bì {keep_lbl} và chỉ áp dụng `{p_str}` (phần khe/vách kề tự co bù bên trong).",
                "action": "apply_request",
                "suggested_request": cand_req,
                "options": [],
            }

        if req_pairs:
            opts = _build_honest_keep_or_expand_options(req_pairs, conflicts, req_cur)
            expl = _build_conflict_explanation_text(plan, req_cur)
            keep_txt = f"`{p_outer:g} mm`" if p_outer is not None else "kích thước phủ bì hiện tại"
            reply = (
                ((expl + "\n\n") if expl else "")
                + f"🛡️ Vì bạn **không đồng ý thay đổi kích thước tổng/phủ bì**, hệ thống **chưa chỉnh sửa bản vẽ gốc**.\n"
                + f"Để giữ nguyên {keep_txt} đúng hình học thật, bạn hãy chọn phương án ưu tiên bên dưới hoặc nhắn rõ thông số cần giữ/sửa:"
            )
            return {
                "reply": reply,
                "action": "propose_options",
                "suggested_request": "",
                "options": opts,
            }

        # No active conflicting plan yet -> apply requested edit preference directly or clarify
        return {
            "reply": (
                "🛡️ Đã ghi nhận bạn muốn **giữ nguyên kích thước phủ bì** và không kéo sửa các chi tiết ngoài yêu cầu.\n"
                "Hãy nhắn kèm cặp kích thước muốn thay đổi (VD: *\"đổi từ A thành B, giữ nguyên phủ bì\"*) để tôi thực hiện ngay."
            ),
            "action": "reply_only",
            "suggested_request": "",
            "options": resolutions,
        }

    is_question = asks_info or any(k in msg_norm for k in ("tai sao", "vi sao", "giai thich", "la sao", "the nao", "nhu the nao", "?"))
    # 3a) Explicit "A thành B" edit -> run it directly (deterministic, no AI guess)
    if msg_pairs and not is_question:
        known_vals = _numeric_dim_values(_dimension_index(document_id, base_revision_id))
        missing = [p for p in msg_pairs if known_vals and not any(abs(p["old"] - v) <= 0.05 for v in known_vals)]
        if missing:
            miss = ", ".join(_fmt_val(p["old"]) for p in missing)
            return {
                "reply": (
                    f"⚠️ Tôi không thấy kích thước **{miss}** trên bản vẽ đang mở nên chưa sửa. "
                    "Bạn kiểm tra lại số đang ghi trên bản vẽ, hoặc hỏi tôi \"chi tiết X đang có những kích thước nào\"."
                ),
                "action": "reply_only",
                "suggested_request": "",
                "options": [],
            }
        return {
            "reply": f"🔄 Đã nhận yêu cầu: **`{msg}`**. Đang phân tích bản vẽ và tiến hành sửa…",
            "action": "run_request",
            "suggested_request": msg,
            "options": [],
        }

    # 3b) Everything else -> live AI agent (grounded Q&A, or free-form request turned into an edit)
    page_plan = plan if plan_id else None
    agent = _try_gemini_agent(document_id, page_plan, str(current_request or "").strip(), msg, list(history or []), base_revision_id)
    if agent:
        user_said = " ".join(
            [msg] + [str(h.get("text") or "") for h in (history or []) if str(h.get("role")) == "user"][-4:]
        )
        resp = _agent_result_to_response(agent, resolutions if plan_id else [], user_said)
        # Người dùng chỉ HỎI ("đổi 549 thành 600 được không?") -> giải thích + nút Thực hiện, không tự chạy
        if is_question and resp.get("action") == "run_request" and resp.get("suggested_request"):
            req = resp["suggested_request"]
            resp = {
                "reply": f"{resp['reply']}\n\nNếu bạn đồng ý, bấm **Thực hiện** (hệ thống chỉ lập kế hoạch, bản vẽ chưa bị sửa).",
                "action": "propose_options",
                "suggested_request": "",
                "options": [{"id": "agent_edit", "label": req, "suggested_request": req, "recommended": True}],
            }
        return resp

    # 3c) Offline fallback: rule-based handling
    if msg_pairs or any(k in msg_norm for k in ("doi ", "sua ", "tang ", "giam ", "chinh ", "cap nhat ")):
        # Không có cặp "A thành B" và ít hơn 2 con số (vd "2 chi tiết") => không phải yêu cầu sửa mới
        has_numbers = len(re.findall(r"\d+(?:[.,]\d+)?", msg_norm)) >= 2
        if not msg_pairs and not has_numbers and req_cur:
            # Follow-up with no dimensions: do not lose the original request's parts/values
            return {
                "reply": (
                    f"❓ Tin nhắn chưa có kích thước cụ thể. Yêu cầu đang xử lý là: **`{req_cur}`**.\n"
                    "Hãy chọn một phương án bên dưới, hoặc nhắn rõ (VD: *\"đổi cả 2\"*, *\"đổi từ A thành B\"*)."
                ),
                "action": "propose_options" if resolutions else "reply_only",
                "suggested_request": "",
                "options": resolutions,
            }
        if not any(k in msg_norm for k in ("tai sao", "vi sao", "giai thich", "la sao", "?")):
            return {
                "reply": f"🔄 Đã nhận yêu cầu từ chat: **`{msg}`**. Đang phân tích bản vẽ và kiểm tra ràng buộc CAD cho bạn…",
                "action": "run_request",
                "suggested_request": msg,
                "options": [],
            }

    # 4) Conversational Q&A grounded in actual document/plan data (+ Gemini if online)
    doc_ctx = _load_doc_summary_context(document_id, plan)
    gemini_ans = _try_gemini_chat_answer(doc_ctx, plan, req_cur, msg)
    if gemini_ans:
        return {
            "reply": gemini_ans,
            "action": "reply_only",
            "suggested_request": "",
            "options": resolutions,
        }

    prod_name = doc_ctx["product_name"]
    sh_names = doc_ctx["sheet_names"]
    comps = doc_ctx["components"]
    parts = [f"📐 **Thông tin trực tiếp trên tài liệu `{prod_name}`:**"]
    # Hỏi "có những bản vẽ/tờ nào" thì phải liệt kê tờ, kể cả khi đang có kế hoạch/xung đột (lúc AI quá tải chỉ còn câu này)
    asks_sheets = any(k in msg_norm for k in (
        "ban ve nao", "to nao", "nhung ban ve", "nhung to", "cac ban ve", "cac to", "danh sach ban ve",
        "danh sach to", "bao nhieu ban ve", "bao nhieu to", "may to", "may ban ve"))
    if asks_sheets:
        listed = [str(n) for n in sh_names if str(n).strip()]
        if listed:
            parts.append(f"• Tài liệu có **{len(listed)}** tờ bản vẽ:\n  - " + "\n  - ".join(listed[:40])
                         + (f"\n  - … và {len(listed) - 40} tờ khác" if len(listed) > 40 else ""))
        else:
            parts.append("• Chưa nhận diện được khung/tờ bản vẽ nào trong tài liệu này.")
    elif conflicts:
        seen_c: List[str] = []
        for cf in conflicts[:3]:
            if isinstance(cf, dict) and cf.get("reason"):
                cr = re.sub(r"\bCụm\s*\[VIEW_\d+\]\s*", "", str(cf["reason"]), flags=re.IGNORECASE).strip()
                if cr not in seen_c:
                    seen_c.append(cr)
                    parts.append(f"• **Ràng buộc kích thước**: {cr}")
        parts.append(
            "• **Nguyên lý CAD**: Các đoạn nối tiếp chung một đường gióng sẽ quyết định kích thước tổng của đúng phần nối tiếp đó; "
            "những bộ phận tách rời khác không chung đường đo luôn được bảo toàn."
        )
    elif plan and (plan.get("edits") or []):
        edits = plan.get("edits") or []
        parts.append(f"• Kế hoạch hiện tại có **{len(edits)}** thay đổi theo yêu cầu (`{req_cur}`).")
    else:
        parts.append(f"• Tài liệu hiện có **{len(sh_names)}** khung/tờ bản vẽ: " + (", ".join(sh_names[:4]) or document_id) + ".")
    if comps:
        comp_summary = "; ".join(f"{c['name']} ({c['relation']})" for c in comps[:5])
        parts.append(f"• **Các bộ phận nhận diện**: {comp_summary}.")
    if doc_ctx["sample_dims"]:
        parts.append(f"• **Một số số đo đọc được**: {', '.join(doc_ctx['sample_dims'][:12])}.")
    parts.append("💬 Bạn có thể nhắn yêu cầu chỉnh sửa (kèm điều kiện giữ nguyên kích thước nào nếu muốn) hoặc hỏi chi tiết từng bộ phận ngay tại đây.")
    return {
        "reply": "\n".join(parts),
        "action": "reply_only",
        "suggested_request": "",
        "options": resolutions,
    }


def _build_honest_keep_or_expand_options(
    pairs: List[Dict[str, float]],
    conflicts: List[Dict[str, Any]],
    raw_req: str,
) -> List[Dict[str, Any]]:
    c_info = _primary_conflict_info(conflicts)
    p_outer = c_info["p_outer"] if c_info else None
    r_outer = c_info["r_outer"] if c_info else None
    ori_phrase = c_info["ori_phrase"] if c_info else "kích thước phủ bì"
    sync_label = f"{p_outer:g}→{r_outer:g} mm" if (p_outer is not None and r_outer is not None) else "theo tổng mới"
    keep_phrase = f"{p_outer:g} mm" if p_outer is not None else "phủ bì hiện hữu"
    keep_req_tail = f"giữ nguyên kích thước phủ bì {p_outer:g}" if p_outer is not None else "giữ nguyên kích thước phủ bì"

    opts: List[Dict[str, Any]] = []
    for idx, pr in enumerate(pairs):
        o_v, n_v = pr["old"], pr["new"]
        kind_lbl = "độ dày" if o_v <= 6.0 else "kích thước"
        others = ", ".join(f"{op['old']:g}→{op['new']:g} mm" for op in pairs if op is not pr)
        opts.append(
            {
                "id": f"preserve_envelope_{idx + 1}" if idx > 0 else "preserve_envelope",
                "label": f"Giữ nguyên {keep_phrase} — chỉ đổi {kind_lbl} {o_v:g} → {n_v:g} mm",
                "badge": f"Bảo toàn {keep_phrase}",
                "description": (
                    f"Ưu tiên đổi {kind_lbl} {o_v:g} → {n_v:g} mm"
                    + (f" và co bù phần nội bộ ({others}) để giữ đúng {keep_phrase}." if others else f" và co bù nội bộ để giữ {keep_phrase}.")
                ),
                "suggested_request": f"Chỉ thay đổi {kind_lbl} từ {o_v:g} thành {n_v:g}, {keep_req_tail}",
                "recommended": idx == 0,
            }
        )
    all_lbl = "; ".join(f"{p['old']:g} → {p['new']:g} mm" for p in pairs)
    base_clean = re.sub(r"[,\s]+$", "", raw_req or "")
    opts.append(
        {
            "id": "expand_envelope",
            "label": f"Đồng ý đổi cả {len(pairs)} thông số ({all_lbl}) & cập nhật {ori_phrase} ({sync_label})",
            "badge": "Đổi cùng 1 lần · Đúng hình học CAD",
            "description": f"Đổi đồng thời {all_lbl} và cho phép cập nhật {ori_phrase} ({sync_label}); giữ nguyên các chi tiết tách rời khác.",
            "suggested_request": (
                f"{base_clean}, đồng thời cho phép tăng kích thước phủ bì và đồng bộ {ori_phrase} liên quan"
                if base_clean
                else f"đổi {all_lbl}, đồng thời cho phép tăng kích thước phủ bì"
            ),
            "recommended": False,
        }
    )
    return opts
