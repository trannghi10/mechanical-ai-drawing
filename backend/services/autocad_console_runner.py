import asyncio
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

ACORE_CONSOLE_PATH = Path(os.getenv("AUTOCAD_CORE_CONSOLE", r"D:\AutoCAD 2027\accoreconsole.exe"))
PLUGIN_DLL_PATH = Path(
    os.getenv(
        "AUTOCAD_DIMENSION_ENGINE_DLL",
        r"d:\mechanical-ai-drawing\autocad_plugin\DimensionEngine\bin\Release\net10.0-windows\AIDWGEditor.DimensionEngine.dll",
    )
)
DOTNET_ROOT = Path(os.getenv("DOTNET_ROOT", r"C:\Users\nghi.tran\.dotnet"))

# 1. KIỂM SOÁT ĐỒNG THỜI (CONCURRENCY LOCK): Giới hạn tối đa 2 tiến trình accoreconsole chạy song song
_SYNC_SEMAPHORE = threading.Semaphore(2)
_ASYNC_SEMAPHORE: Optional[asyncio.Semaphore] = None


def get_async_semaphore() -> asyncio.Semaphore:
    global _ASYNC_SEMAPHORE
    if _ASYNC_SEMAPHORE is None:
        _ASYNC_SEMAPHORE = asyncio.Semaphore(2)
    return _ASYNC_SEMAPHORE


def _build_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    if DOTNET_ROOT.is_dir():
        env["DOTNET_ROOT"] = str(DOTNET_ROOT.resolve())
        env["DOTNET_ROOT_X64"] = str(DOTNET_ROOT.resolve())
        path = env.get("PATH", "")
        if str(DOTNET_ROOT) not in path:
            env["PATH"] = f"{DOTNET_ROOT};{path}"
    if extra:
        env.update(extra)
    return env


def cleanup_old_jobs(base_dir: Path, max_age_hours: int = 24) -> int:
    """Tự động dọn dẹp các thư mục job_dir cũ hơn max_age_hours để chống tràn ổ cứng server."""
    base = Path(base_dir).resolve()
    if not base.is_dir():
        return 0

    now = time.time()
    cutoff = now - (max_age_hours * 3600)
    cleaned = 0

    for item in base.iterdir():
        if item.is_dir() and item.name.startswith("job_"):
            try:
                mtime = item.stat().st_mtime
                if mtime < cutoff:
                    shutil.rmtree(item, ignore_errors=True)
                    cleaned += 1
            except Exception:
                pass
    return cleaned


def record_audit_log(
    order_code: str,
    source_dwg: Path,
    edited_dwg: Path,
    prompt_user: str,
    change_summary: List[Dict[str, Any]],
    result_data: Dict[str, Any],
    audit_dir: Optional[Path] = None,
) -> Path:
    """Lưu nhật ký kiểm toán (Audit Log) theo mã đơn hàng phục vụ truy xuất sau này."""
    audit_base = audit_dir or (Path(__file__).resolve().parents[2] / "storage" / "audit_logs")
    audit_base.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    log_name = f"{order_code}_{timestamp}.json"
    log_path = audit_base / log_name

    audit_entry = {
        "order_code": order_code,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "source_dwg": str(source_dwg.resolve()),
        "edited_dwg": str(edited_dwg.resolve()),
        "user_prompt": prompt_user,
        "modified_count": result_data.get("modified_count", 0),
        "change_summary": change_summary,
        "engine_message": result_data.get("message", ""),
        "success": result_data.get("success", False),
    }

    log_path.write_text(json.dumps(audit_entry, ensure_ascii=False, indent=2), encoding="utf-8")
    return log_path


def run_autocad_edit_job(
    source_dwg: Path,
    edit_plan: Dict[str, Any],
    job_dir: Path,
    timeout: int = 90,
) -> Tuple[bool, Path, str, Dict[str, Any]]:
    """Thực thi sửa đổi DWG bằng nhân AutoCAD 2027 accoreconsole.exe + .NET 10 DimensionEngine.
    Bảo toàn 100% file gốc bằng cách chỉ thao tác trên bản copy trong job_dir.
    """
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)

    working_dwg = job_dir / source_dwg.name
    shutil.copy2(source_dwg, working_dwg)

    plan_json_path = job_dir / "edit_plan.json"
    result_json_path = job_dir / "edit_result.json"
    scr_path = job_dir / "run_edit.scr"

    plan_json_path.write_text(
        json.dumps(edit_plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    dll_str = str(PLUGIN_DLL_PATH.resolve())
    scr_content = f"""_.SECURELOAD
0
_.NETLOAD
{dll_str}
APPLY_DWG_EDITS
_.QSAVE
_.QUIT
_Y
"""
    scr_path.write_text(scr_content, encoding="utf-8")

    env = _build_env(
        {
            "AI_DWG_PLAN_PATH": str(plan_json_path.resolve()),
            "AI_DWG_RESULT_PATH": str(result_json_path.resolve()),
        }
    )

    cmd = [
        str(ACORE_CONSOLE_PATH.resolve()),
        "/i",
        str(working_dwg.resolve()),
        "/s",
        str(scr_path.resolve()),
        "/l",
        "en-US",
    ]

    with _SYNC_SEMAPHORE:
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                cwd=str(job_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # không bật cửa sổ console khi chạy AutoCAD
            )
        except subprocess.TimeoutExpired:
            return False, working_dwg, f"AutoCAD accoreconsole bị quá thời gian ({timeout}s).", {}

    if result_json_path.is_file():
        try:
            res_data = json.loads(result_json_path.read_text(encoding="utf-8"))
            success = res_data.get("success", False)
            msg = res_data.get("message", "")
            return success, working_dwg, msg, res_data
        except Exception as ex:
            return False, working_dwg, f"Lỗi đọc kết quả edit_result.json: {ex}", {}

    tail_log = proc.stdout[-1000:].replace("\x00", "") if proc.stdout else ""
    return False, working_dwg, f"Không tìm thấy kết quả từ AutoCAD. Returncode={proc.returncode}\n{tail_log}", {}


def extract_dwg_map_job(
    source_dwg: Path,
    job_dir: Path,
    timeout: int = 90,
) -> Tuple[bool, Dict[str, Any], str]:
    """Trích xuất Bản đồ số (Digital Drawing Map) đa tờ qua lệnh EXTRACT_DWG_MAP của C# .NET 10."""
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)

    map_json_path = job_dir / "drawing_map.json"
    scr_path = job_dir / "run_extract.scr"

    dll_str = str(PLUGIN_DLL_PATH.resolve())
    scr_content = f"""_.SECURELOAD
0
_.NETLOAD
{dll_str}
EXTRACT_DWG_MAP
_.QUIT
_Y
"""
    scr_path.write_text(scr_content, encoding="utf-8")

    env = _build_env({"AI_DWG_MAP_PATH": str(map_json_path.resolve())})

    cmd = [
        str(ACORE_CONSOLE_PATH.resolve()),
        "/i",
        str(Path(source_dwg).resolve()),
        "/s",
        str(scr_path.resolve()),
        "/l",
        "en-US",
    ]

    with _SYNC_SEMAPHORE:
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                cwd=str(job_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # không bật cửa sổ console khi chạy AutoCAD
            )
        except subprocess.TimeoutExpired:
            return False, {}, f"AutoCAD accoreconsole bóc tách bị quá thời gian ({timeout}s)."

    if map_json_path.is_file():
        try:
            data = json.loads(map_json_path.read_text(encoding="utf-8"))
            return True, data, ""
        except Exception as ex:
            return False, {}, f"Lỗi phân tích drawing_map.json: {ex}"

    tail_log = proc.stdout[-1000:].replace("\x00", "") if proc.stdout else ""
    return False, {}, f"Lỗi trích xuất bản đồ số. Returncode={proc.returncode}\n{tail_log}"


def render_sheet_preview(
    dxf_path: Path,
    bounding_box: List[float],
    output_png: Path,
    title: str = "",
) -> bool:
    """Xuất ảnh PNG độ phân giải cao cho tờ bản vẽ vừa sửa để hiển thị trực tiếp lên khung #viewport."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Arc as MplArc
        import ezdxf

        if not dxf_path.is_file():
            return False

        doc = ezdxf.readfile(str(dxf_path.resolve()))
        msp = doc.modelspace()

        xmin, ymin, xmax, ymax = bounding_box
        pad_x = (xmax - xmin) * 0.03
        pad_y = (ymax - ymin) * 0.03

        fig, ax = plt.subplots(figsize=(12, 8.5), dpi=200, facecolor="#0f172a")
        ax.set_facecolor("#0f172a")

        # 1. Vẽ các đường tròn
        for c in msp.query("CIRCLE"):
            cen = (c.dxf.center.x, c.dxf.center.y)
            if (xmin - pad_x) <= cen[0] <= (xmax + pad_x) and (ymin - pad_y) <= cen[1] <= (ymax + pad_y):
                col = "red" if c.dxf.color == 1 else ("#0284c7" if c.dxf.layer.upper() == "CENTER" else "#cbd5e1")
                ls = "--" if c.dxf.layer.upper() == "CENTER" else "-"
                circle = plt.Circle(cen, c.dxf.radius, color=col, fill=False, linestyle=ls, linewidth=0.8)
                ax.add_patch(circle)

        # 1b. Vẽ các cung tròn Arc độc lập trong ModelSpace
        for a in msp.query("ARC"):
            cen = (a.dxf.center.x, a.dxf.center.y)
            r = float(a.dxf.radius)
            if (xmin - pad_x - r) <= cen[0] <= (xmax + pad_x + r) and (ymin - pad_y - r) <= cen[1] <= (ymax + pad_y + r):
                col = "red" if a.dxf.color == 1 else ("#0284c7" if a.dxf.layer.upper() == "CENTER" else "#cbd5e1")
                arc_patch = MplArc(cen, 2 * r, 2 * r, angle=0, theta1=a.dxf.start_angle, theta2=a.dxf.end_angle, color=col, linewidth=0.8)
                ax.add_patch(arc_patch)

        # 2. Vẽ các đường Line
        for l in msp.query("LINE"):
            sx, sy = l.dxf.start.x, l.dxf.start.y
            ex, ey = l.dxf.end.x, l.dxf.end.y
            if not (max(sx, ex) < xmin or min(sx, ex) > xmax or max(sy, ey) < ymin or min(sy, ey) > ymax):
                col = "red" if l.dxf.color == 1 else ("#0284c7" if l.dxf.layer.upper() in ("HIDDEN", "CENTER") else "#e2e8f0")
                ls = "--" if l.dxf.layer.upper() in ("HIDDEN", "CENTER") else "-"
                ax.plot([sx, ex], [sy, ey], color=col, linestyle=ls, linewidth=0.7)

        # 3. Vẽ Polyline (bao gồm cả RevCloud mây đỏ vừa sinh)
        for pl in msp.query("LWPOLYLINE POLYLINE"):
            pts = list(pl.get_points()) if hasattr(pl, "get_points") else []
            if pts and any(xmin <= p[0] <= xmax and ymin <= p[1] <= ymax for p in pts):
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if pl.is_closed:
                    xs.append(pts[0][0])
                    ys.append(pts[0][1])
                col = "red" if pl.dxf.color == 1 else "#e2e8f0"
                lw = 1.3 if pl.dxf.color == 1 else 0.8
                ax.plot(xs, ys, color=col, linewidth=lw)

        # 3b. Vẽ Ellipse, Spline, Solid/3DFace, Hatch, Leader, MLeader, Tolerance, Insert, Text/MText
        import numpy as _np
        import re as _re_prev

        def _clean_prev_text(raw_val: str) -> str:
            t = _re_prev.sub(r"\\[AaCcFfHhQqTtWw][^;]*;", "", str(raw_val or ""))
            t = _re_prev.sub(r"\\S([^;^/]*)[/^]([^;]*);", r"\1/\2", t)
            t = (
                t.replace(r"\U+2312", "⌒ ").replace(r"\U+00B0", "°").replace(r"\U+00B1", "±")
                .replace(r"\U+2205", "Ø").replace("%%C", "Ø").replace("%%c", "Ø")
                .replace("%%D", "°").replace("%%d", "°").replace("%%P", "±").replace("%%p", "±")
            )
            return t.replace("{", "").replace("}", "").replace(r"\P", "\n").strip()

        for el in msp.query("ELLIPSE"):
            try:
                cen = (el.dxf.center.x, el.dxf.center.y)
                if (xmin - pad_x - 50) <= cen[0] <= (xmax + pad_x + 50) and (ymin - pad_y - 50) <= cen[1] <= (ymax + pad_y + 50):
                    pts = [(p.x, p.y) for p in el.vertices(_np.linspace(el.dxf.start_param, el.dxf.end_param, 48))]
                    if len(pts) >= 2:
                        col = "red" if el.dxf.color == 1 else "#e2e8f0"
                        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linewidth=0.8)
            except Exception:
                pass

        for sp in msp.query("SPLINE"):
            try:
                pts = [(p.x, p.y) for p in sp.flattening(1.0)]
                if pts and any(xmin <= p[0] <= xmax and ymin <= p[1] <= ymax for p in pts):
                    col = "red" if sp.dxf.color == 1 else "#e2e8f0"
                    ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linewidth=0.8)
            except Exception:
                pass

        for sol in msp.query("SOLID 3DFACE TRACE"):
            try:
                pts = [(float(getattr(sol.dxf, k).x), float(getattr(sol.dxf, k).y))
                       for k in ("vtx0", "vtx1", "vtx2", "vtx3") if getattr(sol.dxf, k, None) is not None]
                if len(pts) >= 3 and any(xmin <= p[0] <= xmax and ymin <= p[1] <= ymax for p in pts):
                    pts.append(pts[0])
                    col = "red" if sol.dxf.color == 1 else "#94a3b8"
                    ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linewidth=0.6)
            except Exception:
                pass

        for ht in msp.query("HATCH"):
            try:
                col = "red" if ht.dxf.color == 1 else "#64748b"
                for path in ht.paths:
                    pts = [(float(v[0]), float(v[1])) for v in getattr(path, "vertices", [])]
                    if pts and any(xmin <= p[0] <= xmax and ymin <= p[1] <= ymax for p in pts):
                        pts.append(pts[0])
                        ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linewidth=0.5, alpha=0.65)
            except Exception:
                pass

        for ldr in msp.query("LEADER"):
            try:
                pts = [(float(v.x), float(v.y)) for v in ldr.vertices]
                if len(pts) >= 2 and any(xmin <= p[0] <= xmax and ymin <= p[1] <= ymax for p in pts):
                    col = "red" if ldr.dxf.color == 1 else "#38bdf8"
                    ax.plot([p[0] for p in pts], [p[1] for p in pts], color=col, linewidth=0.8)
            except Exception:
                pass

        for ml in msp.query("MULTILEADER"):
            try:
                col = "red" if getattr(ml.dxf, "color", 256) == 1 else "#38bdf8"
                for sub in ml.virtual_entities():
                    st_type = sub.dxftype()
                    if st_type == "LINE":
                        if xmin <= sub.dxf.start.x <= xmax and ymin <= sub.dxf.start.y <= ymax:
                            ax.plot([sub.dxf.start.x, sub.dxf.end.x], [sub.dxf.start.y, sub.dxf.end.y], color=col, linewidth=0.8)
                    elif st_type in ("TEXT", "MTEXT"):
                        ins = sub.dxf.insert
                        if xmin <= ins.x <= xmax and ymin <= ins.y <= ymax:
                            txt = _clean_prev_text(sub.dxf.text if hasattr(sub.dxf, "text") else "")
                            if txt:
                                ax.text(ins.x, ins.y, txt, color=col, fontsize=7.0, ha="left", va="bottom")
            except Exception:
                pass

        for tol in msp.query("TOLERANCE"):
            try:
                ins = tol.dxf.insert
                if xmin <= ins.x <= xmax and ymin <= ins.y <= ymax:
                    col = "red" if tol.dxf.color == 1 else "#fde047"
                    raw_tol = _clean_prev_text(str(getattr(tol.dxf, "content", "") or "").replace("%%v", " | "))
                    raw_tol = raw_tol.strip(" |")
                    if raw_tol:
                        ax.text(ins.x, ins.y, f"[{raw_tol}]", color=col, fontsize=7.0, ha="left", va="center", weight="bold")
            except Exception:
                pass

        for ins_ent in msp.query("INSERT"):
            try:
                bname = str(getattr(ins_ent.dxf, "name", "") or "")
                ip = getattr(ins_ent.dxf, "insert", None)
                if not bname or bname.startswith("*D") or ip is None:
                    continue
                if not ((xmin - 80) <= ip.x <= (xmax + 80) and (ymin - 80) <= ip.y <= (ymax + 80)):
                    continue
                col_ins = "red" if ins_ent.dxf.color == 1 else "#cbd5e1"
                for sub in ins_ent.virtual_entities():
                    st_type = sub.dxftype()
                    if st_type == "LINE":
                        ax.plot([sub.dxf.start.x, sub.dxf.end.x], [sub.dxf.start.y, sub.dxf.end.y], color=col_ins, linewidth=0.65)
                    elif st_type == "CIRCLE":
                        ax.add_patch(plt.Circle((sub.dxf.center.x, sub.dxf.center.y), sub.dxf.radius, color=col_ins, fill=False, linewidth=0.65))
                    elif st_type == "ARC":
                        r = sub.dxf.radius
                        ax.add_patch(MplArc((sub.dxf.center.x, sub.dxf.center.y), 2*r, 2*r, angle=0, theta1=sub.dxf.start_angle, theta2=sub.dxf.end_angle, color=col_ins, linewidth=0.65))
            except Exception:
                pass

        for t_ent in msp.query("TEXT MTEXT"):
            try:
                ins = getattr(t_ent.dxf, "insert", None)
                if ins is None or not (xmin <= ins.x <= xmax and ymin <= ins.y <= ymax):
                    continue
                raw_t = t_ent.plain_text() if hasattr(t_ent, "plain_text") else str(getattr(t_ent.dxf, "text", "") or "")
                txt = _clean_prev_text(raw_t)
                if txt and len(txt) <= 120:
                    col = "red" if t_ent.dxf.color == 1 else "#fde047"
                    ha, va = "left", "bottom"
                    if t_ent.dxftype() == "MTEXT":
                        att = int(getattr(t_ent.dxf, "attachment_point", 1) or 1)
                        # DXF MTEXT attachment_point: 1=TL,2=TC,3=TR,4=ML,5=MC,6=MR,7=BL,8=BC,9=BR
                        ha = "left" if att in (1, 4, 7) else ("center" if att in (2, 5, 8) else "right")
                        va = "top" if att in (1, 2, 3) else ("center" if att in (4, 5, 6) else "bottom")
                    ax.text(ins.x, ins.y, txt, color=col, fontsize=5.6, ha=ha, va=va)
            except Exception:
                pass

        # 4. Vẽ kích thước Dimensions & Text
        for d in msp.query("DIMENSION ARC_DIMENSION"):
            dp = d.dxf.defpoint
            if not (xmin <= dp.x <= xmax and ymin <= dp.y <= ymax):
                continue
            blk_name = getattr(d.dxf, "geometry", None)
            if not blk_name or blk_name not in doc.blocks:
                continue
            blk = doc.blocks[blk_name]
            dim_col = "red" if d.dxf.color == 1 else "#22c55e"
            for ent in blk:
                if ent.dxftype() == "LINE":
                    ax.plot([ent.dxf.start.x, ent.dxf.end.x], [ent.dxf.start.y, ent.dxf.end.y], color=dim_col, linewidth=0.8)
                elif ent.dxftype() == "ARC":
                    r = ent.dxf.radius
                    arc_patch = MplArc((ent.dxf.center.x, ent.dxf.center.y), 2*r, 2*r, angle=0, theta1=ent.dxf.start_angle, theta2=ent.dxf.end_angle, color=dim_col, linewidth=0.9)
                    ax.add_patch(arc_patch)
                elif ent.dxftype() in ("MTEXT", "TEXT"):
                    import re as _re
                    raw = str(ent.dxf.text or "")
                    raw = _re.sub(r"\\[AaCcFfHhQqTtWw][^;]*;", "", raw)
                    raw = _re.sub(r"\\S([^;^/]*)[/^]([^;]*);", r"(\1/\2)", raw)
                    raw = raw.replace(r"\U+2312", "⌒ ").replace(r"\U+00B0", "°").replace(r"\U+00B1", "±").replace(r"\U+2205", "Ø").replace("%%C", "Ø").replace("%%c", "Ø").replace("%%D", "°").replace("%%d", "°").replace("%%P", "±").replace("%%p", "±")
                    raw = raw.replace("{", "").replace("}", "").replace(r"\P", " ").strip()
                    ins = ent.dxf.insert
                    rot = getattr(ent.dxf, "rotation", 0.0)
                    ax.text(ins.x, ins.y, raw, color=dim_col, fontsize=7.5, rotation=rot, ha="center", va="center", weight="bold")

        ax.set_xlim(xmin - pad_x, xmax + pad_x)
        ax.set_ylim(ymin - pad_y, ymax + pad_y)
        ax.set_aspect("equal")
        ax.axis("off")
        if title:
            ax.set_title(title, color="#f8fafc", fontsize=11, pad=10)

        output_png.parent.mkdir(parents=True, exist_ok=True)
        plt.savefig(str(output_png), bbox_inches="tight", pad_inches=0.1, facecolor="#0f172a")
        plt.close()
        return True
    except Exception as ex:
        logger.warning(f"Lỗi xuất ảnh preview tờ bản vẽ: {ex}")
        return False


def plan_and_execute_subgraph_edit(
    source_dwg: Path,
    user_request: str,
    target_part: str,
    displacement: Tuple[float, float],
    job_dir: Path,
    rev_number: str = "02"
) -> Tuple[bool, Path, str, Dict[str, Any]]:
    """Tự động trích xuất Đồ thị con cục bộ (2-Hop Subgraph), lan truyền 2 pha chống vòng lặp,
    và gọi accoreconsole.exe thực thi Transaction nguyên bản trong AutoCAD 2027.
    """
    job_dir = Path(job_dir).resolve()
    job_dir.mkdir(parents=True, exist_ok=True)
    map_cache = job_dir / "drawing_map.json"

    # 1. Trích xuất hoặc nạp cache Bản đồ số đa tờ
    if map_cache.is_file():
        try:
            with open(map_cache, "r", encoding="utf-8") as f:
                drawing_map = json.load(f)
        except Exception:
            drawing_map = None
    else:
        drawing_map = None

    if not drawing_map:
        ok_map, drawing_map, msg_map = extract_dwg_map_job(source_dwg, job_dir)
        if not ok_map or not drawing_map:
            return False, source_dwg, f"Không thể trích xuất bản đồ số: {msg_map}", {}

    from backend.services.subgraph_intelligence_service import SubgraphIntelligenceEngine

    # 2. Lọc Đồ thị con cục bộ (2-Hop Subgraph Filtering: 15-40 quan hệ)
    subgraph = SubgraphIntelligenceEngine.extract_impact_subgraph(
        drawing_map, target_part, max_depth=2, max_relations=40
    )

    seeds = subgraph.get("seed_clusters", [])
    if not seeds:
        return False, source_dwg, f"Không tìm thấy chi tiết mục tiêu khớp với: '{target_part}'", {}

    primary_cluster = seeds[0]
    primary_cid = primary_cluster.get("cluster_id", "")
    primary_handles = primary_cluster.get("geometry_handles", [])
    primary_bbox = primary_cluster.get("bounding_box", {})
    p_min = primary_bbox.get("min", [0, 0])
    p_max = primary_bbox.get("max", [0, 0])

    # 3. Lan truyền quan hệ cơ khí 2 pha chống vòng lặp
    propagated_ops = SubgraphIntelligenceEngine.propagate_assembly_changes(
        subgraph,
        primary_cluster_id=primary_cid,
        primary_delta=displacement,
        primary_action="STRETCH"
    )

    # 4. Lập kế hoạch EditBatchRequest
    stretches = [
        {
            "crossing_min": [p_min[0] - 25.0, p_min[1] - 25.0],
            "crossing_max": [p_max[0] + 25.0, p_max[1] + 25.0],
            "displacement": [displacement[0], displacement[1]],
            "target_handles": primary_handles
        }
    ]

    for prop in propagated_ops:
        stretches.append({
            "crossing_min": prop["crossing_min"],
            "crossing_max": prop["crossing_max"],
            "displacement": prop["displacement"],
            "target_handles": prop["target_handles"]
        })

    # Dimension handles to refresh
    dim_handles = []
    for d in primary_cluster.get("associated_dimensions", []):
        if d.get("handle"):
            dim_handles.append(d["handle"])

    # Bổ sung toàn bộ đường kích thước của các cụm liên đới được lan truyền (propagate)
    for prop in propagated_ops:
        cid = prop.get("cluster_id")
        if cid and cid in subgraph.get("clusters", {}):
            for d in subgraph["clusters"][cid].get("associated_dimensions", []):
                if d.get("handle") and d["handle"] not in dim_handles:
                    dim_handles.append(d["handle"])

    # Revision cloud center
    rev_clouds = [
        {
            "center": [(p_min[0] + p_max[0]) * 0.5, (p_min[1] + p_max[1]) * 0.5],
            "radius": max(50.0, max(p_max[0] - p_min[0], p_max[1] - p_min[1]) * 0.3),
            "rev_number": rev_number
        }
    ]

    edit_plan = {
        "stretches": stretches,
        "text_updates": [],
        "dimension_handles_to_refresh": dim_handles,
        "dimension_verifications": [],
        "revision_clouds": rev_clouds,
        "highlight_modified": True
    }

    # 5. Thực thi qua accoreconsole.exe
    return run_autocad_edit_job(source_dwg, edit_plan, job_dir)


def merge_published_pdfs(pdf_dir: Path, final_pdf_path: Path) -> Path:
    """Merge Page_XX_*.pdf files into a single multi-page workshop PDF dossier."""
    from pypdf import PdfWriter

    pdf_dir = Path(pdf_dir)
    final_pdf_path = Path(final_pdf_path)
    final_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    pages = sorted(pdf_dir.glob("Page_*.pdf"))
    if not pages:
        raise FileNotFoundError(f"Không tìm thấy trang PDF nào trong {pdf_dir}")
    for page_pdf in pages:
        writer.append(str(page_pdf))
    with open(final_pdf_path, "wb") as f:
        writer.write(f)
    return final_pdf_path


def publish_approved_pdf_job(
    source_dwg: Path,
    sheets_to_plot: List[Dict[str, Any]],
    output_pdf_path: Path,
    approver_name: str = "Kỹ sư trưởng",
    approval_date: Optional[str] = None,
    order_code: str = "",
    job_dir: Optional[Path] = None,
    timeout: int = 240,
) -> Tuple[bool, Path, str]:
    """Stamp approval badge and plot selected DWG sheets to multi-page A3 PDF via accoreconsole.exe."""
    source_dwg = Path(source_dwg).resolve()
    output_pdf_path = Path(output_pdf_path).resolve()
    if not source_dwg.is_file():
        return False, output_pdf_path, f"Không tìm thấy file CAD nguồn: {source_dwg}"
    if not ACORE_CONSOLE_PATH.is_file():
        return False, output_pdf_path, f"Không tìm thấy AutoCAD Core Console: {ACORE_CONSOLE_PATH}"
    if not PLUGIN_DLL_PATH.is_file():
        return False, output_pdf_path, f"Không tìm thấy plugin DLL: {PLUGIN_DLL_PATH}"
    if not sheets_to_plot:
        return False, output_pdf_path, "Danh sách khung tờ xuất PDF trống"

    owns_job_dir = job_dir is None
    work_dir = Path(job_dir).resolve() if job_dir else (output_pdf_path.parent / f"_pdf_pub_{int(time.time() * 1000)}")
    work_dir.mkdir(parents=True, exist_ok=True)
    pages_dir = work_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    formatted_sheets = []
    for s in sheets_to_plot:
        bb = s.get("bbox")
        if bb and len(bb) >= 4:
            mn, mx = [float(bb[0]), float(bb[1])], [float(bb[2]), float(bb[3])]
        else:
            mn = [float(x) for x in (s.get("min") or s.get("Min") or [0, 0])[:2]]
            mx = [float(x) for x in (s.get("max") or s.get("Max") or [0, 0])[:2]]
        if abs(mx[0] - mn[0]) <= 1.0 or abs(mx[1] - mn[1]) <= 1.0:
            continue
        formatted_sheets.append({
            "SheetId": str(s.get("id") or s.get("SheetId") or s.get("sheet_id") or "sheet"),
            "SheetTitle": str(s.get("name") or s.get("title") or s.get("SheetTitle") or ""),
            "LayoutName": str(s.get("layout") or s.get("LayoutName") or "Model"),
            "Min": mn,
            "Max": mx,
        })

    if not formatted_sheets:
        if owns_job_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        return False, output_pdf_path, "Không có khung tờ có bbox hợp lệ để xuất PDF"

    working_dwg = work_dir / "working_publish.dwg"
    shutil.copy2(source_dwg, working_dwg)

    req_json = work_dir / "pdf_req.json"
    req_payload = {
        "OutputPdfDir": str(pages_dir),
        "ApproverName": approver_name or "Kỹ sư trưởng",
        "ApprovalDate": approval_date or datetime.now().strftime("%d/%m/%Y"),
        "OrderCode": order_code or "",
        "SheetsToPlot": formatted_sheets,
    }
    req_json.write_text(json.dumps(req_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    dll_str = str(PLUGIN_DLL_PATH.resolve())
    scr_path = work_dir / "run_publish.scr"
    scr_path.write_text(
        f"_.SECURELOAD\n0\n_.NETLOAD\n{dll_str}\nPUBLISH_APPROVED_PDF\n_.QUIT\n_Y\n",
        encoding="utf-8",
    )

    env = _build_env({"AI_DWG_PDF_REQ_PATH": str(req_json)})
    cmd = [
        str(ACORE_CONSOLE_PATH.resolve()),
        "/i", str(working_dwg),
        "/s", str(scr_path),
        "/l", "en-US",
    ]

    with _SYNC_SEMAPHORE:
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),  # không bật cửa sổ console khi chạy AutoCAD
            )
        except Exception as ex:
            return False, output_pdf_path, f"Lỗi chạy accoreconsole PUBLISH_APPROVED_PDF: {ex}"

    try:
        pages = sorted(pages_dir.glob("Page_*.pdf"))
        if not pages:
            tail = (proc.stdout or "").replace("\x00", "")[-1000:]
            return False, output_pdf_path, f"accoreconsole không tạo được trang PDF (rc={proc.returncode}):\n{tail}"
        merge_published_pdfs(pages_dir, output_pdf_path)
        return True, output_pdf_path, f"Đã xuất {len(pages)} trang PDF đóng dấu duyệt thành công"
    finally:
        if owns_job_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


