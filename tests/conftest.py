"""Unit tests use isolated storage/config, never the user's live CAD backend."""
import pytest
import cad.ezdxf_fixes  # noqa: F401  (ezdxf đo sai kích thước xiên)

try:  # Mô-đun backend gọi load_dotenv(override=True) khi được nạp -> sẽ ghi đè AI_OFFLINE=1 của test. Khi chạy test thì
    import dotenv  # .env chỉ điền biến còn thiếu, không ghi đè biến test đã đặt.

    _load_dotenv = dotenv.load_dotenv

    def _load_dotenv_no_override(*args, **kwargs):
        kwargs["override"] = False
        return _load_dotenv(*args, **kwargs)

    dotenv.load_dotenv = _load_dotenv_no_override
except ImportError:
    pass


@pytest.fixture(autouse=True)
def isolated_database(monkeypatch):
    monkeypatch.delenv('DATABASE_URL',raising=False)
    # Individual transport tests select/mock their own engine. Live AutoCAD
    # workflows are separate scripts, so changing .env cannot invoke it here.
    monkeypatch.setenv('CAD_DWG_BACKEND','oda')
    monkeypatch.setenv('CAD_READ_BACKEND','oda')
    # Không gọi Gemini thật: kết quả test không được phụ thuộc hạn mức/mạng (429 làm test lúc đạt lúc trượt).
    monkeypatch.setenv('AI_OFFLINE','1')
