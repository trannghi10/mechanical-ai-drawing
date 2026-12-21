"""Nhận ra CÙNG một chi tiết vẽ lại ở chỗ không ghi số (xoay / lật / trong block / tỉ lệ khác) bằng hình dạng."""
import math

import ezdxf
import pytest

from backend.services.part_replica_planner import plan_part_replicas


PROFILE = [(0, 0), (120, 0), (120, 18), (95, 40), (25, 40), (0, 18)]  # biên dạng đặc trưng (nhiều chiều dài khác nhau)


def _draw_part(layout, ox=0.0, oy=0.0, rot=0.0, mirror=False, scale=1.0):
    c, s = math.cos(math.radians(rot)), math.sin(math.radians(rot))

    def tf(p):
        x, y = p[0] * scale, p[1] * scale
        if mirror:
            x = -x
        return (ox + c * x - s * y, oy + s * x + c * y)

    hs = []
    pts = [tf(p) for p in PROFILE]
    for a, b in zip(pts, pts[1:] + pts[:1]):
        hs.append(layout.add_line(a, b).dxf.handle)
    cc = tf((60, 20))
    hs.append(layout.add_circle(cc, 6 * scale).dxf.handle)
    hs.append(layout.add_line(tf((40, 20)), tf((80, 20))).dxf.handle)
    return hs


def _sheet(sid, name, x0, y0, x1, y1):
    return {"id": sid, "kind": "sheet", "name": name, "bbox": [x0, y0, x1, y1], "source_codes": [], "texts": []}


def _batch(src_handles):
    return {"universal_dimension_edits": [{"target_dim_handle": "FFFF", "new_measurement": 130.0,
                                           "scope_entity_handles": [h.upper() for h in src_handles]}]}


def test_finds_rotated_mirrored_block_and_scaled_copies():
    doc = ezdxf.new()
    msp = doc.modelspace()
    src = _draw_part(msp, 0, 0)
    _draw_part(msp, 400, 100, rot=90)                 # cùng tờ, xoay 90°
    _draw_part(msp, 1500, 0, mirror=True)             # tờ lắp ráp cùng tên, lật
    _draw_part(msp, 1500, 300, scale=0.5)             # tờ lắp ráp, tỉ lệ 1:2
    blk = doc.blocks.new("PART_A")
    _draw_part(blk, 0, 0)
    msp.add_blockref("PART_A", (1800, 600))           # trong block, ở tờ lắp ráp
    sheets = [_sheet("S1", "Gá đỡ (8.1.01234.001 · Tờ 01/02)", -100, -100, 900, 900),
              _sheet("S2", "Gá đỡ (8.1.01234.001 · Tờ 02/02)", 1000, -200, 2400, 1000)]
    ops = plan_part_replicas(doc, msp, _batch(src), [], sheets)
    owners = sorted(o["owner"] for o in ops)
    assert owners.count("*MODEL_SPACE") == 3
    assert "PART_A" in owners
    by_scale = sorted(o["scale"] for o in ops)
    assert by_scale[0] == pytest.approx(0.5)
    assert any(o["mirror"] for o in ops)
    for o in ops:
        assert len(o["pairs"]) == 8 and o["cover"] >= 0.99


def test_same_shape_on_other_part_sheet_is_not_a_copy():
    doc = ezdxf.new()
    msp = doc.modelspace()
    src = _draw_part(msp, 0, 0)
    _draw_part(msp, 1500, 0)  # hình giống hệt nhưng ở tờ của chi tiết khác (mã khác, tên khác)
    sheets = [_sheet("S1", "Gá đỡ (8.1.01234.001 · Tờ 01/01)", -100, -100, 900, 900),
              _sheet("S2", "Bas chặn (8.1.09999.002 · Tờ 01/01)", 1000, -200, 2400, 1000)]
    assert plan_part_replicas(doc, msp, _batch(src), [], sheets) == []


def test_plain_rectangle_is_not_distinctive():
    doc = ezdxf.new()
    msp = doc.modelspace()
    rect = [(0, 0), (100, 0), (100, 50), (0, 50)]
    src = [msp.add_line(a, b).dxf.handle for a, b in zip(rect, rect[1:] + rect[:1])]
    for a, b in zip(rect, rect[1:] + rect[:1]):
        msp.add_line((a[0] + 300, a[1]), (b[0] + 300, b[1]))
    sheets = [_sheet("S1", "Tấm (8.1.01234.001 · Tờ 01/01)", -100, -100, 900, 900)]
    assert plan_part_replicas(doc, msp, _batch(src), [], sheets) == []


def test_assembly_copy_gets_envelope_anchor():
    """Bản sao trong cụm lắp: đỉnh nằm trên khung bao cụm được đánh dấu giữ cố định (điểm rất lớn)."""
    doc = ezdxf.new()
    msp = doc.modelspace()
    src = _draw_part(msp, 0, 0)
    blk = doc.blocks.new("PART_A")
    _draw_part(blk, 0, 0)
    msp.add_blockref("PART_A", (1500, 400))
    # chi tiết khác của cụm lắp nằm dưới bản sao (bản sao là phần trên cùng của cụm)
    msp.add_lwpolyline([(1450, 0), (1690, 0), (1690, 400), (1450, 400)], close=True)
    sheets = [_sheet("S1", "Gá đỡ (8.1.01234.001 · Tờ 01/02)", -100, -100, 900, 900),
              _sheet("S2", "Gá đỡ (8.1.01234.001 · Tờ 02/02)", 1000, -200, 2400, 1000)]
    ops = plan_part_replicas(doc, msp, _batch(src), [], sheets)
    blk_ops = [o for o in ops if o["owner"] == "PART_A"]
    assert blk_ops and blk_ops[0].get("anchors")
    top = [a for a in blk_ops[0]["anchors"] if abs(a[1] - 40.0) < 1e-6]
    bottom = [a for a in blk_ops[0]["anchors"] if abs(a[1]) < 1e-6]
    assert top and all(a[2] >= 1e6 for a in top)
    assert bottom and all(a[2] < 1e6 for a in bottom)
