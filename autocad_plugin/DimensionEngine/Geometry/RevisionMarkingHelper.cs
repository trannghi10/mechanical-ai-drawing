using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.RegularExpressions;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Tự động cập nhật bảng lịch sử sửa đổi (Lần | Nội dung chỉnh sửa | Người sửa | Ngày sửa)
    /// và gắn ký hiệu đám mây / bong bóng số lần sửa theo đúng tỷ lệ bản vẽ sau khi sửa.
    /// </summary>
    internal static class RevisionMarkingHelper
    {
        public static void Apply(
            Database db,
            BlockTableRecord msp,
            Transaction tr,
            HashSet<ObjectId> modifiedIds,
            EditBatchRequest request,
            EditBatchResult result)
        {
            if (modifiedIds == null || modifiedIds.Count == 0) return;

            var allEntities = new List<Entity>();
            var allTexts = new List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)>();
            var allLines = new List<Line>();
            var allCurves = new List<(Curve Ent, Extents3d Ext)>();
            var allTables = new List<Table>();
            var sheetBoxes = new List<Extents3d>();
            var allObsBoxes = new List<Extents3d>();

            foreach (ObjectId objId in msp)
            {
                if (objId.IsErased) continue;
                if (tr.GetObject(objId, OpenMode.ForRead) is not Entity ent || ent.IsErased || ent.Bounds == null)
                    continue;
                allEntities.Add(ent);
                var ext = ent.GeometricExtents;

                if (ent is DBText dbt && !string.IsNullOrWhiteSpace(dbt.TextString))
                {
                    allTexts.Add((dbt, CleanText(dbt.TextString), ext, Math.Max(0.5, dbt.Height), dbt.TextStyleId, dbt.Layer));
                    allObsBoxes.Add(ext);
                }
                else if (ent is MText mt && !string.IsNullOrWhiteSpace(mt.Text))
                {
                    allTexts.Add((mt, CleanText(mt.Text), ext, Math.Max(0.5, mt.TextHeight), mt.TextStyleId, mt.Layer));
                    allObsBoxes.Add(ext);
                }
                else if (ent is Dimension d)
                {
                    allObsBoxes.Add(GetTightDimTextBounds(tr, d));
                    try
                    {
                        if (!d.DimBlockId.IsNull && !d.DimBlockId.IsErased &&
                            tr.GetObject(d.DimBlockId, OpenMode.ForRead) is BlockTableRecord dbtr)
                        {
                            foreach (ObjectId sid in dbtr)
                            {
                                if (sid.IsErased) continue;
                                if (tr.GetObject(sid, OpenMode.ForRead) is Curve dcv && dcv.Bounds != null)
                                {
                                    allCurves.Add((dcv, dcv.GeometricExtents));
                                }
                            }
                        }
                    }
                    catch { }
                }
                else if (ent is Curve cv)
                {
                    if (ent is Line ln) allLines.Add(ln);
                    double cw = ext.MaxPoint.X - ext.MinPoint.X;
                    double ch = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (cw < 4500.0 && ch < 3500.0)
                    {
                        allCurves.Add((cv, ext));
                    }
                    if (cw < 180.0 && ch < 180.0)
                    {
                        allObsBoxes.Add(ext);
                    }
                }
                else if (ent is Table tbl)
                {
                    allTables.Add(tbl);
                }

                double w = ext.MaxPoint.X - ext.MinPoint.X;
                double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (w >= 350.0 && h >= 240.0 && w <= 6500.0 && h <= 5000.0 &&
                    ((ent is Polyline pl && pl.Closed && pl.NumberOfVertices >= 4) ||
                     (ent is BlockReference && !IsFrameAlreadyBoxed(sheetBoxes, ext))))
                {
                    bool hasInner = w >= 450.0 || h >= 300.0;
                    if (hasInner && !IsDuplicateBox(sheetBoxes, ext))
                    {
                        sheetBoxes.Add(ext);
                    }
                }
            }

            // Khung GOM NHÓM (người vẽ kẻ 1 hình chữ nhật bao quanh 2+ tờ rời nhau): không phải 1 tờ. Bỏ khung gom, giữ từng tờ bên
            // trong — nếu không, bước lọc khung lồng phía dưới bỏ mất các tờ con và chỉ tờ đầu tiên được ghi bảng sửa đổi.
            if (sheetBoxes.Count > 2)
            {
                bool Contains(Extents3d o, Extents3d i) =>
                    o.MinPoint.X <= i.MinPoint.X + 10.0 && o.MaxPoint.X >= i.MaxPoint.X - 10.0 &&
                    o.MinPoint.Y <= i.MinPoint.Y + 10.0 && o.MaxPoint.Y >= i.MaxPoint.Y - 10.0;
                bool Disjoint(Extents3d p, Extents3d q) =>
                    p.MaxPoint.X <= q.MinPoint.X + 1.0 || q.MaxPoint.X <= p.MinPoint.X + 1.0 ||
                    p.MaxPoint.Y <= q.MinPoint.Y + 1.0 || q.MaxPoint.Y <= p.MinPoint.Y + 1.0;
                double Area(Extents3d e) => (e.MaxPoint.X - e.MinPoint.X) * (e.MaxPoint.Y - e.MinPoint.Y);
                // Chỉ coi là tờ con khi bên trong có bảng sửa đổi / khung tên riêng (2 hình chiếu đóng khung trong CÙNG 1 tờ thì không)
                var hdrPts = allTexts
                    .Where(t => { string low = t.Raw.ToLowerInvariant(); return low.Contains("nội dung chỉnh sửa") || low.Contains("noi dung chinh sua"); })
                    .Select(t => MidPt(t.Ext)).ToList();
                var groupBoxes = new List<Extents3d>();
                foreach (var ob in sheetBoxes)
                {
                    var inner = sheetBoxes.Where(ib => Area(ib) < Area(ob) * 0.7 && Contains(ob, ib) &&
                                                       hdrPts.Any(p => IsInside(p, ib, 2.0))).ToList();
                    bool twoSheets = inner.Any(p => inner.Any(q => Disjoint(p, q) && Area(q) >= Area(p) * 0.5 && Area(p) >= Area(q) * 0.5));
                    if (twoSheets) groupBoxes.Add(ob);
                }
                if (groupBoxes.Count > 0)
                    sheetBoxes = sheetBoxes.Where(b => !groupBoxes.Any(g => Math.Abs(Area(g) - Area(b)) < 1e-6 && g.MinPoint.DistanceTo(b.MinPoint) < 1e-6)).ToList();
            }

            // Loại bỏ các khung con / khung lồng bên trong 1 tờ bản vẽ đơn lẻ (kể cả khung phụ trong & khung mép 95% của BlockReference) để không ghi trùng 2 lần rev
            if (sheetBoxes.Count > 1)
            {
                sheetBoxes = sheetBoxes.Where(b => !sheetBoxes.Any(outer =>
                {
                    if (Math.Abs(outer.MinPoint.X - b.MinPoint.X) < 1e-3 && Math.Abs(outer.MaxPoint.X - b.MaxPoint.X) < 1e-3 && Math.Abs(outer.MinPoint.Y - b.MinPoint.Y) < 1e-3 && Math.Abs(outer.MaxPoint.Y - b.MaxPoint.Y) < 1e-3)
                        return false;
                    double ow = outer.MaxPoint.X - outer.MinPoint.X;
                    double oh = outer.MaxPoint.Y - outer.MinPoint.Y;
                    double bw = b.MaxPoint.X - b.MinPoint.X;
                    double bh = b.MaxPoint.Y - b.MinPoint.Y;
                    return ow <= 6500.0 && oh <= 5000.0 &&
                           (ow * oh) > (bw * bh) + 100.0 &&
                           outer.MinPoint.X <= b.MinPoint.X + 10.0 &&
                           outer.MaxPoint.X >= b.MaxPoint.X - 10.0 &&
                           outer.MinPoint.Y <= b.MinPoint.Y + 10.0 &&
                           outer.MaxPoint.Y >= b.MaxPoint.Y - 10.0;
                })).ToList();
            }

            // Gom các đối tượng thực sự bị sửa đổi hình học / kích thước (chỉ lấy Dim thực sự thay đổi số đo hoặc được sửa)
            var changedHandleDescs = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var changedDimChanges = new List<(string Handle, string Token)>();
            foreach (var cs in result.ChangeSummary)
            {
                if (string.IsNullOrWhiteSpace(cs.EntityHandle)) continue;
                bool isRealDimEdit = cs.ChangeType.Contains("Radial", StringComparison.OrdinalIgnoreCase) ||
                                     cs.ChangeType.Contains("Stretch", StringComparison.OrdinalIgnoreCase) ||
                                     cs.ChangeType.Contains("Thickness", StringComparison.OrdinalIgnoreCase) ||
                                     cs.ChangeType.Contains("Rebound", StringComparison.OrdinalIgnoreCase) ||
                                     cs.ChangeType.Contains("Text Update", StringComparison.OrdinalIgnoreCase) ||
                                     cs.ChangeType.Contains("Dimension Text Override", StringComparison.OrdinalIgnoreCase) ||
                                     cs.ChangeType.Contains("Arc", StringComparison.OrdinalIgnoreCase);
                if (isRealDimEdit)
                    changedHandleDescs.Add(cs.EntityHandle);
            }
            var modDimPoints = new List<(Point3d Pos, Extents3d Ext, string Desc)>();
            var modGeomExtents = new List<Extents3d>();
            var modTextExtents = new List<Extents3d>();

            Dictionary<ObjectId, List<BlockReference>>? blockRefsByOwner = null;
            foreach (var id in modifiedIds)
            {
                if (id.IsErased) continue;
                if (tr.GetObject(id, OpenMode.ForRead) is not Entity mEnt || mEnt.IsErased || mEnt.Bounds == null) continue;
                var mExt = mEnt.GeometricExtents;

                if (mEnt is Dimension dim)
                {
                    if (changedHandleDescs.Count > 0 && !changedHandleDescs.Contains(dim.Handle.ToString()))
                        continue;
                    if (modDimPoints.Any(p => p.Pos.DistanceTo(dim.TextPosition) < 18.0))
                        continue;
                    modDimPoints.Add((dim.TextPosition, GetTightDimTextBounds(tr, dim), $"{dim.Measurement:G5}"));
                }
                else if (mEnt is Curve && mEnt.OwnerId != msp.ObjectId)
                {
                    // Nét sửa nằm TRONG định nghĩa block (vd chi tiết chèn vào bản vẽ lắp): ghi lần sửa ở mọi tờ có block
                    // chèn trong Model -> lấy vùng nét đó theo từng chỗ chèn.
                    if (blockRefsByOwner == null)
                    {
                        blockRefsByOwner = new Dictionary<ObjectId, List<BlockReference>>();
                        foreach (ObjectId eid in msp)
                        {
                            if (tr.GetObject(eid, OpenMode.ForRead) is BlockReference br0 && !br0.IsErased)
                            {
                                if (!blockRefsByOwner.TryGetValue(br0.BlockTableRecord, out var lst0))
                                    blockRefsByOwner[br0.BlockTableRecord] = lst0 = new List<BlockReference>();
                                lst0.Add(br0);
                            }
                        }
                    }
                    if (blockRefsByOwner.TryGetValue(mEnt.OwnerId, out var refs))
                    {
                        foreach (var br1 in refs)
                        {
                            try
                            {
                                var e2 = mExt;
                                e2.TransformBy(br1.BlockTransform);
                                if (e2.MaxPoint.X - e2.MinPoint.X < 2800.0 && e2.MaxPoint.Y - e2.MinPoint.Y < 2200.0)
                                    modGeomExtents.Add(e2);
                            }
                            catch { }
                        }
                    }
                }
                else if (mEnt is Curve || mEnt is BlockReference)
                {
                    double mw = mExt.MaxPoint.X - mExt.MinPoint.X;
                    double mh = mExt.MaxPoint.Y - mExt.MinPoint.Y;
                    if (mw < 2800.0 && mh < 2200.0)
                    {
                        modGeomExtents.Add(mExt);
                    }
                }
                else if (mEnt is DBText || mEnt is MText || mEnt is AttributeReference || mEnt is Table)
                {
                    modTextExtents.Add(mExt);
                }
            }

            if (modDimPoints.Count == 0 && modGeomExtents.Count == 0 && modTextExtents.Count == 0)
                return;

            // Xác định danh sách các tờ bản vẽ bị ảnh hưởng (nếu không có khung rõ ràng, dùng vùng tổng hợp)
            var targetSheets = new List<Extents3d>();
            if (sheetBoxes.Count > 0)
            {
                foreach (var sb in sheetBoxes)
                {
                    bool hasModInside = modDimPoints.Any(p => IsInside(p.Pos, sb, 10.0)) ||
                                        modGeomExtents.Any(g => IsInside(MidPt(g), sb, 10.0)) ||
                                        modTextExtents.Any(t => IsInside(MidPt(t), sb, 10.0));
                    if (hasModInside)
                    {
                        targetSheets.Add(sb);
                    }
                }
            }

            if (targetSheets.Count == 0 && (modDimPoints.Count > 0 || modGeomExtents.Count > 0 || modTextExtents.Count > 0))
            {
                Extents3d union = modDimPoints.Count > 0 ? modDimPoints[0].Ext : (modGeomExtents.Count > 0 ? modGeomExtents[0] : modTextExtents[0]);
                foreach (var p in modDimPoints) union.AddExtents(p.Ext);
                foreach (var g in modGeomExtents) union.AddExtents(g);
                foreach (var t in modTextExtents) union.AddExtents(t);
                targetSheets.Add(union);
            }

            string author = string.IsNullOrWhiteSpace(request.RevisionAuthor) ? "AI CAD" : request.RevisionAuthor.Trim();
            string dateStr = DateTime.Now.ToString("dd/MM/yyyy");
            string summaryNote = BuildConciseRevisionNote(request, result);
            var redColor = Color.FromColorIndex(ColorMethod.ByAci, 1);
            ObjectId unicodeStyleId = EnsureUnicodeTextStyle(db, tr);

            // Đồng bộ 1 số lần sửa thống nhất (vd 03) trên toàn bộ các tờ được cập nhật dựa theo số revision lớn nhất trong các bảng revision của file
            int globalMaxRev = 0;
            foreach (var sb in targetSheets)
            {
                globalMaxRev = Math.Max(globalMaxRev, PeekMaxSheetRevision(sb, allTexts, allLines, allTables));
            }
            string forcedNextRev = (globalMaxRev + 1).ToString("D2");

            foreach (var sheetExt in targetSheets)
            {
                double sw = Math.Max(100.0, sheetExt.MaxPoint.X - sheetExt.MinPoint.X);
                double sh = Math.Max(100.0, sheetExt.MaxPoint.Y - sheetExt.MinPoint.Y);

                // Tính chiều cao chữ đặc trưng trong tờ bản vẽ
                var sheetHeights = allTexts
                    .Where(t => IsInside(MidPt(t.Ext), sheetExt, 15.0) && t.Height >= 1.5 && t.Height <= sh * 0.08)
                    .Select(t => t.Height)
                    .OrderBy(h => h)
                    .ToList();
                double scaleH = sheetHeights.Count > 0
                    ? sheetHeights[sheetHeights.Count / 2]
                    : SafeClamp(sw * 0.006, 3.0, 28.0);

                var forbiddenZones = CollectSheetTableZones(sheetExt, allTexts, allTables, sw, sh, scaleH);

                // Bước 1: Tìm bảng lịch sử sửa đổi & ghi đúng số lần sửa thống nhất toàn file (forcedNextRev)
                string revNum = UpdateRevisionHistoryTable(
                    db, msp, tr, sheetExt, scaleH, summaryNote, author, dateStr, redColor, unicodeStyleId,
                    allTexts, allLines, allTables, modifiedIds, allObsBoxes, forbiddenZones, forcedNextRev, allCurves);

                if (string.IsNullOrEmpty(revNum))
                {
                    revNum = forcedNextRev;
                }

                // Bước 2: Gắn bong bóng số lần sửa (Rev Bubble) đồng bộ kích thước chuẩn của tờ bản vẽ
                var sheetModDims = modDimPoints.Where(p => IsInside(p.Pos, sheetExt, 15.0)).ToList();
                var placedBubbles = new List<Point3d>();
                var (bubbleRx, bubbleRy, bubbleTextH) = ResolveSheetBubbleSpec(sheetExt, allEntities, allTexts, sw, sh, scaleH);
                var sheetCurves = allCurves
                    .Where(c => !(c.Ext.MaxPoint.X < sheetExt.MinPoint.X || c.Ext.MinPoint.X > sheetExt.MaxPoint.X ||
                                  c.Ext.MaxPoint.Y < sheetExt.MinPoint.Y || c.Ext.MinPoint.Y > sheetExt.MaxPoint.Y))
                    .ToList();
                double minClusterSep = Math.Max(bubbleRx * 5.0, sw * 0.14);

                foreach (var md in sheetModDims)
                {
                    if (placedBubbles.Count >= 4) break;
                    if (placedBubbles.Any(b => b.DistanceTo(md.Pos) < minClusterSep)) continue;
                    // Tránh đặt trùng vào vùng bảng lịch sử / khung tên / bảng kê
                    if (IsInsideAnyZone(md.Pos, forbiddenZones, bubbleRx * 0.5)) continue;

                    Point3d bestPos = FindOpenBubbleSpot(md.Pos, md.Ext, bubbleRx, bubbleRy, allObsBoxes, sheetCurves, forbiddenZones, sheetExt);
                    DrawScaleAwareBubble(msp, tr, bestPos, bubbleRx, bubbleRy, bubbleTextH, revNum, redColor, unicodeStyleId, modifiedIds);
                    placedBubbles.Add(bestPos);
                    allObsBoxes.Add(new Extents3d(
                        new Point3d(bestPos.X - bubbleRx, bestPos.Y - bubbleRy, 0),
                        new Point3d(bestPos.X + bubbleRx, bestPos.Y + bubbleRy, 0)));
                }
                if (placedBubbles.Count == 0)
                {
                    var sheetModGeoms = modGeomExtents
                        .Where(g => IsInside(MidPt(g), sheetExt, 10.0) && !IsInsideAnyZone(MidPt(g), forbiddenZones, bubbleRx * 0.5))
                        .OrderByDescending(g => (g.MaxPoint.X - g.MinPoint.X) * (g.MaxPoint.Y - g.MinPoint.Y))
                        .ToList();
                    if (sheetModGeoms.Count > 0)
                    {
                        var anchorExt = sheetModGeoms[0];
                        var anchorPt = new Point3d(anchorExt.MaxPoint.X, anchorExt.MaxPoint.Y, 0);
                        Point3d bestPos = FindOpenBubbleSpot(anchorPt, anchorExt, bubbleRx, bubbleRy, allObsBoxes, sheetCurves, forbiddenZones, sheetExt);
                        DrawScaleAwareBubble(msp, tr, bestPos, bubbleRx, bubbleRy, bubbleTextH, revNum, redColor, unicodeStyleId, modifiedIds);
                        allObsBoxes.Add(new Extents3d(
                            new Point3d(bestPos.X - bubbleRx, bestPos.Y - bubbleRy, 0),
                            new Point3d(bestPos.X + bubbleRx, bestPos.Y + bubbleRy, 0)));
                    }
                }
            }
        }

        private static (double Rx, double Ry, double TextH) ResolveSheetBubbleSpec(
            Extents3d sheetExt,
            List<Entity> allEntities,
            List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)> allTexts,
            double sw,
            double sh,
            double scaleH)
        {
            var interiorSamples = new List<(double Rx, double Ry, double TextH)>();
            var borderSamples = new List<(double Rx, double Ry, double TextH)>();

            var revNumTexts = allTexts
                .Where(t => IsInside(MidPt(t.Ext), sheetExt, 10.0) &&
                            Regex.IsMatch(t.Raw.Trim(), @"^0[1-9]$"))
                .ToList();

            foreach (var ent in allEntities)
            {
                if (ent.IsErased || ent.Bounds == null) continue;
                Point3d center;
                double rx, ry;
                if (ent is Ellipse el)
                {
                    center = el.Center;
                    if (!IsInside(center, sheetExt, 10.0)) continue;
                    rx = el.MajorRadius;
                    ry = el.MinorRadius;
                    if (rx < 4.0 || rx > sw * 0.06 || ry < 2.0 || ry / Math.Max(rx, 1e-4) > 0.92) continue;
                }
                else if (ent is Circle cir)
                {
                    center = cir.Center;
                    if (!IsInside(center, sheetExt, 10.0)) continue;
                    rx = cir.Radius;
                    ry = cir.Radius * 0.65;
                    if (rx < 3.5 || rx > sw * 0.045) continue;
                }
                else
                {
                    continue;
                }

                // Only match true revision bubbles enclosing an existing 01..09 revision label
                // Khung MText rộng hơn chữ thật ("02" trong khung rộng 17 đặt lệch về một phía): nhận cả khi tâm bong bóng nằm
                // trong khung chữ, không chỉ khi tâm khung chữ gần tâm bong bóng.
                var matchedLbl = revNumTexts
                    .Where(t => MidPt(t.Ext).DistanceTo(center) <= Math.Max(rx * 0.85, 6.0) ||
                                (IsInside(center, t.Ext, Math.Min(rx, 2.0)) && (t.Ext.MaxPoint.Y - t.Ext.MinPoint.Y) <= ry * 3.0))
                    .OrderBy(t => MidPt(t.Ext).DistanceTo(center))
                    .FirstOrDefault();
                if (matchedLbl.Ent == null) continue;

                double txtH = SafeClamp(matchedLbl.Height, ry * 0.75, ry * 1.40);
                bool isInterior = center.Y > sheetExt.MinPoint.Y + sh * 0.16 &&
                                  center.Y < sheetExt.MaxPoint.Y - sh * 0.18;
                if (isInterior)
                    interiorSamples.Add((rx, ry, txtH));
                else
                    borderSamples.Add((rx, ry, txtH));
            }

            if (interiorSamples.Count > 0)
            {
                interiorSamples.Sort((a, b) => a.Rx.CompareTo(b.Rx));
                var med = interiorSamples[interiorSamples.Count / 2];
                return (med.Rx, med.Ry, med.TextH);
            }
            if (borderSamples.Count > 0)
            {
                borderSamples.Sort((a, b) => a.Rx.CompareTo(b.Rx));
                var med = borderSamples[borderSamples.Count / 2];
                // Bong bóng trên hình vẽ cùng cỡ bong bóng trong bảng sửa đổi (bản vẽ thật: "02" cạnh số cũ và "02" trong bảng
                // đều rộng ~9.5); phóng to 1.5 lần làm bong bóng mới to lệch hẳn so với các bong bóng có sẵn.
                double rx = SafeClamp(med.Rx, 3.5, 58.0);
                double ry = SafeClamp(med.Ry, 2.0, 34.0);
                double th = SafeClamp(med.TextH, 1.8, 42.0);
                return (rx, ry, th);
            }

            double refSpan = Math.Min(sw, sh * 1.42);
            double defRx = SafeClamp(refSpan * 0.0138, Math.Max(4.5, scaleH * 1.35), 55.0);
            double defRy = defRx * 0.552;
            double defTextH = SafeClamp(defRy * 1.25, 2.4, 38.0);
            return (defRx, defRy, defTextH);
        }

        internal static Extents3d GetTightDimTextBounds(Transaction tr, Dimension dim)
        {
            try
            {
                if (!dim.DimBlockId.IsNull && !dim.DimBlockId.IsErased &&
                    tr.GetObject(dim.DimBlockId, OpenMode.ForRead) is BlockTableRecord btr)
                {
                    bool hasBox = false;
                    var textBox = new Extents3d();
                    foreach (ObjectId subId in btr)
                    {
                        if (subId.IsErased) continue;
                        if (tr.GetObject(subId, OpenMode.ForRead) is Entity subEnt &&
                            (subEnt is MText || subEnt is DBText) &&
                            subEnt.Bounds != null)
                        {
                            var se = subEnt.GeometricExtents;
                            if (!hasBox)
                            {
                                textBox = se;
                                hasBox = true;
                            }
                            else
                            {
                                textBox.AddExtents(se);
                            }
                        }
                    }
                    if (hasBox)
                    {
                        return textBox;
                    }
                }
            }
            catch { }

            double txtH = SafeClamp(dim.Dimtxt * Math.Max(1.0, dim.Dimscale), 2.5, 40.0);
            double halfW = Math.Max(txtH * 2.5, 6.0);
            double halfH = Math.Max(txtH * 0.9, 2.5);
            return new Extents3d(
                new Point3d(dim.TextPosition.X - halfW, dim.TextPosition.Y - halfH, 0),
                new Point3d(dim.TextPosition.X + halfW, dim.TextPosition.Y + halfH, 0));
        }

        private static ObjectId EnsureUnicodeTextStyle(Database db, Transaction tr)
        {
            var tst = (TextStyleTable)tr.GetObject(db.TextStyleTableId, OpenMode.ForRead);
            const string styleName = "AIDWG_UNICODE";
            if (tst.Has(styleName))
            {
                return tst[styleName];
            }
            // Only reuse an upright regular TrueType font (never match italic timesi.ttf / bold variants)
            foreach (ObjectId stId in tst)
            {
                if (tr.GetObject(stId, OpenMode.ForRead) is TextStyleTableRecord rec && !rec.IsErased)
                {
                    string baseFn = System.IO.Path.GetFileName((rec.FileName ?? string.Empty).Trim()).ToLowerInvariant();
                    bool isUprightRegular =
                        baseFn == "arial.ttf" ||
                        baseFn == "times.ttf" ||
                        baseFn == "tahoma.ttf" ||
                        baseFn == "calibri.ttf" ||
                        baseFn == "segoeui.ttf" ||
                        baseFn == "verdana.ttf";
                    if (isUprightRegular &&
                        string.IsNullOrWhiteSpace(rec.BigFontFileName) &&
                        !rec.IsShapeFile &&
                        Math.Abs(rec.ObliquingAngle) < 0.01)
                    {
                        return stId;
                    }
                }
            }
            if (!tst.IsWriteEnabled) tst.UpgradeOpen();
            var newStyle = new TextStyleTableRecord
            {
                Name = styleName,
                FileName = "arial.ttf",
                BigFontFileName = string.Empty,
                ObliquingAngle = 0.0
            };
            ObjectId newId = tst.Add(newStyle);
            tr.AddNewlyCreatedDBObject(newStyle, true);
            return newId;
        }

        private static List<Extents3d> CollectSheetTableZones(
            Extents3d sheetExt,
            List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)> allTexts,
            List<Table> allTables,
            double sw,
            double sh,
            double scaleH)
        {
            var zones = new List<Extents3d>();
            foreach (var tbl in allTables)
            {
                if (tbl.Bounds != null && IsInside(MidPt(tbl.GeometricExtents), sheetExt, 15.0))
                {
                    zones.Add(tbl.GeometricExtents);
                }
            }
            // Bảo vệ toàn bộ dải Khung tên dưới đáy & lưới số đường viền quanh 4 cạnh
            // sw/sh được ép tối thiểu 100 nên với "tờ" nhỏ (khung bao vùng sửa khi không nhận ra tờ) góc có thể đảo -> dùng hộp an toàn
            AddZoneSafe(zones, sheetExt.MinPoint.X, sheetExt.MinPoint.Y, sheetExt.MaxPoint.X, sheetExt.MinPoint.Y + sh * 0.165);
            AddZoneSafe(zones, sheetExt.MinPoint.X + sw * 0.44, sheetExt.MaxPoint.Y - sh * 0.25, sheetExt.MaxPoint.X, sheetExt.MaxPoint.Y);

            // Phát hiện thêm các tiêu đề bảng nếu nằm vị trí khác trên tờ
            foreach (var t in allTexts)
            {
                if (!IsInside(MidPt(t.Ext), sheetExt, 10.0)) continue;
                string low = t.Raw.ToLowerInvariant();
                if (low.Contains("nội dung chỉnh sửa") || low.Contains("tên sản phẩm") || low.Contains("bảng kê"))
                {
                    // Kẹp vào khung tờ có thể làm góc dưới vượt góc trên (chữ sát/ngoài mép) -> Extents3d ném eInvalidInput
                    // và AutoCAD hủy cả bản sửa. Sắp lại thứ tự, bỏ vùng rỗng.
                    double zx1 = Math.Max(sheetExt.MinPoint.X, t.Ext.MinPoint.X - scaleH * 8.0);
                    double zy1 = Math.Max(sheetExt.MinPoint.Y, t.Ext.MinPoint.Y - sh * 0.20);
                    double zx2 = Math.Min(sheetExt.MaxPoint.X, t.Ext.MaxPoint.X + sw * 0.35);
                    double zy2 = Math.Min(sheetExt.MaxPoint.Y, t.Ext.MaxPoint.Y + scaleH * 3.0);
                    AddZoneSafe(zones, zx1, zy1, zx2, zy2);
                }
            }
            return zones;
        }

        // Math.Clamp ném lỗi khi min > max (tờ/khung nhỏ hơn bong bóng) -> lấy điểm giữa thay vì hủy cả bản sửa
        private static double SafeClamp(double v, double lo, double hi)
        {
            if (double.IsNaN(lo) || double.IsNaN(hi)) return v;
            if (lo > hi) return (lo + hi) * 0.5;
            return v < lo ? lo : (v > hi ? hi : v);
        }

        private static void AddZoneSafe(List<Extents3d> zones, double x1, double y1, double x2, double y2)
        {
            double minX = Math.Min(x1, x2), maxX = Math.Max(x1, x2);
            double minY = Math.Min(y1, y2), maxY = Math.Max(y1, y2);
            if (maxX - minX <= 1e-6 || maxY - minY <= 1e-6) return;
            zones.Add(new Extents3d(new Point3d(minX, minY, 0), new Point3d(maxX, maxY, 0)));
        }

        private static bool IsInsideAnyZone(Point3d pt, List<Extents3d> zones, double margin)
            => zones.Any(z => IsInside(pt, z, margin));

        private static bool BoxOverlapsAnyZone(Point3d center, double rx, double ry, List<Extents3d> zones, double margin)
        {
            foreach (var z in zones)
            {
                if (!(center.X + rx + margin < z.MinPoint.X || center.X - rx - margin > z.MaxPoint.X ||
                      center.Y + ry + margin < z.MinPoint.Y || center.Y - ry - margin > z.MaxPoint.Y))
                {
                    return true;
                }
            }
            return false;
        }

        private static int PeekMaxSheetRevision(
            Extents3d sheetExt,
            List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)> allTexts,
            List<Line> allLines,
            List<Table> allTables)
        {
            int best = 0;
            foreach (var tbl in allTables)
            {
                if (tbl.Bounds == null || !IsInside(MidPt(tbl.GeometricExtents), sheetExt, 15.0)) continue;
                int revCol = -1, descCol = -1, dateCol = -1, headerRow = -1;
                for (int r = 0; r < tbl.Rows.Count && headerRow < 0; r++)
                {
                    for (int c = 0; c < tbl.Columns.Count; c++)
                    {
                        string val = (tbl.Cells[r, c].TextString ?? string.Empty).Trim().ToLowerInvariant();
                        if (val.Contains("nội dung") || val.Contains("chỉnh sửa") || val.Contains("description")) descCol = c;
                        if (val == "lần" || val == "rev" || val.Contains("số lần")) revCol = c;
                        if (val.Contains("ngày") || val.Contains("date")) dateCol = c;
                    }
                    if (descCol >= 0 || (revCol >= 0 && dateCol >= 0)) headerRow = r;
                }
                if (headerRow >= 0 && revCol >= 0)
                {
                    for (int r = headerRow + 1; r < tbl.Rows.Count; r++)
                    {
                        string rc = (tbl.Cells[r, revCol].TextString ?? string.Empty).Trim();
                        if (Regex.IsMatch(rc, @"^0[1-9]$") && int.TryParse(rc, out int rn)) best = Math.Max(best, rn);
                    }
                }
            }
            var sheetTexts = allTexts.Where(t => IsInside(MidPt(t.Ext), sheetExt, 15.0)).ToList();
            var descHeader = sheetTexts.FirstOrDefault(t =>
            {
                string low = t.Raw.ToLowerInvariant();
                return low.Contains("nội dung chỉnh sửa") || low.Contains("noi dung chinh sua");
            });
            if (descHeader.Ent != null)
            {
                double hdrY = MidPt(descHeader.Ext).Y;
                double minRevY = hdrY - Math.Max(descHeader.Height * 14.0, (sheetExt.MaxPoint.Y - sheetExt.MinPoint.Y) * 0.14);
                double minRevX = descHeader.Ext.MinPoint.X - Math.Max(descHeader.Height * 10.0, 180.0);
                foreach (var t in sheetTexts)
                {
                    double cx = GetTextColAnchorX(t);
                    double cy = MidPt(t.Ext).Y;
                    if (cy < hdrY - descHeader.Height * 0.6 && cy >= minRevY &&
                        cx >= minRevX && cx < descHeader.Ext.MinPoint.X + 5.0)
                    {
                        string s = t.Raw.Trim();
                        if (Regex.IsMatch(s, @"^0[1-9]$") && int.TryParse(s, out int rn))
                        {
                            // Chỉ tính là lần sửa đã ghi nếu cùng hàng có ít nhất 1 chữ mô tả/người sửa/ngày sửa (bỏ qua dòng mẫu trống chỉ có "01")
                            bool hasRowDetail = sheetTexts.Any(o =>
                                o.Ent.ObjectId != t.Ent.ObjectId &&
                                Math.Abs(MidPt(o.Ext).Y - cy) <= Math.Max(t.Height * 2.5, 14.0) &&
                                GetTextColAnchorX(o) >= descHeader.Ext.MinPoint.X - 2.0);
                            if (hasRowDetail) best = Math.Max(best, rn);
                        }
                    }
                }
            }
            return Math.Min(best, 10);
        }

        private static string UpdateRevisionHistoryTable(
            Database db,
            BlockTableRecord msp,
            Transaction tr,
            Extents3d sheetExt,
            double scaleH,
            string revNote,
            string author,
            string dateStr,
            Color redColor,
            ObjectId unicodeStyleId,
            List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)> allTexts,
            List<Line> allLines,
            List<Table> allTables,
            HashSet<ObjectId> modifiedIds,
            List<Extents3d> allObsBoxes,
            List<Extents3d> forbiddenZones,
            string? forcedNextRev = null,
            List<(Curve Ent, Extents3d Ext)>? allCurves = null)
        {
            // A. Bảng native ACAD_TABLE
            foreach (var tbl in allTables)
            {
                if (tbl.Bounds == null || !IsInside(MidPt(tbl.GeometricExtents), sheetExt, 15.0)) continue;
                int revCol = -1, descCol = -1, authCol = -1, dateCol = -1, headerRow = -1;
                for (int r = 0; r < tbl.Rows.Count && headerRow < 0; r++)
                {
                    for (int c = 0; c < tbl.Columns.Count; c++)
                    {
                        string val = (tbl.Cells[r, c].TextString ?? string.Empty).Trim().ToLowerInvariant();
                        if (val.Contains("nội dung") || val.Contains("chỉnh sửa") || val.Contains("description")) descCol = c;
                        if (val == "lần" || val == "rev" || val.Contains("số lần")) revCol = c;
                        if (val.Contains("người") || val.Contains("author") || val.Contains("by")) authCol = c;
                        if (val.Contains("ngày") || val.Contains("date")) dateCol = c;
                    }
                    if (descCol >= 0 || (revCol >= 0 && dateCol >= 0))
                    {
                        headerRow = r;
                    }
                }
                if (headerRow < 0) continue;

                int maxRev = 0;
                int targetRow = -1;
                for (int r = headerRow + 1; r < tbl.Rows.Count; r++)
                {
                    string revCell = revCol >= 0 ? (tbl.Cells[r, revCol].TextString ?? string.Empty).Trim() : string.Empty;
                    string descCell = descCol >= 0 ? (tbl.Cells[r, descCol].TextString ?? string.Empty).Trim() : string.Empty;
                    if (int.TryParse(revCell, out int rn)) maxRev = Math.Max(maxRev, rn);
                    if (targetRow < 0 && string.IsNullOrWhiteSpace(revCell) && string.IsNullOrWhiteSpace(descCell))
                    {
                        targetRow = r;
                    }
                }

                string nextRev = !string.IsNullOrEmpty(forcedNextRev)
                    ? forcedNextRev
                    : (maxRev + 1).ToString("D2");
                if (!tbl.IsWriteEnabled) tbl.UpgradeOpen();
                if (targetRow < 0)
                {
                    double tblRowH = tbl.Rows.Count > headerRow + 1 ? tbl.Rows[headerRow + 1].Height : Math.Max(scaleH * 2.4, 8.0);
                    tbl.InsertRows(tbl.Rows.Count, tblRowH, 1);
                    targetRow = tbl.Rows.Count - 1;
                }
                if (revCol >= 0) tbl.Cells[targetRow, revCol].TextString = nextRev;
                if (descCol >= 0) tbl.Cells[targetRow, descCol].TextString = revNote;
                if (authCol >= 0) tbl.Cells[targetRow, authCol].TextString = author;
                if (dateCol >= 0) tbl.Cells[targetRow, dateCol].TextString = dateStr;
                tbl.RecordGraphicsModified(true);
                modifiedIds.Add(tbl.ObjectId);
                if (tbl.Bounds != null)
                {
                    allObsBoxes.Add(tbl.GeometricExtents);
                    forbiddenZones.Add(tbl.GeometricExtents);
                }
                return nextRev;
            }

            // B. Bảng kẻ bằng LINE + DBText/MText chuẩn nhà máy ("Lần | Nội dung chỉnh sửa | Người sửa | Ngày sửa")
            var sheetTexts = allTexts.Where(t => IsInside(MidPt(t.Ext), sheetExt, 15.0)).ToList();
            var descHeader = sheetTexts.FirstOrDefault(t =>
            {
                string low = t.Raw.ToLowerInvariant();
                return low.Contains("nội dung chỉnh sửa") || low.Contains("noi dung chinh sua");
            });
            if (descHeader.Ent == null) return string.Empty;

            double hdrY = MidPt(descHeader.Ext).Y;
            double hdrTol = Math.Max(descHeader.Height * 2.5, 25.0);
            var hdrRow = sheetTexts
                .Where(t => Math.Abs(MidPt(t.Ext).Y - hdrY) <= hdrTol)
                .OrderBy(t => t.Ext.MinPoint.X)
                .ToList();

            var revHdr = hdrRow.FirstOrDefault(t => t.Raw.Trim().Equals("Lần", StringComparison.OrdinalIgnoreCase) ||
                                                    t.Raw.Trim().Equals("Lan", StringComparison.OrdinalIgnoreCase) ||
                                                    t.Raw.Trim().Equals("Rev", StringComparison.OrdinalIgnoreCase));
            var authHdr = hdrRow.FirstOrDefault(t => t.Raw.ToLowerInvariant().Contains("người sửa") || t.Raw.ToLowerInvariant().Contains("nguoi sua"));
            var dateHdr = hdrRow.FirstOrDefault(t => t.Raw.ToLowerInvariant().Contains("ngày sửa") || t.Raw.ToLowerInvariant().Contains("ngay sua"));

            double searchMinX = (revHdr.Ent != null ? revHdr.Ext.MinPoint.X : descHeader.Ext.MinPoint.X) - scaleH * 5.0;
            double searchMaxX = Math.Min(sheetExt.MaxPoint.X + 10.0,
                (dateHdr.Ent != null ? dateHdr.Ext.MaxPoint.X : descHeader.Ext.MaxPoint.X) + scaleH * 14.0);
            double shH = sheetExt.MaxPoint.Y - sheetExt.MinPoint.Y;
            double searchMinY = hdrY - Math.Min(shH * 0.18, Math.Max(scaleH * 22.0, 220.0));
            double searchMaxY = hdrY + hdrTol * 1.4;

            double sheetInnerRightX = sheetExt.MaxPoint.X;
            foreach (ObjectId midChk in msp)
            {
                if (midChk.IsErased) continue;
                if (tr.GetObject(midChk, OpenMode.ForRead) is BlockReference blkChk && !blkChk.IsErased && blkChk.Bounds != null &&
                    tr.GetObject(blkChk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btrChk &&
                    !btrChk.IsFromExternalReference && !btrChk.IsLayout)
                {
                    var be = blkChk.GeometricExtents;
                    if (be.MinPoint.X <= sheetExt.MinPoint.X + 40.0 && be.MaxPoint.X >= sheetExt.MaxPoint.X - 40.0 &&
                        be.MinPoint.Y <= sheetExt.MinPoint.Y + 40.0 && be.MaxPoint.Y >= sheetExt.MaxPoint.Y - 40.0)
                    {
                        foreach (ObjectId sid in btrChk)
                        {
                            if (tr.GetObject(sid, OpenMode.ForRead) is Polyline subPl && subPl.Bounds != null)
                            {
                                var se = subPl.GeometricExtents;
                                double swInner = (se.MaxPoint.X - se.MinPoint.X) * Math.Abs(blkChk.ScaleFactors.X);
                                if (swInner >= (sheetExt.MaxPoint.X - sheetExt.MinPoint.X) * 0.72)
                                {
                                    Point3d wMax = se.MaxPoint.TransformBy(blkChk.BlockTransform);
                                    if (wMax.X <= sheetExt.MaxPoint.X + 2.0 && wMax.X >= sheetExt.MaxPoint.X - (sheetExt.MaxPoint.X - sheetExt.MinPoint.X) * 0.10)
                                        sheetInnerRightX = Math.Min(sheetInnerRightX, wMax.X);
                                }
                            }
                        }
                    }
                }
            }

            // Dùng đường ngang tiêu đề/bảng để lấy chính xác biên trái & biên phải thật của bảng (tránh thiếu đường dọc ngoài cùng bên phải)
            var hdrHorizCandidates = allLines
                .Where(l => Math.Abs(l.StartPoint.Y - l.EndPoint.Y) < 1.5 &&
                            l.StartPoint.Y <= searchMaxY && l.StartPoint.Y >= searchMinY &&
                            Math.Min(l.StartPoint.X, l.EndPoint.X) <= descHeader.Ext.MinPoint.X &&
                            Math.Max(l.StartPoint.X, l.EndPoint.X) >= (dateHdr.Ent != null ? dateHdr.Ext.MinPoint.X : descHeader.Ext.MaxPoint.X) &&
                            Math.Max(l.StartPoint.X, l.EndPoint.X) <= sheetInnerRightX + 4.0)
                .ToList();

            double leftClampX = revHdr.Ent != null
                ? revHdr.Ext.MinPoint.X - Math.Max(descHeader.Height * 4.0, 45.0)
                : descHeader.Ext.MinPoint.X - Math.Max(descHeader.Height * 6.5, 85.0);
            double inferredLeftX = hdrHorizCandidates.Count > 0
                ? Math.Max(leftClampX, hdrHorizCandidates.Min(l => Math.Min(l.StartPoint.X, l.EndPoint.X)))
                : (revHdr.Ent != null ? revHdr.Ext.MinPoint.X - descHeader.Height * 1.2 : descHeader.Ext.MinPoint.X - descHeader.Height * 4.0);
            double inferredRightX = Math.Min(sheetInnerRightX, hdrHorizCandidates.Count > 0
                ? hdrHorizCandidates.Max(l => Math.Max(l.StartPoint.X, l.EndPoint.X))
                : (dateHdr.Ent != null ? dateHdr.Ext.MaxPoint.X : descHeader.Ext.MaxPoint.X) + descHeader.Height * 1.8);

            searchMinX = Math.Max(leftClampX - 5.0, Math.Min(searchMinX, inferredLeftX - 5.0));
            searchMaxX = Math.Max(searchMaxX, inferredRightX + 5.0);

            // Tìm các đường dọc thuộc bảng sửa đổi (chỉ lấy vách nằm đúng vùng bảng, tránh đường vẽ hình học hoặc bảng kê liền kề)
            var tableVLines = allLines
                .Where(l => Math.Abs(l.StartPoint.X - l.EndPoint.X) < 1.5 &&
                            l.StartPoint.X >= inferredLeftX - 3.0 && l.StartPoint.X <= inferredRightX + 3.0 &&
                            Math.Max(l.StartPoint.Y, l.EndPoint.Y) >= hdrY - hdrTol &&
                            Math.Max(l.StartPoint.Y, l.EndPoint.Y) <= hdrY + hdrTol * 2.0 &&
                            Math.Min(l.StartPoint.Y, l.EndPoint.Y) >= searchMinY &&
                            Math.Min(l.StartPoint.Y, l.EndPoint.Y) < hdrY)
                .OrderBy(l => l.StartPoint.X)
                .ToList();

            var distinctColXs = new List<double>();
            foreach (var vl in tableVLines)
            {
                if (distinctColXs.Count == 0 || Math.Abs(vl.StartPoint.X - distinctColXs[^1]) > 4.0)
                    distinctColXs.Add(vl.StartPoint.X);
            }

            // Chỉ bổ sung biên trái nếu chưa có vách dọc thực tế nằm bên trái cột đầu tiên
            double firstHdrX = revHdr.Ent != null ? revHdr.Ext.MinPoint.X : descHeader.Ext.MinPoint.X;
            if (distinctColXs.Count == 0 || distinctColXs[0] > firstHdrX - 1.0)
                distinctColXs.Insert(0, Math.Max(inferredLeftX, firstHdrX - Math.Max(descHeader.Height * 2.5, 20.0)));
            if (distinctColXs.Count == 0 || distinctColXs[^1] < inferredRightX - 6.0)
                distinctColXs.Add(inferredRightX);

            if (distinctColXs.Count < 2) return string.Empty;

            double tblLeftX = distinctColXs.First();
            double tblRightX = distinctColXs.Last();

            // Bổ sung ranh giới cột từ tiêu đề hdrRow nếu còn thiếu vách ngăn nội bộ (< 5 mốc = 4 cột)
            if (distinctColXs.Count < 5)
            {
                var inferredCols = new List<double>(distinctColXs);
                var orderedHdr = new List<Extents3d>();
                if (revHdr.Ent != null) orderedHdr.Add(revHdr.Ext);
                orderedHdr.Add(descHeader.Ext);
                if (authHdr.Ent != null) orderedHdr.Add(authHdr.Ext);
                if (dateHdr.Ent != null) orderedHdr.Add(dateHdr.Ext);
                orderedHdr.Sort((a, b) => a.MinPoint.X.CompareTo(b.MinPoint.X));

                for (int hi = 0; hi < orderedHdr.Count - 1; hi++)
                {
                    double gapStart = orderedHdr[hi].MaxPoint.X;
                    double gapEnd = orderedHdr[hi + 1].MinPoint.X;
                    if (!inferredCols.Any(x => x >= Math.Min(gapStart, gapEnd) - 2.0 && x <= Math.Max(gapStart, gapEnd) + 2.0))
                    {
                        double sepX;
                        if (revHdr.Ent != null && orderedHdr[hi].MinPoint.X == revHdr.Ext.MinPoint.X)
                        {
                            // Cột "Lần" thường hẹp sát "Nội dung chỉnh sửa": đặt vách tách ngay trước MinX của "Nội dung chỉnh sửa"
                            sepX = gapEnd > gapStart + 1.5
                                ? (gapStart + gapEnd) * 0.5
                                : Math.Max(orderedHdr[hi].MinPoint.X + Math.Max(descHeader.Height * 2.5, 8.0), gapEnd - Math.Max(1.0, descHeader.Height * 0.35));
                        }
                        else
                        {
                            sepX = orderedHdr[hi].MinPoint.X == descHeader.Ext.MinPoint.X
                                ? gapEnd - Math.Max(3.0, descHeader.Height * 0.5)
                                : (gapStart + gapEnd) * 0.5;
                        }
                        inferredCols.Add(sepX);
                    }
                }
                inferredCols.Sort();
                var dedupCols = new List<double>();
                foreach (double x in inferredCols)
                {
                    if (dedupCols.Count == 0 || Math.Abs(x - dedupCols[^1]) > 1.5)
                        dedupCols.Add(x);
                }
                distinctColXs = dedupCols;
                tblLeftX = distinctColXs.First();
                tblRightX = distinctColXs.Last();
            }

            var tableHLines = allLines
                .Where(l => Math.Abs(l.StartPoint.Y - l.EndPoint.Y) < 1.5 &&
                            l.StartPoint.Y <= searchMaxY && l.StartPoint.Y >= searchMinY &&
                            Math.Min(l.StartPoint.X, l.EndPoint.X) <= tblLeftX + 18.0 &&
                            Math.Max(l.StartPoint.X, l.EndPoint.X) >= tblRightX - Math.Max(20.0, (tblRightX - tblLeftX) * 0.18))
                .Select(l => l.StartPoint.Y)
                .OrderByDescending(y => y)
                .ToList();

            var distinctRowYs = new List<double>();
            foreach (double y in tableHLines)
            {
                if (distinctRowYs.Count == 0 || Math.Abs(y - distinctRowYs[^1]) > 2.0)
                    distinctRowYs.Add(y);
            }
            if (distinctRowYs.Count == 0) return string.Empty;
            if (distinctRowYs.Count == 1)
            {
                distinctRowYs.Insert(0, distinctRowYs[0] + Math.Max(descHeader.Height * 2.4, 7.0));
            }

            // Khoảng Y của hàng dữ liệu đầu tiên ngay dưới hàng tiêu đề
            double hdrBotY = distinctRowYs.Where(y => y < hdrY).DefaultIfEmpty(hdrY - Math.Max(descHeader.Height * 2.4, 7.0)).First();
            double rowH = SafeClamp(descHeader.Height * 2.4, 6.0, Math.Max(descHeader.Height * 3.2, scaleH * 2.8));
            var belowYs = distinctRowYs.Where(y => y <= hdrBotY + 1.0).OrderByDescending(y => y).ToList();
            if (belowYs.Count >= 2)
            {
                double gap = belowYs[0] - belowYs[1];
                if (gap >= descHeader.Height * 1.3 && gap <= scaleH * 6.5)
                    rowH = gap;
            }

            // Đọc các dòng đã ghi dữ liệu dưới hdrBotY (dừng ngay nếu gặp khoảng trống lớn tách rời sang hình vẽ/chú thích bên dưới)
            var rawDataCands = sheetTexts
                .Where(t => MidPt(t.Ext).Y < hdrBotY - 0.5 &&
                            MidPt(t.Ext).Y >= searchMinY &&
                            MidPt(t.Ext).X >= tblLeftX - 2.0 &&
                            MidPt(t.Ext).X <= tblRightX + 2.0)
                .OrderByDescending(t => MidPt(t.Ext).Y)
                .ToList();
            var dataTexts = new List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)>();
            double prevRowAnchorY = hdrBotY;
            foreach (var dtCand in rawDataCands)
            {
                double cy = MidPt(dtCand.Ext).Y;
                if (prevRowAnchorY - cy > Math.Max(rowH * 1.9, descHeader.Height * 4.5))
                    break;
                dataTexts.Add(dtCand);
                prevRowAnchorY = cy;
            }

            int gridMaxRev = 0;
            double lowestPopulatedY = hdrBotY;
            (Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer) templateRevSlot = default;
            foreach (var dt in dataTexts)
            {
                double cy = MidPt(dt.Ext).Y;
                double cx = GetTextColAnchorX(dt);
                bool inRevCol = revHdr.Ent != null
                    ? cx >= tblLeftX - 5.0 && cx <= (distinctColXs.Count > 1 ? distinctColXs[1] + 5.0 : descHeader.Ext.MinPoint.X)
                    : cx <= descHeader.Ext.MinPoint.X;
                if (inRevCol && Regex.IsMatch(dt.Raw.Trim(), @"^0[1-9]$") && int.TryParse(dt.Raw.Trim(), out int rInt))
                {
                    bool hasRowDetail = dataTexts.Any(o =>
                        o.Ent.ObjectId != dt.Ent.ObjectId &&
                        Math.Abs(MidPt(o.Ext).Y - cy) <= Math.Max(dt.Height * 2.5, rowH * 0.75) &&
                        GetTextColAnchorX(o) >= descHeader.Ext.MinPoint.X - 2.0);
                    if (hasRowDetail)
                    {
                        gridMaxRev = Math.Max(gridMaxRev, rInt);
                        if (cy < lowestPopulatedY) lowestPopulatedY = cy;
                    }
                    else if (rInt == 1 && templateRevSlot.Ent == null)
                    {
                        templateRevSlot = dt;
                    }
                }
                else
                {
                    if (cy < lowestPopulatedY) lowestPopulatedY = cy;
                }
            }

            string nextRevStr = !string.IsNullOrEmpty(forcedNextRev)
                ? forcedNextRev
                : (gridMaxRev + 1).ToString("D2");
            double cellTextH = dataTexts.Count > 0
                ? dataTexts.Select(t => t.Height).OrderBy(h => h).ElementAt(dataTexts.Count / 2)
                : descHeader.Height;
            cellTextH = SafeClamp(cellTextH, 1.8, rowH * 0.58);
            string layer = dataTexts.Count > 0 ? dataTexts[0].Layer : descHeader.Layer;

            bool useTemplateSlot = templateRevSlot.Ent != null && nextRevStr == "01";
            double newRowTopY;
            bool hasExistingEmptySlot;
            if (useTemplateSlot)
            {
                double tCy = MidPt(templateRevSlot.Ext).Y;
                newRowTopY = belowYs.Where(y => y >= tCy).DefaultIfEmpty(hdrBotY).Last();
                double slotBotCand = belowYs.Where(y => y < tCy).DefaultIfEmpty(newRowTopY - rowH).First();
                if (newRowTopY - slotBotCand >= cellTextH * 1.4 && newRowTopY - slotBotCand <= rowH * 2.2)
                    rowH = newRowTopY - slotBotCand;
                hasExistingEmptySlot = belowYs.Any(y => Math.Abs(y - (newRowTopY - rowH)) <= rowH * 0.35);
            }
            else
            {
                // Xác định vùng hàng mới (dùng hàng trống có sẵn ngay dưới dòng cuối nếu còn chỗ, hoặc kẻ thêm 1 hàng bên dưới)
                newRowTopY = dataTexts.Count == 0
                    ? hdrBotY
                    : belowYs.Where(y => y >= lowestPopulatedY - 2.0).DefaultIfEmpty(hdrBotY).Last();
                if (dataTexts.Count > 0)
                {
                    var nextBorderBelow = belowYs.Where(y => y < lowestPopulatedY - rowH * 0.35).OrderByDescending(y => y).ToList();
                    if (nextBorderBelow.Count > 0)
                        newRowTopY = nextBorderBelow[0];
                    else if (belowYs.Count > 0)
                        newRowTopY = belowYs[belowYs.Count - 1];
                    else
                        newRowTopY = Math.Min(hdrBotY, lowestPopulatedY - rowH * 0.55);
                }

                hasExistingEmptySlot = belowYs.Any(y => Math.Abs(y - (newRowTopY - rowH)) <= rowH * 0.35) &&
                                       !dataTexts.Any(t => MidPt(t.Ext).Y < newRowTopY && MidPt(t.Ext).Y > newRowTopY - rowH * 1.15);
            }

            double newRowBotY = newRowTopY - rowH;
            double rowMidY = (newRowTopY + newRowBotY) * 0.5;

            // Bảng đã kín (dòng mới phải kẻ thêm) mà ngay dưới bảng là hình vẽ / kích thước: kẻ xuống sẽ ĐÈ lên hình. Khi đó ghi
            // sang bảng nối tiếp sát bên trái (chép hàng tiêu đề + 1 dòng mới, cùng cao độ với bảng cũ) nếu chỗ đó trống.
            double dxShift = 0.0;
            bool continuationTable = false;
            double hdrTopY = tableVLines
                .Select(l => Math.Max(l.StartPoint.Y, l.EndPoint.Y))
                .Where(y => y > hdrY)
                .DefaultIfEmpty(hdrBotY + rowH)
                .Max();
            if (!hasExistingEmptySlot)
            {
                double tblW = tblRightX - tblLeftX;
                int belowHits = CountAreaHits(tblLeftX, newRowBotY, tblRightX, newRowTopY, rowH, allTexts, allObsBoxes, allCurves, sheetExt);
                if (belowHits > 0 && tblW > 1.0)
                {
                    double contBotY = hdrBotY - rowH;
                    double cx0 = tblLeftX - tblW;
                    bool insideSheet = cx0 >= sheetExt.MinPoint.X + 1.0 && contBotY >= sheetExt.MinPoint.Y + 1.0;
                    int leftHits = insideSheet
                        ? CountAreaHits(cx0, contBotY, tblLeftX, hdrTopY, rowH, allTexts, allObsBoxes, allCurves, sheetExt)
                        : int.MaxValue;
                    if (leftHits < belowHits)
                    {
                        continuationTable = true;
                        dxShift = -tblW;
                        newRowTopY = hdrBotY;
                        newRowBotY = contBotY;
                        rowMidY = (newRowTopY + newRowBotY) * 0.5;
                    }
                }
            }

            if (continuationTable)
            {
                // Khung bảng nối tiếp: 3 đường ngang (đỉnh tiêu đề, đáy tiêu đề, đáy dòng mới) + vách cột như bảng cũ
                foreach (double yy in new[] { hdrTopY, hdrBotY, newRowBotY })
                {
                    var hl = new Line(new Point3d(tblLeftX + dxShift, yy, 0), new Point3d(tblRightX + dxShift, yy, 0)) { Color = redColor, Layer = layer };
                    msp.AppendEntity(hl);
                    tr.AddNewlyCreatedDBObject(hl, true);
                    modifiedIds.Add(hl.ObjectId);
                }
                foreach (double colX in distinctColXs)
                {
                    var vl = new Line(new Point3d(colX + dxShift, hdrTopY, 0), new Point3d(colX + dxShift, newRowBotY, 0)) { Color = redColor, Layer = layer };
                    msp.AppendEntity(vl);
                    tr.AddNewlyCreatedDBObject(vl, true);
                    modifiedIds.Add(vl.ObjectId);
                }
                // Chép chữ hàng tiêu đề ("Lần | Nội dung chỉnh sửa | Người sửa | Ngày sửa")
                var disp = Matrix3d.Displacement(new Vector3d(dxShift, 0, 0));
                foreach (var ht in hdrRow)
                {
                    double hx = MidPt(ht.Ext).X, hyMid = MidPt(ht.Ext).Y;
                    if (hx < tblLeftX - 1.0 || hx > tblRightX + 1.0) continue;
                    if (hyMid < hdrBotY - 0.5 || hyMid > hdrTopY + 0.5) continue;
                    if (ht.Ent.GetTransformedCopy(disp) is Entity hc)
                    {
                        hc.Color = redColor;
                        msp.AppendEntity(hc);
                        tr.AddNewlyCreatedDBObject(hc, true);
                        modifiedIds.Add(hc.ObjectId);
                    }
                }
            }
            else if (!hasExistingEmptySlot)
            {
                foreach (var vl in tableVLines)
                {
                    double minY = Math.Min(vl.StartPoint.Y, vl.EndPoint.Y);
                    if (Math.Abs(minY - newRowTopY) <= rowH * 0.5)
                    {
                        if (!vl.IsWriteEnabled) vl.UpgradeOpen();
                        if (vl.StartPoint.Y < vl.EndPoint.Y)
                            vl.StartPoint = new Point3d(vl.StartPoint.X, newRowBotY, vl.StartPoint.Z);
                        else
                            vl.EndPoint = new Point3d(vl.EndPoint.X, newRowBotY, vl.EndPoint.Z);
                        vl.RecordGraphicsModified(true);
                    }
                }
                var hLineNew = new Line(new Point3d(tblLeftX, newRowBotY, 0), new Point3d(tblRightX, newRowBotY, 0))
                {
                    Color = redColor,
                    Layer = layer
                };
                msp.AppendEntity(hLineNew);
                tr.AddNewlyCreatedDBObject(hLineNew, true);
                modifiedIds.Add(hLineNew.ObjectId);

                foreach (double colX in distinctColXs)
                {
                    bool hasVertAtCol = tableVLines.Any(vl =>
                        Math.Abs(vl.StartPoint.X - colX) < 6.0 &&
                        Math.Min(vl.StartPoint.Y, vl.EndPoint.Y) <= newRowBotY + 3.0);
                    if (!hasVertAtCol)
                    {
                        var vSep = new Line(new Point3d(colX, newRowTopY, 0), new Point3d(colX, newRowBotY, 0))
                        {
                            Color = redColor,
                            Layer = layer
                        };
                        msp.AppendEntity(vSep);
                        tr.AddNewlyCreatedDBObject(vSep, true);
                        modifiedIds.Add(vSep.ObjectId);
                    }
                }
            }

            // Gán vị trí từng cột từ distinctColXs với ranh giới chuẩn (bảo đảm không bao giờ gộp trùng cột "Lần" và "Nội dung chỉnh sửa")
            (double revMinX, double revMaxX) = FindColumnBounds(revHdr.Ent != null ? GetTextColAnchorX(revHdr) : tblLeftX + 4.0, distinctColXs, tblLeftX, descHeader.Ext.MinPoint.X);
            (double descMinX, double descMaxX) = FindColumnBounds(GetTextColAnchorX(descHeader), distinctColXs, revMaxX, authHdr.Ent != null ? authHdr.Ext.MinPoint.X - 4.0 : tblRightX);
            if (revHdr.Ent != null && descMinX < revMaxX - 0.5)
            {
                if (distinctColXs.Count >= 3 && revMaxX < tblRightX - 10.0)
                {
                    int rIdxCol = distinctColXs.IndexOf(revMaxX);
                    descMinX = revMaxX;
                    if (rIdxCol >= 0 && rIdxCol + 1 < distinctColXs.Count)
                        descMaxX = distinctColXs[rIdxCol + 1];
                }
                else
                {
                    double splitX = Math.Max(revMinX + Math.Max(descHeader.Height * 2.4, 8.0), descHeader.Ext.MinPoint.X - 1.5);
                    if (splitX < descMaxX - 12.0)
                    {
                        revMaxX = splitX;
                        descMinX = splitX;
                    }
                }
            }
            (double authMinX, double authMaxX) = authHdr.Ent != null
                ? FindColumnBounds(GetTextColAnchorX(authHdr), distinctColXs, descMaxX, dateHdr.Ent != null ? dateHdr.Ext.MinPoint.X - 2.0 : tblRightX)
                : (descMaxX, tblRightX);
            if (authMinX < descMaxX - 0.5) authMinX = descMaxX;
            (double dateMinX, double dateMaxX) = dateHdr.Ent != null
                ? FindColumnBounds(GetTextColAnchorX(dateHdr), distinctColXs, authMaxX, tblRightX)
                : (authMaxX, tblRightX);
            if (dateMinX < authMaxX - 0.5) dateMinX = authMaxX;

            if (authHdr.Ent != null && dateHdr.Ent != null && authMaxX > dateMinX)
            {
                double midAD = (authHdr.Ext.MaxPoint.X + dateHdr.Ext.MinPoint.X) * 0.5;
                authMaxX = midAD;
                dateMinX = midAD;
            }

            // Căn thẳng cột dữ liệu khớp với hàng dữ liệu có sẵn (không lấy lấn sang cột trước)
            var revDataSample = dataTexts
                .Where(t => GetTextColAnchorX(t) >= revMinX + 0.2 && GetTextColAnchorX(t) <= revMaxX - 0.2)
                .OrderByDescending(t => t.Ext.MinPoint.Y)
                .FirstOrDefault();
            var descDataSample = dataTexts
                .Where(t => GetTextColAnchorX(t) >= descMinX + 0.5 && GetTextColAnchorX(t) <= descMaxX - 0.5 && !Regex.IsMatch(t.Raw.Trim(), @"^0?\d{1,2}$"))
                .OrderByDescending(t => t.Ext.MinPoint.Y)
                .FirstOrDefault();
            var authDataSample = authHdr.Ent != null
                ? dataTexts.Where(t => GetTextColAnchorX(t) >= authMinX + 0.5 && GetTextColAnchorX(t) <= authMaxX - 0.5).OrderByDescending(t => t.Ext.MinPoint.Y).FirstOrDefault()
                : default;
            var dateDataSample = dateHdr.Ent != null
                ? dataTexts.Where(t => GetTextColAnchorX(t) >= dateMinX + 0.5 && GetTextColAnchorX(t) <= tblRightX + 1.5).OrderByDescending(t => t.Ext.MinPoint.Y).FirstOrDefault()
                : default;

            double descPadX = Math.Max(3.0, cellTextH * 0.28);
            double descStartX = descDataSample.Ent != null ? Math.Max(descMinX + 1.0, descDataSample.Ext.MinPoint.X) : (descMinX + descPadX);
            double descColW = Math.Max(20.0, descMaxX - descStartX - descPadX);
            double revColW = Math.Max(8.0, revMaxX - revMinX - 2.0);
            double authColW = Math.Max(12.0, authMaxX - authMinX - 2.0);
            double effectiveRightEdge = Math.Min(tblRightX - 0.5, sheetExt.MaxPoint.X - Math.Max(1.5, descPadX));
            double dateColW = Math.Max(10.0, effectiveRightEdge - dateMinX - 1.5);

            if (useTemplateSlot && templateRevSlot.Ent != null)
            {
                if (!templateRevSlot.Ent.IsWriteEnabled) templateRevSlot.Ent.UpgradeOpen();
                templateRevSlot.Ent.Color = redColor;
                modifiedIds.Add(templateRevSlot.Ent.ObjectId);
            }
            else
            {
                AddTableCellMText(msp, tr, nextRevStr, (revMinX + revMaxX) * 0.5 + dxShift, rowMidY, revColW, rowH * 0.85, cellTextH, true, unicodeStyleId, layer, redColor, modifiedIds);
            }
            AddTableCellMText(msp, tr, revNote, descStartX + dxShift, rowMidY, descColW, rowH * 0.86, cellTextH, false, unicodeStyleId, layer, redColor, modifiedIds);
            if (authHdr.Ent != null)
            {
                bool authCentered = authDataSample.Ent == null;
                double authX = authCentered ? (authMinX + authMaxX) * 0.5 : Math.Max(authMinX + 1.0, authDataSample.Ext.MinPoint.X);
                double aW = authCentered ? authColW : Math.Max(16.0, authMaxX - authX - 2.0);
                AddTableCellMText(msp, tr, author, authX + dxShift, rowMidY, aW, rowH * 0.85, cellTextH, authCentered, unicodeStyleId, layer, redColor, modifiedIds);
            }
            if (dateHdr.Ent != null)
            {
                bool dateCentered = dateDataSample.Ent == null;
                double dateX = dateCentered ? (dateMinX + effectiveRightEdge) * 0.5 : Math.Max(dateMinX + 1.0, dateDataSample.Ext.MinPoint.X);
                double dW = dateCentered ? dateColW : Math.Max(18.0, effectiveRightEdge - dateX - 1.5);
                AddTableCellMText(msp, tr, dateStr, dateX + dxShift, rowMidY, dW, rowH * 0.85, cellTextH, dateCentered, unicodeStyleId, layer, redColor, modifiedIds);
            }

            // Khóa toàn bộ vùng bảng lịch sử sửa đổi vừa cập nhật để bong bóng (03) không bao giờ đè vào bảng
            var revTableBox = new Extents3d(
                new Point3d(tblLeftX + Math.Min(0.0, dxShift) - scaleH * 0.5, newRowBotY - scaleH * 0.5, 0),
                new Point3d(tblRightX + scaleH * 0.5, Math.Max(hdrY + rowH, distinctRowYs.Count > 0 ? distinctRowYs[0] : hdrY + rowH) + scaleH * 0.5, 0));
            allObsBoxes.Add(revTableBox);
            forbiddenZones.Add(revTableBox);

            return nextRevStr;
        }

        /// <summary>Số đối tượng bản vẽ (chữ, kích thước, nét hình) lấn vào vùng chữ nhật — co vào một chút để nét kẻ bảng nằm
        /// đúng trên mép vùng không bị tính. 0 = trống, kẻ/ghi vào không đè lên gì.</summary>
        private static int CountAreaHits(
            double x0, double y0, double x1, double y1, double rowH,
            List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)> allTexts,
            List<Extents3d> allObsBoxes,
            List<(Curve Ent, Extents3d Ext)>? allCurves,
            Extents3d sheetExt)
        {
            double m = Math.Max(0.5, rowH * 0.15);
            double ax = Math.Min(x0, x1) + m, bx = Math.Max(x0, x1) - m;
            double ay = Math.Min(y0, y1) + m, by = Math.Max(y0, y1) - m;
            if (bx <= ax || by <= ay) return 0;
            bool Overlaps(Extents3d e) =>
                !(e.MaxPoint.X < ax || e.MinPoint.X > bx || e.MaxPoint.Y < ay || e.MinPoint.Y > by);

            int hits = 0;
            foreach (var t in allTexts)
            {
                if (Overlaps(t.Ext)) hits++;
            }
            foreach (var ob in allObsBoxes)
            {
                if (Overlaps(ob)) hits++;
            }
            if (allCurves == null) return hits;
            foreach (var (cv, ext) in allCurves)
            {
                if (cv == null || cv.IsErased || !Overlaps(ext)) continue;
                try
                {
                    if (cv is Line ln)
                    {
                        if (SegmentHitsBox(ln.StartPoint, ln.EndPoint, ax, ay, bx, by)) hits++;
                        continue;
                    }
                    double len = cv.GetDistanceAtParameter(cv.EndParam);
                    double step = Math.Max(0.05, Math.Min(bx - ax, by - ay) / 4.0);
                    int n = (int)Math.Min(4000, Math.Ceiling(len / step));
                    Point3d prev = cv.StartPoint;
                    for (int i = 1; i <= n; i++)
                    {
                        Point3d p = cv.GetPointAtDist(Math.Min(len, len * i / n));
                        if (SegmentHitsBox(prev, p, ax, ay, bx, by)) { hits++; break; }
                        prev = p;
                    }
                }
                catch { }
            }
            return hits;
        }

        private static bool SegmentHitsBox(Point3d p, Point3d q, double ax, double ay, double bx, double by)
        {
            // Liang–Barsky: đoạn thẳng có đi qua hình chữ nhật [ax,bx]x[ay,by] không
            double t0 = 0.0, t1 = 1.0, dx = q.X - p.X, dy = q.Y - p.Y;
            double[] pp = { -dx, dx, -dy, dy };
            double[] qq = { p.X - ax, bx - p.X, p.Y - ay, by - p.Y };
            for (int i = 0; i < 4; i++)
            {
                if (Math.Abs(pp[i]) < 1e-12)
                {
                    if (qq[i] < 0) return false;
                    continue;
                }
                double r = qq[i] / pp[i];
                if (pp[i] < 0) { if (r > t1) return false; if (r > t0) t0 = r; }
                else { if (r < t0) return false; if (r < t1) t1 = r; }
            }
            return true;
        }

        private static void AddTableCellMText(
            BlockTableRecord msp,
            Transaction tr,
            string content,
            double x,
            double y,
            double maxColWidth,
            double maxRowHeight,
            double height,
            bool centered,
            ObjectId unicodeStyleId,
            string layer,
            Color color,
            HashSet<ObjectId> modifiedIds)
        {
            if (string.IsNullOrWhiteSpace(content)) return;
            string clean = content.Trim();

            // Tự động co chiều cao chữ hợp lý hoặc cho phép xuống 2 dòng sạch sẽ trong ô (không cắt chữ cụt lủn hoặc tràn ra ngoài cột)
            double fitH = height;
            double singleLineW = clean.Length * fitH * 0.72;
            if (singleLineW > maxColWidth && maxColWidth > 8.0)
            {
                if (centered || clean.Length <= 22)
                {
                    fitH = SafeClamp((maxColWidth / Math.Max(1.0, clean.Length * 0.75)) * 0.90, Math.Max(1.4, height * 0.38), height);
                }
                else
                {
                    // Ô mô tả dài: co vừa gọn 1-2 dòng trong maxColWidth với hệ số chữ Arial 0.72 để tuyệt đối không tràn cột
                    double twoLineFitH = SafeClamp((maxColWidth * 1.85 / Math.Max(1.0, clean.Length * 0.72)), Math.Max(1.4, height * 0.42), Math.Min(height * 0.78, maxRowHeight * 0.40));
                    fitH = twoLineFitH;
                }
            }

            // Cắt thông minh nếu nội dung cực dài vẫn vượt quá 2 dòng ở cỡ chữ fitH
            int maxCharsTwoLines = Math.Max(18, (int)Math.Floor((maxColWidth * (centered ? 0.96 : 1.85)) / Math.Max(0.8, fitH * 0.72)));
            if (clean.Length > maxCharsTwoLines && maxCharsTwoLines > 10)
            {
                int cut = maxCharsTwoLines - 2;
                int lastComma = clean.LastIndexOf(',', cut);
                int lastSpace = clean.LastIndexOf(' ', cut);
                int splitAt = lastComma >= cut * 0.55 ? lastComma : (lastSpace >= cut * 0.55 ? lastSpace : cut);
                clean = clean.Substring(0, Math.Max(8, splitAt)).TrimEnd(',', ' ') + "..";
            }

            var mt = new MText
            {
                Contents = clean,
                TextHeight = fitH,
                Width = Math.Max(5.0, maxColWidth),
                TextStyleId = unicodeStyleId,
                Layer = layer,
                Color = color,
                Attachment = centered ? AttachmentPoint.MiddleCenter : AttachmentPoint.MiddleLeft,
                Location = new Point3d(x, y, 0)
            };
            msp.AppendEntity(mt);
            tr.AddNewlyCreatedDBObject(mt, true);
            modifiedIds.Add(mt.ObjectId);
        }

        private static (double MinX, double MaxX) FindColumnBounds(double targetX, List<double> colXs, double fallbackMin, double fallbackMax)
        {
            for (int i = 0; i < colXs.Count - 1; i++)
            {
                double tol = Math.Min(1.5, Math.Max(0.2, (colXs[i + 1] - colXs[i]) * 0.15));
                if (targetX >= colXs[i] - tol && targetX <= colXs[i + 1] + tol)
                    return (colXs[i], colXs[i + 1]);
            }
            return (fallbackMin, fallbackMax);
        }

        private static Point3d FindOpenBubbleSpot(
            Point3d dimPos,
            Extents3d dimExt,
            double rx,
            double ry,
            List<Extents3d> obsBoxes,
            List<(Curve Ent, Extents3d Ext)> sheetCurves,
            List<Extents3d> forbiddenZones,
            Extents3d sheetExt)
        {
            // Đặt bong bóng gần chữ số kích thước sửa đổi nhưng bước đủ thoáng và né chính xác đường nét hình học
            double stepX = Math.Max(rx * 2.35, (dimExt.MaxPoint.X - dimExt.MinPoint.X) * 0.5 + rx * 1.4);
            double stepY = Math.Max(ry * 2.8, (dimExt.MaxPoint.Y - dimExt.MinPoint.Y) * 0.5 + ry * 1.5);
            double sw = Math.Max(100.0, sheetExt.MaxPoint.X - sheetExt.MinPoint.X);
            double sh = Math.Max(100.0, sheetExt.MaxPoint.Y - sheetExt.MinPoint.Y);
            double safeMinX = sheetExt.MinPoint.X + sw * 0.04;
            double safeMaxX = sheetExt.MaxPoint.X - sw * 0.04;
            double safeMinY = sheetExt.MinPoint.Y + sh * 0.175;
            double safeMaxY = sheetExt.MaxPoint.Y - sh * 0.04;

            var dirs = new[]
            {
                new Vector3d(stepX, stepY, 0),
                new Vector3d(-stepX, stepY, 0),
                new Vector3d(stepX, -stepY, 0),
                new Vector3d(-stepX, -stepY, 0),
                new Vector3d(stepX * 1.25, 0, 0),
                new Vector3d(-stepX * 1.25, 0, 0),
                new Vector3d(0, stepY * 1.25, 0),
                new Vector3d(0, -stepY * 1.25, 0),
                new Vector3d(stepX * 0.65, stepY * 1.35, 0),
                new Vector3d(-stepX * 0.65, stepY * 1.35, 0),
                new Vector3d(stepX * 0.65, -stepY * 1.35, 0),
                new Vector3d(-stepX * 0.65, -stepY * 1.35, 0),
            };
            var scales = new[] { 1.0, 1.30, 1.65, 2.05, 2.55, 3.1 };
            double textPad = Math.Max(3.5, rx * 0.22);
            double curvePad = Math.Max(2.8, ry * 0.25);

            Point3d? best = null;
            int bestScore = int.MaxValue;
            foreach (double sc in scales)
            {
                foreach (var off in dirs)
                {
                    Point3d cand = dimPos + (off * sc);
                    if (cand.X - rx < safeMinX || cand.X + rx > safeMaxX ||
                        cand.Y - ry < safeMinY || cand.Y + ry > safeMaxY)
                        continue;
                    if (BoxOverlapsAnyZone(cand, rx, ry, forbiddenZones, rx * 0.45))
                        continue;
                    // Never sit directly on top of the dimension text itself
                    if (!(cand.X + rx + textPad < dimExt.MinPoint.X || cand.X - rx - textPad > dimExt.MaxPoint.X ||
                          cand.Y + ry + textPad < dimExt.MinPoint.Y || cand.Y - ry - textPad > dimExt.MaxPoint.Y))
                        continue;

                    int score = 0;
                    foreach (var ob in obsBoxes)
                    {
                        if (!(cand.X + rx + textPad < ob.MinPoint.X || cand.X - rx - textPad > ob.MaxPoint.X ||
                              cand.Y + ry + textPad < ob.MinPoint.Y || cand.Y - ry - textPad > ob.MaxPoint.Y))
                        {
                            score += 100;
                        }
                    }
                    double exRx = rx + curvePad;
                    double exRy = ry + curvePad;
                    foreach (var cv in sheetCurves)
                    {
                        if (cand.X + exRx < cv.Ext.MinPoint.X || cand.X - exRx > cv.Ext.MaxPoint.X ||
                            cand.Y + exRy < cv.Ext.MinPoint.Y || cand.Y - exRy > cv.Ext.MaxPoint.Y)
                            continue;
                        try
                        {
                            Point3d cp = cv.Ent.GetClosestPointTo(cand, false);
                            double nx = (cp.X - cand.X) / exRx;
                            double ny = (cp.Y - cand.Y) / exRy;
                            if ((nx * nx + ny * ny) <= 1.0)
                            {
                                score += 35;
                            }
                        }
                        catch { }
                    }

                    if (score < bestScore)
                    {
                        bestScore = score;
                        best = cand;
                        if (score == 0) return cand;
                    }
                }
            }
            if (best.HasValue) return best.Value;

            double safeX = SafeClamp(dimPos.X + stepX, safeMinX + rx, safeMaxX - rx);
            double safeY = SafeClamp(dimPos.Y + stepY, safeMinY + ry, safeMaxY - ry);
            return new Point3d(safeX, safeY, 0);
        }

        private static void DrawScaleAwareBubble(
            BlockTableRecord msp,
            Transaction tr,
            Point3d center,
            double rx,
            double ry,
            double textHeight,
            string revNum,
            Color redColor,
            ObjectId unicodeStyleId,
            HashSet<ObjectId> modifiedIds)
        {
            var oval = new Ellipse(center, Vector3d.ZAxis, new Vector3d(rx, 0, 0), SafeClamp(ry / Math.Max(rx, 1e-4), 0.45, 1.0), 0.0, 2.0 * Math.PI)
            {
                Color = redColor
            };
            msp.AppendEntity(oval);
            tr.AddNewlyCreatedDBObject(oval, true);
            modifiedIds.Add(oval.ObjectId);

            // Use MiddleCenter MText so the revision number centers identically to original CAD bubbles (never riding high)
            var label = new MText
            {
                Contents = revNum,
                TextHeight = Math.Max(1.8, textHeight),
                Width = rx * 1.85,
                TextStyleId = unicodeStyleId,
                Color = redColor,
                Attachment = AttachmentPoint.MiddleCenter,
                Location = center
            };
            msp.AppendEntity(label);
            tr.AddNewlyCreatedDBObject(label, true);
            modifiedIds.Add(label.ObjectId);
        }

        private static string InferNextRevisionNumberFromTexts(
            List<(Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer)> allTexts,
            Extents3d sheetExt)
        {
            int maxRev = 0;
            foreach (var t in allTexts)
            {
                if (!IsInside(MidPt(t.Ext), sheetExt, 10.0)) continue;
                string s = t.Raw.Trim();
                if (Regex.IsMatch(s, @"^0[1-9]$"))
                {
                    if (int.TryParse(s, out int n)) maxRev = Math.Max(maxRev, n);
                }
            }
            return (maxRev + 1).ToString("D2");
        }

        private static string BuildConciseRevisionNote(EditBatchRequest request, EditBatchResult result)
        {
            if (!string.IsNullOrWhiteSpace(request.RevisionNote))
                return request.RevisionNote.Trim();

            var dimParts = new List<string>();
            var geomParts = new List<string>();
            foreach (var cs in result.ChangeSummary)
            {
                if (cs.ChangeType.Contains("Radial") || cs.ChangeType.Contains("Stretch") || cs.ChangeType.Contains("Thickness") || cs.ChangeType.Contains("Arc"))
                {
                    string bf = cs.BeforeValue.Split('(')[0].Replace("mm", "").Replace("R=", "").Trim();
                    string af = cs.AfterValue.Split('(')[0].Replace("mm", "").Replace("R=", "").Trim();
                    if (double.TryParse(bf, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out double bVal))
                        bf = Math.Round(bVal, 2).ToString("0.##", System.Globalization.CultureInfo.InvariantCulture);
                    if (double.TryParse(af, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out double aVal))
                        af = Math.Round(aVal, 2).ToString("0.##", System.Globalization.CultureInfo.InvariantCulture);
                    if (!string.IsNullOrEmpty(bf) && !string.IsNullOrEmpty(af) && bf != af)
                    {
                        string token = $"{bf}->{af}";
                        if (cs.EntityType.Contains("Dimension", StringComparison.OrdinalIgnoreCase))
                        {
                            if (!dimParts.Contains(token)) dimParts.Add(token);
                        }
                        else
                        {
                            if (!geomParts.Contains(token)) geomParts.Add(token);
                        }
                    }
                }
            }
            var chosen = dimParts.Count > 0 ? dimParts : geomParts;
            if (chosen.Count > 0)
                return "Thay đổi KT: " + string.Join(", ", chosen.Take(4)) + "mm";
            return "Cập nhật kích thước theo yêu cầu";
        }

        private static bool IsFrameAlreadyBoxed(List<Extents3d> boxes, Extents3d ext)
            => boxes.Any(b => IsDuplicateBox(new List<Extents3d> { b }, ext));

        private static bool IsDuplicateBox(List<Extents3d> boxes, Extents3d ext)
            => boxes.Any(b => Math.Abs(b.MinPoint.X - ext.MinPoint.X) < 30.0 && Math.Abs(b.MaxPoint.X - ext.MaxPoint.X) < 30.0 &&
                              Math.Abs(b.MinPoint.Y - ext.MinPoint.Y) < 30.0 && Math.Abs(b.MaxPoint.Y - ext.MaxPoint.Y) < 30.0);

        private static double GetTextColAnchorX((Entity Ent, string Raw, Extents3d Ext, double Height, ObjectId StyleId, string Layer) t)
        {
            if (t.Ent is MText mt)
            {
                switch (mt.Attachment)
                {
                    case AttachmentPoint.TopLeft:
                    case AttachmentPoint.MiddleLeft:
                    case AttachmentPoint.BottomLeft:
                        return mt.Location.X + Math.Min(8.0, Math.Max(0.5, t.Ext.MaxPoint.X - t.Ext.MinPoint.X) * 0.12);
                    case AttachmentPoint.TopRight:
                    case AttachmentPoint.MiddleRight:
                    case AttachmentPoint.BottomRight:
                        return t.Ext.MaxPoint.X - Math.Min(8.0, Math.Max(0.5, t.Ext.MaxPoint.X - t.Ext.MinPoint.X) * 0.12);
                }
            }
            return (t.Ext.MinPoint.X + t.Ext.MaxPoint.X) * 0.5;
        }

        private static Point3d MidPt(Extents3d ext)
            => new Point3d((ext.MinPoint.X + ext.MaxPoint.X) * 0.5, (ext.MinPoint.Y + ext.MaxPoint.Y) * 0.5, 0);

        private static bool IsInside(Point3d pt, Extents3d ext, double margin)
            => pt.X >= ext.MinPoint.X - margin && pt.X <= ext.MaxPoint.X + margin &&
               pt.Y >= ext.MinPoint.Y - margin && pt.Y <= ext.MaxPoint.Y + margin;

        private static string CleanText(string raw)
            => Regex.Replace(raw ?? string.Empty, @"{\\[^;]+;|\\[A-Za-z0-9]+;|{|}", "").Trim();
    }
}
