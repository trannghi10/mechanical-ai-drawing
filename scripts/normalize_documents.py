"""Áp dụng chuẩn hoá kích thước giả cho tài liệu ĐÃ tải lên trước khi có tính năng (tài liệu mới tự chuẩn hoá khi tải lên).

    python scripts/normalize_documents.py VW252-02-0142 VW252-02-0500 ...   (không đối số: quét mọi tài liệu)
Sau khi chuẩn hoá, gọi server dựng lại phần AI hiểu bản vẽ (--server, mặc định http://127.0.0.1:8765).
"""
import argparse
import json
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("documents", nargs="*")
    ap.add_argument("--server", default="http://127.0.0.1:8765")
    ap.add_argument("--force", action="store_true", help="khôi phục file gốc của người dùng rồi chuẩn hoá lại")
    args = ap.parse_args()
    from backend.services import catalog_service as storage
    from backend.services.pseudo_dimension_service import report

    docs = args.documents or [p.name for p in (ROOT / "storage" / "documents").iterdir() if p.is_dir()]
    for doc_id in docs:
        folder = storage.folder(doc_id)
        if args.force and report(folder):
            import shutil
            if (folder / "original-source.dwg").is_file():
                shutil.copy2(folder / "original-source.dwg", folder / "original.dwg")
            st = storage.read_status(doc_id)
            dxf = folder / st.get("dxf", "converted/original.dxf")
            if dxf.with_name("original-source.dxf").is_file():
                shutil.copy2(dxf.with_name("original-source.dxf"), dxf)
            (folder / "normalization.json").unlink()
        if report(folder):
            print(f"{doc_id}: đã chuẩn hoá trước đó")
            continue
        src = folder / "original.dwg"
        if not src.is_file():
            src = folder / "original.dxf"
        if not src.is_file():
            print(f"{doc_id}: không có file gốc")
            continue
        storage.process(doc_id, src)
        rep = report(folder)
        if not rep:
            print(f"{doc_id}: không cần chuẩn hoá")
            continue
        print(f"{doc_id}: dựng lại {rep['dimensions']} kích thước ({rep['layouts']})")
        try:
            req = urllib.request.Request(f"{args.server}/documents/{doc_id}/understanding?force=true", method="POST")
            with urllib.request.urlopen(req, timeout=60) as r:
                print("   AI đọc lại bản vẽ:", json.loads(r.read().decode("utf-8")).get("status"))
        except Exception as err:
            print("   chưa gọi được server:", err)


if __name__ == "__main__":
    main()
