using System;
using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    internal static class AnnotationCollisionAvoidance
    {
        private sealed class AnnotItem
        {
            public ObjectId Id { get; init; }
            public Entity Ent { get; init; } = null!;
            public bool IsDimension { get; init; }
            public bool IsImmovable { get; set; }
            /// <summary>Chữ rời đặt trùng khít lên chữ của một kích thước (bản sao người vẽ tạo): hai chữ là một, không phải va chạm.</summary>
            public ObjectId TwinId { get; set; } = ObjectId.Null;
            public bool IsTouchedOrNear { get; set; }
            public double Span { get; init; }
            public Vector3d Axis { get; init; } = Vector3d.XAxis;
            public Vector3d Normal { get; init; } = Vector3d.YAxis;
            public Point3d AnchorMid { get; init; }
            public Extents3d Box { get; set; }
            public Point3d CurPos { get; set; }
            public Extents3d? HostFrame { get; init; }
        }

        private readonly struct GeomSeg
        {
            public readonly double X1, Y1, X2, Y2;
            public readonly ObjectId OwnerId;
            public readonly bool IsFromDimension;
            public GeomSeg(double x1, double y1, double x2, double y2, ObjectId ownerId, bool isFromDimension = false)
            {
                X1 = x1; Y1 = y1; X2 = x2; Y2 = y2; OwnerId = ownerId; IsFromDimension = isFromDimension;
            }
        }

        public static void Resolve(
            Database db,
            BlockTableRecord msp,
            Transaction tr,
            HashSet<ObjectId> modifiedIds,
            HashSet<ObjectId>? lockedTextIds = null,
            HashSet<ObjectId>? rigidUnchangedDimIds = null)
        {
            if (modifiedIds == null || modifiedIds.Count == 0) return;

            // 1. Gom vùng hoạt động quanh các đối tượng đã sửa (tỷ lệ động theo kích thước đối tượng)
            var activeZones = new List<Extents3d>();
            foreach (var id in modifiedIds)
            {
                if (id.IsErased) continue;
                if (tr.GetObject(id, OpenMode.ForRead) is Entity ent && !ent.IsErased && ent.Bounds != null)
                {
                    var ext = ent.GeometricExtents;
                    double w = ext.MaxPoint.X - ext.MinPoint.X;
                    double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (ent is BlockReference && (w > 1800.0 || h > 1300.0)) continue;
                    double zPad = Math.Clamp(Math.Max(w, h) * 0.2, 65.0, 260.0);
                    activeZones.Add(new Extents3d(
                        new Point3d(ext.MinPoint.X - zPad, ext.MinPoint.Y - zPad, 0),
                        new Point3d(ext.MaxPoint.X + zPad, ext.MaxPoint.Y + zPad, 0)));
                }
            }
            if (activeZones.Count == 0) return;

            bool InActiveZone(Extents3d ext)
            {
                foreach (var z in activeZones)
                {
                    if (!(ext.MaxPoint.X < z.MinPoint.X || ext.MinPoint.X > z.MaxPoint.X ||
                          ext.MaxPoint.Y < z.MinPoint.Y || ext.MinPoint.Y > z.MaxPoint.Y))
                        return true;
                }
                return false;
            }

            // 2. Phát hiện các vòng tròn / oval Balloon + khung bản vẽ + thu thập đường nét hình học làm vật cản
            var balloonCircles = new List<(Point3d Center, double Radius)>();
            var balloonEllipses = new List<Extents3d>();
            var sheetFrames = new List<(ObjectId Id, Extents3d Frame)>();
            var geomSegs = new List<GeomSeg>();
            var allCandidates = new List<Entity>();

            // Quét toàn bộ khung bản vẽ (kể cả khung lớn chứa nhiều hình chiếu) để chặn mọi dịch chuyển vượt ra ngoài khung
            foreach (ObjectId objId in msp)
            {
                if (tr.GetObject(objId, OpenMode.ForRead) is not Entity fEnt || fEnt.IsErased || fEnt.Bounds == null)
                    continue;
                if (fEnt is not Polyline && fEnt is not BlockReference) continue;
                var fExt = fEnt.GeometricExtents;
                double fw = fExt.MaxPoint.X - fExt.MinPoint.X;
                double fh = fExt.MaxPoint.Y - fExt.MinPoint.Y;
                if (fw >= 240.0 && fh >= 170.0 && fw <= 2000.0 && fh <= 1500.0)
                {
                    if (fEnt is Polyline fPl)
                    {
                        if (!fPl.Closed && fPl.NumberOfVertices >= 2)
                        {
                            var p0 = fPl.GetPoint2dAt(0);
                            var pLast = fPl.GetPoint2dAt(fPl.NumberOfVertices - 1);
                            if (p0.GetDistanceTo(pLast) > 2.5) continue;
                        }
                        if (fPl.NumberOfVertices < 4) continue;
                    }
                    sheetFrames.Add((objId, fExt));
                }
            }

            Extents3d? FindContainingFrame(Extents3d box)
            {
                Point3d mid = Mid(box);
                Extents3d? best = null;
                double bestArea = double.MaxValue;
                foreach (var (_, f) in sheetFrames)
                {
                    if (mid.X >= f.MinPoint.X - 2.0 && mid.X <= f.MaxPoint.X + 2.0 &&
                        mid.Y >= f.MinPoint.Y - 2.0 && mid.Y <= f.MaxPoint.Y + 2.0)
                    {
                        double area = (f.MaxPoint.X - f.MinPoint.X) * (f.MaxPoint.Y - f.MinPoint.Y);
                        if (area < bestArea)
                        {
                            bestArea = area;
                            best = f;
                        }
                    }
                }
                return best;
            }

            foreach (ObjectId objId in msp)
            {
                if (tr.GetObject(objId, OpenMode.ForRead) is not Entity ent || ent.IsErased || ent.Bounds == null)
                    continue;
                var ext = ent is MText mtZone ? GetTightMTextBox(mtZone) : ent.GeometricExtents;
                if (!InActiveZone(ext)) continue;

                double ew = ext.MaxPoint.X - ext.MinPoint.X;
                double eh = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (ent is BlockReference && ew > 1800.0 && eh > 1200.0) continue; // Bỏ qua block khung tên lớn
                if (ent is Polyline plF && plF.Closed && ew > 1800.0 && eh > 1200.0) continue;

                allCandidates.Add(ent);

                if (ent is Circle c)
                {
                    if (c.Radius >= 3.0 && c.Radius <= 32.0)
                        balloonCircles.Add((c.Center, c.Radius));
                    // Xấp xỉ hộp biên đường tròn thành 4 cạnh để tránh chữ đè lên vòng tròn chi tiết
                    double x0 = c.Center.X - c.Radius, x1 = c.Center.X + c.Radius;
                    double y0 = c.Center.Y - c.Radius, y1 = c.Center.Y + c.Radius;
                    geomSegs.Add(new GeomSeg(x0, y0, x1, y0, objId));
                    geomSegs.Add(new GeomSeg(x1, y0, x1, y1, objId));
                    geomSegs.Add(new GeomSeg(x1, y1, x0, y1, objId));
                    geomSegs.Add(new GeomSeg(x0, y1, x0, y0, objId));
                }
                else if (ent is Ellipse el && el.MajorRadius >= 3.0 && el.MajorRadius <= 55.0 && el.MinorRadius >= 2.0)
                {
                    balloonEllipses.Add(ext);
                }
                else if (ent is Line ln)
                {
                    geomSegs.Add(new GeomSeg(ln.StartPoint.X, ln.StartPoint.Y, ln.EndPoint.X, ln.EndPoint.Y, objId));
                }
                else if (ent is Polyline pl)
                {
                    for (int vi = 0; vi < pl.NumberOfVertices - 1; vi++)
                    {
                        var a = pl.GetPoint2dAt(vi);
                        var b = pl.GetPoint2dAt(vi + 1);
                        geomSegs.Add(new GeomSeg(a.X, a.Y, b.X, b.Y, objId));
                    }
                    if (pl.Closed && pl.NumberOfVertices >= 2)
                    {
                        var a = pl.GetPoint2dAt(pl.NumberOfVertices - 1);
                        var b = pl.GetPoint2dAt(0);
                        geomSegs.Add(new GeomSeg(a.X, a.Y, b.X, b.Y, objId));
                    }
                }
                else if (ent is BlockReference br && !br.BlockTableRecord.IsNull)
                {
                    try
                    {
                        if (tr.GetObject(br.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btrDef &&
                            !btrDef.IsLayout)
                        {
                            var xf = br.BlockTransform;
                            foreach (ObjectId subId in btrDef)
                            {
                                var subEnt = tr.GetObject(subId, OpenMode.ForRead);
                                if (subEnt is Line subLn && !subLn.IsErased)
                                {
                                    Point3d sp = subLn.StartPoint.TransformBy(xf);
                                    Point3d ep = subLn.EndPoint.TransformBy(xf);
                                    geomSegs.Add(new GeomSeg(sp.X, sp.Y, ep.X, ep.Y, objId));
                                }
                                else if (subEnt is Polyline subPl && !subPl.IsErased)
                                {
                                    for (int vi = 0; vi < subPl.NumberOfVertices - 1; vi++)
                                    {
                                        var p1 = subPl.GetPoint3dAt(vi).TransformBy(xf);
                                        var p2 = subPl.GetPoint3dAt(vi + 1).TransformBy(xf);
                                        geomSegs.Add(new GeomSeg(p1.X, p1.Y, p2.X, p2.Y, objId));
                                    }
                                    if (subPl.Closed && subPl.NumberOfVertices >= 2)
                                    {
                                        var p1 = subPl.GetPoint3dAt(subPl.NumberOfVertices - 1).TransformBy(xf);
                                        var p2 = subPl.GetPoint3dAt(0).TransformBy(xf);
                                        geomSegs.Add(new GeomSeg(p1.X, p1.Y, p2.X, p2.Y, objId));
                                    }
                                }
                                else if (subEnt is Circle subCir && !subCir.IsErased && subCir.Bounds != null)
                                {
                                    Point3d sc = subCir.Center.TransformBy(xf);
                                    double sr = subCir.Radius * Math.Max(Math.Abs(br.ScaleFactors.X), Math.Abs(br.ScaleFactors.Y));
                                    geomSegs.Add(new GeomSeg(sc.X - sr, sc.Y - sr, sc.X + sr, sc.Y - sr, objId));
                                    geomSegs.Add(new GeomSeg(sc.X + sr, sc.Y - sr, sc.X + sr, sc.Y + sr, objId));
                                    geomSegs.Add(new GeomSeg(sc.X + sr, sc.Y + sr, sc.X - sr, sc.Y + sr, objId));
                                    geomSegs.Add(new GeomSeg(sc.X - sr, sc.Y + sr, sc.X - sr, sc.Y - sr, objId));
                                }
                                else if (subEnt is Arc subArc && !subArc.IsErased)
                                {
                                    Point3d sp = subArc.StartPoint.TransformBy(xf);
                                    Point3d ep = subArc.EndPoint.TransformBy(xf);
                                    Point3d mp = subArc.GetPointAtParameter((subArc.StartParam + subArc.EndParam) * 0.5).TransformBy(xf);
                                    geomSegs.Add(new GeomSeg(sp.X, sp.Y, mp.X, mp.Y, objId));
                                    geomSegs.Add(new GeomSeg(mp.X, mp.Y, ep.X, ep.Y, objId));
                                }
                            }
                        }
                    }
                    catch { }
                }
                else if (ent is Dimension dGeom && !dGeom.DimBlockId.IsNull)
                {
                    // Đưa các đường kích thước / đường gióng bên trong *D... làm vật cản (loại trừ chính nó qua OwnerId)
                    try
                    {
                        if (tr.GetObject(dGeom.DimBlockId, OpenMode.ForRead) is BlockTableRecord dBlk)
                        {
                            foreach (ObjectId subId in dBlk)
                            {
                                if (tr.GetObject(subId, OpenMode.ForRead) is Line dLn && !dLn.IsErased)
                                {
                                    geomSegs.Add(new GeomSeg(dLn.StartPoint.X, dLn.StartPoint.Y, dLn.EndPoint.X, dLn.EndPoint.Y, objId, isFromDimension: true));
                                }
                            }
                        }
                    }
                    catch { }
                }
            }

            // 3. Lập danh sách AnnotItem với BBox chữ chính xác từ Block *D... của AutoCAD 2027
            var items = new List<AnnotItem>();
            foreach (var ent in allCandidates)
            {
                if (ent is Dimension dim)
                {
                    var box = GetExactDimTextBox(tr, dim);
                    if (box == null) continue;

                    TryGetDimAxes(dim, out Vector3d axis, out Vector3d normal, out Point3d mid, out double span);
                    bool nearModified = modifiedIds.Contains(ent.ObjectId) || IsWithinModifiedMargin(modifiedIds, tr, box.Value, 32.0);
                    items.Add(new AnnotItem
                    {
                        Id = ent.ObjectId,
                        Ent = ent,
                        IsDimension = true,
                        IsImmovable = false,
                        IsTouchedOrNear = nearModified,
                        Span = span,
                        Axis = axis,
                        Normal = normal,
                        AnchorMid = mid,
                        Box = box.Value,
                        CurPos = dim.TextPosition,
                        HostFrame = FindContainingFrame(box.Value)
                    });
                }
                else if (ent is DBText dbt && !string.IsNullOrWhiteSpace(dbt.TextString))
                {
                    var ext = dbt.GeometricExtents;
                    Point3d cen = Mid(ext);
                    bool isBalloon = IsInsideBalloon(cen, dbt.TextString, balloonCircles, balloonEllipses);
                    bool isLocked = lockedTextIds != null && lockedTextIds.Contains(ent.ObjectId);
                    bool looksTableText = isLocked || (ext.MaxPoint.X - ext.MinPoint.X) > 110.0 || IsProtectedTitleOrFormText(dbt.TextString);
                    bool nearModified = modifiedIds.Contains(ent.ObjectId) || IsWithinModifiedMargin(modifiedIds, tr, ext, 25.0);
                    items.Add(new AnnotItem
                    {
                        Id = ent.ObjectId,
                        Ent = ent,
                        IsDimension = false,
                        IsImmovable = isBalloon || looksTableText,
                        IsTouchedOrNear = nearModified,
                        Span = 0,
                        Box = ext,
                        CurPos = dbt.Position,
                        HostFrame = FindContainingFrame(ext)
                    });
                }
                else if (ent is MText mt && !string.IsNullOrWhiteSpace(mt.Text))
                {
                    var ext = GetTightMTextBox(mt);
                    Point3d cen = Mid(ext);
                    bool isBalloon = IsInsideBalloon(cen, mt.Text, balloonCircles, balloonEllipses);
                    bool isLocked = lockedTextIds != null && lockedTextIds.Contains(ent.ObjectId);
                    bool looksTableText = isLocked || (ext.MaxPoint.X - ext.MinPoint.X) > 110.0 || IsProtectedTitleOrFormText(mt.Text);
                    bool nearModified = modifiedIds.Contains(ent.ObjectId) || IsWithinModifiedMargin(modifiedIds, tr, ext, 25.0);
                    items.Add(new AnnotItem
                    {
                        Id = ent.ObjectId,
                        Ent = ent,
                        IsDimension = false,
                        IsImmovable = isBalloon || looksTableText,
                        IsTouchedOrNear = nearModified,
                        Span = 0,
                        Box = ext,
                        CurPos = mt.Location,
                        HostFrame = FindContainingFrame(ext)
                    });
                }
                else if (ent is FeatureControlFrame fcf)
                {
                    var ext = fcf.GeometricExtents;
                    bool nearModified = modifiedIds.Contains(ent.ObjectId) || IsWithinModifiedMargin(modifiedIds, tr, ext, 25.0);
                    items.Add(new AnnotItem
                    {
                        Id = ent.ObjectId,
                        Ent = ent,
                        IsDimension = false,
                        IsImmovable = false,
                        IsTouchedOrNear = nearModified,
                        Span = 0,
                        Box = ext,
                        CurPos = fcf.Location,
                        HostFrame = FindContainingFrame(ext)
                    });
                }
            }

            if (items.Count < 2 && geomSegs.Count == 0) return;

            // Chữ rời trùng khít chữ kích thước (vd MText "721±0.5" chép đè đúng chỗ chữ của kích thước 721): ghép đôi, coi là
            // một. Nếu không, bước tách va chạm sẽ dời kích thước ra khỏi bản sao của chính nó -> hai số lệch nhau, đường kích
            // thước chạy xuyên qua chữ.
            foreach (var tx in items)
            {
                if (tx.IsDimension) continue;
                foreach (var dm in items)
                {
                    if (!dm.IsDimension || !dm.TwinId.IsNull) continue;
                    if (BoxOverlapRatio(tx.Box, dm.Box) < 0.6) continue;
                    tx.TwinId = dm.Id;
                    dm.TwinId = tx.Id;
                    tx.IsImmovable = true;
                    break;
                }
            }

            // 4. PHA 1: Đưa chữ các Dimension bị sửa (hoặc đang va chạm chữ khác) ra ngoài nếu bị kẹt/cắt nét
            foreach (var item in items)
            {
                if (!item.IsDimension || !item.IsTouchedOrNear) continue;
                if (item.Ent is not RotatedDimension && item.Ent is not AlignedDimension) continue;

                bool isModifiedDim = modifiedIds.Contains(item.Id) &&
                                     (rigidUnchangedDimIds == null || !rigidUnchangedDimIds.Contains(item.Id));
                var dPha1 = (Dimension)item.Ent;
                double textW = Math.Abs(item.Axis.X) * (item.Box.MaxPoint.X - item.Box.MinPoint.X)
                             + Math.Abs(item.Axis.Y) * (item.Box.MaxPoint.Y - item.Box.MinPoint.Y);
                double effDimScale = dPha1.Dimscale > 0.01 ? dPha1.Dimscale : 1.0;
                string blkName = string.Empty;
                if (!dPha1.Dimblk.IsNull && tr.GetObject(dPha1.Dimblk, OpenMode.ForRead) is BlockTableRecord dBlkRec)
                    blkName = (dBlkRec.Name ?? string.Empty).ToUpperInvariant();
                bool isTickOrDot = blkName.Contains("OBLIQUE") || blkName.Contains("ARCHTICK") || blkName.Contains("DOT") || blkName.Contains("NONE");
                double rawArrow = isTickOrDot ? 0.8 * effDimScale : 1.1 * Math.Max(0.5, dPha1.Dimasz) * effDimScale;
                double arrowAllowance = Math.Clamp(rawArrow, 0.8, 11.0);
                double curAxisOff = Math.Abs((item.CurPos - item.AnchorMid).DotProduct(item.Axis));
                bool crampedInsideArrows = item.Span < textW + arrowAllowance && curAxisOff < (item.Span * 0.5) + 1.0;
                if (item.Span >= textW + arrowAllowance) continue;

                int textHits = CountItemOverlaps(item, item.Box, items, 1.8);
                int geomHits = CountGeomCrossings(item.Box, geomSegs, item.Id);
                // Giữ nguyên vị trí gốc của bản vẽ đối với các đường kích thước không bị sửa và không đè chữ khác
                if (!isModifiedDim && textHits == 0) continue;

                // Nếu chữ đang nằm gọn bên trong khoảng 2 đường gióng và không đè chữ nào -> KHÔNG đẩy ra ngoài
                if (curAxisOff <= (item.Span * 0.5) + 0.5 && textHits == 0 && (dPha1.UsingDefaultTextPosition || item.Span >= textW * 0.75)) continue;

                if (!dPha1.UsingDefaultTextPosition && curAxisOff >= (item.Span * 0.5) + (textW * 0.40))
                {
                    if (textHits == 0) continue;
                }

                if (textHits == 0 && geomHits == 0) continue;

                TryPlaceLinearDimCleanly(tr, item, items, geomSegs, modifiedIds, preferSideMoveOnly: true, selfCrampedPenalty: crampedInsideArrows ? 600.0 : 0.0);
            }

            // 5. PHA 2: Tách chồng chéo giữa cặp Annotation / Dimension còn lại (tối đa 4 vòng lặp hội tụ)
            for (int iter = 0; iter < 4; iter++)
            {
                bool anyFixed = false;
                for (int i = 0; i < items.Count; i++)
                {
                    for (int j = i + 1; j < items.Count; j++)
                    {
                        var a = items[i];
                        var b = items[j];
                        if (!a.IsTouchedOrNear && !b.IsTouchedOrNear) continue;
                        if (!a.TwinId.IsNull && a.TwinId == b.Id) continue;
                        double boxH = Math.Max(a.Box.MaxPoint.Y - a.Box.MinPoint.Y, b.Box.MaxPoint.Y - b.Box.MinPoint.Y);
                        bool aMod = modifiedIds.Contains(a.Id) && (rigidUnchangedDimIds == null || !rigidUnchangedDimIds.Contains(a.Id));
                        bool bMod = modifiedIds.Contains(b.Id) && (rigidUnchangedDimIds == null || !rigidUnchangedDimIds.Contains(b.Id));
                        if (!aMod && !bMod && !BoxesOverlap(a.Box, b.Box, 0.15)) continue;

                        bool bothDefaultChain = a.IsDimension && b.IsDimension &&
                                                ((Dimension)a.Ent).UsingDefaultTextPosition &&
                                                ((Dimension)b.Ent).UsingDefaultTextPosition &&
                                                Math.Min(a.Span, b.Span) <= 15.0;
                        double dynClear = bothDefaultChain ? 0.1 : Math.Max(0.5, Math.Min(2.5, boxH * 0.15));
                        if (!BoxesOverlap(a.Box, b.Box, dynClear)) continue;

                        AnnotItem mover = ChooseLowerPriorityMover(a, b, modifiedIds, rigidUnchangedDimIds);
                        if (mover.IsImmovable)
                        {
                            mover = (mover == a) ? b : a;
                            if (mover.IsImmovable) continue;
                        }

                        if (TryNudgeItemFree(tr, mover, items, geomSegs, modifiedIds))
                        {
                            anyFixed = true;
                        }
                    }
                }
                if (!anyFixed) break;
            }

            // 6. PHA 3: Đẩy nhẹ chữ Dimension bị sửa ra chỗ thoáng nếu đang bị thân nét hình học cắt trực tiếp qua chữ
            foreach (var item in items)
            {
                if (!item.IsDimension || !item.IsTouchedOrNear) continue;
                if (item.Ent is not RotatedDimension && item.Ent is not AlignedDimension && item.Ent is not DiametricDimension) continue;
                var dEnt = (Dimension)item.Ent;
                bool isModifiedDim = modifiedIds.Contains(item.Id) &&
                                     (rigidUnchangedDimIds == null || !rigidUnchangedDimIds.Contains(item.Id));
                if (!isModifiedDim && item.Ent is not DiametricDimension) continue;

                double textW = Math.Abs(item.Axis.X) * (item.Box.MaxPoint.X - item.Box.MinPoint.X)
                             + Math.Abs(item.Axis.Y) * (item.Box.MaxPoint.Y - item.Box.MinPoint.Y);
                bool hasDimCrossing = CountDimGeomCrossings(item.Box, geomSegs, item.Id) > 0;
                if (item.Ent is not DiametricDimension && dEnt.UsingDefaultTextPosition && item.Span >= textW + 12.0 && !hasDimCrossing) continue;
                if (item.Ent is not DiametricDimension && item.Span <= 18.0 && CountItemOverlaps(item, item.Box, items, 0.4) == 0) continue;
                if (item.Ent is not DiametricDimension && item.Span <= 18.0 && CountBodyGeomCrossings(item.Box, geomSegs, item.Id, ignoreDimSegs: true) == 0) continue;
                if (CountGeomCrossings(item.Box, geomSegs, item.Id) == 0) continue;

                TryNudgeItemFree(tr, item, items, geomSegs, modifiedIds, allowZeroAnnotBefore: true);
            }
        }

        private static AnnotItem ChooseLowerPriorityMover(
            AnnotItem a,
            AnnotItem b,
            HashSet<ObjectId> modifiedIds,
            HashSet<ObjectId>? rigidUnchangedDimIds)
        {
            if (a.IsImmovable && !b.IsImmovable) return b;
            if (b.IsImmovable && !a.IsImmovable) return a;

            bool aMod = modifiedIds.Contains(a.Id) && (rigidUnchangedDimIds == null || !rigidUnchangedDimIds.Contains(a.Id));
            bool bMod = modifiedIds.Contains(b.Id) && (rigidUnchangedDimIds == null || !rigidUnchangedDimIds.Contains(b.Id));
            if (aMod != bMod)
            {
                var modItem = aMod ? a : b;
                var origItem = aMod ? b : a;
                if (!modItem.IsDimension || modItem.Span < 400.0 || origItem.Span >= 400.0) return modItem;
            }

            // Ưu tiên giữ nguyên kích thước tổng (Span lớn) hoặc đối tượng không sửa; đẩy kích thước con/chồng chéo
            if (a.IsDimension && b.IsDimension)
            {
                return a.Span <= b.Span ? a : b;
            }
            if (!a.IsDimension && b.IsDimension) return a;
            if (a.IsDimension && !b.IsDimension) return b;
            return modifiedIds.Contains(a.Id) ? a : b;
        }

        private static bool TryPlaceLinearDimCleanly(
            Transaction tr,
            AnnotItem item,
            List<AnnotItem> allItems,
            List<GeomSeg> geomSegs,
            HashSet<ObjectId> modifiedIds,
            bool preferSideMoveOnly,
            double selfCrampedPenalty = 0.0)
        {
            var dim = (Dimension)item.Ent;
            if (!TryGetEndpoints(dim, out Point3d p1, out Point3d p2, out Point3d dimPt)) return false;

            double textW = Math.Max(4.0, Math.Abs(item.Axis.X) * (item.Box.MaxPoint.X - item.Box.MinPoint.X)
                                       + Math.Abs(item.Axis.Y) * (item.Box.MaxPoint.Y - item.Box.MinPoint.Y));
            double textH = Math.Max(3.0, Math.Abs(item.Normal.X) * (item.Box.MaxPoint.X - item.Box.MinPoint.X)
                                       + Math.Abs(item.Normal.Y) * (item.Box.MaxPoint.Y - item.Box.MinPoint.Y));

            // Đưa p1, p2 chiếu lên đường dimLinePt và giữ nguyên khoảng hở vuông góc gốc so với đường dim
            double dlN = dimPt.GetAsVector().DotProduct(item.Normal);
            Point3d onLine1 = p1 + item.Normal * (dlN - p1.GetAsVector().DotProduct(item.Normal));
            Point3d onLine2 = p2 + item.Normal * (dlN - p2.GetAsVector().DotProduct(item.Normal));
            Point3d leftPt = onLine1.GetAsVector().DotProduct(item.Axis) <= onLine2.GetAsVector().DotProduct(item.Axis) ? onLine1 : onLine2;
            Point3d rightPt = (leftPt == onLine1) ? onLine2 : onLine1;

            double rawNormOff = (item.CurPos - dimPt).DotProduct(item.Normal);
            Vector3d normVec = item.Normal * (Math.Abs(rawNormOff) > 0.2 ? rawNormOff : 0.0);

            double origAxisOff = (item.CurPos - item.AnchorMid).DotProduct(item.Axis);
            bool hasAxisSide = !dim.UsingDefaultTextPosition && Math.Abs(origAxisOff) > (item.Span * 0.5) + 1.0;

            double effScale = dim.Dimscale > 0.01 ? dim.Dimscale : 1.0;
            double outAxisOffset = (textW * 0.5) + Math.Max(1.0, 2.2 * effScale);
            var candidates = new List<(Point3d TextPt, Point3d DimLinePt, double Penalty)>();
            if (!hasAxisSide || origAxisOff >= 0)
            {
                candidates.Add((rightPt + item.Axis * outAxisOffset + normVec, dimPt, 0.0));
                candidates.Add((rightPt + item.Axis * (outAxisOffset + textW * 0.6) + normVec, dimPt, 2.0));
            }
            if (!hasAxisSide || origAxisOff <= 0)
            {
                candidates.Add((leftPt - item.Axis * outAxisOffset + normVec, dimPt, hasAxisSide ? 0.0 : 0.5));
                candidates.Add((leftPt - item.Axis * (outAxisOffset + textW * 0.6) + normVec, dimPt, hasAxisSide ? 2.0 : 2.5));
            }

            if (!preferSideMoveOnly && !hasAxisSide)
            {
                double stepN = Math.Max(textH * 2.2, 6.5);
                Point3d midOnLine = leftPt + ((rightPt - leftPt) * 0.5);
                candidates.Add((midOnLine + item.Normal * stepN, dimPt + item.Normal * stepN, 4.0));
                candidates.Add((midOnLine - item.Normal * stepN, dimPt - item.Normal * stepN, 4.5));
            }

            return ApplyBestDimCandidate(tr, item, candidates, allItems, geomSegs, modifiedIds, selfCrampedPenalty);
        }

        private static bool TryNudgeItemFree(
            Transaction tr,
            AnnotItem item,
            List<AnnotItem> allItems,
            List<GeomSeg> geomSegs,
            HashSet<ObjectId> modifiedIds,
            bool allowZeroAnnotBefore = false)
        {
            if (item.IsDimension)
            {
                var dim = (Dimension)item.Ent;
                double boxDx = item.Box.MaxPoint.X - item.Box.MinPoint.X;
                double boxDy = item.Box.MaxPoint.Y - item.Box.MinPoint.Y;
                double textW = Math.Max(2.2, Math.Abs(item.Axis.X) * boxDx + Math.Abs(item.Axis.Y) * boxDy);
                double textH = Math.Max(2.2, Math.Abs(item.Normal.X) * boxDx + Math.Abs(item.Normal.Y) * boxDy);
                double dimScale = Math.Max(0.25, Math.Min(10.0, textH / 3.2));

                if (dim is RotatedDimension || dim is AlignedDimension)
                {
                    TryGetEndpoints(dim, out _, out _, out Point3d dimPt);
                    var candidates = new List<(Point3d TextPt, Point3d DimLinePt, double Penalty)>();
                    bool textFitsInside = item.Span >= textW + 0.8;
                    double origAxisOff = (item.CurPos - item.AnchorMid).DotProduct(item.Axis);
                    bool lockAxisSide = !dim.UsingDefaultTextPosition && Math.Abs(origAxisOff) > (item.Span * 0.5) + 1.0;
                    bool isCenteredInside = Math.Abs(origAxisOff) <= (item.Span * 0.5) + 0.5;
                    bool forbidOutsideKick = allowZeroAnnotBefore && isCenteredInside && item.Span >= 2.8;

                    if (!textFitsInside)
                    {
                        double[] axisSteps = new[] { 3.5, -3.5, 6.5, -6.5, 10.0, -10.0 };
                        foreach (double sRaw in axisSteps)
                        {
                            double s = Math.Min(textW * 2.0, Math.Abs(sRaw) * dimScale) * Math.Sign(sRaw);
                            Point3d candTxt = item.CurPos + item.Axis * s;
                            double candOff = Math.Abs((candTxt - item.AnchorMid).DotProduct(item.Axis));
                            if (forbidOutsideKick && candOff > (item.Span * 0.5) + 0.5) continue;
                            if (lockAxisSide && origAxisOff * (candTxt - item.AnchorMid).DotProduct(item.Axis) <= 0) continue;
                            double pen = Math.Abs(s) * 0.35;
                            candidates.Add((candTxt, dimPt, pen));
                        }
                    }
                    else if (allowZeroAnnotBefore)
                    {
                        double maxSlide = Math.Max(0.0, (item.Span * 0.5) - (textW * 0.5) - 1.0);
                        double[] wideFracs = new[] { -0.18, 0.18, -0.28, 0.28, -0.36, 0.36 };
                        foreach (double f in wideFracs)
                        {
                            double s = item.Span * f;
                            double newProj = origAxisOff + s;
                            if (Math.Abs(newProj) > maxSlide) continue;
                            candidates.Add((item.CurPos + item.Axis * s, dimPt, Math.Abs(s) * 0.25));
                        }
                    }

                    double origNormSign = (dimPt - item.AnchorMid).DotProduct(item.Normal);
                    double medN1 = Math.Max(textH * 1.2, 3.8 * dimScale);
                    double medN2 = Math.Max(textH * 2.1, 7.0 * dimScale);
                    double smallN1 = Math.Min(Math.Max(textH * 3.5, textH * 1.1), 16.0);
                    double smallN2 = Math.Min(Math.Max(textH * 5.0, textH * 1.6), 26.0);
                    double[] normSteps = allowZeroAnnotBefore
                        ? new[] { medN1, -medN1, medN2, -medN2 }
                        : new[] { medN1, -medN1, medN2, -medN2, smallN1, -smallN1, smallN2, -smallN2 };
                    foreach (double sn in normSteps)
                    {
                        Point3d candDl = dimPt + item.Normal * sn;
                        double newNormSign = (candDl - item.AnchorMid).DotProduct(item.Normal);
                        // Tuyệt đối không lật đường Dim sang phía đối diện của chi tiết (gây nhảy chéo cạnh)
                        if (Math.Abs(origNormSign) > 5.0 && origNormSign * newNormSign < 0) continue;
                        double pen = Math.Abs(sn) * 0.55 + (allowZeroAnnotBefore ? 0.0 : 1.5);
                        candidates.Add((item.CurPos + item.Normal * sn, candDl, pen));
                    }

                    if (!textFitsInside && !forbidOutsideKick)
                    {
                        double[] comboA = new[] { -4.0 * dimScale, 4.0 * dimScale, -7.5 * dimScale, 7.5 * dimScale };
                        double[] comboN = new[] { -4.5 * dimScale, 4.5 * dimScale, -8.0 * dimScale, 8.0 * dimScale };
                        foreach (double ca in comboA)
                        {
                            foreach (double cn in comboN)
                            {
                                Point3d candDl = dimPt + item.Normal * cn;
                                double newNormSign = (candDl - item.AnchorMid).DotProduct(item.Normal);
                                if (Math.Abs(origNormSign) > 5.0 && origNormSign * newNormSign < 0) continue;
                                Point3d candTxt = item.CurPos + item.Axis * ca + item.Normal * cn;
                                if (lockAxisSide && origAxisOff * (candTxt - item.AnchorMid).DotProduct(item.Axis) <= 0) continue;
                                double pen = (Math.Abs(ca) + Math.Abs(cn)) * 0.7 + 1.5;
                                candidates.Add((candTxt, candDl, pen));
                            }
                        }

                        double dlN = dimPt.GetAsVector().DotProduct(item.Normal);
                        Point3d dimLineMid = item.AnchorMid + item.Normal * (dlN - item.AnchorMid.GetAsVector().DotProduct(item.Normal));
                        double rawNormOff = (item.CurPos - dimPt).DotProduct(item.Normal);
                        Point3d baselineMid = dimLineMid + item.Normal * (Math.Abs(rawNormOff) > 0.2 ? rawNormOff : 0.0);
                        double outS = (textW * 0.5) + Math.Max(1.0, 2.2 * dimScale);
                        if (!lockAxisSide || origAxisOff >= 0)
                            candidates.Add((baselineMid + item.Axis * (item.Span * 0.5 + outS), dimPt, 0.2));
                        if (!lockAxisSide || origAxisOff <= 0)
                            candidates.Add((baselineMid - item.Axis * (item.Span * 0.5 + outS), dimPt, lockAxisSide ? 0.2 : 0.3));
                    }

                    candidates.Sort((x, y) => x.Penalty.CompareTo(y.Penalty));
                    return ApplyBestDimCandidate(tr, item, candidates, allItems, geomSegs, modifiedIds);
                }

                // Radial / Diametric / Angular: ưu tiên kéo dài dọc tia ra ngoài trước khi dịch ngang 8 hướng
                // Bước né theo cỡ chữ: chữ cao 40 mm mà chỉ dịch 8-22 mm thì không bao giờ thoát khỏi chỗ chồng
                double reach = Math.Clamp(textH / 12.0, 1.0, 6.0);
                var radialCands = new List<(Point3d TextPt, Point3d DimLinePt, double Penalty)>();
                if (dim is DiametricDimension dd)
                {
                    Point3d holeCen = dd.ChordPoint + ((dd.FarChordPoint - dd.ChordPoint) * 0.5);
                    Vector3d radVec = item.CurPos - holeCen;
                    if (radVec.Length > 1e-4)
                    {
                        Vector3d radUnit = radVec.GetNormal();
                        foreach (double dBase in new[] { 12.0, 22.0, 34.0, 48.0, 64.0 })
                        {
                            double dOut = dBase * reach;
                            radialCands.Add((item.CurPos + radUnit * dOut, item.CurPos + radUnit * dOut, dOut * 0.25));
                        }
                        foreach (double angDeg in new[] { 18.0, -18.0 })
                        {
                            double rad = angDeg * Math.PI / 180.0;
                            Vector3d rotV = new Vector3d(
                                radUnit.X * Math.Cos(rad) - radUnit.Y * Math.Sin(rad),
                                radUnit.X * Math.Sin(rad) + radUnit.Y * Math.Cos(rad), 0);
                            foreach (double dBase in new[] { 18.0, 32.0 })
                            {
                                double dOut = dBase * reach;
                                radialCands.Add((item.CurPos + rotV * dOut, item.CurPos + rotV * dOut, dOut * 0.45));
                            }
                        }
                    }
                }
                double[] rDists = new[] { 8.0 * reach, 14.0 * reach, 22.0 * reach };
                Vector3d[] dirs = new[]
                {
                    new Vector3d(1, 0, 0), new Vector3d(-1, 0, 0),
                    new Vector3d(0, 1, 0), new Vector3d(0, -1, 0),
                    new Vector3d(0.707, 0.707, 0), new Vector3d(-0.707, 0.707, 0),
                    new Vector3d(0.707, -0.707, 0), new Vector3d(-0.707, -0.707, 0)
                };
                foreach (double d in rDists)
                {
                    foreach (var v in dirs)
                    {
                        radialCands.Add((item.CurPos + v * d, item.CurPos + v * d, d * 0.5));
                    }
                }
                return ApplyBestDimCandidate(tr, item, radialCands, allItems, geomSegs, modifiedIds);
            }

            // DBText / MText / FeatureControlFrame: tịnh tiến theo 8 hướng tìm chỗ trống
            double curTextHits = CountItemOverlaps(item, item.Box, allItems, 1.8);
            double curGeomHits = CountGeomCrossings(item.Box, geomSegs, item.Id);
            double curScore = curTextHits * 1000.0 + curGeomHits * 120.0;

            Vector3d bestShift = Vector3d.ZAxis * 0.0;
            double bestScore = curScore;
            bool foundBetter = false;

            double[] dists = new[] { 5.0, 9.0, 14.0, 20.0 };
            Vector3d[] cardDirs = new[]
            {
                new Vector3d(0, 1, 0), new Vector3d(0, -1, 0),
                new Vector3d(1, 0, 0), new Vector3d(-1, 0, 0),
                new Vector3d(0.707, 0.707, 0), new Vector3d(-0.707, 0.707, 0),
                new Vector3d(0.707, -0.707, 0), new Vector3d(-0.707, -0.707, 0)
            };

            foreach (double dist in dists)
            {
                foreach (var dir in cardDirs)
                {
                    Vector3d shift = dir * dist;
                    Extents3d shiftedBox = ShiftExtents(item.Box, shift);
                    if (!IsWithinHostFrame(item, shiftedBox)) continue;
                    int th = CountItemOverlaps(item, shiftedBox, allItems, 1.8);
                    int gh = CountGeomCrossings(shiftedBox, geomSegs, item.Id);
                    double score = th * 1000.0 + gh * 120.0 + dist * 0.5;
                    if (score + 10.0 < bestScore)
                    {
                        bestScore = score;
                        bestShift = shift;
                        foundBetter = true;
                        if (th == 0 && gh == 0) break;
                    }
                }
                if (foundBetter && bestScore < 100.0) break;
            }

            if (!foundBetter || bestShift.Length < 1e-4) return false;

            if (!item.Ent.IsWriteEnabled) item.Ent.UpgradeOpen();
            item.Ent.TransformBy(Matrix3d.Displacement(bestShift));
            item.Ent.RecordGraphicsModified(true);
            item.Box = item.Ent.GeometricExtents;
            item.CurPos += bestShift;
            item.IsTouchedOrNear = true;
            modifiedIds.Add(item.Id);
            return true;
        }

        private static bool ApplyBestDimCandidate(
            Transaction tr,
            AnnotItem item,
            List<(Point3d TextPt, Point3d DimLinePt, double Penalty)> candidates,
            List<AnnotItem> allItems,
            List<GeomSeg> geomSegs,
            HashSet<ObjectId> modifiedIds,
            double selfCrampedPenalty = 0.0)
        {
            int curTextHits = CountItemOverlaps(item, item.Box, allItems, 1.8);
            int curGeomHits = CountGeomCrossings(item.Box, geomSegs, item.Id);
            double curScore = curTextHits * 1000.0 + curGeomHits * 120.0 + selfCrampedPenalty;

            double bestScore = curScore;
            (Point3d TextPt, Point3d DimLinePt, double Penalty) bestCand = default;
            bool foundBetter = false;

            foreach (var cand in candidates)
            {
                Vector3d shift = cand.TextPt - item.CurPos;
                Extents3d projBox = ShiftExtents(item.Box, shift);
                if (!IsWithinHostFrame(item, projBox, cand.DimLinePt)) continue;
                double candH = Math.Max(3.0, projBox.MaxPoint.Y - projBox.MinPoint.Y);
                double candClear = Math.Max(1.2, Math.Min(4.5, candH * 0.25));
                int th = CountItemOverlaps(item, projBox, allItems, candClear);
                int gh = CountGeomCrossings(projBox, geomSegs, item.Id);
                double score = th * 1000.0 + gh * 120.0 + cand.Penalty;
                if (score + 20.0 < bestScore)
                {
                    bestScore = score;
                    bestCand = cand;
                    foundBetter = true;
                    if (th == 0 && gh == 0) break;
                }
            }

            if (!foundBetter) return false;

            var dim = (Dimension)item.Ent;
            if (!dim.IsWriteEnabled) dim.UpgradeOpen();

            dim.Dimtmove = 2; // Cho phép đặt chữ gọn không sinh đường dẫn thừa chồng chéo
            dim.UsingDefaultTextPosition = false;
            dim.TextPosition = bestCand.TextPt;
            if (dim is RotatedDimension rd) rd.DimLinePoint = bestCand.DimLinePt;
            else if (dim is AlignedDimension ad) ad.DimLinePoint = bestCand.DimLinePt;

            dim.RecordGraphicsModified(true);
            dim.RecomputeDimensionBlock(true);

            item.Box = GetExactDimTextBox(tr, dim) ?? ShiftExtents(item.Box, bestCand.TextPt - item.CurPos);
            item.CurPos = dim.TextPosition;
            item.IsTouchedOrNear = true;
            modifiedIds.Add(item.Id);
            return true;
        }

        private static Extents3d? GetExactDimTextBox(Transaction tr, Dimension dim)
        {
            try
            {
                if (!dim.DimBlockId.IsNull && !dim.DimBlockId.IsErased &&
                    tr.GetObject(dim.DimBlockId, OpenMode.ForRead) is BlockTableRecord blk)
                {
                    bool hasBox = false;
                    Extents3d merged = new Extents3d();
                    foreach (ObjectId subId in blk)
                    {
                        if (tr.GetObject(subId, OpenMode.ForRead) is Entity sub && !sub.IsErased && sub.Bounds != null)
                        {
                            if (sub is MText || sub is DBText)
                            {
                                var e = sub.GeometricExtents;
                                if (!hasBox) { merged = e; hasBox = true; }
                                else merged.AddExtents(e);
                            }
                        }
                    }
                    if (hasBox) return merged;
                }
            }
            catch { }

            double h = Math.Max(2.2, dim.Dimtxt * Math.Max(0.5, dim.Dimscale));
            string txt = !string.IsNullOrWhiteSpace(dim.DimensionText) ? dim.DimensionText : $"{DimensionAnchorBinder.SafeGetMeasurement(dim):0.##}";
            double w = Math.Max(h * 1.4, txt.Length * h * 0.62);
            Point3d p = dim.TextPosition;
            return new Extents3d(
                new Point3d(p.X - w * 0.5, p.Y - h * 0.55, 0),
                new Point3d(p.X + w * 0.5, p.Y + h * 0.55, 0));
        }

        private static void TryGetDimAxes(Dimension dim, out Vector3d axis, out Vector3d normal, out Point3d mid, out double span)
        {
            axis = Vector3d.XAxis;
            normal = Vector3d.YAxis;
            mid = dim.TextPosition;
            span = DimensionAnchorBinder.SafeGetMeasurement(dim);

            if (TryGetEndpoints(dim, out Point3d p1, out Point3d p2, out _))
            {
                mid = p1 + ((p2 - p1) * 0.5);
                if (dim is RotatedDimension rd)
                {
                    axis = new Vector3d(Math.Cos(rd.Rotation), Math.Sin(rd.Rotation), 0).GetNormal();
                    normal = new Vector3d(-axis.Y, axis.X, 0);
                    span = Math.Abs((p2 - p1).DotProduct(axis));
                }
                else
                {
                    Vector3d ch = p2 - p1;
                    if (ch.Length > 1e-4)
                    {
                        axis = ch.GetNormal();
                        normal = new Vector3d(-axis.Y, axis.X, 0);
                        span = ch.Length;
                    }
                }
            }
        }

        private static bool TryGetEndpoints(Dimension dim, out Point3d p1, out Point3d p2, out Point3d dimPt)
        {
            if (dim is RotatedDimension rd) { p1 = rd.XLine1Point; p2 = rd.XLine2Point; dimPt = rd.DimLinePoint; return true; }
            if (dim is AlignedDimension ad) { p1 = ad.XLine1Point; p2 = ad.XLine2Point; dimPt = ad.DimLinePoint; return true; }
            p1 = p2 = dimPt = Point3d.Origin;
            return false;
        }

        private static bool IsWithinModifiedMargin(HashSet<ObjectId> modifiedIds, Transaction tr, Extents3d box, double margin)
        {
            foreach (var id in modifiedIds)
            {
                if (id.IsErased) continue;
                if (tr.GetObject(id, OpenMode.ForRead) is Entity ent && !ent.IsErased && ent.Bounds != null)
                {
                    var e = ent.GeometricExtents;
                    if (ent is BlockReference && (e.MaxPoint.X - e.MinPoint.X) > 1800.0 && (e.MaxPoint.Y - e.MinPoint.Y) > 1200.0) continue;
                    if (!(box.MaxPoint.X + margin < e.MinPoint.X || box.MinPoint.X - margin > e.MaxPoint.X ||
                          box.MaxPoint.Y + margin < e.MinPoint.Y || box.MinPoint.Y - margin > e.MaxPoint.Y))
                        return true;
                }
            }
            return false;
        }

        private static bool IsProtectedTitleOrFormText(string rawText)
        {
            string s = System.Text.RegularExpressions.Regex.Replace(rawText ?? string.Empty, @"{\\[^;]+;|\\[A-Za-z0-9]+;|{|}", "").Trim().ToLowerInvariant();
            if (string.IsNullOrEmpty(s)) return false;
            if (System.Text.RegularExpressions.Regex.IsMatch(s, @"^(lần|lan|rev|stt|vl|sl|mã|tên|ghi chú|0[1-9])$"))
                return true;
            return s.Contains("f.03.") || s.Contains("pkt.rev") || s.Contains("số tờ") || s.Contains("so to") ||
                   s.Contains("số lượng") || s.Contains("tỉ lệ") || s.Contains("tỷ lệ") || s.Contains("người") ||
                   s.Contains("kiểm tra") || s.Contains("duyệt") || s.Contains("mã tp") || s.Contains("mã btp") ||
                   s.Contains("tên sản phẩm") || s.Contains("yckt") || s.Contains("hdcv") || s.Contains("công ty") ||
                   s.Contains("mục đích") || s.Contains("vật liệu") || s.Contains("ngày vẽ") ||
                   s.Contains("bảng kê") || s.Contains("nội dung chỉnh sửa") || s.Contains("ngày sửa");
        }

        private static bool IsInsideBalloon(Point3d cen, string rawText, List<(Point3d Center, double Radius)> balloons, List<Extents3d> ellipses)
        {
            string clean = System.Text.RegularExpressions.Regex.Replace(rawText ?? string.Empty, @"{\\[^;]+;|\\[A-Za-z0-9]+;|{|}", "").Trim();
            if (clean.Length == 0 || clean.Length > 5) return false;
            foreach (var (bc, br) in balloons)
            {
                if (cen.DistanceTo(bc) <= br * 0.95) return true;
            }
            foreach (var eb in ellipses)
            {
                if (cen.X >= eb.MinPoint.X - 2.0 && cen.X <= eb.MaxPoint.X + 2.0 &&
                    cen.Y >= eb.MinPoint.Y - 2.0 && cen.Y <= eb.MaxPoint.Y + 2.0)
                    return true;
            }
            return false;
        }

        private static Extents3d GetTightMTextBox(MText mt)
        {
            var ext = mt.GeometricExtents;
            try
            {
                double aw = mt.ActualWidth;
                double ah = mt.ActualHeight;
                double extW = ext.MaxPoint.X - ext.MinPoint.X;
                if (aw > 0.5 && ah > 0.5 && mt.Normal.Z > 0.9 && extW > aw * 1.35 + 25.0)
                {
                    double x0 = 0.0, x1 = aw, y0 = -ah, y1 = 0.0;
                    switch (mt.Attachment)
                    {
                        case AttachmentPoint.TopLeft: x0 = 0.0; x1 = aw; y0 = -ah; y1 = 0.0; break;
                        case AttachmentPoint.TopCenter: x0 = -aw * 0.5; x1 = aw * 0.5; y0 = -ah; y1 = 0.0; break;
                        case AttachmentPoint.TopRight: x0 = -aw; x1 = 0.0; y0 = -ah; y1 = 0.0; break;
                        case AttachmentPoint.MiddleLeft: x0 = 0.0; x1 = aw; y0 = -ah * 0.5; y1 = ah * 0.5; break;
                        case AttachmentPoint.MiddleCenter: x0 = -aw * 0.5; x1 = aw * 0.5; y0 = -ah * 0.5; y1 = ah * 0.5; break;
                        case AttachmentPoint.MiddleRight: x0 = -aw; x1 = 0.0; y0 = -ah * 0.5; y1 = ah * 0.5; break;
                        case AttachmentPoint.BottomLeft: x0 = 0.0; x1 = aw; y0 = 0.0; y1 = ah; break;
                        case AttachmentPoint.BottomCenter: x0 = -aw * 0.5; x1 = aw * 0.5; y0 = 0.0; y1 = ah; break;
                        case AttachmentPoint.BottomRight: x0 = -aw; x1 = 0.0; y0 = 0.0; y1 = ah; break;
                    }
                    double c = Math.Cos(mt.Rotation), s = Math.Sin(mt.Rotation);
                    Point3d o = mt.Location;
                    Point3d P(double lx, double ly) => new Point3d(o.X + lx * c - ly * s, o.Y + lx * s + ly * c, o.Z);
                    var tight = new Extents3d(P(x0, y0), P(x1, y1));
                    tight.AddPoint(P(x0, y1));
                    tight.AddPoint(P(x1, y0));
                    return tight;
                }
            }
            catch { }
            return ext;
        }

        private static bool IsWithinHostFrame(AnnotItem item, Extents3d box, Point3d? dimPt = null)
        {
            if (item.HostFrame == null) return true;
            Extents3d f = item.HostFrame.Value;
            // Cho phép mép sát biên nhất ban đầu nếu đối tượng vốn nằm gần biên khung, nhưng tuyệt đối không vượt/đè ra ngoài khung
            double curMargin = Math.Min(
                Math.Min(item.Box.MinPoint.X - f.MinPoint.X, f.MaxPoint.X - item.Box.MaxPoint.X),
                Math.Min(item.Box.MinPoint.Y - f.MinPoint.Y, f.MaxPoint.Y - item.Box.MaxPoint.Y));
            double reqClear = Math.Max(1.0, Math.Min(2.0, curMargin - 0.1));
            if (box.MinPoint.X < f.MinPoint.X + reqClear || box.MaxPoint.X > f.MaxPoint.X - reqClear ||
                box.MinPoint.Y < f.MinPoint.Y + reqClear || box.MaxPoint.Y > f.MaxPoint.Y - reqClear)
                return false;
            if (dimPt.HasValue)
            {
                Point3d dp = dimPt.Value;
                if (dp.X < f.MinPoint.X + 1.0 || dp.X > f.MaxPoint.X - 1.0 ||
                    dp.Y < f.MinPoint.Y + 1.0 || dp.Y > f.MaxPoint.Y - 1.0)
                    return false;
            }
            return true;
        }

        /// <summary>Diện tích phần giao / diện tích hộp nhỏ hơn (0..1).</summary>
        private static double BoxOverlapRatio(Extents3d a, Extents3d b)
        {
            double ix = Math.Min(a.MaxPoint.X, b.MaxPoint.X) - Math.Max(a.MinPoint.X, b.MinPoint.X);
            double iy = Math.Min(a.MaxPoint.Y, b.MaxPoint.Y) - Math.Max(a.MinPoint.Y, b.MinPoint.Y);
            if (ix <= 0 || iy <= 0) return 0.0;
            double aa = Math.Max(1e-6, (a.MaxPoint.X - a.MinPoint.X) * (a.MaxPoint.Y - a.MinPoint.Y));
            double ab = Math.Max(1e-6, (b.MaxPoint.X - b.MinPoint.X) * (b.MaxPoint.Y - b.MinPoint.Y));
            return (ix * iy) / Math.Min(aa, ab);
        }

        private static int CountItemOverlaps(AnnotItem self, Extents3d box, List<AnnotItem> items, double margin)
        {
            int hits = 0;
            foreach (var other in items)
            {
                if (ReferenceEquals(self, other)) continue;
                if (!self.TwinId.IsNull && other.Id == self.TwinId) continue;
                if (self.HostFrame.HasValue && other.HostFrame.HasValue &&
                    !BoxesOverlap(self.HostFrame.Value, other.HostFrame.Value, -1.0))
                    continue;
                if (BoxesOverlap(box, other.Box, margin)) hits++;
            }
            return hits;
        }

        private static int CountGeomCrossings(Extents3d box, List<GeomSeg> segs, ObjectId selfId)
        {
            double x0 = box.MinPoint.X - 1.4;
            double y0 = box.MinPoint.Y - 1.4;
            double x1 = box.MaxPoint.X + 1.4;
            double y1 = box.MaxPoint.Y + 1.4;
            int hits = 0;
            foreach (var s in segs)
            {
                if (s.OwnerId == selfId) continue;
                if (SegmentIntersectsBox(s.X1, s.Y1, s.X2, s.Y2, x0, y0, x1, y1)) hits++;
            }
            return hits;
        }

        private static int CountDimGeomCrossings(Extents3d box, List<GeomSeg> segs, ObjectId selfId)
        {
            double x0 = box.MinPoint.X - 1.0;
            double y0 = box.MinPoint.Y - 1.0;
            double x1 = box.MaxPoint.X + 1.0;
            double y1 = box.MaxPoint.Y + 1.0;
            int hits = 0;
            foreach (var s in segs)
            {
                if (!s.IsFromDimension || s.OwnerId == selfId) continue;
                if (SegmentIntersectsBox(s.X1, s.Y1, s.X2, s.Y2, x0, y0, x1, y1)) hits++;
            }
            return hits;
        }

        private static int CountBodyGeomCrossings(Extents3d box, List<GeomSeg> segs, ObjectId selfId, bool ignoreDimSegs = false)
        {
            double x0 = box.MinPoint.X + 0.15;
            double y0 = box.MinPoint.Y + 0.15;
            double x1 = box.MaxPoint.X - 0.15;
            double y1 = box.MaxPoint.Y - 0.15;
            if (x0 >= x1) { double xm = (box.MinPoint.X + box.MaxPoint.X) * 0.5; x0 = xm - 0.2; x1 = xm + 0.2; }
            if (y0 >= y1) { double ym = (box.MinPoint.Y + box.MaxPoint.Y) * 0.5; y0 = ym - 0.2; y1 = ym + 0.2; }
            int hits = 0;
            foreach (var s in segs)
            {
                if (s.OwnerId == selfId) continue;
                if (ignoreDimSegs && s.IsFromDimension) continue;
                if (SegmentIntersectsBox(s.X1, s.Y1, s.X2, s.Y2, x0, y0, x1, y1)) hits++;
            }
            return hits;
        }

        private static int CountModifiedGeomCrossings(Extents3d box, List<GeomSeg> segs, ObjectId selfId, HashSet<ObjectId> modifiedIds)
        {
            double x0 = box.MinPoint.X - 1.4;
            double y0 = box.MinPoint.Y - 1.4;
            double x1 = box.MaxPoint.X + 1.4;
            double y1 = box.MaxPoint.Y + 1.4;
            int hits = 0;
            foreach (var s in segs)
            {
                if (s.OwnerId == selfId || !modifiedIds.Contains(s.OwnerId)) continue;
                if (SegmentIntersectsBox(s.X1, s.Y1, s.X2, s.Y2, x0, y0, x1, y1)) hits++;
            }
            return hits;
        }

        private static bool SegmentIntersectsBox(double x1, double y1, double x2, double y2, double minX, double minY, double maxX, double maxY)
        {
            if (Math.Max(x1, x2) < minX || Math.Min(x1, x2) > maxX ||
                Math.Max(y1, y2) < minY || Math.Min(y1, y2) > maxY)
                return false;

            if ((x1 >= minX && x1 <= maxX && y1 >= minY && y1 <= maxY) ||
                (x2 >= minX && x2 <= maxX && y2 >= minY && y2 <= maxY))
                return true;

            double dx = x2 - x1;
            double dy = y2 - y1;
            double t0 = 0.0, t1 = 1.0;
            bool Clip(double p, double q)
            {
                if (Math.Abs(p) < 1e-9) return q >= 0;
                double r = q / p;
                if (p < 0) { if (r > t1) return false; if (r > t0) t0 = r; }
                else { if (r < t0) return false; if (r < t1) t1 = r; }
                return true;
            }
            return Clip(-dx, x1 - minX) && Clip(dx, maxX - x1) && Clip(-dy, y1 - minY) && Clip(dy, maxY - y1);
        }

        private static bool BoxesOverlap(Extents3d a, Extents3d b, double margin)
        {
            return !(a.MaxPoint.X + margin < b.MinPoint.X || b.MaxPoint.X + margin < a.MinPoint.X ||
                     a.MaxPoint.Y + margin < b.MinPoint.Y || b.MaxPoint.Y + margin < a.MinPoint.Y);
        }

        private static Extents3d ShiftExtents(Extents3d ext, Vector3d shift)
        {
            return new Extents3d(ext.MinPoint + shift, ext.MaxPoint + shift);
        }

        private static Point3d Mid(Extents3d ext)
        {
            return new Point3d(
                (ext.MinPoint.X + ext.MaxPoint.X) * 0.5,
                (ext.MinPoint.Y + ext.MaxPoint.Y) * 0.5,
                0);
        }
    }
}
