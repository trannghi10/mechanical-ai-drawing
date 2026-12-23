"""Tự kiểm tra khả năng sửa bản vẽ mà không cần người dạy từng chỗ.

Với mỗi bản vẽ đã được AI quan sát: tự sinh yêu cầu sửa theo tên đặc trưng ("đổi 2.5 thành 3 ở độ dày tấm đế"),
ưu tiên các đặc trưng mà CÙNG giá trị còn xuất hiện ở đặc trưng khác (chỗ dễ đổi nhầm nhất), chạy toàn bộ quy trình
lập kế hoạch + sửa, rồi để AI tự rà soát (revision_review_service). In ra các lỗi tìm được.

Dùng:  python scripts/self_test_edits.py M05-05-0061 [--cases 4] [--offline]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _cases(und: dict, limit: int) -> list:
    by_group = defaultdict(list)
    for d in und.get("dimensions") or []:
        if d.get("feature") and d.get("group") and d.get("kind") != "angle":  # sửa góc chưa hỗ trợ
            by_group[(d["group"], d["feature"])].append(d)
    value_feats = defaultdict(set)
    for (g, f), ds in by_group.items():
        value_feats[round(float(ds[0]["value"]), 2)].add(f)
    out, seen_feat = [], set()
    # Ưu tiên: giá trị bị dùng chung bởi nhiều đặc trưng (dễ nhầm), đặc trưng xuất hiện ở nhiều hình chiếu
    ranked = sorted(by_group.items(), key=lambda kv: (-len(value_feats[round(float(kv[1][0]["value"]), 2)]), -len(kv[1])))
    for (g, feat), ds in ranked:
        old = round(float(ds[0]["value"]), 2)
        if feat in seen_feat or old <= 0 or len(ds) < 2:
            continue
        new = round(old + (0.5 if old < 10 else 1.0), 2)
        out.append({"feature": feat, "old": old, "new": new, "count": len(ds),
                    "request": f"đổi {old:g} thành {new:g} ở {feat}"})
        seen_feat.add(feat)
        if len(out) >= limit:
            break
    return out


def _http(method: str, url: str, body: dict | None = None, timeout: int = 900) -> dict:
    import urllib.request

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _run_via_server(server: str, doc_id: str, request: str) -> dict:
    from urllib.parse import quote

    base = f"{server.rstrip('/')}/documents/{quote(doc_id)}"
    job = _http("POST", f"{base}/planning-jobs", {"ids": [], "request": request, "whole_document": True,
                                                  "author_name": "AI tự kiểm tra"})
    deadline = time.time() + 900
    while job.get("status") in ("queued", "running") and time.time() < deadline:
        time.sleep(3)
        job = _http("GET", f"{base}/planning-jobs/{job['id']}")
    if job.get("status") != "ready" or not job.get("plan_id"):
        raise RuntimeError(f"Lập kế hoạch: {job.get('status')} — {job.get('message')}")
    return _http("POST", f"{base}/change-plans/{job['plan_id']}/apply",
                 {"confirmed_dependencies": [], "author_name": "AI tự kiểm tra"})


SELF_TEST_AUTHOR = "AI tự kiểm tra"


def _prune_self_test_revisions(folder: Path, keep: int) -> None:
    """Mỗi bản sửa thử là cả một bộ DWG/DXF (vài trăm MB): chỉ giữ `keep` bản gần nhất, không đụng bản của người dùng
    và không xoá bản nào đang làm nền cho bản sửa khác."""
    import shutil
    revs, bases = [], set()
    for rj in (folder / "revisions").glob("*/revision.json"):
        try:
            j = json.loads(rj.read_text(encoding="utf-8"))
        except Exception:
            continue
        if j.get("base_revision_id"):
            bases.add(str(j["base_revision_id"]))
        if j.get("author_name") == SELF_TEST_AUTHOR:
            revs.append((rj.stat().st_mtime, rj.parent))
    revs.sort(reverse=True)
    for _, d in revs[keep:]:
        if d.name not in bases:
            shutil.rmtree(d, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("document_id")
    ap.add_argument("--cases", type=int, default=4)
    ap.add_argument("--offline", action="store_true", help="không gọi Gemini khi lập kế hoạch")
    ap.add_argument("--request", action="append", help="chạy yêu cầu tự viết thay vì tự sinh")
    ap.add_argument("--server", default="http://127.0.0.1:8765",
                    help="chạy qua server web y như người dùng bấm (mặc định); '' = gọi thẳng trong tiến trình")
    ap.add_argument("--keep", type=int, default=8,
                    help="số bản sửa thử gần nhất của AI giữ lại cho mỗi bản vẽ (bản cũ hơn tự xoá để ổ đĩa không đầy)")
    args = ap.parse_args()
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=True, encoding="utf-8-sig")
    except Exception:
        pass
    if args.offline:
        os.environ["AI_OFFLINE"] = "1"

    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot
    from backend.services.drawing_understanding_service import ready_understanding
    from backend.services.revision_review_service import review_revision
    from backend.services.revision_service import apply_plan

    doc_id = args.document_id
    und = ready_understanding(doc_id)
    if not und and not args.request:
        print("Bản vẽ chưa được AI quan sát xong; mở bản vẽ trên web trước.")
        return 2
    cases = [{"request": r} for r in args.request] if args.request else _cases(und, args.cases)
    report = []
    for c in cases:
        t = time.time()
        row = dict(c)
        try:
            if args.server:
                rev = _run_via_server(args.server, doc_id, c["request"])
            else:
                plan = plan_autonomous_zero_shot(document_id=doc_id, targets=storage.load_fresh_sheets(doc_id),
                                                 request_text=c["request"])
                if not plan:
                    raise RuntimeError("Bộ lập kế hoạch tự động không tạo được kế hoạch")
                storage.write_json(storage.folder(doc_id) / "change-plans" / f"{plan['id']}.json", plan)
                rev = apply_plan(doc_id, plan["id"], confirmed_dependencies=None, author_name=SELF_TEST_AUTHOR)
            row["revision"] = rev.get("id")
            review = review_revision(doc_id, rev["id"])
            row["ok"] = review["ok"]
            row["changed"] = review.get("changed_count")
            row["issues"] = review["issues"]
        except Exception as err:
            row["ok"] = False
            row["issues"] = [{"kind": "loi_chay", "text": f"{type(err).__name__}: {err}"}]
        row["seconds"] = round(time.time() - t)
        report.append(row)
        print(("OK  " if row["ok"] else "LỖI"), row["request"], f"({row['seconds']}s, đổi {row.get('changed')})")
        for i in row["issues"]:
            print("     -", i["kind"], i["text"][:220])
    out = storage.folder(doc_id) / "self-test-report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    passed = sum(1 for r in report if r["ok"])
    print(f"\n{passed}/{len(report)} ca đạt. Báo cáo: {out}")
    _prune_self_test_revisions(storage.folder(doc_id), max(args.keep, len(report)))
    return 0 if passed == len(report) else 1


if __name__ == "__main__":
    raise SystemExit(main())
