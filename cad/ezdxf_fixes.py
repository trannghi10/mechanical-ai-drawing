"""Sửa lỗi đo của ezdxf cho kích thước XIÊN (aligned, DIMTYPE 1).

ezdxf đo kích thước aligned như kích thước ngang/dọc với góc mặc định 0 (chỉ lấy hình chiếu theo trục X), nên
kích thước độ dày "2" ghi xiên trên mặt cong bị đọc thành 0.99. AutoCAD đo aligned là khoảng cách thật giữa hai
chân (defpoint2 - defpoint3). Import module này một lần là đủ (idempotent).
"""
from __future__ import annotations

import math

try:
    import ezdxf.entities.dimension as _dimmod
except Exception:  # pragma: no cover - ezdxf luôn có trong dự án
    _dimmod = None


def _measure_aligned_distance(dim) -> float:
    dxf = dim.dxf
    p2, p3 = dxf.defpoint2, dxf.defpoint3
    return math.hypot(float(p3[0]) - float(p2[0]), float(p3[1]) - float(p2[1]))


def apply() -> None:
    if _dimmod is None:
        return
    tools = getattr(_dimmod, "MEASUREMENT_TOOLS", None)
    if isinstance(tools, dict) and tools.get(1) is not _measure_aligned_distance:
        tools[1] = _measure_aligned_distance


apply()
