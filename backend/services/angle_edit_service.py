"""Sửa KÍCH THƯỚC GÓC (vd 'đổi góc chấn 100 thành 95'): xoay cạnh nhẹ hơn của góc quanh đỉnh (hoặc tâm cung uốn).

Kế hoạch là một lệnh 'rotations' cho plugin AutoCAD. Trước khi gửi, mô phỏng lại phép xoay trên DXF: nếu nó làm hở mối
nối giữa phần xoay và phần đứng yên (vd góc vát: cạnh vát bị tách khỏi cạnh kia) thì từ chối và nói rõ lý do, không sửa
đoán mò.
"""
from __future__ import annotations

import logging
import math
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from cad.angle_edit import angle_geometry, entity_points, plan_rotation, rotated_value, shown_angle

logger = logging.getLogger(__name__)

ISLAND_CAP = 600
JOINT_TOL = 0.02


def _bbox(e: Any) -> Optional[Tuple[float, float, float, float]]:
    from ezdxf import bbox as _bb

    try:
        b = _bb.extents([e])
        if not b.has_data:
            return None
        return (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)
    except Exception:
        return None


def _shape(e: Any):
    """Hình học 2D của đối tượng (đường gấp khúc; cung/tròn lấy mẫu) để xét nối liền thật, không theo hộp bao."""
    from shapely.geometry import LineString, Point

    t = e.dxftype()
    try:
        if t == "LINE":
            a, b = e.dxf.start, e.dxf.end
            if abs(a.x - b.x) + abs(a.y - b.y) < 1e-9:
                return Point(a.x, a.y)
            return LineString([(a.x, a.y), (b.x, b.y)])
        if t in ("ARC", "CIRCLE"):
            c, r = e.dxf.center, float(e.dxf.radius)
            a0 = float(e.dxf.start_angle) if t == "ARC" else 0.0
            a1 = float(e.dxf.end_angle) if t == "ARC" else 360.0
            if a1 <= a0:
                a1 += 360.0
            n = max(4, int((a1 - a0) / 5))
            return LineString([(c.x + r * math.cos(math.radians(a0 + (a1 - a0) * k / n)),
                                c.y + r * math.sin(math.radians(a0 + (a1 - a0) * k / n))) for k in range(n + 1)])
        if t in ("LWPOLYLINE", "POLYLINE"):
            pts = entity_points(e)
            if len(pts) < 2:
                return None
            if (e.closed if t == "LWPOLYLINE" else e.is_closed):
                pts = pts + [pts[0]]
            return LineString(pts)
        if t in ("SPLINE", "ELLIPSE"):
            pts = [(float(p.x), float(p.y)) for p in e.flattening(0.5)]
            return LineString(pts) if len(pts) >= 2 else None
    except Exception:
        return None
    return None


def _encloses(e: Any, shp: Any, vertex: Tuple[float, float]) -> bool:
    """Khung tờ / vòng bao hình phóng to: hình kín chứa đỉnh góc ở bên TRONG (không nằm trên viền)."""
    from shapely.geometry import Point, Polygon

    try:
        coords = list(shp.coords)
        if len(coords) < 4 or math.hypot(coords[0][0] - coords[-1][0], coords[0][1] - coords[-1][1]) > 1e-6:
            return False
        poly = Polygon(coords)
        pv = Point(vertex)
        return poly.is_valid and poly.contains(pv) and poly.exterior.distance(pv) > 2.0
    except Exception:
        return False


def _island(msp: Any, seeds: List[Tuple[float, float]], vertex: Tuple[float, float]) -> List[Any]:
    """Cụm hình NỐI LIỀN THẬT (giao nhau / chung đầu mút) chạm hai cạnh của góc. Bỏ khung tờ, vòng bao hình phóng to."""
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    ents, shapes = [], []
    for e in msp.query("LINE ARC CIRCLE LWPOLYLINE POLYLINE SPLINE ELLIPSE"):
        shp = _shape(e)
        if shp is None or shp.is_empty:
            continue
        if _encloses(e, shp, vertex):
            continue
        ents.append(e)
        shapes.append(shp)
    if not shapes:
        return []
    tree = STRtree(shapes)
    seen = set()
    for x, y in seeds:
        for i in tree.query(Point(x, y).buffer(0.05)):
            if shapes[int(i)].distance(Point(x, y)) <= 0.05:
                seen.add(int(i))
    frontier = list(seen)
    while frontier and len(seen) <= ISLAND_CAP:
        nxt = []
        for i in frontier:
            for j in tree.query(shapes[i].buffer(0.02)):
                j = int(j)
                if j not in seen and shapes[i].distance(shapes[j]) <= 0.02:
                    seen.add(j)
                    nxt.append(j)
        frontier = nxt
    if len(seen) > ISLAND_CAP:
        return []
    return [ents[i] for i in sorted(seen)]


def _bend_center(island: List[Any], vertex: Tuple[float, float], arms: List[Tuple[float, float]]) -> Tuple[float, float]:
    """Góc chấn vẽ có cung uốn: xoay quanh tâm cung (giữ cung và cạnh tiếp tuyến liền nhau)."""
    best, best_d = None, None
    for e in island:
        if e.dxftype() != "ARC":
            continue
        c = (float(e.dxf.center.x), float(e.dxf.center.y))
        r = float(e.dxf.radius)
        d = math.hypot(c[0] - vertex[0], c[1] - vertex[1])
        if r <= 20.0 and d <= 3.0 * r + 1.0 and (best_d is None or d < best_d):
            best, best_d = c, d
    return best or vertex


def _side_lengths(island: List[Any]):
    shapes = [x for x in (_shape(e) for e in island) if x is not None and x.geom_type == "LineString"]

    def weights(v, n, side_a):
        wa = wb = 0.0
        for shp in shapes:
            cs = list(shp.coords)
            for p, q in zip(cs, cs[1:]):
                m = ((p[0] + q[0]) / 2 - v[0], (p[1] + q[1]) / 2 - v[1])
                sd = (m[0] * n[0] + m[1] * n[1]) * side_a
                ln = math.hypot(q[0] - p[0], q[1] - p[1])
                if sd > 1e-6:
                    wa += ln
                elif sd < -1e-6:
                    wb += ln
        return wa, wb
    return weights


def _far_crossings(island: List[Any], op: Dict[str, Any], radius: float) -> int:
    """Số đoạn nét cắt qua đường ranh giới (phân giác) ở XA tâm xoay: phần xoay còn dính vào phần đứng yên ở chỗ khác
    ngoài đỉnh góc (vd thanh cong, tấm liền) -> xoay sẽ làm méo hình."""
    cx, cy = op["center"]
    nx, ny = op["half_plane_normal"]
    far = 0
    for e in island:
        shp = _shape(e)
        if shp is None or shp.geom_type != "LineString":
            continue
        cs = list(shp.coords)
        for p, q in zip(cs, cs[1:]):
            sp = (p[0] - cx) * nx + (p[1] - cy) * ny
            sq = (q[0] - cx) * nx + (q[1] - cy) * ny
            if (sp > 1e-4 and sq < -1e-4) or (sp < -1e-4 and sq > 1e-4):
                t = sp / (sp - sq)
                x, y = p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t
                if math.hypot(x - cx, y - cy) > radius:
                    far += 1
    return far


def _joints_broken(island: List[Any], op: Dict[str, Any]) -> int:
    """Số mối nối (đầu mút trùng nhau) giữa phần xoay và phần đứng yên bị hở ra sau khi xoay."""
    cx, cy = op["center"]
    nx, ny = op["half_plane_normal"]
    ang = math.radians(op["angle_deg"])
    s, co = math.sin(ang), math.cos(ang)

    def past(p):
        return (p[0] - cx) * nx + (p[1] - cy) * ny > 1e-4

    def rot(p):
        x, y = p[0] - cx, p[1] - cy
        return (cx + x * co - y * s, cy + x * s + y * co)

    ends: List[Tuple[Tuple[float, float], Tuple[float, float]]] = []  # (trước, sau)
    for e in island:
        t = e.dxftype()
        if t == "ARC":
            sp, ep = e.start_point, e.end_point
            pts = [(float(sp.x), float(sp.y)), (float(ep.x), float(ep.y))]
            c = (float(e.dxf.center.x), float(e.dxf.center.y))
            ps, pe = past(pts[0]), past(pts[1])
            if ps and pe:
                ends += [(p, rot(p)) for p in pts]
            elif (ps or pe) and math.hypot(c[0] - cx, c[1] - cy) <= max(3.0 * float(e.dxf.radius), 1.0):
                # đầu phía cạnh xoay quay quanh TÂM CUNG một góc 'ang'
                for p, pp in zip(pts, (ps, pe)):
                    if pp:
                        x, y = p[0] - c[0], p[1] - c[1]
                        ends.append((p, (c[0] + x * co - y * s, c[1] + x * s + y * co)))
                    else:
                        ends.append((p, p))
            elif past(c):
                ends += [(p, rot(p)) for p in pts]
            else:
                ends += [(p, p) for p in pts]
        elif t in ("LINE", "LWPOLYLINE", "POLYLINE"):
            pts = entity_points(e)
            if t != "LINE" and len(pts) > 2:
                pts = [pts[0], pts[-1]] + pts[1:-1]
            ends += [(p, rot(p) if past(p) else p) for p in pts]
    broken = 0
    n = len(ends)
    for i in range(n):
        for j in range(i + 1, n):
            (a0, a1), (b0, b1) = ends[i], ends[j]
            if abs(a0[0] - b0[0]) <= JOINT_TOL and abs(a0[1] - b0[1]) <= JOINT_TOL:
                if math.hypot(a1[0] - b1[0], a1[1] - b1[1]) > 0.05:
                    broken += 1
    return broken


def _segments(island: List[Any]) -> List[Tuple[Tuple[float, float], Tuple[float, float], str]]:
    """Các đoạn THẲNG của cụm hình: LINE và cạnh polyline không cong."""
    out = []
    for e in island:
        t = e.dxftype()
        h = str(e.dxf.handle).upper()
        if t == "LINE":
            out.append(((float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y)), h))
        elif t == "LWPOLYLINE":
            pts = list(e.get_points("xyb"))
            n = len(pts)
            rng = range(n if e.closed else n - 1)
            for i in rng:
                a, b = pts[i], pts[(i + 1) % n]
                if abs(float(a[2])) < 1e-9:
                    out.append(((float(a[0]), float(a[1])), (float(b[0]), float(b[1])), h))
    return [s for s in out if math.hypot(s[1][0] - s[0][0], s[1][1] - s[0][1]) > 1e-6]


def _plan_chamfer(msp: Any, dim: Any, g: Dict[str, Any], island: List[Any], new: float) -> Optional[Dict[str, Any]]:
    """Góc VÁT: cạnh vát (cạnh ngắn của góc) giữ đầu gần đỉnh, đầu kia trượt dọc cạnh kề tới góc mới.

    Trả {'point_moves': [...], 'rotations': [...]} hoặc None khi hình không đúng dạng một cạnh vát thẳng nối hai cạnh."""
    v = g["vertex"]
    segs = _segments(island)

    def dist_line(pt, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        return abs((pt[0] - a[0]) * dy - (pt[1] - a[1]) * dx) / math.hypot(dx, dy)

    arm_seg = []
    for keys, ray in ((g["keys_a"], g["ray_a"]), (g["keys_b"], g["ray_b"])):
        pts = [(float(dim.dxf.get(k)[0]), float(dim.dxf.get(k)[1])) for k in keys] + [(v[0] + ray[0] * 5, v[1] + ray[1] * 5)]
        cands = [sg for sg in segs if all(dist_line(p, sg[0], sg[1]) <= 0.05 for p in pts)]
        if not cands:
            return None
        cands.sort(key=lambda sg: min(math.hypot(sg[0][0] - v[0], sg[0][1] - v[1]), math.hypot(sg[1][0] - v[0], sg[1][1] - v[1])))
        arm_seg.append(cands[0])
    la = [math.hypot(sg[1][0] - sg[0][0], sg[1][1] - sg[0][1]) for sg in arm_seg]
    ci = 0 if la[0] < la[1] else 1  # cạnh vát = cạnh ngắn hơn
    if la[ci] > 0.9 * la[1 - ci]:
        return None  # hai cạnh dài tương đương: góc giữa hai phần (vd góc chấn), không phải góc vát
    rc = g["ray_a"] if ci == 0 else g["ray_b"]
    rf = g["ray_b"] if ci == 0 else g["ray_a"]
    sa, sb, sh = arm_seg[ci]
    da, db = math.hypot(sa[0] - v[0], sa[1] - v[1]), math.hypot(sb[0] - v[0], sb[1] - v[1])
    P, Q = (sa, sb) if da <= db else (sb, sa)
    nb = [sg for sg in segs if sg is not arm_seg[ci] and
          (math.hypot(sg[0][0] - Q[0], sg[0][1] - Q[1]) <= JOINT_TOL or math.hypot(sg[1][0] - Q[0], sg[1][1] - Q[1]) <= JOINT_TOL)
          and abs((sg[1][0] - sg[0][0]) * (Q[1] - P[1]) - (sg[1][1] - sg[0][1]) * (Q[0] - P[0])) > 1e-6]
    nb_lines = {(round(min(x[0], y[0]), 4), round(min(x[1], y[1]), 4), round(max(x[0], y[0]), 4), round(max(x[1], y[1]), 4)) for x, y, _ in nb}
    if len(nb_lines) != 1:
        return None
    e0, e1, _ = nb[0]
    E = e1 if math.hypot(e0[0] - Q[0], e0[1] - Q[1]) <= JOINT_TOL else e0  # đầu kia của cạnh kề
    delta = float(new) - g["value"]
    sgn = 1.0 if (rf[0] * rc[1] - rf[1] * rc[0]) > 0 else -1.0
    ang = math.radians(delta) * sgn
    co, si = math.cos(ang), math.sin(ang)
    d = (Q[0] - P[0], Q[1] - P[1])
    d2 = (d[0] * co - d[1] * si, d[0] * si + d[1] * co)
    e = (E[0] - Q[0], E[1] - Q[1])
    den = d2[0] * e[1] - d2[1] * e[0]
    if abs(den) < 1e-9:
        return None
    # P + d2*t = Q + e*u
    w = (Q[0] - P[0], Q[1] - P[1])
    u = (w[0] * d2[1] - w[1] * d2[0]) / den
    if not (-1.0 <= u <= 0.9):
        return None  # đầu cạnh vát phải trượt TRONG cạnh kề (không vượt quá đầu kia)
    Q2 = (Q[0] + e[0] * u, Q[1] + e[1] * u)
    rc2 = (rc[0] * co - rc[1] * si, rc[0] * si + rc[1] * co)
    sim = math.degrees(math.acos(max(-1.0, min(1.0, rc2[0] * rf[0] + rc2[1] * rf[1]))))
    if abs(sim - float(new)) > 0.05:
        return None
    # Kích thước có chân tại đầu cạnh vát dời theo
    movers = [str(x.dxf.handle).upper() for x in island]
    for dm in msp.query("DIMENSION"):
        for k in ("defpoint", "defpoint2", "defpoint3", "defpoint4", "defpoint5"):
            if dm.dxf.hasattr(k):
                q = dm.dxf.get(k)
                if abs(float(q[0]) - Q[0]) <= JOINT_TOL and abs(float(q[1]) - Q[1]) <= JOINT_TOL:
                    movers.append(str(dm.dxf.handle).upper())
                    break
    # Kích thước góc: cạnh vát của nó xoay quanh P
    bis = (rf[0] + rc[0], rf[1] + rc[1])
    bl = math.hypot(*bis)
    if bl < 1e-9:
        return None
    n = (-bis[1] / bl, bis[0] / bl)
    if n[0] * rc[0] + n[1] * rc[1] < 0:
        n = (-n[0], -n[1])
    return {
        "point_moves": [{"from": [round(Q[0], 6), round(Q[1], 6)], "to": [round(Q2[0], 6), round(Q2[1], 6)],
                         "tolerance": JOINT_TOL, "target_handles": sorted(set(movers))}],
        "rotations": [{"center": [round(P[0], 6), round(P[1], 6)], "angle_deg": round(math.degrees(ang), 8),
                       "half_plane_normal": [round(n[0], 9), round(n[1], 9)], "target_handles": [],
                       "dim_handle": str(dim.dxf.handle).upper()}],
        "slide": round(math.hypot(Q2[0] - Q[0], Q2[1] - Q[1]), 3),
    }


def angle_targets(document_id: str, request_text: str, doc: Any) -> Dict[float, Tuple[float, List[str]]]:
    """{giá trị cũ: (giá trị mới, [handle góc])} cho các cặp 'A thành B' trỏ vào kích thước góc."""
    from backend.services.cad_chat_service import _extract_pairs
    from backend.services.drawing_understanding_service import _norm, focus_for_request, ready_understanding

    und = ready_understanding(document_id) or {}
    kinds = {str(d.get("handle") or "").upper(): d.get("kind") for d in und.get("dimensions") or []}
    cur: Dict[str, float] = {}
    angles: Dict[str, float] = {}
    for d in doc.modelspace().query("DIMENSION"):
        h = str(d.dxf.handle).upper()
        if (int(d.dxf.get("dimtype", 0)) & 7) in (2, 5):
            v = shown_angle(d)
            if v is not None:
                angles[h] = v
                cur[h] = v
    focus = focus_for_request(document_id, request_text, cur) if und else {}
    mentions_angle = "°" in request_text or " goc" in " " + _norm(request_text)
    out: Dict[float, Tuple[float, List[str]]] = {}
    for pair in _extract_pairs(request_text):
        old, new = float(pair["old"]), float(pair["new"])
        hs = [h for h in (focus.get(old) or []) if h in angles]
        if not hs and mentions_angle:
            hs = [h for h, v in angles.items() if abs(v - old) <= 0.05 and kinds.get(h, "angle") == "angle"]
        if hs:
            out[old] = (new, sorted(hs))
    return out


def plan_angle_edit(document_id: str, request_text: str, targets: List[Dict[str, Any]],
                    base_revision_id: Optional[str] = None, **meta: Any) -> Dict[str, Any]:
    """Trả kế hoạch (proposal) sẵn sàng tạo bản sửa; ValueError kèm lý do khi không sửa góc an toàn được."""
    import ezdxf

    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import _resolve_active_dwg_and_dxf
    from cad.edit_engine import digest

    folder = storage.folder(document_id)
    st = storage.read_status(document_id)
    _, source_dxf = _resolve_active_dwg_and_dxf(folder, st, base_revision_id)
    doc = ezdxf.readfile(str(source_dxf))
    msp = doc.modelspace()
    tg = angle_targets(document_id, request_text, doc)
    if not tg:
        raise ValueError("Không tìm thấy kích thước góc nào khớp yêu cầu.")

    ops: List[Dict[str, Any]] = []
    chamfer_ops: List[Dict[str, Any]] = []
    problems: List[str] = []
    edits_preview: List[Dict[str, Any]] = []
    done_islands: Dict[str, str] = {}
    for old, (new, handles) in tg.items():
        if not (0.0 < new < 180.0):
            problems.append(f"góc mới {new:g}° phải nằm trong khoảng 0–180°")
            continue
        for h in handles:
            dim = doc.entitydb.get(h)
            g = angle_geometry(dim) if dim is not None else None
            if not g:
                problems.append(f"không dựng được hai cạnh của góc {old:g}° ({h})")
                continue
            v, ra, rb = g["vertex"], g["ray_a"], g["ray_b"]
            seeds = [v] + [(float(dim.dxf.get(k)[0]), float(dim.dxf.get(k)[1])) for k in g["keys_a"] + g["keys_b"]]
            island = _island(msp, seeds, v)
            if not island:
                problems.append(f"góc {old:g}° ({h}) không tách được cụm hình của chi tiết")
                continue
            key = ",".join(sorted(str(e.dxf.handle) for e in island))
            if key in done_islands:
                continue  # hai kích thước cùng ghi một góc trên cùng cụm hình
            chamfer = _plan_chamfer(msp, dim, g, island, new)
            if chamfer:
                done_islands[key] = h
                chamfer_ops.append(chamfer)
                edits_preview.append({"handle": h, "old": old, "new": new, "kind": "angle", "mode": "chamfer",
                                      "slide_mm": chamfer["slide"]})
                continue
            op = plan_rotation(doc, dim, new, island, side_weights=_side_lengths(island))
            if op and not op.get("moving_points"):
                problems.append(f"cạnh của góc {old:g}° ({h}) không phải nét vẽ của chi tiết (vd góc giữa hai đường tâm "
                                f"chia đều) — không có hình nào để xoay")
                continue
            if not op:
                problems.append(f"góc {old:g}° ({h}) không xoay được tới {new:g}°")
                continue
            c = _bend_center(island, v, [ra, rb])
            if c != v:
                op["center"] = [round(c[0], 6), round(c[1], 6)]
            sim = rotated_value(dim, op)
            if sim is None or abs(sim - new) > 0.05:
                problems.append(f"mô phỏng góc {old:g}° ({h}) cho {sim if sim is None else round(sim, 2)}° thay vì {new:g}°")
                continue
            arm = min(max(math.hypot(float(dim.dxf.get(k)[0]) - v[0], float(dim.dxf.get(k)[1]) - v[1]) for k in ks)
                      for ks in (g["keys_a"], g["keys_b"]))
            far = _far_crossings(island, op, max(3.0, 0.25 * arm))
            broken = 0 if far else _joints_broken(island, op)
            if far:
                problems.append(
                    f"góc {old:g}° ({h}) không phải góc giữa hai phần tách rời: hình còn nối liền ở {far} chỗ ngoài đỉnh góc "
                    f"(vd góc vát trên cùng một tấm/thanh) — xoay sẽ làm méo chi tiết")
                continue
            if broken:
                problems.append(
                    f"góc {old:g}° ({h}) không phải cạnh tự do: xoay sẽ làm hở {broken} mối nối của hình "
                    f"(thường là góc vát / góc giữa hai cạnh của cùng một tấm) — cần nói rõ giữ cạnh nào")
                continue
            done_islands[key] = h
            ops.append(op)
            edits_preview.append({"handle": h, "old": old, "new": new, "kind": "angle",
                                  "moving_entities": op.pop("moving_points", 0)})
    if problems and not ops and not chamfer_ops:
        raise ValueError("Chưa sửa được kích thước góc: " + "; ".join(problems[:3]) + ".")
    if problems:
        raise ValueError("Chỉ sửa được một phần các góc được yêu cầu (" + "; ".join(problems[:3]) +
                         "). Chưa tạo bản sửa để tránh bản vẽ lệch nhau.")

    plan_id = uuid.uuid4().hex
    summary = "Sửa kích thước góc: " + ", ".join(f"{e['old']:g}° → {e['new']:g}°" for e in edits_preview[:4]) + \
        (". Góc vát: giữ đầu cạnh vát gần đỉnh, đầu kia trượt dọc cạnh kề." if chamfer_ops else "") + \
        (" Góc giữa hai phần: cạnh nhẹ hơn xoay quanh đỉnh (hoặc tâm cung uốn); phần còn lại giữ nguyên." if ops else "")
    for c in chamfer_ops:
        ops.extend(c["rotations"])
    point_moves = [pm for c in chamfer_ops for pm in c["point_moves"]]
    edit_batch = {"rotations": ops, "point_moves": point_moves, "text_updates": [], "dimension_verifications": [],
                  "dimension_handles_to_refresh": [], "auto_mark_revision": True}
    try:
        from backend.services.autonomous_dwg_pipeline import _build_concise_revision_note
        edit_batch["revision_note"] = _build_concise_revision_note(request_text)
    except Exception:
        edit_batch["revision_note"] = request_text[:120]
    edit_batch["revision_author"] = str(meta.get("author_name") or meta.get("author_username") or "AI CAD").strip() or "AI CAD"
    plan_payload = {"summary": summary, "edits": edits_preview, "operations": [{"type": "rotate_angle", **e} for e in edits_preview],
                    "dependencies": [], "questions": [], "warnings": [
                        "Phép xoay áp dụng trên hình chiếu có ghi góc; hình chiếu khác của cùng chi tiết (nếu có) cần kiểm tra lại."],
                    "explanation": summary}
    proposal: Dict[str, Any] = {
        "id": plan_id, "document_id": document_id, "status": "proposal_only",
        "request": request_text, "user_request": request_text,
        "target_ids": [t.get("id") for t in targets], "targets": targets,
        "root_target_ids": [t.get("id") for t in targets],
        "changed_targets": [], "affected_components": [], "sub_requests": [request_text],
        "sub_request_details": [], "root_bom_refs": [], "scope_links": [], "review_only_ids": [],
        "provider": "rules", "model": "angle_rotation", "planner": "autonomous_zero_shot_3d",
        "edits": edits_preview, "operations": plan_payload["operations"], "source_hash": digest(source_dxf),
        "plan": plan_payload, "autocad_edit_batch": edit_batch, "execution_available": True,
        "explanation": summary, "message": summary,
        "edit_gate": {"status": "ready", "allowed_for_execution": True, "preview_only": False,
                      "blocking_reasons": [], "relationship_evidence": []},
        "relationship_evidence": [],
    }
    if base_revision_id:
        proposal["base_revision_id"] = base_revision_id
    for k, v in meta.items():
        if v:
            proposal[k] = v
    out = folder / "change-plans"
    out.mkdir(exist_ok=True)
    storage.write_json(out / f"{plan_id}.json", proposal)
    logger.info("Angle edit plan %s: %s", plan_id, edits_preview)
    return proposal
