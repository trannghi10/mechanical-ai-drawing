"""CAD Drawing Sheets and Components service for mechanical engineering drawings.
Trích xuất toàn bộ Khung bản vẽ (Drawing Sheets) và các Block chi tiết thực thụ từ file DWG/DXF,
loại bỏ 100% các block kích thước rác (*D..., _D_..., _ARCHTICK...).
"""
import json
import re
import threading
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
from cad.catalog import load_document, block_text, CAD_LOCK
from backend.services import catalog_service as storage


_BLK_LOCKS_GUARD = threading.Lock()
_BLK_LOCKS: Dict[str, threading.Lock] = {}
_BLK_MEM_CACHE: Dict[str, Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}


def _doc_lock(document_id: str) -> threading.Lock:
    with _BLK_LOCKS_GUARD:
        lock = _BLK_LOCKS.get(document_id)
        if lock is None:
            lock = threading.Lock()
            _BLK_LOCKS[document_id] = lock
        return lock


def _stat_sig(file_path: Path) -> Optional[List[int]]:
    if not file_path.is_file():
        return None
    st = file_path.stat()
    return [int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))]


def _blocks_cache_sig(path: Path, source: Path, dxf_rel: str) -> Tuple[Any, ...]:
    return (
        1,
        dxf_rel,
        tuple(_stat_sig(source) or ()),
        tuple(_stat_sig(path / "sheets-v3.json") or ()),
        tuple(_stat_sig(path / "exclusions-v1.json") or ()),
    )


DIM_ARROW_NAMES = {
    '_ARCHTICK', '_OBLIQUE', '_DOT', '_DOTSMALL', '_DOTBLANK',
    '_OPEN', '_OPEN90', '_OPEN30', '_CLOSED', '_CLOSEDFILLED',
    '_CLOSED_BLANK', '_DATUM', '_DATUMTRIANGLE', '_INTEGRAL',
    '_BOX', '_BOXFILLED', '_SMALL', '_NONE'
}


def is_dimension_or_system_block(name: str) -> bool:
    """Loại bỏ các block kích thước (*D..., _D_..., _ArchTick...), bảng BOM (*T...), ghi chú SW và khung tên mẫu.
    Giữ lại 100% các block chi tiết, block copy (A$C...), block động (*U...) và linh kiện cơ khí thực thụ.
    """
    if not name:
        return True
    name_upper = name.upper()
    if name_upper in ('*MODEL_SPACE', '*PAPER_SPACE', 'MODEL', 'PAPER'):
        return True
    # Kích thước AutoCAD (*D1, *D2... hoặc _D_1, D_123)
    if re.match(r'^\*?_?D_?\d+', name_upper):
        return True
    # Bảng AutoCAD tự sinh (*T1, *T2...)
    if re.match(r'^\*T\d+', name_upper):
        return True
    # Đầu mũi tên kích thước chuẩn
    if name_upper in DIM_ARROW_NAMES:
        return True
    # Ký hiệu tâm đường tròn / dấu gióng kích thước
    if 'CENTERMARKSYMBOL' in name_upper or name_upper == 'GENAXEH':
        return True
    # Ghi chú SolidWorks, bảng annotation
    if 'SW_NOTE' in name_upper or 'SW_TABLE' in name_upper:
        return True
    # Khung tên, khung bản vẽ mẫu (Khung sua, ẢERHAEEH, TITLE_BLOCK...) - đã được trích xuất thành Khung bản vẽ (Sheets)
    if any(k in name_upper for k in ('KHUNG', 'BORDER', 'TITLE_BLOCK', 'TITLEBLOCK', 'ẢERHAEEH', 'AERHAEEH', 'KHUNGTEN', 'SEDFSF', 'SÉDFSF', 'YUIYU')):
        return True
    return False


def get_all_document_blocks(document_id: str) -> Dict[str, Any]:
    """Trích xuất toàn bộ Khung bản vẽ (Drawing Sheets) và các Block chi tiết người dùng
    cho người dùng chọn sửa trong giao diện. Có cache RAM + ổ đĩa và khóa per-document để
    chống nghẽn khi nhiều tab/client gọi song song.
    """
    path = storage.folder(document_id)
    status = storage.read_status(document_id)
    if status.get("status") != "ready":
        return {
            "document_id": document_id,
            "filename": status.get("filename", ""),
            "status": status.get("status", "reading"),
            "is_ready": False,
            "total_sheets": 0,
            "total_blocks": 0,
            "total_items": 0,
            "items": [],
            "blocks": [],
            "message": "Bản vẽ đang được đọc và chuyển đổi; vui lòng chờ giây lát..."
        }

    dxf_rel = status.get("dxf")
    if not dxf_rel:
        raise FileNotFoundError("Không tìm thấy file CAD đã chuyển đổi.")

    source = path / dxf_rel
    if not source.is_file():
        raise FileNotFoundError(f"File CAD không tồn tại: {dxf_rel}")

    sig = _blocks_cache_sig(path, source, dxf_rel)
    mem_entry = _BLK_MEM_CACHE.get(document_id)
    if mem_entry is not None and mem_entry[0] == sig:
        return mem_entry[1]

    cache_file = path / "blocks-v1.json"
    with _doc_lock(document_id):
        sig = _blocks_cache_sig(path, source, dxf_rel)
        mem_entry = _BLK_MEM_CACHE.get(document_id)
        if mem_entry is not None and mem_entry[0] == sig:
            return mem_entry[1]

        if cache_file.is_file():
            try:
                disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
                disk_sig = disk_data.get("cache_sig")
                payload = disk_data.get("payload")
                if isinstance(disk_sig, list) and tuple(tuple(x) if isinstance(x, list) else x for x in disk_sig) == sig and isinstance(payload, dict):
                    _BLK_MEM_CACHE[document_id] = (sig, payload)
                    return payload
            except Exception:
                pass

        payload = _compute_document_blocks(document_id, path, status, source)
        final_sig = _blocks_cache_sig(path, source, dxf_rel)
        try:
            storage.write_json(
                cache_file,
                {
                    "cache_sig": [list(x) if isinstance(x, tuple) else x for x in final_sig],
                    "payload": payload,
                },
            )
        except Exception:
            pass
        _BLK_MEM_CACHE[document_id] = (final_sig, payload)
        return payload


def _compute_document_blocks(
    document_id: str,
    path: Path,
    status: Dict[str, Any],
    source: Path,
) -> Dict[str, Any]:
    items_list = []

    # =========================================================================
    # 1. ƯU TIÊN SỐ 1: TOÀN BỘ KHUNG BẢN VẼ (DRAWING SHEETS / TỜ BẢN VẼ)
    # =========================================================================
    sheets_file = path / 'sheets-v3.json'
    sheets = []
    from cad.sheets import SHEET_VERSION, discarded
    if sheets_file.exists():
        try:
            sheets_data = json.loads(sheets_file.read_text(encoding='utf-8'))
            if sheets_data.get('version') == SHEET_VERSION:
                sheets = sheets_data.get('items', [])
        except Exception:
            sheets = []

    if not sheets:
        try:
            from cad.sheets import discover_sheets
            with CAD_LOCK:
                sheets = discover_sheets(source)
                import hashlib
                source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
                storage.write_json(sheets_file, {
                    'items': sheets,
                    'version': SHEET_VERSION,
                    'source_hash': source_hash
                })
        except Exception:
            sheets = []

    # Loại bỏ các khung bản vẽ gạch chéo / hủy bỏ (excluded regions / ids)
    ex_file = path / 'exclusions-v1.json'
    ex_data = {}
    try:
        from backend.services.exclusion_service import exclusions as read_exclusions
        cat_data = storage.catalog(document_id)
        ex_data = read_exclusions(document_id, cat_data.get('items', []))
    except Exception:
        ex_data = json.loads(ex_file.read_text(encoding='utf-8')) if ex_file.exists() else {}
    ex_regions = ex_data.get('regions', [])
    ex_ids = set(ex_data.get('ids', []))

    if ex_regions or ex_ids:
        sheets = [s for s in sheets if s['id'] not in ex_ids and not (s.get('bbox') and discarded(s['bbox'], s.get('layout', 'Model'), ex_regions))]

    for s in sheets:
        bbox = s.get('bbox', [0, 0, 0, 0])
        w = round(abs(bbox[2] - bbox[0]), 1) if len(bbox) >= 4 else 0.0
        h = round(abs(bbox[3] - bbox[1]), 1) if len(bbox) >= 4 else 0.0
        size_str = f"{w}x{h}mm" if w and h else ""

        # Trích xuất thông tin hữu ích từ texts trong khung tên
        texts = s.get('texts', [])
        part_code = ""
        material = ""
        quantity = ""
        sheet_no = ""

        for t in texts:
            t_clean = t.replace('\n', ' ').strip()
            if any(k in t_clean for k in ('Mã TP', 'Mã BTP', 'Mã :')) and not part_code:
                part_code = t_clean
            elif any(k in t_clean for k in ('Vật Liệu:', 'Sắt tấm', 'Inox', 'Nhôm')) and not material:
                material = t_clean
            elif any(k in t_clean for k in ('Số Lượng:', 'SL:')) and not quantity:
                quantity = t_clean
            elif 'Số Tờ:' in t_clean or 'Tờ ' in t_clean:
                sheet_no = t_clean

        meta_snippets = [p for p in [part_code, material, quantity] if p]
        meta_label = ' · '.join(meta_snippets) if meta_snippets else 'Khung bản vẽ gia công'

        items_list.append({
            "id": s["id"],
            "kind": "sheet",
            "name": s.get("name", f"Khung #{s['id']}"),
            "display_name": s.get("display_name") or s.get("name", f"Khung #{s['id']}"),
            "category": "sheet",
            "category_label": "Khung bản vẽ",
            "category_icon": "📄",
            "bounding_size": size_str,
            "width_mm": w,
            "height_mm": h,
            "layout": s.get("layout", "Model"),
            "meta_label": meta_label,
            "texts": texts[:12],
            "instance_count": 1,
            "preview_url": f"/documents/{document_id}/sheets/{s['id']}/preview?v=9",
        })

    # =========================================================================
    # 2. KHỐI BLOCK THỰC THỤ DO NGƯỜI DÙNG TẠO / BLOCK CAD / LINH KIỆN CƠ KHÍ
    # =========================================================================
    try:
        doc = load_document(str(source))
        geom_types = {
            'LINE', 'LWPOLYLINE', 'POLYLINE', 'ARC', 'CIRCLE', 'ELLIPSE',
            'SPLINE', 'SOLID', '3DFACE', 'REGION', '3DSOLID', 'BODY', 'MESH'
        }

        # Thu thập số lượng INSERT từ cả layout và các block lồng nhau
        usages = Counter()
        insert_handles = {}
        for space in doc.layouts:
            for entity in space:
                if entity.dxftype() == 'INSERT':
                    b_name = entity.dxf.name
                    usages[b_name] += 1
                    insert_handles.setdefault(b_name, []).append(entity.dxf.handle)

        for blk in doc.blocks:
            if is_dimension_or_system_block(blk.name):
                continue
            for entity in blk:
                if entity.dxftype() == 'INSERT':
                    b_name = entity.dxf.name
                    usages[b_name] += 1
                    insert_handles.setdefault(b_name, []).append(entity.dxf.handle)

        STANDARD_FASTENERS = (
            'SCREW', 'BOLT', 'NUT', 'WASHER', 'PIN', 'CSK', 'EPIN', 'DOWEL',
            'VIT', 'BULONG', 'BU_LONG', 'DAI_OC', 'LONG_DEN', 'VONG_DEM',
            'CHOT', 'TAN_RUT', 'TĂNG ĐƯA', 'TÁN RÚT', 'GH203', 'GH304'
        )

        for block in doc.blocks:
            b_name = block.name
            if is_dimension_or_system_block(b_name):
                continue

            block_ents = list(block)
            if not block_ents:
                continue

            has_geom = any(e.dxftype() in geom_types for e in block_ents)
            has_text = any(e.dxftype() in ('TEXT', 'MTEXT', 'ATTRIB', 'ATTDEF') for e in block_ents)
            if not has_geom and not has_text:
                continue

            b_size = ""
            bw, bh = 0.0, 0.0
            try:
                import ezdxf.bbox
                box = ezdxf.bbox.extents(block_ents)
                if box.has_data:
                    bw = round(box.size.x, 1)
                    bh = round(box.size.y, 1)
                    b_size = f"{bw}x{bh}mm"
            except Exception:
                pass

            # Bỏ qua các block quá bé dưới 5mm không có text và chỉ có 1-2 nét rác
            if bw < 5 and bh < 5 and len(block_ents) <= 2 and not has_text:
                continue

            handle = getattr(getattr(block, 'block_record', None), 'dxf', None)
            h_str = getattr(handle, 'handle', None) or getattr(getattr(block, 'block', None), 'dxf', None)
            h_val = getattr(h_str, 'handle', b_name) if hasattr(h_str, 'handle') else (h_str or b_name)

            target_id = insert_handles.get(b_name, [str(h_val)])[0]
            if target_id in ex_ids:
                continue
            inst_count = usages.get(b_name, 0)
            if inst_count == 0:
                continue

            # Tự động định danh và tạo nhãn trực quan cho người dùng
            b_name_upper = b_name.upper()
            texts = block_text(doc, b_name)[:8]

            if any(k in b_name_upper for k in STANDARD_FASTENERS):
                display_name = f"Chi tiết tiêu chuẩn: {b_name}" + (f" ({b_size})" if b_size else "")
                cat_label = "Linh kiện tiêu chuẩn"
                cat_icon = "🔩"
            elif any(k in b_name_upper for k in ('KHUNG', 'BORDER', 'TITLE')):
                display_name = f"Khung/Bảng: {b_name}" + (f" ({b_size})" if b_size else "")
                cat_label = "Khung bản vẽ/Bảng"
                cat_icon = "📋"
            elif b_name.startswith(('A$C', '*U', '$')):
                # Block copy hoặc block động từ AutoCAD
                text_snip = f' · "{texts[0].strip()[:20]}"' if texts and texts[0].strip() else ""
                display_name = f"Chi tiết CAD: {b_name} ({b_size or f'{len(block_ents)} nét'}{text_snip})"
                cat_label = "Chi tiết CAD"
                cat_icon = "⚙️"
            else:
                display_name = f"Block: {b_name}" + (f" ({b_size})" if b_size else "")
                cat_label = "Block chi tiết"
                cat_icon = "⚙️"

            meta_label = f"Xuất hiện: {inst_count} vị trí trong bản vẽ" if inst_count > 0 else f"Khối CAD ({len(block_ents)} đối tượng)"

            items_list.append({
                "id": target_id,
                "kind": "block",
                "name": b_name,
                "display_name": display_name,
                "category": "user_block",
                "category_label": cat_label,
                "category_icon": cat_icon,
                "bounding_size": b_size,
                "width_mm": bw,
                "height_mm": bh,
                "layout": "Model",
                "meta_label": meta_label,
                "texts": texts,
                "instance_count": inst_count,
                "preview_url": f"/documents/{document_id}/items/{target_id}/preview?v=7",
            })
    except Exception as e:
        pass

    # Sắp xếp: Khung bản vẽ (sheet) lên đầu tiên 100%!
    items_list.sort(key=lambda x: (
        0 if x["kind"] == "sheet" else 1,
        -x.get("instance_count", 0),
        x["name"].lower()
    ))

    sheet_count = sum(1 for x in items_list if x["kind"] == "sheet")
    block_count = sum(1 for x in items_list if x["kind"] == "block")

    return {
        "document_id": document_id,
        "filename": status.get("filename", ""),
        "status": "ready",
        "is_ready": True,
        "total_sheets": sheet_count,
        "total_blocks": block_count,
        "total_items": len(items_list),
        "items": items_list,
        # Giữ tương thích ngược với blocks
        "blocks": items_list
    }
