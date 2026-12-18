"""AI quan sát trước bản vẽ: khóa đặc trưng bằng hình học và khoanh vùng yêu cầu theo tên chi tiết."""
from backend.services import drawing_understanding_service as du


def _dim(h, view, val, lo, hi, part="Thân khóa", feature="", keywords=()):
    return {
        "handle": h, "view_id": view, "value": val, "orientation": "vertical",
        "_ext": [[0.0, lo], [0.0, hi]], "part": part, "feature": feature, "keywords": list(keywords),
    }


def test_same_value_at_bottom_and_top_are_different_features_in_every_view():
    dims = [
        _dim("A1", "V1", 2.5, 0.0, 2.5), _dim("A2", "V1", 2.5, 11.5, 14.0), _dim("A3", "V1", 9.0, 2.5, 11.5),
        _dim("B1", "V2", 2.5, 100.0, 102.5), _dim("B2", "V2", 2.5, 111.5, 114.0),
        _dim("B3", "V2", 2.5, 100.0, 102.5),  # kích thước lặp lại cùng khoảng đo -> cùng đặc trưng
    ]
    du.assign_feature_groups(dims)
    g = {d["handle"]: d["group"] for d in dims}
    assert g["A1"] == g["B1"] == g["B3"]
    assert g["A2"] == g["B2"]
    assert g["A1"] != g["A2"]
    assert g["A3"] == "V|9|0/1"


def _und(monkeypatch):
    und = {
        "status": "ready",
        "parts": [{"name": "Thân khóa", "aliases": ["thân"]}, {"name": "Núm vặn", "aliases": ["núm"]}],
        "dimensions": [
            {"handle": "A1", "value": 2.5, "part": "Thân khóa", "feature": "độ dày tấm đế", "keywords": ["tấm đế", "đế"]},
            {"handle": "B1", "value": 2.5, "part": "Thân khóa", "feature": "độ dày tấm đế", "keywords": ["tấm đế", "đế"]},
            {"handle": "A2", "value": 2.5, "part": "Thân khóa", "feature": "độ dày gờ bậc trên", "keywords": ["gờ", "tai"]},
            {"handle": "N1", "value": 7.0, "part": "Núm vặn", "feature": "chiều cao mũ núm", "keywords": ["mũ núm"]},
            {"handle": "T1", "value": 7.0, "part": "Thân khóa", "feature": "khoảng cách lỗ", "keywords": ["lỗ"]},
        ],
    }
    monkeypatch.setattr(du, "ready_understanding", lambda _doc: und)


def test_focus_by_feature_name(monkeypatch):
    _und(monkeypatch)
    assert du.focus_for_request("X", "đổi 2.5 thành 4 ở tấm đế") == {2.5: {"A1", "B1"}}
    assert du.focus_for_request("X", "đổi 2.5 thành 3 phần tai") == {2.5: {"A2"}}


def test_focus_by_part_name_and_no_focus_without_name(monkeypatch):
    _und(monkeypatch)
    assert du.focus_for_request("X", "đổi 7 thành 8 ở núm vặn") == {7.0: {"N1"}}
    assert du.focus_for_request("X", "đổi 2.5 thành 3, 9 thành 10") == {}


def test_focus_uses_current_values_of_opened_revision(monkeypatch):
    _und(monkeypatch)
    # Bản đang mở đã đổi đế 2.5 -> 4: "đổi 4 thành 5 ở đế" vẫn tìm đúng kích thước đế
    cur = {"A1": 4.0, "B1": 4.0, "A2": 2.5}
    assert du.focus_for_request("X", "đổi 4 thành 5 ở tấm đế", cur) == {4.0: {"A1", "B1"}}


def test_same_value_in_different_chains_are_different_features():
    """9 trong chuỗi 2.5+9+2.5 (tờ JR) khác 9 trong chuỗi 3+9 của tờ QT dù cùng giá trị, cùng thứ hạng."""
    dims = [
        _dim("J1", "V1", 2.5, 0.0, 2.5), _dim("J2", "V1", 9.0, 2.5, 11.5), _dim("J3", "V1", 2.5, 11.5, 14.0),
        _dim("K1", "V2", 2.5, 50.0, 52.5), _dim("K2", "V2", 9.0, 52.5, 61.5),
        _dim("Q1", "V3", 3.0, 0.0, 3.0), _dim("Q2", "V3", 9.0, 3.0, 12.0),
    ]
    du.assign_feature_groups(dims)
    g = {d["handle"]: d["group"] for d in dims}
    assert g["J2"] == g["K2"]
    assert g["Q2"] != g["J2"]
