"""Tìm chỗ cần sửa bằng cách ĐO NÉT VẼ khi bản vẽ không ghi số.

Bộ lập kế hoạch bám vào đối tượng kích thước (DIMENSION). Khi người dùng nêu một số không được ghi ở đâu cả ("đổi 38 thành 40" mà bản
vẽ chỉ vẽ hình), module này đo hình trên từng hình chiếu, tìm đúng chỗ có kích thước đó rồi dựng "kích thước tạm" tại chỗ ấy:

1. measure_request(): đo nét -> danh sách chỗ khớp số cũ (bề rộng/cao của chi tiết, bề dày thanh, đường kính tròn...).
2. materialize(): chép DWG nguồn, plugin thêm kích thước tạm vào bản chép. Toàn bộ quy trình lập kế hoạch / sửa chạy như bản vẽ có số.
3. Plugin gỡ kích thước tạm khi sửa xong, bản vẽ trả về giữ đúng cách trình bày ban đầu.

Không đoán: số cũ khớp nhiều chi tiết khác nhau mà câu yêu cầu không nêu tên thì trả về danh sách chỗ khớp để hỏi lại.
"""
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import re
import shutil
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

Pt = Tuple[float, float]
Box = Tuple[float, float, float, float]
Seg = Tuple[Pt, Pt]
_TOL = 0.06
_KEEP = 4
_SHAPES = ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE")


class _Piece:
    __slots__ = ("handle", "segs", "box", "circle", "kind")

    def __init__(self, handle: str, segs: List[Seg], circle: Optional[Tuple[float, float, float]], kind: str):
        self.handle, self.segs, self.circle, self.kind = handle, segs, circle, kind
        xs = [p[0] for s in segs for p in s]
        ys = [p[1] for s in segs for p in s]
        self.box: Box = (min(xs), min(ys), max(xs), max(ys))


def _pieces_of(ent: Any, handle: str) -> List[_Piece]:
    t = ent.dxftype()
    try:
        if t == "LINE":
            a, b = ent.dxf.start, ent.dxf.end
            return [_Piece(handle, [((a.x, a.y), (b.x, b.y))], None, t)]
        if t == "CIRCLE":
            c, r = ent.dxf.center, float(ent.dxf.radius)
            q = [(c.x + r, c.y), (c.x, c.y + r), (c.x - r, c.y), (c.x, c.y - r)]
            return [_Piece(handle, list(zip(q, q[1:] + q[:1])), (c.x, c.y, r), t)]
        from ezdxf import path as ezpath

        pts = [(v.x, v.y) for v in ezpath.make_path(ent).flattening(distance=0.02, segments=6)]
        segs = [(p, q) for p, q in zip(pts, pts[1:]) if p != q]
        return [_Piece(handle, segs, None, t)] if segs else []
    except Exception:
        return []


def _collect(doc: Any) -> List[_Piece]:
    """Nét thân của chi tiết trong model space (kể cả nét nằm trong block); bỏ đường tâm, khung tên."""
    from backend.services.autonomous_dwg_pipeline import _is_axis_line, _is_title_block_or_border_insert

    out: List[_Piece] = []

    def nested(ins: Any, handle: str, depth: int) -> None:
        try:
            subs = list(ins.virtual_entities())
        except Exception:
            return
        for v in subs:
            if v.dxftype() == "INSERT":
                if depth < 3:
                    nested(v, handle, depth + 1)
            elif v.dxftype() in _SHAPES and not _is_axis_line(v, doc):
                out.extend(_pieces_of(v, handle))

    for e in doc.modelspace():
        t = e.dxftype()
        if e.dxf.get("invisible", 0) or str(e.dxf.get("layer") or "").upper() == "DEFPOINTS":
            continue
        h = str(e.dxf.handle).upper()
        if t in _SHAPES:
            if not _is_axis_line(e, doc):
                out.extend(_pieces_of(e, h))
        elif t == "INSERT":
            name = str(e.dxf.get("name") or "")
            if not _is_title_block_or_border_insert(doc, e, name):
                nested(e, h, 0)
    return out


def _bodies(pieces: List[_Piece]) -> List[List[_Piece]]:
    """Gom nét chạm nhau thành từng khối hình (mỗi chi tiết trên một hình chiếu)."""
    parent = list(range(len(pieces)))

    def find(k: int) -> int:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    if not pieces:
        return []
    # Ô lưới theo độ dày đặc của nét (mỗi nét rơi vào vài ô): hình nhiều nét li ti không dồn hết vào một ô
    total = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for p in pieces for a, b in p.segs)
    cell = max(0.4, total / (3.0 * sum(len(p.segs) for p in pieces)))
    grid: Dict[Tuple[int, int], List[Tuple[int, Seg]]] = {}
    asked: Dict[Tuple[int, int], int] = {}
    pad = 0.101
    for i, p in enumerate(pieces):
        for a, b in p.segs:
            # mọi ô mà dải rộng 0.1 quanh nét đi qua: tra một điểm chỉ cần xem đúng ô chứa nó
            lo, hi = (a, b) if a[0] <= b[0] else (b, a)
            run = hi[0] - lo[0]
            for ix in range(int(math.floor((lo[0] - pad) / cell)), int(math.floor((hi[0] + pad) / cell)) + 1):
                if run <= 1e-9:
                    ya, yb = lo[1], hi[1]
                else:
                    t0 = min(1.0, max(0.0, (ix * cell - pad - lo[0]) / run))
                    t1 = min(1.0, max(0.0, ((ix + 1) * cell + pad - lo[0]) / run))
                    ya, yb = lo[1] + (hi[1] - lo[1]) * t0, lo[1] + (hi[1] - lo[1]) * t1
                if ya > yb:
                    ya, yb = yb, ya
                for iy in range(int(math.floor((ya - pad) / cell)), int(math.floor((yb + pad) / cell)) + 1):
                    grid.setdefault((ix, iy), []).append((i, (a, b)))
    for i, p in enumerate(pieces):
        ends = {p.segs[0][0], p.segs[-1][1]} if p.kind not in ("LWPOLYLINE", "POLYLINE") else {q for s in p.segs for q in s}
        for x, y in ends:
            at = (int(math.floor(x / cell)), int(math.floor(y / cell)))
            near = grid.get(at, ())
            if len(near) > 8:
                # ô dày đặc nét mà mọi nét đã thuộc một khối thì khỏi so nữa; dò lại ở lần tra thứ 1, 2, 4, 8...
                seen = asked.get(at, 0)
                if seen < 0:
                    continue
                asked[at] = seen + 1
                if seen & (seen - 1) == 0 and len({find(j) for j in {j for j, _ in near}}) == 1:
                    asked[at] = -1
                    continue
            for j, (a, b) in near:
                if j == i:
                    continue
                dx, dy = b[0] - a[0], b[1] - a[1]
                l2 = dx * dx + dy * dy
                t = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((x - a[0]) * dx + (y - a[1]) * dy) / l2))
                if math.hypot(x - a[0] - t * dx, y - a[1] - t * dy) <= 0.1:
                    parent[find(i)] = find(j)
    groups: Dict[int, List[_Piece]] = {}
    for i, p in enumerate(pieces):
        groups.setdefault(find(i), []).append(p)
    return list(groups.values())


def _box(pieces: List[_Piece]) -> Box:
    return (min(p.box[0] for p in pieces), min(p.box[1] for p in pieces), max(p.box[2] for p in pieces), max(p.box[3] for p in pieces))


def _is_axonometric(body: List[_Piece]) -> bool:
    """Hình trục đo (3D): cạnh thân nghiêng 30/150 độ hoặc elip, không đo thẳng ra kích thước thật được."""
    slanted = flat = 0.0
    ell = 0
    for p in body:
        if p.kind == "ELLIPSE":
            ell += 1
        for a, b in p.segs if p.kind in ("LINE", "LWPOLYLINE", "POLYLINE") else ():
            ln = math.hypot(b[0] - a[0], b[1] - a[1])
            if ln < 0.5:
                continue
            ang = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])) % 180.0
            if min(ang, 180.0 - ang) <= 0.2:
                flat += ln
            elif min(abs(ang - 30.0), abs(ang - 150.0)) <= 0.6:
                slanted += ln
    return slanted > 2.0 * flat and slanted > 0.0 or (ell >= 2 and slanted > flat)


def _axis_segments(body: List[_Piece], ax: int) -> List[Tuple[float, float, float]]:
    """Cạnh thẳng song song trục ax: (toạ độ vuông góc, đầu nhỏ, đầu lớn)."""
    out = []
    for p in body:
        if p.kind not in ("LINE", "LWPOLYLINE", "POLYLINE"):
            continue
        for a, b in p.segs:
            if abs(a[1 - ax] - b[1 - ax]) <= 0.01 and abs(a[ax] - b[ax]) > 0.05:
                out.append((a[1 - ax], min(a[ax], b[ax]), max(a[ax], b[ax])))
    return out


def _spans(body: List[_Piece], ax: int, size: float, tol: float = _TOL) -> List[Dict[str, Any]]:
    """Những chỗ trên khối hình có bề rộng `size` theo trục ax."""
    hits: Dict[Tuple[float, float], Dict[str, Any]] = {}

    def add(lo: float, hi: float, at_lo: float, at_hi: float, how: str, rank: int) -> None:
        for k, h in hits.items():
            if abs(k[0] - lo) <= 0.1 and abs(k[1] - hi) <= 0.1:
                if rank > h["rank"]:
                    h.update(how=how, rank=rank)
                return
        p1, p2 = ((lo, at_lo), (hi, at_hi)) if ax == 0 else ((at_lo, lo), (at_hi, hi))
        hits[(lo, hi)] = {"kind": "linear", "axis": ax, "p1": p1, "p2": p2, "how": how, "rank": rank}

    bb = _box(body)
    along = _axis_segments(body, ax)
    across = _axis_segments(body, 1 - ax)
    if abs(bb[ax + 2] - bb[ax] - size) <= tol:
        def foot(edge: float) -> float:
            cs = [(lo + hi) * 0.5 for perp, lo, hi in across if abs(perp - edge) <= 0.05]
            pts = [q[1 - ax] for p in body for s in p.segs for q in s if abs(q[ax] - edge) <= 0.05]
            return cs[0] if cs else (pts[0] if pts else (bb[1 - ax] + bb[3 - ax]) * 0.5)
        add(bb[ax], bb[ax + 2], foot(bb[ax]), foot(bb[ax + 2]), "bao", 3)
    # Cạnh nối hai mép (cả khi cạnh bị chia thành nhiều đoạn liền nhau)
    along.sort()
    runs: List[List[float]] = []
    for perp, lo, hi in along:
        if abs(hi - lo - size) <= tol:
            add(lo, hi, perp, perp, "canh", 3)
        if runs and abs(runs[-1][0] - perp) <= 0.02 and lo <= runs[-1][2] + 0.05:
            runs[-1][2] = max(runs[-1][2], hi)
        else:
            runs.append([perp, lo, hi])
    for perp, lo, hi in runs:
        if abs(hi - lo - size) <= tol:
            add(lo, hi, perp, perp, "canh", 3)
    # Hai mép song song cách nhau đúng số cũ và nhìn thấy nhau trên đoạn đủ dài (bề dày / bề rộng thanh)
    across.sort()
    for x0, lo0, hi0 in across:
        for x1, lo1, hi1 in across[bisect.bisect_left(across, (x0 + size - tol,)):]:
            if x1 - x0 > size + tol:
                break
            common = min(hi0, hi1) - max(lo0, lo1)
            if common >= max(0.5 * size, 0.6 * min(hi0 - lo0, hi1 - lo1)):
                mid = (min(hi0, hi1) + max(lo0, lo1)) * 0.5
                add(x0, x1, mid, mid, "hai mep", 2)
    return list(hits.values())


def _views(bodies: List[List[_Piece]]) -> List[List[List[_Piece]]]:
    """Gom các khối hình chồng lên nhau (biên dạng + lỗ, rãnh, chi tiết lắp bên trong) thành từng hình chiếu."""
    left = sorted(((_box(b), b) for b in bodies), key=lambda x: -(x[0][2] - x[0][0]) * (x[0][3] - x[0][1]))
    out: List[List[Any]] = []
    for b, body in left:
        for v in out:
            o = v[0]
            if b[0] <= o[2] + 0.1 and o[0] <= b[2] + 0.1 and b[1] <= o[3] + 0.1 and o[1] <= b[3] + 0.1:
                v[0] = (min(b[0], o[0]), min(b[1], o[1]), max(b[2], o[2]), max(b[3], o[3]))
                v[1].append(body)
                break
        else:
            out.append([b, [body]])
    return [v[1] for v in out]


def _gaps(view: List[List[_Piece]], ax: int, size: float, tol: float = _TOL, edges_only: bool = False) -> List[Dict[str, Any]]:
    """Khoảng cách giữa hai tâm lỗ, tâm lỗ tới mép, hoặc hai mép của hai khối khác nhau trong cùng hình chiếu."""
    marks: List[Tuple[float, float, float, bool]] = []  # vị trí theo ax, khoảng theo trục kia, là tâm lỗ
    for body in view:
        for p in body:
            if p.circle:
                marks.append((p.circle[ax], p.circle[1 - ax], p.circle[1 - ax], True))
        b = _box(body)
        closed = max(b[2] - b[0], b[3] - b[1]) <= 60.0 and any(p.kind == "ARC" for p in body)
        if closed:  # rãnh, lỗ dài: đo theo tâm
            marks.append(((b[ax] + b[ax + 2]) * 0.5, (b[1 - ax] + b[3 - ax]) * 0.5, (b[1 - ax] + b[3 - ax]) * 0.5, True))
        marks += [(perp, lo, hi, False) for perp, lo, hi in _axis_segments(body, 1 - ax)]
    marks = sorted(set(marks))
    best: Dict[Tuple[float, float], Tuple[float, Dict[str, Any]]] = {}
    for m in marks:
        for n in marks[bisect.bisect_left(marks, (m[0] + size - tol,)):]:
            if n[0] - m[0] > size + tol:
                break
            apart = max(m[1], n[1]) - min(m[2], n[2])  # <= 0: nhìn thấy nhau theo phương đo
            if m[3] and n[3] and apart > 0.1:
                continue  # hai lỗ khác hàng
            if apart > (0.0 if edges_only else size) or edges_only and (m[3] or n[3]):
                continue  # xa nhau theo phương kia hơn cả khoảng đo: trùng số tình cờ
            y0, y1 = (m[1] + m[2]) * 0.5, (n[1] + n[2]) * 0.5
            p1, p2 = ((m[0], y0), (n[0], y1)) if ax == 0 else ((y0, m[0]), (y1, n[0]))
            f = {"kind": "linear", "axis": ax, "p1": p1, "p2": p2, "how": "tam lo" if m[3] or n[3] else "hai khoi", "rank": 1,
                 "holes": int(m[3]) + int(n[3]), "apart": round(max(0.0, apart), 3), "band": (max(m[1], n[1]), min(m[2], n[2]))}
            key = (round(m[0], 1), round(n[0], 1))
            cost = max(0.0, apart) - 1e3 * f["holes"]
            if key not in best or cost < best[key][0]:
                best[key] = (cost, f)
    return [f for _, f in best.values()]


def _circles(body: List[_Piece], size: float, radius: bool, tol: float = _TOL) -> List[Dict[str, Any]]:
    out, seen = [], set()
    for p in body:
        if p.circle is None:
            continue
        x, y, r = p.circle
        if abs((r if radius else 2.0 * r) - size) > tol:
            continue
        key = (round(x, 1), round(y, 1))
        if key not in seen:
            seen.add(key)
            out.append({"kind": "radius" if radius else "diameter", "center": (x, y), "r": r, "how": "tron", "rank": 3})
    return out


def _words(text: str) -> Set[str]:
    from backend.services.drawing_understanding_service import _STOP, _norm

    skip = {"do", "day", "chieu", "cao", "dai", "rong", "ngang", "duong", "kinh", "ban", "phi", "kich", "thuoc", "khoang", "cach", "tong",
            "the", "ban", "ve", "to", "mm", "so", "chi", "tiet", "be", "moi", "tat", "ca", "toan", "bo", "them", "bot", "di", "ra", "con"}
    return {w for w in re.findall(r"[a-z][a-z0-9]*", _norm(text or "")) if len(w) >= 2 and w not in skip and w not in _STOP}


def shown_values(doc: Any) -> List[float]:
    """Mọi con số đang ghi ở kích thước (số đo hiển thị, số gõ tay)."""
    from backend.services.autonomous_dwg_pipeline import _dim_shown_text, _shown_measurement

    vals: List[float] = []
    for d in doc.modelspace().query("DIMENSION"):
        v = _shown_measurement(doc, d)
        if v is not None:
            vals.append(float(v))
        try:
            vals += [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", _dim_shown_text(doc, d) or "")]
        except Exception:
            pass
    return vals


def _is_shown(value: float, shown: List[float]) -> bool:
    return any(abs(s - value) <= _TOL for s in shown)


class _Sheets:
    """Hình theo từng tờ: khối hình thẳng (đo được) + tỉ lệ ghi kích thước của tờ."""

    def __init__(self, doc: Any, sheets: List[Dict[str, Any]]):
        from backend.services.autonomous_dwg_pipeline import _dim_lfac, _is_frameless_sheet, _sheet_title_cutoff_y, reference_table_regions

        pieces = _collect(doc)
        if not sheets and pieces:
            b = _box(pieces)
            sheets = [{"id": "MODEL_SHEET_1", "name": "", "bbox": [b[0] - 1, b[1] - 1, b[2] + 1, b[3] + 1]}]
        self.rows: List[Dict[str, Any]] = []
        tables = reference_table_regions(doc)
        texts = []
        for t in doc.modelspace().query("TEXT MTEXT"):
            p = t.dxf.get("insert")
            if p is not None:
                texts.append({"plain": t.plain_text() if hasattr(t, "plain_text") else str(t.dxf.text or ""), "x": p.x, "y": p.y})
        dims = []
        for d in doc.modelspace().query("DIMENSION"):
            p = d.dxf.get("defpoint2") or d.dxf.get("defpoint")
            if p is not None:
                dims.append(((float(p.x), float(p.y)), _dim_lfac(doc, d)))
        taken: Set[int] = set()
        for sh in sorted([s for s in sheets if len(s.get("bbox") or []) >= 4],
                         key=lambda s: (s["bbox"][2] - s["bbox"][0]) * (s["bbox"][3] - s["bbox"][1])):
            b = [float(v) for v in sh["bbox"][:4]]
            framed = not _is_frameless_sheet(sh)
            rec = {"bbox": b, "sheet": sh, "dims": [],
                   "texts": [t for t in texts if b[0] <= t["x"] <= b[2] and b[1] <= t["y"] <= b[3]]}
            low = _sheet_title_cutoff_y(rec, doc.modelspace())
            mine = []
            for i, p in enumerate(pieces):
                cx, cy = (p.box[0] + p.box[2]) * 0.5, (p.box[1] + p.box[3]) * 0.5
                if i in taken or not (b[0] - 0.5 <= cx <= b[2] + 0.5 and b[1] - 0.5 <= cy <= b[3] + 0.5):
                    continue
                taken.add(i)
                if framed and (p.box[2] - p.box[0] >= 0.88 * (b[2] - b[0]) or p.box[3] - p.box[1] >= 0.88 * (b[3] - b[1]) or cy <= low):
                    continue
                if any(r[0] <= cx <= r[2] and r[1] <= cy <= r[3] for r in tables):
                    continue
                mine.append(p)
            bodies = [g for g in _bodies(mine) if not _is_axonometric(g)]
            lf = [(q, f) for q, f in dims if b[0] <= q[0] <= b[2] and b[1] <= q[1] <= b[3]]
            self.rows.append({"sheet": sh, "texts": rec["texts"], "marks": _view_scales(rec["texts"]), "bodies": bodies, "views": _views(bodies), "lfacs": lf,
                              "words": _words(str(sh.get("name") or ""))})

    @staticmethod
    def has_scale(row: Dict[str, Any], body: List[_Piece]) -> bool:
        b = _box(body)
        return any(b[0] - 1 <= q[0] <= b[2] + 1 and b[1] - 1 <= q[1] <= b[3] + 1 for q, _ in row["lfacs"]) or bool(row["marks"])

    @staticmethod
    def lfac(row: Dict[str, Any], body: List[_Piece]) -> float:
        """Tỉ lệ số ghi / nét vẽ tại khối hình: theo kích thước gắn ngay trên khối đó, không có thì theo cả tờ."""
        b = _box(body)
        near = [f for q, f in row["lfacs"] if b[0] - 1 <= q[0] <= b[2] + 1 and b[1] - 1 <= q[1] <= b[3] + 1]
        if not near and row["marks"]:
            # tỉ lệ ghi ngay dưới / trên từng hình ("FRONT | 1:10"): lấy dòng gần hình nhất
            vb = next((v for v in (_box([p for q in w for p in q]) for w in row["views"])
                       if v[0] - 0.1 <= b[0] and b[2] <= v[2] + 0.1 and v[1] - 0.1 <= b[1] and b[3] <= v[3] + 0.1), b)
            return min(row["marks"], key=lambda m: 2.0 * max(vb[0] - m[0], m[0] - vb[2], 0.0) + max(vb[1] - m[1], m[1] - vb[3], 0.0))[2]
        pool = near or [f for _, f in row["lfacs"]]
        return Counter(round(f, 6) for f in pool).most_common(1)[0][0] if pool else float(row.get("guess") or 1.0)

    def guess_scale(self, v: float, role: Dict[str, bool]) -> None:
        """Bản vẽ không ghi số nào mà hình vẽ thu nhỏ / phóng to: đọc tỉ lệ ghi trên tờ; không ghi thì thử các tỉ lệ tiêu chuẩn và
        chỉ nhận khi đúng một tỉ lệ cho ra số người dùng nêu."""
        for row in self.rows:
            row["guess"] = None if row["lfacs"] else _written_scale(row["texts"])
        blank = [r for r in self.rows if not r["lfacs"] and not r["guess"]]
        if not blank:
            return
        fits = []
        for k in (2.0, 2.5, 4.0, 5.0, 10.0, 20.0, 25.0, 50.0, 100.0, 0.5, 0.25, 0.2, 0.1):
            for r in blank:
                r["guess"] = k
            n = sum(1 for h in _places(self, v, role, _TOL) if h["how"] in ("bao", "tron"))
            fits.append((n, k))
        for r in blank:
            r["guess"] = None
        good = [(n, k) for n, k in fits if n]
        if len(good) == 1 or good and sorted(good)[-1][0] >= 3 * sorted(good)[-2][0]:
            for r in blank:
                r["guess"] = max(good)[1]


def _view_scales(texts: List[Dict[str, Any]]) -> List[Tuple[float, float, float]]:
    """Tỉ lệ ghi riêng cho từng hình trên tờ: (x, y, số ghi / nét vẽ). Chỉ nhận khi tờ ghi từ hai dòng trở lên kèm tên hình."""
    out = []
    for t in texts:
        q = str(t.get("plain") or "")
        m = re.search(r"(?<![\d:.])(\d{1,3}(?:\.\d+)?)\s*:\s*(\d{1,3}(?:\.\d+)?)(?![\d:.])", q)
        if m and re.search(r"[A-Za-zÀ-ỹ]{3}", q) and float(m.group(1)) > 0 and float(m.group(2)) > 0:
            out.append((float(t["x"]), float(t["y"]), float(m.group(2)) / float(m.group(1))))
    return out if len(out) >= 2 else []


def _written_scale(texts: List[Dict[str, Any]]) -> Optional[float]:
    from backend.services.drawing_understanding_service import _norm

    found = []
    for t in texts:
        q = _norm(str(t.get("plain") or ""))
        m = re.search(r"(?:scale|ti\s*le|\btl\b|echelle|massstab|escala)\D{0,12}(\d+(?:[.,]\d+)?)\s*[:/]\s*(\d+(?:[.,]\d+)?)", q) \
            or re.fullmatch(r"\s*(\d{1,3})\s*:\s*(\d{1,3})\s*", q)
        if m:
            a, b = float(m.group(1).replace(",", ".")), float(m.group(2).replace(",", "."))
            if a > 0 and b > 0 and 0.005 <= b / a <= 1000:
                found.append(b / a)
    return Counter(round(f, 6) for f in found).most_common(1)[0][0] if found else None


def _name_score(want: Set[str], have: Set[str]) -> float:
    return len(want & have) / len(want) if want else 0.0


def _roles(request: str) -> Dict[str, bool]:
    from backend.services.drawing_understanding_service import _norm

    q = _norm(request)
    return {
        "diameter": bool(re.search(r"\bduong\s*kinh|\bphi\b|ø|%%c", q)), "radius": bool(re.search(r"\bban\s*kinh|\br\s*\d", q)),
        "height": bool(re.search(r"\bcao\b", q)), "width": bool(re.search(r"\brong\b|\bngang\b", q)),
        "length": bool(re.search(r"\bdai\b", q)), "thickness": bool(re.search(r"\bday\b(?!\s*(?:chuyen|la))", q)),
        "pitch": bool(re.search(r"\btam\b(?!\s*giac)|\bbuoc\b|\bcach\s+(?:lo|mep)\b|\bkhoang\s*cach\b.*\blo\b", q)),
        "all": bool(re.search(r"\b(?:tat\s*ca|toan\s*bo|moi\s+(?:cho|chi|vi)|het)\b", q)),
    }


def _places(book: "_Sheets", v: float, role: Dict[str, bool], tol: float) -> List[Dict[str, Any]]:
    """Mọi chỗ trên hình có kích thước v (theo số ghi của tờ)."""
    hits: List[Dict[str, Any]] = []
    for ri, row in enumerate(book.rows):
        for body in row["bodies"]:
            k = book.lfac(row, body)
            found = _circles(body, v / k, role["radius"] and not role["diameter"], tol / k)
            if not (found and (role["diameter"] or role["radius"])):
                found += _spans(body, 0, v / k, tol / k) + _spans(body, 1, v / k, tol / k)
            for f in found:
                f.update(value=v, lfac=k, row=ri, sheet=str(row["sheet"].get("name") or ""), body=_box(body), sheet_box=row["sheet"]["bbox"][:4])
            hits += found
    # Hình chiếu không còn số nào để biết tỉ lệ (hình bằng 1:10 cạnh hình đứng 1:4 trên cùng tờ): thử các tỉ lệ khác đang dùng trong
    # file, chỉ nhận khi bề bao khớp đúng số và cùng tờ đã có chỗ khớp chắc chắn
    scales = sorted({round(f, 6) for row in book.rows for _, f in row["lfacs"]})
    for ri in sorted({h["row"] for h in hits}) if len(scales) > 1 else []:
        row = book.rows[ri]
        for body in row["bodies"]:
            b, k0 = _box(body), book.lfac(row, body)
            if book.has_scale(row, body) or any(h["row"] == ri and tuple(h["body"]) == tuple(b) for h in hits):
                continue
            for k in scales:
                if abs(k - k0) <= 1e-6:
                    continue
                got = [f for ax in (0, 1) for f in _spans(body, ax, v / k, tol / k) if f["how"] == "bao"]
                for f in got:
                    f.update(value=v, lfac=k, row=ri, sheet=str(row["sheet"].get("name") or ""), body=b, sheet_box=row["sheet"]["bbox"][:4])
                hits += got
                if got:
                    break
    if role["pitch"] or not hits:
        far: List[Dict[str, Any]] = []
        for ri, row in enumerate(book.rows):
            for view in row["views"]:
                pieces = [p for b in view for p in b]
                k = book.lfac(row, pieces)
                for f in _gaps(view, 0, v / k, tol / k) + _gaps(view, 1, v / k, tol / k):
                    if not role["pitch"] or f["holes"]:
                        far.append(dict(f, value=v, lfac=k, row=ri, sheet=str(row["sheet"].get("name") or ""), body=_box(pieces),
                                        sheet_box=row["sheet"]["bbox"][:4]))
        if not far and not hits:
            # Một chi tiết dài bị ngắt thành nhiều khối rời (trục xuyên qua cụm lắp): hai mép ngoài cùng nhìn thấy nhau trên cả tờ
            for ri, row in enumerate(book.rows):
                pieces = [p for b in row["bodies"] for p in b]
                if not pieces:
                    continue
                k = book.lfac(row, pieces)
                for f in _gaps(row["bodies"], 0, v / k, tol / k, True) + _gaps(row["bodies"], 1, v / k, tol / k, True):
                    ax, lo, hi = f["axis"], f["p1"][f["axis"]], f["p2"][f["axis"]]
                    inside = [b for b in map(_box, row["bodies"]) if b[ax] >= lo - 0.2 and b[ax + 2] <= hi + 0.2
                              and b[1 - ax] <= f["band"][1] + 0.1 and b[3 - ax] >= f["band"][0] - 0.1]
                    if not inside:
                        continue
                    whole_body = (min(b[0] for b in inside), min(b[1] for b in inside), max(b[2] for b in inside), max(b[3] for b in inside))
                    far.append(dict(f, value=v, lfac=k, row=ri, sheet=str(row["sheet"].get("name") or ""), body=whole_body,
                                    edges=[round(lo, 3), round(hi, 3)], sheet_box=row["sheet"]["bbox"][:4]))
        if any(f["apart"] <= 0.1 for f in far):
            far = [f for f in far if f["apart"] <= 0.1 or f["holes"]]  # hai mép nhìn thấy nhau chắc chắn hơn hai mép lệch hàng
        two = [f for f in far if f["holes"] == 2]
        hits = (two or far) if role["pitch"] and far else hits or far
    return hits


def _find(book: "_Sheets", v: float, role: Dict[str, bool], loose: float) -> List[Dict[str, Any]]:
    """Chỗ khớp đúng số; nếu chỉ khớp ở khoảng hở giữa các khối (hay trùng tình cờ) thì xét thêm chỗ chắc chắn hơn mà số đo làm tròn
    ra đúng số đó."""
    weak = ("hai khoi", "tam lo")
    hits = _places(book, v, role, _TOL)
    if hits and any(h["how"] not in weak for h in hits):
        return hits
    more = [h for h in _places(book, v, role, loose) if not hits or h["how"] not in weak or role["pitch"] and h.get("holes")]
    return hits + [h for h in more if not any(h["kind"] == g["kind"] and h.get("p1") == g.get("p1") and h.get("p2") == g.get("p2") for g in hits)]


def measure_request(doc: Any, sheets: List[Dict[str, Any]], request: str, chooser: Any = None) -> Dict[str, Any]:
    """{"features": [...], "ambiguous": [...]} — chỗ trên hình có đúng số cũ người dùng nêu mà không kích thước nào ghi số đó."""
    from backend.services.dwg_constraint_solver import parse_explicit_transitions

    pairs = {round(float(t["old"]), 4) for t in parse_explicit_transitions(request or "")}
    shown = shown_values(doc)
    absent = sorted(v for v in pairs if not _is_shown(v, shown) and v >= 0.2)
    whole = not pairs and not shown
    if not absent and not whole:
        return {"features": [], "ambiguous": []}
    book = _Sheets(doc, sheets)
    role = _roles(request)
    if whole:
        return {"features": _overall(book, role, _words(request)), "ambiguous": []}

    feats: List[Dict[str, Any]] = []
    doubtful: List[Dict[str, Any]] = []
    for v in absent:
        # Người vẽ hay ghi số làm tròn (nét 100.2 ghi "100"): không có chỗ đúng khít thì nhận chỗ làm tròn ra đúng số đó
        digits = len(f"{v:.4f}".rstrip("0").split(".")[1])
        loose = min(0.499 * 10.0 ** -digits, 0.01 * v)
        hits = _find(book, v, role, loose)
        if not hits and any(not r["lfacs"] for r in book.rows):
            book.guess_scale(v, role)
            hits = _find(book, v, role, loose)
        hits = _prefer(hits, role)
        hits += _aligned_twins(book, hits)
        for h in hits:
            h["digits"] = digits
            _steps(book, h)
        _tag_groups(hits)
        total_places = len(hits)
        hits = _by_position(hits, request)
        named = _words(request)
        for h in hits:
            c = h["center"] if h["kind"] != "linear" else ((h["p1"][0] + h["p2"][0]) * 0.5, (h["p1"][1] + h["p2"][1]) * 0.5)
            for view in book.rows[h["row"]]["views"]:
                b = _box([p for q in view for p in q])
                if b[0] - 0.1 <= c[0] <= b[2] + 0.1 and b[1] - 0.1 <= c[1] <= b[3] + 0.1:
                    h["view_box"] = b
                    if h["kind"] == "linear":
                        mine = _edges([p for q in view for p in q], h["axis"])
                        h["keep_out"] = [
                            list(_box(o)) for o in ([p for q in w for p in q] for w in book.rows[h["row"]]["views"] if w is not view)
                            if len(o) >= 4 and not _projected(mine, _edges(o, h["axis"]))]
                    break
        if chooser is not None and len(hits) > 1:
            picked = chooser(v, hits)
            if picked:
                more = [] if len(hits) < total_places else _same_shape_elsewhere(book, picked, hits)
                if more:
                    logger.info("Same strip on other views added: %s", [h["tag"] for h in more])
                picked = picked + more
            if picked is not None:
                feats += picked
                if not picked:
                    doubtful.append({"value": v, "places": Counter(h.get("named") or h["sheet"] for h in hits).most_common(6)})
                continue
        score = {ri: _name_score(named, book.rows[ri]["words"]) for ri in {h["row"] for h in hits}}
        top = max(score.values() or [0.0])
        if top >= 0.5:
            hits = [h for h in hits if score[h["row"]] == top]
        elif not role["all"] and not _one_part(sheets_of(book, hits)):
            doubtful.append({"value": v, "places": Counter(h["sheet"] for h in hits).most_common(6)})
            continue
        feats += hits
    return {"features": feats, "ambiguous": doubtful}


def sheets_of(book: _Sheets, hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [book.rows[i]["sheet"] for i in sorted({h["row"] for h in hits})]


def _one_part(rows: List[Dict[str, Any]]) -> bool:
    """Các tờ đều vẽ cùng một chi tiết (cùng mã / cùng tên)."""
    if len(rows) <= 1:
        return True
    from backend.services.part_replica_planner import _SheetIdentity

    ident = _SheetIdentity(rows)
    return all(ident.same_part(0, i) for i in range(1, len(ident.sheets)))


def _prefer(hits: List[Dict[str, Any]], role: Dict[str, bool]) -> List[Dict[str, Any]]:
    """Chọn loại chỗ đo hợp với chữ trong câu; câu không nói rõ thì giữ hết. Không bao giờ trả về rỗng khi đã có chỗ khớp."""
    def pick(ok: Any) -> List[Dict[str, Any]]:
        return [h for h in hits if ok(h)] or hits

    if role["diameter"] or role["radius"]:
        return pick(lambda h: h["kind"] != "linear")
    if role["thickness"]:
        return pick(lambda h: h["kind"] == "linear")
    if role["height"] and not (role["width"] or role["length"]):
        return pick(lambda h: h["kind"] == "linear" and h["axis"] == 1)
    if role["width"] and not (role["height"] or role["length"]):
        return pick(lambda h: h["kind"] == "linear" and h["axis"] == 0)
    if role["length"]:
        # chiều dài đo dọc theo thân: chỗ khớp phải là cạnh dài của khối hình
        return pick(lambda h: h["kind"] == "linear" and
                    h["body"][h["axis"] + 2] - h["body"][h["axis"]] >= h["body"][3 - h["axis"]] - h["body"][1 - h["axis"]])
    return hits


def _overall(book: _Sheets, role: Dict[str, bool], named: Set[str]) -> List[Dict[str, Any]]:
    """Bản vẽ không có kích thước nào và câu chỉ nêu loại ("tăng chiều cao thêm 20", "cao 750"): đo kích thước bao của hình chính."""
    score = [_name_score(named, r["words"]) for r in book.rows]
    top = max(score or [0.0])
    rows = [i for i, s in enumerate(score) if s == top and top >= 0.5] or list(range(len(book.rows)))
    out: List[Dict[str, Any]] = []
    for ri in rows:
        row = book.rows[ri]
        bodies = [b for b in row["bodies"] if any(p.segs for p in b)]
        if not bodies:
            continue
        size = max(max(_box(b)[2] - _box(b)[0], _box(b)[3] - _box(b)[1]) for b in bodies)
        for body in bodies:
            b = _box(body)
            if max(b[2] - b[0], b[3] - b[1]) < 0.5 * size:
                continue
            found: List[Dict[str, Any]] = []
            if role["diameter"] or role["radius"]:
                rs = [p.circle[2] for p in body if p.circle]
                found = _circles(body, max(rs) * (1.0 if role["radius"] else 2.0), role["radius"]) if rs else []
            axes = [1] if role["height"] else [0] if role["width"] else [int(b[3] - b[1] > b[2] - b[0])] if role["length"] else []
            for ax in axes:
                found += [f for f in _spans(body, ax, b[ax + 2] - b[ax]) if f["how"] == "bao"]
            for f in found:
                f.update(value=round(f["r"] * (1 if f["kind"] == "radius" else 2), 3) if f["kind"] != "linear"
                         else round(b[f["axis"] + 2] - b[f["axis"]], 3), lfac=1.0, row=ri, sheet=str(row["sheet"].get("name") or ""), body=b)
            out += found
    return out


_PICK_SYSTEM = (
    "Bạn là kỹ sư cơ khí đọc bản vẽ. Người dùng yêu cầu đổi một kích thước, nhưng bản vẽ KHÔNG ghi số đó. Hệ thống đã đo nét vẽ và "
    "đánh dấu các chỗ có đúng kích thước ấy bằng nhãn K1, K2... (đoạn màu cam nối hai đầu đo). Hãy nhìn hình, hiểu từng chỗ thuộc "
    "chi tiết nào, là kích thước gì, rồi chọn TẤT CẢ các nhãn đúng với kích thước người dùng muốn đổi: gồm mọi hình chiếu và mọi tờ "
    "vẽ lại cùng chi tiết đó (tờ chi tiết, bản vẽ lắp, tờ khung, hình cạnh). Phải nhận xét ĐỦ TỪNG nhãn trong bảng, mỗi nhãn một dòng: dung = "
    "true nếu nhãn là đúng chi tiết và đúng kích thước đó, kể cả khi vẽ lại ở tờ khác hay hình chiếu khác; false nếu là thứ khác. KHÔNG chọn chỗ chỉ tình cờ trùng số nhưng là chi tiết khác hoặc kích thước "
    "khác. Từ chỉ vị trí trong câu (trái, phải, giữa, đầu, cuối, trên, dưới, phải cùng...) là bắt buộc: chỉ chọn đúng đoạn ở vị trí đó, "
    "đối chiếu với cột vi_tri (0% = mép trái/dưới, 100% = mép phải/trên của hình); các đoạn khác cùng số thì bỏ. Câu có nêu loại chi "
    "tiết (thanh, tấm, vòng, lỗ, rãnh...) thì chỉ chọn chi tiết đúng loại đó. Người dùng không nêu tên chi tiết thì chọn chi tiết hợp lý nhất khi chỉ có một khả năng; nếu có nhiều chi tiết khác nhau "
    "đều hợp lý thì đặt can_hoi_lai = true. Trả lời JSON."
)
_PICK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "nhan_xet": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "nhan": {"type": "STRING"}, "chi_tiet": {"type": "STRING"}, "kich_thuoc": {"type": "STRING"}, "dung": {"type": "BOOLEAN"}},
            "required": ["nhan", "chi_tiet", "kich_thuoc", "dung"]}},
        "can_hoi_lai": {"type": "BOOLEAN"},
    },
    "required": ["nhan_xet", "can_hoi_lai"],
}


def _where(h: Dict[str, Any]) -> str:
    b = h.get("view_box") or h["body"]

    def pct(v: float, ax: int) -> int:
        return round(100.0 * (v - b[ax]) / max(b[ax + 2] - b[ax], 1e-6))

    if h["kind"] == "linear":
        ax = h["axis"]
        return f"từ {pct(h['p1'][ax], ax)}% đến {pct(h['p2'][ax], ax)}% bề {'ngang' if ax == 0 else 'cao'} hình"
    return f"tâm ở {pct(h['center'][0], 0)}% bề ngang, {pct(h['center'][1], 1)}% bề cao hình"


def _edges(body: List[_Piece], ax: int) -> List[float]:
    """Các mép ngang thân theo trục ax. Đầu của đường tâm / đường dóng thò ra ngoài thân không phải là mép."""
    vals = [perp for perp, _, _ in _axis_segments(body, 1 - ax)]
    b = _box(body)
    for end in (b[ax], b[ax + 2]):
        if sum(1 for p in body if abs(p.box[ax] - end) <= 0.05 or abs(p.box[ax + 2] - end) <= 0.05) >= 2:
            vals.append(end)
    out: List[float] = []
    for v in sorted(vals):
        if not out or v - out[-1] > 0.1:
            out.append(v)
    return out


def _projected(e1: List[float], e2: List[float]) -> bool:
    """Hai thân là hai hình chiếu gióng thẳng hàng của một chi tiết: trùng một đầu mút, hoặc trùng phần lớn các mép."""
    if len(e1) < 2 or len(e2) < 2:
        return False
    if abs(e1[0] - e2[0]) <= 0.1 and abs(e1[-1] - e2[-1]) <= 0.1:
        return True
    few, many = (e1, e2) if len(e1) <= len(e2) else (e2, e1)
    common = sum(1 for v in few if any(abs(v - w) <= 0.1 for w in many))
    return common >= 3 and common >= 0.4 * len(few)


def _aligned_twins(book: "_Sheets", hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Cùng đoạn đó nhìn ở hình chiếu gióng thẳng hàng (hai mép trùng đúng toạ độ, thân cùng chung một đầu mút): cũng phải đổi, dù
    ở đó nét không khép thành một cạnh đo được. Hai khung tờ chồng lên nhau trong mô hình vẫn là một bản vẽ."""
    out: List[Dict[str, Any]] = []

    def meet(a: Any, b: Any) -> bool:
        return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]

    for h in hits:
        if h["kind"] != "linear" or h["how"] == "bao":
            continue
        ax, across, o = h["axis"], 1 - h["axis"], h["body"]
        lo, hi = h["p1"][ax], h["p2"][ax]
        home = next((_edges(q, ax) for q in book.rows[h["row"]]["bodies"] if tuple(_box(q)) == tuple(o)), [])
        for ri, row in enumerate(book.rows):
            if ri != h["row"] and not meet(row["sheet"]["bbox"], h["sheet_box"]):
                continue
            for body in row["bodies"]:
                b = _box(body)
                if b[ax] - 0.05 > lo or b[ax + 2] + 0.05 < hi or tuple(b) == tuple(o):
                    continue
                if b[ax + 2] - b[ax] < 0.3 * (o[ax + 2] - o[ax]) or not _projected(home, _edges(body, ax)):
                    continue
                if any(x["kind"] == "linear" and x["axis"] == ax and abs(x["p1"][ax] - lo) <= 0.1 and abs(x["p2"][ax] - hi) <= 0.1
                       and b[across] - 0.1 <= x["p1"][across] <= b[across + 2] + 0.1 for x in hits + out):
                    continue
                pts = [q for p in body for s in p.segs for q in s]
                lows, highs = [q for q in pts if abs(q[ax] - lo) <= 0.05], [q for q in pts if abs(q[ax] - hi) <= 0.05]
                if not lows or not highs:
                    continue
                p1, p2 = min(((p, q) for p in lows[:200] for q in highs[:200]), key=lambda pq: abs(pq[0][across] - pq[1][across]))
                out.append(dict(h, p1=p1, p2=p2, body=b, how="giong", row=ri, sheet=str(row["sheet"].get("name") or ""),
                                sheet_box=row["sheet"]["bbox"][:4], lfac=book.lfac(row, body)))
    return out


def _tag_groups(hits: List[Dict[str, Any]]) -> int:
    """Cùng một đoạn nhìn ở nhiều hình chiếu gióng nhau mang chung một nhãn."""
    n = 0
    for i, h in enumerate(hits):
        h["tag"] = ""
        for g in hits[:i]:
            a, b = h["sheet_box"], g["sheet_box"]
            if h["row"] != g["row"] and not (a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]):
                continue  # hai tờ khác nhau xếp cạnh nhau: trùng toạ độ chỉ là tình cờ
            if h["kind"] == g["kind"] == "linear" and h["axis"] == g["axis"]:
                ax = h["axis"]
                if (abs(h["p1"][ax] - g["p1"][ax]) <= 0.1 and abs(h["p2"][ax] - g["p2"][ax]) <= 0.1
                        and _projected(h.get("edges") or [], g.get("edges") or [])):
                    h["tag"] = g["tag"]
                    break
        if not h["tag"]:
            n += 1
            h["tag"] = f"K{n}"
    return n


def _by_position(hits: List[Dict[str, Any]], request: str) -> List[Dict[str, Any]]:
    """Các đoạn cùng số trên CÙNG một thân (bậc trục 38 bên trái / bên phải): chọn theo từ chỉ vị trí trong câu. Không quyết được
    bằng vị trí thì trả lại nguyên danh sách."""
    from backend.services.drawing_understanding_service import _norm

    q = _norm(request)
    if re.search(r"(?<!ban )(?<!bat )\b(?:dau|cuoi|mut)\b", q) and len({h["tag"] for h in hits}) > 1:
        # "bậc đầu trục", "đoạn cuối": đoạn nằm sát một đầu mút của thân
        ends = {h["tag"] for h in hits if h["kind"] == "linear" and h["how"] != "bao" and h.get("edges")
                and (abs(h["p1"][h["axis"]] - h["edges"][0]) <= 0.1 or abs(h["p2"][h["axis"]] - h["edges"][-1]) <= 0.1)}
        if ends and all(h["kind"] == "linear" and h["how"] != "bao" for h in hits):
            hits = [h for h in hits if h["tag"] in ends]
    want = {"lo": bool(re.search(r"\btrai\b|\bduoi\b", q)), "hi": bool(re.search(r"\bphai\b|\btren\b", q)), "mid": bool(re.search(r"\bgiua\b(?!\s+(?:hai|cac|2)\b)", q))}
    if sum(want.values()) != 1 or len({h["tag"] for h in hits}) < 2 or any(h["kind"] != "linear" or not h.get("edges") for h in hits):
        return hits
    ax, first = hits[0]["axis"], hits[0]["edges"]
    if any(h["axis"] != ax or not _projected(first, h["edges"]) for h in hits[1:]):
        return hits
    side = bool(re.search(r"\btrai\b|\bphai\b", q))
    if not want["mid"] and side != (ax == 0):
        return hits  # trái/phải chỉ nói về đoạn đo ngang, trên/dưới chỉ nói về đoạn đo dọc
    lo, hi = min(h["edges"][0] for h in hits), max(h["edges"][-1] for h in hits)

    def cost(h: Dict[str, Any]) -> float:
        c = (h["p1"][ax] + h["p2"][ax]) * 0.5
        return c if want["lo"] else -c if want["hi"] else abs(c - (lo + hi) * 0.5)

    ranked = sorted((min(cost(h) for h in hits if h["tag"] == t), t) for t in {h["tag"] for h in hits})
    if ranked[1][0] - ranked[0][0] < 0.5:
        return hits  # hai đoạn cân nhau quanh giữa: không đoán
    return [h for h in hits if h["tag"] == ranked[0][1]]


def _strip_lines(body: List[_Piece], ax: int, lo: float, hi: float) -> List[float]:
    """Vị trí các cạnh dài gần trọn đoạn [lo, hi] và không thò ra ngoài."""
    runs: List[List[float]] = []
    for perp, a, b in sorted(_axis_segments(body, ax)):
        if a < lo - 0.1 or b > hi + 0.1:
            continue
        if runs and abs(runs[-1][0] - perp) <= 0.02 and a <= runs[-1][2] + 0.05:
            runs[-1][2] = max(runs[-1][2], b)
        else:
            runs.append([perp, a, b])
    # góc bo / vát làm cạnh ngắn hơn bề bao một chút
    return sorted({round(p, 2) for p, a, b in runs if b - a >= 0.9 * (hi - lo)})


def _own_plate(body: List[_Piece], ax: int, lo: float, hi: float, at_perp: float) -> Optional[List[float]]:
    """Đoạn đo là bề rộng của MỘT TẤM riêng nằm trong cụm lắp (tấm đỡ 580 dưới mặt bàn 700), không phải một bậc của thân: hai đầu
    tấm chỉ cao bằng bề dày tấm và không có cạnh nào nối tiếp ra ngoài. Trả về khoảng bề dày tấm."""
    at = _strip_lines(body, ax, lo, hi)
    for y0, y1 in zip(at, at[1:]):
        if not 0.1 < y1 - y0 <= 0.35 * (hi - lo) or not y0 - 0.1 <= at_perp <= y1 + 0.1:
            continue
        tall = [1 for perp, a, b in _axis_segments(body, 1 - ax) if min(abs(perp - lo), abs(perp - hi)) <= 0.1
                and b >= y0 - 0.1 and a <= y1 + 0.1 and (a < y0 - 0.1 or b > y1 + 0.1)]  # vai bậc nối tiếp, kể cả khi vẽ thành nhiều đoạn
        onward = [1 for perp, a, b in _axis_segments(body, ax) if y0 + 0.05 < perp < y1 - 0.05
                  and (abs(a - hi) <= 0.1 or abs(b - lo) <= 0.1)]
        ends = [e for e in (lo, hi) if any(abs(perp - e) <= 0.1 and a >= y0 - 0.1 and b <= y1 + 0.1 for perp, a, b in _axis_segments(body, 1 - ax))]
        if not tall and not onward and len(ends) == 2:
            return [y0, y1]
    return None


def _strips(book: "_Sheets", h: Dict[str, Any]) -> Set[float]:
    """Bề dày (theo số ghi) của các dải chữ nhật dài đúng đoạn đo này: tấm 580 dày 4 nhìn cạnh ở tờ nào cũng là dải 580 x 4."""
    if h["kind"] != "linear":
        return set()
    ax, k = h["axis"], h["lfac"]
    lo, hi = h["p1"][ax], h["p2"][ax]
    for body in book.rows[h["row"]]["bodies"]:
        if tuple(_box(body)) == tuple(h["body"]):
            at = _strip_lines(body, ax, lo, hi)
            return {round((y - x) * k, 2) for x, y in zip(at, at[1:]) if 0.1 < (y - x) * k <= 0.35 * h["value"]}
    return set()


def _same_shape_elsewhere(book: "_Sheets", picked: List[Dict[str, Any]], hits: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Chỗ AI bỏ sót nhưng là đúng dải hình đã chọn (cùng dài, cùng dày) vẽ lại ở tờ khác: chính chi tiết đó, phải đổi theo."""
    have = [s for h in picked for s in _strips(book, h)]
    out = []
    for h in hits:
        if any(h is p for p in picked):
            continue
        if any(abs(a - b) <= max(0.05, 0.01 * b) for a in _strips(book, h) for b in have):
            out.append(h)
    return out


def _steps(book: "_Sheets", h: Dict[str, Any]) -> None:
    """Ghi lại các mép ngang thân ở hai bên đoạn đo: để khi sửa một đoạn thì đoạn kề bên co/giãn bù, chiều dài tổng không đổi."""
    if h["kind"] != "linear" or h["how"] in ("tam lo", "hai khoi"):
        return
    ax = h["axis"]
    for body in book.rows[h["row"]]["bodies"]:
        if tuple(_box(body)) == tuple(h["body"]):
            h["edges"] = [round(v, 3) for v in _edges(body, ax)]
            plate = _own_plate(body, ax, h["p1"][ax], h["p2"][ax], (h["p1"][1 - ax] + h["p2"][1 - ax]) * 0.5)
            if plate and plate[1] - plate[0] < 0.6 * (h["body"][3 - ax] - h["body"][1 - ax]):
                h["plate"] = plate
            return


def _marked_images(doc: Any, dxf: Path, hits: List[Dict[str, Any]], book_boxes: Dict[int, Box], work: Path) -> List[Tuple[str, Path]]:
    """Ảnh từng tờ (và ảnh phóng to từng hình) có đánh dấu các chỗ đo khớp."""
    from PIL import Image, ImageDraw

    from backend.services.visual_tag_grounding import _load_tag_font, render_region_png_for_grounding

    out: List[Tuple[str, Path]] = []
    by_row: Dict[int, List[Dict[str, Any]]] = {}
    for h in hits:
        by_row.setdefault(h["row"], []).append(h)
    for ri, hs in list(by_row.items())[:8]:
        frames = [("cả tờ", book_boxes[ri])]
        seen: List[Box] = []
        for h in hs:
            b = h["body"]
            m = 0.25 * max(b[2] - b[0], b[3] - b[1], 1.0) + 5.0
            box = (b[0] - m, b[1] - m, b[2] + m, b[3] + m)
            if not any(all(abs(x - y) < 1.0 for x, y in zip(box, o)) for o in seen):
                seen.append(box)
        s = book_boxes[ri]
        frames += [("phóng to", b) for b in seen[:3] if (b[2] - b[0]) < 0.6 * (s[2] - s[0]) or (b[3] - b[1]) < 0.6 * (s[3] - s[1])]
        for fi, (what, box) in enumerate(frames):
            png = work / f"do_{ri}_{fi}.png"
            if not render_region_png_for_grounding(dxf, box, png, width_px=1500, preloaded_doc=doc):
                continue
            img = Image.open(png).convert("RGB")
            draw, font = ImageDraw.Draw(img), _load_tag_font(size=18)
            w, hh = img.size

            def px(p: Pt) -> Tuple[float, float]:
                return (p[0] - box[0]) / (box[2] - box[0]) * w, (box[3] - p[1]) / (box[3] - box[1]) * hh

            tags = []
            for h in hs:
                if h["kind"] == "linear":
                    a, b = px(h["p1"]), px(h["p2"])
                else:
                    c = h["center"]
                    a, b = px((c[0] - h["r"], c[1])), px((c[0] + h["r"], c[1]))
                mid = ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)
                if not (0 <= mid[0] <= w and 0 <= mid[1] <= hh):
                    continue
                draw.line([a, b], fill=(255, 140, 0), width=4)
                for q in (a, b):
                    draw.ellipse([q[0] - 4, q[1] - 4, q[0] + 4, q[1] + 4], fill=(255, 60, 60))
                tw = 12 * len(h["tag"]) + 8
                x, y = min(max(0.0, mid[0] + 6), w - tw), min(max(0.0, mid[1] - 26), hh - 24)
                draw.rectangle([x, y, x + tw, y + 23], fill=(255, 140, 0))
                draw.text((x + 4, y + 2), h["tag"], fill=(0, 0, 0), font=font)
                tags.append(h["tag"])
            if tags:
                img.save(png)
                out.append((f"Tờ \"{hs[0]['sheet']}\" ({what}), có nhãn: {', '.join(tags)}", png))
    return out


def _plain(text: Any) -> str:
    """Tên chi tiết / kích thước để so sánh: bỏ dấu, bỏ phần trong ngoặc và con số."""
    from backend.services.drawing_understanding_service import _norm

    return " ".join(re.sub(r"\([^)]*\)|\d+(?:[.,]\d+)?|\bmm\b|[^a-z ]", " ", _norm(str(text or ""))).split())


def vision_chooser(doc: Any, dxf: Path, sheets: List[Dict[str, Any]], request: str, document_id: str, work: Path) -> Any:
    """Hàm chọn chỗ cần sửa bằng cách cho AI nhìn hình; None khi AI đang tắt."""
    import base64
    import os

    if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
        return None

    def choose(value: float, hits: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
        from backend.services.gemini_http import AIOverloadedError, is_overload_error, model_chain, post_generate
        from backend.services.gemini_service import settings as gemini_settings

        groups = _tag_groups(hits)
        if groups == 1:
            return hits

        def look(h: Dict[str, Any]) -> Tuple[Any, ...]:
            b, k = h["body"], h["lfac"]
            return (h["kind"], h.get("axis"), h["how"] in ("tam lo", "hai khoi"), round((b[2] - b[0]) * k), round((b[3] - b[1]) * k))

        first = look(hits[0])
        if len({h["row"] for h in hits}) > 1 and all(
                look(h)[:3] == first[:3] and all(abs(x - y) <= max(1.0, 0.01 * y) for x, y in zip(look(h)[3:], first[3:])) for h in hits):
            return hits  # cùng một hình vẽ lại ở nhiều tờ: chỉ có một thứ để chọn
        if groups > 60:
            return None
        boxes: Dict[int, Box] = {}
        for h in hits:
            boxes[h["row"]] = tuple(float(v) for v in h["sheet_box"])  # type: ignore[assignment]
        work.mkdir(parents=True, exist_ok=True)
        images = _marked_images(doc, dxf, hits, boxes, work)
        if not images:
            return None
        rows = []
        for h in hits:
            b = h["body"]
            rows.append({"nhan": h["tag"], "to": h["sheet"], "loai": {"diameter": "đường kính", "radius": "bán kính"}.get(h["kind"])
                         or ("đo ngang" if h["axis"] == 0 else "đo dọc"),
                         "vi_tri": _where(h), "do_tu": (f"bề bao của khối {(b[2] - b[0]) * h['lfac']:.0f} x {(b[3] - b[1]) * h['lfac']:.0f} mm" if h["how"] == "bao" else
                                   "lỗ / vòng tròn" if h["how"] == "tron" else "khoảng cách tâm lỗ" if h["how"] == "tam lo" else
                                   f"một cạnh / một phần dài đúng {value:g} mm nằm bên trong cụm hình lớn hơn")})
        names: List[str] = []
        try:
            from backend.services.drawing_understanding_service import ready_understanding
            und = ready_understanding(document_id) or {}
            names = [str(p.get("name")) for p in und.get("parts") or [] if p.get("name")][:40]
        except Exception:
            pass
        text = (f"Yêu cầu của người dùng: {request}\nKích thước cần đổi: {value:g} mm. Mọi nhãn trong bảng đều đã đo đúng bằng {value:g} mm; "
                f"việc của bạn là nhận ra mỗi nhãn là chi tiết nào.\n"
                + (f"Các chi tiết đã biết trong file: {', '.join(names)}\n" if names else "")
                + f"Bảng nhãn: {json.dumps(rows, ensure_ascii=False)}")
        parts: List[Dict[str, Any]] = []
        for cap, png in images[:16]:
            parts.append({"text": cap})
            parts.append({"inline_data": {"mime_type": "image/png", "data": base64.b64encode(png.read_bytes()).decode("ascii")}})
        parts.append({"text": text})
        body = {"systemInstruction": {"parts": [{"text": _PICK_SYSTEM}]}, "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 12000, "responseMimeType": "application/json",
                                     "responseSchema": _PICK_SCHEMA}}
        key, configured = gemini_settings()
        last: Any = None
        said_all: Dict[str, Dict[str, Any]] = {}
        every = {h["tag"] for h in hits}
        for model in model_chain("gemini-2.5-flash", configured, "gemini-2.5-flash-lite"):
            try:
                resp = post_generate(model, key, body, timeout=150.0, attempts=3)
                if resp.status_code in (404, 429, 500, 502, 503):
                    last = RuntimeError(f"{model}: HTTP {resp.status_code}")
                    continue
                resp.raise_for_status()
                got = (resp.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
                ans = json.loads("".join(str(p.get("text", "")) for p in got if not p.get("thought")))
                for x in ans.get("nhan_xet") or []:
                    said_all[str(x.get("nhan")).strip().upper()] = x
                missing = every - set(said_all)
                if missing:
                    # AI bỏ sót nhãn: hỏi tiếp đúng các nhãn còn thiếu, không coi là "không phải"
                    ask = (f"Bạn mới nhận xét: {json.dumps(list(said_all.values()), ensure_ascii=False)}. Còn thiếu các nhãn "
                           f"{', '.join(sorted(missing))}. Nhận xét nốt từng nhãn còn thiếu.")
                    more = dict(body, contents=[{"role": "user", "parts": parts + [{"text": ask}]}])
                    r2 = post_generate(model, key, more, timeout=150.0, attempts=3)
                    if r2.status_code == 200:
                        got2 = (r2.json().get("candidates") or [{}])[0].get("content", {}).get("parts", [])
                        for x in json.loads("".join(str(p.get("text", "")) for p in got2 if not p.get("thought"))).get("nhan_xet") or []:
                            said_all.setdefault(str(x.get("nhan")).strip().upper(), x)
                ans["nhan_xet"] = list(said_all.values())
                picked = {t for t, x in said_all.items() if x.get("dung")} & every
                said = {str(x.get("nhan")).upper(): f"{x.get('kich_thuoc')} ({x.get('chi_tiet')})" for x in ans.get("nhan_xet") or []}
                for h in hits:
                    h["named"] = said.get(h["tag"], "")
                logger.info("Vision picked %s of %d measured places (ask=%s)", sorted(picked), len(hits), ans.get("can_hoi_lai"))
                parts_said = {str(x.get("nhan")).upper(): (_plain(x.get("chi_tiet")), _plain(x.get("kich_thuoc"))) for x in ans.get("nhan_xet") or []}
                chosen_as = {parts_said.get(t) for t in picked} - {None}
                # AI gọi hai nhãn bằng đúng một tên chi tiết và một tên kích thước thì đó là một thứ: đã chọn một là chọn cả
                picked |= {t for t, v in parts_said.items() if v in chosen_as and v[0] and v[1]}
                if ans.get("can_hoi_lai") and len(chosen_as) != 1:
                    return []
                return [h for h in hits if h["tag"] in picked]
            except Exception as err:
                last = err
        if last is not None and is_overload_error(last):
            raise AIOverloadedError(str(last))
        logger.warning("Vision choice failed: %s", last)
        return None

    return choose


def ask_which(ambiguous: List[Dict[str, Any]]) -> str:
    rows = []
    for a in ambiguous:
        where = "; ".join(f"{n or 'hình không tên'} ({c} chỗ)" for n, c in a["places"])
        rows.append(f"Bản vẽ không ghi số {a['value']:g} mm nhưng đo nét vẽ thấy ở nhiều chi tiết: {where}")
    return ". ".join(rows) + ". Bạn nêu thêm tên chi tiết cần sửa để không đổi nhầm chi tiết khác."


def _spec(f: Dict[str, Any]) -> Dict[str, Any]:
    """Kích thước tạm cho plugin: đường kích thước đặt ngoài khối hình để không đè nét."""
    b = f["body"]
    pad = max(8.0, 0.06 * max(b[2] - b[0], b[3] - b[1]))
    base = {"kind": f["kind"], "value": f["value"], "lfac": round(float(f["lfac"]), 6), "sheet": f["sheet"],
            "digits": int(f.get("digits", 3)), "named": f.get("named", "")}
    if f.get("sheet_box"):
        base["at"] = [round(float(v), 1) for v in f["sheet_box"][:4]]
    if f.get("edges"):
        base["edges"] = f["edges"]
        base["body"] = [round(float(v), 3) for v in f["body"]]
    if f.get("plate"):
        base["plate"] = [round(float(v), 3) for v in f["plate"]]
    if f.get("keep_out"):
        base["keep_out"] = [[round(float(v), 3) for v in b] for b in f["keep_out"]]
    if f["kind"] == "linear":
        ax = f["axis"]
        line = ((f["p1"][0] + f["p2"][0]) * 0.5, b[3] + pad) if ax == 0 else (b[0] - pad, (f["p1"][1] + f["p2"][1]) * 0.5)
        return dict(base, axis=ax, p1=[round(v, 6) for v in f["p1"]], p2=[round(v, 6) for v in f["p2"]], line=[round(v, 6) for v in line])
    return dict(base, center=[round(v, 6) for v in f["center"]], radius=round(f["r"], 6))


def materialize(folder: Path, source_dwg: Path, specs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Bản chép DWG/DXF có thêm kích thước tạm. Dựng lại được từ `specs` nếu bản chép đã bị dọn."""
    key = hashlib.sha256(source_dwg.read_bytes() + json.dumps(specs, sort_keys=True).encode()).hexdigest()[:16]
    root = Path(folder) / "measured"
    home = root / key
    info = home / "measured.json"
    from backend.services.autonomous_dwg_pipeline import _get_path_lock

    with _get_path_lock(f"measured:{home}"):
        if info.is_file() and (home / "source.dwg").is_file() and (home / "source.dxf").is_file():
            return dict(json.loads(info.read_text(encoding="utf-8")), dwg=home / "source.dwg", dxf=home / "source.dxf")
        from backend.services.autocad_console_runner import run_autocad_edit_job
        from cad.converter import DWGConverter, converter_path

        stage = home / "_stage"
        shutil.rmtree(home, ignore_errors=True)
        (stage / "in").mkdir(parents=True)
        (stage / "out").mkdir()
        ok, dwg, msg, res = run_autocad_edit_job(source_dwg, {"measured_dimensions": specs}, stage / "job", timeout=180)
        handles = [str(c.get("entity_handle") or "").upper() for c in res.get("change_summary") or []
                   if c.get("change_type") == "Measured Dimension"]
        if not ok or len(handles) != len(specs):
            shutil.rmtree(home, ignore_errors=True)
            raise ValueError(f"Không dựng được kích thước tạm từ nét vẽ: {msg}")
        shutil.copy2(dwg, home / "source.dwg")
        shutil.copy2(dwg, stage / "in" / "source.dwg")
        DWGConverter(converter_path()).convert_dwg_to_dxf(str(stage / "in"), str(stage / "out"))
        made = next(iter(stage.joinpath("out").glob("*.dxf")), None)
        if made is None:
            shutil.rmtree(home, ignore_errors=True)
            raise ValueError("Không chuyển được bản chép có kích thước tạm sang DXF.")
        shutil.copy2(made, home / "source.dxf")
        shutil.rmtree(stage, ignore_errors=True)
        data = {"handles": handles, "specs": specs}
        info.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        old = sorted((p for p in root.iterdir() if p.is_dir() and p != home), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in old[_KEEP - 1:]:
            shutil.rmtree(p, ignore_errors=True)
        return dict(data, dwg=home / "source.dwg", dxf=home / "source.dxf")


def prepare(folder: Path, source_dwg: Path, source_dxf: Path, sheets: List[Dict[str, Any]], request: str,
            document_id: str = "") -> Optional[Dict[str, Any]]:
    """Nguồn có kích thước tạm cho yêu cầu này; None khi bản vẽ đã ghi đủ số (hoặc đo cũng không thấy)."""
    import ezdxf

    from backend.services.autonomous_dwg_pipeline import RequestValueNotFound

    doc = ezdxf.readfile(str(source_dxf))
    work = Path(folder) / "measured" / "_anh"
    try:
        found = measure_request(doc, sheets, request, vision_chooser(doc, source_dxf, sheets, request, document_id, work))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if found["ambiguous"] and not found["features"]:
        if any(a["places"] for a in found["ambiguous"]):
            raise RequestValueNotFound(ask_which([a for a in found["ambiguous"] if a["places"]]))
        return None
    if not found["features"]:
        return None
    specs = [_spec(f) for f in found["features"]]
    logger.info("Measured %d undimensioned places: %s", len(specs), sorted({s["value"] for s in specs}))
    return materialize(folder, source_dwg, specs)


def _points(e: Any) -> List[Pt]:
    t = e.dxftype()
    if t == "LINE":
        return [(e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)]
    if t == "LWPOLYLINE":
        return [(q[0], q[1]) for q in e.get_points("xy")]
    if t == "ARC":
        return [(e.start_point.x, e.start_point.y), (e.end_point.x, e.end_point.y), (e.dxf.center.x, e.dxf.center.y)]
    if t == "CIRCLE":
        c, r = e.dxf.center, e.dxf.radius
        return [(c.x, c.y), (c.x + r, c.y), (c.x - r, c.y), (c.x, c.y + r), (c.x, c.y - r)]
    return []


def half_moved(before: Any, after: Any, spec: Dict[str, Any]) -> bool:
    """Một mép của thân chỉ dời một phần (nửa trên trục dời, nửa dưới đứng yên): số đo đúng mà hình bị lệch."""
    if spec["kind"] != "linear" or not spec.get("edges") or spec.get("plate") or not spec.get("body"):
        return False
    ax, b, es = int(spec["axis"]), spec["body"], spec["edges"]
    if abs(spec["p1"][ax] - es[0]) <= 0.1 and abs(spec["p2"][ax] - es[-1]) <= 0.1:
        return False  # bề bao của cả thân: hai đầu là điểm cực của hình, không phải vai bậc
    from backend.services.autonomous_dwg_pipeline import _round_shapes

    discs = {c[0] for c in _round_shapes(before.modelspace())}  # đỉnh của đĩa tròn tình cờ ngang mép: không phải nét của mép
    for edge in (spec["p1"][ax], spec["p2"][ax]):
        moved: List[float] = []
        for e in before.modelspace().query("LINE LWPOLYLINE"):
            pts = _points(e) if str(e.dxf.handle).upper() not in discs else []
            if not any(abs(q[ax] - edge) <= 0.05 and b[0] - 0.1 <= q[0] <= b[2] + 0.1 and b[1] - 0.1 <= q[1] <= b[3] + 0.1 for q in pts):
                continue
            m = after.entitydb.get(e.dxf.handle)
            new = _points(m) if m is not None else []
            if len(new) != len(pts):
                continue
            for q, w in zip(pts, new):
                if abs(q[ax] - edge) <= 0.05:
                    moved.append(w[ax] - q[ax])
        if len(moved) >= 6:
            most = sorted(moved)[len(moved) // 2]
            if sum(abs(m - most) > 0.08 for m in moved) >= 0.15 * len(moved):
                return True
    return False


def measure_after(before: Any, after: Any, spec: Dict[str, Any]) -> Optional[float]:
    """Đo lại chính nét vẽ của một chỗ đã đo (theo mã đối tượng) trên bản vẽ sau khi sửa; None khi chỗ đó nằm trong khối lồng, không
    lần theo được. Không dựa vào con số kích thước nào."""
    k = float(spec.get("lfac") or 1.0)

    ents = [e for e in before.modelspace() if e.dxftype() in ("LINE", "LWPOLYLINE", "ARC", "CIRCLE")]
    if spec["kind"] != "linear":
        c = spec["center"]
        for e in ents:
            if e.dxftype() in ("CIRCLE", "ARC") and math.hypot(e.dxf.center.x - c[0], e.dxf.center.y - c[1]) <= 0.05 \
                    and abs(e.dxf.radius - float(spec["radius"])) <= 0.05:
                m = after.entitydb.get(e.dxf.handle)
                if m is not None and m.dxf.hasattr("radius"):
                    return float(m.dxf.radius) * k * (1.0 if spec["kind"] == "radius" else 2.0)
        return None
    ax = int(spec["axis"])

    def now(p: Any) -> List[float]:
        vals: List[float] = []
        for e in ents:
            q = _points(e)
            idx = [i for i, v in enumerate(q) if abs(v[0] - p[0]) <= 0.06 and abs(v[1] - p[1]) <= 0.06]
            on = [] if idx else [i for i, (a, b) in enumerate(zip(q, q[1:])) if e.dxftype() in ("LINE", "LWPOLYLINE")
                                 and abs(a[ax] - p[ax]) <= 0.06 and abs(b[ax] - p[ax]) <= 0.06
                                 and min(a[1 - ax], b[1 - ax]) - 0.06 <= p[1 - ax] <= max(a[1 - ax], b[1 - ax]) + 0.06]
            if not idx and not on:
                continue
            m = after.entitydb.get(e.dxf.handle)
            w = _points(m) if m is not None else []
            vals += [w[i][ax] for i in idx + on if i < len(w)]
        return vals

    xs, ys = now(spec["p1"]), now(spec["p2"])
    if not xs or not ys:
        return None
    want = spec.get("want")
    spans = [abs(y - x) * k for x in xs for y in ys]
    return min(spans, key=lambda v: abs(v - want)) if want is not None else Counter(round(v, 3) for v in spans).most_common(1)[0][0]
