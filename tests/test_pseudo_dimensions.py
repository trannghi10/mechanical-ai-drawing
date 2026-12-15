"""Bản vẽ xuất từ phần mềm khác: kích thước là khối nét + mũi tên + chữ trên layout giấy -> dựng lại DIMENSION thật."""
import ezdxf

from cad.pseudo_dimensions import find_pseudo_dimensions, normalize_document


def _sheet():
    doc = ezdxf.new()
    msp = doc.modelspace()
    k = 4.0  # Model = giấy x 4 (hình chiếu tỉ lệ 1:4)
    paper_rect = [((10, 10), (35, 10)), ((35, 10), (35, 22.5)), ((35, 22.5), (10, 22.5)), ((10, 22.5), (10, 10))]
    lay = doc.layouts.new("Sheet")
    for a, b in paper_rect:
        lay.add_line(a, b)
        msp.add_line((a[0] * k, a[1] * k), (b[0] * k, b[1] * k))
    # kích thước giả "100" đo cạnh dưới (25 trên giấy), đường kích thước ở y=5, mũi tên hướng vào trong
    blk = doc.blocks.new("2dTransSymbol1")
    blk.add_line((10, 5), (35, 5))
    blk.add_line((10, 10), (10, 3))
    blk.add_line((35, 10), (35, 3))
    blk.add_solid([(10, 5), (11, 5.25), (11, 4.75)])
    blk.add_solid([(35, 5), (34, 4.75), (34, 5.25)])
    blk.add_mtext("100", dxfattribs={"insert": (21, 6.5), "char_height": 2.0})
    lay.add_blockref("2dTransSymbol1", (0, 0))
    lay.add_mtext("Material SS", dxfattribs={"insert": (5, 40)})
    return doc, lay


def test_pseudo_dimension_block_is_read():
    doc, lay = _sheet()
    dims = find_pseudo_dimensions(doc, lay)
    assert len(dims) == 1
    d = dims[0]
    assert d["value"] == 100 and abs(d["angle"]) < 1e-6
    assert {d["p1"], d["p2"]} == {(10.0, 10.0), (35.0, 10.0)}


def test_normalize_rebuilds_real_dimension_in_model():
    doc, lay = _sheet()
    rep = normalize_document(doc)
    assert rep["dimensions"] == 1
    dims = list(doc.modelspace().query("DIMENSION"))
    assert len(dims) == 1
    dim = dims[0]
    lfac = dim.override().get("dimlfac") or 1.0
    assert abs(dim.get_measurement() * lfac - 100.0) < 1e-6 and abs(lfac - 1.0) < 1e-6  # đo hình tỉ lệ thật
    assert abs(dim.dxf.actual_measurement - 100.0) < 1e-6  # -1 làm AutoCAD sập khi đọc kích thước
    # giấy: hết hình trùng và khối kích thước giả, còn ghi chú chữ + khung nhìn hiện Model tỉ lệ 1:4
    assert not lay.query("LINE") and not lay.query("INSERT")
    assert len(lay.query("MTEXT")) == 1
    vps = [v for v in lay.query("VIEWPORT") if v.dxf.get("id", 2) != 1]
    assert vps and abs(vps[0].dxf.view_height / vps[0].dxf.height - 4.0) < 1e-6
    # chạy lại không làm gì thêm
    assert normalize_document(doc)["dimensions"] == 0
