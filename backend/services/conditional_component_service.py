"""Conditional Component Engine for Mechanical CAD.

Processes branch-logic and conditional statements in natural language:
Examples:
- "Đổi chiều dài thành 1300mm (nếu dài > 1200 thì thêm 1 thanh tăng cứng ở giữa)"
- "Nếu chiều dài < 800mm thì bỏ thanh ngang giữa"
- "Đổi chiều rộng 600mm, nếu rộng > 550 thì bổ sung 1 bas tăng cứng"

Evaluates conditions against nominal values, then dynamically adds, duplicates,
spaces, or removes structural members in both Geometry and BOM (Bill of Materials).
"""

import copy
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from pydantic import BaseModel, ConfigDict

LOG = logging.getLogger(__name__)


class ConditionalRule(BaseModel):
    model_config = ConfigDict(extra="ignore")
    property_name: str  # 'length', 'width', 'height'
    operator: str  # '>', '>=', '<', '<=', '=='
    threshold: float
    action: str  # 'add_component', 'remove_component', 'duplicate_stiffener'
    target_keyword: str  # 'thanh giữa', 'thanh tăng cứng', 'giằng', 'chân', 'bas'
    quantity: int = 1
    raw_text: str = ""


class ConditionalExecutionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")
    rule_matched: bool = False
    condition_met: bool = False
    action_applied: str = "none"
    description: str = ""
    bom_modifications: List[Dict[str, Any]] = []
    cad_operations: List[Dict[str, Any]] = []


def parse_conditional_rules(user_prompt: str) -> List[ConditionalRule]:
    """Extracts conditional statements (nếu ... thì ...) from natural language prompts."""
    rules = []
    text = user_prompt.lower()

    # Regex patterns for conditional statements:
    # "nếu (dài|chiều dài|rộng|chiều rộng) (>|lớn hơn|<|nhỏ hơn|dưới|trên) (X) thì (thêm|bổ sung|bỏ|xóa|bớt) (Y)"
    pattern = r'nếu\s+(?:chiều\s+)?(dài|rộng|cao|kích thước)?\s*(>|>=|<|<=|lớn hơn|cao hơn|trên|nhỏ hơn|thấp hơn|dưới)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm|m|m\d)?\s*thì\s+(thêm|bổ sung|tăng thêm|bỏ|xóa|bớt|loại bỏ)\s*(\d+)?\s*(.*?)(?:[,.]|$|\))'
    
    for m in re.finditer(pattern, text):
        prop_raw = (m.group(1) or 'dài').strip()
        op_raw = (m.group(2) or '>').strip()
        thresh_raw = m.group(3).replace(',', '.')
        action_verb = m.group(4).strip()
        qty_raw = m.group(5) or '1'
        target_kw = m.group(6).strip()

        # Normalize property
        if any(k in prop_raw for k in ('rộng', 'bề rộng')):
            prop = 'width'
        elif any(k in prop_raw for k in ('cao', 'chiều cao')):
            prop = 'height'
        else:
            prop = 'length'

        # Normalize threshold (convert 1m2 -> 1200, 1.2m -> 1200)
        thresh_val = float(thresh_raw)
        if thresh_val < 10.0:  # e.g. 1.2m -> 1200mm
            thresh_val *= 1000.0

        # Normalize operator
        if any(k in op_raw for k in ('<', 'nhỏ hơn', 'thấp hơn', 'dưới')):
            op = '<'
        else:
            op = '>'

        # Normalize action
        if any(k in action_verb for k in ('bỏ', 'xóa', 'bớt', 'loại bỏ')):
            action = 'remove_component'
        else:
            action = 'add_component'

        qty = int(qty_raw)

        rules.append(ConditionalRule(
            property_name=prop,
            operator=op,
            threshold=thresh_val,
            action=action,
            target_keyword=target_kw or 'thanh giữa',
            quantity=qty,
            raw_text=m.group(0)
        ))

    # Also handle shorter Vietnamese phrasing: "nếu > 1200 thì thêm 1 thanh giữa"
    if not rules:
        short_pattern = r'nếu\s*(>|<|lớn hơn|nhỏ hơn)?\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?\s*thì\s+(thêm|bổ sung|bỏ|xóa)\s*(\d+)?\s*(.*?)(?:[,.]|$|\))'
        for sm in re.finditer(short_pattern, text):
            op_raw = sm.group(1) or '>'
            thresh_raw = sm.group(2).replace(',', '.')
            action_verb = sm.group(3)
            qty_raw = sm.group(4) or '1'
            target_kw = sm.group(5).strip()

            thresh_val = float(thresh_raw)
            if thresh_val < 10.0:
                thresh_val *= 1000.0
            op = '<' if any(k in op_raw for k in ('<', 'nhỏ', 'dưới')) else '>'
            act = 'remove_component' if any(k in action_verb for k in ('bỏ', 'xóa')) else 'add_component'

            rules.append(ConditionalRule(
                property_name='length',
                operator=op,
                threshold=thresh_val,
                action=act,
                target_keyword=target_kw or 'thanh giữa',
                quantity=int(qty_raw),
                raw_text=sm.group(0)
            ))

    # Also handle direct commands: "thêm 1 thanh tăng cứng ở giữa", "bỏ thanh giữa", "xóa thanh ngang giữa"
    if not rules:
        direct_pattern = r'\b(thêm|bổ sung|tăng thêm|bỏ|xóa|bớt|loại bỏ)\s*(\d+)?\s*(thanh\s*(?:ngang\s*)?giữa|thanh\s*tăng\s*cứng|thanh\s*giằng|thanh\s*chữ\s*v|gân\s*tăng\s*cứng|bas\s*tam\s*giác)\b'
        for dm in re.finditer(direct_pattern, text):
            act_verb = dm.group(1).strip()
            qty_raw = dm.group(2) or '1'
            target_kw = dm.group(3).strip()
            act = 'remove_component' if any(k in act_verb for k in ('bỏ', 'xóa', 'bớt', 'loại bỏ')) else 'add_component'
            rules.append(ConditionalRule(
                property_name='length',
                operator='>=',
                threshold=-999999.0,  # Always satisfied for direct command
                action=act,
                target_keyword=target_kw,
                quantity=int(qty_raw),
                raw_text=dm.group(0)
            ))

    return rules


def evaluate_conditional_rule(rule: ConditionalRule, current_value: float) -> bool:
    """Evaluates whether the condition is met."""
    if rule.operator in ('>', 'lớn hơn'):
        return current_value > rule.threshold
    elif rule.operator in ('>=',):
        return current_value >= rule.threshold
    elif rule.operator in ('<', 'nhỏ hơn'):
        return current_value < rule.threshold
    elif rule.operator in ('<=',):
        return current_value <= rule.threshold
    return False


def apply_conditional_component_logic(
    prompt: str,
    new_dimension: float,
    dimension_property: str = 'length',
    bom_items: Optional[List[Dict[str, Any]]] = None,
    entities: Optional[List[Dict[str, Any]]] = None,
) -> ConditionalExecutionResult:
    """Evaluates prompt conditional logic and returns required BOM updates and CAD operations."""
    rules = parse_conditional_rules(prompt)
    if not rules:
        return ConditionalExecutionResult(rule_matched=False)

    for rule in rules:
        if rule.property_name != dimension_property and len(rules) == 1:
            # Fallback to apply if only one property is being evaluated
            rule.property_name = dimension_property

        if rule.property_name == dimension_property:
            condition_met = evaluate_conditional_rule(rule, new_dimension)
            if not condition_met:
                continue

            # CONDITION MET! Apply corresponding action
            bom_mods = []
            cad_ops = []

            # 1. ACTION: ADD COMPONENT (e.g. add extra intermediate stiffener)
            if rule.action == 'add_component':
                desc = f"Điều kiện thỏa mãn ({rule.property_name} {new_dimension:g} {rule.operator} {rule.threshold:g}mm): Tự động bổ sung {rule.quantity} {rule.target_keyword} và tăng số lượng BOM."
                
                # Update BOM: Find intermediate tube item (e.g. STT 5: Hộp vuông ngang giữa 8.1.00371)
                bom_mods.append({
                    'action': 'increase_quantity',
                    'part_keyword': rule.target_keyword,
                    'delta_quantity': rule.quantity,
                    'new_quantity_suggestion': 1 + rule.quantity,
                    'reason': f"Bổ sung thanh tăng cường do chiều dài vượt ngưỡng {rule.threshold:g}mm"
                })

                # CAD Geometry Operation: Create duplicated / evenly spaced cross stiffener
                cad_ops.append({
                    'action': 'clone_intermediate_stiffeners',
                    'target_keyword': rule.target_keyword,
                    'quantity': rule.quantity,
                    'spacing_rule': 'equidistant',  # Spaced at 1/3 and 2/3 along length
                    'dimension_span': new_dimension,
                    'reason': f"Tự động vẽ thêm {rule.quantity} {rule.target_keyword} bố trí cách đều trong khung thép"
                })

                return ConditionalExecutionResult(
                    rule_matched=True,
                    condition_met=True,
                    action_applied='add_component',
                    description=desc,
                    bom_modifications=bom_mods,
                    cad_operations=cad_ops
                )

            # 2. ACTION: REMOVE COMPONENT (e.g. remove intermediate stiffener when size is small)
            elif rule.action == 'remove_component':
                desc = f"Điều kiện thỏa mãn ({rule.property_name} {new_dimension:g} {rule.operator} {rule.threshold:g}mm): Tự động loại bỏ {rule.target_keyword} do kết cấu ngắn không cần thanh giữa."

                bom_mods.append({
                    'action': 'set_quantity_zero',
                    'part_keyword': rule.target_keyword,
                    'new_quantity': 0,
                    'reason': f"Hủy thanh tăng cường do chiều dài nhỏ hơn ngưỡng {rule.threshold:g}mm"
                })

                cad_ops.append({
                    'action': 'remove_intermediate_stiffeners',
                    'target_keyword': rule.target_keyword,
                    'reason': f"Tự động xóa {rule.target_keyword} trên các hình chiếu khung thép"
                })

                return ConditionalExecutionResult(
                    rule_matched=True,
                    condition_met=True,
                    action_applied='remove_component',
                    description=desc,
                    bom_modifications=bom_mods,
                    cad_operations=cad_ops
                )

    return ConditionalExecutionResult(
        rule_matched=True,
        condition_met=False,
        description="Đã nhận diện điều kiện logic rẽ nhánh, nhưng giá trị kích thước chưa chạm ngưỡng kích hoạt."
    )

