"""Comprehensive tests for generalizable zero-shot CAD reasoning, scoping, pitch/chain solver, BOM safety, and DXF self-verification."""

import json
import sys
from pathlib import Path

import ezdxf
import pytest

sys.path.insert(0, r"d:\mechanical-ai-drawing")

from backend.services.dwg_constraint_solver import (
    classify_modification_scope,
    compute_safe_spec_token_replacements,
    derive_coupled_dimension_rules,
    infer_uniform_pitch_families,
    plan_chain_and_pitch_for_linear_dim,
    resolve_request_transitions,
)
from backend.services.dwg_verifier import verify_modified_dxf_against_plan


def _make_dim(handle, meas, x1, y1, x2, y2, orient="Horizontal", is_circular=False):
    return {
        "handle": handle,
        "measurement": float(meas),
        "p1": (float(x1), float(y1)),
        "p2": (float(x2), float(y2)),
        "mid": ((float(x1) + float(x2)) * 0.5, (float(y1) + float(y2)) * 0.5),
        "orientation": orient,
        "is_circular": is_circular,
        "ent": None,
    }


def test_resolve_request_transitions_all_phrasings():
    cand_dims = [
        _make_dim("D1", 478.0, 0, 0, 478, 0, "Horizontal"),
        _make_dim("D2", 120.0, 0, 0, 0, 120, "Vertical"),
        _make_dim("D3", 3.0, 0, 0, 3, 0, "Horizontal"),
        _make_dim("D4", 860.0, 0, 0, 0, 860, "Diametric", is_circular=True),
    ]

    # Explicit with comma decimals & VN workshop units ("ly")
    t1 = resolve_request_transitions("đổi chiều dài từ 12,5 thành 15 và độ dày từ 2,5 ly sang 3 ly")
    assert len(t1) == 2
    assert t1[0]["old"] == pytest.approx(12.5) and t1[0]["new"] == pytest.approx(15.0)
    assert t1[1]["old"] == pytest.approx(2.5) and t1[1]["new"] == pytest.approx(3.0) and t1[1]["role"] == "thickness"

    # Relative delta (+22mm)
    t2 = resolve_request_transitions("tăng chiều dài thêm 22mm", candidate_dims=cand_dims)
    assert len(t2) == 1
    assert t2[0]["old"] == pytest.approx(478.0) and t2[0]["new"] == pytest.approx(500.0)

    # Symmetric "mỗi bên" shrink (-10mm per side = -20mm total)
    t3 = resolve_request_transitions("cắt ngắn chiều dài mỗi bên 10mm", candidate_dims=cand_dims)
    assert len(t3) == 1
    assert t3[0]["old"] == pytest.approx(478.0) and t3[0]["new"] == pytest.approx(458.0)

    # Target-only assignment
    t4 = resolve_request_transitions("đổi đường kính thành 900", candidate_dims=cand_dims)
    assert len(t4) == 1
    assert t4[0]["old"] == pytest.approx(860.0) and t4[0]["new"] == pytest.approx(900.0)

    # Percentage scale (+25% on height 120 -> 150)
    t5 = resolve_request_transitions("tăng chiều cao lên 25%", candidate_dims=cand_dims)
    assert len(t5) == 1
    assert t5[0]["old"] == pytest.approx(120.0) and t5[0]["new"] == pytest.approx(150.0)


def test_general_uniform_pitch_and_chain_solver_arbitrary_bar():
    # Arbitrary new rectangular bar: 1200mm -> 1000mm with edge margins 60 and 4 equal pitches of 270 (60 + 4*270 + 60 = 1200)
    # No hardcoded values (not 988, not 800, not 220, not 173)!
    full_bar_dims = [
        _make_dim("F0", 1200.0, 0, 50, 1200, 50),
        _make_dim("FE1", 60.0, 0, 20, 60, 20),
        _make_dim("FP1", 270.0, 60, 20, 330, 20),
        _make_dim("FP2", 270.0, 330, 20, 600, 20),
        _make_dim("FP3", 270.0, 600, 20, 870, 20),
        _make_dim("FP4", 270.0, 870, 20, 1140, 20),
        _make_dim("FE2", 60.0, 1140, 20, 1200, 20),
    ]
    half_bar_dims = [
        _make_dim("H0", 590.0, 0, 50, 590, 50),
        _make_dim("HE1", 60.0, 0, 20, 60, 20),
        _make_dim("HP1", 270.0, 60, 20, 330, 20),
        _make_dim("HM1", 260.0, 330, 20, 590, 20),
    ]
    sheet_records = [
        {"name_norm": "full rail", "dims": full_bar_dims, "curves": []},
        {"name_norm": "half rail", "dims": half_bar_dims, "curves": []},
    ]
    base_tr = [{"old": 1200.0, "new": 1000.0, "delta": -200.0, "role": "length"}]
    derived, _, _, _ = derive_coupled_dimension_rules(base_tr, sheet_records)
    # Expect derived half_span 600 -> 500 or explicit half rule; here test half bar 590 -> 490 (-100)
    all_rules = base_tr + derived + [{"old": 590.0, "new": 490.0, "delta": -100.0, "role": "half_span"}]
    pitch_families = infer_uniform_pitch_families(sheet_records, all_rules)
    assert any(pf["old_pitch"] == pytest.approx(270.0) and pf["new_pitch"] == pytest.approx(220.0) for pf in pitch_families)

    plan_half = plan_chain_and_pitch_for_linear_dim(
        half_bar_dims[0],
        {"old": 590.0, "new": 490.0, "delta": -100.0, "role": "half_span"},
        half_bar_dims,
        pitch_families,
        set(),
    )
    assert plan_half is not None
    assert len(plan_half["pitch_edits"]) == 1
    assert plan_half["pitch_edits"][0]["new_measurement"] == pytest.approx(220.0)
    # Total change -100 = pitch change (-50) + inner trim change (-50)
    assert plan_half["explicit_delta"] == pytest.approx(-50.0)


def test_asymmetric_chain_anchor_m05_lock_style():
    # Like M05-05-0061: overall 71 = 14 (mounting hole margin) + 21 + 36 (body)
    dims = [
        _make_dim("TOT", 71.0, 0, 50, 71, 50),
        _make_dim("END", 14.0, 0, 20, 14, 20),
        _make_dim("MID", 21.0, 14, 20, 35, 20),
        _make_dim("BODY", 36.0, 35, 20, 71, 20),
    ]
    cplan = plan_chain_and_pitch_for_linear_dim(
        dims[0],
        {"old": 71.0, "new": 80.0, "delta": 9.0, "role": "length"},
        dims,
        [],
        set(),
    )
    assert cplan is not None
    # Cut point must fall inside the longest interior body segment [35..71], never inside [0..14]!
    assert 35.0 <= cplan["anchor_point"][0] <= 71.0


def test_scope_isolation_on_real_65_sheet_dwg():
    doc_dir = Path(r"d:\mechanical-ai-drawing\storage\documents\9.1.05966(Dauphine 32 rnd)-ver17")
    if not (doc_dir / "sheets-v3.json").is_file():
        pytest.skip("9.1.05966 document not present")
    sheets = json.loads((doc_dir / "sheets-v3.json").read_text(encoding="utf-8")).get("items", [])
    graph = json.loads((doc_dir / "part-graph-v1.json").read_text(encoding="utf-8"))

    # Part-specific request naming "Thanh giằng trái" (3A0B2C): must stay strictly part_scoped, NOT all 65 sheets
    scope_part = classify_modification_scope(
        sheet_list=sheets,
        graph_data=graph,
        request_text="sửa chiều dài Thanh giằng trái từ 270 thành 300",
        root_target_ids=None,
        seed_sheet_ids=["3A0B2C"],
        related_sheet_ids=[],
    )
    assert scope_part["mode"] == "part_scoped"
    assert "3A0B2C" in scope_part["allowed_sheet_ids"]
    assert len(scope_part["allowed_sheet_ids"]) < 15

    # Whole-product request: must allow assembly-wide propagation
    scope_all = classify_modification_scope(
        sheet_list=sheets,
        graph_data=graph,
        request_text="thay đổi chiều rộng toàn bộ khung sắt từ 988 thành 800",
        root_target_ids=None,
        seed_sheet_ids=[],
        related_sheet_ids=[],
    )
    assert scope_all["mode"] == "global_assembly"
    assert len(scope_all["allowed_sheet_ids"]) == len(sheets)


def test_safe_bom_and_spec_token_replacements():
    rules = [
        {"old": 988.0, "new": 800.0, "delta": -188.0, "role": "length"},
        {"old": 25.0, "new": 30.0, "delta": 5.0, "role": "thickness"},
        {"old": 32.0, "new": 40.0, "delta": 8.0, "role": "width"},
        {"old": 478.0, "new": 500.0, "delta": 22.0, "role": "length"},
    ]
    assert compute_safe_spec_token_replacements("La dài - sắt tấm 3x25x988mm (Lã)", rules) == "La dài - sắt tấm 3x30x800mm (Lã)"
    # Protects 6x10.5x25mm (terminal small part length) and stock 1000x2000 and Ø25 and SL and M6x25 and 32"
    assert compute_safe_spec_token_replacements("Chỉ chân dưới - sắt đặc 6x10.5x25mm (Cắt)", rules, unmodified_part_keywords={"chi chan duoi"}) == "Chỉ chân dưới - sắt đặc 6x10.5x25mm (Cắt)"
    assert compute_safe_spec_token_replacements("Mã nguyên liệu: 3.1.00025 Sắt tấm 3x1000x2000mm", rules) == "Mã nguyên liệu: 3.1.00025 Sắt tấm 3x1000x2000mm"
    assert compute_safe_spec_token_replacements("Bu lông M6x25 SL: 25 Ø25", rules) == "Bu lông M6x25 SL: 25 Ø25"
    assert compute_safe_spec_token_replacements('La ngắn (Dauphine 32" rnd) - Sắt tấm 3x120x478mm (Lã)', rules) == 'La ngắn (Dauphine 32" rnd) - Sắt tấm 3x120x500mm (Lã)'


def test_dwg_verifier_passes_and_catches_skew(tmp_path):
    src_p = tmp_path / "src.dxf"
    mod_p = tmp_path / "mod.dxf"

    doc_o = ezdxf.new("R2010")
    msp_o = doc_o.modelspace()
    d_o = msp_o.add_linear_dim(base=(50, 80), p1=(0, 0), p2=(100, 0))
    d_o.render()
    dh = str(d_o.dimension.dxf.handle).upper()
    doc_o.saveas(str(src_p))

    doc_m = ezdxf.new("R2010")
    msp_m = doc_m.modelspace()
    d_m = msp_m.add_linear_dim(base=(60, 80), p1=(0, 0), p2=(120, 0))
    d_m.dimension.dxf.handle = dh
    d_m.render()
    doc_m.saveas(str(mod_p))

    prop = {
        "changed_targets": [{"id": "S1"}],
        "autocad_edit_batch": {
            "universal_dimension_edits": [{"target_dim_handle": dh, "new_measurement": 120.0}],
            "text_updates": [],
        },
    }
    rep_ok = verify_modified_dxf_against_plan(src_p, mod_p, prop)
    assert rep_ok["passed"] is True
    assert rep_ok["failed_checks"] == 0

    # Inject target mismatch -> verifier must fail cleanly
    prop_bad = {
        "changed_targets": [{"id": "S1"}],
        "autocad_edit_batch": {
            "universal_dimension_edits": [{"target_dim_handle": dh, "new_measurement": 150.0}],
            "text_updates": [],
        },
    }
    rep_bad = verify_modified_dxf_against_plan(src_p, mod_p, prop_bad)
    assert rep_bad["passed"] is False
    assert rep_bad["failed_checks"] >= 1


def test_offline_ollama_provider_enabled(monkeypatch):
    from backend.services.autonomous_dwg_pipeline import can_run_autonomous_zero_shot

    monkeypatch.setenv("AI_PROVIDER", "ollama")
    monkeypatch.setenv("AI_OFFLINE", "1")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:11435")
    monkeypatch.setenv("OLLAMA_MODEL", "qwen3-vl:4b-instruct")
    # Even if storage doc isn't tested against disk, settings() check inside can_run_autonomous_zero_shot passes provider check cleanly
    try:
        res = can_run_autonomous_zero_shot("9.1.00911(HW-09-042L-PBL)-ver03")
        assert isinstance(res, bool)
    except FileNotFoundError:
        pass


def test_vn_cad_encoding_tcvn3_vni_and_shx_symbols():
    from backend.services.vn_cad_encoding import (
        decode_cad_text,
        encode_cad_text_for_entity,
    )

    # 1. TCVN3 round-trip with .VnTime style
    raw_tcvn3 = "Vµnh mÆt bÝch %%C800"
    decoded = decode_cad_text(raw_tcvn3, font_file=".vntime.ttf", style_name=".VnTime")
    assert decoded == "Vành mặt bích Ø800"
    reencoded = encode_cad_text_for_entity(
        "Vành mặt bích Ø900",
        original_raw=raw_tcvn3,
        font_file=".vntime.ttf",
        style_name=".VnTime",
    )
    assert "%%C900" in reencoded
    assert decode_cad_text(reencoded, font_file=".vntime.ttf", style_name=".VnTime") == "Vành mặt bích Ø900"

    # 2. VNI-Windows round-trip with VNI-Times style
    raw_vni = "Thanh giaèng Ø25"
    decoded_vni = decode_cad_text(raw_vni, font_file="vni-times.ttf", style_name="VNI-Times")
    assert decoded_vni == "Thanh giằng Ø25"
    reencoded_vni = encode_cad_text_for_entity(
        "Thanh giằng Ø30",
        original_raw=raw_vni,
        font_file="vni-times.ttf",
        style_name="VNI-Times",
    )
    assert reencoded_vni == "Thanh giaèng Ø30"

    # 3. SHX font forces %%C / %%P / %%D escapes instead of ? boxes
    shx_out = encode_cad_text_for_entity(
        "16xØ6±0.2 90°",
        original_raw="16xØ5±0.2 90°",
        font_file="isocp.shx",
        style_name="Standard",
    )
    assert shx_out == "16x%%C6%%P0.2 90%%D"

    # 4. TrueType Unicode keeps Unicode symbols unless raw used %% escapes
    ttf_out = encode_cad_text_for_entity(
        "16xØ6±0.2 90°",
        original_raw="16xØ5±0.2 90°",
        font_file="arial.ttf",
        style_name="style1",
    )
    assert ttf_out == "16xØ6±0.2 90°"


def test_arbitrary_dxf_empty_sheet_fallback(tmp_path):
    from backend.services.autonomous_dwg_pipeline import _select_regions_for_targets

    dxf_p = tmp_path / "single_part.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
    d1 = msp.add_linear_dim(base=(100, 130), p1=(0, 100), p2=(200, 100))
    d1.render()
    doc.saveas(str(dxf_p))

    groups = _select_regions_for_targets(
        drawing_map={"auto_regions": [], "views": []},
        targets=[],
        root_target_ids=None,
        request_text="tăng chiều dài từ 200 lên 250",
        source_dxf=dxf_p,
    )
    assert len(groups) == 1
    sh, wb, regs = groups[0]
    assert sh["id"] == "MODEL_SHEET_1"
    assert wb[2] > wb[0] and wb[3] > wb[1]
    assert len(regs) == 1


def test_verifier_handles_shx_percent_c_vs_unicode(tmp_path):
    src_p = tmp_path / "src_shx.dxf"
    mod_p = tmp_path / "mod_shx.dxf"

    for p, txt_val in ((src_p, "5x%%C5%%P0.2"), (mod_p, "5x%%C6%%P0.2")):
        doc = ezdxf.new("R2010")
        doc.styles.add("ISO_SHX", font="isocp.shx")
        msp = doc.modelspace()
        mt = msp.add_mtext(txt_val, dxfattribs={"style": "ISO_SHX"})
        mt.dxf.handle = "A100"
        doc.saveas(str(p))

    prop = {
        "autocad_edit_batch": {
            "universal_dimension_edits": [],
            "text_updates": [{"handle": "A100", "old_text": "5xØ5±0.2", "new_text": "5xØ6±0.2"}],
        }
    }
    rep = verify_modified_dxf_against_plan(src_p, mod_p, prop)
    assert rep["passed"] is True
    assert not any("chưa tìm thấy" in w for w in rep["warnings"])


def test_discover_sheets_mixed_wrapper_insert_unframed_open_and_tcvn3(tmp_path):
    """Verify general sheet discovery handles giant wrappers around INSERT frames,
    mixed framed + unframed sheets in one layout, split/open 4-LINE frames, and TCVN3 title blocks.
    """
    from cad.sheets import discover_sheets

    # 1. Mixed layout: 1 INSERT frame + 1 bordered LWPOLYLINE frame wrapped inside a giant red boundary rect
    #    + 1 completely unframed sheet sitting next to them + 1 open/split 4-LINE frame with TCVN3 title block
    dxf_p = tmp_path / "mixed_all_styles.dxf"
    doc = ezdxf.new("R2010")
    doc.styles.add(".VnArial", font=".vnarial.ttf")

    # Block title frame (like 9.1.06248's block '001')
    blk = doc.blocks.new("FRAME_STD")
    blk.add_lwpolyline([(0, 0), (420, 0), (420, 297), (0, 297)], close=True)
    blk.add_mtext("Tên sản phẩm: Chân bàn\nMã TP: 8.1.00100\nSố tờ : 01/01", dxfattribs={"insert": (280, 20)})

    msp = doc.modelspace()
    # Giant outer wrapper rect enclosing Sheet 1 (INSERT) and Sheet 2 (LWPOLYLINE)
    msp.add_lwpolyline([(-100, -100), (1200, -100), (1200, 500), (-100, 500)], close=True)

    # Sheet 1 (INSERT frame at x=0..420)
    msp.add_blockref("FRAME_STD", (0, 0))
    msp.add_lwpolyline([(50, 80), (250, 80), (250, 200), (50, 200)], close=True)
    d1 = msp.add_linear_dim(base=(150, 220), p1=(50, 200), p2=(250, 200))
    d1.render()

    # Sheet 2 (closed LWPOLYLINE at x=600..1020)
    msp.add_lwpolyline([(600, 0), (1020, 0), (1020, 297), (600, 297)], close=True)
    msp.add_mtext("Tên sản phẩm: Mặt bích\nMã TP: 9.1.00200\nSố tờ : 01/01", dxfattribs={"insert": (880, 20)})
    msp.add_circle((750, 150), radius=45)
    d2 = msp.add_linear_dim(base=(750, 215), p1=(705, 150), p2=(795, 150))
    d2.render()

    # Sheet 3 (UNFRAMED drawing island far right at x=1600..1950, NO border rect, NO INSERT)
    msp.add_lwpolyline([(1620, 60), (1880, 60), (1880, 190), (1620, 190)], close=True)
    msp.add_circle((1750, 125), radius=25)
    msp.add_mtext("Mã TP: 9.1.00300\nTên sản phẩm: Thanh giằng rời\nSố tờ: 01/01", dxfattribs={"insert": (1760, 15)})
    d3 = msp.add_linear_dim(base=(1750, 215), p1=(1620, 190), p2=(1880, 190))
    d3.render()

    # Sheet 4 (Split bottom-edge 4-LINE border with 2mm corner gap + TCVN3 title text at x=2400..2820)
    msp.add_line((2400, 0), (2620, 0))
    msp.add_line((2622, 0), (2820, 0))  # 2mm split gap in bottom frame line
    msp.add_line((2820, 0), (2820, 297))
    msp.add_line((2820, 297), (2400, 297))
    msp.add_line((2400, 297), (2400, 0))
    # TCVN3 text: "M· TP: 9.1.00400 / Tªn s¶n phÈm: Vµnh £Õ / Sè tê: 01/01"
    msp.add_mtext("M· TP: 9.1.00400\nTªn s¶n phÈm: Vµnh £Õ\nSè tê: 01/01", dxfattribs={"insert": (2680, 25), "style": ".VnArial"})
    msp.add_circle((2550, 160), radius=40)
    d4 = msp.add_linear_dim(base=(2550, 220), p1=(2510, 160), p2=(2590, 160))
    d4.render()

    doc.saveas(str(dxf_p))

    sheets = discover_sheets(dxf_p)
    # Must discover ALL 4 real sheets (and reject the giant -100..1200 wrapper!)
    assert len(sheets) == 4, f"Expected 4 sheets, got {len(sheets)}: {[(s['id'], s['name'], s['bbox']) for s in sheets]}"
    all_codes = {c for s in sheets for c in (s.get("source_codes") or [])}
    assert {"8.1.00100", "9.1.00200", "9.1.00300", "9.1.00400"}.issubset(all_codes)
    # Verify TCVN3 title decoded properly
    sheet4 = next(s for s in sheets if "9.1.00400" in (s.get("source_codes") or []))
    assert "Vành" in sheet4["name"]


def test_parse_multi_axis_tuple_shorthand():
    from backend.services.dwg_constraint_solver import parse_explicit_transitions

    trs = parse_explicit_transitions("đổi kích thước khung 711x711x732 thành 710x710x750")
    pairs = {(t["old"], t["new"], t["role"]) for t in trs}
    assert (711.0, 710.0, "length") in pairs
    assert (711.0, 710.0, "width") in pairs
    assert (732.0, 750.0, "height") in pairs


def test_symmetric_arm_hub_arm_decomposition():
    from backend.services.dwg_constraint_solver import _collinear_chain_segments, plan_chain_and_pitch_for_linear_dim

    # Overall plate 711.30 (295.65 arm + 120.0 central hub + 295.65 arm) with ortho offset = 300mm (> 220mm)
    overall = {
        "handle": "D_ALL",
        "measurement": 711.3,
        "orientation": "Horizontal",
        "p1": (0.0, 300.0),
        "p2": (711.3, 300.0),
        "mid": (355.65, 300.0),
        "is_circular": False,
        "ent": None,
    }
    arm_l = {
        "handle": "D_L",
        "measurement": 295.65,
        "orientation": "Horizontal",
        "p1": (0.0, 0.0),
        "p2": (295.65, 0.0),
        "mid": (147.825, 0.0),
        "is_circular": False,
        "ent": None,
    }
    hub = {
        "handle": "D_HUB",
        "measurement": 120.0,
        "orientation": "Horizontal",
        "p1": (295.65, 0.0),
        "p2": (415.65, 0.0),
        "mid": (355.65, 0.0),
        "is_circular": False,
        "ent": None,
    }
    arm_r = {
        "handle": "D_R",
        "measurement": 295.65,
        "orientation": "Horizontal",
        "p1": (415.65, 0.0),
        "p2": (711.3, 0.0),
        "mid": (563.475, 0.0),
        "is_circular": False,
        "ent": None,
    }
    chain = _collinear_chain_segments(overall, [overall, arm_l, hub, arm_r])
    assert [c["handle"] for c in chain] == ["D_L", "D_HUB", "D_R"]

    plan = plan_chain_and_pitch_for_linear_dim(
        dim=overall,
        rule={"old": 711.0, "new": 710.0, "delta": -1.0, "role": "length"},
        sheet_dims=[overall, arm_l, hub, arm_r],
        pitch_families=[],
        already_processed=set(),
    )
    assert plan and "arm_split_edits" in plan
    splits = {e["dim"]["handle"]: e for e in plan["arm_split_edits"]}
    assert set(splits.keys()) == {"D_L", "D_R"}
    # Each arm absorbs half of actual delta (-1.30 / 2 = -0.65 -> 295.0) while keeping 120.0 central hub untouched
    assert splits["D_L"]["new_measurement"] == 295.0
    assert splits["D_R"]["new_measurement"] == 295.0


def test_verifier_strict_tolerance_and_dimension_verifications(tmp_path):
    import ezdxf
    from backend.services.dwg_verifier import verify_modified_dxf_against_plan

    src_p = tmp_path / "src.dxf"
    mod_p = tmp_path / "mod.dxf"

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    d1 = msp.add_linear_dim(base=(0, 750), p1=(0, 0), p2=(711.3, 0), angle=0)
    d1.render()
    d2 = msp.add_linear_dim(base=(0, 800), p1=(0, 0), p2=(295.0, 0), angle=0)
    d2.render()
    doc.saveas(str(src_p))

    # Simulate an unmoved 711.3mm bar when target was 710.0mm (diff = 1.3mm > strict 1.0mm max tol)
    doc.saveas(str(mod_p))

    h1 = str(d1.dimension.dxf.handle).upper()
    h2 = str(d2.dimension.dxf.handle).upper()
    rep = verify_modified_dxf_against_plan(
        src_p,
        mod_p,
        {
            "autocad_edit_batch": {
                "universal_dimension_edits": [],
                "dimension_verifications": [
                    {"handle": h1, "expected_measurement": 710.0},
                    {"handle": h2, "expected_measurement": 295.0},
                ],
                "text_updates": [],
            },
            "changed_targets": [],
        },
    )
    assert rep["passed"] is False
    assert rep["failed_checks"] == 1
    assert any(h1 in f for f in rep["failures"])


def test_propagate_deduplicates_overlapping_parallel_dims(tmp_path):
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _propagate_edits_across_all_dwg_sheets

    dxf_p = tmp_path / "nested_height.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (1000, 0), (1000, 1000), (0, 1000)], close=True)
    # Elevation view with connected base, column, and top plate: outer 732 + inner 727
    msp.add_line((380, 100), (470, 100))
    msp.add_line((400, 100), (400, 827))
    msp.add_line((450, 100), (450, 832))
    msp.add_line((380, 827), (470, 827))
    msp.add_line((380, 832), (470, 832))
    d_inner = msp.add_linear_dim(base=(320, 400), p1=(400, 100), p2=(400, 827), angle=90)
    d_inner.render()
    d_outer = msp.add_linear_dim(base=(260, 400), p1=(450, 100), p2=(450, 832), angle=90)
    d_outer.render()
    doc.saveas(str(dxf_p))

    h_in = str(d_inner.dimension.dxf.handle).upper()
    h_out = str(d_outer.dimension.dxf.handle).upper()
    sh = {"id": "S1", "name": "Test Sheet", "bbox": [0.0, 0.0, 1000.0, 1000.0], "views": []}
    batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_p,
        drawing_map={"views": []},
        all_sheets={"S1": sh},
        targets=[sh],
        root_target_ids=None,
        request_text="thay đổi chiều cao từ 732 thành 750",
        edit_batch={"universal_dimension_edits": [], "text_updates": []},
        dim_lookup={},
        dim_handle_to_sheet={},
    )
    edited_h = [str(e.get("target_dim_handle") or "").upper() for e in (batch.get("universal_dimension_edits") or [])]
    # Only the outer dimension (732->750) should drive geometric stretch; nested 727->745 is demoted to refresh+verify
    assert edited_h == [h_out]
    verif_h = {str(v.get("handle") or "").upper(): v["expected_measurement"] for v in (batch.get("dimension_verifications") or [])}
    assert verif_h.get(h_in) == 745.0


def test_dxf_entity_bbox_shallow_large_radius_arc():
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import _dxf_entity_bbox

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Gentle tapered arc with R=2246.6mm spanning ~149.5mm vertically
    arc = msp.add_arc(center=(4263.3, 774.8), radius=2246.6, start_angle=0.04, end_angle=3.86)
    bb = _dxf_entity_bbox(arc, doc=doc)
    assert bb is not None
    w = bb[2] - bb[0]
    h = bb[3] - bb[1]
    assert w < 20.0, f"Shallow arc width should be tight, got {w}"
    assert 140.0 <= h <= 160.0, f"Shallow arc height should match endpoints ~150mm, got {h}"


def test_chain_case_c_vertical_keeps_bottom_base_stationary():
    from backend.services.dwg_constraint_solver import plan_chain_and_pitch_for_linear_dim

    # Top-to-bottom drawn vertical dim (p1.y = 1200 > p2.y = 468): Case C must select xline2 so bottom y=468 stays fixed
    overall_top_down = {
        "handle": "V_ALL",
        "measurement": 732.0,
        "orientation": "Vertical",
        "p1": (500.0, 1200.0),
        "p2": (500.0, 468.0),
        "mid": (500.0, 834.0),
        "is_circular": False,
        "ent": None,
    }
    stem = {
        "handle": "V_STEM",
        "measurement": 727.0,
        "orientation": "Vertical",
        "p1": (540.0, 468.0),
        "p2": (540.0, 1195.0),
        "mid": (540.0, 831.5),
        "is_circular": False,
        "ent": None,
    }
    top_plate = {
        "handle": "V_TOP",
        "measurement": 5.0,
        "orientation": "Vertical",
        "p1": (540.0, 1195.0),
        "p2": (540.0, 1200.0),
        "mid": (540.0, 1197.5),
        "is_circular": False,
        "ent": None,
    }
    plan = plan_chain_and_pitch_for_linear_dim(
        dim=overall_top_down,
        rule={"old": 732.0, "new": 750.0, "delta": 18.0, "role": "height"},
        sheet_dims=[overall_top_down, stem, top_plate],
        pitch_families=[],
        already_processed=set(),
    )
    assert plan is not None
    assert plan["anchor_mode"] == "xline2"


def test_topological_graph_and_scipy_multi_zone_stretch_solver():
    import ezdxf
    from backend.services.vlm_constraint_graph_service import (
        build_topological_constraint_graph,
        solve_multi_zone_stretch_constraints,
    )

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Loose 4-line rectangular plate 100x40 (loose primitives, NOT a closed polyline!)
    msp.add_line((0, 0), (100, 0))
    msp.add_line((100, 0), (100, 40))
    msp.add_line((100, 40), (0, 40))
    msp.add_line((0, 40), (0, 0))
    # Right bolt hole at x=80 (20mm from right edge x=100)
    msp.add_circle((80, 20), radius=4.0)
    # Dimensions: overall 100mm & right margin 20mm
    d_all = msp.add_linear_dim(base=(50, 60), p1=(0, 40), p2=(100, 40), angle=0)
    d_all.render()
    d_edge = msp.add_linear_dim(base=(90, 52), p1=(80, 20), p2=(100, 40), angle=0)
    d_edge.render()

    bundle = build_topological_constraint_graph(doc, (-20.0, -20.0, 200.0, 120.0))
    roles = {c["cluster_id"]: c["role"] for c in bundle["clusters"]}
    assert "structural_part" in roles.values()
    assert "bolt_hole" in roles.values()
    plate_cid = next(cid for cid, r in roles.items() if r == "structural_part")
    hole_cid = next(cid for cid, r in roles.items() if r == "bolt_hole")
    assert (plate_cid, hole_cid) in bundle["containment"]

    # Command: increase overall length 100 -> 150 (+50mm) while keeping right margin 20 -> 20 (0mm change)
    solved = solve_multi_zone_stretch_constraints(
        bundle,
        dim_rules=[{"old": 100.0, "new": 150.0, "delta": 50.0}],
        axis="Horizontal",
        fixed_cluster_ids=None,
    )
    assert solved["status"] == "optimal"
    # Plate stretches by 50mm (delta_max - delta_min == +50), bolt hole stays circular (delta_min == delta_max)
    # and rides +50mm rigidly along with the right edge!
    p_shift = solved["cluster_shifts"][plate_cid]
    h_shift = solved["cluster_shifts"][hole_cid]
    assert abs((p_shift["delta_max"] - p_shift["delta_min"]) - 50.0) <= 0.1
    assert abs(h_shift["delta_min"] - h_shift["delta_max"]) <= 1e-4
    assert abs((h_shift["delta_min"] - p_shift["delta_max"])) <= 0.1
    # Cut zone on plate must clear the hole at x=80 (so cut_coord < 76)
    assert solved["cut_zones"]
    assert solved["cut_zones"][0]["cut_coordinate"] < 76.0


def test_vlm_diff_self_check_detects_broken_contour_and_passes_clean(tmp_path):
    import ezdxf
    from backend.services.vlm_constraint_graph_service import run_vlm_diff_self_check

    src_p = tmp_path / "src.dxf"
    bad_p = tmp_path / "bad.dxf"
    good_p = tmp_path / "good.dxf"

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((0, 0), (0, 50))
    msp.add_line((0, 50), (100, 50))
    doc.saveas(str(src_p))

    # Simulate broken contour: move horizontal line end away leaving 10mm gap at (0,50)
    doc_bad = ezdxf.readfile(str(src_p))
    for e in doc_bad.modelspace().query("LINE"):
        if e.dxf.end.x == 100:
            e.dxf.start = (0, 60, 0)
            e.dxf.end = (100, 60, 0)
    doc_bad.saveas(str(bad_p))

    rep_bad = run_vlm_diff_self_check(src_p, bad_p, None, None, (-10, -10, 150, 100), use_vlm=False)
    assert rep_bad["passed"] is False
    assert rep_bad["broken_contour_pairs"] >= 1
    assert any(d["defect_type"] == "BROKEN_CONTOUR" for d in rep_bad["defects"])

    # Simulate connected stretch: both lines share extended vertex (0, 60)
    doc_good = ezdxf.readfile(str(src_p))
    for e in doc_good.modelspace().query("LINE"):
        if e.dxf.start.x == 0 and e.dxf.end.x == 0:
            e.dxf.end = (0, 60, 0)
        elif e.dxf.end.x == 100:
            e.dxf.start = (0, 60, 0)
            e.dxf.end = (100, 60, 0)
    doc_good.saveas(str(good_p))

    rep_good = run_vlm_diff_self_check(src_p, good_p, None, None, (-10, -10, 150, 100), use_vlm=False)
    assert rep_good["passed"] is True
    assert rep_good["broken_contour_pairs"] == 0


def test_annotated_graph_overlay_and_batch_catalog(tmp_path):
    import ezdxf
    from PIL import Image
    from backend.services.vlm_constraint_graph_service import (
        build_topological_constraint_graph,
        render_annotated_graph_overlay,
    )
    from backend.services.batch_multimodal_pipeline import index_and_classify_documents

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((10, 10), (90, 10))
    msp.add_line((90, 10), (90, 50))
    msp.add_circle((50, 30), radius=5.0)
    bundle = build_topological_constraint_graph(doc, (0.0, 0.0, 100.0, 60.0))

    base_png = tmp_path / "base.png"
    out_png = tmp_path / "overlay.png"
    Image.new("RGB", (600, 360), (15, 23, 42)).save(base_png)
    res_p = render_annotated_graph_overlay(base_png, (0.0, 0.0, 100.0, 60.0), bundle, out_png)
    assert res_p.is_file() and res_p.stat().st_size > 1000

    cat = index_and_classify_documents(document_ids=["9.1.06248(36D Bistrotable)-ver01"])
    assert cat["total"] == 1
    assert cat["items"][0]["sheet_count"] == 2


def test_mixed_intent_and_cross_view_consensus():
    cand_dims = [
        _make_dim("H1", 732.0, 0, 0, 0, 732, "Vertical"),
        _make_dim("W1", 711.0, 0, 0, 711, 0, "Horizontal"),
        _make_dim("W2", 711.0, 0, 100, 711, 100, "Horizontal"),
    ]
    # Mixed explicit ("từ X đổi thành Y") + relative ("tăng ... thêm 9mm")
    t_mixed = resolve_request_transitions(
        "chiều cao từ 732 đổi thành 750, tăng chiều rộng thêm 9mm",
        candidate_dims=cand_dims,
    )
    assert any(x["old"] == pytest.approx(732.0) and x["new"] == pytest.approx(750.0) for x in t_mixed)
    assert any(x["old"] == pytest.approx(711.0) and x["new"] == pytest.approx(720.0) for x in t_mixed)

    # Shorthand clauses ("cao 750, rộng 720") and tuple target ("đổi thành 720x720x750")
    t_short = resolve_request_transitions("cao 750, rộng 720", candidate_dims=cand_dims)
    assert any(x["old"] == pytest.approx(732.0) and x["new"] == pytest.approx(750.0) for x in t_short)
    assert any(x["old"] == pytest.approx(711.0) and x["new"] == pytest.approx(720.0) for x in t_short)

    t_tup = resolve_request_transitions("đổi thành 720x720x750", candidate_dims=cand_dims)
    assert any(x["old"] == pytest.approx(711.0) and x["new"] == pytest.approx(720.0) for x in t_tup)
    assert any(x["old"] == pytest.approx(732.0) and x["new"] == pytest.approx(750.0) for x in t_tup)

    # Cross-view consensus: 119.4 repeated 6 times across 3 views beats a 1-off 270.0 outlier
    m05_like = [
        {**_make_dim("OUTLIER", 270.0, 0, 0, 270, 0, "Horizontal"), "view_id": "V9"},
    ] + [
        {**_make_dim(f"L{i}", 119.4, 0, i * 10, 119.4, i * 10, "Horizontal"), "view_id": f"V{i % 3}"}
        for i in range(6)
    ]
    t_m05 = resolve_request_transitions("tăng chiều dài thêm 9mm", candidate_dims=m05_like)
    assert len(t_m05) == 1
    assert t_m05[0]["old"] == pytest.approx(119.4) and t_m05[0]["new"] == pytest.approx(128.4)


def test_assembly_ui_focus_does_not_drop_sister_sheets():
    sheets = [
        {"id": "40AC37", "name": "Khung sắt 711x711x727mm - 36D Bistrotable"},
        {"id": "frame_4075E2_4045A9", "name": "Tờ chi tiết 02"},
    ]
    scope = classify_modification_scope(
        sheet_list=sheets,
        graph_data=None,
        request_text="thay đổi chiều cao từ 732 thành 750 , chiều rộng từ 711 thành 720",
        root_target_ids=["40AC37"],
        seed_sheet_ids=[],
        related_sheet_ids=[],
    )
    assert scope["mode"] == "global_assembly"
    assert set(scope["allowed_sheet_ids"]) == {"40AC37", "frame_4075E2_4045A9"}


def test_filter_safe_ai_text_updates_blocks_empty_old_text_and_hallucinated_table_cells():
    from backend.services.autonomous_dwg_pipeline import _filter_safe_ai_text_updates

    updates = [
        {"handle": "40765B", "old_text": "Mặt khung - Sắt tấm 5x711x711mm", "new_text": "Mặt khung - Sắt tấm 5x720x720mm"}
    ]
    seen_tu = {("40765B", "Mặt khung - Sắt tấm 5x711x711mm")}
    ai_updates = [
        # Hallucinated cell #6,0 with empty old_text (what clobbered STT '15')
        {"handle": "40765B#6,0", "old_text": "", "new_text": "Khung sắt 720x720x750mm"},
        # Empty old_text on TEXT entity must also be blocked
        {"handle": "407777", "old_text": "", "new_text": "750mm"},
        # Hallucinated cell #6,0 with non-empty old_text against an already-synced table must be blocked
        {"handle": "40765B#6,0", "old_text": "15", "new_text": "Khung sắt 720x720x750mm"},
        # Legitimate non-empty verified TEXT update passes through
        {"handle": "408888", "old_text": "727mm", "new_text": "745mm"},
    ]
    _filter_safe_ai_text_updates(
        existing_text_updates=ai_updates,
        updates=updates,
        seen_tu=seen_tu,
        table_handles={"40765B"},
        table_texts_by_handle={"40765B": ["mặt khung - sắt tấm 5x711x711mm"]},
    )
    assert len(updates) == 2
    assert updates[1]["handle"] == "408888"


def test_cross_dwg_angular_ignore_parent_chain_and_thread_protection():
    from backend.services.autonomous_dwg_pipeline import _filter_safe_ai_text_updates

    # 1) Angular 270 deg must be ignored and overall parent chain 71 (=14+21+36) must beat frequent detail 20.0
    m05_cands = [
        {**_make_dim("ANG1", 270.0, 0, 0, 270, 0, "Aligned"), "dimtype": 34, "text_override": "<>"},
        {**_make_dim("BODY_SUM", 71.0, 0, 50, 71, 50, "Horizontal"), "view_id": "V1"},
        {**_make_dim("BODY_SUM2", 71.0, 0, 60, 71, 60, "Horizontal"), "view_id": "V2"},
        _make_dim("S1", 14.0, 0, 10, 14, 10, "Horizontal"),
        _make_dim("S2", 21.0, 14, 10, 35, 10, "Horizontal"),
        _make_dim("S3", 36.0, 35, 10, 71, 10, "Horizontal"),
    ] + [_make_dim(f"DET_{i}", 20.0, 0, 0, 20, 0, "Horizontal") for i in range(10)]
    tr = resolve_request_transitions("tăng chiều dài thêm 9mm", candidate_dims=m05_cands)
    assert len(tr) == 1
    assert tr[0]["old"] == pytest.approx(71.0) and tr[0]["new"] == pytest.approx(80.0)

    # 2) Thread/note identifiers (M4X20L, Dim20) and bar stock (x3000) stay untouched,
    #    while multi-axis dimensions (711x711x732mm, D277xD479x727mm) update EVERY token
    rules_20 = [{"old": 20.0, "new": 29.0, "delta": 9.0, "role": "length"}]
    assert compute_safe_spec_token_replacements("M4X20L | M6X20L | Dim20 | 10x10x3000", rules_20) == "M4X20L | M6X20L | Dim20 | 10x10x3000"

    rules_bistro = [
        {"old": 732.0, "new": 750.0, "delta": 18.0, "role": "height"},
        {"old": 727.0, "new": 745.0, "delta": 18.0, "role": "height"},
        {"old": 711.0, "new": 720.0, "delta": 9.0, "role": "length"},
    ]
    assert compute_safe_spec_token_replacements("Khung sắt 711x711x732mm - 36D Bistrotable", rules_bistro) == "Khung sắt 720x720x750mm - 36D Bistrotable"
    assert compute_safe_spec_token_replacements("Mặt khung - Sắt tấm 5x711x711mm (Sơn đen)", rules_bistro) == "Mặt khung - Sắt tấm 5x720x720mm (Sơn đen)"
    assert compute_safe_spec_token_replacements("Chân khung sắt D277xD479x727mm (Sơn màu Bronze)", rules_bistro) == "Chân khung sắt D277xD479x745mm (Sơn màu Bronze)"

    # 3) Hallucinated AI edits changing x3000 -> x3009 or M4X20L -> M4X29L are blocked when rules exist
    ups = []
    _filter_safe_ai_text_updates(
        existing_text_updates=[
            {"handle": "H1", "old_text": "3.2.00037 Thau vuông đặc 10x10x3000", "new_text": "3.2.00037 Thau vuông đặc 10x10x3009"},
            {"handle": "H2", "old_text": "M4X20L", "new_text": "M4X29L"},
            {"handle": "H3", "old_text": "Thân khóa dài 71mm", "new_text": "Thân khóa dài 80mm"},
        ],
        updates=ups,
        seen_tu=set(),
        rules=[{"old": 71.0, "new": 80.0, "delta": 9.0, "role": "length"}],
    )
    assert [u["handle"] for u in ups] == ["H3"]


def test_real_plan_multi_clause_interpretation_complete_on_9106248():
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot
    from backend.services import catalog_service as storage

    doc_id = "9.1.06248(36D Bistrotable)-ver01"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("9.1.06248 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    prop = plan_autonomous_zero_shot(
        document_id=doc_id,
        targets=sheets,
        request_text="thay đổi chiều cao từ 732 thành 750 , chiều rộng từ 711 thành 720",
    )
    assert prop is not None
    # Clean up temp _auto3d dir
    import shutil
    shutil.rmtree(storage.folder(doc_id) / "change-plans" / f"_auto3d_{prop['id']}", ignore_errors=True)

    ri = prop.get("request_interpretation") or {}
    clauses = ri.get("clauses") or []
    assert len(clauses) == 2
    assert any(c.get("dimension") == "height" and c.get("before_mm") == pytest.approx(732.0) and c.get("target_mm") == pytest.approx(750.0) for c in clauses)
    assert any(c.get("dimension") == "width" and c.get("before_mm") == pytest.approx(711.0, abs=0.5) and c.get("target_mm") == pytest.approx(720.0) for c in clauses)

    prim = [d for d in (prop.get("sub_request_details") or []) if d.get("is_user_requested")]
    assert len(prim) == 2
    # Internal derived arm splits (295.65 -> 300) must NOT steal primary slot or claim 'height'
    arms = [d for d in (prop.get("sub_request_details") or []) if d.get("before_mm") == pytest.approx(295.65)]
    assert len(arms) == 4
    assert all(not a.get("is_user_requested") for a in arms)
    assert all(a.get("dimension_name") != "Chiều cao" for a in arms)


def test_transitive_ancestor_cascade_and_parent_stack_on_9100957():
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot
    from backend.services import catalog_service as storage
    import shutil

    doc_id = "9.1.00957(M06-05-0035)-ver02"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("9.1.00957 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    prop = plan_autonomous_zero_shot(
        document_id=doc_id,
        targets=sheets,
        request_text="thay đổi chi tiết số 2 từ 225 thành 230",
    )
    assert prop is not None
    shutil.rmtree(storage.folder(doc_id) / "change-plans" / f"_auto3d_{prop['id']}", ignore_errors=True)

    changed_ids = {t.get("id") for t in (prop.get("changed_targets") or [])}
    # Must cascade across Ct2 -> C1 -> C3 -> C6 -> Khung tong + 16148F, while isolating unrelated leaf parts (e.g. Ct10/Ct11/Ct12)
    for expected_sid in ("20362B", "203931", "203ECA", "223F88", "223FEC", "228E4F", "228EB3", "228F17", "22F4C6", "16148F"):
        assert expected_sid in changed_ids
    assert "2199A6" not in changed_ids  # Ct10 La dai unrelated

    eb = prop.get("autocad_edit_batch") or {}
    u_vals = {round(float(u["new_measurement"]), 1) for u in (eb.get("universal_dimension_edits") or [])}
    assert 230.0 in u_vals
    assert 252.0 in u_vals
    assert 255.0 in u_vals

    tu_new = " | ".join(str(t.get("new_text") or "") for t in (eb.get("text_updates") or []))
    assert "20x32x230mm" in tu_new
    assert "20x32x252mm" in tu_new
    assert "252x500x710mm" in tu_new
    assert "255x500x710mm" in tu_new
    assert "710 x 500 x 255mm" in tu_new

    # 3D isometric edge lines (2034D5/2034D9) must not leak into 20355E's 2D stretch scope
    ue_20355E = next((u for u in (eb.get("universal_dimension_edits") or []) if u.get("target_dim_handle") == "20355E"), None)
    assert ue_20355E is not None
    assert "2034D5" not in set(ue_20355E.get("scope_entity_handles") or [])
    assert "2034D9" not in set(ue_20355E.get("scope_entity_handles") or [])

    # sub_request_details must start from user-requested root Ct2 (20362B) -> assemblies -> top product
    sub_ds = prop.get("sub_request_details") or []
    assert sub_ds and sub_ds[0].get("sheet_id") == "20362B" and sub_ds[0].get("is_user_requested") is True
    assert sub_ds[0].get("stt") == "Ct2"
    sub_sids = [d.get("sheet_id") for d in sub_ds]
    assert sub_sids.index("20362B") < sub_sids.index("203931") < sub_sids.index("223F88") < sub_sids.index("16148F")

    # affected_components must distinguish roles and provide concrete change_detail per sheet
    ac_by_sid = {c.get("sheet_id"): c for c in (prop.get("affected_components") or [])}
    assert ac_by_sid["20362B"]["role"] == "Chi tiết gốc (User yêu cầu)"
    assert ac_by_sid["203931"]["role"] == "Cụm lắp ráp liên quan"
    assert ac_by_sid["16148F"]["role"] == "Khung tổng thể / Sản phẩm"
    assert all(bool(c.get("change_detail")) for c in (prop.get("affected_components") or []))


def test_index0_dim_override_and_wall_span_wall_chain_solver():
    from backend.services.dwg_constraint_solver import (
        compute_safe_spec_token_replacements,
        plan_chain_and_pitch_for_linear_dim,
    )

    rules = [{"old": 705.0, "new": 755.0, "delta": 50.0, "role": "length"}]
    assert compute_safe_spec_token_replacements("705", rules) == "755"
    assert (
        compute_safe_spec_token_replacements(r"705{\H0.7x;\S+0.5^ ;}", rules)
        == r"755{\H0.7x;\S+0.5^ ;}"
    )

    # Fixed 32mm tube walls flanking a 646mm span must stretch ONLY the 646mm central span, never 32->57
    dims = [
        {"handle": "W1", "measurement": 32.0, "orientation": "Horizontal", "is_circular": False, "p1": (0.0, 0.0), "p2": (32.0, 0.0), "mid": (16.0, 0.0)},
        {"handle": "SPAN", "measurement": 646.0, "orientation": "Horizontal", "is_circular": False, "p1": (32.0, 0.0), "p2": (678.0, 0.0), "mid": (355.0, 0.0)},
        {"handle": "W2", "measurement": 32.0, "orientation": "Horizontal", "is_circular": False, "p1": (678.0, 0.0), "p2": (710.0, 0.0), "mid": (694.0, 0.0)},
        {"handle": "TOT", "measurement": 710.0, "orientation": "Horizontal", "is_circular": False, "p1": (0.0, -20.0), "p2": (710.0, -20.0), "mid": (355.0, -20.0)},
    ]
    cp = plan_chain_and_pitch_for_linear_dim(
        dim=dims[3],
        rule={"old": 710.0, "new": 760.0, "delta": 50.0, "role": "parent_stack"},
        sheet_dims=dims,
        pitch_families=[],
        already_processed=set(),
    )
    assert cp and cp.get("arm_split_edits")
    assert len(cp["arm_split_edits"]) == 1
    assert cp["arm_split_edits"][0]["dim"]["handle"] == "SPAN"
    assert cp["arm_split_edits"][0]["new_measurement"] == 696.0


def test_single_part_downward_and_3d_override_sync_on_9100957():
    import json
    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import (
        _propagate_edits_across_all_dwg_sheets,
        resolve_3d_part_and_related_sheets,
    )

    doc_id = "9.1.00957(M06-05-0035)-ver02"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("9.1.00957 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    dxf_path = storage.folder(doc_id) / storage.read_status(doc_id)["dxf"]
    dm_path = storage.folder(doc_id) / "drawing_map.json"
    dm = json.loads(dm_path.read_text(encoding="utf-8")) if dm_path.is_file() else {"views": [], "auto_regions": []}
    all_sheets = {sh["id"]: sh for sh in sheets}

    # Case 1: Edit Ct10 (705->755) -> must sync C4 (332/696), Ct9 (223C5B->332), 219DB5/22BC6A/22E8BA 3D overrides, and never stretch 32->57
    dep10 = resolve_3d_part_and_related_sheets(doc_id, sheets, ["2199A6", "219A0A"], "thay đổi chi tiết số 10 từ 705 thành 755")
    eb10, _, dsh10, _ = _propagate_edits_across_all_dwg_sheets(
        dxf_path, dm, all_sheets, sheets, ["2199A6", "219A0A"], "thay đổi chi tiết số 10 từ 705 thành 755",
        {"universal_dimension_edits": [], "text_updates": [], "dimension_handles_to_refresh": []},
        {}, {}, document_id=doc_id, dep_info=dep10,
    )
    ue10_by_h = {u["target_dim_handle"]: round(float(u["new_measurement"]), 1) for u in eb10["universal_dimension_edits"]}
    assert 57.0 not in ue10_by_h.values()
    assert ue10_by_h.get("223C5B") == 332.0
    assert ue10_by_h.get("203499") == 332.0 and ue10_by_h.get("20349B") == 332.0
    assert "20349E" not in ue10_by_h  # split-sum parent deduped to VERIFs
    tu10_by_h = {t["handle"]: t["new_text"] for t in eb10["text_updates"]}
    assert tu10_by_h.get("219DB5") == r"755{\H0.7x;\S+0.5^ ;}"
    assert tu10_by_h.get("22BC6A") == "755"
    assert tu10_by_h.get("22E8BA") == "755"

    # Case 2: Edit Ct8 (436->486) -> must sync Ct11 (441->491), C5 (545), 16148F (550), 3D overrides 495/500->545/550, and never stretch 32->57
    dep8 = resolve_3d_part_and_related_sheets(doc_id, sheets, ["203D70"], "thay đổi chi tiết số 8 từ 436 thành 486")
    eb8, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        dxf_path, dm, all_sheets, sheets, ["203D70"], "thay đổi chi tiết số 8 từ 436 thành 486",
        {"universal_dimension_edits": [], "text_updates": [], "dimension_handles_to_refresh": []},
        {}, {}, document_id=doc_id, dep_info=dep8,
    )
    ue8_by_h = {u["target_dim_handle"]: round(float(u["new_measurement"]), 1) for u in eb8["universal_dimension_edits"]}
    assert 57.0 not in ue8_by_h.values()
    assert ue8_by_h.get("22180A") == 491.0 and ue8_by_h.get("21FCA6") == 491.0
    tu8_by_h = {t["handle"]: t["new_text"] for t in eb8["text_updates"]}
    assert tu8_by_h.get("22BC80") == "545"
    assert tu8_by_h.get("22E88E") == "550"
    assert tu8_by_h.get("22E8A4") == "545"


def test_project_analyze_avoids_false_stt_collision():
    from backend.services.multi_document_service import analyze_project
    from backend.services import catalog_service as storage

    if not (storage.folder("9.1.00957(M06-05-0035)-ver02") / "status.json").is_file():
        pytest.skip("9.1.00957 document not present")
    res = analyze_project(None, "thay đổi chi tiết số 2 từ 225 thành 230")
    affected_names = [d["filename"] for d in res["affected_documents"]]
    assert affected_names == ["9.1.00957(M06-05-0035)-ver02.dwg"]


def test_is_enclosure_subframe_and_3d_isometric_sync_on_9100957():
    import json
    import ezdxf
    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import (
        _is_enclosure_subframe,
        plan_autonomous_zero_shot,
    )

    doc_mem = ezdxf.new("R2010")
    msp = doc_mem.modelspace()
    subframe = msp.add_lwpolyline([(0, 0), (1790, 0), (1790, 1350), (0, 1350)], close=True)
    part_plate = msp.add_lwpolyline([(100, 100), (810, 100), (810, 600), (100, 600)], close=True)
    assert _is_enclosure_subframe(subframe, (0.0, 0.0, 1790.0, 1350.0), 3558.0, 2185.0) is True
    assert _is_enclosure_subframe(part_plate, (100.0, 100.0, 810.0, 600.0), 3558.0, 2185.0) is False

    doc_id = "9.1.00957(M06-05-0035)-ver02"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("9.1.00957 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    s_22F4C6 = [s for s in sheets if s["id"] == "22F4C6"]
    plan = plan_autonomous_zero_shot(doc_id, targets=s_22F4C6, request_text="Mã 8.1.02800.026: thay đổi chi tiết số 2 từ 225 thành 230")
    batch = plan["autocad_edit_batch"]

    u_map = {u["target_dim_handle"]: u for u in batch.get("universal_dimension_edits", [])}
    assert "23E512" in u_map
    assert "201443" not in set(u_map["23E512"].get("scope_entity_handles") or [])

    isos = batch.get("isometric_stretches") or []
    assert len(isos) >= 20
    # Native Python floats only (JSON serializable) and only 22E878 attached for vertical 3D dim
    json.dumps(isos)
    dim_handles = {op.get("dim_handle") for op in isos if op.get("dim_handle")}
    assert dim_handles == {"22E878"}
    all_iso_handles = {h for op in isos for h in (op.get("target_handles") or [])}
    # 20362B 3D Polyline3d edges + 203931 top-right cap lines must all be synchronized
    assert {"20352B", "203530", "203539", "203541"}.issubset(all_iso_handles)
    assert {"203885", "203890", "20389C", "20389D", "20389E", "20389F"}.issubset(all_iso_handles)


def test_author_placeholder_and_resolve():
    from backend.services import database_service as database

    assert database.is_placeholder_author("") is True
    assert database.is_placeholder_author("AI CAD") is True
    assert database.is_placeholder_author("Kỹ sư Thiết kế") is True
    assert database.is_placeholder_author("Nguyễn Văn A") is False

    name, uname, role = database.resolve_author("  Nguyễn Văn A  ", "nguyenvana", "Kỹ sư")
    assert name == "Nguyễn Văn A"
    assert uname == "nguyenvana"
    assert role == "Kỹ sư"


def test_admin_employee_edit_history(tmp_path, monkeypatch):
    import json
    import sqlite3
    from contextlib import contextmanager
    from backend.services import catalog_service as storage
    from backend.services import database_service as database

    db_file = tmp_path / "test_edits.sqlite3"
    docs_root = tmp_path / "documents"
    rev_dir = docs_root / "doc1" / "revisions" / "rev1"
    rev_dir.mkdir(parents=True, exist_ok=True)
    (docs_root / "doc1" / "status.json").write_text(json.dumps({"filename": "test_frame.dwg"}), encoding="utf8")
    (rev_dir / "revision.json").write_text(json.dumps({
        "id": "rev1",
        "status": "exported",
        "author_name": "Trần Văn B",
        "author_username": "tranvanb",
        "author_role": "engineer",
        "user_request": "Đổi chiều dài 500 thành 550",
        "changed_targets": [{"id": "s1", "name": "Khung chính"}],
        "created_at": 1700000000.0,
    }), encoding="utf8")

    monkeypatch.setattr(storage, "ROOT", docs_root)

    @contextmanager
    def _tmp_conn(*, initialize_schema=False):
        raw = sqlite3.connect(db_file)
        raw.execute("PRAGMA foreign_keys=ON")
        db = database.Database(raw, "sqlite")
        if initialize_schema:
            database.initialize(db)
        try:
            yield db
            raw.commit()
        finally:
            raw.close()

    monkeypatch.setattr(database, "connection", _tmp_conn)
    with _tmp_conn(initialize_schema=True):
        pass

    res = database.list_employee_edit_history(limit=50)
    assert res["total"] == 1
    assert res["items"][0]["author_name"] == "Trần Văn B"
    assert res["items"][0]["document_name"] == "test_frame.dwg"
    assert res["items"][0]["changed_count"] == 1

    res_filtered = database.list_employee_edit_history(limit=50, author="tranvanb", query="550")
    assert res_filtered["total"] == 1
    assert database.list_employee_edit_history(limit=50, author="other")["total"] == 0


def test_top_assembly_continuation_and_coassembled_sync_on_9108557():
    import json
    from backend.services import catalog_service as storage
    from backend.services.document_request_service import resolve_request
    from backend.services.autonomous_dwg_pipeline import (
        resolve_3d_part_and_related_sheets,
        _propagate_edits_across_all_dwg_sheets,
    )

    doc_id = "9.1.08557(HW-09-417L-PBL-0191)-ver01"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("9.1.08557 document not present")

    req = "đổi chi tiết số 3 từ 359.5 thành 370"
    resolved = resolve_request(doc_id, req)
    target_ids = [t["id"] for t in resolved.get("targets") or []]
    # Must resolve detail sheets + BOM sheets + assembly continuation geometry sheets (BA95, B4B1, 8782)
    for expected in ("EFA7", "147F1", "15AEC", "C1B2", "17E65", "BA95", "B4B1", "8782"):
        assert expected in target_ids

    sheets = storage.load_fresh_sheets(doc_id)
    all_sheets = {s["id"]: s for s in sheets}
    dxf_path = storage.folder(doc_id) / storage.read_status(doc_id)["dxf"]
    dm_path = storage.folder(doc_id) / "drawing_map.json"
    dm = json.loads(dm_path.read_text(encoding="utf-8")) if dm_path.is_file() else {"views": [], "auto_regions": []}

    dep = resolve_3d_part_and_related_sheets(doc_id, resolved["targets"], target_ids, req)
    eb, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        dxf_path,
        dm,
        all_sheets,
        resolved["targets"],
        target_ids,
        "Mã 8.1.07927.003: " + req,
        {"universal_dimension_edits": [], "text_updates": [], "dimension_handles_to_refresh": []},
        {},
        {},
        document_id=doc_id,
        dep_info=dep,
    )
    ue_by_h = {u["target_dim_handle"]: round(float(u["new_measurement"]), 2) for u in eb["universal_dimension_edits"]}
    assert ue_by_h.get("EFA8") == 370.0 and ue_by_h.get("147F2") == 370.0
    assert ue_by_h.get("A07A") == 417.5 and ue_by_h.get("A7B0") == 400.53
    assert ue_by_h.get("D2BC") == 350.53 and ue_by_h.get("10EAD") == 376.03
    assert "9A04" not in ue_by_h  # 367mm height is orthogonal and must stay unchanged

    scope_by_h = {u["target_dim_handle"]: set(u.get("scope_entity_handles") or []) for u in eb["universal_dimension_edits"]}
    assert "D640" in scope_by_h.get("D2BC", set())
    assert "D964" in scope_by_h.get("D955", set())

    bdef_names = {b["block_name"] for b in eb.get("block_deformations", [])}
    assert {"ETRT", "*U618", "*U620", "*U636"}.issubset(bdef_names)
    nest_by_p = {n["parent_block_name"]: len(n["placements"]) for n in eb.get("nesting_grids", [])}
    assert nest_by_p.get("*U619") == 1059 and nest_by_p.get("*U621") == 0 and nest_by_p.get("*U637") == 439

    tu_new = " | ".join(str(t.get("new_text") or "") for t in eb["text_updates"])
    assert "Thanh giằng sắt tấm 5x10x370mm" in tu_new
    assert "Khung sắt 549x417.5x367mm" in tu_new
    assert "Mặt bàn sắt 5x400.5x549mm" in tu_new
    assert "Thanh la sắt tấm 5x25x376mm" in tu_new
    assert "1059 pcs" in tu_new and "439 pcs" in tu_new


def test_cross_dwg_base_code_propagation(tmp_path, monkeypatch):
    import json
    from backend.services import multi_document_service as mds

    doc_a = tmp_path / "doc_a"
    doc_b = tmp_path / "doc_b"
    for d, fname, code, stt in (
        (doc_a, "part_a.dwg", "8.1.07927.003", "3"),
        (doc_b, "part_b.dwg", "8.1.07927.002", "7"),
    ):
        d.mkdir(parents=True)
        (d / "status.json").write_text(json.dumps({"filename": fname, "status": "ready"}), encoding="utf-8")
        (d / "sheets-v3.json").write_text(json.dumps({"items": [{"id": "S1", "name": f"Thanh giằng ({code})", "texts": [f"{code} 5x10x359.5mm"], "source_codes": [code]}]}), encoding="utf-8")
        (d / "part-graph-v1.json").write_text(json.dumps({"nodes": [{"code": code, "bom_occurrences": [{"part_number": stt, "description": "Thanh giằng sắt tấm 5x10x359.5mm"}]}]}), encoding="utf-8")

    monkeypatch.setattr(mds, "DOC_STORAGE", tmp_path)

    def _fake_analyze(doc_id, req):
        code = "8.1.07927.003" if doc_id == "doc_a" else "8.1.07927.002"
        if (doc_id == "doc_a" and "số 3" in req) or (doc_id == "doc_b" and "8.1.07927.002" in req):
            return {
                "document_id": doc_id,
                "filename": f"{doc_id}.dwg",
                "is_affected": True,
                "status": "affected",
                "explanation": "ok",
                "matched_targets": [],
                "part_codes": [code],
                "confirmed_part_codes": [code],
            }
        return {"document_id": doc_id, "filename": f"{doc_id}.dwg", "is_affected": False, "status": "unaffected"}

    monkeypatch.setattr(mds, "analyze_document_for_request", _fake_analyze)
    res = mds.analyze_project(["doc_a", "doc_b"], "đổi chi tiết số 3 từ 359.5 thành 370")
    assert res["affected_count"] == 2
    by_id = {d["document_id"]: d for d in res["affected_documents"]}
    assert "8.1.07927.002" in (by_id["doc_b"].get("sync_request") or "")


def test_stock_sheet_1500x3000_text_and_dim_excluded(tmp_path):
    """Ensure raw 1500x3000 stock-sheet notes and boundary dims are never rewritten on part 1500->2000."""
    import ezdxf
    from backend.services.dwg_constraint_solver import compute_safe_spec_token_replacements
    from backend.services.autonomous_dwg_pipeline import _propagate_edits_across_all_dwg_sheets

    rules = [{"old": 1500.0, "new": 2000.0, "delta": 500.0, "role": "length"}]
    raw_note = "-\tVật tư: 3.3.00053 - Inox 304 tấm 3x1500x3000mm (2B)"
    part_title = "Thanh la - Inox 304 tấm 3x20x1500mm (Cắt laser nhám)"
    assert compute_safe_spec_token_replacements(raw_note, rules) == raw_note
    assert compute_safe_spec_token_replacements(part_title, rules) == "Thanh la - Inox 304 tấm 3x20x2000mm (Cắt laser nhám)"

    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    d_stock_w = msp.add_linear_dim(base=(1500, 1600), p1=(0, 1500), p2=(3000, 1500), angle=0)
    d_stock_w.render()
    d_stock_h = msp.add_linear_dim(base=(-100, 750), p1=(0, 0), p2=(0, 1500), angle=90)
    d_stock_h.render()
    msp.add_text("Bản vẽ tổ phôi", dxfattribs={"insert": (200, 50)})
    msp.add_text("462pcs/1 tấm", dxfattribs={"insert": (200, 80)})
    d_part = msp.add_linear_dim(base=(5750, -100), p1=(5000, 0), p2=(6500, 0), angle=0)
    d_part.render()
    msp.add_text("Thanh la 3x20x1500mm", dxfattribs={"insert": (5200, -300)})
    dxf_path = tmp_path / "stock_test.dxf"
    doc.saveas(dxf_path)

    s_nest = {"id": "NEST1", "name": "Bịt đầu (8.3.06788.002 · Tờ 02/03)", "bbox": [-500.0, -500.0, 3500.0, 2000.0], "texts": []}
    s_part = {"id": "PART1", "name": "Thanh la (8.3.06786.196 · Tờ 01/03)", "bbox": [4500.0, -500.0, 7000.0, 1000.0], "texts": []}
    batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map={"views": [], "dimensions": []},
        all_sheets={"NEST1": s_nest, "PART1": s_part},
        targets=[s_nest, s_part],
        root_target_ids=["NEST1", "PART1"],
        request_text="đổi chi tiết số 6 từ 1500 thành 2000",
        edit_batch={"universal_dimension_edits": [], "text_updates": []},
        dim_lookup={},
        dim_handle_to_sheet={},
    )
    edited_handles = {e["target_dim_handle"].upper() for e in (batch.get("universal_dimension_edits") or [])}
    assert str(d_stock_h.dimension.dxf.handle).upper() not in edited_handles
    assert str(d_part.dimension.dxf.handle).upper() in edited_handles


def test_stock_1000x1200_and_pure_diameter_concentric_companion():
    from backend.services.dwg_constraint_solver import compute_safe_spec_token_replacements, derive_coupled_dimension_rules

    rules_1000 = [{"old": 1000.0, "new": 1112.0, "delta": 112.0, "role": "inner_span"}]
    raw_stock_1000 = "-Mã nguyên liệu: 3.1.00684\tSắt tấm 6x1000x1200mm"
    assert compute_safe_spec_token_replacements(raw_stock_1000, rules_1000) == raw_stock_1000

    base_d = [{"old": 914.0, "new": 1000.0, "delta": 86.0, "role": "diameter"}]
    sheet_recs = [{
        "sheet": {"id": "S1", "name": "La viền mặt bàn"},
        "name_norm": "la vien mat ban",
        "curves": [(0.0, 0.0, 457.0, "C1"), (0.0, 0.0, 454.0, "C2")],
        "dims": [
            {"measurement": 914.0, "is_circular": False},
            {"measurement": 908.0, "is_circular": False},
        ],
        "texts": [],
    }]
    derived, *_ = derive_coupled_dimension_rules(base_d, sheet_recs)
    assert any(r["role"] == "concentric_companion" and abs(r["old"] - 908.0) < 0.1 and abs(r["new"] - 994.0) < 0.1 for r in derived)


def test_general_arbitrary_dwg_helpers_and_dimlfac_match(tmp_path):
    import json
    import ezdxf
    from backend.services.autonomous_dwg_pipeline import (
        _collect_dxf_dim_scope_fallback,
        _dxf_entity_bbox,
        _is_assembly_sheet,
        _is_title_block_or_border_insert,
    )
    from backend.services.multi_document_service import _doc_confirms_match

    # 1. Generic assembly detection (via graph structure and vendor-neutral terms)
    graph_data = {
        "assembly_structure": {
            "assemblies": [
                {"domain": "mechanical", "scope_ids": ["SH_ASM"], "members": ["P1", "P2"]},
                {"domain": "packaging", "scope_ids": ["SH_PKG"], "members": ["P1", "P2"]},
            ]
        }
    }
    assert _is_assembly_sheet({"id": "SH_ASM", "name": "Sheet 01"}, graph_data) is True
    assert _is_assembly_sheet({"id": "SH_PKG", "name": "Sheet 02"}, graph_data) is False
    assert _is_assembly_sheet({"id": "SH_3", "name": "Gearbox Cabinet Frame"}, None) is True
    assert _is_assembly_sheet({"id": "SH_4", "name": "Mounting Bracket Plate"}, None) is False

    # 2. Custom title block & border detection + nested INSERT & LEADER bboxes
    doc = ezdxf.new("R2018")
    msp = doc.modelspace()
    blk_title = doc.blocks.new("CUSTOM_COMPANY_HDR")
    blk_title.add_attdef("DRAWING_NO", (0, 0))
    blk_title.add_attdef("REVISION", (0, 10))
    ins_title = msp.add_blockref("CUSTOM_COMPANY_HDR", (100, 100))

    blk_border = doc.blocks.new("OEM_SHEET_OUTLINE")
    blk_border.add_lwpolyline([(0, 0), (800, 0), (800, 500), (0, 500)], close=True)
    ins_border = msp.add_blockref("OEM_SHEET_OUTLINE", (0, 0))
    bb_border = _dxf_entity_bbox(ins_border, doc=doc)

    blk_leaf = doc.blocks.new("LEAF_SUBPART")
    blk_leaf.add_line((0, 0), (25, 10))
    blk_nest = doc.blocks.new("NESTED_SUBPART")
    blk_nest.add_blockref("LEAF_SUBPART", (10, 20))
    ins_part = msp.add_blockref("NESTED_SUBPART", (50, 60))
    bb_part = _dxf_entity_bbox(ins_part, doc=doc)

    assert _is_title_block_or_border_insert(doc, ins_title, "CUSTOM_COMPANY_HDR") is True
    assert _is_title_block_or_border_insert(doc, ins_border, "OEM_SHEET_OUTLINE", bb=bb_border, sheet_bbox=[0.0, 0.0, 900.0, 600.0]) is True
    assert _is_title_block_or_border_insert(doc, ins_part, "NESTED_SUBPART", bb=bb_part, sheet_bbox=[0.0, 0.0, 900.0, 600.0]) is False
    assert bb_part is not None and abs(bb_part[0] - 60.0) < 1e-6 and abs(bb_part[2] - 85.0) < 1e-6

    leader = msp.add_leader([(0, 0), (30, 40), (60, 40)])
    bb_leader = _dxf_entity_bbox(leader, doc=doc)
    assert bb_leader == (0.0, 0.0, 60.0, 40.0)

    # Extension-line offset (DIMEXO >= 15mm off BlockReference edge) still resolves scope
    fb_handles = _collect_dxf_dim_scope_fallback(
        doc,
        msp,
        [0.0, 0.0, 900.0, 600.0],
        (60.0, 98.0),
        (85.0, 98.0),
    )
    assert str(ins_part.dxf.handle).upper() in fb_handles

    # 3. multi_document_service._doc_confirms_match respects dimstyle.dimlfac
    doc_dir = tmp_path / "doc_lfac"
    doc_dir.mkdir()
    dxf_doc = ezdxf.new("R2018")
    ds = dxf_doc.dimstyles.new("SW_SCALE_02", dxfattribs={"dimlfac": 0.2})
    d_msp = dxf_doc.modelspace()
    dim = d_msp.add_linear_dim(base=(177.5, -20), p1=(0, 0), p2=(355, 0), angle=0, dimstyle="SW_SCALE_02")
    dim.render()
    dxf_doc.saveas(doc_dir / "part.dxf")
    (doc_dir / "status.json").write_text(json.dumps({"dxf": "part.dxf", "filename": "part.dwg"}), encoding="utf-8")

    ok, _ = _doc_confirms_match(
        doc_dir,
        {"part_codes": ["CAD_DIM_1"]},
        [{"id": "S1", "name": "Housing Plate", "layout": "Model", "bbox": [-50.0, -50.0, 400.0, 100.0], "texts": []}],
        "doi chieu dai plate tu 71 thanh 80",
    )
    assert ok is True


def test_revision_table_protected_from_stretch_on_9304175():
    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot
    import shutil

    doc_id = "9.3.04175(M08-08-0246-PVD-02)-ver00"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("9.3.04175 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    prop = plan_autonomous_zero_shot(
        document_id=doc_id,
        targets=sheets,
        request_text="đổi 1790 thành 2000",
    )
    assert prop is not None
    shutil.rmtree(storage.folder(doc_id) / "change-plans" / f"_auto3d_{prop['id']}", ignore_errors=True)

    rev_handles = {
        "93C9", "93CA", "93CB", "93CC", "93DD",
        "B459", "B45A", "B45B", "B45C", "B46D",
        "C1EE", "C1EF", "C1F0", "C1F1", "C202",
    }
    eb = prop.get("autocad_edit_batch") or {}
    for ue in eb.get("universal_dimension_edits") or []:
        scope_set = {str(h).upper() for h in (ue.get("scope_entity_handles") or [])}
        assert not (scope_set & rev_handles), f"Revision table handle leaked into {ue.get('target_dim_handle')}: {scope_set & rev_handles}"
















