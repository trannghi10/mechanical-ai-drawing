import json

from backend.services import revision_review_service as rr


def _setup(tmp_path, monkeypatch, request, before, after, und_dims):
    rid = "ab12cd34ef"
    rdir = tmp_path / "revisions" / rid
    rdir.mkdir(parents=True)
    (rdir / "revision.json").write_text(json.dumps({"user_request": request}), encoding="utf-8")
    (rdir / "modified.dxf").write_text("x")
    (tmp_path / "converted").mkdir()
    (tmp_path / "converted" / "original.dxf").write_text("x")
    monkeypatch.setattr(rr.storage, "folder", lambda doc: tmp_path)
    monkeypatch.setattr(rr, "_cache_dims", lambda path, folder, tag: before if tag == "original" else after)
    import backend.services.drawing_understanding_service as du
    monkeypatch.setattr(du, "ready_understanding", lambda doc: {"dimensions": und_dims, "parts": []})
    return rid


def _d(m, shown=None):
    return {"measure": m, "shown": m if shown is None else shown, "override": False}


def test_review_finds_missed_and_wrong_label(tmp_path, monkeypatch):
    und = [
        {"handle": "A", "value": 2.5, "group": "g1", "feature": "độ dày tấm đế", "view_id": "V1"},
        {"handle": "B", "value": 2.5, "group": "g1", "feature": "độ dày tấm đế", "view_id": "V2"},
        {"handle": "C", "value": 9, "group": "g2", "feature": "chiều cao chân", "view_id": "V1"},
    ]
    before = {"A": _d(2.5), "B": _d(2.5), "C": _d(9)}
    after = {"A": _d(3), "B": _d(2.5), "C": _d(9, shown=8.5)}
    rid = _setup(tmp_path, monkeypatch, "đổi 2.5 thành 3", before, after, und)
    res = rr.review_revision("DOC", rid)
    kinds = {i["kind"] for i in res["issues"]}
    assert "sot" in kinds
    sot = next(i for i in res["issues"] if i["kind"] == "sot")
    assert sot["handles"] == ["B"] and "2.5 thành 3" in sot["fix_request"]


def test_review_accepts_knock_on_and_flags_wrong_feature(tmp_path, monkeypatch):
    und = [
        {"handle": "A", "value": 2.5, "group": "g1", "feature": "độ dày tấm đế", "view_id": "V1"},
        {"handle": "G", "value": 2.5, "group": "g3", "feature": "độ dày gờ", "view_id": "V1"},
        {"handle": "T", "value": 14, "group": "g4", "feature": "chiều cao tổng", "view_id": "V9"},
    ]
    before = {"A": _d(2.5), "G": _d(2.5), "T": _d(14)}
    after = {"A": _d(3), "G": _d(3), "T": _d(14.5)}
    rid = _setup(tmp_path, monkeypatch, "đổi 2.5 thành 3 ở tấm đế", before, after, und)
    res = rr.review_revision("DOC", rid)
    kinds = {i["kind"] for i in res["issues"]}
    assert "ngoai_y" not in kinds  # 14 -> 14.5 = kéo theo hợp lý
    wrong = next(i for i in res["issues"] if i["kind"] == "doi_nham")
    assert wrong["handles"] == ["G"] and "3 thành 2.5" in wrong["fix_request"]


def test_review_ok_when_everything_matches(tmp_path, monkeypatch):
    und = [{"handle": "A", "value": 2.5, "group": "g1", "feature": "độ dày tấm đế", "view_id": "V1"}]
    rid = _setup(tmp_path, monkeypatch, "đổi 2.5 thành 3", {"A": _d(2.5)}, {"A": _d(3)}, und)
    assert rr.review_revision("DOC", rid)["ok"] is True


def test_gemini_retry_on_rate_limit(monkeypatch):
    import httpx
    from backend.services import gemini_http

    calls = []

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(url)
            req = httpx.Request("POST", url)
            if len(calls) < 3:
                return httpx.Response(429, headers={"retry-after": "0"}, json={}, request=req)
            return httpx.Response(200, json={"candidates": []}, request=req)

    monkeypatch.setattr(gemini_http.httpx, "Client", FakeClient)
    monkeypatch.setattr(gemini_http.time, "sleep", lambda s: None)
    resp = gemini_http.post_generate("m", "k", {}, attempts=4)
    assert resp.status_code == 200 and len(calls) == 3
