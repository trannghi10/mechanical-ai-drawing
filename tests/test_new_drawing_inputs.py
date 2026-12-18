"""Bản vẽ mới, chưa từng gặp: kích thước vẽ rời (đã Explode / file sinh từ phần mềm khác) và câu yêu cầu tương đối."""
import ezdxf

from cad.loose_dimensions import find_loose_dimensions, normalize_loose


def _open_arrow(msp, tip, direction, size=2.5, as_polyline=False):
    dx, dy = direction
    nx, ny = -dy, dx
    back = (tip[0] - dx * size, tip[1] - dy * size)
    a = (back[0] + nx * size * 0.35, back[1] + ny * size * 0.35)
    b = (back[0] - nx * size * 0.35, back[1] - ny * size * 0.35)
    if as_polyline:
        msp.add_lwpolyline([a, tip, b], dxfattribs={"layer": "DIM"})
    else:
        msp.add_line(tip, a, dxfattribs={"layer": "DIM"})
        msp.add_line(tip, b, dxfattribs={"layer": "DIM"})


def _plate_with_loose_dims(as_polyline: bool):
    doc = ezdxf.new()
    msp = doc.modelspace()
    # tấm 200 x 80 vẽ tỉ lệ 1:2 (100 x 40 trên bản vẽ)
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 40), (0, 40)], close=True, dxfattribs={"layer": "OBJECT"})
    # chiều dài 200: đường kích thước y = -10, đường dóng từ hình xuống
    msp.add_line((0, -10), (100, -10), dxfattribs={"layer": "DIM"})
    _open_arrow(msp, (0, -10), (-1, 0), as_polyline=as_polyline)
    _open_arrow(msp, (100, -10), (1, 0), as_polyline=as_polyline)
    msp.add_line((0, -2), (0, -12), dxfattribs={"layer": "DIM"})
    msp.add_line((100, -2), (100, -12), dxfattribs={"layer": "DIM"})
    msp.add_text("200", height=2.5, dxfattribs={"layer": "DIM", "insert": (46, -8.5)})
    # chiều cao 80: đường kích thước x = 110, không đường dóng (bám tới hình)
    msp.add_line((110, 0), (110, 40), dxfattribs={"layer": "DIM"})
    _open_arrow(msp, (110, 0), (0, -1), as_polyline=as_polyline)
    _open_arrow(msp, (110, 40), (0, 1), as_polyline=as_polyline)
    msp.add_text("H=80", height=2.5, dxfattribs={"layer": "DIM", "insert": (111.5, 18), "rotation": 90})
    # bóng số / mã chi tiết không phải kích thước
    msp.add_text("A01", height=2.5, dxfattribs={"layer": "DIM", "insert": (150, 60)})
    return doc


def test_loose_dimensions_rebuilt_with_scale_and_prefix():
    for as_polyline in (False, True):
        doc = _plate_with_loose_dims(as_polyline)
        dims = find_loose_dimensions(doc, doc.modelspace())
        got = sorted((d["text"], round(d["value"] / abs((d["p2"][0] - d["p1"][0]) or (d["p2"][1] - d["p1"][1])), 3))
                     for d in dims)
        assert got == [("200", 2.0), ("H=80", 2.0)], got
        rep = normalize_loose(doc)
        assert rep["dimensions"] == 2
        real = list(doc.modelspace().query("DIMENSION"))
        assert len(real) == 2
        for dm in real:
            # chân bám đúng hình (100 x 40 trên bản vẽ), số ghi giữ nguyên nhờ DIMLFAC = 2
            meas = round(dm.get_measurement(), 3)
            assert (dm.dxf.text, meas) in (("<>", 100.0), ("H=<>", 40.0))
            assert abs(float(dm.override().get("dimlfac")) - 2.0) < 1e-6
        # nét cũ của kích thước đã bị xóa, hình chi tiết còn nguyên
        assert len(doc.modelspace().query('LWPOLYLINE[layer=="OBJECT"]')) == 1
        assert not any(t.dxf.text in ("200", "H=80") for t in doc.modelspace().query("TEXT"))


def test_axis_word_wins_over_part_name():
    from backend.services.intent_service import extract_axis

    assert extract_axis("tấm đế dài thêm 10mm") == "dai"
    assert extract_axis("tăng chiều cao tấm đế lên 750") == "doc"
    assert extract_axis("tấm dày thêm 2mm") == "day"
    assert extract_axis("đổi tôn 2 ly") == "day"


def test_relative_length_without_verb_targets_overall_length():
    from backend.services.dwg_constraint_solver import resolve_request_transitions

    dims = [{"handle": "A", "measurement": 915.0, "orientation": "Horizontal", "view_id": "V1"}]
    dims += [{"handle": f"B{i}", "measurement": 325.0, "orientation": "Horizontal", "view_id": f"V{i}"} for i in range(4)]
    dims += [{"handle": "C", "measurement": 720.0, "orientation": "Vertical", "view_id": "V1"}]
    out = resolve_request_transitions("tấm đế dài thêm 10mm", candidate_dims=dims)
    assert [(o["old"], o["new"]) for o in out] == [(915.0, 925.0)]
    out = resolve_request_transitions("tấm đế ngắn đi 15mm", candidate_dims=dims)
    assert [(o["old"], o["new"]) for o in out] == [(915.0, 900.0)]
    out = resolve_request_transitions("tấm đế cao thêm 20mm", candidate_dims=dims)
    assert [(o["old"], o["new"]) for o in out] == [(720.0, 740.0)]


def test_half_span_needs_geometric_half_not_coincidence():
    """Bàn 1200 x 600: 600 chỉ tình cờ bằng nửa 1200 (khác phương) -> không phải nửa khoảng."""
    from backend.services.dwg_constraint_solver import _is_geometric_half

    full = {"measurement": 1200.0, "orientation": "Horizontal", "p1": [0.0, 0.0], "p2": [1200.0, 0.0]}
    other_dir = {"measurement": 600.0, "orientation": "Vertical", "p1": [0.0, 0.0], "p2": [0.0, 600.0]}
    assert not _is_geometric_half([full, other_dir], 600.0, 1200.0)
    real_half = {"measurement": 600.0, "orientation": "Horizontal", "p1": [0.0, 10.0], "p2": [600.0, 10.0]}
    assert _is_geometric_half([full, real_half], 600.0, 1200.0)


def test_scope_keeps_only_views_at_same_scale():
    """Một khung có 2 hình chiếu khác tỉ lệ: kéo giãn hình 1:1 không được chạm hình 1:2 bên cạnh."""
    from backend.services.autonomous_dwg_pipeline import _drop_other_scale_clusters

    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    a = [msp.add_line((0, 0), (100, 0)), msp.add_line((100, 0), (100, 50)),
         msp.add_line((100, 50), (0, 50)), msp.add_line((0, 50), (0, 0))]
    b = [msp.add_line((300, 0), (350, 0)), msp.add_line((350, 0), (350, 25)),
         msp.add_line((350, 25), (300, 25)), msp.add_line((300, 25), (300, 0))]
    d1 = msp.add_linear_dim(base=(50, -10), p1=(0, 0), p2=(100, 0)).render()
    d2 = msp.add_linear_dim(base=(325, -10), p1=(300, 0), p2=(350, 0), override={"dimlfac": 2.0}).render()
    scope = [e.dxf.handle for e in a + b]
    kept = _drop_other_scale_clusters(doc, d1.dimension.dxf.handle, scope)
    assert set(kept) == {e.dxf.handle for e in a}
    assert d2.dimension.dxf.handle not in kept

def test_ambiguous_relative_request_asks_instead_of_guessing():
    import pytest
    from backend.services.autonomous_dwg_pipeline import RequestValueNotFound, _raise_if_ambiguous_relative

    with pytest.raises(RequestValueNotFound):
        _raise_if_ambiguous_relative("__khong_co__", "tăng chiều dài thêm 50mm")
    # có số cũ rõ ràng hoặc không phải yêu cầu tương đối: không hỏi lại
    _raise_if_ambiguous_relative("__khong_co__", "đổi 915 thành 925")
    _raise_if_ambiguous_relative("__khong_co__", "đổi màu khung tên")