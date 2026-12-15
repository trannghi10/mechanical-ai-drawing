"""Gọi Gemini generateContent, tự đợi & thử lại khi bị giới hạn tần suất / quá tải (HTTP 429, 503).

Trước đây mỗi nơi gọi chỉ thử model kế tiếp rồi bỏ cuộc, nên khi hạn mức tần suất bị chạm thì:
- AI quan sát bản vẽ thất bại ("Vision AI không trả lời được ... 429"),
- bước lập kế hoạch sửa lặng lẽ rơi xuống bộ giải dự phòng kém chính xác hơn.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)

RETRY_STATUSES = (429, 503)

OVERLOAD_MESSAGE = (
    "AI (Gemini) đang quá tải hoặc tạm hết hạn mức gọi nên chưa lập được kế hoạch sửa chính xác. "
    "Bản vẽ chưa bị thay đổi gì. Bạn đợi khoảng 1 phút rồi bấm thử lại nhé."
)


DAILY_QUOTA_MESSAGE = (
    "Khoá Gemini đang dùng đã hết hạn mức AI miễn phí trong ngày ở mọi model nên AI chưa xử lý được bản vẽ. "
    "Bản vẽ chưa bị thay đổi gì. Cần nâng khoá Gemini lên gói trả phí (Google AI Studio → Billing) "
    "hoặc đợi hạn mức được làm mới rồi thử lại."
)

# Model dự phòng khi model chính hết hạn mức / quá tải. Mỗi model có hạn mức RIÊNG (gói miễn phí tính theo từng model),
# nên chuyển model là cách giữ AI chạy được với file nhiều tờ. Đổi bằng biến môi trường GEMINI_FALLBACK_MODELS.
DEFAULT_FALLBACK_MODELS = (
    "gemini-2.5-flash", "gemini-3.5-flash", "gemini-flash-latest", "gemini-3-flash-preview",
    "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-flash-lite-latest", "gemini-2.5-flash-lite",
)
_EXHAUSTED: Dict[str, float] = {}  # model -> thời điểm hết "hết hạn mức ngày"
_LOCK = threading.Lock()


def _fallback_models() -> List[str]:
    env = os.environ.get("GEMINI_FALLBACK_MODELS", "")
    items = [m.strip() for m in env.split(",") if m.strip()] if env.strip() else list(DEFAULT_FALLBACK_MODELS)
    return items


def is_exhausted(model: str) -> bool:
    with _LOCK:
        until = _EXHAUSTED.get(model)
        if until and until > time.time():
            return True
        _EXHAUSTED.pop(model, None)
        return False


def mark_exhausted(model: str, seconds: float) -> None:
    with _LOCK:
        _EXHAUSTED[model] = time.time() + max(60.0, seconds)


def model_chain(*preferred: Optional[str]) -> List[str]:
    """Thứ tự model để thử: model ưu tiên của nơi gọi, rồi các model dự phòng; bỏ model đang hết hạn mức ngày."""
    out: List[str] = []
    for m in list(preferred) + _fallback_models():
        if m and m not in out:
            out.append(m)
    alive = [m for m in out if not is_exhausted(m)]
    return alive or out[:1]


def all_models_exhausted() -> bool:
    return all(is_exhausted(m) for m in _fallback_models())


def _daily_quota_hit(resp: httpx.Response) -> bool:
    if resp.status_code != 429:
        return False
    try:
        return "PerDay" in resp.text or "per day" in resp.text.lower()
    except Exception:
        return False


class AIOverloadedError(RuntimeError):
    """Gemini từ chối vì hạn mức / quá tải. Không được tự rơi xuống bộ giải dự phòng kém chính xác:
    báo người dùng thử lại thay vì tạo một kế hoạch sai mà trông như do AI lập."""

    retryable = True

    def __init__(self, detail: str = ""):
        super().__init__(DAILY_QUOTA_MESSAGE if all_models_exhausted() else OVERLOAD_MESSAGE)
        self.detail = detail


def is_overload_error(err: BaseException) -> bool:
    """Lỗi do Gemini hết hạn mức / quá tải (429, 503, RESOURCE_EXHAUSTED), xét cả chuỗi lỗi gây ra nó."""
    seen = 0
    while err is not None and seen < 6:
        if isinstance(err, AIOverloadedError):
            return True
        resp = getattr(err, "response", None)
        if getattr(resp, "status_code", None) in RETRY_STATUSES:
            return True
        text = str(err)
        if any(k in text for k in ("429 Too Many Requests", "503 Service Unavailable", "RESOURCE_EXHAUSTED", "HTTP 429")):
            return True
        err = err.__cause__ or err.__context__
        seen += 1
    return False


def _suggested_wait(resp: httpx.Response, default: float) -> float:
    try:
        ra = resp.headers.get("retry-after")
        if ra:
            return float(ra)
        for det in (resp.json().get("error") or {}).get("details") or []:
            rd = str(det.get("retryDelay") or "")
            if rd.endswith("s"):
                return float(rd[:-1])
    except Exception:
        pass
    return default


def post_generate(
    model: str,
    key: str,
    body: Dict[str, Any],
    timeout: float = 180.0,
    attempts: int = 4,
    max_wait: float = 60.0,
) -> httpx.Response:
    """POST tới model; với 429/503 đợi (theo gợi ý của Gemini nếu có) rồi thử lại, tối đa `attempts` lần."""
    resp: Optional[httpx.Response] = None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    if is_exhausted(model):
        # Đã biết model này hết hạn mức ngày: trả 429 ngay (không gọi mạng, không chờ) để nơi gọi chuyển model khác
        return httpx.Response(429, request=httpx.Request("POST", url),
                              json={"error": {"message": f"{model}: hết hạn mức ngày (đã ghi nhớ)"}})
    for i in range(max(1, attempts)):
        with httpx.Client(trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(timeout, connect=min(20.0, timeout))) as client:
            resp = client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": key},
                json=body,
            )
        if _daily_quota_hit(resp):
            # Hết hạn mức NGÀY: chờ vài chục giây cũng vô ích -> ghi nhớ & trả về ngay để chuyển model
            mark_exhausted(model, _suggested_wait(resp, 3600.0))
            logger.warning("Gemini %s hết hạn mức ngày; chuyển model khác.", model)
            return resp
        if resp.status_code not in RETRY_STATUSES or i == attempts - 1:
            return resp
        wait = min(max(_suggested_wait(resp, 6.0 * (2 ** i)), 2.0), max_wait)
        logger.info("Gemini %s HTTP %s, thử lại sau %.0fs (lần %d/%d)", model, resp.status_code, wait, i + 2, attempts)
        time.sleep(wait)
    assert resp is not None
    return resp
