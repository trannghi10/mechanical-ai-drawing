"""Kích thước "giả": khối nét + mũi tên + chữ số (file xuất từ phần mềm CAD khác, hoặc kích thước đã bị Explode).

Đọc lại hình học của từng khối thành kích thước thẳng thật (2 điểm đo, phương đo, đường kích thước, số ghi) để
có thể dựng lại đối tượng DIMENSION của AutoCAD, nhờ đó bản vẽ sửa được như bản vẽ thường.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

Pt = Tuple[float, float]

_NUM = re.compile(r"(?<![\d.])(\d+(?:[.,]\d+)?)(?![\d.])")


def _xy(v: Any) -> Pt:
    return (float(v[0]), float(v[1]))


def _sub(a: Pt, b: Pt) -> Pt:
    return (a[0] - b[0], a[1] - b[1])


def _dot(a: Pt, b: Pt) -> float:
    return a[0] * b[0] + a[1] * b[1]


def _len(a: Pt) -> float:
    return math.hypot(a[0], a[1])


def _unit(a: Pt) -> Pt:
    n = _len(a)
    return (a[0] / n, a[1] / n) if n > 1e-12 else (0.0, 0.0)


def plain_mtext(raw: str) -> str:
    """Bỏ mã định dạng MTEXT ({\\f...;}, \\P, \\A1;, %%c...) để lấy chữ hiển thị."""
    s = raw or ""
    s = re.sub(r"\\[ACFHQTW][^;\\{}]*;", "", s)
    s = re.sub(r"\\S([^;]*)\^([^;]*);", r"\1/\2", s)
    s = s.replace("\\P", " ").replace("\\~", " ")
    s = re.sub(r"\\[LlOoKk]", "", s)
    s = s.replace("{", "").replace("}", "")
    s = re.sub(r"%%[cC]", "Ø", s)
    s = re.sub(r"%%[dD]", "°", s)
    s = re.sub(r"%%[pP]", "±", s)
    return " ".join(s.split())


def _arrow(points: List[Pt]) -> Optional[Tuple[Pt, Pt, float]]:
    """Mũi tên tam giác -> (đỉnh mũi, hướng mũi chỉ tới)."""
    pts: List[Pt] = []
    for p in points:
        if not any(_len(_sub(p, q)) < 1e-6 for q in pts):
            pts.append(p)
    if len(pts) != 3:
        return None
    best = None
    for i in range(3):
        a, b, c = pts[i], pts[(i + 1) % 3], pts[(i + 2) % 3]
        base = _len(_sub(b, c))
        if best is None or base < best[0]:
            best = (base, a, ((b[0] + c[0]) / 2, (b[1] + c[1]) / 2))
    _, tip, mid = best
    d = _sub(tip, mid)
    if _len(d) < 1e-6 or best[0] > _len(d) * 1.5:
        return None
    return tip, _unit(d), _len(d)


def _gdt_font(doc: Any, style: str) -> bool:
    try:
        st = doc.styles.get(style) if doc is not None and style else None
        return bool(st) and "gdt" in str(st.dxf.font or "").lower()
    except Exception:
        return False


def read_block(entities: List[Any], doc: Any = None) -> Optional[Dict[str, Any]]:
    """entities: các đối tượng của khối (tọa độ đã ở hệ chứa khối). Trả về kích thước thẳng hoặc None."""
    arrows: List[Tuple[Pt, Pt, float]] = []
    lines: List[Tuple[Pt, Pt]] = []
    texts: List[Tuple[str, Pt, float]] = []
    for e in entities:
        t = e.dxftype()
        if t == "SOLID" or t == "TRACE":
            a = _arrow([_xy(e.dxf.get(k)) for k in ("vtx0", "vtx1", "vtx2", "vtx3") if e.dxf.hasattr(k)])
            if a:
                arrows.append(a)
        elif t == "LINE":
            p, q = _xy(e.dxf.start), _xy(e.dxf.end)
            if _len(_sub(p, q)) > 1e-6:
                lines.append((p, q))
        elif t in ("MTEXT", "TEXT"):
            raw = e.text if t == "MTEXT" else e.dxf.text
            txt = plain_mtext(raw)
            if _gdt_font(doc, e.dxf.get("style", "")):
                txt = {"n": "Ø", "v": "⌴", "w": "⌵", "x": "↧"}.get(txt.strip(), txt)  # ký hiệu font AIGDT
            h = float(e.dxf.get("char_height" if t == "MTEXT" else "height", 2.5) or 2.5)
            texts.append((txt, _xy(e.dxf.insert), h))
    if len(arrows) != 2 or not texts:
        return None
    numeric = [t for t in texts if _NUM.search(t[0].replace(",", "."))]
    if len(numeric) != 1 or any(len(t[0]) > 3 for t in texts if t is not numeric[0]):
        return None  # kích thước tọa độ / nhiều số / chú thích dài: không phải kích thước thẳng đơn
    prefix = "".join(t[0] for t in sorted((t for t in texts if t is not numeric[0]), key=lambda t: t[1][0])
                     if t[1][0] <= numeric[0][1][0] + 1e-6)
    suffix = "".join(t[0] for t in texts if t is not numeric[0] and t[1][0] > numeric[0][1][0] + 1e-6)
    texts = [(prefix + numeric[0][0] + suffix, numeric[0][1], numeric[0][2])]
    (t1, d1, a1), (t2, d2, a2) = arrows
    axis = _sub(t2, t1)
    span = _len(axis)
    if span < 1e-6:
        return None
    u = _unit(axis)
    # hai mũi tên cùng nằm trên một phương đo và chỉ ngược chiều nhau (vào trong hoặc ra ngoài)
    if abs(abs(_dot(d1, u)) - 1.0) > 0.02 or abs(abs(_dot(d2, u)) - 1.0) > 0.02 or _dot(d1, d2) > -0.98:
        return None
    n = (-u[1], u[0])
    text, tpos, th = texts[0]
    m = _NUM.search(text.replace(",", "."))
    if not m:
        return None
    value = float(m.group(1))

    def ext_point(tip: Pt) -> Optional[Pt]:
        best = None
        for p, q in lines:
            v = _unit(_sub(q, p))
            if abs(_dot(v, u)) > 0.02:  # đường dóng vuông góc phương đo
                continue
            # đi qua (hoặc kéo dài qua) đỉnh mũi tên
            if abs(_dot(_sub(tip, p), u)) > max(0.02, span * 1e-4):
                continue
            far = max((p, q), key=lambda r: abs(_dot(_sub(r, tip), n)))
            dist = abs(_dot(_sub(far, tip), n))
            if best is None or dist > best[1]:
                best = (far, dist)
        return best[0] if best else None

    f1, f2 = ext_point(t1), ext_point(t2)
    # Không có đường dóng = chân kích thước nằm ngay trên đường kích thước
    f1 = f1 or t1
    f2 = f2 or t2
    if abs(_dot(_sub(f2, f1), u)) < 1e-6:
        return None
    return {
        "p1": f1,
        "p2": f2,
        "line_point": t1,
        "angle": math.degrees(math.atan2(u[1], u[0])) % 180.0,
        "value": value,
        "text": text,
        "number": m.group(1),
        "text_pos": tpos,
        "text_height": th,
        "drawn_length": span,
        "arrow_size": max(a1, a2),
        "layer": "",
    }


def find_pseudo_dimensions(doc: Any, layout: Any) -> List[Dict[str, Any]]:
    """Mọi khối kích thước giả trong một layout: [{'insert': handle, ...read_block}]."""
    out: List[Dict[str, Any]] = []
    for ins in layout.query("INSERT"):
        blk = doc.blocks.get(ins.dxf.name)
        if blk is None:
            continue
        try:
            ents = list(ins.virtual_entities())
        except Exception:
            continue
        kinds = {e.dxftype() for e in ents}
        if not ({"SOLID", "TRACE"} & kinds) or not ({"MTEXT", "TEXT"} & kinds) or "LINE" not in kinds:
            continue
        info = read_block(ents, doc)
        if info:
            info["insert"] = str(ins.dxf.handle).upper()
            info["block"] = str(ins.dxf.name)
            info["layer"] = str(ins.dxf.layer)
            out.append(info)
    return out


_GEOM = ("LINE", "ARC", "CIRCLE", "ELLIPSE", "LWPOLYLINE", "POLYLINE", "SPLINE")


def _signature(e: Any) -> Optional[Tuple[Pt, float]]:
    """(điểm đặc trưng, kích thước đặc trưng) để so một hình trên giấy với bản sao của nó trong Model."""
    t = e.dxftype()
    try:
        if t == "LINE":
            a, b = _xy(e.dxf.start), _xy(e.dxf.end)
            return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2), _len(_sub(a, b))
        if t in ("CIRCLE", "ARC"):
            return _xy(e.dxf.center), float(e.dxf.radius)
        if t == "ELLIPSE":
            return _xy(e.dxf.center), _len(_xy(e.dxf.major_axis))
        if t in ("LWPOLYLINE", "POLYLINE", "SPLINE"):
            if t == "LWPOLYLINE":
                pts = [(float(x), float(y)) for x, y, *_ in e.get_points()]
            elif t == "POLYLINE":
                pts = [_xy(v.dxf.location) for v in e.vertices]
            else:
                pts = [_xy(p) for p in (e.control_points or e.fit_points)]
            if len(pts) < 2:
                return None
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            return ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2), math.hypot(max(xs) - min(xs), max(ys) - min(ys))
    except Exception:
        return None
    return None


def _view_clusters(doc: Any, layout: Any) -> Optional[List[Dict[str, Any]]]:
    """Layout giấy vẽ lại hình của Model theo tỉ lệ từng hình chiếu (file xuất từ phần mềm khác, hình theo đúng thứ tự):
    ghép từng cặp hình giấy/Model, gom theo phép biến đổi model = giấy·s + o. Trả về các cụm {s, o, handles, box}."""
    from collections import Counter, defaultdict

    msp = doc.modelspace()
    pg = [e for e in layout if e.dxftype() in _GEOM]
    mg = [e for e in msp if e.dxftype() in _GEOM]
    if len(pg) < 4 or len(pg) != len(mg):
        return None
    if sum(a.dxftype() != b.dxftype() for a, b in zip(pg, mg)) > max(2, len(pg) // 100):
        return None
    pairs = []
    partner = {id(a): b for a, b in zip(pg, mg)}
    for a, b in zip(pg, mg):
        sa, sb = (_signature(a), _signature(b)) if a.dxftype() == b.dxftype() else (None, None)
        if not sa or not sb or sa[1] <= 1e-6:
            pairs.append((a, None))
            continue
        k = sb[1] / sa[1]
        pairs.append((a, (k, (sb[0][0] - sa[0][0] * k, sb[0][1] - sa[0][1] * k))))
    keys = Counter()
    for _, tr in pairs:
        if tr:
            keys[(round(tr[0], 3), round(tr[1][0], 1), round(tr[1][1], 1))] += 1
    groups = [k for k, n in keys.most_common() if n >= 3]
    if not groups:
        return None
    members: Dict[tuple, List[Any]] = defaultdict(list)
    exact: Dict[tuple, List[Tuple[float, float, float]]] = defaultdict(list)
    fitted = 0
    for a, tr in pairs:
        if not tr:
            continue
        for k in groups:
            if abs(tr[0] - k[0]) <= max(1e-3, k[0] * 1e-3) and abs(tr[1][0] - k[1]) <= 0.2 + 1e-3 * abs(k[1]) \
                    and abs(tr[1][1] - k[2]) <= 0.2 + 1e-3 * abs(k[2]):
                members[k].append(a)
                exact[k].append((tr[0], tr[1][0], tr[1][1]))
                fitted += 1
                break
    if fitted < 0.9 * len(pg):
        return None
    out = []
    for k in groups:
        hs = members.get(k) or []
        if not hs:
            continue
        from ezdxf import bbox as _bb
        bx = _bb.extents(hs)
        pts: List[Pt] = []
        for e in hs:
            pts.extend(_feature_points(e))
        # khóa gom đã làm tròn: phép biến đổi thật lấy trung vị của các cặp (sai số làm tròn 0.1 làm lệch chân kích thước)
        ex = exact[k]
        med = lambda i: sorted(v[i] for v in ex)[len(ex) // 2]  # noqa: E731
        out.append({"s": med(0), "o": (med(1), med(2)), "entities": hs, "points": pts,
                    "model_entities": [partner[id(e)] for e in hs],
                    "box": (bx.extmin.x, bx.extmin.y, bx.extmax.x, bx.extmax.y)})
    return out


def _feature_points(e: Any) -> List[Pt]:
    t = e.dxftype()
    try:
        if t == "LINE":
            return [_xy(e.dxf.start), _xy(e.dxf.end)]
        if t == "CIRCLE":
            c, r = _xy(e.dxf.center), float(e.dxf.radius)
            return [c, (c[0] + r, c[1]), (c[0] - r, c[1]), (c[0], c[1] + r), (c[0], c[1] - r)]
        if t == "ARC":
            c, r = _xy(e.dxf.center), float(e.dxf.radius)
            out = [c, _xy(e.start_point), _xy(e.end_point)]
            for deg in (0, 90, 180, 270):
                a0, a1 = float(e.dxf.start_angle) % 360, float(e.dxf.end_angle) % 360
                if (a0 <= deg <= a1) if a0 <= a1 else (deg >= a0 or deg <= a1):
                    out.append((c[0] + r * math.cos(math.radians(deg)), c[1] + r * math.sin(math.radians(deg))))
            return out
        if t == "ELLIPSE":
            return [_xy(e.dxf.center)] + [_xy(p) for p in e.vertices([0, math.pi / 2, math.pi, 3 * math.pi / 2])]
        if t == "LWPOLYLINE":
            return [(float(x), float(y)) for x, y, *_ in e.get_points()]
        if t == "POLYLINE":
            return [_xy(v.dxf.location) for v in e.vertices]
        if t == "SPLINE":
            return [_xy(p) for p in (e.fit_points or e.control_points)]
    except Exception:
        return []
    return []


def _cluster_for(clusters: List[Dict[str, Any]], pts: List[Pt]) -> Optional[Dict[str, Any]]:
    """Cụm (hình chiếu) chứa các điểm: điểm trùng/gần điểm đặc trưng của hình nào nhất."""
    best = None
    for c in clusters:
        d = 0.0
        for p in pts:
            d += min((math.hypot(p[0] - q[0], p[1] - q[1]) for q in c["points"]), default=1e18)
        if best is None or d < best[0]:
            best = (d, c)
    return best[1] if best else None


def _snap_to_geometry(p: Pt, line_pt: Pt, u: Pt, points: List[Tuple[Pt, bool]], k: float) -> Pt:
    """Chân đường dóng của kích thước xuất từ phần mềm khác chừa khe với hình (hoặc chỉ tới tâm lỗ qua dấu tâm):
    dời chân dọc trục đường dóng tới điểm hình thật trên trục (ưu tiên tâm lỗ/cung), ra phía xa đường kích thước."""
    n = (-u[1], u[0])
    away = 1.0 if _dot(_sub(p, line_pt), n) >= 0 else -1.0
    tol_u = 0.01 * k + 1e-4
    best = None
    for q, is_center in points:
        du = _dot(_sub(q, p), u)
        if abs(du) > tol_u:
            continue
        dn = _dot(_sub(q, p), n) * away  # >0: xa đường kích thước hơn
        if dn < -0.5 * k or dn > 15.0 * k:
            continue
        score = (0 if dn >= -1e-6 else 1, 0 if is_center else 1, abs(dn))
        if best is None or score < best[0]:
            best = (score, q)
    return best[1] if best else p


def _separate_views(clusters: List[Dict[str, Any]]) -> None:
    """Bản sao Model của các hình chiếu khác tỉ lệ có thể nằm chồng lên nhau: dời từng hình chiếu (trừ hình lớn nhất)
    sang vùng trống bên phải để mỗi khung nhìn chỉ thấy hình của nó."""
    if len(clusters) < 2:
        return
    from ezdxf import bbox
    from ezdxf.math import Matrix44

    def mbox(c: Dict[str, Any]) -> Tuple[float, float, float, float]:
        x0, y0, x1, y1 = c["box"]
        k, o = c["s"], c["o"]
        # chừa chỗ cho kích thước/chú thích quanh hình
        m = 0.25 * max(x1 - x0, y1 - y0) * k
        return (x0 * k + o[0] - m, y0 * k + o[1] - m, x1 * k + o[0] + m, y1 * k + o[1] + m)

    order = sorted(clusters, key=lambda c: -len(c["entities"]))
    placed = [mbox(order[0])]
    right = placed[0][2]
    for c in order[1:]:
        b = mbox(c)
        if not any(b[0] < p[2] and p[0] < b[2] and b[1] < p[3] and p[1] < b[3] for p in placed):
            placed.append(b)
            right = max(right, b[2])
            continue
        dx = right + 0.1 * (b[2] - b[0]) - b[0]
        for e in c["model_entities"]:
            try:
                e.transform(Matrix44.translate(dx, 0.0, 0.0))
            except Exception:
                pass
        c["o"] = (c["o"][0] + dx, c["o"][1])
        b = (b[0] + dx, b[1], b[2] + dx, b[3])
        placed.append(b)
        right = b[2]


def _is_sheet_frame(e: Any, layout_box: Any) -> bool:
    name = str(e.dxf.get("name", "")).lower() if e.dxftype() == "INSERT" else ""
    if any(k in name for k in ("title", "frame", "border", "khung")):
        return True
    try:
        from ezdxf import bbox
        b = bbox.extents([e])
        return bool(b.has_data and layout_box is not None and b.size.x * b.size.y > 0.5 * layout_box.size.x * layout_box.size.y)
    except Exception:
        return False


def normalize_document(doc: Any) -> Dict[str, Any]:
    """Dựng lại kích thước thật trong Model cho bản vẽ chỉ có kích thước giả trên layout giấy.

    - kích thước giả đọc được -> DIMENSION trong Model (đo đúng hình tỉ lệ thật, số ghi giữ nguyên nhờ DIMLFAC);
    - hình trên giấy trùng bản Model -> xóa; chú thích còn lại trên giấy (dấu tâm, mặt cắt, bóng số, gạch mặt cắt...)
      -> sang Model theo tỉ lệ của hình chiếu chứa nó;
    - mỗi hình chiếu một khung nhìn hiện Model đúng chỗ, đúng tỉ lệ -> bản in như cũ.
    Trả về {'dimensions': n, 'layouts': [...]} (n = 0: không đổi gì)."""
    from ezdxf import bbox
    from ezdxf.math import Matrix44

    report: Dict[str, Any] = {"dimensions": 0, "layouts": []}
    msp = doc.modelspace()
    if any(True for _ in msp.query("DIMENSION")):
        return report
    for layout in list(doc.layouts):
        if layout.name.lower() == "model" or any(True for _ in layout.query("DIMENSION")):
            continue
        dims = find_pseudo_dimensions(doc, layout)
        if not dims:
            continue
        clusters = _view_clusters(doc, layout)
        if not clusters:
            continue
        if not doc.dimstyles.has_entry("AI_RECON"):
            ds = doc.dimstyles.new("AI_RECON")
            ds.dxf.dimtad = 1
            ds.dxf.dimzin = 8
            ds.dxf.dimtih = 0
            ds.dxf.dimtoh = 0
        _separate_views(clusters)
        for c in clusters:
            fp: List[Tuple[Pt, bool]] = []
            for e in c["model_entities"]:
                t = e.dxftype()
                pts = _feature_points(e)
                if t in ("CIRCLE", "ARC", "ELLIPSE") and pts:
                    fp.append((pts[0], True))
                    pts = pts[1:]
                fp.extend((q, False) for q in pts)
            c["model_points"] = fp
        made = 0
        for c in clusters:
            c["extent"] = list(c["box"])

        def grow(c: Dict[str, Any], pts: List[Pt], margin: float = 0.0) -> None:
            for p in pts:
                c["extent"][0] = min(c["extent"][0], p[0] - margin)
                c["extent"][1] = min(c["extent"][1], p[1] - margin)
                c["extent"][2] = max(c["extent"][2], p[0] + margin)
                c["extent"][3] = max(c["extent"][3], p[1] + margin)

        for d in dims:
            c = _cluster_for(clusters, [d["p1"], d["p2"]])
            if c is None:
                continue
            ln2 = (d["line_point"][0] + (d["p2"][0] - d["p1"][0]), d["line_point"][1] + (d["p2"][1] - d["p1"][1]))
            grow(c, [d["p1"], d["p2"], d["line_point"], ln2, d["text_pos"]], margin=3.0 * d["text_height"])
            k, o = c["s"], c["o"]
            tm = lambda p: (p[0] * k + o[0], p[1] * k + o[1])  # noqa: E731
            p1, p2, lp = tm(d["p1"]), tm(d["p2"]), tm(d["line_point"])
            ang = math.radians(d["angle"])
            u = (math.cos(ang), math.sin(ang))
            p1 = _snap_to_geometry(p1, lp, u, c["model_points"], k)
            p2 = _snap_to_geometry(p2, lp, u, c["model_points"], k)
            meas = abs((p2[0] - p1[0]) * math.cos(ang) + (p2[1] - p1[1]) * math.sin(ang))
            if meas < 1e-9:
                continue
            num = d["number"]
            dec = len(num.split(".")[1]) if "." in num else 0
            txt = d["text"].replace(num, "<>", 1) if d["text"] != num else "<>"
            ov = {
                "dimlfac": d["value"] / meas,
                "dimdec": dec,
                "dimtxt": d["text_height"] * k,
                "dimasz": max(d.get("arrow_size") or 0.0, 1e-3) * k,
                "dimexe": 1.0 * k,
                "dimexo": 0.0,
                "dimgap": 0.5 * k,
            }
            try:
                if not doc.layers.has_entry(d.get("layer") or "Dimensions"):
                    doc.layers.add(d.get("layer") or "Dimensions")
                dim = msp.add_linear_dim(base=lp, p1=p1, p2=p2, angle=d["angle"], text=txt, dimstyle="AI_RECON",
                                         override=ov, dxfattribs={"layer": d.get("layer") or "Dimensions"})
                dim.render()
                # ezdxf để giá trị đo (mã 42) = -1; AutoCAD đọc kích thước như vậy có thể sập (0xC0000005)
                dim.dimension.dxf.actual_measurement = meas
            except Exception:
                continue
            ins = doc.entitydb.get(d["insert"])
            if ins is not None:
                layout.delete_entity(ins)
            made += 1
        if not made:
            continue
        # hình giấy trùng bản Model -> xóa; chú thích còn lại -> sang Model (trừ khung tên, khung nhìn, ghi chú chữ)
        try:
            lbox = bbox.extents([e for e in layout if e.dxftype() != "VIEWPORT"])
        except Exception:
            lbox = None
        moved = 0
        for e in list(layout):
            t = e.dxftype()
            if t == "VIEWPORT" or t in ("MTEXT", "TEXT"):
                continue
            if t in _GEOM:
                layout.delete_entity(e)
                continue
            if _is_sheet_frame(e, lbox):
                continue
            try:
                b = bbox.extents([e])
                if not b.has_data:
                    continue
                c = _cluster_for(clusters, [(b.center.x, b.center.y)])
                if c is None:
                    continue
                grow(c, [(b.extmin.x, b.extmin.y), (b.extmax.x, b.extmax.y)], margin=1.0)
                layout.move_to_layout(e, msp)
                e.transform(Matrix44.chain(Matrix44.scale(c["s"], c["s"], 1.0),
                                           Matrix44.translate(c["o"][0], c["o"][1], 0.0)))
                moved += 1
            except Exception:
                continue
        # mỗi hình chiếu một khung nhìn hiện đúng vùng Model của nó, tỉ lệ 1/s
        vp_layer = "0"
        for vp in list(layout.query("VIEWPORT")):
            if int(vp.dxf.get("id", 2) or 2) != 1:
                vp_layer = vp.dxf.get("layer", "0") or "0"
                layout.delete_entity(vp)
        if not doc.layers.has_entry(vp_layer):
            doc.layers.add(vp_layer)
        for c in clusters:
            x0, y0, x1, y1 = c["extent"]
            pad = 1.0
            w, h = x1 - x0 + 2 * pad, y1 - y0 + 2 * pad
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            layout.add_viewport(center=(cx, cy), size=(w, h),
                                view_center_point=(cx * c["s"] + c["o"][0], cy * c["s"] + c["o"][1]),
                                view_height=h * c["s"], dxfattribs={"layer": vp_layer})
        report["dimensions"] += made
        report["layouts"].append({"layout": layout.name, "views": [(c["s"], len(c["entities"])) for c in clusters],
                                  "dimensions": made, "moved": moved})
    if not report["dimensions"]:
        # Kích thước vẽ rời ngay trong bản vẽ (đã Explode / file sinh từ phần mềm khác): dựng lại tại chỗ
        try:
            from cad.loose_dimensions import normalize_loose
            loose = normalize_loose(doc)
            report["dimensions"] += loose.get("dimensions", 0)
            report["layouts"].extend(loose.get("layouts", []))
        except Exception:
            pass
    return report
