"""Centralized fault-tolerant DXF reader for CAD Studio.
Handles standard DXF, corrupted headers/entities, non-standard encodings (cp1258, utf-8, gbk, latin1),
binary DXFs, and missing tables by employing ezdxf.recover and multi-encoding decoding.
"""
from pathlib import Path
import logging
import tempfile
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)
import ezdxf.recover

LOG = logging.getLogger(__name__)

SUPPORTED_ENCODINGS = ('utf-8', 'utf-8-sig', 'cp1258', 'cp1252', 'latin1', 'gbk', 'shift_jis', 'cp936')


def safe_readfile(path: str | Path, audit: bool = True):
    """Load any DXF document reliably.
    
    1. Attempts standard ezdxf.readfile().
    2. If DXF structure/version/value error occurs, attempts ezdxf.recover.readfile().
    3. If encoding issues or syntax corruption occur, cleans bytes and tries multi-encoding recovery.
    """
    file_path = Path(path).resolve()
    if not file_path.exists():
        raise FileNotFoundError(f"File DXF không tồn tại: {file_path}")

    # Stage 1: Standard readfile
    try:
        doc = ezdxf.readfile(str(file_path))
        return doc
    except (ezdxf.DXFStructureError, ezdxf.DXFVersionError, ezdxf.DXFValueError, UnicodeDecodeError) as err:
        LOG.warning("Standard ezdxf.readfile failed on %s (%s); attempting ezdxf.recover", file_path.name, err)
    except Exception as err:
        LOG.warning("Unexpected error in ezdxf.readfile for %s (%s); trying recovery", file_path.name, err)

    # Stage 2: ezdxf.recover.readfile
    try:
        doc, auditor = ezdxf.recover.readfile(str(file_path))
        if auditor and auditor.has_errors:
            LOG.info("ezdxf.recover repaired %d error(s) in %s", len(auditor.errors), file_path.name)
        return doc
    except (UnicodeDecodeError, Exception) as rec_err:
        LOG.warning("ezdxf.recover failed on %s (%s); attempting encoding repair", file_path.name, rec_err)

    # Stage 3: Multi-encoding decode & sanitize
    raw_bytes = file_path.read_bytes()
    
    # Check if binary DXF
    if raw_bytes.startswith(b'AutoCAD Binary DXF'):
        try:
            # Temporary ASCII DXF conversion
            with tempfile.NamedTemporaryFile(suffix='.dxf', delete=False) as tmp:
                tmp_path = Path(tmp.name)
            doc = ezdxf.readfile(str(file_path))
            doc.saveas(str(tmp_path))
            doc_ascii = ezdxf.readfile(str(tmp_path))
            tmp_path.unlink(missing_ok=True)
            return doc_ascii
        except Exception as bin_err:
            LOG.error("Failed to convert binary DXF: %s", bin_err)

    decoded_text = None
    for enc in SUPPORTED_ENCODINGS:
        try:
            decoded_text = raw_bytes.decode(enc)
            LOG.info("Successfully decoded %s using encoding %s", file_path.name, enc)
            break
        except UnicodeDecodeError:
            continue

    if decoded_text is None:
        # Fallback with replacement characters
        decoded_text = raw_bytes.decode('utf-8', errors='replace')

    # Write cleaned UTF-8 DXF to temporary file and recover
    temp_dir = file_path.parent / '.recover_cache'
    temp_dir.mkdir(parents=True, exist_ok=True)
    temp_dxf = temp_dir / f"rec_{file_path.stem}.dxf"
    try:
        temp_dxf.write_text(decoded_text, encoding='utf-8')
        doc, auditor = ezdxf.recover.readfile(str(temp_dxf))
        return doc
    except Exception as final_err:
        LOG.error("Final recovery attempt failed on %s: %s", file_path.name, final_err)
        # Last ditch effort: basic readfile on temp
        return ezdxf.readfile(str(temp_dxf))
    finally:
        temp_dxf.unlink(missing_ok=True)
