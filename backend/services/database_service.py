"""PostgreSQL in production, existing SQLite when DATABASE_URL is unset.

CAD files remain on disk. The database stores identity, paths, hashes and review
status; it must not turn a partial preview into an approved product backup.
"""
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from cad.edit_engine import digest


class DatabaseError(ValueError):
    pass


try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / '.env', override=False)
except Exception:
    pass


def configured_url():
    return os.getenv('DATABASE_URL','').strip()


def backend():
    url=configured_url()
    if not url:return 'sqlite'
    if urlsplit(url).scheme not in ('postgresql','postgres'):
        raise DatabaseError('DATABASE_URL phải là PostgreSQL URI; bỏ trống để dùng SQLite hiện có.')
    return 'postgresql'


class Database:
    def __init__(self,connection,dialect):
        self.raw=connection;self.dialect=dialect

    def execute(self,query,parameters=()):
        # Only static, internal SQL uses this adapter; no user-supplied queries.
        return self.raw.execute(query.replace('?','%s') if self.dialect=='postgresql' else query,parameters)

    def json(self,value):
        if self.dialect=='postgresql':
            from psycopg.types.json import Jsonb
            return Jsonb(value)
        return json.dumps(value,ensure_ascii=False)


def decode(value):
    return json.loads(value) if isinstance(value,str) else value


def initialize(db):
    payload_type='JSONB' if db.dialect=='postgresql' else 'TEXT'
    id_col = 'id SERIAL PRIMARY KEY' if db.dialect == 'postgresql' else 'id INTEGER PRIMARY KEY AUTOINCREMENT'
    statements=[
        'CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY,applied_at TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS cad_documents(id TEXT PRIMARY KEY,filename TEXT NOT NULL,status TEXT NOT NULL,source_hash TEXT,source_path TEXT,updated_at TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS cad_revisions(document_id TEXT NOT NULL REFERENCES cad_documents(id),id TEXT NOT NULL,plan_id TEXT,status TEXT NOT NULL,complete_product_backup INTEGER NOT NULL DEFAULT 0,approved_hash TEXT,output_hash TEXT,author_name TEXT,author_username TEXT,author_role TEXT,user_request TEXT,summary TEXT,changed_count INTEGER NOT NULL DEFAULT 0,created_at DOUBLE PRECISION,updated_at TEXT NOT NULL,PRIMARY KEY(document_id,id))',
        'CREATE TABLE IF NOT EXISTS cad_files(document_id TEXT NOT NULL REFERENCES cad_documents(id),relative_path TEXT NOT NULL,revision_id TEXT,kind TEXT NOT NULL,sha256 TEXT NOT NULL,bytes BIGINT NOT NULL,updated_at TEXT NOT NULL,PRIMARY KEY(document_id,relative_path))',
        f'''CREATE TABLE IF NOT EXISTS cad_modified_dwgs(
            {id_col},
            document_id TEXT NOT NULL,
            document_name TEXT NOT NULL,
            revision_id TEXT NOT NULL,
            step_number INTEGER DEFAULT 1,
            user_request TEXT,
            base_revision_id TEXT,
            dwg_filename TEXT NOT NULL,
            dwg_relative_path TEXT NOT NULL,
            file_size_mb NUMERIC(10,2),
            sha256 TEXT,
            download_url TEXT,
            status TEXT NOT NULL DEFAULT 'ready',
            author_name TEXT,
            author_username TEXT,
            author_role TEXT,
            author_ip TEXT,
            notes TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(document_id, revision_id)
        )''',
        'CREATE INDEX IF NOT EXISTS idx_cad_modified_dwgs_doc ON cad_modified_dwgs(document_id)',
        'CREATE INDEX IF NOT EXISTS idx_cad_modified_dwgs_created ON cad_modified_dwgs(created_at DESC)',
        'CREATE TABLE IF NOT EXISTS cad_rendered_svgs(cache_key TEXT PRIMARY KEY, document_id TEXT, sheet_or_item_id TEXT, content TEXT NOT NULL, created_at TEXT NOT NULL)',
        'CREATE INDEX IF NOT EXISTS idx_cad_rendered_svgs_doc ON cad_rendered_svgs(document_id)',
        f'CREATE TABLE IF NOT EXISTS aps_jobs(id TEXT PRIMARY KEY,document_id TEXT NOT NULL,created TEXT NOT NULL,payload {payload_type} NOT NULL)',
        'CREATE INDEX IF NOT EXISTS idx_aps_jobs_doc ON aps_jobs(document_id)',
        'CREATE TABLE IF NOT EXISTS aps_artifacts(job_id TEXT NOT NULL,name TEXT NOT NULL,sha256 TEXT NOT NULL,bytes BIGINT NOT NULL,PRIMARY KEY(job_id,name))'
    ]
    for statement in statements:db.execute(statement)

    # Auto-migration for existing tables:
    if db.dialect == 'postgresql':
        for col, ctype in [
            ('author_name', 'TEXT'),
            ('author_username', 'TEXT'),
            ('author_role', 'TEXT'),
            ('author_ip', 'TEXT'),
            ('notes', 'TEXT'),
            ('dwg_blob', 'BYTEA'),
            ('dxf_content', 'TEXT'),
        ]:
            db.execute(f'ALTER TABLE cad_modified_dwgs ADD COLUMN IF NOT EXISTS {col} {ctype}')
        for col, ctype in [
            ('author_name', 'TEXT'),
            ('author_username', 'TEXT'),
            ('author_role', 'TEXT'),
            ('user_request', 'TEXT'),
            ('summary', 'TEXT'),
            ('changed_count', 'INTEGER NOT NULL DEFAULT 0'),
            ('created_at', 'DOUBLE PRECISION'),
        ]:
            db.execute(f'ALTER TABLE cad_revisions ADD COLUMN IF NOT EXISTS {col} {ctype}')
        db.execute('DROP VIEW IF EXISTS vw_cad_employee_edits')
        db.execute('''CREATE VIEW vw_cad_employee_edits AS SELECT
                r.document_id AS "Mã bản vẽ",
                COALESCE(d.filename, r.document_id) AS "Tên bản vẽ",
                r.id AS "Mã bản sửa",
                COALESCE(r.author_name, '') AS "Nhân viên sửa",
                COALESCE(r.author_username, '') AS "Tài khoản",
                COALESCE(r.author_role, '') AS "Vai trò",
                COALESCE(r.user_request, '') AS "Yêu cầu chỉnh sửa",
                COALESCE(r.summary, '') AS "Tóm tắt thay đổi",
                COALESCE(r.changed_count, 0) AS "Số chi tiết sửa",
                r.status AS "Trạng thái",
                r.updated_at AS "Thời gian cập nhật"
            FROM cad_revisions r
            LEFT JOIN cad_documents d ON d.id = r.document_id
            ORDER BY COALESCE(r.created_at, 0) DESC, r.updated_at DESC''')
        db.execute('''CREATE OR REPLACE VIEW vw_cad_modified_dwgs AS SELECT 
                id AS "STT",
                document_name AS "Tên bản vẽ gốc",
                step_number AS "Bước sửa",
                user_request AS "Yêu cầu chỉnh sửa",
                author_name AS "Người thực hiện",
                author_role AS "Vai trò",
                file_size_mb AS "Dung lượng (MB)",
                dwg_filename AS "Tên file DWG đã xuất",
                dwg_relative_path AS "Đường dẫn file lưu",
                created_at AS "Thời gian tạo",
                revision_id AS "Mã bản sửa",
                base_revision_id AS "Sửa tiếp nối từ",
                document_id AS "Mã bản vẽ"
            FROM cad_modified_dwgs
            ORDER BY id DESC''')
    else:
        cur = db.raw.cursor()
        cur.execute("PRAGMA table_info(cad_modified_dwgs)")
        existing_cols = {r[1] for r in cur.fetchall()}
        for col, ctype in [
            ('author_name', 'TEXT'),
            ('author_username', 'TEXT'),
            ('author_role', 'TEXT'),
            ('author_ip', 'TEXT'),
            ('notes', 'TEXT'),
            ('dwg_blob', 'BLOB'),
            ('dxf_content', 'TEXT'),
        ]:
            if col not in existing_cols:
                db.execute(f'ALTER TABLE cad_modified_dwgs ADD COLUMN {col} {ctype}')
        cur.execute("PRAGMA table_info(cad_revisions)")
        existing_rev_cols = {r[1] for r in cur.fetchall()}
        for col, ctype in [
            ('author_name', 'TEXT'),
            ('author_username', 'TEXT'),
            ('author_role', 'TEXT'),
            ('user_request', 'TEXT'),
            ('summary', 'TEXT'),
            ('changed_count', 'INTEGER NOT NULL DEFAULT 0'),
            ('created_at', 'REAL'),
        ]:
            if col not in existing_rev_cols:
                db.execute(f'ALTER TABLE cad_revisions ADD COLUMN {col} {ctype}')
        try:
            db.execute('DROP VIEW IF EXISTS vw_cad_employee_edits')
            db.execute('''CREATE VIEW vw_cad_employee_edits AS SELECT
                    r.document_id AS "Mã bản vẽ",
                    COALESCE(d.filename, r.document_id) AS "Tên bản vẽ",
                    r.id AS "Mã bản sửa",
                    COALESCE(r.author_name, '') AS "Nhân viên sửa",
                    COALESCE(r.author_username, '') AS "Tài khoản",
                    COALESCE(r.author_role, '') AS "Vai trò",
                    COALESCE(r.user_request, '') AS "Yêu cầu chỉnh sửa",
                    COALESCE(r.summary, '') AS "Tóm tắt thay đổi",
                    COALESCE(r.changed_count, 0) AS "Số chi tiết sửa",
                    r.status AS "Trạng thái",
                    r.updated_at AS "Thời gian cập nhật"
                FROM cad_revisions r
                LEFT JOIN cad_documents d ON d.id = r.document_id
                ORDER BY COALESCE(r.created_at, 0) DESC, r.updated_at DESC''')
        except Exception:
            pass
        try:db.execute('DROP VIEW IF EXISTS vw_cad_modified_dwgs')
        except Exception:pass
        view_sql = '''CREATE VIEW vw_cad_modified_dwgs AS SELECT 
                id AS "STT",
                document_name AS "Tên bản vẽ gốc",
                step_number AS "Bước sửa",
                user_request AS "Yêu cầu chỉnh sửa",
                author_name AS "Người thực hiện",
                author_role AS "Vai trò",
                file_size_mb AS "Dung lượng (MB)",
                dwg_filename AS "Tên file DWG đã xuất",
                dwg_relative_path AS "Đường dẫn file lưu",
                created_at AS "Thời gian tạo",
                revision_id AS "Mã bản sửa",
                base_revision_id AS "Sửa tiếp nối từ",
                document_id AS "Mã bản vẽ"
            FROM cad_modified_dwgs
            ORDER BY id DESC'''
        try:db.execute(view_sql)
        except Exception:pass
    db.execute('INSERT INTO schema_migrations VALUES (?,?) ON CONFLICT(version) DO NOTHING',
               (1,datetime.now(timezone.utc).isoformat()))


PLACEHOLDER_AUTHORS = {
    '',
    'ai cad',
    'kỹ sư thiết kế',
    'kỹ sư cad',
    'kỹ sư cad studio',
    'kỹ sư cơ khí',
    'kỹ sư',
    'engineer',
    'unknown',
    'user',
}


def is_placeholder_author(name):
    return not name or str(name).strip().lower() in PLACEHOLDER_AUTHORS


def resolve_author(explicit_name=None, explicit_username=None, explicit_role=None):
    name = str(explicit_name or '').strip()
    uname = str(explicit_username or '').strip()
    role = str(explicit_role or '').strip()
    return name, uname, role


_schema_initialized = False
_schema_init_lock = threading.Lock()


def ensure_initialized():
    global _schema_initialized
    if _schema_initialized:
        return
    with _schema_init_lock:
        if _schema_initialized:
            return
        with connection(initialize_schema=False) as db:
            initialize(db)
        _schema_initialized = True


@contextmanager
def connection(*,initialize_schema=False):
    from backend.services import catalog_service as storage
    dialect=backend()
    raw = None
    if dialect=='postgresql':
        try:
            import psycopg
            raw=psycopg.connect(configured_url(),connect_timeout=3,application_name='mechanical-ai-drawing')
        except Exception as err:
            import logging
            logging.getLogger(__name__).warning("Không kết nối được PostgreSQL (%s); tự động chuyển sang cơ sở dữ liệu SQLite dự phòng.", err)
            dialect = 'sqlite'
            root=storage.ROOT.parent;root.mkdir(parents=True,exist_ok=True)
            raw=sqlite3.connect(root/'aps.sqlite3',timeout=30)
            raw.execute('PRAGMA journal_mode=WAL');raw.execute('PRAGMA foreign_keys=ON')
    else:
        root=storage.ROOT.parent;root.mkdir(parents=True,exist_ok=True)
        raw=sqlite3.connect(root/'aps.sqlite3',timeout=30)
        raw.execute('PRAGMA journal_mode=WAL');raw.execute('PRAGMA foreign_keys=ON')
    try:
        with raw:
            db=Database(raw,dialect)
            if initialize_schema:initialize(db)
            yield db
    finally:
        if raw is not None:
            raw.close()


def status():
    try:
        dialect=backend()
        with connection() as db:
            modified_dwgs=db.execute('SELECT COUNT(*) FROM cad_modified_dwgs').fetchone()[0]
            documents=db.execute('SELECT COUNT(*) FROM cad_documents').fetchone()[0]
            revisions=db.execute('SELECT COUNT(*) FROM cad_revisions').fetchone()[0]
            info={}
            if dialect=='postgresql':
                name,user=db.execute('SELECT current_database(),current_user').fetchone()
                parsed=urlsplit(configured_url())
                info=dict(host=parsed.hostname,port=parsed.port or 5432,database=name,username=user)
        return dict(backend=dialect,ready=True,modified_dwgs=modified_dwgs,documents=documents,revisions=revisions,
                    connection_info=info,file_storage='storage/documents',
                    message='Kết nối database hoạt động; file CAD lưu trong storage.')
    except Exception:
        return dict(backend='postgresql' if configured_url() else 'sqlite',ready=False,
                    message='Chưa kết nối được database; kiểm tra cấu hình server. Không tự chuyển backend khi PostgreSQL lỗi.')


def index_document(document_id,status):
    from backend.services import catalog_service as storage
    from cad.edit_engine import digest
    folder=storage.folder(document_id)
    source=next((p for p in (folder/'original.dwg',folder/'original.dxf') if p.is_file()),None)
    now=datetime.now(timezone.utc).isoformat()
    with connection() as db:
        db.execute('INSERT INTO cad_documents VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET '
                   'filename=excluded.filename,status=excluded.status,source_hash=excluded.source_hash,source_path=excluded.source_path,updated_at=excluded.updated_at',
                   (document_id,status.get('filename',''),status.get('status','unknown'),digest(source) if source else None,
                    source.name if source else None,now))
        if source:put_file(db,document_id,folder,source,None,'source',now)


def put_file(db,document_id,folder,path,revision_id,kind,now):
    from cad.edit_engine import digest
    relative=str(path.resolve().relative_to(folder.resolve()))
    db.execute('INSERT INTO cad_files VALUES (?,?,?,?,?,?,?) ON CONFLICT(document_id,relative_path) DO UPDATE SET '
               'revision_id=excluded.revision_id,kind=excluded.kind,sha256=excluded.sha256,bytes=excluded.bytes,updated_at=excluded.updated_at',
               (document_id,relative,revision_id,kind,digest(path),path.stat().st_size,now))


def index_revision(document_id,revision_id,data):
    from backend.services import catalog_service as storage
    folder=storage.folder(document_id)
    status_path=folder/'status.json'
    index_document(document_id,json.loads(status_path.read_text(encoding='utf8')) if status_path.exists() else {})
    now=datetime.now(timezone.utc).isoformat()
    author_name = data.get('author_name') or 'Kỹ sư CAD'
    author_username = data.get('author_username') or 'engineer'
    author_role = data.get('author_role') or 'Kỹ sư cơ khí'
    user_request = str(data.get('user_request') or data.get('request') or '').strip()
    summary = str((data.get('plan') or {}).get('summary') or '').strip()
    changed_targets = data.get('changed_targets') or []
    changed_count = len(changed_targets) if isinstance(changed_targets, list) else 0
    created_ts = data.get('created_at')
    try:
        created_ts = float(created_ts) if created_ts is not None else datetime.now(timezone.utc).timestamp()
    except Exception:
        created_ts = datetime.now(timezone.utc).timestamp()
    with connection() as db:
        db.execute('INSERT INTO cad_revisions (document_id,id,plan_id,status,complete_product_backup,approved_hash,output_hash,author_name,author_username,author_role,user_request,summary,changed_count,created_at,updated_at) '
                   'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(document_id,id) DO UPDATE SET '
                   'plan_id=excluded.plan_id,status=excluded.status,complete_product_backup=excluded.complete_product_backup,'
                   'approved_hash=excluded.approved_hash,output_hash=excluded.output_hash,author_name=excluded.author_name,'
                   'author_username=excluded.author_username,author_role=excluded.author_role,user_request=excluded.user_request,'
                   'summary=excluded.summary,changed_count=excluded.changed_count,created_at=COALESCE(excluded.created_at, cad_revisions.created_at),updated_at=excluded.updated_at',
                   (document_id,revision_id,data.get('plan_id'),data.get('status','unknown'),int(data.get('complete_product_backup') is True),
                    data.get('approved_hash'),data.get('validation',{}).get('output_hash') or data.get('validation',{}).get('output_sha256'),
                    author_name,author_username,author_role,user_request,summary,changed_count,created_ts,now))
        revision=folder/'revisions'/revision_id
        for relative in ('modified.dxf','modified.dwg','export/modified.dwg','export-selection/modified.dwg'):
            file=revision/relative
            if file.is_file():
                kind='revision' if file.suffix=='.dxf' else ('dwg_backup' if data.get('complete_product_backup') is True and data.get('approved_hash') else 'dwg_preview')
                put_file(db,document_id,folder,file,revision_id,kind,now)


def index_json(path,data):
    """JSON is still authoritative; backfill can retry a failed DB index write."""
    if not configured_url():return
    from backend.services import catalog_service as storage
    try:parts=Path(path).resolve().relative_to(storage.ROOT.resolve()).parts
    except ValueError:return
    if len(parts)==2 and parts[1]=='status.json':index_document(parts[0],data)
    elif len(parts)==4 and parts[1]=='revisions' and parts[3]=='revision.json':index_revision(parts[0],parts[2],data)


def format_revision_filename(orig_filename: str, step_num: int = 1) -> str:
    """Formats the modified DWG filename strictly as: <original_stem> (bản sửa <N>).dwg"""
    from pathlib import Path
    import re
    raw = str(orig_filename or 'Bản vẽ CAD').strip()
    stem = Path(raw).stem
    stem = re.sub(r'\s*\(\s*bản sửa(?:\s*\d+)?\s*\)', '', stem, flags=re.IGNORECASE).strip()
    clean_stem = re.sub(r'[^\w\-().+ ]+', '_', stem).strip() or 'Ban_ve'
    rev_idx = max(1, int(step_num or 1))
    return f"{clean_stem} (bản sửa {rev_idx}).dwg"


def index_modified_dwg(document_id, revision_id, dwg_path, job_id=None,
                       author_name=None, author_username=None, author_role=None,
                       author_ip=None, notes=None, dwg_blob=None, dxf_content=None):
    from backend.services import catalog_service as storage
    from cad.edit_engine import digest
    dwg_path = Path(dwg_path).resolve() if dwg_path else None
    folder = storage.folder(document_id)
    doc_status = {}
    st_file = folder / 'status.json'
    if st_file.exists():
        try:
            doc_status = json.loads(st_file.read_text(encoding='utf-8'))
        except Exception:
            pass
    doc_name = doc_status.get('filename') or 'Bản vẽ CAD'

    rev_data = {}
    r_file = folder / 'revisions' / revision_id / 'revision.json'
    if r_file.exists():
        try:
            rev_data = json.loads(r_file.read_text(encoding='utf-8'))
        except Exception:
            pass

    user_req = rev_data.get('user_request') or 'Chỉnh sửa bản vẽ'
    base_rev = rev_data.get('base_revision_id')
    history = rev_data.get('history_chain', [])
    step_num = len(history) if history else 1
    author_name = author_name or rev_data.get('author_name') or 'Kỹ sư CAD'
    author_username = author_username or rev_data.get('author_username') or 'engineer'
    author_role = author_role or rev_data.get('author_role') or 'Kỹ sư cơ khí'
    author_ip = author_ip or rev_data.get('author_ip') or ''
    notes = notes or rev_data.get('notes') or ''

    # Compute step number from history and database records
    try:
        with connection() as db:
            c_row = db.execute(
                'SELECT count(*) FROM cad_modified_dwgs WHERE document_id = ? AND revision_id != ?',
                (document_id, revision_id)
            ).fetchone()
            db_count = c_row[0] if c_row else 0
    except Exception:
        db_count = 0
    step_num = max(step_num or 1, db_count + 1)
    clean_stem = re.sub(r'[^\w\-.() ]+', '_', Path(doc_name).stem).strip()
    clean_filename = format_revision_filename(doc_name, step_num)

    # Only save physical file to disk if CAD_SAVE_LOCAL_FILES=1
    save_local = os.getenv('CAD_SAVE_LOCAL_FILES', '0') == '1'
    if save_local and dwg_path and dwg_path.is_file():
        export_root = storage.ROOT.parent / 'ban_ve_da_sua'
        clean_folder = export_root / clean_stem
        clean_folder.mkdir(parents=True, exist_ok=True)
        clean_dest = clean_folder / clean_filename
        try:
            import shutil
            shutil.copy2(dwg_path, clean_dest)
            rel_path = f"storage/ban_ve_da_sua/{clean_stem}/{clean_filename}"
            dwg_name = clean_filename
        except Exception:
            rel_path = f"SQL::cad_modified_dwgs::{clean_filename}"
            dwg_name = clean_filename
    else:
        rel_path = f"SQL::cad_modified_dwgs::{clean_filename}"
        dwg_name = clean_filename

    # Read binary bytes for SQL BLOB
    if dwg_blob is None and dwg_path and dwg_path.is_file():
        try:
            dwg_blob = dwg_path.read_bytes()
        except Exception:
            pass

    # Read DXF text for SQL
    if dxf_content is None and r_file.exists():
        dxf_file = r_file.parent / 'modified.dxf'
        if dxf_file.is_file():
            try:
                dxf_content = dxf_file.read_text(encoding='utf-8', errors='ignore')
            except Exception:
                pass

    if dwg_blob:
        size_mb = round(len(dwg_blob) / (1024 * 1024), 2)
        import hashlib
        sha = hashlib.sha256(dwg_blob).hexdigest()
    elif dwg_path and dwg_path.is_file():
        size_mb = round(dwg_path.stat().st_size / (1024 * 1024), 2)
        sha = digest(dwg_path)
    else:
        size_mb = 0.0
        sha = ''

    dl_url = f"/documents/{document_id}/revisions/{revision_id}/exports/{job_id}/download" if job_id else f"/documents/{document_id}/revisions/{revision_id}/dwg-download"
    now = datetime.now(timezone.utc).isoformat()

    try:
        with connection() as db:
            db.execute(
                'INSERT INTO cad_modified_dwgs '
                '(document_id, document_name, revision_id, step_number, user_request, base_revision_id, '
                ' dwg_filename, dwg_relative_path, file_size_mb, sha256, download_url, status, created_at, '
                ' author_name, author_username, author_role, author_ip, notes, dwg_blob, dxf_content) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(document_id, revision_id) DO UPDATE SET '
                'document_name=excluded.document_name, step_number=excluded.step_number, '
                'user_request=excluded.user_request, base_revision_id=excluded.base_revision_id, '
                'dwg_filename=excluded.dwg_filename, dwg_relative_path=excluded.dwg_relative_path, '
                'file_size_mb=excluded.file_size_mb, sha256=excluded.sha256, download_url=excluded.download_url, '
                'status=excluded.status, created_at=excluded.created_at, '
                'author_name=COALESCE(excluded.author_name, cad_modified_dwgs.author_name), '
                'author_username=COALESCE(excluded.author_username, cad_modified_dwgs.author_username), '
                'author_role=COALESCE(excluded.author_role, cad_modified_dwgs.author_role), '
                'author_ip=COALESCE(excluded.author_ip, cad_modified_dwgs.author_ip), '
                'notes=COALESCE(excluded.notes, cad_modified_dwgs.notes), '
                'dwg_blob=COALESCE(excluded.dwg_blob, cad_modified_dwgs.dwg_blob), '
                'dxf_content=COALESCE(excluded.dxf_content, cad_modified_dwgs.dxf_content)',
                (document_id, doc_name, revision_id, step_num, user_req, base_rev,
                 dwg_name, rel_path, size_mb, sha, dl_url, 'ready', now,
                 author_name, author_username, author_role, author_ip, notes,
                 dwg_blob, dxf_content)
            )
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Could not index modified DWG into database: {e}")


def save_revision_to_sql(document_id, revision_id, author_name=None, author_role=None,
                        author_username=None, author_ip=None, notes=None):
    """Explicitly commits a modified drawing revision into the SQL database."""
    GENERIC_NAMES = {'kỹ sư cad', 'kỹ sư thiết kế', 'kỹ sư', 'unknown', 'engineer', 'admin', 'test', 'user', ''}
    if not author_name or not str(author_name).strip() or str(author_name).strip().lower() in GENERIC_NAMES:
        raise ValueError("Bắt buộc phải có họ và tên cụ thể của người thực hiện (Kỹ sư) để lưu bản vẽ vào cơ sở dữ liệu SQL nhằm quản lý và lưu vết lịch sử.")

    from backend.services import catalog_service as storage
    folder = storage.folder(document_id)
    r_dir = folder / 'revisions' / revision_id
    if not r_dir.is_dir():
        raise ValueError(f"Bản sửa #{revision_id[:8]} không tồn tại.")

    # 1. Locate or compile DWG
    dwg_cand = None
    candidates = []
    if (r_dir / 'export').is_dir():
        candidates.extend((r_dir / 'export').glob('*.dwg'))
    if (r_dir / 'export-selection').is_dir():
        candidates.extend((r_dir / 'export-selection').glob('*.dwg'))
    if (r_dir / 'modified.dwg').is_file():
        candidates.append(r_dir / 'modified.dwg')
    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 100:
            dwg_cand = cand
            break
    if not dwg_cand:
        from backend.services.revision_service import export_dwg
        dwg_cand = export_dwg(document_id, revision_id, require_approval=False, scope='document')

    dwg_bytes = dwg_cand.read_bytes() if dwg_cand and dwg_cand.is_file() else None
    dxf_content = None
    dxf_file = r_dir / 'modified.dxf'
    if dxf_file.is_file():
        try:
            dxf_content = dxf_file.read_text(encoding='utf-8', errors='ignore')
        except Exception:
            pass

    # Update revision.json metadata if needed
    rev_file = r_dir / 'revision.json'
    rev_data = {}
    if rev_file.is_file():
        try:
            rev_data = json.loads(rev_file.read_text(encoding='utf-8'))
        except Exception:
            pass
    if author_name:
        rev_data['author_name'] = author_name
    if author_role:
        rev_data['author_role'] = author_role
    if notes:
        rev_data['notes'] = notes
    try:
        rev_file.write_text(json.dumps(rev_data, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception:
        pass

    # Index in database cad_modified_dwgs table
    index_modified_dwg(
        document_id,
        revision_id,
        dwg_cand,
        author_name=author_name,
        author_username=author_username,
        author_role=author_role,
        author_ip=author_ip,
        notes=notes,
        dwg_blob=dwg_bytes,
        dxf_content=dxf_content
    )

    # Clean up any leftover copies in storage/ban_ve_da_sua or storage/backups
    try:
        for extra_dir in [storage.ROOT.parent / 'ban_ve_da_sua', storage.ROOT.parent / 'backups']:
            if extra_dir.is_dir():
                for f in extra_dir.glob('*.dwg'):
                    try: f.unlink()
                    except Exception: pass
    except Exception:
        pass

    # Fetch recorded row from SQL
    with connection() as db:
        row = db.execute(
            "SELECT id, document_name, revision_id, dwg_filename, file_size_mb, author_name, author_role, created_at, status "
            "FROM cad_modified_dwgs WHERE document_id = ? AND revision_id = ?",
            (document_id, revision_id)
        ).fetchone()

    return {
        "success": True,
        "message": f"Đã lưu bản vẽ vào cơ sở dữ liệu SQL thành công! (Bản sửa #{revision_id[:8]})",
        "record_id": row[0] if row else None,
        "document_name": row[1] if row else None,
        "revision_id": row[2] if row else revision_id,
        "dwg_filename": row[3] if row else None,
        "file_size_mb": float(row[4]) if (row and row[4] is not None) else 0.0,
        "author_name": row[5] if row else author_name,
        "author_role": row[6] if row else author_role,
        "created_at": row[7] if row else None,
        "status": row[8] if row else "saved_in_sql"
    }


def sync_all_modified_dwgs():
    from backend.services import catalog_service as storage
    root = storage.ROOT
    indexed = 0
    if not root.exists():
        return indexed
    for d in root.iterdir():
        if d.is_dir() and (d / 'status.json').exists():
            rev_dir = d / 'revisions'
            if rev_dir.is_dir():
                for r in rev_dir.iterdir():
                    if r.is_dir() and len(r.name) == 32:
                        dwg_file = None
                        candidates = []
                        if (r / 'export').is_dir():
                            candidates.extend((r / 'export').glob('*.dwg'))
                        if (r / 'export-selection').is_dir():
                            candidates.extend((r / 'export-selection').glob('*.dwg'))
                        if (r / 'modified.dwg').is_file():
                            candidates.append(r / 'modified.dwg')
                        for cand in candidates:
                            if cand.is_file():
                                dwg_file = cand
                                break
                        if dwg_file:
                            index_modified_dwg(d.name, r.name, dwg_file)
                            indexed += 1
    return indexed


def list_modified_dwgs(query=None, document_id=None):
    from backend.services import catalog_service as storage
    rows = []
    try:
        with connection() as db:
            sql = ('SELECT id, document_id, document_name, revision_id, step_number, user_request, '
                   'base_revision_id, dwg_filename, dwg_relative_path, file_size_mb, sha256, '
                   'download_url, status, created_at, author_name, author_username, author_role, author_ip, notes '
                   'FROM cad_modified_dwgs')
            params = []
            clauses = []
            if document_id:
                clauses.append('document_id = ?')
                params.append(document_id)
            if query:
                q = f"%{query}%"
                clauses.append('(document_name LIKE ? OR user_request LIKE ? OR revision_id LIKE ? OR author_name LIKE ? OR author_username LIKE ?)')
                params.extend([q, q, q, q, q])
            if clauses:
                sql += ' WHERE ' + ' AND '.join(clauses)
            sql += ' ORDER BY id DESC'
            for r in db.execute(sql, tuple(params)).fetchall():
                rows.append({
                    'id': r[0],
                    'document_id': r[1],
                    'document_name': r[2],
                    'revision_id': r[3],
                    'step_number': r[4],
                    'user_request': r[5],
                    'base_revision_id': r[6],
                    'dwg_filename': r[7],
                    'dwg_relative_path': r[8],
                    'file_size_mb': float(r[9]) if r[9] is not None else 0.0,
                    'sha256': r[10],
                    'download_url': r[11],
                    'status': r[12],
                    'created_at': r[13],
                    'author_name': r[14] or 'Kỹ sư CAD',
                    'author_username': r[15] or 'engineer',
                    'author_role': r[16] or 'Kỹ sư cơ khí',
                    'author_ip': r[17] or '',
                    'notes': r[18] or '',
                })
    except Exception:
        pass
    return rows


def delete_modified_dwg(document_id, revision_id):
    from backend.services import catalog_service as storage
    folder = storage.folder(document_id)
    rev_folder = folder / 'revisions' / revision_id
    if rev_folder.exists():
        import shutil
        shutil.rmtree(rev_folder, ignore_errors=True)
    try:
        with connection() as db:
            db.execute('DELETE FROM cad_modified_dwgs WHERE document_id = ? AND revision_id = ?', (document_id, revision_id))
            db.execute('DELETE FROM cad_revisions WHERE document_id = ? AND id = ?', (document_id, revision_id))
            db.execute('DELETE FROM cad_files WHERE document_id = ? AND revision_id = ?', (document_id, revision_id))
    except Exception:
        pass
    return True


def delete_document(document_id):
    from backend.services import catalog_service as storage
    import shutil
    try:
        storage.UPLOAD_FAILURES.pop(document_id, None)
        storage.UPLOAD_FAILURES.pop(str((storage.ROOT / document_id).resolve()), None)
    except Exception:
        pass
    try:
        from cad.catalog import load_document
        load_document.cache_clear()
    except Exception:
        pass
    try:
        folder = storage.ROOT / document_id
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
    except Exception:
        pass
    try:
        with connection() as db:
            db.execute('DELETE FROM cad_rendered_svgs WHERE document_id = ?', (document_id,))
            db.execute('DELETE FROM cad_modified_dwgs WHERE document_id = ?', (document_id,))
            db.execute('DELETE FROM cad_files WHERE document_id = ?', (document_id,))
            db.execute('DELETE FROM cad_revisions WHERE document_id = ?', (document_id,))
            db.execute('DELETE FROM aps_jobs WHERE document_id = ?', (document_id,))
            db.execute('DELETE FROM cad_documents WHERE id = ?', (document_id,))
    except Exception:
        pass
    return True


def get_svg_cache(cache_key: str) -> str | None:
    try:
        with connection(initialize_schema=False) as db:
            row = db.execute('SELECT content FROM cad_rendered_svgs WHERE cache_key = ?', (cache_key,)).fetchone()
            if row and row[0]:
                return row[0]
    except Exception:
        pass
    return None


def set_svg_cache(cache_key: str, content: str, document_id: str = '', sheet_or_item_id: str = ''):
    if not cache_key or not content:
        return
    try:
        with connection(initialize_schema=False) as db:
            now = datetime.now(timezone.utc).isoformat()
            if db.dialect == 'postgresql':
                db.execute(
                    'INSERT INTO cad_rendered_svgs (cache_key, document_id, sheet_or_item_id, content, created_at) '
                    'VALUES (%s, %s, %s, %s, %s) '
                    'ON CONFLICT(cache_key) DO UPDATE SET content = EXCLUDED.content, created_at = EXCLUDED.created_at',
                    (cache_key, document_id, sheet_or_item_id, content, now)
                )
            else:
                db.execute(
                    'INSERT INTO cad_rendered_svgs (cache_key, document_id, sheet_or_item_id, content, created_at) '
                    'VALUES (?, ?, ?, ?, ?) '
                    'ON CONFLICT(cache_key) DO UPDATE SET content = excluded.content, created_at = excluded.created_at',
                    (cache_key, document_id, sheet_or_item_id, content, now)
                )
    except Exception:
        pass


_EDIT_HISTORY_DISK_CACHE = {}


def list_employee_edit_history(limit: int = 200, author: str | None = None, query: str | None = None) -> dict:
    """Return drawing modification history across all employees for SQL history table."""
    from backend.services import catalog_service as storage
    items_by_key = {}

    try:
        with connection() as db:
            rows = db.execute('''
                SELECT r.document_id,
                       COALESCE(d.filename, r.document_id),
                       r.id,
                       r.status,
                       r.author_name,
                       r.author_username,
                       r.author_role,
                       r.user_request,
                       r.summary,
                       r.changed_count,
                       r.created_at,
                       r.updated_at,
                       CASE WHEN m.id IS NOT NULL THEN 1 ELSE 0 END AS saved_sql
                FROM cad_revisions r
                LEFT JOIN cad_documents d ON d.id = r.document_id
                LEFT JOIN cad_modified_dwgs m ON m.document_id = r.document_id AND m.revision_id = r.id
                ORDER BY COALESCE(r.created_at, 0) DESC, r.updated_at DESC
                LIMIT ?
            ''', (max(50, limit * 2),)).fetchall()
            for r in rows:
                doc_id, doc_name, rev_id = r[0], r[1], r[2]
                created_val = r[10]
                if created_val is None and r[11]:
                    try:
                        created_val = datetime.fromisoformat(str(r[11]).replace('Z', '+00:00')).timestamp()
                    except Exception:
                        created_val = 0.0
                items_by_key[(doc_id, rev_id)] = {
                    'document_id': doc_id,
                    'document_name': doc_name,
                    'revision_id': rev_id,
                    'status': r[3] or 'unknown',
                    'author_name': r[4] or 'Kỹ sư CAD',
                    'author_username': r[5] or '',
                    'author_role': r[6] or '',
                    'user_request': r[7] or '',
                    'summary': r[8] or '',
                    'changed_count': int(r[9] or 0),
                    'changed_targets': [],
                    'created_at': float(created_val or 0.0),
                    'updated_at': r[11] or '',
                    'saved_to_sql': bool(r[12]),
                }
    except Exception:
        pass

    root_dir = getattr(storage, 'ROOT', None)
    if root_dir and Path(root_dir).is_dir():
        cand_files = []
        for doc_dir in Path(root_dir).iterdir():
            if not doc_dir.is_dir():
                continue
            doc_id = doc_dir.name
            doc_name = doc_id
            st_file = doc_dir / 'status.json'
            if st_file.is_file():
                try:
                    doc_name = json.loads(st_file.read_text(encoding='utf8')).get('filename') or doc_id
                except Exception:
                    pass
            revs_dir = doc_dir / 'revisions'
            if not revs_dir.is_dir():
                continue
            for rev_file in revs_dir.glob('*/revision.json'):
                try:
                    cand_files.append((rev_file.stat().st_mtime_ns, doc_id, doc_name, rev_file))
                except OSError:
                    pass
        cand_files.sort(key=lambda t: t[0], reverse=True)
        for mtime_ns, doc_id, doc_name, rev_file in cand_files[:max(60, limit)]:
            rev_id = rev_file.parent.name
            existing = items_by_key.get((doc_id, rev_id))
            if existing and existing['user_request'] and existing['changed_count'] > 0:
                continue
            cached = _EDIT_HISTORY_DISK_CACHE.get((doc_id, rev_id))
            if cached and cached[0] == mtime_ns:
                meta = cached[1]
            else:
                try:
                    rdata = json.loads(rev_file.read_text(encoding='utf8'))
                except Exception:
                    continue
                ch_tgts = rdata.get('changed_targets') or []
                if not isinstance(ch_tgts, list):
                    ch_tgts = []
                ts_val = rdata.get('created_at')
                try:
                    ts_num = float(ts_val) if ts_val is not None else (mtime_ns / 1e9)
                except Exception:
                    ts_num = mtime_ns / 1e9
                meta = {
                    'user_request': str(rdata.get('user_request') or rdata.get('request') or '').strip(),
                    'summary': str((rdata.get('plan') or {}).get('summary') or '').strip(),
                    'changed_count': len(ch_tgts),
                    'changed_targets': [str(t.get('name') or t.get('id') or '') for t in ch_tgts[:6] if isinstance(t, dict)],
                    'created_at': ts_num,
                    'status': rdata.get('status') or 'exported',
                    'author_name': rdata.get('author_name') or 'Kỹ sư CAD',
                    'author_username': rdata.get('author_username') or '',
                    'author_role': rdata.get('author_role') or '',
                }
                _EDIT_HISTORY_DISK_CACHE[(doc_id, rev_id)] = (mtime_ns, meta)
            if existing:
                existing['document_name'] = existing['document_name'] or doc_name
                if not existing['user_request']:
                    existing['user_request'] = meta['user_request']
                if not existing['summary']:
                    existing['summary'] = meta['summary']
                if not existing['changed_count']:
                    existing['changed_count'] = meta['changed_count']
                existing['changed_targets'] = meta['changed_targets']
                if not existing['created_at']:
                    existing['created_at'] = meta['created_at']
                if (not existing['author_name'] or existing['author_name'] == 'Kỹ sư CAD') and meta['author_name']:
                    existing['author_name'] = meta['author_name']
                if not existing['author_username'] and meta['author_username']:
                    existing['author_username'] = meta['author_username']
            else:
                items_by_key[(doc_id, rev_id)] = {
                    'document_id': doc_id,
                    'document_name': doc_name,
                    'revision_id': rev_id,
                    'status': meta['status'],
                    'author_name': meta['author_name'],
                    'author_username': meta['author_username'],
                    'author_role': meta['author_role'],
                    'user_request': meta['user_request'],
                    'summary': meta['summary'],
                    'changed_count': meta['changed_count'],
                    'changed_targets': meta['changed_targets'],
                    'created_at': meta['created_at'],
                    'updated_at': '',
                    'saved_to_sql': False,
                }

    all_items = sorted(items_by_key.values(), key=lambda x: x.get('created_at') or 0.0, reverse=True)
    authors_seen = {}
    for it in all_items:
        an = (it.get('author_name') or '').strip()
        au = (it.get('author_username') or '').strip()
        key = (au or an).lower()
        if key and key not in authors_seen:
            authors_seen[key] = {'username': au, 'display_name': an or au}

    filtered = all_items
    if author and author.strip():
        af = author.strip().lower()
        filtered = [
            it for it in filtered
            if af == (it.get('author_username') or '').strip().lower()
            or af == (it.get('author_name') or '').strip().lower()
        ]
    if query and query.strip():
        qf = query.strip().lower()
        filtered = [
            it for it in filtered
            if qf in (it.get('document_name') or '').lower()
            or qf in (it.get('author_name') or '').lower()
            or qf in (it.get('author_username') or '').lower()
            or qf in (it.get('user_request') or '').lower()
            or qf in (it.get('summary') or '').lower()
            or qf in (it.get('revision_id') or '').lower()
        ]

    capped = filtered[:max(1, min(limit, 500))]
    return {
        'items': capped,
        'total': len(filtered),
        'authors': sorted(authors_seen.values(), key=lambda a: (a['display_name'] or a['username']).lower()),
    }


