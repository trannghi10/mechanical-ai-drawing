"""Gemini hết hạn mức (429) không được âm thầm rơi xuống bộ giải dự phòng."""
import httpx
import pytest

from backend.services.gemini_http import AIOverloadedError, OVERLOAD_MESSAGE, is_overload_error


def _http_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/x")
    return httpx.HTTPStatusError("err", request=req, response=httpx.Response(code, request=req))


def test_overload_detection():
    assert is_overload_error(_http_error(429))
    assert is_overload_error(_http_error(503))
    assert is_overload_error(RuntimeError("Gemini Zero-Shot Multi-View thất bại: Client error '429 Too Many Requests' for url"))
    try:
        try:
            raise _http_error(429)
        except Exception as inner:
            raise RuntimeError("wrapped") from inner
    except Exception as outer:
        assert is_overload_error(outer)
    assert not is_overload_error(_http_error(400))
    assert not is_overload_error(ValueError("JSON không hợp lệ"))


def test_autonomous_plan_reraises_overload_instead_of_falling_back(monkeypatch):
    from backend.services import autonomous_dwg_pipeline as ap
    from backend.services import change_service as cs

    monkeypatch.setattr(ap, "can_run_autonomous_zero_shot", lambda *a, **k: True)

    def boom(**kwargs):
        raise AIOverloadedError("429 Too Many Requests")

    monkeypatch.setattr(ap, "plan_autonomous_zero_shot", boom)
    with pytest.raises(AIOverloadedError):
        cs._try_autonomous_zero_shot_plan("doc", [], "đổi 10 thành 11")


def test_autonomous_plan_other_errors_still_defer(monkeypatch):
    from backend.services import autonomous_dwg_pipeline as ap
    from backend.services import change_service as cs

    monkeypatch.setattr(ap, "can_run_autonomous_zero_shot", lambda *a, **k: True)

    def boom(**kwargs):
        raise ValueError("Không tìm thấy hình chiếu")

    monkeypatch.setattr(ap, "plan_autonomous_zero_shot", boom)
    assert cs._try_autonomous_zero_shot_plan("doc", [], "đổi 10 thành 11") is None


def test_overload_message_is_actionable():
    err = AIOverloadedError("429")
    assert str(err) == OVERLOAD_MESSAGE and "thử lại" in str(err) and err.retryable


def test_planning_job_reports_overload_as_retryable(monkeypatch, tmp_path):
    import json
    import time

    from backend.services import catalog_service as storage
    from backend.services import change_service as cs
    from backend.services import planning_jobs as pj

    doc = "overload-doc"
    folder = tmp_path / doc
    folder.mkdir()
    (folder / "original.dxf").write_text("0\nEOF\n", encoding="utf-8")
    monkeypatch.setattr(storage, "folder", lambda d: folder)
    monkeypatch.setattr(storage, "read_status", lambda d: {"dxf": "original.dxf"})

    def overloaded(*a, **k):
        raise AIOverloadedError("429 Too Many Requests")

    monkeypatch.setattr(cs, "plan_change", overloaded)
    job = pj.submit(doc, [{"id": "S1"}], "đổi 10 thành 11")
    for _ in range(100):
        data = json.loads(pj.job_path(doc, job["id"]).read_text(encoding="utf8"))
        if data["status"] not in ("queued", "running"):
            break
        time.sleep(0.05)
    assert data["status"] == "failed"
    assert data["retryable"] is True
    assert data["message"] == OVERLOAD_MESSAGE
    assert data["request"] == "đổi 10 thành 11"


class _FakeClient:
    calls = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        model = url.split("/models/")[1].split(":")[0]
        _FakeClient.calls.append(model)
        req = httpx.Request("POST", url)
        if model == "m-daily":
            return httpx.Response(429, request=req, json={"error": {"message": "quota", "details": [
                {"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
                {"@type": "RetryInfo", "retryDelay": "1555s"}]}})
        return httpx.Response(200, request=req, json={"candidates": []})


def test_daily_quota_switches_model_without_waiting(monkeypatch):
    import time as _time
    from backend.services import gemini_http as gh

    monkeypatch.setattr(gh.httpx, "Client", _FakeClient)
    monkeypatch.setattr(gh, "_EXHAUSTED", {})
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "m-daily,m-ok")
    slept = []
    monkeypatch.setattr(gh.time, "sleep", lambda s: slept.append(s))
    _FakeClient.calls = []

    assert gh.model_chain("m-daily") == ["m-daily", "m-ok"]
    r = gh.post_generate("m-daily", "k", {}, attempts=4)
    assert r.status_code == 429 and _FakeClient.calls == ["m-daily"] and slept == []  # không chờ, không thử lại
    assert gh.is_exhausted("m-daily")
    assert gh.model_chain("m-daily") == ["m-ok"]  # lần sau bỏ qua model đã hết hạn mức
    r2 = gh.post_generate("m-daily", "k", {})
    assert r2.status_code == 429 and _FakeClient.calls == ["m-daily"]  # không gọi mạng lần nữa
    assert gh.post_generate("m-ok", "k", {}).status_code == 200
    assert not gh.all_models_exhausted()


def test_all_models_exhausted_message(monkeypatch):
    from backend.services import gemini_http as gh

    monkeypatch.setattr(gh, "_EXHAUSTED", {})
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "a,b")
    gh.mark_exhausted("a", 3600)
    assert "Billing" not in str(gh.AIOverloadedError("x"))
    gh.mark_exhausted("b", 3600)
    assert gh.all_models_exhausted()
    assert str(gh.AIOverloadedError("x")) == gh.DAILY_QUOTA_MESSAGE


def test_drawing_without_dimensions_blocks_size_edit_but_not_text_edit(monkeypatch, tmp_path):
    import json

    import ezdxf
    from backend.services import catalog_service as storage
    from backend.services import drawing_understanding_service as du

    (tmp_path / "catalog.json").write_text(json.dumps({"entity_counts": {"LINE": 10, "INSERT": 3}}), encoding="utf-8")
    monkeypatch.setattr(storage, "folder", lambda d: tmp_path)
    monkeypatch.setattr(storage, "read_status", lambda d: {"dxf": "a.dxf"})

    def drawing(numbers, in_block):
        doc = ezdxf.new("R2018")
        doc.modelspace().add_line((0, 0), (100, 0))
        space = doc.blocks.new("KT") if in_block else doc.modelspace()
        for i, n in enumerate(numbers):
            space.add_text(n, dxfattribs={"insert": (i * 10, 5)})
        if in_block == "chèn":
            doc.modelspace().add_blockref("KT", (0, 0))
        doc.saveas(tmp_path / "a.dxf")

    # con số vẽ rời bằng chữ (kể cả trong khối): sửa hình thì số cũ vẫn nằm đó -> chặn và báo rõ
    for in_block in ("", "chèn"):
        drawing(["720", "%%c40", "R25", "15.5"], in_block)
        assert du.has_dimension_objects("x") is False
    # không ghi số nào (chỉ có số thứ tự bảng kê, hoặc khối số không được chèn): không chặn, AI đo nét vẽ
    drawing(["1", "2", "3", "4"], "")
    assert du.has_dimension_objects("x") is None
    drawing(["720", "40", "25"], "mồ côi")
    assert du.has_dimension_objects("x") is None
    assert du.looks_like_dimension_edit("đổi 720 thành 750")
    assert du.looks_like_dimension_edit("làm tấm đế dày 3mm")
    assert not du.looks_like_dimension_edit("đổi vật liệu thành SUS304")
    assert not du.looks_like_dimension_edit("đổi số lượng 1 thành 2")
    (tmp_path / "catalog.json").write_text(json.dumps({"entity_counts": {"DIMENSION": 5}}), encoding="utf-8")
    assert du.has_dimension_objects("x") is True


def test_angle_edit_is_refused_clearly(monkeypatch):
    from backend.services import drawing_understanding_service as du

    und = {"status": "ready", "parts": [{"name": "La viền"}], "dimensions": [
        {"handle": "A1", "value": 36.0, "kind": "angle", "feature": "góc chia độ", "part": "La viền"},
        {"handle": "B1", "value": 36.0, "kind": "linear", "feature": "chiều dài tai", "part": "La viền"},
        {"handle": "C1", "value": 3.0, "kind": "linear", "feature": "độ dày la viền", "part": "La viền"},
    ]}
    monkeypatch.setattr(du, "ready_understanding", lambda d: und)
    monkeypatch.setattr(du, "focus_for_request", lambda d, r, c=None: {36.0: {"A1"}} if "góc" in r else {})
    msg = du.angle_edit_message("x", "đổi 36 thành 37 ở góc chia độ")
    assert msg and "GÓC" in msg
    assert du.angle_edit_message("x", "đổi 36 thành 37") is None  # 36 cũng là chiều dài: không chặn
    assert du.angle_edit_message("x", "đổi 3 thành 3.5 ở độ dày la viền") is None
