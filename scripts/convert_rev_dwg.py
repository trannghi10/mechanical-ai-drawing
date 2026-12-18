import os, sys, shutil, glob
sys.path.insert(0, os.path.abspath('.'))
from pathlib import Path
from cad.converter import converter_path, DWGConverter

doc_id = '9.1.00911(HW-09-042L-PBL)-ver03'
revs = sorted([p for p in glob.glob(f'storage/documents/{doc_id}/revisions/*') if os.path.exists(os.path.join(p, 'modified.dxf'))], key=os.path.getmtime, reverse=True)
if not revs:
    print("No revisions found!")
    exit(1)

rev_dir = Path(revs[0])
print(f"Latest revision directory: {rev_dir}")
export_dir = rev_dir / 'export'
export_dir.mkdir(parents=True, exist_ok=True)

c_path = converter_path()
print(f"ODA converter path: {c_path}")
if not c_path:
    print("ODAFileConverter not found!")
    exit(1)

try:
    from cad.dimensions import ensure_all_quadrant_rim_dimensions
    from cad.edit_engine import digest
    import json
    ensure_all_quadrant_rim_dimensions(rev_dir / 'modified.dxf')
    rev_json_p = rev_dir / 'revision.json'
    if rev_json_p.exists():
        r_data = json.loads(rev_json_p.read_text(encoding='utf-8'))
        r_data.setdefault('validation', {})['output_hash'] = digest(rev_dir / 'modified.dxf')
        rev_json_p.write_text(json.dumps(r_data, indent=2, ensure_ascii=False), encoding='utf-8')
    print("Ensured all 3 quadrant rim dimensions and synchronized hash successfully!")
except Exception as ex:
    print(f"Warning ensuring rim dimensions: {ex}")

conv = DWGConverter(c_path)
temp_in = rev_dir / 'temp_oda_in'
temp_in.mkdir(parents=True, exist_ok=True)
shutil.copy2(rev_dir / 'modified.dxf', temp_in / 'modified.dxf')

print(f"Converting DXF to DWG from {temp_in} to {export_dir}...")
out = conv.convert_dxf_to_dwg(str(temp_in), str(export_dir))
print(f"Conversion result: {out}")

shutil.rmtree(temp_in, ignore_errors=True)

dwg_file = export_dir / 'modified.dwg'
print(f"Exported DWG: {dwg_file} exists={dwg_file.exists()} size={dwg_file.stat().st_size if dwg_file.exists() else 0}")

if dwg_file.exists():
    shutil.copy2(dwg_file, 'modified.dwg')
    shutil.copy2(rev_dir / 'modified.dxf', 'modified.dxf')
    print("Updated root modified.dwg and modified.dxf successfully!")
