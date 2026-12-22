"""Đồng bộ vành tròn, vành cung quạt và chân có vòng cổ khi đổi đường kính / độ dày."""
import ezdxf

from backend.services import autonomous_dwg_pipeline as pipe
from backend.services.dwg_constraint_solver import derive_coupled_dimension_rules


def _dim(msp, a, b, base, angle=0):
    d = msp.add_linear_dim(base=base, p1=a, p2=b, angle=angle, override={"dimlfac": 1.0})  # mẫu EZDXF mặc định nhân 100
    d.render()
    return str(d.dimension.dxf.handle).upper()


def _ue(h, new, scope, **kw):
    return {"target_dim_handle": h, "new_measurement": new, "scope_entity_handles": scope, **kw}


def _ring_rec(radius):
    return {"name_norm": "vong la", "curves": [(0.0, 0.0, radius, "A")], "texts": [],
            "dims": [{"handle": "R", "measurement": radius, "orientation": "Radial", "is_circular": True,
                      "p1": (0, 0), "p2": (radius, 0)}]}


def test_radius_only_ring_sheet_follows_diameter():
    base = [{"old": 1038.0, "new": 850.0, "delta": -188.0, "role": "diameter"}]
    rules = derive_coupled_dimension_rules(base, [_ring_rec(519.0)])[0]
    assert any(r["role"] == "outer_radius" and r["old"] == 519.0 and r["new"] == 425.0 for r in rules)
    # bán kính không phải một nửa đường kính đang đổi: không liên quan
    rules = derive_coupled_dimension_rules(base, [_ring_rec(300.0)])[0]
    assert not any(r["role"] == "outer_radius" for r in rules)


def test_chain_remainder_keeps_requested_total():
    """25|481.5|25|481.5|25 = 1038; đổi 1038 -> 850 và 25 -> 30 thì đoạn còn lại là 380, không phải 387.5."""
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    xs = [0.0, 25.0, 506.5, 531.5, 1013.0, 1038.0]
    hs = [_dim(msp, (a, 0), (b, 0), (0, 40)) for a, b in zip(xs, xs[1:])]
    tot = _dim(msp, (0, 0), (1038, 0), (0, 80))
    ues = [_ue(h, 30.0 if i % 2 == 0 else 387.5, []) for i, h in enumerate(hs)]
    batch = {"universal_dimension_edits": ues, "soft_dimension_verifications": [{"handle": tot, "expected_measurement": 850.0}]}
    pipe._balance_chain_remainders(doc, batch, "đổi 1038 thành 850 và 25 thành 30", [{"bbox": [-500, -500, 1500, 500]}])
    assert [u["new_measurement"] for u in ues] == [30.0, 380.0, 30.0, 380.0, 30.0]


def test_leg_with_collar_is_one_body():
    """Trục 25, vòng cổ 36, thân côn: lệnh độ dày chỉ chứa trục phải nhận cả vòng cổ và thân côn, không nhận thanh giằng."""
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()

    def ln(*p):
        return str(msp.add_line(p[:2], p[2:]).dxf.handle).upper()

    shaft = [ln(-12.5, 100, -12.5, 60), ln(12.5, 100, 12.5, 60)]
    collar = [ln(-18, 60, 18, 60), ln(-18, 50, 18, 50), ln(-18, 60, -18, 50), ln(18, 60, 18, 50)]
    step = [ln(-18, 60, -12.5, 60), ln(12.5, 60, 18, 60), ln(-18, 50, -12.5, 50), ln(12.5, 50, 18, 50)]
    body = [ln(-12.5, 50, -9, -150), ln(12.5, 50, 9, -150)]
    rail = ln(9, -150, 500, -150)
    d = _dim(msp, (-12.5, 100), (12.5, 100), (0, 130))
    ue = _ue(d, 30.0, list(shaft), anchor_mode="center")
    pipe._complete_post_profile_scopes(doc, msp, {"universal_dimension_edits": [ue]})
    got = set(ue["scope_entity_handles"])
    assert set(shaft + collar + step + body) <= got
    assert rail not in got


def test_ring_wall_dim_not_stretched_twice():
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    a1 = str(msp.add_arc((0, 0), 519, 0, 90).dxf.handle).upper()
    a2 = str(msp.add_arc((0, 0), 494, 0, 90).dxf.handle).upper()
    wall = _dim(msp, (494, 0), (519, 0), (500, -40))
    other = _dim(msp, (800, 0), (825, 0), (800, -40))
    rad = str(msp.add_circle((0, 0), 1).dxf.handle)
    batch = {"universal_dimension_edits": [
        _ue(rad, 425.0, [a1, a2], concentric_center=[0, 0], target_ring_thickness=30.0),
        _ue(wall, 30.0, [a1, a2]), _ue(other, 30.0, [])]}
    pipe._drop_ring_wall_dims_covered_by_ring(doc, batch)
    assert [u["target_dim_handle"] for u in batch["universal_dimension_edits"]] == [rad, other]
    assert wall in batch["dimension_handles_to_refresh"]


def test_ring_view_left_out_of_linear_edit():
    doc = ezdxf.new(setup=True)
    msp = doc.modelspace()
    ring = str(msp.add_circle((0, 1000), 494).dxf.handle).upper()
    bar = str(msp.add_line((-494, 0), (0, 0)).dxf.handle).upper()
    dia = _dim(msp, (-494, 1000), (494, 1000), (0, 1600))
    lin = _dim(msp, (-494, 0), (0, 0), (0, -50))
    ues = [_ue(dia, 800.0, [ring], concentric_center=[0, 1000]), _ue(lin, 400.0, [ring, bar])]
    pipe._keep_ring_views_out_of_linear_edits(doc, {"universal_dimension_edits": ues})
    assert ues[1]["scope_entity_handles"] == [bar]


def test_mtext_unicode_escape_is_decoded(tmp_path):
    import cad.ezdxf_fixes  # noqa: F401
    doc = ezdxf.new()
    doc.modelspace().add_mtext("4x90\\U+00B0")
    f = tmp_path / "deg.dxf"
    doc.saveas(f)
    t = ezdxf.readfile(f).modelspace().query("MTEXT").first
    assert t.plain_text() == "4x90°"
