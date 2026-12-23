"""Luật chung rút ra từ các bản vẽ chưa từng gặp: nhận vùng vẽ không khung, nhóm tờ gạch bỏ, hình phối cảnh đặt sát, rãnh vẽ
nét rời, kích thước lồng nhau, hình chiếu tràn khung, nét hở sau khi sửa."""
import ezdxf

from backend.services import autonomous_dwg_pipeline as ap
from backend.services.revision_review_service import _torn_joints
from cad.sheets import _slashed_sheet_groups, _split_box_by_dividers, discover_sheets


def _frame(msp, x0, y0, x1, y1):
    return msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True)


def _dim(msp, p1, p2, base, angle=0):
    d = msp.add_linear_dim(base=base, p1=p1, p2=p2, angle=angle)
    d.render()
    return d.dimension.dxf.handle


def _slot(msp, cx, y0, y1, r=5.0):
    """Rãnh đứng hai đầu tròn vẽ bằng hai cung và hai đoạn thẳng rời."""
    return [msp.add_arc((cx, y1), r, 0, 180), msp.add_arc((cx, y0), r, 180, 360),
            msp.add_line((cx - r, y0), (cx - r, y1)), msp.add_line((cx + r, y0), (cx + r, y1))]


# --- nhận dạng vùng vẽ ---

def test_product_edge_is_not_a_sheet_divider():
    box = [0, 0, 1000, 2000]
    edge = [(400, 100, 400, 1900)]
    assert len(_split_box_by_dividers(box, edge)) == 2
    assert _split_box_by_dividers(box, edge, geo_boxes=[[395, 500, 700, 500]]) == [box]
    # viền giấy chạy suốt cả vùng không tính là hình vẽ cắt qua
    assert len(_split_box_by_dividers(box, edge, geo_boxes=[[0, 0, 1000, 2000]])) == 2
    # cạnh trên của một hình chữ nhật: nét hai bên chỉ đi về một phía
    outline = [(0, 900, 1000, 900), (0, 900, 0, 0), (1000, 900, 1000, 0)]
    assert _split_box_by_dividers(box, outline, geo_boxes=[[0, 0, 0, 900]]) == [box]


def test_long_centre_line_does_not_discard_frameless_view(tmp_path):
    doc = ezdxf.new()
    msp = doc.modelspace()
    for a, b in (((0, 0), (1000, 0)), ((1000, 0), (1000, 180)), ((1000, 180), (0, 180)), ((0, 180), (0, 0)),
                 ((0, 90), (1000, 90))):
        msp.add_line(a, b)
    msp.add_circle((200, 45), 10)
    msp.add_circle((800, 45), 10)
    _dim(msp, (0, 180), (1000, 180), (0, 220))
    p = tmp_path / "bar.dxf"
    doc.saveas(p)
    boxes = [s["bbox"] for s in discover_sheets(str(p))]
    assert any(b[0] <= 1 and b[2] >= 999 and b[1] <= 1 and b[3] >= 179 for b in boxes)


def test_one_slash_over_a_wrapped_group_discards_all_its_sheets(monkeypatch):
    from cad import block_frames
    monkeypatch.setattr(block_frames, "placed_frames",
                        lambda doc, space: [{"bbox": [50 + i * 980, 50, 950 + i * 980, 950]} for i in range(3)])
    doc = ezdxf.new()
    msp = doc.modelspace()
    _frame(msp, 0, 0, 3000, 1000)
    before = _slashed_sheet_groups(doc)
    msp.add_line((0, 0), (3000, 1000))
    after = _slashed_sheet_groups(doc)
    assert not before
    assert len(after) == 1


# --- phạm vi sửa ---

def test_outer_edge_of_frameless_part_stays_in_scope():
    assert ap._is_frameless_sheet({"read_status": "auto_partitioned"})
    assert ap._is_frameless_sheet({"read_status": "layout_extent"})
    assert not ap._is_frameless_sheet({"id": "3A", "read_status": "auto_frame"})
    rec = {"bbox": (0, 0, 900, 600), "sheet": {"read_status": "auto_partitioned"}}
    assert ap._sheet_title_cutoff_y(rec) < 0


def test_isometric_cluster_beside_flat_view_is_left_out():
    doc = ezdxf.new()
    msp = doc.modelspace()
    flat = [msp.add_line(a, b) for a, b in (((0, 0), (300, 0)), ((300, 0), (300, 40)), ((300, 40), (0, 40)), ((0, 40), (0, 0)),
                                            ((100, 0), (100, 40)), ((200, 0), (200, 40)))]
    iso = []
    for k in range(5):
        iso.append(msp.add_line((400 + 20 * k, 100 + 12 * k), (500 + 20 * k, 158 + 12 * k)))
        iso.append(msp.add_line((400 + 20 * k, 100 + 12 * k), (330 + 20 * k, 140 + 12 * k)))
    h = _dim(msp, (0, 40), (300, 40), (0, 70))
    scope = [e.dxf.handle for e in flat + iso]
    assert set(ap._drop_isometric_clusters(doc, h, scope)) == {e.dxf.handle for e in flat}


def test_border_of_next_sheet_is_not_stretched():
    doc = ezdxf.new()
    msp = doc.modelspace()
    part = msp.add_line((100, 100), (100, 700))
    border = msp.add_line((500, 0), (500, 800))
    msp.add_line((500, 800), (1500, 800))
    rec = {"bbox": (0, 0, 500, 800), "sheet": {"read_status": "auto_partitioned"}}
    scope = [part.dxf.handle, border.dxf.handle]
    assert ap._drop_neighbour_frame_lines(doc, rec, scope) == [part.dxf.handle]
    rec["sheet"] = {"read_status": "auto_frame"}
    assert ap._drop_neighbour_frame_lines(doc, rec, scope) == scope


# --- lỗ và rãnh ---

def test_slot_drawn_from_loose_curves_is_one_feature():
    doc = ezdxf.new()
    msp = doc.modelspace()
    a = _slot(msp, 0, 0, 30)
    _slot(msp, 0, 80, 110)
    slots = ap._loose_slots(msp, 60.0)
    assert len(slots) == 2
    assert any(set(s["hs"]) == {e.dxf.handle for e in a} for s in slots)
    pitch = _dim(msp, (0, 30), (0, 110), (-40, 0), 90)
    length = _dim(msp, (0, 0), (0, 30), (-60, 0), 90)
    assert ap._pitch_on_hole_centers(doc, pitch)
    assert not ap._pitch_on_hole_centers(doc, length)


def _moves(doc, handle, new, request):
    batch = {"universal_dimension_edits": [{"target_dim_handle": handle, "new_measurement": new, "anchor_mode": "xline1",
                                            "scope_entity_handles": []}],
             "dimension_verifications": [{"handle": "FFFF", "before_measurement": 60.0, "expected_measurement": 62.0}]}
    ap._plan_feature_position_moves(doc, doc.modelspace(), batch, [], {}, {}, {}, request)
    return batch


def test_slot_pitch_moves_whole_slot_and_drops_stale_checks():
    doc = ezdxf.new()
    msp = doc.modelspace()
    _slot(msp, 0, 0, 30)
    _slot(msp, 0, 80, 110)
    h = _dim(msp, (0, 30), (0, 110), (-40, 0), 90)
    batch = _moves(doc, h, 85.0, "đổi 80 thành 85")
    assert batch["universal_dimension_edits"] == []
    moved = {x for op in batch["isometric_stretches"] for x in op.get("target_handles") or []}
    slots = ap._loose_slots(msp, 60.0)
    assert any(set(s["hs"]) == moved for s in slots)
    checks = {v["handle"]: v["expected_measurement"] for v in batch["dimension_verifications"]}
    assert checks == {h: 85.0}


def test_flat_polyline_is_not_a_hole():
    """Mép bích tròn nhìn ngang là đường gấp khúc nằm dẹt: chiều dài tới mép đó không phải vị trí lỗ."""
    doc = ezdxf.new()
    doc.layers.add("Hidden Edges")
    msp = doc.modelspace()
    msp.add_lwpolyline([(-20, 100), (-10, 100), (0, 100), (10, 100), (20, 100)], dxfattribs={"layer": "Hidden Edges"})
    msp.add_circle((300, 300), 4)
    h = _dim(msp, (0, 0), (0, 100), (-60, 0), 90)
    batch = _moves(doc, h, 110.0, "đổi 100 thành 110")
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == [h]


def test_nested_dimensions_are_edited_inner_first():
    doc = ezdxf.new()
    msp = doc.modelspace()
    outer = _dim(msp, (0, 0), (0, 97.5), (-40, 0), 90)
    inner = _dim(msp, (0, 0), (0, 69), (-20, 0), 90)
    scope = ["A1", "A2", "A3"]
    batch = {"universal_dimension_edits": [
        {"target_dim_handle": outer, "new_measurement": 102.5, "scope_entity_handles": scope},
        {"target_dim_handle": inner, "new_measurement": 74.0, "scope_entity_handles": scope}]}
    ap._order_nested_edits(doc, batch)
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == [inner, outer]


def test_view_drawn_outside_the_frame_gets_its_own_scope():
    doc = ezdxf.new()
    msp = doc.modelspace()
    inside = msp.add_line((50, 5), (80, 5))
    ring = msp.add_circle((50, -60), 20)
    mark = msp.add_line((30, -60), (70, -60))
    h = _dim(msp, (30, -60), (70, -60), (30, -100))
    recs = [{"bbox": (0, 0, 400, 300)}]
    d, scope = ap._stray_view_dim(doc, h, recs)
    assert d["orientation"] == "Horizontal" and abs(d["measurement"] - 40) < 1e-6
    assert set(scope) == {ring.dxf.handle, mark.dxf.handle}
    assert inside.dxf.handle not in scope
    assert ap._stray_view_dim(doc, _dim(msp, (50, 5), (80, 5), (50, 30)), recs) is None


# --- rà soát sau khi sửa ---

def test_review_reports_single_line_left_behind():
    before = {"A": [[0, 0], [100, 0]], "B": [[100, 0], [100, 50]], "C": [[100, 50], [0, 50]]}
    after = {"A": [[0, 0], [110, 0]], "B": [[100, 0], [100, 50]], "C": [[110, 50], [0, 50]]}
    assert [(g, d) for g, _, d in _torn_joints(before, after)] == [("B", 10.0)]


def test_review_ignores_neighbour_part_and_grown_table_line():
    # hai nét đứng yên vẫn khép kín: chi tiết khác nằm sát
    before = {"A": [[0, 0], [100, 0]], "P": [[100, 0], [200, 0]], "Q": [[100, 0], [100, 50]]}
    after = dict(before, A=[[0, 0], [90, 0]])
    assert _torn_joints(before, after) == []
    # nét vẽ lại ngược chiều, không dời
    before = {"A": [[0, 0], [6, 0]], "B": [[6, 0], [6, 90]], "C": [[0, 0], [0, 90]]}
    assert _torn_joints(before, dict(before, A=[[6, 0], [0, 0]])) == []
    # khung tờ nới rộng, đường kẻ nằm trên cạnh dưới của khung
    before = {"F": [[0, 80], [100, 80], [100, 0], [0, 0]], "K": [[60, 0], [100, 0]]}
    after = dict(before, F=[[0, 80], [120, 80], [120, 0], [0, 0]])
    assert _torn_joints(before, after) == []
    # đường đứng của bảng sửa đổi dài thêm qua chân dòng cũ
    before = {"V": [[0, 0], [0, 50]], "R": [[0, 0], [300, 0]]}
    after = {"V": [[0, -50], [0, 50]], "R": [[0, 0], [300, 0]], "MOI": [[0, -50], [300, -50]]}
    assert _torn_joints(before, after) == []

# --- độ dày, hình 3D, thanh uốn ---

def test_thread_and_knurl_lines_are_not_sheet_walls():
    doc = ezdxf.new()
    msp = doc.modelspace()
    ribs = [msp.add_line((i * 1.5, 0), (i * 1.5, 16)) for i in range(12)]
    lone = msp.add_line((3, 17), (19, 17))
    wall = [msp.add_line((200, y), (500, y)) for y in (0, 1.5)]
    skin = [(e, ap._dxf_entity_bbox(e, doc=doc)) for e in ribs + [lone] + wall]
    ops = [{"handle": e.dxf.handle, "_thick": []} for e in (ribs[5], wall[1])]
    assert [o["handle"] for o in ap._drop_repeating_pattern_skins(ops, skin, 1.5)] == [wall[1].dxf.handle]


def test_only_height_requests_may_stretch_legs_in_3d_view():
    assert ap._iso_leg_intent("đổi chiều cao từ 724 thành 700") is True
    assert ap._iso_leg_intent("đổi chiều rộng từ 471mm thành 500mm") is False
    assert ap._iso_leg_intent("đổi đường kính 1038 thành 850") is False
    assert ap._iso_leg_intent("đổi chiều dài từ 988 thành 800") is None


def test_front_and_back_leg_are_not_added_into_one_column():
    front = [(0, 2, 0, 200), (0, 2, 210, 420)]
    back = [(-10, -8, 350, 560), (-10, -8, 570, 770)]
    assert ap._iso_column_height(front + back, -5, 5, 0, 200) == 420


def test_bow_drawn_again_in_assembly_is_found():
    from backend.services.part_replica_planner import plan_bow_twins
    doc = ezdxf.new()
    msp = doc.modelspace()
    src = msp.add_arc((0, 0), 300, 203.2, 336.8)
    twin = msp.add_arc((2000, 50), 300, 203.2, 336.8)
    other = msp.add_arc((4000, 50), 257, 203.2, 336.8)
    p, q = src.start_point, src.end_point
    h = _dim(msp, (p.x, p.y), (q.x, q.y), (0, 100))
    batch = {"universal_dimension_edits": [{"target_dim_handle": h, "new_measurement": 570.0, "scope_entity_handles": [src.dxf.handle]}]}
    assert plan_bow_twins(doc, msp, batch) == 1
    assert batch["universal_dimension_edits"][0]["bow_twin_handles"] == [twin.dxf.handle]
    assert other.dxf.handle not in batch["universal_dimension_edits"][0]["bow_twin_handles"]


def test_crossed_out_sheet_is_left_alone():
    doc = ezdxf.new()
    msp = doc.modelspace()
    live = _dim(msp, (10, 10), (60, 10), (10, 30))
    dead = _dim(msp, (1010, 10), (1060, 10), (1010, 30))
    batch = {"universal_dimension_edits": [{"target_dim_handle": live}, {"target_dim_handle": dead}],
             "dimension_verifications": [{"handle": live}, {"handle": dead}]}
    assert ap._drop_edits_on_discarded_sheets(doc, batch, [(900, 0, 1200, 200)],
                                              [{"bbox": [0, 0, 200, 200]}, {"bbox": [905, 5, 1195, 195]}]) == 1
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == [live]
    assert [v["handle"] for v in batch["dimension_verifications"]] == [live]


def test_radial_ribs_of_a_knob_are_not_sheet_walls():
    import math
    doc = ezdxf.new()
    msp = doc.modelspace()
    ribs = [msp.add_line((30 * math.cos(math.radians(a)), 30 * math.sin(math.radians(a))),
                         (46 * math.cos(math.radians(a)), 46 * math.sin(math.radians(a)))) for a in range(0, 90, 2)]
    skin = [(e, ap._dxf_entity_bbox(e, doc=doc)) for e in ribs]
    assert ap._drop_repeating_pattern_skins([{"handle": ribs[20].dxf.handle, "_thick": []}], skin, 1.5) == []


def test_visible_outline_drawn_over_hidden_edge_is_stretched_too():
    doc = ezdxf.new()
    msp = doc.modelspace()
    hidden = msp.add_lwpolyline([(70, 0), (270, 0), (270, 40), (70, 40)], close=True)
    visible = msp.add_lwpolyline([(0, 0), (270, 0), (270, 40), (-1, 40)])
    taller = msp.add_line((270, 0), (270, 90))
    pocket = msp.add_lwpolyline([(0, 8), (13, 8), (13, 0), (1, 0)])
    h = _dim(msp, (270, 40), (270, 0), (300, 0), 90)
    batch = {"universal_dimension_edits": [{"target_dim_handle": h, "new_measurement": 44.0, "scope_entity_handles": [hidden.dxf.handle]}]}
    assert ap._adopt_coincident_outlines(doc, msp, batch) == 1
    scope = batch["universal_dimension_edits"][0]["scope_entity_handles"]
    assert visible.dxf.handle in scope and pocket.dxf.handle in scope and taller.dxf.handle not in scope


def test_same_measure_on_assembly_and_detail_sheet_is_one_feature():
    """Tờ lắp ráp và tờ chi tiết gọi cùng một số đo bằng tên hơi khác: một đặc trưng, đổi cùng nhau."""
    from backend.services.drawing_understanding_service import _join_same_feature

    def dim(h, view, part, feature, group):
        return {"handle": h, "view_id": view, "part": part, "feature": feature, "group": group, "kind": "linear", "keywords": [],
                "value": float(group.split("|")[1])}

    dims = [
        dim("A", "V1", "Mặt bàn", "Chiều dài tổng thể mặt bàn", "H|1200|0/1"),
        dim("B", "V15", "Mặt bàn", "Chiều dài tổng thể mặt bàn trên", "H|1200|0/1|c1"),
        dim("C", "V7", "Khung", "Chiều cao thanh giằng", "V|50|0/1"),
        dim("D", "V8", "Khung", "Chiều cao thanh giằng ngang", "V|50|0/1|c1"),
        dim("E", "V9", "Đế", "Độ dày tấm đế", "V|9|0/2"),
        dim("G", "V9", "Đế", "Độ dày tấm đỉnh", "V|9|1/2"),
        dim("F", "V10", "Đế", "Độ dày tấm đế", "V|9|0/2|c1"),
        dict(dim("H", "V11", "Đĩa", "Bán kính đĩa", "H|70|0/2"), value=700.0),
        dict(dim("I", "V12", "Đĩa", "Đường kính đĩa", "V|140|0/1"), value=700.0),
    ]
    _join_same_feature(dims)
    by = {d["handle"]: d for d in dims}
    assert by["A"]["group"] == by["B"]["group"] and "Chiều dài tổng thể mặt bàn trên" in by["A"]["keywords"]
    assert by["C"]["group"] != by["D"]["group"]
    assert by["E"]["group"] != by["F"]["group"]
    assert by["H"]["group"] == by["I"]["group"]  # khác tỉ lệ, khác phương, cùng một đường kính


def test_both_diameter_dims_of_a_faceted_circle_change_together():
    """Vòng tròn vẽ bằng nhiều đoạn thẳng: đổi số đo ngang thì số đo dọc của chính nó cũng đổi."""
    import math as _m

    from backend.services.autonomous_dwg_pipeline import _pair_round_shape_dims

    doc = ezdxf.new()
    msp = doc.modelspace()
    ring = msp.add_lwpolyline([(100 + 35 * _m.cos(i * _m.pi / 24), 50 + 35 * _m.sin(i * _m.pi / 24)) for i in range(48)], close=True)
    square = msp.add_lwpolyline([(265, 15), (335, 15), (335, 85), (265, 85)], close=True)
    h = msp.add_linear_dim(base=(100, 100), p1=(65, 90), p2=(135, 90)).dimension
    v = msp.add_linear_dim(base=(145, 50), p1=(136, 15), p2=(136, 85), angle=90).dimension
    far = msp.add_linear_dim(base=(345, 50), p1=(336, 15), p2=(336, 85), angle=90).dimension
    batch = {"universal_dimension_edits": [{"target_dim_handle": h.dxf.handle, "new_measurement": 72.0,
                                            "scope_entity_handles": [ring.dxf.handle, square.dxf.handle]}]}
    assert _pair_round_shape_dims(doc, msp, batch) == 1
    new = batch["universal_dimension_edits"][1]
    assert new["target_dim_handle"].upper() == v.dxf.handle.upper() and new["scope_entity_handles"] == [ring.dxf.handle]
    assert far.dxf.handle.upper() not in {u["target_dim_handle"].upper() for u in batch["universal_dimension_edits"]}


def test_neighbour_segment_is_shifted_not_lengthened():
    """Chuỗi 38 | 75, yêu cầu 38 → 40: lệnh 75 → 77 do AI tự thêm bị bỏ, hình của đoạn 75 chuyển sang lệnh chính."""
    doc = ezdxf.new()
    msp = doc.modelspace()
    a = msp.add_linear_dim(base=(0, 20), p1=(0, 0), p2=(38, 0)).dimension.dxf.handle
    b = msp.add_linear_dim(base=(0, 20), p1=(38, 0), p2=(113, 0)).dimension.dxf.handle
    total = msp.add_linear_dim(base=(0, 30), p1=(0, 0), p2=(113, 0)).dimension.dxf.handle

    def ue(h, new, scope):
        return {"target_dim_handle": h, "new_measurement": new, "anchor_mode": "xline1", "scope_entity_handles": scope}

    batch = {"universal_dimension_edits": [ue(b, 77.0, ["AA", "BB"]), ue(a, 40.0, ["BB"]), ue(total, 115.0, ["CC"])]}
    assert ap._merge_echo_neighbour_edits(doc, batch, "đổi 38 thành 40 ở đoạn đầu trục") == 1
    left = {u["target_dim_handle"]: u for u in batch["universal_dimension_edits"]}
    assert set(left) == {a, total} and set(left[a]["scope_entity_handles"]) == {"AA", "BB"}
