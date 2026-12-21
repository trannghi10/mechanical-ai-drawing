"""Chi tiết lắp lọt lòng tấm (tấm đế oval 911x606 trong nón 915x610) đổi theo độ dày vỏ: đổi đúng nét theo số đo."""
import ezdxf

from backend.services.autonomous_dwg_pipeline import _apply_fit_geometry


def _doc():
    doc = ezdxf.new()
    blk = doc.blocks.new("PLATE")
    blk.add_ellipse((0, 0), major_axis=(455.5, 0), ratio=606.0 / 911.0)
    blk.add_circle((0, 0), 25)
    msp = doc.modelspace()
    msp.add_blockref("PLATE", (1000, 500))
    msp.add_lwpolyline([(544.5, 900), (1455.5, 900), (1455.5, 908), (544.5, 908)], close=True)
    msp.add_linear_dim(base=(1000, 150), p1=(544.5, 500), p2=(1455.5, 500)).render()
    msp.add_linear_dim(base=(400, 500), p1=(1000, 197), p2=(1000, 803), angle=90).render()
    msp.add_text("Tấm mặt đế - Sắt tấm 8x606x911mm", dxfattribs={"insert": (600, 100)})
    msp.add_text("Ống trụ D49x5x720mm", dxfattribs={"insert": (600, 60)})
    return doc, msp


def test_fit_geometry_resizes_block_ellipse_outline_and_spec_text():
    doc, msp = _doc()
    sheet = {"id": "s1", "name": "Tấm mặt đế", "bbox": [0, 0, 2000, 1200]}
    d_w = {"handle": "AA1", "p1": [544.5, 500], "p2": [1455.5, 500], "orientation": "Horizontal"}
    d_h = {"handle": "AA2", "p1": [1000, 197], "p2": [1000, 803], "orientation": "Vertical"}
    batch = {}
    _apply_fit_geometry(doc, msp, batch, [(sheet, [(d_w, 911.0, 909.0), (d_h, 606.0, 604.0)])], {911.0: 909.0, 606.0: 604.0})

    ells = batch.get("ellipse_resizes") or []
    assert len(ells) == 1 and abs(ells[0]["major"] - 909.0) < 1e-6 and abs(ells[0]["minor"] - 604.0) < 1e-6

    moves = {tuple(m["from"]): tuple(m["to"]) for m in batch.get("point_moves") or []}
    assert moves[(544.5, 500.0)] == (545.5, 500.0)      # mép elip trái co 1
    assert moves[(1000.0, 803.0)] == (1000.0, 802.0)    # mép elip trên co 1
    assert moves[(544.5, 900.0)] == (545.5, 900.0)      # đường bao thẳng 911 co hai đầu
    assert moves[(1455.5, 908.0)] == (1454.5, 908.0)

    tus = {t["old_text"]: t["new_text"] for t in batch.get("text_updates") or []}
    assert tus.get("Tấm mặt đế - Sắt tấm 8x606x911mm") == "Tấm mặt đế - Sắt tấm 8x604x909mm"
    assert "Ống trụ D49x5x720mm" not in tus  # không chứa >= 2 số lắp khít
