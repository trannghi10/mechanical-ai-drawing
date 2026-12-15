"""Kích thước góc: đo góc như bản vẽ hiển thị và lập lệnh xoay một cạnh của góc quanh đỉnh.

Kích thước góc 2 đường (dimtype 2): cạnh A = (defpoint2, defpoint3), cạnh B = (defpoint4, defpoint), cung ghi số đi qua
defpoint5. Góc 3 điểm (dimtype 5): đỉnh = defpoint4, hai điểm cạnh = defpoint2 / defpoint3, cung đi qua defpoint.
Số ghi là góc của phần quạt chứa cung ghi số (không phải góc 'đo' của ezdxf: 270 thay cho 90, 124.86 thay cho 55).
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

Pt = Tuple[float, float]


def _xy(v: Any) -> Pt:
    return (float(v[0]), float(v[1]))


def _sub(a: Pt, b: Pt) -> Pt:
    return (a[0] - b[0], a[1] - b[1])


def _unit(v: Pt) -> Optional[Pt]:
    n = math.hypot(v[0], v[1])
    return (v[0] / n, v[1] / n) if n > 1e-9 else None


def _cross(a: Pt, b: Pt) -> float:
    return a[0] * b[1] - a[1] * b[0]


def _dot(a: Pt, b: Pt) -> float:
    return a[0] * b[0] + a[1] * b[1]


def _intersect(p1: Pt, p2: Pt, q1: Pt, q2: Pt) -> Optional[Pt]:
    d1, d2 = _sub(p2, p1), _sub(q2, q1)
    den = _cross(d1, d2)
    if abs(den) < 1e-12:
        return None
    t = _cross(_sub(q1, p1), d2) / den
    return (p1[0] + d1[0] * t, p1[1] + d1[1] * t)


def _in_sector(ra: Pt, rb: Pt, v: Pt) -> bool:
    """v nằm trong quạt nhỏ (<180°) giữa hai tia đơn vị ra, rb."""
    c = _cross(ra, rb)
    if abs(c) < 1e-12:
        return False
    return _cross(ra, v) * c >= -1e-9 and _cross(v, rb) * c >= -1e-9


def angle_geometry(dim: Any) -> Optional[Dict[str, Any]]:
    """{vertex, ray_a, ray_b, value (độ, như bản vẽ ghi), keys_a, keys_b} hoặc None nếu không phải góc dựng được."""
    try:
        t = int(dim.dxf.get("dimtype", 0)) & 7
        g = {k: _xy(dim.dxf.get(k)) for k in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5")
             if dim.dxf.hasattr(k)}
    except Exception:
        return None
    if t == 2:
        if not all(k in g for k in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5")):
            return None
        a1, a2, b1, b2 = g["defpoint2"], g["defpoint3"], g["defpoint4"], g["defpoint"]
        v = _intersect(a1, a2, b1, b2)
        if v is None:
            return None
        arc = g["defpoint5"]
        da, db = _unit(_sub(a2, a1)), _unit(_sub(b2, b1))
        if not da or not db:
            return None
        rel = _sub(arc, v)
        best = None
        for sa in (1.0, -1.0):
            for sb in (1.0, -1.0):
                ra, rb = (da[0] * sa, da[1] * sa), (db[0] * sb, db[1] * sb)
                if _in_sector(ra, rb, rel):
                    best = (ra, rb)
        if best is None:
            return None
        ra, rb = best
        val = math.degrees(math.acos(max(-1.0, min(1.0, _dot(ra, rb)))))
        return {"vertex": v, "ray_a": ra, "ray_b": rb, "value": val, "kind": 2,
                "keys_a": ("defpoint2", "defpoint3"), "keys_b": ("defpoint4", "defpoint")}
    if t == 5:
        if not all(k in g for k in ("defpoint", "defpoint2", "defpoint3", "defpoint4")):
            return None
        v = g["defpoint4"]
        ra, rb = _unit(_sub(g["defpoint2"], v)), _unit(_sub(g["defpoint3"], v))
        if not ra or not rb:
            return None
        val = math.degrees(math.acos(max(-1.0, min(1.0, _dot(ra, rb)))))
        if not _in_sector(ra, rb, _sub(g["defpoint"], v)):
            val = 360.0 - val
        return {"vertex": v, "ray_a": ra, "ray_b": rb, "value": val, "kind": 5,
                "keys_a": ("defpoint2",), "keys_b": ("defpoint3",)}
    return None


def shown_angle(dim: Any) -> Optional[float]:
    g = angle_geometry(dim)
    return round(g["value"], 4) if g else None


def _rotate(p: Pt, c: Pt, ang: float) -> Pt:
    s, co = math.sin(ang), math.cos(ang)
    x, y = p[0] - c[0], p[1] - c[1]
    return (c[0] + x * co - y * s, c[1] + x * s + y * co)


def entity_points(e: Any) -> List[Pt]:
    t = e.dxftype()
    try:
        if t == "LINE":
            return [_xy(e.dxf.start), _xy(e.dxf.end)]
        if t == "LWPOLYLINE":
            return [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
        if t == "POLYLINE":
            return [_xy(v.dxf.location) for v in e.vertices]
        if t in ("CIRCLE", "ARC", "ELLIPSE"):
            return [_xy(e.dxf.center)]
        if t in ("INSERT", "TEXT", "MTEXT", "POINT"):
            return [_xy(e.dxf.insert if t != "POINT" else e.dxf.location)]
        if t == "SPLINE":
            pts = list(e.fit_points) or list(e.control_points)
            return [_xy(p) for p in pts]
    except Exception:
        return []
    return []


def plan_rotation(doc: Any, dim: Any, new_value: float, island: List[Any],
                  side_weights: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """Lệnh xoay cho plugin: cạnh 'nhẹ' hơn (ít hình hơn trong cụm chi tiết) xoay quanh đỉnh góc để đạt số mới.

    Ranh giới hai phía là đường phân giác của góc: điểm nằm phía cạnh xoay thì xoay, phía cạnh giữ thì đứng yên (giống
    cắt-kéo của kích thước thẳng). Trả None khi không dựng được hình học góc."""
    g = angle_geometry(dim)
    if not g:
        return None
    delta = float(new_value) - g["value"]
    if abs(delta) < 1e-6 or not (0.0 < float(new_value) < 180.0) or g["value"] >= 180.0:
        return None
    v, ra, rb = g["vertex"], g["ray_a"], g["ray_b"]
    bis = _unit((ra[0] + rb[0], ra[1] + rb[1]))
    if not bis:
        return None
    n = (-bis[1], bis[0])  # pháp tuyến phân giác
    side_a = 1.0 if _dot(ra, n) > 0 else -1.0

    def side(p: Pt) -> float:
        return _dot(_sub(p, v), n) * side_a  # >0: phía cạnh A, <0: phía cạnh B

    cnt_a = cnt_b = 0
    for e in island:
        for p in entity_points(e):
            s = side(p)
            if s > 1e-6:
                cnt_a += 1
            elif s < -1e-6:
                cnt_b += 1
    if side_weights is not None:
        wa, wb = side_weights(v, n, side_a)  # tổng chiều dài nét vẽ mỗi phía
        move_a = wa <= wb
    else:
        move_a = cnt_a <= cnt_b
    mover, fixed = (ra, rb) if move_a else (rb, ra)
    # Mở góc (delta>0): xoay cạnh xoay RA XA cạnh giữ
    sgn = 1.0 if _cross(fixed, mover) > 0 else -1.0
    ang = math.radians(delta) * sgn
    normal = (n[0] * side_a, n[1] * side_a) if move_a else (-n[0] * side_a, -n[1] * side_a)
    return {
        "center": [round(v[0], 6), round(v[1], 6)],
        "angle_deg": round(math.degrees(ang), 8),
        "half_plane_normal": [round(normal[0], 9), round(normal[1], 9)],
        "target_handles": [str(e.dxf.handle).upper() for e in island],
        "dim_handle": str(dim.dxf.handle).upper(),
        "before_value": round(g["value"], 4),
        "expected_value": round(float(new_value), 4),
        "moving_points": cnt_a if move_a else cnt_b,
    }


def rotated_value(dim: Any, op: Dict[str, Any]) -> Optional[float]:
    """Mô phỏng góc sau khi xoay (kiểm tra kế hoạch trước khi gửi AutoCAD)."""
    g = angle_geometry(dim)
    if not g:
        return None
    c = _xy(op["center"])
    nrm = _xy(op["half_plane_normal"])
    ang = math.radians(float(op["angle_deg"]))
    v = g["vertex"]
    ends = []
    for r in (g["ray_a"], g["ray_b"]):
        p = (v[0] + r[0] * 10.0, v[1] + r[1] * 10.0)
        if _dot(_sub(p, c), nrm) > 1e-6:
            r = _rotate(r, (0.0, 0.0), ang)  # phép xoay đổi hướng cạnh đúng 'ang', dù tâm xoay ở đâu
        ends.append(_unit(r))
    if not all(ends):
        return None
    return math.degrees(math.acos(max(-1.0, min(1.0, _dot(ends[0], ends[1])))))
