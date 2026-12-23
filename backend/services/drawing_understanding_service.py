"""AI quan sát trước bản vẽ: hiểu mỗi hình chiếu là chi tiết/bộ phận nào và mỗi kích thước đo cái gì.

Khi file được mở, mỗi tờ được render thành ảnh có gắn nhãn [V_i] (hình chiếu) và [D_j:giá trị] (kích thước).
Gemini Vision xem ảnh cùng bảng nhãn và trả về: tên sản phẩm, các chi tiết, mỗi hình chiếu thể hiện gì, mỗi kích
thước thuộc chi tiết nào và đo đặc trưng gì (vd "độ dày tấm đế"), kèm từ khóa người dùng hay gọi ("đế", "chân móc").

Kết quả lưu theo file nguồn (understanding-v1.json) và được dùng để:
  * khung chat trả lời đúng chi tiết / kích thước;
  * pipeline sửa chỉ đúng kích thước của chi tiết mà người dùng nêu tên (vd "đổi 2.5 thành 4 ở tấm đế").
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Callable, Any, Dict, List, Optional, Set

import httpx

from backend.services import catalog_service as storage

logger = logging.getLogger(__name__)

VERSION = 4
SHOWN_VALUES = "shown6"  # 'value' = số ghi trên bản vẽ (góc theo độ, nhân DIMLFAC) + 'kind' (linear/angle/radius/diameter)
_LOCK = threading.RLock()
_ACTIVE: Set[str] = set()


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.lower().replace("đ", "d")).strip()


def _path(document_id: str) -> Path:
    return storage.folder(document_id) / "understanding-v1.json"


def _source_key(document_id: str) -> Optional[str]:
    src = storage.source_dxf(document_id)
    if not src.is_file():
        return None
    st = src.stat()
    return f"v{VERSION}:{st.st_size}:{int(st.st_mtime)}"


def _write(document_id: str, data: Dict[str, Any]) -> None:
    p = _path(document_id)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def read(document_id: str) -> Dict[str, Any]:
    """Trạng thái + kết quả đã lưu (status: missing | running | ready | failed | stale)."""
    key = _source_key(document_id)
    p = _path(document_id)
    if not p.is_file():
        return {"status": "running" if document_id in _ACTIVE else "missing"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "missing"}
    if data.get("key") != key:
        return {"status": "running" if document_id in _ACTIVE else "stale"}
    if data.get("status") == "ready" and data.get("values") != SHOWN_VALUES:
        try:
            if _apply_shown_values(document_id, data):
                _write(document_id, data)
        except Exception as err:
            logger.warning("Shown-value upgrade skipped (%s): %s", document_id, err)
    if data.get("status") == "running" and document_id not in _ACTIVE:
        data["status"] = "failed"
        data["message"] = "Server khởi động lại khi AI đang quan sát bản vẽ; hãy chạy lại."
    return data


def ready_understanding(document_id: str) -> Optional[Dict[str, Any]]:
    try:
        data = read(document_id)
    except Exception:
        return None
    if data.get("status") != "ready":
        return None
    _join_same_feature(data.get("dimensions") or [])
    return data


_NEUTRAL_WORDS = {"tren", "tong", "the", "bao", "toan", "bo", "chung", "cua", "chinh", "khoan"}


def _join_same_feature(dims: List[Dict[str, Any]]) -> None:
    """Tờ lắp ráp và tờ chi tiết cùng ghi một số đo của một chi tiết nhưng chuỗi kích thước quanh nó khác nhau nên bị tách
    nhóm, và AI đặt tên hơi khác ("chiều dài tổng thể mặt bàn" / "... mặt bàn trên"). Cùng chi tiết, cùng phương, cùng giá
    trị, một tên duy nhất trong mỗi hình, tên chỉ khác những từ không phân biệt được đặc trưng -> nối lại thành một nhóm.
    Các tờ khác tỉ lệ cũng được nối. Đường kính ghi bằng kích thước thẳng: ngang hay đứng đều là một; AI hay gọi nhầm nó là bán
    kính (bán kính không thể bằng đường kính của cùng một vật tròn)."""
    def words(s: Any) -> Set[str]:
        t = re.sub(r"\((?:hinh chieu[^)]*|nhin [^)]*|ngang|dung|dung sai)\)", " ", _norm(str(s or "")))
        return set(re.findall(r"[a-z0-9]+", re.sub(r"\b(?:duong|ban) kinh\b", "dkinh", t)))

    buckets: Dict[tuple, Dict[str, List[Dict[str, Any]]]] = {}
    for d in dims:
        g = str(d.get("group") or "")
        if g and d.get("part") and d.get("feature"):
            w = words(d["feature"])
            ori = "tron" if "dkinh" in w and d.get("kind") == "linear" else g[:1]
            buckets.setdefault((ori, round(float(d.get("value") or 0.0), 2), _norm(d["part"]), d.get("kind")), {}).setdefault(g, []).append(d)
    for (_, _, part, _), groups in buckets.items():
        # Một hình có hai chỗ cùng giá trị mang tên khác nhau (tấm đế / tấm đỉnh): không đoán, giữ nguyên
        names_in_view: Dict[Any, Set[str]] = {}
        for members in groups.values():
            for m in members:
                names_in_view.setdefault(m.get("view_id"), set()).add(" ".join(sorted(words(m["feature"]) - _NEUTRAL_WORDS)))
        if len(groups) < 2 or any(len(v) > 1 for v in names_in_view.values()):
            continue
        kept: List[List[Dict[str, Any]]] = []
        for _, members in sorted(groups.items(), key=lambda kv: (len(kv[0]), kv[0])):
            w = words(members[0].get("feature"))
            host = next((k for k in kept if w and (w ^ words(k[0].get("feature"))) <= _NEUTRAL_WORDS | words(part)), None)
            if host is None:
                kept.append(members)
                continue
            names = [n for n in dict.fromkeys(str(m.get("feature") or "") for m in host + members) if n]
            kws = list(dict.fromkeys(names + [k for m in host + members for k in m.get("keywords") or []]))
            for m in members:
                m["group"] = host[0]["group"]
                m["feature"] = host[0]["feature"]
            host.extend(members)
            for m in host:
                m["keywords"] = kws


def _dim_kind(e: Any) -> str:
    t = int(e.dxf.get("dimtype", 0)) & 7
    kind = {2: "angle", 5: "angle", 3: "diameter", 4: "radius"}.get(t, "linear")
    if kind == "linear":
        # kích thước thẳng ghi "%%C<>" / "Ø<>" là đường kính (lỗ, trục) nhìn từ cạnh
        txt = str(e.dxf.get("text", "") or "").upper()
        if "%%C" in txt or "Ø" in txt or "∅" in txt:
            kind = "diameter"
    return kind


def _angle_text_value(doc: Any, e: Any) -> Optional[float]:
    """Số độ ghi trên bản vẽ: chữ ghi đè (vd '90%%D'), không có thì chữ trong khối hình của kích thước."""
    texts = []
    ov = str(e.dxf.get("text") or "")
    if ov and ov.strip() not in ("<>", " "):
        texts.append(ov.replace("<>", ""))
    try:
        blk = doc.blocks.get(e.dxf.geometry) if e.dxf.hasattr("geometry") else None
        for t in (blk.query("MTEXT TEXT") if blk is not None else []):
            texts.append(t.plain_text() if t.dxftype() == "MTEXT" else str(t.dxf.text or ""))
    except Exception:
        pass
    for t in texts:
        mt = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:°|%%[dD]|\\U\+00B0)", t) or re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*", t)
        if mt:
            v = float(mt.group(1).replace(",", "."))
            if 0 < v <= 360:
                return v
    return None


def _shown_value(doc: Any, handle: str) -> Optional[float]:
    """Giá trị kích thước như bản vẽ ghi: góc tính bằng độ; dài/bán kính = số đo × DIMLFAC (hình chi tiết tỉ lệ)."""
    try:
        e = doc.entitydb.get(str(handle).upper())
        if e is None or e.dxftype() != "DIMENSION":
            return None
        m = e.get_measurement()
        if hasattr(m, "x"):
            return None
        m = float(m)
        if _dim_kind(e) == "angle":
            shown = _angle_text_value(doc, e)
            return round(shown if shown is not None else m, 4)
        ov_num = _numeric_override(e) if m >= 0.1 else None  # kích thước suy biến (đo ~0) giữ như cũ
        if ov_num is not None:
            return round(ov_num, 4)
        st = doc.dimstyles.get(e.dxf.get("dimstyle", "Standard"))
        lv = e.override().get("dimlfac")
        lfac = float(lv if lv is not None else (st.dxf.get("dimlfac", 1.0) if st is not None else 1.0)) or 1.0
        return round(m * lfac, 4)
    except Exception:
        return None


def _numeric_override(e: Any) -> Optional[float]:
    """Chữ ghi đè thuần một con số (vd nét vẽ dài 3 nhưng người vẽ gõ "1.5"): người đọc bản vẽ thấy và nói số đó."""
    import re as _re
    txt = str(e.dxf.get("text") or "").strip()
    if not txt or "<>" in txt:
        return None
    plain = _re.sub(r"\\[A-Za-z][^;\\]*;|[{}]", "", txt)
    plain = _re.sub(r"(?i)%%[cdp]|[ØøR]", "", plain).strip().replace(",", ".")
    if not _re.fullmatch(r"\d+(?:\.\d+)?", plain):
        return None
    v = float(plain)
    return v if v > 0 else None


def _apply_shown_values(document_id: str, data: Dict[str, Any], doc: Any = None) -> bool:
    """Đổi 'value' của mọi kích thước sang số ghi trên bản vẽ (một lần cho mỗi kết quả quan sát)."""
    if data.get("values") == SHOWN_VALUES:
        return False
    if doc is None:
        import ezdxf
        src = storage.source_dxf(document_id)
        if not src.is_file():
            return False
        doc = ezdxf.readfile(str(src))
    for d in data.get("dimensions") or []:
        v = _shown_value(doc, d.get("handle") or "")
        if v is not None:
            d["value"] = v
        try:
            d["kind"] = _dim_kind(doc.entitydb.get(str(d.get("handle") or "").upper()))
        except Exception:
            pass
    data["values"] = SHOWN_VALUES
    return True


ANGLE_EDIT_NOTE = (
    "Yêu cầu này là sửa KÍCH THƯỚC GÓC ({feat} {old:g}°). AI hiện chưa tự sửa góc an toàn (xoay các phần liên quan "
    "quanh tâm góc), nên chưa thay đổi gì trên bản vẽ. Bạn có thể yêu cầu sửa các kích thước dài / bán kính / đường kính, "
    "hoặc sửa góc trực tiếp trong AutoCAD."
)


def angle_edit_message(document_id: str, request_text: str) -> Optional[str]:
    """Thông báo dừng khi cặp 'A thành B' của yêu cầu chỉ trỏ tới kích thước góc (chưa hỗ trợ sửa góc)."""
    und = ready_understanding(document_id)
    if not und:
        return None
    dims = und.get("dimensions") or []
    by_h = {str(d.get("handle") or "").upper(): d for d in dims}
    focus = focus_for_request(document_id, request_text)
    try:
        from backend.services.cad_chat_service import _extract_pairs
        pairs = _extract_pairs(request_text)
    except Exception:
        pairs = []
    for pair in pairs:
        old = float(pair["old"])
        hs = focus.get(old) or {h for h, d in by_h.items() if abs(float(d.get("value") or 0) - old) <= 0.05}
        kinds = {by_h[h].get("kind") for h in hs if h in by_h}
        mentions_angle = "°" in request_text or re.search(r"\bgoc\b", _norm(request_text))
        if hs and kinds == {"angle"} and (focus.get(old) or mentions_angle):
            feat = next((by_h[h].get("feature") for h in hs if by_h[h].get("feature")), "góc")
            return ANGLE_EDIT_NOTE.format(feat=feat, old=old)
    return None


def submit(document_id: str, force: bool = False) -> Dict[str, Any]:
    """Chạy nền (một lần cho mỗi file nguồn). Gọi lại khi đang chạy / đã xong thì chỉ trả trạng thái."""
    cur = read(document_id)
    # "running" mà không có luồng nào đang chạy trong tiến trình này = job đã mất khi server khởi động lại: chạy lại
    stale = cur.get("status") == "running" and document_id not in _ACTIVE
    if not force and not stale and cur.get("status") in ("ready", "running"):
        return cur
    key = _source_key(document_id)
    if not key:
        raise ValueError("File chưa được chuyển đổi xong; chưa thể cho AI quan sát.")
    with _LOCK:
        if document_id in _ACTIVE:
            return {"status": "running"}
        _ACTIVE.add(document_id)
    started = time.time()
    _write(document_id, {"status": "running", "key": key, "started_at": started,
                         "message": "AI đang quan sát các tờ bản vẽ…"})

    def _run() -> None:
        try:
            def _progress(msg: str) -> None:
                _write(document_id, {"status": "running", "key": key, "started_at": started, "message": msg})

            result = build(document_id, _progress)
            result.update(status="ready", key=key, finished_at=time.time())
            _write(document_id, result)
        except Exception as err:  # pragma: no cover - logged, surfaced as failed
            logger.warning("Drawing understanding failed (%s): %s", document_id, err)
            _write(document_id, {"status": "failed", "key": key, "finished_at": time.time(),
                                 "message": f"AI chưa quan sát xong bản vẽ: {err}"})
        finally:
            with _LOCK:
                _ACTIVE.discard(document_id)

    threading.Thread(target=_run, name=f"understand-{document_id}", daemon=True).start()
    return {"status": "running"}


# ---------------------------------------------------------------------------
# Quan sát bằng Vision AI
# ---------------------------------------------------------------------------

_SYSTEM = (
    "Bạn là kỹ sư cơ khí đọc bản vẽ kỹ thuật 2D. Ảnh là một tờ bản vẽ đã được gắn nhãn: ô xanh [V_n] đánh dấu "
    "từng hình chiếu; ô cam [D_n:giá trị] đặt ở giữa từng kích thước. Kèm theo là bảng nhãn (JSON) cho biết giá trị, "
    "phương (Horizontal/Vertical) và hình chiếu của mỗi kích thước.\n"
    "Nhiệm vụ: hiểu bản vẽ thể hiện sản phẩm gì, gồm những chi tiết / bộ phận nào, mỗi hình chiếu thể hiện gì, và "
    "MỖI kích thước được gắn nhãn đo đặc trưng gì của chi tiết nào.\n"
    "Quy tắc:\n"
    "- Ngoài ảnh cả tờ còn có ảnh PHÓNG TO từng hình chiếu (theo thứ tự trong danh sách); hãy nhìn kỹ hình dạng.\n"
    "- part là CHI TIẾT VẬT LÝ CỤ THỂ mà kích thước đo trên đó (vd 'Móc khóa', 'Thân khóa', 'Núm vặn', 'Trục', "
    "'Khối trượt', 'Vít'). Xác định danh sách chi tiết THẬT dựa vào ghi chú / bảng kê (vd '1 SET GỒM 2 KHÓA VÀ 4 VIS' "
    "= chi tiết Khóa và Vít; phôi 'thau vuông đặc' = khóa là một khối liền). Không bịa chi tiết không có (núm, trục...) "
    "chỉ vì hình dạng; phần của một khối liền (đế, gờ, tai, chân) là ĐẶC TRƯNG (feature), không phải chi tiết. Một chi tiết "
    "thường xuất hiện ở nhiều hình chiếu (hình chi tiết, hình cạnh, hình lắp): dùng cùng một tên.\n"
    "- Viết tiếng Việt, tên ngắn gọn theo cách kỹ sư xưởng hay gọi. Dùng vi_tri (tọa độ 0-1 trong khung hình chiếu, "
    "y=0 là đáy) để biết kích thước nằm ở đáy/đỉnh/giữa của hình.\n"
    "- kind của hình chiếu: 'chi_tiet' (vẽ riêng một chi tiết), 'lap' (hình lắp nhiều chi tiết), 'canh' (hình chiếu "
    "cạnh/phụ), 'isometric', 'khac'.\n"
    "- feature mô tả CỤ THỂ nó đo bộ phận nào của chi tiết, vd 'độ dày tấm đế', 'chiều cao chân móc', 'độ dày tai "
    "móc', 'tổng chiều cao móc', 'chiều dài tấm đế', 'khoảng cách tâm lỗ'. KHÔNG được chỉ ghi chung chung 'chiều cao', "
    "'độ dày', 'chiều dài', 'kích thước'. Các kích thước cùng đo một đặc trưng ở các hình chiếu khác nhau phải dùng "
    "cùng một feature.\n"
    "- keywords: 2-5 từ/cụm cụ thể người dùng có thể dùng để gọi đặc trưng đó (vd ['đế', 'tấm đế', 'chân đế']); "
    "không dùng từ chung như 'chiều cao', 'kích thước', 'dày'.\n"
    "- Với mỗi chi tiết: material = vật liệu GHI TRÊN BẢN VẼ (khung tên, bảng kê BOM, ghi chú; xem mục GHI CHÚ TRÊN TỜ), "
    "vd 'Đồng thau', 'SS400', 'Inox SUS304'; không thấy ghi thì để trống, KHÔNG tự bịa. location = chi tiết nằm ở đâu "
    "trong sản phẩm lắp (vd 'nằm dưới cùng, đỡ toàn bộ cụm khóa', 'gắn phía trên thân khóa'). function = chức năng ngắn.\n"
    "- Nếu không chắc, vẫn đoán hợp lý nhất nhưng đặt confidence 'thap'. Không bỏ sót kích thước nào trong bảng nhãn."
)

_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "product_name": {"type": "STRING"},
        "summary": {"type": "STRING"},
        "parts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING"},
                    "aliases": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "description": {"type": "STRING"},
                    "material": {"type": "STRING"},
                    "location": {"type": "STRING"},
                    "function": {"type": "STRING"},
                },
                "required": ["name"],
            },
        },
        "views": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "tag": {"type": "STRING"},
                    "title": {"type": "STRING"},
                    "kind": {"type": "STRING"},
                    "parts": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["tag", "title"],
            },
        },
        "dimensions": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "tag": {"type": "STRING"},
                    "part": {"type": "STRING"},
                    "feature": {"type": "STRING"},
                    "keywords": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "confidence": {"type": "STRING", "enum": ["cao", "trung_binh", "thap"]},
                },
                "required": ["tag", "part", "feature"],
            },
        },
    },
    "required": ["parts", "views", "dimensions"],
}


def _post_gemini(model: str, key: str, body: Dict[str, Any], attempts: int = 4) -> httpx.Response:
    from backend.services.gemini_http import post_generate
    return post_generate(model, key, body, timeout=180.0, attempts=attempts)


def _gemini_vision(
    image_png: Path,
    tag_table: Dict[str, Any],
    known_parts: List[str],
    sheet_title: str,
    view_crops: Optional[List[Path]] = None,
    sheet_notes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
        raise RuntimeError("AI_OFFLINE đang bật; không gọi được Vision AI.")
    from backend.services.gemini_service import settings as gemini_settings

    key, configured = gemini_settings()
    b64 = base64.b64encode(image_png.read_bytes()).decode("ascii")
    hint = (
        f"\nCác chi tiết đã nhận diện ở tờ trước (dùng lại đúng tên nếu là cùng chi tiết): {', '.join(known_parts)}"
        if known_parts else ""
    )
    user_text = (
        f"Tờ bản vẽ: {sheet_title}{hint}\n\nBẢNG NHÃN (JSON):\n{json.dumps(tag_table, ensure_ascii=False)}"
        + (f"\n\nGHI CHÚ TRÊN TỜ (chữ đọc từ file CAD):\n{json.dumps(sheet_notes, ensure_ascii=False)}" if sheet_notes else "")
    )
    body = {
        "systemInstruction": {"parts": [{"text": _SYSTEM}]},
        "contents": [{"role": "user", "parts": (
            [{"inline_data": {"mime_type": "image/png", "data": b64}}]
            + [
                part
                for i, cp in enumerate(view_crops or [])
                for part in (
                    {"text": f"Ảnh phóng to hình chiếu {cp.stem.split('_')[-1]}:"},
                    {"inline_data": {"mime_type": "image/png", "data": base64.b64encode(cp.read_bytes()).decode("ascii")}},
                )
            ]
            + [{"text": user_text}]
        )}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 16000,
            "responseMimeType": "application/json",
            "responseSchema": _SCHEMA,
        },
    }
    last_err: Optional[Exception] = None
    from backend.services.gemini_http import model_chain
    for model in model_chain("gemini-2.5-flash", configured, "gemini-2.5-flash-lite"):
        try:
            resp = _post_gemini(model, key, body)
            if resp.status_code in (404, 429, 500, 502, 503):
                last_err = RuntimeError(f"{model}: HTTP {resp.status_code}")
                continue
            resp.raise_for_status()
            cands = resp.json().get("candidates") or []
            parts = cands[0].get("content", {}).get("parts", []) if cands else []
            raw = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
            out = json.loads(raw)
            if isinstance(out, dict):
                out["_model"] = model
                return out
        except Exception as err:
            last_err = err
            continue
    raise RuntimeError(f"Vision AI không trả lời được ({last_err})")


def _relative_span(dim: Dict[str, Any], vb: Any) -> Optional[Dict[str, Any]]:
    """Vị trí hai chân kích thước trong khung hình chiếu, chuẩn hóa 0-1 (y=0 là đáy hình)."""
    try:
        (x0, y0), (x1, y1) = vb["min"][:2], vb["max"][:2]
        w, h = max(float(x1) - float(x0), 1e-6), max(float(y1) - float(y0), 1e-6)
        pts = [dim["ext_point_1"], dim["ext_point_2"]]
        return {
            "x": [round((float(p[0]) - float(x0)) / w, 2) for p in pts],
            "y": [round((float(p[1]) - float(y0)) / h, 2) for p in pts],
        }
    except Exception:
        return None


def _crop_views(tagged_png: Path, world_box: Any, lookup: Dict[str, Any], stem: Path) -> List[Path]:
    """Cắt + phóng to từng hình chiếu (có nhãn) từ ảnh cả tờ để AI nhìn rõ hình dạng."""
    from PIL import Image

    out: List[Path] = []
    try:
        img = Image.open(tagged_png)
        W, H = img.size
        X0, Y0, X1, Y1 = [float(v) for v in list(world_box)[:4]]
        for vt, v in (lookup.get("views") or {}).items():
            vb = v.get("bounding_box") or {}
            if not (vb.get("min") and vb.get("max")) or not v.get("dim_tags"):
                continue
            (vx0, vy0), (vx1, vy1) = vb["min"][:2], vb["max"][:2]
            mx, my = (vx1 - vx0) * 0.35 + 4, (vy1 - vy0) * 0.35 + 4
            px0 = int(max(0, (vx0 - mx - X0) / (X1 - X0) * W))
            px1 = int(min(W, (vx1 + mx - X0) / (X1 - X0) * W))
            py0 = int(max(0, (Y1 - (vy1 + my)) / (Y1 - Y0) * H))
            py1 = int(min(H, (Y1 - (vy0 - my)) / (Y1 - Y0) * H))
            if px1 - px0 < 20 or py1 - py0 < 20:
                continue
            crop = img.crop((px0, py0, px1, py1))
            scale = min(1100 / crop.width, 1100 / crop.height, 4.0)
            if scale > 1.0:
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            path = stem.parent / f"{stem.name}_{vt}.png"
            crop.save(path)
            out.append(path)
    except Exception as err:
        logger.debug("View crops skipped: %s", err)
    return out[:14]


_CONSOLIDATE_SYSTEM = (
    "Bạn là kỹ sư cơ khí. Các kích thước trên nhiều hình chiếu của MỘT bộ bản vẽ đã được gom sẵn thành NHÓM bằng hình "
    "học: mỗi nhóm là cùng một đặc trưng thật (cùng giá trị, cùng phương, cùng thứ tự vị trí trong hình). Mỗi nhóm kèm "
    "các tên do lần đọc ảnh trước đoán cho từng thành viên (có thể sai/không thống nhất).\n"
    "Nhiệm vụ: đặt cho MỖI nhóm một tên chi tiết (part) và một tên đặc trưng cụ thể (feature) thống nhất, cùng các tên "
    "gọi quen thuộc người dùng hay dùng ở xưởng (aliases, gồm cả tên dân dã như 'đế', 'tấm đế', 'chân', 'tai', 'gờ', "
    "'móc', 'núm'). Không gộp hay tách nhóm. Hai nhóm khác vị trí (vd 2.5 ở đáy và 2.5 ở đỉnh) là hai đặc trưng khác "
    "nhau nên phải có tên khác nhau. Gợi ý: đoạn ở đáy chuỗi xếp chồng thường là đế, đoạn giữa là thân/chân, đoạn trên "
    "là tai/gờ; kích thước bao nhiều đoạn là chiều cao tổng. Viết tiếng Việt.\n"
    "part là một chi tiết vật lý riêng. Giữ đúng danh sách chi tiết đã thấy (lấy từ ghi chú/BOM của bản vẽ); không "
    "bịa thêm chi tiết không có trong danh sách."
)

_CONSOLIDATE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "groups": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "id": {"type": "STRING"},
                    "part": {"type": "STRING"},
                    "feature": {"type": "STRING"},
                    "aliases": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["id", "part", "feature"],
            },
        },
        "part_aliases": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"part": {"type": "STRING"}, "aliases": {"type": "ARRAY", "items": {"type": "STRING"}}},
                "required": ["part"],
            },
        },
    },
    "required": ["groups"],
}


def _interval(d: Dict[str, Any]) -> Optional[tuple]:
    ext = d.get("_ext")
    if not ext:
        return None
    ax = 0 if str(d.get("orientation") or "").lower().startswith("h") else 1
    lo, hi = sorted((float(ext[0][ax]), float(ext[1][ax])))
    return (round(lo, 1), round(hi, 1))


def assign_feature_groups(dims: List[Dict[str, Any]]) -> None:
    """Khóa đặc trưng bằng hình học: trong mỗi hình chiếu, các kích thước cùng phương & cùng giá trị được xếp theo vị
    trí (dưới->trên / trái->phải; trùng khoảng đo = cùng một đặc trưng). Khóa = (phương, giá trị, thứ hạng, số vị trí).
    Cùng khóa ở các hình chiếu khác nhau = cùng một đặc trưng thật (vd 2.5 ở đáy chuỗi = đế ở mọi hình)."""
    buckets: Dict[tuple, List[Dict[str, Any]]] = {}
    for d in dims:
        ori = "H" if str(d.get("orientation") or "").lower().startswith("h") else "V"
        buckets.setdefault((d.get("view_id"), ori, round(float(d["value"]), 2)), []).append(d)
    for (vid, ori, val), members in buckets.items():
        ivs = sorted({iv for iv in (_interval(m) for m in members) if iv is not None})
        distinct: List[tuple] = []
        for iv in ivs:
            if not distinct or abs(iv[0] - distinct[-1][0]) > 0.15:
                distinct.append(iv)
        n = max(1, len(distinct))
        for m in members:
            iv = _interval(m)
            rank = 0
            if iv is not None and distinct:
                rank = min(range(len(distinct)), key=lambda i: abs(distinct[i][0] - iv[0]))
            m["group"] = f"{ori}|{val:g}|{rank}/{n}"
    _split_by_chain_neighbours(dims)


def _split_by_chain_neighbours(dims: List[Dict[str, Any]]) -> None:
    """Cùng giá trị + cùng thứ hạng chưa đủ để là CÙNG đặc trưng (vd 9 trong chuỗi 2.5+9+2.5 của tờ JR khác 9 trong
    chuỗi 3+12 của tờ QT). Tách tiếp theo 'hàng xóm' trong chuỗi kích thước: các kích thước cùng phương, cùng hình
    chiếu, chung một mút. Hai kích thước chỉ cùng nhóm nếu có ít nhất một hàng xóm cùng giá trị."""
    tol = 0.15
    by_view: Dict[tuple, List[Dict[str, Any]]] = {}
    for d in dims:
        ori = "H" if str(d.get("orientation") or "").lower().startswith("h") else "V"
        by_view.setdefault((d.get("view_id"), ori), []).append(d)
    nb: Dict[int, Set[float]] = {}
    for members in by_view.values():
        for d in members:
            iv = _interval(d)
            vals: Set[float] = set()
            if iv is not None:
                for o in members:
                    if o is d:
                        continue
                    jv = _interval(o)
                    if jv is None:
                        continue
                    if min(abs(iv[0] - jv[1]), abs(iv[1] - jv[0]), abs(iv[0] - jv[0]), abs(iv[1] - jv[1])) <= tol:
                        if abs(float(o["value"]) - float(d["value"])) > 1e-6 or jv != iv:
                            vals.add(round(float(o["value"]), 2))
            nb[id(d)] = vals
    by_group: Dict[str, List[Dict[str, Any]]] = {}
    for d in dims:
        by_group.setdefault(str(d.get("group") or ""), []).append(d)
    for key, members in by_group.items():
        parent = list(range(len(members)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = nb[id(members[i])], nb[id(members[j])]
                same_view = members[i].get("view_id") == members[j].get("view_id")
                if same_view or (a & b):
                    parent[find(i)] = find(j)
        comps: Dict[int, List[Dict[str, Any]]] = {}
        for i, m in enumerate(members):
            comps.setdefault(find(i), []).append(m)
        if len(comps) <= 1:
            continue
        # Kích thước đứng một mình (không có hàng xóm) -> gắn vào nhóm lớn nhất; còn lại mỗi thành phần một nhóm
        ordered = sorted(comps.values(), key=lambda c: -len(c))
        lonely = [c for c in ordered if all(not nb[id(m)] for m in c)]
        real = [c for c in ordered if c not in lonely]
        if real:
            for c in lonely:
                real[0].extend(c)
        else:
            real = ordered
        for k, comp in enumerate(real):
            for m in comp:
                m["group"] = key if k == 0 else f"{key}|c{k}"


def _position_text(group_key: str) -> str:
    ori, _, rp = group_key.split("|")[:3]
    rank, n = (int(x) for x in rp.split("/"))
    if n == 1:
        return "vị trí duy nhất trong hình"
    lo, hi = ("trái", "phải") if ori == "H" else ("dưới", "trên")
    if rank == 0:
        return f"cái {lo} cùng (1/{n})"
    if rank == n - 1:
        return f"cái {hi} cùng ({n}/{n})"
    return f"vị trí {rank + 1}/{n} từ {lo} lên"


def _consolidate(result: Dict[str, Any]) -> Dict[str, Any]:
    """Nhóm do hình học quyết định; AI chỉ đặt tên thống nhất cho từng nhóm (không gộp/tách)."""
    from collections import Counter

    from backend.services.gemini_service import settings as gemini_settings

    dims = result["dimensions"]
    assign_feature_groups(dims)
    view_info = {v.get("view_id"): v for v in result.get("views") or []}
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for d in dims:
        groups.setdefault(d["group"], []).append(d)
    # Tên mặc định = tên xuất hiện nhiều nhất trong nhóm (dự phòng khi bước đặt tên lỗi)
    for members in groups.values():
        part = Counter(m["part"] for m in members if m.get("part")).most_common(1)
        feat = Counter(m["feature"] for m in members if m.get("feature")).most_common(1)
        kws: List[str] = []
        for m in members:
            for k in m.get("keywords") or []:
                if k not in kws:
                    kws.append(k)
        for m in members:
            m["part"] = part[0][0] if part else m.get("part", "")
            m["feature"] = feat[0][0] if feat else m.get("feature", "")
            m["keywords"] = kws[:8]
    rows = []
    for gk, members in groups.items():
        rows.append({
            "id": gk,
            "phuong": "ngang" if gk.startswith("H") else "đứng",
            "gia_tri": members[0]["value"],
            "vi_tri": _position_text(gk),
            "thanh_vien": [
                {
                    "hinh": f"{m.get('view_id')} · {(view_info.get(m.get('view_id')) or {}).get('title') or ''}",
                    "loai_hinh": (view_info.get(m.get("view_id")) or {}).get("kind"),
                    "doan_chi_tiet": m.get("_first_part"),
                    "doan_dac_trung": m.get("_first_feature"),
                }
                for m in members[:8]
            ],
        })
    key, _ = gemini_settings()
    body = {
        "systemInstruction": {"parts": [{"text": _CONSOLIDATE_SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": (
            f"Sản phẩm: {result.get('product_name')}\nCác chi tiết đã thấy: "
            f"{', '.join(p['name'] for p in result.get('parts') or [])}\n\nCÁC NHÓM:\n{json.dumps(rows, ensure_ascii=False)}"
        )}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 20000,
            "responseMimeType": "application/json",
            "responseSchema": _CONSOLIDATE_SCHEMA,
        },
    }
    from backend.services.gemini_http import model_chain
    resp = None
    for model in model_chain("gemini-2.5-flash"):
        resp = _post_gemini(model, key, body)
        if resp.status_code not in (404, 429, 500, 502, 503):
            break
    resp.raise_for_status()
    cands = resp.json().get("candidates") or []
    parts = cands[0].get("content", {}).get("parts", []) if cands else []
    out = json.loads("".join(str(p.get("text", "")) for p in parts if not p.get("thought")))
    for g in out.get("groups") or []:
        for m in groups.get(str(g.get("id") or ""), []):
            m["part"] = str(g.get("part") or "").strip() or m["part"]
            m["feature"] = str(g.get("feature") or m["feature"]).strip()
            al = [str(a).strip() for a in g.get("aliases") or [] if str(a).strip()]
            if al:
                m["keywords"] = al
            m["consolidated"] = True
    known = {p["name"]: p for p in result.get("parts") or []}
    for pa in out.get("part_aliases") or []:
        name = str(pa.get("part") or "").strip()
        if not name:
            continue
        entry = known.setdefault(name, {"name": name, "aliases": [], "description": ""})
        for a in pa.get("aliases") or []:
            a = str(a).strip()
            if a and a not in entry["aliases"]:
                entry["aliases"].append(a)
    used = {d.get("part") for d in dims}
    for name in used:
        if name and name not in known:
            known[name] = {"name": name, "aliases": [], "description": ""}
    result["parts"] = [p for p in known.values() if p["name"] in used]
    return result

_MATERIAL_HINT = re.compile(
    r"(material|vật liệu|vat lieu|chất liệu|brass|bronze|đồng|copper|steel|thép|inox|sus\s*\d|ss\s*400|s45c|spcc|"
    r"secc|al\s*\d|alu|nhôm|pom|nylon|nhựa|abs|pvc|gỗ|wood|qty|q'ty|số lượng|part\s*name|tên|finish|xi|mạ|polish)",
    re.I,
)


def _sheet_texts(doc: Any, box: Any, limit: int = 60) -> List[str]:
    """Chữ trong khung tờ (khung tên, bảng kê, ghi chú) – ưu tiên dòng có thông tin vật liệu / tên chi tiết."""
    try:
        x0, y0, x1, y1 = [float(v) for v in list(box)[:4]]
    except Exception:
        return []
    hits: List[str] = []
    others: List[str] = []
    for e in doc.modelspace().query("TEXT MTEXT"):
        try:
            ins = e.dxf.insert
            if not (x0 <= ins[0] <= x1 and y0 <= ins[1] <= y1):
                continue
            txt = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text
        except Exception:
            continue
        txt = re.sub(r"\s+", " ", str(txt or "")).strip()
        if len(txt) < 2 or len(txt) > 160 or re.fullmatch(r"[\d.,\s±%°Ø-]+", txt):
            continue
        bucket = hits if _MATERIAL_HINT.search(txt) else others
        if txt not in bucket:
            bucket.append(txt)
    return (hits + others)[:limit]


_PRODUCT_CODE_RE = re.compile(r"(?<![\d.])\d\.\d\.\d{5}(?![\d])")


def _split_sheet_title(title: str) -> tuple:
    """'Bas sắt 2x25.6x45mm (Chi Tiết 8 · 8.1.06759.002 · Tờ 01/02)' -> ('Bas sắt 2x25.6x45mm', ['Chi Tiết 8', ...])."""
    m = re.match(r"^(?P<main>.*?)\s*\((?P<info>[^()]*)\)\s*$", str(title or "").strip())
    if not m:
        return re.sub(r"\s+", " ", str(title or "")).strip(), []
    pieces = [p.strip() for p in m.group("info").split("·") if p.strip()]
    return re.sub(r"\s+", " ", m.group("main")).strip(), pieces


def _product_code(document_id: str, titles: List[str]) -> str:
    m = _PRODUCT_CODE_RE.search(document_id or "")
    if m:
        return m.group(0)
    from collections import Counter
    cnt = Counter(c for t in titles for c in set(_PRODUCT_CODE_RE.findall(t)))
    if cnt:
        code, n = cnt.most_common(1)[0]
        if n * 2 >= len(titles):
            return code
    return ""


def _is_generic_title(main: str) -> bool:
    return (not re.search(r"[^\W\d_]", main)) or bool(
        re.match(r"^(bản\s*vẽ|ban\s*ve|khung\s*#|toàn\s*bộ|toan\s*bo|sheet|tờ\b)", main, re.I))


_SPEC_NAME_RE = re.compile(r"^([^\W\d_][^\n()]{1,60}?\d+(?:[.,]\d+)?(?:\s*x\s*\d+(?:[.,]\d+)?){1,3}\s*mm)\b", re.I)


def _spec_name_from_texts(texts: List[str]) -> str:
    """Tên chi tiết kèm quy cách trong khung tên ('Sắt hộp 2x30x60x571.5mm (Cắt laser)' -> 'Sắt hộp 2x30x60x571.5mm');
    bỏ dòng vật tư / ghi chú ('- Vật tư: ... Sắt hộp chữ nhật rỗng 30x60x2x6000mm')."""
    for t in texts or []:
        t = re.sub(r"\s+", " ", str(t or "")).strip()
        if not t or t[0] in "-*•+" or re.match(r"^(vật\s*tư|vat\s*tu|ghi\s*chú|ghi\s*chu|yêu\s*cầu|note)", t, re.I):
            continue
        m = _SPEC_NAME_RE.match(t)
        if m:
            return m.group(1).strip()
    return ""


def _sheet_part_name(title: str, product_code: str, texts: Optional[List[str]] = None) -> str:
    """Tên chi tiết của tờ CHI TIẾT RIÊNG (khung tên có mã chi tiết riêng, không phải tờ cụm / tờ sản phẩm):
    mọi kích thước trên tờ đó thuộc đúng chi tiết này. '' nếu tờ không phải tờ chi tiết riêng."""
    main, pieces = _split_sheet_title(title)
    if main and _is_generic_title(main) and texts:
        # Tờ đặt tên chung ('Bản vẽ Tổ phôi'): lấy tên chi tiết + quy cách ghi trong khung tên
        main = _spec_name_from_texts(texts)
    if not main or _is_generic_title(main) or not pieces:
        return ""
    low = [p.lower() for p in pieces]
    if any(p.startswith("cụm") or p.startswith("cum ") for p in low):
        return ""
    is_ct = any(re.match(r"^ct\s*\d", p) for p in low)
    codes = [p for p in pieces if re.match(r"^\d+(?:\.\d+){2,}$", p)]
    if not codes and not is_ct:
        return ""
    if product_code and not is_ct and any(c.startswith(product_code) for c in codes):
        return ""
    return main


def _product_name_from_titles(document_id: str, titles: List[str], ai_names: List[str]) -> str:
    """Tên sản phẩm = tên trong khung tên của tờ mang mã sản phẩm (vd 9.1.08326 -> 'Chân bàn sắt 571.5x60x30mm'),
    không phải tên chi tiết của tờ đầu tiên AI xem. Không có tờ đó -> tên AI đoán nhiều nhất."""
    from collections import Counter
    code = _product_code(document_id, titles)
    if code:
        cand = Counter()
        for t in titles:
            main, pieces = _split_sheet_title(t)
            if not main or _is_generic_title(main):
                continue
            low = [p.lower() for p in pieces]
            if any(re.match(r"^(ct\s*\d|cụm|cum |chi tiết|chi tiet)", p) for p in low):
                continue
            if any(p.startswith(code) for p in pieces):
                cand[main] += 1
        if cand:
            return cand.most_common(1)[0][0]
    names = [n for n in ai_names if n]
    return Counter(names).most_common(1)[0][0] if names else ""


def _family_name(name: str) -> str:
    """'Bas sắt 2x25.6x45mm' -> 'Bas sắt' (bỏ quy cách có số)."""
    words = str(name or "").split()
    while words and re.search(r"\d", words[-1]):
        words.pop()
    return " ".join(words)


def _parts_from_part_sheets(result: Dict[str, Any], product_code: str,
                            sheet_texts: Optional[Dict[str, List[str]]] = None) -> None:
    """Tờ chi tiết riêng: gán kích thước cho đúng chi tiết ghi ở khung tên. Tránh gộp các chi tiết cùng họ khác mã
    (Bas sắt 2x25.6x45 / 2x25.6x55.6 / 2x10.6x25.6) thành một 'Bas sắt'."""
    parts = {p["name"]: p for p in result.get("parts") or [] if p.get("name")}
    renamed: Dict[str, Set[str]] = {}
    sheet_texts = sheet_texts or {}
    cache: Dict[str, str] = {}

    def part_of(title: str) -> str:
        if title not in cache:
            cache[title] = _sheet_part_name(title, product_code, sheet_texts.get(title))
        return cache[title]

    for d in result.get("dimensions") or []:
        pn = part_of(str(d.get("sheet") or ""))
        if not pn or pn == d.get("part"):
            continue
        renamed.setdefault(pn, set()).add(str(d.get("part") or ""))
        d["part"] = pn
    if not renamed:
        return
    for pn, olds in renamed.items():
        entry = parts.setdefault(pn, {"name": pn, "aliases": [], "description": ""})
        fam = _family_name(pn)
        al = entry.setdefault("aliases", [])
        for a in [fam] + sorted(olds):
            # Tên cũ chỉ làm tên gọi khác nếu cùng họ (Bas sắt ~ Bas sắt 2x25.6x45mm), không lấy tên chi tiết khác
            if a and a != pn and a not in al and _norm(fam).startswith(_norm(_family_name(a)) or "\x00"):
                al.append(a)
            src = parts.get(a)
            if src and src is not entry:
                for k in ("description", "material", "location", "function"):
                    if not entry.get(k) and src.get(k):
                        entry[k] = src[k]
    for v in result.get("views") or []:
        pn = part_of(str(v.get("sheet") or ""))
        if pn:
            v["parts"] = [pn]
    used = {d.get("part") for d in result.get("dimensions") or []}
    used |= {p for v in result.get("views") or [] for p in v.get("parts") or []}
    result["parts"] = [p for p in parts.values() if p["name"] in used]


def _attach_part_details(result: Dict[str, Any], first_parts: Dict[str, Dict[str, Any]]) -> None:
    """Vật liệu / vị trí / chức năng + nơi chi tiết xuất hiện trên bản vẽ (tờ, hình chiếu) cho từng chi tiết cuối cùng."""
    from collections import Counter

    views_by_id = {v.get("view_id"): v for v in result.get("views") or []}
    for p in result.get("parts") or []:
        name = p.get("name")
        mine = [d for d in result.get("dimensions") or [] if d.get("part") == name]
        origin = Counter(d.get("_first_part") for d in mine if d.get("_first_part")).most_common()
        for k in ("material", "location", "function", "description"):
            if p.get(k):
                continue
            for src_name, _ in [(name, 0)] + origin:
                val = (first_parts.get(src_name) or {}).get(k)
                if val:
                    p[k] = val
                    break
        seen = []
        for d in mine:
            v = views_by_id.get(d.get("view_id")) or {}
            key = (d.get("sheet"), d.get("view_id"))
            if key not in [(x["sheet"], x["view_id"]) for x in seen]:
                seen.append({"sheet": d.get("sheet"), "view_id": d.get("view_id"), "title": v.get("title") or "", "kind": v.get("kind") or ""})
        for v in result.get("views") or []:
            if name in (v.get("parts") or []) and (v.get("sheet"), v.get("view_id")) not in [(x["sheet"], x["view_id"]) for x in seen]:
                seen.append({"sheet": v.get("sheet"), "view_id": v.get("view_id"), "title": v.get("title") or "", "kind": v.get("kind") or ""})
        p["appears_in"] = seen
        p["dimension_count"] = len(mine)


def _sheet_regions(document_id: str, doc: Any = None):
    """Mọi tờ có kích thước (không chỉ vài tờ "liên quan nhất" như khi lập kế hoạch sửa). Tờ mà bản đồ CAD không tách
    được hình chiếu (thường do vẽ bằng block) -> dựng một hình chiếu bao cả tờ từ các kích thước nằm trong tờ."""
    from backend.services import autonomous_dwg_pipeline as ap

    folder = storage.folder(document_id)
    st = storage.read_status(document_id)
    source_dwg, source_dxf = ap._resolve_active_dwg_and_dxf(folder, st, None)
    drawing_map = ap._get_or_extract_drawing_map(folder, source_dwg, base_revision_id=None)
    targets = [t for t in (storage.load_fresh_sheets(document_id) or []) if len(t.get("bbox") or []) >= 4]
    if not targets:
        synth = ap._synthesize_whole_drawing_target(source_dxf, drawing_map)
        targets = [synth] if synth else []
    auto_regions = drawing_map.get("auto_regions") or []
    all_views = drawing_map.get("views") or []

    def center(bb: Dict[str, Any]) -> tuple:
        mn, mx = bb.get("min") or [0, 0], bb.get("max") or [0, 0]
        return (float(mn[0]) + float(mx[0])) / 2, (float(mn[1]) + float(mx[1])) / 2

    def inside(pt: tuple, sbb: List[float], m: float = 25.0) -> bool:
        return sbb[0] - m <= pt[0] <= sbb[2] + m and sbb[1] - m <= pt[1] <= sbb[3] + m

    def n_dims(regs: List[Dict[str, Any]]) -> int:
        return sum(len(pc.get("associated_dimensions") or []) for r in regs for v in r.get("views") or []
                   for pc in v.get("part_clusters") or [])

    linear: List[Dict[str, Any]] = []
    if doc is not None:
        for e in doc.modelspace().query("DIMENSION"):
            try:
                if (e.dimtype & 7) not in (0, 1):
                    continue
                p1, p2 = e.dxf.defpoint2, e.dxf.defpoint3
                ang = float(e.dxf.get("angle", 0.0) or 0.0) % 180.0
                txt = str(e.dxf.get("text", "") or "")
                linear.append({
                    "handle": str(e.dxf.handle).upper(),
                    "measurement": round(float(e.get_measurement()), 4),
                    "text_override": "" if txt in ("", "<>") else txt,
                    "orientation": "Vertical" if 45.0 <= ang < 135.0 else "Horizontal",
                    "ext_point_1": [float(p1.x), float(p1.y)],
                    "ext_point_2": [float(p2.x), float(p2.y)],
                })
            except Exception:
                continue

    groups = []
    plain = []  # tờ có hình nhưng không có kích thước DIMENSION (vd file xuất từ Inventor, kích thước đã Explode)
    used = set()
    # Bảng mẫu dung sai (25(h6)/25(m5)… kèm chữ DUNG SAI) không phải hình chi tiết: không đọc như chi tiết
    ref_tables = ap.reference_table_regions(doc) if doc is not None else []
    for sh in targets:
        sbb = [float(v) for v in sh["bbox"][:4]]
        scx, scy = (sbb[0] + sbb[2]) / 2, (sbb[1] + sbb[3]) / 2
        if any(r[0] <= scx <= r[2] and r[1] <= scy <= r[3] for r in ref_tables):
            continue
        regs = [r for r in auto_regions if r.get("region_id") not in used and inside(center(r.get("bounding_box") or {}), sbb)]
        if not regs:
            v_in = [v for v in all_views if inside(center(v.get("bounding_box") or {}), sbb)]
            if v_in:
                regs = [{"region_id": f"SHEET_{sh.get('id')}", "views": v_in, "orthographic_groups": []}]
        if not n_dims(regs) and linear:
            ds = [d for d in linear if inside(tuple(d["ext_point_1"]), sbb, 0.0) and inside(tuple(d["ext_point_2"]), sbb, 0.0)]
            if len(ds) >= 2:
                sid = str(sh.get("id") or len(groups))
                bb = {"min": [sbb[0], sbb[1]], "max": [sbb[2], sbb[3]]}
                regs = [{"region_id": f"SHEET_{sid}", "orthographic_groups": [], "views": [{
                    "view_id": f"SVIEW_{sid}", "sheet_id": sid, "bounding_box": bb, "annotation_handles": [],
                    "part_clusters": [{"cluster_id": f"SC_{sid}", "geometry_handles": [], "bounding_box": bb,
                                       "associated_dimensions": ds}],
                }]}]
        if not n_dims(regs):
            if str(sh.get("layout") or "Model") == "Model" and (sbb[2] - sbb[0]) > 0 and (sbb[3] - sbb[1]) > 0:
                plain.append((sh, (sbb[0], sbb[1], sbb[2], sbb[3]), regs))
            continue
        for r in regs:
            used.add(r.get("region_id"))
        groups.append((sh, (sbb[0], sbb[1], sbb[2], sbb[3]), regs))
    return source_dxf, groups, plain


NO_DIMENSION_NOTE = (
    "Bản vẽ này không có đối tượng kích thước của AutoCAD (DIMENSION): các con số kích thước được vẽ bằng nét/khối chữ "
    "(thường gặp ở file xuất từ Inventor/SolidWorks hoặc kích thước đã bị Explode). AI vẫn đọc và trả lời được về bản vẽ, "
    "nhưng chưa thể tự sửa kích thước an toàn vì con số không liên kết với hình. Hãy gửi bản DWG gốc có kích thước dạng "
    "DIMENSION (chưa Explode); với file này AI vẫn sửa được chữ, ghi chú và bảng kê."
)


def looks_like_dimension_edit(request: str) -> bool:
    """Yêu cầu đổi KÍCH THƯỚC (cần DIMENSION) — khác với sửa chữ, ghi chú, vật liệu, số lượng trong bảng kê."""
    t = _norm(request)
    if re.search(r"\b(so luong|vat lieu|ghi chu|tieu de|ten ban ve|nguoi ve|ngay|bang ke|ma so|ma hang|chu thich)\b", t):
        return False
    size_word = re.search(r"\b(kich thuoc|dai|rong|cao|day|duong kinh|ban kinh|khoang cach|phi|mm|lo|tam|chieu)\b", t)
    from backend.services.cad_chat_service import _extract_pairs

    pair = bool(_extract_pairs(request))
    return bool(size_word or pair)


def _numbers_drawn_as_text(document_id: str) -> bool:
    """Kích thước bị vẽ rời thành chữ: có nhiều chữ chỉ gồm một con số (72, Ø40, R12, 15.5±0.1)."""
    import ezdxf

    st = storage.read_status(document_id)
    doc = ezdxf.readfile(str(storage.folder(document_id) / str(st["dxf"])))
    n = 0
    spaces, seen = [doc.modelspace()], set()  # chỉ khối đang được chèn: khối số của kích thước đã xoá không hiện trên bản vẽ
    while spaces:
        space = spaces.pop()
        for ins in space.query("INSERT"):
            if ins.dxf.name not in seen and ins.dxf.name in doc.blocks:
                seen.add(ins.dxf.name)
                spaces.append(doc.blocks[ins.dxf.name])
        for e in space.query("TEXT MTEXT"):
            t = (e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text or "").strip().replace("%%c", "Ø").replace("%%C", "Ø")
            m = re.fullmatch(r"[ØøRrMm⌀]?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:±\s*\d+(?:[.,]\d+)?)?", t)
            if m and float(m.group(1).replace(",", ".")) > 20:  # số nhỏ: số thứ tự, số lượng trong bảng kê
                n += 1
                if n >= 3:
                    return True
    return False


def has_dimension_objects(document_id: str) -> Optional[bool]:
    """Bản vẽ có đối tượng DIMENSION không (đọc từ catalog đã lập lúc mở file). None nếu chưa biết, hoặc bản vẽ hoàn toàn không ghi số
    nào: khi đó AI đo nét vẽ để sửa. Chỉ False khi con số được vẽ rời bằng chữ (sửa hình thì số cũ vẫn nằm đó)."""
    try:
        cat = json.loads((storage.folder(document_id) / "catalog.json").read_text(encoding="utf-8"))
        counts = cat.get("entity_counts")
        if not isinstance(counts, dict) or not counts:
            return None
        if int(counts.get("DIMENSION") or 0) > 0:
            return True
        return False if _numbers_drawn_as_text(document_id) else None
    except Exception:
        return None


def build(document_id: str, progress: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    import ezdxf
    from concurrent.futures import ThreadPoolExecutor
    from backend.services import autonomous_dwg_pipeline as ap
    from backend.services.visual_tag_grounding import render_annotated_tags_on_image, render_region_png_for_grounding

    def say(msg: str) -> None:
        if progress:
            try:
                progress(msg)
            except Exception:
                pass

    folder = storage.folder(document_id)
    _, src_dxf = ap._resolve_active_dwg_and_dxf(folder, storage.read_status(document_id), None)
    doc = ezdxf.readfile(str(src_dxf))
    source_dxf, groups, plain = _sheet_regions(document_id, doc)
    no_dims = not groups
    if no_dims:
        # Không có kích thước nào gắn được: vẫn quan sát hình để hiểu sản phẩm/chi tiết (phục vụ hỏi đáp & sửa chữ/bảng kê)
        groups = plain[:8]
    if not groups:
        raise ValueError("Không tìm thấy khung / hình chiếu nào trong bản vẽ.")
    work = folder / "understanding"
    work.mkdir(exist_ok=True)

    product_name = ""
    summaries: List[str] = []
    parts: Dict[str, Dict[str, Any]] = {}
    views: List[Dict[str, Any]] = []
    dims: List[Dict[str, Any]] = []
    v_idx = d_idx = 1
    # Bước 1: dựng ảnh gắn nhãn cho mọi tờ (tuần tự, nhanh)
    jobs: List[Dict[str, Any]] = []
    for g_idx, (sh, box, regs) in enumerate(groups, 1):
        if g_idx % 5 == 1:
            say(f"AI đang chuẩn bị các tờ bản vẽ ({g_idx}/{len(groups)})…")
        base_png = work / f"sheet_{g_idx}.png"
        tagged_png = work / f"sheet_{g_idx}_tagged.png"
        if not render_region_png_for_grounding(source_dxf, box, base_png, width_px=2400, preloaded_doc=doc):
            continue
        region = {
            "views": [v for r in regs for v in r.get("views", [])],
            "orthographic_groups": [g for r in regs for g in r.get("orthographic_groups", [])],
        }
        lookup = render_annotated_tags_on_image(base_png, region, box, tagged_png, view_start_index=v_idx, dim_start_index=d_idx)
        v_idx += len(lookup.get("views", {}))
        d_idx += len(lookup.get("dimensions", {}))
        if not lookup.get("dimensions") and not no_dims:
            continue
        table = {
            "hinh_chieu": {vt: {"so_kich_thuoc": len(v.get("dim_tags") or [])} for vt, v in lookup["views"].items()},
            "kich_thuoc": {
                dt: {
                    "gia_tri": d.get("measurement"),
                    "phuong": d.get("orientation"),
                    "hinh_chieu": d.get("view_tag"),
                    "vi_tri": _relative_span(d, (lookup["views"].get(str(d.get("view_tag") or "")) or {}).get("bounding_box")),
                }
                for dt, d in lookup["dimensions"].items()
            },
        }
        sheet_title = str(sh.get("name") or f"Tờ {g_idx}")
        crops = _crop_views(tagged_png, box, lookup, work / f"sheet_{g_idx}")
        jobs.append({"png": tagged_png, "table": table, "title": sheet_title, "crops": crops,
                     "texts": _sheet_texts(doc, box), "lookup": lookup})

    # Bước 2: Vision AI theo từng đợt 3 tờ song song; tên chi tiết đã thấy ở đợt trước được gửi kèm để gọi tên thống nhất
    results: List[Optional[Dict[str, Any]]] = [None] * len(jobs)
    errors: List[str] = []
    wave = 3
    for w0 in range(0, len(jobs), wave):
        say(f"AI đang quan sát tờ {w0 + 1}–{min(w0 + wave, len(jobs))}/{len(jobs)}…")
        known = list(parts.keys())
        with ThreadPoolExecutor(max_workers=wave) as pool:
            futs = {k: pool.submit(_gemini_vision, jobs[k]["png"], jobs[k]["table"], known, jobs[k]["title"],
                                   jobs[k]["crops"], jobs[k]["texts"])
                    for k in range(w0, min(w0 + wave, len(jobs)))}
            for k, f in futs.items():
                try:
                    results[k] = f.result()
                except Exception as err:
                    errors.append(f"{jobs[k]['title']}: {err}")
        for k in range(w0, min(w0 + wave, len(jobs))):
            for p in (results[k] or {}).get("parts") or []:
                name = str(p.get("name") or "").strip()
                if name:
                    parts.setdefault(name, {"name": name, "aliases": [], "description": ""})
    if jobs and not any(results):
        raise RuntimeError("; ".join(errors[:2]) or "Vision AI không trả lời")

    # Bước 3: gộp kết quả theo đúng thứ tự tờ
    for job, ai in zip(jobs, results):
        if not ai:
            continue
        lookup, sheet_title = job["lookup"], job["title"]
        product_name = product_name or str(ai.get("product_name") or "").strip()
        if ai.get("summary"):
            summaries.append(f"{sheet_title}: {str(ai['summary']).strip()}")
        for p in ai.get("parts") or []:
            name = str(p.get("name") or "").strip()
            if not name:
                continue
            cur = parts.setdefault(name, {"name": name, "aliases": [], "description": ""})
            for a in p.get("aliases") or []:
                a = str(a).strip()
                if a and a not in cur["aliases"]:
                    cur["aliases"].append(a)
            for k in ("description", "material", "location", "function"):
                if not cur.get(k) and str(p.get(k) or "").strip():
                    cur[k] = str(p[k]).strip()
        for v in ai.get("views") or []:
            info = lookup["views"].get(str(v.get("tag") or ""))
            if not info:
                continue
            views.append({
                "tag": v.get("tag"),
                "view_id": info.get("view_id"),
                "sheet": sheet_title,
                "title": str(v.get("title") or "").strip(),
                "kind": str(v.get("kind") or "khac"),
                "parts": [str(x) for x in v.get("parts") or []],
            })
        for d in ai.get("dimensions") or []:
            info = lookup["dimensions"].get(str(d.get("tag") or ""))
            if not info or not info.get("handle"):
                continue
            vinfo = lookup["views"].get(str(info.get("view_tag") or "")) or {}
            dims.append({
                "tag": d.get("tag"),
                "handle": str(info["handle"]).upper(),
                "value": float(info.get("measurement") or 0.0),
                "orientation": info.get("orientation"),
                "view_id": vinfo.get("view_id"),
                "sheet": sheet_title,
                "part": str(d.get("part") or "").strip(),
                "feature": str(d.get("feature") or "").strip(),
                "keywords": [str(k).strip() for k in d.get("keywords") or [] if str(k).strip()],
                "confidence": str(d.get("confidence") or "trung_binh"),
                "_ext": [info.get("ext_point_1"), info.get("ext_point_2")],
                "_first_part": str(d.get("part") or "").strip(),
                "_first_feature": str(d.get("feature") or "").strip(),
            })
    rank = {"cao": 0, "trung_binh": 1, "thap": 2}
    by_h: Dict[str, Dict[str, Any]] = {}
    for d in dims:
        cur = by_h.get(d["handle"])
        if cur is None or rank.get(d["confidence"], 1) < rank.get(cur["confidence"], 1):
            by_h[d["handle"]] = d
    dims = list(by_h.values())
    if not dims and not (no_dims and (parts or summaries)):
        raise ValueError("AI chưa nhận diện được kích thước nào trên bản vẽ.")
    product_name = _product_name_from_titles(
        document_id, [j["title"] for j in jobs],
        [str((ai or {}).get("product_name") or "").strip() for ai in results]) or product_name
    result = {
        "document_id": document_id,
        "product_name": product_name,
        "summary": summaries,
        "parts": list(parts.values()),
        "views": views,
        "dimensions": dims,
    }
    if no_dims:
        has_dim = len(doc.modelspace().query("DIMENSION")) > 0
        result["edit_limitation"] = NO_DIMENSION_NOTE if not has_dim else (
            "AI chưa gắn được kích thước nào của bản vẽ với hình chiếu, nên chưa tự sửa kích thước được; "
            "bạn vẫn hỏi đáp và sửa chữ, ghi chú, bảng kê bình thường.")
    first_parts = {k: dict(v) for k, v in parts.items()}
    limitation = result.get("edit_limitation")
    if dims:
        try:
            result = _consolidate(result)
        except Exception as err:
            logger.warning("Understanding consolidation skipped (%s): %s", document_id, err)
            assign_feature_groups(result["dimensions"])
    if limitation:
        result["edit_limitation"] = limitation
    titles = [j["title"] for j in jobs]
    product_code = _product_code(document_id, titles)
    try:
        _parts_from_part_sheets(result, product_code, {j["title"]: j.get("texts") or [] for j in jobs})
    except Exception as err:
        logger.warning("Part-sheet naming skipped (%s): %s", document_id, err)
    _attach_part_details(result, first_parts)
    for d in result["dimensions"]:
        for k in ("_ext", "_first_part", "_first_feature"):
            d.pop(k, None)
    try:
        _apply_shown_values(document_id, result, doc)
    except Exception as err:
        logger.warning("Shown values skipped (%s): %s", document_id, err)
    return result


# ---------------------------------------------------------------------------
# Dùng kết quả: tóm tắt cho chat & khoanh vùng kích thước theo tên chi tiết trong yêu cầu
# ---------------------------------------------------------------------------

def feature_catalog(understanding: Dict[str, Any], current_values: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Gom theo (chi tiết, đặc trưng): mỗi mục kèm giá trị và các hình chiếu chứa nó — gọn để đưa vào chat."""
    groups: Dict[tuple, Dict[str, Any]] = {}
    for d in understanding.get("dimensions") or []:
        # Mỗi nhóm hình học (cùng đặc trưng thật) một dòng, kể cả khi AI đặt trùng tên cho hai nhóm khác nhau
        k = (d.get("part") or "", d.get("feature") or "", d.get("group") or d["handle"])
        val = (current_values or {}).get(d["handle"]) or (f"{d['value']:g}")
        g = groups.setdefault(k, {
            "chi_tiet": k[0], "dac_trung": k[1], "gia_tri": [], "goi_la": [], "so_hinh_chieu": set(),
            "phuong": "ngang" if str(d.get("group") or "").startswith("H") else "đứng",
        })
        if val not in g["gia_tri"]:
            g["gia_tri"].append(val)
        for kw in d.get("keywords") or []:
            if kw not in g["goi_la"] and len(g["goi_la"]) < 5:
                g["goi_la"].append(kw)
        g["so_hinh_chieu"].add(d.get("view_id"))
    out = []
    for g in groups.values():
        g["so_hinh_chieu"] = len(g["so_hinh_chieu"])
        out.append(g)
    out.sort(key=lambda g: (g["chi_tiet"], g["dac_trung"]))
    return out


_STOP = {"doi", "thanh", "len", "xuong", "sang", "tu", "o", "cua", "cho", "va", "lam", "tang", "giam", "mm",
         "chi", "phan", "kich", "thuoc", "giu", "nguyen", "dong", "thoi", "toi", "giup", "nhe", "lai", "sua"}


_CONNECTOR_RE = re.compile(
    # Dấu chấm hết câu ('... 31. đổi 334...') / sau số thứ tự ('1. đổi'), không phải dấu thập phân (2.5)
    r"[,;\n]|\.(?=\s|$)|\b(?:va|dong thoi|roi|sau do|cung luc|cung voi|tiep theo|them nua|con nua|ngoai ra)\b"
)
_PAIR_SPAN_RE = re.compile(
    r"(?:\b(?:doi|sua|chinh|thay|tang|giam)\s+)?(?:\btu\s*)?\d+(?:\.\d+)?\s*(?:mm)?\s*"
    r"(?:thanh|sang|len|xuong|ve|toi|den|con|bang|->|=>|→|➔)\s*\d+(?:\.\d+)?(?:\s*mm)?"
)
_LEAD_VERBS_RE = re.compile(r"\b(?:doi|sua|chinh|thay|tang|giam|lai|giup|hay|vui long|nho|cho|toi|minh|em|anh|ban)\b")


def _split_request_clauses(req_norm: str) -> List[str]:
    """Tách yêu cầu nhiều thay đổi thành từng mệnh đề, mỗi mệnh đề một cặp số + tên chi tiết của nó.
    Ngăn bởi dấu câu / từ nối (và, rồi, sau đó, cùng lúc...) / số thứ tự '1.' '2)'. Đoạn không có từ nối mà chứa nhiều
    cặp: tên đứng TRƯỚC số ('đoạn đỉnh 30→31 thân 334→333') thì cắt sau mỗi cặp, đứng SAU số ('đổi 30 thành 31 ở
    đoạn đỉnh đổi 334 thành 333 ở thân') thì cắt trước cặp kế tiếp."""
    s_all = re.sub(r"(?<=\d),(?=\d)", ".", req_norm or "")
    out: List[str] = []
    for seg in _CONNECTOR_RE.split(s_all):
        seg = (seg or "").strip()
        spans = [m.span() for m in _PAIR_SPAN_RE.finditer(seg)]
        # Số thứ tự của dòng kế tiếp dính vào cuối ('... ở đoạn đỉnh 2' trong '1. ... 2. ...')
        tail = re.search(r"(?:^|\s)\d{1,2}$", seg)
        if tail and (not spans or spans[-1][1] <= tail.start()):
            seg = seg[: tail.start()].strip()
            spans = [m.span() for m in _PAIR_SPAN_RE.finditer(seg)]
        if not seg:
            continue
        if len(spans) <= 1:
            out.append(seg)
            continue
        lead = _LEAD_VERBS_RE.sub(" ", seg[: spans[0][0]]).strip()
        suffix_style = not lead
        prev = 0
        for i in range(1, len(spans)):
            cut = spans[i][0] if suffix_style else spans[i - 1][1]
            out.append(seg[prev:cut].strip())
            prev = cut
        out.append(seg[prev:].strip())
    return [c for c in out if c]


def _clauses_for_pair(req_norm: str, old: float, new: float) -> List[str]:
    """MỌI mệnh đề chứa cặp số này (một cặp có thể lặp lại cho nhiều chi tiết)."""
    clauses = _split_request_clauses(req_norm)
    o_re = rf"(?<![\d.]){re.escape(f'{old:g}')}(?![\d.])"
    n_re = rf"(?<![\d.]){re.escape(f'{new:g}')}(?![\d.])"
    pat = re.compile(rf"{o_re}.*?{n_re}")
    pat_rev = re.compile(rf"{n_re}\s*(?:mm)?\s*\(\s*(?:dang|hien|cu|truoc|old|current)[^)]*?{o_re}")
    hits = [c for c in clauses if pat.search(c) or pat_rev.search(c)]
    if hits:
        return hits
    return [req_norm] if len(clauses) <= 1 else []


def _clause_for_pair(req_norm: str, old: float, new: float) -> str:
    clauses = _split_request_clauses(req_norm)
    o_re = rf"(?<![\d.]){re.escape(f'{old:g}')}(?![\d.])"
    n_re = rf"(?<![\d.]){re.escape(f'{new:g}')}(?![\d.])"
    pat = re.compile(rf"{o_re}.*?{n_re}")
    # "31 (đang 30)": số mới đứng trước số cũ
    pat_rev = re.compile(rf"{n_re}\s*(?:mm)?\s*\(\s*(?:dang|hien|cu|truoc|old|current)[^)]*?{o_re}")
    for c in clauses:
        cc = re.sub(r"(?<=\d),(?=\d)", ".", c)
        if pat.search(cc) or pat_rev.search(cc):
            return c
    return req_norm if len(clauses) <= 1 else ""


def _mentions(clause: str, phrases: List[str]) -> int:
    """Độ dài cụm từ khóa dài nhất xuất hiện trọn từ trong mệnh đề (0 = không có)."""
    best = 0
    for ph in phrases:
        p = _norm(ph)
        words = [w for w in re.findall(r"[a-z0-9]+", p) if w not in _STOP]
        if not words:
            continue
        p_clean = " ".join(re.findall(r"[a-z0-9]+", p))
        if re.search(rf"\b{re.escape(p_clean)}\b", clause):
            best = max(best, len(p_clean))
            continue
        # Người dùng thường gọi gọn: "tấm đế" thay vì "độ dày tấm đế", "đế dày" ... -> bỏ các từ chỉ loại số đo,
        # khớp phần lõi (cả cụm, hoặc đủ mọi từ lõi theo thứ tự bất kỳ)
        core = re.sub(_MEASURE_WORDS, " ", f" {p_clean} ")
        core_words = [w for w in core.split() if w not in _STOP]
        if not core_words:
            continue
        core_clean = " ".join(core.split())
        cl_words = set(re.findall(r"[a-z0-9]+", clause))
        if re.search(rf"\b{re.escape(core_clean)}\b", clause):
            best = max(best, len(core_clean))
        elif all(w in cl_words for w in core_words) and len("".join(core_words)) >= 3:
            best = max(best, len(" ".join(core_words)) - 1)
        else:
            # Khớp một phần (vd "đế khóa" ~ "tấm đế khóa"): điểm thấp hơn khớp trọn để tên đầy đủ hơn luôn thắng
            hit = [w for w in core_words if w in cl_words and w not in _WEAK]
            if hit and len(hit) * 2 >= len(core_words):
                best = max(best, len("".join(hit)) // 2)
    return best


_WEAK = {"than", "tren", "duoi", "trai", "phai", "giua", "tong", "the", "cum", "khoi", "mat", "ben", "ngoai", "trong"}


_MEASURE_WORDS = re.compile(
    r"\b(do day|be day|chieu cao|chieu dai|chieu rong|be rong|do rong|do cao|duong kinh|ban kinh|khoang cach|"
    r"tong chieu|tong the|kich thuoc|do sau|be dai|cao|dai|rong|day)\b"
)


def focus_for_request(
    document_id: str, request_text: str, current_values: Optional[Dict[str, float]] = None
) -> Dict[float, Set[str]]:
    """{giá_trị_cũ: {handle,...}} cho các cặp 'A thành B' mà mệnh đề có nêu tên chi tiết / đặc trưng AI đã hiểu.
    Cặp không nêu tên chi tiết -> không khoanh vùng (giữ cách sửa theo giá trị như trước)."""
    und = ready_understanding(document_id)
    if not und or not request_text:
        return {}
    from backend.services.cad_chat_service import _extract_pairs

    req_norm = _norm(request_text)
    parts_alias = {
        p["name"]: [p["name"]] + list(p.get("aliases") or [])
        for p in und.get("parts") or [] if p.get("name")
    }
    focus: Dict[float, Set[str]] = {}
    # Cùng một cặp số có thể nêu ở NHIỀU mệnh đề cho nhiều chi tiết khác nhau ("đổi 30 thành 31 ở đoạn đỉnh, đổi 30
    # thành 31 ở vị trí định vị..."): khoanh vùng theo TỪNG mệnh đề rồi gộp, không chỉ mệnh đề đầu tiên.
    jobs: List[tuple] = []
    for pair in _extract_pairs(request_text):
        clauses = _clauses_for_pair(req_norm, pair["old"], pair["new"])
        jobs.extend((pair, c) for c in clauses)
    for pair, clause in jobs:
        # Giá trị HIỆN TẠI (bản sửa đang mở có thể khác bản gốc AI đã quan sát; handle không đổi)
        cands = [
            d for d in und.get("dimensions") or []
            if abs(float((current_values or {}).get(d["handle"], d["value"])) - pair["old"]) <= 0.05
        ]
        # Loại kích thước phải hợp chữ trong câu: "độ dày / chiều cao / khoảng cách..." là kích thước thẳng, không phải
        # đường kính lỗ "4x Ø5" trùng số; "đường kính / bán kính / R / Ø" thì ngược lại.
        round_word = re.search(r"\b(?:duong\s*kinh|ban\s*kinh|phi|lo|r\s*\d|bo\s*goc|cung)\b|ø|%%c", clause)
        linear_word = re.search(r"\b(?:do\s*day|be\s*day|chieu\s*(?:cao|dai|rong|sau|ngang)|khoang\s*cach|be\s*rong|tiet\s*dien)\b", clause)
        if linear_word and not round_word:
            cands = [d for d in cands if d.get("kind") not in ("diameter", "radius")] or cands
        elif round_word and not linear_word:
            cands = [d for d in cands if d.get("kind") in ("diameter", "radius")] or cands
        if not cands:
            continue
        # "TẤT CẢ / toàn bộ / mọi ... 1.5 thành 1": người dùng muốn đổi mọi chỗ cùng loại kích thước (vd mọi độ dày tấm 1.5),
        # không chỉ một chi tiết khớp tên nhất. Lọc theo loại kích thước câu nêu (độ dày / chiều cao / ...), không theo tên.
        if re.search(r"\b(?:tat\s*ca|toan\s*bo|moi|het\s*thay|all)\b", clause):
            kind_roots = []
            if re.search(r"\b(?:do\s*day|chieu\s*day|be\s*day|day|vat\s*lieu|sat\s*tam|ton|ly)\b", clause):
                kind_roots = ["day"]
            elif re.search(r"\bchieu\s*cao|\bcao\b", clause):
                kind_roots = ["cao"]
            elif re.search(r"\bchieu\s*dai|\bdai\b", clause):
                kind_roots = ["dai"]
            elif re.search(r"\bchieu\s*rong|\brong\b|\bngang\b", clause):
                kind_roots = ["rong", "ngang"]
            sel = [d for d in cands
                   if not kind_roots or any(re.search(rf"\b{k}\b", _norm(d.get("feature") or "")) for k in kind_roots)]
            if sel:
                focus.setdefault(pair["old"], set()).update(d["handle"] for d in sel)
                continue
        # Ưu tiên khớp theo đặc trưng (vd "tấm đế"); không có thì theo tên chi tiết (vd "móc" -> mọi kích thước của móc)
        feat_score = {d["handle"]: _mentions(clause, [d.get("feature") or ""] + list(d.get("keywords") or [])) for d in cands}
        best = max(feat_score.values() or [0])
        if best:
            top = {h for h, s in feat_score.items() if s == best}
            # Hòa điểm: đặc trưng có TÊN khớp trọn câu thắng đặc trưng chỉ khớp qua từ khóa
            # ("khoảng cách tâm lỗ" ≠ "khoảng cách tâm lỗ giữa" dù tên sau có từ khóa giống tên trước)
            by_name = {d["handle"] for d in cands if d["handle"] in top and _mentions(clause, [d.get("feature") or ""]) == best}
            focus.setdefault(pair["old"], set()).update(by_name or top)
            continue
        part_score = {d["handle"]: _mentions(clause, parts_alias.get(d.get("part") or "", [d.get("part") or ""])) for d in cands}
        best = max(part_score.values() or [0])
        if best:
            focus.setdefault(pair["old"], set()).update(h for h, s in part_score.items() if s == best)
    return focus
