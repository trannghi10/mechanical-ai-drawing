"""
ERP & SAP Bill of Materials (BOM) Integration Gateway.

Exports CAD BOM data into standard ERP / SAP manufacturing structures:
1. SAP Material Master (Bảng MARA / MAKT):
   - Material Numbers, Descriptions, Material Types (ROH=Raw, HALB=Semi-finished, FERT=Finished).
   - Net weights and Base Units of Measure (EA, KG, M).
2. SAP Bill of Materials (Bảng STKO - Header & STPO - Items):
   - Item Category (L = Stock item), Component Number, Base Quantity, Scrap Factor.
3. Universal CSV & JSON data streams for Odoo, SAP S/4HANA, Bravo, and Microsoft Dynamics.
"""

import csv
import io
import json
import logging
from typing import Dict, Any, List, Optional

LOG = logging.getLogger(__name__)


class ERPIntegrationGateway:

    @classmethod
    def generate_sap_bom_structure(
        cls,
        document_id: str,
        parts: List[Dict[str, Any]],
        plant_code: str = "1000",
        bom_usage: str = "1"  # 1 = Production
    ) -> Dict[str, Any]:
        """
        Converts CAD drawing parts into formal SAP S/4HANA BOM tables (STKO, STPO, MARA, MAKT).
        """
        header_material = f"FERT_{document_id.replace(' ', '_')[:18]}"

        # 1. STKO - BOM Header
        stko_header = {
            "BOM_USAGE": bom_usage,
            "PLANT": plant_code,
            "MATERIAL": header_material,
            "BASE_QTY": 1.0,
            "BASE_UOM": "ST",  # Piece (Stück)
            "BOM_STATUS": "01", # Active / Released
            "VALID_FROM": "2026-11-17"
        }

        # 2. STPO - BOM Items & MARA/MAKT Material Master Records
        stpo_items = []
        mara_records = []
        makt_records = []

        for idx, p in enumerate(parts):
            pos_num = str((idx + 1) * 10).zfill(4)  # 0010, 0020, 0030...
            p_code = p.get("part_code") or f"MAT_{document_id[:6]}_{idx+1:03d}"
            p_name = p.get("part_name", f"Chi tiết {idx+1}")
            qty = float(p.get("quantity", 1.0))
            mat_type = "ROH" if any(w in p_name.lower() for w in ('thanh', 'tấm', 'ống', 'tôn')) else "HALB"
            unit_weight = float(p.get("unit_weight_kg", 1.0))

            # STPO row
            stpo_items.append({
                "ITEM_NO": pos_num,
                "ITEM_CAT": "L",  # Stock item
                "COMPONENT": p_code,
                "COMP_QTY": qty,
                "COMP_UOM": "ST",
                "SCRAP_PERCENT": 0.0,
                "SORT_STRING": f"STT_{idx+1}"
            })

            # MARA row (Material Master General Data)
            mara_records.append({
                "MATNR": p_code,
                "MTART": mat_type,
                "MEINS": "ST",
                "NTGEW": unit_weight,
                "GEWEI": "KGM",
                "BRGEW": round(unit_weight * 1.02, 3)
            })

            # MAKT row (Material Descriptions)
            makt_records.append({
                "MATNR": p_code,
                "SPRAS": "VI",
                "MAKTX": p_name[:40]
            })

        return {
            "status": "success",
            "document_id": document_id,
            "erp_system": "SAP S/4HANA / Universal ERP",
            "stko_header": stko_header,
            "stpo_items_count": len(stpo_items),
            "stpo_items": stpo_items,
            "mara_material_master": mara_records,
            "makt_descriptions": makt_records,
            "summary": f"Đã sinh cấu trúc SAP BOM ({stko_header['MATERIAL']}): Gồm {len(stpo_items)} định mức vật tư STPO và {len(mara_records)} bản ghi MARA/MAKT."
        }

    @classmethod
    def export_erp_csv(cls, sap_data: Dict[str, Any]) -> str:
        """
        Exports the SAP BOM into standard CSV string ready for import.
        """
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["BOM_HEADER", sap_data["stko_header"]["MATERIAL"], f"Plant:{sap_data['stko_header']['PLANT']}"])
        writer.writerow(["ITEM_NO", "COMPONENT_CODE", "DESCRIPTION", "QUANTITY", "UNIT", "NET_WEIGHT_KG", "MAT_TYPE"])

        items = sap_data.get("stpo_items", [])
        mara = {m["MATNR"]: m for m in sap_data.get("mara_material_master", [])}
        makt = {m["MATNR"]: m for m in sap_data.get("makt_descriptions", [])}

        for item in items:
            comp_code = item["COMPONENT"]
            desc = makt.get(comp_code, {}).get("MAKTX", "")
            wt = mara.get(comp_code, {}).get("NTGEW", 0.0)
            m_type = mara.get(comp_code, {}).get("MTART", "ROH")
            writer.writerow([
                item["ITEM_NO"],
                comp_code,
                desc,
                item["COMP_QTY"],
                item["COMP_UOM"],
                wt,
                m_type
            ])

        return out.getvalue()

