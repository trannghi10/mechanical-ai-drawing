"""Chat 'mở bản vẽ <mã>': tìm đúng file / đúng tờ theo mã đã có trong hệ thống."""
import json

from backend.services import document_lookup_service as lk


def _doc(root, doc_id, sheets=(), parts=()):
    d = root / doc_id
    d.mkdir()
    (d / "status.json").write_text(json.dumps({"filename": f"{doc_id}.dwg"}), encoding="utf-8")
    (d / "sheets-v3.json").write_text(json.dumps({"items": [{"id": i, "name": n} for i, n in sheets]}), encoding="utf-8")
    nodes = [{"code": c, "bom_occurrences": [{"description": desc, "sheet_ids": [sid]}]} for c, desc, sid in parts]
    (d / "part-graph-v1.json").write_text(json.dumps({"nodes": nodes}), encoding="utf-8")


def _setup(tmp_path, monkeypatch):
    _doc(tmp_path, "M05-05-0061", [("A1", "M05-06-0061 · JR · Brass lock"), ("A2", "M05-06-0061 · QT · Brass lock")])
    _doc(tmp_path, "9.1.08557(HW-09-417L-PBL-0191)-ver01", [("B1", "Khung sắt (8.1.07934.219 · Tờ 03/04)")],
         [("8.1.07932.003", "Mặt bàn sắt", "B1")])
    _doc(tmp_path, "9.1.06248(36D Bistrotable)-ver01")
    monkeypatch.setattr(lk.storage, "ROOT", tmp_path)


def test_open_by_file_code_partial_code_and_name(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    assert lk.find_documents("mở bản vẽ M05-05-0061")[0]["document_id"] == "M05-05-0061"
    assert lk.find_documents("mở HW-09-417L giúp mình")[0]["document_id"].startswith("9.1.08557")
    assert lk.find_documents("mở 9.1.08557")[0]["document_id"].startswith("9.1.08557")
    assert lk.find_documents("mở bàn Bistrotable")[0]["document_id"].startswith("9.1.06248")
    assert lk.find_documents("mở bản vẽ XYZ-999") == []


def test_open_by_sheet_or_part_code_returns_sheet(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    top = lk.find_documents("chuyển sang bản vẽ M05-06-0061 tờ QT")[0]
    assert (top["document_id"], top["sheet_id"]) == ("M05-05-0061", "A2")
    top = lk.find_documents("mở bản vẽ 8.1.07934.219")[0]
    assert top["sheet_id"] == "B1"
    top = lk.find_documents("mở chi tiết 8.1.07932.003")[0]
    assert top["document_id"].startswith("9.1.08557") and top["sheet_id"] == "B1"
