from __future__ import annotations

from pathlib import Path
import pytest

from backend.services.autonomous_dwg_pipeline import _propagate_edits_across_all_dwg_sheets
from backend.services.visual_tag_grounding import normalize_plan_for_database_engine


def _make_rect_with_hdim(msp, x0: float, y0: float, w: float, h: float, label: str, dim_y_off: float = 25.0):
    x1, y1 = x0 + w, y0 + h
    pl = msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True)
    dim = msp.add_linear_dim(
        base=(0.5 * (x0 + x1), y1 + dim_y_off),
        p1=(x0, y1),
        p2=(x1, y1),
        angle=0.0,
    )
    dim.render()
    txt = None
    if label:
        txt = msp.add_text(label, dxfattribs={"height": 12.0})
        txt.set_placement((x0, y0 - 22.0))
    return (
        str(pl.dxf.handle).upper(),
        str(dim.dimension.dxf.handle).upper(),
        str(txt.dxf.handle).upper() if txt is not None else "",
        [x0, y0, x1, y1],
    )


def _build_unseparated_assembly_dxf(tmp_path: Path):
    import ezdxf

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    # Border frame [0, 0, 2200, 1200]
    msp.add_lwpolyline([(0, 0), (2200, 0), (2200, 1200), (0, 1200)], close=True)

    # V1: Mat ban (x: 100..900, y: 550..650, len=800)
    h1_pl, h1_dim, _, b1 = _make_rect_with_hdim(msp, 100.0, 550.0, 800.0, 100.0, "Mat ban go")
    # V2: Khung do ben duoi (orthographically aligned directly under V1: x: 100..900, y: 300..400, len=800)
    h2_pl, h2_dim, _, b2 = _make_rect_with_hdim(msp, 100.0, 300.0, 800.0, 100.0, "")
    # V3: Thanh treo phu kien tach roi (separate X/Y island: x: 1150..1950, y: 780..860, len=800)
    h3_pl, h3_dim, _, b3 = _make_rect_with_hdim(msp, 1150.0, 780.0, 800.0, 80.0, "Thanh treo phu kien tach roi")

    dxf_path = tmp_path / "assembly_single_sheet.dxf"
    doc.saveas(str(dxf_path))

    def _view(vid: str, vtag: str, pl_h: str, dim_h: str, box):
        return {
            "view_id": vid,
            "view_tag": vtag,
            "bounding_box": {"min": [box[0], box[1]], "max": [box[2], box[3]]},
            "part_clusters": [
                {
                    "cluster_id": f"{vid}_C1",
                    "bounding_box": {"min": [box[0], box[1]], "max": [box[2], box[3]]},
                    "geometry_handles": [pl_h],
                    "associated_dimensions": [{"handle": dim_h, "measurement": 800.0}],
                }
            ],
        }

    views = [
        _view("V1", "V1", h1_pl, h1_dim, b1),
        _view("V2", "V2", h2_pl, h2_dim, b2),
        _view("V3", "V3", h3_pl, h3_dim, b3),
    ]
    drawing_map = {
        "views": views,
        "auto_regions": [
            {
                "region_id": "R1",
                "views": {v["view_tag"]: v for v in views},
            }
        ],
    }
    sheets_dict = {
        "sheet_1": {
            "id": "sheet_1",
            "name": "Ban lap rap tong the",
            "kind": "sheet",
            "layout": "Model",
            "bbox": [0.0, 0.0, 2200.0, 1200.0],
        }
    }
    dim_lookup = {
        "D1": {"handle": h1_dim, "measurement": 800.0, "orientation": "Horizontal", "view_tag": "V1", "ext_point_1": [100.0, 650.0], "ext_point_2": [900.0, 650.0]},
        "D2": {"handle": h2_dim, "measurement": 800.0, "orientation": "Horizontal", "view_tag": "V2", "ext_point_1": [100.0, 400.0], "ext_point_2": [900.0, 400.0]},
        "D3": {"handle": h3_dim, "measurement": 800.0, "orientation": "Horizontal", "view_tag": "V3", "ext_point_1": [1150.0, 860.0], "ext_point_2": [1950.0, 860.0]},
    }
    return dxf_path, drawing_map, sheets_dict, dim_lookup, {
        "h1_pl": h1_pl, "h1_dim": h1_dim,
        "h2_pl": h2_pl, "h2_dim": h2_dim,
        "h3_pl": h3_pl, "h3_dim": h3_dim,
    }


def test_single_sheet_assembly_isolates_detached_part_offline(tmp_path: Path):
    dxf_path, drawing_map, sheets_dict, dim_lookup, hs = _build_unseparated_assembly_dxf(tmp_path)
    targets = [sheets_dict["sheet_1"]]
    edit_batch = {
        "universal_dimension_edits": [],
        "stretches": [],
        "text_updates": [],
    }
    out_batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map=drawing_map,
        all_sheets=sheets_dict,
        targets=targets,
        root_target_ids=["sheet_1"],
        request_text="đổi chiều dài Mặt bàn từ 800 thành 1000",
        edit_batch=edit_batch,
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["sheet_1"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw=None,
    )
    edited_dims = {str(e.get("target_dim_handle") or "").upper() for e in out_batch.get("universal_dimension_edits") or []}
    all_scopes = {
        str(x).upper()
        for e in out_batch.get("universal_dimension_edits") or []
        for x in (e.get("scope_entity_handles") or [])
    }
    # Mat ban (V1) AND orthographically aligned Khung do (V2) both resize to 1000 (merged scope), while detached Thanh treo (V3) stays untouched!
    assert hs["h1_dim"] in edited_dims
    assert hs["h1_pl"] in all_scopes
    assert hs["h2_pl"] in all_scopes
    assert hs["h3_dim"] not in edited_dims
    assert hs["h3_pl"] not in all_scopes

    pa = out_batch.get("_product_analysis") or {}
    assert "V3" in (pa.get("blocked_view_ids") or [])
    assert any(c.get("relation_to_request") == "independent_unchanged" for c in pa.get("components") or [])


def test_vlm_assembly_components_blocks_independent_and_keeps_coupled(tmp_path: Path):
    dxf_path, drawing_map, sheets_dict, dim_lookup, hs = _build_unseparated_assembly_dxf(tmp_path)
    views_tag_map = drawing_map["auto_regions"][0]["views"]
    combined_lookup = {
        "views": {
            "V1": {**views_tag_map["V1"], "scope_entity_handles": [hs["h1_pl"]]},
            "V2": {**views_tag_map["V2"], "scope_entity_handles": [hs["h2_pl"]]},
            "V3": {**views_tag_map["V3"], "scope_entity_handles": [hs["h3_pl"]]},
        },
        "dimensions": dim_lookup,
    }
    ai_raw = {
        "product_name": "Bàn lắp ghép kèm thanh treo rời",
        "reasoning_summary": "Sửa Mặt bàn [V1] và Khung đỡ liên đới [V2]; giữ nguyên Thanh treo phụ kiện [V3].",
        "assembly_components": [
            {
                "component_name": "Mặt bàn gỗ",
                "view_tags": ["V1"],
                "relation_to_request": "target",
                "contact_or_mating_with": "Chi tiết mục tiêu",
                "reason": "Đổi từ 800 thành 1000 theo yêu cầu",
            },
            {
                "component_name": "Khung đỡ bên dưới",
                "view_tags": ["V2"],
                "relation_to_request": "coupled_mating",
                "contact_or_mating_with": "Đỡ trực tiếp mặt bàn theo phương X",
                "reason": "Cần giãn theo 1000 để lắp khớp mặt bàn",
            },
            {
                "component_name": "Thanh treo phụ kiện tách rời",
                "view_tags": ["V3"],
                "relation_to_request": "independent_unchanged",
                "contact_or_mating_with": "Tách rời độc lập, không gắn lên mặt bàn",
                "reason": "Giữ nguyên 800mm",
            },
        ],
        "universal_dimension_edits": [
            {"view_tag": "V1", "target_dim_handle": hs["h1_dim"], "new_value": 1000.0},
            {"view_tag": "V2", "target_dim_handle": hs["h2_dim"], "new_value": 1000.0},
            # Even if AI mistakenly includes V3 edit, normalize_plan_for_database_engine + propagation must block V3!
            {"view_tag": "V3", "target_dim_handle": hs["h3_dim"], "new_value": 1000.0},
        ],
    }

    init_batch = normalize_plan_for_database_engine(ai_raw, combined_lookup, [hs["h1_dim"], hs["h2_dim"], hs["h3_dim"]])
    init_dims = {str(e.get("target_dim_handle") or "").upper() for e in init_batch.get("universal_dimension_edits") or []}
    assert hs["h1_dim"] in init_dims
    assert hs["h3_dim"] not in init_dims

    out_batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map=drawing_map,
        all_sheets=sheets_dict,
        targets=[sheets_dict["sheet_1"]],
        root_target_ids=["sheet_1"],
        request_text="đổi Mặt bàn từ 800 thành 1000",
        edit_batch=init_batch,
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["sheet_1"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw=ai_raw,
    )
    final_dims = {str(e.get("target_dim_handle") or "").upper() for e in out_batch.get("universal_dimension_edits") or []}
    final_scopes = {
        str(x).upper()
        for e in out_batch.get("universal_dimension_edits") or []
        for x in (e.get("scope_entity_handles") or [])
    }
    assert hs["h1_dim"] in final_dims
    assert hs["h2_pl"] in final_scopes
    assert hs["h3_dim"] not in final_dims
    assert hs["h3_pl"] not in final_scopes

    pa = out_batch.get("_product_analysis") or {}
    assert pa.get("product_name") == "Bàn lắp ghép kèm thanh treo rời"
    comp_by_name = {c["component_name"]: c for c in pa.get("components") or []}
    assert comp_by_name["Mặt bàn gỗ"]["edit_count"] >= 1
    assert comp_by_name["Khung đỡ bên dưới"]["edit_count"] >= 1
    assert comp_by_name["Thanh treo phụ kiện tách rời"]["edit_count"] == 0


def test_global_numeric_request_keeps_full_sheet_sync(tmp_path: Path):
    dxf_path, drawing_map, sheets_dict, dim_lookup, hs = _build_unseparated_assembly_dxf(tmp_path)
    out_batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map=drawing_map,
        all_sheets=sheets_dict,
        targets=[sheets_dict["sheet_1"]],
        root_target_ids=["sheet_1"],
        request_text="đổi 800 thành 1000",
        edit_batch={"universal_dimension_edits": [], "stretches": [], "text_updates": []},
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["sheet_1"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw=None,
    )
    edited_dims = {str(e.get("target_dim_handle") or "").upper() for e in out_batch.get("universal_dimension_edits") or []}
    all_scopes = {
        str(x).upper()
        for e in out_batch.get("universal_dimension_edits") or []
        for x in (e.get("scope_entity_handles") or [])
    }
    assert hs["h1_dim"] in edited_dims
    assert hs["h2_pl"] in all_scopes
    assert hs["h3_dim"] in edited_dims
    assert hs["h3_pl"] in all_scopes
    pa = out_batch.get("_product_analysis") or {}
    assert (pa.get("blocked_view_ids") or []) == []


def _build_stacked_envelope_dxf(tmp_path: Path):
    import ezdxf

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (1200, 0), (1200, 600), (0, 600)], close=True)

    # V_STACK (x: 100..220): vertical stacked heights 2.5 (100..102.5) + 9 (102.5..111.5) + 2.5 (111.5..114.0) inside outer 14 (100..114.0)
    pl_stack = msp.add_lwpolyline([(100, 100), (220, 100), (220, 114), (100, 114)], close=True)
    msp.add_line((100, 102.5), (220, 102.5))
    msp.add_line((100, 111.5), (220, 111.5))

    def _vdim(p1, p2, x_pos):
        dm = msp.add_linear_dim(base=(x_pos, 0.5 * (p1[1] + p2[1])), p1=p1, p2=p2, angle=90.0)
        dm.render()
        return str(dm.dimension.dxf.handle).upper()

    d_bot_25 = _vdim((220, 100.0), (220, 102.5), 235.0)
    d_mid_9 = _vdim((220, 102.5), (220, 111.5), 235.0)
    d_top_25 = _vdim((220, 111.5), (220, 114.0), 235.0)
    d_outer_14 = _vdim((220, 100.0), (220, 114.0), 255.0)
    # Left slack segment 11.5 (102.5..114.0) next to bottom 2.5
    d_left_slack = _vdim((100, 102.5), (100, 114.0), 85.0)

    # V_QT_VARIANT (x: 500..620): already uses 3mm wall + 9mm cavity + 3mm top (NO 2.5!) -> total 15
    pl_qt = msp.add_lwpolyline([(500, 100), (620, 100), (620, 115), (500, 115)], close=True)
    d_qt_3b = _vdim((620, 100.0), (620, 103.0), 635.0)
    d_qt_9 = _vdim((620, 103.0), (620, 112.0), 635.0)
    d_qt_3t = _vdim((620, 112.0), (620, 115.0), 635.0)
    d_qt_15 = _vdim((620, 100.0), (620, 115.0), 655.0)

    dxf_path = tmp_path / "lock_envelope_variants.dxf"
    doc.saveas(str(dxf_path))

    v_stack = {
        "view_id": "V_STACK",
        "view_tag": "V1",
        "bounding_box": {"min": [95.0, 95.0], "max": [260.0, 120.0]},
        "part_clusters": [
            {
                "cluster_id": "V_STACK_C1",
                "bounding_box": {"min": [95.0, 95.0], "max": [260.0, 120.0]},
                "geometry_handles": [str(pl_stack.dxf.handle).upper()],
                "associated_dimensions": [
                    {"handle": d_bot_25, "measurement": 2.5},
                    {"handle": d_mid_9, "measurement": 9.0},
                    {"handle": d_top_25, "measurement": 2.5},
                    {"handle": d_outer_14, "measurement": 14.0},
                    {"handle": d_left_slack, "measurement": 11.5},
                ],
            }
        ],
    }
    v_qt = {
        "view_id": "V_QT",
        "view_tag": "V2",
        "bounding_box": {"min": [495.0, 95.0], "max": [660.0, 120.0]},
        "part_clusters": [
            {
                "cluster_id": "V_QT_C1",
                "bounding_box": {"min": [495.0, 95.0], "max": [660.0, 120.0]},
                "geometry_handles": [str(pl_qt.dxf.handle).upper()],
                "associated_dimensions": [
                    {"handle": d_qt_3b, "measurement": 3.0},
                    {"handle": d_qt_9, "measurement": 9.0},
                    {"handle": d_qt_3t, "measurement": 3.0},
                    {"handle": d_qt_15, "measurement": 15.0},
                ],
            }
        ],
    }
    drawing_map = {"views": [v_stack, v_qt], "auto_regions": [{"region_id": "R1", "views": [v_stack, v_qt]}]}
    sheets_dict = {"s1": {"id": "s1", "name": "Bo khoa lap rap", "kind": "sheet", "layout": "Model", "bbox": [0.0, 0.0, 1200.0, 600.0]}}
    dim_lookup = {
        "DB": {"handle": d_bot_25, "measurement": 2.5, "orientation": "Vertical", "view_tag": "V1", "ext_point_1": [220.0, 100.0], "ext_point_2": [220.0, 102.5]},
        "DM": {"handle": d_mid_9, "measurement": 9.0, "orientation": "Vertical", "view_tag": "V1", "ext_point_1": [220.0, 102.5], "ext_point_2": [220.0, 111.5]},
        "DT": {"handle": d_top_25, "measurement": 2.5, "orientation": "Vertical", "view_tag": "V1", "ext_point_1": [220.0, 111.5], "ext_point_2": [220.0, 114.0]},
        "DO": {"handle": d_outer_14, "measurement": 14.0, "orientation": "Vertical", "view_tag": "V1", "ext_point_1": [220.0, 100.0], "ext_point_2": [220.0, 114.0]},
        "DS": {"handle": d_left_slack, "measurement": 11.5, "orientation": "Vertical", "view_tag": "V1", "ext_point_1": [100.0, 102.5], "ext_point_2": [100.0, 114.0]},
        "Q9": {"handle": d_qt_9, "measurement": 9.0, "orientation": "Vertical", "view_tag": "V2", "ext_point_1": [620.0, 103.0], "ext_point_2": [620.0, 112.0]},
    }
    return dxf_path, drawing_map, sheets_dict, dim_lookup, {
        "d_bot_25": d_bot_25,
        "d_mid_9": d_mid_9,
        "d_top_25": d_top_25,
        "d_outer_14": d_outer_14,
        "d_left_slack": d_left_slack,
        "d_qt_9": d_qt_9,
    }


def test_internal_slack_compensation_preserves_unrequested_outer_14(tmp_path: Path):
    dxf_path, drawing_map, sheets_dict, dim_lookup, hs = _build_stacked_envelope_dxf(tmp_path)
    out_batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map=drawing_map,
        all_sheets=sheets_dict,
        targets=[sheets_dict["s1"]],
        root_target_ids=["s1"],
        request_text="thay đổi độ dày từ 2.5 thành 3",
        edit_batch={"universal_dimension_edits": [], "stretches": [], "text_updates": []},
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["s1"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw=None,
    )
    edits_by_h = {str(e.get("target_dim_handle") or "").upper(): e for e in out_batch.get("universal_dimension_edits") or []}
    assert hs["d_bot_25"] in edits_by_h
    assert hs["d_top_25"] in edits_by_h
    assert hs["d_outer_14"] not in edits_by_h
    # Outer edge of 14 must be anchored fixed (not center-stretched outward to 15/16)
    assert edits_by_h[hs["d_bot_25"]]["anchor_mode"] == "xline1"
    assert edits_by_h[hs["d_top_25"]]["anchor_mode"] == "xline2"
    assert edits_by_h[hs["d_bot_25"]].get("cut_zone_tolerance") == pytest.approx(0.22)
    assert edits_by_h[hs["d_top_25"]].get("cut_zone_tolerance") == pytest.approx(0.22)
    assert edits_by_h[hs["d_bot_25"]].get("moving_side_limit_axis") == pytest.approx(102.9)
    assert edits_by_h[hs["d_top_25"]].get("moving_side_limit_axis") == pytest.approx(111.1)
    pa = out_batch.get("_product_analysis") or {}
    assert pa.get("envelope_behavior") == "preserve_outer_envelope"
    assert (pa.get("chain_conflicts") or []) == []

    # Even when user explicitly writes "giữ nguyên kích thước phủ bì 14", anchor_overrides MUST still stay active!
    out_explicit, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map=drawing_map,
        all_sheets=sheets_dict,
        targets=[sheets_dict["s1"]],
        root_target_ids=["s1"],
        request_text="Chỉ thay đổi độ dày từ 2.5 thành 3, giữ nguyên kích thước phủ bì 14",
        edit_batch={"universal_dimension_edits": [], "stretches": [], "text_updates": []},
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["s1"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw={
            "envelope_behavior": "preserve_outer_envelope",
            "assembly_components": [
                {"component_name": "ALL", "view_tags": ["V1", "V2"], "relation_to_request": "target"}
            ],
        },
    )
    ex_by_h = {str(e.get("target_dim_handle") or "").upper(): e for e in out_explicit.get("universal_dimension_edits") or []}
    assert ex_by_h[hs["d_bot_25"]]["anchor_mode"] == "xline1"
    assert ex_by_h[hs["d_top_25"]]["anchor_mode"] == "xline2"
    assert ex_by_h[hs["d_bot_25"]].get("moving_side_limit_axis") == pytest.approx(102.9)
    # AI mistakenly lumped V_QT (V2) into target; refinement must isolate V_QT back into blocked_view_ids
    assert "V_QT" in ((out_explicit.get("_product_analysis") or {}).get("blocked_view_ids") or [])


def test_overconstrained_25_and_9_blocks_14_to_16_and_isolates_qt_variant(tmp_path: Path):
    dxf_path, drawing_map, sheets_dict, dim_lookup, hs = _build_stacked_envelope_dxf(tmp_path)
    out_batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map=drawing_map,
        all_sheets=sheets_dict,
        targets=[sheets_dict["s1"]],
        root_target_ids=["s1"],
        request_text="đổi 2.5 thành 3 , 9 thành 10",
        edit_batch={"universal_dimension_edits": [], "stretches": [], "text_updates": []},
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["s1"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw={"envelope_behavior": "preserve_outer_envelope"},
    )
    edited_dims = {str(e.get("target_dim_handle") or "").upper() for e in out_batch.get("universal_dimension_edits") or []}
    # QT variant (already 3mm wall, no 2.5mm) MUST NOT be mutated!
    assert hs["d_qt_9"] not in edited_dims
    # One single detail part (no other component block in the view): requested 2.5 / 9 are applied and the
    # part's own outer 14 just follows the geometry (refresh), it is never a direct forced edit and no question is asked.
    assert hs["d_outer_14"] not in edited_dims
    assert hs["d_bot_25"] in edited_dims
    assert hs["d_mid_9"] in edited_dims
    pa = out_batch.get("_product_analysis") or {}
    assert "V_QT" in (pa.get("blocked_view_ids") or [])
    assert (pa.get("chain_conflicts") or []) == []


def test_real_m05_lock_assembly_protects_14_and_unrelated_parts_on_25_and_9():
    import shutil
    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot

    doc_id = "M05-05-0061"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("M05-05-0061 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    plan = plan_autonomous_zero_shot(
        document_id=doc_id,
        targets=sheets,
        request_text="đổi 2.5 thành 3 , 9 thành 10",
    )
    assert plan is not None
    shutil.rmtree(storage.folder(doc_id) / "change-plans" / f"_auto3d_{plan['id']}", ignore_errors=True)

    pa = plan.get("product_analysis") or {}
    assert pa.get("product_name")
    # User-confirmed rule ("thay đổi cùng lúc 2 chi tiết nhưng không ảnh hưởng các chi tiết khác"):
    # 2.5 / 9 change on the detail views VIEW_10 and VIEW_11 (their own 11.5 follows) and on the aligned side view
    # VIEW_14 (14 -> 16). In VIEW_11 the knob, spindle, slider block (7), bolt (4) and the middle knob stack (20) are
    # locked out of the stretch. User decision: the assembly side views (VIEW_18, VIEW_29) stretch for real too and
    # every label follows the real size (14 -> 16, 11.5 -> 13); nobody is asked about 14 -> 16.
    assert (pa.get("chain_conflicts") or []) == []
    assert not (plan.get("conflict_resolutions") or [])
    eb = plan.get("autocad_edit_batch") or {}
    ues = eb.get("universal_dimension_edits") or []
    detail_ue = {str(u.get("target_dim_handle") or "").upper() for u in ues}
    assert detail_ue == {
        "79474", "79476", "79479", "7942B", "7948B", "7948E",
        "795BC", "795BD", "795BE", "7985B", "7985C", "7985D",
    }
    # VIEW_11: the 9 grows above the slot contents (cut above the bolt/slider block, low foot kept) and the parts
    # above the chain top (knob 23, stack 20) stay put via the moving-side limit
    ue_9 = next(u for u in ues if str(u.get("target_dim_handle")).upper() == "7948B")
    assert ue_9["anchor_mode"] == "xline1" and ue_9["anchor_point"] and ue_9["anchor_point"][1] > 1208.3
    assert ue_9.get("moving_side_limit_axis") is not None
    ue_base = next(u for u in ues if str(u.get("target_dim_handle")).upper() == "7942B")
    assert len(ue_base["scope_entity_handles"]) > len(ue_9["scope_entity_handles"])
    # Assembly side views: no label is forced, so every number follows the real (stretched) size
    tu = {str(t.get("handle")).upper() for t in eb.get("text_updates") or []}
    for h in ("795BC", "795BD", "795BE", "795BF", "795C0", "7985B", "7985C", "7985D", "7985E", "7985F"):
        assert h not in tu, h
    # VIEW_14 side view (14 aligned exactly with 2.5 + 9 + 2.5) is always stretched with the chain,
    # even when Vision AI blocks that view
    import ezdxf as _ezdxf
    _doc = _ezdxf.readfile(str(storage.folder(doc_id) / "converted" / "original.dxf"))
    side_ents = set()
    for _e in _doc.modelspace():
        if _e.dxftype() == "LINE" and 5914.0 <= min(_e.dxf.start.x, _e.dxf.end.x) and max(_e.dxf.start.x, _e.dxf.end.x) <= 5935.0 \
                and 1024.0 <= min(_e.dxf.start.y, _e.dxf.end.y) and max(_e.dxf.start.y, _e.dxf.end.y) <= 1040.0:
            side_ents.add(_e.dxf.handle.upper())
    assert side_ents
    for u in ues:
        if str(u.get("target_dim_handle")).upper() in ("79474", "79476", "79479"):
            assert side_ents & {str(h).upper() for h in u.get("scope_entity_handles") or []}, u.get("target_dim_handle")

    # Even if Vision AI mistakenly returns propagate_to_related_parts on small <30mm dims without envelope expansion request,
    # analyze_assembly_components MUST still enforce preserve_outer_envelope so chain_conflicts is never silently bypassed.
    from backend.services.assembly_semantics_service import analyze_assembly_components
    pa_forced = analyze_assembly_components(
        sheet_records=[],
        request_text="đổi 2.5 thành 3 , 9 thành 10",
        all_msp_texts_raw=[],
        drawing_map={},
        ai_raw={"envelope_behavior": "propagate_to_related_parts", "product_name": "Bộ khóa bàn đồng thau M05-06-0061"},
        base_transitions=[
            {"old": 2.5, "new": 3.0, "delta": 0.5, "role": "thickness"},
            {"old": 9.0, "new": 10.0, "delta": 1.0, "role": "dimension"},
        ],
    )
    assert pa_forced["envelope_behavior"] == "preserve_outer_envelope"
    # Never push unrequested 14->16, never mutate QT 3mm views (796CC/796E1/7987C), screws, or 4/7/20/23
    ue_handles = {str(u.get("target_dim_handle") or "").upper() for u in (plan.get("autocad_edit_batch") or {}).get("universal_dimension_edits") or []}
    for forbidden_h in ("795BF", "795C2", "7985E", "79861", "796CC", "796E1", "7987C", "79485", "79488", "79445", "795DA"):
        assert forbidden_h not in ue_handles


def test_real_m05_interactive_chat_explains_waits_and_respects_user_choice():
    import shutil
    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot
    from backend.services.cad_chat_service import handle_document_chat

    doc_id = "M05-05-0061"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("M05-05-0061 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    plan = plan_autonomous_zero_shot(doc_id, targets=sheets, request_text="đổi 2.5 thành 3 , 9 thành 10")
    assert plan is not None
    cp_file = storage.folder(doc_id) / "change-plans" / f"{plan['id']}.json"
    storage.write_json(cp_file, plan)
    try:
        # No envelope conflict any more (assembly views are kept, detail views are edited), so:
        # 1. "đổi cả 2" re-runs the ORIGINAL request with both pairs, never the bare chat text
        both = handle_document_chat(doc_id, "muốn đổi cả 2 nhưng không thay đổi chi tiết khác", current_request="đổi 2.5 thành 3, 9 thành 10", plan_id=plan["id"])
        assert both["action"] in ("run_request", "apply_request")
        assert "2.5 thành 3" in both["suggested_request"] and "9 thành 10" in both["suggested_request"]
        for phrase in ("thay đổi cùng lúc 2 chi tiết nhưng không ảnh hưởng các chi tiết khác", "đổi 2 chi tiết thôi"):
            same = handle_document_chat(doc_id, phrase, current_request="đổi 2.5 thành 3, 9 thành 10", plan_id=plan["id"])
            assert same["action"] in ("run_request", "apply_request"), phrase
            assert "2.5 thành 3" in same["suggested_request"] and "9 thành 10" in same["suggested_request"], phrase

        # 2. General Q&A with plan_id=None works
        qa_gen = handle_document_chat(doc_id, "Tài liệu này có những bản vẽ nào?", current_request="", plan_id=None)
        assert qa_gen["action"] == "reply_only"
        assert qa_gen["reply"].strip()

        # 3. Refusal specifying single priority -> applies cleanly
        r_spec = handle_document_chat(doc_id, "Không đồng ý đổi 14, chỉ đổi 2.5 thành 3", current_request="đổi 2.5 thành 3, 9 thành 10", plan_id=plan["id"])
        assert r_spec["action"] == "apply_request"
        assert "2.5" in r_spec["suggested_request"]
    finally:
        cp_file.unlink(missing_ok=True)
        shutil.rmtree(storage.folder(doc_id) / "change-plans" / f"_auto3d_{plan['id']}", ignore_errors=True)


def test_real_m05_explicit_expand_envelope_runs_cleanly_without_double_stretch():
    import shutil
    from backend.services import catalog_service as storage
    from backend.services.autonomous_dwg_pipeline import plan_autonomous_zero_shot

    doc_id = "M05-05-0061"
    if not (storage.folder(doc_id) / "sheets-v3.json").is_file():
        pytest.skip("M05-05-0061 document not present")
    sheets = storage.load_fresh_sheets(doc_id)
    plan = plan_autonomous_zero_shot(
        document_id=doc_id,
        targets=sheets,
        request_text="đổi 2.5 thành 3, 9 thành 10, đồng thời đồng bộ tăng chiều cao phủ bì từ 14 thành 16",
    )
    assert plan is not None
    shutil.rmtree(storage.folder(doc_id) / "change-plans" / f"_auto3d_{plan['id']}", ignore_errors=True)

    assert plan.get("execution_available") is True
    assert (plan.get("chain_conflicts") or []) == []
    eb = plan.get("autocad_edit_batch") or {}
    ue_handles = {str(u.get("target_dim_handle") or "").upper() for u in eb.get("universal_dimension_edits") or []}
    refresh_handles = {str(h).upper() for h in eb.get("dimension_handles_to_refresh") or []}
    # Leaf 2.5/9 edits run on JR (VIEW_10, VIEW_11, VIEW_18, VIEW_29), parent 14 (7985E, 795BF) refreshes without double-stretching,
    # horizontal 14 tabs (79862, 7944A) and QT 3mm (796CC, 796E1, 7987C) stay untouched!
    assert {"7985B", "7985C", "7985D", "795BC", "795BD", "795BE"}.issubset(ue_handles)
    assert "7985E" in refresh_handles and "7985E" not in ue_handles
    for untouched_h in ("79862", "7944A", "796CC", "796E1", "7987C"):
        assert untouched_h not in ue_handles


def test_coupled_welded_frame_propagates_to_related_parts_and_outer_span(tmp_path: Path):
    """Tùy sản phẩm: với khung lắp ghép hàn cứng (ống vuông 20 + khoảng 100 + 20 = 140),
    khi đổi 20->25 thì cả bộ phận liên quan & phủ bì 140 phải được đồng bộ, không bị khóa sai.
    """
    import ezdxf

    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (1400, 0), (1400, 600), (0, 600)], close=True)

    # Welded frame (x: 100..240, y: 100..200): left tube 20 (100..120) + inner span 100 (120..220) + right tube 20 (220..240) = outer 140
    pl_frame = msp.add_lwpolyline([(100, 100), (240, 100), (240, 200), (100, 200)], close=True)

    def _hdim(p1, p2, y_pos):
        dm = msp.add_linear_dim(base=(0.5 * (p1[0] + p2[0]), y_pos), p1=p1, p2=p2, angle=0.0)
        dm.render()
        return str(dm.dimension.dxf.handle).upper()

    d_t1 = _hdim((100, 200), (120, 200), 220)
    d_mid = _hdim((120, 200), (220, 200), 220)
    d_t2 = _hdim((220, 200), (240, 200), 220)
    d_out = _hdim((100, 200), (240, 200), 245)

    dxf_path = tmp_path / "welded_frame_20_to_25.dxf"
    doc.saveas(str(dxf_path))

    v_frame = {
        "view_id": "V_FRAME",
        "view_tag": "V1",
        "bounding_box": {"min": [95.0, 95.0], "max": [245.0, 250.0]},
        "part_clusters": [
            {
                "cluster_id": "V_FRAME_C1",
                "bounding_box": {"min": [95.0, 95.0], "max": [245.0, 250.0]},
                "geometry_handles": [str(pl_frame.dxf.handle).upper()],
                "associated_dimensions": [
                    {"handle": d_t1, "measurement": 20.0},
                    {"handle": d_mid, "measurement": 100.0},
                    {"handle": d_t2, "measurement": 20.0},
                    {"handle": d_out, "measurement": 140.0},
                ],
            }
        ],
    }
    sheets_dict = {"sf": {"id": "sf", "name": "Khung han lap ghep", "kind": "sheet", "layout": "Model", "bbox": [0.0, 0.0, 1400.0, 600.0]}}
    dim_lookup = {
        "D1": {"handle": d_t1, "measurement": 20.0, "orientation": "Horizontal", "view_tag": "V1", "ext_point_1": [100.0, 200.0], "ext_point_2": [120.0, 200.0]},
        "D2": {"handle": d_t2, "measurement": 20.0, "orientation": "Horizontal", "view_tag": "V1", "ext_point_1": [220.0, 200.0], "ext_point_2": [240.0, 200.0]},
        "DO": {"handle": d_out, "measurement": 140.0, "orientation": "Horizontal", "view_tag": "V1", "ext_point_1": [100.0, 200.0], "ext_point_2": [240.0, 200.0]},
    }
    out_batch, _, _, _ = _propagate_edits_across_all_dwg_sheets(
        source_dxf=dxf_path,
        drawing_map={"views": [v_frame], "auto_regions": [{"region_id": "R1", "views": [v_frame]}]},
        all_sheets=sheets_dict,
        targets=[sheets_dict["sf"]],
        root_target_ids=["sf"],
        request_text="đổi ống vuông từ 20 thành 25",
        edit_batch={"universal_dimension_edits": [], "stretches": [], "text_updates": []},
        dim_lookup=dim_lookup,
        dim_handle_to_sheet={v["handle"]: sheets_dict["sf"] for v in dim_lookup.values()},
        document_id=None,
        dep_info={},
        ai_raw=None,
    )
    edited_dims = {str(e.get("target_dim_handle") or "").upper() for e in out_batch.get("universal_dimension_edits") or []}
    assert d_t1 in edited_dims
    assert d_t2 in edited_dims
    pa = out_batch.get("_product_analysis") or {}
    assert pa.get("envelope_behavior") == "propagate_to_related_parts"
    assert (pa.get("chain_conflicts") or []) == []


def test_chat_never_defaults_hardcoded_14_on_arbitrary_envelope(tmp_path, monkeypatch):
    from backend.services.cad_chat_service import handle_document_chat
    from backend.services import catalog_service as storage

    doc_id = "_SYNTH_CHAT_NO14"
    doc_dir = tmp_path / doc_id
    (doc_dir / "change-plans").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "folder", lambda d: tmp_path / d)
    monkeypatch.setattr(
        storage,
        "load_fresh_sheets",
        lambda d: [{"id": "s1", "name": "Khung chan ban", "texts": ["Khung 120mm"], "dims": ["30", "60", "120"]}],
    )

    plan = {
        "id": "plan-120",
        "request": "đổi 30 thành 35, 60 thành 70",
        "autocad_edit_batch": {
            "_product_analysis": {
                "product_name": "Khung chân bàn 120mm",
                "envelope_behavior": "preserve_outer_envelope",
                "chain_conflicts": [
                    {
                        "sheet_name": "Khung chan ban",
                        "preserved_dim": 120.0,
                        "required_new_outer": 135.0,
                        "new_chain_sum": 135.0,
                    }
                ],
            },
            "universal_dimension_edits": [],
        },
    }
    storage.write_json(doc_dir / "change-plans" / "plan-120.json", plan)

    res_keep = handle_document_chat(
        doc_id,
        "Không đồng ý đổi kích thước phủ bì liên quan, muốn giữ nguyên phủ bì",
        current_request=plan["request"],
        plan_id="plan-120",
    )
    assert res_keep["action"] == "propose_options"
    joined = res_keep["reply"] + " " + " ".join(
        f"{o.get('label', '')} {o.get('suggested_request', '')}" for o in res_keep["options"]
    )
    assert "120" in joined
    assert "14" not in joined

    res_qa = handle_document_chat(doc_id, "Tài liệu này có những bản vẽ nào?", current_request="", plan_id=None)
    assert res_qa["action"] == "reply_only"
    assert "Khung chan ban" in res_qa["reply"]
    assert "14" not in res_qa["reply"]


def test_chat_change_both_maps_to_expand_envelope_not_bare_text(tmp_path, monkeypatch):
    """'muốn đổi cả 2 nhưng không thay đổi chi tiết khác' must apply ALL requested pairs
    (expand_envelope), never re-run the number-less chat text as a new CAD request."""
    from backend.services.cad_chat_service import handle_document_chat
    from backend.services import catalog_service as storage

    doc_id = "_SYNTH_CHAT_BOTH"
    doc_dir = tmp_path / doc_id
    (doc_dir / "change-plans").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(storage, "folder", lambda d: tmp_path / d)
    req = "đổi 2.5 thành 3, 9 thành 10"
    plan = {
        "id": "plan-both",
        "request": req,
        "conflict_resolutions": [
            {"id": "expand_envelope", "label": "Đổi đồng thời cả 2 thông số", "suggested_request": f"{req}, đồng thời cho phép tăng kích thước phủ bì và đồng bộ chiều cao phủ bì liên quan"},
            {"id": "preserve_envelope", "label": "Giữ nguyên 14 mm — chỉ đổi độ dày 2.5 → 3 mm", "suggested_request": "Chỉ thay đổi độ dày từ 2.5 thành 3, giữ nguyên kích thước phủ bì 14"},
        ],
    }
    storage.write_json(doc_dir / "change-plans" / "plan-both.json", plan)

    for text in ("muốn đổi cả 2 nhưng không thay đổi chi tiết khác", "đổi cả hai", "đổi hết đi"):
        res = handle_document_chat(doc_id, text, current_request=req, plan_id="plan-both")
        assert res["action"] == "apply_request", text
        assert res["suggested_request"].startswith(req), text
        assert "2.5 thành 3" in res["suggested_request"] and "9 thành 10" in res["suggested_request"]

    # A number-less follow-up must never be sent as a bare CAD request
    res_vague = handle_document_chat(doc_id, "sửa lại giúp tôi", current_request=req, plan_id="plan-both")
    assert res_vague["action"] != "run_request"

    # Keeping the envelope still goes to the preserve flow, not expand
    res_keep = handle_document_chat(doc_id, "đổi đồng thời nhưng giữ nguyên phủ bì", current_request=req, plan_id="plan-both")
    assert res_keep["action"] != "apply_request" or "giữ nguyên" in res_keep["suggested_request"]



def test_classify_dimension_semantic_roles_distinguishes_thickness_height_length():
    from backend.services.assembly_semantics_service import classify_dimension_semantic_role

    vbb = {"min": [0.0, 0.0], "max": [71.0, 23.0]}
    assert classify_dimension_semantic_role({"measurement": 2.5, "orientation": "Vertical", "ext_point_1": [71.0, 0.0], "ext_point_2": [71.0, 2.5]}, vbb) == "thickness"
    assert classify_dimension_semantic_role({"measurement": 14.0, "orientation": "Vertical", "ext_point_1": [71.0, 0.0], "ext_point_2": [71.0, 14.0]}, vbb) == "outer_height"
    assert classify_dimension_semantic_role({"measurement": 14.0, "orientation": "Horizontal", "ext_point_1": [0.0, 14.0], "ext_point_2": [14.0, 14.0]}, vbb) == "length"
    assert classify_dimension_semantic_role({"measurement": 57.0, "orientation": "Horizontal", "ext_point_1": [14.0, 14.0], "ext_point_2": [71.0, 14.0]}, vbb) == "outer_length"
    assert classify_dimension_semantic_role({"measurement": 9.0, "orientation": "Vertical", "ext_point_1": [71.0, 2.5], "ext_point_2": [71.0, 11.5]}, vbb) == "internal_clearance"



def _chain_rec(feet):
    def dim(h, m, y0, y1):
        return {"handle": h, "measurement": m, "orientation": "Vertical", "p1": (0.0, y0), "p2": (0.0, y1)}
    dims = [dim("P14", 14.0, 0.0, 14.0), dim("T1", 2.5, 0.0, 2.5), dim("G9", 9.0, 2.5, 11.5), dim("T2", 2.5, 11.5, 14.0)]
    rec = {"sheet": {"id": "s1", "name": "Tờ 1"}, "dims": dims, "dim_to_cluster": {}}
    if feet is not None:
        rec["dim_feet_bodies"] = feet
    return rec


_REQ = [
    {"old": 2.5, "new": 3.0, "delta": 0.5, "role": "thickness"},
    {"old": 9.0, "new": 10.0, "delta": 1.0, "role": "internal_clearance"},
]


def test_envelope_conflict_only_when_changed_segment_is_on_same_rigid_body():
    from backend.services.assembly_semantics_service import resolve_envelope_and_chain_constraints

    one = {"A"}
    same_body = {h: [one, one] for h in ("P14", "T1", "G9", "T2")}
    # Same connected body, single detail part: the part's own 14 follows (no question, segments not blocked)
    res = resolve_envelope_and_chain_constraints([_chain_rec(same_body)], _REQ, _REQ, set(), "đổi 2.5 thành 3, 9 thành 10", "preserve_outer_envelope")
    assert res["chain_conflicts"] == []
    assert [c["protected_value"] for c in res["propagated_detail_chains"]] == [14.0]
    assert not ({"T1", "G9", "T2"} & res["conflict_blocked_handles"])

    # Assembly view (component block inside + 14 spans the whole view) that is the ONLY place showing 2.5/9 -> ask
    asm_rec = _chain_rec(same_body)
    asm_rec["view_insert_flags"] = {"_sheet": True}
    res_a = resolve_envelope_and_chain_constraints([asm_rec], _REQ, _REQ, set(), "đổi 2.5 thành 3, 9 thành 10", "preserve_outer_envelope")
    assert [c["protected_value"] for c in res_a["chain_conflicts"]] == [14.0]

    # Same assembly view, but 2.5 and 9 are also shown on a separate detail view -> assembly kept, no question
    detail = {"sheet": {"id": "s2", "name": "Tờ 2"}, "dim_to_cluster": {}, "dims": [
        {"handle": "DT", "measurement": 2.5, "orientation": "Vertical", "p1": (50.0, 0.0), "p2": (50.0, 2.5)},
        {"handle": "DG", "measurement": 9.0, "orientation": "Vertical", "p1": (50.0, 2.5), "p2": (50.0, 11.5)},
    ]}
    res_k = resolve_envelope_and_chain_constraints([asm_rec, detail], _REQ, _REQ, set(), "đổi 2.5 thành 3, 9 thành 10", "preserve_outer_envelope")
    assert res_k["chain_conflicts"] == []
    assert [c["protected_value"] for c in res_k["kept_assembly_views"]] == [14.0]
    assert {"T1", "G9", "T2"} <= res_k["conflict_blocked_handles"]

    # The 14 belongs to another, detached part (feet on body B only): changing 2.5 / 9 on body A must NOT touch 14
    detached = {"P14": [{"B"}, {"B"}], "T1": [one, one], "G9": [one, {"C"}], "T2": [{"C"}, {"C"}]}
    res2 = resolve_envelope_and_chain_constraints([_chain_rec(detached)], _REQ, _REQ, set(), "đổi 2.5 thành 3, 9 thành 10", "preserve_outer_envelope")
    assert res2["chain_conflicts"] == []
    assert "P14" not in res2["protected_envelope_handles"]
    assert not res2["anchor_overrides"]


def test_dims_share_rigid_body_unknown_geometry_returns_none():
    from backend.services.assembly_semantics_service import dims_share_rigid_body

    rec = _chain_rec(None)
    assert dims_share_rigid_body(rec, rec["dims"][0], rec["dims"][2]) is None


def test_adjacent_edited_chain_segments_share_one_anchor_side():
    """2.5 | 9 | 2.5 sửa cùng lúc trong một hình chiếu: mọi đoạn giữ chân thấp, giãn cùng chiều.
    (Neo đối xứng/ngược chiều làm đoạn sau ép chân chung của đoạn trước: 9 -> 10 chỉ còn 9.5.)"""
    from backend.services.autonomous_dwg_pipeline import _coherent_chain_anchor_modes

    def dim(h, lo, hi, flip=False):
        p1, p2 = ([0.0, hi], [0.0, lo]) if flip else ([0.0, lo], [0.0, hi])
        return {"handle": h, "orientation": "Vertical", "p1": p1, "p2": p2, "mid": [0.0, (lo + hi) / 2]}

    rec = {"dim_to_cluster": {h: {"view": {"view_id": "V"}} for h in ("A", "B", "C", "D")}}
    rec["dim_to_cluster"]["D"] = {"view": {"view_id": "OTHER"}}
    edits = [
        (dim("A", 0.0, 2.5), {}),
        (dim("B", 2.5, 11.5, flip=True), {}),
        (dim("C", 11.5, 14.0), {}),
        (dim("D", 0.0, 2.5), {}),  # cùng giá trị nhưng ở hình chiếu khác, đứng một mình
    ]
    modes = _coherent_chain_anchor_modes(rec, edits, {})
    assert modes == {"A": "xline1", "B": "xline2", "C": "xline1"}
    # Đoạn đã có neo bảo toàn phủ bì riêng thì không bị ghi đè
    assert "C" not in _coherent_chain_anchor_modes(rec, edits, {"C": {"anchor_mode": "xline2"}})
