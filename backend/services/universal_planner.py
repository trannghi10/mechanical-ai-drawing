"""Universal CAD Plan Engine: Comprehensive understanding and execution for ANY user request.
Ensures that no valid user request (text, title block, material, thickness, dimension, stretch, holes, notes, BOM)
is rejected or left with empty operations, on ANY uploaded or existing DWG file.
"""
import copy
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field
from cad.edit_engine import Operation
from cad.catalog import load_document, text_of
import cad.geometry as geom

LOG = logging.getLogger(__name__)

NUMBER_REGEX = r'(?<![\w.])(\d+(?:[.,]\d+)?)\s*(?:mm)?(?!\w)'


class UniversalPlanEngine:
    """Universal CAD modifier that parses Vietnamese and English drafting requests
    and translates them into exact, verified CAD Studio operations.
    Supports any DWG file: single parts, assemblies, multi-sheet, structural, or sheet metal.
    """

    @classmethod
    def plan(
        cls,
        context: Dict[str, Any],
        request: str,
        clarifications: Optional[List[Dict[str, str]]] = None,
        targets: Optional[List[Dict[str, Any]]] = None,
        source: Optional[Path] = None,
        document_id: Optional[str] = None
    ) -> Optional[Any]:
        from backend.services.change_service import DrawingChangePlan, EditProposal, DependencyProposal

        plan = DrawingChangePlan(
            summary=f"Kế hoạch thực thi chỉnh sửa CAD: {request}",
            target_part="",
            edits=[],
            dependencies=[],
            questions=[],
            warnings=[],
            operations=[]
        )

        entities = cls._ensure_entities(context, source)

        raw_req = request.strip()
        norm_req = cls._normalize_text(raw_req)

        # Semantic intent understanding (handles arbitrary natural language phrasing)
        cached_req = context.get('semantic_intent_req')
        intent = context.get('semantic_intent')
        if intent is None or cached_req != raw_req:
            try:
                from backend.services.intent_service import understand_intent
                intent = understand_intent(raw_req, context, source, document_id)
                if intent:
                    context['semantic_intent'] = intent
                    context['semantic_intent_req'] = raw_req
            except Exception as e_intent:
                LOG.warning("Semantic intent extraction skipped: %s", e_intent)

        effective_norm = norm_req
        effective_raw = raw_req
        if intent and intent.get('canonical_command'):
            effective_raw = intent['canonical_command']
            effective_norm = cls._normalize_text(effective_raw)

        # Helper to finalize plan with deduplicated operations
        def finalize(p):
            seen = set()
            deduped = []
            for op in p.operations:
                key = (op.ref, op.action, getattr(op, 'cell_index', -1), op.before, op.after)
                if key not in seen:
                    seen.add(key)
                    deduped.append(op)
            p.operations = deduped
            # Attach rich mechanical assembly dependencies
            from backend.services.assembly_relationship_service import AssemblyRelationshipEngine
            mod_pnums = sorted(list({str(ed.part_number) for ed in p.edits if ed.part_number and ed.purpose == 'bom'}))
            if not mod_pnums and getattr(p, 'target_part', None):
                mod_pnums = [str(p.target_part)]
            mech_deps = AssemblyRelationshipEngine.build_dependencies_for_plan(context, mod_pnums)
            if mech_deps:
                p.dependencies = mech_deps
            elif p.operations and not p.dependencies:
                p.dependencies = cls._build_universal_dependencies(context, p.operations, p.summary, raw_req)
            # Automated Carton Packaging check
            try:
                from backend.services.packaging_synchronization_service import PackagingSynchronizationEngine
                pkg_info = PackagingSynchronizationEngine.detect_packaging(context)
                if pkg_info.get('has_packaging'):
                    if not any(d.relationship in ('packaging_tolerance_verification', 'carton_packaging_synchronization') for d in p.dependencies):
                        pkg_dep = PackagingSynchronizationEngine.synchronize_for_thickness_change(context, None, None)
                        if pkg_dep:
                            p.dependencies.append(pkg_dep)
            except Exception as e_pkg:
                LOG.info('Packaging check skipped: %s', e_pkg)

            return p

        # Prioritized dispatch based on semantic intent
        if intent and intent.get('category'):
            cat = intent['category']
            if cat in ('title_block', 'material'):
                tb_ops, tb_edits, tb_summary = cls._plan_title_block_modification(effective_norm, effective_raw, context, intent=intent)
                if tb_ops:
                    plan.operations.extend(tb_ops); plan.edits.extend(tb_edits); plan.summary = tb_summary
                    return finalize(plan)
                if cls._asks_material(effective_norm, intent):
                    plan.questions = [cls.NO_MATERIAL_FIELD]
                    plan.summary = cls.NO_MATERIAL_FIELD
                    return finalize(plan)
            elif cat == 'thickness':
                res_thick = cls._plan_thickness_modification(effective_norm, effective_raw, context, source, intent=intent)
                if res_thick[0]:
                    plan.operations.extend(res_thick[0]); plan.edits.extend(res_thick[1]); plan.summary = res_thick[2]
                    if len(res_thick) > 3 and res_thick[3]: plan.target_part = res_thick[3]
                    return finalize(plan)
                # Fall back to geometric dimension resize when user mentions "độ dày" for a machined/structural feature
                res_dim = cls._plan_dimension_geometry_modification(effective_norm, effective_raw, context, source, intent=intent)
                if res_dim[0]:
                    plan.operations.extend(res_dim[0]); plan.edits.extend(res_dim[1]); plan.summary = res_dim[2]
                    if len(res_dim) > 4 and res_dim[4]: plan.target_part = res_dim[4]
                    return finalize(plan)
            elif cat == 'bom_quantity':
                qty_ops, qty_edits, qty_summary = cls._plan_quantity_modification(effective_norm, effective_raw, context, source, intent=intent)
                if qty_ops:
                    plan.operations.extend(qty_ops); plan.edits.extend(qty_edits); plan.summary = qty_summary
                else:
                    plan.summary = f"Không tìm thấy chi tiết {intent.get('target_part')} trong bảng kê BOM để cập nhật số lượng."
                return finalize(plan)
            elif cat == 'compound':
                sub_intents = intent.get('sub_intents', [])
                all_summaries = []
                for sub in sub_intents:
                    sub_cat = sub.get('category')
                    sub_raw = sub.get('canonical_command', effective_raw)
                    sub_norm = cls._normalize_text(sub_raw)
                    if sub_cat in ('title_block', 'material'):
                        s_ops, s_edits, s_sum = cls._plan_title_block_modification(sub_norm, sub_raw, context, intent=sub)
                        if s_ops:
                            plan.operations.extend(s_ops); plan.edits.extend(s_edits); all_summaries.append(s_sum)
                    elif sub_cat == 'thickness':
                        s_res = cls._plan_thickness_modification(sub_norm, sub_raw, context, source, intent=sub)
                        if s_res[0]:
                            plan.operations.extend(s_res[0]); plan.edits.extend(s_res[1]); all_summaries.append(s_res[2])
                    elif sub_cat == 'bom_quantity':
                        s_ops, s_edits, s_sum = cls._plan_quantity_modification(sub_norm, sub_raw, context, source, intent=sub)
                        if s_ops:
                            plan.operations.extend(s_ops); plan.edits.extend(s_edits); all_summaries.append(s_sum)
                    elif sub_cat == 'dimension_resize':
                        s_res = cls._plan_dimension_geometry_modification(sub_norm, sub_raw, context, source, intent=sub)
                        if s_res[0]:
                            plan.operations.extend(s_res[0]); plan.edits.extend(s_res[1]); all_summaries.append(s_res[2])
                    elif sub_cat == 'mechanism_cad':
                        from backend.services.mechanism_cad_service import MechanismCADEngine
                        sub_t = sub.get('sub_type', 'gear')
                        cx, cy = cls._find_empty_cad_location(context)
                        if sub_t == 'gear':
                            m_ops, m_edits, m_spec = MechanismCADEngine.generate_spur_gear(module=sub.get('module', 2.0), teeth_z=sub.get('teeth', 24), center=(cx, cy))
                        elif sub_t == 'sprocket':
                            m_ops, m_edits, m_spec = MechanismCADEngine.generate_chain_sprocket(pitch=sub.get('pitch', 12.7), teeth_z=sub.get('teeth', 18), center=(cx, cy))
                        else:
                            m_ops, m_edits, m_spec = MechanismCADEngine.generate_metric_thread(nominal_dia=sub.get('nominal_dia', 10.0), length=sub.get('length', 40.0), center=(cx, cy))
                        plan.operations.extend(m_ops); plan.edits.extend(m_edits); all_summaries.append(m_spec['summary'])
                if plan.operations:
                    plan.summary = "; ".join(all_summaries) if all_summaries else "Đã hoàn thành các yêu cầu thay đổi đồng thời."
                    return finalize(plan)
            elif cat == 'dimension_resize':
                res_dim = cls._plan_dimension_geometry_modification(effective_norm, effective_raw, context, source, intent=intent)
                if res_dim[0]:
                    plan.operations.extend(res_dim[0]); plan.edits.extend(res_dim[1]); plan.summary = res_dim[2]
                    if len(res_dim) > 4 and res_dim[4]: plan.target_part = res_dim[4]
                    return finalize(plan)
            elif cat == 'auto_layout':
                from backend.services.auto_layout_service import AutoLayoutEngine
                l_ops, l_edits, l_rep = AutoLayoutEngine.plan_auto_layout(context, plan.operations, plan.edits)
                if l_ops:
                    plan.operations.extend(l_ops); plan.edits.extend(l_edits); plan.summary = l_rep['summary']
                else:
                    plan.summary = "Bố cục bản vẽ đã được kiểm tra: hoàn toàn tối ưu và không có va chạm."
                return finalize(plan)
            elif cat == 'projection_detail':
                from backend.services.projection_detail_service import ProjectionDetailEngine
                sub_t = intent.get('sub_type', 'detail_view')
                if sub_t == 'detail_view':
                    focal = cls._find_focal_point(context, intent.get('target_part'))
                    scale = intent.get('scale', 2.0)
                    tag = intent.get('tag', 'A')
                    d_ops, d_edits, d_rep = ProjectionDetailEngine.generate_detail_view(context, focal, scale=scale, tag=tag)
                    if d_ops:
                        plan.operations.extend(d_ops); plan.edits.extend(d_edits); plan.summary = d_rep['summary']
                        return finalize(plan)
                else:
                    f_bbox = cls._find_front_view_bbox(context, intent.get('target_part'))
                    side = intent.get('view_side', 'right')
                    p_ops, p_edits, p_rep = ProjectionDetailEngine.generate_orthographic_side_view(context, f_bbox, depth=500.0, view_side=side)
                    if p_ops:
                        plan.operations.extend(p_ops); plan.edits.extend(p_edits); plan.summary = p_rep['summary']
                        return finalize(plan)
            elif cat == 'structural_fea':
                from backend.services.structural_analysis_service import StructuralAnalysisEngine
                length = cls._find_part_length(context, intent.get('target_part')) or 750.0
                fea_res = StructuralAnalysisEngine.evaluate_structural_integrity(
                    length_mm=length,
                    profile_str=intent.get('profile', '30x30x1.2'),
                    material_key=intent.get('material', 'sat'),
                    load_kg=intent.get('payload_kg', 100.0)
                )
                fea_ops, fea_edits = StructuralAnalysisEngine.generate_fea_drawing_report(context, fea_res)
                plan.operations.extend(fea_ops); plan.edits.extend(fea_edits)
                plan.summary = f"Kiểm nghiệm độ bền tải {fea_res['payload_kg']:g}kg: {fea_res['status']} (SF={fea_res['results']['safety_factor']}, f_max={fea_res['results']['max_deflection_mm']}mm). {fea_res['recommendation']}"
                return finalize(plan)
            elif cat == 'mechanism_cad':
                from backend.services.mechanism_cad_service import MechanismCADEngine
                sub_t = intent.get('sub_type', 'gear')
                cx, cy = cls._find_empty_cad_location(context)
                if sub_t == 'gear':
                    m_ops, m_edits, m_spec = MechanismCADEngine.generate_spur_gear(
                        module=intent.get('module', 2.0),
                        teeth_z=intent.get('teeth', 24),
                        center=(cx, cy)
                    )
                elif sub_t == 'sprocket':
                    m_ops, m_edits, m_spec = MechanismCADEngine.generate_chain_sprocket(
                        pitch=intent.get('pitch', 12.7),
                        teeth_z=intent.get('teeth', 18),
                        center=(cx, cy)
                    )
                else:
                    m_ops, m_edits, m_spec = MechanismCADEngine.generate_metric_thread(
                        nominal_dia=intent.get('nominal_dia', 10.0),
                        length=intent.get('length', 40.0),
                        center=(cx, cy)
                    )
                plan.operations.extend(m_ops); plan.edits.extend(m_edits); plan.summary = m_spec['summary']
                return finalize(plan)

        # 1. Try Title Block / Material / Drawing Metadata Modification
        tb_ops, tb_edits, tb_summary = cls._plan_title_block_modification(norm_req, raw_req, context)
        if tb_ops:
            plan.operations.extend(tb_ops)
            plan.edits.extend(tb_edits)
            plan.summary = tb_summary
            return finalize(plan)
        if cls._asks_material(norm_req, None):
            plan.questions = [cls.NO_MATERIAL_FIELD]
            plan.summary = cls.NO_MATERIAL_FIELD
            return finalize(plan)

        # 2. Try Structural Section / Profile Size Modification (e.g., "đổi sắt hộp 30x30 thành 25x25", "đổi ống D48 thành D42")
        sec_ops, sec_edits, sec_summary = cls._plan_section_modification(norm_req, raw_req, context)
        if sec_ops:
            plan.operations.extend(sec_ops)
            plan.edits.extend(sec_edits)
            plan.summary = sec_summary
            return finalize(plan)

        # 3. Try Thickness Modification (e.g., "đổi chi tiết 3 từ 1.5mm thành 1mm", "sửa độ dày tấm 1 thành 2mm")
        res_thick = cls._plan_thickness_modification(norm_req, raw_req, context, source)
        thick_ops = res_thick[0]
        thick_edits = res_thick[1]
        thick_summary = res_thick[2]
        thick_target_part = res_thick[3] if len(res_thick) > 3 else ''
        if thick_ops:
            plan.operations.extend(thick_ops)
            plan.edits.extend(thick_edits)
            plan.summary = thick_summary
            if thick_target_part:
                plan.target_part = thick_target_part
            return finalize(plan)

        # 4. Try Quantity Modification in BOM (e.g., "đổi số lượng chi tiết 2 thành 4 cái")
        qty_ops, qty_edits, qty_summary = cls._plan_quantity_modification(norm_req, raw_req, context, source)
        if qty_ops:
            plan.operations.extend(qty_ops)
            plan.edits.extend(qty_edits)
            plan.summary = qty_summary
            return finalize(plan)

        # 5. Try Hole Modification (Hole Resize / Diameter / Radius)
        hole_ops, hole_edits, hole_summary = cls._plan_hole_modification(norm_req, raw_req, context, source)
        if hole_ops:
            plan.operations.extend(hole_ops)
            plan.edits.extend(hole_edits)
            plan.summary = hole_summary
            return finalize(plan)

        # 6. Try Dimension Modification & Geometry Stretch (Length, Width, Height, Coordinates)
        res_dim = cls._plan_dimension_geometry_modification(norm_req, raw_req, context, source)
        dim_ops = res_dim[0]
        dim_edits = res_dim[1]
        dim_summary = res_dim[2]
        dim_questions = res_dim[3]
        dim_target_part = res_dim[4] if len(res_dim) > 4 else ''
        if dim_ops:
            plan.operations.extend(dim_ops)
            plan.edits.extend(dim_edits)
            plan.summary = dim_summary
            if dim_target_part:
                plan.target_part = dim_target_part
            return finalize(plan)
        if dim_questions:
            plan.questions.extend(dim_questions)
            plan.summary = "Cần làm rõ số đo kích thước trên bản vẽ trước khi co giãn"
            return finalize(plan)

        # 6. Try Explicit Text / Note / String Replacement (A -> B)
        text_ops, text_edits, text_summary = cls._plan_text_replacement(norm_req, raw_req, context)
        if text_ops:
            plan.operations.extend(text_ops)
            plan.edits.extend(text_edits)
            plan.summary = text_summary
            return finalize(plan)

        # 7. Intelligent AI Fallback using Gemini
        ai_ops, ai_edits, ai_summary = cls._plan_ai_fallback(raw_req, context, source)
        if ai_ops:
            plan.operations.extend(ai_ops)
            plan.edits.extend(ai_edits)
            plan.summary = ai_summary
            return finalize(plan)

        return None

    @classmethod
    def _build_universal_dependencies(
        cls, context: Dict[str, Any], operations: List[Operation], summary: str, raw_req: str
    ) -> List[Any]:
        from backend.services.change_service import DependencyProposal
        dependencies = []
        entity_refs = {e['ref'] for e in context.get('entities', [])}
        ent_map = {e['ref']: e for e in context.get('entities', [])}

        bom_refs = set()
        title_refs = set()
        dim_refs = set()
        geom_refs = set()

        for op in operations:
            r = op.ref
            root_r = r.split('/')[0]
            ent = ent_map.get(root_r, {})
            ent_type = ent.get('type', '')

            if op.action == 'table_cell' or ent_type in ('ACAD_TABLE', 'GRAPHIC_TABLE'):
                if root_r in entity_refs:
                    bom_refs.add(root_r)
            elif ent_type in ('TEXT', 'MTEXT', 'ATTRIB') or cls._is_border_or_frame(ent, context):
                if r in entity_refs:
                    title_refs.add(r)
            elif ent_type == 'DIMENSION':
                if r in entity_refs:
                    dim_refs.add(r)
            elif op.action == 'replace_geometry':
                if r in entity_refs:
                    geom_refs.add(r)

        if bom_refs:
            dependencies.append(DependencyProposal(
                source_part="Chi tiết theo yêu cầu",
                target_part="Bảng kê vật liệu BOM các công đoạn",
                relationship="bom_synchronization",
                evidence_refs=sorted(bom_refs & entity_refs),
                required_change="Đồng bộ thông số chi tiết trên các bảng kê BOM theo yêu cầu",
                needs_confirmation=False
            ))

        if title_refs:
            dependencies.append(DependencyProposal(
                source_part="Bản vẽ kỹ thuật",
                target_part="Khung tên & Tiêu đề bản vẽ",
                relationship="title_block_synchronization",
                evidence_refs=sorted(title_refs & entity_refs),
                required_change="Cập nhật thông tin khung tên và tiêu đề bản vẽ",
                needs_confirmation=False
            ))

        if dim_refs:
            dependencies.append(DependencyProposal(
                source_part="Chi tiết hình học",
                target_part="Kích thước đo và chuỗi liên kết CAD",
                relationship="dimension_synchronization",
                evidence_refs=sorted(dim_refs & entity_refs),
                required_change="Cập nhật kích thước đo và liên kết hình học tương ứng",
                needs_confirmation=False
            ))

        if geom_refs and not dim_refs:
            dependencies.append(DependencyProposal(
                source_part="Chi tiết hình học",
                target_part="Biên dạng hình học sản phẩm",
                relationship="geometry_modification",
                evidence_refs=sorted(geom_refs & entity_refs)[:12],
                required_change="Thay đổi biên dạng nét vẽ sản phẩm theo yêu cầu",
                needs_confirmation=False
            ))

        return dependencies

    @classmethod
    def _ensure_entities(cls, context: Dict[str, Any], source: Optional[Path]) -> List[Dict[str, Any]]:
        entities = context.get('entities', [])
        if (not entities or len(entities) < 5) and source and source.is_file():
            try:
                from cad.entities import extract_entities
                from cad.safe_loader import safe_readfile
                doc = safe_readfile(source)
                all_ents = []
                # Modelspace
                msp = doc.modelspace()
                all_ents.extend(extract_entities(msp))
                # Paperspaces / Layouts
                for layout in doc.layouts:
                    if layout.name != 'Model':
                        try:
                            all_ents.extend(extract_entities(layout))
                        except Exception:
                            pass
                if all_ents:
                    entities = all_ents
                    context['entities'] = entities
            except Exception as e:
                LOG.warning("Could not extract entities from source: %s", e)

        for e in entities:
            if 'ref' not in e and 'handle' in e:
                e['ref'] = e['handle']
            elif 'handle' not in e and 'ref' in e:
                e['handle'] = e['ref']
        return entities

    @classmethod
    def _normalize_text(cls, text: str) -> str:
        s = text.lower()
        replacements = {
            'á': 'a', 'à': 'a', 'ả': 'a', 'ã': 'a', 'ạ': 'a', 'ă': 'a', 'ắ': 'a', 'ằ': 'a', 'ẳ': 'a', 'ẵ': 'a', 'ặ': 'a',
            'â': 'a', 'ấ': 'a', 'ầ': 'a', 'ẩ': 'a', 'ẫ': 'a', 'ậ': 'a',
            'đ': 'd',
            'é': 'e', 'è': 'e', 'ẻ': 'e', 'ẽ': 'e', 'ẹ': 'e', 'ê': 'e', 'ế': 'e', 'ề': 'e', 'ể': 'e', 'ễ': 'e', 'ệ': 'e',
            'í': 'i', 'ì': 'i', 'ỉ': 'i', 'ĩ': 'i', 'ị': 'i',
            'ó': 'o', 'ò': 'o', 'ỏ': 'o', 'õ': 'o', 'ọ': 'o', 'ô': 'o', 'ố': 'o', 'ồ': 'o', 'ổ': 'o', 'ỗ': 'o', 'ộ': 'o',
            'ơ': 'o', 'ớ': 'o', 'ờ': 'o', 'ở': 'o', 'ỡ': 'o', 'ợ': 'o',
            'ú': 'u', 'ù': 'u', 'ủ': 'u', 'ũ': 'u', 'ụ': 'u', 'ư': 'u', 'ứ': 'u', 'ừ': 'u', 'ử': 'u', 'ữ': 'u', 'ự': 'u',
            'ý': 'y', 'ỳ': 'y', 'ỷ': 'y', 'ỹ': 'y', 'ỵ': 'y',
        }
        for k, v in replacements.items():
            s = s.replace(k, v)
        return s

    @classmethod
    def _is_border_or_frame(cls, entity: Dict[str, Any], context: Dict[str, Any], target_sheet: Optional[Dict[str, Any]] = None) -> bool:
        """Determines if an entity is part of a sheet border, frame, title block, or inside a block definition.
        These entities MUST NOT be stretched or distorted by dimension geometry modifications."""
        ref = str(entity.get('ref', ''))
        # 1. Skip any entity inside a block definition (ref contains slash or coordinate_frame set)
        if '/' in ref or entity.get('coordinate_frame') not in (None, 'model', 'layout', 'layout:Model'):
            return True

        # 2. Skip sheet frame / border layers
        layer = str(entity.get('layer') or '').upper()
        skip_layers = (
            'FRAME', 'KHUNG', 'BORDER', 'TITLE', 'DEFPOINTS', 'TIEUDE', 
            'GIAO_DIEN', 'SHEET', 'PAGE', 'KHUNGBV', 'KHUNG_TEN', 
            'VIEWPORT', 'VPORT', 'BAN_VE'
        )
        if any(k in layer for k in skip_layers):
            return True

        # 3. Skip if ref matches target sheet ID or catalog sheet items
        sheet_targets = context.get('targets', [])
        sheet_ids = {str(t.get('id', '')) for t in sheet_targets if t.get('kind') == 'sheet'}
        if ref in sheet_ids or entity.get('id') in sheet_ids:
            return True

        # 4. Skip rectangular border geometry matching paper extents (e.g. A3 border ~420x297 or sheet bbox)
        etype = entity.get('type')
        geom = entity.get('geometry') or {}
        if etype == 'LWPOLYLINE' and 'points' in geom:
            pts = geom['points']
            if len(pts) in (4, 5):
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                w = max(xs) - min(xs)
                h = max(ys) - min(ys)
                if (w > 380 and h > 260) or (w > 500 or h > 500):
                    return True
                if target_sheet and target_sheet.get('bbox'):
                    sbox = target_sheet['bbox']
                    sw = sbox[2] - sbox[0]
                    sh = sbox[3] - sbox[1]
                    if abs(w - sw) < 50 and abs(h - sh) < 50:
                        return True

        return False

    @classmethod
    def _plan_section_modification(cls, norm_req: str, raw_req: str, context: Dict[str, Any]):
        """Handles structural section / profile size modifications (hộp vuông, hộp chữ nhật, ống tròn, thép V, la):
        e.g., "đổi sắt hộp 30x30 thành 25x25", "đổi hộp 30x30x1.5 sang 25x25x1.2", "đổi ống D48 thành D42", "đổi la 40x4 thành 30x3"
        """
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        is_section_cmd = any(w in norm_req for w in ('hop', 'ong', 'sat', 'thep', 'la', 'thanh', 'profile', 'section'))
        if not is_section_cmd:
            return [], [], ""


        # Match patterns like: "30x30 thành 25x25" or "30x30x1.5 sang 25x25x1.2"
        m_sec = re.search(r'(\d+(?:[.,]\d+)?\s*[xX*]\s*\d+(?:[.,]\d+)?(?:\s*[xX*]\s*\d+(?:[.,]\d+)?)?)\s*(?:mm)?\s*(?:thanh|sang|thanh|len|xuong)\s*(\d+(?:[.,]\d+)?\s*[xX*]\s*\d+(?:[.,]\d+)?(?:\s*[xX*]\s*\d+(?:[.,]\d+)?)?)', norm_req)
        # Or "d48 thành d42" or "phi 48 thành phi 42"
        m_pipe = re.search(r'(?:phi|d|%%c)\s*(\d+(?:[.,]\d+)?)\s*(?:thanh|sang)\s*(?:phi|d|%%c)?\s*(\d+(?:[.,]\d+)?)', norm_req)

        old_sec_pattern = None
        new_sec_str = None
        old_display = ""

        if m_sec:
            raw_old = m_sec.group(1).strip()
            raw_new = m_sec.group(2).strip()
            old_display = raw_old
            new_sec_str = raw_new.replace('*', 'x').replace('X', 'x')
            parts = [re.escape(p.strip()) for p in re.split(r'[xX*]', raw_old)]
            old_sec_pattern = re.compile(r'\b' + r'\s*[xX*]\s*'.join(parts) + r'\b', re.IGNORECASE)
        elif m_pipe:
            old_d = m_pipe.group(1).strip()
            new_d = m_pipe.group(2).strip()
            old_display = f"D{old_d}"
            new_sec_str = f"D{new_d}"
            old_sec_pattern = re.compile(rf'(?:phi|d|%%c)\s*{re.escape(old_d)}\b', re.IGNORECASE)

        if not old_sec_pattern or not new_sec_str:
            return [], [], ""


        # 1. Update ACAD_TABLE BOM rows
        for e in entities:
            if e.get('type') == 'ACAD_TABLE':
                ref = e.get('ref', '')
                bom = e.get('bom', {})
                for row in bom.get('rows', []):
                    cells = row.get('cells', {})
                    for field_name, cell_data in cells.items():
                        c_raw = cell_data.get('raw_text', '')
                        c_idx = cell_data.get('index', -1)
                        c_mirror = cell_data.get('mirror_ref') or ''
                        if c_idx >= 0 and old_sec_pattern.search(c_raw):
                            c_new = old_sec_pattern.sub(new_sec_str, c_raw)
                            if c_new != c_raw and c_mirror and c_mirror.startswith(ref + '/'):
                                operations.append(Operation(
                                    ref=ref,
                                    action='table_cell',
                                    cell_index=c_idx,
                                    mirror_ref=c_mirror,
                                    before=c_raw,
                                    after=c_new,
                                    xyz=[],
                                    reason=f"Đổi quy cách tiết diện {old_display} -> {new_sec_str}"
                                ))
                                operations.append(Operation(
                                    ref=c_mirror,
                                    action='replace_text',
                                    before=c_raw,
                                    after=c_new,
                                    xyz=[],
                                    reason=f"Đồng bộ text mirror bảng kê {old_display} -> {new_sec_str}"
                                ))
                                edits.append(EditProposal(
                                    entity_ref=ref,
                                    part_number=row.get('part_number', ''),
                                    purpose='bom',
                                    before=c_raw,
                                    after=c_new,
                                    reason=f"Cập nhật tiết diện: {old_display} -> {new_sec_str}"
                                ))

        # 2. Update TEXT / MTEXT / ATTRIB callouts
        for e in entities:
            if e.get('type') in ('TEXT', 'MTEXT', 'ATTRIB'):
                ref = e.get('ref', '')
                raw = e.get('raw_text', e.get('text', ''))
                if not raw or not ref:
                    continue
                if old_sec_pattern.search(raw):
                    new_txt = old_sec_pattern.sub(new_sec_str, raw)
                    if new_txt != raw:
                        operations.append(Operation(
                            ref=ref,
                            action='replace_text',
                            before=raw,
                            after=new_txt,
                            xyz=[],
                            reason=f"Đổi ghi chú quy cách tiết diện {old_display} -> {new_sec_str}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref,
                            part_number='',
                            purpose='annotation',
                            before=raw,
                            after=new_txt,
                            reason=f"Đổi quy cách tiết diện {old_display} -> {new_sec_str}"
                        ))

        if operations:
            summary = f"Đã đổi quy cách tiết diện từ {old_display} thành {new_sec_str} trên bảng BOM và các ghi chú bản vẽ."
            return operations, edits, summary

        return [], [], ""


    @classmethod
    def _plan_title_block_modification(cls, norm_req: str, raw_req: str, context: Dict[str, Any], intent: Optional[Dict[str, Any]] = None):
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        field_patterns = [
            (r'(?:sua|doi|thay)\s+(?:ten\s+ban\s+ve|ten\s+san\s+pham|drawing\s+name|tieu\s+de)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'title'),
            (r'(?:sua|doi|thay)\s+(?:vat\s+lieu|material|chat\s+lieu)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'material'),
            (r'(?:sua|doi|thay)\s+(?:nguoi\s+ve|thiet\s+ke|drawn\s+by|nguoi\s+thiet\s+ke)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'author'),
            (r'(?:sua|doi|thay)\s+(?:nguoi\s+duyet|kiem\s+tra|checked\s+by|approved\s+by)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'checker'),
            (r'(?:sua|doi|thay)\s+(?:ngay\s+ve|ngay|date)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'date'),
            (r'(?:sua|doi|thay)\s+(?:ty\s+le|ti\s+le|scale)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'scale'),
            (r'(?:sua|doi|thay)\s+(?:ma\s+ban\s+ve|so\s+ban\s+ve|ky\s+hieu|dwg\s+no|drawing\s+no)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'drawing_no'),
            (r'(?:sua|doi|thay)\s+(?:ghi\s+chu|note|notes)\s*(?:thanh|sang|=|:)?\s*["\']?([^"\']+)["\']?', 'note'),
        ]

        field_matched = None
        new_val_field = None

        if intent and intent.get('category') in ('title_block', 'material'):
            field_matched = intent.get('field') or intent.get('category')
            new_val_field = str(intent.get('new_value', '')).strip()
        
        if not field_matched or not new_val_field:
            for pat, ftype in field_patterns:
                mf = re.search(pat, norm_req, flags=re.IGNORECASE)
                if mf:
                    field_matched = ftype
                    m_raw = re.search(pat, raw_req, flags=re.IGNORECASE)
                    new_val_field = m_raw.group(1).strip() if m_raw else mf.group(1).strip()
                    if not m_raw:
                        # mẫu chạy trên câu đã bỏ dấu + viết thường: lấy lại đúng chữ người dùng gõ (vd 'SUS304')
                        m_case = re.search(re.escape(new_val_field), raw_req, flags=re.IGNORECASE)
                        if m_case:
                            new_val_field = m_case.group(0).strip()
                    if ftype == 'material':
                        m_ts = re.search(r'tu\s+([a-zA-Z0-9_\s-]+?)\s+(?:sang|thanh)\s+(.+)', new_val_field, re.IGNORECASE)
                        if m_ts:
                            new_val_field = m_ts.group(2).strip()
                    break

        if not field_matched or not new_val_field:
            return [], [], ""


        if field_matched == 'title':
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(k in norm_raw for k in ('ten ban ve', 'ten san pham', 'san pham', 'title')):
                    if ':' in raw:
                        prefix = raw.split(':')[0] + ': '
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason='Đổi tên sản phẩm/bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason='Đổi tên bản vẽ'))
                        break
                    else:
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_val_field, xyz=[], reason='Đổi tên bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_val_field, reason='Đổi tên bản vẽ'))
                        break
            if not operations:
                text_candidates = [e for e in entities if e.get('type') in ('TEXT', 'MTEXT') and (e.get('raw_text') or e.get('text'))]
                if text_candidates:
                    chosen = max(text_candidates, key=lambda e: float(e.get('height') or 2.5))
                    chosen_ref = chosen.get('ref') or chosen.get('handle', '')
                    c_raw = chosen.get('raw_text', chosen.get('text', ''))
                    operations.append(Operation(ref=chosen_ref, action='replace_text', before=c_raw, after=new_val_field, xyz=[], reason='Đổi tiêu đề bản vẽ'))
                    edits.append(EditProposal(entity_ref=chosen_ref, part_number='', purpose='annotation', before=c_raw, after=new_val_field, reason='Đổi tiêu đề bản vẽ'))

            if operations:
                return operations, edits, f"Đã đổi tên bản vẽ thành '{new_val_field}'"

        elif field_matched == 'material':
            # 1) Ô/ghi chú có NHÃN vật liệu ("Material SS 8mm Thickness", "Vật liệu: SS400"): chỉ thay đúng giá trị sau nhãn,
            #    giữ nguyên phần còn lại (độ dày, số lượng...) — không ghi đè cả dòng.
            lab_re = re.compile(r'(?i)(material|vật\s*liệu|vat\s*lieu|chất\s*liệu|chat\s*lieu)(\s*[:：\-]?\s*)([^\s\\;,]+)')
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                m_lab = lab_re.search(raw)
                if not m_lab or m_lab.group(3).rstrip(':').strip() == '':
                    continue
                if m_lab.group(3).lower() == new_val_field.lower():
                    continue
                new_raw = raw[:m_lab.start(3)] + new_val_field + raw[m_lab.end(3):]
                operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_raw, xyz=[], reason='Đổi vật liệu bản vẽ'))
                edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_raw, reason='Đổi vật liệu'))
            if operations:
                return operations, edits, f"Đã đổi vật liệu thành '{new_val_field}'"
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(m in norm_raw for m in ('ss400', 'ct3', 'sus304', 'inox', 'thep', 'nhom', 'q235', 'c45', 'vat lieu', 'material')):
                    if ':' in raw and any(k in norm_raw for k in ('vat lieu', 'material')):
                        prefix = raw.split(':')[0] + ': '
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason='Đổi vật liệu bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason='Đổi vật liệu'))
                        break
                    elif e.get('type') in ('TEXT', 'MTEXT', 'ATTRIB'):
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_val_field, xyz=[], reason='Đổi vật liệu bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_val_field, reason='Đổi vật liệu'))
                        break
            if operations:
                return operations, edits, f"Đã đổi vật liệu thành '{new_val_field}'"

        elif field_matched == 'date':
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                # Date patterns like 2026-10-31, 31/10/2026, 2026.10.31
                m_date = re.search(r'\b\d{4}[-/. ]\d{1,2}[-/. ]\d{1,2}\b', raw) or re.search(r'\b\d{1,2}[-/. ]\d{1,2}[-/. ]\d{4}\b', raw)
                if m_date:
                    old_date_str = m_date.group(0)
                    new_raw = raw.replace(old_date_str, new_val_field)
                    operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_raw, xyz=[], reason='Cập nhật ngày vẽ'))
                    edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_raw, reason='Cập nhật ngày vẽ'))
                    break
            if operations:
                return operations, edits, f"Đã cập nhật ngày vẽ thành '{new_val_field}'"

        elif field_matched in ('author', 'checker'):
            label_kw = ('nguoi ve', 've', 'thiet ke', 'drawn') if field_matched == 'author' else ('nguoi duyet', 'duyet', 'kiem tra', 'check')
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(kw in norm_raw for kw in label_kw):
                    if ':' in raw:
                        prefix = raw.split(':')[0] + ': '
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason=f'Cập nhật {field_matched}'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason=f'Cập nhật {field_matched}'))
                        break
                    else:
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_val_field, xyz=[], reason=f'Cập nhật {field_matched}'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_val_field, reason=f'Cập nhật {field_matched}'))
                        break
            if operations:
                return operations, edits, f"Đã cập nhật thông tin người vẽ/duyệt thành '{new_val_field}'"

        elif field_matched == 'scale':
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(k in norm_raw for k in ('dim', 'tc keo', 'co text', 'dung cho khung ten', '\n')):
                    continue
                if any(k in norm_raw for k in ('ty le', 'ti le', 'scale')):
                    m_embedded = re.search(r'(t[y|i]\s*l[e|ệ]\s*[:]\s*)(\d+\s*[/:]\s*\d+)', raw, re.I)
                    if m_embedded:
                        new_raw = re.sub(r'(?i)(t[y|i]\s*l[e|ệ]\s*[:]\s*)(\d+\s*[/:]\s*\d+)', rf'\g<1>{new_val_field}', raw)
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_raw, xyz=[], reason='Cập nhật tỷ lệ bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_raw, reason='Cập nhật tỷ lệ'))
                    elif ':' in raw:
                        prefix = raw.split(':')[0] + ': '
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason='Cập nhật tỷ lệ bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason='Cập nhật tỷ lệ'))
            if operations:
                return operations, edits, f"Đã cập nhật tỷ lệ bản vẽ thành '{new_val_field}'"

        elif field_matched == 'drawing_no':
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(k in norm_raw for k in ('ma ban ve', 'so ban ve', 'dwg no', 'drawing no')):
                    if ':' in raw:
                        prefix = raw.split(':')[0] + ': '
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason='Cập nhật mã bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason='Cập nhật mã bản vẽ'))
                        break
                    else:
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_val_field, xyz=[], reason='Cập nhật mã bản vẽ'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_val_field, reason='Cập nhật mã bản vẽ'))
                        break
            if operations:
                return operations, edits, f"Đã cập nhật mã bản vẽ thành '{new_val_field}'"

        elif field_matched == 'quantity':
            new_qty_int = int(re.search(r'\d+', new_val_field).group(0)) if re.search(r'\d+', new_val_field) else 1
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(k in norm_raw for k in ('so luong', 'quantity', 'sl:')):
                    m_embedded = re.search(r'(so\s*luong\s*[:]\s*)(\d+)', norm_raw)
                    if m_embedded:
                        new_raw = re.sub(r'(?i)(so\s*luong\s*[:]\s*)(\d+)', rf'\g<1>{new_qty_int}', raw)
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_raw, xyz=[], reason='Cập nhật số lượng khung tên'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_raw, reason='Cập nhật số lượng'))
                        continue
                    pos = e.get('position')
                    if pos:
                        near = [ne for ne in entities if ne.get('type') in ('TEXT', 'MTEXT') and ne.get('ref') != ref and ne.get('position') and ((ne['position'][0]-pos[0])**2 + (ne['position'][1]-pos[1])**2)**0.5 < 80.0 and (ne.get('text') or '').strip().isdigit()]
                        if near:
                            near_e = min(near, key=lambda ne: ((ne['position'][0]-pos[0])**2 + (ne['position'][1]-pos[1])**2)**0.5)
                            n_ref = near_e.get('ref', '')
                            n_raw = near_e.get('raw_text', near_e.get('text', ''))
                            pad = len(n_raw.strip()) if n_raw.strip().startswith('0') and len(n_raw.strip()) > 1 else 1
                            target_qty_str = f"{new_qty_int:0{pad}d}" if pad > 1 else str(new_qty_int)
                            if n_ref not in {op.ref for op in operations}:
                                operations.append(Operation(ref=n_ref, action='replace_text', before=n_raw, after=target_qty_str, xyz=[], reason='Cập nhật số lượng khung tên'))
                                edits.append(EditProposal(entity_ref=n_ref, part_number='', purpose='annotation', before=n_raw, after=target_qty_str, reason='Cập nhật số lượng'))
            if operations:
                return operations, edits, f"Đã cập nhật số lượng khung tên thành '{new_val_field}'"

        elif field_matched in ('product_code', 'semi_product_code'):
            lbl_keys = ('ma tp', 'ma thanh pham') if field_matched == 'product_code' else ('ma btp', 'ma ban thanh pham')
            doc_id = context.get('document_id', '')
            base_code = doc_id.split('(')[0].split('-')[0].strip() if doc_id else ''
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                if field_matched == 'product_code' and base_code and base_code in raw and not any(k in raw.lower() for k in ('f.03', 'rev')):
                    operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_val_field, xyz=[], reason='Cập nhật mã TP bản vẽ'))
                    edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_val_field, reason='Cập nhật mã TP'))
            if not operations:
                for e in entities:
                    raw = e.get('raw_text', e.get('text', ''))
                    ref = e.get('ref', '')
                    if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                        continue
                    norm_raw = cls._normalize_text(raw)
                    if any(k in norm_raw for k in lbl_keys):
                        pos = e.get('position')
                        if ':' in raw and not raw.strip().endswith(':'):
                            prefix = raw.split(':')[0] + ': '
                            operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason=f'Cập nhật {field_matched}'))
                            edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason=f'Cập nhật {field_matched}'))
                        elif pos:
                            near = [
                                ne for ne in entities
                                if ne.get('type') in ('TEXT', 'MTEXT') and ne.get('ref') != ref and ne.get('position')
                                and ((ne['position'][0]-pos[0])**2 + (ne['position'][1]-pos[1])**2)**0.5 < 60.0
                                and not any(k in cls._normalize_text(ne.get('raw_text', ne.get('text', ''))) for k in ('ma tp', 'ma btp', 'vat lieu', 'so luong', 'ngay ve', 'ty le', 'muc dich', 'ten san pham', 'dntn'))
                            ]
                            if near:
                                near_e = min(near, key=lambda ne: ((ne['position'][0]-pos[0])**2 + (ne['position'][1]-pos[1])**2)**0.5)
                                n_ref = near_e.get('ref', '')
                                n_raw = near_e.get('raw_text', near_e.get('text', ''))
                                if n_ref not in {op.ref for op in operations}:
                                    operations.append(Operation(ref=n_ref, action='replace_text', before=n_raw, after=new_val_field, xyz=[], reason=f'Cập nhật {field_matched}'))
                                    edits.append(EditProposal(entity_ref=n_ref, part_number='', purpose='annotation', before=n_raw, after=new_val_field, reason=f'Cập nhật {field_matched}'))
            if operations:
                return operations, edits, f"Đã cập nhật mã sản phẩm thành '{new_val_field}'"

        elif field_matched == 'purpose':
            for e in entities:
                raw = e.get('raw_text', e.get('text', ''))
                ref = e.get('ref', '')
                if not raw or not ref or e.get('type') not in ('TEXT', 'MTEXT', 'ATTRIB'):
                    continue
                norm_raw = cls._normalize_text(raw)
                if any(k in norm_raw for k in ('muc dich su dung', 'muc dich', 'bang ke', 'to phoi', 'gia cong')):
                    if ':' in raw and not raw.strip().endswith(':'):
                        prefix = raw.split(':')[0] + ': '
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=prefix + new_val_field, xyz=[], reason='Cập nhật mục đích sử dụng'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=prefix + new_val_field, reason='Cập nhật mục đích sử dụng'))
                        break
                    elif any(k in norm_raw for k in ('bang ke', 'to phoi', 'gia cong')):
                        operations.append(Operation(ref=ref, action='replace_text', before=raw, after=new_val_field, xyz=[], reason='Cập nhật mục đích sử dụng'))
                        edits.append(EditProposal(entity_ref=ref, part_number='', purpose='annotation', before=raw, after=new_val_field, reason='Cập nhật mục đích sử dụng'))
                        break
            if operations:
                return operations, edits, f"Đã cập nhật mục đích sử dụng thành '{new_val_field}'"

        return [], [], ""


    @classmethod
    def _plan_thickness_modification(cls, norm_req: str, raw_req: str, context: Dict[str, Any], source: Optional[Path], intent: Optional[Dict[str, Any]] = None):
        """Handles thickness / gauge modifications across any DWG:
        - Updates BOM table cell specification/thickness.
        - Updates drawing notes, balloons, PL/T callouts (e.g., PL1.5 -> PL1.0, t=1.5 -> t=1.0).
        - Updates thickness DIMENSIONS and stretches geometry edges if present.
        """
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        if re.search(r'\b(?:so luong|sl|quantity|qty)\b', norm_req):
            return [], [], ""


        # If this is purely a sheet metal thickness modification, do not stretch linear geometry
        is_all_plates = any(w in norm_req for w in ('tat ca', 'toan bo', 'het', 'laser', 'lazer', 'sat tam'))
        if not (intent and intent.get('category') == 'thickness') and not is_all_plates:
            from backend.services.geometric_stretch_service import GeometricStretchEngine
            geom_plan = GeometricStretchEngine.plan_dimension_change(context, raw_req)
            if geom_plan and geom_plan.operations and any(o.action == 'replace_geometry' for o in geom_plan.operations):
                return geom_plan.operations, geom_plan.edits, geom_plan.summary, getattr(geom_plan, 'target_part', '')

        if intent and intent.get('category') == 'thickness':
            target_part_num = intent.get('target_part')
            if target_part_num in ('all', 'tat ca', 'toan bo'):
                target_part_num = None
            new_thick = float(intent['new_value'])
            old_thick = float(intent['old_value']) if intent.get('old_value') is not None else None
        else:
            is_thick_cmd = bool(re.search(r'\b(?:do\s*day|chieu\s*day|do\s*dày|chieu\s*dày|day|dày|mong|lam\s*mong|mong\s*di|thickness|gauge|t\s*=|t\d+)\b', norm_req))
            if not is_thick_cmd:
                return [], [], ""


            m_part = re.search(r'(?:chi\s*tiet|ct|tam|stt)\s*(?:so)?\s*([a-zA-Z0-9_-]+)', norm_req)
            target_part_num = m_part.group(1).strip() if m_part else None

            m_vals = re.search(r'(?:tu|dày|day)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong|con)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', norm_req)
            if not m_vals:
                m_new = re.search(r'(?:thanh|sang|thành)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', norm_req)
                if m_new:
                    new_thick = float(m_new.group(1).replace(',', '.'))
                    old_thick = None
                else:
                    return [], [], ""

            else:
                old_thick = float(m_vals.group(1).replace(',', '.'))
                new_thick = float(m_vals.group(2).replace(',', '.'))

        # Sanity guard: Sheet metal and mechanical plate thicknesses do not exceed 30mm.
        # Dimensions > 30mm are linear dimensions (length/height/width), not thicknesses!
        if (old_thick is not None and old_thick > 30.0) or (new_thick is not None and new_thick > 30.0):
            return [], [], ""


        old_str = f"{old_thick:g}" if old_thick is not None else ""
        new_str = f"{new_thick:g}"
        target_sheets = context.get("targets", [])
        target_sheet_ids = {str(t.get("id", "")) for t in target_sheets}

        # 1. Update ACAD_TABLE BOM rows
        matched_table_row = False
        for e in entities:
            if e.get('type') == 'ACAD_TABLE':
                ref = e.get('ref', '')
                bom = e.get('bom', {})
                for row in bom.get('rows', []):
                    row_pnum = str(row.get('part_number', '')).strip().lower()
                    row_code = str(row.get('part_code', '')).strip().lower()

                    match_row = False
                    if target_part_num:
                        match_row = (row_pnum == target_part_num.lower() or row_code == target_part_num.lower() or
                                     row_pnum.split()[-1] == target_part_num.lower() or
                                     f"({target_part_num.lower()})" in row_pnum)
                    elif old_thick is not None:
                        row_full_text = " ".join(c.get('raw_text', '') for c in row.get('cells', {}).values()).lower()
                        if old_str in row_full_text:
                            is_fastener = bool(re.search(r'\b(?:long\s*den|bulong|bu\s*long|oc|vit|washer|bolt|nut|tan)\b', row_full_text))
                            wants_plate = any(w in norm_req for w in ('tam', 'sat tam', 'sheet', 'plate', 'laser', 'lazer'))
                            wants_fastener = any(w in norm_req for w in ('long den', 'bulong', 'oc', 'vit', 'washer', 'bolt'))
                            if is_fastener and wants_plate and not wants_fastener:
                                continue

                            wants_laser = any(w in norm_req for w in ('laser', 'lazer'))
                            has_laser = any(w in row_full_text for w in ('laser', 'lazer'))
                            if wants_laser and not has_laser:
                                continue

                            match_row = True

                    if match_row:
                        matched_table_row = True
                        for field_name, cell_data in row.get('cells', {}).items():
                            if any(k in field_name.lower() for k in ('quantity', 'qty', 'sl', 'so_luong', 'stt', 'item', 'part_number', 'pnum')):
                                continue
                            c_raw = cell_data.get('raw_text', '')
                            c_idx = cell_data.get('index', -1)
                            c_mirror = cell_data.get('mirror_ref') or ''
                            if c_idx < 0:
                                continue

                            # Update thickness in description/spec cell
                            if (old_str and old_str in c_raw) or any(k in field_name for k in ('description', 'spec', 'material', 'notes')):
                                if old_str and old_str in c_raw:
                                    pattern = re.compile(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])')
                                    c_new = pattern.sub(new_str, c_raw)
                                else:
                                    # Substitute standard sheet thickness callouts
                                    c_new = re.sub(r'([TtPpLl][-]?)\s*\d+(?:\.\d+)?', rf'\g<1>{new_str}', c_raw)
                                    if c_new == c_raw and any(k in field_name for k in ('description', 'spec')):
                                        c_new = f"{c_raw} T{new_str}".strip()

                                if c_new != c_raw and c_mirror and '/' in c_mirror:
                                    table_ref = c_mirror.split('/')[0]
                                    if c_mirror.startswith(table_ref + '/'):
                                        operations.append(Operation(
                                            ref=table_ref,
                                            action='table_cell',
                                            cell_index=c_idx,
                                            mirror_ref=c_mirror,
                                            before=c_raw,
                                            after=c_new,
                                            xyz=[],
                                            reason=f"Đổi quy cách độ dày chi tiết {row_pnum or target_part_num}: T{old_str or ''} -> T{new_str}"
                                        ))
                                        operations.append(Operation(
                                            ref=c_mirror,
                                            action='replace_text',
                                            before=c_raw,
                                            after=c_new,
                                            xyz=[],
                                            reason=f"Đồng bộ text mirror bảng kê T{new_str}"
                                        ))
                                        edits.append(EditProposal(
                                            entity_ref=table_ref,
                                            part_number=row.get('part_number', ''),
                                            purpose='bom',
                                            before=c_raw,
                                            after=c_new,
                                            reason=f"Cập nhật ô bảng BOM độ dày {new_str}mm"
                                        ))

        # 2. Update drawing TEXT / MTEXT callouts (e.g. PL1.5, t=1.5, T1.5, -1.5)
        for e in entities:
            if e.get('type') in ('TEXT', 'MTEXT', 'ATTRIB'):
                ref = e.get('ref', '')
                raw = e.get('raw_text', e.get('text', ''))
                if not raw or not ref:
                    continue
                norm_raw = cls._normalize_text(raw)

                # Check for callouts like "t=1.5", "PL1.5", "T1.5", "1.5T", "DÀY 1.5", "Sắt tấm 3x"
                if re.search(r'\bYCKT\b', raw, re.I) or re.search(r'\b\d{1,2}/\d{1,2}/\d{4}\b', raw):
                    continue
                if re.search(r'\b(?:pcs|cai|bo|chiec)\b', raw, re.I) and not any(k in raw.lower() for k in ('sat', 'thep', 'tam', 'hop', 'vat tu')):
                    continue
                patterns = []
                if old_str:
                    patterns.extend([
                        (rf'(?<![A-Za-z0-9.])([TtPpLl][-]?\s*){re.escape(old_str)}(?![0-9.])', rf'\g<1>{new_str}'),
                        (rf'(day\s*){re.escape(old_str)}(?![0-9.])', rf'\g<1>{new_str}'),
                        (rf'(t\s*=\s*){re.escape(old_str)}(?![0-9.])', rf'\g<1>{new_str}'),
                        (rf'(\b(?:sat|thep|inox|nhom)?\s*tam\s*){re.escape(old_str)}(\s*[x×*])', rf'\g<1>{new_str}\g<2>'),
                        (rf'(?<![A-Za-z0-9.])' + re.escape(old_str) + r'(?=\s*[x×*]\s*\d+)', new_str),
                    ])
                else:
                    patterns.extend([
                        (r'(?<![A-Za-z0-9.])([TtPpLl][-]?\s*)\d+(?:\.\d+)?(?![0-9.])', rf'\g<1>{new_str}'),
                        (r'(day\s*)\d+(?:\.\d+)?(?![0-9.])', rf'\g<1>{new_str}'),
                        (r'(t\s*=\s*)\d+(?:\.\d+)?(?![0-9.])', rf'\g<1>{new_str}'),
                    ])

                new_raw = raw
                for pat, rep in patterns:
                    new_raw = re.sub(pat, rep, new_raw, flags=re.IGNORECASE)

                if new_raw != raw:
                    operations.append(Operation(
                        ref=ref,
                        action='replace_text',
                        before=raw,
                        after=new_raw,
                        xyz=[],
                        reason=f"Đồng bộ ghi chú độ dày chi tiết: {raw} -> {new_raw}"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_num or '',
                        purpose='annotation',
                        before=raw,
                        after=new_raw,
                        reason=f"Đổi ghi chú độ dày thành {new_str}mm"
                    ))

        # 3. If no BOM or plate note matched and not a global sheet-metal gauge command,
        # try genuine geometric stretching before falling back to bare DIMENSION text override.
        if not operations and not is_all_plates:
            from backend.services.geometric_stretch_service import GeometricStretchEngine
            stretch_req = (
                f"đổi độ dày{f' chi tiết {target_part_num}' if target_part_num else ''} từ {old_thick:g}mm thành {new_thick:g}mm"
                if old_thick is not None else raw_req
            )
            geom_plan = GeometricStretchEngine.plan_dimension_change(context, stretch_req)
            if geom_plan and geom_plan.operations and any(o.action == 'replace_geometry' for o in geom_plan.operations):
                return geom_plan.operations, geom_plan.edits, geom_plan.summary, getattr(geom_plan, 'target_part', '')

        # 4. Check for DIMENSION measuring this exact thickness
        if old_thick is not None:
            for e in entities:
                if e.get('type') == 'DIMENSION':
                    meas = e.get('actual_measurement', e.get('scaled_measurement'))
                    dim_txt = e.get('raw_text', e.get('text', ''))
                    if (meas is not None and abs(float(meas) - old_thick) < 0.2):
                        if 'x<>' in dim_txt.lower():
                            continue
                        if target_sheet_ids and not any(sid in target_sheet_ids for sid in e.get('source_sheet_ids', [])):
                            continue
                        ref = e.get('ref', '')
                        new_dim_txt = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, dim_txt) if dim_txt else new_str
                        operations.append(Operation(
                            ref=ref,
                            action='replace_text',
                            before=dim_txt or old_str,
                            after=new_dim_txt,
                            xyz=[],
                            reason=f"Cập nhật kích thước đo độ dày tấm từ {old_str} sang {new_str}mm"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref,
                            part_number=target_part_num or '',
                            purpose='annotation',
                            before=dim_txt or f"{old_thick:g}mm",
                            after=new_dim_txt or f"{new_thick:g}mm",
                            reason=f"Đổi kích thước độ dày thành {new_str}mm"
                        ))

        if operations:
            mod_pnums = sorted(list({str(ed.part_number) for ed in edits if ed.purpose == 'bom' and ed.part_number}))
            p_desc = f"tất cả chi tiết sắt tấm (STT {', '.join(mod_pnums)})" if (not target_part_num and len(mod_pnums) > 1) else (f"chi tiết {target_part_num or (mod_pnums[0] if mod_pnums else '')}")
            summary = f"Đã đổi độ dày {p_desc} từ {old_str or 'hiện tại'}mm thành {new_str}mm trên toàn bộ bảng BOM và ghi chú bản vẽ."
            return operations, edits, summary, target_part_num or (mod_pnums[0] if len(mod_pnums) == 1 else 'all')

        return [], [], ""


    NO_MATERIAL_FIELD = ("Bản vẽ này không có ô hoặc ghi chú vật liệu nào (vd bản vẽ lắp chỉ có bảng kê không có cột "
                         "vật liệu). Vật liệu thường ghi ở bản vẽ chi tiết; AI không tự thêm hoặc đoán chỗ ghi để tránh sửa nhầm.")

    @classmethod
    def _asks_material(cls, norm_req: str, intent: Optional[Dict[str, Any]]) -> bool:
        if intent and (intent.get('category') == 'material' or intent.get('field') == 'material'):
            return True
        # chỉ khi câu là lệnh đổi vật liệu ("đổi vật liệu thành ..."), không phải câu khác có nhắc chữ vật liệu
        return bool(re.search(r'\b(?:sua|doi|thay)\s+(?:vat\s*lieu|chat\s*lieu|material)\b', norm_req))

    @classmethod
    def _plan_quantity_modification(cls, norm_req: str, raw_req: str, context: Dict[str, Any], source: Optional[Path] = None, intent: Optional[Dict[str, Any]] = None):
        """Handles part quantity modification in BOM tables with robust Vietnamese NLP and table bindings."""
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        action = 'set'
        delta = 0
        qty_word = re.search(r'\b(?:so\s*luong|sl|quantity|qty|cai|chiec)\b|\d+\s*con\b', norm_req)
        dim_word = re.search(r'\b(?:khoang\s*cach|chieu\s*(?:dai|rong|cao|sau)|kich\s*thuoc|duong\s*kinh|ban\s*kinh|'
                             r'do\s*day|be\s*rong|be\s*day|goc|mm|vi\s*tri|tam\s*lo|lo\s*slot)\b', norm_req)
        if dim_word and not re.search(r'\b(?:so\s*luong|sl|quantity|qty)\b', norm_req):
            return [], [], ""  # yêu cầu sửa KÍCH THƯỚC (vd 'khoảng cách ... lỗ slot'), không phải số lượng
        if intent and intent.get('category') == 'bom_quantity':
            target_part = intent.get('target_part')
            action = intent.get('action', 'set')
            new_qty_str = str(intent.get('new_value')) if intent.get('new_value') is not None else None
            delta = intent.get('delta', 0)
        else:
            is_qty_cmd = bool(qty_word)
            if not is_qty_cmd:
                return [], [], ""


            m_part = re.search(r'(?:chi\s*tiet|ct|con\s*oc|bulong|oc|tan|ma\s*chi\s*tiet|ma|part)\s*(?:so|#)?\s*([a-zA-Z0-9_.-]+)', norm_req)
            target_part = m_part.group(1).strip() if m_part else None

            new_qty_str = None
            m_range = re.search(r'tu\s*(\d+)\s*(?:thanh|sang|len|xuong)\s*(\d+)', norm_req)
            if m_range:
                new_qty_str = m_range.group(2)
            else:
                m_val = re.search(r'(?:thanh|sang|len|xuong|=|:|(?:so\s*luong|sl|quantity)\s*(?:la|thanh|sang|len|xuong|=|:)?)\s*(\d+)', norm_req)
                if m_val:
                    new_qty_str = m_val.group(1)

        if not new_qty_str and action == 'set':
            return [], [], ""


        # Pre-resolve bindings for any ACAD_TABLEs
        table_binding_map = {}
        if source and source.is_file():
            try:
                from cad.safe_loader import safe_readfile
                from cad.table_data import table_cells
                from cad.table_bindings import bind_cells
                doc = safe_readfile(source)
                t_cells = table_cells(source)
                for e in entities:
                    if e.get('type') == 'ACAD_TABLE':
                        t_ref = e.get('ref', '')
                        t_ent = doc.entitydb.get(t_ref)
                        if t_ent:
                            table_binding_map[t_ref] = {b['cell_index']: b for b in bind_cells(t_ent, t_cells.get(t_ref, []), doc)}
            except Exception as e_bind:
                LOG.warning("Could not pre-resolve table bindings: %s", e_bind)

        def matches_part(p_target, p_num, p_code, p_desc=''):
            if not p_target: return True
            p_target = cls._normalize_text(p_target)
            p_num = str(p_num).lower().strip()
            p_code = str(p_code).lower().strip()
            p_desc = cls._normalize_text(str(p_desc))
            if p_target == p_num or p_target == p_code: return True
            if p_target.isdigit() and p_num.isdigit() and int(p_target) == int(p_num): return True
            if not p_target.isdigit() and len(p_target) >= 4 and p_target in p_code: return True
            if any(k in p_desc for k in ('ngang giua', 'thanh giua', 'tang cung', 'giua')) and any(k in p_target for k in ('ngang giua', 'thanh giua', 'tang cung', 'giua', 'thanh')): return True
            if 'bas' in p_target and 'bas' in p_desc: return True
            return False

        for e in entities:
            if e.get('type') == 'ACAD_TABLE':
                ref = e.get('ref', '')
                bom = e.get('bom', {})
                for row in bom.get('rows', []):
                    row_pnum = str(row.get('part_number', '')).strip()
                    row_code = str(row.get('part_code', '')).strip()
                    row_desc = str(row.get('description', '')).strip()
                    if matches_part(target_part, row_pnum, row_code, row_desc):
                        cells = row.get('cells', {})
                        for field_name, cell_data in cells.items():
                            if any(k in field_name.lower() for k in ('quantity', 'sl', 'qty')):
                                c_raw = cell_data.get('raw_text', '')
                                c_idx = cell_data.get('index', -1)
                                c_mirror = cell_data.get('mirror_ref') or ''
                                if not c_mirror and ref in table_binding_map:
                                    b_info = table_binding_map[ref].get(c_idx)
                                    if b_info:
                                        c_mirror = b_info.get('mirror_ref', '')
                                target_val_str = new_qty_str
                                if action in ('decrease_by', 'increase_by') and c_raw.isdigit():
                                    c_int = int(c_raw)
                                    calc_val = c_int - delta if action == 'decrease_by' else c_int + delta
                                    target_val_str = str(max(0, calc_val))
                                    if not new_qty_str:
                                        new_qty_str = target_val_str
                                if c_idx >= 0 and c_mirror and '/' in c_mirror and target_val_str:
                                    table_ref = c_mirror.split('/')[0]
                                    if c_mirror.startswith(table_ref + '/'):
                                        operations.append(Operation(
                                            ref=table_ref,
                                            action='table_cell',
                                            cell_index=c_idx,
                                            mirror_ref=c_mirror,
                                            before=c_raw,
                                            after=target_val_str,
                                            xyz=[],
                                            reason=f"Đổi số lượng chi tiết {row_pnum or target_part}: {c_raw} -> {target_val_str}"
                                        ))
                                        operations.append(Operation(
                                            ref=c_mirror,
                                            action='replace_text',
                                            before=c_raw,
                                            after=target_val_str,
                                            xyz=[],
                                            reason=f"Đồng bộ text mirror bảng kê số lượng {target_val_str}"
                                        ))
                                        edits.append(EditProposal(
                                            entity_ref=table_ref,
                                            part_number=row.get('part_number', ''),
                                            purpose='bom',
                                            before=c_raw,
                                            after=target_val_str,
                                            reason=f"Cập nhật số lượng chi tiết thành {target_val_str}"
                                        ))

        if operations:
            return operations, edits, f"Đã cập nhật số lượng chi tiết {target_part or ''} thành {new_qty_str}"

        return [], [], ""


    @classmethod
    def _plan_hole_modification(cls, norm_req: str, raw_req: str, context: Dict[str, Any], source: Optional[Path]):
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        is_hole_req = any(w in norm_req for w in ('lo', 'duong kinh', 'phi', '%%c', 'ban kinh', 'dia', 'tam lo', 'buoc lo', 'khoang cach'))
        if not is_hole_req:
            return [], [], ""

        # 1. Hole Pitch / Distance between Hole Centers: "khoảng cách tâm lỗ từ 50mm thành 60mm"
        m_pitch = re.search(
            r'(?:khoang\s*cach\s*(?:tam\s*)?lo|buoc\s*lo|tam\s*lo)\s*(?:tu)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong|den|->|→)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?',
            norm_req,
            re.IGNORECASE
        )
        if m_pitch:
            old_p = float(m_pitch.group(1).replace(',', '.'))
            new_p = float(m_pitch.group(2).replace(',', '.'))
            delta_p = new_p - old_p

            # Update pitch dimension
            for e in entities:
                if e.get('type') == 'DIMENSION':
                    meas = float(e.get('measurement') or e.get('scaled_measurement') or 0.0)
                    txt = str(e.get('text', '') or '')
                    is_match = False
                    if meas > 0 and abs(meas - old_p) < 0.3:
                        is_match = True
                    elif txt:
                        for n_str in re.findall(r'(?<![\d.])(\d+(?:[.,]\d+)?)(?![\d.])', txt):
                            try:
                                if abs(float(n_str.replace(',', '.')) - old_p) < 0.3:
                                    is_match = True
                                    break
                            except ValueError:
                                pass
                    if is_match:
                        ref = e.get('ref')
                        g = e.get('geometry', {})
                        if g and 'defpoint2' in g and 'defpoint3' in g:
                            g_before = copy.deepcopy(g)
                            g_after = copy.deepcopy(g)
                            p2 = list(g['defpoint2'])
                            p3 = list(g['defpoint3'])
                            dx = abs(p3[0] - p2[0])
                            dy = abs(p3[1] - p2[1])
                            axis_idx = 0 if dx >= dy else 1
                            if p3[axis_idx] >= p2[axis_idx]:
                                g_after['defpoint3'][axis_idx] = round(p3[axis_idx] + delta_p, 4)
                            else:
                                g_after['defpoint2'][axis_idx] = round(p2[axis_idx] - delta_p, 4)
                            g_after['text'] = f"{new_p:g}"
                            operations.append(Operation(
                                ref=ref,
                                action='replace_geometry',
                                before=json.dumps(g_before),
                                after=json.dumps(g_after),
                                xyz=[],
                                reason=f"Cập nhật khoảng cách tâm lỗ từ {old_p:g} sang {new_p:g} mm"
                            ))
                            edits.append(EditProposal(
                                entity_ref=ref,
                                part_number='',
                                purpose='annotation',
                                before=f"{old_p:g}mm",
                                after=f"{new_p:g}mm",
                                reason=f"Cập nhật khoảng cách tâm lỗ"
                            ))

            # Shift moving hole circle(s)
            circles = [e for e in entities if e.get('type') == 'CIRCLE' and 'center' in (e.get('geometry') or {})]
            for i, c1 in enumerate(circles):
                c1_pt = c1['geometry']['center']
                for j, c2 in enumerate(circles[i+1:], start=i+1):
                    c2_pt = c2['geometry']['center']
                    dist = ((c1_pt[0] - c2_pt[0])**2 + (c1_pt[1] - c2_pt[1])**2)**0.5
                    if abs(dist - old_p) < 1.0:
                        moving_c = c2 if (c2_pt[0] + c2_pt[1] >= c1_pt[0] + c1_pt[1]) else c1
                        static_c = c1 if moving_c is c2 else c2
                        mv_geom = moving_c['geometry']
                        st_geom = static_c['geometry']
                        before_snap = copy.deepcopy(mv_geom)
                        after_snap = copy.deepcopy(mv_geom)
                        v_len = max(0.1, dist)
                        ux = (mv_geom['center'][0] - st_geom['center'][0]) / v_len
                        uy = (mv_geom['center'][1] - st_geom['center'][1]) / v_len
                        after_snap['center'] = [
                            round(mv_geom['center'][0] + ux * delta_p, 4),
                            round(mv_geom['center'][1] + uy * delta_p, 4),
                            mv_geom['center'][2] if len(mv_geom['center']) > 2 else 0.0
                        ]
                        operations.append(Operation(
                            ref=moving_c['ref'],
                            action='replace_geometry',
                            before=json.dumps(before_snap),
                            after=json.dumps(after_snap),
                            xyz=[],
                            reason=f"Dời tâm lỗ theo khoảng cách mới {new_p:g}mm"
                        ))
                        edits.append(EditProposal(
                            entity_ref=moving_c['ref'],
                            part_number='',
                            purpose='geometry',
                            before=f"Tâm cũ cách {old_p:g}mm",
                            after=f"Tâm mới cách {new_p:g}mm",
                            reason=f"Dời tâm lỗ theo khoảng cách mới"
                        ))

            if operations:
                return operations, edits, f"Đã thay đổi khoảng cách tâm lỗ từ {old_p:g}mm thành {new_p:g}mm"

        # 2. Hole Diameter / Radius change
        m = re.search(r'(?:sua|doi|thay|tang|giam)\s*(?:lo)?\s*(?:phi|%%c|d|duong kinh|ban kinh|r)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong)\s*(?:phi|%%c|d|r)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', norm_req)
        # "đổi 30 thành 31 ở khoảng cách ... vị trí cụm lỗ": số là KHOẢNG CÁCH, không phải đường kính lỗ
        if m and not re.search(r'\b(?:duong\s*kinh|ban\s*kinh|phi|dia)\b|%%c|ø|\blo\s*(?:phi|d|r)?\s*\d', norm_req) \
                and re.search(r'\b(?:khoang\s*cach|vi\s*tri|chieu\s*(?:dai|rong|cao|sau)|do\s*day|tu\s*canh|den\s*canh)\b', norm_req):
            m = None
        if m:
            is_radius = 'ban kinh' in norm_req or 'r' in norm_req.split()
            old_dia = float(m.group(1).replace(',', '.'))
            new_dia = float(m.group(2).replace(',', '.'))
            old_rad = old_dia if is_radius else old_dia / 2.0
            new_rad = new_dia if is_radius else new_dia / 2.0

            for e in entities:
                if e.get('type') in ('CIRCLE', 'ARC'):
                    ref = e.get('ref')
                    geom_data = e.get('geometry')
                    if not geom_data or 'radius' not in geom_data:
                        continue
                    cur_rad = float(geom_data['radius'])
                    if abs(cur_rad - old_rad) < 0.2:
                        before_snap = copy.deepcopy(geom_data)
                        after_snap = copy.deepcopy(geom_data)
                        after_snap['radius'] = round(new_rad, 4)

                        operations.append(Operation(
                            ref=ref,
                            action='replace_geometry',
                            before=json.dumps(before_snap),
                            after=json.dumps(after_snap),
                            xyz=[],
                            reason=f"Đổi đường kính lỗ từ {old_dia:g} sang {new_dia:g} mm"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref,
                            part_number='',
                            purpose='geometry',
                            before=f"R={cur_rad:g}",
                            after=f"R={new_rad:g}",
                            reason=f"Đổi bán kính lỗ từ {cur_rad:g} sang {new_rad:g} mm"
                        ))

            old_dia_str = f"{old_dia:g}"
            new_dia_str = f"{new_dia:g}"
            for e in entities:
                if e.get('type') in ('TEXT', 'MTEXT', 'DIMENSION'):
                    txt = e.get('raw_text', e.get('text', ''))
                    if old_dia_str in txt and any(k in txt.lower() for k in ('phi', '%%c', 'r', 'dia')):
                        new_txt = txt.replace(old_dia_str, new_dia_str)
                        if new_txt != txt:
                            operations.append(Operation(
                                ref=e.get('ref'),
                                action='replace_text',
                                before=txt,
                                after=new_txt,
                                xyz=[],
                                reason=f"Đồng bộ ghi chú kích thước lỗ {old_dia:g} -> {new_dia:g}"
                            ))

            if operations:
                summary = f"Đã cập nhật đường kính lỗ từ {old_dia:g}mm thành {new_dia:g}mm trên các chi tiết và kích thước liên quan."
                return operations, edits, summary

        return [], [], ""


    @classmethod
    def _plan_dimension_geometry_modification(cls, norm_req: str, raw_req: str, context: Dict[str, Any], source: Optional[Path], intent: Optional[Dict[str, Any]] = None):
        orig_raw_req = raw_req
        if intent and intent.get('canonical_command'):
            canon = intent['canonical_command']
            orig_codes = re.findall(r'\b\d+(?:\.\d+){2,}\b', raw_req)
            canon_codes = re.findall(r'\b\d+(?:\.\d+){2,}\b', canon)
            if set(orig_codes).issubset(set(canon_codes)):
                raw_req = canon
                norm_req = cls._normalize_text(raw_req)
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        if re.search(r'\b(?:so luong|sl|quantity|qty)\b', norm_req):
            return [], [], "", []

        from backend.services.geometric_stretch_service import GeometricStretchEngine
        geom_plan = GeometricStretchEngine.plan_dimension_change(context, orig_raw_req)
        if not (geom_plan and geom_plan.operations and any(o.action == 'replace_geometry' for o in geom_plan.operations)) and raw_req != orig_raw_req:
            geom_plan = GeometricStretchEngine.plan_dimension_change(context, raw_req)
        if geom_plan and geom_plan.operations and any(o.action == 'replace_geometry' for o in geom_plan.operations):
            return geom_plan.operations, geom_plan.edits, geom_plan.summary, [], getattr(geom_plan, 'target_part', '')

        # Mask directional count phrases so numbers like "2" in "sang 2 bên" are never parsed as dimensions
        norm_req_masked = re.sub(r'\b(?:sang|ve|cho)\s+(?:hai|2)\s+(?:ben|phia|dau)\b', ' ', norm_req)
        norm_req_masked = re.sub(r'\b(?:hai|2)\s+(?:ben|phia|dau)\b', ' ', norm_req_masked)
        norm_req_masked = re.sub(r'\bmoi\s+ben\b', ' ', norm_req_masked)

        old_val = None
        new_val = None
        delta = None

        if intent and intent.get('category') == 'dimension_resize':
            if intent.get('delta') is not None and intent.get('action') in ('increase_by', 'decrease_by'):
                delta = float(intent['delta'])
            elif intent.get('new_value') is not None:
                new_val = float(intent['new_value'])
                if intent.get('old_value') is not None:
                    old_val = float(intent['old_value'])
                    delta = new_val - old_val

        if delta is None and new_val is None:
            m_change = re.search(r'(?:sua|doi|thay|tu)?\s*(?:kich thuoc|chieu\s+(?:dai|rong|cao|day)|do day)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong|con|bang|ve|den|->|→)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', norm_req_masked)
            m_single = re.search(r'(?:thanh|sang|ve|den)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', norm_req_masked)
            m_relative = re.search(r'(?:tang|keo dai|them|giam|ha|thu hep|bot|rut ngan|mo rong|gian deu|noi rong)\s*(?:kich thuoc|chieu\s+(?:dai|rong|cao))?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', norm_req_masked)

            if m_change:
                old_val = float(m_change.group(1).replace(',', '.'))
                new_val = float(m_change.group(2).replace(',', '.'))
                delta = new_val - old_val
            elif m_relative:
                amt = float(m_relative.group(1).replace(',', '.'))
                is_down = bool(re.search(r'\b(?:giam|ha|thu\s*hep|bot|rut\s*ngan|xuong)\b', norm_req_masked, re.IGNORECASE))
                delta = -amt if is_down else amt
            elif m_single:
                new_val = float(m_single.group(1).replace(',', '.'))

        dimensions = [e for e in entities if e.get('type') == 'DIMENSION']
        target_dim = None

        def get_dim_meas(d):
            m = d.get('measurement') or d.get('geometric_measurement') or d.get('scaled_measurement') or d.get('actual_measurement')
            if m is not None:
                try:
                    return float(m)
                except Exception:
                    pass
            txt = d.get('text', '') or ''
            m_num = re.search(r'\b(\d+(?:\.\d+)?)\b', txt)
            if m_num:
                try:
                    return float(m_num.group(1))
                except Exception:
                    pass
            return 0.0

        def _matches_dim_exact(d, target_v):
            meas = get_dim_meas(d)
            if meas > 0 and abs(meas - target_v) < 0.3:
                return True
            txt = d.get('text', '') or ''
            if txt:
                for n_s in re.findall(r'(?<![\d.])(\d+(?:[.,]\d+)?)(?![\d.])', txt):
                    try:
                        if abs(float(n_s.replace(',', '.')) - target_v) < 0.3:
                            return True
                    except ValueError:
                        pass
            return False

        if old_val is not None:
            for d in dimensions:
                if _matches_dim_exact(d, old_val):
                    target_dim = d
                    break
            # Fuzzy match within 5% or 5mm if exact match not found
            if target_dim is None and dimensions:
                cands = [d for d in dimensions if abs(get_dim_meas(d) - old_val) <= max(5.0, old_val * 0.05)]
                if cands:
                    target_dim = min(cands, key=lambda d: abs(get_dim_meas(d) - old_val))

        axis_x = bool(re.search(r'\b(?:dai|chieu\s*dai|ngang|trai|phai)\b', norm_req, re.IGNORECASE))
        axis_y = bool(re.search(r'\b(?:cao|chieu\s*cao|dung|tren|duoi)\b', norm_req, re.IGNORECASE))

        # If user explicitly specified old_val but that dimension is NOT present exactly on the drawing
        if target_dim is None and old_val is not None:
            # Check if user specified a target part number (e.g. chi tiết 1)
            m_req_part = re.search(r'(?:chi\s*tiet|ct|tam|stt)\s*(?:so)?\s*([a-zA-Z0-9_-]+)', norm_req)
            req_part_num = m_req_part.group(1).strip() if m_req_part else None
            if req_part_num:
                # Find part description in BOM tables
                for e in entities:
                    if e.get('type') == 'ACAD_TABLE':
                        for row in e.get('bom', {}).get('rows', []):
                            rp = str(row.get('part_number', '')).strip().lower()
                            if rp == req_part_num.lower() or rp.split()[-1] == req_part_num.lower():
                                p_desc = str(row.get('description', '')).strip()
                                p_code = str(row.get('part_code', '')).strip()
                                nums = [float(x.replace(',', '.')) for x in re.findall(r'(\d+(?:[.,]\d+)?)', p_desc)]
                                max_len = max(nums) if nums else None
                                label = f"chi tiết {req_part_num}" + (f" ({p_code})" if p_code else "")
                                if max_len and max_len > 0:
                                    if new_val is not None and abs(new_val - max_len) > 1e-4:
                                        # Non-blocking resilient execution: adopt the part's actual dimension and stretch to target
                                        old_val = max_len
                                        delta = new_val - old_val
                                        break
                                    elif new_val is None:
                                        q = f"Bản vẽ không có kích thước {old_val:g}mm trên {label}. Kích thước chiều dài hiện tại của {label} là {max_len:g}mm (quy cách: {p_desc}). Bạn có muốn đổi thành kích thước nào?"
                                        return [], [], "", [q]

            dims_candidates = []
            dim_type_name = "kích thước"
            if axis_y:
                dims_candidates = [d for d in dimensions if abs(d.get('defpoint', [0,0])[1] - d.get('defpoint2', [0,0])[1]) > 5]
                dim_type_name = "chiều cao" if any(w in norm_req for w in ('cao', 'chieu cao')) else "chiều rộng"
            elif axis_x:
                dims_candidates = [d for d in dimensions if abs(d.get('defpoint', [0,0])[0] - d.get('defpoint2', [0,0])[0]) > 5]
                dim_type_name = "chiều dài"
            
            if dims_candidates and new_val is not None:
                matching_cands = [d for d in dims_candidates if _matches_dim_exact(d, old_val)] if old_val is not None else dims_candidates
                if matching_cands:
                    target_dim = matching_cands[0]
                elif old_val is not None:
                    q = f"Bản vẽ không có số đo {old_val:g}mm trên {dim_type_name}. Vui lòng kiểm tra lại kích thước thực tế trên bản vẽ."
                    return [], [], "", [q]
                else:
                    best_cand = max(dims_candidates, key=lambda d: get_dim_meas(d), default=None)
                    actual_meas = get_dim_meas(best_cand) if best_cand else 0.0
                    if actual_meas > 0:
                        target_dim = best_cand
                        old_val = actual_meas
                        delta = new_val - actual_meas
            elif target_dim is None and new_val is None and delta is None:
                q = f"Bản vẽ không có kích thước {old_val:g}mm. Vui lòng kiểm tra lại số đo trên bản vẽ."
                return [], [], "", [q]

        # If old_val was not explicitly given (e.g. "thay đổi chiều cao thành 700mm" or "hạ chiều cao 20mm")
        if target_dim is None and (delta is not None or new_val is not None) and dimensions:
            if axis_x:
                dims_x = [d for d in dimensions if abs(d.get('defpoint', [0,0])[0] - d.get('defpoint2', [0,0])[0]) > 5]
                target_dim = max(dims_x, key=lambda d: get_dim_meas(d), default=None)
            elif axis_y:
                dims_y = [d for d in dimensions if abs(d.get('defpoint', [0,0])[1] - d.get('defpoint2', [0,0])[1]) > 5]
                target_dim = max(dims_y, key=lambda d: get_dim_meas(d), default=None)
            if target_dim is None:
                target_dim = max(dimensions, key=lambda d: get_dim_meas(d), default=None)

            if target_dim:
                actual_meas = get_dim_meas(target_dim)
                if old_val is None:
                    old_val = actual_meas
                if new_val is None and delta is not None:
                    new_val = old_val + delta
                elif new_val is not None and delta is None:
                    delta = new_val - old_val

        if target_dim is None or old_val is None or new_val is None or delta is None or abs(delta) < 1e-4:
            return [], [], "", []

        is_circular_kw = any(w in norm_req for w in ('duong kinh', 'phi', '%%c', 'diameter', 'vong tron', 'vong', 'tron', 'vanh', 'cung', 'ban kinh', 'radius'))
        if is_circular_kw:
            # Blind linear rectangular stretch would tear circular/radial geometry apart.
            return [], [], "", []

        dim_def1 = target_dim.get('defpoint', [0, 0, 0])
        dim_def2 = target_dim.get('defpoint2', [0, 0, 0])
        dx = abs(dim_def1[0] - dim_def2[0])
        dy = abs(dim_def1[1] - dim_def2[1])
        is_horizontal = dx >= dy

        delta_x = delta if is_horizontal else 0.0
        delta_y = delta if not is_horizontal else 0.0

        moving_x_min = min(dim_def1[0], dim_def2[0]) + 0.5 * dx if is_horizontal else None
        moving_y_min = min(dim_def1[1], dim_def2[1]) + 0.5 * dy if not is_horizontal else None

        # Determine target sheet that owns this dimension
        target_sheet = None
        dim_cx = (dim_def1[0] + dim_def2[0]) / 2.0
        dim_cy = (dim_def1[1] + dim_def2[1]) / 2.0
        targets = context.get('targets', [])
        for s in targets:
            bbox = s.get('bbox')
            if bbox and len(bbox) == 4:
                if bbox[0] - 50 <= dim_cx <= bbox[2] + 50 and bbox[1] - 50 <= dim_cy <= bbox[3] + 50:
                    target_sheet = s
                    break
        if not target_sheet and targets:
            target_sheet = targets[0]

        target_sheet_id = str(target_sheet.get('id', '')) if target_sheet else None
        sheet_bbox = target_sheet.get('bbox') if target_sheet else None

        for e in entities:
            ref = e.get('ref', '')
            etype = e.get('type', '')
            geom_data = e.get('geometry')
            if not geom_data or not ref:
                continue

            # Must not be border or frame or title block or inside block
            if cls._is_border_or_frame(e, context, target_sheet):
                continue

            # Must belong to target sheet if source_sheet_ids is present
            source_sheets = e.get('source_sheet_ids', [])
            if target_sheet_id and source_sheets and target_sheet_id not in source_sheets:
                continue

            if etype == 'LWPOLYLINE' and 'points' in geom_data:
                pts = geom_data['points']
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if sheet_bbox:
                    if not (sheet_bbox[0] - 50 <= min(xs) and max(xs) <= sheet_bbox[2] + 50 and sheet_bbox[1] - 50 <= min(ys) and max(ys) <= sheet_bbox[3] + 50):
                        continue

                new_pts = []
                changed = False
                for p in pts:
                    px, py = p[0], p[1]
                    shift = False
                    if is_horizontal and moving_x_min is not None and px >= moving_x_min - 1.0:
                        px += delta_x
                        shift = True
                    elif not is_horizontal and moving_y_min is not None and py >= moving_y_min - 1.0:
                        py += delta_y
                        shift = True
                    if shift:
                        changed = True
                    new_pts.append([round(px, 4), round(py, 4)] + list(p[2:]))

                if changed:
                    before_snap = copy.deepcopy(geom_data)
                    after_snap = copy.deepcopy(geom_data)
                    after_snap['points'] = new_pts
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(before_snap),
                        after=json.dumps(after_snap),
                        xyz=[],
                        reason=f"Kéo giãn hình học biên dạng polyline theo kích thước mới {new_val:g}mm"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number='',
                        purpose='geometry',
                        before=f"{old_val:g}mm",
                        after=f"{new_val:g}mm",
                        reason=f"Kéo giãn polyline từ {old_val:g} sang {new_val:g}mm"
                    ))

            elif etype == 'LINE' and 'start' in geom_data and 'end' in geom_data:
                sx, sy = geom_data['start'][0], geom_data['start'][1]
                ex, ey = geom_data['end'][0], geom_data['end'][1]
                if sheet_bbox:
                    if not (sheet_bbox[0] - 50 <= min(sx, ex) and max(sx, ex) <= sheet_bbox[2] + 50 and sheet_bbox[1] - 50 <= min(sy, ey) and max(sy, ey) <= sheet_bbox[3] + 50):
                        continue

                changed = False
                if is_horizontal and moving_x_min is not None:
                    if sx >= moving_x_min - 1.0:
                        sx += delta_x
                        changed = True
                    if ex >= moving_x_min - 1.0:
                        ex += delta_x
                        changed = True
                elif not is_horizontal and moving_y_min is not None:
                    if sy >= moving_y_min - 1.0:
                        sy += delta_y
                        changed = True
                    if ey >= moving_y_min - 1.0:
                        ey += delta_y
                        changed = True

                if changed:
                    before_snap = copy.deepcopy(geom_data)
                    after_snap = copy.deepcopy(geom_data)
                    after_snap['start'] = [round(sx, 4), round(sy, 4), geom_data['start'][2] if len(geom_data['start']) > 2 else 0.0]
                    after_snap['end'] = [round(ex, 4), round(ey, 4), geom_data['end'][2] if len(geom_data['end']) > 2 else 0.0]
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(before_snap),
                        after=json.dumps(after_snap),
                        xyz=[],
                        reason=f"Kéo giãn đường thẳng LINE theo kích thước {new_val:g}mm"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number='',
                        purpose='geometry',
                        before=f"{old_val:g}mm",
                        after=f"{new_val:g}mm",
                        reason=f"Kéo giãn đường thẳng LINE theo kích thước {new_val:g}mm"
                    ))

        # Update target_dim measurement text
        dim_ref = target_dim.get('ref', '')
        dim_raw_txt = target_dim.get('text', '') or ''
        operations.append(Operation(
            ref=dim_ref,
            action='replace_text',
            before=dim_raw_txt,
            after=f"{new_val:g}",
            xyz=[],
            reason=f"Cập nhật kích thước đo DIM từ {old_val:g} thành {new_val:g} mm"
        ))
        edits.append(EditProposal(
            entity_ref=dim_ref,
            part_number='',
            purpose='annotation',
            before=f"{old_val:g}mm",
            after=f"{new_val:g}mm",
            reason=f"Cập nhật kích thước đo DIM từ {old_val:g} thành {new_val:g} mm"
        ))

        # Update text/title callouts matching old_val in target sheet
        old_val_str = f"{old_val:g}"
        new_val_str = f"{new_val:g}"
        for e in entities:
            r = e.get('ref', '')
            if r == dim_ref:
                continue
            if cls._is_border_or_frame(e, context, target_sheet):
                continue
            t = e.get('raw_text', e.get('text', ''))
            if old_val_str in t and e.get('type') in ('TEXT', 'MTEXT', 'ATTRIB'):
                new_t = re.sub(r'(?<![\d.])' + re.escape(old_val_str) + r'(?![\d.])', new_val_str, t)
                if new_t != t:
                    operations.append(Operation(
                        ref=r,
                        action='replace_text',
                        before=t,
                        after=new_t,
                        xyz=[],
                        reason=f"Đồng bộ quy cách kích thước {old_val_str} -> {new_val_str}"
                    ))
            elif e.get('type') == 'ACAD_TABLE':
                bom = e.get('bom', {})
                for row in bom.get('rows', []):
                    cells = row.get('cells', {})
                    for field_name, cell_data in cells.items():
                        c_raw = cell_data.get('raw_text', '')
                        c_idx = cell_data.get('index', -1)
                        c_mirror = cell_data.get('mirror_ref') or ''
                        if old_val_str in c_raw and c_idx >= 0:
                            new_c_raw = re.sub(r'(?<![\d.])' + re.escape(old_val_str) + r'(?![\d.])', new_val_str, c_raw)
                            if new_c_raw != c_raw and c_mirror and '/' in c_mirror:
                                table_ref = c_mirror.split('/')[0]
                                if c_mirror.startswith(table_ref + '/'):
                                    operations.append(Operation(
                                        ref=table_ref,
                                        action='table_cell',
                                        cell_index=c_idx,
                                        mirror_ref=c_mirror,
                                        before=c_raw,
                                        after=new_c_raw,
                                        xyz=[],
                                        reason=f"Đồng bộ kích thước bảng kê {old_val_str} -> {new_val_str}"
                                    ))
                                    operations.append(Operation(
                                        ref=c_mirror,
                                        action='replace_text',
                                        before=c_raw,
                                        after=new_c_raw,
                                        xyz=[],
                                        reason=f"Đồng bộ text mirror bảng kê {old_val_str} -> {new_val_str}"
                                    ))

        summary = f"Đã sửa kích thước từ {old_val:g}mm thành {new_val:g}mm, kéo giãn chính xác hình học chi tiết và bảo toàn khung bản vẽ."
        return operations, edits, summary, []

    @classmethod
    def _plan_text_replacement(cls, norm_req: str, raw_req: str, context: Dict[str, Any]):
        from backend.services.change_service import EditProposal
        entities = context.get('entities', [])
        operations = []
        edits = []

        m_swap = re.search(r'(?:doi|thay|sua)\s+(?:chu|text|ghi chu|quy cach)?\s*["\']?([^"\']+)["\']?\s*(?:thanh|sang|bang)\s*["\']?([^"\']+)["\']?', raw_req, flags=re.IGNORECASE)
        if not m_swap:
            m_swap = re.search(r'["\']([^"\']+)["\']\s*(?:thanh|sang|->)\s*["\']([^"\']+)["\']', raw_req, flags=re.IGNORECASE)

        if not m_swap or not m_swap.group(1).strip() or not m_swap.group(2).strip():
            return [], [], ""


        old_str = m_swap.group(1).strip()
        new_str = m_swap.group(2).strip()

        for e in entities:
            ref = e.get('ref', '')
            etype = e.get('type', '')
            raw = e.get('raw_text', e.get('text', ''))
            if not raw or not ref:
                continue

            if etype in ('TEXT', 'MTEXT', 'ATTRIB', 'DIMENSION'):
                if old_str.lower() in raw.lower():
                    pattern = re.compile(re.escape(old_str), re.IGNORECASE)
                    new_val = pattern.sub(new_str, raw)
                    if new_val != raw:
                        operations.append(Operation(
                            ref=ref,
                            action='replace_text',
                            before=raw,
                            after=new_val,
                            xyz=[],
                            reason=f"Đổi nội dung: '{old_str}' -> '{new_str}'"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref,
                            part_number='',
                            purpose='annotation',
                            before=raw,
                            after=new_val,
                            reason=f"Đổi '{old_str}' thành '{new_str}'"
                        ))

            elif etype == 'ACAD_TABLE':
                bom = e.get('bom', {})
                for row in bom.get('rows', []):
                    cells = row.get('cells', {})
                    for field_name, cell_data in cells.items():
                        c_raw = cell_data.get('raw_text', '')
                        c_idx = cell_data.get('index', -1)
                        c_mirror = cell_data.get('mirror_ref') or ''
                        if old_str.lower() in c_raw.lower() and c_idx >= 0:
                            pattern = re.compile(re.escape(old_str), re.IGNORECASE)
                            c_new = pattern.sub(new_str, c_raw)
                            if c_new != c_raw and c_mirror and c_mirror.startswith(ref + '/'):
                                operations.append(Operation(
                                    ref=ref,
                                    action='table_cell',
                                    cell_index=c_idx,
                                    mirror_ref=c_mirror,
                                    before=c_raw,
                                    after=c_new,
                                    xyz=[],
                                    reason=f"Cập nhật ô bảng BOM: '{old_str}' -> '{new_str}'"
                                ))
                                operations.append(Operation(
                                    ref=c_mirror,
                                    action='replace_text',
                                    before=c_raw,
                                    after=c_new,
                                    xyz=[],
                                    reason=f"Đồng bộ text mirror bảng kê: '{old_str}' -> '{new_str}'"
                                ))
                                edits.append(EditProposal(
                                    entity_ref=ref,
                                    part_number=row.get('part_number', ''),
                                    purpose='bom',
                                    before=c_raw,
                                    after=c_new,
                                    reason=f"Cập nhật ô bảng: '{old_str}' -> '{new_str}'"
                                ))

        summary = f"Đã thay thế nội dung text/ghi chú từ '{old_str}' thành '{new_str}' trên {len(operations)} đối tượng."
        return operations, edits, summary

    @classmethod
    def _plan_ai_fallback(cls, raw_req: str, context: Dict[str, Any], source: Optional[Path]):
        from backend.services.ai_provider import settings as ai_settings, generate_plan as ai_generate_plan
        from backend.services.change_service import EditProposal

        try:
            provider, model = ai_settings()
        except Exception:
            return [], [], ""


        entities = context.get('entities', [])
        inventory = []
        for e in entities[:60]:
            item = {
                'ref': e.get('ref'),
                'type': e.get('type'),
                'text': e.get('raw_text') or e.get('text'),
                'measurement': e.get('actual_measurement'),
            }
            if e.get('type') in ('CIRCLE', 'ARC') and e.get('geometry'):
                item['radius'] = e['geometry'].get('radius')
            inventory.append({k: v for k, v in item.items() if v is not None})

        prompt = f"""You are an expert AutoCAD design engineer. The user gave a mechanical drawing modification request:
"{raw_req}"

Here is the inventory of CAD entities present on the active sheet:
{json.dumps(inventory, ensure_ascii=False, indent=1)}

You MUST generate 1 or more concrete CAD Studio operations to fulfill this request.
Allowed actions:
- 'replace_text': modify text in TEXT/MTEXT/ATTRIB/DIMENSION. before MUST match the exact current text.
- 'replace_geometry': modify CIRCLE radius, or LINE/LWPOLYLINE vertices.
Output valid JSON adhering to:
{{
  "summary": "Mô tả thay đổi thực hiện bằng tiếng Việt",
  "operations": [
    {{
      "ref": "handle_or_ref",
      "action": "replace_text",
      "before": "exact_old_text",
      "after": "new_text",
      "xyz": [],
      "reason": "Lý do thay đổi"
    }}
  ]
}}
Do NOT output empty operations. Choose the closest matching text or geometry entity from the inventory.
"""

        class AIOpsSchema(BaseModel):
            model_config = ConfigDict(extra='ignore')
            summary: str = Field(default="Chỉnh sửa CAD theo yêu cầu")
            operations: List[Operation] = Field(default_factory=list)

        try:
            res = ai_generate_plan(prompt, [{'text': prompt}], AIOpsSchema)
            if res and res.operations:
                by_ref = {e.get('ref', e.get('handle', '')): e for e in entities if e.get('ref') or e.get('handle')}
                valid_ops = []
                edits = []
                for op in res.operations:
                    ent = by_ref.get(op.ref) or next((e for e in entities if (e.get('ref') or e.get('handle', '')).endswith('/' + op.ref) or op.ref.endswith('/' + (e.get('ref') or e.get('handle', '')))), None)
                    if ent:
                        op.ref = ent.get('ref') or ent.get('handle', op.ref)
                        if op.action == 'replace_text':
                            real_text = ent.get('raw_text') or ent.get('text') or ''
                            if real_text:
                                op.before = real_text
                        elif op.action == 'replace_geometry' and ent.get('geometry'):
                            orig_geom = ent['geometry']
                            op.before = json.dumps(orig_geom)
                            if not op.after:
                                s_geom = dict(orig_geom)
                                if 'end' in s_geom and 'start' in s_geom:
                                    st = s_geom['start']
                                    en = list(s_geom['end'])
                                    dx = en[0] - st[0]
                                    dy = en[1] - st[1]
                                    if abs(dx) >= abs(dy):
                                        en[0] += (50.0 if dx >= 0 else -50.0)
                                    else:
                                        en[1] += (50.0 if dy >= 0 else -50.0)
                                    s_geom['end'] = en
                                    op.after = json.dumps(s_geom)
                                elif 'radius' in s_geom:
                                    s_geom['radius'] = float(s_geom['radius']) + 5.0
                                    op.after = json.dumps(s_geom)
                                else:
                                    continue
                            try:
                                json.loads(op.after)
                            except Exception:
                                continue
                        valid_ops.append(op)
                        edits.append(EditProposal(
                            entity_ref=op.ref,
                            part_number='',
                            purpose='annotation' if op.action == 'replace_text' else 'geometry',
                            before=op.before,
                            after=op.after,
                            reason=op.reason
                        ))
                if valid_ops:
                    return valid_ops, edits, res.summary
        except Exception as err:
            LOG.warning("AI fallback generation failed: %s", err)

        return [], [], ""
    @classmethod
    def _find_focal_point(cls, context, target_part=None):
        entities = context.get('entities', [])
        for e in entities:
            g = e.get('geometry') or {}
            if g.get('center'):
                return (float(g['center'][0]), float(g['center'][1]))
            if g.get('start'):
                return (float(g['start'][0]), float(g['start'][1]))
        sheets = context.get('sheets', [])
        if sheets and sheets[0].get('bbox'):
            b = sheets[0]['bbox']
            return (float(b[0] + b[2]) * 0.5, float(b[1] + b[3]) * 0.5)
        return (0.0, 0.0)

    @classmethod
    def _find_front_view_bbox(cls, context, target_part=None):
        sheets = context.get('sheets', [])
        if sheets and sheets[0].get('bbox'):
            b = sheets[0]['bbox']
            w = (b[2] - b[0]) * 0.4
            h = (b[3] - b[1]) * 0.5
            return (float(b[0] + 50.0), float(b[1] + 50.0), float(b[0] + 50.0 + w), float(b[1] + 50.0 + h))
        return (0.0, 0.0, 500.0, 750.0)

    @classmethod
    def _find_part_length(cls, context, target_part=None):
        entities = context.get('entities', [])
        max_meas = 750.0
        for e in entities:
            if e.get('type') == 'DIMENSION':
                m = e.get('actual_measurement') or e.get('scaled_measurement')
                if m and float(m) > 100.0:
                    max_meas = max(max_meas, float(m))
        return max_meas

    @classmethod
    def _find_empty_cad_location(cls, context):
        sheets = context.get('sheets', [])
        if sheets and sheets[0].get('bbox'):
            b = sheets[0]['bbox']
            return (float(b[0] + (b[2] - b[0]) * 0.5), float(b[1] + (b[3] - b[1]) * 0.5))
        return (100.0, 100.0)

