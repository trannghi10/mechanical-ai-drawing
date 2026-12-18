"""Kích thước "rời": mũi tên + đường kích thước + chữ số vẽ bằng nét thường, nằm thẳng trong bản vẽ (kích thước đã bị
Explode, hoặc file xuất / sinh từ phần mềm khác không dùng đối tượng DIMENSION).

Nhận dạng thuần hình học, không phụ thuộc tên lớp hay phần mềm tạo file:
- mũi tên: tam giác đặc (SOLID/TRACE, polyline kín 3 đỉnh), mũi hở (2 LINE chung đỉnh, polyline 3 điểm đỉnh ở giữa);
- hai mũi tên cùng một phương đo, chỉ ngược chiều nhau, có đường kích thước phủ kín đoạn giữa hai đỉnh mũi;
- số ghi: chữ gần đường kích thước nhất (cho phép tiền tố/hậu tố ngắn: Ø, R, M, L=, s=, ...);
- chân kích thước: đầu xa của đường dóng (nếu có), rồi bám tới điểm hình thật trên trục đường dóng;
- tỉ lệ hình chiếu: từng kích thước tự tính (DIMLFAC = số ghi / độ dài hình), nên mỗi hình chiếu một tỉ lệ vẫn đúng.
Mỗi kích thước nhận ra được dựng lại thành DIMENSION thật (số ghi giữ nguyên), các nét cũ của nó bị xóa.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

Pt = Tuple[float, float]

# Số ghi: tiền tố ngắn (Ø, R, M, L=, s=, 2x, ...) + số + hậu tố ngắn (mm, °, ...)
_VALUE_TEXT = re.compile(
    r"^\s*(?P<pre>(?:%%[cC]|[ØøΦφ⌀]|[A-Za-z]{1,2}\s*=?|\d+\s*[xX×]\s*)?)\s*"
    r"(?P<num>\d+(?:[.,]\d+)?)\s*(?P<suf>(?:mm|MM|°|%%[dD])?)\s*$"
)


def _sub(a: Pt, b: Pt) -> Pt:
    return (a[0] - b[0], a[1] - b[1])


def _dot(a: Pt, b: Pt) -> float:
    return a[0] * b[0] + a[1] * b[1]


def _cross(a: Pt, b: Pt) -> float:
    return a[0] * b[1] - a[1] * b[0]


def _len(a: Pt) -> float:
    return math.hypot(a[0], a[1])


def _unit(a: Pt) -> Pt:
    n = _len(a)
    return (a[0] / n, a[1] / n) if n > 1e-12 else (0.0, 0.0)


def _xy(v: Any) -> Pt:
    return (float(v[0]), float(v[1]))


def _plain(e: Any) -> str:
    if e.dxftype() == "MTEXT":
        try:
            return e.plain_text()
        except Exception:
            return str(e.text or "")
    return str(e.dxf.get("text", "") or "")


def _text_height(e: Any) -> float:
    try:
        return float(e.dxf.char_height if e.dxftype() == "MTEXT" else e.dxf.height) or 2.5
    except Exception:
        return 2.5


def _segments(e: Any) -> List[Tuple[Pt, Pt]]:
    t = e.dxftype()
    try:
        if t == "LINE":
            return [(_xy(e.dxf.start), _xy(e.dxf.end))]
        if t == "LWPOLYLINE":
            pts = [(float(x), float(y)) for x, y, *_ in e.get_points()]
            segs = list(zip(pts, pts[1:]))
            if e.closed and len(pts) > 2:
                segs.append((pts[-1], pts[0]))
            return segs
    except Exception:
        return []
    return []


def _arrow_from_triangle(pts: List[Pt]) -> Optional[Tuple[Pt, Pt, float]]:
    uniq: List[Pt] = []
    for p in pts:
        if not any(_len(_sub(p, q)) < 1e-6 for q in uniq):
            uniq.append(p)
    if len(uniq) != 3:
        return None
    best = None
    for i in range(3):
        a, b, c = uniq[i], uniq[(i + 1) % 3], uniq[(i + 2) % 3]
        base = _len(_sub(b, c))
        if best is None or base < best[0]:
            best = (base, a, ((b[0] + c[0]) / 2, (b[1] + c[1]) / 2))
    base, tip, mid = best
    d = _sub(tip, mid)
    if _len(d) < 1e-6 or base > _len(d) * 1.5:
        return None
    return tip, _unit(d), _len(d)


def _arrow_from_arms(tip: Pt, a: Pt, b: Pt) -> Optional[Tuple[Pt, Pt, float]]:
    """Mũi hở: hai cánh bằng nhau chung đỉnh, góc giữa hai cánh 8°–100°."""
    la, lb = _len(_sub(a, tip)), _len(_sub(b, tip))
    if la < 1e-6 or lb < 1e-6 or abs(la - lb) > 0.2 * max(la, lb):
        return None
    ua, ub = _unit(_sub(a, tip)), _unit(_sub(b, tip))
    ang = math.degrees(math.acos(max(-1.0, min(1.0, _dot(ua, ub)))))
    if not 8.0 <= ang <= 100.0:
        return None
    back = _unit((ua[0] + ub[0], ua[1] + ub[1]))
    return tip, (-back[0], -back[1]), max(la, lb) * math.cos(math.radians(ang / 2))


def _arrows(entities: List[Any], max_arm: float) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    lines: List[Tuple[Any, Pt, Pt]] = []
    for e in entities:
        t = e.dxftype()
        if t in ("SOLID", "TRACE"):
            a = _arrow_from_triangle([_xy(e.dxf.get(k)) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if e.dxf.hasattr(k)])
            if a and a[2] <= max_arm:
                out.append({"tip": a[0], "dir": a[1], "size": a[2], "ents": [e]})
        elif t == "LWPOLYLINE":
            try:
                pts = [(float(x), float(y)) for x, y, *_ in e.get_points()]
            except Exception:
                continue
            if len(pts) >= 2 and _len(_sub(pts[0], pts[-1])) < 1e-6:
                pts = pts[:-1]
                closed = True
            else:
                closed = bool(e.closed)
            if closed and len(pts) == 3:
                a = _arrow_from_triangle(pts)
            elif not closed and len(pts) == 3:
                a = _arrow_from_arms(pts[1], pts[0], pts[2])
            else:
                a = None
            if a and a[2] <= max_arm:
                out.append({"tip": a[0], "dir": a[1], "size": a[2], "ents": [e]})
        elif t == "LINE":
            p, q = _xy(e.dxf.start), _xy(e.dxf.end)
            if 1e-6 < _len(_sub(p, q)) <= max_arm * 1.2:
                lines.append((e, p, q))
    # Mũi hở bằng 2 LINE chung một đầu
    grid: Dict[Tuple[int, int], List[Tuple[Any, Pt, Pt]]] = defaultdict(list)
    cell = max(max_arm * 1e-3, 1e-4)
    for e, p, q in lines:
        for tip, other in ((p, q), (q, p)):
            grid[(round(tip[0] / cell), round(tip[1] / cell))].append((e, tip, other))
    used = set()
    for key, items in grid.items():
        if len(items) < 2:
            continue
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                (e1, tip, o1), (e2, _, o2) = items[i], items[j]
                if id(e1) in used or id(e2) in used or e1 is e2:
                    continue
                a = _arrow_from_arms(tip, o1, o2)
                if a:
                    out.append({"tip": a[0], "dir": a[1], "size": a[2], "ents": [e1, e2]})
                    used.update((id(e1), id(e2)))
    return out


def find_loose_dimensions(doc: Any, layout: Any) -> List[Dict[str, Any]]:
    """Kích thước thẳng vẽ rời trong layout: [{p1, p2, line_point, angle, value, text, number, ...}]."""
    from ezdxf import bbox

    ents = [e for e in layout if e.dxftype() in ("LINE", "LWPOLYLINE", "SOLID", "TRACE", "TEXT", "MTEXT",
                                                 "CIRCLE", "ARC", "ELLIPSE", "SPLINE", "POLYLINE")]
    texts = []
    for e in ents:
        if e.dxftype() not in ("TEXT", "MTEXT"):
            continue
        raw = _plain(e).strip()
        m = _VALUE_TEXT.match(raw.replace("\\P", " "))
        if not m:
            continue
        try:
            b = bbox.extents([e], fast=True)
        except Exception:
            continue
        if not b.has_data:
            continue
        texts.append({"e": e, "raw": raw, "m": m, "h": _text_height(e),
                      "box": (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)})
    if not texts:
        return []
    hs = sorted(t["h"] for t in texts)
    h_med = hs[len(hs) // 2]
    arrows = _arrows(ents, max_arm=6.0 * h_med)
    if len(arrows) < 2:
        return []
    # đoạn thẳng có thể là đường kích thước / đường dóng (theo từng thực thể)
    seg_index: List[Tuple[Any, Pt, Pt]] = []
    arrow_ents = {id(x) for a in arrows for x in a["ents"]}
    for e in ents:
        if e.dxftype() in ("LINE", "LWPOLYLINE") and id(e) not in arrow_ents:
            segs = _segments(e)
            # chỉ nét một đoạn: đường bao chi tiết (polyline nhiều đoạn) không bao giờ bị coi là đường kích thước
            if len(segs) == 1 and _len(_sub(*segs[0])) > 1e-6:
                seg_index.append((e, segs[0][0], segs[0][1]))

    def covered(t1: Pt, t2: Pt, u: Pt, gap: float) -> Tuple[bool, List[Any]]:
        """Các đoạn thẳng nằm trên trục t1-t2 phủ kín đoạn giữa hai đỉnh mũi (chừa khe cho chữ)."""
        span = _len(_sub(t2, t1))
        tol = max(1e-3, 1e-3 * span)
        ivs, owners = [], []
        for e, p, q in seg_index:
            if abs(_cross(_sub(p, t1), u)) > tol or abs(_cross(_sub(q, t1), u)) > tol:
                continue
            a, b = sorted((_dot(_sub(p, t1), u), _dot(_sub(q, t1), u)))
            if b < -tol or a > span + tol:
                continue
            ivs.append((a, b))
            owners.append(e)
        if not ivs:
            return False, []
        ivs.sort()
        reach, holes = 0.0, 0.0
        for a, b in ivs:
            if a > reach + tol:
                holes += a - reach
            reach = max(reach, b)
        if reach < span - tol:
            holes += span - reach
        return holes <= gap + tol, owners

    # cặp mũi tên -> kích thước ứng viên
    by_axis: List[Dict[str, Any]] = []
    seen_pairs = set()
    for i, a in enumerate(arrows):
        best = None
        for j, b in enumerate(arrows):
            if j == i:
                continue
            axis = _sub(b["tip"], a["tip"])
            span = _len(axis)
            if span < 1e-6:
                continue
            u = _unit(axis)
            if abs(_cross(u, a["dir"])) > 0.03 or abs(_cross(u, b["dir"])) > 0.03 or _dot(a["dir"], b["dir"]) > -0.97:
                continue
            if best is None or span < best[0]:
                best = (span, j, u)
        if best is None:
            continue
        span, j, u = best
        if frozenset((i, j)) in seen_pairs:
            continue
        seen_pairs.add(frozenset((i, j)))
        b = arrows[j]
        ok, owners = covered(a["tip"], b["tip"], u, gap=8.0 * h_med)
        if not ok:
            continue
        by_axis.append({"a": a, "b": b, "u": u, "span": span, "line_ents": owners})
    if not by_axis:
        return []

    def seg_box_dist(box: Tuple[float, float, float, float], p: Pt, q: Pt) -> float:
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        hw, hh = (box[2] - box[0]) / 2, (box[3] - box[1]) / 2
        best = 1e18
        for k in range(21):
            s = k / 20.0
            x, y = p[0] + (q[0] - p[0]) * s, p[1] + (q[1] - p[1]) * s
            dx, dy = max(0.0, abs(x - cx) - hw), max(0.0, abs(y - cy) - hh)
            best = min(best, math.hypot(dx, dy))
        return best

    # gán chữ: mỗi chữ cho đúng một kích thước, gần nhất trước
    cands = []
    for di, d in enumerate(by_axis):
        t1, t2 = d["a"]["tip"], d["b"]["tip"]
        for ti, t in enumerate(texts):
            dist = seg_box_dist(t["box"], t1, t2)
            if dist <= 2.5 * t["h"]:
                cands.append((dist, di, ti))
    cands.sort()
    dim_text: Dict[int, int] = {}
    used_t = set()
    for dist, di, ti in cands:
        if di in dim_text or ti in used_t:
            continue
        dim_text[di] = ti
        used_t.add(ti)

    # điểm hình thật (để bám chân kích thước)
    consumed = set()
    for di in dim_text:
        d = by_axis[di]
        for x in d["a"]["ents"] + d["b"]["ents"] + d["line_ents"]:
            consumed.add(id(x))
    geo_pts: List[Tuple[Pt, bool]] = []
    for e in ents:
        if id(e) in consumed or e.dxftype() in ("TEXT", "MTEXT", "SOLID", "TRACE"):
            continue
        try:
            t = e.dxftype()
            if t in ("CIRCLE", "ARC"):
                c, r = _xy(e.dxf.center), float(e.dxf.radius)
                geo_pts.append((c, True))
                geo_pts.extend(((c[0] + r * math.cos(k * math.pi / 2), c[1] + r * math.sin(k * math.pi / 2)), False)
                               for k in range(4))
                if t == "ARC":
                    geo_pts.append((_xy(e.start_point), False))
                    geo_pts.append((_xy(e.end_point), False))
            elif t in ("LINE", "LWPOLYLINE"):
                for p, q in _segments(e):
                    geo_pts.append((p, False))
                    geo_pts.append((q, False))
        except Exception:
            continue

    out: List[Dict[str, Any]] = []
    ratios = []
    for di, ti in dim_text.items():
        d, t = by_axis[di], texts[ti]
        m = t["m"]
        num = m.group("num").replace(",", ".")
        value = float(num)
        if value <= 0:
            continue
        ratios.append(value / d["span"])
    for di, ti in dim_text.items():
        d, t = by_axis[di], texts[ti]
        m = t["m"]
        num = m.group("num").replace(",", ".")
        value = float(num)
        if value <= 0:
            continue
        r = value / d["span"]
        if not 1e-3 < r < 1e3:
            continue
        letters = bool(re.search(r"[A-Za-z]", m.group("pre") or "")) and "=" not in (m.group("pre") or "")
        if letters and m.group("pre").strip().upper() not in ("M", "R", "D"):
            # chữ kiểu "A01", "P3": chỉ nhận nếu cùng tỉ lệ với kích thước khác
            if sum(1 for q in ratios if abs(q - r) <= 0.005 * r) < 2:
                continue
        u = d["u"]
        n = (-u[1], u[0])
        t1, t2 = d["a"]["tip"], d["b"]["tip"]
        h = t["h"]
        ext_ents: List[Any] = []
        # chỉ xóa đường dóng cùng lớp với mũi tên / đường kích thước (cạnh hình trùng trục đường dóng thì giữ)
        dim_layers = {str(x.dxf.get("layer", "0")) for x in d["a"]["ents"] + d["b"]["ents"] + d["line_ents"]}

        def foot(tip: Pt) -> Pt:
            # đường dóng: đoạn vuông góc phương đo, một đầu sát đỉnh mũi
            far, far_d = None, 0.0
            for e, p, q in seg_index:
                if id(e) in consumed:
                    continue
                v = _unit(_sub(q, p))
                if abs(_dot(v, u)) > 0.02:
                    continue
                if abs(_dot(_sub(p, tip), u)) > max(1e-3, 1e-4 * d["span"]):
                    continue
                dp, dq = _dot(_sub(p, tip), n), _dot(_sub(q, tip), n)
                near, other = (dp, dq) if abs(dp) < abs(dq) else (dq, dp)
                if abs(near) > 3.0 * h or abs(other) > 40.0 * h:
                    continue
                if abs(other) > far_d:
                    far, far_d = (tip[0] + n[0] * other, tip[1] + n[1] * other), abs(other)
                if str(e.dxf.get("layer", "0")) in dim_layers and e.dxftype() in ("LINE", "LWPOLYLINE") \
                        and len(_segments(e)) == 1:
                    ext_ents.append(e)
            base = far or tip
            side = 1.0 if far is None else (1.0 if _dot(_sub(base, tip), n) >= 0 else -1.0)
            # bám tới điểm hình thật trên trục đường dóng (đường dóng hở khe với hình)
            best = None
            reach = max(12.0 * h, 0.5 * d["span"])
            for q, is_c in geo_pts:
                if abs(_dot(_sub(q, base), u)) > max(1e-3, 2e-4 * d["span"]):
                    continue
                dn = _dot(_sub(q, tip), n)
                if far is not None and dn * side < far_d - 1e-6 - 2.0 * h:
                    continue
                if abs(dn) > reach + far_d:
                    continue
                score = (abs(abs(dn) - far_d), 0 if is_c else 1)
                if best is None or score < best[0]:
                    best = (score, q)
            return best[1] if best else base

        f1, f2 = foot(t1), foot(t2)
        if abs(_dot(_sub(f2, f1), u)) < 1e-6:
            continue
        pre, suf = m.group("pre") or "", m.group("suf") or ""
        out.append({
            "p1": f1, "p2": f2, "line_point": t1,
            "angle": math.degrees(math.atan2(u[1], u[0])) % 180.0,
            "value": value, "text": f"{pre}{m.group('num')}{suf}", "number": m.group("num"),
            "text_entity": t["e"], "text_pos": ((t["box"][0] + t["box"][2]) / 2, (t["box"][1] + t["box"][3]) / 2),
            "text_height": h, "arrow_size": max(d["a"]["size"], d["b"]["size"]),
            "layer": str(t["e"].dxf.get("layer", "0") or "0"),
            "entities": d["a"]["ents"] + d["b"]["ents"] + d["line_ents"] + ext_ents + [t["e"]],
        })
    return out


def normalize_loose(doc: Any) -> Dict[str, Any]:
    """Dựng DIMENSION thật cho mọi kích thước rời nhận ra được (layout nào chưa có DIMENSION). {'dimensions': n}."""
    report: Dict[str, Any] = {"dimensions": 0, "layouts": []}
    for layout in list(doc.layouts):
        if any(True for _ in layout.query("DIMENSION")):
            continue
        dims = find_loose_dimensions(doc, layout)
        if not dims:
            continue
        if not doc.dimstyles.has_entry("AI_RECON"):
            ds = doc.dimstyles.new("AI_RECON")
            ds.dxf.dimtad = 1
            ds.dxf.dimzin = 8
            ds.dxf.dimtih = 0
            ds.dxf.dimtoh = 0
        made = 0
        deleted = set()
        for d in dims:
            ang = math.radians(d["angle"])
            u = (math.cos(ang), math.sin(ang))
            p1, p2 = d["p1"], d["p2"]
            meas = abs(_dot(_sub(p2, p1), u))
            if meas < 1e-9:
                continue
            num = d["number"].replace(",", ".")
            dec = len(num.split(".")[1]) if "." in num else 0
            txt = d["text"].replace(d["number"], "<>", 1) if d["text"] != d["number"] else "<>"
            txt = txt.replace("%%c", "%%c").replace("Ø", "%%c").replace("ø", "%%c")
            h = d["text_height"]
            ov = {
                "dimlfac": d["value"] / meas,
                "dimdec": dec,
                "dimzin": 0 if dec else 8,
                "dimtxt": h,
                "dimasz": max(d.get("arrow_size") or 0.0, 0.2 * h),
                "dimexe": 0.5 * h,
                "dimexo": 0.25 * h,
                "dimgap": 0.3 * h,
            }
            layer = d.get("layer") or "0"
            try:
                if not doc.layers.has_entry(layer):
                    doc.layers.add(layer)
                dim = layout.add_linear_dim(base=d["line_point"], p1=p1, p2=p2, angle=d["angle"], text=txt,
                                            dimstyle="AI_RECON", override=ov, dxfattribs={"layer": layer})
                dim.render()
                dim.dimension.dxf.actual_measurement = meas
            except Exception:
                continue
            for e in d["entities"]:
                if id(e) in deleted:
                    continue
                try:
                    layout.delete_entity(e)
                    deleted.add(id(e))
                except Exception:
                    pass
            made += 1
        if made:
            report["dimensions"] += made
            report["layouts"].append({"layout": layout.name, "dimensions": made, "loose": True})
    return report
