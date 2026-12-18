"""Live chat agent: grounded answers and safe conversion of free-form chat into drawing edits (no network)."""
from backend.services import cad_chat_service as chat


def _agent(reply="ok", action="answer", edit_request="", dims=(2.5, 3.0, 9.0, 14.0)):
    return {"reply": reply, "action": action, "edit_request": edit_request, "_dim_values": list(dims)}


def test_agent_edit_runs_when_values_exist_and_user_said_new_values():
    r = chat._agent_result_to_response(
        _agent(action="edit", edit_request="đổi 2.5 thành 3, 9 thành 10"), [], "làm đế dày 3mm, chân móc cao 10mm"
    )
    assert r["action"] == "run_request"
    assert r["suggested_request"] == "đổi 2.5 thành 3, 9 thành 10"


def test_agent_edit_with_value_not_on_drawing_is_not_run():
    r = chat._agent_result_to_response(_agent(action="edit", edit_request="đổi 77 thành 80"), [], "đổi 77 thành 80")
    assert r["action"] == "reply_only"
    assert "77" in r["reply"]


def test_agent_edit_that_adds_unrequested_change_only_proposes():
    # The AI added "14 thành 16" although the user never mentioned 16 -> only offered as an option to confirm
    r = chat._agent_result_to_response(
        _agent(action="edit", edit_request="đổi 2.5 thành 3, 9 thành 10, 14 thành 16"), [], "làm đế dày 3mm, chân móc 10mm"
    )
    assert r["action"] == "propose_options"
    assert r["options"] and r["options"][0]["suggested_request"].endswith("14 thành 16")


def test_agent_answer_is_reply_only():
    r = chat._agent_result_to_response(_agent(reply="Bản vẽ có 2 tờ."), [{"id": "x"}], "có mấy tờ?")
    assert r == {"reply": "Bản vẽ có 2 tờ.", "action": "reply_only", "suggested_request": "", "options": []}


def test_explicit_pair_with_unknown_old_value_is_refused(monkeypatch):
    monkeypatch.setattr(chat, "_dimension_index", lambda *a, **k: {"all_values": ["2.5", "9", "14"], "sheets": []})
    monkeypatch.setattr(chat, "_load_plan_context", lambda *a, **k: None)
    r = chat.handle_document_chat("DOC", "đổi 77 thành 80")
    assert r["action"] == "reply_only" and "77" in r["reply"]
    r2 = chat.handle_document_chat("DOC", "đổi 9 thành 10")
    assert r2["action"] == "run_request" and r2["suggested_request"] == "đổi 9 thành 10"


def test_free_form_message_goes_to_agent_with_history(monkeypatch):
    seen = {}

    def fake_agent(document_id, plan, current_request, msg, history, base_revision_id=None):
        seen.update(msg=msg, history=history, base=base_revision_id, plan=plan)
        return _agent(action="edit", edit_request="đổi 2.5 thành 4")

    monkeypatch.setattr(chat, "_try_gemini_agent", fake_agent)
    monkeypatch.setattr(chat, "_load_plan_context", lambda *a, **k: {"user_request": "kế hoạch cũ của người khác"})
    hist = [{"role": "user", "text": "đế đang dày bao nhiêu?"}, {"role": "ai", "text": "2.5 mm"}]
    r = chat.handle_document_chat("DOC", "làm nó dày 4mm", history=hist, base_revision_id="abc123")
    assert r["action"] == "run_request" and r["suggested_request"] == "đổi 2.5 thành 4"
    assert seen["history"] == hist and seen["base"] == "abc123"
    # a plan the page did not open is never fed to the agent as context
    assert seen["plan"] is None


def test_vision_ai_text_updates_never_relabel_dimensions():
    from backend.services.visual_tag_grounding import normalize_plan_for_database_engine

    lookup = {"views": {}, "dimensions": {"D1": {"handle": "796CC", "measurement": 9.0}}}
    ai_plan = {
        "universal_dimension_edits": [],
        "text_updates": [
            {"handle": "796CC", "old_text": "9.0", "new_text": "10.0"},  # a DIMENSION -> dropped
            {"handle": "A1B2", "old_text": "Dày 9", "new_text": "Dày 10"},  # a note -> kept
        ],
    }
    out = normalize_plan_for_database_engine(ai_plan, lookup, ["796CC", "7985C"])
    assert [t["handle"] for t in out["text_updates"]] == ["A1B2"]


def test_list_parts_question_never_triggers_edit(monkeypatch):
    """'liệt kê các chi tiết' chứa cụm 'các chi tiết' nhưng là câu hỏi: không được chạy lại lệnh sửa đang có trên trang."""
    from backend.services import cad_chat_service as chat
    from backend.services import drawing_understanding_service as du

    und = {
        "status": "ready",
        "product_name": "Khóa bàn",
        "parts": [{"name": "Thân khóa", "aliases": ["đế"]}, {"name": "Núm vặn", "aliases": ["núm"]}],
        "dimensions": [
            {"handle": "A1", "value": 2.5, "part": "Thân khóa", "feature": "độ dày tấm đế", "keywords": ["đế"]},
        ],
    }
    monkeypatch.setattr(du, "ready_understanding", lambda _d: und)
    monkeypatch.setattr(chat, "_try_gemini_agent", lambda *a, **k: None)
    monkeypatch.setattr(chat, "_load_plan_context", lambda *a, **k: None)
    for msg in ("liệt kê các chi tiết trong file cho mình được không", "Bản vẽ có những chi tiết nào?"):
        r = chat.handle_document_chat("X", msg, "đổi 2.5 thành 3, 9 thành 10", None, [])
        assert r["action"] == "reply_only", (msg, r)
        assert "Thân khóa" in r["reply"] and "Núm vặn" in r["reply"]
        assert not r.get("suggested_request")


def test_edit_all_phrases_still_run_request():
    from backend.services.cad_chat_service import _asks_information, _norm_vn

    assert not _asks_information(_norm_vn("đổi cả 2 chi tiết"))
    assert not _asks_information(_norm_vn("đổi 2.5 thành 3 được không?"))
    assert _asks_information(_norm_vn("Núm vặn cao bao nhiêu"))


def test_describe_impact_names_parts_direct_followers_and_kept(monkeypatch, tmp_path):
    """Bản sửa được giải thích theo tên chi tiết: đổi đúng yêu cầu / đổi kéo theo / giữ nguyên."""
    import json as _json
    from backend.services import cad_chat_service as chat
    from backend.services import drawing_understanding_service as du

    rev_dir = tmp_path / "revisions" / "abc123"
    rev_dir.mkdir(parents=True)
    (rev_dir / "revision.json").write_text(_json.dumps({"id": "abc123", "user_request": "đổi 2.5 thành 4 ở tấm đế"}), encoding="utf-8")
    monkeypatch.setattr(chat.storage, "folder", lambda _d: tmp_path)
    before = {"A1": "2.5", "B1": "2.5", "G1": "2.5", "L1": "9", "S1": "6"}
    after = {"A1": "4", "B1": "4", "G1": "2.5", "L1": "7.5", "S1": "6"}
    monkeypatch.setattr(chat, "_dimension_index", lambda _d, rid=None: {"by_handle": after if rid else before})
    monkeypatch.setattr(du, "ready_understanding", lambda _d: {
        "parts": [{"name": "Khóa"}, {"name": "Vít"}],
        "dimensions": [
            {"handle": "A1", "value": 2.5, "part": "Khóa", "feature": "độ dày tấm đế"},
            {"handle": "B1", "value": 2.5, "part": "Khóa", "feature": "độ dày tấm đế"},
            {"handle": "G1", "value": 2.5, "part": "Khóa", "feature": "độ dày gờ"},
            {"handle": "L1", "value": 9.0, "part": "Khóa", "feature": "chiều cao chân"},
            {"handle": "S1", "value": 6.0, "part": "Vít", "feature": "đường kính vít"},
        ],
    })
    r = chat.describe_impact("X", revision_id="abc123")
    assert [(g["dac_trung"], g["cu"], g["moi"], g["so_cho"]) for g in r["truc_tiep"]] == [("độ dày tấm đế", 2.5, 4.0, 2)]
    assert [(g["dac_trung"], g["moi"]) for g in r["keo_theo"]] == [("chiều cao chân", 7.5)]
    assert [k["dac_trung"] for k in r["giu_nguyen_cung_so"]] == ["độ dày gờ"]
    assert r["chi_tiet_khong_anh_huong"] == ["Vít"]
    assert "Đổi kéo theo" in r["text"] and "Vít" in r["text"]


def test_edit_phrased_as_question_waits_for_user(monkeypatch):
    """'Đổi 549 thành 600 được không?' là câu hỏi: AI giải thích và đưa nút Thực hiện, không tự chạy."""
    from backend.services import cad_chat_service as chat

    monkeypatch.setattr(chat, "_load_plan_context", lambda *a, **k: None)
    monkeypatch.setattr(chat, "_try_gemini_agent", lambda *a, **k: {
        "reply": "Có thể đổi.", "action": "edit", "edit_request": "đổi 549 thành 600"})
    monkeypatch.setattr(chat, "_dimension_index", lambda *a, **k: {"all_values": ["549"], "by_handle": {"A": "549"}, "sheets": []})
    r = chat.handle_document_chat("X", "Đổi 549 thành 600 được không?", "", None, [])
    assert r["action"] == "propose_options"
    assert r["options"][0]["suggested_request"] == "đổi 549 thành 600"
