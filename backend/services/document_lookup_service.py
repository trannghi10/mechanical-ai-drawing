"""Tìm bản vẽ đã có trong hệ thống theo mã (mã file, mã tờ / mã sản phẩm trên khung tên, mã chi tiết trong bảng kê).

Dùng cho chat: người dùng nhắn "mở bản vẽ M05-05-0061" / "mở HW-09-417L" / "mở 8.1.07934.219" khi chưa chọn bản vẽ,
AI tự tìm đúng file (và đúng tờ nếu mã là của một tờ) để mở.
"""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.services import catalog_service as storage

_OPEN_WORDS = re.compile(
    r"\b(?:mo|open|xem|chuyen sang|chuyen qua|tim|load|hien thi|bat|lam viec voi|sua)\b"
)
_STOP = {
    "mo", "ban", "ve", "file", "cho", "minh", "toi", "giup", "voi", "di", "nhe", "open", "xem", "tim", "ma", "so",
    "chuyen", "sang", "qua", "hien", "thi", "lam", "viec", "dwg", "dxf", "cai", "nay", "kia", "do", "la", "co", "cua",
    "trong", "du", "an", "da", "tu", "truoc", "the", "nao", "duoc", "khong", "a", "ha", "ah", "vay", "len",
}


def _fold(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.lower().replace("đ", "d")


def _compact(text: str) -> str:
    return re.sub(r"[^0-9a-z]", "", _fold(text))


def extract_codes(text: str) -> List[str]:
    """Các cụm giống mã bản vẽ: có chữ số, thường có '.', '-' (M05-05-0061, 9.1.08557, HW-09-417L, 36D)."""
    out: List[str] = []
    for tok in re.findall(r"[A-Za-z0-9]+(?:[.\-_/][A-Za-z0-9]+)*", str(text or "")):
        if not re.search(r"\d", tok):
            continue
        if len(_compact(tok)) < 3 and not re.search(r"[.\-]", tok):
            continue
        if tok not in out:
            out.append(tok)
    return out


def wants_open(text: str) -> bool:
    return bool(_OPEN_WORDS.search(_fold(text)))


def _words(text: str) -> List[str]:
    return [w for w in re.findall(r"[0-9a-z]+", _fold(text)) if w not in _STOP and len(w) >= 2]


def _documents() -> List[Dict[str, Any]]:
    docs: List[Dict[str, Any]] = []
    root: Path = storage.ROOT
    if not root.is_dir():
        return docs
    for d in sorted(root.iterdir()):
        if not d.is_dir() or not (d / "status.json").is_file():
            continue
        try:
            status = json.loads((d / "status.json").read_text(encoding="utf-8"))
        except Exception:
            status = {}
        if status.get("auxiliary"):
            continue
        sheets: List[Dict[str, Any]] = []
        try:
            for it in json.loads((d / "sheets-v3.json").read_text(encoding="utf-8")).get("items") or []:
                if it.get("category") != "reference":
                    sheets.append({"id": str(it.get("id") or ""), "name": str(it.get("name") or "")})
        except Exception:
            pass
        parts: List[Dict[str, Any]] = []
        try:
            graph = json.loads((d / "part-graph-v1.json").read_text(encoding="utf-8"))
            for n in graph.get("nodes") or []:
                occ = [o for o in n.get("bom_occurrences") or [] if o.get("sheet_ids")]
                if occ:
                    parts.append({"code": str(n.get("code") or ""), "desc": str(occ[0].get("description") or ""),
                                  "sheet_id": (occ[0].get("sheet_ids") or [None])[0]})
        except Exception:
            pass
        docs.append({
            "document_id": d.name,
            "filename": str(status.get("filename") or status.get("name") or d.name),
            "sheets": sheets,
            "parts": parts,
        })
    return docs


def find_documents(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Bản vẽ khớp với mã / tên trong câu, điểm cao trước. Mỗi kết quả: document_id, filename, score, matched,
    sheet_id (nếu mã là của một tờ / chi tiết trong file), sheet_name."""
    codes = extract_codes(query)
    words = _words(query)
    results: List[Dict[str, Any]] = []
    for doc in _documents():
        best: Optional[Dict[str, Any]] = None

        def consider(score: float, matched: str, sheet_id: Optional[str] = None, sheet_name: str = "") -> None:
            nonlocal best
            if best is None or score > best["score"]:
                best = {"score": score, "matched": matched, "sheet_id": sheet_id, "sheet_name": sheet_name}

        doc_key = _compact(doc["document_id"]) + " " + _compact(doc["filename"])
        for code in codes:
            c = _compact(code)
            if not c:
                continue
            if c == _compact(doc["document_id"]) or c == _compact(Path(doc["filename"]).stem):
                consider(100, f"mã file {doc['document_id']}")
            elif len(c) >= 4 and c in doc_key:
                consider(90 + min(9, len(c) / 3), f"mã file {doc['document_id']}")
            code_words = set(_words(code))
            extra = [w for w in words if w not in code_words]
            for sh in doc["sheets"]:
                if len(c) >= 4 and c in _compact(sh["name"]):
                    # Từ khác trong câu (vd "tờ QT", "tờ 03") chọn đúng tờ khi nhiều tờ cùng mã
                    sh_words = set(_words(sh["name"]))
                    bonus = min(6, 3 * sum(1 for w in extra if w in sh_words))
                    consider(80 + min(9, len(c) / 3) + bonus, f"tờ {sh['name']}", sh["id"], sh["name"])
            for p in doc["parts"]:
                if len(c) >= 5 and c == _compact(p["code"]):
                    consider(70, f"chi tiết {p['code']} · {p['desc']}", p.get("sheet_id"), "")
        # Tên không có số (vd "Bistrotable", "Dauphine"): khớp theo từ
        if words and best is None:
            hay = set(_words(doc["document_id"] + " " + doc["filename"]))
            hit = [w for w in words if len(w) >= 4 and w in hay]
            if hit:
                consider(40 + 10 * len(hit), f"tên file chứa '{' '.join(hit)}'")
            else:
                for sh in doc["sheets"]:
                    sh_words = set(_words(sh["name"]))
                    hit = [w for w in words if len(w) >= 4 and w in sh_words]
                    if len(hit) >= 2:
                        consider(30 + 5 * len(hit), f"tờ {sh['name']}", sh["id"], sh["name"])
                        break
        if best:
            results.append({"document_id": doc["document_id"], "filename": doc["filename"], **best})
    results.sort(key=lambda r: -r["score"])
    if results and results[0]["score"] >= 90:
        top = results[0]["score"]
        results = [r for r in results if r["score"] >= top - 5]
    return results[:limit]


def list_documents_brief(limit: int = 30) -> List[Dict[str, str]]:
    return [{"document_id": d["document_id"], "filename": d["filename"]} for d in _documents()[:limit]]
