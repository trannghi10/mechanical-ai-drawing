"""Raster CAD & Scanned Drawing Vectorization Service.
Enables CAD Studio to ingest, read, and vectorize scanned mechanical drawings
from raster image formats (PNG, JPG, JPEG, BMP, WEBP) and scanned bitmap PDFs.
Converts scanned lines, arcs, circles, sheet frames, and OCR dimension texts into
a valid standard AutoCAD DXF vector file.
"""

import io
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import cv2
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
import numpy as np
from PIL import Image

LOG = logging.getLogger(__name__)

RASTER_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tif', '.tiff', '.pdf'}


def is_raster_file(filename: str) -> bool:
    """Returns True if the file is a raster image or PDF."""
    suffix = Path(filename).suffix.lower()
    return suffix in RASTER_EXTENSIONS


def load_image_from_stream(filename: str, stream: Any) -> np.ndarray:
    """Reads image bytes or extracts the first page of a scanned PDF into an OpenCV BGR image."""
    suffix = Path(filename).suffix.lower()
    
    # Read entire stream into bytes
    if hasattr(stream, 'read'):
        content = stream.read()
    else:
        content = stream

    if suffix == '.pdf':
        # Render PDF page to image using PyMuPDF (fitz) or pypdfium2
        try:
            import fitz
            doc = fitz.open(stream=content, filetype="pdf")
            if len(doc) > 0:
                page = doc[0]
                pix = page.get_pixmap(dpi=200)
                img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
        except Exception as e:
            LOG.warning("fitz PDF extraction failed: %s, trying pypdfium2", e)

        try:
            import pypdfium2
            pdf = pypdfium2.PdfDocument(content)
            if len(pdf) > 0:
                page = pdf[0]
                pil_image = page.render(scale=2.5).to_pil()
                return cv2.cvtColor(np.array(pil_image), cv2.COLOR_RGB2BGR)
        except Exception as e2:
            raise ValueError(f"Không thể giải mã file PDF scan: {e2}")

    # Standard image formats (JPG, PNG, BMP...)
    nparr = np.frombuffer(content, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Không thể đọc file ảnh: {filename}")
    return img


def vectorize_raster_to_dxf(
    img: np.ndarray,
    output_dxf_path: Union[str, Path],
    target_width_mm: float = 420.0,
    extract_ocr: bool = True,
) -> Dict[str, Any]:
    """Vectorizes scanned drawing image into lines, circles, polylines, and text in a new DXF file."""
    h_img, w_img = img.shape[:2]
    if w_img == 0 or h_img == 0:
        raise ValueError("Kích thước ảnh không hợp lệ")

    # Scaling factor from pixels to mm (assume A3 420mm wide by default)
    scale = target_width_mm / float(w_img)

    # 1. Image preprocessing
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    
    # Adaptive thresholding to extract black line drawings on white paper
    thresh = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 15, 5
    )

    # Remove small noise specks
    kernel = np.ones((2, 2), np.uint8)
    cleaned = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel)

    # 2. Setup DXF Document
    doc = ezdxf.new('R2010')
    msp = doc.modelspace()

    # Create layers
    doc.layers.new('NET_THAY', dxfattribs={'color': 7})   # Standard object lines
    doc.layers.new('NET_KHUNG', dxfattribs={'color': 3})  # Outer frame / title block
    doc.layers.new('KICH_THUOC', dxfattribs={'color': 1}) # Dimensions & Annotations

    lines_count = 0
    circles_count = 0
    polylines_count = 0
    text_count = 0

    # Coordinate transform: image top-left (0,0) to CAD bottom-left (0,0)
    def to_cad_pt(px: float, py: float) -> Tuple[float, float, float]:
        cad_x = round(px * scale, 3)
        cad_y = round((h_img - py) * scale, 3)
        return (cad_x, cad_y, 0.0)

    # 3. Detect Straight Lines using Probabilistic Hough Transform
    edges = cv2.Canny(gray, 50, 150, apertureSize=3)
    min_line_len = int(max(15, 0.02 * w_img))
    hough_lines = cv2.HoughLinesP(
        edges, 1, np.pi / 180, threshold=50, minLineLength=min_line_len, maxLineGap=10
    )

    if hough_lines is not None:
        for line in hough_lines:
            l_arr = np.array(line).flatten()
            if len(l_arr) < 4:
                continue
            x1, y1, x2, y2 = int(l_arr[0]), int(l_arr[1]), int(l_arr[2]), int(l_arr[3])
            # Ignore tiny noise segments
            if math.hypot(x2 - x1, y2 - y1) < 10:
                continue
            p1 = to_cad_pt(x1, y1)
            p2 = to_cad_pt(x2, y2)
            msp.add_line(p1, p2, dxfattribs={'layer': 'NET_THAY'})
            lines_count += 1

    # 4. Detect Circles and Holes using HoughCircles
    circles = cv2.HoughCircles(
        gray,
        cv2.HOUGH_GRADIENT,
        dp=1.2,
        minDist=20,
        param1=50,
        param2=30,
        minRadius=int(0.005 * w_img),
        maxRadius=int(0.15 * w_img),
    )

    if circles is not None:
        circles = np.uint16(np.around(circles))
        for c in circles[0, :]:
            cx, cy, r = c[0], c[1], c[2]
            center_cad = to_cad_pt(cx, cy)
            r_cad = round(r * scale, 3)
            msp.add_circle(center_cad, r_cad, dxfattribs={'layer': 'NET_THAY'})
            circles_count += 1

    # 5. Detect Sheet Border & Major Contours using Contours
    contours, _ = cv2.findContours(cleaned, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < (0.01 * w_img * h_img):
            continue  # Ignore tiny contours

        peri = cv2.arcLength(cnt, True)
        approx = cv2.approxPolyDP(cnt, 0.015 * peri, True)
        
        # If it's a large 4-point rectangle, it's likely the sheet frame or title border
        is_sheet_border = (len(approx) == 4 and area > (0.35 * w_img * h_img))
        target_layer = 'NET_KHUNG' if is_sheet_border else 'NET_THAY'

        pts_cad = [to_cad_pt(p[0][0], p[0][1]) for p in approx]
        if len(pts_cad) >= 3:
            pts_2d = [(p[0], p[1]) for p in pts_cad]
            msp.add_lwpolyline(pts_2d, close=True, dxfattribs={'layer': target_layer})
            polylines_count += 1

    # 6. Extract OCR Text (if pytesseract is available)
    if extract_ocr:
        try:
            import pytesseract
            # Detect text regions with bounding boxes
            data = pytesseract.image_to_data(gray, output_type=pytesseract.Output.DICT)
            n_boxes = len(data['text'])
            for i in range(n_boxes):
                word = str(data['text'][i]).strip()
                conf = int(data['conf'][i])
                if not word or conf < 40:
                    continue

                x, y, w, h = data['left'][i], data['top'][i], data['width'][i], data['height'][i]
                t_pos = to_cad_pt(x, y + h)
                t_height = round(max(2.5, h * scale * 0.9), 2)

                msp.add_text(
                    word,
                    dxfattribs={
                        'layer': 'KICH_THUOC',
                        'height': t_height,
                        'insert': t_pos,
                    }
                )
                text_count += 1
        except Exception as ocr_err:
            LOG.info("OCR detection skipped or pytesseract binary not set: %s", ocr_err)

    # 7. Add outer reference border if none detected
    if polylines_count == 0:
        p_bl = (0.0, 0.0)
        p_br = (round(w_img * scale, 3), 0.0)
        p_tr = (round(w_img * scale, 3), round(h_img * scale, 3))
        p_tl = (0.0, round(h_img * scale, 3))
        msp.add_lwpolyline([p_bl, p_br, p_tr, p_tl], close=True, dxfattribs={'layer': 'NET_KHUNG'})
        polylines_count += 1

    out_p = Path(output_dxf_path)
    doc.saveas(str(out_p))

    return {
        "success": True,
        "filename": out_p.name,
        "width_mm": round(w_img * scale, 2),
        "height_mm": round(h_img * scale, 2),
        "lines_count": lines_count,
        "circles_count": circles_count,
        "polylines_count": polylines_count,
        "text_count": text_count,
    }


def convert_scanned_file_to_dxf(filename: str, file_stream: Any, destination_dxf: Path) -> Dict[str, Any]:
    """Helper that converts an uploaded scanned image or PDF file to a valid DXF file."""
    img = load_image_from_stream(filename, file_stream)
    return vectorize_raster_to_dxf(img, destination_dxf)
