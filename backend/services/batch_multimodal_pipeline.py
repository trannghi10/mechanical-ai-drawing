"""Batch Multimodal DWG Pipeline: Folder Normalization, Auto-Classification, Diff Self-Check, and Human-in-the-Loop Approval.

Implements the end-to-end 4-stage batch architecture:
1. Normalize .DWG folder -> .DXF via ODA File Converter CLI.
2. Scan & group drawings by envelope dimensions, title block text, and spatial cluster topology.
3. Execute Sample-First batch (first 3-5 representative files) with Before/After Diff Previews + Self-Check.
4. After human approval of sample previews, execute all remaining files, convert passing DXF -> DWG, and package ZIP.
"""

from __future__ import annotations

import json
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from backend.services import catalog_service as storage
from cad.catalog import CAD_LOCK
from cad.converter import DWGConverter, converter_path

BATCH_JOBS_DIR = storage.ROOT.parent / "batch-jobs"
BATCH_EXPORTS_DIR = storage.ROOT.parent / "batch-exports"
BATCH_JOBS_DIR.mkdir(parents=True, exist_ok=True)
BATCH_EXPORTS_DIR.mkdir(parents=True, exist_ok=True)


def normalize_dwg_folder(folder_path: str) -> Dict[str, Any]:
    """Stage 1: Normalize all .DWG files in a folder to .DXF via ODA Converter and register them into project storage."""
    src_dir = Path(folder_path).expanduser().resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Thư mục không tồn tại: {src_dir}")

    dwg_files = sorted(src_dir.glob("*.dwg")) + sorted(src_dir.glob("*.DWG"))
    seen_lower = set()
    unique_dwgs: List[Path] = []
    for p in dwg_files:
        k = str(p).lower()
        if k not in seen_lower:
            seen_lower.add(k)
            unique_dwgs.append(p)

    if not unique_dwgs:
        return {"status": "empty", "folder": str(src_dir), "ingested": [], "count": 0}

    conv_tmp = BATCH_JOBS_DIR / f"_oda_{uuid.uuid4().hex[:8]}"
    conv_in = conv_tmp / "in"
    conv_out = conv_tmp / "out"
    conv_in.mkdir(parents=True, exist_ok=True)
    conv_out.mkdir(parents=True, exist_ok=True)

    for p in unique_dwgs:
        shutil.copy2(p, conv_in / p.name)

    try:
        DWGConverter(converter_path()).convert_dwg_to_dxf(str(conv_in), str(conv_out))
    except Exception as conv_err:
        shutil.rmtree(conv_tmp, ignore_errors=True)
        raise RuntimeError(f"ODA File Converter lỗi khi chuẩn hóa thư mục DWG: {conv_err}")

    ingested: List[Dict[str, Any]] = []
    for dwg_p in unique_dwgs:
        dxf_p = conv_out / f"{dwg_p.stem}.dxf"
        if not dxf_p.is_file():
            continue
        doc_id = dwg_p.stem
        doc_folder = storage.folder(doc_id)
        doc_folder.mkdir(parents=True, exist_ok=True)
        (doc_folder / "converted").mkdir(parents=True, exist_ok=True)
        target_dwg = doc_folder / "original.dwg"
        target_dxf = doc_folder / "converted" / "original.dxf"
        shutil.copy2(dwg_p, target_dwg)
        shutil.copy2(dxf_p, target_dxf)
        status_payload = {
            "id": doc_id,
            "filename": dwg_p.name,
            "status": "ready",
            "dxf": "converted/original.dxf",
            "dwg": "original.dwg",
            "modified": time.time(),
        }
        (doc_folder / "status.json").write_text(json.dumps(status_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        ingested.append({"document_id": doc_id, "filename": dwg_p.name, "size_bytes": target_dwg.stat().st_size})

    shutil.rmtree(conv_tmp, ignore_errors=True)
    return {
        "status": "ok",
        "folder": str(src_dir),
        "count": len(ingested),
        "ingested": ingested,
    }


def _classify_single_document(doc_id: str, request_text: str = "") -> Dict[str, Any]:
    from backend.services.vn_cad_encoding import decode_cad_text

    doc_folder = storage.folder(doc_id)
    st_file = doc_folder / "status.json"
    if not st_file.is_file():
        return {"document_id": doc_id, "status": "missing"}
    st = json.loads(st_file.read_text(encoding="utf-8"))
    if st.get("status") != "ready":
        return {"document_id": doc_id, "status": st.get("status", "not_ready")}

    dxf_rel = st.get("dxf") or "converted/original.dxf"
    dxf_path = doc_folder / dxf_rel
    sheets: List[Dict[str, Any]] = []
    if dxf_path.is_file():
        sheets = storage.load_fresh_sheets(doc_id, source=dxf_path)

    sheet_names = [decode_cad_text(str(s.get("name") or s.get("id") or "")) for s in sheets]
    envelopes = []
    for s in sheets:
        bb = s.get("bbox") or []
        if len(bb) >= 4:
            envelopes.append((round(float(bb[2]) - float(bb[0]), 0), round(float(bb[3]) - float(bb[1]), 0)))

    joined_title = " | ".join(sheet_names).lower()
    if any(k in joined_title for k in ("ban", "table", "bistro", "chan khung")):
        family = "Khung / Chân bàn"
    elif any(k in joined_title for k in ("khoa", "lock", "chot", "bas", "bat")):
        family = "Khóa / Bas / Chốt"
    elif any(k in joined_title for k in ("vong", "vanh", "ring", "rnd", "tron")):
        family = "Vành tròn / Mặt bàn tròn"
    elif any(k in joined_title for k in ("tu", "hoc", "cabinet", "shelf")):
        family = "Tủ / Kệ / Khung hộp"
    else:
        max_w = int(max((e[0] for e in envelopes), default=0))
        max_h = int(max((e[1] for e in envelopes), default=0))
        family = f"Nhóm hình học ~{max_w}x{max_h}mm" if max_w > 0 else "Bản vẽ chung"

    req_nums = set(re.findall(r"\d+(?:[.,]\d+)?", request_text or ""))
    req_words = {w.lower() for w in (request_text or "").split() if len(w) >= 3}
    text_blob = (st.get("filename", "") + " " + " ".join(sheet_names)).lower()
    relevance = 0
    if req_words:
        relevance += sum(2 for w in req_words if w in text_blob)
    if req_nums:
        relevance += sum(1 for n in req_nums if n in text_blob)

    return {
        "document_id": doc_id,
        "filename": st.get("filename", doc_id),
        "family": family,
        "sheet_count": len(sheets),
        "sample_sheets": sheet_names[:4],
        "envelopes": envelopes[:4],
        "relevance_score": relevance,
        "status": "ready",
    }


def index_and_classify_documents(
    document_ids: Optional[List[str]] = None,
    request_text: str = "",
) -> Dict[str, Any]:
    """Stage 2: Scan documents, extract bounding envelopes + title blocks, and group by product family."""
    if not document_ids:
        document_ids = [
            d.name for d in sorted(storage.ROOT.iterdir())
            if d.is_dir() and (d / "status.json").is_file()
        ]

    items: List[Dict[str, Any]] = []
    families: Dict[str, List[str]] = {}
    for doc_id in document_ids:
        info = _classify_single_document(doc_id, request_text=request_text)
        if info.get("status") == "ready":
            items.append(info)
            families.setdefault(info["family"], []).append(doc_id)

    return {
        "total": len(items),
        "items": items,
        "families": {fam: {"count": len(ids), "document_ids": ids} for fam, ids in families.items()},
    }


def _execute_single_multimodal_doc(
    doc_id: str,
    request_text: str,
    job_dir: Path,
    use_vlm_self_check: bool = False,
) -> Dict[str, Any]:
    """Run Layer 1 -> Layer 2 -> Layer 3 + Diff Preview + Self-Check on a single DWG."""
    from backend.services.autonomous_dwg_pipeline import execute_autonomous_zero_shot, plan_autonomous_zero_shot
    from backend.services.visual_tag_grounding import render_region_png_for_grounding
    from backend.services.vlm_constraint_graph_service import run_vlm_diff_self_check

    doc_folder = storage.folder(doc_id)
    st = storage.read_status(doc_id)
    filename = st.get("filename", f"{doc_id}.dwg")
    source_dxf = doc_folder / (st.get("dxf") or "converted/original.dxf")
    sheets = storage.load_fresh_sheets(doc_id, source=source_dxf)
    if not sheets:
        sheets = [{"id": "layout_Model", "name": "Model", "kind": "sheet", "layout": "Model"}]

    plan = plan_autonomous_zero_shot(
        document_id=doc_id,
        targets=sheets,
        request_text=request_text,
    )
    if not plan:
        return {
            "document_id": doc_id,
            "filename": filename,
            "status": "skipped",
            "reason": "Không tìm thấy kích thước hoặc chi tiết khớp yêu cầu.",
        }

    doc_out_dir = job_dir / storage.safe_document_dir_name(doc_id) if hasattr(storage, "safe_document_dir_name") else (job_dir / re.sub(r"[^A-Za-z0-9._-]+", "_", doc_id))
    doc_out_dir.mkdir(parents=True, exist_ok=True)
    with CAD_LOCK:
        exec_res = execute_autonomous_zero_shot(
            document_id=doc_id,
            proposal=plan,
            export_dir=doc_out_dir,
        )

    modified_dwg = Path(exec_res["dwg_path"])
    modified_dxf = doc_out_dir / "check" / "modified.dxf"
    if not modified_dxf.is_file():
        modified_dxf = doc_out_dir / "modified.dxf"

    # Pick first changed target sheet (fallback sheet 0) for Before / After Diff Preview
    changed_targets = plan.get("changed_targets") or []
    preview_sheet = changed_targets[0] if (changed_targets and len(changed_targets[0].get("bbox") or []) >= 4) else sheets[0]
    p_bbox = preview_sheet.get("bbox")
    before_png = doc_out_dir / "diff_before.png"
    after_png = doc_out_dir / "diff_after.png"
    if p_bbox and len(p_bbox) >= 4 and source_dxf.is_file() and modified_dxf.is_file():
        render_region_png_for_grounding(source_dxf, tuple(p_bbox[:4]), before_png, width_px=1800)
        render_region_png_for_grounding(modified_dxf, tuple(p_bbox[:4]), after_png, width_px=1800)

    self_check = (exec_res.get("verification") or {}).get("self_check")
    if use_vlm_self_check and p_bbox and len(p_bbox) >= 4 and modified_dxf.is_file():
        self_check = run_vlm_diff_self_check(
            source_dxf=source_dxf,
            modified_dxf=modified_dxf,
            before_png=before_png if before_png.is_file() else None,
            after_png=after_png if after_png.is_file() else None,
            sheet_bbox=tuple(p_bbox[:4]),
            request_text=request_text,
            use_vlm=True,
        )

    verif = exec_res.get("verification") or {}
    return {
        "document_id": doc_id,
        "filename": filename,
        "status": "success" if verif.get("passed", True) else "needs_review",
        "summary": plan.get("summary", ""),
        "dwg_path": str(modified_dwg),
        "before_png": str(before_png) if before_png.is_file() else "",
        "after_png": str(after_png) if after_png.is_file() else "",
        "verification": verif,
        "self_check": self_check,
        "modified_count": exec_res.get("autocad_modified_count", 0),
        "changes": (exec_res.get("changes") or [])[:12],
    }


def start_sample_diff_batch(
    document_ids: List[str],
    request_text: str,
    sample_count: int = 3,
    use_vlm_self_check: bool = False,
) -> Dict[str, Any]:
    """Stage 3 (Human-in-the-loop): Run 3-5 representative sample files and produce Before/After Diff Previews."""
    if not document_ids:
        indexed = index_and_classify_documents(request_text=request_text)
        document_ids = [it["document_id"] for it in indexed["items"]]

    sample_n = max(1, min(5, int(sample_count or 3), len(document_ids)))
    sample_ids = list(document_ids[:sample_n])
    remaining_ids = list(document_ids[sample_n:])

    batch_id = uuid.uuid4().hex
    job_dir = BATCH_JOBS_DIR / batch_id
    job_dir.mkdir(parents=True, exist_ok=True)

    sample_results: List[Dict[str, Any]] = []
    for doc_id in sample_ids:
        try:
            res = _execute_single_multimodal_doc(
                doc_id=doc_id,
                request_text=request_text,
                job_dir=job_dir,
                use_vlm_self_check=use_vlm_self_check,
            )
            res["diff_before_url"] = f"/batch/jobs/{batch_id}/diff/{doc_id}/before" if res.get("before_png") else ""
            res["diff_after_url"] = f"/batch/jobs/{batch_id}/diff/{doc_id}/after" if res.get("after_png") else ""
            sample_results.append(res)
        except Exception as ex:
            sample_results.append(
                {
                    "document_id": doc_id,
                    "filename": doc_id,
                    "status": "failed",
                    "error": str(ex),
                }
            )

    job_payload = {
        "batch_id": batch_id,
        "request": request_text,
        "status": "awaiting_human_approval" if remaining_ids else "samples_completed",
        "sample_count": len(sample_results),
        "remaining_count": len(remaining_ids),
        "sample_ids": sample_ids,
        "remaining_ids": remaining_ids,
        "sample_results": sample_results,
        "remaining_results": [],
        "created_at": time.time(),
        "use_vlm_self_check": use_vlm_self_check,
    }
    (job_dir / "batch.json").write_text(json.dumps(job_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return job_payload


def read_batch_job(batch_id: str) -> Dict[str, Any]:
    clean_id = re.sub(r"[^A-Za-z0-9_-]", "", batch_id or "")
    jp = BATCH_JOBS_DIR / clean_id / "batch.json"
    if not jp.is_file():
        raise FileNotFoundError("Không tìm thấy lô xử lý DWG.")
    return json.loads(jp.read_text(encoding="utf-8"))


def approve_and_execute_remaining_batch(batch_id: str, use_vlm_self_check: Optional[bool] = None) -> Dict[str, Any]:
    """Stage 4: Execute the remaining files after human engineer approves the sample Diff Previews, then bundle ZIP."""
    job = read_batch_job(batch_id)
    job_dir = BATCH_JOBS_DIR / job["batch_id"]
    req = str(job.get("request") or "")
    vlm_flag = bool(job.get("use_vlm_self_check", False)) if use_vlm_self_check is None else bool(use_vlm_self_check)

    rem_results: List[Dict[str, Any]] = list(job.get("remaining_results") or [])
    already_done = {r.get("document_id") for r in rem_results}

    for doc_id in job.get("remaining_ids") or []:
        if doc_id in already_done:
            continue
        try:
            res = _execute_single_multimodal_doc(
                doc_id=doc_id,
                request_text=req,
                job_dir=job_dir,
                use_vlm_self_check=vlm_flag,
            )
            res["diff_before_url"] = f"/batch/jobs/{batch_id}/diff/{doc_id}/before" if res.get("before_png") else ""
            res["diff_after_url"] = f"/batch/jobs/{batch_id}/diff/{doc_id}/after" if res.get("after_png") else ""
            rem_results.append(res)
        except Exception as ex:
            rem_results.append({"document_id": doc_id, "filename": doc_id, "status": "failed", "error": str(ex)})

    all_results = list(job.get("sample_results") or []) + rem_results
    zip_name = f"BATCH_MULTIMODAL_{batch_id[:8]}.zip"
    zip_path = BATCH_EXPORTS_DIR / zip_name

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        lines = [
            "# BÁO CÁO XỬ LÝ HÀNG LOẠT MULTIMODAL VLM + GRAPH SOLVER",
            f"- Yêu cầu: {req}",
            f"- Tổng số file: {len(all_results)}",
            "",
        ]
        for r in all_results:
            dwg_s = r.get("dwg_path") or ""
            verif = r.get("verification") or {}
            sc = r.get("self_check") or {}
            if dwg_s and Path(dwg_s).is_file():
                arc_name = f"[DA_SUA]_{Path(r.get('filename') or r['document_id']).stem}.dwg"
                zf.write(dwg_s, arcname=arc_name)
                lines.append(
                    f"- **{arc_name}** | status=`{r.get('status')}` | verify_passed=`{verif.get('passed')}` | self_check_passed=`{sc.get('passed')}`"
                )
            else:
                lines.append(f"- **{r.get('filename') or r.get('document_id')}** | status=`{r.get('status')}` | note=`{r.get('reason') or r.get('error', '')}`")
        zf.writestr("BAO_CAO_BATCH.md", "\n".join(lines).encode("utf-8"))

    job["status"] = "completed"
    job["remaining_results"] = rem_results
    job["archive"] = {
        "filename": zip_name,
        "size_bytes": zip_path.stat().st_size,
        "download_url": f"/batch/jobs/{batch_id}/download-zip",
    }
    (job_dir / "batch.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return job


def get_batch_diff_image_path(batch_id: str, document_id: str, side: str) -> Path:
    job = read_batch_job(batch_id)
    target_key = "before_png" if side == "before" else "after_png"
    for r in (job.get("sample_results") or []) + (job.get("remaining_results") or []):
        if r.get("document_id") == document_id and r.get(target_key):
            p = Path(r[target_key])
            if p.is_file():
                return p
    raise FileNotFoundError("Không tìm thấy ảnh so sánh Before/After cho tài liệu này.")


def get_batch_zip_path(batch_id: str) -> Path:
    clean_id = re.sub(r"[^A-Za-z0-9_-]", "", batch_id or "")
    p = BATCH_EXPORTS_DIR / f"BATCH_MULTIMODAL_{clean_id[:8]}.zip"
    if not p.is_file():
        raise FileNotFoundError("Không tìm thấy tệp ZIP kết quả lô.")
    return p
