"""Các chốt chặn trong bước lập kế hoạch sửa kích thước (áp dụng chung cho mọi bản vẽ)."""
import ezdxf

from backend.services.autonomous_dwg_pipeline import (
    _anchor_from_request_wording,
    _drop_redundant_total_edits,
    _free_cut_point,
    _dim_axis_span,
    _retarget_to_focus_dims,
)
from backend.services.pseudo_dimension_service import fix_dimension_measurements


def _vdim(msp, x, y0, y1):
    d = msp.add_linear_dim(base=(x, (y0 + y1) / 2), p1=(x - 5, y0), p2=(x - 5, y1), angle=90)
    d.render()
    return d.dimension


def _hdim(msp, y, x0, x1):
    d = msp.add_linear_dim(base=((x0 + x1) / 2, y), p1=(x0, y - 5), p2=(x1, y - 5), angle=0)
    d.render()
    return d.dimension


def test_total_dimension_is_not_stretched_twice():
    doc = ezdxf.new()
    msp = doc.modelspace()
    seg = _vdim(msp, 100, 0, 69)
    total = _vdim(msp, 120, 0, 122.5)
    h_seg, h_tot = seg.dxf.handle.upper(), total.dxf.handle.upper()
    batch = {"universal_dimension_edits": [
        {"target_dim_handle": h_tot, "new_measurement": 123.5, "anchor_mode": "xline1"},
        {"target_dim_handle": h_seg, "new_measurement": 70.0, "anchor_mode": "xline1"},
    ]}
    _drop_redundant_total_edits(doc, batch, {69.0: {h_seg}})
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == [h_seg]
    ver = {v["handle"]: v["expected_measurement"] for v in batch["dimension_verifications"]}
    assert ver[h_tot] == 123.5


def test_unrelated_dimension_edit_is_kept():
    doc = ezdxf.new()
    msp = doc.modelspace()
    seg = _vdim(msp, 100, 0, 69)
    other = _vdim(msp, 120, 200, 300)  # không chứa đoạn được sửa
    batch = {"universal_dimension_edits": [
        {"target_dim_handle": other.dxf.handle, "new_measurement": 101.0},
        {"target_dim_handle": seg.dxf.handle, "new_measurement": 70.0},
    ]}
    _drop_redundant_total_edits(doc, batch, {69.0: {seg.dxf.handle.upper()}})
    assert len(batch["universal_dimension_edits"]) == 2


def test_cut_is_placed_in_free_gap_not_inside_base_plate():
    doc = ezdxf.new()
    msp = doc.modelspace()
    dim = _vdim(msp, 100, 0, 69)
    edges = [msp.add_line((0, y), (50, y)) for y in (0, 20, 69)]  # đáy tấm đế, mặt trên tấm đế (dày 20), mặt bích
    ue = {"target_dim_handle": dim.dxf.handle, "scope_entity_handles": [e.dxf.handle for e in edges]}
    pt = _free_cut_point(doc, ue, _dim_axis_span(doc, dim.dxf.handle))
    assert pt is not None and 20 < pt[1] < 69


def test_from_bottom_wording_keeps_bottom_fixed_only_for_vertical_dims():
    doc = ezdxf.new()
    msp = doc.modelspace()
    v = _vdim(msp, 100, 0, 153)
    h = _hdim(msp, 200, 0, 153)
    hv, hh = v.dxf.handle.upper(), h.dxf.handle.upper()
    batch = {"universal_dimension_edits": [
        {"target_dim_handle": hv, "new_measurement": 154, "anchor_mode": "center", "symmetric": True},
        {"target_dim_handle": hh, "new_measurement": 154, "anchor_mode": "center", "symmetric": True},
    ]}
    _anchor_from_request_wording(doc, msp, batch, {153.0: {hv, hh}}, "đổi 153 thành 154 ở chiều cao từ đáy đến tâm lỗ trục")
    ue_v, ue_h = batch["universal_dimension_edits"]
    low_is_xline1 = float(v.dxf.defpoint2[1]) < float(v.dxf.defpoint3[1])
    assert ue_v["anchor_mode"] == ("xline1" if low_is_xline1 else "xline2") and ue_v["symmetric"] is False
    assert ue_h["anchor_mode"] == "center"  # "đáy" không nói gì về phương ngang


def test_edit_on_wrong_dimension_is_moved_to_the_named_one():
    doc = ezdxf.new()
    recs = [{"dims": [
        {"handle": "A", "orientation": "Vertical", "measurement": 282.0},
        {"handle": "B", "orientation": "Vertical", "measurement": 292.0},
    ]}]
    batch = {
        "universal_dimension_edits": [{"target_dim_handle": "B", "new_measurement": 293.0, "anchor_mode": "xline1"}],
        "dimension_verifications": [{"handle": "A", "before_measurement": 282.0, "expected_measurement": 283.0}],
    }
    _retarget_to_focus_dims(doc, batch, recs, {282.0: {"A"}}, lambda rec, d: "V1")
    ue = batch["universal_dimension_edits"][0]
    assert ue["target_dim_handle"] == "A" and ue["new_measurement"] == 283.0


def test_missing_stored_measurement_is_filled():
    doc = ezdxf.new()
    msp = doc.modelspace()
    dim = _hdim(msp, 50, 0, 40)
    dim.dxf.actual_measurement = -1.0
    assert fix_dimension_measurements(doc) == 1
    assert abs(dim.dxf.actual_measurement - 40.0) < 1e-6
    assert fix_dimension_measurements(doc) == 0


def _und(monkeypatch, dims):
    import backend.services.drawing_understanding_service as dus
    monkeypatch.setattr(dus, "ready_understanding", lambda _doc: {"dimensions": dims})


def test_same_part_follow_up_edit_in_other_view_is_kept(monkeypatch):
    from backend.services.autonomous_dwg_pipeline import _drop_unfocused_derived_edits
    # Chiều cao tổng khung 724 -> 700: khung giữa 721 (cùng chi tiết, hình chiếu khác) phải về 697, và 717 cùng
    # hình chiếu được kiểm chứng 693 nhờ lệnh sửa đó. Tấm xốp (chi tiết khác) vẫn bị loại.
    _und(monkeypatch, [
        {"handle": "A", "view_id": "V1", "part": "Khung"},
        {"handle": "B", "view_id": "V2", "part": "Khung"},
        {"handle": "C", "view_id": "V2", "part": "Khung"},
        {"handle": "X", "view_id": "V3", "part": "Xốp"},
    ])
    sheets = [{"id": "S", "dims": [{"handle": "A", "measurement": 724}, {"handle": "B", "measurement": 721},
                                   {"handle": "C", "measurement": 717}, {"handle": "X", "measurement": 720}]}]
    batch = {"universal_dimension_edits": [{"target_dim_handle": "A", "new_measurement": 700},
                                           {"target_dim_handle": "B", "new_measurement": 697},
                                           {"target_dim_handle": "X", "new_measurement": 696}],
             "dimension_verifications": [{"handle": "C", "before_measurement": 717, "expected_measurement": 693}]}
    _drop_unfocused_derived_edits(batch, sheets, {724.0: {"A"}}, "doc")
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == ["A", "B"]
    assert [v["handle"] for v in batch["dimension_verifications"]] == ["C"]


def test_orphan_verification_is_dropped_with_its_edit(monkeypatch):
    from backend.services.autonomous_dwg_pipeline import _drop_unfocused_derived_edits
    # Lệnh sửa ở hình chiếu khác bị loại (đổi khác lượng) -> kiểm chứng cùng hình chiếu không còn ai thực hiện: bỏ,
    # để AutoCAD không huỷ cả bản sửa vì 717 không thành 693.
    _und(monkeypatch, [
        {"handle": "A", "view_id": "V1", "part": "Khung"},
        {"handle": "B", "view_id": "V2", "part": "Khung"},
        {"handle": "C", "view_id": "V2", "part": "Khung"},
    ])
    sheets = [{"id": "S", "dims": [{"handle": "A", "measurement": 724}, {"handle": "B", "measurement": 721},
                                   {"handle": "C", "measurement": 717}]}]
    batch = {"universal_dimension_edits": [{"target_dim_handle": "A", "new_measurement": 700},
                                           {"target_dim_handle": "B", "new_measurement": 690}],
             "dimension_verifications": [{"handle": "C", "before_measurement": 717, "expected_measurement": 693}]}
    _drop_unfocused_derived_edits(batch, sheets, {724.0: {"A"}}, "doc")
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == ["A"]
    assert batch["dimension_verifications"] == []


def test_cut_inside_block_drawn_part_uses_lines_inside_the_block():
    # Thân khung vẽ bằng khối INSERT: cao 0..724, mép trên dày 2 (722..724), tầng giữa 360..362.
    doc = ezdxf.new()
    blk = doc.blocks.new("KHUNG")
    for y in (0, 360, 362, 722, 724):
        blk.add_line((0, y), (400, y))
    msp = doc.modelspace()
    ins = msp.add_blockref("KHUNG", (1000, 0))
    dim = msp.add_linear_dim(base=(1500, 0), p1=(1400, 724), p2=(1400, 0), angle=90).dimension
    ue = {"target_dim_handle": dim.dxf.handle, "anchor_mode": "xline1", "scope_entity_handles": [ins.dxf.handle],
          "new_measurement": 700}
    sp = _dim_axis_span(doc, dim.dxf.handle)
    cut = _free_cut_point(doc, ue, sp)[1]
    assert 362 < cut < 722 or 0 < cut < 360  # trong khoang trống, không trong tấm mép / tầng giữa



def test_bare_number_request_takes_role_from_understanding(monkeypatch):
    from backend.services.autonomous_dwg_pipeline import _infer_bare_transition_roles
    # "đổi 724 thành 730" không có chữ "chiều cao": phải lấy vai trò từ nhãn kích thước đã đọc hiểu,
    # nếu không 724 bị coi là nhịp ngang và kéo nhầm bề sâu 378.5 của các cụm La xương.
    _und(monkeypatch, [
        {"value": 724.0, "feature": "chiều cao tổng thể khung"},
        {"value": 724.0, "feature": "chiều cao khung"},
        {"value": 724.0, "feature": "chiều rộng phôi tấm ốp cung"},
        {"value": 30.0, "feature": "chiều dài đoạn"},
    ])
    trs = [
        {"old": 724.0, "new": 730.0, "delta": 6.0, "role": "dimension"},
        {"old": 30.0, "new": 31.0, "delta": 1.0, "role": "thickness"},
    ]
    _infer_bare_transition_roles(trs, "doc")
    assert trs[0]["role"] == "height"
    assert trs[1]["role"] == "thickness"  # vai trò người dùng đã nói rõ thì giữ nguyên


def test_bare_number_role_stays_when_labels_disagree(monkeypatch):
    from backend.services.autonomous_dwg_pipeline import _infer_bare_transition_roles
    _und(monkeypatch, [
        {"value": 500.0, "feature": "chiều cao chân"},
        {"value": 500.0, "feature": "chiều dài thanh"},
    ])
    trs = [{"old": 500.0, "new": 520.0, "delta": 20.0, "role": "dimension"}]
    _infer_bare_transition_roles(trs, "doc")
    assert trs[0]["role"] == "dimension"


def _blind_hole_doc():
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    body = msp.add_lwpolyline([(0, 0), (14, 0), (14, 14), (0, 14)], close=True)
    hole = msp.add_lwpolyline([(4, 0), (10, 0), (10, 10), (4, 10)], close=True)
    axis = msp.add_line((7, -2), (7, 16), dxfattribs={"linetype": "CENTER"})
    dim = _vdim(msp, 15, 0, 10)
    return doc, msp, body, hole, axis, dim


def test_blind_hole_depth_edit_does_not_grow_the_body():
    from backend.services.autonomous_dwg_pipeline import _restrict_inner_feature_scopes
    # Chiều sâu lỗ khoan 10 tính từ mặt đáy (neo xline1) trong thanh 14x14: chỉ lỗ sâu thêm, thanh giữ 14.
    doc, msp, body, hole, axis, dim = _blind_hole_doc()
    ue = {"target_dim_handle": dim.dxf.handle, "new_measurement": 11.0, "anchor_mode": "xline1",
          "scope_entity_handles": [body.dxf.handle, hole.dxf.handle, axis.dxf.handle]}
    _restrict_inner_feature_scopes(doc, msp, {"universal_dimension_edits": [ue]})
    assert ue["scope_entity_handles"] == [hole.dxf.handle]


def test_step_edit_with_outline_vertex_keeps_whole_scope():
    from backend.services.autonomous_dwg_pipeline import _restrict_inner_feature_scopes
    # Bậc trục: thân có đỉnh ngay chân dời của kích thước, đường tâm chạy xuyên -> thân phải giãn, giữ nguyên phạm vi.
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    body = msp.add_lwpolyline([(0, 0), (6, 0), (6, 10), (4, 10), (4, 20), (0, 20)], close=True)
    axis = msp.add_line((2, -2), (2, 22), dxfattribs={"linetype": "CENTER"})
    dim = _vdim(msp, 15, 0, 10)
    scope = [body.dxf.handle, axis.dxf.handle]
    ue = {"target_dim_handle": dim.dxf.handle, "new_measurement": 11.0, "anchor_mode": "xline1",
          "scope_entity_handles": list(scope)}
    _restrict_inner_feature_scopes(doc, msp, {"universal_dimension_edits": [ue]})
    assert ue["scope_entity_handles"] == scope


def test_box_section_scope_gets_its_walls():
    from backend.services.autonomous_dwg_pipeline import _complete_scope_in_envelope
    # Ống hộp 30 nhìn cạnh: phạm vi chỉ có 3 nét ngang -> phải thêm 2 vách ngoài + 2 vách trong (nét khuất) để vách
    # dời theo, độ dày 2 giữ nguyên. Lỗ tròn không chạm, đường tâm và hình bên ngoài khung bao thì không thêm.
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    top = msp.add_line((0, 100), (30, 100))
    bot = msp.add_line((0, 0), (30, 0))
    mid = msp.add_line((0, 20), (30, 20), dxfattribs={"linetype": "HIDDEN"})
    walls = [msp.add_line((x, 100), (x, 0)) for x in (0, 30)]
    inner = [msp.add_line((x, 100), (x, 0), dxfattribs={"linetype": "HIDDEN"}) for x in (2, 28)]
    hole = msp.add_circle((15, 50), 3)
    axis = msp.add_line((15, 0), (15, 100), dxfattribs={"linetype": "CENTER"})
    other = msp.add_line((30, 0), (60, 0))
    dim = _hdim(msp, -10, 0, 30)
    ue = {"target_dim_handle": dim.dxf.handle, "new_measurement": 31.0, "anchor_mode": "center",
          "scope_entity_handles": [top.dxf.handle, bot.dxf.handle, mid.dxf.handle]}
    _complete_scope_in_envelope(doc, msp, {"universal_dimension_edits": [ue]})
    got = set(ue["scope_entity_handles"])
    assert {w.dxf.handle for w in walls + inner} <= got
    assert hole.dxf.handle not in got and axis.dxf.handle not in got and other.dxf.handle not in got


def test_tolerance_reference_table_is_never_edited():
    from backend.services.autonomous_dwg_pipeline import _drop_edits_in_reference_tables
    # Bảng mẫu dung sai (25(h6), 25(m5)… kèm chữ DUNG SAI) đặt ngoài khung: lệnh sửa trúng số 25 không được sửa vào bảng.
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    table = []
    for i in range(10):
        d = msp.add_linear_dim(base=(i * 40 + 12, 60), p1=(i * 40, 0), p2=(i * 40 + 25, 0), angle=0,
                               override={"dimpost": "<>(h6)" if i % 2 else "<>(m5)"})
        d.render()
        table.append(d.dimension)
    msp.add_mtext("DUNG SAI", dxfattribs={"insert": (150, -40)})
    part = _hdim(msp, 5000, 5000, 5025)
    eb = {"universal_dimension_edits": [{"target_dim_handle": d.dxf.handle} for d in table + [part]],
          "dimension_verifications": [{"handle": table[0].dxf.handle}]}
    _drop_edits_in_reference_tables(doc, eb)
    assert [u["target_dim_handle"] for u in eb["universal_dimension_edits"]] == [part.dxf.handle]
    assert eb["dimension_verifications"] == []


def test_segment_edit_keeps_enclosing_total():
    from backend.services.autonomous_dwg_pipeline import _anchor_shared_edges
    # Chuỗi 14.5 + 334 + 30 = tổng 378.5 (la xương): sửa đoạn đỉnh 30 -> 31 phải giữ tổng, đoạn 334 bên cạnh nhường.
    doc = ezdxf.new()
    msp = doc.modelspace()
    _vdim(msp, 100, 0, 14.5)
    _vdim(msp, 100, 14.5, 348.5)
    top = _vdim(msp, 100, 348.5, 378.5)
    _vdim(msp, 140, 0, 378.5)
    eb = {"universal_dimension_edits": [{"target_dim_handle": top.dxf.handle, "new_measurement": 31.0,
                                         "anchor_mode": "center", "symmetric": True}]}
    _anchor_shared_edges(doc, msp, eb, {30.0: {top.dxf.handle}})
    ue = eb["universal_dimension_edits"][0]
    fixed_y = top.dxf.defpoint2.y if ue["anchor_mode"] == "xline1" else top.dxf.defpoint3.y
    assert ue["anchor_mode"] in ("xline1", "xline2") and abs(fixed_y - 378.5) < 1e-6
