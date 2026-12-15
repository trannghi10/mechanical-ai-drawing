"""Lỗi thật gặp khi tự kiểm thử bộ auto_test_suite (Dauphine, HW-09)."""
import json
from pathlib import Path

import ezdxf

from graph.part_graph import impact_graph


def test_impact_graph_ignores_blank_and_unknown_part_codes():
    graph = {
        "nodes": [{"id": "A"}, {"id": "B"}],
        "edges": [{"source": "A", "target": "B", "kind": "contact", "evidence": []},
                  {"source": "B", "target": "GONE", "kind": "contact", "evidence": []}],
        "process_groups": [{"members": [{"part_code": "A"}, {"part_code": ""}]}],
        "policy": "",
    }
    out = impact_graph(graph, ["A"])
    assert sorted(n["id"] for n in out["nodes"]) == ["A", "B"]


def test_move_insert_accepts_2d_coordinates(tmp_path: Path):
    from cad.edit_engine import Operation, apply_patch
    from cad.edit_engine import digest

    doc = ezdxf.new()
    blk = doc.blocks.new("P")
    blk.add_line((0, 0), (1, 0))
    ins = doc.modelspace().add_blockref("P", (10, 5))
    doc.modelspace().add_blockref("P", (50, 5))  # block dùng chung, instance kia không sửa
    src = tmp_path / "src.dxf"
    doc.saveas(src)
    h = ins.dxf.handle
    op = Operation(**{"ref": h, "action": "move_insert", "before": json.dumps([10.0, 5.0]),
          "after": json.dumps([7.0, 5.0]), "xyz": [7.0, 5.0], "reason": "test"})
    dst = tmp_path / "out.dxf"
    apply_patch(src, dst, [op], {h}, digest(src))
    moved = ezdxf.readfile(dst).entitydb.get(h)
    assert tuple(round(v, 6) for v in moved.dxf.insert) == (7.0, 5.0, 0.0)


def test_live_dimension_label_stays_live_when_plan_carries_old_number(tmp_path: Path):
    """Dauphine: kế hoạch ghi số đo cũ vào text ("540.0974") -> trước đây bị ghi cứng, hình đo 477 mà vẫn hiện 540."""
    from cad.dimensions import dimension_snapshot
    from cad.edit_engine import Operation, apply_patch, digest

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    dim = msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(100, 0))
    dim.render()
    src = tmp_path / "src.dxf"
    doc.saveas(src)
    h = dim.dimension.dxf.handle

    src_dim = ezdxf.readfile(src).entitydb.get(h)
    assert (src_dim.dxf.get("text") or "") in ("", "<>")
    before = dimension_snapshot(src_dim)
    before["text"] = "100"  # bộ lập kế hoạch điền số đo cũ
    after = dict(before)
    after["defpoint3"] = [80.0, 0.0, 0.0]
    after["defpoint"] = [80.0, 10.0, 0.0]
    op = Operation(ref=h, action="replace_geometry", before=json.dumps(before), after=json.dumps(after), xyz=[], reason="test")
    dst = tmp_path / "out.dxf"
    apply_patch(src, dst, [op], {h}, digest(src))

    out = ezdxf.readfile(dst)
    d = out.entitydb.get(h)
    assert abs(d.get_measurement() - 80.0) < 1e-6
    assert d.dxf.get("text") in ("", "<>")
    shown = [e.dxf.text if e.dxftype() == "TEXT" else e.plain_text() for e in out.blocks.get(d.dxf.geometry)
             if e.dxftype() in ("TEXT", "MTEXT")]
    assert any("80" in t for t in shown) and not any("100" in t for t in shown)


def test_hole_position_edit_moves_hole_row_not_body():
    """Kích thước mép→tâm lỗ: đổi giá trị = dời cả hàng lỗ cùng cỡ, thân chi tiết đứng yên, bước lỗ giữ nguyên."""
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _plan_feature_position_moves

    doc = ezdxf.new()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)  # thân tấm (lớn, không phải lỗ)
    holes = [msp.add_circle((x, 20), 3) for x in (30, 100, 170)]
    far = msp.add_circle((100, 80), 3)  # lỗ hàng khác: không dời
    edge = msp.add_linear_dim(base=(-15, 0), p1=(0, 0), p2=(30, 20), angle=90).dimension  # mép dưới -> tâm lỗ = 20
    pitch = msp.add_linear_dim(base=(0, -15), p1=(30, 20), p2=(100, 20), angle=0).dimension  # bước lỗ 70
    rows = msp.add_linear_dim(base=(-30, 0), p1=(100, 20), p2=(100, 80), angle=90).dimension  # khoảng cách hai hàng 60
    for d in (edge, pitch, rows):
        d.render()
    eb = {"universal_dimension_edits": [{"target_dim_handle": edge.dxf.handle, "new_measurement": 25.0}]}
    _plan_feature_position_moves(doc, msp, eb, [], {}, {}, {})

    assert eb["universal_dimension_edits"] == []  # không kéo giãn thân tấm
    ops = eb["isometric_stretches"]
    moved = {h for o in ops for h in o["target_handles"]}
    assert moved == {h.dxf.handle for h in holes}  # cả hàng 3 lỗ (qua bước lỗ + cùng hàng), không gồm lỗ hàng trên
    assert all(o["displacement"] == [0.0, 5.0] for o in ops)
    exp = {v["handle"]: v["expected_measurement"] for v in eb["dimension_verifications"]}
    assert exp[edge.dxf.handle] == 25.0 and exp[pitch.dxf.handle] == 70.0 and exp[rows.dxf.handle] == 55.0
    assert far.dxf.handle not in moved
    # Kích thước dời theo lỗ: mặt cắt vuông góc phương đo, và không bị plugin "neo lại" vào hình cũ
    assert all(abs(o["axis_vector"][0]) + abs(o["axis_vector"][1]) == 1.0 for o in ops if o.get("dim_handle"))
    assert not set(eb.get("dimension_handles_to_refresh") or []) & {o["dim_handle"] for o in ops if o.get("dim_handle")}


def test_edge_to_edge_dimension_is_not_treated_as_hole_move():
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _plan_feature_position_moves

    doc = ezdxf.new()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
    d = msp.add_linear_dim(base=(0, -15), p1=(0, 0), p2=(200, 0), angle=0).dimension
    d.render()
    ue = {"target_dim_handle": d.dxf.handle, "new_measurement": 220.0}
    eb = {"universal_dimension_edits": [ue]}
    _plan_feature_position_moves(doc, msp, eb, [], {}, {}, {})
    assert eb["universal_dimension_edits"] == [ue] and not eb.get("isometric_stretches")


def test_side_view_hidden_hole_position_edit_moves_hole():
    """Hình chiếu cạnh: lỗ/chốt vẽ nét khuất, chân kích thước nằm trên mép tại đường tâm lỗ."""
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _plan_feature_position_moves

    doc = ezdxf.new()
    doc.layers.add("Hidden", linetype="HIDDEN") if "HIDDEN" in doc.linetypes else doc.layers.add("Hidden")
    msp = doc.modelspace()
    body = msp.add_lwpolyline([(0, 0), (300, 0), (300, 14), (0, 14)], close=True)
    hole = msp.add_lwpolyline([(7, 0), (7, 10), (13, 10), (13, 0)], dxfattribs={"layer": "Hidden"})  # tâm x=10
    washer = msp.add_line((4, 0), (16, 0))
    edge = msp.add_linear_dim(base=(0, -15), p1=(0, 0), p2=(10, 0), angle=0).dimension
    total = msp.add_linear_dim(base=(0, -30), p1=(0, 0), p2=(300, 0), angle=0).dimension
    for d in (edge, total):
        d.render()
    eb = {"universal_dimension_edits": [{"target_dim_handle": edge.dxf.handle, "new_measurement": 11.0}]}
    _plan_feature_position_moves(doc, msp, eb, [], {}, {}, {})
    assert eb["universal_dimension_edits"] == []
    moved = {h for o in eb["isometric_stretches"] for h in o["target_handles"]}
    assert moved == {hole.dxf.handle, washer.dxf.handle} and body.dxf.handle not in moved
    exp = {v["handle"]: v["expected_measurement"] for v in eb["dimension_verifications"]}
    assert exp == {edge.dxf.handle: 11.0}  # kích thước tổng 300 không bị đụng


def test_shown_measurement_uses_dimlfac_of_detail_view():
    """Hình chi tiết tỉ lệ 1:4: đo 24 nhưng ghi 6 — người dùng nói '6' nên so khớp phải dùng 6."""
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _shown_measurement

    doc = ezdxf.new()
    msp = doc.modelspace()
    ov_plain = msp.add_linear_dim(base=(0, -5), p1=(0, 0), p2=(24, 0), angle=0)
    ov_scaled = msp.add_linear_dim(base=(0, -5), p1=(0, 50), p2=(24, 50), angle=0, override={"dimlfac": 0.25})
    for ov in (ov_plain, ov_scaled):
        ov.render()
    plain, scaled = ov_plain.dimension, ov_scaled.dimension
    assert _shown_measurement(doc, plain) == 24.0
    assert _shown_measurement(doc, scaled) == 6.0


def test_symmetric_edit_keeps_edge_shared_with_unrequested_dimension():
    """Kéo đối xứng 3→3.5 sẽ dời mép trên; mép đó là chân của độ dày thành 1.5 (không được yêu cầu) → neo mép đó."""
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _anchor_shared_edges

    doc = ezdxf.new()
    msp = doc.modelspace()
    tgt = msp.add_linear_dim(base=(-10, 0), p1=(0, 100), p2=(0, 97), angle=90).dimension  # mép trên y=100 -> vát y=97
    wall = msp.add_linear_dim(base=(50, 0), p1=(40, 100), p2=(40, 98.5), angle=90).dimension  # độ dày thành, chung mép trên
    for d in (tgt, wall):
        d.render()
    eb = {"universal_dimension_edits": [{"target_dim_handle": tgt.dxf.handle, "new_measurement": 3.5,
                                         "anchor_mode": "center", "symmetric": True}]}
    _anchor_shared_edges(doc, msp, eb, {})
    ue = eb["universal_dimension_edits"][0]
    assert ue["anchor_mode"] == "xline1" and ue["symmetric"] is False  # chân 1 (y=100, mép chung) đứng yên


def test_empty_scope_gets_touching_profile():
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _fill_empty_scopes

    doc = ezdxf.new()
    msp = doc.modelspace()
    bar = msp.add_lwpolyline([(0, 0), (3, 0), (3, 50), (0, 50)], close=True)  # mặt cắt thanh la 3x50
    msp.add_lwpolyline([(-5000, -5000), (5000, -5000), (5000, 5000), (-5000, 5000)], close=True)  # khung tờ
    other = msp.add_circle((200, 200), 10)
    d = msp.add_linear_dim(base=(0, 60), p1=(3, 50), p2=(0, 50), angle=0).dimension
    d.render()
    eb = {"universal_dimension_edits": [{"target_dim_handle": d.dxf.handle, "new_measurement": 3.5, "scope_entity_handles": []}]}
    _fill_empty_scopes(doc, msp, eb)
    assert eb["universal_dimension_edits"][0]["scope_entity_handles"] == [bar.dxf.handle]
    assert other.dxf.handle not in eb["universal_dimension_edits"][0]["scope_entity_handles"]


def test_angle_geometry_reads_shown_sector_and_plans_rotation():
    """Góc chấn 100° giữa hai chân tách rời: đo đúng góc ghi (không phải 260) và xoay một chân để thành 95°."""
    import math
    import ezdxf
    from cad.angle_edit import angle_geometry, plan_rotation, rotated_value
    from backend.services.angle_edit_service import _island, _side_lengths, _far_crossings, _joints_broken

    doc = ezdxf.new()
    msp = doc.modelspace()
    v = (0.0, 0.0)
    a = (math.cos(math.radians(50)) * 40, math.sin(math.radians(50)) * 40)
    b = (math.cos(math.radians(-50)) * 40, math.sin(math.radians(-50)) * 40)
    msp.add_line(v, a)
    msp.add_line(v, b)
    msp.add_line(b, (b[0] + 30, b[1]))  # chân dưới dài hơn: chân trên (nhẹ hơn) xoay
    d = msp.add_angular_dim_2l(base=(20, 0), line1=(v, a), line2=(v, b)).dimension
    d.render()
    g = angle_geometry(d)
    assert abs(g["value"] - 100.0) < 1e-6
    isl = _island(msp, [v, a, b], v)
    assert len(isl) == 3
    op = plan_rotation(doc, d, 95.0, isl, side_weights=_side_lengths(isl))
    assert abs(rotated_value(d, op) - 95.0) < 1e-6
    assert _far_crossings(isl, op, 3.0) == 0 and _joints_broken(isl, op) == 0


def test_chamfer_angle_slides_far_end_along_neighbour_edge():
    import math
    import ezdxf
    from cad.angle_edit import angle_geometry
    from backend.services.angle_edit_service import _island, _plan_chamfer

    doc = ezdxf.new()
    msp = doc.modelspace()
    # thanh 100x20, đầu phải vát 45°: (100,20) -> (90,10)? dùng vát từ (100,20) xuống (80,0)
    pl = msp.add_lwpolyline([(0, 0), (80, 0), (100, 20), (0, 20)], close=True)
    d = msp.add_angular_dim_2l(base=(85, 15), line1=((100, 20), (0, 20)), line2=((100, 20), (80, 0))).dimension
    d.render()
    g = angle_geometry(d)
    assert abs(g["value"] - 45.0) < 1e-6
    isl = _island(msp, [g["vertex"]], g["vertex"])
    ch = _plan_chamfer(msp, d, g, isl, 40.0)
    assert ch is not None
    pm = ch["point_moves"][0]
    assert pm["from"] == [80.0, 0.0] and abs(pm["to"][1]) < 1e-6  # trượt dọc cạnh đáy
    new_x = 100 - 20 / math.tan(math.radians(40))
    assert abs(pm["to"][0] - new_x) < 1e-4


def test_material_change_replaces_only_the_material_value():
    from backend.services.universal_planner import UniversalPlanEngine as U
    req = "đổi vật liệu thành SUS304"
    ctx = {"entities": [{"ref": "674", "type": "MTEXT", "raw_text": "Material SS 8mm Thickness\\PQty  01 Nos."},
                        {"ref": "1D0", "type": "TEXT", "raw_text": "CÂU THƠ"}]}
    ops = U._plan_title_block_modification(U._normalize_text(req), req, ctx)[0]
    assert [(o.ref, o.after) for o in ops] == [("674", "Material SUS304 8mm Thickness\\PQty  01 Nos.")]
    assert U._asks_material(U._normalize_text(req), None)
    assert not U._plan_title_block_modification(U._normalize_text(req), req, {"entities": ctx["entities"][1:]})[0]


def test_slot_is_not_read_as_quantity():
    from backend.services.universal_planner import UniversalPlanEngine as U
    req = "đổi 30 thành 31 ở khoảng cách từ cạnh phải đến vị trí cụm lỗ slot"
    assert U._plan_quantity_modification(U._normalize_text(req), req, {"entities": []})[0] == []
    from backend.services.change_service import _should_skip_autonomous_zero_shot
    assert not _should_skip_autonomous_zero_shot(req)
    ctx = {"entities": [{"ref": "1", "type": "CIRCLE", "geometry": {"center": [0, 0], "radius": 15}}]}
    assert U._plan_hole_modification(U._normalize_text(req), req, ctx, None)[0] == []


def test_inner_feature_symmetric_edit_leaves_enclosing_body():
    from backend.services.autonomous_dwg_pipeline import _restrict_inner_feature_scopes
    doc = ezdxf.new()
    msp = doc.modelspace()
    body = msp.add_lwpolyline([(0, 0), (100, 0), (100, 25), (0, 25)], close=True)   # thân 25 cao
    bottom = msp.add_line((0, -5), (100, -5))                                       # nét nằm hẳn ngoài
    slot = msp.add_lwpolyline([(40, 7.5), (60, 7.5), (60, 17.5), (40, 17.5)], close=True)  # rãnh 10 cao
    dim = msp.add_linear_dim(base=(70, 0), p1=(60, 7.5), p2=(60, 17.5), angle=90)
    dim.render()
    hs = [e.dxf.handle for e in (body, bottom, slot)]
    batch = {"universal_dimension_edits": [{"target_dim_handle": dim.dimension.dxf.handle, "new_measurement": 11.0,
                                            "anchor_mode": "center", "symmetric": True, "scope_entity_handles": hs}]}
    _restrict_inner_feature_scopes(doc, msp, batch)
    assert batch["universal_dimension_edits"][0]["scope_entity_handles"] == [slot.dxf.handle]
    # kích thước đo cả thân (không có nét nào vượt qua hai chân) thì giữ nguyên phạm vi
    dim2 = msp.add_linear_dim(base=(110, 0), p1=(100, 0), p2=(100, 25), angle=90)
    dim2.render()
    batch2 = {"universal_dimension_edits": [{"target_dim_handle": dim2.dimension.dxf.handle, "new_measurement": 26.0,
                                             "anchor_mode": "center", "symmetric": True, "scope_entity_handles": hs}]}
    _restrict_inner_feature_scopes(doc, msp, batch2)
    assert batch2["universal_dimension_edits"][0]["scope_entity_handles"] == hs
