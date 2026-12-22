"""Universal Parametric Constraint, Intent, Scoping, and Chain Solver for Arbitrary DWGs.

Replaces drawing-specific heuristics with general geometric & BOM-graph reasoning:
1. Natural-language + relative-delta + target-only transition resolution.
2. Graph-based scope selection (part-scoped vs whole-assembly cascade).
3. Generalized circular/rectangular/height structural coupling rules.
4. General uniform-pitch hole-array & body-vs-margin chain decomposition.
5. Context-aware BOM/MTEXT/ATTRIB/3D-override token synchronization.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple


_VN_STOPWORDS = {
    "chieu", "dai", "rong", "cao", "day", "kich", "thuoc", "duong", "kinh",
    "ban", "thanh", "tang", "giam", "them", "bot", "sua", "doi", "cap",
    "nhat", "chinh", "dung", "sai", "thep", "sat", "nhom", "inox", "chi",
    "tiet", "bo", "phan", "muc", "to", "so", "tu", "sang", "den", "len",
    "xuong", "mm", "cm", "m", "va", "voi", "cho", "cua", "trong", "ngoai",
    "han", "cat", "laser", "nham", "son", "ma", "rev", "ly", "dem", "li",
    "phan", "tac", "thanh", "la", "tu", "oi",
}

_ASSEMBLY_HINTS = (
    "cum ", "tong the", "lap ghep", "assembly", "khung ", "toan bo", "main",
)


def norm_vn(text: str) -> str:
    s = (text or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.lower()).strip()


def fmt_num(v: float) -> str:
    rv = round(float(v), 2)
    if abs(rv - round(rv)) < 1e-3:
        return str(int(round(rv)))
    return f"{rv:.2f}".rstrip("0").rstrip(".")


def _normalize_numeric_decimals_and_units(raw: str) -> str:
    """Normalize decimal commas (e.g. 12,5 -> 12.5) and VN workshop units (ly/cm/phân/tấc) to mm."""
    s = re.sub(r"(?<=\d),(?=\d)", ".", raw or "")

    def _scale_unit(m: re.Match, factor: float) -> str:
        try:
            val = float(m.group(1)) * factor
            return f"{fmt_num(val)}mm"
        except Exception:
            return m.group(0)

    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:cm)\b", lambda m: _scale_unit(m, 10.0), s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:ph[aâ]n|phan)\b", lambda m: _scale_unit(m, 10.0), s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:t[aấ]c|tac)\b", lambda m: _scale_unit(m, 100.0), s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*(?:ly|dem|li)\b", r"\1mm", s, flags=re.I)
    return s


def _infer_role_from_clause(prefix_norm: str, ref_val: Optional[float] = None) -> str:
    if any(k in prefix_norm for k in ("chieu dai", "do dai", "dai ", " dai", "length")):
        return "length"
    if any(k in prefix_norm for k in ("do day", "be day", "chieu day", "day ", " day", "thickness")):
        return "thickness"
    if any(k in prefix_norm for k in ("chieu cao", "do cao", "cao ", " cao", "height")):
        return "height"
    if any(k in prefix_norm for k in ("chieu rong", "be rong", "rong ", " rong", "width")):
        if ref_val is not None and ref_val >= 120.0:
            return "length"
        return "width"
    if any(k in prefix_norm for k in ("duong kinh", "phi ", "duong kinh ngoai", "diameter")):
        return "diameter"
    if any(k in prefix_norm for k in ("ban kinh", "radius")):
        return "radius"
    return "dimension"


def _parse_explicit_in_clause(
    cl: str,
    seen: Set[Tuple[float, float, str]],
) -> List[Dict[str, Any]]:
    """Parse explicit old->new pairs and AxBxC -> MxNxP tuples inside one clause."""
    out: List[Dict[str, Any]] = []
    cl_norm = norm_vn(cl)
    consumed_spans: List[Tuple[int, int]] = []
    verb_bridge = r"(?:(?:doi|sua|chinh|chuyen|tang|giam|keo|rut|nang|ha|tro|change|edit|modify|adjust|update)\s+)?"
    num_tok = r"[dDøØrR]?\s*(\d+(?:\.\d+)?)"
    tuple_pat = re.compile(
        rf"{num_tok}\s*[x×*]\s*{num_tok}(?:\s*[x×*]\s*{num_tok})?\s*(?:mm)?\s*{verb_bridge}(?:thành|sang|lên|xuống|về|tới|đến|to|into|->|=>|→)\s*{num_tok}\s*[x×*]\s*{num_tok}(?:\s*[x×*]\s*{num_tok})?",
        re.I,
    )
    for tm in tuple_pat.finditer(cl):
        consumed_spans.append((tm.start(), tm.end()))
        olds = [tm.group(1), tm.group(2), tm.group(3)]
        news = [tm.group(4), tm.group(5), tm.group(6)]
        roles = ("length", "width", "height") if olds[2] is not None else ("length", "width")
        for idx_t, (os_t, ns_t) in enumerate(zip(olds, news)):
            if os_t is None or ns_t is None:
                continue
            ov, nv = float(os_t), float(ns_t)
            if abs(ov - nv) < 1e-4:
                continue
            role = roles[idx_t]
            key = (round(ov, 3), round(nv, 3), role)
            if key not in seen:
                seen.add(key)
                out.append({"old": ov, "new": nv, "delta": nv - ov, "role": role})

    # Che phần "AxB thành MxN" đã đọc để không ghép nhầm số giữa hai bộ (vd 60 -> 31 trong "30x60 thành 31x61")
    masked = cl
    for s0, e0 in consumed_spans:
        masked = masked[:s0] + " " * (e0 - s0) + masked[e0:]
    masked_norm = norm_vn(masked)

    # "31 (đang 30)" / "31 (hiện 30)" / "31 (cũ 30)": số mới kèm số hiện tại trong ngoặc
    cur_pat = re.compile(
        r"[dDøØrR]?(\d+(?:\.\d+)?)\s*(?:mm)?\s*\(\s*(?:dang la|dang|hien tai la|hien tai|hien la|hien|cu la|cu|truoc la|truoc do la|old|current)"
        r"\s*:?\s*[dDøØrR]?(\d+(?:\.\d+)?)\s*(?:mm)?\s*\)",
        re.I,
    )
    for m in cur_pat.finditer(masked_norm):
        old_v, new_v = float(m.group(2)), float(m.group(1))
        if abs(old_v - new_v) < 1e-4:
            continue
        role = _infer_role_from_clause(norm_vn(masked_norm[: m.start()]) or cl_norm, ref_val=old_v)
        key = (round(old_v, 3), round(new_v, 3), role)
        if key not in seen:
            seen.add(key)
            out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": role})
    masked_norm = cur_pat.sub(lambda m: " " * len(m.group(0)), masked_norm)

    # "bằng" chỉ là động từ đổi khi câu dùng "thay A bằng B" (tránh "lỗ 10 bằng 2 vít")
    bang = "|bằng|bang" if re.search(r"\bthay\b", cl_norm) else ""
    pat = re.compile(
        rf"(?:(?:từ|from)\s*)?[dDøØrR]?(\d+(?:\.\d+)?)\s*(?:mm)?\s*{verb_bridge}(?:thành|sang|lên|xuống|về|tới|đến|còn|thanh|len|xuong|ve|toi|den|con{bang}|to|into|->|=>|→|➔)\s*[dDøØrR]?(\d+(?:\.\d+)?)",
        re.I,
    )
    # Match on normalized-accent string OR raw string while keeping offset mapping via cl_norm for Vietnamese verb bridges
    target_strs = [(masked, masked_norm)]
    for raw_s, norm_s in target_strs:
        # First pass on raw_s handles accented words ("đổi thành", "về"); second on norm_s catches unaccented/mixed phrasings
        for probe in (raw_s, norm_s):
            for m in pat.finditer(probe):
                try:
                    old_v = float(m.group(1))
                    new_v = float(m.group(2))
                except Exception:
                    continue
                if abs(old_v - new_v) < 1e-4:
                    continue
                prefix_norm = norm_vn(probe[: m.start()]) or cl_norm
                role = _infer_role_from_clause(prefix_norm, ref_val=old_v)
                key = (round(old_v, 3), round(new_v, 3), role)
                if key not in seen:
                    seen.add(key)
                    out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": role})
    return out


def parse_explicit_transitions(request_text: str) -> List[Dict[str, Any]]:
    """Parse explicit old->new pairs (and AxBxC -> MxNxP tuples) from natural Vietnamese/English text."""
    raw = _normalize_numeric_decimals_and_units(request_text or "")
    clauses = [c.strip() for c in re.split(r"(?:và|đồng thời|cùng với|;|,|\n)", raw, flags=re.I) if c.strip()]
    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[float, float, str]] = set()
    for cl in clauses:
        out.extend(_parse_explicit_in_clause(cl, seen))
    return out


def _is_angular_or_ordinate_dim(d: Dict[str, Any]) -> bool:
    ori = str(d.get("orientation") or "").lower()
    etype = str(d.get("entity_type") or "").lower()
    if any(k in ori for k in ("ang", "ord")) or "angular" in etype or "ordinate" in etype:
        return True
    if bool(d.get("is_angular")):
        return True
    dt = d.get("dimtype", d.get("dimension_type"))
    if dt is not None and (int(dt) & 7) in (2, 5, 6):
        return True
    txt = str(d.get("text_override") or "")
    if "°" in txt or "%%d" in txt.lower():
        return True
    return False


def _pick_source_dim_for_role(
    role: str,
    candidate_dims: List[Dict[str, Any]],
    target_val: Optional[float] = None,
) -> Optional[float]:
    """Infer which existing CAD dimension corresponds to a relative-delta or target-only clause."""
    if not candidate_dims:
        return None

    filtered_cands = [d for d in candidate_dims if not _is_angular_or_ordinate_dim(d) and not d.get("is_legend")]
    if not filtered_cands:
        filtered_cands = candidate_dims

    freq_by_val: Dict[float, int] = {}
    views_by_val: Dict[float, Set[str]] = {}
    vals_by_ori: Dict[str, List[float]] = {}
    max_noncirc_mv = 0.0
    for d in filtered_cands:
        mv = float(d.get("measurement") or 0.0)
        if mv <= 0.5:
            continue
        k = round(mv, 1)
        freq_by_val[k] = freq_by_val.get(k, 0) + 1
        vid = str(d.get("view_id") or d.get("view_tag") or d.get("sheet_id") or "")
        if vid:
            views_by_val.setdefault(k, set()).add(vid)
        if not d.get("is_circular"):
            if mv > max_noncirc_mv:
                max_noncirc_mv = mv
            ori_k = str(d.get("orientation") or "")
            vals_by_ori.setdefault(ori_k, []).append(mv)

    # Identify overall parent envelope dims that equal the sum of smaller chain dims in the same orientation
    parent_chain_vals: Set[float] = set()
    for ori_k, vlist in vals_by_ori.items():
        uvals = sorted({round(v, 1) for v in vlist})[:60]
        uset = set(uvals)
        for v in uvals:
            if v < 30.0:
                continue
            smalls = [s for s in uvals if 3.0 <= s <= v - 5.0]
            if any(abs(v - (a + b)) <= 1.0 or (v - (a + b)) in uset for i_a, a in enumerate(smalls) for b in smalls[i_a:]):
                parent_chain_vals.add(v)

    # "chiều dài / chiều cao" không kèm số cũ = kích thước bao lớn nhất theo phương đó, không phải con số lặp nhiều lần
    max_by_ori: Dict[str, float] = {}
    for ori_k, vlist in vals_by_ori.items():
        if vlist:
            max_by_ori[ori_k] = max(vlist)

    scored: List[Tuple[float, float]] = []
    for d in filtered_cands:
        mv = float(d.get("measurement") or 0.0)
        if mv <= 0.5:
            continue
        ori = str(d.get("orientation") or "")
        is_circ = bool(d.get("is_circular"))
        k = round(mv, 1)
        rep_cnt = freq_by_val.get(k, 1)
        view_cnt = len(views_by_val.get(k, ()))
        s = 0.0
        # Cross-view consensus distinguishes true part spans from single isolated outlier dims
        consensus_bonus = min(6, max(0, rep_cnt - 1)) * 11.0 + min(4, max(0, view_cnt - 1)) * 16.0
        span_ratio = min(1.0, mv / max_noncirc_mv) if (not is_circ and max_noncirc_mv > 1e-3) else 0.0
        is_parent_chain = (k in parent_chain_vals) and not is_circ

        if role in ("diameter", "radius"):
            if is_circ:
                s += 100.0
            s += min(38.0, math.log1p(mv) * 6.0) + consensus_bonus
        elif role == "height":
            if ori == "Vertical" and not is_circ:
                s += 90.0
                if target_val is None and abs(mv - max_by_ori.get(ori, 0.0)) <= 0.5:
                    s += 60.0
            elif is_circ:
                s -= 80.0
            s += min(38.0, math.log1p(mv) * 6.0) + consensus_bonus + span_ratio * 26.0
            if is_parent_chain:
                s += 28.0
            if max_noncirc_mv >= 60.0 and mv <= max(25.0, max_noncirc_mv * 0.34):
                s -= 42.0
        elif role == "thickness":
            if not is_circ and mv <= 80.0:
                s += 80.0
                if mv >= 1.5:
                    s += 15.0
            elif is_circ:
                s -= 80.0
            s += min(3, max(0, rep_cnt - 1)) * 6.0
        elif role in ("length", "width"):
            if ori == "Horizontal" and not is_circ:
                s += 85.0
                # chỉ khi chiều dài bao ngang rõ ràng là kích thước dài nhất (≥10% hơn bao đứng); khung tròn D1038 x 983
                # (bao ngang 1043 ~ bao đứng 1038) là mơ hồ -> giữ cách chấm điểm theo đồng thuận các hình chiếu
                other_max = max((v for k, v in max_by_ori.items() if k != ori and k in ("Horizontal", "Vertical")), default=0.0)
                if role == "length" and target_val is None and abs(mv - max_by_ori.get(ori, 0.0)) <= 0.5 \
                        and mv >= 1.10 * other_max:
                    s += 60.0
            elif not is_circ:
                s += 40.0
            else:
                s -= 80.0
            s += min(40.0, math.log1p(mv) * 6.2) + consensus_bonus + span_ratio * 30.0
            if is_parent_chain:
                s += 32.0
            if max_noncirc_mv >= 60.0 and mv <= max(25.0, max_noncirc_mv * 0.34):
                s -= 42.0
        else:
            if not is_circ:
                s += 30.0
            else:
                s -= 40.0
            s += min(34.0, math.log1p(mv) * 5.2) + consensus_bonus * 0.7 + span_ratio * 22.0
            if is_parent_chain:
                s += 24.0

        if target_val is not None and abs(mv - target_val) > 0.5:
            # Prefer a dimension reasonably close in scale to the target (within 0.35x..2.8x)
            ratio = mv / max(1e-3, target_val)
            if 0.35 <= ratio <= 2.8:
                s += 45.0 - abs(1.0 - ratio) * 20.0
            else:
                s -= 40.0
        scored.append((s, mv))

    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    return scored[0][1]


def _is_geometric_half(dims: List[Dict[str, Any]], half_val: float, full_val: float) -> bool:
    """Có kích thước 'nửa khoảng' THẬT: cùng phương với một kích thước toàn phần full_val, chung một đầu với nó và đầu kia
    nằm ở giữa khoảng. Hai con số chỉ tình cờ bằng nửa nhau (bàn 1200 x 600) không phải nửa khoảng."""
    def ends(d: Dict[str, Any], ax: int) -> Optional[Tuple[float, float]]:
        try:
            a, b = float(d["p1"][ax]), float(d["p2"][ax])
        except Exception:
            return None
        return (min(a, b), max(a, b))

    fulls = [d for d in dims if not d.get("is_circular") and abs(float(d.get("measurement") or 0.0) - full_val) <= 1.0]
    halves = [d for d in dims if not d.get("is_circular") and abs(float(d.get("measurement") or 0.0) - half_val) <= 1.0]
    for f in fulls:
        ori = f.get("orientation")
        if ori not in ("Horizontal", "Vertical"):
            continue
        ax = 0 if ori == "Horizontal" else 1
        fe = ends(f, ax)
        if not fe or fe[1] - fe[0] <= 1e-6:
            continue
        tol = 0.02 * (fe[1] - fe[0])
        mid = (fe[0] + fe[1]) * 0.5
        for h in halves:
            if h.get("orientation") != ori:
                continue
            he = ends(h, ax)
            if not he:
                continue
            if (abs(he[0] - fe[0]) <= tol and abs(he[1] - mid) <= tol) or (abs(he[1] - fe[1]) <= tol and abs(he[0] - mid) <= tol):
                return True
    return False


def resolve_request_transitions(
    request_text: str,
    candidate_dims: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Resolve explicit pairs, relative deltas (+X / -X / X%), and target-only edits against CAD dims."""
    dims = list(candidate_dims or [])
    raw = _normalize_numeric_decimals_and_units(request_text or "")
    clauses = [c.strip() for c in re.split(r"(?:và|đồng thời|cùng với|;|,|\n)", raw, flags=re.I) if c.strip()]
    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[float, float, str]] = set()

    num_tok = r"[dDøØrR]?\s*(\d+(?:\.\d+)?)"
    target_tuple_pat = re.compile(
        rf"(?:thành|sang|lên|xuống|về|kích thước|kt|to|into|=|:)?\s*{num_tok}\s*[x×*]\s*{num_tok}(?:\s*[x×*]\s*{num_tok})?\s*(?:mm)?\b",
        re.I,
    )

    for cl in clauses:
        # 0) Explicit old->new inside this clause (preserves mixed explicit + relative/target-only clauses!)
        explicit_cl = _parse_explicit_in_clause(cl, seen)
        if explicit_cl:
            out.extend(explicit_cl)
            continue

        cl_norm = norm_vn(cl)
        role = _infer_role_from_clause(cl_norm)

        # 0b) Target-only multi-axis tuple: "đổi thành 720x720x750"
        m_tup = target_tuple_pat.search(cl)
        if m_tup and dims:
            vals = [v for v in (m_tup.group(1), m_tup.group(2), m_tup.group(3)) if v is not None]
            roles = ("length", "width", "height") if len(vals) == 3 else ("length", "width")
            added_tup = False
            for r_ax, v_str in zip(roles, vals):
                new_v = float(v_str)
                old_v = _pick_source_dim_for_role(r_ax, dims, target_val=new_v)
                if old_v is not None and abs(old_v - new_v) > 1e-4:
                    key = (round(old_v, 3), round(new_v, 3), r_ax)
                    if key not in seen:
                        seen.add(key)
                        out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": r_ax})
                        added_tup = True
            if added_tup:
                continue

        # 1) Percentage scale: "tang 20%" / "giam 10%"
        m_pct = re.search(
            r"(tang|giam|phong to|thu nho|increase|decrease|reduce|scale)\D{0,20}(\d+(?:\.\d+)?)\s*%",
            cl_norm,
        )
        if m_pct:
            verb, pct = m_pct.group(1), float(m_pct.group(2))
            factor = (1.0 - pct / 100.0) if any(k in verb for k in ("giam", "thu", "decrease", "reduce")) else (1.0 + pct / 100.0)
            old_v = _pick_source_dim_for_role(role, dims)
            if old_v is not None:
                new_v = round(old_v * factor, 2)
                key = (round(old_v, 3), round(new_v, 3), role)
                if key not in seen and abs(new_v - old_v) > 1e-4:
                    seen.add(key)
                    out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": role})
                    continue

        # 2) Relative delta: "tang them 20mm", "tang chieu rong them 9mm", "rut ngan di 15mm", "sang hai ben moi ben 10mm"
        # Note: exclude bare "len/xuong" without "them/di/bot/ra/vao" so "tang chieu cao len 750" goes to target-only (step 3)
        m_delta = re.search(
            r"\b(tang|cong|keo\s+dai|mo\s+rong|giam|tru|rut\s+ngan|cat\s+ngan|thu\s+hep|increase|decrease|reduce)"
            r"(?:\s+(?:(?!(?:thanh|len|xuong|toi|den)\s+\d)\D{1,36}?\s+)?(?:them|di|bot|ra|vao|by)|(?=\s*\d))"
            r"\s*(\d+(?:\.\d+)?)\s*(?:mm)?\b",
            cl_norm,
        )
        m_both_side = re.search(r"moi\s*(?:ben|phia|dau)\s*(\d+(?:\.\d+)?)\s*(?:mm)?\b", cl_norm)
        # Không động từ: "dài thêm 10mm", "cao thêm 20", "rộng ra 5", "ngắn đi 10", "mỏng bớt 1", "dày hơn 2mm"
        m_adj = None if (m_delta or m_both_side) else re.search(
            r"\b(dai|rong|cao|day|to|lon|ngan|hep|thap|mong|nho)\s+(?:them|ra|hon|bot|di|lai|xuong)\s*(\d+(?:\.\d+)?)\s*(?:mm)?\b",
            cl_norm,
        )
        if m_adj:
            adj = m_adj.group(1)
            if role == "dimension":
                role = {"dai": "length", "ngan": "length", "rong": "width", "hep": "width", "cao": "height",
                        "thap": "height", "day": "thickness", "mong": "thickness"}.get(adj, role)
            delta = (-1.0 if adj in ("ngan", "hep", "thap", "mong", "nho") or re.search(r"\b(bot|xuong)\b", m_adj.group(0))
                     else 1.0) * float(m_adj.group(2))
            old_v = _pick_source_dim_for_role(role, dims)
            if old_v is not None and abs(delta) > 1e-4 and old_v + delta > 0.1:
                new_v = round(old_v + delta, 3)
                key = (round(old_v, 3), round(new_v, 3), role)
                if key not in seen:
                    seen.add(key)
                    out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": role})
                continue
        if m_delta or m_both_side:
            if m_both_side:
                mag = float(m_both_side.group(1)) * 2.0
                sign = -1.0 if any(k in cl_norm for k in ("giam", "cat", "rut", "thu", "tru")) else 1.0
            else:
                verb = m_delta.group(1)
                mag = float(m_delta.group(2))
                sign = -1.0 if any(k in verb for k in ("giam", "tru", "rut", "cat", "thu", "decrease", "reduce")) else 1.0
            delta = sign * mag
            old_v = _pick_source_dim_for_role(role, dims)
            if old_v is not None and abs(delta) > 1e-4:
                new_v = round(old_v + delta, 3)
                if new_v > 0.1:
                    key = (round(old_v, 3), round(new_v, 3), role)
                    if key not in seen:
                        seen.add(key)
                        out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": role})
                        continue

        # 3) Target-only assignment: "sua chieu dai thanh 500mm", "doi duong kinh len 900", "cao 750"
        m_set = re.search(
            r"(?:thành|sang|len|xuong|ve|toi|den|thanh|la|to|into|=|:)\s*(?:[dDøØrR]|phi\s*)?(\d+(?:\.\d+)?)\s*(?:mm)?\b",
            cl_norm,
        )
        if not m_set:
            m_set = re.search(
                r"\b(?:chieu\s*)?(?:dai|rong|cao|day|duong\s*kinh|ban\s*kinh|phi|height|width|length|diameter)\s*(?:la|=|:)?\s*[dDøØrR]?\s*(\d+(?:\.\d+)?)\s*(?:mm)?\b",
                cl_norm,
            )
        if m_set:
            new_v = float(m_set.group(1))
            old_v = _pick_source_dim_for_role(role, dims, target_val=new_v)
            if old_v is not None and abs(old_v - new_v) > 1e-4:
                key = (round(old_v, 3), round(new_v, 3), role)
                if key not in seen:
                    seen.add(key)
                    out.append({"old": old_v, "new": new_v, "delta": new_v - old_v, "role": role})

    # 4) Fallback via backend.services.intent_service if still empty
    if not out and dims:
        try:
            from backend.services.intent_service import extract_intent_local

            parsed = extract_intent_local(request_text)
            sub_list = (parsed or {}).get("sub_intents") or ([parsed] if parsed else [])
            for sub in sub_list:
                if not isinstance(sub, dict):
                    continue
                ax = str(sub.get("axis") or "")
                role_map = {"dai": "length", "rong": "width", "ngang": "width", "cao": "height", "doc": "height",
                            "day": "thickness", "duong_kinh": "diameter"}
                role = role_map.get(ax, "dimension")
                nv = sub.get("new_value")
                ov = sub.get("old_value")
                dv = sub.get("delta")
                if ov is None:
                    ov = _pick_source_dim_for_role(role, dims, target_val=float(nv) if nv is not None else None)
                if ov is not None:
                    ov_f = float(ov)
                    nv_f = float(nv) if nv is not None else (ov_f + float(dv) if dv is not None else None)
                    if nv_f is not None and abs(nv_f - ov_f) > 1e-4:
                        key = (round(ov_f, 3), round(nv_f, 3), role)
                        if key not in seen:
                            seen.add(key)
                            out.append({"old": ov_f, "new": nv_f, "delta": nv_f - ov_f, "role": role})
        except Exception:
            pass

    return out


def extract_part_match_score(sheet_name: str, req_norm: str, codes: Iterable[str]) -> int:
    score = 0
    for c in codes or ():
        cn = norm_vn(str(c))
        if len(cn) >= 3 and cn in req_norm:
            score += 120
    clean_name = re.sub(r"\([^)]*\)", " ", sheet_name or "")
    nn = norm_vn(clean_name)
    if nn and len(nn) >= 4 and nn in req_norm:
        score += 150
    toks = [t for t in re.split(r"[\s,./()-]+", nn) if len(t) >= 2 and t not in _VN_STOPWORDS]
    hits = sum(1 for t in toks if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", req_norm))
    if toks and hits >= min(2, len(toks)):
        score += hits * 45
    return score


def score_sheet_priority_for_pair(
    sheet_obj: Dict[str, Any],
    req_norm: str,
    graph_degree: int = 0,
    is_seed: bool = False,
) -> int:
    """Rank which sheet best represents a direct user-requested parameter without product-specific names."""
    sname_n = norm_vn(str(sheet_obj.get("name") or ""))
    codes = sheet_obj.get("source_codes") or []
    score = 0
    if is_seed:
        score += 200
    score += extract_part_match_score(sname_n, req_norm, codes)
    if any(h in sname_n for h in _ASSEMBLY_HINTS):
        score += 80
    if re.search(r"(?:tờ|to|sheet)\s*0?[12]", sname_n):
        score += 25
    score += min(60, graph_degree * 12)
    return score


def _code_series_prefix(code: str) -> str:
    c = str(code or "").strip()
    if re.fullmatch(r"\d+(?:\.\d+){3,}", c):
        return c.rsplit(".", 1)[0]
    return c


def expand_assembly_continuation_sheet_ids(
    sheet_list: List[Dict[str, Any]],
    seed_assembly_sheet_ids: Iterable[str],
    graph_data: Optional[Dict[str, Any]] = None,
) -> Set[str]:
    """Find continuation geometry/BOM sheets belonging to the same assemblies (e.g. Tờ 02/04..04/04).

    Filters out document-wide titleblock codes (e.g. doc filename code, designer tags)
    and pure leaf-part detail codes so unrelated sub-part sheets are never dragged in.
    """
    seed_ids = {str(s) for s in (seed_assembly_sheet_ids or ()) if s}
    if not seed_ids or not sheet_list:
        return set(seed_ids)

    n_total = len(sheet_list)
    code_freq: Dict[str, int] = {}
    for s in sheet_list:
        for sc in s.get("source_codes") or []:
            k = norm_vn(str(sc))
            if k:
                code_freq[k] = code_freq.get(k, 0) + 1
            pfx = norm_vn(_code_series_prefix(str(sc)))
            if pfx and pfx != k:
                code_freq[pfx] = code_freq.get(pfx, 0) + 1

    leaf_detail_codes: Set[str] = set()
    leaf_only_sids: Set[str] = set()
    for n in (graph_data or {}).get("nodes") or []:
        c = norm_vn(str(n.get("code") or ""))
        ds = {str(x) for x in (n.get("detail_sheets") or []) if x}
        if c and ds and not (ds & seed_ids):
            leaf_detail_codes.add(c)
            leaf_detail_codes.add(norm_vn(_code_series_prefix(c)))
            leaf_only_sids.update(ds)

    def _is_drawing_code(tok_n: str) -> bool:
        if not tok_n or len(tok_n) < 5:
            return False
        if re.fullmatch(r"\d+(?:\.\d+)?(?:mm|cm|m|m2|kg)?", tok_n):
            return False
        return bool(re.search(r"\d+\.\d+\.\d+", tok_n) or (any(ch.isalpha() for ch in tok_n) and any(ch.isdigit() for ch in tok_n)))

    max_common_freq = max(4, int(n_total * 0.32))
    asm_codes: Set[str] = set()
    asm_base_names: Set[str] = set()
    is_pkg_seed = False

    sheet_by_id = {str(s.get("id")): s for s in sheet_list if s.get("id")}
    for sid in seed_ids:
        s = sheet_by_id.get(sid)
        if not s:
            continue
        sn_raw = str(s.get("name") or "")
        sn_clean = norm_vn(re.sub(r"\([^)]*\)", " ", sn_raw))
        if "dong goi" in sn_clean or "carton" in sn_clean:
            is_pkg_seed = True
        if len(sn_clean) >= 4 and not sn_clean.startswith(("tru", "sheet", "khung sat dong")):
            if any(h in sn_clean for h in _ASSEMBLY_HINTS) or re.search(r"\b\d{3,4}\s*[x×*]\s*\d{3,4}\b", sn_clean):
                asm_base_names.add(sn_clean)
        for sc in s.get("source_codes") or []:
            sc_s = str(sc).strip()
            sc_n = norm_vn(sc_s)
            if not _is_drawing_code(sc_n):
                continue
            if code_freq.get(sc_n, 0) > max_common_freq:
                continue
            if sc_n not in leaf_detail_codes:
                asm_codes.add(sc_n)
            pfx_n = norm_vn(_code_series_prefix(sc_s))
            if _is_drawing_code(pfx_n) and pfx_n not in leaf_detail_codes and code_freq.get(pfx_n, 0) <= max_common_freq:
                asm_codes.add(pfx_n)

    out = set(seed_ids)
    for s in sheet_list:
        sid = str(s.get("id") or "")
        if not sid or sid in out or sid in leaf_only_sids:
            continue
        sn_n = norm_vn(str(s.get("name") or ""))
        if not is_pkg_seed and any(k in sn_n for k in ("dong goi", "carton", "rap go", "rap mica")):
            continue
        sn_clean = norm_vn(re.sub(r"\([^)]*\)", " ", str(s.get("name") or "")))
        s_codes = set()
        for sc in s.get("source_codes") or []:
            sc_n = norm_vn(str(sc))
            if _is_drawing_code(sc_n):
                s_codes.add(sc_n)
                pfx_s = norm_vn(_code_series_prefix(str(sc)))
                if _is_drawing_code(pfx_s):
                    s_codes.add(pfx_s)
        if (asm_codes & s_codes) and (not asm_base_names or sn_clean in asm_base_names or any(h in sn_clean for h in _ASSEMBLY_HINTS)):
            out.add(sid)
        elif asm_base_names and sn_clean in asm_base_names:
            out.add(sid)
    return out


def classify_modification_scope(
    sheet_list: List[Dict[str, Any]],
    graph_data: Optional[Dict[str, Any]],
    request_text: str,
    root_target_ids: Optional[List[str]],
    seed_sheet_ids: Optional[List[str]],
    related_sheet_ids: Optional[List[str]],
) -> Dict[str, Any]:
    """Decide whether edits should stay strictly part-scoped or cascade across assembly sheets."""
    all_ids = [str(s.get("id")) for s in sheet_list if s.get("id")]
    explicit_ui_focus = bool(root_target_ids) and len(root_target_ids) <= 2 and len(all_ids) > len(root_target_ids)

    seeds = [str(x) for x in (seed_sheet_ids or []) if x]
    rels = [str(x) for x in (related_sheet_ids or []) if x]
    nodes = (graph_data or {}).get("nodes") or []
    edges = (graph_data or {}).get("edges") or []

    # Calculate graph connectivity / degrees
    degree_by_code: Dict[str, int] = {}
    sheet_to_codes: Dict[str, Set[str]] = {}
    for n in nodes:
        code = str(n.get("code") or "")
        for sid in n.get("detail_sheets") or []:
            sheet_to_codes.setdefault(str(sid), set()).add(code)
    for e in edges:
        src, dst = str(e.get("source") or ""), str(e.get("target") or "")
        if src:
            degree_by_code[src] = degree_by_code.get(src, 0) + 1
        if dst:
            degree_by_code[dst] = degree_by_code.get(dst, 0) + 1

    sheet_degree: Dict[str, int] = {}
    for sid, cset in sheet_to_codes.items():
        sheet_degree[sid] = sum(degree_by_code.get(c, 0) for c in cset)

    # Check if explicit part-level targeting applies vs whole-product assembly request
    req_n = norm_vn(request_text or "")
    mentions_assembly_whole = any(k in req_n for k in ("toan bo", "tat ca", "khung sat", "cum ", "lap ghep", "tong the"))

    # UI default focus must NOT downgrade an overall multi-sheet product drawing to single-sheet scope unless
    # there are many sheets (>= 4) AND the selected sheet is explicitly a non-assembly sub-part sheet.
    sheet_name_by_id = {str(s.get("id")): norm_vn(str(s.get("name") or "")) for s in sheet_list if s.get("id")}
    focus_has_assembly = any(
        any(h in sheet_name_by_id.get(str(rid), "") for h in _ASSEMBLY_HINTS)
        or sheet_degree.get(str(rid), 0) >= 2
        for rid in (root_target_ids or [])
    )
    if explicit_ui_focus and not seeds and not mentions_assembly_whole and len(all_ids) >= 4 and not focus_has_assembly:
        allowed = set(str(x) for x in (root_target_ids or [])) | set(rels)
        return {
            "mode": "part_scoped",
            "allowed_sheet_ids": allowed,
            "seed_part_codes": {c for sid in allowed for c in sheet_to_codes.get(sid, set())},
            "sheet_degree": sheet_degree,
        }

    if seeds and not mentions_assembly_whole and len(seeds) + len(rels) < len(all_ids) * 0.55:
        # User named a specific sub-part (and it does not span majority of sheets):
        # keep seed sheets + transitive upward parent assemblies & top-level product overview sheets
        allowed = set(seeds) | set(rels)
        seed_codes = {c for sid in seeds for c in sheet_to_codes.get(sid, set())}
        if not nodes or not allowed:
            return {
                "mode": "global_assembly",
                "allowed_sheet_ids": set(all_ids),
                "seed_part_codes": seed_codes,
                "sheet_degree": sheet_degree,
            }
        # Transitive upward BFS: follow child (source) -> parent assembly (target) edges
        ancestor_codes: Set[str] = set(seed_codes)
        queue = list(seed_codes)
        while queue:
            cur = queue.pop(0)
            for e in edges:
                src, dst = str(e.get("source") or ""), str(e.get("target") or "")
                if src == cur and dst and dst not in ancestor_codes:
                    ancestor_codes.add(dst)
                    queue.append(dst)
        bom_asm_sheets: Set[str] = set()
        for n in nodes:
            nc = str(n.get("code") or "")
            if nc in ancestor_codes:
                for sid in n.get("detail_sheets") or []:
                    if sid:
                        allowed.add(str(sid))
                for occ in n.get("bom_occurrences") or []:
                    for bsid in occ.get("sheet_ids") or []:
                        if bsid:
                            allowed.add(str(bsid))
                            bom_asm_sheets.add(str(bsid))

        # Walk assembly_structure (covers top-level BOM assemblies with owner_code=None that lack part_graph edges)
        assemblies_list = ((graph_data or {}).get("assembly_structure") or {}).get("assemblies") or []
        asm_by_id = {str(a.get("id")): a for a in assemblies_list if a.get("id")}
        pkg_seed = any(
            any(k in sheet_name_by_id.get(sid, "") for k in ("dong goi", "carton"))
            for sid in seeds
        )
        matched_asm_ids: Set[str] = set()
        for a in assemblies_list:
            if not pkg_seed and a.get("domain") == "packaging":
                continue
            mem_codes = {str(m.get("part_code") or "") for m in (a.get("members") or [])}
            own = str(a.get("owner_code") or "")
            if (mem_codes & ancestor_codes) or (own and own in ancestor_codes):
                aid = str(a.get("id") or "")
                if aid:
                    matched_asm_ids.add(aid)
        aq = list(matched_asm_ids)
        seen_aq = set()
        while aq:
            aid = aq.pop(0)
            if aid in seen_aq or aid not in asm_by_id:
                continue
            seen_aq.add(aid)
            a_obj = asm_by_id[aid]
            for sid in a_obj.get("scope_ids") or []:
                if sid:
                    allowed.add(str(sid))
                    bom_asm_sheets.add(str(sid))
            own = str(a_obj.get("owner_code") or "")
            if own:
                ancestor_codes.add(own)
            for pid in a_obj.get("parent_ids") or []:
                if str(pid) not in seen_aq:
                    aq.append(str(pid))

        if bom_asm_sheets:
            allowed.update(expand_assembly_continuation_sheet_ids(sheet_list, bom_asm_sheets, graph_data=graph_data))

        # Include overview / top-product / BOM sheets (including ungraphed final-assembly sheets matching product code or assembly keywords)
        if len(ancestor_codes) > len(seed_codes) or bom_asm_sheets or any(e.get("source") in seed_codes or e.get("target") in seed_codes for e in edges):
            top_tuple_tokens: Set[str] = set()
            for s in sheet_list:
                if str(s.get("id") or "") in allowed:
                    for m_t in re.findall(r"\b(\d{3,4})\s*[x×*]\s*(\d{3,4})\b", str(s.get("name") or "")):
                        top_tuple_tokens.update(m_t)
            for s in sheet_list:
                sid = str(s.get("id") or "")
                sn = norm_vn(str(s.get("name") or ""))
                scodes_raw = set(sheet_to_codes.get(sid, set()))
                scodes_n = {norm_vn(str(c)) for c in (s.get("source_codes") or [])}
                is_linked_asm = bool(scodes_raw & ancestor_codes)
                is_ungraphed_top = (not scodes_raw) and (
                    any(h in sn for h in _ASSEMBLY_HINTS)
                    or (top_tuple_tokens and any(tok in sn for tok in top_tuple_tokens) and any(k in sn for k in ("khung", "chan", "mat", "bom", "tong", "cum", "base")))
                )
                if (
                    is_linked_asm
                    or is_ungraphed_top
                    or sid in set(rels)
                    or any(norm_vn(ac) in scodes_n for ac in ancestor_codes if ac)
                ):
                    allowed.add(sid)
        return {
            "mode": "part_scoped",
            "allowed_sheet_ids": allowed,
            "seed_part_codes": seed_codes,
            "sheet_degree": sheet_degree,
        }

    return {
        "mode": "global_assembly",
        "allowed_sheet_ids": set(all_ids),
        "seed_part_codes": {c for sid in (seeds or all_ids) for c in sheet_to_codes.get(sid, set())},
        "sheet_degree": sheet_degree,
    }


def _part_specs(rec: Dict[str, Any]) -> List[Tuple[Tuple[float, float], float]]:
    """Quy cách chi tiết ghi trên tờ ("sắt tấm 3x25x481.5mm") mà chiều dài có kích thước thật trên chính tờ đó:
    ((tiết diện a, b), dài)."""
    vals = [float(d.get("measurement") or 0.0) for d in rec.get("dims") or [] if not d.get("is_circular")]
    out: List[Tuple[Tuple[float, float], float]] = []
    for t in rec.get("texts") or []:
        for m in re.finditer(r"(?<![\d.])\d+(?:[.,]\d+)?(?:\s*[x×*]\s*\d+(?:[.,]\d+)?){2,3}(?![\d])", str(t.get("plain") or ""), re.I):
            nums = [float(v.replace(",", ".")) for v in re.findall(r"\d+(?:[.,]\d+)?", m.group(0))]
            ln, sec = nums[-1], tuple(sorted(nums[-3:-1]))
            if ln >= 60.0 and ln > 3.0 * sec[1] and any(abs(v - ln) <= 0.3 for v in vals) and (sec, ln) not in out:
                out.append((sec, ln))  # type: ignore[arg-type]
    return out


def _derive_fitted_part_rules(rules: List[Dict[str, Any]], ring_diams: List[Tuple[float, float]],
                              sheet_records: List[Dict[str, Any]]) -> List[Tuple[float, float, str]]:
    """Đổi đường kính vành thì các bộ phận lắp vừa trong / ngoài vành phải đổi theo, dù chúng nằm ở tờ khác và người dùng không
    nêu: giằng 983 lọt trong vành 988; hai thanh nửa 481.5 tựa vào thanh dài cùng tiết diện 3x25 (988 = 2x481.5 + 25); vòng
    nhôm 1067 ôm ngoài vành 1048."""
    out: List[Tuple[float, float, str]] = []
    if not ring_diams:
        return out

    def known(v: float) -> bool:
        return any(abs(float(r["old"]) - v) <= 0.35 for r in rules) or any(abs(o - v) <= 0.35 for o, _n, _r in out)

    has_ring = any(abs(2.0 * float(cr) - o) <= 4.0 for rec in sheet_records for _, _, cr, _ in rec.get("curves") or [] for o, _n in ring_diams)
    if not has_ring:
        return out
    specs = [(rec, s) for rec in sheet_records for s in _part_specs(rec)]
    # Thanh giằng bắc qua vành: ngắn hơn đường kính gần nhất vài mm
    for rec, (_sec, ln) in specs:
        if known(ln) or not any(k in str(rec.get("name_norm") or "") for k in ("giang", "thanh", "brace", "strut", "xuong", "nan")):
            continue
        near = [(o - ln, n - o) for o, n in ring_diams if 0.5 <= o - ln <= 20.0]
        if near:
            out.append((ln, ln + min(near)[1], "crossbar_full"))
    # Hai thanh nửa tựa hai bên một thanh dài CÙNG TIẾT DIỆN: 2 x nửa + bề rộng thanh = thanh dài
    moves = [(float(r["old"]), float(r["new"])) for r in rules] + [(o, n) for o, n, _r in out]
    fulls = [(sec, ln, n - o) for _rec, (sec, ln) in specs for o, n in moves if abs(o - ln) <= 0.35 and abs(n - o) > 0.01]
    for _rec, (sec, ln) in specs:
        if known(ln):
            continue
        for f_sec, f_len, f_delta in fulls:
            w = next((v for v in sorted(sec, reverse=True) if f_sec == sec and -0.5 <= f_len - 2.0 * ln - v <= 1.5), None)
            if w is None:
                continue
            dw = next((float(r["new"]) - float(r["old"]) for r in rules
                       if r.get("role") in ("thickness", "width") and abs(float(r["old"]) - w) <= 0.05), 0.0)
            out.append((ln, ln + (f_delta - dw) * 0.5, "crossbar_half"))
            break
    # Vòng ôm ngoài: vành ngoài cùng nhìn thấy ở hình lắp (1048) rồi tới vòng trên tờ riêng cách nó không quá 20 mm đường kính
    seen_out: List[Tuple[float, float]] = list(ring_diams)
    for rec in sheet_records:
        radii = [float(cr) for _, _, cr, _ in rec.get("curves") or [] if float(cr) >= 80.0]
        for o, n in ring_diams:
            if not any(abs(2.0 * r - o) <= 1.0 for r in radii):
                continue
            for r in radii:
                if 1.5 <= 2.0 * r - o <= 60.0:
                    seen_out.append((2.0 * r, 2.0 * r + n - o))
    top, top_new = max(seen_out)
    for rec in sheet_records:
        radii = [float(cr) for _, _, cr, _ in rec.get("curves") or []]
        if any(abs(2.0 * r - o) <= 1.0 for r in radii for o, _n in ring_diams):
            continue
        dias = sorted({round(float(d["measurement"]), 2) for d in rec.get("dims") or []
                       if d.get("is_circular") and any(abs(2.0 * r - float(d["measurement"])) <= 1.0 for r in radii)})
        for mv in dias:
            if 0.5 < mv - top <= 20.0 and not known(mv):
                out.append((mv, mv + top_new - top, "concentric_companion"))
    return out


def derive_coupled_dimension_rules(
    base_transitions: List[Dict[str, Any]],
    sheet_records: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Derive general geometric coupling rules (circular, rectangular, brace, sub-height) from DXF evidence."""
    span_tr = next((t for t in base_transitions if t["role"] in ("length", "diameter") and t["old"] >= 80.0), None)
    if not span_tr:
        span_cands = [t for t in base_transitions if t["old"] >= 200.0 and t["role"] != "height"]
        span_tr = max(span_cands, key=lambda x: x["old"]) if span_cands else None

    thick_tr = next((t for t in base_transitions if t["role"] in ("thickness", "width") and t["old"] < 120.0), None)
    if not thick_tr:
        small_cands = [t for t in base_transitions if t["old"] <= 80.0 and abs(t["delta"]) <= 35.0 and t is not span_tr]
        thick_tr = small_cands[0] if small_cands else None

    height_tr = next((t for t in base_transitions if t["role"] == "height"), None)
    derived_rules: List[Dict[str, Any]] = []

    def _add_rule(old_v: float, new_v: float, role: str) -> None:
        if abs(old_v - new_v) < 1e-4 or old_v <= 0.1 or new_v <= 0.1:
            return
        if not any(abs(r["old"] - old_v) <= 0.35 and r["role"] == role for r in derived_rules):
            derived_rules.append({"old": round(old_v, 2), "new": round(new_v, 2), "delta": round(new_v - old_v, 3), "role": role})

    if span_tr and thick_tr:
        id_old, id_new = span_tr["old"], span_tr["new"]
        t_old, t_new = thick_tr["old"], thick_tr["new"]
        d_id = span_tr["delta"]
        od_old = round(id_old + 2.0 * t_old, 2)
        od_new = round(id_new + 2.0 * t_new, 2)
        d_od = od_new - od_old

        # 1) Circular concentric outer ring coupling (OD = ID + 2*t)
        has_circular_od = any(
            (d.get("is_circular") or len(rec.get("curves", [])) > 0) and abs(d["measurement"] - od_old) <= 1.5
            for rec in sheet_records
            for d in rec.get("dims", [])
        )
        if has_circular_od:
            _add_rule(od_old, od_new, "outer_diameter")
            _add_rule(od_old * 0.5, od_new * 0.5, "outer_radius")
            seen_comp = {round(od_old, 2), round(id_old, 2)}
            for rec in sheet_records:
                is_ring_sheet = len(rec.get("curves", [])) > 0 or any(k in rec.get("name_norm", "") for k in ("vong", "cum", "khung", "vien", "ring"))
                if not is_ring_sheet:
                    continue
                for d in rec.get("dims", []):
                    mv = round(d["measurement"], 2)
                    if (d.get("is_circular") or len(rec.get("curves", [])) > 0) and (od_old + 2.0 <= mv <= od_old + 55.0) and mv not in seen_comp:
                        seen_comp.add(mv)
                        _add_rule(mv, mv + d_od, "concentric_companion")

        # 2) Rectangular inner clear span coupling (W_in = W_out - 2*t) when user edited outer width
        in_old = round(id_old - 2.0 * t_old, 2)
        in_new = round(id_new - 2.0 * t_new, 2)
        if in_old > 40.0 and any(not d.get("is_circular") and abs(d["measurement"] - in_old) <= 1.2 for rec in sheet_records for d in rec.get("dims", [])):
            _add_rule(in_old, in_new, "inner_span")

        # 3) Symmetric centered split half-span (ID - t) / 2
        half_old = round((id_old - t_old) * 0.5, 2)
        half_new = round((id_new - t_new) * 0.5, 2)
        has_half = any(abs(d["measurement"] - half_old) <= 1.0 for rec in sheet_records for d in rec.get("dims", [])) or any(
            abs(d["measurement"] - 2.0 * half_old) <= 1.0 for rec in sheet_records for d in rec.get("dims", [])
        )
        if has_half:
            _add_rule(half_old, half_new, "half_span")
            _add_rule(2.0 * half_old, 2.0 * half_new, "double_half_span")

        # 4) Internal linear braces / slats spanning ID or ID/2
        for rec in sheet_records:
            if any(k in rec.get("name_norm", "") for k in ("giang", "thanh", "brace", "strut", "xuong", "nan")) and len(rec.get("curves", [])) == 0:
                cand_lens = [d["measurement"] for d in rec.get("dims", []) if d.get("orientation") == "Horizontal" and not d.get("is_circular")]
                if cand_lens:
                    max_l = round(max(cand_lens), 2)
                    if id_old - 20.0 <= max_l < id_old - 0.5:
                        _add_rule(max_l, max_l + d_id, "crossbar_full")
                    elif (id_old * 0.5) - 20.0 <= max_l <= (id_old * 0.5) + 5.0 and abs(max_l - half_old) > 1.5:
                        _add_rule(max_l, max_l + d_id * 0.5, "crossbar_half")
    elif span_tr:
        # Pure span/diameter change (no thickness edit): check circular companions, centered half-span or structural braces
        id_old, id_new, d_id = span_tr["old"], span_tr["new"], span_tr["delta"]
        has_ring_hit = span_tr.get("role") == "diameter" or any(
            (d.get("is_circular") or any(abs(2.0 * cr - id_old) <= 4.0 for _, _, cr, _ in rec.get("curves", [])))
            and abs(d["measurement"] - id_old) <= 1.5
            for rec in sheet_records
            for d in rec.get("dims", [])
        )
        if has_ring_hit:
            seen_comp = {round(id_old, 2)}
            for rec in sheet_records:
                rec_curves = rec.get("curves", [])
                if not any(abs(2.0 * cr - id_old) <= 4.0 for _, _, cr, _ in rec_curves):
                    continue
                for d in rec.get("dims", []):
                    mv = round(float(d["measurement"]), 2)
                    if (
                        mv >= 80.0
                        and mv not in seen_comp
                        and abs(mv - id_old) <= 60.0
                        and abs(mv - id_old) >= 1.5
                        and (d.get("is_circular") or any(abs(2.0 * cr - mv) <= 4.0 for _, _, cr, _ in rec_curves))
                    ):
                        seen_comp.add(mv)
                        _add_rule(mv, mv + d_id, "concentric_companion")
        half_pure = round(id_old * 0.5, 2)
        if any(_is_geometric_half(rec.get("dims", []), half_pure, id_old) for rec in sheet_records):
            _add_rule(half_pure, id_new * 0.5, "half_span")
        for rec in sheet_records:
            if any(k in rec.get("name_norm", "") for k in ("giang", "thanh", "brace", "strut", "xuong")) and len(rec.get("curves", [])) == 0:
                cand_lens = [d["measurement"] for d in rec.get("dims", []) if d.get("orientation") == "Horizontal" and not d.get("is_circular")]
                if cand_lens:
                    max_l = round(max(cand_lens), 2)
                    if id_old - 20.0 <= max_l < id_old - 0.5:
                        _add_rule(max_l, max_l + d_id, "crossbar_full")

    # 4b) Vành vẽ dạng cung quạt chỉ ghi BÁN KÍNH (Vòng la R519 của vành D1038): đường kính nào của vành đổi thì bán kính
    # tương ứng đổi theo, kể cả khi yêu cầu chỉ nêu đường kính ngoài hoặc không sửa độ dày.
    ring_diams = [(float(r["old"]), float(r["new"])) for r in list(base_transitions) + list(derived_rules)
                  if r.get("role") in ("diameter", "length", "outer_diameter", "concentric_companion", "inner_span")
                  and float(r["old"]) >= 160.0]
    for d_old, d_new in ring_diams:
        r_old = d_old * 0.5
        if any(
            d.get("orientation") == "Radial" and abs(float(d["measurement"]) - r_old) <= 0.5
            and any(abs(float(cr) - r_old) <= 0.5 for _, _, cr, _ in rec.get("curves", []))
            for rec in sheet_records for d in rec.get("dims", [])
        ):
            _add_rule(r_old, d_new * 0.5, "outer_radius")

    # 4c) Bộ phận lắp vào vành trên các tờ RIÊNG: thanh bắc qua vành, hai thanh nửa, vòng ôm ngoài
    for old_v, new_v, role in _derive_fitted_part_rules(list(base_transitions) + list(derived_rules), ring_diams, sheet_records):
        _add_rule(old_v, new_v, role)

    if height_tr and float(height_tr.get("old") or 0.0) >= 40.0:
        h_old, d_h = height_tr["old"], height_tr["delta"]
        seen_sub_h = {round(h_old, 2)}
        for rec in sheet_records:
            # Allow sub-height cascade on upright/member sheets or any linear part carrying a just-under-total vertical height
            has_vertical_struct = any(k in rec.get("name_norm", "") for k in ("chan", "tru", "leg", "tam", "khung", "frame")) or len(rec.get("curves", [])) == 0
            if not has_vertical_struct:
                continue
            # Chiều cao CON thật sự: nằm trong nhịp của kích thước chiều cao tổng trên CÙNG tờ và chung mép trên/dưới với
            # nó. Kích thước đứng cùng cỡ ở hình chiếu khác (bề rộng hộp 27/32 khi đổi cao 52) không phải chiều cao con.
            total_spans = []
            for dt in rec.get("dims", []):
                if dt.get("is_circular") or dt.get("orientation") != "Vertical" or abs(float(dt["measurement"]) - h_old) > 0.8:
                    continue
                try:
                    total_spans.append((min(dt["p1"][1], dt["p2"][1]), max(dt["p1"][1], dt["p2"][1])))
                except Exception:
                    continue
            if not total_spans:
                continue

            def _nested_sub(d: Dict[str, Any]) -> bool:
                try:
                    s0, s1 = min(d["p1"][1], d["p2"][1]), max(d["p1"][1], d["p2"][1])
                except Exception:
                    return False
                return any(t0 - 0.5 <= s0 and s1 <= t1 + 0.5 and (abs(s0 - t0) <= 0.5 or abs(s1 - t1) <= 0.5)
                           for t0, t1 in total_spans)

            cand_hs = [
                d["measurement"]
                for d in rec.get("dims", [])
                if not d.get("is_circular") and d.get("orientation") == "Vertical"
                and (max(15.0, h_old - 30.0) <= d["measurement"] < h_old - 0.5) and _nested_sub(d)
            ]
            for ch in cand_hs:
                r_ch = round(ch, 2)
                if r_ch not in seen_sub_h:
                    seen_sub_h.add(r_ch)
                    _add_rule(r_ch, r_ch + d_h, "sub_height")
                    for rec2 in sheet_records:
                        for d2 in rec2.get("dims", []):
                            m2 = round(d2["measurement"], 2)
                            if abs(m2 - 2.0 * r_ch) <= 1.2:
                                _add_rule(m2, m2 + 2.0 * d_h, "double_sub_height")

    # 5) Multi-level Parent-Stack Coupling (e.g., Ct2 225->230 => C1/C3/C6 247->252 => Top Product 250->255)
    # Collect known plate/member thicknesses across active dims & BOM/sheet descriptions
    known_plate_thicks: Set[float] = set()
    for rec in sheet_records:
        for d in rec.get("dims", []):
            mv = float(d.get("measurement") or 0.0)
            if 1.0 <= mv <= 15.0 and not d.get("is_circular"):
                known_plate_thicks.add(round(mv, 1))
        for txt_item in [rec.get("name_norm", "")] + [norm_vn(str(t.get("plain") or "")) for t in rec.get("texts", [])]:
            for m_th in re.finditer(r"\b(\d+(?:\.\d+)?)\s*[x×*]\s*\d+(?:\.\d+)?\s*[x×*]\s*\d+", txt_item):
                try:
                    tv = float(m_th.group(1))
                    if 1.0 <= tv <= 15.0:
                        known_plate_thicks.add(round(tv, 1))
                except Exception:
                    pass

    all_active_rules = list(base_transitions) + derived_rules
    existing_olds = {round(float(r["old"]), 1) for r in all_active_rules}

    # Pass 5a: Direct collinear same-sheet enclosure (parent dim spans >=85% of child dim on the same axis)
    for rec in sheet_records:
        s_dims = rec.get("dims", [])
        for r in list(all_active_rules):
            if float(r["old"]) < 30.0 or abs(float(r["delta"])) < 0.5:
                continue
            for dc in s_dims:
                if dc.get("is_circular") or dc.get("orientation") not in ("Horizontal", "Vertical"):
                    continue
                if abs(float(dc["measurement"]) - float(r["old"])) > 0.8:
                    continue
                ax_e = 0 if dc["orientation"] == "Horizontal" else 1
                c0, c1 = min(dc["p1"][ax_e], dc["p2"][ax_e]), max(dc["p1"][ax_e], dc["p2"][ax_e])
                span_c = max(1e-3, c1 - c0)
                for dp in s_dims:
                    if dp is dc or dp.get("is_circular") or dp.get("orientation") != dc["orientation"]:
                        continue
                    pm = float(dp["measurement"])
                    diff_pc = pm - float(dc["measurement"])
                    if not (1.0 <= diff_pc <= 60.0) or round(pm, 1) in existing_olds:
                        continue
                    p0, p1 = min(dp["p1"][ax_e], dp["p2"][ax_e]), max(dp["p1"][ax_e], dp["p2"][ax_e])
                    ov = min(c1, p1) - max(c0, p0)
                    if ov >= 0.85 * span_c:
                        _add_rule(pm, pm + float(r["delta"]), "parent_stack")
                        existing_olds.add(round(pm, 1))

    # Pass 5b: Upward ancestor plate-thickness stack across assembly sheets (up to 2 hops)
    for _ in range(2):
        added_hop = False
        cur_rules = list(base_transitions) + derived_rules
        for r in cur_rules:
            r_old = float(r["old"])
            r_delta = float(r["delta"])
            if r_old < 60.0 or abs(r_delta) < 0.5 or r.get("role") in ("thickness", "outer_radius"):
                continue
            # Identify companion envelope numbers from sheets that hold r_old (e.g. '247x500x710' -> {500, 710})
            child_companions: Set[float] = set()
            child_sids: Set[str] = set()
            for rec in sheet_records:
                rec_sid = str((rec.get("sheet") or {}).get("id") or "")
                child_txt_blob = rec.get("name_norm", "") + " " + " ".join(
                    norm_vn(str(t.get("plain") or "")) for t in rec.get("texts", [])
                )
                has_r_dim = any(abs(float(d["measurement"]) - r_old) <= 0.8 for d in rec.get("dims", []))
                has_r_txt = bool(re.search(rf"(?<![0-9.]){int(round(r_old))}(?![0-9.])", child_txt_blob))
                if not (has_r_dim or has_r_txt):
                    continue
                child_sids.add(rec_sid)
                for m_num in re.findall(r"(?<![0-9.])(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)(?![0-9.])", child_txt_blob):
                    for tok_m in m_num:
                        fv = float(tok_m)
                        if fv >= 100.0 and abs(fv - r_old) > 2.0:
                            child_companions.add(round(fv, 1))

            child_base_names = {
                norm_vn(re.sub(r"\([^)]*\)", " ", str((rec.get("sheet") or {}).get("name") or "")))
                for rec in sheet_records
                if str((rec.get("sheet") or {}).get("id") or "") in child_sids
            }
            for rec_top in sheet_records:
                top_sid = str((rec_top.get("sheet") or {}).get("id") or "")
                if top_sid in child_sids:
                    continue
                top_base = norm_vn(re.sub(r"\([^)]*\)", " ", str((rec_top.get("sheet") or {}).get("name") or "")))
                if top_base and top_base in child_base_names:
                    continue
                is_asm_top = any(
                    k in rec_top.get("name_norm", "")
                    for k in ("khung", "cum", "tong", "chan tang", "steel", "assembly", "base", "ban")
                )
                if not is_asm_top:
                    continue
                top_txt_blob = rec_top.get("name_norm", "") + " " + " ".join(norm_vn(str(t.get("plain") or "")) for t in rec_top.get("texts", []))
                # Extract candidate overall top values (from dims + AxBxC tuples)
                top_dim_vals = {round(float(d["measurement"]), 1) for d in rec_top.get("dims", []) if not d.get("is_circular")}
                top_cands: List[float] = [float(d["measurement"]) for d in rec_top.get("dims", []) if not d.get("is_circular")]
                for m_tup in re.finditer(r"(?<![0-9.])(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)(?![0-9.])", top_txt_blob):
                    top_cands.extend(float(m_tup.group(i)) for i in (1, 2, 3))
                # Share companion overall envelope axes (e.g. 500 & 710) or match known assembly plate thickness (e.g. 3mm)
                shares_companion = bool(child_companions) and sum(
                    1 for cc in child_companions if any(abs(tc - cc) <= 2.0 for tc in top_cands)
                ) >= min(2, len(child_companions))
                if not shares_companion:
                    continue
                for v_top in top_cands:
                    if not top_dim_vals and any(abs(v_top - cc) <= 1.5 for cc in child_companions):
                        continue
                    # Reject v_top if on any sheet holding both r_old and v_top as dimensions they are strictly disjoint/orthogonal
                    is_orthogonal_axis = False
                    for rec_chk in sheet_records:
                        r_ds = [d for d in rec_chk.get("dims", []) if not d.get("is_circular") and d.get("orientation") in ("Horizontal", "Vertical") and abs(float(d["measurement"]) - r_old) <= 0.8]
                        v_ds = [d for d in rec_chk.get("dims", []) if not d.get("is_circular") and d.get("orientation") in ("Horizontal", "Vertical") and abs(float(d["measurement"]) - v_top) <= 0.8]
                        if r_ds and v_ds:
                            has_collinear_overlap = False
                            for rd in r_ds:
                                ax_r = 0 if rd["orientation"] == "Horizontal" else 1
                                r0, r1 = min(rd["p1"][ax_r], rd["p2"][ax_r]), max(rd["p1"][ax_r], rd["p2"][ax_r])
                                for vd in v_ds:
                                    if vd["orientation"] != rd["orientation"]:
                                        continue
                                    v0, v1 = min(vd["p1"][ax_r], vd["p2"][ax_r]), max(vd["p1"][ax_r], vd["p2"][ax_r])
                                    if min(r1, v1) - max(r0, v0) >= 0.5 * max(1.0, r1 - r0):
                                        has_collinear_overlap = True
                                        break
                                if has_collinear_overlap:
                                    break
                            if not has_collinear_overlap:
                                is_orthogonal_axis = True
                                break
                    if is_orthogonal_axis:
                        continue
                    diff_top = round(v_top - r_old, 1)
                    if 1.0 <= diff_top <= 8.0 or (1.0 <= diff_top <= 12.0 and (not known_plate_thicks or diff_top in known_plate_thicks)):
                        if round(v_top, 1) not in existing_olds:
                            _add_rule(v_top, v_top + r_delta, "parent_stack")
                            existing_olds.add(round(v_top, 1))
                            added_hop = True
        if not added_hop:
            break

    # Pass 5c: Downward structural span cascade through wall-span-wall [w, S, w] & split [A, w, A] chains (up to 2 hops)
    for _ in range(2):
        added_down = False
        cur_rules = list(base_transitions) + derived_rules
        for r in cur_rules:
            r_old = float(r["old"])
            r_delta = float(r["delta"])
            if r_old < 150.0 or abs(r_delta) < 0.5 or r.get("role") in ("thickness", "outer_radius"):
                continue
            for rec in sheet_records:
                rec_sid = str((rec.get("sheet") or {}).get("id") or "")
                s_dims = rec.get("dims", [])
                for dp in s_dims:
                    if dp.get("is_circular") or dp.get("orientation") not in ("Horizontal", "Vertical"):
                        continue
                    if abs(float(dp["measurement"]) - r_old) > 0.8:
                        continue
                    ax_c = 0 if dp["orientation"] == "Horizontal" else 1
                    p0_c = min(dp["p1"][ax_c], dp["p2"][ax_c])
                    p1_c = max(dp["p1"][ax_c], dp["p2"][ax_c])
                    cand_pairs = []
                    chain = _collinear_chain_segments(dp, s_dims)
                    if chain and len(chain) == 3:
                        m0 = float(chain[0]["measurement"])
                        m1 = float(chain[1]["measurement"])
                        m2 = float(chain[2]["measurement"])
                        if abs(m0 - m2) <= 2.5:
                            if 3.0 <= m0 <= 55.0 and m1 >= max(100.0, 2.5 * m0):
                                cand_pairs.append((m1, r_delta))
                            elif 3.0 <= m1 <= 55.0 and m0 >= max(100.0, 2.5 * m1):
                                cand_pairs.append((m0, r_delta * 0.5))
                    else:
                        # Also detect centered enclosed child span with implicit equal outer bar margins (e.g. 441 inside 495 = 27 + 441 + 27)
                        ortho_c = 1 - ax_c
                        dp_omid = (dp["p1"][ortho_c] + dp["p2"][ortho_c]) * 0.5
                        for dc in s_dims:
                            if dc is dp or dc.get("is_circular") or dc.get("orientation") != dp["orientation"]:
                                continue
                            dc_omid = (dc["p1"][ortho_c] + dc["p2"][ortho_c]) * 0.5
                            if abs(dc_omid - dp_omid) > max(40.0, float(dp["measurement"]) * 0.15):
                                continue
                            c0 = min(dc["p1"][ax_c], dc["p2"][ax_c])
                            c1 = max(dc["p1"][ax_c], dc["p2"][ax_c])
                            m_left, m_right = c0 - p0_c, p1_c - c1
                            cm_val = float(dc["measurement"])
                            if (
                                3.0 <= m_left <= 55.0
                                and 3.0 <= m_right <= 55.0
                                and abs(m_left - m_right) <= 2.5
                                and cm_val >= max(100.0, 2.5 * m_left)
                            ):
                                cand_pairs.append((cm_val, r_delta))
                    for old_c, d_c in cand_pairs:
                        if round(old_c, 1) in existing_olds or abs(d_c) < 0.25:
                            continue
                        # Verify child span exists on another sheet in active set (prevents internal-only spacing splits)
                        pat_c = re.compile(rf"(?<![0-9.]){re.escape(fmt_num(old_c))}(?![0-9.])")
                        has_other_holder = False
                        for rec2 in sheet_records:
                            sid2 = str((rec2.get("sheet") or {}).get("id") or "")
                            if sid2 == rec_sid:
                                continue
                            if any(not d2.get("is_circular") and abs(float(d2["measurement"]) - old_c) <= 0.8 for d2 in rec2.get("dims", [])):
                                has_other_holder = True
                                break
                            blob2 = rec2.get("name_norm", "") + " " + " ".join(norm_vn(str(t.get("plain") or "")) for t in rec2.get("texts", []))
                            if pat_c.search(blob2):
                                has_other_holder = True
                                break
                        if has_other_holder:
                            _add_rule(old_c, old_c + d_c, r.get("role") or "parent_stack")
                            existing_olds.add(round(old_c, 1))
                            added_down = True
        if not added_down:
            break

    return derived_rules, span_tr, thick_tr, height_tr


def derive_coassembled_pitch_span_rules(
    all_rules: List[Dict[str, Any]],
    active_records: List[Dict[str, Any]],
    candidate_records: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Set[str]]:
    """Derive span rules for co-assembled parts sharing identical multi-hole pitch patterns (e.g. 157.52 x 2)."""
    if not all_rules or not active_records or not candidate_records:
        return [], set()

    def _sheet_pitch_signatures(rec: Dict[str, Any]) -> List[Tuple[float, Tuple[float, ...], float]]:
        sigs: List[Tuple[float, Tuple[float, ...], float]] = []
        dims = rec.get("dims") or []
        for orient in ("Horizontal", "Vertical"):
            axis_dims = [d for d in dims if not d.get("is_circular") and d.get("orientation") == orient and float(d.get("measurement") or 0) > 1.0]
            if len(axis_dims) < 3:
                continue
            spans = sorted({round(float(d["measurement"]), 2) for d in axis_dims if float(d["measurement"]) >= 120.0}, reverse=True)
            for tot in spans[:3]:
                parent_d = max((d for d in axis_dims if abs(float(d["measurement"]) - tot) <= 0.6), key=lambda x: float(x["measurement"]), default=None)
                if not parent_d:
                    continue
                ax_p = 0 if orient == "Horizontal" else 1
                p_lo = min(parent_d["p1"][ax_p], parent_d["p2"][ax_p])
                p_hi = max(parent_d["p1"][ax_p], parent_d["p2"][ax_p])
                chain = _collinear_chain_segments(parent_d, axis_dims)
                if len(chain) >= 3:
                    inner = tuple(sorted(round(float(c["measurement"]), 1) for c in chain if float(c["measurement"]) >= 45.0))
                    if len(inner) >= 2 and sum(inner) >= tot * 0.45:
                        sigs.append((tot, inner, sum(inner)))
                # Also collect repeating equal sub-pitches inside [p_lo, p_hi] in case another chain runs parallel
                in_band = [
                    d for d in axis_dims
                    if d is not parent_d
                    and 45.0 <= float(d["measurement"]) <= tot - 15.0
                    and min(d["p1"][ax_p], d["p2"][ax_p]) >= p_lo - 6.0
                    and max(d["p1"][ax_p], d["p2"][ax_p]) <= p_hi + 6.0
                ]
                freq_b: Dict[float, List[Dict[str, Any]]] = {}
                for sd in in_band:
                    mv = round(float(sd["measurement"]), 1)
                    k_hit = next((k for k in freq_b if abs(k - mv) <= 0.6), None)
                    if k_hit is not None:
                        freq_b[k_hit].append(sd)
                    else:
                        freq_b[mv] = [sd]
                for p_val, grp in freq_b.items():
                    if len(grp) >= 2 and tot * 0.45 <= len(grp) * p_val <= tot - 5.0:
                        sigs.append((tot, tuple([p_val] * len(grp)), len(grp) * p_val))
        return sigs

    active_sigs: List[Tuple[float, Tuple[float, ...], Dict[str, Any]]] = []
    for rec in active_records:
        for tot, inner, _ in _sheet_pitch_signatures(rec):
            for r in all_rules:
                if float(r["old"]) >= 120.0 and abs(float(r["delta"])) >= 0.5 and abs(tot - float(r["old"])) <= 1.2:
                    active_sigs.append((tot, inner, r))

    if not active_sigs:
        return [], set()

    new_rules: List[Dict[str, Any]] = []
    matched_sids: Set[str] = set()
    existing_olds = {round(float(r["old"]), 1) for r in all_rules}
    for cand in candidate_records:
        csid = str((cand.get("sheet") or {}).get("id") or "")
        if not csid:
            continue
        for c_tot, c_inner, _ in _sheet_pitch_signatures(cand):
            for a_tot, a_inner, rule_a in active_sigs:
                if len(c_inner) == len(a_inner) and all(abs(x - y) <= 0.8 for x, y in zip(c_inner, a_inner)) and abs(a_tot - c_tot) <= 60.0:
                    matched_sids.add(csid)
                    if round(c_tot, 1) not in existing_olds:
                        d_val = float(rule_a["delta"])
                        new_rules.append({"old": round(c_tot, 2), "new": round(c_tot + d_val, 2), "delta": round(d_val, 3), "role": "parent_stack"})
                        existing_olds.add(round(c_tot, 1))
    return new_rules, matched_sids


def infer_uniform_pitch_families(
    sheet_records: List[Dict[str, Any]],
    all_rules: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Derive equal hole-pitch transitions mathematically from repeating hole arrays without hardcoded values.

    For example, a full bar of length L_old -> L_new with outer hole margin e and N equal pitches p_old
    satisfying L_old ≈ 2*e + N*p_old (or parent frame with N equal pitches spanning the modified width)
    yields p_new = (L_new - 2*e) / N cleanly.
    """
    rule_by_old: List[Dict[str, Any]] = [r for r in all_rules if abs(r.get("delta", 0.0)) > 0.5 and r.get("old", 0.0) >= 120.0]
    pitch_rules: List[Dict[str, Any]] = []
    seen_p = set()

    for rec in sheet_records:
        dims = rec.get("dims", [])
        if len(dims) < 4:
            continue
        for orient in ("Horizontal", "Vertical"):
            axis_dims = [d for d in dims if not d.get("is_circular") and d.get("orientation") == orient]
            if len(axis_dims) < 4:
                continue
            # Group repeating equal measurements (N >= 2)
            freq: Dict[float, List[Dict[str, Any]]] = {}
            for d in axis_dims:
                mv = round(float(d["measurement"]), 1)
                if mv < 35.0:
                    continue
                placed = False
                for k, lst in freq.items():
                    if abs(k - mv) <= 1.0:
                        lst.append(d)
                        placed = True
                        break
                if not placed:
                    freq[mv] = [d]

            for p_old, p_group in freq.items():
                if len(p_group) < 2:
                    continue
                n_pitches = len(p_group)
                # Find any full-span or parent-frame rule in all_rules whose span matches N*p_old + 2*e
                p_coords = sorted((min(d["p1"][0 if orient == "Horizontal" else 1], d["p2"][0 if orient == "Horizontal" else 1]),
                                   max(d["p1"][0 if orient == "Horizontal" else 1], d["p2"][0 if orient == "Horizontal" else 1])) for d in p_group)
                # Verify they form a contiguous or nearly contiguous chain
                chain_span = p_coords[-1][1] - p_coords[0][0]
                if abs(chain_span - n_pitches * p_old) > 10.0 * n_pitches and abs(chain_span - p_old) < 1.0:
                    continue

                # Candidate matching overall span in this sheet or across rule_by_old
                sheet_spans = [d for d in axis_dims if d["measurement"] >= n_pitches * p_old - 2.0]
                matched_r = None
                for sd in sheet_spans:
                    for r in rule_by_old:
                        if abs(sd["measurement"] - r["old"]) <= 2.0:
                            matched_r = r
                            break
                    if matched_r:
                        break
                if not matched_r:
                    continue

                L_old = matched_r["old"]
                L_new = matched_r["new"]
                rem = L_old - n_pitches * p_old
                if rem < -2.0 or rem > 2.2 * p_old:
                    continue
                # End margins preserve outer hole positioning
                p_new_raw = (L_new - rem) / float(n_pitches)
                # Snap to clean 0.5mm only if already within 0.05mm, else keep exact to 0.1mm
                p_new = round(p_new_raw, 1)
                if abs(p_new - p_old) >= 0.5 and p_new > 10.0:
                    k_p = (round(p_old, 1), p_new)
                    if k_p not in seen_p:
                        seen_p.add(k_p)
                        pitch_rules.append({
                            "old_pitch": round(p_old, 2),
                            "new_pitch": p_new,
                            "delta_pitch": round(p_new - p_old, 3),
                            "source_span_old": L_old,
                            "source_span_new": L_new,
                            "orient": orient,
                            "n_pitches": n_pitches,
                        })
    return pitch_rules


def _collinear_chain_segments(
    dim: Dict[str, Any],
    sheet_dims: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Find sub-dimensions in the same axis & band whose measurements decompose `dim`."""
    orient = dim.get("orientation", "")
    if orient not in ("Horizontal", "Vertical"):
        return []
    ax = 0 if orient == "Horizontal" else 1
    ortho = 1 - ax
    lo = min(dim["p1"][ax], dim["p2"][ax])
    hi = max(dim["p1"][ax], dim["p2"][ax])
    ortho_mid = (dim["p1"][ortho] + dim["p2"][ortho]) * 0.5
    target_m = float(dim["measurement"])

    ortho_tol = max(220.0, target_m * 0.65)
    cands: List[Tuple[float, float, Dict[str, Any]]] = []
    for sd in sheet_dims:
        if sd["handle"] == dim["handle"] or sd.get("is_circular") or sd.get("orientation") != orient:
            continue
        sm = float(sd["measurement"])
        if sm <= 0.5 or sm >= target_m - 1.0:
            continue
        slo = min(sd["p1"][ax], sd["p2"][ax])
        shi = max(sd["p1"][ax], sd["p2"][ax])
        so_mid = (sd["p1"][ortho] + sd["p2"][ortho]) * 0.5
        if slo >= lo - 6.0 and shi <= hi + 6.0 and abs(so_mid - ortho_mid) <= ortho_tol:
            cands.append((slo, shi, sd))

    cands.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    chain: List[Dict[str, Any]] = []
    cur = lo
    for slo, shi, sd in cands:
        if slo >= cur - 3.5 and (slo - cur) <= 12.0:
            chain.append(sd)
            cur = max(cur, shi)
    if chain and abs(sum(float(c["measurement"]) for c in chain) - target_m) <= 2.0:
        return chain
    return []


def plan_chain_and_pitch_for_linear_dim(
    dim: Dict[str, Any],
    rule: Dict[str, Any],
    sheet_dims: List[Dict[str, Any]],
    pitch_families: List[Dict[str, Any]],
    already_processed: Set[str],
) -> Optional[Dict[str, Any]]:
    """Generalized pitch & chain cut-plane solver for ANY linear bar/bracket/frame dimension.

    Returns either:
      - pitch_edits: extra uniform hole-pitch dim edit(s) + trimmed explicit_delta + interior anchor_point
      - chain_anchor: clean anchor_point centered in longest non-margin interior body segment (keeping hole margins intact)
    """
    orient = dim.get("orientation", "")
    if orient not in ("Horizontal", "Vertical"):
        return None
    ax = 0 if orient == "Horizontal" else 1
    ortho = 1 - ax

    # Scale factor between nominal dim measurement and raw DXF coordinate span
    ent = dim.get("ent")
    raw_dxf_span = abs(dim["p2"][ax] - dim["p1"][ax])
    try:
        if ent is not None and ent.get_measurement() is not None:
            raw_m = float(ent.get_measurement())
            if raw_m > 1e-4:
                raw_dxf_span = raw_m
    except Exception:
        pass
    dim_lfac = float(dim["measurement"]) / max(1e-6, raw_dxf_span)

    chain = _collinear_chain_segments(dim, sheet_dims)

    # Case A: Asymmetric/symmetric 3-segment [lo, mid, hi] or 5-segment frame [w_lo, arm_lo, hub_mid, arm_hi, w_hi]
    if chain and len(chain) in (3, 5):
        if len(chain) == 5:
            w_lo, arm_lo, hub_mid, arm_hi, w_hi = chain[0], chain[1], chain[2], chain[3], chain[4]
            mw_lo, mw_hi = float(w_lo["measurement"]), float(w_hi["measurement"])
            is_five_frame = (
                abs(mw_lo - mw_hi) <= 2.5
                and mw_lo <= 55.0
                and abs(float(arm_lo["measurement"]) - float(arm_hi["measurement"])) <= 2.5
                and float(arm_lo["measurement"]) >= 80.0
                and 15.0 <= float(hub_mid["measurement"]) <= 80.0
            )
            if not is_five_frame:
                arm_lo = hub_mid = arm_hi = None
        else:
            arm_lo, hub_mid, arm_hi = chain[0], chain[1], chain[2]
        if arm_lo is not None and hub_mid is not None and arm_hi is not None:
            m_lo = float(arm_lo["measurement"])
            m_hub = float(hub_mid["measurement"])
            m_hi = float(arm_hi["measurement"])
            if abs(m_lo - m_hi) <= 2.5 and m_lo >= 25.0 and m_hub >= 15.0:
                total_delta = float(rule["new"]) - float(dim["measurement"])
                # Case A1: Fixed outer walls/tube profiles flanking a long central span (e.g. 32 + 646 + 32 = 710)
                # Never stretch outer 32mm/27mm tube walls; stretch ONLY the central span around its midpoint.
                if len(chain) == 3 and m_lo <= 55.0 and m_hub >= max(100.0, 2.5 * m_lo):
                    if abs(total_delta) >= 0.05:
                        if hub_mid["handle"] in already_processed:
                            return {"skip_redundant_parent": True}
                        h_lo = min(hub_mid["p1"][ax], hub_mid["p2"][ax])
                        h_hi = max(hub_mid["p1"][ax], hub_mid["p2"][ax])
                        cut_h = (h_lo + h_hi) * 0.5
                        ap_h = [round(cut_h, 3), round(hub_mid["mid"][1], 3)] if ax == 0 else [round(hub_mid["mid"][0], 3), round(cut_h, 3)]
                        return {
                            "arm_split_edits": [
                                {
                                    "dim": hub_mid,
                                    "new_measurement": round(m_hub + total_delta, 3),
                                    "anchor_mode": "center",
                                    "anchor_point": ap_h,
                                    "symmetric": True,
                                    "is_center_span": True,
                                }
                            ],
                        }
                # Case A2: Symmetric outer arms/bays flanking a central hub/bar (e.g. 295.65+120+295.65 or 20+720+20+720+20)
                elif arm_lo["handle"] not in already_processed and arm_hi["handle"] not in already_processed:
                    arm_delta = total_delta * 0.5
                    if abs(arm_delta) >= 0.05:
                        def _arm_cut(seg: Dict[str, Any], is_low_side: bool) -> Tuple[str, List[float]]:
                            s_lo = min(seg["p1"][ax], seg["p2"][ax])
                            s_hi = max(seg["p1"][ax], seg["p2"][ax])
                            p1_is_lo = seg["p1"][ax] <= seg["p2"][ax]
                            if is_low_side:
                                amode = "xline2" if p1_is_lo else "xline1"
                                cut_c = s_lo + (s_hi - s_lo) * 0.75
                            else:
                                amode = "xline1" if p1_is_lo else "xline2"
                                cut_c = s_lo + (s_hi - s_lo) * 0.25
                            ap = [round(cut_c, 3), round(seg["mid"][1], 3)] if ax == 0 else [round(seg["mid"][0], 3), round(cut_c, 3)]
                            return amode, ap

                        m1, ap1 = _arm_cut(arm_lo, is_low_side=True)
                        m2, ap2 = _arm_cut(arm_hi, is_low_side=False)
                        return {
                            "arm_split_edits": [
                                {
                                    "dim": arm_lo,
                                    "new_measurement": round(m_lo + arm_delta, 3),
                                    "anchor_mode": m1,
                                    "anchor_point": ap1,
                                },
                                {
                                    "dim": arm_hi,
                                    "new_measurement": round(m_hi + arm_delta, 3),
                                    "anchor_mode": m2,
                                    "anchor_point": ap2,
                                },
                            ],
                        }

    # Case A-Sym: Symmetric equal-bay chain (e.g. [155.25, 740, 740, 155.25] or uniform [500, 500, 500])
    # Always split symmetrically from overall midpoint so equal bays/holes remain balanced on both sides
    if chain and len(chain) >= 2:
        all_meas = [float(s["measurement"]) for s in chain]
        is_all_equal = (max(all_meas) - min(all_meas) <= 2.5 and min(all_meas) >= 45.0)
        is_sym_margins = False
        if len(chain) >= 4:
            m_end_lo = all_meas[0]
            m_end_hi = all_meas[-1]
            inner_meas = all_meas[1:-1]
            is_sym_margins = (
                abs(m_end_lo - m_end_hi) <= 2.5
                and max(inner_meas) - min(inner_meas) <= 2.5
                and min(inner_meas) >= 45.0
            )
        if is_all_equal or is_sym_margins:
            lo_ax = min(dim["p1"][ax], dim["p2"][ax])
            hi_ax = max(dim["p1"][ax], dim["p2"][ax])
            cut_sym = (lo_ax + hi_ax) * 0.5
            ap_sym = (
                [round(cut_sym, 3), round(dim["mid"][1], 3)]
                if ax == 0
                else [round(dim["mid"][0], 3), round(cut_sym, 3)]
            )
            return {
                "pitch_edits": [],
                "anchor_mode": "center",
                "anchor_point": ap_sym,
                "explicit_delta": None,
            }

    # Case B: Partial/half bar or multi-hole bar containing pitch(es) from a matching uniform-pitch family
    for pf in pitch_families:
        p_old = pf["old_pitch"]
        p_new = pf["new_pitch"]
        pitch_cands = [
            sd for sd in sheet_dims
            if sd["handle"] not in already_processed
            and not sd.get("is_circular")
            and sd.get("orientation") == orient
            and min(sd["p1"][ax], sd["p2"][ax]) >= min(dim["p1"][ax], dim["p2"][ax]) - 6.0
            and max(sd["p1"][ax], sd["p2"][ax]) <= max(dim["p1"][ax], dim["p2"][ax]) + 6.0
            and (abs(sd["measurement"] - p_old) <= 1.2 or abs(sd["measurement"] - 2.0 * p_old) <= 1.5)
        ]
        if not pitch_cands:
            continue

        # Identify outer edge margin dim if present (smaller than pitch, at outer extremity)
        small_edges = [
            sd for sd in sheet_dims
            if not sd.get("is_circular")
            and sd.get("orientation") == orient
            and 8.0 <= sd["measurement"] < p_old * 0.65
            and min(sd["p1"][ax], sd["p2"][ax]) >= min(dim["p1"][ax], dim["p2"][ax]) - 6.0
            and max(sd["p1"][ax], sd["p2"][ax]) <= max(dim["p1"][ax], dim["p2"][ax]) + 6.0
        ]
        # Only activate split pitch+residual mode when the overall span leaves an inner trim margin
        # (e.g. half-bar or asymmetric multi-hole bar where pitch count is 1 or uneven)
        total_p_old = sum(
            (2.0 * p_old if abs(pc["measurement"] - 2.0 * p_old) <= 1.5 else p_old)
            for pc in pitch_cands
        )
        total_p_new = sum(
            (2.0 * p_new if abs(pc["measurement"] - 2.0 * p_old) <= 1.5 else p_new)
            for pc in pitch_cands
        )
        residual_old = float(dim["measurement"]) - total_p_old - sum(se["measurement"] for se in small_edges[:1])
        expected_total_delta = float(rule["new"]) - float(rule["old"])
        pitch_delta_sum = total_p_new - total_p_old
        residual_delta = expected_total_delta - pitch_delta_sum

        if small_edges and len(pitch_cands) == 1 and residual_old >= p_old * 0.45 and abs(residual_delta) >= 0.5:
            edge_d = min(small_edges, key=lambda s: abs(
                min(abs(((s["p1"][ax] + s["p2"][ax]) * 0.5) - dim["p1"][ax]),
                    abs(((s["p1"][ax] + s["p2"][ax]) * 0.5) - dim["p2"][ax]))
            ))
            outer_ax = (edge_d["p1"][ax] + edge_d["p2"][ax]) * 0.5
            pc0 = pitch_cands[0]
            p_outer_is_p2 = abs(pc0["p2"][ax] - outer_ax) < abs(pc0["p1"][ax] - outer_ax)
            p_target = (2.0 * p_new) if abs(pc0["measurement"] - 2.0 * p_old) <= 1.5 else p_new

            h_outer_is_p2 = abs(dim["p2"][ax] - outer_ax) < abs(dim["p1"][ax] - outer_ax)
            inner_edge_ax = dim["p1"][ax] if h_outer_is_p2 else dim["p2"][ax]
            inner_hole_ax = pc0["p1"][ax] if p_outer_is_p2 else pc0["p2"][ax]
            cut_ax = inner_edge_ax * 0.65 + inner_hole_ax * 0.35
            anchor_pt = [round(cut_ax, 3), round(dim["mid"][1], 3)] if ax == 0 else [round(dim["mid"][0], 3), round(cut_ax, 3)]

            return {
                "pitch_edits": [{
                    "dim": pc0,
                    "new_measurement": round(p_target, 3),
                    "anchor_mode": "xline2" if p_outer_is_p2 else "xline1",
                }],
                "anchor_mode": "xline2" if h_outer_is_p2 else "xline1",
                "anchor_point": anchor_pt,
                "explicit_delta": round(residual_delta / max(1e-4, dim_lfac), 3),
            }
        # Uniform multi-pitch array (N >= 2): keep symmetric proportional resizing across all holes
        if len(pitch_cands) >= 2:
            return None

    # Case C: General asymmetric/chain decomposition (e.g. M05-05-0061: 71 = 14 + 21 + 36)
    if chain and len(chain) >= 2:
        # Prefer interior/longest segment >= max(18.0, total*0.25) rather than small end-hole margins
        non_margin = [c for c in chain if float(c["measurement"]) >= min(22.0, float(dim["measurement"]) * 0.28)]
        body_seg = max(non_margin or chain, key=lambda c: float(c["measurement"]))
        cut_ax = (body_seg["p1"][ax] + body_seg["p2"][ax]) * 0.5
        anchor_pt = [round(cut_ax, 3), round(dim["mid"][1], 3)] if ax == 0 else [round(dim["mid"][0], 3), round(cut_ax, 3)]
        if ax == 1:
            # Keep bottom base/floor (min_y) stationary when stretching vertical elevation heights
            c_anchor_mode = "xline1" if dim["p1"][1] <= dim["p2"][1] else "xline2"
        else:
            # Keep the feature/margin end further from body_seg cut stationary
            c_anchor_mode = "xline1" if abs(dim["p1"][ax] - cut_ax) >= abs(dim["p2"][ax] - cut_ax) else "xline2"
        return {
            "pitch_edits": [],
            "anchor_mode": c_anchor_mode,
            "anchor_point": anchor_pt,
            "explicit_delta": None,
        }

    return None


def compute_safe_spec_token_replacements(
    text_str: str,
    rules: List[Dict[str, Any]],
    changed_part_keywords: Optional[Set[str]] = None,
    require_part_scope: bool = False,
    unmodified_part_keywords: Optional[Set[str]] = None,
) -> str:
    """Safely update dimensional specifications inside BOM / MTEXT / ATTRIB / 3D overrides.

    Avoids corrupting quantities (SL:), scales (Tỉ Lệ:), dates, tolerances (±0.2), raw material
    stock sheet sizes (e.g. 1000x2000), drawing/material numbers (9.1.00911), model inch labels
    (32"), or thickness hits on unrelated hole/diameter annotations (Ø25) or small unedited trims.
    """
    s = text_str or ""
    if not s.strip():
        return s
    low_norm = norm_vn(s)

    # Never touch revision history rows, dates, scales, or pure boilerplate labels
    if (
        re.match(r"^(?:0?[1-9]|l[aầ]n)\b", low_norm)
        or "thay doi kich thuoc" in low_norm
        or "thay ??i kt" in low_norm
        or re.match(r"^(?:ti le|ty le|scale)\s*:", low_norm)
        or re.match(r"^\d{1,2}/\d{1,2}/\d{2,4}$", low_norm.strip())
    ):
        return s

    # Do not modify standard blank raw stock sheets when described as stock/raw material
    if re.search(r"(?<!\d)(?:1000\s*[x×*]\s*1200|1200\s*[x×*]\s*1000|1000\s*[x×*]\s*1500|1500\s*[x×*]\s*1000|1000\s*[x×*]\s*2000|2000\s*[x×*]\s*1000|1200\s*[x×*]\s*2400|2400\s*[x×*]\s*1200|1220\s*[x×*]\s*2440|2440\s*[x×*]\s*1220|1250\s*[x×*]\s*2500|2500\s*[x×*]\s*1250|1500\s*[x×*]\s*3000|3000\s*[x×*]\s*1500|1500\s*[x×*]\s*6000)(?!\d)", low_norm):
        if any(k in low_norm for k in ("ma nguyen lieu", "to phoi", "phoi ton", "nguyen lieu", "tam day", "vat tu", "(2b)")) or not (
            any(k in low_norm for k in ("x", "mm"))
            and any(pk in low_norm for pk in ("la ", "vong ", "khung ", "chan ", "giang ", "cum "))
        ):
            # Khổ tấm phôi chuẩn giữ nguyên, nhưng ĐỘ DÀY tấm đứng đầu quy cách ("tấm 2x1500x3000") phải theo độ dày mới
            out_stock = s
            for r in rules:
                try:
                    o_v, n_v = float(r["old"]), float(r["new"])
                except Exception:
                    continue
                if not (0 < o_v < 10.0) or abs(n_v - o_v) < 1e-6:
                    continue
                if str(r.get("role") or "") in ("diameter", "hole", "radius", "pitch"):
                    continue
                out_stock = re.sub(
                    rf"(?<![0-9.]){re.escape(fmt_num(o_v))}(?=\s*[x×*]\s*(?:1000|1200|1220|1250|1500|2000|2400|2440|2500|3000|6000)\s*[x×*]\s*\d{{4}}(?!\d))",
                    fmt_num(n_v),
                    out_stock,
                )
            return out_stock

    # In part-scoped mode, skip lines describing an unrelated part when a named part filter is active
    if require_part_scope and changed_part_keywords:
        has_spec_pattern = bool(re.search(r"\d+\s*[x×*]\s*\d+|(?:%%c|ø|phi|d|r)\s*\d+", low_norm))
        if has_spec_pattern and not any(kw in low_norm for kw in changed_part_keywords):
            if " - " in s or any(k in low_norm for k in ("sat tam", "inox", "nhom", "vuong", "hop")):
                return s

    # Even in assembly cascade mode, never alter a BOM item whose explicit part name wasn't touched
    if unmodified_part_keywords:
        row_prefix = norm_vn(s.split(" - ")[0]) if " - " in s else ""
        if row_prefix and any(upw in row_prefix for upw in unmodified_part_keywords):
            if not (changed_part_keywords and any(ck in row_prefix for ck in changed_part_keywords)):
                return s

    sorted_rules = sorted(rules, key=lambda r: (-abs(r["old"]), -len(fmt_num(r["old"]))))
    out_s = s
    for r in sorted_rules:
        old_tok = fmt_num(r["old"])
        new_tok = fmt_num(r["new"])
        if old_tok == new_tok:
            continue
        if r.get("role") in ("thickness", "width"):
            # Skip thickness substitution when old_tok is the terminal length of a tiny 3-number spec
            # without any coupled span change in the string (e.g. '6x10.5x25mm')
            m_tri = re.search(rf"\b\d+(?:\.\d+)?\s*[x×*]\s*\d+(?:\.\d+)?\s*[x×*]\s*{re.escape(old_tok)}(?:\s*mm)?\b", low_norm)
            has_other_rule = any(
                rr is not r and re.search(rf"(?<![0-9.]){re.escape(fmt_num(rr['old']))}(?![0-9.])", low_norm)
                for rr in sorted_rules
            )
            if m_tri and not has_other_rule:
                continue

            # Replace thickness/width ONLY when adjacent to a multiplication separator (x25 or 25x)
            # Exclude diameter prefixes (Ø25, %%C25) and metric thread notation (M6x25)
            pat = re.compile(
                rf"(?<![0-9.])(?:(?<=[xX×*])|(?={re.escape(old_tok)}\s*[xX×*]))(?<!%%C)(?<!%%c)(?<!Ø){re.escape(old_tok)}(?![0-9.])"
            )
            def _sub_thick(m: re.Match, nt: str = new_tok) -> str:
                start = m.start()
                ctx_before = out_s[max(0, start - 6): start]
                if re.search(r"[mM]\d+\s*[xX×*]$", ctx_before):
                    return m.group(0)
                return nt
            out_s = pat.sub(_sub_thick, out_s)
        else:
            # Protect standard drawing notes, fastener specs (M4x20L, M6x20L), identifiers (Dim20, Ct5, R20),
            # and bar/sheet raw stock lengths (10x10x3000) from spurious token replacements
            if r["old"] in (3000.0, 6000.0) and re.search(rf"\b\d+(?:\.\d+)?\s*[x×*]\s*\d+(?:\.\d+)?\s*[x×*]\s*{re.escape(old_tok)}\b", out_s):
                continue
            pat = re.compile(
                rf"(?<![0-9.])(?<!sl:\s)(?<!sl\s)(?<![±+])(?<!/){re.escape(old_tok)}(?![0-9.\"”])",
                re.I,
            )
            def _sub_linear(m: re.Match, nt: str = new_tok) -> str:
                end_i = m.end()
                start_i = m.start()
                ch_before = out_s[start_i - 1] if start_i > 0 else ""
                ch_before2 = out_s[start_i - 2] if start_i > 1 else ""
                if (ch_before and ch_before in "._-") or (ch_before.isalpha() and ch_before.lower() not in ("x", "d", "r")):
                    return m.group(0)
                if ch_before.lower() in ("d", "r") and ch_before2.isalpha() and ch_before2.lower() != "x":
                    return m.group(0)
                head = out_s[max(0, start_i - 10): start_i]
                if re.search(r"[mM]\d+\s*[xX×*]$", head) or re.search(r"[A-Za-z][xX×*]$", head):
                    return m.group(0)
                tail = out_s[end_i: end_i + 6]
                if tail and tail[0].isalpha() and not re.match(r"^(?:mm\b|cm\b|[x×*](?:\d|\s|[dDrRøØ]\d))", tail, re.I):
                    return m.group(0)
                # Số nhỏ (< 10) trong câu chữ thường là số đếm / số bước / tỉ lệ / công thức ("2 chi tiết", "BƯỚC 2",
                # "tỉ lệ 1:2", "CO^2", "YCKT 2"): chỉ thay khi số đó rõ ràng là KÍCH THƯỚC — có đơn vị mm/ly, nằm trong quy
                # cách nhân (2x24x60, 50x2), hoặc đứng sau chữ "dày"/"t=".
                if abs(float(r["old"])) < 10.0:
                    tail_l = out_s[end_i: end_i + 8]
                    head_l = norm_vn(out_s[max(0, start_i - 12): start_i])
                    is_dim_ctx = bool(
                        re.match(r"^\s*(?:mm|cm|ly|li)\b", tail_l, re.I)
                        or re.match(r"^\s*[x×*]\s*[\dDdRrØø%]", tail_l)
                        or re.search(r"\d\s*[x×*]\s*$", out_s[max(0, start_i - 8): start_i])
                        or re.search(r"(?:day|t\s*=|thk|δ|ø|%%c|phi|\br)\s*$", head_l)
                    )
                    if not is_dim_ctx or ch_before in ":^/":
                        return m.group(0)
                return nt
            out_s = pat.sub(_sub_linear, out_s)
    return out_s
