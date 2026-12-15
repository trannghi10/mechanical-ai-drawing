"""Visual Tag Grounding ([V_i], [D_j]) + Zero-Shot Multi-View CAD Sync Planner."""

from __future__ import annotations

import base64
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from PIL import Image, ImageDraw, ImageFont


ZERO_SHOT_MULTI_VIEW_SYSTEM_PROMPT = """
BẠN LÀ KỸ SƯ TRƯỞNG THIẾT KẾ CƠ KHÍ & PHÂN TÍCH HÌNH HỌC HỌA HÌNH (ZERO-SHOT CAD AGENT).
Bạn được cung cấp:
1. Ảnh chụp bản vẽ kỹ thuật ĐÃ GẮN THẺ NHÃN TRỰC QUAN:
   - Thẻ màu xanh dương [V1], [V2]... đánh dấu từng hình chiếu (đứng, bằng, cạnh, 3D trục đo).
   - Thẻ màu cam [D1: 71], [D2: 14]... đánh dấu từng kích thước kèm số đo thật.
2. Dữ liệu JSON ánh xạ từng thẻ [V_i] và [D_j] sang Handle thật trong AutoCAD (kèm tọa độ ext_point_1, ext_point_2).

HÃY TỰ SUY LUẬN VÀ LẬP KẾ HOẠCH CHỈNH SỬA ĐỒNG BỘ THEO CÁC NGUYÊN LÝ SAU (KHÔNG CẦN HƯỚNG DẪN TỪNG MẪU):

0. NHẬN DIỆN SẢN PHẨM, TÊN TỪNG BỘ PHẬN, CẤU TRÚC LẮP RÁP & BẢO TOÀN PHỦ BÌ / CHI TIẾT TÁCH RỜI:
   - Trước khi lập lệnh sửa, HÃY NHÌN KỸ TOÀN BỘ ẢNH [V1], [V2]... và văn bản bảng kê để gọi chính xác tên sản phẩm (`product_name`, ví dụ: "Bộ khóa bàn đồng thau M05-06-0061 — 2 khóa (JR/QT) và 4 con vít, phôi thau vuông 10x10", "Bàn tròn chân côn").
   - Liệt kê MỌI bộ phận / chi tiết / cụm hình chiếu riêng biệt xuất hiện trên các thẻ `[V_i]` vào `assembly_components` với **tên bộ phận cơ khí cụ thể** (VD: "Ngàm khóa chữ L (đế/tai ngàm)", "Thân khóa lắp chốt & khe gài", "Thanh chốt xoay & núm vặn", "Vít đồng thau", "Biến thể quy cách QT", KHÔNG gọi chung chung một tên cho mọi hình chiếu), phân loại `relation_to_request`:
     + `"target"`: Đúng bộ phận / kích thước mà người dùng trực tiếp yêu cầu sửa.
     + `"coupled_mating"`: Bộ phận khác gắn liền trực tiếp, hàn/bắt vít cứng hoặc chung đường gióng bắt buộc phải đổi theo để bộ sản phẩm vẫn lắp khớp.
     + `"independent_unchanged"`: Chi tiết tách rời không dính liền (vd thanh chốt gài, núm vặn, con vít, phụ kiện rời), cụm biến thể quy cách khác (vd cụm đã là 3mm khi user chỉ yêu cầu đổi 2.5->3), hoặc chi tiết không bị ảnh hưởng. TUYỆT ĐỐI KHÔNG đưa `[V_i]` của `"independent_unchanged"` vào `universal_dimension_edits`!
   - QUYẾT ĐỊNH CHÍNH SÁCH ĐỒNG BỘ TÙY THEO TỪNG SẢN PHẨM (`envelope_behavior`):
     + `"propagate_to_related_parts"`: CHỈ dùng khi bản chất sản phẩm là khung hàn/kết cấu lớn (`>= 30mm`), hoặc user yêu cầu rõ đổi chiều cao/chiều dài/đường kính tổng thể kéo theo toàn bộ cụm.
     + `"preserve_outer_envelope"`: BẮT BUỘC dùng khi user chỉ đổi kích thước nhỏ (`< 30mm`) như **độ dày tấm/vách (`thickness`)** hoặc kích thước khe/bậc nội bộ trong phủ bì mà **không nói đổi kích thước phủ bì tổng**, để kiểm tra xung đột chuỗi (`chain_conflicts`) và bảo toàn các kích thước phủ bì/chi tiết không dính liền!
   - PHÂN BIỆT RÕ VAI TRÒ KÍCH THƯỚC (`semantic_role` trên từng `[D_j]`):
     + Luôn kiểm tra `semantic_role` của từng `[D_j]` (`thickness` = độ dày tấm/vách mỏng; `outer_height`/`height` = chiều cao đứng; `outer_length`/`length` = chiều dài ngang; `internal_clearance` = khe/bậc nội bộ; `diameter`/`radius` = Ø/R).
     + KHÔNG nhầm chiều dài ngang `14` với chiều cao đứng `14`, và KHÔNG nhầm yêu cầu "thay đổi độ dày `2.5→3`" thành thay đổi chiều cao `14` của chi tiết lắp ghép khác!
   - NGUYÊN LÝ LIÊN ĐỚI = DÍNH LIỀN HÌNH HỌC (áp dụng cho MỌI bản vẽ):
     + Trước khi kết luận một kích thước khác phải đổi theo, hãy xác định nó đo trên CHI TIẾT NÀO: hai chân đường gióng của nó chạm vào khối nét nào.
     + Một kích thước P chỉ bị ảnh hưởng khi P đo trên CÙNG một khối liền (nét chạm nhau, hàn/liền khối) với đoạn được sửa. Khe hở / khoảng cách giữa hai chi tiết tách rời, hoặc kích thước của chi tiết khác nằm cạnh, KHÔNG phải chuỗi cứng.
     + Nếu đoạn được sửa không dính liền với P thì P giữ nguyên, KHÔNG ghi `chain_conflicts`, KHÔNG đưa P vào `universal_dimension_edits`. Không suy ra "tổng chuỗi" chỉ vì các số cộng lại bằng nhau hay nằm thẳng hàng.

1. ĐỒNG BỘ ĐA HÌNH CHIẾU (ORTHOGRAPHIC PROJECTION SYNC):
   - Nhìn vào ảnh và nhóm thẳng hàng (OrthographicGroups): Nếu một kích thước (ví dụ chiều dài 71mm) bị thay đổi trên một hình chiếu, BẮT BUỘC tìm TẤT CẢ các hình chiếu thẳng hàng khác có cùng kích thước tổng đó (ví dụ cả 3 hình chiếu mang số 71) để co/giãn đồng thời cùng một lượng delta.

2. ĐỒNG BỘ KÍCH THƯỚC CHUỖI & KÍCH THƯỚC DẪN XUẤT (CHAIN & COUPLED DIMENSION SOLVER):
   - Kiểm tra ĐẦY ĐỦ MỌI THÔNG SỐ trong yêu cầu người dùng (ví dụ: đường kính/chiều dài, độ dày, chiều cao...). KHÔNG ĐƯỢC bỏ sót độ dày hoặc chiều cao!
   - Nếu một kích thước trong `ID` (hoặc chiều dài tổng) và độ dày thành `t` CÙNG thay đổi trên kết cấu vành tròn / khung hộp, phải tính lại kích thước bao ngoài dẫn xuất theo đúng công thức hình học mới: `OD_new = ID_new + 2 * t_new` (ví dụ `988->800` và `25->30` => đường kính ngoài `1038` phải thành `800 + 2*30 = 860`, TUYỆT ĐỐI KHÔNG nhầm thành `850`; bán kính ngoài `519 -> 430`; gờ viền `1048 -> 870`; thanh bán kính chữ thập `(800 - 30)/2 = 385`).
   - TUYỆT ĐỐI KHÔNG nhầm kích thước đường kính lỗ (`%%C25` / `Ø25`) với kích thước độ dày tấm/thành `25` khi user yêu cầu đổi độ dày!
   - Nếu một kích thước tổng L = d1 + d2 + d3 (ví dụ: 71 = 14 + 21 + 36, hoặc 71 = 14 + 24 + 33) thay đổi tổng L, hãy giữ nguyên các kích thước định vị lỗ đầu mút (như 14mm) và tự động cộng/trừ phần chênh lệch delta vào đoạn thân còn lại (ví dụ 36 -> 45, 33 -> 42), đồng thời cập nhật kích thước liên đới (77 -> 86, 61 -> 70).
   - Nếu chiều cao tổng thể thay đổi thêm `ΔH` (ví dụ `471 -> 480`, `ΔH = +9`), các chi tiết thành phần đứng lắp bên dưới như chân khung (`468 -> 477`), chân chấn (`463 -> 472`) cũng phải cộng thêm `+ΔH` tương ứng.
   - QUAN TRỌNG KHI THỰC THI TRÊN MỖI HÌNH CHIẾU:
     + Trên CÙNG MỘT hình chiếu [V_i], ưu tiên phát hành MỘT lệnh chính xác cho mỗi trục/vành tròn cần đổi (không phát hành nhiều lệnh mâu thuẫn trùng trục). Ưu tiên chọn kích thước tổng L hoặc đoạn thân dài cần kéo giãn kèm `keep_fixed_side` ("left" | "right" | "bottom" | "top" | "center") và `cut_fraction` (tỉ lệ 0.55..0.75 tính từ cạnh giữ cố định đi qua vùng thân trống, tránh cắt qua lỗ tròn/cụm trụ) để bảo toàn nguyên vẹn phần đầu lỗ 14mm.
     + Nếu trong cùng OrthographicGroup (`VerticalStack` / `HorizontalRow`) có hình chiếu 2D thẳng hàng (có đường kích thước) khớp đúng chiều dài tổng nhưng không ghi số tổng (ví dụ hình chiếu đứng/cạnh trên cùng), hãy liệt kê thêm `view_tag` đó vào `universal_dimension_edits` (mượn `target_dim_handle` của hình chiếu chính cùng nhóm).

3. ĐỒNG BỘ CHI TIẾT LẮP GHÉP ĐỐI ỨNG (MATING PART SYNC):
   - Nếu bản vẽ có 2 hoặc nhiều chi tiết lắp ghép / liên quan với nhau (ví dụ: chốt khóa và ngàm khóa; chân côn và bas đế/giằng/vòng la; mặt bích và lỗ bulông), khi thay đổi kích thước bộ phận mục tiêu thì TẤT CẢ chi tiết lắp ghép đối ứng và tờ tổng thể liên quan cũng phải co/giãn đồng bộ để lắp khít nhau.

4. NHẬN DIỆN HÌNH CHIẾU 3D TRỤC ĐO (ISOMETRIC VIEW GUARD):
   - Nếu thẻ [V_i] là hình vẽ phối cảnh 3D trục đo không có đường kích thước, KHÔNG đưa vào lệnh co giãn 2D (chỉ đánh dấu khoanh mây RevCloud nếu cần).

5. ĐÚNG BỘ PHẬN MỤC TIÊU & KÍ HIỆU LẠI BẢN SỬA (`text_updates`):
   - Chỉ chỉnh sửa đúng bộ phận được yêu cầu và các chi tiết lắp ghép trực tiếp với nó; KHÔNG tự ý sửa các chi tiết độc lập không liên quan.
   - Hỗ trợ mọi loại đường kích thước (ngang/dọc/xiên Aligned, đường kính Ø Diametric, bán kính R Radial, chiều dài cung ArcLength).
   - BẮT BUỘC rà soát `TEXT / BOM / ATTRIBUTE TRONG VÙNG`: nếu có tên chi tiết, quy cách thép/nhôm (vd `Khung sắt D1038 x 983mm`, `Sắt tấm 3x120x1066mm`), chiều dài cắt phôi, ghi chú lỗ hay ô bảng BOM mang số đo cũ hoặc số đo tổng dẫn xuất sau sửa (tính toán chính xác theo công thức hình học mới: ví dụ nếu đường kính trong đổi từ Ø988 thành Ø800 và độ dày thành tăng từ 25 thành 30 thì đường kính mới tương ứng 800 + 2×30 = 860 hoặc Ø870 cả viền, KHÔNG giữ nhầm số cũ 1038/983), HÃY xuất đầy đủ vào `text_updates` kèm `"handle"` chính xác (`"<HANDLE>"` của TEXT/MTEXT/ATTRIB hoặc `<TABLE_HANDLE>` của bảng ACAD_TABLE, TUYỆT ĐỐI KHÔNG tự bịa hậu tố `#row,col`), `"old_text"` (chuỗi gốc CẦN KHỚP NGUYÊN VĂN và BẮT BUỘC khác rỗng) và `"new_text"`. Chỉ đưa vào `text_updates` những dòng THỰC SỰ có số thay đổi.
   - Không cần tự tạo text cho bảng lịch sử sửa đổi (`Lần | Nội dung chỉnh sửa`) hay số Revision `(03)` — hệ thống CAD sẽ tự động ghi thêm dòng lịch sử sửa đổi và gắn bong bóng số lần sửa theo đúng tỷ lệ bản vẽ.

Trả về DUY NHẤT JSON hợp lệ (KHÔNG kèm markdown thừa, viết giải thích bằng Tiếng Việt) theo đúng cấu trúc:
{
  "product_name": "Tên sản phẩm cơ khí nhận diện được từ bản vẽ",
  "envelope_behavior": "propagate_to_related_parts | preserve_outer_envelope",
  "assembly_components": [
    {
      "component_name": "Tên bộ phận / chi tiết",
      "view_tags": ["V1", "V2"],
      "relation_to_request": "target | coupled_mating | independent_unchanged",
      "contact_or_mating_with": "Mô tả vị trí lắp ghép / tiếp xúc hoặc lý do tách rời / khác quy cách",
      "reason": "Giải thích ngắn gọn tại sao giữ nguyên hay phải sửa đồng bộ"
    }
  ],
  "chain_conflicts": [
    {
      "view_tag": "V_i",
      "protected_value": "<số đo phủ bì P đọc trên bản vẽ>",
      "requested_sum": "<tổng chuỗi sau sửa>",
      "reason": "Mô tả xung đột chuỗi kích thước nếu cộng dồn vượt quá kích thước phủ bì không yêu cầu sửa"
    }
  ],
  "reasoning_summary": "Giải thích ngắn gọn bằng Tiếng Việt sản phẩm nhận diện được, chi tiết mục tiêu, bộ phận liên đới lắp ghép phải sửa theo và các chi tiết tách rời được giữ nguyên",
  "universal_dimension_edits": [
    {
      "view_tag": "V1",
      "target_dim_handle": "Handle của đường Dim",
      "new_value": 80.0,
      "symmetric": false,
      "keep_fixed_side": "left",
      "cut_fraction": 0.68,
      "scope_entity_handles": ["Danh sách Handle hình học thuộc hình chiếu đó"],
      "reason": "Đồng bộ chiều dài chính trên hình chiếu [V1]"
    }
  ],
  "text_updates": [
    {
      "handle": "Handle của Text/MText/ACAD_TABLE",
      "old_text": "Chuỗi gốc chính xác trước khi sửa",
      "new_text": "Nội dung mới"
    }
  ]
}
"""


def _load_tag_font(size: int = 15) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_region_png_for_grounding(
    dxf_path: Path,
    world_bbox: Tuple[float, float, float, float],
    output_png: Path,
    width_px: int = 2400,
    preloaded_doc: Any = None,
) -> bool:
    """Render ảnh vùng bản vẽ khít tuyệt đối với world_bbox (không lề trắng) để ánh xạ pixel 1:1."""
    import ezdxf
    import matplotlib
    import numpy as np

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Arc as MplArc

    doc = preloaded_doc
    if doc is None:
        if not dxf_path.is_file():
            return False
        doc = ezdxf.readfile(str(dxf_path.resolve()))
    msp = doc.modelspace()
    min_x, min_y, max_x, max_y = world_bbox
    span_x = max(1e-3, max_x - min_x)
    span_y = max(1e-3, max_y - min_y)

    dpi = 200
    fig_w = width_px / dpi
    fig_h = max(3.0, fig_w * (span_y / span_x))
    fig = plt.figure(figsize=(fig_w, fig_h), dpi=dpi, facecolor="#0f172a")
    ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
    ax.set_facecolor("#0f172a")

    def _in_box(x: float, y: float, r: float = 0.0) -> bool:
        return (min_x - r) <= x <= (max_x + r) and (min_y - r) <= y <= (max_y + r)

    def _draw_entity(ent):
        etype = ent.dxftype()
        try:
            color_idx = getattr(ent.dxf, "color", 256)
            layer_up = str(getattr(ent.dxf, "layer", "") or "").upper()
        except Exception:
            color_idx, layer_up = 256, ""

        if etype == "CIRCLE":
            cen = (ent.dxf.center.x, ent.dxf.center.y)
            r = float(ent.dxf.radius)
            if _in_box(cen[0], cen[1], r):
                col = "red" if color_idx == 1 else ("#38bdf8" if layer_up == "CENTER" else "#e2e8f0")
                ls = "--" if layer_up == "CENTER" else "-"
                ax.add_patch(plt.Circle(cen, r, color=col, fill=False, linestyle=ls, linewidth=0.9))
        elif etype == "ARC":
            cen = (ent.dxf.center.x, ent.dxf.center.y)
            r = float(ent.dxf.radius)
            if _in_box(cen[0], cen[1], r):
                col = "red" if color_idx == 1 else ("#38bdf8" if layer_up == "CENTER" else "#e2e8f0")
                ax.add_patch(
                    MplArc(
                        cen,
                        2 * r,
                        2 * r,
                        angle=0,
                        theta1=ent.dxf.start_angle,
                        theta2=ent.dxf.end_angle,
                        color=col,
                        linewidth=0.9,
                    )
                )
        elif etype == "ELLIPSE":
            cen = (ent.dxf.center.x, ent.dxf.center.y)
            maj = ent.dxf.major_axis
            rmax = max(abs(maj.x), abs(maj.y), 5.0)
            if _in_box(cen[0], cen[1], rmax * 1.5):
                try:
                    pts = [(p.x, p.y) for p in ent.vertices(np.linspace(ent.dxf.start_param, ent.dxf.end_param, 48))]
                    if len(pts) >= 2:
                        col = "red" if color_idx == 1 else ("#38bdf8" if layer_up in ("HIDDEN", "CENTER") else "#e2e8f0")
                        ls = "--" if layer_up in ("HIDDEN", "CENTER") else "-"
                        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linestyle=ls, linewidth=0.85)
                except Exception:
                    pass
        elif etype == "SPLINE":
            try:
                pts = [(p.x, p.y) for p in ent.flattening(1.0)]
                if pts and any(_in_box(px, py, 20.0) for px, py in pts):
                    col = "red" if color_idx == 1 else "#e2e8f0"
                    ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linewidth=0.85)
            except Exception:
                pass
        elif etype == "LINE":
            sx, sy = ent.dxf.start.x, ent.dxf.start.y
            ex, ey = ent.dxf.end.x, ent.dxf.end.y
            if not (max(sx, ex) < min_x or min(sx, ex) > max_x or max(sy, ey) < min_y or min(sy, ey) > max_y):
                col = "red" if color_idx == 1 else ("#38bdf8" if layer_up in ("HIDDEN", "CENTER") else "#e2e8f0")
                ls = "--" if layer_up in ("HIDDEN", "CENTER") else "-"
                ax.plot([sx, ex], [sy, ey], color=col, linestyle=ls, linewidth=0.8)
        elif etype in ("LWPOLYLINE", "POLYLINE"):
            pts = list(ent.get_points()) if hasattr(ent, "get_points") else []
            if pts and any(_in_box(p[0], p[1], 10.0) for p in pts):
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if ent.is_closed:
                    xs.append(pts[0][0])
                    ys.append(pts[0][1])
                col = "red" if color_idx == 1 else "#e2e8f0"
                lw = 1.4 if color_idx == 1 else 0.9
                ax.plot(xs, ys, color=col, linewidth=lw)
        elif etype in ("SOLID", "3DFACE"):
            pts = []
            for attr in ("vtx0", "vtx1", "vtx2", "vtx3"):
                v = getattr(ent.dxf, attr, None)
                if v is not None:
                    pts.append((float(v.x), float(v.y)))
            if len(pts) >= 3 and any(_in_box(px, py, 10.0) for px, py in pts):
                pts.append(pts[0])
                ax.plot([p[0] for p in pts], [p[1] for p in pts], color="#94a3b8", linewidth=0.6)

    for ent in msp.query("CIRCLE ARC ELLIPSE SPLINE LINE LWPOLYLINE POLYLINE SOLID 3DFACE"):
        _draw_entity(ent)

    bname_draw_counts: Dict[str, int] = {}
    for ins in msp.query("INSERT"):
        ip = getattr(ins.dxf, "insert", None)
        if ip is None:
            continue
        bname_i = str(getattr(ins.dxf, "name", "") or "")
        if not bname_i.startswith("*D") and _in_box(ip.x, ip.y, max(span_x, span_y) * 0.6):
            cur_cnt = bname_draw_counts.get(bname_i, 0) + 1
            bname_draw_counts[bname_i] = cur_cnt
            if cur_cnt > 120:
                if cur_cnt % 10 == 0:
                    ax.plot([ip.x], [ip.y], marker=".", markersize=2, color="#64748b")
                continue
            try:
                for sub in ins.virtual_entities():
                    if sub.dxftype() == "INSERT":
                        for sub2 in sub.virtual_entities():
                            _draw_entity(sub2)
                    else:
                        _draw_entity(sub)
            except Exception:
                pass
            try:
                for att in getattr(ins, "attribs", []) or []:
                    ap = getattr(att.dxf, "insert", None)
                    raw_at = _clean_cad_text(str(getattr(att.dxf, "text", "") or ""))
                    if ap and raw_at and _in_box(ap.x, ap.y, 10.0):
                        ax.text(ap.x, ap.y, raw_at, color="#fde047", fontsize=7.0, ha="left", va="bottom")
            except Exception:
                pass

    for d in msp.query("DIMENSION ARC_DIMENSION"):
        dp = d.dxf.defpoint
        if not _in_box(dp.x, dp.y, 40.0):
            continue
        blk_name = getattr(d.dxf, "geometry", None)
        if not blk_name or blk_name not in doc.blocks:
            continue
        dim_col = "red" if d.dxf.color == 1 else "#22c55e"
        for ent in doc.blocks[blk_name]:
            if ent.dxftype() == "LINE":
                ax.plot([ent.dxf.start.x, ent.dxf.end.x], [ent.dxf.start.y, ent.dxf.end.y], color=dim_col, linewidth=0.8)
            elif ent.dxftype() == "ARC":
                r = ent.dxf.radius
                ax.add_patch(
                    MplArc(
                        (ent.dxf.center.x, ent.dxf.center.y),
                        2 * r,
                        2 * r,
                        angle=0,
                        theta1=ent.dxf.start_angle,
                        theta2=ent.dxf.end_angle,
                        color=dim_col,
                        linewidth=0.8,
                    )
                )
            elif ent.dxftype() in ("MTEXT", "TEXT"):
                raw = _clean_cad_text(str(ent.dxf.text or ""))
                ins = ent.dxf.insert
                rot = getattr(ent.dxf, "rotation", 0.0)
                ax.text(ins.x, ins.y, raw, color=dim_col, fontsize=8, rotation=rot, ha="center", va="center", weight="bold")

    for t in msp.query("TEXT MTEXT"):
        ins = t.dxf.insert
        if not _in_box(ins.x, ins.y):
            continue
        raw = _clean_cad_text(t.plain_text() if hasattr(t, "plain_text") else str(t.dxf.text or ""))
        if raw:
            col = "red" if t.dxf.color == 1 else "#fde047"
            ha, va = "left", "bottom"
            px, py = float(ins.x), float(ins.y)
            if t.dxftype() == "MTEXT":
                att = int(getattr(t.dxf, "attachment_point", 1) or 1)
                ha = "left" if att in (1, 4, 7) else ("center" if att in (2, 5, 8) else "right")
                va = "top" if att in (1, 2, 3) else ("center" if att in (4, 5, 6) else "bottom")
            elif t.dxftype() == "TEXT":
                hm = int(getattr(t.dxf, "halign", 0) or 0)
                vm = int(getattr(t.dxf, "valign", 0) or 0)
                ap = getattr(t.dxf, "align_point", None)
                if ap is not None and (hm != 0 or vm != 0):
                    px, py = float(ap.x), float(ap.y)
                ha = "center" if hm in (1, 4) else ("right" if hm == 2 else "left")
                va = "bottom" if vm in (0, 1) else ("center" if vm == 2 else "top")
            ax.text(px, py, raw, color=col, fontsize=7.5, ha=ha, va=va)

    ax.set_xlim(min_x, max_x)
    ax.set_ylim(min_y, max_y)
    ax.set_aspect("equal")
    ax.axis("off")

    output_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(str(output_png), dpi=dpi, facecolor="#0f172a")
    plt.close(fig)
    return True


def _clean_cad_text(raw: str) -> str:
    txt = re.sub(r"\\[AaCcFfHhQqTtWw][^;]*;", "", raw)
    txt = re.sub(r"\\S([^;^/]*)[/^]([^;]*);", r"(\1/\2)", txt)
    txt = (
        txt.replace(r"\U+2312", "⌒ ")
        .replace(r"\U+00B0", "°")
        .replace(r"\U+00B1", "±")
        .replace(r"\U+2205", "Ø")
        .replace("%%C", "Ø")
        .replace("%%c", "Ø")
        .replace("%%D", "°")
        .replace("%%d", "°")
        .replace("%%P", "±")
        .replace("%%p", "±")
    )
    return txt.replace("{", "").replace("}", "").replace(r"\P", " ").replace("\t", " ").strip()


def render_annotated_tags_on_image(
    base_png_path: Path,
    region_data: Dict[str, Any],
    world_bbox: Tuple[float, float, float, float],
    output_tagged_png: Path,
    view_start_index: int = 1,
    dim_start_index: int = 1,
) -> Dict[str, Any]:
    """
    Vẽ các thẻ trực quan [V1..Vn] và [D1..Dn] lên ảnh PNG của vùng bản vẽ
    và trả về bảng ánh xạ Tag -> Handle để gửi cho AI suy luận Zero-Shot.
    """
    img = Image.open(base_png_path).convert("RGBA")
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_tag_font(size=14)

    w_px, h_px = img.size
    min_x, min_y, max_x, max_y = world_bbox
    span_x = max(1e-6, max_x - min_x)
    span_y = max(1e-6, max_y - min_y)

    def world_to_pixel(wx: float, wy: float) -> Tuple[int, int]:
        px = int(((wx - min_x) / span_x) * w_px)
        py = int(((max_y - wy) / span_y) * h_px)  # Trục Y ảnh ngược với trục Y CAD
        return max(4, min(w_px - 8, px)), max(4, min(h_px - 8, py))

    tag_lookup: Dict[str, Any] = {
        "views": {},
        "dimensions": {},
        "orthographic_groups": region_data.get("orthographic_groups", []),
    }
    v_counter = view_start_index
    d_counter = dim_start_index

    views_list = region_data.get("views", [])
    has_dim_views = any(any(pc.get("associated_dimensions") for pc in vw.get("part_clusters", [])) for vw in views_list)
    for view in views_list:
        if has_dim_views and not any(pc.get("associated_dimensions") for pc in view.get("part_clusters", [])):
            continue
        v_tag = f"V{v_counter}"
        v_counter += 1

        vb = view.get("bounding_box", {})
        vmin = vb.get("min", [min_x, min_y])
        vmax = vb.get("max", [max_x, max_y])

        p1x, p1y = world_to_pixel(vmin[0], vmin[1])
        p2x, p2y = world_to_pixel(vmax[0], vmax[1])
        rx1, rx2 = min(p1x, p2x), max(p1x, p2x)
        ry1, ry2 = min(p1y, p2y), max(p1y, p2y)
        if rx2 <= rx1 + 2:
            rx2 = min(w_px - 4, rx1 + 4)
        if ry2 <= ry1 + 2:
            ry2 = min(h_px - 4, ry1 + 4)

        # Khung xanh dương bao quanh cụm hình chiếu + nhãn [V_i]
        draw.rectangle([rx1, ry1, rx2, ry2], outline=(14, 165, 233, 225), width=2)
        tag_top = max(0, ry1 - 20)
        tag_bot = max(tag_top + 18, ry1)
        draw.rectangle([rx1, tag_top, min(w_px - 2, rx1 + 42), tag_bot], fill=(2, 132, 199, 240))
        draw.text((rx1 + 5, tag_top + 2), v_tag, fill=(255, 255, 255, 255), font=font)

        all_view_handles: List[str] = list(view.get("annotation_handles", []) or [])
        view_dim_tags: List[str] = []
        for pc in view.get("part_clusters", []):
            all_view_handles.extend(pc.get("geometry_handles", []))

            for dim in pc.get("associated_dimensions", []):
                ori_str = str(dim.get("orientation") or "")
                etype_str = str(dim.get("entity_type") or "")
                txt_ovr = str(dim.get("text_override") or "")
                if any(k in ori_str.lower() for k in ("ang", "ord")) or "angular" in etype_str.lower() or "°" in txt_ovr:
                    continue
                d_tag = f"D{d_counter}"
                d_counter += 1
                val = float(dim.get("measurement", 0.0))
                ep1 = dim.get("ext_point_1", vmin)
                ep2 = dim.get("ext_point_2", vmax)
                mx, my = world_to_pixel((ep1[0] + ep2[0]) / 2.0, (ep1[1] + ep2[1]) / 2.0)

                label = f"{d_tag}:{val:g}"
                box_w = len(label) * 9 + 10
                bx1 = max(2, min(w_px - box_w - 2, mx - box_w // 2))
                by1 = max(2, min(h_px - 20, my - 10))
                draw.rectangle([bx1, by1, bx1 + box_w, by1 + 18], fill=(234, 88, 12, 235))
                draw.text((bx1 + 4, by1 + 1), label, fill=(255, 255, 255, 255), font=font)

                from backend.services.assembly_semantics_service import classify_dimension_semantic_role

                dim_payload_role = classify_dimension_semantic_role(
                    {
                        "measurement": val,
                        "orientation": ori_str,
                        "entity_type": etype_str,
                        "text_override": txt_ovr,
                        "ext_point_1": ep1,
                        "ext_point_2": ep2,
                    },
                    vb,
                )
                tag_lookup["dimensions"][d_tag] = {
                    "handle": dim.get("handle"),
                    "measurement": val,
                    "text_override": txt_ovr,
                    "orientation": ori_str,
                    "semantic_role": dim_payload_role,
                    "entity_type": etype_str,
                    "ext_point_1": [round(float(ep1[0]), 2), round(float(ep1[1]), 2)],
                    "ext_point_2": [round(float(ep2[0]), 2), round(float(ep2[1]), 2)],
                    "view_tag": v_tag,
                }
                view_dim_tags.append(d_tag)
                if dim.get("handle"):
                    all_view_handles.append(dim.get("handle", ""))

        tag_lookup["views"][v_tag] = {
            "view_id": view.get("view_id"),
            "view_label": view.get("view_label"),
            "bounding_box": vb,
            "dim_tags": view_dim_tags,
            "scope_entity_handles": sorted(set(h for h in all_view_handles if h)),
        }

    combined = Image.alpha_composite(img, overlay).convert("RGB")
    output_tagged_png.parent.mkdir(parents=True, exist_ok=True)
    combined.save(output_tagged_png, format="PNG")
    return tag_lookup


def _extract_json_block(raw_text: str) -> Dict[str, Any]:
    cleaned = raw_text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned)


def call_gemini_zero_shot_multi_view(
    user_prompt: str,
    tagged_images_with_context: List[Tuple[Path, Dict[str, Any]]],
    drawing_texts: Optional[List[Dict[str, Any]]] = None,
    model_override: Optional[str] = None,
    document_id: Optional[str] = None,
    product_3d_png: Optional[Path] = None,
    product_3d_text: Optional[str] = None,
    dependency_brief: Optional[str] = None,
    topological_graph_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Gửi ảnh gắn thẻ [V_i], [D_j] + JSON ánh xạ sang AI (Gemini hoặc Ollama nội bộ) để suy luận đồng bộ Zero-Shot."""
    from backend.services.ai_provider import settings as provider_settings

    active_provider = "gemini"
    try:
        active_provider, _ = provider_settings()
    except Exception:
        pass

    if active_provider == "gemini":
        if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
            raise RuntimeError("AI_OFFLINE đang bật; không thể gọi Gemini Vision.")
        from backend.services.gemini_service import settings as gemini_settings
        key, configured_model = gemini_settings()
    elif active_provider == "ollama":
        key, configured_model = "", ""
    else:
        if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
            raise RuntimeError(f"AI_OFFLINE đang bật; không thể gọi {active_provider}.")
        key, configured_model = "", ""

    from backend.services.gemini_http import model_chain
    models_to_try: List[str] = model_chain(model_override, "gemini-2.5-flash", configured_model, "gemini-2.5-flash-lite")

    compact_contexts = []
    for idx, (_, ctx) in enumerate(tagged_images_with_context, 1):
        compact_contexts.append(
            {
                "region_index": idx,
                "region_id": ctx.get("region_id"),
                "region_title": ctx.get("region_title"),
                "orthographic_groups": ctx.get("orthographic_groups", []),
                "dimensions": ctx.get("dimensions", {}),
                "views": {
                    vt: {
                        "view_id": v.get("view_id"),
                        "view_label": v.get("view_label"),
                        "bounding_box": v.get("bounding_box"),
                        "dim_tags": v.get("dim_tags", []),
                        "entity_count": len(v.get("scope_entity_handles", [])),
                    }
                    for vt, v in ctx.get("views", {}).items()
                },
            }
        )

    parts: List[Dict[str, Any]] = [
        {"text": ZERO_SHOT_MULTI_VIEW_SYSTEM_PROMPT},
        {"text": f"YÊU CẦU NGƯỜI DÙNG: {user_prompt}"},
        {"text": "BẢN ĐỒ ÁNH XẠ THẺ TRỰC QUAN -> AUTOCAD HANDLE:\n" + json.dumps(compact_contexts, ensure_ascii=False)},
    ]
    if drawing_texts:
        parts.append({"text": "TEXT / BOM / ATTRIBUTE TRONG VÙNG:\n" + json.dumps(drawing_texts, ensure_ascii=False)})
    if dependency_brief:
        parts.append({"text": "BẢN ĐỒ BỘ PHẬN MỤC TIÊU & CÁC CHI TIẾT LIÊN QUAN BẮT BUỘC ĐỒNG BỘ:\n" + dependency_brief})
    if topological_graph_summary:
        parts.append(
            {
                "text": "ĐỒ THỊ RÀNG BUỘC HÌNH HỌC TOPOLOGY ([#C_k] CỤM CHI TIẾT <-> [D_j] KÍCH THƯỚC):\n"
                + json.dumps(topological_graph_summary, ensure_ascii=False)[:18000]
            }
        )

    # Tự động lọc danh sách [D_j] có số đo khớp với các số xuất hiện trong yêu cầu người dùng
    # để AI không bỏ sót bất kỳ kích thước nhỏ/dày/cao nào trên bản vẽ nhiều chi tiết
    prompt_nums = []
    for tok in re.findall(r"\d+(?:[.,]\d+)?", user_prompt or ""):
        try:
            prompt_nums.append(float(tok.replace(",", ".")))
        except Exception:
            pass
    if prompt_nums:
        # Cân bằng số lượng gợi ý theo từng con số trong yêu cầu (tránh 1 số lấn át số khác trên bản vẽ lớn)
        per_num_hints: Dict[float, List[str]] = {round(pn, 2): [] for pn in prompt_nums}
        for cc in compact_contexts:
            for dt, dm in (cc.get("dimensions") or {}).items():
                meas = dm.get("measurement")
                if meas is None:
                    continue
                for pn in prompt_nums:
                    key_pn = round(pn, 2)
                    if abs(float(meas) - pn) <= 0.6 and len(per_num_hints[key_pn]) < 15:
                        per_num_hints[key_pn].append(
                            f"[{dt}]={float(meas):g}mm (role={dm.get('semantic_role') or 'dim'}, handle={dm.get('handle')}, view={dm.get('view_tag')}, orient={dm.get('orientation')})"
                        )
        matched_dim_hints = []
        for hints_list in per_num_hints.values():
            matched_dim_hints.extend(hints_list)
        if matched_dim_hints:
            parts.append({"text": "DANH SÁCH KÍCH THƯỚC KHỚP SỐ ĐO TRONG YÊU CẦU (kiểm tra đủ mọi thông số cần đổi):\n" + "\n".join(matched_dim_hints[:80])})

    for idx, (png_path, ctx) in enumerate(tagged_images_with_context, 1):
        b64 = base64.b64encode(Path(png_path).read_bytes()).decode("utf-8")
        parts.append({"text": f"Ảnh {idx} ({ctx.get('region_id', f'REG_{idx}')} - {ctx.get('region_title', '')}) đã gắn thẻ [V_i], [D_j]:"})
        parts.append({"inlineData": {"mimeType": "image/png", "data": b64}})

    if active_provider in ("ollama", "openai", "native"):
        from pydantic import BaseModel, Field
        from backend.services.ai_provider import generate_plan as _provider_generate_plan

        class _ZeroShotDimEditSchema(BaseModel):
            view_tag: str = ""
            target_dim_handle: str
            new_value: float
            symmetric: bool = False
            keep_fixed_side: str = "left"
            cut_fraction: float = 0.65
            scope_entity_handles: List[str] = Field(default_factory=list)
            reason: str = ""

        class _ZeroShotTextEditSchema(BaseModel):
            handle: str
            old_text: str = ""
            new_text: str

        class _ZeroShotAssemblyComponentSchema(BaseModel):
            component_name: str = ""
            view_tags: List[str] = Field(default_factory=list)
            relation_to_request: str = "target"
            contact_or_mating_with: str = ""
            reason: str = ""

        class _ZeroShotChainConflictSchema(BaseModel):
            view_tag: str = ""
            protected_value: float = 0.0
            requested_sum: float = 0.0
            reason: str = ""

        class _ZeroShotPlanSchema(BaseModel):
            product_name: str = ""
            envelope_behavior: str = "propagate_to_related_parts"
            assembly_components: List[_ZeroShotAssemblyComponentSchema] = Field(default_factory=list)
            chain_conflicts: List[_ZeroShotChainConflictSchema] = Field(default_factory=list)
            reasoning_summary: str = ""
            universal_dimension_edits: List[_ZeroShotDimEditSchema] = Field(default_factory=list)
            text_updates: List[_ZeroShotTextEditSchema] = Field(default_factory=list)

        res_obj = _provider_generate_plan(ZERO_SHOT_MULTI_VIEW_SYSTEM_PROMPT, parts[1:], _ZeroShotPlanSchema)
        plan_dict = res_obj.model_dump()
        plan_dict["_model_used"] = f"{active_provider}:{configured_model or 'local'}"
        return plan_dict

    gemini_user_parts = list(parts[1:]) + [
        {
            "text": (
                "NHẮC LẠI ĐỊNH DẠNG BẮT BUỘC: Phải trả về JSON gồm đầy đủ 7 khóa: "
                "\"product_name\", \"envelope_behavior\", \"assembly_components\", \"chain_conflicts\", "
                "\"reasoning_summary\" (Tiếng Việt), \"universal_dimension_edits\", \"text_updates\"."
            )
        }
    ]
    body = {
        "systemInstruction": {"parts": [{"text": ZERO_SHOT_MULTI_VIEW_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": gemini_user_parts}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }

    last_err: Optional[Exception] = None
    for cur_model in models_to_try:
        try:
            from backend.services.gemini_http import post_generate
            resp = post_generate(cur_model, key, body, timeout=120.0, attempts=4)
            if resp.status_code in (404, 429, 500, 502, 503) and cur_model != models_to_try[-1]:
                time.sleep(1.0)
                continue
            resp.raise_for_status()
            payload = resp.json()
            cands = payload.get("candidates") or []
            raw_parts = cands[0].get("content", {}).get("parts", []) if cands else []
            text_out = "".join(str(p.get("text", "")) for p in raw_parts if isinstance(p, dict) and not p.get("thought"))
            if text_out.strip():
                plan = _extract_json_block(text_out)
                plan["_model_used"] = cur_model
                return plan
        except Exception as ex:
            last_err = ex
            continue

    raise RuntimeError(f"Gemini Zero-Shot Multi-View thất bại: {last_err}")


def _resolve_anchor_mode_and_point(
    raw_edit: Dict[str, Any],
    dim_info: Dict[str, Any],
    view_info: Dict[str, Any],
    symmetric: bool,
) -> Tuple[str, Optional[List[float]]]:
    if symmetric:
        return "center", list(raw_edit["anchor_point"]) if raw_edit.get("anchor_point") else None

    keep_side = str(raw_edit.get("keep_fixed_side") or "").strip().lower()
    ep1 = dim_info.get("ext_point_1") or []
    ep2 = dim_info.get("ext_point_2") or []
    orient = str(dim_info.get("orientation") or "")

    # Xác định hướng anchor_mode chuẩn theo tọa độ thực ep1 vs ep2
    anchor_mode = str(raw_edit.get("anchor_mode") or "xline1")
    if len(ep1) >= 2 and len(ep2) >= 2:
        is_horiz = orient.lower().startswith("horiz") or abs(ep2[0] - ep1[0]) >= abs(ep2[1] - ep1[1])
        if not keep_side:
            # Mặc định giữ phía trái (cho kích thước ngang) hoặc phía dưới (cho kích thước dọc) nếu không chỉ định
            keep_side = "left" if is_horiz else "bottom"
        if keep_side == "left":
            anchor_mode = "xline1" if ep1[0] <= ep2[0] else "xline2"
        elif keep_side == "right":
            anchor_mode = "xline1" if ep1[0] >= ep2[0] else "xline2"
        elif keep_side == "bottom":
            anchor_mode = "xline1" if ep1[1] <= ep2[1] else "xline2"
        elif keep_side == "top":
            anchor_mode = "xline1" if ep1[1] >= ep2[1] else "xline2"

    if raw_edit.get("anchor_point"):
        return anchor_mode, list(raw_edit["anchor_point"])

    # Đặt mặt cắt cắt ngang trực tiếp giữa hai chân đường gióng [ep1, ep2] của chính Dimension mục tiêu
    # (tránh đặt theo view_box tổng khi 1 view chứa nhiều cụm hình chiếu)
    if len(ep1) >= 2 and len(ep2) >= 2:
        frac = float(raw_edit.get("cut_fraction") or 0.65)
        frac = max(0.20, min(0.85, frac))
        if keep_side in ("left", "bottom"):
            if (keep_side == "left" and ep1[0] <= ep2[0]) or (keep_side == "bottom" and ep1[1] <= ep2[1]):
                return anchor_mode, [round(ep1[0] + (ep2[0] - ep1[0]) * frac, 2), round(ep1[1] + (ep2[1] - ep1[1]) * frac, 2)]
            return anchor_mode, [round(ep2[0] + (ep1[0] - ep2[0]) * frac, 2), round(ep2[1] + (ep1[1] - ep2[1]) * frac, 2)]
        if keep_side in ("right", "top"):
            if (keep_side == "right" and ep1[0] >= ep2[0]) or (keep_side == "top" and ep1[1] >= ep2[1]):
                return anchor_mode, [round(ep1[0] + (ep2[0] - ep1[0]) * frac, 2), round(ep1[1] + (ep2[1] - ep1[1]) * frac, 2)]
            return anchor_mode, [round(ep2[0] + (ep1[0] - ep2[0]) * frac, 2), round(ep2[1] + (ep1[1] - ep2[1]) * frac, 2)]

    vb = view_info.get("bounding_box") or {}
    vmin = vb.get("min") or []
    vmax = vb.get("max") or []
    if len(vmin) >= 2 and len(vmax) >= 2:
        frac = float(raw_edit.get("cut_fraction") or 0.65)
        frac = max(0.15, min(0.90, frac))
        cx = (vmin[0] + vmax[0]) * 0.5
        cy = (vmin[1] + vmax[1]) * 0.5
        if keep_side == "left":
            return anchor_mode, [round(vmin[0] + (vmax[0] - vmin[0]) * frac, 2), round(cy, 2)]
        if keep_side == "right":
            return anchor_mode, [round(vmax[0] - (vmax[0] - vmin[0]) * frac, 2), round(cy, 2)]
        if keep_side == "bottom":
            return anchor_mode, [round(cx, 2), round(vmin[1] + (vmax[1] - vmin[1]) * frac, 2)]
        if keep_side == "top":
            return anchor_mode, [round(cx, 2), round(vmax[1] - (vmax[1] - vmin[1]) * frac, 2)]

    return anchor_mode, None


def normalize_plan_for_database_engine(
    ai_plan: Dict[str, Any],
    combined_tag_lookup: Dict[str, Any],
    all_region_dim_handles: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Chuẩn hóa kế hoạch từ Gemini sang EditBatchRequest tương thích 100% DatabaseEditEngine.cs."""
    views_map = combined_tag_lookup.get("views", {})
    dims_map = combined_tag_lookup.get("dimensions", {})
    handle_to_dim = {str(v.get("handle", "")).upper(): v for v in dims_map.values() if v.get("handle")}
    dimension_handle_set = set(handle_to_dim) | {str(h).upper() for h in (all_region_dim_handles or [])}
    view_id_to_tag = {str(vd.get("view_id")): vt for vt, vd in views_map.items() if vd.get("view_id")}
    handle_to_view_tag = {}
    for vt, vd in views_map.items():
        for h in vd.get("scope_entity_handles", []):
            handle_to_view_tag[str(h).upper()] = vt

    def _dim_axis_key(dim_info: Dict[str, Any], raw_edit: Dict[str, Any]) -> str:
        orient = str(dim_info.get("orientation") or "").lower()
        if "rad" in orient or "diam" in orient:
            return "R"
        ep1 = dim_info.get("ext_point_1") or []
        ep2 = dim_info.get("ext_point_2") or []
        if len(ep1) >= 2 and len(ep2) >= 2:
            return "H" if abs(ep2[0] - ep1[0]) >= abs(ep2[1] - ep1[1]) else "V"
        if orient.startswith("vert"):
            return "V"
        if orient.startswith("horiz"):
            return "H"
        ks = str(raw_edit.get("keep_fixed_side") or "").lower()
        return "V" if ks in ("top", "bottom") else "H"

    seen_view_dims = set()
    seen_dim_targets = set()
    seen_view_axes = set()
    normalized_edits: List[Dict[str, Any]] = []
    edited_view_records: List[Tuple[str, str, Dict[str, Any], Dict[str, Any]]] = []

    active_vtags: set[str] = set()
    indep_vtags: set[str] = set()
    for comp in ai_plan.get("assembly_components", []) or []:
        rel = str(comp.get("relation_to_request") or "").strip().lower()
        tags = {str(t).strip().upper() for t in (comp.get("view_tags") or []) if str(t).strip()}
        if rel in ("target", "coupled_mating"):
            active_vtags.update(tags)
        elif rel == "independent_unchanged":
            indep_vtags.update(tags)
    blocked_vtags = indep_vtags - active_vtags

    for raw_edit in ai_plan.get("universal_dimension_edits", []) or []:
        dim_h = str(raw_edit.get("target_dim_handle") or "").strip()
        if not dim_h:
            continue
        dim_info = handle_to_dim.get(dim_h.upper(), {})
        v_tag = raw_edit.get("view_tag") or dim_info.get("view_tag") or handle_to_view_tag.get(dim_h.upper(), "")
        if v_tag and str(v_tag).upper() in blocked_vtags:
            continue
        axis_key = _dim_axis_key(dim_info, raw_edit)

        new_val = raw_edit.get("new_measurement", raw_edit.get("new_value"))
        if new_val is None:
            continue
        dim_target_key = (dim_h.upper(), round(float(new_val), 3))
        if dim_target_key in seen_dim_targets:
            continue

        # Chống sửa trùng lặp cùng MỘT Dimension trên cùng view, nhưng cho phép sửa nhiều chiều (Dài + Dày + Cao) hoặc dim nằm chung 2 cụm
        if v_tag and (v_tag, dim_h.upper()) in seen_view_dims:
            continue

        view_info = views_map.get(v_tag, {}) if v_tag else {}
        scope_handles = list(raw_edit.get("scope_entity_handles") or [])
        if view_info:
            full_view_handles = view_info.get("scope_entity_handles", [])
            if len(scope_handles) < len(full_view_handles):
                scope_handles = list(full_view_handles)

        # Nếu đường Dim bắc qua nhiều cụm hình học rời nhau trong cùng hình chiếu (vd khung chữ H gồm cột trái + cột phải),
        # tự động gom thêm scope của các view lân cận chạm đầu chân đường gióng ep1/ep2
        ep1 = dim_info.get("ext_point_1") or []
        ep2 = dim_info.get("ext_point_2") or []
        if len(ep1) >= 2 and len(ep2) >= 2:
            merged_scope = set(scope_handles)
            for _, cand_v in views_map.items():
                cbb = cand_v.get("bounding_box") or {}
                cmn, cmx = cbb.get("min") or [], cbb.get("max") or []
                if len(cmn) < 2 or len(cmx) < 2:
                    continue
                touches_ep1 = cmn[0] - 35 <= ep1[0] <= cmx[0] + 35 and cmn[1] - 35 <= ep1[1] <= cmx[1] + 35
                touches_ep2 = cmn[0] - 35 <= ep2[0] <= cmx[0] + 35 and cmn[1] - 35 <= ep2[1] <= cmx[1] + 35
                if touches_ep1 or touches_ep2:
                    merged_scope.update(cand_v.get("scope_entity_handles", []))
            scope_handles = sorted(merged_scope)

        symmetric = bool(raw_edit.get("symmetric", False))
        anchor_mode, anchor_pt = _resolve_anchor_mode_and_point(raw_edit, dim_info, view_info, symmetric)

        seen_dim_targets.add(dim_target_key)
        if v_tag:
            seen_view_dims.add((v_tag, dim_h.upper()))
            seen_view_axes.add((v_tag, axis_key))

        edit_item: Dict[str, Any] = {
            "target_dim_handle": dim_h,
            "new_measurement": float(new_val),
            "symmetric": symmetric,
            "anchor_mode": anchor_mode,
            "scope_entity_handles": scope_handles,
            "cut_zone_tolerance": float(raw_edit.get("cut_zone_tolerance", 2.0)),
        }
        if raw_edit.get("target_ring_thickness") is not None:
            edit_item["target_ring_thickness"] = float(raw_edit["target_ring_thickness"])
        if anchor_pt:
            edit_item["anchor_point"] = anchor_pt
        normalized_edits.append(edit_item)
        if v_tag:
            edited_view_records.append((v_tag, axis_key, edit_item, raw_edit))

    # Tự động lan truyền sang các hình chiếu 2D thẳng hàng trong cùng OrthographicGroup có cùng bề rộng/chiều cao nhưng chưa ghi số tổng
    for v_tag, axis_key, edit_item, raw_edit in edited_view_records:
        v_info = views_map.get(v_tag, {})
        v_id = v_info.get("view_id")
        v_bb = v_info.get("bounding_box") or {}
        vmin, vmax = v_bb.get("min") or [], v_bb.get("max") or []
        if not v_id or len(vmin) < 2 or len(vmax) < 2:
            continue
        ref_w = vmax[0] - vmin[0]
        ref_h = vmax[1] - vmin[1]
        dim_info = handle_to_dim.get(edit_item["target_dim_handle"].upper(), {})
        is_horiz = axis_key == "H"

        for grp in combined_tag_lookup.get("orthographic_groups", []):
            axis = grp.get("alignment_axis", "")
            grp_ids = grp.get("view_ids", [])
            if v_id not in grp_ids:
                continue
            if is_horiz and axis != "VerticalStack":
                continue
            if not is_horiz and axis != "HorizontalRow":
                continue
            for sib_id in grp_ids:
                sib_tag = view_id_to_tag.get(sib_id)
                if not sib_tag or (sib_tag, axis_key) in seen_view_axes:
                    continue
                sib_info = views_map.get(sib_tag, {})
                # Bỏ qua hình chiếu 3D trục đo (không có dim nào)
                if not sib_info.get("dim_tags"):
                    continue
                sbb = sib_info.get("bounding_box") or {}
                smin, smax = sbb.get("min") or [], sbb.get("max") or []
                if len(smin) < 2 or len(smax) < 2:
                    continue
                sib_w = smax[0] - smin[0]
                sib_h = smax[1] - smin[1]
                span_match = abs(sib_w - ref_w) <= 10.0 if is_horiz else abs(sib_h - ref_h) <= 10.0
                if not span_match:
                    continue
                seen_view_axes.add((sib_tag, axis_key))
                _, sib_anchor = _resolve_anchor_mode_and_point(raw_edit, dim_info, sib_info, edit_item["symmetric"])
                sib_item: Dict[str, Any] = {
                    "target_dim_handle": edit_item["target_dim_handle"],
                    "new_measurement": edit_item["new_measurement"],
                    "symmetric": edit_item["symmetric"],
                    "anchor_mode": edit_item["anchor_mode"],
                    "scope_entity_handles": list(sib_info.get("scope_entity_handles", [])),
                    "cut_zone_tolerance": edit_item["cut_zone_tolerance"],
                }
                if sib_anchor:
                    sib_item["anchor_point"] = sib_anchor
                normalized_edits.append(sib_item)

    return {
        "universal_dimension_edits": normalized_edits,
        "stretches": [],
        "text_updates": [
            {
                "handle": str(tu.get("handle") or ""),
                "old_text": str(tu.get("old_text") or ""),
                "new_text": str(tu.get("new_text") or ""),
            }
            for tu in (ai_plan.get("text_updates") or [])
            if tu.get("handle") and tu.get("new_text") is not None
            # Số ghi của DIMENSION luôn đi theo hình học thật (AutoCAD tự tính lại); AI không được ép chữ lên kích
            # thước, nếu không kích thước không đổi hình học vẫn bị ghi số mới (vd mọi số 9 thành "10.0").
            and str(tu.get("handle") or "").upper() not in dimension_handle_set
        ],
        "dimension_handles_to_refresh": list(all_region_dim_handles or [d["handle"] for d in dims_map.values() if d.get("handle")]),
        "dimension_verifications": [],
        "revision_clouds": [],
        "highlight_modified": True,
        "auto_mark_revision": True,
        "recompute_all_dimensions": False,
        "preserve_dimension_geometry": False,
    }
