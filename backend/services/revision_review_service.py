"""AI tự rà soát bản sửa vừa tạo, không cần người dùng chỉ ra lỗi.

So sánh bản vẽ trước / sau cùng với yêu cầu và bản đồ chi tiết AI đã quan sát, để tự phát hiện:
- sot:        cùng một đặc trưng được yêu cầu nhưng còn chỗ chưa đổi (vd đế đổi ở 5 hình chiếu, còn 1 hình vẫn 2.5)
- chua_doi:   cặp 'A thành B' trong yêu cầu không làm đổi kích thước nào
- so_sai:     số ghi trên kích thước không khớp hình thật sau khi sửa (hình đổi mà số không đổi, hoặc ngược lại)
- so_le:      số ghi lẻ do hình lệch vài phần nghìn mm (30.997 thay vì 31 người dùng yêu cầu)
- ngoai_y:    kích thước bị đổi ở hình chiếu không liên quan tới phần được yêu cầu
Mỗi vấn đề có thể kèm fix_request: lệnh để hệ thống tự sửa tiếp trên chính bản sửa đó.
"""
from __future__ import annotations

import json
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.services import catalog_service as storage


def _num(text: Any) -> Optional[float]:
    m = re.search(r"-?\d+(?:[.,]\d+)?", str(text if text is not None else ""))
    return round(float(m.group(0).replace(",", ".")), 3) if m else None


def _fmt(v: float) -> str:
    return f"{v:g}"


def _dims(path: Path) -> Dict[str, Dict[str, Any]]:
    """handle -> {measure, shown (số đang hiện trên bản vẽ), overridden}."""
    import ezdxf

    doc = ezdxf.readfile(str(path))
    out: Dict[str, Dict[str, Any]] = {}
    for d in doc.modelspace().query("DIMENSION"):
        try:
            meas = round(float(d.get_measurement()), 3)
        except Exception:
            continue
        if (d.dimtype & 7) in (2, 5):
            # Góc: số đo = góc của quạt có cung ghi số (độ), như bản vẽ hiển thị
            try:
                from cad.angle_edit import shown_angle
                ang = shown_angle(d)
            except Exception:
                ang = None
            if ang is None:
                continue
            out[str(d.dxf.handle).upper()] = {"measure": round(ang, 3), "shown": None, "override": False,
                                              "dec": 4, "lfac": 1.0, "angle": True}
            continue
        if (d.dimtype & 7) in (3, 4):
            # Đường kính / bán kính (Ø50 -> Ø55, R10): số đo là chính số ghi; không có phương kéo
            txt_c = str(d.dxf.get("text", "") or "")
            ov_c = bool(txt_c and "<>" not in txt_c)
            out[str(d.dxf.handle).upper()] = {"measure": meas, "shown": _num(txt_c) if ov_c else None, "override": ov_c,
                                              "dec": 4, "lfac": 1.0, "span": None, "circular": True}
            continue
        if (d.dimtype & 7) not in (0, 1):  # chỉ kích thước thẳng / căn chỉnh
            continue
        txt = str(d.dxf.get("text", "") or "")
        shown: Optional[float] = None
        try:
            blk = doc.blocks.get(d.dxf.geometry)
            if blk is not None:
                parts = [e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text for e in blk if e.dxftype() in ("MTEXT", "TEXT")]
                shown = _num(" ".join(parts))
        except Exception:
            shown = None
        if shown is None and txt and "<>" not in txt:
            shown = _num(txt)
        # Số chữ số thập phân (DIMDEC) & hệ số tỉ lệ (DIMLFAC) của riêng kích thước, nếu không thì của kiểu kích thước:
        # vd DIMDEC=0 thì 6.25 hiển thị "6" là ĐÚNG; hình chi tiết tỉ lệ 1:4 thì đo 26 hiển thị "6.5" là ĐÚNG.
        dec, lfac = 4, 1.0
        try:
            st = doc.dimstyles.get(d.dxf.get("dimstyle", "Standard"))
            ov = d.override()
            dv = ov.get("dimdec")
            dec = int(dv if dv is not None else (st.dxf.get("dimdec", 4) if st is not None else 4))
            lv = ov.get("dimlfac")
            lfac = float(lv if lv is not None else (st.dxf.get("dimlfac", 1.0) if st is not None else 1.0)) or 1.0
        except Exception:
            pass
        span = None  # (trục đo, đầu thấp, đầu cao) của kích thước thẳng theo phương ngang/đứng
        try:
            if (d.dimtype & 7) == 0:
                ang = float(d.dxf.get("angle", 0.0) or 0.0) % 180.0
                ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
                if ax is not None:
                    a2, a3 = float(d.dxf.defpoint2[ax]), float(d.dxf.defpoint3[ax])
                    span = [ax, round(min(a2, a3), 4), round(max(a2, a3), 4)]
        except Exception:
            span = None
        out[str(d.dxf.handle).upper()] = {"measure": meas, "shown": shown, "override": bool(txt and "<>" not in txt),
                                          "dec": dec, "lfac": lfac, "span": span}
    return out


def _cache_dims(path: Path, folder: Path, tag: str) -> Dict[str, Dict[str, Any]]:
    st = path.stat()
    key = f"{st.st_size}:{int(st.st_mtime)}"
    cache = folder / f"review-dims-v6-{tag}.json"
    if cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("key") == key:
                return data["dims"]
        except Exception:
            pass
    dims = _dims(path)
    try:
        cache.write_text(json.dumps({"key": key, "dims": dims}), encoding="utf-8")
    except Exception:
        pass
    return dims


def review_revision(document_id: str, revision_id: str) -> Dict[str, Any]:
    from backend.services.cad_chat_service import _extract_pairs

    folder = storage.folder(document_id)
    rid = re.sub(r"[^0-9a-fA-F]", "", str(revision_id or ""))
    rdir = folder / "revisions" / rid
    rev = json.loads((rdir / "revision.json").read_text(encoding="utf-8"))
    after_path = rdir / "modified.dxf"
    base_id = re.sub(r"[^0-9a-fA-F]", "", str(rev.get("base_revision_id") or ""))
    before_path = folder / "revisions" / base_id / "modified.dxf" if base_id else storage.source_dxf(document_id)
    if not after_path.is_file() or not before_path.is_file():
        return {"ok": True, "issues": [], "skipped": "Chưa có file để so sánh."}
    before = _cache_dims(before_path, folder, base_id[:12] if base_id else "original")
    after = _cache_dims(after_path, folder, rid[:12])
    request = str(rev.get("user_request") or "")
    pairs: List[Tuple[float, float]] = [(round(p["old"], 3), round(p["new"], 3)) for p in _extract_pairs(request)]

    try:
        from backend.services.drawing_understanding_service import ready_understanding
        und = ready_understanding(document_id) or {}
    except Exception:
        und = {}
    info = {str(d.get("handle") or "").upper(): d for d in und.get("dimensions") or []}

    def label(h: str) -> str:
        d = info.get(h) or {}
        if d.get("feature"):
            part = f" ({d['part']})" if d.get("part") else ""
            return f"{d['feature']}{part}"
        return "kích thước"

    def val(x: Dict[str, Any]) -> float:
        """Giá trị kích thước như bản vẽ hiển thị: số đo × DIMLFAC (hình chiếu chi tiết phóng to/thu nhỏ); kích thước
        người vẽ gõ tay đúng một con số khác nét vẽ (nét 3, ghi "1.5") thì là số gõ tay đó."""
        if x.get("override") and x.get("shown") is not None and float(x.get("measure") or 0.0) >= 0.1:
            return round(float(x["shown"]), 6)
        return round(float(x["measure"]) * float(x.get("lfac") or 1.0), 6)

    # Kích thước suy biến (đo gần 0 theo phương của nó, chữ ghi đè cố định — vd Dim ngang đặt trên cạnh đứng ghi "52")
    # không thể hiện kích thước thật nào: dao động 0.02→0 của nó không phải thay đổi ngoài ý muốn.
    changed = {h: (val(before[h]), val(a)) for h, a in after.items()
               if h in before and abs(before[h]["measure"] - a["measure"]) > 1e-3
               and max(abs(before[h]["measure"]), abs(a["measure"])) >= 0.1}
    issues: List[Dict[str, Any]] = []

    # 1) Cặp yêu cầu không làm đổi gì
    def shown_on_drawing(value: float) -> bool:
        """Bản vẽ gốc có kích thước nào đang ghi số này không (số đo hoặc chữ ghi đè)."""
        for b in before.values():
            if abs(val(b) - value) <= 0.05:
                return True
            if any(abs(float(t) - value) <= 0.05 for t in re.findall(r"\d+(?:\.\d+)?", str(b.get("shown") or b.get("override") or ""))):
                return True
        return False

    notes: List[str] = []
    direct_groups: Dict[Tuple[float, float], set] = {}
    for old, new in pairs:
        hits = [h for h, (o, n) in changed.items() if abs(o - old) <= 0.05 and abs(n - new) <= 0.05]
        direct_groups[(old, new)] = {str((info.get(h) or {}).get("group") or "") for h in hits} - {""}
        if not hits and not shown_on_drawing(old):
            # Số cũ không có trên bản vẽ: bộ lập kế hoạch đã báo bỏ qua cặp này — không phải lỗi sửa.
            notes.append(f"Bản vẽ không có kích thước nào đang ghi {_fmt(old)} mm nên không đổi {_fmt(old)} thành {_fmt(new)}.")
            continue
        if not hits:
            issues.append({
                "kind": "chua_doi",
                "text": f"Yêu cầu đổi {_fmt(old)} thành {_fmt(new)} chưa làm đổi kích thước nào trên bản vẽ.",
            })

    # Phần được yêu cầu (khi câu lệnh nêu tên chi tiết / đặc trưng): đổi trúng chỗ ngoài phần này = đổi nhầm
    try:
        from backend.services.drawing_understanding_service import focus_for_request
        focus = focus_for_request(document_id, request, {h: val(v) for h, v in before.items()}) if info else {}
    except Exception:
        focus = {}
    for old, new in pairs:
        target = focus.get(old)
        if not target:
            continue
        direct_groups[(old, new)] = {str((info.get(h) or {}).get("group") or "") for h in target} - {""}
        def same_extent(h: str) -> bool:
            """Cùng khoảng đo trên cùng trục với một chỗ được yêu cầu: chính kích thước đó nhìn ở hình chiếu gióng thẳng
            hàng (hình chiếu đứng/cạnh chung chiều cao) -> phải đổi theo, không phải đổi nhầm."""
            sp = (before.get(h) or {}).get("span")
            if not sp:
                return False
            for t in target:
                tp = (before.get(t) or {}).get("span")
                if tp and tp[0] == sp[0] and abs(tp[1] - sp[1]) <= 0.5 and abs(tp[2] - sp[2]) <= 0.5:
                    return True
            return False

        wrong = [h for h, (o, n) in changed.items()
                 if abs(o - old) <= 0.05 and abs(n - new) <= 0.05 and h not in target and not same_extent(h)]
        if wrong:
            feats = sorted({(info.get(h) or {}).get("feature") or "" for h in wrong} - {""})
            issues.append({
                "kind": "doi_nham",
                "text": f"{len(wrong)} chỗ {', '.join(feats) or 'kích thước'} không thuộc phần được yêu cầu nhưng cũng bị đổi {_fmt(old)} → {_fmt(new)}.",
                "handles": wrong,
                "fix_request": "; ".join(f"đổi {_fmt(new)} thành {_fmt(old)} ở {f}" for f in feats) if feats else "",
            })

    # 2) Sót: cùng đặc trưng (cùng nhóm) với chỗ đã đổi mà vẫn giữ số cũ
    for (old, new), groups in direct_groups.items():
        if not groups:
            continue
        target = focus.get(old) or set()
        missed = [h for h, d in info.items()
                  if (h in target or (not target and str(d.get("group") or "") in groups))
                  and h in after and h not in changed
                  and abs(val(after[h]) - old) <= 0.05]
        if missed:
            feat = label(missed[0])
            issues.append({
                "kind": "sot",
                "text": f"Còn {len(missed)} chỗ {feat} vẫn {_fmt(old)} (cùng đặc trưng với chỗ đã đổi thành {_fmt(new)}).",
                "handles": missed,
                "fix_request": f"đổi {_fmt(old)} thành {_fmt(new)} ở {(info[missed[0]].get('feature') or '').strip()}".strip(),
            })

    # 3) Số ghi không khớp hình
    def label_ok(x: Dict[str, Any]) -> bool:
        """Số ghi khớp số đo, theo đúng cách AutoCAD hiển thị (tỉ lệ DIMLFAC, làm tròn theo DIMDEC)."""
        expect = x["measure"] * float(x.get("lfac") or 1.0)
        dec = max(0, min(8, int(x.get("dec", 4))))
        return abs(x["shown"] - expect) <= max(0.06, 0.5 * 10 ** -dec + 1e-6)

    bad: List[str] = []
    for h, a in after.items():
        b = before.get(h)
        if b is None or a["shown"] is None:
            continue
        geom_changed = abs(b["measure"] - a["measure"]) > 1e-3
        label_changed = b["shown"] is not None and abs((b["shown"] or 0) - a["shown"]) > 1e-3
        # Chỉ xét kích thước vốn ghi đúng số đo ở bản trước (bỏ qua kích thước cố ý ghi khác)
        was_true = b["shown"] is not None and label_ok(b)
        if was_true and (geom_changed or label_changed) and not label_ok(a):
            bad.append(h)
    if bad:
        examples = ", ".join(
            f"{label(h)} ghi {_fmt(after[h]['shown'])} nhưng thực đo {_fmt(round(after[h]['measure'] * float(after[h].get('lfac') or 1.0), 3))}" for h in bad[:3]
        )
        issues.append({"kind": "so_sai", "text": f"{len(bad)} kích thước ghi số không khớp hình sau khi sửa: {examples}.",
                       "handles": bad})

    # 3b) Số hiện "lẻ" do sai số hình học (30.997 thay vì 31): người dùng yêu cầu số tròn thì bản vẽ phải ghi đúng số đó
    def ndec(v: float) -> int:
        t = f"{abs(v):.4f}".rstrip("0").rstrip(".")
        return len(t.split(".")[1]) if "." in t else 0

    allowed_dec = max([ndec(v) for pr in pairs for v in pr] or [0])
    ragged: List[str] = []
    for h, (o_val, n_val) in changed.items():
        a, b = after.get(h) or {}, before.get(h) or {}
        sh = a.get("shown")
        if sh is None:
            continue
        keep = max(allowed_dec, ndec(b["shown"]) if b.get("shown") is not None else 0)
        if ndec(sh) > keep and 1e-6 < abs(sh - round(sh, keep)) < 0.02:
            ragged.append(h)
    if ragged:
        examples = ", ".join(f"{label(h)} ghi {_fmt(after[h]['shown'])}" for h in ragged[:3])
        issues.append({"kind": "so_le", "text": f"{len(ragged)} kích thước ghi số lẻ do hình lệch vài phần nghìn mm "
                       f"(không đúng số yêu cầu): {examples}.", "handles": ragged})

    # 4) Đổi ở hình chiếu không có chỗ nào được yêu cầu
    if info and pairs:
        req_views = {str((info.get(h) or {}).get("view_id") or "") for h, (o, n) in changed.items()
                     if any(abs(o - a) <= 0.05 and abs(n - b) <= 0.05 for a, b in pairs)}
        # Đổi kéo theo hợp lý = độ thay đổi ghép được từ các độ thay đổi được yêu cầu (vd tổng 14→16 = 2×0.5 + 1,
        # chân 9→8.5 = -0.5 khi giữ tổng). Chỉ báo những chỗ đổi mà không giải thích được.
        deltas = [round(b - a, 3) for a, b in pairs if abs(b - a) > 1e-6]
        reach = {0.0}
        for dv in deltas:
            reach = {round(r + k * dv, 3) for r in reach for k in range(-3, 4)}

        req_changed = [t for t, (o, n) in changed.items() if any(abs(o - a) <= 0.05 and abs(n - b) <= 0.05 for a, b in pairs)]

        def centred_half(h: str) -> bool:
            """Mép tới tâm (lỗ ở giữa): cùng trục, chung một đầu và dài đúng nửa kích thước được yêu cầu -> đổi nửa độ."""
            sp = (before.get(h) or {}).get("span")
            if not sp:
                return False
            dv = changed[h][1] - changed[h][0]
            for t in req_changed:
                tp = (before.get(t) or {}).get("span")
                if not tp or tp[0] != sp[0]:
                    continue
                lo_t, hi_t = sorted((tp[1], tp[2]))
                lo_h, hi_h = sorted((sp[1], sp[2]))
                half = (hi_t - lo_t) * 0.5
                shares_end = abs(lo_h - lo_t) <= 0.05 or abs(hi_h - hi_t) <= 0.05
                if shares_end and abs((hi_h - lo_h) - half) <= 0.05 and abs(dv - (changed[t][1] - changed[t][0]) * 0.5) <= 0.02:
                    return True
            return False

        req_parts = {str((info.get(t) or {}).get("part") or "") for t in req_changed} - {""}

        def same_part_multiple(h: str) -> bool:
            """Cùng chi tiết được yêu cầu, độ thay đổi là bội của nửa độ thay đổi yêu cầu: lỗ dời cân giữa (mép tới tâm
            12 -> 10 khi bước lỗ 51 -> 55) hay phần phôi thừa trên tờ tổ phôi (5 phôi dài thêm 5.5 -> thừa ít đi 27.5)."""
            ph = str((info.get(h) or {}).get("part") or "").strip().lower()
            # tên chi tiết có thể kèm quy cách ở tờ khác ("Thanh la sắt tấm" / "Thanh la sắt tấm 5x25x524.5mm")
            if not ph or not any(ph.startswith(rp.strip().lower()) or rp.strip().lower().startswith(ph) for rp in req_parts):
                return False
            dv = changed[h][1] - changed[h][0]
            for d in deltas:
                k = dv / (d * 0.5)
                if 0.5 <= abs(k) <= 120 and abs(k - round(k)) * abs(d * 0.5) <= 0.02:
                    return True
            return False

        def explainable(h: str) -> bool:
            dv = round(changed[h][1] - changed[h][0], 3)
            return any(abs(dv - r) <= 0.02 for r in reach if abs(r) > 1e-6) or centred_half(h) or same_part_multiple(h)

        stray = [h for h in changed if (info.get(h) or {}).get("view_id") and info[h]["view_id"] not in req_views
                 and not explainable(h)]
        if stray:
            ex = ", ".join(f"{label(h)} {_fmt(changed[h][0])}→{_fmt(changed[h][1])}" for h in stray[:3])
            issues.append({"kind": "ngoai_y", "text": f"{len(stray)} kích thước ở hình chiếu khác cũng bị đổi: {ex}.",
                           "handles": stray})

    ver = rev.get("verification") or {}
    if ver.get("total_checks") and ver.get("passed_checks") is not None and ver["passed_checks"] < ver["total_checks"]:
        issues.append({"kind": "kiem_tra", "text": f"Kiểm tra tự động chỉ đạt {ver['passed_checks']}/{ver['total_checks']} hạng mục."})
    if not changed and not pairs and not notes:
        # Yêu cầu sửa kích thước kiểu tương đối / chỉ nêu số mới ("dài thêm 50", "cao 750") mà không đổi được gì
        try:
            from backend.services.drawing_understanding_service import looks_like_dimension_edit
            if looks_like_dimension_edit(request):
                issues.append({"kind": "chua_doi", "text": "Yêu cầu chưa làm đổi kích thước nào trên bản vẽ."})
        except Exception:
            pass
    return {"ok": not issues, "issues": issues, "notes": notes, "changed_count": len(changed), "request": request}
