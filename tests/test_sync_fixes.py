"""Đồng bộ toàn bản vẽ: lỗ bị tách nhầm thành hình riêng, chi tiết gắn ở đầu, bản sao nằm trên kích thước sửa trực tiếp."""
import ezdxf

from backend.services.autonomous_dwg_pipeline import (_attach_end_parts, _release_enclosed_blocked_features,
                                                      _sync_dimension_shadow_texts)
from backend.services.part_replica_planner import _follow_direct_edit_spans


def test_slot_inside_outline_is_unblocked():
    doc = ezdxf.new()
    msp = doc.modelspace()
    outline = msp.add_lwpolyline([(0, 0), (300, 0), (300, 120), (0, 120)], close=True)
    slot = msp.add_lwpolyline([(30, 10), (34, 10), (34, 22), (30, 22)], close=True)
    far = msp.add_lwpolyline([(500, 10), (504, 10), (504, 22), (500, 22)], close=True)
    rec = {
        "bbox": (-50, -50, 600, 200),
        "view_scope_map": {"V1": [outline.dxf.handle], "V2": [slot.dxf.handle], "V3": [far.dxf.handle]},
        "_blocked_only_handles": {slot.dxf.handle.upper(), far.dxf.handle.upper()},
    }
    _release_enclosed_blocked_features(doc, rec, {"V2", "V3"}, {"V1"})
    assert slot.dxf.handle.upper() not in rec["_blocked_only_handles"]
    assert far.dxf.handle.upper() in rec["_blocked_only_handles"]


def test_end_plate_joins_stretch_scope():
    doc = ezdxf.new()
    msp = doc.modelspace()
    leg = msp.add_lwpolyline([(0, 0), (225, 0), (225, 32), (0, 32)], close=True)
    rib = msp.add_line((5, 5), (220, 5))
    plate = msp.add_lwpolyline([(-20, -1), (0, -1), (0, 33), (-20, 33)], close=True)
    hole = msp.add_circle((-10, 16), 2)
    other = msp.add_line((-400, 0), (-300, 0))
    dim = msp.add_linear_dim(base=(0, 60), p1=(0, 32), p2=(225, 32), angle=0)
    dim.render()
    batch = {"universal_dimension_edits": [{
        "target_dim_handle": dim.dimension.dxf.handle, "new_measurement": 230.0, "anchor_mode": "center",
        "scope_entity_handles": [leg.dxf.handle, rib.dxf.handle],
    }]}
    _attach_end_parts(doc, msp, batch)
    scope = {h.upper() for h in batch["universal_dimension_edits"][0]["scope_entity_handles"]}
    assert plate.dxf.handle.upper() in scope
    assert hole.dxf.handle.upper() in scope
    assert other.dxf.handle.upper() not in scope


def _shadow_doc():
    doc = ezdxf.new()
    msp = doc.modelspace()
    main = msp.add_linear_dim(base=(-60, 0), p1=(0, 0), p2=(0, 724), angle=90)
    main.render()
    mid = msp.add_linear_dim(base=(-40, 0), p1=(10, 3), p2=(10, 724), angle=90, override={"dimtfac": 1})
    mid.render()
    md = mid.dimension
    p = md.dxf.text_midpoint
    shadow = msp.add_mtext("721", dxfattribs={"insert": (p[0] - 5, p[1]), "char_height": 20})
    return doc, msp, main.dimension, md, shadow


def test_shadow_text_promotes_dimension_of_edited_part():
    doc, msp, main, md, shadow = _shadow_doc()
    batch = {"universal_dimension_edits": [{"target_dim_handle": main.dxf.handle, "new_measurement": 700.0}],
             "text_updates": [{"handle": shadow.dxf.handle, "old_text": "721", "new_text": "697"}]}
    info = {main.dxf.handle.upper(): ("Khung sắt", "chiều cao"), md.dxf.handle.upper(): ("Khung sắt", "khung giữa")}
    _sync_dimension_shadow_texts(doc, msp, batch, info)
    ue = {u["target_dim_handle"].upper(): u["new_measurement"] for u in batch["universal_dimension_edits"]}
    assert abs(ue[md.dxf.handle.upper()] - 697.0) < 1e-6
    tus = [t for t in batch["text_updates"] if t["handle"].upper() == shadow.dxf.handle.upper()]
    assert len(tus) == 1 and tus[0]["new_text"] == "697"


def test_shadow_text_of_unedited_part_is_left_alone():
    doc, msp, main, md, shadow = _shadow_doc()
    batch = {"universal_dimension_edits": [{"target_dim_handle": main.dxf.handle, "new_measurement": 700.0}],
             "text_updates": [{"handle": shadow.dxf.handle, "old_text": "721", "new_text": "697"}]}
    info = {main.dxf.handle.upper(): ("Khung sắt", "chiều cao"), md.dxf.handle.upper(): ("Thanh giằng", "dài")}
    _sync_dimension_shadow_texts(doc, msp, batch, info)
    assert md.dxf.handle.upper() not in {u["target_dim_handle"].upper() for u in batch["universal_dimension_edits"]}
    assert not batch["text_updates"]


def test_replica_on_directly_edited_span_follows_source():
    doc = ezdxf.new()
    msp = doc.modelspace()
    a = msp.add_line((0, 100), (1790, 100))
    b = msp.add_line((0, 140), (1790, 140))
    dim = msp.add_linear_dim(base=(0, 40), p1=(0, 50), p2=(1790, 50), angle=0)
    dim.render()
    ops = [{"owner": "*MODEL_SPACE", "pairs": [["X1", a.dxf.handle], ["X2", b.dxf.handle]], "anchors": [[0, 100, 5.0]]},
           {"owner": "*MODEL_SPACE", "pairs": [["X3", a.dxf.handle]], "anchors": [[0, 100, 5.0]]}]
    far_dim = msp.add_linear_dim(base=(0, 5000), p1=(0, 5000), p2=(500, 5000), angle=0)
    far_dim.render()
    _follow_direct_edit_spans(doc, ops[:1], [{"target_dim_handle": dim.dimension.dxf.handle}])
    _follow_direct_edit_spans(doc, ops[1:], [{"target_dim_handle": far_dim.dimension.dxf.handle}])
    assert "anchors" not in ops[0]
    assert "anchors" in ops[1]


def test_same_plate_measured_at_both_ends_is_one_edit():
    """Tấm 2.5 ghi số ở hai đầu, chân 1 nằm ở hai mép ngược nhau: phải là MỘT lệnh, không phải hai lệnh giữ hai mép khác nhau."""
    import ezdxf
    from backend.services import autonomous_dwg_pipeline as pipe

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    left = str(msp.add_line((0, 0), (0, 2.5)).dxf.handle).upper()
    right = str(msp.add_line((70, 0), (70, 2.5)).dxf.handle).upper()

    def dim(p1, p2, x):
        d = msp.add_linear_dim(base=(x, 0), p1=p1, p2=p2, angle=90, override={"dimlfac": 1.0})
        d.render()
        return str(d.dimension.dxf.handle).upper()

    a, b = dim((70, 0), (70, 2.5), 80), dim((0, 2.5), (0, 0), -10)
    recs = lambda scope: [{"dims": [
        {"handle": a, "orientation": "Vertical", "measurement": 2.5, "p1": (70, 0), "p2": (70, 2.5)},
        {"handle": b, "orientation": "Vertical", "measurement": 2.5, "p1": (0, 2.5), "p2": (0, 0)}],
        "view_scope_map": {"V": scope}}]
    ue = lambda: {"target_dim_handle": a, "new_measurement": 3.0, "anchor_mode": "xline1", "scope_entity_handles": [right]}
    batch = {"universal_dimension_edits": [ue()]}
    pipe._cover_missed_focus_dims(doc, batch, recs([left, right]), {2.5: {a, b}}, lambda _r, _d: "V")
    assert len(batch["universal_dimension_edits"]) == 1
    assert set(batch["universal_dimension_edits"][0]["scope_entity_handles"]) == {left, right}
    # hai hình rời nhau: lệnh riêng, nhưng vẫn giữ mép dưới
    batch = {"universal_dimension_edits": [ue()]}
    pipe._cover_missed_focus_dims(doc, batch, recs([left]), {2.5: {a, b}}, lambda _r, _d: "V")
    assert [u["anchor_mode"] for u in batch["universal_dimension_edits"]] == ["xline1", "xline2"]


def test_projection_view_blocked_by_ai_still_follows_the_stretched_part():
    """Khung 1000 nhìn đứng có số, nhìn bằng (cao 300, không ghi số) bị AI xếp là không liên quan: vẫn phải kéo theo.
    Hình phải giữ nguyên theo yêu cầu thì vẫn đứng yên."""
    import ezdxf
    from backend.services import autonomous_dwg_pipeline as pipe

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    hd = lambda e: str(e.dxf.handle).upper()

    def box(x0, y0, x1, y1):
        p = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        return [hd(msp.add_line(p[i], p[(i + 1) % 4])) for i in range(4)]

    front, top = box(0, 0, 1000, 20), box(0, 200, 1000, 500)
    hole = hd(msp.add_circle((300, 350), 5))
    other = box(1200, 200, 1700, 500)
    d = msp.add_linear_dim(base=(0, -40), p1=(0, 0), p2=(1000, 0), override={"dimlfac": 1.0})
    d.render()
    sheets = [{"bbox": [-200, -200, 2000, 900]}]
    blocked = set(top + [hole] + other)

    def run(held):
        batch = {"universal_dimension_edits": [{"target_dim_handle": hd(d.dimension), "new_measurement": 1010.0,
                                                "scope_entity_handles": list(front)}]}
        pipe._extend_aligned_profile_bands(doc, msp, batch, set(blocked), sheets, held)
        return set(batch["universal_dimension_edits"][0]["scope_entity_handles"])

    assert run(set()) == set(front + top + [hole])
    assert run(set(blocked)) == set(front)
    # có vòm cong lớn trong hình: không kéo ngang
    msp.add_arc((500, 100), 350, 20, 160)
    assert run(set()) == set(front)


def test_replica_of_thin_wall_bar_is_not_shifted_by_wall_thickness():
    """Thanh 1790 vách 1.5: dung sai ghép 2.7 mm lớn hơn bề dày vách, bản sao từng bị ghép lệch 1.5 mm."""
    import ezdxf
    from backend.services import part_replica_planner as rp

    doc = ezdxf.new()
    msp = doc.modelspace()

    def bar(dx, order):
        y = {"top": 20.0, "in": 18.5, "bot": 0.0}
        ls = {k: (msp.add_line((dx, y[k]), (dx + 1790, y[k]))) for k in order}
        ls["l"], ls["r"] = msp.add_line((dx, 0), (dx, 20)), msp.add_line((dx + 1790, 0), (dx + 1790, 20))
        ls["m"] = msp.add_line((dx + 300, 18.5), (dx + 303, 18.5))
        ls["n"] = msp.add_line((dx + 700, 0), (dx + 700, 5))
        return ls

    for order in (("top", "in", "bot"), ("in", "top", "bot")):
        a, b = bar(0, ("in", "top", "bot")), bar(5000, order)
        src = [rp._make_item(e) for e in a.values()]
        pool = rp._Pool("*MODEL_SPACE", [rp._make_item(e) for e in b.values()], [1.0])
        f = rp.find_replicas(src, [pool], {})
        want = {(str(a[k].dxf.handle).upper(), str(b[k].dxf.handle).upper()) for k in a}
        assert f and {(x.upper(), y.upper()) for x, y in f[0]["pairs"]} == want


def test_mating_part_keeps_its_clearance():
    """Thanh giằng 1790.5 trong khung 1790: khung thành 1800 thì thanh 1800.5. Kích thước đo 1790.3 nhưng GHI 1790 thì là 1800."""
    import ezdxf
    from backend.services import autonomous_dwg_pipeline as pipe

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()

    def dim(length, dec):
        d = msp.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(length, 0), override={"dimdec": dec, "dimlfac": 1.0})
        d.render()
        return str(d.dimension.dxf.handle).upper()

    a, b, c = dim(1790.5, 2), dim(1790.3, 0), dim(1790, 2)
    batch = {"universal_dimension_edits": [{"target_dim_handle": h, "new_measurement": 1800.0} for h in (a, b, c)]}
    pipe._drop_value_mismatched_edits(doc, batch, "đổi từ 1790 thành 1800")
    assert [u["new_measurement"] for u in batch["universal_dimension_edits"]] == [1800.5, 1800.0, 1800.0]


def test_copied_views_of_one_sheet_stay_aligned():
    """Hai hình chiếu chép cùng một phép dời thì đổi y hệt nguồn; bản sao đơn ở hình lắp vẫn giữ điểm bám riêng."""
    from backend.services.part_replica_planner import _keep_views_aligned

    m = [1.0, 0.0, -3200.0, 0.0, 1.0, 0.0]
    op = lambda grp, mat: {"owner": "*MODEL_SPACE", "matrix": mat, "source_group": grp, "anchors": [[0, 0, 5.0]]}
    ops = [op("5.0", m), op("5.1", list(m)), op("5.0", [1.0, 0.0, 900.0, 0.0, 1.0, 40.0])]
    _keep_views_aligned(ops)
    assert ["anchors" in o for o in ops] == [False, False, True]


def test_hole_pitch_in_second_view_keeps_its_own_edit():
    """Bước lỗ 740 ghi ở hai hình chiếu cùng cụm: mỗi hình một lệnh, vì lỗ được dời theo từng kích thước."""
    import ezdxf
    from backend.services import autonomous_dwg_pipeline as pipe

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    hs, ds = [], []
    for y in (0, 200):
        hs += [str(msp.add_circle((x, y), 2.5).dxf.handle).upper() for x in (0, 740)]
        d = msp.add_linear_dim(base=(0, y + 20), p1=(0, y), p2=(740, y), override={"dimlfac": 1.0})
        d.render()
        ds.append(str(d.dimension.dxf.handle).upper())
    recs = [{"dims": [{"handle": h, "orientation": "Horizontal", "measurement": 740.0, "p1": (0, y), "p2": (740, y)}
                      for h, y in zip(ds, (0, 200))], "view_scope_map": {"V": hs}}]
    batch = {"universal_dimension_edits": [{"target_dim_handle": ds[0], "new_measurement": 750.0, "anchor_mode": "xline1",
                                            "scope_entity_handles": list(hs)}]}
    pipe._cover_missed_focus_dims(doc, batch, recs, {740.0: set(ds)}, lambda _r, _d: "V")
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == ds
