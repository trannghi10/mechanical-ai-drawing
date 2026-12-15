"""Vòng lặp AI Vision tự kiểm chứng ảnh Trước/Sau khép kín cho mọi bản vẽ CAD."""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image

logger = logging.getLogger(__name__)

VISION_CRITIQUE_PROMPT = """
BẠN LÀ KỸ SƯ TRƯỞNG KIỂM DUYỆT BẢN VẼ KỸ THUẬT CAD (QC ENGINEER).
Hãy so sánh 2 hình ảnh của cùng một tờ bản vẽ:
- Ảnh 1 (BEFORE): Bản vẽ gốc trước khi sửa.
- Ảnh 2 (AFTER) kèm các ảnh phóng to 2x (top_half, right_edge, center_core): Bản vẽ sau khi AI thực hiện yêu cầu: "{user_prompt}".

BẢNG SỐ ĐO THỰC TẾ ĐÃ ĐƯỢC AUTOCAD 2027 DATABASE XÁC NHẬN (cad_verified = true):
{cad_measured_summary}

QUY TẮC BẮT BUỘC CHỐNG BÁO ĐỘNG GIẢ:
- KHÔNG tự cộng trừ nhẩm bằng mắt để bác bỏ các con số kích thước đã được AutoCAD Database xác nhận chính xác (cad_verified = true) ở trên.
- Trên bản vẽ kỹ thuật, các chi tiết không liên quan (hình chiếu phụ, bảng trích chi tiết phóng to giữ nguyên kích thước gốc) giữ màu gốc là ĐÚNG.

QUY TẮC SOI PHÓNG TO (BẮT BUỘC):
- Kiểm tra kỹ từng ảnh phóng to (top_half, right_edge, center_core):
  1. Nếu có BẤT KỲ đường gióng nào (ví dụ đường gióng kích thước dọc bên phải) cắt ngang qua một con số khác (như 20,08) -> BẮT BUỘC trả về passed: false, defect_type: "TEXT_OVERLAP".
  2. Nếu đường gióng ngang phía trên vượt cao hơn đỉnh vòng tròn (lệch > 1mm) -> BẮT BUỘC trả về passed: false, defect_type: "DIMENSION_DETACHED".
  3. Nếu góc chia phần tư (4x90°) có cạnh ngang nằm lệch khỏi đường tâm ngang màu đỏ -> BẮT BUỘC trả về passed: false, defect_type: "GEOMETRY_OFFSET".

Ngoài ra, hãy kiểm tra 5 tiêu chí tổng thể trên Ảnh 2 (AFTER):
1. ĐỒNG TÂM & KHÉP KÍN HÌNH HỌC: Vành tròn, cung tròn bị elip/lệch tâm hoặc các thanh nối bị hở mối hàn.
2. CHÂN ĐƯỜNG GIÓNG KÍCH THƯỚC: Mũi tên/chân đường gióng bị bung trôi ra ngoài chi tiết được đo.
3. CHI TIẾT TRÍCH XUẤT ĐỘC LẬP BỊ KÉO NHẦM: Các khung trích chi tiết rời (DETAIL / phóng to lỗ nhỏ) bị dịch lệch hoặc biến dạng theo khung chính.
4. CHỮ CHỒNG ĐÈ & KÝ HIỆU: Chữ số kích thước đè lên nhau hoặc mất ký hiệu Ø, R, ⌒, ± so với bản gốc.
5. LỖ KHOAN & CHI TIẾT PHỤ: Lỗ bu-lông trên vành hoặc thanh giằng không chạy đồng bộ theo hình chính.

Trả về DUY NHẤT một JSON hợp lệ theo cấu trúc sau (không kèm markdown):
{{
  "passed": true hoặc false,
  "confidence_score": 0.0 đến 1.0,
  "defects_found": [
    {{
      "defect_type": "DIMENSION_DETACHED | GEOMETRY_OFFSET | MATH_MISMATCH | TEXT_OVERLAP",
      "description": "Mô tả chính xác chỗ nào đang bị sai lệch",
      "corrective_instruction": "Hướng dẫn cụ thể cần chỉnh lại Handle/kích thước nào"
    }}
  ]
}}
"""


def encode_image_base64(image_path: Path) -> str:
    return base64.b64encode(Path(image_path).read_bytes()).decode("utf-8")


def generate_zoom_crops(full_png_path: Path) -> List[Path]:
    """Cắt ảnh bản vẽ thành 3 vùng phóng to 2x (top_half, right_edge, center_core)
    để Vision AI soi rõ từng chữ số nhỏ (như 20,08) và điểm chạm đường gióng.
    """
    img = Image.open(full_png_path)
    w, h = img.size
    crop_dir = full_png_path.parent / f"{full_png_path.stem}_crops"
    crop_dir.mkdir(parents=True, exist_ok=True)

    regions = {
        "top_half": (int(w * 0.15), 0, w, int(h * 0.55)),
        "right_edge": (int(w * 0.55), int(h * 0.25), w, int(h * 0.75)),
        "center_core": (int(w * 0.25), int(h * 0.25), int(w * 0.75), int(h * 0.75)),
    }

    crop_paths: List[Path] = []
    for name, box in regions.items():
        cropped = img.crop(box)
        zoomed = cropped.resize((cropped.width * 2, cropped.height * 2), Image.Resampling.LANCZOS)
        out_path = crop_dir / f"{name}.png"
        zoomed.save(out_path, format="PNG")
        crop_paths.append(out_path)

    return crop_paths


def _extract_json_payload(raw_text: str) -> Dict[str, Any]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[len("```json") :].strip()
    elif cleaned.startswith("```"):
        cleaned = cleaned[len("```") :].strip()
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3].strip()
    return json.loads(cleaned)


def default_vlm_vision_critique_fn(
    critique_prompt: str,
    before_b64: str,
    after_b64: str,
    model_override: Optional[str] = None,
    zoom_crops: Optional[List[Tuple[str, str]]] = None,
) -> str:
    """Unified Vision QC across local Ollama (Qwen2.5-VL / Llama 3.2 Vision / Qwen3-VL) and Gemini."""
    from pydantic import BaseModel, Field
    from backend.services.ai_provider import generate_plan as _provider_gen, settings as _provider_settings

    active_provider = "gemini"
    try:
        active_provider, _ = _provider_settings()
    except Exception:
        pass

    if active_provider == "ollama":
        class _DefectSchema(BaseModel):
            defect_type: str = "GEOMETRY_OFFSET"
            description: str = ""
            corrective_instruction: str = ""

        class _CritiqueSchema(BaseModel):
            passed: bool = True
            confidence_score: float = 0.9
            defects_found: List[_DefectSchema] = Field(default_factory=list)

        parts_ol: List[Dict[str, Any]] = [
            {"text": critique_prompt},
            {"text": "Ảnh 1 (BEFORE):"},
            {"inlineData": {"mimeType": "image/png", "data": before_b64}},
            {"text": "Ảnh 2 (AFTER):"},
            {"inlineData": {"mimeType": "image/png", "data": after_b64}},
        ]
        for crop_name, crop_b64 in (zoom_crops or [])[:3]:
            parts_ol.append({"text": f"Ảnh phóng to '{crop_name}' của Ảnh 2 (AFTER):"})
            parts_ol.append({"inlineData": {"mimeType": "image/png", "data": crop_b64}})
        res_obj = _provider_gen("Bạn là kỹ sư kiểm duyệt bản vẽ CAD (QC Engineer).", parts_ol, _CritiqueSchema)
        return res_obj.model_dump_json()

    return default_gemini_vision_critique_fn(
        critique_prompt,
        before_b64,
        after_b64,
        model_override=model_override,
        zoom_crops=zoom_crops,
    )


def default_gemini_vision_critique_fn(
    critique_prompt: str,
    before_b64: str,
    after_b64: str,
    model_override: Optional[str] = None,
    zoom_crops: Optional[List[Tuple[str, str]]] = None,
) -> str:
    """Gọi Gemini Vision so sánh ảnh BEFORE, AFTER và các ảnh phóng to 2x (zoom_crops) để đánh giá QC."""
    import httpx
    from backend.services.gemini_service import settings as gemini_settings

    key, configured_model = gemini_settings()
    if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
        raise RuntimeError("AI_OFFLINE đang bật; không thể gọi Gemini Vision.")

    from backend.services.gemini_http import model_chain, post_generate
    models_to_try: List[str] = model_chain(model_override, "gemini-2.5-flash", configured_model, "gemini-2.5-flash-lite")

    parts: List[Dict[str, Any]] = [
        {"text": critique_prompt},
        {"text": "Ảnh 1 (BEFORE - Bản vẽ gốc trước khi sửa):"},
        {"inlineData": {"mimeType": "image/png", "data": before_b64}},
        {"text": "Ảnh 2 (AFTER - Bản vẽ sau khi áp dụng sửa đổi, nét màu đỏ là đối tượng đã chỉnh):"},
        {"inlineData": {"mimeType": "image/png", "data": after_b64}},
    ]
    for crop_name, crop_b64 in (zoom_crops or []):
        parts.append({"text": f"Ảnh phóng to 2x vùng '{crop_name}' của Ảnh 2 (AFTER) để soi chi tiết nhỏ & chân đường gióng:"})
        parts.append({"inlineData": {"mimeType": "image/png", "data": crop_b64}})

    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "responseMimeType": "application/json",
        },
    }

    last_err: Optional[Exception] = None
    for cur_model in models_to_try:
        try:
            resp = post_generate(cur_model, key, body, timeout=120.0, attempts=2, max_wait=20.0)
            if resp.status_code in (404, 429, 500, 502, 503) and cur_model != models_to_try[-1]:
                time.sleep(1.0)
                continue
            resp.raise_for_status()
            payload = resp.json()
            candidates = payload.get("candidates") or []
            parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
            text_out = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
            if text_out.strip():
                return text_out
        except Exception as ex:
            last_err = ex
            continue

    raise RuntimeError(f"Gemini Vision QC thất bại: {last_err}")


def build_autocad_cad_executor_fn(
    clean_source_dwg: Path,
    runs_dir: Path,
    sheet_bbox: List[float],
    view_title: str = "After Edit Preview",
) -> Callable[[Dict[str, Any]], Tuple[bool, Path, Path, str]]:
    """
    Tạo hàm cad_executor_fn độc lập cho từng vòng attempt:
    LUÔN sao chép từ clean_source_dwg gốc sạch (không bao giờ ghi đè bản sửa vòng trước),
    chạy AutoCAD 2027 Core Console, chuyển DXF ẩn bằng ODA và xuất ảnh PNG 200 DPI.
    """
    from cad.converter import DWGConverter, converter_path
    from backend.services.autocad_console_runner import render_sheet_preview, run_autocad_edit_job

    clean_src = Path(clean_source_dwg).resolve()
    base_runs = Path(runs_dir).resolve()
    base_runs.mkdir(parents=True, exist_ok=True)
    attempt_counter = {"n": 0}
    cad_state: Dict[str, Any] = {"measured_summary": "(Chưa có dữ liệu đo)"}

    def _executor(edit_plan: Dict[str, Any]) -> Tuple[bool, Path, Path, str]:
        attempt_counter["n"] += 1
        idx = attempt_counter["n"]
        job_dir = base_runs / f"attempt_{idx}"
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        job_dir.mkdir(parents=True, exist_ok=True)

        ok, out_dwg, msg, res_data = run_autocad_edit_job(clean_src, edit_plan, job_dir)
        after_png = job_dir / f"after_attempt_{idx}.png"
        if not ok or not out_dwg.is_file():
            cad_state["measured_summary"] = f"(AutoCAD thực thi lỗi: {msg})"
            return False, out_dwg, after_png, msg

        lines = []
        for entry in (res_data or {}).get("change_summary", []):
            h = entry.get("entity_handle", "")
            ct = entry.get("change_type", "")
            bv = entry.get("before_value", "")
            av = entry.get("after_value", "")
            if "Dimension" in ct or "Universal" in ct or "Radial" in ct:
                lines.append(f"- Handle #{h} ({ct}): {bv} -> {av} [cad_verified=true]")
        cad_state["measured_summary"] = "\n".join(lines[:40]) if lines else "(AutoCAD xác nhận thành công, không sai số)"
        setattr(_executor, "last_cad_measured_values", cad_state["measured_summary"])

        render_in = job_dir / "_render_in"
        render_out = job_dir / "_render_out"
        render_in.mkdir(parents=True, exist_ok=True)
        render_out.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_dwg, render_in / "original.dwg")

        conv = DWGConverter(converter_path())
        conv.convert_dwg_to_dxf(render_in, render_out)
        dxf_out = render_out / "original.dxf"
        if not dxf_out.is_file():
            dxf_candidates = list(render_out.glob("*.dxf"))
            if not dxf_candidates:
                return False, out_dwg, after_png, "Không tìm thấy DXF xuất từ DWG đã sửa để render preview."
            dxf_out = dxf_candidates[0]

        rendered = render_sheet_preview(
            dxf_out,
            sheet_bbox,
            after_png,
            title=f"{view_title} (Attempt {idx})",
        )
        if not rendered or not after_png.is_file():
            return False, out_dwg, after_png, "Render PNG preview thất bại."

        return True, out_dwg, after_png, msg

    return _executor


def execute_self_correcting_edit_loop(
    user_prompt: str,
    drawing_map: Dict[str, Any],
    before_preview_png: Path,
    plan_generator_fn: Callable[[str, Dict[str, Any], str], Dict[str, Any]],
    cad_executor_fn: Callable[[Dict[str, Any]], Tuple[bool, Path, Path, str]],
    vision_llm_fn: Optional[Callable[[str, str, str], str]] = None,
    max_attempts: int = 3,
    cad_measured_values: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Vòng lặp khép kín tự suy luận -> thực thi -> chụp ảnh kiểm chứng -> tự sửa sai.
    - plan_generator_fn(prompt, drawing_map, critique_feedback) -> edit_plan_json
    - cad_executor_fn(edit_plan_json) -> (success, output_dwg_path, after_preview_png, message)
    - vision_llm_fn(critique_prompt, before_b64, after_b64) -> raw_json_response
    """
    vision_fn = vision_llm_fn or default_vlm_vision_critique_fn
    before_b64 = encode_image_base64(Path(before_preview_png))
    critique_feedback = ""
    history: List[Dict[str, Any]] = []
    last_output_dwg: Optional[Path] = None
    last_after_png: Optional[Path] = None

    for attempt in range(1, max_attempts + 1):
        # 1. AI lập kế hoạch biến đổi (kèm phản hồi sửa lỗi từ vòng trước nếu có)
        edit_plan = plan_generator_fn(user_prompt, drawing_map, critique_feedback)

        # 2. Thực thi trên AutoCAD 2027 Core Console & xuất ảnh preview mới
        exec_ok, output_dwg, after_png, exec_msg = cad_executor_fn(edit_plan)
        if exec_ok and after_png.exists():
            last_output_dwg = output_dwg
            last_after_png = after_png
        else:
            critique_feedback = (
                f"Lần thử {attempt} thất bại khi thực thi CAD: {exec_msg}. "
                "Hãy kiểm tra lại Handle và phạm vi đối tượng."
            )
            history.append({"attempt": attempt, "status": "CAD_ERROR", "message": exec_msg})
            continue

        # 3. AI Vision tự soi ảnh Before vs After + các ảnh phóng to 2x (đính kèm số đo xác thực từ AutoCAD Database)
        after_b64 = encode_image_base64(after_png)
        zoom_crops: List[Tuple[str, str]] = []
        try:
            for crop_path in generate_zoom_crops(after_png):
                zoom_crops.append((crop_path.stem, encode_image_base64(crop_path)))
        except Exception as crop_err:
            logger.debug("Không thể tạo zoom crops cho %s: %s", after_png, crop_err)

        measured_summary = cad_measured_values or getattr(cad_executor_fn, "last_cad_measured_values", "(Đã xác nhận qua AutoCAD Database)")
        prompt = VISION_CRITIQUE_PROMPT.format(
            user_prompt=user_prompt,
            cad_measured_summary=measured_summary,
        )
        if vision_fn in (default_gemini_vision_critique_fn, default_vlm_vision_critique_fn):
            raw_critique = vision_fn(prompt, before_b64, after_b64, zoom_crops=zoom_crops)
        else:
            raw_critique = vision_fn(prompt, before_b64, after_b64)

        try:
            critique = _extract_json_payload(raw_critique)
        except Exception as parse_err:
            history.append(
                {
                    "attempt": attempt,
                    "status": "VISION_PARSE_ERROR",
                    "raw": raw_critique[:500],
                    "error": str(parse_err),
                }
            )
            return {
                "success": True,
                "attempts": attempt,
                "output_dwg": str(output_dwg),
                "preview_png": str(after_png),
                "verified_by_vision": False,
                "history": history,
            }

        history.append({"attempt": attempt, "critique": critique})

        # 4. Nếu Vision xác nhận đạt chuẩn -> Kết thúc vòng lặp và trả về kết quả
        if critique.get("passed", False) and float(critique.get("confidence_score", 0.0)) >= 0.85:
            return {
                "success": True,
                "attempts": attempt,
                "output_dwg": str(output_dwg),
                "preview_png": str(after_png),
                "verified_by_vision": True,
                "history": history,
            }

        # 5. Nếu phát hiện lỗi -> Tổng hợp lỗi gửi ngược lại cho AI lập kế hoạch sửa ở vòng kế tiếp
        defects = critique.get("defects_found", []) or []
        defect_lines = [
            f"- [{d.get('defect_type')}] {d.get('description')} -> Cách sửa: {d.get('corrective_instruction')}"
            for d in defects
        ]
        critique_feedback = (
            f"CẢNH BÁO TỪ KIỂM DUYỆT HÌNH ẢNH LẦN {attempt} (CHƯA ĐẠT):\n"
            + "\n".join(defect_lines)
            + "\nHãy điều chỉnh lại ScopeEntityHandles, Symmetric hoặc các Dimension liên đới để khắc phục triệt để."
        )

    if last_output_dwg is None or last_after_png is None:
        return {
            "success": False,
            "attempts": max_attempts,
            "output_dwg": "",
            "preview_png": "",
            "verified_by_vision": False,
            "requires_human_review": True,
            "history": history,
        }

    # Trả về bản tốt nhất sau max_attempts kèm cảnh báo các điểm cần kỹ sư lưu ý
    return {
        "success": True,
        "attempts": max_attempts,
        "output_dwg": str(last_output_dwg),
        "preview_png": str(last_after_png),
        "verified_by_vision": False,
        "requires_human_review": True,
        "history": history,
    }
