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
