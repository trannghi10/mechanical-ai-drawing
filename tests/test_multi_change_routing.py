"""Câu yêu cầu nhiều thay đổi có chữ "vật liệu": đổi độ dày vật liệu là sửa hình, không phải chỉ đổi tên vật liệu."""
from backend.services.change_service import _should_skip_autonomous_zero_shot


def test_material_thickness_change_goes_to_geometry_editor():
    req = ("thay đổi kích thước chiều cao tổng thể sản phẩm từ 724 mm thành 700mm ,"
           "Tất cả vật liệu sắt tấm cắt lazer đổi từ 1.5 mm thành 1mm")
    assert _should_skip_autonomous_zero_shot(req) is False
    assert _should_skip_autonomous_zero_shot("vật liệu tấm đế dày 3 thành 2.5") is False
    # đổi độ dày nhưng ý định bị đoán là "material": vẫn phải sửa hình
    assert _should_skip_autonomous_zero_shot("vật liệu 1.5 thành 1", {"category": "material"}) is False


def test_material_name_change_stays_metadata_only():
    assert _should_skip_autonomous_zero_shot("đổi vật liệu SS400 thành SUS304") is True
    assert _should_skip_autonomous_zero_shot("đổi vật liệu thành inox") is True
    assert _should_skip_autonomous_zero_shot("đổi vật liệu thành inox", {"category": "material"}) is True
    assert _should_skip_autonomous_zero_shot("số lượng 2 thành 4") is True
