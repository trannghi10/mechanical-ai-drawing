"""Trả lời trong Chat các câu hỏi đời thường: giờ hiện tại, ngày tháng, thời tiết / nhiệt độ.

Giờ và ngày lấy từ đồng hồ máy chủ (múi giờ Việt Nam, đổi được bằng CHAT_TIMEZONE).
Thời tiết lấy từ Open-Meteo (miễn phí, không cần khoá API); chỉ gửi đi TÊN THÀNH PHỐ
(nêu trong câu hỏi, hoặc mặc định CHAT_WEATHER_CITY), không gửi dữ liệu bản vẽ hay thông tin người dùng.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Optional, Tuple

_WEEKDAYS = ["Thứ Hai", "Thứ Ba", "Thứ Tư", "Thứ Năm", "Thứ Sáu", "Thứ Bảy", "Chủ Nhật"]

# Thành phố hay gặp: toạ độ sẵn, khỏi tra cứu tên (vẫn chạy khi dịch vụ tra tên trục trặc)
_KNOWN_CITIES: Dict[str, Tuple[str, float, float]] = {
    "ha noi": ("Hà Nội", 21.0285, 105.8542),
    "hanoi": ("Hà Nội", 21.0285, 105.8542),
    "ho chi minh": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "hcm": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "tphcm": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "sai gon": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "saigon": ("TP. Hồ Chí Minh", 10.8231, 106.6297),
    "da nang": ("Đà Nẵng", 16.0544, 108.2022),
    "hai phong": ("Hải Phòng", 20.8449, 106.6881),
    "can tho": ("Cần Thơ", 10.0452, 105.7469),
    "bien hoa": ("Biên Hòa", 10.9574, 106.8427),
    "dong nai": ("Đồng Nai", 10.9574, 106.8427),
    "binh duong": ("Bình Dương", 10.9804, 106.6519),
    "thu dau mot": ("Thủ Dầu Một", 10.9804, 106.6519),
    "bac ninh": ("Bắc Ninh", 21.1861, 106.0763),
    "hue": ("Huế", 16.4637, 107.5909),
    "nha trang": ("Nha Trang", 12.2388, 109.1967),
    "vung tau": ("Vũng Tàu", 10.4114, 107.1362),
    "da lat": ("Đà Lạt", 11.9404, 108.4583),
    "quy nhon": ("Quy Nhơn", 13.7820, 109.2194),
    "vinh": ("Vinh", 18.6796, 105.6813),
    "long an": ("Long An", 10.5360, 106.4130),
    "hai duong": ("Hải Dương", 20.9373, 106.3146),
    "quang ninh": ("Hạ Long", 20.9599, 107.0425),
    "ha long": ("Hạ Long", 20.9599, 107.0425),
}

_WEATHER_CODES = {
    0: "trời quang",
    1: "ít mây", 2: "có mây", 3: "nhiều mây, u ám",
    45: "sương mù", 48: "sương mù đóng băng",
    51: "mưa phùn nhẹ", 53: "mưa phùn", 55: "mưa phùn dày",
    56: "mưa phùn lạnh", 57: "mưa phùn lạnh dày",
    61: "mưa nhẹ", 63: "mưa vừa", 65: "mưa to",
    66: "mưa lạnh", 67: "mưa lạnh to",
    71: "tuyết nhẹ", 73: "tuyết", 75: "tuyết dày", 77: "mưa tuyết hạt",
    80: "mưa rào nhẹ", 81: "mưa rào", 82: "mưa rào rất to",
    85: "mưa tuyết nhẹ", 86: "mưa tuyết to",
    95: "dông", 96: "dông kèm mưa đá", 99: "dông kèm mưa đá lớn",
}


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.lower().replace("đ", "d")).strip()


# Câu hỏi về bản vẽ / gia công (vd "nhiệt độ tôi của thép", "mấy giờ gia công") không phải hỏi giờ/thời tiết
_DRAWING_CONTEXT = re.compile(
    r"\b(?:ban ve|chi tiet|kich thuoc|vat lieu|thep|han|nhiet luyen|toi thep|ram thep|uon|gia cong|lam viec|"
    r"chiu nhiet|son phu|ma kem|gio cong|so gio|bao nhieu gio|tien do)\b"
)
_TIME_RE = re.compile(
    r"\b(?:may gio|gio hien tai|gio bay gio|bay gio la may|thoi gian hien tai|gio vn|gio viet nam|"
    r"xem gio|cho (?:toi|minh|em|anh|chi)? ?biet gio|what time)\b"
)
_DATE_RE = re.compile(
    r"\b(?:hom nay (?:la )?(?:ngay|thu)|ngay (?:may|bao nhieu|hom nay)|thu may|ngay thang|thang may|"
    r"nam (?:nay|bao nhieu)|xem ngay|lich hom nay|ngay gio|date today|what day)\b"
)
_WEATHER_RE = re.compile(
    r"\b(?:nhiet do|thoi tiet|troi (?:nong|lanh|mua|nang|the nao|hom nay)|co mua|mua khong|do am|"
    r"bao nhieu do|weather|temperature)\b"
)


def detect(msg: str) -> Dict[str, bool]:
    """Câu hỏi đòi giờ / ngày / thời tiết (không phải câu về bản vẽ)."""
    n = _norm(msg)
    want = {"time": bool(_TIME_RE.search(n)), "date": bool(_DATE_RE.search(n)), "weather": bool(_WEATHER_RE.search(n))}
    if any(want.values()) and _DRAWING_CONTEXT.search(n):
        # "nhiệt độ làm việc của chi tiết", "mấy giờ gia công" -> để phần chat bản vẽ trả lời
        return {"time": False, "date": False, "weather": False}
    return want


def _now() -> datetime:
    tz_name = os.environ.get("CHAT_TIMEZONE", "Asia/Ho_Chi_Minh")
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.now(timezone(timedelta(hours=7)))


def _time_text(now: datetime) -> str:
    return f"🕒 Bây giờ là **{now:%H:%M}** (giờ Việt Nam, {now:%d/%m/%Y})."


def _date_text(now: datetime) -> str:
    return f"📅 Hôm nay là **{_WEEKDAYS[now.weekday()]}, ngày {now.day} tháng {now.month} năm {now.year}**."


def _city_from_message(msg: str) -> Optional[str]:
    """Tên nơi sau 'ở / tại / khu vực' (vd 'nhiệt độ ở Hà Nội'); bỏ phần đuôi 'hôm nay / bây giờ / thế nào'."""
    m = re.search(r"(?:\bở|\btại|\bo|\btai|\bkhu vực|\bkhu vuc|\bin)\s+([^\d?,.!;]{2,40})", msg, flags=re.IGNORECASE)
    if not m:
        # "thời tiết Sơn La", "nhiệt độ Hà Nội": tên riêng viết hoa ngay sau, hoặc thành phố quen thuộc trong câu
        m = re.search(r"(?:thời tiết|thoi tiet|nhiệt độ|nhiet do)\s+((?:[A-ZĐÀ-Ỹ][^\s\d?,.!;]*\s*){1,4})", msg)
        if not m:
            n = f" {_norm(msg)} "
            hit = next((v[0] for k, v in sorted(_KNOWN_CITIES.items(), key=lambda kv: -len(kv[0])) if f" {k} " in n), None)
            return hit
    city = m.group(1)
    city = re.split(
        r"\b(?:Hôm nay|Bây giờ|Hiện tại|Ngày mai|Thế nào|hôm nay|hom nay|bây giờ|bay gio|hiện tại|hien tai|thế nào|the nao|ra sao|bao nhiêu|bao nhieu|"
        r"là|la|có|co|không|khong|nhé|nhe|vậy|vay|thì|thi|ngày mai|ngay mai|today|now)\b",
        city, maxsplit=1,  # phân biệt hoa/thường: "Sơn La" không bị cắt ở "là"
    )[0]
    city = city.strip(" -")
    return city or None


def _http_json(url: str, timeout: float) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "cad-studio-chat/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _locate(city: str, fetch: Callable[[str, float], dict]) -> Optional[Tuple[str, float, float]]:
    key = re.sub(r"^(?:tp\.?|thanh pho|tinh)\s+", "", _norm(city)).replace(".", "").strip()
    if key in _KNOWN_CITIES:
        return _KNOWN_CITIES[key]
    q = urllib.parse.urlencode({"name": city, "count": 1, "language": "vi", "format": "json"})
    data = fetch(f"https://geocoding-api.open-meteo.com/v1/search?{q}", 6.0)
    res = (data or {}).get("results") or []
    if not res:
        return None
    r = res[0]
    name = r.get("name") or city
    if r.get("country") and r.get("country_code") != "VN":
        name = f"{name}, {r['country']}"
    return name, float(r["latitude"]), float(r["longitude"])


def _weather_text(msg: str, fetch: Callable[[str, float], dict]) -> str:
    asked = _city_from_message(msg)
    city = asked or os.environ.get("CHAT_WEATHER_CITY", "TP. Hồ Chí Minh")
    try:
        loc = _locate(city, fetch)
    except Exception:
        loc = None
    if not loc:
        return f"🌡️ Chưa tìm được địa điểm **{city}** để xem thời tiết. Bạn ghi rõ tên thành phố (vd: *nhiệt độ ở Hà Nội*)."
    name, lat, lon = loc
    q = urllib.parse.urlencode({
        "latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}",
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "forecast_days": 1, "timezone": "auto",
    })
    try:
        data = fetch(f"https://api.open-meteo.com/v1/forecast?{q}", 8.0)
        cur = data["current"]
        temp = float(cur["temperature_2m"])
    except Exception:
        return (f"🌡️ Hiện chưa lấy được thời tiết ở **{name}** (dịch vụ thời tiết không phản hồi hoặc máy chủ không có mạng). "
                "Bạn thử lại sau ít phút.")
    parts = [f"🌡️ Thời tiết ở **{name}** lúc {str(cur.get('time') or '')[-5:] or 'hiện tại'}: **{temp:.0f}°C**"]
    desc = _WEATHER_CODES.get(int(cur.get("weather_code") or 0))
    extra = []
    if cur.get("apparent_temperature") is not None:
        extra.append(f"cảm giác như {float(cur['apparent_temperature']):.0f}°C")
    if desc:
        extra.append(desc)
    if cur.get("relative_humidity_2m") is not None:
        extra.append(f"độ ẩm {float(cur['relative_humidity_2m']):.0f}%")
    if cur.get("wind_speed_10m") is not None:
        extra.append(f"gió {float(cur['wind_speed_10m']):.0f} km/h")
    if extra:
        parts[0] += " (" + ", ".join(extra) + ")"
    daily = data.get("daily") or {}
    try:
        lo, hi = float(daily["temperature_2m_min"][0]), float(daily["temperature_2m_max"][0])
        line = f"Hôm nay {lo:.0f}–{hi:.0f}°C"
        rain = (daily.get("precipitation_probability_max") or [None])[0]
        if rain is not None:
            line += f", khả năng mưa {float(rain):.0f}%"
        parts.append(line + ".")
    except Exception:
        pass
    if not asked:
        parts.append("_(Bạn có thể hỏi nơi khác, vd: \"nhiệt độ ở Hà Nội\".)_")
    parts.append("_Nguồn: Open-Meteo._")
    return "\n".join(parts)


def answer(msg: str, fetch: Optional[Callable[[str, float], dict]] = None, now: Optional[datetime] = None) -> Optional[str]:
    """Câu trả lời cho câu hỏi giờ / ngày / thời tiết; None nếu tin nhắn không hỏi những điều đó."""
    want = detect(msg)
    if not any(want.values()):
        return None
    now = now or _now()
    lines = []
    if want["time"]:
        lines.append(_time_text(now))
    if want["date"]:
        lines.append(_date_text(now))
    if want["weather"]:
        lines.append(_weather_text(msg, fetch or _http_json))
    return "\n\n".join(lines)
