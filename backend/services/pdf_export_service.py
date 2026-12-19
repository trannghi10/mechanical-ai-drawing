"""Vector PDF Export Service for Mechanical CAD Drawings.

Converts 2D CAD DWG/DXF models and revisions into high-precision,
vector-based PDF documents suitable for manufacturing, workshop printing,
and engineering archiving.
"""

import logging
from pathlib import Path
from typing import Optional
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
from ezdxf.addons.drawing import Frontend, RenderContext
from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy, ColorPolicy

LOG = logging.getLogger(__name__)


class PDFExportService:
    """Exports CAD DXF drawings to publication-grade Vector PDF documents."""

    @classmethod
    def export_dxf_to_pdf(
        cls,
        dxf_path: Path,
        output_pdf_path: Path,
        page_size: str = "A3",
        orientation: str = "auto"
    ) -> Path:
        """Converts a DXF drawing to a vector PDF with clean linework and title borders."""
        if not dxf_path.is_file():
            raise FileNotFoundError(f"Không tìm thấy file CAD nguồn: {dxf_path}")

        output_pdf_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            doc = ezdxf.readfile(str(dxf_path))
            msp = doc.modelspace()
            config = Configuration(
                background_policy=BackgroundPolicy.WHITE,
                color_policy=ColorPolicy.COLOR
            )
            ctx = RenderContext(doc)

            # High-performance SVG to Vector PDF path via PyMuPDF (fitz)
            try:
                import fitz
                from ezdxf.addons.drawing.svg import SVGBackend
                from ezdxf.addons.drawing.layout import Page

                backend = SVGBackend()
                Frontend(ctx, backend, config=config).draw_layout(msp, finalize=True)
                svg_data = backend.get_string(Page(0, 0))
                
                pdf_doc = fitz.open("svg", svg_data.encode("utf-8"))
                pdf_bytes = pdf_doc.convert_to_pdf()
                output_pdf_path.write_bytes(pdf_bytes)
                LOG.info(f"Đã xuất vector PDF siêu tốc (PyMuPDF): {output_pdf_path} ({len(pdf_bytes)} bytes)")
                return output_pdf_path
            except Exception as e_fitz:
                LOG.warning(f"PyMuPDF SVG fallback sang Matplotlib: {e_fitz}")

            # Fallback path via Matplotlib
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

            w_in, h_in = (16.54, 11.69) if page_size.upper() == "A3" else (11.69, 8.27)
            fig = plt.figure(figsize=(w_in, h_in), dpi=300)
            ax = fig.add_axes([0.02, 0.02, 0.96, 0.96])
            ax.set_aspect('equal', adjustable='datalim')
            ax.axis('off')

            out = MatplotlibBackend(ax)
            Frontend(ctx, out, config=config).draw_layout(msp, finalize=True)

            fig.savefig(
                str(output_pdf_path),
                format='pdf',
                dpi=300,
                facecolor='white',
                edgecolor='none'
            )
            plt.close(fig)

            LOG.info(f"Đã xuất bản vẽ vector PDF (Matplotlib): {output_pdf_path} ({output_pdf_path.stat().st_size} bytes)")
            return output_pdf_path

        except Exception as e:
            LOG.error(f"Lỗi khi xuất bản vẽ PDF từ {dxf_path}: {e}", exc_info=True)
            raise RuntimeError(f"Không thể xuất file PDF từ CAD: {e}")
