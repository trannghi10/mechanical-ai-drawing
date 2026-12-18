"""Patches for ezdxf rendering to prevent black masks and faint/blurry lines."""
import re
import math
import threading
from ezdxf.addons.drawing import mtext_complex, frontend, svg, recorder
from ezdxf.addons.drawing.backend import BackendProperties
from ezdxf.npshapes import NumpyPoints2d
from ezdxf.math import Vec2, Vec3, Matrix44
from ezdxf.path import Path as EzdxfPath

# This version belongs to rendered images, never to sheet detection or CAD data.
# All persistent SVG caches must include it so old black masks or faint hairline renders cannot survive
# a renderer fix, a source re-import or a change of the selected crop.
RENDER_VERSION = 19

_RENDER_STATE = threading.local()


def _darken_for_white_bg(hex_color: str, *, is_fill: bool = False) -> str:
    h = hex_color.lstrip('#')
    if len(h) != 6:
        return hex_color
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return hex_color
    # Preserve pure/intentional white fills (e.g. wipeouts, MTEXT background masks)
    is_achromatic_white = (r >= 245 and g >= 245 and b >= 245)
    if is_fill and is_achromatic_white:
        return hex_color
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    if lum > 130:
        target = 85.0 if max(r, g, b) - min(r, g, b) > 40 else 45.0
        factor = target / max(lum, 1.0)
        r = int(max(0, min(255, r * factor)))
        g = int(max(0, min(255, g * factor)))
        b = int(max(0, min(255, b * factor)))
        return f'#{r:02x}{g:02x}{b:02x}'
    return hex_color


def render_cache_key(source, scope):
    import hashlib, json
    from cad.edit_engine import digest
    value = [RENDER_VERSION, digest(source), scope]
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf8')).hexdigest()[:24]


def enhance_svg_stroke_weights(content: str) -> str:
    """Keep CAD strokes crisp without blooming under zoom and keep bright CAD colors readable on white."""
    if not content or '<style>' not in content:
        return content

    def repl(m):
        cls_name = m.group(1)
        body = m.group(2)
        if 'vector-effect' in body:
            return m.group(0)
        is_fill_only = 'stroke: none' in body
        body = re.sub(
            r'#([0-9a-fA-F]{6})',
            lambda cm: _darken_for_white_bg('#' + cm.group(1), is_fill=is_fill_only),
            body,
        )
        if not is_fill_only:
            sw_match = re.search(r'stroke-width:\s*(\d+)(?:\s*;|\s*$)', body)
            if sw_match:
                old_w = int(sw_match.group(1))
                # Ensure strokes are clear, solid and crisp without being hairline thin
                px = max(1.65, min(3.20, 1.65 + max(0, old_w - 220) / 180.0))
                body = re.sub(
                    r'stroke-width:\s*\d+',
                    f'stroke-width: {px:.2f}px; vector-effect: non-scaling-stroke; stroke-linecap: round; stroke-linejoin: round',
                    body,
                )
        return f'<style>.{cls_name} {{{body}}}</style>'

    out_svg = re.sub(r'<style>\.([A-Za-z0-9_]+)\s*\{([^}]+)\}</style>', repl, content)
    # Chuẩn hóa các ký hiệu AutoCAD / Unicode hay lỗi font (? / ô vuông) trong SVG xem trước
    def _clean_svg_text_node(tm):
        txt = tm.group(1)
        txt = (
            txt.replace('%%C', 'Ø').replace('%%c', 'Ø')
            .replace('%%D', '°').replace('%%d', '°')
            .replace('%%P', '±').replace('%%p', '±')
            .replace('∅', 'Ø').replace('\u2205', 'Ø')
        )
        return f'>{txt}</text>'

    out_svg = re.sub(r'>([^<]+)</text>', _clean_svg_text_node, out_svg)
    return out_svg


def cached_svg(path_or_key, render, document_id: str = '', sheet_or_item_id: str = ''):
    """Retrieve SVG from SQL database cache or render and save to SQL cache. Avoids littering disk with SVG files."""
    from pathlib import Path
    key = Path(path_or_key).stem if isinstance(path_or_key, (str, Path)) else str(path_or_key)

    # 1. Try SQL cache first
    try:
        from backend.services.database_service import get_svg_cache, set_svg_cache
        cached = get_svg_cache(key)
        if cached:
            return cached
    except Exception:
        get_svg_cache = None
        set_svg_cache = None

    # 2. Check disk if existing file is present (migrate to SQL and remove from disk)
    if isinstance(path_or_key, (str, Path)):
        p = Path(path_or_key)
        if p.is_file() and p.stat().st_size > 50:
            try:
                disk_content = p.read_text(encoding='utf8')
                if set_svg_cache:
                    set_svg_cache(key, disk_content, document_id, sheet_or_item_id)
                try: p.unlink(missing_ok=True)
                except Exception: pass
                return disk_content
            except Exception:
                pass

    # 3. Render fresh SVG
    content = render()
    content = enhance_svg_stroke_weights(content)

    # 4. Save to SQL cache (never to disk)
    if set_svg_cache:
        try:
            set_svg_cache(key, content, document_id, sheet_or_item_id)
        except Exception:
            pass

    return content


# Idempotent patching functions
def apply_renderer_fixes():
    # 1. Patch MText background mask with clean white fill
    if not getattr(mtext_complex.ColumnBackgroundRenderer, '_is_patched_bg', False):
        def patched_column_bg_render(self, left, bottom, right, top, m=None):
            offset = self.offset
            vertices = list(mtext_complex.corner_vertices(
                left - offset, bottom - offset, right + offset, top + offset, m
            ))
            if self.bg_properties is not None:
                stage = self.backend
                while hasattr(stage, '_pipeline'):
                    stage = stage._pipeline
                while hasattr(stage, 'next_stage'):
                    stage = stage.next_stage
                out_backend = getattr(stage, 'backend', stage)
                
                white_prop = BackendProperties(
                    color='#ffffff',
                    lineweight=self.bg_properties.lineweight,
                    layer=self.bg_properties.layer,
                    pen=self.bg_properties.pen,
                    handle=''
                )
                try:
                    out_backend.draw_filled_polygon(NumpyPoints2d([Vec2(v) for v in vertices]), white_prop)
                except Exception:
                    pass
            if self.has_text_frame:
                self._render_outline(vertices)

        mtext_complex.ColumnBackgroundRenderer.render = patched_column_bg_render
        mtext_complex.ColumnBackgroundRenderer._is_patched_bg = True

    # 2. Patch OLE2FRAME to avoid solid black rectangles
    if not getattr(frontend.UniversalFrontend, '_is_patched_ole2', False):
        frontend.UniversalFrontend.draw_ole2frame_entity = lambda self, entity, properties: None
        frontend.UniversalFrontend._is_patched_ole2 = True

    # 3. Soften SOLID / dense-fallback HATCH and large SOLID entities so CAD details never black out
    if not getattr(frontend.UniversalFrontend, '_is_patched_soft_hatch', False):
        orig_draw_hatch = frontend.UniversalFrontend.draw_hatch_entity
        orig_draw_solid = frontend.UniversalFrontend.draw_solid_entity

        def patched_draw_hatch_entity(self, entity, properties, *, loops=None):
            prev = getattr(_RENDER_STATE, 'hatch_alpha', None)
            _RENDER_STATE.hatch_alpha = '38'
            try:
                return orig_draw_hatch(self, entity, properties, loops=loops)
            finally:
                _RENDER_STATE.hatch_alpha = prev

        def patched_draw_solid_entity(self, entity, properties):
            prev = getattr(_RENDER_STATE, 'hatch_alpha', None)
            soften = False
            if entity.dxftype() in ('SOLID', 'TRACE'):
                try:
                    pts = list(entity.wcs_vertices(close=False))
                    if len(pts) >= 3:
                        xs = [float(p.x) for p in pts]
                        ys = [float(p.y) for p in pts]
                        diag_sq = (max(xs) - min(xs)) ** 2 + (max(ys) - min(ys)) ** 2
                        if diag_sq > 144.0:
                            soften = True
                except Exception:
                    pass
            _RENDER_STATE.hatch_alpha = '38' if soften else prev
            try:
                return orig_draw_solid(self, entity, properties)
            finally:
                _RENDER_STATE.hatch_alpha = prev

        frontend.UniversalFrontend.draw_hatch_entity = patched_draw_hatch_entity
        frontend.UniversalFrontend.draw_solid_entity = patched_draw_solid_entity
        frontend.UniversalFrontend._is_patched_soft_hatch = True

    if not getattr(recorder.Recorder, '_is_patched_soft_fill', False):
        orig_rec_filled_paths = recorder.Recorder.draw_filled_paths
        orig_rec_filled_polygon = recorder.Recorder.draw_filled_polygon

        def _with_soft_fill_props(properties):
            alpha = getattr(_RENDER_STATE, 'hatch_alpha', None)
            if not alpha or not isinstance(properties.color, str) or not properties.color.startswith('#'):
                return properties, None
            soft = BackendProperties(
                color=properties.color[:7] + alpha,
                lineweight=properties.lineweight,
                layer=properties.layer,
                pen=properties.pen,
                handle=properties.handle,
            )
            outline = BackendProperties(
                color=properties.color[:7],
                lineweight=max(0.08, min(0.25, float(properties.lineweight or 0.13))),
                layer=properties.layer,
                pen=properties.pen,
                handle=properties.handle,
            )
            return soft, outline

        def patched_rec_draw_filled_paths(self, paths, properties):
            paths_list = tuple(paths)
            if not paths_list:
                return
            if not isinstance(self, svg.SVGBackend):
                return orig_rec_filled_paths(self, paths_list, properties)
            soft, outline = _with_soft_fill_props(properties)
            orig_rec_filled_paths(self, paths_list, soft)
            if outline is not None:
                for p in paths_list:
                    try:
                        self.draw_path(p, outline)
                    except Exception:
                        pass

        def patched_rec_draw_filled_polygon(self, points, properties):
            if not isinstance(self, svg.SVGBackend):
                return orig_rec_filled_polygon(self, points, properties)
            soft, outline = _with_soft_fill_props(properties)
            orig_rec_filled_polygon(self, points, soft)
            if outline is not None:
                try:
                    verts = list(points.vertices())
                    if len(verts) >= 2:
                        for i in range(len(verts)):
                            self.draw_line(verts[i], verts[(i + 1) % len(verts)], outline)
                except Exception:
                    pass

        recorder.Recorder.draw_filled_paths = patched_rec_draw_filled_paths
        recorder.Recorder.draw_filled_polygon = patched_rec_draw_filled_polygon
        recorder.Recorder._is_patched_soft_fill = True

    # 4. Patch SVGRenderBackend stroke width proportionally (220..560) before CSS non-scaling enhancement
    if not getattr(svg.SVGRenderBackend, '_is_patched_stroke', False):
        def patched_resolve_stroke_width(self, width: float) -> int:
            try:
                return self._stroke_width_cache[width]
            except KeyError:
                pass
            scale = getattr(self.settings, 'output_coordinate_space', 1000000) / 1000000.0
            w_clamped = max(0.05, min(0.8, float(width)))
            sw = int((220 + (w_clamped - 0.05) * 900) * scale)
            self._stroke_width_cache[width] = sw
            return sw

        svg.SVGRenderBackend.resolve_stroke_width = patched_resolve_stroke_width
        svg.SVGRenderBackend._is_patched_stroke = True

    # 4. Patch SVGRenderBackend __init__ with shape-rendering
    if not getattr(svg.SVGRenderBackend, '_is_patched_init', False):
        orig_svg_init = svg.SVGRenderBackend.__init__
        def patched_svg_render_backend_init(self, page, settings):
            orig_svg_init(self, page, settings)
            if hasattr(self, 'entities') and self.entities is not None:
                self.entities.set("shape-rendering", "geometricPrecision")

        svg.SVGRenderBackend.__init__ = patched_svg_render_backend_init
        svg.SVGRenderBackend._is_patched_init = True

    # 5. Patch MText style width_factor propagation so narrow CAD styles
    #    (e.g. SLDTEXTSTYLE3 width=0.65) inherit the style's width factor when
    #    no explicit inline \W...; formatting is present.
    #    DO NOT compound multiply cell.width or Matrix44 scale, as ezdxf's font
    #    engine already applies width_factor to glyph advance and text geometry.
    def _get_mtext_style_width(mtext_entity) -> float:
        try:
            doc = getattr(mtext_entity, 'doc', None)
            style_name = getattr(mtext_entity.dxf, 'style', 'Standard')
            if doc and style_name in doc.styles:
                w = float(getattr(doc.styles.get(style_name).dxf, 'width', 1.0) or 1.0)
                if 0.1 <= w <= 5.0:
                    return w
        except Exception:
            pass
        return 1.0

    if not getattr(mtext_complex.AbstractMTextRenderer, '_is_patched_width_factor', False):
        orig_make_ctx = mtext_complex.AbstractMTextRenderer.make_mtext_context
        def patched_make_mtext_context(self, mtext):
            ctx = orig_make_ctx(self, mtext)
            raw = getattr(mtext.dxf, 'text', '')
            if r'\W' in raw or r'\w' in raw:
                return ctx
            wf = _get_mtext_style_width(mtext)
            if not math.isclose(wf, 1.0, rel_tol=1e-4):
                ctx.width_factor = wf
            return ctx

        mtext_complex.AbstractMTextRenderer.make_mtext_context = patched_make_mtext_context
        mtext_complex.AbstractMTextRenderer._is_patched_width_factor = True

    # 6. Support DXF TOLERANCE (GD&T FeatureControlFrame) so GD&T frames/datums never vanish from SVG
    if not getattr(frontend.UniversalFrontend, '_is_patched_tolerance', False):
        _GDT_GLYPHS = {
            'a': '∠', 'b': '⊥', 'c': '▱', 'd': '⌓', 'e': '○', 'f': '∥',
            'g': '⌭', 'h': '↗', 'i': '⌯', 'j': '⌖', 'k': '⌒', 'l': 'Ⓛ',
            'm': 'Ⓜ', 'n': 'Ø', 'p': 'Ⓟ', 'r': '◎', 's': 'Ⓢ', 't': '⌰',
            'u': '⌒',
        }

        def _decode_tolerance_cell(raw_cell: str) -> str:
            def _sub_gdt(m):
                inner = m.group(1)
                return ''.join(_GDT_GLYPHS.get(ch.lower(), ch) for ch in inner)

            s = re.sub(r'\{\\F[^;]*gdt[^;]*;([^}]*)\}', _sub_gdt, raw_cell, flags=re.IGNORECASE)
            s = re.sub(r'\\[AaCcFfHhQqTtWw][^;]*;', '', s)
            s = (
                s.replace('%%C', 'Ø').replace('%%c', 'Ø')
                .replace('%%P', '±').replace('%%p', '±')
                .replace('%%D', '°').replace('%%d', '°')
                .replace(r'\U+2205', 'Ø').replace(r'\U+00B1', '±').replace(r'\U+00B0', '°')
                .replace('{', '').replace('}', '')
            )
            return s.strip()

        def _draw_tolerance_entity(self, entity, properties):
            try:
                ins = Vec3(getattr(entity.dxf, 'insert', (0.0, 0.0, 0.0)))
                xdir_raw = getattr(entity.dxf, 'x_direction', None)
                xdir = Vec3(xdir_raw) if xdir_raw is not None else Vec3(1.0, 0.0, 0.0)
                if xdir.magnitude < 1e-6:
                    xdir = Vec3(1.0, 0.0, 0.0)
                else:
                    xdir = xdir.normalize()
                angle = math.atan2(xdir.y, xdir.x)

                doc = getattr(entity, 'doc', None)
                ds_name = getattr(entity.dxf, 'dimstyle', 'Standard')
                dimtxt, dimscale = 2.5, 1.0
                if doc and ds_name in doc.dimstyles:
                    ds = doc.dimstyles.get(ds_name)
                    dimtxt = float(getattr(ds.dxf, 'dimtxt', 2.5) or 2.5)
                    dimscale = float(getattr(ds.dxf, 'dimscale', 1.0) or 1.0)
                cap_h = max(1.6, min(18.0, dimtxt * max(0.5, dimscale)))
                row_h = cap_h * 2.0
                pad_x = cap_h * 0.65

                raw_content = str(getattr(entity.dxf, 'content', '') or '')
                rows_raw = [r for r in raw_content.split('^J') if r is not None]
                if not rows_raw:
                    rows_raw = ['']

                parsed_rows = []
                for r_raw in rows_raw:
                    raw_cells = r_raw.split('%%v')
                    cells = [_decode_tolerance_cell(c) for c in raw_cells]
                    while len(cells) > 1 and cells[-1] == '':
                        cells.pop()
                    while len(cells) > 1 and cells[0] == '':
                        cells.pop(0)
                    non_empty = [c for c in cells if c]
                    if non_empty:
                        parsed_rows.append(non_empty)
                if not parsed_rows:
                    parsed_rows = [['?']]

                rot_m = Matrix44.z_rotate(angle)
                y_cursor = 0.0
                for row_cells in parsed_rows:
                    x_cursor = 0.0
                    cell_widths = [max(row_h, len(c) * cap_h * 0.72 + 2.0 * pad_x) for c in row_cells]
                    total_w = sum(cell_widths)

                    def _to_world(lx: float, ly: float) -> Vec3:
                        v = rot_m.transform(Vec3(lx, ly, 0.0))
                        return Vec3(ins.x + v.x, ins.y + v.y, ins.z)

                    box_pts = [
                        _to_world(0.0, y_cursor - row_h * 0.5),
                        _to_world(total_w, y_cursor - row_h * 0.5),
                        _to_world(total_w, y_cursor + row_h * 0.5),
                        _to_world(0.0, y_cursor + row_h * 0.5),
                    ]
                    frame_path = EzdxfPath(box_pts[0])
                    for bp in box_pts[1:]:
                        frame_path.line_to(bp)
                    frame_path.close()
                    self.pipeline.draw_path(frame_path, properties)

                    for idx, (ctext, cw) in enumerate(zip(row_cells, cell_widths)):
                        if idx > 0:
                            div_p = EzdxfPath(_to_world(x_cursor, y_cursor - row_h * 0.5))
                            div_p.line_to(_to_world(x_cursor, y_cursor + row_h * 0.5))
                            self.pipeline.draw_path(div_p, properties)
                        tx_pos = _to_world(x_cursor + pad_x, y_cursor - cap_h * 0.45)
                        from ezdxf.entities import Text as _EzdxfText
                        v_txt = _EzdxfText.new(dxfattribs={
                            'text': ctext,
                            'insert': (tx_pos.x, tx_pos.y, tx_pos.z),
                            'height': cap_h,
                            'rotation': math.degrees(angle),
                        }, doc=doc)
                        self.draw_text_entity_2d(v_txt, properties)
                        x_cursor += cw

                    y_cursor -= row_h
            except Exception:
                pass

        orig_build_dispatch = frontend.UniversalFrontend._build_dispatch_table

        def patched_build_dispatch_table(self):
            table = orig_build_dispatch(self)
            table['TOLERANCE'] = lambda ent, props: _draw_tolerance_entity(self, ent, props)
            return table

        frontend.UniversalFrontend._build_dispatch_table = patched_build_dispatch_table
        frontend.UniversalFrontend._is_patched_tolerance = True


# Apply automatically on import
apply_renderer_fixes()

