"""Chuẩn hoá bản vẽ chỉ có kích thước "giả" (khối nét + chữ số, file xuất từ phần mềm CAD khác) khi tải lên.

Kích thước được dựng lại thành DIMENSION thật trong Model (cad.pseudo_dimensions.normalize_document), nên mọi chức
năng sửa kích thước chạy được như bản vẽ thường. File người dùng gửi được giữ nguyên ở original-source.dwg/.dxf.
"""
from __future__ import annotations

import json
import logging
import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

LOG = logging.getLogger(__name__)

REPORT = "normalization.json"


def fix_dimension_measurements(doc: Any) -> int:
    """DIMENSION thiếu số đo lưu sẵn (mã 42 âm/không có: DXF do phần mềm khác hay thư viện tạo) làm AutoCAD sập khi
    plugin đọc bản vẽ. Điền số đo thật từ hình học. Trả về số kích thước đã điền."""
    n = 0
    for layout in doc.layouts:
        for dim in layout.query("DIMENSION"):
            try:
                cur = dim.dxf.get("actual_measurement", None)
                if cur is not None and float(cur) >= 0:
                    continue
                meas = float(dim.get_measurement() if (int(dim.dxf.get("dimtype", 0)) & 7) not in (2, 5) else -1)
                if meas < 0:
                    continue
                dim.dxf.actual_measurement = meas
                n += 1
            except Exception:
                continue
    return n


def normalize_source(folder: Path, dxf_path: Path) -> Optional[Dict[str, Any]]:
    """Chuẩn hoá tại chỗ: dxf_path (và original.dwg nếu có) được thay bằng bản có kích thước thật.
    Trả về báo cáo nếu đã chuẩn hoá, None nếu bản vẽ không cần/không thể chuẩn hoá (không đổi gì)."""
    import ezdxf

    from cad.pseudo_dimensions import normalize_document

    try:
        doc = ezdxf.readfile(str(dxf_path))
    except Exception as err:
        LOG.warning("Pseudo-dimension check skipped (%s): %s", dxf_path, err)
        return None
    try:
        report = normalize_document(doc)
    except Exception as err:
        LOG.warning("Pseudo-dimension normalisation failed (%s): %s", dxf_path, err)
        report = {}
    fixed = fix_dimension_measurements(doc)
    if fixed:
        report["fixed_measurements"] = fixed
    if not report.get("dimensions") and not fixed:
        return None

    stage = folder / f"_normalize_{uuid.uuid4().hex[:8]}"
    in_dir, out_dir = stage / "in", stage / "out"
    in_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        norm_dxf = in_dir / "original.dxf"
        doc.saveas(str(norm_dxf))
        dwg = folder / "original.dwg"
        new_dwg = None
        if dwg.is_file():
            from cad.converter import DWGConverter, converter_path

            DWGConverter(converter_path()).convert_dxf_to_dwg(str(in_dir), str(out_dir))
            new_dwg = out_dir / "original.dwg"
            if not new_dwg.is_file():
                new_dwg = next(iter(out_dir.glob("*.dwg")), None)
            if new_dwg is None or not new_dwg.is_file() or new_dwg.stat().st_size <= 0:
                raise ValueError("ODA không tạo được DWG từ bản vẽ đã chuẩn hoá")
        # giữ file gốc của người dùng
        src_dxf = dxf_path.with_name("original-source.dxf")
        if not src_dxf.exists():
            shutil.copy2(dxf_path, src_dxf)
        if new_dwg is not None:
            src_dwg = folder / "original-source.dwg"
            if not src_dwg.exists():
                shutil.copy2(dwg, src_dwg)
            shutil.copy2(new_dwg, dwg)
        shutil.copy2(norm_dxf, dxf_path)
        (folder / REPORT).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        LOG.info("Normalised drawing %s: %s rebuilt dimensions, %s filled measurements", folder.name, report.get("dimensions", 0), report.get("fixed_measurements", 0))
        return report
    except Exception as err:
        LOG.warning("Pseudo-dimension normalisation not applied (%s): %s", folder.name, err)
        return None
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def report(folder: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads((folder / REPORT).read_text(encoding="utf-8"))
    except Exception:
        return None
