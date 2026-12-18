import json
import os
import subprocess
import threading
import uuid
import hashlib
import re
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from cad.catalog import discover

ROOT = Path(__file__).resolve().parents[2] / 'storage' / 'documents'
ROOT.mkdir(parents=True, exist_ok=True)
POOL = ThreadPoolExecutor(max_workers=3)
LOCK = threading.Lock()
UPLOAD_FAILURES = {}
PROCESS_TASKS = {}
TASK_LOCK = threading.RLock()
LOG = logging.getLogger(__name__)


def folder(document_id):
    if not document_id or '/' in document_id or '\\' in document_id or '..' in document_id:
        raise FileNotFoundError('Document không tồn tại')
    path = ROOT / document_id
    if path.exists() and path.is_dir():
        return path
    # Backward compatibility: check if document_id is an old UUID or filename stored in status.json
    for p in ROOT.iterdir():
        if p.is_dir():
            sf = p / 'status.json'
            if sf.is_file():
                try:
                    st = json.loads(sf.read_text(encoding='utf-8'))
                    if (st.get('legacy_id') == document_id or 
                        st.get('id') == document_id or 
                        st.get('filename') == document_id or
                        Path(st.get('filename', '')).stem == document_id):
                        return p
                except Exception:
                    pass
    raise FileNotFoundError(f'Document không tồn tại: {document_id}')


def source_dxf(document_id):
    """DXF nguồn của bản vẽ, bất kể người dùng tải lên DWG (đổi sang converted/original.dxf) hay DXF / ảnh scan
    (giữ nguyên original.dxf). Trả về đường dẫn có thể chưa tồn tại khi file chưa đọc xong."""
    base = folder(document_id)
    converted = base / 'converted' / 'original.dxf'
    if converted.is_file():
        return converted
    try:
        rel = json.loads((base / 'status.json').read_text(encoding='utf-8')).get('dxf')
        if rel and (base / rel).is_file():
            return base / rel
    except Exception:
        pass
    if (base / 'original.dxf').is_file():
        return base / 'original.dxf'
    return converted


_DWG_FROM_DXF_LOCK = threading.Lock()


def ensure_dwg_from_dxf(document_folder):
    """Người dùng tải lên DXF (hoặc ảnh scan đã dựng thành DXF): AutoCAD (bóc tách hình chiếu, plugin sửa kích thước)
    cần DWG, nên dựng original.dwg từ original.dxf một lần bằng ODA (giữ nguyên handle). Trả về đường dẫn DWG hoặc None."""
    base = Path(document_folder)
    dwg = base / 'original.dwg'
    dxf = base / 'original.dxf'
    if dwg.is_file() and dwg.stat().st_size > 100:
        return dwg
    if not dxf.is_file():
        return None
    with _DWG_FROM_DXF_LOCK:
        if dwg.is_file() and dwg.stat().st_size > 100:
            return dwg
        from cad.converter import converter_path, run_oda_hidden
        oda = converter_path()
        if not oda:
            LOG.warning('Không có ODA converter để dựng DWG từ DXF (%s)', base)
            return None
        out = base / '_dwg_from_dxf'
        out.mkdir(exist_ok=True)
        try:
            for audit in ('0', '1'):
                # Không đệ quy, chỉ đúng original.dxf (thư mục còn revisions/ converted/ ...)
                run_oda_hidden([str(oda), str(base), str(out), 'ACAD2018', 'DWG', '0', audit, 'original.dxf'], timeout=300)
                made = out / 'original.dwg'
                if made.is_file() and made.stat().st_size > 100:
                    made.replace(dwg)
                    return dwg
        except Exception as error:
            LOG.warning('Dựng DWG từ DXF thất bại (%s): %s', base, error)
        finally:
            import shutil
            shutil.rmtree(out, ignore_errors=True)
    return None


def write_json(path, data):
    from backend.services.job_context import ACTOR
    actor=ACTOR.get()
    with LOCK:
        tracked=isinstance(data,dict) and (path.name in ('status.json','revision.json','relationship-history.json') or
            path.parent.name in ('change-plans','planning-jobs','download-jobs') or
            (path.name=='job.json' and path.parent.parent.name=='document-atlas'))
        if tracked:
            if path.exists():
                previous=json.loads(path.read_text(encoding='utf8'))
                for key in ('created_by','updated_by'):
                    if key in previous:data[key]=previous[key]
                    else:data.pop(key,None)
            elif actor:
                data['created_by']=dict(actor)
            else:
                # Old or system-created receipts have no inferred human owner.
                data.pop('created_by',None);data.pop('updated_by',None)
            if actor:data['updated_by']=dict(actor)
        # Readers/antivirus can briefly hold the destination on Windows.
        # Keep JSON atomic and retry sharing conflicts with a private sibling.
        # Keep the basename short: export receipts live in deep directories,
        # and Windows hosts may still enforce the legacy path-length limit.
        temp = path.with_name(uuid.uuid4().hex+'.tmp')
        try:
            temp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            for attempt in range(7):
                try:
                    temp.replace(path)
                    break
                except PermissionError:
                    if attempt==6:raise
                    time.sleep(.025*2**attempt)
        finally:
            temp.unlink(missing_ok=True)
    try:
        from backend.services.database_service import index_json
        index_json(path,data)
    except Exception:
        # Keep an already-written CAD/revision receipt recoverable if DB indexing
        # is down. setup_postgres.py index retries; never log DSNs/passwords.
        LOG.warning('Database metadata index failed; local receipt retained for reindex.')


def _recover_interrupted_status(document_id, document_folder, result):
    """Auto-heal documents whose previous processing was interrupted by server reload/shutdown."""
    st = result.get('status')
    err = str(result.get('error') or '')
    is_shutdown_err = 'interpreter shutdown' in err.lower() or 'cannot schedule new futures' in err.lower() or 'khởi động lại' in err.lower()
    with TASK_LOCK:
        active_task = PROCESS_TASKS.get(document_id)
        is_running = active_task is not None and not active_task.done()

    if is_running:
        return result

    should_recover = (st == 'failed' and is_shutdown_err) or (st in ('queued', 'reading'))
    if not should_recover:
        return result

    dxf_rel = result.get('dxf')
    dxf_path = (document_folder / dxf_rel) if dxf_rel else (document_folder / 'converted' / 'original.dxf')
    cat_file = document_folder / 'catalog.json'

    if dxf_path.is_file() and dxf_path.stat().st_size > 0 and cat_file.is_file() and cat_file.stat().st_size > 0:
        try:
            cat_data = json.loads(cat_file.read_text(encoding='utf-8'))
            result['status'] = 'ready'
            result['dxf'] = str(dxf_path.relative_to(document_folder))
            result['count'] = len(cat_data.get('items', []))
            result.pop('error', None)
            with LOCK:
                UPLOAD_FAILURES.pop(str(document_folder.resolve()), None)
                UPLOAD_FAILURES.pop(document_id, None)
            write_json(document_folder / 'status.json', result)
            return result
        except Exception:
            pass

    source = next((p for p in (document_folder / 'original.dwg', document_folder / 'original.dxf') if p.is_file()), None)
    if source is not None and st == 'failed' and is_shutdown_err:
        result.update(status='queued', message='Đang tự động khôi phục xử lý file CAD bị gián đoạn.')
        result.pop('error', None)
        with LOCK:
            UPLOAD_FAILURES.pop(str(document_folder.resolve()), None)
            UPLOAD_FAILURES.pop(document_id, None)
        write_json(document_folder / 'status.json', result)
        queue_process(document_id, source)
    return result


def read_status(document_id):
    document_folder=folder(document_id)
    result=json.loads((document_folder / 'status.json').read_text(encoding='utf-8'))
    with LOCK:failure=UPLOAD_FAILURES.get(str(document_folder.resolve()))
    if failure and result.get('status') != 'ready':
        result.update(status='failed',error=failure)
    return _recover_interrupted_status(document_id, document_folder, result)


def _upload_finished(document_id,document_folder,task):
    """Expose worker failures even when committing the status file failed."""
    try:task.result()
    except Exception as error:
        with LOCK:UPLOAD_FAILURES[str(document_folder.resolve())]='Không hoàn tất đọc CAD: '+str(error)
        LOG.exception('Upload processing failed for %s',document_id)


def source_fingerprint(path):
    """Content identity, independent of upload name. Cache only while stat agrees."""
    source=next((p for p in (path/'original.dwg',path/'original.dxf') if p.is_file()),None)
    if source is None:return None
    stat=source.stat(); cache=path/'source-fingerprint.json'
    if cache.exists():
        data=json.loads(cache.read_text(encoding='utf8'))
        if data.get('size')==stat.st_size and data.get('mtime_ns')==stat.st_mtime_ns:
            return data['sha256']
    hasher=hashlib.sha256()
    with source.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):hasher.update(chunk)
    value=hasher.hexdigest()
    write_json(cache,dict(size=stat.st_size,mtime_ns=stat.st_mtime_ns,sha256=value))
    return value


def auxiliary_name(filename):
    name = Path(filename).name.lower()
    if any(k in name for k in ('synthetic', 'validation', 'benchmark', 'test_', 'test-', '_test',
                               'sample_recover', 'sample-recover', 'parametric-demo', 'unseen', 'new-hole')):
        return True
    return name in ('test_upload.dwg', 'test.dwg', 'test.dxf') or bool(re.search(r'synthetic|validation|dimassoc|rectangle-api', name))


def list_documents(include_auxiliary=False,current=''):
    results = []
    if ROOT.exists():
        for d in sorted(ROOT.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if d.is_dir() and (d / 'status.json').exists():
                try:
                    st = json.loads((d / 'status.json').read_text(encoding='utf-8'))
                    st['id'] = st.get('id') or d.name
                    st['source_hash']=source_fingerprint(d)
                    st['auxiliary']=st.get('auxiliary') is True or auxiliary_name(st.get('filename','')) or st.get('synthetic_test') is True
                    st['history_count']=sum(1 for group in ('revisions','change-plans','inspections') for _ in (d/group).glob('*.json'))
                    sheet_file = d / 'sheets-v3.json'
                    if sheet_file.exists():
                        try:
                            from cad.sheets import SHEET_VERSION
                            cached=json.loads(sheet_file.read_text(encoding='utf-8'))
                            if cached.get('version')==SHEET_VERSION:
                                st['sheet_count'] = len(cached.get('items', []))
                        except Exception:
                            pass
                    catalog_file = d / 'catalog.json'
                    if 'count' not in st and catalog_file.exists():
                        try:
                            st['count'] = len(json.loads(catalog_file.read_text(encoding='utf-8')).get('items', []))
                        except Exception:
                            pass
                    results.append(st)
                except Exception:
                    continue
    groups={}
    for result in results:groups.setdefault(result.get('source_hash') or result['id'],[]).append(result)
    visible=[]
    for group in groups.values():
        primary=max(group,key=lambda s:(not s['auxiliary'],s['history_count'],s.get('status')=='ready',s['id']))
        # Keep an explicitly opened upload and its history selected.
        representative=next((s for s in group if s['id']==current),primary)
        for row in group:
            row['duplicate_count']=len(group)-1
            row['duplicate_of']=primary['id'] if row['id']!=primary['id'] else None
            if include_auxiliary or (row is representative and (not row['auxiliary'] or row['id']==current)):
                visible.append(row)
    visible.sort(key=lambda s:(s['auxiliary'],s.get('filename','').casefold(),s['id']))
    versions={}
    for row in visible:
        versions.setdefault(row.get('filename','').casefold(),set()).add(row.get('source_hash') or row['id'])
    for row in visible:
        row['content_variant']=(row.get('source_hash') or row['id'])[:6] if len(versions[row.get('filename','').casefold()])>1 else None
    return {'items':visible,'hidden_count':len(results)-len(visible),'total_uploads':len(results)}


def load_fresh_sheets(document_id, source=None, fingerprint=None):
    """Return discovered sheets for a document, automatically refreshing stale SHEET_VERSION caches."""
    from cad.sheets import discover_sheets, SHEET_VERSION
    from cad.catalog import CAD_LOCK
    from cad.edit_engine import digest

    path = folder(document_id)
    sheets_file = path / 'sheets-v3.json'
    if sheets_file.is_file():
        try:
            data = json.loads(sheets_file.read_text(encoding='utf-8'))
            if data.get('version') == SHEET_VERSION and isinstance(data.get('items'), list):
                return data['items']
        except Exception:
            pass
    if source is None:
        status = read_status(document_id)
        if not status.get('dxf'):
            return []
        source = path / status['dxf']
    source = Path(source)
    if not source.is_file():
        return []
    with CAD_LOCK:
        if sheets_file.is_file():
            try:
                data = json.loads(sheets_file.read_text(encoding='utf-8'))
                if data.get('version') == SHEET_VERSION and isinstance(data.get('items'), list):
                    return data['items']
            except Exception:
                pass
        sheet_items = discover_sheets(source)
        write_json(
            sheets_file,
            {
                'items': sheet_items,
                'version': SHEET_VERSION,
                'source_hash': fingerprint or digest(source),
            },
        )
        return sheet_items


def create_document(filename, stream, *, read_backend_override=None):
    from backend.services.aps_client import read_backend,Settings
    backend=read_backend_override or read_backend()
    if backend not in ('oda','aps','autocad'):raise ValueError('Backend đọc CAD không hợp lệ.')
    if backend=='aps':Settings.load().check()
    if backend=='autocad':
        from backend.services.autocad_host import ready
        ready()
    from backend.services.raster_cad_service import is_raster_file, convert_scanned_file_to_dxf
    suffix = Path(filename).suffix.lower()
    is_raster = is_raster_file(filename)
    if suffix not in ('.dwg', '.dxf') and not is_raster:
        raise ValueError('Chỉ nhận DWG, DXF, ảnh scan (PNG, JPG, BMP) hoặc PDF scan')
    from backend.services.drawing_storage_service import sanitize_filename
    clean_stem = sanitize_filename(Path(filename).stem, max_len=60)
    candidate_id = clean_stem or uuid.uuid4().hex
    path = ROOT / candidate_id
    if path.exists():
        candidate_id = f"{clean_stem}_{uuid.uuid4().hex[:6]}"
        path = ROOT / candidate_id
    document_id = candidate_id
    path.mkdir(parents=True, exist_ok=True)

    if is_raster:
        source = path / 'original.dxf'
        try:
            convert_scanned_file_to_dxf(filename, stream, source)
        except Exception as e:
            source.unlink(missing_ok=True)
            path.rmdir()
            raise ValueError(f"Không thể xử lý bản vẽ scan/ảnh: {e}")
    else:
        source = path / ('original' + suffix)
        size = 0
        try:
            with source.open('wb') as target:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > 200 * 1024 * 1024:
                        raise ValueError('File vượt giới hạn 200 MB')
                    target.write(chunk)
            if not size:
                raise ValueError('File rỗng')
        except Exception:
            source.unlink(missing_ok=True)
            path.rmdir()
            raise
    write_json(path / 'status.json', dict(id=document_id, filename=Path(filename).name, status='queued',read_backend=backend))
    queue_process(document_id,source)
    return read_status(document_id)


def queue_process(document_id,source):
    with TASK_LOCK:
        previous=PROCESS_TASKS.get(document_id)
        if previous and not previous.done():return
        from backend.services.job_context import submit
        task=submit(POOL,process,document_id,source)
        PROCESS_TASKS[document_id]=task
        def finished(future):
            _upload_finished(document_id,source.parent,future)
            with TASK_LOCK:
                if PROCESS_TASKS.get(document_id) is future:PROCESS_TASKS.pop(document_id,None)
        task.add_done_callback(finished)


def resume_native_import(document_id):
    from backend.services.aps_client import Settings
    path=folder(document_id);status=read_status(document_id)
    provider=status.get('read_backend')
    if provider not in ('aps','autocad'):raise ValueError('Tài liệu này không dùng luồng đọc native.')
    if provider=='aps':Settings.load().check()
    else:
        from backend.services.autocad_host import ready
        ready()
    if status['status']=='ready':return status
    source=next((p for p in (path/'original.dwg',path/'original.dxf') if p.is_file()),None)
    if source is None:raise FileNotFoundError('Không có CAD nguồn để tiếp tục đọc.')
    with TASK_LOCK:
        task=PROCESS_TASKS.get(document_id)
        if task is None or task.done():
            status.update(status='queued',message='Đang tiếp tục tác vụ đọc AutoCAD local đã lưu.' if provider=='autocad' else 'Đang tiếp tục tác vụ đọc APS đã lưu.')
            status.pop('error',None);UPLOAD_FAILURES.pop(document_id,None);UPLOAD_FAILURES.pop(str(path.resolve()),None)
            write_json(path/'status.json',status)
            queue_process(document_id,source)
    return read_status(document_id)


def process(document_id, source):
    path = source.parent
    status = json.loads((path / 'status.json').read_text(encoding='utf-8'))
    try:
        status['status'] = 'reading'
        write_json(path / 'status.json', status)
        from backend.services.aps_client import read_backend
        configured_backend = read_backend()
        backend = configured_backend if status.get('status') != 'ready' else (status.get('read_backend') or configured_backend)
        native_ok = False
        if backend in ('aps','autocad'):
            try:
                from backend.services.aps_jobs import import_source
                def progress(job_id):
                    status.update(native_import_job_id=job_id,message='AutoCAD đang đọc CAD trên máy.' if backend=='autocad' else 'AutoCAD cloud đang đọc CAD; có thể mở lại trang để theo dõi.')
                    write_json(path/'status.json',status)
                source,job_id=import_source(document_id,source,progress=progress,**({'provider':'autocad'} if backend=='autocad' else {}))
                from cad.edit_engine import digest
                status.update(read_backend=backend,native_import_job_id=job_id,native_dxf_hash=digest(source))
                native_ok = True
            except Exception as native_err:
                if source.suffix.lower() == '.dwg':
                    LOG.warning('Native backend %s failed (%s); falling back to ODA converter', backend, native_err)
                else:
                    raise
        if not native_ok and source.suffix.lower() == '.dwg':
            if os.environ.get('CAD_FREE_MODE','0')=='1' and os.environ.get('CAD_DWG_ENABLED','0')!='1':
                raise ValueError('Chế độ miễn phí nhận DXF. Hãy xuất DXF từ phần mềm CAD của bạn rồi tải lên; DWG đã chuyển trước đó vẫn xem được.')
            from cad.converter import converter_path, DWGConverter
            c_path = converter_path()
            output = path / 'converted'
            output.mkdir(exist_ok=True)
            DWGConverter(c_path).convert_dwg_to_dxf(str(path), str(output))
            if (output / 'original.dxf').is_file():
                source = output / 'original.dxf'
            else:
                dxf_candidate = next((p for p in output.iterdir() if p.suffix.lower() == '.dxf'), None)
                if dxf_candidate:
                    source = dxf_candidate
                else:
                    raise ValueError('Chuyển đổi DWG không tạo ra file DXF')
        if source.suffix.lower() == '.dxf':
            # Kích thước "giả" (khối nét + chữ, file xuất từ phần mềm khác) -> dựng lại kích thước thật để sửa được
            try:
                from backend.services.pseudo_dimension_service import normalize_source
                normalize_source(path, source)
            except Exception as norm_err:
                LOG.warning('Pseudo-dimension normalisation skipped: %s', norm_err)
            if source == path / 'original.dxf':
                ensure_dwg_from_dxf(path)
        from cad.catalog import discover
        catalog = discover(source)
        write_json(path / 'catalog.json', catalog)
        try:
            load_fresh_sheets(document_id, source=source)
        except Exception as sheet_err:
            LOG.warning('Sheet pre-cache deferred: %s', sheet_err)
        try:
            from backend.services.exclusion_service import exclusions
            exclusions(document_id, catalog['items'])
        except Exception as ex_err:
            LOG.warning('Exclusion pre-cache deferred: %s', ex_err)
        try:
            from backend.services.part_graph_service import document_graph
            document_graph(document_id)
        except Exception as pg_err:
            LOG.warning('Part graph pre-cache deferred: %s', pg_err)
        status.update(status='ready', dxf=str(source.relative_to(path)), count=len(catalog['items']))
        status.pop('error', None)
        write_json(path / 'status.json', status)

        def _calc_capabilities():
            try:
                from cad.capabilities import report as capability_report
                capabilities = capability_report(source)
                write_json(path / 'cad-capabilities-v1.json', capabilities)
                cur = json.loads((path / 'status.json').read_text(encoding='utf-8'))
                cur['capability_status'] = 'ready'
                write_json(path / 'status.json', cur)
            except Exception as error:
                try:
                    cur = json.loads((path / 'status.json').read_text(encoding='utf-8'))
                    cur.update(capability_status='failed', capability_error=str(error))
                    write_json(path / 'status.json', cur)
                except Exception:
                    pass
            try:
                from backend.services import document_atlas_service as atlas
                atlas.submit(document_id)
            except Exception as atlas_err:
                LOG.warning('Atlas pre-warm deferred: %s', atlas_err)

        try:
            from backend.services.job_context import submit as safe_submit
            safe_submit(POOL, _calc_capabilities)
        except Exception as cap_sched_err:
            LOG.warning('Capability background pre-warm skipped: %s', cap_sched_err)
        return
    except Exception as error:
        if status.get('status') == 'ready':
            LOG.warning('Post-ready optional step failed for %s: %s', document_id, error)
            return
        status.update(status='failed', error=str(error))
    write_json(path / 'status.json', status)


def catalog(document_id):
    path = folder(document_id)
    if read_status(document_id)['status'] != 'ready':
        raise ValueError('Danh mục chưa sẵn sàng')
    cat_file = path / 'catalog.json'
    result = json.loads(cat_file.read_text(encoding='utf-8'))
    items = result.get('items', [])
    if items and not any(i.get('category') == 'mechanical_part' for i in items):
        try:
            status = read_status(document_id)
            dxf_rel = status.get('dxf')
            if dxf_rel:
                source = path / dxf_rel
                if source.is_file():
                    result = discover(source)
                    write_json(cat_file, result)
        except Exception as e:
            LOG.warning('Catalog refresh failed: %s', e)
    for item in result.get('items',[]):
        if item.get('kind')=='table':
            item['read_status']='preview_available'
            item['warning']='Bấm Đọc dữ liệu CAD để kiểm tra ô native, tiêu đề cột và các dòng vật tư trong bảng này.'
    return result


def sort_sheets_hierarchically(sheets: list[dict], filename: str = '') -> list[dict]:
    """Sorts sheets by engineering hierarchy so the master product drawing is first,
    followed by major subassemblies, component details, and workshop stage sheets."""
    if not sheets:
        return []
    import re
    from bom.reader import normalized

    codes = re.findall(r'\b\d+\.\d+\.\d+\b', filename or '')
    doc_code = codes[0] if codes else ''
    token_m = re.search(r'\(([^)]+)\)', filename or '')
    name_token = normalized(token_m.group(1)) if token_m else ''

    def score_sheet(s):
        name = normalized(s.get('name', ''))
        title = normalized(s.get('title', ''))
        texts = ' '.join(normalized(t) for t in s.get('texts', []))
        all_text = f'{name} {title} {texts}'
        score = 0
        if doc_code:
            if doc_code in name:
                score += 1500
            elif doc_code in all_text:
                score += 1000
        if name_token and len(name_token) >= 3:
            if name_token in name:
                score += 700
            elif name_token in all_text:
                score += 400
        if 'bang ke' in texts or 'bảng kê' in texts or len(s.get('bom', [])) > 0:
            score += 800
        if '01/01' in name or '01/01' in title or '01/01' in texts:
            score += 300
        if any(k in name for k in ('khung xe day', 'xe day', 'cart', 'san pham', 'tong the', 'khung ban', 'ban ve tong the')):
            score += 400
        stage_kws = ('to nham tay', 'to nham', 'to phoi', 'to han', 'to khoang', 'to son', 'to cat', 'ban ve to', 'khoan')
        if any(k in name for k in stage_kws) or any(k in texts for k in ('to nham tay', 'to phoi', 'to khoang', 'to han')):
            score -= 600
        cum_m = re.search(r'cum\s*(\d+)', name)
        if cum_m:
            score += 100 + int(cum_m.group(1)) * 5
        elif 'cum' in name or 'khung hop' in name:
            score += 80
        return score

    indexed_sheets = list(enumerate(sheets))
    indexed_sheets.sort(key=lambda pair: (-score_sheet(pair[1]), pair[0]))
    result = []
    for rank, (orig_idx, sheet) in enumerate(indexed_sheets):
        s_copy = dict(sheet)
        if rank == 0:
            s_copy['is_master'] = True
        result.append(s_copy)
    return result

