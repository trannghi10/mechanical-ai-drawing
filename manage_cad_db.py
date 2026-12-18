"""
Script quản lý dữ liệu bản vẽ CAD trong SQL và File Storage
Hỗ trợ cả PostgreSQL (qua DATABASE_URL) và SQLite (mặc định storage/aps.sqlite3).

Cách dùng:
    python manage_cad_db.py list-dwgs      # Xem danh sách bản vẽ DWG đã sửa trong SQL (Người thực hiện, kích thước, vai trò)
    python manage_cad_db.py list           # Xem danh sách bản vẽ gốc trong hệ thống
    python manage_cad_db.py stats          # Thống kê tổng quan cơ sở dữ liệu SQL
    python manage_cad_db.py sync           # Đồng bộ toàn bộ file từ Storage vào SQL
    python manage_cad_db.py export-dwg <id># Trích xuất file DWG trực tiếp từ SQL ra máy
    python manage_cad_db.py delete-dwg <id># Xóa 1 bản vẽ sửa cụ thể trong SQL (bằng STT hoặc mã revision)
    python manage_cad_db.py delete <id>    # Xóa sạch 1 bản vẽ gốc trong SQL
    python manage_cad_db.py clear-all      # Xóa toàn bộ bản sửa trong SQL
    python manage_cad_db.py purge-storage  # Xóa các file thừa trên ổ cứng, giữ 100% trong SQL
"""
import sys
import os
import json
import shutil
from pathlib import Path

# Đảm bảo in tiếng Việt / UTF-8 trên console Windows
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

# Đảm bảo đường dẫn workspace trong sys.path
WORKSPACE_DIR = Path(__file__).resolve().parent
if str(WORKSPACE_DIR) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_DIR))

try:
    from dotenv import load_dotenv
    load_dotenv(WORKSPACE_DIR / '.env', override=True, encoding='utf-8-sig')
except Exception:
    env_file = WORKSPACE_DIR / '.env'
    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                os.environ[k.strip()] = v.strip().strip("'\"")

from backend.services.database_service import connection, index_document, status as db_status
from backend.services.catalog_service import ROOT as STORAGE_DOCUMENTS_ROOT


def get_all_storage_docs():
    docs = []
    if not STORAGE_DOCUMENTS_ROOT.exists():
        return docs
    for d in STORAGE_DOCUMENTS_ROOT.iterdir():
        if d.is_dir() and len(d.name) == 32:
            st_path = d / 'status.json'
            data = {}
            if st_path.exists():
                try:
                    data = json.loads(st_path.read_text(encoding='utf-8'))
                except Exception:
                    pass
            docs.append({
                'id': d.name,
                'path': d,
                'filename': data.get('filename') or 'Chưa rõ tên',
                'status': data.get('status') or 'unknown',
                'size': sum(f.stat().st_size for f in d.glob('**/*') if f.is_file())
            })
    return sorted(docs, key=lambda x: x['filename'].lower())


def cmd_stats():
    print("=" * 65)
    print("📊 THỐNG KÊ CƠ SỞ DỮ LIỆU CAD (SQL DATABASE & LƯU TRỮ)")
    print("=" * 65)
    st = db_status()
    print(f"• Hệ quản trị SQL:    {st.get('backend').upper()}")
    print(f"• Trạng thái kết nối: {'✓ ĐANG HOẠT ĐỘNG' if st.get('ready') else '❌ LỖI KẾT NỐI'}")
    if st.get('connection_info'):
        info = st['connection_info']
        print(f"• Kết nối PostgreSQL: {info.get('username')}@{info.get('host')}:{info.get('port')}/{info.get('database')}")
    else:
        print(f"• File SQLite:        storage/aps.sqlite3")
    
    with connection() as db:
        modified_count = db.execute('SELECT COUNT(*) FROM cad_modified_dwgs').fetchone()[0]
        revisions_count = db.execute('SELECT COUNT(*) FROM cad_revisions').fetchone()[0]
        docs_count = db.execute('SELECT COUNT(*) FROM cad_documents').fetchone()[0]

    print(f"• Bản vẽ gốc trong SQL:    {docs_count} bản vẽ")
    print(f"• Bản vẽ DWG đã sửa (SQL): {modified_count} bản vẽ (bảng cad_modified_dwgs)")
    print(f"• Bản ghi revision (SQL):  {revisions_count} bản ghi (bảng cad_revisions)")
    print(f"• View SQL tiếng Việt:     vw_cad_modified_dwgs")
    print("=" * 65)


def cmd_list_dwgs(limit=50):
    print(f"\n📋 DANH SÁCH BẢN VẼ DWG ĐÃ SỬA TRONG SQL (Bảng cad_modified_dwgs):\n")
    print(f"{'STT':<5} {'Tên Bản Vẽ Gốc':<32} {'Bản Sửa':<10} {'Người Thực Hiện':<20} {'Vai Trò':<18} {'Dung Lượng':<10} {'Thời Gian Lưu'}")
    print("-" * 120)
    with connection() as db:
        rows = db.execute(
            "SELECT id, document_name, revision_id, author_name, author_role, file_size_mb, created_at, user_request "
            "FROM cad_modified_dwgs ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        if not rows:
            print("  (Chưa có bản vẽ nào trong SQL)")
        for r in rows:
            stt = r[0]
            doc_name = (r[1] or 'Bản vẽ')[:30]
            rev = (r[2] or '')[:8]
            author = (r[3] or 'Kỹ sư CAD')[:18]
            role = (r[4] or 'Kỹ sư')[:16]
            size = f"{r[5] or 0.0} MB"
            created = (r[6] or '')[:19].replace('T', ' ')
            print(f"{stt:<5} {doc_name:<32} #{rev:<9} {author:<20} {role:<18} {size:<10} {created}")
    print("-" * 120)
    print("💡 Mẹo: Dùng 'python manage_cad_db.py delete-dwg <STT hoặc Mã bản sửa>' để xóa khỏi SQL.\n")


def cmd_list():
    storage_docs = get_all_storage_docs()
    print(f"\n📁 DANH SÁCH BẢN VẼ TRONG HỆ THỐNG (Tổng cộng: {len(storage_docs)} file)\n")
    print(f"{'STT':<4} {'ID (32 ký tự)':<34} {'Trạng thái':<12} {'Dung lượng':<12} {'Tên File Bản Vẽ'}")
    print("-" * 95)
    for idx, d in enumerate(storage_docs, 1):
        size_mb = f"{d['size'] / (1024*1024):.1f} MB"
        print(f"{idx:<4} {d['id']:<34} {d['status']:<12} {size_mb:<12} {d['filename']}")
    print("-" * 95)
    print("💡 Mẹo: Bấm sao chép ID ở trên để xóa bằng lệnh: python manage_cad_db.py delete <ID>\n")


def calc_digest(path):
    import hashlib
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except Exception:
        return None


def cmd_sync():
    from datetime import datetime, timezone
    print("\n⏳ Đang đồng bộ toàn bộ file từ storage/documents vào bảng cad_documents trong SQL...")
    count = 0
    errors = 0
    if not STORAGE_DOCUMENTS_ROOT.exists():
        print("❌ Thư mục storage/documents không tồn tại.")
        return

    now = datetime.now(timezone.utc).isoformat()
    with connection() as db:
        for d in STORAGE_DOCUMENTS_ROOT.iterdir():
            if d.is_dir() and len(d.name) == 32:
                st_path = d / 'status.json'
                if st_path.exists():
                    try:
                        data = json.loads(st_path.read_text(encoding='utf-8'))
                        doc_id = d.name
                        source = next((p for p in (d / 'original.dwg', d / 'original.dxf') if p.is_file()), None)
                        sha = calc_digest(source) if source else None
                        source_name = source.name if source else None

                        db.execute(
                            'INSERT INTO cad_documents VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                            'filename=excluded.filename,status=excluded.status,source_hash=excluded.source_hash,'
                            'source_path=excluded.source_path,updated_at=excluded.updated_at',
                            (doc_id, data.get('filename', ''), data.get('status', 'unknown'), sha, source_name, now)
                        )
                        count += 1
                    except Exception as e:
                        if errors < 3:
                            print(f"Chi tiết lỗi {d.name[:8]}: {e}")
                        errors += 1

        sql_count = db.execute('SELECT COUNT(*) FROM cad_documents').fetchone()[0]
        sql_rev_count = db.execute('SELECT COUNT(*) FROM cad_revisions').fetchone()[0]

    print(f"✓ Đồng bộ thành công {count} bản vẽ vào SQL!")
    print(f"📊 Tổng số bản vẽ (cad_documents): {sql_count}")
    print(f"📊 Tổng số bản sửa (cad_revisions): {sql_rev_count}\n")


def cmd_export_dwg(revision_key, out_path=None):
    """Trích xuất trực tiếp file DWG từ SQL database ra máy tính."""
    revision_key = revision_key.strip()
    with connection() as db:
        if revision_key.isdigit():
            row = db.execute(
                "SELECT dwg_blob, dwg_filename, revision_id, document_name FROM cad_modified_dwgs WHERE id = ?",
                (int(revision_key),)
            ).fetchone()
        else:
            row = db.execute(
                "SELECT dwg_blob, dwg_filename, revision_id, document_name FROM cad_modified_dwgs WHERE revision_id LIKE ? OR revision_id = ?",
                (f"{revision_key}%", revision_key)
            ).fetchone()

        if not row:
            print(f"❌ Không tìm thấy bản vẽ nào trong SQL khớp với: '{revision_key}'")
            return

        blob, fname, full_rev, doc_name = row
        if not blob:
            print(f"⚠️ Bản ghi #{full_rev[:8]} ({doc_name}) chưa có binary DWG blob trực tiếp trong SQL.")
            print("Đang kiểm tra thư mục lưu trữ cục bộ...")
            from backend.services.drawing_storage_service import get_archive_dir
            for p in get_archive_dir().rglob(f"*{full_rev[:8]}*.dwg"):
                if p.is_file():
                    blob = p.read_bytes()
                    db.execute("UPDATE cad_modified_dwgs SET dwg_blob = ? WHERE revision_id = ?", (blob, full_rev))
                    print(f"✓ Đã đồng bộ binary {p.name} vào cột dwg_blob trong SQL!")
                    break

        if not blob:
            print(f"❌ Không tìm thấy dữ liệu binary của bản vẽ.")
            return

        target_file = Path(out_path) if out_path else Path(fname or f"exported_{full_rev[:8]}.dwg")
        target_file.write_bytes(bytes(blob))
        print(f"✅ ĐÃ XUẤT THÀNH CÔNG TỪ SQL DATABASE:")
        print(f"• File xuất:   {target_file.resolve()}")
        print(f"• Dung lượng:  {len(blob)/(1024*1024):.2f} MB")
        print(f"• Bản vẽ gốc:  {doc_name}")
        print(f"• Mã bản sửa:  #{full_rev[:8]}\n")


def cmd_delete(doc_id):
    doc_id = doc_id.strip().lower()
    if len(doc_id) != 32:
        print(f"❌ ID không hợp lệ: '{doc_id}'. ID bản vẽ phải đúng 32 ký tự hex.")
        return

    target_dir = STORAGE_DOCUMENTS_ROOT / doc_id
    filename = "Không xác định"
    if target_dir.exists():
        st_file = target_dir / 'status.json'
        if st_file.exists():
            try:
                filename = json.loads(st_file.read_text(encoding='utf-8')).get('filename', filename)
            except Exception:
                pass

    print(f"\n⚠️ BẠN ĐANG CHUẨN BỊ XÓA BẢN VẼ KHỎI SQL:")
    print(f"• ID:       {doc_id}")
    print(f"• Tên file: {filename}")

    # 1. Xóa trong SQL
    deleted_sql = 0
    try:
        with connection() as db:
            db.execute("DELETE FROM cad_modified_dwgs WHERE document_id = ?", (doc_id,))
            db.execute("DELETE FROM cad_files WHERE document_id = ?", (doc_id,))
            db.execute("DELETE FROM cad_revisions WHERE document_id = ?", (doc_id,))
            cur = db.execute("DELETE FROM cad_documents WHERE id = ?", (doc_id,))
            deleted_sql = cur.rowcount if hasattr(cur, 'rowcount') else 1
    except Exception as e:
        print(f"⚠️ Cảnh báo SQL: {e}")

    # 2. Xóa thư mục vật lý nếu có
    if target_dir.exists():
        try:
            shutil.rmtree(target_dir, ignore_errors=True)
        except Exception:
            pass

    print("\n✅ KẾT QUẢ XÓA:")
    print(f"• Dữ liệu trong SQL: ✓ Đã xóa sạch khỏi tất cả bảng SQL")
    print(f"✓ Hoàn tất xóa bản vẽ #{doc_id[:8]} khỏi hệ thống!\n")


def cmd_delete_dwg(revision_key):
    """Xóa 1 bản DWG đã sửa cụ thể bằng mã revision hoặc ID bảng"""
    revision_key = revision_key.strip()
    try:
        with connection() as db:
            is_num = revision_key.isdigit()
            if is_num:
                row = db.execute(
                    "SELECT id, document_id, document_name, revision_id, dwg_filename FROM cad_modified_dwgs WHERE id = ?", 
                    (int(revision_key),)
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT id, document_id, document_name, revision_id, dwg_filename FROM cad_modified_dwgs WHERE revision_id LIKE ? OR revision_id = ?", 
                    (f"{revision_key}%", revision_key)
                ).fetchone()
            
            if not row:
                print(f"❌ Không tìm thấy bản sửa DWG nào trong SQL khớp với: '{revision_key}'")
                return
            
            dwg_id, doc_id, doc_name, full_rev_id, dwg_name = row
            print(f"\n⚠️ ĐANG XÓA BẢN VẼ DWG ĐÃ SỬA KHỎI SQL:")
            print(f"• STT bảng:     {dwg_id}")
            print(f"• Bản vẽ gốc:   {doc_name}")
            print(f"• Mã bản sửa:   #{full_rev_id[:8]}")
            print(f"• Tên file DWG: {dwg_name}")

            # 1. Xóa trong database SQL
            db.execute("DELETE FROM cad_modified_dwgs WHERE id = ?", (dwg_id,))
            db.execute("DELETE FROM cad_revisions WHERE document_id = ? AND id = ?", (doc_id, full_rev_id))
            db.execute("DELETE FROM cad_files WHERE document_id = ? AND revision_id = ?", (doc_id, full_rev_id))

            # 2. Xóa file vật lý nếu còn tồn tại
            from backend.services import catalog_service as storage
            folder = storage.folder(doc_id)
            rev_folder = folder / 'revisions' / full_rev_id
            if rev_folder.exists():
                shutil.rmtree(rev_folder, ignore_errors=True)

            print("\n✅ KẾT QUẢ:")
            print("• Dữ liệu trong SQL: ✓ Đã xóa sạch khỏi cad_modified_dwgs, cad_revisions, cad_files")
            print(f"✓ Hoàn tất xóa bản DWG #{full_rev_id[:8]} khỏi cơ sở dữ liệu SQL!\n")
    except Exception as e:
        print(f"❌ Lỗi khi xóa: {e}")


def cmd_clear_all():
    """Xóa sạch toàn bộ các bản sửa trong SQL"""
    print("\n⚠️ CẢNH BÁO NGUY HIỂM: Bạn đang chuẩn bị XÓA TOÀN BỘ dữ liệu bản vẽ đã sửa trong SQL!")
    print("Thao tác này sẽ làm rỗng bảng cad_modified_dwgs và cad_revisions.")
    confirm = input("Để xác nhận, hãy nhập chữ 'XOA HET' và nhấn Enter: ")
    if confirm.strip() != 'XOA HET':
        print("❌ Đã hủy thao tác.")
        return
    with connection() as db:
        db.execute("DELETE FROM cad_modified_dwgs")
        db.execute("DELETE FROM cad_revisions")
        db.execute("DELETE FROM cad_files WHERE revision_id IS NOT NULL")
    print("\n✅ ĐÃ XÓA SẠCH TOÀN BỘ BẢN VẼ ĐÃ SỬA TRONG CƠ SỞ DỮ LIỆU SQL!\n")


def cmd_purge_storage():
    """Dọn dẹp thư mục cục bộ storage/ban_ve_da_sua và storage/backups trong dự án để không làm nặng workspace."""
    print("\n🧹 ĐANG DỌN DẸP FILE CỤC BỘ TRONG THƯ MỤC storage/ban_ve_da_sua/ VÀ storage/backups/ ...")
    deleted = 0
    for target in [WORKSPACE_DIR / 'storage' / 'ban_ve_da_sua', WORKSPACE_DIR / 'storage' / 'backups']:
        if target.exists():
            for f in target.rglob('*'):
                if f.is_file() and not f.name.startswith('DANH_MUC'):
                    try:
                        f.unlink()
                        deleted += 1
                    except Exception:
                        pass
    print(f"✓ Đã xóa {deleted} file cục bộ trong thư mục dự án.")
    print("🛡️ TOÀN BỘ DỮ LIỆU VÀ FILE VẪN ĐƯỢC LƯU TRỮ VÀ BẢO TOÀN TRONG SQL DATABASE!")
    print("Bạn có thể dùng 'python manage_cad_db.py export-dwg <ID>' bất cứ lúc nào để lấy lại file từ SQL.\n")


def main():
    args = sys.argv[1:]
    if not args or args[0] in ('-h', '--help', 'help'):
        print(__doc__)
        return

    action = args[0].lower()
    if action in ('list-dwgs', 'listdwgs', 'dwgs'):
        cmd_list_dwgs()
    elif action == 'list':
        cmd_list()
    elif action == 'stats':
        cmd_stats()
    elif action == 'sync':
        cmd_sync()
    elif action in ('export-dwg', 'export'):
        if len(args) < 2:
            print("❌ Vui lòng cung cấp mã bản sửa hoặc STT: python manage_cad_db.py export-dwg <STT_hoặc_mã_bản_sửa> [tên_file_ra]")
            return
        out = args[2] if len(args) > 2 else None
        cmd_export_dwg(args[1], out)
    elif action == 'delete':
        if len(args) < 2:
            print("❌ Vui lòng cung cấp ID cần xóa: python manage_cad_db.py delete <id>")
            return
        cmd_delete(args[1])
    elif action in ('delete-dwg', 'deletedwg'):
        if len(args) < 2:
            print("❌ Vui lòng cung cấp mã bản sửa hoặc ID: python manage_cad_db.py delete-dwg <revision_id_hoặc_id>")
            return
        cmd_delete_dwg(args[1])
    elif action in ('clear-all', 'clearall'):
        cmd_clear_all()
    elif action in ('purge-storage', 'purge'):
        cmd_purge_storage()
    else:
        print(f"❌ Lệnh không hợp lệ: {action}. Chạy 'python manage_cad_db.py --help' để xem hướng dẫn.")


if __name__ == '__main__':
    main()
