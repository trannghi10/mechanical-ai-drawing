"""Bộ phận lắp vào vành (giằng, thanh nửa, vòng ôm ngoài), hàng lỗ trong khối và lề tờ xếp phôi khi đổi đường kính vành."""
import ezdxf

from backend.services import autonomous_dwg_pipeline as pipe
from backend.services import revision_review_service as rr
from backend.services.dwg_constraint_solver import derive_coupled_dimension_rules


def _rec(name, dims, texts=(), curves=(), circular=()):
    return {"name_norm": name, "curves": [(0.0, 0.0, r, "A") for r in curves], "texts": [{"plain": t} for t in texts],
            "dims": [{"handle": f"H{v}", "measurement": v, "orientation": "Horizontal", "is_circular": v in circular,
                      "p1": (0, 0), "p2": (v, 0)} for v in dims]}


def _ring_product():
    return [
        _rec("cum la", [1038.0], curves=[519.0, 524.0], circular=[1038.0]),
        _rec("la dai", [988.0, 220.0], ["La dài - sắt tấm 3x25x988mm"]),
        _rec("la ngan", [481.5, 220.0], ["La ngắn - sắt tấm 3x25x481.5mm"]),
        _rec("giang dai", [983.0], ["Giằng dài - sắt vuông đặc 12x12x983mm"]),
        _rec("giang ngan", [485.0], ["Giằng ngắn - sắt vuông đặc 12x12x485mm"]),
        _rec("vong nhom", [1067.0, 1056.5], curves=[533.5, 528.25], circular=[1067.0, 1056.5]),
        _rec("chan de", [300.0], ["Tấm chân 3x25x300mm"]),
    ]


def _new(rules, old):
    return {r["new"] for r in rules if abs(r["old"] - old) <= 0.05}


def test_parts_fitted_to_the_ring_follow_it():
    base = [{"old": 1038.0, "new": 850.0, "delta": -188.0, "role": "diameter"},
            {"old": 25.0, "new": 30.0, "delta": 5.0, "role": "thickness"}]
    rules = derive_coupled_dimension_rules(base, _ring_product())[0]
    assert _new(rules, 988.0) == {790.0}
    assert _new(rules, 983.0) == {785.0}
    assert _new(rules, 481.5) == {380.0}
    assert _new(rules, 485.0) == {386.0}
    assert _new(rules, 1067.0) == {879.0} and _new(rules, 1056.5) == {868.5}
    assert not _new(rules, 300.0)      # chân đế không lắp vào vành


def _dim(msp, a, b, base):
    d = msp.add_linear_dim(base=base, p1=a, p2=b, override={"dimlfac": 1.0})
    d.render()
    return str(d.dimension.dxf.handle).upper()


def _bars():
    """Thanh dài 54|220x4|54 = 988 và thanh ngắn 54|220|207.5 = 481.5, cùng một tờ."""
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()

    def row(xs, y):
        return [_dim(msp, (a, y), (b, y), (0, y + 40)) for a, b in zip(xs, xs[1:])], _dim(msp, (xs[0], y), (xs[-1], y), (0, y + 80))

    full, half = row([0, 54, 274, 494, 714, 934, 988], 0), row([0, 54, 274, 481.5], -400)
    hole = str(msp.add_circle((274, -400), 3).dxf.handle).upper()
    return doc, msp, full, half, hole


def test_half_bar_holes_follow_the_full_bar_pitch_once():
    doc, _msp, (_f, f_tot), (h_row, h_tot), hole = _bars()
    batch = {
        "universal_dimension_edits": [
            {"target_dim_handle": f_tot, "new_measurement": 800.0, "scope_entity_handles": []},
            {"target_dim_handle": h_tot, "new_measurement": 387.5, "scope_entity_handles": [hole]},
            {"target_dim_handle": h_row[1], "new_measurement": 173.0, "scope_entity_handles": [hole]}],
        # bước trước đã đổi bước lỗ thành phép dời lỗ: phải rút lại, không thì lỗ bị dời hai lần
        "isometric_stretches": [{"target_handles": [hole], "displacement": [-47.0, 0.0]},
                                {"target_handles": [], "dim_handle": h_row[2], "displacement": [-47.0, 0.0]},
                                {"target_handles": ["ABC"], "displacement": [0.0, 9.0]}],
        "dimension_verifications": [{"handle": h_row[0], "before_measurement": 54.0, "expected_measurement": 101.0}]}
    pipe._align_half_bar_holes(doc, batch, [{"bbox": [-200, -900, 1500, 500]}])
    got = [(u["target_dim_handle"], u["new_measurement"]) for u in batch["universal_dimension_edits"]]
    assert got == [(f_tot, 800.0), (h_row[1], 173.0), (h_row[2], 160.5)]
    assert [o["target_handles"] for o in batch["isometric_stretches"]] == [["ABC"]]
    assert batch["dimension_verifications"][0]["expected_measurement"] == 54.0


def test_block_is_cut_once_per_hole_pitch():
    doc = ezdxf.new(setup=True)
    blk = doc.blocks.new("BAR")
    blk.add_lwpolyline([(0, 0), (988, 0), (988, 25), (0, 25)], close=True)
    for x in (54, 274, 494, 714, 934):
        blk.add_circle((x, 12.5), 3)
    batch = {"block_deformations": [{"block_name": "BAR", "neg_handles": [], "pos_handles": [], "cut_origin": [494.0, 0.0],
                                     "axis_vector": [1.0, 0.0], "displacement": [-188.0, 0.0]}]}
    pipe._split_block_cuts_by_pitch(doc, batch, [(54.0, 220.0, 173.0)])
    xs = [0.0, 54.0, 274.0, 494.0, 714.0, 934.0, 988.0]
    for op in batch["block_deformations"]:    # mỗi lần cắt: hai bên cùng dời nửa độ
        c, d = op["cut_origin"][0], op["displacement"][0]
        xs = [x + (0.5 if x > c else -0.5) * d for x in xs]
    assert [round(b - a, 3) for a, b in zip(xs, xs[1:])] == [54.0, 173.0, 173.0, 173.0, 173.0, 54.0]


def test_nesting_margin_goes_to_the_new_outer_piece():
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    blk = doc.blocks.new("P")
    blk.add_lwpolyline([(0, 0), (100, 0), (100, 20), (0, 20)], close=True)
    ins = [str(msp.add_blockref("P", (9 + 110 * i, 0)).dxf.handle).upper() for i in range(4)]
    margin = _dim(msp, (0, 20), (9, 20), (0, 60))
    piece = _dim(msp, (9, 0), (109, 0), (0, -60))
    batch = {"nesting_grids": [{"piece_block_name": "P", "direct_insert_handles": ins,
                                "placements": [{"x": 13.0, "y": 0.0}, {"x": 96.0, "y": 0.0}]}],
             "block_deformations": [{"block_name": "P", "displacement": [-20.0, 0.0]}],
             "dimension_handles_to_refresh": [margin, piece]}
    pipe._follow_nesting_margins(doc, msp, batch)
    assert batch["nesting_margin_dims"] == [margin] and batch["dimension_handles_to_refresh"] == [piece]
    op = batch["isometric_stretches"][0]
    assert op["dim_handle"] == margin and op["displacement"] == [14.0, 0.0]    # phôi còn 80, mép trái mới ở 23


def test_foot_plate_joined_mid_line_widens_with_the_leg():
    """Cung bo của chân chạm vào GIỮA nét trên của miếng đế: miếng đế vẫn là cùng một chân."""
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()

    def ln(*p):
        return str(msp.add_line(p[:2], p[2:]).dxf.handle).upper()

    leg = [ln(-12.5, 100, -12.5, 0), ln(12.5, 100, 12.5, 0)]
    plate = [ln(-15, 0, 15, 0), ln(-15, -5, 15, -5), ln(-15, 0, -15, -5), ln(15, 0, 15, -5)]
    d = _dim(msp, (-12.5, 100), (12.5, 100), (0, 130))
    ue = {"target_dim_handle": d, "new_measurement": 30.0, "scope_entity_handles": list(leg)}
    pipe._complete_post_profile_scopes(doc, msp, {"universal_dimension_edits": [ue]})
    assert set(leg + plate) == set(ue["scope_entity_handles"])


def test_bar_drawn_without_numbers_follows_the_detail_sheet():
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()

    def ln(*p):
        return str(msp.add_line(p[:2], p[2:]).dxf.handle).upper()

    def rect(x0, y0, x1, y1):
        return str(msp.add_lwpolyline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], close=True).dxf.handle).upper()

    outline = rect(0, 0, 481.5, 25)
    w = msp.add_linear_dim(base=(-60, 0), p1=(0, 0), p2=(0, 25), angle=90, override={"dimlfac": 1.0})
    w.render()
    d_w = str(w.dimension.dxf.handle).upper()
    # hình lắp: thanh nửa dựng đứng, lỗ đầu cách mép TRÊN 54; một thanh khác rộng 40; một cặp nét 988 rộng 25
    bar = rect(1000, 0, 1025, 481.5)
    rect(1100, 0, 1140, 481.5)
    h1 = str(msp.add_circle((1012.5, 427.5), 2.5).dxf.handle).upper()
    h2 = str(msp.add_circle((1012.5, 207.5), 2.5).dxf.handle).upper()
    pair = [ln(0, 700, 988, 700), ln(0, 725, 988, 725)]
    batch = {
        "universal_dimension_edits": [{"target_dim_handle": d_w, "new_measurement": 30.0, "scope_entity_handles": [outline, "LONG"]}],
        "_bar_rows": [{"ax": 0, "L": 481.5, "L2": 380.0, "off": [54.0, 274.0], "off2": [54.0, 224.5], "scope": {outline}},
                      {"ax": 0, "L": 988.0, "L2": 790.0, "off": [54.0, 274.0], "off2": [54.0, 224.5], "scope": {"LONG"}}]}
    pipe._sync_undimensioned_bars(doc, msp, batch, [{"bbox": [-200, -200, 1500, 1500]}])
    ops = {tuple(o["outline_handles"]): o for o in batch["bar_syncs"]}
    assert set(ops) == {(outline,), (bar,), tuple(pair)} and "_bar_rows" not in batch
    op = ops[(bar,)]
    assert (op["axis"], op["keep_low"], op["new_length"], op["new_width"]) == (1, False, 380.0, 30.0)
    assert op["holes"] == [{"handles": [h1], "offset": 54.0}, {"handles": [h2], "offset": 224.5}]
    assert ops[tuple(pair)]["new_length"] == 0.0 and ops[tuple(pair)]["new_width"] == 30.0     # không thấy lỗ: chỉ đổi bề rộng


def _seg(lo, hi, line, y=0.0):
    return {"measure": round(hi - lo, 3), "span": [0, lo, hi], "line": line, "at": [lo, y]}


def _chain(xs):
    rows = {f"S{i}": _seg(a, b, 40.0) for i, (a, b) in enumerate(zip(xs, xs[1:]))}
    rows["T"] = _seg(xs[0], xs[-1], 80.0)
    return rows


def _check(b_xs, a_xs, pairs, total=None):
    before, after = _chain(b_xs), _chain(a_xs)
    if total is not None:
        after["T"] = _seg(a_xs[0], a_xs[0] + total, 80.0)
    changed = {h: (before[h]["measure"], after[h]["measure"]) for h in before if before[h]["measure"] != after[h]["measure"]}
    return rr._broken_chains(before, after, changed, lambda _b: True, pairs)


def test_reviewer_catches_broken_chains():
    full = [0, 54, 274, 494, 714, 934, 988]
    assert _check(full, [0, 54, 227, 400, 573, 746, 800], [(988, 800)]) == []
    assert _check(full, full, [(988, 800)], total=800)                              # chuỗi vẫn 988
    assert _check(full, [0, 54, 86, 306, 526, 746, 800], [(988, 800)])              # 32 | 220 | 220 | 220
    assert _check(full, [0, 54, 275, 495, 715, 935, 989], [(220, 221)]) == []       # đúng ý người dùng
    half = [0, 54, 274, 481.5]
    assert _check(half, [0, 79, 299, 606.5], [(1038, 850), (25, 30)])               # đổi ngược chiều yêu cầu
    assert _check(half, [0, 54, 224.5, 380], [(1038, 850), (25, 30)]) == []
