"""3-Layer Multimodal VLM + Topological Constraint Graph + Multi-Zone Stretch Solver.

Implements:
- Layer 2a: Spatial Clustering of loose CAD primitives (shapely STRtree + networkx connected components).
- Layer 2b: Dimension-to-Cluster Binding & Topological Constraint Graph (nx.MultiDiGraph).
- Layer 3a: Constraint-consistent Multi-Zone Stretch & Cut-Plane Solver (scipy.optimize.linprog + clearance scoring).
- Layer 1b: Annotated Graph Overlay renderer ([V_i], [D_j], [#C_k] clusters).
- Layer 3b: Automated Diff Self-Check (shapely overlap/gap detector + provider-agnostic VLM visual QC).
"""

from __future__ import annotations

import base64
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import networkx as nx
from PIL import Image, ImageDraw, ImageFont
from scipy.optimize import linprog
from shapely.geometry import LineString, Point, Polygon, box as sbox
from shapely.strtree import STRtree


def _arc_sample_points(cx: float, cy: float, r: float, sa_deg: float, ea_deg: float, n_pts: int = 16) -> List[Tuple[float, float]]:
    sa = sa_deg % 360.0
    ea = ea_deg % 360.0
    sweep = (ea - sa) % 360.0
    if sweep <= 1e-6:
        sweep = 360.0
    pts: List[Tuple[float, float]] = []
    for k in range(n_pts + 1):
        ang = math.radians(sa + sweep * (k / n_pts))
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return pts


def _entity_to_shapely(
    ent: Any,
    doc: Any = None,
    _blk_cache: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
):
    """Convert an arbitrary DXF primitive into an accurate 2D shapely geometry."""
    tp = ent.dxftype()
    try:
        if tp == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            return LineString([(float(s.x), float(s.y)), (float(e.x), float(e.y))])
        if tp == "CIRCLE":
            c, r = ent.dxf.center, float(ent.dxf.radius)
            return Point(float(c.x), float(c.y)).buffer(max(0.05, r), quad_segs=24)
        if tp == "ARC":
            c, r = ent.dxf.center, float(ent.dxf.radius)
            pts = _arc_sample_points(
                float(c.x),
                float(c.y),
                r,
                float(getattr(ent.dxf, "start_angle", 0.0) or 0.0),
                float(getattr(ent.dxf, "end_angle", 360.0) or 360.0),
            )
            return LineString(pts)
        if tp in ("LWPOLYLINE", "POLYLINE"):
            pts = (
                list(ent.get_points("xy"))
                if tp == "LWPOLYLINE"
                else [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
            )
            if len(pts) < 2:
                return None
            if bool(getattr(ent, "closed", False)) and len(pts) >= 3:
                return Polygon(pts)
            return LineString(pts)
        if tp == "SPLINE":
            pts = [(float(p.x), float(p.y)) for p in ent.flattening(2.0)]
            if len(pts) < 2:
                return None
            return LineString(pts)
        if tp == "ELLIPSE":
            c = ent.dxf.center
            maj = ent.dxf.major_axis
            rmaj = max(abs(float(maj.x)), abs(float(maj.y)), 1.0)
            return Point(float(c.x), float(c.y)).buffer(rmaj, quad_segs=16)
        if tp == "INSERT":
            from backend.services.autonomous_dwg_pipeline import _dxf_entity_bbox

            bb = _dxf_entity_bbox(ent, doc=doc, _blk_local_cache=_blk_cache)
            if bb:
                return sbox(bb[0], bb[1], max(bb[0] + 0.1, bb[2]), max(bb[1] + 0.1, bb[3]))
    except Exception:
        return None
    return None


def extract_spatial_clusters(
    doc: Any,
    sheet_bbox: Tuple[float, float, float, float],
    touch_tol: float = 3.0,
) -> Dict[str, Any]:
    """Layer 2a: Group loose LINE/ARC/CIRCLE/POLYLINE primitives inside a sheet into semantic feature clusters."""
    sx0, sy0, sx1, sy1 = sheet_bbox[:4]
    sw = max(100.0, sx1 - sx0)
    sh = max(100.0, sy1 - sy0)
    msp = doc.modelspace()
    blk_cache: Dict[str, Tuple[float, float, float, float]] = {}

    records: List[Dict[str, Any]] = []
    for ent in msp:
        tp = ent.dxftype()
        if tp in ("DIMENSION", "TEXT", "MTEXT", "ACAD_TABLE", "HATCH", "SOLID", "LEADER", "ATTDEF", "OLE2FRAME"):
            continue
        geom = _entity_to_shapely(ent, doc=doc, _blk_cache=blk_cache)
        if geom is None or geom.is_empty:
            continue
        gx0, gy0, gx1, gy1 = geom.bounds
        cx, cy = (gx0 + gx1) * 0.5, (gy0 + gy1) * 0.5
        if not (sx0 - 15.0 <= cx <= sx1 + 15.0 and sy0 - 15.0 <= cy <= sy1 + 15.0):
            continue
        gw, gh = gx1 - gx0, gy1 - gy0
        # Exclude outer title border frames & stock sheet outlines
        if gw >= sw * 0.86 or gh >= sh * 0.86:
            continue
        records.append(
            {
                "handle": str(ent.dxf.handle).upper(),
                "type": tp,
                "geom": geom,
                "bbox": (gx0, gy0, gx1, gy1),
                "radius": float(getattr(ent.dxf, "radius", 0.0) or 0.0) if tp in ("CIRCLE", "ARC") else 0.0,
                "is_small_hole": (tp == "CIRCLE" and float(getattr(ent.dxf, "radius", 0.0) or 0.0) <= 30.0),
            }
        )

    g_adj = nx.Graph()
    for idx, rec in enumerate(records):
        g_adj.add_node(idx)

    if records:
        geoms = [r["geom"] for r in records]
        tree = STRtree(geoms)
        for i, rec in enumerate(records):
            q_geom = rec["geom"].buffer(touch_tol)
            cand_indices = tree.query(q_geom)
            for j in cand_indices:
                j_int = int(j)
                if j_int <= i:
                    continue
                if rec["geom"].distance(records[j_int]["geom"]) <= touch_tol:
                    g_adj.add_edge(i, j_int, relation="touch")

    clusters: List[Dict[str, Any]] = []
    handle_to_cluster: Dict[str, str] = {}
    for cid_num, comp in enumerate(sorted(nx.connected_components(g_adj), key=lambda c: -len(c)), 1):
        comp_recs = [records[idx] for idx in comp]
        xs0 = min(r["bbox"][0] for r in comp_recs)
        ys0 = min(r["bbox"][1] for r in comp_recs)
        xs1 = max(r["bbox"][2] for r in comp_recs)
        ys1 = max(r["bbox"][3] for r in comp_recs)
        w_c, h_c = xs1 - xs0, ys1 - ys0
        has_hole = any(r["is_small_hole"] for r in comp_recs)
        has_large_circle = any(r["type"] in ("CIRCLE", "ARC") and r["radius"] >= 50.0 for r in comp_recs)
        if all(r["is_small_hole"] for r in comp_recs):
            role = "bolt_hole"
        elif has_large_circle:
            role = "circular_flange_or_hub"
        elif w_c <= 45.0 and h_c <= 45.0 and has_hole:
            role = "hole_feature"
        elif len(comp_recs) >= 4 or max(w_c, h_c) >= 120.0:
            role = "structural_part"
        else:
            role = "detail_feature"

        cid = f"C{cid_num}"
        handles = sorted(r["handle"] for r in comp_recs)
        for h in handles:
            handle_to_cluster[h] = cid
        clusters.append(
            {
                "cluster_id": cid,
                "bbox": [round(xs0, 2), round(ys0, 2), round(xs1, 2), round(ys1, 2)],
                "center": [round((xs0 + xs1) * 0.5, 2), round((ys0 + ys1) * 0.5, 2)],
                "role": role,
                "entity_count": len(handles),
                "handles": handles,
                "geom": sbox(xs0, ys0, max(xs0 + 0.1, xs1), max(ys0 + 0.1, ys1)),
                "is_rigid_feature": role in ("bolt_hole", "hole_feature"),
            }
        )

    # Detect containment edges (outer structural cluster contains nested hole/slot sub-clusters)
    containment: List[Tuple[str, str]] = []
    for i, c_out in enumerate(clusters):
        b_o = c_out["bbox"]
        area_o = max(1.0, (b_o[2] - b_o[0]) * (b_o[3] - b_o[1]))
        for j, c_in in enumerate(clusters):
            if i == j:
                continue
            b_i = c_in["bbox"]
            area_i = max(1.0, (b_i[2] - b_i[0]) * (b_i[3] - b_i[1]))
            if area_o > area_i * 1.4 and b_o[0] - 2.0 <= b_i[0] and b_i[2] <= b_o[2] + 2.0 and b_o[1] - 2.0 <= b_i[1] and b_i[3] <= b_o[3] + 2.0:
                containment.append((c_out["cluster_id"], c_in["cluster_id"]))

    return {
        "clusters": clusters,
        "handle_to_cluster": handle_to_cluster,
        "containment": containment,
        "records_by_handle": {r["handle"]: r for r in records},
    }


def _bind_point_to_clusters(
    pt: Tuple[float, float],
    clusters: List[Dict[str, Any]],
    records_by_handle: Dict[str, Dict[str, Any]],
    max_dist: float = 14.0,
) -> List[Dict[str, Any]]:
    p = Point(pt[0], pt[1])
    hits: List[Dict[str, Any]] = []
    for cl in clusters:
        bx = cl["bbox"]
        if pt[0] < bx[0] - max_dist or pt[0] > bx[2] + max_dist or pt[1] < bx[1] - max_dist or pt[1] > bx[3] + max_dist:
            continue
        best_d = 1e9
        best_handle = ""
        for h in cl["handles"]:
            rec = records_by_handle.get(h)
            if not rec:
                continue
            d = float(rec["geom"].distance(p))
            if d < best_d:
                best_d = d
                best_handle = h
        if best_d <= max_dist:
            edge_x = "left" if abs(pt[0] - bx[0]) <= 6.0 else ("right" if abs(pt[0] - bx[2]) <= 6.0 else "interior")
            edge_y = "bottom" if abs(pt[1] - bx[1]) <= 6.0 else ("top" if abs(pt[1] - bx[3]) <= 6.0 else "interior")
            hits.append(
                {
                    "cluster_id": cl["cluster_id"],
                    "distance": round(best_d, 2),
                    "bound_handle": best_handle,
                    "role": cl["role"],
                    "edge_x": edge_x,
                    "edge_y": edge_y,
                }
            )
    hits.sort(key=lambda x: (x["role"] == "structural_part", x["distance"]))
    return hits


def build_topological_constraint_graph(
    doc: Any,
    sheet_bbox: Tuple[float, float, float, float],
    sheet_dims: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Layer 2: Build NetworkX MultiDiGraph linking loose feature clusters, containment, and DIMENSION bindings."""
    spatial = extract_spatial_clusters(doc, sheet_bbox)
    clusters = spatial["clusters"]
    records_by_handle = spatial["records_by_handle"]

    # Collect dimensions if not pre-parsed
    if sheet_dims is None:
        from backend.services.dwg_verifier import _dim_effective_measurement

        sx0, sy0, sx1, sy1 = sheet_bbox[:4]
        sheet_dims = []
        for ent in doc.modelspace().query("DIMENSION"):
            try:
                dp2 = getattr(ent.dxf, "defpoint2", None)
                dp3 = getattr(ent.dxf, "defpoint3", None)
                dp = getattr(ent.dxf, "defpoint", None)
                if not (dp2 or dp3):
                    continue
                p1 = (float(dp2.x), float(dp2.y)) if dp2 else (float(dp.x), float(dp.y))
                p2 = (float(dp3.x), float(dp3.y)) if dp3 else (float(dp.x), float(dp.y))
                mx, my = (p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5
                if not (sx0 - 15 <= mx <= sx1 + 15 and sy0 - 15 <= my <= sy1 + 15):
                    continue
                meas_eff = _dim_effective_measurement(doc, ent)
                if meas_eff is None:
                    continue
                dimtype_code = int(getattr(ent.dxf, "dimtype", 0) or 0) & 7
                if dimtype_code in (2, 5, 6):
                    continue
                if dimtype_code == 0:
                    rot_deg = float(getattr(ent.dxf, "angle", 0.0) or 0.0) % 180.0
                    ori = "Horizontal" if (rot_deg <= 15.0 or rot_deg >= 165.0) else ("Vertical" if abs(rot_deg - 90.0) <= 15.0 else "Aligned")
                elif dimtype_code in (3, 4):
                    ori = "Diametric" if dimtype_code == 3 else "Radial"
                else:
                    ori = "Horizontal" if abs(p2[0] - p1[0]) >= abs(p2[1] - p1[1]) else "Vertical"
                sheet_dims.append(
                    {
                        "handle": str(ent.dxf.handle).upper(),
                        "measurement": float(meas_eff),
                        "orientation": ori,
                        "p1": p1,
                        "p2": p2,
                        "mid": (mx, my),
                        "is_circular": dimtype_code in (3, 4),
                    }
                )
            except Exception:
                continue

    cg = nx.MultiDiGraph()
    for cl in clusters:
        cg.add_node(
            cl["cluster_id"],
            kind="cluster",
            role=cl["role"],
            bbox=cl["bbox"],
            center=cl["center"],
            handles=cl["handles"],
            is_rigid_feature=cl["is_rigid_feature"],
        )
    for c_out, c_in in spatial["containment"]:
        cg.add_edge(c_out, c_in, relation="contains")

    bindings: List[Dict[str, Any]] = []
    for d in sheet_dims:
        dh = d["handle"]
        cg.add_node(
            f"DIM:{dh}",
            kind="dimension",
            handle=dh,
            measurement=round(float(d["measurement"]), 3),
            orientation=d.get("orientation", ""),
            p1=list(d["p1"]),
            p2=list(d["p2"]),
        )
        h1 = _bind_point_to_clusters(d["p1"], clusters, records_by_handle)
        h2 = _bind_point_to_clusters(d["p2"], clusters, records_by_handle)
        for hit in h1[:2]:
            cg.add_edge(f"DIM:{dh}", hit["cluster_id"], relation="measures", endpoint="p1", **{k: v for k, v in hit.items() if k != "cluster_id"})
        for hit in h2[:2]:
            cg.add_edge(f"DIM:{dh}", hit["cluster_id"], relation="measures", endpoint="p2", **{k: v for k, v in hit.items() if k != "cluster_id"})
        bindings.append(
            {
                "dim_handle": dh,
                "measurement": round(float(d["measurement"]), 2),
                "orientation": d.get("orientation", ""),
                "p1_clusters": [x["cluster_id"] for x in h1[:2]],
                "p2_clusters": [x["cluster_id"] for x in h2[:2]],
            }
        )

    # Export compact JSON summary (without non-serializable shapely objects)
    clean_clusters = [{k: v for k, v in c.items() if k != "geom"} for c in clusters]
    return {
        "graph": cg,
        "clusters": clean_clusters,
        "containment": spatial["containment"],
        "dimension_bindings": bindings,
    }


def solve_multi_zone_stretch_constraints(
    constraint_graph_bundle: Dict[str, Any],
    dim_rules: List[Dict[str, Any]],
    axis: str = "Horizontal",
    fixed_cluster_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Layer 3: Use Topological Graph + scipy.optimize.linprog to solve rigid cluster shifts & cut-zones.

    Given desired dimension changes on an axis (e.g. overall length +50mm while preserving hole-to-edge 20mm),
    solves consistent displacement deltas for every cluster / boundary feature and selects cut zones that
    keep rigid bolt-hole clusters undistorted and at fixed offset from their bound edges.
    """
    cg: nx.MultiDiGraph = constraint_graph_bundle["graph"]
    clusters = constraint_graph_bundle["clusters"]
    ax = 0 if axis == "Horizontal" else 1

    # Variables: [left_shift_i, right_shift_i] per cluster along axis
    c_ids = [c["cluster_id"] for c in clusters]
    idx_map = {cid: i for i, cid in enumerate(c_ids)}
    n_c = len(c_ids)
    if n_c == 0:
        return {"status": "empty", "cluster_shifts": {}, "cut_zones": []}

    # Total vars = 2 * n_c (dx_min_i, dx_max_i) shifted by +B to handle negative deltas cleanly, or unbounded bounds=(None, None)
    n_vars = 2 * n_c
    a_eq_rows: List[List[float]] = []
    b_eq_vals: List[float] = []
    bounds = [(-1e4, 1e4)] * n_vars

    # 1. Rigid features (holes, hubs) must translate rigidly without internal stretch: dx_min == dx_max
    fixed_set = set(fixed_cluster_ids or set())
    for cl in clusters:
        ci = idx_map[cl["cluster_id"]]
        if cl["is_rigid_feature"]:
            row = [0.0] * n_vars
            row[2 * ci] = 1.0
            row[2 * ci + 1] = -1.0
            a_eq_rows.append(row)
            b_eq_vals.append(0.0)
        if cl["cluster_id"] in fixed_set:
            row = [0.0] * n_vars
            row[2 * ci] = 1.0
            a_eq_rows.append(row)
            b_eq_vals.append(0.0)

    # 2. Enforce edge-bound dimension equations from rules
    rule_by_meas = [(float(r["old"]), float(r["new"]), float(r.get("delta", float(r["new"]) - float(r["old"])))) for r in dim_rules]
    dim_nodes = [n for n, d in cg.nodes(data=True) if d.get("kind") == "dimension" and d.get("orientation") == axis]
    solved_dims: List[Dict[str, Any]] = []

    for d_node in dim_nodes:
        d_data = cg.nodes[d_node]
        meas = float(d_data["measurement"])
        p1, p2 = d_data["p1"], d_data["p2"]
        lo_node = p1 if p1[ax] <= p2[ax] else p2
        hi_node = p2 if p1[ax] <= p2[ax] else p1

        edges_out = list(cg.out_edges(d_node, data=True))
        e_lo = [e for e in edges_out if (e[2].get("endpoint") == ("p1" if lo_node is p1 else "p2"))]
        e_hi = [e for e in edges_out if (e[2].get("endpoint") == ("p2" if hi_node is p2 else "p1"))]
        if not e_lo or not e_hi:
            continue

        target_delta = 0.0
        for om, nm, dt in rule_by_meas:
            if abs(meas - om) <= 1.2:
                target_delta = nm - meas
                break

        c_lo = e_lo[0][1]
        c_hi = e_hi[0][1]
        d_lo_side = e_lo[0][2].get("edge_x" if ax == 0 else "edge_y", "interior")
        d_hi_side = e_hi[0][2].get("edge_x" if ax == 0 else "edge_y", "interior")

        var_lo = 2 * idx_map[c_lo] + (1 if d_lo_side in ("right", "top") else 0)
        var_hi = 2 * idx_map[c_hi] + (0 if d_hi_side in ("left", "bottom") else 1)
        if var_lo == var_hi:
            continue

        row = [0.0] * n_vars
        row[var_hi] = 1.0
        row[var_lo] = -1.0
        a_eq_rows.append(row)
        b_eq_vals.append(target_delta)
        solved_dims.append({"dim_handle": d_data["handle"], "old": meas, "delta": round(target_delta, 3), "lo_cluster": c_lo, "hi_cluster": c_hi})

    # Minimize L1 norm of displacements via slack variables [u_0..u_{n-1}, t_0..t_{n-1}] where -t_i <= u_i <= t_i
    total_vars = 2 * n_vars
    c_obj = [0.0] * n_vars + [1.0] * n_vars
    a_ub: List[List[float]] = []
    b_ub: List[float] = []
    for k in range(n_vars):
        r1 = [0.0] * total_vars
        r1[k] = 1.0
        r1[n_vars + k] = -1.0
        a_ub.append(r1)
        b_ub.append(0.0)
        r2 = [0.0] * total_vars
        r2[k] = -1.0
        r2[n_vars + k] = -1.0
        a_ub.append(r2)
        b_ub.append(0.0)

    a_eq_full = [r + [0.0] * n_vars for r in a_eq_rows] if a_eq_rows else None
    b_eq_full = b_eq_vals if a_eq_rows else None
    res = linprog(
        c=c_obj,
        A_ub=a_ub,
        b_ub=b_ub,
        A_eq=a_eq_full,
        b_eq=b_eq_full,
        bounds=bounds + [(0.0, 1e4)] * n_vars,
        method="highs",
    )

    cluster_shifts: Dict[str, Dict[str, float]] = {}
    if res.success and res.x is not None:
        for cid, ci in idx_map.items():
            d_min = round(float(res.x[2 * ci]), 3)
            d_max = round(float(res.x[2 * ci + 1]), 3)
            cluster_shifts[cid] = {"delta_min": d_min, "delta_max": d_max}

    # Find safe cut zones inside stretched structural clusters (where delta_min != delta_max),
    # explicitly clearing all rigid nested hole/slot sub-clusters.
    containment_children: Dict[str, List[Dict[str, Any]]] = {}
    cl_by_id = {c["cluster_id"]: c for c in clusters}
    for c_out, c_in in constraint_graph_bundle.get("containment") or []:
        if c_in in cl_by_id and cl_by_id[c_in]["is_rigid_feature"]:
            containment_children.setdefault(c_out, []).append(cl_by_id[c_in])

    cut_zones: List[Dict[str, Any]] = []
    for cl in clusters:
        cid = cl["cluster_id"]
        sh_info = cluster_shifts.get(cid)
        if not sh_info:
            continue
        if abs(sh_info["delta_max"] - sh_info["delta_min"]) < 0.05:
            continue
        lo_ax = float(cl["bbox"][ax])
        hi_ax = float(cl["bbox"][ax + 2])
        span = hi_ax - lo_ax
        if span < 12.0:
            continue
        # Score 25 candidate coordinates against nested rigid features
        rigid_kids = containment_children.get(cid, [])
        best_cut = (lo_ax + hi_ax) * 0.5
        best_clear = -1.0
        for step in range(25):
            cand = lo_ax + span * (0.12 + 0.76 * (step / 24.0))
            clear = min(
                (min(abs(cand - float(k["bbox"][ax])), abs(cand - float(k["bbox"][ax + 2]))) if not (float(k["bbox"][ax]) - 2.0 <= cand <= float(k["bbox"][ax + 2]) + 2.0) else -10.0)
                for k in rigid_kids
            ) if rigid_kids else min(cand - lo_ax, hi_ax - cand)
            if clear > best_clear:
                best_clear = clear
                best_cut = cand
        cut_zones.append(
            {
                "cluster_id": cid,
                "axis": axis,
                "cut_coordinate": round(best_cut, 3),
                "clearance_mm": round(best_clear, 2),
                "delta_min": sh_info["delta_min"],
                "delta_max": sh_info["delta_max"],
            }
        )

    return {
        "status": "optimal" if res.success else "infeasible",
        "cluster_shifts": cluster_shifts,
        "cut_zones": cut_zones,
        "solved_dimensions": solved_dims,
    }


def render_annotated_graph_overlay(
    base_png: Path,
    world_bbox: Tuple[float, float, float, float],
    constraint_bundle: Dict[str, Any],
    output_png: Path,
) -> Path:
    """Layer 1b: Overlay emerald cluster ID tags ([#C1], [#C2]...) onto an existing annotated PNG."""
    img = Image.open(base_png).convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    try:
        font = ImageFont.load_default(size=13)
    except TypeError:
        font = ImageFont.load_default()

    w, h = img.size
    wx0, wy0, wx1, wy1 = world_bbox[:4]
    sx = w / max(1e-3, wx1 - wx0)
    sy = h / max(1e-3, wy1 - wy0)

    def _w2p(x: float, y: float) -> Tuple[int, int]:
        px = int(round((x - wx0) * sx))
        py = int(round((wy1 - y) * sy))
        return max(4, min(w - 60, px)), max(4, min(h - 24, py))

    for cl in (constraint_bundle.get("clusters") or [])[:45]:
        cx, cy = cl["center"]
        px, py = _w2p(cx, cy)
        tag = f"#{cl['cluster_id']}"
        fill_col = (5, 150, 105, 220) if not cl["is_rigid_feature"] else (124, 58, 237, 225)
        tw = max(28, len(tag) * 8 + 8)
        draw.rounded_rectangle([px - tw // 2, py - 9, px + tw // 2, py + 9], radius=4, fill=fill_col, outline=(255, 255, 255, 230))
        draw.text((px - tw // 2 + 4, py - 7), tag, fill=(255, 255, 255, 255), font=font)

    out = Image.alpha_composite(img, overlay).convert("RGB")
    output_png.parent.mkdir(parents=True, exist_ok=True)
    out.save(output_png, format="PNG")
    return output_png


def run_vlm_diff_self_check(
    source_dxf: Path,
    modified_dxf: Path,
    before_png: Optional[Path],
    after_png: Optional[Path],
    sheet_bbox: Tuple[float, float, float, float],
    request_text: str = "",
    use_vlm: bool = False,
) -> Dict[str, Any]:
    """Layer 3b: Automated self-check for broken contours, text overlap, and proportion skew."""
    import ezdxf

    doc_o = ezdxf.readfile(str(source_dxf))
    doc_m = ezdxf.readfile(str(modified_dxf))
    sx0, sy0, sx1, sy1 = sheet_bbox[:4]
    defects: List[Dict[str, str]] = []

    # 1. Check for newly broken endpoint pairs (originally connected <= 0.4mm, now separated > 1.2mm)
    def _collect_endpoints(doc: Any) -> Dict[str, List[Tuple[float, float]]]:
        pts_map: Dict[str, List[Tuple[float, float]]] = {}
        for e in doc.modelspace():
            tp = e.dxftype()
            h = str(e.dxf.handle).upper()
            try:
                if tp == "LINE":
                    s, en = e.dxf.start, e.dxf.end
                    if sx0 - 15 <= s.x <= sx1 + 15 and sy0 - 15 <= s.y <= sy1 + 15:
                        pts_map[h] = [(float(s.x), float(s.y)), (float(en.x), float(en.y))]
                elif tp == "ARC":
                    sp, ep = e.start_point, e.end_point
                    if sx0 - 15 <= sp.x <= sx1 + 15 and sy0 - 15 <= sp.y <= sy1 + 15:
                        pts_map[h] = [(float(sp.x), float(sp.y)), (float(ep.x), float(ep.y))]
                elif tp == "SPLINE":
                    cps = list(e.control_points)
                    if cps and sx0 - 15 <= cps[0][0] <= sx1 + 15 and sy0 - 15 <= cps[0][1] <= sy1 + 15:
                        pts_map[h] = [(float(cps[0][0]), float(cps[0][1])), (float(cps[-1][0]), float(cps[-1][1]))]
            except Exception:
                continue
        return pts_map

    ep_o = _collect_endpoints(doc_o)
    ep_m = _collect_endpoints(doc_m)
    mod_lines_in_sheet = []
    for e in doc_m.modelspace().query("LINE"):
        s, en = e.dxf.start, e.dxf.end
        if sx0 - 15 <= s.x <= sx1 + 15 and sy0 - 15 <= s.y <= sy1 + 15:
            mod_lines_in_sheet.append(LineString([(float(s.x), float(s.y)), (float(en.x), float(en.y))]))
    handles_o = list(ep_o.keys())
    broken_pairs = 0
    for i in range(len(handles_o)):
        hi = handles_o[i]
        if hi not in ep_m:
            continue
        for j in range(i + 1, len(handles_o)):
            hj = handles_o[j]
            if hj not in ep_m:
                continue
            for pi_idx, po_i in enumerate(ep_o[hi]):
                for pj_idx, po_j in enumerate(ep_o[hj]):
                    if math.hypot(po_i[0] - po_j[0], po_i[1] - po_j[1]) <= 0.35:
                        pm_i = ep_m[hi][pi_idx]
                        pm_j = ep_m[hj][pj_idx]
                        gap_after = math.hypot(pm_i[0] - pm_j[0], pm_i[1] - pm_j[1])
                        if gap_after > 1.5:
                            # If both separated endpoints still lie directly on another extended/newly-added table border line, not broken
                            pt_i, pt_j = Point(pm_i), Point(pm_j)
                            i_reconnected = sum(1 for ln in mod_lines_in_sheet if ln.distance(pt_i) <= 0.35) >= 2
                            j_reconnected = sum(1 for ln in mod_lines_in_sheet if ln.distance(pt_j) <= 0.35) >= 2
                            if i_reconnected and j_reconnected:
                                continue
                            broken_pairs += 1
                            if len(defects) < 6:
                                defects.append(
                                    {
                                        "defect_type": "BROKEN_CONTOUR",
                                        "description": f"Hở nét {gap_after:.2f}mm giữa #{hi} và #{hj} tại ({pm_i[0]:.1f}, {pm_i[1]:.1f}).",
                                    }
                                )

    # 2. Check for severe annotation text overlaps on newly added/modified red texts
    red_boxes: List[Tuple[str, Polygon]] = []
    other_boxes: List[Tuple[str, Polygon]] = []
    for e in doc_m.modelspace().query("TEXT MTEXT"):
        ins = getattr(e.dxf, "insert", None)
        if not ins or not (sx0 <= ins.x <= sx1 and sy0 <= ins.y <= sy1):
            continue
        txt = (e.plain_text() if hasattr(e, "plain_text") else str(getattr(e.dxf, "text", "") or "")).strip()
        if not txt:
            continue
        th = float(getattr(e.dxf, "char_height", getattr(e.dxf, "height", 5.0)) or 5.0)
        est_w = max(th * 0.8, min(len(txt) * th * 0.6, float(getattr(e.dxf, "width", 1e9) or 1e9)))
        bx = sbox(ins.x, ins.y - th * 0.8, ins.x + est_w, ins.y + th * 0.8)
        h_u = str(e.dxf.handle).upper()
        if int(getattr(e.dxf, "color", 256) or 256) == 1:
            red_boxes.append((h_u, bx))
        else:
            other_boxes.append((h_u, bx))

    for h_r, br in red_boxes:
        for h_o, bo in other_boxes:
            inter = br.intersection(bo).area
            if inter > 0.35 * min(br.area, bo.area):
                defects.append(
                    {
                        "defect_type": "TEXT_OVERLAP",
                        "description": f"Chữ đỏ #{h_r} đè lên chữ #{h_o}.",
                    }
                )
                break

    # 3. Optional VLM visual critique via active provider (supports Ollama Vision & Gemini)
    vlm_result: Optional[Dict[str, Any]] = None
    if use_vlm and before_png and after_png and before_png.is_file() and after_png.is_file():
        try:
            from backend.services.vision_self_critique_loop import (
                VISION_CRITIQUE_PROMPT,
                _extract_json_payload,
                default_vlm_vision_critique_fn,
                encode_image_base64,
                generate_zoom_crops,
            )

            crops = [(cp.stem, encode_image_base64(cp)) for cp in generate_zoom_crops(after_png)]
            raw = default_vlm_vision_critique_fn(
                VISION_CRITIQUE_PROMPT.format(user_prompt=request_text, cad_measured_summary="(Kiểm tra hậu kiểm ảnh Before/After)"),
                encode_image_base64(before_png),
                encode_image_base64(after_png),
                zoom_crops=crops,
            )
            vlm_result = _extract_json_payload(raw)
            if not vlm_result.get("passed", True):
                for df in vlm_result.get("defects_found") or []:
                    defects.append(
                        {
                            "defect_type": str(df.get("defect_type") or "VISUAL_DEFECT"),
                            "description": str(df.get("description") or ""),
                        }
                    )
        except Exception as ex:
            vlm_result = {"skipped": True, "reason": str(ex)}

    return {
        "passed": len(defects) == 0,
        "broken_contour_pairs": broken_pairs,
        "defects": defects,
        "vlm_critique": vlm_result,
    }
