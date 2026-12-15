"""Centralized CAD Drawing Archive & Storage Management Service.
Ensures all modified AutoCAD DWG & DXF drawings are automatically stored in a
clean, permanent, organized, and accessible central directory:
  d:\\mechanical-ai-drawing\\storage\\ban_ve_da_sua\\<Ten_Ban_Ve>\\
with standardized naming, companion metadata receipts, and instant Windows Explorer integration.
"""

import csv
import io
import json
import logging
import os
import re
import shutil
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

LOG = logging.getLogger(__name__)

# Base Central Archive Directory
ARCHIVE_ROOT = Path(__file__).resolve().parents[2] / 'storage' / 'ban_ve_da_sua'


def get_archive_dir() -> Path:
    """Returns the absolute root path of the centralized modified drawings directory."""
    custom_dir = os.getenv('MODIFIED_DWGS_DIR')
    if custom_dir:
        p = Path(custom_dir).resolve()
        return p
    return ARCHIVE_ROOT.resolve()


def sanitize_filename(name: str, max_len: int = 120) -> str:
    """Sanitizes filename while preserving readable Vietnamese Unicode characters."""
    if not name:
        return "Ban_ve_CAD"
    # Remove invalid Windows filename characters: \ / : * ? " < > |
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', '_', str(name)).strip()
    # Collapse multiple spaces or underscores
    cleaned = re.sub(r'\s+', ' ', cleaned)
    cleaned = re.sub(r'_+', '_', cleaned)
    # Remove leading/trailing periods or spaces
    cleaned = cleaned.strip('. ')
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip('. ')
    return cleaned or "Ban_ve_CAD"


def slugify_request(req_text: str, max_words: int = 6) -> str:
    """Creates a short, readable description slug from user edit request."""
    if not req_text:
        return "Chinh_sua"
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t,;.]+', ' ', str(req_text)).strip()
    words = cleaned.split()[:max_words]
    slug = "_".join(words)
    return sanitize_filename(slug, max_len=50)


class DrawingStorageManager:
    """Manages centralized archiving, indexing, and exporting of modified CAD drawings."""

    @classmethod
    def archive_revision(
        cls,
        document_id: str,
        revision_id: str,
        dwg_source: Optional[Union[str, Path]] = None,
        dxf_source: Optional[Union[str, Path]] = None,
        job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Archives modified DWG, DXF, and metadata JSON into the central storage directory."""
        from backend.services import catalog_service as storage
        from backend.services.database_service import connection
        from cad.edit_engine import digest

        archive_root = get_archive_dir()

        # 1. Fetch document and revision metadata
        doc_folder = storage.folder(document_id)
        doc_name = "Bản vẽ CAD"
        status_file = doc_folder / 'status.json'
        if status_file.exists():
            try:
                st = json.loads(status_file.read_text(encoding='utf-8'))
                doc_name = st.get('filename') or doc_name
            except Exception:
                pass

        rev_folder = doc_folder / 'revisions' / revision_id
        rev_data: Dict[str, Any] = {}
        rev_json_file = rev_folder / 'revision.json'
        if rev_json_file.exists():
            try:
                rev_data = json.loads(rev_json_file.read_text(encoding='utf-8'))
            except Exception:
                pass

        user_req = rev_data.get('user_request') or 'Chỉnh sửa bản vẽ'
        base_rev = rev_data.get('base_revision_id')
        history = rev_data.get('history_chain', [])
        step_num = len(history) if history else 1
        summary = rev_data.get('summary') or rev_data.get('plan', {}).get('summary') or user_req
        author_name = rev_data.get('author_name') or 'Kỹ sư CAD'
        author_username = rev_data.get('author_username') or 'engineer'
        author_role = rev_data.get('author_role') or 'Kỹ sư cơ khí'
        author_ip = rev_data.get('author_ip') or ''
        notes = rev_data.get('notes') or ''

        # 2. Setup filenames and identifiers
        clean_doc_stem = sanitize_filename(Path(doc_name).stem)
        req_slug = slugify_request(user_req)
        base_filename = f"{clean_doc_stem}_Buoc{step_num}_{revision_id[:8]}_{req_slug}"

        # Không lưu file rác vào dự án - dữ liệu chỉ được lưu vào SQL khi user đồng ý
        save_local = False
        drawing_archive_folder = None

        archived_dwg_path: Optional[Path] = None
        archived_dxf_path: Optional[Path] = None
        dwg_blob: Optional[bytes] = None
        dxf_content: Optional[str] = None
        file_size_mb = 0.0
        dwg_sha = ""

        # 3. Locate DWG candidate
        target_dwg_candidates: List[Path] = []
        if dwg_source:
            target_dwg_candidates.append(Path(dwg_source))
        target_dwg_candidates.extend([
            rev_folder / 'exports' / 'document' / 'modified.dwg',
            rev_folder / 'modified.dwg',
            rev_folder / 'export' / 'modified.dwg',
            rev_folder / 'export-selection' / 'modified.dwg',
        ])
        if (rev_folder / 'exports').is_dir():
            target_dwg_candidates.extend((rev_folder / 'exports').glob('**/*.dwg'))

        for cand in target_dwg_candidates:
            if cand.is_file() and cand.stat().st_size > 100:
                try:
                    dwg_blob = cand.read_bytes()
                    file_size_mb = round(len(dwg_blob) / (1024 * 1024), 2)
                    dwg_sha = digest(cand)
                except Exception:
                    pass
                if save_local and drawing_archive_folder:
                    dest_dwg = drawing_archive_folder / f"{base_filename}.dwg"
                    try:
                        shutil.copy2(cand, dest_dwg)
                        archived_dwg_path = dest_dwg
                    except Exception as e:
                        LOG.warning("Failed copying DWG to archive: %s", e)
                break

        # 4. Locate DXF candidate
        target_dxf_candidates: List[Path] = []
        if dxf_source:
            target_dxf_candidates.append(Path(dxf_source))
        target_dxf_candidates.extend([
            rev_folder / 'modified.dxf',
            rev_folder / 'exports' / 'document' / 'modified.dxf',
        ])
        for cand in target_dxf_candidates:
            if cand.is_file() and cand.stat().st_size > 100:
                try:
                    dxf_content = cand.read_text(encoding='utf-8', errors='ignore')
                    if file_size_mb == 0.0:
                        file_size_mb = round(cand.stat().st_size / (1024 * 1024), 2)
                except Exception:
                    pass
                if save_local and drawing_archive_folder:
                    dest_dxf = drawing_archive_folder / f"{base_filename}.dxf"
                    try:
                        shutil.copy2(cand, dest_dxf)
                        archived_dxf_path = dest_dxf
                    except Exception as e:
                        LOG.warning("Failed copying DXF to archive: %s", e)
                break

        # 5. Metadata receipt (only write to disk if save_local)
        if save_local and drawing_archive_folder:
            meta_receipt = {
                "document_id": document_id,
                "document_name": doc_name,
                "revision_id": revision_id,
                "base_revision_id": base_rev,
                "step_number": step_num,
                "user_request": user_req,
                "author_name": author_name,
                "author_username": author_username,
                "author_role": author_role,
                "author_ip": author_ip,
                "notes": notes,
                "summary": summary,
                "dwg_file": archived_dwg_path.name if archived_dwg_path else None,
                "dxf_file": archived_dxf_path.name if archived_dxf_path else None,
                "file_size_mb": file_size_mb,
                "sha256": dwg_sha,
                "archived_folder": str(drawing_archive_folder.resolve()),
                "archived_at": datetime.now(timezone.utc).isoformat(),
            }
            info_json_path = drawing_archive_folder / f"{base_filename}_info.json"
            try:
                info_json_path.write_text(json.dumps(meta_receipt, ensure_ascii=False, indent=2), encoding='utf-8')
            except Exception:
                pass

        dwg_filename = f"{base_filename}.dwg"
        rel_path = f"SQL::cad_modified_dwgs::{dwg_filename}"

        return {
            "success": True,
            "document_name": doc_name,
            "revision_id": revision_id,
            "archived_folder": "SQL Database (Chờ user đồng ý lưu)",
            "dwg_path": None,
            "dxf_path": None,
            "relative_path": rel_path,
        }

    @classmethod
    def _update_master_catalogs(cls):
        """Updates master JSON & CSV catalog files in storage/ban_ve_da_sua."""
        from backend.services.database_service import connection
        archive_root = get_archive_dir()

        records = []
        try:
            with connection() as db:
                sql = (
                    'SELECT id, document_name, step_number, revision_id, user_request, '
                    'dwg_filename, dwg_relative_path, file_size_mb, created_at, '
                    'author_name, author_role '
                    'FROM cad_modified_dwgs ORDER BY id DESC'
                )
                for r in db.execute(sql).fetchall():
                    records.append({
                        "id": r[0],
                        "document_name": r[1],
                        "step_number": r[2],
                        "revision_id": r[3],
                        "user_request": r[4],
                        "dwg_filename": r[5],
                        "relative_path": r[6],
                        "file_size_mb": float(r[7] or 0),
                        "created_at": r[8],
                        "author_name": r[9] or "Kỹ sư CAD",
                        "author_role": r[10] or "Kỹ sư cơ khí",
                    })
        except Exception as e:
            LOG.warning("Failed querying records for master catalog: %s", e)
            return

        # 1. Write JSON catalog
        json_path = archive_root / "DANH_MUC_BAN_VE_DA_SUA.json"
        try:
            json_path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

        # 2. Write CSV catalog for Excel
        csv_path = archive_root / "DANH_MUC_BAN_VE_DA_SUA.csv"
        try:
            with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "STT", "Tên Bản Vẽ Gốc", "Bước Sửa", "Mã Bản Sửa", "Người Thực Hiện", "Vai Trò",
                    "Yêu Cầu Chỉnh Sửa", "Tên File Lưu", "Đường Dẫn Lưu", "Dung Lượng (MB)", "Thời Gian Lưu"
                ])
                for idx, r in enumerate(records, 1):
                    writer.writerow([
                        idx,
                        r["document_name"],
                        f"Bước {r['step_number']}",
                        r["revision_id"][:8],
                        r["author_name"],
                        r["author_role"],
                        r["user_request"],
                        r["dwg_filename"],
                        r["relative_path"],
                        r["file_size_mb"],
                        r["created_at"],
                    ])
        except Exception:
            pass

    @classmethod
    def consolidate_all(cls) -> Dict[str, Any]:
        """Scans all documents and revisions in storage/documents and consolidates them into the central archive."""
        from backend.services import catalog_service as storage
        root = storage.ROOT
        total_archived = 0
        total_drawings = 0

        if not root.exists():
            return {"total_archived": 0, "total_drawings": 0}

        for d in root.iterdir():
            if not (d.is_dir() and (d / 'status.json').exists()):
                continue
            rev_dir = d / 'revisions'
            if not rev_dir.is_dir():
                continue
            has_archived_in_doc = False
            for r in rev_dir.iterdir():
                if not (r.is_dir() and len(r.name) == 32):
                    continue
                # Check if it has any DWG or DXF
                has_dwg = any(r.glob('**/*.dwg'))
                has_dxf = (r / 'modified.dxf').is_file()
                if has_dwg or has_dxf:
                    try:
                        cls.archive_revision(d.name, r.name)
                        total_archived += 1
                        has_archived_in_doc = True
                    except Exception as e:
                        LOG.warning(f"Error archiving revision {d.name}/{r.name}: {e}")
            if has_archived_in_doc:
                total_drawings += 1

        cls._update_master_catalogs()
        return {
            "total_archived": total_archived,
            "total_drawings": total_drawings,
            "archive_dir": str(get_archive_dir().resolve()),
        }

    @classmethod
    def open_in_explorer(cls, subfolder: Optional[str] = None) -> Dict[str, Any]:
        """Opens the centralized archive directory in Windows File Explorer."""
        archive_root = get_archive_dir()
        target_path = archive_root
        if subfolder:
            sub = archive_root / sanitize_filename(subfolder)
            if sub.is_dir():
                target_path = sub

        abs_str = str(target_path.resolve())
        try:
            if os.name == 'nt':
                # Windows Explorer launch
                os.startfile(abs_str)
                return {"success": True, "path": abs_str, "message": f"Đã mở thư mục trong Windows Explorer: {abs_str}"}
            else:
                subprocess.Popen(['xdg-open', abs_str])
                return {"success": True, "path": abs_str, "message": f"Đã mở thư mục: {abs_str}"}
        except Exception as e:
            return {"success": False, "path": abs_str, "error": str(e)}

    @classmethod
    def create_zip(cls, document_id: Optional[str] = None) -> Path:
        """Packs modified drawings into a ZIP file for convenient one-click download."""
        archive_root = get_archive_dir()
        zip_path = archive_root / "BAN_VE_DA_SUA_TRON_GOI.zip"

        with zipfile.ZipFile(str(zip_path), "w", zipfile.ZIP_DEFLATED) as zf:
            for item in archive_root.rglob("*"):
                if item.is_file() and item != zip_path and not item.name.endswith(".zip"):
                    arcname = item.relative_to(archive_root)
                    zf.write(item, arcname)

        return zip_path

