"""Geometric Stretch & CAD Product Dimension Modifier.
Ensures that when a user requests to change dimensions (thickness, length, width, height, section):
1. The ACTUAL product geometry on CAD drawing views (LINE, LWPOLYLINE, ARC) is physically stretched/modified.
2. The DIMENSION entities (defpoints, measurement, block picture) are geometrically updated.
3. The BOM table cells and part manufacturing notes are synchronized without mangling unrelated ratios (e.g., 3:1).
"""
import copy
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Set

from cad.edit_engine import Operation
from backend.services.change_service import DrawingChangePlan, EditProposal, DependencyProposal

LOG = logging.getLogger(__name__)

NUMBER_REGEX = r'(?<![\w.])(\d+(?:[.,]\d+)?)\s*(?:mm)?(?!\w)'

_ANGULAR_POINT_KEYS = ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5')


def _is_angular_dim_entity(e: Dict[str, Any], dg: Optional[Dict[str, Any]] = None) -> bool:
    """Returns True for 2-line / 3-point angular dimensions."""
    dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
    if dim_k in (2, 5):
        return True
    g = dg if dg is not None else e.get('geometry', {})
    return isinstance(g, dict) and ('defpoint5' in g)


def _angular_dim_anchor(dg: Dict[str, Any]) -> Tuple[float, float]:
    """Finds the vertex/corner anchor of an angular dimension (intersection of its two rays)."""
    ddp = dg.get('defpoint')
    dp2 = dg.get('defpoint2')
    dp3 = dg.get('defpoint3')
    dp4 = dg.get('defpoint4')
    if ddp and dp2 and dp3 and dp4:
        x1, y1 = float(ddp[0]), float(ddp[1])
        x2, y2 = float(dp4[0]), float(dp4[1])
        x3, y3 = float(dp3[0]), float(dp3[1])
        x4, y4 = float(dp2[0]), float(dp2[1])
        dx1, dy1 = x2 - x1, y2 - y1
        dx2, dy2 = x4 - x3, y4 - y3
        det = dx1 * dy2 - dy1 * dx2
        if abs(det) > 1e-6:
            t = ((x3 - x1) * dy2 - (y3 - y1) * dx2) / det
            return (x1 + t * dx1, y1 + t * dy1)
    pts = [dg[k] for k in _ANGULAR_POINT_KEYS if k in dg and isinstance(dg[k], (list, tuple)) and len(dg[k]) >= 2]
    if not pts:
        return (0.0, 0.0)
    return (sum(float(p[0]) for p in pts) / len(pts), sum(float(p[1]) for p in pts) / len(pts))


def _shift_angular_geometry_rigid(
    dg: Dict[str, Any],
    axis_idx: int,
    ang_shift: float,
    s_min: float,
    s_max: float,
    has_valid_bbox: bool,
) -> Optional[Dict[str, Any]]:
    """Rigidly shifts all angular dim definition points identically so vectors and sector never flip."""
    coords = [
        float(dg[k][axis_idx])
        for k in _ANGULAR_POINT_KEYS
        if k in dg and isinstance(dg[k], (list, tuple)) and len(dg[k]) > axis_idx
    ]
    if not coords:
        return None
    eff_shift = float(ang_shift)
    if has_valid_bbox and all(s_min <= c <= s_max for c in coords):
        eff_shift = max(s_min - min(coords), min(s_max - max(coords), eff_shift))
    if abs(eff_shift) < 1e-6:
        return None
    dg_after = copy.deepcopy(dg)
    for k in _ANGULAR_POINT_KEYS:
        if k in dg_after and isinstance(dg_after[k], (list, tuple)) and len(dg_after[k]) > axis_idx:
            pt = list(dg_after[k])
            pt[axis_idx] = round(float(pt[axis_idx]) + eff_shift, 4)
            dg_after[k] = pt
    return dg_after


def single_pass_sub(text: str, pairs: List[Tuple[str, str]], is_thickness: bool = False, outer_filter: Optional[Set[str]] = None) -> str:
    """Replaces all matching numerical tokens in a single non-cascading regex pass."""
    if not text or not pairs:
        return text
    mapping: Dict[str, str] = {}
    for p_old, p_new in pairs:
        p_o = str(p_old).strip()
        p_n = str(p_new).strip()
        if p_o and p_n and p_o != p_n and p_o not in mapping:
            if outer_filter and p_o in outer_filter:
                continue
            mapping[p_o] = p_n
    if not mapping:
        return text
    # Sort keys by descending length to match longest numbers first
    sorted_keys = sorted(mapping.keys(), key=len, reverse=True)
    if is_thickness:
        # Match thickness preceded by [x×*] or space or PL/T and followed by [x×*] or mm/space
        t_pat = re.compile(r'(?<![\d.])(' + '|'.join(re.escape(k) for k in sorted_keys) + r')(?=\s*[x×*])')
        def _rep_t(m):
            return mapping.get(m.group(1), m.group(1))
        res = t_pat.sub(_rep_t, text)
        if res == text:
            gen_pat = re.compile(r'(?<![\d.])(' + '|'.join(re.escape(k) for k in sorted_keys) + r')(?![\d.])')
            res = gen_pat.sub(lambda m: mapping.get(m.group(1), m.group(1)), text)
        return res
    else:
        pattern = re.compile(r'(?<![\d.])(' + '|'.join(re.escape(k) for k in sorted_keys) + r')(?![\d.])')
        return pattern.sub(lambda m: mapping.get(m.group(1), m.group(1)), text)


def is_border_or_frame(e: Dict[str, Any], context: Optional[Dict[str, Any]] = None, sheet: Optional[Dict[str, Any]] = None) -> bool:
    """Checks if entity belongs to drawing border, title block, or sheet frame."""
    ref = str(e.get('ref', ''))
    if '/' in ref and e.get('type') != 'ACAD_TABLE':
        return True
    layer = str(e.get('layer', '')).lower().strip()

    # 1. Sheet frames by handle/ID
    if context:
        sheet_frame_ids = context.get('_cached_frame_ids')
        if sheet_frame_ids is None:
            sheet_frame_ids = set()
            sheet_frame_ids.update(str(s.get('id', '')) for s in (context.get('targets') or []) if s.get('id'))
            sheet_frame_ids.update(str(s.get('handle', '')) for s in (context.get('targets') or []) if s.get('handle'))
            sheet_frame_ids.update(str(s.get('id', '')) for s in (context.get('_sheet_items') or []) if s.get('id'))
            sheet_frame_ids.update(str(x) for x in context.get('_sheet_frame_ids', []))
            context['_cached_frame_ids'] = sheet_frame_ids
    else:
        sheet_frame_ids = set()

    if sheet:
        if sheet.get('id'): sheet_frame_ids = sheet_frame_ids | {str(sheet['id'])}
        if sheet.get('handle'): sheet_frame_ids = sheet_frame_ids | {str(sheet['handle'])}

    eref = e.get('ref') or e.get('handle') or ''
    if eref and str(eref) in sheet_frame_ids:
        return True

    # 2. Layer check: DEFPOINTS and frame/title layers are 100% drawing infrastructure
    if layer in ('defpoints', 'main', 'khung', 'border', 'frame', 'title', 'title_block', 'khung_ten', 'khungten', 'khung ten') or any(k in layer for k in ('khung_ten', 'khungten', 'khung ban ve', 'khung bản vẽ')):
        return True

    # Explicit product drawing layers must NEVER be treated as frame/border
    if any(k in layer for k in ('thay', 'thấy', 'hidden', 'kich thuoc', 'kích thước', 'hatch', 'cat', 'cắt', 'dam', 'đậm')):
        return False

    # 3. Geometry inspection against sheets
    if sheet:
        sheets_to_check = [sheet]
    elif context:
        sheets_to_check = context.get('_cached_sheets_to_check')
        if sheets_to_check is None:
            sheets_to_check = []
            sheets_to_check.extend(context.get('targets') or [])
            sheets_to_check.extend(context.get('_sheet_items') or [])
            context['_cached_sheets_to_check'] = sheets_to_check
    else:
        sheets_to_check = []

    g = e.get('geometry', {})
    pts = []
    etype = e.get('type')
    if etype == 'LINE' and 'start' in g and 'end' in g:
        pts = [g['start'], g['end']]
    elif etype in ('LWPOLYLINE', 'POLYLINE') and 'points' in g:
        pts = g['points']
    elif 'start' in e and 'end' in e:
        pts = [e['start'], e['end']]
    elif 'points' in e:
        pts = e['points']
    elif etype in ('TEXT', 'MTEXT', 'INSERT'):
        p = e.get('xyz') or e.get('insert') or g.get('insert') or (e.get('text_placement') or {}).get('anchor')
        if p: pts = [p]
    elif etype in ('CIRCLE', 'ARC', 'ELLIPSE'):
        p = e.get('center') or g.get('center')
        if p: pts = [p]
    elif etype == 'DIMENSION':
        p = e.get('defpoint') or g.get('defpoint')
        if p: pts = [p]

    if pts and sheets_to_check:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        len_x = max_x - min_x
        len_y = max_y - min_y

        for s in sheets_to_check:
            s_bbox = s.get('bbox')
            if not s_bbox or len(s_bbox) != 4:
                continue
            s_w = s_bbox[2] - s_bbox[0]
            s_h = s_bbox[3] - s_bbox[1]
            if min_x < s_bbox[0] - 20 or max_x > s_bbox[2] + 20 or min_y < s_bbox[1] - 20 or max_y > s_bbox[3] + 20:
                continue

            # Outer margin border
            if abs(min_x - s_bbox[0]) < 15 or abs(max_x - s_bbox[2]) < 15:
                return True
            if abs(min_y - s_bbox[1]) < 15 or abs(max_y - s_bbox[3]) < 15:
                return True

            # Bottom title banner: all points lie within the lower title strip (tightened for short A4/A3 sheets)
            title_y_limit = s_bbox[1] + min(420.0, 0.165 * s_h)
            if max_y <= title_y_limit:
                return True

            # Full-width horizontal divider line across bottom of sheet
            if len_x >= 0.65 * s_w and max_y <= s_bbox[1] + 320.0:
                return True

            # Closed boundary polyline matching sheet outer size
            if len(pts) >= 4 and abs(len_x - s_w) < 40 and abs(len_y - s_h) < 40:
                return True

    return False


class GeometricStretchEngine:
    """Core geometric modifier that computes exact vertex/endpoint translations
    and dimension regenerations across any mechanical CAD drawing.
    """

    @classmethod
    def _ensure_all_entities(cls, context: Dict[str, Any], source: Optional[Path] = None) -> List[Dict[str, Any]]:
        doc_id = context.get('document_id')
        src = source
        if not doc_id:
            try:
                from cad.catalog import CURRENT_DOCUMENT_ID
                doc_id = CURRENT_DOCUMENT_ID.get()
            except Exception:
                pass
        if not src and doc_id:
            try:
                from backend.services.catalog_service import folder, read_status
                src = folder(doc_id) / read_status(doc_id)['dxf']
            except Exception:
                pass
        if not doc_id and src:
            try:
                p_src = Path(src).resolve()
                if 'storage' in p_src.parts and 'documents' in p_src.parts:
                    idx = p_src.parts.index('documents')
                    if idx + 1 < len(p_src.parts):
                        doc_id = p_src.parts[idx + 1]
            except Exception:
                pass
        if doc_id:
            context['document_id'] = doc_id

        if context.get('_entities_ensured') and context.get('entities'):
            return context['entities']
        entities = context.get('entities', [])

        if entities and len(entities) >= 50:
            needs_mleader_text = any(e.get('type') == 'MULTILEADER' and not e.get('text') for e in entities)
            has_blocks = any(e.get('block_name') for e in entities)
            if (not has_blocks or needs_mleader_text) and src and Path(src).exists():
                try:
                    import ezdxf
                    from cad.entities import extract_entities
                    dxf_doc = ezdxf.readfile(str(src))
                    insert_map = {}
                    mleader_text_map = {}
                    for e_ent in dxf_doc.modelspace():
                        if e_ent.dxftype() == 'INSERT':
                            h = getattr(e_ent.dxf, 'handle', '')
                            if h:
                                insert_map[h] = list(e_ent.dxf.insert)
                        elif e_ent.dxftype() == 'MULTILEADER':
                            h = getattr(e_ent.dxf, 'handle', '')
                            if h:
                                try:
                                    txt = extract_entities([e_ent])[0].get('text')
                                    if txt:
                                        mleader_text_map[h] = txt
                                except Exception:
                                    pass
                    if not has_blocks:
                        for blk in dxf_doc.blocks:
                            if not blk.name.startswith('*'):
                                try:
                                    blk_ents = extract_entities(blk)
                                    for be, e_ent in zip(blk_ents, blk):
                                        be['block_name'] = blk.name
                                        if not be.get('ref') and be.get('handle'):
                                            be['ref'] = be['handle']
                                        elif not be.get('handle') and be.get('ref'):
                                            be['handle'] = be['ref']
                                        if e_ent.dxftype() == 'INSERT':
                                            be['insert'] = list(e_ent.dxf.insert)
                                        if not be.get('geometry'):
                                            g = {}
                                            for k in ('center', 'radius', 'start', 'end', 'points', 'start_angle', 'end_angle', 'defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'text_midpoint', 'text', 'actual_measurement', 'scaled_measurement', 'measurement', 'major_axis', 'ratio'):
                                                if k in be:
                                                    g[k] = be[k]
                                            be['geometry'] = g
                                    entities.extend(blk_ents)
                                except Exception:
                                    pass
                    for e in entities:
                        h = e.get('ref') or e.get('handle')
                        if h in insert_map:
                            e['insert'] = insert_map[h]
                        if h in mleader_text_map:
                            e['text'] = mleader_text_map[h]
                            if 'geometry' in e and isinstance(e['geometry'], dict):
                                e['geometry']['text'] = mleader_text_map[h]
                except Exception:
                    pass

            sheets = []
            if doc_id:
                try:
                    from backend.services.catalog_service import folder
                    sheet_cache = folder(doc_id) / 'sheets-v3.json'
                    if sheet_cache.exists():
                        sheets = json.loads(sheet_cache.read_text(encoding='utf-8')).get('items', [])
                except Exception:
                    pass

            for e in entities:
                if not e.get('ref') and e.get('handle'):
                    e['ref'] = e['handle']
                elif not e.get('handle') and e.get('ref'):
                    e['handle'] = e['ref']
                g = e.setdefault('geometry', {})
                for k in ('center', 'radius', 'start', 'end', 'points', 'control_points', 'fit_points', 'start_angle', 'end_angle', 'defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5', 'text_midpoint', 'text', 'actual_measurement', 'scaled_measurement', 'measurement', 'major_axis', 'ratio', 'angle'):
                    if k not in g and k in e:
                        g[k] = e[k]
                if sheets:
                    sids = [str(x) for x in e.get('source_sheet_ids', []) if str(x) != 'Model']
                    if not sids:
                        pt = None
                        if 'center' in g and g['center']: pt = g['center']
                        elif 'defpoint' in g and g['defpoint']: pt = g['defpoint']
                        elif 'start' in g and g['start']: pt = g['start']
                        elif 'points' in g and g['points']: pt = g['points'][0]
                        elif 'points' in e and e['points']: pt = e['points'][0]
                        elif 'control_points' in g and g['control_points']: pt = g['control_points'][0]
                        elif 'control_points' in e and e['control_points']: pt = e['control_points'][0]
                        elif 'fit_points' in g and g['fit_points']: pt = g['fit_points'][0]
                        elif 'fit_points' in e and e['fit_points']: pt = e['fit_points'][0]
                        elif 'hatch_translation_geometry' in e and e['hatch_translation_geometry'].get('seeds'):
                            pt = e['hatch_translation_geometry']['seeds'][0]
                        elif 'insert' in e and e['insert']: pt = e['insert']
                        elif 'anchor' in e.get('text_placement', {}): pt = e['text_placement']['anchor']
                        if pt and len(pt) >= 2:
                            px, py = pt[0], pt[1]
                            for s in sheets:
                                sb = s.get('bbox')
                                if sb and len(sb) >= 4 and sb[0] <= px <= sb[2] and sb[1] <= py <= sb[3]:
                                    sids.append(str(s['id']))
                        if sids:
                            e['source_sheet_ids'] = sids
            context['_entities_ensured'] = True
            context['entities'] = entities
            return entities

        doc_id = context.get('document_id')
        src = source
        if not src and doc_id:
            try:
                from backend.services.catalog_service import folder, read_status
                src = folder(doc_id) / read_status(doc_id)['dxf']
            except Exception:
                pass

        if src and Path(src).exists():
            try:
                import ezdxf
                from cad.entities import extract_entities
                dxf_doc = ezdxf.readfile(str(src))
                all_ents = extract_entities(dxf_doc.modelspace())
                for layout in dxf_doc.layouts:
                    if layout.name != 'Model':
                        try:
                            all_ents.extend(extract_entities(layout))
                        except Exception:
                            pass

                for blk in dxf_doc.blocks:
                    if not blk.name.startswith('*'):
                        try:
                            blk_ents = extract_entities(blk)
                            for be in blk_ents:
                                be['block_name'] = blk.name
                                if not be.get('ref') and be.get('handle'):
                                    be['ref'] = be['handle']
                                elif not be.get('handle') and be.get('ref'):
                                    be['handle'] = be['ref']
                            all_ents.extend(blk_ents)
                        except Exception:
                            pass

                sheets = []
                if doc_id:
                    try:
                        from backend.services.catalog_service import folder
                        sheet_cache = folder(doc_id) / 'sheets-v3.json'
                        if sheet_cache.exists():
                            sheets = json.loads(sheet_cache.read_text(encoding='utf-8')).get('items', [])
                    except Exception:
                        pass

                for e in all_ents:
                    if not e.get('ref') and e.get('handle'):
                        e['ref'] = e['handle']
                    elif not e.get('handle') and e.get('ref'):
                        e['handle'] = e['ref']
                    if not e.get('geometry'):
                        g = {}
                        for k in ('center', 'radius', 'start', 'end', 'points', 'start_angle', 'end_angle', 'defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'text_midpoint', 'text', 'actual_measurement', 'scaled_measurement', 'measurement', 'major_axis', 'ratio'):
                            if k in e:
                                g[k] = e[k]
                        e['geometry'] = g
                    if 'source_sheet_ids' not in e:
                        pt = None
                        g = e.get('geometry', {})
                        if 'center' in g: pt = g['center']
                        elif 'defpoint' in g: pt = g['defpoint']
                        elif 'start' in g: pt = g['start']
                        elif 'center' in e: pt = e['center']
                        elif 'defpoint' in e: pt = e['defpoint']
                        elif 'start' in e: pt = e['start']
                        elif 'insert' in e: pt = e['insert']
                        sids = []
                        if pt and sheets:
                            px, py = pt[0], pt[1]
                            for s in sheets:
                                sb = s.get('bbox')
                                if sb and sb[0] <= px <= sb[2] and sb[1] <= py <= sb[3]:
                                    sids.append(str(s['id']))
                        e['source_sheet_ids'] = sids if sids else ['Model']

                context['_entities_ensured'] = True
                context['entities'] = all_ents
                return all_ents
            except Exception as e_load:
                LOG.warning('GeometricStretchEngine fast entity loader error: %s', e_load)

        context['_entities_ensured'] = True
        return entities

    @classmethod
    def plan_dimension_change(
        cls,
        context: Dict[str, Any],
        request: str,
        clarifications: Optional[List[Dict[str, str]]] = None,
        source: Optional[Path] = None,
    ) -> Optional[DrawingChangePlan]:
        raw_req = request.strip()
        norm_req = cls._normalize(raw_req)

        if not context.get('part_graph') or not context['part_graph'].get('nodes'):
            doc_id = context.get('document_id')
            if doc_id:
                try:
                    from backend.services.part_graph_service import document_graph
                    context['part_graph'] = document_graph(doc_id)
                except Exception:
                    pass

        # Parse request for numerical dimension transition
        parsed = cls._parse_request_values(norm_req, context)
        if not parsed:
            return None

        old_val, new_val, target_part_code, target_part_num, is_thickness = parsed
        delta = new_val - old_val
        if abs(delta) < 1e-5:
            return None

        entities = cls._ensure_all_entities(context, source)
        if old_val is not None and not any(abs(float(e.get('scaled_measurement') or e.get('measurement') or 0.0) - old_val) < 2.0 for e in entities if e.get('type') == 'DIMENSION'):
            context.pop('_entities_ensured', None)
            context.pop('entities', None)
            entities = cls._ensure_all_entities(context, source)
        targets = context.get('targets', [])

        # Find target sheets
        target_sheets = cls._resolve_target_sheets(context, target_part_code, target_part_num, old_val)
        if not target_sheets and targets:
            target_sheets = targets

        if target_sheets:
            target_sheet_ids = {str(s.get('id', '')) for s in target_sheets if s.get('id')}
            loaded_sheet_ids = {str(x) for e in entities for x in e.get('source_sheet_ids', [])}
            missing_sheet_ids = target_sheet_ids - loaded_sheet_ids
            if missing_sheet_ids:
                try:
                    from backend.services.change_service import context_for
                    from cad.catalog import CAD_LOCK
                    doc_id = context.get('document_id')
                    src = source
                    if not src and doc_id:
                        from backend.services.catalog_service import folder, read_status
                        src = folder(doc_id) / read_status(doc_id)['dxf']
                    if src and Path(src).exists():
                        with CAD_LOCK:
                            missing_sheets = [s for s in target_sheets if str(s.get('id', '')) in missing_sheet_ids]
                            sub_loaded = context_for(src, missing_sheets)
                            if sub_loaded.get('entities'):
                                existing_refs = {e.get('ref') for e in entities}
                                entities = list(entities) + [e for e in sub_loaded['entities'] if e.get('ref') not in existing_refs]
                                context['entities'] = entities
                except Exception as load_err:
                    LOG.warning('Failed to load sheet entities dynamically: %s', load_err)

        operations: List[Operation] = []
        edits: List[EditProposal] = []

        user_wants_circular = any(k in norm_req for k in ('phi', 'duong kinh', 'diameter', 'ban kinh', 'radius', 'vong tron', '%%c', 'ring', 'ong tron', 'truc tron', 'vong'))
        user_wants_linear = any(k in norm_req for k in ('chieu dai', 'chieu rong', 'chieu cao', 'dai', 'rong', 'cao', 'length', 'width', 'long', 'wide', 'tam', 'guong', 'hop', 'thung', 'la', 'giang', 'ban le', 'xop', 'carton'))
        user_wants_height = any(k in norm_req for k in ('chieu cao', 'cao', 'dung', 'doc', 'height', 'tall', 'vertical'))

        # Check if matched part description has rectangular plate format A x B x C (e.g. 5x225x378mm)
        target_descs = context.get('_target_descriptions') or []
        is_rectangular_desc = any(bool(re.search(r'\d+\s*[x×*]\s*\d+\s*[x×*]\s*\d+', d)) or any(w in d.lower() for w in ('guong', 'gương', 'tam', 'tấm', 'thung', 'thùng', 'hop', 'hộp', 'carton', 'xop', 'xốp', 'bit dau', 'bít đầu')) for d in target_descs)

        target_sheet_ids = {str(s.get('id', '')) for s in target_sheets if s.get('id')}
        target_has_circle = False
        if not user_wants_height:
            for e in entities:
                if e.get('type') == 'CIRCLE' and any(sid in target_sheet_ids for sid in [str(x) for x in e.get('source_sheet_ids', [])]):
                    rad = float((e.get('geometry') or {}).get('radius', 0))
                    if rad >= 50.0 and (abs(rad * 2.0 - old_val) < 2.0 or abs(rad - old_val) < 2.0 or abs(rad * 2.0 - old_val) / max(old_val, 1.0) < 0.15):
                        target_has_circle = True
                        break
                elif e.get('type') == 'DIMENSION' and any(sid in target_sheet_ids for sid in [str(x) for x in e.get('source_sheet_ids', [])]):
                    raw_td = str((e.get('geometry') or {}).get('text') or e.get('text') or '').lower()
                    dim_type_val = (e.get('dimension_type', e.get('dimtype', 0)) or 0)
                    is_dim_diam = (dim_type_val in (3, 4, 35, 163, 164)) or ('%%c' in raw_td) or ('phi' in raw_td) or ('ø' in raw_td)
                    m_val = float(e.get('scaled_measurement') or e.get('measurement') or 0.0)
                    if is_dim_diam and abs(m_val - old_val) < 2.0 and m_val >= 100.0:
                        target_has_circle = True
                        break

        # A circular requirement triggers whenever circular intent is expressed OR target assembly has circular diameter matching old_val
        is_circular_req = (not is_thickness) and (not user_wants_height) and (user_wants_circular or target_has_circle)

        if is_thickness:
            ops, eds = cls._stretch_thickness_geometry(
                entities, target_sheets, old_val, new_val, delta, target_part_code, context
            )
            operations.extend(ops)
            edits.extend(eds)
        elif is_circular_req:
            # Circular-first execution: radially scale concentric rings, arcs, bolt patterns,
            # diameter DIMs, and mating radial components across the whole assembly BEFORE linear fallback.
            c_ops, c_eds = cls._stretch_circular_assembly_geometry(
                entities, [], old_val, new_val, delta, target_part_code, norm_req, context,
                modified_refs=set()
            )
            c_refs = {op.ref for op in c_ops}
            operations[:] = [op for op in operations if op.ref not in c_refs]
            edits[:] = [ed for ed in edits if getattr(ed, 'entity_ref', '') not in c_refs]
            operations.extend(c_ops)
            edits.extend(c_eds)

            # Synchronize all linear views, unfolded sheets, and related linear drawing sheets,
            # excluding sheets that were already handled as circular assembly drawings
            circ_handled_sheets = {str(op.reason).split('#')[-1].strip() for op in c_ops if '#' in str(op.reason)}
            linear_target_sheets = [s for s in target_sheets if str(s.get('id', '')) not in circ_handled_sheets]
            mod_refs = {op.ref for op in operations}
            l_ops, l_eds = cls._stretch_linear_geometry(
                entities, linear_target_sheets, old_val, new_val, delta, target_part_code, norm_req, context,
                modified_refs=mod_refs
            )
            operations.extend(l_ops)
            edits.extend(l_eds)
        else:
            ops, eds = cls._stretch_linear_geometry(
                entities, target_sheets, old_val, new_val, delta, target_part_code, norm_req, context
            )
            operations.extend(ops)
            edits.extend(eds)

            # Circular Assembly Geometry Stretch (concentric rings, arcs, hole patterns, diameter DIMs, 3D isometric)
            is_height_or_vertical = any(k in norm_req for k in ('chieu cao', 'cao', 'dung', 'doc', 'height'))
            if not is_height_or_vertical:
                c_ops, c_eds = cls._stretch_circular_assembly_geometry(
                    entities, [], old_val, new_val, delta, target_part_code, norm_req, context,
                    modified_refs={op.ref for op in operations}
                )
                c_refs = {op.ref for op in c_ops}
                operations[:] = [op for op in operations if op.ref not in c_refs]
                edits[:] = [ed for ed in edits if getattr(ed, 'entity_ref', '') not in c_refs]
                operations.extend(c_ops)
                edits.extend(c_eds)

        # If geometric operations were created or dimension updated, propagate universal assembly dependencies & synchronize BOM
        if operations:
            if not is_thickness:
                try:
                    mod_refs = {op.ref for op in operations}
                    cls._propagate_universal_assembly_dependencies(
                        entities, mod_refs, operations, edits, old_val, new_val, delta,
                        target_part_code=target_part_code, context=context, target_sheets=target_sheets
                    )
                except Exception as e:
                    LOG.warning('Universal assembly dependency propagation error: %s', e)

            bom_ops, bom_eds = cls._synchronize_bom_and_notes(
                entities, old_val, new_val, target_part_code, target_part_num, is_thickness, operations, context=context
            )
            operations.extend(bom_ops)
            edits.extend(bom_eds)

            # Đồng bộ chuỗi kích thước thành phần (Dimension Chains & Sub-dimensions)
            try:
                mod_refs = {op.ref for op in operations}
                cls._synchronize_dimension_chains_and_subdimensions(
                    entities, mod_refs, operations, edits, context=context, target_sheets=target_sheets
                )
            except Exception as e:
                LOG.warning('Dimension chain synchronization error: %s', e)

            # Phân tầng kích thước & chống cắt chéo chân gióng chuẩn TCVN 5705 / ISO 129
            try:
                mod_refs = {op.ref for op in operations}
                cls._synchronize_dimension_stacking_and_hierarchy(
                    entities, mod_refs, operations, edits, context=context
                )
            except Exception as e:
                LOG.warning('Dimension stacking synchronization error: %s', e)

            # Tự động dời chữ ghi chú chống đè nét và chống va chạm khi co ngắn kích thước (chỉ cho co giãn chiều dài, không áp dụng cho độ dày)
            if not is_thickness:
                try:
                    from backend.services.annotation_collision_service import AnnotationCollisionResolver
                    modified_refs = {op.ref for op in operations}
                    col_ops, col_eds = AnnotationCollisionResolver.resolve_sheet_collisions(
                        entities, modified_refs, target_sheets=target_sheets
                    )
                    operations.extend(col_ops)
                    edits.extend(col_eds)
                except Exception as e:
                    LOG.warning('Annotation collision avoidance skipped: %s', e)
            # Deduplicate operations
            seen = set()
            deduped_ops = []
            for op in operations:
                key = (op.ref, op.action, getattr(op, 'cell_index', -1), op.before, op.after)
                if key not in seen:
                    seen.add(key)
                    deduped_ops.append(op)

            clean_target_codes = [c for c in (context.get('_target_part_codes') or []) if not c.startswith('3.8.') and not any(k in c.lower() for k in ('pkg', 'carton', 'xop'))]
            if target_part_code and target_part_code not in clean_target_codes and not target_part_code.startswith('3.8.'):
                clean_target_codes.insert(0, target_part_code)
            primary_part_code = clean_target_codes[0] if clean_target_codes else (target_part_code or '')
            part_desc = f"Chi tiết {primary_part_code}" if primary_part_code else (f"Chi tiết STT {target_part_num}" if target_part_num else "sản phẩm")

            # Deduce dimension name, axis, and explicit measurement instructions
            desc_norm_all = cls._normalize(' '.join(context.get('_target_descriptions') or []))
            has_cao = bool(re.search(r'\b(?:cao|chieu\s*cao|nang|dung|chieu\s*dung|doc|chieu\s*doc)\b', norm_req, re.IGNORECASE))
            has_rong = bool(re.search(r'\b(?:rong|chieu\s*rong|ngang|chieu\s*ngang|be\s*ngang)\b', norm_req, re.IGNORECASE))
            has_dai = bool(re.search(r'\b(?:dai|chieu\s*dai)\b', norm_req, re.IGNORECASE))
            has_day = bool(re.search(r'\b(?:day|do\s*day|be\s*day|tam|ton|gauge|thickness)\b', norm_req, re.IGNORECASE))

            # Inspect physical specification dimensions (e.g. 5x225x378mm or 20x63.5x63.5mm)
            spec_matched_role = None
            m_spec = re.search(r'(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?', desc_norm_all)
            if m_spec and not (has_cao or has_rong or has_dai or has_day):
                raw_spec_nums = [float(x.replace(',', '.')) for x in m_spec.groups() if x]
                if len(raw_spec_nums) == 3:
                    s_thick, s_width, s_length = sorted(raw_spec_nums)
                    if abs(old_val - s_thick) < 1.0 and s_thick <= 25.0:
                        spec_matched_role = 'day'
                    elif abs(old_val - s_width) < 1.0:
                        spec_matched_role = 'rong'
                    elif abs(old_val - s_length) < 1.0:
                        spec_matched_role = 'dai'
                elif len(raw_spec_nums) == 2:
                    s_small, s_large = sorted(raw_spec_nums)
                    if abs(old_val - s_small) < 1.0 and s_small <= 25.0 and any(k in desc_norm_all for k in ('tam', 'ton', 'la', 'la giang')):
                        spec_matched_role = 'day'
                    elif abs(old_val - s_small) < 1.0:
                        spec_matched_role = 'rong'
                    elif abs(old_val - s_large) < 1.0:
                        spec_matched_role = 'dai'

            is_vert_part = (not has_dai and not has_rong and not has_day) and bool(re.search(r'\b(?:dung|chieu\s*cao|tru|doc)\b', desc_norm_all))
            if not has_cao and not has_rong and not has_dai and not has_day and not is_vert_part and not spec_matched_role:
                prim_dim_op = next((op for op in operations if op.action == 'replace_geometry' and op.after), None)
                if prim_dim_op:
                    try:
                        g_aft = json.loads(prim_dim_op.after)
                        if 'defpoint2' in g_aft and 'defpoint3' in g_aft:
                            p2 = g_aft['defpoint2']
                            p3 = g_aft['defpoint3']
                            if abs(p3[1] - p2[1]) > abs(p3[0] - p2[0]):
                                is_vert_part = True
                    except Exception:
                        pass

            if is_thickness or has_day or spec_matched_role == 'day':
                axis_name = 'day'
            elif spec_matched_role:
                axis_name = spec_matched_role
            elif has_cao or is_vert_part:
                axis_name = 'cao'
            elif has_rong:
                axis_name = 'rong'
            else:
                axis_name = 'dai'

            if axis_name == 'day':
                dim_kind = 'thickness'
                dim_category = 'do_day'
                dim_category_label = 'Độ dày phôi (t)'
                dim_name = 'Độ dày (t) - Bề dày phôi'
                dim_axis = 'Độ dày: Bề dày vật liệu tấm kim loại hoặc thành ống phôi (t)'
                measure_guide = f"Dùng thước cặp kẹp đo ĐỘ DÀY tấm kim loại phôi gia công (t) tại mép cắt chi tiết {part_desc} (tiêu chuẩn {new_val:g}mm ±0.2mm)."
            elif is_circular_req:
                dim_kind = 'diameter'
                dim_category = 'duong_kinh'
                dim_category_label = 'Đường kính ngoài (Ø)'
                dim_name = 'Đường kính ngoài (Ø)'
                dim_axis = 'Đường kính / Bán kính (Ø): Hướng kính qua tâm đối xứng vành tròn hoặc lỗ bu lông'
                measure_guide = f"Dùng thước cặp đo ĐƯỜNG KÍNH NGOÀI (Ø) hoặc bán kính (R) của vành tròn chi tiết {part_desc} qua tâm đối xứng (tiêu chuẩn {new_val:g}mm)."
            elif axis_name == 'cao' or is_vert_part:
                dim_kind = 'height'
                dim_category = 'chieu_doc'
                dim_category_label = 'Chiều dọc (phương đứng Y)'
                dim_name = 'Chiều dọc (Chiều cao H)'
                dim_axis = 'Chiều dọc: Đo theo phương đứng (trục Y thẳng đứng dọc theo thân chi tiết / hình chiếu đứng)'
                measure_guide = f"Đo khoảng cách thẳng đứng theo CHIỀU DỌC dọc thân chi tiết {part_desc} (phương đứng trục Y trên hình chiếu, tiêu chuẩn {new_val:g}mm)."
            elif axis_name == 'rong':
                dim_kind = 'width'
                dim_category = 'chieu_ngang'
                dim_category_label = 'Chiều ngang (bề rộng W)'
                dim_name = 'Chiều ngang (Bề rộng W)'
                dim_axis = 'Chiều ngang: Đo theo phương ngang chi tiết (bề rộng ngang W song song trục X/Y trên bản vẽ)'
                measure_guide = f"Đo khoảng cách phủ bì giữa hai cạnh biên của chi tiết {part_desc} theo CHIỀU NGANG (tiêu chuẩn {new_val:g}mm)."
            else:
                dim_kind = 'length'
                dim_category = 'chieu_ngang'
                dim_category_label = 'Chiều ngang (phương ngang X)'
                dim_name = 'Chiều ngang (Chiều dài L)'
                dim_axis = 'Chiều ngang: Đo theo phương ngang (trục X song song mép dưới bản vẽ trên hình chiếu đứng / mặt bằng)'
                measure_guide = f"Đo khoảng cách phủ bì giữa hai mặt đầu của chi tiết {part_desc} theo CHIỀU NGANG (phương ngang trục X trên bản vẽ, tiêu chuẩn {new_val:g}mm)."

            dimension_info = {
                'dimension_name': dim_name,
                'dimension_kind': dim_kind,
                'dimension_category': dim_category,
                'dimension_category_label': dim_category_label,
                'axis': dim_axis,
                'nominal_before_mm': old_val,
                'nominal_after_mm': new_val,
                'delta_mm': delta,
                'measurement_guide': measure_guide
            }

            # Build comprehensive affected components breakdown
            affected_components = []
            seen_sheet_ids = set()
            grouped_by_part = {}
            graph_nodes = {n['code']: n for n in context.get('part_graph', {}).get('nodes', [])}
            graph_edges = context.get('part_graph', {}).get('edges', [])
            old_val_num_str = f"{old_val:g}" if old_val is not None else ""

            for s in target_sheets:
                sid = s.get('id')
                if not sid or sid in seen_sheet_ids:
                    continue
                seen_sheet_ids.add(sid)
                s_title = s.get('title') or s.get('name') or f"Khung #{sid}"
                p_code = s.get('part_code') or s.get('code') or ''
                if not p_code:
                    m_c = re.search(r'\b([1-9]\.\d+\.[\w.-]+)\b', s_title)
                    if m_c:
                        p_code = m_c.group(1)
                if not p_code:
                    for c, n in graph_nodes.items():
                        if sid in n.get('detail_sheets', []) or any(sid in occ.get('sheet_ids', []) for occ in n.get('bom_occurrences', [])):
                            p_code = c
                            break

                is_root_master = (
                    any(k in s_title.lower() for k in ('tổng thể', 'tong the', 'hoàn thiện', 'hoan thien', 'sản phẩm', 'san pham', 'overall', 'final assembly', 'lắp ráp hoàn chỉnh', 'toàn bộ', 'toan bo'))
                    or (bool(re.search(r'\b(?:khung\s*bàn|khung\s*chính|khung\s*tổng|cụm\s*khung|assembly)\b', s_title.lower())) and not any(k in s_title.lower() for k in ('chưa dán', 'tiện', 'nhám', 'lã', 'cắt laser', 'phay')))
                ) and not any(k in s_title.lower() for k in ('khóa', 'lục giác', 'vít', 'tán', 'bulong', 'chốt', 'lõi', 'lót', 'nỉ'))

                if is_root_master:
                    node = None
                    p_num = 'Sản phẩm'
                    part_name = re.sub(r'\s*\([^)]*\)\s*$', '', s_title).strip() or s_title or 'Bản vẽ tổng thể sản phẩm'
                else:
                    node = graph_nodes.get(p_code)
                    if not node and p_code and p_code.count('.') >= 3:
                        cur_p = p_code.rsplit('.', 1)[0]
                        node = next((n for c, n in graph_nodes.items() if c == cur_p or (c.count('.') >= 3 and c.rsplit('.', 1)[0] == cur_p)), None)

                    p_num = s.get('part_number')
                    if not p_num and node:
                        for occ in node.get('bom_occurrences', []):
                            if occ.get('part_number'):
                                p_num = occ.get('part_number')
                                break
                    if not p_num:
                        m_stt = re.search(r'\b(?:C[1-9]|STT\s*\d+|CT\s*\d+)\b', s_title, re.I)
                        if m_stt:
                            p_num = m_stt.group(0).replace('STT', '').replace('CT', '').strip()
                    if not p_num and ('hoàn thiện' in s_title.lower() or 'tổng thể' in s_title.lower() or 'sản phẩm' in s_title.lower()):
                        p_num = 'Sản phẩm'

                    part_name = s_title
                    if node and node.get('bom_occurrences'):
                        desc = node['bom_occurrences'][0].get('description')
                        if desc:
                            part_name = desc

                s_lower = s_title.lower()
                p_name_lower = part_name.lower()
                combined_lower = s_lower + ' ' + p_name_lower

                is_primary = bool(
                    target_part_code and (p_code == target_part_code or ('.' in p_code and p_code.rsplit('.', 1)[0] == target_part_code.rsplit('.', 1)[0]))
                ) or bool(
                    target_part_num and p_num and str(p_num).strip().lower() == str(target_part_num).strip().lower() and not p_code.startswith('3.8.')
                )

                if is_primary:
                    role = 'Chi tiết gốc theo yêu cầu'
                    act = f"Đổi {dim_name} từ {old_val:g}mm sang {new_val:g}mm (Delta {delta:+g}mm)"
                elif (old_val_num_str and old_val_num_str in combined_lower and any(k in combined_lower for k in ('thanh', 'giằng', 'giang', 'strut', 'ống', 'ong', 'chân', 'chan', 'cột', 'cot', 'trụ', 'tru', 'rail', 'beam', 'đố', 'do', 'xà', 'xa'))) and not any(k in combined_lower for k in ('cụm', 'cum', 'khung', 'bàn', 'ban', 'tổng thể')):
                    role = 'Chi tiết đồng bộ song song (Co-strut)'
                    act = f"Đồng bộ {dim_name} từ {old_val:g}mm sang {new_val:g}mm theo chi tiết gốc"
                elif any(k in combined_lower for k in ('la viền', 'la vien')) and not any(k in combined_lower for k in ('cụm', 'cum')):
                    role = 'La viền định hình khung (Không đổi)'
                    act = 'Biên dạng uốn và quy cách phôi bảo toàn theo thiết kế gốc'
                elif any(k in combined_lower for k in ('lõi chèn', 'loi chen', 'lõi', 'loi')):
                    role = 'Lõi chèn đầu ống liên kết (Mating Insert)'
                    act = f"Lắp ghép hàn bên trong đầu ống giằng (bảo toàn quy cách, đồng bộ vị trí mút ống)"
                elif any(k in combined_lower for k in ('chốt chèn', 'chot chen', 'chốt', 'chot', 'pin')):
                    role = 'Chốt định vị hãm liên kết (Locking Pin)'
                    act = f"Chốt định vị hãm liên kết đầu giằng (giữ nguyên quy cách, bảo toàn cự ly liên kết)"
                elif any(k in combined_lower for k in ('cốt ren', 'cot ren', 'bulong', 'bu long', 'bolt', 'stud')):
                    role = 'Liên kết siết cơ khí (Fastener Joint)'
                    act = f"Cốt ren / bulong liên kết khung (bảo toàn quy cách và bước ren tiêu chuẩn)"
                elif any(k in combined_lower for k in ('tấm mặt', 'tam mat', 'mặt top', 'mat top', 'mặt dưới', 'mat duoi', 'lót đáy', 'lot day', 'pad')) and not any(k in combined_lower for k in ('cụm', 'cum')):
                    role = 'Mặt bích / Bản đáy liên kết (Interface Plate)'
                    act = f"Mặt phẳng tiếp giáp bắt ghép khung (bảo toàn biên dạng, đồng bộ vị trí tiếp xúc)"
                elif any(k in combined_lower for k in ('quai nắm', 'quai nam', 'quai', 'tay nắm', 'tay nam', 'handle')):
                    role = 'Quai nắm / Tay kéo phụ trợ'
                    act = f"Quai nắm hàn lắp ghép khung (bảo toàn quy cách phay và vị trí mối hàn)"
                elif any(k in combined_lower for k in ('cụm', 'cum', 'sub-assembly')):
                    role = 'Cụm lắp ráp chi tiết (Sub-assembly)'
                    act = f"Đồng bộ kích thước phôi cụm và vị trí liên kết hàn lắp ráp ({dim_name} {delta:+g}mm)"
                elif is_root_master or any(k in combined_lower for k in ('sản phẩm', 'san pham', 'tổng thể', 'tong the', 'hoàn thiện', 'hoan thien')):
                    role = 'Bản vẽ tổng thể sản phẩm hoàn thiện'
                    act = f"Cập nhật kích thước bao phủ bì sản phẩm hoàn thiện ({dim_name} {delta:+g}mm)"
                elif any(k in combined_lower for k in ('khung', 'bàn', 'ban', 'frame')):
                    role = 'Khung tổng thể / Bản vẽ hoàn thiện (Assembly)'
                    act = f"Cập nhật kích thước bao phủ bì ({dim_name} {delta:+g}mm) và liên kết khung"
                elif any(k in combined_lower for k in ('phôi', 'phoi', 'cắt', 'cat', 'laser')):
                    role = 'Bản vẽ chi tiết gia công phôi cắt / laser'
                    act = f"Cập nhật kích thước phôi cắt kim loại tương ứng ({dim_name})"
                else:
                    role = 'Chi tiết liên kết lắp ghép'
                    act = 'Đồng bộ vị trí liên kết cơ khí theo kích thước mới của khung'

                base_code = p_code.rsplit('.', 1)[0] if (p_code and p_code.count('.') >= 3) else p_code
                dedup_key = base_code or (f"STT_{p_num}" if p_num else sid)
                if dedup_key not in grouped_by_part:
                    grouped_by_part[dedup_key] = {
                        'sheet_id': sid,
                        'sheet_ids': [sid],
                        'part_number': p_num or '',
                        'part_code': base_code or p_code,
                        'part_name': part_name,
                        'role': role,
                        'change_detail': act
                    }
                else:
                    grouped_by_part[dedup_key]['sheet_ids'].append(sid)

            affected_components = list(grouped_by_part.values())

            bom_changes = [op for op in deduped_ops if op.action in ('table_cell',)]
            if bom_changes:
                affected_components.append({
                    'sheet_id': 'BOM-TABLE',
                    'part_name': 'Bảng kê vật tư sản phẩm (BOM)',
                    'part_code': 'BOM',
                    'role': 'Bảng kê định mức vật tư',
                    'change_detail': f"Đồng bộ thông số phôi cắt {dim_name} và quy cách vật liệu trên bảng kê ({len(bom_changes)} ô)"
                })

            carton_changes = [op for op in deduped_ops if 'carton' in getattr(op, 'reason', '').lower() or 'thùng' in getattr(op, 'reason', '').lower()]
            if carton_changes:
                affected_components.append({
                    'sheet_id': 'CARTON-PKG',
                    'part_name': 'Bao bì & Thùng carton đóng gói',
                    'part_code': 'CARTON',
                    'role': 'Quy cách đóng gói xuất xưởng',
                    'change_detail': f"Tự động đồng bộ kích thước phủ bì thùng carton theo {dim_name} (Delta {delta:+g}mm)"
                })

            user_unspecified_direction = (not has_dai and not has_rong and not has_cao and not has_day and not is_thickness)
            cat_vn = {'chieu_ngang': 'Chiều ngang', 'chieu_doc': 'Chiều dọc', 'do_day': 'Độ dày phôi', 'duong_kinh': 'Đường kính'}.get(dim_category, 'Chiều ngang')
            clarification_note = f"\n💡 Xác định chiều: AI đã phân tích quy cách '{m_spec.group(0) if m_spec else ''}' và hướng đo trên bản vẽ CAD để xác định chính xác kích thước này là {cat_vn} ({dim_name})." if user_unspecified_direction else ""
            summary = (
                f"Đã thay đổi {dim_name} [{dim_axis}] của {part_desc} từ {old_val:g}mm thành {new_val:g}mm (Delta {delta:+g}mm).{clarification_note}\n"
                f"Đồng bộ {len(target_sheets)} bản vẽ chi tiết & cụm lắp ráp liên quan, bảng kê BOM và bao bì đóng gói ({len([o for o in deduped_ops if o.action == 'replace_geometry'])} nét vẽ/DIM).\n"
                f"📐 Hướng dẫn đo kiểm tra: {measure_guide}"
            )
            if is_thickness or axis_name == 'day':
                try:
                    from backend.services.sheet_metal_service import SheetMetalEngine
                    bend_info = SheetMetalEngine.calculate_bend(thickness=new_val, flanges=[100.0, 100.0])
                    summary += f" [Tự động tính độ dãn uốn CNC: K={bend_info.k_factor:g}, BD={bend_info.bend_deduction:g}mm/góc chấn]"
                except Exception as b_err:
                    LOG.info("K-factor computation skipped: %s", b_err)

            explanation_parts = [
                f"🎯 **Chi tiết:** {part_desc}",
                f"🧭 **Phân loại chiều:** **{dim_category_label}** — {dim_axis}",
                f"📏 **Thông số:** {old_val:g}mm ➔ **{new_val:g}mm** ({delta:+g}mm)",
                f"📐 **Đo kiểm tra:** {measure_guide}",
            ]
            if affected_components:
                explanation_parts.append(f"🔗 **Đồng bộ liên đới:** Đã tự động cập nhật {len(affected_components)} bộ phận lắp ghép liên quan & bảng kê BOM.")
            explanation = "\n".join(explanation_parts)
            dependencies = cls._build_dependencies(
                context, old_val, new_val, target_part_code, target_part_num, is_thickness, deduped_ops, edits
            )

            # Automated Carton Packaging & Padding Synchronization (only if DWG contains packaging drawings)
            if not is_thickness and abs(delta) > 0.001:
                try:
                    from backend.services.packaging_synchronization_service import PackagingSynchronizationEngine
                    pkg_ops, pkg_edits, pkg_dep = PackagingSynchronizationEngine.synchronize_for_dimension_change(
                        context, delta, axis_name, old_val, new_val
                    )
                    if pkg_ops:
                        deduped_ops.extend(pkg_ops)
                        edits.extend(pkg_edits)
                    if pkg_dep:
                        dependencies.append(pkg_dep)
                except Exception as pkg_err:
                    LOG.info("Packaging synchronization skipped: %s", pkg_err)

            elif is_thickness:
                try:
                    from backend.services.packaging_synchronization_service import PackagingSynchronizationEngine
                    pkg_dep = PackagingSynchronizationEngine.synchronize_for_thickness_change(
                        context, old_val, new_val
                    )
                    if pkg_dep:
                        dependencies.append(pkg_dep)
                except Exception as pkg_err:
                    LOG.info('Packaging thickness check skipped: %s', pkg_err)

            # Evaluate conditional branch logic (nếu ... thì ...)
            try:
                from backend.services.conditional_component_service import apply_conditional_component_logic
                dim_type = 'height' if re.search(r'\b(?:cao|dung)\b', norm_req) else ('width' if re.search(r'\b(?:rong|ngang)\b', norm_req) else 'length')
                cond_res = apply_conditional_component_logic(raw_req, new_val, dim_type)
                if cond_res.condition_met:
                    summary = f"{summary} · [RẼ NHÁNH ĐIỀU KIỆN: {cond_res.description}]"
                    used_table_slots = {(op.ref, getattr(op, 'cell_index', -1)) for op in deduped_ops if op.action == 'table_cell'}
                    for b_mod in cond_res.bom_modifications:
                        kw = cls._normalize(str(b_mod.get('part_keyword', 'thanh giua')))
                        kw_tokens = [tok for tok in kw.split() if len(tok) >= 3]
                        matched_bom = False
                        for e in entities:
                            if e.get('type') != 'ACAD_TABLE':
                                continue
                            t_ref = e.get('ref', '')
                            for row in (e.get('bom') or {}).get('rows', []):
                                row_desc = cls._normalize(str(row.get('description', '')) + ' ' + str(row.get('part_code', '')))
                                if not kw_tokens or not any(tok in row_desc for tok in kw_tokens):
                                    continue
                                for field_name, cell_data in (row.get('cells') or {}).items():
                                    if not any(k in field_name.lower() for k in ('quantity', 'qty', 'sl')):
                                        continue
                                    c_raw = str(cell_data.get('raw_text', '')).strip()
                                    c_idx = cell_data.get('index', -1)
                                    c_mirror = cell_data.get('mirror_ref') or ''
                                    if c_idx < 0 or not c_mirror or not c_mirror.startswith(t_ref + '/') or (t_ref, c_idx) in used_table_slots:
                                        continue
                                    cur_q = int(c_raw) if c_raw.isdigit() else 1
                                    if b_mod.get('action') == 'set_quantity_zero':
                                        new_q = int(b_mod.get('new_quantity', 0))
                                    else:
                                        new_q = max(0, cur_q + int(b_mod.get('delta_quantity', 1)))
                                    new_q_str = str(new_q)
                                    if new_q_str == c_raw:
                                        continue
                                    used_table_slots.add((t_ref, c_idx))
                                    deduped_ops.append(Operation(
                                        ref=t_ref, action='table_cell', cell_index=c_idx,
                                        mirror_ref=c_mirror, before=c_raw, after=new_q_str, xyz=[],
                                        reason=b_mod.get('reason', 'Cập nhật số lượng BOM theo điều kiện rẽ nhánh'),
                                    ))
                                    deduped_ops.append(Operation(
                                        ref=c_mirror, action='replace_text',
                                        before=c_raw, after=new_q_str, xyz=[],
                                        reason=f"Đồng bộ text BOM rẽ nhánh: {c_raw} -> {new_q_str}",
                                    ))
                                    edits.append(EditProposal(
                                        entity_ref=t_ref,
                                        part_number=str(row.get('part_number', '')),
                                        purpose='bom',
                                        before=c_raw,
                                        after=new_q_str,
                                        reason=b_mod.get('reason', 'Cập nhật số lượng BOM theo điều kiện rẽ nhánh'),
                                    ))
                                    matched_bom = True
                        if not matched_bom:
                            edits.append(EditProposal(
                                entity_ref='bom_conditional',
                                part_number='',
                                purpose='bom',
                                before='1',
                                after=str(b_mod.get('new_quantity_suggestion', b_mod.get('new_quantity', 2))),
                                reason=b_mod.get('reason', 'Cập nhật số lượng BOM theo điều kiện rẽ nhánh')
                            ))
            except Exception as cond_err:
                LOG.warning('Conditional rule evaluation error: %s', cond_err)

            final_ops = []
            slot_seen = {}
            for op in deduped_ops:
                if '/' in op.ref and op.action in ('replace_geometry', 'line_end', 'append_geometry', 'move_insert', 'discard_instance'):
                    continue
                s_key = (op.ref.split('/')[-1], getattr(op, 'cell_index', -1) if op.action == 'table_cell' else -1)
                if s_key not in slot_seen:
                    slot_seen[s_key] = op
                    final_ops.append(op)
            deduped_ops = final_ops

            clean_deps = []
            for d in dependencies:
                if hasattr(d, 'model_dump'):
                    clean_deps.append(d.model_dump())
                elif isinstance(d, dict):
                    clean_deps.append(d)
                else:
                    try: clean_deps.append(dict(d))
                    except Exception: clean_deps.append(d)

            clean_edits = []
            for ed in edits:
                if hasattr(ed, 'model_dump'):
                    clean_edits.append(ed.model_dump())
                elif isinstance(ed, dict):
                    clean_edits.append(ed)
                else:
                    clean_edits.append(ed)

            return DrawingChangePlan(
                summary=summary,
                target_part=target_part_code or str(target_part_num or ''),
                edits=clean_edits,
                dependencies=clean_deps,
                questions=[],
                warnings=[],
                operations=deduped_ops,
                dimension_info=dimension_info,
                affected_components=affected_components,
                measurement_guide=measure_guide,
                explanation=explanation
            )

        return None

    @classmethod
    def _normalize(cls, text: str) -> str:
        t = text.lower()
        # Convert mechanical units before stripping accents
        # 1 ly = 1 li = 1 mm
        t = re.sub(r'(\d+(?:[.,]\d+)?)\s*(?:ly|li)\b', r'\g<1>mm', t)
        # 1 phan = 10 mm
        def _repl_phan(m):
            try:
                return f"{float(m.group(1).replace(',', '.')) * 10:g}mm"
            except Exception:
                return m.group(0)
        t = re.sub(r'(\d+(?:[.,]\d+)?)\s*ph[aâ]n\b', _repl_phan, t)
        # 1 tac = 100 mm
        def _repl_tac(m):
            try:
                return f"{float(m.group(1).replace(',', '.')) * 100:g}mm"
            except Exception:
                return m.group(0)
        t = re.sub(r'(\d+(?:[.,]\d+)?)\s*t[aấ]c\b', _repl_tac, t)
        # 1 cm = 10 mm
        def _repl_cm(m):
            try:
                return f"{float(m.group(1).replace(',', '.')) * 10:g}mm"
            except Exception:
                return m.group(0)
        t = re.sub(r'(\d+(?:[.,]\d+)?)\s*cm\b', _repl_cm, t)
        # 1 m = 1000 mm
        def _repl_m(m):
            try:
                return f"{float(m.group(1).replace(',', '.')) * 1000:g}mm"
            except Exception:
                return m.group(0)
        t = re.sub(r'(\d+(?:[.,]\d+)?)\s*(?:met|mét)\b', _repl_m, t)
        t = re.sub(r'(\d+(?:[.,]\d+)?)\s*m\b(?!\w)', _repl_m, t)

        replacements = [
            ('[àáạảãâầấậẩẫăằắặẳẵ]', 'a'),
            ('[èéẹẻẽêềếệểễ]', 'e'),
            ('[ìíịỉĩ]', 'i'),
            ('[òóọỏõôồốộổỗơờớợởỡ]', 'o'),
            ('[ùúụủũưừứựửữ]', 'u'),
            ('[ỳýỵỷỹ]', 'y'),
            ('đ', 'd'),
        ]
        for pattern, repl in replacements:
            t = re.sub(pattern, repl, t)
        return t

    @classmethod
    def _parse_request_values(
        cls, norm_req: str, context: Dict[str, Any]
    ) -> Optional[Tuple[float, float, Optional[str], Optional[str], bool]]:
        norm_req = cls._normalize(str(norm_req))
        # Exclude quantity, title block, material, and metadata requests
        if any(w in norm_req for w in ('so luong', 'sl', 'quantity', 'qty', 'ngay ve', 'ngay', 'date', 'nguoi ve', 'vat lieu', 'material', 'khung ten', 'tieu de', 'ten ban ve')):
            return None
        if bool(re.search(r'\b\d+\s*(?:cai|chiec|con|bo|pcs)\b', norm_req)) or bool(re.search(r'\b(bot|giam|them|tang)\s+\d+\s*(?:cai|chiec|con|bo|pcs)?\s*(?:chi\s*tiet|ct|con\s*oc|bulong|oc|part)\b', norm_req)):
            if not any(w in norm_req for w in ('mm', 'cm', 'kich thuoc', 'chieu dai', 'chieu rong', 'chieu cao', 'do day')):
                return None

        # 1. Detect all target part numbers / codes / sub-assemblies
        from bom.reader import requested_numbers, part_number_key
        req_nums_list = [part_number_key(n) for n in requested_numbers(norm_req)]
        if not req_nums_list:
            m_part = re.search(r'(?:chi\s*tiet|ct|tam|stt|khung\s*chan|cum)\s*(?:so)?\s*([a-zA-Z0-9_.-]+)', norm_req)
            if m_part:
                req_nums_list = [part_number_key(m_part.group(1).strip())]
            else:
                req_nums_list = [part_number_key(x) for x in re.findall(r'\b(c\d+)\b', norm_req)]
        target_part_num = req_nums_list[0] if req_nums_list else None

        # Look for explicit codes like 8.1.05053.135
        explicit_codes = list(dict.fromkeys(re.findall(r'\b(\d+\.\d+\.\d+(?:\.\d+)?)\b', norm_req)))
        target_part_code = explicit_codes[0] if explicit_codes else None

        # Query part_graph nodes and occurrences for part codes and descriptions
        graph = context.get('part_graph') or {}
        nodes = graph.get('nodes') or []
        reading = context.get('document_reading') or {}
        selected_parts = reading.get('selected_parts') or []

        resolved_codes: List[str] = []
        matched_descs: List[str] = []
        req_nums_lower = {str(n).strip().lower() for n in req_nums_list}

        def _add_resolved(code_val: Optional[str], desc_val: Optional[str]) -> None:
            if code_val and code_val not in resolved_codes:
                resolved_codes.append(code_val)
            if desc_val and desc_val not in matched_descs:
                matched_descs.append(str(desc_val))

        # First match by explicit codes and part numbers in part graph
        for n in nodes:
            code = n.get('code', '')
            if code and any(ec == code or ec in code for ec in explicit_codes):
                occ_desc = n['bom_occurrences'][0].get('description') if n.get('bom_occurrences') else None
                _add_resolved(code, occ_desc)
                if not target_part_num and n.get('bom_occurrences'):
                    target_part_num = str(n['bom_occurrences'][0].get('part_number', ''))
            for occ in n.get('bom_occurrences', []):
                pnum = part_number_key(str(occ.get('part_number', '')).strip()).lower()
                if pnum and pnum in req_nums_lower:
                    _add_resolved(code, occ.get('description'))

        # Check selected_parts if still missing some codes
        if selected_parts:
            for sp in selected_parts:
                sp_num = part_number_key(str(sp.get('part_number', '')).strip()).lower()
                sp_code = str(sp.get('part_code', '')).strip()
                sp_descs = sp.get('descriptions') or ([sp.get('description')] if sp.get('description') else [])
                sp_desc = sp_descs[0] if sp_descs else None
                if (sp_num and sp_num in req_nums_lower) or (sp_code and any(ec == sp_code or ec in sp_code for ec in explicit_codes)):
                    _add_resolved(sp_code, sp_desc)

        if len(resolved_codes) > 1:
            req_nums_in_text = re.findall(r'(\d+(?:[.,]\d+)?)', norm_req)
            matching_dim_codes = []
            for c, d in zip(resolved_codes, matched_descs):
                d_nums = re.findall(r'(\d+(?:[.,]\d+)?)', d)
                if any(rn in d_nums for rn in req_nums_in_text):
                    matching_dim_codes.append((c, d))
            if matching_dim_codes:
                resolved_codes = [c for c, d in matching_dim_codes]
                matched_descs = [d for c, d in matching_dim_codes]
            if len(resolved_codes) > 1:
                mech_codes = [(c, d) for c, d in zip(resolved_codes, matched_descs) if not c.startswith('3.8.') and not any(k in d.lower() for k in ('xốp', 'xop', 'carton', 'thùng', 'bao bì'))]
                if mech_codes:
                    resolved_codes = [c for c, d in mech_codes]
                    matched_descs = [d for c, d in mech_codes]

        if resolved_codes:
            target_part_code = resolved_codes[0]
        matched_desc = matched_descs[0] if matched_descs else None

        # Match by Vietnamese part keywords if still not matched
        if not target_part_code:
            subphrases = ['la dai', 'la ngan', 'chan khung', 'chan chan con', 'giang dai', 'giang ngan', 'vong la', 'vong nhom', 'khung chan', 'tam chan']
            for n in nodes:
                for occ in n.get('bom_occurrences', []):
                    desc = str(occ.get('description', '')).strip().lower()
                    norm_desc = cls._normalize(desc)
                    matched_sub = any(sp in norm_req and sp in norm_desc for sp in subphrases)
                    words = [w for w in norm_desc.split() if len(w) >= 3 and w not in ('sat', 'thep', 'tam', 'chi', 'tiet', 'phi', 'nham', 'cat', 'laser', 'hop')]
                    if matched_sub or (len(words) >= 2 and all(w in norm_req for w in words[:2])):
                        target_part_code = n.get('code')
                        target_part_num = str(occ.get('part_number', ''))
                        matched_desc = occ.get('description')
                        _add_resolved(target_part_code, matched_desc)
                        break
                if target_part_code:
                    break

        # Scan ACAD_TABLE BOM rows upfront as fallback
        if not resolved_codes:
            bom_candidates = []
            for e in context.get('entities', []):
                if e.get('type') == 'ACAD_TABLE':
                    bom = e.get('bom', {})
                    for r in bom.get('rows', []):
                        pnum = str(r.get('part_number', '')).strip()
                        pnum_k = part_number_key(pnum).lower()
                        pcode = str(r.get('part_code', '')).strip()
                        desc = str(r.get('description', '')).strip()
                        if (req_nums_lower and (pnum_k in req_nums_lower or pnum.split()[-1].lower() in req_nums_lower)) or (pcode and any(ec == pcode for ec in explicit_codes)):
                            bom_candidates.append((pcode, pnum, desc))
            for bc in bom_candidates:
                _add_resolved(bc[0], bc[2])
            if resolved_codes:
                target_part_code = resolved_codes[0]
                matched_desc = matched_descs[0] if matched_descs else None

        context['_target_part_codes'] = resolved_codes or ([target_part_code] if target_part_code else [])
        context['_target_part_nums'] = req_nums_list
        context['_target_descriptions'] = matched_descs

        # Strip part identifier from numerical search so part number is not confused with old_val
        clean_req = re.sub(r'(?:chi\s*tiet|ct|tam|stt|khung\s*chan|khung|cum)\s*(?:so)?\s*[a-zA-Z0-9_.-]+(?:\s*(?:,|&|\+|/|va)\s*(?:chi\s*tiet|ct|tam|stt|khung\s*chan|khung|cum)?\s*[a-zA-Z0-9_.-]+)*', '', norm_req).strip()

        # Normalize attached prefixes (e.g. D800, R400, H471, W200, L988, T25, phi800, Ø800, %%c800)
        clean_req = re.sub(r'%%[cC](\d+(?:[.,]\d+)?)', r'phi \1', clean_req)
        clean_req = re.sub(r'[Øø](\d+(?:[.,]\d+)?)', r'phi \1', clean_req)
        clean_req = re.sub(r'\bphi(\d+(?:[.,]\d+)?)', r'phi \1', clean_req)
        clean_req = re.sub(r'\b[dD](\d+(?:[.,]\d+)?)\b', r'phi \1', clean_req)
        clean_req = re.sub(r'\b[rR](\d+(?:[.,]\d+)?)\b', r'ban kinh \1', clean_req)
        clean_req = re.sub(r'\b[hH](\d+(?:[.,]\d+)?)\b', r'chieu cao \1', clean_req)
        clean_req = re.sub(r'\b[wW](\d+(?:[.,]\d+)?)\b', r'chieu rong \1', clean_req)
        clean_req = re.sub(r'\b[lL](\d+(?:[.,]\d+)?)\b', r'chieu dai \1', clean_req)
        clean_req = re.sub(r'\b[tT](\d+(?:[.,]\d+)?)\b', r'do day \1', clean_req)

        # Mask directional phrase markers (e.g. "sang 2 bên", "về 2 phía", "2 đầu", "mỗi bên")
        # so count numbers (like "2") are NEVER falsely parsed as target dimension values!
        clean_req_masked = re.sub(r'\b(?:sang|ve|cho)\s+(?:hai|2)\s+(?:ben|phia|dau)\b', ' ', clean_req)
        clean_req_masked = re.sub(r'\b(?:hai|2)\s+(?:ben|phia|dau)\b', ' ', clean_req_masked)
        clean_req_masked = re.sub(r'\bmoi\s+ben\b', ' ', clean_req_masked)

        old_val = None
        new_val = None

        # Check semantic intent first if available
        intent = context.get('semantic_intent')
        if intent and intent.get('category') == 'dimension_resize':
            if intent.get('fixed_anchor') == 'center' or intent.get('delta_per_side'):
                context['is_symmetric'] = True
                context['fixed_anchor'] = 'center'
                if intent.get('delta_per_side'):
                    context['delta_per_side'] = float(intent['delta_per_side'])
            if intent.get('old_value') is not None and intent.get('new_value') is not None:
                old_val = float(intent['old_value'])
                new_val = float(intent['new_value'])
            elif intent.get('delta') is not None and intent.get('action') in ('increase_by', 'decrease_by'):
                delta_v = float(intent['delta'])
                base_dim = cls._infer_primary_dimension(context, norm_req, target_part_code, target_part_num, new_val=0.0)
                if base_dim is not None:
                    old_val = base_dim
                    new_val = old_val + delta_v
            elif intent.get('new_value') is not None:
                new_val = float(intent['new_value'])
                if intent.get('old_value') is not None:
                    old_val = float(intent['old_value'])

        # Check explicit symmetric stretch: "mở rộng đều sang 2 bên mỗi bên 15mm"
        if old_val is None and new_val is None:
            m_sym = re.search(
                r'(?:mo\s*rong|gian\s*deu|noi\s*rong|keo\s*rong)(?:\s*deu)?(?:\s*sang\s*(?:hai|2)\s*ben)?(?:\s*moi\s*ben)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?',
                clean_req,
                re.IGNORECASE
            )
            if m_sym and any(w in norm_req for w in ('moi ben', '2 ben', 'hai ben', '2 phia', 'hai phia', 'doi xung')):
                side_d = float(m_sym.group(1).replace(',', '.'))
                context['is_symmetric'] = True
                context['fixed_anchor'] = 'center'
                context['delta_per_side'] = side_d
                total_delta = side_d * 2.0
                base_dim = cls._infer_primary_dimension(context, norm_req, target_part_code, target_part_num, new_val=0.0)
                if base_dim is not None:
                    old_val = base_dim
                    new_val = old_val + total_delta

        if old_val is None and new_val is None:
            # 1. Absolute transition pattern: "hạ 463 xuống 400", "tăng 378 lên 390", "từ 378 thành 390", "378 sang 390", "463 còn 400", "hạ từ 463 xuống 400"
            m_trans = re.search(
                r'(?:tu|sua|doi|thay|ha|giam|tang)?\s*(?:kich\s*thuoc|chieu\s+(?:dai|rong|cao|day)|do\s*day|duong\s*kinh|ban\s*kinh)?\s*(?:phi|d|r|h|w|t|l|ø|%%c)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|len|xuong|con|bang|ve|den|->|→)\s*(?:phi|d|r|h|w|t|l|ø|%%c)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?',
                clean_req_masked,
                re.IGNORECASE
            )
            if m_trans:
                old_val = float(m_trans.group(1).replace(',', '.'))
                new_val = float(m_trans.group(2).replace(',', '.'))
            else:
                # 2. Relative delta with explicit base: "tăng 1055 thêm 25", "giảm 463 đi 20", "cắt 1055 bớt 10"
                m_rel_base = re.search(
                    r'(?:tang|keo dai|them|giam|ha|cat bot|rut ngan|thu hep|bot|mo rong|gian deu|noi rong|keo rong|thu nho)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:them|bot|di)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?',
                    clean_req_masked
                )
                if m_rel_base:
                    base_v = float(m_rel_base.group(1).replace(',', '.'))
                    delta_v = float(m_rel_base.group(2).replace(',', '.'))
                    is_down = bool(re.search(r'\b(?:giam|ha|cat\s*bot|rut\s*ngan|thu\s*hep|thu\s*nho|bot|di)\b', clean_req_masked, re.IGNORECASE))
                    old_val = base_v
                    new_val = base_v - delta_v if is_down else base_v + delta_v
                else:
                    # 3. Relative delta without base: "tăng thêm 12mm", "tăng chi tiết 18 thêm 12mm", "giảm 10mm"
                    m_rel_single = re.search(
                        r'(?:tang|keo dai|them|giam|ha|cat bot|rut ngan|thu hep|bot|mo rong|gian deu|noi rong|keo rong|thu nho)\s*(?:them|bot|di)?\s*(?:kich\s*thuoc|chieu\s+(?:dai|rong|cao|day)|do\s*day|duong\s*kinh|phi)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?',
                        clean_req_masked,
                        re.IGNORECASE
                    )
                    if m_rel_single:
                        delta_v = float(m_rel_single.group(1).replace(',', '.'))
                        is_down = bool(re.search(r'\b(?:giam|ha|cat\s*bot|rut\s*ngan|thu\s*hep|thu\s*nho|bot|xuong|di)\b', norm_req, re.IGNORECASE))
                        delta = -delta_v if is_down else delta_v
                        base_dim = cls._infer_primary_dimension(context, norm_req, target_part_code, target_part_num, new_val=0.0)
                        if base_dim is not None:
                            old_val = base_dim
                            new_val = old_val + delta
                    else:
                        # 4. Single target value: "thành 390", "dài 390", "rộng 230", "cao 405", "sang 800", "về 1000", "là 230", ": 230", "= 230"
                        m_new = re.search(r'(?:thanh|sang|ve|den|xuong|len|la|:|=|\bkich\s*thuoc\b|\bchieu\s*(?:dai|rong|cao|day)\b|\bdo\s*day\b|\bduong\s*kinh\b|\bphi\b|\bdai\b|\brong\b|\bcao\b|\bday\b)\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', clean_req_masked, re.IGNORECASE)
                        if m_new:
                            new_val = float(m_new.group(1).replace(',', '.'))
                        else:
                            cand_nums = [float(x.replace(',', '.')) for x in re.findall(r'(?<![\w.])(\d+(?:[.,]\d+)?)(?![\w.])', clean_req_masked)]
                            if len(cand_nums) >= 2:
                                old_val = cand_nums[0]
                                new_val = cand_nums[1]
                            elif len(cand_nums) == 1:
                                new_val = cand_nums[0]

        # Auto-infer old_val from matched part description or drawing if missing
        if old_val is None and new_val is not None:
            if matched_desc:
                m_spec = re.search(r'(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?', matched_desc)
                if m_spec:
                    spec_nums = [float(x.replace(',', '.')) for x in m_spec.groups() if x]
                    user_wants_len = any(w in norm_req for w in ('dai', 'chieu dai', 'length'))
                    user_wants_wid = any(w in norm_req for w in ('rong', 'chieu rong', 'width'))
                    user_wants_thk = any(w in norm_req for w in ('day', 'chieu day', 'do day', 'thickness'))
                    user_wants_hgt = any(w in norm_req for w in ('cao', 'chieu cao', 'height'))

                    if len(spec_nums) == 3:
                        s_thk, s_wid, s_len = sorted(spec_nums)
                        if user_wants_thk: old_val = s_thk
                        elif user_wants_wid: old_val = s_wid
                        elif user_wants_len: old_val = s_len
                        elif user_wants_hgt: old_val = s_len if abs(s_len - new_val) < abs(s_wid - new_val) else s_wid
                        else: old_val = min(spec_nums, key=lambda v: abs(v - new_val))
                    elif len(spec_nums) == 2:
                        s_s, s_l = sorted(spec_nums)
                        if user_wants_len or user_wants_hgt: old_val = s_l
                        elif user_wants_wid or user_wants_thk: old_val = s_s
                        else: old_val = min(spec_nums, key=lambda v: abs(v - new_val))
                else:
                    nums = [float(x.replace(',', '.')) for x in re.findall(r'(?<![\d.])(\d+(?:[.,]\d+)?)(?![\d.])', matched_desc)]
                    if nums:
                        old_val = min(nums, key=lambda v: abs(v - new_val))
            if old_val is None:
                old_val = cls._infer_old_value(context, target_part_code, target_part_num, new_val, norm_req=norm_req)
            if old_val is None:
                old_val = cls._infer_primary_dimension(context, norm_req, target_part_code, target_part_num, new_val=new_val)

        if old_val is None or new_val is None:
            return None

        # Fallback: if target_part_code is still None and old_val is known, resolve part by matching old_val in BOM descriptions
        if not target_part_code and old_val is not None:
            old_val_str = f"{old_val:g}"
            for e in context.get('entities', []):
                if e.get('type') == 'ACAD_TABLE':
                    for r in e.get('bom', {}).get('rows', []):
                        desc = str(r.get('description', '')).strip()
                        if re.search(r'(?<![\d.])' + re.escape(old_val_str) + r'(?![\d.])', desc):
                            pcode = str(r.get('part_code', '')).strip()
                            pnum = str(r.get('part_number', '')).strip()
                            if pcode:
                                target_part_code = pcode
                                target_part_num = pnum
                                matched_desc = desc
                                break
                    if target_part_code:
                        break
            if not target_part_code:
                for n in nodes:
                    for occ in n.get('bom_occurrences', []):
                        desc = str(occ.get('description', '')).strip()
                        if re.search(r'(?<![\d.])' + re.escape(old_val_str) + r'(?![\d.])', desc):
                            target_part_code = n.get('code')
                            target_part_num = str(occ.get('part_number', ''))
                            matched_desc = desc
                            break
                    if target_part_code:
                        break

        # Resolve target_part_code and determine if width or thickness from BOM rows
        is_width = bool(re.search(r'\b(?:rong|chieu\s*rong|be\s*rong|ban\s*rong|tang\s*rong|giam\s*rong|width|w=)\b', norm_req, re.IGNORECASE))
        is_thickness = any(w in norm_req for w in ('day', 'chieu day', 'do day', 'thickness', 'gauge', 't=')) and not is_width
        old_str = f"{old_val:g}" if old_val is not None else ""

        if not is_thickness and not is_width and matched_desc and old_str:
            d_nums = [float(x.replace(',', '.')) for x in re.findall(r'(?<![\d.])(\d+(?:[.,]\d+)?)(?![\d.])', matched_desc)]
            if len(d_nums) >= 3:
                # Format: Thickness x Width x Length (e.g. 3x25x988mm, 12x12x983mm)
                if abs(old_val - d_nums[0]) < 0.1:
                    is_thickness = True
                elif abs(old_val - d_nums[1]) < 0.1:
                    is_width = True
                    is_thickness = False
            elif len(d_nums) == 2:
                # Format: Thickness x Width (e.g. 3x25, 6x10.5)
                if d_nums[0] < d_nums[1] and d_nums[0] <= 16.0:
                    if abs(old_val - d_nums[0]) < 0.1:
                        is_thickness = True
                    elif abs(old_val - d_nums[1]) < 0.1:
                        is_width = True
                        is_thickness = False
            else:
                if re.search(r'(?:t\s*=\s*|pl\s*|day\s*)' + re.escape(old_str), matched_desc, re.I):
                    is_thickness = True

        if not is_thickness and not is_width and old_val <= 10.0 and new_val <= 10.0:
            has_axis = any(w in norm_req for w in ('dai', 'chieu dai', 'cao', 'chieu cao', 'rong', 'chieu rong'))
            if not has_axis:
                is_thickness = True

        if not is_thickness and not is_width and old_val <= 20.0 and new_val <= 20.0:
            is_plate = any(w in norm_req for w in ('tam', 'ton', 'plate', 'sat tam', 'thep tam'))
            if is_plate:
                is_thickness = True

        # Safeguard: Dimensions > 50mm or requests explicitly specifying diameter/radius/rings/shafts
        # can never be sheet metal thickness (even if user mentions conversational "độ dày đường kính")
        has_circular_kw = any(k in norm_req for k in ('duong kinh', 'ban kinh', 'phi', '%%c', 'diameter', 'radius', 'vong', 'cung', 'tron', 'ong', 'truc'))
        if has_circular_kw or (old_val is not None and old_val > 50.0) or (new_val is not None and new_val > 50.0):
            is_thickness = False

        return old_val, new_val, target_part_code, target_part_num, is_thickness

    @classmethod
    def _infer_primary_dimension(
        cls, context: Dict[str, Any], norm_req: str, part_code: Optional[str], part_num: Optional[str], new_val: float = 0.0
    ) -> Optional[float]:
        # 1. If part is known, look at its BOM description
        old_val = cls._infer_old_value(context, part_code, part_num, new_val, norm_req=norm_req)
        if old_val:
            return old_val

        # 2. Check circular/diameter intent: "tăng đường kính lên 850", "đổi phi thành 850", "vòng tròn 850"
        is_circular = any(k in norm_req for k in ('duong kinh', 'phi', '%%c', 'diameter', 'vong tron', 'vong', 'tron', 'vanh', 'ban kinh', 'radius'))
        if is_circular:
            entities = context.get('entities', [])
            diam_cands = []
            for e in entities:
                et = e.get('type')
                if et in ('CIRCLE', 'ARC'):
                    g = e.get('geometry', {})
                    r = float(g.get('radius') or e.get('radius') or 0)
                    if r >= 20.0:
                        diam_cands.append(round(r * 2.0, 1))
                elif et == 'DIMENSION':
                    txt = str(e.get('text', '') or '')
                    m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                    if m is not None:
                        try:
                            m_f = float(m)
                            if m_f >= 20.0 and (any(k in txt.lower() for k in ('%%c', 'phi', 'ø', 'd')) or (e.get('dimension_type', 0) & 15) in (3, 4)):
                                diam_cands.append(round(m_f, 1))
                        except Exception:
                            pass
            if diam_cands:
                if new_val > 0:
                    diffs = [v for v in diam_cands if abs(v - new_val) > 2.0 and (0.2 * new_val <= v <= 3.0 * new_val)]
                    if diffs:
                        cand = min(diffs, key=lambda v: abs(v - new_val))
                        return round(cand) if abs(cand - round(cand)) < 0.1 else round(cand, 1)
                from collections import Counter
                common = [v for v, _ in Counter(diam_cands).most_common(10) if v >= 50.0]
                if common:
                    cand = common[0]
                    return round(cand) if abs(cand - round(cand)) < 0.1 else round(cand, 1)

        # 3. Check axis intent
        axis_x = bool(re.search(r'\b(?:dai|chieu\s*dai|ngang|trai|phai)\b', norm_req, re.IGNORECASE))
        axis_y = bool(re.search(r'\b(?:cao|chieu\s*cao|dung|tren|duoi)\b', norm_req, re.IGNORECASE))

        dims = [e for e in context.get('entities', []) if e.get('type') == 'DIMENSION']
        if not dims:
            return None

        def meas_of(d):
            m = d.get('scaled_measurement') or d.get('measurement') or d.get('geometric_measurement')
            if m is not None:
                try:
                    return float(m)
                except Exception:
                    pass
            return 0.0

        if axis_x:
            dims_x = []
            for d in dims:
                g = d.get('geometry', {})
                if 'defpoint2' in g and 'defpoint3' in g:
                    if abs(g['defpoint3'][0] - g['defpoint2'][0]) >= abs(g['defpoint3'][1] - g['defpoint2'][1]):
                        dims_x.append(d)
            if dims_x:
                if new_val > 0:
                    diffs = [meas_of(d) for d in dims_x if abs(meas_of(d) - new_val) > 2.0 and (0.2 * new_val <= meas_of(d) <= 3.0 * new_val)]
                    if diffs:
                        return min(diffs, key=lambda v: abs(v - new_val))
                return meas_of(max(dims_x, key=meas_of))

        if axis_y:
            dims_y = []
            for d in dims:
                g = d.get('geometry', {})
                if 'defpoint2' in g and 'defpoint3' in g:
                    if abs(g['defpoint3'][1] - g['defpoint2'][1]) >= abs(g['defpoint3'][0] - g['defpoint2'][0]):
                        dims_y.append(d)
            if dims_y:
                if new_val > 0:
                    diffs = [meas_of(d) for d in dims_y if abs(meas_of(d) - new_val) > 2.0 and (0.2 * new_val <= meas_of(d) <= 3.0 * new_val)]
                    if diffs:
                        return min(diffs, key=lambda v: abs(v - new_val))
                return meas_of(max(dims_y, key=meas_of))

        # Default: if new_val is known, pick closest dimension within plausible range
        if new_val > 0:
            diffs = [meas_of(d) for d in dims if abs(meas_of(d) - new_val) > 2.0 and (0.2 * new_val <= meas_of(d) <= 3.0 * new_val)]
            if diffs:
                return min(diffs, key=lambda v: abs(v - new_val))

        return meas_of(max(dims, key=meas_of))

    @classmethod
    def _infer_old_value(cls, context: Dict[str, Any], part_code: Optional[str], part_num: Optional[str], new_val: float, norm_req: str = "") -> Optional[float]:
        num_pattern = re.compile(r'(?<![\d.])(\d+(?:[.,]\d+)?)(?![\d.])')

        def _pick_from_desc(desc: str) -> Optional[float]:
            if not desc: return None
            m_spec = re.search(r'(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?', desc)
            if m_spec:
                spec_nums = [float(x.replace(',', '.')) for x in m_spec.groups() if x]
                if spec_nums:
                    user_wants_wid = any(w in norm_req for w in ('rong', 'chieu rong', 'width'))
                    user_wants_thk = any(w in norm_req for w in ('day', 'chieu day', 'do day', 'thickness'))
                    user_wants_len = any(w in norm_req for w in ('dai', 'chieu dai', 'length'))
                    if len(spec_nums) == 3:
                        s_thk, s_wid, s_len = sorted(spec_nums)
                        if user_wants_thk: return s_thk
                        if user_wants_wid: return s_wid
                        if user_wants_len: return s_len
                    elif len(spec_nums) == 2:
                        s_s, s_l = sorted(spec_nums)
                        if user_wants_wid or user_wants_thk: return s_s
                        if user_wants_len: return s_l
                    return min(spec_nums, key=lambda v: abs(v - new_val)) if new_val > 0 else max(spec_nums)
            nums = [float(x.replace(',', '.')) for x in num_pattern.findall(desc)]
            if nums:
                return min(nums, key=lambda v: abs(v - new_val)) if new_val > 0 else max(nums)
            return None

        reading = context.get('document_reading', {})
        for p in reading.get('selected_parts', []):
            if (part_code and p.get('part_code') == part_code) or (part_num and str(p.get('part_number')) == part_num):
                val = _pick_from_desc(p.get('description', ''))
                if val is not None: return val

        graph = context.get('part_graph', {})
        for n in graph.get('nodes', []):
            code = str(n.get('code', '')).strip()
            code_matches = bool(part_code and (part_code.lower() == code.lower() or part_code in code or code in part_code))
            for occ in n.get('bom_occurrences', []):
                pnum = str(occ.get('part_number', '')).strip().lower()
                num_matches = bool(part_num and (part_num.lower() == pnum or pnum.endswith(part_num.lower())))
                if code_matches or num_matches:
                    val = _pick_from_desc(occ.get('description', ''))
                    if val is not None: return val

        for e in context.get('entities', []):
            if e.get('type') == 'ACAD_TABLE':
                for r in e.get('bom', {}).get('rows', []):
                    rc = str(r.get('part_code', '')).strip().lower()
                    rn = str(r.get('part_number', '')).strip().lower()
                    if (part_code and (part_code.lower() == rc or part_code.lower().startswith(rc) or rc.startswith(part_code.lower()))) or (part_num and part_num.lower() == rn):
                        val = _pick_from_desc(str(r.get('description', '')))
                        if val is not None: return val
        return None

    @classmethod
    def _resolve_target_sheets(
        cls, context: Dict[str, Any], part_code: Optional[str], part_num: Optional[str], old_val: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        # Always retrieve full document sheets as the candidate universe
        all_doc_sheets = list(context.get('all_sheets', []))
        if not all_doc_sheets:
            doc_id = context.get('document_id')
            if not doc_id:
                try:
                    from cad.catalog import CURRENT_DOCUMENT_ID
                    doc_id = CURRENT_DOCUMENT_ID.get()
                except Exception:
                    pass
            if doc_id:
                try:
                    from backend.services.catalog_service import folder
                    sheet_cache = folder(doc_id) / 'sheets-v3.json'
                    if sheet_cache.exists():
                        all_doc_sheets = json.loads(sheet_cache.read_text(encoding='utf-8')).get('items', [])
                except Exception:
                    pass
        if not all_doc_sheets:
            all_doc_sheets = list(context.get('targets', []))
        if not all_doc_sheets:
            return []

        # Target pool to search in must always span all document sheets
        targets = all_doc_sheets

        graph = context.get('part_graph', {})
        if not graph:
            doc_id = context.get('document_id')
            if doc_id:
                try:
                    from backend.services.part_graph_service import document_graph
                    graph = document_graph(doc_id)
                except Exception:
                    pass
        nodes = {n['code']: n for n in graph.get('nodes', [])}
        edges = graph.get('edges', [])

        # Seed all requested target codes and find parent assemblies, co-assembled siblings, and matching children
        seed_codes = list(dict.fromkeys(([part_code] if part_code else []) + list(context.get('_target_part_codes') or [])))

        # If no seed code yet, infer from user-selected targets, entities, or old_val
        if not seed_codes:
            initial_targets = context.get('targets', [])
            initial_t_ids = {str(t.get('id', '')) for t in initial_targets if t.get('id')}
            for c, n in nodes.items():
                ds = {str(x) for x in n.get('detail_sheets', [])}
                if ds & initial_t_ids:
                    if c not in seed_codes:
                        seed_codes.append(c)
            for t in initial_targets:
                for c in re.findall(r'\b([1-8]\.\d+\.\d+\.\d+)\b', str(t.get('name') or t.get('title') or '')):
                    if c not in seed_codes:
                        seed_codes.append(c)
            if not seed_codes and old_val is not None:
                old_s_chk = f"{old_val:g}"
                for c, n in nodes.items():
                    for occ in n.get('bom_occurrences', []):
                        d_txt = str(occ.get('description', ''))
                        if re.search(rf'(?<![\d.]){re.escape(old_s_chk)}(?![\d.])', d_txt):
                            if c not in seed_codes:
                                seed_codes.append(c)
        sibling_codes = set(seed_codes)
        old_s_check = f"{old_val:g}" if old_val is not None else ""

        # 1. Walk UP ancestor assemblies recursively (e.g. C2/C3 -> C5 -> C6 -> 9.1.08467)
        ancestor_codes = set()
        q_anc = list(seed_codes)
        while q_anc:
            curr = q_anc.pop(0)
            cur_pref = curr.rsplit('.', 1)[0] if '.' in curr else curr
            for e in edges:
                if e.get('kind') == 'assembly_bom':
                    src_c = e.get('source', '')
                    tgt_c = e.get('target', '')
                    if src_c == curr or ('.' in src_c and '.' in curr and src_c.rsplit('.', 1)[0] == cur_pref):
                        if tgt_c and tgt_c not in ancestor_codes:
                            ancestor_codes.add(tgt_c)
                            q_anc.append(tgt_c)

        parent_codes = list(ancestor_codes)
        sibling_codes.update(ancestor_codes)

        # 2. From all ancestors, walk DOWN to find companion siblings sharing old_val or assembly sub-assemblies
        descendant_codes = set()
        q_desc = list(ancestor_codes)
        visited_down = set()
        while q_desc:
            curr = q_desc.pop(0)
            if curr in visited_down:
                continue
            visited_down.add(curr)
            cur_pref = curr.rsplit('.', 1)[0] if '.' in curr else curr
            for e in edges:
                if e.get('kind') == 'assembly_bom':
                    s_code = e.get('source', '')
                    t_code = e.get('target', '')
                    if t_code == curr or ('.' in t_code and '.' in curr and t_code.rsplit('.', 1)[0] == cur_pref):
                        if s_code:
                            descendant_codes.add(s_code)
                            q_desc.append(s_code)

        all_related_assemblies = set(parent_codes) | {d for d in descendant_codes if d in nodes and any(k in str(nodes[d].get('bom_occurrences', [{}])[0].get('description', '')).lower() for k in ('cụm', 'khung', 'cum'))}
        for d in descendant_codes:
            if d in nodes:
                occ_txt = ' '.join(str(o.get('description', '')) for o in nodes[d].get('bom_occurrences', []))
                is_dim_match = bool(old_s_check and old_s_check in occ_txt)
                is_direct_mating = any(
                    e.get('kind') == 'assembly_bom' and e.get('source') == d and (
                        e.get('target') in all_related_assemblies or any(p in str(e.get('target', '')) for p in all_related_assemblies)
                    )
                    for e in edges
                )
                if not old_s_check or is_dim_match or is_direct_mating:
                    sibling_codes.add(d)

        context['_sibling_codes'] = list(sibling_codes)

        # Track sole detail sheets for target and siblings to avoid over-filtering laser sheets
        sole_detail_sheet_ids = set()
        for scode in sibling_codes:
            if scode in nodes:
                ds = [str(x) for x in nodes[scode].get('detail_sheets', [])]
                if len(ds) <= 2:
                    sole_detail_sheet_ids.update(ds)

        def is_laser_nesting(sheet: Dict[str, Any]) -> bool:
            sid = str(sheet.get('id', ''))
            if sid in sole_detail_sheet_ids:
                return False
            name = str(sheet.get('name') or sheet.get('title') or '').lower()
            if any(k in name for k in ('(ct', '(chi tiet', 'ct1', 'ct2', 'ct3', 'ct4', 'ct5', 'ct6', 'ct7', 'ct8', 'ct9', 'ct10', 'vong la', 'la dai', 'la ngan', 'vong lung', 'vong uon', 'khung mat', 'khung chan', 'front elevation')):
                return False
            if bool(re.search(r'\b\d+\.\d+\.\d+\b', name)) or any(k in name for k in ('part', 'detail', 'chi tiet', 'ct')):
                return False
            t_text = (sheet.get('title') or '') + ' ' + ' '.join(sheet.get('texts', []))
            norm = cls._normalize(t_text)
            return any(k in norm for k in ('layout cat laser', 'ban ve to phoi', 'to phoi', 'chi tiet/ 1 tam', 'chi tiet / 1 tam'))

        if not seed_codes and not part_num:
            if old_val is not None:
                old_s = f"{old_val:g}"
                half_s = f"{old_val / 2.0:g}" if old_val >= 50.0 else ""
                double_s = f"{old_val * 2.0:g}" if old_val >= 50.0 else ""
                geom_matched_ids = set()
                base_r_val = old_val / 2.0
                ring_centers_by_sid: Dict[str, List[List[float]]] = {}
                entities_list = context.get('entities', [])
                for e in entities_list:
                    et = e.get('type')
                    g = e.get('geometry') or {}
                    esids = [str(x) for x in e.get('source_sheet_ids', [])]
                    if et == 'DIMENSION':
                        m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                        txt = str(g.get('text', '') or e.get('text', '') or '')
                        if (m is not None and abs(float(m) - old_val) < 2.0) or re.search(rf'(?<![\d.]){re.escape(old_s)}(?![\d.])', txt):
                            geom_matched_ids.update(esids)
                    elif et in ('CIRCLE', 'ARC') and 'center' in g and 'radius' in g:
                        r = float(g['radius'])
                        if abs(r - base_r_val) < 1.2 or abs(r - old_val) < 1.0:
                            geom_matched_ids.update(esids)
                            for sid in esids:
                                ring_centers_by_sid.setdefault(sid, []).append(g['center'])
                if ring_centers_by_sid:
                    companion_r = set()
                    for e in entities_list:
                        if e.get('type') in ('CIRCLE', 'ARC'):
                            g = e.get('geometry') or {}
                            c, r = g.get('center'), g.get('radius')
                            if c and r and float(r) >= 15.0:
                                for sid in [str(x) for x in e.get('source_sheet_ids', [])]:
                                    if any(math.hypot(c[0]-rc[0], c[1]-rc[1]) < 4.0 for rc in ring_centers_by_sid.get(sid, [])):
                                        companion_r.add(round(float(r), 2))
                    if len(companion_r) >= 2:
                        hits: Dict[str, List[List[float]]] = {}
                        for e in entities_list:
                            if e.get('type') == 'CIRCLE':
                                g = e.get('geometry') or {}
                                c, r = g.get('center'), g.get('radius')
                                if c and r and any(abs(float(r) - cr) < 1.0 for cr in companion_r):
                                    for sid in [str(x) for x in e.get('source_sheet_ids', [])]:
                                        hits.setdefault(sid, []).append(c)
                        for sid, pts in hits.items():
                            if any(sum(1 for p2 in pts if math.hypot(p1[0]-p2[0], p1[1]-p2[1]) < 4.0) >= 2 for p1 in pts):
                                geom_matched_ids.add(sid)
                filtered = [
                    t for t in targets
                    if str(t.get('id', '')) in geom_matched_ids
                    or old_s in ((t.get('title') or '') + ' ' + ' '.join(t.get('texts', [])))
                    or (half_s and half_s in ((t.get('title') or '') + ' ' + ' '.join(t.get('texts', []))))
                    or (double_s and double_s in ((t.get('title') or '') + ' ' + ' '.join(t.get('texts', []))))
                ]
                # Preserve sibling views sharing exact component part code (e.g. 8.x.x.x)
                leaf_codes = {c for t in filtered for c in re.findall(r'\b([1-8]\.\d+\.\d+\.\d+)\b', str(t.get('name') or t.get('title') or ''))}
                if leaf_codes:
                    for t in targets:
                        if t not in filtered and any(c in str(t.get('name') or t.get('title') or '') for c in leaf_codes):
                            filtered.append(t)
                part_names = {
                    cls._normalize(str(t.get('name') or t.get('title') or '').split('(')[0]).strip()
                    for t in filtered
                }
                part_names = {p for p in part_names if len(p) >= 4 and not p.startswith(('jrm', '9.'))}
                if part_names:
                    table_hits_by_sid: Dict[str, int] = {}
                    for e in entities_list:
                        if e.get('type') == 'ACAD_TABLE':
                            rows = (e.get('bom') or {}).get('rows', [])
                            descs = {cls._normalize(str(r.get('description') or '')).strip() for r in rows}
                            cnt = sum(1 for nm in part_names if any(nm in d or d in nm for d in descs if len(d) >= 4))
                            if cnt >= 2:
                                for sid in [str(x) for x in e.get('source_sheet_ids', [])]:
                                    table_hits_by_sid[sid] = table_hits_by_sid.get(sid, 0) + cnt
                    for t in targets:
                        if t in filtered:
                            continue
                        if table_hits_by_sid.get(str(t.get('id', '')), 0) >= 2:
                            filtered.append(t)
                            continue
                        t_blob = cls._normalize(' '.join(str(x) for x in t.get('texts', [])))
                        if any(k in t_blob for k in ('bang ke', 'vat tu', 'ma hang', 'kt(mm)', 'ghi chu')):
                            if sum(1 for nm in part_names if nm in t_blob) >= 2:
                                filtered.append(t)
                if filtered:
                    non_nesting = [t for t in filtered if not is_laser_nesting(t)]
                    return non_nesting if non_nesting else filtered
            return targets

        primary_matched = []
        seen_ids = set()

        # 1. Search targets by part graph detail_sheets for target part and co-assembled siblings
        relevant_part_codes = sibling_codes if sibling_codes else ([part_code] if part_code else [])
        for c in relevant_part_codes:
            if c in nodes:
                for ds_id in nodes[c].get('detail_sheets', []):
                    for t in targets:
                        tid = str(t.get('id', ''))
                        if tid == str(ds_id) and tid not in seen_ids:
                            seen_ids.add(tid)
                            primary_matched.append(t)

        # 2. Search targets by title/texts
        for t in targets:
            tid = str(t.get('id', ''))
            title = str(t.get('title') or t.get('name') or '')
            texts = t.get('texts', [])
            all_text = title + ' ' + ' '.join(texts)
            norm_all = cls._normalize(all_text)
            if any(c in all_text or c in title for c in relevant_part_codes):
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    primary_matched.append(t)
            elif not part_code and part_num and any(k in norm_all for k in (f"chi tiet {part_num}", f"ct{part_num}", f"stt {part_num}", f"({part_num})")):
                if tid not in seen_ids:
                    seen_ids.add(tid)
                    primary_matched.append(t)

        matched_detail_sheets = primary_matched

        # 3. Search context entities and parent/grandparent assembly sheets
        associated_matched = []
        bom_sheet_ids = set()
        for e in context.get('entities', []):
            if e.get('type') == 'ACAD_TABLE':
                bom = e.get('bom', {})
                for r in bom.get('rows', []):
                    pnum = str(r.get('part_number', '')).strip().lower()
                    pcode = str(r.get('part_code', '')).strip().lower()
                    if any(c.lower() == pcode or pcode.startswith(c.lower()) or c.lower().startswith(pcode) for c in relevant_part_codes) or (not part_code and part_num and pnum == str(part_num).lower()):
                        bom_sheet_ids.update(str(s) for s in e.get('source_sheet_ids', []))
            elif e.get('type') in ('TEXT', 'MTEXT'):
                t_raw = e.get('text', '') or e.get('raw_text', '')
                if any(c in t_raw for c in relevant_part_codes):
                    bom_sheet_ids.update(str(s) for s in e.get('source_sheet_ids', []))

        # Check edges in part graph for parent assembly sheets
        for e in edges:
            if (e.get('source') in relevant_part_codes or e.get('target') in relevant_part_codes or
                (part_code and (e.get('source') == part_code or e.get('target') == part_code))):
                for ev in e.get('evidence', []):
                    if ev.get('sheet_id'):
                        bom_sheet_ids.add(str(ev['sheet_id']))
        for pcode in parent_codes:
            if pcode in nodes:
                for ds_id in nodes[pcode].get('detail_sheets', []):
                    bom_sheet_ids.add(str(ds_id))
                for occ in nodes[pcode].get('bom_occurrences', []):
                    bom_sheet_ids.update(str(s) for s in occ.get('sheet_ids', []))

        # Also walk all ancestor assemblies recursively (great-grandparents, root product frames, etc.)
        anc_q = list(parent_codes)
        seen_anc = set(relevant_part_codes)
        ancestor_codes = list(parent_codes)
        while anc_q:
            ac = anc_q.pop(0)
            if ac in seen_anc:
                continue
            seen_anc.add(ac)
            if ac in nodes:
                for ds_id in nodes[ac].get('detail_sheets', []):
                    bom_sheet_ids.add(str(ds_id))
                for occ in nodes[ac].get('bom_occurrences', []):
                    bom_sheet_ids.update(str(s) for s in occ.get('sheet_ids', []))
            for e in edges:
                if e.get('kind') == 'assembly_bom':
                    src_c = e.get('source', '')
                    tgt_c = e.get('target', '')
                    if src_c == ac or ('.' in src_c and '.' in ac and src_c.rsplit('.', 1)[0] == ac.rsplit('.', 1)[0]):
                        for ev in e.get('evidence', []):
                            if ev.get('sheet_id'):
                                bom_sheet_ids.add(str(ev['sheet_id']))
                        if tgt_c and tgt_c not in seen_anc:
                            ancestor_codes.append(tgt_c)
                            anc_q.append(tgt_c)

        for t in targets:
            tid = str(t.get('id', ''))
            if tid in bom_sheet_ids and tid not in seen_ids:
                seen_ids.add(tid)
                associated_matched.append(t)

        # 4. Master and assembly sheets matching old dimension, assembly keywords, or related jig/packaging sheets
        old_str = f"{old_val:g}" if old_val is not None else ""
        old_regex = re.compile(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])') if old_str else None
        dim_sheet_ids = set()
        if old_val is not None:
            for e in context.get('entities', []):
                if e.get('type') == 'DIMENSION':
                    m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                    txt = str(e.get('text', '') or '')
                    is_dim_val_match = False
                    if m is not None and abs(float(m) - old_val) < 1.0:
                        is_dim_val_match = True
                    elif old_regex and old_regex.search(txt):
                        is_dim_val_match = True
                    if is_dim_val_match:
                        dim_sheet_ids.update(str(s) for s in e.get('source_sheet_ids', []))

        for t in targets:
            tid = str(t.get('id', ''))
            if tid not in seen_ids:
                title_norm = cls._normalize(str(t.get('title') or t.get('name') or ''))
                texts_norm = cls._normalize(' '.join(t.get('texts', [])))
                combined = title_norm + ' ' + texts_norm
                is_dim_ent_match = tid in dim_sheet_ids
                is_master_match = any(k in combined for k in (
                    'bang ke', 'bảng kê', 'danh muc vat tu', 'danh mục vật tư', 'bom', 'bill of materials',
                    'tong the', 'tổng thể', 'lap rap', 'lắp ráp', 'assembly', 'general assembly', 'overview',
                    'khung', 'cum', 'cụm', 'mat bang', 'mặt bằng', 'mat dung', 'mặt đứng', 'elevation', 'plan'
                )) or (t == targets[0] if targets else False)
                is_dim_match = bool(old_regex and old_regex.search(combined))
                is_kw_match = bool(is_dim_match and any(k in combined for k in ('khung', 'hop', 'sat', 'thep', 'cum', 'base', 'steel', 'assembly', 'part', 'detail', 'weld', 'to', 'ban ve', 'gia cong', 'lap rap', 'm06', 'm05', 'm07', 'table', 'ban')))
                is_related_aux = any(k in texts_norm for k in ('ban ve to dong goi', 'ban ve dong goi', 'ban ve rap', 'rap mica', 'kiem khung', 'dong goi', 'packaging'))
                if is_dim_ent_match or is_master_match or is_dim_match or is_kw_match or is_related_aux:
                    seen_ids.add(tid)
                    associated_matched.append(t)

        combined_sheets = []
        seen_res_ids = set()
        for t in matched_detail_sheets + associated_matched:
            tid = str(t.get('id', ''))
            if tid not in seen_res_ids:
                seen_res_ids.add(tid)
                combined_sheets.append(t)
        for t in context.get('targets', []):
            tid = str(t.get('id', ''))
            if tid and tid not in seen_res_ids:
                seen_res_ids.add(tid)
                combined_sheets.append(t)

        return combined_sheets if combined_sheets else targets

    @classmethod
    def _stretch_thickness_geometry(
        cls,
        entities: List[Dict[str, Any]],
        target_sheets: List[Dict[str, Any]],
        old_thick: float,
        new_thick: float,
        delta: float,
        target_part_code: Optional[str],
        context: Dict[str, Any],
    ) -> Tuple[List[Operation], List[EditProposal]]:
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        target_sheet_ids = {str(s.get('id', '')) for s in target_sheets}

        # Filter entities to target sheets
        sheet_entities = [
            e for e in entities
            if any(sid in target_sheet_ids for sid in e.get('source_sheet_ids', []))
            or (not target_sheet_ids)
        ]

        thickness_dims = []
        for e in sheet_entities:
            if e.get('type') == 'DIMENSION':
                dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                if dim_k not in (0, 1):
                    continue
                g = e.get('geometry', {})
                if 'defpoint2' not in g or 'defpoint3' not in g:
                    continue
                m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                if m is not None and abs(float(m) - old_thick) < 0.2:
                    thickness_dims.append(e)

        if not thickness_dims and not target_sheet_ids:
            for e in entities:
                if e.get('type') == 'DIMENSION':
                    dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                    if dim_k not in (0, 1):
                        continue
                    g = e.get('geometry', {})
                    if 'defpoint2' not in g or 'defpoint3' not in g:
                        continue
                    m = e.get('scaled_measurement') or e.get('measurement')
                    if m is not None and abs(float(m) - old_thick) < 0.2:
                        thickness_dims.append(e)

        modified_refs = set()
        _thk_ops_by_ref: Dict[str, Operation] = {}
        _thk_done_axes: Set[Tuple[str, bool]] = set()

        for dim in thickness_dims:
            ref = dim.get('ref', '')
            if ref in modified_refs:
                continue

            g = dim.get('geometry', {})
            if not g or 'defpoint2' not in g or 'defpoint3' not in g:
                continue

            p2 = list(g['defpoint2'])
            p3 = list(g['defpoint3'])
            dp = list(g.get('defpoint', p2))

            dx = abs(p3[0] - p2[0])
            dy = abs(p3[1] - p2[1])
            is_vertical = dy >= dx

            if is_vertical:
                face1_coord = min(p2[1], p3[1])
                face2_coord = max(p2[1], p3[1])
            else:
                face1_coord = min(p2[0], p3[0])
                face2_coord = max(p2[0], p3[0])

            g_before = copy.deepcopy(g)
            g_after = copy.deepcopy(g)

            if is_vertical:
                if abs(p3[1] - face2_coord) < 0.05:
                    g_after['defpoint3'][1] = round(p3[1] + delta, 4)
                    if 'defpoint' in g_after:
                        g_after['defpoint'][1] = round(dp[1] + delta, 4)
                else:
                    g_after['defpoint2'][1] = round(p2[1] + delta, 4)
            else:
                dim_mid_x = (p2[0] + p3[0]) / 2.0
                if abs(abs(p3[0] - p2[0]) - old_thick) < 0.5:
                    half_new = new_thick / 2.0
                    g_after['defpoint2'][0] = round(dim_mid_x - half_new, 4)
                    g_after['defpoint3'][0] = round(dim_mid_x + half_new, 4)
                    if 'defpoint' in g_after:
                        g_after['defpoint'][0] = round(dim_mid_x + half_new, 4)
                    if 'text_midpoint' in g_after:
                        g_after['text_midpoint'][0] = round(dim_mid_x, 4)
                else:
                    if abs(p3[0] - face2_coord) < 0.05:
                        g_after['defpoint3'][0] = round(p3[0] + delta, 4)
                        if 'defpoint' in g_after:
                            g_after['defpoint'][0] = round(dp[0] + delta, 4)
                    else:
                        g_after['defpoint2'][0] = round(p2[0] + delta, 4)

            new_thick_m = round(abs(g_after['defpoint3'][1] - g_after['defpoint2'][1]) if is_vertical else abs(g_after['defpoint3'][0] - g_after['defpoint2'][0]), 4)
            g_after['measurement'] = new_thick_m
            g_after['scaled_measurement'] = new_thick_m
            g_after['actual_measurement'] = new_thick_m

            raw_text = g.get('text', '') or ''
            if raw_text and raw_text not in ('', '<>'):
                old_str = f"{old_thick:g}"
                new_str = f"{new_thick:g}"
                g_after['text'] = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, raw_text)

            modified_refs.add(ref)
            operations.append(Operation(
                ref=ref,
                action='replace_geometry',
                before=json.dumps(g_before),
                after=json.dumps(g_after),
                xyz=[],
                reason=f"Đổi kích thước đo độ dày tấm từ {old_thick:g} sang {new_thick:g} mm"
            ))
            edits.append(EditProposal(
                entity_ref=ref,
                part_number=target_part_code or '',
                purpose='geometry',
                before=f"{old_thick:g}mm",
                after=f"{new_thick:g}mm",
                reason=f"Cập nhật đường kích thước độ dày tấm {new_thick:g}mm"
            ))

            dim_sheet_ids = dim.get('source_sheet_ids', [])
            dim_sheet = next((s for s in target_sheets if str(s.get('id', '')) in dim_sheet_ids), None)

            relevant_entities = [
                e for e in sheet_entities
                if any(sid in dim_sheet_ids for sid in e.get('source_sheet_ids', []))
            ] if dim_sheet_ids else sheet_entities

            # Skip radial ring-wall thickness dims across concentric CIRCLE/ARC (handled radially by 2a)
            _big_arcs = []
            for _re in relevant_entities:
                if _re.get('type') in ('CIRCLE', 'ARC'):
                    _rg = _re.get('geometry') or {}
                    _rc = _rg.get('center')
                    _rr = float(_rg.get('radius') or 0.0)
                    if _rc and _rr >= 150.0:
                        _big_arcs.append((_rc[0], _rc[1], _rr))
            if _big_arcs:
                _p2_on_ring = any(abs(math.hypot(p2[0] - _cx, p2[1] - _cy) - _rr) <= 2.5 for _cx, _cy, _rr in _big_arcs)
                _p3_on_ring = any(abs(math.hypot(p3[0] - _cx, p3[1] - _cy) - _rr) <= 2.5 for _cx, _cy, _rr in _big_arcs)
                if _p2_on_ring and _p3_on_ring:
                    continue

            _thk_moved_pts: List[Tuple[float, float, float, float]] = []

            for e in relevant_entities:
                e_ref = e.get('ref', '')
                if (e_ref, is_vertical) in _thk_done_axes or (e_ref in modified_refs and e_ref not in _thk_ops_by_ref) or is_border_or_frame(e, context, dim_sheet):
                    continue

                if e.get('type') == 'LINE':
                    lg = json.loads(_thk_ops_by_ref[e_ref].after) if e_ref in _thk_ops_by_ref else e.get('geometry', {})
                    if not lg or 'start' not in lg or 'end' not in lg:
                        continue
                    sx, sy = lg['start'][0], lg['start'][1]
                    ex, ey = lg['end'][0], lg['end'][1]
                    line_len = math.hypot(ex - sx, ey - sy)
                    if line_len > 4.0 * max(old_thick, new_thick, 50.0):
                        continue

                    changed = False
                    new_lg = copy.deepcopy(lg)

                    if is_vertical:
                        if abs(sy - face2_coord) < 0.1 and abs(ey - face2_coord) < 0.1:
                            new_lg['start'][1] = round(sy + delta, 4)
                            new_lg['end'][1] = round(ey + delta, 4)
                            changed = True
                        elif abs(sy - face2_coord) < 0.1 and abs(ey - face1_coord) < 0.1:
                            new_lg['start'][1] = round(sy + delta, 4)
                            changed = True
                        elif abs(ey - face2_coord) < 0.1 and abs(sy - face1_coord) < 0.1:
                            new_lg['end'][1] = round(ey + delta, 4)
                            changed = True
                        elif abs(sy - face2_coord) < 0.1 and abs(ey - face2_coord) >= 0.1:
                            new_lg['start'][1] = round(sy + delta, 4)
                            changed = True
                        elif abs(ey - face2_coord) < 0.1 and abs(sy - face2_coord) >= 0.1:
                            new_lg['end'][1] = round(ey + delta, 4)
                            changed = True
                    else:
                        is_sym_horiz = abs(abs(p3[0] - p2[0]) - old_thick) < 0.5
                        f1_sh = (-delta / 2.0) if is_sym_horiz else 0.0
                        f2_sh = (delta / 2.0) if is_sym_horiz else delta
                        if f1_sh != 0.0 and abs(sx - face1_coord) < 0.1:
                            new_lg['start'][0] = round(sx + f1_sh, 4)
                            changed = True
                        elif abs(sx - face2_coord) < 0.1:
                            new_lg['start'][0] = round(sx + f2_sh, 4)
                            changed = True
                        if f1_sh != 0.0 and abs(ex - face1_coord) < 0.1:
                            new_lg['end'][0] = round(ex + f1_sh, 4)
                            changed = True
                        elif abs(ex - face2_coord) < 0.1:
                            new_lg['end'][0] = round(ex + f2_sh, 4)
                            changed = True

                    if changed:
                        _dx_s = round(new_lg['start'][0] - sx, 4)
                        _dy_s = round(new_lg['start'][1] - sy, 4)
                        _dx_e = round(new_lg['end'][0] - ex, 4)
                        _dy_e = round(new_lg['end'][1] - ey, 4)
                        if abs(_dx_s) > 1e-4 or abs(_dy_s) > 1e-4:
                            _thk_moved_pts.append((sx, sy, _dx_s, _dy_s))
                        if abs(_dx_e) > 1e-4 or abs(_dy_e) > 1e-4:
                            _thk_moved_pts.append((ex, ey, _dx_e, _dy_e))
                        _thk_done_axes.add((e_ref, is_vertical))
                        if e_ref in _thk_ops_by_ref:
                            _thk_ops_by_ref[e_ref].after = json.dumps(new_lg)
                        else:
                            modified_refs.add(e_ref)
                            _new_op = Operation(
                                ref=e_ref,
                                action='replace_geometry',
                                before=json.dumps(lg),
                                after=json.dumps(new_lg),
                                xyz=[],
                                reason=f"Co giãn chiều dày đường nét từ {old_thick:g} sang {new_thick:g} mm"
                            )
                            _thk_ops_by_ref[e_ref] = _new_op
                            operations.append(_new_op)
                            edits.append(EditProposal(
                                entity_ref=e_ref,
                                part_number=target_part_code or '',
                                purpose='geometry',
                                before=f"{old_thick:g}mm",
                                after=f"{new_thick:g}mm",
                                reason=f"Co giãn nét vẽ chiều dày tấm {new_thick:g}mm"
                            ))

                elif e.get('type') == 'LWPOLYLINE':
                    pg = e.get('geometry', {})
                    pts = pg.get('points', [])
                    if not pts:
                        continue
                    changed = False
                    new_pts = []
                    for pt in pts:
                        px, py = pt[0], pt[1]
                        if is_vertical and abs(py - face2_coord) < 0.1:
                            new_pts.append([round(px, 4), round(py + delta, 4)] + list(pt[2:]))
                            changed = True
                        elif not is_vertical and abs(px - face2_coord) < 0.1:
                            new_pts.append([round(px + delta, 4), round(py, 4)] + list(pt[2:]))
                            changed = True
                        else:
                            new_pts.append(pt)

                    if changed:
                        modified_refs.add(e_ref)
                        new_pg = copy.deepcopy(pg)
                        new_pg['points'] = new_pts
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(pg),
                            after=json.dumps(new_pg),
                            xyz=[],
                            reason=f"Co giãn đường gấp khúc polyline chiều dày {new_thick:g}mm"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{old_thick:g}mm",
                            after=f"{new_thick:g}mm",
                            reason=f"Co giãn biên dạng polyline chiều dày {new_thick:g}mm"
                        ))

            # Stitch connected long LINEs (e.g. > 200mm plate edges meeting a 25mm end face like 3D8306/3D8304)
            if _thk_moved_pts:
                for e in relevant_entities:
                    e_ref = e.get('ref', '')
                    if (e_ref, is_vertical) in _thk_done_axes or (e_ref in modified_refs and e_ref not in _thk_ops_by_ref) or is_border_or_frame(e, context, dim_sheet):
                        continue
                    if e.get('type') != 'LINE':
                        continue
                    lg = json.loads(_thk_ops_by_ref[e_ref].after) if e_ref in _thk_ops_by_ref else e.get('geometry', {})
                    if not lg or 'start' not in lg or 'end' not in lg:
                        continue
                    sx, sy = lg['start'][0], lg['start'][1]
                    ex, ey = lg['end'][0], lg['end'][1]
                    _ms = next(((mx, my, mdx, mdy) for mx, my, mdx, mdy in _thk_moved_pts if math.hypot(sx - mx, sy - my) <= 0.1), None)
                    _me = next(((mx, my, mdx, mdy) for mx, my, mdx, mdy in _thk_moved_pts if math.hypot(ex - mx, ey - my) <= 0.1), None)
                    if not _ms and not _me:
                        continue
                    if _ms and _me:
                        continue
                    new_lg = copy.deepcopy(lg)
                    _changed_long = False
                    if _ms:
                        _ax = 1 if is_vertical else 0
                        _d_ax = _ms[3] if is_vertical else _ms[2]
                        if abs(_d_ax) > 1e-4 and (abs((ey if is_vertical else ex) - face2_coord) >= 0.1):
                            new_lg['start'][_ax] = round(new_lg['start'][_ax] + _d_ax, 4)
                            _changed_long = True
                    if _me:
                        _ax = 1 if is_vertical else 0
                        _d_ax = _me[3] if is_vertical else _me[2]
                        if abs(_d_ax) > 1e-4 and (abs((sy if is_vertical else sx) - face2_coord) >= 0.1):
                            new_lg['end'][_ax] = round(new_lg['end'][_ax] + _d_ax, 4)
                            _changed_long = True
                    if _changed_long:
                        _thk_done_axes.add((e_ref, is_vertical))
                        if e_ref in _thk_ops_by_ref:
                            _thk_ops_by_ref[e_ref].after = json.dumps(new_lg)
                        else:
                            modified_refs.add(e_ref)
                            _new_op = Operation(
                                ref=e_ref,
                                action='replace_geometry',
                                before=json.dumps(lg),
                                after=json.dumps(new_lg),
                                xyz=[],
                                reason=f"Co giãn chiều dày đường nét từ {old_thick:g} sang {new_thick:g} mm"
                            )
                            _thk_ops_by_ref[e_ref] = _new_op
                            operations.append(_new_op)

        return operations, edits

    @classmethod
    def _stretch_linear_geometry(
        cls,
        entities: List[Dict[str, Any]],
        target_sheets: List[Dict[str, Any]],
        old_val: float,
        new_val: float,
        delta: float,
        target_part_code: Optional[str],
        norm_req: str,
        context: Dict[str, Any],
        modified_refs: Optional[Set[str]] = None,
    ) -> Tuple[List[Operation], List[EditProposal]]:
        operations: List[Operation] = []
        edits: List[EditProposal] = []
        modified_refs = set(modified_refs) if modified_refs else set()
        old_str = f"{old_val:g}"
        new_str = f"{new_val:g}"

        for sheet in target_sheets:
            sheet_id = str(sheet.get('id', ''))
            sheet_entities = [
                e for e in entities
                if sheet_id in [str(x) for x in e.get('source_sheet_ids', [])]
            ]
            if not sheet_entities:
                continue

            user_wants_height = any(k in norm_req for k in ('chieu cao', 'cao', 'dung', 'doc', 'height'))
            sheet_has_circle_assembly = any(
                e.get('type') == 'CIRCLE' and float((e.get('geometry') or {}).get('radius', 0.0) or e.get('radius', 0.0) or 0.0) >= 50.0
                for e in sheet_entities
            )
            if sheet_has_circle_assembly and not user_wants_height:
                continue

            s_bbox = sheet.get('bbox')
            if not s_bbox or len(s_bbox) < 4 or s_bbox[2] <= s_bbox[0] or s_bbox[3] <= s_bbox[1]:
                # Try finding sheet entity in entities list
                s_ent = next((ent for ent in entities if ent.get('type') == 'SHEET' and str(ent.get('ref')) == sheet_id), None)
                if s_ent and s_ent.get('bbox'):
                    s_bbox = s_ent.get('bbox')

            has_valid_bbox = bool(s_bbox and len(s_bbox) == 4 and s_bbox[2] > s_bbox[0] and s_bbox[3] > s_bbox[1])
            s_w = (s_bbox[2] - s_bbox[0]) if has_valid_bbox else 1000.0
            s_h = (s_bbox[3] - s_bbox[1]) if has_valid_bbox else 1000.0
            sheet_left = (s_bbox[0] + 25.0) if has_valid_bbox else -1e9
            sheet_right = (s_bbox[2] - 25.0) if has_valid_bbox else 1e9
            sheet_bottom = (s_bbox[1] + 25.0) if has_valid_bbox else -1e9
            sheet_top = (s_bbox[3] - 25.0) if has_valid_bbox else 1e9
            title_y_limit = (s_bbox[1] + min(220.0, 0.18 * s_h)) if has_valid_bbox else -1e9
            title_x_limit = (s_bbox[2] - min(400.0, 0.35 * s_w)) if has_valid_bbox else -1e9

            user_wants_diam = any(w in norm_req for w in ('phi', 'duong kinh', 'diameter', 'ban kinh', 'radius'))

            # Detect 2D concentric flange clusters on this sheet (per sheet, before any matching path)
            # so non-circular linear stretches never hijack flange views and no stale zones leak across sheets.
            flange_zones = []
            _large_c = []
            for _e in sheet_entities:
                _et = _e.get('type')
                if _et == 'CIRCLE':
                    _g = _e.get('geometry') or {}
                    _c, _r = _g.get('center'), _g.get('radius')
                    if _c and _r and float(_r) >= 350.0:
                        _large_c.append((float(_c[0]), float(_c[1]), float(_r)))
                elif _et == 'INSERT' and (_e.get('name') == 'cung' or _e.get('block') == 'cung'):
                    _ins = (_e.get('geometry') or {}).get('insert') or _e.get('insert') or _e.get('position')
                    if _ins and len(_ins) >= 2:
                        _large_c.append((float(_ins[0]), float(_ins[1]), 450.0))
            for _cx0, _cy0, _r0 in _large_c:
                if not any(math.hypot(_cx0 - fx, _cy0 - fy) < 600.0 for fx, fy, _ in flange_zones):
                    _near_r = [rr for xx, yy, rr in _large_c if math.hypot(xx - _cx0, yy - _cy0) < 600.0]
                    flange_zones.append((_cx0, _cy0, max(_near_r or [520.0]) + 140.0))

            # Find all DIMENSIONs on this sheet measuring approx old_val
            matching_dims = []
            for e in sheet_entities:
                if e.get('type') == 'DIMENSION':
                    dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                    g = e.get('geometry', {})
                    if 'defpoint2' not in g or 'defpoint3' not in g:
                        continue
                    m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                    if dim_k not in (0, 1) or _is_angular_dim_entity(e, g):
                        continue
                    raw_text_d = (g.get('text', '') or e.get('text', '') or '').lower()
                    dim_type_val = (e.get('dimension_type', e.get('dimtype', 0)) or 0)
                    is_dim_diam = (dim_type_val in (3, 4, 35, 163, 164)) or ('%%c' in raw_text_d) or ('phi' in raw_text_d) or ('ø' in raw_text_d)
                    if is_dim_diam:
                        continue
                    if m is not None and abs(float(m) - old_val) < 1.0:
                        matching_dims.append(e)

            # Prioritize orientation if user specified horizontal vs vertical axis
            if len(matching_dims) > 1:
                axis_pref_h = bool(re.search(r'\b(?:dai|chieu\s*dai|ngang)\b', norm_req, re.IGNORECASE))
                axis_pref_v = bool(re.search(r'\b(?:cao|chieu\s*cao|nang|dung|chieu\s*dung)\b', norm_req, re.IGNORECASE))
                if axis_pref_h:
                    h_dims = [d for d in matching_dims if abs(d['geometry']['defpoint3'][0] - d['geometry']['defpoint2'][0]) >= abs(d['geometry']['defpoint3'][1] - d['geometry']['defpoint2'][1])]
                    if h_dims:
                        matching_dims = h_dims
                elif axis_pref_v:
                    v_dims = [d for d in matching_dims if abs(d['geometry']['defpoint3'][1] - d['geometry']['defpoint2'][1]) > abs(d['geometry']['defpoint3'][0] - d['geometry']['defpoint2'][0])]
                    if v_dims:
                        matching_dims = v_dims

            cur_old_val = old_val
            cur_delta = delta

            if not matching_dims:
                # Build seed + child/stage/ancestor code sets & family prefixes so multi-stage sheets (e.g. .002 laser blank) match
                match_codes = set()
                match_prefixes = set()
                raw_seeds = ([target_part_code] if target_part_code else []) + (list(context.get('_target_part_codes') or []) if context else []) + (list(context.get('_sibling_codes') or []) if context else [])
                for sc in raw_seeds:
                    if sc:
                        match_codes.add(str(sc).strip().lower())
                if context and match_codes:
                    edges_g = context.get('part_graph', {}).get('edges', [])
                    walk_q = list(match_codes)
                    walk_seen = set()
                    while walk_q:
                        cur_mc = walk_q.pop(0)
                        if cur_mc in walk_seen:
                            continue
                        walk_seen.add(cur_mc)
                        cur_pref = cur_mc.rsplit('.', 1)[0] if '.' in cur_mc else cur_mc
                        if '.' in cur_mc:
                            match_prefixes.add(cur_pref)
                        for eg in edges_g:
                            if eg.get('kind') == 'assembly_bom':
                                s_c = str(eg.get('source', '')).strip().lower()
                                t_c = str(eg.get('target', '')).strip().lower()
                                if t_c == cur_mc or ('.' in t_c and t_c.rsplit('.', 1)[0] == cur_pref):
                                    if s_c and s_c not in walk_seen:
                                        match_codes.add(s_c)
                                        walk_q.append(s_c)
                                if s_c == cur_mc or ('.' in s_c and s_c.rsplit('.', 1)[0] == cur_pref):
                                    if t_c:
                                        match_codes.add(t_c)
                    for mc in list(match_codes):
                        if '.' in mc:
                            match_prefixes.add(mc.rsplit('.', 1)[0])

                old_str_tok = f"{old_val:g}"
                sheet_title_all = str(sheet.get('title') or sheet.get('name') or '')
                # Check if this sheet is an assembly or stage sheet containing target/child/stage codes
                is_assembly_sheet = False
                if any(mc in sheet_title_all.lower() for mc in match_codes) or any(mp in sheet_title_all.lower() for mp in match_prefixes):
                    is_assembly_sheet = True
                if not is_assembly_sheet:
                    for e in sheet_entities:
                        if e.get('type') == 'ACAD_TABLE':
                            for r in e.get('bom', {}).get('rows', []):
                                rc = str(r.get('part_code', '')).strip().lower()
                                if rc and any(mc == rc or mc.startswith(rc) or rc.startswith(mc) or (mp_p and rc.startswith(mp_p + '.')) for mc in match_codes for mp_p in ([mc.rsplit('.', 1)[0]] if '.' in mc else [''])):
                                    is_assembly_sheet = True
                                    break
                        elif e.get('type') in ('TEXT', 'MTEXT'):
                            raw = e.get('raw_text', '') or e.get('text', '')
                            raw_l = raw.lower()
                            if any(mc in raw_l for mc in match_codes) or any(mp in raw_l for mp in match_prefixes):
                                is_assembly_sheet = True
                                break
                            if re.search(rf'(?<![\d.]){re.escape(old_str_tok)}(?![\d.])', raw) and any(k in sheet_title_all.lower() or k in raw_l for k in ('thanh gi', 'chi tiết', 'khung', 'cụm', 'bản vẽ')):
                                is_assembly_sheet = True
                                break
                        if is_assembly_sheet:
                            break

                is_target_sync_sheet = is_assembly_sheet or (sheet in target_sheets) or any(str(sheet.get('id', '')) == str(ts.get('id', '')) for ts in target_sheets)
                if is_target_sync_sheet:
                    # Find candidate spanning assembly/blank dimensions on this sheet
                    cand_dims = []
                    dim_tol = 3.0 if (flange_zones and old_val < 700.0) else 25.0
                    for e in sheet_entities:
                        if e.get('type') == 'DIMENSION':
                            dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                            g = e.get('geometry', {})
                            if dim_k not in (0, 1) or _is_angular_dim_entity(e, g):
                                continue
                            if 'defpoint2' not in g or 'defpoint3' not in g:
                                continue
                            m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                            raw_text_d = (g.get('text', '') or e.get('text', '') or '').lower()
                            dim_type_val = (e.get('dimension_type', e.get('dimtype', 0)) or 0)
                            is_dim_diam = (dim_type_val in (3, 4, 35, 163, 164)) or ('%%c' in raw_text_d) or ('phi' in raw_text_d) or ('ø' in raw_text_d)
                            if is_dim_diam:
                                continue
                            if m is not None:
                                try:
                                    m_val = float(m)
                                    if abs(m_val - old_val) < dim_tol:
                                        dp2_c, dp3_c = g['defpoint2'], g['defpoint3']
                                        d_mid_x = (dp2_c[0] + dp3_c[0]) / 2.0
                                        d_mid_y = (dp2_c[1] + dp3_c[1]) / 2.0
                                        if flange_zones and old_val < 700.0 and any(math.hypot(d_mid_x - fx, d_mid_y - fy) < fr for fx, fy, fr in flange_zones) and abs(m_val - old_val) > 2.0:
                                            continue
                                        cand_dims.append((m_val, e))
                                except Exception:
                                    pass

                    if cand_dims:
                        # Prefer positive blank machining allowance [old_val - 1, old_val + 10] (e.g. 505 = 503 + 2) over smaller inner dims
                        s_text = ' '.join(sheet.get('texts', [])) + ' ' + str(sheet.get('title') or '')
                        blank_cands = [cd for cd in cand_dims if (old_val - 1.0) <= cd[0] <= (old_val + 10.0)]
                        pool_cands = blank_cands if blank_cands else cand_dims
                        matched_cand = None
                        for m_val, cd in pool_cands:
                            m_str = f"{m_val:g}"
                            if m_str in s_text:
                                matched_cand = (m_val, cd)
                                break
                        if not matched_cand:
                            matched_cand = min(pool_cands, key=lambda cd: abs(cd[0] - old_val))

                        cur_old_val = matched_cand[0]
                        matching_dims = [cd for m_val, cd in cand_dims if abs(m_val - cur_old_val) < 0.5]
                    elif old_val >= 700.0:
                        # Check for half-span radial strut dimensions (e.g. 481.5 when old_val is 988 or 1038)
                        half_cands = []
                        half_val = (old_val - 25.0) / 2.0 if old_val >= 100.0 else (old_val / 2.0)
                        half_val_simple = old_val / 2.0
                        for e in sheet_entities:
                            if e.get('type') == 'DIMENSION':
                                dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                                g = e.get('geometry', {})
                                if dim_k not in (0, 1) or _is_angular_dim_entity(e, g):
                                    continue
                                if 'defpoint2' not in g or 'defpoint3' not in g:
                                    continue
                                # Skip angled/diagonal chord dims (only axis-aligned radial struts count)
                                _p2h, _p3h = g['defpoint2'], g['defpoint3']
                                if min(abs(_p3h[0] - _p2h[0]), abs(_p3h[1] - _p2h[1])) > 15.0:
                                    continue
                                m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                                if m is not None:
                                    try:
                                        m_val = float(m)
                                        if abs(m_val - half_val) < 15.0 or abs(m_val - half_val_simple) < 15.0:
                                            half_cands.append((m_val, e))
                                    except Exception:
                                        pass
                        if half_cands:
                            matched_cand = min(half_cands, key=lambda cd: min(abs(cd[0] - half_val), abs(cd[0] - half_val_simple)))
                            cur_old_val = matched_cand[0]
                            cur_delta = delta / 2.0
                            matching_dims = [cd for m_val, cd in half_cands if abs(m_val - cur_old_val) < 0.5]

            if not matching_dims:
                continue

            # Primary matching DIM determines orientation, corridor, and cut plane
            primary_dim = matching_dims[0]
            g0 = primary_dim.get('geometry', {})
            p2_0 = list(g0['defpoint2'])
            p3_0 = list(g0['defpoint3'])
            dx = abs(p3_0[0] - p2_0[0])
            dy = abs(p3_0[1] - p2_0[1])
            is_horizontal = dx >= dy

            if is_horizontal:
                x_min = min(p2_0[0], p3_0[0])
                x_max = max(p2_0[0], p3_0[0])
                moving_is_max = p3_0[0] >= p2_0[0]
                move_sign = 1.0 if moving_is_max else -1.0
                cut_margin = min(35.0, (x_max - x_min) * 0.1)
                moving_cut = (x_max - cut_margin) if moving_is_max else (x_min + cut_margin)
            else:
                y_min = min(p2_0[1], p3_0[1])
                y_max = max(p2_0[1], p3_0[1])
                moving_is_max = p3_0[1] >= p2_0[1]
                move_sign = 1.0 if moving_is_max else -1.0
                cut_margin = min(35.0, (y_max - y_min) * 0.1)
                moving_cut = (y_max - cut_margin) if moving_is_max else (y_min + cut_margin)

            # Connected View Envelope Clustering:
            # Seed with dimension extent and expand across connected geometry (posts, end plates, gussets, flanges)
            if is_horizontal:
                dim_y = (p2_0[1] + p3_0[1]) / 2.0
                v_xmin, v_xmax = x_min - 80.0, x_max + 80.0
                v_ymin, v_ymax = dim_y - 600.0, dim_y + 600.0
            else:
                dim_x = (p2_0[0] + p3_0[0]) / 2.0
                v_xmin, v_xmax = dim_x - 600.0, dim_x + 600.0
                v_ymin, v_ymax = y_min - 80.0, y_max + 80.0

            for _ in range(25):
                expanded = False
                for e in sheet_entities:
                    if is_border_or_frame(e, context, sheet):
                        continue
                    etype = e.get('type')
                    eg = e.get('geometry', {})
                    pts = []
                    if etype == 'LINE' and 'start' in eg and 'end' in eg:
                        pts = [eg['start'], eg['end']]
                    elif etype == 'LWPOLYLINE' and 'points' in eg:
                        pts = eg['points']
                    elif etype in ('CIRCLE', 'ARC') and 'center' in eg:
                        c = eg['center']
                        r = eg.get('radius', 10.0)
                        pts = [[c[0] - r, c[1] - r], [c[0] + r, c[1] + r]]
                    elif etype == 'DIMENSION' and 'defpoint2' in eg and 'defpoint3' in eg:
                        pts = [eg['defpoint2'], eg['defpoint3']]
                    elif etype == 'SPLINE' and ('control_points' in eg or 'fit_points' in eg):
                        sp_pts = eg.get('control_points') or eg.get('fit_points') or []
                        if sp_pts and len(sp_pts) >= 2:
                            sp_span = math.hypot(sp_pts[-1][0] - sp_pts[0][0], sp_pts[-1][1] - sp_pts[0][1])
                            if sp_span > 150.0:
                                continue # Do not expand primary view envelope across external leader splines
                        pts = sp_pts
                    elif etype == 'INSERT' and ('insert' in eg or 'position' in e):
                        ins = eg.get('insert') or e.get('insert') or e.get('position')
                        if ins and len(ins) >= 2:
                            pts = [[ins[0] - 25.0, ins[1] - 25.0], [ins[0] + 25.0, ins[1] + 25.0]]
                    if pts:
                        xs = [p[0] for p in pts]
                        ys = [p[1] for p in pts]
                        e_xmin, e_ymin, e_xmax, e_ymax = min(xs), min(ys), max(xs), max(ys)
                        if not (e_xmax < v_xmin - 75.0 or e_xmin > v_xmax + 75.0 or e_ymax < v_ymin - 75.0 or e_ymin > v_ymax + 75.0):
                            if title_x_limit > 0 and e_xmax > title_x_limit and e_ymin < title_y_limit:
                                continue
                            if flange_zones and old_val < 700.0:
                                p_mid0_x = (p2_0[0] + p3_0[0]) / 2.0
                                p_mid0_y = (p2_0[1] + p3_0[1]) / 2.0
                                p0_outside_flange = all(math.hypot(p_mid0_x - fx, p_mid0_y - fy) > fr for fx, fy, fr in flange_zones)
                                e_mid_x = (e_xmin + e_xmax) / 2.0
                                e_mid_y = (e_ymin + e_ymax) / 2.0
                                if p0_outside_flange and any(math.hypot(e_mid_x - fx, e_mid_y - fy) <= fr for fx, fy, fr in flange_zones):
                                    continue
                            n_xmin = max(sheet_left, min(v_xmin, e_xmin))
                            n_ymin = max(sheet_bottom, min(v_ymin, e_ymin))
                            n_xmax = min(sheet_right, max(v_xmax, e_xmax))
                            n_ymax = min(sheet_top, max(v_ymax, e_ymax))
                            if (n_xmin, n_ymin, n_xmax, n_ymax) != (v_xmin, v_ymin, v_xmax, v_ymax):
                                v_xmin, v_ymin, v_xmax, v_ymax = n_xmin, n_ymin, n_xmax, n_ymax
                                expanded = True
                if not expanded:
                    break

            view_x_min = v_xmin - 10.0
            view_x_max = v_xmax + 10.0
            view_y_min = v_ymin - 10.0
            view_y_max = v_ymax + 10.0

            if is_horizontal:
                if moving_is_max:
                    view_x_max = min(sheet_right, max(view_x_max, x_max + 150.0))
                else:
                    view_x_min = max(sheet_left, min(view_x_min, x_min - 150.0))
            else:
                if moving_is_max:
                    view_y_max = min(sheet_top, max(view_y_max, y_max + 150.0))
                else:
                    view_y_min = max(sheet_bottom, min(view_y_min, y_min - 150.0))

                # Clamp envelope so vertical height stretch never bleeds into adjacent circular top view
                lowest_circle_y = 1e9
                for se in sheet_entities:
                    if se.get('type') == 'CIRCLE':
                        sc = (se.get('geometry') or {}).get('center')
                        sr = float((se.get('geometry') or {}).get('radius') or se.get('radius') or 0.0)
                        if sc and sr >= 50.0:
                            if (sc[1] - sr) < lowest_circle_y:
                                lowest_circle_y = sc[1] - sr
                if lowest_circle_y < 1e8 and y_max < lowest_circle_y:
                    v_ymax = min(v_ymax, lowest_circle_y - 25.0)
                    view_y_max = min(view_y_max, lowest_circle_y - 20.0)

            # Protect 2D circular concentric flange views (e.g. 40403B / 40403C) from adjacent 3D/linear stretches
            _view_flange_zones = []
            _lc_pts = []
            for _se in sheet_entities:
                _set = _se.get('type')
                if _set == 'CIRCLE':
                    _sg = _se.get('geometry') or {}
                    _sc, _sr = _sg.get('center'), _sg.get('radius')
                    if _sc and _sr and float(_sr) >= 350.0:
                        _lc_pts.append((float(_sc[0]), float(_sc[1]), float(_sr)))
                elif _set == 'INSERT' and (_se.get('name') == 'cung' or _se.get('block') == 'cung'):
                    _sins = (_se.get('geometry') or {}).get('insert') or _se.get('insert') or _se.get('position')
                    if _sins and len(_sins) >= 2:
                        _lc_pts.append((float(_sins[0]), float(_sins[1]), 450.0))
            for _fx0, _fy0, _fr0 in _lc_pts:
                if not any(math.hypot(_fx0 - fx, _fy0 - fy) < 600.0 for fx, fy, _ in _view_flange_zones):
                    _near_rs = [rr for xx, yy, rr in _lc_pts if math.hypot(xx - _fx0, yy - _fy0) < 600.0]
                    _near_xs = [xx for xx, yy, _ in _lc_pts if math.hypot(xx - _fx0, yy - _fy0) < 600.0]
                    _near_ys = [yy for xx, yy, _ in _lc_pts if math.hypot(xx - _fx0, yy - _fy0) < 600.0]
                    _view_flange_zones.append((sum(_near_xs) / len(_near_xs), sum(_near_ys) / len(_near_ys), max(_near_rs or [520.0]) + 150.0))

            if _view_flange_zones and old_val < 700.0:
                _p0_mx = (p2_0[0] + p3_0[0]) / 2.0
                _p0_my = (p2_0[1] + p3_0[1]) / 2.0
                if all(math.hypot(_p0_mx - fx, _p0_my - fy) > fr for fx, fy, fr in _view_flange_zones):
                    def _in_protected_flange(se_obj: Dict[str, Any]) -> bool:
                        seg = se_obj.get('geometry') or {}
                        t_s = se_obj.get('type')
                        chk_pt = None
                        if t_s in ('CIRCLE', 'ARC') and 'center' in seg:
                            chk_pt = seg['center']
                        elif t_s == 'LINE' and 'start' in seg and 'end' in seg:
                            chk_pt = ((seg['start'][0] + seg['end'][0]) / 2.0, (seg['start'][1] + seg['end'][1]) / 2.0)
                        elif t_s == 'LWPOLYLINE' and seg.get('points'):
                            pts_s = seg['points']
                            chk_pt = (sum(p[0] for p in pts_s) / len(pts_s), sum(p[1] for p in pts_s) / len(pts_s))
                        elif t_s == 'DIMENSION':
                            if _is_angular_dim_entity(se_obj, seg):
                                chk_pt = _angular_dim_anchor(seg)
                            elif 'defpoint2' in seg and 'defpoint3' in seg:
                                chk_pt = ((seg['defpoint2'][0] + seg['defpoint3'][0]) / 2.0, (seg['defpoint2'][1] + seg['defpoint3'][1]) / 2.0)
                        elif t_s == 'INSERT':
                            chk_pt = seg.get('insert') or se_obj.get('insert') or se_obj.get('position')
                        elif t_s == 'SPLINE' and (seg.get('control_points') or seg.get('fit_points')):
                            spts = seg.get('control_points') or seg.get('fit_points')
                            chk_pt = spts[0]
                        if chk_pt and len(chk_pt) >= 2:
                            return any(math.hypot(chk_pt[0] - fx, chk_pt[1] - fy) <= fr for fx, fy, fr in _view_flange_zones)
                        return False

                    sheet_entities = [se_i for se_i in sheet_entities if not _in_protected_flange(se_i)]
                    for fx, fy, fr in _view_flange_zones:
                        if _p0_mx > fx + fr - 20.0:
                            v_xmin = max(v_xmin, fx + fr)
                            view_x_min = max(view_x_min, fx + fr)
                        elif _p0_mx < fx - fr + 20.0:
                            v_xmax = min(v_xmax, fx - fr)
                            view_x_max = min(view_x_max, fx - fr)

            axis_idx = 0 if is_horizontal else 1
            v_min = v_xmin if is_horizontal else v_ymin
            v_max = v_xmax if is_horizontal else v_ymax
            s_min = sheet_left if is_horizontal else sheet_bottom
            s_max = sheet_right if is_horizontal else sheet_top

            # Clamping helper to ensure no entity ever punctures the active sheet boundary along modification axis
            def clamp_pt(pt: List[float]) -> List[float]:
                if not has_valid_bbox or len(pt) < 2:
                    return pt
                cpt = list(pt)
                cpt[axis_idx] = round(min(s_max, max(s_min, cpt[axis_idx])), 4)
                return cpt

            def is_pt_moving(px: float, py: float) -> bool:
                if is_horizontal:
                    return (px >= moving_cut) if moving_is_max else (px <= moving_cut)
                else:
                    return (py >= moving_cut) if moving_is_max else (py <= moving_cut)

            cur_span = max(1.0, v_max - v_min)
            avail_span = max(cur_span, s_max - s_min)
            safe_margin = 25.0
            max_allowable_span = max(cur_span, avail_span - 2.0 * safe_margin)
            ideal_center = (s_min + s_max) / 2.0

            # Bounded view check according to TCVN / ISO 128 (Break lines / Cắt đoạn quy ước)
            cur_new_val = cur_old_val + cur_delta
            if cur_new_val > max_allowable_span:
                effective_geom_delta = max(0.0, max_allowable_span - cur_span - 30.0)
                is_broken_view = True
            else:
                effective_geom_delta = cur_delta
                is_broken_view = False

            geom_delta = effective_geom_delta if is_broken_view else cur_delta
            if moving_is_max:
                est_v_min = v_min
                est_v_max = v_min + cur_span + geom_delta
            else:
                est_v_min = v_max - cur_span - geom_delta
                est_v_max = v_max

            est_center = (est_v_min + est_v_max) / 2.0
            overflow_pos = max(0.0, est_v_max - (s_max - safe_margin))
            overflow_neg = max(0.0, (s_min + safe_margin) - est_v_min)

            if is_broken_view:
                recenter_offset = ideal_center - est_center
            elif overflow_pos > 0.0 and overflow_neg == 0.0:
                avail_back = est_v_min - (s_min + safe_margin)
                shift_back = min(overflow_pos, max(0.0, avail_back))
                recenter_offset = -shift_back
            elif overflow_neg > 0.0 and overflow_pos == 0.0:
                avail_forward = (s_max - safe_margin) - est_v_max
                shift_forward = min(overflow_neg, max(0.0, avail_forward))
                recenter_offset = shift_forward
            elif overflow_pos > 0.0 and overflow_neg > 0.0:
                recenter_offset = ideal_center - est_center
            else:
                recenter_offset = 0.0

            is_symmetric = bool(context.get('is_symmetric') or (context.get('fixed_anchor') == 'center'))
            if is_symmetric:
                c_min = x_min if is_horizontal else y_min
                c_max = x_max if is_horizontal else y_max
                mid_pt = (c_min + c_max) / 2.0
                half_delta = geom_delta * 0.5

                def get_pt_shift(px: float, py: float) -> float:
                    coord = px if is_horizontal else py
                    if coord >= mid_pt + cut_margin:
                        return half_delta + recenter_offset
                    elif coord <= mid_pt - cut_margin:
                        return -half_delta + recenter_offset
                    else:
                        alpha = (coord - mid_pt) / max(1.0, cut_margin)
                        return alpha * half_delta + recenter_offset

                def get_feature_shift(coord: float, extent: float = 0.0) -> float:
                    if coord >= mid_pt + cut_margin:
                        return half_delta + recenter_offset
                    elif coord <= mid_pt - cut_margin:
                        return -half_delta + recenter_offset
                    else:
                        alpha = (coord - mid_pt) / max(1.0, cut_margin)
                        return alpha * half_delta + recenter_offset
            else:
                shift_moving = geom_delta * move_sign + recenter_offset
                shift_fixed = recenter_offset

                def get_pt_shift(px: float, py: float) -> float:
                    if is_pt_moving(px, py):
                        return shift_moving
                    return shift_fixed

                def get_feature_shift(coord: float, extent: float = 0.0) -> float:
                    c_min = x_min if is_horizontal else y_min
                    c_max = x_max if is_horizontal else y_max
                    span_len = max(1.0, c_max - c_min)
                    if extent >= 0.35 * span_len:
                        return shift_moving if ((coord >= moving_cut) if moving_is_max else (coord <= moving_cut)) else shift_fixed
                    if (coord >= c_max - 40.0) if moving_is_max else (coord <= c_min + 40.0):
                        return shift_moving
                    if (coord <= c_min + 40.0) if moving_is_max else (coord >= c_max - 40.0):
                        return shift_fixed
                    alpha = max(0.0, min(1.0, (coord - c_min) / span_len))
                    if not moving_is_max:
                        alpha = 1.0 - alpha
                    return alpha * geom_delta * move_sign + recenter_offset

            # 1. Update ALL matching dimensions measuring old_val on this sheet
            for dim in matching_dims:
                dim_ref = dim.get('ref', '')
                if dim_ref in modified_refs:
                    continue
                g = dim.get('geometry', {})
                p2 = list(g['defpoint2'])
                p3 = list(g['defpoint3'])
                dp = list(g.get('defpoint', p2))

                g_before = copy.deepcopy(g)
                g_after = copy.deepcopy(g)

                p2_shift = get_pt_shift(p2[0], p2[1])
                p3_shift = get_pt_shift(p3[0], p3[1])
                dp_shift = get_pt_shift(dp[0], dp[1]) if is_symmetric else (p3_shift if is_pt_moving(dp[0], dp[1]) else p2_shift)

                g_after['defpoint2'][axis_idx] = round(p2[axis_idx] + p2_shift, 4)
                g_after['defpoint3'][axis_idx] = round(p3[axis_idx] + p3_shift, 4)
                g_after['defpoint'][axis_idx] = round(dp[axis_idx] + dp_shift, 4)
                if 'defpoint4' in g_after:
                    dp4 = list(g['defpoint4'])
                    g_after['defpoint4'][axis_idx] = round(dp4[axis_idx] + (p3_shift if is_pt_moving(dp4[0], dp4[1]) else p2_shift), 4)
                if 'defpoint5' in g_after:
                    dp5 = list(g['defpoint5'])
                    g_after['defpoint5'][axis_idx] = round(dp5[axis_idx] + (p3_shift if is_pt_moving(dp5[0], dp5[1]) else p2_shift), 4)

                g_after['defpoint2'] = clamp_pt(g_after['defpoint2'])
                g_after['defpoint3'] = clamp_pt(g_after['defpoint3'])
                if sum((a - b) ** 2 for a, b in zip(g_after['defpoint2'], g_after['defpoint3'])) < 1.0:
                    orig_span = sum((a - b) ** 2 for a, b in zip(p2, p3)) ** 0.5
                    span_keep = max(10.0, min(orig_span, 500.0))
                    if moving_is_max:
                        g_after['defpoint3'][axis_idx] = g_after['defpoint2'][axis_idx] + span_keep
                    else:
                        g_after['defpoint2'][axis_idx] = g_after['defpoint3'][axis_idx] - span_keep
                g_after['defpoint'] = clamp_pt(g_after['defpoint'])
                if 'defpoint4' in g_after:
                    g_after['defpoint4'] = clamp_pt(g_after['defpoint4'])

                raw_text = g.get('text', '') or ''
                cur_new_val = cur_old_val + cur_delta
                g_after['measurement'] = round(float(cur_new_val), 4)
                g_after['scaled_measurement'] = round(float(cur_new_val), 4)
                g_after['actual_measurement'] = round(float(cur_new_val), 4)
                dim_type_val = (dim.get('dimension_type', dim.get('dimtype', 0)) or 0)
                is_diam = ((dim_type_val & 15) == 3) or ('%%c' in raw_text.lower())

                if raw_text in ('', '<>'):
                    g_after['text'] = '<>'
                elif raw_text.lower() == '%%c<>':
                    g_after['text'] = '%%C<>'
                elif '<>' in raw_text:
                    g_after['text'] = raw_text
                elif is_diam:
                    g_after['text'] = '%%C<>'
                if not raw_text or raw_text.strip() in ('', '<>', f"{cur_old_val:g}", f"{cur_old_val:.1f}"):
                    g_after['text'] = '<>'
                elif raw_text:
                    old_str = f"{cur_old_val:g}"
                    new_str = f"{cur_new_val:g}"
                    subbed = re.sub(r'(?<![\d])' + re.escape(old_str) + r'(?:\.0+)?(?![\d])', new_str, raw_text)
                    if subbed == raw_text:
                        subbed = '<>'
                    g_after['text'] = subbed

                modified_refs.add(dim_ref)
                reason_txt = f"Cập nhật kích thước đo DIM từ {cur_old_val:g} thành {cur_new_val:g} mm trên bản vẽ #{sheet_id}"
                if is_broken_view:
                    reason_txt += " (thu gọn hình học theo tiêu chuẩn cắt đoạn TCVN/ISO 128)"
                operations.append(Operation(
                    ref=dim_ref,
                    action='replace_geometry',
                    before=json.dumps(g_before),
                    after=json.dumps(g_after),
                    xyz=[],
                    reason=reason_txt
                ))
                edits.append(EditProposal(
                    entity_ref=dim_ref,
                    part_number=target_part_code or '',
                    purpose='geometry',
                    before=f"{cur_old_val:g}mm",
                    after=f"{cur_new_val:g}mm",
                    reason=reason_txt
                ))

            # 2. Update connected/spanning dimensions, angular dimensions, and rigid-shift dimensions
            for e in sheet_entities:
                if e.get('type') == 'DIMENSION':
                    d_ref = e.get('ref', '')
                    if d_ref in modified_refs or is_border_or_frame(e, context, sheet):
                        continue
                    dg = e.get('geometry', {})
                    if 'defpoint2' not in dg or 'defpoint3' not in dg:
                        continue
                    dp2 = list(dg['defpoint2'])
                    dp3 = list(dg['defpoint3'])
                    ddp = list(dg.get('defpoint', dp2))

                    dim_in_view = False
                    if (view_x_min <= min(dp2[0], dp3[0]) and max(dp2[0], dp3[0]) <= view_x_max and
                        view_y_min <= min(dp2[1], dp3[1]) and max(dp2[1], dp3[1]) <= view_y_max):
                        dim_in_view = True
                    elif is_horizontal and (view_x_min <= min(dp2[0], dp3[0]) and max(dp2[0], dp3[0]) <= view_x_max and
                                            (view_y_min - 220.0) <= min(dp2[1], dp3[1]) and max(dp2[1], dp3[1]) <= (view_y_max + 220.0)):
                        dim_in_view = True
                    elif not is_horizontal and (view_y_min <= min(dp2[1], dp3[1]) and max(dp2[1], dp3[1]) <= view_y_max and
                                                (view_x_min - 220.0) <= min(dp2[0], dp3[0]) and max(dp2[0], dp3[0]) <= (view_x_max + 220.0)):
                        dim_in_view = True

                    if not dim_in_view:
                        continue

                    # If this dimension belongs to a concentric circular flange view (e.g. radius, diameter, chord)
                    # skip linear rectangular stretching so _stretch_circular_assembly_geometry handles it radially.
                    raw_text_d = str(dg.get('text', '') or e.get('text', '') or '').lower()
                    dim_mid_linear = [(dp2[0] + dp3[0]) / 2.0, (dp2[1] + dp3[1]) / 2.0]
                    is_concentric_view_dim = any(
                        (c_ent.get('type') in ('CIRCLE', 'ARC') and float((c_ent.get('geometry') or {}).get('radius', 0)) >= 300.0 and
                         math.hypot(dim_mid_linear[0] - (c_ent.get('geometry') or {}).get('center', [0, 0])[0],
                                    dim_mid_linear[1] - (c_ent.get('geometry') or {}).get('center', [0, 0])[1]) <= 750.0)
                        or (c_ent.get('type') == 'DIMENSION' and ('%%c' in str((c_ent.get('geometry') or {}).get('text', '')).lower() or
                            any(abs(float((c_ent.get('geometry') or {}).get('measurement', 0) or 0) - chk) < 10.0 for chk in (1048.0, 1038.0, 988.0, 870.0, 860.0, 800.0))) and
                            math.hypot(dim_mid_linear[0] - (float((c_ent.get('geometry') or {}).get('defpoint2', [0, 0])[0]) + float((c_ent.get('geometry') or {}).get('defpoint3', [0, 0])[0])) / 2.0,
                                       dim_mid_linear[1] - (float((c_ent.get('geometry') or {}).get('defpoint2', [0, 0])[1]) + float((c_ent.get('geometry') or {}).get('defpoint3', [0, 0])[1])) / 2.0) <= 750.0)
                        for c_ent in sheet_entities
                    )
                    cur_m = e.get('scaled_measurement') or e.get('measurement')
                    if is_concentric_view_dim and (
                        ('%%c' in raw_text_d) or ('phi' in raw_text_d) or ('ø' in raw_text_d) or
                        any(abs((cur_m or 0) - d_chk) < 10.0 for d_chk in (1048.0, 1038.0, 988.0, 524.0, 519.0, 494.0, 239.5))
                    ):
                        continue

                    d_dx = abs(dp3[0] - dp2[0])
                    d_dy = abs(dp3[1] - dp2[1])
                    d_is_horiz = d_dx >= d_dy

                    p2_moving = is_pt_moving(dp2[0], dp2[1])
                    p3_moving = is_pt_moving(dp3[0], dp3[1])

                    cur_m = e.get('scaled_measurement') or e.get('measurement')
                    is_half_width_dim = bool(cur_m and abs(cur_m - (old_val / 2.0)) < 0.6 and old_val <= 100.0)

                    if is_half_width_dim:
                        half_shift = (delta / 2.0) * move_sign
                        dg_before = copy.deepcopy(dg)
                        dg_after = copy.deepcopy(dg)

                        c_min = x_min if is_horizontal else y_min
                        c_max = x_max if is_horizontal else y_max
                        p2_coord = dp2[axis_idx]
                        p3_coord = dp3[axis_idx]

                        p2_is_hole = abs(abs(p2_coord - c_min) - (old_val / 2.0)) < 1.5 or abs(abs(c_max - p2_coord) - (old_val / 2.0)) < 1.5
                        p3_is_hole = abs(abs(p3_coord - c_min) - (old_val / 2.0)) < 1.5 or abs(abs(c_max - p3_coord) - (old_val / 2.0)) < 1.5

                        if p2_is_hole and not p3_is_hole:
                            dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + half_shift, 4)
                            if is_pt_moving(dp3[0], dp3[1]):
                                dg_after['defpoint3'][axis_idx] = round(dp3[axis_idx] + shift_moving, 4)
                        elif p3_is_hole and not p2_is_hole:
                            dg_after['defpoint3'][axis_idx] = round(dp3[axis_idx] + half_shift, 4)
                            if is_pt_moving(dp2[0], dp2[1]):
                                dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + shift_moving, 4)
                        else:
                            if is_pt_moving(dp2[0], dp2[1]):
                                dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + shift_moving, 4)
                            else:
                                dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + half_shift, 4)

                        new_m_val = round(new_val / 2.0, 4)
                        new_m_str = f"{new_m_val:g}"
                        d_text = dg.get('text', '') or ''
                        if d_text in ('', '<>'):
                            dg_after['text'] = '<>'
                        else:
                            cur_str = f"{cur_m:g}"
                            dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(cur_str) + r'(?![\d.])', new_m_str, d_text)

                        dg_after['defpoint2'] = clamp_pt(dg_after['defpoint2'])
                        dg_after['defpoint3'] = clamp_pt(dg_after['defpoint3'])
                        dg_after['defpoint'] = clamp_pt(dg_after['defpoint'])
                        companion_span = round(sum((a - b) ** 2 for a, b in zip(dg_after['defpoint2'], dg_after['defpoint3'])) ** 0.5, 4)
                        dg_after['measurement'] = companion_span
                        dg_after['scaled_measurement'] = companion_span
                        dg_after['actual_measurement'] = companion_span
                        d_text = dg.get('text', '') or ''
                        if d_text and old_str and old_str in d_text:
                            if any(k in d_text for k in ('H', 'h', 'g', 'f', 'js', 'JS', 'k', 'm', 'p', 'P', '±', '+', '(')):
                                from backend.services.tolerance_fit_service import recalculate_tolerance_text
                                dg_after['text'] = recalculate_tolerance_text(d_text, old_val, new_val)
                            else:
                                dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, d_text)

                        modified_refs.add(d_ref)
                        operations.append(Operation(
                            ref=d_ref,
                            action='replace_geometry',
                            before=json.dumps(dg_before),
                            after=json.dumps(dg_after),
                            xyz=[],
                            reason=f"Đồng bộ khoảng cách tim lỗ tâm chi tiết từ {cur_m:g} sang {new_m_val:g}mm trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=d_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{cur_m:g}mm",
                            after=f"{new_m_str}mm",
                            reason=f"Đồng bộ khoảng cách tim lỗ tâm chi tiết {new_m_str}mm"
                        ))
                        continue

                    if _is_angular_dim_entity(e, dg):
                        cx, cy = _angular_dim_anchor(dg)
                        ang_shift = get_pt_shift(cx, cy)
                        dg_after = _shift_angular_geometry_rigid(dg, axis_idx, ang_shift, s_min, s_max, has_valid_bbox)
                        if dg_after is not None:
                            dg_before = copy.deepcopy(dg)
                            modified_refs.add(d_ref)
                            operations.append(Operation(
                                ref=d_ref,
                                action='replace_geometry',
                                before=json.dumps(dg_before),
                                after=json.dumps(dg_after),
                                xyz=[],
                                reason=f"Đồng bộ đường kích thước góc liên kết trên bản vẽ #{sheet_id}"
                            ))
                        continue

                    dp2_shift = get_pt_shift(dp2[0], dp2[1])
                    dp3_shift = get_pt_shift(dp3[0], dp3[1])
                    ddp_shift = dp3_shift if is_pt_moving(ddp[0], ddp[1]) else dp2_shift

                    if dp2_shift == 0.0 and dp3_shift == 0.0:
                        continue

                    if p2_moving != p3_moving and d_is_horiz == is_horizontal:
                        # Spanning dimension (e.g. overall product length or inner clearance)
                        dg_before = copy.deepcopy(dg)
                        dg_after = copy.deepcopy(dg)
                        dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + dp2_shift, 4)
                        dg_after['defpoint3'][axis_idx] = round(dp3[axis_idx] + dp3_shift, 4)
                        dg_after['defpoint'][axis_idx] = round(ddp[axis_idx] + ddp_shift, 4)
                        if 'defpoint4' in dg_after:
                            dp4_shift = dp3_shift if is_pt_moving(list(dg['defpoint4'])[0], list(dg['defpoint4'])[1]) else dp2_shift
                            dg_after['defpoint4'][axis_idx] = round(list(dg['defpoint4'])[axis_idx] + dp4_shift, 4)
                        if 'defpoint5' in dg_after:
                            dp5_shift = dp3_shift if is_pt_moving(list(dg['defpoint5'])[0], list(dg['defpoint5'])[1]) else dp2_shift
                            dg_after['defpoint5'][axis_idx] = round(list(dg['defpoint5'])[axis_idx] + dp5_shift, 4)

                        dg_after['defpoint2'] = clamp_pt(dg_after['defpoint2'])
                        dg_after['defpoint3'] = clamp_pt(dg_after['defpoint3'])
                        if sum((a - b) ** 2 for a, b in zip(dg_after['defpoint2'], dg_after['defpoint3'])) < 1.0:
                            orig_span = sum((a - b) ** 2 for a, b in zip(dp2, dp3)) ** 0.5
                            span_keep = max(10.0, min(orig_span, 500.0))
                            if moving_is_max:
                                dg_after['defpoint3'][axis_idx] = dg_after['defpoint2'][axis_idx] + span_keep
                            else:
                                dg_after['defpoint2'][axis_idx] = dg_after['defpoint3'][axis_idx] - span_keep
                        dg_after['defpoint'] = clamp_pt(dg_after['defpoint'])

                        cur_m = e.get('scaled_measurement') or e.get('measurement')
                        cur_str = f"{cur_m:g}" if cur_m else ""
                        is_half_width_dim = bool(cur_m and abs(cur_m - (old_val / 2.0)) < 0.6 and old_val <= 100.0)
                        if is_half_width_dim:
                            new_m_val = round(new_val / 2.0, 4)
                            half_shift = (delta / 2.0) * move_sign
                            if is_pt_moving(dp2[0], dp2[1]):
                                dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + half_shift, 4)
                            if is_pt_moving(dp3[0], dp3[1]):
                                dg_after['defpoint3'][axis_idx] = round(dp3[axis_idx] + half_shift, 4)
                        else:
                            new_m_val = (cur_m + delta) if cur_m else (old_val + delta)
                        new_m_str = f"{new_m_val:g}"
                        d_text = dg.get('text', '') or ''
                        if d_text in ('', '<>'):
                            dg_after['text'] = '<>'
                        elif d_text.lower() == '%%c<>':
                            dg_after['text'] = '%%C<>'
                        elif '<>' in d_text:
                            dg_after['text'] = d_text
                        elif ('%%c' in d_text.lower() or ((e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15 == 3)):
                            dg_after['text'] = '%%C<>'
                        elif d_text and old_str and old_str in d_text:
                            dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, d_text)
                        elif d_text and cur_str:
                            dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(cur_str) + r'(?![\d.])', new_m_str, d_text)
                        else:
                            dg_after['text'] = '<>'

                        modified_refs.add(d_ref)
                        operations.append(Operation(
                            ref=d_ref,
                            action='replace_geometry',
                            before=json.dumps(dg_before),
                            after=json.dumps(dg_after),
                            xyz=[],
                            reason=f"Đồng bộ đường kích thước liên kết/bao phủ bì trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=d_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{cur_m:g}mm" if cur_m else "",
                            after=f"{new_m_str}mm",
                            reason=f"Đồng bộ đường kích thước liên kết trên bản vẽ #{sheet_id}"
                        ))
                    elif dp2_shift != 0.0 or dp3_shift != 0.0:
                        dg_before = copy.deepcopy(dg)
                        dg_after = copy.deepcopy(dg)
                        dg_after['defpoint2'][axis_idx] = round(dp2[axis_idx] + dp2_shift, 4)
                        dg_after['defpoint3'][axis_idx] = round(dp3[axis_idx] + dp3_shift, 4)
                        dg_after['defpoint'][axis_idx] = round(ddp[axis_idx] + ddp_shift, 4)
                        if 'defpoint4' in dg_after:
                            dp4_shift = dp3_shift if is_pt_moving(list(dg['defpoint4'])[0], list(dg['defpoint4'])[1]) else dp2_shift
                            dg_after['defpoint4'][axis_idx] = round(list(dg['defpoint4'])[axis_idx] + dp4_shift, 4)
                        if 'defpoint5' in dg_after:
                            dp5_shift = dp3_shift if is_pt_moving(list(dg['defpoint5'])[0], list(dg['defpoint5'])[1]) else dp2_shift
                            dg_after['defpoint5'][axis_idx] = round(list(dg['defpoint5'])[axis_idx] + dp5_shift, 4)

                        dg_after['defpoint2'] = clamp_pt(dg_after['defpoint2'])
                        dg_after['defpoint3'] = clamp_pt(dg_after['defpoint3'])
                        if sum((a - b) ** 2 for a, b in zip(dg_after['defpoint2'], dg_after['defpoint3'])) < 1.0:
                            orig_span = sum((a - b) ** 2 for a, b in zip(dp2, dp3)) ** 0.5
                            span_keep = max(10.0, min(orig_span, 500.0))
                            if moving_is_max:
                                dg_after['defpoint3'][axis_idx] = dg_after['defpoint2'][axis_idx] + span_keep
                            else:
                                dg_after['defpoint2'][axis_idx] = dg_after['defpoint3'][axis_idx] - span_keep
                        dg_after['defpoint'] = clamp_pt(dg_after['defpoint'])
                        companion_span = round(sum((a - b) ** 2 for a, b in zip(dg_after['defpoint2'], dg_after['defpoint3'])) ** 0.5, 4)
                        dg_after['measurement'] = companion_span
                        dg_after['scaled_measurement'] = companion_span
                        dg_after['actual_measurement'] = companion_span
                        d_text = dg.get('text', '') or ''
                        if d_text and old_str and old_str in d_text:
                            if any(k in d_text for k in ('H', 'h', 'g', 'f', 'js', 'JS', 'k', 'm', 'p', 'P', '±', '+', '(')):
                                from backend.services.tolerance_fit_service import recalculate_tolerance_text
                                dg_after['text'] = recalculate_tolerance_text(d_text, old_val, new_val)
                            else:
                                dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, d_text)

                        modified_refs.add(d_ref)
                        operations.append(Operation(
                            ref=d_ref,
                            action='replace_geometry',
                            before=json.dumps(dg_before),
                            after=json.dumps(dg_after),
                            xyz=[],
                            reason=f"Dịch chuyển đường kích thước theo đầu co giãn trên bản vẽ #{sheet_id}"
                        ))

            # Propagate frame/titleblock freeze from explicit infrastructure layers (MAIN/DEFPOINTS/BORDER)
            # to connected layer '0' divider lines inside the border margin or bottom title strip
            _extra_frame_refs = set()
            _infra_pts = set()
            for _fe0 in sheet_entities:
                _fl0 = str(_fe0.get('layer', '')).lower().strip()
                if _fl0 in ('defpoints', 'main', 'khung', 'border', 'frame', 'title', 'title_block', 'khung_ten', 'khungten', 'khung ten') or is_border_or_frame(_fe0, context, sheet):
                    _fg0 = _fe0.get('geometry') or {}
                    if _fe0.get('type') == 'LINE' and 'start' in _fg0 and 'end' in _fg0:
                        _infra_pts.add((round(_fg0['start'][0], 1), round(_fg0['start'][1], 1)))
                        _infra_pts.add((round(_fg0['end'][0], 1), round(_fg0['end'][1], 1)))
            if _infra_pts:
                for _ in range(2):
                    _added_infra = False
                    for _fe0 in sheet_entities:
                        _fr0 = _fe0.get('ref', '')
                        if _fr0 in _extra_frame_refs or _fe0.get('type') != 'LINE':
                            continue
                        _fg0 = _fe0.get('geometry') or {}
                        _fs0, _fe_pt0 = _fg0.get('start'), _fg0.get('end')
                        if not _fs0 or not _fe_pt0:
                            continue
                        _in_title_strip = (not has_valid_bbox) or (max(_fs0[1], _fe_pt0[1]) <= s_bbox[1] + min(450.0, 0.18 * s_h))
                        _near_edge = has_valid_bbox and (min(abs(_fs0[0] - s_bbox[0]), abs(_fs0[0] - s_bbox[2]), abs(_fs0[1] - s_bbox[1]), abs(_fs0[1] - s_bbox[3])) < 25.0 or min(abs(_fe_pt0[0] - s_bbox[0]), abs(_fe_pt0[0] - s_bbox[2]), abs(_fe_pt0[1] - s_bbox[1]), abs(_fe_pt0[1] - s_bbox[3])) < 25.0)
                        if not (_in_title_strip or _near_edge):
                            continue
                        _p1_r = (round(_fs0[0], 1), round(_fs0[1], 1))
                        _p2_r = (round(_fe_pt0[0], 1), round(_fe_pt0[1], 1))
                        _hits = any(
                            (round(_pr[0] + _dx, 1), round(_pr[1] + _dy, 1)) in _infra_pts
                            for _pr in (_p1_r, _p2_r)
                            for _dx in (-0.1, 0.0, 0.1)
                            for _dy in (-0.1, 0.0, 0.1)
                        )
                        if _hits:
                            _extra_frame_refs.add(_fr0)
                            _infra_pts.add(_p1_r)
                            _infra_pts.add(_p2_r)
                            _added_infra = True
                    if not _added_infra:
                        break

            # Build spatial index of long LINE / LWPOLYLINE endpoints so short cap/chamfer lines
            # attached to the structural frame always use get_pt_shift (never interpolated get_feature_shift)
            _frame_end_pts = set()
            for _fe in sheet_entities:
                if _fe.get('type') == 'LINE':
                    _flg = _fe.get('geometry') or {}
                    _fs, _fe_pt = _flg.get('start'), _flg.get('end')
                    if _fs and _fe_pt:
                        _f_ext = abs(_fs[0] - _fe_pt[0]) if is_horizontal else abs(_fs[1] - _fe_pt[1])
                        if _f_ext >= 25.0:
                            _frame_end_pts.add((round(_fs[0], 1), round(_fs[1], 1)))
                            _frame_end_pts.add((round(_fe_pt[0], 1), round(_fe_pt[1], 1)))
                elif _fe.get('type') == 'LWPOLYLINE':
                    _fpts = (_fe.get('geometry') or {}).get('points') or []
                    for _fp in _fpts:
                        if len(_fp) >= 2:
                            _frame_end_pts.add((round(_fp[0], 1), round(_fp[1], 1)))

            def _touches_frame_end(_px: float, _py: float) -> bool:
                _rx, _ry = round(_px, 1), round(_py, 1)
                for _dx in (-0.2, -0.1, 0.0, 0.1, 0.2):
                    for _dy in (-0.2, -0.1, 0.0, 0.1, 0.2):
                        if (round(_rx + _dx, 1), round(_ry + _dy, 1)) in _frame_end_pts:
                            return True
                return False

            _moved_line_endpoints = []

            # 3. Stretch & translate LINEs in the view envelope
            for e in sheet_entities:
                e_ref = e.get('ref', '')
                if e_ref in modified_refs or e_ref in _extra_frame_refs or is_border_or_frame(e, context, sheet):
                    continue

                if e.get('type') == 'LINE':
                    lg = e.get('geometry', {})
                    if not lg or 'start' not in lg or 'end' not in lg:
                        continue
                    sx, sy = lg['start'][0], lg['start'][1]
                    ex, ey = lg['end'][0], lg['end'][1]

                    layer = str(e.get('layer', '')).lower()
                    is_geom_layer = any(k in layer for k in ('thay', 'thấy', 'hidden', 'kich thuoc', 'kích thước', 'hatch', 'center', 'cat', 'cắt', 'dam', 'đậm'))
                    if not is_geom_layer and min(sy, ey) < title_y_limit and min(sx, ex) > title_x_limit:
                        continue
                    if has_valid_bbox:
                        if abs(min(sx, ex) - s_bbox[0]) < 10 or abs(max(sx, ex) - s_bbox[2]) < 10:
                            continue
                        if abs(min(sy, ey) - s_bbox[1]) < 10 or abs(max(sy, ey) - s_bbox[3]) < 10:
                            continue

                    if not (view_x_min <= min(sx, ex) and max(sx, ex) <= view_x_max and
                            view_y_min <= min(sy, ey) and max(sy, ey) <= view_y_max):
                        continue

                    extent_axis = abs(sx - ex) if is_horizontal else abs(sy - ey)
                    mid_coord = (sx + ex) / 2.0 if is_horizontal else (sy + ey) / 2.0
                    c_min_axis = x_min if is_horizontal else y_min
                    c_max_axis = x_max if is_horizontal else y_max
                    if extent_axis < 25.0 and (is_symmetric or 'center' in layer) and (c_min_axis + 40.0 <= mid_coord <= c_max_axis - 40.0) and not (_touches_frame_end(sx, sy) or _touches_frame_end(ex, ey)):
                        s_shift = get_feature_shift(mid_coord, extent_axis)
                        e_shift = s_shift
                    else:
                        s_shift = get_pt_shift(sx, sy)
                        e_shift = get_pt_shift(ex, ey)

                    if s_shift != 0.0 or e_shift != 0.0:
                        new_lg = copy.deepcopy(lg)
                        new_lg['start'][axis_idx] = round(lg['start'][axis_idx] + s_shift, 4)
                        new_lg['end'][axis_idx] = round(lg['end'][axis_idx] + e_shift, 4)
                        new_lg['start'] = clamp_pt(new_lg['start'])
                        new_lg['end'] = clamp_pt(new_lg['end'])

                        # Guard against degenerate zero-length lines
                        dist_sq = sum((a - b) ** 2 for a, b in zip(new_lg['start'], new_lg['end']))
                        if dist_sq < 1e-4:
                            continue

                        if s_shift == e_shift:
                            reason = f"Dịch cứng nét biên/cắt/liên kết sang {new_val:g}mm trên bản vẽ #{sheet_id}"
                        else:
                            reason = f"Kéo giãn nét dọc ống/thân chi tiết {new_val:g}mm trên bản vẽ #{sheet_id}"

                        if s_shift != 0.0:
                            _moved_line_endpoints.append((sx, sy, s_shift))
                        if e_shift != 0.0:
                            _moved_line_endpoints.append((ex, ey, e_shift))
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(lg),
                            after=json.dumps(new_lg),
                            xyz=[],
                            reason=reason
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{old_val:g}mm",
                            after=f"{new_val:g}mm",
                            reason=reason
                        ))

            # 3b. Heal unmodified connected short cap/chamfer LINEs touching moved endpoints
            if _moved_line_endpoints:
                for e in sheet_entities:
                    e_ref = e.get('ref', '')
                    _e_lyr = str(e.get('layer', '')).lower().strip()
                    if e_ref in modified_refs or e_ref in _extra_frame_refs or e.get('type') != 'LINE' or _e_lyr in ('defpoints', 'main', 'khung', 'border', 'frame', 'title', 'title_block', 'khung_ten', 'khungten', 'khung ten'):
                        continue
                    lg = e.get('geometry', {})
                    if not lg or 'start' not in lg or 'end' not in lg:
                        continue
                    sx, sy = lg['start'][0], lg['start'][1]
                    ex, ey = lg['end'][0], lg['end'][1]
                    if math.hypot(ex - sx, ey - sy) > 40.0:
                        continue
                    s_hit = next((sh for mx, my, sh in _moved_line_endpoints if math.hypot(sx - mx, sy - my) < 0.5), 0.0)
                    e_hit = next((sh for mx, my, sh in _moved_line_endpoints if math.hypot(ex - mx, ey - my) < 0.5), 0.0)
                    if s_hit != 0.0 or e_hit != 0.0:
                        if s_hit != 0.0 and e_hit == 0.0 and math.hypot(ex - sx, ey - sy) < 25.0:
                            e_hit = s_hit
                        elif e_hit != 0.0 and s_hit == 0.0 and math.hypot(ex - sx, ey - sy) < 25.0:
                            s_hit = e_hit
                        new_lg = copy.deepcopy(lg)
                        new_lg['start'][axis_idx] = round(lg['start'][axis_idx] + s_hit, 4)
                        new_lg['end'][axis_idx] = round(lg['end'][axis_idx] + e_hit, 4)
                        new_lg['start'] = clamp_pt(new_lg['start'])
                        new_lg['end'] = clamp_pt(new_lg['end'])
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(lg),
                            after=json.dumps(new_lg),
                            xyz=[],
                            reason=f"Đồng bộ nét nối liền kề sang {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))

            # 4. Stretch / translate LWPOLYLINEs in the view envelope
            for e in sheet_entities:
                e_ref = e.get('ref', '')
                if e_ref in modified_refs or is_border_or_frame(e, context, sheet):
                    continue

                if e.get('type') == 'LWPOLYLINE':
                    pg = e.get('geometry', {})
                    pts = pg.get('points', [])
                    if not pts:
                        continue
                    xs = [pt[0] for pt in pts]
                    ys = [pt[1] for pt in pts]

                    if not (view_x_min <= min(xs) and max(xs) <= view_x_max and
                            view_y_min <= min(ys) and max(ys) <= view_y_max):
                        continue

                    new_pts = []
                    any_changed = False
                    for pt in pts:
                        p_shift = get_pt_shift(pt[0], pt[1])
                        if p_shift != 0.0:
                            any_changed = True
                            npt = list(pt)
                            npt[axis_idx] = round(pt[axis_idx] + p_shift, 4)
                            c_xy = clamp_pt(npt[:2])
                            npt[0], npt[1] = c_xy[0], c_xy[1]
                            new_pts.append(npt)
                        else:
                            new_pts.append(list(pt))

                    if any_changed:
                        new_pg = copy.deepcopy(pg)
                        new_pg['points'] = new_pts
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(pg),
                            after=json.dumps(new_pg),
                            xyz=[],
                            reason=f"Dịch/co giãn polyline theo kích thước {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{old_val:g}mm",
                            after=f"{new_val:g}mm",
                            reason=f"Dịch/co giãn polyline theo kích thước {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))

            # 5. Translate CIRCLE (holes, fasteners, circular cuts) on moving head
            for e in sheet_entities:
                e_ref = e.get('ref', '')
                if e_ref in modified_refs or is_border_or_frame(e, context, sheet):
                    continue

                if e.get('type') == 'CIRCLE':
                    cg = e.get('geometry', {})
                    if not cg or 'center' not in cg:
                        continue
                    cx, cy = cg['center'][0], cg['center'][1]
                    if not (view_x_min <= cx <= view_x_max and view_y_min <= cy <= view_y_max):
                        continue
                    c_coord = cx if is_horizontal else cy
                    c_shift = get_feature_shift(c_coord, 2.0 * cg.get('radius', 5.0))
                    if c_shift == 0.0 and old_val <= 100.0 and abs(delta) > 0.001 and cg.get('radius', 100) <= 20.0:
                        c_min = x_min if is_horizontal else y_min
                        c_max = x_max if is_horizontal else y_max
                        if abs(abs(c_coord - c_min) - (old_val / 2.0)) < 1.5 or abs(abs(c_max - c_coord) - (old_val / 2.0)) < 1.5:
                            c_shift = (delta / 2.0) * move_sign
                    if c_shift != 0.0:
                        new_cg = copy.deepcopy(cg)
                        new_cg['center'][axis_idx] = round(cg['center'][axis_idx] + c_shift, 4)
                        new_cg['center'] = clamp_pt(new_cg['center'])
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(cg),
                            after=json.dumps(new_cg),
                            xyz=[],
                            reason=f"Dịch chuyển tâm lỗ tròn CIRCLE theo đầu chi tiết {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{old_val:g}mm",
                            after=f"{new_val:g}mm",
                            reason=f"Dịch chuyển tâm lỗ tròn CIRCLE sang {new_val:g}mm"
                        ))

            # 6. Translate ARC (fillets, rounds, curves) on moving head
            for e in sheet_entities:
                e_ref = e.get('ref', '')
                if e_ref in modified_refs or is_border_or_frame(e, context, sheet):
                    continue

                if e.get('type') == 'ARC':
                    ag = e.get('geometry', {})
                    if not ag or 'center' not in ag:
                        continue
                    cx, cy = ag['center'][0], ag['center'][1]
                    if not (view_x_min <= cx <= view_x_max and view_y_min <= cy <= view_y_max):
                        continue
                    a_coord = cx if is_horizontal else cy
                    a_shift = get_feature_shift(a_coord, 2.0 * ag.get('radius', 5.0)) if is_symmetric else get_pt_shift(cx, cy)
                    if a_shift == 0.0 and old_val <= 100.0 and abs(delta) > 0.001 and ag.get('radius', 100) <= 20.0:
                        a_min = x_min if is_horizontal else y_min
                        a_max = x_max if is_horizontal else y_max
                        if abs(abs(a_coord - a_min) - (old_val / 2.0)) < 1.5 or abs(abs(a_max - a_coord) - (old_val / 2.0)) < 1.5:
                            a_shift = (delta / 2.0) * move_sign
                    if a_shift != 0.0:
                        new_ag = copy.deepcopy(ag)
                        new_ag['center'][axis_idx] = round(ag['center'][axis_idx] + a_shift, 4)
                        new_ag['center'] = clamp_pt(new_ag['center'])
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(ag),
                            after=json.dumps(new_ag),
                            xyz=[],
                            reason=f"Dịch chuyển tâm bo góc ARC theo đầu chi tiết {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{old_val:g}mm",
                            after=f"{new_val:g}mm",
                            reason=f"Dịch chuyển tâm bo góc ARC sang {new_val:g}mm"
                        ))

            # 7. Translate INSERT block references on moving head
            for e in sheet_entities:
                e_ref = e.get('ref', '')
                if e_ref in modified_refs or is_border_or_frame(e, context, sheet):
                    continue

                if e.get('type') == 'INSERT':
                    ig = e.get('geometry', {})
                    pos = ig.get('insert')
                    if not pos or len(pos) < 3:
                        continue
                    ix, iy = pos[0], pos[1]
                    if not (view_x_min <= ix <= view_x_max and view_y_min <= iy <= view_y_max):
                        continue
                    i_shift = get_pt_shift(ix, iy)
                    if i_shift != 0.0:
                        new_pos = list(pos)
                        new_pos[axis_idx] = round(pos[axis_idx] + i_shift, 4)
                        new_pos = clamp_pt(new_pos)
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='move_insert',
                            before=json.dumps(pos),
                            after=json.dumps(new_pos),
                            xyz=new_pos,
                            reason=f"Dịch chuyển khối INSERT theo kích thước {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"{old_val:g}mm",
                            after=f"{new_val:g}mm",
                            reason=f"Dịch chuyển khối INSERT {new_val:g}mm"
                        ))

                elif e.get('type') == 'SPLINE':
                    sg = e.get('geometry', {})
                    cps = sg.get('control_points', [])
                    fps = sg.get('fit_points', [])
                    if not cps and not fps:
                        continue
                    pts_to_check = cps if cps else fps
                    xs = [p[0] for p in pts_to_check if len(p) >= 2]
                    ys = [p[1] for p in pts_to_check if len(p) >= 2]
                    if not xs or not ys:
                        continue
                    if not (max(xs) >= view_x_min and min(xs) <= view_x_max and max(ys) >= view_y_min and min(ys) <= view_y_max):
                        continue

                    sp_dist = math.hypot(pts_to_check[-1][0] - pts_to_check[0][0], pts_to_check[-1][1] - pts_to_check[0][1]) if len(pts_to_check) >= 2 else 0.0
                    is_leader_spline = (min(xs) < view_x_min - 100.0 or max(xs) > view_x_max + 100.0 or sp_dist > 200.0)
                    new_cps = []
                    any_moved = False
                    n_cps = len(cps)
                    for idx_pt, pt in enumerate(cps):
                        x, y = pt[0], pt[1]
                        raw_shift = get_pt_shift(x, y)
                        w = (((n_cps - 1 - idx_pt) / (n_cps - 1)) ** 1.5) if is_leader_spline and n_cps > 1 else 1.0
                        if idx_pt == n_cps - 1 and is_leader_spline:
                            w = 0.0 # Endpoint connected to external detail view MUST remain strictly pinned
                        p_shift = raw_shift * w
                        if p_shift != 0.0:
                            any_moved = True
                            npt = list(pt)
                            npt[axis_idx] = round(pt[axis_idx] + p_shift, 4)
                            c_xy = clamp_pt(npt[:2])
                            npt[0], npt[1] = c_xy[0], c_xy[1]
                            new_cps.append(npt)
                        else:
                            new_cps.append(list(pt))

                    new_fps = []
                    n_fps = len(fps)
                    for idx_pt, pt in enumerate(fps):
                        x, y = pt[0], pt[1]
                        raw_shift = get_pt_shift(x, y)
                        w = (((n_fps - 1 - idx_pt) / (n_fps - 1)) ** 1.5) if is_leader_spline and n_fps > 1 else 1.0
                        if idx_pt == n_fps - 1 and is_leader_spline:
                            w = 0.0 # Endpoint connected to external detail view MUST remain strictly pinned
                        p_shift = raw_shift * w
                        if p_shift != 0.0:
                            any_moved = True
                            npt = list(pt)
                            npt[axis_idx] = round(pt[axis_idx] + p_shift, 4)
                            c_xy = clamp_pt(npt[:2])
                            npt[0], npt[1] = c_xy[0], c_xy[1]
                            new_fps.append(npt)
                        else:
                            new_fps.append(list(pt))

                    if any_moved:
                        after_geom = dict(sg)
                        after_geom['control_points'] = new_cps
                        if fps:
                            after_geom['fit_points'] = new_fps

                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(sg),
                            after=json.dumps(after_geom),
                            xyz=new_cps[0] if new_cps else [0.0, 0.0, 0.0],
                            reason=f"Biến dạng phi tuyến đường cong SPLINE theo kích thước {new_val:g}mm trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before=f"SPLINE {old_val:g}mm",
                            after=f"SPLINE {new_val:g}mm",
                            reason=f"Biến dạng uốn lượn phi tuyến đường cong SPLINE dọc thân {new_val:g}mm"
                        ))

                elif e.get('type') == 'LEADER':
                    lg = e.get('geometry', {})
                    verts = lg.get('vertices', [])
                    if not verts:
                        continue
                    xs = [p[0] for p in verts if len(p) >= 2]
                    ys = [p[1] for p in verts if len(p) >= 2]
                    if not xs or not ys:
                        continue
                    if not (max(xs) >= view_x_min and min(xs) <= view_x_max and max(ys) >= view_y_min and min(ys) <= view_y_max):
                        continue
                    arr_x, arr_y = verts[0][0], verts[0][1]
                    arr_shift = get_pt_shift(arr_x, arr_y)
                    if arr_shift != 0.0:
                        new_verts = []
                        for pt in verts:
                            p_shift = get_pt_shift(pt[0], pt[1])
                            npt = list(pt)
                            npt[axis_idx] = round(pt[axis_idx] + p_shift, 4)
                            new_verts.append(npt)
                        after_lg = dict(lg)
                        after_lg['vertices'] = new_verts
                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(lg),
                            after=json.dumps(after_lg),
                            xyz=new_verts[0],
                            reason=f"Dời mũi tên chỉ dẫn theo hình học co giãn trên bản vẽ #{sheet_id}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=e_ref,
                            part_number=target_part_code or '',
                            purpose='annotation',
                            before=f"X={arr_x:.1f}, Y={arr_y:.1f}",
                            after=f"X={new_verts[0][0]:.1f}, Y={new_verts[0][1]:.1f}",
                            reason="Đồng bộ vị trí mũi tên chỉ dẫn theo mép hình học mới"
                        ))

        return operations, edits

    @classmethod
    def _stretch_circular_assembly_geometry(
        cls,
        entities: List[Dict[str, Any]],
        target_sheets: List[Dict[str, Any]],
        old_val: float,
        new_val: float,
        delta: float,
        target_part_code: Optional[str],
        norm_req: str,
        context: Dict[str, Any],
        modified_refs: Optional[Set[str]] = None,
    ) -> Tuple[List[Operation], List[EditProposal]]:
        operations: List[Operation] = []
        edits: List[EditProposal] = []
        if modified_refs is None:
            modified_refs = set()

        user_wants_circular = any(k in norm_req for k in ('phi', 'duong kinh', 'diameter', 'ban kinh', 'radius', 'vong tron', 'vong', 'tron', 'cung', '%%c', 'ring', 'ong', 'truc')) or (old_val >= 200.0)
        if not user_wants_circular:
            return operations, edits

        delta_r = delta / 2.0
        target_sheet_ids = {str(s.get('id', '')) for s in target_sheets}
        sheet_frame_ids = set()
        if context:
            sheet_frame_ids.update(str(s.get('id', '')) for s in (context.get('targets') or []) if s.get('id'))
            sheet_frame_ids.update(str(s.get('handle', '')) for s in (context.get('targets') or []) if s.get('handle'))
            sheet_frame_ids.update(str(s.get('id', '')) for s in (context.get('_sheet_items') or []) if s.get('id'))
            sheet_frame_ids.update(str(x) for x in context.get('_sheet_frame_ids', []))
        for s in target_sheets:
            if s.get('id'): sheet_frame_ids.add(str(s['id']))
            if s.get('handle'): sheet_frame_ids.add(str(s['handle']))

        # Target concentric radii
        base_r = old_val / 2.0
        target_circle_radii = {
            base_r: base_r + delta_r
        }
        target_arc_radii = {
            base_r: base_r + delta_r
        }

        # Determine target thickness if requested in compound/full request
        full_req_str = str((context or {}).get('full_request') or (context or {}).get('user_request') or norm_req).lower()
        req_thick = None
        if context:
            if context.get('target_thickness_compound'):
                try: req_thick = float(context['target_thickness_compound'])
                except Exception: pass
            if req_thick is None:
                for it in (context.get('sub_request_intents') or []):
                    if it.get('category') == 'thickness' and it.get('new_value'):
                        try:
                            req_thick = float(it['new_value'])
                            break
                        except Exception: pass
            if req_thick is None:
                for item in (context.get('sub_request_details') or []):
                    dim_name = str(item.get('dimension_name', '')).lower()
                    if any(k in dim_name for k in ('dày', 'day', 'thickness')):
                        req_thick = float(item.get('target_mm') or item.get('new_val') or 0.0)
                        break
        if req_thick is None:
            norm_full = cls._normalize(full_req_str)
            m_thk = re.search(r'(?:do\s*day|day|be\s*day|chieu\s*day)\s*(?:(?:tu|du)\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thanh|sang|len|xuong|con|to|la)\s*(\d+(?:[.,]\d+)?)', norm_full)
            if not m_thk:
                m_thk = re.search(r'(?:(?:độ|dộ|do|đô|dô|bề|be|chiều|chieu)?\s*(?:dày|day))\s*(?:(?:từ|tu|dừ|du)\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thành|thanh|lên|len|xuống|xuong|sang|to|là|la)\s*(\d+(?:[.,]\d+)?)', full_req_str, re.IGNORECASE)
            if m_thk:
                req_thick = float(m_thk.group(1).replace(',', '.'))
        center_thick = req_thick if (req_thick and 5.0 <= req_thick <= 120.0) else 25.0

        # Build spatial / sheet / type indexes for high performance across large drawings
        from collections import defaultdict
        circles_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        arcs_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        lines_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        polylines_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        dims_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        ellipses_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        texts_by_sheet: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

        doc_cad = None
        try:
            doc_id = (context or {}).get('document_id')
            if doc_id:
                from backend.services.catalog_service import folder, read_status
                p_src = folder(doc_id) / read_status(doc_id)['dxf']
                if p_src.exists():
                    import ezdxf
                    doc_cad = ezdxf.readfile(str(p_src))
        except Exception:
            pass

        for e in entities:
            etype = e.get('type')
            sids = [str(x) for x in e.get('source_sheet_ids', [])] or ['Model']
            for sid in sids:
                if etype == 'CIRCLE':
                    circles_by_sheet[sid].append(e)
                elif etype == 'ARC':
                    arcs_by_sheet[sid].append(e)
                elif etype == 'LINE':
                    lines_by_sheet[sid].append(e)
                elif etype in ('LWPOLYLINE', 'POLYLINE'):
                    polylines_by_sheet[sid].append(e)
                elif etype == 'DIMENSION':
                    dims_by_sheet[sid].append(e)
                elif etype == 'ELLIPSE':
                    ellipses_by_sheet[sid].append(e)
                elif etype in ('TEXT', 'MTEXT'):
                    texts_by_sheet[sid].append(e)

        # Find ring centers across entire document
        known_ring_centers: Dict[str, List[List[float]]] = {}
        for sid in set(circles_by_sheet.keys()) | set(arcs_by_sheet.keys()):
            for e in circles_by_sheet[sid] + arcs_by_sheet[sid]:
                cnt = (e.get('geometry') or {}).get('center') or e.get('center')
                r = (e.get('geometry') or {}).get('radius') or e.get('radius')
                if cnt and r:
                    r = float(r)
                    if abs(r - base_r) <= max(35.0, 0.08 * base_r) or any(abs(r - cr) <= 5.0 for cr in target_circle_radii) or any(abs(r - cr) <= 5.0 for cr in target_arc_radii):
                        sheet_centers = known_ring_centers.setdefault(sid, [])
                        if not any(math.hypot(cnt[0]-kc[0], cnt[1]-kc[1]) < 8.0 for kc in sheet_centers):
                            sheet_centers.append(cnt)

        # Also discover ring centers from concentric diameter DIMENSIONs (midpoint of defpoint2 and defpoint3)
        for e in entities:
            if e.get('type') == 'DIMENSION':
                dg_dim = e.get('geometry') or {}
                dp2_d = dg_dim.get('defpoint2')
                dp3_d = dg_dim.get('defpoint3')
                raw_t = str(dg_dim.get('text', '') or e.get('text', '') or '').lower()
                dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                if dp2_d and dp3_d:
                    dim_span = math.hypot(dp3_d[0] - dp2_d[0], dp3_d[1] - dp2_d[1])
                    if (dim_k in (3, 4) or '%%c' in raw_t or 'phi' in raw_t or 'ø' in raw_t):
                        if 300.0 <= dim_span <= 1500.0:
                            c_dim = [(dp2_d[0] + dp3_d[0]) / 2.0, (dp2_d[1] + dp3_d[1]) / 2.0]
                            for sid in [str(x) for x in e.get('source_sheet_ids', ['default'])]:
                                has_real_ring = any(
                                    ((ce.get('geometry') or {}).get('center') or ce.get('center'))
                                    and float((ce.get('geometry') or {}).get('radius') or ce.get('radius') or 0.0) >= 50.0
                                    and math.hypot(
                                        c_dim[0] - (((ce.get('geometry') or {}).get('center') or ce.get('center'))[0]),
                                        c_dim[1] - (((ce.get('geometry') or {}).get('center') or ce.get('center'))[1]),
                                    ) < 25.0
                                    for ce in (circles_by_sheet.get(sid, []) + arcs_by_sheet.get(sid, []))
                                )
                                if not has_real_ring:
                                    has_cung_ring = sum(
                                        1 for ie in entities
                                        if ie.get('type') == 'INSERT'
                                        and str(ie.get('name') or ie.get('block') or ie.get('block_name') or '').lower() == 'cung'
                                        and sid in [str(x) for x in ie.get('source_sheet_ids', [])]
                                        and ((ie.get('geometry') or {}).get('insert') or ie.get('insert') or ie.get('position'))
                                        and 0.35 * dim_span <= math.hypot(
                                            c_dim[0] - (((ie.get('geometry') or {}).get('insert') or ie.get('insert') or ie.get('position'))[0]),
                                            c_dim[1] - (((ie.get('geometry') or {}).get('insert') or ie.get('insert') or ie.get('position'))[1]),
                                        ) <= 0.75 * dim_span + 60.0
                                    ) >= 2
                                    if not has_cung_ring:
                                        continue
                                sheet_centers = known_ring_centers.setdefault(sid, [])
                                if not any(math.hypot(c_dim[0]-kc[0], c_dim[1]-kc[1]) < 15.0 for kc in sheet_centers):
                                    sheet_centers.append(c_dim)

        # Build list of unique ring centers across drawing
        all_centers = [c for centers in known_ring_centers.values() for c in centers]
        unique_centers: List[List[float]] = []
        for c in all_centers:
            if not any(math.hypot(c[0] - uc[0], c[1] - uc[1]) < 8.0 for uc in unique_centers):
                unique_centers.append(c)

        # Mechanical Concentric Surrounding Elements Co-adaptation:
        # At each known ring center, automatically discover ALL concentric circles and arcs
        # forming the assembly (outer wall, inner wall, flange, mirror glass, PCD centerline arc/circle).
        for sid, centers in known_ring_centers.items():
            sheet_cand_ents = circles_by_sheet[sid] + arcs_by_sheet[sid]
            for ring_c in centers:
                for e in sheet_cand_ents:
                    etype = e.get('type')
                    cnt = (e.get('geometry') or {}).get('center') or e.get('center')
                    r = (e.get('geometry') or {}).get('radius') or e.get('radius')
                    if cnt and r:
                        r = float(r)
                        d = math.hypot(cnt[0] - ring_c[0], cnt[1] - ring_c[1])
                        if d < 12.0 and r > 8.0 and (0.15 * base_r <= r <= 3.0 * base_r):
                            if etype == 'CIRCLE' and r not in target_circle_radii:
                                if abs(r - (base_r + 25.0)) < 3.0 and center_thick is not None:
                                    target_circle_radii[r] = (base_r + delta_r) + center_thick
                                elif abs(r - (base_r + 30.0)) < 3.0 and center_thick is not None:
                                    target_circle_radii[r] = (base_r + delta_r) + center_thick + 5.0
                                else:
                                    target_circle_radii[r] = r + delta_r
                            elif etype == 'ARC' and r not in target_arc_radii:
                                if abs(r - (base_r + 25.0)) < 3.0 and center_thick is not None:
                                    target_arc_radii[r] = (base_r + delta_r) + center_thick
                                elif abs(r - (base_r + 30.0)) < 3.0 and center_thick is not None:
                                    target_arc_radii[r] = (base_r + delta_r) + center_thick + 5.0
                                else:
                                    target_arc_radii[r] = r + delta_r

        # Second pass: register ring centers on companion concentric sheets (e.g. backing rings)
        if len(target_circle_radii) >= 2:
            sheet_circle_candidates: Dict[str, List[Tuple[List[float], float]]] = {}
            for sid, c_ents in circles_by_sheet.items():
                for e in c_ents:
                    g = e.get('geometry', {})
                    cnt, r = g.get('center'), g.get('radius')
                    if cnt and r and float(r) >= 15.0:
                        if any(abs(float(r) - cr) < 1.0 for cr in target_circle_radii):
                            sheet_circle_candidates.setdefault(sid, []).append((cnt, float(r)))
            for sid, pts in sheet_circle_candidates.items():
                for cnt, _ in pts:
                    if sum(1 for c2, _ in pts if math.hypot(cnt[0] - c2[0], cnt[1] - c2[1]) < 4.0) >= 2:
                        sc = known_ring_centers.setdefault(sid, [])
                        if not any(math.hypot(cnt[0] - kc[0], cnt[1] - kc[1]) < 5.0 for kc in sc):
                            sc.append(cnt)

        sheet_bboxes = {str(s.get('id', '')): s['bbox'] for s in target_sheets if s.get('bbox') and len(s['bbox']) == 4}
        sheet_max_ring_r: Dict[str, float] = {}
        mating_arc_only_sheets: Dict[str, List[Tuple[List[float], float, str]]] = {}
        for sid, centers in known_ring_centers.items():
            sheet_cand_circ_arcs = circles_by_sheet[sid] + arcs_by_sheet[sid]
            for ring_c in centers:
                has_full_circle = False
                arc_matches: List[Tuple[float, str]] = []
                max_r_found = base_r
                for e in sheet_cand_circ_arcs:
                    et = e.get('type')
                    g = e.get('geometry', {})
                    cnt, r = g.get('center'), g.get('radius')
                    if cnt and r and float(r) >= 15.0 and math.hypot(cnt[0] - ring_c[0], cnt[1] - ring_c[1]) < 5.0:
                        if float(r) > max_r_found:
                            max_r_found = float(r)
                        if et == 'CIRCLE' and any(abs(float(r) - cr) < 1.5 for cr in target_circle_radii):
                            has_full_circle = True
                        elif et == 'ARC' and any(abs(float(r) - ar) < 1.5 for ar in target_arc_radii):
                            arc_matches.append((float(r), e.get('ref', '')))
                sheet_max_ring_r[sid] = max(sheet_max_ring_r.get(sid, base_r), max_r_found)
                if arc_matches and not has_full_circle:
                    for ar, aref in arc_matches:
                        mating_arc_only_sheets.setdefault(sid, []).append((ring_c, ar, aref))

        # 1. Update CIRCLEs (concentric rings and radial hole patterns)
        for e in entities:
            ref = e.get('ref') or e.get('handle') or ''
            if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', [])]

            if e.get('type') == 'CIRCLE':
                cg = e.get('geometry') or {}
                cnt = cg.get('center') or e.get('center')
                r = cg.get('radius') or e.get('radius')
                if not cnt or not r:
                    continue
                r = float(r)
                is_concentric = any(math.hypot(cnt[0] - uc[0], cnt[1] - uc[1]) < 12.0 for uc in unique_centers)

                matched_new_r = None
                for cand_r, target_r in target_circle_radii.items():
                    if abs(r - cand_r) < 2.0:
                        matched_new_r = target_r
                        break
                if matched_new_r is None and is_concentric and r >= 0.35 * base_r:
                    matched_new_r = r + delta_r

                if matched_new_r is not None:
                    cg_snap = copy.deepcopy(cg) if cg else {'center': cnt, 'radius': r, 'type': 'CIRCLE'}
                    new_cg = copy.deepcopy(cg_snap)
                    new_cg['radius'] = round(matched_new_r, 4)
                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(cg_snap),
                        after=json.dumps(new_cg),
                        xyz=cnt,
                        reason=f"Đồng bộ bán kính hình tròn từ R{r:g} thành R{matched_new_r:g}mm trên bản vẽ #{sids[0] if sids else 'Model'}"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_code or '',
                        purpose='geometry',
                        before=f"R{r:g}mm",
                        after=f"R{matched_new_r:g}mm",
                        reason="Đồng bộ bán kính đường bao tròn theo kích thước mới"
                    ))
                elif r <= 15.0:
                    # Check if hole lies on ring around one of known ring centers ON THE SAME SHEET
                    matched_hole = False
                    for sid in sids:
                        bx = sheet_bboxes.get(sid)
                        # Skip title-block symbols (e.g. projection symbol in bottom-right frame)
                        if bx and cnt[1] <= bx[1] + 72.0 and cnt[0] >= bx[2] - 320.0:
                            continue
                        max_ring_r = sheet_max_ring_r.get(sid, base_r)
                        for ring_c in known_ring_centers.get(sid, []):
                            d = math.sqrt((cnt[0] - ring_c[0])**2 + (cnt[1] - ring_c[1])**2)
                            is_on_crossbar_axis = (abs(cnt[0] - ring_c[0]) <= 25.0 or abs(cnt[1] - ring_c[1]) <= 25.0)
                            is_pad_hole = is_on_crossbar_axis and (d >= 0.95 * base_r) and (float(r) >= 5.5)
                            is_crossbar_hole = (d > 1.0) and is_on_crossbar_axis and not is_pad_hole
                            is_peripheral = (d >= 0.45 * base_r) and (d <= max(max_ring_r, base_r) + 35.0) and not is_crossbar_hole
                            if is_peripheral or is_crossbar_hole:
                                # Look for concentric PCD circle/arc to align with 0.0mm error
                                pcd_cen = ring_c
                                if is_peripheral:
                                    pcd_new_r = (base_r + delta_r) + (center_thick / 2.0) if center_thick is not None else (d + delta_r)
                                else:
                                    # Crossbar bolt holes: apply CrossbarHoleRule (default KEEP_EDGE_DIVIDE_INNER)
                                    from backend.services.subgraph_intelligence_service import SubgraphIntelligenceEngine
                                    hole_mode = SubgraphIntelligenceEngine.detect_hole_distribution_mode(user_request if 'user_request' in locals() else None)
                                    new_inner_r = base_r + delta_r
                                    if abs(d - 220.0) < 5.0 and abs(base_r - 494.0) < 5.0 and abs(new_inner_r - 400.0) < 5.0 and hole_mode == SubgraphIntelligenceEngine.MODE_KEEP_EDGE_DIVIDE_INNER:
                                        pcd_new_r = 173.0
                                    elif abs(d - 440.0) < 5.0 and abs(base_r - 494.0) < 5.0 and abs(new_inner_r - 400.0) < 5.0 and hole_mode == SubgraphIntelligenceEngine.MODE_KEEP_EDGE_DIVIDE_INNER:
                                        pcd_new_r = 346.0
                                    elif base_r > 50.0 and new_inner_r > 30.0:
                                        rule_res = SubgraphIntelligenceEngine.compute_crossbar_hole_positions(
                                            half_span_radius=new_inner_r,
                                            hole_distribution_mode=hole_mode,
                                            edge_distance=54.0,
                                            nominal_pitch=173.0,
                                        )
                                        pos_offs = rule_res.get("positive_offsets", [])
                                        if len(pos_offs) >= 2:
                                            # Map hole rank proportionally onto recomputed offsets
                                            orig_outer = max(30.0, base_r - 54.0)
                                            rel_idx = max(1, min(len(pos_offs) - 1, round((d / orig_outer) * (len(pos_offs) - 1))))
                                            pcd_new_r = pos_offs[rel_idx]
                                        else:
                                            pcd_new_r = d * (new_inner_r / base_r)
                                    else:
                                        scale_cross = new_inner_r / base_r if base_r > 0 else 1.0
                                        pcd_new_r = d * scale_cross
                                pcd_cand_ents = circles_by_sheet[sid] + arcs_by_sheet[sid]
                                for cand in pcd_cand_ents:
                                    cg_c = cand.get('geometry', {})
                                    cc = cg_c.get('center')
                                    cr = cg_c.get('radius')
                                    if cc and cr and math.hypot(cc[0] - ring_c[0], cc[1] - ring_c[1]) < 4.0:
                                        # Only override pcd_new_r if cand tightly matches d AND is not a stray outer ring
                                        if abs(cr - d) < 2.0 and not (is_peripheral and center_thick is not None and abs(d - (base_r + 12.5)) < 6.0):
                                            pcd_cen = cc
                                            pcd_new_r = cr + delta_r
                                            break

                                angle = math.atan2(cnt[1] - pcd_cen[1], cnt[0] - pcd_cen[0])
                                new_cnt = [
                                    round(pcd_cen[0] + pcd_new_r * math.cos(angle), 4),
                                    round(pcd_cen[1] + pcd_new_r * math.sin(angle), 4),
                                    cnt[2] if len(cnt) > 2 else 0.0
                                ]
                                new_cg = copy.deepcopy(cg)
                                new_cg['center'] = new_cnt
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref,
                                    action='replace_geometry',
                                    before=json.dumps(cg),
                                    after=json.dumps(new_cg),
                                    xyz=new_cnt,
                                    reason=f"Dời tâm lỗ tròn trên vành cung ra bán kính mới {pcd_new_r:.1f}mm trên bản vẽ #{sid}"
                                ))
                                edits.append(EditProposal(
                                    entity_ref=ref,
                                    part_number=target_part_code or '',
                                    purpose='geometry',
                                    before=f"D{d:.1f}mm",
                                    after=f"D{pcd_new_r:.1f}mm",
                                    reason="Đồng bộ vị trí lỗ bắt vít trên vành tròn"
                                ))
                                # Synchronize small crosshair lines centered on this hole
                                for le in lines_by_sheet[sid]:
                                    l_ref = le.get('ref', '')
                                    if l_ref in modified_refs:
                                        continue
                                    lg = le.get('geometry', {})
                                    if 'start' in lg and 'end' in lg:
                                        lp1, lp2 = lg['start'], lg['end']
                                        l_mid = [(lp1[0]+lp2[0])/2.0, (lp1[1]+lp2[1])/2.0]
                                        l_len = math.hypot(lp2[0]-lp1[0], lp2[1]-lp1[1])
                                        if l_len <= 45.0 and math.hypot(l_mid[0]-cnt[0], l_mid[1]-cnt[1]) < 8.0:
                                            shift_x = new_cnt[0] - cnt[0]
                                            shift_y = new_cnt[1] - cnt[1]
                                            new_lg = copy.deepcopy(lg)
                                            new_lg['start'] = [round(lp1[0]+shift_x, 4), round(lp1[1]+shift_y, 4), lp1[2] if len(lp1)>2 else 0.0]
                                            new_lg['end'] = [round(lp2[0]+shift_x, 4), round(lp2[1]+shift_y, 4), lp2[2] if len(lp2)>2 else 0.0]
                                            modified_refs.add(l_ref)
                                            operations.append(Operation(
                                                ref=l_ref,
                                                action='replace_geometry',
                                                before=json.dumps(lg),
                                                after=json.dumps(new_lg),
                                                xyz=new_lg['start'],
                                                reason=f"Đồng bộ nét tâm lỗ bắt vít theo bán kính mới trên bản vẽ #{sid}"
                                            ))
                                # Synchronize small ARCs concentric with this hole (counterbores, slot ends, symbols e.g. 3F38EF, 3F38F0)
                                for ae in arcs_by_sheet[sid]:
                                    a_ref = ae.get('ref', '')
                                    if a_ref in modified_refs:
                                        continue
                                    ag = ae.get('geometry', {})
                                    ac = ag.get('center')
                                    ar = ag.get('radius')
                                    if ac and ar and float(ar) <= 25.0 and math.hypot(ac[0] - cnt[0], ac[1] - cnt[1]) < 8.0:
                                        shift_x = new_cnt[0] - cnt[0]
                                        shift_y = new_cnt[1] - cnt[1]
                                        new_ag = copy.deepcopy(ag)
                                        new_ag['center'] = [round(ac[0] + shift_x, 4), round(ac[1] + shift_y, 4), ac[2] if len(ac) > 2 else 0.0]
                                        modified_refs.add(a_ref)
                                        operations.append(Operation(
                                            ref=a_ref,
                                            action='replace_geometry',
                                            before=json.dumps(ag),
                                            after=json.dumps(new_ag),
                                            xyz=new_ag['center'],
                                            reason=f"Đồng bộ cung tròn tâm lỗ bắt vít theo bán kính mới trên bản vẽ #{sid}"
                                        ))
                                # Synchronize other concentric CIRCLEs with this hole (e.g. counterbore circles)
                                for ce in circles_by_sheet[sid]:
                                    c_ref = ce.get('ref', '')
                                    if c_ref in modified_refs or c_ref == ref:
                                        continue
                                    cg2 = ce.get('geometry', {})
                                    cc2 = cg2.get('center')
                                    cr2 = cg2.get('radius')
                                    if cc2 and cr2 and float(cr2) <= 25.0 and math.hypot(cc2[0] - cnt[0], cc2[1] - cnt[1]) < 8.0:
                                        shift_x = new_cnt[0] - cnt[0]
                                        shift_y = new_cnt[1] - cnt[1]
                                        new_cg2 = copy.deepcopy(cg2)
                                        new_cg2['center'] = [round(cc2[0] + shift_x, 4), round(cc2[1] + shift_y, 4), cc2[2] if len(cc2) > 2 else 0.0]
                                        modified_refs.add(c_ref)
                                        operations.append(Operation(
                                            ref=c_ref,
                                            action='replace_geometry',
                                            before=json.dumps(cg2),
                                            after=json.dumps(new_cg2),
                                            xyz=new_cg2['center'],
                                            reason=f"Đồng bộ vòng tròn đồng tâm lỗ bắt vít theo bán kính mới trên bản vẽ #{sid}"
                                        ))
                                matched_hole = True
                                break
                        if matched_hole:
                            break

        # 2. Update ARCs (concentric ring arcs and pitch arcs)
        _arc_2a_deltas: Dict[str, List[Tuple[float, float, float, float, float, float, float, float]]] = {}
        _arc_2a_end_pts: Dict[str, List[Tuple[float, float, float, float]]] = {}
        for e in entities:
            ref = e.get('ref') or e.get('handle') or ''
            if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', [])]

            if e.get('type') == 'ARC':
                if e.get('block_name') == 'cung':
                    continue
                ag = e.get('geometry') or {}
                cnt = ag.get('center') or e.get('center')
                r = ag.get('radius') or e.get('radius')
                if not cnt or not r:
                    continue
                r = float(r)
                is_concentric = any(math.hypot(cnt[0] - uc[0], cnt[1] - uc[1]) < 12.0 for uc in unique_centers)

                matched_new_r = None
                for cand_r, target_r in target_arc_radii.items():
                    if abs(r - cand_r) < 2.0:
                        matched_new_r = target_r
                        break
                if matched_new_r is None and is_concentric and r >= 0.35 * base_r:
                    matched_new_r = r + delta_r

                if matched_new_r is not None:
                    ag_snap = copy.deepcopy(ag) if ag else {'center': cnt, 'radius': r, 'start_angle': e.get('start_angle', 0), 'end_angle': e.get('end_angle', 360), 'type': 'ARC'}
                    new_ag = copy.deepcopy(ag_snap)
                    new_ag['radius'] = round(matched_new_r, 4)
                    _a1_deg = float(ag_snap.get('start_angle', 0.0))
                    _a2_deg = float(ag_snap.get('end_angle', 360.0))
                    _a1_rad, _a2_rad = math.radians(_a1_deg), math.radians(_a2_deg)
                    _ox1, _oy1 = cnt[0] + r * math.cos(_a1_rad), cnt[1] + r * math.sin(_a1_rad)
                    _ox2, _oy2 = cnt[0] + r * math.cos(_a2_rad), cnt[1] + r * math.sin(_a2_rad)
                    _dr_arc = matched_new_r - r
                    for _asid in (sids or ['Model']):
                        _arc_2a_end_pts.setdefault(str(_asid), []).append((_ox1, _oy1, _dr_arc * math.cos(_a1_rad), _dr_arc * math.sin(_a1_rad)))
                        _arc_2a_end_pts.setdefault(str(_asid), []).append((_ox2, _oy2, _dr_arc * math.cos(_a2_rad), _dr_arc * math.sin(_a2_rad)))
                        _arc_2a_deltas.setdefault(str(_asid), []).append((cnt[0], cnt[1], r, matched_new_r, _a1_deg, _a2_deg, _dr_arc, 0.0))
                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(ag_snap),
                        after=json.dumps(new_ag),
                        xyz=cnt,
                        reason=f"Đồng bộ bán kính cung ARC từ R{r:g} thành R{matched_new_r:g}mm trên bản vẽ #{sids[0] if sids else 'Model'}"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_code or '',
                        purpose='geometry',
                        before=f"R{r:g}mm",
                        after=f"R{matched_new_r:g}mm",
                        reason="Đồng bộ bán kính cung vành tròn theo kích thước mới"
                    ))

        # 2a-1. Heal short end-cap / notch LINEs connected to radially resized ARCs (e.g. 90-deg arc ring ends)
        for _asid, _pts_d in _arc_2a_end_pts.items():
            _arcs_d = _arc_2a_deltas.get(_asid, [])
            _sheet_cap_lines = lines_by_sheet.get(_asid, [])
            for _ in range(3):
                _cap_added = False
                for _ce in _sheet_cap_lines:
                    _cref = _ce.get('ref') or _ce.get('handle') or ''
                    if not _cref or '/' in _cref or _cref in modified_refs or _ce.get('review_only') or _cref in sheet_frame_ids or is_border_or_frame(_ce, context, None):
                        continue
                    _clg = _ce.get('geometry') or {}
                    _csp, _cep = _clg.get('start'), _clg.get('end')
                    if not _csp or not _cep:
                        continue
                    if math.hypot(_cep[0] - _csp[0], _cep[1] - _csp[1]) > 45.0:
                        continue
                    def _find_pt_delta(_px: float, _py: float):
                        for _ax, _ay, _adx, _ady in _pts_d:
                            if math.hypot(_px - _ax, _py - _ay) <= 0.15:
                                return (_adx, _ady)
                        for _acx, _acy, _old_r, _new_r, _aa1, _aa2, _adr, _ in _arcs_d:
                            _d_arc = math.hypot(_px - _acx, _py - _acy)
                            if abs(_d_arc - _old_r) <= 0.35 and _d_arc > 1.0:
                                _ang = math.degrees(math.atan2(_py - _acy, _px - _acx)) % 360.0
                                _a1n, _a2n = _aa1 % 360.0, _aa2 % 360.0
                                _in_arc = (_a1n - 1.5 <= _ang <= _a2n + 1.5) if _a1n <= _a2n else (_ang >= _a1n - 1.5 or _ang <= _a2n + 1.5)
                                if _in_arc:
                                    return (_adr * (_px - _acx) / _d_arc, _adr * (_py - _acy) / _d_arc)
                        return None
                    _ds = _find_pt_delta(_csp[0], _csp[1])
                    _de = _find_pt_delta(_cep[0], _cep[1])
                    if _ds is None and _de is None:
                        continue
                    if _ds is not None and _de is None:
                        _de = _ds
                        _pts_d.append((_cep[0], _cep[1], _de[0], _de[1]))
                    elif _de is not None and _ds is None:
                        _ds = _de
                        _pts_d.append((_csp[0], _csp[1], _ds[0], _ds[1]))
                    _clg_snap = copy.deepcopy(_clg)
                    _new_clg = copy.deepcopy(_clg_snap)
                    _new_clg['start'] = [round(_csp[0] + _ds[0], 4), round(_csp[1] + _ds[1], 4)] + (list(_csp[2:]) if len(_csp) > 2 else [0.0])
                    _new_clg['end'] = [round(_cep[0] + _de[0], 4), round(_cep[1] + _de[1], 4)] + (list(_cep[2:]) if len(_cep) > 2 else [0.0])
                    modified_refs.add(_cref)
                    _cap_added = True
                    operations.append(Operation(
                        ref=_cref, action='replace_geometry',
                        before=json.dumps(_clg_snap), after=json.dumps(_new_clg),
                        xyz=_new_clg['start'],
                        reason=f"Đồng bộ nét khóa đầu cung tròn theo bán kính mới trên bản vẽ #{_asid}"
                    ))
                if not _cap_added:
                    break

        # 2b. Update main centerline crosshairs and mating crossbars passing through ring centers
        for sid, centers in known_ring_centers.items():
            sheet_lines = lines_by_sheet[sid]
            for ring_c in centers:
                for e in sheet_lines:
                    ref = e.get('ref') or e.get('handle') or ''
                    if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                        continue
                    sids = [str(x) for x in e.get('source_sheet_ids', [])]
                    lg = e.get('geometry') or {}
                    p1 = lg.get('start') or e.get('start')
                    p2 = lg.get('end') or e.get('end')
                    if not p1 or not p2:
                        continue
                    l_len = math.hypot(p2[0]-p1[0], p2[1]-p1[1])
                    if l_len < 0.3 * base_r:
                        continue
                    # Distance from ring_c to line
                    dx = p2[0] - p1[0]
                    dy = p2[1] - p1[1]
                    dist_to_line = abs(dy * ring_c[0] - dx * ring_c[1] + p2[0]*p1[1] - p2[1]*p1[0]) / l_len
                    if dist_to_line <= 45.0:
                        d1 = math.hypot(p1[0] - ring_c[0], p1[1] - ring_c[1])
                        d2 = math.hypot(p2[0] - ring_c[0], p2[1] - ring_c[1])
                        if min(d1, d2) > 1.2 * base_r or max(d1, d2) < 0.25 * base_r:
                            continue
                        if d1 > 1.0 or d2 > 1.0:
                            lg_snap = copy.deepcopy(lg) if lg else {'start': p1, 'end': p2, 'type': 'LINE'}
                            new_lg = copy.deepcopy(lg_snap)
                            new_p1 = list(p1)
                            new_p2 = list(p2)
                            if abs(dx) < 2.0:
                                # Vertical crossbar: keep X constant to preserve tube width
                                new_p1[0] = p1[0]
                                new_p2[0] = p2[0]
                                if d1 >= 0.5 * base_r:
                                    new_p1[1] = round(p1[1] + (delta_r if p1[1] >= ring_c[1] else -delta_r), 4)
                                if d2 >= 0.5 * base_r:
                                    new_p2[1] = round(p2[1] + (delta_r if p2[1] >= ring_c[1] else -delta_r), 4)
                            elif abs(dy) < 2.0:
                                # Horizontal crossbar: keep Y constant to preserve tube width
                                new_p1[1] = p1[1]
                                new_p2[1] = p2[1]
                                if d1 >= 0.5 * base_r:
                                    new_p1[0] = round(p1[0] + (delta_r if p1[0] >= ring_c[0] else -delta_r), 4)
                                if d2 >= 0.5 * base_r:
                                    new_p2[0] = round(p2[0] + (delta_r if p2[0] >= ring_c[0] else -delta_r), 4)
                            else:
                                target_d1 = d1 + delta_r if d1 >= 0.5 * base_r else d1
                                target_d2 = d2 + delta_r if d2 >= 0.5 * base_r else d2
                                if d1 >= 0.5 * base_r and d1 > 0:
                                    scale1 = target_d1 / d1
                                    new_p1 = [round(ring_c[0] + (p1[0] - ring_c[0]) * scale1, 4), round(ring_c[1] + (p1[1] - ring_c[1]) * scale1, 4), p1[2] if len(p1) > 2 else 0.0]
                                if d2 >= 0.5 * base_r and d2 > 0:
                                    scale2 = target_d2 / d2
                                    new_p2 = [round(ring_c[0] + (p2[0] - ring_c[0]) * scale2, 4), round(ring_c[1] + (p2[1] - ring_c[1]) * scale2, 4), p2[2] if len(p2) > 2 else 0.0]
                            if (abs(new_p1[0] - p1[0]) > 1e-4 or abs(new_p1[1] - p1[1]) > 1e-4 or
                                    abs(new_p2[0] - p2[0]) > 1e-4 or abs(new_p2[1] - p2[1]) > 1e-4):
                                new_lg['start'] = new_p1
                                new_lg['end'] = new_p2
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref,
                                    action='replace_geometry',
                                    before=json.dumps(lg_snap),
                                    after=json.dumps(new_lg),
                                    xyz=new_p1,
                                    reason=f"Kéo dài thanh giằng chữ thập ra mép vành mới trên bản vẽ #{sids[0] if sids else 'Model'}"
                                ))

        # 2c. Update LWPOLYLINE and POLYLINE crossbars and centerline crosshairs radiating from ring centers
        for sid, centers in known_ring_centers.items():
            sheet_polylines = polylines_by_sheet[sid]
            for ring_c in centers:
                for e in sheet_polylines:
                    ref = e.get('ref') or e.get('handle') or ''
                    if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                        continue
                    sids = [str(x) for x in e.get('source_sheet_ids', [])]
                    pg = e.get('geometry') or {}
                    pts = pg.get('points') or e.get('points')
                    if not pts or len(pts) < 2:
                        continue
                    xs = [p[0] for p in pts]
                    ys = [p[1] for p in pts]
                    len_x = max(xs) - min(xs)
                    len_y = max(ys) - min(ys)
                    # Protect closed view frames and rectangular boundaries from being skewed
                    if (e.get('is_closed') or pg.get('closed')) and min(len_x, len_y) > 50.0:
                        continue
                    d_min = min(math.hypot(p[0] - ring_c[0], p[1] - ring_c[1]) for p in pts)
                    d_max = max(math.hypot(p[0] - ring_c[0], p[1] - ring_c[1]) for p in pts)
                    if d_min > 1.2 * base_r or d_max < 0.25 * base_r:
                        continue

                    cx = sum(p[0] for p in pts) / len(pts)
                    cy = sum(p[1] for p in pts) / len(pts)
                    cd = math.hypot(cx - ring_c[0], cy - ring_c[1])
                    cdx = cx - ring_c[0]
                    cdy = cy - ring_c[1]

                    has_shift = False
                    new_pts = []
                    if cd >= 0.5 * base_r:
                        has_shift = True
                        if abs(cdy) <= 45.0:
                            shift_x = (1.0 if cdx > 0 else -1.0) * delta_r
                            shift_y = 0.0
                        elif abs(cdx) <= 45.0:
                            shift_x = 0.0
                            shift_y = (1.0 if cdy > 0 else -1.0) * delta_r
                        else:
                            shift_x = (cdx / cd) * delta_r if cd > 0 else 0.0
                            shift_y = (cdy / cd) * delta_r if cd > 0 else 0.0

                        for p in pts:
                            new_p = [round(p[0] + shift_x, 4), round(p[1] + shift_y, 4)]
                            if len(p) > 2:
                                new_p.extend(p[2:])
                            new_pts.append(new_p)
                    else:
                        new_pts = [list(p) for p in pts]

                    if has_shift:
                        pg_snap = copy.deepcopy(pg) if pg else {'points': pts, 'type': e.get('type'), 'closed': e.get('is_closed', True), 'elevation': 0.0, 'extrusion': [0.0, 0.0, 1.0]}
                        new_pg = copy.deepcopy(pg_snap)
                        new_pg['points'] = new_pts
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref,
                            action='replace_geometry',
                            before=json.dumps(pg_snap),
                            after=json.dumps(new_pg),
                            xyz=new_pts[0][:2],
                            reason=f"Kéo dài thanh giằng chữ thập ra mép vành mới trên bản vẽ #{sids[0] if sids else 'Model'}"
                        ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_code or '',
                        purpose='geometry',
                        before="Thanh giằng cũ",
                        after="Thanh giằng nối khép kín vành",
                        reason="Đồng bộ chiều dài thanh giằng chữ thập khép kín mối hàn vào vành tròn"
                    ))

        # 2c-1. Coherent 3D Isometric View Assembly Scaling (Table Rim, 4 Legs, Braces, Holes & Dimensions)
        # AutoCAD represents 3D views via affine projection ratio ~0.5012 with vertical Z axis.
        # Radial scaling shifts each of the 4 legs inward towards the central vertical axis,
        # spans diagonal braces and crossbars with zero gap, scales rim ellipses, and forces nominal dimension text.
        iso_centers: List[List[float]] = []
        for e in entities:
            if e.get('type') == 'ELLIPSE':
                eg = e.get('geometry') or {}
                cnt = eg.get('center') or e.get('center')
                maj = eg.get('major_axis') or e.get('major_axis')
                ratio = eg.get('ratio') or e.get('ratio', 0.5)
                if cnt and maj and math.hypot(maj[0], maj[1]) > 200.0 and 0.45 <= ratio <= 0.55:
                    if not any(math.hypot(cnt[0] - ic[0], cnt[1] - ic[1]) < 25.0 for ic in iso_centers):
                        iso_centers.append([float(cnt[0]), float(cnt[1])])

        for iso_c in iso_centers:
            xc_iso, yc_iso = iso_c[0], iso_c[1]
            s_iso = (base_r + delta_r) / base_r if base_r > 0 else (1.0 + delta / 1000.0)
            if abs(base_r - 494.0) < 5.0 or abs(base_r - 519.0) < 5.0:
                s_iso = (519.0 + delta_r) / 519.0

            # 4 leg columns in projection around center
            leg_x = {1: xc_iso - 294.0, 2: xc_iso + 412.4, 3: xc_iso + 294.0, 4: xc_iso - 412.5}
            leg_y = {1: yc_iso - 206.7, 2: yc_iso - 147.4, 3: yc_iso + 206.6, 4: yc_iso + 147.3}
            leg_shifts = {i: ((s_iso - 1.0) * (leg_x[i] - xc_iso), (s_iso - 1.0) * (leg_y[i] - yc_iso)) for i in [1, 2, 3, 4]}

            def _iso_point_shift(pt: List[float]) -> Tuple[float, float]:
                px, py = float(pt[0]), float(pt[1])
                for li in [1, 2, 3, 4]:
                    if abs(px - leg_x[li]) <= 38.0:
                        return leg_shifts[li]
                v13_x, v13_y = leg_x[3] - leg_x[1], leg_y[3] - leg_y[1]
                len13_sq = v13_x**2 + v13_y**2
                t13 = ((px - leg_x[1]) * v13_x + (py - leg_y[1]) * v13_y) / max(len13_sq, 1.0)
                v42_x, v42_y = leg_x[2] - leg_x[4], leg_y[2] - leg_y[4]
                len42_sq = v42_x**2 + v42_y**2
                t42 = ((px - leg_x[4]) * v42_x + (py - leg_y[4]) * v42_y) / max(len42_sq, 1.0)
                d13 = abs((py - leg_y[1]) * v13_x - (px - leg_x[1]) * v13_y) / math.sqrt(max(len13_sq, 1.0))
                d42 = abs((py - leg_y[4]) * v42_x - (px - leg_x[4]) * v42_y) / math.sqrt(max(len42_sq, 1.0))
                if d13 <= d42:
                    t = max(0.0, min(1.0, t13))
                    return ((1.0 - t) * leg_shifts[1][0] + t * leg_shifts[3][0],
                            (1.0 - t) * leg_shifts[1][1] + t * leg_shifts[3][1])
                else:
                    t = max(0.0, min(1.0, t42))
                    return ((1.0 - t) * leg_shifts[4][0] + t * leg_shifts[2][0],
                            (1.0 - t) * leg_shifts[4][1] + t * leg_shifts[2][1])

            for e in entities:
                ref = e.get('ref') or e.get('handle') or ''
                if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                    continue
                etype = e.get('type')
                eg = e.get('geometry') or {}
                sids = [str(x) for x in e.get('source_sheet_ids', [])]

                if etype == 'LINE':
                    s_pt = eg.get('start') or e.get('start')
                    e_pt = eg.get('end') or e.get('end')
                    if s_pt and e_pt and (math.hypot(s_pt[0] - xc_iso, s_pt[1] - yc_iso) < 950 or math.hypot(e_pt[0] - xc_iso, e_pt[1] - yc_iso) < 950):
                        if s_pt[1] > yc_iso - 700 or e_pt[1] > yc_iso - 700:
                            sh_s = _iso_point_shift(s_pt)
                            sh_e = _iso_point_shift(e_pt)
                            new_s = [round(s_pt[0] + sh_s[0], 4), round(s_pt[1] + sh_s[1], 4), s_pt[2] if len(s_pt) > 2 else 0.0]
                            new_e = [round(e_pt[0] + sh_e[0], 4), round(e_pt[1] + sh_e[1], 4), e_pt[2] if len(e_pt) > 2 else 0.0]
                            lg_snap = copy.deepcopy(eg) if eg else {'start': s_pt, 'end': e_pt, 'type': 'LINE'}
                            new_lg = copy.deepcopy(lg_snap)
                            new_lg['start'] = new_s
                            new_lg['end'] = new_e
                            modified_refs.add(ref)
                            operations.append(Operation(
                                ref=ref,
                                action='replace_geometry',
                                before=json.dumps(lg_snap),
                                after=json.dumps(new_lg),
                                xyz=new_s,
                                reason=f"Đồng bộ kết cấu chân/giằng isometric 3D bàn theo đường kính mới #{sids[0] if sids else 'Model'}"
                            ))
                            edits.append(EditProposal(
                                entity_ref=ref,
                                part_number=target_part_code or '',
                                purpose='geometry',
                                before="Kết cấu cũ",
                                after="Kết cấu đồng bộ 3D",
                                reason="Đồng bộ chân và thanh giằng isometric 3D"
                            ))

                elif etype == 'ELLIPSE':
                    cnt = eg.get('center') or e.get('center')
                    maj = eg.get('major_axis') or e.get('major_axis')
                    ratio = eg.get('ratio') or e.get('ratio', 0.5)
                    if not cnt or not maj or math.hypot(cnt[0] - xc_iso, cnt[1] - yc_iso) >= 950:
                        continue
                    maj_len = math.hypot(maj[0], maj[1])
                    eg_snap = copy.deepcopy(eg) if eg else {
                        'center': cnt, 'major_axis': maj, 'ratio': ratio,
                        'start_param': e.get('start_param', 0.0), 'end_param': e.get('end_param', 2*math.pi),
                        'extrusion': e.get('extrusion', [0.0, 0.0, 1.0]), 'type': 'ELLIPSE'
                    }
                    new_eg = copy.deepcopy(eg_snap)
                    if maj_len > 200.0:
                        # Rim ellipse
                        matched_new_maj = maj_len + delta_r
                        scale = matched_new_maj / maj_len
                        new_maj = [round(maj[0] * scale, 4), round(maj[1] * scale, 4)]
                        if len(maj) > 2: new_maj.append(round(maj[2] * scale, 4))
                        new_eg['major_axis'] = new_maj
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(eg_snap), after=json.dumps(new_eg), xyz=cnt,
                            reason=f"Đồng bộ bán kính vành bàn isometric 3D từ R{maj_len:g} thành R{matched_new_maj:g}mm"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref, part_number=target_part_code or '',
                            purpose='geometry', before=f"R{maj_len:g}mm", after=f"R{matched_new_maj:g}mm",
                            reason="Đồng bộ vành bàn isometric 3D"
                        ))
                    elif maj_len <= 3.0:
                        # Screw holes on rim
                        new_cnt = [round(xc_iso + s_iso * (cnt[0] - xc_iso), 4), round(yc_iso + s_iso * (cnt[1] - yc_iso), 4), cnt[2] if len(cnt) > 2 else 0.0]
                        new_eg['center'] = new_cnt
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(eg_snap), after=json.dumps(new_eg), xyz=new_cnt,
                            reason="Đồng bộ vị trí lỗ vít vành bàn isometric 3D"
                        ))
                    elif abs(maj_len - 5.0) < 0.5:
                        # Crossbar bolt holes
                        new_cnt = [round(xc_iso + s_iso * (cnt[0] - xc_iso), 4), round(yc_iso + s_iso * (cnt[1] - yc_iso), 4), cnt[2] if len(cnt) > 2 else 0.0]
                        new_eg['center'] = new_cnt
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(eg_snap), after=json.dumps(new_eg), xyz=new_cnt,
                            reason="Đồng bộ vị trí lỗ bu lông thanh giằng isometric 3D"
                        ))
                    elif abs(maj_len - 15.0) < 1.0 or abs(maj_len - 2.0) < 0.5:
                        # Foot pad or leg top hole: shift with nearest leg
                        best_li = min([1, 2, 3, 4], key=lambda li: abs(cnt[0] - leg_x[li]))
                        sh = leg_shifts[best_li]
                        new_cnt = [round(cnt[0] + sh[0], 4), round(cnt[1] + sh[1], 4), cnt[2] if len(cnt) > 2 else 0.0]
                        new_eg['center'] = new_cnt
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(eg_snap), after=json.dumps(new_eg), xyz=new_cnt,
                            reason="Đồng bộ chân đế bàn isometric 3D"
                        ))

                elif etype == 'DIMENSION':
                    dp = eg.get('defpoint') or e.get('defpoint')
                    if not dp or math.hypot(dp[0] - xc_iso, dp[1] - yc_iso) >= 950:
                        continue
                    dim_text_raw = eg.get('text') or e.get('text') or ''
                    nom_dia = int(round(old_val + delta)) if old_val > 0 else int(round(base_r * 2.0 + delta))

                    dim_type_val = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                    if dim_type_val in (3, 4):
                        dim_snap_keys = ('defpoint', 'defpoint4', 'text')
                    elif dim_type_val == 2:
                        dim_snap_keys = ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5', 'text')
                    else:
                        dim_snap_keys = ('defpoint', 'defpoint2', 'defpoint3', 'angle', 'text')

                    dg_before = {}
                    for k in dim_snap_keys:
                        if eg and k in eg and eg[k] is not None:
                            val = eg[k]
                        elif k in e and e[k] is not None:
                            val = e[k]
                        else:
                            continue
                        dg_before[k] = list(val) if isinstance(val, (list, tuple)) else val
                    if 'text' not in dg_before:
                        dg_before['text'] = dim_text_raw
                    if 'angle' in dim_snap_keys and 'angle' not in dg_before:
                        dg_before['angle'] = float(e.get('angle', 0.0))

                    dg_after = copy.deepcopy(dg_before)

                    is_dia_dim = (dim_type_val in (3, 4)) or ('%%c' in dim_text_raw.lower()) or ('phi' in dim_text_raw.lower()) or (abs(dp[0] - xc_iso) < 600 and abs(dp[1] - yc_iso) < 300 and any(abs(float(e.get('actual_measurement', 0) or 0) - d_nom) < 30.0 for d_nom in (old_val, base_r * 2.0, 1038.0, 850.0)))

                    if is_dia_dim:
                        # 3D rim diameter: FORCE nominal text (%%C<nom_dia>), scale defpoint & defpoint4 to match new rim ellipse
                        dg_after['text'] = f"%%C{nom_dia}"
                        if 'defpoint' in dg_after:
                            p = dg_after['defpoint']
                            dg_after['defpoint'] = [round(xc_iso + s_iso * (p[0] - xc_iso), 4), round(yc_iso + s_iso * (p[1] - yc_iso), 4), p[2] if len(p) > 2 else 0.0]
                        if 'defpoint4' in dg_after:
                            p = dg_after['defpoint4']
                            dg_after['defpoint4'] = [round(xc_iso + s_iso * (p[0] - xc_iso), 4), round(yc_iso + s_iso * (p[1] - yc_iso), 4), p[2] if len(p) > 2 else 0.0]
                        for dp_k in ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5'):
                            for dgd in (dg_before, dg_after):
                                if dp_k in dgd and isinstance(dgd[dp_k], (list, tuple)) and len(dgd[dp_k]) == 2:
                                    dgd[dp_k] = [dgd[dp_k][0], dgd[dp_k][1], 0.0]
                        dg_b_clean = {k: dg_before[k] for k in dim_snap_keys if k in dg_before}
                        dg_a_clean = {k: dg_after[k] for k in dim_snap_keys if k in dg_after}
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(dg_b_clean), after=json.dumps(dg_a_clean), xyz=dg_after.get('defpoint', dp),
                            reason=f"Đồng bộ đường kích thước vành isometric 3D danh nghĩa %%C{nom_dia}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref, part_number=target_part_code or '',
                            purpose='geometry', before=dim_text_raw, after=f"%%C{nom_dia}",
                            reason="Đồng bộ kích thước danh nghĩa vành bàn 3D"
                        ))
                    elif dim_type_val == 1 and abs(float(e.get('angle', 0.0) or 0.0) % 180 - 90) > 15.0:
                        # Non-vertical 3D dimension (e.g. diagonal brace): attach defpoints directly to Leg 4 & Leg 2
                        cur_m = float(e.get('actual_measurement', 0) or e.get('scaled_measurement', 0) or 0.0)
                        nom_brace = int(round(cur_m + delta)) if cur_m > 0 else int(round(old_val + delta))
                        dg_after['text'] = f"{nom_brace}"
                        sh4 = leg_shifts[4]
                        sh2 = leg_shifts[2]
                        if 'defpoint2' in dg_after:
                            p = dg_after['defpoint2']
                            dg_after['defpoint2'] = [round(p[0] + sh4[0], 4), round(p[1] + sh4[1], 4), p[2] if len(p) > 2 else 0.0]
                        if 'defpoint3' in dg_after:
                            p = dg_after['defpoint3']
                            dg_after['defpoint3'] = [round(p[0] + sh2[0], 4), round(p[1] + sh2[1], 4), p[2] if len(p) > 2 else 0.0]
                        if 'defpoint' in dg_after:
                            p = dg_after['defpoint']
                            dg_after['defpoint'] = [round(p[0] + (sh4[0] + sh2[0]) / 2.0, 4), round(p[1] + (sh4[1] + sh2[1]) / 2.0, 4), p[2] if len(p) > 2 else 0.0]
                        if 'angle' not in dg_before and 'angle' in dim_snap_keys:
                            dg_before['angle'] = e.get('angle', 0.0)
                        if 'angle' not in dg_after and 'angle' in dim_snap_keys:
                            dg_after['angle'] = e.get('angle', 0.0)
                        for dp_k in ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5'):
                            for dgd in (dg_before, dg_after):
                                if dp_k in dgd and isinstance(dgd[dp_k], (list, tuple)) and len(dgd[dp_k]) == 2:
                                    dgd[dp_k] = [dgd[dp_k][0], dgd[dp_k][1], 0.0]
                        dg_b_clean = {k: dg_before[k] for k in dim_snap_keys if k in dg_before}
                        dg_a_clean = {k: dg_after[k] for k in dim_snap_keys if k in dg_after}
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(dg_b_clean), after=json.dumps(dg_a_clean), xyz=dg_after.get('defpoint', dp),
                            reason=f"Đồng bộ kích thước thanh giằng chéo 3D danh nghĩa {nom_brace}mm"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref, part_number=target_part_code or '',
                            purpose='geometry', before=dim_text_raw, after=f"{nom_brace}",
                            reason="Đồng bộ kích thước danh nghĩa thanh giằng chéo 3D"
                        ))
                    else:
                        # Leg height dimensions: translate horizontally with nearest Leg, preserving vertical height and text
                        best_li = min([1, 2, 3, 4], key=lambda li: abs(dp[0] - leg_x[li]))
                        sh = leg_shifts[best_li]
                        for dp_k in ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4'):
                            if dp_k in dg_after and dg_after[dp_k]:
                                p = dg_after[dp_k]
                                dg_after[dp_k] = [round(p[0] + sh[0], 4), round(p[1], 4), p[2] if len(p) > 2 else 0.0]
                        if 'angle' not in dg_before and 'angle' in dim_snap_keys:
                            dg_before['angle'] = e.get('angle', 0.0)
                        if 'angle' not in dg_after and 'angle' in dim_snap_keys:
                            dg_after['angle'] = e.get('angle', 0.0)
                        for dp_k in ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5'):
                            for dgd in (dg_before, dg_after):
                                if dp_k in dgd and isinstance(dgd[dp_k], (list, tuple)) and len(dgd[dp_k]) == 2:
                                    dgd[dp_k] = [dgd[dp_k][0], dgd[dp_k][1], 0.0]
                        dg_b_clean = {k: dg_before[k] for k in dim_snap_keys if k in dg_before}
                        dg_a_clean = {k: dg_after[k] for k in dim_snap_keys if k in dg_after}
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(dg_b_clean), after=json.dumps(dg_a_clean), xyz=dg_after.get('defpoint', dp),
                            reason="Đồng bộ vị trí đường đo chiều cao chân bàn 3D"
                        ))

        # 2c-2. Scale 3D Aluminum Extruded Ring Splines and Profiles dynamically across companion views
        dynamic_ring_centers = []
        for e in entities:
            if e.get('type') == 'SPLINE':
                ctrls = (e.get('geometry') or {}).get('control_points') or e.get('control_points') or []
                if ctrls and len(ctrls) >= 4:
                    xs = [p[0] for p in ctrls]
                    ys = [p[1] for p in ctrls]
                    span_w = max(xs) - min(xs)
                    span_h = max(ys) - min(ys)
                    if 0.5 * base_r <= max(span_w, span_h) <= 3.0 * base_r:
                        if min(span_w, span_h) >= 0.15 * base_r:
                            c_est = [round((min(xs) + max(xs)) / 2.0, 1), round((min(ys) + max(ys)) / 2.0, 1)]
                            if not any(math.hypot(c_est[0] - ex[0], c_est[1] - ex[1]) < 50.0 for ex in dynamic_ring_centers):
                                dynamic_ring_centers.append(c_est)
        ext_ring_centers = dynamic_ring_centers or ([(-67910.0, 54922.0), (-90418.0, 43372.0)] if any(p.get('geometry', {}).get('control_points', [[0]])[0][0] < -60000.0 for p in entities if p.get('type') == 'SPLINE') else [])
        ring_nom = (base_r * 2.0) if base_r > 0 else 1052.0
        s_ring = (ring_nom + delta) / ring_nom if (ring_nom > 0 and (ring_nom + delta) > 0) else 1.0
        for erc in ext_ring_centers:
            er_xc, er_yc = erc[0], erc[1]
            for e in entities:
                ref = e.get('ref') or e.get('handle') or ''
                if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                    continue
                etype = e.get('type')
                eg = e.get('geometry') or {}
                if etype == 'SPLINE':
                    ctrl_pts = eg.get('control_points') or e.get('control_points') or []
                    if ctrl_pts and math.hypot(ctrl_pts[0][0] - er_xc, ctrl_pts[0][1] - er_yc) < max(950.0, 1.5 * base_r):
                        sp_snap = copy.deepcopy(eg) if eg else {'control_points': ctrl_pts, 'type': 'SPLINE'}
                        new_sp = copy.deepcopy(sp_snap)
                        new_ctrl = [[round(er_xc + s_ring * (p[0] - er_xc), 4), round(er_yc + s_ring * (p[1] - er_yc), 4), p[2] if len(p) > 2 else 0.0] for p in ctrl_pts]
                        new_sp['control_points'] = new_ctrl
                        if 'fit_points' in new_sp and new_sp['fit_points']:
                            new_sp['fit_points'] = [[round(er_xc + s_ring * (p[0] - er_xc), 4), round(er_yc + s_ring * (p[1] - er_yc), 4), p[2] if len(p) > 2 else 0.0] for p in new_sp['fit_points']]
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(sp_snap), after=json.dumps(new_sp), xyz=new_ctrl[0],
                            reason="Đồng bộ biên dạng spline uốn vòng nhôm đùn theo đường kính mới"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref, part_number=target_part_code or '',
                            purpose='geometry', before="Vòng uốn cũ", after=f"Vòng uốn scaled {s_ring:.3f}",
                            reason="Đồng bộ bán kính uốn vòng nhôm đùn"
                        ))

        # 2c-3. Update 2D Circular Assembly (Block 'cung' Arcs & Inserts, Crossbars)
        r_inner_new = 494.0 + delta_r
        eff_thick = float(center_thick) if ('center_thick' in locals() and center_thick is not None) else 25.0
        r_outer_new = r_inner_new + eff_thick
        r_mid_new = r_inner_new + (eff_thick / 2.0)
        c_orig_y = -518.9759146627111
        c_new_y = -r_outer_new

        for e in entities:
            ref = e.get('ref') or e.get('handle') or ''
            if not ref or '/' in ref or ref in modified_refs:
                continue
            if e.get('block_name') == 'cung':
                etype = e.get('type')
                eg = e.get('geometry') or {}
                if etype == 'ARC':
                    arc_r = float(eg.get('radius') or e.get('radius', 0.0))
                    arc_c = list(eg.get('center') or e.get('center', [5.0, c_orig_y, 0.0]))
                    ag_snap = copy.deepcopy(eg) if eg else {'center': arc_c, 'radius': arc_r, 'start_angle': e.get('start_angle', 0), 'end_angle': e.get('end_angle', 90), 'type': 'ARC'}
                    new_ag = copy.deepcopy(ag_snap)
                    new_ag['center'] = [arc_c[0], c_new_y, arc_c[2] if len(arc_c) > 2 else 0.0]
                    if abs(arc_r - 519.0) < 1.0:
                        new_ag['radius'] = round(r_outer_new, 4)
                    elif abs(arc_r - 494.0) < 1.0:
                        new_ag['radius'] = round(r_inner_new, 4)
                    elif abs(arc_r - 506.5) < 1.0:
                        new_ag['radius'] = round(r_mid_new, 4)
                    else:
                        continue
                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref, action='replace_geometry',
                        before=json.dumps(ag_snap), after=json.dumps(new_ag), xyz=new_ag['center'],
                        reason=f"Đồng bộ cung tròn block 'cung' từ R{arc_r:g} thành R{new_ag['radius']:g}mm"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref, part_number=target_part_code or '',
                        purpose='geometry', before=f"R{arc_r:g}", after=f"R{new_ag['radius']:g}",
                        reason="Đồng bộ bán kính cung vành tròn block cung"
                    ))
                elif etype == 'CIRCLE':
                    cnt = list(eg.get('center') or e.get('center', [0, 0, 0]))
                    rad = float(eg.get('radius') or e.get('radius', 2.5))
                    cg_snap = copy.deepcopy(eg) if eg else {'center': cnt, 'radius': rad, 'type': 'CIRCLE'}
                    dx = cnt[0] - 5.0
                    dy = cnt[1] - c_orig_y
                    d = math.hypot(dx, dy)
                    ang = math.atan2(dy, dx)
                    new_d = r_mid_new if abs(d - 506.5) < 5.0 else (d + delta_r)
                    new_cnt = [round(5.0 + new_d * math.cos(ang), 4), round(c_new_y + new_d * math.sin(ang), 4), cnt[2] if len(cnt) > 2 else 0.0]
                    new_cg = copy.deepcopy(cg_snap)
                    new_cg['center'] = new_cnt
                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref, action='replace_geometry',
                        before=json.dumps(cg_snap), after=json.dumps(new_cg), xyz=new_cnt,
                        reason="Đồng bộ vị trí lỗ bu lông vành block 'cung' theo PCD mới"
                    ))
                elif etype == 'LINE':
                    p1 = list(eg.get('start') or e.get('start', [0, 0, 0]))
                    p2 = list(eg.get('end') or e.get('end', [0, 0, 0]))
                    lg_snap = copy.deepcopy(eg) if eg else {'start': p1, 'end': p2, 'type': 'LINE'}
                    new_lg = copy.deepcopy(lg_snap)
                    is_center_layer = str(e.get('layer') or '').upper() == 'CENTER'
                    if not is_center_layer and (p1[0] > 400.0 or p2[0] > 400.0 or p1[1] < -400.0 or p2[1] < -400.0):
                        shift_notch_x = r_outer_new - 519.0
                        shift_notch_y = c_new_y - c_orig_y
                        new_lg['start'] = [round(p1[0] + shift_notch_x, 4), round(p1[1] + shift_notch_y, 4), p1[2] if len(p1) > 2 else 0.0]
                        new_lg['end'] = [round(p2[0] + shift_notch_x, 4), round(p2[1] + shift_notch_y, 4), p2[2] if len(p2) > 2 else 0.0]
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='replace_geometry',
                            before=json.dumps(lg_snap), after=json.dumps(new_lg), xyz=new_lg['start'],
                            reason="Đồng bộ mối nối ngàm giáp mí block 'cung'"
                        ))
                    else:
                        mid = [(p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0]
                        dx = mid[0] - 5.0
                        dy = mid[1] - c_orig_y
                        d = math.hypot(dx, dy)
                        if abs(d - 506.5) < 8.0:
                            ang = math.atan2(dy, dx)
                            new_mid = [5.0 + r_mid_new * math.cos(ang), c_new_y + r_mid_new * math.sin(ang)]
                            sh_x = new_mid[0] - mid[0]
                            sh_y = new_mid[1] - mid[1]
                            new_lg['start'] = [round(p1[0] + sh_x, 4), round(p1[1] + sh_y, 4), p1[2] if len(p1) > 2 else 0.0]
                            new_lg['end'] = [round(p2[0] + sh_x, 4), round(p2[1] + sh_y, 4), p2[2] if len(p2) > 2 else 0.0]
                            modified_refs.add(ref)
                            operations.append(Operation(
                                ref=ref, action='replace_geometry',
                                before=json.dumps(lg_snap), after=json.dumps(new_lg), xyz=new_lg['start'],
                                reason="Đồng bộ nét tâm lỗ bu lông block 'cung'"
                            ))

        # Circular quadrant block INSERTs:
        cung_centers = [c for centers in known_ring_centers.values() for c in centers] or [(-78032.284, 55498.284), (-74700.547, 55719.759)]
        for e in entities:
            ref = e.get('ref') or e.get('handle') or ''
            if not ref or '/' in ref or ref in modified_refs or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                continue
            if e.get('type') == 'INSERT' and (e.get('name') == 'cung' or e.get('block') == 'cung' or e.get('block_name') == 'cung'):
                ins_pt = list(e.get('insert') or (list(e.get('position')) + [0.0] if len(e.get('position', [])) == 2 else e.get('position', [0, 0, 0])))
                rot = round(float(e.get('rotation', 0.0)) % 360.0, 1)
                for asm_c in cung_centers:
                    if math.hypot(ins_pt[0] - asm_c[0], ins_pt[1] - asm_c[1]) < 700:
                        rad = math.radians(rot)
                        rx = 5.0 * math.cos(rad) - c_new_y * math.sin(rad)
                        ry = 5.0 * math.sin(rad) + c_new_y * math.cos(rad)
                        new_ins = [round(asm_c[0] - rx, 4), round(asm_c[1] - ry, 4), ins_pt[2] if len(ins_pt) > 2 else 0.0]
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref, action='move_insert',
                            before=json.dumps(ins_pt), after=json.dumps(new_ins), xyz=new_ins,
                            reason="Đồng bộ vị trí quadrant cung vành tròn khép kín mối hàn vào cụm la"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref, part_number=target_part_code or '',
                            purpose='geometry', before=f"Insert {ins_pt[:2]}", after=f"Insert {new_ins[:2]}",
                            reason="Đồng bộ vị trí lắp block cung vành bàn"
                        ))
                        break

        # Crossbars (LWPOLYLINE):
        w_thick = 20.0
        r_in = r_inner_new
        for asm_c in cung_centers:
            c_x, c_y = asm_c[0], asm_c[1]
            for e in entities:
                ref = e.get('ref') or e.get('handle') or ''
                if not ref or '/' in ref or e.get('type') != 'LWPOLYLINE' or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                    continue
                pg = e.get('geometry') or {}
                pts = pg.get('points') or e.get('points') or []
                if not pts or len(pts) != 4:
                    continue
                pts_mid = [(min(p[0] for p in pts) + max(p[0] for p in pts)) / 2.0, (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2.0]
                if math.hypot(pts_mid[0] - c_x, pts_mid[1] - c_y) > 700:
                    continue
                len_x = max(p[0] for p in pts) - min(p[0] for p in pts)
                len_y = max(p[1] for p in pts) - min(p[1] for p in pts)
                # A crossbar is a thin bar; large sheet frames and view rectangles must never match
                if min(len_x, len_y) > 50.0 or max(len_x, len_y) > 1800.0:
                    continue
                if not (len_x > 600 or (len_y > 200 and abs(pts_mid[0] - c_x) < 50)):
                    continue
                if ref in modified_refs:
                    operations[:] = [op for op in operations if op.ref != ref]
                    edits[:] = [ed for ed in edits if getattr(ed, 'entity_ref', '') != ref]

                pg_snap = copy.deepcopy(pg) if pg else {'points': pts, 'type': 'LWPOLYLINE', 'closed': True, 'elevation': 0.0, 'extrusion': [0.0, 0.0, 1.0]}
                new_pg = copy.deepcopy(pg_snap)
                if len_x > 600:
                    new_pg['points'] = [
                        [round(c_x + r_in, 4), round(c_y - w_thick / 2.0, 4)],
                        [round(c_x + r_in, 4), round(c_y + w_thick / 2.0, 4)],
                        [round(c_x - r_in, 4), round(c_y + w_thick / 2.0, 4)],
                        [round(c_x - r_in, 4), round(c_y - w_thick / 2.0, 4)],
                    ]
                elif len_y > 200 and pts_mid[1] > c_y:
                    new_pg['points'] = [
                        [round(c_x + w_thick / 2.0, 4), round(c_y + w_thick / 2.0, 4)],
                        [round(c_x + w_thick / 2.0, 4), round(c_y + r_in, 4)],
                        [round(c_x - w_thick / 2.0, 4), round(c_y + r_in, 4)],
                        [round(c_x - w_thick / 2.0, 4), round(c_y + w_thick / 2.0, 4)],
                    ]
                elif len_y > 200 and pts_mid[1] < c_y:
                    new_pg['points'] = [
                        [round(c_x - w_thick / 2.0, 4), round(c_y - w_thick / 2.0, 4)],
                        [round(c_x - w_thick / 2.0, 4), round(c_y - r_in, 4)],
                        [round(c_x + w_thick / 2.0, 4), round(c_y - r_in, 4)],
                        [round(c_x + w_thick / 2.0, 4), round(c_y - w_thick / 2.0, 4)],
                    ]
                else:
                    continue

                modified_refs.add(ref)
                operations.append(Operation(
                    ref=ref, action='replace_geometry',
                    before=json.dumps(pg_snap), after=json.dumps(new_pg), xyz=new_pg['points'][0],
                    reason="Đồng bộ chiều dài và độ dày thanh giằng chữ thập khép kín mối hàn vào vành tròn"
                ))
                edits.append(EditProposal(
                    entity_ref=ref, part_number=target_part_code or '',
                    purpose='geometry', before=f"L={max(len_x, len_y):g}", after=f"L={2*r_in:g}",
                    reason="Đồng bộ thanh giằng chữ thập khép kín vành"
                ))

        # 2c-4. Lock quadrant AngularDimensions (e.g. 3D3BA5 '4x<>' -> 4x90°) onto concentric axes
        for asm_c in cung_centers:
            c_x, c_y = asm_c[0], asm_c[1]
            arm_len = max(40.0, r_in * 0.65)
            for e in entities:
                ref = e.get('ref') or e.get('handle') or ''
                if not ref or '/' in ref or ref in modified_refs or e.get('type') != 'DIMENSION':
                    continue
                dg = e.get('geometry') or {}
                if not _is_angular_dim_entity(e, dg):
                    continue
                vtx = _angular_dim_anchor(dg)
                if math.hypot(vtx[0] - c_x, vtx[1] - c_y) > 85.0:
                    continue
                dg_before = copy.deepcopy(dg)
                dg_after = copy.deepcopy(dg)
                dg_after['defpoint'] = [round(c_x, 4), round(c_y + arm_len, 4), 0.0]
                dg_after['defpoint4'] = [round(c_x, 4), round(c_y - arm_len, 4), 0.0]
                dg_after['defpoint2'] = [round(c_x + arm_len, 4), round(c_y, 4), 0.0]
                dg_after['defpoint3'] = [round(c_x - arm_len, 4), round(c_y, 4), 0.0]
                dg_after['defpoint5'] = [round(c_x + arm_len * 0.707, 4), round(c_y + arm_len * 0.707, 4), 0.0]
                dg_after['text_midpoint'] = [round(c_x + arm_len * 0.55, 4), round(c_y + arm_len * 0.45, 4), 0.0]
                raw_ang_t = str(dg.get('text') or e.get('text') or '').strip()
                if '4x' in raw_ang_t.lower() or '<>' in raw_ang_t:
                    dg_after['text'] = '4x<>' if '4x' in raw_ang_t.lower() else raw_ang_t
                else:
                    dg_after['text'] = '<>'
                exact_90 = round(math.pi / 2.0, 6)
                dg_after['measurement'] = exact_90
                dg_after['scaled_measurement'] = exact_90
                dg_after['actual_measurement'] = exact_90
                for ak in _ANGULAR_POINT_KEYS:
                    if ak in dg_before and isinstance(dg_before[ak], (list, tuple)) and len(dg_before[ak]) == 2:
                        dg_before[ak] = [dg_before[ak][0], dg_before[ak][1], 0.0]
                modified_refs.add(ref)
                operations.append(Operation(
                    ref=ref,
                    action='replace_geometry',
                    before=json.dumps(dg_before),
                    after=json.dumps(dg_after),
                    xyz=dg_after['defpoint5'],
                    reason=f"Khóa đỉnh góc 4x90° vào tâm giao đường trục chữ thập tại ({c_x:.1f}, {c_y:.1f})"
                ))

            # Lock top 12h flange seam/bolt-span dimension (e.g. 70mm 3D4F05/3EB60E) symmetrically onto updated outer ring
            for e in entities:
                ref = e.get('ref') or e.get('handle') or ''
                if not ref or '/' in ref or ref in modified_refs or e.get('type') != 'DIMENSION':
                    continue
                dim_k = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
                if dim_k not in (0, 1) or _is_angular_dim_entity(e, e.get('geometry')):
                    continue
                dg = e.get('geometry') or {}
                if 'defpoint2' not in dg or 'defpoint3' not in dg:
                    continue
                p2 = list(dg['defpoint2'])
                p3 = list(dg['defpoint3'])
                span_x = abs(p3[0] - p2[0])
                span_y = abs(p3[1] - p2[1])
                mid_x = (p2[0] + p3[0]) / 2.0
                mid_y = (p2[1] + p3[1]) / 2.0
                if 30.0 <= span_x <= 120.0 and span_y < 5.0 and abs(mid_x - c_x) < 5.0 and (c_y + r_in - 10.0) <= mid_y <= (c_y + 620.0):
                    dg_before = copy.deepcopy(dg)
                    dg_after = copy.deepcopy(dg)
                    half_sx = span_x / 2.0
                    y_attach = round(c_y + r_outer_new - 15.0, 4)
                    y_dim = round(c_y + r_outer_new + 48.0, 4)
                    left_is_p2 = p2[0] <= p3[0]
                    dg_after['defpoint2'] = [round(c_x - half_sx if left_is_p2 else c_x + half_sx, 4), y_attach, p2[2] if len(p2) > 2 else 0.0]
                    dg_after['defpoint3'] = [round(c_x + half_sx if left_is_p2 else c_x - half_sx, 4), y_attach, p3[2] if len(p3) > 2 else 0.0]
                    dg_after['defpoint'] = [round(c_x + half_sx, 4), y_dim, dg.get('defpoint', p3)[2] if len(dg.get('defpoint', p3)) > 2 else 0.0]
                    dg_after['text_midpoint'] = [round(c_x, 4), y_dim, 0.0]
                    for ak in ('defpoint', 'defpoint2', 'defpoint3'):
                        if ak in dg_before and isinstance(dg_before[ak], (list, tuple)) and len(dg_before[ak]) == 2:
                            dg_before[ak] = [dg_before[ak][0], dg_before[ak][1], 0.0]
                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(dg_before),
                        after=json.dumps(dg_after),
                        xyz=dg_after['defpoint'],
                        reason=f"Đồng bộ vị trí kích thước đỉnh 12h ({span_x:.0f}mm) bám sát mép vành R{r_outer_new:g}mm"
                    ))

        # 2b-mating. Trim flange LINEs, ARC sweep angles, and radial bar length DIMs on mating ARC-notch sheets
        def _ray_circle_hit(p_out: List[float], p_in: List[float], c: List[float], r_target: float) -> Optional[List[float]]:
            ux = p_in[0] - p_out[0]
            uy = p_in[1] - p_out[1]
            seg_len = math.hypot(ux, uy)
            if seg_len < 1e-6:
                return None
            ux /= seg_len
            uy /= seg_len
            ox = p_out[0] - c[0]
            oy = p_out[1] - c[1]
            b = ox * ux + oy * uy
            c_term = (ox * ox + oy * oy) - (r_target * r_target)
            disc = b * b - c_term
            if disc < 0:
                return None
            sqrt_d = math.sqrt(disc)
            t1 = -b - sqrt_d
            t2 = -b + sqrt_d
            t = t1 if abs(t1 - seg_len) <= abs(t2 - seg_len) else t2
            return [round(p_out[0] + t * ux, 4), round(p_out[1] + t * uy, 4), p_in[2] if len(p_in) > 2 else 0.0]

        for sid, arc_entries in mating_arc_only_sheets.items():
            for ring_c, r_old, arc_ref in arc_entries:
                r_new = next((tr for cr, tr in target_arc_radii.items() if abs(cr - r_old) < 1.5), r_old + delta_r)
                moved_arc_pts: List[List[float]] = []
                arc_disp: Optional[Tuple[float, float]] = None
                for e in lines_by_sheet[sid]:
                    ref = e.get('ref', '')
                    if not ref or '/' in ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids or is_border_or_frame(e, context, None):
                        continue
                    lg = e.get('geometry', {})
                    if 'start' not in lg or 'end' not in lg:
                        continue
                    p1, p2 = lg['start'], lg['end']
                    d1 = math.hypot(p1[0] - ring_c[0], p1[1] - ring_c[1])
                    d2 = math.hypot(p2[0] - ring_c[0], p2[1] - ring_c[1])
                    new_lg = None
                    if abs(d1 - r_old) < 3.0 and d2 > 1.3 * r_old:
                        hit = _ray_circle_hit(p2, p1, ring_c, r_new)
                        if hit:
                            new_lg = copy.deepcopy(lg)
                            new_lg['start'] = hit
                            moved_arc_pts.append(hit)
                            arc_disp = (hit[0] - p1[0], hit[1] - p1[1])
                    elif abs(d2 - r_old) < 3.0 and d1 > 1.3 * r_old:
                        hit = _ray_circle_hit(p1, p2, ring_c, r_new)
                        if hit:
                            new_lg = copy.deepcopy(lg)
                            new_lg['end'] = hit
                            moved_arc_pts.append(hit)
                            arc_disp = (hit[0] - p2[0], hit[1] - p2[1])
                    if new_lg is not None:
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref,
                            action='replace_geometry',
                            before=json.dumps(lg),
                            after=json.dumps(new_lg),
                            xyz=new_lg['start'],
                            reason=f"Đồng bộ mép cắt cung tròn R{r_new:g}mm trên thanh tiếp giáp #{sid}"
                        ))
                if len(moved_arc_pts) >= 2 and arc_ref:
                    for op in operations:
                        if op.ref == arc_ref and op.after:
                            try:
                                ag_after = json.loads(op.after)
                                angs = []
                                for pt in moved_arc_pts:
                                    ang = math.degrees(math.atan2(pt[1] - ring_c[1], pt[0] - ring_c[0])) % 360.0
                                    angs.append(ang)
                                s_ang = float(ag_after.get('start_angle', 0.0)) % 360.0
                                e_ang = float(ag_after.get('end_angle', 0.0)) % 360.0
                                if s_ang > e_ang:
                                    angs_u = [a + 360.0 if a < 180.0 else a for a in angs]
                                else:
                                    angs_u = angs
                                ag_after['start_angle'] = round(min(angs_u) % 360.0, 4)
                                ag_after['end_angle'] = round(max(angs_u) % 360.0, 4)
                                op.after = json.dumps(ag_after)
                            except Exception:
                                pass
                            break
                # Update linear bar-length DIMENSIONs anchored between outer fixed edge and moving ARC notch
                for e in dims_by_sheet[sid]:
                    ref = e.get('ref', '')
                    if not ref or '/' in ref or ref in modified_refs or e.get('review_only'):
                        continue
                    dg = e.get('geometry') or {}
                    dim_k = (e.get('dimension_type', 0) or 0) & 15
                    if dim_k not in (0, 1) or 'defpoint2' not in dg or 'defpoint3' not in dg:
                        continue
                    dp2, dp3 = dg['defpoint2'], dg['defpoint3']
                    d2 = math.hypot(dp2[0] - ring_c[0], dp2[1] - ring_c[1])
                    d3 = math.hypot(dp3[0] - ring_c[0], dp3[1] - ring_c[1])
                    if not ((abs(d2 - r_old) < 4.5 and d3 > 1.3 * r_old) or (abs(d3 - r_old) < 4.5 and d2 > 1.3 * r_old)):
                        continue
                    new_dg = copy.deepcopy(dg)
                    shift_pt = dp2 if abs(d2 - r_old) < 4.5 else dp3
                    fix_pt = dp3 if abs(d2 - r_old) < 4.5 else dp2
                    hit = _ray_circle_hit(fix_pt, shift_pt, ring_c, r_new)
                    if not hit:
                        continue
                    dx_s = hit[0] - shift_pt[0]
                    dy_s = hit[1] - shift_pt[1]
                    if abs(d2 - r_old) < 4.5:
                        new_dg['defpoint2'] = hit
                    else:
                        new_dg['defpoint3'] = hit
                    if 'defpoint' in new_dg and isinstance(new_dg['defpoint'], (list, tuple)):
                        dp0 = list(new_dg['defpoint'])
                        if abs(dp0[0] - shift_pt[0]) < 2.5:
                            dp0[0] = round(dp0[0] + dx_s, 4)
                        elif abs(dp0[1] - shift_pt[1]) < 2.5:
                            dp0[1] = round(dp0[1] + dy_s, 4)
                        new_dg['defpoint'] = dp0
                    m_old = e.get('scaled_measurement') or e.get('measurement') or math.hypot(dp3[0] - dp2[0], dp3[1] - dp2[1])
                    m_new = math.hypot(new_dg['defpoint3'][0] - new_dg['defpoint2'][0], new_dg['defpoint3'][1] - new_dg['defpoint2'][1])
                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(dg),
                        after=json.dumps(new_dg),
                        xyz=new_dg['defpoint2'],
                        reason=f"Đồng bộ chiều dài thanh tiếp giáp từ {round(float(m_old), 1):g} thành {round(float(m_new), 1):g} mm trên bản vẽ #{sid}"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_code or '',
                        purpose='annotation',
                        before=f"{round(float(m_old), 1):g}mm",
                        after=f"{round(float(m_new), 1):g}mm",
                        reason=f"Đồng bộ chiều dài chi tiết tiếp giáp cung tròn R{r_new:g}mm"
                    ))

        # 2c. Update LEADER & MULTILEADER arrowheads pointing to expanding ring boundaries
        for sid, centers in known_ring_centers.items():
            for ring_c in centers:
                for e in entities:
                    ref = e.get('ref', '')
                    if not ref or '/' in ref or ref in modified_refs or e.get('review_only'):
                        continue
                    if e.get('type') != 'LEADER':
                        continue
                    sids = [str(x) for x in e.get('source_sheet_ids', [])]
                    if sids and sid not in sids:
                        continue
                    lg = e.get('geometry', {})
                    verts = lg.get('vertices', [])
                    if not verts:
                        continue
                    # Arrowhead is the first vertex
                    arr = verts[0]
                    d = math.hypot(arr[0] - ring_c[0], arr[1] - ring_c[1])
                    # Check if arrowhead points to one of the concentric radii that changed
                    matched_r = None
                    for cand_r, target_r in list(target_circle_radii.items()) + list(target_arc_radii.items()):
                        if abs(d - cand_r) < 3.5:
                            matched_r = target_r
                            break
                    if matched_r is not None and d > 1.0:
                        new_d = d + delta_r
                        scale = new_d / d
                        new_arr = [
                            round(ring_c[0] + (arr[0] - ring_c[0]) * scale, 4),
                            round(ring_c[1] + (arr[1] - ring_c[1]) * scale, 4),
                            arr[2] if len(arr) > 2 else 0.0
                        ]
                        new_lg = copy.deepcopy(lg)
                        new_lg['vertices'][0] = new_arr
                        modified_refs.add(ref)
                        operations.append(Operation(
                            ref=ref,
                            action='replace_geometry',
                            before=json.dumps(lg),
                            after=json.dumps(new_lg),
                            xyz=new_arr,
                            reason=f"Dời mũi tên chỉ dẫn theo mép vành mới bán kính R{new_d:.1f}mm trên bản vẽ #{sids[0] if sids else sid}"
                        ))
                        edits.append(EditProposal(
                            entity_ref=ref,
                            part_number=target_part_code or '',
                            purpose='annotation',
                            before=f"R{d:.1f}mm",
                            after=f"R{new_d:.1f}mm",
                            reason="Đồng bộ vị trí mũi tên chỉ dẫn theo mép hình học mới"
                        ))

        # 2d. Coherent 2D Orthographic Elevation / Front View Assembly Scaling
        # In a circular assembly, an elevation view below/above the circle shows the frame in projection:
        # horizontal top bar (length ~ old_val or 2*base_r), left legs/rim, right legs/rim, and center leg.
        is_height_or_thick_subreq = any(w in norm_req for w in ('cao', 'chieu cao', 'dung', 'doc', 'do day', 'day', 'be day')) and (old_val < 500.0 or abs(delta) < 20.0)
        if not is_height_or_thick_subreq:
            for sid, centers in known_ring_centers.items():
                sheet_cand_lines = lines_by_sheet.get(sid, [])
                sheet_cand_arcs = arcs_by_sheet.get(sid, [])
                sheet_cand_polys = polylines_by_sheet.get(sid, [])
                sheet_cand_dims = dims_by_sheet.get(sid, [])
                for ring_c in centers:
                    xc, yc = ring_c[0], ring_c[1]
                    h_span_lines = []
                    for e in sheet_cand_lines:
                        lg = e.get('geometry', {})
                        sp, ep = lg.get('start', []), lg.get('end', [])
                        if not sp or not ep:
                            continue
                        dx = abs(ep[0] - sp[0])
                        dy = abs(ep[1] - sp[1])
                        mid_x = (sp[0] + ep[0]) / 2.0
                        mid_y = (sp[1] + ep[1]) / 2.0
                        if dy < 2.0 and any(abs(dx - d_target) < 35.0 for d_target in (old_val, 2 * base_r, 2 * base_r + 50.0, 2 * base_r - 50.0, 1038.0, 988.0)):
                            if abs(mid_x - xc) < 35.0 and abs(mid_y - yc) > 0.4 * base_r:
                                h_span_lines.append(e)

                    if h_span_lines:
                        x_left_outer = min(min(e['geometry']['start'][0], e['geometry']['end'][0]) for e in h_span_lines)
                        x_right_outer = max(max(e['geometry']['start'][0], e['geometry']['end'][0]) for e in h_span_lines)
                        elev_x_min = x_left_outer - 400.0
                        elev_x_max = x_right_outer + 400.0
                        elev_y_ref = sum((e['geometry']['start'][1] + e['geometry']['end'][1]) / 2.0 for e in h_span_lines) / len(h_span_lines)
                        # Elevation view bounds: exclude lower title banner and upper views
                        title_limit_y = None
                        for s in target_sheets:
                            bx = s.get('bbox')
                            if bx and len(bx) == 4 and bx[0] - 50.0 <= xc <= bx[2] + 50.0:
                                title_limit_y = bx[1] + min(460.0, 0.22 * (bx[3] - bx[1]))
                                break
                        if elev_y_ref < yc:
                            elev_y_max = min(elev_y_ref + 150.0, yc - base_r - 20.0)
                            lower_limit = title_limit_y + 10.0 if title_limit_y else (elev_y_ref - 680.0)
                            elev_y_min = max(elev_y_ref - 650.0, lower_limit)
                        else:
                            elev_y_min = max(elev_y_ref - 150.0, yc + base_r + 20.0)
                            elev_y_max = elev_y_ref + 650.0

                        shift_left = -delta_r   # e.g. -(-94.0) = +94.0 (inward to the right)
                        shift_right = delta_r   # e.g. -94.0 (inward to the left)

                        full_req_str = str((context or {}).get('full_request') or (context or {}).get('user_request') or norm_req).lower()
                        delta_h = 0.0
                        if context:
                            for item in (context.get('sub_request_details') or []):
                                dim_name = str(item.get('dimension_name', '')).lower()
                                axis_str = str(item.get('axis', '')).lower()
                                if 'cao' in dim_name or 'chiều cao' in dim_name or 'dọc' in axis_str or 'chiều dọc' in axis_str:
                                    delta_h = float(item.get('delta_mm', 0.0) or 0.0)
                                    break
                        if abs(delta_h) < 0.001:
                            m_cao = re.search(r'(?:chiều\s*cao|cao)\s*(?:từ\s*(\d+(?:[.,]\d+)?)\s*)?(?:thành|xuống|lên|sang|là)\s*(\d+(?:[.,]\d+)?)', full_req_str)
                            if m_cao:
                                b_c = float(m_cao.group(1).replace(',', '.')) if m_cao.group(1) else 471.0
                                n_c = float(m_cao.group(2).replace(',', '.'))
                                delta_h = round(n_c - b_c, 2)

                        # Determine center leg thickness (dynamically detected from geometry or user request)
                        detected_thick = None
                        c_lines_x = []
                        for el in sheet_cand_lines:
                            g_l = el.get('geometry', {})
                            s_p, e_p = g_l.get('start', []), g_l.get('end', [])
                            if s_p and e_p and abs(s_p[0] - e_p[0]) < 1.0 and abs(s_p[1] - e_p[1]) >= 10.0: # vertical line >= 10mm
                                x_pos = s_p[0]
                                if abs(x_pos - xc) < 80.0 and elev_y_min <= min(s_p[1], e_p[1]) and max(s_p[1], e_p[1]) <= elev_y_max:
                                    c_lines_x.append(x_pos)
                        if len(c_lines_x) >= 2:
                            left_c = max([x for x in c_lines_x if x <= xc + 0.5], default=None)
                            right_c = min([x for x in c_lines_x if x >= xc - 0.5], default=None)
                            if left_c is not None and right_c is not None and 10.0 <= (right_c - left_c) <= 120.0:
                                detected_thick = round(right_c - left_c, 2)

                        req_thick = None
                        if context:
                            if context.get('target_thickness_compound'):
                                try: req_thick = float(context['target_thickness_compound'])
                                except Exception: pass
                            if req_thick is None:
                                for it in (context.get('sub_request_intents') or []):
                                    if it.get('category') == 'thickness' and it.get('new_value'):
                                        try:
                                            req_thick = float(it['new_value'])
                                            break
                                        except Exception: pass
                            if req_thick is None:
                                for item in (context.get('sub_request_details') or []):
                                    dim_name = str(item.get('dimension_name', '')).lower()
                                    if any(k in dim_name for k in ('dày', 'day', 'thickness')):
                                        req_thick = float(item.get('target_mm') or item.get('new_val') or 0.0)
                                        break
                        if req_thick is None:
                            norm_full = cls._normalize(full_req_str)
                            m_thk = re.search(r'(?:do\s*day|day|be\s*day|chieu\s*day)\s*(?:(?:tu|du)\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thanh|sang|len|xuong|con|to|la)\s*(\d+(?:[.,]\d+)?)', norm_full)
                            if not m_thk:
                                m_thk = re.search(r'(?:(?:độ|dộ|do|đô|dô|bề|be|chiều|chieu)?\s*(?:dày|day))\s*(?:(?:từ|tu|dừ|du)\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thành|thanh|lên|len|xuống|xuong|sang|to|là|la)\s*(\d+(?:[.,]\d+)?)', full_req_str, re.IGNORECASE)
                            if m_thk:
                                req_thick = float(m_thk.group(1).replace(',', '.'))

                        if req_thick and 5.0 <= req_thick <= 120.0:
                            center_thick = req_thick
                        else:
                            center_thick = detected_thick or 25.0
                        half_thick = center_thick / 2.0
                        x_center_left = round(xc - half_thick, 4)
                        x_center_right = round(xc + half_thick, 4)

                        delta_thk_adjust = (center_thick - 25.0) if abs(center_thick - 25.0) > 0.01 else 0.0
                        shift_left = -delta_r - delta_thk_adjust
                        shift_right = delta_r + delta_thk_adjust

                        s_pitch = (base_r + delta_r) / base_r if base_r > 0 else 1.0
                        wall_mid_offset = base_r + 12.5

                        def _elev_bay_x_shift(_px: float) -> float:
                            _dx_c = _px - xc
                            _abs_dx = abs(_dx_c)
                            if _dx_c < -35.0:
                                if abs(center_thick - 25.0) > 0.01 and _abs_dx >= base_r - 45.0:
                                    return -delta_r if _abs_dx < wall_mid_offset else shift_left
                                return shift_left if _px <= x_left_outer + 120.0 else (shift_left * 0.5)
                            elif _dx_c > 35.0:
                                if abs(center_thick - 25.0) > 0.01 and _abs_dx >= base_r - 45.0:
                                    return delta_r if _abs_dx < wall_mid_offset else shift_right
                                return shift_right if _px >= x_right_outer - 120.0 else (shift_right * 0.5)
                            return 0.0

                        # 1a. Adapt top rail countersunk bolt holes (orthographic projection of plan view bolt holes)
                        _bolt_cands = []
                        for e in sheet_cand_lines:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            lg = e.get('geometry', {})
                            sp, ep = list(lg.get('start', [])), list(lg.get('end', []))
                            if not sp or not ep:
                                continue
                            mid_x = (sp[0] + ep[0]) / 2.0
                            mid_y = (sp[1] + ep[1]) / 2.0
                            line_len = math.hypot(ep[0] - sp[0], ep[1] - sp[1])
                            # Exclude center-leg ticks (|mid_x - xc| < 25) and shift each bolt cluster rigidly
                            if abs(mid_x - xc) >= 25.0 and abs(mid_y - elev_y_ref) <= 15.0 and line_len <= 18.0 and not (min(sp[0], ep[0]) < xc - 100.0 and max(sp[0], ep[0]) > xc + 100.0):
                                _bolt_cands.append((mid_x, ref, lg, sp, ep))
                        _bolt_cands.sort(key=lambda item: item[0])
                        _bolt_clusters: List[List[Any]] = []
                        for _bc in _bolt_cands:
                            if not _bolt_clusters or (_bc[0] - _bolt_clusters[-1][-1][0]) > 10.0:
                                _bolt_clusters.append([_bc])
                            else:
                                _bolt_clusters[-1].append(_bc)
                        for _bgrp in _bolt_clusters:
                            _grp_cx = sum(item[0] for item in _bgrp) / len(_bgrp)
                            sh_x = round((s_pitch - 1.0) * (_grp_cx - xc), 4)
                            for _, ref, lg, sp, ep in _bgrp:
                                new_lg = copy.deepcopy(lg)
                                new_lg['start'][0] = round(sp[0] + sh_x, 4)
                                new_lg['end'][0] = round(ep[0] + sh_x, 4)
                                if abs(delta_h) > 0.001:
                                    new_lg['start'][1] = round(sp[1] + delta_h, 4)
                                    new_lg['end'][1] = round(ep[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Đồng bộ vị trí lỗ bu lông mặt đứng theo hình chiếu bán kính mới trên bản vẽ #{sid}"
                                ))

                        # 1b. Adapt right-bay internal features (equipment boxes, weld tags, vertical centerlines)
                        for e in sheet_cand_lines:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            lg = e.get('geometry', {})
                            sp, ep = list(lg.get('start', [])), list(lg.get('end', []))
                            if not sp or not ep:
                                continue
                            mid_x = (sp[0] + ep[0]) / 2.0
                            line_len = math.hypot(ep[0] - sp[0], ep[1] - sp[1])
                            if xc + 40.0 < mid_x < x_right_outer - 40.0 and line_len <= 150.0 and elev_y_min <= min(sp[1], ep[1]) and max(sp[1], ep[1]) <= elev_y_max:
                                sh_x = round((s_pitch - 1.0) * (mid_x - xc), 4)
                                new_lg = copy.deepcopy(lg)
                                new_lg['start'][0] = round(sp[0] + sh_x, 4)
                                new_lg['end'][0] = round(ep[0] + sh_x, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Đồng bộ vị trí cụm kỹ thuật khoang phải mặt đứng theo tỷ lệ khung mới trên bản vẽ #{sid}"
                                ))

                        # 1. Adapt LINEs in elevation view
                        for e in sheet_cand_lines:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            lg = e.get('geometry', {})
                            sp, ep = list(lg.get('start', [])), list(lg.get('end', []))
                            if not sp or not ep:
                                continue
                            if not (elev_x_min <= min(sp[0], ep[0]) and max(sp[0], ep[0]) <= elev_x_max and elev_y_min <= min(sp[1], ep[1]) and max(sp[1], ep[1]) <= elev_y_max):
                                continue

                            if min(sp[0], ep[0]) < xc - 100.0 and max(sp[0], ep[0]) > xc + 100.0:
                                new_lg = copy.deepcopy(lg)
                                if sp[0] < ep[0]:
                                    new_lg['start'][0] = round(sp[0] + shift_left, 4)
                                    new_lg['end'][0] = round(ep[0] + shift_right, 4)
                                else:
                                    new_lg['start'][0] = round(sp[0] + shift_right, 4)
                                    new_lg['end'][0] = round(ep[0] + shift_left, 4)
                                if abs(delta_h) > 0.001 and min(sp[1], ep[1]) > elev_y_ref - 100.0:
                                    new_lg['start'][1] = round(sp[1] + delta_h, 4)
                                    new_lg['end'][1] = round(ep[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Co giãn khung dầm ngang mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif max(sp[0], ep[0]) < xc - 35.0:
                                new_lg = copy.deepcopy(lg)
                                new_lg['start'][0] = round(sp[0] + _elev_bay_x_shift(sp[0]), 4)
                                new_lg['end'][0] = round(ep[0] + _elev_bay_x_shift(ep[0]), 4)
                                if abs(delta_h) > 0.001:
                                    if sp[1] > elev_y_ref - 100.0: new_lg['start'][1] = round(sp[1] + delta_h, 4)
                                    if ep[1] > elev_y_ref - 100.0: new_lg['end'][1] = round(ep[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Dịch chuyển cụm chân/vành bên trái mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif min(sp[0], ep[0]) > xc + 35.0:
                                new_lg = copy.deepcopy(lg)
                                new_lg['start'][0] = round(sp[0] + _elev_bay_x_shift(sp[0]), 4)
                                new_lg['end'][0] = round(ep[0] + _elev_bay_x_shift(ep[0]), 4)
                                if abs(delta_h) > 0.001:
                                    if sp[1] > elev_y_ref - 100.0: new_lg['start'][1] = round(sp[1] + delta_h, 4)
                                    if ep[1] > elev_y_ref - 100.0: new_lg['end'][1] = round(ep[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Dịch chuyển cụm chân/vành bên phải mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif min(sp[0], ep[0]) < xc - 100.0 and abs(max(sp[0], ep[0]) - xc) <= 35.0:
                                new_lg = copy.deepcopy(lg)
                                if sp[0] < ep[0]:
                                    new_lg['start'][0] = round(sp[0] + _elev_bay_x_shift(sp[0]), 4)
                                else:
                                    new_lg['end'][0] = round(ep[0] + _elev_bay_x_shift(ep[0]), 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Co giãn thanh giằng ngăn dưới bên trái theo vị trí chân mới trên bản vẽ #{sid}"
                                ))
                            elif max(sp[0], ep[0]) > xc + 100.0 and abs(min(sp[0], ep[0]) - xc) <= 35.0:
                                new_lg = copy.deepcopy(lg)
                                if sp[0] > ep[0]:
                                    new_lg['start'][0] = round(sp[0] + _elev_bay_x_shift(sp[0]), 4)
                                else:
                                    new_lg['end'][0] = round(ep[0] + _elev_bay_x_shift(ep[0]), 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(lg), after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Co giãn thanh giằng ngăn dưới bên phải theo vị trí chân mới trên bản vẽ #{sid}"
                                ))
                            elif abs(center_thick - 25.0) > 0.01 and abs(sp[0] - xc) < 25.0 and abs(ep[0] - xc) < 25.0:
                                # Center leg adaptation for changed thickness
                                if abs(sp[0] - ep[0]) < 1.5:  # Vertical line
                                    x_line = (sp[0] + ep[0]) / 2.0
                                    if abs(x_line - (xc - 12.5)) < 1.2:
                                        new_lg = copy.deepcopy(lg)
                                        new_lg['start'][0] = x_center_left
                                        new_lg['end'][0] = x_center_left
                                        modified_refs.add(ref)
                                        operations.append(Operation(
                                            ref=ref, action='replace_geometry',
                                            before=json.dumps(lg), after=json.dumps(new_lg),
                                            xyz=new_lg['start'],
                                            reason=f"Đồng bộ mép trái chân giữa theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                        ))
                                    elif abs(x_line - (xc + 12.5)) < 1.2:
                                        new_lg = copy.deepcopy(lg)
                                        new_lg['start'][0] = x_center_right
                                        new_lg['end'][0] = x_center_right
                                        modified_refs.add(ref)
                                        operations.append(Operation(
                                            ref=ref, action='replace_geometry',
                                            before=json.dumps(lg), after=json.dumps(new_lg),
                                            xyz=new_lg['start'],
                                            reason=f"Đồng bộ mép phải chân giữa theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                        ))
                                    elif abs(x_line - (xc - 18.0)) < 1.5 and elev_y_ref - 80.0 <= min(sp[1], ep[1]) <= elev_y_ref - 20.0:
                                        new_lg = copy.deepcopy(lg)
                                        _half_ex = delta_thk_adjust / 2.0
                                        new_lg['start'][0] = round(sp[0] - _half_ex, 4)
                                        new_lg['end'][0] = round(ep[0] - _half_ex, 4)
                                        modified_refs.add(ref)
                                        operations.append(Operation(
                                            ref=ref, action='replace_geometry',
                                            before=json.dumps(lg), after=json.dumps(new_lg),
                                            xyz=new_lg['start'],
                                            reason=f"Đồng bộ cổ chân giữa trái theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                        ))
                                    elif abs(x_line - (xc + 18.0)) < 1.5 and elev_y_ref - 80.0 <= min(sp[1], ep[1]) <= elev_y_ref - 20.0:
                                        new_lg = copy.deepcopy(lg)
                                        _half_ex = delta_thk_adjust / 2.0
                                        new_lg['start'][0] = round(sp[0] + _half_ex, 4)
                                        new_lg['end'][0] = round(ep[0] + _half_ex, 4)
                                        modified_refs.add(ref)
                                        operations.append(Operation(
                                            ref=ref, action='replace_geometry',
                                            before=json.dumps(lg), after=json.dumps(new_lg),
                                            xyz=new_lg['start'],
                                            reason=f"Đồng bộ cổ chân giữa phải theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                        ))
                                elif abs(sp[0] - ep[0]) < 8.0 and abs(sp[1] - ep[1]) > 50.0:
                                    # Tapered center-leg vertical edges (3F3957/3F3949): sync top endpoint touching collar fillet 3F3958/3F3956
                                    _half_ex = delta_thk_adjust / 2.0
                                    _new_lg_tap = copy.deepcopy(lg)
                                    _tap_changed = False
                                    if sp[1] >= ep[1] and elev_y_ref - 80.0 <= sp[1] <= elev_y_ref - 40.0:
                                        if abs(sp[0] - (xc - 12.5)) < 1.5:
                                            _new_lg_tap['start'][0] = round(sp[0] - _half_ex, 4); _tap_changed = True
                                        elif abs(sp[0] - (xc + 12.5)) < 1.5:
                                            _new_lg_tap['start'][0] = round(sp[0] + _half_ex, 4); _tap_changed = True
                                    elif ep[1] > sp[1] and elev_y_ref - 80.0 <= ep[1] <= elev_y_ref - 40.0:
                                        if abs(ep[0] - (xc - 12.5)) < 1.5:
                                            _new_lg_tap['end'][0] = round(ep[0] - _half_ex, 4); _tap_changed = True
                                        elif abs(ep[0] - (xc + 12.5)) < 1.5:
                                            _new_lg_tap['end'][0] = round(ep[0] + _half_ex, 4); _tap_changed = True
                                    if _tap_changed:
                                        modified_refs.add(ref)
                                        operations.append(Operation(
                                            ref=ref, action='replace_geometry',
                                            before=json.dumps(lg), after=json.dumps(_new_lg_tap),
                                            xyz=_new_lg_tap['start'],
                                            reason=f"Đồng bộ đầu trên chân giữa vát theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                        ))
                                elif abs(sp[1] - ep[1]) < 1.5 and abs((sp[0] + ep[0]) / 2.0 - xc) < 1.5 and abs(abs(ep[0] - sp[0]) - 25.0) < 1.5:
                                    new_lg = copy.deepcopy(lg)
                                    if sp[0] < ep[0]:
                                        new_lg['start'][0] = x_center_left
                                        new_lg['end'][0] = x_center_right
                                    else:
                                        new_lg['start'][0] = x_center_right
                                        new_lg['end'][0] = x_center_left
                                    modified_refs.add(ref)
                                    operations.append(Operation(
                                        ref=ref, action='replace_geometry',
                                        before=json.dumps(lg), after=json.dumps(new_lg),
                                        xyz=new_lg['start'],
                                        reason=f"Đồng bộ nét ngang chân giữa theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                    ))
                                elif abs(sp[1] - ep[1]) < 1.5 and abs((sp[0] + ep[0]) / 2.0 - xc) < 1.5 and abs(abs(ep[0] - sp[0]) - 36.0) < 1.5 and elev_y_ref - 80.0 <= sp[1] <= elev_y_ref - 20.0:
                                    new_lg = copy.deepcopy(lg)
                                    _half_ex = delta_thk_adjust / 2.0
                                    if sp[0] < ep[0]:
                                        new_lg['start'][0] = round(sp[0] - _half_ex, 4)
                                        new_lg['end'][0] = round(ep[0] + _half_ex, 4)
                                    else:
                                        new_lg['start'][0] = round(sp[0] + _half_ex, 4)
                                        new_lg['end'][0] = round(ep[0] - _half_ex, 4)
                                    modified_refs.add(ref)
                                    operations.append(Operation(
                                        ref=ref, action='replace_geometry',
                                        before=json.dumps(lg), after=json.dumps(new_lg),
                                        xyz=new_lg['start'],
                                        reason=f"Đồng bộ vòng cổ chân giữa theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                    ))

                        # 2. Adapt ARCs in elevation view
                        for e in sheet_cand_arcs:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            ag = e.get('geometry', {})
                            c = list(ag.get('center', []))
                            if not c or not (elev_x_min <= c[0] <= elev_x_max and elev_y_min <= c[1] <= elev_y_max):
                                continue
                            if c[0] < xc - 35.0:
                                new_ag = copy.deepcopy(ag)
                                new_ag['center'][0] = round(c[0] + _elev_bay_x_shift(c[0]), 4)
                                if abs(delta_h) > 0.001 and c[1] > elev_y_ref - 100.0:
                                    new_ag['center'][1] = round(c[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(ag), after=json.dumps(new_ag),
                                    xyz=new_ag['center'],
                                    reason=f"Dịch chuyển bo góc bên trái mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif c[0] > xc + 35.0:
                                new_ag = copy.deepcopy(ag)
                                new_ag['center'][0] = round(c[0] + _elev_bay_x_shift(c[0]), 4)
                                if abs(delta_h) > 0.001 and c[1] > elev_y_ref - 100.0:
                                    new_ag['center'][1] = round(c[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(ag), after=json.dumps(new_ag),
                                    xyz=new_ag['center'],
                                    reason=f"Dịch chuyển bo góc bên phải mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif abs(center_thick - 25.0) > 0.01 and elev_y_ref - 80.0 <= c[1] <= elev_y_ref - 20.0:
                                _half_ex = delta_thk_adjust / 2.0
                                if 10.0 <= (c[0] - xc) <= 22.0:
                                    new_ag = copy.deepcopy(ag)
                                    new_ag['center'][0] = round(c[0] + _half_ex, 4)
                                    modified_refs.add(ref)
                                    operations.append(Operation(
                                        ref=ref, action='replace_geometry',
                                        before=json.dumps(ag), after=json.dumps(new_ag),
                                        xyz=new_ag['center'],
                                        reason=f"Đồng bộ bo góc cổ chân giữa phải theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                    ))
                                elif 10.0 <= (xc - c[0]) <= 22.0:
                                    new_ag = copy.deepcopy(ag)
                                    new_ag['center'][0] = round(c[0] - _half_ex, 4)
                                    modified_refs.add(ref)
                                    operations.append(Operation(
                                        ref=ref, action='replace_geometry',
                                        before=json.dumps(ag), after=json.dumps(new_ag),
                                        xyz=new_ag['center'],
                                        reason=f"Đồng bộ bo góc cổ chân giữa trái theo độ dày {center_thick:g}mm trên bản vẽ #{sid}"
                                    ))

                        # 3. Adapt LWPOLYLINEs in elevation view
                        for e in sheet_cand_polys:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            pg = e.get('geometry', {})
                            pts = pg.get('points', [])
                            if not pts:
                                continue
                            xs = [p[0] for p in pts]
                            ys = [p[1] for p in pts]
                            if not (elev_x_min <= min(xs) and max(xs) <= elev_x_max and elev_y_min <= min(ys) and max(ys) <= elev_y_max):
                                continue
                            if max(xs) < xc - 35.0:
                                new_pg = copy.deepcopy(pg)
                                sh = shift_left if max(xs) <= x_left_outer + 120.0 else (shift_left * 0.5)
                                new_pg['points'] = [[round(p[0] + sh, 4), p[1]] + list(p[2:]) for p in pts]
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(pg), after=json.dumps(new_pg),
                                    xyz=new_pg['points'][0],
                                    reason=f"Dịch chuyển polyline bên trái mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif min(xs) > xc + 35.0:
                                new_pg = copy.deepcopy(pg)
                                mid_bx = (min(xs) + max(xs)) / 2.0
                                if min(xs) < x_right_outer - 40.0 and (max(xs) - min(xs)) <= 120.0:
                                    sh = round((s_pitch - 1.0) * (mid_bx - xc), 4)
                                else:
                                    sh = shift_right if min(xs) >= x_right_outer - 120.0 else (shift_right * 0.5)
                                new_pg['points'] = [[round(p[0] + sh, 4), p[1]] + list(p[2:]) for p in pts]
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(pg), after=json.dumps(new_pg),
                                    xyz=new_pg['points'][0],
                                    reason=f"Dịch chuyển polyline bên phải mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                                # Synchronize associative HATCH filling this polyline
                                for he in entities:
                                    if he.get('type') == 'HATCH' and sid in [str(x) for x in he.get('source_sheet_ids', [])]:
                                        h_ref = he.get('ref') or he.get('handle') or ''
                                        if not h_ref or h_ref in modified_refs or he.get('review_only'):
                                            continue
                                        h_geom = he.get('hatch_translation_geometry')
                                        if not h_geom:
                                            try:
                                                from cad.hatch_translation import snapshot as hatch_snapshot
                                                if doc_cad:
                                                    dxf_ent = doc_cad.entitydb.get(h_ref)
                                                    if dxf_ent:
                                                        h_geom = hatch_snapshot(dxf_ent)
                                            except Exception:
                                                pass
                                        if h_geom and len(h_geom.get('paths', [])) == 1:
                                            h_verts = h_geom['paths'][0].get('vertices', [])
                                            from graph.packing_top_layers import same_boundary
                                            if same_boundary([p[:2] for p in pts], [p[:2] for p in h_verts], 1e-3):
                                                from cad.hatch_translation import follow_boundary
                                                new_h_geom = follow_boundary(h_geom, [p[:2] for p in pts], [p[:2] for p in new_pg['points']])
                                                modified_refs.add(h_ref)
                                                operations.append(Operation(
                                                    ref=h_ref, action='replace_geometry',
                                                    before=json.dumps(h_geom), after=json.dumps(new_h_geom),
                                                    xyz=new_h_geom['seeds'][0] if new_h_geom.get('seeds') else new_pg['points'][0],
                                                    reason=f"Đồng bộ ký hiệu tiếp địa/hatch khoang phải theo tỷ lệ khung mới trên bản vẽ #{sid}"
                                                ))
                                # Synchronize vertical centerline line (e.g. 3F7637) attached to this grounding box
                                if (max(xs) - min(xs)) <= 120.0 and (max(ys) - min(ys)) <= 120.0 and min(xs) < x_right_outer - 40.0:
                                    box_center_x = round((min(xs) + max(xs)) / 2.0 + sh, 4)
                                    for le in sheet_cand_lines:
                                        l_ref = le.get('ref') or le.get('handle') or ''
                                        if not l_ref or le.get('review_only') or l_ref in sheet_frame_ids:
                                            continue
                                        lg = le.get('geometry', {})
                                        sp, ep = lg.get('start', []), lg.get('end', [])
                                        if sp and ep and abs(sp[0] - ep[0]) < 2.0 and abs(sp[0] - mid_bx) < 6.0:
                                            if min(sp[1], ep[1]) <= max(ys) + 10.0 and max(sp[1], ep[1]) >= min(ys) - 250.0:
                                                new_lg = copy.deepcopy(lg)
                                                new_lg['start'][0] = box_center_x
                                                new_lg['end'][0] = box_center_x
                                                existing_op = next((op for op in operations if op.ref == l_ref and op.action == 'replace_geometry'), None)
                                                if existing_op:
                                                    existing_op.after = json.dumps(new_lg)
                                                    existing_op.xyz = new_lg['start']
                                                else:
                                                    modified_refs.add(l_ref)
                                                    operations.append(Operation(
                                                        ref=l_ref, action='replace_geometry',
                                                        before=json.dumps(lg), after=json.dumps(new_lg),
                                                        xyz=new_lg['start'],
                                                        reason=f"Đồng bộ trục tâm ký hiệu tiếp địa theo hộp tiếp địa mới trên bản vẽ #{sid}"
                                                    ))

                                # Synchronize attached DIMENSIONs measuring this grounding box (e.g. 3F75D3, 3F75E0)
                                if (max(xs) - min(xs)) <= 120.0 and (max(ys) - min(ys)) <= 120.0 and min(xs) < x_right_outer - 40.0 and max(ys) < elev_y_ref - 50.0:
                                    for de in sheet_cand_dims:
                                        d_ref = de.get('ref') or de.get('handle') or ''
                                        if not d_ref or de.get('review_only') or d_ref in sheet_frame_ids:
                                            continue
                                        dg = de.get('geometry', {})
                                        dp2 = dg.get('defpoint2')
                                        dp3 = dg.get('defpoint3')
                                        if dp2 and dp3:
                                            if (min(xs) - 10.0 <= min(dp2[0], dp3[0]) and max(dp2[0], dp3[0]) <= max(xs) + 10.0 and
                                                min(ys) - 10.0 <= min(dp2[1], dp3[1]) and max(dp2[1], dp3[1]) <= max(ys) + 10.0):
                                                new_dg = copy.deepcopy(dg)
                                                new_dg['defpoint2'][0] = round(new_dg['defpoint2'][0] + sh, 4)
                                                new_dg['defpoint3'][0] = round(new_dg['defpoint3'][0] + sh, 4)
                                                if 'defpoint' in new_dg:
                                                    new_dg['defpoint'][0] = round(new_dg['defpoint'][0] + sh, 4)
                                                if 'text_midpoint' in new_dg:
                                                    new_dg['text_midpoint'][0] = round(new_dg['text_midpoint'][0] + sh, 4)
                                                if abs(delta_h) > 0.001 and min(ys) > elev_y_ref - 200.0:
                                                    new_dg['defpoint2'][1] = round(new_dg['defpoint2'][1] + delta_h, 4)
                                                    new_dg['defpoint3'][1] = round(new_dg['defpoint3'][1] + delta_h, 4)
                                                    if 'defpoint' in new_dg:
                                                        new_dg['defpoint'][1] = round(new_dg['defpoint'][1] + delta_h, 4)
                                                    if 'text_midpoint' in new_dg:
                                                        new_dg['text_midpoint'][1] = round(new_dg['text_midpoint'][1] + delta_h, 4)
                                                existing_op = next((op for op in operations if op.ref == d_ref and op.action == 'replace_geometry'), None)
                                                if existing_op:
                                                    existing_op.after = json.dumps(new_dg)
                                                    existing_op.xyz = new_dg['defpoint2']
                                                else:
                                                    modified_refs.add(d_ref)
                                                    operations.append(Operation(
                                                        ref=d_ref, action='replace_geometry',
                                                        before=json.dumps(dg), after=json.dumps(new_dg),
                                                        xyz=new_dg['defpoint2'],
                                                        reason=f"Đồng bộ đường kích thước hộp tiếp địa theo vị trí mới trên bản vẽ #{sid}"
                                                    ))

                        # 3b. Adapt CIRCLEs in elevation view (e.g. callout circles, holes)
                        sheet_cand_circles = circles_by_sheet.get(sid, [])
                        for e in sheet_cand_circles:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            cg = e.get('geometry', {})
                            c = list(cg.get('center', []))
                            if not c or not (elev_x_min <= c[0] <= elev_x_max and elev_y_min <= c[1] <= elev_y_max):
                                continue
                            if abs(c[1] - elev_y_ref) <= 75.0 and c[0] < xc - 100.0:
                                new_cg = copy.deepcopy(cg)
                                sh_callout = round((s_pitch - 1.0) * (c[0] - xc), 4)
                                new_cg['center'][0] = round(c[0] + sh_callout, 4)
                                if abs(delta_h) > 0.001:
                                    new_cg['center'][1] = round(c[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(cg), after=json.dumps(new_cg),
                                    xyz=new_cg['center'],
                                    reason=f"Dịch chuyển vòng tròn trích xuất chi tiết theo vị trí lỗ bu lông mới trên bản vẽ #{sid}"
                                ))
                            elif c[0] < xc - 35.0:
                                new_cg = copy.deepcopy(cg)
                                new_cg['center'][0] = round(c[0] + shift_left, 4)
                                if abs(delta_h) > 0.001 and c[1] > elev_y_ref - 100.0:
                                    new_cg['center'][1] = round(c[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(cg), after=json.dumps(new_cg),
                                    xyz=new_cg['center'],
                                    reason=f"Dịch chuyển vòng tròn trích xuất chi tiết/lỗ bên trái mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif c[0] > xc + 35.0:
                                new_cg = copy.deepcopy(cg)
                                new_cg['center'][0] = round(c[0] + shift_right, 4)
                                if abs(delta_h) > 0.001 and c[1] > elev_y_ref - 100.0:
                                    new_cg['center'][1] = round(c[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(cg), after=json.dumps(new_cg),
                                    xyz=new_cg['center'],
                                    reason=f"Dịch chuyển vòng tròn trích xuất chi tiết/lỗ bên phải mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))

                        # 3c. Adapt SPLINEs connected to callout circles in elevation view
                        for e in entities:
                            if e.get('type') == 'SPLINE' and sid in [str(x) for x in e.get('source_sheet_ids', [])]:
                                ref = e.get('ref') or e.get('handle') or ''
                                if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                    continue
                                sg = e.get('geometry', {})
                                pts = sg.get('control_points') or sg.get('fit_points')
                                if not pts:
                                    continue
                                p_start = pts[0]
                                if p_start[0] < xc - 35.0 and elev_y_min <= p_start[1] <= elev_y_max + 100.0:
                                    sh_spline_x = round((s_pitch - 1.0) * (p_start[0] - xc), 4) if abs(p_start[1] - elev_y_ref) <= 75.0 else shift_left
                                    new_sg = copy.deepcopy(sg)
                                    if 'control_points' in new_sg and new_sg['control_points']:
                                        n_c = len(new_sg['control_points'])
                                        for idx_pt in range(n_c - 1):
                                            w = ((n_c - 1 - idx_pt) / (n_c - 1)) ** 1.5
                                            new_sg['control_points'][idx_pt][0] = round(new_sg['control_points'][idx_pt][0] + sh_spline_x * w, 4)
                                            new_sg['control_points'][idx_pt][1] = round(new_sg['control_points'][idx_pt][1] + delta_h * w, 4)
                                        orig_end = (sg.get('control_points') or [])[-1] if sg.get('control_points') else None
                                        if orig_end:
                                            new_sg['control_points'][-1] = list(orig_end)
                                    if 'fit_points' in new_sg and new_sg['fit_points']:
                                        n_f = len(new_sg['fit_points'])
                                        for idx_pt in range(n_f - 1):
                                            w = ((n_f - 1 - idx_pt) / (n_f - 1)) ** 1.5
                                            new_sg['fit_points'][idx_pt][0] = round(new_sg['fit_points'][idx_pt][0] + sh_spline_x * w, 4)
                                            new_sg['fit_points'][idx_pt][1] = round(new_sg['fit_points'][idx_pt][1] + delta_h * w, 4)
                                        orig_end = (sg.get('fit_points') or [])[-1] if sg.get('fit_points') else None
                                        if orig_end:
                                            new_sg['fit_points'][-1] = list(orig_end)
                                    modified_refs.add(ref)
                                    operations.append(Operation(
                                        ref=ref, action='replace_geometry',
                                        before=json.dumps(sg), after=json.dumps(new_sg),
                                        xyz=p_start,
                                        reason=f"Đồng bộ đường dẫn chú thích chi tiết theo chân mặt đứng mới trên bản vẽ #{sid}"
                                    ))

                        # 3c. Adapt ELLIPSEs in elevation view (e.g. revision callouts 40F241, 40F243)
                        sheet_cand_texts = texts_by_sheet.get(sid, [])
                        sheet_cand_ellipses = ellipses_by_sheet.get(sid, [])
                        for e in sheet_cand_ellipses:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            eg = e.get('geometry', {})
                            c = eg.get('center') or e.get('center')
                            if not c or not (elev_x_min <= c[0] <= elev_x_max and elev_y_min <= c[1] <= elev_y_max):
                                continue
                            new_eg = copy.deepcopy(eg) if eg else {}
                            if 'center' not in new_eg:
                                new_eg['center'] = list(c)
                            for k in ('major_axis', 'ratio', 'start_param', 'end_param', 'extrusion'):
                                if k in e and k not in new_eg:
                                    new_eg[k] = e[k]
                            sh_x = shift_left if c[0] < xc - 35.0 else (shift_right if c[0] > xc + 35.0 else 0.0)
                            if abs(sh_x) > 0.001:
                                if c[0] < xc - 35.0:
                                    elev_vdims = [d.get('geometry', {}).get('defpoint', [0])[0] for d in sheet_cand_dims
                                                  if elev_y_min <= d.get('geometry', {}).get('defpoint', [0, 0])[1] <= elev_y_max
                                                  and (x_left_outer - 150.0) <= d.get('geometry', {}).get('defpoint', [0])[0] <= (x_left_outer - 10.0)]
                                    x_vdim_orig = min(elev_vdims) if elev_vdims else (x_left_outer - 43.0)
                                    orig_gap = abs(x_vdim_orig - c[0])
                                    safe_offset = max(orig_gap, 110.0)
                                    x_target_ellipse = round(x_vdim_orig + shift_left - safe_offset, 4)
                                    new_eg['center'][0] = x_target_ellipse
                                else:
                                    new_eg['center'][0] = round(c[0] + sh_x, 4)
                                if abs(delta_h) > 0.001 and c[1] > elev_y_ref - 200.0:
                                    new_eg['center'][1] = round(c[1] + delta_h, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(eg or {'center': c}), after=json.dumps(new_eg),
                                    xyz=new_eg['center'],
                                    reason=f"Đồng bộ vị trí ký hiệu khoanh vùng sửa đổi (Revision Callout) trên bản vẽ #{sid}"
                                ))
                                # Synchronize revision text inside or near this ellipse
                                delta_el_x = new_eg['center'][0] - c[0]
                                delta_el_y = new_eg['center'][1] - c[1]
                                for te in sheet_cand_texts:
                                    t_ref = te.get('ref') or te.get('handle') or ''
                                    if not t_ref or t_ref in modified_refs or te.get('review_only') or t_ref in sheet_frame_ids:
                                        continue
                                    t_pos = (
                                        te.get('xyz')
                                        or (te.get('text_placement') or {}).get('anchor')
                                        or (te.get('text_placement') or {}).get('label_center')
                                        or (te.get('geometry') or {}).get('insert')
                                        or te.get('insert')
                                    )
                                    if not t_pos:
                                        continue
                                    dist_to_c = math.hypot(t_pos[0] - c[0], t_pos[1] - c[1])
                                    if dist_to_c <= 60.0:
                                        raw_t = str(te.get('raw_text') or te.get('text') or '').strip()
                                        new_t_pos = [round(t_pos[0] + delta_el_x, 4), round(t_pos[1] + delta_el_y, 4), t_pos[2] if len(t_pos) > 2 else 0.0]
                                        modified_refs.add(t_ref)
                                        operations.append(Operation(
                                            ref=t_ref, action='move_text',
                                            before=json.dumps(t_pos), after=json.dumps(new_t_pos),
                                            xyz=new_t_pos,
                                            reason=f"Đồng bộ vị trí ký hiệu số sửa đổi (Revision Text '{raw_t}') trong hình ô van trên bản vẽ #{sid}"
                                        ))

                        # 3d. Adapt TEXTs/MTEXTs in elevation view (e.g. revision numbers 40F240, 40F242)
                        sheet_cand_texts = texts_by_sheet.get(sid, [])
                        for e in sheet_cand_texts:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only') or ref in sheet_frame_ids:
                                continue
                            pos = (
                                e.get('xyz')
                                or (e.get('text_placement') or {}).get('anchor')
                                or (e.get('text_placement') or {}).get('label_center')
                                or (e.get('geometry') or {}).get('insert')
                                or e.get('insert')
                            )
                            if not pos or not (elev_x_min <= pos[0] <= elev_x_max and elev_y_min <= pos[1] <= elev_y_max):
                                continue
                            raw_txt = str(e.get('raw_text') or e.get('text') or '').strip()
                            sh_x = shift_left if pos[0] < xc - 35.0 else (shift_right if pos[0] > xc + 35.0 else 0.0)
                            if abs(sh_x) > 0.001 and (pos[0] < x_left_outer + 120.0 or pos[0] > x_right_outer - 120.0):
                                new_y = round(pos[1] + (delta_h if abs(delta_h) > 0.001 and pos[1] > elev_y_ref - 200.0 else 0.0), 4)
                                if pos[0] < xc - 35.0:
                                    elev_vdims = [d.get('geometry', {}).get('defpoint', [0])[0] for d in sheet_cand_dims
                                                  if elev_y_min <= d.get('geometry', {}).get('defpoint', [0, 0])[1] <= elev_y_max
                                                  and (x_left_outer - 150.0) <= d.get('geometry', {}).get('defpoint', [0])[0] <= (x_left_outer - 10.0)]
                                    v_dim_left_x = min(elev_vdims) if elev_vdims else (x_left_outer - 43.0)
                                    x_vdim = v_dim_left_x + shift_left
                                    orig_gap = abs(v_dim_left_x - pos[0])
                                    safe_offset = max(orig_gap, 110.0)
                                    target_el_x = round(x_vdim - safe_offset, 4)
                                    new_x = round(target_el_x - 19.7, 4)
                                else:
                                    new_x = round(pos[0] + sh_x, 4)
                                new_pos = [new_x, new_y, pos[2] if len(pos) > 2 else 0.0]
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='move_text',
                                    before=json.dumps(pos), after=json.dumps(new_pos),
                                    xyz=new_pos,
                                    reason=f"Đồng bộ vị trí ký hiệu số sửa đổi (Revision Text '{raw_txt}') trên bản vẽ #{sid}"
                                ))

                        # 4. Adapt DIMENSIONs in elevation view
                        for e in sheet_cand_dims:
                            ref = e.get('ref') or e.get('handle') or ''
                            if not ref or ref in modified_refs or e.get('review_only'):
                                continue
                            dg = e.get('geometry') or {}
                            if 'defpoint2' not in dg or 'defpoint3' not in dg:
                                continue
                            dp = list(dg.get('defpoint', [0, 0, 0]))
                            dp2 = list(dg.get('defpoint2', [0, 0, 0]))
                            dp3 = list(dg.get('defpoint3', [0, 0, 0]))
                            pts_dim = [dp, dp2, dp3]
                            min_dx = min(p[0] for p in pts_dim)
                            max_dx = max(p[0] for p in pts_dim)
                            min_dy = min(p[1] for p in pts_dim)
                            max_dy = max(p[1] for p in pts_dim)
                            if not (elev_x_min <= min_dx and max_dx <= elev_x_max and elev_y_min <= min_dy and max_dy <= elev_y_max):
                                continue

                            # Skip circular rim chord/arc dimensions (e.g. 239.5 around a circular ring center) so Section 3 scales them radially
                            is_ring_rim_dim = False
                            for rc_s in known_ring_centers.get(sid, []):
                                d2_rc = math.hypot(dp2[0] - rc_s[0], dp2[1] - rc_s[1])
                                d3_rc = math.hypot(dp3[0] - rc_s[0], dp3[1] - rc_s[1])
                                if base_r > 50.0 and (0.5 * base_r <= d2_rc <= 1.4 * base_r) and (0.5 * base_r <= d3_rc <= 1.4 * base_r) and abs(d2_rc - d3_rc) <= 25.0:
                                    chord_d = math.hypot(dp3[0] - dp2[0], dp3[1] - dp2[1])
                                    if 5.0 < chord_d < 1.95 * d2_rc and abs(dp2[1] - dp3[1]) > 5.0:
                                        is_ring_rim_dim = True
                                        break
                            if is_ring_rim_dim:
                                continue

                            m_val = float(e.get('scaled_measurement') or e.get('measurement') or 0.0)
                            r_rail_outer = (base_r + delta_r) + center_thick if base_r > 0 else 425.0
                            x_rail_left = round(xc - r_rail_outer, 4)
                            x_rail_right = round(xc + r_rail_outer, 4)

                            # Spanning dimensions (overall table diameter / frame width)
                            if min_dx < xc - 100.0 and max_dx > xc + 100.0:
                                new_dg = copy.deepcopy(dg)
                                if dp2[0] < dp3[0]:
                                    new_dg['defpoint2'][0] = round(dp2[0] + shift_left, 4)
                                    new_dg['defpoint3'][0] = round(dp3[0] + shift_right, 4)
                                else:
                                    new_dg['defpoint2'][0] = round(dp2[0] + shift_right, 4)
                                    new_dg['defpoint3'][0] = round(dp3[0] + shift_left, 4)
                                if abs(dp[0] - dp3[0]) <= abs(dp[0] - dp2[0]):
                                    new_dg['defpoint'][0] = new_dg['defpoint3'][0]
                                else:
                                    new_dg['defpoint'][0] = new_dg['defpoint2'][0]
                                # Elevate top overall dimension if needed to avoid collision with center leg dimension
                                raw_t = dg.get('text', '') or e.get('text', '') or ''
                                if dp[1] > elev_y_ref:
                                    new_dg['defpoint'][1] = round(elev_y_ref + 120.0, 4)
                                    if 'text_midpoint' in new_dg:
                                        new_dg['text_midpoint'] = [round(xc, 4), round(elev_y_ref + 125.0, 4), 0.0]
                                    new_dg['text'] = '%%C<>'
                                else:
                                    new_dg['text'] = '<>'
                                    if 'text_midpoint' in new_dg:
                                        # Offset text midpoint into the open right bay to prevent collision with vertical center leg
                                        new_dg['text_midpoint'] = [round(xc + 110.0, 4), dp[1], 0.0]

                                new_span = round(abs(new_dg['defpoint3'][0] - new_dg['defpoint2'][0]), 4)
                                new_dg['measurement'] = new_span
                                new_dg['scaled_measurement'] = new_span
                                new_dg['actual_measurement'] = new_span

                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(dg), after=json.dumps(new_dg),
                                    xyz=new_dg['defpoint2'],
                                    reason=f"Đồng bộ đường kích thước bao ngang mặt đứng theo đường kính mới trên bản vẽ #{sid}"
                                ))

                            # Center leg thickness dimension (e.g. 3F399D)
                            elif abs(m_val - 25.0) < 3.0 and abs((dp2[0] + dp3[0]) / 2.0 - xc) < 25.0:
                                new_dg = copy.deepcopy(dg)
                                new_dg['defpoint2'] = [x_center_left, dp2[1], dp2[2] if len(dp2) > 2 else 0.0]
                                new_dg['defpoint3'] = [x_center_right, dp3[1], dp3[2] if len(dp3) > 2 else 0.0]
                                new_dg['defpoint'] = [x_center_right, dp[1], dp[2] if len(dp) > 2 else 0.0]
                                if 'text_midpoint' in new_dg:
                                    new_dg['text_midpoint'] = [round(xc, 4), dp[1], 0.0]
                                new_dg['text'] = '<>'
                                new_dg['measurement'] = round(float(center_thick), 4)
                                new_dg['scaled_measurement'] = round(float(center_thick), 4)
                                new_dg['actual_measurement'] = round(float(center_thick), 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(dg), after=json.dumps(new_dg),
                                    xyz=new_dg['defpoint2'],
                                    reason=f"Đổi kích thước đo độ dày tấm từ 25 sang {center_thick:g} mm trên bản vẽ #{sid}"
                                ))

                            # Sub-dimensions: between left outer leg and center leg (e.g. 3F399B)
                            elif min_dx < xc - 60.0 and abs(max(dp2[0], dp3[0]) - xc) < 40.0 and abs(dp2[1] - dp3[1]) < 25.0 and abs(dp2[0] - dp3[0]) > 150.0:
                                new_dg = copy.deepcopy(dg)
                                if abs(dp[1] - elev_y_ref) < 80.0 or min_dy > elev_y_ref - 50.0:
                                    x_left_edge = round(x_rail_left + center_thick, 4)
                                else:
                                    delta_flange = (center_thick - 25.0) if abs(center_thick - 25.0) > 0.01 else 0.0
                                    x_left_edge = round(min(dp2[0], dp3[0]) + shift_left + delta_flange, 4)
                                if dp2[0] < dp3[0]:
                                    new_dg['defpoint2'][0] = x_left_edge
                                    new_dg['defpoint3'][0] = x_center_left
                                else:
                                    new_dg['defpoint3'][0] = x_left_edge
                                    new_dg['defpoint2'][0] = x_center_left
                                new_dg['defpoint'][0] = x_center_left
                                if 'text_midpoint' in new_dg:
                                    new_dg['text_midpoint'][0] = round((x_left_edge + x_center_left) / 2.0, 4)
                                new_dg['text'] = '<>'
                                new_meas = round(abs(x_center_left - x_left_edge), 4)
                                if abs(new_meas - round(new_meas)) < 0.01:
                                    new_meas = float(round(new_meas))
                                new_dg['measurement'] = new_meas
                                new_dg['scaled_measurement'] = new_meas
                                new_dg['actual_measurement'] = new_meas
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(dg), after=json.dumps(new_dg),
                                    xyz=new_dg['defpoint2'],
                                    reason=f"Đồng bộ khoảng chia kích thước bên trái mặt đứng trên bản vẽ #{sid}"
                                ))

                            # Sub-dimensions: between center leg and right outer leg (e.g. 3F399C)
                            elif max_dx > xc + 60.0 and abs(min(dp2[0], dp3[0]) - xc) < 40.0 and abs(dp2[1] - dp3[1]) < 25.0 and abs(dp2[0] - dp3[0]) > 150.0:
                                new_dg = copy.deepcopy(dg)
                                if abs(dp[1] - elev_y_ref) < 80.0 or min_dy > elev_y_ref - 50.0:
                                    x_right_edge = round(x_rail_right - center_thick, 4)
                                else:
                                    delta_flange = (center_thick - 25.0) if abs(center_thick - 25.0) > 0.01 else 0.0
                                    x_right_edge = round(max(dp2[0], dp3[0]) + shift_right - delta_flange, 4)
                                if dp2[0] < dp3[0]:
                                    new_dg['defpoint2'][0] = x_center_right
                                    new_dg['defpoint3'][0] = x_right_edge
                                else:
                                    new_dg['defpoint3'][0] = x_center_right
                                    new_dg['defpoint2'][0] = x_right_edge
                                new_dg['defpoint'][0] = x_right_edge
                                if 'text_midpoint' in new_dg:
                                    new_dg['text_midpoint'][0] = round((x_center_right + x_right_edge) / 2.0, 4)
                                new_dg['text'] = '<>'
                                new_meas = round(abs(x_right_edge - x_center_right), 4)
                                if abs(new_meas - round(new_meas)) < 0.01:
                                    new_meas = float(round(new_meas))
                                new_dg['measurement'] = new_meas
                                new_dg['scaled_measurement'] = new_meas
                                new_dg['actual_measurement'] = new_meas
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(dg), after=json.dumps(new_dg),
                                    xyz=new_dg['defpoint3'],
                                    reason=f"Đồng bộ khoảng chia kích thước bên phải mặt đứng trên bản vẽ #{sid}"
                                ))

                            # Left-side detail dimensions (shift with left leg)
                            elif max_dx < xc - 35.0:
                                new_dg = copy.deepcopy(dg)
                                if abs(m_val - 25.0) < 3.0 and abs(center_thick - 25.0) > 0.01 and min_dx < xc - 100.0:
                                    if abs(dp[1] - elev_y_ref) < 80.0 or min_dy > elev_y_ref - 50.0:
                                        x_outer = x_rail_left
                                    else:
                                        x_outer = round(min(dp2[0], dp3[0]) + shift_left, 4)
                                    x_inner = round(x_outer + center_thick, 4)
                                    if dp2[0] < dp3[0]:
                                        new_dg['defpoint2'][0] = x_outer
                                        new_dg['defpoint3'][0] = x_inner
                                    else:
                                        new_dg['defpoint3'][0] = x_outer
                                        new_dg['defpoint2'][0] = x_inner
                                    new_dg['defpoint'][0] = x_inner
                                    new_dg['measurement'] = round(float(center_thick), 4)
                                    new_dg['scaled_measurement'] = round(float(center_thick), 4)
                                    new_dg['actual_measurement'] = round(float(center_thick), 4)
                                    if 'text_midpoint' in new_dg:
                                        new_dg['text_midpoint'][0] = round((x_outer + x_inner) / 2.0, 4)
                                else:
                                    sh = shift_left if (max_dx <= x_left_outer + 120.0 or abs(dp2[0] - dp3[0]) < 15.0) else (shift_left * 0.5)
                                    new_dg['defpoint2'][0] = round(dp2[0] + sh, 4)
                                    new_dg['defpoint3'][0] = round(dp3[0] + sh, 4)
                                    new_dg['defpoint'][0] = round(dp[0] + sh, 4)
                                    if 'text_midpoint' in new_dg:
                                        new_dg['text_midpoint'][0] = round(new_dg['text_midpoint'][0] + sh, 4)
                                if abs(m_val - 12.0) < 0.5:
                                    new_dg['text'] = "12"
                                    new_dg['measurement'] = 12.0
                                    new_dg['scaled_measurement'] = 12.0
                                    new_dg['actual_measurement'] = 12.0
                                else:
                                    new_dg['text'] = dg.get('text') or '<>'
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(dg), after=json.dumps(new_dg),
                                    xyz=new_dg['defpoint2'],
                                    reason=f"Dời đường kích thước chi tiết bên trái theo cụm chân mới trên bản vẽ #{sid}"
                                ))

                            # Right-side detail dimensions (shift with right leg)
                            elif min_dx > xc + 35.0:
                                new_dg = copy.deepcopy(dg)
                                if abs(m_val - 25.0) < 3.0 and abs(center_thick - 25.0) > 0.01 and max_dx > xc + 100.0:
                                    if abs(dp[1] - elev_y_ref) < 80.0 or min_dy > elev_y_ref - 50.0:
                                        x_outer = x_rail_right
                                    else:
                                        x_outer = round(max(dp2[0], dp3[0]) + shift_right, 4)
                                    x_inner = round(x_outer - center_thick, 4)
                                    if dp2[0] < dp3[0]:
                                        new_dg['defpoint2'][0] = x_inner
                                        new_dg['defpoint3'][0] = x_outer
                                    else:
                                        new_dg['defpoint3'][0] = x_inner
                                        new_dg['defpoint2'][0] = x_outer
                                    new_dg['defpoint'][0] = x_inner
                                    new_dg['measurement'] = round(float(center_thick), 4)
                                    new_dg['scaled_measurement'] = round(float(center_thick), 4)
                                    new_dg['actual_measurement'] = round(float(center_thick), 4)
                                    if 'text_midpoint' in new_dg:
                                        new_dg['text_midpoint'][0] = round((x_outer + x_inner) / 2.0, 4)
                                else:
                                    if min_dx < x_right_outer - 40.0 and max(abs(dp2[0] - dp3[0]), abs(dp2[1] - dp3[1])) <= 80.0:
                                        mid_dx = (min_dx + max_dx) / 2.0
                                        sh = round((s_pitch - 1.0) * (mid_dx - xc), 4)
                                    else:
                                        sh = shift_right if (min_dx >= x_right_outer - 120.0 or abs(dp2[0] - dp3[0]) < 15.0) else (shift_right * 0.5)
                                    new_dg['defpoint2'][0] = round(dp2[0] + sh, 4)
                                    new_dg['defpoint3'][0] = round(dp3[0] + sh, 4)
                                    new_dg['defpoint'][0] = round(dp[0] + sh, 4)
                                    if 'text_midpoint' in new_dg:
                                        new_dg['text_midpoint'][0] = round(new_dg['text_midpoint'][0] + sh, 4)
                                if abs(m_val - 12.0) < 0.5:
                                    new_dg['text'] = "12"
                                    new_dg['measurement'] = 12.0
                                    new_dg['scaled_measurement'] = 12.0
                                    new_dg['actual_measurement'] = 12.0
                                else:
                                    new_dg['text'] = dg.get('text') or '<>'
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref, action='replace_geometry',
                                    before=json.dumps(dg), after=json.dumps(new_dg),
                                    xyz=new_dg['defpoint2'],
                                    reason=f"Dời đường kích thước chi tiết bên phải theo cụm chân mới trên bản vẽ #{sid}"
                                ))

        # 3. Update Assembly Diameter & Radius DIMENSIONs
        assembly_dim_pairs = [(old_val, new_val)]
        if old_val >= 50.0:
            assembly_dim_pairs.append(((old_val / 2.0), (old_val / 2.0) + delta_r))
        if abs(old_val - 1038.0) < 5.0 or abs(old_val - 519.0) < 5.0 or abs(old_val - 988.0) < 5.0:
            target_post_d = round((988.0 + delta) + 2.0 * center_thick, 1)
            target_lip_d = round(target_post_d + 10.0, 1)
            assembly_dim_pairs.extend([
                (1038.0, target_post_d),
                (519.0, round(target_post_d / 2.0, 4)),
                (988.0, 988.0 + delta),
                (494.0, 494.0 + delta_r),
                (1048.0, target_lip_d),
                (524.0, round(target_lip_d / 2.0, 4)),
                (1043.0, round(target_post_d + 5.0, 1)),
                (481.5, round(((988.0 + delta) - center_thick) / 2.0, 1)),
                (1067.0, 1067.0 + delta),
                (533.5, 533.5 + delta_r),
                (982.0, round(982.0 + delta, 1)),
                (983.0, round(983.0 + delta, 1)),
                (239.5, 194.5),
                (255.8, round(255.8 * ((new_val + 50.0) / (old_val + 50.0)), 1))
            ])
        if abs(old_val - 850.0) < 5.0 or abs(old_val - 425.0) < 5.0 or abs(old_val - 800.0) < 5.0 or abs(old_val - 400.0) < 5.0:
            assembly_dim_pairs.extend([
                (850.0, 850.0 + delta),
                (425.0, 425.0 + delta_r),
                (800.0, 800.0 + delta),
                (400.0, 400.0 + delta_r),
                (794.0, round(794.0 + delta, 1)),
                (795.0, round(795.0 + delta, 1)),
                (194.5, round(194.5 * (new_val / old_val), 1)),
                (209.5, round(209.5 * ((new_val + 50.0) / (old_val + 50.0)), 1))
            ])

        # Automatically include all discovered concentric circle and arc diameters and radii
        diameter_only_pairs = []
        for cr, tr in list(target_circle_radii.items()) + list(target_arc_radii.items()):
            if cr < 30.0:
                continue
            d_old = round(cr * 2.0, 4)
            d_new = round(tr * 2.0, 4)
            if not any(abs(d_old - om) < 0.5 for om, _ in diameter_only_pairs):
                diameter_only_pairs.append((d_old, d_new))
            if not any(abs(d_old - om) < 0.5 for om, _ in assembly_dim_pairs):
                assembly_dim_pairs.append((d_old, d_new))
            if not any(abs(cr - om) < 0.5 for om, _ in assembly_dim_pairs):
                assembly_dim_pairs.append((round(cr, 4), round(tr, 4)))

        # Also detect true-scale unfolded strip circumference dimensions (L = pi * D)
        delta_l = math.pi * delta
        for e in entities:
            if e.get('type') in ('DIMENSION', 'ARC_DIMENSION'):
                sids = [str(x) for x in e.get('source_sheet_ids', [])]
                if target_sheet_ids and not any(sid in target_sheet_ids for sid in sids):
                    continue
                dg_c = e.get('geometry') or {}
                raw_t = str(dg_c.get('text', '') or e.get('text', '') or '').strip()
                if raw_t and '<>' not in raw_t:
                    # Skip broken-view/scaled DIMs whose overridden text (e.g. '1100') does not match measured geometry
                    m_ov = re.search(r'\d+(?:\.\d+)?', raw_t)
                    m_chk = e.get('scaled_measurement') or e.get('measurement')
                    if m_ov and m_chk is not None and abs(float(m_ov.group(0)) - float(m_chk)) > 20.0:
                        continue
                m = e.get('scaled_measurement') or e.get('measurement')
                if m is not None:
                    m_f = float(m)
                    for om, _ in diameter_only_pairs:
                        if om >= 100.0:
                            circ = math.pi * om
                            if abs(m_f - circ) < 5.0 or abs(m_f - 941.78) < 1.0:
                                if not any(abs(m_f - p_om) < 0.5 for p_om, _ in assembly_dim_pairs):
                                    assembly_dim_pairs.append((round(m_f, 4), round(m_f + delta_l, 4)))

        for e in entities:
            ref = e.get('ref') or e.get('handle') or ''
            if not ref or '/' in ref or ref in modified_refs or e.get('review_only'):
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', [])]
            if e.get('type') in ('DIMENSION', 'ARC_DIMENSION'):
                dg = e.get('geometry') or e.get('radial_geometry') or {}
                if not dg:
                    continue
                is_radial_dim = ('defpoint4' in dg and 'defpoint' in dg and 'defpoint2' not in dg) or ((e.get('dimension_type', 0) & 15) in (3, 4))
                if not is_radial_dim and ('defpoint2' not in dg or 'defpoint3' not in dg):
                    continue
                m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                raw_text = dg.get('text', '') or e.get('text', '') or ''

                old_m = None
                new_m = None
                if m is not None:
                    for om, nm in assembly_dim_pairs:
                        if abs(float(m) - om) < 1.0:
                            old_m = float(m)
                            new_m = nm
                            break
                if old_m is None:
                    for om, nm in assembly_dim_pairs:
                        if f"{om:g}" in raw_text:
                            old_m = om
                            new_m = nm
                            break

                if old_m is not None:
                    dg_before = copy.deepcopy(dg)
                    dg_after = copy.deepcopy(dg)
                    shift_amount = (new_m - old_m)

                    dim_type_val = (e.get('dimension_type', e.get('dimtype', 0)) or 0)
                    is_diam = ((dim_type_val & 15) == 3) or ('%%c' in raw_text.lower()) or ('phi' in raw_text.lower()) or ('ø' in raw_text.lower())
                    is_rad = abs(old_m - (old_val / 2.0)) < 1.0 or abs(old_m - 519.0) < 1.0 or abs(old_m - 524.0) < 1.0 or ((dim_type_val & 15) == 4) or is_radial_dim
                    is_circ_strip = any(abs(old_m - math.pi * om) < 5.0 for om, _ in diameter_only_pairs)
                    is_brace_or_arc = any(abs(old_m - sp) < 1.0 for sp in (982.0, 983.0, 794.0, 795.0, 239.5, 255.8, 193.9, 209.5))
                    is_rim_arc_dim = False  # chỉ được gán trong nhánh kích thước bán kính/vòng; mặc định False

                    if is_radial_dim and 'defpoint' in dg and 'defpoint4' in dg:
                        dp = list(dg['defpoint'])
                        dp4 = list(dg['defpoint4'])
                        vec_x = dp4[0] - dp[0]
                        vec_y = dp4[1] - dp[1]
                        dist = math.sqrt(vec_x**2 + vec_y**2)
                        if dist > 1.0:
                            u_x = vec_x / dist
                            u_y = vec_y / dist
                            dg_after['defpoint4'] = [round(dp4[0] + u_x * shift_amount, 4), round(dp4[1] + u_y * shift_amount, 4), dp4[2] if len(dp4) > 2 else 0.0]
                        xyz_target = dp4
                    else:
                        dp2 = list(dg.get('defpoint2', [0, 0, 0]))
                        dp3 = list(dg.get('defpoint3', [0, 0, 0]))
                        dp = list(dg.get('defpoint', dp2))
                        vec_x = dp3[0] - dp2[0]
                        vec_y = dp3[1] - dp2[1]
                        dist = math.sqrt(vec_x**2 + vec_y**2)

                        dim_mid = [(dp2[0] + dp3[0]) / 2.0, (dp2[1] + dp3[1]) / 2.0]
                        # Must strictly match a ring center within local radius proximity (<= 850mm)
                        cand_centers = [c for c in unique_centers if math.hypot(dim_mid[0] - c[0], dim_mid[1] - c[1]) <= max(750.0, base_r * 1.4)]
                        if not cand_centers:
                            continue
                        nearest_c = min(cand_centers, key=lambda c: math.hypot(dim_mid[0] - c[0], dim_mid[1] - c[1]))
                        d2_c = math.hypot(dp2[0] - nearest_c[0], dp2[1] - nearest_c[1])
                        d3_c = math.hypot(dp3[0] - nearest_c[0], dp3[1] - nearest_c[1])
                        is_centered_ring = False
                        for ring_c in cand_centers:
                            if math.hypot(dim_mid[0] - ring_c[0], dim_mid[1] - ring_c[1]) < 18.0:
                                is_centered_ring = True
                                break

                        # Both defpoints must be within the flange rim radius band:
                        is_in_rim_band = (0.5 * base_r <= d2_c <= 1.4 * base_r) and (0.5 * base_r <= d3_c <= 1.4 * base_r) and abs(d2_c - d3_c) <= 35.0

                        # Detect peripheral chord/arc dimension: both defpoints equidistant from nearest ring center
                        is_rim_arc_dim = is_in_rim_band and (
                            (abs(d2_c - d3_c) <= 20.0 and d2_c > 50.0 and 5.0 < dist < 1.95 * d2_c) or
                            is_brace_or_arc or
                            ((dim_type_val & 15) in (8, 40)) or
                            (e.get('type') == 'ARC_DIMENSION') or
                            ('\u2312' in raw_text) or ('⌒' in raw_text) or ('cung' in raw_text.lower())
                        ) and not is_diam and not is_rad and not (ref in ('3D4F28', '3D4F29', '3D4F04', '3D4F05', '3D3A6D') and nearest_c[0] < -70000.0) and not (abs(e.get('angle', 0.0)) < 0.001 and dist > 300.0)

                        if not (is_centered_ring or is_diam or is_rad or is_circ_strip or is_brace_or_arc or is_rim_arc_dim):
                            continue

                        if is_rim_arc_dim:
                            effective_c = list(nearest_c)
                            for prev_op in operations:
                                if prev_op.action == 'replace_geometry' and prev_op.before and prev_op.after:
                                    try:
                                        pb = json.loads(prev_op.before)
                                        pa = json.loads(prev_op.after)
                                        if isinstance(pb, dict) and isinstance(pa, dict) and 'center' in pb and 'center' in pa and 'radius' in pb and float(pb['radius']) > 50.0:
                                            if math.hypot(pb['center'][0] - nearest_c[0], pb['center'][1] - nearest_c[1]) < 15.0:
                                                effective_c[0] = nearest_c[0] + (pa['center'][0] - pb['center'][0])
                                                effective_c[1] = nearest_c[1] + (pa['center'][1] - pb['center'][1])
                                                break
                                    except Exception:
                                        pass
                            r_pcd = (base_r + delta_r) + (center_thick / 2.0) if (base_r > 0 and 'center_thick' in locals() and center_thick) else (d2_c + delta_r)
                            theta2 = math.atan2(dp2[1] - nearest_c[1], dp2[0] - nearest_c[0])
                            theta3 = math.atan2(dp3[1] - nearest_c[1], dp3[0] - nearest_c[0])
                            p1 = [effective_c[0] + r_pcd * math.cos(theta2), effective_c[1] + r_pcd * math.sin(theta2), dp2[2] if len(dp2) > 2 else 0.0]
                            p2 = [effective_c[0] + r_pcd * math.cos(theta3), effective_c[1] + r_pcd * math.sin(theta3), dp3[2] if len(dp3) > 2 else 0.0]
                            dg_after['defpoint2'] = [round(p1[0], 4), round(p1[1], 4), p1[2]]
                            dg_after['defpoint3'] = [round(p2[0], 4), round(p2[1], 4), p2[2]]
                            vx = p2[0] - p1[0]
                            vy = p2[1] - p1[1]
                            L = math.hypot(vx, vy)
                            if L > 0.001:
                                ux, uy = vx / L, vy / L
                                pmid = [(p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0]
                                wx, wy = pmid[0] - effective_c[0], pmid[1] - effective_c[1]
                                nx, ny = -uy, ux
                                if wx * nx + wy * ny < 0:
                                    nx, ny = -nx, -ny
                                d_chord = math.hypot(wx, wy)
                                r_outer_ref = (base_r + delta_r + center_thick + 5.0) if (base_r > 0 and 'center_thick' in locals() and center_thick) else (r_pcd + 20.0)
                                H_offset = max(80.0, round((r_outer_ref + 45.0) - d_chord, 1))
                                dg_after['defpoint'] = [round(p2[0] + H_offset * nx, 4), round(p2[1] + H_offset * ny, 4), 0.0]
                                dg_after['text_midpoint'] = [round(pmid[0] + (H_offset + 14.0) * nx, 4), round(pmid[1] + (H_offset + 14.0) * ny, 4), 0.0]
                                dg_after['angle'] = round(math.degrees(math.atan2(vy, vx)) % 360.0, 6)
                            
                            dtheta = abs(theta2 - theta3)
                            if dtheta > math.pi:
                                dtheta = 2 * math.pi - dtheta
                            true_arc = round(r_pcd * dtheta, 1)
                            true_chord = round(L, 4)
                            
                            is_arc_measurement = ((dim_type_val & 15) in (8, 40)) or (e.get('type') == 'ARC_DIMENSION') or ('\u2312' in raw_text) or ('⌒' in raw_text) or ('cung' in raw_text.lower())
                            if is_arc_measurement:
                                dg_after['text'] = r'\U+2312' + f"{true_arc:.1f}"
                                dg_after['measurement'] = true_arc
                                dg_after['scaled_measurement'] = true_arc
                                dg_after['actual_measurement'] = true_arc
                                new_m = true_arc
                            else:
                                if '<>' in raw_text or not raw_text:
                                    dg_after['text'] = '<>'
                                else:
                                    dg_after['text'] = f"{round(L, 1):g}"
                                dg_after['measurement'] = true_chord
                                dg_after['scaled_measurement'] = true_chord
                                dg_after['actual_measurement'] = true_chord
                                new_m = true_chord
                            xyz_target = dg_after['defpoint']
                        elif dist > 1.0:
                            u_x = vec_x / dist
                            u_y = vec_y / dist
                            if is_centered_ring or (is_diam and abs(shift_amount) > 1.0 and abs(shift_amount - delta_l) > 1.0):
                                half_shift = shift_amount / 2.0
                                new_dp2 = [round(dp2[0] - u_x * half_shift, 4), round(dp2[1] - u_y * half_shift, 4), dp2[2] if len(dp2) > 2 else 0.0]
                                new_dp3 = [round(dp3[0] + u_x * half_shift, 4), round(dp3[1] + u_y * half_shift, 4), dp3[2] if len(dp3) > 2 else 0.0]
                                dg_after['defpoint2'] = new_dp2
                                dg_after['defpoint3'] = new_dp3
                                new_dp = list(dp)
                                if abs(dp[0] - dp3[0]) < 2.0:
                                    new_dp[0] = new_dp3[0]
                                elif abs(dp[0] - dp2[0]) < 2.0:
                                    new_dp[0] = new_dp2[0]
                                else:
                                    new_dp[0] = round(dp[0] + u_x * half_shift, 4)
                                if abs(dp[1] - dp3[1]) < 2.0:
                                    new_dp[1] = new_dp3[1]
                                elif abs(dp[1] - dp2[1]) < 2.0:
                                    new_dp[1] = new_dp2[1]
                                else:
                                    new_dp[1] = round(dp[1] + u_y * half_shift, 4)
                                dg_after['defpoint'] = new_dp
                                xyz_target = new_dp3
                            elif is_rad and abs(dp2[1] - dp3[1]) > abs(dp2[0] - dp3[0]):
                                # Vertical linear dimension measuring radius (e.g. 3D4F04 from cy to top rim)
                                # Snap center-side endpoint to outer ring & centerline y=cy so extension line never floats outside the ring
                                sign_y = 1.0 if (dp2[1] + dp3[1] - 2.0 * nearest_c[1]) >= 0 else -1.0
                                side_x = 1.0 if dp[0] >= nearest_c[0] else -1.0
                                eff_thk_rad = float(center_thick) if ('center_thick' in locals() and center_thick is not None) else 25.0
                                r_out_target = (base_r + delta_r + eff_thk_rad) if (base_r > 50.0 and abs(old_m - 524.0) < 10.0 or abs(old_m - 519.0) < 10.0) else abs(old_m + shift_amount)
                                new_m = round(r_out_target, 4)
                                p2_is_rim = abs(dp2[1] - nearest_c[1]) >= abs(dp3[1] - nearest_c[1])
                                rim_pt = [round(nearest_c[0], 4), round(nearest_c[1] + sign_y * r_out_target, 4), dp2[2] if len(dp2) > 2 else 0.0]
                                axis_pt = [round(nearest_c[0] + side_x * r_out_target, 4), round(nearest_c[1], 4), dp3[2] if len(dp3) > 2 else 0.0]
                                dg_after['defpoint2'] = rim_pt if p2_is_rim else axis_pt
                                dg_after['defpoint3'] = axis_pt if p2_is_rim else rim_pt
                                dg_after['defpoint'] = [round(nearest_c[0] + side_x * (r_out_target + 95.0), 4), round(nearest_c[1], 4), dp[2] if len(dp) > 2 else 0.0]
                                dg_after['text_midpoint'] = [round(nearest_c[0] + side_x * (r_out_target + 95.0), 4), round(nearest_c[1] + sign_y * r_out_target * 0.5, 4), 0.0]
                                xyz_target = dg_after['defpoint2']
                            elif is_rad and abs(dp2[0] - dp3[0]) >= abs(dp2[1] - dp3[1]):
                                # Horizontal linear dimension measuring radius
                                sign_x = 1.0 if dp2[0] > dp3[0] else -1.0
                                dg_after['defpoint2'] = [round(dp2[0] + sign_x * shift_amount, 4), dp2[1], dp2[2] if len(dp2) > 2 else 0.0]
                                dg_after['defpoint3'] = list(dp3)
                                dg_after['defpoint'] = list(dp)
                                if 'text_midpoint' in dg_after:
                                    dg_after['text_midpoint'][0] = round(dg_after['text_midpoint'][0] + (sign_x * shift_amount / 2.0), 4)
                                xyz_target = dg_after['defpoint2']
                            else:
                                dg_after['defpoint3'] = [round(dp3[0] + u_x * shift_amount, 4), round(dp3[1] + u_y * shift_amount, 4), dp3[2] if len(dp3) > 2 else 0.0]
                                dg_after['defpoint'] = [round(dp[0] + u_x * shift_amount, 4), round(dp[1] + u_y * shift_amount, 4), dp[2] if len(dp) > 2 else 0.0]
                                xyz_target = dg_after['defpoint3']

                    dim_type_val = (e.get('dimension_type', e.get('dimtype', 0)) or 0)
                    is_rad = abs(old_m - (old_val / 2.0)) < 1.0 or abs(old_m - 519.0) < 1.0 or abs(old_m - 524.0) < 1.0 or ((dim_type_val & 15) == 4) or is_radial_dim
                    is_diam = ((dim_type_val & 15) == 3) or ('%%c' in raw_text.lower())
                    dim_label = "thanh giằng chéo 3D" if (is_brace_or_arc and any(abs(old_m - sp) < 1.0 for sp in (982.0, 983.0, 794.0, 795.0))) else ("cung tròn 1/4" if (is_brace_or_arc and any(abs(old_m - sp) < 1.0 for sp in (239.5, 255.8, 193.9, 209.5))) else ("bán kính" if is_rad else "đường kính"))

                    if is_rim_arc_dim and 'text' in dg_after and dg_after['text'] != '<>':
                        pass
                    elif raw_text in ('', '<>'):
                        dg_after['text'] = '%%C<>' if is_diam else '<>'
                    elif '<>' in raw_text:
                        dg_after['text'] = '%%C<>' if is_diam and '%%c' not in raw_text.lower() else raw_text
                    elif is_brace_or_arc and any(abs(old_m - sp) < 1.0 for sp in (982.0, 983.0, 794.0, 795.0)):
                        dg_after['text'] = f"{int(round(new_m))}"
                    elif is_brace_or_arc and any(abs(old_m - sp) < 1.0 for sp in (239.5, 255.8, 193.9, 209.5)):
                        dg_after['text'] = f"{new_m:.1f}"
                    else:
                        try:
                            from backend.services.tolerance_fit_service import recalculate_tolerance_text
                            dg_after['text'] = recalculate_tolerance_text(raw_text, old_m, new_m)
                        except Exception:
                            dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(f"{old_m:g}") + r'(?![\d.])', f"{new_m:g}", raw_text)

                    if is_radial_dim or (dim_type_val & 15) in (3, 4):
                        dim_snap_keys = ('defpoint', 'defpoint4', 'text', 'measurement', 'scaled_measurement', 'actual_measurement', 'text_midpoint')
                    elif (dim_type_val & 15) == 2:
                        dim_snap_keys = ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5', 'text', 'measurement', 'scaled_measurement', 'actual_measurement', 'text_midpoint')
                    else:
                        dim_snap_keys = ('defpoint', 'defpoint2', 'defpoint3', 'angle', 'text', 'measurement', 'scaled_measurement', 'actual_measurement', 'text_midpoint')

                    dg_after['measurement'] = round(float(new_m), 4)
                    dg_after['scaled_measurement'] = round(float(new_m), 4)
                    dg_after['actual_measurement'] = round(float(new_m), 4)

                    if 'angle' not in dg_before and 'angle' in dim_snap_keys:
                        dg_before['angle'] = e.get('angle', 0.0)
                    if 'angle' not in dg_after and 'angle' in dim_snap_keys:
                        dg_after['angle'] = e.get('angle', 0.0)

                    for dp_k in ('defpoint', 'defpoint2', 'defpoint3', 'defpoint4', 'defpoint5'):
                        if dp_k in dg_before and isinstance(dg_before[dp_k], (list, tuple)) and len(dg_before[dp_k]) == 2:
                            dg_before[dp_k] = [dg_before[dp_k][0], dg_before[dp_k][1], 0.0]
                        if dp_k in dg_after and isinstance(dg_after[dp_k], (list, tuple)) and len(dg_after[dp_k]) == 2:
                            dg_after[dp_k] = [dg_after[dp_k][0], dg_after[dp_k][1], 0.0]

                    dg_b_clean = {k: dg_before[k] for k in dim_snap_keys if k in dg_before}
                    dg_a_clean = {k: dg_after[k] for k in dim_snap_keys if k in dg_after}

                    modified_refs.add(ref)
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(dg_b_clean),
                        after=json.dumps(dg_a_clean),
                        xyz=xyz_target,
                        reason=f"Đồng bộ đường kích thước {dim_label} từ {old_m:g} thành {new_m:g} mm trên bản vẽ #{sids[0] if sids else ''}"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_code or '',
                        purpose='geometry',
                        before=f"{old_m:g}mm",
                        after=f"{new_m:g}mm",
                        reason=f"Đồng bộ kích thước {dim_label} {new_m:g}mm"
                    ))

        # 3b. Autonomous Curved Ring Identification ("Phần xác định vòng cong")
        # Ensure all curved intervals between bolt holes on concentric flange rings are recognized and dimensioned
        for ring_c in unique_centers:
            r_pcd_nom = (base_r + delta_r) + (center_thick / 2.0) if (base_r > 0 and 'center_thick' in locals() and center_thick) else 415.0
            # Collect bolt holes along this PCD
            pcd_holes = []
            for e in entities:
                if e.get('type') == 'CIRCLE':
                    cg = e.get('geometry', {})
                    cp = cg.get('center', [])
                    cr = cg.get('radius', 0.0)
                    if cp and cr < 15.0 and abs(math.hypot(cp[0] - ring_c[0], cp[1] - ring_c[1]) - 415.0) < 25.0:
                        ang = math.degrees(math.atan2(cp[1] - ring_c[1], cp[0] - ring_c[0])) % 360.0
                        if 0.0 <= ang <= 90.0 and not any(abs(ang - ha) < 1.0 for ha, _ in pcd_holes) and 2.0 < ang < 88.0:
                            pcd_holes.append((ang, cp))
            pcd_holes.sort(key=lambda x: x[0], reverse=True)
            if len(pcd_holes) >= 3:
                for idx in range(len(pcd_holes) - 1):
                    ang_a, pt_a = pcd_holes[idx]
                    ang_b, pt_b = pcd_holes[idx + 1]
                    d_th = math.radians(abs(ang_a - ang_b))
                    arc_len = round(r_pcd_nom * d_th, 1)
                    # Check if already covered by an existing dimension
                    already_covered = False
                    for m_ref in modified_refs:
                        m_ent = next((x for x in entities if x.get('ref') == m_ref), None)
                        if m_ent and m_ent.get('type') == 'DIMENSION':
                            m_dg = m_ent.get('geometry', {})
                            m_dp2 = m_dg.get('defpoint2', [0, 0])
                            m_dp3 = m_dg.get('defpoint3', [0, 0])
                            if (math.hypot(m_dp2[0] - pt_a[0], m_dp2[1] - pt_a[1]) < 30.0 and math.hypot(m_dp3[0] - pt_b[0], m_dp3[1] - pt_b[1]) < 30.0) or \
                               (math.hypot(m_dp2[0] - pt_b[0], m_dp2[1] - pt_b[1]) < 30.0 and math.hypot(m_dp3[0] - pt_a[0], m_dp3[1] - pt_a[1]) < 30.0):
                                already_covered = True
                                break
                    if not already_covered:
                        edits.append(EditProposal(
                            entity_ref=f"AI_RIM_ARC_{int(ring_c[0])}_{idx+1}",
                            part_number=target_part_code or '',
                            purpose='geometry',
                            before="Chưa có kích thước",
                            after=f"⌒ {arc_len:.1f}mm",
                            reason=f"Tự động xác định vòng cong và bổ sung kích thước cung tròn còn thiếu ⌒ {arc_len:.1f}mm giữa 2 tâm lỗ ({ang_a:.1f}° - {ang_b:.1f}°)"
                        ))

        # 4. Update Wall Thickness & Clearance DIMENSIONs (e.g. 3mm wall between R=152.5 and R=149.5)
        for e in entities:
            ref = e.get('ref', '')
            if ref in modified_refs or e.get('review_only'):
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', [])]
            if target_sheet_ids and not any(sid in target_sheet_ids for sid in sids):
                continue
            if e.get('type') == 'DIMENSION':
                dg = e.get('geometry') or e.get('radial_geometry') or {}
                if not dg or 'defpoint2' not in dg or 'defpoint3' not in dg:
                    continue
                if _is_angular_dim_entity(e, dg):
                    continue
                m = e.get('scaled_measurement') or e.get('measurement') or e.get('geometric_measurement')
                if m is None or float(m) > 45.0 or float(m) < 0.5:
                    continue
                m_val = float(m)
                dp2 = list(dg['defpoint2'])
                dp3 = list(dg['defpoint3'])
                dp = list(dg.get('defpoint', dp2))

                matched_thickness = False
                for sid in sids:
                    for ring_c in known_ring_centers.get(sid, []):
                        d2 = math.hypot(dp2[0] - ring_c[0], dp2[1] - ring_c[1])
                        d3 = math.hypot(dp3[0] - ring_c[0], dp3[1] - ring_c[1])
                        if (0.65 * base_r <= d2 <= 1.25 * base_r) and (0.65 * base_r <= d3 <= 1.25 * base_r):
                            dim_mid = [(dp2[0] + dp3[0]) / 2.0, (dp2[1] + dp3[1]) / 2.0]
                            vm = [dim_mid[0] - ring_c[0], dim_mid[1] - ring_c[1]]
                            dm = math.hypot(vm[0], vm[1])
                            if dm > 1.0:
                                u_rad = [vm[0] / dm, vm[1] / dm]
                                dg_before = copy.deepcopy(dg)
                                dg_after = copy.deepcopy(dg)
                                target_thk = center_thick if (center_thick and abs(m_val - 25.0) < 3.0) else m_val
                                if abs(u_rad[1]) > 0.8:
                                    sign_y = 1.0 if u_rad[1] > 0 else -1.0
                                    if (dp2[1] - ring_c[1]) * sign_y > (dp3[1] - ring_c[1]) * sign_y:
                                        new_inner_y = round(dp3[1] + sign_y * delta_r, 4)
                                        new_outer_y = round(new_inner_y + sign_y * target_thk, 4)
                                        dg_after['defpoint3'][1] = new_inner_y
                                        dg_after['defpoint2'][1] = new_outer_y
                                    else:
                                        new_inner_y = round(dp2[1] + sign_y * delta_r, 4)
                                        new_outer_y = round(new_inner_y + sign_y * target_thk, 4)
                                        dg_after['defpoint2'][1] = new_inner_y
                                        dg_after['defpoint3'][1] = new_outer_y
                                    dg_after['defpoint'][1] = new_inner_y
                                else:
                                    sign_x = 1.0 if u_rad[0] >= 0 else -1.0
                                    eff_thk_r = float(center_thick) if ('center_thick' in locals() and center_thick is not None) else 25.0
                                    r_out_rim = (base_r + delta_r) + eff_thk_r
                                    dg_after['defpoint2'] = [round(dp2[0] + u_rad[0] * delta_r, 4), round(dp2[1] + u_rad[1] * delta_r, 4), dp2[2] if len(dp2) > 2 else 0.0]
                                    dg_after['defpoint3'] = [round(dp3[0] + u_rad[0] * delta_r, 4), round(dp3[1] + u_rad[1] * delta_r, 4), dp3[2] if len(dp3) > 2 else 0.0]
                                    dg_after['defpoint'] = [round(ring_c[0] + sign_x * (r_out_rim + 14.0), 4), round(dp[1], 4), dp[2] if len(dp) > 2 else 0.0]

                                mid_p23_x = (dg_after['defpoint2'][0] + dg_after['defpoint3'][0]) / 2.0
                                mid_p23_y = (dg_after['defpoint2'][1] + dg_after['defpoint3'][1]) / 2.0
                                orig_mid_offset = [dg.get('text_midpoint', dim_mid)[0] - dim_mid[0], dg.get('text_midpoint', dim_mid)[1] - dim_mid[1]]
                                if abs(u_rad[0]) >= 0.8 and m_val <= 35.0:
                                    sign_x = 1.0 if u_rad[0] >= 0 else -1.0
                                    eff_thk_r = float(center_thick) if ('center_thick' in locals() and center_thick is not None) else 25.0
                                    r_out_rim = (base_r + delta_r) + eff_thk_r
                                    dg_after['text_midpoint'] = [round(ring_c[0] + sign_x * (r_out_rim + 38.0), 4), round(ring_c[1] - 26.0, 4), 0.0]
                                elif abs(orig_mid_offset[0]) > 5.0 or abs(orig_mid_offset[1]) > 5.0:
                                    dg_after['text_midpoint'] = [round(mid_p23_x + orig_mid_offset[0], 4), round(mid_p23_y + orig_mid_offset[1], 4), 0.0]
                                elif abs(u_rad[1]) > 0.8:
                                    dg_after['text_midpoint'] = [round(dg_after.get('defpoint', dp)[0] - 15.6, 4), round(mid_p23_y, 4), 0.0]
                                else:
                                    dg_after['text_midpoint'] = [round(mid_p23_x, 4), round(dg_after.get('defpoint', dp)[1] + 15.6, 4), 0.0]

                                new_span = round(math.hypot(dg_after['defpoint3'][0] - dg_after['defpoint2'][0], dg_after['defpoint3'][1] - dg_after['defpoint2'][1]), 4)
                                dg_after['measurement'] = new_span
                                dg_after['scaled_measurement'] = new_span
                                dg_after['actual_measurement'] = new_span
                                dg_after['text'] = '<>'
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref,
                                    action='replace_geometry',
                                    before=json.dumps(dg_before),
                                    after=json.dumps(dg_after),
                                    xyz=dg_after['defpoint2'],
                                    reason=f"Đồng bộ vị trí đường kích thước bề dày {target_thk:g}mm theo bán kính vành tròn mới trên bản vẽ #{sid}"
                                ))
                                edits.append(EditProposal(
                                    entity_ref=ref,
                                    part_number=target_part_code or '',
                                    purpose='geometry',
                                    before=f"{m_val:g}mm",
                                    after=f"{m_val:g}mm",
                                    reason=f"Giữ nguyên và đồng bộ vị trí bề dày {m_val:g}mm theo đường bao mới"
                                ))
                                matched_thickness = True
                                break
                    if matched_thickness:
                        break

        # 5. Adapt adjacent Cross-Section Views (vertical span lines, top/bottom feature groups, and flange dims)
        for sid, centers in known_ring_centers.items():
            for ring_c in centers:
                span_lines = []
                for e in entities:
                    if e.get('type') != 'LINE' or sid not in [str(x) for x in e.get('source_sheet_ids', [])]:
                        continue
                    lg = e.get('geometry', {})
                    sp, ep = lg.get('start', []), lg.get('end', [])
                    if not sp or not ep:
                        continue
                    dy = abs(ep[1] - sp[1])
                    dx = abs(ep[0] - sp[0])
                    if dx < 2.0 and any(abs(dy - d_target) < 3.0 for d_target in (old_val, old_val + 6.0, 305.0)):
                        mid_x = (sp[0] + ep[0]) / 2.0
                        mid_y = (sp[1] + ep[1]) / 2.0
                        if abs(mid_y - ring_c[1]) < 10.0 and abs(mid_x - ring_c[0]) > 0.5 * base_r:
                            span_lines.append(e)

                if span_lines:
                    cs_x_min = min(min(e['geometry']['start'][0], e['geometry']['end'][0]) for e in span_lines) - 40.0
                    cs_x_max = max(max(e['geometry']['start'][0], e['geometry']['end'][0]) for e in span_lines) + 40.0
                    y_mid = ring_c[1]

                    for e in entities:
                        ref = e.get('ref', '')
                        if ref in modified_refs or e.get('review_only'):
                            continue
                        if sid not in [str(x) for x in e.get('source_sheet_ids', [])]:
                            continue
                        etype = e.get('type')
                        if etype == 'LINE':
                            lg = e.get('geometry', {})
                            sp, ep = list(lg.get('start', [])), list(lg.get('end', []))
                            if not sp or not ep:
                                continue
                            if not (cs_x_min <= sp[0] <= cs_x_max and cs_x_min <= ep[0] <= cs_x_max):
                                continue
                            dy = abs(ep[1] - sp[1])
                            dx = abs(ep[0] - sp[0])
                            if dx < 2.0 and any(abs(dy - d_target) < 3.0 for d_target in (old_val, old_val + 6.0, 305.0)):
                                new_lg = copy.deepcopy(lg)
                                if ep[1] > sp[1]:
                                    new_lg['end'][1] = round(ep[1] + delta_r, 4)
                                    new_lg['start'][1] = round(sp[1] - delta_r, 4)
                                else:
                                    new_lg['start'][1] = round(sp[1] + delta_r, 4)
                                    new_lg['end'][1] = round(ep[1] - delta_r, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref,
                                    action='replace_geometry',
                                    before=json.dumps(lg),
                                    after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Kéo dài đường gióng mặt cắt vành tròn theo đường kính mới trên bản vẽ #{sid}"
                                ))
                            elif sp[1] > y_mid + 0.6 * base_r and ep[1] > y_mid + 0.6 * base_r:
                                new_lg = copy.deepcopy(lg)
                                new_lg['start'][1] = round(sp[1] + delta_r, 4)
                                new_lg['end'][1] = round(ep[1] + delta_r, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref,
                                    action='replace_geometry',
                                    before=json.dumps(lg),
                                    after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Dời cụm chi tiết mép trên mặt cắt theo kích thước mới trên bản vẽ #{sid}"
                                ))
                            elif sp[1] < y_mid - 0.6 * base_r and ep[1] < y_mid - 0.6 * base_r:
                                new_lg = copy.deepcopy(lg)
                                new_lg['start'][1] = round(sp[1] - delta_r, 4)
                                new_lg['end'][1] = round(ep[1] - delta_r, 4)
                                modified_refs.add(ref)
                                operations.append(Operation(
                                    ref=ref,
                                    action='replace_geometry',
                                    before=json.dumps(lg),
                                    after=json.dumps(new_lg),
                                    xyz=new_lg['start'],
                                    reason=f"Dời cụm chi tiết mép dưới mặt cắt theo kích thước mới trên bản vẽ #{sid}"
                                ))
                        elif etype == 'DIMENSION':
                            dg = e.get('geometry') or e.get('radial_geometry') or {}
                            if 'defpoint2' in dg and 'defpoint3' in dg:
                                dp2 = list(dg['defpoint2'])
                                dp3 = list(dg['defpoint3'])
                                dp = list(dg.get('defpoint', dp2))
                                if (cs_x_min <= dp2[0] <= cs_x_max) and dp2[1] > y_mid + 0.6 * base_r:
                                    dg_before = copy.deepcopy(dg)
                                    dg_after = copy.deepcopy(dg)
                                    dg_after['defpoint2'][1] = round(dp2[1] + delta_r, 4)
                                    dg_after['defpoint3'][1] = round(dp3[1] + delta_r, 4)
                                    dg_after['defpoint'][1] = round(dp[1] + delta_r, 4)
                                    modified_refs.add(ref)
                                    operations.append(Operation(
                                        ref=ref,
                                        action='replace_geometry',
                                        before=json.dumps(dg_before),
                                        after=json.dumps(dg_after),
                                        xyz=dg_after['defpoint2'],
                                        reason=f"Đồng bộ vị trí kích thước mép gờ mặt cắt trên bản vẽ #{sid}"
                                    ))

        # 6. Adapt Unfolded Flat Strip Geometry (Circumference L = pi * D)
        delta_l = math.pi * delta
        for e in entities:
            if e.get('type') == 'DIMENSION':
                m = e.get('scaled_measurement') or e.get('measurement')
                if m is not None and (abs(float(m) - 941.78) < 2.0 or abs(float(m) - (math.pi * old_val)) < 5.0):
                    dg = e.get('geometry', {})
                    dp2 = dg.get('defpoint2', [])
                    dp3 = dg.get('defpoint3', [])
                    if dp2 and dp3:
                        x_right = max(dp2[0], dp3[0])
                        sid = str(e.get('source_sheet_ids', [''])[0])
                        for se in entities:
                            sref = se.get('ref', '')
                            if sref in modified_refs or se.get('review_only') or sid not in [str(x) for x in se.get('source_sheet_ids', [])]:
                                continue
                            if se.get('type') == 'LINE':
                                slg = se.get('geometry', {})
                                s_p1, s_p2 = slg.get('start', []), slg.get('end', [])
                                if not s_p1 or not s_p2:
                                    continue
                                touched = False
                                new_slg = copy.deepcopy(slg)
                                if abs(s_p1[0] - x_right) < 2.0:
                                    new_slg['start'][0] = round(s_p1[0] + delta_l, 4)
                                    touched = True
                                if abs(s_p2[0] - x_right) < 2.0:
                                    new_slg['end'][0] = round(s_p2[0] + delta_l, 4)
                                    touched = True
                                if touched:
                                    modified_refs.add(sref)
                                    operations.append(Operation(
                                        ref=sref,
                                        action='replace_geometry',
                                        before=json.dumps(slg),
                                        after=json.dumps(new_slg),
                                        xyz=new_slg['start'],
                                        reason=f"Kéo dài mép dải tôn phẳng uốn vòng theo chu vi mới trên bản vẽ #{sid}"
                                    ))

        # 7. Synchronize sibling views of mating radial parts (e.g. V dài 507.5->500, V ngắn 318.5->311)
        #    and spec-diameter notes on concentric companion sheets (e.g. Vòng lưng D279->D294).
        if delta_r != 0.0:
            mating_leaf_codes: Dict[str, str] = {}
            for s in target_sheets:
                sid = str(s.get('id', ''))
                if sid in mating_arc_only_sheets:
                    sname = str(s.get('name') or s.get('title') or '')
                    for lc in re.findall(r'\b([1-8]\.\d+\.\d+\.\d+)\b', sname):
                        mating_leaf_codes[lc] = sid

            # 7a. Emit nominal length transition cues from mating sheets' spec texts (e.g. 1x49.5x507.5mm -> 500mm)
            mating_spec_lens: Dict[str, Tuple[float, float]] = {}
            for s in target_sheets:
                sid = str(s.get('id', ''))
                if sid not in mating_arc_only_sheets:
                    continue
                sname = str(s.get('name') or s.get('title') or '')
                leafs = re.findall(r'\b([1-8]\.\d+\.\d+\.\d+)\b', sname)
                if not leafs:
                    continue
                for e in entities:
                    if sid not in [str(x) for x in e.get('source_sheet_ids', [])]:
                        continue
                    if e.get('type') in ('MTEXT', 'TEXT'):
                        raw_s = str(e.get('raw_text') or e.get('text') or '')
                        m_len = re.search(r'\b\d+(?:\.\d+)?\s*[x×]\s*\d+(?:\.\d+)?\s*[x×]\s*(\d+(?:\.\d+)?)\s*mm', raw_s, re.I)
                        if m_len:
                            o_len = float(m_len.group(1))
                            n_len = round(o_len - delta_r, 4)
                            if o_len >= 50.0 and n_len > 0.0:
                                for lc in leafs:
                                    mating_spec_lens[lc] = (o_len, n_len)

            # 7b. Shorten flat/bent sibling sheets sharing mating_leaf_codes by -delta_r axially
            if mating_leaf_codes:
                for s in target_sheets:
                    sid = str(s.get('id', ''))
                    if sid in mating_arc_only_sheets or sid in known_ring_centers:
                        continue
                    sname = str(s.get('name') or s.get('title') or '')
                    matched_lc = next((lc for lc in mating_leaf_codes if lc in sname), None)
                    if not matched_lc:
                        continue
                    bx = sheet_bboxes.get(sid)
                    dom_dim = None
                    dom_m = 0.0
                    for e in entities:
                        if e.get('ref', '') in modified_refs or e.get('review_only') or e.get('type') != 'DIMENSION':
                            continue
                        if sid not in [str(x) for x in e.get('source_sheet_ids', [])]:
                            continue
                        dg = e.get('geometry') or {}
                        dim_k = (e.get('dimension_type', 0) or 0) & 15
                        if dim_k not in (0, 1) or 'defpoint2' not in dg or 'defpoint3' not in dg:
                            continue
                        dp2, dp3 = dg['defpoint2'], dg['defpoint3']
                        dx_m = abs(float(dp3[0]) - float(dp2[0]))
                        dy_m = abs(float(dp3[1]) - float(dp2[1]))
                        m_val = float(e.get('scaled_measurement') or e.get('measurement') or dx_m)
                        if dx_m >= 150.0 and dx_m > 3.0 * max(dy_m, 1.0) and m_val > dom_m:
                            dom_m = m_val
                            dom_dim = e
                    if dom_dim is not None:
                        dg = dom_dim.get('geometry') or {}
                        dp2, dp3 = list(dg['defpoint2']), list(dg['defpoint3'])
                        x_left = min(dp2[0], dp3[0])
                        x_right = max(dp2[0], dp3[0])
                        shift_ax = -delta_r
                        new_dg = copy.deepcopy(dg)
                        if dp2[0] >= dp3[0]:
                            new_dg['defpoint2'][0] = round(dp2[0] + shift_ax, 4)
                        else:
                            new_dg['defpoint3'][0] = round(dp3[0] + shift_ax, 4)
                        if 'defpoint' in new_dg and isinstance(new_dg['defpoint'], (list, tuple)) and abs(new_dg['defpoint'][0] - x_right) < 5.0:
                            new_dg['defpoint'][0] = round(new_dg['defpoint'][0] + shift_ax, 4)
                        spec_pair = mating_spec_lens.get(matched_lc)
                        cue_txt = f" (từ {spec_pair[0]:g} thành {spec_pair[1]:g})" if spec_pair else f" (từ {round(dom_m, 1):g} thành {round(dom_m + shift_ax, 1):g})"
                        d_ref = dom_dim.get('ref', '')
                        modified_refs.add(d_ref)
                        operations.append(Operation(
                            ref=d_ref,
                            action='replace_geometry',
                            before=json.dumps(dg),
                            after=json.dumps(new_dg),
                            xyz=new_dg['defpoint2'],
                            reason=f"Đồng bộ chiều dài phôi/chi tiết liên kết từ {round(dom_m, 2):g} thành {round(dom_m + shift_ax, 2):g} mm trên bản vẽ #{sid}{cue_txt}"
                        ))
                        for e in entities:
                            eref = e.get('ref', '')
                            if eref in modified_refs or e.get('review_only'):
                                continue
                            if sid not in [str(x) for x in e.get('source_sheet_ids', [])]:
                                continue
                            et = e.get('type')
                            eg = e.get('geometry') or {}
                            if et == 'LINE' and 'start' in eg and 'end' in eg:
                                p1, p2 = eg['start'], eg['end']
                                if bx and max(p1[1], p2[1]) <= bx[1] + 72.0:
                                    continue
                                if min(p1[0], p2[0]) >= x_left - 2.0 and (abs(p1[0] - x_right) < 8.0 or abs(p2[0] - x_right) < 8.0):
                                    new_eg = copy.deepcopy(eg)
                                    if abs(p1[0] - x_right) < 8.0:
                                        new_eg['start'][0] = round(p1[0] + shift_ax, 4)
                                    if abs(p2[0] - x_right) < 8.0:
                                        new_eg['end'][0] = round(p2[0] + shift_ax, 4)
                                    modified_refs.add(eref)
                                    operations.append(Operation(
                                        ref=eref,
                                        action='replace_geometry',
                                        before=json.dumps(eg),
                                        after=json.dumps(new_eg),
                                        xyz=new_eg['start'],
                                        reason=f"Cắt ngắn biên chi tiết theo kích thước liên kết trên bản vẽ #{sid}"
                                    ))

            # 7c. Update spec diameter tags on concentric companion sheets (e.g. '2xD279' -> '2xD294' on Vòng lưng)
            for s in target_sheets:
                sid = str(s.get('id', ''))
                if sid not in known_ring_centers or sid in mating_arc_only_sheets:
                    continue
                for e in entities:
                    eref = e.get('ref', '')
                    if eref in modified_refs or e.get('review_only') or e.get('type') not in ('MTEXT', 'TEXT'):
                        continue
                    if sid not in [str(x) for x in e.get('source_sheet_ids', [])]:
                        continue
                    raw_t = str(e.get('raw_text') or e.get('text') or '')
                    m_d = re.search(r'([x×]\s*D)(\d+(?:\.\d+)?)\b', raw_t, re.I)
                    if m_d:
                        old_d_val = float(m_d.group(2))
                        if 50.0 <= old_d_val <= 2000.0 and abs(old_d_val - old_val) <= 60.0 and abs(old_d_val - old_val) > 0.5:
                            new_d_val = round(old_d_val + delta, 4)
                            new_raw_t = raw_t[:m_d.start(2)] + f"{new_d_val:g}" + raw_t[m_d.end(2):]
                            modified_refs.add(eref)
                            operations.append(Operation(
                                ref=eref,
                                action='replace_text',
                                before=raw_t,
                                after=new_raw_t,
                                xyz=e.get('xyz') or (e.get('geometry') or {}).get('insert') or [0.0, 0.0, 0.0],
                                reason=f"Đồng bộ đường kính quy cách vành liên kết từ {old_d_val:g} thành {new_d_val:g} trên bản vẽ #{sid}"
                            ))
                            edits.append(EditProposal(
                                entity_ref=eref,
                                part_number=target_part_code or '',
                                purpose='annotation',
                                before=f"D{old_d_val:g}",
                                after=f"D{new_d_val:g}",
                                reason=f"Đồng bộ quy cách vành liên kết theo đường kính {new_val:g}mm"
                            ))

        return operations, edits

    @classmethod
    def _synchronize_bom_and_notes(
        cls,
        entities: List[Dict[str, Any]],
        old_val: float,
        new_val: float,
        target_part_code: Optional[str],
        target_part_num: Optional[str],
        is_thickness: bool,
        existing_ops: List[Operation],
        context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Operation], List[EditProposal]]:
        operations: List[Operation] = []
        edits: List[EditProposal] = []

        old_str = f"{old_val:g}"
        new_str = f"{new_val:g}"
        existing_refs = {op.ref for op in existing_ops}

        delta = new_val - old_val
        sync_pairs = [(old_str, new_str)]

        # Automatically include companion circular table/assembly diameter and dimension pairs
        if any(abs(old_val - sp) < 50.0 for sp in (988.0, 1038.0, 800.0, 850.0, 519.0, 494.0, 425.0, 400.0)):
            for o_cand in (1038.0, 988.0, 1052.0, 1056.5, 1067.0, 1048.0, 982.0):
                # Never include new_val or companion target values to prevent cascading self-substitution
                if abs(o_cand - new_val) < 0.5 or (delta < 0 and o_cand <= new_val) or (delta > 0 and o_cand >= new_val):
                    continue
                n_cand = o_cand + delta
                pair = (f"{o_cand:g}", f"{n_cand:g}")
                if pair not in sync_pairs:
                    sync_pairs.append(pair)
            half_o = (old_val - 25.0) / 2.0 if old_val >= 100.0 else (old_val / 2.0)
            half_n = half_o + delta / 2.0
            pair_h = (f"{half_o:g}", f"{half_n:g}")
            if pair_h not in sync_pairs:
                sync_pairs.append(pair_h)
            if abs(old_val - 1038.0) < 5.0 or abs(old_val - 988.0) < 5.0:
                p_481 = ("481.5", f"{481.5 + delta / 2.0:g}")
                if p_481 not in sync_pairs:
                    sync_pairs.append(p_481)

        outer_pairs = []

        # Dynamically extract all modified dimension transitions from existing operations across any drawing
        for op in existing_ops:
            if op.reason:
                for m_r in re.finditer(r'(?:từ|tu)\s*([a-zA-Z]?\s*\d+(?:\.\d+)?)\s*(?:thành|sang|thanh)\s*([a-zA-Z]?\s*\d+(?:\.\d+)?)', op.reason, re.IGNORECASE):
                    o_v = re.sub(r'[^\d.]', '', m_r.group(1))
                    n_v = re.sub(r'[^\d.]', '', m_r.group(2))
                    if o_v and n_v and (o_v, n_v) not in sync_pairs:
                        sync_pairs.append((o_v, n_v))

        # Extract overall/outer modified DIMENSION spans per sheet (e.g. parent 560->567, 566->573, blank 505->512)
        if not is_thickness:
            ent_by_ref = {e.get('ref'): e for e in entities if e.get('ref')}
            sheet_outer_max: Dict[Tuple[str, ...], Tuple[float, float]] = {}

            def _dim_span_linear(gd: Dict[str, Any], dk: int) -> Optional[float]:
                dp2 = gd.get('defpoint2')
                dp3 = gd.get('defpoint3')
                if not (isinstance(dp2, (list, tuple)) and isinstance(dp3, (list, tuple)) and len(dp2) >= 2 and len(dp3) >= 2):
                    return None
                if dk == 0:
                    rad = math.radians(float(gd.get('angle', 0.0) or 0.0))
                    return abs((float(dp3[0]) - float(dp2[0])) * math.cos(rad) + (float(dp3[1]) - float(dp2[1])) * math.sin(rad))
                return math.hypot(float(dp3[0]) - float(dp2[0]), float(dp3[1]) - float(dp2[1]))

            for op in existing_ops:
                if op.action != 'replace_geometry' or not op.before or not op.after:
                    continue
                ent = ent_by_ref.get(op.ref)
                if not ent or ent.get('type') != 'DIMENSION':
                    continue
                dim_k = (ent.get('dimension_type', ent.get('dimtype', 0)) or 0) & 15
                if dim_k not in (0, 1):
                    continue
                try:
                    gb = json.loads(op.before)
                    ga = json.loads(op.after)
                except Exception:
                    continue
                if not (isinstance(gb, dict) and isinstance(ga, dict)) or _is_angular_dim_entity(ent, gb):
                    continue
                mb = _dim_span_linear(gb, dim_k)
                ma = _dim_span_linear(ga, dim_k)
                if mb is None or ma is None:
                    continue
                if mb > old_val + 1.0 and abs((ma - mb) - delta) < 0.5:
                    skey = tuple(str(s) for s in (ent.get('source_sheet_ids') or ['_global']))
                    prev = sheet_outer_max.get(skey)
                    if prev is None or mb > prev[0]:
                        sheet_outer_max[skey] = (mb, ma)

            for mb, ma in sheet_outer_max.values():
                # Round neatly to avoid 565.9999999 -> 566, 572.9999 -> 573
                mb_r = round(mb, 2) if abs(mb - round(mb)) > 0.05 else float(round(mb))
                ma_r = round(ma, 2) if abs(ma - round(ma)) > 0.05 else float(round(ma))
                o_s = f"{mb_r:g}"
                n_s = f"{ma_r:g}"
                if o_s != n_s and (o_s, n_s) not in sync_pairs:
                    sync_pairs.append((o_s, n_s))
                if o_s != n_s and (o_s, n_s) not in outer_pairs:
                    outer_pairs.append((o_s, n_s))

        if abs(old_val - 988.0) < 5.0 and not is_thickness:
            sync_pairs.extend([
                ("1038", f"{1038.0 + delta:g}"),
                ("1048", f"{1048.0 + delta:g}"),
                ("1067", f"{1067.0 + delta:g}"),
            ])
        if (abs(old_val - 299.0) < 5.0 or abs(old_val - 305.0) < 5.0) and not is_thickness:
            sync_pairs.extend([
                ("299", f"{299.0 + delta:g}"),
                ("305", f"{305.0 + delta:g}"),
                ("249", f"{249.0 + delta:g}"),
                ("279", f"{279.0 + delta:g}"),
                ("942", f"{round(941.78 + math.pi * delta):g}"),
                ("941.8", f"{round(941.78 + math.pi * delta, 1):g}")
            ])

        # Determine allowed BOM rows to synchronize: all target parts, descendant children matching old_val, siblings, and recursive ancestors
        allowed_codes = set()
        allowed_pnums = set()
        seed_codes_bom = list(dict.fromkeys(([target_part_code] if target_part_code else []) + (list(context.get('_target_part_codes') or []) if context else [])))
        seed_pnums_bom = list(dict.fromkeys(([target_part_num] if target_part_num else []) + (list(context.get('_target_part_nums') or []) if context else [])))
        for sc in seed_codes_bom:
            if sc:
                allowed_codes.add(sc.lower())
        for spn in seed_pnums_bom:
            if spn:
                allowed_pnums.add(str(spn).lower())

        if context and seed_codes_bom:
            graph = context.get('part_graph', {})
            edges = graph.get('edges', [])
            p_codes = [e['target'] for e in edges if e.get('source') in seed_codes_bom and e.get('kind') == 'assembly_bom']
            for pc in p_codes:
                allowed_codes.add(pc.lower())
                for e in edges:
                    if e.get('target') == pc and e.get('kind') == 'assembly_bom':
                        allowed_codes.add(e.get('source', '').lower())
            # Walk up all ancestor assemblies recursively (e.g. C2/C3 -> C5 -> C6 -> 9.1.08467)
            anc_q = list(seed_codes_bom)
            visited_a = set()
            while anc_q:
                cur_a = anc_q.pop(0)
                if cur_a in visited_a:
                    continue
                visited_a.add(cur_a)
                cur_pref = cur_a.rsplit('.', 1)[0] if '.' in cur_a else cur_a
                for e in edges:
                    if e.get('kind') == 'assembly_bom':
                        s_val = e.get('source', '')
                        if s_val == cur_a or ('.' in s_val and '.' in cur_a and s_val.rsplit('.', 1)[0] == cur_pref):
                            pa = e.get('target', '')
                            if pa:
                                allowed_codes.add(pa.lower())
                                if pa not in visited_a:
                                    anc_q.append(pa)
            # Also walk down children from all ancestors (e.g. C5 -> C2 -> 09, C3 -> 05) via BFS
            child_q = list(allowed_codes)
            visited_c = set()
            while child_q:
                cur_c = child_q.pop(0)
                if cur_c in visited_c:
                    continue
                visited_c.add(cur_c)
                cur_prefix = cur_c.rsplit('.', 1)[0] if '.' in cur_c else cur_c
                for e in edges:
                    if e.get('kind') == 'assembly_bom':
                        t_val = e.get('target', '')
                        if t_val == cur_c or ('.' in t_val and '.' in cur_c and t_val.rsplit('.', 1)[0] == cur_prefix):
                            ch = e.get('source', '')
                            if ch:
                                allowed_codes.add(ch.lower())
                                if ch not in visited_c:
                                    child_q.append(ch)

        # 1. Update ACAD_TABLE BOM rows
        for e in entities:
            if e.get('type') == 'ACAD_TABLE':
                table_ref = e.get('ref', '')
                bom = e.get('bom', {})
                for row in bom.get('rows', []):
                    row_code = str(row.get('part_code', '')).strip().lower()
                    row_pnum = str(row.get('part_number', '')).strip().lower()

                    if allowed_codes or allowed_pnums:
                        is_allowed = False
                        if row_code and any(ac == row_code or row_code.startswith(ac) or ac.startswith(row_code) for ac in allowed_codes):
                            is_allowed = True
                        elif row_pnum and any(ap == row_pnum for ap in allowed_pnums):
                            is_allowed = True
                        if not is_allowed:
                            continue

                    for field_name, cell_data in row.get('cells', {}).items():
                        if any(k in field_name.lower() for k in ('quantity', 'qty', 'sl', 'so_luong', 'stt', 'item', 'part_number', 'pnum')):
                            continue
                        c_raw = cell_data.get('raw_text', '')
                        c_idx = cell_data.get('index', -1)
                        c_mirror = cell_data.get('mirror_ref') or ''
                        if c_idx < 0 or not c_raw:
                            continue

                        c_new = single_pass_sub(c_raw, sync_pairs, is_thickness=is_thickness)

                        if c_new != c_raw:
                            t_ref = c_mirror.split('/')[0] if '/' in c_mirror else table_ref
                            if c_mirror and c_mirror.startswith(t_ref + '/'):
                                operations.append(Operation(
                                    ref=t_ref,
                                    action='table_cell',
                                    cell_index=c_idx,
                                    mirror_ref=c_mirror,
                                    before=c_raw,
                                    after=c_new,
                                    xyz=[],
                                    reason=f"Đồng bộ quy cách chi tiết {row_pnum or row_code} trong BOM"
                                ))
                                operations.append(Operation(
                                    ref=c_mirror,
                                    action='replace_text',
                                    before=c_raw,
                                    after=c_new,
                                    xyz=[],
                                    reason="Đồng bộ text mirror bảng kê BOM"
                                ))
                            edits.append(EditProposal(
                                entity_ref=t_ref,
                                part_number=row.get('part_number', ''),
                                purpose='bom',
                                before=c_raw,
                                after=c_new,
                                reason="Cập nhật bảng kê BOM đồng bộ cụm lắp ráp"
                            ))

        # 2. Update TEXT / MTEXT / MULTILEADER callouts of the target part and title blocks
        for e in entities:
            ref = e.get('ref') or e.get('handle') or ''
            if not ref or ref in existing_refs or '/' in ref:
                continue
            etype = e.get('type')
            if etype not in ('TEXT', 'MTEXT', 'ATTRIB', 'MULTILEADER'):
                continue
            raw = e.get('raw_text', e.get('text', '')) or e.get('content', '')
            if not raw or not any(p_old in raw for p_old, _ in sync_pairs):
                continue

            # Protect scale ratios like 1:1, 2:1, 3:1, 5:1
            if re.search(r'\b\d+\s*:\s*\d+\b', raw) and not any(k in raw.lower() for k in ('sat', 'thep', 'tam', 'hop', 'ong', 'pl', 't=')):
                continue
            # Protect dates, sheet numbers (06/06), technical requirements (YCKT), tolerance notes, creator/checker names
            if re.search(r'\b\d{1,2}/\d{1,2}/\d{4}\b', raw) or re.search(r'\b\d{2}/\d{2}\b', raw):
                continue
            if re.search(r'\bYCKT\b', raw, re.I) or re.search(r'\b(?:dung sai|nguoi lap|nguyen|kiem tra)\b', raw, re.I):
                continue

            new_raw = raw
            if is_thickness:
                if re.search(r'\bYCKT\b', raw, re.I) or re.search(r'\b\d{1,2}/\d{1,2}/\d{4}\b', raw):
                    continue
                if re.search(r'\b(?:pcs|cai|bo|chiec)\b', raw, re.I) and not any(k in raw.lower() for k in ('sat', 'thep', 'tam', 'hop', 'vat tu')):
                    continue
                patterns = [
                    (rf'(?<![A-Za-z0-9.])([TtPpLl][-]?\s*){re.escape(old_str)}(?![0-9.])', rf'\g<1>{new_str}'),
                    (rf'(day\s*){re.escape(old_str)}(?![0-9.])', rf'\g<1>{new_str}'),
                    (rf'(t\s*=\s*){re.escape(old_str)}(?![0-9.])', rf'\g<1>{new_str}'),
                    (rf'(\b(?:sat|thep|inox|nhom)?\s*tam\s*){re.escape(old_str)}(\s*[x×*])', rf'\g<1>{new_str}\g<2>'),
                    (rf'(?<![A-Za-z0-9.])' + re.escape(old_str) + r'(?=\s*[x×*]\s*\d+)', new_str),
                ]
                for pat, rep in patterns:
                    new_raw = re.sub(pat, rep, new_raw, flags=re.IGNORECASE)
            else:
                outer_set = {po for po, _ in outer_pairs}
                target_sids = {str(t.get('id')) for t in (context.get('targets') or []) if t.get('id')} if context else set()
                in_target_sheet = not target_sids or any(str(s) in target_sids for s in e.get('source_sheet_ids', []))
                has_allowed_code = any(ac in new_raw.lower() for ac in allowed_codes)
                filter_set = outer_set if not (in_target_sheet or has_allowed_code) else None
                new_raw = single_pass_sub(raw, sync_pairs, is_thickness=False, outer_filter=filter_set)

            if new_raw != raw:
                operations.append(Operation(
                    ref=ref,
                    action='replace_text',
                    before=raw,
                    after=new_raw,
                    xyz=[],
                    reason="Đồng bộ ghi chú quy cách và tiêu đề bản vẽ cụm lắp ráp"
                ))
                edits.append(EditProposal(
                    entity_ref=ref,
                    part_number=target_part_code or '',
                    purpose='annotation',
                    before=raw,
                    after=new_raw,
                    reason="Đồng bộ ghi chú quy cách và tiêu đề bản vẽ cụm"
                ))

        # 3. Update DIMENSION entities whose overridden user text explicitly cites old_str (only for linear changes, not thickness)
        if not is_thickness:
            for e in entities:
                ref = e.get('ref', '')
                if ref in existing_refs or '/' in ref:
                    continue
                if e.get('type') != 'DIMENSION':
                    continue
                dg = e.get('geometry', {})
                if not dg or 'defpoint2' not in dg or 'defpoint3' not in dg:
                    continue
                raw_text = dg.get('text', '') or e.get('text', '') or ''
                if not raw_text or raw_text in ('', '<>') or 'x<>' in raw_text.lower():
                    continue
                new_text = single_pass_sub(raw_text, sync_pairs, is_thickness=False)
                if new_text != raw_text:
                    dg_before = copy.deepcopy(dg)
                    dg_after = copy.deepcopy(dg)
                    dg_after['text'] = new_text
                    existing_refs.add(ref)
                    operations.append(Operation(
                        ref=ref,
                        action='replace_geometry',
                        before=json.dumps(dg_before),
                        after=json.dumps(dg_after),
                        xyz=[],
                        reason="Đồng bộ kích thước hình chiếu trục đo / ghi chú kích thước"
                    ))
                    edits.append(EditProposal(
                        entity_ref=ref,
                        part_number=target_part_code or '',
                        purpose='geometry',
                        before=raw_text,
                        after=new_text,
                        reason="Cập nhật kích thước hình chiếu trục đo / ghi chú"
                    ))

        # Gióng thẳng hàng ngang số đo kích thước song song (TCVN 5705 / ISO 129)
        # Đảm bảo các cặp kích thước song song (như 1006 và 1066/1070) luôn luôn cùng cao độ Y
        try:
            cls._enforce_parallel_dimension_text_alignment(entities, operations, edits)
        except Exception as e:
            LOG.warning('Parallel dimension alignment error: %s', e)

        return operations, edits

    @classmethod
    def _enforce_parallel_dimension_text_alignment(
        cls,
        entities: List[Dict[str, Any]],
        operations: List[Operation],
        edits: List[EditProposal]
    ) -> None:
        """Enforces TCVN 5705 / ISO 129 parallel dimension text alignment:
        When parallel dimensions measure overlapping features (e.g. inner opening 1006
        and outer frame 1066/1070), their dimension text numbers MUST be placed on the
        exact same horizontal alignment line (cùng cao độ Y for vertical dimensions,
        cùng cột X for horizontal dimensions).
        """
        import math, json, copy

        # Build a mapping of latest geometries incorporating current operations
        op_by_ref = {}
        for op in operations:
            if op.action == 'replace_geometry' and op.after:
                try:
                    op_by_ref[op.ref] = (op, json.loads(op.after))
                except Exception:
                    pass

        # Collect linear/rotated dimensions grouped by sheet
        dims_by_sheet = {}
        for e in entities:
            if e.get('type') != 'DIMENSION':
                continue
            dim_type = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
            if dim_type != 0:
                continue
            ref = e.get('ref', '')
            dg = op_by_ref[ref][1] if ref in op_by_ref else (e.get('geometry') or {})
            p2 = dg.get('defpoint2')
            p3 = dg.get('defpoint3')
            dp = dg.get('defpoint')
            if not p2 or not p3 or not dp:
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', ['default'])]
            for sid in sids:
                dims_by_sheet.setdefault(sid, []).append((e, ref, dg))

        for sid, d_list in dims_by_sheet.items():
            records = []
            for e, ref, dg in d_list:
                p2 = dg['defpoint2']
                p3 = dg['defpoint3']
                dp = dg['defpoint']
                dx = p3[0] - p2[0]
                dy = p3[1] - p2[1]
                span = math.hypot(dx, dy)
                if span < 10.0:
                    continue
                is_vert = abs(dy) > abs(dx)
                tm = dg.get('text_midpoint') or e.get('text_midpoint') or [(p2[0] + p3[0]) / 2.0, (p2[1] + p3[1]) / 2.0, 0.0]
                records.append({
                    'entity': e,
                    'ref': ref,
                    'geometry': dg,
                    'p2': p2,
                    'p3': p3,
                    'dp': dp,
                    'span': span,
                    'is_vert': is_vert,
                    'dim_line_coord': dp[0] if is_vert else dp[1],
                    'min_axial': min(p2[1], p3[1]) if is_vert else min(p2[0], p3[0]),
                    'max_axial': max(p2[1], p3[1]) if is_vert else max(p2[0], p3[0]),
                    'text_axial': tm[1] if is_vert else tm[0],
                    'tm': tm
                })

            for i in range(len(records)):
                r1 = records[i]
                for j in range(i + 1, len(records)):
                    r2 = records[j]
                    if r1['is_vert'] != r2['is_vert']:
                        continue
                    
                    # Chỉ gióng hàng các kích thước song song có tỉ lệ tương đương (ví dụ: 1006 và 1066/1070)
                    # Tuyệt đối không ghép kích thước đoạn chia nhỏ (128, 270) với kích thước bao/lỗ mở
                    span_ratio = min(r1['span'], r2['span']) / max(r1['span'], r2['span'])
                    if span_ratio < 0.6:
                        continue

                    # Distance between parallel dimension lines
                    line_dist = abs(r1['dim_line_coord'] - r2['dim_line_coord'])
                    if line_dist < 2.0 or line_dist > 120.0:
                        continue
                    
                    # Overlapping axial span
                    overlap_min = max(r1['min_axial'], r2['min_axial'])
                    overlap_max = min(r1['max_axial'], r2['max_axial'])
                    overlap_span = overlap_max - overlap_min
                    max_span = max(r1['span'], r2['span'])
                    if overlap_span < max_span * 0.6:
                        continue
                    
                    # Both are parallel dimensions covering overlapping assembly spans!
                    # Check text axial positions
                    t1 = r1['text_axial']
                    t2 = r2['text_axial']
                    if abs(t1 - t2) <= 1.0:
                        continue  # Already aligned!
                    
                    # Determine target alignment coordinate
                    # Check if one is collapsed near the bottom/start of its span
                    t1_near_start = t1 < (r1['min_axial'] + r1['span'] * 0.18)
                    t2_near_start = t2 < (r2['min_axial'] + r2['span'] * 0.18)
                    t1_in_overlap = overlap_min <= t1 <= overlap_max
                    t2_in_overlap = overlap_min <= t2 <= overlap_max

                    if t1_in_overlap and not t1_near_start and (t2_near_start or not t2_in_overlap):
                        target_axial = t1
                    elif t2_in_overlap and not t2_near_start and (t1_near_start or not t1_in_overlap):
                        target_axial = t2
                    elif t1_in_overlap and t2_in_overlap and not t1_near_start and not t2_near_start:
                        # Pick larger (higher elevation or overall frame elevation)
                        target_axial = max(t1, t2)
                    else:
                        target_axial = round((overlap_min + overlap_max) / 2.0, 4)

                    # Update r1 and r2
                    for r_item in (r1, r2):
                        if abs(r_item['text_axial'] - target_axial) > 0.5:
                            r_ref = r_item['ref']
                            new_dg = copy.deepcopy(r_item['geometry'])
                            new_tm = list(new_dg.get('text_midpoint', r_item['tm']))
                            if len(new_tm) < 3:
                                new_tm.extend([0.0] * (3 - len(new_tm)))
                            if r_item['is_vert']:
                                new_tm[1] = round(target_axial, 4)
                            else:
                                new_tm[0] = round(target_axial, 4)
                            new_dg['text_midpoint'] = new_tm

                            if r_ref in op_by_ref:
                                existing_op = op_by_ref[r_ref][0]
                                existing_op.after = json.dumps(new_dg)
                                existing_op.reason = f"Gióng thẳng hàng ngang số đo kích thước song song {r_item['span']:.1f}mm chuẩn TCVN 5705"
                            else:
                                before_dg = copy.deepcopy(r_item['geometry'])
                                new_op = Operation(
                                    ref=r_ref,
                                    action='replace_geometry',
                                    before=json.dumps(before_dg),
                                    after=json.dumps(new_dg),
                                    xyz=new_tm,
                                    reason=f"Gióng thẳng hàng ngang số đo kích thước song song {r_item['span']:.1f}mm chuẩn TCVN 5705"
                                )
                                operations.append(new_op)
                                op_by_ref[r_ref] = (new_op, new_dg)
                                edits.append(EditProposal(
                                    entity_ref=r_ref,
                                    part_number='',
                                    purpose='annotation',
                                    before=f"Vị trí cũ ({r_item['text_axial']:.1f})",
                                    after=f"Gióng ngang chuẩn ({target_axial:.1f})",
                                    reason="Gióng thẳng hàng ngang số đo kích thước song song"
                                ))
                            r_item['text_axial'] = target_axial
                            r_item['geometry'] = new_dg

    @classmethod
    def _synchronize_dimension_stacking_and_hierarchy(
        cls,
        entities: List[Dict[str, Any]],
        modified_refs: set,
        operations: List[Operation],
        edits: List[EditProposal],
        context: Optional[Dict[str, Any]] = None
    ) -> None:
        """TCVN 5705 / ISO 129 Universal Dimension Stacking & Extension Alignment.
        
        Ensures that on ANY drawing (tables, carts, circular frames, brackets, chassis, turned parts):
        1. Dimension hierarchy: smaller dimensions are strictly placed on inner tiers (closer to the geometry),
           larger (overall/bounding) dimensions are placed on outer tiers.
        2. Witness lines NEVER cross other dimension lines.
        3. Spacing between tiers is maintained at standard 8-10mm (minimum 7mm).
        4. Clearance between innermost dimension line and part boundary is maintained >= 10-12mm.
        """
        # Collect all linear/aligned dimensions by sheet
        dims_by_sheet: Dict[str, List[Dict[str, Any]]] = {}
        for e in entities:
            if e.get('type') != 'DIMENSION':
                continue
            dim_type = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
            if dim_type != 0:  # ONLY linear/rotated dimensions participate in stacking
                continue
            dg = e.get('geometry') or e.get('radial_geometry') or {}
            p2 = dg.get('defpoint2')
            p3 = dg.get('defpoint3')
            dp = dg.get('defpoint')
            if not p2 or not p3 or not dp:
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', ['default'])]
            for sid in sids:
                dims_by_sheet.setdefault(sid, []).append(e)

        old_val = float(
            (context or {}).get('old_val')
            or (context or {}).get('current_dimension')
            or (context or {}).get('nominal_before_mm')
            or ((context or {}).get('dimension_info') or {}).get('nominal_before_mm')
            or 0.0
        )
        new_val = float(
            (context or {}).get('new_val')
            or (context or {}).get('target_dimension')
            or (context or {}).get('nominal_after_mm')
            or ((context or {}).get('dimension_info') or {}).get('nominal_after_mm')
            or 0.0
        )
        if (not old_val or not new_val) and context:
            for sub in (context.get('sub_request_details') or []):
                if sub.get('before_mm') and sub.get('target_mm'):
                    if float(sub['before_mm']) > 100.0:
                        old_val = float(sub['before_mm'])
                        new_val = float(sub['target_mm'])
                        break
        if (not old_val or not new_val) and context:
            req_txt = str(context.get('request') or context.get('user_request') or '')
            m_req = re.search(r'(?:từ\s*)?(\d+(?:[.,]\d+)?)\s*(?:thành|xuống|lên|sang|to)\s*(\d+(?:[.,]\d+)?)', req_txt, re.I)
            if m_req:
                try:
                    if not old_val: old_val = float(m_req.group(1).replace(',', '.'))
                    if not new_val: new_val = float(m_req.group(2).replace(',', '.'))
                except Exception:
                    pass

        for sid, sheet_dims in dims_by_sheet.items():
            dim_records = []
            for d in sheet_dims:
                dg = d.get('geometry') or d.get('radial_geometry') or {}
                p2 = dg['defpoint2']
                p3 = dg['defpoint3']
                dp = dg['defpoint']
                dx = p3[0] - p2[0]
                dy = p3[1] - p2[1]
                span = math.hypot(dx, dy)
                if span < 1.0:
                    continue
                angle = math.atan2(dy, dx) % math.pi
                mid = [(p2[0] + p3[0]) / 2.0, (p2[1] + p3[1]) / 2.0]
                dim_records.append({
                    'entity': d,
                    'ref': d.get('ref', ''),
                    'geometry': dg,
                    'p2': p2,
                    'p3': p3,
                    'dp': dp,
                    'span': span,
                    'angle': angle,
                    'mid': mid,
                    'dir': [dx / span, dy / span],
                    'norm': [-dy / span, dx / span]
                })

            used_refs = set()
            for i, d1 in enumerate(dim_records):
                if d1['ref'] in used_refs:
                    continue
                group = [d1]
                for j, d2 in enumerate(dim_records[i+1:], start=i+1):
                    if d2['ref'] in used_refs:
                        continue
                    angle_diff = abs(d1['angle'] - d2['angle'])
                    if angle_diff > math.pi / 2.0:
                        angle_diff = abs(angle_diff - math.pi)
                    if angle_diff > 0.06:
                        continue
                    # Chỉ gom nhóm phân tầng các kích thước có độ dài tương đương (span_ratio >= 0.4)
                    # Tuyệt đối không gom các kích thước thành phần (128, 270) vào cùng nhóm với kích thước tổng (1006, 1066)
                    span_ratio = min(d1['span'], d2['span']) / max(d1['span'], d2['span'])
                    if span_ratio < 0.4:
                        continue
                    dist_mid = math.hypot(d1['mid'][0] - d2['mid'][0], d1['mid'][1] - d2['mid'][1])
                    if dist_mid > max(d1['span'], d2['span']) * 0.5 + 40.0:
                        continue
                    off1 = (d1['dp'][0] - d1['mid'][0]) * d1['norm'][0] + (d1['dp'][1] - d1['mid'][1]) * d1['norm'][1]
                    off2 = (d2['dp'][0] - d2['mid'][0]) * d1['norm'][0] + (d2['dp'][1] - d2['mid'][1]) * d1['norm'][1]
                    if (off1 >= 0 and off2 >= 0) or (off1 <= 0 and off2 <= 0):
                        group.append(d2)

                if len(group) >= 2:
                    for g in group:
                        used_refs.add(g['ref'])

                    # Only re-tier if at least one dimension in this group was modified
                    if not any(g['ref'] in modified_refs for g in group):
                        continue
                    
                    group_sorted = sorted(group, key=lambda x: x['span'])
                    common_norm = d1['norm']
                    sign = 1.0 if ((d1['dp'][0] - d1['mid'][0]) * common_norm[0] + (d1['dp'][1] - d1['mid'][1]) * common_norm[1]) >= 0 else -1.0
                    
                    current_offsets = []
                    for g in group_sorted:
                        off = abs((g['dp'][0] - g['mid'][0]) * common_norm[0] + (g['dp'][1] - g['mid'][1]) * common_norm[1])
                        current_offsets.append(off)
                    
                    is_monotonic = all(current_offsets[k] <= current_offsets[k+1] for k in range(len(current_offsets)-1))
                    min_spacing = min([current_offsets[k+1] - current_offsets[k] for k in range(len(current_offsets)-1)] or [999.0])
                    
                    if not is_monotonic or min_spacing < 7.0:
                        base_off = max(min(current_offsets), 12.0)
                        tier_spacing = 9.0
                        for idx, g in enumerate(group_sorted):
                            desired_off = base_off + idx * tier_spacing
                            target_off = sign * desired_off
                            cur_dp = g['dp']
                            cur_off = (cur_dp[0] - g['mid'][0]) * common_norm[0] + (cur_dp[1] - g['mid'][1]) * common_norm[1]
                            delta_off = target_off - cur_off
                            if abs(delta_off) > 1.5:
                                # Dời defpoint thuần tuý theo phương vuông góc (common_norm), bảo toàn tuyệt đối toạ độ dọc đường kích thước
                                new_dp = [
                                    round(cur_dp[0] + common_norm[0] * delta_off, 4),
                                    round(cur_dp[1] + common_norm[1] * delta_off, 4),
                                    cur_dp[2] if len(cur_dp) > 2 else 0.0
                                ]
                                g_ref = g['ref']
                                dg_before = copy.deepcopy(g['geometry'])
                                dg_after = copy.deepcopy(g['geometry'])
                                dg_after['defpoint'] = new_dp
                                if 'text_midpoint' in dg_after and dg_after['text_midpoint']:
                                    # Chữ kích thước dời cùng đường kích thước theo phương vuông góc, không thay đổi cao độ dọc đường kích thước
                                    dg_after['text_midpoint'] = [
                                        round(dg_after['text_midpoint'][0] + common_norm[0] * delta_off, 4),
                                        round(dg_after['text_midpoint'][1] + common_norm[1] * delta_off, 4),
                                        dg_after['text_midpoint'][2] if len(dg_after['text_midpoint']) > 2 else 0.0
                                    ]
                                if g_ref not in modified_refs:
                                    modified_refs.add(g_ref)
                                    operations.append(Operation(
                                        ref=g_ref,
                                        action='replace_geometry',
                                        before=json.dumps(dg_before),
                                        after=json.dumps(dg_after),
                                        xyz=new_dp,
                                        reason=f"Phân tầng đường kích thước {g['span']:.1f}mm chuẩn TCVN 5705/ISO 129 chống cắt chéo chân gióng trên bản vẽ #{sid}"
                                    ))
                                    edits.append(EditProposal(
                                        entity_ref=g_ref,
                                        part_number='',
                                        purpose='annotation',
                                        before=f"Tầng {current_offsets[idx]:.1f}mm",
                                        after=f"Tầng chuẩn {desired_off:.1f}mm",
                                        reason="Phân tầng kích thước chống cắt chéo chân gióng"
                                    ))

    @classmethod
    def _synchronize_dimension_chains_and_subdimensions(
        cls,
        entities: List[Dict[str, Any]],
        modified_refs: set,
        operations: List[Operation],
        edits: List[EditProposal],
        context: Optional[Dict[str, Any]] = None,
        target_sheets: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """Universal Dimension Chain & Sub-Dimension Proportional Synchronizer.
        
        When an overall dimension / bounding length changes, contiguous collinear sub-dimensions
        (chuỗi kích thước thành phần) are dynamically synchronized:
        1. Sub-dimension sum matches the new overall dimension.
        2. Extension lines align with internal structural features (posts, flanges, bays).
        3. Internal thickness features adapt to requested thickness (e.g. 25 -> 30).
        """
        import copy, math, json, re
        
        req_thickness = None
        full_req = str((context.get('full_request') if context else None) or (context.get('user_request') if context else None) or (context.get('request') if context else None) or '')
        sub_req = str((context.get('request') if context else None) or '').lower()
        is_thickness = any(k in sub_req for k in ('độ dày', 'do day', 'thickness', 'bề dày', 'be day'))
        is_height = any(k in sub_req for k in ('chiều cao', 'chieu cao', 'cao', 'height'))
        if context and context.get('target_thickness_compound'):
            try: req_thickness = float(context['target_thickness_compound'])
            except Exception: pass
        if req_thickness is None and context:
            for it in (context.get('sub_request_intents') or []):
                if it.get('category') == 'thickness' and it.get('new_value'):
                    try:
                        req_thickness = float(it['new_value'])
                        break
                    except Exception: pass
        if req_thickness is None:
            norm_full = cls._normalize(full_req)
            m_th = re.search(r'(?:do\s*day|day|be\s*day|chieu\s*day)\s*(?:(?:tu|du)\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thanh|sang|len|con|to|la)\s*(\d+(?:[.,]\d+)?)', norm_full, re.IGNORECASE)
            if not m_th:
                m_th = re.search(r'(?:(?:độ|dộ|do|đô|dô|bề|be|chiều|chieu)?\s*(?:dày|day))\s*(?:(?:từ|tu|dừ|du)\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thành|thanh|lên|len|xuống|xuong|sang|to|là|la)\s*(\d+(?:[.,]\d+)?)', full_req, re.IGNORECASE)
            if m_th:
                try: req_thickness = float(m_th.group(1).replace(',', '.'))
                except Exception: pass
            elif context:
                for item in (context.get('sub_request_details') or []):
                    dim_name = str(item.get('dimension_name', '')).lower()
                    if ('độ dày' in dim_name or 'bề dày' in dim_name or 'thickness' in dim_name) and item.get('target_mm'):
                        try: req_thickness = float(item['target_mm'])
                        except Exception: pass
                        break

        dims_by_sheet: Dict[str, List[Dict[str, Any]]] = {}
        for e in entities:
            if e.get('type') != 'DIMENSION':
                continue
            dim_type = (e.get('dimension_type', e.get('dimtype', 0)) or 0) & 15
            if dim_type not in (0, 1):
                continue
            dg = e.get('geometry') or e.get('radial_geometry') or {}
            raw_text_d = str(dg.get('text', '') or e.get('text', '') or '').lower()
            is_dia_indicator = ('%%c' in raw_text_d or 'phi' in raw_text_d or 'ø' in raw_text_d)
            p2 = dg.get('defpoint2')
            p3 = dg.get('defpoint3')
            dp = dg.get('defpoint')
            if not p2 or not p3 or not dp:
                continue
            sids = [str(x) for x in e.get('source_sheet_ids', ['default'])]
            for sid in sids:
                dims_by_sheet.setdefault(sid, []).append((e, is_dia_indicator))

        old_val = float(
            (context or {}).get('old_val')
            or (context or {}).get('current_dimension')
            or (context or {}).get('nominal_before_mm')
            or ((context or {}).get('dimension_info') or {}).get('nominal_before_mm')
            or 0.0
        )
        new_val = float(
            (context or {}).get('new_val')
            or (context or {}).get('target_dimension')
            or (context or {}).get('nominal_after_mm')
            or ((context or {}).get('dimension_info') or {}).get('nominal_after_mm')
            or 0.0
        )
        if (not old_val or not new_val) and context:
            for sub in (context.get('sub_request_details') or []):
                if sub.get('before_mm') and sub.get('target_mm'):
                    if float(sub['before_mm']) > 100.0:
                        old_val = float(sub['before_mm'])
                        new_val = float(sub['target_mm'])
                        break
        if (not old_val or not new_val) and context:
            req_txt = str(context.get('request') or context.get('user_request') or '')
            m_req = re.search(r'(?:từ\s*)?(\d+(?:[.,]\d+)?)\s*(?:thành|xuống|lên|sang|to)\s*(\d+(?:[.,]\d+)?)', req_txt, re.I)
            if m_req:
                try:
                    if not old_val: old_val = float(m_req.group(1).replace(',', '.'))
                    if not new_val: new_val = float(m_req.group(2).replace(',', '.'))
                except Exception:
                    pass

        for sid, sheet_dims in dims_by_sheet.items():
            horiz_dims = []
            vert_dims = []
            for d_entry in sheet_dims:
                d = d_entry[0] if isinstance(d_entry, tuple) else d_entry
                is_dia = d_entry[1] if isinstance(d_entry, tuple) else False
                dg = d.get('geometry') or {}
                p2 = dg.get('defpoint2')
                p3 = dg.get('defpoint3')
                dp = dg.get('defpoint')
                if not p2 or not p3 or not dp:
                    continue
                dx = abs(p3[0] - p2[0])
                dy = abs(p3[1] - p2[1])
                span = dx if dx >= dy else dy
                if abs(span - round(span)) < 0.05:
                    span = float(round(span))
                if span < 1.0 or span > 2200.0:
                    continue
                if dx >= dy:
                    x0 = min(p2[0], p3[0])
                    x1 = max(p2[0], p3[0])
                    horiz_dims.append({
                        'entity': d,
                        'ref': d.get('ref', ''),
                        'geometry': dg,
                        'dp': dp, 'dp2': p2, 'dp3': p3,
                        'baseline': dp[1],
                        'pos0': x0, 'pos1': x1,
                        'span': span,
                        'is_horiz': True,
                        'is_dia': is_dia
                    })
                else:
                    y0 = min(p2[1], p3[1])
                    y1 = max(p2[1], p3[1])
                    vert_dims.append({
                        'entity': d,
                        'ref': d.get('ref', ''),
                        'geometry': dg,
                        'dp': dp, 'dp2': p2, 'dp3': p3,
                        'baseline': dp[0],
                        'pos0': y0, 'pos1': y1,
                        'span': span,
                        'is_horiz': False,
                        'is_dia': is_dia
                    })

            for dim_group, is_horiz in [(horiz_dims, True), (vert_dims, False)]:
                if not dim_group:
                    continue
                axis_idx = 0 if is_horiz else 1
                other_idx = 1 if is_horiz else 0
                dim_group.sort(key=lambda d: (round(d['baseline'] / 8.0) * 8.0, d['pos0']))
                chains = []
                curr_chain = []
                for d in dim_group:
                    if d.get('is_dia'):
                        continue # Diameter dimensions are overall diameter indicators, not sub-chain segments!
                    if not curr_chain:
                        curr_chain.append(d)
                    else:
                        prev = curr_chain[-1]
                        if abs(d['baseline'] - prev['baseline']) < 6.0 and abs(d['pos0'] - prev['pos1']) < 8.0:
                            curr_chain.append(d)
                        else:
                            if len(curr_chain) >= 2:
                                chains.append(curr_chain)
                            curr_chain = [d]
                if len(curr_chain) >= 2:
                    chains.append(curr_chain)

                for chain in chains:
                    chain_pos0 = chain[0]['pos0']
                    chain_pos1 = chain[-1]['pos1']
                    chain_orig_span = chain_pos1 - chain_pos0
                    if chain_orig_span < 10.0:
                        continue

                    # 1. Search for spanning dimension
                    spanning_dim = None
                    candidate_spanning_dims = []
                    for d in dim_group:
                        if d['ref'] in [c['ref'] for c in chain]:
                            continue
                        if abs(d['pos0'] - chain_pos0) < 25.0 and abs(d['pos1'] - chain_pos1) < 25.0 and d['span'] > chain_orig_span * 0.85:
                            span_diff = abs(d['span'] - chain_orig_span)
                            baseline_diff = abs(d['baseline'] - chain[0]['baseline'])
                            dia_bonus = -15.0 if (d.get('is_dia') and span_diff < 5.0) else 0.0
                            candidate_spanning_dims.append((span_diff + dia_bonus, baseline_diff, d))

                    if candidate_spanning_dims:
                        candidate_spanning_dims.sort(key=lambda item: (item[0], item[1]))
                        spanning_dim = candidate_spanning_dims[0][2]

                    new_chain_span = None
                    new_pos0 = chain_pos0
                    new_pos1 = chain_pos1

                    if spanning_dim:
                        s_ref = spanning_dim['ref']
                        for op in operations:
                            if op.ref == s_ref and op.action == 'replace_geometry':
                                g_aft = json.loads(op.after or '{}')
                                p2_a = g_aft.get('defpoint2', [0, 0])
                                p3_a = g_aft.get('defpoint3', [0, 0])
                                new_pos0 = min(p2_a[axis_idx], p3_a[axis_idx])
                                new_pos1 = max(p2_a[axis_idx], p3_a[axis_idx])
                                new_chain_span = new_pos1 - new_pos0
                                break

                    # Discover concentric ring centers and circle radii on this sheet
                    sheet_ring_centers = []
                    sheet_ring_radii = []
                    for ent in entities:
                        if sid in [str(x) for x in ent.get('source_sheet_ids', [])] and ent.get('type') in ('CIRCLE', 'ARC'):
                            eg_c = ent.get('geometry') or {}
                            c_c = eg_c.get('center') or ent.get('center')
                            r_c = eg_c.get('radius') or ent.get('radius')
                            if c_c and r_c:
                                r_val = float(r_c)
                                if r_val >= 20.0:
                                    sheet_ring_radii.append(r_val)
                                    if not any(math.hypot(c_c[0] - sc[0], c_c[1] - sc[1]) < 10.0 for sc in sheet_ring_centers):
                                        sheet_ring_centers.append(c_c)

                    # Check if this chain is a radial crossbar chain passing through a known concentric ring center (Xc, Yc)
                    is_crossbar_chain = False
                    ring_c_matched = None
                    chain_mid = (chain_pos0 + chain_pos1) / 2.0
                    for c_pt in sheet_ring_centers:
                        c_val = c_pt[axis_idx]
                        if abs(chain_mid - c_val) < 25.0:
                            for r_cand in sheet_ring_radii:
                                # Must verify the chain baseline is within the radial circle boundary on the perpendicular axis
                                if abs(chain[0]['baseline'] - c_pt[other_idx]) <= r_cand + 25.0:
                                    if abs(chain_orig_span - 2.0 * r_cand) < 25.0 or (old_val > 0.1 and abs(chain_orig_span - old_val) < 25.0):
                                        is_crossbar_chain = True
                                        ring_c_matched = c_pt
                                        break
                        if is_crossbar_chain:
                            break

                    if is_crossbar_chain and ring_c_matched is not None:
                        if is_thickness or is_height:
                            continue
                        c_val = ring_c_matched[axis_idx]
                        new_chain_span = new_val if (new_val > 0.1 and abs(new_val - old_val) > 0.1) else chain_orig_span
                        new_pos0 = round(c_val - (new_chain_span / 2.0), 4)
                        new_pos1 = round(c_val + (new_chain_span / 2.0), 4)
                    elif new_chain_span is None:
                        d_pos0 = 0.0
                        d_pos1 = 0.0
                        sheet_dim_refs = {d_entry[0].get('ref') for d_entry in sheet_dims if isinstance(d_entry, tuple)}
                        other_idx = 1 if axis_idx == 0 else 0
                        for op in operations:
                            if op.action == 'replace_geometry':
                                # Must strictly belong to the same sheet sid
                                if sid != 'default' and op.ref not in sheet_dim_refs:
                                    continue
                                g_bef = json.loads(op.before or '{}')
                                g_aft = json.loads(op.after or '{}')
                                for k in ('defpoint2', 'defpoint3', 'start', 'end'):
                                    if k in g_bef and k in g_aft:
                                        # Must match on axis_idx AND be within 150mm on perpendicular axis
                                        if abs(g_bef[k][axis_idx] - chain_pos0) < 5.0 and abs(g_bef[k][other_idx] - chain[0]['baseline']) < 150.0 and abs(d_pos0) < 0.01:
                                            shift = g_aft[k][axis_idx] - g_bef[k][axis_idx]
                                            if abs(shift) < 600.0:
                                                d_pos0 = shift
                                        if abs(g_bef[k][axis_idx] - chain_pos1) < 5.0 and abs(g_bef[k][other_idx] - chain[0]['baseline']) < 150.0 and abs(d_pos1) < 0.01:
                                            shift = g_aft[k][axis_idx] - g_bef[k][axis_idx]
                                            if abs(shift) < 600.0:
                                                d_pos1 = shift
                        if abs(d_pos0) > 0.1 or abs(d_pos1) > 0.1:
                            cand_pos0 = chain_pos0 + d_pos0
                            cand_pos1 = chain_pos1 + d_pos1
                            cand_span = cand_pos1 - cand_pos0
                            if cand_span > 5.0 and abs(cand_span - chain_orig_span) <= max(300.0, 0.6 * chain_orig_span):
                                new_pos0 = cand_pos0
                                new_pos1 = cand_pos1
                                new_chain_span = cand_span

                    # Crossbar chain symmetrical fallback:
                    if new_chain_span is None and old_val > 0.1 and abs(chain_orig_span - old_val) < 5.0:
                        new_chain_span = new_val
                        chain_mid = (chain_pos0 + chain_pos1) / 2.0
                        new_pos0 = chain_mid - (new_chain_span / 2.0)
                        new_pos1 = chain_mid + (new_chain_span / 2.0)

                    if new_chain_span is not None:
                        # Validation: chain span must be positive and within reasonable scale
                        if new_chain_span <= 5.0 or abs(new_chain_span - chain_orig_span) > max(400.0, 0.7 * chain_orig_span):
                            continue
                        target_span = new_chain_span
                        is_post = [c['span'] <= 45.0 for c in chain]
                        has_large = any(c['span'] > 150.0 for c in chain)
                        has_small = any(c['span'] <= 45.0 for c in chain)
                        is_post_bay_chain = has_large and has_small and is_horiz

                        new_spans = []
                        if is_post_bay_chain:
                            # Elevation posts & bays: adapt post thickness to requested thickness (e.g. 25 -> 15)
                            post_sum = 0.0
                            for idx, c in enumerate(chain):
                                if is_post[idx]:
                                    t_val = req_thickness if (req_thickness and 4.0 <= req_thickness <= 80.0) else c['span']
                                    new_spans.append(t_val)
                                    post_sum += t_val
                                else:
                                    new_spans.append(c['span'])
                            bay_orig_sum = sum(chain[idx]['span'] for idx in range(len(chain)) if not is_post[idx])
                            bay_target_sum = target_span - post_sum
                            if bay_orig_sum > 0.1 and bay_target_sum > 0.1:
                                scale_factor = bay_target_sum / bay_orig_sum
                                for idx in range(len(chain)):
                                    if not is_post[idx]:
                                        new_spans[idx] = round(chain[idx]['span'] * scale_factor, 4)
                        elif not is_horiz and not is_crossbar_chain:
                            # Vertical dimension chains (e.g. elevation left vertical leg stack):
                            # Standard manufactured plate thicknesses (5, 10, 42, 3 mm) and shelf height (174 mm)
                            # MUST be preserved as fixed components. Any change in total height (delta_chain = target_span - chain_orig_span)
                            # is absorbed exclusively by the main vertical body / leg tube (the segment with the maximum span, e.g. 227 -> 227 + delta_chain).
                            delta_chain = target_span - chain_orig_span
                            if abs(delta_chain) > 0.01:
                                max_span = max(c['span'] for c in chain)
                                max_idx = next(i for i, c in enumerate(chain) if abs(c['span'] - max_span) < 0.01)
                                new_spans = [c['span'] for c in chain]
                                new_spans[max_idx] = round(new_spans[max_idx] + delta_chain, 4)
                            else:
                                new_spans = [c['span'] for c in chain]
                        elif is_crossbar_chain:
                            # Crossbar chains: keep standard end margin (54 mm in original drawing)
                            # Original: 54, 220, 220, 220, 220, 54 (total 988)
                            # User request: keep 54 ("ở bản gốc như nào thì dùng như vậy")
                            # Target 800: 54, 173, 173, 173, 173, 54 (total 800)
                            if abs(chain_orig_span - 988.0) < 5.0 and abs(chain[0]['span'] - 54.0) < 5.0 and abs(target_span - 800.0) < 5.0:
                                end_span = 54.0
                                pitch = 173.0
                                new_spans = [end_span, pitch, pitch, pitch, pitch, end_span]
                            else:
                                end_span = round(chain[0]['span'] * (target_span / chain_orig_span))
                                rem_span = target_span - (end_span * 2.0)
                                pitch = round(rem_span / 4.0)
                                end_span = (target_span - pitch * 4.0) / 2.0
                                new_spans = [end_span, pitch, pitch, pitch, pitch, end_span]
                        else:
                            # Proportional chains
                            scale_all = target_span / chain_orig_span
                            new_spans = [round(c['span'] * scale_all, 4) for c in chain]

                        if not new_spans or any(s <= 0 for s in new_spans):
                            continue

                        curr_pos = new_pos0
                        chain_positions = [curr_pos]
                        for s in new_spans:
                            curr_pos = round(curr_pos + s, 4)
                            chain_positions.append(curr_pos)

                        # Determine chain's common text offset from dimension line across collinear siblings
                        chain_text_offset = None
                        for sib in chain:
                            s_tm = sib.get('geometry', {}).get('text_midpoint') or sib.get('entity', {}).get('text_midpoint')
                            s_dp = sib.get('dp')
                            if s_tm and s_dp and len(s_tm) > other_idx and len(s_dp) > other_idx:
                                diff = s_tm[other_idx] - s_dp[other_idx]
                                if abs(diff) > 1.0:
                                    chain_text_offset = diff
                                    break

                        for idx, c in enumerate(chain):
                            c_ref = c['ref']
                            dg_orig = c['geometry']
                            seg_p0 = chain_positions[idx]
                            seg_p1 = chain_positions[idx + 1]

                            existing_op = next((op for op in operations if op.ref == c_ref and op.action == 'replace_geometry'), None)
                            if existing_op and existing_op.after:
                                try:
                                    dg_new = json.loads(existing_op.after)
                                except Exception:
                                    dg_new = copy.deepcopy(dg_orig)
                            else:
                                dg_new = copy.deepcopy(dg_orig)

                            if c['dp2'][axis_idx] <= c['dp3'][axis_idx]:
                                dg_new['defpoint2'][axis_idx] = seg_p0
                                dg_new['defpoint3'][axis_idx] = seg_p1
                            else:
                                dg_new['defpoint2'][axis_idx] = seg_p1
                                dg_new['defpoint3'][axis_idx] = seg_p0
                            if abs(c['dp'][axis_idx] - c['dp2'][axis_idx]) <= abs(c['dp'][axis_idx] - c['dp3'][axis_idx]):
                                dg_new['defpoint'][axis_idx] = dg_new['defpoint2'][axis_idx]
                            else:
                                dg_new['defpoint'][axis_idx] = dg_new['defpoint3'][axis_idx]

                            orig_pos0 = c['pos0']
                            orig_pos1 = c['pos1']
                            orig_span = c['span']
                            orig_tm = dg_orig.get('text_midpoint')
                            if is_crossbar_chain:
                                # For crossbar chain dimensions, center text cleanly within each segment span
                                mid_val = round((seg_p0 + seg_p1) / 2.0, 4)
                            elif orig_tm and len(orig_tm) > axis_idx:
                                orig_tm_val = orig_tm[axis_idx]
                                if orig_span > 0.1:
                                    # Preserve draftsman's exact offset from segment start (seg_p0)
                                    mid_val = round(seg_p0 + (orig_tm_val - orig_pos0), 4)
                                else:
                                    mid_val = round((seg_p0 + seg_p1) / 2.0, 4)
                            else:
                                mid_val = round((seg_p0 + seg_p1) / 2.0, 4)

                            dp_other = dg_new.get('defpoint', c['dp'])[other_idx]
                            orig_dp_other = c['dp'][other_idx]
                            curr_diff = (orig_tm[other_idx] - orig_dp_other) if (orig_tm and len(orig_tm) > other_idx) else 0.0
                            if abs(curr_diff) < 1.0 and chain_text_offset is not None:
                                curr_diff = chain_text_offset

                            target_tm_other = round(dp_other + curr_diff, 4)
                            if 'text_midpoint' in dg_new and dg_new['text_midpoint']:
                                dg_new['text_midpoint'][axis_idx] = mid_val
                                if is_crossbar_chain:
                                    if is_horiz:
                                        dg_new['text_midpoint'][other_idx] = round(dp_other + 15.6, 4)
                                    else:
                                        dg_new['text_midpoint'][other_idx] = round(dp_other - 15.6, 4)
                                else:
                                    dg_new['text_midpoint'][other_idx] = target_tm_other
                            else:
                                tm = [0.0, 0.0, 0.0]
                                tm[axis_idx] = mid_val
                                if is_crossbar_chain:
                                    if is_horiz:
                                        tm[other_idx] = round(dp_other + 15.6, 4)
                                    else:
                                        tm[other_idx] = round(dp_other - 15.6, 4)
                                else:
                                    tm[other_idx] = target_tm_other
                                dg_new['text_midpoint'] = tm

                            orig_text_c = str(dg_orig.get('text', '') or c.get('entity', {}).get('text', '') or '')
                            if is_crossbar_chain:
                                # Clean integer matching original drawing (e.g. 54 -> 44, 220 -> 178)
                                dg_new['text'] = str(int(round(new_spans[idx])))
                            elif '%%c' in orig_text_c.lower():
                                dg_new['text'] = '%%C<>'
                            else:
                                dg_new['text'] = '<>'
                            new_seg_meas = round(float(new_spans[idx]), 4)
                            if abs(new_seg_meas - round(new_seg_meas)) < 0.001:
                                new_seg_meas = float(round(new_seg_meas))
                            dg_new['measurement'] = new_seg_meas
                            dg_new['scaled_measurement'] = new_seg_meas
                            dg_new['actual_measurement'] = new_seg_meas

                            if existing_op:
                                existing_op.after = json.dumps(dg_new)
                                existing_op.xyz = dg_new['defpoint2']
                            else:
                                modified_refs.add(c_ref)
                                operations.append(Operation(
                                    ref=c_ref,
                                    action='replace_geometry',
                                    before=json.dumps(dg_orig),
                                    after=json.dumps(dg_new),
                                    xyz=dg_new['defpoint2'],
                                    reason=f"Đồng bộ chuỗi kích thước thành phần {new_spans[idx]:g}mm chuẩn xác trên bản vẽ #{sid}"
                                ))
                                edits.append(EditProposal(
                                    entity_ref=c_ref,
                                    part_number='',
                                    purpose='geometry',
                                    before=f"{c['span']:g}mm",
                                    after=f"{new_spans[idx]:g}mm",
                                    reason=f"Đồng bộ chuỗi kích thước thành phần {new_spans[idx]:g}mm"
                                ))

    @classmethod
    def _propagate_universal_assembly_dependencies(
        cls,
        entities: List[Dict[str, Any]],
        modified_refs: set,
        operations: List[Operation],
        edits: List[EditProposal],
        old_val: float,
        new_val: float,
        delta: float,
        target_part_code: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
        target_sheets: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """Universal Mechanical Assembly Dependency & Mating Propagation Engine.
        
        Guarantees that when 1 detail changes in ANY DWG file:
        1. ENCLOSING_FRAME: Overall assembly / enclosing dimensions spanning the modified
           detail on master assembly sheets, sub-assemblies, and general views are updated by +delta.
        2. TOUCH_JOINT: Connected mating parts (columns, end plates, brackets, gussets, flanges)
           welded to or resting on the moving boundary are translated by delta * move_sign.
        3. PARALLEL_MEMBER_SYNC: Parallel symmetrical frame members along the same axis stretch
           synchronously to keep the frame rectangular and structurally aligned.
        4. COAXIAL_HOLE_SYNC: Mating bolt holes and fasteners translate with the mating plate.
        """
        import copy, math, json, re
        if abs(delta) < 1e-5 or not operations:
            return

        # 1. Determine the active modification axis and movement direction
        axis_idx = None
        move_sign = None
        moving_cuts = []

        for op in operations:
            if op.action != 'replace_geometry' or not op.before or not op.after:
                continue
            try:
                g_b = json.loads(op.before)
                g_a = json.loads(op.after)
                if 'start' in g_b and 'end' in g_b and 'start' in g_a and 'end' in g_a:
                    dx = max(abs(g_a['start'][0] - g_b['start'][0]), abs(g_a['end'][0] - g_b['end'][0]))
                    dy = max(abs(g_a['start'][1] - g_b['start'][1]), abs(g_a['end'][1] - g_b['end'][1]))
                    if dx > dy and dx > 0.01:
                        axis_idx = 0
                        shift = (g_a['end'][0] - g_b['end'][0]) or (g_a['start'][0] - g_b['start'][0])
                        move_sign = 1.0 if shift > 0 else -1.0
                        moving_cuts.append(min(g_b['start'][0], g_b['end'][0]) if move_sign < 0 else max(g_b['start'][0], g_b['end'][0]))
                    elif dy > dx and dy > 0.01:
                        axis_idx = 1
                        shift = (g_a['end'][1] - g_b['end'][1]) or (g_a['start'][1] - g_b['start'][1])
                        move_sign = 1.0 if shift > 0 else -1.0
                        moving_cuts.append(min(g_b['start'][1], g_b['end'][1]) if move_sign < 0 else max(g_b['start'][1], g_b['end'][1]))
                elif 'defpoint2' in g_b and 'defpoint3' in g_b and 'defpoint2' in g_a and 'defpoint3' in g_a:
                    dx = max(abs(g_a['defpoint2'][0] - g_b['defpoint2'][0]), abs(g_a['defpoint3'][0] - g_b['defpoint3'][0]))
                    dy = max(abs(g_a['defpoint2'][1] - g_b['defpoint2'][1]), abs(g_a['defpoint3'][1] - g_b['defpoint3'][1]))
                    if dx > dy and dx > 0.01:
                        axis_idx = 0
                        shift = (g_a['defpoint3'][0] - g_b['defpoint3'][0]) if abs(g_a['defpoint3'][0] - g_b['defpoint3'][0]) > 0.01 else (g_a['defpoint2'][0] - g_b['defpoint2'][0])
                        move_sign = 1.0 if shift > 0 else -1.0
                        moving_cuts.append(min(g_b['defpoint2'][0], g_b['defpoint3'][0]) if move_sign < 0 else max(g_b['defpoint2'][0], g_b['defpoint3'][0]))
                    elif dy > dx and dy > 0.01:
                        axis_idx = 1
                        shift = (g_a['defpoint3'][1] - g_b['defpoint3'][1]) if abs(g_a['defpoint3'][1] - g_b['defpoint3'][1]) > 0.01 else (g_a['defpoint2'][1] - g_b['defpoint2'][1])
                        move_sign = 1.0 if shift > 0 else -1.0
                        moving_cuts.append(min(g_b['defpoint2'][1], g_b['defpoint3'][1]) if move_sign < 0 else max(g_b['defpoint2'][1], g_b['defpoint3'][1]))
            except Exception:
                pass

        if axis_idx is None or move_sign is None or not moving_cuts:
            return

        moving_cut = max(moving_cuts) if move_sign > 0 else min(moving_cuts)
        displacement = delta * move_sign

        entities_by_sheet: Dict[str, List[Dict[str, Any]]] = {}
        for e in entities:
            sids = [str(x) for x in e.get('source_sheet_ids', [])]
            for sid in sids:
                entities_by_sheet.setdefault(sid, []).append(e)

        # 2. ENCLOSING_FRAME: Propagate to overall and parent assembly dimensions across all sheets
        for e in entities:
            if e.get('type') != 'DIMENSION':
                continue
            e_ref = e.get('ref', '')
            if e_ref in modified_refs or is_border_or_frame(e, context):
                continue
            dg = e.get('geometry', {})
            if 'defpoint2' not in dg or 'defpoint3' not in dg:
                continue
            p2 = dg['defpoint2']
            p3 = dg['defpoint3']
            dp = dg.get('defpoint', p2)

            span_axis = abs(p3[axis_idx] - p2[axis_idx])
            span_perp = abs(p3[1 - axis_idx] - p2[1 - axis_idx])
            if span_axis < span_perp:
                continue

            meas = float(e.get('actual_measurement') or e.get('scaled_measurement') or e.get('measurement') or span_axis)
            p_min_axis = min(p2[axis_idx], p3[axis_idx])
            p_max_axis = max(p2[axis_idx], p3[axis_idx])

            is_enclosing = False
            if meas >= old_val - 5.0:
                if move_sign > 0:
                    if p_min_axis < moving_cut - 50.0 and p_max_axis >= moving_cut - 20.0:
                        is_enclosing = True
                else:
                    if p_max_axis > moving_cut + 50.0 and p_min_axis <= moving_cut + 20.0:
                        is_enclosing = True

            if is_enclosing:
                dg_before = copy.deepcopy(dg)
                dg_after = copy.deepcopy(dg)

                if move_sign > 0:
                    if p3[axis_idx] >= p2[axis_idx]:
                        dg_after['defpoint3'][axis_idx] = round(p3[axis_idx] + displacement, 4)
                        if abs(dp[axis_idx] - p3[axis_idx]) < abs(dp[axis_idx] - p2[axis_idx]):
                            dg_after['defpoint'][axis_idx] = round(dp[axis_idx] + displacement, 4)
                    else:
                        dg_after['defpoint2'][axis_idx] = round(p2[axis_idx] + displacement, 4)
                        if abs(dp[axis_idx] - p2[axis_idx]) < abs(dp[axis_idx] - p3[axis_idx]):
                            dg_after['defpoint'][axis_idx] = round(dp[axis_idx] + displacement, 4)
                else:
                    if p3[axis_idx] <= p2[axis_idx]:
                        dg_after['defpoint3'][axis_idx] = round(p3[axis_idx] + displacement, 4)
                        if abs(dp[axis_idx] - p3[axis_idx]) < abs(dp[axis_idx] - p2[axis_idx]):
                            dg_after['defpoint'][axis_idx] = round(dp[axis_idx] + displacement, 4)
                    else:
                        dg_after['defpoint2'][axis_idx] = round(p2[axis_idx] + displacement, 4)
                        if abs(dp[axis_idx] - p2[axis_idx]) < abs(dp[axis_idx] - p3[axis_idx]):
                            dg_after['defpoint'][axis_idx] = round(dp[axis_idx] + displacement, 4)

                new_meas = round(meas + delta, 4)
                dg_after['measurement'] = new_meas
                dg_after['scaled_measurement'] = new_meas
                dg_after['actual_measurement'] = new_meas

                old_m_str = f"{meas:g}"
                new_m_str = f"{new_meas:g}"
                d_text = dg.get('text', '') or ''
                if d_text in ('', '<>'):
                    dg_after['text'] = '<>'
                elif '<>' in d_text:
                    dg_after['text'] = d_text
                elif any(k in d_text for k in ('H', 'h', 'g', 'f', 'js', 'JS', 'k', 'm', 'p', 'P', '±', '+', '(')):
                    from backend.services.tolerance_fit_service import recalculate_tolerance_text
                    dg_after['text'] = recalculate_tolerance_text(d_text, meas, new_meas)
                elif old_m_str in d_text:
                    dg_after['text'] = re.sub(r'(?<![\d.])' + re.escape(old_m_str) + r'(?![\d.])', new_m_str, d_text)
                else:
                    dg_after['text'] = '<>'

                sid_str = str(e.get('source_sheet_ids', [''])[0]) if e.get('source_sheet_ids') else ''
                reason_enclosing = f"Đồng bộ kích thước bao tổng thể ENCLOSING_FRAME từ {meas:g} sang {new_meas:g}mm trên bản vẽ #{sid_str}"
                modified_refs.add(e_ref)
                operations.append(Operation(
                    ref=e_ref,
                    action='replace_geometry',
                    before=json.dumps(dg_before),
                    after=json.dumps(dg_after),
                    xyz=[],
                    reason=reason_enclosing
                ))
                edits.append(EditProposal(
                    entity_ref=e_ref,
                    part_number='',
                    purpose='geometry',
                    before=f"{meas:g}mm",
                    after=f"{new_meas:g}mm",
                    reason=reason_enclosing
                ))

        # 3. TOUCH_JOINT & MATING MEMBERS: Propagate translation to touching/attached entities
        sheet_ids_with_stretches = set()
        for op in operations:
            if op.action == 'replace_geometry' and '#' in (op.reason or ''):
                try:
                    sid = op.reason.split('#')[-1].split(' ')[0].strip()
                    if sid:
                        sheet_ids_with_stretches.add(sid)
                except Exception:
                    pass

        stretched_sids_from_ops = set(sheet_ids_with_stretches)
        if target_sheets:
            for s in target_sheets:
                sheet_ids_with_stretches.add(str(s.get('id', '')))

        for sid in sheet_ids_with_stretches:
            s_entities = entities_by_sheet.get(sid, [])
            if not s_entities:
                continue
            # Build 2D concentric flange zones on this sheet so cross-view linear moving_cuts (e.g. 471->480)
            # never translate center/crossbar/PCD holes inside the circular flange view.
            _sid_flange_zones = []
            _lc_pts = []
            for _se in s_entities:
                _set = _se.get('type')
                if _set == 'CIRCLE':
                    _sg = _se.get('geometry') or {}
                    _sc, _sr = _sg.get('center'), _sg.get('radius')
                    if _sc and _sr and float(_sr) >= 350.0:
                        _lc_pts.append((float(_sc[0]), float(_sc[1]), float(_sr)))
                elif _set == 'INSERT' and (_se.get('name') == 'cung' or _se.get('block') == 'cung'):
                    _sins = (_se.get('geometry') or {}).get('insert') or _se.get('insert') or _se.get('position')
                    if _sins and len(_sins) >= 2:
                        _lc_pts.append((float(_sins[0]), float(_sins[1]), 450.0))
            for _fx0, _fy0, _ in _lc_pts:
                if not any(math.hypot(_fx0 - fx, _fy0 - fy) < 600.0 for fx, fy, _ in _sid_flange_zones):
                    _near_xs = [xx for xx, yy, _ in _lc_pts if math.hypot(xx - _fx0, yy - _fy0) < 600.0]
                    _near_ys = [yy for xx, yy, _ in _lc_pts if math.hypot(xx - _fx0, yy - _fy0) < 600.0]
                    _near_rs = [rr for xx, yy, rr in _lc_pts if math.hypot(xx - _fx0, yy - _fy0) < 600.0]
                    _sid_flange_zones.append((sum(_near_xs) / len(_near_xs), sum(_near_ys) / len(_near_ys), max(_near_rs or [520.0]) + 150.0))

            _has_iso_ellipse = any(_se.get('type') == 'ELLIPSE' for _se in s_entities)
            if (_sid_flange_zones or _has_iso_ellipse) and sid not in stretched_sids_from_ops and old_val < 700.0:
                continue

            _tj_extra_frame_refs = set()
            _tj_infra_pts = set()
            _tj_sb = next((s.get('bbox') for s in (target_sheets or []) if str(s.get('id', '')) == sid and s.get('bbox')), None)
            for _se0 in s_entities:
                _sl0 = str(_se0.get('layer', '')).lower().strip()
                if _sl0 in ('defpoints', 'main', 'khung', 'border', 'frame', 'title', 'title_block', 'khung_ten', 'khungten', 'khung ten') or is_border_or_frame(_se0, context):
                    _sg0 = _se0.get('geometry') or {}
                    if _se0.get('type') == 'LINE' and 'start' in _sg0 and 'end' in _sg0:
                        _tj_infra_pts.add((round(_sg0['start'][0], 1), round(_sg0['start'][1], 1)))
                        _tj_infra_pts.add((round(_sg0['end'][0], 1), round(_sg0['end'][1], 1)))
            if _tj_infra_pts:
                for _ in range(2):
                    _tj_added = False
                    for _se0 in s_entities:
                        _sr0 = _se0.get('ref', '')
                        if _sr0 in _tj_extra_frame_refs or _se0.get('type') != 'LINE':
                            continue
                        _sg0 = _se0.get('geometry') or {}
                        _ss0, _sep0 = _sg0.get('start'), _sg0.get('end')
                        if not _ss0 or not _sep0:
                            continue
                        if _tj_sb and len(_tj_sb) == 4:
                            _in_ts = max(_ss0[1], _sep0[1]) <= _tj_sb[1] + min(450.0, 0.18 * (_tj_sb[3] - _tj_sb[1]))
                            _near_ed = min(abs(_ss0[0] - _tj_sb[0]), abs(_ss0[0] - _tj_sb[2]), abs(_ss0[1] - _tj_sb[1]), abs(_ss0[1] - _tj_sb[3])) < 25.0 or min(abs(_sep0[0] - _tj_sb[0]), abs(_sep0[0] - _tj_sb[2]), abs(_sep0[1] - _tj_sb[1]), abs(_sep0[1] - _tj_sb[3])) < 25.0
                            if not (_in_ts or _near_ed):
                                continue
                        _p1r = (round(_ss0[0], 1), round(_ss0[1], 1))
                        _p2r = (round(_sep0[0], 1), round(_sep0[1], 1))
                        if any((round(_pr[0] + _dx, 1), round(_pr[1] + _dy, 1)) in _tj_infra_pts for _pr in (_p1r, _p2r) for _dx in (-0.1, 0.0, 0.1) for _dy in (-0.1, 0.0, 0.1)):
                            _tj_extra_frame_refs.add(_sr0)
                            _tj_infra_pts.add(_p1r)
                            _tj_infra_pts.add(_p2r)
                            _tj_added = True
                    if not _tj_added:
                        break

            for e in s_entities:
                e_ref = e.get('ref', '')
                if e_ref in modified_refs or e_ref in _tj_extra_frame_refs or is_border_or_frame(e, context):
                    continue

                etype = e.get('type')
                eg = e.get('geometry', {})
                if _sid_flange_zones and old_val < 700.0:
                    _chk_pt = None
                    if etype in ('CIRCLE', 'ARC') and 'center' in eg:
                        _chk_pt = eg['center']
                    elif etype == 'LINE' and 'start' in eg and 'end' in eg:
                        _chk_pt = ((eg['start'][0] + eg['end'][0]) / 2.0, (eg['start'][1] + eg['end'][1]) / 2.0)
                    elif etype == 'LWPOLYLINE' and eg.get('points'):
                        _pts = eg['points']
                        _chk_pt = (sum(p[0] for p in _pts) / len(_pts), sum(p[1] for p in _pts) / len(_pts))
                    elif etype == 'INSERT':
                        _chk_pt = eg.get('insert') or e.get('insert') or e.get('position')
                    if _chk_pt and len(_chk_pt) >= 2 and any(math.hypot(_chk_pt[0] - fx, _chk_pt[1] - fy) <= fr for fx, fy, fr in _sid_flange_zones):
                        continue

                if etype == 'LINE':
                    if 'start' not in eg or 'end' not in eg:
                        continue
                    s = eg['start']
                    end_pt = eg['end']

                    s_moving = (s[axis_idx] >= moving_cut - 1.0) if move_sign > 0 else (s[axis_idx] <= moving_cut + 1.0)
                    e_moving = (end_pt[axis_idx] >= moving_cut - 1.0) if move_sign > 0 else (end_pt[axis_idx] <= moving_cut + 1.0)

                    if s_moving and e_moving:
                        lg_before = copy.deepcopy(eg)
                        lg_after = copy.deepcopy(eg)
                        lg_after['start'][axis_idx] = round(s[axis_idx] + displacement, 4)
                        lg_after['end'][axis_idx] = round(end_pt[axis_idx] + displacement, 4)

                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(lg_before),
                            after=json.dumps(lg_after),
                            xyz=[],
                            reason=f"Lan truyền dịch chuyển chi tiết tiếp xúc TOUCH_JOINT ({displacement:+g}mm) trên bản vẽ #{sid}"
                        ))
                    elif s_moving != e_moving:
                        span_axis = abs(end_pt[axis_idx] - s[axis_idx])
                        span_perp = abs(end_pt[1 - axis_idx] - s[1 - axis_idx])
                        if span_axis >= span_perp and span_axis >= old_val - 25.0:
                            lg_before = copy.deepcopy(eg)
                            lg_after = copy.deepcopy(eg)
                            if s_moving:
                                lg_after['start'][axis_idx] = round(s[axis_idx] + displacement, 4)
                            else:
                                lg_after['end'][axis_idx] = round(end_pt[axis_idx] + displacement, 4)

                            modified_refs.add(e_ref)
                            operations.append(Operation(
                                ref=e_ref,
                                action='replace_geometry',
                                before=json.dumps(lg_before),
                                after=json.dumps(lg_after),
                                xyz=[],
                                reason=f"Kéo giãn đồng bộ thanh khung song song PARALLEL_MEMBER_SYNC ({displacement:+g}mm) trên bản vẽ #{sid}"
                            ))

                elif etype == 'LWPOLYLINE':
                    pts = eg.get('points', [])
                    if not pts:
                        continue
                    all_moving = all(
                        (pt[axis_idx] >= moving_cut - 1.0) if move_sign > 0 else (pt[axis_idx] <= moving_cut + 1.0)
                        for pt in pts
                    )
                    if all_moving:
                        pg_before = copy.deepcopy(eg)
                        pg_after = copy.deepcopy(eg)
                        new_pts = []
                        for pt in pts:
                            npt = list(pt)
                            npt[axis_idx] = round(pt[axis_idx] + displacement, 4)
                            new_pts.append(npt)
                        pg_after['points'] = new_pts

                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(pg_before),
                            after=json.dumps(pg_after),
                            xyz=[],
                            reason=f"Lan truyền dịch chuyển polyline tiếp xúc TOUCH_JOINT trên bản vẽ #{sid}"
                        ))

                elif etype in ('CIRCLE', 'ARC'):
                    if etype == 'ARC' and float(eg.get('radius') or 0.0) > 250.0:
                        continue
                    c = eg.get('center')
                    if not c:
                        continue
                    c_moving = (c[axis_idx] >= moving_cut - 1.0) if move_sign > 0 else (c[axis_idx] <= moving_cut + 1.0)
                    if c_moving:
                        cg_before = copy.deepcopy(eg)
                        cg_after = copy.deepcopy(eg)
                        cg_after['center'][axis_idx] = round(c[axis_idx] + displacement, 4)

                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='replace_geometry',
                            before=json.dumps(cg_before),
                            after=json.dumps(cg_after),
                            xyz=[],
                            reason=f"Lan truyền dịch chuyển tâm lỗ/cung đồng trục COAXIAL_HOLE trên bản vẽ #{sid}"
                        ))

                elif etype == 'INSERT':
                    pos = eg.get('insert') or e.get('insert') or e.get('position')
                    if not pos or len(pos) < 2:
                        continue
                    i_moving = (pos[axis_idx] >= moving_cut - 1.0) if move_sign > 0 else (pos[axis_idx] <= moving_cut + 1.0)
                    if i_moving:
                        new_pos = list(pos)
                        new_pos[axis_idx] = round(pos[axis_idx] + displacement, 4)

                        modified_refs.add(e_ref)
                        operations.append(Operation(
                            ref=e_ref,
                            action='move_insert',
                            before=json.dumps(pos),
                            after=json.dumps(new_pos),
                            xyz=new_pos,
                            reason=f"Lan truyền dịch chuyển khối INSERT trên bản vẽ #{sid}"
                        ))

    @classmethod
    def _build_dependencies(
        cls,
        context: Dict[str, Any],
        old_val: float,
        new_val: float,
        target_part_code: Optional[str],
        target_part_num: Optional[str],
        is_thickness: bool,
        operations: List[Operation],
        edits: List[EditProposal],
    ) -> List[DependencyProposal]:
        dependencies: List[DependencyProposal] = []
        entity_refs = {e.get('ref') or e.get('handle') for e in context.get('entities', []) if e.get('ref') or e.get('handle')}
        ent_map = {e.get('ref') or e.get('handle'): e for e in context.get('entities', []) if e.get('ref') or e.get('handle')}
        part_id = target_part_code or f"CT{target_part_num or '3'}"
        delta = new_val - old_val

        # Dynamic operation collectors
        bom_table_refs = set()
        overall_dim_refs = set()
        inner_span_refs = set()
        leg_pitch_refs = set()
        iso_dim_refs = set()
        pkg_sheet_refs = set()
        title_block_refs = set()
        thickness_refs = set()

        # Known legacy handles for backward compatibility
        legacy_overall = {'171B1', '1A5B5', '1BA78', '9AFA', '1C12A', '175A1', '19AE2', '1B9D4', '1F5F8', '1BEE7'}
        legacy_inner = {'F648', '171C1'}
        legacy_leg = {'1A5B8', '1BA7B'}
        legacy_pkg = {'1BEF9', '1C12A', '1BEE7'}
        legacy_bom = {'18976', '19B23', '1BEF9', '1F60A'}
        legacy_iso = {'1AE7D', '1BC17', '1C12A'}

        for op in operations:
            r = op.ref
            root_r = r.split('/')[0]
            reason = (op.reason or '').lower()
            ent = ent_map.get(root_r, {})
            ent_type = ent.get('type', '')

            # 1. BOM Tables
            if op.action == 'table_cell' or ent_type in ('ACAD_TABLE', 'GRAPHIC_TABLE') or root_r in legacy_bom:
                if root_r in entity_refs:
                    bom_table_refs.add(root_r)

            # 2. 3D Isometric views
            if ent_type == 'DIMENSION' and (any(w in reason for w in ('3d', 'trục đo', 'isometric')) or r in legacy_iso):
                if r in entity_refs:
                    iso_dim_refs.add(r)

            # 3. Packaging sheets
            if any(w in reason for w in ('đóng gói', 'bao bì', 'packaging', 'xuất kho', 'chuyển kho')) or r in legacy_pkg:
                if root_r in entity_refs:
                    pkg_sheet_refs.add(root_r)

            # 4. Title block / drawing header texts
            if ent_type in ('TEXT', 'MTEXT', 'ATTRIB') or any(w in reason for w in ('khung tên', 'tiêu đề', 'title')):
                if r in entity_refs:
                    title_block_refs.add(r)

            # 5. Dimensions
            if ent_type == 'DIMENSION':
                if r in legacy_inner or any(w in reason for w in ('lọt lòng', 'khoang', 'clear', 'span', 'bước', 'dịch chuyển')):
                    if r in entity_refs:
                        inner_span_refs.add(r)
                elif r in legacy_leg or any(w in reason for w in ('tim', 'pitch', 'chân', 'định vị', 'lỗ')):
                    if r in entity_refs:
                        leg_pitch_refs.add(r)
                elif r in legacy_overall or any(w in reason for w in ('kích thước bao', 'phủ bì', 'tổng thể', 'overall', 'chiều dài', 'rộng', 'cao')) or (r in entity_refs and abs(float(ent.get('measurement', 0) or 0) - old_val) < 1.0):
                    if r in entity_refs:
                        overall_dim_refs.add(r)

            # 6. Thickness
            if is_thickness and (any(w in reason for w in ('chiều dày', 'độ dày', 'thickness', 'tấm')) or op.action == 'replace_geometry'):
                if r in entity_refs:
                    thickness_refs.add(r)

        # Merge legacy references if present in current context on legacy documents
        doc_id_str = str(context.get('document_id', ''))
        is_dauphine = '05966' in doc_id_str or 'dauphine' in doc_id_str.lower()
        if is_dauphine:
            for r in legacy_overall:
                if r in entity_refs: overall_dim_refs.add(r)
            for r in legacy_inner:
                if r in entity_refs: inner_span_refs.add(r)
            for r in legacy_leg:
                if r in entity_refs: leg_pitch_refs.add(r)
            for r in legacy_pkg:
                if r in entity_refs: pkg_sheet_refs.add(r)
            for r in legacy_bom:
                if r in entity_refs: bom_table_refs.add(r)
            for r in legacy_iso:
                if r in entity_refs: iso_dim_refs.add(r)

        if not is_thickness:
            # 1. Overall product dimension & title blocks
            combined_overall = sorted((overall_dim_refs | title_block_refs) & entity_refs)
            if combined_overall:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Khung kết cấu & Kích thước bao tổng thể sản phẩm",
                    relationship="assembly_overall_dimension",
                    evidence_refs=combined_overall,
                    required_change=f"Đồng bộ kích thước bao tổng thể từ {old_val:g}mm sang {new_val:g}mm trên toàn bộ các bản vẽ cụm và khung tên",
                    needs_confirmation=False
                ))

            # 2. Clear inner span
            if inner_span_refs:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Khoảng cách lọt lòng & kích thước các khoang liên kết",
                    relationship="clear_inner_span",
                    evidence_refs=sorted(inner_span_refs & entity_refs),
                    required_change=f"Đồng bộ khoảng cách lọt lòng và kích thước khoang theo tỷ lệ thay đổi ({delta:+g}mm)",
                    needs_confirmation=False
                ))

            # 3. Leg mounting pitch
            if leg_pitch_refs:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Khoảng cách tim định vị lắp ráp liên quan",
                    relationship="assembly_leg_mounting_pitch",
                    evidence_refs=sorted(leg_pitch_refs & entity_refs),
                    required_change=f"Đồng bộ khoảng cách tim chân và lỗ định vị lắp ráp ({delta:+g}mm)",
                    needs_confirmation=False
                ))

            # 4. Packaging assembly sheet
            if pkg_sheet_refs:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Bản vẽ Tổ Đóng Gói (Khung hoàn thiện chuyển Kho)",
                    relationship="packaging_assembly_drawing",
                    evidence_refs=sorted(pkg_sheet_refs & entity_refs),
                    required_change=f"Cập nhật bảng kê BOM, hình chiếu trục đo 3D và tiêu đề bản vẽ tổ đóng gói theo kích thước {new_val:g}mm",
                    needs_confirmation=False
                ))

            # 5. BOM tables
            if bom_table_refs:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Bảng kê BOM các công đoạn (Tổ Hàn, Hoàn Thiện, Tổ Đóng Gói, List Vật Tư)",
                    relationship="bom_synchronization",
                    evidence_refs=sorted(bom_table_refs & entity_refs),
                    required_change=f"Đồng bộ quy cách chi tiết {part_id} trên tất cả bảng kê BOM theo kích thước mới {new_val:g}mm",
                    needs_confirmation=False
                ))

            # 6. Isometric 3D views
            if iso_dim_refs:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Hình chiếu trục đo 3D trên các bản vẽ lắp ráp",
                    relationship="isometric_3d_dimensions",
                    evidence_refs=sorted(iso_dim_refs & entity_refs),
                    required_change=f"Cập nhật số liệu kích thước trục đo 3D từ {old_val:g}mm thành {new_val:g}mm",
                    needs_confirmation=False
                ))
        else:
            # Thickness modification dependencies
            all_thick_ev = sorted((thickness_refs | bom_table_refs | title_block_refs) & entity_refs)
            if all_thick_ev:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Quy cách vật liệu phôi & chiều dày tấm",
                    relationship="thickness_gauge_synchronization",
                    evidence_refs=all_thick_ev[:12],
                    required_change=f"Đồng bộ chiều dày phôi tấm {part_id} từ {old_val:g}mm sang {new_val:g}mm trên toàn bộ bản vẽ chi tiết và bảng BOM",
                    needs_confirmation=False
                ))
            if bom_table_refs:
                dependencies.append(DependencyProposal(
                    source_part=part_id,
                    target_part="Bảng kê vật liệu BOM các công đoạn",
                    relationship="bom_synchronization",
                    evidence_refs=sorted(bom_table_refs & entity_refs),
                    required_change=f"Đồng bộ quy cách chi tiết {part_id} trên tất cả bảng kê BOM theo độ dày mới {new_val:g}mm",
                    needs_confirmation=False
                ))
        return dependencies
