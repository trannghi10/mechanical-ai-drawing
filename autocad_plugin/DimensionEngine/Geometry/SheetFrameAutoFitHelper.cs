using System;
using System.Collections.Generic;
using System.Linq;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Tự động cân chỉnh vị trí hình chiếu trong khung bản vẽ và tự động mở rộng khung viền
    /// (kèm khung tên, bảng lịch sử sửa đổi &amp; giãn khoảng cách tờ lân cận) khi chi tiết dài/cao ra
    /// vượt quá giới hạn an toàn bên trong khung.
    /// </summary>
    internal static class SheetFrameAutoFitHelper
    {
        private sealed class SheetFrameInfo
        {
            public Extents3d OuterExt;
            public Extents3d InnerExt;
            public List<Polyline> BorderPolylines { get; } = new();
            public List<BlockReference> BorderBlocks { get; } = new();
            public List<Entity> LooseBorderLines { get; } = new();
            public List<Entity> CornerUiEntities { get; } = new();
            public List<Entity> ContentEntities { get; } = new();
            public double TitleCutoffY { get; set; }
            public Extents3d? RevTableBox { get; set; }
            public List<Extents3d> BomTableBoxes { get; } = new();
            public HashSet<ObjectId> BomTableEntityIds { get; } = new();
            public double CurrentShiftX { get; set; }
            public double CurrentShiftY { get; set; }

            public IEnumerable<Entity> AllFrameEntities()
            {
                foreach (var p in BorderPolylines) yield return p;
                foreach (var b in BorderBlocks) yield return b;
                foreach (var l in LooseBorderLines) yield return l;
                foreach (var c in CornerUiEntities) yield return c;
                foreach (var m in ContentEntities) yield return m;
            }
        }

        /// <summary>Khung bao của mọi đối tượng trước khi sửa: để chỉ căn chỉnh / giãn khung theo phần hình TO RA do lần sửa,
        /// không theo nét vốn đã nằm sát/ngoài khung từ bản vẽ gốc (nếu không, mọi lần sửa nhỏ đều dời hình chiếu).</summary>
        public static Dictionary<ObjectId, Extents3d> CaptureExtents(Transaction tr, BlockTableRecord msp)
        {
            var map = new Dictionary<ObjectId, Extents3d>();
            foreach (ObjectId objId in msp)
            {
                try
                {
                    if (objId.IsErased) continue;
                    if (tr.GetObject(objId, OpenMode.ForRead) is not Entity ent || ent.IsErased || ent.Bounds == null) continue;
                    map[objId] = GetTightEntityExtents(ent);
                }
                catch { }
            }
            return map;
        }

        private static Extents3d? UnionInitial(IEnumerable<Entity> ents, IDictionary<ObjectId, Extents3d> initial, HashSet<ObjectId>? only)
        {
            Extents3d? acc = null;
            foreach (var e in ents)
            {
                if (only != null && !only.Contains(e.ObjectId)) continue;
                if (!initial.TryGetValue(e.ObjectId, out var x)) continue;
                if (acc == null) acc = x;
                else { var a = acc.Value; a.AddExtents(x); acc = a; }
            }
            return acc;
        }

        public static void FitAndExpandFrames(
            Database db,
            BlockTableRecord msp,
            Transaction tr,
            HashSet<ObjectId> modifiedIds,
            EditBatchResult result,
            IDictionary<ObjectId, Extents3d>? initialExtents = null)
        {
            if (modifiedIds == null || modifiedIds.Count == 0) return;

            var allEnts = new List<(Entity Ent, Extents3d Ext)>();
            foreach (ObjectId objId in msp)
            {
                if (objId.IsErased) continue;
                if (tr.GetObject(objId, OpenMode.ForRead) is not Entity ent || ent.IsErased || ent.Bounds == null)
                    continue;
                allEnts.Add((ent, GetTightEntityExtents(ent)));
            }
            if (allEnts.Count == 0) return;

            var frames = DiscoverSheetFrames(tr, allEnts);
            if (frames.Count == 0) return;

            // Gán sở hữu entity theo 2 pha: (1) Nằm gọn trong khung nào -> thuộc khung đó;
            // (2) Đối tượng nhô ra ngoài khung sau giãn -> gán vào khung có nội dung/viền gần nhất (không bị tờ kế bên "cướp").
            var claimedIds = new HashSet<ObjectId>();
            foreach (var f in frames)
            {
                ComputeFrameMetadataAndClaimStrict(tr, f, allEnts, modifiedIds, claimedIds);
            }
            AssignOverhangingEntitiesToNearestFrame(tr, frames, allEnts, modifiedIds, claimedIds);

            // Chỉ xử lý các tờ có chứa đối tượng đã được sửa đổi
            var modifiedFrames = frames
                .Where(f => f.ContentEntities.Count > 0 &&
                            f.ContentEntities.Any(e => !e.IsErased && modifiedIds.Contains(e.ObjectId)))
                .OrderBy(f => f.OuterExt.MinPoint.X)
                .ToList();
            if (modifiedFrames.Count == 0) return;

            foreach (var frame in modifiedFrames)
            {
                // Phần hình to ra do lần sửa (so với trước khi sửa), theo từng phía. Không có dữ liệu trước sửa -> không giới hạn.
                double capL = double.MaxValue, capR = double.MaxValue, capB = double.MaxValue, capT = double.MaxValue;
                Extents3d? preAll = null, preMod = null;
                if (initialExtents != null)
                {
                    preAll = UnionInitial(frame.ContentEntities, initialExtents, null);
                    var nowAll = ComputeEntityGroupExtents(tr, frame.ContentEntities, null);
                    if (preAll.HasValue && nowAll.HasValue)
                    {
                        var a = preAll.Value; var n = nowAll.Value;
                        capL = Math.Max(0.0, a.MinPoint.X - n.MinPoint.X);
                        capR = Math.Max(0.0, n.MaxPoint.X - a.MaxPoint.X);
                        capB = Math.Max(0.0, a.MinPoint.Y - n.MinPoint.Y);
                        capT = Math.Max(0.0, n.MaxPoint.Y - a.MaxPoint.Y);
                        preMod = UnionInitial(frame.ContentEntities, initialExtents, modifiedIds);
                        var nowMod = ComputeEntityGroupExtents(tr, frame.ContentEntities, modifiedIds);
                        if (preMod.HasValue && nowMod.HasValue)
                        {
                            var pm = preMod.Value; var nm = nowMod.Value;
                            capL = Math.Max(capL, pm.MinPoint.X - nm.MinPoint.X);
                            capR = Math.Max(capR, nm.MaxPoint.X - pm.MaxPoint.X);
                            capB = Math.Max(capB, pm.MinPoint.Y - nm.MinPoint.Y);
                            capT = Math.Max(capT, nm.MaxPoint.Y - pm.MaxPoint.Y);
                        }
                    }
                    // Hình không to ra phía nào: bản vẽ gốc vốn sát khung thì giữ nguyên, không dời hình chiếu / giãn khung
                    if (capL <= 1.0 && capR <= 1.0 && capB <= 1.0 && capT <= 1.0) continue;
                }

                // Pha 0: Giải phóng va chạm nội bộ giữa chi tiết/kích thước 2D bị kéo dài với khối 3D isometric đứng bên phải trên cùng tờ
                SeparateCollidingRightSubViews(tr, frame, modifiedIds, initialExtents);

                var contentExtNullable = ComputeEntityGroupExtents(tr, frame.ContentEntities, null);
                if (!contentExtNullable.HasValue) continue;
                Extents3d contentExt = contentExtNullable.Value;

                var modContentExtNullable = ComputeEntityGroupExtents(tr, frame.ContentEntities, modifiedIds);
                Extents3d modExt = modContentExtNullable ?? contentExt;

                double innerW = Math.Max(100.0, frame.InnerExt.MaxPoint.X - frame.InnerExt.MinPoint.X);
                double innerH = Math.Max(100.0, frame.InnerExt.MaxPoint.Y - frame.InnerExt.MinPoint.Y);

                // Biên an toàn vật lý sát mép viền cho mọi nét có sẵn trên tờ
                double wallPadX = Math.Clamp(innerW * 0.008, 4.0, 16.0);
                double wallPadY = Math.Clamp(innerH * 0.008, 4.0, 14.0);
                // Biên thoáng đẹp cho phần chi tiết/kích thước vừa chỉnh sửa (tránh chữ 490mm cọ viền D|E)
                double modPadX = Math.Clamp(innerW * 0.022, 10.0, 38.0);
                double modPadY = Math.Clamp(innerH * 0.020, 8.0, 32.0);

                double safeWallMinX = frame.InnerExt.MinPoint.X + wallPadX;
                double safeWallMaxX = frame.InnerExt.MaxPoint.X - wallPadX;
                double safeWallMinY = Math.Max(frame.InnerExt.MinPoint.Y + wallPadY, frame.TitleCutoffY + wallPadY * 0.5);
                double safeWallMaxY = frame.InnerExt.MaxPoint.Y - wallPadY;

                double safeModMinX = frame.InnerExt.MinPoint.X + modPadX;
                double safeModMaxX = frame.InnerExt.MaxPoint.X - modPadX;
                double safeModMinY = Math.Max(frame.InnerExt.MinPoint.Y + modPadY, frame.TitleCutoffY + modPadY * 0.65);
                double safeModMaxY = frame.InnerExt.MaxPoint.Y - modPadY;

                // Kiểm tra thực tế từng entity xem có entity nào nằm trong dải Y của bảng RevTableBox mà chạm vào RevTableBox không
                double revPadX = Math.Clamp(innerW * 0.006, 4.0, 16.0);
                double revOverlapRight = ComputeRevisionTableOverlapX(tr, frame, modifiedIds, revPadX);
                var (bomSlackUp, bomOverTop) = ComputeTopKeepOutMetricsY(tr, frame, modifiedIds, wallPadX, wallPadY, modPadY);

                double overLeft = Math.Max(0.0, Math.Max(safeWallMinX - contentExt.MinPoint.X, safeModMinX - modExt.MinPoint.X));
                double overRight = Math.Max(revOverlapRight, Math.Max(contentExt.MaxPoint.X - safeWallMaxX, modExt.MaxPoint.X - safeModMaxX));
                double overBot = Math.Max(0.0, Math.Max(safeWallMinY - contentExt.MinPoint.Y, safeModMinY - modExt.MinPoint.Y));
                double overTop = Math.Max(bomOverTop, Math.Max(contentExt.MaxPoint.Y - safeWallMaxY, modExt.MaxPoint.Y - safeModMaxY));
                // Bản gốc vốn đã nằm sát/lấn vùng lề bao nhiêu thì chấp nhận bấy nhiêu: chỉ xử lý phần lấn MỚI do lần sửa
                double preOverLeft = 0.0, preOverRight = 0.0, preOverBot = 0.0, preOverTop = 0.0;
                if (preAll.HasValue)
                {
                    var a0 = preAll.Value;
                    var m0 = preMod ?? a0;
                    preOverLeft = Math.Max(0.0, Math.Max(safeWallMinX - a0.MinPoint.X, safeModMinX - m0.MinPoint.X));
                    preOverRight = Math.Max(0.0, Math.Max(a0.MaxPoint.X - safeWallMaxX, m0.MaxPoint.X - safeModMaxX));
                    preOverBot = Math.Max(0.0, Math.Max(safeWallMinY - a0.MinPoint.Y, safeModMinY - m0.MinPoint.Y));
                    preOverTop = Math.Max(0.0, Math.Max(a0.MaxPoint.Y - safeWallMaxY, m0.MaxPoint.Y - safeModMaxY));
                    if (initialExtents != null)
                    {
                        var (_, preBomOver) = ComputeTopKeepOutMetricsY(tr, frame, modifiedIds, wallPadX, wallPadY, modPadY, initialExtents);
                        preOverTop = Math.Max(preOverTop, preBomOver);
                    }
                }
                overLeft = Math.Min(Math.Max(0.0, overLeft - preOverLeft), capL);
                overRight = Math.Min(Math.Max(0.0, overRight - preOverRight), capR);
                overBot = Math.Min(Math.Max(0.0, overBot - preOverBot), capB);
                overTop = Math.Min(Math.Max(0.0, overTop - preOverTop), capT);

                if (overLeft <= 1.0 && overRight <= 1.0 && overBot <= 1.0 && overTop <= 1.0)
                    continue;

                // Pha 1: Cân chỉnh tịnh tiến hình chiếu tận dụng khoảng trống đối diện trong khung hiện tại
                double slackRight = Math.Max(0.0, Math.Min(safeWallMaxX - contentExt.MaxPoint.X, safeModMaxX - modExt.MaxPoint.X));
                double slackLeft = Math.Max(0.0, Math.Min(contentExt.MinPoint.X - safeWallMinX, modExt.MinPoint.X - safeModMinX));
                double slackTop = Math.Max(0.0, Math.Min(bomSlackUp, Math.Min(safeWallMaxY - contentExt.MaxPoint.Y, safeModMaxY - modExt.MaxPoint.Y)));
                double slackBot = Math.Max(0.0, Math.Min(contentExt.MinPoint.Y - safeWallMinY, modExt.MinPoint.Y - safeModMinY));

                double shiftX = 0.0;
                if (overLeft > 1.0 && slackRight > 1.0)
                {
                    shiftX = Math.Min(slackRight, overLeft);
                }
                else if (overRight > 1.0 && slackLeft > 1.0)
                {
                    shiftX = -Math.Min(slackLeft, overRight);
                }

                double shiftY = 0.0;
                if (overBot > 1.0 && slackTop > 1.0)
                {
                    shiftY = Math.Min(slackTop, overBot);
                }
                else if (overTop > 1.0 && slackBot > 1.0)
                {
                    shiftY = -Math.Min(slackBot, overTop);
                }

                if (Math.Abs(shiftX) > 0.5 || Math.Abs(shiftY) > 0.5)
                {
                    TranslateEntitiesRigidly(tr, frame.ContentEntities, new Vector3d(shiftX, shiftY, 0));
                    contentExt = OffsetExtents(contentExt, shiftX, shiftY);
                    modExt = OffsetExtents(modExt, shiftX, shiftY);
                    frame.CurrentShiftX += shiftX;
                    frame.CurrentShiftY += shiftY;
                }

                // Pha 2: Nếu sau cân chỉnh vẫn vượt khung -> giãn khung về bên phải / lên trên & đẩy các tờ kế bên
                revOverlapRight = ComputeRevisionTableOverlapX(tr, frame, modifiedIds, revPadX);
                var (_, bomRemTop) = ComputeTopKeepOutMetricsY(tr, frame, modifiedIds, wallPadX, wallPadY, modPadY);
                double remLeft = Math.Max(0.0, Math.Max(safeWallMinX - contentExt.MinPoint.X, safeModMinX - modExt.MinPoint.X));
                double remRight = Math.Max(revOverlapRight, Math.Max(contentExt.MaxPoint.X - safeWallMaxX, modExt.MaxPoint.X - safeModMaxX));
                double remBot = Math.Max(0.0, Math.Max(safeWallMinY - contentExt.MinPoint.Y, safeModMinY - modExt.MinPoint.Y));
                double remTop = Math.Max(bomRemTop, Math.Max(contentExt.MaxPoint.Y - safeWallMaxY, modExt.MaxPoint.Y - safeModMaxY));
                // Phần còn thiếu sau khi dời = phần lấn MỚI (đã giới hạn theo phần hình to ra) trừ lượng đã dời
                remLeft = Math.Min(remLeft, Math.Max(0.0, overLeft - Math.Max(0.0, shiftX)));
                remRight = Math.Min(remRight, Math.Max(0.0, overRight - Math.Max(0.0, -shiftX)));
                remBot = Math.Min(remBot, Math.Max(0.0, overBot - Math.Max(0.0, shiftY)));
                remTop = Math.Min(remTop, Math.Max(0.0, overTop - Math.Max(0.0, -shiftY)));

                double expandX = 0.0;
                double expandY = 0.0;
                if (remLeft + remRight > 1.5)
                {
                    double rawEx = remLeft + remRight + modPadX * 0.40;
                    double step = innerW >= 1000.0 ? 20.0 : 10.0;
                    expandX = Math.Ceiling(rawEx / step) * step;
                }
                if (remBot + remTop > 1.5)
                {
                    double rawEy = remBot + remTop + modPadY * 0.40;
                    double step = innerH >= 800.0 ? 20.0 : 10.0;
                    expandY = Math.Ceiling(rawEy / step) * step;
                }

                if (remLeft > 0.5 || remBot > 0.5)
                {
                    double extraCx = expandX > remLeft + remRight ? Math.Min(modPadX * 0.35, (expandX - remLeft - remRight) * 0.35) : 0.0;
                    double extraCy = expandY > remBot + remTop ? Math.Min(modPadY * 0.35, (expandY - remBot - remTop) * 0.35) : 0.0;
                    var shiftVec = new Vector3d(remLeft + extraCx, remBot + extraCy, 0);
                    TranslateEntitiesRigidly(tr, frame.ContentEntities, shiftVec);
                    frame.CurrentShiftX += shiftVec.X;
                    frame.CurrentShiftY += shiftVec.Y;
                }

                if (expandX > 1.0 || expandY > 1.0)
                {
                    double oldW = frame.OuterExt.MaxPoint.X - frame.OuterExt.MinPoint.X;
                    double oldH = frame.OuterExt.MaxPoint.Y - frame.OuterExt.MinPoint.Y;
                    double oldRightX = frame.OuterExt.MaxPoint.X;
                    double oldTopY = frame.OuterExt.MaxPoint.Y;

                    ExpandSheetFrameGeometry(db, tr, frame, expandX, expandY);
                    PushNeighborFramesIfNeeded(tr, frames, frame, oldRightX, oldTopY, expandX, expandY);

                    result.ChangeSummary.Add(new ChangeSummaryEntry
                    {
                        EntityHandle = frame.BorderPolylines.FirstOrDefault()?.Handle.ToString()
                                       ?? frame.BorderBlocks.FirstOrDefault()?.Handle.ToString()
                                       ?? "SHEET",
                        EntityType = "SheetFrame",
                        ChangeType = "Sheet Frame Expanded",
                        BeforeValue = $"{oldW:F0}x{oldH:F0}",
                        AfterValue = $"{oldW + expandX:F0}x{oldH + expandY:F0} (+{expandX:F0},+{expandY:F0}mm)"
                    });
                }
                else if (Math.Abs(frame.CurrentShiftX) > 1.0 || Math.Abs(frame.CurrentShiftY) > 1.0)
                {
                    result.ChangeSummary.Add(new ChangeSummaryEntry
                    {
                        EntityHandle = frame.BorderPolylines.FirstOrDefault()?.Handle.ToString()
                                       ?? frame.BorderBlocks.FirstOrDefault()?.Handle.ToString()
                                       ?? "SHEET",
                        EntityType = "SheetFrame",
                        ChangeType = "Sheet Views Re-Centered",
                        BeforeValue = "Near Border",
                        AfterValue = $"dx={frame.CurrentShiftX:+0.0;-0.0;0}, dy={frame.CurrentShiftY:+0.0;-0.0;0}mm"
                    });
                }
            }
        }

        private static double ComputeRevisionTableOverlapX(
            Transaction tr,
            SheetFrameInfo frame,
            HashSet<ObjectId> modifiedIds,
            double padX)
        {
            if (!frame.RevTableBox.HasValue) return 0.0;
            var rev = frame.RevTableBox.Value;
            bool checkAllMoved = frame.CurrentShiftX > 0.5 || frame.CurrentShiftY > 0.5;
            double maxOverlapX = 0.0;
            foreach (var ent in frame.ContentEntities)
            {
                if (ent == null || ent.IsErased || ent.Bounds == null) continue;
                if (!checkAllMoved && !modifiedIds.Contains(ent.ObjectId)) continue;
                var ext = ent is Dimension dim
                    ? RevisionMarkingHelper.GetTightDimTextBounds(tr, dim)
                    : ent.GeometricExtents;
                if (ext.MaxPoint.Y >= rev.MinPoint.Y - 6.0 && ext.MinPoint.Y <= rev.MaxPoint.Y + 6.0)
                {
                    double over = ext.MaxPoint.X - (rev.MinPoint.X - padX * 0.7);
                    if (over > maxOverlapX) maxOverlapX = over;
                }
            }
            return maxOverlapX;
        }

        private static (double SlackUp, double OverTop) ComputeTopKeepOutMetricsY(
            Transaction tr,
            SheetFrameInfo frame,
            HashSet<ObjectId> modifiedIds,
            double padX,
            double wallPadY,
            double modPadY,
            IDictionary<ObjectId, Extents3d>? initialOnly = null)
        {
            if (frame.BomTableBoxes.Count == 0) return (double.MaxValue, 0.0);

            double minSlack = double.MaxValue;
            double maxOver = 0.0;
            foreach (var ent in frame.ContentEntities)
            {
                if (ent == null || ent.IsErased || ent.Bounds == null) continue;
                Extents3d ext;
                if (initialOnly != null)
                {
                    // Trạng thái TRƯỚC khi sửa: đo phần vốn đã nằm trong vùng bảng kê ở bản gốc
                    if (!initialOnly.TryGetValue(ent.ObjectId, out ext)) continue;
                }
                else
                {
                    ext = ent is Dimension dim
                        ? RevisionMarkingHelper.GetTightDimTextBounds(tr, dim)
                        : ent.GeometricExtents;
                    if (ent is Dimension d && TryGetDimAnchorBox(d, out var anc))
                        ext.AddExtents(anc);
                }

                double reqPad = modifiedIds.Contains(ent.ObjectId) ? Math.Max(wallPadY, modPadY * 0.75) : wallPadY * 1.15;
                foreach (var box in frame.BomTableBoxes)
                {
                    if (ext.MaxPoint.X >= box.MinPoint.X - padX && ext.MinPoint.X <= box.MaxPoint.X + padX)
                    {
                        double room = (box.MinPoint.Y - reqPad) - ext.MaxPoint.Y;
                        if (room < minSlack) minSlack = room;
                        if (room < 0.0 && -room > maxOver) maxOver = -room;
                    }
                }
            }
            return (minSlack, maxOver);
        }

        private static bool TryGetDimAnchorBox(Dimension dim, out Extents3d box)
        {
            box = new Extents3d();
            if (dim is RotatedDimension rd)
            {
                box = new Extents3d(rd.XLine1Point, rd.XLine1Point);
                box.AddPoint(rd.XLine2Point);
                box.AddPoint(rd.DimLinePoint);
                return true;
            }
            if (dim is AlignedDimension ad)
            {
                box = new Extents3d(ad.XLine1Point, ad.XLine1Point);
                box.AddPoint(ad.XLine2Point);
                box.AddPoint(ad.DimLinePoint);
                return true;
            }
            return false;
        }

        private static void SeparateCollidingRightSubViews(
            Transaction tr,
            SheetFrameInfo frame,
            HashSet<ObjectId> modifiedIds,
            IDictionary<ObjectId, Extents3d>? initialExtents = null)
        {
            double innerW = Math.Max(100.0, frame.InnerExt.MaxPoint.X - frame.InnerExt.MinPoint.X);
            double desiredGap = Math.Clamp(innerW * 0.011, 26.0, 40.0);

            var subViewBlocks = new List<(BlockReference Blk, Extents3d Ext, List<Extents3d> SubBoxes)>();
            foreach (var ent in frame.ContentEntities)
            {
                if (ent is not BlockReference blk || blk.IsErased || blk.Bounds == null) continue;
                if (frame.BorderBlocks.Contains(blk)) continue;
                // Khối vừa bị kéo giãn trong lần sửa là chính hình chiếu đang sửa (thân khung vẽ bằng khối), không phải
                // khối 3D phụ đứng cạnh: không được đẩy nó ra khỏi kích thước của nó.
                if (modifiedIds.Contains(blk.ObjectId)) continue;
                var be = blk.GeometricExtents;
                double bw = be.MaxPoint.X - be.MinPoint.X;
                double bh = be.MaxPoint.Y - be.MinPoint.Y;
                if (bw < 180.0 || bh < 140.0 || bw > innerW * 0.70) continue;

                var subBoxes = new List<Extents3d>();
                if (tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                    !btr.IsFromExternalReference && !btr.IsLayout)
                {
                    Matrix3d xf = blk.BlockTransform;
                    foreach (ObjectId sid in btr)
                    {
                        if (sid.IsErased) continue;
                        if (tr.GetObject(sid, OpenMode.ForRead) is not Entity sub || sub.IsErased || sub.Bounds == null)
                            continue;
                        if (sub is DBText || sub is MText) continue;
                        try
                        {
                            var se = sub.GeometricExtents;
                            Point3d pMin = se.MinPoint.TransformBy(xf);
                            Point3d pMax = se.MaxPoint.TransformBy(xf);
                            var we = new Extents3d(
                                new Point3d(Math.Min(pMin.X, pMax.X), Math.Min(pMin.Y, pMax.Y), 0),
                                new Point3d(Math.Max(pMin.X, pMax.X), Math.Max(pMin.Y, pMax.Y), 0));
                            if (we.MaxPoint.X - we.MinPoint.X <= bw * 1.05 && we.MaxPoint.Y - we.MinPoint.Y <= bh * 1.05)
                                subBoxes.Add(we);
                        }
                        catch { }
                    }
                }
                if (subBoxes.Count == 0) subBoxes.Add(be);
                subViewBlocks.Add((blk, be, subBoxes));
            }

            if (subViewBlocks.Count > 0)
            {
                // Pass A: Các khối 3D isometric / cụm sub-view dạng BlockReference
            }

            var passAHandledIds = new HashSet<ObjectId>();
            foreach (var (blk, blkExt, subBoxes) in subViewBlocks.OrderBy(b => b.Ext.MinPoint.X))
            {
                // Gom cụm ghi chú/đường dẫn hàn & bong bóng đánh số bám trên khối 3D isometric
                var clusterIds = new HashSet<ObjectId> { blk.ObjectId };
                var clusterEnts = new List<Entity> { blk };
                var clusterAnchors = new List<Point3d>();

                foreach (var ent in frame.ContentEntities)
                {
                    if (ent == null || ent.IsErased || ent.ObjectId == blk.ObjectId || ent is not Leader ld)
                        continue;
                    bool touchesBlk = false;
                    for (int vi = 0; vi < ld.NumVertices; vi++)
                    {
                        Point3d vp = ld.VertexAt(vi);
                        if (subBoxes.Any(sb => IsInside(vp, sb, 28.0)))
                        {
                            touchesBlk = true;
                            break;
                        }
                    }
                    if (!touchesBlk && ld.NumVertices > 0)
                    {
                        Point3d p0 = ld.VertexAt(0);
                        Point3d pEnd = ld.VertexAt(ld.NumVertices - 1);
                        if (p0.X >= blkExt.MinPoint.X + 10.0 && p0.X <= blkExt.MaxPoint.X + 160.0 &&
                            p0.Y >= blkExt.MinPoint.Y - 220.0 && p0.Y <= blkExt.MaxPoint.Y + 120.0 &&
                            pEnd.X >= blkExt.MinPoint.X - 5.0)
                        {
                            touchesBlk = true;
                        }
                    }
                    if (touchesBlk && clusterIds.Add(ent.ObjectId))
                    {
                        clusterEnts.Add(ent);
                        for (int vi = 0; vi < ld.NumVertices; vi++) clusterAnchors.Add(ld.VertexAt(vi));
                    }
                }

                foreach (var ent in frame.ContentEntities)
                {
                    if (ent == null || ent.IsErased || clusterIds.Contains(ent.ObjectId) || ent.Bounds == null)
                        continue;
                    if (ent is DBText || ent is MText)
                    {
                        var te = ent.GeometricExtents;
                        Point3d tm = MidPt(te);
                        bool nearAnchor = clusterAnchors.Any(ap => ap.DistanceTo(tm) <= 130.0);
                        bool insideCalloutZone = tm.X >= blkExt.MinPoint.X + 20.0 && tm.X <= blkExt.MaxPoint.X + 160.0 &&
                                                 tm.Y >= blkExt.MinPoint.Y - 240.0 && tm.Y <= blkExt.MaxPoint.Y + 120.0;
                        if (nearAnchor || insideCalloutZone)
                        {
                            if (clusterIds.Add(ent.ObjectId))
                            {
                                clusterEnts.Add(ent);
                                clusterAnchors.Add(tm);
                            }
                        }
                    }
                }

                foreach (var ent in frame.ContentEntities)
                {
                    if (ent == null || ent.IsErased || clusterIds.Contains(ent.ObjectId))
                        continue;
                    if (ent is Circle cir && cir.Radius <= 40.0)
                    {
                        if (clusterAnchors.Any(ap => ap.DistanceTo(cir.Center) <= cir.Radius + 25.0))
                        {
                            clusterIds.Add(ent.ObjectId);
                            clusterEnts.Add(ent);
                        }
                    }
                }

                // Tính độ lấn X từ hình chiếu 2D (nằm bên trái khối 3D) xuyên vào khối 3D
                double pushDx = 0.0;
                double bw = blkExt.MaxPoint.X - blkExt.MinPoint.X;
                foreach (var ent in frame.ContentEntities)
                {
                    if (ent == null || ent.IsErased || ent.Bounds == null || clusterIds.Contains(ent.ObjectId))
                        continue;
                    if (ent is BlockReference) continue;
                    if (!modifiedIds.Contains(ent.ObjectId) && ent is not Dimension) continue;

                    Extents3d ee;
                    if (ent is Dimension d)
                    {
                        ee = RevisionMarkingHelper.GetTightDimTextBounds(tr, d);
                        if (TryGetDimAnchorBox(d, out var anc)) ee.AddExtents(anc);
                    }
                    else
                    {
                        ee = ent.GeometricExtents;
                    }

                    if (ee.MaxPoint.Y < blkExt.MinPoint.Y - 20.0 || ee.MinPoint.Y > blkExt.MaxPoint.Y + 20.0)
                        continue;
                    if (ee.MinPoint.X >= blkExt.MinPoint.X + bw * 0.42)
                        continue;

                    // Chồng lấn đã có sẵn từ bản gốc (vd kích thước của chính hình chiếu nằm trên khối) không phải do lần
                    // sửa gây ra: chỉ đẩy phần chồng lấn MỚI phát sinh.
                    double? preMaxX = null;
                    double blkShiftX = 0.0;
                    if (initialExtents != null && initialExtents.TryGetValue(ent.ObjectId, out var preEe))
                        preMaxX = preEe.MaxPoint.X;
                    if (initialExtents != null && initialExtents.TryGetValue(blk.ObjectId, out var preBlk))
                        blkShiftX = blkExt.MinPoint.X - preBlk.MinPoint.X;
                    foreach (var sb in subBoxes)
                    {
                        if (ee.MaxPoint.Y < sb.MinPoint.Y - 12.0 || ee.MinPoint.Y > sb.MaxPoint.Y + 12.0)
                            continue;
                        double overlapNeed = (ee.MaxPoint.X + desiredGap) - sb.MinPoint.X;
                        if (preMaxX.HasValue)
                        {
                            double needBefore = (preMaxX.Value + desiredGap) - (sb.MinPoint.X - blkShiftX);
                            if (needBefore > 0.0) overlapNeed -= needBefore;
                        }
                        if (overlapNeed > pushDx) pushDx = overlapNeed;
                    }
                }

                if (pushDx > 4.0)
                {
                    TranslateEntitiesRigidly(tr, clusterEnts, new Vector3d(pushDx, 0, 0));
                }
                foreach (var cid in clusterIds) passAHandledIds.Add(cid);
            }

            // Pass B: Các hình chiếu phụ / khối 3D đã explode (gồm các Line, Dimension, Leader, Text rời không biến dạng) nằm bên phải
            var modItems = new List<(Entity Ent, Extents3d Ext)>();
            var unmodItems = new List<(Entity Ent, Extents3d Ext)>();
            foreach (var ent in frame.ContentEntities)
            {
                if (ent == null || ent.IsErased || ent.Bounds == null || passAHandledIds.Contains(ent.ObjectId))
                    continue;
                if (ent is BlockReference) continue;

                Extents3d ee;
                if (ent is Dimension d)
                {
                    ee = RevisionMarkingHelper.GetTightDimTextBounds(tr, d);
                    if (TryGetDimAnchorBox(d, out var anc)) ee.AddExtents(anc);
                }
                else
                {
                    ee = ent.GeometricExtents;
                }

                double ew = ee.MaxPoint.X - ee.MinPoint.X;
                double eh = ee.MaxPoint.Y - ee.MinPoint.Y;
                if (ew > innerW * 0.72 || eh > (frame.InnerExt.MaxPoint.Y - frame.InnerExt.MinPoint.Y) * 0.72)
                    continue;

                if (modifiedIds.Contains(ent.ObjectId))
                    modItems.Add((ent, ee));
                else
                    unmodItems.Add((ent, ee));
            }

            if (modItems.Count == 0 || unmodItems.Count < 4) return;

            const double clusterGap = 42.0;
            var visited = new bool[unmodItems.Count];
            var rightClusters = new List<(List<int> Indices, Extents3d Box)>();
            for (int i = 0; i < unmodItems.Count; i++)
            {
                if (visited[i]) continue;
                visited[i] = true;
                var comp = new List<int> { i };
                var queue = new Queue<int>();
                queue.Enqueue(i);
                var box = unmodItems[i].Ext;

                while (queue.Count > 0)
                {
                    int cur = queue.Dequeue();
                    var ce = unmodItems[cur].Ext;
                    for (int j = 0; j < unmodItems.Count; j++)
                    {
                        if (visited[j]) continue;
                        var je = unmodItems[j].Ext;
                        if (ce.MaxPoint.X >= je.MinPoint.X - clusterGap && je.MaxPoint.X >= ce.MinPoint.X - clusterGap &&
                            ce.MaxPoint.Y >= je.MinPoint.Y - clusterGap && je.MaxPoint.Y >= ce.MinPoint.Y - clusterGap)
                        {
                            visited[j] = true;
                            comp.Add(j);
                            queue.Enqueue(j);
                            box.AddExtents(je);
                        }
                    }
                }
                rightClusters.Add((comp, box));
            }

            var passBHandledIds = new HashSet<ObjectId>();
            foreach (var (comp, box) in rightClusters.OrderBy(c => c.Box.MinPoint.X))
            {
                int sigCurveCount = 0;
                bool hasClosedSectionPoly = false;
                foreach (int idx in comp)
                {
                    var ue = unmodItems[idx].Ent;
                    if (ue is Polyline pl && pl.Length >= 15.0)
                    {
                        sigCurveCount++;
                        if (pl.Closed && pl.NumberOfVertices >= 3) hasClosedSectionPoly = true;
                    }
                    else if (ue is Line ln && ln.Length >= 15.0)
                    {
                        sigCurveCount++;
                    }
                    else if (ue is Arc ar && ar.Length >= 15.0)
                    {
                        sigCurveCount++;
                    }
                }

                double cw = box.MaxPoint.X - box.MinPoint.X;
                double ch = box.MaxPoint.Y - box.MinPoint.Y;
                bool isLargeRightSubView = comp.Count >= 4 && sigCurveCount >= 3 && cw >= 75.0 && ch >= 55.0;
                bool isCompactRightSection = comp.Count >= 4 && sigCurveCount >= 2 && hasClosedSectionPoly && cw >= 16.0 && cw <= 140.0 && ch >= 16.0 && ch <= 140.0;
                if (!isLargeRightSubView && !isCompactRightSection) continue;

                double bandMinX = double.MaxValue, bandMaxX = double.MinValue;
                int bandModCount = 0;
                foreach (var (mEnt, me) in modItems)
                {
                    if (isCompactRightSection && mEnt is not Curve) continue;
                    if (me.MaxPoint.Y < box.MinPoint.Y - 20.0 || me.MinPoint.Y > box.MaxPoint.Y + 20.0)
                        continue;
                    bandModCount++;
                    if (me.MinPoint.X < bandMinX) bandMinX = me.MinPoint.X;
                    if (me.MaxPoint.X > bandMaxX) bandMaxX = me.MaxPoint.X;
                }
                if (bandModCount == 0 || bandMaxX <= bandMinX + 50.0) continue;

                double cMidX = (box.MinPoint.X + box.MaxPoint.X) * 0.5;
                double bandSpanX = bandMaxX - bandMinX;
                double bandMidX = (bandMinX + bandMaxX) * 0.5;
                if (isCompactRightSection)
                {
                    if (cMidX <= bandMidX || box.MinPoint.X < bandMinX + bandSpanX * 0.72)
                        continue;
                }
                else if (cMidX <= bandMidX ||
                    box.MaxPoint.X < bandMaxX - 35.0 ||
                    box.MinPoint.X < bandMinX + bandSpanX * 0.40)
                {
                    continue;
                }

                double pushDx = 0.0;
                foreach (var (mEnt, me) in modItems)
                {
                    if (isCompactRightSection && mEnt is not Curve) continue;
                    if (me.MaxPoint.Y < box.MinPoint.Y - 12.0 || me.MinPoint.Y > box.MaxPoint.Y + 12.0)
                        continue;
                    if (me.MinPoint.X >= (isCompactRightSection ? box.MinPoint.X - 30.0 : box.MinPoint.X - Math.Clamp(cw * 0.30, 35.0, 120.0)))
                        continue;

                    // Phần chồng lấn đã có từ bản gốc không phải do lần sửa: nửa đứng yên của CHÍNH hình chiếu đang sửa (sửa nửa
                    // trái khung 1038) luôn "chồng" lên nửa trái, đẩy nó sang phải 208 mm là xé đôi hình chiếu.
                    double? mPreMaxX = initialExtents != null && initialExtents.TryGetValue(mEnt.ObjectId, out var mPre)
                        ? mPre.MaxPoint.X : (double?)null;
                    if (isCompactRightSection)
                    {
                        double needSec = (me.MaxPoint.X + desiredGap) - box.MinPoint.X;
                        if (mPreMaxX.HasValue) needSec -= Math.Max(0.0, (mPreMaxX.Value + desiredGap) - box.MinPoint.X);
                        if (needSec > pushDx) pushDx = needSec;
                        continue;
                    }

                    foreach (int idx in comp)
                    {
                        var ue = unmodItems[idx].Ext;
                        if (me.MaxPoint.Y < ue.MinPoint.Y - 10.0 || me.MinPoint.Y > ue.MaxPoint.Y + 10.0)
                            continue;
                        double need = (me.MaxPoint.X + desiredGap) - ue.MinPoint.X;
                        if (mPreMaxX.HasValue)
                        {
                            double uePreMin = initialExtents!.TryGetValue(unmodItems[idx].Ent.ObjectId, out var uPre)
                                ? uPre.MinPoint.X : ue.MinPoint.X;
                            need -= Math.Max(0.0, (mPreMaxX.Value + desiredGap) - uePreMin);
                        }
                        if (need > pushDx) pushDx = need;
                    }
                }

                if (pushDx <= 4.0) continue;

                var moveEnts = new List<Entity>();
                foreach (int idx in comp)
                {
                    var ent = unmodItems[idx].Ent;
                    if (passBHandledIds.Add(ent.ObjectId)) moveEnts.Add(ent);
                }
                // Kéo theo nhãn chú thích rời sát phía trên/dưới cụm (vd "Cắt line", "Chiếu line")
                for (int j = 0; j < unmodItems.Count; j++)
                {
                    var (uEnt, ue) = unmodItems[j];
                    if (passBHandledIds.Contains(uEnt.ObjectId)) continue;
                    if (uEnt is not DBText && uEnt is not MText) continue;
                    Point3d um = MidPt(ue);
                    if (um.X >= box.MinPoint.X - 15.0 && um.X <= box.MaxPoint.X + 45.0 &&
                        um.Y >= box.MinPoint.Y - 145.0 && um.Y <= box.MaxPoint.Y + 145.0)
                    {
                        if (passBHandledIds.Add(uEnt.ObjectId)) moveEnts.Add(uEnt);
                    }
                }
                TranslateEntitiesRigidly(tr, moveEnts, new Vector3d(pushDx, 0, 0));
            }
        }

        private static List<SheetFrameInfo> DiscoverSheetFrames(
            Transaction tr,
            List<(Entity Ent, Extents3d Ext)> allEnts)
        {
            var rawRects = new List<(Entity Ent, Extents3d Ext, bool IsBlock)>();
            var textCenters = new List<Point3d>();
            var dimCenters = new List<Point3d>();

            foreach (var (ent, ext) in allEnts)
            {
                if (ent is DBText || ent is MText)
                {
                    textCenters.Add(MidPt(ext));
                    continue;
                }
                if (ent is Dimension)
                {
                    dimCenters.Add(MidPt(ext));
                    continue;
                }
                double w = ext.MaxPoint.X - ext.MinPoint.X;
                double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (w < 280.0 || h < 200.0 || w > 12000.0 || h > 9000.0) continue;

                if (ent is Polyline pl && pl.Closed && pl.NumberOfVertices >= 4 && pl.NumberOfVertices <= 10)
                {
                    rawRects.Add((pl, ext, false));
                }
                else if (ent is BlockReference blk && w >= 350.0 && h >= 240.0 &&
                         tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                         !btr.IsFromExternalReference && !btr.IsLayout &&
                         IsLikelyBorderBlock(tr, blk, btr, w, h))
                {
                    rawRects.Add((blk, ext, true));
                }
            }

            if (rawRects.Count == 0) return new List<SheetFrameInfo>();

            // Chỉ giữ các khung chứa nội dung bản vẽ (text / dimension) để không nhầm tấm phôi tôn trống
            var validRects = rawRects.Where(r =>
            {
                int tc = textCenters.Count(p => IsInside(p, r.Ext, 5.0));
                int dc = dimCenters.Count(p => IsInside(p, r.Ext, 5.0));
                return tc >= 2 || (tc >= 1 && dc >= 1) || dc >= 2;
            }).ToList();
            if (validRects.Count == 0) return new List<SheetFrameInfo>();

            // Sắp xếp từ lớn đến nhỏ, gom nhóm Polyline + BlockReference trùng lặp thành 1 SheetFrameInfo duy nhất
            validRects.Sort((a, b) =>
            {
                double areaA = (a.Ext.MaxPoint.X - a.Ext.MinPoint.X) * (a.Ext.MaxPoint.Y - a.Ext.MinPoint.Y);
                double areaB = (b.Ext.MaxPoint.X - b.Ext.MinPoint.X) * (b.Ext.MaxPoint.Y - b.Ext.MinPoint.Y);
                return areaB.CompareTo(areaA);
            });

            var frames = new List<SheetFrameInfo>();
            foreach (var r in validRects)
            {
                double rw = r.Ext.MaxPoint.X - r.Ext.MinPoint.X;
                double rh = r.Ext.MaxPoint.Y - r.Ext.MinPoint.Y;
                double rArea = rw * rh;

                SheetFrameInfo? host = frames.FirstOrDefault(f =>
                    f.OuterExt.MinPoint.X <= r.Ext.MinPoint.X + 20.0 &&
                    f.OuterExt.MaxPoint.X >= r.Ext.MaxPoint.X - 20.0 &&
                    f.OuterExt.MinPoint.Y <= r.Ext.MinPoint.Y + 20.0 &&
                    f.OuterExt.MaxPoint.Y >= r.Ext.MaxPoint.Y - 20.0);

                if (host == null && r.IsBlock && rArea > 1.0)
                {
                    host = frames.FirstOrDefault(f =>
                    {
                        double ixMin = Math.Max(f.OuterExt.MinPoint.X, r.Ext.MinPoint.X);
                        double ixMax = Math.Min(f.OuterExt.MaxPoint.X, r.Ext.MaxPoint.X);
                        double iyMin = Math.Max(f.OuterExt.MinPoint.Y, r.Ext.MinPoint.Y);
                        double iyMax = Math.Min(f.OuterExt.MaxPoint.Y, r.Ext.MaxPoint.Y);
                        if (ixMax <= ixMin || iyMax <= iyMin) return false;
                        double interArea = (ixMax - ixMin) * (iyMax - iyMin);
                        return interArea >= rArea * 0.45;
                    });
                }

                if (host == null)
                {
                    host = new SheetFrameInfo
                    {
                        OuterExt = r.Ext,
                        InnerExt = r.Ext
                    };
                    if (r.Ent is Polyline pl) host.BorderPolylines.Add(pl);
                    else if (r.Ent is BlockReference blk) host.BorderBlocks.Add(blk);
                    frames.Add(host);
                }
                else
                {
                    double hw = host.OuterExt.MaxPoint.X - host.OuterExt.MinPoint.X;
                    double hh = host.OuterExt.MaxPoint.Y - host.OuterExt.MinPoint.Y;
                    if (rw >= hw * 0.78 && rh >= hh * 0.78)
                    {
                        if (r.Ent is Polyline pl) host.BorderPolylines.Add(pl);
                        else if (r.Ent is BlockReference blk) host.BorderBlocks.Add(blk);
                        if (rArea < (host.InnerExt.MaxPoint.X - host.InnerExt.MinPoint.X) * (host.InnerExt.MaxPoint.Y - host.InnerExt.MinPoint.Y))
                        {
                            host.InnerExt = r.Ext;
                        }
                    }
                }
            }

            // Tinh chỉnh InnerExt từ polyline viền trong nằm bên trong BorderBlock
            foreach (var f in frames)
            {
                double outerW = f.OuterExt.MaxPoint.X - f.OuterExt.MinPoint.X;
                double outerH = f.OuterExt.MaxPoint.Y - f.OuterExt.MinPoint.Y;
                foreach (var blk in f.BorderBlocks)
                {
                    if (tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is not BlockTableRecord btr) continue;
                    double sx = Math.Abs(blk.ScaleFactors.X);
                    double sy = Math.Abs(blk.ScaleFactors.Y);
                    foreach (ObjectId sid in btr)
                    {
                        if (tr.GetObject(sid, OpenMode.ForRead) is Polyline subPl && subPl.Bounds != null)
                        {
                            var se = subPl.GeometricExtents;
                            double sw = (se.MaxPoint.X - se.MinPoint.X) * sx;
                            double sh = (se.MaxPoint.Y - se.MinPoint.Y) * sy;
                            if (sw >= outerW * 0.72 && sh >= outerH * 0.72)
                            {
                                Point3d wMin = se.MinPoint.TransformBy(blk.BlockTransform);
                                Point3d wMax = se.MaxPoint.TransformBy(blk.BlockTransform);
                                var candidate = new Extents3d(
                                    new Point3d(Math.Min(wMin.X, wMax.X), Math.Min(wMin.Y, wMax.Y), 0),
                                    new Point3d(Math.Max(wMin.X, wMax.X), Math.Max(wMin.Y, wMax.Y), 0));
                                double candArea = (candidate.MaxPoint.X - candidate.MinPoint.X) * (candidate.MaxPoint.Y - candidate.MinPoint.Y);
                                double curInnerArea = (f.InnerExt.MaxPoint.X - f.InnerExt.MinPoint.X) * (f.InnerExt.MaxPoint.Y - f.InnerExt.MinPoint.Y);
                                if (candArea < curInnerArea)
                                {
                                    f.InnerExt = candidate;
                                }
                            }
                        }
                    }
                }
            }

            return frames;
        }

        private static bool IsLikelyBorderBlock(
            Transaction tr,
            BlockReference blk,
            BlockTableRecord btr,
            double blkW,
            double blkH)
        {
            if (blk.AttributeCollection.Count >= 3) return true;

            double sx = Math.Max(1e-6, Math.Abs(blk.ScaleFactors.X));
            double sy = Math.Max(1e-6, Math.Abs(blk.ScaleFactors.Y));
            int hBorderLines = 0;
            int vBorderLines = 0;

            foreach (ObjectId sid in btr)
            {
                if (sid.IsErased) continue;
                if (tr.GetObject(sid, OpenMode.ForRead) is not Entity subEnt || subEnt.Bounds == null)
                    continue;

                if (subEnt is Polyline pl && pl.Closed && pl.NumberOfVertices >= 4 && pl.NumberOfVertices <= 10)
                {
                    var pe = pl.GeometricExtents;
                    double pw = (pe.MaxPoint.X - pe.MinPoint.X) * sx;
                    double ph = (pe.MaxPoint.Y - pe.MinPoint.Y) * sy;
                    if (pw >= blkW * 0.68 && ph >= blkH * 0.68)
                        return true;
                }
                else if (subEnt is Line ln)
                {
                    double dx = Math.Abs(ln.EndPoint.X - ln.StartPoint.X) * sx;
                    double dy = Math.Abs(ln.EndPoint.Y - ln.StartPoint.Y) * sy;
                    if (dy <= Math.Max(2.0, blkH * 0.005) && dx >= blkW * 0.72)
                        hBorderLines++;
                    else if (dx <= Math.Max(2.0, blkW * 0.005) && dy >= blkH * 0.72)
                        vBorderLines++;
                }
            }

            return hBorderLines >= 2 && vBorderLines >= 2;
        }

        private static void ComputeFrameMetadataAndClaimStrict(
            Transaction tr,
            SheetFrameInfo frame,
            List<(Entity Ent, Extents3d Ext)> allEnts,
            HashSet<ObjectId> modifiedIds,
            HashSet<ObjectId> claimedIds)
        {
            foreach (var p in frame.BorderPolylines) claimedIds.Add(p.ObjectId);
            foreach (var b in frame.BorderBlocks) claimedIds.Add(b.ObjectId);

            double innerMinX = frame.InnerExt.MinPoint.X;
            double innerMaxX = frame.InnerExt.MaxPoint.X;
            double innerMinY = frame.InnerExt.MinPoint.Y;
            double innerMaxY = frame.InnerExt.MaxPoint.Y;
            double innerW = Math.Max(100.0, innerMaxX - innerMinX);
            double innerH = Math.Max(100.0, innerMaxY - innerMinY);

            double titleSearchTop = innerMinY + innerH * 0.23;
            double titleFloorY = innerMinY + innerH * 0.145;
            bool foundDividerLine = false;
            double minSheetDimY = double.MaxValue;

            var revHdrXs = new List<double>();
            var revHdrYs = new List<double>();
            var revHdrHs = new List<double>();
            var bomHdrXs = new List<double>();
            var bomHdrYs = new List<double>();
            var bomHdrMaxXs = new List<double>();
            var candidateNotes = new List<double>();

            foreach (var (ent, ext) in allEnts)
            {
                if (claimedIds.Contains(ent.ObjectId)) continue;
                Point3d mid = MidPt(ext);
                if (!IsInside(mid, frame.OuterExt, 12.0)) continue;

                if (ent is Dimension && ext.MinPoint.Y > innerMinY + 2.0)
                {
                    if (ext.MinPoint.Y < minSheetDimY) minSheetDimY = ext.MinPoint.Y;
                }
                else if (ent is Line ln && Math.Abs(ln.StartPoint.Y - ln.EndPoint.Y) < 1.5)
                {
                    double y = ln.StartPoint.Y;
                    double len = Math.Abs(ln.EndPoint.X - ln.StartPoint.X);
                    if (y > innerMinY + 5.0 && y <= titleSearchTop && len >= innerW * 0.22)
                    {
                        if (!foundDividerLine || y > titleFloorY) titleFloorY = y;
                        foundDividerLine = true;
                    }
                }
                else if (ent is Polyline subPl && subPl.NumberOfVertices >= 4)
                {
                    double pw = ext.MaxPoint.X - ext.MinPoint.X;
                    double ph = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (pw >= innerW * 0.22 && ph <= innerH * 0.22 &&
                        ext.MinPoint.Y >= innerMinY - 1.5 && ext.MaxPoint.Y <= titleSearchTop)
                    {
                        if (!foundDividerLine || ext.MaxPoint.Y > titleFloorY) titleFloorY = ext.MaxPoint.Y;
                        foundDividerLine = true;
                    }
                }
                else if (ent is DBText || ent is MText)
                {
                    string raw = ent is DBText dt ? dt.TextString : ((MText)ent).Text;
                    string low = raw.ToLowerInvariant();
                    if (mid.Y >= innerMinY + innerH * 0.65 &&
                        (low.Contains("nội dung chỉnh sửa") || low.Contains("noi dung chinh sua") ||
                         low.Contains("người sửa") || low.Contains("ngày sửa") || low.Contains("revision")))
                    {
                        revHdrXs.Add(ext.MinPoint.X);
                        revHdrYs.Add(ext.MinPoint.Y);
                        revHdrHs.Add(Math.Max(2.0, ext.MaxPoint.Y - ext.MinPoint.Y));
                    }
                    else if (mid.Y >= innerMinY + innerH * 0.55 && mid.X <= innerMinX + innerW * 0.68 &&
                             (low.Contains("tên chi tiết") || low.Contains("ten chi tiet") ||
                              low.Contains("vật liệu") || low.Contains("vat lieu") ||
                              low.Contains("số lượng") || low.Contains("mã vật tư") || low.Contains("quy cách")))
                    {
                        bomHdrXs.Add(ext.MinPoint.X);
                        bomHdrYs.Add(ext.MinPoint.Y);
                        bomHdrMaxXs.Add(ext.MaxPoint.X);
                    }
                    else if (mid.Y <= innerMinY + innerH * 0.19 &&
                             (low.Contains("tên sản phẩm") || low.Contains("ten san pham") ||
                              low.Contains("yckt") || low.Contains("lưu ý")))
                    {
                        candidateNotes.Add(ext.MaxPoint.Y);
                    }
                }
            }

            // Chỉ nâng TitleCutoffY theo text chú thích nếu nó nằm gọn trong vùng khung tên (không đẩy vọt lên vùng hình chiếu)
            foreach (double noteTopY in candidateNotes)
            {
                if (!foundDividerLine || noteTopY <= titleFloorY + 25.0)
                {
                    if (noteTopY + 4.0 > titleFloorY) titleFloorY = noteTopY + 4.0;
                }
            }
            if (!foundDividerLine && candidateNotes.Count == 0)
            {
                // Không có vạch chia/chú thích khung tên dưới đáy -> không cắt xén 14.5% đáy ModelSpace
                frame.TitleCutoffY = innerMinY + Math.Min(18.0, Math.Min(innerW, innerH) * 0.02);
            }
            else
            {
                frame.TitleCutoffY = Math.Min(titleSearchTop + 10.0, titleFloorY);
                if (minSheetDimY < double.MaxValue)
                {
                    frame.TitleCutoffY = Math.Min(frame.TitleCutoffY, minSheetDimY - 2.0);
                }
            }

            if (revHdrXs.Count > 0 && revHdrYs.Count > 0)
            {
                double revMinX = revHdrXs.Min() - Math.Clamp(innerW * 0.008, 4.0, 22.0);
                double avgHdrH = revHdrHs.Count > 0 ? revHdrHs.Average() : Math.Clamp(innerH * 0.010, 3.0, 18.0);
                // Bao phủ gọn vùng bảng header + 1..2 dòng lịch sử sửa đổi thực tế, không trùm xuống vùng bản vẽ bên dưới
                double revDropY = Math.Clamp(avgHdrH * 3.8, innerH * 0.018, innerH * 0.036);
                double revMinY = revHdrYs.Min() - revDropY;

                // Nếu trong góc trên phải đã có các đường kẻ bảng thực tế -> dùng minX/minY chính xác của lưới bảng
                foreach (var (ent, ext) in allEnts)
                {
                    if (claimedIds.Contains(ent.ObjectId)) continue;
                    if (ent is not Line && ent is not Polyline) continue;
                    bool isRedRev = ent.ColorIndex == 1;
                    if (ext.MaxPoint.X <= innerMaxX + 5.0 &&
                        ext.MinPoint.X >= revHdrXs.Min() - Math.Clamp(innerW * 0.04, 15.0, 140.0) &&
                        ext.MinPoint.Y >= revHdrYs.Min() - revDropY * 1.45 &&
                        ext.MaxPoint.Y <= innerMaxY + 5.0 &&
                        (isRedRev || ext.MaxPoint.Y >= revHdrYs.Min() - 2.0))
                    {
                        revMinX = Math.Min(revMinX, ext.MinPoint.X - Math.Clamp(innerW * 0.004, 2.0, 10.0));
                        revMinY = Math.Min(revMinY, ext.MinPoint.Y - Math.Clamp(innerH * 0.004, 2.0, 10.0));
                    }
                }

                frame.RevTableBox = new Extents3d(
                    new Point3d(revMinX, revMinY, 0),
                    new Point3d(innerMaxX, innerMaxY, 0));
            }

            // Phát hiện bảng BOM vẽ bằng Line + Text ở góc trên trái (khi sheet không dùng ACAD_TABLE)
            if (bomHdrXs.Count > 0 && bomHdrYs.Count > 0)
            {
                double bMinX = innerMinX;
                double bMaxX = Math.Min(innerMinX + innerW * 0.68, bomHdrMaxXs.Max() + innerW * 0.25);
                double bMaxY = innerMaxY;
                double bMinY = bomHdrYs.Min() - Math.Clamp(innerH * 0.02, 12.0, 45.0);

                foreach (var (ent, ext) in allEnts)
                {
                    if (claimedIds.Contains(ent.ObjectId) || ent is not Line) continue;
                    if (ext.MinPoint.X >= innerMinX - 10.0 && ext.MaxPoint.X <= innerMinX + innerW * 0.72 &&
                        ext.MaxPoint.Y <= innerMaxY + 5.0 && ext.MinPoint.Y >= bomHdrYs.Min() - innerH * 0.25 &&
                        (ext.MaxPoint.X - ext.MinPoint.X) >= innerW * 0.18)
                    {
                        if (ext.MinPoint.X < bMinX) bMinX = ext.MinPoint.X;
                        if (ext.MaxPoint.X > bMaxX) bMaxX = ext.MaxPoint.X;
                    }
                }

                // Quét liên tục các đường ngang thuộc lưới bảng BOM từ trên xuống dưới theo bMinX..bMaxX
                var rowYs = new List<double>();
                foreach (var (ent, ext) in allEnts)
                {
                    if (claimedIds.Contains(ent.ObjectId) || ent is not Line ln) continue;
                    if (Math.Abs(ln.StartPoint.Y - ln.EndPoint.Y) > 1.5) continue;
                    if (ext.MinPoint.X >= bMinX - 20.0 && ext.MaxPoint.X <= bMaxX + 20.0 &&
                        ext.MaxPoint.Y <= innerMaxY + 5.0 && ext.MinPoint.Y >= innerMinY + innerH * 0.45 &&
                        (ext.MaxPoint.X - ext.MinPoint.X) >= (bMaxX - bMinX) * 0.35)
                    {
                        rowYs.Add(ln.StartPoint.Y);
                    }
                }
                rowYs.Sort((a, b) => b.CompareTo(a));
                if (rowYs.Count >= 2)
                {
                    double maxGap = Math.Clamp(innerH * 0.05, 45.0, 120.0);
                    double lastY = rowYs[0];
                    for (int ri = 1; ri < rowYs.Count; ri++)
                    {
                        if (lastY - rowYs[ri] > maxGap) break;
                        lastY = rowYs[ri];
                    }
                    bMinY = Math.Min(bMinY, lastY);
                }

                frame.BomTableBoxes.Add(new Extents3d(
                    new Point3d(bMinX, bMinY, 0),
                    new Point3d(bMaxX, bMaxY, 0)));
            }

            double wallTol = Math.Min(18.0, Math.Min(innerW, innerH) * 0.02);
            foreach (var (ent, ext) in allEnts)
            {
                if (claimedIds.Contains(ent.ObjectId)) continue;
                Point3d mid = MidPt(ext);
                if (!IsInside(mid, frame.OuterExt, 12.0)) continue;

                claimedIds.Add(ent.ObjectId);

                bool onOuterBorder = (ext.MaxPoint.X - ext.MinPoint.X >= innerW * 0.85 &&
                                      (Math.Abs(mid.Y - innerMinY) <= wallTol || Math.Abs(mid.Y - innerMaxY) <= wallTol)) ||
                                     (ext.MaxPoint.Y - ext.MinPoint.Y >= innerH * 0.85 &&
                                      (Math.Abs(mid.X - innerMinX) <= wallTol || Math.Abs(mid.X - innerMaxX) <= wallTol));
                bool isFullSpanDivider = (ent is Line) &&
                                         ((ext.MaxPoint.Y - ext.MinPoint.Y >= innerH * 0.92 &&
                                           ext.MaxPoint.X - ext.MinPoint.X <= wallTol &&
                                           Math.Abs(ext.MinPoint.Y - innerMinY) <= wallTol * 1.5 &&
                                           Math.Abs(ext.MaxPoint.Y - innerMaxY) <= wallTol * 1.5) ||
                                          (ext.MaxPoint.X - ext.MinPoint.X >= innerW * 0.92 &&
                                           ext.MaxPoint.Y - ext.MinPoint.Y <= wallTol &&
                                           Math.Abs(ext.MinPoint.X - innerMinX) <= wallTol * 1.5 &&
                                           Math.Abs(ext.MaxPoint.X - innerMaxX) <= wallTol * 1.5));
                if (onOuterBorder || isFullSpanDivider)
                {
                    frame.LooseBorderLines.Add(ent);
                    continue;
                }

                bool isTableOrNoteInCorner = ent is Table || ent is DBText || ent is MText;
                bool inBottomTitle = ent is not Dimension &&
                                     ext.MaxPoint.Y <= frame.TitleCutoffY + 2.0 &&
                                     (isTableOrNoteInCorner || !modifiedIds.Contains(ent.ObjectId));
                bool inRevBox = frame.RevTableBox.HasValue &&
                                ext.MinPoint.X >= frame.RevTableBox.Value.MinPoint.X - 5.0 &&
                                ext.MinPoint.Y >= frame.RevTableBox.Value.MinPoint.Y - 5.0;
                bool isTable = ent is Table;
                bool isUpperTable = isTable && mid.Y >= innerMinY + innerH * 0.45 && !inRevBox;
                bool inDrawnBom = frame.BomTableBoxes.Any(bb =>
                    (ent is Line || ent is Polyline || ent is DBText || ent is MText) &&
                    ext.MinPoint.X >= bb.MinPoint.X - 8.0 && ext.MaxPoint.X <= bb.MaxPoint.X + 8.0 &&
                    ext.MinPoint.Y >= bb.MinPoint.Y - 5.0 && ext.MaxPoint.Y <= bb.MaxPoint.Y + 5.0);

                if (isUpperTable)
                {
                    frame.BomTableBoxes.Add(ext);
                    frame.BomTableEntityIds.Add(ent.ObjectId);
                }
                else if (inDrawnBom)
                {
                    frame.BomTableEntityIds.Add(ent.ObjectId);
                }

                bool isOverflowingUntouchedNote = !modifiedIds.Contains(ent.ObjectId) &&
                                                  (ent is DBText || ent is MText) &&
                                                  (ext.MaxPoint.X > frame.OuterExt.MaxPoint.X + 5.0 ||
                                                   ext.MinPoint.X < frame.OuterExt.MinPoint.X - 5.0);

                if (inBottomTitle || inRevBox || isTable || inDrawnBom || isOverflowingUntouchedNote)
                {
                    frame.CornerUiEntities.Add(ent);
                }
                else
                {
                    frame.ContentEntities.Add(ent);
                }
            }

            // Nếu đường nét hình học nào tạm rơi vào CornerUiEntities (do đáy view sát khung) nhưng chạm/liền kề với ContentEntities -> đưa lại vào ContentEntities
            if (frame.CornerUiEntities.Count > 0 && frame.ContentEntities.Count > 0)
            {
                var contentBoxes = new List<Extents3d>();
                foreach (var ce in frame.ContentEntities)
                {
                    if (ce != null && !ce.IsErased && ce.Bounds != null) contentBoxes.Add(ce.GeometricExtents);
                }
                bool addedAny = true;
                while (addedAny)
                {
                    addedAny = false;
                    for (int ci = frame.CornerUiEntities.Count - 1; ci >= 0; ci--)
                    {
                        var cand = frame.CornerUiEntities[ci];
                        if (cand == null || cand.IsErased || cand.Bounds == null) continue;
                        if (cand is Table || cand is DBText || cand is MText) continue;
                        var ceExt = cand.GeometricExtents;
                        bool touches = contentBoxes.Any(cb =>
                            ceExt.MaxPoint.X >= cb.MinPoint.X - 6.0 && ceExt.MinPoint.X <= cb.MaxPoint.X + 6.0 &&
                            ceExt.MaxPoint.Y >= cb.MinPoint.Y - 6.0 && ceExt.MinPoint.Y <= cb.MaxPoint.Y + 6.0);
                        if (touches)
                        {
                            frame.CornerUiEntities.RemoveAt(ci);
                            frame.ContentEntities.Add(cand);
                            contentBoxes.Add(ceExt);
                            addedAny = true;
                        }
                    }
                }
            }
        }

        private static void AssignOverhangingEntitiesToNearestFrame(
            Transaction tr,
            List<SheetFrameInfo> frames,
            List<(Entity Ent, Extents3d Ext)> allEnts,
            HashSet<ObjectId> modifiedIds,
            HashSet<ObjectId> claimedIds)
        {
            var strictContentExt = new Dictionary<SheetFrameInfo, Extents3d?>();
            foreach (var f in frames)
            {
                strictContentExt[f] = ComputeEntityGroupExtents(tr, f.ContentEntities, null);
            }

            foreach (var (ent, ext) in allEnts)
            {
                if (claimedIds.Contains(ent.ObjectId) || !modifiedIds.Contains(ent.ObjectId))
                    continue;

                Point3d mid = MidPt(ext);
                double bw = ext.MaxPoint.X - ext.MinPoint.X;
                double bh = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (bw > 4500.0 || bh > 3500.0) continue;

                SheetFrameInfo? bestFrame = null;
                double bestDist = double.MaxValue;
                foreach (var f in frames)
                {
                    if (mid.Y < f.OuterExt.MinPoint.Y - 350.0 || mid.Y > f.OuterExt.MaxPoint.Y + 350.0)
                        continue;

                    Extents3d refBox = strictContentExt[f] ?? f.InnerExt;
                    double dx = Math.Max(0.0, Math.Max(refBox.MinPoint.X - mid.X, mid.X - refBox.MaxPoint.X));
                    double dy = Math.Max(0.0, Math.Max(refBox.MinPoint.Y - mid.Y, mid.Y - refBox.MaxPoint.Y));
                    double d = Math.Sqrt(dx * dx + dy * dy);
                    double maxRange = Math.Max(1200.0, (f.OuterExt.MaxPoint.X - f.OuterExt.MinPoint.X) * 0.45);
                    if (d <= maxRange && d < bestDist)
                    {
                        bestDist = d;
                        bestFrame = f;
                    }
                }

                if (bestFrame != null)
                {
                    claimedIds.Add(ent.ObjectId);
                    bestFrame.ContentEntities.Add(ent);
                }
            }
        }

        private static Extents3d? ComputeEntityGroupExtents(
            Transaction tr,
            List<Entity> entities,
            HashSet<ObjectId>? filterIds)
        {
            bool hasAny = false;
            Extents3d combined = new Extents3d();

            void Include(Extents3d ex)
            {
                if (!hasAny) { combined = ex; hasAny = true; }
                else { combined.AddExtents(ex); }
            }

            foreach (var ent in entities)
            {
                if (ent == null || ent.IsErased) continue;
                if (filterIds != null && !filterIds.Contains(ent.ObjectId)) continue;
                if (ent is Dimension dim)
                {
                    Include(RevisionMarkingHelper.GetTightDimTextBounds(tr, dim));
                    if (dim is RotatedDimension rd)
                    {
                        Include(new Extents3d(rd.XLine1Point, rd.XLine1Point));
                        Include(new Extents3d(rd.XLine2Point, rd.XLine2Point));
                        Include(new Extents3d(rd.DimLinePoint, rd.DimLinePoint));
                    }
                    else if (dim is AlignedDimension ad)
                    {
                        Include(new Extents3d(ad.XLine1Point, ad.XLine1Point));
                        Include(new Extents3d(ad.XLine2Point, ad.XLine2Point));
                        Include(new Extents3d(ad.DimLinePoint, ad.DimLinePoint));
                    }
                    else if (dim.Bounds != null)
                    {
                        Include(dim.GeometricExtents);
                    }
                }
                else if (ent.Bounds != null)
                {
                    Include(GetTightEntityExtents(ent));
                }
            }

            return hasAny ? combined : null;
        }

        private static void TranslateEntitiesRigidly(Transaction tr, IEnumerable<Entity> entities, Vector3d delta)
        {
            if (delta.Length < 1e-4) return;
            Matrix3d disp = Matrix3d.Displacement(delta);
            var seen = new HashSet<ObjectId>();
            foreach (var ent in entities)
            {
                if (ent == null || ent.IsErased || !seen.Add(ent.ObjectId)) continue;
                try
                {
                    if (!ent.IsWriteEnabled) ent.UpgradeOpen();
                    if (ent is Dimension dim)
                    {
                        DimensionAnchorBinder.DetachDimAssocReactors(tr, dim);
                        ent.TransformBy(disp);
                        dim.RecordGraphicsModified(true);
                        dim.RecomputeDimensionBlock(true);
                    }
                    else
                    {
                        ent.TransformBy(disp);
                        ent.RecordGraphicsModified(true);
                    }
                }
                catch { }
            }
        }

        private static void ExpandSheetFrameGeometry(
            Database db,
            Transaction tr,
            SheetFrameInfo frame,
            double expandX,
            double expandY)
        {
            double innerW = Math.Max(100.0, frame.InnerExt.MaxPoint.X - frame.InnerExt.MinPoint.X);
            double innerH = Math.Max(100.0, frame.InnerExt.MaxPoint.Y - frame.InnerExt.MinPoint.Y);
            double cutX = frame.InnerExt.MinPoint.X + innerW * 0.48;
            double cutY = Math.Max(frame.TitleCutoffY + 5.0, frame.InnerExt.MinPoint.Y + innerH * 0.45);

            foreach (var pl in frame.BorderPolylines)
            {
                if (pl.IsErased) continue;
                if (!pl.IsWriteEnabled) pl.UpgradeOpen();
                for (int i = 0; i < pl.NumberOfVertices; i++)
                {
                    Point2d p = pl.GetPoint2dAt(i);
                    double nx = p.X > cutX ? p.X + expandX : p.X;
                    double ny = p.Y > cutY ? p.Y + expandY : p.Y;
                    if (Math.Abs(nx - p.X) > 1e-4 || Math.Abs(ny - p.Y) > 1e-4)
                    {
                        pl.SetPointAt(i, new Point2d(nx, ny));
                    }
                }
                pl.RecordGraphicsModified(true);
            }

            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            foreach (var blk in frame.BorderBlocks)
            {
                if (blk.IsErased) continue;
                if (tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is not BlockTableRecord origBtr ||
                    origBtr.IsFromExternalReference || origBtr.IsLayout)
                    continue;

                BlockTableRecord targetBtr = origBtr;
                var refIds = origBtr.GetBlockReferenceIds(true, false);
                if (refIds.Count > 1)
                {
                    var idsToClone = new ObjectIdCollection();
                    foreach (ObjectId sid in origBtr) idsToClone.Add(sid);
                    if (idsToClone.Count == 0) continue;

                    if (!bt.IsWriteEnabled) bt.UpgradeOpen();
                    var clonedBtr = new BlockTableRecord
                    {
                        Name = $"AI_FRM_{blk.Handle}_{Guid.NewGuid().ToString("N").Substring(0, 6)}",
                        Origin = origBtr.Origin
                    };
                    ObjectId newBtrId = bt.Add(clonedBtr);
                    tr.AddNewlyCreatedDBObject(clonedBtr, true);
                    using var idMap = new IdMapping();
                    db.DeepCloneObjects(idsToClone, newBtrId, idMap, false);

                    if (!blk.IsWriteEnabled) blk.UpgradeOpen();
                    blk.BlockTableRecord = newBtrId;
                    targetBtr = (BlockTableRecord)tr.GetObject(newBtrId, OpenMode.ForWrite);
                }
                else
                {
                    if (!targetBtr.IsWriteEnabled) targetBtr.UpgradeOpen();
                }

                Matrix3d inv = blk.BlockTransform.Inverse();
                Point3d localCutPt = new Point3d(cutX, cutY, 0).TransformBy(inv);
                double lCutX = localCutPt.X;
                double lCutY = localCutPt.Y;
                double sx = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                double sy = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.Y));
                double lExpandX = expandX / sx;
                double lExpandY = expandY / sy;

                Point3d lInnerMin = new Point3d(frame.InnerExt.MinPoint.X, frame.InnerExt.MinPoint.Y, 0).TransformBy(inv);
                Point3d lInnerMax = new Point3d(frame.InnerExt.MaxPoint.X, frame.InnerExt.MaxPoint.Y, 0).TransformBy(inv);
                double oldLocalSpanX = Math.Max(1.0, lInnerMax.X - lInnerMin.X);
                double oldLocalSpanY = Math.Max(1.0, lInnerMax.Y - lInnerMin.Y);

                foreach (ObjectId sid in targetBtr)
                {
                    if (tr.GetObject(sid, OpenMode.ForWrite) is not Entity sub || sub.IsErased) continue;
                    if (sub is Polyline spl)
                    {
                        for (int vi = 0; vi < spl.NumberOfVertices; vi++)
                        {
                            Point2d vp = spl.GetPoint2dAt(vi);
                            double nx = vp.X > lCutX ? vp.X + lExpandX : vp.X;
                            double ny = vp.Y > lCutY ? vp.Y + lExpandY : vp.Y;
                            if (Math.Abs(nx - vp.X) > 1e-4 || Math.Abs(ny - vp.Y) > 1e-4)
                                spl.SetPointAt(vi, new Point2d(nx, ny));
                        }
                        spl.RecordGraphicsModified(true);
                    }
                    else if (sub is Line sln)
                    {
                        bool crossYTop = Math.Abs(sln.StartPoint.Y - sln.EndPoint.Y) < 1e-3 &&
                                         Math.Min(sln.StartPoint.Y, sln.EndPoint.Y) > lCutY;
                        Point3d ns = new Point3d(
                            sln.StartPoint.X > lCutX ? sln.StartPoint.X + lExpandX : sln.StartPoint.X,
                            sln.StartPoint.Y > lCutY ? sln.StartPoint.Y + lExpandY : sln.StartPoint.Y,
                            sln.StartPoint.Z);
                        Point3d ne = new Point3d(
                            sln.EndPoint.X > lCutX ? sln.EndPoint.X + lExpandX : sln.EndPoint.X,
                            sln.EndPoint.Y > lCutY ? sln.EndPoint.Y + lExpandY : sln.EndPoint.Y,
                            sln.EndPoint.Z);
                        if (!crossYTop && Math.Abs(sln.StartPoint.X - sln.EndPoint.X) < 1e-3 &&
                            Math.Abs(sln.EndPoint.Y - sln.StartPoint.Y) < oldLocalSpanY * 0.12 &&
                            sln.StartPoint.X > lInnerMin.X + 0.5 && sln.StartPoint.X < lInnerMax.X - 0.5)
                        {
                            double t = Math.Clamp((sln.StartPoint.X - lInnerMin.X) / oldLocalSpanX, 0.0, 1.0);
                            double scaledX = lInnerMin.X + t * (oldLocalSpanX + lExpandX);
                            ns = new Point3d(scaledX, ns.Y, ns.Z);
                            ne = new Point3d(scaledX, ne.Y, ne.Z);
                        }
                        if (ns.DistanceTo(sln.StartPoint) > 1e-4 || ne.DistanceTo(sln.EndPoint) > 1e-4)
                        {
                            sln.StartPoint = ns;
                            sln.EndPoint = ne;
                            sln.RecordGraphicsModified(true);
                        }
                    }
                    else if (sub is DBText || sub is MText)
                    {
                        var extSub = sub.Bounds.HasValue ? sub.GeometricExtents : new Extents3d();
                        Point3d mSub = MidPt(extSub);
                        double dxSub = 0.0;
                        double dySub = 0.0;

                        bool isZoneXText = Math.Abs(mSub.Y - lInnerMax.Y) <= oldLocalSpanY * 0.06 ||
                                           Math.Abs(mSub.Y - lInnerMin.Y) <= oldLocalSpanY * 0.06;
                        if (isZoneXText && mSub.X > lInnerMin.X + 0.5 && mSub.X < lInnerMax.X - 0.5)
                        {
                            double t = Math.Clamp((mSub.X - lInnerMin.X) / oldLocalSpanX, 0.0, 1.0);
                            dxSub = t * lExpandX;
                        }
                        else if (mSub.X > lCutX)
                        {
                            dxSub = lExpandX;
                        }

                        if (mSub.Y > lCutY)
                        {
                            dySub = lExpandY;
                        }
                        if (Math.Abs(dxSub) > 1e-4 || Math.Abs(dySub) > 1e-4)
                        {
                            sub.TransformBy(Matrix3d.Displacement(new Vector3d(dxSub, dySub, 0)));
                            sub.RecordGraphicsModified(true);
                        }
                    }
                    else if (sub.Bounds != null)
                    {
                        Point3d mSub = MidPt(sub.GeometricExtents);
                        double dxSub = mSub.X > lCutX ? lExpandX : 0.0;
                        double dySub = mSub.Y > lCutY ? lExpandY : 0.0;
                        if (Math.Abs(dxSub) > 1e-4 || Math.Abs(dySub) > 1e-4)
                        {
                            sub.TransformBy(Matrix3d.Displacement(new Vector3d(dxSub, dySub, 0)));
                            sub.RecordGraphicsModified(true);
                        }
                    }
                }
                blk.RecordGraphicsModified(true);
            }

            foreach (var ent in frame.LooseBorderLines.Concat(frame.CornerUiEntities))
            {
                if (ent == null || ent.IsErased || ent.Bounds == null) continue;
                try
                {
                    if (!ent.IsWriteEnabled) ent.UpgradeOpen();
                    var ext = ent.GeometricExtents;
                    Point3d mid = MidPt(ext);

                    if (frame.BomTableEntityIds.Contains(ent.ObjectId))
                    {
                        if (Math.Abs(expandY) > 1e-4)
                        {
                            ent.TransformBy(Matrix3d.Displacement(new Vector3d(0, expandY, 0)));
                            ent.RecordGraphicsModified(true);
                        }
                        continue;
                    }

                    if (ent is Line ln)
                    {
                        Point3d ns = new Point3d(
                            ln.StartPoint.X > cutX ? ln.StartPoint.X + expandX : ln.StartPoint.X,
                            ln.StartPoint.Y > cutY ? ln.StartPoint.Y + expandY : ln.StartPoint.Y,
                            ln.StartPoint.Z);
                        Point3d ne = new Point3d(
                            ln.EndPoint.X > cutX ? ln.EndPoint.X + expandX : ln.EndPoint.X,
                            ln.EndPoint.Y > cutY ? ln.EndPoint.Y + expandY : ln.EndPoint.Y,
                            ln.EndPoint.Z);
                        if (ns.DistanceTo(ln.StartPoint) > 1e-4 || ne.DistanceTo(ln.EndPoint) > 1e-4)
                        {
                            ln.StartPoint = ns;
                            ln.EndPoint = ne;
                            ln.RecordGraphicsModified(true);
                        }
                    }
                    else if (ent is Polyline pl)
                    {
                        bool crossesCut = (ext.MinPoint.X < cutX && ext.MaxPoint.X > cutX) ||
                                          (ext.MinPoint.Y < cutY && ext.MaxPoint.Y > cutY);
                        if (crossesCut)
                        {
                            for (int vi = 0; vi < pl.NumberOfVertices; vi++)
                            {
                                Point2d vp = pl.GetPoint2dAt(vi);
                                double nx = vp.X > cutX ? vp.X + expandX : vp.X;
                                double ny = vp.Y > cutY ? vp.Y + expandY : vp.Y;
                                if (Math.Abs(nx - vp.X) > 1e-4 || Math.Abs(ny - vp.Y) > 1e-4)
                                    pl.SetPointAt(vi, new Point2d(nx, ny));
                            }
                            pl.RecordGraphicsModified(true);
                        }
                        else
                        {
                            double dx = mid.X > cutX ? expandX : 0.0;
                            double dy = mid.Y > cutY ? expandY : 0.0;
                            if (Math.Abs(dx) > 1e-4 || Math.Abs(dy) > 1e-4)
                            {
                                pl.TransformBy(Matrix3d.Displacement(new Vector3d(dx, dy, 0)));
                                pl.RecordGraphicsModified(true);
                            }
                        }
                    }
                    else
                    {
                        double dx = mid.X > cutX ? expandX : 0.0;
                        double dy = mid.Y > cutY ? expandY : 0.0;
                        if (Math.Abs(dx) > 1e-4 || Math.Abs(dy) > 1e-4)
                        {
                            ent.TransformBy(Matrix3d.Displacement(new Vector3d(dx, dy, 0)));
                            ent.RecordGraphicsModified(true);
                        }
                    }
                }
                catch { }
            }

            frame.OuterExt = new Extents3d(
                frame.OuterExt.MinPoint,
                new Point3d(frame.OuterExt.MaxPoint.X + expandX, frame.OuterExt.MaxPoint.Y + expandY, frame.OuterExt.MaxPoint.Z));
            frame.InnerExt = new Extents3d(
                frame.InnerExt.MinPoint,
                new Point3d(frame.InnerExt.MaxPoint.X + expandX, frame.InnerExt.MaxPoint.Y + expandY, frame.InnerExt.MaxPoint.Z));
            if (frame.RevTableBox.HasValue)
            {
                var rv = frame.RevTableBox.Value;
                frame.RevTableBox = new Extents3d(
                    new Point3d(rv.MinPoint.X + expandX, rv.MinPoint.Y + expandY, rv.MinPoint.Z),
                    new Point3d(rv.MaxPoint.X + expandX, rv.MaxPoint.Y + expandY, rv.MaxPoint.Z));
            }
            for (int bi = 0; bi < frame.BomTableBoxes.Count; bi++)
            {
                frame.BomTableBoxes[bi] = OffsetExtents(frame.BomTableBoxes[bi], 0, expandY);
            }
        }

        private static void PushNeighborFramesIfNeeded(
            Transaction tr,
            List<SheetFrameInfo> allFrames,
            SheetFrameInfo expandedFrame,
            double oldRightX,
            double oldTopY,
            double expandX,
            double expandY)
        {
            double innerW = expandedFrame.InnerExt.MaxPoint.X - expandedFrame.InnerExt.MinPoint.X;
            double innerH = expandedFrame.InnerExt.MaxPoint.Y - expandedFrame.InnerExt.MinPoint.Y;
            double sheetGapX = Math.Clamp(innerW * 0.06, 60.0, 260.0);
            double sheetGapY = Math.Clamp(innerH * 0.06, 60.0, 260.0);

            if (expandX > 1.0)
            {
                double prevRight = expandedFrame.OuterExt.MaxPoint.X;
                var rightNeighbors = allFrames
                    .Where(f => !ReferenceEquals(f, expandedFrame) &&
                                f.OuterExt.MinPoint.X >= oldRightX - 60.0 &&
                                !(f.OuterExt.MaxPoint.Y < expandedFrame.OuterExt.MinPoint.Y - 80.0 ||
                                  f.OuterExt.MinPoint.Y > expandedFrame.OuterExt.MaxPoint.Y + 80.0))
                    .OrderBy(f => f.OuterExt.MinPoint.X)
                    .ToList();

                foreach (var nb in rightNeighbors)
                {
                    if (nb.OuterExt.MinPoint.X < prevRight + sheetGapX)
                    {
                        double pushDx = (prevRight + sheetGapX) - nb.OuterExt.MinPoint.X;
                        TranslateEntitiesRigidly(tr, nb.AllFrameEntities(), new Vector3d(pushDx, 0, 0));
                        nb.OuterExt = OffsetExtents(nb.OuterExt, pushDx, 0);
                        nb.InnerExt = OffsetExtents(nb.InnerExt, pushDx, 0);
                        if (nb.RevTableBox.HasValue)
                            nb.RevTableBox = OffsetExtents(nb.RevTableBox.Value, pushDx, 0);
                        for (int bi = 0; bi < nb.BomTableBoxes.Count; bi++)
                            nb.BomTableBoxes[bi] = OffsetExtents(nb.BomTableBoxes[bi], pushDx, 0);
                    }
                    prevRight = Math.Max(prevRight, nb.OuterExt.MaxPoint.X);
                }
            }

            if (expandY > 1.0)
            {
                double prevTop = expandedFrame.OuterExt.MaxPoint.Y;
                var topNeighbors = allFrames
                    .Where(f => !ReferenceEquals(f, expandedFrame) &&
                                f.OuterExt.MinPoint.Y >= oldTopY - 60.0 &&
                                !(f.OuterExt.MaxPoint.X < expandedFrame.OuterExt.MinPoint.X - 80.0 ||
                                  f.OuterExt.MinPoint.X > expandedFrame.OuterExt.MaxPoint.X + 80.0))
                    .OrderBy(f => f.OuterExt.MinPoint.Y)
                    .ToList();

                foreach (var nb in topNeighbors)
                {
                    if (nb.OuterExt.MinPoint.Y < prevTop + sheetGapY)
                    {
                        double pushDy = (prevTop + sheetGapY) - nb.OuterExt.MinPoint.Y;
                        TranslateEntitiesRigidly(tr, nb.AllFrameEntities(), new Vector3d(0, pushDy, 0));
                        nb.OuterExt = OffsetExtents(nb.OuterExt, 0, pushDy);
                        nb.InnerExt = OffsetExtents(nb.InnerExt, 0, pushDy);
                        nb.TitleCutoffY += pushDy;
                        if (nb.RevTableBox.HasValue)
                            nb.RevTableBox = OffsetExtents(nb.RevTableBox.Value, 0, pushDy);
                        for (int bi = 0; bi < nb.BomTableBoxes.Count; bi++)
                            nb.BomTableBoxes[bi] = OffsetExtents(nb.BomTableBoxes[bi], 0, pushDy);
                    }
                    prevTop = Math.Max(prevTop, nb.OuterExt.MaxPoint.Y);
                }
            }
        }

        private static Extents3d GetTightEntityExtents(Entity ent)
        {
            Extents3d raw = ent.GeometricExtents;
            if (ent is MText mt && Math.Abs(mt.Rotation) < 0.05)
            {
                double aw = mt.ActualWidth;
                double ah = mt.ActualHeight;
                double rw = raw.MaxPoint.X - raw.MinPoint.X;
                double rh = raw.MaxPoint.Y - raw.MinPoint.Y;
                if (aw > 0.5 && rw > Math.Max(aw * 1.25, 40.0))
                {
                    double lx = mt.Location.X;
                    double minX = mt.Attachment switch
                    {
                        AttachmentPoint.TopCenter or AttachmentPoint.MiddleCenter or AttachmentPoint.BottomCenter => lx - aw * 0.5,
                        AttachmentPoint.TopRight or AttachmentPoint.MiddleRight or AttachmentPoint.BottomRight => lx - aw,
                        _ => lx
                    };
                    double maxX = minX + aw;
                    double minY = raw.MinPoint.Y;
                    double maxY = raw.MaxPoint.Y;
                    if (ah > 0.5 && rh > Math.Max(ah * 1.25, 20.0))
                    {
                        double ly = mt.Location.Y;
                        minY = mt.Attachment switch
                        {
                            AttachmentPoint.TopLeft or AttachmentPoint.TopCenter or AttachmentPoint.TopRight => ly - ah,
                            AttachmentPoint.MiddleLeft or AttachmentPoint.MiddleCenter or AttachmentPoint.MiddleRight => ly - ah * 0.5,
                            _ => ly
                        };
                        maxY = minY + ah;
                    }
                    minX = Math.Max(minX, raw.MinPoint.X);
                    maxX = Math.Min(maxX, raw.MaxPoint.X);
                    if (maxX > minX + 0.1 && maxY > minY + 0.1)
                        return new Extents3d(new Point3d(minX, minY, raw.MinPoint.Z), new Point3d(maxX, maxY, raw.MaxPoint.Z));
                }
            }
            return raw;
        }

        private static Extents3d OffsetExtents(Extents3d ext, double dx, double dy)
            => new Extents3d(
                new Point3d(ext.MinPoint.X + dx, ext.MinPoint.Y + dy, ext.MinPoint.Z),
                new Point3d(ext.MaxPoint.X + dx, ext.MaxPoint.Y + dy, ext.MaxPoint.Z));

        private static Point3d MidPt(Extents3d ext)
            => new Point3d((ext.MinPoint.X + ext.MaxPoint.X) * 0.5, (ext.MinPoint.Y + ext.MaxPoint.Y) * 0.5, 0);

        private static bool IsInside(Point3d pt, Extents3d ext, double margin)
            => pt.X >= ext.MinPoint.X - margin && pt.X <= ext.MaxPoint.X + margin &&
               pt.Y >= ext.MinPoint.Y - margin && pt.Y <= ext.MaxPoint.Y + margin;
    }
}
