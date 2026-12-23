"""Chỗ cần sửa không ghi số: đo nét vẽ, chọn chỗ, kiểm lại bằng chính nét vẽ. Bản vẽ dựng tại chỗ, không dùng file của ai."""
import math

import ezdxf

from backend.services import autonomous_dwg_pipeline as ap
from backend.services import geometry_measure_service as gm


def _sheet(name, box):
    return {"id": name, "name": name, "kind": "sheet", "layout": "Model", "bbox": list(box)}


def _rect(msp, x0, y0, x1, y1):
    p = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return [msp.add_line(a, b) for a, b in zip(p, p[1:] + p[:1])]


def _disc(msp, cx, cy, r, n=72):
    pts = [(cx + r * math.cos(2 * math.pi * i / n), cy + r * math.sin(2 * math.pi * i / n)) for i in range(n)]
    return msp.add_lwpolyline(pts + pts[:1])


def _dim(msp, p1, p2, base, angle=0):
    d = msp.add_linear_dim(base=base, p1=p1, p2=p2, angle=angle)
    d.render()
    return str(d.dimension.dxf.handle).upper()


def _spec(axis, p1, p2, body, edges, sheet="A", **more):
    return dict({"kind": "linear", "axis": axis, "p1": list(p1), "p2": list(p2), "value": abs(p2[axis] - p1[axis]), "lfac": 1.0,
                 "sheet": sheet, "at": [0, 0, 1, 1] if sheet == "A" else [2, 2, 3, 3], "body": list(body), "edges": list(edges)}, **more)


def test_width_without_any_number_is_found():
    doc = ezdxf.new("R2018")
    _rect(doc.modelspace(), 100, 100, 220, 140)
    got = gm.measure_request(doc, [_sheet("Tấm", (0, 0, 400, 300))], "đổi chiều dài từ 120 thành 130")["features"]
    assert len(got) == 1 and got[0]["axis"] == 0
    assert sorted((round(got[0]["p1"][0]), round(got[0]["p2"][0]))) == [100, 220]


def test_number_already_shown_is_not_measured():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    _rect(msp, 100, 100, 220, 140)
    _dim(msp, (100, 100), (220, 100), (160, 80))
    assert not gm.measure_request(doc, [_sheet("Tấm", (0, 0, 400, 300))], "đổi 120 thành 130")["features"]


def test_rounded_number_finds_the_drawn_length():
    doc = ezdxf.new("R2018")
    _rect(doc.modelspace(), 100, 100, 200.2, 140)
    assert len(gm.measure_request(doc, [_sheet("Tấm", (0, 0, 400, 300))], "đổi 100 thành 103")["features"]) == 1


def test_edges_far_apart_sideways_are_not_a_distance():
    doc = ezdxf.new("R2018")
    _rect(doc.modelspace(), 100, 100, 110, 110)
    _rect(doc.modelspace(), 169, 3000, 183, 3012)
    assert not gm.measure_request(doc, [_sheet("Tờ", (0, 0, 400, 4000))], "đổi 69 thành 74")["features"]


def test_linework_is_measured_again_after_the_edit():
    before, after = ezdxf.new("R2018"), ezdxf.new("R2018")
    _rect(before.modelspace(), 0, 0, 100, 40)
    _rect(after.modelspace(), 0, 0, 110, 40)
    s = _spec(0, (0, 0), (100, 0), (0, 0, 100, 40), (0, 100))
    assert gm.measure_after(before, before, dict(s, want=110)) == 100
    assert gm.measure_after(before, after, dict(s, want=110)) == 110


def _stepped(shift_top, shift_low):
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for y0, y1, s in ((20, 40, shift_top), (0, 20, shift_low)):
        for k in range(2):
            y = y0 + (y1 - y0) * k
            msp.add_line((0, y), (50 + s, y))
            msp.add_line((50 + s, y), (100, y))
        msp.add_line((50 + s, y0), (50 + s, y1))
    _disc(msp, 50 - 20, 20, 20, 72)  # đĩa có đỉnh ngang đúng mép 50: không được tính là nét của mép
    return doc


def test_shoulder_moved_on_one_half_only_is_reported():
    s = _spec(0, (0, 0), (50, 0), (0, 0, 100, 40), (0, 50, 100))
    assert not gm.half_moved(_stepped(0, 0), _stepped(5, 5), s)
    assert not gm.half_moved(_stepped(0, 0), _stepped(1.75 + 1e-9, 1.75 - 1e-9), s)  # làm tròn hai phía của 1.75
    assert gm.half_moved(_stepped(0, 0), _stepped(5, 0), s)


def test_same_span_on_two_sheets_keeps_two_edits():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    a, b = _rect(msp, 0, 0, 50, 10), _rect(msp, 1000, 0, 1050, 10)
    h1, h2 = _dim(msp, (0, 0), (0, 10), (-10, 5), 90), _dim(msp, (1000, 0), (1000, 10), (990, 5), 90)
    specs = {h1: _spec(1, (0, 0), (0, 10), (0, 0, 50, 10), (0, 10)), h2: _spec(1, (1000, 0), (1000, 10), (1000, 0, 1050, 10), (0, 10), "B")}
    batch = {"universal_dimension_edits": [
        {"target_dim_handle": h, "new_measurement": 12.0, "anchor_mode": "center", "scope_entity_handles": [str(e.dxf.handle).upper() for e in es]}
        for h, es in ((h1, a), (h2, b))]}
    assert ap._merge_same_measured_span(doc, batch, specs) == 0
    batch["universal_dimension_edits"][1]["scope_entity_handles"].append(str(a[0].dxf.handle).upper())
    assert ap._merge_same_measured_span(doc, batch, specs) == 1 and len(batch["universal_dimension_edits"]) == 1


def test_faceted_circle_is_resized_by_one_edit_only():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    disc = str(_disc(msp, 0, 0, 25).dxf.handle).upper()
    h1, h2 = _dim(msp, (-25, 0), (25, 0), (0, 40)), _dim(msp, (0, -25), (0, 25), (-40, 0), 90)
    body = (-25, -25, 25, 25)
    specs = {h1: _spec(0, (-25, 0), (25, 0), body, (-25, 25)), h2: _spec(1, (0, -25), (0, 25), body, (-25, 25))}
    batch = {"universal_dimension_edits": [{"target_dim_handle": h, "new_measurement": 52.0, "scope_entity_handles": [disc]} for h in (h1, h2)]}
    assert ap._circle_in_one_edit(doc, batch, specs) == 1
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == [h1]


def test_step_edit_lets_the_neighbour_absorb_the_change():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    for x0, x1, r in ((0, 40, 10), (40, 160, 15)):
        _rect(msp, x0, -r, x1, r)
    h = _dim(msp, (0, 0), (40, 0), (20, 40))
    spec = _spec(0, (0, 0), (40, 0), (0, -15, 160, 15), (0, 40, 160))
    batch = {"universal_dimension_edits": [{"target_dim_handle": h, "new_measurement": 44.0, "anchor_mode": "center", "scope_entity_handles": []}]}
    assert ap._keep_total_of_measured_steps(doc, batch, {h: spec}) == 1
    u = batch["universal_dimension_edits"][0]
    assert u["anchor_mode"] != "center" and 40 < u["moving_side_limit_axis"] < 160
    assert len(u["scope_entity_handles"]) == 8


def test_isometric_moves_leave_measured_views_alone():
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    mine, other = msp.add_line((1, 1), (5, 1)), msp.add_line((500, 500), (505, 503))
    ids = [str(e.dxf.handle).upper() for e in (mine, other)]
    batch = {"isometric_stretches": [{"target_handles": list(ids), "dim_handle": None}, {"target_handles": [], "dim_handle": "AA"}]}
    ap._keep_iso_moves_off_measured(doc, batch, {"AA": _spec(0, (0, 0), (10, 0), (0, 0, 10, 10), (0, 10))})
    assert batch["isometric_stretches"] == [{"target_handles": [ids[1]], "dim_handle": None}]