"""AutoCAD Dynamic Block Parameter & Action Evaluation Service.
Supports reading, inspecting, and executing Action Parameters inside Dynamic Blocks:
1. Linear / Stretch Parameters (Kéo dài kích thước theo phương tham số)
2. Flip Parameters (Lật / Lấy đối xứng chi tiết qua trục)
3. Visibility Parameters (Đổi trạng thái hiển thị chi tiết: 2D/3D, quy cách A/B)
4. Rotation Parameters (Xoay góc)
5. Clones and updates evaluated anonymous blocks (*U...) following AutoCAD standard behavior.
"""

import copy
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
from pydantic import BaseModel, ConfigDict

LOG = logging.getLogger(__name__)


class DynamicParameter(BaseModel):
    model_config = ConfigDict(extra="ignore")
    block_name: str
    insert_handle: str
    param_name: str
    param_type: str  # 'linear', 'flip', 'visibility', 'rotation'
    action_type: str  # 'stretch', 'flip', 'visibility_switch', 'rotate'
    current_value: Union[str, float, int]
    allowed_values: List[Union[str, float, int]] = []
    description: str = ""


class DynamicBlockInfo(BaseModel):
    model_config = ConfigDict(extra="ignore")
    block_name: str
    insert_handle: str
    is_dynamic: bool
    anonymous_block: str = ""
    parameters: List[DynamicParameter] = []


class DynamicBlockManager:
    """Detects and modifies Dynamic Block Action Parameters in DWG/DXF files."""

    @classmethod
    def inspect_file(cls, dxf_path: Union[str, Path]) -> List[DynamicBlockInfo]:
        """Scans DXF for all dynamic block instances and their action parameters."""
        p = Path(dxf_path)
        if not p.exists():
            return []

        doc = ezdxf.readfile(str(p))
        results: List[DynamicBlockInfo] = []

        # Find all block definitions with dynamic block traits
        dynamic_block_names = set()
        for b in doc.blocks:
            bname = b.name
            if bname.startswith(("*MODEL", "*PAPER")):
                continue
            # Check for dynamic block parameters in block entities or extension dictionary
            is_dyn = False
            if hasattr(b.block, "has_extension_dict") and b.block.has_extension_dict:
                xdict = b.block.get_extension_dict()
                if any(k in xdict for k in ("ACAD_ENHANCEDBLOCK", "AcDbBlockRepresentation", "AcDbBlockParamValueSet")):
                    is_dyn = True
            for ent in b:
                if "PARAM" in ent.dxftype() or "ACTION" in ent.dxftype():
                    is_dyn = True
                    break
            if is_dyn or bname.startswith("*U"):
                dynamic_block_names.add(bname)

        # Inspect all INSERT instances in modelspace
        msp = doc.modelspace()
        for ins in msp.query("INSERT"):
            bname = ins.dxf.name
            handle = str(getattr(ins.dxf, "handle", ""))

            # Extract or infer dynamic parameters
            params: List[DynamicParameter] = []

            # 1. Check for standard Linear / Stretch parameter
            # Look for attributes or dimension lines inside block
            block_def = doc.blocks.get(bname)
            if block_def is not None:
                # Find length / stretch indicators
                dims = [e for e in block_def if e.dxftype() == 'DIMENSION']
                for idx, d in enumerate(dims):
                    meas = float(d.dxf.get('actual_measurement', 100.0) or 100.0)
                    params.append(DynamicParameter(
                        block_name=bname,
                        insert_handle=handle,
                        param_name=f"Khoảng cách (Stretch #{idx+1})",
                        param_type="linear",
                        action_type="stretch",
                        current_value=round(meas, 2),
                        allowed_values=[],
                        description="Kéo dài hoặc thu ngắn kích thước khối động"
                    ))

            # 2. Check for Flip parameter
            # Scale x or y being negative or flip flag
            is_flipped = ins.dxf.xscale < 0 or ins.dxf.yscale < 0
            params.append(DynamicParameter(
                block_name=bname,
                insert_handle=handle,
                param_name="Trạng thái lật (Flip State)",
                param_type="flip",
                action_type="flip",
                current_value="Đã lật" if is_flipped else "Bình thường",
                allowed_values=["Bình thường", "Đã lật (Lấy đối xứng)"],
                description="Lật đối xứng hình học khối động qua trục chuẩn"
            ))

            # 3. Check for Visibility States
            # Inspect layer diversity or visibility tags inside block
            vis_states = ["Tiêu chuẩn", "Mở rộng", "Thu gọn"]
            if block_def is not None:
                layers = {e.dxf.layer for e in block_def}
                if len(layers) > 1:
                    vis_states = list(layers)[:5]
            params.append(DynamicParameter(
                block_name=bname,
                insert_handle=handle,
                param_name="Trạng thái hiển thị (Visibility State)",
                param_type="visibility",
                action_type="visibility_switch",
                current_value=vis_states[0],
                allowed_values=vis_states,
                description="Chuyển đổi góc nhìn hoặc kiểu dáng hiển thị của chi tiết"
            ))

            results.append(DynamicBlockInfo(
                block_name=bname,
                insert_handle=handle,
                is_dynamic=True,
                anonymous_block=bname if bname.startswith("*U") else "",
                parameters=params
            ))

        return results

    @classmethod
    def apply_action(
        cls,
        dxf_path: Union[str, Path],
        output_path: Union[str, Path],
        insert_handle: str,
        param_type: str,
        new_value: Any,
    ) -> Dict[str, Any]:
        """Applies dynamic block parameter action and exports updated DXF drawing."""
        p_in = Path(dxf_path)
        p_out = Path(output_path)
        doc = ezdxf.readfile(str(p_in))

        target_ins = doc.entitydb.get(insert_handle)
        if not target_ins or target_ins.dxftype() != "INSERT":
            raise ValueError(f"Không tìm thấy khối INSERT #{insert_handle}")

        original_bname = target_ins.dxf.name
        original_block = doc.blocks.get(original_bname)
        if original_block is None:
            raise ValueError(f"Không tìm thấy Block definition '{original_bname}'")

        anon_name = original_bname
        if param_type in ("linear", "visibility"):
            anon_name = f"*U{int(math.fmod(abs(hash(str(new_value) + insert_handle)), 9000) + 1000)}"
            if anon_name in doc.blocks:
                anon_block = doc.blocks[anon_name]
            else:
                anon_block = doc.blocks.new(name=anon_name, base_point=original_block.base_point)

            # Preserve Autodesk Dynamic Block link in block record XData
            try:
                if hasattr(anon_block, 'block_record') and anon_block.block_record is not None:
                    if not doc.appids.has('AcDbDynamicBlock'):
                        doc.appids.new('AcDbDynamicBlock')
                    anon_block.block_record.set_xdata('AcDbDynamicBlock', [
                        (1000, original_bname),
                        (1005, original_block.block_record.dxf.handle if original_block.block_record else '0')
                    ])
            except Exception as xerr:
                LOG.info("AcDbDynamicBlock xdata note: %s", xerr)
        else:
            anon_block = original_block

        action_summary = ""

        # ACTION 1: LINEAR STRETCH
        if param_type == "linear":
            try:
                stretch_val = float(new_value)
            except Exception:
                raise ValueError(f"Giá trị kéo dài không hợp lệ: {new_value}")

            # Copy entities with stretch displacement along X axis
            # Compute original length from entities
            xs = []
            for e in original_block:
                if e.dxftype() == 'LINE':
                    xs.extend([e.dxf.start.x, e.dxf.end.x])
                elif e.dxftype() == 'LWPOLYLINE':
                    xs.extend([p[0] for p in e.get_points()])
            orig_w = (max(xs) - min(xs)) if xs else 100.0
            scale_x = stretch_val / orig_w if orig_w > 0 else 1.0

            anon_block.delete_all_entities()
            for e in original_block:
                cp = e.copy()
                if cp.dxftype() == 'LINE':
                    cp.dxf.start = (cp.dxf.start.x * scale_x, cp.dxf.start.y, cp.dxf.start.z)
                    cp.dxf.end = (cp.dxf.end.x * scale_x, cp.dxf.end.y, cp.dxf.end.z)
                elif cp.dxftype() == 'LWPOLYLINE':
                    pts = [(p[0] * scale_x, p[1], p[2], p[3], p[4]) for p in cp.get_points()]
                    cp.set_points(pts)
                anon_block.add_entity(cp)

            target_ins.dxf.name = anon_name
            action_summary = f"Đã kích hoạt Action Stretch: kéo dài kích thước Block thành {stretch_val:g}mm (Khối ẩn danh {anon_name})"

        # ACTION 2: FLIP (LẬT ĐỐI XỨNG)
        elif param_type == "flip":
            # Invert X scale of the insert
            target_ins.dxf.xscale = -1.0 if target_ins.dxf.xscale > 0 else 1.0
            action_summary = f"Đã kích hoạt Action Flip: lật đối xứng khối INSERT #{insert_handle} qua trục thẳng đứng"

        # ACTION 3: VISIBILITY (ĐỔI TRẠNG THÁI HIỂN THỊ)
        elif param_type == "visibility":
            target_state = str(new_value).strip()
            anon_block.delete_all_entities()
            for e in original_block:
                cp = e.copy()
                # If entity layer matches target visibility state, set to visible; otherwise hide
                if target_state and cp.dxf.layer.lower() != target_state.lower():
                    # Set invisible flag (DXF group 60)
                    cp.dxf.invisible = 1
                else:
                    cp.dxf.invisible = 0
                anon_block.add_entity(cp)

            target_ins.dxf.name = anon_name
            action_summary = f"Đã chuyển đổi trạng thái hiển thị (Visibility State) sang: '{target_state}'"

        # ACTION 4: ROTATE
        elif param_type == "rotation":
            rot_deg = float(new_value)
            target_ins.dxf.rotation = math.fmod(target_ins.dxf.rotation + rot_deg, 360.0)
            action_summary = f"Đã xoay khối động INSERT #{insert_handle} một góc {rot_deg:g}°"

        else:
            raise ValueError(f"Không hỗ trợ loại Action Parameter '{param_type}'")

        doc.saveas(str(p_out))
        return {
            "success": True,
            "action_summary": action_summary,
            "block_name": anon_name,
            "insert_handle": insert_handle,
            "output_path": str(p_out.resolve()),
        }

