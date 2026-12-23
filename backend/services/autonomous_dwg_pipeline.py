"""Autonomous Zero-Shot DWG Edit Pipeline (3D Understanding + LayoutPartitioner + Visual Tags + AutoCAD 2027).

Cho phép hệ thống tự hiểu và tự sửa bất kỳ file DWG mới nào từ Web UI mà không cần dạy mẫu trước.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
import re
import shutil
import threading
import unicodedata
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

_VN_STOPWORDS = {
    "chieu", "dai", "rong", "cao", "day", "kich", "thuoc", "duong", "kinh",
    "ban", "kinh", "thanh", "tang", "giam", "them", "bot", "sua", "doi",
    "cap", "nhat", "chinh", "dung", "sai", "thep", "sat", "nhom", "inox",
    "ban", "chi", "tiet", "bo", "phan", "muc", "to", "so", "tu", "sang",
    "den", "len", "xuong", "mm", "cm", "m", "va", "voi", "cho", "cua",
    "trong", "ngoai", "han", "cat", "laser", "nham", "son", "ma", "rev",
}


def _norm_vn(text: str) -> str:
    s = (text or "").replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.lower()).strip()


def _extract_part_match_score(sheet_name: str, req_norm: str, codes: List[str]) -> int:
    score = 0
    for c in codes:
        cn = _norm_vn(c)
        if len(cn) >= 3 and cn in req_norm:
            score += 120
    clean_name = re.sub(r"\([^)]*\)", " ", sheet_name or "")
    nn = _norm_vn(clean_name)
    if nn and len(nn) >= 4 and nn in req_norm:
        score += 150
    toks = [t for t in re.split(r"[\s,./()-]+", nn) if len(t) >= 2 and t not in _VN_STOPWORDS]
    hits = sum(1 for t in toks if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", req_norm))
    if toks and hits >= min(2, len(toks)):
        score += hits * 45
    return score


def _resolve_active_dwg_and_dxf(
    folder: Path,
    status_data: Dict[str, Any],
    base_revision_id: Optional[str] = None,
) -> Tuple[Optional[Path], Optional[Path]]:
    dxf_rel = status_data.get("dxf")
    active_dxf = (folder / dxf_rel) if dxf_rel else None
    if (not active_dxf or not active_dxf.is_file()) and (folder / "original.dxf").is_file():
        active_dxf = folder / "original.dxf"
    active_dwg = (folder / "original.dwg") if (folder / "original.dwg").is_file() else None
    if active_dwg is None and not (folder / "converted" / "original.dxf").is_file() and (folder / "original.dxf").is_file():
        # Bản vẽ người dùng tải lên dạng DXF: dựng DWG một lần để AutoCAD đọc / sửa được
        from backend.services import catalog_service as storage

        active_dwg = storage.ensure_dwg_from_dxf(folder)

    if base_revision_id and re.fullmatch(r"[A-Za-z0-9_-]+", str(base_revision_id)):
        rev_dir = folder / "revisions" / str(base_revision_id)
        if (rev_dir / "modified.dxf").is_file():
            active_dxf = rev_dir / "modified.dxf"
        if (rev_dir / "export" / "modified.dwg").is_file():
            active_dwg = rev_dir / "export" / "modified.dwg"

    return active_dwg, active_dxf


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: Dict[str, threading.Lock] = {}


def _get_path_lock(key: str) -> threading.Lock:
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _ensure_working_dwg(
    folder: Path,
    source_dwg: Optional[Path],
    source_dxf: Optional[Path],
) -> Optional[Path]:
    """Ensure a .dwg source exists for AutoCAD processing, converting DXF-only uploads if needed."""
    if source_dwg and source_dwg.is_file() and source_dwg.stat().st_size > 0:
        return source_dwg
    if not source_dxf or not source_dxf.is_file() or source_dxf.stat().st_size <= 0:
        return None

    dxf_hash = hashlib.sha256(source_dxf.read_bytes()).hexdigest()[:12]
    target_dwg = folder / f"_working_{dxf_hash}.dwg"
    with _get_path_lock(f"dwg:{target_dwg}"):
        if target_dwg.is_file() and target_dwg.stat().st_size > 0:
            return target_dwg
        from cad.converter import DWGConverter, converter_path

        stage_dir = folder / f"_dxf2dwg_{uuid.uuid4().hex[:8]}"
        in_dir = stage_dir / "in"
        out_dir = stage_dir / "out"
        in_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(source_dxf, in_dir / source_dxf.name)
            DWGConverter(converter_path()).convert_dxf_to_dwg(str(in_dir), str(out_dir))
            cands = list(out_dir.glob("*.dwg"))
            if not cands or cands[0].stat().st_size <= 0:
                return None
            tmp_target = target_dwg.with_suffix(".dwg.tmp")
            shutil.copy2(cands[0], tmp_target)
            tmp_target.replace(target_dwg)
            return target_dwg
        except Exception as exc:
            logger.warning("DXF->DWG auto conversion failed (%s): %s", source_dxf, exc)
            return None
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)


def can_run_autonomous_zero_shot(
    document_id: str,
    base_revision_id: Optional[str] = None,
) -> bool:
    from backend.services import catalog_service as storage
    from backend.services.autocad_console_runner import ACORE_CONSOLE_PATH, PLUGIN_DLL_PATH

    active_provider = "gemini"
    try:
        from backend.services.ai_provider import settings as _provider_settings
        active_provider, _ = _provider_settings()
    except Exception:
        pass

    if active_provider in ("gemini", "openai"):
        if os.environ.get("AI_OFFLINE", "1").lower() not in ("0", "false", "no"):
            return False
        if active_provider == "gemini":
            try:
                from backend.services.gemini_service import settings as _load_gemini_settings
                _load_gemini_settings()
            except Exception:
                return False
    elif active_provider == "ollama":
        try:
            from backend.services.ollama_service import settings as _ollama_settings
            _ollama_settings()
        except Exception:
            return False

    if not ACORE_CONSOLE_PATH.is_file() or not PLUGIN_DLL_PATH.is_file():
        return False

    folder = storage.folder(document_id)
    st = storage.read_status(document_id)
    dwg, dxf = _resolve_active_dwg_and_dxf(folder, st, base_revision_id)
    return bool((dwg and dwg.is_file()) or (dxf and dxf.is_file()))


def _get_or_extract_drawing_map(
    folder: Path,
    source_dwg: Path,
    base_revision_id: Optional[str] = None,
) -> Dict[str, Any]:
    from backend.services.autocad_console_runner import extract_dwg_map_job

    dwg_hash = hashlib.sha256(source_dwg.read_bytes()).hexdigest()[:16]
    sub = f"autocad-map-v3-{dwg_hash}"
    map_dir = folder / sub
    map_file = map_dir / "drawing_map.json"
    with _get_path_lock(f"map:{map_file}"):
        if map_file.is_file():
            try:
                data = json.loads(map_file.read_text(encoding="utf-8"))
                if data.get("views") or data.get("auto_regions"):
                    return data
            except Exception:
                pass

        # File lớn (vd 17.8 MB, 16 nghìn đối tượng) cần nhiều thời gian hơn để AutoCAD bóc tách: tăng theo dung lượng
        size_mb = source_dwg.stat().st_size / 1e6
        ok, data, msg = extract_dwg_map_job(source_dwg, map_dir, timeout=int(min(900, max(180, 90 + 25 * size_mb))))
        if not ok or not data:
            raise ValueError(f"Không thể bóc tách bản đồ số CAD: {msg}")
        return data


def _bbox_center(bb: Dict[str, Any]) -> Tuple[float, float]:
    mn = bb.get("min") or [0.0, 0.0]
    mx = bb.get("max") or [0.0, 0.0]
    return (float(mn[0]) + float(mx[0])) * 0.5, (float(mn[1]) + float(mx[1])) * 0.5


def _point_in_sheet(pt: Tuple[float, float], sheet_bbox: List[float], margin: float = 15.0) -> bool:
    if len(sheet_bbox) < 4:
        return False
    return (
        sheet_bbox[0] - margin <= pt[0] <= sheet_bbox[2] + margin
        and sheet_bbox[1] - margin <= pt[1] <= sheet_bbox[3] + margin
    )


def resolve_3d_part_and_related_sheets(
    document_id: str,
    targets: List[Dict[str, Any]],
    root_target_ids: Optional[List[str]],
    request_text: str,
    part_selection: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Xác định đúng bộ phận mục tiêu từ yêu cầu + các tờ bản vẽ liên quan (lắp ghép / BOM / cụm)."""
    from backend.services import catalog_service as storage

    all_sheets: List[Dict[str, Any]] = []
    try:
        all_sheets = list(storage.load_fresh_sheets(document_id) or [])
    except Exception:
        all_sheets = []
    sheet_by_id = {s.get("id"): s for s in all_sheets if s.get("id")}
    for t in targets or []:
        if t.get("id") and t["id"] not in sheet_by_id:
            sheet_by_id[t["id"]] = t

    req_lower = (request_text or "").lower()
    req_norm = _norm_vn(request_text or "")
    sel_code = str((part_selection or {}).get("part_code") or "").strip()

    seed_sheet_ids: List[str] = []
    related_sheet_ids: List[str] = []
    matched_parts_desc: List[str] = []
    mating_parts_desc: List[str] = []
    req_clauses = [c.strip() for c in re.split(r"\s*(?:và|đồng thời|;|,)\s*", req_norm) if len(c.strip()) >= 2]
    match_texts = [req_norm] + [c for c in req_clauses if c != req_norm]

    for s in all_sheets:
        sid = s.get("id")
        if not sid:
            continue
        name = str(s.get("name") or "")
        codes = [str(c) for c in (s.get("source_codes") or [])]
        if (sel_code and (_norm_vn(sel_code) in _norm_vn(name) or any(_norm_vn(sel_code) in _norm_vn(c) for c in codes))) or any(
            _extract_part_match_score(name, mt, codes) >= 60 for mt in match_texts
        ):
            if sid not in seed_sheet_ids:
                seed_sheet_ids.append(sid)
                matched_parts_desc.append(f"- Tờ mục tiêu: {name or sid} ({', '.join(codes)})")

    # Mở rộng thêm từ Part Graph (BOM + fit edges + cụm tổng thể)
    graph_notes: List[str] = []
    try:
        from backend.services.part_graph_service import document_graph

        graph = document_graph(document_id)
        seed_nodes = set()
        seed_set_all = set(seed_sheet_ids) | set(root_target_ids or [])
        for n in graph.get("nodes", []):
            code = str(n.get("code") or "")
            ds = set(n.get("detail_sheets") or [])
            # Match both material/drawing code ("8.1.03172.001") AND BOM part labels ("Ct5", "số 5", "CT1")
            occ_labels = {
                str(o.get("part_number") or "").strip()
                for o in (n.get("bom_occurrences") or [])
                if str(o.get("part_number") or "").strip()
            }
            explicit_occ_match = any(
                (lbl.lower() in req_lower if len(lbl) >= 2 and not lbl.isdigit() else False)
                or bool(re.search(rf"\b(?:ct|chi\s*tiet|so|muc)\s*{re.escape(lbl.lower())}\b", req_norm))
                for lbl in occ_labels
            )
            explicit_code_match = bool(code and code.lower() in req_lower) or explicit_occ_match
            if (sel_code and code == sel_code) or explicit_code_match or (ds & seed_set_all):
                seed_nodes.add(code)
                for sid in n.get("detail_sheets") or []:
                    if explicit_code_match and sid not in seed_sheet_ids:
                        seed_sheet_ids.append(sid)
                        sh_obj = sheet_by_id.get(sid) or {}
                        matched_parts_desc.append(f"- Tờ mục tiêu (theo mã {code}): {sh_obj.get('name') or sid}")
                    elif sid not in seed_sheet_ids and sid not in related_sheet_ids:
                        related_sheet_ids.append(sid)
        # Transitive upward BFS: walk child (source) -> enclosing parent assembly (target) across all levels
        visited_codes = set(seed_nodes)
        queue = list(seed_nodes)
        edges_list = graph.get("edges", []) or []
        nodes_by_code = {str(n.get("code") or ""): n for n in graph.get("nodes", []) if n.get("code")}
        while queue:
            cur = queue.pop(0)
            for edge in edges_list:
                src, dst = str(edge.get("source") or ""), str(edge.get("target") or "")
                ekind = str(edge.get("kind") or "")
                nxt = None
                if src == cur and dst:
                    nxt = dst
                elif dst == cur and src and ekind != "assembly_bom" and cur in seed_nodes:
                    nxt = src
                if nxt and nxt not in visited_codes:
                    visited_codes.add(nxt)
                    queue.append(nxt)
                    ev = "; ".join(str(e.get("note") or "") for e in (edge.get("evidence") or [])[:2])
                    graph_notes.append(f"- Quan hệ Graph ({ekind}): {src} -> {dst}" + (f" [{ev}]" if ev else ""))
                elif (src == cur or dst == cur) and len(graph_notes) < 20:
                    ev = "; ".join(str(e.get("note") or "") for e in (edge.get("evidence") or [])[:2])
                    note_line = f"- Quan hệ Graph ({ekind}): {src} <-> {dst}" + (f" [{ev}]" if ev else "")
                    if note_line not in graph_notes:
                        graph_notes.append(note_line)

        # Sibling top-assembly expansion: assemblies sharing an upper product BOM sheet (e.g. C5 <-> C6 in top frame)
        top_reached = visited_codes - seed_nodes
        if top_reached:
            reached_bom_sheets = {
                sid
                for code_r in top_reached
                for o in ((nodes_by_code.get(code_r) or {}).get("bom_occurrences") or [])
                for sid in (o.get("sheet_ids") or [])
            }
            if reached_bom_sheets:
                for n in graph.get("nodes", []):
                    code_s = str(n.get("code") or "")
                    if not code_s or code_s in visited_codes:
                        continue
                    is_upper_asm = any(str(e.get("target") or "") == code_s for e in edges_list)
                    if is_upper_asm and any(
                        reached_bom_sheets & set(o.get("sheet_ids") or [])
                        for o in (n.get("bom_occurrences") or [])
                    ):
                        visited_codes.add(code_s)

            # Bounded downward BFS from affected parent/sibling assemblies to structural span child members (>=120mm)
            down_q = [c for c in visited_codes if c not in seed_nodes]
            while down_q:
                cur_p = down_q.pop(0)
                for edge in edges_list:
                    if str(edge.get("kind") or "") != "assembly_bom":
                        continue
                    src, dst = str(edge.get("source") or ""), str(edge.get("target") or "")
                    if dst == cur_p and src and src not in visited_codes:
                        node_c = nodes_by_code.get(src) or {}
                        if src.startswith(("9.", "3.8.", "4.8.")) or not node_c.get("detail_sheets"):
                            continue
                        is_sub_asm = any(str(e.get("target") or "") == src for e in edges_list)
                        has_span_dim = any(
                            float(m) >= 120.0
                            for o in (node_c.get("bom_occurrences") or [])
                            for m in re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", str(o.get("description") or "").replace(",", "."))
                        )
                        if not (is_sub_asm or has_span_dim):
                            continue
                        visited_codes.add(src)
                        down_q.append(src)

        for n in graph.get("nodes", []):
            code_n = str(n.get("code") or "")
            if code_n in visited_codes:
                for sid in n.get("detail_sheets") or []:
                    if sid not in seed_sheet_ids and sid not in related_sheet_ids:
                        related_sheet_ids.append(sid)
                for occ in n.get("bom_occurrences") or []:
                    for bsid in occ.get("sheet_ids") or []:
                        if bsid and bsid not in seed_sheet_ids and bsid not in related_sheet_ids:
                            related_sheet_ids.append(bsid)

        # Include assembly_structure BOM scopes & their continuation view sheets even when edges are empty
        asm_scopes: Set[str] = set()
        for a in (graph.get("assembly_structure") or {}).get("assemblies") or []:
            if a.get("domain") == "packaging":
                continue
            mem_c = {str(m.get("part_code") or "") for m in (a.get("members") or [])}
            own_c = str(a.get("owner_code") or "")
            if (mem_c & visited_codes) or (own_c and own_c in visited_codes):
                for sid in a.get("scope_ids") or []:
                    if sid:
                        asm_scopes.add(str(sid))
                        if sid not in seed_sheet_ids and sid not in related_sheet_ids:
                            related_sheet_ids.append(sid)
        if asm_scopes:
            try:
                from backend.services.dwg_constraint_solver import expand_assembly_continuation_sheet_ids
                for sid_c in sorted(expand_assembly_continuation_sheet_ids(all_sheets, asm_scopes, graph_data=graph)):
                    if sid_c not in seed_sheet_ids and sid_c not in related_sheet_ids:
                        related_sheet_ids.append(sid_c)
            except Exception:
                pass

        # Include top-level product/overview/BOM sheets (sharing product envelope, model code, or assembly keywords)
        if len(visited_codes) > len(seed_nodes) or graph_notes or asm_scopes:
            env_tokens: Set[str] = set()
            doc_model_tokens = {
                _norm_vn(m_d)
                for m_d in re.findall(r"\(([^)]+)\)", str(document_id or ""))
                if len(m_d.strip()) >= 4
            }
            for sid_k in list(seed_sheet_ids) + list(related_sheet_ids):
                sh_k = sheet_by_id.get(sid_k) or {}
                for m_e in re.findall(r"\b(\d{3,4})\s*[x×*]\s*(\d{3,4})\b", str(sh_k.get("name") or "")):
                    env_tokens.update(m_e)
            for s in all_sheets:
                sid = str(s.get("id") or "")
                if not sid or sid in seed_sheet_ids or sid in related_sheet_ids:
                    continue
                sn_n = _norm_vn(str(s.get("name") or ""))
                scodes_n = {_norm_vn(str(c)) for c in (s.get("source_codes") or [])}
                if (
                    any(h in sn_n for h in ("khung", "tong", "cum", "lap", "assembly", "base", "bom"))
                    or (doc_model_tokens and (doc_model_tokens & scodes_n or any(mt in sn_n for mt in doc_model_tokens)))
                    or (env_tokens and any(tok in sn_n for tok in env_tokens) and any(k in sn_n for k in ("chan", "khung", "mat", "base")))
                ):
                    related_sheet_ids.append(sid)
    except Exception:
        pass

    brief_lines: List[str] = []
    if matched_parts_desc:
        brief_lines.extend(matched_parts_desc)
    if mating_parts_desc:
        brief_lines.extend(mating_parts_desc)
    if graph_notes:
        brief_lines.extend(graph_notes[:12])

    return {
        "explicit_ptag": None,
        "seed_sheet_ids": seed_sheet_ids,
        "related_sheet_ids": related_sheet_ids,
        "sheet_by_id": sheet_by_id,
        "brief": "\n".join(brief_lines),
    }


def _synthesize_whole_drawing_target(
    source_dxf: Optional[Path],
    drawing_map: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Synthesize a fallback ModelSpace target when sheets-v3.json has no title-block sheets."""
    xs: List[float] = []
    ys: List[float] = []
    for coll in (drawing_map.get("auto_regions") or [], drawing_map.get("views") or []):
        for item in coll:
            bb = item.get("bounding_box") or {}
            mn, mx = bb.get("min") or [], bb.get("max") or []
            if len(mn) >= 2 and len(mx) >= 2:
                xs.extend([float(mn[0]), float(mx[0])])
                ys.extend([float(mn[1]), float(mx[1])])
    if (not xs or not ys) and source_dxf and source_dxf.is_file():
        try:
            import ezdxf
            from ezdxf import bbox as ezbbox

            doc = ezdxf.readfile(str(source_dxf.resolve()))
            ext = ezbbox.extents(doc.modelspace(), fast=True)
            if ext.has_data:
                xs = [float(ext.extmin.x), float(ext.extmax.x)]
                ys = [float(ext.extmin.y), float(ext.extmax.y)]
        except Exception:
            pass
    if not xs or not ys:
        return None
    pad = max(15.0, max(max(xs) - min(xs), max(ys) - min(ys)) * 0.04)
    return {
        "id": "MODEL_SHEET_1",
        "name": "Bản vẽ chính (Model)",
        "bbox": [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad],
    }


def _select_regions_for_targets(
    drawing_map: Dict[str, Any],
    targets: List[Dict[str, Any]],
    root_target_ids: Optional[List[str]],
    request_text: str,
    dep_info: Optional[Dict[str, Any]] = None,
    source_dxf: Optional[Path] = None,
) -> List[Tuple[Dict[str, Any], Tuple[float, float, float, float], List[Dict[str, Any]]]]:
    """Nhóm các AutoRegion theo khung mục tiêu + toàn bộ khung chi tiết liên quan/lắp ghép (tối đa 6 khung)."""
    auto_regions = drawing_map.get("auto_regions") or []
    all_views = drawing_map.get("views") or []
    nums = set()
    for m in re.findall(r"\d+(?:\.\d+)?", request_text or ""):
        try:
            nums.add(round(float(m), 2))
        except Exception:
            pass

    dep_info = dep_info or {}
    seed_sids = set(dep_info.get("seed_sheet_ids") or [])
    related_sids = set(dep_info.get("related_sheet_ids") or [])
    sheet_by_id = dep_info.get("sheet_by_id") or {}

    ordered_targets = list(targets or [])
    existing_ids = {t.get("id") for t in ordered_targets if t.get("id")}
    # If caller passed only a UI-active sheet subset without naming a part, automatically include
    # any sheets from sheet_by_id containing requested numeric dimensions or assembly hints.
    if sheet_by_id and len(sheet_by_id) > len(ordered_targets) and nums and not seed_sids:
        for sid, sh_cand in sheet_by_id.items():
            if sid in existing_ids or len(sh_cand.get("bbox") or []) < 4:
                continue
            sbb_c = sh_cand["bbox"]
            has_num_hit = any(
                _point_in_sheet(_bbox_center(v.get("bounding_box") or {}), sbb_c, margin=25.0)
                and any(
                    any(abs(float(dm.get("measurement", -9999)) - n) <= 0.8 for n in nums)
                    for pc in v.get("part_clusters", [])
                    for dm in pc.get("associated_dimensions", [])
                )
                for v in all_views
            )
            if has_num_hit:
                ordered_targets.append(sh_cand)
                existing_ids.add(sid)
    for sid in list(seed_sids) + list(related_sids):
        if sid not in existing_ids and sid in sheet_by_id:
            ordered_targets.append(sheet_by_id[sid])
            existing_ids.add(sid)

    if root_target_ids or seed_sids:
        rset = set(root_target_ids or []) | seed_sids
        ordered_targets.sort(key=lambda t: (0 if t.get("id") in rset else (1 if t.get("id") in related_sids else 2)))

    # Gắn mỗi tờ bản vẽ với danh sách auto_regions bên trong nó
    sheet_groups: List[Tuple[int, Dict[str, Any], Tuple[float, float, float, float], List[Dict[str, Any]]]] = []
    used_reg_ids = set()
    for sh in ordered_targets:
        sbb = sh.get("bbox") or []
        if len(sbb) < 4:
            continue
        matched_regs = []
        for reg in auto_regions:
            rid = reg.get("region_id")
            if rid in used_reg_ids:
                continue
            rcx, rcy = _bbox_center(reg.get("bounding_box") or {})
            if _point_in_sheet((rcx, rcy), sbb, margin=25.0):
                matched_regs.append(reg)
        if not matched_regs:
            # Fallback trực tiếp bằng Views nằm trong khung bản vẽ
            v_in = [v for v in all_views if _point_in_sheet(_bbox_center(v.get("bounding_box") or {}), sbb, margin=25.0)]
            if v_in:
                matched_regs = [
                    {
                        "region_id": f"SHEET_{sh.get('id')}",
                        "title": sh.get("name") or sh.get("id"),
                        "bounding_box": {"min": [sbb[0], sbb[1]], "max": [sbb[2], sbb[3]]},
                        "orthographic_groups": [],
                        "views": v_in,
                    }
                ]
        if not matched_regs:
            continue

        score = 0
        sid = sh.get("id")
        if sid in seed_sids:
            score += 220
        elif root_target_ids and sid in root_target_ids:
            score += 200
        elif sid in related_sids:
            score += 110
        # Cộng điểm khớp tên bộ phận / mã chi tiết theo tiếng Việt chuẩn hóa
        sh_codes = [str(c) for c in (sh.get("source_codes") or [])]
        score += _extract_part_match_score(str(sh.get("name") or ""), _norm_vn(request_text or ""), sh_codes)

        # Cộng điểm nếu vùng có chứa kích thước nhắc tới trong user_request
        matched_dim_count = 0
        for reg in matched_regs:
            for v in reg.get("views", []):
                for pc in v.get("part_clusters", []):
                    for dm in pc.get("associated_dimensions", []):
                        val = round(float(dm.get("measurement", -9999)), 2)
                        if any(abs(val - n) <= 0.5 for n in nums):
                            matched_dim_count += 1
                            score += 15
            title = (reg.get("title") or "").lower()
            if title and any(tok in _norm_vn(request_text or "") for tok in _norm_vn(title).split() if len(tok) >= 3 and tok not in _VN_STOPWORDS):
                score += 14
        if matched_dim_count == 0 and sid not in seed_sids and not (root_target_ids and sid in root_target_ids):
            total_dims = sum(len(pc.get("associated_dimensions", [])) for reg in matched_regs for v in reg.get("views", []) for pc in v.get("part_clusters", []))
            if total_dims == 0:
                score -= 20
        sh_name = (sh.get("name") or "").lower()
        if any(k in sh_name for k in ("tổng", "cụm", "lắp", "khung sắt")):
            score += 15
        for reg in matched_regs:
            used_reg_ids.add(reg.get("region_id"))
        world_box = (float(sbb[0]), float(sbb[1]), float(sbb[2]), float(sbb[3]))
        sheet_groups.append((score, sh, world_box, matched_regs))

    if not sheet_groups and auto_regions:
        # Fallback toàn ModelSpace theo các vùng auto_regions có nhiều dimension nhất
        for reg in auto_regions:
            rbb = reg.get("bounding_box") or {}
            rmn, rmx = rbb.get("min") or [0, 0], rbb.get("max") or [0, 0]
            dim_cnt = sum(len(pc.get("associated_dimensions", [])) for v in reg.get("views", []) for pc in v.get("part_clusters", []))
            if dim_cnt > 0:
                sheet_groups.append((dim_cnt, {"id": reg.get("region_id"), "name": reg.get("title")}, (rmn[0] - 10, rmn[1] - 10, rmx[0] + 10, rmx[1] + 10), [reg]))

    if not sheet_groups and all_views:
        synth = _synthesize_whole_drawing_target(source_dxf, drawing_map)
        if synth:
            sbb = synth["bbox"]
            sheet_groups.append((
                100,
                synth,
                (float(sbb[0]), float(sbb[1]), float(sbb[2]), float(sbb[3])),
                [{
                    "region_id": "MODEL_REGION_1",
                    "title": synth["name"],
                    "bounding_box": {"min": [sbb[0], sbb[1]], "max": [sbb[2], sbb[3]]},
                    "orthographic_groups": [],
                    "views": all_views,
                }],
            ))

    if not sheet_groups and source_dxf and source_dxf.is_file():
        synth = _synthesize_whole_drawing_target(source_dxf, drawing_map)
        if synth:
            sbb = synth["bbox"]
            sheet_groups.append((
                80,
                synth,
                (float(sbb[0]), float(sbb[1]), float(sbb[2]), float(sbb[3])),
                [{
                    "region_id": "MODEL_REGION_1",
                    "title": synth["name"],
                    "bounding_box": {"min": [sbb[0], sbb[1]], "max": [sbb[2], sbb[3]]},
                    "orthographic_groups": [],
                    "views": [{
                        "view_id": "MODEL_VIEW_1",
                        "bounding_box": {"min": [sbb[0], sbb[1]], "max": [sbb[2], sbb[3]]},
                        "part_clusters": [],
                    }],
                }],
            ))

    sheet_groups.sort(key=lambda x: -x[0])
    # Chỉ kích hoạt chế độ tập trung 2 tờ khi người dùng thực sự chọn một chi tiết lẻ trong bản vẽ lớn (>= 4 tờ)
    # và tờ đó không phải tờ lắp ghép tổng thể (tránh cắt cụt bản vẽ 2-3 tờ như 9.1.06248 / M05).
    req_norm_sel = _norm_vn(request_text or "")
    assembly_focus = any(
        _is_assembly_sheet(sheet_by_id.get(rid) or {}, None)
        for rid in (root_target_ids or [])
    ) or any(k in req_norm_sel for k in ("toan bo", "tat ca", "khung", "cum ", "lap ghep", "tong the", "assembly", "frame"))
    explicit_single_focus = (
        bool(root_target_ids)
        and len(root_target_ids) <= 2
        and len(targets or []) >= 4
        and not assembly_focus
    )
    if explicit_single_focus and not seed_sids:
        focused_groups = [sheet_groups[0]] if sheet_groups else []
        r_set = set(root_target_ids)
        for grp in sheet_groups[1:]:
            g_score, g_sh, _, _ = grp
            g_id = g_sh.get("id")
            if g_id in r_set or (g_id in related_sids and g_score >= 120):
                focused_groups.append(grp)
            if len(focused_groups) >= 2:
                break
        if focused_groups:
            return [(sh, wb, regs) for _, sh, wb, regs in focused_groups]

    # Khi xử lý toàn file hoặc theo tên bộ phận: chỉ giữ các tờ thực sự khớp (>= 60 điểm, tối đa 6 tờ khi có nhiều chi tiết).
    # Ưu tiên đa dạng hóa mỗi bộ phận (base name) tối đa 1 tờ cao điểm nhất trước, rồi mới lấy thêm tờ phụ cùng bộ phận.
    high_conf = [g for g in sheet_groups if g[0] >= 60]
    pool = high_conf or sheet_groups
    limit = 6 if (len(seed_sids) >= 2 or len(high_conf) > 3) else 3
    chosen: List[Tuple[int, Dict[str, Any], Tuple[float, float, float, float], List[Dict[str, Any]]]] = []
    seen_base_names = set()
    chosen_ids = set()
    for g in pool:
        base_n = re.sub(r"\s*\([^)]*\)\s*", "", str(g[1].get("name") or "")).strip().lower()
        key = base_n or str(g[1].get("id") or "")
        if key not in seen_base_names:
            seen_base_names.add(key)
            chosen.append(g)
            chosen_ids.add(g[1].get("id"))
            if len(chosen) >= limit:
                break
    if len(chosen) < limit:
        for g in pool:
            if g[1].get("id") not in chosen_ids:
                chosen.append(g)
                chosen_ids.add(g[1].get("id"))
                if len(chosen) >= limit:
                    break
    return [(sh, wb, regs) for _, sh, wb, regs in chosen]


_BOILERPLATE_TEXT = {
    "lần", "người lập:", "kiểm tra :", "duyệt :", "yckt 2 :", "mục đích sử dụng :",
    "số lượng :", "vật liệu :", "ngày vẽ :", "mã tp :", "tên sản phẩm :",
    "nội dung chỉnh sửa", "người sửa", "ngày sửa", "mã btp :", "bảng kê",
}


def _is_substantive_snippet(text: str) -> bool:
    s = (text or "").strip()
    if not s or len(s) <= 2:
        return False
    low = s.lower()
    if low in _BOILERPLATE_TEXT or low.rstrip(":") in {x.rstrip(":") for x in _BOILERPLATE_TEXT}:
        return False
    if re.fullmatch(r"[A-Za-z0-9]{1,2}", s):
        return False
    return True


def _style_font_map(doc: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for st in doc.styles:
            name = str(getattr(st.dxf, "name", "") or "").strip()
            font = str(getattr(st.dxf, "font", "") or "").strip()
            if name:
                out[name.lower()] = font
    except Exception:
        pass
    return out


def _build_sheet_text_snippets(
    dxf_path: Path,
    world_box: Tuple[float, float, float, float],
    preloaded_doc: Any = None,
) -> List[Dict[str, Any]]:
    import ezdxf
    from backend.services.vn_cad_encoding import decode_cad_text

    doc = preloaded_doc if preloaded_doc is not None else ezdxf.readfile(str(dxf_path.resolve()))
    font_map = _style_font_map(doc)
    msp = doc.modelspace()
    min_x, min_y, max_x, max_y = world_box
    out: List[Dict[str, Any]] = []

    def _dec(raw_txt: str, ent: Any) -> str:
        st_name = str(getattr(getattr(ent, "dxf", None), "style", "") or "")
        return decode_cad_text(raw_txt, font_file=font_map.get(st_name.lower(), ""), style_name=st_name)

    for t in msp.query("TEXT MTEXT"):
        ins = getattr(t.dxf, "insert", None)
        if ins is None:
            continue
        if min_x - 10 <= ins.x <= max_x + 10 and min_y - 10 <= ins.y <= max_y + 10:
            raw = t.plain_text() if hasattr(t, "plain_text") else str(t.dxf.text or "")
            dec = _dec(raw, t)
            if _is_substantive_snippet(dec):
                out.append({"kind": t.dxftype(), "handle": t.dxf.handle, "text": dec.strip()[:220]})

    for ins_ent in msp.query("INSERT"):
        ip = getattr(ins_ent.dxf, "insert", None)
        if ip and min_x - 15 <= ip.x <= max_x + 15 and min_y - 15 <= ip.y <= max_y + 15:
            for att in getattr(ins_ent, "attribs", []) or []:
                tag = str(getattr(att.dxf, "tag", "") or "")
                val = _dec(str(getattr(att.dxf, "text", "") or "").strip(), att).strip()
                if _is_substantive_snippet(val):
                    out.append({"kind": f"ATTRIB:{tag}", "handle": att.dxf.handle, "text": val[:180]})

    for tbl in msp.query("ACAD_TABLE"):
        ip = getattr(tbl.dxf, "insert", None)
        if ip and min_x - 20 <= ip.x <= max_x + 20 and min_y - 20 <= ip.y <= max_y + 20:
            try:
                geom_name = getattr(tbl.dxf, "geometry", None)
                if geom_name and geom_name in doc.blocks:
                    for e in doc.blocks[geom_name]:
                        if e.dxftype() in ("TEXT", "MTEXT"):
                            raw = e.plain_text() if hasattr(e, "plain_text") else str(e.dxf.text or "")
                            v = re.sub(r"\s+", " ", _dec(raw, e)).strip()
                            if _is_substantive_snippet(v):
                                out.append({"kind": "ACAD_TABLE", "handle": str(tbl.dxf.handle), "text": v[:180]})
            except Exception:
                pass

    # Ưu tiên các dòng có số đo/quy cách hoặc mô tả dài trước
    out.sort(key=lambda x: (0 if re.search(r"\d+(?:[.,]\d+)?", x["text"]) else 1, -len(x["text"])))
    return out[:35]


class RequestValueNotFound(ValueError):
    """Số cũ người dùng nêu ("đổi A thành B") không có trên bản vẽ: báo lại người dùng, không đoán sửa chỗ khác."""


_RELATIVE_RE = re.compile(
    r"\b(?:them|bot|ra|lai|di|len|xuong|hon)\s*\d+(?:[.,]\d+)?\s*(?:mm|cm|m)?\b"
    r"|\b(?:tang|giam|keo dai|rut ngan|noi dai|cat ngan)\b[^\d]{0,40}\d")


def _raise_if_ambiguous_relative(document_id: str, request_text: str) -> None:
    """Yêu cầu tương đối không nêu số cũ ("tăng chiều dài thêm 50mm") mà không xác định được kích thước nào: hỏi lại
    người dùng (chi tiết nào, kích thước nào) thay vì để bộ máy dự phòng đoán và kéo giãn hàng loạt kích thước."""
    from backend.services.dwg_constraint_solver import parse_explicit_transitions
    if parse_explicit_transitions(request_text or ""):
        return
    norm = _norm_vn(request_text or "")
    if not _RELATIVE_RE.search(norm):
        return
    hints: List[str] = []
    try:
        from backend.services.intent_service import extract_axis
        from backend.services.drawing_understanding_service import feature_catalog, ready_understanding
        und = ready_understanding(document_id)
        axis = extract_axis(request_text) or ""
        words = {"dai": ("dai",), "cao": ("cao",), "doc": ("cao", "doc"), "ngang": ("rong", "ngang"),
                 "rong": ("rong", "ngang"), "day": ("day",)}.get(axis, ())
        cands: List[Tuple[float, str]] = []
        seen = set()
        for f in (feature_catalog(und, {}) if und else []):
            name = str(f.get("dac_trung") or "").strip()
            part = str(f.get("chi_tiet") or "").strip()
            vals = f.get("gia_tri") or []
            if not name or not vals or (words and not any(w in _norm_vn(name) for w in words)):
                continue
            nums = [float(m) for v in vals for m in re.findall(r"\d+(?:\.\d+)?", str(v))]
            key = (_norm_vn(part), tuple(sorted(set(nums))))
            if key in seen:
                continue
            seen.add(key)
            cands.append((max(nums) if nums else 0.0,
                          f"{name}{(' (' + part + ')') if part else ''}: {' / '.join(str(v) for v in vals[:3])}"))
        # kích thước tổng (lớn) trước: "chiều dài" thường là chiều dài tổng của một chi tiết
        hints = [t for _, t in sorted(cands, key=lambda c: -c[0])[:5]]
    except Exception:
        hints = []
    msg = ("Chưa xác định được bạn muốn đổi kích thước nào của chi tiết nào nên chưa sửa bản vẽ. "
           "Bạn nêu rõ tên chi tiết hoặc số đang ghi, ví dụ \"đổi A thành B ở <tên chi tiết>\".")
    if hints:
        msg += " Một số kích thước phù hợp trên bản vẽ: " + "; ".join(hints) + "."
    raise RequestValueNotFound(msg)


def plan_autonomous_zero_shot(
    document_id: str,
    targets: List[Dict[str, Any]],
    request_text: str,
    base_revision_id: Optional[str] = None,
    root_target_ids: Optional[List[str]] = None,
    part_selection: Optional[Dict[str, Any]] = None,
    author_name: Optional[str] = None,
    author_username: Optional[str] = None,
    author_role: Optional[str] = None,
    notes: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Lập kế hoạch chỉnh sửa tự động hoàn toàn cho mọi file DWG bất kỳ."""
    from backend.services import catalog_service as storage
    from backend.services.visual_tag_grounding import (
        call_gemini_zero_shot_multi_view,
        normalize_plan_for_database_engine,
        render_annotated_tags_on_image,
        render_region_png_for_grounding,
    )
    from cad.edit_engine import digest

    from backend.services import database_service as database
    eff_name, eff_uname, eff_role = database.resolve_author(author_name, author_username, author_role)
    if eff_name and not database.is_placeholder_author(eff_name):
        author_name = eff_name
    elif database.is_placeholder_author(author_name):
        author_name = eff_name or None
    if eff_uname:
        author_username = eff_uname
    if eff_role:
        author_role = eff_role

    folder = storage.folder(document_id)
    st = storage.read_status(document_id)
    source_dwg, source_dxf = _resolve_active_dwg_and_dxf(folder, st, base_revision_id)
    source_dwg = _ensure_working_dwg(folder, source_dwg, source_dxf)
    if not source_dwg or not source_dwg.is_file():
        return None
    if not source_dxf or not source_dxf.is_file():
        return None

    # 0. Số người dùng nêu không ghi ở đâu trên bản vẽ: đo nét vẽ, dựng kích thước tạm đúng chỗ rồi lập kế hoạch như thường
    origin_dxf = source_dxf
    measured: Optional[Dict[str, Any]] = None
    try:
        from backend.services.geometry_measure_service import prepare as _measure_unlabelled

        measured = _measure_unlabelled(folder, source_dwg, source_dxf, list(storage.load_fresh_sheets(document_id) or []), request_text, document_id)
    except RequestValueNotFound:
        raise
    except Exception as ms_err:
        from backend.services.gemini_http import is_overload_error as _busy

        if _busy(ms_err):
            raise
        logger.warning("Geometry measuring skipped (%s): %s", document_id, ms_err)
    if measured:
        source_dwg, source_dxf = measured["dwg"], measured["dxf"]

    # 1. Bóc tách Bản đồ số đa vùng + Xác định đúng bộ phận & các tờ chi tiết liên quan
    dep_info = resolve_3d_part_and_related_sheets(document_id, targets, root_target_ids, request_text, part_selection=part_selection)
    drawing_map = _get_or_extract_drawing_map(folder, source_dwg, base_revision_id=base_revision_id)
    eff_targets = list(targets or [])
    if not eff_targets:
        synth_t = _synthesize_whole_drawing_target(source_dxf, drawing_map)
        if synth_t:
            eff_targets = [synth_t]
    selected_groups = _select_regions_for_targets(
        drawing_map,
        eff_targets,
        root_target_ids,
        request_text,
        dep_info=dep_info,
        source_dxf=source_dxf,
    )
    if not selected_groups:
        return None

    plan_id = uuid.uuid4().hex
    work_dir = folder / "change-plans" / f"_auto3d_{plan_id}"
    work_dir.mkdir(parents=True, exist_ok=True)

    tagged_pairs: List[Tuple[Path, Dict[str, Any]]] = []
    combined_views: Dict[str, Any] = {}
    combined_dims: Dict[str, Any] = {}
    combined_ortho: List[Dict[str, Any]] = []
    all_dim_handles: List[str] = []
    all_text_snippets: List[Dict[str, Any]] = []

    v_idx = 1
    d_idx = 1
    dim_handle_to_sheet: Dict[str, Dict[str, Any]] = {}
    view_tag_to_sheet: Dict[str, Dict[str, Any]] = {}
    topo_clusters_all: List[Dict[str, Any]] = []
    topo_bindings_all: List[Dict[str, Any]] = []
    try:
        import ezdxf as _ez
        from backend.services.vlm_constraint_graph_service import (
            build_topological_constraint_graph,
            render_annotated_graph_overlay,
        )
        _doc_topo = _ez.readfile(str(source_dxf.resolve()))
    except Exception:
        _doc_topo = None

    for g_idx, (sh, world_box, regs) in enumerate(selected_groups, 1):
        base_png = work_dir / f"sheet_{g_idx}_base.png"
        tagged_png = work_dir / f"sheet_{g_idx}_tagged.png"
        ok_png = render_region_png_for_grounding(source_dxf, world_box, base_png, width_px=2400, preloaded_doc=_doc_topo)
        if not ok_png or not base_png.is_file():
            continue

        merged_region = {
            "views": [v for r in regs for v in r.get("views", [])],
            "orthographic_groups": [g for r in regs for g in r.get("orthographic_groups", [])],
        }
        tag_lookup = render_annotated_tags_on_image(
            base_png,
            merged_region,
            world_box,
            tagged_png,
            view_start_index=v_idx,
            dim_start_index=d_idx,
        )
        if _doc_topo is not None:
            try:
                _tg_bundle = build_topological_constraint_graph(_doc_topo, tuple(world_box[:4]))
                render_annotated_graph_overlay(tagged_png, tuple(world_box[:4]), _tg_bundle, tagged_png)
                for _cl in (_tg_bundle.get("clusters") or [])[:25]:
                    topo_clusters_all.append(
                        {
                            "region_id": sh.get("id"),
                            "cluster_id": _cl["cluster_id"],
                            "role": _cl["role"],
                            "bbox": _cl["bbox"],
                            "entity_count": _cl["entity_count"],
                        }
                    )
                for _bd in (_tg_bundle.get("dimension_bindings") or [])[:35]:
                    topo_bindings_all.append(_bd)
            except Exception as _tg_err:
                logger.debug("Topological graph overlay skipped (%s): %s", sh.get("id"), _tg_err)
        v_idx += len(tag_lookup.get("views", {}))
        d_idx += len(tag_lookup.get("dimensions", {}))

        combined_views.update(tag_lookup.get("views", {}))
        combined_dims.update(tag_lookup.get("dimensions", {}))
        combined_ortho.extend(tag_lookup.get("orthographic_groups", []))
        for vt in tag_lookup.get("views", {}).keys():
            view_tag_to_sheet[str(vt)] = sh
        for dm in tag_lookup.get("dimensions", {}).values():
            if dm.get("handle"):
                h_u = str(dm["handle"]).upper()
                all_dim_handles.append(dm["handle"])
                dim_handle_to_sheet[h_u] = sh

        ctx_item = {
            "region_id": sh.get("id") or f"SHEET_{g_idx}",
            "region_title": sh.get("name") or f"Khung #{g_idx}",
            **tag_lookup,
        }
        tagged_pairs.append((tagged_png, ctx_item))
        all_text_snippets.extend(_build_sheet_text_snippets(source_dxf, world_box, preloaded_doc=_doc_topo))

    if not tagged_pairs:
        return None

    # 3. Suy luận Zero-Shot đa hình chiếu với ẢNH GẮN THẺ [V_i]/[D_j] + BẢN ĐỒ PHỤ THUỘC
    from backend.services.dwg_constraint_solver import (
        resolve_request_transitions as _solve_req_trans,
        score_sheet_priority_for_pair as _score_sheet_prio,
    )

    ai_raw: Dict[str, Any] = {}
    edit_batch: Dict[str, Any] = {"universal_dimension_edits": [], "text_updates": [], "dimension_handles_to_refresh": list(all_dim_handles)}
    measured_focus: Dict[float, Set[str]] = {}
    for m_h, m_s in zip((measured or {}).get("handles") or [], (measured or {}).get("specs") or []):
        measured_focus.setdefault(float(m_s["value"]), set()).add(str(m_h).upper())
    combined_lookup = {
        "views": combined_views,
        "dimensions": combined_dims,
        "orthographic_groups": combined_ortho,
    }
    try:
        topo_summary_payload = (
            {"clusters": topo_clusters_all[:40], "dimension_bindings": topo_bindings_all[:60]}
            if topo_clusters_all
            else None
        )
        ai_raw = call_gemini_zero_shot_multi_view(
            request_text,
            tagged_pairs,
            drawing_texts=all_text_snippets[:160],
            model_override="gemini-2.5-flash",
            document_id=document_id,
            dependency_brief=dep_info.get("brief") or None,
            topological_graph_summary=topo_summary_payload,
        )
        edit_batch = normalize_plan_for_database_engine(ai_raw, combined_lookup, all_dim_handles)
    except Exception as ai_err:
        from backend.services.gemini_http import AIOverloadedError, is_overload_error
        if is_overload_error(ai_err):
            # Hết hạn mức / quá tải: báo thử lại, KHÔNG âm thầm dùng bộ giải dự phòng (dễ sửa sai, sót số ghi)
            logger.warning("Vision AI quá tải, dừng lập kế hoạch để người dùng thử lại (%s): %s", document_id, ai_err)
            raise AIOverloadedError(str(ai_err)) from ai_err
        cand_dims = list(combined_dims.values())
        if _solve_req_trans(request_text, candidate_dims=cand_dims):
            logger.warning("Vision AI fallback to deterministic+graph constraint solver (%s): %s", document_id, ai_err)
            ai_raw = {"reasoning_summary": "Tự động phân tích thông số yêu cầu kết hợp đồ thị hình học CAD.", "_model_used": "constraint-solver"}
        else:
            raise

    # 3.5. Đồng bộ toàn bộ bản vẽ & bảng kê trong file (Zero-Shot Cross-Sheet Propagation)
    if measured_focus:
        edit_batch["_measured_focus"] = measured_focus
        edit_batch["_measured_specs"] = {str(h).upper(): s for h, s in zip(measured["handles"], measured["specs"])}
    try:
        edit_batch, extra_dim_meta, extra_dim_to_sheet, extra_txt_to_sheet = _propagate_edits_across_all_dwg_sheets(
            source_dxf=source_dxf,
            drawing_map=drawing_map,
            all_sheets=(dep_info.get("sheet_by_id") or {}),
            targets=targets,
            root_target_ids=root_target_ids,
            request_text=request_text,
            edit_batch=edit_batch,
            dim_lookup=combined_dims,
            dim_handle_to_sheet=dim_handle_to_sheet,
            document_id=document_id,
            dep_info=dep_info,
            ai_raw=ai_raw,
            tagged_lookup=combined_lookup,
        )
        for h_u, meta in extra_dim_meta.items():
            if h_u not in combined_dims:
                combined_dims[f"_EXTRA_{h_u}"] = meta
        dim_handle_to_sheet.update(extra_dim_to_sheet)
    except Exception as prop_err:
        logger.warning("Cross-sheet propagation fallback (%s): %s", document_id, prop_err)
        extra_txt_to_sheet = {}

    unmatched_olds = edit_batch.pop("_unmatched_old_values", None) or []
    if unmatched_olds:
        from backend.services.dwg_constraint_solver import parse_explicit_transitions as _pet_um
        req_olds_um = {round(float(t["old"]), 6) for t in _pet_um(request_text or "")}
        if req_olds_um and req_olds_um <= {round(float(v), 6) for v in unmatched_olds}:
            nums_um = ", ".join(f"{v:g}" for v in sorted(req_olds_um))
            raise RequestValueNotFound(
                f"Bản vẽ không có kích thước nào đang ghi {nums_um} mm, đo nét vẽ cũng không thấy chỗ nào đúng số này. Vui lòng kiểm tra lại số cần đổi "
                f"(hoặc nêu tên chi tiết / kích thước cần sửa)."
            )

    product_analysis = edit_batch.pop("_product_analysis", None)
    if not product_analysis and isinstance(ai_raw, dict) and (ai_raw.get("product_name") or ai_raw.get("assembly_components") or ai_raw.get("chain_conflicts")):
        product_analysis = {
            "product_name": str(ai_raw.get("product_name") or "").strip() or "Sản phẩm CAD",
            "analysis_mode": "vision_semantic",
            "is_unseparated_assembly": len(selected_groups) <= 2,
            "reasoning": str(ai_raw.get("reasoning_summary") or "").strip(),
            "components": list(ai_raw.get("assembly_components") or []),
            "chain_conflicts": list(ai_raw.get("chain_conflicts") or []),
            "allowed_view_ids": [],
            "blocked_view_ids": [],
        }

    chain_conflicts_list = list((product_analysis or {}).get("chain_conflicts") or [])
    if measured_focus:
        planned = {str(u.get("target_dim_handle") or "").upper() for u in edit_batch.get("universal_dimension_edits") or []}
        planned |= {str(v.get("handle") or "").upper() for v in edit_batch.get("dimension_verifications") or []}
        lost = {m_v: m_hs for m_v, m_hs in measured_focus.items() if not (m_hs & planned)}
        if lost and measured:
            # Các bộ lập kế hoạch không dựng được gì: kéo thẳng theo chỗ đã đo, kết quả vẫn được đo lại bằng nét vẽ sau khi sửa
            try:
                planned |= _edit_measured_places_directly(source_dxf, edit_batch, lost, measured, request_text,
                                                          list(storage.load_fresh_sheets(document_id) or []))
            except Exception as dm_err:
                logger.warning("Direct measured edit skipped: %s", dm_err)
        for m_v, m_hs in measured_focus.items():
            if not (m_hs & planned):
                raise RequestValueNotFound(
                    f"Đã tìm thấy {len(m_hs)} chỗ dài {m_v:g} mm trên nét vẽ (bản vẽ không ghi số này) nhưng chưa dựng được cách kéo giãn an toàn, "
                    f"nên chưa sửa. Bạn nêu thêm tên chi tiết hoặc vị trí để sửa đúng chỗ.")
    has_exec_ops = bool(
        edit_batch.get("universal_dimension_edits")
        or edit_batch.get("stretches")
        or edit_batch.get("isometric_stretches")
        or edit_batch.get("text_updates")
        or edit_batch.get("block_deformations")
        or edit_batch.get("nesting_grids")
    )
    if not has_exec_ops and not chain_conflicts_list:
        _raise_if_ambiguous_relative(document_id, request_text)
        return None
    conflict_warnings = [str(c.get("reason") or "").strip() for c in chain_conflicts_list if isinstance(c, dict) and c.get("reason")]
    has_blocking_conflict = (not has_exec_ops) and bool(conflict_warnings)

    edit_batch["auto_mark_revision"] = True
    edit_batch["revision_author"] = str(author_name or author_username or "AI CAD").strip() or "AI CAD"
    edit_batch["revision_note"] = _build_concise_revision_note(request_text)

    # 4. Tạo bản ghi ChangePlan tương thích hoàn toàn với Web UI (hỗ trợ đa chi tiết / đa thông số)
    edits_preview = []
    synthetic_ops = []
    sub_request_details: List[Dict[str, Any]] = []
    edit_counts_by_sheet: Dict[str, int] = {}
    reasons_by_sheet: Dict[str, List[str]] = {}
    sheet_obj_by_id: Dict[str, Dict[str, Any]] = {
        str(sh.get("id")): sh for sh, _, _ in selected_groups if sh.get("id")
    }
    req_clauses_raw = [c.strip() for c in re.split(r"\s*(?:và|đồng thời|;|,)\s*", request_text or "") if c.strip()]

    def _infer_dim_label_and_axis(old_val: Any, new_val: Any, dm_meta: Dict[str, Any], matched_role_hint: Optional[str] = None) -> Tuple[str, str, str]:
        ori = str(dm_meta.get("orientation") or "").lower()
        axis_txt = (
            "Ngang (X)" if ("horiz" in ori or ori == "h")
            else ("Dọc (Y)" if ("vert" in ori or ori == "v")
            else ("Đường kính (Ø)" if "diam" in ori
            else ("Bán kính (R)" if "rad" in ori else (ori or "Theo phương đo CAD"))))
        )
        matched_clause = None
        for cl in req_clauses_raw:
            nums_cl = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", cl)]
            try:
                if (new_val is not None and any(abs(float(new_val) - n) <= 0.5 for n in nums_cl)) and (
                    old_val in ("", None) or any(abs(float(old_val) - n) <= 0.8 for n in nums_cl) or len(nums_cl) == 1
                ):
                    matched_clause = cl
                    break
            except Exception:
                pass
        if not matched_clause:
            for cl in req_clauses_raw:
                nums_cl = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", cl)]
                try:
                    if (new_val is not None and any(abs(float(new_val) - n) <= 0.5 for n in nums_cl)) or (
                        old_val not in ("", None) and any(abs(float(old_val) - n) <= 0.8 for n in nums_cl)
                    ):
                        matched_clause = cl
                        break
                except Exception:
                    pass
        cl_norm = _norm_vn(matched_clause or "")
        role_map = {
            "length": ("Chiều dài", "length"),
            "height": ("Chiều cao", "height"),
            "width": ("Chiều rộng", "width"),
            "thickness": ("Độ dày", "thickness"),
            "diameter": ("Đường kính", "diameter"),
            "radius": ("Bán kính", "radius"),
        }
        if any(k in cl_norm for k in ("chieu dai", "length", "dai")):
            dim_name, dim_key = "Chiều dài", "length"
        elif any(k in cl_norm for k in ("chieu cao", "height", "cao")):
            dim_name, dim_key = "Chiều cao", "height"
        elif any(k in cl_norm for k in ("chieu rong", "width", "rong", "be rong")):
            dim_name, dim_key = "Chiều rộng", "width"
        elif any(k in cl_norm for k in ("do day", "thickness", "day")):
            dim_name, dim_key = "Độ dày", "thickness"
        elif any(k in cl_norm for k in ("duong kinh", "phi", "diameter")):
            dim_name, dim_key = "Đường kính", "diameter"
        elif any(k in cl_norm for k in ("ban kinh", "radius")):
            dim_name, dim_key = "Bán kính", "radius"
        elif matched_role_hint in role_map:
            dim_name, dim_key = role_map[matched_role_hint]
        else:
            from backend.services.assembly_semantics_service import classify_dimension_semantic_role
            sem_r = classify_dimension_semantic_role(dm_meta, None) if dm_meta else ""
            if sem_r == "thickness" and ("Dọc" in axis_txt or float(old_val or 0.0) <= 10.0):
                dim_name, dim_key = "Độ dày", "thickness"
            elif "diam" in ori:
                dim_name, dim_key = "Đường kính", "diameter"
            elif "rad" in ori:
                dim_name, dim_key = "Bán kính", "radius"
            elif "Ngang" in axis_txt:
                dim_name, dim_key = "Kích thước ngang", "length"
            elif "Dọc" in axis_txt:
                dim_name, dim_key = "Kích thước dọc", "height"
            else:
                dim_name, dim_key = "Kích thước CAD", "dimension"
        return dim_name, dim_key, axis_txt

    pg_obj: Optional[Dict[str, Any]] = None
    graph_deg_by_sheet: Dict[str, int] = {}
    bom_label_by_sid: Dict[str, str] = {}
    bom_label_by_code: Dict[str, str] = {}
    cascade_depth_by_sid: Dict[str, int] = {}
    cascade_role_by_sid: Dict[str, str] = {}
    seed_sid_set = set(dep_info.get("seed_sheet_ids") or [])

    try:
        from backend.services.part_graph_service import document_graph
        pg_obj = document_graph(document_id)
        deg_c: Dict[str, int] = {}
        edges_pg = pg_obj.get("edges", []) or []
        nodes_pg = pg_obj.get("nodes", []) or []
        for ed in edges_pg:
            deg_c[str(ed.get("source") or "")] = deg_c.get(str(ed.get("source") or ""), 0) + 1
            deg_c[str(ed.get("target") or "")] = deg_c.get(str(ed.get("target") or ""), 0) + 1

        def _fmt_bom_lbl(raw_pn: str) -> str:
            t = str(raw_pn or "").strip()
            if not t:
                return ""
            return f"Ct{t}" if t.isdigit() else t

        nodes_by_code_pg = {}
        seed_codes_pg = set()
        for nd in nodes_pg:
            code_n = str(nd.get("code") or "")
            if code_n:
                nodes_by_code_pg[code_n] = nd
            dc = deg_c.get(code_n, 0)
            pns = [_fmt_bom_lbl(o.get("part_number") or "") for o in (nd.get("bom_occurrences") or []) if str(o.get("part_number") or "").strip()]
            best_pn = pns[0] if pns else ""
            if best_pn and code_n and code_n not in bom_label_by_code:
                bom_label_by_code[code_n] = best_pn
            for dsid in nd.get("detail_sheets") or []:
                ds_s = str(dsid)
                graph_deg_by_sheet[ds_s] = graph_deg_by_sheet.get(ds_s, 0) + dc
                if best_pn and ds_s not in bom_label_by_sid:
                    bom_label_by_sid[ds_s] = best_pn
                if ds_s in seed_sid_set and code_n:
                    seed_codes_pg.add(code_n)

        # Tính thứ tự tầng lan truyền (depth=0 cho chi tiết gốc user yêu cầu -> 1,2,3 cho cụm lắp cha/con -> 90 cho tổng thể)
        code_depth: Dict[str, int] = {c: 0 for c in seed_codes_pg}
        code_dir: Dict[str, str] = {c: "root" for c in seed_codes_pg}
        bfs_q = list(seed_codes_pg)
        while bfs_q:
            cur_c = bfs_q.pop(0)
            cur_d = code_depth[cur_c]
            for ed in edges_pg:
                src_e, dst_e = str(ed.get("source") or ""), str(ed.get("target") or "")
                if src_e == cur_c and dst_e and dst_e not in code_depth:
                    code_depth[dst_e] = cur_d + 1
                    code_dir[dst_e] = "up"
                    bfs_q.append(dst_e)
                elif dst_e == cur_c and src_e and src_e not in code_depth:
                    code_depth[src_e] = cur_d + 1
                    code_dir[src_e] = "down"
                    bfs_q.append(src_e)

        max_asm_d = max((d for d in code_depth.values()), default=0)
        for nd in nodes_pg:
            code_n = str(nd.get("code") or "")
            for dsid in nd.get("detail_sheets") or []:
                ds_s = str(dsid)
                if ds_s in seed_sid_set:
                    cascade_depth_by_sid[ds_s] = 0
                    cascade_role_by_sid[ds_s] = "Chi tiết gốc (User yêu cầu)"
                elif code_n in code_depth:
                    cascade_depth_by_sid[ds_s] = code_depth[code_n]
                    if code_dir.get(code_n) == "down":
                        cascade_role_by_sid[ds_s] = "Chi tiết con đồng bộ theo"
                    else:
                        cascade_role_by_sid[ds_s] = "Cụm lắp ráp liên quan"
                else:
                    cascade_depth_by_sid.setdefault(ds_s, max_asm_d + 2)
    except Exception:
        pass

    def _sheet_identity(sh_obj: Dict[str, Any], fallback_idx: int) -> Tuple[str, str, str, str]:
        sid = str(sh_obj.get("id") or "")
        sname = str(sh_obj.get("name") or "Chi tiết CAD")
        scodes = [str(c) for c in (sh_obj.get("source_codes") or []) if c]
        p_code = scodes[0] if scodes else (sid or sname)
        p_num = bom_label_by_sid.get(sid) or bom_label_by_code.get(p_code) or ""
        if not p_num:
            m_ct = re.search(r"\b(Ct\s*\d+|Cụm\s*\d+|C\d+)\b", sname, re.I)
            if m_ct:
                p_num = re.sub(r"\s+", "", m_ct.group(1)).replace("Cụm", "C").replace("cụm", "C")
            elif _is_assembly_sheet(sh_obj, None):
                p_num = "Tổng thể"
        return sid, sname, p_code, p_num

    dim_by_handle = {str(v.get("handle", "")).upper(): v for v in combined_dims.values() if v.get("handle")}
    from backend.services.dwg_constraint_solver import resolve_request_transitions as _resolve_req_trans_ui
    req_pairs_user = _resolve_req_trans_ui(request_text, candidate_dims=list(dim_by_handle.values()))
    if not req_pairs_user:
        req_pairs_user = _parse_request_transitions(request_text)
    matched_user_pair_indices = set()

    def _is_direct_user_match(old_v: Any, new_v: Any, sh_name_low: str) -> int:
        try:
            ov = float(old_v) if old_v != "" and old_v is not None else None
            nv = float(new_v) if new_v is not None else None
        except Exception:
            return -1
        for pi, pr in enumerate(req_pairs_user):
            if nv is not None and abs(nv - pr["new"]) <= 0.6 and (ov is None or abs(ov - pr["old"]) <= 0.8):
                return pi
        return -1

    req_norm_plan = _norm_vn(request_text or "")

    # Hợp nhất cả universal_dimension_edits VÀ các kích thước tổng đã xác minh trong dimension_verifications (vd 711 -> 720, 1038 -> 860)
    combined_dim_ops: List[Dict[str, Any]] = []
    seen_op_handles = set()
    for ue in edit_batch.get("universal_dimension_edits", []):
        dh_u = str(ue.get("target_dim_handle") or "").upper()
        combined_dim_ops.append(dict(ue, _source_kind="stretch"))
        if dh_u:
            seen_op_handles.add(dh_u)
    for dv in list(edit_batch.get("dimension_verifications") or []) + list(edit_batch.get("soft_dimension_verifications") or []):
        dh_v = str(dv.get("handle") or "").upper()
        exp_v = dv.get("expected_measurement")
        if not dh_v or dh_v in seen_op_handles or exp_v is None:
            continue
        dm_v = dim_by_handle.get(dh_v, {})
        old_v = dv.get("before_measurement") if dv.get("before_measurement") is not None else dm_v.get("measurement")
        if old_v is not None and abs(float(exp_v) - float(old_v)) <= 0.1:
            continue
        seen_op_handles.add(dh_v)
        combined_dim_ops.append(
            {
                "target_dim_handle": dh_v,
                "new_measurement": float(exp_v),
                "before_measurement": old_v,
                "anchor_mode": "verified_overall",
                "scope_entity_handles": [],
                "_source_kind": "verified_overall",
            }
        )

    # Chọn đại diện tốt nhất cho mỗi cặp user request theo điểm khớp bộ phận + độ trung tâm trên đồ thị lắp ghép
    best_idx_by_pair: Dict[int, Tuple[int, int]] = {}
    for i_chk, ue_chk in enumerate(combined_dim_ops):
        dh_c = str(ue_chk.get("target_dim_handle") or "").upper()
        dm_c = dim_by_handle.get(dh_c, {})
        om_c = ue_chk.get("before_measurement") if ue_chk.get("before_measurement") is not None else dm_c.get("measurement", "")
        nm_c = ue_chk.get("new_measurement")
        vt_c = str(dm_c.get("view_tag") or "")
        osh_c = dim_handle_to_sheet.get(dh_c) or view_tag_to_sheet.get(vt_c) or selected_groups[0][0]
        sname_l = str(osh_c.get("name") or "").lower()
        osid_c = str(osh_c.get("id") or "")
        pi = _is_direct_user_match(om_c, nm_c, sname_l)
        if pi >= 0:
            prio_score = _score_sheet_prio(
                osh_c,
                req_norm_plan,
                graph_degree=graph_deg_by_sheet.get(osid_c, 0),
                is_seed=(osid_c in seed_sid_set),
            )
            if om_c not in ("", None):
                prio_score += 40
            if osid_c in seed_sid_set:
                prio_score += 25
            prio_score += min(20, len(ue_chk.get("scope_entity_handles") or []))
            if ue_chk.get("_source_kind") == "stretch":
                prio_score += 5
            if pi not in best_idx_by_pair or prio_score > best_idx_by_pair[pi][0]:
                best_idx_by_pair[pi] = (prio_score, i_chk)
    primary_ue_indices = {v[1] for v in best_idx_by_pair.values()}
    matched_pair_by_ue_idx = {v[1]: k for k, v in best_idx_by_pair.items()}

    for idx_ue, ue in enumerate(combined_dim_ops):
        dh = str(ue.get("target_dim_handle") or "")
        dm_meta = dim_by_handle.get(dh.upper(), {})
        old_m = ue.get("before_measurement") if ue.get("before_measurement") is not None else dm_meta.get("measurement", "")
        new_m = ue.get("new_measurement")
        vt = str(dm_meta.get("view_tag") or "")
        owner_sh = dim_handle_to_sheet.get(dh.upper()) or view_tag_to_sheet.get(vt) or selected_groups[0][0]
        sid, sname, p_code, p_num = _sheet_identity(owner_sh, idx_ue + 1)
        if sid:
            sheet_obj_by_id[sid] = owner_sh
            edit_counts_by_sheet[sid] = edit_counts_by_sheet.get(sid, 0) + 1
            reasons_by_sheet.setdefault(sid, []).append(f"DIM #{dh}: {old_m} -> {new_m:g} mm")
        pi_hit = matched_pair_by_ue_idx.get(idx_ue)
        role_hint = req_pairs_user[pi_hit].get("role") if pi_hit is not None else None
        dim_label, dim_key, axis_txt = _infer_dim_label_and_axis(old_m, new_m, dm_meta, matched_role_hint=role_hint)
        if ue.get("_source_kind") == "verified_overall":
            reason_txt = "Kích thước tổng đồng bộ tự động qua kéo nhánh đối xứng"
            guide_txt = f"Tờ {sid or sname} · DIM #{dh} (tổng đồng bộ)"
        else:
            pos_tag = ""
            if len(dm_meta.get("xyz") or []) >= 2 and len(owner_sh.get("bbox") or []) >= 4:
                sbb_p = owner_sh["bbox"]
                fx = (float(dm_meta["xyz"][0]) - float(sbb_p[0])) / max(1.0, float(sbb_p[2]) - float(sbb_p[0]))
                fy = (float(dm_meta["xyz"][1]) - float(sbb_p[1])) / max(1.0, float(sbb_p[3]) - float(sbb_p[1]))
                v_zone = "trên" if fy >= 0.62 else ("dưới" if fy <= 0.38 else "giữa")
                h_zone = "trái" if fx <= 0.38 else ("phải" if fx >= 0.62 else "giữa")
                pos_tag = f" [cụm {v_zone}-{h_zone}]"
            reason_txt = f"Tự động đồng bộ hình chiếu{pos_tag} (anchor={ue.get('anchor_mode')}, scope={len(ue.get('scope_entity_handles', []))} đối tượng)"
            guide_txt = f"Tờ {sid or sname}{pos_tag} · DIM #{dh} (đồng bộ {len(ue.get('scope_entity_handles', []))} đối tượng)"
        sh_xyz = dm_meta.get("xyz") or (
            [(float(owner_sh["bbox"][0]) + float(owner_sh["bbox"][2])) * 0.5, (float(owner_sh["bbox"][1]) + float(owner_sh["bbox"][3])) * 0.5, 0.0]
            if len(owner_sh.get("bbox") or []) >= 4 else []
        )
        edits_preview.append(
            {
                "entity_ref": dh,
                "part_number": p_num,
                "purpose": "geometry",
                "sheet_id": sid,
                "sheet_name": sname,
                "before": f"{old_m} mm" if old_m != "" else "-",
                "after": f"{new_m:g} mm",
                "reason": f"[{p_code} · #{sid}] {reason_txt}" if sid else reason_txt,
            }
        )
        if ue.get("_source_kind") == "stretch":
            synthetic_ops.append(
                {
                    "ref": dh,
                    "action": "replace_geometry",
                    "sheet_id": sid,
                    "sheet_name": sname,
                    "before": str(old_m),
                    "after": str(new_m),
                    "xyz": sh_xyz,
                    "reason": reason_txt,
                }
            )
        is_prim = (idx_ue in primary_ue_indices) or (len(req_pairs_user) == 0 and idx_ue == 0)
        c_depth = 0 if is_prim else cascade_depth_by_sid.get(sid, 0 if sid in seed_sid_set else 50)
        if _is_top_product_sheet(owner_sh, pg_obj) and not is_prim and sid not in seed_sid_set:
            c_depth = max(c_depth, 80)
        c_role = cascade_role_by_sid.get(sid) or ("Chi tiết gốc (User yêu cầu)" if (is_prim or sid in seed_sid_set) else ("Khung tổng thể / Sản phẩm" if c_depth >= 80 else "Cụm / chi tiết liên quan"))
        sub_request_details.append(
            {
                "part_numbers": [p_num] if p_num else [],
                "stt": p_num,
                "part_code": p_code,
                "part_name": sname,
                "sheet_id": sid,
                "sheet_name": sname,
                "is_user_requested": is_prim,
                "cascade_role": c_role,
                "_cascade_depth": c_depth,
                "_pair_idx": pi_hit if is_prim else 9999,
                "request": f"{sname}: {dim_label} {old_m} -> {new_m:g} mm",
                "dimension": dim_key,
                "dimension_name": dim_label,
                "axis": axis_txt,
                "before_mm": round(float(old_m), 2) if old_m != "" else None,
                "target_mm": round(float(new_m), 2) if new_m is not None else None,
                "measurement_guide": guide_txt,
            }
        )

    # Bổ sung đại diện cho các tờ chỉ cập nhật qua 3D DIM Text-Override / Bảng kê BOM (vd 228F79 '250->255', 228F17, 22F4C6, 203ECA)
    existing_sub_dim_keys = {(str(d.get("sheet_id") or ""), d.get("before_mm"), d.get("target_mm")) for d in sub_request_details}
    rule_num_pairs = []
    for r_all in all_rules_for_ui if False else []:
        pass
    # Trích cặp số thực tế từ text_updates cho các tờ chưa có UE/VERIF cùng cặp số
    for idx_tu_sub, tu_s in enumerate(edit_batch.get("text_updates", []), 1):
        th_s = str(tu_s.get("handle") or "").upper()
        sh_s = (extra_txt_to_sheet or {}).get(th_s)
        if not sh_s:
            continue
        sid_s, sname_s, pcode_s, pnum_s = _sheet_identity(sh_s, idx_tu_sub)
        ot_s = str(tu_s.get("old_text") or "")
        nt_s = str(tu_s.get("new_text") or "")
        # Tìm số thay đổi trong old_text vs new_text (vd 250 -> 255 hoặc 247 -> 252)
        old_nums_t = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", ot_s.replace(",", "."))
        new_nums_t = re.findall(r"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])", nt_s.replace(",", "."))
        if len(old_nums_t) == len(new_nums_t):
            for o_t, n_t in zip(old_nums_t, new_nums_t):
                if o_t == n_t:
                    continue
                try:
                    ov_t, nv_t = round(float(o_t), 2), round(float(n_t), 2)
                except Exception:
                    continue
                if ov_t < 10.0 or nv_t < 10.0 or abs(nv_t - ov_t) < 0.2:
                    continue
                if (sid_s, ov_t, nv_t) in existing_sub_dim_keys:
                    continue
                existing_sub_dim_keys.add((sid_s, ov_t, nv_t))
                cd_s = cascade_depth_by_sid.get(sid_s, 0 if sid_s in seed_sid_set else 50)
                if _is_top_product_sheet(sh_s, pg_obj) and sid_s not in seed_sid_set:
                    cd_s = max(cd_s, 80)
                cr_s = cascade_role_by_sid.get(sid_s) or ("Khung tổng thể / Sản phẩm" if cd_s >= 80 else "Đồng bộ quy cách / 3D")
                sub_request_details.append(
                    {
                        "part_numbers": [pnum_s] if pnum_s else [],
                        "stt": pnum_s,
                        "part_code": pcode_s,
                        "part_name": sname_s,
                        "sheet_id": sid_s,
                        "sheet_name": sname_s,
                        "is_user_requested": False,
                        "cascade_role": cr_s,
                        "_cascade_depth": cd_s,
                        "_pair_idx": 9999,
                        "request": f"{sname_s}: Đồng bộ quy cách / 3D {ov_t:g} -> {nv_t:g} mm",
                        "dimension": "dimension",
                        "dimension_name": "Quy cách / 3D",
                        "axis": "Đồng bộ theo lắp ghép",
                        "before_mm": ov_t,
                        "target_mm": nv_t,
                        "measurement_guide": f"Tờ {sid_s or sname_s} · đồng bộ text/quy cách #{th_s}",
                    }
                )

    # Bảo đảm mọi mệnh đề trong yêu cầu gốc của user đều hiện diện trong sub_request_details (kể cả sửa qua text/block/coupled)
    conflict_sheet_names = {
        str(c.get("sheet_name") or "").strip()
        for c in chain_conflicts_list
        if isinstance(c, dict) and c.get("sheet_name")
    }
    conflict_owner_sh = next(
        (sh for sh, _, _ in selected_groups if str(sh.get("name") or "").strip() in conflict_sheet_names),
        None,
    )
    for pi, pr in enumerate(req_pairs_user):
        if pi in best_idx_by_pair:
            continue
        sh_fb = conflict_owner_sh or (selected_groups[0][0] if selected_groups else {})
        fsid, fsname, fp_code, fp_num = _sheet_identity(sh_fb, 1)
        ori_fb_cad = ""
        for dv in combined_dims.values():
            try:
                if abs(float(dv.get("measurement") or 0.0) - float(pr["old"])) <= 0.35:
                    ori_fb_cad = str(dv.get("orientation") or "")
                    if ori_fb_cad in ("Horizontal", "Vertical"):
                        break
            except Exception:
                pass
        def_axis_txt = "Dọc (Y)" if ori_fb_cad == "Vertical" else ("Ngang (X)" if ori_fb_cad == "Horizontal" else "Theo yêu cầu")
        role_map_fb = {
            "length": ("Chiều dài", "length", def_axis_txt if ori_fb_cad else "Ngang (X)"),
            "height": ("Chiều cao", "height", "Dọc (Y)"),
            "width": ("Chiều rộng", "width", def_axis_txt if ori_fb_cad else "Ngang (X)"),
            "thickness": ("Độ dày", "thickness", def_axis_txt),
            "diameter": ("Đường kính", "diameter", "Đường kính (Ø)"),
            "radius": ("Bán kính", "radius", "Bán kính (R)"),
        }
        d_lbl, d_key, d_ax = role_map_fb.get(pr.get("role", ""), ("Kích thước", "dimension", def_axis_txt))
        sub_request_details.append(
            {
                "part_numbers": [fp_num],
                "stt": fp_num,
                "part_code": fp_code,
                "part_name": fsname,
                "sheet_id": fsid,
                "sheet_name": fsname,
                "is_user_requested": True,
                "blocked_by_conflict": has_blocking_conflict,
                "_pair_idx": pi,
                "request": f"{fsname}: {d_lbl} {pr['old']:g} -> {pr['new']:g} mm",
                "dimension": d_key,
                "dimension_name": d_lbl,
                "axis": d_ax,
                "before_mm": round(float(pr["old"]), 2),
                "target_mm": round(float(pr["new"]), 2),
                "measurement_guide": (
                    f"Tờ {fsid or fsname} · tạm giữ nguyên do xung đột phủ bì"
                    if has_blocking_conflict
                    else f"Tờ {fsid or fsname} · đồng bộ theo yêu cầu trực tiếp"
                ),
            }
        )

    # Sắp xếp đúng thứ tự chuỗi lan truyền: Chi tiết user yêu cầu (depth=0) -> Cụm cấp 1 -> Cụm cấp 2 -> Sản phẩm / Tổng thể
    sub_request_details.sort(
        key=lambda d: (
            0 if d.get("is_user_requested") else 1,
            d.get("_pair_idx", 9999) if d.get("is_user_requested") else d.get("_cascade_depth", 50),
            str(d.get("sheet_name") or ""),
            float(d.get("before_mm") or 0.0),
        )
    )
    for d in sub_request_details:
        d.pop("_pair_idx", None)
        d.pop("_cascade_depth", None)
    for idx_tu, tu in enumerate(edit_batch.get("text_updates", []), 1):
        th = str(tu.get("handle") or "")
        old_t = str(tu.get("old_text") or "-")
        new_t = str(tu.get("new_text") or "")
        owner_txt_sh = (extra_txt_to_sheet or {}).get(th.upper()) or (selected_groups[0][0] if selected_groups else {})
        tsid, tsname, _, tp_num = _sheet_identity(owner_txt_sh, idx_tu) if owner_txt_sh else ("", "", "", "Chú thích")
        if tsid:
            sheet_obj_by_id[tsid] = owner_txt_sh
            if tsid not in edit_counts_by_sheet:
                edit_counts_by_sheet[tsid] = 0
                reasons_by_sheet.setdefault(tsid, [])
            edit_counts_by_sheet[tsid] += 1
            reasons_by_sheet[tsid].append(f"Text #{th}: {old_t[:65]} -> {new_t[:65]}")
        txt_xyz = (
            [(float(owner_txt_sh["bbox"][0]) + float(owner_txt_sh["bbox"][2])) * 0.5, (float(owner_txt_sh["bbox"][1]) + float(owner_txt_sh["bbox"][3])) * 0.5, 0.0]
            if len(owner_txt_sh.get("bbox") or []) >= 4 else []
        )
        txt_reason = "Cập nhật text/bảng kê/quy cách đồng bộ theo kích thước mới"
        edits_preview.append(
            {
                "entity_ref": th,
                "part_number": tp_num if tsid else "Chú thích",
                "purpose": "annotation",
                "sheet_id": tsid,
                "sheet_name": tsname,
                "before": old_t,
                "after": new_t,
                "reason": txt_reason,
            }
        )
        synthetic_ops.append(
            {
                "ref": th,
                "action": "replace_text",
                "sheet_id": tsid,
                "sheet_name": tsname,
                "before": old_t,
                "after": new_t,
                "xyz": txt_xyz,
                "reason": txt_reason,
            }
        )

    for bdef in edit_batch.get("block_deformations", []):
        bname = str(bdef.get("block_name") or "")
        for bsid_raw, bsh in (extra_txt_to_sheet or {}).items():
            if bsid_raw == f"_BLK_{bname}" and bsh and bsh.get("id"):
                bsid = str(bsh["id"])
                sheet_obj_by_id[bsid] = bsh
                edit_counts_by_sheet[bsid] = edit_counts_by_sheet.get(bsid, 0) + 1
                reasons_by_sheet.setdefault(bsid, []).append(f"Block {bname}: đồng bộ hình học")

    changed_targets: List[Dict[str, Any]] = []
    affected_components: List[Dict[str, Any]] = []
    impact_nodes: List[Dict[str, Any]] = []
    seed_codes: List[str] = []
    ordered_edit_sheets = sorted(
        edit_counts_by_sheet.items(),
        key=lambda kv: (
            0 if kv[0] in seed_sid_set else (
                80 if _is_top_product_sheet(sheet_obj_by_id.get(kv[0]) or {}, pg_obj)
                else cascade_depth_by_sid.get(kv[0], 40)
            ),
            str((sheet_obj_by_id.get(kv[0]) or {}).get("name") or kv[0]),
        ),
    )
    for s_idx, (sid, cnt) in enumerate(ordered_edit_sheets, 1):
        sh_obj = sheet_obj_by_id.get(sid) or {}
        _, sname, p_code, p_num = _sheet_identity(sh_obj, s_idx)
        sn_low = _norm_vn(sname)
        is_top_prod = (sid not in seed_sid_set) and _is_top_product_sheet(sh_obj, pg_obj)
        role_comp = cascade_role_by_sid.get(sid)
        if not role_comp:
            if sid in seed_sid_set:
                role_comp = "Chi tiết gốc (User yêu cầu)"
            elif is_top_prod:
                role_comp = "Khung tổng thể / Sản phẩm"
            elif "cum" in sn_low:
                role_comp = "Cụm lắp ráp liên quan"
            else:
                role_comp = "Chi tiết liên quan"
        elif is_top_prod:
            role_comp = "Khung tổng thể / Sản phẩm"
        detail_reasons = list(dict.fromkeys(reasons_by_sheet.get(sid) or [request_text]))
        change_detail_txt = "; ".join(detail_reasons[:4])
        changed_targets.append(
            {
                "id": sid,
                "name": sname,
                "kind": sh_obj.get("kind") or "sheet",
                "layout": sh_obj.get("layout") or "Model",
                "part_code": p_code,
                "changes_count": cnt,
                "summary": f"Sửa {cnt} hạng mục & đồng bộ hình chiếu",
                "reasons": detail_reasons,
            }
        )
        affected_components.append(
            {
                "part_number": p_num,
                "part_code": p_code,
                "part_name": sname,
                "sheet_id": sid,
                "role": role_comp,
                "change_detail": change_detail_txt,
            }
        )
        if p_code not in seed_codes:
            seed_codes.append(p_code)
            impact_nodes.append(
                {
                    "code": p_code,
                    "detail_sheets": [sid],
                    "bom_occurrences": [{"part_number": p_num, "description": sname}],
                }
            )
    if not changed_targets and selected_groups:
        sh0 = conflict_owner_sh or selected_groups[0][0]
        sid0, sname0, p_code0, p_num0 = _sheet_identity(sh0, 1)
        changed_targets.append(
            {
                "id": sid0,
                "name": sname0,
                "kind": sh0.get("kind") or "sheet",
                "layout": sh0.get("layout") or "Model",
                "part_code": p_code0,
                "changes_count": len(edits_preview) if not has_blocking_conflict else 0,
                "summary": (
                    "Phát hiện xung đột phủ bì — cần chọn phương án xử lý"
                    if has_blocking_conflict
                    else "Đồng bộ quy cách / chữ theo yêu cầu"
                ),
                "reasons": conflict_warnings[:3] if has_blocking_conflict else [request_text],
            }
        )
        affected_components.append({"part_number": p_num0, "part_code": p_code0, "part_name": sname0, "sheet_id": sid0, "role": "Chi tiết gốc"})

    primary_subs = [d for d in sub_request_details if d.get("is_user_requested")] or sub_request_details[:1]
    first_sub = primary_subs[0] if primary_subs else {}
    all_part_nums = list(dict.fromkeys([c["part_number"] for c in affected_components if c.get("part_number")]))
    interpreted_clauses = [
        {
            "dimension": d.get("dimension") or "dimension",
            "dimension_name": d.get("dimension_name") or "Kích thước",
            "before_mm": d.get("before_mm"),
            "target_mm": d.get("target_mm"),
            "part_numbers": d.get("part_numbers") or all_part_nums,
            "part_code": d.get("part_code") or "",
            "part_name": d.get("part_name") or "",
            "axis": d.get("axis") or "",
            "sheet_id": d.get("sheet_id") or "",
        }
        for d in primary_subs
    ]
    request_interpretation: Dict[str, Any] = {
        "mode": "autonomous_zero_shot_3d",
        "part_numbers": all_part_nums,
        "part_code": first_sub.get("part_code") or (affected_components[0].get("part_code") if affected_components else ""),
        "dimension": first_sub.get("dimension") or "dimension",
        "dimension_name": first_sub.get("dimension_name") or "Kích thước",
        "measured_before_mm": first_sub.get("before_mm"),
        "target_mm": first_sub.get("target_mm"),
        "clauses": interpreted_clauses,
        "affected_sheet_count": len(changed_targets),
        "edit_count": len(sub_request_details) or len(edits_preview),
    }
    request_review_obj = {
        "status": "complete",
        "clauses": [{"clause": d["request"], "status": "checked"} for d in primary_subs if d.get("request")],
    } if primary_subs else None
    sub_requests = [d["request"] for d in sub_request_details] or ([request_text] if request_text else [])
    for v_um in sorted({float(v) for v in unmatched_olds}):
        sub_requests.append(f"Không sửa: bản vẽ không có kích thước nào đang ghi {v_um:g} mm (vui lòng kiểm tra lại số này).")
    impact_graph_obj = {
        "nodes": impact_nodes,
        "edges": [],
        "seed_codes": seed_codes,
        "affected_codes": seed_codes,
        "process_groups": [],
        "packaging_groups": [],
    }

    reasoning_summary = str(ai_raw.get("reasoning_summary") or "AI tự động phân tích 3D & đồng bộ đa hình chiếu.")
    if has_blocking_conflict:
        reasoning_summary = (
            "Chưa thực hiện thay đổi lên DWG vì tổng chuỗi kích thước yêu cầu mâu thuẫn với kích thước phủ bì hiện hữu: "
            + "; ".join(conflict_warnings[:3])
        )
    elif not (edit_batch.get("text_updates") or []):
        reasoning_summary = re.sub(
            r"\s*Cập nhật\s+(?:đầy\s+đủ\s+)?các\s+giá\s+trị\s+văn\s+bản\s+BOM/Text\s+liên\s+quan\.?",
            "",
            reasoning_summary,
            flags=re.IGNORECASE,
        ).strip()
        if not reasoning_summary:
            reasoning_summary = "AI tự động phân tích hình chiếu & đồng bộ kích thước hình học CAD."
    used_target_ids = list(edit_counts_by_sheet.keys()) or [sh.get("id") for sh, _, _ in selected_groups if sh.get("id")]
    # Đảm bảo mọi sheet mới phát hiện qua propagation/nesting đều có mặt trong targets
    known_target_ids = {str(t.get("id")) for t in targets if t.get("id")}
    for usid in used_target_ids:
        if usid not in known_target_ids and usid in sheet_obj_by_id:
            sh_extra = sheet_obj_by_id[usid]
            targets.append(
                {
                    "id": usid,
                    "name": sh_extra.get("name") or usid,
                    "kind": sh_extra.get("kind") or "sheet",
                    "layout": sh_extra.get("layout") or "Model",
                    "bbox": sh_extra.get("bbox") or [],
                }
            )
            known_target_ids.add(usid)
    dimension_info_obj = {
        "old_val": first_sub.get("before_mm"),
        "new_val": first_sub.get("target_mm"),
        "nominal_before_mm": first_sub.get("before_mm"),
        "nominal_after_mm": first_sub.get("target_mm"),
        "dimension": first_sub.get("dimension") or "dimension",
        "dimension_name": first_sub.get("dimension_name") or "Kích thước",
    }
    conflict_resolutions: List[Dict[str, Any]] = []
    if chain_conflicts_list:
        seen_cf_pairs: List[Tuple[float, float, str]] = []
        for cf_item in chain_conflicts_list:
            if not isinstance(cf_item, dict):
                continue
            try:
                pv = round(float(cf_item.get("protected_value") or 0.0), 2)
                rv = round(float(cf_item.get("requested_sum") or 0.0), 2)
                ori_cf = str(cf_item.get("orientation") or "")
            except Exception:
                continue
            if pv > 0 and rv > 0 and not any(x[0] == pv and x[1] == rv for x in seen_cf_pairs):
                seen_cf_pairs.append((pv, rv, ori_cf))
        seen_cf_pairs.sort(key=lambda pair: -pair[0])
        if seen_cf_pairs:
            p_outer, r_outer, ori_main = seen_cf_pairs[0]
            ori_phrase = "chiều cao phủ bì" if ori_main == "Vertical" else ("chiều ngang phủ bì" if ori_main == "Horizontal" else "kích thước phủ bì")
            cf_sheets = list(dict.fromkeys(
                str(cf.get("sheet_name") or "").strip()
                for cf in chain_conflicts_list
                if isinstance(cf, dict) and cf.get("sheet_name")
            ))
            cf_sheet_lbl = cf_sheets[0] if cf_sheets else "cụm xung đột"
            all_req_lbl = "; ".join(f"{float(p['old']):g} → {float(p['new']):g} mm" for p in req_pairs_user)
            sync_clauses = " và ".join(f"từ {pv:g} thành {rv:g}" for pv, rv, _ in seen_cf_pairs)
            sync_label = ", ".join(f"{pv:g}→{rv:g}mm" for pv, rv, _ in seen_cf_pairs)
            base_req_clean = re.sub(r"[,\s]+$", "", str(request_text or "").strip())
            multi_req_count = len(req_pairs_user)

            # Đưa ra các phương án minh bạch để user chọn:
            # 1) Đổi đồng thời đủ các thông số yêu cầu trên cụm mục tiêu, giữ nguyên chi tiết tách rời (4, 7, vít, biến thể khác)
            # 2..N) Nếu giữ nguyên phủ bì (vd 14mm / 11.5mm), cho phép chọn giữ 1 thông số ưu tiên và co bù phần kề
            conflict_resolutions.append(
                {
                    "id": "expand_envelope",
                    "label": (
                        f"Đổi đồng thời cả {multi_req_count} thông số ({all_req_lbl}) & cập nhật {ori_phrase} ({sync_label})"
                        if multi_req_count >= 2
                        else f"Đổi thông số ({all_req_lbl}) & cập nhật {ori_phrase} ({sync_label})"
                    ),
                    "badge": "Đổi đủ thông số · Giữ chi tiết tách rời",
                    "description": (
                        f"Áp dụng đồng thời {all_req_lbl} trên {cf_sheet_lbl}, giữ nguyên các chi tiết tách rời (chốt, bạc, con vít, biến thể khác); "
                        f"đường đo {ori_phrase} cùng biên cập nhật theo tổng hình học mới ({sync_label})."
                    ),
                    "affected_details": [
                        f"✓ Đổi đồng thời: {all_req_lbl} ({cf_sheet_lbl})",
                        f"✓ Cập nhật cùng biên: {ori_phrase} ({sync_label}) · 🛡️ Giữ nguyên chi tiết tách rời",
                    ],
                    "suggested_request": f"{base_req_clean}, đồng thời cho phép tăng kích thước phủ bì và đồng bộ {ori_phrase} liên quan",
                    "recommended": True,
                }
            )
            for idx_pr, pr_cur in enumerate(sorted(req_pairs_user, key=lambda x: float(x.get("old") or 0.0))):
                o_v = float(pr_cur["old"])
                n_v = float(pr_cur["new"])
                is_thin = o_v <= 6.0 or pr_cur.get("role") == "thickness"
                kind_lbl = "độ dày" if is_thin else "kích thước"
                other_lbl = ", ".join(f"{float(op['old']):g}→{float(op['new']):g} mm" for op in req_pairs_user if op is not pr_cur)
                conflict_resolutions.append(
                    {
                        "id": "preserve_envelope" if idx_pr == 0 else f"preserve_envelope_{idx_pr + 1}",
                        "label": f"Giữ nguyên {p_outer:g} mm — chỉ đổi {kind_lbl} {o_v:g} → {n_v:g} mm",
                        "badge": f"Giữ nguyên phủ bì {p_outer:g} mm",
                        "description": (
                            f"Để không thay đổi {ori_phrase} {p_outer:g} mm trên {cf_sheet_lbl}, chỉ ưu tiên đổi {kind_lbl} {o_v:g} → {n_v:g} mm"
                            + (f" và tự co bù phần kề (thay cho {other_lbl})." if other_lbl else " và tự co bù phần kề.")
                        ),
                        "affected_details": [
                            f"✓ Chỉ đổi: {kind_lbl} {o_v:g} → {n_v:g} mm ({cf_sheet_lbl})",
                            f"🛡️ Giữ nguyên {ori_phrase} {p_outer:g} mm" + (f" (tự co bù thay cho {other_lbl})" if other_lbl else ""),
                        ],
                        "suggested_request": f"Chỉ thay đổi {kind_lbl} từ {o_v:g} thành {n_v:g}, giữ nguyên kích thước phủ bì {p_outer:g}",
                        "recommended": False,
                    }
                )

    plan_payload = {
        "summary": reasoning_summary,
        "target_part": selected_groups[0][0].get("name") or "",
        "edits": edits_preview,
        "operations": synthetic_ops,
        "sub_requests": sub_requests,
        "sub_request_details": sub_request_details,
        "changed_targets": changed_targets,
        "affected_components": affected_components,
        "request_interpretation": request_interpretation,
        "dimension_info": dimension_info_obj,
        "dependencies": [],
        "questions": [],
        "warnings": conflict_warnings,
        "resize_recipes": [],
        "curved_wall_recipes": [],
        "hole_recipes": [],
        "profile_cut_recipes": [],
        "process_assessments": [],
        "geometry_requests": [],
        "context_requests": [],
        "geometry_queries": [],
        "metadata_requests": [],
        "native_span_fits": [],
        "requires_complete_product_review": False,
        "product_analysis": product_analysis,
        "chain_conflicts": chain_conflicts_list,
        "conflict_resolutions": conflict_resolutions,
        "explanation": reasoning_summary,
    }

    result: Dict[str, Any] = {
        "id": plan_id,
        "document_id": document_id,
        "status": "proposal_only",
        "request": request_text,
        "user_request": request_text,
        "target_ids": used_target_ids or [t.get("id") for t in targets],
        "targets": targets,
        "root_target_ids": root_target_ids or used_target_ids,
        "changed_targets": changed_targets,
        "affected_components": affected_components,
        "product_analysis": product_analysis,
        "chain_conflicts": chain_conflicts_list,
        "conflict_resolutions": conflict_resolutions,
        "sub_requests": sub_requests,
        "sub_request_details": sub_request_details,
        "root_bom_refs": [],
        "scope_links": [],
        "review_only_ids": [],
        "provider": "gemini",
        "model": ai_raw.get("_model_used", "gemini-2.5-flash"),
        "planner": "autonomous_zero_shot_3d",
        "impact_graph": impact_graph_obj,
        "document_reading": {"mode": "autonomous_3d_zero_shot", "auto_regions_count": len(drawing_map.get("auto_regions", []))},
        "reading_profile": {},
        "edits": edits_preview,
        "operations": synthetic_ops,
        "interpreted_intent": {"mode": "autonomous_zero_shot_3d", "affected_sheet_count": len(changed_targets), "edit_count": len(sub_request_details), "clauses": interpreted_clauses},
        "request_review": request_review_obj,
        "size_interpretation": [],
        "clarifications": [],
        "request_interpretation": request_interpretation,
        "dimension_info": dimension_info_obj,
        "dimension_choices": [],
        "fulfillment_review": None,
        "material_input_review": [],
        "packaging_review": [],
        "forming_review": [],
        "source_hash": digest(origin_dxf),
        "plan": plan_payload,
        "autocad_edit_batch": edit_batch,
        "tagged_preview_images": [str(p) for p, _ in tagged_pairs],
        "execution_available": not has_blocking_conflict,
        "explanation": reasoning_summary,
        "message": (
            "Phát hiện xung đột chuỗi kích thước với phủ bì đang giữ nguyên — đã bảo toàn kích thước gốc, không tự ý kéo giãn sai."
            if has_blocking_conflict
            else "AI đã tự động nhận diện sản phẩm 3D, phân tách bộ phận liên đới & đồng bộ kích thước chuẩn xác."
        ),
        "edit_gate": {
            "status": "blocked" if has_blocking_conflict else "ready",
            "allowed_for_execution": not has_blocking_conflict,
            "preview_only": has_blocking_conflict,
            "blocking_reasons": conflict_warnings if has_blocking_conflict else [],
            "relationship_evidence": [],
        },
        "relationship_evidence": [],
    }
    if measured:
        edit_batch["measured_dimension_handles"] = list(measured["handles"])
        from backend.services.dwg_constraint_solver import parse_explicit_transitions as _pet

        new_by_old = {round(float(t["old"]), 4): float(t["new"]) for t in _pet(request_text or "")}
        result["measured_places"] = [dict(s, new=new_by_old.get(round(float(s["value"]), 4))) for s in measured["specs"]]
    if part_selection:
        result["part_selection"] = part_selection
    if base_revision_id:
        result["base_revision_id"] = base_revision_id
    if author_name:
        result["author_name"] = author_name
    if author_username:
        result["author_username"] = author_username
    if author_role:
        result["author_role"] = author_role
    if notes:
        result["notes"] = notes

    out_dir = folder / "change-plans"
    out_dir.mkdir(exist_ok=True)
    storage.write_json(out_dir / f"{plan_id}.json", result)
    return result


def execute_autonomous_zero_shot(
    document_id: str,
    proposal: Dict[str, Any],
    output_dir: Path,
) -> Dict[str, Any]:
    """Thực thi kế hoạch Zero-Shot trên AutoCAD 2027 (.NET 10 UniversalDeformationSolver) và xuất DXF/DWG."""
    from backend.services import catalog_service as storage
    from backend.services.autocad_console_runner import run_autocad_edit_job
    from cad.converter import DWGConverter, converter_path
    from cad.edit_engine import digest

    folder = storage.folder(document_id)
    st = storage.read_status(document_id)
    source_dwg, source_dxf = _resolve_active_dwg_and_dxf(folder, st, proposal.get("base_revision_id"))
    source_dwg = _ensure_working_dwg(folder, source_dwg, source_dxf)
    if not source_dwg or not source_dwg.is_file():
        raise ValueError("Không tìm thấy file DWG/DXF gốc để thực thi AutoCAD 2027.")
    if proposal.get("measured_places"):
        from backend.services.geometry_measure_service import materialize

        measured = materialize(folder, source_dwg, proposal["measured_places"])
        source_dwg, source_dxf = measured["dwg"], measured["dxf"]

    edit_batch = proposal.get("autocad_edit_batch") or {}
    from backend.services import database_service as database
    eff_name, _, _ = database.resolve_author(
        proposal.get("author_name") or edit_batch.get("revision_author"),
        proposal.get("author_username"),
        proposal.get("author_role"),
    )
    if eff_name and not database.is_placeholder_author(eff_name):
        edit_batch["revision_author"] = eff_name
    output_dir.mkdir(parents=True, exist_ok=True)
    export_dir = output_dir / "export"
    check_dir = output_dir / "check"
    acad_dir = output_dir / "_acad_exec"
    export_dir.mkdir(parents=True, exist_ok=True)
    check_dir.mkdir(parents=True, exist_ok=True)

    ok, edited_dwg, msg, res_data = run_autocad_edit_job(source_dwg, edit_batch, acad_dir, timeout=120)
    if not ok or not edited_dwg.is_file():
        raise ValueError(f"AutoCAD 2027 thực thi thất bại: {msg}")

    final_dwg = export_dir / "modified.dwg"
    shutil.copy2(edited_dwg, final_dwg)

    # Chuyển đổi modified.dwg sang modified.dxf để Web UI xem trước SVG & so sánh Before/After
    conv_in = acad_dir / "_dxf_in"
    conv_out = acad_dir / "_dxf_out"
    conv_in.mkdir(parents=True, exist_ok=True)
    conv_out.mkdir(parents=True, exist_ok=True)
    shutil.copy2(final_dwg, conv_in / "modified.dwg")

    conv = DWGConverter(converter_path())
    conv.convert_dwg_to_dxf(str(conv_in), str(conv_out))
    dxf_candidate = conv_out / "modified.dxf"
    if not dxf_candidate.is_file():
        cands = list(conv_out.glob("*.dxf"))
        if cands:
            dxf_candidate = cands[0]
    if not dxf_candidate.is_file():
        raise ValueError("Không chuyển được file DWG vừa sửa sang DXF để hiển thị preview.")

    final_dxf = output_dir / "modified.dxf"
    shutil.copy2(dxf_candidate, final_dxf)
    shutil.copy2(dxf_candidate, check_dir / "modified.dxf")

    from backend.services.dwg_verifier import verify_modified_dxf_against_plan

    all_sheets_list = []
    try:
        all_sheets_list = list(storage.load_fresh_sheets(document_id, source=source_dxf) or [])
    except Exception:
        all_sheets_list = []
    verification_report = verify_modified_dxf_against_plan(
        source_dxf=source_dxf,
        modified_dxf=final_dxf,
        proposal=proposal,
        all_sheets=all_sheets_list or (proposal.get("targets") or []),
    )

    # Tự động chẩn đoán & tự sửa 1 lần nếu kết quả đo DXF thực tế còn lệch mục tiêu
    if not verification_report.get("passed"):
        repaired_batch = _auto_repair_failed_batch(
            source_dxf=source_dxf,
            modified_dxf=final_dxf,
            edit_batch=edit_batch,
            failures=verification_report.get("failures") or [],
            all_sheets=all_sheets_list or (proposal.get("targets") or []),
        )
        if repaired_batch is not None:
            retry_dir = acad_dir / "_self_repair"
            ok_r, edited_dwg_r, msg_r, res_data_r = run_autocad_edit_job(source_dwg, repaired_batch, retry_dir, timeout=120)
            if ok_r and edited_dwg_r.is_file():
                conv_in_r = retry_dir / "_dxf_in"
                conv_out_r = retry_dir / "_dxf_out"
                conv_in_r.mkdir(parents=True, exist_ok=True)
                conv_out_r.mkdir(parents=True, exist_ok=True)
                shutil.copy2(edited_dwg_r, conv_in_r / "modified.dwg")
                conv.convert_dwg_to_dxf(str(conv_in_r), str(conv_out_r))
                dxf_cand_r = conv_out_r / "modified.dxf"
                if not dxf_cand_r.is_file():
                    cands_r = list(conv_out_r.glob("*.dxf"))
                    if cands_r:
                        dxf_cand_r = cands_r[0]
                if dxf_cand_r.is_file():
                    rep_proposal = dict(proposal, autocad_edit_batch=repaired_batch)
                    rep_verif = verify_modified_dxf_against_plan(
                        source_dxf=source_dxf,
                        modified_dxf=dxf_cand_r,
                        proposal=rep_proposal,
                        all_sheets=all_sheets_list or (proposal.get("targets") or []),
                    )
                    if rep_verif.get("failed_checks", 999) < verification_report.get("failed_checks", 999) or rep_verif.get("passed"):
                        shutil.copy2(edited_dwg_r, final_dwg)
                        shutil.copy2(dxf_cand_r, final_dxf)
                        shutil.copy2(dxf_cand_r, check_dir / "modified.dxf")
                        msg = msg_r
                        res_data = res_data_r
                        verification_report = rep_verif
    for miss in _check_measured_places(edit_batch, res_data, proposal.get("measured_places"), source_dxf, final_dxf):
        verification_report["passed"] = False
        verification_report["failed_checks"] = int(verification_report.get("failed_checks") or 0) + 1
        verification_report.setdefault("failures", []).append(miss)
    if not verification_report.get("passed"):
        logger.warning("Post-execution DWG verification warnings/failures (%s): %s", document_id, verification_report.get("failures"))

    # Layer 3b: Topological & Diff Self-Check (check broken contours & text overlaps across modified sheets)
    try:
        from backend.services.vlm_constraint_graph_service import run_vlm_diff_self_check

        sc_reports = []
        changed_sheets = [
            s for s in (all_sheets_list or (proposal.get("targets") or []))
            if len(s.get("bbox") or []) >= 4
        ][:4]
        for cs_sh in changed_sheets:
            sc_rep = run_vlm_diff_self_check(
                source_dxf=source_dxf,
                modified_dxf=final_dxf,
                before_png=None,
                after_png=None,
                sheet_bbox=tuple(cs_sh["bbox"][:4]),
                request_text=str(proposal.get("request") or ""),
                use_vlm=False,
            )
            sc_reports.append({"sheet_id": cs_sh.get("id"), **sc_rep})
        all_sc_defects = [df for r in sc_reports for df in (r.get("defects") or [])]
        verification_report["self_check"] = {
            "passed": len(all_sc_defects) == 0,
            "sheets_checked": len(sc_reports),
            "defects": all_sc_defects,
        }
    except Exception as sc_err:
        logger.debug("Self-check skipped (%s): %s", document_id, sc_err)

    changes = []
    for cs in (res_data or {}).get("change_summary", []):
        changes.append(
            {
                "ref": cs.get("entity_handle", ""),
                "handle": cs.get("entity_handle", ""),
                "action": "replace_geometry" if "Dimension" in str(cs.get("change_type", "")) or "Stretch" in str(cs.get("change_type", "")) else "edit",
                "type": cs.get("entity_type", ""),
                "change_type": cs.get("change_type", ""),
                "before": cs.get("before_value", ""),
                "after": cs.get("after_value", ""),
            }
        )

    return {
        "source_unchanged": True,
        "write_policy": "new_file_only",
        "source_hash": proposal.get("source_hash") or (digest(source_dxf) if source_dxf and source_dxf.is_file() else ""),
        "prepared_hash": digest(final_dxf),
        "output_hash": digest(final_dxf),
        "dwg_hash": digest(final_dwg),
        "planned_operation_count": len((proposal.get("plan") or {}).get("operations", [])),
        "autocad_modified_count": (res_data or {}).get("modified_count", 0),
        "autocad_message": msg,
        "changes": changes,
        "block_isolation": [],
        "dwg_path": str(final_dwg),
        "verification": verification_report,
    }


def _check_measured_places(edit_batch: Dict[str, Any], res_data: Optional[Dict[str, Any]], specs: Optional[List[Dict[str, Any]]] = None,
                           before: Optional[Path] = None, after: Optional[Path] = None) -> List[str]:
    """Chỗ không ghi số: kích thước tạm đã được gỡ nên đối chiếu số đo cuối cùng plugin ghi lại trước khi gỡ, rồi đo lại chính nét
    vẽ (kích thước tạm đổi số mà nét vẽ đứng yên vẫn là chưa sửa)."""
    handles = [str(h).upper() for h in edit_batch.get("measured_dimension_handles") or []]
    if not handles:
        return []
    docs: List[Any] = []
    if specs and len(specs) == len(handles) and before and after:
        import ezdxf

        docs = [ezdxf.readfile(str(before)), ezdxf.readfile(str(after))]
    end = {str(c.get("entity_handle") or "").upper(): c.get("after_value") for c in (res_data or {}).get("change_summary") or []
           if c.get("change_type") == "Measured Dimension Result"}
    out: List[str] = []
    for h in edit_batch.get("measured_dimension_handles") or []:
        want = next((float(u["new_measurement"]) for u in edit_batch.get("universal_dimension_edits") or []
                     if str(u.get("target_dim_handle") or "").upper() == str(h).upper() and u.get("new_measurement") is not None), None)
        if want is None and specs and len(specs) == len(handles):
            want = (specs[handles.index(str(h).upper())] or {}).get("new")
        if want is None:
            continue
        if docs:
            # Nét vẽ là bằng chứng chính; con số của kích thước tạm có thể không theo kịp khi đoạn đó được sửa bằng lệnh của hình gióng nhau
            from backend.services.geometry_measure_service import half_moved, measure_after

            spec_h = (specs or [])[handles.index(str(h).upper())]
            real = measure_after(docs[0], docs[1], dict(spec_h, want=want))
            if real is not None:
                if abs(real - want) > max(0.06, 0.004 * want):
                    out.append(f"Chỗ không ghi số #{h}: nét vẽ vẫn dài {real:.2f}mm, yêu cầu {want:.2f}mm")
                elif half_moved(docs[0], docs[1], spec_h):
                    out.append(f"Chỗ không ghi số #{h}: chỉ một phần nét của mép được dời, hình bị lệch")
                continue
        try:
            got = float(end[str(h).upper()])
        except (KeyError, TypeError, ValueError):
            out.append(f"Chỗ không ghi số #{h}: không đo lại được sau khi sửa")
            continue
        if abs(got - want) > 0.06:
            out.append(f"Chỗ không ghi số #{h}: đo lại được {got:.2f}mm, yêu cầu {want:.2f}mm")
    return out


def _auto_repair_failed_batch(
    source_dxf: Path,
    modified_dxf: Path,
    edit_batch: Dict[str, Any],
    failures: List[str],
    all_sheets: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Diagnose post-execution dim failures (missed scope or double-stretch) and build 1 repaired batch."""
    import copy
    import ezdxf

    if not failures or not edit_batch.get("universal_dimension_edits"):
        return None
    doc_o = ezdxf.readfile(str(source_dxf))
    doc_m = ezdxf.readfile(str(modified_dxf))
    msp_o = doc_o.modelspace()
    patched = copy.deepcopy(edit_batch)
    u_edits = list(patched.get("universal_dimension_edits") or [])
    by_h = {str(u.get("target_dim_handle") or "").upper(): u for u in u_edits if u.get("target_dim_handle")}
    changed_any = False

    def _dim_info(doc_obj: Any, dh: str) -> Tuple[Optional[float], Optional[Tuple[float, float]], Optional[Tuple[float, float]], str]:
        ent = doc_obj.entitydb.get(dh)
        if ent is None or ent.dxftype() != "DIMENSION":
            return None, None, None, ""
        try:
            rm = float(ent.get_measurement() or 0.0)
        except Exception:
            rm = None
        p1 = getattr(ent.dxf, "defpoint2", None)
        p2 = getattr(ent.dxf, "defpoint3", None)
        t1 = (float(p1.x), float(p1.y)) if p1 is not None else None
        t2 = (float(p2.x), float(p2.y)) if p2 is not None else None
        ori = ""
        if t1 and t2:
            ori = "Horizontal" if abs(t2[0] - t1[0]) >= abs(t2[1] - t1[1]) else "Vertical"
        return rm, t1, t2, ori

    to_demote: List[str] = []
    for fail in failures:
        m = re.search(r"DIM #([A-F0-9]+):\s*đo thực tế\s*([0-9.]+)mm\s*lệch mục tiêu\s*([0-9.]+)mm", str(fail), re.I)
        if not m:
            continue
        dh = m.group(1).upper()
        actual_m = float(m.group(2))
        target_m = float(m.group(3))
        old_m, p1_o, p2_o, ori = _dim_info(doc_o, dh)
        if old_m is None:
            continue
        expected_delta = target_m - old_m
        actual_delta = actual_m - old_m

        # Case 1: Double-stretch overshoot on an overlapping view dim (actual_delta ~ 2 * expected_delta)
        if abs(expected_delta) >= 0.5 and abs(actual_delta) > 1.55 * abs(expected_delta) and dh in by_h:
            # Find smaller overlapping sibling on the same view & demote it to refresh+verify
            ue_self = by_h[dh]
            ss_self = {str(x).upper() for x in (ue_self.get("scope_entity_handles") or [])}
            span_self = abs((p2_o[0] - p1_o[0]) if ori == "Horizontal" else (p2_o[1] - p1_o[1])) if (p1_o and p2_o) else 0.0
            cands_sib = []
            for oh, ue_o in by_h.items():
                if oh == dh or oh in to_demote:
                    continue
                ss_o = {str(x).upper() for x in (ue_o.get("scope_entity_handles") or [])}
                if ss_self and ss_o and len(ss_self & ss_o) >= 0.30 * min(len(ss_self), len(ss_o)):
                    om_o, op1, op2, oori = _dim_info(doc_o, oh)
                    if oori == ori and op1 and op2:
                        sp_o = abs((op2[0] - op1[0]) if oori == "Horizontal" else (op2[1] - op1[1]))
                        cands_sib.append((sp_o, oh, float(ue_o.get("new_measurement") or 0.0)))
            if cands_sib:
                cands_sib.sort()
                _, dem_h, dem_exp = cands_sib[0] if cands_sib[0][0] <= span_self else (span_self, dh, target_m)
                if dem_h not in to_demote:
                    to_demote.append(dem_h)
                    patched.setdefault("dimension_handles_to_refresh", []).append(dem_h)
                    patched.setdefault("dimension_verifications", []).append({"handle": dem_h, "expected_measurement": dem_exp})
                    changed_any = True
            continue

        # Case 2: Unmoved or severely under-moved dim -> widen scope to full sheet/view fallback + disable_island_filter
        if abs(actual_delta) <= 0.45 * max(0.5, abs(expected_delta)) and dh in by_h and p1_o and p2_o:
            ue = by_h[dh]
            owner_sh = next(
                (s for s in all_sheets if len(s.get("bbox") or []) >= 4 and s["bbox"][0] - 15 <= p1_o[0] <= s["bbox"][2] + 15 and s["bbox"][1] - 15 <= p1_o[1] <= s["bbox"][3] + 15),
                None,
            )
            if owner_sh:
                fb = _collect_dxf_dim_scope_fallback(doc_o, msp_o, owner_sh["bbox"], p1_o, p2_o)
                if fb:
                    merged_fb = list(dict.fromkeys(list(ue.get("scope_entity_handles") or []) + fb))
                    ue["scope_entity_handles"] = merged_fb
            ue["disable_island_filter"] = True
            changed_any = True

    if to_demote:
        patched["universal_dimension_edits"] = [u for u in u_edits if str(u.get("target_dim_handle") or "").upper() not in set(to_demote)]
    return patched if changed_any else None


def _coherent_chain_anchor_modes(
    rec: Dict[str, Any],
    linear_edits: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    anchor_overrides: Dict[str, Dict[str, Any]],
    foot_tol: float = 0.3,
) -> Dict[str, str]:
    """Các đoạn được sửa nằm nối tiếp nhau trên cùng một trục trong cùng hình chiếu (vd 2.5 | 9 | 2.5)
    phải giãn cùng một chiều: giữ cố định chân thấp (dưới/trái) của từng đoạn, dịch chân cao.
    Nếu để mỗi đoạn kéo đối xứng (center) hoặc neo ngược chiều nhau, đoạn sau sẽ đẩy chân chung của đoạn
    trước lùi lại (vd 9 -> 10 chỉ còn 9.5). Trả về {handle: anchor_mode} cho các đoạn thuộc chuỗi."""
    dim_to_cluster = rec.get("dim_to_cluster") or {}

    def _vid(h: str) -> str:
        return str(((dim_to_cluster.get(h) or {}).get("view") or {}).get("view_id") or "")

    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for d, _r in linear_edits:
        if d.get("is_circular") or d.get("orientation") not in ("Horizontal", "Vertical"):
            continue
        groups.setdefault((_vid(d["handle"]), d["orientation"]), []).append(d)

    out: Dict[str, str] = {}
    for (vid, ori), dims in groups.items():
        if not vid or len(dims) < 2:
            continue
        ax = 0 if ori == "Horizontal" else 1
        spans = {
            d["handle"]: (min(float(d["p1"][ax]), float(d["p2"][ax])), max(float(d["p1"][ax]), float(d["p2"][ax])))
            for d in dims
        }
        for d in dims:
            h = d["handle"]
            if h in anchor_overrides:
                continue
            s0, s1 = spans[h]
            touches = any(
                o != h and (abs(s0 - o1) <= foot_tol or abs(s1 - o0) <= foot_tol)
                for o, (o0, o1) in spans.items()
            )
            if touches:
                out[h] = "xline1" if abs(float(d["p1"][ax]) - s0) <= abs(float(d["p2"][ax]) - s0) else "xline2"
    return out


def _locked_components_beyond_chain(
    rec: Dict[str, Any],
    doc: Any,
    linear_edits: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    chain_modes: Dict[str, str],
    edited_handles: Set[str],
    tol: float = 0.05,
) -> Dict[str, float]:
    """Hình chi tiết có bộ phận khác lắp kèm (núm, chốt...): chuỗi sửa giữ chân thấp và giãn về phía cao.
    Kích thước KHÔNG được sửa đi từ dưới chuỗi vượt qua đầu cao của chuỗi tới một bộ phận khác
    (vd 20 từ đáy đế tới đỉnh cụm núm, 23 tới đỉnh núm) là kích thước định vị bộ phận đó => giữ nguyên:
    bộ phận đó đứng yên, chỉ mặt tiếp xúc với đầu chuỗi đi theo (bậc dưới cùng co lại, không chồng nét).
    Trả về {handle đoạn sửa: tọa độ đầu cao ban đầu của chuỗi} cho các chuỗi có bộ phận bị khóa như vậy."""
    dim_to_cluster = rec.get("dim_to_cluster") or {}
    insert_flags = rec.get("view_insert_flags") or {}
    scope_map = rec.get("view_scope_map") or {}

    def _vid(h: str) -> str:
        return str(((dim_to_cluster.get(str(h).upper()) or {}).get("view") or {}).get("view_id") or "")

    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for d, _r in linear_edits:
        if d["handle"] in chain_modes:
            groups.setdefault((_vid(d["handle"]), d["orientation"]), []).append(d)

    locked: Set[str] = set()
    out: Dict[str, float] = {}
    bbox_cache: Dict[str, Optional[Tuple[float, float, float, float]]] = {}

    def _bb(h: str) -> Optional[Tuple[float, float, float, float]]:
        if h not in bbox_cache:
            ent = doc.entitydb.get(h)
            bb = None
            if ent is not None and ent.dxftype() != "DIMENSION":
                try:
                    bb = _dxf_entity_bbox(ent, doc=doc)
                except Exception:
                    bb = None
            bbox_cache[h] = tuple(bb[:4]) if bb else None
        return bbox_cache[h]

    for (vid, ori), dims in groups.items():
        if not vid or not insert_flags.get(vid):
            continue
        ax = 0 if ori == "Horizontal" else 1
        chain_lo = min(min(float(d["p1"][ax]), float(d["p2"][ax])) for d in dims)
        chain_hi = max(max(float(d["p1"][ax]), float(d["p2"][ax])) for d in dims)
        # Chỉ lấy đối tượng nằm hẳn phía trên đầu chuỗi; nét nằm phẳng đúng trên mặt đầu chuỗi là mặt của chính chi tiết đang giãn
        beyond = [
            h for h in scope_map.get(vid, [])
            if _bb(h) and _bb(h)[ax] >= chain_hi - tol and _bb(h)[ax + 2] > chain_hi + tol
        ]
        for nd in rec.get("dims") or []:
            nh = str(nd.get("handle") or "").upper()
            if nh in edited_handles or nd.get("is_circular") or nd.get("orientation") != ori or _vid(nh) != vid:
                continue
            feet = sorted((nd["p1"], nd["p2"]), key=lambda pt: float(pt[ax]))
            lo_f, hi_f = feet
            if not (float(hi_f[ax]) > chain_hi + 1.5 and float(lo_f[ax]) <= chain_hi + tol and float(lo_f[ax]) >= chain_lo - 1.5):
                continue
            # Nhóm đối tượng liền nhau (nằm hẳn trên đầu chuỗi) chứa chân đo phía cao
            seeds = [
                h for h in beyond
                if _bb(h)[0] - 0.6 <= float(hi_f[0]) <= _bb(h)[2] + 0.6 and _bb(h)[1] - 0.6 <= float(hi_f[1]) <= _bb(h)[3] + 0.6
            ]
            comp = set(seeds)
            frontier = list(seeds)
            while frontier:
                cur = _bb(frontier.pop())
                for h in beyond:
                    if h in comp:
                        continue
                    o = _bb(h)
                    if o[0] <= cur[2] + tol and o[2] >= cur[0] - tol and o[1] <= cur[3] + tol and o[3] >= cur[1] - tol:
                        comp.add(h)
                        frontier.append(h)
            if comp:
                locked |= comp
                for d in dims:
                    out[d["handle"]] = chain_hi
    return out


def _aligned_projection_sibling_scope(
    rec: Dict[str, Any],
    linear_edits: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    chain_modes: Dict[str, str],
    blocked_handles: Set[str],
    tol: float = 0.15,
) -> Dict[str, List[str]]:
    """Hình chiếu cạnh của CÙNG chi tiết: một hình chiếu khác có kích thước tổng (không sửa) mà hai chân
    trùng khít đầu-cuối của chuỗi đang sửa trên cùng trục (vd 14 ở hình cạnh = 2.5 + 9 + 2.5 ở hình đứng,
    cùng cao độ). Đó là phép chiếu của cùng một chi tiết => co giãn theo, không phụ thuộc việc Vision AI
    có gộp/chặn hình chiếu đó hay không. Bỏ qua hình chiếu đang bị giữ nguyên (hình lắp)."""
    dim_to_cluster = rec.get("dim_to_cluster") or {}
    scope_map = rec.get("view_scope_map") or {}

    def _vid(h: str) -> str:
        return str(((dim_to_cluster.get(str(h).upper()) or {}).get("view") or {}).get("view_id") or "")

    edited = {str(d["handle"]).upper() for d, _ in linear_edits}
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for d, _r in linear_edits:
        if d["handle"] in chain_modes:
            groups.setdefault((_vid(d["handle"]), d["orientation"]), []).append(d)

    view_dims: Dict[str, List[str]] = {}
    for nd in rec.get("dims") or []:
        view_dims.setdefault(_vid(nd.get("handle") or ""), []).append(str(nd.get("handle") or "").upper())

    out: Dict[str, List[str]] = {}
    for (vid, ori), dims in groups.items():
        if not vid:
            continue
        ax = 0 if ori == "Horizontal" else 1
        c_lo = min(min(float(d["p1"][ax]), float(d["p2"][ax])) for d in dims)
        c_hi = max(max(float(d["p1"][ax]), float(d["p2"][ax])) for d in dims)
        extra: List[str] = []
        for nd in rec.get("dims") or []:
            nh = str(nd.get("handle") or "").upper()
            n_vid = _vid(nh)
            if nh in edited or not n_vid or n_vid == vid or nd.get("is_circular") or nd.get("orientation") != ori:
                continue
            n_lo = min(float(nd["p1"][ax]), float(nd["p2"][ax]))
            n_hi = max(float(nd["p1"][ax]), float(nd["p2"][ax]))
            if abs(n_lo - c_lo) > tol or abs(n_hi - c_hi) > tol:
                continue
            if any(h in blocked_handles for h in view_dims.get(n_vid, [])):
                continue
            extra.extend(scope_map.get(n_vid, []))
        if extra:
            for d in dims:
                out[d["handle"]] = extra
    return out


def _attached_part_handles(
    rec: Dict[str, Any],
    doc: Any,
    scope: List[str],
    dh: str,
    linear_edits: List[Tuple[Dict[str, Any], Dict[str, Any]]],
    chain_modes: Dict[str, str],
    tol: float = 0.05,
) -> Set[str]:
    """Bộ phận lắp kèm trong hình chi tiết (núm, trục núm, khối trượt, chốt...) không thuộc chuỗi đang sửa
    => đứng yên. Nét "thân chuỗi" là nét có đầu mút nằm đúng trên một cao độ chân kích thước của chuỗi
    (mặt đế, mặt dưới/trên của tai, chân móc...). Bắt đầu từ các bộ phận nằm hẳn trên đầu chuỗi và từ chân
    các kích thước không sửa nằm lọt trong đoạn sửa (vd 7, 4 trong khe 9), lan theo các nét chạm nhau nhưng
    KHÔNG đi qua nét thân chuỗi. Các nét lan tới được loại khỏi phạm vi co giãn."""
    dim_to_cluster = rec.get("dim_to_cluster") or {}

    def _vid(h: str) -> str:
        return str(((dim_to_cluster.get(str(h).upper()) or {}).get("view") or {}).get("view_id") or "")

    d_self = next((d for d, _ in linear_edits if d["handle"] == dh), None)
    if d_self is None:
        return set()
    vid, ori = _vid(dh), d_self["orientation"]
    ax = 0 if ori == "Horizontal" else 1
    chain = [d for d, _ in linear_edits if d["handle"] in chain_modes and d["orientation"] == ori and _vid(d["handle"]) == vid]
    if not chain:
        return set()
    levels = sorted({round(float(d[k][ax]), 4) for d in chain for k in ("p1", "p2")})
    chain_hi = max(levels)
    edited = {str(d["handle"]).upper() for d, _ in linear_edits}

    bbs: Dict[str, Tuple[float, float, float, float]] = {}
    for h in scope:
        hu = str(h).upper()
        ent = doc.entitydb.get(hu)
        if ent is None or ent.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "HATCH"):
            continue
        try:
            bb = _dxf_entity_bbox(ent, doc=doc)
        except Exception:
            bb = None
        if bb:
            bbs[hu] = tuple(bb[:4])

    def _on_level(bb: Tuple[float, float, float, float]) -> bool:
        return any(abs(bb[ax] - lv) <= tol or abs(bb[ax + 2] - lv) <= tol for lv in levels)

    free = {h for h, bb in bbs.items() if not _on_level(bb)}
    seeds = {h for h in free if bbs[h][ax] >= chain_hi - tol}
    # Chân các kích thước không sửa nằm lọt trong một đoạn sửa của chuỗi
    for nd in rec.get("dims") or []:
        nh = str(nd.get("handle") or "").upper()
        if nh in edited or nd.get("is_circular") or nd.get("orientation") != ori or _vid(nh) != vid:
            continue
        n_lo = min(float(nd["p1"][ax]), float(nd["p2"][ax]))
        n_hi = max(float(nd["p1"][ax]), float(nd["p2"][ax]))
        inside = any(
            n_lo >= min(float(c["p1"][ax]), float(c["p2"][ax])) + 0.15 and n_hi <= max(float(c["p1"][ax]), float(c["p2"][ax])) - 0.15
            for c in chain
        )
        if not inside:
            continue
        for ft in (nd["p1"], nd["p2"]):
            for h in free:
                bb = bbs[h]
                if bb[0] - 0.3 <= float(ft[0]) <= bb[2] + 0.3 and bb[1] - 0.3 <= float(ft[1]) <= bb[3] + 0.3:
                    seeds.add(h)
    comp = set(seeds)
    frontier = list(seeds)
    while frontier:
        cur = bbs[frontier.pop()]
        for h in free:
            if h in comp:
                continue
            o = bbs[h]
            if o[0] <= cur[2] + tol and o[2] >= cur[0] - tol and o[1] <= cur[3] + tol and o[3] >= cur[1] - tol:
                comp.add(h)
                frontier.append(h)
    # Đoạn sửa nằm hẳn bên dưới các bộ phận lắp kèm (vd bề dày đế dưới khe chứa chốt/khối trượt):
    # bộ phận trong khe tựa lên phần đó nên được nâng theo cùng (giữ nguyên kích thước của chúng).
    seg_hi = max(float(d_self["p1"][ax]), float(d_self["p2"][ax]))
    if comp and seg_hi < min(bbs[h][ax] for h in comp) - tol:
        return set()
    return comp


def _fmt_dim_num(v: float) -> str:
    rv = round(float(v), 2)
    if abs(rv - round(rv)) < 1e-3:
        return str(int(round(rv)))
    s = f"{rv:.2f}".rstrip("0").rstrip(".")
    return s


def _build_concise_revision_note(request_text: str) -> str:
    pairs = _parse_request_transitions(request_text)
    if pairs:
        segs = [f"{_fmt_dim_num(p['old'])}->{_fmt_dim_num(p['new'])}" for p in pairs[:4]]
        note = "Thay đổi KT: " + ", ".join(segs) + "mm"
        if len(note) <= 58:
            return note
    clean_req = re.sub(r"\s+", " ", (request_text or "").strip())
    return clean_req[:55] + "..." if len(clean_req) > 58 else clean_req


def _parse_request_transitions(request_text: str) -> List[Dict[str, Any]]:
    from backend.services.dwg_constraint_solver import parse_explicit_transitions

    return parse_explicit_transitions(request_text)


def _is_assembly_sheet(sh_obj: Dict[str, Any], graph_data: Optional[Dict[str, Any]] = None) -> bool:
    """Detect product/assembly/BOM overview sheets generically without relying on fixed part names."""
    sname_norm = _norm_vn(str((sh_obj or {}).get("name") or ""))
    sid = str((sh_obj or {}).get("id") or "")
    if graph_data and sid:
        for asm in (graph_data.get("assembly_structure") or {}).get("assemblies") or []:
            if asm.get("domain") == "packaging":
                continue
            if sid in (asm.get("scope_ids") or []) and len(asm.get("members") or []) >= 2:
                return True
    asm_terms = (
        "khung", "tong", "cum", "lap", "hop", "tu ", "bang tai", "may", "ke ", "gia do",
        "steel", "base", "bistro", "assembly", "subassembly", "frame", "chassis",
        "weldment", "cabinet", "housing", "enclosure", "overview", "general", "bom",
    )
    if any(k in sname_norm for k in asm_terms):
        return True
    hdr_texts = _norm_vn(" ".join(str(t) for t in ((sh_obj or {}).get("texts") or [])[:12]))
    overview_hdr_terms = (
        "ban ve khach hang", "customer drawing", "general arrangement",
        "overall assembly", "main assembly", "assembly overview", "tong the", "steel base",
    )
    return bool(hdr_texts and any(k in hdr_texts for k in overview_hdr_terms))


def _is_top_product_sheet(sh_obj: Dict[str, Any], graph_data: Optional[Dict[str, Any]] = None) -> bool:
    """Detect top-level finished product / customer overview sheets (higher hierarchy than subassemblies)."""
    sname_norm = _norm_vn(str((sh_obj or {}).get("name") or ""))
    sid = str((sh_obj or {}).get("id") or "")
    has_subasm_marker = bool(re.search(r"\b(?:cum|c)\s*\d+\b|subassembly", sname_norm))
    if graph_data and sid:
        for asm in (graph_data.get("assembly_structure") or {}).get("assemblies") or []:
            if asm.get("domain") == "packaging":
                continue
            if sid in (asm.get("scope_ids") or []) and not (asm.get("parent_ids") or []) and len(asm.get("members") or []) >= 2:
                if not asm.get("owner_code") or not has_subasm_marker:
                    return True
    top_terms = (
        "khung sat", "khung tong", "tong the", "san pham", "steel base", "bistro",
        "customer drawing", "general arrangement", "overall assembly", "main assembly",
        "assembly overview", "product overview", "complete machine", "complete frame",
    )
    if any(k in sname_norm for k in top_terms) and not has_subasm_marker:
        return True
    hdr_texts = _norm_vn(" ".join(str(t) for t in ((sh_obj or {}).get("texts") or [])[:12]))
    overview_hdr_terms = (
        "ban ve khach hang", "customer drawing", "general arrangement",
        "overall assembly", "main assembly", "assembly overview", "tong the", "steel base",
    )
    return bool(hdr_texts and any(k in hdr_texts for k in overview_hdr_terms))


def _is_title_block_or_border_insert(
    doc: Any,
    ent: Any,
    bname: str,
    bb: Optional[Tuple[float, float, float, float]] = None,
    sheet_bbox: Optional[List[float]] = None,
) -> bool:
    """Detect title blocks and sheet borders across any CAD vendor/company template."""
    bup = str(bname or "").upper()
    border_tokens = (
        "QUOCTRUONG", "AERHAEEH", "KHUNG", "TITLE", "BORDER", "FRAME",
        "TEMPLATE", "STAMP", "FORMAT", "A0", "A1", "A2", "A3", "A4",
    )
    if any(tok in bup for tok in border_tokens):
        return True
    if bb and sheet_bbox and len(sheet_bbox) >= 4:
        sh_w = max(100.0, float(sheet_bbox[2]) - float(sheet_bbox[0]))
        sh_h = max(100.0, float(sheet_bbox[3]) - float(sheet_bbox[1]))
        ew = bb[2] - bb[0]
        eh = bb[3] - bb[1]
        if ew >= sh_w * 0.62 or eh >= sh_h * 0.62:
            return True
    try:
        attribs = list(getattr(ent, "attribs", []) or [])
        if len(attribs) >= 3:
            return True
        if doc is not None and bname in doc.blocks:
            btr = doc.blocks[bname]
            attdefs = sum(1 for se in btr if se.dxftype() == "ATTDEF")
            if attdefs >= 2:
                return True
    except Exception:
        pass
    return False


def _dim_lfac(doc: Any, dim: Any) -> float:
    """DIMLFAC (tỉ lệ hình chiếu) của một kích thước: số ghi = độ dài hình × DIMLFAC."""
    try:
        v = dim.override().get("dimlfac")
        if v is not None:
            return float(v) or 1.0
    except Exception:
        pass
    try:
        st = doc.dimstyles.get(dim.dxf.get("dimstyle", "Standard"))
        return float(st.dxf.get("dimlfac", 1.0) or 1.0)
    except Exception:
        return 1.0


def _keep_inside_detail_circle(doc: Any, dim_handle: str, scope: List[str]) -> List[str]:
    """Kích thước 25 đo trong vòng tròn hình trích phóng to 10 lần: lệnh kéo chỉ được tác động lên nét nằm TRONG vòng tròn đó.
    Đường dẫn từ hình trích tới hình chính hay nối cả lưới xếp phôi vào cùng cụm, làm phôi bị kéo theo hệ số 10."""
    try:
        d = doc.entitydb.get(str(dim_handle).upper())
        if d is None or d.dxftype() != "DIMENSION" or (int(d.dxf.get("dimtype", 0)) & 7) not in (0, 1) or not scope:
            return scope
        msp = doc.modelspace()
        lfs = [round(_dim_lfac(doc, dm), 4) for dm in msp.query("DIMENSION")]
        main = max(set(lfs), key=lfs.count) if lfs else 1.0
        if abs(_dim_lfac(doc, d) - main) <= 1e-3 * main:
            return scope
        feet = [(float(p[0]), float(p[1])) for p in (d.dxf.defpoint2, d.dxf.defpoint3)]
        span = math.hypot(feet[0][0] - feet[1][0], feet[0][1] - feet[1][1])
        best = None
        for c in msp.query("CIRCLE"):
            cx, cy, r = float(c.dxf.center.x), float(c.dxf.center.y), float(c.dxf.radius)
            if r >= 0.52 * span and r <= 6.0 * max(span, 1e-6) and all(math.hypot(x - cx, y - cy) <= r * 1.02 for x, y in feet):
                if best is None or r < best[2]:
                    best = (cx, cy, r, str(c.dxf.handle).upper())
        if best is None:
            return scope
        cx, cy, r, ch = best
        cache: Dict[str, Tuple[float, float, float, float]] = {}
        kept: List[str] = []
        for h in scope:
            e = doc.entitydb.get(str(h).upper())
            if e is None or str(h).upper() == ch:
                continue
            bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache) if e.dxftype() != "DIMENSION" else None
            if bb and bb[0] >= cx - 1.05 * r and bb[2] <= cx + 1.05 * r and bb[1] >= cy - 1.05 * r and bb[3] <= cy + 1.05 * r:
                kept.append(h)
        return kept if len(kept) >= 2 else scope
    except Exception as dc_err:
        logger.warning("Detail-circle scope limit skipped: %s", dc_err)
        return scope


def _recs_by_dim(sheet_records: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {str(d.get("handle") or "").upper(): rec for rec in sheet_records for d in (rec.get("dims") or [])}


def _drop_neighbour_frame_lines(doc: Any, rec: Optional[Dict[str, Any]], scope: List[str]) -> List[str]:
    """Tờ không có khung: vùng bao có thể chạm viền giấy của tờ BÊN CẠNH. Nét dài nằm đúng mép vùng mà nối vuông góc với một
    nét chạy hẳn ra ngoài vùng là viền của tờ kia -> không kéo."""
    if not rec or not _is_frameless_sheet(rec.get("sheet")):
        return scope
    x0, y0, x1, y1 = [float(v) for v in rec["bbox"]]
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0:
        return scope
    pad = 0.01 * max(w, h)
    suspects = []
    for sh in scope:
        e = doc.entitydb.get(sh)
        if e is None or e.dxftype() != "LINE":
            continue
        a, b = e.dxf.start, e.dxf.end
        if abs(a.x - b.x) <= 0.05 and min(abs(a.x - x0), abs(a.x - x1)) <= pad:
            suspects.append((sh, 0, a, b))
        elif abs(a.y - b.y) <= 0.05 and min(abs(a.y - y0), abs(a.y - y1)) <= pad:
            suspects.append((sh, 1, a, b))
    if not suspects:
        return scope
    drop: Set[str] = set()
    for ln in doc.modelspace().query("LINE"):
        p, q = ln.dxf.start, ln.dxf.end
        for sh, ax, a, b in suspects:
            lo, hi, far, near = (x0, x1, max(p.x, q.x), min(p.x, q.x)) if ax == 0 else (y0, y1, max(p.y, q.y), min(p.y, q.y))
            size = hi - lo
            if far < hi + 0.25 * size and near > lo - 0.25 * size:
                continue
            if any(abs(u.x - v.x) <= 0.05 and abs(u.y - v.y) <= 0.05 for u in (p, q) for v in (a, b)):
                drop.add(sh)
    return [s for s in scope if s not in drop] if drop else scope


def _drop_isometric_clusters(doc: Any, dim_handle: str, scope: List[str]) -> List[str]:
    """Hình phối cảnh 3D đặt sát hình chiếu phẳng nên bản đồ hình chiếu gộp chung một vùng: kéo giãn theo phương ngang/đứng
    sẽ làm méo hình phối cảnh. Tách phạm vi thành các cụm rời nhau, bỏ cụm mà đa số nét nằm xiên và chân kích thước
    đang sửa không chạm tới."""
    dim = doc.entitydb.get(str(dim_handle).upper())
    if dim is None or len(scope) < 12:
        return scope
    feet = [p for p in (dim.dxf.get("defpoint2"), dim.dxf.get("defpoint3")) if p is not None]
    items = []
    for h in scope:
        e = doc.entitydb.get(h)
        if e is None or e.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "LEADER", "MULTILEADER", "HATCH", "INSERT"):
            continue
        bb = _dxf_entity_bbox(e, doc=doc)
        if bb:
            items.append((h, e, bb))
    if len(items) < 12:
        return scope
    span = max(max(i[2][2] for i in items) - min(i[2][0] for i in items), max(i[2][3] for i in items) - min(i[2][1] for i in items))
    pad = max(0.5, min(6.0, 0.006 * span))
    order = sorted(range(len(items)), key=lambda k: items[k][2][0])
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    active: List[int] = []
    for k in order:
        b = items[k][2]
        active = [a for a in active if items[a][2][2] + pad >= b[0]]
        for a in active:
            c = items[a][2]
            if c[1] - pad <= b[3] and b[1] - pad <= c[3]:
                parent[find(a)] = find(k)
        active.append(k)
    groups: Dict[int, List[int]] = {}
    for k in range(len(items)):
        groups.setdefault(find(k), []).append(k)
    if len(groups) < 2:
        return scope
    drop: Set[str] = set()
    for ks in groups.values():
        box = (min(items[k][2][0] for k in ks), min(items[k][2][1] for k in ks),
               max(items[k][2][2] for k in ks), max(items[k][2][3] for k in ks))
        if any(box[0] - 1.0 <= float(p.x) <= box[2] + 1.0 and box[1] - 1.0 <= float(p.y) <= box[3] + 1.0 for p in feet):
            continue
        slant = straight = 0.0
        n_slant = 0
        for k in ks:
            for a, b in _entity_segments(items[k][1]):
                dx, dy = abs(b[0] - a[0]), abs(b[1] - a[1])
                ln = math.hypot(dx, dy)
                if ln < 1e-3:
                    continue
                if min(dx, dy) > 0.12 * ln:
                    slant += ln
                    n_slant += 1
                else:
                    straight += ln
        if n_slant >= 6 and slant > 1.2 * straight:
            drop.update(items[k][0] for k in ks)
    if not drop or len(drop) >= len(items):
        return scope
    logger.info("Left %d isometric-view entities out of flat edit %s", len(drop), dim_handle)
    return [h for h in scope if h not in drop]


def _drop_other_scale_clusters(doc: Any, dim_handle: str, scope: List[str]) -> List[str]:
    """Một khung tờ có thể chứa nhiều hình chiếu khác tỉ lệ (1:10, 1:5, 2.5:1): vết cắt kéo giãn hình của kích thước đang
    sửa chạy xuyên sang hình khác tỉ lệ sẽ làm hình đó sai (vd +30 mm ở 1:5 thành +60 mm ở 1:10). Gom hình trong phạm vi
    thành các cụm liền nhau, lấy tỉ lệ cụm từ các kích thước bám vào nó, bỏ các cụm có tỉ lệ khác kích thước đang sửa.
    Bản vẽ một tỉ lệ (mọi kích thước cùng DIMLFAC) không bị đụng tới."""
    try:
        target = doc.entitydb.get(str(dim_handle).upper())
        if target is None or target.dxftype() != "DIMENSION" or len(scope) < 4:
            return scope
        msp = doc.modelspace()
        dims = [dm for dm in msp.query("DIMENSION")]
        lf_t = _dim_lfac(doc, target)
        lfs = {round(_dim_lfac(doc, dm), 3) for dm in dims}
        if len(lfs) < 2:
            return scope
        boxes: Dict[str, Tuple[float, float, float, float]] = {}
        cache: Dict[str, Tuple[float, float, float, float]] = {}
        for h in scope:
            e = doc.entitydb.get(h)
            if e is None or e.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "LEADER", "MULTILEADER", "HATCH"):
                continue
            bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
            if bb:
                boxes[h] = bb
        if len(boxes) < 4:
            return scope
        xs0 = min(b[0] for b in boxes.values()); ys0 = min(b[1] for b in boxes.values())
        xs1 = max(b[2] for b in boxes.values()); ys1 = max(b[3] for b in boxes.values())
        area_all = max(1e-9, (xs1 - xs0) * (ys1 - ys0))
        # khung viền / nét bao trùm nhiều hình chiếu không được nối các cụm với nhau
        frame_like = {h for h, b in boxes.items() if (b[2] - b[0]) * (b[3] - b[1]) > 0.25 * area_all}
        # Vòng tròn khoanh hình trích (chi tiết phóng to 5:1, 8:1) và đường dẫn từ hình chính tới nó: không được nối hình
        # trích với hình chính thành một cụm. Vòng tròn chứa trọn >= 3 nét khác là biên hình trích.
        circles: List[Tuple[str, float, float, float]] = []
        for h, b in boxes.items():
            e_c = doc.entitydb.get(h)
            if e_c is not None and e_c.dxftype() == "CIRCLE":
                cx_c, cy_c, r_c = float(e_c.dxf.center.x), float(e_c.dxf.center.y), float(e_c.dxf.radius)
                n_in = sum(1 for h2, b2 in boxes.items() if h2 != h and
                           all(math.hypot(px - cx_c, py - cy_c) < r_c for px, py in
                               ((b2[0], b2[1]), (b2[2], b2[1]), (b2[0], b2[3]), (b2[2], b2[3]))))
                if n_in >= 3:
                    circles.append((h, cx_c, cy_c, r_c))
                    frame_like.add(h)

        def _region(b: Tuple[float, float, float, float]) -> str:
            best_r = None
            for h_c, cx_c, cy_c, r_c in circles:
                if all(math.hypot(px - cx_c, py - cy_c) < r_c for px, py in
                       ((b[0], b[1]), (b[2], b[1]), (b[0], b[3]), (b[2], b[3]))):
                    if best_r is None or r_c < best_r[0]:
                        best_r = (r_c, h_c)
            return best_r[1] if best_r else ""

        region = {h: _region(b) for h, b in boxes.items()}
        pad = 0.004 * max(xs1 - xs0, ys1 - ys0)
        hs = [h for h in boxes if h not in frame_like]
        parent = {h: h for h in hs}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        cell = max(pad * 20.0, 1e-6)
        grid: Dict[Tuple[int, int], List[str]] = defaultdict(list)
        for h in hs:
            b = boxes[h]
            for gx in range(int((b[0] - pad) // cell), int((b[2] + pad) // cell) + 1):
                for gy in range(int((b[1] - pad) // cell), int((b[3] + pad) // cell) + 1):
                    grid[(gx, gy)].append(h)
        for members in grid.values():
            for i in range(len(members)):
                bi = boxes[members[i]]
                for j in range(i + 1, len(members)):
                    bj = boxes[members[j]]
                    if region[members[i]] != region[members[j]]:
                        continue
                    if bi[0] - pad <= bj[2] and bj[0] - pad <= bi[2] and bi[1] - pad <= bj[3] and bj[1] - pad <= bi[3]:
                        ra, rb = find(members[i]), find(members[j])
                        if ra != rb:
                            parent[rb] = ra
        comp_box: Dict[str, List[float]] = {}
        for h in hs:
            r = find(h)
            b = boxes[h]
            cb = comp_box.setdefault(r, [b[0], b[1], b[2], b[3]])
            cb[0], cb[1], cb[2], cb[3] = min(cb[0], b[0]), min(cb[1], b[1]), max(cb[2], b[2]), max(cb[3], b[3])

        def comp_of(pt: Tuple[float, float]) -> Optional[str]:
            best = None
            for r, cb in comp_box.items():
                if cb[0] - 3 * pad <= pt[0] <= cb[2] + 3 * pad and cb[1] - 3 * pad <= pt[1] <= cb[3] + 3 * pad:
                    area = (cb[2] - cb[0]) * (cb[3] - cb[1])
                    if best is None or area < best[0]:
                        best = (area, r)
            return best[1] if best else None

        comp_lf: Dict[str, List[float]] = defaultdict(list)
        target_comps = set()
        for dm in dims:
            try:
                pts = [(float(dm.dxf.defpoint2[0]), float(dm.dxf.defpoint2[1])),
                       (float(dm.dxf.defpoint3[0]), float(dm.dxf.defpoint3[1]))]
            except Exception:
                continue
            lf = _dim_lfac(doc, dm)
            for pt in pts:
                c = comp_of(pt)
                if c is not None:
                    comp_lf[c].append(lf)
                    if dm is target:
                        target_comps.add(c)
        drop = set()
        for r, lst in comp_lf.items():
            if r in target_comps:
                continue
            lst = sorted(lst)
            med = lst[len(lst) // 2]
            if abs(med - lf_t) > 0.01 * max(abs(lf_t), 1e-9):
                drop.add(r)
        if not drop:
            return scope
        kept = [h for h in scope if not (h in parent and find(h) in drop)]
        logger.info("Scale-cluster scope restriction %s: %d -> %d entities (dropped %d other-scale views)",
                    dim_handle, len(scope), len(kept), len(drop))
        return kept
    except Exception as err:
        logger.debug("Scale-cluster scope restriction skipped: %s", err)
        return scope


def _dxf_entity_bbox(
    ent: Any,
    doc: Any = None,
    _blk_local_cache: Optional[Dict[str, Tuple[float, float, float, float]]] = None,
    _depth: int = 0,
) -> Optional[Tuple[float, float, float, float]]:
    import math
    tp = ent.dxftype()
    try:
        if tp == "LINE":
            s, e = ent.dxf.start, ent.dxf.end
            return (min(s.x, e.x), min(s.y, e.y), max(s.x, e.x), max(s.y, e.y))
        if tp == "CIRCLE":
            c, r = ent.dxf.center, float(ent.dxf.radius)
            extr = getattr(ent.dxf, "extrusion", None)
            if extr is not None and (abs(float(extr.x)) > 1e-4 or abs(float(extr.y)) > 1e-4 or float(extr.z) < 0.0):
                try:
                    c = ent.ocs().to_wcs(c)
                except Exception:
                    pass
            return (c.x - r, c.y - r, c.x + r, c.y + r)
        if tp == "ARC":
            c, r = ent.dxf.center, float(ent.dxf.radius)
            sa = float(getattr(ent.dxf, "start_angle", 0.0) or 0.0) % 360.0
            ea = float(getattr(ent.dxf, "end_angle", 360.0) or 360.0) % 360.0
            sweep = (ea - sa) % 360.0
            angles = [sa, ea]
            for card in (0.0, 90.0, 180.0, 270.0):
                if ((card - sa) % 360.0) <= sweep + 1e-6:
                    angles.append(card)
            extr = getattr(ent.dxf, "extrusion", None)
            use_ocs = extr is not None and (abs(float(extr.x)) > 1e-4 or abs(float(extr.y)) > 1e-4 or float(extr.z) < 0.0)
            if use_ocs:
                try:
                    ocs = ent.ocs()
                    from ezdxf.math import Vec3
                    pts_arc = [ocs.to_wcs(Vec3(c.x + r * math.cos(math.radians(a)), c.y + r * math.sin(math.radians(a)), c.z)) for a in angles]
                    return (
                        min(float(p.x) for p in pts_arc),
                        min(float(p.y) for p in pts_arc),
                        max(float(p.x) for p in pts_arc),
                        max(float(p.y) for p in pts_arc),
                    )
                except Exception:
                    pass
            pts_arc = [(c.x + r * math.cos(math.radians(a)), c.y + r * math.sin(math.radians(a))) for a in angles]
            return (
                min(p[0] for p in pts_arc),
                min(p[1] for p in pts_arc),
                max(p[0] for p in pts_arc),
                max(p[1] for p in pts_arc),
            )
        if tp == "SPLINE":
            cpts = list(getattr(ent, "control_points", []) or [])
            if not cpts:
                cpts = list(getattr(ent, "fit_points", []) or [])
            if not cpts:
                return None
            xs = [float(p[0]) for p in cpts]
            ys = [float(p[1]) for p in cpts]
            return (min(xs), min(ys), max(xs), max(ys))
        if tp in ("LWPOLYLINE", "POLYLINE"):
            pts = list(ent.get_points("xy")) if tp == "LWPOLYLINE" else [(v.dxf.location.x, v.dxf.location.y) for v in ent.vertices]
            if not pts:
                return None
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            return (min(xs), min(ys), max(xs), max(ys))
        if tp == "INSERT":
            ip = getattr(ent.dxf, "insert", None)
            if ip is None:
                return None
            bname = str(getattr(ent.dxf, "name", "") or "")
            if doc is not None and _depth < 3 and bname and bname in doc.blocks:
                lbb = _blk_local_cache.get(bname) if _blk_local_cache is not None else None
                if lbb is None:
                    btr = doc.blocks[bname]
                    l_boxes = []
                    for se in btr:
                        if se.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "HATCH", "SOLID"):
                            continue
                        sb = _dxf_entity_bbox(se, doc=doc if se.dxftype() == "INSERT" else None, _blk_local_cache=_blk_local_cache, _depth=_depth + 1)
                        if sb:
                            l_boxes.append(sb)
                    if l_boxes:
                        lbb = (
                            min(b[0] for b in l_boxes),
                            min(b[1] for b in l_boxes),
                            max(b[2] for b in l_boxes),
                            max(b[3] for b in l_boxes),
                        )
                    elif _blk_local_cache is not None:
                        _blk_local_cache[bname] = (0.0, 0.0, 0.0, 0.0)
                    if _blk_local_cache is not None and lbb is not None:
                        _blk_local_cache[bname] = lbb
                if lbb and lbb != (0.0, 0.0, 0.0, 0.0):
                    sx = float(getattr(ent.dxf, "xscale", 1.0) or 1.0)
                    sy = float(getattr(ent.dxf, "yscale", 1.0) or 1.0)
                    rot = math.radians(float(getattr(ent.dxf, "rotation", 0.0) or 0.0))
                    cr, sr = math.cos(rot), math.sin(rot)
                    corners = [
                        (lbb[0] * sx, lbb[1] * sy),
                        (lbb[2] * sx, lbb[1] * sy),
                        (lbb[2] * sx, lbb[3] * sy),
                        (lbb[0] * sx, lbb[3] * sy),
                    ]
                    wpts = [(ip.x + lx * cr - ly * sr, ip.y + lx * sr + ly * cr) for lx, ly in corners]
                    return (min(p[0] for p in wpts), min(p[1] for p in wpts), max(p[0] for p in wpts), max(p[1] for p in wpts))
            return (ip.x - 15.0, ip.y - 15.0, ip.x + 15.0, ip.y + 15.0)
        if tp == "LEADER":
            pts_l = [(float(v[0]), float(v[1])) for v in getattr(ent, "vertices", []) or ()]
            if pts_l:
                return (min(p[0] for p in pts_l), min(p[1] for p in pts_l), max(p[0] for p in pts_l), max(p[1] for p in pts_l))
        if tp == "TOLERANCE":
            ip_tol = getattr(ent.dxf, "insert", None)
            if ip_tol is not None:
                return (float(ip_tol.x) - 10.0, float(ip_tol.y) - 6.0, float(ip_tol.x) + 10.0, float(ip_tol.y) + 6.0)
        if tp == "ELLIPSE":
            c = ent.dxf.center
            ma = ent.dxf.major_axis
            r = max(abs(ma.x), abs(ma.y), 5.0)
            return (c.x - r, c.y - r, c.x + r, c.y + r)
    except Exception:
        return None
    return None


def _is_frameless_sheet(sheet: Optional[Dict[str, Any]]) -> bool:
    """'Tờ' chỉ là vùng bao tự chia quanh hình (bản vẽ không có khung tên trong Model): mép vùng chính là cạnh ngoài của
    chi tiết, không phải viền giấy, nên không được lọc bỏ nét sát mép hay dải đáy như khung tên."""
    if not sheet:
        return False
    return (str(sheet.get("read_status") or "") in ("auto_partitioned", "layout_extent")
            or str(sheet.get("id") or "") == "MODEL_SHEET_1")


def _sheet_title_cutoff_y(rec: Dict[str, Any], msp: Any = None) -> float:
    """Compute real bottom title-block cutoff Y without truncating ModelSpace views when title block lives inside BorderBlock."""
    if _is_frameless_sheet(rec.get("sheet")):
        return rec["bbox"][1] - 1000.0
    cached = rec.get("_title_cutoff_y")
    if cached is not None:
        return cached
    sbb = rec["bbox"]
    sw_s = max(100.0, sbb[2] - sbb[0])
    sh_s = max(100.0, sbb[3] - sbb[1])
    wall_pad = min(22.0, min(sw_s, sh_s) * 0.025)
    has_ms_title = False
    max_div_y = sbb[1] + wall_pad
    for tx in rec.get("texts") or []:
        if float(tx.get("y", 1e18)) <= sbb[1] + sh_s * 0.21:
            tn = _norm_vn(str(tx.get("plain") or ""))
            if any(k in tn for k in ("ten san pham", "yckt", "nguoi lap", "kiem tra", "duyet", "ty le", "ti le", "quoc truong")):
                has_ms_title = True
                break
    if msp is not None:
        for ent_t in msp:
            if ent_t.dxftype() != "LINE":
                continue
            s_t, e_t = ent_t.dxf.start, ent_t.dxf.end
            if abs(float(s_t.y) - float(e_t.y)) > 1.5:
                continue
            x0_t, x1_t = min(float(s_t.x), float(e_t.x)), max(float(s_t.x), float(e_t.x))
            if x0_t >= sbb[0] - 10.0 and x1_t <= sbb[2] + 10.0 and (x1_t - x0_t) >= sw_s * 0.22:
                if sbb[1] + wall_pad < float(s_t.y) <= sbb[1] + sh_s * 0.21:
                    has_ms_title = True
                    max_div_y = max(max_div_y, float(s_t.y))
    if not has_ms_title:
        val = sbb[1] + wall_pad
    else:
        val = max(sbb[1] + sh_s * 0.145, max_div_y) if max_div_y > sbb[1] + wall_pad else (sbb[1] + sh_s * 0.165)
        dim_ys = [
            min(float(d["p1"][1]), float(d["p2"][1]))
            for d in (rec.get("dims") or [])
            if min(float(d["p1"][1]), float(d["p2"][1])) > sbb[1] + wall_pad
        ]
        if dim_ys:
            val = min(val, min(dim_ys) - 4.0)
    rec["_title_cutoff_y"] = val
    return val


def _is_enclosure_subframe(ent: Any, bb: Tuple[float, float, float, float], sh_w: float, sh_h: float) -> bool:
    """Detect outer borders and closed rectangular inner subframes (e.g., 1790x1350 frame wrapping 3 views) that must not be stretched."""
    ew = bb[2] - bb[0]
    eh = bb[3] - bb[1]
    if ew >= sh_w * 0.88 or eh >= sh_h * 0.88:
        return True
    if ent is None or ent.dxftype() != "LWPOLYLINE":
        return False
    if ew >= sh_w * 0.42 and eh >= sh_h * 0.42:
        try:
            pts = list(ent.get_points("xy"))
        except Exception:
            return False
        if 4 <= len(pts) <= 6:
            xs_u = {round(float(p[0]), 1) for p in pts}
            ys_u = {round(float(p[1]), 1) for p in pts}
            if len(xs_u) <= 2 and len(ys_u) <= 2:
                return True
    return False


def _collect_dxf_dim_scope_fallback(
    doc: Any,
    msp: Any,
    sheet_bbox: List[float],
    target_pt1: Tuple[float, float],
    target_pt2: Tuple[float, float],
    frameless: bool = False,
) -> List[str]:
    """Gom các đối tượng hình học cục bộ quanh đường Dim trên các tờ không có view trong drawing_map (vd tờ tổ phôi laser 1000x2000)."""
    min_sx, min_sy, max_sx, max_sy = sheet_bbox[:4]
    sh_w = max_sx - min_sx
    sh_h = max_sy - min_sy
    blk_cache: Dict[str, Tuple[float, float, float, float]] = {}

    items: List[Tuple[str, Tuple[float, float, float, float], Any]] = []
    for ent in msp:
        tp = ent.dxftype()
        if tp in ("DIMENSION", "TEXT", "MTEXT", "ACAD_TABLE", "HATCH", "SOLID"):
            continue
        bb = _dxf_entity_bbox(ent, doc=doc, _blk_local_cache=blk_cache)
        if not bb:
            continue
        cx, cy = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
        if not (min_sx - 10 <= cx <= max_sx + 10 and min_sy - 10 <= cy <= max_sy + 10):
            continue
        ew, eh = bb[2] - bb[0], bb[3] - bb[1]
        # Bỏ khung bản vẽ, khung bao nội bộ nhiều hình chiếu & khung phôi tôn lớn (1000x2000, 1500x3000, 1220x2440...)
        if not frameless and _is_enclosure_subframe(ent, bb, sh_w, sh_h):
            continue
        _is_std_plate = any(
            (abs(ew - a) < 25.0 and abs(eh - b) < 25.0) or (abs(ew - b) < 25.0 and abs(eh - a) < 25.0)
            for a, b in ((1000.0, 1200.0), (1000.0, 2000.0), (1200.0, 2400.0), (1220.0, 2440.0), (1250.0, 2500.0), (1500.0, 3000.0))
        )
        if _is_std_plate:
            continue
        items.append((str(ent.dxf.handle).upper(), bb, ent))

    if not items:
        return []

    n = len(items)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    pad = 8.0
    for i in range(n):
        bi = items[i][1]
        for j in range(i + 1, n):
            bj = items[j][1]
            if not (bi[2] + pad < bj[0] or bj[2] + pad < bi[0] or bi[3] + pad < bj[1] or bj[3] + pad < bi[1]):
                union(i, j)

    p1x, p1y = target_pt1
    p2x, p2y = target_pt2
    dim_axis_aligned = abs(p2x - p1x) <= 12.0 or abs(p2y - p1y) <= 12.0
    d_min_x, d_max_x = min(p1x, p2x) - 10.0, max(p1x, p2x) + 10.0
    d_min_y, d_max_y = min(p1y, p2y) - 10.0, max(p1y, p2y) + 10.0

    hit_roots = set()
    for i, (_, bb, ent_i) in enumerate(items):
        # Bỏ qua nét nghiêng 3D isometric dài tách rời khỏi đường gióng 2D
        if dim_axis_aligned and ent_i.dxftype() == "LINE":
            ldx = abs(float(ent_i.dxf.end.x) - float(ent_i.dxf.start.x))
            ldy = abs(float(ent_i.dxf.end.y) - float(ent_i.dxf.start.y))
            if ldx > 25.0 and ldy > 18.0 and 0.28 <= (ldy / ldx) <= 3.5:
                if not (bb[0] - 12 <= max(p1x, p2x) and bb[2] + 12 >= min(p1x, p2x) and bb[1] - 12 <= max(p1y, p2y) and bb[3] + 12 >= min(p1y, p2y)):
                    continue
        if (bb[0] - 14 <= p1x <= bb[2] + 14 and bb[1] - 14 <= p1y <= bb[3] + 14) or (
            bb[0] - 14 <= p2x <= bb[2] + 14 and bb[1] - 14 <= p2y <= bb[3] + 14
        ):
            hit_roots.add(find(i))
        elif not (bb[2] < d_min_x or bb[0] > d_max_x or bb[3] < d_min_y or bb[1] > d_max_y):
            hit_roots.add(find(i))

    if not hit_roots:
        # Fallback cho kích thước có chân đường gióng đặt cách cạnh chi tiết (DIMEXO / offset 15..140mm)
        is_horiz_fb = abs(p2y - p1y) <= 12.0 and abs(p2x - p1x) > 12.0
        is_vert_fb = abs(p2x - p1x) <= 12.0 and abs(p2y - p1y) > 12.0
        ext_pad = min(140.0, max(sh_w, sh_h) * 0.18)
        best_ext_dist = 1e18
        best_ext_root = None
        for i, (_, bb, _) in enumerate(items):
            if is_horiz_fb:
                if bb[2] < d_min_x or bb[0] > d_max_x:
                    continue
                if p1y >= bb[1] and p1y <= bb[3]:
                    dist_ext = 0.0
                else:
                    dist_ext = min(abs(p1y - bb[3]), abs(bb[1] - p1y))
            elif is_vert_fb:
                if bb[3] < d_min_y or bb[1] > d_max_y:
                    continue
                if p1x >= bb[0] and p1x <= bb[2]:
                    dist_ext = 0.0
                else:
                    dist_ext = min(abs(p1x - bb[2]), abs(bb[0] - p1x))
            else:
                cx_b, cy_b = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
                dist_ext = min(abs(cx_b - p1x) + abs(cy_b - p1y), abs(cx_b - p2x) + abs(cy_b - p2y))
            if dist_ext <= ext_pad:
                hit_roots.add(find(i))
            elif dist_ext < best_ext_dist:
                best_ext_dist = dist_ext
                best_ext_root = find(i)
        if not hit_roots and best_ext_root is not None and best_ext_dist <= max(sh_w, sh_h) * 0.35:
            hit_roots.add(best_ext_root)
    if not hit_roots:
        return []
    return [items[i][0] for i in range(n) if find(i) in hit_roots]


_ROLE_FEATURE_WORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("thickness", ("do day", "chieu day", "be day")),
    ("diameter", ("duong kinh",)),
    ("height", ("chieu cao", "cao")),
    ("width", ("chieu rong", "be rong", "rong")),
    ("length", ("chieu dai", "dai")),
)


def _infer_bare_transition_roles(base_transitions: List[Dict[str, Any]], document_id: str) -> None:
    """Gán vai trò cho cặp số trần (role 'dimension') theo nhãn các kích thước cùng giá trị trong bản đọc hiểu.

    Không có vai trò, 724→730 bị coi là nhịp ngang: suy ra "nửa nhịp" 362 rồi khớp nhầm kích thước 361.43
    ở hình chiếu bằng và kéo theo cả bề sâu của chi tiết khác. Chỉ gán khi đa số nhãn cùng chỉ một vai trò."""
    if not any(t.get("role") == "dimension" for t in base_transitions):
        return
    try:
        from backend.services.drawing_understanding_service import ready_understanding
        und = ready_understanding(document_id) or {}
    except Exception:
        return
    dims = [d for d in (und.get("dimensions") or []) if isinstance(d, dict)]
    if not dims:
        return
    for t in base_transitions:
        if t.get("role") != "dimension":
            continue
        votes: Dict[str, int] = {}
        hits = 0
        for d in dims:
            try:
                if abs(float(d.get("value")) - float(t["old"])) > 0.05:
                    continue
            except Exception:
                continue
            hits += 1
            feat = " " + _norm_vn(str(d.get("feature") or "")) + " "
            for role, words in _ROLE_FEATURE_WORDS:
                if any(f" {w} " in feat for w in words):
                    votes[role] = votes.get(role, 0) + 1
                    break
        if not votes:
            continue
        best_role, best_n = max(votes.items(), key=lambda kv: kv[1])
        if best_n * 2 > hits:
            t["role"] = best_role


def _propagate_edits_across_all_dwg_sheets(
    source_dxf: Path,
    drawing_map: Dict[str, Any],
    all_sheets: Dict[str, Dict[str, Any]],
    targets: List[Dict[str, Any]],
    root_target_ids: Optional[List[str]],
    request_text: str,
    edit_batch: Dict[str, Any],
    dim_lookup: Dict[str, Any],
    dim_handle_to_sheet: Dict[str, Dict[str, Any]],
    document_id: Optional[str] = None,
    dep_info: Optional[Dict[str, Any]] = None,
    ai_raw: Optional[Dict[str, Any]] = None,
    tagged_lookup: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Tự động suy luận quy luật lắp ghép / cộng chuỗi và đồng bộ các tờ bản vẽ, bảng kê & text trong file DWG."""
    import ezdxf
    from backend.services.dwg_constraint_solver import (
        classify_modification_scope,
        compute_safe_spec_token_replacements,
        derive_coupled_dimension_rules,
        infer_uniform_pitch_families,
        plan_chain_and_pitch_for_linear_dim,
        resolve_request_transitions,
        parse_explicit_transitions,
    )

    sheet_list: List[Dict[str, Any]] = []
    seen_sids = set()
    for s in list(all_sheets.values()) + list(targets or []):
        sid = str(s.get("id") or "")
        layout_s = str(s.get("layout") or "Model").strip().lower()
        if layout_s != "model" or sid.startswith("layout_"):
            continue
        if sid and sid not in seen_sids and len(s.get("bbox") or []) >= 4:
            seen_sids.add(sid)
            sheet_list.append(s)
    if not sheet_list:
        synth_t = _synthesize_whole_drawing_target(source_dxf, drawing_map)
        if synth_t:
            sheet_list.append(synth_t)
    if not sheet_list:
        return edit_batch, {}, {}, {}

    # Phân loại phạm vi sửa: theo bộ phận cụ thể (part_scoped) hoặc lan truyền toàn cụm sản phẩm (global_assembly)
    graph_data: Optional[Dict[str, Any]] = None
    if document_id:
        try:
            from backend.services.part_graph_service import document_graph
            graph_data = document_graph(document_id)
        except Exception:
            graph_data = None
    scope_info = classify_modification_scope(
        sheet_list=sheet_list,
        graph_data=graph_data,
        request_text=request_text,
        root_target_ids=root_target_ids,
        seed_sheet_ids=(dep_info or {}).get("seed_sheet_ids"),
        related_sheet_ids=(dep_info or {}).get("related_sheet_ids"),
    )
    is_part_scoped = scope_info["mode"] == "part_scoped"
    explicit_single_focus = is_part_scoped
    allowed_sids = set(scope_info["allowed_sheet_ids"])
    active_sheets = [s for s in sheet_list if str(s.get("id")) in allowed_sids] if is_part_scoped else sheet_list
    if not active_sheets:
        active_sheets = sheet_list

    doc = ezdxf.readfile(str(source_dxf.resolve()))
    msp = doc.modelspace()
    # AI đã quan sát trước bản vẽ: nếu yêu cầu nêu tên chi tiết / đặc trưng (vd "đổi 2.5 thành 4 ở tấm đế"), chỉ sửa
    # đúng các kích thước của đặc trưng đó (trên mọi hình chiếu), không sửa kích thước cùng giá trị của chi tiết khác.
    understanding_focus: Dict[float, Set[str]] = {}
    try:
        from backend.services.drawing_understanding_service import focus_for_request

        cur_vals: Dict[str, float] = {}
        for _de in msp.query("DIMENSION"):
            _sv = _shown_measurement(doc, _de)
            _ov = _pure_numeric_override(str(_de.dxf.get("text") or "")) if (_de.dimtype & 7) in (0, 1) else None
            if _ov is not None and _sv is not None and _sv >= 0.1:
                _sv = _ov  # số người vẽ gõ tay (nét 3, ghi "1.5"): người dùng nói theo số ghi
            if _sv is not None:
                cur_vals[str(_de.dxf.handle).upper()] = _sv
        understanding_focus = focus_for_request(document_id, request_text, cur_vals) if document_id else {}
        if understanding_focus:
            logger.info("Understanding focus (%s): %s", document_id, {k: sorted(v) for k, v in understanding_focus.items()})
    except Exception as _uf_err:
        logger.debug("Understanding focus skipped: %s", _uf_err)
    # Chỗ không ghi số: AI đã nhìn hình và chọn đúng các chỗ đo được -> đó chính là phạm vi cần sửa
    measured_focus = edit_batch.pop("_measured_focus", None) or {}
    measured_specs = edit_batch.pop("_measured_specs", None) or {}
    for _mv, _mhs in measured_focus.items():
        understanding_focus[_mv] = set(_mhs)

    def _outside_focus(handle: Any, measurement: Any, new_value: Any = None, delta: Any = None) -> bool:
        """Kích thước KHÔNG thuộc đặc trưng người dùng nêu tên nhưng trùng số cũ (kể cả số ghi làm tròn, vd 20.2 ghi '20').
        new_value/delta: chỉ coi là "trùng" khi lệnh sửa cũng đổi đúng một lượng như yêu cầu (không chặn kích thước kéo theo)."""
        try:
            mv = float(measurement)
        except Exception:
            return False
        h_u = str(handle or "").upper()
        for old_v, hs in understanding_focus.items():
            if h_u in hs:
                continue
            if abs(mv - old_v) <= 0.05:
                return True
            tol = 0.8 if old_v >= 80.0 else 0.3
            if abs(mv - old_v) <= tol:
                if new_value is None or delta is None:
                    return True
                try:
                    if abs((float(new_value) - mv) - float(delta)) <= 0.35 or abs(float(new_value) - (old_v + float(delta))) <= 0.05:
                        return True
                except Exception:
                    return True
        return False

    # Quét bổ sung các tờ bản vẽ nằm cùng hàng active nhưng bị thiếu trong sheets-v3.json (chỉ ở chế độ toàn cụm)
    if not is_part_scoped and not explicit_single_focus and sheet_list:
        active_min_y = min(float(s["bbox"][1]) for s in sheet_list)
        active_max_y = max(float(s["bbox"][3]) for s in sheet_list)
        cand_frames: List[Tuple[float, float, float, float, float, str]] = []
        for pl in msp.query("LWPOLYLINE"):
            try:
                pts = list(pl.get_points("xy"))
            except Exception:
                continue
            if len(pts) < 4:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            fx0, fy0, fx1, fy1 = min(xs), min(ys), max(xs), max(ys)
            fw, fh = fx1 - fx0, fy1 - fy0
            if not (380.0 <= fw <= 5000.0 and 280.0 <= fh <= 4000.0):
                continue
            if fy1 < active_min_y - 350.0 or fy0 > active_max_y + 350.0:
                continue
            covered = False
            for s in sheet_list:
                sb = s["bbox"]
                ix = max(0.0, min(fx1, float(sb[2])) - max(fx0, float(sb[0])))
                iy = max(0.0, min(fy1, float(sb[3])) - max(fy0, float(sb[1])))
                if (ix * iy) > 0.25 * min(fw * fh, (float(sb[2]) - float(sb[0])) * (float(sb[3]) - float(sb[1]))):
                    covered = True
                    break
            if not covered:
                cand_frames.append((fw * fh, fx0, fy0, fx1, fy1, str(pl.dxf.handle).upper()))
        cand_frames.sort(key=lambda x: -x[0])
        added_boxes: List[Tuple[float, float, float, float]] = []
        for area, fx0, fy0, fx1, fy1, fh in cand_frames:
            dup = False
            for ax0, ay0, ax1, ay1 in added_boxes:
                ix = max(0.0, min(fx1, ax1) - max(fx0, ax0))
                iy = max(0.0, min(fy1, ay1) - max(fy0, ay0))
                if (ix * iy) > 0.25 * area:
                    dup = True
                    break
            if dup:
                continue
            added_boxes.append((fx0, fy0, fx1, fy1))
            # Skip unframed drafting legend / standard reference boxes (e.g. TC KÉO KÍCH THƯỚC / Dim20 legends)
            try:
                from cad.sheets import _is_drafting_legend
                legend_texts = []
                for t_ent in msp.query("TEXT MTEXT"):
                    ip_l = getattr(t_ent.dxf, "insert", None)
                    if ip_l and fx0 <= ip_l.x <= fx1 and fy0 <= ip_l.y <= fy1:
                        legend_texts.append((t_ent.plain_text() if hasattr(t_ent, "plain_text") else str(t_ent.dxf.text or "")).strip())
                if legend_texts and _is_drafting_legend(legend_texts):
                    continue
            except Exception:
                pass
            best_title = f"Sheet {fh}"
            best_score = -1
            for t_ent in msp.query("TEXT MTEXT"):
                ip = getattr(t_ent.dxf, "insert", None)
                if not ip or not (fx0 <= ip.x <= fx1 and fy0 <= ip.y <= fy0 + (fy1 - fy0) * 0.25):
                    continue
                tp_s = (t_ent.plain_text() if hasattr(t_ent, "plain_text") else str(t_ent.dxf.text or "")).strip()
                tp_n = _norm_vn(tp_s)
                if not tp_s or len(tp_s) < 3 or tp_n in _BOILERPLATE_TEXT:
                    continue
                if re.match(r"^(?:ti le|ty le|scale|0?[1-9]|sl|ngay)\b", tp_n) or re.fullmatch(r"[0-9.,/: -]+", tp_s):
                    continue
                # Ưu tiên cụm mô tả chi tiết có dấu '-' hoặc chữ cái dài hơn (bỏ qua text quá dài dạng ghi chú kỹ thuật)
                if len(tp_s) > 95:
                    continue
                sc_t = len(tp_s) + (40 if " - " in tp_s else 0) + (25 if ip.x >= fx0 + (fx1 - fx0) * 0.45 else 0)
                if sc_t > best_score:
                    best_score = sc_t
                    best_title = tp_s[:80]
            v_sh = {"id": fh, "name": best_title, "bbox": [fx0, fy0, fx1, fy1], "views": []}
            sheet_list.append(v_sh)
            active_sheets.append(v_sh)

    # 1. Thu thập các cặp biến đổi cơ sở từ yêu cầu người dùng (hỗ trợ cả "từ X thành Y", tương đối "+20mm", đích "thành 500mm")
    filtered_lookup_dims = [
        d for d in (dim_lookup or {}).values()
        if not any(k in str(d.get("orientation") or "").lower() for k in ("ang", "ord"))
        and "angular" not in str(d.get("entity_type") or "").lower()
    ]
    explicit_req_pairs = parse_explicit_transitions(request_text)
    base_transitions = resolve_request_transitions(request_text, candidate_dims=filtered_lookup_dims)
    has_explicit_req = len(explicit_req_pairs) > 0
    dim_by_h_lookup = {str(v.get("handle") or "").upper(): v for v in (dim_lookup or {}).values() if v.get("handle")}
    if not has_explicit_req:
        for ue in edit_batch.get("universal_dimension_edits") or []:
            dh = str(ue.get("target_dim_handle") or "").upper()
            meta = dim_by_h_lookup.get(dh, {})
            old_m = meta.get("measurement")
            new_m = ue.get("new_measurement")
            if old_m is not None and new_m is not None:
                try:
                    ov, nv = float(old_m), float(new_m)
                    if abs(ov - nv) > 0.05 and not any(abs(t["old"] - ov) < 0.25 for t in base_transitions):
                        base_transitions.append({"old": ov, "new": nv, "delta": nv - ov, "role": "dimension"})
                except Exception:
                    pass
    if not base_transitions:
        return edit_batch, {}, {}, {}
    # Lệnh chỉ có số ("đổi 724 thành 730"): lấy vai trò kích thước (chiều cao/dài/rộng…) từ phần AI đã đọc hiểu bản vẽ
    _infer_bare_transition_roles(base_transitions, document_id)

    span_tr = thick_tr = height_tr = None

    # 2. Lập chỉ mục hình học từ drawing_map["views"] và mọi DXF Dimension trong từng tờ
    views_list = drawing_map.get("views") or []
    view_has_large_curves: Dict[str, bool] = {}
    view_center: Dict[str, Tuple[float, float]] = {}
    for v in views_list:
        vid = str(v.get("view_id") or "")
        # Kiểm tra arc/circle lớn trong DXF nằm trong view bbox
        vbb = v.get("bounding_box") or {}
        vmn, vmx = vbb.get("min") or [0, 0], vbb.get("max") or [0, 0]
        v_handles = set()
        for pc in v.get("part_clusters", []):
            for eh in (pc.get("geometry_handles") or pc.get("entity_handles") or []):
                v_handles.add(str(eh).upper())
        # Tính nhanh qua drawing_map hoặc entity bbox
        large_centers: List[Tuple[float, float, float]] = []
        for pc in v.get("part_clusters", []):
            for dm in pc.get("associated_dimensions", []):
                m_val = float(dm.get("measurement") or 0)
                ori = str(dm.get("orientation") or "")
                et = str(dm.get("entity_type") or "")
                if (ori in ("Radial", "Diametric") or "Radial" in et or "Diametric" in et) and m_val >= 80.0:
                    pass
        view_has_large_curves[vid] = False
        view_center[vid] = ((float(vmn[0]) + float(vmx[0])) * 0.5, (float(vmn[1]) + float(vmx[1])) * 0.5)

    # Quét DXF một lần lấy toàn bộ DIMENSION + vị trí + đường cong lớn
    dxf_dims: List[Dict[str, Any]] = []
    dxf_large_curves: List[Tuple[float, float, float, str]] = []
    block_centers_cache: Dict[str, List[Tuple[float, float, float]]] = {}
    for btr in doc.blocks:
        bname = str(btr.name)
        if bname.startswith("*Model") or bname.startswith("*Paper"):
            continue
        b_curves = []
        for se in btr:
            if se.dxftype() in ("CIRCLE", "ARC") and float(se.dxf.radius) >= 40.0:
                b_curves.append((se.dxf.center.x, se.dxf.center.y, float(se.dxf.radius)))
        if b_curves:
            block_centers_cache[bname] = b_curves

    for ent in msp:
        tp = ent.dxftype()
        if tp in ("CIRCLE", "ARC") and float(ent.dxf.radius) >= 60.0:
            c = ent.dxf.center
            dxf_large_curves.append((c.x, c.y, float(ent.dxf.radius), str(ent.dxf.handle).upper()))
        elif tp == "INSERT":
            bname = str(ent.dxf.name or "")
            if bname in block_centers_cache:
                ip = ent.dxf.insert
                sx = float(getattr(ent.dxf, "xscale", 1.0) or 1.0)
                sy = float(getattr(ent.dxf, "yscale", 1.0) or 1.0)
                for lx, ly, lr in block_centers_cache[bname]:
                    wr = lr * abs(sx)
                    if wr >= 60.0:
                        dxf_large_curves.append((ip.x + lx * sx, ip.y + ly * sy, wr, str(ent.dxf.handle).upper()))
        elif tp == "DIMENSION":
            try:
                raw_meas = ent.get_measurement()
                if raw_meas is None:
                    continue
                dimlfac = 1.0
                try:
                    dstyle_name = str(getattr(ent.dxf, "dimstyle", "") or "")
                    if dstyle_name and dstyle_name in doc.dimstyles:
                        sv = doc.dimstyles.get(dstyle_name).dxf.get("dimlfac", None)
                        if sv is not None and float(sv) > 1e-4:
                            dimlfac = float(sv)
                    if ent.has_xdata("ACAD"):
                        tags = list(ent.get_xdata("ACAD"))
                        for ti in range(len(tags) - 1):
                            if tags[ti].code == 1070 and tags[ti].value == 144 and tags[ti + 1].code == 1040:
                                xv = float(tags[ti + 1].value)
                                if xv > 1e-4:
                                    dimlfac = xv
                                break
                except Exception:
                    pass
                meas_f = float(raw_meas) * dimlfac
            except Exception:
                continue
            dp = getattr(ent.dxf, "defpoint", None)
            dp2 = getattr(ent.dxf, "defpoint2", None)
            dp3 = getattr(ent.dxf, "defpoint3", None)
            dp4 = getattr(ent.dxf, "defpoint4", None)
            tmp = getattr(ent.dxf, "text_midpoint", None)
            anchor_xy = (
                (dp.x, dp.y) if dp is not None else ((tmp.x, tmp.y) if tmp is not None else None)
            )
            if anchor_xy is None:
                continue
            dimtype_code = int(getattr(ent.dxf, "dimtype", 0) or 0) & 7
            # Ignore Angular (2, 5) and Ordinate (6) dims so degree values like 270 deg / 90 deg are never treated as linear mm
            if dimtype_code in (2, 5, 6):
                continue
            raw_txt_chk = str(getattr(ent.dxf, "text", "") or "")
            if "°" in raw_txt_chk or "%%d" in raw_txt_chk.lower():
                continue
            is_radial_type = dimtype_code in (3, 4)  # 3=Diametric, 4=Radial
            if dimtype_code == 3 and dp is not None and dp4 is not None:
                p1 = (dp.x, dp.y)
                p2 = (dp4.x, dp4.y)
                ori = "Diametric"
            elif dimtype_code == 4 and dp is not None and dp4 is not None:
                p1 = (dp.x, dp.y)
                p2 = (dp4.x, dp4.y)
                ori = "Radial"
            else:
                p1 = (dp2.x, dp2.y) if dp2 is not None else anchor_xy
                p2 = (dp3.x, dp3.y) if dp3 is not None else anchor_xy
                dx_d, dy_d = abs(p2[0] - p1[0]), abs(p2[1] - p1[1])
                if dimtype_code == 0:
                    rot_deg = float(getattr(ent.dxf, "angle", 0.0) or 0.0) % 180.0
                    if rot_deg <= 15.0 or rot_deg >= 165.0:
                        ori = "Horizontal"
                    elif abs(rot_deg - 90.0) <= 15.0:
                        ori = "Vertical"
                    else:
                        ori = "Aligned"
                else:
                    ori = "Horizontal" if dx_d >= dy_d and (dx_d + dy_d) > 1e-2 else ("Vertical" if dy_d > dx_d else "Aligned")
            raw_txt = str(getattr(ent.dxf, "text", "") or "")
            # Các số ĐANG GHI trên bản vẽ (chữ trong khối hình của kích thước, hoặc chữ ghi đè): người dùng đọc số này.
            shown_nums: Optional[List[float]] = None
            try:
                blk_s = doc.blocks.get(ent.dxf.get("geometry")) if ent.dxf.get("geometry") else None
                parts_s = [e.plain_text() if e.dxftype() == "MTEXT" else str(e.dxf.text or "")
                           for e in (blk_s or []) if e.dxftype() in ("MTEXT", "TEXT")]
                if not parts_s and raw_txt and "<>" not in raw_txt:
                    parts_s = [raw_txt]
                if parts_s:
                    shown_nums = [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", " ".join(parts_s))]
            except Exception:
                shown_nums = None
            # Người vẽ gõ tay đúng một con số khác nét vẽ (nét 3, ghi "1.5"): người dùng nói theo số ghi.
            # So khớp theo số ghi; lúc phát lệnh đổi ra lượng dời hình theo đúng tỉ lệ nét/số ghi.
            ov_geom_ratio = None
            ov_num = _pure_numeric_override(raw_txt)
            if ov_num is not None and meas_f > 1e-6 and not is_radial_type:
                if abs(ov_num - meas_f) > max(0.05, 0.01 * meas_f):
                    ov_geom_ratio = (meas_f / (dimlfac or 1.0)) / ov_num
                    meas_f = ov_num
            dxf_dims.append(
                {
                    "handle": str(ent.dxf.handle).upper(),
                    "measurement": meas_f,
                    "override_geom_ratio": ov_geom_ratio,
                    "shown_nums": shown_nums,
                    "dimlfac": dimlfac,
                    "text_override": raw_txt,
                    "is_radial_type": is_radial_type,
                    "is_circular": is_radial_type or ("%%c" in raw_txt.lower()) or ("ø" in raw_txt.lower()),
                    "orientation": ori,
                    "anchor": anchor_xy,
                    "p1": p1,
                    "p2": p2,
                    "mid": ((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5),
                    "ent": ent,
                }
            )

    # Nếu UI-focus mặc định khóa nhầm vào 1 tờ không chứa bất kỳ kích thước yêu cầu nào (và user không chỉ tên chi tiết),
    # tự động mở rộng sang toàn bộ sheet_list để không trả về rỗng.
    if is_part_scoped and not (dep_info or {}).get("seed_sheet_ids") and explicit_req_pairs:
        has_hit_in_active = any(
            _point_in_sheet(d["anchor"], sh["bbox"][:4], margin=15.0)
            and any(abs(d["measurement"] - float(bt["old"])) <= 1.0 for bt in explicit_req_pairs)
            for sh in active_sheets
            for d in dxf_dims
        )
        if not has_hit_in_active:
            is_part_scoped = False
            active_sheets = sheet_list

    # Câu có NHIỀU thay đổi cho nhiều chi tiết ("Ø50 bas trang trí, lỗ khoan Ø6 bas sắt, cung uốn 181"): phạm vi tờ tính
    # theo chi tiết đầu tiên có thể bỏ sót tờ của chi tiết khác. Mỗi cặp phải có tờ chứa đúng kích thước được gọi tên.
    if is_part_scoped and len(explicit_req_pairs) >= 2 and active_sheets is not sheet_list:
        added_sh = []
        for bt in explicit_req_pairs:
            old_b = float(bt["old"])
            tol_b = 0.8 if old_b >= 80.0 else 0.3
            fh_b = {str(h).upper() for h in (understanding_focus.get(old_b) or set())}
            if fh_b:
                cands_b = [d for d in dxf_dims if str(d.get("handle") or "").upper() in fh_b]
            else:
                cands_b = [d for d in dxf_dims if abs(float(d["measurement"]) - old_b) <= tol_b]
            if not cands_b:
                continue
            covered_b = any(_point_in_sheet(d["anchor"], sh["bbox"][:4], margin=15.0) for sh in active_sheets for d in cands_b)
            if covered_b:
                continue
            for sh in sheet_list:
                if sh in active_sheets:
                    continue
                if any(_point_in_sheet(d["anchor"], sh["bbox"][:4], margin=15.0) for d in cands_b):
                    active_sheets = list(active_sheets) + [sh]
                    added_sh.append(str(sh.get("name") or sh.get("id")))
        if added_sh:
            logger.info("Multi-change request: added sheets for other named parts: %s", added_sh)

    # Pre-scan TEXT/MTEXT once for fast O(1)-per-sheet lookup instead of querying msp per sheet
    _all_msp_texts_raw: List[Dict[str, Any]] = []
    for _t_ent in msp.query("TEXT MTEXT"):
        _t_ins = getattr(_t_ent.dxf, "insert", None)
        if _t_ins is not None:
            _t_plain = _t_ent.plain_text() if hasattr(_t_ent, "plain_text") else str(_t_ent.dxf.text or "")
            _all_msp_texts_raw.append({
                "kind": _t_ent.dxftype(),
                "handle": str(_t_ent.dxf.handle).upper(),
                "plain": _t_plain.strip(),
                "x": float(_t_ins.x),
                "y": float(_t_ins.y),
            })

    # Gán mỗi sheet -> danh sách view + dims (dùng helper chung để có thể mở rộng thêm sibling sheet khớp quy luật hình học)
    def _build_sheet_record(sh: Dict[str, Any]) -> Dict[str, Any]:
        sbb = [float(x) for x in sh["bbox"][:4]]
        sh_views = [v for v in views_list if _point_in_sheet(_bbox_center(v.get("bounding_box") or {}), sbb, margin=25.0)]
        sh_dims = [d for d in dxf_dims if _point_in_sheet(d["anchor"], sbb, margin=15.0)]
        sh_curves = [c for c in dxf_large_curves if _point_in_sheet((c[0], c[1]), sbb, margin=25.0)]
        dim_to_cluster_info: Dict[str, Dict[str, Any]] = {}
        view_scope_map: Dict[str, List[str]] = {}
        for v in sh_views:
            vid = str(v.get("view_id") or "")
            v_ents = []
            seen_eh = set()
            for pc in v.get("part_clusters", []):
                cid = str(pc.get("cluster_id") or "")
                pc_ents = [str(eh).upper() for eh in (pc.get("geometry_handles") or pc.get("entity_handles") or []) if eh]
                for eh in pc_ents:
                    if eh not in seen_eh:
                        seen_eh.add(eh)
                        v_ents.append(eh)
                for dm in pc.get("associated_dimensions", []):
                    dh = str(dm.get("handle") or "").upper()
                    if dh:
                        dim_to_cluster_info[dh] = {
                            "view": v,
                            "cluster": pc,
                            "cluster_id": cid,
                            "cluster_bbox": pc.get("bounding_box") or {},
                            "entity_handles": pc_ents,
                        }
            view_scope_map[vid] = v_ents
            vbb = v.get("bounding_box") or {}
            vmn, vmx = vbb.get("min") or [0, 0], vbb.get("max") or [0, 0]
            view_has_large_curves[vid] = any(
                vmn[0] - 20 <= cx <= vmx[0] + 20 and vmn[1] - 20 <= cy <= vmx[1] + 20 and cr >= 80.0
                for cx, cy, cr, _ in sh_curves
            )
        txts = [
            ti for ti in _all_msp_texts_raw
            if sbb[0] - 15 <= ti["x"] <= sbb[2] + 15 and sbb[1] - 15 <= ti["y"] <= sbb[3] + 15
        ]
        return {
            "sheet": sh,
            "bbox": sbb,
            "name_norm": _norm_vn(str(sh.get("name") or "")),
            "views": sh_views,
            "dims": sh_dims,
            "curves": sh_curves,
            "dim_to_cluster": dim_to_cluster_info,
            "view_scope_map": view_scope_map,
            "texts": txts,
        }

    sheet_records: List[Dict[str, Any]] = [_build_sheet_record(sh) for sh in active_sheets]

    _STOCK_SHEET_PAIRS = (
        (1000.0, 2000.0),
        (1200.0, 2400.0),
        (1220.0, 2440.0),
        (1250.0, 2500.0),
        (1500.0, 3000.0),
        (1500.0, 6000.0),
    )

    def _is_nesting_or_stock_sheet(rec: Dict[str, Any]) -> bool:
        cached = rec.get("_is_nesting_sheet")
        if cached is not None:
            return bool(cached)
        res = any(k in rec["name_norm"] for k in ("to phoi", "cat phoi", "nguyen lieu", "laser"))
        if not res:
            for tx in rec.get("texts") or []:
                tn = _norm_vn(str(tx.get("plain") or ""))
                if (
                    "ban ve to phoi" in tn
                    or "to phoi" in tn
                    or "cat duoc" in tn
                    or bool(re.search(r"\b\d+\s*pcs\s*/\s*1?\s*tam\b", tn))
                ):
                    res = True
                    break
        rec["_is_nesting_sheet"] = res
        return res

    def _is_stock_plate_dim(rec: Dict[str, Any], d: Dict[str, Any]) -> bool:
        if d.get("is_circular"):
            return False
        m = float(d.get("measurement") or 0.0)
        if m < 999.0 or not _is_nesting_or_stock_sheet(rec):
            return False
        ori = str(d.get("orientation") or "")
        for a_len, b_len in _STOCK_SHEET_PAIRS:
            partner = None
            if abs(m - a_len) <= 0.8:
                partner = b_len
            elif abs(m - b_len) <= 0.8:
                partner = a_len
            if partner is not None:
                if any(
                    od is not d
                    and not od.get("is_circular")
                    and od.get("orientation") != ori
                    and abs(float(od.get("measurement") or 0.0) - partner) <= 1.2
                    for od in (rec.get("dims") or [])
                ):
                    return True
        return False

    # Số cũ người dùng nêu rõ ("200 thành 220") mà KHÔNG kích thước nào trên bản vẽ đang ghi số đó: không đoán sang kích
    # thước có số đo gần (200.6 nhưng ghi 211.8) rồi kéo theo cả loạt kích thước khác. Bỏ cặp đó và báo lại người dùng.
    if explicit_req_pairs:
        def _shows_value(d_s: Dict[str, Any], v: float) -> bool:
            m_s = float(d_s.get("measurement") or 0.0)
            if abs(m_s - v) <= 0.05:
                return True
            sn_s = d_s.get("shown_nums")
            if sn_s:
                return any(abs(x - v) <= 0.06 for x in sn_s)
            return abs(m_s - v) <= (0.8 if v >= 80.0 else 0.3)

        absent_olds = sorted({round(float(p["old"]), 6) for p in explicit_req_pairs
                              if not any(_shows_value(d_s, float(p["old"])) for d_s in dxf_dims)})
        if absent_olds:
            logger.warning("Bản vẽ không có kích thước nào ghi %s: bỏ các cặp đổi số này, không đoán sang kích thước gần số",
                           absent_olds)
            edit_batch.setdefault("_unmatched_old_values", []).extend(absent_olds)
            absent_news = [float(p["new"]) for p in explicit_req_pairs if round(float(p["old"]), 6) in absent_olds]
            explicit_req_pairs = [p for p in explicit_req_pairs if round(float(p["old"]), 6) not in absent_olds]
            present_olds = [float(p["old"]) for p in explicit_req_pairs]
            meas_by_h = {d_s["handle"]: d_s for d_s in dxf_dims}

            def _guessed_for_absent(ue_a: Dict[str, Any]) -> bool:
                # Lệnh do bộ lập kế hoạch ban đầu đoán ("thành 220" gán cho một kích thước 131.2): đích là số mới của cặp
                # không có trên bản vẽ, còn kích thước đó không ghi số cũ nào người dùng nêu.
                try:
                    nv_a = float(ue_a.get("new_measurement"))
                except Exception:
                    return False
                if not any(abs(nv_a - n) <= 0.05 for n in absent_news):
                    return False
                d_a = meas_by_h.get(str(ue_a.get("target_dim_handle") or "").upper())
                return not (d_a and any(_shows_value(d_a, o) for o in present_olds))

            edit_batch["universal_dimension_edits"] = [
                ue for ue in edit_batch.get("universal_dimension_edits") or [] if not _guessed_for_absent(ue)
            ]
            base_transitions = [t for t in base_transitions
                                if not any(abs(float(t.get("old") or 0.0) - o) <= 0.05 for o in absent_olds)]
            near_absent = {d_s["handle"] for d_s in dxf_dims
                           if any(abs(float(d_s.get("measurement") or 0.0) - o) <= 0.8 for o in absent_olds)}
            edit_batch["universal_dimension_edits"] = [
                ue for ue in edit_batch.get("universal_dimension_edits") or []
                if str(ue.get("target_dim_handle") or "").upper() not in near_absent
            ]
            if not base_transitions:
                return edit_batch, {}, {}, {}

    # 3. Tự động suy luận toàn bộ quy luật dẫn xuất & bước lỗ đều trên sản phẩm (Tổng quát theo hình học & đồ thị)
    if not explicit_req_pairs:
        # Always resolve relative/target-only requests against clean active-sheet CAD dims (excludes angular/legend noise)
        # khổ tấm phôi / bản xếp hình cắt laser (2000 x 1000 ...) không phải kích thước chi tiết để kéo dài / thu ngắn
        scoped_dims_all = [d for rec in sheet_records for d in rec.get("dims", []) if not _is_stock_plate_dim(rec, d)]
        re_resolved = resolve_request_transitions(request_text, candidate_dims=scoped_dims_all)
        if re_resolved:
            base_transitions = re_resolved
            has_explicit_req = True

    req_norm_prop = _norm_vn(request_text or "")
    requested_only_confirmed = any(
        k in req_norm_prop
        for k in (
            "ap dung truc tiep",
            "khong dong bo chi tiet khac",
            "khong doi chi tiet khac",
            "khong thay doi chi tiet khac",
            "khong thay doi cac chi tiet khac",
            "giu nguyen chi tiet khac",
            "bo qua canh bao phu bi",
        )
    )
    if requested_only_confirmed:
        derived_rules, span_tr, thick_tr, height_tr = [], None, None, None
        all_rules = list(base_transitions)
    else:
        derived_rules, span_tr, thick_tr, height_tr = derive_coupled_dimension_rules(base_transitions, sheet_records)
        all_rules = list(base_transitions) + derived_rules

    # Khi đang ở chế độ part_scoped, mở rộng có kiểm chứng sang các chi tiết đồng lắp ghép trong cùng cụm BOM
    # nếu chi tiết đó có kích thước khớp rule đã suy luận (vd Mặt bàn 390.03/340.03) hoặc chia sẻ chuỗi bước lỗ đồng bộ (vd Thanh la 365.53)
    if is_part_scoped and graph_data and not requested_only_confirmed:
        seed_p_codes = set(scope_info.get("seed_part_codes") or [])
        co_asm_codes: Set[str] = set()
        for a in (graph_data.get("assembly_structure") or {}).get("assemblies") or []:
            if a.get("domain") == "packaging":
                continue
            mem_c = {str(m.get("part_code") or "") for m in (a.get("members") or [])}
            own_c = str(a.get("owner_code") or "")
            if (mem_c & seed_p_codes) or (own_c and own_c in seed_p_codes):
                co_asm_codes.update(mem_c)
        cand_sids: Set[str] = set()
        active_sid_set = {str((rec.get("sheet") or {}).get("id") or "") for rec in sheet_records}
        for n in graph_data.get("nodes") or []:
            if str(n.get("code") or "") in co_asm_codes:
                for sid_n in n.get("detail_sheets") or []:
                    if sid_n and str(sid_n) not in active_sid_set:
                        cand_sids.add(str(sid_n))
        if cand_sids:
            cand_recs = [_build_sheet_record(sh) for sh in sheet_list if str(sh.get("id") or "") in cand_sids]
            from backend.services.dwg_constraint_solver import derive_coassembled_pitch_span_rules, expand_assembly_continuation_sheet_ids
            for _ in range(2):
                remaining_cands = [cr for cr in cand_recs if str((cr.get("sheet") or {}).get("id") or "") not in active_sid_set]
                if not remaining_cands:
                    break
                pitch_rules_extra, pitch_sids = derive_coassembled_pitch_span_rules(all_rules, sheet_records, remaining_cands)
                if pitch_rules_extra:
                    all_rules.extend(pitch_rules_extra)
                cont_sids = expand_assembly_continuation_sheet_ids(sheet_list, active_sid_set, graph_data=graph_data)
                active_part_bases = set()
                for ar in sheet_records:
                    anm = str((ar.get("sheet") or {}).get("name") or "")
                    for cm in re.findall(r"\b(\d+\.\d+\.\d+)(?:\.\d+)?\b", anm):
                        active_part_bases.add(cm)
                added_co = False
                for crec in remaining_cands:
                    csid = str((crec.get("sheet") or {}).get("id") or "")
                    cname = str((crec.get("sheet") or {}).get("name") or "")
                    shares_active_code = any(cm in active_part_bases for cm in re.findall(r"\b(\d+\.\d+\.\d+)(?:\.\d+)?\b", cname))
                    hits_derived = (
                        csid in pitch_sids
                        or csid in cont_sids
                        or shares_active_code
                        or any(
                            not d.get("is_circular")
                            and not _is_stock_plate_dim(crec, d)
                            and abs(float(d["measurement"]) - float(r["old"])) <= (0.8 if r["old"] >= 80.0 else 0.3)
                            and abs(float(r["delta"])) >= 0.5
                            for d in crec.get("dims", [])
                            for r in all_rules
                            if float(r["old"]) >= 80.0 and r.get("role") != "thickness"
                        )
                    )
                    if hits_derived and csid not in active_sid_set:
                        sheet_records.append(crec)
                        active_sid_set.add(csid)
                        added_co = True
                if not added_co:
                    break
                derived_rules2, span_tr2, thick_tr2, height_tr2 = derive_coupled_dimension_rules(all_rules, sheet_records)
                if derived_rules2:
                    all_rules.extend(derived_rules2)
                span_tr = span_tr or span_tr2
                thick_tr = thick_tr or thick_tr2
                height_tr = height_tr or height_tr2

    pitch_families = infer_uniform_pitch_families(sheet_records, all_rules)
    # Ánh xạ nhanh dims theo từng tờ để chọn dim hợp lệ (bỏ phôi 1000x2000, lỗ Ø25, detail callout không liên quan)
    existing_edits: List[Dict[str, Any]] = list(edit_batch.get("universal_dimension_edits") or [])
    existing_by_handle: Dict[str, Dict[str, Any]] = {
        str(e.get("target_dim_handle") or "").upper(): e for e in existing_edits if e.get("target_dim_handle")
    }

    # 3.2. Phân tích sản phẩm, tính liên đới bộ phận & bảo toàn phủ bì / xung đột chuỗi
    from backend.services.assembly_semantics_service import (
        analyze_assembly_components,
        attach_dimension_body_connectivity,
        collect_blocked_only_entity_handles,
        resolve_envelope_and_chain_constraints,
    )

    # Đọc khối liền (nét chạm nhau) để biết kích thước nào thật sự cùng một chi tiết với kích thước được sửa
    try:
        attach_dimension_body_connectivity(
            sheet_records,
            doc,
            [float(t.get("old") or 0.0) for t in (base_transitions or []) if float(t.get("old") or 0.0) > 0],
        )
    except Exception:
        pass

    product_analysis = analyze_assembly_components(
        sheet_records=sheet_records,
        request_text=request_text,
        all_msp_texts_raw=_all_msp_texts_raw,
        drawing_map=drawing_map,
        ai_raw=ai_raw,
        explicit_edit_handles=set(existing_by_handle.keys()),
        base_transitions=base_transitions,
        all_rules=all_rules,
        tagged_lookup=tagged_lookup,
    )
    blocked_view_ids: Set[str] = set(product_analysis.get("blocked_view_ids") or [])
    allowed_view_ids: Set[str] = set(product_analysis.get("allowed_view_ids") or [])
    env_res = resolve_envelope_and_chain_constraints(
        sheet_records=sheet_records,
        base_transitions=base_transitions,
        all_rules=all_rules,
        blocked_view_ids=blocked_view_ids,
        request_text=request_text,
        envelope_behavior=str(product_analysis.get("envelope_behavior") or "propagate_to_related_parts"),
    )
    conflict_blocked_handles: Set[str] = set(env_res.get("conflict_blocked_handles") or set())
    anchor_overrides: Dict[str, Dict[str, Any]] = dict(env_res.get("anchor_overrides") or {})
    det_conflicts = list(env_res.get("chain_conflicts") or [])
    # Xung đột do Vision AI đoán chỉ được giữ khi hình học xác nhận: nếu đã có dữ liệu khối liền mà
    # không tìm thấy chuỗi cứng nào ép phủ bì đó, thì phủ bì thuộc chi tiết tách rời -> bỏ, không hỏi / không kéo theo.
    kept_asm = list(env_res.get("kept_assembly_views") or [])
    if kept_asm:
        # Hình lắp được giữ nguyên vì thông số đã sửa ở hình chi tiết -> không hỏi lại về phủ bì của hình lắp
        product_analysis["kept_assembly_views"] = kept_asm
        kept_pvs = {round(float(c.get("protected_value") or 0.0), 1) for c in kept_asm}
        product_analysis["chain_conflicts"] = [
            c for c in (product_analysis.get("chain_conflicts") or [])
            if isinstance(c, dict) and round(float(c.get("protected_value") or 0.0), 1) not in kept_pvs
        ]
        # Người dùng chốt (M05): hình lắp cũng GIÃN HÌNH HỌC THẬT theo thông số mới và mọi số ghi phải khớp
        # kích thước thật (phủ bì 14 -> 16, 11.5 -> 13 tự cập nhật) => bỏ chặn các đoạn được yêu cầu trong hình lắp
        # và bỏ neo "co vào để giữ phủ bì".
        req_olds_asm = [float(r["old"]) for r in all_rules if r.get("old") is not None]
        for cf in kept_asm:
            sh_n, v_id = str(cf.get("sheet_name") or ""), str(cf.get("view_id") or "")
            blocked_view_ids.discard(v_id)
            for rec in sheet_records:
                if str((rec.get("sheet") or {}).get("name") or "") != sh_n:
                    continue
                d2c_a = rec.get("dim_to_cluster") or {}
                for d_a in rec.get("dims") or []:
                    h_a = str(d_a.get("handle") or "").upper()
                    if str(((d2c_a.get(h_a) or {}).get("view") or {}).get("view_id") or "") != v_id:
                        continue
                    if any(abs(float(d_a.get("measurement") or 0.0) - o) <= 0.05 for o in req_olds_asm):
                        conflict_blocked_handles.discard(h_a)
                        anchor_overrides.pop(h_a, None)
    if any(rec.get("dim_feet_bodies") for rec in sheet_records):
        det_pvs = {round(float(c.get("protected_value") or 0.0), 1) for c in det_conflicts}
        product_analysis["chain_conflicts"] = [
            c for c in (product_analysis.get("chain_conflicts") or [])
            if isinstance(c, dict) and round(float(c.get("protected_value") or 0.0), 1) in det_pvs
        ]
    if det_conflicts:
        existing_cf = list(product_analysis.get("chain_conflicts") or [])
        seen_cf_keys = {(str(c.get("protected_value")), str(c.get("requested_sum"))) for c in existing_cf}
        for dc in det_conflicts:
            ck = (str(dc.get("protected_value")), str(dc.get("requested_sum")))
            if ck not in seen_cf_keys:
                existing_cf.append(dc)
                seen_cf_keys.add(ck)
        product_analysis["chain_conflicts"] = existing_cf

    for rec in sheet_records:
        try:
            _release_aligned_projection_views(doc, rec, all_rules, blocked_view_ids, allowed_view_ids, conflict_blocked_handles)
        except Exception as rp_err:
            logger.warning("Aligned projection release skipped: %s", rp_err)
        rec["_blocked_only_handles"] = collect_blocked_only_entity_handles(rec, blocked_view_ids, allowed_view_ids)
        if rec["_blocked_only_handles"]:
            try:
                _release_enclosed_blocked_features(doc, rec, blocked_view_ids, allowed_view_ids)
            except Exception as rb_err:
                logger.warning("Enclosed blocked-view release skipped: %s", rb_err)

    def _resolve_dim_view_id(rec: Dict[str, Any], d: Dict[str, Any]) -> str:
        dh_u = str(d.get("handle") or "").upper()
        vid_c = str(((rec.get("dim_to_cluster") or {}).get(dh_u) or {}).get("view", {}).get("view_id") or "")
        if vid_c:
            return vid_c
        pt_chk = d.get("mid") or d.get("anchor")
        if not pt_chk:
            return ""
        best_vid = ""
        best_area = 1e18
        for v in rec.get("views") or []:
            vbb = v.get("bounding_box") or {}
            vmn, vmx = vbb.get("min") or [], vbb.get("max") or []
            if len(vmn) < 2 or len(vmx) < 2:
                continue
            if vmn[0] - 15.0 <= pt_chk[0] <= vmx[0] + 15.0 and vmn[1] - 15.0 <= pt_chk[1] <= vmx[1] + 15.0:
                area_v = max(1.0, (vmx[0] - vmn[0]) * (vmx[1] - vmn[1]))
                if area_v < best_area:
                    best_area = area_v
                    best_vid = str(v.get("view_id") or "")
        return best_vid
    extra_dim_meta: Dict[str, Dict[str, Any]] = {}
    extra_dim_to_sheet: Dict[str, Dict[str, Any]] = {}

    def _find_ring_center_for_dim(rec: Dict[str, Any], d: Dict[str, Any]) -> Optional[Tuple[float, float]]:
        curves = rec["curves"]
        if not curves:
            return None
        if d["orientation"] == "Radial":
            ent = d["ent"]
            c = getattr(ent.dxf, "defpoint", None)
            if c is not None:
                return (float(c.x), float(c.y))
        mid = d["mid"]
        exp_r = d["measurement"] if d["orientation"] == "Radial" else d["measurement"] * 0.5
        best_c, best_dist = None, 1e18
        for cx, cy, cr, _ in curves:
            if cr < 60.0:
                continue
            dm = ((mid[0] - cx) ** 2 + (mid[1] - cy) ** 2) ** 0.5
            d1 = ((d["p1"][0] - cx) ** 2 + (d["p1"][1] - cy) ** 2) ** 0.5
            d2 = ((d["p2"][0] - cx) ** 2 + (d["p2"][1] - cy) ** 2) ** 0.5
            if dm <= max(65.0, exp_r * 0.22) and abs(d1 - d2) <= max(30.0, exp_r * 0.12) and abs(cr - exp_r) <= max(60.0, exp_r * 0.22):
                # Hai chân kích thước phải NẰM TRÊN cung/tròn cùng tâm (đường kính / bề dày vành thật), không chỉ "gần" một
                # cung lớn: kích thước nhỏ của hình chi tiết đặt cạnh thanh cong từng bị coi nhầm là đường kính vành.
                radii = [r2 for x2, y2, r2, _ in curves if ((x2 - cx) ** 2 + (y2 - cy) ** 2) ** 0.5 <= 12.0]
                if not all(any(abs(dd - r2) <= max(1.5, r2 * 0.03) for r2 in radii) for dd in (d1, d2)):
                    continue
                if dm < best_dist:
                    best_dist = dm
                    best_c = (cx, cy)
        return best_c

    def _collect_dxf_ring_entities(cx: float, cy: float, max_r: float, skip_handles: Optional[set] = None) -> List[str]:
        """Thu thập đầy đủ Circle/Arc/Line/Polyline/INSERT quanh tâm vòng tròn đồng tâm (loại bỏ các cụm phóng đại detail như lỗ vít)."""
        blk_c: Dict[str, Tuple[float, float, float, float]] = {}
        out_h: List[str] = []
        r_lim = max(250.0, max_r + 140.0)
        for ent in msp:
            tp = ent.dxftype()
            if tp in ("DIMENSION", "TEXT", "MTEXT", "ACAD_TABLE", "HATCH", "SOLID"):
                continue
            eh = str(ent.dxf.handle).upper()
            if skip_handles and eh in skip_handles:
                continue
            if tp in ("CIRCLE", "ARC"):
                c = ent.dxf.center
                rad = float(ent.dxf.radius)
                # Bỏ qua cung phóng đại chi tiết xa tâm (vd R=2072 từ tâm khác)
                if rad > max_r * 1.45 and ((c.x - cx) ** 2 + (c.y - cy) ** 2) ** 0.5 > 40.0:
                    continue
                if ((c.x - cx) ** 2 + (c.y - cy) ** 2) ** 0.5 <= r_lim:
                    out_h.append(eh)
                continue
            bb = _dxf_entity_bbox(ent, doc=doc, _blk_local_cache=blk_c)
            if not bb:
                continue
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            if bw > r_lim * 2.5 or bh > r_lim * 2.5:
                continue
            ecx, ecy = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
            if ((ecx - cx) ** 2 + (ecy - cy) ** 2) ** 0.5 <= r_lim:
                out_h.append(eh)
        return out_h

    def _sheet_table_exclusion_boxes(rec: Dict[str, Any]) -> List[Tuple[float, float, float, float]]:
        cached = rec.get("_table_excl_boxes")
        if cached is not None:
            return cached
        sbb = rec["bbox"]
        sw_s = max(100.0, sbb[2] - sbb[0])
        sh_s = max(100.0, sbb[3] - sbb[1])
        boxes: List[Tuple[float, float, float, float]] = []
        rev_hdr_pts: List[Tuple[float, float]] = []
        for tx in rec.get("texts") or []:
            tn = _norm_vn(str(tx.get("plain") or ""))
            if (
                "noi dung chinh sua" in tn
                or "nguoi sua" in tn
                or "ngay sua" in tn
                or "lich su sua" in tn
                or "revision history" in tn
                or re.fullmatch(r"(?:lan|rev\.?)", tn)
            ) and float(tx["y"]) >= sbb[1] + sh_s * 0.65:
                rev_hdr_pts.append((float(tx["x"]), float(tx["y"])))
        if rev_hdr_pts:
            rx0 = min(p[0] for p in rev_hdr_pts) - max(45.0, sw_s * 0.03)
            ry0 = min(p[1] for p in rev_hdr_pts) - min(95.0, max(50.0, sh_s * 0.042))
            boxes.append((rx0, ry0, sbb[2], sbb[3]))
        rec["_table_excl_boxes"] = boxes
        return boxes

    def _in_protected_table_box(rec: Dict[str, Any], ebb: Tuple[float, float, float, float]) -> bool:
        for bx0, by0, bx1, by1 in _sheet_table_exclusion_boxes(rec):
            if ebb[0] >= bx0 - 5.0 and ebb[2] <= bx1 + 5.0 and ebb[1] >= by0 and ebb[3] <= by1 + 5.0:
                return True
        return False

    def _filter_scope_handles(rec: Dict[str, Any], raw_handles: List[str]) -> List[str]:
        """Loại bỏ tuyệt đối đường khung tên, bảng lịch sử, viền bản vẽ và bong bóng/chữ rev khỏi danh sách co giãn hình học."""
        sbb = rec["bbox"]
        sw_s = max(100.0, sbb[2] - sbb[0])
        sh_s = max(100.0, sbb[3] - sbb[1])
        title_top_y = _sheet_title_cutoff_y(rec, msp)
        wall_pad = min(22.0, min(sw_s, sh_s) * 0.025)
        blk_fc: Dict[str, Tuple[float, float, float, float]] = {}
        cleaned: List[str] = []
        seen_fc = set()
        blocked_ents_rec = rec.get("_blocked_only_handles") or ()
        for h_raw in raw_handles:
            hu = str(h_raw or "").upper()
            if not hu or hu in seen_fc or hu in blocked_ents_rec:
                continue
            seen_fc.add(hu)
            ent_f = doc.entitydb.get(hu)
            if ent_f is None:
                continue
            tp_f = ent_f.dxftype()
            if tp_f in ("DIMENSION", "TEXT", "MTEXT", "ELLIPSE", "ACAD_TABLE", "HATCH", "SOLID"):
                continue
            if tp_f == "CIRCLE" and int(getattr(ent_f.dxf, "color", 256)) == 1 and float(ent_f.dxf.radius) <= 38.0:
                continue
            if tp_f in ("ARC", "CIRCLE") and float(getattr(ent_f.dxf, "radius", 0.0) or 0.0) > 45.0:
                # Không bao giờ lọc bỏ cung/đường tròn lớn theo bbox hình chữ nhật full-circle (vd nửa vành R519 cao hơn nửa tờ)
                cleaned.append(hu)
                continue
            ebb_f = _dxf_entity_bbox(ent_f, doc=doc, _blk_local_cache=blk_fc)
            if ebb_f is None:
                cleaned.append(hu)
                continue
            if _is_frameless_sheet(rec.get("sheet")):
                cleaned.append(hu)
                continue
            # Bỏ qua mọi nét thuộc dải khung tên (dưới 16.5% tờ), bảng lịch sử sửa đổi, đường viền bao 4 cạnh
            if ebb_f[3] <= title_top_y + 2.0:
                continue
            if _in_protected_table_box(rec, ebb_f):
                continue
            if _is_enclosure_subframe(ent_f, ebb_f, sw_s, sh_s):
                continue
            if (
                ebb_f[0] <= sbb[0] + wall_pad
                or ebb_f[2] >= sbb[2] - wall_pad
                or ebb_f[1] <= sbb[1] + wall_pad
                or ebb_f[3] >= sbb[3] - wall_pad
            ):
                continue
            cleaned.append(hu)
        return cleaned

    def _collect_orthographic_projection_fallback(
        rec: Dict[str, Any],
        d: Dict[str, Any],
        merged: List[str],
        seen: set,
    ) -> None:
        """Bổ sung hình chiếu cạnh/mặt cắt tách rời (nhưng thẳng hàng trục đo) & loại trừ vòng phóng đại chi tiết."""
        if d.get("measurement", 0.0) < 100.0 or d.get("orientation") not in ("Horizontal", "Vertical"):
            return
        sbb_o = rec["bbox"]
        sh_o = max(100.0, sbb_o[3] - sbb_o[1])
        sw_o = max(100.0, sbb_o[2] - sbb_o[0])
        title_top_o = _sheet_title_cutoff_y(rec, msp)
        d_min_x, d_max_x = min(d["p1"][0], d["p2"][0]), max(d["p1"][0], d["p2"][0])
        d_min_y, d_max_y = min(d["p1"][1], d["p2"][1]), max(d["p1"][1], d["p2"][1])
        is_horiz = d["orientation"] == "Horizontal"
        ax_min, ax_max = (d_min_x, d_max_x) if is_horiz else (d_min_y, d_max_y)
        min_req_span = max(80.0, float(d["measurement"]) * 0.65)
        blk_o: Dict[str, Tuple[float, float, float, float]] = {}

        # Phát hiện các vòng tròn phóng đại chi tiết (detail callout circle R=30..125mm) để không kéo nét bên trong
        zoom_circles: List[Tuple[float, float, float]] = []
        sheet_raw_ents: List[Tuple[str, Any, Tuple[float, float, float, float]]] = []
        for ent_o in msp:
            tp_o = ent_o.dxftype()
            if tp_o not in ("LINE", "LWPOLYLINE", "CIRCLE", "ARC"):
                continue
            ebb_o = _dxf_entity_bbox(ent_o, doc=doc, _blk_local_cache=blk_o)
            if not ebb_o or ebb_o[3] <= title_top_o + 2.0:
                continue
            if _in_protected_table_box(rec, ebb_o):
                continue
            if not _is_frameless_sheet(rec.get("sheet")):
                if ebb_o[0] < sbb_o[0] + 10.0 or ebb_o[2] > sbb_o[2] - 10.0 or ebb_o[1] <= sbb_o[1] + 22.0 or ebb_o[3] >= sbb_o[3] - 22.0:
                    continue
                if _is_enclosure_subframe(ent_o, ebb_o, sw_o, sh_o):
                    continue
            elif not (sbb_o[0] - 1.0 <= ebb_o[0] and ebb_o[2] <= sbb_o[2] + 1.0 and sbb_o[1] - 1.0 <= ebb_o[1] and ebb_o[3] <= sbb_o[3] + 1.0):
                continue
            eh_o = str(ent_o.dxf.handle).upper()
            if tp_o == "CIRCLE":
                rad_o = float(getattr(ent_o.dxf, "radius", 0.0) or 0.0)
                if 28.0 <= rad_o <= 125.0:
                    zoom_circles.append((float(ent_o.dxf.center.x), float(ent_o.dxf.center.y), rad_o))
                    continue
            sheet_raw_ents.append((eh_o, ent_o, ebb_o))

        def _inside_zoom(ebb_chk: Tuple[float, float, float, float]) -> bool:
            cx_z = (ebb_chk[0] + ebb_chk[2]) * 0.5
            cy_z = (ebb_chk[1] + ebb_chk[3]) * 0.5
            bw_z, bh_z = ebb_chk[2] - ebb_chk[0], ebb_chk[3] - ebb_chk[1]
            return any(
                ((cx_z - zx) ** 2 + (cy_z - zy) ** 2) ** 0.5 <= zr + 5.0
                and max(bw_z, bh_z) <= zr * 2.2
                for zx, zy, zr in zoom_circles
            )

        # Tìm các dải chiếu cạnh/đứng thẳng hàng cùng chiều dài/cao (vd LWPOLYLINE cạnh đứng h=390 trên D1BA/D222)
        side_strips: List[Tuple[float, float, float, float]] = []
        for eh_o, ent_o, ebb_o in sheet_raw_ents:
            if _inside_zoom(ebb_o):
                continue
            if ent_o.dxftype() == "LINE":
                ldx_o = abs(float(ent_o.dxf.end.x) - float(ent_o.dxf.start.x))
                ldy_o = abs(float(ent_o.dxf.end.y) - float(ent_o.dxf.start.y))
                if ldx_o > 20.0 and ldy_o > 15.0 and 0.28 <= (ldy_o / ldx_o) <= 3.5:
                    continue
            e0, e1 = (ebb_o[0], ebb_o[2]) if is_horiz else (ebb_o[1], ebb_o[3])
            span_e = e1 - e0
            if span_e >= min_req_span and e0 >= ax_min - 45.0 and e1 <= ax_max + 45.0:
                if eh_o not in seen:
                    seen.add(eh_o)
                    merged.append(eh_o)
                side_strips.append(ebb_o)

        # Gom thêm các dấu lỗ vát/đường tâm nhỏ nằm trực tiếp trên thân dải chiếu cạnh vừa tìm (như D757..D759 trên D640)
        if side_strips:
            for eh_o, ent_o, ebb_o in sheet_raw_ents:
                if eh_o in seen or _inside_zoom(ebb_o):
                    continue
                bw_o, bh_o = ebb_o[2] - ebb_o[0], ebb_o[3] - ebb_o[1]
                if max(bw_o, bh_o) > 45.0:
                    continue
                cx_o, cy_o = (ebb_o[0] + ebb_o[2]) * 0.5, (ebb_o[1] + ebb_o[3]) * 0.5
                for sb in side_strips:
                    if sb[0] - 4.0 <= cx_o <= sb[2] + 4.0 and sb[1] - 4.0 <= cy_o <= sb[3] + 4.0:
                        seen.add(eh_o)
                        merged.append(eh_o)
                        break

        # Bổ sung mặt cắt ngang nhỏ ở đầu thanh (end cross-section, vd hộp vuông 20x20 đặt ngay cạnh đầu thanh dài)
        if is_horiz and float(d.get("measurement", 0.0)) >= 250.0:
            d_ref_y = (d["p1"][1] + d["p2"][1]) * 0.5
            for eh_o, ent_o, ebb_o in sheet_raw_ents:
                if eh_o in seen or _inside_zoom(ebb_o):
                    continue
                ew_o = ebb_o[2] - ebb_o[0]
                eh_box_o = ebb_o[3] - ebb_o[1]
                if not (8.0 <= ew_o <= 85.0 and 8.0 <= eh_box_o <= 85.0):
                    continue
                near_right = (d_max_x + 5.0 <= ebb_o[0] <= d_max_x + 90.0)
                near_left = (d_min_x - 90.0 <= ebb_o[2] <= d_min_x - 5.0)
                y_aligned = (ebb_o[1] <= d_ref_y + 12.0 and ebb_o[3] >= d_ref_y - 38.0)
                if (near_right or near_left) and y_aligned:
                    seen.add(eh_o)
                    merged.append(eh_o)

    def _collect_scope_handles(
        rec: Dict[str, Any],
        d: Dict[str, Any],
        use_all_linear_views: bool,
        merge_side_views: bool = False,
        excluded_view_ids: Optional[set] = None,
    ) -> List[str]:
        dh = d["handle"]
        inv_lfac = 1.0 / max(0.05, min(4.0, float(d.get("dimlfac") or 1.0)))
        if merge_side_views and rec["views"]:
            # Gom mọi view chứa hình học thuộc dải mặt đứng đang cắt (giúp FilterLinearViewIsland có toàn bộ nửa trái + giữa + phải)
            merged_sv = []
            seen_sv = set()
            for v in rec["views"]:
                v_id = str(v.get("view_id") or "")
                vbb = v.get("bounding_box") or {}
                vmn, vmx = vbb.get("min") or [0, 0], vbb.get("max") or [0, 0]
                vw, vh = float(vmx[0]) - float(vmn[0]), float(vmx[1]) - float(vmn[1])
                if vw < 65.0 and vh < 65.0 and len(rec["views"]) > 1:
                    continue
                for eh in rec["view_scope_map"].get(v_id, []):
                    if eh not in seen_sv:
                        seen_sv.add(eh)
                        merged_sv.append(eh)
            if merged_sv:
                return merged_sv
        if dh in rec["dim_to_cluster"] or (use_all_linear_views and rec["views"]):
            info = rec["dim_to_cluster"].get(dh)
            vid = str(info["view"].get("view_id") or "") if info else ""
            self_vbb = (info["view"].get("bounding_box") or {}) if info else {}
            s_vmn, s_vmx = self_vbb.get("min") or [], self_vbb.get("max") or []
            has_self_vbb = len(s_vmn) >= 2 and len(s_vmx) >= 2
            if use_all_linear_views:
                # Chỉ thu thập hình chiếu gốc + các hình chiếu trực giao thẳng hàng (cùng cột X cho Dim ngang / cùng hàng Y cho Dim dọc)
                # Không gộp các cụm hình chiếu rời lệch phương chiếu hoặc detail callout/vít độc lập.
                merged = []
                seen = set()
                dx_span = abs(d["p2"][0] - d["p1"][0])
                dy_span = abs(d["p2"][1] - d["p1"][1])
                is_horiz_d = dx_span >= dy_span
                ax_d = 0 if is_horiz_d else 1
                perp_d = 1 - ax_d
                d_min_ax = min(d["p1"][ax_d], d["p2"][ax_d])
                d_max_ax = max(d["p1"][ax_d], d["p2"][ax_d])
                align_pad = 35.0 * inv_lfac
                small_align_tol = 8.0 * inv_lfac
                s_ax0 = float(s_vmn[ax_d]) if has_self_vbb else d_min_ax
                s_ax1 = float(s_vmx[ax_d]) if has_self_vbb else d_max_ax
                s_p0 = float(s_vmn[perp_d]) if has_self_vbb else min(d["p1"][perp_d], d["p2"][perp_d])
                s_p1 = float(s_vmx[perp_d]) if has_self_vbb else max(d["p1"][perp_d], d["p2"][perp_d])

                for v in rec["views"]:
                    v_id = str(v.get("view_id") or "")
                    if view_has_large_curves.get(v_id):
                        continue
                    vbb = v.get("bounding_box") or {}
                    vmn, vmx = vbb.get("min") or [0, 0], vbb.get("max") or [0, 0]
                    vw, vh = float(vmx[0]) - float(vmn[0]), float(vmx[1]) - float(vmn[1])
                    if str(v_id) != vid:
                        if bool(v.get("is_detail_callout")):
                            continue
                        if excluded_view_ids and v_id in excluded_view_ids:
                            continue
                        v_ax0, v_ax1 = float(vmn[ax_d]), float(vmx[ax_d])
                        v_p0, v_p1 = float(vmn[perp_d]), float(vmx[perp_d])
                        self_ax_ov = min(v_ax1, s_ax1) - max(v_ax0, s_ax0)
                        spans_across_separate_halves = (
                            has_self_vbb
                            and d["measurement"] >= 100.0
                            and self_ax_ov <= 15.0 * inv_lfac
                            and v_ax0 >= d_min_ax - align_pad
                            and v_ax1 <= d_max_ax + align_pad
                        )
                        # Hình chiếu trực giao phải tách sang hàng/cột bên cạnh theo phương vuông góc (perp_d), trừ trường hợp 2 nửa rời nằm gọn trong nhịp kích thước lớn >= 100mm
                        perp_ov = min(v_p1, s_p1) - max(v_p0, s_p0)
                        if has_self_vbb and not spans_across_separate_halves and perp_ov > 0.35 * min(max(1e-3, v_p1 - v_p0), max(1e-3, s_p1 - s_p0)):
                            continue
                        matches_self_bounds = (
                            abs(v_ax0 - s_ax0) <= small_align_tol and abs(v_ax1 - s_ax1) <= small_align_tol
                        )
                        same_elev_band = has_self_vbb and v_p0 >= s_p0 - 8.0 * inv_lfac and v_p1 <= s_p1 + 8.0 * inv_lfac
                        is_small_view = vw < 65.0 * inv_lfac and vh < 65.0 * inv_lfac and len(rec["views"]) > 1
                        if is_small_view and not matches_self_bounds and not (spans_across_separate_halves and same_elev_band):
                            continue
                        ax_ov = min(v_ax1, d_max_ax) - max(v_ax0, d_min_ax)
                        if d["measurement"] >= 100.0 and len(rec["views"]) > 1:
                            if v_ax1 < d_min_ax - align_pad or v_ax0 > d_max_ax + align_pad:
                                continue
                            if not spans_across_separate_halves and ax_ov < 0.45 * min(max(1e-3, v_ax1 - v_ax0), max(1e-3, d_max_ax - d_min_ax)):
                                continue
                        elif len(rec["views"]) > 1:
                            # Với kích thước thành phần < 100mm: chỉ đồng bộ sang hình chiếu cạnh/bằng đối ứng có đúng biên chiếu khớp nhau
                            self_ax_span = max(1e-3, s_ax1 - s_ax0)
                            v_ax_span = max(1e-3, v_ax1 - v_ax0)
                            sib_ov = min(v_ax1, s_ax1) - max(v_ax0, s_ax0)
                            if not matches_self_bounds:
                                if sib_ov < 0.72 * min(self_ax_span, v_ax_span) or abs(v_ax_span - self_ax_span) > max(14.0 * inv_lfac, self_ax_span * 0.25):
                                    continue
                                if v_ax0 > d_min_ax + 4.0 * inv_lfac or v_ax1 < d_max_ax - 4.0 * inv_lfac:
                                    continue

                    # Không gom hình chiếu 3D isometric rời (nhiều nét xiên 30° nằm tách khỏi hình chiếu 2D của Dim)
                    if len(rec["views"]) > 1 and str(v_id) != vid:
                        v_handles = rec["view_scope_map"].get(v_id, [])
                        iso_diag_cnt = 0
                        ortho_cnt = 0
                        for vh_i in v_handles[:40]:
                            ve = doc.entitydb.get(str(vh_i).upper())
                            if ve is not None and ve.dxftype() == "LINE":
                                vdx = abs(float(ve.dxf.end.x) - float(ve.dxf.start.x))
                                vdy = abs(float(ve.dxf.end.y) - float(ve.dxf.start.y))
                                if vdx > 20.0 and vdy > 15.0 and 0.28 <= (vdy / vdx) <= 3.5:
                                    iso_diag_cnt += 1
                                elif max(vdx, vdy) > 15.0 and min(vdx, vdy) <= 8.0:
                                    ortho_cnt += 1
                        if iso_diag_cnt >= 2 and iso_diag_cnt >= ortho_cnt:
                            continue
                    for eh in rec["view_scope_map"].get(v_id, []):
                        if eh not in seen:
                            seen.add(eh)
                            merged.append(eh)
                # Nếu chưa tìm thấy view trong drawing_map -> mới dùng fallback connected component quanh đường Dim
                if not merged:
                    for eh in _collect_dxf_dim_scope_fallback(doc, msp, rec["bbox"], d["p1"], d["p2"], _is_frameless_sheet(rec.get("sheet"))):
                        if eh not in seen:
                            seen.add(eh)
                            merged.append(eh)
                _collect_orthographic_projection_fallback(rec, d, merged, seen)
                if (
                    use_all_linear_views
                    and "chan chan" in rec["name_norm"]
                    and d["orientation"] == "Vertical"
                    and d["measurement"] < 100.0
                ):
                    y_lo = min(d["p1"][1], d["p2"][1]) - 22.0
                    y_hi = max(d["p1"][1], d["p2"][1]) + 22.0
                    sbb_v = rec["bbox"]
                    blk_yv: Dict[str, Tuple[float, float, float, float]] = {}
                    for ent_yv in msp:
                        if ent_yv.dxftype() not in ("LINE", "LWPOLYLINE", "CIRCLE", "ARC"):
                            continue
                        bb_yv = _dxf_entity_bbox(ent_yv, doc=doc, _blk_local_cache=blk_yv)
                        if not bb_yv:
                            continue
                        if (
                            bb_yv[0] >= sbb_v[0] + 15.0
                            and bb_yv[2] <= sbb_v[2] - 15.0
                            and bb_yv[1] >= y_lo
                            and bb_yv[3] <= y_hi
                            and (bb_yv[3] - bb_yv[1]) <= max(80.0, d["measurement"] * 3.0)
                        ):
                            hyv = str(ent_yv.dxf.handle).upper()
                            if hyv not in seen:
                                seen.add(hyv)
                                merged.append(hyv)
                if merged:
                    return merged
            if info:
                direct_fb = _collect_dxf_dim_scope_fallback(doc, msp, rec["bbox"], d["p1"], d["p2"], _is_frameless_sheet(rec.get("sheet")))
                view_h = list(rec["view_scope_map"].get(vid, []) or info["entity_handles"])
                seen_info = set(view_h)
                for eh in direct_fb:
                    if eh not in seen_info:
                        seen_info.add(eh)
                        view_h.append(eh)
                _collect_orthographic_projection_fallback(rec, d, view_h, seen_info)
                return view_h

        # Fallback: tìm view gần dim nhất + luôn ghép nối trực tiếp connected component quanh [p1, p2] để không sót viền bao
        direct_fb = _collect_dxf_dim_scope_fallback(doc, msp, rec["bbox"], d["p1"], d["p2"], _is_frameless_sheet(rec.get("sheet")))
        dmid = d["mid"]
        best_vid, best_d = None, 1e18
        for v in rec["views"]:
            vc = _bbox_center(v.get("bounding_box") or {})
            dist = ((vc[0] - dmid[0]) ** 2 + (vc[1] - dmid[1]) ** 2) ** 0.5
            if dist < best_d:
                best_d = dist
                best_vid = str(v.get("view_id") or "")
        view_fb = list(rec["view_scope_map"].get(best_vid, []) or []) if best_vid else []
        merged_fb = list(dict.fromkeys(view_fb + direct_fb)) if (direct_fb and view_fb) else list(direct_fb or view_fb)
        if use_all_linear_views:
            seen_fb = set(merged_fb)
            _collect_orthographic_projection_fallback(rec, d, merged_fb, seen_fb)
        return merged_fb

    def _is_isolated_unrelated_detail(rec: Dict[str, Any], d: Dict[str, Any], t_old_val: float) -> bool:
        """Bảo vệ các cụm chi tiết phụ độc lập (vd 'Chỉ chân dưới 6x10.5x25mm') khỏi nhầm độ dày 25->30."""
        dh = d["handle"]
        cl_info = rec["dim_to_cluster"].get(dh)
        if cl_info:
            cbb = cl_info.get("cluster_bbox") or {}
            cmn, cmx = cbb.get("min") or [0, 0], cbb.get("max") or [0, 0]
            cw, ch_box = float(cmx[0]) - float(cmn[0]), float(cmx[1]) - float(cmn[1])
            cx, cy = (float(cmn[0]) + float(cmx[0])) * 0.5, (float(cmn[1]) + float(cmx[1])) * 0.5
            if cw < 65.0 and ch_box < 65.0 and len(rec["dims"]) > 4:
                for tx in rec.get("texts") or []:
                    if abs(tx["x"] - cx) <= 220.0 and abs(tx["y"] - cy) <= 180.0:
                        tn = _norm_vn(tx["plain"])
                        if "chi chan" in tn or re.search(rf"\b6x\d+(?:\.\d+)?x{int(round(t_old_val))}\b", tn):
                            return True
        # Fallback khi tờ (vd 404030 Chân khung) chưa tách view/cluster trong sheets-v3:
        # nếu có BOM 'chỉ chân dưới ... x25mm' và có Dim t_old khác ở mặt bằng/đỉnh cao hơn (>150mm),
        # đồng thời ngay sát Dim hiện tại (<=90mm) có Dim bề dày phụ <=8mm (như chỉ chân 6mm) -> bỏ qua dim thấp hơn.
        t_int = int(round(t_old_val))
        has_chi_chan_text = any(
            ("chi chan duoi" in _norm_vn(tx["plain"]) or "chi chan" in _norm_vn(tx["plain"]))
            and re.search(rf"\b\d+(?:\.\d+)?x\d+(?:\.\d+)?x{t_int}(?:mm|\b)", _norm_vn(tx["plain"]))
            for tx in (rec.get("texts") or [])
        )
        if has_chi_chan_text and len(rec["dims"]) > 4:
            dy = float(d["mid"][1])
            dx = float(d["mid"][0])
            has_higher_same_t = any(
                od["handle"] != dh
                and not od["is_circular"]
                and abs(od["measurement"] - t_old_val) <= 0.3
                and float(od["mid"][1]) > dy + 150.0
                for od in rec["dims"]
            )
            has_nearby_strip_t = any(
                od["handle"] != dh
                and not od["is_circular"]
                and 3.0 <= od["measurement"] <= 8.0
                and ((float(od["mid"][0]) - dx) ** 2 + (float(od["mid"][1]) - dy) ** 2) ** 0.5 <= 90.0
                for od in rec["dims"]
            )
            if has_higher_same_t and has_nearby_strip_t:
                return True
        return False

    # Helper: strip concentric central hub/base curves & inner fastener bolts when stretching symmetric outer arms
    def _strip_central_hub_entities(rec: Dict[str, Any], dim_obj: Dict[str, Any], handles: List[str]) -> List[str]:
        curves = rec.get("curves") or []
        if not curves:
            return handles
        dmid = dim_obj["mid"]
        dspan = float(dim_obj.get("measurement") or 0.0)
        if dspan < 120.0:
            return handles
        hub_centers = [
            (cx, cy, cr) for cx, cy, cr, _ in curves
            if ((cx - dmid[0]) ** 2 + (cy - dmid[1]) ** 2) ** 0.5 <= max(65.0, dspan * 0.15)
            and cr * 2.0 < dspan * 0.90
        ]
        if not hub_centers:
            return handles
        hcx, hcy, _ = hub_centers[0]
        max_hub_r = max(cr for _, _, cr in hub_centers)
        blk_hc: Dict[str, Tuple[float, float, float, float]] = {}
        out_h: List[str] = []
        for eh in handles:
            ent = doc.entitydb.get(eh)
            if ent is None:
                continue
            tp = ent.dxftype()
            if tp in ("CIRCLE", "ARC"):
                c = ent.dxf.center
                rad = float(getattr(ent.dxf, "radius", 0.0) or 0.0)
                if ((c.x - hcx) ** 2 + (c.y - hcy) ** 2) ** 0.5 <= max(45.0, max_hub_r * 0.85) and rad <= max_hub_r * 1.10:
                    continue
            elif tp == "INSERT":
                bb = _dxf_entity_bbox(ent, doc=doc, _blk_local_cache=blk_hc)
                if bb:
                    ecx, ecy = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
                    er = max(bb[2] - bb[0], bb[3] - bb[1]) * 0.5
                    if ((ecx - hcx) ** 2 + (ecy - hcy) ** 2) ** 0.5 <= 45.0 and er <= max_hub_r * 1.10:
                        continue
            out_h.append(eh)
        return out_h

    # Helper: emit either arm_split_edits (symmetric outer arms around fixed central hub) or single linear dim edit
    extra_dim_verifications: List[Dict[str, Any]] = list(edit_batch.get("dimension_verifications") or [])

    def _find_safest_cut_coordinate(
        scope_handles: List[str],
        d_obj: Dict[str, Any],
        default_cut: float,
    ) -> Optional[float]:
        """Find a feature-free cut coordinate along the dim axis (avoids slicing holes, slots, or ribs)."""
        ori_c = d_obj.get("orientation")
        if ori_c not in ("Horizontal", "Vertical"):
            return None
        ax_c = 0 if ori_c == "Horizontal" else 1
        d_lo = min(d_obj["p1"][ax_c], d_obj["p2"][ax_c])
        d_hi = max(d_obj["p1"][ax_c], d_obj["p2"][ax_c])
        inv_sc_cut = 1.0 / max(0.05, min(4.0, float(d_obj.get("dimlfac") or 1.0)))
        span_c = d_hi - d_lo
        if span_c < 25.0 * inv_sc_cut:
            return None

        blk_c_cut: Dict[str, Tuple[float, float, float, float]] = {}
        obstacles: List[Tuple[float, float, float]] = []
        for eh in scope_handles or []:
            eobj = doc.entitydb.get(str(eh).upper())
            if eobj is None:
                continue
            tp_e = eobj.dxftype()
            if tp_e in ("DIMENSION", "TEXT", "MTEXT", "ACAD_TABLE", "HATCH", "SOLID"):
                continue
            ebb = _dxf_entity_bbox(eobj, doc=doc, _blk_local_cache=blk_c_cut)
            if not ebb:
                continue
            elo, ehi = ebb[ax_c], ebb[ax_c + 2]
            if ehi < d_lo + 1.0 * inv_sc_cut or elo > d_hi - 1.0 * inv_sc_cut:
                continue
            espan = ehi - elo
            if tp_e == "CIRCLE" and float(getattr(eobj.dxf, "radius", 0.0) or 0.0) <= 35.0 * inv_sc_cut:
                obstacles.append((elo - 1.5 * inv_sc_cut, ehi + 1.5 * inv_sc_cut, 1000.0))
            elif tp_e == "ARC" and float(getattr(eobj.dxf, "radius", 0.0) or 0.0) <= 35.0 * inv_sc_cut and espan < span_c * 0.45:
                obstacles.append((elo - 1.0 * inv_sc_cut, ehi + 1.0 * inv_sc_cut, 500.0))
            elif espan <= max(3.5 * inv_sc_cut, span_c * 0.05):
                # Edge/step/slot wall inside interior (skip very outer datum walls near d_lo/d_hi)
                if elo > d_lo + max(6.0 * inv_sc_cut, span_c * 0.08) and ehi < d_hi - max(6.0 * inv_sc_cut, span_c * 0.08):
                    obstacles.append((elo - 1.5 * inv_sc_cut, ehi + 1.5 * inv_sc_cut, 400.0))
            elif espan < span_c * 0.42:
                # Internal slot, hole block, or welded bracket that doesn't span the whole bar
                obstacles.append((elo - 1.5 * inv_sc_cut, ehi + 1.5 * inv_sc_cut, 650.0))

        if not obstacles:
            return None

        best_t: Optional[float] = None
        best_cost = float("inf")
        lo_s = d_lo + max(6.0, span_c * 0.14)
        hi_s = d_hi - max(6.0, span_c * 0.14)
        if hi_s <= lo_s:
            return None
        n_steps = 25
        for k in range(n_steps):
            t_cand = lo_s + (hi_s - lo_s) * (k / (n_steps - 1))
            pen = 0.0
            for o_lo, o_hi, w_pen in obstacles:
                if o_lo <= t_cand <= o_hi:
                    pen += w_pen
                else:
                    dist_o = min(abs(t_cand - o_lo), abs(t_cand - o_hi))
                    if dist_o < 4.0:
                        pen += w_pen * 0.15 * (1.0 - dist_o / 4.0)
            cost = pen + abs(t_cand - default_cut) * (1.0 / max(10.0, span_c))
            if cost < best_cost:
                best_cost = cost
                best_t = t_cand
        if best_t is not None and abs(best_t - default_cut) >= 1.5:
            return round(best_t, 3)
        return None

    def _emit_linear_plan_or_edit(
        rec: Dict[str, Any],
        sh: Dict[str, Any],
        d: Dict[str, Any],
        r: Dict[str, Any],
        scope: List[str],
        anchor_mode: str,
        anchor_pt: Optional[List[float]],
        cut_tol: float,
        dis_isl: bool,
        use_all_lin: bool,
        moving_side_limit_axis: Optional[float] = None,
    ) -> None:
        dh = d["handle"]
        explicit_delta_cur = None
        eff_new_m = round(float(d["measurement"]) + float(r["delta"]), 3) if (r["old"] >= 80.0 and 0.25 < abs(float(d["measurement"]) - float(r["old"])) <= 0.8) else round(float(r["new"]), 3)
        # Tránh kéo giãn lặp 2 lần nếu toàn bộ các đoạn con nối tiếp trong cùng view đã được sửa và tổng mới == eff_new_m
        if anchor_mode == "center" and moving_side_limit_axis is None and d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular"):
            ax_chk = 0 if d["orientation"] == "Horizontal" else 1
            p0_chk = min(float(d["p1"][ax_chk]), float(d["p2"][ax_chk]))
            p1_chk = max(float(d["p1"][ax_chk]), float(d["p2"][ax_chk]))
            vid_chk = _resolve_dim_view_id(rec, d)
            sub_segs_done = [
                sd for sd in rec["dims"]
                if sd["handle"] != dh
                and sd["handle"] in processed_handles
                and sd["handle"] in planned_new_by_handle
                and sd.get("orientation") == d["orientation"]
                and not sd.get("is_circular")
                and (not vid_chk or _resolve_dim_view_id(rec, sd) == vid_chk)
                and min(float(sd["p1"][ax_chk]), float(sd["p2"][ax_chk])) >= p0_chk - 0.8
                and max(float(sd["p1"][ax_chk]), float(sd["p2"][ax_chk])) <= p1_chk + 0.8
                and (max(float(sd["p1"][ax_chk]), float(sd["p2"][ax_chk])) - min(float(sd["p1"][ax_chk]), float(sd["p2"][ax_chk]))) < (p1_chk - p0_chk) - 0.5
            ]
            if len(sub_segs_done) >= 2:
                sub_segs_done.sort(key=lambda sd: min(float(sd["p1"][ax_chk]), float(sd["p2"][ax_chk])))
                # Tìm chuỗi con đã xử lý khớp kín [p0_chk -> p1_chk]
                def _find_done_sum(cur_x: float, idx0: int, acc: float, cnt_s: int) -> Optional[float]:
                    if abs(cur_x - p1_chk) <= 0.9 and cnt_s >= 2:
                        return acc
                    for j in range(idx0, len(sub_segs_done)):
                        sj = sub_segs_done[j]
                        s0 = min(float(sj["p1"][ax_chk]), float(sj["p2"][ax_chk]))
                        s1 = max(float(sj["p1"][ax_chk]), float(sj["p2"][ax_chk]))
                        if abs(s0 - cur_x) <= 0.9:
                            res_s = _find_done_sum(s1, j + 1, acc + planned_new_by_handle[sj["handle"]], cnt_s + 1)
                            if res_s is not None:
                                return res_s
                    return None
                done_sum = _find_done_sum(p0_chk, 0, 0.0, 0)
                if done_sum is not None and abs(done_sum - eff_new_m) <= 0.35:
                    if dh not in extra_refresh_dims:
                        extra_refresh_dims.append(dh)
                    extra_dim_verifications.append({
                        "handle": dh,
                        "before_measurement": round(float(d["measurement"]), 3),
                        "expected_measurement": eff_new_m,
                    })
                    extra_dim_meta[dh] = {"handle": dh, "measurement": round(d["measurement"], 2), "orientation": d["orientation"]}
                    extra_dim_to_sheet[dh] = sh
                    planned_new_by_handle[dh] = eff_new_m
                    return
        if not has_center_post_layout:
            chain_plan = plan_chain_and_pitch_for_linear_dim(
                dim=d,
                rule=r,
                sheet_dims=rec["dims"],
                pitch_families=pitch_families,
                already_processed=processed_handles,
            )
            if chain_plan:
                if chain_plan.get("skip_redundant_parent"):
                    if dh not in extra_refresh_dims:
                        extra_refresh_dims.append(dh)
                    extra_dim_verifications.append({
                        "handle": dh,
                        "before_measurement": round(float(d["measurement"]), 3),
                        "expected_measurement": round(float(r["new"]), 3),
                    })
                    extra_dim_meta[dh] = {"handle": dh, "measurement": round(d["measurement"], 2), "orientation": d["orientation"]}
                    extra_dim_to_sheet[dh] = sh
                    return
                arm_splits = chain_plan.get("arm_split_edits")
                if arm_splits:
                    is_ctr = any(ae.get("is_center_span") for ae in arm_splits)
                    base_scope = _filter_scope_handles(rec, scope)
                    cleaned_arm_scope = base_scope if is_ctr else _strip_central_hub_entities(rec, d, base_scope)
                    for ae in arm_splits:
                        ad = ae["dim"]
                        adh = ad["handle"]
                        processed_handles.add(adh)
                        ap_cur = ae["anchor_point"]
                        if ae.get("is_center_span") and ad.get("orientation") in ("Horizontal", "Vertical"):
                            ax_c = 0 if ad["orientation"] == "Horizontal" else 1
                            safe_c = _find_safest_cut_coordinate(cleaned_arm_scope, ad, ad["mid"][ax_c])
                            if safe_c is not None:
                                ap_cur = [safe_c, round(ad["mid"][1], 3)] if ax_c == 0 else [round(ad["mid"][0], 3), safe_c]
                        new_edits.append(
                            {
                                "target_dim_handle": adh,
                                "new_measurement": ae["new_measurement"],
                                "anchor_mode": ae["anchor_mode"],
                                "anchor_point": ap_cur,
                                "scope_entity_handles": cleaned_arm_scope,
                                "symmetric": bool(ae.get("symmetric", False)),
                                "cut_zone_tolerance": 3.0,
                                "disable_island_filter": True,
                            }
                        )
                        extra_dim_meta[adh] = {"handle": adh, "measurement": round(ad["measurement"], 2), "orientation": ad["orientation"]}
                        extra_dim_to_sheet[adh] = sh
                    if dh not in extra_refresh_dims:
                        extra_refresh_dims.append(dh)
                    extra_dim_verifications.append({
                        "handle": dh,
                        "before_measurement": round(float(d["measurement"]), 3),
                        "expected_measurement": round(float(r["new"]), 3),
                    })
                    extra_dim_meta[dh] = {"handle": dh, "measurement": round(d["measurement"], 2), "orientation": d["orientation"]}
                    extra_dim_to_sheet[dh] = sh
                    return

                for pe in chain_plan.get("pitch_edits") or []:
                    pd_obj = pe["dim"]
                    pdh = pd_obj["handle"]
                    processed_handles.add(pdh)
                    pscope = _collect_scope_handles(rec, pd_obj, use_all_linear_views=use_all_lin, merge_side_views=False)
                    new_edits.append(
                        {
                            "target_dim_handle": pdh,
                            "new_measurement": pe["new_measurement"],
                            "anchor_mode": pe["anchor_mode"],
                            "anchor_point": None,
                            "scope_entity_handles": _filter_scope_handles(rec, pscope),
                            "symmetric": False,
                            "cut_zone_tolerance": 3.0,
                            "disable_island_filter": use_all_lin,
                        }
                    )
                    extra_dim_meta[pdh] = {"handle": pdh, "measurement": round(pd_obj["measurement"], 2), "orientation": pd_obj["orientation"]}
                    extra_dim_to_sheet[pdh] = sh
                if anchor_mode == "center":
                    anchor_mode = chain_plan.get("anchor_mode") or anchor_mode
                if anchor_pt is None and chain_plan.get("anchor_point") is not None:
                    anchor_pt = chain_plan["anchor_point"]
                if chain_plan.get("explicit_delta") is not None:
                    explicit_delta_cur = chain_plan["explicit_delta"]

        filtered_scope_cur = _filter_scope_handles(rec, scope)
        filtered_scope_cur = _drop_other_scale_clusters(doc, dh, filtered_scope_cur)
        # Bảo vệ các block/chi tiết tách rời (INSERT như núm vặn, con vít, phụ kiện) có kích thước riêng không nằm trên cạnh đo đang sửa:
        # nếu một kích thước KHÔNG nằm trong danh sách sửa (vd 23.0 của núm khóa) bám trực tiếp vào INSERT đó và INSERT không dính vào đầu đo p1/p2,
        # loại INSERT khỏi scope co giãn để chi tiết tách rời không bị kéo lệch theo.
        if filtered_scope_cur and d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular"):
            ax_blk = 0 if d["orientation"] == "Horizontal" else 1
            d0_blk = min(float(d["p1"][ax_blk]), float(d["p2"][ax_blk]))
            d1_blk = max(float(d["p1"][ax_blk]), float(d["p2"][ax_blk]))
            vid_blk = _resolve_dim_view_id(rec, d)
            non_edited_dims_v = [
                nd for nd in (rec.get("dims") or [])
                if str(nd.get("handle") or "").upper() not in processed_handles
                and not nd.get("is_circular")
                and nd.get("orientation") == d["orientation"]
                and (not vid_blk or _resolve_dim_view_id(rec, nd) == vid_blk)
            ]
            detached_ins_drop: set = set()
            blk_cache_sc: Dict[str, Tuple[float, float, float, float]] = {}
            for sc_h in filtered_scope_cur:
                ent_sc = doc.entitydb.get(sc_h)
                if ent_sc is None or ent_sc.dxftype() != "INSERT":
                    continue
                ebb_ins = _dxf_entity_bbox(ent_sc, doc=doc, _blk_local_cache=blk_cache_sc)
                if not ebb_ins:
                    continue
                touches_d_p1 = (
                    ebb_ins[0] - 0.4 <= float(d["p1"][0]) <= ebb_ins[2] + 0.4
                    and ebb_ins[1] - 0.4 <= float(d["p1"][1]) <= ebb_ins[3] + 0.4
                )
                touches_d_p2 = (
                    ebb_ins[0] - 0.4 <= float(d["p2"][0]) <= ebb_ins[2] + 0.4
                    and ebb_ins[1] - 0.4 <= float(d["p2"][1]) <= ebb_ins[3] + 0.4
                )
                if touches_d_p1 or touches_d_p2:
                    continue
                # Kiểm tra có kích thước độc lập nào (vượt ngoài biên d0..d1, như 23.0 từ đáy tới đỉnh núm) kết thúc trên INSERT này không
                for nd in non_edited_dims_v:
                    nd0_v = min(float(nd["p1"][ax_blk]), float(nd["p2"][ax_blk]))
                    nd1_v = max(float(nd["p1"][ax_blk]), float(nd["p2"][ax_blk]))
                    if abs(nd0_v - d0_blk) <= 0.6 and abs(nd1_v - d1_blk) <= 0.6:
                        continue
                    extends_beyond = (nd1_v > d1_blk + 1.5) or (nd0_v < d0_blk - 1.5)
                    if not extends_beyond:
                        continue
                    for ep_nd in (nd["p1"], nd["p2"]):
                        if (
                            ebb_ins[0] - 0.6 <= float(ep_nd[0]) <= ebb_ins[2] + 0.6
                            and ebb_ins[1] - 0.6 <= float(ep_nd[1]) <= ebb_ins[3] + 0.6
                        ):
                            detached_ins_drop.add(sc_h)
                            break
                    if sc_h in detached_ins_drop:
                        break
            if detached_ins_drop:
                filtered_scope_cur = [h for h in filtered_scope_cur if h not in detached_ins_drop]
        if anchor_pt is None and d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular"):
            ax_d = 0 if d["orientation"] == "Horizontal" else 1
            if anchor_mode == "xline1":
                def_c = d["p1"][ax_d] + (d["p2"][ax_d] - d["p1"][ax_d]) * 0.5
            elif anchor_mode == "xline2":
                def_c = d["p2"][ax_d] + (d["p1"][ax_d] - d["p2"][ax_d]) * 0.5
            else:
                def_c = d["mid"][ax_d]
            safe_c = _find_safest_cut_coordinate(filtered_scope_cur, d, def_c)
            if safe_c is not None:
                anchor_pt = [safe_c, round(d["mid"][1], 3)] if ax_d == 0 else [round(d["mid"][0], 3), safe_c]

        # Vùng dung sai quanh vết cắt phải nhỏ hơn khoảng từ vết cắt tới hai đầu kích thước: nếu không, cạnh cần dời
        # (mặt trên tấm dày 20, vết cắt cách 2.5 mm, dung sai 3 mm) bị coi là nằm trên vết cắt và đứng yên -> số không đổi.
        if anchor_pt is not None and d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular"):
            ax_t = 0 if d["orientation"] == "Horizontal" else 1
            c_t = float(anchor_pt[ax_t])
            gap_t = min(abs(c_t - float(d["p1"][ax_t])), abs(c_t - float(d["p2"][ax_t])))
            if gap_t > 1e-6:
                cut_tol = min(float(cut_tol), max(0.15, 0.45 * gap_t))
        eff_new_m = round(float(d["measurement"]) + float(r["delta"]), 3) if (r["old"] >= 80.0 and 0.25 < abs(float(d["measurement"]) - float(r["old"])) <= 0.8) else round(float(r["new"]), 3)
        item_ed: Dict[str, Any] = {
            "target_dim_handle": dh,
            "new_measurement": eff_new_m,
            "anchor_mode": anchor_mode,
            "anchor_point": anchor_pt,
            "scope_entity_handles": filtered_scope_cur,
            "symmetric": (anchor_mode == "center"),
            "cut_zone_tolerance": cut_tol,
            "disable_island_filter": dis_isl,
        }
        if explicit_delta_cur is not None:
            item_ed["explicit_delta"] = explicit_delta_cur
        if moving_side_limit_axis is not None:
            item_ed["moving_side_limit_axis"] = round(float(moving_side_limit_axis), 3)
        new_edits.append(item_ed)
        planned_new_by_handle[dh] = eff_new_m
        extra_dim_meta[dh] = {"handle": dh, "measurement": round(d["measurement"], 2), "orientation": d["orientation"]}
        extra_dim_to_sheet[dh] = sh

    # 4. Sửa và bổ sung UniversalDimensionEdits cho từng tờ trong toàn bộ file
    new_edits: List[Dict[str, Any]] = []
    extra_stretches: List[Dict[str, Any]] = list(edit_batch.get("stretches") or [])
    extra_refresh_dims: List[str] = list(edit_batch.get("dimension_handles_to_refresh") or [])
    processed_handles = set()
    planned_new_by_handle: Dict[str, float] = {}
    suppressed_handles = set()

    for rec in sheet_records:
        sh = rec["sheet"]
        sheet_has_concentric_dims = False
        radial_center_on_sheet: Optional[Tuple[float, float]] = None

        # Trước tiên kiểm tra xem tờ này có cụm vòng tròn đồng tâm nào cần biến đổi không
        ring_dims_for_sheet: List[Tuple[Dict[str, Any], Dict[str, Any], Tuple[float, float]]] = []
        linear_dims_for_sheet: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []

        # Xác định center-post / side-elevation nếu tờ có 2 half_span + outer legs
        sheet_half_dims = [
            d for d in rec["dims"]
            if not d["is_circular"]
            and any(r["role"] == "half_span" and abs(d["measurement"] - r["old"]) <= 0.8 for r in all_rules)
            and not _find_ring_center_for_dim(rec, d)
        ]
        sheet_is_center_post = len(sheet_half_dims) >= 2

        for d in rec["dims"]:
            dh = d["handle"]
            if d["text_override"] and "<>" not in d["text_override"]:
                # Dim có text override cố định trên 3D/isometric overview (xử lý bằng TextUpdates, không co giãn 3D giả)
                continue
            # Bỏ qua kích thước khổ tôn nguyên liệu (1000x2000, 1500x3000, 1220x2440...) trên tờ tổ phôi
            if _is_stock_plate_dim(rec, d):
                suppressed_handles.add(dh)
                continue
            if dh in conflict_blocked_handles:
                suppressed_handles.add(dh)
                continue
            # Kích thước mà AI đã xác định đúng là đặc trưng được yêu cầu (theo tên) thì không bị chặn theo hình chiếu
            in_focus = any(str(dh).upper() in hs for hs in understanding_focus.values())
            if blocked_view_ids and not in_focus:
                vid_d_chk = _resolve_dim_view_id(rec, d)
                if vid_d_chk and vid_d_chk in blocked_view_ids:
                    suppressed_handles.add(dh)
                    continue
            is_nesting_sheet = _is_nesting_or_stock_sheet(rec)
            explicit_target_hit = any(abs(d["measurement"] - float(bt["old"])) <= 0.6 for bt in explicit_req_pairs)
            if is_nesting_sheet and not explicit_target_hit and (
                abs(d["measurement"] - 1000.0) <= 0.5
                or abs(d["measurement"] - 2000.0) <= 0.5
                or abs(d["measurement"] - 1200.0) <= 0.5
                or abs(d["measurement"] - 1500.0) <= 0.5
                or abs(d["measurement"] - 3000.0) <= 0.5
            ):
                continue

            rc = _find_ring_center_for_dim(rec, d)
            req_norm_loc = _norm_vn(request_text or "")
            matched_rule = None
            for r in all_rules:
                tol = 0.8 if r["old"] >= 80.0 else 0.3
                if abs(d["measurement"] - r["old"]) > tol:
                    continue
                # Số đo trong dung sai nhưng bản vẽ GHI số khác hẳn (đo 200.63, ghi 211.8): người dùng nói "200" không phải
                # kích thước này. Chỉ áp cho số người dùng nêu rõ; kích thước ghi đúng số (kể cả làm tròn) vẫn khớp.
                sn = d.get("shown_nums")
                if (sn and abs(d["measurement"] - r["old"]) > 0.05
                        and any(abs(float(bt["old"]) - r["old"]) <= 1e-6 for bt in explicit_req_pairs)
                        and not any(abs(x - r["old"]) <= 0.06 for x in sn)):
                    continue
                if r["role"] in ("thickness", "width") and r["old"] < 120.0:
                    if d["is_circular"] or _is_isolated_unrelated_detail(rec, d, r["old"]):
                        suppressed_handles.add(dh)
                        continue
                # Khi user chỉ rõ "chiều cao phủ bì từ X thành Y" (hoặc "chiều ngang phủ bì"), không kéo nhầm kích thước trùng số X nằm ở phương vuông góc
                if r["old"] < 30.0:
                    old_tok_r = f"{float(r['old']):g}"
                    if re.search(rf"chieu\s*cao\s*phu\s*bi[^,;]*\b{re.escape(old_tok_r)}\b", req_norm_loc) and d.get("orientation") == "Horizontal":
                        continue
                    if re.search(rf"chieu\s*ngang\s*phu\s*bi[^,;]*\b{re.escape(old_tok_r)}\b", req_norm_loc) and d.get("orientation") == "Vertical":
                        continue
                if r["role"] in ("outer_radius",) and d["orientation"] != "Radial":
                    continue
                if r["role"] in ("outer_diameter", "concentric_companion"):
                    if not (d["is_circular"] or rc is not None):
                        continue
                    if rc is None and sheet_is_center_post:
                        # Dim tổng OD ở mặt đứng lắp ghép được xử lý riêng sau 2 half_span (explicit_delta = delta_t)
                        suppressed_handles.add(dh)
                        continue
                if r["role"] in ("length",) and rc is None and sheet_is_center_post and any(k in rec["name_norm"] for k in ("khung", "cum")):
                    # Trên mặt đứng lắp ghép có 2 nửa half_span (481.5), không kéo dim dài tổng 988 kiểu tuyến tính ở mặt bằng
                    suppressed_handles.add(dh)
                    continue
                matched_rule = r
                break

            if not matched_rule:
                continue

            if rc is not None:
                ring_dims_for_sheet.append((d, matched_rule, rc))
                sheet_has_concentric_dims = True
                radial_center_on_sheet = rc
            else:
                linear_dims_for_sheet.append((d, matched_rule))

        # Kiểm tra xem tờ là chi tiết nửa-vành cung quạt (chỉ có bán kính ngoài, vd Vòng La R519 -> R430)
        if ring_dims_for_sheet:
            # Gom các đối tượng thuộc cụm phóng đại detail callout nhỏ (như lỗ vít 3/Ø5/Ø10) để không kéo nhầm vào concentric radial
            detail_skip_handles = set()
            for v in rec["views"]:
                vbb = v.get("bounding_box") or {}
                vmn, vmx = vbb.get("min") or [0, 0], vbb.get("max") or [0, 0]
                vw, vh = float(vmx[0]) - float(vmn[0]), float(vmx[1]) - float(vmn[1])
                if bool(v.get("is_detail_callout")) or (vw < 110.0 and vh < 110.0 and len(rec["views"]) > 1):
                    for eh in rec["view_scope_map"].get(str(v.get("view_id") or ""), []):
                        detail_skip_handles.add(eh)
            # Bổ sung quét nhanh các cụm Dim detail (<45mm ở khoảng cách xa vành chính) xung quanh lỗ vít nhỏ trên tờ
            for td in rec["dims"]:
                if td["measurement"] <= 15.0 and td["handle"] in rec["dim_to_cluster"]:
                    cl_in = rec["dim_to_cluster"][td["handle"]]
                    cbb = cl_in.get("cluster_bbox") or {}
                    cmn, cmx = cbb.get("min") or [0, 0], cbb.get("max") or [0, 0]
                    if (float(cmx[0]) - float(cmn[0])) < 90.0 and (float(cmx[1]) - float(cmn[1])) < 90.0:
                        for eh in cl_in.get("entity_handles", []):
                            detail_skip_handles.add(eh)

            # Sắp xếp Inner -> Outer để đảm bảo không cộng dồn và khớp với ConcentricBatchState
            ring_dims_for_sheet.sort(key=lambda pair: pair[0]["measurement"])
            has_inner_and_outer = len(ring_dims_for_sheet) >= 2
            max_ring_r = max((d["measurement"] if d["orientation"] == "Radial" else d["measurement"] * 0.5) for d, _, _ in ring_dims_for_sheet)
            dxf_ring_supplements: Dict[Tuple[float, float], List[str]] = {}
            for d, r, rc in ring_dims_for_sheet:
                dh = d["handle"]
                if dh in processed_handles:
                    continue
                processed_handles.add(dh)
                scope = _collect_scope_handles(rec, d, use_all_linear_views=False)
                if not scope and rec["view_scope_map"]:
                    scope = [eh for lst in rec["view_scope_map"].values() for eh in lst]
                rc_k = (round(rc[0], 1), round(rc[1], 1))
                if rc_k not in dxf_ring_supplements:
                    dxf_ring_supplements[rc_k] = _collect_dxf_ring_entities(rc[0], rc[1], max_ring_r, skip_handles=detail_skip_handles)
                ex = existing_by_handle.get(dh, {})
                merged_ring_scope = [eh for eh in dict.fromkeys(list(ex.get("scope_entity_handles") or scope) + dxf_ring_supplements[rc_k]) if eh not in detail_skip_handles]
                item: Dict[str, Any] = {
                    "target_dim_handle": dh,
                    "new_measurement": round(float(r["new"]), 3),
                    "anchor_mode": "center",
                    "concentric_center": [round(rc[0], 3), round(rc[1], 3)],
                    "scope_entity_handles": _filter_scope_handles(rec, merged_ring_scope),
                    "symmetric": True,
                    "cut_zone_tolerance": 3.0,
                }
                if thick_tr and r["role"] == "outer_radius" and not has_inner_and_outer:
                    item["target_ring_thickness"] = round(float(thick_tr["new"]), 3)
                new_edits.append(item)
                extra_dim_meta[dh] = {"handle": dh, "measurement": round(d["measurement"], 2), "orientation": d["orientation"]}
                extra_dim_to_sheet[dh] = sh

            # Đồng bộ hình chiếu đứng/cạnh nằm dưới (hoặc trên) vành tròn trên cùng tờ (vd dải 1038->860 trên 40403B/40403C)
            outer_ring_pair = max(
                ring_dims_for_sheet,
                key=lambda pair: (pair[0]["measurement"] if pair[0]["orientation"] == "Radial" else pair[0]["measurement"] * 0.5),
            )
            od_rule_ring = outer_ring_pair[1]
            rc_ring = outer_ring_pair[2]
            if od_rule_ring and abs(float(od_rule_ring["delta"])) >= 1.0:
                old_od_val = float(od_rule_ring["old"]) * (2.0 if od_rule_ring["role"] == "outer_radius" else 1.0)
                new_od_val = float(od_rule_ring["new"]) * (2.0 if od_rule_ring["role"] == "outer_radius" else 1.0)
                half_od_delta = (new_od_val - old_od_val) * 0.5
                sbb_r = rec["bbox"]
                sh_h_r = sbb_r[3] - sbb_r[1]
                ring_bot_y = rc_ring[1] - old_od_val * 0.5 - 20.0
                title_top_y = _sheet_title_cutoff_y(rec, msp)
                strip_boxes: List[Tuple[float, float, float, float]] = []
                for ent_s in msp:
                    if ent_s.dxftype() not in ("LINE", "LWPOLYLINE"):
                        continue
                    ebb_s = _dxf_entity_bbox(ent_s, doc=doc)
                    if not ebb_s:
                        continue
                    bw_s, bh_s = ebb_s[2] - ebb_s[0], ebb_s[3] - ebb_s[1]
                    cy_s = (ebb_s[1] + ebb_s[3]) * 0.5
                    if (
                        ebb_s[0] >= sbb_r[0] + 60.0
                        and ebb_s[2] <= sbb_r[2] - 60.0
                        and title_top_y <= cy_s <= ring_bot_y
                        and abs(bw_s - old_od_val) <= 3.5
                        and bh_s <= 40.0
                    ):
                        strip_boxes.append(ebb_s)
                if strip_boxes:
                    s_minx = min(b[0] for b in strip_boxes)
                    s_maxx = max(b[2] for b in strip_boxes)
                    s_miny = min(b[1] for b in strip_boxes)
                    s_maxy = max(b[3] for b in strip_boxes)
                    s_cx = (s_minx + s_maxx) * 0.5
                    band_handles: List[str] = []
                    for ent_b in msp:
                        tp_b = ent_b.dxftype()
                        if tp_b not in ("LINE", "LWPOLYLINE", "CIRCLE", "ARC", "DIMENSION"):
                            continue
                        ebb_b = _dxf_entity_bbox(ent_b, doc=doc)
                        if not ebb_b:
                            continue
                        if (
                            ebb_b[0] >= s_minx - 180.0
                            and ebb_b[2] <= s_maxx + 120.0
                            and ebb_b[1] >= max(title_top_y, s_miny - 45.0)
                            and ebb_b[3] <= min(ring_bot_y, s_maxy + 70.0)
                            and (ebb_b[2] - ebb_b[0]) <= old_od_val * 1.15
                            and (ebb_b[3] - ebb_b[1]) <= 120.0
                        ):
                            hb = str(ent_b.dxf.handle).upper()
                            if hb not in detail_skip_handles:
                                band_handles.append(hb)
                                if tp_b == "DIMENSION" and hb not in extra_refresh_dims:
                                    extra_refresh_dims.append(hb)
                    if band_handles:
                        extra_stretches.append(
                            {
                                "crossing_min": [round(s_minx - 180.0, 3), round(s_miny - 45.0, 3)],
                                "crossing_max": [round(s_cx - 5.0, 3), round(s_maxy + 70.0, 3)],
                                "displacement": [round(-half_od_delta, 3), 0.0],
                                "target_handles": band_handles,
                            }
                        )
                        extra_stretches.append(
                            {
                                "crossing_min": [round(s_cx + 5.0, 3), round(s_miny - 45.0, 3)],
                                "crossing_max": [round(s_maxx + 120.0, 3), round(s_maxy + 70.0, 3)],
                                "displacement": [round(half_od_delta, 3), 0.0],
                                "target_handles": band_handles,
                            }
                        )

        if linear_dims_for_sheet:
            # Lọc các dim thẳng trùng lặp chính xác (collinear cùng tọa độ đo và cùng giá trị)
            linear_dedup: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
            seen_span_keys = set()
            crossbar_ring_thick_handles = set()
            for d, r in linear_dims_for_sheet:
                dh = d["handle"]
                # Lọc theo chi tiết được yêu cầu TRƯỚC khi khử trùng: nếu không, kích thước trùng khoảng đo của chi tiết
                # khác có thể chiếm chỗ rồi bị loại, làm mất luôn kích thước đúng
                if _outside_focus(dh, d.get("measurement")):
                    suppressed_handles.add(dh)
                    continue
                # Phân biệt Dim bề dày thành vòng (radial wall, r1 != r2) vs Dim bản rộng thanh giằng ngang (vuông góc, r1 == r2 đối xứng qua tâm Y)
                if r["role"] in ("thickness", "width") and radial_center_on_sheet is not None:
                    dmid = d["mid"]
                    dist_c = ((dmid[0] - radial_center_on_sheet[0]) ** 2 + (dmid[1] - radial_center_on_sheet[1]) ** 2) ** 0.5
                    r1_rc = ((d["p1"][0] - radial_center_on_sheet[0]) ** 2 + (d["p1"][1] - radial_center_on_sheet[1]) ** 2) ** 0.5
                    r2_rc = ((d["p2"][0] - radial_center_on_sheet[0]) ** 2 + (d["p2"][1] - radial_center_on_sheet[1]) ** 2) ** 0.5
                    is_perp_crossbar = (d["orientation"] == "Vertical" and abs(r1_rc - r2_rc) <= 5.0 and abs((d["p1"][1] - radial_center_on_sheet[1]) + (d["p2"][1] - radial_center_on_sheet[1])) <= 4.0)
                    outer_r = (span_tr["old"] * 0.5 + thick_tr["old"]) if (span_tr and thick_tr) else 600.0
                    if dist_c <= outer_r + 35.0:
                        if is_perp_crossbar and not sheet_is_center_post:
                            crossbar_ring_thick_handles.add(dh)
                        else:
                            suppressed_handles.add(dh)
                            continue
                # Kiểm tra tránh chạy 2 dim 25mm trùng nhau trên cùng 1 chân (vd 3F399E & 3F3942)
                min_ax = round(min(d["p1"][0], d["p2"][0]) if d["orientation"] == "Horizontal" else min(d["p1"][1], d["p2"][1]), 1)
                max_ax = round(max(d["p1"][0], d["p2"][0]) if d["orientation"] == "Horizontal" else max(d["p1"][1], d["p2"][1]), 1)
                skey = (d["orientation"], min_ax, max_ax, round(r["old"], 1))
                if skey in seen_span_keys:
                    suppressed_handles.add(dh)
                    continue
                seen_span_keys.add(skey)
                linear_dedup.append((d, r))

            # Nếu mặt đứng có 2 nửa half_span (481.5->385) + thanh giữa t_old->t_new: sắp xếp thickness -> half_span -> center_split -> height
            has_center_post_layout = len([x for x in linear_dedup if x[1]["role"] == "half_span"]) >= 2
            side_x_mid = None
            if has_center_post_layout:
                half_list = [x[0] for x in linear_dedup if x[1]["role"] == "half_span"]
                side_x_mid = sum(d["mid"][0] for d in half_list) / len(half_list)

            def _lin_order(pair: Tuple[Dict[str, Any], Dict[str, Any]]) -> Tuple[int, float]:
                rl = pair[1]["role"]
                if rl in ("thickness", "width"):
                    return (0, pair[0]["measurement"])
                if rl == "half_span":
                    return (1, pair[0]["measurement"])
                return (2, -pair[0]["measurement"])

            linear_dedup.sort(key=_lin_order)
            # Chỉ bật disable_island_filter khi tờ KHÔNG có vòng tròn/cung lớn đồng tâm (bỏ qua vòng tròn callout nhỏ < 120mm)
            has_large_sheet_curves = any(cr >= 120.0 for _, _, cr, _ in rec["curves"])
            pure_linear_sheet = not sheet_has_concentric_dims and not has_large_sheet_curves
            center_post_split_dims: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
            chain_lo_anchor = _coherent_chain_anchor_modes(rec, linear_dedup, anchor_overrides)
            locked_beyond = _locked_components_beyond_chain(
                rec, doc, linear_dedup, chain_lo_anchor, {str(x[0]["handle"]).upper() for x in linear_dedup}
            )
            locked_growth: Dict[float, float] = {}
            aligned_sibling_scope = _aligned_projection_sibling_scope(
                rec, linear_dedup, chain_lo_anchor, conflict_blocked_handles
            )
            if aligned_sibling_scope and rec.get("_blocked_only_handles"):
                # Hình chiếu cùng chi tiết (khớp hình học) không được để Vision AI chặn
                sib_all = {str(h).upper() for hs in aligned_sibling_scope.values() for h in hs}
                rec["_blocked_only_handles"] = set(rec["_blocked_only_handles"]) - sib_all

            for d, r in linear_dedup:
                dh = d["handle"]
                if dh in processed_handles:
                    continue
                if has_center_post_layout and side_x_mid is not None and d["orientation"] == "Horizontal" and r["role"] in ("thickness", "width"):
                    d1 = abs(d["p1"][0] - side_x_mid)
                    d2 = abs(d["p2"][0] - side_x_mid)
                    # Dim bề dày thanh đứng chính giữa (vd 3F399D) chạy CUỐI CÙNG sau 2 half_span để tách đều -2.5/+2.5 giữ trọn cụm giữa
                    if abs(d1 - d2) <= 2.5:
                        center_post_split_dims.append((d, r))
                        continue
                processed_handles.add(dh)
                vid_self = ((rec["dim_to_cluster"].get(dh) or {}).get("view") or {}).get("view_id")
                edited_vids_cur = set()
                if d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular"):
                    for d_o, _ in linear_dedup:
                        if d_o["handle"] == dh or d_o["orientation"] != d["orientation"]:
                            continue
                        vid_o = ((rec["dim_to_cluster"].get(d_o["handle"]) or {}).get("view") or {}).get("view_id")
                        if vid_o and str(vid_o) != str(vid_self or ""):
                            edited_vids_cur.add(str(vid_o))
                use_all_lin_cur = pure_linear_sheet and (dh not in anchor_overrides)
                scope = _collect_scope_handles(
                    rec,
                    d,
                    use_all_linear_views=use_all_lin_cur,
                    merge_side_views=has_center_post_layout,
                    excluded_view_ids=edited_vids_cur | blocked_view_ids,
                )
                if dh in locked_beyond and dh not in anchor_overrides:
                    attached_lock = _attached_part_handles(rec, doc, scope, dh, linear_dedup, chain_lo_anchor)
                    if attached_lock:
                        scope = [h for h in scope if str(h).upper() not in attached_lock]
                if dh in aligned_sibling_scope:
                    seen_sc = {str(h).upper() for h in scope}
                    scope = list(scope) + [h for h in aligned_sibling_scope[dh] if str(h).upper() not in seen_sc]
                anchor_mode = anchor_overrides[dh]["anchor_mode"] if dh in anchor_overrides else chain_lo_anchor.get(dh, "center")
                anchor_pt = None
                cut_tol = 3.0
                moving_limit_cur: Optional[float] = None
                if dh in locked_beyond and dh not in anchor_overrides:
                    # Điểm nằm trên đầu chuỗi hiện tại (đã cộng phần giãn của các đoạn sửa trước) thì đứng yên;
                    # mặt tiếp xúc ngay tại đầu chuỗi vẫn đi theo => bộ phận khóa co bậc đáy, không chồng nét.
                    lim_world = locked_beyond[dh] + locked_growth.get(locked_beyond[dh], 0.0) + 0.1
                    ax_lk = 0 if d["orientation"] == "Horizontal" else 1
                    # Solver so giới hạn theo hình chiếu lên trục p1->p2: trục ngược chiều tọa độ thì đổi dấu
                    moving_limit_cur = round(-lim_world if float(d["p1"][ax_lk]) > float(d["p2"][ax_lk]) else lim_world, 3)
                    locked_growth[locked_beyond[dh]] = locked_growth.get(locked_beyond[dh], 0.0) + float(r["delta"])
                dis_isl = use_all_lin_cur
                if dh in anchor_overrides:
                    ov_inf = anchor_overrides[dh]
                    p_span = ov_inf.get("protected_parent_span") or []
                    s_span = ov_inf.get("seg_span") or []
                    inw_ax = 1 if ov_inf.get("inward_axis") == "Vertical" else 0
                    anc_lo = bool(ov_inf.get("anchor_at_lo", True))
                    if len(p_span) >= 2 and len(s_span) >= 2:
                        # Giữ nguyên các đối tượng thuộc view hiện tại trong scope để DimensionAnchorBinder neo chính xác 0.0mm
                        # vào đúng thực thể tĩnh xung quanh; đặt mặt cắt sát mép vách cần dịch (0.55mm) để không chạm chốt/lỗ giữa khe.
                        span_s = max(0.5, abs(float(s_span[1]) - float(s_span[0])))
                        off_inw = min(0.55, span_s * 0.42)
                        lim_ax_val = round(float(s_span[1]) + 0.4, 3) if anc_lo else round(float(s_span[0]) - 0.4, 3)
                        cut_coord = float(s_span[1]) - off_inw if anc_lo else float(s_span[0]) + off_inw
                        cut_tol = round(min(0.22, off_inw * 0.45), 3)
                        moving_limit_cur = lim_ax_val
                        anchor_pt = [round(d["mid"][0], 3), round(cut_coord, 3)] if inw_ax == 1 else [round(cut_coord, 3), round(d["mid"][1], 3)]
                elif d.get("orientation") in ("Horizontal", "Vertical") and not d.get("is_circular"):
                    # Nếu kích thước bao bên trong có chứa các dim con không được sửa (vd 4.0, 7.0 nằm lọt trong khe 9.0),
                    # dời mặt cắt ra khe hở sát biên để không cắt ngang và làm biến dạng dim con bên trong.
                    ax_d = 0 if d["orientation"] == "Horizontal" else 1
                    d0 = min(float(d["p1"][ax_d]), float(d["p2"][ax_d]))
                    d1 = max(float(d["p1"][ax_d]), float(d["p2"][ax_d]))
                    edited_set_cur = {x[0]["handle"] for x in linear_dedup}
                    nested_spans = []
                    for nd in (rec.get("dims") or []):
                        nh = str(nd.get("handle") or "").upper()
                        if nh in edited_set_cur or nd.get("is_circular") or nd.get("orientation") != d["orientation"]:
                            continue
                        vid_nd = ((rec["dim_to_cluster"].get(nh) or {}).get("view") or {}).get("view_id")
                        if vid_self and vid_nd and str(vid_nd) != str(vid_self):
                            continue
                        nd0 = min(float(nd["p1"][ax_d]), float(nd["p2"][ax_d]))
                        nd1 = max(float(nd["p1"][ax_d]), float(nd["p2"][ax_d]))
                        if nd0 >= d0 + 0.15 and nd1 <= d1 - 0.15 and (nd1 - nd0) < (d1 - d0) - 0.3:
                            nested_spans.append((nd0, nd1))
                    if nested_spans and (d1 - d0) >= 3.0:
                        in_lo = min(s[0] for s in nested_spans)
                        in_hi = max(s[1] for s in nested_spans)
                        gap_lo = in_lo - d0
                        gap_hi = d1 - in_hi
                        if max(gap_lo, gap_hi) >= 0.45:
                            ep1_d = float(d["p1"][ax_d])
                            # Đoạn thuộc chuỗi sửa liền nhau: luôn giữ mặt dưới/trái để cả chuỗi giãn cùng một chiều
                            if dh in chain_lo_anchor and dh in locked_beyond and gap_hi >= 0.45:
                                # Chuỗi giãn lên phía trên và các bộ phận trong khe được khóa: cắt ở khe phía trên chúng,
                                # vẫn giữ chân thấp => chỉ phần trên khe đi lên, bộ phận trong khe không xê dịch
                                cut_coord = d1 - min(0.55, gap_hi * 0.5)
                                cut_tol = round(min(0.22, gap_hi * 0.35), 3)
                                anchor_mode = chain_lo_anchor[dh]
                            elif gap_lo >= gap_hi or (dh in chain_lo_anchor and gap_lo >= 0.45):
                                cut_coord = d0 + min(0.55, gap_lo * 0.5)
                                cut_tol = round(min(0.22, gap_lo * 0.35), 3)
                                anchor_mode = "xline1" if abs(ep1_d - d0) <= 0.5 else "xline2"
                            else:
                                cut_coord = d1 - min(0.55, gap_hi * 0.5)
                                cut_tol = round(min(0.22, gap_hi * 0.35), 3)
                                anchor_mode = "xline2" if abs(ep1_d - d0) <= 0.5 else "xline1"
                            anchor_pt = [round(d["mid"][0], 3), round(cut_coord, 3)] if ax_d == 1 else [round(cut_coord, 3), round(d["mid"][1], 3)]

                if dh in crossbar_ring_thick_handles and radial_center_on_sheet is not None:
                    # Lọc chỉ lấy các đoạn thanh giằng ngang nằm quanh trục tâm Y ± 25mm (không chạm vòng cung tròn ngoài)
                    rcx, rcy = radial_center_on_sheet
                    cb_scope = []
                    for ent_c in msp:
                        if ent_c.dxftype() not in ("LINE", "LWPOLYLINE"):
                            continue
                        bb_c = _dxf_entity_bbox(ent_c)
                        if not bb_c:
                            continue
                        if bb_c[0] >= rec["bbox"][0] and bb_c[2] <= rec["bbox"][2] and bb_c[1] >= rcy - 22.0 and bb_c[3] <= rcy + 22.0:
                            if (bb_c[2] - bb_c[0]) > 40.0 and (bb_c[3] - bb_c[1]) <= 35.0:
                                cb_scope.append(str(ent_c.dxf.handle).upper())
                    if cb_scope:
                        scope = cb_scope
                    cut_tol = 1.0
                    dis_isl = True
                    anchor_pt = [round(d["mid"][0], 3), round(rcy, 3)]

                if has_center_post_layout and side_x_mid is not None and d["orientation"] == "Horizontal":
                    d1 = abs(d["p1"][0] - side_x_mid)
                    d2 = abs(d["p2"][0] - side_x_mid)
                    # Chân ngoài (thickness) & nửa nhịp (half_span) luôn neo đầu gần tâm, cắt ở giữa nửa nhịp để bảo toàn chân/bản mã giữa (Ø30)
                    anchor_mode = "xline1" if d1 < d2 else "xline2"
                    if r["role"] == "half_span":
                        anchor_pt = [round(d["mid"][0], 3), round(d["mid"][1], 3)]
                        cut_tol = 3.0
                    else:
                        cut_tol = 1.5

                _emit_linear_plan_or_edit(
                    rec=rec,
                    sh=sh,
                    d=d,
                    r=r,
                    scope=scope,
                    anchor_mode=anchor_mode,
                    anchor_pt=anchor_pt,
                    cut_tol=cut_tol,
                    dis_isl=dis_isl,
                    use_all_lin=use_all_lin_cur,
                    moving_side_limit_axis=moving_limit_cur,
                )

            # Bước tách thanh giữa sau 2 half_span: ưu tiên dùng chính Dim bề dày giữa (vd 3F399D: 25->30)
            # với scope được lọc riêng cho nửa mặt đứng (dưới tâm mặt bằng nếu có) và disable_island_filter=True để tách đều toàn bộ mặt đứng.
            if has_center_post_layout and thick_tr and side_x_mid is not None:
                if center_post_split_dims:
                    for cd, cr in center_post_split_dims:
                        cdh = cd["handle"]
                        if cdh in processed_handles:
                            continue
                        processed_handles.add(cdh)
                        raw_side_scope = _collect_scope_handles(rec, cd, use_all_linear_views=False, merge_side_views=True)
                        # Nếu cùng tờ có mặt bằng tròn đồng tâm ở phía trên, lọc bỏ mọi đối tượng nằm trong dải Y của mặt bằng đó
                        side_y_top = max(d[0]["mid"][1] for d in linear_dedup if d[1]["role"] in ("half_span", "thickness")) + 80.0
                        side_only_scope: List[str] = []
                        blk_cache_sv: Dict[str, Tuple[float, float, float, float]] = {}
                        for eh in raw_side_scope:
                            eobj = doc.entitydb.get(eh)
                            if eobj is None:
                                continue
                            ebb = _dxf_entity_bbox(eobj, doc=doc, _blk_local_cache=blk_cache_sv)
                            if ebb is None:
                                side_only_scope.append(eh)
                                continue
                            # Nếu có mặt bằng tròn bên trên, chỉ lấy đối tượng nằm dưới ngưỡng Y của mặt bằng
                            if radial_center_on_sheet is not None and side_y_top < radial_center_on_sheet[1] - 120.0:
                                if ebb[1] > side_y_top:
                                    continue
                            side_only_scope.append(eh)
                        new_edits.append(
                            {
                                "target_dim_handle": cdh,
                                "new_measurement": round(float(cr["new"]), 3),
                                "anchor_mode": "center",
                                "anchor_point": [round(side_x_mid, 3), round(cd["mid"][1], 3)],
                                "scope_entity_handles": _filter_scope_handles(rec, side_only_scope or raw_side_scope),
                                "symmetric": True,
                                "cut_zone_tolerance": 1.0,
                                "disable_island_filter": True,
                            }
                        )
                        extra_dim_meta[cdh] = {"handle": cdh, "measurement": round(cd["measurement"], 2), "orientation": cd["orientation"]}
                        extra_dim_to_sheet[cdh] = sh
                else:
                    od_rule = next((r for r in all_rules if r["role"] == "outer_diameter"), None)
                    if od_rule:
                        overall_cand = next(
                            (
                                d for d in rec["dims"]
                                if d["handle"] not in processed_handles
                                and not _find_ring_center_for_dim(rec, d)
                                and d["orientation"] == "Horizontal"
                                and abs(d["measurement"] - od_rule["old"]) <= 1.5
                            ),
                            None,
                        )
                        if overall_cand is not None:
                            dh_ov = overall_cand["handle"]
                            processed_handles.add(dh_ov)
                            scope_ov = _collect_scope_handles(rec, overall_cand, use_all_linear_views=False, merge_side_views=True)
                            new_edits.append(
                                {
                                    "target_dim_handle": dh_ov,
                                    "new_measurement": round(float(od_rule["new"]), 3),
                                    "explicit_delta": round(float(thick_tr["delta"]), 3),
                                    "anchor_mode": "center",
                                    "anchor_point": [round(side_x_mid, 3), round(overall_cand["mid"][1], 3)],
                                    "scope_entity_handles": _filter_scope_handles(rec, scope_ov),
                                    "symmetric": True,
                                    "cut_zone_tolerance": 1.0,
                                }
                            )
                            extra_dim_meta[dh_ov] = {"handle": dh_ov, "measurement": round(overall_cand["measurement"], 2), "orientation": overall_cand["orientation"]}
                            extra_dim_to_sheet[dh_ov] = sh

    # Chỉ giữ lại edit AI nếu cặp (old_meas -> new_val) khớp quy tắc thực sự trong all_rules (tránh nhầm lỗ Ø35->30)
    # Đồng thời luôn bổ sung đầy đủ đối tượng view xung quanh & áp dụng tách nhánh đối xứng nếu cắt qua cụm tâm
    rec_by_dh = {d["handle"]: (rec, d) for rec in sheet_records for d in (rec.get("dims") or [])}
    for ex in existing_edits:
        dh = str(ex.get("target_dim_handle") or "").upper()
        if dh and dh not in processed_handles and dh not in suppressed_handles:
            try:
                nv = round(float(ex.get("new_measurement") or 0.0), 1)
            except Exception:
                nv = 0.0
            rec_pair = rec_by_dh.get(dh)
            if rec_pair and _is_stock_plate_dim(rec_pair[0], rec_pair[1]):
                suppressed_handles.add(dh)
                continue
            if dh in conflict_blocked_handles:
                suppressed_handles.add(dh)
                continue
            if rec_pair and blocked_view_ids:
                vid_ex_chk = _resolve_dim_view_id(rec_pair[0], rec_pair[1])
                if vid_ex_chk and vid_ex_chk in blocked_view_ids:
                    suppressed_handles.add(dh)
                    continue
            om_ex = rec_pair[1]["measurement"] if rec_pair else (dim_by_h_lookup.get(dh) or {}).get("measurement")
            matched_rule_ex = None
            if om_ex is not None:
                for r in all_rules:
                    tol_r = 0.8 if r["old"] >= 80.0 else 0.3
                    if abs(float(om_ex) - r["old"]) <= tol_r and abs(nv - r["new"]) <= 0.8:
                        matched_rule_ex = r
                        break
            if not has_explicit_req or matched_rule_ex is not None:
                if rec_pair:
                    rec_ex, dim_ex = rec_pair
                    has_large_curves_ex = any(cr >= 120.0 for _, _, cr, _ in (rec_ex.get("curves") or []))
                    pure_ex = not has_large_curves_ex
                    # Thử tách nhánh đối xứng nếu kích thước nằm trên mặt bằng có cụm tâm + 2 nhánh đối xứng
                    if matched_rule_ex is not None and not dim_ex.get("is_circular"):
                        vid_ex_self = ((rec_ex["dim_to_cluster"].get(dh) or {}).get("view") or {}).get("view_id")
                        excl_vids_ex = {
                            str(((rec_ex["dim_to_cluster"].get(d_o["handle"]) or {}).get("view") or {}).get("view_id") or "")
                            for d_o in rec_ex["dims"]
                            if d_o["handle"] != dh and d_o["handle"] in existing_by_handle and d_o["orientation"] == dim_ex["orientation"]
                        } | blocked_view_ids
                        excl_vids_ex.discard("")
                        excl_vids_ex.discard(str(vid_ex_self or ""))
                        base_v_scope = _collect_scope_handles(
                            rec_ex,
                            dim_ex,
                            use_all_linear_views=pure_ex,
                            merge_side_views=False,
                            excluded_view_ids=excl_vids_ex,
                        )
                        if pure_ex and base_v_scope:
                            merged_scope_ex = base_v_scope
                            ex = dict(ex)
                            ex["disable_island_filter"] = True
                        else:
                            merged_scope_ex = list(dict.fromkeys(list(ex.get("scope_entity_handles") or []) + base_v_scope))
                        ch_ex = plan_chain_and_pitch_for_linear_dim(
                            dim=dim_ex,
                            rule=matched_rule_ex,
                            sheet_dims=rec_ex["dims"],
                            pitch_families=pitch_families,
                            already_processed=processed_handles,
                        )
                        if ch_ex and ch_ex.get("skip_redundant_parent"):
                            processed_handles.add(dh)
                            if dh not in extra_refresh_dims:
                                extra_refresh_dims.append(dh)
                            extra_dim_verifications.append({
                                "handle": dh,
                                "before_measurement": round(float(dim_ex["measurement"]), 3),
                                "expected_measurement": round(float(matched_rule_ex["new"]), 3),
                            })
                            extra_dim_meta[dh] = {"handle": dh, "measurement": round(dim_ex["measurement"], 2), "orientation": dim_ex["orientation"]}
                            extra_dim_to_sheet[dh] = rec_ex["sheet"]
                            continue
                        if ch_ex and ch_ex.get("arm_split_edits"):
                            is_ctr_ex = any(ae.get("is_center_span") for ae in ch_ex["arm_split_edits"])
                            base_sc_ex = _filter_scope_handles(rec_ex, merged_scope_ex)
                            cleaned_arm_sc = base_sc_ex if is_ctr_ex else _strip_central_hub_entities(rec_ex, dim_ex, base_sc_ex)
                            sh_ex = rec_ex["sheet"]
                            processed_handles.add(dh)
                            for ae in ch_ex["arm_split_edits"]:
                                ad = ae["dim"]
                                adh = ad["handle"]
                                processed_handles.add(adh)
                                ap_ex = ae["anchor_point"]
                                if ae.get("is_center_span") and ad.get("orientation") in ("Horizontal", "Vertical"):
                                    ax_e = 0 if ad["orientation"] == "Horizontal" else 1
                                    safe_e = _find_safest_cut_coordinate(cleaned_arm_sc, ad, ad["mid"][ax_e])
                                    if safe_e is not None:
                                        ap_ex = [safe_e, round(ad["mid"][1], 3)] if ax_e == 0 else [round(ad["mid"][0], 3), safe_e]
                                new_edits.append(
                                    {
                                        "target_dim_handle": adh,
                                        "new_measurement": ae["new_measurement"],
                                        "anchor_mode": ae["anchor_mode"],
                                        "anchor_point": ap_ex,
                                        "scope_entity_handles": cleaned_arm_sc,
                                        "symmetric": bool(ae.get("symmetric", False)),
                                        "cut_zone_tolerance": 3.0,
                                        "disable_island_filter": True,
                                    }
                                )
                                extra_dim_meta[adh] = {"handle": adh, "measurement": round(ad["measurement"], 2), "orientation": ad["orientation"]}
                                extra_dim_to_sheet[adh] = sh_ex
                            if dh not in extra_refresh_dims:
                                extra_refresh_dims.append(dh)
                            extra_dim_verifications.append({
                                "handle": dh,
                                "before_measurement": round(float(dim_ex["measurement"]), 3),
                                "expected_measurement": round(float(matched_rule_ex["new"]), 3),
                            })
                            extra_dim_meta[dh] = {"handle": dh, "measurement": round(dim_ex["measurement"], 2), "orientation": dim_ex["orientation"]}
                            extra_dim_to_sheet[dh] = sh_ex
                            continue
                        ex = dict(ex)
                        cleaned_ex_sc = _filter_scope_handles(rec_ex, merged_scope_ex)
                        ex["scope_entity_handles"] = cleaned_ex_sc
                        if ch_ex:
                            if ch_ex.get("anchor_mode"):
                                ex["anchor_mode"] = ch_ex["anchor_mode"]
                                ex["symmetric"] = (str(ex["anchor_mode"]).lower() == "center")
                            if ch_ex.get("anchor_point") is not None:
                                ex["anchor_point"] = ch_ex["anchor_point"]
                            if ch_ex.get("explicit_delta") is not None:
                                ex["explicit_delta"] = ch_ex["explicit_delta"]
                        elif ex.get("anchor_point") is None and dim_ex.get("orientation") in ("Horizontal", "Vertical") and not dim_ex.get("is_circular"):
                            ax_ex = 0 if dim_ex["orientation"] == "Horizontal" else 1
                            safe_ex = _find_safest_cut_coordinate(cleaned_ex_sc, dim_ex, dim_ex["mid"][ax_ex])
                            if safe_ex is not None:
                                ex["anchor_point"] = [safe_ex, round(dim_ex["mid"][1], 3)] if ax_ex == 0 else [round(dim_ex["mid"][0], 3), safe_ex]
                    ex.setdefault("before_measurement", round(float(dim_ex["measurement"]), 3))
                    extra_dim_meta.setdefault(dh, {"handle": dh, "measurement": round(float(dim_ex["measurement"]), 2), "orientation": dim_ex.get("orientation", "")})
                    extra_dim_to_sheet.setdefault(dh, rec_ex["sheet"])
                else:
                    ex = dict(ex)
                    if ex.get("before_measurement") is None and om_ex is not None:
                        ex["before_measurement"] = round(float(om_ex), 3)
                    ent_fb = doc.entitydb.get(dh)
                    if ent_fb is not None and ent_fb.dxftype() == "DIMENSION":
                        if ex.get("before_measurement") is None:
                            try:
                                ex["before_measurement"] = round(float(ent_fb.get_measurement()), 3)
                            except Exception:
                                pass
                        ori_fb = ""
                        try:
                            dp2 = getattr(ent_fb.dxf, "defpoint2", None)
                            dp3 = getattr(ent_fb.dxf, "defpoint3", None)
                            if dp2 is not None and dp3 is not None:
                                ddx = abs(float(dp3.x) - float(dp2.x))
                                ddy = abs(float(dp3.y) - float(dp2.y))
                                ori_fb = "Horizontal" if ddx >= ddy else "Vertical"
                        except Exception:
                            pass
                        if dh not in extra_dim_meta and ex.get("before_measurement") is not None:
                            extra_dim_meta[dh] = {"handle": dh, "measurement": round(float(ex["before_measurement"]), 2), "orientation": ori_fb}
                        if dh not in extra_dim_to_sheet and all_sheets:
                            try:
                                pt_ref = getattr(ent_fb.dxf, "defpoint2", None) or getattr(ent_fb.dxf, "defpoint", None)
                                if pt_ref is not None:
                                    px, py = float(pt_ref.x), float(pt_ref.y)
                                    for sh_cand in all_sheets.values():
                                        sbb_c = sh_cand.get("bbox") or []
                                        if len(sbb_c) >= 4 and (sbb_c[0] - 15 <= px <= sbb_c[2] + 15 and sbb_c[1] - 15 <= py <= sbb_c[3] + 15):
                                            extra_dim_to_sheet[dh] = sh_cand
                                            break
                            except Exception:
                                pass
                new_edits.append(ex)
                processed_handles.add(dh)

    # 4.5. Khử co giãn trùng lặp trên cùng hình chiếu & cùng trục (tránh tổng chiều cao 732 và chiều cao con 727 đều kéo +18mm => +36mm)
    dim_rec_lookup = {d["handle"]: (rec["sheet"].get("id"), d) for rec in sheet_records for d in (rec.get("dims") or [])}
    # Kích thước người dùng yêu cầu trực tiếp (khớp cặp cũ -> mới trong câu) được ưu tiên giữ khi khử trùng lặp
    direct_pairs = [(float(t["old"]), float(t["new"])) for t in (base_transitions or []) if t.get("old") is not None]

    def _is_direct(ue: Dict[str, Any], d_x: Dict[str, Any]) -> bool:
        try:
            m_x, n_x = float(d_x["measurement"]), float(ue.get("new_measurement") or 0.0)
        except Exception:
            return False
        return any(abs(m_x - o) <= (0.8 if o >= 80.0 else 0.3) and abs(n_x - n) <= 0.05 for o, n in direct_pairs)
    dedup_drops: set = set()
    linear_indices: List[int] = [
        idx for idx, ue in enumerate(new_edits)
        if not ue.get("concentric_center") and ue.get("explicit_delta") is None
    ]
    for i_idx in range(len(linear_indices)):
        ia = linear_indices[i_idx]
        ea = new_edits[ia]
        ha = str(ea.get("target_dim_handle") or "").upper()
        if ha in dedup_drops or ha not in dim_rec_lookup:
            continue
        sida, da = dim_rec_lookup[ha]
        oria = da.get("orientation")
        if oria not in ("Horizontal", "Vertical"):
            continue
        ax = 0 if oria == "Horizontal" else 1
        a0, a1 = min(da["p1"][ax], da["p2"][ax]), max(da["p1"][ax], da["p2"][ax])
        span_a = max(1e-3, a1 - a0)
        delta_a = float(ea.get("new_measurement") or 0.0) - float(da["measurement"])
        sa_set = {str(x).upper() for x in (ea.get("scope_entity_handles") or [])}

        for j_idx in range(i_idx + 1, len(linear_indices)):
            ib = linear_indices[j_idx]
            eb = new_edits[ib]
            hb = str(eb.get("target_dim_handle") or "").upper()
            if hb in dedup_drops or hb not in dim_rec_lookup:
                continue
            sidb, db = dim_rec_lookup[hb]
            if sidb != sida or db.get("orientation") != oria:
                continue
            b0, b1 = min(db["p1"][ax], db["p2"][ax]), max(db["p1"][ax], db["p2"][ax])
            span_b = max(1e-3, b1 - b0)
            if min(span_a, span_b) < 0.72 * max(span_a, span_b):
                continue
            ov = min(a1, b1) - max(a0, b0)
            if ov < 0.70 * min(span_a, span_b):
                continue
            delta_b = float(eb.get("new_measurement") or 0.0) - float(db["measurement"])
            tol_delta_dup = min(1.2, max(0.25, 0.25 * max(abs(delta_a), abs(delta_b))))
            if abs(delta_a - delta_b) > tol_delta_dup or (delta_a * delta_b <= 0):
                continue
            sb_set = {str(x).upper() for x in (eb.get("scope_entity_handles") or [])}
            if sa_set and sb_set and len(sa_set & sb_set) < 0.30 * min(len(sa_set), len(sb_set)):
                continue
            # Bước lỗ của HAI DÃY lỗ khác nhau (hai chân đều ở tâm lỗ, khác cao độ): đổi bước = dời lỗ của từng dãy, dời
            # dãy này không kéo theo dãy kia — không phải kích thước trùng lặp, giữ cả hai lệnh sửa.
            if _pitch_on_hole_centers(doc, ha) and _pitch_on_hole_centers(doc, hb):
                continue
            # Giữ Dim bao ngoài lớn hơn / neo xline1-2, hạ cấp Dim con song song sang refresh + verify
            keep_a = (span_a > span_b + 0.5) or (
                abs(span_a - span_b) <= 0.5 and str(ea.get("anchor_mode", "center")).lower() != "center"
            )
            dir_a, dir_b = _is_direct(ea, da), _is_direct(eb, db)
            if dir_a != dir_b:
                keep_a = dir_a  # giữ kích thước người dùng nêu; kích thước bao ngoài suy ra sẽ đổi theo và được kiểm chứng
            drop_h, drop_exp = (hb, float(eb.get("new_measurement") or 0.0)) if keep_a else (ha, float(ea.get("new_measurement") or 0.0))
            dedup_drops.add(drop_h)
            if drop_h not in extra_refresh_dims:
                extra_refresh_dims.append(drop_h)
            extra_dim_verifications.append({
                "handle": drop_h,
                "before_measurement": round(float((dim_rec_lookup.get(drop_h) or (None, {}))[1].get("measurement") or 0.0), 3),
                "expected_measurement": round(drop_exp, 3),
            })
            if not keep_a:
                break

    # 4.5b. Khử trường hợp Dim bao ngoài (+delta) trùng cùng view/trục với cặp Dim tách đôi (+delta/2 + +delta/2)
    for ia in linear_indices:
        ea = new_edits[ia]
        ha = str(ea.get("target_dim_handle") or "").upper()
        if ha in dedup_drops or ha not in dim_rec_lookup:
            continue
        sida, da = dim_rec_lookup[ha]
        oria = da.get("orientation")
        if oria not in ("Horizontal", "Vertical"):
            continue
        ax = 0 if oria == "Horizontal" else 1
        a0, a1 = min(da["p1"][ax], da["p2"][ax]), max(da["p1"][ax], da["p2"][ax])
        delta_a = float(ea.get("new_measurement") or 0.0) - float(da["measurement"])
        sa_set = {str(x).upper() for x in (ea.get("scope_entity_handles") or [])}
        if abs(delta_a) < 1.0:
            continue
        sub_children = []
        for ib in linear_indices:
            if ib == ia:
                continue
            eb = new_edits[ib]
            hb = str(eb.get("target_dim_handle") or "").upper()
            if hb in dedup_drops or hb not in dim_rec_lookup:
                continue
            sidb, db = dim_rec_lookup[hb]
            if sidb != sida or db.get("orientation") != oria:
                continue
            b0, b1 = min(db["p1"][ax], db["p2"][ax]), max(db["p1"][ax], db["p2"][ax])
            if b0 < a0 - 3.0 or b1 > a1 + 3.0 or (b1 - b0) >= (a1 - a0) - 2.0:
                continue
            sb_set = {str(x).upper() for x in (eb.get("scope_entity_handles") or [])}
            if sa_set and sb_set and len(sa_set & sb_set) < 0.25 * min(len(sa_set), len(sb_set)):
                continue
            delta_b = float(eb.get("new_measurement") or 0.0) - float(db["measurement"])
            if delta_a * delta_b > 0 and abs(delta_b) < abs(delta_a) - 0.5:
                sub_children.append((hb, delta_b))
        tol_sum_split = min(1.5, max(0.35, 0.25 * abs(delta_a)))
        if len(sub_children) >= 2 and abs(sum(d_b for _, d_b in sub_children) - delta_a) <= tol_sum_split:
            dedup_drops.add(ha)
            if ha not in extra_refresh_dims:
                extra_refresh_dims.append(ha)
            extra_dim_verifications.append({
                "handle": ha,
                "before_measurement": round(float(da.get("measurement") or 0.0), 3),
                "expected_measurement": round(float(ea.get("new_measurement") or 0.0), 3),
            })

    if dedup_drops:
        new_edits = [ue for ue in new_edits if str(ue.get("target_dim_handle") or "").upper() not in dedup_drops]

    if understanding_focus:
        def _ue_old(ue: Dict[str, Any]) -> Optional[float]:
            try:
                return _shown_measurement(doc, doc.entitydb[str(ue.get("target_dim_handle") or "").upper()])
            except Exception:
                return None
        _focus_delta: Dict[float, float] = {}
        for _r in all_rules:
            try:
                _focus_delta.setdefault(round(float(_r["old"]), 3), float(_r["new"]) - float(_r["old"]))
            except Exception:
                pass

        def _ue_outside(ue: Dict[str, Any]) -> bool:
            mv = _ue_old(ue)
            if mv is None:
                return False
            dl = next((dv for ov, dv in _focus_delta.items() if abs(mv - ov) <= (0.8 if ov >= 80.0 else 0.3)), None)
            return _outside_focus(ue.get("target_dim_handle"), mv, ue.get("new_measurement"), dl)

        new_edits = [ue for ue in new_edits if not _ue_outside(ue)]
    edit_batch["universal_dimension_edits"] = new_edits
    if extra_stretches:
        edit_batch["stretches"] = extra_stretches
    if extra_refresh_dims:
        edit_batch["dimension_handles_to_refresh"] = extra_refresh_dims
    if extra_dim_verifications:
        edit_batch["dimension_verifications"] = extra_dim_verifications

    # 5. Đồng bộ toàn bộ TEXT, MTEXT, ATTRIB, ACAD_TABLE và Dimension Text-Override 3D trong các tờ active
    edited_sheet_names = {str(extra_dim_to_sheet[dh].get("name") or "") for dh in extra_dim_to_sheet}
    for dh in processed_handles:
        if dh in dim_handle_to_sheet and dim_handle_to_sheet[dh].get("name"):
            edited_sheet_names.add(str(dim_handle_to_sheet[dh]["name"]))

    text_updates, extra_txt_to_sheet = _synchronize_all_drawing_texts(
        doc=doc,
        msp=msp,
        sheet_records=sheet_records,
        all_rules=all_rules,
        thick_tr=thick_tr,
        existing_text_updates=edit_batch.get("text_updates") or [],
        edited_sheet_names=edited_sheet_names,
        is_part_scoped=is_part_scoped,
        all_sheet_list=sheet_list,
    )
    # Chốt chặn cuối: số ghi DIMENSION do hình học quyết định (AutoCAD tự tính lại). Lệnh ép chữ lên một DIMENSION chỉ
    # được giữ khi chữ cũ khớp đúng chữ đang ghi trên bản vẽ (vd ghi chú dung sai "755{\H0.7x;\S+0.5^ ;}" cần cập nhật);
    # lệnh bịa chữ cũ (vd "9.0" trong khi kích thước không có chữ ghi đè) bị bỏ, nếu không kích thước không đổi hình học
    # vẫn bị ghi số mới.
    def _bogus_dimension_label(t: Dict[str, Any]) -> bool:
        try:
            ent = doc.entitydb.get(str(t.get("handle") or "").upper())
        except Exception:
            return False
        if ent is None or ent.dxftype() != "DIMENSION":
            return False
        cur = str(ent.dxf.get("text", "") or "")
        return (not cur.strip()) or cur.strip() != str(t.get("old_text") or "").strip()
    edit_batch["text_updates"] = [t for t in text_updates if not _bogus_dimension_label(t)]

    # 6. Đồng bộ hình chiếu 3D Isometric (không làm méo góc/thanh giằng) trên tất cả các tờ liên quan
    iso_stretches = _plan_isometric_stretches_across_sheets(
        doc=doc,
        msp=msp,
        sheet_records=sheet_records,
        all_rules=all_rules,
        edit_batch=edit_batch,
        extra_dim_to_sheet=extra_dim_to_sheet,
        extra_txt_to_sheet=extra_txt_to_sheet,
        request_text=request_text or "",
    )
    if iso_stretches:
        edit_batch["isometric_stretches"] = iso_stretches

    # 7. Đồng bộ hình chiếu Isometric dạng Block & bản cắt laser lồng khối (nesting blocks *U...)
    blk_deforms, nest_grids, nest_txt_updates, extra_blk_to_sheet = _plan_block_and_nesting_edits(
        doc=doc,
        msp=msp,
        sheet_records=sheet_records,
        all_rules=all_rules,
        edit_batch=edit_batch,
        extra_dim_to_sheet=extra_dim_to_sheet,
        extra_txt_to_sheet=extra_txt_to_sheet,
    )
    if blk_deforms:
        edit_batch["block_deformations"] = blk_deforms
    if nest_grids:
        edit_batch["nesting_grids"] = nest_grids
    if nest_txt_updates:
        tu_list = list(edit_batch.get("text_updates") or [])
        seen_tu_keys = {(str(x.get("handle") or "").upper(), str(x.get("old_text") or "")) for x in tu_list}
        for ntu, nsh in nest_txt_updates:
            nk = (str(ntu.get("handle") or "").upper(), str(ntu.get("old_text") or ""))
            if nk not in seen_tu_keys:
                seen_tu_keys.add(nk)
                tu_list.append(ntu)
            if nsh and nk[0] not in extra_txt_to_sheet:
                extra_txt_to_sheet[nk[0]] = nsh
        edit_batch["text_updates"] = tu_list
    if extra_blk_to_sheet:
        extra_txt_to_sheet.update({k: v for k, v in extra_blk_to_sheet.items() if k not in extra_txt_to_sheet})

    # Cập nhật số lượng edit thực tế cho từng thành phần trong product_analysis
    if product_analysis and product_analysis.get("components"):
        edited_dim_vids: Dict[str, int] = {}
        stretched_handles_all: Set[str] = set()
        for ue in edit_batch.get("universal_dimension_edits") or []:
            uh = str(ue.get("target_dim_handle") or "").upper()
            stretched_handles_all.update(str(sh_e).upper() for sh_e in (ue.get("scope_entity_handles") or []) if sh_e)
            for rec in sheet_records:
                d_match = next((dd for dd in rec.get("dims") or [] if dd["handle"] == uh), None)
                if d_match:
                    v_id_u = _resolve_dim_view_id(rec, d_match)
                    if v_id_u:
                        edited_dim_vids[v_id_u] = edited_dim_vids.get(v_id_u, 0) + 1
                    break
        view_touched_by_scope: Set[str] = set()
        for rec in sheet_records:
            for vid_s, vhandles_s in (rec.get("view_scope_map") or {}).items():
                if {str(x).upper() for x in vhandles_s} & stretched_handles_all:
                    view_touched_by_scope.add(str(vid_s))
        for comp in product_analysis["components"]:
            vids_c = [str(v) for v in (comp.get("view_ids") or [])]
            if vids_c:
                cnt_c = sum(edited_dim_vids.get(v, 0) for v in vids_c)
                if cnt_c == 0 and (set(vids_c) & view_touched_by_scope):
                    cnt_c = 1
                comp["edit_count"] = cnt_c

    if blocked_view_ids:
        all_blocked_ent_handles: Set[str] = set()
        for rec in sheet_records:
            all_blocked_ent_handles.update(rec.get("_blocked_only_handles") or set())
        if all_blocked_ent_handles and edit_batch.get("isometric_stretches"):
            kept_iso = []
            for iso in edit_batch["isometric_stretches"]:
                rem_t = [h for h in (iso.get("target_handles") or []) if str(h).upper() not in all_blocked_ent_handles]
                if rem_t:
                    iso = dict(iso)
                    iso["target_handles"] = rem_t
                    kept_iso.append(iso)
            edit_batch["isometric_stretches"] = kept_iso

    if conflict_blocked_handles and not edit_batch.get("universal_dimension_edits") and not edit_batch.get("stretches"):
        edit_batch["text_updates"] = []
        edit_batch["isometric_stretches"] = []
        edit_batch["block_deformations"] = []
        edit_batch["nesting_grids"] = []

    try:
        _drop_edits_in_reference_tables(doc, edit_batch)
    except Exception as rt_err:
        logger.warning("Reference-table guard skipped: %s", rt_err)
    try:
        _drop_value_mismatched_edits(doc, edit_batch, request_text)
    except Exception as vm_err:
        logger.warning("Value-mismatch guard skipped: %s", vm_err)
    try:
        _plan_unhandled_focus_pairs(doc, edit_batch, request_text, understanding_focus)
    except Exception as up_err:
        logger.warning("Unhandled-pair planning skipped: %s", up_err)
    try:
        _label_only_dims_to_stretches(doc, edit_batch)
    except Exception as lo_err:
        logger.warning("Label-only dimension guard skipped: %s", lo_err)
    try:
        dim_part_map: Dict[str, Tuple[str, str]] = {}
        try:
            from backend.services.drawing_understanding_service import ready_understanding as _ru_sh
            for d_u in (_ru_sh(document_id) or {}).get("dimensions") or []:
                if d_u.get("handle") and d_u.get("part"):
                    dim_part_map[str(d_u["handle"]).upper()] = (str(d_u["part"]), str(d_u.get("feature") or ""))
        except Exception:
            dim_part_map = {}
        _sync_dimension_shadow_texts(doc, msp, edit_batch, dim_part_map)
    except Exception as sh_err:
        logger.warning("Dimension shadow-text sync skipped: %s", sh_err)
    try:
        _fill_empty_scopes(doc, msp, edit_batch)
    except Exception as fs_err:
        logger.warning("Empty-scope fill skipped: %s", fs_err)
    try:
        _complete_scope_in_envelope(doc, msp, edit_batch)
    except Exception as cs_err:
        logger.warning("Scope completion skipped: %s", cs_err)
    try:
        _anchor_shared_edges(doc, msp, edit_batch, understanding_focus)
    except Exception as anc_err:
        logger.warning("Shared-edge anchoring skipped: %s", anc_err)
    try:
        _anchor_from_request_wording(doc, msp, edit_batch, understanding_focus, request_text)
    except Exception as wa_err:
        logger.warning("Wording-based anchoring skipped: %s", wa_err)
    try:
        _restrict_inner_feature_scopes(doc, msp, edit_batch)
    except Exception as inr_err:
        logger.warning("Inner-feature scope restriction skipped: %s", inr_err)
    try:
        _drop_unfocused_derived_edits(edit_batch, sheet_records, understanding_focus, document_id, doc=doc)
    except Exception as dud_err:
        logger.warning("Unfocused derived-edit filter skipped: %s", dud_err)
    try:
        _retarget_to_focus_dims(doc, edit_batch, sheet_records, understanding_focus, _resolve_dim_view_id)
    except Exception as rt_err:
        logger.warning("Focus retarget pass skipped: %s", rt_err)
    try:
        # Các bước khoanh vùng / chuyển đích phía trên có thể để lại lệnh kéo không có hình: điền lại lần cuối
        _fill_empty_scopes(doc, msp, edit_batch)
    except Exception as fs_err2:
        logger.warning("Final empty-scope fill skipped: %s", fs_err2)
    try:
        _attach_end_parts(doc, msp, edit_batch)
    except Exception as ep_err:
        logger.warning("End-part attach skipped: %s", ep_err)
    try:
        # Mọi lệnh kéo (kể cả lệnh lan sang tờ khác / hình trích tỉ lệ 5:1, 8:1): không được kéo hình chiếu khác tỉ lệ
        # nằm chung vùng (hình trích 8:1 kéo 40 -> 44 làm tấm ở hình 1:1 cạnh đó tụt 2 mm).
        rec_of_dim = _recs_by_dim(sheet_records)
        for ue_sc in edit_batch.get("universal_dimension_edits") or []:
            sc_h = str(ue_sc.get("target_dim_handle") or "")
            sc_in = [str(x).upper() for x in (ue_sc.get("scope_entity_handles") or [])]
            if sc_h and len(sc_in) >= 4:
                ue_sc["scope_entity_handles"] = _drop_isometric_clusters(
                    doc, sc_h, _drop_neighbour_frame_lines(doc, rec_of_dim.get(sc_h.upper()), _keep_inside_detail_circle(doc, sc_h, _drop_other_scale_clusters(doc, sc_h, sc_in))))
    except Exception as sc_err:
        logger.warning("Final scale-cluster scope pass skipped: %s", sc_err)
    try:
        _apply_override_ratio(doc, edit_batch)
    except Exception as ov_err:
        logger.warning("Hand-typed label conversion skipped: %s", ov_err)
    try:
        for ue_fc in edit_batch.get("universal_dimension_edits") or []:
            # Kéo một phía (một chân cố định) chưa có chỗ cắt: cắt ở khoảng trống giữa hai chân, không sát chân cố định
            if (str(ue_fc.get("anchor_mode") or "").lower() in ("xline1", "xline2")
                    and ue_fc.get("moving_side_limit_axis") is None and ue_fc.get("explicit_delta") is None):
                sp_fc = _dim_axis_span(doc, str(ue_fc.get("target_dim_handle") or ""))
                if sp_fc is None:
                    continue
                ap_fc = ue_fc.get("anchor_point")
                # Chỗ cắt sát chân kích thước (vd 0.6 mm dưới mép trên của khung cao 724) chỉ cắt qua tấm mép: cả thân
                # bị đẩy nguyên khối chồng lên mép, kích thước không đổi được -> chọn lại ở khoảng trống thật bên trong.
                near_foot = bool(ap_fc) and min(abs(float(ap_fc[sp_fc[0]]) - sp_fc[1]),
                                                abs(float(ap_fc[sp_fc[0]]) - sp_fc[2])) < max(1.5, 0.02 * (sp_fc[2] - sp_fc[1]))
                if not ap_fc or near_foot:
                    new_ap = _free_cut_point(doc, ue_fc, sp_fc)
                    if new_ap or not ap_fc:
                        ue_fc["anchor_point"] = new_ap
    except Exception as fc_err:
        logger.warning("Free-gap cut placement skipped: %s", fc_err)
    try:
        _drop_redundant_total_edits(doc, edit_batch, understanding_focus)
    except Exception as rte_err:
        logger.warning("Redundant total-edit filter skipped: %s", rte_err)
    try:
        _cut_inside_verified_inner_spans(doc, edit_batch)
    except Exception as cin_err:
        logger.warning("Inner-span cut placement skipped: %s", cin_err)
    try:
        _cover_missed_focus_dims(doc, edit_batch, sheet_records, understanding_focus, _resolve_dim_view_id)
    except Exception as cov_err:
        logger.warning("Focus coverage pass skipped: %s", cov_err)
    try:
        _plan_feature_position_moves(doc, msp, edit_batch, views_list, extra_dim_meta, extra_dim_to_sheet, dim_handle_to_sheet, request_text)
    except Exception as fp_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Feature-position move planning skipped: %s", fp_err)
    try:
        _drop_angle_dims_without_angle_intent(doc, edit_batch, request_text)
    except Exception as ang_err:
        logger.warning("Angle-dimension guard skipped: %s", ang_err)
    try:
        _plan_sheet_thickness_skins(doc, msp, edit_batch, sheet_list, request_text)
    except Exception as sk_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Sheet-thickness skin planning skipped: %s", sk_err)
    try:
        from cad.discard_marks import single_slash_regions
        canc_boxes = [tuple(float(v) for v in r["bbox"][:4]) for r in single_slash_regions(doc)
                      if str(r.get("layout") or "Model").lower() == "model" and r.get("bbox")]
    except Exception:
        canc_boxes = []
    _drop_edits_on_discarded_sheets(doc, edit_batch, canc_boxes, sheet_list)
    try:
        _adopt_coincident_outlines(doc, msp, edit_batch)
    except Exception as co_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Coincident outline scan skipped: %s", co_err)
    try:
        _merge_echo_neighbour_edits(doc, edit_batch, request_text)
    except Exception as en_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Echo-neighbour check skipped: %s", en_err)
    try:
        _pair_round_shape_dims(doc, msp, edit_batch)
    except Exception as rd_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Round-shape dimension pairing skipped: %s", rd_err)
    thick_change = dict(edit_batch.get("_thickness_change") or {})
    try:
        _plan_thickness_fit_dims(doc, msp, edit_batch, sheet_list, dxf_dims, _build_sheet_record, _resolve_dim_view_id,
                                 canc_boxes)
    except Exception as fit_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Thickness fit-dimension planning skipped: %s", fit_err)
    finally:
        edit_batch.pop("_thickness_change", None)
    try:
        _plan_skin_clearance_moves(doc, msp, edit_batch, thick_change)
    except Exception as clr_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Skin clearance planning skipped: %s", clr_err)
    try:
        _balance_chain_remainders(doc, edit_batch, request_text, sheet_list)
    except Exception as bc_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Chain remainder balancing skipped: %s", bc_err)
    try:
        _align_half_bar_holes(doc, edit_batch, sheet_list)
    except Exception as hb_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Half-bar hole alignment skipped: %s", hb_err)
    try:
        _drop_ring_wall_dims_covered_by_ring(doc, edit_batch)
        _complete_post_profile_scopes(doc, msp, edit_batch)
    except Exception as pp_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Leg-profile scope completion skipped: %s", pp_err)
    try:
        _keep_ring_views_out_of_linear_edits(doc, edit_batch)
    except Exception as rv_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Ring-view scope guard skipped: %s", rv_err)
    try:
        blk_only: Set[str] = set()
        for rec_b in sheet_records:
            blk_only.update(str(x).upper() for x in (rec_b.get("_blocked_only_handles") or ()))
        # Hình người dùng / phép kiểm mâu thuẫn yêu cầu giữ nguyên thì vẫn giữ; chỉ bỏ qua phần chặn do AI phân loại hình chiếu
        held_ab: Set[str] = set()
        for rec_b in sheet_records:
            d2c_b, vsm_b = rec_b.get("dim_to_cluster") or {}, rec_b.get("view_scope_map") or {}
            for h_b in conflict_blocked_handles:
                vid_b = str(((d2c_b.get(str(h_b).upper()) or {}).get("view") or {}).get("view_id") or "")
                held_ab.update(str(x).upper() for x in vsm_b.get(vid_b, []) if vid_b)
        _extend_aligned_profile_bands(doc, msp, edit_batch, blk_only, sheet_list, held_ab)
    except Exception as ab_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Aligned-projection band sync skipped: %s", ab_err)
    if measured_focus:
        try:
            from backend.services.dwg_constraint_solver import parse_explicit_transitions as _pet

            new_of = {round(float(t["old"]), 4): float(t["new"]) for t in _pet(request_text or "")}
            # thu phạm vi các lệnh đã có trước, rồi mới xét chỗ nào còn thiếu lệnh: lệnh ôm cả tờ dễ bị tưởng là đã sửa giúp chỗ khác
            _keep_total_of_measured_steps(doc, edit_batch, measured_specs)
            if _edit_every_measured_place(doc, edit_batch, measured_focus, new_of, measured_specs):
                _keep_total_of_measured_steps(doc, edit_batch, measured_specs)
            _cohere_aligned_measured_edits(doc, edit_batch, {h for hs in measured_focus.values() for h in hs})
            _merge_same_measured_span(doc, edit_batch, measured_specs)
            _circle_in_one_edit(doc, edit_batch, measured_specs)
            _keep_iso_moves_off_measured(doc, edit_batch, measured_specs)
            # Kích thước tạm được đối chiếu bằng chính nét vẽ sau khi sửa; để trong kiểm tra cứng thì một chân đo không theo kịp cũng
            # làm huỷ cả lần sửa đúng
            for key in ("dimension_verifications", "soft_dimension_verifications"):
                if edit_batch.get(key):
                    edit_batch[key] = [v for v in edit_batch[key] if str(v.get("handle") or "").upper() not in measured_specs]
        except Exception as mk_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
            logger.warning("Measured-step anchoring skipped: %s", mk_err)
    try:
        # Cùng chi tiết vẽ lại ở chỗ KHÔNG ghi số (tờ lắp ráp, trong block, xoay/lật/khác tỉ lệ): nhận theo hình dạng và
        # đổi y hệt hình vừa sửa.
        from backend.services.part_replica_planner import plan_bow_twins, plan_part_replicas
        plan_part_replicas(doc, msp, edit_batch, canc_boxes, sheet_list)
        plan_bow_twins(doc, msp, edit_batch, canc_boxes)
    except Exception as rep_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Same-part replica planning skipped: %s", rep_err)
    try:
        kept_tu = [t for t in (edit_batch.get("text_updates") or [])
                   if not _is_revision_history_note(doc, msp, str(t.get("handle") or ""))]
        dropped_tu = len(edit_batch.get("text_updates") or []) - len(kept_tu)
        if dropped_tu:
            edit_batch["text_updates"] = kept_tu
            logger.info("Kept %d revision-history notes (struck-out old values) unchanged", dropped_tu)
    except Exception as hn_err:
        logger.warning("Revision-history note filter skipped: %s", hn_err)
    try:
        _sync_undimensioned_bars(doc, msp, edit_batch, sheet_list, canc_boxes)
    except Exception as wb_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Undimensioned bar widening skipped: %s", wb_err)
    try:
        _follow_nesting_margins(doc, msp, edit_batch)
    except Exception as nm_err:  # quy tắc bổ trợ: lỗi thì giữ nguyên kế hoạch cũ
        logger.warning("Nesting margin dimensions skipped: %s", nm_err)
    try:
        # Chạy SAU CÙNG: các bước trên còn bỏ lệnh sửa tổng thừa / thêm lệnh phủ, kiểm tra của lệnh đã bỏ không được
        # còn là kiểm tra cứng (vd tổng 80.9 của lệnh bị bỏ làm hủy cả lần sửa 3 thay đổi).
        _order_nested_edits(doc, edit_batch)
        _relax_multi_change_verifications(edit_batch, request_text)
    except Exception as mv_err:
        logger.warning("Multi-change verification relax skipped: %s", mv_err)

    edit_batch["_product_analysis"] = product_analysis
    return edit_batch, extra_dim_meta, extra_dim_to_sheet, extra_txt_to_sheet


_FIT_CLASS_RE = re.compile(r"\([A-Za-z]{1,2}\d{1,2}\)")


def reference_table_regions(doc: Any) -> List[Tuple[float, float, float, float]]:
    """Vùng "bảng mẫu dung sai" người vẽ đặt sẵn (vd hàng kích thước 25(h6)/25(m5)… kèm chữ DUNG SAI): không phải hình
    chi tiết, AI không được đọc như chi tiết hay sửa vào. Nhận ra: cụm >= 8 kích thước có hậu tố cấp lắp ghép (h6, m5,
    H7…) và có nhãn ngắn DUNG SAI / TOLERANCE ở gần."""
    msp = doc.modelspace()
    pts: List[Tuple[float, float]] = []
    for dm in msp.query("DIMENSION"):
        try:
            post = str(dm.dxf.get("text") or "")
            try:
                post += " " + str(dm.get_dim_style().dxf.get("dimpost") or "")
            except Exception:
                pass
            try:
                post += " " + str(dm.override().dimstyle_attribs.get("dimpost") or "")
            except Exception:
                pass
            if not _FIT_CLASS_RE.search(post):
                continue
            q2, q3 = dm.dxf.defpoint2, dm.dxf.defpoint3
            pts.append(((float(q2.x) + float(q3.x)) * 0.5, (float(q2.y) + float(q3.y)) * 0.5))
        except Exception:
            continue
    if len(pts) < 8:
        return []
    labels: List[Tuple[float, float]] = []
    for t in msp.query("TEXT MTEXT"):
        try:
            txt = t.plain_text() if t.dxftype() == "MTEXT" else str(t.dxf.text or "")
            if _norm_vn(txt).strip() in ("dung sai", "tolerance", "tolerances", "bang dung sai"):
                labels.append((float(t.dxf.insert.x), float(t.dxf.insert.y)))
        except Exception:
            continue
    if not labels:
        return []
    # gom cụm theo khoảng cách (liên kết đơn, 250mm)
    clusters: List[List[Tuple[float, float]]] = []
    for p in pts:
        near = [c for c in clusters if any(math.hypot(p[0] - q[0], p[1] - q[1]) <= 250.0 for q in c)]
        merged = [p]
        for c in near:
            merged.extend(c)
            clusters.remove(c)
        clusters.append(merged)
    out: List[Tuple[float, float, float, float]] = []
    for c in clusters:
        if len(c) < 8:
            continue
        bb = (min(x for x, _ in c), min(y for _, y in c), max(x for x, _ in c), max(y for _, y in c))
        pad = 150.0
        if any(bb[0] - pad <= lx <= bb[2] + pad and bb[1] - pad <= ly <= bb[3] + pad for lx, ly in labels):
            out.append((bb[0] - 60.0, bb[1] - 60.0, bb[2] + 60.0, bb[3] + 60.0))
    return out


def _drop_value_mismatched_edits(doc: Any, edit_batch: Dict[str, Any], request_text: str) -> None:
    """Người dùng nêu rõ 'A thành B': một lệnh sửa đưa kích thước X (khác hẳn A) thành B, hoặc đổi một kích thước lệch
    xa hơn nhiều so với mọi lượng thay đổi được yêu cầu (vd 14.5 -> 31 khi yêu cầu 30 -> 31, kéo theo 334 -> 316.5),
    là lệnh nhắm nhầm chi tiết: bỏ, không để sửa sai số. Lệnh hệ quả hợp lệ (đoạn kề 334 -> 333 giữ tổng) vẫn giữ."""
    from backend.services.dwg_constraint_solver import parse_explicit_transitions

    pairs = [(float(t["old"]), float(t["new"])) for t in parse_explicit_transitions(request_text or "")]
    if not pairs:
        return
    max_delta = max(abs(n - o) for o, n in pairs)
    limit = 3.0 * max_delta + 1.0

    def requested_old(v: float) -> bool:
        return any(abs(v - o) <= 0.05 for o, _ in pairs)

    def suspicious(before: Optional[float], after: float) -> bool:
        if before is None or requested_old(before):
            return False
        return abs(after - before) > limit

    ues = edit_batch.get("universal_dimension_edits") or []
    # Chi tiết lắp vào phần được đổi có khe hở riêng (thanh giằng 1790.5 trong khung 1790): đổi khung thành 1800 thì thanh là
    # 1800.5, không phải đúng 1800 (AI có lúc chép luôn số mới, mất khe 0.5).
    fixed: Dict[str, float] = {}
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        dm = doc.entitydb.get(h)
        if dm is None or dm.dxftype() != "DIMENSION" or ue.get("new_measurement") is None:
            continue
        val, new = _shown_measurement(doc, dm), float(ue["new_measurement"])
        if val is None or requested_old(val):
            continue
        try:
            dec = dm.override().get("dimdec")
            dec = int(dec if dec is not None else dm.get_dim_style().dxf.get("dimdec", 2))
        except Exception:
            dec = 2
        for o, n in pairs:
            # bản vẽ GHI đúng số cũ (đo 711.3, ghi 711) thì người dùng nói đúng kích thước này: giữ số mới
            if abs(new - n) <= 0.02 and abs(val - o) <= 0.01 * o and abs(round(val, max(0, min(dec, 4))) - o) > 0.05:
                fixed[h] = round(val + n - o, 3)
                ue["new_measurement"] = fixed[h]
                break
    for key in ("dimension_verifications", "soft_dimension_verifications"):
        for v in edit_batch.get(key) or []:
            if str(v.get("handle") or "").upper() in fixed:
                v["expected_measurement"] = fixed[str(v["handle"]).upper()]
    if fixed:
        logger.info("Giữ khe hở lắp ghép: %s", fixed)
    keep, dropped = [], []
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        dm = doc.entitydb.get(h)
        before = _shown_measurement(doc, dm) if dm is not None and dm.dxftype() == "DIMENSION" else None
        try:
            after = float(ue.get("new_measurement"))
        except Exception:
            keep.append(ue)
            continue
        if suspicious(before, after):
            dropped.append(f"{h} {before:g}->{after:g}")
        else:
            keep.append(ue)
    vers = edit_batch.get("dimension_verifications") or []
    keep_v = []
    for v in vers:
        try:
            b, e = float(v.get("before_measurement")), float(v.get("expected_measurement"))
        except Exception:
            keep_v.append(v)
            continue
        if suspicious(b, e):
            dropped.append(f"kiểm {v.get('handle')} {b:g}->{e:g}")
        else:
            keep_v.append(v)
    if dropped:
        logger.warning("Bỏ %d lệnh nhắm nhầm kích thước (số hiện tại không phải số yêu cầu đổi): %s",
                       len(dropped), dropped[:12])
        edit_batch["universal_dimension_edits"] = keep
        if "dimension_verifications" in edit_batch:
            edit_batch["dimension_verifications"] = keep_v


def _drop_edits_in_reference_tables(doc: Any, edit_batch: Dict[str, Any]) -> None:
    regions = reference_table_regions(doc)
    if not regions:
        return

    def inside(h: Any) -> bool:
        dm = doc.entitydb.get(str(h or "").upper())
        if dm is None or dm.dxftype() != "DIMENSION":
            return False
        try:
            x = (float(dm.dxf.defpoint2.x) + float(dm.dxf.defpoint3.x)) * 0.5
            y = (float(dm.dxf.defpoint2.y) + float(dm.dxf.defpoint3.y)) * 0.5
        except Exception:
            return False
        return any(r[0] <= x <= r[2] and r[1] <= y <= r[3] for r in regions)

    ues = edit_batch.get("universal_dimension_edits") or []
    keep = [u for u in ues if not inside(u.get("target_dim_handle"))]
    vers = edit_batch.get("dimension_verifications") or []
    keep_v = [v for v in vers if not inside(v.get("handle"))]
    if len(keep) != len(ues) or len(keep_v) != len(vers):
        logger.info("Dropped %d edit(s) / %d check(s) inside tolerance reference tables",
                    len(ues) - len(keep), len(vers) - len(keep_v))
        edit_batch["universal_dimension_edits"] = keep
        if "dimension_verifications" in edit_batch:
            edit_batch["dimension_verifications"] = keep_v


def _entity_def_points(ent: Any) -> List[Tuple[float, float]]:
    t = ent.dxftype()
    try:
        if t == "LINE":
            return [(float(ent.dxf.start.x), float(ent.dxf.start.y)), (float(ent.dxf.end.x), float(ent.dxf.end.y))]
        if t == "LWPOLYLINE":
            return [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
        if t == "ARC":
            return [(float(p.x), float(p.y)) for p in (ent.start_point, ent.end_point)]
    except Exception:
        pass
    return []


def _entity_segments(ent: Any) -> List[Tuple[Tuple[float, float], Tuple[float, float]]]:
    pts = _entity_def_points(ent)
    if ent.dxftype() == "LWPOLYLINE" and len(pts) >= 2:
        segs = list(zip(pts[:-1], pts[1:]))
        if ent.closed:
            segs.append((pts[-1], pts[0]))
        return segs
    if ent.dxftype() == "LINE" and len(pts) == 2:
        return [(pts[0], pts[1])]
    return []


def _point_on_segment(p: Tuple[float, float], a: Tuple[float, float], b: Tuple[float, float], tol: float) -> bool:
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    ll = dx * dx + dy * dy
    if ll <= 1e-12:
        return math.hypot(p[0] - ax, p[1] - ay) <= tol
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / ll))
    return math.hypot(p[0] - (ax + t * dx), p[1] - (ay + t * dy)) <= tol


def _complete_scope_in_envelope(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> None:
    """Phạm vi sửa chỉ có vài nét của một hình (vd 3 nét ngang của ống hộp) thì các nét còn lại của chính hình đó
    (vách đứng, vách trong nét khuất) đứng yên -> nét ngang thò ra ngoài, độ dày vách bị kéo lệch. Bổ sung mọi nét
    hình nằm TRỌN trong khung bao của phạm vi và chạm vào nét đã có (đầu mút trùng hoặc nằm trên nét đó)."""
    ues = edit_batch.get("universal_dimension_edits") or []
    tol = 0.05
    changed = []
    for ue in ues:
        mode = str(ue.get("anchor_mode") or "center").lower()
        if mode not in ("center", "xline1", "xline2") or ue.get("concentric_center"):
            continue
        scope = [str(h).upper() for h in (ue.get("scope_entity_handles") or [])]
        if not scope:
            continue
        ents = [doc.entitydb.get(h) for h in scope]
        geo = [e for e in ents if e is not None and e.dxftype() in ("LINE", "LWPOLYLINE", "ARC", "CIRCLE")]
        if not geo:
            continue
        boxes = [b for b in (_dxf_entity_bbox(e, doc=doc) for e in geo) if b]
        if not boxes:
            continue
        env = (min(b[0] for b in boxes) - tol, min(b[1] for b in boxes) - tol,
               max(b[2] for b in boxes) + tol, max(b[3] for b in boxes) + tol)
        if math.hypot(env[2] - env[0], env[3] - env[1]) > 3000.0:
            continue
        have = set(scope)
        segs = [s for e in geo for s in _entity_segments(e)]
        pts = [p for e in geo for p in _entity_def_points(e)]
        added: List[str] = []
        cands = []
        for e in msp.query("LINE LWPOLYLINE"):
            h = str(e.dxf.handle).upper()
            if h in have or _is_axis_line(e, doc):
                continue
            bb = _dxf_entity_bbox(e, doc=doc)
            if not bb or bb[0] < env[0] or bb[1] < env[1] or bb[2] > env[2] or bb[3] > env[3]:
                continue
            cands.append((h, e))
        grown = True
        while grown and cands:
            grown = False
            rest = []
            for h, e in cands:
                eps = _entity_def_points(e)
                esegs = _entity_segments(e)
                hit = any(_point_on_segment(p, a, b, tol) for p in eps for a, b in segs) or any(
                    _point_on_segment(p, a, b, tol) for p in pts for a, b in esegs)
                if hit:
                    added.append(h)
                    segs.extend(esegs)
                    pts.extend(eps)
                    grown = True
                else:
                    rest.append((h, e))
            cands = rest
        if added:
            ue["scope_entity_handles"] = list(ue.get("scope_entity_handles") or []) + added
            changed.append((str(ue.get("target_dim_handle")), len(added)))
    if changed:
        logger.info("Scope completed inside envelope: %s", changed)


def _fill_empty_scopes(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> None:
    """Lệnh sửa không có hình nào để kéo (tờ mà bản đồ hình chiếu không tách được cụm chi tiết, vd mặt cắt thanh la
    vẽ rời): lấy cụm hình nối liền chạm chân kích thước. Bỏ khung tên/khối bao rất lớn."""
    from ezdxf import bbox as _bbox

    ues = [u for u in edit_batch.get("universal_dimension_edits") or [] if not (u.get("scope_entity_handles") or [])]
    if not ues:
        return
    geo: List[Tuple[str, Tuple[float, float, float, float]]] = []
    blk_cache_f: Dict[str, Tuple[float, float, float, float]] = {}
    for e in msp.query("LINE ARC CIRCLE LWPOLYLINE POLYLINE SPLINE ELLIPSE INSERT"):
        try:
            if e.dxftype() == "INSERT":
                # chi tiết vẽ bằng khối (vít, núm, thân khóa...) cũng là hình cần kéo; bỏ khung tên dạng khối
                bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=blk_cache_f)
                if not bb:
                    continue
                try:
                    if _is_title_block_or_border_insert(doc, e, str(e.dxf.name), bb):
                        continue
                except Exception:
                    pass
            else:
                b = _bbox.extents([e])
                if not b.has_data:
                    continue
                bb = (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)
            if math.hypot(bb[2] - bb[0], bb[3] - bb[1]) > 3000.0:
                continue  # khung bản vẽ / đường bao cả tờ
            geo.append((str(e.dxf.handle).upper(), tuple(float(v) for v in bb)))
        except Exception:
            continue

    def touch(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float], t: float = 0.2) -> bool:
        return a[0] - t <= b[2] and b[0] - t <= a[2] and a[1] - t <= b[3] and b[1] - t <= a[3]

    for ue in ues:
        try:
            dim = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
            q2, q3 = dim.dxf.defpoint2, dim.dxf.defpoint3
        except Exception:
            continue
        pts = [(float(q2.x), float(q2.y)), (float(q3.x), float(q3.y))]
        island = {h for h, bb in geo if any(bb[0] - 0.5 <= x <= bb[2] + 0.5 and bb[1] - 0.5 <= y <= bb[3] + 0.5 for x, y in pts)}
        if not island:
            continue
        boxes = {h: bb for h, bb in geo}
        CAP = 150
        grown = True
        while grown and len(island) <= CAP:
            grown = False
            cur = [boxes[h] for h in island]
            for h, bb in geo:
                if h not in island and any(touch(bb, c) for c in cur):
                    island.add(h)
                    grown = True
                    if len(island) > CAP:
                        break
        if len(island) > CAP:
            # Cụm lan rộng (hình lắp nhiều chi tiết chạm nhau): chỉ lấy phần cụm nằm quanh kích thước (cửa sổ cỡ vài lần
            # khoảng đo). Để rỗng thì lệnh kéo không đổi được gì và AutoCAD huỷ cả bản sửa nhiều thay đổi.
            span_w = max(abs(pts[0][0] - pts[1][0]), abs(pts[0][1] - pts[1][1]), 5.0)
            rad = 1.5 * span_w
            wx0, wx1 = min(p[0] for p in pts) - rad, max(p[0] for p in pts) + rad
            wy0, wy1 = min(p[1] for p in pts) - rad, max(p[1] for p in pts) + rad
            # nét CHẠM cửa sổ (cạnh tấm dài hơn cửa sổ vẫn phải kéo trọn), trừ nét lớn hơn hẳn chi tiết (đường bao cụm)
            big = 12.0 * span_w
            win = {h for h, bb in geo if bb[0] <= wx1 and bb[2] >= wx0 and bb[1] <= wy1 and bb[3] >= wy0
                   and max(bb[2] - bb[0], bb[3] - bb[1]) <= big}
            seed = {h for h in win if any(boxes[h][0] - 0.5 <= x <= boxes[h][2] + 0.5
                                          and boxes[h][1] - 0.5 <= y <= boxes[h][3] + 0.5 for x, y in pts)}
            grown = True
            while grown:
                grown = False
                cur = [boxes[h] for h in seed]
                for h in win:
                    if h not in seed and any(touch(boxes[h], c) for c in cur):
                        seed.add(h)
                        grown = True
            if not seed:
                continue
            island = seed
        ue["scope_entity_handles"] = sorted(island)
        logger.info("Empty scope filled for %s: %d entities", ue.get("target_dim_handle"), len(island))


_FROM_REF = [
    # (mẫu chữ của vật mốc ở vế "từ ...", trục, phía): phía -1 = chân có tọa độ nhỏ hơn trên trục, +1 = lớn hơn
    (r"\b(?:day|de|mat duoi|canh duoi|mep duoi|chan de|nen|san)\b", 1, -1),
    (r"\b(?:dinh|mat tren|canh tren|mep tren)\b", 1, 1),
    (r"\b(?:canh trai|mep trai|ben trai|dau trai)\b", 0, -1),
    (r"\b(?:canh phai|mep phai|ben phai|dau phai)\b", 0, 1),
]


def _free_cut_point(doc: Any, ue: Dict[str, Any], sp: Tuple[int, float, float, float]) -> Optional[List[float]]:
    """Chỗ cắt để kéo dài: giữa khoảng trống lớn nhất (không có cạnh vuông góc với phương đo) nằm giữa hai chân kích
    thước. Cắt sát chân cố định sẽ kéo giãn luôn chi tiết nằm ở chân đó (vd tấm đế 20 thành 21)."""
    ax, lo, hi, _ = sp
    if hi - lo < 1.0:
        return None
    cuts: List[float] = [lo, hi]

    def _collect(e: Any, depth: int = 0) -> None:
        t = e.dxftype()
        segs = []
        if t == "INSERT":
            # Chi tiết vẽ bằng khối (thân khung là INSERT): xét cả các nét bên trong khối
            if depth < 2:
                for ve in e.virtual_entities():
                    try:
                        _collect(ve, depth + 1)
                    except Exception:
                        continue
            return
        if t == "LINE":
            segs = [((e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y))]
        elif t == "LWPOLYLINE":
            pts = [(float(q[0]), float(q[1])) for q in e.get_points()]
            segs = list(zip(pts, pts[1:])) + ([(pts[-1], pts[0])] if e.closed and len(pts) > 2 else [])
        elif t in ("CIRCLE", "ARC"):
            c, r = e.dxf.center, float(e.dxf.radius)
            for v in (c[ax] - r, c[ax], c[ax] + r):
                if lo < v < hi:
                    cuts.append(float(v))
            return
        for s0, s1 in segs:
            if abs(s0[ax] - s1[ax]) <= 1e-3 and lo < s0[ax] < hi:
                cuts.append(float(s0[ax]))  # cạnh vuông góc với phương đo nằm trong khoảng

    for h in ue.get("scope_entity_handles") or []:
        try:
            e = doc.entitydb.get(str(h).upper())
            if e is not None:
                _collect(e)
        except Exception:
            continue
    cuts.sort()
    try:
        dm = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
        other = float(dm.dxf.defpoint2[1 - ax])
    except Exception:
        dm = None
        other = 0.0
    # Kích thước con đang ghi nằm lọt trong khoảng (bậc 12.5 trong tấm dày 20) mà người dùng không yêu cầu đổi: không cắt
    # vào phần nó đo, để nó giữ nguyên số; ưu tiên khoảng trống không bị kích thước con nào phủ.
    covered: List[Tuple[float, float]] = []
    try:
        if dm is not None:
            o_ref = [float(dm.dxf.defpoint2[1 - ax]), float(dm.dxf.defpoint3[1 - ax])]
            reach = max(200.0, 5.0 * (hi - lo))
            for sd in doc.modelspace().query("DIMENSION"):
                if sd is dm or (sd.dimtype & 7) not in (0, 1):
                    continue
                try:
                    a2, a3 = float(sd.dxf.defpoint2[ax]), float(sd.dxf.defpoint3[ax])
                    s_lo, s_hi = min(a2, a3), max(a2, a3)
                    if abs(abs(float(sd.get_measurement())) - (s_hi - s_lo)) > 0.02 or s_hi - s_lo < 0.3:
                        continue  # không đo theo trục này
                    if s_lo < lo - 0.05 or s_hi > hi + 0.05 or (s_hi - s_lo) > (hi - lo) - 0.3:
                        continue
                    o_sd = float(sd.dxf.defpoint2[1 - ax])
                    if min(abs(o_sd - o) for o in o_ref) > reach:
                        continue
                    covered.append((s_lo, s_hi))
                except Exception:
                    continue
    except Exception:
        covered = []

    def _is_covered(g: Tuple[float, float]) -> bool:
        m_g = (g[0] + g[1]) / 2.0
        return any(c0 + 0.05 < m_g < c1 - 0.05 for c0, c1 in covered)

    gaps = [g for g in zip(cuts, cuts[1:]) if g[1] - g[0] >= 0.5]
    if not gaps:
        return None
    free = [g for g in gaps if not _is_covered(g)]
    best = max(free or gaps, key=lambda g: g[1] - g[0])
    mid = (best[0] + best[1]) / 2.0
    pt = [0.0, 0.0]
    pt[ax], pt[1 - ax] = round(mid, 4), round(other, 4)
    return pt


def _cut_inside_verified_inner_spans(doc: Any, edit_batch: Dict[str, Any]) -> None:
    """Kéo một phía 721 -> 697 mà kích thước con nằm lọt bên trong (717, cùng trục) được kiểm chứng đổi CÙNG lượng
    (717 -> 693): chỗ cắt phải nằm giữa hai chân của kích thước con. Cắt ở mép (trong tấm mép dày 2) thì cả thân khung
    chỉ bị dời nguyên khối, 717 không đổi và AutoCAD huỷ cả bản sửa."""
    ues = edit_batch.get("universal_dimension_edits") or []
    verifs = edit_batch.get("dimension_verifications") or []
    if not ues or not verifs:
        return
    inner = []
    for v in verifs:
        try:
            vsp = _dim_axis_span(doc, str(v.get("handle") or ""))
            if vsp is None or v.get("expected_measurement") is None:
                continue
            before = float(v["before_measurement"]) if v.get("before_measurement") is not None else vsp[3]
            dm = doc.entitydb.get(str(v.get("handle") or "").upper())
            inner.append((vsp, float(v["expected_measurement"]) - before, float(dm.dxf.defpoint2[1 - vsp[0]])))
        except Exception:
            continue
    if not inner:
        return
    for ue in ues:
        if str(ue.get("anchor_mode") or "").lower() not in ("xline1", "xline2") or ue.get("explicit_delta") is not None:
            continue
        if ue.get("moving_side_limit_axis") is not None or ue.get("new_measurement") is None:
            continue
        h = str(ue.get("target_dim_handle") or "")
        sp = _dim_axis_span(doc, h)
        if sp is None:
            continue
        ax, lo, hi, shown = sp
        delta = float(ue["new_measurement"]) - shown
        try:
            other = float(doc.entitydb.get(h.upper()).dxf.defpoint2[1 - ax])
        except Exception:
            continue
        ap = ue.get("anchor_point")
        for vsp, vdelta, vother in inner:
            if vsp[0] != ax or abs(vdelta - delta) > 0.05 or not (lo - 0.5 <= vsp[1] and vsp[2] <= hi + 0.5):
                continue
            if vsp[2] - vsp[1] >= hi - lo - 0.01 or abs(vother - other) > max(hi - lo, 50.0):
                continue  # cùng đoạn với chính nó, hoặc ở hình chiếu khác
            if ap and vsp[1] + 0.05 < float(ap[ax]) < vsp[2] - 0.05:
                break  # chỗ cắt đã nằm trong kích thước con
            new_ap = _free_cut_point(doc, ue, (ax, vsp[1], vsp[2], vsp[3]))
            if new_ap:
                ue["anchor_point"] = new_ap
                logger.info("Cut for %s moved inside nested verified span (%.3f..%.3f)", h, vsp[1], vsp[2])
            break


def _anchor_from_request_wording(
    doc: Any, msp: Any, edit_batch: Dict[str, Any], understanding_focus: Dict[float, Set[str]], request_text: str
) -> None:
    """"Chiều cao TỪ ĐÁY đến tâm lỗ trục 153 thành 154": vật mốc ở vế "từ ..." đứng yên, chỉ đầu kia dời. Lệnh sửa đang
    kéo đối xứng quanh tâm (dời cả đáy) thì neo chân ứng với vật mốc đó. Vật mốc là "tâm lỗ" thì neo chân nằm ở tâm lỗ."""
    ues = edit_batch.get("universal_dimension_edits") or []
    if not ues or not understanding_focus or not request_text:
        return
    from bom.reader import normalized

    req = normalized(request_text).lower()
    m = re.search(r"\btu\s+(.{2,40}?)\s+(?:den|toi)\s+", req)
    if not m:
        return
    ref = m.group(1)
    focus_h = {str(h).upper() for hs in understanding_focus.values() for h in hs}
    want_center = bool(re.search(r"\btam\b", ref))
    rule = next(((ax, side) for pat, ax, side in _FROM_REF if re.search(pat, ref)), None)
    if rule is None and not want_center:
        return
    centers: List[Tuple[float, float]] = []
    if want_center:
        for e in msp.query("CIRCLE ARC"):
            try:
                centers.append((float(e.dxf.center.x), float(e.dxf.center.y)))
            except Exception:
                continue
    changed = []
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        mode = str(ue.get("anchor_mode") or "center").lower()
        if h not in focus_h or mode != "center" or ue.get("concentric_center") or ue.get("explicit_delta") is not None:
            continue
        dm = doc.entitydb.get(h)
        if dm is None or dm.dxftype() != "DIMENSION" or (int(dm.dxf.get("dimtype", 0)) & 7) not in (0, 1):
            continue
        q2, q3 = dm.dxf.defpoint2, dm.dxf.defpoint3
        pick = None
        if want_center and centers:
            d2 = min(math.hypot(q2.x - cx, q2.y - cy) for cx, cy in centers)
            d3 = min(math.hypot(q3.x - cx, q3.y - cy) for cx, cy in centers)
            if min(d2, d3) <= 0.05 and abs(d2 - d3) > 0.05:
                pick = "xline1" if d2 < d3 else "xline2"
        sp = _dim_axis_span(doc, h)
        if pick is None and rule is not None and sp is not None and sp[0] == rule[0]:
            ax, side = rule
            a2, a3 = float(q2[ax]), float(q3[ax])
            if abs(a2 - a3) > 1e-6:
                pick = "xline1" if (a2 < a3) == (side < 0) else "xline2"
        if pick is None:
            continue
        ue["anchor_mode"] = pick
        ue["symmetric"] = False
        ue["anchor_point"] = _free_cut_point(doc, ue, sp) if sp is not None else None
        ue.pop("moving_side_limit_axis", None)
        changed.append((h, pick))
    if changed:
        logger.info("Wording-based anchoring ('tu %s'): %s", ref, changed)


def _is_axis_line(ent: Any, doc: Any = None) -> bool:
    """Đường tâm / trục (nét chấm gạch hoặc lớp tâm) - không phải nét thân."""
    try:
        lt = str(ent.dxf.get("linetype") or "BYLAYER").upper()
        layer = str(ent.dxf.get("layer") or "").upper()
        if lt in ("BYLAYER", "BYBLOCK") and doc is not None and layer in doc.layers:
            lt = str(doc.layers.get(layer).dxf.get("linetype") or "").upper()
    except Exception:
        return False
    return any(k in lt for k in ("CENTER", "DASHDOT", "PHANTOM")) or any(k in layer for k in ("CENTER", "AXIS"))


def _restrict_inner_feature_scopes(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> None:
    """Kích thước của một đặc trưng NẰM TRONG thân lớn hơn (lỗ, rãnh, tiết diện con...): kéo đối xứng thì thân bao quanh
    không được to theo. Nhận ra khi trong phạm vi sửa có nét thân vượt qua CẢ HAI chân kích thước mà không có đỉnh nào ở
    vùng kích thước; khi đó chỉ giữ các nét nằm trong khoảng kích thước, bỏ nét thân và nét nằm hẳn ngoài khoảng."""
    ues = edit_batch.get("universal_dimension_edits") or []
    changed = []
    for ue in ues:
        mode = str(ue.get("anchor_mode") or "center").lower()
        if mode not in ("center", "xline1", "xline2") or ue.get("concentric_center") or ue.get("explicit_delta") is not None:
            continue
        scope = [str(h).upper() for h in (ue.get("scope_entity_handles") or [])]
        if len(scope) < 2:
            continue
        try:
            dm = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
            if dm is None or (int(dm.dxf.get("dimtype", 0)) & 7) != 0:
                continue
            ang = float(dm.dxf.get("angle", 0.0) or 0.0) % 180.0
            ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
            if ax is None:
                continue
            q2, q3 = dm.dxf.defpoint2, dm.dxf.defpoint3
            lo, hi = sorted((float(q2[ax]), float(q3[ax])))
        except Exception:
            continue
        span = hi - lo
        if span <= 1e-6:
            continue
        tol = max(0.05, span * 0.03)
        margin = max(0.5, span * 0.2)
        # Neo một đầu (chiều sâu lỗ khoan tính từ mặt đáy...): chân neo có thể nằm trên mặt thân, chỉ chân kia dời.
        # Thân không bị kích thước này giới hạn khi nó vượt quá chân dời mà không có đỉnh nào ở khoảng từ chân neo tới đó.
        fixed = moving = None
        if mode != "center":
            fixed = float((q2 if mode == "xline1" else q3)[ax])
            moving = float((q3 if mode == "xline1" else q2)[ax])
        spanning, outside = set(), set()
        body_spanning = False
        for h in scope:
            ent = doc.entitydb.get(h)
            if ent is None:
                continue
            bb = _dxf_entity_bbox(ent, doc=doc)
            if not bb:
                continue
            emin, emax = (bb[0], bb[2]) if ax == 0 else (bb[1], bb[3])
            if emax < lo - tol or emin > hi + tol:
                outside.add(h)
                continue
            if ent.dxftype() not in ("LINE", "LWPOLYLINE"):
                continue
            if ent.dxftype() == "LINE":
                vals = [float(ent.dxf.start[ax]), float(ent.dxf.end[ax])]
            else:
                vals = [float(p[ax]) for p in ent.get_points("xy")]
            if fixed is None:
                if emin < lo - margin and emax > hi + margin and not any(lo - tol <= v <= hi + tol for v in vals):
                    spanning.add(h)
                continue
            sgn = 1.0 if moving > fixed else -1.0
            ts = [(v - fixed) * sgn for v in vals]
            if min(ts) <= tol and max(ts) > span + margin and not any(tol < t <= span + tol for t in ts):
                spanning.add(h)
                if not _is_axis_line(ent, doc):
                    body_spanning = True
        if fixed is not None and not body_spanning:
            # Chỉ có đường tâm chạy xuyên qua (luôn vậy ở trục bậc, lỗ...): không phải thân bao quanh
            continue
        if not spanning:
            continue
        keep = [h for h in scope if h not in spanning and h not in outside]
        if not keep:
            continue
        ue["scope_entity_handles"] = keep
        changed.append((str(ue.get("target_dim_handle")), len(scope), len(keep)))
    if changed:
        logger.info("Inner-feature scope restriction: %s", changed)


def _anchor_shared_edges(doc: Any, msp: Any, edit_batch: Dict[str, Any], understanding_focus: Dict[float, Set[str]]) -> None:
    """Lệnh sửa kéo đối xứng quanh tâm dời CẢ HAI mép. Nếu một mép trùng chân của kích thước song song gần đó mà KHÔNG
    được yêu cầu sửa (vd mép trên hộp = chân của độ dày thành 1.5), dời mép đó sẽ làm đổi kích thước kia ngoài ý muốn:
    neo mép chung, chỉ dời mép còn lại."""
    ues = edit_batch.get("universal_dimension_edits") or []
    if not ues:
        return
    edited = {str(u.get("target_dim_handle") or "").upper() for u in ues}
    for hs in (understanding_focus or {}).values():
        edited |= {str(h).upper() for h in hs}
    for v in edit_batch.get("dimension_verifications") or []:
        try:
            if abs(float(v.get("expected_measurement")) - float(v.get("before_measurement"))) > 1e-6:
                edited.add(str(v.get("handle") or "").upper())
        except Exception:
            pass

    par: List[Tuple[str, int, Tuple[float, float], Tuple[float, float]]] = []
    for dm in msp.query("DIMENSION"):
        try:
            if (int(dm.dxf.get("dimtype", 0)) & 7) != 0:
                continue
            ang = float(dm.dxf.get("angle", 0.0) or 0.0) % 180.0
            ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
            if ax is None:
                continue
            q2, q3 = dm.dxf.defpoint2, dm.dxf.defpoint3
            par.append((str(dm.dxf.handle).upper(), ax, (float(q2.x), float(q2.y)), (float(q3.x), float(q3.y))))
        except Exception:
            continue

    def shared(h: str, ax: int, pt: Tuple[float, float], other: Tuple[float, float]) -> bool:
        for oh, oax, a, b in par:
            if oh == h or oax != ax or oh in edited:
                continue
            for q in (a, b):
                if abs(q[ax] - pt[ax]) <= 0.05 and math.hypot(q[0] - pt[0], q[1] - pt[1]) <= 120.0:
                    return True
        return False

    def neighbour_beyond(h: str, ax: int, pt: Tuple[float, float], other: Tuple[float, float]) -> bool:
        """Đoạn bên cạnh THẬT: chung mép pt và nằm phía BÊN KIA mép (ngoài đoạn đang sửa). Kích thước chi tiết nằm
        bên trong đoạn đang sửa (vd bậc 12.5 trong tấm đế dày 20) chung mép nhưng không phải đoạn nhường kích thước."""
        side = 1.0 if pt[ax] >= other[ax] else -1.0
        for oh, oax, a, b in par:
            if oh == h or oax != ax or oh in edited:
                continue
            for q, r in ((a, b), (b, a)):
                if abs(q[ax] - pt[ax]) <= 0.05 and math.hypot(q[0] - pt[0], q[1] - pt[1]) <= 120.0 \
                        and (r[ax] - pt[ax]) * side > 0.05:
                    return True
        return False

    def enclosing(h: str, ax: int, pt: Tuple[float, float], other: Tuple[float, float]) -> bool:
        """Mép trùng chân của kích thước TỔNG bao trọn đoạn đang sửa (vd đoạn đỉnh 30 nằm trong tổng 378.5)."""
        lo, hi = sorted((pt[ax], other[ax]))
        for oh, oax, a, b in par:
            if oh == h or oax != ax or oh in edited:
                continue
            if not any(abs(q[ax] - pt[ax]) <= 0.05 and math.hypot(q[0] - pt[0], q[1] - pt[1]) <= 600.0 for q in (a, b)):
                continue
            olo, ohi = sorted((a[ax], b[ax]))
            if olo <= lo + 0.05 and ohi >= hi - 0.05 and (ohi - olo) > (hi - lo) + 0.05:
                return True
        return False

    by_h = {h: (ax, a, b) for h, ax, a, b in par}
    changed = []
    for ue in ues:
        mode = str(ue.get("anchor_mode") or "center").lower()
        if mode != "center" or ue.get("concentric_center") or ue.get("explicit_delta") is not None:
            continue
        h = str(ue.get("target_dim_handle") or "").upper()
        if h not in by_h:
            continue
        ax, p1, p2 = by_h[h]
        s1, s2 = shared(h, ax, p1, p2), shared(h, ax, p2, p1)
        # Sửa MỘT đoạn thì giữ tổng: mép trùng chân kích thước tổng bao ngoài được neo, dời mép còn lại (đoạn bên cạnh
        # tự nhường) — kể cả khi mép kia cũng là chân của đoạn bên cạnh
        e1, e2 = enclosing(h, ax, p1, p2), enclosing(h, ax, p2, p1)
        absorb = False
        if e1 != e2:
            # mép dời là chân của đoạn bên cạnh -> chỉ dời mép chung, đoạn bên cạnh co/giãn (tổng giữ nguyên)
            absorb = neighbour_beyond(h, ax, p2, p1) if e1 else neighbour_beyond(h, ax, p1, p2)
            s1, s2 = e1, e2
        elif s1 == s2:
            continue
        ue["anchor_mode"] = "xline1" if s1 else "xline2"
        ue["symmetric"] = False
        ue["anchor_point"] = None
        ue.pop("moving_side_limit_axis", None)
        if absorb:
            fixed, moving = (p1, p2) if s1 else (p2, p1)
            sgn = 1.0 if moving[ax] >= fixed[ax] else -1.0
            # Giới hạn ngay sau mép dời (về phía đoạn bên cạnh): hình ở xa hơn đứng yên, nét vắt qua mép thì co/giãn
            ue["moving_side_limit_axis"] = round(moving[ax] + sgn * 1.0, 4)
        changed.append((h, ue["anchor_mode"]))
    if changed:
        logger.info("Shared-edge anchoring: %s", changed)


def _drop_unfocused_derived_edits(
    edit_batch: Dict[str, Any],
    sheet_records: List[Dict[str, Any]],
    understanding_focus: Dict[float, Set[str]],
    document_id: Optional[str],
    doc: Any = None,
) -> None:
    """Người dùng đã nêu tên đặc trưng (vd 'chiều dài tổng thể của tấm đế'): lệnh sửa KÉO THEO (kích thước số khác, vd
    khoảng cách lỗ 508→509) chỉ được nằm trong hình chiếu có chứa đặc trưng đó. Kéo theo ở hình chiếu của chi tiết khác
    sẽ làm đổi cả kích thước cùng số của chi tiết đó (ngoài ý muốn)."""
    if not understanding_focus or not document_id:
        return
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if not ues:
        return
    try:
        from backend.services.drawing_understanding_service import ready_understanding
        und = ready_understanding(document_id) or {}
    except Exception:
        return
    view_of = {str(d.get("handle") or "").upper(): str(d.get("view_id") or "") for d in und.get("dimensions") or []}
    part_of = {str(d.get("handle") or "").upper(): str(d.get("part") or "") for d in und.get("dimensions") or []}
    focus_h = {str(h).upper() for hs in understanding_focus.values() for h in hs}
    focus_views = {view_of.get(h) for h in focus_h} - {"", None}
    focus_parts = {part_of.get(h) for h in focus_h} - {"", None}
    sheet_of: Dict[str, str] = {}
    meas: Dict[str, float] = {}
    for rec in sheet_records:
        for d in rec.get("dims") or []:
            h = str(d["handle"]).upper()
            sheet_of[h] = str(rec.get("id") or rec.get("sheet_id") or id(rec))
            try:
                meas[h] = float(d.get("measurement"))
            except Exception:
                pass
    focus_sheets = {sheet_of.get(h) for h in focus_h} - {None}
    pitch_only = doc is not None and bool(focus_h) and all(_pitch_on_hole_centers(doc, h) for h in focus_h)
    olds = [float(k) for k in understanding_focus]
    # Lượng thay đổi của chính các kích thước người dùng nêu (vd chiều cao tổng 724 -> 700: -24)
    focus_deltas = []
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        if h in focus_h and meas.get(h) is not None and ue.get("new_measurement") is not None:
            focus_deltas.append(float(ue["new_measurement"]) - meas[h])
    keep, dropped = [], []
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        m = meas.get(h)
        derived = h not in focus_h and m is not None and not any(abs(m - o) <= 0.06 for o in olds)
        if derived:
            v = view_of.get(h)
            in_scope = (v in focus_views) if v else (sheet_of.get(h) in focus_sheets)
            # Hình chiếu khác của CÙNG chi tiết, đổi đúng cùng lượng (khung 724 -> 700 thì khung giữa 721 -> 697):
            # đó là hệ quả thật của yêu cầu, không phải sửa nhầm chi tiết khác trùng số.
            # Ngoại lệ: người dùng chỉ đổi BƯỚC LỖ bên trong chi tiết (hai chân ở tâm lỗ) -> lỗ dời bên trong, kích thước bao
            # của chi tiết giữ nguyên (đổi khoảng cách lỗ 51 -> 55 không làm tấm 75 thành 79).
            if (not in_scope and part_of.get(h) and part_of.get(h) in focus_parts and ue.get("new_measurement") is not None
                    and not pitch_only):
                d = float(ue["new_measurement"]) - m
                in_scope = any(abs(d - fd) <= 0.06 for fd in focus_deltas)
            # Chỉ đổi bước lỗ: kích thước bao (tổng chuỗi 12 + 51 + 12 = 75) KHÔNG đổi theo, kể cả ở cùng hình chiếu — lỗ dời
            # bên trong chi tiết, khoảng mép tự đổi theo vị trí lỗ mới.
            if in_scope and pitch_only and not _pitch_on_hole_centers(doc, h):
                in_scope = False
            # Bước lỗ KHÁC số chỉ là hệ quả khi nó là một nửa / gấp đôi bước được yêu cầu (ghi từ đường tâm); bước của cụm lỗ
            # khác (100 cạnh cụm 83) không liên quan.
            if in_scope and pitch_only and not any(abs(m * k - o) <= 0.06 for o in olds for k in (2.0, 0.5)):
                in_scope = False
            if not in_scope:
                dropped.append(h)
                continue
        keep.append(ue)
    if pitch_only and dropped and keep:
        # Chi tiết giữ nguyên khổ: bỏ luôn các thay đổi kéo theo khổ ngoài đã lập từ trước (kéo giãn hình 3D, khối tổ phôi,
        # chữ quy cách "3x75x75" -> "3x79x79"). Bước dời lỗ lập sau sẽ tự thêm phần dời lỗ cần thiết.
        drop_vals = [(meas[h], None) for h in dropped if h in meas]
        olds_txt = [_fmt_num(o) for o in olds]

        def _keeps_text(tu: Dict[str, Any]) -> bool:
            ot, nt = str(tu.get("old_text") or ""), str(tu.get("new_text") or "")
            if any(o in ot for o in olds_txt):
                return True
            return not any(re.search(r"(?<![\d.])" + re.escape(_fmt_num(v)) + r"(?![\d.])", ot) for v, _ in drop_vals)

        tus = list(edit_batch.get("text_updates") or [])
        edit_batch["text_updates"] = [tu for tu in tus if _keeps_text(tu)]
        for k_ in ("isometric_stretches", "block_deformations", "nesting_grids"):
            if edit_batch.get(k_):
                edit_batch[k_] = []
        logger.info("Pitch-only request: part outline kept; dropped %d outline text updates and outline stretches",
                    len(tus) - len(edit_batch["text_updates"]))
    if dropped and keep:
        edit_batch["universal_dimension_edits"] = keep
        ds = set(dropped)
        # Kiểm chứng ở hình chiếu không còn lệnh sửa nào (vd 717 -> 693 sau khi bỏ lệnh sửa 721 cùng hình chiếu) chắc
        # chắn không đạt và làm AutoCAD huỷ cả bản sửa: bỏ luôn, kích thước đó giữ nguyên.
        live_views = {view_of.get(str(u.get("target_dim_handle") or "").upper()) for u in keep} - {"", None}
        live_sheets = {sheet_of.get(str(u.get("target_dim_handle") or "").upper()) for u in keep} - {None}

        def _orphan(vh: str) -> bool:
            if vh in focus_h or vh in ds:
                return vh in ds
            vv = view_of.get(vh)
            if vv:
                return vv not in live_views and vv not in focus_views
            sh = sheet_of.get(vh)
            return sh is not None and sh not in live_sheets and sh not in focus_sheets

        edit_batch["dimension_verifications"] = [
            v for v in edit_batch.get("dimension_verifications") or [] if not _orphan(str(v.get("handle") or "").upper())
        ]
        logger.info("Dropped derived edits outside the named feature's views: %s", dropped)


def _dim_axis_span(doc: Any, h: str) -> Optional[Tuple[int, float, float, float]]:
    """(trục đo, đầu thấp, đầu cao, số ghi) của kích thước thẳng theo phương ngang/đứng."""
    try:
        dm = doc.entitydb.get(str(h).upper())
        if dm is None or dm.dxftype() != "DIMENSION" or (int(dm.dxf.get("dimtype", 0)) & 7) != 0:
            return None
        ang = float(dm.dxf.get("angle", 0.0) or 0.0) % 180.0
        ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
        if ax is None:
            return None
        a2, a3 = float(dm.dxf.defpoint2[ax]), float(dm.dxf.defpoint3[ax])
        shown = _shown_measurement(doc, dm)
        return ax, min(a2, a3), max(a2, a3), float(shown if shown is not None else abs(a3 - a2))
    except Exception:
        return None


def _release_aligned_projection_views(doc: Any, rec: Dict[str, Any], all_rules: List[Dict[str, Any]], blocked_view_ids: Set[str],
                                      allowed_view_ids: Set[str], conflict_blocked_handles: Set[str]) -> List[str]:
    """Số 988 chỉ ghi ở hình chiếu đứng của thanh; hình chiếu bằng (có hàng lỗ 54|220x4|54) không ghi 988 nên bị coi là không liên
    quan và bị chặn: thanh ngắn còn 800 mà hàng lỗ vẫn dài 988. Hình bị chặn có HAI đầu gióng trùng đúng hai chân kích thước được
    sửa trên cùng tờ là hình chiếu khác của chính chi tiết đó: bỏ chặn."""
    vsm = rec.get("view_scope_map") or {}
    d2c = rec.get("dim_to_cluster") or {}

    def shut(vid: str) -> bool:
        return vid in blocked_view_ids or bool(allowed_view_ids and vid not in allowed_view_ids)

    vid_of = {str(h).upper(): str(((i or {}).get("view") or {}).get("view_id") or "") for h, i in d2c.items()}
    spans: List[Tuple[int, float, float]] = []
    for d in rec.get("dims") or []:
        if d.get("is_circular") or d.get("orientation") not in ("Horizontal", "Vertical"):
            continue
        vid = vid_of.get(str(d.get("handle") or "").upper(), "")
        if not vid or shut(vid):
            continue
        if not any(abs(float(d.get("measurement") or 0.0) - float(r["old"])) <= 0.3 and abs(float(r.get("delta") or 0.0)) > 1e-6 for r in all_rules):
            continue
        ax = 0 if d["orientation"] == "Horizontal" else 1
        lo, hi = sorted((float(d["p1"][ax]), float(d["p2"][ax])))
        if hi - lo >= 20.0:
            spans.append((ax, lo, hi))
    if not spans:
        return []
    cache: Dict[str, Tuple[float, float, float, float]] = {}
    callouts = {str(v.get("view_id") or "") for v in rec.get("views") or [] if v.get("is_detail_callout")}
    held = {vid_of.get(str(h).upper(), "") for h in conflict_blocked_handles}
    freed: List[str] = []
    for vid, hs in vsm.items():
        if not shut(vid) or vid in callouts or vid in held:
            continue
        bbs = []
        for h in hs:
            e = doc.entitydb.get(str(h).upper())
            if e is None or e.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "LEADER", "MULTILEADER", "HATCH"):
                continue
            bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
            if bb:
                bbs.append(bb)
        if not bbs:
            continue
        for ax, lo, hi in spans:
            # Phải có nét THẬT chạy suốt từ chân này tới chân kia, không chỉ khung bao ghép từ nhiều nét rời
            if (abs(min(b[ax] for b in bbs) - lo) <= 0.15 and abs(max(b[ax + 2] for b in bbs) - hi) <= 0.15
                    and any(abs(b[ax] - lo) <= 0.15 and abs(b[ax + 2] - hi) <= 0.15 for b in bbs)):
                freed.append(vid)
                break
    for vid in freed:
        blocked_view_ids.discard(vid)
        if allowed_view_ids:
            allowed_view_ids.add(vid)
    if freed:
        logger.info("Bỏ chặn %d hình chiếu gióng thẳng của chính chi tiết đang sửa: %s", len(freed), freed)
    return freed


def _release_enclosed_blocked_features(doc: Any, rec: Dict[str, Any], blocked_view_ids: Set[str],
                                       allowed_view_ids: Optional[Set[str]]) -> None:
    """Bộ tách hình chiếu đôi khi tách một lỗ / rãnh rời (không chạm nét bao) thành "hình chiếu" riêng chỉ 1-3 nét; hình
    đó không có kích thước được sửa nên bị chặn và lỗ đứng yên khi tay đỡ kéo dài (bước lỗ 97.5 thành 93.15). Hình bị chặn
    nhỏ nằm trọn trong khung một hình chiếu đang sửa là đặc trưng của chính hình chiếu đó: bỏ chặn."""
    vsm = rec.get("view_scope_map") or {}
    cache: Dict[str, Tuple[float, float, float, float]] = {}

    def vbox(handles: List[str]) -> Optional[Tuple[float, float, float, float]]:
        bbs = []
        for h in handles:
            e = doc.entitydb.get(str(h).upper())
            if e is None or e.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "LEADER", "MULTILEADER", "HATCH"):
                continue
            bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
            if bb:
                bbs.append(bb)
        if not bbs:
            return None
        return (min(b[0] for b in bbs), min(b[1] for b in bbs), max(b[2] for b in bbs), max(b[3] for b in bbs))

    active = []
    for vid, hs in vsm.items():
        if vid in blocked_view_ids or (allowed_view_ids and vid not in allowed_view_ids):
            continue
        bx = vbox(list(hs))
        if bx and (bx[2] - bx[0]) * (bx[3] - bx[1]) > 1e-6:
            active.append(bx)
    blocked_all = set(rec.get("_blocked_only_handles") or ())
    # Đường bao kín (polyline đóng) không bị chặn trong tờ: lỗ nằm trong đường bao là lỗ của chi tiết đó.
    sb = rec.get("bbox") or (None,)
    outlines: List[Tuple[Tuple[float, float, float, float], List[Tuple[float, float]]]] = []
    if len(sb) >= 4:
        for e in doc.modelspace().query("LWPOLYLINE"):
            if not e.closed or str(e.dxf.handle).upper() in blocked_all:
                continue
            try:
                pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            except Exception:
                continue
            if len(pts) < 3:
                continue
            ob = (min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts))
            if ob[0] < sb[0] or ob[2] > sb[2] or ob[1] < sb[1] or ob[3] > sb[3]:
                continue
            outlines.append((ob, pts))

    def inside_poly(x: float, y: float, pts: List[Tuple[float, float]]) -> bool:
        ins = False
        j = len(pts) - 1
        for i in range(len(pts)):
            xi, yi = pts[i]
            xj, yj = pts[j]
            if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
                ins = not ins
            j = i
        return ins

    if not active and not outlines:
        return
    released: Set[str] = set()
    for vid, hs in vsm.items():
        if vid not in blocked_view_ids or len(hs) > 6:
            continue
        bx = vbox(list(hs))
        if not bx:
            continue
        area = max(bx[2] - bx[0], 1e-6) * max(bx[3] - bx[1], 1e-6)
        hit = False
        for ax in active:
            a_area = (ax[2] - ax[0]) * (ax[3] - ax[1])
            if (bx[0] >= ax[0] + 0.05 and bx[2] <= ax[2] - 0.05 and bx[1] >= ax[1] + 0.05 and bx[3] <= ax[3] - 0.05
                    and area <= 0.02 * a_area):
                hit = True
                break
        if not hit:
            corners = [(bx[0], bx[1]), (bx[2], bx[1]), (bx[2], bx[3]), (bx[0], bx[3])]
            for ob, pts in outlines:
                o_area = (ob[2] - ob[0]) * (ob[3] - ob[1])
                if area <= 0.02 * o_area and all(inside_poly(cx, cy, pts) for cx, cy in corners):
                    hit = True
                    break
        if hit:
            released.update(str(h).upper() for h in hs)
    if released:
        rec["_blocked_only_handles"] = set(rec["_blocked_only_handles"]) - released
        logger.info("Bỏ chặn %d nét lỗ/rãnh nằm trong hình chiếu đang sửa (bị tách nhầm thành hình riêng)", len(released))


def _attach_end_parts(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> None:
    """Chi tiết nhỏ gắn ở ĐẦU chi tiết đang kéo dài (tấm bịt 20 mm đầu chân côn, đế 2 mm) nằm ngoài khoảng đo nên hay bị
    sót khỏi phạm vi kéo: đầu chân dời mà tấm đứng yên -> tách rời, tổng 247 chỉ ra 249.5 thay vì 252. Nét nằm trọn phía
    ngoài chân kích thước đang dời, áp sát mặt đầu đó (±0.05), ngắn so với khoảng đo (<= 20%) và nằm trong dải ngang của
    chi tiết -> đưa vào phạm vi để dời theo đầu; nét khuất/tâm nằm trong tấm đó đi kèm."""
    ues = edit_batch.get("universal_dimension_edits") or []
    if not ues:
        return
    cache: Dict[str, Tuple[float, float, float, float]] = {}
    pool: List[Tuple[str, Tuple[float, float, float, float]]] = []
    for e in msp:
        if e.dxftype() not in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE"):
            continue
        bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
        if bb:
            pool.append((str(e.dxf.handle).upper(), bb))
    for ue in ues:
        mode = str(ue.get("anchor_mode") or "").lower()
        if mode not in ("center", "xline1", "xline2"):
            continue
        h = str(ue.get("target_dim_handle") or "").upper()
        sp = _dim_axis_span(doc, h)
        scope = [str(x).upper() for x in (ue.get("scope_entity_handles") or [])]
        if sp is None or len(scope) < 2:
            continue
        ax, lo, hi, _shown = sp
        span = hi - lo
        if span <= 1e-6:
            continue
        dm = doc.entitydb.get(h)
        try:
            f2, f3 = float(dm.dxf.defpoint2[ax]), float(dm.dxf.defpoint3[ax])
        except Exception:
            continue
        if mode == "center":
            moving = [(lo, -1), (hi, 1)]
        else:
            fm = f3 if mode == "xline1" else f2
            moving = [(fm, -1 if fm <= (lo + hi) / 2.0 else 1)]
        sset = set(scope)
        sbb = [bb for hh, bb in pool if hh in sset]
        if not sbb:
            continue
        pa = 1 - ax
        band_lo = min(b[pa] for b in sbb)
        band_hi = max(b[pa + 2] for b in sbb)
        band = max(band_hi - band_lo, 1e-6)
        added: List[str] = []
        for f, side in moving:
            first = []
            for hh, bb in pool:
                if hh in sset:
                    continue
                if bb[pa + 2] < band_lo - 0.05 or bb[pa] > band_hi + 0.05:
                    continue
                if (bb[pa + 2] - bb[pa]) > 1.5 * band:
                    continue
                ext = bb[ax + 2] - bb[ax]
                if ext > 0.2 * span:
                    continue
                if side > 0 and abs(bb[ax] - f) <= 0.05 and bb[ax + 2] > f + 1e-6:
                    first.append((hh, bb))
                elif side < 0 and abs(bb[ax + 2] - f) <= 0.05 and bb[ax] < f - 1e-6:
                    first.append((hh, bb))
            if not first:
                continue
            ux0 = min(b[0] for _, b in first); uy0 = min(b[1] for _, b in first)
            ux1 = max(b[2] for _, b in first); uy1 = max(b[3] for _, b in first)
            for hh, bb in pool:
                if hh in sset or hh in added:
                    continue
                if any(hh == x for x, _ in first) or (
                        bb[0] >= ux0 - 0.05 and bb[2] <= ux1 + 0.05 and bb[1] >= uy0 - 0.05 and bb[3] <= uy1 + 0.05):
                    added.append(hh)
        if added:
            ue["scope_entity_handles"] = scope + added
            logger.info("End-part attach %s: +%d nét gắn ở đầu chi tiết (%s)", h, len(added), added[:6])


def _balance_chain_remainders(doc: Any, edit_batch: Dict[str, Any], request_text: str, sheets: List[Dict[str, Any]]) -> None:
    """Chuỗi 25 | 481.5 | 25 | 481.5 | 25 = 1038, yêu cầu 1038 -> 850 VÀ 25 -> 30: đoạn còn lại phải là (850 - 3x30) / 2 = 380.
    Tính riêng từng cặp số thì ra 387.5 và tổng thành 865. Đoạn nào không phải số được yêu cầu thì nhận phần bù cho đủ tổng."""
    from backend.services.cad_chat_service import _extract_pairs
    asked = [float(p["old"]) for p in _extract_pairs(request_text or "")]
    ues = edit_batch.get("universal_dimension_edits") or []
    if len(asked) < 2 or len(ues) < 2:
        return
    boxes = [tuple(float(v) for v in s["bbox"][:4]) for s in sheets if len(s.get("bbox") or []) >= 4]

    def _box(pt: Tuple[float, float]) -> Any:
        hit = [b for b in boxes if b[0] <= pt[0] <= b[2] and b[1] <= pt[1] <= b[3]]
        return min(hit, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])) if hit else None

    target: Dict[str, float] = {str(u.get("target_dim_handle") or "").upper(): float(u["new_measurement"]) for u in ues
                                if u.get("new_measurement") is not None and not u.get("concentric_center")}
    totals: Dict[str, float] = {}
    for key in ("dimension_verifications", "soft_dimension_verifications"):
        for v in edit_batch.get(key) or []:
            if v.get("expected_measurement") is not None:
                totals[str(v.get("handle") or "").upper()] = float(v["expected_measurement"])
    segs: List[Tuple[str, Any, Tuple[int, float, float, float], float]] = []
    for e in doc.modelspace().query("DIMENSION"):
        h = str(e.dxf.handle).upper()
        sp = _dim_axis_span(doc, h) if (e.dimtype & 7) in (0, 1) else None
        if sp and sp[2] - sp[1] > 0.5 and abs((sp[2] - sp[1]) - sp[3]) <= 0.02:
            pt = (float(e.dxf.defpoint2[0]), float(e.dxf.defpoint2[1]))
            segs.append((h, _box(pt), sp, pt[1 - sp[0]]))
    by_h = {s[0]: s for s in segs}
    for th, t_new in totals.items():
        tot = by_h.get(th)
        if not tot or tot[1] is None:
            continue
        ax, lo, hi, _ = tot[2]
        pool = [s for s in segs if s[1] == tot[1] and s[2][0] == ax and s[0] != th
                and s[2][1] >= lo - 0.1 and s[2][2] <= hi + 0.1 and s[2][2] - s[2][1] < hi - lo - 0.5
                and abs(s[3] - tot[3]) <= 0.6 * (hi - lo)]
        # Giá trị mới của một đoạn: lệnh của chính nó, hoặc của kích thước khác đo đúng đoạn đó
        def _new_of(s: Any) -> Tuple[float, str]:
            if s[0] in target:
                return target[s[0]], s[0]
            for o in pool:
                if o[0] in target and abs(o[2][1] - s[2][1]) <= 0.1 and abs(o[2][2] - s[2][2]) <= 0.1:
                    return target[o[0]], o[0]
            return s[2][3], ""

        best: List[Any] = []

        def _walk(cur: float, path: List[Any]) -> None:
            nonlocal best
            if abs(cur - hi) <= 0.1:
                if sum(1 for s in path if s[0] in target) > sum(1 for s in best if s[0] in target) or not best:
                    best = list(path)
                return
            if len(path) >= 12:
                return
            seen: Set[float] = set()
            for s in sorted((x for x in pool if abs(x[2][1] - cur) <= 0.1), key=lambda x: x[0] not in target):
                k = round(s[2][2], 1)
                if k not in seen:
                    seen.add(k)
                    _walk(s[2][2], path + [s])

        _walk(lo, [])
        if len(best) < 3:
            continue
        vals = [(_new_of(s), s) for s in best]
        free = [(own, s) for (_v, own), s in vals if own and all(abs(s[2][3] - a) > 0.05 for a in asked)]
        err = t_new - sum(v for (v, _o), _s in vals)
        if not free or abs(err) <= 0.05 or len({round(s[2][3], 1) for _o, s in free}) != 1:
            continue
        for own, s in free:
            nv = round(target[own] + err / len(free), 3)
            if nv <= 1.0:
                break
            for u in ues:
                if str(u.get("target_dim_handle") or "").upper() == own:
                    logger.info("Chain %s -> %g: remainder %s %g -> %g", th, t_new, own, target[own], nv)
                    u["new_measurement"] = nv
            for v in (edit_batch.get("dimension_verifications") or []) + (edit_batch.get("soft_dimension_verifications") or []):
                if str(v.get("handle") or "").upper() == own:
                    v["expected_measurement"] = nv
        target = {str(u.get("target_dim_handle") or "").upper(): float(u["new_measurement"]) for u in ues
                  if u.get("new_measurement") is not None and not u.get("concentric_center")}


def _align_half_bar_holes(doc: Any, edit_batch: Dict[str, Any], sheets: List[Dict[str, Any]]) -> None:
    """Thanh nửa 54 | 220 | 207.5 = 481.5 nằm thẳng hàng với thanh dài 54 | 220 x 4 | 54 = 988: khi thanh dài còn 790 thì bước lỗ
    thành 170.5, lỗ trên thanh nửa phải theo đúng bước đó (54 | 170.5 | 155.5) chứ không giữ 220 hay chia đôi phần giảm."""
    ues = edit_batch.get("universal_dimension_edits") or []
    boxes = [tuple(float(v) for v in s["bbox"][:4]) for s in sheets if len(s.get("bbox") or []) >= 4]
    segs: List[Dict[str, Any]] = []
    for e in doc.modelspace().query("DIMENSION"):
        h = str(e.dxf.handle).upper()
        sp = _dim_axis_span(doc, h) if (e.dimtype & 7) in (0, 1) else None
        if not sp or sp[2] - sp[1] <= 0.5:
            continue
        q = (float(e.dxf.defpoint2[0]), float(e.dxf.defpoint2[1]))
        hit = [b for b in boxes if b[0] <= q[0] <= b[2] and b[1] <= q[1] <= b[3]]
        if not hit:
            continue
        segs.append({"h": h, "ax": sp[0], "lo": sp[1], "hi": sp[2], "v": sp[3], "q": q[1 - sp[0]], "d": e,
                     "line": round(float(e.dxf.defpoint[1 - sp[0]]), 1),
                     "box": min(hit, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))})
    by_h = {s["h"]: s for s in segs}

    def chain_of(t: Dict[str, Any]) -> List[Dict[str, Any]]:
        pool: Dict[float, List[Dict[str, Any]]] = {}
        for s in segs:
            if s["h"] != t["h"] and s["box"] == t["box"] and s["ax"] == t["ax"] and s["lo"] >= t["lo"] - 0.1 and s["hi"] <= t["hi"] + 0.1 \
                    and abs(s["q"] - t["q"]) <= 0.6 * (t["hi"] - t["lo"]):
                pool.setdefault(s["line"], []).append(s)
        for row in pool.values():
            row.sort(key=lambda s: s["lo"])
            if (len(row) >= 3 and abs(row[0]["lo"] - t["lo"]) <= 0.1 and abs(row[-1]["hi"] - t["hi"]) <= 0.1
                    and all(abs(a["hi"] - b["lo"]) <= 0.1 for a, b in zip(row, row[1:]))):
                return row
        return []

    bar_rows: List[Dict[str, Any]] = edit_batch.setdefault("_bar_rows", [])   # cho _sync_undimensioned_bars
    even: List[Tuple[float, float, float]] = []   # (mép, bước cũ, bước mới) của thanh dài
    halves: List[Tuple[Dict[str, Any], Dict[str, Any], List[Dict[str, Any]]]] = []
    for ue in ues:
        t = by_h.get(str(ue.get("target_dim_handle") or "").upper())
        if t is None or ue.get("concentric_center") or ue.get("new_measurement") is None:
            continue
        row = chain_of(t)
        inner = [s["v"] for s in row[1:-1]]
        if len(row) >= 5 and max(inner) - min(inner) <= 0.12 and abs(row[0]["v"] - row[-1]["v"]) <= 0.12:
            m = row[0]["v"]
            p_n = (float(ue["new_measurement"]) - 2.0 * m) / len(inner)
            even.append((m, inner[0], p_n))
            if abs(p_n - inner[0]) > 0.01:
                bar_rows.append({"ax": t["ax"], "L": t["v"], "L2": float(ue["new_measurement"]),
                                 "off": [m + i * inner[0] for i in range(len(inner) + 1)],
                                 "off2": [m + i * p_n for i in range(len(inner) + 1)],
                                 "scope": {str(h).upper() for h in ue.get("scope_entity_handles") or []}})
        elif len(row) == 3:
            halves.append((ue, t, row))
    for ue, t, row in halves:
        for m, p_old, p_new in even:
            if abs(p_new - p_old) <= 0.01 or p_new <= 20.0:
                continue
            seq = row if abs(row[0]["v"] - m) <= 0.12 else row[::-1]
            if abs(seq[0]["v"] - m) > 0.12 or abs(seq[1]["v"] - p_old) > 0.12:
                continue
            rest = round(float(ue["new_measurement"]) - m - p_new, 3)
            if rest <= 5.0:
                continue
            bar_rows.append({"ax": t["ax"], "L": t["v"], "L2": float(ue["new_measurement"]), "off": [m, m + p_old],
                             "off2": [m, m + p_new], "scope": {str(h).upper() for h in ue.get("scope_entity_handles") or []}})
            fixed_lo = seq is row   # đầu có mép 54 đứng yên, phần còn lại dời theo
            new_ues = []
            for s, val in ((seq[1], round(p_new, 3)), (seq[2], rest)):
                f2, f3 = float(s["d"].dxf.defpoint2[s["ax"]]), float(s["d"].dxf.defpoint3[s["ax"]])
                first_fixed = (f2 <= f3) == fixed_lo
                mid = (s["lo"] + s["hi"]) * 0.5
                n_ue = {k: v for k, v in ue.items() if k not in ("explicit_delta", "moving_side_limit_axis")}
                n_ue.update({"target_dim_handle": s["h"], "new_measurement": val, "anchor_mode": "xline1" if first_fixed else "xline2",
                             "symmetric": False, "cut_zone_tolerance": 0.5,
                             "anchor_point": [round(mid, 3), round(s["q"], 3)] if s["ax"] == 0 else [round(s["q"], 3), round(mid, 3)],
                             "scope_entity_handles": list(ue.get("scope_entity_handles") or [])})
                new_ues.append(n_ue)
            # Bước lỗ có thể đã có lệnh riêng (quy tắc 220 -> 173): lệnh mới THAY lệnh đó, không thì bị trừ hai lần
            mine = {n["target_dim_handle"] for n in new_ues}
            for old_ue in [u for u in ues if u is not ue and str(u.get("target_dim_handle") or "").upper() in mine]:
                for n in new_ues:
                    n["scope_entity_handles"] = list(dict.fromkeys(
                        n["scope_entity_handles"] + list(old_ue.get("scope_entity_handles") or [])))
                ues.remove(old_ue)
            i = next(k for k, u in enumerate(ues) if u is ue)
            ues[i:i + 1] = new_ues
            _withdraw_hole_moves(edit_batch, set(new_ues[0]["scope_entity_handles"]), {s["h"] for s in row}, t["ax"],
                                 {seq[0]["h"]: seq[0]["v"], seq[1]["h"]: p_new, seq[2]["h"]: rest})
            rf = edit_batch.setdefault("dimension_handles_to_refresh", [])
            if t["h"] not in rf:
                rf.append(t["h"])
            logger.info("Half bar %s: holes follow the full bar pitch %.2f -> %.2f", t["h"], p_old, p_new)
            break
    _split_block_cuts_by_pitch(doc, edit_batch, even)


def _withdraw_hole_moves(edit_batch: Dict[str, Any], scope: Set[str], dim_hs: Set[str], ax: int,
                         expected: Dict[str, float]) -> None:
    """Bước trước đã đổi lệnh bước lỗ thành phép DỜI LỖ giữ nguyên mép. Khi cả thanh được kéo lại theo chuỗi mới thì phải rút
    các phép dời đó, không thì lỗ bị dời hai lần (220 -> 173 -> 126)."""
    kept: List[Dict[str, Any]] = []
    for op in edit_batch.get("isometric_stretches") or []:
        disp = op.get("displacement") or [0.0, 0.0]
        along = abs(float(disp[ax])) > 1e-6 and abs(float(disp[1 - ax])) <= 1e-6
        if along and op.get("dim_handle"):
            if str(op["dim_handle"]).upper() in dim_hs:
                continue
        elif along:
            rest = [h for h in op.get("target_handles") or [] if str(h).upper() not in scope]
            if not rest:
                continue
            if len(rest) != len(op["target_handles"]):
                op = dict(op, target_handles=rest)
        kept.append(op)
    if edit_batch.get("isometric_stretches"):
        edit_batch["isometric_stretches"] = kept
    refresh = edit_batch.setdefault("dimension_handles_to_refresh", [])
    for v in edit_batch.get("dimension_verifications") or []:
        h = str(v.get("handle") or "").upper()
        if h in expected:
            v["expected_measurement"] = round(expected[h], 3)
    refresh.extend(h for h in sorted(dim_hs) if h not in refresh)


def _split_block_cuts_by_pitch(doc: Any, edit_batch: Dict[str, Any], even: List[Tuple[float, float, float]]) -> None:
    """Khối phôi trên tờ cắt laser chỉ được cắt một chỗ rồi co cả 188 mm vào đó: hàng lỗ thành 220 | 126 | 126 | 220. Chia lượng co
    theo từng bước lỗ đúng như thanh thật; phần còn lại nằm ở đoạn mép dài."""
    out: List[Dict[str, Any]] = []
    for op in edit_batch.get("block_deformations") or []:
        disp = [float(v) for v in (op.get("displacement") or [0.0, 0.0])[:2]]
        ax = 0 if abs(disp[0]) > 1e-9 else 1
        name = str(op.get("block_name") or "")
        if op.get("neg_handles") or op.get("pos_handles") or abs(disp[1 - ax]) > 1e-9 or name not in doc.blocks:
            out.append(op)
            continue
        cs: List[float] = []
        xs: List[float] = []
        for e in doc.blocks[name]:
            if e.dxftype() == "CIRCLE":
                c = float(e.dxf.center[ax])
                if not any(abs(c - v) <= 0.05 for v in cs):
                    cs.append(c)
            elif e.dxftype() == "LWPOLYLINE":
                xs += [float(q[ax]) for q in e.get_points("xy")]
            elif e.dxftype() == "LINE":
                xs += [float(e.dxf.start[ax]), float(e.dxf.end[ax])]
        cs.sort()
        cuts: List[Tuple[float, float]] = []
        if len(cs) >= 2 and xs:
            for a, b in zip(cs, cs[1:]):
                hit = next((pn - po for _m, po, pn in even if abs(b - a - po) <= 0.12), None)
                if hit is not None:
                    cuts.append(((a + b) * 0.5, hit))
            left = disp[ax] - sum(d for _c, d in cuts)
            if cuts and abs(left) > 0.01:
                lo_gap, hi_gap = cs[0] - min(xs), max(xs) - cs[-1]
                if max(lo_gap, hi_gap) + left <= 5.0:
                    cuts = []
                else:
                    cuts.append(((cs[0] + min(xs)) * 0.5 if lo_gap >= hi_gap else (cs[-1] + max(xs)) * 0.5, left))
        if len(cuts) < 2:
            out.append(op)
            continue
        done: List[Tuple[float, float]] = []
        for c, d in cuts:
            # mỗi lần cắt đẩy hai bên ngược nhau một nửa: chỗ cắt sau tính theo vị trí đã dời
            now = c + sum((0.5 if c > c0 else -0.5) * d0 for c0, d0 in done)
            done.append((c, d))
            out.append(dict(op, cut_origin=[round(now, 4), 0.0] if ax == 0 else [0.0, round(now, 4)],
                            displacement=[round(d, 4), 0.0] if ax == 0 else [0.0, round(d, 4)]))
    if out:
        edit_batch["block_deformations"] = out


def _sync_undimensioned_bars(doc: Any, msp: Any, edit_batch: Dict[str, Any], sheets: List[Dict[str, Any]],
                             skip_boxes: Optional[List[Tuple[float, float, float, float]]] = None) -> None:
    """Thanh 988x25 đổi thành 790x30, bước lỗ 220 -> 170.5 ở tờ chi tiết; trên hình lắp ráp thanh đó không ghi bề rộng, không ghi bước
    lỗ nên chỉ hai mép dời, bề rộng và các lỗ trong đứng yên. Hình nào đúng dài x rộng của thanh vừa sửa (khung chữ nhật hoặc hai
    nét song song) thì plugin đặt lại bề rộng, mép trong và tâm lỗ theo thanh ở tờ chi tiết."""
    rows = edit_batch.pop("_bar_rows", None) or []
    ues = edit_batch.get("universal_dimension_edits") or []
    boxes = [tuple(float(v) for v in s["bbox"][:4]) for s in sheets if len(s.get("bbox") or []) >= 4]

    def on_sheet(x: float, y: float) -> bool:
        return any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes) and not any(
            b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in skip_boxes or [])

    # Hình chữ nhật và cặp nét song song: (nét biên, trục dài, đầu thấp, đầu cao, mép rộng thấp, mép rộng cao)
    figs: List[Tuple[List[str], int, float, float, float, float]] = []
    lines: Dict[Tuple[int, float, float], List[Tuple[float, str]]] = {}
    marks: List[Tuple[str, float, float, float]] = []      # nét nhỏ quanh tâm lỗ: (handle, x, y, cỡ)
    ends: List[Tuple[str, Tuple[float, float], Tuple[float, float]]] = []
    cache: Dict[str, Tuple[float, float, float, float]] = {}
    for e in msp.query("LINE LWPOLYLINE CIRCLE ARC INSERT"):
        h, tp = str(e.dxf.handle).upper(), e.dxftype()
        if tp == "LWPOLYLINE":
            q = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
            xs, ys = sorted({round(p[0], 2) for p in q}), sorted({round(p[1], 2) for p in q})
            if len(q) in (4, 5) and len(xs) == 2 and len(ys) == 2 and on_sheet(*q[0]):
                if xs[1] - xs[0] >= ys[1] - ys[0]:
                    figs.append(([h], 0, xs[0], xs[1], ys[0], ys[1]))
                else:
                    figs.append(([h], 1, ys[0], ys[1], xs[0], xs[1]))
        elif tp == "LINE":
            a, b = (float(e.dxf.start[0]), float(e.dxf.start[1])), (float(e.dxf.end[0]), float(e.dxf.end[1]))
            ends.append((h, a, b))
            ln = math.hypot(a[0] - b[0], a[1] - b[1])
            ax = 0 if abs(a[1] - b[1]) <= 0.01 else (1 if abs(a[0] - b[0]) <= 0.01 else None)
            if ax is not None and ln >= 40.0 and on_sheet(*a) and not _is_axis_line(e, doc):
                lines.setdefault((ax, round(min(a[ax], b[ax]), 1), round(max(a[ax], b[ax]), 1)), []).append((a[1 - ax], h))
            elif ln < 40.0:
                marks.append((h, (a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5, ln))
        elif tp == "CIRCLE":
            marks.append((h, float(e.dxf.center[0]), float(e.dxf.center[1]), 2.0 * float(e.dxf.radius)))
        else:
            bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
            if bb and tp == "INSERT":
                marks.append((h, (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5, max(bb[2] - bb[0], bb[3] - bb[1])))
            elif tp == "ARC":
                marks.append((h, float(e.dxf.center[0]), float(e.dxf.center[1]), 2.0 * float(e.dxf.radius)))
    for (ax, lo, hi), row in lines.items():
        for i, (v1, h1) in enumerate(row):
            for v2, h2 in row[i + 1:]:
                if 5.0 <= abs(v1 - v2) <= 120.0:
                    figs.append(([h1, h2], ax, lo, hi, min(v1, v2), max(v1, v2)))

    # Mẫu thanh: dài, rộng (cũ -> mới) và vị trí lỗ tính từ mép có lỗ đầu tiên
    wide, longs = [], []
    for ue in ues:
        sp = _dim_axis_span(doc, str(ue.get("target_dim_handle") or ""))
        if not sp or ue.get("concentric_center") or ue.get("new_measurement") is None:
            continue
        sc = {str(h).upper() for h in ue.get("scope_entity_handles") or []}
        if 5.0 <= sp[3] <= 120.0 and abs(float(ue["new_measurement"]) - sp[3]) > 0.01:
            wide.append((sp[0], sp[3], float(ue["new_measurement"]), sc))
        elif sp[3] >= 100.0:
            longs.append({"ax": sp[0], "L": sp[3], "L2": float(ue["new_measurement"]), "off": [], "off2": [], "scope": sc})
    known: Dict[Tuple[float, float], Dict[str, Any]] = {}
    clash: Set[Tuple[float, float]] = set()
    for t in rows + longs:
        w = next(((o, n) for ax, o, n, sc in wide if ax != t["ax"] and t["L"] >= 8.0 * o and sc & t["scope"]), None)
        if w is None and t["off"]:
            r = next((f for f in figs if f[1] == t["ax"] and abs(f[3] - f[2] - t["L"]) <= 0.2 and set(f[0]) <= t["scope"]), None)
            w = (r[5] - r[4], r[5] - r[4]) if r else None
        if w is None:
            continue
        key = (round(t["L"], 1), round(w[0], 1))
        cur = known.get(key)
        if cur is None:
            known[key] = dict(t, w=w[0], w2=w[1])
        elif abs(cur["L2"] - t["L2"]) > 0.05 or (abs(cur["w2"] - w[1]) > 0.05 and cur["w2"] != cur["w"] and w[1] != w[0]):
            clash.add(key)          # một cỡ thanh mà hai kết quả: không đủ chắc để suy ra
        elif cur["w2"] == cur["w"] and w[1] != w[0]:
            cur["w2"] = w[1]
    ops: List[Dict[str, Any]] = []
    for key, t in known.items():
        if key in clash:
            continue
        for hs, ax, lo, hi, p0, p1 in figs:
            if abs(hi - lo - t["L"]) > 0.2 or abs(p1 - p0 - t["w"]) > 0.06:
                continue
            on_bar = [m for m in marks if p0 - 0.1 <= m[2 - ax] <= p1 + 0.1 and m[3] <= 2.5 * t["w"] and lo < m[1 + ax] < hi]

            def at(pos: float) -> List[str]:
                return [m[0] for m in on_bar if abs(m[1 + ax] - pos) <= 0.3]

            best: Optional[Tuple[int, bool, List[Dict[str, Any]]]] = None
            for keep_low in (True, False):
                found = [(at(lo + o if keep_low else hi - o), n) for o, n in zip(t["off"], t["off2"])]
                n_hit = sum(1 for f, _n in found if f)
                if n_hit >= 2 and (best is None or n_hit > best[0]):
                    best = (n_hit, keep_low, [{"handles": f, "offset": round(n, 4)} for f, n in found if f])
            widen = abs(t["w2"] - t["w"]) > 0.01
            if best is None and not widen:
                continue
            corners = [(p, v) if ax == 0 else (v, p) for p in (lo, hi) for v in (p0, p1)]
            caps = [h for h, a, b in ends if h not in hs and all(
                any(math.hypot(q[0] - c[0], q[1] - c[1]) <= 0.1 for c in corners) for q in (a, b))] if len(hs) == 2 else []
            # Nét gốc có thể vẽ 481.43 cho thanh ghi 481.5: giữ phần lệch đó, không kéo đầu thanh lấn vào thanh bên cạnh
            e0 = doc.entitydb.get(hs[0])
            raw = [float(q[ax]) for q in ((e0.dxf.start, e0.dxf.end) if e0.dxftype() == "LINE" else e0.get_points("xy"))]
            new_len = max(raw) - min(raw) + t["L2"] - t["L"]
            ops.append({"outline_handles": hs + caps, "axis": ax, "keep_low": best[1] if best else True,
                        "new_length": round(new_len, 6) if best else 0.0, "new_width": round(t["w2"], 4) if widen else 0.0,
                        "max_length_fix": round(abs(t["w2"] - t["w"]) + 0.6, 3), "holes": best[2] if best else []})
    if ops:
        edit_batch["bar_syncs"] = ops
        logger.info("Undimensioned bars synced: %d figures %s", len(ops), sorted(known))


def _follow_nesting_margins(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> None:
    """Số lề trên tờ xếp phôi (mép tôn -> phôi ngoài cùng): xếp lại lưới thì chân ở phôi phải sang mép lưới MỚI. Để plugin tự
    neo thì chân đi theo đúng phôi cũ, nay nằm giữa tấm (9 -> 1171.5)."""
    for op in edit_batch.get("nesting_grids") or []:
        name = str(op.get("piece_block_name") or "")
        places = op.get("placements") or []
        if not op.get("direct_insert_handles") or not places or name not in doc.blocks:
            continue
        cache: Dict[str, Tuple[float, float, float, float]] = {}
        old = [b for b in (_dxf_entity_bbox(doc.entitydb.get(str(h)), doc=doc, _blk_local_cache=cache)
                           for h in op["direct_insert_handles"] if doc.entitydb.get(str(h)) is not None) if b]
        pts = [(float(q[0]), float(q[1])) for e in doc.blocks[name] if e.dxftype() == "LWPOLYLINE" for q in e.get_points("xy")]
        pts += [(float(q[0]), float(q[1])) for e in doc.blocks[name] if e.dxftype() == "LINE" for q in (e.dxf.start, e.dxf.end)]
        if not old or not pts:
            continue
        o_box = [min(b[0] for b in old), min(b[1] for b in old), max(b[2] for b in old), max(b[3] for b in old)]
        lo, hi = [min(p[k] for p in pts) for k in (0, 1)], [max(p[k] for p in pts) for k in (0, 1)]
        n_box = [0.0] * 4
        for k, key in enumerate(("x", "y")):
            grow = sum(float(b["displacement"][k]) for b in edit_batch.get("block_deformations") or [] if b.get("block_name") == name)
            n_box[k] = min(float(p[key]) for p in places) + lo[k] - grow * 0.5
            n_box[k + 2] = max(float(p[key]) for p in places) + hi[k] + grow * 0.5
        drop: Set[str] = set()
        ops: List[Dict[str, Any]] = []
        for dm in msp.query("DIMENSION"):
            h = str(dm.dxf.handle).upper()
            sp = _dim_axis_span(doc, h) if (dm.dimtype & 7) in (0, 1) else None
            if not sp:
                continue
            ax = sp[0]
            feet = [(float(q[0]), float(q[1])) for q in (dm.dxf.defpoint2, dm.dxf.defpoint3)]
            sides = []
            for q in feet:
                near = o_box[1 - ax] - 15.0 <= q[1 - ax] <= o_box[3 - ax] + 15.0
                sides.append(next((s for s in (ax, ax + 2) if near and abs(q[ax] - o_box[s]) <= 0.05), None))
            if (sides[0] is None) == (sides[1] is None):
                continue   # không phải lề tôn - phôi (kích thước trong phôi hoặc cả lưới)
            i = 0 if sides[0] is not None else 1
            mine, other, side = feet[i], feet[1 - i], sides[i]
            if o_box[ax] + 0.05 < other[ax] < o_box[ax + 2] - 0.05 or abs(mine[ax] - other[ax]) > 0.3 * (o_box[ax + 2] - o_box[ax]):
                continue
            shift = n_box[side] - o_box[side]
            after = abs(mine[ax] + shift - other[ax])
            if after < 0.05 or (mine[ax] + shift > other[ax]) != (mine[ax] > other[ax]):
                continue
            drop.add(h)
            if abs(shift) > 1e-6:
                u = [0.0, 0.0]
                u[ax] = 1.0 if mine[ax] > other[ax] else -1.0
                d = [0.0, 0.0]
                d[ax] = round(shift, 4)
                ops.append({"target_handles": [], "dim_handle": h, "axis_vector": u, "displacement": d,
                            "cut_origin": [round((mine[0] + other[0]) * 0.5, 4), round((mine[1] + other[1]) * 0.5, 4)]})
        if drop:
            # phép tự soát đọc danh sách này: lề đổi là do xếp lại phôi, không phải sửa nhầm
            edit_batch["nesting_margin_dims"] = sorted(drop | set(edit_batch.get("nesting_margin_dims") or []))
            edit_batch["isometric_stretches"] = list(edit_batch.get("isometric_stretches") or []) + ops
            edit_batch["dimension_handles_to_refresh"] = [
                r for r in edit_batch.get("dimension_handles_to_refresh") or [] if str(r).upper() not in drop]
            logger.info("Nesting sheet %s: %d margin dimensions follow the new grid", name, len(drop))


def _drop_ring_wall_dims_covered_by_ring(doc: Any, edit_batch: Dict[str, Any]) -> None:
    """Vành cung quạt đổi bán kính kèm độ dày (target_ring_thickness): kích thước độ dày ghi ngang ở đầu vành (25) có hai
    chân nằm trên hai cung đó. Kéo thẳng thêm lần nữa theo phương ngang sẽ xô lệch đầu cung -> bỏ lệnh kéo thẳng ấy."""
    ues = edit_batch.get("universal_dimension_edits") or []
    keep: List[Dict[str, Any]] = []
    for ue in ues:
        d = doc.entitydb.get(str(ue.get("target_dim_handle") or ""))
        covered = False
        if not ue.get("concentric_center") and d is not None and (d.dimtype & 7) in (0, 1):
            feet = [d.dxf.defpoint2, d.dxf.defpoint3]
            for rg in ues:
                cc, rt = rg.get("concentric_center"), rg.get("target_ring_thickness")
                if not cc or rt is None or abs(float(rt) - float(ue.get("new_measurement") or 0.0)) > 0.05:
                    continue
                radii = []
                for h in rg.get("scope_entity_handles") or []:
                    c = doc.entitydb.get(str(h))
                    if c is not None and c.dxftype() in ("ARC", "CIRCLE") and math.hypot(
                            float(c.dxf.center[0]) - float(cc[0]), float(c.dxf.center[1]) - float(cc[1])) <= 1.0:
                        radii.append(float(c.dxf.radius))
                on = []
                for p in feet:
                    rr = math.hypot(float(p[0]) - float(cc[0]), float(p[1]) - float(cc[1]))
                    on.append(next((round(r, 2) for r in radii if abs(r - rr) <= 0.1), None))
                if None not in on and on[0] != on[1]:
                    covered = True
                    break
        if covered:
            logger.info("Dropped wall dim %s: covered by ring thickness edit", ue.get("target_dim_handle"))
            rf = edit_batch.setdefault("dimension_handles_to_refresh", [])
            if ue["target_dim_handle"] not in rf:
                rf.append(ue["target_dim_handle"])
        else:
            keep.append(ue)
    edit_batch["universal_dimension_edits"] = keep


def _complete_post_profile_scopes(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> None:
    """Chân / trụ có vòng cổ: trục 25, vòng cổ 36, thân côn, vòng cổ dưới. Bộ chia hình chiếu coi vòng cổ là chi tiết khác nên
    chỉ một khúc của chân dày lên, khúc còn lại đứng yên, cung bo hở khỏi vòng cổ. Nét chạm đầu nhau, nằm gọn trong dải của
    chân và đối xứng qua trục chân là cùng một thân: đưa hết vào lệnh kéo độ dày của chân."""
    ues = edit_batch.get("universal_dimension_edits") or []
    jobs = []
    for ue in ues:
        if ue.get("concentric_center") or not ue.get("scope_entity_handles"):
            continue
        h = str(ue.get("target_dim_handle") or "")
        sp = _dim_axis_span(doc, h)
        if sp and 4.0 <= sp[2] - sp[1] <= 80.0:
            jobs.append((ue, sp))
    if not jobs:
        return
    cache: Dict[str, Tuple[float, float, float, float]] = {}
    pool = []
    for e in msp:
        tp = e.dxftype()
        if tp not in ("LINE", "ARC", "LWPOLYLINE"):
            continue
        bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
        if not bb:
            continue
        if tp == "LINE":
            pts = [(e.dxf.start[0], e.dxf.start[1]), (e.dxf.end[0], e.dxf.end[1])]
        elif tp == "ARC":
            pts = [(e.start_point[0], e.start_point[1]), (e.end_point[0], e.end_point[1])]
        else:
            pts = [(p[0], p[1]) for p in e.get_points("xy")]
        pool.append((str(e.dxf.handle).upper(), bb, [(float(a), float(b)) for a, b in pts], tp))
    for ue, (ax, lo, hi, _m) in jobs:
        w, mid = hi - lo, (lo + hi) * 0.5
        d = doc.entitydb.get(str(ue["target_dim_handle"]))
        foot_v = [float(p[1 - ax]) for p in (d.dxf.defpoint2, d.dxf.defpoint3)]
        near = [t for t in pool if t[1][ax] >= lo - 0.5 * w and t[1][ax + 2] <= hi + 0.5 * w
                and abs((t[1][1 - ax] + t[1][3 - ax]) * 0.5 - sum(foot_v) * 0.5) <= 60.0 * w]
        scope = {str(x).upper() for x in ue["scope_entity_handles"]}
        # hạt giống: nét của chân đã nằm trong lệnh, có mép đúng mặt chân
        seeds = [t for t in near if t[0] in scope and any(
            abs(p[ax] - f) <= 0.1 for p in t[2] for f in (lo, hi))]
        if not seeds:
            continue
        grid: Dict[Tuple[int, int], List[int]] = {}
        for i, t in enumerate(near):
            for p in t[2]:
                grid.setdefault((int(p[0] // 1.0), int(p[1] // 1.0)), []).append(i)
        idx = {t[0]: i for i, t in enumerate(near)}
        seen = {idx[t[0]] for t in seeds}
        stack = list(seen)
        while stack:
            for p in near[stack.pop()][2]:
                gx, gy = int(p[0] // 1.0), int(p[1] // 1.0)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for j in grid.get((gx + dx, gy + dy), ()):
                            if j not in seen and any(math.hypot(p[0] - q[0], p[1] - q[1]) <= 0.15 for q in near[j][2]):
                                seen.add(j)
                                stack.append(j)
        # Miếng đế / vòng cổ: cung bo của chân kết thúc ở GIỮA nét ngang của nó (chữ T), không chạm đầu nét nào
        wide = set(seen)
        grown = True
        while grown:
            grown = False
            for j, t in enumerate(near):
                if j in wide:
                    continue
                for i in list(wide):
                    a, b = near[i], t
                    if any(math.hypot(p[0] - q[0], p[1] - q[1]) <= 0.15 for p in a[2] for q in b[2]) or any(
                            len(s[2]) == 2 and s[3] == "LINE" and _dist_to_polyline(p, s[2]) <= 0.15
                            for s, o in ((a, b), (b, a)) for p in o[2]):
                        wide.add(j)
                        grown = True
                        break

        def is_leg(parts: List[Any]) -> bool:
            b0, b1 = min(t[1][ax] for t in parts), max(t[1][ax + 2] for t in parts)
            v0, v1 = min(t[1][1 - ax] for t in parts), max(t[1][3 - ax] for t in parts)
            # chân thật: dài hơn hẳn bề dày, rộng ra ở vòng cổ, và đối xứng qua trục đang đo
            return v1 - v0 >= 3.0 * w and b1 - b0 >= 1.1 * w and abs((b0 + b1) * 0.5 - mid) <= 0.06 * w

        body = [near[i] for i in wide]
        if not is_leg(body):
            body = [near[i] for i in seen]
            if not is_leg(body):
                continue
        add = [t[0] for t in body if t[0] not in scope]
        # nét đã thuộc lệnh khác đo cùng dải này thì để lệnh đó lo
        other = {str(x).upper() for u2, s2 in jobs if u2 is not ue and s2[0] == ax and abs((s2[1] + s2[2]) * 0.5 - mid) <= 0.3 * w
                 for x in (u2.get("scope_entity_handles") or [])}
        add = [h for h in add if h not in other]
        if add:
            ue["scope_entity_handles"] = list(ue["scope_entity_handles"]) + add
            logger.info("Post profile %s: +%d touching entities of the same leg", ue["target_dim_handle"], len(add))


def _keep_ring_views_out_of_linear_edits(doc: Any, edit_batch: Dict[str, Any]) -> None:
    """Hình chiếu tròn đã được đổi theo đường kính (co đều quanh tâm). Lệnh kéo thẳng của hình chiếu đứng (nửa khung 481.5)
    mà ôm luôn hình tròn đó sẽ kéo nó lần nữa theo phương ngang: chân hai bên lọt vào trong vành, hàng lỗ ngang lệch hàng
    lỗ dọc. Bỏ nét của hình tròn khỏi lệnh kéo có hai chân kích thước nằm ngoài hình tròn."""
    ues = edit_batch.get("universal_dimension_edits") or []
    rings: List[Tuple[float, float, float, Set[str]]] = []
    for ue in ues:
        cc = ue.get("concentric_center")
        d = doc.entitydb.get(str(ue.get("target_dim_handle") or ""))
        if not cc or d is None:
            continue
        try:
            m = float(d.get_measurement())
        except Exception:
            continue
        r = m if (d.dimtype & 7) == 4 else m * 0.5
        rings.append((float(cc[0]), float(cc[1]), r * 1.15, {str(x).upper() for x in (ue.get("scope_entity_handles") or [])}))
    if not rings:
        return
    cache: Dict[str, Tuple[float, float, float, float]] = {}
    for ue in ues:
        if ue.get("concentric_center"):
            continue
        d = doc.entitydb.get(str(ue.get("target_dim_handle") or ""))
        if d is None or (d.dimtype & 7) not in (0, 1):
            continue
        feet = [(float(p[0]), float(p[1])) for p in (d.dxf.defpoint2, d.dxf.defpoint3)]
        scope = list(ue.get("scope_entity_handles") or [])
        drop: Set[str] = set()
        for cx, cy, r, rs in rings:
            if any(math.hypot(x - cx, y - cy) <= r for x, y in feet):
                continue
            for h in scope:
                hu = str(h).upper()
                if hu not in rs or hu in drop:
                    continue
                e = doc.entitydb.get(hu)
                bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache) if e is not None else None
                if bb and abs((bb[0] + bb[2]) * 0.5 - cx) <= r and abs((bb[1] + bb[3]) * 0.5 - cy) <= r:
                    drop.add(hu)
        if drop and len(drop) < len(scope):
            ue["scope_entity_handles"] = [h for h in scope if str(h).upper() not in drop]
            logger.info("Linear edit %s: dropped %d ring-view entities already resized by diameter",
                        ue.get("target_dim_handle"), len(drop))


def _extend_aligned_profile_bands(doc: Any, msp: Any, edit_batch: Dict[str, Any], blocked: Set[str],
                                  sheets: List[Dict[str, Any]], held: Optional[Set[str]] = None) -> None:
    """Hình chiếu gióng thẳng KHÔNG ghi số của chi tiết đang kéo: khung 549 nhìn bằng có số 549, nhìn đứng chỉ là thanh dày
    5 mm dài đúng từ mép này tới mép kia, không ghi số nào -> bị bỏ sót, hai hình chiếu lệch nhau. Dải mỏng cùng tờ có hai
    đầu trùng khít toạ độ với khoảng đo đang đổi là chính vật đó: đưa dải và mọi nét nằm trong dải (vít, lỗ khuất) vào
    cùng lệnh kéo để cắt - dời tại cùng toạ độ."""
    ues = edit_batch.get("universal_dimension_edits") or []
    boxes = [tuple(float(v) for v in s["bbox"][:4]) for s in sheets if len(s.get("bbox") or []) >= 4]
    if not ues or not boxes:
        return

    def _box_at(x: float, y: float) -> Optional[Tuple[float, float, float, float]]:
        hit = [b for b in boxes if b[0] <= x <= b[2] and b[1] <= y <= b[3]]
        return min(hit, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])) if hit else None

    cache: Dict[str, Tuple[float, float, float, float]] = {}
    pool: List[Tuple[str, str, Tuple[float, float, float, float]]] = []
    for e in msp:
        if e.dxftype() not in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE", "INSERT", "HATCH"):
            continue
        bb = _dxf_entity_bbox(e, doc=doc, _blk_local_cache=cache)
        if bb:
            pool.append((str(e.dxf.handle).upper(), e.dxftype(), tuple(float(v) for v in bb[:4])))
    by_h = {h: bb for h, _t, bb in pool}
    held = blocked if held is None else held
    used: Set[str] = {str(x).upper() for ue in ues for x in (ue.get("scope_entity_handles") or [])}
    busy: Set[str] = set(used)
    for key in ("stretches", "isometric_stretches", "rotations", "point_moves"):
        for op in edit_batch.get(key) or []:
            busy.update(str(x).upper() for x in (op.get("target_handles") or []))
    for op in edit_batch.get("skin_offsets") or []:
        busy.update(str(x).upper() for x in [op.get("handle"), op.get("ref_handle")] + list(op.get("neighbor_handles") or []) if x)
    taken: Set[str] = busy | {str(x).upper() for x in held}   # đang được lệnh khác dời, hoặc bắt buộc đứng yên
    busy |= {str(x).upper() for x in blocked}

    def _anchor_pt(h: str) -> Optional[Tuple[float, float]]:
        d = doc.entitydb.get(h)
        return (float(d.dxf.defpoint2[0]), float(d.dxf.defpoint2[1])) if d is not None else None

    feet: List[Tuple[int, float, float]] = []
    for dm in msp.query("DIMENSION"):
        fs = _dim_axis_span(doc, str(dm.dxf.handle).upper())
        if fs:
            feet += [(fs[0], float(q[fs[0]]), float(q[1 - fs[0]])) for q in (dm.dxf.defpoint2, dm.dxf.defpoint3)]

    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        sp = _dim_axis_span(doc, h)
        scope = [str(x).upper() for x in (ue.get("scope_entity_handles") or [])]
        pt = _anchor_pt(h) if sp else None
        sheet = _box_at(*pt) if pt else None
        sbb = [by_h[x] for x in scope if x in by_h]
        if sp is None or sheet is None or not sbb or ue.get("new_measurement") is None:
            continue
        ax, lo, hi, shown = sp
        delta = float(ue["new_measurement"]) - shown
        pa = 1 - ax
        v_lo, v_hi = min(b[pa] for b in sbb), max(b[pa + 2] for b in sbb)
        spans = [(lo, hi)]
        for v in edit_batch.get("dimension_verifications") or []:
            vh = str(v.get("handle") or "").upper()
            vsp = _dim_axis_span(doc, vh)
            vpt = _anchor_pt(vh) if vsp else None
            if (vsp and vsp[0] == ax and vpt and _box_at(*vpt) == sheet and vsp[1] <= lo + 0.05 and vsp[2] >= hi - 0.05
                    and abs(float(v.get("expected_measurement") or 0) - float(v.get("before_measurement") or 0) - delta) <= 0.1):
                spans.append((vsp[1], vsp[2]))
        near = [(hh, t, b) for hh, t, b in pool if hh not in busy
                and b[0] >= sheet[0] and b[1] >= sheet[1] and b[2] <= sheet[2] and b[3] <= sheet[3]]
        added: List[str] = []
        for s_lo, s_hi in sorted(set(spans)):
            span = s_hi - s_lo
            if span < 20.0:
                continue
            # Mức nét chạy suốt từ đầu này tới đầu kia (một nét, hoặc vài nét nối tiếp nhau)
            rows: Dict[Tuple[float, float], List[Tuple[float, float]]] = {}
            for hh, t, b in near:
                if t not in ("LINE", "LWPOLYLINE", "POLYLINE") or b[pa + 2] - b[pa] > 0.1 * span or b[ax + 2] - b[ax] < 0.1 * span:
                    continue
                if b[ax] < s_lo - 0.02 or b[ax + 2] > s_hi + 0.02:
                    continue
                if not (b[pa] >= v_hi - 0.05 or b[pa + 2] <= v_lo + 0.05):
                    continue  # nằm trong hình chiếu đang kéo: phạm vi đã được xét riêng
                if max(b[pa] - v_hi, v_lo - b[pa + 2]) > 2.5 * span:
                    continue
                rows.setdefault((round(b[pa], 2), round(b[pa + 2], 2)), []).append((b[ax], b[ax + 2]))
            full = []
            for (p0, p1), segs in rows.items():
                segs.sort()
                if abs(segs[0][0] - s_lo) > 0.02:
                    continue
                reach = segs[0][1]
                for a0, a1 in segs[1:]:
                    if a0 > reach + 0.05:
                        break
                    reach = max(reach, a1)
                if abs(reach - s_hi) <= 0.02:
                    full.append((p0, p1))
            full.sort()
            bands: List[List[float]] = []
            for p0, p1 in full:
                if bands and p1 - bands[-1][0] <= 0.1 * span:
                    bands[-1][1] = max(bands[-1][1], p1)
                else:
                    bands.append([p0, p1])
            for p0, p1 in bands:
                if p1 - p0 < 0.2:
                    continue  # một nét đơn (đường tâm, đường gióng) không phải vật thể
                for hh, _t, b in near:
                    if (hh not in busy and b[ax] >= s_lo - 0.05 and b[ax + 2] <= s_hi + 0.05
                            and b[pa] >= p0 - 0.05 and b[pa + 2] <= p1 + 0.05):
                        added.append(hh)
                        busy.add(hh)
            # Hình chiếu gióng thẳng cao hơn dải mỏng (khung nhìn bằng 490 x 1790), kể cả hình AI xếp nhầm là "không liên quan":
            # cụm nét nối liền có nét chạy suốt và hai đầu trùng đúng hai chân kích thước là chính vật đang kéo.
            pad = min(10.0, 0.02 * span)
            # Khoảng ngang trục mà phạm vi đang kéo thật sự chiếm. Không dùng khung bao cả phạm vi: một khối lẻ (hình 3D) trong phạm vi
            # kéo khung bao trùm luôn hình chiếu còn lại, khiến nó bị coi là "đã xét".
            own: List[List[float]] = []
            for q0, q1 in sorted((b[pa], b[pa + 2]) for b in sbb if b[ax] >= s_lo - pad and b[ax + 2] <= s_hi + pad):
                if own and q0 <= own[-1][1] + 0.1:
                    own[-1][1] = max(own[-1][1], q1)
                else:
                    own.append([q0, q1])
            free = [(hh, t, b) for hh, t, b in pool if hh not in taken and hh not in added   # (held, hoặc đã có lệnh khác dời)
                    and b[0] >= sheet[0] and b[1] >= sheet[1] and b[2] <= sheet[2] and b[3] <= sheet[3]
                    and b[ax] >= s_lo - pad and b[ax + 2] <= s_hi + pad and b[pa + 2] - b[pa] <= span
                    and all(b[pa] >= q1 - 0.05 or b[pa + 2] <= q0 + 0.05 for q0, q1 in own)
                    and min((max(b[pa] - q1, q0 - b[pa + 2]) for q0, q1 in own), default=9e9) <= 2.5 * span]
            # Lỗ của chính hình đang kéo bị sót khỏi phạm vi (chỉ kéo nét khuất, vòng tròn đứng yên): lỗ có chân kích thước đặt tại tâm
            for hh, t, b in pool:
                if (t not in ("CIRCLE", "INSERT") or hh in taken or hh in added or max(b[2] - b[0], b[3] - b[1]) > 30.0
                        or b[ax] < s_lo - 0.05 or b[ax + 2] > s_hi + 0.05):
                    continue
                ca, cp = (b[ax] + b[ax + 2]) * 0.5, (b[pa] + b[pa + 2]) * 0.5
                if (any(q0 - 0.05 <= b[pa] and b[pa + 2] <= q1 + 0.05 for q0, q1 in own)
                        and any(fx == ax and abs(fa - ca) <= 0.15 and abs(fp - cp) <= 5.0 for fx, fa, fp in feet)):
                    added.append(hh)
                    busy.add(hh)
                    taken.add(hh)
            left = {hh: b for hh, t, b in free if t in ("LINE", "LWPOLYLINE", "POLYLINE")
                    and b[ax] >= s_lo - 0.05 and b[ax + 2] <= s_hi + 0.05}
            # Nét dọc thanh có thể bị trụ đứng ngắt thành nhiều đoạn: chỉ cần cụm NỐI LIỀN từ đúng chân này tới đúng chân kia
            through = [hh for hh, b in left.items() if abs(b[ax] - s_lo) <= 0.02]
            for seed in through:
                if seed not in left:
                    continue
                comp, front = {seed: left.pop(seed)}, [seed]
                while front:
                    c = comp[front.pop()]
                    for hh in [k for k, b in left.items() if b[0] <= c[2] + 0.1 and b[2] >= c[0] - 0.1
                               and b[1] <= c[3] + 0.1 and b[3] >= c[1] - 0.1]:
                        comp[hh] = left.pop(hh)
                        front.append(hh)
                p0, p1 = min(b[pa] for b in comp.values()), max(b[pa + 2] for b in comp.values())
                if (len(comp) < 4 or p1 - p0 < 0.2 or p1 - p0 > span
                        or abs(max(b[ax + 2] for b in comp.values()) - s_hi) > 0.02
                        or sum(1 for b in comp.values() if b[ax + 2] - b[ax] <= 0.02 * span and b[pa + 2] - b[pa] > 0.1) < 2):
                    continue  # nét rời / đường gióng: không phải hình chiếu của một vật
                # Hình có cung lớn (khung 549 trên vòm chân 530): kéo ngang làm méo cung và lan sang chi tiết cong khác; cung có
                # luật riêng (dây cung, bán kính) nên không kéo ở đây.
                if any(t in ("ARC", "CIRCLE", "ELLIPSE", "SPLINE") and max(b[2] - b[0], b[3] - b[1]) > 0.15 * span
                       and b[pa] < p1 + 0.05 and b[pa + 2] > p0 - 0.05 and b[ax] < s_hi and b[ax + 2] > s_lo for hh, t, b in pool):
                    continue
                for hh, _t, b in free:
                    if hh not in taken and b[pa] >= p0 - 0.05 and b[pa + 2] <= p1 + 0.05:
                        added.append(hh)
                        busy.add(hh)
                        taken.add(hh)
                        left.pop(hh, None)
        if added:
            ue["scope_entity_handles"] = scope + added
            logger.info("Aligned projection %s: +%d nét của hình chiếu gióng thẳng không ghi số", h, len(added))


def _drop_redundant_total_edits(doc: Any, edit_batch: Dict[str, Any], understanding_focus: Dict[float, Set[str]]) -> None:
    """Kích thước TỔNG (122.5) chứa trọn đoạn người dùng yêu cầu (69) trên cùng trục, cùng lượng thay đổi: đoạn 69 kéo
    dài thì tổng tự dài theo. Giữ thêm lệnh sửa riêng cho tổng sẽ kéo hai lần (122.5 -> 124.5). Bỏ lệnh sửa tổng, chỉ
    kiểm chứng giá trị mới."""
    if not understanding_focus:
        return
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if len(ues) < 2:
        return
    focus_h = {str(h).upper() for hs in understanding_focus.values() for h in hs}
    focus_ues = []
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        if h in focus_h and ue.get("new_measurement") is not None:
            sp = _dim_axis_span(doc, h)
            if sp:
                focus_ues.append((sp, float(ue["new_measurement"]) - sp[3]))
    if not focus_ues:
        return
    keep, dropped = [], []
    verifs = list(edit_batch.get("dimension_verifications") or [])
    for ue in ues:
        h = str(ue.get("target_dim_handle") or "").upper()
        sp = _dim_axis_span(doc, h) if h not in focus_h and ue.get("new_measurement") is not None else None
        redundant = False
        if sp:
            delta = float(ue["new_measurement"]) - sp[3]
            for fsp, fdelta in focus_ues:
                if (fsp[0] == sp[0] and abs(fdelta - delta) <= 0.05 and sp[2] - sp[1] > fsp[2] - fsp[1] + 0.5
                        and sp[1] - 0.5 <= fsp[1] and fsp[2] <= sp[2] + 0.5):
                    redundant = True
                    break
        if redundant:
            dropped.append(h)
            verifs = [v for v in verifs if str(v.get("handle") or "").upper() != h]
            verifs.append({"handle": h, "before_measurement": round(sp[3], 3),
                           "expected_measurement": round(float(ue["new_measurement"]), 3)})
        else:
            keep.append(ue)
    if dropped:
        edit_batch["universal_dimension_edits"] = keep
        edit_batch["dimension_verifications"] = verifs
        logger.info("Redundant total edits dropped (đổi theo đoạn được sửa): %s", dropped)


def _retarget_to_focus_dims(
    doc: Any,
    edit_batch: Dict[str, Any],
    sheet_records: List[Dict[str, Any]],
    understanding_focus: Dict[float, Set[str]],
    resolve_view: Any,
) -> None:
    """Kế hoạch sửa một kích thước KHÁC (vd 292 tới tâm lỗ Ø40) rồi chỉ "kiểm chứng" kích thước người dùng nêu (282 tới
    tâm lỗ Ø12) sẽ đổi theo: nếu hai kích thước không chung chân thì kích thước người dùng nêu không thể đổi. Khi không lệnh
    sửa nào nhắm vào kích thước đang được nói tới, chuyển lệnh sửa cùng phương, cùng lượng thay đổi, cùng hình chiếu sang
    kích thước đó."""
    if not understanding_focus:
        return
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if not ues:
        return
    focus_all = {str(h).upper() for hs in understanding_focus.values() for h in hs}
    dim_rec: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for rec in sheet_records:
        for d in rec.get("dims") or []:
            dim_rec[str(d["handle"]).upper()] = (rec, d)
    verifs = {str(v.get("handle") or "").upper(): v for v in edit_batch.get("dimension_verifications") or []}
    changed = []
    for old_v, hs in understanding_focus.items():
        hs_u = {str(h).upper() for h in hs}
        if any(str(ue.get("target_dim_handle") or "").upper() in hs_u for ue in ues):
            continue
        # lượng thay đổi người dùng muốn: lấy từ kiểm chứng của chính các kích thước được nói tới
        deltas = []
        for h in hs_u:
            v = verifs.get(h)
            if v and v.get("expected_measurement") is not None:
                deltas.append(float(v["expected_measurement"]) - float(v.get("before_measurement") if v.get("before_measurement") is not None else old_v))
        if not deltas or abs(deltas[0]) < 1e-6:
            continue
        want = deltas[0]
        cands = sorted(h for h in hs_u if h in dim_rec and dim_rec[h][1].get("orientation") in ("Horizontal", "Vertical")
                       and abs(float(dim_rec[h][1].get("measurement") or 0.0) - old_v) <= 0.05)
        if not cands:
            continue
        for i, ue in enumerate(ues):
            th = str(ue.get("target_dim_handle") or "").upper()
            if th in focus_all or th not in dim_rec or ue.get("new_measurement") is None:
                continue
            trec, td = dim_rec[th]
            if abs((float(ue["new_measurement"]) - float(td.get("measurement") or 0.0)) - want) > 0.05:
                continue
            tvid = resolve_view(trec, td)
            pick = None
            for h in cands:
                rec, d = dim_rec[h]
                if d.get("orientation") == td.get("orientation") and resolve_view(rec, d) == tvid:
                    pick = h
                    break
            if pick is None:
                continue
            new_ue = {k: v for k, v in ue.items() if k not in ("target_dim_handle", "anchor_point", "moving_side_limit_axis")}
            new_ue["target_dim_handle"] = pick
            new_ue["new_measurement"] = round(old_v + want, 4)
            ues[i] = new_ue
            # kích thước bị bỏ không còn được sửa trực tiếp: để bộ kiểm tra đo thật, không ép kỳ vọng cũ
            edit_batch["dimension_verifications"] = [v for v in edit_batch.get("dimension_verifications") or []
                                                     if str(v.get("handle") or "").upper() != th]
            changed.append((th, pick))
            break
    if changed:
        edit_batch["universal_dimension_edits"] = ues
        logger.info("Focus retarget: chuyển lệnh sửa %s sang kích thước người dùng nói tới", changed)


def _stray_view_dim(doc: Any, handle: str, sheet_records: List[Dict[str, Any]]) -> Optional[Tuple[Dict[str, Any], List[str]]]:
    """Hình chiếu người vẽ đặt TRÀN ra ngoài khung tờ (không tờ nào nhận): trả về kích thước và cụm nét liền nhau quanh hai chân,
    chỉ lấy nét có tâm nằm ngoài mọi tờ (không vơ viền/khung tên của tờ bên cạnh)."""
    dim = doc.entitydb.get(str(handle or "").upper())
    try:
        if dim is None or dim.dxftype() != "DIMENSION" or (int(dim.dxf.get("dimtype", 0)) & 7) != 0:
            return None
        ang = float(dim.dxf.get("angle", 0.0) or 0.0) % 180.0
        ori = "Horizontal" if min(ang, 180.0 - ang) <= 0.01 else "Vertical" if abs(ang - 90.0) <= 0.01 else None
        p1, p2 = [(float(p.x), float(p.y)) for p in (dim.dxf.defpoint2, dim.dxf.defpoint3)]
        raw = float(dim.get_measurement())
    except Exception:
        return None
    sheets = [r["bbox"] for r in sheet_records if r.get("bbox")]
    inside = lambda x, y: any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in sheets)
    if ori is None or raw <= 1e-6 or inside(*p1) or inside(*p2):
        return None
    items = []
    for e in doc.modelspace():
        if e.dxftype() not in ("LINE", "ARC", "CIRCLE", "LWPOLYLINE", "ELLIPSE", "SPLINE", "INSERT", "POLYLINE"):
            continue
        b = _dxf_entity_bbox(e, doc=doc)
        if not b or max(b[2] - b[0], b[3] - b[1]) > 6.0 * raw or inside((b[0] + b[2]) / 2, (b[1] + b[3]) / 2):
            continue
        items.append((str(e.dxf.handle).upper(), b))
    pad = max(0.3, 0.01 * raw)
    grown = [(p[0], p[1], p[0], p[1]) for p in (p1, p2)]
    scope: List[str] = []
    rest = items
    while grown:
        hit = [it for it in rest if any(it[1][0] <= g[2] + pad and it[1][2] >= g[0] - pad and it[1][1] <= g[3] + pad and it[1][3] >= g[1] - pad
                                        for g in grown)]
        if not hit:
            break
        got = {h for h, _ in hit}
        scope += [h for h, _ in hit]
        rest = [it for it in rest if it[0] not in got]
        grown = [b for _, b in hit]
        if len(scope) > 4000:
            return None
    if not scope:
        return None
    return {"handle": str(handle).upper(), "orientation": ori, "measurement": _shown_measurement(doc, dim) or raw, "p1": p1, "p2": p2,
            "is_circular": False}, scope


def _cover_missed_focus_dims(
    doc: Any,
    edit_batch: Dict[str, Any],
    sheet_records: List[Dict[str, Any]],
    understanding_focus: Dict[float, Set[str]],
    resolve_view: Any,
) -> None:
    """Đặc trưng người dùng nêu tên có thể xuất hiện ở nhiều hình chiếu RỜI nhau (vd bề rộng thanh đo ở đầu trên và
    đầu dưới của một thanh dài vẽ ngắt). Bước khử trùng theo khoảng đo có thể bỏ mất chỗ thứ hai dù hình học của nó
    không nằm trong lệnh sửa nào. Chỗ như vậy được thêm lệnh sửa riêng, sao từ lệnh sửa cùng khoảng đo."""
    if not understanding_focus:
        return
    from ezdxf import bbox as _bbox

    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if not ues:
        return
    by_h = {str(ue.get("target_dim_handle") or "").upper(): ue for ue in ues}
    handled = set(by_h) | {str(v.get("handle") or "").upper() for v in edit_batch.get("dimension_verifications") or []}
    dim_rec: Dict[str, Tuple[Dict[str, Any], Dict[str, Any]]] = {}
    for rec in sheet_records:
        for d in rec.get("dims") or []:
            dim_rec[str(d["handle"]).upper()] = (rec, d)

    boxes: List[Tuple[float, float, float, float]] = []
    seen_scope: Set[str] = set()
    for ue in ues:
        for h in ue.get("scope_entity_handles") or []:
            h = str(h).upper()
            if h in seen_scope:
                continue
            seen_scope.add(h)
            try:
                e = doc.entitydb.get(h)
                if e is None or e.dxftype() in ("DIMENSION", "TEXT", "MTEXT"):
                    continue
                b = _bbox.extents([e])
                if b.has_data:
                    boxes.append((b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y))
            except Exception:
                continue

    def covered(pt: Tuple[float, float]) -> bool:
        return any(b[0] - 0.5 <= pt[0] <= b[2] + 0.5 and b[1] - 0.5 <= pt[1] <= b[3] + 0.5 for b in boxes)

    added = []
    merged: List[str] = []
    for old_v, hs in understanding_focus.items():
        for h in sorted(hs):
            if h in handled:
                continue
            stray_scope: List[str] = []
            if h not in dim_rec:
                stray = _stray_view_dim(doc, h, sheet_records)
                if stray is None:
                    continue
                d, stray_scope = stray
                rec: Dict[str, Any] = {}
            else:
                rec, d = dim_rec[h]
            ori = d.get("orientation")
            if ori not in ("Horizontal", "Vertical") or d.get("is_circular"):
                continue
            if abs(float(d.get("measurement") or 0.0) - old_v) > 0.05:
                continue
            p1, p2 = (float(d["p1"][0]), float(d["p1"][1])), (float(d["p2"][0]), float(d["p2"][1]))
            # Bước lỗ (hai chân ở tâm lỗ) được sửa bằng cách DỜI lỗ, không kéo giãn cả vùng: nằm trong vùng của lệnh sửa
            # khác không có nghĩa là đổi theo (dãy lỗ thứ hai cùng hình chiếu vẫn giữ 740) -> vẫn cần lệnh sửa riêng.
            if (covered(p1) or covered(p2)) and not _pitch_on_hole_centers(doc, h):
                continue  # hình học đã nằm trong một lệnh sửa: kích thước sẽ đổi theo
            ax = 0 if ori == "Horizontal" else 1
            lo, hi = min(p1[ax], p2[ax]), max(p1[ax], p2[ax])
            twin = None
            for th, tue in by_h.items():
                if th not in hs or th not in dim_rec:
                    continue
                _, td = dim_rec[th]
                if td.get("orientation") != ori:
                    continue
                tlo = min(float(td["p1"][ax]), float(td["p2"][ax]))
                thi = max(float(td["p1"][ax]), float(td["p2"][ax]))
                if abs(tlo - lo) <= 0.5 and abs(thi - hi) <= 0.5:
                    twin = (td, tue)
                    break
            if twin is None:
                continue
            td, tue = twin
            if stray_scope:
                scope = stray_scope
            else:
                vid = resolve_view(rec, d)
                scope = [str(x).upper() for x in (rec.get("view_scope_map") or {}).get(vid or "", [])]
            if not scope:
                continue
            t_scope = [str(x).upper() for x in tue.get("scope_entity_handles") or []]
            # (Bước lỗ không gộp: lỗ được DỜI theo từng kích thước, gộp thì hàng lỗ ở hình chiếu kia đứng yên.)
            if set(scope) & set(t_scope) and not _pitch_on_hole_centers(doc, h):
                # Cùng một tấm đo ở hai đầu, chung nét: thêm lệnh thứ hai sẽ kéo tấm hai lần (hoặc giữ hai mép ngược nhau rồi
                # triệt tiêu: đầu này 3, đầu kia vẫn 2.5). Mở rộng lệnh đang có cho phủ cả đầu kia.
                tue["scope_entity_handles"] = list(dict.fromkeys(t_scope + scope))
                handled.add(h)
                rf = edit_batch.setdefault("dimension_handles_to_refresh", [])
                if h not in rf:
                    rf.append(h)
                merged.append(h)
                continue
            perp = 1 - ax
            off = ((float(d["p1"][perp]) + float(d["p2"][perp])) - (float(td["p1"][perp]) + float(td["p2"][perp]))) / 2.0
            new_ue = {k: v for k, v in tue.items() if k not in ("scope_entity_handles", "target_dim_handle", "anchor_point")}
            new_ue["target_dim_handle"] = h
            new_ue["scope_entity_handles"] = scope
            # Chân 1 của hai kích thước có thể nằm ở hai mép khác nhau: vẫn phải giữ đúng MỘT mép như lệnh gốc
            if (abs(p1[ax] - lo) <= 0.5) != (abs(float(td["p1"][ax]) - lo) <= 0.5):
                new_ue["anchor_mode"] = {"xline1": "xline2", "xline2": "xline1"}.get(str(tue.get("anchor_mode")), tue.get("anchor_mode"))
            ap = tue.get("anchor_point")
            if isinstance(ap, (list, tuple)) and len(ap) >= 2:
                ap = [float(ap[0]), float(ap[1])]
                ap[perp] += off
                new_ue["anchor_point"] = [round(ap[0], 3), round(ap[1], 3)]
            else:
                new_ue["anchor_point"] = ap
            ues.append(new_ue)
            handled.add(h)
            added.append(h)
    if merged:
        logger.info("Focus coverage: lệnh đang có mở rộng cho %s (cùng tấm, đo ở đầu kia)", merged)
    if added:
        edit_batch["universal_dimension_edits"] = ues
        logger.info("Focus coverage: thêm lệnh sửa cho %s (hình chiếu rời chưa được sửa)", added)


def _pure_numeric_override(raw_txt: str) -> Optional[float]:
    """Chữ ghi đè chỉ là một con số (bỏ định dạng MTEXT, ký hiệu Ø/R): trả số đó, ngược lại None."""
    txt = str(raw_txt or "").strip()
    if not txt or "<>" in txt:
        return None
    plain = re.sub(r"\\[A-Za-z][^;\\]*;|[{}]", "", txt)
    plain = re.sub(r"(?i)%%[cdp]|[ØøR]", "", plain).strip().replace(",", ".")
    if not re.fullmatch(r"\d+(?:\.\d+)?", plain):
        return None
    v = float(plain)
    return v if v > 0 else None


_SHADOW_NUM_RX = re.compile(r"^\s*(\d+(?:[.,]\d+)?)(\s*(?:%%[pP]|±|\\U\+00B1)\s*\d+(?:[.,]\d+)?)?\s*$")


def _dim_shown_text(doc: Any, dim: Any) -> str:
    """Chữ kích thước đang hiển thị (lấy trong khối hình của kích thước, không thì chữ ghi đè)."""
    try:
        blk = doc.blocks.get(dim.dxf.get("geometry")) if dim.dxf.get("geometry") else None
        for e in blk or []:
            if e.dxftype() == "MTEXT":
                return e.plain_text()
            if e.dxftype() == "TEXT":
                return str(e.dxf.text or "")
    except Exception:
        pass
    raw = str(dim.dxf.get("text") or "")
    return raw if raw and "<>" not in raw else ""


def _norm_num_text(t: str) -> Optional[Tuple[float, str]]:
    plain = str(t or "").replace("\\U+00B1", "±").replace("%%p", "±").replace("%%P", "±")
    plain = re.sub(r"\\[A-Za-z][^;\\]*;", "", plain).replace("{", "").replace("}", "")
    m = _SHADOW_NUM_RX.match(plain)
    if not m:
        return None
    return float(m.group(1).replace(",", ".")), re.sub(r"\s+", "", m.group(2) or "")


def _swap_number(raw: str, old_v: float, new_v: float) -> str:
    """Đổi đúng con số `old_v` (721, 721.0) thành `new_v` trong chữ gốc, không đụng mã định dạng MTEXT (\\H2.5;)."""
    pat = re.compile(r"(?<![\d.\\A-Za-z])(\d+(?:[.,]\d+)?)(?![\d.,]?\d)")
    for m in pat.finditer(raw):
        try:
            if abs(float(m.group(1).replace(",", ".")) - old_v) <= 1e-6:
                return raw[:m.start(1)] + f"{new_v:g}" + raw[m.end(1):]
        except Exception:
            continue
    return raw


def _sync_dimension_shadow_texts(doc: Any, msp: Any, edit_batch: Dict[str, Any],
                                 dim_info: Optional[Dict[str, Tuple[str, str]]] = None) -> None:
    """Người vẽ hay để một chữ rời ("721±0.5") nằm đè đúng chỗ số của kích thước. Chữ rời đó là "bóng" của kích thước:
    - kích thước được kéo sang số mới -> bóng phải đổi theo đúng số mới (không thì số cũ hiện đè lên số mới);
    - chỉ bóng bị đổi số (đồng bộ quy cách 721 -> 697) mà hình không kéo -> số mới đè lên số 721 của kích thước. Nếu kích
      thước thuộc chi tiết đang được sửa thì lập lệnh kéo kích thước đó tới số mới (hình + số cùng đổi); không thì bỏ
      lệnh đổi bóng, giữ nguyên như bản gốc."""
    tus = edit_batch.get("text_updates") or []
    ues = edit_batch.setdefault("universal_dimension_edits", [])
    ue_new: Dict[str, float] = {}
    for u in ues:
        try:
            ue_new[str(u.get("target_dim_handle") or "").upper()] = float(u.get("new_measurement"))
        except Exception:
            continue
    for k in ("dimension_verifications", "soft_dimension_verifications"):
        for v in edit_batch.get(k) or []:
            h = str(v.get("handle") or "").upper()
            if h and h not in ue_new and v.get("expected_measurement") is not None:
                try:
                    ue_new[h] = float(v["expected_measurement"])
                except Exception:
                    pass
    dim_info = dim_info or {}

    def part_of(h: str) -> str:
        return str((dim_info.get(h) or ("", ""))[0] or "").strip().lower()

    def feat_of(h: str) -> str:
        return str((dim_info.get(h) or ("", ""))[1] or "").strip().lower()

    edited_parts = {part_of(h) for h in ue_new} - {""}

    dims = []
    for d in msp.query("DIMENSION"):
        try:
            if (int(d.dxf.get("dimtype", 0)) & 7) not in (0, 1):
                continue
            nt = _norm_num_text(_dim_shown_text(doc, d))
            if nt is None:
                continue
            p = d.dxf.text_midpoint
            dims.append((d, float(p[0]), float(p[1]), nt))
        except Exception:
            continue
    if not dims:
        return
    tu_by_h: Dict[str, List[Dict[str, Any]]] = {}
    for tu in tus:
        tu_by_h.setdefault(str(tu.get("handle") or "").split("#", 1)[0].upper(), []).append(tu)

    # 1) Bóng chữ rời của từng kích thước
    shadows: Dict[str, List[Tuple[str, str, Tuple[float, str]]]] = {}  # dim -> [(text handle, chữ gốc, số)]
    for t in msp.query("TEXT MTEXT"):
        try:
            raw = t.text if t.dxftype() == "MTEXT" else str(t.dxf.text or "")
            nt = _norm_num_text(t.plain_text() if t.dxftype() == "MTEXT" else raw)
            if nt is None:
                continue
            ch = float(t.dxf.get("char_height", 0.0) or t.dxf.get("height", 0.0) or 2.5)
            ip = t.dxf.insert
            tx, ty = float(ip[0]), float(ip[1])
        except Exception:
            continue
        reach = max(3.0, 1.6 * ch)
        for d, dx, dy, dnt in dims:
            if abs(dnt[0] - nt[0]) <= 1e-6 and dnt[1] == nt[1] and abs(dx - tx) <= reach and abs(dy - ty) <= reach:
                shadows.setdefault(str(d.dxf.handle).upper(), []).append((str(t.dxf.handle).upper(), raw, nt))
                break
    dim_by_h = {str(d.dxf.handle).upper(): (d, dnt) for d, _, _, dnt in dims}

    # 2) Kích thước mà hình KHÔNG được kéo nhưng số của nó (chữ ghi tay hoặc bóng) bị lệnh đồng bộ chữ đổi
    drop_ids: Set[int] = set()
    added_tus: List[Dict[str, Any]] = []
    promoted: List[str] = []
    keep_dim_tus: Set[int] = set()

    def promote(dh: str, new_v: float) -> None:
        ues.append({"target_dim_handle": dh, "new_measurement": round(new_v, 6), "anchor_mode": "center",
                    "scope_entity_handles": [], "symmetric": True, "cut_zone_tolerance": 3.0,
                    "_source_kind": "shadow_text"})
        ue_new[dh] = new_v
        refresh = edit_batch.setdefault("dimension_handles_to_refresh", [])
        if dh not in refresh:
            refresh.append(dh)
        promoted.append(dh)

    geo_blob = json.dumps({k: edit_batch.get(k) for k in ("isometric_stretches", "block_deformations", "stretches",
                                                         "skin_offsets", "point_moves", "part_replicas")},
                          ensure_ascii=False).upper()

    def true_value(d: Any, shown: float) -> bool:
        """Số ghi đúng bằng số đo thật (không phải chữ ghi tay cố ý khác hình)."""
        v = _shown_measurement(doc, d)
        return v is not None and abs(v - shown) <= max(0.06, 0.0015 * abs(shown))

    label_moves: List[Tuple[str, float, float]] = []
    for dh, (d, dnt) in dim_by_h.items():
        if dh in ue_new or dh in geo_blob or not true_value(d, dnt[0]):
            continue
        changes = []
        for src_h in [dh] + [sh for sh, _, _ in shadows.get(dh, [])]:
            for tu in tu_by_h.get(src_h) or []:
                nn = _norm_num_text(str(tu.get("new_text") or ""))
                if nn is not None and abs(nn[0] - dnt[0]) > 1e-6:
                    changes.append((tu, nn[0], src_h == dh))
        if not changes:
            continue
        new_v = changes[0][1]
        if part_of(dh) and part_of(dh) in edited_parts:
            promote(dh, new_v)
            label_moves.append((dh, dnt[0], new_v))
            for tu, _, own in changes:
                if own:
                    keep_dim_tus.add(id(tu))  # chữ ghi tay của chính kích thước đổi cùng hình
                else:
                    drop_ids.add(id(tu))
        else:
            for tu, _, _ in changes:
                drop_ids.add(id(tu))

    # 3) Cùng chi tiết, cùng đặc trưng, cùng số với kích thước vừa được kéo -> kéo theo (các tờ khác của chi tiết)
    for src, old_v, new_v in label_moves:
        pk, fk = part_of(src), feat_of(src)
        if not pk or not fk:
            continue
        for dh, (d, dnt) in dim_by_h.items():
            if (dh in ue_new or dh in geo_blob or part_of(dh) != pk or feat_of(dh) != fk
                    or abs(dnt[0] - old_v) > 1e-6 or not true_value(d, dnt[0])):
                continue
            promote(dh, new_v)
            for tu in tu_by_h.get(dh) or []:
                nn = _norm_num_text(str(tu.get("new_text") or ""))
                if nn is not None and abs(nn[0] - new_v) > 1e-6:
                    drop_ids.add(id(tu))

    # 4) Bóng chữ của mọi kích thước sắp đổi số: đổi đúng theo số mới
    for dh, lst in shadows.items():
        if dh not in ue_new:
            continue
        nv = ue_new[dh]
        for th, raw, nt in lst:
            for tu in tu_by_h.get(th) or []:
                drop_ids.add(id(tu))
            if abs(nv - nt[0]) > 1e-6:
                added_tus.append({"handle": th, "old_text": raw, "new_text": _swap_number(raw, nt[0], nv)})
    drop_ids -= keep_dim_tus
    if drop_ids or added_tus:
        edit_batch["text_updates"] = [tu for tu in tus if id(tu) not in drop_ids] + added_tus
        logger.info("Dimension shadow texts: %d updates replaced, promoted to stretches: %s",
                    len(drop_ids), promoted)


def _label_only_dims_to_stretches(doc: Any, edit_batch: Dict[str, Any]) -> None:
    """Kích thước ghi đè chữ (thường ở hình 3D isometric, ghi xiên 30°) mà bước đồng bộ chữ đổi số chỉ vì TRÙNG GIÁ TRỊ,
    trong khi không bước nào kéo hình của nó: nếu chữ cũ đúng bằng số đo thật thì đổi chữ sẽ làm bản vẽ ghi 33 mà hình
    vẫn 32 — và thường đó là chi tiết khác cùng cỡ. Bỏ lệnh đổi chữ đó, giữ số và hình như cũ."""
    ue_h = {str(u.get("target_dim_handle") or "").upper() for u in edit_batch.get("universal_dimension_edits") or []}
    geo_blob = json.dumps({k: edit_batch.get(k) for k in ("isometric_stretches", "block_deformations", "stretches",
                                                         "skin_offsets", "point_moves")}, ensure_ascii=False).upper()
    num_rx = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*$")
    kept, dropped = [], []
    for tu in edit_batch.get("text_updates") or []:
        h = str(tu.get("handle") or "").split("#", 1)[0].upper()
        m_old = num_rx.match(str(tu.get("old_text") or ""))
        m_new = num_rx.match(str(tu.get("new_text") or ""))
        ent = doc.entitydb.get(h) if h else None
        if (not h or h in ue_h or h in geo_blob or not (m_old and m_new) or ent is None
                or ent.dxftype() != "DIMENSION" or (ent.dimtype & 7) not in (0, 1)):
            kept.append(tu)
            continue
        old_v = float(m_old.group(1))
        try:
            meas = float(ent.get_measurement())
            lfac = float(ent.get_dim_style().dxf.get("dimlfac", 1.0) or 1.0)
            try:
                lfac = float(ent.override().get("dimlfac", lfac) or lfac)
            except Exception:
                pass
        except Exception:
            kept.append(tu)
            continue
        if abs(meas * lfac - old_v) > 0.06:
            kept.append(tu)  # chữ ghi tay vốn khác hình (cố ý): đổi chữ là đúng
            continue
        dropped.append(h)
    if dropped:
        edit_batch["text_updates"] = kept
        logger.info("Dropped label-only updates on dimensions whose geometry is not edited: %s", dropped)


def _plan_unhandled_focus_pairs(doc: Any, edit_batch: Dict[str, Any], request_text: str,
                                understanding_focus: Dict[float, Set[str]]) -> None:
    """Câu nhiều thay đổi: mỗi cặp "A thành B" mà AI đã xác định đúng kích thước của đặc trưng được gọi tên nhưng các bước
    lập kế hoạch không sinh lệnh sửa / kiểm tra nào (vd số ghi tay khác nét vẽ) thì không được bỏ qua lặng lẽ: lập lệnh kéo
    đối xứng cho đúng các kích thước đó (phạm vi hình được điền ở bước sau)."""
    if not understanding_focus:
        return
    from backend.services.dwg_constraint_solver import resolve_request_transitions
    try:
        pairs = resolve_request_transitions(request_text or "") or []
    except Exception:
        pairs = []
    if len(pairs) < 2:
        # Câu một thay đổi: các bước lập kế hoạch chính đã quyết định (kể cả cố ý không sửa) — không bù
        return
    ues = edit_batch.setdefault("universal_dimension_edits", [])
    edited = {str(u.get("target_dim_handle") or "").upper() for u in ues}
    verified = {str(v.get("handle") or "").upper() for v in edit_batch.get("dimension_verifications") or []}
    verified |= {str(v.get("handle") or "").upper() for v in edit_batch.get("soft_dimension_verifications") or []}
    handled = edited | verified
    added = []
    for p in pairs:
        try:
            old_v, new_v = float(p["old"]), float(p["new"])
        except Exception:
            continue
        hs = None
        for k, v in understanding_focus.items():
            if abs(float(k) - old_v) <= 1e-6:
                hs = v
                break
        if not hs:
            continue
        hs_u = {str(h).upper() for h in hs}
        if hs_u & edited:
            continue
        if hs_u & verified:
            # Câu nhiều thay đổi: kích thước được gọi tên chỉ đang "chờ đổi theo" lệnh kéo của cặp khác (khoảng lỗ 61 chờ
            # đổi theo chiều dài 71) — vết cắt của lệnh đó có thể nằm ngoài hai lỗ. Thêm lệnh sửa riêng, chạy SAU cùng: nếu
            # lệnh trước đã đưa nó tới đúng số thì lượng kéo bằng 0 và lệnh này không làm gì.
            if len(pairs) < 2:
                continue
        for h in sorted(hs_u):
            if h in edited:
                continue
            dm = doc.entitydb.get(str(h).upper())
            if dm is None or dm.dxftype() != "DIMENSION" or (dm.dimtype & 7) not in (0, 1, 3, 4):
                continue
            try:
                if float(dm.get_measurement()) < 0.1:
                    continue  # kích thước suy biến (nét đo ~0, chỉ có chữ ghi tay): không có hình nào để kéo
            except Exception:
                continue
            ues.append({
                "target_dim_handle": str(h).upper(),
                "new_measurement": round(new_v, 6),
                "anchor_mode": "center",
                "anchor_point": None,
                "symmetric": True,
                "cut_zone_tolerance": 3.0,
                "scope_entity_handles": [],
                "disable_island_filter": False,
                "added_for_named_pair": True,
            })
            handled.add(str(h).upper())
            added.append((str(h).upper(), old_v, new_v))
    if added:
        logger.info("Named-feature pairs with no edit planned: added %s", added)


def _fmt_num(v: float) -> str:
    """75.0 -> '75', 25.5 -> '25.5' (cách ghi số trong chữ quy cách)."""
    return f"{float(v):.3f}".rstrip("0").rstrip(".")


def _order_placements_like_children(child_pts: List[Tuple[float, float]], placements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Plugin đặt lại phôi theo THỨ TỰ (phôi cũ thứ i nhận vị trí mới thứ i). Kích thước ghi trên tờ tổ phôi bám theo phôi
    cũ, nên vị trí mới thứ i phải là ô (hàng, cột) của chính phôi cũ thứ i — nếu không kích thước sẽ nhảy sang phôi khác
    (lề 32.5 thành 58). Ô không còn (bớt hàng/cột) hay ô thêm mới (xoay 90°) để cuối danh sách."""
    if not child_pts or not placements:
        return placements

    def grid_keys(pts: List[Tuple[float, float]]) -> List[Tuple[int, int]]:
        xs = sorted({round(p[0], 3) for p in pts})
        ys = sorted({round(p[1], 3) for p in pts}, reverse=True)
        xi = {v: i for i, v in enumerate(xs)}
        yi = {v: i for i, v in enumerate(ys)}
        return [(yi[round(p[1], 3)], xi[round(p[0], 3)]) for p in pts]

    straight = [i for i, p in enumerate(placements) if abs(float(p.get("rotation_deg") or 0.0)) < 1e-6]
    p_keys = grid_keys([(float(placements[i]["x"]), float(placements[i]["y"])) for i in straight])
    by_key: Dict[Tuple[int, int], int] = {}
    for i, k in zip(straight, p_keys):
        by_key.setdefault(k, i)
    used: Set[int] = set()
    ordered: List[Dict[str, Any]] = []
    for k in grid_keys(child_pts):
        i = by_key.get(k)
        if i is None or i in used:
            break  # từ đây thứ tự không còn khớp ô: phần còn lại giữ thứ tự đã tính
        used.add(i)
        ordered.append(placements[i])
    ordered += [p for i, p in enumerate(placements) if i not in used]
    return ordered


_HOLE_CENTER_CACHE: Dict[int, Tuple[Any, List[Tuple[float, float]]]] = {}


_SLOT_END_CACHE: Dict[int, Dict[Tuple[float, float], int]] = {}


def _pitch_on_hole_centers(doc: Any, handle: str) -> bool:
    """Kích thước thẳng có HAI chân đều nằm ở tâm lỗ tròn nhỏ (bước lỗ / khoảng cách tâm-tâm)."""
    key = id(doc)
    hit = _HOLE_CENTER_CACHE.get(key)
    if hit is None or hit[0] is not doc:
        pts: List[Tuple[float, float, float]] = []
        for c in doc.modelspace().query("CIRCLE"):
            try:
                if float(c.dxf.radius) <= 30.0:
                    pts.append((float(c.dxf.center.x), float(c.dxf.center.y), float(c.dxf.radius)))
            except Exception:
                continue
        slot_of: Dict[Tuple[float, float], int] = {}
        for i, sl in enumerate(_loose_slots(doc.modelspace(), 60.0)):  # rãnh hai đầu tròn vẽ nét rời: hai tâm cung đầu rãnh
            for c_ in sl["ends"]:
                slot_of[(round(c_[0], 2), round(c_[1], 2))] = i
                pts.append((c_[0], c_[1], min(sl["w"], sl["hh"]) / 2.0))
        _SLOT_END_CACHE.clear()
        _SLOT_END_CACHE[key] = slot_of
        _HOLE_CENTER_CACHE.clear()
        _HOLE_CENTER_CACHE[key] = (doc, pts)
        hit = _HOLE_CENTER_CACHE[key]
    try:
        dm = doc.entitydb.get(str(handle or "").upper())
        if dm is None or dm.dxftype() != "DIMENSION" or (int(dm.dxf.get("dimtype", 0)) & 7) not in (0, 1):
            return False
        feet = [(float(dm.dxf.defpoint2.x), float(dm.dxf.defpoint2.y)), (float(dm.dxf.defpoint3.x), float(dm.dxf.defpoint3.y))]
        ax: Optional[int] = None
        if (int(dm.dxf.get("dimtype", 0)) & 7) == 0:
            ang = float(dm.dxf.get("angle", 0.0) or 0.0) % 180.0
            ax = 0 if min(ang, 180.0 - ang) <= 0.01 else (1 if abs(ang - 90.0) <= 0.01 else None)
    except Exception:
        return False

    ends = [_SLOT_END_CACHE.get(key, {}).get((round(x_, 2), round(y_, 2))) for x_, y_ in feet]
    if ends[0] is not None and ends[0] == ends[1]:
        return False  # hai đầu của CÙNG một rãnh: chiều dài rãnh

    def on_hole(px: float, py: float) -> bool:
        for cx, cy, r in hit[1]:
            if abs(px - cx) <= 0.3 and abs(py - cy) <= 0.3:
                return True
            # Chân đặt trên ĐƯỜNG TÂM lỗ, cách lỗ một đoạn ngắn (đường dóng bắt đầu ngoài lỗ — cách ghi rất phổ biến)
            if ax is not None:
                pt, ct = (px, py), (cx, cy)
                if abs(pt[ax] - ct[ax]) <= 0.3 and abs(pt[1 - ax] - ct[1 - ax]) <= max(3.0 * r, 6.0):
                    return True
        return False

    return all(on_hole(px, py) for px, py in feet)


_REV_BUBBLE_CACHE: Dict[int, Tuple[Any, List[Tuple[float, float, float]]]] = {}


def _revision_bubbles(doc: Any, msp: Any) -> List[Tuple[float, float, float]]:
    """(x, y, r) các bong bóng đánh dấu lần sửa: ELLIPSE/CIRCLE nhỏ bao quanh chữ chỉ có 1-2 chữ số ("02", "05")."""
    key = id(doc)
    if key in _REV_BUBBLE_CACHE:
        return _REV_BUBBLE_CACHE[key]
    nums: List[Tuple[float, float]] = []
    for t in msp.query("TEXT MTEXT"):
        try:
            s = (t.plain_text() if t.dxftype() == "MTEXT" else str(t.dxf.text or "")).strip()
            if re.fullmatch(r"0?\d{1,2}", s):
                bb = ezdxf_bbox.extents([t], fast=True)
                if bb.has_data:
                    nums.append((float(bb.center.x), float(bb.center.y)))
        except Exception:
            continue
    out: List[Tuple[float, float, float]] = []
    for e in msp.query("ELLIPSE CIRCLE"):
        try:
            if e.dxftype() == "CIRCLE":
                cx, cy, r = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
            else:
                cx, cy = float(e.dxf.center.x), float(e.dxf.center.y)
                r = float(e.dxf.major_axis.magnitude)
            if r <= 0 or not any(abs(nx - cx) <= r and abs(ny - cy) <= r for nx, ny in nums):
                continue
            out.append((cx, cy, r))
        except Exception:
            continue
    _REV_BUBBLE_CACHE[key] = out
    return out


def _is_revision_history_note(doc: Any, msp: Any, handle: str) -> bool:
    """Ghi chú LỊCH SỬ sửa đổi: số cũ bị gạch ngang (\\K720) hoặc số đứng riêng ngay cạnh bong bóng lần sửa ("720" cạnh
    (02)). Đây là dấu vết lần sửa trước — phải giữ nguyên, không được đồng bộ sang số mới."""
    ent = doc.entitydb.get(str(handle or "").upper())
    if ent is None or ent.dxftype() not in ("TEXT", "MTEXT"):
        return False
    raw = str(ent.text if ent.dxftype() == "MTEXT" else ent.dxf.text or "")
    plain = (ent.plain_text() if ent.dxftype() == "MTEXT" else raw).strip()
    if not re.fullmatch(r"[\d.,]+(?:\s*(?:%%[pP]|±)\s*[\d.,]+)?", plain):
        return False  # chỉ số đứng riêng; ghi chú quy cách / BOM có chữ vẫn được đồng bộ
    if re.search(r"\\K|%%[kK]", raw):
        return True
    try:
        bb = ezdxf_bbox.extents([ent], fast=True)
        if not bb.has_data:
            return False
        h = max(float(bb.extmax.y - bb.extmin.y), float(bb.extmax.x - bb.extmin.x) * 0.3, 1e-3)
        for cx, cy, r in _revision_bubbles(doc, msp):
            if r > 4.0 * h:
                continue
            gx = max(0.0, max(float(bb.extmin.x) - cx, cx - float(bb.extmax.x)) - r)
            gy = max(0.0, max(float(bb.extmin.y) - cy, cy - float(bb.extmax.y)) - r)
            if gx <= 1.5 * h and gy <= 1.0 * h:
                return True
    except Exception:
        return False
    return False


def _relax_multi_change_verifications(edit_batch: Dict[str, Any], request_text: str) -> None:
    """Câu có từ hai thay đổi trở lên: số đích của kích thước TỔNG/kéo theo được tính riêng cho từng thay đổi (tổng 732 chứa
    cả khung 727 và mặt bích 5: đổi 727->750 và 5->6 thì 732 thành 756, không phải 755). Để chốt chặn trong AutoCAD hủy cả
    lần sửa vì con số tính thiếu là mất hết mọi thay đổi đúng. Chỉ giữ kiểm tra cứng cho kích thước được lệnh sửa trực tiếp;
    các kích thước kéo theo chuyển sang danh sách tham khảo để bước rà soát sau khi sửa tự đánh giá."""
    from backend.services.dwg_constraint_solver import resolve_request_transitions
    try:
        pairs = resolve_request_transitions(request_text or "") or []
    except Exception:
        pairs = []
    # Câu chỉ nêu số đích ("khung cao 740, đế dưới 490, cánh tay đỡ dài 100") không có cặp "A thành B": đếm các mệnh đề có số
    clauses = [c for c in re.split(r",(?!\d)|[;\n]|\bvà\b|\bva\b", str(request_text or ""), flags=re.IGNORECASE)
               if re.search(r"\d", c)]
    if len(pairs) < 2 and len(clauses) < 2:
        return
    targets = {str(u.get("target_dim_handle") or "").upper() for u in edit_batch.get("universal_dimension_edits") or []
               if not u.get("added_for_named_pair")}
    hard, soft = [], []
    for v in edit_batch.get("dimension_verifications") or []:
        (hard if str(v.get("handle") or "").upper() in targets else soft).append(v)
    if soft:
        edit_batch["dimension_verifications"] = hard
        edit_batch.setdefault("soft_dimension_verifications", []).extend(soft)
        logger.info("Multi-change request: %d derived checks moved to post-edit review", len(soft))


def _apply_override_ratio(doc: Any, edit_batch: Dict[str, Any]) -> None:
    """Lệnh sửa kích thước GHI TAY khác nét vẽ (nét 3, ghi "1.5" -> "2.5"): new_measurement đang là SỐ GHI mới.
    Đổi ra lượng dời hình theo tỉ lệ nét/số ghi, ghi lại số mới lên kích thước và sửa số kiểm tra cho khớp nét vẽ."""
    fixed = []
    for ue in edit_batch.get("universal_dimension_edits") or []:
        if ue.get("explicit_delta") is not None or ue.get("new_text_override"):
            continue
        dm = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
        if dm is None or dm.dxftype() != "DIMENSION" or (dm.dimtype & 7) in (2, 3, 4, 5, 6):
            continue
        ov = _pure_numeric_override(str(dm.dxf.get("text") or ""))
        if ov is None:
            continue
        try:
            raw = float(dm.get_measurement())
            st = doc.dimstyles.get(dm.dxf.get("dimstyle", "Standard"))
            lv = dm.override().get("dimlfac")
            lfac = float(lv if lv is not None else (st.dxf.get("dimlfac", 1.0) if st is not None else 1.0)) or 1.0
            new_shown = float(ue.get("new_measurement"))
        except Exception:
            continue
        if raw <= 1e-6 or abs(ov - raw * lfac) <= max(0.05, 0.01 * raw * lfac):
            continue
        ratio = raw / ov
        delta_geom = (new_shown - ov) * ratio
        raw_new = raw + delta_geom
        if raw_new <= 0.05:
            continue
        ue["explicit_delta"] = round(delta_geom, 6)
        ue["new_measurement"] = round(raw_new * lfac, 6)
        ue["new_text_override"] = f"{new_shown:g}"
        h = str(ue.get("target_dim_handle") or "").upper()
        for ver in edit_batch.get("dimension_verifications") or []:
            if str(ver.get("handle") or "").upper() == h:
                ver["expected_measurement"] = round(raw_new * lfac, 6)
        fixed.append((h, ov, new_shown, round(delta_geom, 4)))
    if fixed:
        logger.info("Hand-typed dimension labels converted to geometry moves: %s", fixed)


def _shown_measurement(doc: Any, dim: Any) -> Optional[float]:
    """Giá trị kích thước như bản vẽ hiển thị = số đo × DIMLFAC (của riêng kích thước, nếu không thì của kiểu kích thước).
    Hình chiếu chi tiết tỉ lệ 1:4 đo 24 nhưng ghi 6: người dùng nói "6" nên mọi so khớp phải dùng 6."""
    try:
        meas = float(dim.get_measurement())
    except Exception:
        return None
    lfac = 1.0
    try:
        st = doc.dimstyles.get(dim.dxf.get("dimstyle", "Standard"))
        lv = dim.override().get("dimlfac")
        lfac = float(lv if lv is not None else (st.dxf.get("dimlfac", 1.0) if st is not None else 1.0)) or 1.0
    except Exception:
        lfac = 1.0
    return round(meas * lfac, 6)


def _edits_left_after_hole_moves(doc: Any, ues: List[Dict[str, Any]], handled: List[str], request_text: str) -> List[Dict[str, Any]]:
    """Các phép kéo giãn còn lại sau khi kích thước vị trí lỗ đã chuyển thành dời lỗ. Mọi kích thước người dùng yêu cầu đã là
    dời lỗ thì thân chi tiết đứng yên: phép kéo giãn suy ra thêm (không phải số người dùng nêu, cũng không phải nửa của số đó ở
    kích thước ghi từ đường tâm) sẽ dời lỗ lần thứ hai -> bỏ."""
    left = [ue for ue in ues if str(ue.get("target_dim_handle") or "").upper() not in handled]
    if not left:
        return left
    from backend.services.dwg_constraint_solver import resolve_request_transitions
    try:
        olds = [float(p["old"]) for p in (resolve_request_transitions(request_text or "") or []) if p.get("old") is not None]
    except Exception:
        olds = []
    if not olds:
        return left

    def asked(ue: Dict[str, Any]) -> bool:
        ent = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
        val = _shown_measurement(doc, ent) if ent is not None else None
        return val is None or bool(ue.get("added_for_named_pair")) or any(
            abs(val * k - o) <= 0.05 for o in olds for k in (1.0, 2.0, 0.5))

    if any(asked(ue) for ue in ues if ue not in left):
        kept = [ue for ue in left if asked(ue)]
        if len(kept) != len(left):
            logger.info("Dropped %d derived stretch edits: request is a hole move", len(left) - len(kept))
        return kept
    return left


def _loose_slots(msp: Any, max_size: float) -> List[Dict[str, Any]]:
    """Rãnh hai đầu tròn vẽ bằng nét RỜI (hai cung nửa vòng + hai cạnh thẳng). Kích thước vị trí rãnh thường bắt vào tâm một trong
    hai cung đầu rãnh, nên giữ lại cả hai tâm cung."""
    def key(p: Any) -> Tuple[int, int]:
        return (int(round(p[0] / 0.02)), int(round(p[1] / 0.02)))

    arcs: List[Tuple[str, Tuple[float, float], float, Tuple[int, int], Tuple[int, int], Any]] = []
    for a in msp.query("ARC"):
        try:
            r = float(a.dxf.radius)
            sweep = (float(a.dxf.end_angle) - float(a.dxf.start_angle)) % 360.0
            if abs(sweep - 180.0) > 1.0 or 2 * r > max_size:
                continue
            s, e = a.start_point, a.end_point
            arcs.append((str(a.dxf.handle).upper(), (float(a.dxf.center.x), float(a.dxf.center.y)), r, key(s), key(e), (s, e)))
        except Exception:
            continue
    if len(arcs) < 2:
        return []
    arc_at: Dict[Tuple[int, int], List[int]] = {}
    for i, a in enumerate(arcs):
        for k in (a[3], a[4]):
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    arc_at.setdefault((k[0] + dx, k[1] + dy), []).append(i)
    links: Dict[Tuple[int, int], List[str]] = {}
    for ln in msp.query("LINE"):
        ia = arc_at.get(key(ln.dxf.start)) or []
        ib = arc_at.get(key(ln.dxf.end)) or []
        for i in set(ia):
            for j in set(ib):
                if i != j and abs(arcs[i][2] - arcs[j][2]) <= 0.02:
                    links.setdefault((min(i, j), max(i, j)), []).append(str(ln.dxf.handle).upper())
    out = []
    for (i, j), lines in links.items():
        if len(set(lines)) < 2:
            continue
        (h1, c1, r, *_), (h2, c2, *_r) = arcs[i], arcs[j]
        bb = (min(c1[0], c2[0]) - r, min(c1[1], c2[1]) - r, max(c1[0], c2[0]) + r, max(c1[1], c2[1]) + r)
        w, h = bb[2] - bb[0], bb[3] - bb[1]
        if max(w, h) > max_size:
            continue
        out.append({"h": h1, "hs": [h1, h2] + sorted(set(lines)), "c": ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2),
                    "w": w, "hh": h, "bb": bb, "ends": [c1, c2]})
    return out


def _order_nested_edits(doc: Any, edit_batch: Dict[str, Any]) -> None:
    """Hai kích thước lồng nhau chung một chân (69 nằm trong 97.5), cùng tăng một lượng: sửa cái NGOÀI trước thì vết cắt nằm ở
    đoạn chỉ có ở cái ngoài, sau đó cái trong lại nâng cả hai -> dời gấp đôi. Sửa cái trong trước, cái ngoài tự đúng số."""
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if len(ues) < 2:
        return

    def info(ue: Dict[str, Any]) -> Optional[Tuple[int, float, float, float]]:
        ent = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
        try:
            if ent is None or (int(ent.dxf.get("dimtype", 0)) & 7) not in (0, 1) or ue.get("new_measurement") is None:
                return None
            a, b = ent.dxf.defpoint2, ent.dxf.defpoint3
            m = float(ent.get_measurement())
        except Exception:
            return None
        ax = 0 if abs(abs(a.x - b.x) - m) <= 0.05 else 1 if abs(abs(a.y - b.y) - m) <= 0.05 else -1
        if ax < 0:
            return None
        return ax, min(a[ax], b[ax]), max(a[ax], b[ax]), float(ue["new_measurement"]) - (_shown_measurement(doc, ent) or m)

    rows = [(ue, info(ue), {str(h).upper() for h in ue.get("scope_entity_handles") or []}) for ue in ues]

    def inside(i: int, j: int) -> bool:
        a, b = rows[i][1], rows[j][1]
        if not a or not b or a[0] != b[0] or abs(a[3] - b[3]) > 1e-3 or (a[2] - a[1]) >= (b[2] - b[1]) - 0.3:
            return False
        if abs(a[1] - b[1]) > 0.3 and abs(a[2] - b[2]) > 0.3:
            return False
        common = len(rows[i][2] & rows[j][2])
        return common * 2 >= max(1, min(len(rows[i][2]), len(rows[j][2])))

    order = list(range(len(rows)))
    for _ in range(len(rows)):
        moved = False
        for x in range(len(order)):
            for y in range(x + 1, len(order)):
                if inside(order[y], order[x]):
                    order.insert(x, order.pop(y))
                    moved = True
        if not moved:
            break
    if order != list(range(len(rows))):
        edit_batch["universal_dimension_edits"] = [ues[k] for k in order]
        logger.info("Nested edits reordered inner-first: %s", [ues[k].get("target_dim_handle") for k in order])


def _plan_feature_position_moves(
    doc: Any,
    msp: Any,
    edit_batch: Dict[str, Any],
    views: List[Dict[str, Any]],
    extra_dim_meta: Dict[str, Any],
    extra_dim_to_sheet: Dict[str, Any],
    dim_handle_to_sheet: Dict[str, Any],
    request_text: str = "",
) -> None:
    """Kích thước VỊ TRÍ lỗ/rãnh (một chân ở tâm một lỗ/rãnh nhỏ, chân kia ở mép/đường chuẩn):
    đổi giá trị = DỜI lỗ/rãnh (cả hàng lỗ cùng cỡ cùng hàng trong hình chiếu), không kéo giãn thân chi tiết.
    Áp dụng cho mọi bản vẽ: chỉ dựa vào hình học, không dựa vào tên file hay handle cụ thể."""
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if not ues:
        return
    TOL = 0.3
    MAX_FEAT = 60.0

    def _hidden(e: Any) -> bool:
        names = [str(e.dxf.get("linetype", "") or ""), str(e.dxf.get("layer", "") or "")]
        try:
            lay = doc.layers.get(names[1])
            if lay is not None:
                names.append(str(lay.dxf.get("linetype", "") or ""))
        except Exception:
            pass
        t = " ".join(names).upper()
        return any(k in t for k in ("HIDDEN", "DASH", "KHUAT"))  # nét khuất: lỗ/chốt nhìn từ cạnh

    feats: List[Dict[str, Any]] = []  # lỗ tròn / rãnh kín / lỗ nét khuất cỡ nhỏ, đối tượng trực tiếp trong Model
    for e in msp.query("CIRCLE LWPOLYLINE"):
        try:
            if e.dxftype() == "CIRCLE":
                cx, cy, r0 = float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)
                bb = (cx - r0, cy - r0, cx + r0, cy + r0)
            else:
                pts = [(float(p[0]), float(p[1])) for p in e.get_points()]
                closed = bool(e.closed) or (len(pts) > 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-6)
                if len(pts) < 3 or (not closed and not _hidden(e)):
                    continue
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                bb = (min(xs), min(ys), max(xs), max(ys))
            w, h = bb[2] - bb[0], bb[3] - bb[1]
            if max(w, h) <= 1e-6 or max(w, h) > MAX_FEAT:
                continue
            if min(w, h) <= max(0.05, 0.02 * max(w, h)):
                continue  # nét gấp khúc nằm dẹt = cạnh tròn nhìn ngang (mép bích, đầu bu lông), không phải lỗ
            feats.append({"h": str(e.dxf.handle).upper(), "c": ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2), "w": w, "hh": h, "bb": bb})
        except Exception:
            continue
    feats += _loose_slots(msp, MAX_FEAT)
    if not feats:
        return

    def aligned(f: Dict[str, Any], v: float, ax_: int) -> bool:
        return any(abs(c_[ax_] - v) <= TOL for c_ in [f["c"]] + f.get("ends", []))

    def feat_at(pt: Tuple[float, float], ax: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Lỗ có tâm tại pt; hoặc (hình chiếu cạnh) lỗ có đường tâm theo trục đo `ax` đi qua pt và pt nằm trên lỗ."""
        best = None
        for f in feats:
            if any(abs(c_[0] - pt[0]) <= TOL and abs(c_[1] - pt[1]) <= TOL for c_ in f.get("ends", [])):
                return f  # tâm cung ở đầu rãnh
        for f in feats:
            if abs(f["c"][0] - pt[0]) <= TOL and abs(f["c"][1] - pt[1]) <= TOL:
                if best is None or max(f["w"], f["hh"]) > max(best["w"], best["hh"]):
                    best = f
        if best is not None or ax is None:
            return best
        oa = 1 - ax
        for f in feats:
            if aligned(f, pt[ax], ax) and f["bb"][oa] - TOL <= pt[oa] <= f["bb"][oa + 2] + TOL:
                if best is None or max(f["w"], f["hh"]) > max(best["w"], best["hh"]):
                    best = f
        if best is not None:
            return best
        # Chân đặt trên đường tâm lỗ nhưng cách lỗ một đoạn ngắn (đường dóng bắt đầu ngoài lỗ): lỗ gần nhất trên đường tâm
        for f in feats:
            slack = max(1.5 * max(f["w"], f["hh"]), 6.0)
            if aligned(f, pt[ax], ax) and f["bb"][oa] - slack <= pt[oa] <= f["bb"][oa + 2] + slack:
                if best is None or abs(f["c"][oa] - pt[oa]) < abs(best["c"][oa] - pt[oa]) - 1e-9 or (
                        abs(abs(f["c"][oa] - pt[oa]) - abs(best["c"][oa] - pt[oa])) <= 1e-9
                        and max(f["w"], f["hh"]) > max(best["w"], best["hh"])):
                    best = f
        return best

    def dim_axis(dm: Any) -> Optional[int]:
        if (int(dm.dxf.get("dimtype", 0)) & 7) != 0:
            return None
        ang = float(dm.dxf.get("angle", 0.0) or 0.0) % 180.0
        if min(ang, 180.0 - ang) <= 0.01:
            return 0
        if abs(ang - 90.0) <= 0.01:
            return 1
        return None

    def view_bbox(pt: Tuple[float, float]) -> Optional[Tuple[float, float, float, float]]:
        best = None
        for v in views or []:
            vb = v.get("bounding_box") or {}
            mn, mx = vb.get("min") or [], vb.get("max") or []
            if len(mn) < 2 or len(mx) < 2:
                continue
            if mn[0] - 1 <= pt[0] <= mx[0] + 1 and mn[1] - 1 <= pt[1] <= mx[1] + 1:
                area = (mx[0] - mn[0]) * (mx[1] - mn[1])
                if best is None or area < best[0]:
                    best = (area, (float(mn[0]), float(mn[1]), float(mx[0]), float(mx[1])))
        return best[1] if best else None

    def lin_dim(h: str) -> Optional[Dict[str, Any]]:
        try:
            ent = doc.entitydb[h]
        except Exception:
            return None
        if ent is None or ent.dxftype() != "DIMENSION" or (int(ent.dxf.get("dimtype", 0)) & 7) != 0:
            return None
        ang = float(ent.dxf.get("angle", 0.0) or 0.0) % 180.0
        if min(ang, 180.0 - ang) <= 0.01:
            ax = 0
        elif abs(ang - 90.0) <= 0.01:
            ax = 1
        else:
            return None
        p2, p3 = ent.dxf.defpoint2, ent.dxf.defpoint3
        return {"ent": ent, "ax": ax, "pts": [(float(p2.x), float(p2.y)), (float(p3.x), float(p3.y))]}

    link_dims: List[List[Tuple[float, float]]] = []  # kích thước có hai chân đều ở tâm lỗ/rãnh
    for dm in msp.query("DIMENSION"):
        try:
            if (int(dm.dxf.get("dimtype", 0)) & 7) not in (0, 1):
                continue
            q2, q3 = dm.dxf.defpoint2, dm.dxf.defpoint3
            pa_, pb_ = (float(q2.x), float(q2.y)), (float(q3.x), float(q3.y))
            lax = dim_axis(dm)
            if feat_at(pa_, lax) and feat_at(pb_, lax):
                link_dims.append([pa_, pb_, lax])
        except Exception:
            continue

    moves: Dict[str, Tuple[float, float]] = {}  # handle -> dịch chuyển (CỘNG DỒN qua các lệnh)
    feat_ax: Dict[str, int] = {}
    handled: List[str] = []

    # Chân kích thước dùng chung giữa các lệnh sửa (lỗ GIỮA của dãy "740 | 740" khi đổi cả hai bước): giữ lỗ chung đứng
    # yên, dời lỗ ở đầu dãy — các bước nối tiếp nhau cùng giãn ra hai đầu thay vì dời theo nhau.
    ue_feet: List[Tuple[float, float]] = []
    for ue0 in ues:
        inf0 = lin_dim(str(ue0.get("target_dim_handle") or "").upper())
        if inf0:
            ue_feet.extend(inf0["pts"])

    def shared_foot(pt: Tuple[float, float]) -> bool:
        return sum(1 for q in ue_feet if abs(q[0] - pt[0]) <= TOL and abs(q[1] - pt[1]) <= TOL) >= 2

    def hole_pair_centered(p_a: Tuple[float, float], p_b: Tuple[float, float], ax_: int) -> bool:
        """Hai lỗ cách đều hai cạnh gần nhất của chi tiết (cạnh vuông góc với phương đo, cắt qua đường tâm lỗ)."""
        oa_ = 1 - ax_
        lo_, hi_ = min(p_a[ax_], p_b[ax_]), max(p_a[ax_], p_b[ax_])
        pitch_ = hi_ - lo_
        if pitch_ <= 1e-6:
            return False
        left_, right_ = None, None
        for ent in msp.query("LINE LWPOLYLINE"):
            try:
                segs = [ent] if ent.dxftype() == "LINE" else [s for s in ent.virtual_entities() if s.dxftype() == "LINE"]
            except Exception:
                continue
            for sg in segs:
                try:
                    s0, s1 = (float(sg.dxf.start[0]), float(sg.dxf.start[1])), (float(sg.dxf.end[0]), float(sg.dxf.end[1]))
                except Exception:
                    continue
                if abs(s0[ax_] - s1[ax_]) > 0.05:
                    continue  # chỉ cạnh vuông góc với phương đo
                q0, q1 = min(s0[oa_], s1[oa_]), max(s0[oa_], s1[oa_])
                if not all(q0 - TOL <= p[oa_] <= q1 + TOL for p in (p_a, p_b)):
                    continue
                x_ = s0[ax_]
                if lo_ - pitch_ <= x_ < lo_ - TOL and (left_ is None or x_ > left_):
                    left_ = x_
                elif hi_ + TOL < x_ <= hi_ + pitch_ and (right_ is None or x_ < right_):
                    right_ = x_
        return left_ is not None and right_ is not None and abs((lo_ - left_) - (right_ - hi_)) <= 0.3

    def cur_shift(pt: Tuple[float, float], ax_: int) -> Tuple[float, float]:
        f_ = feat_at(pt, ax_)
        return moves.get(f_["h"], (0.0, 0.0)) if f_ else (0.0, 0.0)

    for ue in ues:
        dh = str(ue.get("target_dim_handle") or "").upper()
        info = lin_dim(dh)
        if not info or ue.get("new_measurement") is None:
            continue
        a_pt, b_pt = info["pts"]
        fa, fb = feat_at(a_pt, info["ax"]), feat_at(b_pt, info["ax"])
        if not fa and not fb:
            continue
        if fa is fb:
            continue  # hai chân ở hai đầu CÙNG một rãnh: chiều dài rãnh, không phải vị trí
        sym_pair = False
        if fa and fb and shared_foot(a_pt) != shared_foot(b_pt):
            f_pt, e_pt, feat = (b_pt, a_pt, fb) if shared_foot(a_pt) else (a_pt, b_pt, fa)
        elif fa and fb:
            # BƯỚC lỗ (hai chân đều ở tâm lỗ): giữ lỗ làm mốc cho nhiều kích thước khác hơn, dời lỗ còn lại
            def refs(pt: Tuple[float, float]) -> int:
                n = 0
                for other in msp.query("DIMENSION"):
                    if str(other.dxf.handle).upper() == dh:
                        continue
                    for q in (other.dxf.get("defpoint2"), other.dxf.get("defpoint3")):
                        if q is not None and abs(float(q[0]) - pt[0]) <= TOL and abs(float(q[1]) - pt[1]) <= TOL:
                            n += 1
                return n
            ra, rb = refs(a_pt), refs(b_pt)
            if ra < rb:
                f_pt, e_pt, feat = a_pt, b_pt, fa
            else:
                f_pt, e_pt, feat = b_pt, a_pt, fb
            # Cặp lỗ nằm GIỮA chi tiết (cách hai cạnh bằng nhau, vd 12 | 51 | 12 trên tấm 75): đổi bước thì dời cả hai lỗ
            # mỗi bên một nửa để lỗ vẫn cân giữa tấm, không dồn cả lượng thay đổi về một mép (12 -> 8).
            if ra == rb and hole_pair_centered(a_pt, b_pt, info["ax"]):
                sym_pair = True
        else:
            f_pt, e_pt, feat = (a_pt, b_pt, fa) if fa else (b_pt, a_pt, fb)
        ax = info["ax"]
        old_m = abs(f_pt[ax] - e_pt[ax])
        try:
            if abs(old_m - float(info["ent"].get_measurement())) > 0.05:
                continue
        except Exception:
            continue
        shown_m = _shown_measurement(doc, info["ent"]) or old_m
        lf = shown_m / old_m if old_m > 1e-9 else 1.0  # hình chiếu tỉ lệ: số ghi = số đo × DIMLFAC
        # Lệnh trước có thể đã dời lỗ ở một chân: tính lượng dời từ vị trí HIỆN TẠI, không từ bản vẽ gốc
        sf, se = cur_shift(f_pt, ax), cur_shift(e_pt, ax)
        cur_m = abs((f_pt[ax] + sf[ax]) - (e_pt[ax] + se[ax]))
        delta = (float(ue["new_measurement"]) - cur_m * lf) / (lf or 1.0)
        if abs(delta) < 1e-6 or cur_m + delta <= 0:
            handled.append(dh)  # đã đúng số mới nhờ lệnh trước
            continue
        sign0 = 1.0 if (f_pt[ax] + sf[ax]) > (e_pt[ax] + se[ax]) else -1.0
        jobs = [(feat, sign0 * delta)]
        if sym_pair:
            e_feat = feat_at(e_pt, ax)
            if e_feat is not None:
                jobs = [(feat, sign0 * delta / 2.0), (e_feat, -sign0 * delta / 2.0)]
        for feat, dmove in jobs:
            f_pt = (feat["c"][0], feat["c"][1])
            disp = (dmove, 0.0) if ax == 0 else (0.0, dmove)
            vb = view_bbox(f_pt)
            same = lambda f: abs(f["w"] - feat["w"]) <= 0.05 and abs(f["hh"] - feat["hh"]) <= 0.05 and abs(f["c"][ax] - feat["c"][ax]) <= TOL
            row = [feat]
            for f in feats:
                if f is not feat and same(f) and vb is not None and vb[0] <= f["c"][0] <= vb[2] and vb[1] <= f["c"][1] <= vb[3]:
                    row.append(f)
            # Cụm lỗ cùng cỡ được nối với nhau bằng kích thước tâm-tâm (bước lỗ, khoảng cách hàng...): mọi lỗ cùng hàng
            # nằm trong khung của cụm này cũng thuộc hàng lỗ cần dời — không cần biết khung hình chiếu.
            size_eq = lambda f: abs(f["w"] - feat["w"]) <= 0.05 and abs(f["hh"] - feat["hh"]) <= 0.05
            comp = [feat]
            grown = True
            while grown:
                grown = False
                for lk in link_dims:
                    fa_, fb_ = feat_at(lk[0], lk[2]), feat_at(lk[1], lk[2])
                    if not fa_ or not fb_ or not size_eq(fa_) or not size_eq(fb_):
                        continue
                    for x_, y_ in ((fa_, fb_), (fb_, fa_)):
                        if x_ in comp and y_ not in comp:
                            comp.append(y_)
                            grown = True
            if len(comp) > 1:
                cx0 = min(f["c"][0] for f in comp) - TOL
                cx1 = max(f["c"][0] for f in comp) + TOL
                cy0 = min(f["c"][1] for f in comp) - TOL
                cy1 = max(f["c"][1] for f in comp) + TOL
                for f in feats:
                    if f not in row and same(f) and cx0 <= f["c"][0] <= cx1 and cy0 <= f["c"][1] <= cy1:
                        row.append(f)
            # Hàng lỗ cách đều chỉ ghi một bước: nối dài hàng theo bước lớn nhất đã ghi giữa các lỗ trong hàng
            oa = 1 - ax
            pitches = []
            for lk in link_dims:
                fa_, fb_ = feat_at(lk[0], lk[2]), feat_at(lk[1], lk[2])
                if fa_ in row and fb_ in row and abs(lk[0][ax] - lk[1][ax]) <= TOL:
                    pitches.append(abs(lk[0][oa] - lk[1][oa]))
            if pitches:
                max_gap = max(pitches) * 1.02 + TOL
                grown = True
                while grown:
                    grown = False
                    for f in feats:
                        if f not in row and same(f) and min(abs(f["c"][oa] - g["c"][oa]) for g in row) <= max_gap:
                            row.append(f)
                            grown = True
            centers = [f["c"] for f in row]
            bumped: Set[str] = set()

            def bump(hh_: str) -> None:
                if hh_ in bumped:
                    return
                bumped.add(hh_)
                prev = moves.get(hh_, (0.0, 0.0))
                moves[hh_] = (prev[0] + disp[0], prev[1] + disp[1])

            for f in feats:  # cả lỗ đồng tâm (lỗ bậc, vòng ren...) cùng đi theo
                if any(abs(f["c"][0] - c[0]) <= TOL and abs(f["c"][1] - c[1]) <= TOL for c in centers):
                    for part_ in f.get("hs") or [f["h"]]:
                        bump(part_)
                    feat_ax[f["h"]] = ax
            size = max(feat["w"], feat["hh"])
            for ln in msp.query("LINE"):  # dấu tâm / đường tâm ngắn của lỗ
                try:
                    s0, s1 = ln.dxf.start, ln.dxf.end
                    mid = ((s0.x + s1.x) / 2, (s0.y + s1.y) / 2)
                    if math.hypot(s1.x - s0.x, s1.y - s0.y) > 2.5 * size + 10:
                        continue
                    if any(aligned(f, mid[ax], ax) and f["bb"][oa] - TOL <= mid[oa] <= f["bb"][oa + 2] + TOL for f in row):
                        bump(str(ln.dxf.handle).upper())
                except Exception:
                    continue
        handled.append(dh)
    if not handled:
        return
    moves = {h_: dv_ for h_, dv_ in moves.items() if abs(dv_[0]) > 1e-9 or abs(dv_[1]) > 1e-9}
    moved_centers: List[Tuple[Dict[str, Any], Tuple[float, float], int]] = [
        (f, moves[f["h"]], feat_ax.get(f["h"], 0)) for f in feats if f["h"] in moves]  # (lỗ, dịch chuyển, trục dời)

    iso_ops: List[Dict[str, Any]] = []
    by_disp: Dict[Tuple[float, float], List[str]] = {}
    for h, dv in moves.items():
        by_disp.setdefault((round(dv[0], 6), round(dv[1], 6)), []).append(h)
    for dv, hs in by_disp.items():
        ln_ = math.hypot(dv[0], dv[1])
        u = (dv[0] / ln_, dv[1] / ln_)
        iso_ops.append({"target_handles": sorted(hs), "cut_origin": [-1e7 * u[0], -1e7 * u[1]],
                        "axis_vector": [u[0], u[1]], "displacement": [round(dv[0], 4), round(dv[1], 4)]})

    _endpoints: List[Tuple[float, float]] = []
    for e_ in msp.query("LINE LWPOLYLINE ARC CIRCLE"):
        try:
            if e_.dxftype() == "LINE":
                _endpoints += [(float(e_.dxf.start.x), float(e_.dxf.start.y)), (float(e_.dxf.end.x), float(e_.dxf.end.y))]
            elif e_.dxftype() == "LWPOLYLINE":
                _endpoints += [(float(q[0]), float(q[1])) for q in e_.get_points()]
            else:
                _endpoints.append((float(e_.dxf.center.x), float(e_.dxf.center.y)))
        except Exception:
            continue

    def _geometry_at(pt: Tuple[float, float]) -> bool:
        return any(abs(q[0] - pt[0]) <= TOL and abs(q[1] - pt[1]) <= TOL for q in _endpoints)

    def moved_by(pt: Tuple[float, float], dax: int) -> Optional[Tuple[float, float]]:
        for f, dv, max_ in moved_centers:
            c = f["c"]
            if any(abs(c_[0] - pt[0]) <= TOL and abs(c_[1] - pt[1]) <= TOL for c_ in [c] + f.get("ends", [])):
                return dv
            o = 1 - max_
            slack = max(1.5 * max(f["w"], f["hh"]), 6.0)
            if dax != max_ and abs(dv[dax]) > 1e-9:
                # lỗ dời theo CẢ hai phương (đổi bước dọc và ngang cùng lúc): xét theo phương đo của kích thước
                max_, o = dax, 1 - dax
            if dax == max_ and aligned(f, pt[max_], max_) and f["bb"][o] - slack <= pt[o] <= f["bb"][o + 2] + slack:
                return dv  # chân kích thước trên đường tâm lỗ (hình chiếu cạnh / đường dóng bắt đầu ngoài lỗ)
        # Chân "lơ lửng" (không nét hình nào ở đó) nằm trên đường tâm của HÀNG lỗ vừa dời, trong khoảng hàng lỗ trải ra:
        # kích thước ghi tới đường tâm hàng lỗ (kích thước dựng lại từ bản vẽ phần mềm khác hay gặp) -> đi theo hàng lỗ.
        for f0, dv0, max0 in moved_centers:
            if dax != max0 or abs(f0["c"][max0] - pt[max0]) > TOL:
                continue
            o = 1 - max0
            row_ = [f for f, dv_, m_ in moved_centers if m_ == max0 and dv_ == dv0 and abs(f["c"][max0] - f0["c"][max0]) <= TOL]
            if len(row_) < 2:
                continue
            lo_ = min(f["bb"][o] for f in row_) - TOL
            hi_ = max(f["bb"][o + 2] for f in row_) + TOL
            if lo_ <= pt[o] <= hi_ and not _geometry_at(pt):
                return dv0
        return None

    verifs = list(edit_batch.get("dimension_verifications") or [])
    refresh = list(edit_batch.get("dimension_handles_to_refresh") or [])
    left = _edits_left_after_hole_moves(doc, ues, handled, request_text)
    recomputed: Set[str] = set()
    for dim in msp.query("DIMENSION"):
        h = str(dim.dxf.handle).upper()
        info = lin_dim(h)
        if not info:
            continue
        p, q = info["pts"]
        dp, dq = moved_by(p, info["ax"]), moved_by(q, info["ax"])
        if not dp and not dq:
            continue
        for mine, other, dv in ((p, q, dp), (q, p, dq)):
            if not dv:
                continue
            if dp and dq and (round(dp[0], 6), round(dp[1], 6)) == (round(dq[0], 6), round(dq[1], 6)):
                if mine is q:
                    break
                ln_ = math.hypot(dv[0], dv[1])
                u = (dv[0] / ln_, dv[1] / ln_)
                origin = (-1e7 * u[0], -1e7 * u[1])  # cả hai chân cùng dời
            else:
                # Cắt vuông góc với PHƯƠNG ĐO (không theo đường nối 2 chân: chân lệch cao độ sẽ làm mặt cắt xiên)
                sgn = mine[info["ax"]] - other[info["ax"]]
                if abs(sgn) < 1e-6:
                    continue
                u = (1.0 if sgn > 0 else -1.0, 0.0) if info["ax"] == 0 else (0.0, 1.0 if sgn > 0 else -1.0)
                origin = ((mine[0] + other[0]) / 2, (mine[1] + other[1]) / 2)  # chỉ chân ở lỗ dời
            iso_ops.append({"target_handles": [], "dim_handle": h, "cut_origin": [round(origin[0], 4), round(origin[1], 4)],
                            "axis_vector": [u[0], u[1]], "displacement": [round(dv[0], 4), round(dv[1], 4)]})
        ax = info["ax"]
        np_ = (p[0] + (dp or (0, 0))[0], p[1] + (dp or (0, 0))[1])
        nq_ = (q[0] + (dq or (0, 0))[0], q[1] + (dq or (0, 0))[1])
        before = abs(p[ax] - q[ax])
        after = abs(np_[ax] - nq_[ax])
        verifs = [v for v in verifs if str(v.get("handle") or "").upper() != h]
        try:
            raw_d = float(dim.get_measurement())
            lf_d = (_shown_measurement(doc, dim) or raw_d) / raw_d if raw_d > 1e-9 else 1.0
        except Exception:
            lf_d = 1.0
        before, after = before * lf_d, after * lf_d  # kiểm chứng theo số hiển thị (như kích thước khác)
        verifs.append({"handle": h, "before_measurement": round(before, 3), "expected_measurement": round(after, 3)})
        recomputed.add(h)
        # Phép dời đã tự dựng lại kích thước. KHÔNG đưa vào danh sách làm mới: plugin sẽ neo lại chân kích thước vào
        # hình CŨ (bắt điểm trước khi sửa) và trả số đo về giá trị cũ.
        refresh = [r for r in refresh if str(r).upper() != h]
        if abs(after - before) > 1e-6:
            extra_dim_meta[h] = {"handle": h, "measurement": round(before, 2), "orientation": "Horizontal" if ax == 0 else "Vertical"}
            if h in dim_handle_to_sheet and h not in extra_dim_to_sheet:
                extra_dim_to_sheet[h] = dim_handle_to_sheet[h]

    if not left:
        # Số đích cũ của kích thước kéo theo được tính cho phép KÉO GIÃN vừa bị thay bằng phép dời lỗ: không còn đúng
        verifs = [v for v in verifs if str(v.get("handle") or "").upper() in recomputed]
    else:
        # Còn phép kéo giãn chạy chung: số đích của kích thước kéo theo chỉ tính riêng phần dời lỗ -> để bước rà soát đánh giá,
        # không cho hủy cả lần sửa. Kích thước được lệnh sửa trực tiếp vẫn kiểm tra cứng.
        direct = {str(u.get("target_dim_handle") or "").upper() for u in left} | set(handled)
        soft = [v for v in verifs if str(v.get("handle") or "").upper() not in direct]
        verifs = [v for v in verifs if str(v.get("handle") or "").upper() in direct]
        edit_batch.setdefault("soft_dimension_verifications", []).extend(soft)
    edit_batch["universal_dimension_edits"] = left
    edit_batch["isometric_stretches"] = list(edit_batch.get("isometric_stretches") or []) + iso_ops
    edit_batch["dimension_verifications"] = verifs
    edit_batch["dimension_handles_to_refresh"] = refresh
    logger.info("Feature-position edits: %s -> dời %d đối tượng lỗ/rãnh", handled, len(moves))


_SKIN_TYPES = ("LINE", "ARC", "CIRCLE", "ELLIPSE", "SPLINE", "LWPOLYLINE")


def _curve_samples(ent: Any, max_seg: float) -> List[Tuple[float, float]]:
    """Điểm rải đều dọc một nét cong/thẳng (để đo khoảng cách giữa hai nét)."""
    try:
        from ezdxf import path as ezpath
        p = ezpath.make_path(ent)
        pts = [(float(v.x), float(v.y)) for v in p.flattening(distance=0.02, segments=8)]
    except Exception:
        return []
    if len(pts) < 2:
        return pts
    out: List[Tuple[float, float]] = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        n = max(1, int(seg / max_seg))
        for k in range(1, n + 1):
            out.append((a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n))
    return out


def _dist_to_polyline(p: Tuple[float, float], poly: List[Tuple[float, float]]) -> float:
    best = float("inf")
    px, py = p
    for (ax, ay), (bx, by) in zip(poly, poly[1:]):
        dx, dy = bx - ax, by - ay
        L2 = dx * dx + dy * dy
        t = 0.0 if L2 < 1e-12 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L2))
        qx, qy = ax + t * dx, ay + t * dy
        d = math.hypot(px - qx, py - qy)
        if d < best:
            best = d
    return best


def _bridge_lines(sheet_ends: List[Tuple[str, Tuple[float, float], Tuple[float, float]]],
                  mv_pts: List[Tuple[float, float]], ref_pts: List[Tuple[float, float]], t_old: float,
                  skip: Set[str]) -> List[str]:
    """Vạch ngắn (~độ dày) nối nét dời với nét giữ ở GIỮA nét (không phải đầu mút)."""
    out = []
    for h2, q0, q1 in sheet_ends:
        if h2 in skip:
            continue
        ln = math.hypot(q1[0] - q0[0], q1[1] - q0[1])
        if not (0.5 * t_old <= ln <= 1.6 * t_old):
            continue
        d0m, d1m = _dist_to_polyline(q0, mv_pts), _dist_to_polyline(q1, mv_pts)
        d0r, d1r = _dist_to_polyline(q0, ref_pts), _dist_to_polyline(q1, ref_pts)
        if (d0m <= 0.05 and d1r <= 0.05) or (d1m <= 0.05 and d0r <= 0.05):
            out.append(h2)
    return out


def _split_rigid_neighbors(doc: Any, sheet_ends: List[Tuple[str, Tuple[float, float], Tuple[float, float]]],
                           neighbors: List[str], mv_pts: List[Tuple[float, float]], ref_pts: List[Tuple[float, float]],
                           t_old: float, skip: Set[str]) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Nét dính vào đầu nét đôi đang dời có hai loại: nét nắp/vạch nối (ngắn, đầu kia trên nét giữ) -> kéo theo đầu mút;
    và CẠNH CỦA CHI TIẾT KHÁC tựa vào góc vách (vd cạnh tấm lót trong cổ nón) -> kéo một đầu sẽ làm cạnh xiên đi. Loại
    sau (nét thẳng dài > 2.5 lần độ dày, đầu kia xa nét giữ) được TỊNH TIẾN nguyên nét, nét dính ở đầu kia đi theo."""
    ends_by_h = {h: (q0, q1) for h, q0, q1 in sheet_ends}
    keep: List[str] = []
    rigid: List[Dict[str, Any]] = []
    tip = [mv_pts[0], mv_pts[-1]] if mv_pts else []
    for h in neighbors:
        e = doc.entitydb.get(h)
        qq = ends_by_h.get(h)
        if e is None or qq is None or e.dxftype() != "LINE":
            keep.append(h)
            continue
        q0, q1 = qq
        ln = math.hypot(q1[0] - q0[0], q1[1] - q0[1])
        if ln <= 2.5 * t_old:
            keep.append(h)
            continue
        d0 = min((math.hypot(q0[0] - p[0], q0[1] - p[1]) for p in tip), default=1e9)
        d1 = min((math.hypot(q1[0] - p[0], q1[1] - p[1]) for p in tip), default=1e9)
        far = q1 if d0 <= d1 else q0
        if min(d0, d1) > 0.05 or _dist_to_polyline(far, ref_pts) <= 1.5 * t_old or _dist_to_polyline(far, mv_pts) <= 1.5 * t_old:
            keep.append(h)
            continue
        attached = [h2 for h2, r0, r1 in sheet_ends if h2 != h and h2 not in skip and
                    any(math.hypot(far[0] - r[0], far[1] - r[1]) <= 0.05 for r in (r0, r1))]
        rigid.append({"handle": h, "attached": attached})
    return keep, rigid


def _same_part_skin_copies(doc: Any, msp: Any, ops: List[Dict[str, Any]], sheets: List[Dict[str, Any]],
                           affected_ids: Set[str], all_skin: List[Tuple[Any, Tuple[float, float, float, float]]],
                           t_old: float, t_new: float, is_cancelled: Any) -> List[Dict[str, Any]]:
    """Tìm bản vẽ lại của chi tiết vừa đổi độ dày ở chỗ KHÔNG ghi số: tờ khác (lắp ráp, hàn) hoặc bên trong block.

    Dấu hiệu nhận dạng là hình dạng, không phải số ghi: mỗi lệnh nét đôi đã lập cho ra một cặp (nét dời, nét giữ) với
    chiều dài và loại nét cụ thể. Ở tờ / block khác, cặp nét có cùng loại, cùng chiều dài (sai lệch rất nhỏ) và cách nhau
    đúng độ dày cũ chính là chi tiết đó -> lập thêm lệnh dời tương ứng. Block được sửa trong định nghĩa block (mọi chỗ chèn
    đều là cùng chi tiết); khoảng cách đổi theo tỉ lệ chèn (chỉ nhận block có một tỉ lệ đều duy nhất).
    """
    max_seg = max(0.5, t_old * 0.75)

    def _len(pts: List[Tuple[float, float]]) -> float:
        return sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(pts, pts[1:]))

    sigs: List[Tuple[float, float, str, str, str]] = []
    done: Set[str] = set()
    for o in ops:
        mv, rf = doc.entitydb.get(o["handle"]), doc.entitydb.get(o["ref_handle"])
        if mv is None or rf is None:
            continue
        done.update({o["handle"], o["ref_handle"]})
        pm, pr = _curve_samples(mv, max_seg), _curve_samples(rf, max_seg)
        if len(pm) < 2 or len(pr) < 2:
            continue
        lm, lr = _len(pm), _len(pr)
        if max(lm, lr) < 20.0 * t_old:
            continue  # đoạn ngắn: hình dạng chưa đủ đặc trưng để nhận ra cùng chi tiết
        sigs.append((lm, lr, str(o.get("mode") or "ref"), mv.dxftype(), rf.dxftype()))
    if not sigs:
        return []

    def _sheet_at(x: float, y: float) -> Optional[Dict[str, Any]]:
        best = None
        for s in sheets:
            b = s["bbox"]
            if b[0] <= x <= b[2] and b[1] <= y <= b[3]:
                area = (b[2] - b[0]) * (b[3] - b[1])
                if best is None or area < best[0]:
                    best = (area, s)
        return best[1] if best else None

    # Nhóm nét để dò: (danh sách nét, tỉ lệ -> đơn vị thật)
    groups: List[Tuple[List[Any], float]] = []
    for s in sheets:
        sid = str(s.get("id") or "")
        if not sid or sid in affected_ids or str(s.get("kind") or "sheet") != "sheet" or is_cancelled(s["bbox"]):
            continue
        b = s["bbox"]
        ents = [e for e, bb in all_skin if b[0] <= bb[0] and bb[2] <= b[2] and b[1] <= bb[1] and bb[3] <= b[3]]
        if ents:
            groups.append((ents, 1.0))
    block_scales: Dict[str, Set[Tuple[float, float]]] = {}
    for ins in msp.query("INSERT"):
        name = str(ins.dxf.get("name") or "")
        if not name or name.startswith("*"):
            continue
        pos = ins.dxf.get("insert")
        sh = _sheet_at(float(pos.x), float(pos.y)) if pos is not None else None
        if sh is None or is_cancelled(sh["bbox"]):
            continue
        block_scales.setdefault(name, set()).add(
            (round(abs(float(ins.dxf.get("xscale", 1.0))), 6), round(abs(float(ins.dxf.get("yscale", 1.0))), 6)))
    for name, scs in block_scales.items():
        if len(scs) != 1:
            continue
        sx, sy = next(iter(scs))
        if sx <= 1e-9 or abs(sx - sy) > 1e-6:
            continue
        blk = doc.blocks.get(name)
        if blk is None:
            continue
        try:
            if blk.block.is_xref or blk.block.is_layout_block:
                continue
        except Exception:
            pass
        ents = [e for e in blk if e.dxftype() in _SKIN_TYPES]
        if len(ents) >= 2:
            groups.append((ents, sx))

    out: List[Dict[str, Any]] = []
    for ents, scale in groups:
        cur = []
        for e in ents:
            h = str(e.dxf.handle).upper()
            if h in done:
                continue
            pts = _curve_samples(e, max_seg / scale)
            if len(pts) < 2:
                continue
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            cur.append((h, e, pts, _len(pts) * scale, (min(xs), min(ys), max(xs), max(ys))))
        if len(cur) < 2:
            continue
        g_ends = []
        for e in ents:
            if e.dxftype() in ("LINE", "LWPOLYLINE", "ARC", "SPLINE"):
                p2 = _curve_samples(e, 1e9)
                if p2:
                    g_ends.append((str(e.dxf.handle).upper(), p2[0], p2[-1]))
        t_loc = t_old / scale
        moved: Set[str] = set()
        for lm, lr, mode, tm, tr_ in sigs:
            mvs = [c for c in cur if c[1].dxftype() == tm and abs(c[3] - lm) <= max(0.2, 0.002 * lm)]
            rfs = [c for c in cur if c[1].dxftype() == tr_ and abs(c[3] - lr) <= max(0.2, 0.002 * lr)]
            for m in mvs:
                if m[0] in moved:
                    continue
                for r in rfs:
                    if r[0] == m[0] or r[0] in moved:
                        continue
                    bm, br = m[4], r[4]
                    pad = 1.5 * t_loc
                    if bm[0] - pad > br[2] or br[0] - pad > bm[2] or bm[1] - pad > br[3] or br[1] - pad > bm[3]:
                        continue
                    n = len(m[2])
                    core = m[2][int(n * 0.12): max(int(n * 0.12) + 1, int(n * 0.88))]
                    g = sorted(_dist_to_polyline(p, r[2]) for p in core[:: max(1, len(core) // 24)])
                    if len(g) < 3:
                        continue
                    med = g[len(g) // 2] * scale
                    spread = (g[int(len(g) * 0.9)] - g[int(len(g) * 0.1)]) * scale
                    if not (0.85 * t_old <= med <= 1.15 * t_old and spread <= 0.2 * t_old):
                        continue
                    ends = [m[2][0], m[2][-1]]
                    neighbors = [h2 for h2, q0, q1 in g_ends if h2 not in (m[0], r[0]) and
                                 any(math.hypot(e[0] - q[0], e[1] - q[1]) <= 0.05 / scale for e in ends for q in (q0, q1))]
                    neighbors += _bridge_lines(g_ends, m[2], r[2], t_loc, {m[0], r[0]} | set(neighbors))
                    op = {"handle": m[0], "ref_handle": r[0], "distance": round(float(t_new) / scale, 6),
                          "neighbor_handles": neighbors, "dim_handles": [], "_thick": []}
                    if mode == "self":
                        op["mode"] = "self"
                    out.append(op)
                    moved.add(m[0])
                    break
    if out:
        logger.info("Same-part thickness copies (other sheets / blocks): %d skin offsets", len(out))
    return out


_ANGLE_INTENT_RX = re.compile(r"góc|°|\bdeg|\bangle|\d\s*độ(?!\s*(dày|cao|sâu|rộng|dài|lệch|côn))", re.IGNORECASE)


def _drop_angle_dims_without_angle_intent(doc: Any, edit_batch: Dict[str, Any], request_text: str) -> None:
    """Kích thước GÓC (90°, 270°...) không phải chiều dài: yêu cầu không nói gì về góc thì không được đưa vào lệnh sửa
    (vd "đổi từ 2 thành 3" từng biến góc 90° = 1.571 rad thành "độ dày 1.571 → 3")."""
    if _ANGLE_INTENT_RX.search(unicodedata.normalize("NFC", str(request_text or ""))):
        return
    ues = edit_batch.get("universal_dimension_edits") or []
    kept, dropped = [], []
    for ue in ues:
        dm = doc.entitydb.get(str(ue.get("target_dim_handle") or "").upper())
        if dm is not None and dm.dxftype() in ("DIMENSION", "ARC_DIMENSION") and (
                dm.dxftype() == "ARC_DIMENSION" or (int(dm.dxf.get("dimtype", 0)) & 7) in (2, 5)):
            dropped.append(str(ue.get("target_dim_handle")))
            continue
        kept.append(ue)
    if dropped:
        edit_batch["universal_dimension_edits"] = kept
        logger.info("Dropped angle dimensions from a non-angle request: %s", dropped)


_PART_CODE_RX = re.compile(r"(?<![\d.])(\d\.\d\.\d{5})(?:\.\d+)?")


def _plan_thickness_fit_dims(doc: Any, msp: Any, edit_batch: Dict[str, Any], sheet_list: Optional[List[Dict[str, Any]]],
                             dxf_dims: List[Dict[str, Any]], build_record: Any, resolve_view: Any,
                             cancelled: Optional[List[Tuple[float, float, float, float]]] = None) -> None:
    """Chi tiết KHÁC lọt khít trong lòng tấm vừa đổi độ dày (vd tấm mặt đế / khung xương 911x606 nằm trong nón 915x610 dày 2)
    được thiết kế theo lòng trong = bao ngoài − 2 × độ dày. Độ dày 2 -> 3 mà các chi tiết đó giữ 911x606 thì thành nón
    mới cắt xuyên qua chúng. Tìm kích thước bao ngoài (hai chân nằm trên mặt ngoài của nét đôi vừa dời), suy ra lòng trong
    cũ / mới, và đổi mọi kích thước ở tờ chi tiết khác mang đúng số lòng trong cũ (chi tiết có >= 2 số khớp, hoặc tờ có
    nhắc mã chi tiết vừa đổi độ dày)."""
    tc = edit_batch.pop("_thickness_change", None)
    if not tc or not sheet_list:
        return
    t0, t1 = float(tc.get("old") or 0.0), float(tc.get("new") or 0.0)
    skin_sids = set(tc.get("sheets") or [])
    ops = edit_batch.get("skin_offsets") or []
    if t0 <= 0 or t1 <= 0 or abs(t1 - t0) < 0.05 or not skin_sids or not ops:
        return
    sheets = [s for s in sheet_list if isinstance(s, dict) and s.get("bbox") and len(s["bbox"]) >= 4]

    def _sheet_of(x: float, y: float) -> Optional[Dict[str, Any]]:
        best = None
        for s in sheets:
            b = s["bbox"]
            if b[0] <= x <= b[2] and b[1] <= y <= b[3]:
                area = (b[2] - b[0]) * (b[3] - b[1])
                if best is None or area < best[0]:
                    best = (area, s)
        return best[1] if best else None

    # Mặt ngoài (nét giữ nguyên) của các nét đôi vừa dời, trong không gian model
    ref_polys: List[List[Tuple[float, float]]] = []
    for o in ops:
        e_r = doc.entitydb.get(str(o.get("ref_handle") or ""))
        if e_r is None or e_r.dxf.owner != msp.layout_key:
            continue
        try:
            pts = _curve_samples(e_r, max(0.5, t0))
        except Exception:
            pts = []
        if len(pts) >= 2:
            ref_polys.append(pts)
    if not ref_polys:
        return

    def _on_outer(p: Tuple[float, float]) -> bool:
        return any(_dist_to_polyline(p, poly) <= 0.15 for poly in ref_polys)

    def _val(d: Dict[str, Any]) -> Optional[float]:
        try:
            sv = _shown_measurement(doc, d["ent"])
        except Exception:
            sv = None
        v = sv if sv is not None else d.get("measurement")
        return float(v) if v is not None else None

    fits: Dict[float, float] = {}
    fit_src: Dict[float, Set[str]] = {}  # lòng trong cũ -> các tờ nguồn (tờ có kích thước bao ngoài tương ứng)
    for d in dxf_dims:
        if d.get("is_circular") or d.get("orientation") not in ("Horizontal", "Vertical", "Aligned"):
            continue
        sh = _sheet_of(float(d["anchor"][0]), float(d["anchor"][1])) if d.get("anchor") else None
        if not sh or str(sh.get("id")) not in skin_sids:
            continue
        p1, p2 = tuple(d["p1"][:2]), tuple(d["p2"][:2])
        v = _val(d)
        if v is None or v < 10.0 * t0 or not (_on_outer(p1) and _on_outer(p2)):
            continue
        key = round(v - 2.0 * t0, 3)
        fits[key] = round(v - 2.0 * t1, 4)
        fit_src.setdefault(key, set()).add(str(sh.get("id")))
    if not fits:
        return
    sheet_by_id = {str(s.get("id")): s for s in sheets}

    n_sheets = max(1, len(sheets))
    code_count: Dict[str, int] = {}
    for s in sheets:
        for c in set(_PART_CODE_RX.findall(" ".join([str(s.get("name") or "")] + [str(x or "") for x in s.get("source_codes") or []]))):
            code_count[c] = code_count.get(c, 0) + 1
    skin_codes: Set[str] = set()
    for s in sheets:
        if str(s.get("id")) in skin_sids:
            for c in _PART_CODE_RX.findall(" ".join([str(s.get("name") or "")] + [str(x or "") for x in s.get("source_codes") or []])):
                if code_count.get(c, 0) <= max(3, 0.3 * n_sheets):
                    skin_codes.add(c)

    def _cancelled(b: Any) -> bool:
        area = max((b[2] - b[0]) * (b[3] - b[1]), 1e-6)
        for c in cancelled or []:
            ix = max(0.0, min(b[2], c[2]) - max(b[0], c[0]))
            iy = max(0.0, min(b[3], c[3]) - max(b[1], c[1]))
            if ix * iy / area >= 0.70:
                return True
        return False

    handled = {str(u.get("target_dim_handle") or "").upper() for u in edit_batch.get("universal_dimension_edits") or []}
    by_sheet: Dict[str, Tuple[Dict[str, Any], List[Tuple[Dict[str, Any], float, float]]]] = {}
    for d in dxf_dims:
        h = str(d.get("handle") or "").upper()
        if h in handled or d.get("orientation") not in ("Horizontal", "Vertical", "Aligned") or not d.get("anchor"):
            continue
        ent = d.get("ent")
        if ent is None or (int(ent.dxf.get("dimtype", 0)) & 7) not in (0, 1):
            continue
        sh = _sheet_of(float(d["anchor"][0]), float(d["anchor"][1]))
        if not sh or str(sh.get("id")) in skin_sids or str(sh.get("kind") or "sheet") != "sheet" or _cancelled(sh["bbox"]):
            continue
        v = _val(d)
        if v is None:
            continue
        for key, new_v in fits.items():
            if abs(v - key) <= 0.05:
                by_sheet.setdefault(str(sh.get("id")), (sh, []))[1].append((d, key, new_v))
                break
    accepted: List[Tuple[Dict[str, Any], List[Tuple[Dict[str, Any], float, float]]]] = []

    def _codes_of(s: Dict[str, Any]) -> Set[str]:
        return {c for c in _PART_CODE_RX.findall(" ".join([str(s.get("name") or "")] + [str(x or "") for x in s.get("source_codes") or []]))
                if c in skin_codes}

    for sid, (sh, hits) in by_sheet.items():
        refs = " ".join([str(sh.get("name") or "")] + [str(x or "") for x in (sh.get("source_codes") or [])]
                        + [str(x or "") for x in (sh.get("texts") or [])])
        # Bằng chứng lắp khít theo TỪNG tờ nguồn: tờ nguồn cho >= 2 số lòng trong khớp (vd 911 và 606 cùng từ nón 915x610),
        # hoặc tờ đích có nhắc mã chi tiết của tờ nguồn. Số trùng lẻ từ tờ nguồn khác (53 = 57 - 2x2 của chi tiết khác) bỏ.
        keys_here = {k for _, k, _ in hits}
        valid_src = set()
        for src in set().union(*(fit_src.get(k, set()) for k in keys_here)):
            n_k = sum(1 for k in keys_here if src in fit_src.get(k, set()))
            if n_k >= 2 or any(c in refs for c in _codes_of(sheet_by_id.get(src) or {})):
                valid_src.add(src)
        hits = [x for x in hits if fit_src.get(x[1], set()) & valid_src]
        if not hits:
            continue  # một số trùng đơn lẻ ở chi tiết không liên quan: không đủ bằng chứng lắp khít
        accepted.append((sh, hits))
    if not accepted:
        return
    key_new: Dict[float, float] = {k: nv for _, hits in accepted for _, k, nv in hits}
    _apply_fit_geometry(doc, msp, edit_batch, accepted, key_new)
    logger.info("Thickness fit: chi tiết lọt lòng tấm đổi theo độ dày %s -> %s: %s", t0, t1,
                [(str(sh.get("name") or "")[:40], sorted({(k, nv) for _, k, nv in hits})) for sh, hits in accepted])


def _apply_fit_geometry(doc: Any, msp: Any, edit_batch: Dict[str, Any],
                        accepted: List[Tuple[Dict[str, Any], List[Tuple[Dict[str, Any], float, float]]]],
                        key_new: Dict[float, float]) -> None:
    """Đổi đúng NÉT mang kích thước lắp khít (không kéo cả hình chiếu): elip bao (kể cả elip trong block dùng chung ở nhiều
    tờ) đổi trục; đường bao thẳng (polyline/line dài đúng số lắp khít) co hai đầu; chân kích thước trên các mép đó dời theo
    (911 -> 909, khoảng mép tới lỗ 53 -> 52, lỗ giữ nguyên); chữ quy cách có >= 2 số lắp khít (8x606x911) đổi số."""
    from ezdxf.math import Matrix44, Vec3

    dims_msp = [d for d in msp.query("DIMENSION") if (int(d.dxf.get("dimtype", 0)) & 7) in (0, 1)]
    feet_idx: List[Tuple[str, Tuple[float, float]]] = []
    for d in dims_msp:
        for att in ("defpoint2", "defpoint3"):
            v = d.dxf.get(att)
            if v is not None:
                feet_idx.append((str(d.dxf.handle).upper(), (float(v.x), float(v.y))))

    moves: Dict[Tuple[float, float], Dict[str, Any]] = {}

    def _move(p: Tuple[float, float], dx: float, dy: float, handles: Set[str]) -> None:
        key = (round(p[0], 4), round(p[1], 4))
        mv = moves.setdefault(key, {"from": [key[0], key[1]], "to": [round(p[0] + dx, 4), round(p[1] + dy, 4)],
                                    "tolerance": 0.02, "target_handles": set()})
        mv["target_handles"].update(handles)
        for dh, fp in feet_idx:
            if abs(fp[0] - p[0]) <= 0.02 and abs(fp[1] - p[1]) <= 0.02:
                mv["target_handles"].add(dh)

    # --- Elip (model space + trong block chèn tỉ lệ 1, xoay bội 90°)
    inst: List[Tuple[Any, Matrix44]] = [(e, Matrix44()) for e in msp.query("ELLIPSE")]
    for ins in msp.query("INSERT"):
        if abs(abs(float(ins.dxf.get("xscale", 1.0))) - 1.0) > 1e-6 or abs(abs(float(ins.dxf.get("yscale", 1.0))) - 1.0) > 1e-6:
            continue
        blk = doc.blocks.get(str(ins.dxf.name))
        if blk is None or str(ins.dxf.name).startswith("*"):
            continue
        ells = list(blk.query("ELLIPSE"))
        if ells:
            m44 = ins.matrix44()
            inst.extend((e, m44) for e in ells)

    def _geo(e: Any, m44: Matrix44) -> Optional[Tuple[Vec3, Vec3, Vec3, float, float]]:
        try:
            if abs((float(e.dxf.end_param) - float(e.dxf.start_param)) % (2 * math.pi)) > 1e-6 and \
                    abs(abs(float(e.dxf.end_param) - float(e.dxf.start_param)) - 2 * math.pi) > 1e-6:
                return None  # cung elip: bỏ
        except Exception:
            pass
        c = m44.transform(Vec3(e.dxf.center))
        mj = m44.transform_direction(Vec3(e.dxf.major_axis))
        a = mj.magnitude
        if a < 1e-9:
            return None
        u = mj / a
        if not (abs(abs(u.x) - 1.0) < 1e-6 or abs(abs(u.y) - 1.0) < 1e-6):
            return None  # trục nghiêng: không xử lý
        w = Vec3(-u.y, u.x, 0)
        return c, u, w, a, a * float(e.dxf.ratio)

    ell_new: Dict[str, Dict[str, float]] = {}
    matched_dims: Set[str] = set()
    for sh, hits in accepted:
        for d, key, new_v in hits:
            p1, p2 = d["p1"], d["p2"]
            if d.get("orientation") == "Horizontal":
                ax = 0
            elif d.get("orientation") == "Vertical":
                ax = 1
            elif abs(float(p1[1]) - float(p2[1])) <= 0.05:
                ax = 0
            elif abs(float(p1[0]) - float(p2[0])) <= 0.05:
                ax = 1
            else:
                continue
            lo, hi = sorted((float(p1[ax]), float(p2[ax])))
            for e, m44 in inst:
                g = _geo(e, m44)
                if g is None:
                    continue
                c, u, w, a, b = g
                along_major = abs(u[ax]) > 0.5
                half = a if along_major else b
                if abs(c[ax] - half - lo) <= 0.05 and abs(c[ax] + half - hi) <= 0.05:
                    h = str(e.dxf.handle).upper()
                    cur = ell_new.setdefault(h, {"major": 2 * a, "minor": 2 * b})
                    cur["major" if along_major else "minor"] = float(new_v)
                    matched_dims.add(str(d["handle"]).upper())
                    break
    ell_ops = []
    for h, nv in ell_new.items():
        ell_ops.append({"handle": h, "major": round(nv["major"], 4), "minor": round(nv["minor"], 4)})
        for e, m44 in inst:
            if str(e.dxf.handle).upper() != h:
                continue
            g = _geo(e, m44)
            if g is None:
                continue
            c, u, w, a, b = g
            na, nb = nv["major"] / 2.0, nv["minor"] / 2.0
            for vec, old_l, new_l in ((u, a, na), (u, -a, -na), (w, b, nb), (w, -b, -nb)):
                p = (c.x + vec.x * old_l, c.y + vec.y * old_l)
                _move(p, vec.x * (new_l - old_l), vec.y * (new_l - old_l), set())
    if ell_ops:
        edit_batch["ellipse_resizes"] = list(edit_batch.get("ellipse_resizes") or []) + ell_ops

    # --- Đường bao thẳng dài đúng số lắp khít trên các tờ của chi tiết lắp khít
    busy: Set[str] = set()
    for o in edit_batch.get("skin_offsets") or []:
        busy.update({str(o.get("handle") or "").upper(), str(o.get("ref_handle") or "").upper()})
    for ue in edit_batch.get("universal_dimension_edits") or []:
        busy.update(str(x).upper() for x in ue.get("scope_entity_handles") or [])
    lin = []
    for e in msp.query("LINE LWPOLYLINE"):
        if str(e.dxf.handle).upper() in busy:
            continue
        try:
            pts = ([(float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y))]
                   if e.dxftype() == "LINE" else [(float(p[0]), float(p[1])) for p in e.get_points("xy")])
        except Exception:
            continue
        if pts:
            lin.append((str(e.dxf.handle).upper(), pts))
    for sh, _hits in accepted:
        sb = [float(v) for v in sh["bbox"][:4]]
        for h, pts in lin:
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            if min(xs) < sb[0] or max(xs) > sb[2] or min(ys) < sb[1] or max(ys) > sb[3]:
                continue
            for ax, vals in ((0, xs), (1, ys)):
                ext = max(vals) - min(vals)
                for key, nv in key_new.items():
                    if abs(ext - key) > 0.05:
                        continue
                    sh_l = (key - nv) / 2.0
                    lo_v, hi_v = min(vals), max(vals)
                    for p in pts:
                        if abs(p[ax] - lo_v) <= 0.02 or abs(p[ax] - hi_v) <= 0.02:
                            s = sh_l if abs(p[ax] - lo_v) <= 0.02 else -sh_l
                            touching = {h2 for h2, pts2 in lin if any(abs(q[0] - p[0]) <= 0.02 and abs(q[1] - p[1]) <= 0.02 for q in pts2)}
                            _move(p, s if ax == 0 else 0.0, s if ax == 1 else 0.0, touching | {h})
                    break
    if moves:
        pm = []
        for mv in moves.values():
            if mv["target_handles"]:
                mv["target_handles"] = sorted(mv["target_handles"])
                pm.append(mv)
        edit_batch["point_moves"] = list(edit_batch.get("point_moves") or []) + pm

    # --- Chữ quy cách: cụm "AxBxC" chứa >= 2 số lắp khít cũ -> đổi các số đó
    try:
        from backend.services.vn_cad_encoding import decode_cad_text, encode_cad_text_for_entity
    except Exception:
        return
    font_map = _style_font_map(doc)
    tok_rx = re.compile(r"\d+(?:[.,]\d+)?(?:\s*[xX×*]\s*[DdØø]?\d+(?:[.,]\d+)?)+")

    def _swap(txt: str) -> str:
        def _one(m: "re.Match[str]") -> str:
            tok = m.group(0)
            nums = re.findall(r"\d+(?:[.,]\d+)?", tok)
            hit = [n for n in nums if any(abs(float(n.replace(",", ".")) - k) <= 0.01 for k in key_new)]
            if len(hit) < 2:
                return tok
            def _rep(mm: "re.Match[str]") -> str:
                v = float(mm.group(0).replace(",", "."))
                for k, nv in key_new.items():
                    if abs(v - k) <= 0.01:
                        return _fmt_num(nv)
                return mm.group(0)
            return re.sub(r"\d+(?:[.,]\d+)?", _rep, tok)
        return tok_rx.sub(_one, txt)

    tus = list(edit_batch.get("text_updates") or [])
    seen = {(str(t.get("handle") or "").upper(), str(t.get("old_text") or "")) for t in tus}

    def _emit(handle: str, ent: Any, raw: str, plain: str) -> None:
        st = str(getattr(ent.dxf, "style", "") or "")
        ff = font_map.get(st.lower(), "")
        for ln in [x.strip() for x in re.split(r"[\r\n]+", plain) if x.strip()]:
            dec = decode_cad_text(ln, font_file=ff, style_name=st)
            new = _swap(dec)
            if new == dec:
                continue
            o_t = encode_cad_text_for_entity(dec, original_raw=raw or ln, font_file=ff, style_name=st)
            n_t = encode_cad_text_for_entity(new, original_raw=raw or ln, font_file=ff, style_name=st)
            if (handle, o_t) in seen or o_t == n_t:
                continue
            seen.add((handle, o_t))
            tus.append({"handle": handle, "old_text": o_t, "new_text": n_t})

    for t in msp.query("TEXT MTEXT"):
        raw = str(getattr(t, "text", None) or getattr(t.dxf, "text", "") or "")
        plain = (t.plain_text() if hasattr(t, "plain_text") else raw).strip()
        if plain:
            _emit(str(t.dxf.handle).upper(), t, raw, plain)
    for tbl in msp.query("ACAD_TABLE"):
        gname = getattr(tbl.dxf, "geometry", None)
        if not gname or gname not in doc.blocks:
            continue
        for e in doc.blocks[gname]:
            if e.dxftype() in ("TEXT", "MTEXT"):
                raw = str(getattr(e, "text", None) or getattr(e.dxf, "text", "") or "")
                plain = (e.plain_text() if hasattr(e, "plain_text") else raw).strip()
                if plain:
                    _emit(str(tbl.dxf.handle).upper(), e, raw, plain)
    edit_batch["text_updates"] = tus


def _plan_skin_clearance_moves(doc: Any, msp: Any, edit_batch: Dict[str, Any], tc: Optional[Dict[str, Any]]) -> None:
    """Tấm dày lên về phía TRONG (giữ bao ngoài): chi tiết khác nằm sát mặt trong (tấm đế, khung, miếng lót trong lòng nón ở
    bản vẽ lắp) bị mặt trong mới lấn vào. Mỗi chi tiết như vậy (cụm nét liền nhau) được co nửa phía sát thành đúng phần
    thành dày thêm (theo trục chính của pháp tuyến thành), giữ nguyên khe hở cũ; nét ngang qua tâm cụm kéo theo."""
    if not tc:
        return
    t0, t1 = float(tc.get("old") or 0.0), float(tc.get("new") or 0.0)
    delta = t1 - t0
    ops = edit_batch.get("skin_offsets") or []
    if t0 <= 0 or delta < 0.05 or not ops:
        return
    from ezdxf.math import Matrix44, Vec3

    def _world_pairs() -> List[Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]]:
        out: List[Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]] = []
        inserts_of: Dict[str, List[Any]] = {}
        for ins in msp.query("INSERT"):
            inserts_of.setdefault(str(ins.dxf.name), []).append(ins)
        for o in ops:
            em = doc.entitydb.get(str(o.get("handle") or ""))
            er = doc.entitydb.get(str(o.get("ref_handle") or ""))
            if em is None or er is None:
                continue
            try:
                pm = _curve_samples(em, max(0.25, 0.5 * t0))
                pr = _curve_samples(er, max(0.25, 0.5 * t0))
            except Exception:
                continue
            if len(pm) < 2 or len(pr) < 2:
                continue
            if em.dxf.owner == msp.layout_key:
                out.append((pm, pr))
                continue
            owner = doc.entitydb.get(em.dxf.owner)
            bname = str(getattr(getattr(owner, "dxf", None), "name", "") or "")
            for ins in inserts_of.get(bname, []):
                sx, sy = float(ins.dxf.get("xscale", 1.0)), float(ins.dxf.get("yscale", 1.0))
                if abs(abs(sx) - 1.0) > 1e-6 or abs(abs(sy) - 1.0) > 1e-6:
                    continue  # chỉ chèn tỉ lệ 1:1 (độ dày đo thật)
                m44: Matrix44 = ins.matrix44()
                tw = lambda pts: [(float(v.x), float(v.y)) for v in (m44.transform(Vec3(p[0], p[1], 0)) for p in pts)]
                out.append((tw(pm), tw(pr)))
        return out

    pairs = _world_pairs()
    if not pairs:
        return

    busy: Set[str] = set()
    for o in ops:
        busy.add(str(o.get("handle") or "").upper())
        busy.add(str(o.get("ref_handle") or "").upper())
        busy.update(str(h).upper() for h in o.get("neighbor_handles") or [])
        for r in o.get("rigid_neighbors") or []:
            busy.add(str(r.get("handle") or "").upper())
            busy.update(str(h).upper() for h in r.get("attached") or [])
    for ue in edit_batch.get("universal_dimension_edits") or []:
        busy.update(str(h).upper() for h in ue.get("scope_entity_handles") or [])
    for key in ("stretches", "point_moves", "isometric_stretches"):
        for st in edit_batch.get(key) or []:
            busy.update(str(h).upper() for h in st.get("target_handles") or [])

    def _verts(e: Any) -> List[Tuple[float, float]]:
        tp = e.dxftype()
        if tp == "LINE":
            return [(float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y))]
        if tp == "LWPOLYLINE":
            return [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
        if tp == "ARC":
            return [(float(e.start_point.x), float(e.start_point.y)), (float(e.end_point.x), float(e.end_point.y))]
        if tp == "CIRCLE":
            c = e.dxf.center
            return [(float(c.x), float(c.y))]
        return []

    items: List[Tuple[str, Any, List[Tuple[float, float]]]] = []
    for e in msp.query("LINE LWPOLYLINE ARC CIRCLE"):
        h = str(e.dxf.handle).upper()
        if h in busy:
            continue
        vs = _verts(e)
        if vs:
            items.append((h, e, vs))
    G = max(5.0, 10.0 * t0)
    grid: Dict[Tuple[int, int], List[int]] = {}
    for k, (_, _, vs) in enumerate(items):
        for p in vs:
            grid.setdefault((int(p[0] // G), int(p[1] // G)), []).append(k)

    def _closest(p: Tuple[float, float], poly: List[Tuple[float, float]]) -> Tuple[float, Tuple[float, float]]:
        best = (1e18, poly[0])
        for a, b in zip(poly, poly[1:]):
            dx, dy = b[0] - a[0], b[1] - a[1]
            L2 = dx * dx + dy * dy
            u = 0.0 if L2 < 1e-18 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
            q = (a[0] + u * dx, a[1] + u * dy)
            d = math.hypot(p[0] - q[0], p[1] - q[1])
            if d < best[0]:
                best = (d, q)
        return best

    # Đỉnh bị mặt trong mới lấn vào (nằm phía trong, cách mặt trong cũ <= phần dày thêm)
    pen: Dict[int, List[Tuple[Tuple[float, float], Tuple[float, float]]]] = {}
    outer_touch: Set[int] = set()
    for pm, pr in pairs:
        xs = [p[0] for p in pm]; ys = [p[1] for p in pm]
        cells = {(i, j) for i in range(int((min(xs) - delta - 1) // G), int((max(xs) + delta + 1) // G) + 1)
                 for j in range(int((min(ys) - delta - 1) // G), int((max(ys) + delta + 1) // G) + 1)}
        cand = {k for c in cells for k in grid.get(c, [])}
        for k in cand:
            for v in items[k][2]:
                dm, q = _closest(v, pm)
                if dm > delta + 0.05:
                    continue
                dr, r = _closest(q, pr)
                dv, _ = _closest(v, pr)
                if dr < 0.5 * t0:
                    continue  # đầu mút nét đôi (nắp): không xác định được pháp tuyến thành
                n = ((q[0] - r[0]) / dr, (q[1] - r[1]) / dr)
                side = (v[0] - q[0]) * n[0] + (v[1] - q[1]) * n[1]
                if dv <= 0.05 or (dm > 0.05 and side < -0.05):
                    outer_touch.add(k)  # nét chạm mặt ngoài / nằm trong thân tấm: là chính tấm hoặc nét cắt ngang
                    continue
                pen.setdefault(k, []).append((v, n))
    if not pen:
        return

    # Cụm nét liền nhau chứa đỉnh bị lấn
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for k, (_, _, vs) in enumerate(items):
        for p in vs:
            gx, gy = int(p[0] // G), int(p[1] // G)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for j in grid.get((gx + dx, gy + dy), []):
                        if j != k and any(math.hypot(p[0] - q[0], p[1] - q[1]) <= 0.05 for q in items[j][2]):
                            ra, rb = find(k), find(j)
                            if ra != rb:
                                parent[ra] = rb
    clusters: Dict[int, List[int]] = {}
    for k in range(len(items)):
        clusters.setdefault(find(k), []).append(k)

    moves: List[Dict[str, Any]] = []
    log_rows = []
    for root, members in clusters.items():
        hits = [(v, n) for k in members for v, n in pen.get(k, [])]
        if not hits or any(k in outer_touch for k in members) or len(members) > 400:
            continue
        allv = [p for k in members for p in items[k][2]]
        cx = (min(p[0] for p in allv) + max(p[0] for p in allv)) / 2.0
        cy = (min(p[1] for p in allv) + max(p[1] for p in allv)) / 2.0
        groups: Dict[Tuple[int, int], List[float]] = {}
        for v, n in hits:
            ax = 0 if abs(n[0]) >= abs(n[1]) else 1
            s = 1 if n[ax] > 0 else -1
            # đỉnh phải ở phía thành (đối diện tâm cụm theo hướng pháp tuyến)
            if (v[ax] - (cx if ax == 0 else cy)) * s >= 0:
                continue
            groups.setdefault((ax, s), []).append(delta / max(abs(n[ax]), 0.5))
        for (ax, s), shifts in groups.items():
            sh = sorted(shifts)[len(shifts) // 2] * s
            c_ax = cx if ax == 0 else cy
            if any(items[k][1].dxftype() in ("ARC", "CIRCLE") and any((p[ax] - c_ax) * s < 0 for p in items[k][2])
                   for k in members):
                continue  # cung/tròn ở nửa cần dời: lệnh dời điểm không giữ được hình -> bỏ qua an toàn
            seen_pts: Set[Tuple[float, float]] = set()
            for k in members:
                for p in items[k][2]:
                    if (p[ax] - c_ax) * s >= 0:
                        continue
                    key = (round(p[0], 4), round(p[1], 4))
                    if key in seen_pts:
                        continue
                    seen_pts.add(key)
                    to = [p[0] + (sh if ax == 0 else 0.0), p[1] + (sh if ax == 1 else 0.0)]
                    tg = sorted({items[j][0] for j in members if any(abs(q[0] - p[0]) <= 0.01 and abs(q[1] - p[1]) <= 0.01
                                                                      for q in items[j][2])})
                    moves.append({"from": [round(p[0], 4), round(p[1], 4)], "to": [round(to[0], 4), round(to[1], 4)],
                                  "tolerance": 0.01, "target_handles": tg})
            log_rows.append((len(members), "xy"[ax], round(sh, 3)))
    if moves:
        edit_batch["point_moves"] = list(edit_batch.get("point_moves") or []) + moves
        logger.info("Skin clearance: co chi tiết sát mặt trong tấm vừa dày lên: %s", log_rows)


def _thickness_intent(request_text: str) -> bool:
    """Yêu cầu là đổi độ dày: nói rõ "dày"/"thk"/"t=", hoặc chỉ ghi số "đổi X thành Y" không nêu kích thước nào khác."""
    low = str(request_text or "").lower()
    if re.search(r"dày|\bthk\b|\bt\s*=|\bdo day\b|\bbe day\b|\bchieu day\b", low):
        return True
    norm = _norm_vn(request_text or "")
    stop = {"doi", "thay", "tu", "thanh", "sang", "mm", "cm", "la", "len", "xuong", "tat", "ca", "toan", "bo", "het",
            "cac", "so", "gia", "tri", "ban", "ve", "file", "trong", "cho", "hay", "giup", "minh", "em", "anh"}
    return all(tok in stop for tok in re.findall(r"[a-z]+", norm))


def _skin_gap_new(gap_old: float, t_old: float, t_new: float) -> float:
    """Khoảng cách mới giữa hai nét đôi. Hình chiếu thẳng 1:1 vẽ đúng độ dày -> đúng t_new; hình chiếu trục đo (iso) /
    khác tỉ lệ thì độ dày vẽ ra bị co/giãn (2 -> 1.38 hoặc 2.58) -> giữ đúng tỉ lệ đó (1.38 -> 2.07, 2.58 -> 3.87)."""
    g, t0, t1 = float(gap_old), float(t_old), float(t_new)
    if t0 <= 1e-9 or abs(g - t0) <= 0.05 * t0:
        return round(t1, 4)
    return round(g * t1 / t0, 4)


def _orthographic_handles(doc: Any, sheet_ends: List[Tuple[str, Tuple[float, float], Tuple[float, float]]]) -> Set[str]:
    """Nét thuộc hình chiếu THẲNG: cụm nét nối đầu nhau có cạnh nằm ngang và không có dấu hiệu hình trục đo (elip, từ hai
    cạnh nghiêng 30/150 độ). Hình trục đo không có cạnh thân nằm ngang."""
    parent = list(range(len(sheet_ends)))

    def _find(k: int) -> int:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    cells: Dict[Tuple[int, int], List[Tuple[int, Tuple[float, float]]]] = {}
    for k, (_h, q0, q1) in enumerate(sheet_ends):
        for q in (q0, q1):
            cx, cy = int(math.floor(q[0] / 0.1)), int(math.floor(q[1] / 0.1))
            for ix in (cx - 1, cx, cx + 1):
                for iy in (cy - 1, cy, cy + 1):
                    for k2, p in cells.get((ix, iy), ()):
                        if math.hypot(p[0] - q[0], p[1] - q[1]) <= 0.05:
                            parent[_find(k2)] = _find(k)
            cells.setdefault((cx, cy), []).append((k, q))
    flat: Dict[int, int] = {}
    iso: Dict[int, int] = {}
    members: Dict[int, List[str]] = {}
    for k, (h, _q0, _q1) in enumerate(sheet_ends):
        r = _find(k)
        members.setdefault(r, []).append(h)
        e = doc.entitydb.get(h)
        if e is None:
            continue
        t = e.dxftype()
        if t == "ELLIPSE":
            iso[r] = iso.get(r, 0) + 2
            continue
        if t == "LINE":
            pts = [(float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y))]
        elif t == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
        else:
            continue
        for p, q in zip(pts, pts[1:]):
            if math.hypot(q[0] - p[0], q[1] - p[1]) < 0.5:
                continue
            ang = math.degrees(math.atan2(q[1] - p[1], q[0] - p[0])) % 180.0
            if min(ang, 180.0 - ang) <= 0.2:
                flat[r] = flat.get(r, 0) + 1
            elif min(abs(ang - 30.0), abs(ang - 150.0)) <= 0.5:
                iso[r] = iso.get(r, 0) + 1
    return {h for r, hs in members.items() if flat.get(r) and iso.get(r, 0) < 2 for h in hs}


def _other_wall_gap(gap: float, t_old: float, ent_a: Any, ent_b: Any, ortho: Set[str]) -> bool:
    """Cặp nét cách nhau KHÁC độ dày cũ (3.0 khi đang đổi vách 2.5) trong hình chiếu THẲNG là vách của chỗ khác, không phải
    vách 2.5 vẽ co giãn: chỉ hình trục đo mới vẽ độ dày bị co giãn. Cung tròn thật cũng chỉ có ở hình chiếu thẳng (ở hình
    trục đo đường tròn là elip)."""
    if abs(gap - t_old) <= 0.08 * t_old:
        return False
    if ent_a.dxftype() == "ARC" or ent_b.dxftype() == "ARC":
        return True
    return str(ent_a.dxf.handle).upper() in ortho or str(ent_b.dxf.handle).upper() in ortho


def _adopt_coincident_outlines(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> int:
    """Hình phóng to hay vẽ chồng hai nét: đường bao thấy và đường khuất đi trùng nhau ở đúng hai mép đang đo. Kéo một nét mà bỏ nét
    kia thì đường bao đứng lại giữa hình. Nhận thêm nét có đỉnh trùng đỉnh hình đang sửa ở CẢ hai mép và không vượt ra ngoài hai mép."""
    ues = [u for u in (edit_batch.get("universal_dimension_edits") or []) if isinstance(u, dict)]
    taken = {str(h).upper() for u in ues for h in (u.get("scope_entity_handles") or [])}

    def _verts(e: Any) -> List[Tuple[float, float]]:
        if e.dxftype() == "LINE":
            return [(float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y))]
        return [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
    loose = None
    added = 0
    for u in ues:
        d = doc.entitydb.get(str(u.get("target_dim_handle") or ""))
        if u.get("concentric_center") or d is None or d.dxftype() != "DIMENSION" or (d.dxf.dimtype & 7) != 0:
            continue
        p, q = d.dxf.get("defpoint2"), d.dxf.get("defpoint3")
        ang = float(d.dxf.get("angle", 0.0) or 0.0) % 180.0
        if p is None or q is None or min(abs(ang), abs(ang - 90.0), abs(ang - 180.0)) > 0.1:
            continue
        ax = 1 if abs(ang - 90.0) <= 0.1 else 0
        lo, hi = sorted((float((p.x, p.y)[ax]), float((q.x, q.y)[ax])))
        if hi - lo < 1.0:
            continue
        edge: Set[Tuple[int, int, int]] = set()
        for h in u.get("scope_entity_handles") or []:
            e = doc.entitydb.get(str(h))
            if e is None or e.dxftype() not in ("LINE", "LWPOLYLINE"):
                continue
            for v in _verts(e):
                side = 0 if abs(v[ax] - lo) <= 0.05 else 1 if abs(v[ax] - hi) <= 0.05 else None
                if side is not None:
                    edge.add((side, round(v[0] * 10), round(v[1] * 10)))
        if len({k[0] for k in edge}) < 2:
            continue
        if loose is None:
            loose = [(str(e.dxf.handle), _verts(e)) for e in msp.query("LINE LWPOLYLINE") if str(e.dxf.handle).upper() not in taken]
        for h, vs in loose:
            if h.upper() in taken or len(vs) < 2 or any(v[ax] < lo - 0.05 or v[ax] > hi + 0.05 for v in vs):
                continue
            sides = {side for v in vs for side in (0, 1) if any(
                (side, round(v[0] * 10) + i, round(v[1] * 10) + j) in edge for i in (-1, 0, 1) for j in (-1, 0, 1))}
            if len(sides) == 2:
                # Kèm chi tiết nằm gọn trong đường bao đó (lỗ khoét, bậc) để không bị bỏ lại giữa hình
                lo_c, hi_c = min(v[1 - ax] for v in vs), max(v[1 - ax] for v in vs)
                pad_c = max(0.05, 0.01 * (hi_c - lo_c))  # nét cắt theo vòng tròn phóng to: đầu nét nhô ra khỏi đường bao một chút
                lo_c, hi_c = lo_c - pad_c, hi_c + pad_c
                inside = [g for g, ws in loose if g != h and g.upper() not in taken and ws
                          and all(lo - 0.05 <= w[ax] <= hi + 0.05 and lo_c <= w[1 - ax] <= hi_c for w in ws)] if len(vs) >= 3 else []
                for g in [h] + inside:
                    u.setdefault("scope_entity_handles", []).append(g)
                    taken.add(g.upper())
                added += 1
    return added


def _merge_echo_neighbour_edits(doc: Any, edit_batch: Dict[str, Any], request_text: Optional[str]) -> int:
    """Đoạn KẾ BÊN trong chuỗi (chung một chân, không chứa đoạn được yêu cầu) bị thêm lệnh dài ra đúng bằng lượng thay đổi: đoạn đó chỉ
    phải dời đi, không dài thêm. Bỏ lệnh lặp, chuyển phạm vi hình của nó cho lệnh chính khi nó nằm ở phía được dời."""
    from backend.services.cad_chat_service import _extract_pairs
    ues = [u for u in (edit_batch.get("universal_dimension_edits") or []) if isinstance(u, dict)]
    pairs = [(float(p["old"]), float(p["new"])) for p in _extract_pairs(request_text or "")]
    if len(ues) < 2 or not pairs:
        return 0
    info: Dict[int, Tuple[int, float, float, float, float, bool]] = {}  # trục, chân 1, chân 2, số cũ, lượng đổi, được yêu cầu
    for u in ues:
        d = doc.entitydb.get(str(u.get("target_dim_handle") or ""))
        if d is None or d.dxftype() != "DIMENSION" or (d.dxf.dimtype & 7) != 0 or u.get("new_measurement") is None or u.get("concentric_center"):
            continue
        p, q = d.dxf.get("defpoint2"), d.dxf.get("defpoint3")
        ang = float(d.dxf.get("angle", 0.0) or 0.0) % 180.0
        if p is None or q is None or min(ang, abs(ang - 90.0), 180.0 - ang) > 0.1:
            continue
        ax = 1 if abs(ang - 90.0) <= 0.1 else 0
        a, b = float((p.x, p.y)[ax]), float((q.x, q.y)[ax])
        new = float(u["new_measurement"])
        lf = 1.0
        try:
            lf = abs(float(d.get_dim_style_override().get("dimlfac", 1.0) or 1.0)) if hasattr(d, "get_dim_style_override") else abs(float(d.override().get("dimlfac", 1.0) or 1.0))
        except Exception:
            pass
        old = abs(b - a) * lf
        info[id(u)] = (ax, a, b, old, new - old, any(abs(old - o) <= max(0.06, 0.001 * o) and abs(new - n) <= 0.06 for o, n in pairs))
    gone: Set[int] = set()
    for r in ues:
        ir = info.get(id(r))
        if ir is None or not ir[5]:
            continue
        lo, hi = sorted(ir[1:3])
        for n in ues:
            i_n = info.get(id(n))
            if i_n is None or i_n[5] or id(n) in gone or i_n[0] != ir[0] or abs(i_n[4] - ir[4]) > 0.05 or abs(ir[4]) < 0.05:
                continue
            nlo, nhi = sorted(i_n[1:3])
            right, left = abs(nlo - hi) <= 0.05, abs(nhi - lo) <= 0.05
            if not (right or left):
                continue
            mode = str(r.get("anchor_mode") or "center").lower()
            fixed = ir[1] if mode == "xline1" else ir[2] if mode == "xline2" else None
            if fixed is None:
                continue
            if (right and abs(fixed - lo) <= 0.05) or (left and abs(fixed - hi) <= 0.05):
                have = {str(h).upper() for h in r.get("scope_entity_handles") or []}
                r["scope_entity_handles"] = list(r.get("scope_entity_handles") or []) + [
                    h for h in n.get("scope_entity_handles") or [] if str(h).upper() not in have]
            gone.add(id(n))
    if gone:
        dead = {str(u.get("target_dim_handle") or "").upper() for u in ues if id(u) in gone}
        edit_batch["universal_dimension_edits"] = [u for u in ues if id(u) not in gone]
        for key in ("dimension_verifications", "soft_dimension_verifications"):
            if edit_batch.get(key):
                edit_batch[key] = [v for v in edit_batch[key] if not (isinstance(v, dict) and str(v.get("handle") or "").upper() in dead)]
        logger.info("Dropped %d neighbour edits that only repeated the requested change", len(gone))
    return len(gone)


def _entity_xy_box(ent: Any) -> Optional[Tuple[float, float, float, float]]:
    try:
        from ezdxf import bbox as _bb

        if ent is None or ent.dxftype() == "DIMENSION":
            return None
        ext = _bb.extents([ent], fast=True)
        return (ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y) if ext.has_data else None
    except Exception:
        return None


def _handles_near(doc: Any, box: Tuple[float, float, float, float]) -> List[str]:
    """Các nét nằm trọn trong khung."""
    out = []
    for e in doc.modelspace().query("LINE LWPOLYLINE ARC CIRCLE ELLIPSE SPLINE HATCH INSERT"):
        b = _entity_xy_box(e)
        if b and box[0] - 0.1 <= b[0] and b[2] <= box[2] + 0.1 and box[1] - 0.1 <= b[1] and b[3] <= box[3] + 0.1:
            out.append(str(e.dxf.handle).upper())
    return out


def _loose_from_rest(doc: Any, near: Set[str], own: Set[str]) -> Set[str]:
    """Trong các nét sát tấm, chỉ giữ nét không nối với nét nào ngoài nhóm (đầu bu lông, đệm); nét là đầu trụ / chi tiết khác nối
    tiếp ra xa thì bỏ, nếu không trụ bị rách ở chỗ nối."""
    if not near:
        return set()

    def tips(e: Any) -> List[Tuple[float, float]]:
        t = e.dxftype()
        if t == "LINE":
            return [(e.dxf.start.x, e.dxf.start.y), (e.dxf.end.x, e.dxf.end.y)]
        if t == "ARC":
            return [(e.start_point.x, e.start_point.y), (e.end_point.x, e.end_point.y)]
        if t == "LWPOLYLINE":
            q = [(p[0], p[1]) for p in e.get_points("xy")]
            return [q[0], q[-1]] if q else []
        return []

    keep = set(near)
    ends = {str(e.dxf.handle).upper(): tips(e) for e in doc.modelspace().query("LINE ARC LWPOLYLINE")}
    grew = True
    while grew:
        grew = False
        rest = {(round(x, 1), round(y, 1)) for h, ps in ends.items() if h not in keep and h not in own for x, y in ps}
        for h in list(keep):
            if any((round(x, 1), round(y, 1)) in rest for x, y in ends.get(h, [])):
                keep.discard(h)
                grew = True
    return keep


def _edit_every_measured_place(doc: Any, edit_batch: Dict[str, Any], measured_focus: Dict[float, Set[str]], new_of: Dict[float, float],
                               specs: Dict[str, Dict[str, Any]]) -> int:
    """AI đã chọn đúng N chỗ thì cả N chỗ phải được sửa: chỗ nào các bước trước không lập lệnh thì thêm lệnh kéo cho nó. Chạy sau
    các lệnh khác nên nếu một lệnh trước đã đưa nó tới đúng số thì lượng kéo bằng 0."""
    ues = edit_batch.setdefault("universal_dimension_edits", [])
    done = {str(u.get("target_dim_handle") or "").upper() for u in ues}
    tips: List[Tuple[str, float, float]] = []
    for e in doc.modelspace().query("LINE ARC LWPOLYLINE CIRCLE"):
        try:
            from backend.services.geometry_measure_service import _points

            tips += [(str(e.dxf.handle).upper(), q[0], q[1]) for q in _points(e)]
        except Exception:
            continue

    def covered(s: Dict[str, Any], sp: Any) -> bool:
        """Đã có lệnh kéo đúng đoạn này mà phạm vi gồm cả nét ở hai đầu: thêm lệnh nữa sẽ kéo hai lần."""
        feet = [{h for h, x, y in tips if abs(x - p[0]) <= 0.1 and abs(y - p[1]) <= 0.1} for p in (s["p1"], s["p2"])]
        for u in ues:
            o = _dim_axis_span(doc, str(u.get("target_dim_handle") or ""))
            if o is None or o[0] != sp[0] or abs(o[1] - sp[1]) > 0.1 or abs(o[2] - sp[2]) > 0.1:
                continue
            scope = {str(x).upper() for x in u.get("scope_entity_handles") or []}
            if all(f & scope for f in feet):
                return True
        return False

    n = 0
    for v, hs in measured_focus.items():
        new = new_of.get(round(v, 4))
        if new is None:
            continue
        for h in sorted(hs - done):
            s = specs.get(h) or {}
            sp = _dim_axis_span(doc, h)
            if s.get("kind") != "linear" or sp is None or not s.get("body"):
                continue
            scope = [] if covered(s, sp) else _handles_near(doc, tuple(s["body"]))
            if not scope:
                continue
            ues.append({"target_dim_handle": h, "new_measurement": round(new, 6), "anchor_mode": "center", "anchor_point": None, "symmetric": True,
                        "cut_zone_tolerance": 3.0, "scope_entity_handles": scope, "disable_island_filter": False})
            n += 1
    if n:
        logger.info("Measured places without an edit: added %d", n)
    return n


def _edit_measured_places_directly(source_dxf: Path, edit_batch: Dict[str, Any], lost: Dict[float, Set[str]], measured: Dict[str, Any],
                                   request_text: str, sheets: List[Dict[str, Any]]) -> Set[str]:
    """Lệnh kéo dựng thẳng từ các chỗ đã đo, dùng khi không bộ lập kế hoạch nào nhận chỗ đó. Trả về các chỗ đã có lệnh."""
    import ezdxf

    from backend.services.dwg_constraint_solver import parse_explicit_transitions
    from backend.services.part_replica_planner import plan_part_replicas

    doc = ezdxf.readfile(str(source_dxf))
    specs = {str(h).upper(): s for h, s in zip(measured["handles"], measured["specs"])}
    new_of = {round(float(t["old"]), 4): float(t["new"]) for t in parse_explicit_transitions(request_text or "")}
    if not _edit_every_measured_place(doc, edit_batch, lost, new_of, specs):
        return set()
    _keep_total_of_measured_steps(doc, edit_batch, specs)
    _cohere_aligned_measured_edits(doc, edit_batch, {h for hs in lost.values() for h in hs})
    _merge_same_measured_span(doc, edit_batch, specs)
    _circle_in_one_edit(doc, edit_batch, specs)
    _keep_iso_moves_off_measured(doc, edit_batch, specs)
    plan_part_replicas(doc, doc.modelspace(), edit_batch, [], sheets)
    return {str(u.get("target_dim_handle") or "").upper() for u in edit_batch.get("universal_dimension_edits") or []}


def _keep_total_of_measured_steps(doc: Any, edit_batch: Dict[str, Any], specs: Dict[str, Dict[str, Any]]) -> int:
    """Đoạn không ghi số nằm trong một thân dài hơn (bậc trục, đoạn đế...): sửa đoạn đó thì chiều dài tổng giữ nguyên, đoạn kề bên
    co/giãn bù — như khi bản vẽ có ghi chuỗi kích thước. Bậc nhỏ sát mép (vát, rãnh) đi theo mép dời."""
    n = 0
    for u in edit_batch.get("universal_dimension_edits") or []:
        h = str(u.get("target_dim_handle") or "").upper()
        s = specs.get(h) or {}
        # hình ở tờ khác có chỗ đo riêng thì có lệnh riêng: gộp chung phạm vi thì lệnh này không kéo tới nơi mà chỗ kia lại bị coi là đã có lệnh
        away = [o["body"] for k, o in specs.items() if k != h and o.get("body") and (o.get("at"), o.get("sheet")) != (s.get("at"), s.get("sheet"))]
        if s.get("body") and away:
            mine = [e_h for e_h in u.get("scope_entity_handles") or [] for bb in [_entity_xy_box(doc.entitydb.get(str(e_h).upper()))]
                    if not (bb and any(o[0] - 0.1 <= bb[0] and bb[2] <= o[2] + 0.1 and o[1] - 0.1 <= bb[1] and bb[3] <= o[3] + 0.1 for o in away))]
            if mine:
                u["scope_entity_handles"] = mine
        if s.get("keep_out"):
            # hình chiếu khác trên tờ (khác tỉ lệ, không gióng thẳng hàng) có chỗ đo riêng: không kéo theo lần nữa
            kept = []
            for e_h in u.get("scope_entity_handles") or []:
                bb = _entity_xy_box(doc.entitydb.get(str(e_h).upper()))
                if bb and any(o[0] - 0.1 <= bb[0] and bb[2] <= o[2] + 0.1 and o[1] - 0.1 <= bb[1] and bb[3] <= o[3] + 0.1 for o in s["keep_out"]):
                    continue
                kept.append(e_h)
            if kept:
                u["scope_entity_handles"] = kept
        edges = [float(v) for v in s.get("edges") or []]
        sp = _dim_axis_span(doc, h) if edges else None
        dm = doc.entitydb.get(h)
        if sp is None or dm is None or u.get("explicit_delta") is not None:
            continue
        ax, lo, hi = sp[:3]
        if s.get("plate"):
            # một tấm riêng trong cụm lắp: chỉ tấm đó (và phần gắn ngay trên nó) dài ra, tấm khác trong cụm đứng yên; đầu nào bằng mép
            # với cụm thì giữ bằng mép
            y0, y1 = s["plate"]
            slack = max(0.1, y1 - y0)
            core: Set[str] = set()  # cạnh của chính tấm: bắt đầu từ một đầu tấm, và các đoạn nối tiếp chúng trên cùng cạnh
            inside = {c_h: _entity_xy_box(doc.entitydb.get(c_h)) for c_h in _handles_near(doc, (lo, y0, hi, y1) if ax == 0 else (y0, lo, y1, hi))}
            near_end = 0.05 * (hi - lo)
            for c_h, cb in inside.items():
                if cb and (cb[ax] <= lo + near_end or cb[ax + 2] >= hi - near_end):
                    core.add(c_h)
            grown = True
            while grown:
                grown = False
                for c_h, cb in inside.items():
                    if c_h in core or not cb or cb[ax + 2] - cb[ax] < 0.05:
                        continue
                    mates = [inside[k] for k in core if inside[k] and abs(inside[k][1 - ax] - cb[1 - ax]) <= 0.02]
                    if any(abs(m[ax + 2] - cb[ax]) <= 0.02 for m in mates) and any(abs(m[ax] - cb[ax + 2]) <= 0.02 for m in mates):
                        core.add(c_h)
                        grown = True
            wide = set(_handles_near(doc, (lo, y0 - slack, hi, y1 + slack) if ax == 0 else (y0 - slack, lo, y1 + slack, hi)))
            own = sorted(core | _loose_from_rest(doc, wide - core, core))
            if own:
                flush_lo, flush_hi = abs(lo - edges[0]) <= 0.1, abs(hi - edges[-1]) <= 0.1
                p2 = float((dm.dxf.defpoint2.x, dm.dxf.defpoint2.y)[ax])
                # chỗ cắt không trùng điểm nối của hai nửa cạnh, nếu không hai nửa tách rời nhau
                cut = (lo + hi) * 0.5 + max(0.2, 0.013 * (hi - lo))
                at = [cut, (y0 + y1) * 0.5] if ax == 0 else [(y0 + y1) * 0.5, cut]
                u.update(scope_entity_handles=own, anchor_point=at, symmetric=not (flush_lo or flush_hi),
                         anchor_mode="center" if not (flush_lo or flush_hi) else "xline1" if (abs(p2 - lo) <= 0.05) == flush_lo else "xline2")
                n += 1
            continue
        if abs(lo - edges[0]) <= 0.1 and abs(hi - edges[-1]) <= 0.1:
            # chính là kích thước tổng; nếu biên dạng là một hình tròn thì chỉ vòng đó đổi, vòng trong và lỗ đồng tâm đứng yên
            b = s.get("body") or []
            rim = [c for c in _round_shapes(doc.modelspace()) if abs(2.0 * c[3] - (hi - lo)) <= 0.15 and len(b) == 4
                   and abs(c[1] - (b[0] + b[2]) * 0.5) <= 0.15 and abs(c[2] - (b[1] + b[3]) * 0.5) <= 0.15]
            if rim:
                u["scope_entity_handles"] = sorted({str(x).upper() for c in rim for x in (c[0] if isinstance(c[0], (list, tuple, set)) else [c[0]])})
                n += 1
            continue
        if abs((lo - edges[0]) - (edges[-1] - hi)) <= max(0.3, 0.02 * (hi - lo)):
            continue  # phần nằm cân giữa thân (cổ, tai, gân): nở đều hai bên như lệnh đã lập
        delta = abs(float(u["new_measurement"]) / float(s.get("lfac") or 1.0) - (hi - lo))
        need = max(4.0 * delta, min(5.0, 0.2 * (edges[-1] - edges[0])), 0.03 * (edges[-1] - edges[0]))

        def room(side: int) -> Optional[Tuple[float, float]]:
            """(khoảng nhường, chỗ dừng của phần dời) ở phía trên (+1) / dưới (-1) đoạn đang sửa."""
            beyond = [e for e in edges if e > hi + 0.05] if side > 0 else [e for e in reversed(edges) if e < lo - 0.05]
            at = hi if side > 0 else lo
            for e in beyond:
                if abs(e - at) >= need:
                    return abs(e - at), at + side * min(1.0, abs(e - at) * 0.25)
                at = e
            return None

        up, down = room(1), room(-1)
        if up is None and down is None:
            continue
        side = 1 if down is None or (up is not None and up[0] >= down[0]) else -1
        limit = (up if side > 0 else down)[1]  # type: ignore[index]
        p2 = float((dm.dxf.defpoint2.x, dm.dxf.defpoint2.y)[ax])
        fixed_is_p1 = (abs(p2 - lo) <= 0.05) == (side > 0)  # neo mép phía không dời
        u.update(anchor_mode="xline1" if fixed_is_p1 else "xline2", symmetric=False, anchor_point=None,
                 moving_side_limit_axis=round(limit, 4))
        if s.get("body"):
            # cả bề ngang của thân phải dời cùng nhau (nửa trên và nửa dưới trục), không chỉ các nét gần chỗ đo
            have = [str(x).upper() for x in u.get("scope_entity_handles") or []]
            u["scope_entity_handles"] = have + [x for x in _handles_near(doc, tuple(s["body"])) if x not in set(have)]
        n += 1
    return n


def _circle_in_one_edit(doc: Any, edit_batch: Dict[str, Any], specs: Dict[str, Dict[str, Any]]) -> int:
    """Hình tròn (kể cả vẽ bằng nhiều đoạn thẳng ngắn) đo được cả bề ngang lẫn bề cao: một lệnh là đủ đổi cả đường kính, lệnh thứ hai
    sẽ đổi thêm lần nữa."""
    used: Set[str] = set()
    discs = {c[0]: c for c in _round_shapes(doc.modelspace())}
    kept: List[Dict[str, Any]] = []
    n = 0
    for u in edit_batch.get("universal_dimension_edits") or []:
        h = str(u.get("target_dim_handle") or "").upper()
        sp = _dim_axis_span(doc, h) if h in specs else None
        if sp is None:
            kept.append(u)
            continue
        mine = set()
        for x in u.get("scope_entity_handles") or []:
            c = discs.get(str(x).upper())
            if c is not None and abs(2.0 * c[3] - (sp[2] - sp[1])) <= 0.1 and abs(c[1 + sp[0]] - (sp[1] + sp[2]) * 0.5) <= 0.1:
                mine.add(str(x).upper())
        again = mine & used
        used |= mine
        if again:
            u["scope_entity_handles"] = [x for x in u["scope_entity_handles"] if str(x).upper() not in again]
            n += 1
            if not u["scope_entity_handles"]:
                continue
        kept.append(u)
    if n:
        edit_batch["universal_dimension_edits"] = kept
    return n


def _keep_iso_moves_off_measured(doc: Any, edit_batch: Dict[str, Any], specs: Dict[str, Dict[str, Any]]) -> int:
    """Hình chiếu thẳng có chỗ đo riêng đã được kéo bằng lệnh của nó: lệnh dời dành cho hình phối cảnh không được dời thêm các mẩu nét
    trong hình đó (mẩu cung nhỏ dễ bị nhận nhầm là nét phối cảnh)."""
    bodies = [s["body"] for s in specs.values() if s.get("body")]
    ops, n = [], 0
    for op in edit_batch.get("isometric_stretches") or []:
        had = list(op.get("target_handles") or [])
        left = [h for h in had for b in [_entity_xy_box(doc.entitydb.get(str(h).upper()))]
                if not (b and any(o[0] - 0.1 <= b[0] and b[2] <= o[2] + 0.1 and o[1] - 0.1 <= b[1] and b[3] <= o[3] + 0.1 for o in bodies))]
        n += len(had) - len(left)
        own_dim = str(op.get("dim_handle") or "").upper() in specs
        if (had and not left) or (not had and own_dim):
            continue
        op["target_handles"] = left
        if own_dim:
            op["dim_handle"] = None
        ops.append(op)
    if edit_batch.get("isometric_stretches"):
        edit_batch["isometric_stretches"] = ops
    return n


def _merge_same_measured_span(doc: Any, edit_batch: Dict[str, Any], specs: Dict[str, Dict[str, Any]]) -> int:
    """Nhiều chỗ đo của cùng một đoạn (trùng trục, trùng hai mép, cùng tỉ lệ) mà phạm vi nét chồng nhau: mỗi lệnh sẽ kéo thêm một lần.
    Gộp thành một lệnh, phạm vi là hợp của các lệnh."""
    groups: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}
    for u in edit_batch.get("universal_dimension_edits") or []:
        h = str(u.get("target_dim_handle") or "").upper()
        sp = _dim_axis_span(doc, h) if h in specs else None
        if sp is not None:
            groups.setdefault((sp[0], round(sp[1], 1), round(sp[2], 1), round(float(specs[h].get("lfac") or 1.0), 4)), []).append(u)
    drop: List[int] = []
    for us in groups.values():
        while len(us) > 1:
            lead = us.pop(0)
            scope = {str(x).upper() for x in lead.get("scope_entity_handles") or []}
            for u in list(us):
                other = {str(x).upper() for x in u.get("scope_entity_handles") or []}
                if scope & other:  # không chung nét nào (tờ khác, hình khác) thì mỗi chỗ giữ lệnh riêng
                    scope |= other
                    us.remove(u)
                    drop.append(id(u))
            lead["scope_entity_handles"] = sorted(scope)
    if drop:
        edit_batch["universal_dimension_edits"] = [u for u in edit_batch["universal_dimension_edits"] if id(u) not in set(drop)]
    return len(drop)


def _cohere_aligned_measured_edits(doc: Any, edit_batch: Dict[str, Any], measured: Set[str]) -> int:
    """Một đoạn không ghi số đo được ở hai hình chiếu gióng thẳng hàng (cùng trục, trùng hai mép): hai lệnh kéo phải giữ cùng một
    phía và cắt cùng một chỗ, nếu không một hình dài sang trái, hình kia dài sang phải, hết gióng nhau."""
    groups: Dict[Tuple[int, float, float], List[Dict[str, Any]]] = {}
    for u in edit_batch.get("universal_dimension_edits") or []:
        h = str(u.get("target_dim_handle") or "").upper()
        sp = _dim_axis_span(doc, h) if h in measured else None
        if sp is not None:
            groups.setdefault((sp[0], round(sp[1], 1), round(sp[2], 1)), []).append(u)
    n = 0
    for (ax, _lo, _hi), us in groups.items():
        if len(us) < 2:
            continue
        sided = [u for u in us if str(u.get("anchor_mode") or "").lower() in ("xline1", "xline2")] or us
        lead = max(sided, key=lambda u: len(u.get("scope_entity_handles") or []))
        for u in us:
            if u is lead or u.get("anchor_mode") == lead.get("anchor_mode"):
                continue
            u["anchor_mode"] = lead.get("anchor_mode")
            u["symmetric"] = lead.get("symmetric", False)
            if lead.get("anchor_point") and u.get("anchor_point"):
                pt = list(u["anchor_point"])
                pt[ax] = lead["anchor_point"][ax]
                u["anchor_point"] = pt
            if u.get("anchor_mode") in ("xline1", "xline2"):
                # hai kích thước có thể ghi ngược chân nhau: giữ cùng một PHÍA, không phải cùng tên chân
                feet = [doc.entitydb.get(str(x.get("target_dim_handle") or "").upper()) for x in (lead, u)]
                if all(feet) and abs((feet[0].dxf.defpoint2.x, feet[0].dxf.defpoint2.y)[ax] - (feet[1].dxf.defpoint2.x, feet[1].dxf.defpoint2.y)[ax]) > 0.2:
                    u["anchor_mode"] = "xline2" if u["anchor_mode"] == "xline1" else "xline1"
            if lead.get("anchor_point") is None:
                u["anchor_point"] = None
            for key in ("moving_side_limit_axis", "explicit_delta"):
                u.pop(key, None)
                if lead.get(key) is not None:
                    u[key] = lead[key]
            n += 1
    return n


def _round_shapes(msp: Any) -> List[Tuple[str, float, float, float]]:
    """[(handle, cx, cy, r)] các hình tròn, kể cả hình tròn vẽ bằng nhiều đoạn thẳng ngắn (bản vẽ xuất từ phần mềm khác)."""
    out: List[Tuple[str, float, float, float]] = []
    for e in msp.query("CIRCLE LWPOLYLINE"):
        if e.dxftype() == "CIRCLE":
            out.append((str(e.dxf.handle).upper(), float(e.dxf.center.x), float(e.dxf.center.y), float(e.dxf.radius)))
            continue
        pts = [(float(p[0]), float(p[1])) for p in e.get_points("xyb") if abs(float(p[2])) <= 1e-9]
        if len(pts) < 12 or len(pts) != len(e) or not (e.closed or math.dist(pts[0], pts[-1]) <= 1e-4):
            continue
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        r, c = (w + h) / 4.0, ((max(xs) + min(xs)) / 2.0, (max(ys) + min(ys)) / 2.0)
        if r > 1e-6 and abs(w - h) <= 0.01 * r and all(abs(math.dist(p, c) - r) <= 0.01 * r for p in pts):
            out.append((str(e.dxf.handle).upper(), c[0], c[1], r))
    return out


def _pair_round_shape_dims(doc: Any, msp: Any, edit_batch: Dict[str, Any]) -> int:
    """Vòng tròn ghi đường kính cả theo phương ngang lẫn phương đứng: đổi một số thì số kia của CÙNG vòng tròn cũng phải đổi. Thêm
    lệnh sửa cho số còn lại, phạm vi là các nét đang được sửa nằm trong vòng tròn đó."""
    ues = [u for u in (edit_batch.get("universal_dimension_edits") or []) if isinstance(u, dict)]
    if not ues:
        return 0

    def _linear(d: Any) -> Optional[Tuple[int, float, float, float, float]]:
        """(trục, đầu, cuối, toạ độ hai chân trên trục kia)"""
        if d is None or d.dxftype() != "DIMENSION" or (d.dxf.dimtype & 7) not in (0, 1):
            return None
        p, q = d.dxf.get("defpoint2"), d.dxf.get("defpoint3")
        if p is None or q is None:
            return None
        if (d.dxf.dimtype & 7) == 1:
            ax = 0 if abs(p.y - q.y) <= 1e-3 else 1 if abs(p.x - q.x) <= 1e-3 else None
        else:
            ang = float(d.dxf.get("angle", 0.0) or 0.0) % 180.0
            ax = 1 if abs(ang - 90.0) <= 0.1 else 0 if min(ang, 180.0 - ang) <= 0.1 else None
        if ax is None:
            return None
        lo, hi = sorted(((p.x, p.y)[ax], (q.x, q.y)[ax]))
        return ax, float(lo), float(hi), float((p.x, p.y)[1 - ax]), float((q.x, q.y)[1 - ax])

    rounds = _round_shapes(msp)
    dims = [(str(d.dxf.handle).upper(), d, _linear(d)) for d in msp.query("DIMENSION")]
    edited = {str(u.get("target_dim_handle") or "").upper() for u in ues}

    def _spans(l: Tuple[int, float, float, float, float], c: Tuple[str, float, float, float]) -> bool:
        ax, lo, hi, o1, o2 = l
        _, cx, cy, r = c
        tol, mid, off = max(0.02, 0.01 * r), (cx, cy)[ax], (cx, cy)[1 - ax]
        return abs(hi - lo - 2 * r) <= tol and abs((lo + hi) / 2.0 - mid) <= tol and min(abs(o1 - off), abs(o2 - off)) <= 1.6 * r

    added = 0
    for u in list(ues):
        l = _linear(doc.entitydb.get(str(u.get("target_dim_handle") or "")))
        if l is None or l[2] - l[1] < 1e-3 or u.get("new_measurement") is None:
            continue
        scope = [str(h) for h in u.get("scope_entity_handles") or []]
        in_scope = {h.upper() for h in scope}
        # Vòng tròn đang được sửa mà bề rộng theo phương này đúng bằng số đo (kể cả số ghi ở hình chiếu gióng thẳng phía trên)
        discs = [c for c in rounds if c[0] in in_scope and abs(2 * c[3] - (l[2] - l[1])) <= max(0.02, 0.01 * c[3])
                 and abs((c[1], c[2])[l[0]] - (l[1] + l[2]) / 2.0) <= max(0.02, 0.01 * c[3])]
        for c in discs:
            for h, d, m in dims:
                if h in edited or m is None or not _spans(m, c):
                    continue
                r_out = c[3] * 1.01 + 0.02
                inside = []
                for g in scope:
                    e = doc.entitydb.get(g)
                    if e is None or e.dxftype() == "DIMENSION":
                        continue
                    b = _dxf_entity_bbox(e, doc)
                    if b and b[0] >= c[1] - r_out and b[2] <= c[1] + r_out and b[1] >= c[2] - r_out and b[3] <= c[2] + r_out:
                        inside.append(g)
                edit_batch["universal_dimension_edits"].append({
                    "target_dim_handle": h, "new_measurement": u["new_measurement"], "anchor_mode": "center", "anchor_point": None,
                    "scope_entity_handles": inside or [c[0]], "symmetric": True,
                    "cut_zone_tolerance": u.get("cut_zone_tolerance", 3.0), "disable_island_filter": True,
                })
                edited.add(h)
                added += 1
    if added:
        logger.info("Round shapes: %d matching diameter dimensions edited together", added)
    return added


def _drop_edits_on_discarded_sheets(doc: Any, edit_batch: Dict[str, Any], cancelled: List[Tuple[float, float, float, float]],
                                    sheet_list: Optional[List[Dict[str, Any]]]) -> int:
    """Tờ bị gạch bỏ giữ nguyên hiện trạng: kích thước chỉ nằm trên tờ đó (không thuộc tờ còn hiệu lực nào) thì không sửa. Sửa nửa
    vời ở đó làm hình bị hở vì các bước đồng bộ khác đều bỏ qua tờ này."""
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    if not ues or not cancelled:
        return 0

    def _crossed_out(b: Any) -> bool:
        area = max((float(b[2]) - float(b[0])) * (float(b[3]) - float(b[1])), 1e-6)
        return any(max(0.0, min(b[2], c[2]) - max(b[0], c[0])) * max(0.0, min(b[3], c[3]) - max(b[1], c[1])) / area >= 0.7
                   for c in cancelled)
    live = [s["bbox"] for s in (sheet_list or [])
            if isinstance(s, dict) and s.get("bbox") and len(s["bbox"]) >= 4 and not _crossed_out(s["bbox"])]

    def _dead(handle: Any) -> bool:
        ent = doc.entitydb.get(str(handle or "").split("#", 1)[0].upper())
        p = (ent.dxf.get("text_midpoint") or ent.dxf.get("defpoint")) if ent is not None and ent.dxftype() == "DIMENSION" else None
        if p is None:
            return False

        def _in(b: Any) -> bool:
            return float(b[0]) <= p.x <= float(b[2]) and float(b[1]) <= p.y <= float(b[3])
        return any(_in(b) for b in cancelled) and not any(_in(b) for b in live)
    kept = [u for u in ues if not _dead(u.get("target_dim_handle"))]
    if not live or not kept or len(kept) == len(ues):
        return 0
    edit_batch["universal_dimension_edits"] = kept
    for key in ("dimension_verifications", "soft_dimension_verifications"):
        if edit_batch.get(key):
            edit_batch[key] = [v for v in edit_batch[key] if not (isinstance(v, dict) and _dead(v.get("handle")))]
    return len(ues) - len(kept)


def _drop_repeating_pattern_skins(ops: List[Dict[str, Any]], all_skin: List[Tuple[Any, Tuple[float, float, float, float]]],
                                  t_old: float) -> List[Dict[str, Any]]:
    """Ren vít, khía núm vặn, gân tản nhiệt: nhiều nét song song lặp lại sát nhau, khoảng cách tình cờ bằng độ dày tấm. Tấm thật
    chỉ có vài nét kề (hai mặt, thêm tấm chồng). Bỏ các cặp nằm trong cụm nét lặp, kể cả nét ngắn lẻ của chính chi tiết đó."""
    if not ops:
        return ops
    import numpy as np
    reach = 4.0 * t_old
    boxes = np.array([bb for _, bb in all_skin], dtype=float).reshape(-1, 4)
    where = {str(e.dxf.handle).upper(): k for k, (e, _) in enumerate(all_skin)}
    cache: Dict[int, Tuple[List[Tuple[float, float]], float]] = {}

    def _curve(k: int) -> Tuple[List[Tuple[float, float]], float]:
        if k not in cache:
            try:
                pts = _curve_samples(all_skin[k][0], max(1.0, t_old))
            except Exception:
                pts = []
            cache[k] = (pts, sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(pts, pts[1:])))
        return cache[k]

    def _pose(pts: List[Tuple[float, float]]) -> Tuple[Tuple[float, float], float]:
        p, q = pts[0], pts[-1]
        return ((p[0] + q[0]) * 0.5, (p[1] + q[1]) * 0.5), math.degrees(math.atan2(q[1] - p[1], q[0] - p[0])) % 180.0

    def near_idx(b: Any, r: float) -> Any:
        return np.nonzero((boxes[:, 0] - r <= b[2]) & (b[0] - r <= boxes[:, 2]) & (boxes[:, 1] - r <= b[3]) & (b[1] - r <= boxes[:, 3]))[0]

    crowded: List[List[float]] = []
    for o in ops:
        k = where.get(str(o["handle"]).upper())
        if k is None:
            continue
        pts, length = _curve(k)
        if len(pts) < 2 or length <= 0:
            continue
        b = boxes[k]
        near = near_idx(b, reach)
        core = pts[len(pts) // 8: max(len(pts) // 8 + 1, 7 * len(pts) // 8)]
        core = core[:: max(1, len(core) // 12)]
        n = 0
        for m in near:
            m = int(m)
            if m == k:
                continue
            p2, l2 = _curve(m)
            if len(p2) < 2 or not 0.5 <= l2 / length <= 2.0:
                continue
            g = [_dist_to_polyline(q, p2) for q in core]
            if max(g) <= reach and max(g) - min(g) <= 0.35 * t_old + 0.1 * max(g):
                n += 1
                if n >= 7:  # 6 nét ngoài chính cặp đang xét
                    break
        if n < 7:
            # Khía toả tròn: không song song hẳn nên không cách đều, nhưng vẫn là nhiều nét dài bằng nhau, gần cùng hướng, sát nhau
            mid, ang = _pose(pts)
            near_r = min(8.0 * t_old, length)
            n = 0
            for m in near_idx(b, near_r):
                p2, l2 = _curve(int(m))
                if int(m) == k or len(p2) < 2 or not 0.7 <= l2 / length <= 1.4:
                    continue
                mid2, ang2 = _pose(p2)
                turn = abs(ang - ang2)
                if math.hypot(mid[0] - mid2[0], mid[1] - mid2[1]) <= near_r and min(turn, 180.0 - turn) <= 12.0:
                    n += 1
        if n >= 7:
            crowded.append([float(v) for v in b])
    if not crowded:
        return ops
    pad = 2.0 * reach
    merged = True
    while merged:
        merged = False
        out: List[List[float]] = []
        for b in crowded:
            hit = next((c for c in out if b[0] - pad <= c[2] and c[0] - pad <= b[2] and b[1] - pad <= c[3] and c[1] - pad <= b[3]), None)
            if hit is None:
                out.append(list(b))
            else:
                hit[0], hit[1], hit[2], hit[3] = min(hit[0], b[0]), min(hit[1], b[1]), max(hit[2], b[2]), max(hit[3], b[3])
                merged = True
        crowded = out

    def _in_pattern(o: Dict[str, Any]) -> bool:
        k = where.get(str(o["handle"]).upper())
        if k is None:
            return False
        b = boxes[k]
        return any(c[0] - reach <= b[0] and b[2] <= c[2] + reach and c[1] - reach <= b[1] and b[3] <= c[3] + reach for c in crowded)
    return [o for o in ops if o.get("_thick") or not _in_pattern(o)]


def _plan_sheet_thickness_skins(doc: Any, msp: Any, edit_batch: Dict[str, Any], sheet_list: Optional[List[Dict[str, Any]]],
                                request_text: str = "") -> None:
    """Đổi độ dày tấm thể hiện bằng NÉT ĐÔI song song (mặt trong / mặt ngoài) trên mọi hình chiếu, kể cả chỗ không ghi số.

    Tấm uốn/dập/cuốn được vẽ bằng hai nét cách nhau đúng độ dày. Đổi độ dày (vd 2 -> 3) mà chỉ đổi số ghi hoặc chữ ghi chú thì
    hình vẫn giữ khoảng 2: đo lại sai, các hình chiếu không đồng bộ. Ở mỗi tờ có thay đổi độ dày (có kích thước độ dày, hoặc
    ghi chú / quy cách vật tư đổi độ dày), tìm mọi cặp nét song song cách nhau ~độ dày cũ; giữ nét mang kích thước bao (hoặc
    nét dài hơn), đặt lại nét kia cách đúng độ dày mới (plugin: skin_offsets). Nét nắp hai đầu và chân kích thước đi theo.
    """
    if not _thickness_intent(request_text):
        return  # đổi chiều dài / khoảng cách nhỏ: không phải độ dày tấm
    ues = list(edit_batch.get("universal_dimension_edits") or [])
    tus = list(edit_batch.get("text_updates") or [])
    sheets = [s for s in (sheet_list or []) if isinstance(s, dict) and s.get("bbox") and len(s["bbox"]) >= 4]
    if not sheets:
        return

    def _sheet_of(x: float, y: float) -> Optional[Dict[str, Any]]:
        best = None
        for s in sheets:
            b = s["bbox"]
            if b[0] <= x <= b[2] and b[1] <= y <= b[3]:
                area = (b[2] - b[0]) * (b[3] - b[1])
                if best is None or area < best[0]:
                    best = (area, s)
        return best[1] if best else None

    # 1) Cặp độ dày (cũ -> mới) và các tờ chịu ảnh hưởng
    pair_votes: Dict[Tuple[float, float], int] = {}
    affected: Dict[str, Dict[str, Any]] = {}
    thick_ue_by_dim: Dict[str, Dict[str, Any]] = {}
    ue_sheet_ids: Set[str] = set()
    for ue in ues:
        dh = str(ue.get("target_dim_handle") or "").upper()
        d_ent = doc.entitydb.get(dh)
        if d_ent is None or d_ent.dxftype() != "DIMENSION":
            continue
        try:
            shown = _shown_measurement(doc, d_ent)
        except Exception:
            shown = None
        try:
            meas = float(d_ent.get_measurement())
        except Exception:
            continue
        old_v = round(float(shown), 2) if shown is not None else round(meas, 2)
        new_v = float(ue.get("new_measurement") or 0.0)
        if not (0.3 <= old_v <= 12.0 and 0.3 <= new_v <= 12.0) or abs(new_v - old_v) < 0.05:
            continue
        old_nom = float(round(old_v)) if abs(old_v - round(old_v)) <= 0.3 else old_v
        pair_votes[(old_nom, new_v)] = pair_votes.get((old_nom, new_v), 0) + 1
        mp = d_ent.dxf.get("text_midpoint") or d_ent.dxf.get("defpoint")
        sh = _sheet_of(float(mp.x), float(mp.y)) if mp is not None else None
        if sh:
            affected[str(sh.get("id"))] = sh
            ue_sheet_ids.add(str(sh.get("id")))
        thick_ue_by_dim[dh] = ue
    num_rx = re.compile(r"(?<![0-9.])(\d+(?:\.\d+)?)(?![0-9.])")
    for tu in tus:
        ot, nt = str(tu.get("old_text") or ""), str(tu.get("new_text") or "")
        on = [float(x) for x in num_rx.findall(ot)]
        nn = [float(x) for x in num_rx.findall(nt)]
        if len(on) != len(nn):
            continue
        diffs = [(a, b) for a, b in zip(on, nn) if abs(a - b) > 1e-6]
        if len(diffs) != 1 or not (0.3 <= diffs[0][0] <= 12.0):
            continue
        ent = doc.entitydb.get(str(tu.get("handle") or "").split("#", 1)[0].upper())
        ins = getattr(getattr(ent, "dxf", None), "insert", None) if ent is not None else None
        if ins is None:
            continue
        pair_votes[diffs[0]] = pair_votes.get(diffs[0], 0) + 1
        sh = _sheet_of(float(ins.x), float(ins.y))
        if sh:
            affected[str(sh.get("id"))] = sh
    if not pair_votes:
        # Fallback cho bản vẽ không có số DIM hay text quy cách: lấy trực tiếp cặp (t_old -> t_new) từ câu lệnh độ dày
        from backend.services.dwg_constraint_solver import resolve_request_transitions
        for tr_r in (resolve_request_transitions(request_text or "") or []):
            try:
                ro = float(tr_r.get("old") or 0.0)
                rn = float(tr_r.get("new") or 0.0)
                if 0.3 <= ro <= 12.0 and 0.3 <= rn <= 12.0 and abs(rn - ro) >= 0.05:
                    pair_votes[(ro, rn)] = pair_votes.get((ro, rn), 0) + 1
            except Exception:
                pass
    if not pair_votes:
        return
    (t_old, t_new), _ = max(pair_votes.items(), key=lambda kv: kv[1])
    if not affected:
        # Khi toàn bộ bản vẽ không gắn DIM hay text 2x/3x cho chi tiết độ dày này -> quét trực tiếp các tờ trong file
        for s in sheets:
            sid_x = str(s.get("id") or "")
            if sid_x and str(s.get("kind") or "sheet") == "sheet" and s.get("category") != "reference":
                affected[sid_x] = s
    if not affected:
        return
    # Cùng chi tiết hoặc cụm lắp ráp ở tờ khác (công đoạn trước/sau, bản vẽ hàn/lắp ghép tổng thể) dù tờ đó KHÔNG ghi số độ dày:
    # 1) Lan theo mã chi tiết / tên sản phẩm của mọi tờ đã có thay đổi (cả tờ sửa DIM lẫn tờ sửa BOM/quy cách như Tờ 01/06 -> Tờ 02/06)
    # 2) Lan sang các bản vẽ lắp ráp/hàn có nhắc tới mã chi tiết đã bị đổi độ dày trong source_codes/texts
    def _part_keys(s: Dict[str, Any]) -> Set[str]:
        nm = str(s.get("name") or "")
        keys = {"code:" + c for c in re.findall(r"(?<![\d.])(\d\.\d\.\d{5})(?:\.\d+)?", nm)}
        for sc in (s.get("source_codes") or []):
            for c in re.findall(r"(?<![\d.])(\d\.\d\.\d{5})(?:\.\d+)?", str(sc or "")):
                if c in nm:
                    keys.add("code:" + c)
        base = _norm_vn(nm.split("(")[0]).strip()
        if len(base.split()) >= 2:
            keys.add("name:" + base)
        return keys
    def _own_detail_codes(s: Dict[str, Any]) -> Set[str]:
        nm = str(s.get("name") or "")
        codes = set(re.findall(r"(?<![\d.])(\d\.\d\.\d{5})(?:\.\d+)?", nm))
        if not codes:
            txt_head = " ".join(str(x or "") for x in (s.get("texts") or [])[:12])
            for sc in (s.get("source_codes") or []):
                for c in re.findall(r"(?<![\d.])(\d\.\d\.\d{5})(?:\.\d+)?", str(sc or "")):
                    if c in txt_head:
                        codes.add(c)
        return codes
    aff_keys: Set[str] = set()
    modified_detail_codes: Set[str] = set()
    for s_id_k, sh_k in list(affected.items()):
        aff_keys |= _part_keys(sh_k)
        if s_id_k in ue_sheet_ids or len(_own_detail_codes(sh_k)) <= 2:
            modified_detail_codes |= _own_detail_codes(sh_k)
    if aff_keys or modified_detail_codes:
        for s in sheets:
            sid_x = str(s.get("id") or "")
            if not sid_x or sid_x in affected or str(s.get("kind") or "sheet") != "sheet" or s.get("category") == "reference":
                continue
            if _part_keys(s) & aff_keys:
                affected[sid_x] = s
                continue
            if modified_detail_codes:
                s_refs = " ".join([str(x or "") for x in (s.get("source_codes") or [])] + [str(x or "") for x in (s.get("texts") or [])])
                if any(c in s_refs for c in modified_detail_codes):
                    affected[sid_x] = s
    if abs(t_new - t_old) < 0.05:
        return

    # Tờ bị gạch hủy: bỏ
    try:
        from cad.discard_marks import single_slash_regions
        cancelled = [tuple(float(v) for v in r["bbox"][:4]) for r in single_slash_regions(doc)
                     if str(r.get("layout") or "Model").lower() == "model" and r.get("bbox")]
    except Exception:
        cancelled = []

    dims_all = [d for d in msp.query("DIMENSION")]
    all_skin: List[Tuple[Any, Tuple[float, float, float, float]]] = []
    for ent in msp.query(" ".join(_SKIN_TYPES)):
        try:
            bb = _dxf_entity_bbox(ent, doc=doc)
        except Exception:
            bb = None
        if bb:
            all_skin.append((ent, bb))
    all_ends: List[Tuple[str, Tuple[float, float], Tuple[float, float]]] = []
    for e2 in msp.query("LINE LWPOLYLINE ARC SPLINE"):
        try:
            p2 = _curve_samples(e2, 1e9)
        except Exception:
            continue
        if p2:
            all_ends.append((str(e2.dxf.handle).upper(), p2[0], p2[-1]))
    ops: List[Dict[str, Any]] = []
    drop_ue_dims: Set[str] = set()
    lo_d, hi_d = 0.65 * t_old, 1.35 * t_old
    max_seg = max(0.5, t_old * 0.75)

    def _is_sheet_cancelled(sh_box: Any) -> bool:
        sx0, sy0, sx1, sy1 = float(sh_box[0]), float(sh_box[1]), float(sh_box[2]), float(sh_box[3])
        sh_area = max((sx1 - sx0) * (sy1 - sy0), 1e-6)
        for c in cancelled:
            ix = max(0.0, min(sx1, c[2]) - max(sx0, c[0]))
            iy = max(0.0, min(sy1, c[3]) - max(sy0, c[1]))
            if (ix * iy) / sh_area >= 0.70:
                return True
        return False

    for sid, sh in affected.items():
        b = sh["bbox"]
        if _is_sheet_cancelled(b):
            continue
        curves: List[Tuple[str, Any, Tuple[float, float, float, float], List[Tuple[float, float]], float]] = []
        for ent, bb in all_skin:
            if not (b[0] <= bb[0] and bb[2] <= b[2] and b[1] <= bb[1] and bb[3] <= b[3]):
                continue
            ext = max(bb[2] - bb[0], bb[3] - bb[1])
            if ext < 3.0 * t_old or ext > 0.9 * max(b[2] - b[0], b[3] - b[1]):
                continue  # nét nắp ngắn / khung tờ
            pts = _curve_samples(ent, max_seg)
            if len(pts) < 2:
                continue
            length = sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(pts, pts[1:]))
            curves.append((str(ent.dxf.handle).upper(), ent, bb, pts, length))
        if len(curves) < 2:
            continue
        # Đầu mút mọi nét trong tờ (để tìm nét nắp nối vào đầu nét đôi)
        sheet_ends = [x for x in all_ends if b[0] <= x[1][0] <= b[2] and b[1] <= x[1][1] <= b[3]]
        ortho = _orthographic_handles(doc, sheet_ends)

        # Chân kích thước trên từng nét (để biết nét nào mang kích thước bao)
        def _dim_feet(d: Any) -> List[Tuple[float, float]]:
            out_f = []
            for att in ("defpoint2", "defpoint3", "defpoint4", "defpoint5"):
                v = d.dxf.get(att)
                if v is not None and (abs(float(v.x)) + abs(float(v.y))) > 1e-9:
                    out_f.append((float(v.x), float(v.y)))
            return out_f
        sheet_dims = []
        for d in dims_all:
            mp = d.dxf.get("text_midpoint")
            if mp is not None and b[0] <= float(mp.x) <= b[2] and b[1] <= float(mp.y) <= b[3]:
                sheet_dims.append(d)

        used: Set[str] = set()
        cand_pairs: List[Tuple[float, int, int, float]] = []
        for i in range(len(curves)):
            hi_, ei, bi, pi, li = curves[i]
            for j in range(i + 1, len(curves)):
                hj, ej, bj, pj, lj = curves[j]
                if bi[0] - hi_d > bj[2] or bj[0] - hi_d > bi[2] or bi[1] - hi_d > bj[3] or bj[1] - hi_d > bi[3]:
                    continue
                if min(li, lj) / max(li, lj, 1e-9) < 0.7:
                    continue
                def _gaps(src: List[Tuple[float, float]], dst: List[Tuple[float, float]]) -> List[float]:
                    n = len(src)
                    core = src[int(n * 0.12): max(int(n * 0.12) + 1, int(n * 0.88))]
                    return [_dist_to_polyline(p, dst) for p in core[:: max(1, len(core) // 24)]]
                g1 = _gaps(pi, pj)
                g2 = _gaps(pj, pi)
                g = sorted(g1 + g2)
                if len(g) < 4:
                    continue
                med = g[len(g) // 2]
                spread = g[int(len(g) * 0.9)] - g[int(len(g) * 0.1)]
                if lo_d <= med <= hi_d and spread <= 0.3 * t_old and not _other_wall_gap(med, t_old, ei, ej, ortho):
                    cand_pairs.append((spread, i, j, med))
        cand_pairs.sort()
        for spread, i, j, med in cand_pairs:
            hi_, hj = curves[i][0], curves[j][0]
            if hi_ in used or hj in used:
                continue
            def _feet_on(k: int) -> List[str]:
                pk = curves[k][3]
                hits = []
                for d in sheet_dims:
                    if any(_dist_to_polyline(f, pk) <= 0.15 for f in _dim_feet(d)):
                        hits.append(str(d.dxf.handle).upper())
                return hits
            fi, fj = _feet_on(i), _feet_on(j)
            thick_dims = {h for h in set(fi) & set(fj)}
            score_i = len(set(fi) - thick_dims) * 1000 + curves[i][4]
            score_j = len(set(fj) - thick_dims) * 1000 + curves[j][4]
            keep, move = (i, j) if score_i >= score_j else (j, i)
            mv_h = curves[move][0]
            used.update({hi_, hj})
            # Cặp nét có kích thước độ dày mà bước hiểu yêu cầu KHÔNG chọn sửa -> chi tiết khác, giữ nguyên
            if thick_dims and not (thick_dims & set(thick_ue_by_dim)):
                continue
            # Cặp cạnh THẲNG đã có kích thước độ dày được sửa: lệnh kéo kích thước (có neo, giữ tổng chồng lớp) đã lo
            if curves[i][1].dxftype() == "LINE" and curves[j][1].dxftype() == "LINE" and (thick_dims & set(thick_ue_by_dim)):
                continue
            mv_pts = curves[move][3]
            ends = [mv_pts[0], mv_pts[-1]]
            neighbors = []
            for h2, q0, q1 in sheet_ends:
                if h2 in (hi_, hj):
                    continue
                if any(math.hypot(e[0] - q[0], e[1] - q[1]) <= 0.05 for e in ends for q in (q0, q1)):
                    neighbors.append(h2)
            for bh in _bridge_lines(sheet_ends, mv_pts, curves[keep][3], t_old, {hi_, hj} | set(neighbors)):
                neighbors.append(bh)
            neighbors, rigid_nb = _split_rigid_neighbors(doc, sheet_ends, neighbors, mv_pts, curves[keep][3], t_old,
                                                         {hi_, hj})
            ops.append({
                "handle": mv_h,
                "ref_handle": curves[keep][0],
                "distance": _skin_gap_new(med, t_old, t_new),
                "neighbor_handles": neighbors,
                "rigid_neighbors": rigid_nb,
                "dim_handles": sorted(set(_feet_on(move))),
                "_thick": sorted(thick_dims & set(thick_ue_by_dim)),
            })
            drop_ue_dims.update(thick_dims & set(thick_ue_by_dim))

        # Lượt 2: nét đôi mà một phía vẽ liền (polyline dài) còn phía kia gồm nhiều đoạn rời (cung + thẳng + cung). Đoạn
        # ngắn nằm cách đều nét dài ~độ dày cũ -> tự dời ra thêm cho đủ độ dày mới (mode "self").
        moved_here = {o["handle"] for o in ops}
        for i in range(len(curves)):
            hi_, ei, bi, pi, li = curves[i]
            if hi_ in used:
                continue
            best_p = None
            for j in range(len(curves)):
                if j == i:
                    continue
                hj, ej, bj, pj, lj = curves[j]
                if hj in moved_here or lj < li * 1.3:
                    continue
                if bi[0] - hi_d > bj[2] or bj[0] - hi_d > bi[2] or bi[1] - hi_d > bj[3] or bj[1] - hi_d > bi[3]:
                    continue
                n = len(pi)
                core = pi[int(n * 0.12): max(int(n * 0.12) + 1, int(n * 0.88))]
                g = sorted(_dist_to_polyline(p, pj) for p in core[:: max(1, len(core) // 24)])
                if len(g) < 3:
                    continue
                med = g[len(g) // 2]
                spread = g[int(len(g) * 0.9)] - g[int(len(g) * 0.1)]
                if (lo_d <= med <= hi_d and spread <= 0.3 * t_old and (best_p is None or spread < best_p[0])
                        and not _other_wall_gap(med, t_old, ei, ej, ortho)):
                    best_p = (spread, j, med)
            if best_p is None:
                continue
            feet_i = []
            for d in sheet_dims:
                if any(_dist_to_polyline(f, pi) <= 0.15 for f in _dim_feet(d)):
                    feet_i.append(str(d.dxf.handle).upper())
            pj_pts = curves[best_p[1]][3]
            non_thick = [h for h in feet_i
                         if not any(_dist_to_polyline(f, pj_pts) <= 0.15 for f in _dim_feet(doc.entitydb.get(h)))]
            if non_thick:
                continue  # đoạn ngắn mang kích thước bao: dời nó sẽ đổi kích thước bao
            spanning = set(feet_i) - set(non_thick)
            if spanning and not (spanning & set(thick_ue_by_dim)):
                continue  # kích thước độ dày của chi tiết không được yêu cầu
            if ei.dxftype() == "LINE" and (set(feet_i) & set(thick_ue_by_dim)):
                continue  # cạnh thẳng có kích thước độ dày được sửa: lệnh kéo kích thước đã lo
            used.add(hi_)
            ends = [pi[0], pi[-1]]
            neighbors = [h2 for h2, q0, q1 in sheet_ends if h2 != hi_ and
                         any(math.hypot(e[0] - q[0], e[1] - q[1]) <= 0.05 for e in ends for q in (q0, q1))]
            neighbors += _bridge_lines(sheet_ends, pi, pj_pts, t_old, {hi_} | set(neighbors))
            neighbors, rigid_nb = _split_rigid_neighbors(doc, sheet_ends, neighbors, pi, pj_pts, t_old, {hi_})
            thick_here = sorted(set(feet_i) & set(thick_ue_by_dim))
            ops.append({
                "handle": hi_,
                "ref_handle": curves[best_p[1]][0],
                "distance": _skin_gap_new(best_p[2], t_old, t_new),
                "mode": "self",
                "neighbor_handles": neighbors,
                "rigid_neighbors": rigid_nb,
                "dim_handles": sorted(set(feet_i)),
                "_thick": thick_here,
            })
            drop_ue_dims.update(thick_here)

    ops = _drop_repeating_pattern_skins(ops, all_skin, t_old)
    # Lượt 3: CÙNG CHI TIẾT vẽ lại ở tờ khác không ghi số độ dày (bản vẽ lắp/hàn), kể cả nằm TRONG BLOCK -> nhận ra bằng
    # hình dạng: cặp nét có chiều dài trùng cặp vừa đổi và cách nhau đúng độ dày cũ.
    try:
        ops += _same_part_skin_copies(doc, msp, ops, sheets, set(affected), all_skin, t_old, t_new, _is_sheet_cancelled)
    except Exception as exc:  # pragma: no cover - không để lượt phụ làm hỏng kế hoạch chính
        logger.warning("Same-part skin copy scan skipped: %s", exc)

    # Nét đã thuộc lệnh kéo kích thước KHÁC (không bị thay bằng nét đôi) thì không động lần hai
    kept_scope: Set[str] = {
        str(h).upper()
        for ue in ues if str(ue.get("target_dim_handle") or "").upper() not in drop_ue_dims
        for h in (ue.get("scope_entity_handles") or [])
    }
    ops = [o for o in ops if o["_thick"] or o["handle"] not in kept_scope]
    for o in ops:
        o.pop("_thick", None)
    if not ops:
        return
    # Nét nắp không được là nét đôi đang dời ở lệnh khác
    moved_set = {o["handle"] for o in ops}
    # Cạnh "chi tiết khác" chỉ tịnh tiến nguyên nét khi đầu kia KHÔNG dính vào nét đôi nào (dời/giữ/nắp) — ví dụ cạnh đứng
    # của ống trong hình trục đo nối hai mặt nét đôi: tịnh tiến sẽ tách nó khỏi nét đôi ở đầu kia -> vẫn kéo đầu mút như cũ.
    skin_curve_pts: List[List[Tuple[float, float]]] = []
    for h_s in {o["handle"] for o in ops} | {o["ref_handle"] for o in ops} | {h for o in ops for h in o["neighbor_handles"]}:
        e_s = doc.entitydb.get(h_s)
        if e_s is None:
            continue
        try:
            pts_s = _curve_samples(e_s, max_seg)
        except Exception:
            pts_s = []
        if pts_s:
            skin_curve_pts.append(pts_s)
    ends_idx = {h: (q0, q1) for h, q0, q1 in all_ends}
    for o in ops:
        o["neighbor_handles"] = [h for h in o["neighbor_handles"] if h not in moved_set]
        rg = []
        for r in (o.get("rigid_neighbors") or []):
            if r["handle"] in moved_set:
                continue
            qq = ends_idx.get(r["handle"])
            mv_ends = ends_idx.get(o["handle"]) or ()
            tied = False
            for q in (qq or ()):
                if any(math.hypot(q[0] - p[0], q[1] - p[1]) <= 0.05 for p in mv_ends):
                    continue  # đầu dính vào nét đang dời (đầu được kéo theo)
                if any(_dist_to_polyline(q, pts_s) <= 0.05 for pts_s in skin_curve_pts):
                    tied = True
                    break
            if tied:
                o["neighbor_handles"].append(r["handle"])
                continue
            r["attached"] = [h for h in r.get("attached") or [] if h not in moved_set]
            rg.append(r)
        o["rigid_neighbors"] = rg
    edit_batch["skin_offsets"] = ops
    skin_sids: Set[str] = set()
    for o in ops:
        e_o = doc.entitydb.get(o["handle"])
        if e_o is None or e_o.dxf.owner != msp.layout_key:
            continue
        try:
            bb_o = _dxf_entity_bbox(e_o, doc=doc)
        except Exception:
            bb_o = None
        sh_o = _sheet_of((bb_o[0] + bb_o[2]) / 2.0, (bb_o[1] + bb_o[3]) / 2.0) if bb_o else None
        if sh_o:
            skin_sids.add(str(sh_o.get("id")))
    # Cho bước "kích thước lắp khít" (chi tiết khác lọt trong lòng tấm vừa dày lên); bước đó lấy ra rồi xoá khoá này
    edit_batch["_thickness_change"] = {"old": float(t_old), "new": float(t_new), "sheets": sorted(skin_sids)}
    if drop_ue_dims:
        edit_batch["universal_dimension_edits"] = [
            u for u in ues if str(u.get("target_dim_handle") or "").upper() not in drop_ue_dims
        ]
        soft = list(edit_batch.get("soft_dimension_verifications") or [])
        hard = []
        for v in edit_batch.get("dimension_verifications") or []:
            (soft if str(v.get("handle") or "").upper() in drop_ue_dims else hard).append(v)
        edit_batch["dimension_verifications"] = hard
        edit_batch["soft_dimension_verifications"] = soft
    logger.info("Sheet thickness %s -> %s: %d skin offsets on %d sheets", t_old, t_new, len(ops), len(affected))


def _plan_iso_closed_body_stretch(
    sheet_ents: List[Tuple[str, Any, Tuple[float, float, float, float]]],
    valid_legs: List[Any],
    dy_iso: float,
    in_callout: Any,
) -> List[Dict[str, Any]]:
    """Hình trục đo của một THÂN KÍN: đầu dưới (hoặc trên) các cạnh đứng nối với nét đáy chạy ngang qua nhiều cạnh.

    Trả về các lệnh co giãn: mỗi cụm nét liền nhau chứa cạnh đứng -> một đường cắt ngang giữa chiều cao cạnh đứng, mọi nét
    của cụm nằm phía bên kia đường cắt dời theo (nét cắt ngang đường cắt thì kéo giãn). Trả về [] nếu không phải thân kín.
    """
    import math

    curve_types = {"LINE", "ARC", "ELLIPSE", "SPLINE", "LWPOLYLINE", "POLYLINE"}
    leg_handles = {x[0] for g, *_ in valid_legs for x in g}
    by_handle = {eh: (ent, bb) for eh, ent, bb in sheet_ents}

    def _ends(ent: Any) -> List[Tuple[float, float]]:
        try:
            tp = ent.dxftype()
            if tp == "LINE":
                return [(float(ent.dxf.start.x), float(ent.dxf.start.y)), (float(ent.dxf.end.x), float(ent.dxf.end.y))]
            if tp == "ARC":
                return [(float(p.x), float(p.y)) for p in (ent.start_point, ent.end_point)]
            if tp == "ELLIPSE":
                return [(float(p.x), float(p.y)) for p in (ent.start_point, ent.end_point)]
            if tp == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1])) for p in ent.get_points("xy")]
                return [pts[0], pts[-1]] if pts else []
            if tp == "SPLINE":
                pts = list(ent.fit_points) or list(ent.control_points)
                return [(float(pts[0][0]), float(pts[0][1])), (float(pts[-1][0]), float(pts[-1][1]))] if pts else []
        except Exception:
            return []
        return []

    # Thân kín: ít nhất 2 nhóm cạnh đứng có đầu mút phía co giãn chạm một nét rộng hơn hẳn nhóm (nét đáy/nắp nối các cạnh)
    closed_groups = 0
    for g, gx0, gx1, gy0, gy1, ymid, is_down in valid_legs:
        foot_y = gy0 if is_down else gy1
        feet = [(x[1], foot_y) for x in g]
        hit = False
        for eh, ent, bb in sheet_ents:
            if eh in leg_handles or ent.dxftype() not in curve_types:
                continue
            if (bb[2] - bb[0]) <= (gx1 - gx0) + 32.0:
                continue
            for ex, ey in _ends(ent):
                if any(math.hypot(ex - fx, ey - fy) <= 2.0 for fx, fy in feet):
                    hit = True
                    break
            if hit:
                break
        if hit:
            closed_groups += 1
    if closed_groups < 2:
        return []

    # Cụm nét liền nhau (hộp bao chạm nhau) chứa các cạnh đứng
    curves = [(eh, ent, bb) for eh, ent, bb in sheet_ents if ent.dxftype() in curve_types and not in_callout(bb)]
    n = len(curves)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    pad = 1.5
    order = sorted(range(n), key=lambda i: curves[i][2][0])
    for a_i, i in enumerate(order):
        bi = curves[i][2]
        for j in order[a_i + 1:]:
            bj = curves[j][2]
            if bj[0] > bi[2] + pad:
                break
            if not (bi[3] + pad < bj[1] or bj[3] + pad < bi[1]):
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[ri] = rj

    ops: List[Dict[str, Any]] = []
    done_roots: set = set()
    for g, gx0, gx1, gy0, gy1, ymid, is_down in valid_legs:
        idx = next((k for k in range(n) if curves[k][0] == g[0][0]), None)
        if idx is None:
            continue
        root = find(idx)
        if root in done_roots:
            continue
        done_roots.add(root)
        members = [k for k in range(n) if find(k) == root]
        handles = [curves[k][0] for k in members]
        cbx0 = min(curves[k][2][0] for k in members); cbx1 = max(curves[k][2][2] for k in members)
        cby0 = min(curves[k][2][1] for k in members); cby1 = max(curves[k][2][3] for k in members)
        # Lỗ/chi tiết nhỏ (tròn, block) nằm hẳn trong cụm cũng đi theo
        for eh, ent, bb in sheet_ents:
            if ent.dxftype() in ("CIRCLE", "INSERT") and eh not in handles and not in_callout(bb):
                if bb[0] >= cbx0 and bb[2] <= cbx1 and bb[1] >= cby0 and bb[3] <= cby1:
                    handles.append(eh)
        # Đường cắt: giữa chiều cao chung của các cạnh đứng trong cụm
        legs_here = [lg for lg in valid_legs if any(find(k) == root for k in range(n) if curves[k][0] == lg[0][0][0])]
        cut_y = sum(lg[5] for lg in legs_here) / max(1, len(legs_here))
        # Cắt ngang trên hình trục đo chỉ đúng khi KHÔNG cắt qua nét xiên nào (nét xiên bị dời 1 đầu sẽ sai góc 30°).
        # Chọn đường cắt trong khoảng chung của các cạnh đứng, ở khe trống rộng nhất giữa các nét không đứng.
        lo = max(lg[3] for lg in legs_here) + 1.0
        hi = min(lg[4] for lg in legs_here) - 1.0
        if hi > lo:
            spans = []
            for k in members:
                eh_k, ent_k, bb_k = curves[k]
                if eh_k in leg_handles:
                    continue
                if (bb_k[3] - bb_k[1]) > 0.5 and (bb_k[2] - bb_k[0]) > 0.18 * (bb_k[3] - bb_k[1]):
                    spans.append((bb_k[1], bb_k[3]))
            bounds = sorted({lo, hi} | {y for s in spans for y in s if lo < y < hi})
            best = None
            for y0, y1 in zip(bounds, bounds[1:]):
                ym = (y0 + y1) * 0.5
                crossing = sum(1 for s0, s1 in spans if s0 < ym < s1)
                key = (crossing, -(y1 - y0))
                if best is None or key < best[0]:
                    best = (key, ym)
            if best is not None:
                cut_y = best[1]
        down = sum(1 for lg in legs_here if lg[6]) * 2 >= len(legs_here)
        ops.append(
            {
                "target_handles": handles,
                "cut_origin": [round((cbx0 + cbx1) * 0.5, 3), round(cut_y, 3)],
                "axis_vector": [0.0, -1.0 if down else 1.0],
                "displacement": [0.0, round(float(-dy_iso if down else dy_iso), 4)],
                "dim_handle": None,
            }
        )
    return ops


_ISO_LEG_WORDS = re.compile(r"\b(cao|chan|tru|dung|height|leg)\b")
_ISO_FLAT_WORDS = re.compile(r"\b(rong|duong kinh|ban kinh|phi|tam lo|do day|tam de|width|diameter|radius)\b")


def _iso_leg_intent(request_text: str) -> Optional[bool]:
    """Yêu cầu nói về chiều cao / chân đứng (True), về kích thước nằm ngang hay lỗ (False), hoặc không rõ (None)."""
    t = _norm_vn(request_text or "")
    if _ISO_LEG_WORDS.search(t):
        return True
    return False if _ISO_FLAT_WORDS.search(t) else None


def _iso_column_height(lines: List[Tuple[float, float, float, float]], x0: float, x1: float, lo: float, hi: float) -> float:
    """Chiều cao cả cột chân trong hình 3D: nối tiếp các đoạn đứng cách nhau một vòng đai / tấm chặn. lines: (x thấp, x cao, y thấp,
    y cao). Đoạn sau phải bắt đầu gần chỗ đoạn trước kết thúc, để chân trước và chân sau chồng hình không bị cộng dồn."""
    segs = [(a, b) for sx0, sx1, a, b in lines if x0 - 14.0 <= sx0 and sx1 <= x1 + 14.0]
    grown = True
    while grown:
        grown = False
        for a, b in segs:
            if abs(a - hi) <= 20.0 and b > hi + 1e-6:
                hi, grown = b, True
            if abs(b - lo) <= 20.0 and a < lo - 1e-6:
                lo, grown = a, True
    return hi - lo


def _plan_isometric_stretches_across_sheets(
    doc: Any,
    msp: Any,
    sheet_records: List[Dict[str, Any]],
    all_rules: List[Dict[str, Any]],
    edit_batch: Dict[str, Any],
    extra_dim_to_sheet: Dict[str, Dict[str, Any]],
    extra_txt_to_sheet: Dict[str, Dict[str, Any]],
    request_text: str = "",
) -> List[Dict[str, Any]]:
    """Tự động phát hiện và co giãn các hình chiếu 3D Isometric (chân đứng Z->Y hoặc chi tiết xiên ~30°) đồng bộ với hình 2D."""
    import math

    def _nums_in_text(s: str) -> List[float]:
        cleaned_s = re.sub(r"\b\d+\.\d+\.\d+(?:\.\d+)?\b", " ", s or "")
        out_n: List[float] = []
        for m in re.findall(r"\d+(?:\.\d+)?", cleaned_s):
            try:
                out_n.append(float(m))
            except Exception:
                pass
        return out_n

    active_sheet_ids = {
        str(sh.get("id") or "")
        for sh in list(extra_dim_to_sheet.values()) + list(extra_txt_to_sheet.values())
        if sh and sh.get("id")
    }
    if not active_sheet_ids:
        return []

    ortho_moved_handles = {
        str(h).upper()
        for ue in (edit_batch.get("universal_dimension_edits") or [])
        for h in (ue.get("scope_entity_handles") or [])
    }

    txt_updates_by_sheet: Dict[str, List[Dict[str, Any]]] = {}
    for tu in (edit_batch.get("text_updates") or []):
        # Match text update handle to its sheet via rec["texts"] or extra_txt_to_sheet
        th = str(tu.get("handle") or "").upper()
        sh_info = extra_txt_to_sheet.get(th)
        if sh_info and sh_info.get("id"):
            txt_updates_by_sheet.setdefault(str(sh_info["id"]), []).append(tu)

    blk_cache: Dict[str, Tuple[float, float, float, float]] = {}
    ops: List[Dict[str, Any]] = []
    # Đường kính vành đổi (988 -> 800) chỉ làm hình 3D nhỏ lại theo phương ngang: không được kéo ngắn chân đứng 141 mm
    ring_dims = {str(ue.get("target_dim_handle") or "").upper() for ue in (edit_batch.get("universal_dimension_edits") or []) if ue.get("concentric_center")}
    ring_olds = [float(d["measurement"]) for r_ in sheet_records for d in (r_.get("dims") or []) if str(d.get("handle") or "").upper() in ring_dims]
    # Thanh giằng, la, vòng ngoài đổi CÙNG lượng với vành (983 -> 795 theo 988 -> 800) hoặc nửa lượng đó cũng chỉ là phương ngang
    leg_intent = _iso_leg_intent(request_text)
    ring_new = {str(ue.get("target_dim_handle") or "").upper(): float(ue.get("new_measurement") or 0.0)
                for ue in (edit_batch.get("universal_dimension_edits") or []) if ue.get("concentric_center")}
    ring_deltas = {round(ring_new[h] - float(d["measurement"]), 3) for r_ in sheet_records for d in (r_.get("dims") or [])
                   for h in [str(d.get("handle") or "").upper()] if h in ring_new}

    def _ring_driven(dv: float) -> bool:
        return leg_intent is not True and any(abs(dv - k * rd_) <= 0.15 for rd_ in ring_deltas for k in (1.0, 0.5))

    for rec in sheet_records:
        sh = rec["sheet"]
        sid = str(sh.get("id") or "")
        if sid not in active_sheet_ids:
            continue
        # Bỏ qua tờ bản vẽ chi tiết đồng tâm nhiều vòng lớn (>= 2 đường tròn/cung lớn đồng tâm)
        big_curves = [(cx, cy, cr) for cx, cy, cr, _ in (rec.get("curves") or []) if cr >= 120.0]
        is_concentric_sheet = len(big_curves) >= 2 and any(
            abs(big_curves[i][0] - big_curves[j][0]) <= 12.0 and abs(big_curves[i][1] - big_curves[j][1]) <= 12.0
            for i in range(len(big_curves))
            for j in range(i + 1, len(big_curves))
        )
        if is_concentric_sheet:
            continue

        b = rec["bbox"]
        sw = max(100.0, b[2] - b[0])
        sh_h = max(100.0, b[3] - b[1])
        title_top_y = _sheet_title_cutoff_y(rec, msp)
        top_y_lim = b[3] - min(18.0, sh_h * 0.05)

        # Xác định cặp biến đổi (old, delta) thực sự gắn với tờ bản vẽ này
        sheet_rules: List[Tuple[float, float]] = []
        # 1) Từ 2D dim đã sửa trên tờ này
        sheet_dim_handles = {d["handle"] for d in (rec.get("dims") or [])}
        ring_sheet = bool(ring_dims & {str(h).upper() for h in sheet_dim_handles})
        for ue in (edit_batch.get("universal_dimension_edits") or []):
            dh = str(ue.get("target_dim_handle") or "").upper()
            if dh in sheet_dim_handles:
                d_obj = next((d for d in rec["dims"] if d["handle"] == dh), None)
                if d_obj and ring_sheet and (dh in ring_dims or d_obj.get("orientation") != "Vertical"):
                    continue
                if d_obj:
                    dv = float(ue.get("new_measurement") or 0.0) - float(d_obj["measurement"])
                    if abs(dv) >= 0.5 and not (_ring_driven(dv) and d_obj.get("orientation") != "Vertical"):
                        sheet_rules.append((float(d_obj["measurement"]), dv))
        # 2) Từ text_updates trên tờ này (so với all_rules)
        for tu in txt_updates_by_sheet.get(sid, []):
            old_t = str(tu.get("old_text") or "")
            new_t = str(tu.get("new_text") or "")
            old_nums = set(_nums_in_text(old_t))
            new_nums = set(_nums_in_text(new_t))
            for r in all_rules:
                ro, rn, rd = float(r["old"]), float(r["new"]), float(r["delta"])
                if abs(rd) < 0.5 or _ring_driven(rd) or any(abs(ro - rv) <= 1.0 for rv in ring_olds):
                    continue
                if any(abs(x - ro) < 0.4 for x in old_nums) and any(abs(x - rn) < 0.4 for x in new_nums):
                    sheet_rules.append((ro, rd))

        if not sheet_rules:
            continue
        # Chọn rule lớn nhất đại diện cho chi tiết/chiều cao chính trên tờ (tránh lấy nhầm rule phụ)
        sheet_rules.sort(key=lambda x: -x[0])
        main_old, main_delta = sheet_rules[0]
        if main_old < 60.0 or abs(main_delta) < 0.5:
            continue

        # Bỏ qua vùng trong vòng tròn phóng đại detail (vd vòng zoom mối hàn trên 228F17)
        callout_circles: List[Tuple[float, float, float]] = []
        sheet_ents: List[Tuple[str, Any, Tuple[float, float, float, float]]] = []
        for ent in msp:
            tp = ent.dxftype()
            if tp in ("DIMENSION", "TEXT", "MTEXT", "ACAD_TABLE", "HATCH", "SOLID"):
                continue
            eh = str(ent.dxf.handle).upper()
            if eh in ortho_moved_handles:
                continue
            bb = _dxf_entity_bbox(ent, doc=doc, _blk_local_cache=blk_cache)
            if not bb:
                continue
            cx, cy = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
            if not (b[0] + 25.0 <= cx <= b[2] - 25.0 and title_top_y <= cy <= top_y_lim):
                continue
            # Loại bỏ các nét bảng lịch sử sửa đổi / khung lưới ở góc trên phải
            if cx >= b[2] - sw * 0.45 and cy >= b[3] - min(120.0, sh_h * 0.14):
                lay_u = str(getattr(ent.dxf, "layer", "") or "").upper()
                if lay_u == "MAIN":
                    continue
                if tp == "LINE":
                    p1_r, p2_r = ent.dxf.start, ent.dxf.end
                    adx_r = abs(float(p2_r.x) - float(p1_r.x))
                    ady_r = abs(float(p2_r.y) - float(p1_r.y))
                    if max(adx_r, ady_r) >= 5.0 and min(adx_r, ady_r) < 0.8:
                        continue
            if _is_enclosure_subframe(ent, bb, sw, sh_h):
                continue
            if tp == "CIRCLE":
                rad = float(getattr(ent.dxf, "radius", 0.0) or 0.0)
                if rad >= 80.0:
                    callout_circles.append((cx, cy, rad))
                    continue
            sheet_ents.append((eh, ent, bb))

        def _in_callout(bb: Tuple[float, float, float, float]) -> bool:
            mx, my = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
            return any(math.hypot(mx - ccx, my - ccy) <= ccr + 10.0 for ccx, ccy, ccr in callout_circles)

        # ---- Pattern B: Co giãn cụm chân đứng trên hình 3D Isometric (Z -> Y thuần dọc) ----
        v_cands: List[Tuple[str, float, float, float, float, float]] = []
        rails: List[Tuple[float, float, float, float]] = []
        for eh, ent, bb in sheet_ents:
            if ent.dxftype() != "LINE" or _in_callout(bb):
                continue
            p1, p2 = ent.dxf.start, ent.dxf.end
            ldx, ldy = abs(float(p2.x) - float(p1.x)), abs(float(p2.y) - float(p1.y))
            L_line = math.hypot(ldx, ldy)
            if 135.0 <= ldy <= max(235.0, main_old * 1.05) and ldx <= 0.18 * ldy:
                v_cands.append((eh, min(float(p1.x), float(p2.x)), max(float(p1.x), float(p2.x)), min(float(p1.y), float(p2.y)), max(float(p1.y), float(p2.y)), L_line))
            elif ldx > 40.0 and ldy > 15.0 and 0.30 <= (ldy / ldx) <= 0.85:
                rails.append((float(p1.x), float(p1.y), float(p2.x), float(p2.y)))

        if v_cands and len(rails) >= 2:
            v_cands.sort(key=lambda t: t[1])
            leg_groups: List[List[Tuple[str, float, float, float, float, float]]] = []
            for vc in v_cands:
                placed = False
                for g in leg_groups:
                    gx0 = min(x[1] for x in g); gx1 = max(x[2] for x in g)
                    gy0 = min(x[3] for x in g); gy1 = max(x[4] for x in g)
                    if not (vc[2] + 22.0 < gx0 or vc[1] > gx1 + 22.0) and not (vc[4] + 20.0 < gy0 or vc[3] > gy1 + 20.0):
                        g.append(vc)
                        placed = True
                        break
                if not placed:
                    leg_groups.append([vc])

            valid_legs = []
            for g in leg_groups:
                gx0 = min(x[1] for x in g); gx1 = max(x[2] for x in g)
                gy0 = min(x[3] for x in g); gy1 = max(x[4] for x in g)
                ymid = (gy0 + gy1) * 0.5
                top_r = sum(1 for rx1, ry1, rx2, ry2 in rails if (gx0 - 15.0 <= rx1 <= gx1 + 15.0 and ymid <= ry1 <= gy1 + 15.0) or (gx0 - 15.0 <= rx2 <= gx1 + 15.0 and ymid <= ry2 <= gy1 + 15.0))
                bot_r = sum(1 for rx1, ry1, rx2, ry2 in rails if (gx0 - 15.0 <= rx1 <= gx1 + 15.0 and gy0 - 15.0 <= ry1 <= ymid) or (gx0 - 15.0 <= rx2 <= gx1 + 15.0 and gy0 - 15.0 <= ry2 <= ymid))
                if top_r == 0 and bot_r == 0:
                    continue
                valid_legs.append((g, gx0, gx1, gy0, gy1, ymid, top_r > bot_r))

            if len(valid_legs) >= 2 and leg_intent is not True:
                # Số bị đổi phải là chiều dài của chính chân đứng (hình 3D co ~0.82 hoặc giữ đủ 1.0). Bề rộng, đường kính, chiều
                # dài thanh nằm ngang thì chân giữ nguyên: kéo chân sẽ tách nó khỏi thanh giằng và mặt bàn.
                uprights = []
                for _, ent, bb in sheet_ents:
                    if ent.dxftype() == "LINE" and bb[3] - bb[1] >= 8.0 and bb[2] - bb[0] <= 0.18 * (bb[3] - bb[1]):
                        uprights.append((bb[0], bb[2], bb[1], bb[3]))
                cols = sorted(_iso_column_height(uprights, v[1], v[2], v[3], v[4]) for v in valid_legs)
                ratio = cols[len(cols) // 2] / max(1.0, main_old)
                if leg_intent is False or not (0.68 <= ratio <= 0.92 or 0.94 <= ratio <= 1.08):
                    continue

            if len(valid_legs) >= 2:
                all_leg_lens = [x[5] for g, *_ in valid_legs for x in g if x[5] >= 150.0]
                med_len = sorted(all_leg_lens)[len(all_leg_lens) // 2] if all_leg_lens else main_old * 0.8165
                iso_scale = max(0.75, min(0.90, med_len / max(1.0, main_old)))
                # Hình vẽ theo trục đo kiểu AutoCAD (isodraft) giữ NGUYÊN chiều dài thật của cạnh đứng: cạnh dài nhất ~ đúng
                # số kích thước bị sửa (vd 727.6 cho cao 724) -> phải co đủ delta (24), không nhân hệ số chiếu 0.82..0.9.
                max_leg = max((x[5] for g, *_ in valid_legs for x in g), default=0.0)
                if main_old > 0 and 0.94 <= max_leg / main_old <= 1.08:
                    iso_scale = 1.0
                dy_iso = round(main_delta * iso_scale, 4)

                # Thân hộp KÍN (tủ, thùng...): chân dưới các cạnh đứng nối liền bằng nét đáy (cạnh xiên/cung đáy). Nếu chỉ co
                # cạnh đứng như chân ghế thì nét đáy nằm lại chỗ cũ -> hở nét. Khi đó dời CẢ CỤM hình phía dưới đường cắt.
                body_op = _plan_iso_closed_body_stretch(sheet_ents, valid_legs, dy_iso, _in_callout)
                if body_op:
                    ops.extend(body_op)
                    continue

                for g, gx0, gx1, gy0, gy1, ymid, is_down in valid_legs:
                    leg_handles: List[str] = []
                    for eh, ent, bb in sheet_ents:
                        if _in_callout(bb):
                            continue
                        ew_e, eh_e = bb[2] - bb[0], bb[3] - bb[1]
                        # Không bao giờ đụng vào thanh giằng xiên dài
                        if ew_e > (gx1 - gx0) + 32.0:
                            continue
                        cx_e, cy_e = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
                        if not (gx0 - 12.0 <= cx_e <= gx1 + 12.0):
                            continue
                        if is_down:
                            # Chân + chi tiết tăng chân bung (bolt/insert nhỏ) phía dưới chân
                            if bb[1] >= gy0 - 16.0 and bb[3] <= gy1 + 12.0:
                                leg_handles.append(eh)
                            elif title_top_y <= cy_e < gy0 - 16.0 and cy_e >= gy0 - 155.0 and ew_e <= 48.0 and eh_e <= 125.0:
                                leg_handles.append(eh)
                        else:
                            if bb[1] >= gy0 - 12.0 and bb[3] <= gy1 + 22.0:
                                leg_handles.append(eh)

                    # Kiểm tra xem có Dim override 3D đo chiều cao chân gắn ngay trên chân này (vd 22E878 '250'->'255', bỏ qua Dim 495/500/705 ngang)
                    attached_dim = None
                    old_tok = _fmt_dim_num(main_old)
                    new_tok = _fmt_dim_num(main_old + main_delta)
                    for rec_d in (rec.get("dims") or []):
                        ov = re.sub(r"[^0-9.]", "", str(rec_d.get("text_override") or "").strip())
                        if ov not in (old_tok, new_tok):
                            continue
                        p1d, p2d = rec_d["p1"], rec_d["p2"]
                        if abs(float(p2d[0]) - float(p1d[0])) > 22.0 or abs(float(p2d[1]) - float(p1d[1])) < 120.0:
                            continue
                        if (gx0 - 25.0 <= float(p1d[0]) <= gx1 + 25.0 and gy0 - 25.0 <= float(p1d[1]) <= gy1 + 25.0) or (
                            gx0 - 25.0 <= float(p2d[0]) <= gx1 + 25.0 and gy0 - 25.0 <= float(p2d[1]) <= gy1 + 25.0
                        ):
                            attached_dim = rec_d["handle"]
                            break

                    if leg_handles:
                        ops.append(
                            {
                                "target_handles": leg_handles,
                                "cut_origin": [round(float((gx0 + gx1) * 0.5), 3), round(float(ymid), 3)],
                                "axis_vector": [0.0, -1.0 if is_down else 1.0],
                                "displacement": [0.0, round(float(-dy_iso if is_down else dy_iso), 4)],
                                "dim_handle": attached_dim,
                            }
                        )
                continue

        # ---- Pattern A: Hình chiếu 3D Isometric đơn thể nằm xiên (~30°..38°, không có Dim trực giao gắn lên cụm) ----
        n_s = len(sheet_ents)
        if n_s < 2 or n_s > 2500:
            continue
        parent_s = list(range(n_s))

        def _find_s(idx: int) -> int:
            while parent_s[idx] != idx:
                parent_s[idx] = parent_s[parent_s[idx]]
                idx = parent_s[idx]
            return idx

        pad_s = 6.0
        for i in range(n_s):
            bi = sheet_ents[i][2]
            for j in range(i + 1, n_s):
                bj = sheet_ents[j][2]
                if not (bi[2] + pad_s < bj[0] or bj[2] + pad_s < bi[0] or bi[3] + pad_s < bj[1] or bj[3] + pad_s < bi[1]):
                    ri, rj = _find_s(i), _find_s(j)
                    if ri != rj:
                        parent_s[ri] = rj

        comps: Dict[int, List[Tuple[str, Any, Tuple[float, float, float, float]]]] = {}
        for i, item in enumerate(sheet_ents):
            comps.setdefault(_find_s(i), []).append(item)

        for _, clist in comps.items():
            if len(clist) < 3 or len(clist) > 220:
                continue
            cx0 = min(x[2][0] for x in clist); cy0 = min(x[2][1] for x in clist)
            cx1 = max(x[2][2] for x in clist); cy1 = max(x[2][3] for x in clist)
            # Cụm phải không chứa Dimension thực (nếu có Dim đo thẳng tức là hình chiếu 2D)
            has_real_dim = any(
                not (d.get("text_override") and "<>" not in d["text_override"])
                and (cx0 - 15.0 <= d["p1"][0] <= cx1 + 15.0 and cy0 - 15.0 <= d["p1"][1] <= cy1 + 15.0)
                for d in (rec.get("dims") or [])
            )
            if has_real_dim:
                continue

            slanted_vecs: List[Tuple[float, float, float]] = []
            for eh, ent, bb in clist:
                tp_s = ent.dxftype()
                segs: List[Tuple[float, float, float, float]] = []
                if tp_s == "LINE":
                    p1, p2 = ent.dxf.start, ent.dxf.end
                    segs.append((float(p1.x), float(p1.y), float(p2.x), float(p2.y)))
                elif tp_s == "LWPOLYLINE":
                    pts_l = list(ent.get_points("xy"))
                    for k in range(len(pts_l) - 1):
                        segs.append((float(pts_l[k][0]), float(pts_l[k][1]), float(pts_l[k + 1][0]), float(pts_l[k + 1][1])))
                    if ent.closed and len(pts_l) >= 3:
                        segs.append((float(pts_l[-1][0]), float(pts_l[-1][1]), float(pts_l[0][0]), float(pts_l[0][1])))
                elif tp_s == "POLYLINE":
                    pts_p = [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in ent.vertices]
                    for k in range(len(pts_p) - 1):
                        segs.append((pts_p[k][0], pts_p[k][1], pts_p[k + 1][0], pts_p[k + 1][1]))
                    if ent.is_closed and len(pts_p) >= 3:
                        segs.append((pts_p[-1][0], pts_p[-1][1], pts_p[0][0], pts_p[0][1]))
                for sx1, sy1, sx2, sy2 in segs:
                    ldx, ldy = sx2 - sx1, sy2 - sy1
                    L_ln = math.hypot(ldx, ldy)
                    if 0.68 * main_old <= L_ln <= 0.96 * main_old and abs(ldx) > 15.0 and abs(ldy) > 15.0:
                        if ldx < 0:
                            ldx, ldy = -ldx, -ldy
                        ang = abs(math.degrees(math.atan2(ldy, ldx)))
                        if 15.0 <= ang <= 75.0:
                            slanted_vecs.append((L_ln, ldx / L_ln, ldy / L_ln))

            if len(slanted_vecs) < 2:
                continue
            ux_m = sum(v[1] for v in slanted_vecs) / len(slanted_vecs)
            uy_m = sum(v[2] for v in slanted_vecs) / len(slanted_vecs)
            u_norm = math.hypot(ux_m, uy_m)
            if u_norm < 1e-6:
                continue
            ux_m /= u_norm
            uy_m /= u_norm
            # Mọi nét xiên dài phải song song gần với trục (ux_m, uy_m) (±12°)
            if any((v[1] * ux_m + v[2] * uy_m) < 0.96 for v in slanted_vecs):
                continue

            projs = []
            for _, _, bb in clist:
                for px in (bb[0], bb[2]):
                    for py in (bb[1], bb[3]):
                        projs.append(px * ux_m + py * uy_m)
            s_min, s_max = min(projs), max(projs)
            if (s_max - s_min) > 1.30 * main_old:
                continue
            s_mid = (s_min + s_max) * 0.5
            med_L = sorted(v[0] for v in slanted_vecs)[len(slanted_vecs) // 2]
            iso_sc = max(0.75, min(0.90, med_L / max(1.0, main_old)))
            delta_iso = main_delta * iso_sc
            ops.append(
                {
                    "target_handles": [x[0] for x in clist],
                    "cut_origin": [round(float(s_mid * ux_m), 3), round(float(s_mid * uy_m), 3)],
                    "axis_vector": [round(float(ux_m), 6), round(float(uy_m), 6)],
                    "displacement": [round(float(delta_iso * ux_m), 4), round(float(delta_iso * uy_m), 4)],
                    "dim_handle": None,
                }
            )

    return ops


def _plan_block_and_nesting_edits(
    doc: Any,
    msp: Any,
    sheet_records: List[Dict[str, Any]],
    all_rules: List[Dict[str, Any]],
    edit_batch: Dict[str, Any],
    extra_dim_to_sheet: Dict[str, Dict[str, Any]],
    extra_txt_to_sheet: Dict[str, Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Tuple[Dict[str, Any], Dict[str, Any]]], Dict[str, Dict[str, Any]]]:
    """Tự động đồng bộ Block 3D Isometric (vd ETRT) & các tờ nesting cắt laser dạng lưới lồng khối (*U...)."""
    import math
    from backend.services.vn_cad_encoding import decode_cad_text, encode_cad_text_for_entity

    block_deformations: List[Dict[str, Any]] = []
    nesting_grids: List[Dict[str, Any]] = []
    nest_txt_updates: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    extra_blk_to_sheet: Dict[str, Dict[str, Any]] = {}

    edited_block_names: set = set()
    blk_cache: Dict[str, Tuple[float, float, float, float]] = {}

    def _local_ent_pts(e: Any) -> List[Tuple[float, float]]:
        tp = e.dxftype()
        if tp == "LINE":
            return [(float(e.dxf.start.x), float(e.dxf.start.y)), (float(e.dxf.end.x), float(e.dxf.end.y))]
        if tp == "LWPOLYLINE":
            return [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
        if tp == "POLYLINE":
            return [(float(v.dxf.location.x), float(v.dxf.location.y)) for v in e.vertices]
        if tp == "SPLINE":
            pts_f = [(float(p[0]), float(p[1])) for p in getattr(e, "fit_points", []) or ()]
            return pts_f or [(float(p[0]), float(p[1])) for p in getattr(e, "control_points", []) or ()]
        if tp == "CIRCLE":
            c = e.dxf.center
            r = float(e.dxf.radius)
            return [(float(c.x - r), float(c.y)), (float(c.x + r), float(c.y)), (float(c.x), float(c.y - r)), (float(c.x), float(c.y + r))]
        if tp == "ARC":
            c = e.dxf.center
            r = float(e.dxf.radius)
            sa = math.radians(float(e.dxf.start_angle))
            ea = math.radians(float(e.dxf.end_angle))
            return [(float(c.x + r * math.cos(sa)), float(c.y + r * math.sin(sa))), (float(c.x + r * math.cos(ea)), float(c.y + r * math.sin(ea)))]
        return []

    def _local_block_bbox(bname: str) -> Optional[Tuple[float, float, float, float]]:
        if bname not in doc.blocks:
            return None
        xs, ys = [], []
        for e in doc.blocks[bname]:
            if e.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "HATCH", "SOLID"):
                continue
            for px, py in _local_ent_pts(e):
                xs.append(px)
                ys.append(py)
        return (min(xs), min(ys), max(xs), max(ys)) if xs else None

    def _sheet_rules_for_rec(rec: Dict[str, Any]) -> List[Tuple[float, float]]:
        rules_out: List[Tuple[float, float]] = []
        s_dims = rec.get("dims") or []
        sh_name = str((rec.get("sheet") or {}).get("name") or "")
        sh_id = str((rec.get("sheet") or {}).get("id") or "")
        dhandles = {d["handle"] for d in s_dims}
        for ue in (edit_batch.get("universal_dimension_edits") or []):
            dh = str(ue.get("target_dim_handle") or "").upper()
            if dh in dhandles:
                d_obj = next((d for d in s_dims if d["handle"] == dh), None)
                if d_obj:
                    dv = float(ue.get("new_measurement") or 0.0) - float(d_obj["measurement"])
                    if abs(dv) >= 0.4:
                        rules_out.append((float(d_obj["measurement"]), dv))
        # Also infer from text updates on this sheet or part-code/name specs
        for tu in (edit_batch.get("text_updates") or []):
            th = str(tu.get("handle") or "").upper()
            owner = extra_txt_to_sheet.get(th)
            if owner and str(owner.get("id") or "") == sh_id:
                ot = decode_cad_text(str(tu.get("old_text") or "")).replace(",", ".")
                nt = decode_cad_text(str(tu.get("new_text") or "")).replace(",", ".")
                onums = [float(x) for x in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])", re.sub(r"\b\d+\.\d+\.\d+(?:\.\d+)?\b", " ", ot))]
                nnums = [float(x) for x in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])", re.sub(r"\b\d+\.\d+\.\d+(?:\.\d+)?\b", " ", nt))]
                for r in all_rules:
                    ro, rn, rd = float(r["old"]), float(r["new"]), float(r["delta"])
                    if abs(rd) < 0.4 or ro < 60.0:
                        continue
                    if any(abs(v - ro) <= 0.6 for v in onums) and any(abs(v - rn) <= 0.6 for v in nnums):
                        rules_out.append((ro, rd))
        # Match title dimension specs against all_rules when sheet has no 2D dims matching rule (nesting sheets)
        if not rules_out and sh_name:
            tnums = [float(x) for x in re.findall(r"(?<![\d.])\d+(?:\.\d+)?(?![\d.])", re.sub(r"\b\d+\.\d+\.\d+(?:\.\d+)?\b", " ", sh_name.replace(",", ".")))]
            for r in all_rules:
                ro, rd = float(r["old"]), float(r["delta"])
                if ro >= 60.0 and abs(rd) >= 0.4 and any(abs(v - ro) <= 0.8 for v in tnums):
                    rules_out.append((ro, rd))
        return rules_out

    def _pt_to_ent_dist(p: Tuple[float, float], pts: List[Tuple[float, float]]) -> float:
        return min(math.hypot(p[0] - q[0], p[1] - q[1]) for q in pts) if pts else 1e9

    # Pre-index ModelSpace entities once for O(E) scan across any number of sheets
    _blk_inserts_all: List[Tuple[Any, str, float, float]] = []
    _blk_lwpolys_all: List[Tuple[float, float, float, float]] = []
    _blk_texts_all: List[Tuple[Any, float, float]] = []
    for _me in msp:
        _mtp = _me.dxftype()
        if _mtp == "INSERT":
            _ip = getattr(_me.dxf, "insert", None)
            if _ip is not None:
                _blk_inserts_all.append((_me, str(getattr(_me.dxf, "name", "") or ""), float(_ip.x), float(_ip.y)))
        elif _mtp == "LWPOLYLINE":
            try:
                _pts = list(_me.get_points("xy"))
            except Exception:
                _pts = []
            if len(_pts) >= 4:
                _xs = [float(p[0]) for p in _pts]
                _ys = [float(p[1]) for p in _pts]
                _x0, _x1, _y0, _y1 = min(_xs), max(_xs), min(_ys), max(_ys)
                if (_x1 - _x0) >= 500.0 and (_y1 - _y0) >= 500.0:
                    _blk_lwpolys_all.append((_x0, _y0, _x1, _y1))
        elif _mtp in ("TEXT", "MTEXT"):
            _ip_t = getattr(_me.dxf, "insert", None)
            if _ip_t is not None:
                _blk_texts_all.append((_me, float(_ip_t.x), float(_ip_t.y)))

    # ---- A. Co giãn 3D Isometric Block (vd ETRT dùng chung trên 8782/B4B1/BA95/C1B2/17E65) ----
    for rec in sheet_records:
        sh = rec["sheet"]
        sbb = rec["bbox"]
        sh_h = max(100.0, sbb[3] - sbb[1])
        title_top_y = _sheet_title_cutoff_y(rec, msp)
        s_rules = _sheet_rules_for_rec(rec)
        if not s_rules:
            continue

        for ent, bname, ip_x, ip_y in _blk_inserts_all:
            if not bname or bname in edited_block_names or bname not in doc.blocks:
                continue
            if _is_title_block_or_border_insert(doc, ent, bname):
                continue
            if not (sbb[0] - 2500.0 <= ip_x <= sbb[2] + 2500.0 and sbb[1] - 2500.0 <= ip_y <= sbb[3] + 2500.0):
                continue
            bb = _dxf_entity_bbox(ent, doc=doc, _blk_local_cache=blk_cache)
            if not bb or _is_title_block_or_border_insert(doc, ent, bname, bb=bb, sheet_bbox=sbb):
                continue
            cx, cy = (bb[0] + bb[2]) * 0.5, (bb[1] + bb[3]) * 0.5
            if not (sbb[0] + 15 <= cx <= sbb[2] - 15 and title_top_y <= cy <= sbb[3] - 15):
                continue

            blk = doc.blocks[bname]
            blk_ents = [se for se in blk if se.dxftype() not in ("DIMENSION", "TEXT", "MTEXT", "HATCH", "SOLID")]
            if len(blk_ents) < 12:
                continue
            # Kiểm tra xem có phải Isometric assembly block (nhiều nét thẳng ở góc ±30° ±8°) không
            axis_lines: Dict[int, List[float]] = {-30: [], 30: []}
            for se in blk_ents:
                if se.dxftype() != "LINE":
                    continue
                ldx = float(se.dxf.end.x) - float(se.dxf.start.x)
                ldy = float(se.dxf.end.y) - float(se.dxf.start.y)
                L = math.hypot(ldx, ldy)
                if L < 5.0:
                    continue
                if ldx < 0:
                    ldx, ldy = -ldx, -ldy
                ang = math.degrees(math.atan2(ldy, ldx))
                if -38.0 <= ang <= -22.0:
                    axis_lines[-30].append(L)
                elif 22.0 <= ang <= 38.0:
                    axis_lines[30].append(L)
            if not (axis_lines[-30] and axis_lines[30]):
                continue

            # Xác định trục (±30°) khớp đúng tỷ lệ chiếu Isometric (cos 35.264° / S với S ∈ {1,2,4,5,8,10,12,15,20}) với active rule
            best_iso = None
            for theta_deg, lens in axis_lines.items():
                max_l = max(lens)
                for ro, rd in s_rules:
                    if ro < 80.0 or abs(rd) < 0.4:
                        continue
                    ratio = max_l / ro
                    # Tỷ lệ Isometric tiêu chuẩn = sqrt(2/3) = 0.8164966 chia cho tỷ lệ block S
                    raw_s = 0.8164966 / max(1e-6, ratio)
                    if 0.8 <= raw_s <= 25.0:
                        nearest_s = min((1, 2, 4, 5, 8, 10, 12, 15, 20), key=lambda k: abs(k - raw_s))
                        if abs(nearest_s - raw_s) / nearest_s <= 0.03:
                            delta_blk = rd * ratio
                            best_iso = (theta_deg, delta_blk, ratio, ro, rd)
                            break
                if best_iso:
                    break
            if not best_iso:
                continue

            theta_deg, delta_blk, ratio_used, ro_u, rd_u = best_iso
            ux = math.cos(math.radians(theta_deg))
            uy = math.sin(math.radians(theta_deg))

            # Tách nét thanh giằng/cạnh thẳng song song trục u_iso (stretch_handles) khỏi phần còn lại (2 khung trước/sau)
            stretch_h: List[str] = []
            frame_items: List[Tuple[str, Any, List[Tuple[float, float]]]] = []
            for se in blk_ents:
                sh_u = str(se.dxf.handle).upper()
                pts_s = _local_ent_pts(se)
                if not pts_s:
                    continue
                if se.dxftype() == "LINE":
                    ldx = float(se.dxf.end.x) - float(se.dxf.start.x)
                    ldy = float(se.dxf.end.y) - float(se.dxf.start.y)
                    L = math.hypot(ldx, ldy)
                    if L >= 4.0 and abs((ldx * ux + ldy * uy) / L) >= 0.98:
                        stretch_h.append(sh_u)
                        continue
                frame_items.append((sh_u, se, pts_s))

            if len(frame_items) < 4 or not stretch_h:
                continue

            # Gom thành phần liên thông của 2 khung trước / sau
            nf = len(frame_items)
            parent_f = list(range(nf))

            def _find_f(k: int) -> int:
                while parent_f[k] != k:
                    parent_f[k] = parent_f[parent_f[k]]
                    k = parent_f[k]
                return k

            f_boxes = [
                (min(p[0] for p in it[2]), min(p[1] for p in it[2]), max(p[0] for p in it[2]), max(p[1] for p in it[2]))
                for it in frame_items
            ]
            for i in range(nf):
                bi = f_boxes[i]
                for j in range(i + 1, nf):
                    bj = f_boxes[j]
                    if bi[2] + 1.8 < bj[0] or bj[2] + 1.8 < bi[0] or bi[3] + 1.8 < bj[1] or bj[3] + 1.8 < bi[1]:
                        continue
                    pts_i, pts_j = frame_items[i][2], frame_items[j][2]
                    if any(_pt_to_ent_dist(p, pts_j) <= 1.5 for p in pts_i):
                        ri, rj = _find_f(i), _find_f(j)
                        if ri != rj:
                            parent_f[ri] = rj

            comps_f: Dict[int, List[int]] = {}
            for i in range(nf):
                comps_f.setdefault(_find_f(i), []).append(i)

            all_u = [p[0] * ux + p[1] * uy for _, _, pts in frame_items for p in pts]
            u_mid = (min(all_u) + max(all_u)) * 0.5
            neg_h: List[str] = []
            pos_h: List[str] = []
            for idx_list in comps_f.values():
                comp_u = [p[0] * ux + p[1] * uy for idx in idx_list for p in frame_items[idx][2]]
                avg_u = sum(comp_u) / max(1, len(comp_u))
                target_lst = neg_h if avg_u < u_mid else pos_h
                for idx in idx_list:
                    target_lst.append(frame_items[idx][0])

            if neg_h and pos_h:
                block_deformations.append(
                    {
                        "block_name": bname,
                        "neg_handles": neg_h,
                        "pos_handles": pos_h,
                        "stretch_handles": stretch_h,
                        "cut_origin": [round(float(u_mid * ux), 4), round(float(u_mid * uy), 4)],
                        "axis_vector": [round(float(ux), 6), round(float(uy), 6)],
                        "displacement": [round(float(delta_blk * ux), 5), round(float(delta_blk * uy), 5)],
                        "cut_zone_tolerance": 0.1,
                    }
                )
                edited_block_names.add(bname)
                extra_blk_to_sheet[f"_BLK_{bname}"] = sh

    # ---- B. Co giãn bản vẽ cắt laser lồng khối (nesting blocks *U619/*U618, *U621/*U620, *U637/*U636) ----
    for rec in sheet_records:
        sh = rec["sheet"]
        sbb = rec["bbox"]
        sh_h = max(100.0, sbb[3] - sbb[1])
        title_top_y = _sheet_title_cutoff_y(rec, msp)
        s_rules = _sheet_rules_for_rec(rec)
        if not s_rules:
            continue

        # Tìm khung phôi lớn (stock sheet rectangle >= 500x500, như 3000x1500)
        stock_box: Optional[Tuple[float, float, float, float]] = None
        for bx0, by0, bx1, by1 in _blk_lwpolys_all:
            bw, bh = bx1 - bx0, by1 - by0
            cx, cy = (bx0 + bx1) * 0.5, (by0 + by1) * 0.5
            if (
                bw < (sbb[2] - sbb[0]) * 0.92
                and bh < (sbb[3] - sbb[1]) * 0.85
                and sbb[0] + 15 <= cx <= sbb[2] - 15
                and title_top_y <= cy <= sbb[3] - 15
            ):
                stock_box = (bx0, by0, bx1, by1)
                break
        if stock_box is None:
            continue

        # Thu thập các INSERT lưới lồng chi tiết nằm bên trong stock_box
        grid_inserts: List[Dict[str, Any]] = []
        direct_by_bname: Dict[str, List[Any]] = {}
        for ent, bname, ip_x, ip_y in _blk_inserts_all:
            if not bname or bname not in doc.blocks or _is_title_block_or_border_insert(doc, ent, bname):
                continue
            if not (stock_box[0] - 50 <= ip_x <= stock_box[2] + 50 and stock_box[1] - 50 <= ip_y <= stock_box[3] + 50):
                continue
            pblk = doc.blocks[bname]
            children = [ce for ce in pblk if ce.dxftype() == "INSERT"]
            if len(children) < 2:
                if len(children) == 0:
                    direct_by_bname.setdefault(bname, []).append(ent)
                continue
            child_names = {str(ce.dxf.name) for ce in children}
            if len(child_names) != 1:
                continue
            piece_name = next(iter(child_names))
            pbox = _local_block_bbox(piece_name)
            if not pbox:
                continue
            pw_0, ph_0 = pbox[2] - pbox[0], pbox[3] - pbox[1]
            # Khớp chiều dài/rộng của piece_name với active rule
            matched_r = None
            stretch_axis = None  # 'Y' or 'X'
            for ro, rd in s_rules:
                if abs(ph_0 - ro) <= 0.8:
                    matched_r = (ro, rd)
                    stretch_axis = "Y"
                    break
                if abs(pw_0 - ro) <= 0.8:
                    matched_r = (ro, rd)
                    stretch_axis = "X"
                    break
            if not matched_r or not stretch_axis:
                continue
            grid_inserts.append(
                {
                    "parent_ent": ent,
                    "parent_name": bname,
                    "origin": (ip_x, ip_y),
                    "piece_name": piece_name,
                    "piece_box": pbox,
                    "pw0": pw_0,
                    "ph0": ph_0,
                    "rule": matched_r,
                    "stretch_axis": stretch_axis,
                    "children": children,
                }
            )

        if not grid_inserts:
            # Hỗ trợ bản vẽ cắt laser lồng trực tiếp các INSERT trong ModelSpace (không qua wrapper *U, vd 9.1.00911 / 9.1.05966 / 9.1.07588 / 9.3.04175)
            direct_groups: List[Tuple[str, List[Any], Tuple[float, float, float, float], float, float]] = []
            for d_bname, d_ents in direct_by_bname.items():
                if len(d_ents) < 4:
                    continue
                pbox_d = _local_block_bbox(d_bname)
                if not pbox_d:
                    continue
                pw_d, ph_d = pbox_d[2] - pbox_d[0], pbox_d[3] - pbox_d[1]
                # Phôi đổi CẢ dài lẫn rộng (988x25 thành 790x30) thì xét riêng từng phương
                rdx_d = next((rd for ro, rd in s_rules if abs(pw_d - ro) <= 0.8), 0.0)
                rdy_d = next((rd for ro, rd in s_rules if abs(ph_d - ro) <= 0.8), 0.0)
                if rdx_d or rdy_d:
                    direct_groups.append((d_bname, d_ents, pbox_d, rdx_d, rdy_d))
            if not direct_groups:
                continue
            direct_groups.sort(key=lambda x: -len(x[1]))
            d_bname, d_ents, pbox_d, rdx_d, rdy_d = direct_groups[0]
            if d_bname not in edited_block_names:
                cblk_d = doc.blocks[d_bname]
                all_pd_h = [str(se.dxf.handle).upper() for se in cblk_d if se.dxftype() not in ("DIMENSION", "TEXT", "MTEXT", "HATCH", "SOLID")]
                for ax_d, rd_d in ((0, rdx_d), (1, rdy_d)):
                    if not rd_d:
                        continue
                    hcoords_d = [float(se.dxf.center[ax_d]) for se in cblk_d if se.dxftype() == "CIRCLE"]
                    if len(hcoords_d) >= 3 and max(hcoords_d) - min(hcoords_d) > 0.5:
                        cut_cd = (min(hcoords_d) + max(hcoords_d)) * 0.5
                    else:
                        cut_cd = (pbox_d[ax_d] + pbox_d[ax_d + 2]) * 0.5
                    block_deformations.append({
                        "block_name": d_bname,
                        "neg_handles": [],
                        "pos_handles": [],
                        "stretch_handles": list(all_pd_h),
                        "cut_origin": [0.0, round(cut_cd, 4)] if ax_d else [round(cut_cd, 4), 0.0],
                        "axis_vector": [0.0, 1.0] if ax_d else [1.0, 0.0],
                        "displacement": [0.0, round(rd_d, 4)] if ax_d else [round(rd_d, 4), 0.0],
                        "cut_zone_tolerance": 0.5,
                    })
                edited_block_names.add(d_bname)

            pw0_d, ph0_d = pbox_d[2] - pbox_d[0], pbox_d[3] - pbox_d[1]
            pw_new_d = pw0_d + rdx_d
            ph_new_d = ph0_d + rdy_d
            gap_d = 3.0
            avail_wd = max(0.0, (stock_box[2] - stock_box[0]) - 6.0)
            avail_hd = max(0.0, (stock_box[3] - stock_box[1]) - 6.0)
            n_cols_d = max(0, int(math.floor((avail_wd + gap_d + 1e-4) / (pw_new_d + gap_d))))
            n_rows_d = max(0, int(math.floor((avail_hd + gap_d + 1e-4) / (ph_new_d + gap_d))))
            loc_cx = (pbox_d[0] + pbox_d[2]) * 0.5
            loc_cy = (pbox_d[1] + pbox_d[3]) * 0.5
            d_places: List[Dict[str, Any]] = []
            max_pcs_keep = min(len(d_ents), n_cols_d * n_rows_d) if len(d_ents) > 0 else 0
            x0_w = stock_box[0] + 3.0 + pw_new_d * 0.5
            y0_w = stock_box[3] - 3.0 - ph_new_d * 0.5
            for r_i in range(n_rows_d):
                cy_w = y0_w - r_i * (ph_new_d + gap_d)
                for c_i in range(n_cols_d):
                    if len(d_places) >= max_pcs_keep and rdx_d + rdy_d > 0:
                        break
                    cx_w = x0_w + c_i * (pw_new_d + gap_d)
                    d_places.append({"x": round(cx_w - loc_cx, 4), "y": round(cy_w - loc_cy, 4), "rotation_deg": 0.0})
            if d_places:
                nesting_grids.append({
                    "parent_block_name": "",
                    "piece_block_name": d_bname,
                    "direct_insert_handles": [str(e.dxf.handle).upper() for e in d_ents],
                    "placements": d_places,
                })
                extra_blk_to_sheet[f"_BLK_{d_bname}"] = sh
                orig_direct_n = len(d_ents)
                if len(d_places) != orig_direct_n:
                    for t, ipx_t, ipy_t in _blk_texts_all:
                        if not (sbb[0] - 15 <= ipx_t <= sbb[2] + 15 and sbb[1] - 15 <= ipy_t <= sbb[3] + 15):
                            continue
                        raw_c = str(getattr(t, "text", None) or getattr(t.dxf, "text", "") or "")
                        plain_r = (t.plain_text() if hasattr(t, "plain_text") else raw_c).strip()
                        st_t = str(getattr(t.dxf, "style", "") or "")
                        dec_t = decode_cad_text(plain_r, font_file="", style_name=st_t)
                        if re.search(rf"\b{orig_direct_n}(\s*pcs)\b", dec_t, re.I) or re.search(r"cắt\s*được\s*\d+\s*pcs\b", dec_t, re.I):
                            new_dec_t = re.sub(r"\b\d+(\s*pcs)\b", f"{len(d_places)}\\1", dec_t, count=1, flags=re.I)
                            if new_dec_t != dec_t:
                                old_em = encode_cad_text_for_entity(dec_t, original_raw=raw_c, font_file="", style_name=st_t)
                                new_em = encode_cad_text_for_entity(new_dec_t, original_raw=raw_c, font_file="", style_name=st_t)
                                nest_txt_updates.append(({"handle": str(t.dxf.handle).upper(), "old_text": old_em, "new_text": new_em}, sh))
            continue

        # Ưu tiên xử lý grid chính (nhiều chi tiết nhất) trước, sau đó kiểm tra grid phụ (nếu còn chỗ)
        grid_inserts.sort(key=lambda g: -len(g["children"]))
        used_y_bottom = stock_box[3]  # từ trên xuống dưới (stock_box[3] là mép trên)
        orig_used_y_bottom = stock_box[3]  # đáy của lưới phía trên TRONG BẢN VẼ GỐC (để giữ khe hở giữa hai lưới)
        total_pcs_after = 0
        orig_total_pcs = sum(len(g["children"]) for g in grid_inserts)
        sheet_changed = False

        for g in grid_inserts:
            ro, rd = g["rule"]
            piece_name = g["piece_name"]
            pbox = g["piece_box"]
            sax = g["stretch_axis"]
            if piece_name not in edited_block_names:
                cblk = doc.blocks[piece_name]
                # Tính điểm neo cắt cho piece block: nếu có >= 3 lỗ tròn thẳng hàng theo sax -> neo tại trung điểm 2 lỗ ngoài cùng
                hole_coords: List[float] = []
                all_piece_h: List[str] = []
                for se in cblk:
                    if se.dxftype() in ("DIMENSION", "TEXT", "MTEXT", "HATCH", "SOLID"):
                        continue
                    all_piece_h.append(str(se.dxf.handle).upper())
                    if se.dxftype() == "CIRCLE":
                        hole_coords.append(float(se.dxf.center.y) if sax == "Y" else float(se.dxf.center.x))
                if len(hole_coords) >= 3:
                    cut_c = (min(hole_coords) + max(hole_coords)) * 0.5
                else:
                    cut_c = ((pbox[1] + pbox[3]) * 0.5) if sax == "Y" else ((pbox[0] + pbox[2]) * 0.5)
                block_deformations.append(
                    {
                        "block_name": piece_name,
                        "neg_handles": [],
                        "pos_handles": [],
                        "stretch_handles": all_piece_h,
                        "cut_origin": [0.0, round(cut_c, 4)] if sax == "Y" else [round(cut_c, 4), 0.0],
                        "axis_vector": [0.0, 1.0] if sax == "Y" else [1.0, 0.0],
                        "displacement": [0.0, round(rd, 4)] if sax == "Y" else [round(rd, 4), 0.0],
                        "cut_zone_tolerance": 0.5,
                    }
                )
                edited_block_names.add(piece_name)

            # Tính lưới sắp xếp mới không chồng lấn trong stock_box
            ox, oy = g["origin"]
            xs_c = sorted({round(float(c.dxf.insert.x), 4) for c in g["children"]})
            ys_c = sorted({round(float(c.dxf.insert.y), 4) for c in g["children"]}, reverse=True)
            col_pitch_0 = (xs_c[1] - xs_c[0]) if len(xs_c) >= 2 else (g["pw0"] + 0.5)
            row_pitch_0 = (ys_c[0] - ys_c[1]) if len(ys_c) >= 2 else (g["ph0"] + 5.0)
            col_gap = max(0.2, col_pitch_0 - g["pw0"])
            row_gap = max(0.2, row_pitch_0 - g["ph0"])

            pw_new = g["pw0"] + (rd if sax == "X" else 0.0)
            ph_new = g["ph0"] + (rd if sax == "Y" else 0.0)
            top_edge_orig = oy + max(ys_c) + pbox[3]
            # Khe hở gốc giữa lưới này và lưới phía trên (vd 5 mm) phải được giữ, không ép về khe giữa các hàng (0.5 mm)
            gap_above = max(row_gap, orig_used_y_bottom - top_edge_orig)
            top_margin = max(2.0, stock_box[3] - top_edge_orig) if g is grid_inserts[0] else gap_above
            orig_used_y_bottom = min(orig_used_y_bottom, oy + min(ys_c) + pbox[1])
            left_margin = max(2.0, (ox + min(xs_c) + pbox[0]) - stock_box[0])
            bottom_margin = min(top_margin, 5.0)

            new_col_pitch = pw_new + col_gap
            new_row_pitch = ph_new + row_gap
            avail_top_world = (used_y_bottom - gap_above) if g is not grid_inserts[0] else (stock_box[3] - top_margin)
            avail_bot_world = stock_box[1] + bottom_margin
            avail_h = avail_top_world - avail_bot_world

            placements: List[Dict[str, Any]] = []
            if sax == "Y" and g is grid_inserts[0]:
                # Giữ nguyên số cột (bề rộng không đổi), tính số hàng tối đa lọt trong stock_box
                max_rows = max(0, int(math.floor((avail_h + row_gap + 1e-4) / new_row_pitch)))
                n_rows = min(len(ys_c), max_rows)
                row0_y_local = (avail_top_world - (pbox[3] + rd * 0.5)) - oy
                for r_i in range(n_rows):
                    ry = row0_y_local - r_i * new_row_pitch
                    for cx_i in xs_c:
                        placements.append({"x": round(cx_i, 4), "y": round(ry, 4), "rotation_deg": 0.0})
                lowest_world_y = (oy + row0_y_local - (n_rows - 1) * new_row_pitch) + (pbox[1] - rd * 0.5) if n_rows > 0 else avail_top_world
                used_y_bottom = lowest_world_y

                # Nếu giảm số hàng dọc (vd 4 -> 3) còn dư dải đáy lớn -> tự động điền phôi xoay 90° vào khoảng trống còn lại
                rem_h = (used_y_bottom - row_gap) - avail_bot_world
                if n_rows < len(ys_c) and rem_h >= pw_new:
                    rot_col_pitch = ph_new + row_gap
                    rot_row_pitch = pw_new + col_gap
                    avail_w = (stock_box[2] - stock_box[0]) - 2.0 * min(left_margin, 10.0)
                    n_rot_cols = max(0, int(math.floor((avail_w + row_gap + 1e-4) / rot_col_pitch)))
                    n_rot_rows = max(0, int(math.floor((rem_h + col_gap + 1e-4) / rot_row_pitch)))
                    x_start_world = (stock_box[0] + left_margin) + ph_new * 0.5
                    y_start_world = (used_y_bottom - row_gap) - pw_new * 0.5
                    for rr in range(n_rot_rows):
                        ry_w = y_start_world - rr * rot_row_pitch
                        for rc in range(n_rot_cols):
                            rx_w = x_start_world + rc * rot_col_pitch
                            placements.append({"x": round(rx_w - ox, 4), "y": round(ry_w - oy, 4), "rotation_deg": 90.0})
                    if n_rot_rows > 0 and n_rot_cols > 0:
                        used_y_bottom = min(used_y_bottom, y_start_world - (n_rot_rows - 1) * rot_row_pitch - pw_new * 0.5)
            else:
                # Lưới phụ (hoặc ngang): kiểm tra còn lọt trong phần đáy còn lại không; nếu không lọt -> xóa sạch tránh chồng đè
                if avail_h >= ph_new:
                    avail_w = (stock_box[2] - left_margin) - stock_box[0] - left_margin
                    n_cols_f = min(len(xs_c), max(0, int(math.floor((avail_w + col_gap + 1e-4) / new_col_pitch))))
                    n_rows_f = min(len(ys_c), max(0, int(math.floor((avail_h + row_gap + 1e-4) / new_row_pitch))))
                    # Phôi giãn đối xứng quanh mặt cắt: bù nửa lượng giãn để mép trên / mép trái của lưới giữ nguyên chỗ
                    row0_y_local = (avail_top_world - (pbox[3] + (rd * 0.5 if sax == "Y" else 0.0))) - oy
                    col0_x_local = xs_c[0] + (rd * 0.5 if sax == "X" else 0.0)
                    for r_i in range(n_rows_f):
                        ry = row0_y_local - r_i * new_row_pitch
                        for c_i in range(n_cols_f):
                            placements.append({"x": round(col0_x_local + c_i * new_col_pitch, 4), "y": round(ry, 4), "rotation_deg": 0.0})
                    if n_rows_f > 0 and n_cols_f > 0:
                        used_y_bottom = oy + row0_y_local - (n_rows_f - 1) * new_row_pitch + pbox[1] - (rd * 0.5 if sax == "Y" else 0.0)

            nesting_grids.append(
                {
                    "parent_block_name": g["parent_name"],
                    "piece_block_name": piece_name,
                    "placements": _order_placements_like_children(
                        [(float(c.dxf.insert.x), float(c.dxf.insert.y)) for c in g["children"]], placements),
                }
            )
            total_pcs_after += len(placements)
            sheet_changed = True
            extra_blk_to_sheet[f"_BLK_{g['parent_name']}"] = sh

        # Cập nhật text số lượng "1 tấm cắt được X pcs" trên tờ nếu số pcs thay đổi
        if sheet_changed and total_pcs_after != orig_total_pcs:
            for t, ipx_t, ipy_t in _blk_texts_all:
                if not (sbb[0] - 15 <= ipx_t <= sbb[2] + 15 and sbb[1] - 15 <= ipy_t <= sbb[3] + 15):
                    continue
                raw_c = str(getattr(t, "text", None) or getattr(t.dxf, "text", "") or "")
                plain_r = (t.plain_text() if hasattr(t, "plain_text") else raw_c).strip()
                ff_t = ""
                st_t = str(getattr(t.dxf, "style", "") or "")
                dec_t = decode_cad_text(plain_r, font_file=ff_t, style_name=st_t)
                m_pcs = re.search(rf"\b{orig_total_pcs}(\s*pcs)\b", dec_t, re.I)
                if not m_pcs:
                    m_pcs = re.search(r"cắt\s*được\s*(\d+)(\s*pcs)\b", dec_t, re.I)
                if m_pcs:
                    new_dec_t = re.sub(r"\b\d+(\s*pcs)\b", f"{total_pcs_after}\\1", dec_t, count=1, flags=re.I)
                    if new_dec_t != dec_t:
                        old_em = encode_cad_text_for_entity(dec_t, original_raw=raw_c, font_file=ff_t, style_name=st_t)
                        new_em = encode_cad_text_for_entity(new_dec_t, original_raw=raw_c, font_file=ff_t, style_name=st_t)
                        nest_txt_updates.append(({"handle": str(t.dxf.handle).upper(), "old_text": old_em, "new_text": new_em}, sh))

    return block_deformations, nesting_grids, nest_txt_updates, extra_blk_to_sheet


def _synchronize_all_drawing_texts(
    doc: Any,
    msp: Any,
    sheet_records: List[Dict[str, Any]],
    all_rules: List[Dict[str, Any]],
    thick_tr: Optional[Dict[str, Any]],
    existing_text_updates: List[Dict[str, Any]],
    edited_sheet_names: Optional[set] = None,
    is_part_scoped: bool = False,
    all_sheet_list: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Đồng bộ quy cách chữ, bảng kê ACAD_TABLE, ATTRIB & Dim override 3D trên tất cả tờ bản vẽ."""
    from backend.services.dwg_constraint_solver import compute_safe_spec_token_replacements
    from backend.services.vn_cad_encoding import decode_cad_text, encode_cad_text_for_entity

    font_map = _style_font_map(doc)
    dim_style_font_map: Dict[str, str] = {}
    try:
        for dst in doc.dimstyles:
            dname = str(getattr(dst.dxf, "name", "") or "").strip()
            txsty = str(getattr(dst.dxf, "dimtxsty", "") or "").strip()
            if dname:
                dim_style_font_map[dname.lower()] = font_map.get(txsty.lower(), "")
    except Exception:
        pass

    def _ent_style_info(ent: Any, is_dim: bool = False) -> Tuple[str, str]:
        dxf_attrs = getattr(ent, "dxf", None)
        if is_dim:
            ds_name = str(getattr(dxf_attrs, "dimstyle", "") or "")
            return dim_style_font_map.get(ds_name.lower(), ""), ds_name
        st_name = str(getattr(dxf_attrs, "style", "") or "")
        return font_map.get(st_name.lower(), ""), st_name

    # Tìm các dim Text-Override 3D trên hình chiếu tổng quan lệch nhẹ (1..8mm) so với thông số chính/dẫn xuất
    extra_txt_rules = sorted(all_rules, key=lambda r: (-abs(r["old"]), -len(_fmt_dim_num(r["old"]))))
    for r_cur in list(extra_txt_rules):
        ov_f = float(r_cur["old"])
        dv_f = float(r_cur.get("delta") or 0.0)
        if ov_f < 80.0 or abs(dv_f) < 0.5:
            continue
        for alias_old in (round(ov_f, 1), float(round(ov_f))):
            if abs(ov_f - alias_old) <= 0.005:
                continue
            if abs(ov_f - alias_old) <= 0.08 and not any(abs(float(er["old"]) - alias_old) <= 0.005 for er in extra_txt_rules):
                extra_txt_rules.append({
                    "old": alias_old,
                    "new": round(alias_old + dv_f, 1),
                    "delta": dv_f,
                    "role": r_cur.get("role") or "parent_stack",
                })
    span_rules_big = [r for r in all_rules if r["old"] >= 200.0 and abs(r.get("delta", 0.0)) > 0.5]
    for sr in span_rules_big:
        for rec in sheet_records:
            for rec_d in rec.get("dims", []):
                ov_str = decode_cad_text(str(rec_d.get("text_override") or "").strip())
                if not ov_str or "<>" in ov_str:
                    continue
                for num_tok in re.findall(r"\d+(?:\.\d+)?", ov_str):
                    try:
                        nv = float(num_tok)
                    except Exception:
                        continue
                    diff_ov = sr["old"] - nv
                    if 1.0 <= abs(diff_ov) <= 8.0 and not any(abs(r["old"] - nv) < 0.3 for r in extra_txt_rules):
                        extra_txt_rules.append({
                            "old": round(nv, 2),
                            "new": round(nv + sr["delta"], 2),
                            "delta": sr["delta"],
                            "role": "overview_span",
                        })

    # Phân biệt tên các chi tiết ĐÃ sửa / cụm liên đới active vs KHÔNG sửa để bảo vệ dòng BOM chi tiết nhỏ không liên quan
    changed_part_keywords = set()
    active_names_for_kw = set(edited_sheet_names or set()) | {
        str((rec.get("sheet") or {}).get("name") or "") for rec in sheet_records
    }
    for nm in active_names_for_kw:
        base_nm = _norm_vn(re.sub(r"\([^)]*\)", " ", decode_cad_text(nm)))
        if len(base_nm) >= 3:
            changed_part_keywords.add(base_nm)
            # Extract concise noun phrase before numeric tuple (e.g., "khung sat 250x500x710mm" -> "khung sat")
            stem_nm = re.sub(r"\s+\d+(?:\.\d+)?\s*[x×*].*$", "", base_nm).strip()
            if len(stem_nm) >= 4:
                changed_part_keywords.add(stem_nm)
    for rec in sheet_records:
        sbb_k = rec["bbox"]
        title_h_limit = sbb_k[1] + (sbb_k[3] - sbb_k[1]) * 0.25
        for t in rec.get("texts") or []:
            pt_n = _norm_vn(str(t.get("plain") or ""))
            if "steel base" in pt_n:
                changed_part_keywords.add("steel base")
            if float(t.get("y") or 0.0) <= title_h_limit and re.search(r"\d+(?:\.\d+)?\s*[x×*]\s*\d+", pt_n):
                if any(bp in pt_n for bp in ("bang ke", "vat tu", "ma hang", "kt(mm)", "ngay ve")):
                    continue
                clean_title = _norm_vn(re.sub(r"\([^)]*\)", " ", pt_n))
                stem_t = re.sub(r"\s+\d+(?:\.\d+)?\s*[x×*].*$", "", clean_title).strip()
                if len(stem_t) >= 4:
                    changed_part_keywords.add(stem_t)
    unmodified_part_keywords = set()
    for s_obj in all_sheet_list or []:
        sn_base = _norm_vn(re.sub(r"\([^)]*\)", " ", decode_cad_text(str(s_obj.get("name") or ""))))
        if len(sn_base) >= 4 and not any(ck in sn_base or sn_base in ck for ck in changed_part_keywords):
            # Không đưa tờ cụm tổng hợp vào danh sách chặn
            if not any(h in sn_base for h in ("cum ", "khung ", "tong ", "assembly")):
                unmodified_part_keywords.add(sn_base)

    def _replace_spec_tokens(src_text: str) -> str:
        return compute_safe_spec_token_replacements(
            src_text,
            extra_txt_rules,
            changed_part_keywords=changed_part_keywords,
            require_part_scope=is_part_scoped,
            unmodified_part_keywords=unmodified_part_keywords,
        )

    updates: List[Dict[str, Any]] = []
    txt_to_sheet: Dict[str, Dict[str, Any]] = {}
    seen_tu = set()
    table_handles: Set[str] = set()
    table_texts_by_handle: Dict[str, List[str]] = {}

    def _add_tu(handle: str, old_t: str, new_t: str, sh_obj: Optional[Dict[str, Any]]) -> None:
        if not handle or not old_t or old_t == new_t:
            return
        k = (handle.upper(), old_t)
        if k in seen_tu:
            return
        seen_tu.add(k)
        updates.append({"handle": handle, "old_text": old_t, "new_text": new_t})
        if sh_obj:
            txt_to_sheet[handle.upper()] = sh_obj

    # Pre-index TEXT/MTEXT, INSERT, and ACAD_TABLE once across ModelSpace (O(E) instead of O(S*E))
    _sync_texts = [(t, float(t.dxf.insert.x), float(t.dxf.insert.y)) for t in msp.query("TEXT MTEXT") if getattr(t.dxf, "insert", None) is not None]
    _sync_inserts = [(ins_e, float(ins_e.dxf.insert.x), float(ins_e.dxf.insert.y)) for ins_e in msp.query("INSERT") if getattr(ins_e.dxf, "insert", None) is not None]
    _sync_tables = [(tbl, float(tbl.dxf.insert.x), float(tbl.dxf.insert.y)) for tbl in msp.query("ACAD_TABLE") if getattr(tbl.dxf, "insert", None) is not None]

    # 5a. TEXT & MTEXT trong mọi tờ active
    for rec in sheet_records:
        sh = rec["sheet"]
        sbb = rec["bbox"]
        for t, ix_t, iy_t in _sync_texts:
            if not (sbb[0] - 15 <= ix_t <= sbb[2] + 15 and sbb[1] - 15 <= iy_t <= sbb[3] + 15):
                continue
            raw_contents = str(getattr(t, "text", None) or getattr(t.dxf, "text", "") or "")
            plain_raw = (t.plain_text() if hasattr(t, "plain_text") else raw_contents).strip()
            if not plain_raw:
                continue
            ff, st_name = _ent_style_info(t)
            dec_plain = decode_cad_text(plain_raw, font_file=ff, style_name=st_name)
            # Bỏ qua bảng ghi revision cũ (Lần 01/02)
            if re.match(r"^(?:0?[12]|Lần)", dec_plain, re.I) or "thay đổi kích thước" in dec_plain.lower():
                continue
            new_dec = _replace_spec_tokens(dec_plain)
            if new_dec != dec_plain:
                lines_raw = [ln.strip() for ln in re.split(r"[\r\n]+", plain_raw) if ln.strip()]
                for ln_raw in lines_raw:
                    ln_dec = decode_cad_text(ln_raw, font_file=ff, style_name=st_name)
                    nln_dec = _replace_spec_tokens(ln_dec)
                    if nln_dec != ln_dec:
                        old_emit = encode_cad_text_for_entity(ln_dec, original_raw=raw_contents or ln_raw, font_file=ff, style_name=st_name)
                        new_emit = encode_cad_text_for_entity(nln_dec, original_raw=raw_contents or ln_raw, font_file=ff, style_name=st_name)
                        _add_tu(str(t.dxf.handle).upper(), old_emit, new_emit, sh)

        # 5b. INSERT ATTRIB trong khung tên / block tờ bản vẽ
        for ins_ent, ix_i, iy_i in _sync_inserts:
            if not (sbb[0] - 20 <= ix_i <= sbb[2] + 20 and sbb[1] - 20 <= iy_i <= sbb[3] + 20):
                continue
            for att in getattr(ins_ent, "attribs", []) or []:
                val_raw = str(getattr(att.dxf, "text", "") or "").strip()
                if not val_raw:
                    continue
                ff, st_name = _ent_style_info(att)
                val_dec = decode_cad_text(val_raw, font_file=ff, style_name=st_name)
                if "thay đổi" in val_dec.lower():
                    continue
                nval_dec = _replace_spec_tokens(val_dec)
                if nval_dec != val_dec:
                    old_emit = encode_cad_text_for_entity(val_dec, original_raw=val_raw, font_file=ff, style_name=st_name)
                    new_emit = encode_cad_text_for_entity(nval_dec, original_raw=val_raw, font_file=ff, style_name=st_name)
                    _add_tu(str(att.dxf.handle).upper(), old_emit, new_emit, sh)

        # 5c. ACAD_TABLE (BOM Bảng kê vật tư)
        for tbl, ix_tb, iy_tb in _sync_tables:
            tbl_h_u = str(tbl.dxf.handle).upper()
            table_handles.add(tbl_h_u)
            if not (sbb[0] - 35 <= ix_tb <= sbb[2] + 35 and sbb[1] - 35 <= iy_tb <= sbb[3] + 35):
                continue
            geom_name = getattr(tbl.dxf, "geometry", None)
            if not geom_name or geom_name not in doc.blocks:
                continue
            for e in doc.blocks[geom_name]:
                if e.dxftype() in ("TEXT", "MTEXT"):
                    raw_c = str(getattr(e, "text", None) or getattr(e.dxf, "text", "") or "")
                    cell_plain_raw = (e.plain_text() if hasattr(e, "plain_text") else raw_c).strip()
                    if not cell_plain_raw:
                        continue
                    ff, st_name = _ent_style_info(e)
                    cell_dec = decode_cad_text(cell_plain_raw, font_file=ff, style_name=st_name)
                    table_texts_by_handle.setdefault(tbl_h_u, []).append(cell_dec.lower())
                    if "thay đổi kích thước" in cell_dec.lower():
                        continue
                    for seg_raw in re.split(r"[\r\n]+", cell_plain_raw):
                        seg_raw = seg_raw.strip()
                        if not seg_raw:
                            continue
                        seg_dec = decode_cad_text(seg_raw, font_file=ff, style_name=st_name)
                        nseg_dec = _replace_spec_tokens(seg_dec)
                        if nseg_dec != seg_dec:
                            old_emit = encode_cad_text_for_entity(seg_dec, original_raw=raw_c or seg_raw, font_file=ff, style_name=st_name)
                            new_emit = encode_cad_text_for_entity(nseg_dec, original_raw=raw_c or seg_raw, font_file=ff, style_name=st_name)
                            _add_tu(tbl_h_u, old_emit, new_emit, sh)

        # 5d. DIMENSION Text-Override cố định trên các hình chiếu 3D/Isometric trong tờ (vd %%C1038, 471, 982)
        for rec_d in rec["dims"]:
            ov_raw = str(rec_d.get("text_override") or "").strip()
            if not ov_raw or "<>" in ov_raw:
                continue
            ov_dec = decode_cad_text(ov_raw)
            nov_dec = _replace_spec_tokens(ov_dec)
            if nov_dec != ov_dec:
                # Dim entity handle lets DatabaseEditEngine normalize %%C/SHX accurately too
                new_emit = encode_cad_text_for_entity(nov_dec, original_raw=ov_raw)
                _add_tu(rec_d["handle"], ov_raw, new_emit, sh)

    # Quét dự phòng các nhãn/khung nhỏ nằm trong dải Y active chưa được bao bởi bất kỳ tờ nào (vd bản vẽ con tổ phôi)
    if sheet_records:
        act_y0 = min(float(r["bbox"][1]) for r in sheet_records) - 250.0
        act_y1 = max(float(r["bbox"][3]) for r in sheet_records) + 250.0
        # Tờ bị người vẽ gạch chéo hủy là bản cũ không dùng: không sửa chữ trong đó
        cancelled_boxes: List[Tuple[float, float, float, float]] = []
        try:
            from cad.discard_marks import single_slash_regions
            for reg in single_slash_regions(doc):
                if str(reg.get("layout") or "Model").lower() == "model" and reg.get("bbox"):
                    cancelled_boxes.append(tuple(float(v) for v in reg["bbox"][:4]))
        except Exception:
            cancelled_boxes = []
        for t in msp.query("TEXT MTEXT"):
            ins = getattr(t.dxf, "insert", None)
            if not ins or not (act_y0 <= ins.y <= act_y1):
                continue
            if any(cb[0] <= ins.x <= cb[2] and cb[1] <= ins.y <= cb[3] for cb in cancelled_boxes):
                continue
            th = str(t.dxf.handle).upper()
            if th in txt_to_sheet:
                continue
            if any(float(r["bbox"][0]) - 15 <= ins.x <= float(r["bbox"][2]) + 15 and float(r["bbox"][1]) - 15 <= ins.y <= float(r["bbox"][3]) + 15 for r in sheet_records):
                continue
            raw_contents = str(getattr(t, "text", None) or getattr(t.dxf, "text", "") or "")
            plain_raw = (t.plain_text() if hasattr(t, "plain_text") else raw_contents).strip()
            if not plain_raw:
                continue
            ff, st_name = _ent_style_info(t)
            dec_plain = decode_cad_text(plain_raw, font_file=ff, style_name=st_name)
            if re.match(r"^(?:0?[12]|Lần)", dec_plain, re.I) or "thay đổi kích thước" in dec_plain.lower():
                continue
            for ln_raw in [s.strip() for s in re.split(r"[\r\n]+", plain_raw) if s.strip()]:
                ln_dec = decode_cad_text(ln_raw, font_file=ff, style_name=st_name)
                nln_dec = _replace_spec_tokens(ln_dec)
                if nln_dec != ln_dec:
                    old_emit = encode_cad_text_for_entity(ln_dec, original_raw=raw_contents or ln_raw, font_file=ff, style_name=st_name)
                    new_emit = encode_cad_text_for_entity(nln_dec, original_raw=raw_contents or ln_raw, font_file=ff, style_name=st_name)
                    matched_sh = None
                    for cand_sh in (all_sheet_list or []):
                        cbb = cand_sh.get("bbox") or []
                        if len(cbb) >= 4 and float(cbb[0]) - 15 <= ins.x <= float(cbb[2]) + 15 and float(cbb[1]) - 15 <= ins.y <= float(cbb[3]) + 15:
                            matched_sh = cand_sh
                            break
                    _add_tu(th, old_emit, new_emit, matched_sh or sheet_records[0]["sheet"])

    # Bổ sung từ AI chỉ cho các handle đã kiểm chứng được old_text (chặn triệt để old_text='' hoặc ACAD_TABLE#r,c bịa)
    _filter_safe_ai_text_updates(
        existing_text_updates=existing_text_updates,
        updates=updates,
        seen_tu=seen_tu,
        table_handles=table_handles,
        table_texts_by_handle=table_texts_by_handle,
        rules=extra_txt_rules,
    )

    return updates, txt_to_sheet


def _filter_safe_ai_text_updates(
    existing_text_updates: List[Dict[str, Any]],
    updates: List[Dict[str, Any]],
    seen_tu: Set[Tuple[str, str]],
    table_handles: Optional[Set[str]] = None,
    table_texts_by_handle: Optional[Dict[str, List[str]]] = None,
    rules: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Append verified AI text updates while blocking empty old_text, unverified ACAD_TABLE#r,c, and hallucinated stock/thread edits."""
    updated_txt_handles = {str(u.get("handle") or "").upper() for u in updates}
    updated_base_handles = {h.split("#", 1)[0] for h in updated_txt_handles}
    tbl_set = {str(h).upper() for h in (table_handles or ())}
    tbl_texts = table_texts_by_handle or {}
    rule_pairs = [(float(r["old"]), float(r["new"])) for r in (rules or ()) if "old" in r and "new" in r]

    for tu in existing_text_updates or ():
        th = str(tu.get("handle") or "").strip().upper()
        ot = str(tu.get("old_text") or "").strip()
        nt = str(tu.get("new_text") or "").strip()
        # Require non-empty old_text so AutoCAD never blindly overwrites unrelated cells/labels (e.g. STT '15')
        if not th or not nt or not ot or ot == nt:
            continue
        base_h = th.split("#", 1)[0]
        if th in updated_txt_handles or base_h in updated_base_handles or (th, ot) in seen_tu:
            continue
        if ("#" in th or base_h in tbl_set) and base_h in tbl_texts:
            ot_low = ot.lower()
            if not any(ot_low in cell_txt for cell_txt in tbl_texts[base_h]):
                continue
        ot_norm = _norm_vn(ot)
        if "chi chan" in ot_norm or "tieu chuan" in ot_norm or "tc keo" in ot_norm:
            continue
        # Block spurious AI edits to standard fastener designations (M4X20L) or standard stock bar/sheet lengths (x3000, 1000x2000)
        if re.search(r"\b[mM]\d+\s*[xX×*]\s*\d+", ot) and re.findall(r"\b[mM]\d+\s*[xX×*]\s*\d+\w*", ot) != re.findall(r"\b[mM]\d+\s*[xX×*]\s*\d+\w*", nt):
            continue
        if rule_pairs:
            # Verify every numeric substitution introduced by VLM maps to an authorized rule (blocks 10x10x3000 -> 3009)
            old_nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", ot)]
            new_nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", nt)]
            changed_bad = False
            for nn in new_nums:
                if any(abs(nn - on) <= 0.05 for on in old_nums):
                    continue
                if not any(abs(nn - r_new) <= 0.8 and any(abs(on - r_old) <= 0.8 for on in old_nums) for r_old, r_new in rule_pairs):
                    changed_bad = True
                    break
            if changed_bad:
                continue
        updates.append({"handle": th, "old_text": ot, "new_text": nt})
        seen_tu.add((th, ot))
        updated_txt_handles.add(th)
        updated_base_handles.add(base_h)
    return updates

