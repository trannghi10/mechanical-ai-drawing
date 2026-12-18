"""AI Service for semantic mechanical drawing change requests."""
import logging
from typing import Dict, Any, List, Optional, Union
from backend.models.change_plan import ChangePlan, PartChange, DimensionChange, MaterialChange
from backend.services.intent_service import understand_intent

LOG = logging.getLogger(__name__)


class AIService:
    """Service to parse natural language change requests into structured ChangePlan objects."""

    def parse_change_request(
        self,
        user_request: str,
        drawing_context: Optional[Union[dict, str]] = None
    ) -> ChangePlan:
        """Parses a natural language mechanical request into a structured ChangePlan model."""
        # Support both (user_request, ctx) and (doc_id, user_request) signatures
        if isinstance(drawing_context, str):
            user_request, drawing_context = drawing_context, {"document_id": user_request}
        ctx = drawing_context if isinstance(drawing_context, dict) else {}
        parts = ctx.get("parts", [])
        intent = understand_intent(user_request, parts)

        category = intent.get("category", "unknown")
        part_ref = intent.get("part", "")
        old_val = intent.get("old_value")
        new_val = intent.get("new_value")
        delta = intent.get("delta")
        axis = intent.get("axis", "length")
        material_target = intent.get("material", "")

        part_id = part_ref or (parts[0].get("id") if parts else "primary_part")
        changes: List[PartChange] = []
        affected_parts: List[str] = [part_id] if part_id else []
        warnings: List[str] = []

        def _to_float(v):
            if v is None:
                return None
            try:
                return float(v)
            except (ValueError, TypeError):
                return None

        def _build_part_change(sub_dict: dict, fallback_id: str) -> Optional[PartChange]:
            p_target = sub_dict.get("part") or fallback_id
            cat = sub_dict.get("category", "unknown")
            o_val = sub_dict.get("old_value")
            n_val = sub_dict.get("new_value")
            d_val = sub_dict.get("delta")
            ax = sub_dict.get("axis", "length")
            mat = sub_dict.get("material", "")

            # 1. Handle explicit material or non-numeric value as material
            num_n = _to_float(n_val)
            num_d = _to_float(d_val)
            if cat in ("material", "thickness") or mat or (n_val is not None and num_n is None and num_d is None):
                mat_ch = MaterialChange(old=str(o_val) if o_val else None, new=str(mat or n_val or ""))
                return PartChange(part_id=p_target, material=mat_ch)

            # 2. Handle numeric dimension change
            if cat == "dimension_resize" or (num_n is not None or num_d is not None):
                dim_ch = DimensionChange(delta=num_d, absolute=num_n)
                kw = {ax: dim_ch} if ax in ("length", "width", "height") else {"length": dim_ch}
                return PartChange(part_id=p_target, **kw)
            return None

        if category == "compound":
            sub_intents = intent.get("sub_intents", [])
            for sub in sub_intents:
                pc = _build_part_change(sub, part_id)
                if pc:
                    changes.append(pc)
                    if pc.part_id and pc.part_id not in affected_parts:
                        affected_parts.append(pc.part_id)
            if not changes:
                num_n = _to_float(new_val)
                num_d = _to_float(delta)
                if num_n is not None or num_d is not None:
                    dim_ch = DimensionChange(delta=num_d, absolute=num_n)
                    changes.append(PartChange(part_id=part_id, length=dim_ch))

        elif category == "dimension_resize":
            num_n = _to_float(new_val)
            num_d = _to_float(delta)
            dim_ch = DimensionChange(delta=num_d, absolute=num_n)
            kw = {axis: dim_ch} if axis in ("length", "width", "height") else {"length": dim_ch}
            changes.append(PartChange(part_id=part_id, **kw))

        elif category in ("material", "thickness"):
            mat_ch = MaterialChange(old=str(old_val) if old_val else None, new=str(material_target or new_val or ""))
            changes.append(PartChange(part_id=part_id, material=mat_ch))

        else:
            # Fallback or general request
            num_n = _to_float(new_val)
            num_d = _to_float(delta)
            if num_n is not None or num_d is not None:
                dim_ch = DimensionChange(delta=num_d, absolute=num_n)
                changes.append(PartChange(part_id=part_id, length=dim_ch))
            elif new_val:
                mat_ch = MaterialChange(old=str(old_val) if old_val else None, new=str(new_val))
                changes.append(PartChange(part_id=part_id, material=mat_ch))

        desc = intent.get("explanation") or intent.get("summary") or f"Thay đổi cơ khí: {user_request}"
        return ChangePlan(
            description=desc,
            changes=changes,
            affected_parts=affected_parts,
            warnings=warnings
        )
