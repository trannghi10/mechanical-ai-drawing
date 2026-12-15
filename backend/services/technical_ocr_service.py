"""
Technical Drawing OCR & Engineering Symbol Extractor Service.

Extracts mechanical engineering symbols, dimensions, and title block text
from raster images, sketches, and scanned blueprints:
1. Technical Dimension Parsing: Ø (diameter), R (radius), M (metric thread), C (chamfer), ± (tolerances).
2. Title Block Metadata Extraction: Drawing Title, Part Number, Material, Scale, Engineer name.
3. Maps recognized text into AutoCAD TEXT and MTEXT entities with coordinates and rotation angles.
"""

import re
import logging
from typing import Dict, Any, List, Optional, Tuple

LOG = logging.getLogger(__name__)

# Common mechanical engineering text regex patterns
TECHNICAL_PATTERNS = [
    (r'[øØ]\s*(\d+(?:[.,]\d+)?)', 'diameter', 'Ø{val}'),
    (r'[rR]\s*(\d+(?:[.,]\d+)?)', 'radius', 'R{val}'),
    (r'[mM]\s*(\d+(?:[.,]\d+)?)(?:\s*[xX]\s*(\d+(?:[.,]\d+)?))?', 'thread', 'M{val}'),
    (r'[cC]\s*(\d+(?:[.,]\d+)?)\s*(?:[xX*°]\s*45[°deg]*)?', 'chamfer', 'C{val}x45°'),
    (r'(\d+(?:[.,]\d+)?)\s*±\s*(\d+(?:[.,]\d+)?)', 'tolerance', '{val1}±{val2}'),
    (r'(ss400|sus304|inox\s*304|al\s*6061|q235|ct3)', 'material', '{val}'),
    (r'(tỷ\s*lệ|ty\s*le|scale)\s*[:=]?\s*(\d+:\d+)', 'scale', 'Tỷ lệ: {val}'),
    (r'(bản\s*vẽ|ban\s*ve|drawing)\s*[:=]?\s*([\w\s\-().]+)', 'title', '{val}'),
]


class TechnicalOCREngine:

    @classmethod
    def extract_technical_text_from_string(cls, raw_ocr_text: str) -> Dict[str, Any]:
        """
        Parses raw text stream (from vision/OCR) into structured mechanical CAD annotations.
        """
        dimensions = []
        materials = []
        metadata = {}
        lines = [ln.strip() for ln in raw_ocr_text.splitlines() if ln.strip()]

        for line in lines:
            # Check for dimensions
            for pat, kind, fmt in TECHNICAL_PATTERNS:
                m = re.search(pat, line, re.IGNORECASE)
                if m:
                    if kind == 'diameter':
                        val = float(m.group(1).replace(',', '.'))
                        dimensions.append({"type": "diameter", "value": val, "formatted": f"Ø{val:g}", "raw": m.group(0)})
                    elif kind == 'radius':
                        val = float(m.group(1).replace(',', '.'))
                        dimensions.append({"type": "radius", "value": val, "formatted": f"R{val:g}", "raw": m.group(0)})
                    elif kind == 'thread':
                        val = float(m.group(1).replace(',', '.'))
                        pitch = float(m.group(2).replace(',', '.')) if m.group(2) else None
                        txt = f"M{val:g}x{pitch:g}" if pitch else f"M{val:g}"
                        dimensions.append({"type": "thread", "nominal_dia": val, "pitch": pitch, "formatted": txt, "raw": m.group(0)})
                    elif kind == 'chamfer':
                        val = float(m.group(1).replace(',', '.'))
                        dimensions.append({"type": "chamfer", "value": val, "formatted": f"C{val:g}x45°", "raw": m.group(0)})
                    elif kind == 'material':
                        mat_str = m.group(1).upper()
                        materials.append(mat_str)
                    elif kind == 'scale':
                        metadata['scale'] = m.group(2)
                    elif kind == 'title':
                        metadata['title'] = m.group(2).strip()

        return {
            "status": "success",
            "extracted_dimensions_count": len(dimensions),
            "dimensions": dimensions,
            "materials": list(set(materials)),
            "metadata": metadata,
            "summary": f"Trích xuất thành công {len(dimensions)} kích thước kỹ thuật, {len(materials)} mác vật liệu."
        }

    @classmethod
    def enhance_scanned_dxf_with_ocr(
        cls,
        dxf_path: str,
        detected_texts: List[Dict[str, Any]]
    ) -> int:
        """
        Injects recognized technical text entities directly into the generated AutoCAD DXF file.
        """
        import ezdxf
        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()
        count = 0

        # Ensure text layer exists
        if "TEXT_OCR" not in doc.layers:
            doc.layers.add("TEXT_OCR", color=7)  # White/Black text

        for item in detected_texts:
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            x = float(item.get("x", 50.0))
            y = float(item.get("y", 50.0))
            height = float(item.get("height", 3.5))

            msp.add_text(
                text,
                dxfattribs={
                    "layer": "TEXT_OCR",
                    "height": height,
                    "insert": (x, y)
                }
            )
            count += 1

        doc.saveas(dxf_path)
        return count

