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


def _replica_corners(folder: Path, plan_id: Any, before_path: Any, base_id: Any) -> List[Any]:
    """Đỉnh (trước khi sửa) của các nét được chép theo hình nguồn vì là cùng một chi tiết."""
    import json

    try:
        plan = json.loads((folder / "change-plans" / f"{plan_id}.json").read_text(encoding="utf-8"))
        ends = _line_ends(before_path, folder, base_id[:12] if base_id else "original")
    except Exception:
        return []
    return [p for r in ((plan.get("autocad_edit_batch") or {}).get("part_replicas") or [])
            if str(r.get("owner") or "").upper() == "*MODEL_SPACE"
            for pair in r.get("pairs") or [] for p in ends.get(str(pair[1]).upper()) or []]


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
                                              "dec": 4, "lfac": 1.0, "span": None, "circular": True,
                                              "dia": (d.dimtype & 7) == 3, "rad": (d.dimtype & 7) == 4,
                                          "at": [round(float(d.dxf.defpoint[0]), 1), round(float(d.dxf.defpoint[1]), 1)]}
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
        line = None  # toạ độ đường kích thước: các đoạn nối tiếp trên cùng một đường là một chuỗi
        try:
            if (d.dimtype & 7) == 0:
                ang = float(d.dxf.get("angle", 0.0) or 0.0) % 180.0
                ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
                if ax is not None:
                    a2, a3 = float(d.dxf.defpoint2[ax]), float(d.dxf.defpoint3[ax])
                    span = [ax, round(min(a2, a3), 4), round(max(a2, a3), 4)]
                    line = round(float(d.dxf.defpoint[1 - ax]), 2)
        except Exception:
            span = None
        out[str(d.dxf.handle).upper()] = {"measure": meas, "shown": shown, "override": bool(txt and "<>" not in txt),
                                          "dec": dec, "lfac": lfac, "span": span, "line": line,
                                          "at": [round(float(d.dxf.defpoint2[0]), 1), round(float(d.dxf.defpoint2[1]), 1)],
                                          "dia": bool(re.search(r"%%c|[ØøΦφ⌀]|\\U\+00D8", txt, re.I))}
    return out


def _cache_dims(path: Path, folder: Path, tag: str) -> Dict[str, Dict[str, Any]]:
    st = path.stat()
    key = f"{st.st_size}:{int(st.st_mtime)}"
    cache = folder / f"review-dims-v10-{tag}.json"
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


def _line_ends(path: Path, folder: Path, tag: str) -> Dict[str, List[List[float]]]:
    """Đầu mút của mọi nét thẳng / cung / đường gấp khúc trong Model (nhớ đệm theo bản sửa)."""
    cache = folder / f"review-ends-v1-{tag}.json"
    st = path.stat()
    sig = [st.st_mtime_ns, st.st_size]
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if saved.get("sig") == sig:
            return saved["ends"]
    except Exception:
        pass
    import ezdxf
    ends: Dict[str, List[List[float]]] = {}
    for e in ezdxf.readfile(str(path)).modelspace().query("LINE ARC LWPOLYLINE"):
        try:
            if e.dxftype() == "LINE":
                pts = [(e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)]
            elif e.dxftype() == "ARC":
                pts = [(p.x, p.y) for p in (e.start_point, e.end_point)]
            else:
                pts = [(p[0], p[1]) for p in e.get_points("xy")]
        except Exception:
            continue
        if 2 <= len(pts) <= 400:
            ends[str(e.dxf.handle).upper()] = [[round(float(x), 4), round(float(y), 4)] for x, y in pts]
    try:
        cache.write_text(json.dumps({"sig": sig, "ends": ends}), encoding="utf-8")
    except Exception:
        pass
    return ends


def _torn_joints(before: Dict[str, List[List[float]]], after: Dict[str, List[List[float]]]) -> List[Tuple[str, str, float]]:
    """Nét từng nối nhau mà sau khi sửa bị hở: ở điểm nối có nét đã dời, còn đúng một nét bị bỏ lại. Hai nét đứng yên trở lên
    là đường bao của chi tiết khác, vẫn khép kín -> không phải hở."""
    def dist(p: List[float], q: List[float]) -> float:
        return ((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2) ** 0.5

    def on_line(p: List[float], a: List[float], b: List[float]) -> bool:
        ln = dist(a, b)
        return ln > 1e-6 and dist(p, a) + dist(p, b) - ln <= 1e-4 * ln + 1e-3

    after = dict(after)
    for h, pts in before.items():
        new = after.get(h) or []
        if len(pts) == 2 and len(new) == 2 and dist(pts[0], new[1]) + dist(pts[1], new[0]) < dist(pts[0], new[0]) + dist(pts[1], new[1]):
            after[h] = [new[1], new[0]]  # nét vẽ lại theo chiều ngược, đầu nét không dời
    cell = 0.05
    grid: Dict[Tuple[int, int], List[Tuple[str, int]]] = {}
    for h, pts in before.items():
        if len(after.get(h) or ()) == len(pts):
            for i, p in enumerate(pts):
                grid.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append((h, i))
    added = [(u, v) for h, pts in after.items() if h not in before for u, v in zip(pts, pts[1:])]
    out: Dict[Tuple[str, str], float] = {}
    for h, pts in before.items():
        new = after.get(h)
        if len(new or ()) != len(pts):
            continue
        for i, p in enumerate(pts):
            if dist(p, new[i]) < 0.05:
                continue
            kx, ky = int(p[0] // cell), int(p[1] // cell)
            near = {(g, j) for x in (kx - 1, kx, kx + 1) for y in (ky - 1, ky, ky + 1) for g, j in grid.get((x, y), ())
                    if g != h and dist(before[g][j], p) <= 0.03}
            still = {g: j for g, j in near if dist(before[g][j], after[g][j]) < 0.02}
            # Đường bảng sửa đổi dài thêm để chứa DÒNG MỚI (có nét mới vẽ ở đầu mới): dòng cũ đứng yên là đúng
            grown_table = any(on_line(p, u, v) for u, v in zip(new, new[1:])) and any(
                on_line(new[i], u, v) or dist(new[i], u) <= 0.5 or dist(new[i], v) <= 0.5 for u, v in added)
            if len(still) == 1 and not grown_table:
                g = next(iter(still))
                if all(any(on_line(q, u, v) or dist(q, u) <= 0.01 for u, v in zip(new, new[1:])) for q in after[g]):
                    continue  # nét đứng yên nằm trọn trên cạnh vừa dài ra (khung tờ được nới rộng): không có khe hở
                out.setdefault((g, h), round(dist(p, new[i]), 2))
    seen: Dict[str, Tuple[str, str, float]] = {}
    for (g, h), d in out.items():
        seen.setdefault(g, (g, h, d))
    return list(seen.values())


def _chains(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]], in_sheet: Any) -> List[Tuple[int, List[str]]]:
    """Các chuỗi >= 3 đoạn kích thước nối tiếp nhau trên cùng một đường kích thước: (trục, handle theo thứ tự)."""
    rows: Dict[Tuple[int, float], List[Tuple[float, float, str]]] = {}
    for h, b in before.items():
        sp = b.get("span")
        if sp and b.get("line") is not None and sp[2] - sp[1] > 0.5 and (after.get(h) or {}).get("span") and in_sheet(b):
            rows.setdefault((sp[0], round(b["line"], 1)), []).append((sp[1], sp[2], h))
    chains: List[Tuple[int, List[str]]] = []
    for (ax, _line), segs in rows.items():
        segs.sort()
        cur: List[Tuple[float, float, str]] = []
        for s in segs:
            if cur and abs(s[0] - cur[-1][1]) > 0.1:
                if len(cur) >= 3:
                    chains.append((ax, [c[2] for c in cur]))
                cur = []
            cur.append(s)
        if len(cur) >= 3:
            chains.append((ax, [c[2] for c in cur]))
    return chains


def _chain_totals(before: Dict[str, Dict[str, Any]], ax: int, hs: List[str], cands: Any) -> List[str]:
    """Kích thước tổng của chuỗi: cùng trục, cùng hai đầu, nằm sát chuỗi."""
    lo, hi = before[hs[0]]["span"][1], before[hs[-1]]["span"][2]
    q = before[hs[0]]["at"][1 - ax]
    out = []
    for t in cands:
        sp = (before.get(t) or {}).get("span")
        if (t not in hs and sp and sp[0] == ax and abs(sp[1] - lo) <= 0.1 and abs(sp[2] - hi) <= 0.1
                and abs(before[t]["at"][1 - ax] - q) <= 0.6 * (hi - lo)):
            out.append(t)
    return out


def _broken_chains(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]], changed: Dict[str, Tuple[float, float]],
                   in_sheet: Any, pairs: Any = ()) -> List[Tuple[str, List[str]]]:
    """Chuỗi đoạn nối tiếp (54|220|220|220|220|54 = 988) sau khi sửa phải còn nối tiếp, còn cùng hai đầu với tổng của nó,
    các bước lỗ vốn bằng nhau phải vẫn bằng nhau, và tổng không được đổi NGƯỢC chiều với yêu cầu."""
    out: List[Tuple[str, List[str]]] = []
    big = [b - a for a, b in pairs if a >= 80.0 and abs(b - a) > 1.0]
    small = sum(abs(b - a) for a, b in pairs if a < 80.0)
    way = 1.0 if big and min(big) > 0 else (-1.0 if big and max(big) < 0 else 0.0)
    for ax, hs in _chains(before, after, in_sheet):
        lo, hi = before[hs[0]]["span"][1], before[hs[-1]]["span"][2]
        lo2, hi2 = after[hs[0]]["span"][1], after[hs[-1]]["span"][2]
        for t in _chain_totals(before, ax, hs, changed):
            sp, sp2 = before[t]["span"], (after.get(t) or {}).get("span")
            if not sp2:
                continue
            grew = changed[t][1] - changed[t][0]
            if way and grew * way < -(small + 1.0) and not any(abs(changed[t][0] - a) <= 0.05 for a, _b in pairs):
                # Đổi 988 thành 800 mà thanh ngắn 481.5 lại dài ra 606.5: kéo nhầm chiều dài bằng lệnh của chi tiết khác
                out.append((f"Tổng {_fmt(round(changed[t][0], 2))} đổi thành {_fmt(round(changed[t][1], 2))}, ngược chiều với yêu cầu.", [t] + hs))
                break
            if abs((hi2 - lo2) - (sp2[2] - sp2[1])) > 0.1:
                out.append((f"Tổng {_fmt(round(sp[2] - sp[1], 2))} đã thành {_fmt(round(sp2[2] - sp2[1], 2))} nhưng chuỗi {len(hs)} đoạn bên trong "
                            f"vẫn cộng ra {_fmt(round(hi2 - lo2, 2))}.", hs))
                break
        inner = [before[h]["span"][2] - before[h]["span"][1] for h in hs[1:-1]]
        if len(inner) >= 3 and max(inner) - min(inner) <= 0.12 and abs((hi2 - lo2) - (hi - lo)) > 0.1:
            now = [after[h]["span"][2] - after[h]["span"][1] for h in hs[1:-1]]
            # Người dùng đòi đổi riêng một bước lỗ (220 thành 221 ở khoảng thứ nhất): không đều là đúng ý
            asked = any(abs(o - inner[0]) <= 0.05 and any(abs(v - w) <= 0.05 for v in now) for o, w in pairs)
            if max(now) - min(now) > 0.12 and not asked:
                out.append((f"Hàng lỗ chia đều {_fmt(round(inner[0], 2))} không còn đều sau khi sửa: "
                            f"{' | '.join(_fmt(round(v, 2)) for v in now[:6])}.", hs[1:-1]))
    return out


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

    def shows(x: Dict[str, Any], v: float, value: float) -> bool:
        """Kích thước ghi số `value`: số đo khớp, hoặc chữ ghi (vd "711±1" cho nét đo 711.3) có đúng số đó."""
        if abs(v - value) <= 0.05:
            return True
        if abs(v - value) > max(1.0, 0.005 * abs(value)):
            return False
        txt = str(x.get("shown") or x.get("override") or "")
        return any(abs(float(t) - value) <= 0.05 for t in re.findall(r"\d+(?:\.\d+)?", txt))

    places: List[Dict[str, Any]] = []
    try:
        plan_id = re.sub(r"[^0-9a-fA-F]", "", str(rev.get("plan_id") or ""))
        plan_file = folder / "change-plans" / f"{plan_id}.json"
        if plan_id and plan_file.is_file():
            places = list(json.loads(plan_file.read_text(encoding="utf-8")).get("measured_places") or [])
    except Exception:
        places = []
    drawn: List[Any] = []

    def measured_of(value: float) -> List[Dict[str, Any]]:
        return [s for s in places if abs(float(s.get("value") or 0.0) - value) <= 1e-3]

    def remeasure(s: Dict[str, Any], new: float) -> str:
        """Mô tả sai lệch của một chỗ không ghi số; chuỗi rỗng nếu nét vẽ đã đúng (hoặc chỗ đó không lần theo nét được)."""
        from backend.services.geometry_measure_service import half_moved, measure_after

        if not drawn:
            import ezdxf

            drawn.extend([ezdxf.readfile(str(before_path)), ezdxf.readfile(str(after_path))])
        real = measure_after(drawn[0], drawn[1], dict(s, want=new))
        if real is None:
            return ""
        if abs(real - new) > max(0.06, 0.004 * new):
            return f"nét vẽ đang dài {_fmt(round(real, 2))} mm"
        return "chỉ một phần nét của mép được dời, hình bị lệch" if half_moved(drawn[0], drawn[1], s) else ""

    notes: List[str] = []
    direct_groups: Dict[Tuple[float, float], set] = {}
    for old, new in pairs:
        hits = [h for h, (o, n) in changed.items()
                if shows(before[h], o, old) and shows(after[h], n, new)]
        direct_groups[(old, new)] = {str((info.get(h) or {}).get("group") or "") for h in hits} - {""}
        if not hits and not shown_on_drawing(old) and measured_of(old):
            # Bản vẽ không ghi số này, AI đã đo nét vẽ để tìm chỗ: soát bằng cách đo lại chính nét vẽ đó sau khi sửa
            wrong = [w for w in (remeasure(s, new) for s in measured_of(old)) if w]
            if wrong:
                issues.append({"kind": "chua_doi", "text": f"{len(wrong)}/{len(measured_of(old))} chỗ dài {_fmt(old)} mm (bản vẽ không ghi số) "
                                                           f"chưa thành {_fmt(new)} mm: {wrong[0]}."})
            else:
                notes.append(f"Bản vẽ không ghi số {_fmt(old)} mm: AI đã đo nét vẽ, sửa {len(measured_of(old))} chỗ thành {_fmt(new)} mm.")
            continue
        if not hits and not shown_on_drawing(old):
            # Số cũ không có trên bản vẽ: bộ lập kế hoạch đã báo bỏ qua cặp này — không phải lỗi sửa.
            notes.append(f"Bản vẽ không có kích thước nào đang ghi {_fmt(old)} mm nên không đổi {_fmt(old)} thành {_fmt(new)}.")
            continue
        if not hits:
            issues.append({
                "kind": "chua_doi",
                "text": f"Yêu cầu đổi {_fmt(old)} thành {_fmt(new)} chưa làm đổi kích thước nào trên bản vẽ.",
            })

    # Nét hình bị hở ở chỗ nối (số đúng nhưng hình rách)
    try:
        ends_after = _line_ends(after_path, folder, rid[:12])
        torn = _torn_joints(_line_ends(before_path, folder, base_id[:12] if base_id else "original"), ends_after)
    except Exception:
        torn = []

    def visible_gap(g: str, gap: float) -> bool:
        # dưới 1 mm, hoặc mẩu cung bo dài chưa tới 1 mm bị lệch nhẹ: không nhìn ra trên bản vẽ
        pts = ends_after.get(g) or [[0.0, 0.0]]
        size = max(abs(p[0] - pts[0][0]) + abs(p[1] - pts[0][1]) for p in pts)
        return gap >= 1.0 and (gap >= 2.0 or size >= 1.0)
    torn = [t for t in torn if visible_gap(t[0], t[2])]
    if torn:
        issues.append({"kind": "net_ho", "text": f"{len(torn)} nét hình bị hở ở chỗ nối sau khi sửa (hở tới "
                                                 f"{_fmt(max(d for _, _, d in torn))} mm).",
                       "handles": [g for g, _, _ in torn]})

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

        discs: List[Any] = []

        def on_one_disc(a: Any, b: Any) -> bool:
            """Có thật một hình tròn mà hai số đo này cùng ôm (dù AI gọi là chiều rộng / chiều sâu)."""
            if not discs:
                try:
                    import ezdxf

                    from backend.services.autonomous_dwg_pipeline import _round_shapes
                    discs.append(_round_shapes(ezdxf.readfile(str(before_path)).modelspace()))
                except Exception:
                    discs.append([])
            return any(abs((c[1], c[2])[s[0]] - (s2 + s1) / 2.0) <= 0.02 * c[3] + 0.1 and abs((c[1], c[2])[o[0]] - (o[1] + o[2]) / 2.0) <= 0.02 * c[3] + 0.1
                       and abs(2 * c[3] - (s2 - s1)) <= 0.02 * c[3] + 0.1
                       for s, o in ((a, b),) for s1, s2 in ((s[1], s[2]),) for c in discs[0])

        def same_disc(h: str) -> bool:
            """Số đo dọc và số đo ngang của cùng một vòng tròn: đổi cùng nhau là đúng."""
            b = before.get(h) or {}
            sp, at = b.get("span"), b.get("at")
            for t in target:
                bt = before.get(t) or {}
                tp, ta = bt.get("span"), bt.get("at")
                if not (sp and at and tp and ta) or tp[0] == sp[0] or abs((tp[2] - tp[1]) - (sp[2] - sp[1])) > 0.05 + 0.002 * (sp[2] - sp[1]):
                    continue
                pad = 0.3 * (tp[2] - tp[1])
                if ((any("kính" in str((info.get(k) or {}).get("feature") or "").lower() for k in (h, t)) or on_one_disc(sp, tp))
                        and tp[1] - pad <= at[tp[0]] <= tp[2] + pad and sp[1] - pad <= ta[sp[0]] <= sp[2] + pad):
                    return True
            return False

        wrong = [h for h, (o, n) in changed.items()
                 if abs(o - old) <= 0.05 and abs(n - new) <= 0.05 and h not in target and not same_extent(h) and not same_disc(h)]
        if wrong:
            # Chân kích thước nằm trên bản sao CÙNG chi tiết ở tờ khác (nhận theo hình dạng): đổi theo là đúng dù AI gọi tên khác
            copies = _replica_corners(folder, rev.get("plan_id"), before_path, base_id)
            wrong = [h for h in wrong if not any(abs(c[0] - at[0]) <= 0.1 and abs(c[1] - at[1]) <= 0.1
                                                 for at in [(before.get(h) or {}).get("at") or (1e18, 1e18)] for c in copies)]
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

    # 2b) Vành đổi đường kính mà tờ vẽ cung chỉ ghi bán kính vẫn đứng yên (Ø1038 → Ø850 nhưng Vòng la vẫn R519)
    lag: List[str] = []
    try:
        frames = [t["bbox"][:4] for t in storage.load_fresh_sheets(document_id) if len(t.get("bbox") or []) >= 4]
    except Exception:
        frames = []

    def in_sheet(b: Dict[str, Any]) -> bool:
        """Hình nháp / bản cũ vẽ ngoài mọi khung tờ không thuộc bộ bản vẽ, không đòi phải đổi."""
        at = b.get("at")
        return bool(at) and any(f[0] <= at[0] <= f[2] and f[1] <= at[1] <= f[3] for f in frames)

    for o, n in changed.values():
        if o < 160 or abs(n - o) < 1.0 or not any(abs(o - a) <= 0.05 and abs(n - b) <= 0.05 for a, b in pairs) and not any(
                before[t].get("dia") and changed[t] == (o, n) for t in changed):
            continue
        for h, b in before.items():
            if b.get("rad") and in_sheet(b) and h in after and h not in changed and h not in lag and abs(b["measure"] - o * 0.5) <= 0.05:
                lag.append(h)
    if lag:
        issues.append({"kind": "sot", "text": f"Còn {len(lag)} bán kính của vành ({', '.join('R' + _fmt(before[h]['measure']) for h in lag[:3])}) "
                       "chưa đổi theo đường kính đã đổi.", "handles": lag})

    # 2c) Chuỗi kích thước không còn khớp: tổng đã 800 mà chuỗi lỗ vẫn cộng ra 988, hoặc hàng lỗ chia đều bị dồn vào một ô
    for text, hs in _broken_chains(before, after, changed, in_sheet, pairs):
        issues.append({"kind": "chuoi_lech", "text": text, "handles": hs})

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
        # dây cung giữa hai lỗ trên vành co theo tỉ lệ của vành (239.5 → 189.41): số lẻ là đúng, không phải hình lệch
        chord = o_val > 0 and any((before[t].get("dia") or before[t].get("rad")) and changed[t][0] >= 160 and
                                  abs(n_val / o_val - changed[t][1] / changed[t][0]) <= 0.012 for t in changed)
        if chord and abs(n_val - round(n_val)) > 0.005:
            continue
        if ndec(sh) > keep and 1e-6 < abs(sh - round(sh, keep)) < 0.02:
            ragged.append(h)
    if ragged:
        examples = ", ".join(f"{label(h)} ghi {_fmt(after[h]['shown'])}" for h in ragged[:3])
        issues.append({"kind": "so_le", "text": f"{len(ragged)} kích thước ghi số lẻ do hình lệch vài phần nghìn mm "
                       f"(không đúng số yêu cầu): {examples}.", "handles": ragged})

    # 4) Đổi ở hình chiếu không có chỗ nào được yêu cầu
    if info and pairs:
        req_views = {str((info.get(h) or {}).get("view_id") or "") for h, (o, n) in changed.items()
                     if any(shows(before[h], o, a) and shows(after[h], n, b) for a, b in pairs)}
        # Đổi kéo theo hợp lý = độ thay đổi ghép được từ các độ thay đổi được yêu cầu (vd tổng 14→16 = 2×0.5 + 1,
        # chân 9→8.5 = -0.5 khi giữ tổng). Chỉ báo những chỗ đổi mà không giải thích được.
        deltas = [round(b - a, 3) for a, b in pairs if abs(b - a) > 1e-6]
        # Số ghi làm tròn (ghi 711, đo 711.3): lượng hình thực sự dời là 720 - 711.3 = 8.7, không phải 9.
        for h, (o, n) in changed.items():
            if any(abs(o - a) > 0.05 and shows(before[h], o, a) and shows(after[h], n, b) for a, b in pairs):
                dv_real = round(n - o, 3)
                if abs(dv_real) > 1e-6 and all(abs(dv_real - x) > 0.02 for x in deltas):
                    deltas.append(dv_real)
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

        # Đổi đường kính vành: bán kính đổi nửa độ, dây cung giữa các lỗ trên vành co theo đúng tỉ lệ của vành
        dia = [(o, n) for t, (o, n) in changed.items() if before[t].get("dia") and o > 0
               and any(abs((n - o) - r) <= 0.02 for r in reach if abs(r) > 1e-6)]
        dia_ratio = [n / o for o, n in dia]
        rad_ratio = [n / o for t, (o, n) in changed.items() if before[t].get("rad") and o >= 80]

        def ring_consequence(h: str) -> bool:
            o, n = changed[h]
            # lỗ gần đầu cung: khoảng cách từ trục co theo tỉ lệ vành, đầu cung cách trục cố định <= 15 mm (35.15 - 5 = 30.15)
            if 0 < o <= 120 and any(abs((o + s) * k - s - n) <= 0.012 * (o + abs(s)) for k in rad_ratio for s in (-15.0, -10.0, -5.0, 0.0, 5.0, 10.0, 15.0)):
                return True
            if not dia or o <= 0:
                return False
            return (min(dia_ratio) - 0.002 <= n / o <= max(dia_ratio) + 0.002
                    or any(abs((n - o) - (dn - do) * 0.5) <= 0.05 for do, dn in dia))

        same_change: Dict[Tuple[float, float], int] = {}
        for o, n in changed.values():
            same_change[(round(o, 1), round(n, 1))] = same_change.get((round(o, 1), round(n, 1)), 0) + 1

        def even_pitch(h: str) -> bool:
            """Hàng lỗ chia đều: tổng đổi 188 chia cho 4 bước lỗ, mỗi bước 220 -> 173."""
            o, n = changed[h]
            cnt = same_change[(round(o, 1), round(n, 1))]
            return any(abs((n - o) * m - d) <= 0.05 for m in range(3, min(cnt, 40) + 1) for d in deltas)

        try:
            batch = json.loads((folder / "change-plans" / f"{rev.get('plan_id')}.json").read_text(encoding="utf-8")).get("autocad_edit_batch") or {}
            margins = {str(h).upper() for h in batch.get("nesting_margin_dims") or []}
        except Exception:
            margins = set()
        links = [(hs, _chain_totals(before, ax, hs, changed)) for ax, hs in _chains(before, after, lambda _b: True)]

        def chain_remainder(h: str) -> bool:
            """Đoạn nhận phần còn lại của chuỗi: tổng 481.5 -> 387.5, bước lỗ 220 -> 173, còn lại 207.5 -> 160.5."""
            for hs, totals in links:
                if h not in hs or not totals or not explainable(totals[0], False):
                    continue
                inner = [round(changed[s][1] - changed[s][0], 2) if s in changed else 0.0 for s in hs[1:-1]]
                if (h in hs[1:-1] and max(inner) - min(inner) <= 0.02 and hs[0] not in changed and hs[-1] not in changed
                        and abs(sum(inner) - (changed[totals[0]][1] - changed[totals[0]][0])) <= 0.05):
                    return True  # 155 | 740 | 740 | 155: mép giữ nguyên, bước lỗ chia đều phần tổng dài thêm
                if all(explainable(s, False) for s in hs if s != h and s in changed):
                    left = sum(changed[s][1] - changed[s][0] for s in hs if s in changed)
                    if abs(changed[totals[0]][1] - changed[totals[0]][0] - left) <= 0.05:
                        return True
            return False

        def explainable(h: str, chain: bool = True) -> bool:
            if h in margins or ring_consequence(h) or even_pitch(h) or (chain and chain_remainder(h)):
                return True
            dv = round(changed[h][1] - changed[h][0], 3)
            return any(abs(dv - r) <= 0.02 for r in reach if abs(r) > 1e-6) or centred_half(h) or same_part_multiple(h)

        # Cùng thay đổi (R298.5 → R314.9) đã xảy ra ở hình chiếu có số được yêu cầu: đó là hệ quả hình học, hình chiếu khác
        # của cùng chi tiết phải đổi y như vậy.
        synced = [changed[t] for t in changed if (info.get(t) or {}).get("view_id") in req_views]

        def mirrors_requested_view(h: str) -> bool:
            o, n = changed[h]
            return any(abs(o - so) <= 0.05 and abs(n - sn) <= 0.05 for so, sn in synced)

        stray = [h for h in changed if (info.get(h) or {}).get("view_id") and info[h]["view_id"] not in req_views
                 and not explainable(h) and not mirrors_requested_view(h)]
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
