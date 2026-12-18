"""Yêu cầu đổi nhiều chi tiết một lúc: đọc đủ mọi cặp số, mỗi cặp gắn đúng mệnh đề (tên chi tiết) của nó."""
import re

import pytest

from backend.services.cad_chat_service import _extract_pairs
from backend.services.drawing_understanding_service import _clause_for_pair, _clauses_for_pair, _norm
from backend.services.dwg_constraint_solver import parse_explicit_transitions

CASES = [
    ("đổi 30 thành 31 ở chiều cao đoạn đỉnh, 334 thành 333 ở thân và 16,5 thành 17",
     [(30, 31), (334, 333), (16.5, 17)]),
    ("chiều cao đoạn đỉnh từ 30 lên 31; thân 334 xuống 333", [(30, 31), (334, 333)]),
    ("chiều cao đoạn đỉnh 30 => 31, thân 334=>333", [(30, 31), (334, 333)]),
    ("đoạn đỉnh 30→31 thân 334→333 đế 14.5→15", [(30, 31), (334, 333), (14.5, 15)]),
    ("tăng chiều cao đoạn đỉnh từ 30 lên 31 và giảm thân từ 334 còn 333", [(30, 31), (334, 333)]),
    ("thay 30 bằng 31, thay 334 bằng 333", [(30, 31), (334, 333)]),
    ("chiều cao đoạn đỉnh = 31 (đang 30), thân 333 (đang 334)", [(30, 31), (334, 333)]),
    ("đổi 30x60 thành 31x61", [(30, 31), (60, 61)]),
    ("1. đổi 30 thành 31 ở đoạn đỉnh\n2. đổi 334 thành 333 ở thân\n3. đổi 14,5 thành 15",
     [(30, 31), (334, 333), (14.5, 15)]),
]


@pytest.mark.parametrize("req,expected", CASES)
def test_all_pairs_are_read(req, expected):
    got = [(p["old"], p["new"]) for p in _extract_pairs(req)]
    assert got == [(float(a), float(b)) for a, b in expected]
    planner = sorted({(t["old"], t["new"]) for t in parse_explicit_transitions(req)})
    assert planner == sorted((float(a), float(b)) for a, b in expected)


def test_bang_is_not_a_change_verb_without_thay():
    assert _extract_pairs("lỗ 10 bằng 2 vít M5") == []


@pytest.mark.parametrize("req,clauses", [
    ("đổi 30 thành 31 ở đoạn đỉnh rồi đổi 334 thành 333 ở thân, sau đó 14.5 thành 15",
     {30: "doan dinh", 334: "than"}),
    ("đoạn đỉnh 30→31 thân 334→333 đế 14.5→15", {30: "doan dinh", 334: "than", 14.5: "de"}),
    ("đổi 30 thành 31 ở đoạn đỉnh đổi 334 thành 333 ở thân", {30: "doan dinh", 334: "than"}),
    ("chiều cao đoạn đỉnh từ 30 lên 31. Đổi thân 334 xuống 333.", {30: "doan dinh", 334: "than"}),
    ("chiều cao đoạn đỉnh = 31 (đang 30), thân 333 (đang 334)", {30: "doan dinh", 334: "than"}),
])
def test_each_pair_gets_its_own_clause(req, clauses):
    n = _norm(req)
    pairs = {p["old"]: p["new"] for p in _extract_pairs(req)}
    for old, word in clauses.items():
        c = _clause_for_pair(n, float(old), pairs[float(old)])
        assert word in c
        others = [w for o, w in clauses.items() if o != old and w not in word]
        assert not any(re.search(rf"\b{w}\b", c) for w in others), (old, c)


@pytest.mark.parametrize("req,words", [
    ("đổi 30 thành 31 ở chiều cao đoạn đỉnh, đổi 30 thành 31 ở khoảng cách từ mép đến vị trí định vị và "
     "đổi 30 thành 31 ở khoảng cách đoạn đầu cánh trên", ["doan dinh", "vi tri dinh vi", "dau canh tren"]),
    ("1. Độ dày mép khung 5 -> 5.5\n2. Chiều cao tiết diện C-C từ 10 lên 11\n3. Khoảng cách mép trái đến chân 10 => 11",
     ["tiet dien", "mep trai"]),
])
def test_same_pair_in_several_clauses_keeps_every_clause(req, words):
    """Cùng một cặp số nêu cho nhiều chi tiết: mọi mệnh đề đều được khoanh vùng (trước đây chỉ mệnh đề đầu -> sót)."""
    n = _norm(req)
    pair = next(p for p in _extract_pairs(req) if any(w in _clause_for_pair(n, p["old"], p["new"]) for w in words))
    got = _clauses_for_pair(n, pair["old"], pair["new"])
    for w in words:
        assert any(w in c for c in got), (w, got)
