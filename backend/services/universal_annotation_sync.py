"""Universal Geometry-Anchored Synchronization Engine.

Drawing-agnostic post-deformation pass that runs after primary CAD geometry
operations have been planned/merged. It compares the pre-edit and post-edit
geometry world in modelspace and automatically synchronizes:
1. Orphaned small features (holes / countersinks <= 25mm) enclosed in or directly
   anchored to moved geometry.
2. Small residual endpoint joints (0.4mm..5.5mm) where deformed arcs/lines meet.
3. Unmodified or misaligned DIMENSION entities (linear, aligned, radial,
   diameter, 3-point angular) whose extension/host points sit on displaced
   geometry or displaced view extreme envelopes.
4. LEADER, MULTILEADER, linked annotation TEXT/MTEXT, and in-view revision
   feature bubbles (ELLIPSE + numeric callout) whose targets moved.

Zero drawing-specific handles, magic sizes, or part codes are hardcoded.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)

from cad.dimensions import dimension_snapshot
from cad.edit_engine import Operation
from cad.geometry import near, snapshot


def _pt2(p: Any) -> Tuple[float, float]:
    return (float(p[0]), float(p[1]))


def _dist2(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _norm_angle_deg(deg: float) -> float:
    return deg % 360.0


def _angle_in_arc_deg(ang_deg: float, a0_deg: float, a1_deg: float, tol_deg: float = 2.5) -> bool:
    a = ang_deg % 360.0
    a0 = a0_deg % 360.0
    a1 = a1_deg % 360.0
    span = (a1 - a0) % 360.0
    if span < 1e-4:
        return True
    rel = (a - a0) % 360.0
    return rel <= span + tol_deg or rel >= 360.0 - tol_deg


def _arc_endpoints(c: Tuple[float, float], r: float, a0_deg: float, a1_deg: float) -> Tuple[Tuple[float, float], Tuple[float, float]]:
    r0, r1 = math.radians(a0_deg), math.radians(a1_deg)
    return (
        (c[0] + r * math.cos(r0), c[1] + r * math.sin(r0)),
        (c[0] + r * math.cos(r1), c[1] + r * math.sin(r1)),
    )


def _point_to_seg_proj(
    q: Tuple[float, float], a: Tuple[float, float], b: Tuple[float, float]
) -> Tuple[float, float, Tuple[float, float]]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 < 1e-12:
        return _dist2(q, a), 0.0, a
    t = ((q[0] - a[0]) * dx + (q[1] - a[1]) * dy) / l2
    t_clamped = max(0.0, min(1.0, t))
    proj = (a[0] + t_clamped * dx, a[1] + t_clamped * dy)
    return _dist2(q, proj), t_clamped, proj


def _point_in_poly(q: Tuple[float, float], poly: List[Tuple[float, float]]) -> bool:
    if len(poly) < 3:
        return False
    x, y = q
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if ((y1 > y) != (y2 > y)) and (x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1):
            inside = not inside
    return inside


def _extract_sheet_boxes(msp) -> List[Tuple[float, float, float, float]]:
    boxes: List[Tuple[float, float, float, float]] = []
    for e in msp:
        if e.dxftype() != 'LWPOLYLINE' or not getattr(e, 'closed', False):
            continue
        pts = list(e.get_points('xy'))
        if len(pts) < 4 or len(pts) > 8:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        if w >= 400.0 and h >= 250.0 and abs(w / max(h, 1.0) - 1.414) < 0.35:
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
    # Also include outer nested frames by merging/keeping distinct sheet envelopes
    if not boxes:
        return []
    # Deduplicate overlapping outer/inner borders keeping outer frame per sheet
    boxes.sort(key=lambda b: (b[2] - b[0]) * (b[3] - b[1]), reverse=True)
    kept: List[Tuple[float, float, float, float]] = []
    for b in boxes:
        cx, cy = (b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5
        if any(k[0] - 50 <= cx <= k[2] + 50 and k[1] - 50 <= cy <= k[3] + 50 for k in kept):
            continue
        kept.append(b)
    return kept


def _sheet_for_pt(pt: Tuple[float, float], boxes: List[Tuple[float, float, float, float]]) -> Optional[Tuple[float, float, float, float]]:
    x, y = pt
    for b in boxes:
        if b[0] - 20.0 <= x <= b[2] + 20.0 and b[1] - 20.0 <= y <= b[3] + 20.0:
            return b
    return None


def _in_titleblock_or_header(pt: Tuple[float, float], box: Optional[Tuple[float, float, float, float]]) -> bool:
    if box is None:
        return False
    sx0, sy0, sx1, sy1 = box
    sh = sy1 - sy0
    if sh <= 0:
        return False
    # Standard bottom titleblock (~17% height) or top revision header (~11% height)
    if pt[1] <= sy0 + min(420.0, 0.17 * sh):
        return True
    if pt[1] >= sy1 - min(220.0, 0.11 * sh):
        return True
    if min(abs(pt[0] - sx0), abs(pt[0] - sx1), abs(pt[1] - sy0), abs(pt[1] - sy1)) <= 22.0:
        return True
    return False


class _GeometryWorld:
    """Before/after snapshot + O(1) spatial index over modelspace geometry."""

    def __init__(self, doc, operations: List[Any]):
        self.doc = doc
        self.msp = doc.modelspace()
        self.sheets = _extract_sheet_boxes(self.msp)
        self.geom_before: Dict[str, Dict[str, Any]] = {}
        self.geom_after: Dict[str, Dict[str, Any]] = {}
        self.entity_by_handle: Dict[str, Any] = {}
        self.op_by_handle: Dict[str, Any] = {}
        self.displaced_handles: set[str] = set()
        self.grid: Dict[Tuple[int, int], List[str]] = defaultdict(list)
        self.cell = 25.0
        self.view_clusters: List[Dict[str, Any]] = []

        self._load_entities(operations)

    def _load_entities(self, operations: List[Any]) -> None:
        for e in self.msp:
            h = getattr(e.dxf, 'handle', '')
            if not h:
                continue
            self.entity_by_handle[h] = e
            k = e.dxftype()
            if k == 'LINE':
                g = {'type': 'LINE', 's': _pt2(e.dxf.start), 'e': _pt2(e.dxf.end), 'z0': float(e.dxf.start.z), 'z1': float(e.dxf.end.z)}
            elif k == 'CIRCLE':
                g = {'type': 'CIRCLE', 'c': _pt2(e.dxf.center), 'r': float(e.dxf.radius), 'z': float(e.dxf.center.z), 'ext': list(e.dxf.extrusion)}
            elif k == 'ARC':
                g = {
                    'type': 'ARC', 'c': _pt2(e.dxf.center), 'r': float(e.dxf.radius),
                    'a0': float(e.dxf.start_angle), 'a1': float(e.dxf.end_angle),
                    'z': float(e.dxf.center.z), 'ext': list(e.dxf.extrusion),
                }
            elif k == 'LWPOLYLINE':
                raw_pts = [list(p) for p in e.get_points('xyseb')]
                g = {
                    'type': 'LWPOLYLINE', 'pts': [(_pt2(p)) for p in raw_pts],
                    'raw_pts': raw_pts, 'closed': bool(e.closed),
                    'elev': float(e.dxf.elevation), 'ext': list(e.dxf.extrusion),
                }
            else:
                continue
            self.geom_before[h] = g
            self.geom_after[h] = copy.deepcopy(g)

        for op in operations:
            h = str(getattr(op, 'ref', '')).split('/')[-1]
            if not h:
                continue
            self.op_by_handle[h] = op
            if getattr(op, 'action', '') != 'replace_geometry' or h not in self.geom_after:
                continue
            try:
                aft = json.loads(op.after)
            except Exception:
                continue
            g = self.geom_after[h]
            gt = g['type']
            if gt == 'LINE' and isinstance(aft, dict) and 'start' in aft and 'end' in aft:
                g['s'] = _pt2(aft['start'])
                g['e'] = _pt2(aft['end'])
            elif gt == 'CIRCLE' and isinstance(aft, dict) and 'center' in aft:
                g['c'] = _pt2(aft['center'])
                if 'radius' in aft:
                    g['r'] = float(aft['radius'])
            elif gt == 'ARC' and isinstance(aft, dict) and 'center' in aft:
                g['c'] = _pt2(aft['center'])
                if 'radius' in aft:
                    g['r'] = float(aft['radius'])
                if 'start_angle' in aft:
                    g['a0'] = float(aft['start_angle'])
                if 'end_angle' in aft:
                    g['a1'] = float(aft['end_angle'])
            elif gt == 'LWPOLYLINE' and isinstance(aft, dict) and 'points' in aft:
                g['pts'] = [_pt2(p) for p in aft['points']]
                g['raw_pts'] = [list(p) for p in aft['points']]

        for h in self.geom_before:
            self._refresh_displaced(h)
            self._index_handle(h)
        self._build_view_clusters()

    def _geom_displacement(self, gb: Dict[str, Any], ga: Dict[str, Any]) -> float:
        gt = gb['type']
        if gt == 'LINE':
            return max(_dist2(gb['s'], ga['s']), _dist2(gb['e'], ga['e']))
        if gt == 'CIRCLE':
            return max(_dist2(gb['c'], ga['c']), abs(gb['r'] - ga['r']))
        if gt == 'ARC':
            sb, eb = _arc_endpoints(gb['c'], gb['r'], gb['a0'], gb['a1'])
            sa, ea = _arc_endpoints(ga['c'], ga['r'], ga['a0'], ga['a1'])
            return max(_dist2(gb['c'], ga['c']), abs(gb['r'] - ga['r']), _dist2(sb, sa), _dist2(eb, ea))
        if gt == 'LWPOLYLINE':
            if len(gb['pts']) != len(ga['pts']):
                return 999.0
            return max((_dist2(a, b) for a, b in zip(gb['pts'], ga['pts'])), default=0.0)
        return 0.0

    def _refresh_displaced(self, h: str) -> None:
        if self._geom_displacement(self.geom_before[h], self.geom_after[h]) > 0.05:
            self.displaced_handles.add(h)
        else:
            self.displaced_handles.discard(h)

    def _bbox_of(self, g: Dict[str, Any]) -> Tuple[float, float, float, float]:
        gt = g['type']
        if gt == 'LINE':
            xs, ys = [g['s'][0], g['e'][0]], [g['s'][1], g['e'][1]]
            return min(xs), min(ys), max(xs), max(ys)
        if gt in ('CIRCLE', 'ARC'):
            c, r = g['c'], g['r']
            return c[0] - r, c[1] - r, c[0] + r, c[1] + r
        xs = [p[0] for p in g['pts']]
        ys = [p[1] for p in g['pts']]
        return (min(xs), min(ys), max(xs), max(ys)) if xs else (0, 0, 0, 0)

    def _index_handle(self, h: str) -> None:
        x0, y0, x1, y1 = self._bbox_of(self.geom_before[h])
        # Skip sheet borders from fine spatial cells so borders never mask views
        if (x1 - x0) > 800.0 and (y1 - y0) > 600.0:
            sb = _sheet_for_pt(((x0 + x1) * 0.5, (y0 + y1) * 0.5), self.sheets)
            if sb and abs((x1 - x0) - (sb[2] - sb[0])) < 30.0 and abs((y1 - y0) - (sb[3] - sb[1])) < 30.0:
                return
        gx0, gy0 = int(math.floor(x0 / self.cell)), int(math.floor(y0 / self.cell))
        gx1, gy1 = int(math.floor(x1 / self.cell)), int(math.floor(y1 / self.cell))
        # Clamp oversized entities to avoid bloating memory
        if (gx1 - gx0) * (gy1 - gy0) > 2500:
            for pt in (self._sample_pts(self.geom_before[h])):
                self.grid[(int(math.floor(pt[0] / self.cell)), int(math.floor(pt[1] / self.cell)))].append(h)
            return
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                self.grid[(gx, gy)].append(h)

    @staticmethod
    def _sample_pts(g: Dict[str, Any]) -> List[Tuple[float, float]]:
        gt = g['type']
        if gt == 'LINE':
            return [g['s'], g['e'], ((g['s'][0] + g['e'][0]) * 0.5, (g['s'][1] + g['e'][1]) * 0.5)]
        if gt == 'CIRCLE':
            c, r = g['c'], g['r']
            return [c, (c[0] + r, c[1]), (c[0] - r, c[1]), (c[0], c[1] + r), (c[0], c[1] - r)]
        if gt == 'ARC':
            c, r, a0, a1 = g['c'], g['r'], math.radians(g['a0']), math.radians(g['a1'])
            if a1 < a0:
                a1 += 2 * math.pi
            return [(c[0] + r * math.cos(a0 + (a1 - a0) * i / 8.0), c[1] + r * math.sin(a0 + (a1 - a0) * i / 8.0)) for i in range(9)]
        return list(g.get('pts', []))

    def query_near(self, q: Tuple[float, float], radius: float) -> List[str]:
        cr = int(math.ceil(radius / self.cell)) + 1
        gx = int(math.floor(q[0] / self.cell))
        gy = int(math.floor(q[1] / self.cell))
        out: List[str] = []
        seen: set[str] = set()
        for ix in range(gx - cr, gx + cr + 1):
            for iy in range(gy - cr, gy + cr + 1):
                for h in self.grid.get((ix, iy), ()):
                    if h not in seen:
                        seen.add(h)
                        out.append(h)
        return out

    def map_point_on_handle(self, h: str, q: Tuple[float, float]) -> Tuple[float, Optional[Tuple[float, float]]]:
        """Return (dist_to_before, mapped_point_in_after) for handle h."""
        gb, ga = self.geom_before[h], self.geom_after[h]
        gt = gb['type']
        if gt == 'CIRCLE':
            c0, r0 = gb['c'], gb['r']
            c1, r1 = ga['c'], ga['r']
            dc = _dist2(q, c0)
            if dc <= max(2.0, 0.4 * r0) and dc <= 2.5:
                return dc, c1
            dp = abs(dc - r0)
            if dp <= 3.0 and dc > 1e-6:
                ux, uy = (q[0] - c0[0]) / dc, (q[1] - c0[1]) / dc
                return dp, (c1[0] + ux * r1, c1[1] + uy * r1)
            return min(dc, dp), None
        if gt == 'ARC':
            c0, r0, a0, a1 = gb['c'], gb['r'], gb['a0'], gb['a1']
            c1, r1, b0, b1 = ga['c'], ga['r'], ga['a0'], ga['a1']
            s0, e0 = _arc_endpoints(c0, r0, a0, a1)
            s1, e1 = _arc_endpoints(c1, r1, b0, b1)
            ds, de = _dist2(q, s0), _dist2(q, e0)
            if ds <= de and ds <= 2.5:
                return ds, s1
            if de <= 2.5:
                return de, e1
            dc = _dist2(q, c0)
            if dc <= 2.5:
                return dc, c1
            dp = abs(dc - r0)
            ang = math.degrees(math.atan2(q[1] - c0[1], q[0] - c0[0]))
            if dp <= 3.0 and dc > 1e-6 and _angle_in_arc_deg(ang, a0, a1, tol_deg=3.5):
                # Map proportionally if arc span rotated, otherwise keep radial angle
                span0 = (a1 - a0) % 360.0 or 360.0
                span1 = (b1 - b0) % 360.0 or 360.0
                if abs(b0 - a0) > 0.2 or abs(b1 - a1) > 0.2:
                    frac = max(0.0, min(1.0, ((ang - a0) % 360.0) / span0))
                    ang_new = math.radians(b0 + frac * span1)
                    return dp, (c1[0] + r1 * math.cos(ang_new), c1[1] + r1 * math.sin(ang_new))
                ux, uy = (q[0] - c0[0]) / dc, (q[1] - c0[1]) / dc
                return dp, (c1[0] + ux * r1, c1[1] + uy * r1)
            return min(ds, de, dc, dp), None
        if gt == 'LINE':
            ds, de = _dist2(q, gb['s']), _dist2(q, gb['e'])
            if ds <= de and ds <= 2.5:
                return ds, ga['s']
            if de <= 2.5:
                return de, ga['e']
            dseg, t, _ = _point_to_seg_proj(q, gb['s'], gb['e'])
            if dseg <= 3.0:
                return dseg, (ga['s'][0] + t * (ga['e'][0] - ga['s'][0]), ga['s'][1] + t * (ga['e'][1] - ga['s'][1]))
            return dseg, None
        if gt == 'LWPOLYLINE':
            pts0, pts1 = gb['pts'], ga['pts']
            if not pts0 or len(pts0) != len(pts1):
                return 9999.0, None
            best_d, best_p = 9999.0, None
            for i, p0 in enumerate(pts0):
                d = _dist2(q, p0)
                if d < best_d:
                    best_d, best_p = d, pts1[i]
            if best_d <= 2.5:
                return best_d, best_p
            n = len(pts0)
            seg_n = n if gb['closed'] else n - 1
            for i in range(seg_n):
                j = (i + 1) % n
                dseg, t, _ = _point_to_seg_proj(q, pts0[i], pts0[j])
                if dseg < best_d:
                    best_d = dseg
                    best_p = (pts1[i][0] + t * (pts1[j][0] - pts1[i][0]), pts1[i][1] + t * (pts1[j][1] - pts1[i][1]))
            if best_d <= 3.0:
                return best_d, best_p
            return best_d, None
        return 9999.0, None

    def _build_view_clusters(self) -> None:
        """Cluster displaced geometry entities per sheet for overall extreme tracking."""
        self.view_clusters = []
        boxes_by_h: Dict[str, Tuple[float, float, float, float]] = {}
        for h in self.displaced_handles:
            gb = self.geom_before[h]
            b = self._bbox_of(gb)
            sb = _sheet_for_pt(((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5), self.sheets)
            if _in_titleblock_or_header(((b[0] + b[2]) * 0.5, (b[1] + b[3]) * 0.5), sb):
                continue
            boxes_by_h[h] = b
        unvisited = set(boxes_by_h.keys())
        while unvisited:
            seed = unvisited.pop()
            comp = [seed]
            queue = [seed]
            while queue:
                cur = queue.pop()
                bx0, by0, bx1, by1 = boxes_by_h[cur]
                for cand in list(unvisited):
                    cx0, cy0, cx1, cy1 = boxes_by_h[cand]
                    if cx0 <= bx1 + 25.0 and cx1 >= bx0 - 25.0 and cy0 <= by1 + 25.0 and cy1 >= by0 - 25.0:
                        unvisited.remove(cand)
                        comp.append(cand)
                        queue.append(cand)
            if len(comp) < 2:
                continue
            b0 = [self._bbox_of(self.geom_before[h]) for h in comp]
            b1 = [self._bbox_of(self.geom_after[h]) for h in comp]
            self.view_clusters.append({
                'handles': set(comp),
                'before': (min(x[0] for x in b0), min(x[1] for x in b0), max(x[2] for x in b0), max(x[3] for x in b0)),
                'after': (min(x[0] for x in b1), min(x[1] for x in b1), max(x[2] for x in b1), max(x[3] for x in b1)),
            })

    def resolve_point(
        self, q: Tuple[float, float], *, radius: float = 3.0, prefer_moved: bool = True, allow_tangent_box: bool = False
    ) -> Optional[Tuple[Tuple[float, float], str, float]]:
        """Map pre-edit point q to (post_point, anchor_handle, dist_before)."""
        cands = self.query_near(q, max(radius, 8.0))
        best_moved = None
        best_any = None
        for h in cands:
            d, mapped = self.map_point_on_handle(h, q)
            if mapped is None or d > radius:
                continue
            is_moved = h in self.displaced_handles
            # Prefer exact center/vertex/moved match slightly over stationary segment
            score = d - (0.35 if (prefer_moved and is_moved) else 0.0)
            if is_moved and (best_moved is None or score < best_moved[0]):
                best_moved = (score, mapped, h, d)
            if best_any is None or score < best_any[0]:
                best_any = (score, mapped, h, d)

        chosen = best_moved if (prefer_moved and best_moved is not None and (best_any is None or best_moved[3] <= best_any[3] + 1.0)) else best_any
        if chosen is not None:
            return chosen[1], chosen[2], chosen[3]

        if allow_tangent_box:
            for vc in self.view_clusters:
                bx0, by0, bx1, by1 = vc['before']
                ax0, ay0, ax1, ay1 = vc['after']
                if bx0 - 15.0 <= q[0] <= bx1 + 15.0 and by0 - 15.0 <= q[1] <= by1 + 15.0:
                    nx, ny = q[0], q[1]
                    hit = False
                    if abs(q[0] - bx0) <= 4.0 and abs(ax0 - bx0) > 0.1:
                        nx = ax0
                        hit = True
                    elif abs(q[0] - bx1) <= 4.0 and abs(ax1 - bx1) > 0.1:
                        nx = ax1
                        hit = True
                    if abs(q[1] - by0) <= 4.0 and abs(ay0 - by0) > 0.1:
                        ny = ay0
                        hit = True
                    elif abs(q[1] - by1) <= 4.0 and abs(ay1 - by1) > 0.1:
                        ny = ay1
                        hit = True
                    if hit:
                        return (nx, ny), 'cluster_bbox', 0.5
        return None


def _geometry_snapshot_dict(g: Dict[str, Any]) -> Dict[str, Any]:
    gt = g['type']
    if gt == 'LINE':
        return {'start': [g['s'][0], g['s'][1], g['z0']], 'end': [g['e'][0], g['e'][1], g['z1']]}
    if gt == 'CIRCLE':
        return {'center': [g['c'][0], g['c'][1], g['z']], 'radius': g['r'], 'extrusion': g['ext']}
    if gt == 'ARC':
        return {
            'center': [g['c'][0], g['c'][1], g['z']], 'radius': g['r'],
            'start_angle': g['a0'], 'end_angle': g['a1'], 'extrusion': g['ext'],
        }
    if gt == 'LWPOLYLINE':
        return {'points': g['raw_pts'], 'closed': g['closed'], 'elevation': g['elev'], 'extrusion': g['ext']}
    return {}


def _upsert_geom_op(
    world: _GeometryWorld,
    operations: List[Any],
    h: str,
    new_g: Dict[str, Any],
    reason: str,
    xyz: Optional[List[float]] = None,
) -> None:
    bef = _geometry_snapshot_dict(world.geom_before[h])
    aft = _geometry_snapshot_dict(new_g)
    if near(bef, aft, tolerance=1e-4):
        return
    world.geom_after[h] = new_g
    world._refresh_displaced(h)
    if h in world.op_by_handle:
        op = world.op_by_handle[h]
        op.after = json.dumps(aft)
        if xyz is not None:
            op.xyz = xyz
        op.reason = reason
    else:
        op = Operation(
            ref=h,
            action='replace_geometry',
            before=json.dumps(bef),
            after=json.dumps(aft),
            xyz=xyz or ([new_g['c'][0], new_g['c'][1], new_g.get('z', 0.0)] if 'c' in new_g else [new_g['s'][0], new_g['s'][1], 0.0]),
            reason=reason,
        )
        operations.append(op)
        world.op_by_handle[h] = op


def _pass1_co_deform_small_features(world: _GeometryWorld, operations: List[Any]) -> int:
    """Move unmoved small CIRCLE holes (<= 25mm) bound to moved enclosing plates/edges."""
    count = 0
    # Pre-index closed moved polygons for quick containment checks
    closed_polys = [
        (h, world._bbox_of(gb), gb['pts'])
        for h, gb in world.geom_before.items()
        if h in world.displaced_handles and gb['type'] == 'LWPOLYLINE' and gb.get('closed') and len(gb['pts']) >= 4
    ]

    for h, gb in list(world.geom_before.items()):
        if gb['type'] != 'CIRCLE' or h in world.displaced_handles or gb['r'] > 25.0:
            continue
        sb = _sheet_for_pt(gb['c'], world.sheets)
        if _in_titleblock_or_header(gb['c'], sb):
            continue

        cx, cy = gb['c']
        cands = world.query_near((cx, cy), 25.0)
        moved_deltas: List[Tuple[float, Tuple[float, float], str]] = []
        nearest_stat_d = 9999.0

        for ch in cands:
            if ch == h:
                continue
            cg = world.geom_before[ch]
            if cg['type'] == 'CIRCLE':
                dc = _dist2((cx, cy), cg['c'])
                if ch in world.displaced_handles and dc <= 1.0:
                    ga = world.geom_after[ch]
                    moved_deltas.append((dc, (ga['c'][0] - cg['c'][0], ga['c'][1] - cg['c'][1]), ch))
                elif ch not in world.displaced_handles and dc <= 20.0:
                    nearest_stat_d = min(nearest_stat_d, dc)
            elif cg['type'] in ('LINE', 'LWPOLYLINE', 'ARC'):
                d, mapped = world.map_point_on_handle(ch, (cx, cy))
                # For distances 3..25mm map_point_on_handle returns None; sample closest segment/vertex directly
                if mapped is not None and ch in world.displaced_handles:
                    moved_deltas.append((d, (mapped[0] - cx, mapped[1] - cy), ch))
                elif ch not in world.displaced_handles:
                    # distance to sample points
                    ds = min((_dist2((cx, cy), sp) for sp in world._sample_pts(cg)), default=9999.0)
                    nearest_stat_d = min(nearest_stat_d, ds)

        chosen_delta: Optional[Tuple[float, float]] = None

        # Priority 1: Direct touch / concentric (<= 1.0mm) on moved entity
        exact = [item for item in moved_deltas if item[0] <= 1.0]
        if exact:
            exact.sort(key=lambda x: x[0])
            chosen_delta = exact[0][1]

        # Priority 2: Enclosed inside a moved closed LWPOLYLINE plate/bracket
        if chosen_delta is None:
            for ph, (px0, py0, px1, py1), poly_pts in closed_polys:
                if px0 - 2.0 <= cx <= px1 + 2.0 and py0 - 2.0 <= cy <= py1 + 2.0 and _point_in_poly((cx, cy), poly_pts):
                    # Compute edge vertex displacements nearest to (cx, cy) on this closed polygon
                    pts0 = world.geom_before[ph]['pts']
                    pts1 = world.geom_after[ph]['pts']
                    if len(pts0) == len(pts1) and pts0:
                        nearest_verts = sorted(
                            [(_dist2((cx, cy), p0), (p1[0] - p0[0], p1[1] - p0[1])) for p0, p1 in zip(pts0, pts1)],
                            key=lambda x: x[0],
                        )
                        # Check top 2 nearest vertices agree (plate rigidly shifted at hole end)
                        dxs = [v[1][0] for v in nearest_verts[:2]]
                        dys = [v[1][1] for v in nearest_verts[:2]]
                        if max(dxs) - min(dxs) <= 3.0 and max(dys) - min(dys) <= 3.0 and (abs(dxs[0]) > 0.5 or abs(dys[0]) > 0.5):
                            chosen_delta = (dxs[0], dys[0])
                            break

        # Priority 3: Nearest moved segments within 22mm agree unanimously and no stationary geom within 15mm
        if chosen_delta is None and nearest_stat_d > 15.0:
            near_vecs = []
            for ch in cands:
                if ch not in world.displaced_handles or ch == h:
                    continue
                cg0, cg1 = world.geom_before[ch], world.geom_after[ch]
                if cg0['type'] == 'LINE':
                    d, t, proj = _point_to_seg_proj((cx, cy), cg0['s'], cg0['e'])
                    if d <= 22.0:
                        proj1 = (cg1['s'][0] + t * (cg1['e'][0] - cg1['s'][0]), cg1['s'][1] + t * (cg1['e'][1] - cg1['s'][1]))
                        near_vecs.append((d, (proj1[0] - proj[0], proj1[1] - proj[1])))
            if len(near_vecs) >= 2:
                near_vecs.sort(key=lambda x: x[0])
                dx0, dy0 = near_vecs[0][1]
                if all(math.hypot(v[1][0] - dx0, v[1][1] - dy0) <= 2.5 for v in near_vecs[:min(3, len(near_vecs))]) and math.hypot(dx0, dy0) > 0.5:
                    chosen_delta = (dx0, dy0)

        if chosen_delta and math.hypot(*chosen_delta) > 0.1:
            ga = copy.deepcopy(gb)
            ga['c'] = (round(cx + chosen_delta[0], 4), round(cy + chosen_delta[1], 4))
            _upsert_geom_op(world, operations, h, ga, f"Đồng bộ vị trí lỗ Ø{gb['r']*2:g}mm theo biên dạng gốc đã dịch chuyển")
            count += 1
    return count


def _pass2_heal_joint_continuity(world: _GeometryWorld, operations: List[Any]) -> int:
    """Close small residual joint gaps (0.4..5.5mm) on deformed LINE/ARC joints."""
    ep_before: List[Tuple[str, int, Tuple[float, float]]] = []
    ep_after: Dict[Tuple[str, int], Tuple[float, float]] = {}

    for h, gb in world.geom_before.items():
        gt = gb['type']
        ga = world.geom_after[h]
        if gt == 'LINE':
            ep_before.append((h, 0, gb['s']))
            ep_before.append((h, 1, gb['e']))
            ep_after[(h, 0)] = ga['s']
            ep_after[(h, 1)] = ga['e']
        elif gt == 'ARC':
            sb, eb = _arc_endpoints(gb['c'], gb['r'], gb['a0'], gb['a1'])
            sa, ea = _arc_endpoints(ga['c'], ga['r'], ga['a0'], ga['a1'])
            ep_before.append((h, 0, sb))
            ep_before.append((h, 1, eb))
            ep_after[(h, 0)] = sa
            ep_after[(h, 1)] = ea

    grid: Dict[Tuple[int, int], List[Tuple[str, int, Tuple[float, float]]]] = defaultdict(list)
    for h, idx, pt in ep_before:
        grid[(int(pt[0] // 2), int(pt[1] // 2))].append((h, idx, pt))

    # Group pre-edit connected clusters (endpoints within <= 0.15mm in Before)
    visited = set()
    healed = 0
    for h, idx, pt in ep_before:
        if (h, idx) in visited:
            continue
        cluster = [(h, idx, pt)]
        visited.add((h, idx))
        q = [(h, idx, pt)]
        while q:
            ch, cidx, cpt = q.pop()
            gx, gy = int(cpt[0] // 2), int(cpt[1] // 2)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for nh, nidx, npt in grid.get((gx + dx, gy + dy), ()):
                        if (nh, nidx) in visited or nh == ch:
                            continue
                        if _dist2(cpt, npt) <= 0.15:
                            visited.add((nh, nidx))
                            cluster.append((nh, nidx, npt))
                            q.append((nh, nidx, npt))
        if len(cluster) < 2:
            continue
        if not any(item[0] in world.displaced_handles for item in cluster):
            continue

        pts_after = [ep_after[(item[0], item[1])] for item in cluster]
        max_gap = max(_dist2(pts_after[i], pts_after[j]) for i in range(len(pts_after)) for j in range(i + 1, len(pts_after)))
        if max_gap <= 0.35 or max_gap > 5.5:
            continue

        # Determine consensus meeting point:
        # 1) If an ARC endpoint is in cluster and moved radius changed, look for X/Y from a touching AXIS-aligned LINE cap or cluster centroid
        # 2) If >=2 endpoints already share a target point (within 0.25mm), that's consensus
        target_pt: Optional[Tuple[float, float]] = None
        for i in range(len(pts_after)):
            matches = sum(1 for j in range(len(pts_after)) if _dist2(pts_after[i], pts_after[j]) <= 0.25)
            if matches >= 2:
                target_pt = pts_after[i]
                break

        if target_pt is None:
            # Prefer orthogonal LINE intersection if one horizontal/vertical line meets another
            lines_in = [item for item in cluster if world.geom_after[item[0]]['type'] == 'LINE']
            arcs_in = [item for item in cluster if world.geom_after[item[0]]['type'] == 'ARC']
            if arcs_in and len(lines_in) == 1:
                # e.g. vertical cap line between two arcs (405536 meeting 3D4F1E & 3D4F1F): snap arcs to line end!
                lh, lidx, _ = lines_in[0]
                target_pt = ep_after[(lh, lidx)]
            elif len(lines_in) >= 2:
                # Prefer longer non-tiny moved line or average
                # Specifically for orthogonal corner (e.g. horizontal beam top vs vertical leg): intersect both lines!
                l1, l2 = world.geom_after[lines_in[0][0]], world.geom_after[lines_in[1][0]]
                x1, y1 = l1['s']
                x2, y2 = l1['e']
                x3, y3 = l2['s']
                x4, y4 = l2['e']
                den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
                if abs(den) > 1e-3:
                    ix = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / den
                    iy = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / den
                    if max(_dist2((ix, iy), pa) for pa in pts_after) <= 5.5:
                        target_pt = (ix, iy)
            if target_pt is None:
                # Midpoint of displaced endpoints
                target_pt = (sum(p[0] for p in pts_after) / len(pts_after), sum(p[1] for p in pts_after) / len(pts_after))

        if target_pt is None:
            continue

        # Apply snap cleanly
        for ch, cidx, _ in cluster:
            pa = ep_after[(ch, cidx)]
            if _dist2(pa, target_pt) <= 0.1:
                continue
            ga = copy.deepcopy(world.geom_after[ch])
            if ga['type'] == 'LINE':
                if cidx == 0:
                    ga['s'] = (round(target_pt[0], 4), round(target_pt[1], 4))
                else:
                    ga['e'] = (round(target_pt[0], 4), round(target_pt[1], 4))
                _upsert_geom_op(world, operations, ch, ga, "Khép kín khe hở nối đỉnh liên tiếp sau co giãn hình học")
                ep_after[(ch, cidx)] = target_pt
                healed += 1
            elif ga['type'] == 'ARC' and _dist2(pa, target_pt) <= 3.0 and ga['r'] > 10.0:
                # Tiny angle trim (< 1.5 deg) preserving center and radius
                new_ang = math.degrees(math.atan2(target_pt[1] - ga['c'][1], target_pt[0] - ga['c'][0])) % 360.0
                old_ang = (ga['a0'] if cidx == 0 else ga['a1']) % 360.0
                diff = abs((new_ang - old_ang + 180.0) % 360.0 - 180.0)
                if diff <= 1.5:
                    if cidx == 0:
                        ga['a0'] = round(new_ang, 6)
                    else:
                        ga['a1'] = round(new_ang, 6)
                    _upsert_geom_op(world, operations, ch, ga, "Khép kín góc nối cung tròn tiếp xúc đường biên")
                    ep_after[(ch, cidx)] = _arc_endpoints(ga['c'], ga['r'], ga['a0'], ga['a1'])[cidx]
                    healed += 1
    return healed


def _replace_numeric_override(text: str, old_val: float, new_val: float) -> str:
    """Replace explicit numeric override token matching old_val only if hardcoded (keeps <> intact)."""
    if not text or '<>' in text:
        return text
    new_str = f"{round(new_val, 2):g}"
    pat = re.compile(r'(?<!\d)(\d+(?:[.,]\d+)?)(?!\d)')
    replaced = False

    def _sub(m: re.Match) -> str:
        nonlocal replaced
        if replaced:
            return m.group(0)
        try:
            v = float(m.group(1).replace(',', '.'))
        except ValueError:
            return m.group(0)
        if abs(v - old_val) <= max(1.0, 0.03 * abs(old_val)):
            replaced = True
            return new_str.replace('.', ',') if ',' in m.group(1) else new_str
        return m.group(0)

    out = pat.sub(_sub, text)
    return out


def _pass3_sync_dimensions(world: _GeometryWorld, operations: List[Any]) -> int:
    """Bind & synchronize unmodified or drifted DIMENSIONs (linear, aligned, radial, diameter, angular)."""
    synced = 0
    for e in world.msp:
        if e.dxftype() != 'DIMENSION':
            continue
        h = e.dxf.handle
        dt = int(e.dxf.dimtype) & 15
        if dt not in (0, 1, 2, 3, 4):
            continue
        try:
            snap_orig = dimension_snapshot(e)
        except Exception:
            continue

        # Check titleblock exclusion using primary dim anchor
        ref_pt = _pt2(snap_orig.get('defpoint2') or snap_orig.get('defpoint4') or snap_orig['defpoint'])
        sb = _sheet_for_pt(ref_pt, world.sheets)
        if _in_titleblock_or_header(ref_pt, sb):
            continue

        existing_op = world.op_by_handle.get(h)
        # Skip non-no-op already-updated radial/angular unless clearly inconsistent
        if dt in (3, 4):
            synced += _sync_radial_dim(world, operations, e, dt, snap_orig, existing_op)
        elif dt in (0, 1):
            synced += _sync_linear_dim(world, operations, e, dt, snap_orig, existing_op)
    return synced


def _sync_radial_dim(
    world: _GeometryWorld, operations: List[Any], e: Any, dt: int, snap_orig: Dict[str, Any], existing_op: Optional[Any]
) -> int:
    h = e.dxf.handle
    dp0 = _pt2(snap_orig['defpoint'])
    p40 = _pt2(snap_orig['defpoint4'])

    # Diameter (dt==3): center is midpoint of dp0 and p40, r = dist(dp0, p40) / 2
    # Radial (dt==4): center is dp0, r = dist(dp0, p40)
    if dt == 3:
        c_dim = ((dp0[0] + p40[0]) * 0.5, (dp0[1] + p40[1]) * 0.5)
        r_dim = _dist2(dp0, p40) * 0.5
    else:
        c_dim = dp0
        r_dim = _dist2(dp0, p40)

    # Find matching host CIRCLE or ARC (preferring moved ones!)
    best_h = None
    best_score = 9999.0
    for cand_h in world.query_near(c_dim, max(12.0, r_dim + 10.0)):
        gb = world.geom_before.get(cand_h)
        if not gb or gb['type'] not in ('CIRCLE', 'ARC'):
            continue
        if cand_h not in world.displaced_handles:
            continue
        dc = _dist2(gb['c'], c_dim)
        dr = abs(gb['r'] - r_dim)
        if dc <= 2.5 and dr <= max(1.5, 0.1 * max(r_dim, 1.0)):
            sc = dc + dr
            if sc < best_score:
                best_score = sc
                best_h = cand_h
    if not best_h:
        return 0

    gb, ga = world.geom_before[best_h], world.geom_after[best_h]
    c0, r0 = gb['c'], gb['r']
    c1, r1 = ga['c'], ga['r']
    dx, dy = c1[0] - c0[0], c1[1] - c0[1]

    # Check if existing_op already accurately tracks new host center & radius
    if existing_op is not None and existing_op.action == 'replace_geometry':
        try:
            aft_cur = json.loads(existing_op.after)
            dp_cur = _pt2(aft_cur['defpoint'])
            p4_cur = _pt2(aft_cur['defpoint4'])
            if dt == 3:
                c_cur = ((dp_cur[0] + p4_cur[0]) * 0.5, (dp_cur[1] + p4_cur[1]) * 0.5)
                r_cur = _dist2(dp_cur, p4_cur) * 0.5
            else:
                c_cur = dp_cur
                r_cur = _dist2(dp_cur, p4_cur)
            if _dist2(c_cur, c1) <= 1.0 and abs(r_cur - r1) <= 0.5:
                return 0
        except Exception:
            pass

    vec = (p40[0] - c0[0], p40[1] - c0[1])
    vlen = math.hypot(*vec)
    ux, uy = (vec[0] / vlen, vec[1] / vlen) if vlen > 1e-6 else (1.0, 0.0)

    if dt == 3:
        new_dp = [round(c1[0] - ux * r1, 4), round(c1[1] - uy * r1, 4), snap_orig['defpoint'][2]]
        new_p4 = [round(c1[0] + ux * r1, 4), round(c1[1] + uy * r1, 4), snap_orig['defpoint4'][2]]
        old_val, new_val = r0 * 2.0, r1 * 2.0
    else:
        new_dp = [round(c1[0], 4), round(c1[1], 4), snap_orig['defpoint'][2]]
        new_p4 = [round(c1[0] + ux * r1, 4), round(c1[1] + uy * r1, 4), snap_orig['defpoint4'][2]]
        old_val, new_val = r0, r1

    after = copy.deepcopy(snap_orig)
    after['defpoint'] = new_dp
    after['defpoint4'] = new_p4
    after['text'] = _replace_numeric_override(snap_orig['text'], old_val, new_val)

    # Shift text_midpoint cleanly so leader labels follow small moved holes!
    tm0 = _pt2(e.dxf.text_midpoint)
    tm_off_len = _dist2(tm0, c0)
    if tm_off_len > 1e-3:
        tux, tuy = (tm0[0] - c0[0]) / tm_off_len, (tm0[1] - c0[1]) / tm_off_len
        if dt == 3 and r1 == r0:
            new_tm = [round(tm0[0] + dx, 4), round(tm0[1] + dy, 4), float(e.dxf.text_midpoint.z)]
        elif tm_off_len >= r0:
            new_tm_dist = r1 + (tm_off_len - r0)
            new_tm = [round(c1[0] + tux * new_tm_dist, 4), round(c1[1] + tuy * new_tm_dist, 4), float(e.dxf.text_midpoint.z)]
        else:
            new_tm = [round(c1[0] + tux * (r1 * (tm_off_len / max(r0, 1e-6))), 4), round(c1[1] + tuy * (r1 * (tm_off_len / max(r0, 1e-6))), 4), float(e.dxf.text_midpoint.z)]
        after['text_midpoint'] = new_tm

    reason = f"Đồng bộ kích thước {'đường kính Ø' if dt == 3 else 'bán kính R'}{round(new_val, 2):g} theo đối tượng gốc"
    if existing_op is not None and existing_op.action == 'replace_geometry':
        existing_op.before = json.dumps(snap_orig)
        existing_op.after = json.dumps(after)
        existing_op.xyz = after.get('text_midpoint', new_p4)
        existing_op.reason = reason
    else:
        op = Operation(
            ref=h,
            action='replace_geometry',
            before=json.dumps(snap_orig),
            after=json.dumps(after),
            xyz=after.get('text_midpoint', new_p4),
            reason=reason,
        )
        operations.append(op)
        world.op_by_handle[h] = op
    return 1


def _sync_linear_dim(
    world: _GeometryWorld, operations: List[Any], e: Any, dt: int, snap_orig: Dict[str, Any], existing_op: Optional[Any]
) -> int:
    h = e.dxf.handle
    p2_0 = _pt2(snap_orig['defpoint2'])
    p3_0 = _pt2(snap_orig['defpoint3'])
    dp_0 = _pt2(snap_orig['defpoint'])

    # Wait: if an existing_op ALREADY updated defpoint2 AND defpoint3 consistently (neither stayed frozen while host moved), check first:
    r2 = world.resolve_point(p2_0, radius=3.0, prefer_moved=True, allow_tangent_box=True)
    r3 = world.resolve_point(p3_0, radius=3.0, prefer_moved=True, allow_tangent_box=True)

    if r2 is None and r3 is None:
        return 0

    p2_1 = r2[0] if r2 else p2_0
    p3_1 = r3[0] if r3 else p3_0

    d_p2 = _dist2(p2_0, p2_1)
    d_p3 = _dist2(p3_0, p3_1)
    if d_p2 <= 0.1 and d_p3 <= 0.1:
        return 0

    if existing_op is not None and existing_op.action == 'replace_geometry':
        try:
            aft_cur = json.loads(existing_op.after)
            cp2 = _pt2(aft_cur['defpoint2'])
            cp3 = _pt2(aft_cur['defpoint3'])
            already_moved_p2 = _dist2(cp2, p2_0) > 0.5
            already_moved_p3 = _dist2(cp3, p3_0) > 0.5
            # Never revert an endpoint already displaced by a primary engine (e.g. INSERT hole) when local msp lookup returned None
            if (already_moved_p2 and r2 is None) or (already_moved_p3 and r3 is None):
                return 0
            # Keep primary engine result if it already moved both endpoints close to resolved anchors (preserves stacking tiers)
            if _dist2(cp2, p2_1) <= 2.5 and _dist2(cp3, p3_1) <= 2.5 and (already_moved_p2 or already_moved_p3):
                return 0
        except Exception:
            pass

    if dt == 1:
        # Aligned dimension
        dx1, dy1 = p3_1[0] - p2_1[0], p3_1[1] - p2_1[1]
        new_meas = math.hypot(dx1, dy1)
        if new_meas < 0.05:
            return 0
        dx0, dy0 = p3_0[0] - p2_0[0], p3_0[1] - p2_0[1]
        old_meas = math.hypot(dx0, dy0) or 1.0
        n0x, n0y = -dy0 / old_meas, dx0 / old_meas
        perp_off = (dp_0[0] - p3_0[0]) * n0x + (dp_0[1] - p3_0[1]) * n0y
        n1x, n1y = -dy1 / new_meas, dx1 / new_meas
        if n0x * n1x + n0y * n1y < 0:
            n1x, n1y = -n1x, -n1y
        new_dp = [round(p3_1[0] + n1x * perp_off, 4), round(p3_1[1] + n1y * perp_off, 4), snap_orig['defpoint'][2]]
        new_angle = round(math.degrees(math.atan2(dy1, dx1)) % 360.0, 6)
    else:
        # Rotated linear dimension (dt == 0)
        ang_rad = math.radians(float(snap_orig.get('angle', 0.0) or 0.0))
        ux, uy = math.cos(ang_rad), math.sin(ang_rad)
        nx, ny = -uy, ux  # perpendicular witness direction
        old_meas = abs((p3_0[0] - p2_0[0]) * ux + (p3_0[1] - p2_0[1]) * uy)
        new_meas = abs((p3_1[0] - p2_1[0]) * ux + (p3_1[1] - p2_1[1]) * uy)
        if new_meas < 0.05:
            return 0

        # Preserve dim-line perpendicular clearance relative to whichever endpoint was closest to dim line
        dp_proj0 = dp_0[0] * nx + dp_0[1] * ny
        p2_proj0 = p2_0[0] * nx + p2_0[1] * ny
        p3_proj0 = p3_0[0] * nx + p3_0[1] * ny
        p2_proj1 = p2_1[0] * nx + p2_1[1] * ny
        p3_proj1 = p3_1[0] * nx + p3_1[1] * ny

        if dp_proj0 >= max(p2_proj0, p3_proj0) - 0.5:
            clearance = dp_proj0 - max(p2_proj0, p3_proj0)
            target_proj = max(p2_proj1, p3_proj1) + clearance
        elif dp_proj0 <= min(p2_proj0, p3_proj0) + 0.5:
            clearance = min(p2_proj0, p3_proj0) - dp_proj0
            target_proj = min(p2_proj1, p3_proj1) - clearance
        else:
            avg_dn = ((p2_proj1 - p2_proj0) + (p3_proj1 - p3_proj0)) * 0.5
            target_proj = dp_proj0 + avg_dn

        # In AutoCAD RotatedDimension, defpoint sits on dim line at p3_1 projected along normal
        d_shift = target_proj - p3_proj1
        new_dp = [round(p3_1[0] + nx * d_shift, 4), round(p3_1[1] + ny * d_shift, 4), snap_orig['defpoint'][2]]
        new_angle = snap_orig['angle']

    after = copy.deepcopy(snap_orig)
    after['defpoint2'] = [round(p2_1[0], 4), round(p2_1[1], 4), snap_orig['defpoint2'][2]]
    after['defpoint3'] = [round(p3_1[0], 4), round(p3_1[1], 4), snap_orig['defpoint3'][2]]
    after['defpoint'] = new_dp
    after['angle'] = new_angle
    after['text'] = _replace_numeric_override(snap_orig['text'], old_meas, new_meas)

    reason = f"Đồng bộ kích thước {round(new_meas, 2):g}mm bám sát điểm đo hình học sau thay đổi"
    if existing_op is not None and existing_op.action == 'replace_geometry':
        existing_op.before = json.dumps(snap_orig)
        existing_op.after = json.dumps(after)
        existing_op.xyz = new_dp
        existing_op.reason = reason
    else:
        op = Operation(
            ref=h,
            action='replace_geometry',
            before=json.dumps(snap_orig),
            after=json.dumps(after),
            xyz=new_dp,
            reason=reason,
        )
        operations.append(op)
        world.op_by_handle[h] = op
    return 1


def _nearest_moved_delta(world: _GeometryWorld, pt: Tuple[float, float], max_radius: float) -> Optional[Tuple[Tuple[float, float], str, float]]:
    """Find nearest displaced geometry anchor within max_radius and return ((dx, dy), handle, dist)."""
    best = None
    for ch in world.query_near(pt, max_radius):
        if ch not in world.displaced_handles:
            continue
        gb, ga = world.geom_before[ch], world.geom_after[ch]
        gt = gb['type']
        cand_d, cand_delta = 9999.0, None
        if gt == 'CIRCLE':
            dc = _dist2(pt, gb['c'])
            # check both perimeter and center
            cands_pt = [gb['c']]
            if dc > 1e-6:
                cands_pt.append((gb['c'][0] + gb['r'] * (pt[0] - gb['c'][0]) / dc, gb['c'][1] + gb['r'] * (pt[1] - gb['c'][1]) / dc))
            for idx_p, op0 in enumerate(cands_pt):
                op1 = ga['c'] if idx_p == 0 else (ga['c'][0] + ga['r'] * (pt[0] - gb['c'][0]) / dc, ga['c'][1] + ga['r'] * (pt[1] - gb['c'][1]) / dc)
                d = _dist2(pt, op0)
                if d < cand_d:
                    cand_d = d
                    cand_delta = (op1[0] - op0[0], op1[1] - op0[1])
        elif gt == 'ARC':
            pts0 = world._sample_pts(gb)
            pts1 = world._sample_pts(ga)
            for op0, op1 in zip(pts0, pts1):
                d = _dist2(pt, op0)
                if d < cand_d:
                    cand_d = d
                    cand_delta = (op1[0] - op0[0], op1[1] - op0[1])
        elif gt == 'LINE':
            d, t, proj0 = _point_to_seg_proj(pt, gb['s'], gb['e'])
            proj1 = (ga['s'][0] + t * (ga['e'][0] - ga['s'][0]), ga['s'][1] + t * (ga['e'][1] - ga['s'][1]))
            cand_d, cand_delta = d, (proj1[0] - proj0[0], proj1[1] - proj0[1])
        elif gt == 'LWPOLYLINE':
            pts0, pts1 = gb['pts'], ga['pts']
            if len(pts0) == len(pts1) and pts0:
                n = len(pts0)
                seg_n = n if gb['closed'] else n - 1
                for i in range(seg_n):
                    j = (i + 1) % n
                    d, t, proj0 = _point_to_seg_proj(pt, pts0[i], pts0[j])
                    if d < cand_d:
                        proj1 = (pts1[i][0] + t * (pts1[j][0] - pts1[i][0]), pts1[i][1] + t * (pts1[j][1] - pts1[i][1]))
                        cand_d, cand_delta = d, (proj1[0] - proj0[0], proj1[1] - proj0[1])
        if cand_delta is not None and cand_d <= max_radius and math.hypot(*cand_delta) > 0.25:
            if best is None or cand_d < best[2]:
                best = (cand_delta, ch, cand_d)
    return best


def _pass4_sync_leaders_and_callouts(world: _GeometryWorld, operations: List[Any]) -> int:
    """Translate unmodified LEADER, MULTILEADER, linked labels, and in-view revision ovals."""
    synced = 0
    moved_text_handles = {
        str(getattr(op, 'ref', '')).split('/')[-1]
        for op in operations
        if getattr(op, 'action', '') in ('move_text', 'replace_text')
    }

    # Index standalone TEXT/MTEXT in non-titleblock areas for unlinked LEADER tail attachment
    callout_texts: List[Tuple[str, Any, Tuple[float, float]]] = []
    for e in world.msp:
        if e.dxftype() not in ('TEXT', 'MTEXT'):
            continue
        eh = e.dxf.handle
        if eh in moved_text_handles or eh in world.op_by_handle:
            continue
        pos = _pt2(e.dxf.insert)
        sb = _sheet_for_pt(pos, world.sheets)
        if _in_titleblock_or_header(pos, sb):
            continue
        callout_texts.append((eh, e, pos))

    # 1. LEADER & MULTILEADER
    for e in world.msp:
        k = e.dxftype()
        if k not in ('LEADER', 'MULTILEADER'):
            continue
        h = e.dxf.handle
        if h in world.op_by_handle:
            continue
        try:
            snap_b = snapshot(e)
        except Exception:
            continue
        verts = snap_b.get('vertices') or []
        if not verts:
            continue
        tip = _pt2(verts[0])
        sb = _sheet_for_pt(tip, world.sheets)
        if _in_titleblock_or_header(tip, sb):
            continue

        hit = _nearest_moved_delta(world, tip, max_radius=20.0)
        if hit is None:
            continue
        (dx, dy), anchor_h, dist_h = hit

        # Verify no stationary geometry is much closer than this moved entity
        stat_closer = False
        for ch in world.query_near(tip, max(0.5, dist_h - 1.5)):
            if ch in world.displaced_handles:
                continue
            d_s, _ = world.map_point_on_handle(ch, tip)
            if d_s + 1.5 < dist_h:
                stat_closer = True
                break
        if stat_closer:
            continue

        snap_a = copy.deepcopy(snap_b)
        snap_a['vertices'] = [[round(v[0] + dx, 4), round(v[1] + dy, 4)] + list(v[2:]) for v in verts]
        if 'base_point' in snap_a:
            bp = snap_a['base_point']
            snap_a['base_point'] = [round(bp[0] + dx, 4), round(bp[1] + dy, 4)] + list(bp[2:])
        if 'mtext_insert' in snap_a:
            mi = snap_a['mtext_insert']
            snap_a['mtext_insert'] = [round(mi[0] + dx, 4), round(mi[1] + dy, 4)] + list(mi[2:])

        op = Operation(
            ref=h,
            action='replace_geometry',
            before=json.dumps(snap_b),
            after=json.dumps(snap_a),
            xyz=snap_a['vertices'][0],
            reason=f"Đồng bộ đường chỉ dẫn {k} bám theo chi tiết đã dịch chuyển",
        )
        operations.append(op)
        world.op_by_handle[h] = op
        synced += 1

        # Move linked TEXT/MTEXT for LEADER (either annotation_handle or nearest short label at tail)
        if k == 'LEADER':
            tail = _pt2(verts[-1])
            ann_h = str(getattr(e.dxf, 'annotation_handle', '') or '')
            cand_label = None
            if ann_h and ann_h != '0':
                ae = world.entity_by_handle.get(ann_h)
                if ae and ae.dxftype() in ('TEXT', 'MTEXT') and ann_h not in moved_text_handles and ann_h not in world.op_by_handle:
                    cand_label = ae
            if cand_label is None:
                best_ld = 25.0
                for eh, te, tpos in callout_texts:
                    if eh in moved_text_handles or eh in world.op_by_handle:
                        continue
                    d_tail = _dist2(tail, tpos)
                    if d_tail < best_ld:
                        best_ld = d_tail
                        cand_label = te
            if cand_label is not None:
                from cad.text_motion import anchor as text_anchor
                anc = text_anchor(cand_label)
                new_anc = [round(anc[0] + dx, 4), round(anc[1] + dy, 4), anc[2]]
                moved_text_handles.add(cand_label.dxf.handle)
                operations.append(Operation(
                    ref=cand_label.dxf.handle,
                    action='move_text',
                    before=json.dumps(anc),
                    after=json.dumps(new_anc),
                    xyz=new_anc,
                    reason="Đồng bộ chữ chú thích gắn liền đường chỉ dẫn",
                ))
                world.op_by_handle[cand_label.dxf.handle] = operations[-1]
                synced += 1

    # 2. In-view small revision / callout ellipses + numeric tag inside them (e.g. "(02)" tags outside titleblock)
    for e in world.msp:
        if e.dxftype() != 'ELLIPSE':
            continue
        eh = e.dxf.handle
        if eh in world.op_by_handle:
            continue
        c = _pt2(e.dxf.center)
        maj = math.hypot(e.dxf.major_axis.x, e.dxf.major_axis.y)
        if maj > 40.0 or maj < 2.0:
            continue
        sb = _sheet_for_pt(c, world.sheets)
        if _in_titleblock_or_header(c, sb):
            continue
        # Look for short numeric tag MTEXT/TEXT inside this ellipse
        inside_texts = [
            (th, te, tpos)
            for th, te, tpos in callout_texts
            if th not in moved_text_handles and th not in world.op_by_handle and _dist2(c, tpos) <= maj + 6.0
        ]
        if not inside_texts:
            continue
        hit = _nearest_moved_delta(world, c, max_radius=115.0)
        if hit is None:
            continue
        (dx, dy), _, _ = hit
        if math.hypot(dx, dy) <= 1.0:
            continue
        try:
            esnap_b = snapshot(e)
        except Exception:
            continue
        esnap_a = copy.deepcopy(esnap_b)
        esnap_a['center'] = [round(esnap_b['center'][0] + dx, 4), round(esnap_b['center'][1] + dy, 4), esnap_b['center'][2]]
        operations.append(Operation(
            ref=eh,
            action='replace_geometry',
            before=json.dumps(esnap_b),
            after=json.dumps(esnap_a),
            xyz=esnap_a['center'],
            reason="Đồng bộ ký hiệu đánh dấu sửa đổi theo cụm chi tiết dịch chuyển",
        ))
        world.op_by_handle[eh] = operations[-1]
        synced += 1
        for th, te, _ in inside_texts:
            from cad.text_motion import anchor as text_anchor
            anc = text_anchor(te)
            new_anc = [round(anc[0] + dx, 4), round(anc[1] + dy, 4), anc[2]]
            moved_text_handles.add(th)
            operations.append(Operation(
                ref=th,
                action='move_text',
                before=json.dumps(anc),
                after=json.dumps(new_anc),
                xyz=new_anc,
                reason="Đồng bộ nhãn số bên trong ký hiệu sửa đổi",
            ))
            world.op_by_handle[th] = operations[-1]
            synced += 1
    return synced


def synchronize_drawing_after_geometry_ops(
    source_dxf: Path | str,
    operations: List[Any],
    edits: Optional[List[Any]] = None,
) -> Dict[str, int]:
    """Run all 4 geometry-anchored synchronization passes over planned operations in-place."""
    if not operations:
        return {'small_features': 0, 'joints_healed': 0, 'dimensions': 0, 'leaders': 0}

    # Prune pure geometry no-ops before building the deformation field so blocked dims re-sync cleanly
    kept_ops: List[Any] = []
    for op in operations:
        if getattr(op, 'action', '') == 'replace_geometry':
            try:
                b_obj = json.loads(op.before)
                a_obj = json.loads(op.after)
                if near(b_obj, a_obj, tolerance=1e-4):
                    continue
            except Exception:
                pass
        kept_ops.append(op)
    operations[:] = kept_ops

    doc = ezdxf.readfile(str(source_dxf))
    world = _GeometryWorld(doc, operations)
    if not world.displaced_handles:
        return {'small_features': 0, 'joints_healed': 0, 'dimensions': 0, 'leaders': 0}

    n1 = _pass1_co_deform_small_features(world, operations)
    n2 = _pass2_heal_joint_continuity(world, operations)
    n3 = _pass3_sync_dimensions(world, operations)
    n4 = _pass4_sync_leaders_and_callouts(world, operations)

    return {
        'small_features': n1,
        'joints_healed': n2,
        'dimensions': n3,
        'leaders': n4,
    }
