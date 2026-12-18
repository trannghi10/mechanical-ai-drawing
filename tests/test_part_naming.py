"""Tên tờ / tên chi tiết / tên sản phẩm lấy đúng từ khung tên (không gộp các chi tiết cùng họ khác quy cách)."""
from backend.services import drawing_understanding_service as dus
from cad.block_frames import extract_sheet_title

DOC = "9.1.08326(LEG6949)-ver03"
T_BAS45 = "Bas sắt 2x25.6x45mm (Chi Tiết 8 · 8.1.06759.002 · Tờ 01/02)"
T_BAS55 = "Bas sắt 2x25.6x55.6mm (8.1.07008.002 · Tờ 02/02)"
T_CUM = "Chân bàn sắt  571.5x60x30mm (Cụm 1 · 8.1.07013.009 · Tờ 01/05)"
T_PRODUCT = "Chân bàn sắt 571.5x60x30mm (9.1.08326 · Tờ 01/01)"
T_CARTON = "Tấm lót carton 5 lớp 7x340x572mm (Ct3 · 9.1.08326 · Tờ 01/01)"
T_TOPHOI = "Bản vẽ Tổ phôi (8.1.07011.002 · Tờ 01/01)"


def test_sheet_title_keeps_decimal_spec():
    sheet = {"id": "X", "texts": ["Sắt", "Bas sắt 2x25.6x45mm (Cắt laser)", "Chi tiết 8", "Số tờ: 01/02"],
             "source_codes": ["8.1.06759.002"]}
    assert extract_sheet_title(sheet).startswith("Bas sắt 2x25.6x45mm (")


def test_part_sheet_name_only_for_single_part_sheets():
    code = dus._product_code(DOC, [])
    assert code == "9.1.08326"
    assert dus._sheet_part_name(T_BAS45, code) == "Bas sắt 2x25.6x45mm"
    assert dus._sheet_part_name(T_BAS55, code) == "Bas sắt 2x25.6x55.6mm"
    assert dus._sheet_part_name(T_CARTON, code) == "Tấm lót carton 5 lớp 7x340x572mm"
    assert dus._sheet_part_name(T_CUM, code) == ""        # tờ cụm: nhiều chi tiết
    assert dus._sheet_part_name(T_PRODUCT, code) == ""    # tờ sản phẩm
    assert dus._sheet_part_name(T_TOPHOI, code) == ""     # tên chung chung, để AI đặt


def test_generic_titled_part_sheet_uses_spec_name_from_title_block():
    texts = ["Sắt", "- Vật tư: 3.1.00174 Sắt hộp chữ nhật rỗng 30x60x2x6000mm", "Sắt hộp 2x30x60x571.5mm (Cắt laser)"]
    assert dus._sheet_part_name(T_TOPHOI, "9.1.08326", texts) == "Sắt hộp 2x30x60x571.5mm"
    assert dus._sheet_part_name(T_TOPHOI, "9.1.08326", ["Sắt", "Ghi chú: cắt đẹp"]) == ""


def test_product_name_from_product_sheet_not_first_part():
    titles = [T_BAS45, T_BAS55, T_CUM, T_PRODUCT, T_CARTON]
    name = dus._product_name_from_titles(DOC, titles, ["Bas sắt 2x25.6x45mm (Cắt laser)", "Bas sắt"])
    assert name == "Chân bàn sắt 571.5x60x30mm"
    # Không có tờ sản phẩm -> tên AI đoán nhiều nhất
    assert dus._product_name_from_titles("abc", ["X (1.2.3)"], ["A", "B", "B"]) == "B"


def test_same_family_parts_are_not_merged():
    result = {
        "parts": [{"name": "Bas sắt", "aliases": ["bas"], "description": "", "material": "Sắt"},
                  {"name": "Xốp tấm", "aliases": [], "description": ""}],
        "views": [{"sheet": T_BAS45, "view_id": "V1", "parts": ["Bas sắt"]},
                  {"sheet": T_CUM, "view_id": "V2", "parts": ["Bas sắt"]}],
        "dimensions": [
            {"handle": "A", "sheet": T_BAS45, "part": "Bas sắt"},
            {"handle": "B", "sheet": T_BAS55, "part": "Bas sắt"},
            {"handle": "C", "sheet": T_CUM, "part": "Bas sắt"},
            {"handle": "D", "sheet": T_CARTON, "part": "Xốp tấm"},
        ],
    }
    dus._parts_from_part_sheets(result, "9.1.08326")
    by = {d["handle"]: d["part"] for d in result["dimensions"]}
    assert by == {"A": "Bas sắt 2x25.6x45mm", "B": "Bas sắt 2x25.6x55.6mm", "C": "Bas sắt",
                  "D": "Tấm lót carton 5 lớp 7x340x572mm"}
    parts = {p["name"]: p for p in result["parts"]}
    assert "Bas sắt" in parts["Bas sắt 2x25.6x45mm"]["aliases"]
    assert parts["Bas sắt 2x25.6x45mm"]["material"] == "Sắt"
    assert "Xốp tấm" not in parts["Tấm lót carton 5 lớp 7x340x572mm"]["aliases"]
    assert "Xốp tấm" not in parts
    assert result["views"][0]["parts"] == ["Bas sắt 2x25.6x45mm"]
