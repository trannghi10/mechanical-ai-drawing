"""Đồng bộ CÙNG một chi tiết được vẽ lại ở chỗ không ghi số.

Khi người dùng đổi kích thước một chi tiết, lệnh sửa chỉ bám vào hình có ghi số (kích thước được sửa). Cùng chi tiết đó
thường còn được vẽ lại ở chỗ khác mà KHÔNG ghi số: bản vẽ lắp/hàn, tờ công đoạn trước/sau, hình nằm trong block, hình
xoay/lật hoặc vẽ ở tỉ lệ khác. Module này nhận ra các bản sao đó bằng HÌNH DẠNG (không dựa vào số ghi hay mã chi tiết):

1. Nhóm nguồn: các nét hình mà lệnh sửa kích thước sẽ biến đổi (phạm vi của lệnh sửa).
2. Dò bản sao: lấy nét dài nhất của nhóm nguồn làm mốc, tìm nét cùng loại có chiều dài khớp (theo tỉ lệ) trong model space
   và trong định nghĩa block, dựng phép đồng dạng (xoay / lật / tỉ lệ) từ hai đầu mút rồi kiểm tra cả nhóm: phần lớn
   nét nguồn phải trùng khít một nét ở bản sao.
3. Lập lệnh "part_replicas": từng cặp (nét nguồn, nét bản sao) + ma trận. Plugin chạy SAU các lệnh sửa: nét nguồn nào
   đã đổi thì nét bản sao được thay bằng ảnh của nét nguồn mới qua ma trận -> bản sao đổi y hệt, mọi loại kích thước.

Chặn nhận nhầm chi tiết khác: nhóm nguồn phải đủ đặc trưng (nhiều nét, nhiều chiều dài khác nhau) và bản sao phải khớp
phần lớn chiều dài nét của nhóm nguồn.
"""
from __future__ import annotations

import bisect
import logging
import math
import re
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_TYPES = ("LINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE", "LWPOLYLINE", "POLYLINE")
_COMMON_RATIOS = (1.0, 0.5, 2.0, 0.25, 4.0, 0.2, 5.0, 0.1, 10.0, 1.0 / 3.0, 3.0, 0.4, 2.5)

Pt = Tuple[float, float]
Mat = Tuple[float, float, float, float, float, float]  # x' = a x + b y + c ; y' = d x + e y + f


def _kind(ent: Any) -> str:
    t = ent.dxftype()
    return "LWPOLYLINE" if t == "POLYLINE" else t


def _apply(m: Mat, p: Pt) -> Pt:
    return (m[0] * p[0] + m[1] * p[1] + m[2], m[3] * p[0] + m[4] * p[1] + m[5])


def _dist_to_poly(p: Pt, poly: List[Pt]) -> float:
    best = float("inf")
    px, py = p
    if len(poly) == 1:
        return math.hypot(px - poly[0][0], py - poly[0][1])
    for (ax, ay), (bx, by) in zip(poly, poly[1:]):
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 < 1e-12 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if d < best:
            best = d
    return best


class _Item:
    __slots__ = ("handle", "ent", "kind", "pts", "length", "bbox", "keys", "closed", "_samp")

    def __init__(self, handle: str, ent: Any, kind: str, pts: List[Pt], keys: List[Pt], closed: bool):
        self.handle = handle
        self.ent = ent
        self.kind = kind
        self.pts = pts
        self.length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        self.bbox = (min(xs), min(ys), max(xs), max(ys))
        self.keys = keys
        self.closed = closed
        self._samp: Optional[List[Pt]] = None

    def samples(self, n: int = 16) -> List[Pt]:
        """n điểm rải đều theo chiều dài (dùng để so khớp)."""
        if self._samp is not None:
            return self._samp
        pts = self.pts
        if len(pts) < 2 or self.length <= 1e-9:
            self._samp = list(pts[:1])
            return self._samp
        step = self.length / n
        out = [pts[0]]
        acc, want = 0.0, step
        for a, b in zip(pts, pts[1:]):
            seg = math.hypot(b[0] - a[0], b[1] - a[1])
            while seg > 1e-12 and acc + seg >= want - 1e-12 and len(out) < n:
                t = (want - acc) / seg
                out.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
                want += step
            acc += seg
        out.append(pts[-1])
        self._samp = out
        return out


def _make_item(ent: Any) -> Optional[_Item]:
    try:
        if _kind(ent) not in _TYPES:
            return None
        from ezdxf import path as ezpath
        p = ezpath.make_path(ent)
        pts = [(float(v.x), float(v.y)) for v in p.flattening(distance=0.01, segments=8)]
    except Exception:
        return None
    if len(pts) < 2:
        return None
    t = ent.dxftype()
    keys: List[Pt] = []
    closed = False
    try:
        if t == "LINE":
            keys = [(float(ent.dxf.start.x), float(ent.dxf.start.y)), (float(ent.dxf.end.x), float(ent.dxf.end.y))]
        elif t == "LWPOLYLINE":
            keys = [(float(q[0]), float(q[1])) for q in ent.get_points("xy")]
            closed = bool(ent.closed)
        elif t == "POLYLINE":
            keys = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
            closed = bool(ent.is_closed)
        elif t in ("CIRCLE",):
            closed = True
            keys = [(float(ent.dxf.center.x), float(ent.dxf.center.y))]
        elif t == "ELLIPSE":
            closed = abs(abs(float(ent.dxf.end_param) - float(ent.dxf.start_param)) - 2 * math.pi) < 1e-6
            keys = [pts[0], pts[-1]] if not closed else [(float(ent.dxf.center.x), float(ent.dxf.center.y))]
        else:  # ARC, SPLINE
            keys = [pts[0], pts[-1]]
            closed = math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-6
    except Exception:
        keys = [pts[0], pts[-1]]
    if closed and len(keys) >= 2 and math.hypot(keys[0][0] - keys[-1][0], keys[0][1] - keys[-1][1]) < 1e-9:
        keys = keys[:-1]
    return _Item(str(ent.dxf.handle).upper(), ent, _kind(ent), pts, keys, closed)


class _Pool:
    """Tập nét để dò bản sao (model space, hoặc một định nghĩa block) + chỉ mục theo chiều dài / lưới không gian."""

    def __init__(self, owner: str, items: List[_Item], ratios: Iterable[float]):
        self.owner = owner
        self.items = items
        self.ratios = sorted({round(r, 9) for r in ratios if r > 1e-6})
        self.by_kind: Dict[str, List[Tuple[float, int]]] = {}
        for i, it in enumerate(items):
            self.by_kind.setdefault(it.kind, []).append((it.length, i))
        for v in self.by_kind.values():
            v.sort()
        span = [it.bbox for it in items]
        ext = max(1.0, max((b[2] - b[0]) for b in span) if span else 1.0, max((b[3] - b[1]) for b in span) if span else 1.0)
        self.cell = max(5.0, ext / 4.0)
        self.grid: Dict[Tuple[int, int], List[int]] = {}
        for i, it in enumerate(items):
            b = it.bbox
            for gx in range(int(math.floor(b[0] / self.cell)), int(math.floor(b[2] / self.cell)) + 1):
                for gy in range(int(math.floor(b[1] / self.cell)), int(math.floor(b[3] / self.cell)) + 1):
                    self.grid.setdefault((gx, gy), []).append(i)

    def by_length(self, kind: str, lo: float, hi: float) -> List[int]:
        arr = self.by_kind.get(kind) or []
        i = bisect.bisect_left(arr, (lo, -1))
        out = []
        while i < len(arr) and arr[i][0] <= hi:
            out.append(arr[i][1])
            i += 1
        return out

    def near(self, x0: float, y0: float, x1: float, y1: float) -> Set[int]:
        out: Set[int] = set()
        for gx in range(int(math.floor(x0 / self.cell)), int(math.floor(x1 / self.cell)) + 1):
            for gy in range(int(math.floor(y0 / self.cell)), int(math.floor(y1 / self.cell)) + 1):
                out.update(self.grid.get((gx, gy), ()))
        return out


def _similarity(p0: Pt, p1: Pt, q0: Pt, q1: Pt, mirror: bool) -> Optional[Tuple[Mat, float]]:
    # x' = A x + t ; A = s R(th) M, M = diag(1, -1) khi lật (ảnh gương), ngược lại M = I
    m0, m1 = ((p0[0], -p0[1]), (p1[0], -p1[1])) if mirror else (p0, p1)
    vx, vy = m1[0] - m0[0], m1[1] - m0[1]
    wx, wy = q1[0] - q0[0], q1[1] - q0[1]
    lv = math.hypot(vx, vy)
    lw = math.hypot(wx, wy)
    if lv < 1e-9 or lw < 1e-9:
        return None
    s = lw / lv
    th = math.atan2(wy, wx) - math.atan2(vy, vx)
    c, si = s * math.cos(th), s * math.sin(th)
    a, b, d, e = (c, si, si, -c) if mirror else (c, -si, si, c)
    tx = q0[0] - (a * p0[0] + b * p0[1])
    ty = q0[1] - (d * p0[0] + e * p0[1])
    return (a, b, tx, d, e, ty), s


def _close(m: Mat, s_item: _Item, t_item: _Item, tol: float) -> bool:
    return _gap(m, s_item, t_item, tol) is not None


def _gap(m: Mat, s_item: _Item, t_item: _Item, tol: float) -> Optional[float]:
    """Độ lệch lớn nhất giữa ảnh nét nguồn và nét bản sao; None nếu vượt tol."""
    worst = 0.0
    for p in s_item.samples():
        d = _dist_to_poly(_apply(m, p), t_item.pts)
        if d > tol:
            return None
        worst = max(worst, d)
    # hai chiều: nét bản sao không được dài hơn ảnh nét nguồn (tránh khớp nét ngắn vào nét dài)
    img = [_apply(m, p) for p in s_item.pts]
    for q in t_item.samples():
        d = _dist_to_poly(q, img)
        if d > tol:
            return None
        worst = max(worst, d)
    return worst


def _settle(src: List[_Item], pool: _Pool, used: Set[int], m: Mat, r: float, tol: float) -> Mat:
    """Thanh dài 1790 có dung sai ghép 2.7 mm, lớn hơn bề dày tấm 1.5: nét trong của nguồn ghép được vào nét ngoài của bản sao, cả
    hình lệch 1.5 mm. Trong các độ dời nhỏ khả dĩ, chọn độ dời làm nhiều nét trùng khít nhất."""
    tight = min(tol, 0.05 * r)

    def score(mm: Mat) -> float:
        return sum(s.length for s, _ in _match_copy(src, pool, used, mm, r, tight))

    def mid(pts: List[Pt]) -> Pt:
        return sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)

    shifts: List[Pt] = []
    for s in sorted(src, key=lambda z: -z.length)[:6]:
        c = _apply(m, mid(s.pts))
        want = s.length * r
        q0, q1 = _apply(m, (s.bbox[0], s.bbox[1])), _apply(m, (s.bbox[2], s.bbox[3]))
        for j in pool.near(min(q0[0], q1[0]) - tol, min(q0[1], q1[1]) - tol, max(q0[0], q1[0]) + tol, max(q0[1], q1[1]) + tol):
            t = pool.items[j]
            if j in used or t.kind != s.kind or abs(t.length - want) > 0.1 * r or len(t.pts) != len(s.pts):
                continue
            k = mid(t.pts)
            d = (k[0] - c[0], k[1] - c[1])
            if 1e-3 < math.hypot(*d) <= tol and all(math.hypot(d[0] - e[0], d[1] - e[1]) > 0.01 for e in shifts):
                shifts.append(d)
    if not shifts:
        return m
    best, top = m, score(m)
    for d in sorted(shifts, key=lambda z: math.hypot(*z))[:12]:
        mm = (m[0], m[1], m[2] + d[0], m[3], m[4], m[5] + d[1])
        v = score(mm)
        if v > top + 1e-6:
            best, top = mm, v
    return best


def _match_copy(src: List[_Item], pool: _Pool, used: Set[int], m: Mat, r: float, tol: float,
                 limit: Optional[List[_Item]] = None) -> List[Tuple[_Item, int]]:
    out: List[Tuple[_Item, int]] = []
    taken: Set[int] = set()
    for s in (limit if limit is not None else src):
        bx = [_apply(m, (s.bbox[0], s.bbox[1])), _apply(m, (s.bbox[2], s.bbox[3])),
              _apply(m, (s.bbox[0], s.bbox[3])), _apply(m, (s.bbox[2], s.bbox[1]))]
        x0, y0 = min(p[0] for p in bx) - tol, min(p[1] for p in bx) - tol
        x1, y1 = max(p[0] for p in bx) + tol, max(p[1] for p in bx) + tol
        want = s.length * r
        ltol = max(2.0 * tol, 0.004 * want)
        pick: Optional[Tuple[float, int]] = None
        for j in pool.near(x0, y0, x1, y1):
            if j in used or j in taken:
                continue
            t = pool.items[j]
            if t.kind != s.kind or abs(t.length - want) > ltol:
                continue
            g = _gap(m, s, t, tol)   # nhiều nét song song sát nhau: lấy nét gần nhất, không lấy nét gặp trước
            if g is not None and (pick is None or (g, j) < pick):
                pick = (g, j)
        if pick is not None:
            out.append((s, pick[1]))
            taken.add(pick[1])
    return out


def _connected_clusters(items: List[_Item], tol: float = 0.5) -> List[List[_Item]]:
    """Tách các nét thành từng cụm liền nhau (mỗi hình chiếu / chi tiết một cụm): hai nét chạm nhau (khoảng cách <= tol)."""
    n = len(items)
    parent = list(range(n))

    def find(k: int) -> int:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for i in range(n):
        bi = items[i].bbox
        for j in range(i + 1, n):
            bj = items[j].bbox
            if bi[0] - tol > bj[2] or bj[0] - tol > bi[2] or bi[1] - tol > bj[3] or bj[1] - tol > bi[3]:
                continue
            if find(i) == find(j):
                continue
            a, b = (items[i], items[j]) if items[i].length <= items[j].length else (items[j], items[i])
            if any(_dist_to_poly(p, b.pts) <= tol for p in a.keys + a.samples()):
                parent[find(i)] = find(j)
    comps: Dict[int, List[_Item]] = {}
    for i in range(n):
        comps.setdefault(find(i), []).append(items[i])
    # Lỗ, rãnh, đường tâm... nằm TRONG lòng biên dạng chi tiết không chạm biên dạng: gộp vào cụm bao quanh nhỏ nhất
    cl = list(comps.values())
    boxes = [(min(i.bbox[0] for i in c), min(i.bbox[1] for i in c), max(i.bbox[2] for i in c), max(i.bbox[3] for i in c))
             for c in cl]
    area = [(b[2] - b[0]) * (b[3] - b[1]) for b in boxes]
    owner = list(range(len(cl)))
    for k in sorted(range(len(cl)), key=lambda q: area[q]):
        bk = boxes[k]
        best = None
        for j in range(len(cl)):
            if j == k or area[j] <= area[k]:
                continue
            bj = boxes[j]
            if bj[0] - tol <= bk[0] and bk[2] <= bj[2] + tol and bj[1] - tol <= bk[1] and bk[3] <= bj[3] + tol:
                if best is None or area[j] < area[best]:
                    best = j
        if best is not None:
            owner[k] = best

    def root(k: int) -> int:
        seen = set()
        while owner[k] != k and k not in seen:
            seen.add(k)
            k = owner[k]
        return k

    merged: Dict[int, List[_Item]] = {}
    for k, c in enumerate(cl):
        merged.setdefault(root(k), []).extend(c)
    return list(merged.values())


def _distinctive(src: List[_Item]) -> bool:
    if len(src) < 4:
        return False
    sig = {(it.kind, round(it.length, 0)) for it in src if it.length > 1e-6}
    return len(sig) >= 3


def find_replicas(src: List[_Item], pools: List[_Pool], used_by_pool: Dict[str, Set[int]],
                  min_cover: float = 0.6) -> List[Dict[str, Any]]:
    """Tìm mọi bản sao của nhóm nét nguồn trong các pool. Trả về danh sách {owner, matrix, pairs, scale, cover}."""
    if not _distinctive(src):
        return []
    total = sum(it.length for it in src)
    xs = [it.bbox[0] for it in src] + [it.bbox[2] for it in src]
    ys = [it.bbox[1] for it in src] + [it.bbox[3] for it in src]
    diag = math.hypot(max(xs) - min(xs), max(ys) - min(ys))
    base_tol = max(0.08, 0.0015 * diag)
    anchors = [it for it in sorted(src, key=lambda z: -z.length) if len(it.keys) >= 2][:3]
    probe = sorted(src, key=lambda z: -z.length)[:6]
    found: List[Dict[str, Any]] = []
    for pool in pools:
        used = used_by_pool.setdefault(pool.owner, set())
        tried: List[Mat] = []
        for a in anchors:
            for r in pool.ratios:
                want = a.length * r
                lt = max(0.1 * r, 0.003 * want)
                for j in pool.by_length(a.kind, want - lt, want + lt):
                    if j in used:
                        continue
                    b = pool.items[j]
                    if b.closed != a.closed or len(b.keys) < 2:
                        continue
                    corr: List[Tuple[Pt, Pt, Pt, Pt]] = []
                    if not a.closed:
                        if len(a.keys) != len(b.keys) and a.kind in ("LWPOLYLINE",):
                            continue
                        corr.append((a.keys[0], a.keys[-1], b.keys[0], b.keys[-1]))
                        corr.append((a.keys[0], a.keys[-1], b.keys[-1], b.keys[0]))
                    else:
                        n = len(a.keys)
                        if n != len(b.keys) or n < 2:
                            continue
                        k = max(range(1, n), key=lambda q: math.hypot(a.keys[q][0] - a.keys[0][0], a.keys[q][1] - a.keys[0][1]))
                        for jj in range(n):
                            corr.append((a.keys[0], a.keys[k], b.keys[jj], b.keys[(jj + k) % n]))
                            corr.append((a.keys[0], a.keys[k], b.keys[jj], b.keys[(jj - k) % n]))
                    for p0, p1, q0, q1 in corr:
                        for mirror in (False, True):
                            res = _similarity(p0, p1, q0, q1, mirror)
                            if res is None:
                                continue
                            m, s = res
                            if abs(s - r) > 0.01 * r:
                                continue
                            if any(max(abs(m[i] - o[i]) for i in range(6)) < 1e-3 * max(1.0, abs(m[2]), abs(m[5]))
                                   for o in tried):
                                continue
                            tol = base_tol * r
                            if not _close(m, a, b, tol):
                                continue
                            tried.append(m)
                            quick = _match_copy(src, pool, used, m, r, tol, limit=probe)
                            if len(quick) < min(4, len(probe)) - 1:
                                continue
                            m = _settle(src, pool, used, m, r, tol)
                            pairs = _match_copy(src, pool, used, m, r, tol)
                            cover = sum(s_.length for s_, _ in pairs) / max(total, 1e-9)
                            if cover < min_cover or len(pairs) < 4:
                                continue
                            for _, jj in pairs:
                                used.add(jj)
                            found.append({
                                "owner": pool.owner,
                                "matrix": [round(v, 9) for v in m],
                                "pairs": [[s_.handle, pool.items[jj].handle] for s_, jj in pairs],
                                "scale": round(r, 6),
                                "mirror": mirror,
                                "cover": round(cover, 3),
                            })
                            break
    return found


def _len_in_circle(pts: List[Pt], c: Pt, rho: float) -> float:
    """Chiều dài phần nét (đường gấp khúc) nằm trong đường tròn tâm c bán kính rho."""
    tot = 0.0
    for p, q in zip(pts, pts[1:]):
        vx, vy = q[0] - p[0], q[1] - p[1]
        a = vx * vx + vy * vy
        if a < 1e-18:
            continue
        fx, fy = p[0] - c[0], p[1] - c[1]
        b = 2.0 * (fx * vx + fy * vy)
        cc = fx * fx + fy * fy - rho * rho
        disc = b * b - 4.0 * a * cc
        if disc <= 0.0:
            continue
        sq = math.sqrt(disc)
        t1, t2 = max(0.0, (-b - sq) / (2.0 * a)), min(1.0, (-b + sq) / (2.0 * a))
        if t2 > t1:
            tot += (t2 - t1) * math.sqrt(a)
    return tot


def _score_anchors(doc: Any, msp: Any, ops: List[Dict[str, Any]], pools: List[_Pool], msp_items: List[_Item],
                   busy: Set[str], in_cancelled: Any) -> None:
    """Điểm "bám" của từng đỉnh bản sao: lượng hình chi tiết KHÁC (nét rời + hình của block khác) nằm sát đỉnh đó trên bản vẽ.
    Ở bản vẽ lắp, phía bản sao nối vào cụm (cổ nón nằm giữa ống trụ, thanh giằng) có điểm cao; phía ngoài trống có điểm
    thấp. Plugin giữ cố định phía bám nhiều nhất và để phần thay đổi giãn ra phía trống, thay vì giãn đều như hình nguồn."""
    pool_by_owner = {p.owner: p for p in pools}
    # Hình thế giới: nét rời model space (kể cả nét đang thuộc lệnh sửa khác)
    world = list(msp_items)
    for e in msp:
        if e.dxftype() in _TYPES and str(e.dxf.handle).upper() in busy:
            it = _make_item(e)
            if it is not None and not in_cancelled(it.bbox):
                world.append(it)
    world_pool = _Pool("*WORLD", world, (1.0,))
    inserts = [ins for ins in msp.query("INSERT") if not str(ins.dxf.get("name") or "").startswith("*")]
    blk_bbox: Dict[str, Optional[Tuple[float, float, float, float]]] = {}
    virt_cache: Dict[str, List[_Item]] = {}

    def _ins_box(ins: Any) -> Optional[Tuple[float, float, float, float]]:
        name = str(ins.dxf.name)
        if name not in blk_bbox:
            blk = doc.blocks.get(name)
            its = [it for it in (_make_item(e) for e in blk if e.dxftype() in _TYPES) if it] if blk is not None else []
            blk_bbox[name] = (min(i.bbox[0] for i in its), min(i.bbox[1] for i in its),
                              max(i.bbox[2] for i in its), max(i.bbox[3] for i in its)) if its else None
        bb = blk_bbox[name]
        if bb is None:
            return None
        m = ins.matrix44()
        cs = [m.transform((x, y, 0.0)) for x in (bb[0], bb[2]) for y in (bb[1], bb[3])]
        return (min(v.x for v in cs), min(v.y for v in cs), max(v.x for v in cs), max(v.y for v in cs))

    def _virt(ins: Any) -> List[_Item]:
        h = str(ins.dxf.handle)
        if h not in virt_cache:
            out = []
            try:
                for ve in ins.virtual_entities():
                    if ve.dxftype() in _TYPES:
                        it = _make_item(ve)
                        if it is not None:
                            out.append(it)
            except Exception:
                pass
            virt_cache[h] = out
        return virt_cache[h]

    for op in ops:
        pool = pool_by_owner.get(op["owner"])
        if pool is None:
            continue
        idx = {it.handle: it for it in pool.items}
        tgt = [idx[t] for _, t in op["pairs"] if t in idx]
        if not tgt:
            continue
        tgt_handles = {it.handle for it in tgt}
        keys: Dict[Tuple[float, float], Pt] = {}
        for it in tgt:
            for k in it.keys:
                keys.setdefault((round(k[0], 4), round(k[1], 4)), k)
        if op["owner"] == "*MODEL_SPACE":
            mats: List[Tuple[Any, Optional[str]]] = [(None, None)]
        else:
            mats = [(ins.matrix44(), str(ins.dxf.handle)) for ins in inserts
                    if str(ins.dxf.name) == op["owner"] and not in_cancelled(
                        (float(ins.dxf.insert.x), float(ins.dxf.insert.y), float(ins.dxf.insert.x), float(ins.dxf.insert.y)))][:4]
        score: Dict[Tuple[float, float], float] = {k: 0.0 for k in keys}
        envelope: Set[Tuple[float, float]] = set()
        contact_total = 0.0
        rho_max = 0.0
        lx0, ly0 = min(it.bbox[0] for it in tgt), min(it.bbox[1] for it in tgt)
        lx1, ly1 = max(it.bbox[2] for it in tgt), max(it.bbox[3] for it in tgt)
        for m, ins_h in mats:
            def _w(p: Pt) -> Pt:
                if m is None:
                    return p
                v = m.transform((p[0], p[1], 0.0))
                return (float(v.x), float(v.y))
            cs = [_w((x, y)) for x in (lx0, lx1) for y in (ly0, ly1)]
            wx0, wy0 = min(c[0] for c in cs), min(c[1] for c in cs)
            wx1, wy1 = max(c[0] for c in cs), max(c[1] for c in cs)
            rho = max(2.0, 0.08 * math.hypot(wx1 - wx0, wy1 - wy0))
            foreign: List[_Item] = []
            for j in world_pool.near(wx0 - rho, wy0 - rho, wx1 + rho, wy1 + rho):
                it = world_pool.items[j]
                if m is None and it.handle in tgt_handles:
                    continue
                foreign.append(it)
            for ins in inserts:
                if ins_h is not None and str(ins.dxf.handle) == ins_h:
                    continue
                bb = _ins_box(ins)
                if bb is None or bb[0] > wx1 + rho or bb[2] < wx0 - rho or bb[1] > wy1 + rho or bb[3] < wy0 - rho:
                    continue
                if (bb[2] - bb[0]) > 6.0 * max(wx1 - wx0, wy1 - wy0, 1.0):
                    continue  # khung tên / khung tờ bao trùm: không phải chi tiết lắp
                foreign.extend(_virt(ins))
            # Khung bao của cả cụm lắp quanh bản sao: đỉnh bản sao nằm trên khung bao là kích thước bao của sản phẩm
            near_f = [it for it in foreign if not (it.bbox[0] > wx1 + rho or it.bbox[2] < wx0 - rho or
                                                    it.bbox[1] > wy1 + rho or it.bbox[3] < wy0 - rho)]
            ux0 = min([wx0] + [it.bbox[0] for it in near_f])
            uy0 = min([wy0] + [it.bbox[1] for it in near_f])
            ux1 = max([wx1] + [it.bbox[2] for it in near_f])
            uy1 = max([wy1] + [it.bbox[3] for it in near_f])
            etol = max(0.05, 0.002 * math.hypot(wx1 - wx0, wy1 - wy0))
            for kk, kp in keys.items():
                c = _w(kp)
                s = 0.0
                for it in near_f:
                    b = it.bbox
                    if b[0] > c[0] + rho or b[2] < c[0] - rho or b[1] > c[1] + rho or b[3] < c[1] - rho:
                        continue
                    s += _len_in_circle(it.pts, c, rho)
                score[kk] += s
                if near_f and (abs(c[0] - ux0) <= etol and ux0 < wx0 + etol or abs(c[0] - ux1) <= etol and ux1 > wx1 - etol
                               or abs(c[1] - uy0) <= etol and uy0 < wy0 + etol or abs(c[1] - uy1) <= etol and uy1 > wy1 - etol):
                    envelope.add(kk)
            contact_total += sum(score.values())
            rho_max = max(rho_max, rho)
        if contact_total < 0.5 * rho_max:
            continue  # bản sao đứng riêng (không nằm trong cụm lắp): đổi y hệt hình nguồn
        # Đỉnh trên khung bao cụm lắp: giữ cố định (giữ kích thước bao sản phẩm, vd chiều cao bàn 722), phần thay đổi
        # giãn vào bên trong cụm. Còn lại: giữ phía bám vào hình chi tiết khác nhiều hơn.
        op["anchors"] = [[round(kp[0], 6), round(kp[1], 6), round(score[kk] + (1e6 if kk in envelope else 0.0), 3)]
                         for kk, kp in keys.items()]


def _follow_direct_edit_spans(doc: Any, ops: List[Dict[str, Any]], ues: List[Dict[str, Any]],
                              verified: Optional[List[Dict[str, Any]]] = None) -> None:
    """Bản sao nằm đúng trên một kích thước đang được sửa trực tiếp (hình chiếu bằng của khung 1790 cũng có kích thước
    1790 được kéo): phần còn lại của hình chiếu đó do lệnh kéo dời theo vết cắt của hình nguồn. Nếu bản sao tự chọn phía
    giữ cố định (theo điểm bám), hai nửa hình đổi lệch nhau (885 thành 895 | 875, cột 20 thành 30). Bản sao như vậy phải đổi
    y hệt hình nguồn: bỏ điểm neo."""
    spans: List[Tuple[int, float, float, float]] = []
    # Tổng (549) đổi theo lệnh kéo đoạn trong (499) cũng là khoảng đang được sửa trực tiếp
    changed = [str(u.get("target_dim_handle") or "").upper() for u in ues]
    changed += [str(v.get("handle") or "").upper() for v in (verified or [])
                if abs(float(v.get("expected_measurement") or 0.0) - float(v.get("before_measurement") or 0.0)) > 0.01]
    for h in changed:
        try:
            dm = doc.entitydb.get(h)
            if dm is None or dm.dxftype() != "DIMENSION" or (int(dm.dxf.get("dimtype", 0)) & 7) != 0:
                continue
            ang = float(dm.dxf.get("angle", 0.0) or 0.0) % 180.0
            ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
            if ax is None:
                continue
            a2, a3 = float(dm.dxf.defpoint2[ax]), float(dm.dxf.defpoint3[ax])
            line_perp = float(dm.dxf.defpoint[1 - ax])
            spans.append((ax, min(a2, a3), max(a2, a3), line_perp))
        except Exception:
            continue
    if not spans:
        return
    for op in ops:
        if not op.get("anchors") or op.get("owner") != "*MODEL_SPACE":
            continue
        bbs = []
        for _, t in op.get("pairs") or []:
            e = doc.entitydb.get(str(t).upper())
            it = _make_item(e) if e is not None else None
            if it is not None:
                bbs.append(it.bbox)
        if not bbs:
            continue
        bx = (min(b[0] for b in bbs), min(b[1] for b in bbs), max(b[2] for b in bbs), max(b[3] for b in bbs))
        for ax, lo, hi, lp in spans:
            ext = hi - lo
            if ext <= 1e-6:
                continue
            tol = max(1.0, 0.002 * ext)
            if abs(bx[ax] - lo) > tol or abs(bx[ax + 2] - hi) > tol:
                continue
            gap = max(bx[1 - ax] - lp, lp - bx[3 - ax], 0.0)
            # Hình chiếu gióng thẳng (hai đầu trùng khít toạ độ) nằm xa hơn vẫn là cùng một vật
            aligned = abs(bx[ax] - lo) <= 0.05 and abs(bx[ax + 2] - hi) <= 0.05
            if gap <= max(50.0, (2.5 if aligned else 0.6) * ext):
                op.pop("anchors", None)
                logger.info("Replica follows source exactly (spans directly edited dim %.1f..%.1f)", lo, hi)
                break


def _keep_views_aligned(ops: List[Dict[str, Any]]) -> None:
    """Tờ khác vẽ lại CẢ BỘ hình chiếu (đứng + bằng) của chi tiết với cùng một phép dời: đó là tờ chi tiết chép nguyên, không phải
    hình lắp. Nếu mỗi hình tự chọn phía giữ cố định (vòng số thứ tự nằm cạnh cũng bị tính là chỗ bám), hai hình chiếu giãn về hai
    phía khác nhau và không còn gióng thẳng đầu mút. Cả bộ phải đổi y hệt hình nguồn."""
    for a in ops:
        if a.get("owner") != "*MODEL_SPACE":
            continue
        gi = str(a.get("source_group") or "").split(".")[0]
        kin = [b for b in ops if b.get("owner") == a["owner"] and str(b.get("source_group") or "").split(".")[0] == gi
               and max(abs(x - y) for x, y in zip(a["matrix"], b["matrix"])) <= 0.05]
        if len({b.get("source_group") for b in kin}) >= 2:
            for b in kin:
                b.pop("anchors", None)


def _target_is_same_part(f: Dict[str, Any], s_sheet: Optional[int], ident: "_SheetIdentity", pools: List[_Pool], msp: Any) -> bool:
    """Bản sao chỉ được nhận khi nằm ở tờ của CÙNG chi tiết: cùng tờ với hình nguồn (hình chiếu / hình chi tiết phóng to),
    tờ cùng mã / tên chi tiết, hoặc tờ lắp ráp có nhắc mã chi tiết. Hình giống hệt ở tờ của chi tiết khác (vd mặt cắt la
    5x25 của thanh la khác) là chi tiết khác -> bỏ."""
    pool = next((p for p in pools if p.owner == f["owner"]), None)
    if pool is None:
        return False
    idx = {it.handle: it for it in pool.items}
    tg = [idx[t] for _, t in f["pairs"] if t in idx]
    if not tg:
        return False
    lx = sum((it.bbox[0] + it.bbox[2]) * 0.5 for it in tg) / len(tg)
    ly = sum((it.bbox[1] + it.bbox[3]) * 0.5 for it in tg) / len(tg)
    if f["owner"] == "*MODEL_SPACE":
        centers = [(lx, ly)]
    else:
        centers = []
        for ins in msp.query("INSERT"):
            if str(ins.dxf.get("name") or "") != f["owner"]:
                continue
            v = ins.matrix44().transform((lx, ly, 0.0))
            centers.append((float(v.x), float(v.y)))
    for cx, cy in centers:
        t_sheet = ident.at(cx, cy)
        if t_sheet is None:
            continue  # hình nháp / dán tạm ngoài mọi khung tờ: không thuộc bản vẽ, không sửa
        if ident.same_part(s_sheet, t_sheet):
            return True
        # Tờ lắp ráp của cùng thành phẩm hay KHÔNG ghi mã chi tiết con (chân bàn 8.1.07933 vẽ trong tờ khung 8.1.07934).
        # Hình đủ phức tạp mà khớp gần trọn thì chính là chi tiết đó; mặt cắt đơn giản vài nét thì không đủ căn cứ.
        if _is_complex_match(f, tg) and ident.same_product(s_sheet, t_sheet):
            return True
    return False


def _is_complex_match(f: Dict[str, Any], tg: List[_Item]) -> bool:
    lengths = {(it.kind, round(it.length, 0)) for it in tg if it.length > 1.0}
    curved = sum(1 for it in tg if it.kind in ("ARC", "ELLIPSE", "SPLINE"))
    return len(tg) >= 12 and len(lengths) >= 6 and curved >= 4 and float(f.get("cover") or 0.0) >= 0.8


_CODE_RX = re.compile(r"(?<![\d.])(\d\.\d\.\d{5})(?:\.\d+)?")


def _norm_name(s: str) -> str:
    s = unicodedata.normalize("NFD", s.lower()).replace("đ", "d")
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", re.sub(r"[^0-9a-z.x ]", " ", s)).strip()


class _SheetIdentity:
    """Tờ bản vẽ chứa một điểm và "dấu hiệu chi tiết" của tờ: mã chi tiết riêng (mã trong tên tờ hoặc mã chỉ có ở ít tờ —
    mã thành phẩm chung cho cả bộ bản vẽ không tính) và tên chi tiết (phần tên trước dấu ngoặc)."""

    def __init__(self, sheets: List[Dict[str, Any]]):
        self.sheets = [s for s in sheets if len(s.get("bbox") or []) >= 4]
        freq: Dict[str, int] = {}
        per: List[Set[str]] = []
        for s in self.sheets:
            cs = set(_CODE_RX.findall(" ".join(str(x or "") for x in (s.get("source_codes") or []))))
            per.append(cs)
            for c in cs:
                freq[c] = freq.get(c, 0) + 1
        lim = max(3, int(0.15 * max(1, len(self.sheets))))
        self.keys: List[Set[str]] = []
        self.refs: List[Set[str]] = []
        for s, cs in zip(self.sheets, per):
            nm = str(s.get("name") or "")
            own = set(_CODE_RX.findall(nm)) | {c for c in cs if freq.get(c, 0) <= lim}
            k = {"code:" + c for c in own}
            base = _norm_name(nm.split("(")[0])
            if len(base) >= 4:
                k.add("name:" + base)
            self.keys.append(k)
            txt = " ".join(str(x or "") for x in (s.get("texts") or []))
            self.refs.append(set(_CODE_RX.findall(txt)) | own)

    def at(self, x: float, y: float) -> Optional[int]:
        best = None
        for i, s in enumerate(self.sheets):
            b = s["bbox"]
            if float(b[0]) <= x <= float(b[2]) and float(b[1]) <= y <= float(b[3]):
                a = (float(b[2]) - float(b[0])) * (float(b[3]) - float(b[1]))
                if best is None or a < best[0]:
                    best = (a, i)
        return best[1] if best else None

    def same_part(self, src: Optional[int], tgt: Optional[int]) -> bool:
        if tgt is None:
            return False
        if src is None:
            return True
        if src == tgt or (self.keys[src] & self.keys[tgt]):
            return True
        own_src = {k[5:] for k in self.keys[src] if k.startswith("code:")}
        return bool(own_src & self.refs[tgt])

    def same_product(self, src: Optional[int], tgt: Optional[int]) -> bool:
        """Hai tờ cùng ghi mã của một thành phẩm."""
        return src is not None and tgt is not None and bool(self.refs[src] & self.refs[tgt])


def plan_bow_twins(doc: Any, msp: Any, edit_batch: Dict[str, Any],
                   cancelled_boxes: Optional[List[Tuple[float, float, float, float]]] = None) -> int:
    """Thanh uốn cong vẽ lại ở hình lắp ráp: cùng bán kính, cùng góc đầu và góc cuối. Hình đó thường không ghi khẩu độ, lại lẫn
    với chi tiết khác nên dò theo cụm nét bỏ sót. Gắn các cung ứng viên vào lệnh sửa khẩu độ; bộ vẽ chỉ uốn khi đủ cả chuỗi cung."""
    ues = [u for u in (edit_batch.get("universal_dimension_edits") or []) if isinstance(u, dict)]
    taken = {str(h).upper() for u in ues for h in (u.get("scope_entity_handles") or [])}
    for r in edit_batch.get("part_replicas") or []:
        for pr in r.get("pairs") or []:
            taken.update(str(v).upper() for v in (pr.values() if isinstance(pr, dict) else pr) if isinstance(v, str))
    arcs = None
    total = 0
    for u in ues:
        d = doc.entitydb.get(str(u.get("target_dim_handle") or ""))
        if d is None or d.dxftype() != "DIMENSION" or (d.dxf.dimtype & 7) not in (0, 1):
            continue
        own = [e for e in (doc.entitydb.get(str(h)) for h in (u.get("scope_entity_handles") or [])) if e is not None and e.dxftype() == "ARC"
               and float(e.dxf.radius) >= 40.0]
        feet = [d.dxf.get("defpoint2"), d.dxf.get("defpoint3")]
        if not own or any(f is None for f in feet):
            continue
        ends = [p for e in own for p in (e.start_point, e.end_point)]
        if not all(any(math.hypot(p.x - f.x, p.y - f.y) <= 0.06 for p in ends) for f in feet):
            continue
        if arcs is None:
            arcs = [e for e in msp.query("ARC") if float(e.dxf.radius) >= 40.0 and str(e.dxf.handle).upper() not in taken
                    and not any(b[0] <= e.start_point.x <= b[2] and b[1] <= e.start_point.y <= b[3] for b in (cancelled_boxes or []))]

        def _near(a: float, b: float) -> bool:
            return abs((float(a) - float(b) + 180.0) % 360.0 - 180.0) <= 1.0
        twins = [str(t.dxf.handle) for t in arcs if any(
            abs(float(t.dxf.radius) - float(o.dxf.radius)) <= 0.05
            and (_near(t.dxf.start_angle, o.dxf.start_angle) or _near(t.dxf.end_angle, o.dxf.end_angle)) for o in own)]
        if twins:
            u["bow_twin_handles"] = twins
            total += len(twins)
    return total


def plan_part_replicas(doc: Any, msp: Any, edit_batch: Dict[str, Any], cancelled_boxes: Optional[List[Tuple[float, float, float, float]]] = None,
                       sheets: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Lập lệnh đồng bộ bản sao chi tiết cho mọi lệnh sửa kích thước trong edit_batch (ghi vào edit_batch["part_replicas"])."""
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if not ues:
        return []
    cancelled_boxes = cancelled_boxes or []

    # Nét đã thuộc một lệnh sửa (phạm vi kích thước, nét đôi độ dày, kéo giãn, dời điểm...) -> không làm bản sao
    busy: Set[str] = set()
    for u in ues:
        busy.update(str(h).upper() for h in (u.get("scope_entity_handles") or []))
    for op in edit_batch.get("skin_offsets") or []:
        busy.update(str(h).upper() for h in [op.get("handle"), op.get("ref_handle")] + list(op.get("neighbor_handles") or []) if h)
        for r in op.get("rigid_neighbors") or []:
            busy.update(str(h).upper() for h in [r.get("handle")] + list(r.get("attached") or []) if h)
    for key in ("stretches", "isometric_stretches", "rotations", "point_moves"):
        for op in edit_batch.get(key) or []:
            busy.update(str(h).upper() for h in (op.get("target_handles") or []))
    busy_blocks: Set[str] = {str(op.get("block_name") or "") for op in edit_batch.get("block_deformations") or []}
    for ng in edit_batch.get("nesting_grids") or []:
        busy_blocks.update({str(ng.get("parent_block_name") or ""), str(ng.get("piece_block_name") or "")})

    def _in_cancelled(b: Tuple[float, float, float, float]) -> bool:
        cx, cy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
        return any(c[0] <= cx <= c[2] and c[1] <= cy <= c[3] for c in cancelled_boxes)

    # Nhóm nguồn: gộp các lệnh sửa có phạm vi chung (cùng một hình chiếu)
    groups: List[Set[str]] = []
    for u in ues:
        sc = {str(h).upper() for h in (u.get("scope_entity_handles") or [])}
        if not sc:
            continue
        merged = [g for g in groups if g & sc]
        for g in merged:
            sc |= g
            groups.remove(g)
        groups.append(sc)
    if not groups:
        return []

    # Pool model space
    msp_items: List[_Item] = []
    for e in msp:
        if e.dxftype() not in _TYPES:
            continue
        h = str(e.dxf.handle).upper()
        if h in busy:
            continue
        it = _make_item(e)
        if it is None or _in_cancelled(it.bbox):
            continue
        msp_items.append(it)
    pools: List[_Pool] = [_Pool("*MODEL_SPACE", msp_items, _COMMON_RATIOS)]

    # Pool block: định nghĩa block được chèn trong model space (không phải khung tên / xref / block ẩn danh)
    ins_scales: Dict[str, Set[float]] = {}
    for ins in msp.query("INSERT"):
        name = str(ins.dxf.get("name") or "")
        if not name or name.startswith("*") or name in busy_blocks:
            continue
        if str(ins.dxf.handle).upper() in busy:
            busy_blocks.add(name)
            continue
        try:
            p = ins.dxf.insert
            if _in_cancelled((float(p.x), float(p.y), float(p.x), float(p.y))):
                continue
            sx = abs(float(ins.dxf.get("xscale", 1.0)))
            sy = abs(float(ins.dxf.get("yscale", 1.0)))
        except Exception:
            continue
        if sx < 1e-9 or abs(sx - sy) > 1e-6 * max(1.0, sx):
            continue  # tỉ lệ không đều: hình trong block bị méo, không so đồng dạng được
        ins_scales.setdefault(name, set()).add(sx)
    for name, scs in ins_scales.items():
        if name in busy_blocks:
            continue
        blk = doc.blocks.get(name)
        if blk is None:
            continue
        try:
            if blk.block.is_xref or blk.block.is_layout_block:
                continue
        except Exception:
            pass
        items = [it for it in (_make_item(e) for e in blk if e.dxftype() in _TYPES
                               and str(e.dxf.handle).upper() not in busy) if it is not None]
        if len(items) < 4:
            continue
        ratios = set(_COMMON_RATIOS) | {rc / s for rc in (1.0, 0.5, 2.0) for s in scs}
        pools.append(_Pool(name, items, ratios))

    ident = _SheetIdentity(sheets) if sheets else None
    by_handle: Dict[str, Any] = {}
    ops: List[Dict[str, Any]] = []
    used_by_pool: Dict[str, Set[int]] = {}
    for gi, g in enumerate(groups):
        src: List[_Item] = []
        for h in g:
            if h not in by_handle:
                try:
                    by_handle[h] = doc.entitydb.get(h)
                except Exception:
                    by_handle[h] = None
            e = by_handle[h]
            if e is None or e.dxftype() not in _TYPES:
                continue
            try:
                if e.dxf.owner != msp.layout_key:
                    continue
            except Exception:
                pass
            it = _make_item(e)
            if it is not None and it.length > 1e-6:
                src.append(it)
        for ci, cl in enumerate(_connected_clusters(src)):
            found = find_replicas(cl, pools, used_by_pool)
            if ident is not None and found:
                sx = sum((it.bbox[0] + it.bbox[2]) * 0.5 for it in cl) / len(cl)
                sy = sum((it.bbox[1] + it.bbox[3]) * 0.5 for it in cl) / len(cl)
                s_sheet = ident.at(sx, sy)
                kept = []
                for f in found:
                    if _target_is_same_part(f, s_sheet, ident, pools, msp):
                        kept.append(f)
                    else:
                        logger.info("Replica rejected (other part's sheet): %s %d pairs", f["owner"], len(f["pairs"]))
                found = kept
            for f in found:
                f["source_group"] = f"{gi}.{ci}"
            ops.extend(found)
    if ops:
        try:
            _score_anchors(doc, msp, ops, pools, msp_items, busy, _in_cancelled)
        except Exception as exc:  # điểm neo chỉ để chọn phía giữ cố định; lỗi thì bản sao đổi y hệt hình nguồn
            logger.warning("Replica anchor scoring skipped: %s", exc)
        try:
            _follow_direct_edit_spans(doc, ops, ues, edit_batch.get("dimension_verifications"))
        except Exception as exc:
            logger.warning("Replica direct-span check skipped: %s", exc)
        _keep_views_aligned(ops)
        logger.info("Same-part replicas (undimensioned copies): %s",
                    [(o["owner"], len(o["pairs"]), o["cover"], o["scale"], o["mirror"]) for o in ops])
        edit_batch["part_replicas"] = list(edit_batch.get("part_replicas") or []) + ops
    return ops
