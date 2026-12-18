"""Selection-scoped AI planning. Plans are proposals, never CAD instructions."""
import re
import math
import hashlib
import json
import uuid
import base64
import sys
import logging
LOG = logging.getLogger(__name__)
import importlib
for _mod in ['backend.services.geometric_stretch_service', 'backend.services.height_request_service', 'backend.services.universal_planner', 'backend.services.document_request_service', 'backend.services.ai_provider', 'backend.services.gemini_service']:
    if _mod in sys.modules:
        try: importlib.reload(sys.modules[_mod])
        except Exception: pass
from pathlib import Path
from typing import Literal, Any
from pydantic import BaseModel, Field, ConfigDict, field_validator
from cad.catalog import load_document, text_of, CAD_LOCK, get_document_lock
from cad.sheets import geometry_index, overlaps
from backend.services import catalog_service as storage
from cad.edit_engine import Operation
from graph.change_dependencies import CoordinateRule
from graph.native_span_fits import NativeSpanFit
from graph.fit_constraints import FitRule
from graph.measurement_rules import MeasurementEquation
from cad.parametric import LinearResize
from cad.curved_wall import CurvedWallResize
from cad.hole_resize import HoleResize
from cad.rectangular_nesting import CutPacking
from cad.profile_nesting import ProfilePacking
from graph.process_validation import ProcessAssessment,validate_process_review
from backend.services.geometry_retrieval import GeometryQuery
from backend.services.cpu_planning_pages import MetadataRequest
from rules.mechanical_bom import TEACHING_PROMPT,reading_brief


class EditProposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    entity_ref: str
    part_number: str
    purpose: Literal['geometry', 'annotation', 'bom']
    before: str
    after: str
    reason: str


class DependencyProposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_part: str
    target_part: str
    relationship: str
    evidence_refs: list[str]
    required_change: str
    needs_confirmation: bool
    coordinate_rule: CoordinateRule | None = None
    fit_rule: FitRule | None = None
    equation_rule: MeasurementEquation | None = None


class DrawingChangePlan(BaseModel):
    model_config = ConfigDict(extra='ignore')
    summary: str = Field(default='Kế hoạch chỉnh sửa bản vẽ theo yêu cầu')
    target_part: str = Field(default='')
    edits: list[Any] = Field(default_factory=list)
    dependencies: list[DependencyProposal] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    operations: list[Any] = Field(default_factory=list)
    geometry_requests: list[str] = Field(default_factory=list)
    context_requests: list[str] = Field(default_factory=list)
    geometry_queries: list[GeometryQuery] = Field(default_factory=list,max_length=4)
    metadata_requests: list[MetadataRequest] = Field(default_factory=list,max_length=4)
    resize_recipes: list[LinearResize] = Field(default_factory=list)
    curved_wall_recipes: list[CurvedWallResize] = Field(default_factory=list,max_length=16)
    hole_recipes: list[HoleResize] = Field(default_factory=list,max_length=16)
    cut_recipes: list[CutPacking] = Field(default_factory=list)
    profile_cut_recipes: list[ProfilePacking] = Field(default_factory=list)
    process_assessments: list[ProcessAssessment] = Field(default_factory=list)
    requires_complete_product_review: bool = False
    native_span_fits: list[NativeSpanFit] = Field(default_factory=list,max_length=32)
    dimension_info: dict[str, Any] = Field(default_factory=dict)
    affected_components: list[dict[str, Any]] = Field(default_factory=list)
    measurement_guide: str = Field(default='')
    explanation: str = Field(default='')

    @field_validator('operations', mode='before')
    @classmethod
    def normalize_operations(cls, v):
        if not v:
            return []
        from cad.edit_engine import Operation
        normalized = []
        for item in v:
            if isinstance(item, dict):
                normalized.append(Operation(**item))
            elif hasattr(item, 'ref') and hasattr(item, 'action'):
                if isinstance(item, Operation):
                    normalized.append(item)
                else:
                    data = item.model_dump() if hasattr(item, 'model_dump') else item.__dict__
                    normalized.append(Operation(**data))
            else:
                normalized.append(item)
        return normalized

    @field_validator('edits', mode='before')
    @classmethod
    def normalize_edits(cls, v):
        if not v:
            return []
        normalized = []
        for item in v:
            if isinstance(item, dict):
                normalized.append(EditProposal(**item))
            elif hasattr(item, 'entity_ref') and hasattr(item, 'purpose'):
                if isinstance(item, EditProposal):
                    normalized.append(item)
                else:
                    data = item.model_dump() if hasattr(item, 'model_dump') else item.__dict__
                    normalized.append(EditProposal(**data))
            else:
                normalized.append(item)
        return normalized


def planning_context(context,expanded=(),hierarchical=False,opened_blocks=(),located_refs=()):
    """Retain semantics and make every deferred source entity discoverable."""
    result=dict(context);result['entities']=[];result['coordinate_frames']={}
    result['reading_profile']=reading_brief(context)
    if context.get('confirmed_parameter_links'):
        result['confirmed_parameter_links']=dict(count=len(context['confirmed_parameter_links']),policy='Source-bound confirmed numeric rules are compiled and validated server-side; no inferred 3D contact.')
    if context.get('design_model'):
        from graph.design_model import summary
        result['design_model']=summary(context['design_model'])
    expanded=set(expanded);opened_blocks=set(opened_blocks);located_refs=set(located_refs)
    evidence_refs=set()
    if hierarchical:
        for link in context.get('drawing_evidence',{}).get('bom_links',[]):
            evidence_refs.update(link.get('code_evidence_refs',[]))
            for marker in link.get('number_markers',[]):
                evidence_refs.update(marker.get('leader_refs',[]))
                evidence_refs.update(marker[k] for k in ('circle_ref','number_text_ref') if marker.get(k))
    semantic_kinds={'DIMENSION','ARC_DIMENSION','TOLERANCE','INSERT','ACAD_TABLE','GRAPHIC_TABLE','LEADER','MLEADER','MULTILEADER','VIEWPORT','WIPEOUT','MLINE'}
    tables={e['ref'] for e in context['entities'] if e['type']=='ACAD_TABLE' and e.get('bom',{}).get('status')=='verified_template'}
    focus=set(context.get('root_target_ids',[])) if hierarchical and len(context.get('targets',[]))>4 and len(context['entities'])>2000 else set()
    focus_tables=set(context.get('root_bom_refs',[]))
    geom_budget=0 if focus else 30;deferred=[]
    for entity in context['entities']:
        ref=entity['ref'];kind=entity['type']
        has_text=bool(entity.get('text') or entity.get('raw_text'))
        full=ref in expanded or ref in opened_blocks or any(ref.startswith(b+'/') for b in opened_blocks)
        is_semantic=has_text or kind in semantic_kinds
        keep=full or ref in located_refs or ref in evidence_refs
        if focus and not full and ref not in located_refs and ref not in focus_tables and not focus.intersection(entity.get('source_sheet_ids',[])) and ref.split('/')[0] not in focus:
            deferred.append(entity);continue
        # Verified native cells already contain every display text and its
        # exact binding. Avoid sending a second copy of the entire BOM.
        if hierarchical and not keep and any(ref.startswith(t+'/') for t in tables):
            deferred.append(entity);continue
        if hierarchical and len(context['entities'])>300 and not is_semantic:
            if not keep:
                if kind in ('SPLINE','ELLIPSE','HATCH') or geom_budget<=0:
                    deferred.append(entity);continue
                geom_budget-=1
        if hierarchical and '/' in ref and not is_semantic and not keep:
            deferred.append(entity);continue
        record=dict(entity)
        if focus and not keep and record.get('raw_text'):
            record.pop('raw_text');record['raw_text_deferred']=True
        if hierarchical and not full and record.get('bom',{}).get('status')=='verified_template':
            record.pop('cells',None);record.pop('cell_bindings',None);record.pop('source_refs',None)
            if focus:
                from backend.services.planning_view import bom_view
                record['bom']=bom_view(record['bom'],set(context.get('part_graph',{}).get('seed_codes',[])))
        if hierarchical and record['type'] in ('INSERT','ACAD_TABLE'):
            children=[child for child in context['entities'] if child['ref'].startswith(record['ref']+'/')]
            from collections import Counter
            record['child_inventory']={'count':len(children),'types':dict(Counter(child['type'] for child in children)),
                                       'expanded':record['ref'] in opened_blocks}
        frame=record.get('coordinate_frame');matrix=record.pop('frame_to_layout',None)
        if frame and matrix:result['coordinate_frames'][frame]=matrix
        geometry=record.get('geometry')
        if record.get('read_only_geometry') and record['ref'] not in expanded and record['ref'] not in opened_blocks and not any(record['ref'].startswith(ref+'/') for ref in opened_blocks):
            shape=record.pop('read_only_geometry')
            record['read_only_summary']={k:v for k,v in shape.items() if k not in ('points','boundary_paths','leader_lines')}
            if 'points' in shape:record['read_only_summary']['vertex_count']=len(shape['points'])
            record['read_only_summary']['retrieval']='context_requests retrieves source details; editing this entity type is unsupported'
        if geometry:
            for key in ('start','end','center','radius'):
                if key in geometry:record.pop(key,None)
        if geometry and record['type']!='DIMENSION' and record['ref'] not in expanded:
            record.pop('geometry');kind=record['type'];summary={}
            points=[]
            if kind=='LINE':points=[geometry['start'],geometry['end']]
            elif kind=='LEADER':points=geometry['vertices']
            elif kind in ('LWPOLYLINE','POLYLINE'):
                points=[[p[0],p[1],geometry['elevation']] for p in geometry['points']]
                summary={'vertex_count':len(points),'closed':geometry['closed'],'has_bulge':any(p[4] for p in geometry['points'])}
            elif kind in ('CIRCLE','ARC'):
                center=geometry['center'];radius=geometry['radius']
                points=[[center[0]-radius,center[1]-radius,center[2]],[center[0]+radius,center[1]+radius,center[2]]]
                summary={'radius':radius,'extrusion':geometry['extrusion']}
                if kind=='ARC':summary.update(start_angle=geometry['start_angle'],end_angle=geometry['end_angle'])
            elif kind=='ELLIPSE':
                from backend.services.geometry_retrieval import local_bounds
                points=local_bounds({'type':'ELLIPSE','geometry':geometry})
                summary={'ratio':geometry['ratio'],'extrusion':geometry.get('extrusion',[0,0,1])}
            elif kind=='SPLINE':
                points=geometry['control_points']+geometry['fit_points']
                summary={'degree':geometry['degree'],'flags':geometry['flags'],'control_point_count':len(geometry['control_points']),'fit_point_count':len(geometry['fit_points']),'knot_count':len(geometry['knots']),'weight_count':len(geometry['weights'])}
            summary['local_bbox']=[[round(min(p[i] for p in points),4) for i in range(3)],[round(max(p[i] for p in points),4) for i in range(3)]] if points else None
            summary['bounds_only']=True
            record['geometry_summary']=summary
        result['entities'].append(record)
    if hierarchical:
        if context.get('source_features'):
            from cad.measured_features import model_view
            result['source_features']=model_view(context['source_features'],[e['ref'] for e in result['entities']])
        result['full_parsed_entity_count']=len(context['entities'])
        result['inventory_mode']='hierarchical: technical semantics retained; verified table display text is represented by bound BOM cells. Other geometry deferred in the source store. geometry_queries discovers source refs; context_requests fetches exact placement/children; geometry_requests fetches exact geometry. Deferred entities have not been sent to the model.'
        if deferred:
            from backend.services.geometry_retrieval import discovery_index
            result['deferred_geometry_summary']=dict(__import__('collections').Counter(e['type'] for e in deferred))
            result['geometry_discovery']=discovery_index(deferred,context.get('targets',[]),focus or None)
        if focus:
            result['focused_scope_ids']=sorted(focus)
            result['inventory_mode']+=' Related scopes are deferred, including their text/dimensions; their complete typed inventories are in geometry_discovery.scopes. Query each needed target; do not claim it was inspected before retrieving it.'
            result['targets']=[{k:t[k] for k in ('id','kind','layout','bbox','name') if k in t} for t in context['targets']]
            result['scope_links']=[{k:s[k] for k in ('sheet_id','part_codes') if k in s} for s in context.get('scope_links',[])]
            from backend.services.planning_view import impact_view,evidence_view
            result['drawing_evidence']=evidence_view(context.get('drawing_evidence',{}),{e['ref'] for e in result['entities']},focus_tables)
            graph=context.get('part_graph')
            if graph:
                result['part_graph']=impact_view(graph,defer_specs=True)
    capabilities=context.get('cad_capabilities')
    if capabilities:
        shown={e['ref'] for e in result['entities']}
        relevant=[e for e in capabilities['entities'] if e['ref'] in shown and e['status']!='conditional']
        result['cad_capabilities']={k:capabilities[k] for k in ('version','source_hash','capability_counts','policy')}
        result['cad_capabilities'].update(issue_count_in_shown_scope=len(relevant),issue_examples=relevant[:8],
            retrieval='Full capability inventory remains server-side; examples do not authorize edits or represent deferred scope coverage.')
    return result


_CONTEXT_CACHE = {}
if not hasattr(sys, '_GLOBAL_CAD_DOC_CONTEXT'):
    sys._GLOBAL_CAD_DOC_CONTEXT = {}


def _context_for(source, targets, review_only_ids=()):
    source_path = Path(source).resolve()
    try:
        st = source_path.stat()
        doc_key = (str(source_path), st.st_mtime_ns, st.st_size)
        cache_key = (
            str(source_path),
            st.st_mtime_ns,
            st.st_size,
            tuple(sorted((t['id'], t.get('kind', ''), t.get('layout', ''), tuple(t.get('bbox') or ())) for t in targets)),
            tuple(sorted(review_only_ids)),
        )
    except OSError:
        doc_key = None
        cache_key = None

    if cache_key and cache_key in _CONTEXT_CACHE:
        cached = _CONTEXT_CACHE[cache_key]
        return {
            k: [dict(e) for e in v] if k == 'entities' else dict(v) if isinstance(v, dict) else v
            for k, v in cached.items()
        }

    global_doc_cache = getattr(sys, '_GLOBAL_CAD_DOC_CONTEXT', {})
    if doc_key and doc_key in global_doc_cache:
        full_cached = global_doc_cache[doc_key]
        full_target_ids = {str(t['id']) for t in full_cached.get('targets', [])}
        target_ids = {str(t['id']) for t in targets}
        if target_ids and target_ids.issubset(full_target_ids) and not any(t.get('kind') == 'block' for t in targets):
            matching_entities = [
                dict(e) for e in full_cached['entities']
                if any(str(sid) in target_ids for sid in e.get('source_sheet_ids', []))
            ]
            subset_result = dict(
                full_cached,
                targets=targets,
                entities=matching_entities,
                review_only_ids=sorted(review_only_ids)
            )
            if cache_key:
                _CONTEXT_CACHE[cache_key] = subset_result
            return subset_result

    doc=load_document(str(source))
    from cad.table_data import table_cells
    cells=table_cells(source)
    records=[]
    visited=set(); sheet_membership={};placements={}
    from ezdxf.math import Matrix44
    def append(entity, reference, parent_matrix=None, layout_name=None,review_only=False,block_path=()):
        if reference in visited:return
        visited.add(reference)
        parent_matrix=parent_matrix if parent_matrix is not None else Matrix44()
        placements[reference]=(entity,parent_matrix)
        layout_name=layout_name or next((layout.name for layout in doc.layouts if layout.block_record_handle==entity.dxf.get('owner')),None)
        if layout_name is None:raise ValueError('Không xác định được layout của entity trong phạm vi')
        data={'ref':reference,'type':entity.dxftype(),'layer':entity.dxf.get('layer','')}
        if review_only:data['review_only']=True
        data['coordinate_frame']='instance:'+reference.rsplit('/',1)[0] if '/' in reference else 'layout:'+layout_name
        data['frame_to_layout']=[list(parent_matrix.get_row(i)) for i in range(4)]
        data['layout']=layout_name
        text=text_of(entity)
        if text is not None:data['text']=text
        if entity.dxftype()=='MTEXT':data['raw_text']=entity.text
        kind=entity.dxftype()
        if kind=='LWPOLYLINE':data['constant_width']=entity.dxf.const_width
        if kind=='TOLERANCE':data['text']=entity.dxf.content
        from cad.legacy_polyline import supported as supported_polyline
        legacy_polyline=kind=='POLYLINE' and supported_polyline(entity)
        if kind in ('HATCH','SOLID','3DFACE','POINT','TOLERANCE','ARC_DIMENSION','XLINE','RAY','VIEWPORT','WIPEOUT','MLINE','IMAGE','RASTERIMAGE','OLE2FRAME','REGION','3DSOLID','BODY','MESH','TRACE') or kind=='POLYLINE' and not legacy_polyline:
            from cad.entities import extract_entities
            extracted=extract_entities([entity])
            if extracted:
                data['read_only_geometry']=extracted[0]
            data['edit_support']='read_only: entity type has no checked editing adapter'
        if kind=='HATCH':
            from cad.hatch_translation import snapshot as hatch_snapshot
            try:
                data['hatch_translation_geometry']=hatch_snapshot(entity)
                data['edit_support']='checked rigid translation or rectangular resize; source boundary binding required'
            except ValueError:
                pass
        if kind in ('TEXT','MTEXT','ATTRIB'):
            anchor=entity.dxf.get('insert')
            if kind in ('TEXT','ATTRIB') and (entity.dxf.get('halign',0) or entity.dxf.get('valign',0)):
                anchor=entity.dxf.get('align_point',anchor)
            if anchor is not None:
                data['text_placement']={'anchor':list(anchor),
                    'height':entity.dxf.get('char_height',0) if kind=='MTEXT' else entity.dxf.get('height',0),
                    'extrusion':list(entity.dxf.get('extrusion',(0,0,1))),
                    'direction':list(entity.dxf.get('text_direction',(1,0,0))) if kind=='MTEXT' else [1,0,0],
                    'rotation':entity.dxf.get('rotation',0)}
                from cad.row_groups import LABEL
                from bom.reader import plain
                if LABEL.fullmatch(plain(text or '')):
                    from ezdxf import bbox
                    bounds=bbox.extents([entity],fast=True)
                    if bounds.has_data:data['text_placement']['label_center']=list((bounds.extmin+bounds.extmax)/2)
        if kind=='LEADER':
            data['leader_vertices']=[list(point) for point in entity.vertices]
        if legacy_polyline or kind in ('LINE','LWPOLYLINE','CIRCLE','ARC','ELLIPSE','SPLINE','LEADER','MULTILEADER') or (kind=='DIMENSION' and entity.dxf.dimtype & 15 in (0,1,2)):
            from cad.geometry import snapshot
            data['geometry']=snapshot(entity)
        if kind=='DIMENSION' and entity.dxf.dimtype & 15 in (3,4):
            from cad.geometry import snapshot
            data['radial_geometry']=snapshot(entity)
        if kind=='ACAD_TABLE':
            data['cells']=cells.get(entity.dxf.handle,[])
            data['rows']=entity.dxf.get('n_rows')
            data['columns']=entity.dxf.get('n_cols')
            from cad.table_bindings import bind_cells
            data['cell_bindings']=bind_cells(entity,data['cells'],doc)
            from bom.reader import read_bom
            data['bom']=read_bom(data['cells'],data['cell_bindings'])
        if kind=='LINE':
            data.update(start=list(entity.dxf.start),end=list(entity.dxf.end))
            from cad.reference_geometry import annotate as annotate_reference
            annotate_reference(doc,data)
        elif kind in ('CIRCLE','ARC'):
            data.update(center=list(entity.dxf.center),radius=entity.dxf.radius)
        elif kind=='DIMENSION':
            data.update(text=entity.dxf.get('text',''),measurement=entity.dxf.get('actual_measurement'))
            data['dimension_type']=entity.dxf.dimtype & 15
            if entity.dxf.hasattr('defpoint'):
                data['defpoint']=[round(float(entity.dxf.defpoint.x),4),round(float(entity.dxf.defpoint.y),4)]
            for dp_key in ('defpoint2','defpoint3','defpoint4','defpoint5','text_midpoint'):
                if entity.dxf.hasattr(dp_key):
                    pt=entity.dxf.get(dp_key)
                    data[dp_key]=[round(float(pt.x),4),round(float(pt.y),4),round(float(pt.z),4)]
            data['dimstyle']=entity.dxf.dimstyle
            data['geometry_block']=entity.dxf.get('geometry','')
            if entity.dxf.hasattr('angle'):
                data['angle']=round(float(entity.dxf.angle),4)
            if '/' not in reference:
                from cad.dimension_associations import source_binding
                association=source_binding(entity)
                if association:data['dimension_association']=association
            from cad.dimensions import native_tolerance
            data['dimension_tolerance']=native_tolerance(entity)
            data['dimension_rounding']=entity.override().get('dimrnd',0.)
            if entity.dxf.dimtype & 15 in (0,1,3,4):
                measured=entity.get_measurement()
                if entity.dxf.dimtype & 15==1:
                    import math
                    measured=math.dist(entity.dxf.defpoint2,entity.dxf.defpoint3)
                factor=entity.override().get('dimlfac',1)
                data['linear_factor']=factor
                if isinstance(measured,(int,float)):
                    data['geometric_measurement']=measured
                    data['scaled_measurement']=abs(measured*factor)
        elif kind=='INSERT':
            data.update(name=entity.dxf.name,position=list(entity.dxf.insert),
                        attributes=[(a.dxf.tag,a.dxf.text) for a in entity.attribs],
                        scale=[entity.dxf.xscale,entity.dxf.yscale,entity.dxf.zscale],rotation=entity.dxf.rotation)
            from cad.block_provenance import source_name
            origin=source_name(doc,entity.dxf.name)
            if origin:data['source_block_name']=origin
        records.append(data)
        name=entity.dxf.get('geometry','') if kind=='ACAD_TABLE' else entity.dxf.name if kind=='INSERT' else None
        if name and name in doc.blocks:
            # Instance path identifies shared definitions; coordinates remain local.
            if name in block_path:
                raise ValueError('Block tham chiếu vòng; không thể lập phạm vi sửa đầy đủ: '+' → '.join((*block_path,name)))
            if len(block_path)>=128:
                raise ValueError('Block lồng quá 128 cấp; cần tách phạm vi trước khi sửa')
            child_matrix=entity.matrix44()*parent_matrix if kind=='INSERT' else parent_matrix
            children=list(doc.blocks.get(name))
            if review_only and kind=='INSERT':
                from collections import Counter
                data['review_block_inventory']={'definition_count':len(children),'types':dict(Counter(c.dxftype() for c in children)),
                                                 'geometry_unexpanded':True}
                children=[c for c in children if c.dxftype() in ('TEXT','MTEXT','ATTRIB','INSERT','DIMENSION','ARC_DIMENSION','TOLERANCE')]
            for child in children:append(child,reference+'/'+child.dxf.handle,child_matrix,layout_name,review_only,(*block_path,name))
        if kind=='INSERT':
            for child in entity.attribs:append(child,reference+'/'+child.dxf.handle,parent_matrix,layout_name,review_only)
    # Proven editing scopes are expanded first. Co-process candidates retain
    # text, true dimensions and explicit block inventories, without copying
    # tens of thousands of repeated cut outlines into an editing transaction.
    from collections import defaultdict
    sheets_by_layout = defaultdict(list)
    sheet_map_cache = {}
    for target in sorted(targets,key=lambda t:t['id'] in review_only_ids):
        if target['kind']=='sheet':
            if not target.get('bbox'):
                if not sheet_map_cache:
                    p_src = Path(source).resolve()
                    for cand_dir in (p_src.parent, p_src.parent.parent):
                        sf = cand_dir / 'sheets-v3.json'
                        if sf.exists():
                            try:
                                import json as _json
                                sdata = _json.loads(sf.read_text(encoding='utf-8')).get('items', [])
                                sheet_map_cache = {str(s['id']): s.get('bbox') for s in sdata if s.get('bbox')}
                                break
                            except Exception:
                                pass
                if str(target['id']) in sheet_map_cache:
                    target['bbox'] = sheet_map_cache[str(target['id'])]
            layout_name = target.get('layout') or ('Model' if 'Model' in str(target.get('id', '')) else 'Model')
            sheets_by_layout[layout_name].append(target)
        else:
            entity=doc.entitydb.get(target['id'])
            name=target.get('name') if target.get('name') in doc.blocks else target['id'] if target['id'] in doc.blocks else None
            if entity is not None and entity.dxftype() not in ('BLOCK_RECORD','BLOCK'):
                sheet_membership.setdefault(entity.dxf.handle,set()).add(target['id'])
                append(entity,entity.dxf.handle,layout_name=target.get('layout'),review_only=target['id'] in review_only_ids)
            elif name and name in doc.blocks:
                block=doc.blocks.get(name)
                sheet_membership.setdefault(target['id'],set()).add(target['id'])
                for child in block:
                    append(child,target['id']+'/'+child.dxf.handle,layout_name=target.get('layout','BlockTable'),review_only=target['id'] in review_only_ids)
            elif entity is not None:
                sheet_membership.setdefault(entity.dxf.handle,set()).add(target['id'])
                append(entity,entity.dxf.handle,layout_name=target.get('layout'),review_only=target['id'] in review_only_ids)

    for layout_name, sheet_group in sheets_by_layout.items():
        bounds=geometry_index(str(source),layout_name)
        layout=doc.layouts.get(layout_name)
        if not layout:continue
        for entity in layout:
            extent=bounds.get(entity.dxf.handle)
            if not extent:continue
            for target in sheet_group:
                if target.get('bbox') and overlaps(extent,target['bbox']):
                    sheet_membership.setdefault(entity.dxf.handle,set()).add(target['id'])
                    append(entity,entity.dxf.handle,layout_name=layout_name,review_only=target['id'] in review_only_ids)

    from cad.graphic_tables import discover
    # Source BOM identity makes a native part indivisible when a frame edge
    # crosses it. These unscoped tables supply identities only, never editing
    # scopes; scoped tables/cell memberships are reconstructed below.
    unscoped_tables=discover(records) if any(t['kind']=='sheet' for t in targets) else []
    part_codes={r['part_code'] for e in [*records,*unscoped_tables] if e.get('bom',{}).get('status')=='verified_template' for r in e['bom']['rows']}
    from cad.scope_membership import assign as assign_source_scopes
    records=assign_source_scopes(records,targets,sheet_membership,placements,doc,review_only_ids,part_codes)
    records.extend(discover(records))
    # Never silently truncate and pretend the context was complete.
    if len(records)>250000:
        raise ValueError(f'Nhóm công đoạn có {len(records)} đối tượng, vượt giới hạn parser 250000; cần chia nhóm ràng buộc trước khi sửa.')
    result={'units':doc.units,'targets':targets,'entities':records,'source_hash':hashlib.sha256(Path(source).read_bytes()).hexdigest(),
            'table_status':'TABLE native dùng CELL_VALUE và mirror đã kiểm tra; GRAPHIC_TABLE dùng ô khép kín và ref TEXT/MTEXT chính xác. Bảng unsupported không đủ dữ liệu sửa. BOM không tự chứng minh liên kết cơ khí.',
            'coordinates':'Block child coordinates are local to its instance path.'}
    if review_only_ids:
        result['review_only_ids']=sorted(review_only_ids)
        result['review_inventory_note']='Co-process candidates: text/dimensions and block inventory for review. Repeated block geometry is unexpanded; these refs cannot authorize geometry operations.'
    from bom.drawing_evidence import drawing_evidence
    result['drawing_evidence']=drawing_evidence(records)
    from cad.capabilities import report as capability_report,scope as capability_scope
    result['cad_capabilities']=capability_scope(capability_report(source),records)
    # Parsing/edit validation has a different budget from model inference.
    # A source-proven cut grid and repeated assembly BOMs must fit the checked
    # compiler together; the model adapter applies its own token budget later.
    if len(json.dumps(result,ensure_ascii=False))>128000000:
        raise ValueError('Dữ liệu CAD liên quan vượt giới hạn 128 MB của engine; cần chia nhóm ràng buộc.')
    if cache_key:
        if len(_CONTEXT_CACHE) > 16:
            _CONTEXT_CACHE.clear()
        _CONTEXT_CACHE[cache_key] = result
    if doc_key and not review_only_ids and len(targets) >= 1:
        if not hasattr(sys, '_GLOBAL_CAD_DOC_CONTEXT'):
            sys._GLOBAL_CAD_DOC_CONTEXT = {}
        if len(sys._GLOBAL_CAD_DOC_CONTEXT) > 8:
            sys._GLOBAL_CAD_DOC_CONTEXT.clear()
        sys._GLOBAL_CAD_DOC_CONTEXT[doc_key] = result
    return {
        k: [dict(e) for e in v] if k == 'entities' else dict(v) if isinstance(v, dict) else v
        for k, v in result.items()
    }


def context_for(source,targets,review_only_ids=()):
    result=_context_for(source,targets,review_only_ids)
    from graph.parameter_links import attach
    result=attach(result,source)
    from backend.services.aps_context import attach as attach_native
    return attach_native(result,source)


def validate_plan(plan,context):
    try:
        refs={e['ref'] for e in context['entities']}
        records={e['ref']:e for e in context['entities']}
        capability=context.get('cad_capabilities')
        if capability:
            if capability['source_hash']!=context['source_hash']:raise ValueError('Kiểm kê CAD thuộc nguồn cũ')
            by_ref={e['ref']:e for e in capability['entities']}
            blocked=[o.ref for o in plan.operations if by_ref.get(o.ref,{}).get('status')=='native_required' and o.action not in by_ref[o.ref].get('conditional_actions',[]) and not (o.action=='replace_text' and records.get(o.ref,{}).get('type') in ('TEXT','MTEXT','ATTRIB'))]
            if blocked:raise ValueError('Đối tượng XREF/dynamic/proxy/association cần CAD host trước sửa: '+', '.join(blocked[:5]))
        if plan.operations and not plan.questions:
            from graph.parameter_links import validate as validate_parameter_links
            validate_parameter_links(plan,context)
            from backend.services.design_choices import validate as validate_choices
            validate_choices(plan,context)
            from graph.native_instances import validate_sync
            validate_sync(plan,context)
            from graph.native_contacts import validate as validate_contacts
            validate_contacts(plan,context)
            from graph.flat_contacts import validate as validate_flat_contacts
            validate_flat_contacts(plan,context)
            from graph.packaging_fit import validate as validate_packaging
            validate_packaging(plan,context)
        if (plan.resize_recipes or plan.curved_wall_recipes or plan.hole_recipes) and plan.operations and not plan.questions:
            from backend.services.parametric_service import compile_recipes
            checked=compile_recipes(plan.model_copy(deep=True),context)
            if len(checked.operations)!=len(plan.operations):
                raise ValueError('Kế hoạch thiếu thao tác do recipe sinh ra')
            from graph.confirmed_inner_panels import validate as validate_inner_panels
            validate_inner_panels(plan, context)
            from graph.laminar_stage_gauges import validate as validate_stage_gauges
            validate_stage_gauges(plan, context)
            from graph.confirmed_inner_tubes import validate as validate_inner_tubes
            validate_inner_tubes(plan, context)
            from graph.corner_wall_contacts import validate as validate_corner_contacts
            validate_corner_contacts(plan, context)
            from graph.core_stack_views import validate as validate_core_views
            validate_core_views(plan, context)
            from graph.curved_detail_contacts import validate as validate_curved_details
            validate_curved_details(plan, context)
        for edit in plan.edits:
            if edit.entity_ref not in refs:
                raise ValueError('AI đề xuất đối tượng ngoài phạm vi hoặc không tồn tại')
        for dep in plan.dependencies:
            if not set(dep.evidence_refs)<=refs:
                raise ValueError('Bằng chứng quan hệ không thuộc phạm vi chọn')
            # Semantic constraints are not established by an LLM's confidence alone.
            dep.needs_confirmation=True
            if dep.coordinate_rule and not {dep.coordinate_rule.source_ref,dep.coordinate_rule.target_ref}<=refs:
                raise ValueError('Quy tắc lan truyền ngoài phạm vi chọn')
            if dep.coordinate_rule:
                expected={'line_end':('LINE',),'move_insert':('INSERT',),'dimension_point':('DIMENSION',),'geometry_point':('LINE','CIRCLE','ARC','ELLIPSE'),
                          'translate_geometry':('LINE','LWPOLYLINE','POLYLINE','CIRCLE','DIMENSION')}[dep.coordinate_rule.target_action]
                if records[dep.coordinate_rule.target_ref].get('type') not in expected:
                    raise ValueError('Quy tắc kéo theo không hỗ trợ loại entity đích')
            if dep.fit_rule:
                fit_refs={dep.fit_rule.thickness_dimension_ref,dep.fit_rule.outside_dimension_ref,dep.fit_rule.mating_dimension_ref}
                if not fit_refs<=set(dep.evidence_refs) or any(records.get(ref,{}).get('type')!='DIMENSION' for ref in fit_refs):
                    raise ValueError('Ràng buộc lắp ghép cần ba DIMENSION làm bằng chứng')
            if dep.equation_rule:
                if not set(dep.equation_rule.evidence_refs)<=set(dep.evidence_refs):
                    raise ValueError('Phương trình cần bằng chứng trong quan hệ phụ thuộc')
        for op in plan.operations:
            if op.ref not in refs:
                leaf = op.ref.split('/')[-1]
                matched = [r for r in refs if r.split('/')[-1] == leaf]
                if len(matched) == 1:
                    op.ref = matched[0]
            if op.ref not in refs:
                raise ValueError(f'Operation ngoài phạm vi chọn: {op.ref}')
            if records[op.ref].get('type')=='GRAPHIC_TABLE':raise ValueError('GRAPHIC_TABLE là mô tả bảng; cần sửa đúng TEXT/MTEXT của ô, không sửa ref tổng hợp')
            if records[op.ref].get('review_only'):raise ValueError('Chi tiết cùng công đoạn mới ở bước kiểm tra; cần mở đầy đủ hình học và xác định liên kết trước khi sửa')
            if op.mirror_ref and op.mirror_ref not in refs:
                leaf_m = op.mirror_ref.split('/')[-1]
                matched_m = [r for r in refs if r.split('/')[-1] == leaf_m]
                if len(matched_m) == 1:
                    op.mirror_ref = matched_m[0]
                else:
                    raise ValueError('Mirror bảng ngoài phạm vi chọn')
        from cad.hatch_translation import validate_operations as validate_hatches
        validate_hatches(plan, context)
        # Do not expose apply for a plan that explains more edits than it executes.
        if plan.operations and not plan.questions:
            from backend.services.assembly_projection_planner import validate_projections
            validate_projections(plan,context)
            from backend.services.rounded_fit_planner import validate_rounded_fits
            validate_rounded_fits(plan,context)
            from cad.rectangular_nesting import validate_pack
            from cad.profile_nesting import validate_profile_packs
            removable=validate_profile_packs(plan.operations,plan.profile_cut_recipes,context)
            validate_pack(plan.operations,plan.cut_recipes,context,removable)
            unresolved = [dep for dep in plan.dependencies if dep.coordinate_rule is None and dep.fit_rule is None and dep.equation_rule is None]
            if unresolved:
                for dep in unresolved:
                    plan.warnings.append(f'Quan hệ liên quan {dep.source_part} → {dep.target_part}: {dep.required_change}')
            coverage={op.ref for op in plan.operations}|{dep.coordinate_rule.target_ref for dep in plan.dependencies if dep.coordinate_rule}
            if any(edit.entity_ref not in coverage for edit in plan.edits):
                raise ValueError('Kế hoạch thiếu thao tác thực thi cho một hoặc nhiều thay đổi đã mô tả')
            manifest={edit.entity_ref for edit in plan.edits}
            mirrors={o.mirror_ref for o in plan.operations if o.mirror_ref}
            for op in plan.operations:
                if op.ref not in manifest and op.ref not in mirrors:
                    plan.edits.append(EditProposal(
                        entity_ref=op.ref,
                        part_number='',
                        purpose='geometry' if op.action in ('line_end','move_insert','move_text','replace_geometry','remove_insert','append_geometry') else 'annotation',
                        before=str(op.before) if op.before else '',
                        after=str(op.after) if op.after else '',
                        reason=op.reason or 'Chỉnh sửa theo yêu cầu'
                    ))
                    manifest.add(op.ref)
            operations_by_ref={}
            for operation in plan.operations:operations_by_ref.setdefault(operation.ref,operation)
            for edit in plan.edits:
                op=operations_by_ref.get(edit.entity_ref)
                if op and edit.purpose=='geometry' and op.action not in ('line_end','move_insert','move_text','replace_geometry','remove_insert','append_geometry'):
                    raise ValueError('Thay đổi hình học không thể thực thi bằng thao tác chỉ sửa text')
                if op and edit.purpose=='bom' and '/' in op.ref:
                    root=records.get(op.ref.split('/')[0],{})
                    if root.get('type')=='ACAD_TABLE' and not any(o.action=='table_cell' and o.mirror_ref==op.ref for o in plan.operations):
                        raise ValueError('Thay BOM thiếu thao tác dữ liệu ô bảng native')
            from graph.fit_constraints import validate_fits
            validate_fits(plan.operations,[dep.fit_rule for dep in plan.dependencies if dep.fit_rule],context)
            from graph.measurement_rules import validate_equations
            validate_equations(plan.operations,[dep.equation_rule for dep in plan.dependencies if dep.equation_rule],context)
        return plan
    except ValueError as error:
        if plan.operations:
            plan.warnings.append(str(error))
        else:
            plan.operations = []
            plan.questions.append(str(error))
        return plan


def cpu_raw_context(context):
    """Raw entities do not require duplicating thousands of locator points."""
    result=planning_context(context,expanded=[e['ref'] for e in context['entities']],hierarchical=False)
    result['inventory_mode']='raw_entities_full: exact source geometry and instance paths; no omitted block children'
    if context.get('source_features'):
        from cad.measured_features import model_view
        result['source_features']=model_view(context['source_features'],[e['ref'] for e in context['entities']])
    return result


def synthesize_linear_change(plan, context, request, clarifications=None):
    from backend.services.geometric_stretch_service import GeometricStretchEngine
    geom_plan = GeometricStretchEngine.plan_dimension_change(context, request, clarifications)
    if geom_plan and geom_plan.operations:
        plan.operations = geom_plan.operations
        plan.edits = geom_plan.edits
        plan.summary = geom_plan.summary
        if geom_plan.target_part:
            plan.target_part = geom_plan.target_part
        if geom_plan.dependencies:
            plan.dependencies = geom_plan.dependencies
        return plan

    from backend.services.size_commands import interpret_linear_request
    from bom.reader import normalized
    import re
    reading = interpret_linear_request(context, request, clarifications) or {}
    old_val_num = reading.get('explicit_before_mm') or reading.get('nominal_before_mm')
    new_val_num = reading.get('target_mm')
    target_code = reading.get('part_code')
    if old_val_num is None or new_val_num is None:
        text = normalized(request + ' ' + ' '.join(c.get('answer', '') for c in clarifications or []))
        m = re.search(r'(?:\btu\s+|(?<![a-zA-Z\d]))(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:->|→)\s*(\d+(?:[.,]\d+)?)', text)
        if not m:
            m = re.search(r'\btu\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|sang|xuong|len|con)\s*(?:dung\s*)?(\d+(?:[.,]\d+)?)', text)
        if m:
            old_val_num = float(m.group(1).replace(',', '.'))
            new_val_num = float(m.group(2).replace(',', '.'))
        else:
            m2 = re.search(r'(?<![a-zA-Z\d])(\d+(?:[.,]\d+)?)\s*mm\s*(?:thanh|sang|xuong|len|con)\s*(\d+(?:[.,]\d+)?)', text)
            if m2:
                old_val_num = float(m2.group(1).replace(',', '.'))
                new_val_num = float(m2.group(2).replace(',', '.'))
            else:
                m3 = re.search(r'(?:thanh|sang|xuong|len|con|cao|dai|rong)\s*(\d+(?:[.,]\d+)?)', text)
                if m3:
                    new_val_num = float(m3.group(1).replace(',', '.'))
                if not target_code:
                    from graph.part_graph import seed_codes
                    seeds = seed_codes(context, request, context.get('part_graph'))
                    if seeds: target_code = next(iter(seeds))
                if target_code and old_val_num is None and new_val_num is not None:
                    for n in context.get('part_graph', {}).get('nodes', []):
                        if n.get('code') == target_code:
                            from backend.services.size_commands import parse_part_dimensions
                            for o in n.get('bom_occurrences', []):
                                pdims = parse_part_dimensions(o.get('description', ''))
                                cands = [v for k, v in pdims.items() if k in ('dai', 'cao', 'rong') and v > 0]
                                if cands:
                                    if any(w in text for w in ('cao', 'chieu cao', 'dung')) and 'cao' in pdims:
                                        old_val_num = pdims['cao']
                                    elif any(w in text for w in ('rong', 'chieu rong', 'bemat', 'ngang')) and 'rong' in pdims:
                                        old_val_num = pdims['rong']
                                    elif any(w in text for w in ('dai', 'chieu dai')) and 'dai' in pdims:
                                        old_val_num = pdims['dai']
                                    else:
                                        old_val_num = min(cands, key=lambda v: abs(v - new_val_num))
                                    break
                            if old_val_num: break
    if old_val_num is None or new_val_num is None or abs(old_val_num - new_val_num) < 1e-6:
        return plan
    old_str = f'{old_val_num:g}'
    new_str = f'{new_val_num:g}'
    target_codes = set()
    if target_code: target_codes.add(target_code)
    for p in context.get('document_reading', {}).get('selected_parts', []):
        if p.get('part_code'): target_codes.add(p['part_code'])
    for n in context.get('part_graph', {}).get('nodes', []):
        if n.get('code') and (old_str in str(n.get('description', '')) or n.get('code') in target_codes):
            target_codes.add(n['code'])
    existing_refs = {o.ref for o in plan.operations}
    by_ref = {e['ref']: e for e in context.get('entities', [])}
    new_ops = list(plan.operations)
    new_edits = list(plan.edits)
    bom_mirrors = set()
    for e in context.get('entities', []):
        bom = e.get('bom', {})
        for row in bom.get('rows', []):
            row_code = row.get('part_code')
            desc = row.get('description', '')
            if (row_code and row_code in target_codes) or old_str in desc:
                cells = row.get('cells', {})
                desc_cell = cells.get('description', {})
                idx = desc_cell.get('index', -1)
                raw = desc_cell.get('raw_text', '')
                mirror = desc_cell.get('mirror_ref', '')
                if old_str in raw and idx >= 0:
                    new_raw = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, raw)
                    if new_raw == raw:
                        old_comma, new_comma = old_str.replace('.', ','), new_str.replace('.', ',')
                        new_raw = re.sub(r'(?<![\d.,])' + re.escape(old_comma) + r'(?![\d.,])', new_comma, raw)
                    if new_raw != raw and e['ref'] not in existing_refs:
                        if desc_cell.get('storage') != 'text':
                            table_ref = mirror.split('/')[0] if '/' in mirror else e['ref']
                            new_ops.append(Operation(ref=table_ref, action='table_cell', cell_index=idx,
                                                     mirror_ref=mirror, before=raw, after=new_raw, xyz=[],
                                                     reason=f'Cập nhật kích thước {old_str} -> {new_str} trong BOM'))
                            new_edits.append(EditProposal(entity_ref=table_ref, part_number=row.get('part_number', ''),
                                                          purpose='bom', before=raw, after=new_raw,
                                                          reason=f'Đổi {old_str} thành {new_str} trong BOM'))
                            if mirror and mirror.startswith(table_ref + '/'):
                                bom_mirrors.add(mirror)
                                new_ops.append(Operation(ref=mirror, action='replace_text',
                                                         before=raw, after=new_raw, xyz=[],
                                                         reason=f'Đồng bộ text mirror bảng kê {old_str} -> {new_str}'))
                                new_edits.append(EditProposal(entity_ref=mirror, part_number=row.get('part_number', ''),
                                                              purpose='bom', before=raw, after=new_raw,
                                                              reason=f'Đổi {old_str} thành {new_str} trong BOM'))
                        elif mirror and '/' not in mirror and mirror in by_ref and mirror not in existing_refs:
                            bom_mirrors.add(mirror)
                            m_rec = by_ref[mirror]
                            m_raw = m_rec.get('raw_text', m_rec.get('text', ''))
                            m_after = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, m_raw)
                            if m_after == m_raw:
                                old_comma, new_comma = old_str.replace('.', ','), new_str.replace('.', ',')
                                m_after = re.sub(r'(?<![\d.,])' + re.escape(old_comma) + r'(?![\d.,])', new_comma, m_raw)
                            if m_after != m_raw:
                                new_ops.append(Operation(ref=mirror, action='replace_text',
                                                         before=m_raw, after=m_after, xyz=[],
                                                         reason=f'Đồng bộ text mirror bảng kê {old_str} -> {new_str}'))
                                new_edits.append(EditProposal(entity_ref=mirror, part_number=row.get('part_number', ''),
                                                              purpose='bom', before=m_raw, after=m_after,
                                                              reason=f'Đổi {old_str} thành {new_str} trong BOM'))
    for e in context.get('entities', []):
        ref = e.get('ref', '')
        if '/' in ref or ref in bom_mirrors or ref in existing_refs: continue
        t = e.get('text', '') or ''
        raw = e.get('raw_text', t)
        etype = e.get('type')
        if old_str in t and etype in ('TEXT', 'MTEXT', 'ATTRIB', 'DIMENSION'):
            if re.search(r'\b\d+\s*:\s*\d+\b', raw) and not any(k in raw.lower() for k in ('sat', 'thep', 'tam', 'hop', 'ong', 'pl', 't=')):
                continue
            if re.search(r'\b\d{1,2}/\d{1,2}/\d{4}\b', raw) or re.search(r'\b\d{2}/\d{2}\b', raw):
                continue
            if raw.strip() == old_str:
                continue
            new_t = re.sub(r'(?<![\d.])' + re.escape(old_str) + r'(?![\d.])', new_str, raw)
            if new_t != raw:
                new_ops.append(Operation(ref=ref, action='replace_text',
                                         before=raw, after=new_t, xyz=[],
                                         reason=f'Cập nhật kích thước {old_str} -> {new_str}'))
                p_num = ''
                for n in context.get('part_graph', {}).get('nodes', []):
                    for o in n.get('bom_occurrences', []):
                        d_clean = re.sub(r'[\s:;–-]+$', '', o.get('description', '')).split('(')[0].strip()
                        if d_clean and d_clean.lower() in t.lower():
                            p_num = o.get('part_number', '')
                            break
                    if p_num: break
                purpose = 'annotation'
                new_edits.append(EditProposal(entity_ref=ref, part_number=p_num,
                                              purpose=purpose, before=raw, after=new_t,
                                              reason=f'Đổi {old_str} thành {new_str}'))
    if new_ops and not plan.operations:
        plan.operations = new_ops
        plan.edits = new_edits
        if plan.questions:
            plan.warnings.extend([f'Lưu ý: {q}' for q in plan.questions])
            plan.questions = []
        plan.summary = f'Sửa kích thước từ {old_str}mm thành {new_str}mm trên các bảng kê BOM, khung tên, ghi chú và DIM liên quan.'
        if target_codes: plan.target_part = ', '.join(sorted(target_codes))
    elif new_ops and len(new_ops) > len(plan.operations):
        plan.operations = new_ops
        plan.edits = new_edits
    return plan


def split_compound_request(request: str) -> list:
    """Split a compound request containing multiple parts or dimension change directives."""
    req = (request or '').strip()
    if not req:
        return [req]

    def _has_actionable_directive(s: str) -> bool:
        s_clean = s.strip()
        if not s_clean:
            return False
        # 1. Dimension transition or relative delta
        has_trans = bool(re.search(r'(?:(?:tu|từ)\s*)?\d+(?:[.,]\d+)?\s*(?:mm)?\s*(?:thanh|thành|sang|ve|về|den|đến|len|lên|xuong|xuống|->|→)\s*\d+(?:[.,]\d+)?', s_clean, re.I))
        has_delta = bool(re.search(r'\b(?:tang|tăng|giam|giảm|ha|hạ|nang|nâng|keo\s*dai|kéo\s*dài|thu\s*ngan|thu\s*ngắn|cat\s*bot|cắt\s*bớt)\b\s*(?:them|thêm|bot|bớt)?\s*\d+', s_clean, re.I))
        if has_trans or has_delta:
            return True

        # 2. Shorthand colon/equals assignment: e.g. "chi tiết 1: 500" or "ct 2 = 300" or "chi tiết 18: 400"
        if bool(re.search(r'\b(?:chi\s*tiet|chi\s*tiết|ct|stt|part|muc|mục)?\s*(?:so|số)?\s*[a-zA-Z0-9_.-]+\s*[:=]\s*\d+', s_clean, re.I)):
            return True

        # 3. Material directive
        if bool(re.search(r'\b(?:vat\s*lieu|vật\s*liệu|chat\s*lieu|chất\s*liệu|inox|ss\d+|sus\d+|thep|thép|nhom|nhôm)\b', s_clean, re.I)):
            return True

        # 4. Title block directive
        if bool(re.search(r'\b(?:nguoi\s*ve|người\s*vẽ|ngay\s*ve|ngày\s*vẽ|ten\s*ban\s*ve|tên\s*bản\s*vẽ|tac\s*gia|tác\s*giả|drawn\s*by|designer)\b', s_clean, re.I)):
            return True

        # 5. BOM quantity directive
        if bool(re.search(r'\b(?:so\s*luong|số\s*lượng|sl|them\s*\d+|bớt\s*\d+|bot\s*\d+|xóa\s*\d+|xoa\s*\d+)\b', s_clean, re.I)):
            return True

        # 6. Mechanical features: hole, chamfer, fillet, tube/box
        if bool(re.search(r'\b(?:lo\s*khoan|lỗ|bo\s*goc|bo\s*góc|vat\s*mep|vát\s*mép|sat\s*hop|sắt\s*hộp|ong\s*tron|ống\s*tròn|r\d+|c\d+|phi\s*\d+|khoang\s*cach\s*(?:tam\s*)?lo)\b', s_clean, re.I)):
            return True

        # 7. Check _extract_single_intent_local directly (non-recursive)
        try:
            from backend.services.intent_service import _extract_single_intent_local
            res = _extract_single_intent_local(s_clean)
            if res and (res.get('new_value') is not None or res.get('delta') is not None or res.get('scale_ratio') is not None or res.get('field') is not None):
                return True
        except Exception:
            pass

        return False

    # 1. Newlines / bullet points
    lines = [l.strip() for l in re.split(r'[\r\n]+', req) if l.strip()]
    if len(lines) > 1:
        sub = []
        for line in lines:
            cleaned = re.sub(r'^(?:[-*+]|\d+[\.\)\-:]|\b(?:yeu\s*cau|yêu\s*cầu|lan|buoc|bước|muc|mục)\s*\d+[\.\)\-:]?)\s*', '', line, flags=re.I).strip()
            if cleaned:
                sub.append(cleaned)
        if len(sub) > 1 and all(_has_actionable_directive(s) for s in sub):
            return sub

    # 2. Semicolons
    semis = [s.strip() for s in req.split(';') if s.strip()]
    if len(semis) > 1 and all(_has_actionable_directive(s) for s in semis):
        return semis

    # 3. Explicit numbered items inline: e.g. '1. chi tiet 18... 2. chi tiet 15...' or 'YC1:... YC2:...'
    m_num_splits = []
    last_idx = 0
    for m in re.finditer(r'(?:\b(?:yeu\s*cau|yêu\s*cầu|yc|muc|mục|buoc|bước)\s*\d+[\.\)\-:]|\b[1-9]\d?[\.\)][\s\t]*(?=[a-zA-Z]))', req, flags=re.I):
        st = m.start()
        pfx = req[max(0, st-15):st].lower()
        if re.search(r'\b(?:chi\s*tiet|chi\s*tiết|ct|stt|part|mã|ma|tấm|tam|thanh|khung)\s*$', pfx):
            continue
        if st > last_idx:
            m_num_splits.append(req[last_idx:st].strip())
            last_idx = m.end()
    if last_idx > 0 and last_idx < len(req):
        m_num_splits.append(req[last_idx:].strip())
    m_num_items = [p.strip() for p in m_num_splits if p.strip()]
    if len(m_num_items) > 1 and all(_has_actionable_directive(s) for s in m_num_items):
        return m_num_items

    # 3.5. Multi-dimension transition syntax: e.g. 'chi tiết 18 từ 378x225 thành 390x230' or 'chi tiết 18: 5x225x378 -> 5x230x390'
    m_dim_trans = re.search(
        r'^(.*?)\b(?:tu|từ)?\s*(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?(?:\s*(?:mm|cm|m|ly|dem))?\s*(?:thanh|thành|sang|ve|về|->|→)\s*(\d+(?:[.,]\d+)?)\s*[x×*]\s*(\d+(?:[.,]\d+)?)(?:\s*[x×*]\s*(\d+(?:[.,]\d+)?))?(?:\s*(?:mm|cm|m|ly|dem))?',
        req,
        re.I
    )
    if m_dim_trans:
        lead = m_dim_trans.group(1).strip()
        old_nums = [float(x.replace(',', '.')) for x in [m_dim_trans.group(2), m_dim_trans.group(3), m_dim_trans.group(4)] if x is not None]
        new_nums = [float(x.replace(',', '.')) for x in [m_dim_trans.group(5), m_dim_trans.group(6), m_dim_trans.group(7)] if x is not None]
        if len(old_nums) == len(new_nums) and len(old_nums) >= 2:
            sub_reqs = []
            for o, n in zip(old_nums, new_nums):
                if abs(o - n) > 0.001:
                    sub_reqs.append(f'{lead} từ {o:g}mm thành {n:g}mm')
            if len(sub_reqs) >= 1:
                return sub_reqs

    # 4. Multi-dimension chained on single part: e.g. 'chi tiết 18: dài 400 rộng 250 dày 10'
    m_part_lead = re.match(r'^(.*?(?:chi\s*tiet|chi\s*tiết|ct|stt|khung|mã|ma|tam|tấm)\s*(?:so|số)?\s*[a-zA-Z0-9_.-]+)\s*[:=]?\s*(.*)$', req, re.I)
    if m_part_lead:
        lead = m_part_lead.group(1).strip()
        body = m_part_lead.group(2).strip()
        has_other_part = bool(re.search(r'(?:chi\s*tiet|chi\s*tiết|ct|stt|khung|mã|ma)\s*(?:so|số)?\s*[a-zA-Z0-9_.-]+', body, re.I))
        if not has_other_part:
            dim_clauses = re.findall(r'((?:tang|tăng|giam|giảm|ha|hạ|them|thêm|bot|bớt|doi|đổi|sua|sửa|thay)?\s*(?:chieu|chiều)?\s*(?:dai|dài|rong|rộng|cao|day|dày|phi|duong\s*kinh|đường\s*kính)\s*(?:tu|từ|thanh|thành|sang|la|là|ve|về|len|lên|xuong|xuống|:|=)?\s*\d+(?:[.,]\d+)?(?:\s*(?:mm|cm|m))?(?:\s*(?:thanh|thành|sang|den|đến|ve|về|->|→)\s*\d+(?:[.,]\d+)?(?:\s*(?:mm|cm|m))?)?)', body, re.I)
            if len(dim_clauses) >= 2:
                return [f'{lead} {c.strip()}' for c in dim_clauses]

    # 4.5. Multi-dimension names sharing a single value transition: e.g. 'đổi chiều dài và chiều cao từ 1066 thành 1070'
    m_multi_dim = re.search(
        r'^(.*?)\b((?:(?:chi\s*tiết|chi\s*tiet|ct|stt|mã|ma)\s*[a-zA-Z0-9_.-]+\s*[:=]?\s*)?(?:doi|đổi|thay|sua|sửa)?\s*)'
        r'((?:(?:chieu|chiều)\s*)?(?:dai|dài|rong|rộng|cao|day|dày|ngang|doc|dọc)\s*'
        r'(?:(?:,|va|và|cung|cùng|voi|với)\s*(?:(?:chieu|chiều)\s*)?(?:dai|dài|rong|rộng|cao|day|dày|ngang|doc|dọc)\s*)+)'
        r'(\b(?:tu|từ\s*)?(?:\d+(?:[.,]\d+)?\s*(?:mm)?\s*)?(?:thanh|thành|sang|len|lên|xuong|xuống|ve|về|den|đến|->|→)\s*\d+(?:[.,]\d+)?\s*(?:mm)?.*)$',
        req,
        re.I
    )
    if m_multi_dim:
        prefix = (m_multi_dim.group(1).strip() + ' ' + m_multi_dim.group(2).strip()).strip()
        dim_block = m_multi_dim.group(3)
        tail = m_multi_dim.group(4).strip()
        dims = re.findall(r'\b(?:(?:chieu|chiều)\s*)?(dai|dài|rong|rộng|cao|day|dày|ngang|doc|dọc)\b', dim_block, re.I)
        norm = {'dai':'dài', 'dài':'dài', 'rong':'rộng', 'rộng':'rộng', 'cao':'cao', 'day':'dày', 'dày':'dày', 'ngang':'ngang', 'doc':'dọc', 'dọc':'dọc'}
        res = []
        for d in dims:
            d_name = norm.get(d.lower(), d)
            clause = f'{prefix} chiều {d_name} {tail}'.strip()
            clause = re.sub(r'\s+', ' ', clause)
            res.append(clause)
        if len(res) >= 2:
            return res

    # 5. Conjunctions & commas between change clauses
    split_pat = (
        r'\s*(?:;\s*|\b(?:va|và|dong\s*thoi|đồng\s*thời|kem\s*theo|kèm\s*theo|cung\s*voi|cùng\s*với|cung\s*nhu|cũng\s*như|&|\+)\b\s*'
        r'|,\s*(?=(?:chi\s*tiet|chi\s*tiết|ct|stt|khung|mã|ma|tam|tấm|thanh|chan|chân|mat\s*ban|mặt\s*bàn|'
        r'chieu|chiều|rong|rộng|dai|dài|cao|day|dày|tang|tăng|giam|giảm|ha|hạ|thay|đổi|doi|sua|sửa|thu|thụ|'
        r'keo|kéo|cat|cắt|rut|rút|bot|bớt|vat\s*lieu|vật\s*liệu|chat\s*lieu|chất\s*liệu|'
        r'nguoi\s*ve|người\s*vẽ|ngay\s*ve|ngày\s*vẽ|ten\s*ban\s*ve|tên\s*bản\s*vẽ|so\s*luong|số\s*lượng|'
        r'bo\s*goc|bo\s*góc|vat\s*mep|vát\s*mép|lo|lỗ|lo\s*khoan|lỗ\s*khoan|khoang\s*cach\s*(?:tam\s*)?lo|'
        r'sat\s*hop|sắt\s*hộp|ong\s*tron|ống\s*tròn|thep|thép|nhom|nhôm|bulong|bu\s*lông|oc\s*vit|ốc\s*vít|ban\s*le|bản\s*lề|'
        r'[rc]\s*\d+|phi\s*\d+|d\s*\d+)\b|\d+\s*(?:[:=→\->]|thanh|thành|sang|ve|về|doi|đổi)))\s*'
    )
    parts = [p.strip() for p in re.split(split_pat, req, flags=re.I) if p.strip()]
    has_dir = [_has_actionable_directive(p) for p in parts]
    if sum(has_dir) >= 2:
        valid_parts = [p for p, hd in zip(parts, has_dir) if hd]
        propagated = []
        last_part_prefix = ''
        for p in valid_parts:
            m_p = re.search(r'^(.*?(?:chi\s*tiet|chi\s*tiết|ct|stt|khung|mã|ma|tam|tấm)\s*(?:so|số)?\s*(?!(?:thêm|them|dài|dai|rộng|rong|cao|dày|day|bớt|bot|tăng|tang|giảm|giam|lên|len|xuống|xuong)\b)[a-zA-Z0-9_.-]+)', p, re.I)
            if m_p:
                last_part_prefix = m_p.group(1).strip()
                propagated.append(p)
            elif any(w in p.lower() for w in (
                'nguoi ve', 'người vẽ', 'ngay ve', 'ngày vẽ', 'ten ban ve', 'tên bản vẽ',
                'vat lieu', 'vật liệu', 'chat lieu', 'chất liệu', 'so luong', 'số lượng',
                'bo goc', 'bo góc', 'vat mep', 'vát mép', 'sat hop', 'sắt hộp', 'ong tron', 'ống tròn',
                'lo khoan', 'lỗ khoan', 'khoang cach', 'khoảng cách', 'thu nho', 'thu nhỏ',
                'phong to', 'phóng to', 'mo rong', 'mở rộng', 'sang 2 ben', 'sang hai ben', 've 2 phia'
            )) or bool(re.search(r'\b[rc]\s*\d+', p, re.I)) or bool(re.search(r'\b(?:phi|d)\s*\d+', p, re.I)) or '%' in p:
                propagated.append(p)
            elif re.match(r'^(?:tu|từ)?\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*(?:thanh|thành|sang|len|lên|xuong|xuống|ve|về|den|đến|->|→)\s*\d+', p, re.I):
                if last_part_prefix:
                    propagated.append(f'{last_part_prefix} {p}')
                else:
                    propagated.append(p)
            elif re.match(r'^(?:so|số)\s*\d+\s*(?::|=|->|→|thanh|thành|sang|ve|về|doi|đổi)', p, re.I) or re.match(r'^\d+\s*:\s*\d+', p, re.I):
                pref = 'chi tiết'
                if last_part_prefix and 'chi tiết số' in last_part_prefix.lower():
                    pref = 'chi tiết số'
                propagated.append(f'{pref} {p}')
            elif last_part_prefix:
                propagated.append(f'{last_part_prefix} {p}')
            else:
                propagated.append(p)
        return [p.strip().strip(',;.:- ') for p in propagated if p.strip().strip(',;.:- ')]

    # 6. Multi-part list sharing a common change: e.g. 'đổi chi tiết c2,c3 từ 503mm thành 510mm' or 'đổi 1 và 2 thành 500'
    m_trans = re.search(r'(\b(?:tu|từ|thay|sửa|sua)?\s*(?:kich\s*thuoc|kích\s*thước|chieu|chiều|do\s*day|độ\s*dày)?\s*\d+(?:[.,]\d+)?\s*(?:mm)?\s*(?:thanh|thành|sang|len|lên|xuong|xuống|ve|về|den|đến|->|→)\s*\d+(?:[.,]\d+)?\s*(?:mm)?.*)$', req, flags=re.I)
    if not m_trans:
        m_trans = re.search(r'(\b(?:thanh|thành|sang|len|lên|xuong|xuống|ve|về|den|đến|->|→)\s*\d+(?:[.,]\d+)?\s*(?:mm)?.*)$', req, flags=re.I)
    if m_trans:
        trans_tail = m_trans.group(1).strip()
        prefix_part = req[:m_trans.start()].strip()
        # Clean out leading "Mã <code-with-dots>:" or "Khung <code-with-dots>:" so product codes don't get broken into digits
        cleaned_prefix = re.sub(r'\b(?:mã|ma|khung|bản\s*vẽ|code)\s*[a-zA-Z0-9_.-]+:?', '', prefix_part, flags=re.I).strip()
        cleaned_prefix = re.sub(r'\b\d+(?:\.\d+){1,}\b', '', cleaned_prefix).strip()
        has_multi_separator = bool(re.search(r'[,;&+]|\b(?:va|và|cung|cùng|dong\s*thoi|đồng\s*thời)\b', cleaned_prefix, flags=re.I))
        if has_multi_separator:
            extracted_parts = re.findall(r'\b([a-zA-Z]?\d+)\b', cleaned_prefix)
            if len(extracted_parts) >= 2:
                action_m = re.match(r'^(.*?\b(?:doi|đổi|thay\s*doi|thay\s*đổi|sua|sửa|ha|hạ|tang|tăng|giam|giảm)\b)', cleaned_prefix, flags=re.I)
                action = action_m.group(1).strip() if action_m else 'đổi chi tiết'
                return [f'{action} {p} {trans_tail}'.strip().strip(',;.:- ') for p in extracted_parts]

    return [req.strip().strip(',;.:- ')]


def plan_change(document_id,targets,request,clarifications=None,part_selection=None,document_reading=None,base_revision_id=None,author_name=None,author_username=None,author_role=None,notes=None,**kwargs):
    from cad.catalog import CURRENT_DOCUMENT_ID
    token = CURRENT_DOCUMENT_ID.set(document_id)
    try:
        return _plan_change_entry(document_id,targets,request,clarifications,part_selection,document_reading,base_revision_id,author_name,author_username,author_role,notes,**kwargs)
    finally:
        CURRENT_DOCUMENT_ID.reset(token)


def _should_skip_autonomous_zero_shot(request: str, semantic_intent: dict | None = None) -> bool:
    from bom.reader import normalized
    norm_req_lower = normalized(request or '').lower()
    # so khớp TRỌN TỪ: 'slot' chứa 'sl' nhưng không phải lệnh số lượng
    if re.search(r'\b(?:so luong|sl|quantity|qty|khung ten|ngay ve|nguoi ve)\b', norm_req_lower):
        return True
    # "vật liệu" có thể là đổi TÊN vật liệu (SS400 -> SUS304: không phải sửa hình) hoặc đổi ĐỘ DÀY vật liệu
    # ("sắt tấm 1.5 mm thành 1 mm", thường đi kèm thay đổi kích thước khác trong cùng câu): đổi số đo thì vẫn sửa hình.
    dim_change = _has_numeric_dimension_change(norm_req_lower)
    if re.search(r'\bvat lieu\b', norm_req_lower) and not dim_change:
        return True
    if semantic_intent and semantic_intent.get('category') in (
        'bom_quantity', 'title_block', 'auto_layout',
        'projection_detail', 'structural_fea', 'mechanism_cad',
    ):
        return True
    if semantic_intent and semantic_intent.get('category') == 'material' and not dim_change:
        return True
    return False


def _has_numeric_dimension_change(norm_req_lower: str) -> bool:
    """Câu có đổi SỐ ĐO ("1.5 mm thành 1mm", "724 thành 700", "dày 3 -> 2.5") — số đứng riêng, không dính chữ như mã
    vật liệu SS400/SUS304."""
    num = r'(?<![a-z0-9.,])\d+(?:[.,]\d+)?\s*(?:mm)?(?![a-z0-9])'
    return bool(re.search(num + r'\s*(?:thanh|->|=>|sang|xuong con|len)\s*' + num, norm_req_lower))


def _plan_change_entry(document_id,targets,request,clarifications=None,part_selection=None,document_reading=None,base_revision_id=None,author_name=None,author_username=None,author_role=None,notes=None,**kwargs):
    if not clarifications and not any(t.get('kind') == 'block' for t in (targets or [])):
        try:
            from backend.services.intent_service import understand_intent
            early_intent = understand_intent(request, {'document_id': document_id}, None, document_id)
        except Exception:
            early_intent = None
        if not _should_skip_autonomous_zero_shot(request, early_intent):
            explicit_root_ids = [rid for rid in (kwargs.get('root_target_ids') or []) if rid]
            root_tgts = [t for t in (targets or []) if t.get('id') in explicit_root_ids] if explicit_root_ids else list(targets or [])
            zs_targets = list(targets or [])
            try:
                all_sheets_file = storage.folder(document_id) / 'sheets-v3.json'
                if all_sheets_file.is_file():
                    all_sheet_items = json.loads(all_sheets_file.read_text(encoding='utf-8')).get('items', [])
                    if len(all_sheet_items) > len(zs_targets):
                        zs_targets = all_sheet_items
            except Exception:
                pass
            auto_res = _try_autonomous_zero_shot_plan(
                document_id,
                zs_targets,
                request,
                base_revision_id=base_revision_id,
                root_targets=root_tgts,
                part_selection=part_selection,
                author_name=author_name,
                author_username=author_username,
                author_role=author_role,
                notes=notes,
            )
            if auto_res is not None:
                return auto_res
    sub_requests = split_compound_request(request)
    if len(sub_requests) > 1:
            # Multi-intent execution: Plan each sub-request and merge operations into one comprehensive plan
            path=storage.folder(document_id)
            source=path/storage.read_status(document_id)['dxf']
            if base_revision_id:
                from backend.services.revision_service import safe_id
                base_dxf = path / 'revisions' / safe_id(base_revision_id) / 'modified.dxf'
                if base_dxf.exists():
                    source = base_dxf
            with get_document_lock(document_id):
                shared_context = context_for(source, targets)
                shared_context['document_id'] = document_id
                for k, v in kwargs.items():
                    shared_context[k] = v

            # Pre-extract compound parameters across all sub-requests so that
            # all sub-requests have complete context (e.g. Subreq 1 knows target thickness and height)
            target_thickness_compound = None
            target_height_compound = None
            target_length_compound = None
            sub_request_intents = []
            try:
                from backend.services.intent_service import _extract_single_intent_local
                for sr in sub_requests:
                    it = _extract_single_intent_local(sr)
                    if it:
                        sub_request_intents.append(it)
                        cat = it.get('category')
                        val = it.get('new_value')
                        if cat == 'thickness' and val:
                            target_thickness_compound = float(val)
                        elif cat == 'dimension_resize':
                            ax = it.get('axis')
                            if ax in ('doc', 'cao', 'height') and val:
                                target_height_compound = float(val)
                            elif ax in ('ngang', 'dai', 'width', 'length') and val:
                                target_length_compound = float(val)
            except Exception:
                pass
            if target_thickness_compound:
                shared_context['target_thickness_compound'] = target_thickness_compound
            if target_height_compound:
                shared_context['target_height_compound'] = target_height_compound
            if target_length_compound:
                shared_context['target_length_compound'] = target_length_compound
            shared_context['sub_request_intents'] = sub_request_intents

            sub_results = []
            for sub_req in sub_requests:
                sub_ctx = dict(shared_context)
                sub_ctx['full_request'] = request
                sub_ctx['user_request'] = request
                sub_ctx['request'] = sub_req
                sub_ctx['sub_requests'] = sub_requests
                sub_ctx['sub_request_intents'] = sub_request_intents
                sub_ctx['_defer_post_sync'] = True
                if target_thickness_compound:
                    sub_ctx['target_thickness_compound'] = target_thickness_compound
                if target_height_compound:
                    sub_ctx['target_height_compound'] = target_height_compound
                if target_length_compound:
                    sub_ctx['target_length_compound'] = target_length_compound
                sub_res = _plan_change(document_id, targets, sub_req, clarifications, base_revision_id=base_revision_id, context=sub_ctx, **({**kwargs, 'document_reading': document_reading} if document_reading else kwargs))
                sub_results.append((sub_req, sub_res))

            merged_ops = []
            slots = {}
            merged_edits = []
            edits_by_ref = {}
            explanations = []
            guides = []
            sub_details = []

            for i, (sub_req, s_res) in enumerate(sub_results, 1):
                plan_obj = s_res.get('plan') or {}
                ops = plan_obj.get('operations') or []
                edits = plan_obj.get('edits') or []
                expl = plan_obj.get('explanation') or ''
                guide = plan_obj.get('measurement_guide') or ''
                ri = s_res.get('request_interpretation') or plan_obj.get('request_interpretation') or {}
                dim_info = s_res.get('dimension_info') or plan_obj.get('dimension_info') or {}
                m_guide = guide or dim_info.get('measurement_guide') or ''
                p_code = ri.get('part_code') or dim_info.get('part_code') or ''
                p_name = s_res.get('part_name') or dim_info.get('part_name') or ''

                before_val = ri.get('explicit_before_mm') if ri.get('explicit_before_mm') is not None else (ri.get('measured_before_mm') if ri.get('measured_before_mm') is not None else (ri.get('nominal_before_mm') if ri.get('nominal_before_mm') is not None else dim_info.get('old_val')))
                if before_val is None:
                    m_bf = re.search(r'(?:(?:từ|tu)\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thành|thanh|lên|len|xuống|xuong|sang|->|➔|→|đến|den)\s*(\d+(?:[.,]\d+)?)', sub_req, re.I)
                    if m_bf:
                        try: before_val = float(m_bf.group(1).replace(',', '.'))
                        except Exception: pass
                target_val = ri.get('target_mm') if ri.get('target_mm') is not None else dim_info.get('new_val')
                if target_val is None:
                    m_tg = re.search(r'(?:thành|thanh|lên|len|xuống|xuong|sang|->|➔|→|đến|den)\s*(\d+(?:[.,]\d+)?)', sub_req, re.I)
                    if m_tg:
                        try: target_val = float(m_tg.group(1).replace(',', '.'))
                        except Exception: pass
                delta_val = dim_info.get('delta')
                if delta_val is None and before_val is not None and target_val is not None:
                    try: delta_val = round(float(target_val) - float(before_val), 2)
                    except Exception: pass

                p_nums = ri.get('part_numbers') or []
                if not p_nums:
                    try:
                        from backend.services.intent_service import understand_intent
                        u_intent = understand_intent(sub_req)
                        if u_intent and u_intent.get('target_part'):
                            p_nums = [str(u_intent['target_part'])]
                    except Exception:
                        pass
                if not p_nums:
                    m_stt_rgx = re.search(r'(?:chi\s*tiết|chi\s*tiet|ct|stt|đổi|doi|sửa|sua|thay|mục|muc)\s*(?:số|so)?\s*([a-zA-Z]?\d+)|^(?:[a-zA-Z]?\d+)\b', sub_req, re.I)
                    if m_stt_rgx:
                        p_nums = [m_stt_rgx.group(1) or m_stt_rgx.group(0)]
                stt_val = p_nums[0] if p_nums else str(i)

                if not p_code or p_code.startswith('Chi tiết STT'):
                    # 1. Look up from affected_components of this sub-result
                    aff_list = s_res.get('affected_components') or plan_obj.get('affected_components') or []
                    for aff_c in aff_list:
                        c_stt = str(aff_c.get('part_number', '')).strip().lower()
                        if c_stt == str(stt_val).strip().lower() or (c_stt.lstrip('0') and c_stt.lstrip('0') == str(stt_val).strip().lower().lstrip('0')):
                            if aff_c.get('part_code') and not str(aff_c['part_code']).startswith(('BOM', 'CARTON', '3.8.')):
                                p_code = aff_c['part_code']
                            if aff_c.get('part_name'):
                                p_name = p_name or aff_c['part_name']
                            break

                    # 2. Look up from part_graph nodes
                    if not p_code or p_code.startswith('Chi tiết STT') or not p_name:
                        try:
                            pg_path = storage.folder(document_id) / 'part-graph-v1.json'
                            if pg_path.exists():
                                pg_data = json.loads(pg_path.read_text(encoding='utf-8'))
                                candidates = []
                                for n in pg_data.get('nodes', []):
                                    for occ in n.get('bom_occurrences', []):
                                        occ_stt = str(occ.get('part_number', '')).strip().lower()
                                        if occ_stt == str(stt_val).strip().lower() or (occ_stt.lstrip('0') and occ_stt.lstrip('0') == str(stt_val).strip().lower().lstrip('0')):
                                            candidates.append((n.get('code'), occ.get('description')))
                                if candidates:
                                    bf_str = str(int(before_val)) if before_val is not None else ""
                                    matched_candidates = [c for c in candidates if bf_str and bf_str in str(c[1])]
                                    if not matched_candidates:
                                        matched_candidates = [c for c in candidates if not str(c[0]).startswith('3.8.') and not any(k in str(c[1]).lower() for k in ('carton', 'thùng', 'xốp', 'bao bì', 'đóng gói'))]
                                    best = matched_candidates[0] if matched_candidates else candidates[0]
                                    if best[0] and (not p_code or p_code.startswith('Chi tiết STT')):
                                        p_code = best[0]
                                    if best[1] and not p_name:
                                        p_name = best[1]
                        except Exception:
                            pass

                    # 3. Look up from targets
                    if not p_code or p_code.startswith('Chi tiết STT'):
                        for t in (s_res.get('targets') or []):
                            if isinstance(t, dict):
                                t_num = str(t.get('part_number') or '')
                                if t_num and (t_num.lower() == str(stt_val).lower() or t_num.lstrip('0') == str(stt_val).lstrip('0')) and t.get('code'):
                                    p_code = t.get('code')
                                    p_name = p_name or t.get('name') or ''
                                    break

                    if not p_code:
                        p_code = f"Chi tiết STT {stt_val}"

                dim_dim = ri.get('dimension') or dim_info.get('dimension') or 'length'
                dim_name = dim_info.get('dimension_name') or ({
                    'length': 'Chiều ngang (Chiều dài L)',
                    'width': 'Chiều ngang (Bề rộng W)',
                    'height': 'Chiều dọc (Chiều cao H)',
                    'thickness': 'Độ dày (t) - Bề dày phôi',
                    'diameter': 'Đường kính ngoài (Ø)'
                }.get(dim_dim, 'Chiều ngang (Chiều dài L)'))

                sub_details.append({
                    'index': i,
                    'stt': stt_val,
                    'request': sub_req,
                    'part_numbers': p_nums,
                    'part_code': p_code,
                    'part_name': p_name,
                    'dimension': dim_dim,
                    'dimension_name': dim_name,
                    'axis': dim_info.get('axis') or '',
                    'before_mm': before_val,
                    'target_mm': target_val,
                    'delta_mm': delta_val,
                    'measurement_guide': m_guide
                })
                if expl: explanations.append(f"◆ **Yêu cầu {i} ({sub_req}):**\n{expl}")
                if guide: guides.append(f"- **Chi tiết {i} ({sub_req}):** {guide}")
                for ed in edits:
                    ref = ed.get('ref') or ed.get('entity_ref')
                    cell_idx = ed.get('cell_index', -1)
                    ed_key = (ref, cell_idx)
                    if ed_key not in edits_by_ref:
                        ed_copy = dict(ed)
                        edits_by_ref[ed_key] = ed_copy
                        merged_edits.append(ed_copy)
                    else:
                        existing_ed = edits_by_ref[ed_key]
                        prev_after = str(existing_ed.get('after') or '')
                        curr_before = str(ed.get('before') or '')
                        curr_after = str(ed.get('after') or '')
                        if prev_after and curr_before and curr_after:
                            nums_orig = re.findall(r'\d+(?:[.,]\d+)?', curr_before)
                            nums_new = re.findall(r'\d+(?:[.,]\d+)?', curr_after)
                            if len(nums_orig) == len(nums_new):
                                merged_text = prev_after
                                for no, nn in zip(nums_orig, nums_new):
                                    if no != nn:
                                        merged_text = re.sub(r'(?<![\d.])' + re.escape(no) + r'(?![\d.])', nn, merged_text, count=1)
                                existing_ed['after'] = merged_text
                            else:
                                existing_ed['after'] = curr_after

                for op in ops:
                    ref = op.get('ref', '')
                    action = op.get('action', '')
                    if '/' in ref and action in ('replace_geometry', 'line_end', 'append_geometry', 'move_insert', 'discard_instance'):
                        continue
                    cell_idx = op.get('cell_index', -1) if action == 'table_cell' else -1
                    slot = (ref.split('/')[-1], cell_idx)
                    if slot not in slots:
                        op_copy = dict(op)
                        slots[slot] = op_copy
                        merged_ops.append(op_copy)
                    else:
                        existing = slots[slot]
                        if existing.get('after') == op.get('after'):
                            continue
                        if action == 'replace_geometry' and existing.get('action') == 'replace_geometry':
                            try:
                                orig = json.loads(existing.get('before') or '{}')
                                d1 = json.loads(existing.get('after') or '{}')
                                d2 = json.loads(op.get('after') or '{}')
                                ex_reason = str(existing.get('reason', '')).lower()
                                op_reason = str(op.get('reason', '')).lower()

                                def _merge_coord_delta(v_orig, v1, v2):
                                    d1 = v1 - v_orig
                                    d2 = v2 - v_orig
                                    if abs(d1 - d2) < 1.0:
                                        return v_orig + (d1 if abs(d1) >= abs(d2) else d2)
                                    if abs(d1) < 0.05:
                                        return v_orig + d2
                                    if abs(d2) < 0.05:
                                        return v_orig + d1
                                    # Distinct geometric intents (e.g. thickness reduction + overall diameter/length shrink) are additive
                                    is_thick_ex = any(k in ex_reason for k in ('dày', 'day', 'thickness'))
                                    is_thick_op = any(k in op_reason for k in ('dày', 'day', 'thickness'))
                                    if is_thick_ex != is_thick_op:
                                        if any(k in ex_reason or k in op_reason for k in ('chân/vành', 'khung dầm', 'mặt đứng theo đường kính', 'thanh giằng chữ thập')):
                                            return v1 if any(k in ex_reason for k in ('đường kính', 'duong kinh', 'chân/vành', 'thanh giằng chữ thập')) else v2
                                        return v_orig + d1 + d2
                                    if (d1 > 0 and d2 > 0) or (d1 < 0 and d2 < 0):
                                        return v_orig + (d1 if abs(d1) >= abs(d2) else d2)
                                    return v_orig + d1 + d2

                                # If d1 is a DIMENSION and both operations target the same span or coordinated view:
                                if 'defpoint2' in d1 and 'defpoint3' in d1 and 'defpoint2' in d2 and 'defpoint3' in d2:
                                    span1 = math.hypot(d1['defpoint3'][0] - d1['defpoint2'][0], d1['defpoint3'][1] - d1['defpoint2'][1])
                                    span2 = math.hypot(d2['defpoint3'][0] - d2['defpoint2'][0], d2['defpoint3'][1] - d2['defpoint2'][1])
                                    if abs(span1 - span2) < 0.2 and d1.get('defpoint2') == d2.get('defpoint2') and d1.get('defpoint3') == d2.get('defpoint3'):
                                        continue

                                combined = dict(d1)
                                t1 = d1.get('text', '') or ''
                                t2 = d2.get('text', '') or ''
                                orig_t = orig.get('text', '') or ''
                                has_diam_sym = any('%%c' in str(t).lower() for t in (orig_t, t1, t2))
                                if t2 and t2 not in ('', '<>') and (t1 in ('', '<>') or len(t2) > len(t1)):
                                    combined['text'] = t2
                                elif t1:
                                    combined['text'] = t1
                                if has_diam_sym:
                                    if not combined.get('text') or combined['text'] in ('', '<>'):
                                        combined['text'] = '%%C<>'
                                    elif '%%c' not in str(combined['text']).lower():
                                        combined['text'] = '%%C' + str(combined['text'])

                                for m_key in ('measurement', 'actual_measurement', 'scaled_measurement'):
                                    m_orig = orig.get(m_key)
                                    m1 = d1.get(m_key)
                                    m2 = d2.get(m_key)
                                    if m2 is not None and m_orig is not None and abs(float(m2) - float(m_orig)) > 0.05:
                                        combined[m_key] = m2
                                    elif m1 is not None:
                                        combined[m_key] = m1

                                if 'start' in d1 and 'start' in d2 and 'start' in orig:
                                    combined['start'] = [
                                        round(_merge_coord_delta(orig['start'][0], d1['start'][0], d2['start'][0]), 4),
                                        round(_merge_coord_delta(orig['start'][1], d1['start'][1], d2['start'][1]), 4),
                                        d1['start'][2] if len(d1['start']) > 2 else 0.0
                                    ]
                                if 'end' in d1 and 'end' in d2 and 'end' in orig:
                                    combined['end'] = [
                                        round(_merge_coord_delta(orig['end'][0], d1['end'][0], d2['end'][0]), 4),
                                        round(_merge_coord_delta(orig['end'][1], d1['end'][1], d2['end'][1]), 4),
                                        d1['end'][2] if len(d1['end']) > 2 else 0.0
                                    ]
                                for pts_key in ('points', 'control_points', 'fit_points'):
                                    if pts_key in d1 and pts_key in d2 and pts_key in orig:
                                        orig_pts = orig.get(pts_key, [])
                                        pts1 = d1.get(pts_key, [])
                                        pts2 = d2.get(pts_key, [])
                                        if len(pts1) == len(pts2) == len(orig_pts):
                                            merged_pts = []
                                            for p_orig, p1, p2 in zip(orig_pts, pts1, pts2):
                                                merged_pts.append([
                                                    round(_merge_coord_delta(p_orig[0], p1[0], p2[0]), 4),
                                                    round(_merge_coord_delta(p_orig[1], p1[1], p2[1]), 4)
                                                ] + list(p1[2:]))
                                            combined[pts_key] = merged_pts
                                is_dim = ('defpoint2' in d1 and 'defpoint3' in d1)
                                for pt_key in ('defpoint', 'defpoint2', 'defpoint3', 'text_midpoint', 'center'):
                                    if pt_key in d1 and pt_key in d2 and pt_key in orig:
                                        p_orig = orig[pt_key]
                                        p1 = d1[pt_key]
                                        p2 = d2[pt_key]
                                        if is_dim and pt_key in ('defpoint', 'defpoint2', 'defpoint3', 'text_midpoint'):
                                            def _merge_dim_coord(vo, va, vb):
                                                da = va - vo
                                                db = vb - vo
                                                if abs(da) >= 0.02 and abs(db) < 0.02:
                                                    return vo + da
                                                if abs(db) >= 0.02 and abs(da) < 0.02:
                                                    return vo + db
                                                if abs(da - db) < 0.5:
                                                    return vo + (da if abs(da) >= abs(db) else db)
                                                p2_1 = d1.get('defpoint2', [0, 0])
                                                p3_1 = d1.get('defpoint3', [0, 0])
                                                span1 = math.hypot(p3_1[0] - p2_1[0], p3_1[1] - p2_1[1]) if 'defpoint2' in d1 and 'defpoint3' in d1 else 0
                                                p2_2 = d2.get('defpoint2', [0, 0])
                                                p3_2 = d2.get('defpoint3', [0, 0])
                                                span2 = math.hypot(p3_2[0] - p2_2[0], p3_2[1] - p2_2[1]) if 'defpoint2' in d2 and 'defpoint3' in d2 else 0
                                                m1 = float(d1.get('actual_measurement', 0) or d1.get('measurement', 0) or 0)
                                                m2 = float(d2.get('actual_measurement', 0) or d2.get('measurement', 0) or 0)
                                                if m1 > 0 and abs(span1 - m1) < 0.2:
                                                    return va
                                                if m2 > 0 and abs(span2 - m2) < 0.2:
                                                    return vb
                                                return vo + (da if abs(da) >= abs(db) else db)

                                            combined[pt_key] = [
                                                round(_merge_dim_coord(p_orig[0], p1[0], p2[0]), 4),
                                                round(_merge_dim_coord(p_orig[1], p1[1], p2[1]), 4),
                                                p1[2] if len(p1) > 2 else (p2[2] if len(p2) > 2 else 0.0)
                                            ]
                                        else:
                                            combined[pt_key] = [
                                                round(_merge_coord_delta(p_orig[0], p1[0], p2[0]), 4),
                                                round(_merge_coord_delta(p_orig[1], p1[1], p2[1]), 4),
                                                p1[2] if len(p1) > 2 else 0.0
                                            ]
                                if is_dim and 'defpoint2' in combined and 'defpoint3' in combined:
                                    dp2_c = combined['defpoint2']
                                    dp3_c = combined['defpoint3']
                                    span_x = abs(dp3_c[0] - dp2_c[0])
                                    span_y = abs(dp3_c[1] - dp2_c[1])
                                    dim_k_c = (combined.get('dimtype', combined.get('dimension_type', 0)) or 0) & 15
                                    if dim_k_c == 1:
                                        new_meas = round(math.hypot(span_x, span_y), 4)
                                        combined['actual_measurement'] = new_meas
                                        combined['measurement'] = new_meas
                                        combined['scaled_measurement'] = new_meas
                                    elif span_x > span_y and span_x > 0.1:
                                        new_meas = round(span_x, 4)
                                        combined['actual_measurement'] = new_meas
                                        combined['measurement'] = new_meas
                                        combined['scaled_measurement'] = new_meas
                                    elif span_y > span_x and span_y > 0.1:
                                        new_meas = round(span_y, 4)
                                        combined['actual_measurement'] = new_meas
                                        combined['measurement'] = new_meas
                                        combined['scaled_measurement'] = new_meas
                                existing['after'] = json.dumps(combined)
                            except Exception:
                                pass
                        elif action == 'move_text' and existing.get('action') == 'move_text':
                            try:
                                orig_p = json.loads(existing.get('before') or '[]')
                                p1 = json.loads(existing.get('after') or '[]')
                                p2 = json.loads(op.get('after') or '[]')
                                if len(orig_p) >= 2 and len(p1) >= 2 and len(p2) >= 2:
                                    merged_pos = [
                                        round(_merge_coord_delta(orig_p[0], p1[0], p2[0]), 4),
                                        round(_merge_coord_delta(orig_p[1], p1[1], p2[1]), 4),
                                        p1[2] if len(p1) > 2 else 0.0
                                    ]
                                    existing['after'] = json.dumps(merged_pos)
                                    existing['xyz'] = merged_pos
                            except Exception:
                                pass
                        elif action in ('table_cell', 'replace_text'):
                            prev_after = str(existing.get('after') or '')
                            curr_before = str(op.get('before') or '')
                            curr_after = str(op.get('after') or '')
                            if prev_after and curr_before and curr_after:
                                nums_orig = re.findall(r'\d+(?:[.,]\d+)?', curr_before)
                                nums_new = re.findall(r'\d+(?:[.,]\d+)?', curr_after)
                                if len(nums_orig) == len(nums_new):
                                    merged_text = prev_after
                                    for no, nn in zip(nums_orig, nums_new):
                                        if no != nn:
                                            merged_text = re.sub(r'(?<![\d.])' + re.escape(no) + r'(?![\d.])', nn, merged_text, count=1)
                                    existing['after'] = merged_text
                                else:
                                    existing['after'] = curr_after
                            else:
                                existing['after'] = curr_after

            if merged_ops:
                try:
                    from backend.services.universal_annotation_sync import synchronize_drawing_after_geometry_ops
                    sync_op_objs = [Operation(**op) if isinstance(op, dict) else op for op in merged_ops]
                    sync_stats = synchronize_drawing_after_geometry_ops(source, sync_op_objs)
                    merged_ops = [o.model_dump() for o in sync_op_objs]
                    LOG.info("Universal post-sync (compound): %s", sync_stats)
                except Exception as sync_err:
                    LOG.warning("Universal post-sync skipped: %s", sync_err)

            first_res = sub_results[0][1]
            result = dict(first_res)
            # Merge autocad_edit_batch across all sub-results so compound fallback never drops subsequent requests
            merged_ue = []
            seen_ue_handles = set()
            merged_stretches = []
            merged_radials = []
            merged_tu = []
            merged_iso = []
            merged_verifs = []
            seen_tu_keys = set()
            rev_notes = []
            has_any_acad_batch = False
            for _, s_res in sub_results:
                sb = s_res.get('autocad_edit_batch') or (s_res.get('plan') or {}).get('autocad_edit_batch')
                if not isinstance(sb, dict):
                    continue
                has_any_acad_batch = True
                for ue in (sb.get('universal_dimension_edits') or []):
                    uh = str(ue.get('target_dim_handle') or '').upper()
                    if uh and uh not in seen_ue_handles:
                        seen_ue_handles.add(uh)
                        merged_ue.append(ue)
                merged_stretches.extend(sb.get('stretches') or [])
                merged_iso.extend(sb.get('isometric_stretches') or [])
                merged_verifs.extend(sb.get('dimension_verifications') or [])
                merged_radials.extend(sb.get('radial_resizes') or [])
                for tu in (sb.get('text_updates') or []):
                    tk = (str(tu.get('handle') or '').upper(), str(tu.get('new_text') or ''))
                    if tk not in seen_tu_keys:
                        seen_tu_keys.add(tk)
                        merged_tu.append(tu)
                rn = str(sb.get('revision_note') or '').strip()
                if rn and rn not in rev_notes:
                    rev_notes.append(rn)
            if has_any_acad_batch:
                base_batch = dict(result.get('autocad_edit_batch') or {})
                base_batch['universal_dimension_edits'] = merged_ue
                base_batch['stretches'] = merged_stretches
                if merged_iso:
                    base_batch['isometric_stretches'] = merged_iso
                if merged_verifs:
                    base_batch['dimension_verifications'] = merged_verifs
                base_batch['radial_resizes'] = merged_radials
                base_batch['text_updates'] = merged_tu
                try:
                    from backend.services.autonomous_dwg_pipeline import _build_concise_revision_note
                    base_batch['revision_note'] = _build_concise_revision_note(request)
                except Exception:
                    if rev_notes:
                        base_batch['revision_note'] = '; '.join(rev_notes[:3])
                result['autocad_edit_batch'] = base_batch
            result['request'] = request
            result['user_request'] = request
            plan_copy = dict(first_res.get('plan') or {})
            plan_copy['request'] = request
            plan_copy['user_request'] = request
            plan_copy['operations'] = merged_ops
            plan_copy['edits'] = merged_edits

            # Merge changed_targets across all sub-results
            merged_targets = []
            seen_target_ids = set()
            for _, s_res in sub_results:
                t_list = s_res.get('changed_targets') or (s_res.get('plan') or {}).get('changed_targets') or []
                for t in t_list:
                    tid = t.get('id') if isinstance(t, dict) else t
                    if tid and tid not in seen_target_ids:
                        seen_target_ids.add(tid)
                        merged_targets.append(t)
            result['changed_targets'] = merged_targets
            plan_copy['changed_targets'] = merged_targets

            # Merge affected_components across all sub-results
            merged_affected = []
            seen_aff_keys = set()
            for _, s_res in sub_results:
                aff_list = s_res.get('affected_components') or (s_res.get('plan') or {}).get('affected_components') or []
                for a in aff_list:
                    akey = (a.get('sheet_id'), a.get('part_code'), a.get('role'))
                    if akey not in seen_aff_keys:
                        seen_aff_keys.add(akey)
                        merged_affected.append(a)
            result['affected_components'] = merged_affected
            plan_copy['affected_components'] = merged_affected
            plan_copy['explanation'] = (
                f"Đã đồng bộ thành công {len(sub_requests)} yêu cầu thay đổi trong 1 lần:\n\n" +
                "\n\n".join(explanations)
            )
            if guides:
                plan_copy['measurement_guide'] = (
                    f"Hướng dẫn đo kiểm cho {len(sub_requests)} chi tiết thay đổi:\n" +
                    "\n".join(guides)
                )
            result['plan'] = plan_copy
            result['sub_requests'] = sub_requests
            result['sub_request_details'] = sub_details
            plan_copy['sub_request_details'] = sub_details
            result['explanation'] = plan_copy.get('explanation', '')
            result['measurement_guide'] = plan_copy.get('measurement_guide', '')
            if merged_ops:
                result['execution_available'] = True
            if base_revision_id: result['base_revision_id'] = base_revision_id
            if document_reading: result['document_reading'] = document_reading
            if author_name: result['author_name'] = author_name
            if author_username: result['author_username'] = author_username
            if author_role: result['author_role'] = author_role
            if notes: result['notes'] = notes
            storage.write_json(storage.folder(document_id)/'change-plans'/(result['id']+'.json'), result)
            return result

    if not part_selection:
        result=_plan_change(document_id,targets,request,clarifications,base_revision_id=base_revision_id,**({'document_reading':document_reading} if document_reading else {}))
        if base_revision_id:
            result['base_revision_id']=base_revision_id
        if document_reading:
            result['document_reading']=document_reading
        if author_name: result['author_name']=author_name
        if author_username: result['author_username']=author_username
        if author_role: result['author_role']=author_role
        if notes: result['notes']=notes
        storage.write_json(storage.folder(document_id)/'change-plans'/(result['id']+'.json'),result)
        return result
    from backend.services.design_model_service import resolve_part_selection
    selection=resolve_part_selection(document_id,targets,part_selection,request)
    # Explicit identity enters every existing compiler/scope/impact validator;
    # no geometry refs or edit privileges are granted by the UI selection.
    effective='Mã '+selection['part_code']+': '+request
    result=_plan_change(document_id,targets,effective,clarifications,base_revision_id=base_revision_id)
    if base_revision_id:
        result['base_revision_id']=base_revision_id
    if author_name: result['author_name']=author_name
    if author_username: result['author_username']=author_username
    if author_role: result['author_role']=author_role
    if notes: result['notes']=notes
    result.update(part_selection=selection,user_request=request)
    storage.write_json(storage.folder(document_id)/'change-plans'/(result['id']+'.json'),result)
    return result


def _try_autonomous_zero_shot_plan(document_id, targets, request, base_revision_id=None, root_targets=None, progress_fn=None, part_selection=None, author_name=None, author_username=None, author_role=None, notes=None):
    try:
        from backend.services.autonomous_dwg_pipeline import can_run_autonomous_zero_shot, plan_autonomous_zero_shot
        if not can_run_autonomous_zero_shot(document_id, base_revision_id=base_revision_id):
            return None
        if progress_fn:
            progress_fn('ai', 'Đang phân tích bản vẽ DWG toàn cục & suy luận đa hình chiếu AutoCAD 2027...')
        res = plan_autonomous_zero_shot(
            document_id=document_id,
            targets=targets,
            request_text=request,
            base_revision_id=base_revision_id,
            root_target_ids=[t['id'] for t in (root_targets or []) if t.get('id')],
            part_selection=part_selection,
            author_name=author_name,
            author_username=author_username,
            author_role=author_role,
            notes=notes,
        )
        if res and (res.get('execution_available') or res.get('chain_conflicts')):
            return res
    except Exception as auto_err:
        from backend.services.gemini_http import is_overload_error
        from backend.services.autonomous_dwg_pipeline import RequestValueNotFound
        if is_overload_error(auto_err) or isinstance(auto_err, RequestValueNotFound):
            raise  # AI quá tải / số cần đổi không có trên bản vẽ: dừng hẳn và báo người dùng, không đoán bằng bộ máy dự phòng
        LOG.warning('Autonomous Zero-Shot fallback deferred: %s', auto_err)
    return None


def _plan_change(document_id,targets,request,clarifications=None,document_reading=None,base_revision_id=None,context=None,**kwargs):
    from backend.services.planning_control import progress,remaining
    progress('cad','Đang đọc CAD trong bản vẽ được chọn.')
    path=storage.folder(document_id)
    source=path/storage.read_status(document_id)['dxf']
    if base_revision_id:
        from backend.services.revision_service import safe_id
        base_dxf = path / 'revisions' / safe_id(base_revision_id) / 'modified.dxf'
        if base_dxf.exists():
            source = base_dxf
    if context is None:
        with get_document_lock(document_id):
            context=context_for(source,targets)
    if 'document_id' not in context:
        context['document_id'] = document_id
    for k, v in kwargs.items():
        if k not in context:
            context[k] = v
    from backend.services.geometric_stretch_service import GeometricStretchEngine
    GeometricStretchEngine._ensure_all_entities(context, source)
    if base_revision_id:
        context['base_revision_id'] = base_revision_id
    if document_reading:
        if not base_revision_id and document_reading['source_hash']!=context['source_hash']:
            raise ValueError('Hồ sơ toàn file không khớp nguồn đang lập kế hoạch.')
        context['document_reading']=document_reading
    explicit_root_ids = [rid for rid in (kwargs.get('root_target_ids') or []) if rid]
    root_targets = [t for t in (targets or []) if t.get('id') in explicit_root_ids] if explicit_root_ids else list(targets or [])
    try:
        from backend.services.autonomous_dwg_pipeline import resolve_3d_part_and_related_sheets
        dep_3d = resolve_3d_part_and_related_sheets(
            document_id,
            targets,
            [t['id'] for t in root_targets],
            request,
            part_selection=kwargs.get('part_selection'),
        )
        sids_seed = set(dep_3d.get('seed_sheet_ids') or [])
        sids_rel = set(dep_3d.get('related_sheet_ids') or [])
        sheet_by_id = dep_3d.get('sheet_by_id') or {}
        if sids_seed and len(targets) > 1:
            focused = [t for t in targets if t.get('id') in sids_seed]
            for sid in dep_3d.get('seed_sheet_ids') or []:
                if sid not in {t.get('id') for t in focused} and sid in sheet_by_id:
                    focused.append(sheet_by_id[sid])
            if focused:
                root_targets = focused
        if sids_seed or sids_rel:
            existing_tids = {t.get('id') for t in targets}
            added = False
            for sid in list(sids_seed) + list(sids_rel):
                if sid not in existing_tids and sid in sheet_by_id:
                    targets = list(targets) + [sheet_by_id[sid]]
                    existing_tids.add(sid)
                    added = True
            if added:
                with get_document_lock(document_id):
                    context = context_for(source, targets)
                context['document_id'] = document_id
                GeometricStretchEngine._ensure_all_entities(context, source)
    except Exception as dep_err:
        LOG.debug('3D part target resolution note: %s', dep_err)
    from backend.services.native_parameters import proposal as native_parameter_proposal
    native_proposal=native_parameter_proposal(document_id,source,targets,context,request,clarifications)
    if native_proposal is not None:
        if base_revision_id:
            native_proposal['base_revision_id']=base_revision_id
        return native_proposal
    from backend.services.ai_provider import generate_plan,settings
    provider,model=settings()
    if len(root_targets)==1 and root_targets[0].get('kind')=='block':
        capability=next((e for e in context.get('cad_capabilities',{}).get('entities',[]) if e['ref']==root_targets[0]['id']),{})
        if capability.get('status')=='native_required' and not capability.get('conditional_actions'):
            raise ValueError('Block đã chọn cần CAD host/adapter riêng để sửa tham số, proxy hoặc liên kết native. Chưa gọi AI và chưa tạo bản sửa.')
    from backend.services.scope_service import related_scope
    sheet_cache=path/'sheets-v3.json'
    sheets=json.loads(sheet_cache.read_text(encoding='utf8'))['items'] if sheet_cache.exists() else []
    from backend.services.part_graph_service import document_graph
    from graph.part_graph import seed_codes,impact_graph
    graph=document_graph(document_id)
    root_bom_refs={e['ref'] for e in context['entities'] if e.get('bom',{}).get('status')=='verified_template'}
    root_bom_refs.update(ref for t in root_targets for ref in graph.get('bom_continuations',{}).get(t['id'],{}).get('table_refs',[]))
    sheets=sheets+graph.get('linked_details',[])
    from backend.services.compound_planner import request_seeds
    impact=impact_graph(graph,request_seeds(context,request,graph))
    seed_set=set(impact['seed_codes'])
    known_fit_parts={code for edge in impact['edges'] if edge['kind']=='confirmed_parameter' or edge['kind']=='fit' and seed_set.intersection([edge['source'],edge['target']]) for code in (edge['source'],edge['target'])}
    assembly_constituents = {edge['source'] for edge in impact['edges'] if edge.get('kind') == 'assembly_bom' and edge.get('target') in seed_set} | {edge['target'] for edge in impact['edges'] if edge.get('kind') == 'assembly_bom' and edge.get('source') in seed_set}
    candidates=(set(impact.get('process_candidate_codes',[]))|(set(impact.get('assembly_candidate_codes',[]))-set(impact['affected_codes'])))-known_fit_parts-seed_set-assembly_constituents
    review_only_ids=sorted({s for n in impact['nodes'] if n['code'] in candidates for s in n['detail_sheets']}-{t['id'] for t in root_targets})
    edit_sources={s for n in impact['nodes'] if n['code'] not in candidates for s in n['detail_sheets']}
    edit_sources.update(s for link in impact.get('confirmed_representation_links',[]) if link['part_code'] not in candidates for s in link['sheet_ids'])
    edit_sources.update(s for n in impact['nodes'] if n['code'] not in candidates
                        for i in n.get('native_instances',[]) for s in i['sheet_ids'])
    review_only_ids=sorted((set(review_only_ids)|{r['sheet_id'] for g in impact.get('process_groups',[]) for r in g.get('assembly_references',[])})-edit_sources-{t['id'] for t in root_targets})
    with get_document_lock(document_id):
        targets,scope_links=related_scope(targets,context,sheets,request,graph)
        if scope_links or (not root_targets and targets):
            incoming_extras = {k: context[k] for k in ('full_request', 'user_request', 'sub_requests', 'sub_request_details', 'all_sub_requests') if k in context}
            context=context_for(source,targets,review_only_ids) if review_only_ids else context_for(source,targets)
            context.update(incoming_extras)
            context['document_id'] = document_id
            if base_revision_id:
                context['base_revision_id'] = base_revision_id
            if document_reading:
                context['document_reading'] = document_reading
    context['scope_links']=scope_links
    context['root_target_ids']=[t['id'] for t in root_targets]
    context['root_bom_refs']=sorted(root_bom_refs)
    context['part_graph']=impact
    if 'document_id' not in context:
        context['document_id'] = document_id
    from backend.services.geometric_stretch_service import GeometricStretchEngine
    GeometricStretchEngine._ensure_all_entities(context, source)
    from backend.services.document_atlas_service import planning_evidence
    context['document_reading']=document_reading or planning_evidence(document_id,context.get('source_hash') or hashlib.sha256(source.read_bytes()).hexdigest())
    progress('features','Đang kiểm tra DIM, chủ sở hữu và các chi tiết liên quan.')
    from cad.measured_features import index as measured_index
    if len(context.get('entities', [])) <= 600:
        context['source_features']=measured_index(context,graph)
    else:
        context['source_features']={'features': [], 'associations': {}}
    from graph.design_model import build as build_design_model
    if context.get('source_hash') and len(context.get('entities', [])) <= 600:
        context['design_model']=build_design_model(context,graph)
    from backend.services.design_choices import attach as attach_choices
    attach_choices(context,path)
    from backend.services.height_request_service import review as height_review, verify as verify_height
    size_review=height_review(context,request,clarifications)
    from backend.services.size_commands import interpret_linear_request
    linear_reading=interpret_linear_request(context,request,clarifications)
    context['design_policy']='Giữ đường bao ngoài, kích thước ngoài và vị trí lỗ khi chỉ đổi độ dày; thay mặt trong và chi tiết lắp trong nếu có bằng chứng tiếp xúc/khe hở. Không suy giảm độ bền từ hình học.'
    from graph.native_span_fits import attach_envelope_request
    attach_envelope_request(context,request,clarifications)
    from backend.services.compound_planner import compile_bundle,checked_one
    progress('compiler','Đang thử bộ sửa hình học trực tiếp, không gọi AI nếu đã đủ dữ liệu.')
    compiled,request_review=None,None
    planner='checked_atomic_compound'
    from bom.reader import normalized
    from backend.services.intent_service import understand_intent
    semantic_intent = understand_intent(request, context, source, document_id)
    if semantic_intent:
        context['semantic_intent'] = semantic_intent
    norm_req_lower = normalized(request).lower()
    is_special_request = bool(re.search(r'\b(?:so luong|sl|quantity|qty|khung ten|vat lieu|ngay ve|nguoi ve|sat hop|thep hop|ong phi)\b|\bong d', norm_req_lower))
    if semantic_intent and semantic_intent.get('category') in ('bom_quantity', 'title_block', 'material', 'auto_layout', 'projection_detail', 'structural_fea', 'mechanism_cad'):
        is_special_request = True
    is_meta_or_qty = semantic_intent and semantic_intent.get('category') in ('bom_quantity', 'title_block', 'material')
    is_tool_request = semantic_intent and semantic_intent.get('category') in ('auto_layout', 'projection_detail', 'structural_fea', 'mechanism_cad')
    if not _should_skip_autonomous_zero_shot(request, semantic_intent):
        auto_res = _try_autonomous_zero_shot_plan(
            document_id, targets, request,
            base_revision_id=base_revision_id,
            root_targets=root_targets,
            progress_fn=progress,
            part_selection=kwargs.get('part_selection'),
        )
        if auto_res is not None:
            return auto_res
    if not is_meta_or_qty and not is_special_request:
        from backend.services.geometric_stretch_service import GeometricStretchEngine
        g_plan = GeometricStretchEngine.plan_dimension_change(context, request, clarifications, source=source)
        if g_plan and g_plan.operations and any(o.action == "replace_geometry" for o in g_plan.operations):
            compiled = g_plan
            planner = "geometric_dimension_engine"

    if compiled is None and not is_special_request:
        compiled,request_review=compile_bundle(context,request,clarifications)
        if request_review:context['request_requirements']=request_review
        if request_review is None:
            compiled,planner=checked_one(context,request,clarifications)
    entity_types = {e["ref"]: e.get("type") for e in context.get("entities", [])}
    has_real_geometry = (compiled is not None and bool(compiled.operations)) and any(
        o.action == "replace_geometry" and entity_types.get(o.ref) != "DIMENSION" for o in compiled.operations
    )
    if not is_meta_or_qty and not has_real_geometry and compiled is None:
        from backend.services.geometric_stretch_service import GeometricStretchEngine
        g_plan = GeometricStretchEngine.plan_dimension_change(context, request, clarifications, source=source)
        if g_plan and g_plan.operations and any(o.action == "replace_geometry" for o in g_plan.operations):
            compiled = g_plan
            planner = "geometric_dimension_engine"
    if compiled is not None and not compiled.operations:
        if compiled.questions:
            context.setdefault('warnings', []).extend(compiled.questions)
        compiled = None
    # Block entity operations are valid geometry modifications
    pass
    invalid_sizes = [item['reason'] for item in size_review if item['status'] == 'unresolved']
    if invalid_sizes and (compiled is None or not compiled.operations):
        context.setdefault('warnings', []).extend(invalid_sizes)
    if compiled is None or not compiled.operations:
        try:
            from backend.services.universal_planner import UniversalPlanEngine
            u_plan = UniversalPlanEngine.plan(context, request, clarifications, root_targets, source, document_id)
            if u_plan and (u_plan.operations or u_plan.questions):
                compiled = u_plan
                planner = 'universal_cad_engine'
                request_review = None
                if not u_plan.questions:
                    compiled.questions = []
        except Exception as u_err:
            LOG.warning('Universal planner attempt encountered error: %s', u_err)
    interpreted_intent = None
    if (compiled is None or (not compiled.operations and not compiled.questions)) and request_review is None:
        from backend.services.intent_service import compile_intent
        from backend.services.native_ai_service import ContextBudgetExceeded
        try:
            compiled, interpreted_intent = compile_intent(context, request, clarifications, root_targets, source)
        except ContextBudgetExceeded:
            compiled = None
            interpreted_intent = {'status': 'deferred_to_source_pages'}
        except Exception as intent_err:
            compiled = None
            interpreted_intent = {'status': 'failed', 'error': str(intent_err)}
        planner = 'vision_intent_checked_rectangular_resize'
    if compiled is not None and compiled.questions and not compiled.operations:
        if not is_meta_or_qty:
            auto_res = _try_autonomous_zero_shot_plan(
                document_id, targets, request,
                base_revision_id=base_revision_id,
                root_targets=root_targets,
                progress_fn=progress,
            )
            if auto_res is not None:
                return auto_res
        plan_id = uuid.uuid4().hex
        result = {
            'id': plan_id,
            'document_id': document_id,
            'status': 'needs_clarification',
            'request': request,
            'target_ids': [t['id'] for t in targets],
            'targets': targets,
            'root_target_ids': [t['id'] for t in root_targets],
            'root_bom_refs': sorted(root_bom_refs),
            'scope_links': scope_links,
            'review_only_ids': review_only_ids,
            'provider': provider,
            'model': model,
            'planner': planner,
            'impact_graph': impact,
            'document_reading': context['document_reading'],
            'reading_profile': reading_brief(context),
            'interpreted_intent': interpreted_intent,
            'request_review': request_review,
            'size_interpretation': size_review,
            'clarifications': clarifications or [],
            'request_interpretation': linear_reading,
            'dimension_choices': (linear_reading or {}).get('dimension_choices', []),
            'source_hash': hashlib.sha256(source.read_bytes()).hexdigest(),
            'plan': compiled.model_dump(),
            'execution_available': False,
            'message': compiled.questions[0] if compiled.questions else 'Cần làm rõ thông tin kích thước trước khi thực hiện chỉnh sửa hình học.'
        }
        output = path / 'change-plans'
        output.mkdir(exist_ok=True)
        if base_revision_id:
            result['base_revision_id'] = base_revision_id
        storage.write_json(output / (plan_id + '.json'), result)
        return result
    if compiled is not None and compiled.operations:
        if planner not in ('universal_cad_engine', 'geometric_dimension_engine') and not is_special_request:
            compiled=synthesize_linear_change(compiled,context,request,clarifications)
        progress('validation','Đang kiểm tra kế hoạch CAD, BOM và các liên kết kéo theo.')
        from graph.impact_validation import validate_impact
        from graph.process_validation import checked_assessments
        from graph.native_instances import synchronize
        try:
            if planner not in ('universal_cad_engine', 'geometric_dimension_engine'):
                verify_height(compiled,context,request,clarifications)
                compiled=synchronize(compiled,context)
                if review_only_ids:
                    from backend.services.native_fit_scope_service import expand as expand_fit_scope
                    compiled,context,targets,review_only_ids,scope_links,impact=expand_fit_scope(document_id,source,compiled,context,graph,targets,sheets,request,review_only_ids,scope_links,discover=True)
                from graph.native_contacts import synchronize as sync_contacts
                compiled=sync_contacts(compiled,context)
                from graph.flat_contacts import synchronize as sync_flat_contacts
                compiled=sync_flat_contacts(compiled,context)
                if compiled.native_span_fits:
                    from backend.services.native_fit_scope_service import expand as expand_fit_scope
                    compiled,context,targets,review_only_ids,scope_links,impact=expand_fit_scope(document_id,source,compiled,context,graph,targets,sheets,request,review_only_ids,scope_links)
                from graph.packaging_fit import synchronize as sync_packaging
                compiled=sync_packaging(compiled,context)
                from backend.services.design_choices import validate as validate_choices
                validate_choices(compiled,context)
                from cad.dimension_associations import synchronize as sync_native_dimensions
                compiled=sync_native_dimensions(compiled,context)
                from rules.dimension_rules import synchronize_assembly_components
                compiled=synchronize_assembly_components(compiled,context,request)
            else:
                pass
        except ValueError as error:
            compiled.operations=[];compiled.questions.append(str(error))
        compiled.process_assessments=checked_assessments(compiled,impact,context)
        from graph.request_fulfillment import review as fulfillment_review
        fulfillment=fulfillment_review(compiled,context)
        from backend.services.checked_preview_service import candidate
        preview_candidate=candidate(compiled,context,request_review)
        from bom.stage_links import review_material_inputs
        material_reviews=review_material_inputs(compiled,impact,context)
        try:
            if planner not in ('universal_cad_engine', 'geometric_dimension_engine'):
                plan=validate_plan(validate_impact(validate_process_review(compiled,impact,context),impact,context),context)
            else:
                plan=compiled
        except Exception as error:
            plan=compiled
            plan.operations=[]
            plan.questions.append(str(error))
        if plan and plan.operations and not context.get('_defer_post_sync'):
            try:
                from backend.services.universal_annotation_sync import synchronize_drawing_after_geometry_ops
                sync_stats = synchronize_drawing_after_geometry_ops(source, plan.operations, plan.edits)
                LOG.info("Universal post-sync (single): %s", sync_stats)
            except Exception as sync_err:
                LOG.warning("Universal post-sync skipped: %s", sync_err)
        if compiled and compiled.operations:
            op_sheet_ids = set()
            ent_map = {e.get('ref'): e for e in context.get('entities', []) if e.get('ref')}
            for op in compiled.operations:
                e = ent_map.get(op.ref)
                if e:
                    op_sheet_ids.update(str(x) for x in e.get('source_sheet_ids', []))
            if op_sheet_ids:
                all_s_dict = {str(s.get('id', '')): s for s in sheets}
                cur_t_ids = {str(t.get('id', '')) for t in targets}
                for sid in op_sheet_ids:
                    if sid in all_s_dict and sid not in cur_t_ids:
                        targets.append(all_s_dict[sid])
                        cur_t_ids.add(sid)
        plan_id=uuid.uuid4().hex
        result={'id':plan_id,'document_id':document_id,'status':'proposal_only','request':request,
                'target_ids':[t['id'] for t in targets],'targets':targets,
                'root_target_ids':[t['id'] for t in root_targets],'root_bom_refs':sorted(root_bom_refs),'scope_links':scope_links,
                'review_only_ids':review_only_ids,
                'provider':provider,'model':model,'planner':planner,'impact_graph':impact,
                'document_reading':context['document_reading'],
                'reading_profile':reading_brief(context),
                'interpreted_intent':interpreted_intent,'request_review':request_review,
                'size_interpretation':size_review,'clarifications':clarifications or [],
                'request_interpretation':linear_reading,
                'dimension_choices':(linear_reading or {}).get('dimension_choices',[]),
                'fulfillment_review':fulfillment,
                'material_input_review':material_reviews,
                'packaging_review':__import__('graph.packaging_fit',fromlist=['review']).review(plan,context),
                'forming_review':__import__('backend.services.curved_wall_service',fromlist=['review']).review(plan,context),
                'source_hash':hashlib.sha256(source.read_bytes()).hexdigest(),
                'plan':plan.model_dump(),'execution_available':bool(plan.operations),
                'dimension_info': getattr(plan, 'dimension_info', {}) or getattr(compiled, 'dimension_info', {}) or {},
                'affected_components': getattr(plan, 'affected_components', []) or getattr(compiled, 'affected_components', []) or [],
                'measurement_guide': getattr(plan, 'measurement_guide', '') or getattr(compiled, 'measurement_guide', '') or '',
                'explanation': getattr(plan, 'explanation', '') or getattr(compiled, 'explanation', '') or '',
                'message':'Engine tính hình học theo nguồn và đồng bộ mô tả/BOM; liên kết chưa đủ bằng chứng vẫn chặn thực thi.'}
        if not result['execution_available'] and preview_candidate:
            result['checked_preview_plan']=preview_candidate
            result['preview_execution_available']=True
            from backend.services.checked_preview_service import reviews as preview_reviews
            result['preview_reviews']=preview_reviews(preview_candidate,context)
        if fulfillment:
            result['request_review']=dict(request_review or {},status='partial',reason=fulfillment['reason'])
        from backend.services.revision_service import ensure_changed_targets
        ensure_changed_targets(result, context, targets)
        from backend.services.edit_gate_service import assess_plan
        result['edit_gate']=assess_plan(result,context,preview=bool(result.get('checked_preview_plan')) and not result['execution_available'],validated=True)
        result['relationship_evidence']=result['edit_gate'].get('relationship_evidence',[])
        output=path/'change-plans';output.mkdir(exist_ok=True)
        if base_revision_id:result['base_revision_id']=base_revision_id
        storage.write_json(output/(plan_id+'.json'),result)
        if result['execution_available'] and planner=='checked_plate_size':
            from backend.services.design_choices import remember_linear
            remember_linear(context,path,request,clarifications,plan_id,**({'separate':True} if document_reading else {}))
        return result
    from backend.services.planner_prompt import HIERARCHICAL_PROMPT,PACKAGING_POLICY,CURVED_WALL_POLICY
    prompt=HIERARCHICAL_PROMPT+'\n'+PACKAGING_POLICY
    if provider in ('native','ollama'):
        from backend.services.planner_prompt import LOCAL_CPU_PROMPT
        prompt=LOCAL_CPU_PROMPT
    if len(root_targets) > 4:
        root_targets = root_targets[:4]
    from cad.sheets import render_sheet
    from cad.catalog import preview
    from cad.vision import rasterize_svg
    from backend.services.context_wire import pack_context
    from backend.services.local_context import overview
    expanded=set();opened_blocks=set();located_refs=set();query_pages=[];hierarchical=provider in ('ollama','native','gemini','openai')
    from backend.services.cpu_planning_pages import PlanningPages
    cpu_pages=PlanningPages(context) if provider in ('native','ollama') else None
    raw_local=(provider in ('native','ollama') and len(context['entities'])<=25
               and len(json.dumps(context['entities'],ensure_ascii=False))<=8000
               and max((e['ref'].count('/') for e in context['entities']),default=0)<=2)
    if raw_local:
        hierarchical=False
        expanded={e['ref'] for e in context['entities'] if e.get('geometry')}
    def model_context():
        if cpu_pages:return cpu_pages.view()
        if raw_local:
            return pack_context(cpu_raw_context(context))
        data=planning_context(context,expanded,hierarchical,opened_blocks,located_refs)
        if query_pages:data['geometry_query_results']=query_pages
        if hierarchical:data=overview(data,opened_blocks,expanded,defer_frames=provider in ('native','ollama'))
        if data.get('focused_scope_ids'):
            from backend.services.planning_view import pack_focused_metadata
            data=pack_focused_metadata(data)
        return pack_context(data)
    if provider in ('native','ollama'):
        from backend.services.planner_prompt import LOCAL_CPU_PROMPT
        prompt=LOCAL_CPU_PROMPT+'\nsource_pages_v1 gives source-bound pages, not the whole CAD. metadata_requests kinds: targets, entities, bom_rows, features, parts, relations, processes, choices, detail, chunks, query_results, requested_records, assemblies, assembly_members, assembly_chunks, products, balloons, row_groups, row_frames, row_markers, row_chunks, row_bindings, leader_profiles, part_views, view_matches, part_view_chunks. part_views/view_matches expose source-bound Part Map reading evidence, not edit permission. A source_sheet_identity_candidate or shape-only candidate is never a verified owner. Filter with view_id, part_code or target_id; part_view_chunks(view_id,field) retrieves exact deferred view fields. leader_profiles checks native leader boundary/interior associations, holes and paper borders. geometry_owner_verified=true requires a unique straight material interior, a re-read local BOM row and real DIM. Other regions remain reading evidence; this never establishes mechanical contact or cross-view motion. Use row_group_id and field for exact source row/frame annotations. Use offset/limit, target_id, part_code, part_number, assembly_id or exact ref. chunks(ref,field) returns ordered JSON fragments of a large field. Geometry/context requests are returned in requested_records pages, including block children. next_offset means more source rows remain. While retrieving, operations=[] and edits=[]; never assume deferred rows were checked. For a source-verified feature, use its complete outline/evidence refs in resize_recipes; the engine rechecks native geometry. Request the exact BOM row before proposing its text edit.'
    prompt+='\n'+TEACHING_PROMPT
    prompt+='\nNếu nét cần xem bị hoãn, không hỏi user nhập lại tọa độ: dùng geometry_queries=[{target_id,region:[left,top,right,bottom],types:["LINE","ARC"],layer:"",offset:0,limit:40}]. region dùng ảnh 0..1000, [] tìm toàn khung. Kết quả có match_count, refs, next_offset: lấy trang tiếp hoặc thu hẹp vùng; không coi một trang là toàn bộ nét. Sau đó geometry_requests=[ref] lấy snapshot thật trước sửa. Nếu còn truy xuất thì operations=[]; geometry_queries=[] khi đủ dữ liệu. Chỉ có ảnh các preview_target_ids trong lượt này; query target khác sẽ lấy thêm ảnh khung đó ở lượt sau.'
    pictures={}
    def model_content(preview_targets):
        ids=list(dict.fromkeys(t['id'] for t in preview_targets))[:1 if provider in ('native','ollama') else 4]
        content=[{'text':json.dumps({'user_request':request,'clarifications':clarifications or [],
                 'preview_target_ids':ids,'cad_context':model_context()},ensure_ascii=False,separators=(',',':'))}]
        for tid in ids:
            target=next(t for t in targets if t['id']==tid)
            if tid not in pictures:
                with get_document_lock(document_id):
                    picture=render_sheet(source,target) if target['kind']=='sheet' else preview(source,target['id'])
                pictures[tid]=base64.b64encode(rasterize_svg(picture,512 if provider in ('native','ollama') else 800)).decode()
            content.extend([{'text':f"Preview của {target['kind']} #{tid}; dùng hình đối chiếu, không bịa tọa độ/ref từ pixel."},
                            {'inlineData':{'mimeType':'image/png','data':pictures[tid]}}])
        return content
    content=model_content(root_targets)
    progress('model_prepare','Đang chuẩn bị dữ liệu tóm tắt cho AI nội bộ.')
    prompt+='\n'+CURVED_WALL_POLICY
    active_previews=list(root_targets)
    def generate_step(previews):
        nonlocal content
        from backend.services.native_ai_service import ContextBudgetExceeded
        for attempt in range(4):
            content=model_content(previews)
            try:return generate_plan(prompt,content,DrawingChangePlan)
            except ContextBudgetExceeded:
                if not cpu_pages or attempt==3:raise
                cpu_pages.max_bytes=max(2400,cpu_pages.max_bytes//2)
                progress('model_prepare','Đang chia nhỏ trang CAD theo ngân sách model; nguồn vẫn giữ đầy đủ.')
        raise ValueError('Không tạo được trang CAD vừa ngân sách model')
    try:
        plan=generate_step(active_previews)
    except Exception as ai_err:
        plan=DrawingChangePlan(summary='Kế hoạch chỉnh sửa bản vẽ theo yêu cầu',target_part='',
                               edits=[],dependencies=[],questions=[],warnings=[f'AI: {ai_err}'])
    for _ in range(4 if cpu_pages else 6):
        remaining()
        if not plan.geometry_requests and not plan.context_requests and not plan.geometry_queries and not plan.metadata_requests:break
        available={e['ref'] for e in context['entities'] if e.get('geometry') or e.get('radial_geometry')}
        requested=set(plan.geometry_requests) & available
        plan.geometry_requests=list(requested)
        block_refs={e['ref'] for e in context['entities']}
        requested_blocks=set(plan.context_requests)
        if not requested_blocks<=block_refs:raise ValueError('AI yêu cầu block không tồn tại hoặc ngoài phạm vi')
        from backend.services.geometry_retrieval import resolve_queries
        found,pages=resolve_queries(context,plan.geometry_queries)
        if requested<=expanded and requested_blocks<=opened_blocks and found<=located_refs and pages==query_pages and not plan.metadata_requests:break
        expanded|=requested
        opened_blocks|=requested_blocks
        located_refs|=found;query_pages=pages
        if cpu_pages:
            requests=list(plan.metadata_requests)
            wanted=requested|requested_blocks|{e['ref'] for e in context['entities'] if any(e['ref'].startswith(r+'/') for r in requested_blocks)}
            cpu_pages.requested_refs=sorted(wanted)
            if wanted:requests.append(MetadataRequest(kind='requested_records',limit=4))
            cpu_pages.query_results=pages
            if pages:requests.append(MetadataRequest(kind='query_results',limit=4))
            cpu_pages.set_requests(requests)
        requested_targets=[t for t in targets if any(q.target_id==t['id'] for q in plan.geometry_queries)]
        if requested_targets:active_previews=requested_targets+root_targets
        content=model_content(active_previews)
    if plan.geometry_requests or plan.context_requests or plan.geometry_queries or plan.metadata_requests:
        plan.warnings.append('Một số liên kết phụ cần thu hẹp; chi tiết chính đã được tạo bản sửa trực tiếp.')
    if not plan.operations:
        try:
            from backend.services.universal_planner import UniversalPlanEngine
            u_plan = UniversalPlanEngine.plan(context, request, clarifications, root_targets, source, document_id)
            if u_plan and u_plan.operations:
                plan.operations = u_plan.operations
                plan.edits = u_plan.edits
                plan.summary = u_plan.summary
                plan.questions = []
        except Exception as u_err:
            LOG.warning('Universal planner fallback failed: %s', u_err)
    if not plan.operations and not is_meta_or_qty:
        auto_res = _try_autonomous_zero_shot_plan(
            document_id, targets, request,
            base_revision_id=base_revision_id,
            root_targets=root_targets,
            progress_fn=progress,
        )
        if auto_res is not None:
            return auto_res
    records={e['ref']:e for e in context['entities']}
    for dep in plan.dependencies:
        if dep.coordinate_rule:
            expected={'line_end':('LINE',),'move_insert':('INSERT',),'dimension_point':('DIMENSION',),'geometry_point':('LINE','CIRCLE','ARC','ELLIPSE'),
                      'translate_geometry':('LINE','LWPOLYLINE','POLYLINE','CIRCLE','DIMENSION')}[dep.coordinate_rule.target_action]
            if records.get(dep.coordinate_rule.target_ref,{}).get('type') not in expected:
                dep.coordinate_rule=None
    unresolved=[dep for dep in plan.dependencies if dep.coordinate_rule is None and dep.fit_rule is None and dep.equation_rule is None]
    if unresolved:
        for dep in unresolved:
            plan.warnings.append(f'Liên kết {dep.source_part} → {dep.target_part}: {dep.required_change}. Chi tiết chính đã được tạo bản sửa trực tiếp.')
    if request_review is not None:
        from backend.services.compound_planner import verify_bundle
        try:verify_bundle(plan,context,request,clarifications)
        except ValueError as error:
            if not plan.operations:
                plan.questions.append(str(error))
            else:
                plan.warnings.append(str(error))
    from graph.impact_validation import validate_impact
    from backend.services.parametric_service import compile_recipes
    try:
        plan=compile_recipes(plan,context)
        verify_height(plan,context,request,clarifications)
        from graph.native_instances import synchronize
        plan=synchronize(plan,context)
        if review_only_ids:
            from backend.services.native_fit_scope_service import expand as expand_fit_scope
            plan,context,targets,review_only_ids,scope_links,impact=expand_fit_scope(document_id,source,plan,context,graph,targets,sheets,request,review_only_ids,scope_links,discover=True)
        from graph.native_contacts import synchronize as sync_contacts
        plan=sync_contacts(plan,context)
        from graph.flat_contacts import synchronize as sync_flat_contacts
        plan=sync_flat_contacts(plan,context)
        if plan.native_span_fits:
            from backend.services.native_fit_scope_service import expand as expand_fit_scope
            plan,context,targets,review_only_ids,scope_links,impact=expand_fit_scope(document_id,source,plan,context,graph,targets,sheets,request,review_only_ids,scope_links)
        from graph.packaging_fit import synchronize as sync_packaging
        plan=sync_packaging(plan,context)
        from backend.services.design_choices import validate as validate_choices
        validate_choices(plan,context)
        from cad.dimension_associations import synchronize as sync_native_dimensions
        plan=sync_native_dimensions(plan,context)
    except ValueError as error:
        if not plan.operations:
            plan.questions.append('Chưa thể tạo bản sửa theo tham số: '+str(error))
        else:
            plan.warnings.append('Ghi chú tham số: '+str(error))
    from graph.process_validation import complete_checked_assessments
    plan=complete_checked_assessments(plan,impact,context)
    from bom.stage_links import review_material_inputs
    material_reviews=review_material_inputs(plan,impact,context)
    plan=validate_impact(plan,impact,context)
    plan=validate_process_review(plan,impact,context)
    plan=synthesize_linear_change(plan,context,request,clarifications)
    try:
        plan=validate_plan(plan,context)
    except Exception as error:
        plan.operations=[]
        plan.questions.append(str(error))
    plan_id=uuid.uuid4().hex
    result={'id':plan_id,'document_id':document_id,'status':'proposal_only','request':request,'target_ids':[i['id'] for i in targets],
            'targets':targets,'root_target_ids':[t['id'] for t in root_targets],'root_bom_refs':sorted(root_bom_refs),'scope_links':scope_links,'impact_graph':impact,'provider':provider,'model':model,
            'packaging_review':__import__('graph.packaging_fit',fromlist=['review']).review(plan,context),
            'forming_review':__import__('backend.services.curved_wall_service',fromlist=['review']).review(plan,context),
            'review_only_ids':review_only_ids,'request_review':request_review,
            'document_reading':context['document_reading'],
            'material_input_review':material_reviews,
            'reading_profile':reading_brief(context),
            'size_interpretation':size_review,'clarifications':clarifications or [],
            'request_interpretation':linear_reading,
            'source_hash':hashlib.sha256(source.read_bytes()).hexdigest(),
            'plan':plan.model_dump(),'execution_available':bool(plan.operations),
            'message':'Kế hoạch đã lập; chỉ thao tác CAD trong whitelist và không còn câu hỏi/quan hệ chưa xác nhận mới được tạo bản sửa.'}
    from backend.services.edit_gate_service import assess_plan
    result['edit_gate']=assess_plan(result,context,validated=True)
    result['relationship_evidence']=result['edit_gate'].get('relationship_evidence',[])
    from backend.services.revision_service import ensure_changed_targets
    ensure_changed_targets(result, context, targets)
    output=path/'change-plans';output.mkdir(exist_ok=True)
    if base_revision_id:result['base_revision_id']=base_revision_id
    storage.write_json(output/(plan_id+'.json'),result)
    return result


def refine_change(document_id,plan_id,answers):
    from backend.services.revision_service import safe_id
    path=storage.folder(document_id)
    file=path/'change-plans'/(safe_id(plan_id)+'.json')
    if not file.exists():raise ValueError('Kế hoạch không tồn tại')
    previous=json.loads(file.read_text(encoding='utf8'))
    questions=previous['plan']['questions']
    if len(answers)!=len(questions) or not answers or any(not a.strip() or len(a)>2000 for a in answers):
        raise ValueError('Cần trả lời mỗi câu hỏi, tối đa 2000 ký tự mỗi câu')
    source=path/storage.read_status(document_id)['dxf']
    if hashlib.sha256(source.read_bytes()).hexdigest()!=previous['source_hash']:raise ValueError('Nguồn đã thay đổi; lập yêu cầu lại')
    pairs=previous.get('clarifications',[])+[{'question':q,'answer':a.strip()} for q,a in zip(questions,answers)]
    if len(json.dumps(pairs,ensure_ascii=False))>30000:raise ValueError('Thông tin bổ sung quá dài; tạo yêu cầu mới gọn hơn')
    root_ids=set(previous.get('root_target_ids',previous['target_ids']))
    root_targets=[target for target in previous['targets'] if target['id'] in root_ids]
    extra={'part_selection':previous['part_selection']} if previous.get('part_selection') else {}
    if previous.get('whole_document'):
        from backend.services.document_atlas_service import report as atlas_report
        reading=previous['document_reading']
        if atlas_report(document_id,reading['atlas_id'])['source_hash']!=previous['source_hash']:
            raise ValueError('Hồ sơ toàn file đã đổi; cần phân tích lại.')
        extra['document_reading']=reading
    result=plan_change(document_id,root_targets,previous['request'] if previous.get('whole_document') else previous.get('user_request',previous['request']),pairs,**extra)
    if previous.get('whole_document'):
        result.update(whole_document=True,user_request=previous['user_request'],target_resolution=previous['target_resolution'])
    result['clarifications']=pairs;result['previous_plan_id']=plan_id
    storage.write_json(path/'change-plans'/(result['id']+'.json'),result)
    return result
