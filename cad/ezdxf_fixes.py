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


def _decode_mtext_unicode() -> None:
    """AutoCAD ghi "4x90°" trong khối chữ kích thước thành "4x90\\U+00B0"; ezdxf không giải mã nên bản xem trước hiện nguyên mã."""
    try:
        from ezdxf.entities.mtext import MText
        from ezdxf.lldxf.encoding import decode_dxf_unicode, has_dxf_unicode
    except Exception:
        return
    orig = MText.load_dxf_attribs
    if getattr(orig, "_decodes_unicode", False):
        return

    def load_dxf_attribs(self, processor=None):
        dxf = orig(self, processor)
        text = getattr(self, "text", "")
        if text and has_dxf_unicode(text):
            self.text = decode_dxf_unicode(text)
        return dxf

    load_dxf_attribs._decodes_unicode = True
    MText.load_dxf_attribs = load_dxf_attribs


def apply() -> None:
    _decode_mtext_unicode()
    if _dimmod is None:
        return
    tools = getattr(_dimmod, "MEASUREMENT_TOOLS", None)
    if isinstance(tools, dict) and tools.get(1) is not _measure_aligned_distance:
        tools[1] = _measure_aligned_distance


apply()
