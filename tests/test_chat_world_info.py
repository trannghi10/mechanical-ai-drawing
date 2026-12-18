from datetime import datetime

from backend.services import chat_world_info as W

_FAKE_WEATHER = {
    "current": {"time": "2026-12-15T14:30", "temperature_2m": 27.4, "apparent_temperature": 30.1,
                "relative_humidity_2m": 70, "weather_code": 2, "wind_speed_10m": 9},
    "daily": {"temperature_2m_min": [22], "temperature_2m_max": [31], "precipitation_probability_max": [20]},
}


def _fake_fetch(calls):
    def fetch(url, timeout):
        calls.append(url)
        if "geocoding" in url:
            return {"results": [{"name": "Tokyo", "latitude": 35.6, "longitude": 139.7,
                                 "country": "Nhật Bản", "country_code": "JP"}]}
        return _FAKE_WEATHER
    return fetch


def test_detects_time_date_weather_questions():
    assert W.detect("bây giờ là mấy giờ?")["time"]
    assert W.detect("hôm nay thứ mấy vậy")["date"]
    assert W.detect("cho tôi biết nhiệt độ hôm nay")["weather"]
    assert W.detect("thời tiết ở Hà Nội thế nào")["weather"]


def test_drawing_questions_are_not_world_questions():
    for msg in ("nhiệt độ làm việc của chi tiết này", "đổi 14 thành 15", "bao giờ thì sửa xong", "chi tiết nào dày nhất"):
        assert not any(W.detect(msg).values()), msg


def test_time_and_date_answer_uses_vietnam_calendar():
    text = W.answer("mấy giờ rồi, hôm nay ngày mấy", now=datetime(2026, 12, 15, 14, 30))
    assert "14:30" in text and "Thứ Ba, ngày 15 tháng 12 năm 2026" in text


def test_weather_sends_only_city_name_and_formats_reply():
    calls = []
    text = W.answer("nhiệt độ ở Tokyo", fetch=_fake_fetch(calls))
    assert "27°C" in text and "Tokyo" in text and "22–31°C" in text
    assert "name=Tokyo" in calls[0] and all("api.open-meteo.com" in u or "geocoding" in u for u in calls)


def test_known_city_skips_lookup_and_names_are_kept_whole():
    calls = []
    W.answer("thời tiết Sơn La", fetch=_fake_fetch(calls))
    assert "Sơn+La" in calls[0] or "S%C6%A1n+La" in calls[0]
    calls.clear()
    assert "Hà Nội" in W.answer("thời tiết ở Hà Nội hôm nay", fetch=_fake_fetch(calls))
    assert not any("geocoding" in u for u in calls)


def test_weather_failure_is_reported_honestly():
    def boom(url, timeout):
        raise OSError("offline")
    assert "chưa lấy được thời tiết" in W.answer("nhiệt độ hôm nay", fetch=boom)


def test_document_chat_answers_time_without_touching_drawing(monkeypatch):
    from backend.services import cad_chat_service as chat

    monkeypatch.setattr(chat, "_load_plan_context", lambda *a, **k: None)
    res = chat.handle_document_chat("any-doc", "bây giờ là mấy giờ")
    assert res["action"] == "reply_only" and "Bây giờ là" in res["reply"]
