import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import ezdxf, shutil, os, math
from matplotlib.patches import Arc, Polygon

doc = ezdxf.readfile('modified.dxf')
msp = doc.modelspace()
cx, cy = -50464.6726, 56132.0768

fig, ax = plt.subplots(figsize=(10, 10), dpi=150, facecolor='#1e1e1e')
ax.set_facecolor('#1e1e1e')

# Draw circles near center
for c in msp.query('CIRCLE'):
    d = math.hypot(c.dxf.center.x - cx, c.dxf.center.y - cy)
    if d < 10.0:
        col = 'red' if c.dxf.layer.upper() == 'CENTER' else 'white'
        ls = '--' if c.dxf.layer.upper() == 'CENTER' else '-'
        circle = plt.Circle((c.dxf.center.x, c.dxf.center.y), c.dxf.radius, color=col, fill=False, linestyle=ls, linewidth=1.2)
        ax.add_patch(circle)
    elif abs(d - 415.0) < 10.0 and c.dxf.radius in (2.5, 5.0, 6.0):
        # Bolt holes
        ang = math.degrees(math.atan2(c.dxf.center.y - cy, c.dxf.center.x - cx)) % 360
        if -5 <= ang <= 95:
            circle = plt.Circle((c.dxf.center.x, c.dxf.center.y), c.dxf.radius, color='white', fill=False, linewidth=1.0)
            ax.add_patch(circle)

# Draw lines in Q1
for l in msp.query('LINE'):
    sx, sy = l.dxf.start.x, l.dxf.start.y
    ex, ey = l.dxf.end.x, l.dxf.end.y
    if min(sx, ex) >= cx - 50 and min(sy, ey) >= cy - 50:
        if max(sx, ex) <= cx + 600 and max(sy, ey) <= cy + 600:
            col = 'cyan' if l.dxf.layer.upper() in ('HIDDEN', 'CENTER') else 'white'
            ls = '--' if l.dxf.layer.upper() in ('HIDDEN', 'CENTER') else '-'
            ax.plot([sx, ex], [sy, ey], color=col, linestyle=ls, linewidth=0.8)

# Draw ALL DIMENSIONS in Q1 (including native ARC_DIMENSION)
for d in msp.query('DIMENSION ARC_DIMENSION'):
    dp = d.dxf.defpoint
    if math.hypot(dp.x - cx, dp.y - cy) > 800.0:
        continue
    blk_name = getattr(d.dxf, 'geometry', None)
    if not blk_name or blk_name not in doc.blocks:
        continue
    blk = doc.blocks[blk_name]
    for ent in blk:
        if ent.dxftype() == 'LINE':
            ax.plot([ent.dxf.start.x, ent.dxf.end.x], [ent.dxf.start.y, ent.dxf.end.y], color='#00ff00', linewidth=1.0)
        elif ent.dxftype() == 'ARC':
            r = ent.dxf.radius
            sa = ent.dxf.start_angle
            ea = ent.dxf.end_angle
            arc_patch = Arc((ent.dxf.center.x, ent.dxf.center.y), 2*r, 2*r, angle=0, theta1=sa, theta2=ea, color='#00ff00', linewidth=1.2)
            ax.add_patch(arc_patch)
        elif ent.dxftype() == 'SOLID':
            pts = [(ent.dxf.vtx0.x, ent.dxf.vtx0.y), (ent.dxf.vtx1.x, ent.dxf.vtx1.y), (ent.dxf.vtx2.x, ent.dxf.vtx2.y)]
            poly = Polygon(pts, color='#00ff00')
            ax.add_patch(poly)
        elif ent.dxftype() == 'INSERT':
            # Arrowhead insert (e.g. _CLOSEDFILLED)
            ins_pt = (ent.dxf.insert.x, ent.dxf.insert.y)
            rot = ent.dxf.rotation
            scale = getattr(ent.dxf, 'xscale', 10.0)
            rad_r = math.radians(rot)
            # Arrow triangle tip at ins_pt, base pointing backwards along rot
            tip = ins_pt
            back = (tip[0] - scale * math.cos(rad_r), tip[1] - scale * math.sin(rad_r))
            perp = (-math.sin(rad_r) * scale * 0.164, math.cos(rad_r) * scale * 0.164)
            b1 = (back[0] + perp[0], back[1] + perp[1])
            b2 = (back[0] - perp[0], back[1] - perp[1])
            poly = Polygon([tip, b1, b2], color='#00ff00')
            ax.add_patch(poly)
        elif ent.dxftype() in ('MTEXT', 'TEXT'):
            raw = ent.dxf.text.replace(r'\A1;', '')
            has_arc_sym = r'\U+2312' in raw or '⌒' in raw
            clean_t = raw.replace(r'\U+2312', '').replace('⌒', '').strip()
            ins = ent.dxf.insert
            rot = getattr(ent.dxf, 'rotation', 0.0)
            ax.text(ins.x, ins.y, clean_t, color='#00ff00', fontsize=9, rotation=rot, ha='center', va='center', weight='bold')
            if has_arc_sym:
                rad_rot = math.radians(rot)
                nx, ny = -math.sin(rad_rot), math.cos(rad_rot)
                arc_cx = ins.x + 4.5 * nx
                arc_cy = ins.y + 4.5 * ny
                top_arc = Arc((arc_cx, arc_cy), 8, 4, angle=rot, theta1=20, theta2=160, color='#00ff00', linewidth=1.2)
                ax.add_patch(top_arc)

ax.set_xlim(cx - 30, cx + 560)
ax.set_ylim(cy - 30, cy + 560)
ax.set_aspect('equal')
ax.axis('off')

out_path = 'scratch/modified_q1_highres.png'
os.makedirs('scratch', exist_ok=True)
fig.savefig(out_path, bbox_inches='tight', pad_inches=0.05, facecolor='#1e1e1e')
plt.close(fig)
print('Saved', out_path)

art_dir = r'C:\Users\nghi.tran\.gemini\antigravity\brain\32862b4b-c9dc-4d44-b2fd-984d01bf113c'
shutil.copy2(out_path, os.path.join(art_dir, 'modified_q1_all_3_dims.png'))
shutil.copy2(out_path, os.path.join(art_dir, 'modified_q1_verified.png'))
print('Copied to artifacts successfully!')
