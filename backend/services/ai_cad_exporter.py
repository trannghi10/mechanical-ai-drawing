import json
import logging
from pathlib import Path
from typing import List, Dict, Any
import ezdxf
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)

logger = logging.getLogger(__name__)

STANDARD_LAYERS = {
    'AI_FEA_REPORT': 3,    # Green
    'AI_PROJECTION': 4,    # Cyan
    'AI_MECHANISM': 1,     # Red
    'AI_DETAIL': 6,        # Magenta
    'NOTES': 7,            # White
    'CALLOUT': 2,          # Yellow
    'CENTER': 1            # Red (centerlines)
}

def append_ai_entities_to_dxf(dxf_path: Path, ai_operations: List[Any]) -> List[Dict[str, Any]]:
    """Appends newly generated AI entities (Detail views, side projections, gears, threads, FEA tables)
    directly into the DXF modelspace using native AutoCAD entities."""
    if not ai_operations:
        return []

    try:
        doc = ezdxf.readfile(str(dxf_path))
        msp = doc.modelspace()
        
        # Ensure standard layers exist in the drawing
        existing_layers = {layer.dxf.name.upper() for layer in doc.layers}
        for l_name, l_color in STANDARD_LAYERS.items():
            if l_name not in existing_layers:
                doc.layers.add(name=l_name, color=l_color)

        applied_changes = []

        for op in ai_operations:
            after_val = getattr(op, 'after', '')
            if not after_val:
                continue

            try:
                data = json.loads(after_val) if isinstance(after_val, str) else after_val
            except Exception:
                # If after_val is plain string text
                continue

            ent_type = str(data.get('type', '')).upper()
            layer = str(data.get('layer', '0'))
            geo = data.get('geometry', {})

            if ent_type == 'LINE':
                start = geo.get('start', [0.0, 0.0, 0.0])
                end = geo.get('end', [0.0, 0.0, 0.0])
                attribs = {'layer': layer}
                line_type = data.get('line_type')
                if line_type:
                    attribs['linetype'] = line_type
                e = msp.add_line(start, end, dxfattribs=attribs)
                applied_changes.append({
                    'ref': getattr(op, 'ref', ''),
                    'action': getattr(op, 'action', 'append_geometry'),
                    'handle': str(e.dxf.handle)
                })

            elif ent_type == 'LWPOLYLINE':
                pts = geo.get('points', [])
                closed = bool(geo.get('closed', False))
                if pts:
                    clean_pts = [(p[0], p[1]) if len(p) >= 2 else p for p in pts]
                    e = msp.add_lwpolyline(clean_pts, close=closed, dxfattribs={'layer': layer})
                    applied_changes.append({
                        'ref': getattr(op, 'ref', ''),
                        'action': getattr(op, 'action', 'append_geometry'),
                        'handle': str(e.dxf.handle)
                    })

            elif ent_type == 'CIRCLE':
                center = geo.get('center', [0.0, 0.0, 0.0])
                radius = float(geo.get('radius', 10.0))
                attribs = {'layer': layer}
                line_type = data.get('line_type')
                if line_type:
                    attribs['linetype'] = line_type
                e = msp.add_circle(center, radius, dxfattribs=attribs)
                applied_changes.append({
                    'ref': getattr(op, 'ref', ''),
                    'action': getattr(op, 'action', 'append_geometry'),
                    'handle': str(e.dxf.handle)
                })

            elif ent_type == 'ARC':
                center = geo.get('center', [0.0, 0.0, 0.0])
                radius = float(geo.get('radius', 10.0))
                start_angle = float(geo.get('start_angle', 0.0))
                end_angle = float(geo.get('end_angle', 360.0))
                e = msp.add_arc(center, radius, start_angle, end_angle, dxfattribs={'layer': layer})
                applied_changes.append({
                    'ref': getattr(op, 'ref', ''),
                    'action': getattr(op, 'action', 'append_geometry'),
                    'handle': str(e.dxf.handle)
                })

            elif ent_type in ('MTEXT', 'TEXT'):
                txt = str(data.get('text', ''))
                pos = data.get('position', [0.0, 0.0, 0.0])
                ht = float(data.get('height', 3.5))
                mtext = msp.add_mtext(txt, dxfattribs={'layer': layer, 'char_height': ht})
                mtext.dxf.insert = pos
                applied_changes.append({
                    'ref': getattr(op, 'ref', ''),
                    'action': getattr(op, 'action', 'append_geometry'),
                    'handle': str(mtext.dxf.handle)
                })

        doc.save()
        logger.info(f"Successfully added {len(applied_changes)} AI CAD entities to {dxf_path}")
        return applied_changes

    except Exception as e:
        logger.error(f"Failed to append AI entities to DXF {dxf_path}: {e}", exc_info=True)
        return []

