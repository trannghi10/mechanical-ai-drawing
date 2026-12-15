"""Capability discovery independent of frame detection or AI inference."""
import json
import threading
from cad.capabilities import report, public, VERSION
from cad.edit_engine import digest
from backend.services import catalog_service as storage

_CAP_LOCKS = {}
_CAP_GUARD = threading.Lock()


def _doc_lock(document_id: str) -> threading.Lock:
    with _CAP_GUARD:
        lk = _CAP_LOCKS.get(document_id)
        if lk is None:
            lk = threading.Lock()
            _CAP_LOCKS[document_id] = lk
        return lk


def get(document_id, offset=0, limit=50):
    folder = storage.folder(document_id)
    status = storage.read_status(document_id)
    if status['status'] != 'ready':
        raise ValueError('Cần đọc xong tài liệu trước khi kiểm kê khả năng CAD')
    dxf_path = folder / status['dxf']
    cache = folder / 'cad-capabilities-v1.json'
    dxf_hash = digest(dxf_path)

    with _doc_lock(document_id):
        if cache.exists():
            try:
                old = json.loads(cache.read_text(encoding='utf8'))
                if old.get('version') == VERSION and old.get('source_hash') == dxf_hash:
                    return public(old, offset, limit)
            except Exception:
                pass
        result = report(dxf_path)
        storage.write_json(cache, result)
        return public(result, offset, limit)
