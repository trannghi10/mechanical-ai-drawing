"""Mechanical BOM Blank Weight & Material Delta Calculator.

Parses Vietnamese & international workshop material specifications
(flat plates/bars, bent sheet channels, square/rectangular tubes,
round pipes, concentric rings, and quarter-ring segments), computes
per-unit and total mass (kg) before vs. after modification, and
generates structured weight-delta summaries for API & CSV export.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

# Standard densities (kg/dm^3 = g/cm^3)
MATERIAL_DENSITIES: Dict[str, float] = {
    "sus316": 7.98,
    "inox316": 7.98,
    "inox": 7.93,
    "sus304": 7.93,
    "sus201": 7.93,
    "stainless": 7.93,
    "nhom": 2.70,
    "nhôm": 2.70,
    "aluminum": 2.70,
    "al6063": 2.70,
    "al6061": 2.70,
    "dong thau": 8.50,
    "đồng thau": 8.50,
    "brass": 8.50,
    "dong": 8.90,
    "đồng": 8.90,
    "copper": 8.94,
    "go": 0.75,
    "gỗ": 0.75,
    "mdf": 0.75,
    "sat": 7.85,
    "sắt": 7.85,
    "thep": 7.85,
    "thép": 7.85,
    "ss400": 7.85,
    "ct3": 7.85,
    "c45": 7.85,
    "q235": 7.85,
}


def resolve_density(material_str: str) -> float:
    """Resolve material density in kg/dm^3 from material/spec description."""
    mat = (material_str or "").lower()
    for key, density in MATERIAL_DENSITIES.items():
        if key in mat:
            return density
    return 7.85  # Standard workshop carbon steel


def _parse_qty(raw_qty: Any) -> int:
    m = re.search(r"\d+", str(raw_qty or "1"))
    return max(1, int(m.group(0))) if m else 1


def parse_single_part_weight_kg(spec_str: str, material_str: str = "") -> Tuple[Optional[float], str]:
    """Parse mechanical specification string into single-part weight (kg).

    Supports:
      - Ring/Arc segment with laser fraction: 'Vòng La - sắt tấm 3x30mm (phi 850) (Laser 1/4)'
      - Concentric ring: 'Ø860/Ø800x2.0' or 'D860xD800x2.0'
      - Round pipe: 'Ống Ø25x1.2x600mm' or 'Phi 27x1.4x800'
      - Rectangular hollow tube: 'Hộp 40x40x1.4x750mm' or '30x30x1.2 L=700'
      - Bent sheet / angle / channel: 'Chân chấn côn - sắt tấm 2x15x25x472mm'
      - Flat plate / bar: '1.5x131x540mm', 'La dài - sắt tấm 3x30x800mm', '36x31x477mm'
    """
    if not spec_str:
        return None, "Thiếu quy cách"

    raw = spec_str.lower().replace(",", ".").replace(" ", "")
    density = resolve_density(f"{material_str} {spec_str}")

    # Extract arc fraction such as '(Laser 1/4)' before general number scan so 1/4 is not misread as dimensions
    frac = 1.0
    m_frac = re.search(r"(\d+)\s*/\s*(\d+)", raw)
    is_ring_arc = any(k in raw for k in ("vòng", "vong", "phi", "ø", "laze", "laser")) and (
        m_frac is not None or "/" in raw or raw.count("ø") >= 2
    )
    cleaned_for_nums = raw
    if m_frac and any(k in raw for k in ("laser", "laze", "vòng", "vong", "phi")):
        num_f, den_f = float(m_frac.group(1)), float(m_frac.group(2))
        if 0 < num_f <= den_f and den_f in (2.0, 3.0, 4.0, 6.0, 8.0):
            frac = num_f / den_f
            cleaned_for_nums = raw[: m_frac.start()] + raw[m_frac.end() :]

    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", cleaned_for_nums)]
    if not nums:
        return None, "Không tìm thấy số đo"

    # 1a. Workshop curved ring bar/plate: e.g. 'Vòng La - sắt tấm 3x30mm (phi 850) (Laser 1/4)' -> t, w, D_out
    if ("phi" in raw or "vòng" in raw or "vong" in raw) and ("x" in cleaned_for_nums) and len(nums) >= 3:
        m_cross = re.search(r"(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)", cleaned_for_nums)
        m_phi = re.search(r"(?:phi|ø)(\d+(?:\.\d+)?)", cleaned_for_nums)
        if m_cross and m_phi:
            thick = float(m_cross.group(1))
            width = float(m_cross.group(2))
            if thick > width:
                thick, width = width, thick
            d_out = float(m_phi.group(1))
            d_in = max(0.0, d_out - 2.0 * width)
            if thick < 50.0 and d_out > width:
                area_mm2 = (math.pi / 4.0) * (d_out**2 - d_in**2) * frac
                vol_dm3 = (area_mm2 * thick) / 1_000_000.0
                lbl = f"Vành {'1/' + str(int(round(1/frac))) + ' ' if frac < 0.99 else ''}Ø{d_out:g}x{width:g}x{thick:g}mm"
                return round(vol_dm3 * density, 4), lbl

    # 1b. Concentric full ring: Ø860/Ø800x2.0 -> 3 numbers: D_out, D_in, thick
    if ("/" in cleaned_for_nums or cleaned_for_nums.count("ø") >= 2 or cleaned_for_nums.count("d") >= 2) and len(nums) >= 3:
        d_out, d_in, thick = nums[0], nums[1], nums[2]
        if d_out > d_in and thick < 50.0:
            area_mm2 = (math.pi / 4.0) * (d_out**2 - d_in**2) * frac
            vol_dm3 = (area_mm2 * thick) / 1_000_000.0
            return round(vol_dm3 * density, 4), f"Vành tròn Ø{d_out:g}/Ø{d_in:g}x{thick:g}mm"

    # 2. Round pipe: 'Ống Ø25x1.2x600mm' or 'Phi 27x1.4x800' -> D_out, thick, length
    if any(k in raw for k in ("ống", "ong", "phi", "ø")) and len(nums) >= 3:
        d_out, thick, length = nums[0], nums[1], nums[2]
        if d_out > 2.0 * thick and length > d_out:
            d_in = d_out - 2.0 * thick
            area_mm2 = (math.pi / 4.0) * (d_out**2 - d_in**2)
            vol_dm3 = (area_mm2 * length) / 1_000_000.0
            return round(vol_dm3 * density, 4), f"Ống Ø{d_out:g}x{thick:g}x{length:g}mm"

    # 3. Rectangular/square tube vs Bent sheet metal (4 numbers)
    if len(nums) >= 4:
        is_tube = any(k in raw for k in ("hộp", "hop", "box", "ống", "ong", "vuông", "vuong"))
        is_sheet = any(k in raw for k in ("tấm", "tam", "chấn", "chan", "la"))
        if is_tube and not is_sheet:
            w, h, thick, length = nums[0], nums[1], nums[2], nums[3]
            area_mm2 = (w * h) - max(0.0, (w - 2.0 * thick) * (h - 2.0 * thick))
            vol_dm3 = (area_mm2 * length) / 1_000_000.0
            return round(vol_dm3 * density, 4), f"Hộp {w:g}x{h:g}x{thick:g}x{length:g}mm"
        if is_sheet:
            # Bent sheet metal: t x leg1 x leg2 x length (first/smallest is thickness, largest is length)
            s_nums = sorted(nums[:4])
            thick = s_nums[0]
            length = s_nums[-1]
            unfolded_w = sum(s_nums[1:-1])
            vol_dm3 = (thick * unfolded_w * length) / 1_000_000.0
            return round(vol_dm3 * density, 4), f"Tấm chấn {thick:g}x{unfolded_w:g}x{length:g}mm"
        # Heuristic fallback for 4 bare numbers without keywords
        w, h, thick, length = nums[0], nums[1], nums[2], nums[3]
        if thick < min(w, h) * 0.4:
            area_mm2 = (w * h) - max(0.0, (w - 2.0 * thick) * (h - 2.0 * thick))
            vol_dm3 = (area_mm2 * length) / 1_000_000.0
            return round(vol_dm3 * density, 4), f"Hộp {w:g}x{h:g}x{thick:g}x{length:g}mm"

    # 4. Flat plate / flat bar / solid section (3 numbers: T x W x L)
    if len(nums) == 3:
        dims = sorted(nums)
        thick, width, length = dims[0], dims[1], dims[2]
        vol_dm3 = (thick * width * length) / 1_000_000.0
        return round(vol_dm3 * density, 4), f"Tấm/La {thick:g}x{width:g}x{length:g}mm"

    return None, "Quy cách đặc thù chưa tự quy đổi"


def calculate_bom_weight_delta(
    old_bom_items: List[Dict[str, Any]],
    new_bom_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Compare before/after BOM item lists and return unit/total mass delta (kg)."""
    old_map = {str(item.get("item_no", idx)): item for idx, item in enumerate(old_bom_items)}
    rows = []
    total_old_kg = 0.0
    total_new_kg = 0.0

    for idx, new_item in enumerate(new_bom_items):
        item_no = str(new_item.get("item_no", idx + 1))
        cells_new = new_item.get("cells", {})
        part_name = (cells_new.get("part_name", {}) or {}).get("text", new_item.get("part_name", f"Chi tiết {item_no}"))
        material = (cells_new.get("material", {}) or {}).get("text", new_item.get("material", "SS400"))
        spec_new = (cells_new.get("spec", {}) or {}).get("text", new_item.get("spec", ""))
        qty_new = _parse_qty((cells_new.get("qty", {}) or {}).get("text", new_item.get("qty", "1")))

        old_item = old_map.get(item_no, {})
        cells_old = old_item.get("cells", {})
        spec_old = (cells_old.get("spec", {}) or {}).get("text", old_item.get("spec", spec_new))
        qty_old = _parse_qty((cells_old.get("qty", {}) or {}).get("text", old_item.get("qty", str(qty_new))))

        w_old_unit, formula_old = parse_single_part_weight_kg(spec_old, material)
        w_new_unit, formula_new = parse_single_part_weight_kg(spec_new, material)

        row_old_kg = round((w_old_unit or 0.0) * qty_old, 3)
        row_new_kg = round((w_new_unit or 0.0) * qty_new, 3)
        delta_kg = round(row_new_kg - row_old_kg, 3)

        total_old_kg += row_old_kg
        total_new_kg += row_new_kg

        if spec_old != spec_new or qty_old != qty_new or abs(delta_kg) > 0.001:
            rows.append({
                "item_no": item_no,
                "part_name": part_name,
                "material": material,
                "spec_old": spec_old,
                "spec_new": spec_new,
                "qty_old": qty_old,
                "qty_new": qty_new,
                "weight_old_kg": row_old_kg,
                "weight_new_kg": row_new_kg,
                "delta_weight_kg": delta_kg,
                "formula": formula_new if w_new_unit is not None else formula_old,
            })

    return {
        "total_old_weight_kg": round(total_old_kg, 3),
        "total_new_weight_kg": round(total_new_kg, 3),
        "total_delta_weight_kg": round(total_new_kg - total_old_kg, 3),
        "changed_items": rows,
    }


def _extract_table_row_meta(source_dxf: Any) -> Dict[Tuple[str, int], Tuple[str, str, int]]:
    """Map (table_handle, cell_index) -> (item_no, material, qty) from DXF ACAD_TABLE rows."""
    meta: Dict[Tuple[str, int], Tuple[str, str, int]] = {}
    if not source_dxf:
        return meta
    try:
        from pathlib import Path
        import ezdxf
        from cad.table_data import table_cells
        p = Path(source_dxf)
        if not p.is_file():
            return meta
        tc = table_cells(p)
        doc = ezdxf.readfile(str(p))
        for handle, cells in tc.items():
            ent = doc.entitydb.get(handle)
            by_idx = {
                c["index"]: re.sub(r"\{|\}|\\[^;]+;", "", str(c.get("raw_text") or "")).replace("^J", "").strip()
                for c in cells
            }
            ncols = int(getattr(ent.dxf, "num_cols", 0) or 0) if ent is not None else 0
            # Find header row start/end dynamically when ezdxf omits num_cols on ACAD_TABLE
            hdr_start = None
            for idx in sorted(by_idx):
                if by_idx[idx].lower() in ("stt", "no", "no.", "item"):
                    hdr_start = idx
                    break
            if ncols <= 0 and hdr_start is not None:
                # Header continues until first row-index token (e.g. '1', '5', 'C1', 'P1') or right after 'Ghi chú'
                for j in range(hdr_start + 3, hdr_start + 16):
                    v = by_idx.get(j, "")
                    prev_v = by_idx.get(j - 1, "").lower()
                    if any(k in prev_v for k in ("ghi chú", "ghi chu", "notes", "remark")) or re.fullmatch(r"(?:[A-Za-z]{1,2})?\d{1,3}", v):
                        ncols = j - hdr_start
                        break
            if ncols <= 0:
                continue

            col_item = 0
            col_mat = None
            col_qty = None
            scan_start = hdr_start if hdr_start is not None else 0
            for idx in range(scan_start, scan_start + ncols):
                low = by_idx.get(idx, "").lower()
                col = idx % ncols
                if any(k in low for k in ("vật liệu", "vat lieu", "material")):
                    col_mat = col
                elif low in ("sl", "qty", "số lượng", "so luong") or "số lượng" in low:
                    col_qty = col
                elif low in ("stt", "no", "no.", "item"):
                    col_item = col
            if col_mat is None and ncols >= 5:
                col_mat = 3
            if col_qty is None and ncols >= 5:
                col_qty = 4

            for idx in by_idx:
                row_start = (idx // ncols) * ncols
                item_no = by_idx.get(row_start + col_item, "")
                mat = by_idx.get(row_start + col_mat, "") if col_mat is not None else ""
                qty_raw = by_idx.get(row_start + col_qty, "1") if col_qty is not None else "1"
                meta[(handle, idx)] = (item_no, mat, _parse_qty(qty_raw))
    except Exception:
        pass
    return meta


def calculate_bom_weight_delta_from_changes(
    change_items: List[Dict[str, Any]],
    source_dxf: Any = None,
) -> Dict[str, Any]:
    """Compute deduplicated BOM mass delta summary directly from detailed-changes items."""
    row_meta = _extract_table_row_meta(source_dxf) if source_dxf else {}
    old_items: List[Dict[str, Any]] = []
    new_items: List[Dict[str, Any]] = []
    seen_specs = set()

    for it in change_items:
        if it.get("category") != "bom":
            continue
        before = str(it.get("before") or "").strip()
        after = str(it.get("after") or "").strip()
        if not before or not after or before == after:
            continue
        # Deduplicate identical BOM part specs appearing in both sub-sheet and master BOM tables
        dedup_key = (before.lower(), after.lower())
        if dedup_key in seen_specs:
            continue
        seen_specs.add(dedup_key)

        leaf_ref = str(it.get("ref") or "").split("/")[-1]
        cidx = it.get("cell_index")
        item_no, mat, qty = row_meta.get((leaf_ref, cidx), (str(len(new_items) + 1), str(it.get("material_label") or "SS400"), 1))
        part_name = after.split(" - ")[0].strip() if " - " in after else (str(it.get("material_label") or "").split("|")[0].strip() or f"Chi tiết {item_no}")

        old_items.append({
            "item_no": item_no or str(len(old_items) + 1),
            "part_name": part_name,
            "material": mat or before,
            "spec": before,
            "qty": str(qty),
        })
        new_items.append({
            "item_no": item_no or str(len(new_items) + 1),
            "part_name": part_name,
            "material": mat or after,
            "spec": after,
            "qty": str(qty),
        })

    return calculate_bom_weight_delta(old_items, new_items)
