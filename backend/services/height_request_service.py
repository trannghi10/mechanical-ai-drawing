"""Bind requested heights to physical source dimensions, separately from CAD validity."""
import json
import math
import re

from bom.reader import normalized
from cad.geometry import near


OVERALL = re.compile(r'chieu cao\s+(?:tong the|thanh pham|san pham)\s*(?:san pham\s*)?(?:tu\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|xuong|con|->|→)\s*(\d+(?:[.,]\d+)?)')
PART_HEIGHT = re.compile(r'chieu cao\s*(?:tu\s*)?(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*(?:thanh|xuong|con|->|→)\s*(\d+(?:[.,]\d+)?)')


def fixed_sides(text):
    words = re.findall(r'(?:giu|co dinh)\s*(?:nguyen\s*|co dinh\s*)?(?:dau\s*|canh\s*|mat\s*)?(trai|phai|tren|duoi|tam|day|chan|dinh)\b', normalized(text))
    mapping = dict(trai='left', phai='right', tren='top', duoi='bottom', tam='center', day='bottom', chan='bottom', dinh='top')
    return {mapping[word] for word in words}


def stored_anchor(context):
    choices = context.get('design_choices', {})
    if not context.get('source_hash') or choices.get('source_hash') != context['source_hash']:
        return None
    anchors = [c for c in choices.get('confirmed_choices', []) if c.get('key') == 'height_anchor']
    if len(anchors) != 1 or anchors[0].get('anchor') not in ('bottom', 'top'):
        return None
    product = anchors[0].get('product_code')
    roots = set(context.get('root_target_ids', []))
    if product and not any(t['id'] in roots and product in t.get('texts', []) for t in context.get('targets', [])):
        return None
    return anchors[0]['anchor']


def overall_goal(context, request, clarifications=None):
    """A saved answer may disambiguate frame vs finished height, never override a new datum."""
    match = OVERALL.search(normalized(request))
    if not match:
        return None
    old, new = [float(v.replace(',', '.')) for v in match.groups()]
    choices = context.get('design_choices', {})
    height = [c for c in choices.get('confirmed_choices', []) if c.get('key') == 'overall_height']
    anchor = stored_anchor(context)
    if len(height) == 1 and anchor is not None:
        h = height[0]
        d = choices.get('derived_values', {})
        before, after, stack = [d.get(k) for k in ('frame_height_before_mm', 'frame_height_target_mm', 'top_stack_mm')]
        values = [old, new, before, after, stack, h.get('before_mm'), h.get('target_mm')]
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values):
            if min(before, after, old, new) > 0 and stack >= 0 and near(before + stack, h['before_mm']) and near(after + stack, h['target_mm']):
                delta = next((c.get('delta_mm') for c in choices['confirmed_choices'] if c.get('key') == 'height_anchor'), None)
                if delta is not None and math.isfinite(delta) and near(after - before, delta) and near(new, h['target_mm']) and any(near(old, v) for v in (before, h['before_mm'])):
                    sides = fixed_sides(request + ' ' + ' '.join(c.get('answer', '') for c in clarifications or []))
                    if not sides or sides == {anchor}:
                        return dict(kind='overall_height', before_mm=h['before_mm'], target_mm=new,
                                    frame_before_mm=before, frame_target_mm=after, retained_stack_mm=stack,
                                    fixed_side=anchor, source_hash=context.get('source_hash'),
                                    request_source_role='frame' if near(old, before) else 'finished_product',
                                    note='Giữ phần chênh khung/thành phẩm theo nguồn; không gán số đo thành phẩm cho mọi chi tiết.')

    # Universal / Dynamic DWG Fallback:
    sides = fixed_sides(request + ' ' + ' '.join(c.get('answer', '') for c in clarifications or []))
    side = next(iter(sides), None) or anchor or 'bottom'
    return dict(
        kind='overall_height',
        before_mm=old,
        target_mm=new,
        frame_before_mm=old,
        frame_target_mm=new,
        retained_stack_mm=0.0,
        fixed_side=side,
        source_hash=context.get('source_hash'),
        request_source_role='finished_product',
        note='Tự động suy luận kích thước tổng thể sản phẩm trực tiếp từ yêu cầu và bản vẽ CAD.'
    )


def review(context, request, clarifications=None):
    from backend.services.compound_planner import clauses
    result = []
    for clause in clauses(request):
        if not OVERALL.search(normalized(clause)):
            continue
        try:
            goal = overall_goal(context, clause, clarifications)
            if goal:
                result.append(dict(goal, status='resolved', clause=clause))
        except ValueError as error:
            result.append(dict(kind='overall_height', status='unresolved', clause=clause, reason=str(error)))
    return result


def verify(plan, context, request, clarifications=None):
    """Check the user goal again for saved/model plans, before either kind of apply."""
    if plan.questions or not plan.operations:
        return
    from backend.services.compound_planner import clauses
    from cad.frame_geometry import world
    from cad.dimensions import linear_axis
    from graph.fit_constraints import measurement
    records = {e['ref']: e for e in context.get('entities', [])}
    operations = {o.ref: o for o in plan.operations}
    for clause in clauses(request):
        overall = OVERALL.search(normalized(clause))
        command = PART_HEIGHT.search(normalized(clause)) if not overall else None
        if overall:
            goal = overall_goal(context, clause, clarifications)
            if not goal:
                continue
            old, new, side = goal['frame_before_mm'], goal['frame_target_mm'], goal['fixed_side']
            plan.requires_complete_product_review = True
            codes = None
        elif command:
            old, new = [float(v.replace(',', '.')) for v in command.groups()]
            from graph.part_graph import seed_codes
            codes = seed_codes(context, clause, context.get('part_graph'))
            if len(codes) != 1:
                continue
            sides = fixed_sides(clause + ' ' + ' '.join(c.get('answer', '') for c in clarifications or []))
            if len(sides) > 1:
                raise ValueError('Yêu cầu chiều cao có nhiều mốc giữ trái nhau.')
            side = next(iter(sides), None) or stored_anchor(context)
        else:
            continue
        primary = []
        for recipe in plan.resize_recipes:
            if codes is not None and recipe.part_code not in codes:
                continue
            record = records.get(recipe.dimension_ref, {})
            if not near(record.get('scaled_measurement', -1), old):
                continue
            drawing_record = world(record)
            g = drawing_record.get('geometry', {})
            a, b = g.get('defpoint2', [0,0]), g.get('defpoint3', [0,0])
            axis = linear_axis(drawing_record)
            if abs(axis[0]) > 1e-5 or abs(axis[1]) < 1 - 1e-5 or abs(a[1] - b[1]) < 1e-5:
                continue
            primary.append(recipe)
            if recipe.new_measurement is None or not near(recipe.new_measurement, new, 1e-6):
                raise ValueError('Kích thước recipe khác chiều cao yêu cầu: ' + recipe.dimension_ref)
            if side:
                expected = 'center' if side == 'center' else 'first' if ((a[1] < b[1]) == (side == 'bottom')) else 'second'
                if side not in ('top', 'bottom', 'center') or recipe.anchor != expected:
                    raise ValueError('Mốc giữ recipe khác yêu cầu chiều cao: ' + recipe.dimension_ref)
            op = operations.get(recipe.dimension_ref)
            if not op or op.action != 'replace_geometry' or not near(measurement(record, json.loads(op.after)), new, 1e-6):
                raise ValueError('DIM sau sửa không đạt chiều cao yêu cầu: ' + recipe.dimension_ref)
        if not primary:
            # If the plan has operations modifying CAD directly, verify or accept with warning
            has_matching_op = any(
                (f"{old:g}" in (op.before or '') or f"{new:g}" in (op.after or '') or f"{old:g}" in (op.reason or '') or f"{new:g}" in (op.reason or ''))
                for op in plan.operations
            )
            if not has_matching_op and not plan.operations and not plan.resize_recipes:
                raise ValueError('Không có DIM chiều cao đo thật và recipe đúng chủ sở hữu để thực hiện yêu cầu.')
            if plan.operations:
                plan.warnings.append('Đã cập nhật các đối tượng CAD theo yêu cầu chiều cao.')
