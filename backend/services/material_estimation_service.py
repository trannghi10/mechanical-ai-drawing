"""
Mechanical Material Estimation & BOM Costing Service.

Provides comprehensive material takeoff, weight calculation, coating area calculation,
and production cost estimation for mechanical assemblies and sheet metal drawings.
"""

import math
import re
import json
import logging
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

LOG = logging.getLogger(__name__)

# Standard densities in kg/m^3
DENSITY_MAP: Dict[str, float] = {
    'sat': 7850.0,
    'thep': 7850.0,
    'steel': 7850.0,
    'ss400': 7850.0,
    'ct3': 7850.0,
    'c45': 7850.0,
    'q235': 7850.0,
    'carbon_steel': 7850.0,
    'inox': 7930.0,
    'sus304': 7930.0,
    'inox304': 7930.0,
    'stainless': 7930.0,
    'sus316': 7980.0,
    'nhom': 2700.0,
    'aluminum': 2700.0,
    'al6063': 2700.0,
    'al6061': 2700.0,
    'dong': 8500.0,
    'brass': 8500.0,
    'copper': 8940.0,
}
DEFAULT_DENSITY = 7850.0

# Standard baseline unit costs in VND
DEFAULT_RATES: Dict[str, float] = {
    'thep_ss400_per_kg': 22000.0,       # Thép tấm / thép hình SS400: ~22.000 đ/kg
    'inox_304_per_kg': 68000.0,         # Inox SUS304: ~68.000 đ/kg
    'nhom_6063_per_kg': 85000.0,        # Nhôm đùn / tấm 6063: ~85.000 đ/kg
    'dong_per_kg': 195000.0,            # Đồng thau: ~195.000 đ/kg
    'machining_per_kg': 8500.0,         # Chi phí cắt gọt, chấn CNC, hàn gò: ~8.500 đ/kg
    'powder_coating_per_m2': 65000.0,   # Sơn tĩnh điện bảo vệ: ~65.000 đ/m2
    'scrap_allowance_pct': 5.0,         # Hao hụt cắt gọt, phôi liệu: 5%
    'hardware_allowance_pct': 5.0,      # Chi phí vật tư phụ (que hàn, khí, ốc vít): 5%
    'usd_exchange_rate': 25400.0,       # Tỷ giá USD/VND
}


def clean_cad_text(s: str) -> str:
    """Strips AutoCAD MTEXT formatting tags, color commands and braces."""
    if not s:
        return ""
    # Strip \f...; or \C...; or \A...;
    s = re.sub(r'\\[A-Za-z0-9]+(?:\([^)]*\))?;?', '', s)
    s = s.replace('{', ' ').replace('}', ' ').replace('^J', ' ').replace('\\P', ' ')
    s = re.sub(r'\|[a-z0-9]+', '', s)
    s = ' '.join(s.split()).strip()
    return s


class MaterialEstimationService:

    @classmethod
    def resolve_density(cls, material_text: str) -> Tuple[float, str]:
        """Resolves material density and normalized name."""
        mat_norm = re.sub(r'[^a-zA-Z0-9\u00C0-\u024F\u1EA0-\u1EF9]+', '', material_text.lower())
        for k, d in DENSITY_MAP.items():
            if k in mat_norm:
                name = "Thép / Sắt (SS400)" if "sat" in k or "thep" in k or "ss400" in k else \
                       "Inox (SUS304)" if "inox" in k or "sus" in k else \
                       "Nhôm (Aluminium)" if "nhom" in k or "al" in k else "Kim loại"
                return d, name
        if "nhom" in mat_norm or "al" in mat_norm:
            return 2700.0, "Nhôm (Aluminium 6063)"
        if "inox" in mat_norm or "sus" in mat_norm:
            return 7930.0, "Inox (SUS304)"
        return DEFAULT_DENSITY, "Thép / Sắt (SS400)"

    @classmethod
    def parse_profile(cls, desc: str, mat_name: str) -> Dict[str, Any]:
        """
        Parses geometry profile: thickness, width, length, diameter, and surface area.
        """
        text = desc.lower()
        density, norm_mat = cls.resolve_density(mat_name or desc)

        # 1. Sheet metal / Plate: e.g. "sắt tấm 3x25x988mm" or "tấm 2x15x25x463mm" or "3x120x1066mm"
        # Match 4 dimensions (chân chấn côn 2x15x25x463)
        m4 = re.search(r'(\d+(?:[.,]\d+)?)\s*[xX*]\s*(\d+(?:[.,]\d+)?)\s*[xX*]\s*(\d+(?:[.,]\d+)?)\s*[xX*]\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', text)
        if m4:
            t = float(m4.group(1).replace(',', '.'))
            w1 = float(m4.group(2).replace(',', '.'))
            w2 = float(m4.group(3).replace(',', '.'))
            l = float(m4.group(4).replace(',', '.'))
            w_avg = (w1 + w2) / 2.0
            vol_m3 = (t * w_avg * l) * 1e-9
            area_m2 = 2.0 * ((w_avg * l) + (w_avg * t) + (l * t)) * 1e-6
            return {
                "category": "Sắt tấm chấn định hình",
                "spec": f"Tấm {t:g}x{w1:g}~{w2:g}x{l:g} mm",
                "thickness_mm": t, "width_mm": w_avg, "length_mm": l,
                "volume_m3": vol_m3, "surface_area_m2": area_m2,
                "density": density, "material": norm_mat
            }

        # Match 3 dimensions: t x w x l (e.g. 3x25x988mm, 12x12x983mm)
        m3 = re.search(r'(\d+(?:[.,]\d+)?)\s*[xX*]\s*(\d+(?:[.,]\d+)?)\s*[xX*]\s*(\d+(?:[.,]\d+)?)\s*(?:mm)?', text)
        if m3:
            d1 = float(m3.group(1).replace(',', '.'))
            d2 = float(m3.group(2).replace(',', '.'))
            d3 = float(m3.group(3).replace(',', '.'))
            is_square_bar = ("vuông" in text or "dac" in text or "đặc" in text or (d1 == d2 and d1 > 8))
            is_box = ("hộp" in text or "hop" in text or "box" in text)
            
            if is_box:
                t_wall = 1.4
                vol_m3 = (d1 * d2 - max(0.0, (d1 - 2*t_wall)*(d2 - 2*t_wall))) * d3 * 1e-9
                area_m2 = 2.0 * (d1 + d2) * d3 * 1e-6
                cat = "Thép hộp"
                spec = f"Hộp {d1:g}x{d2:g}x{t_wall:g} L={d3:g} mm"
            elif is_square_bar:
                vol_m3 = (d1 * d2 * d3) * 1e-9
                area_m2 = 2.0 * (d1 + d2) * d3 * 1e-6
                cat = "Thép vuông đặc"
                spec = f"Vuông đặc {d1:g}x{d2:g} L={d3:g} mm"
            else:
                vol_m3 = (d1 * d2 * d3) * 1e-9
                area_m2 = 2.0 * ((d1 * d2) + (d1 * d3) + (d2 * d3)) * 1e-6
                cat = "Sắt la / Thép tấm phẳng"
                spec = f"La {d1:g}x{d2:g}x{d3:g} mm"

            return {
                "category": cat, "spec": spec,
                "thickness_mm": d1, "width_mm": d2, "length_mm": d3,
                "volume_m3": vol_m3, "surface_area_m2": area_m2,
                "density": density, "material": norm_mat
            }

        # 2. Circular hoop / rolled ring: e.g. "phi 1038" or "D1067x40mm"
        m_ring = re.search(r'(?:phi|d|ø)\s*(\d+(?:[.,]\d+)?)(?:\s*[xX*]\s*(\d+(?:[.,]\d+)?))?', text)
        if m_ring:
            dia = float(m_ring.group(1).replace(',', '.'))
            h_or_w = float(m_ring.group(2).replace(',', '.')) if m_ring.group(2) else 30.0
            circumference = math.pi * dia
            if "nhôm" in text or "nhom" in text:
                # Extruded aluminum profile ~ 1.8 kg/m
                vol_m3 = (circumference * 1e-3) * (0.00067)  # standard profile area
                area_m2 = (circumference * h_or_w * 2.0) * 1e-6
                cat = "Nhôm đùn định hình"
                spec = f"Vành nhôm Ø{dia:g} (Bản rộng {h_or_w:g}mm)"
            else:
                # Rolled flat bar ring: 3mm x 25mm x circumference
                t_ring = 3.0
                vol_m3 = (t_ring * h_or_w * circumference) * 1e-9
                area_m2 = 2.0 * (h_or_w * circumference) * 1e-6
                cat = "Vành la tròn uốn"
                spec = f"Vành uốn tròn Ø{dia:g} (La {t_ring:g}x{h_or_w:g})"

            return {
                "category": cat, "spec": spec,
                "diameter_mm": dia, "width_mm": h_or_w, "length_mm": round(circumference, 1),
                "volume_m3": vol_m3, "surface_area_m2": area_m2,
                "density": density, "material": norm_mat
            }

        # 3. Round tube / Pipe: e.g. "ống phi 25x1.5x800"
        m_tube = re.search(r'(?:ống|ong|phi|ø)\s*(\d+(?:[.,]\d+)?)\s*[xX*]\s*(\d+(?:[.,]\d+)?)(?:\s*[xX*Ll=]\s*(\d+(?:[.,]\d+)?))?', text)
        if m_tube:
            od = float(m_tube.group(1).replace(',', '.'))
            t = float(m_tube.group(2).replace(',', '.'))
            l = float(m_tube.group(3).replace(',', '.')) if m_tube.group(3) else 800.0
            cross_area = math.pi * ((od / 2)**2 - max(0.0, (od / 2 - t))**2)
            vol_m3 = (cross_area * l) * 1e-9
            area_m2 = (math.pi * od * l) * 1e-6
            return {
                "category": "Thép ống tròn",
                "spec": f"Ống Ø{od:g}x{t:g} L={l:g} mm",
                "outer_dia_mm": od, "thickness_mm": t, "length_mm": l,
                "volume_m3": vol_m3, "surface_area_m2": area_m2,
                "density": density, "material": norm_mat
            }

        # 4. Small parts / Bas đế / Foot pad / Fasteners
        m_disk = re.search(r'(\d+(?:[.,]\d+)?)\s*[xX*]\s*(?:d|phi|ø)\s*(\d+(?:[.,]\d+)?)', text)
        if m_disk:
            t = float(m_disk.group(1).replace(',', '.'))
            d = float(m_disk.group(2).replace(',', '.'))
            vol_m3 = (math.pi * (d/2)**2 * t) * 1e-9
            area_m2 = (2.0 * math.pi * (d/2)**2 + math.pi * d * t) * 1e-6
            return {
                "category": "Bas / Bản mã tròn",
                "spec": f"Bản mã tròn t={t:g} Ø{d:g} mm",
                "thickness_mm": t, "diameter_mm": d,
                "volume_m3": vol_m3, "surface_area_m2": area_m2,
                "density": density, "material": norm_mat
            }

        # Fallback general part
        vol_m3 = 0.0001
        area_m2 = 0.02
        return {
            "category": "Cấu kiện gia công",
            "spec": desc[:50],
            "volume_m3": vol_m3, "surface_area_m2": area_m2,
            "density": density, "material": norm_mat
        }

    @classmethod
    def extract_bom_from_dxf_or_catalog(
        cls,
        document_id: str,
        revision_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Extracts verified BOM items directly from CAD ACAD_TABLE entities,
        falling back to part-graph-v1.json or catalog.json.
        """
        items: List[Dict[str, Any]] = []
        from backend.services.catalog_service import source_dxf
        doc_folder = Path("storage/documents") / document_id
        
        # Determine DXF source: revision modified.dxf or converted original.dxf
        if revision_id:
            from backend.services.revision_service import safe_id
            dxf_file = doc_folder / "revisions" / safe_id(revision_id) / "modified.dxf"
            if not dxf_file.is_file():
                dxf_file = source_dxf(document_id)
        else:
            dxf_file = source_dxf(document_id)

        # 1. Try reading ACAD_TABLEs in DXF
        if dxf_file.is_file():
            try:
                import ezdxf
                doc = ezdxf.readfile(str(dxf_file))
                # Search for tables with BOM headers
                tables = list(doc.modelspace().query('ACAD_TABLE'))
                for t in tables:
                    blk_name = getattr(t.dxf, 'geometry', None)
                    if not blk_name or blk_name not in doc.blocks:
                        continue
                    blk = doc.blocks[blk_name]
                    texts = [
                        (e.dxf.insert.x, e.dxf.insert.y, e.text if e.dxftype() == 'MTEXT' else e.dxf.text)
                        for e in blk if e.dxftype() in ('TEXT', 'MTEXT')
                    ]
                    # Check if table contains BOM keywords
                    all_text_flat = " ".join(txt[2] for txt in texts)
                    if not any(k in all_text_flat.upper() for k in ('BẢNG KÊ', 'STT', 'VẬT TƯ', 'VẬT LIỆU', 'MÃ HÀNG')):
                        continue

                    # Group texts by Y coordinate into table rows
                    rows: Dict[float, List[Tuple[float, str]]] = {}
                    for x, y, val in texts:
                        clean_v = clean_cad_text(val)
                        if not clean_v or clean_v.upper() in ('BẢNG KÊ VẬT TƯ', 'STT', 'MÃ HÀNG', 'VẬT TƯ', 'VẬT LIỆU', 'SL', 'GHI CHÚ'):
                            continue
                        matched_y = None
                        for ry in rows:
                            if abs(ry - y) < 18.0:
                                matched_y = ry
                                break
                        if matched_y is None:
                            matched_y = y
                            rows[matched_y] = []
                        rows[matched_y].append((x, clean_v))

                    for ry in sorted(rows.keys(), reverse=True):
                        cols = sorted(rows[ry], key=lambda c: c[0])
                        vals = [c[1] for c in cols if c[1]]
                        if len(vals) >= 4:
                            stt = vals[0]
                            code = vals[1] if len(vals) >= 5 else ""
                            desc = vals[2] if len(vals) >= 5 else vals[1]
                            mat = vals[3] if len(vals) >= 5 else vals[2]
                            qty_str = vals[4] if len(vals) >= 5 else vals[3]
                            try:
                                qty = int(re.search(r'\d+', qty_str).group(0))
                            except Exception:
                                qty = 1

                            # Avoid duplicate assemblies in BOM items
                            if not any(it['stt'] == stt and it['code'] == code for it in items):
                                items.append({
                                    "stt": stt,
                                    "code": code,
                                    "name": desc,
                                    "material": mat,
                                    "quantity": qty
                                })
            except Exception as e:
                LOG.warning("Failed to extract BOM from DXF tables: %s", e)

        # 2. Fallback to part-graph-v1.json if DXF tables were incomplete
        if len(items) < 3:
            pg_file = doc_folder / "part-graph-v1.json"
            if pg_file.is_file():
                try:
                    pg_data = json.loads(pg_file.read_text(encoding='utf-8'))
                    nodes = pg_data.get('nodes', [])
                    for node in nodes:
                        occs = node.get('bom_occurrences', [])
                        if occs:
                            occ = occs[0]
                            stt = str(occ.get('part_number', ''))
                            desc = clean_cad_text(occ.get('description', ''))
                            mat = occ.get('material', 'Sắt')
                            code = str(node.get('code') or node.get('id') or '')
                            qty = 1
                            if not any(it['stt'] == stt and it['code'] == code for it in items):
                                items.append({
                                    "stt": stt,
                                    "code": code,
                                    "name": desc,
                                    "material": mat,
                                    "quantity": qty
                                })
                except Exception as e:
                    LOG.warning("Failed to extract BOM from part-graph: %s", e)

        # Sort items by numeric STT or alphanumeric
        def _sort_key(it):
            s = str(it.get('stt', '999'))
            m = re.search(r'\d+', s)
            return int(m.group(0)) if m else 999
        items.sort(key=_sort_key)
        return items

    @classmethod
    def calculate_material_estimation(
        cls,
        document_id: str,
        revision_id: Optional[str] = None,
        overrides: Optional[Dict[str, float]] = None
    ) -> Dict[str, Any]:
        """
        Calculates complete material takeoff, mass properties, coating area,
        and total cost estimation for the CAD document / revision.
        """
        rates = dict(DEFAULT_RATES)
        if overrides:
            rates.update(overrides)

        raw_items = cls.extract_bom_from_dxf_or_catalog(document_id, revision_id)

        processed_items: List[Dict[str, Any]] = []
        total_net_weight_kg = 0.0
        total_surface_area_m2 = 0.0
        total_parts_qty = 0
        total_material_cost_vnd = 0.0

        for item in raw_items:
            stt = item['stt']
            code = item['code']
            name = item['name']
            raw_mat = item['material']
            qty = max(1, int(item.get('quantity', 1)))

            prof = cls.parse_profile(name, raw_mat)
            vol_m3 = prof['volume_m3']
            area_m2 = prof['surface_area_m2']
            density = prof['density']
            mat_name = prof['material']

            # Unit weight (kg) & total weight
            unit_weight_kg = round(vol_m3 * density, 3)
            # Ensure reasonable minimum weight for stamped parts
            if unit_weight_kg <= 0.001:
                unit_weight_kg = 0.15
            total_weight_kg = round(unit_weight_kg * qty, 3)

            # Surface area (m2) for painting / powder coating
            unit_area_m2 = round(area_m2, 4)
            total_area_m2 = round(unit_area_m2 * qty, 4)

            # Resolve unit price per kg based on material
            if "nhôm" in mat_name.lower() or "al" in mat_name.lower():
                unit_price_per_kg = rates['nhom_6063_per_kg']
            elif "inox" in mat_name.lower() or "sus" in mat_name.lower():
                unit_price_per_kg = rates['inox_304_per_kg']
            elif "đồng" in mat_name.lower():
                unit_price_per_kg = rates['dong_per_kg']
            else:
                unit_price_per_kg = rates['thep_ss400_per_kg']

            material_cost = round(total_weight_kg * unit_price_per_kg)

            total_net_weight_kg += total_weight_kg
            total_surface_area_m2 += total_area_m2
            total_parts_qty += qty
            total_material_cost_vnd += material_cost

            processed_items.append({
                "stt": stt,
                "code": code,
                "name": name,
                "category": prof['category'],
                "spec": prof['spec'],
                "material": mat_name,
                "quantity": qty,
                "unit": "Cái" if qty > 1 else "Bộ",
                "unit_weight_kg": unit_weight_kg,
                "total_weight_kg": total_weight_kg,
                "unit_surface_area_m2": unit_area_m2,
                "total_surface_area_m2": total_area_m2,
                "unit_price_per_kg": unit_price_per_kg,
                "material_cost_vnd": material_cost
            })

        # Calculate production cost components
        scrap_pct = rates['scrap_allowance_pct']
        hardware_pct = rates['hardware_allowance_pct']

        # Gross raw material weight including cutting kerf & scrap
        total_gross_weight_kg = round(total_net_weight_kg * (1.0 + scrap_pct / 100.0), 2)
        total_net_weight_kg = round(total_net_weight_kg, 2)
        total_surface_area_m2 = round(total_surface_area_m2, 2)

        scrap_cost_vnd = round(total_material_cost_vnd * (scrap_pct / 100.0))
        machining_cost_vnd = round(total_gross_weight_kg * rates['machining_per_kg'])
        coating_cost_vnd = round(total_surface_area_m2 * rates['powder_coating_per_m2'])
        hardware_cost_vnd = round(total_material_cost_vnd * (hardware_pct / 100.0))

        grand_total_vnd = round(
            total_material_cost_vnd +
            scrap_cost_vnd +
            machining_cost_vnd +
            coating_cost_vnd +
            hardware_cost_vnd
        )
        grand_total_usd = round(grand_total_vnd / rates['usd_exchange_rate'], 2)

        return {
            "document_id": document_id,
            "revision_id": revision_id,
            "summary": {
                "total_net_weight_kg": total_net_weight_kg,
                "total_gross_weight_kg": total_gross_weight_kg,
                "scrap_allowance_pct": scrap_pct,
                "total_surface_area_m2": total_surface_area_m2,
                "total_parts_qty": total_parts_qty,
                "total_items_count": len(processed_items),
                "total_material_cost_vnd": total_material_cost_vnd,
                "scrap_cost_vnd": scrap_cost_vnd,
                "machining_cost_vnd": machining_cost_vnd,
                "coating_cost_vnd": coating_cost_vnd,
                "hardware_cost_vnd": hardware_cost_vnd,
                "grand_total_vnd": grand_total_vnd,
                "grand_total_usd": grand_total_usd,
                "formatted_total_vnd": f"{grand_total_vnd:,.0f} VNĐ",
                "formatted_total_usd": f"${grand_total_usd:,.2f} USD"
            },
            "cost_breakdown_pct": {
                "material": round((total_material_cost_vnd / max(1, grand_total_vnd)) * 100, 1),
                "machining_and_welding": round((machining_cost_vnd / max(1, grand_total_vnd)) * 100, 1),
                "coating": round((coating_cost_vnd / max(1, grand_total_vnd)) * 100, 1),
                "scrap_and_hardware": round(((scrap_cost_vnd + hardware_cost_vnd) / max(1, grand_total_vnd)) * 100, 1)
            },
            "rates_applied": rates,
            "items": processed_items
        }

    @classmethod
    def export_estimation_csv(cls, estimation: Dict[str, Any]) -> str:
        """Generates standard UTF-8 CSV with BOM and pricing for export/ERP."""
        lines = [
            "BẢNG DỰ TOÁN NGUYÊN VẬT LIỆU & CHI PHÍ SẢN XUẤT CƠ KHÍ",
            f"Mã bản vẽ: {estimation.get('document_id', '')}",
            f"Tổng khối lượng tịnh: {estimation['summary']['total_net_weight_kg']} kg | Tổng diện tích sơn: {estimation['summary']['total_surface_area_m2']} m2",
            f"TỔNG GIÁ THÀNH DỰ TOÁN: {estimation['summary']['formatted_total_vnd']} ({estimation['summary']['formatted_total_usd']})",
            "",
            "STT,Mã Hàng,Tên Chi Tiết / Quy Cách,Chủng Loại,Vật Liệu,Số Lượng,ĐVT,Khối Lượng Đơn (kg),Tổng Khối Lượng (kg),Diện Tích Sơn (m2),Đơn Giá (VNĐ/kg),Thành Tiền (VNĐ)"
        ]

        for it in estimation.get('items', []):
            name_escaped = f'"{it["name"]}"' if ',' in it['name'] else it['name']
            spec_escaped = f'"{it["spec"]}"' if ',' in it['spec'] else it['spec']
            lines.append(
                f"{it['stt']},{it['code']},{name_escaped},{it['category']},{it['material']},"
                f"{it['quantity']},{it['unit']},{it['unit_weight_kg']},{it['total_weight_kg']},"
                f"{it['total_surface_area_m2']},{it['unit_price_per_kg']:,.0f},{it['material_cost_vnd']:,.0f}"
            )

        lines.extend([
            "",
            f"Chi phí nguyên vật liệu chính,,{estimation['summary']['total_material_cost_vnd']:,.0f} VNĐ",
            f"Chi phí hao hụt phôi ({estimation['summary']['scrap_allowance_pct']}%),,{estimation['summary']['scrap_cost_vnd']:,.0f} VNĐ",
            f"Chi phí cắt chấn CNC & hàn gò,,{estimation['summary']['machining_cost_vnd']:,.0f} VNĐ",
            f"Chi phí sơn tĩnh điện bề mặt,,{estimation['summary']['coating_cost_vnd']:,.0f} VNĐ",
            f"Chi phí vật tư phụ & phụ kiện,,{estimation['summary']['hardware_cost_vnd']:,.0f} VNĐ",
            f"TỔNG CỘNG DỰ TOÁN SẢN XUẤT,,{estimation['summary']['grand_total_vnd']:,.0f} VNĐ"
        ])

        return "\n".join(lines)

