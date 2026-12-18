"""Resumable planning jobs: source-bound proposals, never implicit apply."""
import hashlib
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from backend.services import catalog_service as storage
from backend.services.planning_control import Control,CURRENT,Cancelled

import sys
if not hasattr(sys, '_cad_planning_pool'):
    sys._cad_planning_pool = ThreadPoolExecutor(max_workers=2)
POOL = sys._cad_planning_pool

if not hasattr(sys, '_cad_planning_lock'):
    sys._cad_planning_lock = threading.RLock()
LOCK = sys._cad_planning_lock

if not hasattr(sys, '_cad_planning_active'):
    sys._cad_planning_active = {}
ACTIVE = sys._cad_planning_active


def job_path(document_id,job_id):
    from backend.services.revision_service import safe_id
    return storage.folder(document_id)/'planning-jobs'/(safe_id(job_id)+'.json')


def public(data):
    result={k:v for k,v in data.items() if k not in ('targets','key','source_signature')}
    result['elapsed_seconds']=round((data.get('finished_at') or time.time())-data['created_at'])
    return result


def read(document_id,job_id):
    with LOCK:
        data=json.loads(job_path(document_id,job_id).read_text(encoding='utf8'))
        if data['status'] in ('queued','running') and (document_id,job_id) not in ACTIVE:
            # Only consider abandoned if no active worker and created more than 5 minutes ago
            if time.time() - data.get('created_at', 0) > 300:
                data.update(status='failed',finished_at=time.time(),message='Tác vụ phân tích đã dừng hoặc server khởi động lại. Bấm phân tích lại; file gốc giữ nguyên.')
                storage.write_json(job_path(document_id,job_id),data)
        return public(data)


def submit(document_id,targets,request,part_selection=None,whole_document=False,target_choice=None,base_revision_id=None,author_name=None,author_username=None,author_role=None,notes=None,**kwargs):
    if whole_document and (targets or part_selection):
        raise ValueError('Tìm trong toàn file không nhận khung hoặc lựa chọn hình cũ.')
    if target_choice and not whole_document: raise ValueError('Lựa chọn hồ sơ cần chế độ toàn file.')
    if part_selection:
        from backend.services.design_model_service import resolve_part_selection
        part_selection=resolve_part_selection(document_id,targets,part_selection,request)
    folder=storage.folder(document_id);source=folder/storage.read_status(document_id)['dxf'];stat=source.stat()
    signature=[stat.st_mtime_ns,stat.st_size]
    key=hashlib.sha256(json.dumps([document_id,sorted(t['id'] for t in targets),request,signature,part_selection,whole_document,target_choice,base_revision_id]).encode()).hexdigest()
    with LOCK:
        for (did,jid),control in ACTIVE.items():
            if did!=document_id:continue
            previous=json.loads(job_path(did,jid).read_text(encoding='utf8'))
            if previous['key']==key and previous['status'] in ('queued','running'):return public(previous)
        jid=uuid.uuid4().hex
        data=dict(id=jid,document_id=document_id,status='queued',phase='queued',message='Đang chờ lượt phân tích trên máy.',
            created_at=time.time(),request=request,target_ids=[t['id'] for t in targets],targets=targets,key=key,source_signature=signature,
            whole_document=whole_document,target_choice=target_choice,base_revision_id=base_revision_id)
        if part_selection:data['part_selection']=part_selection
        if author_name:data['author_name']=author_name
        if author_username:data['author_username']=author_username
        if author_role:data['author_role']=author_role
        if notes:data['notes']=notes
        data.update(kwargs)
        path=job_path(document_id,jid);path.parent.mkdir(exist_ok=True);storage.write_json(path,data)
        def update(phase,message,**details):
            with LOCK:
                current=json.loads(path.read_text(encoding='utf8'))
                if current['status']=='cancelled':return
                current.update(status='running',phase=phase,message=message,**details);storage.write_json(path,current)
        control=Control(update);ACTIVE[(document_id,jid)]=control
        from backend.services.job_context import submit as submit_worker
        submit_worker(POOL,run,document_id,jid,control)
        return public(data)


def run(document_id,jid,control):
    path=job_path(document_id,jid);token=CURRENT.set(control)
    try:
        control.check();control.started=time.monotonic()
        with LOCK:
            data=json.loads(path.read_text(encoding='utf8'))
        source=storage.folder(document_id)/storage.read_status(document_id)['dxf'];stat=source.stat()
        if [stat.st_mtime_ns,stat.st_size]!=data['source_signature']:raise ValueError('File nguồn đã thay đổi; cần chọn lại bản vẽ.')
        from backend.services.drawing_understanding_service import NO_DIMENSION_NOTE, has_dimension_objects, looks_like_dimension_edit
        if has_dimension_objects(document_id) is False and looks_like_dimension_edit(data['request']):
            # File không có DIMENSION (kích thước vẽ bằng nét/khối chữ): nói rõ thay vì lập kế hoạch đoán mò
            raise ValueError(NO_DIMENSION_NOTE)
        from backend.services.drawing_understanding_service import angle_edit_message
        angle_msg = angle_edit_message(document_id, data['request'])
        if angle_msg:
            # Yêu cầu sửa KÍCH THƯỚC GÓC: lập kế hoạch xoay / trượt cạnh vát (không qua bộ lập kế hoạch kích thước thẳng)
            from backend.services.angle_edit_service import plan_angle_edit
            control.progress('cad','Đang dựng hai cạnh của góc và mô phỏng phép xoay.')
            try:
                a_targets = list(storage.load_fresh_sheets(document_id, source=source) or []) or data['targets']
            except Exception:
                a_targets = data['targets']
            plan = plan_angle_edit(document_id, data['request'], a_targets, base_revision_id=data.get('base_revision_id'),
                                   author_name=data.get('author_name'), author_username=data.get('author_username'),
                                   author_role=data.get('author_role'), notes=data.get('notes'))
            control.check()
            with LOCK:
                data=json.loads(path.read_text(encoding='utf8'));control.check()
                data.update(status='ready',phase='ready',finished_at=time.time(),plan_id=plan['id'],
                    message='Đã lập kế hoạch sửa góc. '+plan.get('explanation',''))
                storage.write_json(path,data)
            return
        control.progress('cad','Đang đọc phạm vi CAD và liên kết nguồn.')
        import sys, importlib
        for mod_name in ['backend.services.geometric_stretch_service', 'cad.geometry', 'cad.dimensions', 'cad.entities', 'rules.dimension_rules', 'cad.closed_profiles', 'cad.curved_profiles', 'cad.measured_features', 'graph.impact_validation', 'graph.part_graph', 'backend.services.height_request_service', 'backend.services.overall_height_planner', 'backend.services.size_commands', 'backend.services.measured_profile_planner', 'backend.services.rectangular_planner', 'backend.services.sheet_thickness_planner', 'backend.services.tube_planner', 'backend.services.assembly_planner', 'backend.services.universal_planner', 'backend.services.compound_planner', 'backend.services.edit_gate_service', 'backend.services.document_request_service', 'backend.services.ai_provider']:
            if mod_name in sys.modules:
                try: importlib.reload(sys.modules[mod_name])
                except Exception: pass
        from backend.services.change_service import plan_change
        kwargs={'part_selection':data['part_selection']} if data.get('part_selection') else {}
        if data.get('base_revision_id'): kwargs['base_revision_id'] = data['base_revision_id']
        for k in ('root_target_ids', 'focus_sheet_id', 'all_sheets'):
            if k in data:
                kwargs[k] = data[k]
        if data.get('whole_document'):
            from backend.services.document_request_service import resolve_request
            from backend.services import document_atlas_service as atlas
            resolution=resolve_request(document_id,data['request'],data.get('target_choice'));control.check()
            if resolution['status'] == 'needs_target' and resolution.get('candidates'):
                try:
                    sheet_items = list(storage.load_fresh_sheets(document_id, source=source) or [])
                except Exception:
                    sheet_items = []
                if not sheet_items:
                    sheet_items = [dict(id='layout_Model', kind='sheet', layout='Model', name='Toàn bộ Model Space', bbox=[0.0, 0.0, 100000.0, 100000.0])]

                can_universal = False
                try:
                    from backend.services.change_service import context_for
                    from backend.services.universal_planner import UniversalPlanEngine
                    from backend.services.geometric_stretch_service import GeometricStretchEngine
                    u_ctx = context_for(source, sheet_items)
                    u_test_plan = UniversalPlanEngine.plan(u_ctx, data['request'], source=source, document_id=document_id)
                    if u_test_plan and (u_test_plan.operations or u_test_plan.questions):
                        can_universal = True
                    if not can_universal:
                        g_test_plan = GeometricStretchEngine.plan_dimension_change(u_ctx, data['request'])
                        if g_test_plan and g_test_plan.operations:
                            can_universal = True
                except Exception:
                    pass

                can_auto_zs = False
                try:
                    from backend.services.autonomous_dwg_pipeline import can_run_autonomous_zero_shot
                    can_auto_zs = can_run_autonomous_zero_shot(document_id, data.get('base_revision_id'))
                except Exception:
                    can_auto_zs = False

                if not can_universal and not can_auto_zs:
                    with LOCK:
                        current=json.loads(path.read_text(encoding='utf8'));control.check()
                        current.update(status=resolution['status'],phase='target',finished_at=time.time(),
                                       message=resolution['message'],target_resolution=resolution)
                        storage.write_json(path,current)
                    return
                else:
                    data['targets'] = sheet_items
                    effective = data['request']
            elif resolution['status'] != 'resolved':
                try:
                    sheet_items = list(storage.load_fresh_sheets(document_id, source=source) or [])
                except Exception:
                    sheet_items = []
                if not sheet_items:
                    sheet_items = [dict(id='layout_Model', kind='sheet', layout='Model', name='Toàn bộ Model Space', bbox=[0.0, 0.0, 100000.0, 100000.0])]
                data['targets'] = sheet_items
                effective = data['request']
            else:
                from backend.services.sheet_thickness_planner import command as sheet_command
                from backend.services.change_service import split_compound_request
                from bom.reader import normalized
                is_batch = bool(sheet_command(data['request']) or re.search(r'\b(?:tat ca|toan bo|dong loat|hang loat)\b', normalized(data['request'])))
                is_compound = len(split_compound_request(data['request'])) > 1
                try:
                    from backend.services.autonomous_dwg_pipeline import can_run_autonomous_zero_shot
                    can_auto_zs_resolved = can_run_autonomous_zero_shot(document_id, data.get('base_revision_id'))
                except Exception:
                    can_auto_zs_resolved = False

                if can_auto_zs_resolved or is_compound:
                    try:
                        all_items = list(storage.load_fresh_sheets(document_id, source=source) or [])
                        if len(all_items) > len(resolution['targets']):
                            kwargs['root_target_ids'] = [t['id'] for t in resolution['targets'] if t.get('id')]
                            data['targets'] = all_items
                        else:
                            data['targets'] = resolution['targets']
                    except Exception:
                        data['targets'] = resolution['targets']
                else:
                    data['targets']=resolution['targets']
                # Bind the primary target code to request for compilers.
                selected_parts = resolution.get('evidence', {}).get('selected_parts', [])
                primary_code = resolution['part_codes'][0] if resolution.get('part_codes') else ''
                req_lower = data['request'].lower()
                matched_p = None
                for p in selected_parts:
                    p_code = p.get('part_code', '')
                    if p_code and p_code.lower() in req_lower:
                        matched_p = p
                        break
                    for occ in p.get('bom_occurrences', []):
                        p_num = str(occ.get('part_number', '')).strip().lower()
                        if p_num and (f'so {p_num}' in req_lower or f'số {p_num}' in req_lower or f'ct{p_num}' in req_lower or f'ct {p_num}' in req_lower):
                            matched_p = p
                            break
                    if matched_p:
                        break
                req_lower = data['request'].lower()
                has_specific_part = bool(re.search(r'\b(?:chi\s*tiet|chi\s*tiết|ct|stt|khung|mã|ma|tam|tấm|thanh|la|ong|ống|hop|hộp|banh\s*xe|bánh\s*xe|tay\s*day|tay\s*đẩy)\b', req_lower))

                if matched_p and has_specific_part:
                    primary_code = matched_p['part_code']
                else:
                    primary_code = None

                if is_compound or is_batch or not primary_code or primary_code.startswith(('CAD_', 'DRAWING_')) or primary_code in data['request'] or data['request'].strip().lower().startswith('mã '):
                    effective = data['request']
                else:
                    effective = f"Mã {primary_code}: {data['request']}"
                kwargs['document_reading']=resolution.get('evidence')
                control.progress('target','Đã tìm '+', '.join(resolution.get('part_codes', ['phạm vi bản vẽ']))+'; đang kiểm tra hình học và liên kết.',
                                 target_ids=[t['id'] for t in data['targets']],target_resolution={k:v for k,v in resolution.items() if k not in ('targets','evidence')})
                if resolution.get('atlas_id'):
                    atlas.report(document_id,resolution['atlas_id'])
        else: effective=data['request']
        plan=plan_change(document_id,data['targets'],effective,**kwargs);control.check()
        if data.get('whole_document'):
            if resolution and resolution.get('atlas_id'):
                atlas.report(document_id, resolution['atlas_id'])
            target_res = {k: v for k, v in resolution.items() if k not in ('targets', 'evidence')} if resolution else {}
            plan.update(user_request=data['request'], whole_document=True, target_resolution=target_res)
            if data.get('base_revision_id'):
                plan['base_revision_id'] = data['base_revision_id']
            storage.write_json(storage.folder(document_id)/'change-plans'/(plan['id']+'.json'),plan)
        elif data.get('base_revision_id'):
            plan['base_revision_id'] = data['base_revision_id']
            storage.write_json(storage.folder(document_id)/'change-plans'/(plan['id']+'.json'),plan)
        for fld in ('author_name', 'author_username', 'author_role', 'notes'):
            if data.get(fld):
                plan[fld] = data[fld]
        storage.write_json(storage.folder(document_id)/'change-plans'/(plan['id']+'.json'),plan)
        # The large checked snapshot remains in the plan store, not each poll.
        with LOCK:
            data=json.loads(path.read_text(encoding='utf8'));control.check()
            data.update(status='ready',phase='ready',finished_at=time.time(),plan_id=plan['id'],
                message='Đã lập kế hoạch. Xem kết quả và các liên kết cần bổ sung trước khi tạo bản sửa.')
            storage.write_json(path,data)
    except Cancelled:pass  # cancel() already saved the terminal state
    except Exception as error:
        import traceback
        traceback.print_exc()
        with LOCK:
            data=json.loads(path.read_text(encoding='utf8'))
            if data['status']!='cancelled':
                from backend.services.gemini_service import AIError
                from backend.services.gemini_http import AIOverloadedError, DAILY_QUOTA_MESSAGE, OVERLOAD_MESSAGE, all_models_exhausted, is_overload_error
                overloaded=is_overload_error(error)
                message=(DAILY_QUOTA_MESSAGE if all_models_exhausted() else OVERLOAD_MESSAGE) if overloaded else str(error) if isinstance(error,(ValueError,AIError,AIOverloadedError)) else f'Lỗi phân tích nội bộ: {error}'
                data.update(status='failed',phase='failed',finished_at=time.time(),message=message,retryable=overloaded)
                storage.write_json(path,data)
    finally:
        CURRENT.reset(token)
        with LOCK:ACTIVE.pop((document_id,jid),None)


def cancel(document_id,jid):
    with LOCK:
        data=json.loads(job_path(document_id,jid).read_text(encoding='utf8'))
        if data['status'] in ('queued','running'):
            data.update(status='cancelled',phase='cancelled',finished_at=time.time(),message='Đã hủy phân tích. Chưa tạo bản sửa; file gốc giữ nguyên.')
            storage.write_json(job_path(document_id,jid),data)
            control=ACTIVE.get((document_id,jid))
            if control:control.cancel()
        return public(data)
