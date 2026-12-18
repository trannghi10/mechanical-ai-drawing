from fastapi import FastAPI
from fastapi import UploadFile, HTTPException, Request, Body, File
from fastapi.responses import FileResponse, Response, RedirectResponse
from pydantic import BaseModel, Field
from pathlib import Path
from typing import Literal, List, Optional
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / '.env', override=True, encoding='utf-8-sig')
import os
import logging
os.environ.setdefault('CAD_ALLOW_REMOTE', '1')


class _SuppressEzdxfHandleZeroFilter(logging.Filter):
    def filter(self, record):
        return 'Required line type #0 does not exist' not in record.getMessage()


logging.getLogger('ezdxf').addFilter(_SuppressEzdxfHandleZeroFilter())
from backend.services import catalog_service as service
from cad.catalog import preview, CAD_LOCK, get_document_lock, CURRENT_DOCUMENT_ID
from cad.sheets import discover_sheets, render_sheet, excluded_regions, discarded, geometry_index
from cad.catalog import load_document
from backend.aps_routes import router as aps_router, documents as aps_documents
from backend.autocad_routes import router as autocad_router
from backend.atlas_routes import router as atlas_router
from backend.dataset_routes import router as dataset_router
from backend.release_routes import router as release_router
from backend.edit_gate_routes import router as edit_gate_router
from backend.collaboration_routes import router as collaboration_router

app = FastAPI(
    title="Mechanical AI Drawing",
    description="AI system for understanding and modifying mechanical DWG drawings",
    version="0.1.0"
)

app.include_router(aps_router)
app.include_router(aps_documents)
app.include_router(autocad_router)
app.include_router(atlas_router)
app.include_router(dataset_router)
app.include_router(release_router)
app.include_router(edit_gate_router)
app.include_router(collaboration_router)


@app.middleware("http")
async def document_context_middleware(request: Request, call_next):
    from cad.catalog import CURRENT_DOCUMENT_ID
    path_parts = request.url.path.strip("/").split("/")
    token = None
    if len(path_parts) >= 2 and path_parts[0] == "documents":
        doc_id = path_parts[1]
        token = CURRENT_DOCUMENT_ID.set(doc_id)
    try:
        return await call_next(request)
    finally:
        if token is not None:
            CURRENT_DOCUMENT_ID.reset(token)


@app.on_event('startup')
async def recover_relationship_jobs():
    try:
        import anyio.to_thread
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = max(limiter.total_tokens, 120)
    except Exception:
        pass
    from backend.services.database_service import ensure_initialized
    import threading
    try:
        ensure_initialized()
    except Exception as e:
        logging.getLogger(__name__).warning("Startup DB initialization warning: %s", e)

    def _bg_recover():
        try:
            from backend.services.relationship_revision_service import recover_interrupted
            recover_interrupted()
        except Exception as rec_err:
            logging.getLogger(__name__).warning("Background recovery warning: %s", rec_err)

    threading.Thread(target=_bg_recover, daemon=True).start()


@app.middleware('http')
async def protect_cloud_actions(request: Request, call_next):
    # Reading document lists/previews/downloads needs the same boundary as
    # writes. Host validation also covers DNS rebinding with no Origin header.
    from backend.local_access import denial
    reason=denial(request)
    if reason:
        from fastapi.responses import JSONResponse
        return JSONResponse({'detail':reason},status_code=403)
    import uuid
    request_id=uuid.uuid4().hex
    response=await call_next(request)
    response.headers['X-Request-ID']=request_id
    if request.url.path in ('/', '/explorer'):
        response.headers['Cache-Control']='no-store'
    return response


@app.get("/")
@app.get("/explorer")
async def workspace():
    return FileResponse(Path(__file__).resolve().parents[1] / 'frontend' / 'index.html')


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return Response(status_code=204)


@app.get("/health")
async def health():
    return {
        "status": "ok"
    }


@app.get('/database/status')
def database_status():
    from backend.services.database_service import status
    return status()


@app.get('/database/health')
def database_health():
    from backend.services.database_service import status
    result=status()
    summary={key:result[key] for key in ('backend','ready','documents','revisions','message') if key in result}
    summary['details_allowed']=True
    return summary


@app.get('/api/edit-history')
def list_edit_history(limit: int = 200, author: str = '', q: str = ''):
    from backend.services import database_service as database
    return database.list_employee_edit_history(limit=limit, author=author, query=q)


@app.get('/workspace.css',include_in_schema=False)
async def workspace_styles():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/workspace.css',media_type='text/css')


@app.get('/rectangle-ui.js',include_in_schema=False)
async def rectangle_ui_script():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/rectangle-ui.js',media_type='application/javascript')


@app.get('/workspace-ui.js',include_in_schema=False)
async def workspace_ui():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/workspace-ui.js',media_type='application/javascript')


@app.get('/document-request.js',include_in_schema=False)
async def document_request_script():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/document-request.js',media_type='application/javascript')


@app.get('/block-selector.js',include_in_schema=False)
async def block_selector_script():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/block-selector.js',media_type='application/javascript')


@app.get('/smart-target-selector.js',include_in_schema=False)
async def smart_target_selector_script():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/smart-target-selector.js',media_type='application/javascript')


@app.get('/collaboration.js',include_in_schema=False)
async def collaboration_script():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/collaboration.js',media_type='application/javascript')


@app.get('/help',include_in_schema=False)
def user_help():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/help.html',media_type='text/html')


@app.get('/relationship-review',include_in_schema=False)
def relationship_review_page():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/relationship-review.html',media_type='text/html')


@app.get('/relationship-review.js',include_in_schema=False)
def relationship_review_script():
    return FileResponse(Path(__file__).resolve().parents[1]/'frontend/relationship-review.js',media_type='application/javascript')


@app.get('/ai/status')
def ai_status():
    from backend.services.ai_provider import settings
    try:
        provider,model=settings()
        if provider=='native':
            from backend.services.native_ai_service import status
            return dict(status(),checked_engine_available=True)
        if provider=='ollama':
            from backend.services.ollama_service import status
            return status()
        return {'provider':provider,'model':model,'local_only':False,'ready':True,
                'message':('Chế độ OpenAI: ảnh và dữ liệu CAD được gửi đến OpenAI khi phân tích.' if provider=='openai' else 'Chế độ Gemini: dữ liệu được gửi đến Google khi phân tích.')}
    except ValueError as error:
        return {'provider':'blocked','local_only':True,'ready':False,'message':str(error)}


@app.post('/ai/start')
def start_local_ai(request: Request):
    if not request.client or request.client.host not in ('127.0.0.1','::1','testclient'):
        raise HTTPException(403,'Chỉ khởi động AI từ máy nội bộ.')
    from backend.services.ai_provider import settings
    from backend.services.local_runtime_service import start
    try:
        if settings()[0]!='native':raise ValueError('Khởi động này chỉ dành cho AI nội bộ native.')
        return start()
    except ValueError as error:raise HTTPException(422,str(error))


@app.get('/documents-lookup')
def lookup_documents(q: str = ''):
    """Tìm bản vẽ đã có theo mã file / mã tờ / mã chi tiết (cho chat 'mở bản vẽ <mã>')."""
    from backend.services.document_lookup_service import find_documents, list_documents_brief, extract_codes
    q = str(q or '')[:300]
    return {'query': q, 'codes': extract_codes(q), 'matches': find_documents(q), 'available': list_documents_brief()}


@app.get('/documents')
def list_documents(include_auxiliary: bool = False, current: str = ''):
    return service.list_documents(include_auxiliary=include_auxiliary,current=current)


@app.post('/documents', status_code=202)
def upload(file: UploadFile):
    try:
        return service.create_document(file.filename or '', file.file)
    except ValueError as error:
        raise HTTPException(400, str(error))
    finally:
        file.file.close()


@app.get('/documents/{document_id}/cad-capabilities')
def cad_capabilities(document_id:str,offset:int=0,limit:int=50):
    if offset<0 or not 1<=limit<=200:raise HTTPException(400,'Phân trang CAD không hợp lệ')
    from backend.services.capability_service import get
    try:return get(document_id,offset,limit)
    except FileNotFoundError as error:raise HTTPException(404,str(error))
    except ValueError as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/block-assembly')
def block_assembly(document_id: str):
    from backend.services.block_assembly_service import get_block_assembly
    try:
        return get_block_assembly(document_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error))
    except ValueError as error:
        raise HTTPException(422, str(error))


@app.get('/documents/{document_id}/blocks')
def document_blocks(document_id: str):
    if os.environ.get('CAD_DEV_RELOAD', '0') == '1':
        import importlib
        import cad.sheets
        import cad.renderer_patch
        import backend.services.block_service
        importlib.reload(cad.sheets)
        importlib.reload(cad.renderer_patch)
        importlib.reload(backend.services.block_service)
    from backend.services.block_service import get_all_document_blocks
    try:
        return get_all_document_blocks(document_id)
    except FileNotFoundError as error:
        raise HTTPException(404, str(error))
    except ValueError as error:
        raise HTTPException(422, str(error))




@app.get('/documents/{document_id}')
def status(document_id: str):
    try:
        return service.read_status(document_id)
    except FileNotFoundError:
        raise HTTPException(404, 'Document không tồn tại')


@app.get('/documents/{document_id}/catalog')
def get_catalog(document_id: str):
    try:
        data=service.catalog(document_id)
        try:
            from backend.services.exclusion_service import exclusions as read_exclusions
            ex=read_exclusions(document_id,data['items'])
            ids=set(ex.get('ids',[]))
            data['items']=[i for i in data['items'] if i['id'] not in ids]
            data['excluded_count']=len(ids)
        except Exception:
            data['excluded_count']=0
        return data
    except FileNotFoundError:
        raise HTTPException(404, 'Document không tồn tại')
    except ValueError as error:
        raise HTTPException(409, str(error))


class Selection(BaseModel):
    ids: list[str]


class ParameterLinkRequest(Selection):
    source_hash:str=Field(pattern=r'^[0-9a-f]{64}$')
    rule:dict
    confirmed:Literal[True]


@app.get('/documents/{document_id}/parameter-links')
def get_parameter_links(document_id:str):
    from backend.services.parameter_link_service import get
    try:return get(document_id)
    except FileNotFoundError as error:raise HTTPException(404,str(error))
    except ValueError as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/parameter-links')
def save_parameter_link(document_id:str,body:ParameterLinkRequest):
    from backend.services.parameter_link_service import save
    targets=reading_targets(document_id,body.ids)
    try:return save(document_id,targets,body.source_hash,body.rule)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.delete('/documents/{document_id}/parameter-links/{link_id}')
def remove_parameter_link(document_id:str,link_id:str,source_hash:str):
    from backend.services.parameter_link_service import remove
    try:return remove(document_id,link_id,source_hash)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


class CuboidCandidatesRequest(Selection):
    source_hash:str=Field(pattern=r'^[0-9a-f]{64}$')
    dimension_ref:str=Field(min_length=1,max_length=256)


class CuboidLinkRequest(BaseModel):
    candidate_id:str=Field(pattern=r'^[0-9a-f]{24}$')
    body_id:str=Field(pattern=r'^[0-9a-f]{24}$')
    source_hash:str=Field(pattern=r'^[0-9a-f]{64}$')
    anchor:Literal['center','vertex']
    vertex:Literal['A','B','C','D','E','F','G','H']|None=None
    confirmed:Literal[True]


@app.post('/documents/{document_id}/cuboid-candidates')
def inspect_cuboid_candidates(document_id:str,body:CuboidCandidatesRequest):
    from backend.services.cuboid_link_service import candidates
    targets=reading_targets(document_id,body.ids)
    try:
        result=candidates(document_id,targets,body.dimension_ref)
        if result['source_hash']!=body.source_hash:raise ValueError('Nguồn CAD đã thay đổi; cần đọc lại hồ sơ')
        return result
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/cuboid-candidates/{candidate_id}/{body_id}/preview')
def cuboid_candidate_preview(document_id:str,candidate_id:str,body_id:str,source_hash:str):
    from backend.services.cuboid_link_service import preview
    try:return Response(preview(document_id,candidate_id,body_id,source_hash),media_type='image/svg+xml',headers={'Cache-Control':'no-store'})
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/cuboid-links')
def get_cuboid_links(document_id:str):
    from backend.services.cuboid_link_service import get
    try:return get(document_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/cuboid-links')
def confirm_cuboid_link(document_id:str,body:CuboidLinkRequest):
    from backend.services.cuboid_link_service import save
    try:return save(document_id,body.candidate_id,body.body_id,body.source_hash,body.anchor,body.vertex)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.delete('/documents/{document_id}/cuboid-links/{body_id}')
def remove_cuboid_link(document_id:str,body_id:str,source_hash:str):
    from backend.services.cuboid_link_service import remove
    try:return remove(document_id,body_id,source_hash)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


class PartSelection(BaseModel):
    map_id:str=Field(pattern=r'^[a-f0-9]{24}$')
    view_id:str=Field(min_length=1,max_length=80)
    source_hash:str=Field(pattern=r'^[a-f0-9]{64}$')
    part_code:str=Field(min_length=1,max_length=128)


class DocumentTargetChoice(BaseModel):
    atlas_id:str=Field(pattern=r'^[a-f0-9]{32}$')
    source_hash:str=Field(pattern=r'^[a-f0-9]{64}$')
    part_code:str=Field(min_length=1,max_length=128)


class ChangeRequest(BaseModel):
    ids: list[str]=Field(default_factory=list)
    request: str
    part_selection:PartSelection|None=None
    whole_document:bool=False
    target_choice:DocumentTargetChoice|None=None
    base_revision_id:str|None=None
    author_name: str | None = None
    author_username: str | None = None
    author_role: str | None = None
    notes: str | None = None


class InspectionRequest(BaseModel):
    ids: list[str]
    request: str = Field(default='',max_length=4000)


def reading_targets(document_id,ids):
    catalog={c['id']:c for c in get_catalog(document_id)['items']}
    sheets={s['id']:s for s in get_sheets(document_id)['items']}
    all_items={**catalog,**sheets}
    chosen=set(ids)
    if not chosen or len(chosen)>4 or not chosen<=set(all_items):
        raise HTTPException(400,'Chọn từ 1 đến 4 khung, block hoặc bảng CAD hợp lệ để đọc')
    return [all_items[i] for i in chosen]


@app.post('/documents/{document_id}/reading-report')
def get_reading_report(document_id:str,body:Selection):
    from backend.services.inspection_service import reading_report
    targets=reading_targets(document_id,body.ids)
    try:return reading_report(document_id,targets)[1]
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/design-model')
def get_design_model(document_id:str,body:Selection):
    from backend.services.design_model_service import get
    targets=reading_targets(document_id,body.ids)
    try:return get(document_id,targets)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


class PartMapRequest(Selection):
    include_related: bool = True


@app.post('/documents/{document_id}/part-map')
def recognize_parts(document_id:str,body:PartMapRequest):
    from backend.services.design_model_service import part_map
    targets=reading_targets(document_id,body.ids)
    try:return part_map(document_id,targets,body.include_related)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/part-map/{map_id}/views/{view_id}/preview')
def recognized_part_preview(document_id:str,map_id:str,view_id:str,source_hash:str):
    from backend.services.design_model_service import part_view_preview
    try:
        content=part_view_preview(document_id,map_id,view_id,source_hash)
        return Response(content,media_type='image/svg+xml',headers={'Cache-Control':'no-store'})
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/inspect')
def inspect_drawing(document_id:str,body:InspectionRequest):
    from backend.services.inspection_service import inspect_selection
    from backend.services.gemini_service import AIError
    targets=reading_targets(document_id,body.ids)
    try:return inspect_selection(document_id,targets,body.request.strip())
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))
    except AIError as error:raise HTTPException(error.status,str(error))


@app.get('/documents/{document_id}/inspections/{inspection_id}')
def get_inspection(document_id:str,inspection_id:str):
    import hashlib,json
    from backend.services.revision_service import safe_id
    try:
        path=service.folder(document_id)
        result=json.loads((path/'inspections'/(safe_id(inspection_id)+'.json')).read_text(encoding='utf8'))
        source=path/service.read_status(document_id)['dxf']
        if result['source_hash']!=hashlib.sha256(source.read_bytes()).hexdigest():
            raise HTTPException(409,'Kết quả đọc thuộc phiên bản CAD cũ; hãy đọc lại.')
        from backend.services.inspection_service import ground_reading,GROUNDING_VERSION
        result['readings']=[reading if reading.get('grounding_version')==GROUNDING_VERSION else ground_reading(reading,result['facts']) for reading in result.get('readings',[])]
        return result
    except (ValueError,FileNotFoundError):raise HTTPException(404,'Kết quả đọc không tồn tại')


class Clarifications(BaseModel):
    answers: list[str]


class DocumentChatRequest(BaseModel):
    message: str
    current_request: str = ''
    plan_id: str | None = None
    author_name: str | None = None
    history: list[dict] = Field(default_factory=list)
    base_revision_id: str | None = None


class DependencyConfirmation(BaseModel):
    confirmed_dependencies: list[int] = Field(default_factory=list)
    preview_only: bool = False
    author_name: str | None = None
    author_username: str | None = None
    author_role: str | None = None
    notes: str | None = None


def public_change_plan(data):
    # The checked snapshot is server-side execution evidence. The viewer only
    # needs its availability flag, not a second huge copy of CAD operations.
    return {k:v for k,v in data.items() if k!='checked_preview_plan'}


@app.post('/documents/{document_id}/change-plans/{plan_id}/refine')
def refine_plan(document_id: str,plan_id: str,body: Clarifications):
    from backend.services.change_service import refine_change
    try:
        from backend.services.planning_control import bounded
        with bounded():return public_change_plan(refine_change(document_id,plan_id,body.answers))
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))
    except Exception as error:
        from backend.services.gemini_service import AIError
        if isinstance(error,AIError):raise HTTPException(error.status,str(error))
        raise HTTPException(502,'Không lập lại được kế hoạch AI. Chưa tạo bản sửa.')


@app.get('/documents/{document_id}/understanding')
def get_drawing_understanding(document_id: str):
    """Kết quả AI quan sát trước bản vẽ (chi tiết, hình chiếu, ý nghĩa từng kích thước)."""
    from backend.services import catalog_service as storage
    from backend.services.drawing_understanding_service import read, feature_catalog
    storage.folder(document_id)
    data = read(document_id)
    if data.get('status') == 'ready':
        data = dict(data, catalog=feature_catalog(data))
    return data


@app.post('/documents/{document_id}/understanding')
def start_drawing_understanding(document_id: str, force: bool = False):
    """Cho AI quan sát bản vẽ (chạy nền, mỗi file nguồn một lần; force=true để quan sát lại)."""
    from backend.services import catalog_service as storage
    from backend.services.drawing_understanding_service import submit
    storage.folder(document_id)
    # Đọc sẵn dữ kiện bản vẽ (chữ, bảng, lỗ, dung sai) cho chat để câu hỏi đầu tiên trả lời ngay
    import threading
    from backend.services.cad_chat_service import _drawing_facts, _dimension_index
    threading.Thread(target=lambda: (_drawing_facts(document_id), _dimension_index(document_id)), daemon=True).start()
    try:
        return submit(document_id, force=force)
    except ValueError as error:
        raise HTTPException(409, str(error))


@app.get('/documents/{document_id}/impact')
def get_change_impact(document_id: str, plan_id: str | None = None, revision_id: str | None = None):
    """Giải thích thay đổi theo tên chi tiết: đổi trực tiếp, đổi kéo theo, giữ nguyên."""
    from backend.services import catalog_service as storage
    from backend.services.cad_chat_service import describe_impact
    storage.folder(document_id)
    if not plan_id and not revision_id:
        raise HTTPException(400, 'Cần plan_id hoặc revision_id')
    return describe_impact(document_id, plan_id=plan_id, revision_id=revision_id)


@app.get('/documents/{document_id}/revisions/{revision_id}/review')
def get_revision_review(document_id: str, revision_id: str):
    """AI tự rà soát bản sửa: sót chỗ cùng đặc trưng, yêu cầu chưa được áp dụng, số ghi lệch hình, đổi ngoài ý."""
    from backend.services.revision_review_service import review_revision
    try:
        return review_revision(document_id, revision_id)
    except FileNotFoundError as err:
        raise HTTPException(404, str(err))


@app.post('/documents/{document_id}/chat')
def chat_with_cad_ai(document_id: str, body: DocumentChatRequest):
    from backend.services.cad_chat_service import handle_document_chat
    try:
        return handle_document_chat(
            document_id=document_id,
            message=body.message,
            current_request=body.current_request,
            plan_id=body.plan_id,
            history=[{"role": str(h.get("role") or ""), "text": str(h.get("text") or "")} for h in body.history[-12:] if isinstance(h, dict)],
            base_revision_id=body.base_revision_id,
        )
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(422, str(error))
    except Exception as error:
        raise HTTPException(500, f'Không thể xử lý hội thoại CAD: {error}')



@app.post('/documents/{document_id}/change-plans')
def create_change_plan(document_id: str, body: ChangeRequest):
    if os.environ.get('HOT_RELOAD'):
        import importlib, sys
        for mod_name in ['cad.geometry', 'cad.dimensions', 'cad.dimension_associations', 'cad.entities', 'rules.dimension_rules', 'backend.services.intent_service', 'backend.services.auto_layout_service', 'backend.services.projection_detail_service', 'backend.services.structural_analysis_service', 'backend.services.mechanism_cad_service', 'backend.services.assembly_planner', 'backend.services.universal_planner', 'backend.services.geometric_stretch_service', 'backend.services.revision_service', 'backend.services.change_service', 'backend.services.comparison_service', 'backend.services.assembly_relationship_service']:
            if mod_name in sys.modules:
                try:
                    importlib.reload(sys.modules[mod_name])
                except Exception:
                    pass
    from backend.services.change_service import plan_change
    from backend.services.gemini_service import AIError
    if body.whole_document or body.target_choice:
        raise HTTPException(400,'Dùng tác vụ phân tích toàn file tại planning-jobs để theo dõi quá trình đọc và tìm chi tiết.')
    catalog_items = get_catalog(document_id)['items']
    sheet_items = get_sheets(document_id)['items']
    extra_blocks = []
    try:
        from backend.services.block_service import get_all_document_blocks
        extra_blocks = get_all_document_blocks(document_id).get('blocks', [])
    except Exception:
        pass
    all_items = catalog_items + sheet_items + extra_blocks
    ids = set(body.ids)
    if not ids or not ids <= {i['id'] for i in all_items}:
        raise HTTPException(400, 'Chọn bản vẽ hoặc block hợp lệ trước khi nhập yêu cầu')
    if not body.request.strip() or len(body.request) > 4000:
        raise HTTPException(400, 'Yêu cầu phải có từ 1 đến 4000 ký tự')
    user_selected_targets = [i for i in all_items if i['id'] in ids]
    valid_doc_sheets = [s for s in sheet_items if s.get('category') != 'reference']
    # Tự động rà soát toàn bộ bản vẽ trong file: khi user chọn bất kỳ bản vẽ nào,
    # phạm vi tìm kiếm và đồng bộ bao trùm toàn bộ các tờ bản vẽ trong tài liệu
    if valid_doc_sheets and not any(t.get('kind') == 'block' for t in user_selected_targets):
        targets = valid_doc_sheets
    else:
        targets = user_selected_targets
    try:
        from backend.services.planning_control import bounded
        kwargs={'part_selection':body.part_selection} if body.part_selection else {}
        kwargs['root_target_ids'] = list(ids)
        kwargs['focus_sheet_id'] = list(ids)[0]
        kwargs['all_sheets'] = valid_doc_sheets or sheet_items
        from backend.services import database_service as database
        if body.base_revision_id: kwargs['base_revision_id'] = body.base_revision_id
        eff_name, eff_uname, eff_role = database.resolve_author(body.author_name, body.author_username, body.author_role)
        if eff_name: kwargs['author_name'] = eff_name
        if eff_uname: kwargs['author_username'] = eff_uname
        if eff_role: kwargs['author_role'] = eff_role
        if body.notes: kwargs['notes'] = body.notes
        with bounded():return public_change_plan(plan_change(document_id,targets,body.request.strip(),**kwargs))
    except ValueError as error:
        raise HTTPException(422,str(error))
    except AIError as error:
        raise HTTPException(error.status,str(error))
    except Exception as error:
        import traceback; traceback.print_exc()
        raise HTTPException(500,f'Lỗi xử lý nội bộ khi phân tích CAD: {error}')


_REVISION_SUMMARY_CACHE = {}
_PLAN_SUMMARY_CACHE = {}

def _cached_revision_summary(p, document_id: str):
    import json
    try:
        st = p.stat()
        key = (str(p.resolve()), st.st_mtime_ns)
        cached = _REVISION_SUMMARY_CACHE.get(key)
        if cached is not None:
            return cached
        r = json.loads(p.read_text(encoding='utf8'))
        summary = dict(
            {k: r[k] for k in ('id', 'plan_id', 'status', 'complete_product_backup', 'preview_only_reason',
                               'root_target_ids', 'changed_targets', 'affected_components', 'base_revision_id',
                               'user_request', 'created_at', 'history_chain', 'execution_mode', 'dwg_ready') if k in r},
            document_id=document_id,
            target_ids=[t['id'] for t in r.get('targets', [])]
        )
        _REVISION_SUMMARY_CACHE[key] = summary
        return summary
    except Exception:
        return {'id': p.parent.name, 'document_id': document_id, 'status': 'unknown'}

def _cached_plan_summary(p):
    import json
    try:
        st = p.stat()
        key = (str(p.resolve()), st.st_mtime_ns)
        cached = _PLAN_SUMMARY_CACHE.get(key)
        if cached is not None:
            return cached
        r = json.loads(p.read_text(encoding='utf8'))
        summary = {k: r.get(k) for k in ('id', 'request')}
        _PLAN_SUMMARY_CACHE[key] = summary
        return summary
    except Exception:
        return {'id': p.stem, 'request': ''}


@app.get('/documents/{document_id}/change-plans')
def list_change_plans(document_id: str, summary: bool = False):
    import json
    try:
        path=service.folder(document_id)/'change-plans'
        if not path.is_dir():
            return {'items':[]}
        sorted_files = sorted(path.glob('*.json'), key=lambda p:p.stat().st_mtime, reverse=True)[:50]
        if summary:
            rows = [_cached_plan_summary(p) for p in sorted_files]
            return {'items': rows}
        rows = [json.loads(p.read_text(encoding='utf8')) for p in sorted_files]
        return {'items': [public_change_plan(row) for row in rows]}
    except FileNotFoundError:raise HTTPException(404,'Document không tồn tại')


@app.post('/documents/{document_id}/planning-jobs',status_code=202)
def create_planning_job(document_id:str,body:ChangeRequest):
    from backend.services.planning_jobs import submit
    if not body.request.strip() or len(body.request)>4000:raise HTTPException(400,'Yêu cầu phải có từ 1 đến 4000 ký tự')
    if not body.ids and not body.whole_document:
        body.whole_document = True
    if body.whole_document:
        body.ids = []
    selected_ids = list(body.ids) if body.ids else []
    sheet_items = get_sheets(document_id).get('items', [])
    valid_doc_sheets = [s for s in sheet_items if s.get('category') != 'reference']
    if body.whole_document or not selected_ids:
        targets = []
    elif valid_doc_sheets:
        # Tự động rà soát toàn bộ các bản vẽ trong file
        targets = valid_doc_sheets
    else:
        targets = reading_targets(document_id, body.ids)
    extra={}
    if selected_ids:
        extra['root_target_ids'] = selected_ids
        extra['focus_sheet_id'] = selected_ids[0]
    extra['all_sheets'] = valid_doc_sheets or sheet_items
    if body.part_selection:extra['part_selection']=body.part_selection
    if body.whole_document:extra['whole_document']=True
    if body.target_choice:extra['target_choice']=body.target_choice.model_dump()
    from backend.services import database_service as database
    if body.base_revision_id:extra['base_revision_id']=body.base_revision_id
    eff_name, eff_uname, eff_role = database.resolve_author(body.author_name, body.author_username, body.author_role)
    if eff_name:extra['author_name']=eff_name
    if eff_uname:extra['author_username']=eff_uname
    if eff_role:extra['author_role']=eff_role
    if body.notes:extra['notes']=body.notes
    try:return submit(document_id,targets,body.request.strip(),**extra)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/planning-jobs/{job_id}')
def read_planning_job(document_id:str,job_id:str):
    from backend.services.planning_jobs import read
    try:return read(document_id,job_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(404,'Tác vụ không tồn tại trong file này.')


@app.delete('/documents/{document_id}/planning-jobs/{job_id}')
def cancel_planning_job(document_id:str,job_id:str):
    from backend.services.planning_jobs import cancel
    try:return cancel(document_id,job_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(404,'Tác vụ không tồn tại trong file này.')


@app.get('/documents/{document_id}/change-plans/{plan_id}')
def read_change_plan(document_id: str,plan_id: str):
    from backend.services.revision_service import safe_id, ensure_changed_targets
    import json
    try:
        file=service.folder(document_id)/'change-plans'/(safe_id(plan_id)+'.json')
        data=json.loads(file.read_text(encoding='utf8'))
        if not data.get('changed_targets'):
            try:
                source=service.folder(document_id)/service.read_status(document_id)['dxf']
                from backend.services.change_service import context_for
                ctx=context_for(source,data.get('targets',[]))
                ensure_changed_targets(data,ctx,data.get('targets',[]))
                service.write_json(file, data)
            except Exception:
                ensure_changed_targets(data,targets=data.get('targets',[]))
        return public_change_plan(data)
    except (ValueError,FileNotFoundError):raise HTTPException(404,'Kế hoạch không tồn tại')


@app.get('/documents/{document_id}/revisions/{revision_id}')
def get_revision(document_id: str,revision_id: str, summary: bool = False):
    from backend.services.revision_service import read_revision
    try:
        result=read_revision(document_id,revision_id)[1]
        # The viewer does not need tens of thousands of raw audit snapshots.
        # Full receipts remain available through the default endpoint.
        if summary:result={k:v for k,v in result.items() if k!='validation'}
        return result
    except (ValueError,FileNotFoundError):raise HTTPException(404,'Revision không tồn tại')


@app.get('/documents/{document_id}/revisions/{revision_id}/detailed-changes')
def get_revision_detailed_changes(document_id: str, revision_id: str, format: Literal['json', 'csv'] = 'json', limit: int = 500):
    from backend.services.revision_service import build_detailed_change_log, build_detailed_change_csv
    try:
        if format == 'csv':
            csv_text = build_detailed_change_csv(document_id, revision_id=revision_id)
            return Response(
                content=csv_text.encode('utf-8'),
                media_type='text/csv; charset=utf-8',
                headers={
                    'Content-Disposition': f'attachment; filename="chi_tiet_thay_doi_{revision_id[:8]}.csv"',
                    'Cache-Control': 'no-store'
                }
            )
        return build_detailed_change_log(document_id, revision_id=revision_id, limit=limit)
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(404, str(error))


@app.get('/documents/{document_id}/change-plans/{plan_id}/detailed-changes')
def get_plan_detailed_changes(document_id: str, plan_id: str, format: Literal['json', 'csv'] = 'json', limit: int = 500):
    from backend.services.revision_service import build_detailed_change_log, build_detailed_change_csv
    try:
        if format == 'csv':
            csv_text = build_detailed_change_csv(document_id, plan_id=plan_id)
            return Response(
                content=csv_text.encode('utf-8'),
                media_type='text/csv; charset=utf-8',
                headers={
                    'Content-Disposition': f'attachment; filename="ke_hoach_thay_doi_{plan_id[:8]}.csv"',
                    'Cache-Control': 'no-store'
                }
            )
        return build_detailed_change_log(document_id, plan_id=plan_id, limit=limit)
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(404, str(error))


@app.post('/documents/{document_id}/change-plans/{plan_id}/review-process')
def review_process_images(document_id:str,plan_id:str):
    from backend.services.process_vision_service import review_process
    from backend.services.gemini_service import AIError
    try:return review_process(document_id,plan_id)
    except AIError as error:raise HTTPException(error.status,str(error))
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/change-plans/{plan_id}/apply')
def apply_change(document_id: str,plan_id: str,confirmation: DependencyConfirmation | None = None):
    if os.environ.get('HOT_RELOAD'):
        import importlib, sys
        for mod_name in ['cad.geometry', 'cad.dimensions', 'cad.entities', 'rules.dimension_rules', 'backend.services.intent_service', 'backend.services.auto_layout_service', 'backend.services.projection_detail_service', 'backend.services.structural_analysis_service', 'backend.services.mechanism_cad_service', 'backend.services.assembly_planner', 'backend.services.universal_planner', 'backend.services.revision_service', 'cad.dimension_associations', 'backend.services.geometric_stretch_service']:
            if mod_name in sys.modules:
                try:
                    importlib.reload(sys.modules[mod_name])
                except Exception:
                    pass
    from backend.services.revision_service import apply_plan
    from backend.services import database_service as database
    author_kwargs = {}
    raw_name = confirmation.author_name if confirmation else None
    raw_uname = confirmation.author_username if confirmation else None
    raw_role = confirmation.author_role if confirmation else None
    eff_name, eff_uname, eff_role = database.resolve_author(raw_name, raw_uname, raw_role)
    if eff_name: author_kwargs['author_name'] = eff_name
    if eff_uname: author_kwargs['author_username'] = eff_uname
    if eff_role: author_kwargs['author_role'] = eff_role
    if confirmation and confirmation.notes: author_kwargs['notes'] = confirmation.notes
    try:
        with get_document_lock(document_id):return apply_plan(document_id,plan_id,confirmation.confirmed_dependencies if confirmation else [],confirmation.preview_only if confirmation else False,**author_kwargs)
    except (ValueError,FileNotFoundError) as error:
        import logging; logging.getLogger(__name__).error(f"apply_plan failed: {error}", exc_info=True)
        raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/revisions')
def list_revisions(document_id: str, summary: bool = False):
    import json
    try:
        service.read_status(document_id)
        rev_folder = service.folder(document_id)/'revisions'
        if not rev_folder.is_dir():
            return {'items':[]}
        files=sorted(rev_folder.glob('*/revision.json'),key=lambda p:p.stat().st_mtime,reverse=True)[:50]
        if summary:
            rows = [_cached_revision_summary(p, document_id) for p in files]
            return {'items': rows}
        rows=[json.loads(p.read_text(encoding='utf8')) for p in files]
        return {'items':rows}
    except (ValueError,FileNotFoundError) as error:raise HTTPException(404,str(error))


@app.post('/documents/{document_id}/change-plans/{plan_id}/apply-checked-preview')
def apply_checked_preview(document_id: str, plan_id: str):
    from backend.services.checked_preview_service import apply
    try:
        with get_document_lock(document_id):return apply(document_id,plan_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/sheets/{sheet_id}/preview')
def get_revision_preview(document_id: str,revision_id: str,sheet_id: str):
    from backend.services.revision_service import revision_preview
    try:
        with get_document_lock(document_id):content=revision_preview(document_id,revision_id,sheet_id)
        return Response(content,media_type='image/svg+xml',headers={'Cache-Control':'no-cache'})
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/revisions/{revision_id}/approve')
def approve_revision(document_id: str,revision_id: str,confirmation: DependencyConfirmation | None = None):
    from backend.services.revision_service import approve
    try:
        with get_document_lock(document_id):return approve(document_id,revision_id,confirmation.confirmed_dependencies if confirmation else [])
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/materials')
def revision_materials(document_id: str, revision_id: str, root_id: str | None = None):
    from backend.services.comparison_service import material_review
    try:
        with get_document_lock(document_id):return material_review(document_id,revision_id,root_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/sheets/{sheet_id}/comparison')
def revision_comparison(document_id: str, revision_id: str, sheet_id: str,
                        part_number: str | None = None, mode: str = 'overlay', part_code: str | None = None):
    from backend.services.comparison_service import comparison_preview
    try:
        with get_document_lock(document_id):content=comparison_preview(document_id,revision_id,sheet_id,part_number,mode,part_code)
        return Response(content,media_type='image/svg+xml',headers={'Cache-Control':'no-cache'})
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/items/{handle}/preview')
def revision_item_preview(document_id: str,revision_id: str,handle: str):
    from backend.services.revision_service import item_preview
    try:
        with get_document_lock(document_id):content=item_preview(document_id,revision_id,handle)
        return Response(content,media_type='image/svg+xml',headers={'Cache-Control':'no-cache'})
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/revisions/{revision_id}/export')
def export_revision(document_id: str,revision_id: str,scope: Literal['document','selection']='document'):
    from backend.services.revision_service import export_dwg
    try:
        from backend.services.export_jobs import prepare_aps
        prepare_aps(document_id,revision_id,scope,False)
        with get_document_lock(document_id):dwg=export_dwg(document_id,revision_id,require_approval=False,scope=scope)
        import re
        doc_st = service.read_status(document_id)
        raw_stem = Path(doc_st.get('filename') or 'drawing').stem
        clean_stem = re.sub(r'[^\w\-().+ ]+', '_', raw_stem)
        return FileResponse(dwg,filename=f'{clean_stem}_modified_{revision_id[:6]}.dwg',media_type='application/octet-stream')
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


class ExportRequest(BaseModel):
    format: Literal['dwg','dxf'] = 'dwg'
    scope: Literal['selection','document'] = 'document'
    preview: bool = True


@app.post('/documents/{document_id}/revisions/{revision_id}/exports', status_code=202)
def start_export_job(document_id: str, revision_id: str, body: ExportRequest):
    from backend.services import export_jobs
    try:return export_jobs.start(document_id,revision_id,**body.model_dump())
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/exports')
def list_export_jobs(document_id: str, revision_id: str):
    from backend.services import export_jobs
    try:return export_jobs.list_jobs(document_id,revision_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(404,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/exports/{job_id}')
def export_job_status(document_id: str, revision_id: str, job_id: str):
    from backend.services import export_jobs
    try:return export_jobs.status(document_id,revision_id,job_id)
    except (ValueError,FileNotFoundError) as error:raise HTTPException(404,str(error))


@app.get('/documents/{document_id}/revisions/{revision_id}/exports/{job_id}/download')
def download_export_job(document_id: str, revision_id: str, job_id: str):
    from backend.services import export_jobs
    try:
        path,name=export_jobs.download(document_id,revision_id,job_id)
        return FileResponse(path,filename=name,media_type='application/octet-stream',headers={'Cache-Control':'no-store'})
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/api/modified-dwgs')
def api_list_modified_dwgs(q: str | None = None, document_id: str | None = None):
    from backend.services.database_service import list_modified_dwgs
    items = list_modified_dwgs(query=q, document_id=document_id)
    return {'total': len(items), 'items': items}


@app.get('/api/modified-dwgs/{record_id}/download')
def api_download_modified_dwg_from_sql(record_id: int):
    """Tải trực tiếp file DWG bản sửa đã lưu từ trường dwg_blob trong cơ sở dữ liệu SQL."""
    from backend.services.database_service import connection
    from urllib.parse import quote
    with connection() as db:
        row = db.execute(
            "SELECT dwg_filename, dwg_blob, document_name, step_number FROM cad_modified_dwgs WHERE id = ?",
            (record_id,)
        ).fetchone()
        if not row or not row[1]:
            raise HTTPException(404, "Không tìm thấy nội dung file DWG trong cơ sở dữ liệu SQL.")
        filename = row[0]
        if not filename:
            from backend.services.database_service import format_revision_filename
            filename = format_revision_filename(row[2] or 'drawing', row[3] or 1)
        blob = bytes(row[1])
        encoded_fname = quote(filename)
        return Response(
            content=blob,
            media_type='application/octet-stream',
            headers={
                'Content-Disposition': f'attachment; filename="{encoded_fname}"; filename*=UTF-8\'\'{encoded_fname}',
                'Cache-Control': 'no-store'
            }
        )


@app.post('/api/modified-dwgs/sync')
def api_sync_modified_dwgs():
    from backend.services.database_service import sync_all_modified_dwgs
    from backend.services.drawing_storage_service import DrawingStorageManager
    count = sync_all_modified_dwgs()
    archive_res = DrawingStorageManager.consolidate_all()
    return {'synced': count, 'archive': archive_res, 'status': 'success'}


@app.get('/api/archive/status')
def api_archive_status():
    from backend.services.drawing_storage_service import get_archive_dir
    archive_dir = get_archive_dir()
    files = [f for f in archive_dir.rglob('*.*') if f.is_file()]
    total_size = sum(f.stat().st_size for f in files)
    return {
        'archive_dir': str(archive_dir.resolve()),
        'total_files': len(files),
        'total_mb': round(total_size / (1024 * 1024), 2),
    }


@app.post('/api/archive/open-folder')
def api_archive_open_folder(subfolder: str | None = None):
    from backend.services.drawing_storage_service import DrawingStorageManager
    return DrawingStorageManager.open_in_explorer(subfolder=subfolder)


@app.post('/api/archive/consolidate')
def api_archive_consolidate():
    from backend.services.drawing_storage_service import DrawingStorageManager
    return DrawingStorageManager.consolidate_all()


@app.get('/api/archive/download-zip')
def api_archive_download_zip():
    from backend.services.drawing_storage_service import DrawingStorageManager
    zip_path = DrawingStorageManager.create_zip()
    return FileResponse(zip_path, filename='BAN_VE_DA_SUA_TRON_GOI.zip', media_type='application/zip')


@app.get('/documents/{document_id}/original-download')
def direct_original_download(document_id: str):
    """Tải file DWG gốc (hoặc DXF gốc) ban đầu người dùng tải lên."""
    from backend.services import catalog_service as storage
    folder = storage.folder(document_id)
    doc_st = service.read_status(document_id)
    orig_filename = doc_st.get('filename') or 'original.dwg'
    dwg_path = folder / 'original.dwg'
    if dwg_path.exists():
        return FileResponse(dwg_path, filename=orig_filename, media_type='application/octet-stream', headers={'Cache-Control': 'no-store'})
    dxf_path = folder / 'original.dxf'
    if dxf_path.exists():
        stem = Path(orig_filename).stem
        return FileResponse(dxf_path, filename=f'{stem}.dxf', media_type='application/octet-stream', headers={'Cache-Control': 'no-store'})
    raise HTTPException(404, 'Không tìm thấy file gốc.')


@app.get('/documents/{document_id}/export-pdf')
def export_document_pdf(document_id: str, revision_id: Optional[str] = None):
    """Xuất bản vẽ 2D dạng Vector PDF độ nét cao phục vụ in ấn và thi công xưởng."""
    from backend.services.pdf_export_service import PDFExportService
    from backend.services import catalog_service as storage
    folder = storage.folder(document_id)
    doc_st = service.read_status(document_id)
    raw_stem = Path(doc_st.get('filename') or 'drawing').stem

    if revision_id:
        rev_dxf = folder / 'revisions' / revision_id / 'modified.dxf'
        if not rev_dxf.exists():
            rev_dxf = folder / 'revisions' / revision_id / 'dxf' / 'drawing.dxf'
        if not rev_dxf.exists():
            raise HTTPException(404, 'Không tìm thấy file CAD của bản sửa này.')
        out_pdf = folder / 'revisions' / revision_id / f'{raw_stem}_modified_{revision_id[:6]}.pdf'
        if not out_pdf.exists() or out_pdf.stat().st_size == 0:
            PDFExportService.export_dxf_to_pdf(rev_dxf, out_pdf)
        fname = f"{raw_stem}_modified_{revision_id[:6]}.pdf"
        return FileResponse(out_pdf, filename=fname, media_type='application/pdf', headers={'Cache-Control': 'no-store'})
    else:
        orig_dxf = folder / 'converted' / 'original.dxf'
        if not orig_dxf.exists():
            orig_dxf = folder / 'original.dxf'
        if not orig_dxf.exists():
            raise HTTPException(404, 'Không tìm thấy file CAD gốc để xuất PDF.')
        out_pdf = folder / f'{raw_stem}_original.pdf'
        if not out_pdf.exists() or out_pdf.stat().st_size == 0:
            PDFExportService.export_dxf_to_pdf(orig_dxf, out_pdf)
        fname = f"{raw_stem}_original.pdf"
        return FileResponse(out_pdf, filename=fname, media_type='application/pdf', headers={'Cache-Control': 'no-store'})


class ApprovedPdfRequest(BaseModel):
    revision_id: Optional[str] = None
    approver_name: str = 'Kỹ sư trưởng'
    approval_date: Optional[str] = None
    order_code: str = ''
    changed_only: bool = True
    sheet_ids: Optional[list[str]] = None


@app.post('/documents/{document_id}/export-approved-pdf')
def export_approved_workshop_pdf(document_id: str, body: ApprovedPdfRequest = Body(default_factory=ApprovedPdfRequest)):
    """Xuất bộ hồ sơ PDF khổ A3 đóng dấu duyệt tự động qua AutoCAD 2027 Core Console."""
    from backend.services.autocad_console_runner import publish_approved_pdf_job
    from backend.services.revision_service import export_dwg, read_revision, build_detailed_change_log
    from backend.services import catalog_service as storage
    folder = storage.folder(document_id)
    doc_st = service.read_status(document_id)
    raw_stem = Path(doc_st.get('filename') or document_id).stem
    sheet_data = get_sheets(document_id)
    all_sheets = [s for s in sheet_data.get('items', []) if s.get('bbox') and s.get('category') not in ('reference', 'blank_template')]

    if body.revision_id:
        rev_dir, _ = read_revision(document_id, body.revision_id)
        dwg_path = rev_dir / 'export' / 'modified.dwg'
        if not dwg_path.is_file():
            export_dwg(document_id, body.revision_id, require_approval=False)
        if body.sheet_ids:
            wanted = set(body.sheet_ids)
            target_sheets = [s for s in all_sheets if s.get('id') in wanted]
        elif body.changed_only:
            chg = build_detailed_change_log(document_id, revision_id=body.revision_id, limit=0)
            changed_sids = {g.get('sheet_id') for g in chg.get('grouped_by_sheet', []) if g.get('sheet_id')}
            target_sheets = [s for s in all_sheets if s.get('id') in changed_sids] or all_sheets
        else:
            target_sheets = all_sheets
        code_tag = body.order_code or f"{raw_stem}_{body.revision_id[:6]}"
        out_pdf = rev_dir / f"HO_SO_XUAT_XUONG_{code_tag}.pdf"
    else:
        dwg_path = folder / 'original.dwg'
        if not dwg_path.is_file():
            raise HTTPException(404, 'Không tìm thấy file DWG nguồn để đóng dấu xuất PDF.')
        target_sheets = [s for s in all_sheets if not body.sheet_ids or s.get('id') in set(body.sheet_ids)]
        code_tag = body.order_code or raw_stem
        out_pdf = folder / f"HO_SO_XUAT_XUONG_{code_tag}.pdf"

    ok, pdf_path, msg = publish_approved_pdf_job(
        source_dwg=dwg_path,
        sheets_to_plot=target_sheets,
        output_pdf_path=out_pdf,
        approver_name=body.approver_name,
        approval_date=body.approval_date,
        order_code=body.order_code or raw_stem,
    )
    if not ok or not pdf_path.is_file():
        raise HTTPException(500, msg)
    return FileResponse(pdf_path, filename=pdf_path.name, media_type='application/pdf', headers={'Cache-Control': 'no-store'})


@app.get('/tools/iso-fit')
def query_iso_fit(
    nominal_d: Optional[float] = None,
    fit_symbol: Optional[str] = None,
    diameter: Optional[float] = None,
    hole_fit: Optional[str] = None,
    shaft_fit: Optional[str] = None
):
    """Tra cứu dung sai lắp ghép tiêu chuẩn ISO 286 / TCVN 2244 (lỗ H7, H8... / trục g6, h6, js6, p6...)."""
    from backend.services.tolerance_fit_service import calculate_iso_fit
    d = diameter if diameter is not None else nominal_d
    if d is None or d <= 0:
        raise HTTPException(400, "Đường kính danh nghĩa (nominal_d hoặc diameter) phải là số dương.")

    try:
        # Case A: Pair fit evaluation (Hole + Shaft)
        if hole_fit and shaft_fit:
            h_upper, h_lower, h_text = calculate_iso_fit(d, hole_fit)
            s_upper, s_lower, s_text = calculate_iso_fit(d, shaft_fit)
            
            s_max = round(h_upper - s_lower, 4)
            s_min = round(h_lower - s_upper, 4)
            
            if s_min >= 0:
                fit_type = "clearance"
                desc = "Lắp lỏng (Clearance fit)"
            elif s_max <= 0:
                fit_type = "interference"
                desc = "Lắp chặt / Độ dôi (Interference fit)"
            else:
                fit_type = "transition"
                desc = "Lắp trung gian (Transition fit)"

            return {
                "nominal_diameter_mm": d,
                "diameter": d,
                "hole_class": hole_fit,
                "shaft_class": shaft_fit,
                "fit_type": fit_type,
                "description": desc,
                "hole": {
                    "upper_deviation_mm": h_upper,
                    "lower_deviation_mm": h_lower,
                    "tolerance_band_mm": round(h_upper - h_lower, 4),
                    "formatted_text": h_text
                },
                "shaft": {
                    "upper_deviation_mm": s_upper,
                    "lower_deviation_mm": s_lower,
                    "tolerance_band_mm": round(s_upper - s_lower, 4),
                    "formatted_text": s_text
                },
                "max_clearance_mm": s_max,
                "min_clearance_mm": s_min,
                "standard": "ISO 286-1 / TCVN 2244-1999"
            }

        # Case B: Single fit symbol evaluation
        symbol = fit_symbol or hole_fit or shaft_fit
        if not symbol:
            raise HTTPException(400, "Cần cung cấp fit_symbol hoặc cặp hole_fit & shaft_fit.")

        upper, lower, text = calculate_iso_fit(d, symbol)
        fit_type = "Lỗ (Hole)" if symbol[0].isupper() else "Trục (Shaft)"
        return {
            "nominal_diameter_mm": d,
            "diameter": d,
            "fit_symbol": symbol,
            "upper_deviation_mm": upper,
            "lower_deviation_mm": lower,
            "tolerance_band_mm": round(upper - lower, 4),
            "formatted_text": text,
            "entity_type": fit_type,
            "standard": "ISO 286-1 / TCVN 2244-1999"
        }
    except Exception as e:
        raise HTTPException(400, f"Lỗi tra cứu dung sai: {e}")


@app.post('/documents/vectorize-scan')
async def vectorize_scan_upload(file: UploadFile = File(...)):
    """Chuyển đổi bản vẽ scan (ảnh chụp/PDF/bản vẽ tay) thành file bản vẽ CAD DXF chuẩn."""
    from backend.services.raster_cad_service import convert_scanned_file_to_dxf
    import shutil
    import tempfile
    import uuid

    suffix = Path(file.filename).suffix.lower()
    if suffix not in ('.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff', '.pdf'):
        raise HTTPException(400, f"Định dạng file không hỗ trợ. Chấp nhận: PNG, JPG, BMP, TIFF, PDF.")

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp_in:
        shutil.copyfileobj(file.file, tmp_in)
        tmp_in_path = Path(tmp_in.name)

    doc_id = f"scan_{Path(file.filename).stem}_{uuid.uuid4().hex[:6]}"
    dest_dir = Path("storage/documents") / doc_id / "converted"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_dxf = dest_dir / "original.dxf"

    try:
        with open(tmp_in_path, 'rb') as f_stream:
            res = convert_scanned_file_to_dxf(file.filename, f_stream, dest_dxf)
        tmp_in_path.unlink(missing_ok=True)
        if not res.get("success"):
            raise ValueError(res.get("error", "Không thể giải mã hoặc vector hóa hình ảnh scan."))
        return {
            "status": "success",
            "document_id": doc_id,
            "filename": file.filename,
            "vectorization": res,
            "message": f"Đã vector hóa thành công bản vẽ scan thành DXF: {res.get('lines_count', 0) + res.get('circles_count', 0)} thực thể."
        }
    except Exception as e:
        tmp_in_path.unlink(missing_ok=True)
        raise HTTPException(400, f"Lỗi vector hóa bản vẽ scan: {e}")


@app.get('/documents/{document_id}/revisions/{revision_id}/dwg-download')
def direct_dwg_download(document_id: str, revision_id: str):
    """Tải file DWG đã sửa. Ưu tiên export job pipeline đã xác thực hash,
    fallback sang SQL blob (kiểm tra hash), cuối cùng mới chạy export mới."""
    from backend.services import catalog_service as storage
    from backend.services.revision_service import read_revision, safe_id
    from cad.edit_engine import digest
    import re

    try:
        folder = storage.folder(document_id)
        r_dir = folder / 'revisions' / safe_id(revision_id)
        if not r_dir.is_dir():
            raise HTTPException(404, 'Bản sửa không tồn tại.')

        # Đọc revision.json để lấy output_hash và dwg_validation
        try:
            _, rev_data = read_revision(document_id, revision_id)
        except Exception:
            rev_data = {}
        expected_output_hash = (rev_data.get('validation') or {}).get('output_hash')
        dwg_validation = rev_data.get('dwg_validation') or {}
        expected_dwg_hash = dwg_validation.get('dwg_hash')

        doc_st = storage.read_status(document_id)
        from backend.services.database_service import format_revision_filename
        history = rev_data.get('history_chain', [])
        step_num = len(history) or 1
        sql_fname = None
        try:
            from backend.services.database_service import connection
            with connection() as db:
                s_row = db.execute(
                    "SELECT dwg_filename, step_number FROM cad_modified_dwgs WHERE document_id = ? AND revision_id = ?",
                    (document_id, revision_id)
                ).fetchone()
                if s_row:
                    sql_fname = s_row[0]
                    if s_row[1]:
                        step_num = s_row[1]
        except Exception:
            pass
        fname = sql_fname or format_revision_filename(doc_st.get('filename') or 'drawing', step_num)

        # 1. Ưu tiên export job đã xác thực (download-jobs/*.json status=ready)
        try:
            from backend.services import export_jobs
            jobs_list = export_jobs.list_jobs(document_id, revision_id)
            for job in jobs_list.get('items', []):
                if job.get('status') == 'ready' and job.get('format') == 'dwg' and job.get('scope') == 'document':
                    try:
                        path, job_fname = export_jobs.download(document_id, revision_id, job['id'])
                        return FileResponse(path, filename=fname, media_type='application/octet-stream', headers={'Cache-Control': 'no-store'})
                    except (ValueError, FileNotFoundError):
                        continue
        except Exception:
            pass

        # 2. Kiểm tra file trong export/ folder — chỉ dùng nếu hash khớp revision hiện tại
        dwg_cand = None
        export_dir = r_dir / 'export'
        if export_dir.is_dir() and expected_dwg_hash and expected_output_hash:
            for cand in export_dir.glob('*.dwg'):
                if cand.is_file() and cand.stat().st_size >= 6:
                    try:
                        if digest(cand) == expected_dwg_hash:
                            dwg_cand = cand
                            break
                    except Exception:
                        pass

        # 3. SQL blob — chỉ dùng nếu hash khớp revision hiện tại (cột sha256 trong DB)
        if not dwg_cand:
            try:
                from backend.services.database_service import connection
                from urllib.parse import quote
                with connection() as db:
                    row = db.execute(
                        "SELECT dwg_blob, dwg_filename, sha256 FROM cad_modified_dwgs WHERE document_id = ? AND revision_id = ?",
                        (document_id, revision_id)
                    ).fetchone()
                    if row and row[0]:
                        blob = bytes(row[0])
                        sql_sha256 = row[2]
                        # Chỉ dùng blob nếu hash khớp hoặc chưa có hash để so sánh
                        if not expected_dwg_hash or not sql_sha256 or sql_sha256 == expected_dwg_hash:
                            out_fname = row[1] or fname
                            encoded_out_fname = quote(out_fname)
                            return Response(
                                content=blob,
                                media_type='application/octet-stream',
                                headers={
                                    'Content-Disposition': f'attachment; filename="{encoded_out_fname}"; filename*=UTF-8\'\'{encoded_out_fname}',
                                    'Cache-Control': 'no-store'
                                }
                            )
            except Exception:
                pass

        # 4. File đã có trong export/ folder nhưng không có hash để kiểm tra → export lại để an toàn
        if not dwg_cand:
            # Chạy export mới để đảm bảo file khớp revision hiện tại
            from backend.services.revision_service import export_dwg
            with CAD_LOCK:
                dwg_cand = export_dwg(document_id, revision_id, require_approval=False, scope='document')

        return FileResponse(dwg_cand, filename=fname, media_type='application/octet-stream', headers={'Cache-Control': 'no-store'})

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(422, f"Không thể tải file DWG: {e}")


@app.delete('/documents/{document_id}/revisions/{revision_id}')
def delete_revision_endpoint(document_id: str, revision_id: str):
    from backend.services.database_service import delete_modified_dwg
    try:
        delete_modified_dwg(document_id, revision_id)
        return {'status': 'deleted', 'revision_id': revision_id}
    except Exception as e:
        raise HTTPException(422, str(e))


class SaveToSqlPayload(BaseModel):
    author_name: Optional[str] = None
    author_role: Optional[str] = None
    author_username: Optional[str] = None
    notes: Optional[str] = None


@app.post('/documents/{document_id}/revisions/{revision_id}/save-to-sql')
def save_revision_to_sql_endpoint(document_id: str, revision_id: str, body: Optional[SaveToSqlPayload] = None, request: Request = None):
    from backend.services.database_service import save_revision_to_sql, resolve_author, is_placeholder_author
    client_ip = request.client.host if (request and hasattr(request, 'client') and request.client) else None
    raw_name = (body.author_name.strip() if (body and body.author_name) else '')
    raw_role = (body.author_role.strip() if (body and body.author_role) else '')
    raw_username = body.author_username if body else None
    b_name, b_username, b_role = resolve_author(raw_name, raw_username, raw_role)
    b_role = b_role or 'Kỹ sư thiết kế'
    b_notes = body.notes if body else None

    # Strict check: Author name is mandatory
    if is_placeholder_author(b_name):
        raise HTTPException(400, "Bắt buộc phải điền họ và tên người thực hiện (Kỹ sư) để lưu bản vẽ vào SQL nhằm quản lý và lưu vết lịch sử người can thiệp vào bản vẽ.")

    try:
        with get_document_lock(document_id):
            res = save_revision_to_sql(
                document_id,
                revision_id,
                author_name=b_name,
                author_role=b_role,
                author_username=b_username,
                author_ip=client_ip,
                notes=b_notes
            )
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(422, f"Không thể lưu bản vẽ vào SQL: {e}")


@app.delete('/documents/{document_id}')
def delete_document_endpoint(document_id: str):
    from backend.services.database_service import delete_document
    try:
        delete_document(document_id)
        return {'status': 'deleted', 'document_id': document_id}
    except Exception as e:
        raise HTTPException(422, str(e))


@app.post('/documents/{document_id}/revisions/{revision_id}/export-preview')
def export_revision_preview(document_id: str,revision_id: str,scope: Literal['document','selection']='document'):
    from backend.services.revision_service import export_dwg
    try:
        from backend.services.export_jobs import prepare_aps
        prepare_aps(document_id,revision_id,scope,True)
        with CAD_LOCK:dwg=export_dwg(document_id,revision_id,require_approval=False,scope=scope)
        import re
        doc_st = service.read_status(document_id)
        raw_stem = Path(doc_st.get('filename') or 'drawing').stem
        clean_stem = re.sub(r'[^\w\-().+ ]+', '_', raw_stem)
        return FileResponse(dwg,filename=f'PREVIEW_{clean_stem}_modified_{revision_id[:6]}.dwg',media_type='application/octet-stream')
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/selection')
def select(document_id: str, selection: Selection):
    data = get_catalog(document_id)
    data['items'] = data['items'] + get_sheets(document_id)['items']
    valid = {i['id'] for i in data['items']}
    if not set(selection.ids) <= valid:
        raise HTTPException(400, 'Có đối tượng không thuộc document')
    selected = list(dict.fromkeys(selection.ids))
    service.write_json(service.folder(document_id) / 'selection.json', {'ids': selected})
    return {'ids': selected, 'items': [i for i in data['items'] if i['id'] in selected]}


@app.get('/documents/{document_id}/sheets')
def get_sheets(document_id: str):
    get_catalog(document_id)
    path = service.folder(document_id)
    cache = path / 'sheets-v3.json'
    import json
    from cad.sheets import SHEET_VERSION
    from cad.edit_engine import digest
    source=path / service.read_status(document_id)['dxf']
    fingerprint=digest(source)
    cached=json.loads(cache.read_text(encoding='utf-8')) if cache.exists() else {}
    if cached.get('version') != SHEET_VERSION or cached.get('source_hash') != fingerprint:
        try:
            with CAD_LOCK:
                items = discover_sheets(source)
                if cached.get('items') and cached.get('version') is None and source.stat().st_mtime_ns<=cache.stat().st_mtime_ns:
                    from cad.sheets import preserve_legacy_sheets
                    items=preserve_legacy_sheets(cached['items'],items)
            service.write_json(cache, {'items': items,'version':SHEET_VERSION,'source_hash':fingerprint})
        except Exception as error:
            raise HTTPException(422, 'Không nhận diện được khung: ' + str(error))
    result=json.loads(cache.read_text(encoding='utf-8'))
    ex_file=path/'exclusions-v1.json'
    ex_data={}
    try:
        from backend.services.exclusion_service import exclusions as read_exclusions
        cat_data=get_catalog(document_id)
        ex_data=read_exclusions(document_id,cat_data.get('items',[]))
    except Exception:
        ex_data=json.loads(ex_file.read_text(encoding='utf8')) if ex_file.exists() else {}
    regions=ex_data.get('regions',[])
    ex_ids=set(ex_data.get('ids',[]))
    if regions or ex_ids:
        result['items']=[s for s in result['items'] if s['id'] not in ex_ids and not (s.get('bbox') and discarded(s['bbox'],s.get('layout','Model'),regions))]
    status = service.read_status(document_id)
    result['items'] = service.sort_sheets_hierarchically(result['items'], status.get('filename', ''))
    return result


@app.get('/documents/{document_id}/sheets/{handle}/preview')
def sheet_preview(document_id: str, handle: str):
    sheet_data = get_sheets(document_id)
    sheet = next((i for i in sheet_data.get('items', []) if i['id'] == handle), None)
    if sheet is None:
        raw_cache = service.folder(document_id) / 'sheets-v3.json'
        if raw_cache.exists():
            import json
            try:
                raw_items = json.loads(raw_cache.read_text(encoding='utf-8')).get('items', [])
                sheet = next((i for i in raw_items if i['id'] == handle), None)
            except Exception:
                pass
    if sheet is None:
        from backend.services.part_graph_service import document_graph
        sheet = next((s for s in document_graph(document_id).get('linked_details', []) if s['id'] == handle), None)
    if sheet is None:
        raise HTTPException(404, 'Khung không tồn tại')
    path = service.folder(document_id)
    source = path / service.read_status(document_id)['dxf']
    from cad.renderer_patch import render_cache_key, cached_svg
    cache = path / ('sheet-render-' + render_cache_key(source, sheet) + '.svg')
    if cache.exists() and cache.stat().st_size > 50:
        try:
            content = cache.read_text(encoding='utf-8')
            return Response(content, media_type='image/svg+xml', headers={'Cache-Control': 'no-cache'})
        except Exception:
            pass
    try:
        from cad.sheets import render_sheet
        with CAD_LOCK:
            content = cached_svg(cache, lambda: render_sheet(source, sheet))
        return Response(content, media_type='image/svg+xml', headers={'Cache-Control': 'no-cache'})
    except Exception as error:
        raise HTTPException(422, 'Không render được khung: ' + str(error))


@app.get('/documents/{document_id}/selection')
def get_selection(document_id: str):
    get_catalog(document_id)
    path = service.folder(document_id) / 'selection.json'
    import json
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {'ids': []}


@app.get('/documents/{document_id}/items/{handle}/preview')
def get_preview(document_id: str, handle: str):
    path = service.folder(document_id)
    status = service.read_status(document_id)
    if status.get('status') != 'ready':
        raise HTTPException(400, 'Tài liệu chưa sẵn sàng')
    source = path / status['dxf']
    from cad.renderer_patch import render_cache_key, cached_svg
    cache = path / ('block-render-' + render_cache_key(source, dict(id=handle)) + '.svg')
    if cache.exists() and cache.stat().st_size > 50:
        try:
            content = cache.read_text(encoding='utf-8')
            return Response(content, media_type='image/svg+xml', headers={'Cache-Control': 'no-cache'})
        except Exception:
            pass
    try:
        with CAD_LOCK:
            content = cached_svg(cache, lambda: preview(source, handle))
        return Response(content, media_type='image/svg+xml', headers={'Cache-Control': 'no-cache'})
    except Exception as error:
        raise HTTPException(422, 'Không render được đối tượng: ' + str(error))


@app.post('/documents/{document_id}/revisions/{revision_id}/export-dxf')
def export_revision_dxf(document_id: str,revision_id: str,scope: Literal['document','selection']='document'):
    from backend.services.revision_service import export_dxf
    try:
        with get_document_lock(document_id):output=export_dxf(document_id,revision_id,scope=scope)
        return FileResponse(output,filename='drawing-backup-'+revision_id[:8]+'.dxf')
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.post('/documents/{document_id}/revisions/{revision_id}/export-preview-dxf')
def export_revision_preview_dxf(document_id: str,revision_id: str,scope: Literal['document','selection']='document'):
    from backend.services.revision_service import export_dxf
    try:
        with get_document_lock(document_id):output=export_dxf(document_id,revision_id,require_approval=False,scope=scope)
        return FileResponse(output,filename='PREVIEW-backup-'+revision_id[:8]+'.dxf')
    except (ValueError,FileNotFoundError) as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/part-graph')
def get_part_graph(document_id: str):
    from backend.services.part_graph_service import document_graph
    try:
        get_catalog(document_id);get_sheets(document_id)
        return document_graph(document_id)
    except FileNotFoundError:raise HTTPException(404,'Document không tồn tại')
    except ValueError as error:raise HTTPException(422,str(error))


@app.get('/documents/{document_id}/row-groups')
def get_row_groups(document_id: str):
    graph=get_part_graph(document_id)
    return dict(document_id=document_id,source_hash=graph['source_hash'],drawing_rows=graph.get('drawing_rows',{}))


@app.get('/documents/{document_id}/block-assembly')
def get_block_assembly_endpoint(document_id: str):
    from backend.services.block_assembly_service import get_block_assembly
    try:
        get_catalog(document_id);get_sheets(document_id)
        return get_block_assembly(document_id)
    except FileNotFoundError:raise HTTPException(404,'Document không tồn tại')
    except ValueError as error:raise HTTPException(422,str(error))


class ProjectAnalyzeRequest(BaseModel):
    document_ids: list[str] | None = None
    request: str


class ProjectPlanRequest(BaseModel):
    document_ids: list[str] | None = None
    request: str
    author_name: Optional[str] = None
    author_role: Optional[str] = None


class ProjectApplyRequest(BaseModel):
    project_plan_id: str
    author_name: Optional[str] = None
    author_role: Optional[str] = None


@app.get('/project/documents')
def get_project_documents():
    from backend.services import multi_document_service
    return {'items': multi_document_service.list_project_documents()}


@app.post('/project/analyze')
def analyze_project_endpoint(body: ProjectAnalyzeRequest):
    from backend.services import multi_document_service
    if not body.request.strip():
        raise HTTPException(400, 'Yêu cầu không được để trống.')
    return multi_document_service.analyze_project(body.document_ids, body.request.strip())


@app.post('/project/plan')
def plan_project_endpoint(body: ProjectPlanRequest):
    from backend.services import multi_document_service
    if not body.request.strip():
        raise HTTPException(400, 'Yêu cầu không được để trống.')
    return multi_document_service.plan_project_changes(
        body.document_ids or [],
        body.request.strip(),
        author_name=body.author_name,
        author_role=body.author_role,
    )


@app.post('/project/apply')
def apply_project_endpoint(body: ProjectApplyRequest):
    from backend.services import multi_document_service
    try:
        return multi_document_service.apply_project_changes(
            body.project_plan_id,
            author_name=body.author_name,
            author_role=body.author_role,
        )
    except Exception as e:
        raise HTTPException(422, str(e))


@app.get('/project/download-archive/{batch_id}')
def download_project_archive(batch_id: str):
    from backend.services import multi_document_service
    try:
        archive_path = multi_document_service.get_project_archive_path(batch_id)
        return FileResponse(archive_path, filename=archive_path.name, media_type='application/zip')
    except Exception as e:
        raise HTTPException(404, str(e))


class BatchFolderIngestRequest(BaseModel):
    folder_path: str


class BatchSampleStartRequest(BaseModel):
    document_ids: list[str] | None = None
    request: str
    sample_count: int = 3
    use_vlm_self_check: bool = False


class BatchApproveRequest(BaseModel):
    use_vlm_self_check: bool | None = None


@app.post('/batch/ingest-folder')
def batch_ingest_folder(body: BatchFolderIngestRequest):
    from backend.services import batch_multimodal_pipeline
    try:
        return batch_multimodal_pipeline.normalize_dwg_folder(body.folder_path)
    except Exception as e:
        raise HTTPException(422, str(e))


@app.get('/batch/catalog')
def batch_catalog(request: str = ''):
    from backend.services import batch_multimodal_pipeline
    return batch_multimodal_pipeline.index_and_classify_documents(request_text=request)


@app.post('/batch/start-sample')
def batch_start_sample(body: BatchSampleStartRequest):
    from backend.services import batch_multimodal_pipeline
    if not body.request.strip():
        raise HTTPException(400, 'Yêu cầu chỉnh sửa không được để trống.')
    try:
        return batch_multimodal_pipeline.start_sample_diff_batch(
            document_ids=body.document_ids or [],
            request_text=body.request.strip(),
            sample_count=body.sample_count,
            use_vlm_self_check=body.use_vlm_self_check,
        )
    except Exception as e:
        raise HTTPException(422, str(e))


@app.get('/batch/jobs/{batch_id}')
def batch_job_status(batch_id: str):
    from backend.services import batch_multimodal_pipeline
    try:
        return batch_multimodal_pipeline.read_batch_job(batch_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get('/batch/jobs/{batch_id}/diff/{document_id}/{side}')
def batch_diff_image(batch_id: str, document_id: str, side: Literal['before', 'after']):
    from backend.services import batch_multimodal_pipeline
    try:
        img_path = batch_multimodal_pipeline.get_batch_diff_image_path(batch_id, document_id, side)
        return FileResponse(img_path, media_type='image/png', headers={'Cache-Control': 'no-cache'})
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post('/batch/jobs/{batch_id}/approve-remaining')
def batch_approve_remaining(batch_id: str, body: BatchApproveRequest | None = None):
    from backend.services import batch_multimodal_pipeline
    try:
        return batch_multimodal_pipeline.approve_and_execute_remaining_batch(
            batch_id,
            use_vlm_self_check=body.use_vlm_self_check if body else None,
        )
    except Exception as e:
        raise HTTPException(422, str(e))


@app.get('/batch/jobs/{batch_id}/download-zip')
def batch_download_zip(batch_id: str):
    from backend.services import batch_multimodal_pipeline
    try:
        z_path = batch_multimodal_pipeline.get_batch_zip_path(batch_id)
        return FileResponse(z_path, filename=z_path.name, media_type='application/zip')
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get('/project-ui.js', include_in_schema=False)
def project_ui_script():
    return FileResponse(Path(__file__).resolve().parents[1] / 'frontend' / 'project-ui.js', media_type='application/javascript')


@app.get('/cad/capabilities')
def cad_capabilities():
    from cad.converter import dwg_enabled
    from backend.services.solid_validation_service import runtime
    import os
    from backend.services.aps_client import status as aps_status
    cloud=aps_status();export_backend=os.getenv('CAD_DWG_BACKEND','oda')
    from backend.services.autocad_host import status as local_status
    local=local_status() if 'autocad' in (export_backend,cloud['read_backend']) else {'configured':False}
    export_ready=cloud['configured'] if export_backend=='aps' else local['configured'] if export_backend=='autocad' else dwg_enabled()
    cloud_enabled=export_backend=='aps' or cloud['read_backend']=='aps'
    return {'dwg_export':export_ready,'dxf_export':True,'local_only':not cloud_enabled,
            'dwg_import':cloud['configured'] if cloud['read_backend']=='aps' else local['configured'] if cloud['read_backend']=='autocad' else dwg_enabled(),
            'read_backend':cloud['read_backend'],'export_backend':export_backend,
            'compound_requests':{'policy':'atomic_all_clauses','saved_plan_recheck':True,
                                 'unsupported_clause':'blocks complete backup; never executes only the first clause'},
            'graphic_schedules':{'readable_columns':[4,5,6],'identity_policy':'no part code synthesized from description or row number'},
            'solid_kernel':{'engine':'FreeCAD/OpenCASCADE','installed':runtime() is not None,'scope':'measured planar profiles with holes, verified part solids and centered section fits; not full assembly reconstruction','planar_checks':['closed valid face','strictly internal nonoverlapping holes','source DIM scale in physical mm'],'policy_version':2},
            'edit_support':['rectangular and notched straight profiles','source-measured LINE/ARC contours and bulged polylines','clamped source NURBS and planar ellipse end curves','identical source definition views including anonymous blocks','circular holes','linear/aligned/radial dimensions','source-bound rounded plate fits','explicit coordinate constraints','measured linear equations','verified BOM template','checked rectangular tube wall'],
            'legacy_polyline':{'supported':'classic 2D POLYLINE with fixed VERTEX/SEQEND sequence; straight/bulged profiles and table grids','preserves':['entity type','vertex handles','widths/bulges','flags','vertex metadata'],'unsupported':['curve-fit/spline-fit','mesh/3D','unhandled native reactors/extensions']},
            'nested_blocks':{'ownership_and_bom_depth_limit':128,'cycle_policy':'explicit error; never silently truncate'},
            'native_contacts':{'scope':'source-owned straight closed profiles, including notches; actual axis-aligned end-face overlap required',
                               'multiple_drivers':'all source anchors must admit one consistent solution',
                               'checks':['actual boundary contact','polygon intersection','source vertex-bound assembly DIM'],
                               'unsupported':['hidden 3D contacts','uncoded or ambiguous ownership','general curve contacts']},
            'insert_motion':{'attributes':'native ATTRIB insertion/alignment points translated in parent WCS/attribute OCS',
                             'definition':'unchanged; no dynamic parameter editing or opaque association reevaluation',
                             'unsupported':['instance/attribute reactors or extension dictionaries','embedded MTEXT attributes']},
            'curved_profiles':{'curves':'native ARC, LWPOLYLINE/POLYLINE bulges, clamped positive-weight SPLINE degree 1-8 and planar ELLIPSE retained',
                               'spline_proof':'clamped quadratic Bezier spans with positive weights; homogeneous circle identity and rigid control-point motion',
                               'nurbs_proof':'exact knot insertion and rational Bezier convex hull locators bounded to 1e-6 drawing units; exact source/modified OCC face checks required',
                               'nurbs_limits':{'max_degree':8,'max_poles':257,'min_normalized_weight':1e-12,'periodic_or_fit_point_only':False},
                               'wall_thickness':'source-owned closed two-arc/six-line section; outer datum fixed; analytic inner boundary and real DIM updates',
                               'wall_planner':'single-part thickness command with confirmed outer datum; exact source closure and BOM required',
                               'forming_gate':'developed blank and bend allowance still require independent manufacturing evidence',
                               'resize':'rigid source end curves and straight bridges parallel to source DIM',
                               'view_sync':'same verified part, complete one-to-one local definition and bound DIM endpoints',
                               'unsupported':['nonrigid general spline/ellipse deformation','periodic/fit-point-only splines','tilted ellipse planes','inferred perspective projection','unproven assembly contacts','bend allowance without source rules']},
            'packaging':{'scope':'exact product code and packaging purpose; carton, foam, corner protectors and pallet',
                         'automatic':'source-measured native planar rectangular carton/product and foam pad fits',
                         'preserves':['individual source clearances','foam thickness/material','unmodified pallet dimensions'],
                         'unmapped':'incomplete packaging blocks final backup approval'},
            'message':('DWG dùng Autodesk APS; file được gửi lên cloud khi đọc/xuất.' if cloud['configured'] else cloud['message']) if cloud_enabled else local.get('message','AutoCAD xử lý DWG trên máy.') if 'autocad' in (export_backend,cloud['read_backend']) else ('DWG được chuyển đổi và kiểm tra lại trên máy.' if dwg_enabled() else 'Chưa bật bộ chuyển đổi DWG nội bộ; có thể xuất DXF.')}



def _resolve_doc_dxf_path(document_id: str) -> Path:
    doc_folder = service.folder(document_id)
    try:
        st = service.read_status(document_id)
        rel_dxf = st.get('dxf')
        if rel_dxf and (doc_folder / rel_dxf).is_file():
            return doc_folder / rel_dxf
    except Exception:
        pass
    for rel in ('converted/original.dxf', 'original.dxf'):
        if (doc_folder / rel).is_file():
            return doc_folder / rel
    raise HTTPException(404, "Không tìm thấy file DXF đã chuyển đổi của tài liệu")


@app.get('/documents/{document_id}/dynamic-blocks')
def get_dynamic_blocks(document_id: str):
    """Inspect and retrieve all dynamic blocks and their Action Parameters in the document."""
    dxf_path = _resolve_doc_dxf_path(document_id)
    from backend.services.dynamic_block_service import DynamicBlockManager
    blocks = DynamicBlockManager.inspect_file(dxf_path)
    return {
        "document_id": document_id,
        "dynamic_blocks": [b.model_dump() for b in blocks],
        "count": len(blocks)
    }


@app.post('/documents/{document_id}/dynamic-blocks/actions')
def apply_dynamic_block_action(document_id: str, payload: dict = Body(...)):
    """Apply an action parameter (linear stretch, flip, visibility) to a dynamic block."""
    doc_folder = service.folder(document_id)
    dxf_path = _resolve_doc_dxf_path(document_id)
    from backend.services.dynamic_block_service import DynamicBlockManager
    insert_handle = payload.get('insert_handle', '')
    param_type = payload.get('param_type', 'linear')
    new_value = payload.get('new_value')
    out_path = doc_folder / f"dynamic_rev_{insert_handle}.dxf"
    try:
        res = DynamicBlockManager.apply_action(dxf_path, out_path, insert_handle, param_type, new_value)
        return res
    except Exception as e:
        raise HTTPException(400, str(e))


@app.get('/documents/{document_id}/sheet-metal/presets')
def get_sheet_metal_presets(document_id: str):
    """Retrieve material K-factor presets for CNC press brake calculations."""
    from backend.services.sheet_metal_service import MATERIAL_PRESETS
    return {
        "presets": MATERIAL_PRESETS
    }


@app.post('/documents/{document_id}/sheet-metal/calculate')
def calculate_sheet_metal(document_id: str, payload: dict = Body(...)):
    """Calculate Bend Allowance (BA), Bend Deduction (BD) and Flat Pattern Length."""
    from backend.services.sheet_metal_service import SheetMetalEngine
    try:
        thickness = float(payload.get('thickness', 2.0))
        flanges = [float(f) for f in payload.get('flanges', [100.0, 100.0])]
        inner_radius = float(payload.get('inner_radius', 0.0)) or None
        bend_angle = float(payload.get('bend_angle', 90.0))
        material = str(payload.get('material', 'SPCC'))
        k_factor = float(payload['k_factor']) if 'k_factor' in payload and payload['k_factor'] is not None else None
        res = SheetMetalEngine.calculate_bend(thickness, flanges, inner_radius, bend_angle, material, k_factor)
        return res.model_dump()
    except Exception as e:
        raise HTTPException(400, str(e))


import json
import uuid
import hashlib


def _apply_custom_plan(document_id: str, operations: list, edits: list, summary: str, target_part: str, request_text: str, author_name: str = None, author_role: str = None):
    from backend.services.change_service import DrawingChangePlan, context_for
    from backend.services.revision_service import apply_plan
    
    folder_path = service.folder(document_id)
    source = folder_path / service.read_status(document_id)['dxf']
    targets = []
    sheet_cache = folder_path / 'sheets-v3.json'
    if sheet_cache.exists():
        try:
            targets = json.loads(sheet_cache.read_text(encoding='utf-8')).get('items', [])
        except Exception:
            pass
    if not targets:
        targets = [dict(id='layout_Model', kind='sheet', layout='Model', name='Toàn bộ Model Space', bbox=[0.0, 0.0, 100000.0, 100000.0])]
    
    plan_id = uuid.uuid4().hex
    c_plan = DrawingChangePlan(
        summary=summary,
        target_part=target_part,
        edits=edits or [],
        dependencies=[],
        questions=[],
        warnings=[],
        operations=operations
    )
    from backend.services import database_service as database
    eff_name, eff_uname, eff_role = database.resolve_author(author_name, None, author_role)
    author_name = eff_name or author_name
    author_role = eff_role or author_role
    plan_dict = {
        'id': plan_id,
        'document_id': document_id,
        'status': 'proposal_only',
        'request': request_text,
        'target_ids': [t['id'] for t in targets],
        'targets': targets,
        'root_target_ids': [t['id'] for t in targets],
        'root_bom_refs': [],
        'scope_links': {},
        'review_only_ids': [],
        'provider': 'local',
        'model': 'local',
        'planner': 'advanced_cad_toolkit',
        'impact_graph': {},
        'document_reading': {},
        'reading_profile': {},
        'interpreted_intent': None,
        'request_review': None,
        'size_interpretation': [],
        'clarifications': [],
        'request_interpretation': None,
        'dimension_choices': [],
        'source_hash': hashlib.sha256(source.read_bytes()).hexdigest(),
        'plan': c_plan.model_dump(),
        'execution_available': True,
        'message': summary,
        'author_name': author_name or 'Kỹ sư CAD Studio',
        'author_role': author_role or 'Kỹ sư thiết kế'
    }
    (folder_path / 'change-plans').mkdir(exist_ok=True)
    (folder_path / 'change-plans' / f'{plan_id}.json').write_text(json.dumps(plan_dict, ensure_ascii=False), encoding='utf-8')
    token = CURRENT_DOCUMENT_ID.set(document_id)
    try:
        with CAD_LOCK:
            rev = apply_plan(document_id, plan_id, preview_only=False, author_name=author_name or 'Kỹ sư CAD Studio', author_role=author_role or 'Kỹ sư thiết kế')
        return rev
    finally:
        CURRENT_DOCUMENT_ID.reset(token)


@app.post('/documents/{document_id}/auto-layout/analyze')
def analyze_auto_layout(document_id: str, payload: dict = Body({})):
    """Analyze sheet layout for collisions with Title Blocks, BOM tables, or Sheet Borders."""
    from backend.services.auto_layout_service import AutoLayoutEngine
    from backend.services.change_service import context_for
    sheet_id = payload.get('sheet_id')
    folder_path = service.folder(document_id)
    source = folder_path / service.read_status(document_id)['dxf']
    targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
    ctx = context_for(source, targets)
    res = AutoLayoutEngine.analyze_sheet_layout(ctx, [], sheet_id=sheet_id)
    return res


@app.post('/documents/{document_id}/auto-layout/apply')
def apply_auto_layout(document_id: str, payload: dict = Body({})):
    """Automatically resolve drawing layout collisions and reposition notes/annotations."""
    from backend.services.auto_layout_service import AutoLayoutEngine
    from backend.services.change_service import context_for
    sheet_id = payload.get('sheet_id')
    folder_path = service.folder(document_id)
    source = folder_path / service.read_status(document_id)['dxf']
    targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
    ctx = context_for(source, targets)
    ops, eds, rep = AutoLayoutEngine.plan_auto_layout(ctx, [], sheet_id=sheet_id)
    if not ops:
        return {'status': 'optimal', 'message': 'Bố cục bản vẽ hoàn toàn tối ưu, không có va chạm hay đè nét.'}
    rev = _apply_custom_plan(document_id, ops, eds, rep.get('summary', 'Tự động tái bố cục bản vẽ'), 'AUTO_LAYOUT', 'Tái bố cục chống va chạm bản vẽ', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'report': rep}


@app.post('/documents/{document_id}/projection/generate-side-view')
def generate_side_view(document_id: str, payload: dict = Body(...)):
    """Generate Right/Left Side View or Top View from existing orthographic geometry."""
    from backend.services.projection_detail_service import ProjectionDetailEngine
    from backend.services.change_service import context_for
    folder_path = service.folder(document_id)
    source = folder_path / service.read_status(document_id)['dxf']
    targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
    ctx = context_for(source, targets)
    front_bbox = payload.get('front_view_bbox')
    if not front_bbox:
        from backend.services.universal_planner import UniversalPlanEngine
        front_bbox = UniversalPlanEngine._find_front_view_bbox(ctx)
    depth = float(payload.get('depth', 400.0))
    view_side = payload.get('view_side', 'right')
    gap = float(payload.get('gap', 60.0))
    ops, eds, rep = ProjectionDetailEngine.generate_orthographic_side_view(ctx, front_bbox, depth=depth, view_side=view_side, gap=gap)
    rev = _apply_custom_plan(document_id, ops, eds, rep.get('summary', 'Sinh hình chiếu mới'), 'PROJECTION_VIEW', f'Sinh hình chiếu {view_side}', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'report': rep}


@app.post('/documents/{document_id}/projection/generate-detail')
def generate_detail_callout(document_id: str, payload: dict = Body(...)):
    """Generate magnified Detail View (Hình trích phóng to) with circular callout and label."""
    from backend.services.projection_detail_service import ProjectionDetailEngine
    from backend.services.change_service import context_for
    folder_path = service.folder(document_id)
    source = folder_path / service.read_status(document_id)['dxf']
    targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
    ctx = context_for(source, targets)
    focal = payload.get('focal_point')
    if not focal or focal == [0.0, 0.0]:
        from backend.services.universal_planner import UniversalPlanEngine
        focal = list(UniversalPlanEngine._find_focal_point(ctx))
    radius = float(payload.get('radius', 25.0))
    scale = float(payload.get('scale', 2.0))
    tag = str(payload.get('tag', 'A'))
    po = payload.get('placement_offset')
    offset_tuple = (float(po[0]), float(po[1])) if po and len(po) >= 2 else None
    ops, eds, rep = ProjectionDetailEngine.generate_detail_view(ctx, (float(focal[0]), float(focal[1])), radius=radius, scale=scale, tag=tag, placement_offset=offset_tuple)
    rev = _apply_custom_plan(document_id, ops, eds, rep.get('summary', f'Trích tạo hình phóng to {tag}'), f'DETAIL_{tag}', f'Trích phóng to chi tiết {tag} tỉ lệ {scale:g}:1', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'report': rep}


@app.post('/documents/{document_id}/structural-fea/evaluate')
def evaluate_structural_fea(document_id: str, payload: dict = Body(...)):
    """Evaluate beam bending stress, deflection, and safety factor under specified load."""
    from backend.services.structural_analysis_service import StructuralAnalysisEngine
    length_mm = float(payload.get('length_mm', 1000.0))
    profile_str = str(payload.get('profile_str', '30x30x1.2'))
    material_key = str(payload.get('material_key', 'sat'))
    load_kg = float(payload.get('load_kg', 100.0))
    load_type = str(payload.get('load_type', 'point'))
    res = StructuralAnalysisEngine.evaluate_structural_integrity(length_mm=length_mm, profile_str=profile_str, material_key=material_key, load_kg=load_kg, load_type=load_type)
    return res


@app.post('/documents/{document_id}/structural-fea/insert-drawing-report')
def insert_structural_report(document_id: str, payload: dict = Body(...)):
    """Evaluate structural integrity and insert formal CAD verification report into DWG sheet."""
    from backend.services.structural_analysis_service import StructuralAnalysisEngine
    from backend.services.change_service import context_for
    folder_path = service.folder(document_id)
    source = folder_path / service.read_status(document_id)['dxf']
    targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
    ctx = context_for(source, targets)
    length_mm = float(payload.get('length_mm', 1000.0))
    profile_str = str(payload.get('profile_str', '30x30x1.2'))
    material_key = str(payload.get('material_key', 'sat'))
    load_kg = float(payload.get('load_kg', 100.0))
    load_type = str(payload.get('load_type', 'point'))
    placement_point = payload.get('placement_point')
    fea_res = StructuralAnalysisEngine.evaluate_structural_integrity(length_mm=length_mm, profile_str=profile_str, material_key=material_key, load_kg=load_kg, load_type=load_type)
    ops, eds = StructuralAnalysisEngine.generate_fea_drawing_report(ctx, fea_res, placement_point=placement_point)
    summary = f"Kiểm nghiệm kết cấu tải {load_kg:g}kg: {fea_res['status']} (SF={fea_res['results']['safety_factor']})"
    rev = _apply_custom_plan(document_id, ops, eds, summary, 'FEA_REPORT', f'Chèn phiếu kiểm nghiệm độ bền tải {load_kg:g}kg', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'fea_results': fea_res}


@app.post('/documents/{document_id}/mechanism-cad/generate-gear')
def generate_gear_cad(document_id: str, payload: dict = Body(...)):
    """Generate involute spur gear tooth profile CAD geometry."""
    from backend.services.mechanism_cad_service import MechanismCADEngine
    module = float(payload.get('module', 2.0))
    teeth_z = int(payload.get('teeth_z', 24))
    pressure_angle = float(payload.get('pressure_angle_deg', 20.0))
    bore_dia = float(payload.get('bore_dia', 20.0))
    center = payload.get('center', [0.0, 0.0])
    ops, eds, spec = MechanismCADEngine.generate_spur_gear(module=module, teeth_z=teeth_z, pressure_angle_deg=pressure_angle, bore_dia=bore_dia, center=(float(center[0]), float(center[1])))
    rev = _apply_custom_plan(document_id, ops, eds, spec['summary'], f'GEAR_M{module:g}_Z{teeth_z}', f'Sinh bánh răng m={module:g}, Z={teeth_z}', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'spec': spec}


@app.post('/documents/{document_id}/mechanism-cad/generate-sprocket')
def generate_sprocket_cad(document_id: str, payload: dict = Body(...)):
    """Generate ISO/ANSI roller chain sprocket tooth profile CAD geometry."""
    from backend.services.mechanism_cad_service import MechanismCADEngine
    pitch = float(payload.get('pitch', 12.7))
    teeth_z = int(payload.get('teeth_z', 18))
    roller_dia = float(payload.get('roller_dia', 8.51))
    bore_dia = float(payload.get('bore_dia', 20.0))
    center = payload.get('center', [0.0, 0.0])
    ops, eds, spec = MechanismCADEngine.generate_chain_sprocket(pitch=pitch, teeth_z=teeth_z, roller_dia=roller_dia, center=(float(center[0]), float(center[1])))
    rev = _apply_custom_plan(document_id, ops, eds, spec['summary'], f'SPROCKET_P{pitch:g}_Z{teeth_z}', f'Sinh đĩa xích p={pitch:g}, Z={teeth_z}', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'spec': spec}


@app.post('/documents/{document_id}/mechanism-cad/generate-thread')
def generate_thread_cad(document_id: str, payload: dict = Body(...)):
    """Generate standard ISO metric thread 2D cross-section and front view CAD geometry."""
    from backend.services.mechanism_cad_service import MechanismCADEngine
    nominal_dia = float(payload.get('nominal_dia', 10.0))
    length = float(payload.get('length', 40.0))
    pitch = float(payload['pitch']) if payload.get('pitch') else None
    center = payload.get('center', [0.0, 0.0])
    ops, eds, spec = MechanismCADEngine.generate_metric_thread(nominal_dia=nominal_dia, length=length, pitch=pitch, center=(float(center[0]), float(center[1])))
    rev = _apply_custom_plan(document_id, ops, eds, spec['summary'], f'THREAD_M{nominal_dia:g}', f'Sinh ren tiêu chuẩn M{nominal_dia:g}x{length:g}', payload.get('author_name'), payload.get('author_role'))
    return {'status': 'applied', 'revision': rev, 'spec': spec}


@app.get('/documents/{document_id}/mass-properties')
def get_document_mass_properties(document_id: str):
    """Tính tổng khối lượng sản phẩm, bảng kê khối lượng chi tiết và tọa độ trọng tâm CG (Center of Gravity)."""
    from backend.services.mass_properties_service import MassPropertiesEngine
    try:
        return MassPropertiesEngine.evaluate_assembly_properties(document_id)
    except Exception as e:
        raise HTTPException(400, f"Lỗi tính toán khối lượng & trọng tâm: {e}")


@app.post('/documents/{document_id}/conditional-logic')
def evaluate_conditional_logic(document_id: str, payload: dict = Body(...)):
    """Phân tích và thực thi quy tắc logic điều kiện cơ khí (ví dụ: 'nếu dài > 1200 thì thêm thanh giằng giữa')."""
    from backend.services.conditional_component_service import parse_conditional_rules, apply_conditional_component_logic
    from backend.services.change_service import context_for
    prompt = payload.get("prompt", "")
    dims = payload.get("modified_dimensions", {})
    rules = parse_conditional_rules(prompt)
    try:
        folder_path = service.folder(document_id)
        source = folder_path / service.read_status(document_id)['dxf']
        targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
        ctx = context_for(source, targets)
        result = apply_conditional_component_logic(ctx, prompt, dims)
        return {
            "status": "success",
            "document_id": document_id,
            "rules_count": len(rules),
            "parsed_rules": [r.model_dump() for r in rules],
            "execution": result.model_dump()
        }
    except Exception as e:
        raise HTTPException(400, f"Lỗi thực thi quy tắc logic điều kiện: {e}")


@app.get('/documents/{document_id}/packaging/detect')
def detect_packaging_drawings(document_id: str):
    """Kiểm tra bản vẽ có chứa quy cách đóng gói thùng carton & tấm lót xốp hay không."""
    from backend.services.packaging_synchronization_service import PackagingSynchronizationEngine
    from backend.services.change_service import context_for
    try:
        folder_path = service.folder(document_id)
        source = folder_path / service.read_status(document_id)['dxf']
        targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
        ctx = context_for(source, targets)
        return PackagingSynchronizationEngine.detect_packaging(ctx)
    except Exception as e:
        raise HTTPException(400, f"Lỗi kiểm tra đóng gói: {e}")


@app.post('/documents/{document_id}/packaging/sync')
def sync_packaging_dimensions(document_id: str, payload: dict = Body(...)):
    """Tự động đồng bộ kích thước thùng carton và tấm xốp đệm khi sản phẩm thay đổi kích thước."""
    from backend.services.packaging_synchronization_service import PackagingSynchronizationEngine
    from backend.services.change_service import context_for
    delta_l = float(payload.get('delta_length', 0.0))
    delta_w = float(payload.get('delta_width', 0.0))
    delta_h = float(payload.get('delta_height', 0.0))
    author_name = str(payload.get('author_name', 'Kỹ sư CAD'))
    author_role = str(payload.get('author_role', 'Kỹ sư đóng gói'))
    try:
        folder_path = service.folder(document_id)
        source = folder_path / service.read_status(document_id)['dxf']
        targets = json.loads((folder_path / 'sheets-v3.json').read_text(encoding='utf-8')).get('items', []) if (folder_path / 'sheets-v3.json').exists() else []
        ctx = context_for(source, targets)
        ops, eds, spec = PackagingSynchronizationEngine.synchronize_for_dimension_change(
            ctx, delta_l, delta_w, delta_h, author_name, author_role
        )
        return {
            "status": "synchronized",
            "operations_count": len(ops),
            "spec": spec
        }
    except Exception as e:
        raise HTTPException(400, f"Lỗi đồng bộ thùng carton đóng gói: {e}")


@app.post('/tools/welding/calculate')
def calculate_weld_design(payload: dict = Body(...)):
    """Tính toán thiết kế mối hàn (AWS D1.1 / TCVN 6834 / ISO 2553) & sinh ký hiệu hàn CAD."""
    from backend.services.weld_calculation_service import WeldCalculationEngine
    weld_type = payload.get('weld_type', 'fillet')
    try:
        if weld_type == 'butt' or weld_type == 'groove':
            t = float(payload.get('plate_thickness_mm', 10.0))
            gt = str(payload.get('groove_type', 'v'))
            pen = str(payload.get('penetration', 'cjp'))
            return WeldCalculationEngine.calculate_butt_groove_weld(t, gt, pen)
        else:
            load_n = float(payload.get('load_n', 15000.0))
            t = float(payload.get('plate_thickness_mm', 8.0))
            elec = str(payload.get('electrode', 'e70xx'))
            w_count = int(payload.get('weld_count', 2))
            return WeldCalculationEngine.calculate_fillet_weld(load_n, t, elec, w_count)
    except Exception as e:
        raise HTTPException(400, f"Lỗi tính toán mối hàn: {e}")


@app.post('/tools/kinematics/simulate')
def simulate_mechanism_kinematics(payload: dict = Body(...)):
    """Mô phỏng động học cơ cấu máy (4 khâu bản lề / tay quay con trượt)."""
    from backend.services.kinematics_service import KinematicsEngine
    mech = payload.get('mechanism', 'slider_crank')
    try:
        if mech == 'four_bar':
            d = float(payload.get('link_ground_d', 500.0))
            a = float(payload.get('link_crank_a', 150.0))
            b = float(payload.get('link_coupler_b', 400.0))
            c = float(payload.get('link_rocker_c', 300.0))
            return KinematicsEngine.simulate_four_bar(d, a, b, c)
        else:
            r = float(payload.get('crank_radius_r', 80.0))
            l = float(payload.get('connecting_rod_l', 250.0))
            rpm = float(payload.get('rpm', 120.0))
            return KinematicsEngine.simulate_slider_crank(r, l, rpm)
    except Exception as e:
        raise HTTPException(400, f"Lỗi mô phỏng động học: {e}")


@app.post('/tools/ocr/technical-extract')
def extract_technical_ocr(payload: dict = Body(...)):
    """Trích xuất ký hiệu kỹ thuật, kích thước Ø/R/M/± và khung tên từ văn bản OCR bản vẽ scan."""
    from backend.services.technical_ocr_service import TechnicalOCREngine
    text = str(payload.get('raw_text', ''))
    try:
        return TechnicalOCREngine.extract_technical_text_from_string(text)
    except Exception as e:
        raise HTTPException(400, f"Lỗi bóc tách OCR kỹ thuật: {e}")


@app.post('/tools/assembly/constraints')
def solve_assembly_constraints(payload: dict = Body(...)):
    """Giải và tính toán ma trận ràng buộc lắp ráp 3D (đồng tâm, trùng mặt, khoảng cách)."""
    from backend.services.assembly_constraints_service import AssemblyConstraintsEngine
    try:
        comps = payload.get('components', [])
        if comps:
            return AssemblyConstraintsEngine.evaluate_assembly_mating_tree(comps)
        mate_type = payload.get('mate_type', 'concentric')
        if mate_type == 'concentric':
            t_pt = tuple(payload.get('target_axis_point', (0, 0, 0)))
            t_dir = tuple(payload.get('target_axis_dir', (0, 0, 1)))
            s_pt = tuple(payload.get('source_axis_point', (10, 20, 0)))
            offset = float(payload.get('axial_offset', 0.0))
            return AssemblyConstraintsEngine.solve_concentric_mate(t_pt, t_dir, s_pt, offset)
        else:
            target_z = float(payload.get('target_plane_z', 100.0))
            source_z = float(payload.get('source_bottom_z', 0.0))
            offset = float(payload.get('offset_distance', 0.0))
            return AssemblyConstraintsEngine.solve_coincident_mate(target_z, source_z, offset)
    except Exception as e:
        raise HTTPException(400, f"Lỗi tính toán ràng buộc lắp ráp: {e}")


@app.get('/documents/{document_id}/erp/sap-bom')
def get_sap_bom(document_id: str):
    """Xuất cấu trúc định mức vật tư chuẩn SAP S/4HANA (bảng STKO, STPO, MARA, MAKT)."""
    from backend.services.erp_integration_service import ERPIntegrationGateway
    from backend.services.mass_properties_service import MassPropertiesEngine
    try:
        mass_info = MassPropertiesEngine.evaluate_assembly_properties(document_id)
        parts = mass_info.get('parts', [])
        return ERPIntegrationGateway.generate_sap_bom_structure(document_id, parts)
    except Exception as e:
        raise HTTPException(400, f"Lỗi xuất dữ liệu SAP BOM: {e}")


@app.get('/documents/{document_id}/erp/export-csv')
def export_erp_csv_file(document_id: str):
    """Tải file CSV định mức vật tư BOM tương thích hệ thống ERP (SAP, Odoo, Bravo, Dynamics 365)."""
    from backend.services.erp_integration_service import ERPIntegrationGateway
    from backend.services.mass_properties_service import MassPropertiesEngine
    try:
        mass_info = MassPropertiesEngine.evaluate_assembly_properties(document_id)
        parts = mass_info.get('parts', [])
        sap_data = ERPIntegrationGateway.generate_sap_bom_structure(document_id, parts)
        csv_str = ERPIntegrationGateway.export_erp_csv(sap_data)
        return Response(
            content=csv_str,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename=ERP_BOM_{document_id[:12]}.csv"}
        )
    except Exception as e:
        raise HTTPException(400, f"Lỗi xuất CSV ERP: {e}")


@app.get('/documents/{document_id}/material-estimation')
def get_material_estimation(document_id: str, revision_id: Optional[str] = None):
    """Tính toán dự toán nguyên vật liệu (BOM takeoff), khối lượng phôi, diện tích sơn và chi phí cơ khí."""
    from backend.services.material_estimation_service import MaterialEstimationService
    try:
        return MaterialEstimationService.calculate_material_estimation(document_id, revision_id=revision_id)
    except Exception as e:
        raise HTTPException(400, f"Lỗi tính toán dự toán vật liệu: {e}")


@app.post('/documents/{document_id}/material-estimation')
def recalculate_material_estimation(document_id: str, payload: dict = Body(...)):
    """Tính lại dự toán vật liệu với các đơn giá và tỷ lệ hao hụt tùy biến từ người dùng."""
    from backend.services.material_estimation_service import MaterialEstimationService
    try:
        custom_rates = payload.get('rates', {})
        revision_id = payload.get('revision_id')
        return MaterialEstimationService.calculate_material_estimation(
            document_id,
            revision_id=revision_id,
            overrides=custom_rates
        )
    except Exception as e:
        raise HTTPException(400, f"Lỗi tính toán dự toán vật liệu tùy biến: {e}")


@app.get('/documents/{document_id}/material-estimation/export-csv')
def export_material_estimation_csv(document_id: str, revision_id: Optional[str] = None):
    """Tải bảng dự toán nguyên vật liệu và chi phí sản xuất định dạng CSV chuẩn UTF-8 (Excel tương thích)."""
    import re
    from backend.services.material_estimation_service import MaterialEstimationService
    try:
        data = MaterialEstimationService.calculate_material_estimation(document_id, revision_id=revision_id)
        csv_str = MaterialEstimationService.export_estimation_csv(data)
        # Thêm ký tự UTF-8 BOM (\ufeff) để Excel hiển thị tiếng Việt có dấu chuẩn 100% không bị lỗi font
        csv_bytes = ("\ufeff" + csv_str).encode('utf-8')
        safe_name = re.sub(r'[^a-zA-Z0-9_\-\.]', '_', document_id)[:30]
        return Response(
            content=csv_bytes,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="Du_Toan_Vat_Lieu_{safe_name}.csv"'}
        )
    except Exception as e:
        raise HTTPException(400, f"Lỗi xuất CSV dự toán vật liệu: {e}")


if __name__ == "__main__":
    import uvicorn
    import webbrowser
    import threading
    import time
    import os
    import subprocess

    # Tự động giải phóng cổng 8765 nếu có tiến trình cũ đang chiếm giữ
    try:
        out = subprocess.check_output('netstat -ano', shell=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).decode()
        current_pid = str(os.getpid())
        for line in out.splitlines():
            if ':8765 ' in line and 'LISTENING' in line:
                pid = line.strip().split()[-1]
                if pid != current_pid and pid != '0':
                    subprocess.run(f'taskkill /F /PID {pid}', shell=True, capture_output=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                    time.sleep(0.5)
    except Exception:
        pass

    def _open():
        import urllib.request
        for _ in range(60):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8765/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        webbrowser.open("http://127.0.0.1:8765/")

    # Chỉ mở trình duyệt khi người dùng tự khởi động (CAD_OPEN_BROWSER=0 khi khởi động lại tự động / kiểm thử),
    # tránh mỗi lần khởi động lại lại bật thêm một tab mới.
    if os.environ.get("CAD_OPEN_BROWSER", "1") != "0":
        threading.Thread(target=_open, daemon=True).start()
    print("===================================================")
    print("  Mechanical AI Drawing is running at:")
    print("  http://127.0.0.1:8765/")
    print("  (Press Ctrl+C to stop server)")
    dev_reload = os.environ.get("CAD_DEV_RELOAD", "0") == "1"
    reload_kw = (
        {
            "reload": True,
            "reload_dirs": ["backend", "cad", "rules", "bom", "graph", "frontend"],
            "reload_excludes": ["storage/*", "*.dwg", "*.dxf", "*.json", "*.svg", "*.tmp", "*.log"],
        }
        if dev_reload
        else {"reload": False}
    )
    uvicorn.run(
        "backend.main:app",
        host="0.0.0.0",
        port=8765,
        proxy_headers=True,
        forwarded_allow_ips="*",
        timeout_keep_alive=5,
        **reload_kw,
    )