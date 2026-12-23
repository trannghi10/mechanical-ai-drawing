using System;
using System.Collections.Generic;
using System.Globalization;
using System.Text.Json.Serialization;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    public class UniversalDimensionEdit
    {
        [JsonPropertyName("target_dim_handle")]
        public string TargetDimHandle { get; set; } = string.Empty;

        [JsonPropertyName("new_measurement")]
        public double NewMeasurement { get; set; }

        [JsonPropertyName("anchor_mode")]
        public string AnchorMode { get; set; } = "center"; // center | xline1 | xline2

        [JsonPropertyName("anchor_point")]
        public double[]? AnchorPoint { get; set; }

        [JsonPropertyName("concentric_center")]
        public double[]? ConcentricCenter { get; set; }

        /// <summary>Cung cùng bán kính, cùng góc ở hình khác: cùng thanh uốn vẽ lại, uốn theo.</summary>
        [JsonPropertyName("bow_twin_handles")]
        public List<string>? BowTwinHandles { get; set; }

        [JsonPropertyName("scope_entity_handles")]
        public List<string> ScopeEntityHandles { get; set; } = new();

        [JsonPropertyName("symmetric")]
        public bool Symmetric { get; set; } = true;

        [JsonPropertyName("cut_zone_tolerance")]
        public double CutZoneTolerance { get; set; } = 3.0;

        [JsonPropertyName("exclude_detail_callout_handles")]
        public List<string> ExcludeDetailCalloutHandles { get; set; } = new();

        [JsonPropertyName("target_ring_thickness")]
        public double? TargetRingThickness { get; set; }

        [JsonPropertyName("explicit_delta")]
        public double? ExplicitDelta { get; set; }

        [JsonPropertyName("disable_island_filter")]
        public bool DisableIslandFilter { get; set; } = false;

        [JsonPropertyName("moving_side_limit_axis")]
        public double? MovingSideLimitAxis { get; set; }

        [JsonPropertyName("new_text_override")]
        public string? NewTextOverride { get; set; }
    }

    public sealed class ConcentricBatchState
    {
        public Dictionary<ObjectId, double> InitialCurveRadii { get; } = new();
        public Dictionary<string, double> MinInitialRadiusByCenter { get; } = new(StringComparer.Ordinal);
        public HashSet<string> DeformedCenters { get; } = new(StringComparer.Ordinal);
        // Kích thước đích mà bộ giải đã tự dời chân (chân không có nét hình nào kéo theo): bước gắn lại chân theo hình
        // không được trả chân về chỗ cũ (nó có thể đang bám một nét ngoài phạm vi sửa, vd đường dóng của hình chiếu khác).
        public HashSet<ObjectId> SolverPlacedDims { get; } = new();

        public static string CenterKey(Point3d c) =>
            $"{Math.Round(c.X, 1).ToString("F1", CultureInfo.InvariantCulture)}_{Math.Round(c.Y, 1).ToString("F1", CultureInfo.InvariantCulture)}";

        public void CaptureInitialRadii(Transaction tr, IEnumerable<Entity> scopeEntities)
        {
            foreach (var ent in scopeEntities)
            {
                if (ent == null || ent.IsErased) continue;
                if (ent is Circle cir && !InitialCurveRadii.ContainsKey(cir.ObjectId))
                {
                    InitialCurveRadii[cir.ObjectId] = cir.Radius;
                }
                else if (ent is Arc arc && !InitialCurveRadii.ContainsKey(arc.ObjectId))
                {
                    InitialCurveRadii[arc.ObjectId] = arc.Radius;
                }
                else if (ent is BlockReference blk &&
                         tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                         !btr.IsFromExternalReference)
                {
                    double blkScale = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                    foreach (ObjectId subId in btr)
                    {
                        if (tr.GetObject(subId, OpenMode.ForRead) is Entity sEnt && !sEnt.IsErased)
                        {
                            if (sEnt is Circle sc && !InitialCurveRadii.ContainsKey(sc.ObjectId))
                                InitialCurveRadii[sc.ObjectId] = sc.Radius * blkScale;
                            else if (sEnt is Arc sa && !InitialCurveRadii.ContainsKey(sa.ObjectId))
                                InitialCurveRadii[sa.ObjectId] = sa.Radius * blkScale;
                        }
                    }
                }
            }
        }
    }

    /// <summary>
    /// Bộ giải biến đổi hình học tổng quát cho mọi loại bản vẽ CAD 2D (vành tròn đồng tâm,
    /// cung chia đoạn, khung chữ thập, khung bàn/ghế thẳng hoặc nghiêng bất kỳ góc độ nào).
    /// Tự động trích xuất tâm xoay hoặc phương trục từ chính đường Dimension gốc.
    /// </summary>
    public static class UniversalDeformationSolver
    {
        public static void ApplyUniversalDimensionChange(
            Database db,
            Transaction tr,
            UniversalDimensionEdit edit,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry>? summary = null,
            ConcentricBatchState? batchState = null)
        {
            if (edit == null || string.IsNullOrWhiteSpace(edit.TargetDimHandle)) return;
            if (!TryGetObjectId(db, edit.TargetDimHandle, out ObjectId dimId)) return;
            if (tr.GetObject(dimId, OpenMode.ForRead) is not Dimension targetDim || targetDim.IsErased) return;

            double oldMeas = DimensionAnchorBinder.SafeGetMeasurement(targetDim);
            double dimlfac = targetDim.Dimlfac > 1e-4 ? targetDim.Dimlfac : 1.0;
            // NewMeasurement là SỐ GHI. Measurement của AutoCAD có lúc đã nhân DIMLFAC (số ghi), có lúc là khoảng đo thật:
            // so với khoảng cách thật giữa hai chân để biết, rồi đổi về lượng dời hình học.
            double deltaTotal;
            if (edit.ExplicitDelta.HasValue) deltaTotal = edit.ExplicitDelta.Value;
            else
            {
                deltaTotal = (edit.NewMeasurement - oldMeas) / dimlfac;
                if (Math.Abs(dimlfac - 1.0) > 1e-6 && TryExtractDimAxisAndEndpoints(targetDim, out Point3d mp1, out Point3d mp2, out Vector3d max)
                    && (targetDim is RotatedDimension || targetDim is AlignedDimension))
                {
                    double span = Math.Abs((mp2 - mp1).DotProduct(max));
                    bool measIsRaw = Math.Abs(oldMeas - span) < Math.Abs(oldMeas - span * dimlfac);
                    if (measIsRaw) deltaTotal = edit.NewMeasurement / dimlfac - oldMeas;
                }
            }
            if (Math.Abs(deltaTotal) < 1e-4) return;

            if (edit.ScopeEntityHandles == null || edit.ScopeEntityHandles.Count == 0)
            {
                // Kích thước không có hình nào trong phạm vi sửa (vd ghi trên tấm lồng phôi / hình trong block): nếu vẫn
                // GẮN KẾT tự động với hình, AutoCAD sẽ đo lại theo hình cũ (hoặc lưới lồng phôi sắp lại) và trả số về sai.
                // Gỡ gắn kết để giữ đúng số vừa sửa.
                try
                {
                    targetDim.UpgradeOpen();
                    DimensionAnchorBinder.DetachDimAssocReactors(tr, targetDim);
                }
                catch { }
            }

            var excludedHandles = new HashSet<string>(
                edit.ExcludeDetailCalloutHandles ?? new List<string>(),
                StringComparer.OrdinalIgnoreCase);

            var scopeEntities = new List<Entity>();
            var seenScope = new HashSet<ObjectId>();
            var explicitGeomBoxes = new List<(Entity Ent, Extents3d Ext)>();
            double minScopeX = double.MaxValue, minScopeY = double.MaxValue;
            double maxScopeX = double.MinValue, maxScopeY = double.MinValue;
            foreach (string h in edit.ScopeEntityHandles)
            {
                if (excludedHandles.Contains(h)) continue;
                if (!TryGetObjectId(db, h, out ObjectId id)) continue;
                if (!seenScope.Add(id)) continue;
                if (tr.GetObject(id, OpenMode.ForWrite) is Entity ent && !ent.IsErased && ent is not Dimension)
                {
                    scopeEntities.Add(ent);
                    if (ent.Bounds != null)
                    {
                        var ext = ent.GeometricExtents;
                        if (ent is Curve || ent is BlockReference)
                        {
                            explicitGeomBoxes.Add((ent, ext));
                        }
                        minScopeX = Math.Min(minScopeX, ext.MinPoint.X);
                        minScopeY = Math.Min(minScopeY, ext.MinPoint.Y);
                        maxScopeX = Math.Max(maxScopeX, ext.MaxPoint.X);
                        maxScopeY = Math.Max(maxScopeY, ext.MaxPoint.Y);
                    }
                }
            }

            // Tự động gom thêm ký hiệu kỹ thuật & chú thích cục bộ chạm/nằm trực tiếp trên thực thể hình học thuộc scope
            // (tránh gom nhầm Hatch/Ellipse chi tiết thuộc hình chiếu khác nằm trong cùng bounding box lớn).
            var leaderAttachMap = new Dictionary<ObjectId, Leader>();
            var leaderKeepIds = new HashSet<ObjectId>();
            if (explicitGeomBoxes.Count > 0)
            {
                var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
                var msp = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);
                var collectedLeaders = new List<Leader>();
                var collectedMLeaders = new List<MLeader>();
                foreach (var se in scopeEntities)
                {
                    if (se is Leader lExist && !lExist.IsErased && lExist.NumVertices >= 2)
                        collectedLeaders.Add(lExist);
                    else if (se is MLeader mlExist && !mlExist.IsErased)
                        collectedMLeaders.Add(mlExist);
                }
                double pad = 8.0;
                foreach (ObjectId objId in msp)
                {
                    if (seenScope.Contains(objId)) continue;
                    if (tr.GetObject(objId, OpenMode.ForRead) is not Entity cand || cand.IsErased || cand is Dimension) continue;
                    string ch = cand.Handle.ToString();
                    if (excludedHandles.Contains(ch)) continue;

                    bool isSymbolOrNote =
                        cand is Leader ||
                        cand is MLeader ||
                        cand is FeatureControlFrame ||
                        cand is Hatch ||
                        cand is Solid ||
                        cand is Trace ||
                        cand is Ray ||
                        cand is Xline ||
                        cand is DBText ||
                        cand is MText ||
                        cand is Ellipse ||
                        cand is Spline;
                    if (!isSymbolOrNote || cand.Bounds == null) continue;
                    // Bảo vệ tuyệt đối bong bóng rev đỏ ('01', '02', '03') và vòng oval rev / chi tiết lớn khỏi bị kéo lệch
                    if (cand is Ellipse elRev && (elRev.MajorRadius >= 15.0 || (elRev.ColorIndex == 1 && elRev.MajorRadius <= 60.0))) continue;
                    if (cand is DBText dtRev && dtRev.ColorIndex == 1 && (dtRev.TextString ?? string.Empty).Trim().Length <= 4) continue;
                    if (cand is MText mtRev && mtRev.ColorIndex == 1 && (mtRev.Text ?? string.Empty).Trim().Length <= 4) continue;

                    var cext = cand.GeometricExtents;
                    double cw = cext.MaxPoint.X - cext.MinPoint.X;
                    double chh = cext.MaxPoint.Y - cext.MinPoint.Y;
                    if (cw > 350.0 || chh > 280.0) continue; // Không gom khung tên/bảng kê lớn

                    bool nearExplicitCurve = false;
                    if (cand is Hatch || cand is Solid)
                    {
                        // Hatch/Solid chỉ được gom khi thực sự có đường bao thuộc explicitGeomBoxes bao quanh hoặc khớp biên nó
                        double hcx = (cext.MinPoint.X + cext.MaxPoint.X) * 0.5;
                        double hcy = (cext.MinPoint.Y + cext.MaxPoint.Y) * 0.5;
                        foreach (var gb in explicitGeomBoxes)
                        {
                            var ge = gb.Ext;
                            double gw = ge.MaxPoint.X - ge.MinPoint.X;
                            double gh = ge.MaxPoint.Y - ge.MinPoint.Y;
                            bool encloses = hcx >= ge.MinPoint.X - 2.0 && hcx <= ge.MaxPoint.X + 2.0 &&
                                            hcy >= ge.MinPoint.Y - 2.0 && hcy <= ge.MaxPoint.Y + 2.0;
                            bool tightFit = gw <= Math.Max(cw * 4.0 + 30.0, 80.0) && gh <= Math.Max(chh * 4.0 + 30.0, 80.0);
                            bool sharesEdge = !(cext.MaxPoint.X < ge.MinPoint.X - 3.0 || cext.MinPoint.X > ge.MaxPoint.X + 3.0 ||
                                                cext.MaxPoint.Y < ge.MinPoint.Y - 3.0 || cext.MinPoint.Y > ge.MaxPoint.Y + 3.0) &&
                                              (gb.Ent is Polyline || gb.Ent is Circle || gb.Ent is Line || gb.Ent is Arc || gb.Ent is Ellipse);
                            if ((encloses && tightFit) || sharesEdge)
                            {
                                nearExplicitCurve = true;
                                break;
                            }
                        }
                    }
                    else
                    {
                        foreach (var gb in explicitGeomBoxes)
                        {
                            var ge = gb.Ext;
                            if (!(cext.MaxPoint.X < ge.MinPoint.X - pad || cext.MinPoint.X > ge.MaxPoint.X + pad ||
                                  cext.MaxPoint.Y < ge.MinPoint.Y - pad || cext.MinPoint.Y > ge.MaxPoint.Y + pad))
                            {
                                nearExplicitCurve = true;
                                break;
                            }
                        }
                    }
                    if (nearExplicitCurve)
                    {
                        if (tr.GetObject(objId, OpenMode.ForWrite) is Entity wEnt)
                        {
                            seenScope.Add(objId);
                            scopeEntities.Add(wEnt);
                            if (wEnt is Leader wLdr && wLdr.NumVertices >= 2)
                                collectedLeaders.Add(wLdr);
                            else if (wEnt is MLeader wMl)
                                collectedMLeaders.Add(wMl);
                        }
                    }
                }

                // Pass 2: Gom các bong bóng đánh số chi tiết (Circle + DBText/MText hoặc BlockReference bong bóng) & ghi chú gắn ở đuôi Leader / MLeader
                foreach (var ml in collectedMLeaders)
                {
                    leaderKeepIds.Add(ml.ObjectId);
                }
                if (collectedLeaders.Count > 0)
                {
                    var balloonCircles = new List<(Circle Cir, Leader Ldr)>();
                    var noteCandidates = new List<Entity>();
                    foreach (ObjectId objId in msp)
                    {
                        if (seenScope.Contains(objId)) continue;
                        if (tr.GetObject(objId, OpenMode.ForRead) is not Entity cand || cand.IsErased) continue;
                        if (cand is Circle bc)
                        {
                            if (bc.ColorIndex == 1 || bc.Radius < 3.0 || bc.Radius > 32.0) continue;
                            Leader? hitLdr = null;
                            foreach (var ldr in collectedLeaders)
                            {
                                for (int vi = 0; vi < ldr.NumVertices; vi++)
                                {
                                    if (ldr.VertexAt(vi).DistanceTo(bc.Center) <= bc.Radius + 14.0)
                                    {
                                        hitLdr = ldr;
                                        break;
                                    }
                                }
                                if (hitLdr != null) break;
                            }
                            if (hitLdr != null && tr.GetObject(objId, OpenMode.ForWrite) is Circle wCir)
                            {
                                seenScope.Add(objId);
                                scopeEntities.Add(wCir);
                                leaderAttachMap[objId] = hitLdr;
                                leaderKeepIds.Add(objId);
                                balloonCircles.Add((wCir, hitLdr));
                            }
                        }
                        else if (cand is BlockReference bBlk && bBlk.Bounds != null)
                        {
                            var bExt = bBlk.GeometricExtents;
                            double bw = bExt.MaxPoint.X - bExt.MinPoint.X;
                            double bh = bExt.MaxPoint.Y - bExt.MinPoint.Y;
                            if (bw <= 65.0 && bh <= 65.0)
                            {
                                noteCandidates.Add(cand);
                            }
                        }
                        else if (cand is DBText || cand is MText || cand is FeatureControlFrame)
                        {
                            if (cand.ColorIndex == 1 || cand.Bounds == null) continue;
                            var te = cand.GeometricExtents;
                            if ((te.MaxPoint.X - te.MinPoint.X) > 220.0 || (te.MaxPoint.Y - te.MinPoint.Y) > 120.0) continue;
                            noteCandidates.Add(cand);
                        }
                    }
                    foreach (var cand in noteCandidates)
                    {
                        var te = cand.GeometricExtents;
                        Point3d tc = new Point3d((te.MinPoint.X + te.MaxPoint.X) * 0.5, (te.MinPoint.Y + te.MaxPoint.Y) * 0.5, 0);
                        Leader? hitLdr = null;
                        foreach (var (bc, bLdr) in balloonCircles)
                        {
                            if (tc.DistanceTo(bc.Center) <= bc.Radius + 6.0)
                            {
                                hitLdr = bLdr;
                                break;
                            }
                        }
                        if (hitLdr == null)
                        {
                            foreach (var ldr in collectedLeaders)
                            {
                                Point3d tail = ldr.VertexAt(ldr.NumVertices - 1);
                                double attachRadius = cand is BlockReference ? 34.0 : 22.0;
                                if (tc.DistanceTo(tail) <= attachRadius)
                                {
                                    hitLdr = ldr;
                                    break;
                                }
                            }
                        }
                        if (hitLdr != null && tr.GetObject(cand.ObjectId, OpenMode.ForWrite) is Entity wNote)
                        {
                            seenScope.Add(cand.ObjectId);
                            scopeEntities.Add(wNote);
                            leaderAttachMap[cand.ObjectId] = hitLdr;
                            leaderKeepIds.Add(cand.ObjectId);
                        }
                    }
                }
            }

            // Bổ sung bán kính gốc nếu edit này chứa entity chưa quét lúc đầu
            batchState?.CaptureInitialRadii(tr, scopeEntities);

            // 1. Kiểm tra chế độ biến đổi HƯỚNG TÂM ĐỒNG TÂM (Concentric Radial Mode)
            if (TryResolveConcentricCenter(tr, edit, targetDim, oldMeas, scopeEntities, batchState, out Point3d centerPt))
            {
                bool isRadialDim = targetDim is RadialDimension;
                double deltaR = isRadialDim ? deltaTotal : (deltaTotal * 0.5);
                ApplyConcentricRadialDeformation(
                    tr,
                    centerPt,
                    deltaR,
                    oldMeas,
                    edit.NewMeasurement,
                    targetDim,
                    scopeEntities,
                    modifiedIds,
                    summary,
                    batchState,
                    edit.TargetRingThickness);
                return;
            }

            // 1b. Nếu targetDim là RadialDimension/DiametricDimension đơn lẻ (vd góc bo fillet R10->R15 hoặc lỗ đơn Ø20->Ø25 không phải vành đồng tâm)
            // -> điều chỉnh trực tiếp bán kính Circle/Arc đồng tâm gần nhất quanh tâm Dim
            if (targetDim is RadialDimension singleRad)
            {
                int rChanged = AdjustLocalCurvesRadius(singleRad.Center, oldMeas, edit.NewMeasurement, deltaTotal, scopeEntities, modifiedIds);
                if (rChanged > 0)
                {
                    summary?.Add(new ChangeSummaryEntry
                    {
                        EntityHandle = edit.TargetDimHandle,
                        EntityType = targetDim.GetType().Name,
                        ChangeType = "Local Radial Arc/Circle Update",
                        BeforeValue = $"R={oldMeas:F2}mm",
                        AfterValue = $"R={edit.NewMeasurement:F2}mm ({rChanged} entities)"
                    });
                    return;
                }
            }

            // 1c. Đường kính đơn lẻ (lỗ khoan Ø6 -> Ø8, đĩa/bas tiện Ø50 -> Ø55) không phải vành đồng tâm lớn: đổi bán kính
            // đúng đường tròn/cung có tâm và cỡ này. Kéo giãn thẳng như kích thước dài thì vòng tròn không hề to ra.
            if (targetDim is DiametricDimension singleDia)
            {
                Point3d dc = singleDia.ChordPoint + (singleDia.FarChordPoint - singleDia.ChordPoint) * 0.5;
                double rawOldD = singleDia.ChordPoint.DistanceTo(singleDia.FarChordPoint);
                double rawNewD = rawOldD + deltaTotal;
                if (rawOldD > 1e-6 && rawNewD > 0.2)
                {
                    double oldR = rawOldD * 0.5, newR = rawNewD * 0.5;
                    double rTol = Math.Max(0.05, oldR * 0.02);
                    double cTol = Math.Max(0.1, oldR * 0.05);
                    int dChanged = 0;
                    foreach (var ent in scopeEntities)
                    {
                        if (ent is Circle dcC && dcC.Center.DistanceTo(dc) <= cTol && Math.Abs(dcC.Radius - oldR) <= rTol)
                        {
                            if (!dcC.IsWriteEnabled) dcC.UpgradeOpen();
                            dcC.Radius = newR;
                            modifiedIds.Add(dcC.ObjectId);
                            dChanged++;
                        }
                        else if (ent is Arc dcA && dcA.Center.DistanceTo(dc) <= cTol && Math.Abs(dcA.Radius - oldR) <= rTol)
                        {
                            if (!dcA.IsWriteEnabled) dcA.UpgradeOpen();
                            dcA.Radius = newR;
                            modifiedIds.Add(dcA.ObjectId);
                            dChanged++;
                        }
                    }
                    if (dChanged > 0)
                    {
                        try
                        {
                            if (!singleDia.IsWriteEnabled) singleDia.UpgradeOpen();
                            Vector3d u1 = (singleDia.ChordPoint - dc).GetNormal();
                            Vector3d u2 = (singleDia.FarChordPoint - dc).GetNormal();
                            singleDia.ChordPoint = dc + u1 * (rawNewD * 0.5);
                            singleDia.FarChordPoint = dc + u2 * (rawNewD * 0.5);
                            singleDia.RecordGraphicsModified(true);
                            modifiedIds.Add(singleDia.ObjectId);
                        }
                        catch { }
                        summary?.Add(new ChangeSummaryEntry
                        {
                            EntityHandle = edit.TargetDimHandle,
                            EntityType = targetDim.GetType().Name,
                            ChangeType = "Local Diameter Circle/Arc Update",
                            BeforeValue = $"Ø{oldMeas:F2}mm",
                            AfterValue = $"Ø{edit.NewMeasurement:F2}mm ({dChanged} entities)"
                        });
                        return;
                    }
                }
            }

            // 2. Chế độ biến đổi PHẲNG THEO PHƯƠNG DIMENSION GỐC (bất kỳ góc 0°, 90°, nghiêng θ)
            if (!TryExtractDimAxisAndEndpoints(targetDim, out Point3d p1, out Point3d p2, out Vector3d axis))
                return;

            // 2a. Nếu Dimension thẳng là bề dày thành vành tròn đồng tâm (vd: dày vành 25 -> 30mm trên vòng Ø800/Ø850)
            // -> Tịnh tiến hướng tâm các vòng ngoài từ bán kính giữa để giữ nguyên độ đồng tâm tròn
            if (TryApplyConcentricWallThicknessOffset(tr, p1, p2, axis, oldMeas, edit.NewMeasurement, deltaTotal, targetDim, scopeEntities, modifiedIds, summary))
            {
                return;
            }

            // 2a'. Kích thước đo khẩu độ của thanh uốn cong (hai chân nằm ở hai đầu một chuỗi cung): uốn lại cung cho mở rộng đều
            // hai bên, giữ chiều sâu cung và bề dày thanh. Cắt - dời như hình thẳng sẽ làm cung gãy / dày lên một phía.
            if (TryApplyBowSpanChange(db, tr, p1, p2, axis, deltaTotal, edit.TargetDimHandle, targetDim, scopeEntities, modifiedIds, summary, batchState, edit.BowTwinHandles))
            {
                return;
            }

            // 2b. Tách đúng cụm hình chiếu nối liền với đường kích thước tuyến tính [p1, p2],
            // tránh trường hợp View bị gộp chung Hình chiếu bằng + Hình chiếu đứng làm kéo lệch cả hình chiếu khác.
            var linearScopeEntities = edit.DisableIslandFilter
                ? scopeEntities
                : FilterLinearViewIsland(scopeEntities, targetDim, p1, p2, leaderKeepIds);

            string mode = (edit.AnchorMode ?? "center").Trim().ToLowerInvariant();
            if (!edit.Symmetric && mode == "center") mode = "xline1";

            double anchorProj;
            double negFactor;
            double posFactor;

            if (mode == "xline1")
            {
                anchorProj = p1.GetAsVector().DotProduct(axis);
                negFactor = 0.0;
                posFactor = 1.0;
            }
            else if (mode == "xline2")
            {
                anchorProj = p2.GetAsVector().DotProduct(axis);
                negFactor = -1.0;
                posFactor = 0.0;
            }
            else
            {
                anchorProj = (p1 + ((p2 - p1) * 0.5)).GetAsVector().DotProduct(axis);
                negFactor = -0.5;
                posFactor = 0.5;
            }

            double rawTol = Math.Max(0.15, edit.CutZoneTolerance > 0 ? edit.CutZoneTolerance : 1.0);
            double dimSpan = Math.Abs((p2 - p1).DotProduct(axis));
            double cutTol = Math.Min(rawTol, Math.Max(0.15, dimSpan * 0.22));
            double spanLo = Math.Min(p1.GetAsVector().DotProduct(axis), p2.GetAsVector().DotProduct(axis));
            double spanHi = Math.Max(p1.GetAsVector().DotProduct(axis), p2.GetAsVector().DotProduct(axis));

            if (!string.Equals(mode, "center", StringComparison.OrdinalIgnoreCase) &&
                edit.AnchorPoint != null && edit.AnchorPoint.Length >= 2)
            {
                double candAnchor = new Point3d(edit.AnchorPoint[0], edit.AnchorPoint[1], 0).GetAsVector().DotProduct(axis);
                if (candAnchor >= spanLo - 0.05 && candAnchor <= spanHi + 0.05)
                {
                    anchorProj = candAnchor;
                    // Vùng dung sai quanh vết cắt phải nhỏ hơn khoảng từ vết cắt tới hai đầu kích thước: nếu không, cạnh
                    // cần dời (mặt trên tấm dày 20, vết cắt cách 2.5 mm, dung sai 3 mm) bị coi là nằm trên vết cắt và đứng yên.
                    double gapEnds = Math.Min(anchorProj - spanLo, spanHi - anchorProj);
                    if (gapEnds > 1e-6)
                    {
                        cutTol = Math.Min(cutTol, Math.Max(0.15, gapEnds * 0.45));
                    }
                }
            }
            var perpAxis = new Vector3d(-axis.Y, axis.X, 0);

            // MovingSideLimitAxis được gửi theo TỌA ĐỘ THẬT (X với kích thước ngang, Y với kích thước đứng), còn mọi phép so
            // sánh bên dưới dùng hình chiếu lên 'axis' (hướng XLine1 -> XLine2). Kích thước vẽ ngược chiều (phải -> trái,
            // trên -> dưới) có axis = -X / -Y: phải đổi dấu, nếu không điều kiện vùng kéo luôn sai và không có gì được kéo.
            double? limitProj = null;
            if (edit.MovingSideLimitAxis.HasValue)
            {
                double comp = Math.Abs(axis.X) >= Math.Abs(axis.Y) ? axis.X : axis.Y;
                limitProj = comp < 0 ? -edit.MovingSideLimitAxis.Value : edit.MovingSideLimitAxis.Value;
            }

            // Nếu chi tiết đối xứng dạng 2 khoang mở 2 bên ngăn bởi thanh đứng/trụ giữa cứng (như khung 720 | 20 | 720 = 1790),
            // tự động chia đôi lượng co giãn vào giữa 2 khoang mở hai bên để bảo toàn nguyên vẹn thanh giữa 20mm, góc 90° & ký hiệu hàn tâm.
            double dualLeftCut = 0.0, dualRightCut = 0.0;
            double leftBayOuter = 0.0, leftBayInner = 0.0;
            double rightBayInner = 0.0, rightBayOuter = 0.0;
            bool isDualBay = mode == "center" &&
                             Math.Abs(deltaTotal) >= 2.0 &&
                             dimSpan >= 220.0 &&
                             TryResolveDualBaySymmetricCut(
                                 linearScopeEntities, axis, perpAxis, p1, p2, anchorProj, cutTol,
                                 out dualLeftCut, out dualRightCut,
                                 out leftBayOuter, out leftBayInner,
                                 out rightBayInner, out rightBayOuter);

            var preBaySmallItems = new List<(Entity Ent, double OrigCenterProj, double BayOuter, double BayInner, double SideSign)>();
            if (isDualBay)
            {
                double leftBayW = Math.Abs(leftBayInner - leftBayOuter);
                double rightBayW = Math.Abs(rightBayOuter - rightBayInner);
                double lMargin = Math.Min(88.0, leftBayW * 0.22);
                double rMargin = Math.Min(88.0, rightBayW * 0.22);
                foreach (var ent in linearScopeEntities)
                {
                    if (ent is not BlockReference && ent is not Circle) continue;
                    if (ent.Bounds == null) continue;
                    var ext = ent.GeometricExtents;
                    double minP = Math.Min(ext.MinPoint.GetAsVector().DotProduct(axis), ext.MaxPoint.GetAsVector().DotProduct(axis));
                    double maxP = Math.Max(ext.MinPoint.GetAsVector().DotProduct(axis), ext.MaxPoint.GetAsVector().DotProduct(axis));
                    double spanP = maxP - minP;
                    if (spanP > 45.0) continue;
                    double midP = (minP + maxP) * 0.5;
                    if (minP >= leftBayOuter + lMargin && maxP <= leftBayInner - lMargin)
                        preBaySmallItems.Add((ent, midP, leftBayOuter, leftBayInner, -1.0));
                    else if (minP >= rightBayInner + rMargin && maxP <= rightBayOuter - rMargin)
                        preBaySmallItems.Add((ent, midP, rightBayOuter, rightBayInner, 1.0));
                }
            }

            // Thu thập trước danh sách hàng lỗ chia đều (vd 5xØ5 bước 220-220-220-220) và các nét hình chiếu tương ứng (vít loe/đường tâm)
            var holePreList = new List<(Circle Cir, BlockReference? OwnerBlk, double OrigAxis, double OrigPerp)>();
            var smallLinePre = new List<(Line Ln, double OrigStartAxis, double OrigEndAxis, Point3d OrigS, Point3d OrigE)>();
            var smallPolyPre = new List<(Polyline Pl, double OrigMidAxis, List<Point2d> OrigPts)>();
            var smallBlkPre = new List<(BlockReference Blk, double OrigMidAxis, Point3d OrigPos)>();
            var chainHoleDims = new List<(Dimension Dim, double OrigX1Axis, double OrigX2Axis, Point3d OrigX1, Point3d OrigX2, Point3d OrigDl)>();
            if (!isDualBay && mode == "center" && Math.Abs(deltaTotal) >= 5.0 && dimSpan >= 150.0)
            {
                foreach (var ent in linearScopeEntities)
                {
                    if (ent is Circle c && c.Radius <= 15.0)
                    {
                        holePreList.Add((c, null, c.Center.GetAsVector().DotProduct(axis), c.Center.GetAsVector().DotProduct(perpAxis)));
                    }
                    else if (ent is Line ln && ln.Bounds != null)
                    {
                        double pS = ln.StartPoint.GetAsVector().DotProduct(axis);
                        double pE = ln.EndPoint.GetAsVector().DotProduct(axis);
                        if (Math.Abs(pE - pS) <= 22.0 && ln.Length <= 45.0)
                            smallLinePre.Add((ln, pS, pE, ln.StartPoint, ln.EndPoint));
                    }
                    else if (ent is Polyline pl && pl.Bounds != null)
                    {
                        var ext = pl.GeometricExtents;
                        double pMin = Math.Min(ext.MinPoint.GetAsVector().DotProduct(axis), ext.MaxPoint.GetAsVector().DotProduct(axis));
                        double pMax = Math.Max(ext.MinPoint.GetAsVector().DotProduct(axis), ext.MaxPoint.GetAsVector().DotProduct(axis));
                        if (pMax - pMin <= 22.0)
                        {
                            var pts = new List<Point2d>(pl.NumberOfVertices);
                            for (int pi = 0; pi < pl.NumberOfVertices; pi++) pts.Add(pl.GetPoint2dAt(pi));
                            smallPolyPre.Add((pl, (pMin + pMax) * 0.5, pts));
                        }
                    }
                    else if (ent is BlockReference blk &&
                             tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                             !btr.IsFromExternalReference)
                    {
                        double bScale = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                        Matrix3d xf = blk.BlockTransform;
                        bool hasSmallCircle = false;
                        foreach (ObjectId subId in btr)
                        {
                            if (tr.GetObject(subId, OpenMode.ForRead) is Circle sc && !sc.IsErased && sc.Radius * bScale <= 15.0)
                            {
                                Point3d wc = sc.Center.TransformBy(xf);
                                holePreList.Add((sc, blk, wc.GetAsVector().DotProduct(axis), wc.GetAsVector().DotProduct(perpAxis)));
                                hasSmallCircle = true;
                            }
                        }
                        if (!hasSmallCircle && blk.Bounds != null)
                        {
                            var bExt = blk.GeometricExtents;
                            double bMinA = Math.Min(bExt.MinPoint.GetAsVector().DotProduct(axis), bExt.MaxPoint.GetAsVector().DotProduct(axis));
                            double bMaxA = Math.Max(bExt.MinPoint.GetAsVector().DotProduct(axis), bExt.MaxPoint.GetAsVector().DotProduct(axis));
                            if (bMaxA - bMinA <= 30.0)
                                smallBlkPre.Add((blk, (bMinA + bMaxA) * 0.5, blk.Position));
                        }
                    }
                    else if (ent is RotatedDimension rdPre)
                    {
                        double a1 = rdPre.XLine1Point.GetAsVector().DotProduct(axis);
                        double a2 = rdPre.XLine2Point.GetAsVector().DotProduct(axis);
                        if (Math.Abs(a2 - a1) >= 20.0 && Math.Abs(a2 - a1) < dimSpan * 0.85)
                            chainHoleDims.Add((rdPre, a1, a2, rdPre.XLine1Point, rdPre.XLine2Point, rdPre.DimLinePoint));
                    }
                    else if (ent is AlignedDimension adPre)
                    {
                        double a1 = adPre.XLine1Point.GetAsVector().DotProduct(axis);
                        double a2 = adPre.XLine2Point.GetAsVector().DotProduct(axis);
                        if (Math.Abs(a2 - a1) >= 20.0 && Math.Abs(a2 - a1) < dimSpan * 0.85)
                            chainHoleDims.Add((adPre, a1, a2, adPre.XLine1Point, adPre.XLine2Point, adPre.DimLinePoint));
                    }
                }
            }

            int deformedCount = 0;

            // Lưu bounds gốc của các đường bao hình học trước khi co/dịch để Hatch luôn bám đúng theo đường bao đã dịch chuyển
            var preCurveExtents = new List<(Entity Ent, Extents3d PreExt)>();
            var deferredHatches = new List<Hatch>();
            foreach (var ent in linearScopeEntities)
            {
                if (ent is Hatch hEnt)
                {
                    deferredHatches.Add(hEnt);
                    continue;
                }
                if ((ent is Curve || ent is BlockReference) && ent.Bounds != null)
                {
                    preCurveExtents.Add((ent, ent.GeometricExtents));
                }
            }

            var cutPasses = new List<(double CutProj, double NegFactor, double PosFactor, double Delta)>();
            if (isDualBay)
            {
                cutPasses.Add((dualLeftCut, -1.0, 0.0, deltaTotal * 0.5));
                cutPasses.Add((dualRightCut, 0.0, 1.0, deltaTotal * 0.5));
            }
            else if (mode == "center" &&
                     TryResolveInnerHoleGroupCut(linearScopeEntities, axis, perpAxis, spanLo, spanHi, deltaTotal, cutTol,
                         out double groupLeftCut, out double groupRightCut))
            {
                // Cụm lỗ giữa (87.5 | 108 | 158 | 108 | 87.5) đứng yên, phần thay đổi dồn vào hai khoảng mép
                cutPasses.Add((groupLeftCut, -1.0, 0.0, deltaTotal * 0.5));
                cutPasses.Add((groupRightCut, 0.0, 1.0, deltaTotal * 0.5));
            }
            else
            {
                cutPasses.Add((anchorProj, negFactor, posFactor, deltaTotal));
            }

            // Phụ kiện nhỏ hình kín nằm ngay tâm (bas trang trí Ø50 giữa khung 549): vết cắt giữa đi xuyên qua nó sẽ kéo nó
            // dài đúng bằng lượng thay đổi (50 -> 71). Nó là chi tiết riêng, đứng yên tại tâm; khung giãn đều hai bên.
            var centralRigid = !isDualBay && mode == "center"
                ? CollectCentralRigidParts(linearScopeEntities, axis, perpAxis, anchorProj, dimSpan, cutTol)
                : new HashSet<ObjectId>();

            foreach (var cutPass in cutPasses)
            {
                // Khóa dịch chuyển đồng bộ cho các bong bóng đánh số / text gắn vào Leader và MLeader để tránh lệch đường dẫn (leader) và vòng tròn số
                var rigidLeaderShift = new Dictionary<ObjectId, Vector3d>();
                if (leaderAttachMap.Count > 0)
                {
                    var processedLeaders = new Dictionary<ObjectId, Vector3d>();
                    foreach (var kv in leaderAttachMap)
                    {
                        Leader ldr = kv.Value;
                        if (ldr == null || ldr.IsErased || ldr.NumVertices < 1) continue;
                        if (!processedLeaders.TryGetValue(ldr.ObjectId, out Vector3d lShift))
                        {
                            double ptProj = ldr.VertexAt(0).GetAsVector().DotProduct(axis);
                            if (ptProj < cutPass.CutProj - cutTol)
                                lShift = (!limitProj.HasValue || ptProj >= limitProj.Value) ? axis * (cutPass.Delta * cutPass.NegFactor) : new Vector3d(0, 0, 0);
                            else if (ptProj > cutPass.CutProj + cutTol)
                                lShift = (!limitProj.HasValue || ptProj <= limitProj.Value) ? axis * (cutPass.Delta * cutPass.PosFactor) : new Vector3d(0, 0, 0);
                            else
                                lShift = new Vector3d(0, 0, 0);
                            processedLeaders[ldr.ObjectId] = lShift;
                        }
                        rigidLeaderShift[kv.Key] = lShift;
                        rigidLeaderShift[ldr.ObjectId] = lShift;
                    }
                }
                foreach (var entMl in linearScopeEntities)
                {
                    if (entMl is not MLeader ml || ml.IsErased) continue;
                    Point3d? tipPt = null;
                    foreach (int lIdx in ml.GetLeaderIndexes())
                    {
                        foreach (int lineIdx in ml.GetLeaderLineIndexes(lIdx))
                        {
                            if (ml.VerticesCount(lineIdx) > 0)
                            {
                                tipPt = ml.GetVertex(lineIdx, 0);
                                break;
                            }
                        }
                        if (tipPt.HasValue) break;
                    }
                    if (tipPt.HasValue)
                    {
                        double mlProj = tipPt.Value.GetAsVector().DotProduct(axis);
                        Vector3d mlShift = new Vector3d(0, 0, 0);
                        if (mlProj < cutPass.CutProj - cutTol && (!limitProj.HasValue || mlProj >= limitProj.Value))
                            mlShift = axis * (cutPass.Delta * cutPass.NegFactor);
                        else if (mlProj > cutPass.CutProj + cutTol && (!limitProj.HasValue || mlProj <= limitProj.Value))
                            mlShift = axis * (cutPass.Delta * cutPass.PosFactor);
                        rigidLeaderShift[ml.ObjectId] = mlShift;
                    }
                }

                foreach (var ent in linearScopeEntities)
                {
                    if (ent is Hatch || centralRigid.Contains(ent.ObjectId)) continue;
                    bool changed;
                    if (rigidLeaderShift.TryGetValue(ent.ObjectId, out Vector3d rigidVec))
                    {
                        if (rigidVec.Length > 1e-6)
                        {
                            ent.TransformBy(Matrix3d.Displacement(rigidVec));
                            ent.RecordGraphicsModified(true);
                            changed = true;
                        }
                        else
                        {
                            changed = false;
                        }
                    }
                    else
                    {
                        changed = ApplyDirectionalEntityStretch(
                            tr,
                            ent,
                            axis,
                            cutPass.CutProj,
                            cutPass.Delta,
                            cutPass.NegFactor,
                            cutPass.PosFactor,
                            cutTol,
                            oldMeas,
                            limitProj,
                            spanLo,
                            spanHi);
                    }

                    if (changed && modifiedIds.Add(ent.ObjectId))
                    {
                        deformedCount++;
                    }
                }
            }

            if (isDualBay && preBaySmallItems.Count > 0)
            {
                foreach (var (sEnt, origC, bOuter, bInner, sideSign) in preBaySmallItems)
                {
                    if (sEnt.IsErased || sEnt.Bounds == null) continue;
                    double baySpan = Math.Max(1.0, Math.Abs(bOuter - bInner));
                    double frac = Math.Clamp(Math.Abs(origC - bInner) / baySpan, 0.0, 1.0);
                    double targetC = origC + sideSign * (deltaTotal * 0.5) * frac;

                    var curExt = sEnt.GeometricExtents;
                    double curC = (Math.Min(curExt.MinPoint.GetAsVector().DotProduct(axis), curExt.MaxPoint.GetAsVector().DotProduct(axis)) +
                                   Math.Max(curExt.MinPoint.GetAsVector().DotProduct(axis), curExt.MaxPoint.GetAsVector().DotProduct(axis))) * 0.5;
                    double deltaMove = targetC - curC;
                    if (Math.Abs(deltaMove) > 0.05)
                    {
                        if (!sEnt.IsWriteEnabled) sEnt.UpgradeOpen();
                        sEnt.TransformBy(Matrix3d.Displacement(axis * deltaMove));
                        sEnt.RecordGraphicsModified(true);
                        if (modifiedIds.Add(sEnt.ObjectId)) deformedCount++;
                    }
                }
            }

            // Đồng bộ Hatch strictly theo chuyển động thực tế của các đường bao chứa nó (tuyệt đối không để Hatch trôi ra ngoài khung vuông/chữ nhật)
            if (deferredHatches.Count > 0)
            {
                var btAll = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
                var mspAll = (BlockTableRecord)tr.GetObject(btAll[BlockTableRecord.ModelSpace], OpenMode.ForRead);
                var allStationaryTightBoxes = new List<Extents3d>();
                foreach (ObjectId mid in mspAll)
                {
                    if (mid.IsErased || modifiedIds.Contains(mid)) continue;
                    if (tr.GetObject(mid, OpenMode.ForRead) is Entity sEnt && !sEnt.IsErased &&
                        (sEnt is Polyline || sEnt is Circle || sEnt is Line) && sEnt.Bounds != null)
                    {
                        var se = sEnt.GeometricExtents;
                        double sw = se.MaxPoint.X - se.MinPoint.X;
                        double sh = se.MaxPoint.Y - se.MinPoint.Y;
                        if (sw <= 250.0 && sh <= 250.0)
                            allStationaryTightBoxes.Add(se);
                    }
                }

                foreach (var hatch in deferredHatches)
                {
                    if (hatch.Bounds == null) continue;
                    var hExt = hatch.GeometricExtents;
                    double hw = hExt.MaxPoint.X - hExt.MinPoint.X;
                    double hh = hExt.MaxPoint.Y - hExt.MinPoint.Y;
                    double hcx = (hExt.MinPoint.X + hExt.MaxPoint.X) * 0.5;
                    double hcy = (hExt.MinPoint.Y + hExt.MaxPoint.Y) * 0.5;

                    // Nếu Hatch đang nằm gọn trong một đường bao KHÔNG di chuyển -> giữ nguyên tại chỗ (không tách rời Hatch khỏi khung)
                    bool insideUnmovedBoundary = allStationaryTightBoxes.Any(se =>
                        hcx >= se.MinPoint.X - 1.0 && hcx <= se.MaxPoint.X + 1.0 &&
                        hcy >= se.MinPoint.Y - 1.0 && hcy <= se.MaxPoint.Y + 1.0 &&
                        (se.MaxPoint.X - se.MinPoint.X) <= Math.Max(hw * 2.5 + 12.0, 45.0) &&
                        (se.MaxPoint.Y - se.MinPoint.Y) <= Math.Max(hh * 2.5 + 12.0, 45.0) &&
                        !(se.MaxPoint.X < hExt.MinPoint.X - 1.5 || se.MinPoint.X > hExt.MaxPoint.X + 1.5 ||
                          se.MaxPoint.Y < hExt.MinPoint.Y - 1.5 || se.MinPoint.Y > hExt.MaxPoint.Y + 1.5));
                    if (insideUnmovedBoundary) continue;

                    // Tính dịch chuyển trung bình từ các đường bao thực sự đã dịch chuyển bám quanh Hatch
                    Vector3d sumShift = new Vector3d(0, 0, 0);
                    int matchCnt = 0;
                    foreach (var (gEnt, preE) in preCurveExtents)
                    {
                        if (!modifiedIds.Contains(gEnt.ObjectId) || gEnt.Bounds == null) continue;
                        bool touchesPre = !(preE.MaxPoint.X < hExt.MinPoint.X - 3.0 || preE.MinPoint.X > hExt.MaxPoint.X + 3.0 ||
                                            preE.MaxPoint.Y < hExt.MinPoint.Y - 3.0 || preE.MinPoint.Y > hExt.MaxPoint.Y + 3.0);
                        if (!touchesPre) continue;
                        var postE = gEnt.GeometricExtents;
                        Point3d preMid = preE.MinPoint + ((preE.MaxPoint - preE.MinPoint) * 0.5);
                        Point3d postMid = postE.MinPoint + ((postE.MaxPoint - postE.MinPoint) * 0.5);
                        sumShift += (postMid - preMid);
                        matchCnt++;
                    }
                    if (matchCnt == 0) continue;

                    if (hatch.Associative)
                    {
                        try
                        {
                            hatch.EvaluateHatch(true);
                            hatch.RecordGraphicsModified(true);
                            modifiedIds.Add(hatch.ObjectId);
                            deformedCount++;
                            continue;
                        }
                        catch { }
                    }

                    Vector3d avgShift = sumShift / matchCnt;
                    if (avgShift.Length > 1e-4)
                    {
                        hatch.TransformBy(Matrix3d.Displacement(avgShift));
                        hatch.RecordGraphicsModified(true);
                        modifiedIds.Add(hatch.ObjectId);
                        deformedCount++;
                    }
                }
            }

            // Chia đều lại các lỗ thẳng hàng ở giữa và dịch chuyển đồng bộ nét vát loe/đường tâm tương ứng (kể cả lỗ ngay tâm không bị xé ±delta/2)
            if (holePreList.Count >= 3)
            {
                var laneUsed = new bool[holePreList.Count];
                for (int i = 0; i < holePreList.Count; i++)
                {
                    if (laneUsed[i]) continue;
                    var lane = new List<(Circle Cir, BlockReference? OwnerBlk, double OrigAxis, double OrigPerp)>();
                    for (int j = i; j < holePreList.Count; j++)
                    {
                        if (!laneUsed[j] && Math.Abs(holePreList[j].OrigPerp - holePreList[i].OrigPerp) <= 12.0)
                        {
                            laneUsed[j] = true;
                            lane.Add(holePreList[j]);
                        }
                    }
                    if (lane.Count < 3) continue;

                    lane.Sort((a, b) => a.OrigAxis.CompareTo(b.OrigAxis));
                    var clusters = new List<List<(Circle Cir, BlockReference? OwnerBlk, double OrigAxis, double OrigPerp)>>();
                    foreach (var item in lane)
                    {
                        if (clusters.Count == 0 || Math.Abs(item.OrigAxis - clusters[^1][0].OrigAxis) > 1.2)
                            clusters.Add(new List<(Circle, BlockReference?, double, double)> { item });
                        else
                            clusters[^1].Add(item);
                    }
                    if (clusters.Count < 3) continue;

                    double minGap = double.MaxValue, maxGap = double.MinValue;
                    for (int cIdx = 0; cIdx < clusters.Count - 1; cIdx++)
                    {
                        double g = clusters[cIdx + 1][0].OrigAxis - clusters[cIdx][0].OrigAxis;
                        minGap = Math.Min(minGap, g);
                        maxGap = Math.Max(maxGap, g);
                    }
                    if (minGap < 20.0 || (maxGap - minGap) > 2.5) continue;

                    double GetCurWorldAxis((Circle Cir, BlockReference? OwnerBlk, double OrigAxis, double OrigPerp) hItem)
                    {
                        Point3d wp = hItem.OwnerBlk != null
                            ? hItem.Cir.Center.TransformBy(hItem.OwnerBlk.BlockTransform)
                            : hItem.Cir.Center;
                        return wp.GetAsVector().DotProduct(axis);
                    }
                    double startAxis = GetCurWorldAxis(clusters[0][0]);
                    double endAxis = GetCurWorldAxis(clusters[^1][0]);
                    int totalSteps = clusters.Count - 1;
                    for (int cIdx = 0; cIdx < clusters.Count; cIdx++)
                    {
                        double origClusterAxis = clusters[cIdx][0].OrigAxis;
                        double targetAxis = (cIdx == 0) ? startAxis : (cIdx == totalSteps ? endAxis : startAxis + (endAxis - startAxis) * ((double)cIdx / totalSteps));
                        double shiftFromOrig = targetAxis - origClusterAxis;

                        if (cIdx >= 1 && cIdx < clusters.Count - 1)
                        {
                            foreach (var hItem in clusters[cIdx])
                            {
                                double curAxis = GetCurWorldAxis(hItem);
                                double shiftAlong = targetAxis - curAxis;
                                if (Math.Abs(shiftAlong) <= 0.1) continue;
                                if (!hItem.Cir.IsWriteEnabled) hItem.Cir.UpgradeOpen();
                                if (hItem.OwnerBlk != null)
                                {
                                    Vector3d localShift = (axis * shiftAlong).TransformBy(hItem.OwnerBlk.BlockTransform.Inverse());
                                    hItem.Cir.Center += localShift;
                                    hItem.Cir.RecordGraphicsModified(true);
                                    if (!hItem.OwnerBlk.IsWriteEnabled) hItem.OwnerBlk.UpgradeOpen();
                                    hItem.OwnerBlk.RecordGraphicsModified(true);
                                }
                                else
                                {
                                    hItem.Cir.Center += axis * shiftAlong;
                                    hItem.Cir.RecordGraphicsModified(true);
                                    modifiedIds.Add(hItem.Cir.ObjectId);
                                }
                            }
                        }

                        // Đồng bộ toàn bộ nét hình chiếu tương ứng (lỗ vát loe / đường tâm nhỏ) về đúng tọa độ origClusterAxis + shiftFromOrig
                        Vector3d totalShiftVec = axis * shiftFromOrig;
                        foreach (var sl in smallLinePre)
                        {
                            double midO = (sl.OrigStartAxis + sl.OrigEndAxis) * 0.5;
                            if (Math.Abs(midO - origClusterAxis) <= 6.5)
                            {
                                Point3d ns = sl.OrigS + totalShiftVec;
                                Point3d ne = sl.OrigE + totalShiftVec;
                                if (sl.Ln.StartPoint.DistanceTo(ns) > 0.05 || sl.Ln.EndPoint.DistanceTo(ne) > 0.05)
                                {
                                    if (!sl.Ln.IsWriteEnabled) sl.Ln.UpgradeOpen();
                                    sl.Ln.StartPoint = ns;
                                    sl.Ln.EndPoint = ne;
                                    sl.Ln.RecordGraphicsModified(true);
                                    modifiedIds.Add(sl.Ln.ObjectId);
                                }
                            }
                        }
                        foreach (var sp in smallPolyPre)
                        {
                            if (Math.Abs(sp.OrigMidAxis - origClusterAxis) <= 6.5)
                            {
                                if (!sp.Pl.IsWriteEnabled) sp.Pl.UpgradeOpen();
                                for (int pi = 0; pi < sp.OrigPts.Count && pi < sp.Pl.NumberOfVertices; pi++)
                                {
                                    Point3d np = new Point3d(sp.OrigPts[pi].X, sp.OrigPts[pi].Y, 0) + totalShiftVec;
                                    sp.Pl.SetPointAt(pi, new Point2d(np.X, np.Y));
                                }
                                sp.Pl.RecordGraphicsModified(true);
                                modifiedIds.Add(sp.Pl.ObjectId);
                            }
                        }
                        foreach (var sb in smallBlkPre)
                        {
                            if (Math.Abs(sb.OrigMidAxis - origClusterAxis) <= 6.5)
                            {
                                Point3d targetPos = sb.OrigPos + totalShiftVec;
                                Vector3d dBlk = targetPos - sb.Blk.Position;
                                if (dBlk.Length > 0.05)
                                {
                                    if (!sb.Blk.IsWriteEnabled) sb.Blk.UpgradeOpen();
                                    sb.Blk.TransformBy(Matrix3d.Displacement(dBlk));
                                    sb.Blk.RecordGraphicsModified(true);
                                    modifiedIds.Add(sb.Blk.ObjectId);
                                }
                            }
                        }
                        foreach (var cd in chainHoleDims)
                        {
                            bool match1 = Math.Abs(cd.OrigX1Axis - origClusterAxis) <= 1.2;
                            bool match2 = Math.Abs(cd.OrigX2Axis - origClusterAxis) <= 1.2;
                            if (!match1 && !match2) continue;
                            if (cd.Dim is RotatedDimension crd)
                            {
                                if (!crd.IsWriteEnabled) crd.UpgradeOpen();
                                if (match1) crd.XLine1Point = cd.OrigX1 + totalShiftVec;
                                if (match2) crd.XLine2Point = cd.OrigX2 + totalShiftVec;
                                crd.RecomputeDimensionBlock(true);
                                crd.RecordGraphicsModified(true);
                                modifiedIds.Add(crd.ObjectId);
                            }
                            else if (cd.Dim is AlignedDimension cad)
                            {
                                if (!cad.IsWriteEnabled) cad.UpgradeOpen();
                                if (match1) cad.XLine1Point = cd.OrigX1 + totalShiftVec;
                                if (match2) cad.XLine2Point = cd.OrigX2 + totalShiftVec;
                                cad.RecomputeDimensionBlock(true);
                                cad.RecordGraphicsModified(true);
                                modifiedIds.Add(cad.ObjectId);
                            }
                        }
                    }
                }
            }

            // Chân kích thước "lơ lửng" (không có nét hình nào ở chân, vd kích thước dựng lại từ bản vẽ xuất từ phần mềm khác,
            // hoặc chân đặt trên đường dóng của hình chiếu khác): không nét nào kéo nó theo -> kích thước chỉ đổi một nửa.
            // Chân nào còn nằm nguyên chỗ cũ mà lẽ ra phải dời thì dời đúng lượng dự kiến.
            try
            {
                double s1 = negFactor * deltaTotal, s2 = posFactor * deltaTotal;
                if (!targetDim.IsErased && (targetDim is RotatedDimension || targetDim is AlignedDimension))
                {
                    Point3d c1 = targetDim is RotatedDimension r0 ? r0.XLine1Point : ((AlignedDimension)targetDim).XLine1Point;
                    Point3d c2 = targetDim is RotatedDimension r1 ? r1.XLine2Point : ((AlignedDimension)targetDim).XLine2Point;
                    bool HasGeometryAt(Point3d q)
                    {
                        foreach (var ent in scopeEntities)
                        {
                            if (ent == null || ent.IsErased) continue;
                            if (ent is Line l && (l.StartPoint.DistanceTo(q) < 1e-3 || l.EndPoint.DistanceTo(q) < 1e-3)) return true;
                            if (ent is Circle c && c.Center.DistanceTo(q) < 1e-3) return true;
                            if (ent is Arc ar && (ar.Center.DistanceTo(q) < 1e-3 || ar.StartPoint.DistanceTo(q) < 1e-3 || ar.EndPoint.DistanceTo(q) < 1e-3)) return true;
                            if (ent is Polyline pl)
                                for (int i = 0; i < pl.NumberOfVertices; i++)
                                    if (pl.GetPoint3dAt(i).DistanceTo(q) < 1e-3) return true;
                        }
                        return false;
                    }
                    // chân có nét hình mà nét không dời = lỗi kéo thật: không che bằng cách sửa số kích thước
                    bool fix1 = Math.Abs(s1) > 1e-6 && c1.DistanceTo(p1) < 1e-6 && !HasGeometryAt(p1);
                    bool fix2 = Math.Abs(s2) > 1e-6 && c2.DistanceTo(p2) < 1e-6 && !HasGeometryAt(p2);
                    if (fix1 || fix2)
                    {
                        if (!targetDim.IsWriteEnabled) targetDim.UpgradeOpen();
                        if (targetDim is RotatedDimension wr)
                        {
                            if (fix1) wr.XLine1Point = p1 + axis * s1;
                            if (fix2) wr.XLine2Point = p2 + axis * s2;
                        }
                        else if (targetDim is AlignedDimension wa)
                        {
                            if (fix1) wa.XLine1Point = p1 + axis * s1;
                            if (fix2) wa.XLine2Point = p2 + axis * s2;
                        }
                        targetDim.RecomputeDimensionBlock(true);
                        targetDim.RecordGraphicsModified(true);
                        modifiedIds.Add(targetDim.ObjectId);
                        batchState?.SolverPlacedDims.Add(targetDim.ObjectId);
                    }
                }
            }
            catch { }

            summary?.Add(new ChangeSummaryEntry
            {
                EntityHandle = edit.TargetDimHandle,
                EntityType = targetDim.GetType().Name,
                ChangeType = mode == "center" ? "Universal Symmetric Stretch" : "Universal Directional Stretch",
                BeforeValue = $"{oldMeas:F2}mm",
                AfterValue = $"{edit.NewMeasurement:F2}mm ({deformedCount} entities)"
            });
        }

        /// <summary>
        /// Hình kín nhỏ (bề rộng &lt;= 20% khoảng đo) đối xứng qua vết cắt giữa, không có nét nào nối vào hai mặt bên của nó:
        /// phụ kiện gắn ở tâm. Trả về nó cùng mọi nét nằm trọn bên trong. Nếu có nét nối vào mặt bên (trụ giữa 720|20|720)
        /// thì không coi là cứng, vì giữ yên sẽ làm hở mối nối.
        /// </summary>
        private static HashSet<ObjectId> CollectCentralRigidParts(
            List<Entity> scope, Vector3d axis, Vector3d perpAxis, double cutProj, double dimSpan, double cutTol)
        {
            var rigid = new HashSet<ObjectId>();
            var boxes = new List<(Entity Ent, double A0, double A1, double Q0, double Q1)>();
            foreach (var ent in scope)
            {
                if (ent is not Curve || ent.IsErased || ent.Bounds == null) continue;
                var ext = ent.GeometricExtents;
                var cs = new[]
                {
                    new Point3d(ext.MinPoint.X, ext.MinPoint.Y, 0), new Point3d(ext.MaxPoint.X, ext.MinPoint.Y, 0),
                    new Point3d(ext.MinPoint.X, ext.MaxPoint.Y, 0), new Point3d(ext.MaxPoint.X, ext.MaxPoint.Y, 0)
                };
                boxes.Add((ent,
                    cs.Min(c => c.GetAsVector().DotProduct(axis)), cs.Max(c => c.GetAsVector().DotProduct(axis)),
                    cs.Min(c => c.GetAsVector().DotProduct(perpAxis)), cs.Max(c => c.GetAsVector().DotProduct(perpAxis))));
            }

            foreach (var b in boxes)
            {
                if (b.Ent is not Polyline pl || !pl.Closed) continue;
                double w = b.A1 - b.A0;
                if (w <= 2.0 * cutTol || w > 0.20 * dimSpan) continue;
                if (Math.Abs((b.A0 + b.A1) * 0.5 - cutProj) > Math.Max(0.5, 0.02 * w)) continue;

                bool jointed = false;
                foreach (var o in boxes)
                {
                    if (o.Ent.ObjectId == b.Ent.ObjectId) continue;
                    if (o.A0 >= b.A0 - 0.05 && o.A1 <= b.A1 + 0.05) continue;
                    foreach (var pt in CurveEnds(o.Ent))
                    {
                        double a = pt.GetAsVector().DotProduct(axis);
                        double q = pt.GetAsVector().DotProduct(perpAxis);
                        if ((Math.Abs(a - b.A0) <= 0.1 || Math.Abs(a - b.A1) <= 0.1) && q >= b.Q0 - 0.1 && q <= b.Q1 + 0.1)
                        {
                            jointed = true;
                            break;
                        }
                    }
                    if (jointed) break;
                }
                if (jointed) continue;

                foreach (var o in boxes)
                    if (o.A0 >= b.A0 - 0.05 && o.A1 <= b.A1 + 0.05 && o.Q0 >= b.Q0 - 0.05 && o.Q1 <= b.Q1 + 0.05)
                        rigid.Add(o.Ent.ObjectId);
            }
            return rigid;
        }

        /// <summary>
        /// Hàng &gt;= 4 lỗ bước KHÔNG đều, đối xứng qua tâm: bước lỗ là kích thước lắp ghép, không được giãn theo khung. Tìm chỗ
        /// cắt ở khoảng trống lớn nhất giữa cụm lỗ và mỗi mép. (Hàng lỗ bước đều được chia đều lại ở bước sau, không thuộc đây.)
        /// </summary>
        private static bool TryResolveInnerHoleGroupCut(
            List<Entity> scope, Vector3d axis, Vector3d perpAxis, double lo, double hi, double deltaTotal, double cutTol,
            out double leftCut, out double rightCut)
        {
            leftCut = rightCut = 0.0;
            double span = hi - lo;
            if (span < 150.0 || Math.Abs(deltaTotal) < 0.5) return false;
            double mid = (lo + hi) * 0.5;

            var holes = new List<(double A, double Q, double R)>();
            var marks = new List<double>();
            foreach (var ent in scope)
            {
                if (ent.IsErased || ent is Hatch || ent is Dimension || ent is DBText || ent is MText || ent is Leader || ent is MLeader) continue;
                if (ent is Circle c)
                {
                    double a = c.Center.GetAsVector().DotProduct(axis);
                    marks.Add(a - c.Radius);
                    marks.Add(a + c.Radius);
                    if (c.Radius <= 15.0) holes.Add((a, c.Center.GetAsVector().DotProduct(perpAxis), c.Radius));
                }
                else if (ent is Line || ent is Polyline || ent is Arc)
                {
                    foreach (var pt in CurveEnds(ent)) marks.Add(pt.GetAsVector().DotProduct(axis));
                }
                else if (ent.Bounds != null)
                {
                    double a0 = ent.GeometricExtents.MinPoint.GetAsVector().DotProduct(axis);
                    double a1 = ent.GeometricExtents.MaxPoint.GetAsVector().DotProduct(axis);
                    marks.Add(a0);
                    marks.Add(a1);
                }
            }

            double groupLo = double.MaxValue, groupHi = double.MinValue;
            foreach (var h0 in holes)
            {
                var lane = holes.Where(h => Math.Abs(h.Q - h0.Q) <= 0.5 && h.A > lo && h.A < hi).OrderBy(h => h.A).ToList();
                var xs = new List<double>();
                foreach (var h in lane)
                    if (xs.Count == 0 || h.A - xs[^1] > 1.2) xs.Add(h.A);
                if (xs.Count < 4) continue;
                var gaps = xs.Zip(xs.Skip(1), (a, b) => b - a).ToList();
                if (gaps.Max() - gaps.Min() <= 2.5) continue;
                bool symmetric = true;
                for (int i = 0; i < xs.Count; i++)
                    if (Math.Abs((xs[i] + xs[xs.Count - 1 - i]) * 0.5 - mid) > 1.0) { symmetric = false; break; }
                if (!symmetric) continue;

                var inner = lane.Where(h => h.A - lo >= 0.10 * span && hi - h.A >= 0.10 * span).ToList();
                if (inner.Count < 2) continue;
                groupLo = Math.Min(groupLo, inner.Min(h => h.A - h.R));
                groupHi = Math.Max(groupHi, inner.Max(h => h.A + h.R));
            }
            if (groupLo >= groupHi) return false;

            double need = Math.Max(8.0, 2.0 * cutTol + 1.0) + (deltaTotal < 0 ? -deltaTotal * 0.5 : 0.0);
            return LargestGap(marks, lo, groupLo, need, out leftCut) && LargestGap(marks, groupHi, hi, need, out rightCut);
        }

        private static bool LargestGap(List<double> marks, double from, double to, double need, out double cut)
        {
            cut = 0.0;
            var pts = marks.Where(m => m > from && m < to).Append(from).Append(to).OrderBy(m => m).ToList();
            double best = 0.0;
            for (int i = 0; i + 1 < pts.Count; i++)
            {
                if (pts[i + 1] - pts[i] <= best) continue;
                best = pts[i + 1] - pts[i];
                cut = (pts[i] + pts[i + 1]) * 0.5;
            }
            return best >= need;
        }

        /// <summary>Đổi khẩu độ thanh uốn cong: hai chân kích thước là hai đầu một chuỗi cung nối nhau.</summary>
        private static bool TryApplyBowSpanChange(
            Database db, Transaction tr, Point3d p1, Point3d p2, Vector3d axis, double deltaTotal,
            string targetHandle, Dimension targetDim, List<Entity> scope, HashSet<ObjectId> modifiedIds, List<ChangeSummaryEntry>? summary,
            ConcentricBatchState? batchState, List<string>? twinHandles = null)
        {
            const double joinTol = 0.06;
            var perp = new Vector3d(-axis.Y, axis.X, 0);
            double Ax(Point3d p) => p.GetAsVector().DotProduct(axis);
            double Pq(Point3d p) => p.GetAsVector().DotProduct(perp);
            Point3d At(double a, double q) => new Point3d(axis.X * a + perp.X * q, axis.Y * a + perp.Y * q, 0);
            bool Same(Point3d a, Point3d b) => Math.Abs(a.X - b.X) <= joinTol && Math.Abs(a.Y - b.Y) <= joinTol;

            if (Ax(p1) > Ax(p2)) (p1, p2) = (p2, p1);
            double span = Ax(p2) - Ax(p1);
            if (span < 80.0 || Math.Abs(Pq(p1) - Pq(p2)) > 0.5 || span + deltaTotal < 0.3 * span) return false;

            var arcs = scope.OfType<Arc>().Where(a => !a.IsErased && a.Normal.Z > 0.99).ToList();
            if (arcs.Count == 0) return false;

            List<Arc>? Path(Point3d from, Point3d to)
            {
                var queue = new Queue<(Point3d At, List<Arc> Used)>();
                queue.Enqueue((from, new List<Arc>()));
                var seen = new HashSet<ObjectId>();
                while (queue.Count > 0)
                {
                    var (at, used) = queue.Dequeue();
                    foreach (var a in arcs)
                    {
                        if (seen.Contains(a.ObjectId)) continue;
                        Point3d next;
                        if (Same(a.StartPoint, at)) next = a.EndPoint;
                        else if (Same(a.EndPoint, at)) next = a.StartPoint;
                        else continue;
                        seen.Add(a.ObjectId);
                        var path = new List<Arc>(used) { a };
                        if (Same(next, to)) return path;
                        queue.Enqueue((next, path));
                    }
                }
                return null;
            }

            var outer = Path(p1, p2);
            if (outer == null) return false;
            double depth = outer.Max(a => a.GeometricExtents is var e
                ? new[] { e.MinPoint, e.MaxPoint, new Point3d(e.MinPoint.X, e.MaxPoint.Y, 0), new Point3d(e.MaxPoint.X, e.MinPoint.Y, 0) }
                    .Max(c => Math.Abs(Pq(c) - Pq(p1))) : 0.0);
            // Đầu bán nguyệt (rãnh, đầu bo) không phải thanh uốn: đổi bề rộng là đổi bán kính
            if (depth < 0.02 * span || depth > 0.45 * span) return false;

            // Mặt cắt đầu thanh: đoạn thẳng nối đầu cung ngoài với đầu cung trong
            var faces1 = scope.OfType<Line>().Where(l => !l.IsErased && l.Length <= 0.2 * span && (Same(l.StartPoint, p1) || Same(l.EndPoint, p1))).ToList();
            var faces2 = scope.OfType<Line>().Where(l => !l.IsErased && l.Length <= 0.2 * span && (Same(l.StartPoint, p2) || Same(l.EndPoint, p2))).ToList();
            List<Arc>? innerPath = null;
            Point3d q1 = p1, q2 = p2;
            foreach (var l1 in faces1)
            {
                foreach (var l2 in faces2)
                {
                    var c1 = Same(l1.StartPoint, p1) ? l1.EndPoint : l1.StartPoint;
                    var c2 = Same(l2.StartPoint, p2) ? l2.EndPoint : l2.StartPoint;
                    innerPath = Path(c1, c2);
                    if (innerPath != null) { q1 = c1; q2 = c2; break; }
                }
                if (innerPath != null) break;
            }

            double s = deltaTotal * 0.5;
            double cx = (Ax(p1) + Ax(p2)) * 0.5;
            double half = span * 0.5;
            Point3d Scale(Point3d p, double h) => At(cx + (Ax(p) - cx) * (h + s) / h, Pq(p));

            var ends = new List<(Point3d Old, Point3d New)>();
            Point3d MapEnd(Point3d p, double h)
            {
                foreach (var (o, n) in ends) if (Same(o, p)) return n;
                var np = Scale(p, h);
                ends.Add((p, np));
                return np;
            }

            static bool Circle3(Point3d a, Point3d b, Point3d c, out Point3d cen, out double r)
            {
                cen = Point3d.Origin; r = 0.0;
                double d = 2.0 * (a.X * (b.Y - c.Y) + b.X * (c.Y - a.Y) + c.X * (a.Y - b.Y));
                if (Math.Abs(d) < 1e-6) return false;
                double a2 = a.X * a.X + a.Y * a.Y, b2 = b.X * b.X + b.Y * b.Y, c2 = c.X * c.X + c.Y * c.Y;
                cen = new Point3d((a2 * (b.Y - c.Y) + b2 * (c.Y - a.Y) + c2 * (a.Y - b.Y)) / d,
                                  (a2 * (c.X - b.X) + b2 * (a.X - c.X) + c2 * (b.X - a.X)) / d, 0);
                r = cen.DistanceTo(new Point3d(a.X, a.Y, 0));
                return r > 1e-2 && r < 1e7;
            }

            var olds = new List<(Arc Arc, Point3d C, double R, Point3d S, Point3d E, double H)>();
            foreach (var a in outer) olds.Add((a, a.Center, a.Radius, a.StartPoint, a.EndPoint, half));
            double innerHalf = innerPath != null ? (Ax(q2) - Ax(q1)) * 0.5 : half;
            if (innerPath != null)
                foreach (var a in innerPath) olds.Add((a, a.Center, a.Radius, a.StartPoint, a.EndPoint, innerHalf));

            // Tính trước toàn bộ cung mới; không tính được một cung nào thì không đổi gì
            var news = new Dictionary<ObjectId, (Point3d C, double R)>();
            // Thanh uốn một bán kính (các đoạn cung lệch nhau <= 2%): tính lại đúng MỘT cung tròn qua hai đầu mới và đáy cung,
            // R = (khẩu độ²/4 + sâu²) / (2·sâu) — số xưởng dùng để uốn. Cung trong đồng tâm, giữ bề dày.
            bool unified = false;
            double rMax = outer.Max(a => a.Radius), rMin = outer.Min(a => a.Radius);
            var mainOut = outer.OrderByDescending(a => a.Length).First();
            Arc? mainIn = innerPath?.OrderByDescending(a => a.Length).FirstOrDefault(a => a.Center.DistanceTo(mainOut.Center) <= 0.3);
            if (rMax - rMin <= 0.02 * rMax && Math.Abs(Ax(mainOut.Center) - cx) <= 0.02 * span && (innerPath == null || mainIn != null))
            {
                double q0 = Pq(p1);
                double bottom = q0;
                foreach (var a in outer)
                {
                    foreach (double t in new[] { 0.0, 0.25, 0.5, 0.75, 1.0 })
                    {
                        double q = Pq(a.GetPointAtDist(Math.Clamp(a.Length * t, 0.0, a.Length)));
                        if (Math.Abs(q - q0) > Math.Abs(bottom - q0)) bottom = q;
                    }
                }
                double sag = Math.Abs(bottom - q0);
                double hNew = half + s;
                if (sag > 1e-3 && hNew > sag)
                {
                    double rNew = (hNew * hNew + sag * sag) / (2.0 * sag);
                    double dirB = Math.Sign(bottom - q0);
                    var cNew = At(cx, bottom - dirB * rNew);
                    double wall = mainIn != null ? mainOut.Radius - mainIn.Radius : 0.0;
                    // Điểm nối giữa các đoạn cung: giữ tỉ lệ vị trí, đặt lên cung mới (cùng phía đáy)
                    Point3d OnCircle(double a, double r)
                    {
                        double dx = a - cx;
                        return At(a, Pq(cNew) + dirB * Math.Sqrt(Math.Max(0.0, r * r - dx * dx)));
                    }
                    foreach (var o in olds.Take(outer.Count))
                    {
                        foreach (var e in new[] { o.S, o.E })
                            if (!ends.Any(x => Same(x.Old, e))) ends.Add((e, OnCircle(Ax(Scale(e, half)), rNew)));
                        news[o.Arc.ObjectId] = (cNew, rNew);
                    }
                    foreach (var o in olds.Skip(outer.Count))
                    {
                        double ri = rNew - wall;
                        foreach (var e in new[] { o.S, o.E })
                        {
                            if (ends.Any(x => Same(x.Old, e))) continue;
                            if (Same(e, q1) || Same(e, q2))
                            {
                                double dq = Pq(e) - Pq(cNew);
                                double dx = Math.Sqrt(Math.Max(0.0, ri * ri - dq * dq));
                                ends.Add((e, At(cx + Math.Sign(Ax(e) - cx) * dx, Pq(e))));
                            }
                            else ends.Add((e, OnCircle(Ax(Scale(e, innerHalf)), ri)));
                        }
                        news[o.Arc.ObjectId] = (cNew, ri);
                    }
                    unified = true;
                }
            }

            foreach (var o in unified ? new List<(Arc Arc, Point3d C, double R, Point3d S, Point3d E, double H)>() : olds.Take(outer.Count).ToList())
            {
                var m = Scale(o.Arc.GetPointAtDist(o.Arc.Length * 0.5), o.H);
                if (!Circle3(MapEnd(o.S, o.H), m, MapEnd(o.E, o.H), out var nc, out double nr)) return false;
                news[o.Arc.ObjectId] = (nc, nr);
            }
            var innerOlds = unified ? new List<(Arc Arc, Point3d C, double R, Point3d S, Point3d E, double H)>() : olds.Skip(outer.Count).ToList();
            // Cung trong đồng tâm với cung ngoài: giữ đúng bề dày thanh
            foreach (var o in innerOlds)
            {
                var mate = olds.Take(outer.Count)
                    .Where(u => u.C.DistanceTo(o.C) <= 0.3 && Math.Sign(Ax(u.S) + Ax(u.E) - 2 * cx) == Math.Sign(Ax(o.S) + Ax(o.E) - 2 * cx))
                    .Select(u => u.Arc).FirstOrDefault();
                if (mate == null) continue;
                var om = olds.First(u => u.Arc.ObjectId == mate.ObjectId);
                var (nc, nrOut) = news[mate.ObjectId];
                double nr = nrOut + (o.R - om.R);
                if (nr <= 1.0) return false;
                foreach (var e in new[] { o.S, o.E })
                {
                    if (ends.Any(x => Same(x.Old, e))) continue;
                    var guess = Scale(e, o.H);
                    if (Same(e, q1) || Same(e, q2))
                    {
                        double dq = Pq(e) - Pq(nc);
                        if (Math.Abs(dq) >= nr) return false;
                        double side = Math.Sign(Ax(guess) - Ax(nc));
                        ends.Add((e, At(Ax(nc) + side * Math.Sqrt(nr * nr - dq * dq), Pq(e))));
                    }
                    else
                    {
                        ends.Add((e, nc + (guess - nc).GetNormal() * nr));
                    }
                }
                news[o.Arc.ObjectId] = (nc, nr);
            }
            foreach (var o in innerOlds)
            {
                if (news.ContainsKey(o.Arc.ObjectId)) continue;
                var m = Scale(o.Arc.GetPointAtDist(o.Arc.Length * 0.5), o.H);
                if (!Circle3(MapEnd(o.S, o.H), m, MapEnd(o.E, o.H), out var nc, out double nr)) return false;
                news[o.Arc.ObjectId] = (nc, nr);
            }

            Point3d EndOf(Point3d p) => ends.First(x => Same(x.Old, p)).New;
            foreach (var o in olds)
            {
                var (nc, nr) = news[o.Arc.ObjectId];
                var ns = EndOf(o.S);
                var ne = EndOf(o.E);
                if (!o.Arc.IsWriteEnabled) o.Arc.UpgradeOpen();
                o.Arc.Center = new Point3d(nc.X, nc.Y, o.C.Z);
                o.Arc.Radius = nr;
                o.Arc.StartAngle = Math.Atan2(ns.Y - nc.Y, ns.X - nc.X);
                o.Arc.EndAngle = Math.Atan2(ne.Y - nc.Y, ne.X - nc.X);
                o.Arc.RecordGraphicsModified(true);
                modifiedIds.Add(o.Arc.ObjectId);
            }
            // Kích thước bám vào thanh uốn: chân ở đầu cung theo đầu cung, chân nằm trên cung theo cung mới, R theo cung mới
            Point3d MapFoot(Point3d p)
            {
                foreach (var (o, n) in ends) if (Same(o, p)) return new Point3d(n.X, n.Y, p.Z);
                foreach (var o in olds)
                {
                    var flat = new Point3d(p.X, p.Y, o.C.Z);
                    if (Math.Abs(flat.DistanceTo(o.C) - o.R) > 0.3) continue;
                    double a = Ax(p), a0 = Math.Min(Ax(o.S), Ax(o.E)) - 0.5, a1 = Math.Max(Ax(o.S), Ax(o.E)) + 0.5;
                    if (a < a0 || a > a1) continue;
                    var (nc, nr) = news[o.Arc.ObjectId];
                    var g = Scale(p, o.H);
                    var r = nc + (g - new Point3d(nc.X, nc.Y, 0)).GetNormal() * nr;
                    return new Point3d(r.X, r.Y, p.Z);
                }
                return p;
            }
            // Nét nối vào thanh uốn: mặt cắt đầu, nét dóng tiếp tuyến đo góc (một đầu ở mép, đầu kia nằm trên cung)
            foreach (var l in scope.OfType<Line>())
            {
                if (l.IsErased || !ends.Any(x => Same(x.Old, l.StartPoint) || Same(x.Old, l.EndPoint))) continue;
                Point3d ns = MapFoot(l.StartPoint), ne = MapFoot(l.EndPoint);
                if (!l.IsWriteEnabled) l.UpgradeOpen();
                l.StartPoint = ns;
                l.EndPoint = ne;
                l.RecordGraphicsModified(true);
                modifiedIds.Add(l.ObjectId);
            }

            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var msp = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);
            foreach (ObjectId id in msp)
            {
                if (id.IsErased || tr.GetObject(id, OpenMode.ForRead) is not Dimension dim) continue;
                bool hit = false;
                if (dim is LineAngularDimension2 la)
                {
                    var o4 = new[] { la.XLine1Start, la.XLine1End, la.XLine2Start, la.XLine2End };
                    var n4 = o4.Select(MapFoot).ToArray();
                    if (Enumerable.Range(0, 4).All(i => n4[i].DistanceTo(o4[i]) <= 1e-6)) continue;
                    la.UpgradeOpen();
                    la.XLine1Start = n4[0];
                    la.XLine1End = n4[1];
                    la.XLine2Start = n4[2];
                    la.XLine2End = n4[3];
                    la.ArcPoint += n4[0] - o4[0];
                    hit = true;
                }
                if (dim is RadialDimension rad)
                {
                    foreach (var o in olds)
                    {
                        if (new Point3d(rad.Center.X, rad.Center.Y, o.C.Z).DistanceTo(o.C) > 0.3 ||
                            Math.Abs(rad.Center.DistanceTo(rad.ChordPoint) - o.R) > 0.1) continue;
                        double a = Ax(rad.ChordPoint);
                        if (a < Math.Min(Ax(o.S), Ax(o.E)) - 1.0 || a > Math.Max(Ax(o.S), Ax(o.E)) + 1.0) continue;
                        var (nc, nr) = news[o.Arc.ObjectId];
                        var dir = (rad.ChordPoint - rad.Center).GetNormal();
                        rad.UpgradeOpen();
                        rad.Center = new Point3d(nc.X, nc.Y, rad.Center.Z);
                        rad.ChordPoint = rad.Center + dir * nr;
                        hit = true;
                        break;
                    }
                }
                else if (dim is RotatedDimension or AlignedDimension)
                {
                    Point3d x1 = dim is RotatedDimension r1 ? r1.XLine1Point : ((AlignedDimension)dim).XLine1Point;
                    Point3d x2 = dim is RotatedDimension r2 ? r2.XLine2Point : ((AlignedDimension)dim).XLine2Point;
                    Point3d n1 = MapFoot(x1), n2 = MapFoot(x2);
                    if (n1.DistanceTo(x1) <= 1e-6 && n2.DistanceTo(x2) <= 1e-6) continue;
                    dim.UpgradeOpen();
                    if (dim is RotatedDimension rd)
                    {
                        rd.XLine1Point = n1;
                        rd.XLine2Point = n2;
                    }
                    else if (dim is AlignedDimension ad)
                    {
                        // Bề dày thanh: chân thứ hai vuông góc với cung tại chân thứ nhất
                        var hitOut = olds.Where(o => Math.Abs(new Point3d(x1.X, x1.Y, o.C.Z).DistanceTo(o.C) - o.R) <= 0.3).ToList();
                        var hitIn = olds.Where(o => Math.Abs(new Point3d(x2.X, x2.Y, o.C.Z).DistanceTo(o.C) - o.R) <= 0.3).ToList();
                        var pair = hitOut.SelectMany(u => hitIn.Where(v => v.Arc.ObjectId != u.Arc.ObjectId && v.C.DistanceTo(u.C) <= 0.3)).FirstOrDefault();
                        if (pair.Arc != null)
                        {
                            var (nc, nr) = news[pair.Arc.ObjectId];
                            var cc = new Point3d(nc.X, nc.Y, n1.Z);
                            n2 = cc + (n1 - cc).GetNormal() * nr;
                        }
                        var shift = ((n1 - x1) + (n2 - x2)) * 0.5;
                        ad.XLine1Point = n1;
                        ad.XLine2Point = n2;
                        ad.DimLinePoint += shift;
                    }
                    hit = true;
                }
                if (!hit) continue;
                dim.RecordGraphicsModified(true);
                dim.RecomputeDimensionBlock(true);
                modifiedIds.Add(id);
                batchState?.SolverPlacedDims.Add(id);   // đã đặt đúng lên cung mới: bước neo lại theo điểm bắt cũ không được động vào
            }

            summary?.Add(new ChangeSummaryEntry
            {
                EntityHandle = targetHandle,
                EntityType = targetDim.GetType().Name,
                ChangeType = "Bow Span Change",
                BeforeValue = $"{span:F2}mm",
                AfterValue = $"{span + deltaTotal:F2}mm ({olds.Count} arcs)"
            });

            // Cùng thanh uốn vẽ lại ở hình lắp ráp (dời nguyên hình, không xoay): đủ cả chuỗi cung ngoài thì uốn y hệt. Kích thước ở
            // hình đó không đụng tới: bước neo lại chân kích thước sẽ đưa chúng theo hình mới.
            var pool = new List<Arc>();
            foreach (string h in twinHandles ?? new List<string>())
            {
                if (!long.TryParse(h, System.Globalization.NumberStyles.HexNumber, null, out long hv)) continue;
                if (!db.TryGetObjectId(new Handle(hv), out ObjectId tid) || tid.IsErased || modifiedIds.Contains(tid)) continue;
                if (tr.GetObject(tid, OpenMode.ForRead) is Arc ta && ta.Normal.Z > 0.99) pool.Add(ta);
            }
            var lead = olds.Take(outer.Count).OrderByDescending(o => o.S.DistanceTo(o.E)).First();
            var srcEnds = ends.ToList();
            bool Near(Point3d a, Point3d b, double tol) => Math.Abs(a.X - b.X) <= tol && Math.Abs(a.Y - b.Y) <= tol;
            foreach (var first in pool.Where(t => Math.Abs(t.Radius - lead.R) <= 0.05).ToList())
            {
                if (modifiedIds.Contains(first.ObjectId)) continue;
                var move = new Vector3d(first.Center.X - lead.C.X, first.Center.Y - lead.C.Y, 0);
                var set = new List<(Arc Twin, (Arc Arc, Point3d C, double R, Point3d S, Point3d E, double H) Src)>();
                bool whole = true;
                for (int i = 0; i < olds.Count; i++)
                {
                    var o = olds[i];
                    double tol = i < outer.Count ? 0.3 : 0.15 * span;   // cung trong có thể bị chi tiết khác che bớt đầu
                    var mate = pool.FirstOrDefault(t => !modifiedIds.Contains(t.ObjectId) && Math.Abs(t.Radius - o.R) <= 0.05
                        && Near(t.Center, o.C + move, 0.3) && Near(t.StartPoint, o.S + move, tol) && Near(t.EndPoint, o.E + move, tol)
                        && !set.Any(x => x.Twin.ObjectId == t.ObjectId));
                    if (mate != null) set.Add((mate, o));
                    else if (i < outer.Count) { whole = false; break; }
                }
                if (!whole) continue;
                double tcx = cx + Ax(new Point3d(move.X, move.Y, 0));
                foreach (var (twin, o) in set)
                {
                    var (sc, nr) = news[o.Arc.ObjectId];
                    var nc = sc + move;
                    Point3d NewEnd(Point3d e)
                    {
                        foreach (var (od, nw) in srcEnds) if (Near(e, od + move, 0.3)) return nw + move;
                        double a = Ax(e), side = Math.Sign(a - tcx), dq = Pq(e) - Pq(nc);
                        if (Math.Abs(a - tcx) >= 0.5 * o.H && Math.Abs(dq) < nr) return At(Ax(nc) + side * Math.Sqrt(nr * nr - dq * dq), Pq(e));
                        var g = At(tcx + (a - tcx) * (o.H + s) / o.H, Pq(e));
                        return nc + (g - new Point3d(nc.X, nc.Y, 0)).GetNormal() * nr;
                    }
                    Point3d ns = NewEnd(twin.StartPoint), ne = NewEnd(twin.EndPoint);
                    twin.UpgradeOpen();
                    twin.Center = new Point3d(nc.X, nc.Y, twin.Center.Z);
                    twin.Radius = nr;
                    twin.StartAngle = Math.Atan2(ns.Y - nc.Y, ns.X - nc.X);
                    twin.EndAngle = Math.Atan2(ne.Y - nc.Y, ne.X - nc.X);
                    twin.RecordGraphicsModified(true);
                    modifiedIds.Add(twin.ObjectId);
                }
                summary?.Add(new ChangeSummaryEntry
                {
                    EntityHandle = first.Handle.ToString(),
                    EntityType = "PartReplica",
                    ChangeType = "Same-part bow synchronized",
                    BeforeValue = $"{span:F2}mm",
                    AfterValue = $"{span + deltaTotal:F2}mm ({set.Count} arcs)"
                });
            }
            return true;
        }

        private static IEnumerable<Point3d> CurveEnds(Entity ent)
        {
            if (ent is Polyline pl)
            {
                for (int i = 0; i < pl.NumberOfVertices; i++) yield return pl.GetPoint3dAt(i);
            }
            else if (ent is Line ln)
            {
                yield return ln.StartPoint;
                yield return ln.EndPoint;
            }
            else if (ent is Arc ar)
            {
                yield return ar.StartPoint;
                yield return ar.EndPoint;
            }
        }

        private static bool TryResolveDualBaySymmetricCut(
            List<Entity> linearScopeEntities,
            Vector3d axis,
            Vector3d perpAxis,
            Point3d p1,
            Point3d p2,
            double anchorProj,
            double cutTol,
            out double leftCut,
            out double rightCut,
            out double leftBayOuter,
            out double leftBayInner,
            out double rightBayInner,
            out double rightBayOuter)
        {
            leftCut = rightCut = leftBayOuter = leftBayInner = rightBayInner = rightBayOuter = 0.0;
            double p1Proj = p1.GetAsVector().DotProduct(axis);
            double p2Proj = p2.GetAsVector().DotProduct(axis);
            double minBound = Math.Min(p1Proj, p2Proj);
            double maxBound = Math.Max(p1Proj, p2Proj);

            var rawRibs = new List<(double Proj, double PerpLen)>();
            double maxPerpLen = 0.0;
            foreach (var ent in linearScopeEntities)
            {
                if (ent is not Line ln || ln.IsErased) continue;
                double ps = ln.StartPoint.GetAsVector().DotProduct(axis);
                double pe = ln.EndPoint.GetAsVector().DotProduct(axis);
                double qs = ln.StartPoint.GetAsVector().DotProduct(perpAxis);
                double qe = ln.EndPoint.GetAsVector().DotProduct(perpAxis);
                double perpLen = Math.Abs(qe - qs);
                if (Math.Abs(pe - ps) > 3.0 || perpLen < 35.0) continue;

                double midP = (ps + pe) * 0.5;
                if (midP < minBound + 4.0 || midP > maxBound - 4.0) continue;
                rawRibs.Add((midP, perpLen));
                if (perpLen > maxPerpLen) maxPerpLen = perpLen;
            }
            if (rawRibs.Count < 3) return false;

            double minStructLen = maxPerpLen >= 180.0 ? Math.Max(85.0, maxPerpLen * 0.20) : 35.0;
            var distinctXs = new List<double>();
            foreach (var (proj, len) in rawRibs.OrderBy(r => r.Proj))
            {
                if (len < minStructLen) continue;
                if (distinctXs.Count == 0 || Math.Abs(proj - distinctXs[^1]) > 1.5)
                    distinctXs.Add(proj);
            }
            if (distinctXs.Count < 3) return false;

            // Tìm cụm thanh giữa straddling / bao quanh anchorProj (bề rộng <= 65mm, vd hộp vuông 20x20 giữa khung)
            double? centerLeft = null;
            double? centerRight = null;
            foreach (double x in distinctXs)
            {
                if (x >= anchorProj - 35.0 && x <= anchorProj + cutTol)
                    centerLeft = x;
                if (!centerRight.HasValue && x >= anchorProj - cutTol && x <= anchorProj + 35.0)
                    centerRight = x;
            }
            if (!centerLeft.HasValue || !centerRight.HasValue) return false;
            if (centerRight.Value - centerLeft.Value > 65.0) return false;

            double? foundLeftWall = null;
            double? foundRightWall = null;
            foreach (double x in distinctXs)
            {
                if (x < centerLeft.Value - 80.0) foundLeftWall = x;
                if (!foundRightWall.HasValue && x > centerRight.Value + 80.0) foundRightWall = x;
            }
            if (!foundLeftWall.HasValue || !foundRightWall.HasValue) return false;

            double lBay = centerLeft.Value - foundLeftWall.Value;
            double rBay = foundRightWall.Value - centerRight.Value;
            if (lBay < 120.0 || rBay < 120.0) return false;
            if (Math.Abs(lBay - rBay) > Math.Max(lBay, rBay) * 0.25) return false;

            leftBayOuter = foundLeftWall.Value;
            leftBayInner = centerLeft.Value;
            rightBayInner = centerRight.Value;
            rightBayOuter = foundRightWall.Value;
            leftCut = (leftBayOuter + leftBayInner) * 0.5;
            rightCut = (rightBayInner + rightBayOuter) * 0.5;
            return true;
        }

        private static List<(Point3d WorldCenter, double WorldRadius, double InitialWorldRadius, bool FromBlock)> CollectConcentricCurves(
            Transaction tr,
            List<Entity> scopeEntities,
            ConcentricBatchState? batchState)
        {
            var result = new List<(Point3d, double, double, bool)>();
            foreach (var ent in scopeEntities)
            {
                if (ent is Circle cir && cir.Radius >= 40.0)
                {
                    double initR = (batchState != null && batchState.InitialCurveRadii.TryGetValue(cir.ObjectId, out double ir)) ? ir : cir.Radius;
                    result.Add((cir.Center, cir.Radius, initR, false));
                }
                else if (ent is Arc arc && arc.Radius >= 40.0)
                {
                    double initR = (batchState != null && batchState.InitialCurveRadii.TryGetValue(arc.ObjectId, out double ir)) ? ir : arc.Radius;
                    result.Add((arc.Center, arc.Radius, initR, false));
                }
                else if (ent is BlockReference blk &&
                         tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                         !btr.IsFromExternalReference)
                {
                    double scale = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                    Matrix3d xform = blk.BlockTransform;
                    foreach (ObjectId subId in btr)
                    {
                        if (tr.GetObject(subId, OpenMode.ForRead) is not Entity sEnt || sEnt.IsErased) continue;
                        if (sEnt is Circle sc && sc.Radius * scale >= 40.0)
                        {
                            double wr = sc.Radius * scale;
                            double initR = (batchState != null && batchState.InitialCurveRadii.TryGetValue(sc.ObjectId, out double ir)) ? ir : wr;
                            result.Add((sc.Center.TransformBy(xform), wr, initR, true));
                        }
                        else if (sEnt is Arc sa && sa.Radius * scale >= 40.0)
                        {
                            double wr = sa.Radius * scale;
                            double initR = (batchState != null && batchState.InitialCurveRadii.TryGetValue(sa.ObjectId, out double ir)) ? ir : wr;
                            result.Add((sa.Center.TransformBy(xform), wr, initR, true));
                        }
                    }
                }
            }
            return result;
        }

        private static bool PassesConcentricContainment(
            Dimension targetDim,
            Point3d candCenter,
            double expectedR,
            List<(Point3d WorldCenter, double WorldRadius, double InitialWorldRadius, bool FromBlock)> curves)
        {
            if (targetDim is RadialDimension radd)
            {
                return radd.Center.DistanceTo(candCenter) <= 5.0;
            }
            if (!TryExtractDimAxisAndEndpoints(targetDim, out Point3d p1, out Point3d p2, out _))
                return true;

            Point3d dimMid = p1 + ((p2 - p1) * 0.5);
            double d1 = p1.DistanceTo(candCenter);
            double d2 = p2.DistanceTo(candCenter);

            // Tâm hai chân gióng phải trùng gần tâm đường tròn, hai đầu gióng cách đều tâm,
            // và bán kính các cung quanh tâm này phải gần khớp đường kính/bán kính đang đo
            // (ngăn tuyệt đối hình chiếu đứng phía dưới hoặc chi tiết phóng đại góc bản vẽ cướp tâm).
            if (dimMid.DistanceTo(candCenter) > Math.Max(65.0, expectedR * 0.22)) return false;
            if (Math.Abs(d1 - d2) > Math.Max(30.0, expectedR * 0.12)) return false;

            double rTol = Math.Max(60.0, expectedR * 0.22);
            foreach (var c in curves)
            {
                if (c.WorldCenter.DistanceTo(candCenter) <= 15.0 &&
                    (Math.Abs(c.InitialWorldRadius - expectedR) <= rTol || Math.Abs(c.WorldRadius - expectedR) <= rTol))
                {
                    return true;
                }
            }
            return false;
        }

        private static bool TryResolveConcentricCenter(
            Transaction tr,
            UniversalDimensionEdit edit,
            Dimension targetDim,
            double oldMeas,
            List<Entity> scopeEntities,
            ConcentricBatchState? batchState,
            out Point3d centerPt)
        {
            centerPt = Point3d.Origin;
            var allCurves = CollectConcentricCurves(tr, scopeEntities, batchState);
            double expectedR = (targetDim is RadialDimension) ? oldMeas : (oldMeas * 0.5);

            if (edit.ConcentricCenter != null && edit.ConcentricCenter.Length >= 2)
            {
                Point3d approx = new Point3d(edit.ConcentricCenter[0], edit.ConcentricCenter[1], 0);
                Point3d bestCenter = approx;
                double bestDist = double.MaxValue;
                foreach (var cv in allCurves)
                {
                    double d = cv.WorldCenter.DistanceTo(approx);
                    if (cv.WorldRadius >= 50.0 && d < 12.0 && d < bestDist)
                    {
                        bestDist = d;
                        bestCenter = cv.WorldCenter;
                    }
                }
                if (allCurves.Count == 0 || PassesConcentricContainment(targetDim, bestCenter, expectedR, allCurves))
                {
                    centerPt = bestCenter;
                    return true;
                }
                return false;
            }

            if (targetDim is RadialDimension radd)
            {
                // Chỉ kích hoạt chế độ vành đồng tâm nếu quanh tâm radd.Center thực sự có >= 2 đường tròn/cung lớn đồng tâm
                int ringCurves = 0;
                foreach (var cv in allCurves)
                {
                    if (cv.WorldRadius >= 50.0 && cv.WorldCenter.DistanceTo(radd.Center) <= 15.0)
                        ringCurves++;
                }
                if (ringCurves >= 2)
                {
                    centerPt = radd.Center;
                    return true;
                }
                return false;
            }

            bool dimLooksCircular =
                targetDim is DiametricDimension ||
                (targetDim.DimensionText != null &&
                 (targetDim.DimensionText.Contains("%%C", StringComparison.OrdinalIgnoreCase) ||
                  targetDim.DimensionText.Contains("Ø", StringComparison.Ordinal)));

            if (!dimLooksCircular) return false;

            // Gom nhóm tất cả tâm đồng tâm (cả trực tiếp lẫn nằm trong BlockReference 'cung'...)
            var centerCandidates = new List<(Point3d Center, int Count, double BestRadiusDiff)>();
            foreach (var cv in allCurves)
            {
                if (cv.WorldRadius < 50.0) continue;
                int matchIdx = -1;
                for (int i = 0; i < centerCandidates.Count; i++)
                {
                    if (centerCandidates[i].Center.DistanceTo(cv.WorldCenter) < 12.0)
                    {
                        matchIdx = i;
                        break;
                    }
                }
                double diff = Math.Min(Math.Abs(cv.InitialWorldRadius - expectedR), Math.Abs(cv.WorldRadius - expectedR));
                if (matchIdx >= 0)
                {
                    var cur = centerCandidates[matchIdx];
                    centerCandidates[matchIdx] = (cur.Center, cur.Count + 1, Math.Min(cur.BestRadiusDiff, diff));
                }
                else
                {
                    centerCandidates.Add((cv.WorldCenter, 1, diff));
                }
            }

            var validCandidates = centerCandidates.FindAll(cand => PassesConcentricContainment(targetDim, cand.Center, expectedR, allCurves));
            if (validCandidates.Count > 0)
            {
                validCandidates.Sort((a, b) =>
                {
                    int cmpDiff = a.BestRadiusDiff.CompareTo(b.BestRadiusDiff);
                    if (Math.Abs(a.BestRadiusDiff - b.BestRadiusDiff) > 5.0) return cmpDiff;
                    return b.Count.CompareTo(a.Count);
                });
                centerPt = validCandidates[0].Center;
                return true;
            }

            return false;
        }

        private static void ApplyConcentricRadialDeformation(
            Transaction tr,
            Point3d centerPt,
            double deltaR,
            double oldMeas,
            double newMeas,
            Dimension targetDim,
            List<Entity> scopeEntities,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry>? summary,
            ConcentricBatchState? batchState,
            double? targetRingThickness)
        {
            double expectedOrigR = (targetDim is RadialDimension) ? oldMeas : (oldMeas * 0.5);
            double targetR = (targetDim is RadialDimension) ? newMeas : (newMeas * 0.5);
            string centerKey = ConcentricBatchState.CenterKey(centerPt);

            var allCurves = CollectConcentricCurves(tr, scopeEntities, batchState);
            double outerRingR = 0.0;
            double innerRingR = double.MaxValue;
            double minInitialR = double.MaxValue;
            double matchedCurR = -1.0;
            double bestOrigDiff = double.MaxValue;

            foreach (var cv in allCurves)
            {
                if (cv.WorldCenter.DistanceTo(centerPt) > 15.0) continue;
                outerRingR = Math.Max(outerRingR, cv.WorldRadius);
                innerRingR = Math.Min(innerRingR, cv.WorldRadius);
                minInitialR = Math.Min(minInitialR, cv.InitialWorldRadius);
                double origDiff = Math.Abs(cv.InitialWorldRadius - expectedOrigR);
                if (origDiff < bestOrigDiff)
                {
                    bestOrigDiff = origDiff;
                    matchedCurR = cv.WorldRadius;
                }
            }
            // Kích thước đã được neo lại sau lệnh trước (988 -> 790 kéo cả vành, 1038 thành 840): số đo hiện tại khớp bán kính
            // HIỆN TẠI của một vòng, không khớp bán kính gốc -> đúng vòng đó, dùng bán kính gốc của nó để biết vòng trong/ngoài.
            if (bestOrigDiff > 1.0 && batchState != null && batchState.DeformedCenters.Contains(centerKey))
            {
                double bestCur = 1.0;
                foreach (var cv in allCurves)
                {
                    if (cv.WorldCenter.DistanceTo(centerPt) > 15.0) continue;
                    double cd = Math.Abs(cv.WorldRadius - expectedOrigR);
                    if (cd >= bestCur) continue;
                    bestCur = cd;
                    matchedCurR = cv.WorldRadius;
                    bestOrigDiff = 0.0;
                    expectedOrigR = cv.InitialWorldRadius;
                }
            }
            if (innerRingR == double.MaxValue) innerRingR = Math.Max(50.0, expectedOrigR - 30.0);
            if (outerRingR < innerRingR) outerRingR = Math.Max(innerRingR, expectedOrigR);
            if (minInitialR == double.MaxValue) minInitialR = innerRingR;

            double minRecordedInit = minInitialR;
            if (batchState != null)
            {
                if (batchState.MinInitialRadiusByCenter.TryGetValue(centerKey, out double prevMinInit))
                    minRecordedInit = Math.Min(prevMinInit, minInitialR);
                batchState.MinInitialRadiusByCenter[centerKey] = minRecordedInit;
            }

            // Chống co/giãn cộng dồn nhiều lần trên cùng cụm đồng tâm:
            // tính deltaR thực tế còn thiếu dựa trên bán kính HIỆN TẠI của vòng khớp expectedOrigR.
            double actualDeltaR = (matchedCurR > 0 && bestOrigDiff <= Math.Max(20.0, expectedOrigR * 0.12))
                ? (targetR - matchedCurR)
                : deltaR;

            bool centerAlreadyDeformed = batchState != null && batchState.DeformedCenters.Contains(centerKey);
            bool isOuterRingAdjustmentOnly = centerAlreadyDeformed &&
                                             expectedOrigR > (minRecordedInit + 4.0) &&
                                             matchedCurR > (innerRingR + 3.0) &&
                                             Math.Abs(actualDeltaR) < 40.0;

            if (Math.Abs(actualDeltaR) >= 0.05)
            {
                if (isOuterRingAdjustmentOnly)
                {
                    ApplyProportionalRingBandShift(
                        tr, centerPt, innerRingR, matchedCurR, outerRingR, actualDeltaR,
                        isFixedInnerAnchor: true, scopeEntities, modifiedIds);
                }
                else
                {
                    ApplyUniformRadialToEntities(
                        tr, centerPt, actualDeltaR, innerRingR, outerRingR,
                        targetDim, scopeEntities, modifiedIds, summary, isBlockSubPass: false);
                }
                batchState?.DeformedCenters.Add(centerKey);
                summary?.Add(new ChangeSummaryEntry
                {
                    EntityHandle = targetDim.Handle.ToString(),
                    EntityType = targetDim.GetType().Name,
                    ChangeType = isOuterRingAdjustmentOnly ? "Concentric Outer Ring Adjustment" : "Universal Radial Root Change",
                    BeforeValue = $"{oldMeas:F2}mm",
                    AfterValue = $"{newMeas:F2}mm (dR={actualDeltaR:+F2;-F2;0.00}mm)"
                });
            }

            // Nếu chi tiết dạng cung quạt/vành (như Vòng La) có target_ring_thickness đồng bộ khi đổi bề dày 25->30
            // trong khi sheet đó chỉ ghi dim bán kính/đường kính ngoài -> co thêm vòng trong cho đủ độ dày mới.
            if (targetRingThickness.HasValue && targetRingThickness.Value > 1.0)
            {
                var updatedCurves = CollectConcentricCurves(tr, scopeEntities, batchState);
                double uInner = double.MaxValue, uOuter = 0.0;
                foreach (var cv in updatedCurves)
                {
                    if (cv.WorldCenter.DistanceTo(centerPt) > 15.0) continue;
                    uInner = Math.Min(uInner, cv.WorldRadius);
                    uOuter = Math.Max(uOuter, cv.WorldRadius);
                }
                if (uOuter > uInner + 1.0 && uOuter < double.MaxValue)
                {
                    double curT = uOuter - uInner;
                    double needDeltaInner = curT - targetRingThickness.Value; // tăng t (+5) => inner giảm (-5) khi giữ outer cố định
                    if (Math.Abs(needDeltaInner) >= 0.05 && Math.Abs(needDeltaInner) < 50.0)
                    {
                        ApplyProportionalRingBandShift(
                            tr, centerPt, uInner, uOuter, uOuter, needDeltaInner,
                            isFixedInnerAnchor: false, scopeEntities, modifiedIds);
                    }
                }
            }
        }

        private static void ApplyUniformRadialToEntities(
            Transaction tr,
            Point3d centerPt,
            double deltaR,
            double innerRingR,
            double outerRingR,
            Dimension? targetDim,
            List<Entity> scopeEntities,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry>? summary,
            bool isBlockSubPass)
        {
            double ringZoneThreshold = innerRingR * 0.65;
            double maxRadialEffect = outerRingR + 28.0;

            double newInnerR = Math.Max(30.0, innerRingR + deltaR);
            var ringJoints = RingJointSnapshot.Capture(scopeEntities, centerPt, innerRingR, outerRingR);

            // Lỗ / chi tiết nhỏ nằm ở VÙNG GIỮA của đế tròn (lỗ bắt chân, lỗ bắt trụ cách tâm < 55% bán kính ngoài) gắn với
            // chi tiết lắp ở giữa, không gắn với mép: đổi đường kính đế thì chúng giữ nguyên vị trí. Lỗ sát mép vẫn theo mép.
            // Ngưỡng 55% bán kính ngoài: lỗ gần tâm hơn hẳn gần mép (vòng bu lông R110 trên đế R240) là lỗ giữa.
            double centralKeepR = outerRingR >= 100.0 ? outerRingR * 0.55 : -1.0;
            bool IsCentralSmallFeature(Entity e)
            {
                if (centralKeepR <= 0) return false;
                if (e is Circle sc0)
                    return sc0.Radius <= 15.0 && sc0.Center.DistanceTo(centerPt) > 2.0 && sc0.Center.DistanceTo(centerPt) <= centralKeepR;
                if (e is Arc sa0)
                    return sa0.Radius <= 15.0 && sa0.Center.DistanceTo(centerPt) > 2.0 && sa0.Center.DistanceTo(centerPt) <= centralKeepR;
                if (e is Line sl0)
                    return sl0.Length <= 40.0 && sl0.StartPoint.DistanceTo(centerPt) <= centralKeepR && sl0.EndPoint.DistanceTo(centerPt) <= centralKeepR;
                if (e is Polyline sp0 && sp0.NumberOfVertices > 0 && sp0.Bounds != null)
                {
                    var ex0 = sp0.GeometricExtents;
                    if (Math.Max(ex0.MaxPoint.X - ex0.MinPoint.X, ex0.MaxPoint.Y - ex0.MinPoint.Y) > 40.0) return false;
                    for (int i = 0; i < sp0.NumberOfVertices; i++)
                        if (sp0.GetPoint3dAt(i).DistanceTo(centerPt) > centralKeepR) return false;
                    return true;
                }
                return false;
            }

            var horizHoleTargetX = new Dictionary<double, double>();
            var vertHoleTargetY = new Dictionary<double, double>();
            var horizDistinctPos = new List<double>();
            var vertDistinctPos = new List<double>();

            if (!isBlockSubPass)
            {
                foreach (var ent in scopeEntities)
                {
                    if (ent is Circle hc && hc.Radius <= 15.0 && !IsCentralSmallFeature(hc))
                    {
                        double dc = hc.Center.DistanceTo(centerPt);
                        if (dc > 30.0 && dc <= innerRingR - 15.0)
                        {
                            if (Math.Abs(hc.Center.Y - centerPt.Y) <= 25.0)
                            {
                                double cxExact = hc.Center.X;
                                if (!horizDistinctPos.Exists(x => Math.Abs(x - cxExact) < 1.5)) horizDistinctPos.Add(cxExact);
                            }
                            else if (Math.Abs(hc.Center.X - centerPt.X) <= 25.0)
                            {
                                double cyExact = hc.Center.Y;
                                if (!vertDistinctPos.Exists(y => Math.Abs(y - cyExact) < 1.5)) vertDistinctPos.Add(cyExact);
                            }
                        }
                    }
                }
            }

            void BuildUniformCrossbarMap(List<double> sortedCoords, double axisOrigin, Dictionary<double, double> mapOut)
            {
                if (sortedCoords.Count < 2) return;
                sortedCoords.Sort();
                double oldMin = sortedCoords[0];
                double oldMax = sortedCoords[sortedCoords.Count - 1];
                double edgeDistMin = Math.Max(30.0, innerRingR - Math.Abs(oldMin - axisOrigin));
                double edgeDistMax = Math.Max(30.0, innerRingR - Math.Abs(oldMax - axisOrigin));
                double newMin = axisOrigin - Math.Max(30.0, newInnerR - edgeDistMin);
                double newMax = axisOrigin + Math.Max(30.0, newInnerR - edgeDistMax);

                var negSide = sortedCoords.FindAll(v => v < axisOrigin - 10.0);
                var posSide = sortedCoords.FindAll(v => v > axisOrigin + 10.0);
                if (negSide.Count > 0 && posSide.Count > 0)
                {
                    int nNeg = negSide.Count;
                    for (int i = 0; i < nNeg; i++)
                    {
                        double frac = (double)i / nNeg;
                        double rawCoord = newMin + frac * (axisOrigin - newMin);
                        mapOut[negSide[i]] = Math.Round(rawCoord, 6);
                    }
                    int nPos = posSide.Count;
                    for (int i = 0; i < nPos; i++)
                    {
                        double frac = (double)(i + 1) / nPos;
                        double rawCoord = axisOrigin + frac * (newMax - axisOrigin);
                        mapOut[posSide[i]] = Math.Round(rawCoord, 6);
                    }
                    return;
                }

                int intervals = sortedCoords.Count - 1;
                for (int i = 0; i < sortedCoords.Count; i++)
                {
                    double frac = (double)i / intervals;
                    double rawCoord = newMin + frac * (newMax - newMin);
                    mapOut[sortedCoords[i]] = Math.Round(rawCoord, 6);
                }
            }
            BuildUniformCrossbarMap(horizDistinctPos, centerPt.X, horizHoleTargetX);
            BuildUniformCrossbarMap(vertDistinctPos, centerPt.Y, vertHoleTargetY);

            // Bảo vệ & đồng bộ nguyên cụm Balloon callout (số 5, 6, 7 + vòng tròn + leader) trước khi co giãn vòng tròn
            var calloutHandledIds = new HashSet<ObjectId>();
            if (!isBlockSubPass)
            {
                foreach (var bEnt in scopeEntities)
                {
                    if (bEnt is not Circle bc || bc.IsErased || bc.Radius < 12.0 || bc.Radius > 42.0) continue;
                    var enclosedTexts = new List<Entity>();
                    foreach (var tEnt in scopeEntities)
                    {
                        if (tEnt.IsErased || tEnt.Bounds == null) continue;
                        if (tEnt is DBText dbt)
                        {
                            string s = (dbt.TextString ?? string.Empty).Trim();
                            if (s.Length == 0 || s.Length > 4) continue;
                            var te = dbt.GeometricExtents;
                            Point3d tc = new Point3d((te.MinPoint.X + te.MaxPoint.X) * 0.5, (te.MinPoint.Y + te.MaxPoint.Y) * 0.5, 0);
                            if (tc.DistanceTo(bc.Center) <= bc.Radius + 2.0) enclosedTexts.Add(dbt);
                        }
                        else if (tEnt is MText mt)
                        {
                            string s = (mt.Text ?? string.Empty).Trim();
                            if (s.Length == 0 || s.Length > 4) continue;
                            var te = mt.GeometricExtents;
                            Point3d tc = new Point3d((te.MinPoint.X + te.MaxPoint.X) * 0.5, (te.MinPoint.Y + te.MaxPoint.Y) * 0.5, 0);
                            if (tc.DistanceTo(bc.Center) <= bc.Radius + 2.0) enclosedTexts.Add(mt);
                        }
                    }
                    if (enclosedTexts.Count == 0) continue;

                    var attachedLeaders = new List<Leader>();
                    Point3d? ringTipPt = null;
                    double bestTipDist = 0.0;
                    foreach (var lEnt in scopeEntities)
                    {
                        if (lEnt is not Leader ldr || ldr.IsErased || ldr.NumVertices < 2) continue;
                        bool touchesBalloon = false;
                        for (int vi = 0; vi < ldr.NumVertices; vi++)
                        {
                            if (ldr.VertexAt(vi).DistanceTo(bc.Center) <= bc.Radius + 10.0)
                            {
                                touchesBalloon = true;
                                break;
                            }
                        }
                        if (!touchesBalloon) continue;
                        attachedLeaders.Add(ldr);
                        for (int vi = 0; vi < ldr.NumVertices; vi++)
                        {
                            Point3d vp = ldr.VertexAt(vi);
                            double dc = vp.DistanceTo(centerPt);
                            if (vp.DistanceTo(bc.Center) > bc.Radius + 10.0 && dc > bestTipDist)
                            {
                                bestTipDist = dc;
                                ringTipPt = vp;
                            }
                        }
                    }

                    calloutHandledIds.Add(bc.ObjectId);
                    foreach (var te in enclosedTexts) calloutHandledIds.Add(te.ObjectId);
                    foreach (var le in attachedLeaders) calloutHandledIds.Add(le.ObjectId);

                    bool pointsToRing = bc.Center.DistanceTo(centerPt) > ringZoneThreshold ||
                                        (ringTipPt.HasValue && bestTipDist >= innerRingR - 25.0);
                    if (pointsToRing && !modifiedIds.Contains(bc.ObjectId))
                    {
                        Point3d anchorPt = ringTipPt ?? bc.Center;
                        Vector3d rigidShift = MoveRadially(anchorPt, centerPt, deltaR) - anchorPt;
                        Point3d newCenter = bc.Center + rigidShift;
                        double safeMaxR = Math.Max(80.0, newInnerR - bc.Radius - 16.0);
                        double curR = newCenter.DistanceTo(centerPt);
                        double targetBalloonR = Math.Min(curR, safeMaxR);

                        bool HasBalloonOrBarCollision(Point3d candCenter)
                        {
                            if (Math.Abs(candCenter.X - centerPt.X) < bc.Radius + 22.0 ||
                                Math.Abs(candCenter.Y - centerPt.Y) < bc.Radius + 22.0)
                                return true;
                            foreach (var oEnt in scopeEntities)
                            {
                                if (oEnt is Circle oc && !oc.IsErased && oc.ObjectId != bc.ObjectId &&
                                    oc.Radius >= 12.0 && oc.Radius <= 42.0)
                                {
                                    if (candCenter.DistanceTo(oc.Center) < bc.Radius + oc.Radius + 16.0)
                                        return true;
                                }
                            }
                            return false;
                        }

                        if (HasBalloonOrBarCollision(newCenter) || curR > safeMaxR)
                        {
                            double baseAng = Math.Atan2(newCenter.Y - centerPt.Y, newCenter.X - centerPt.X);
                            double[] angOffsetsDeg = new[] { 0.0, 18.0, -18.0, 28.0, -28.0, 38.0, -38.0, 50.0, -50.0 };
                            foreach (double deg in angOffsetsDeg)
                            {
                                double ang = baseAng + (deg * Math.PI / 180.0);
                                Point3d cand = centerPt + new Vector3d(Math.Cos(ang) * targetBalloonR, Math.Sin(ang) * targetBalloonR, 0);
                                if (!HasBalloonOrBarCollision(cand))
                                {
                                    newCenter = cand;
                                    break;
                                }
                            }
                        }

                        Vector3d centerShift = newCenter - bc.Center;
                        Matrix3d dispText = Matrix3d.Displacement(centerShift);
                        if (!bc.IsWriteEnabled) bc.UpgradeOpen();
                        bc.TransformBy(dispText);
                        bc.RecordGraphicsModified(true);
                        modifiedIds.Add(bc.ObjectId);
                        foreach (var te in enclosedTexts)
                        {
                            if (!te.IsWriteEnabled) te.UpgradeOpen();
                            te.TransformBy(dispText);
                            te.RecordGraphicsModified(true);
                            modifiedIds.Add(te.ObjectId);
                        }
                        foreach (var le in attachedLeaders)
                        {
                            if (!le.IsWriteEnabled) le.UpgradeOpen();
                            for (int vi = 0; vi < le.NumVertices; vi++)
                            {
                                Point3d vp = le.VertexAt(vi);
                                bool isTailAtBalloon = vp.DistanceTo(bc.Center - centerShift) <= bc.Radius + 10.0;
                                if (isTailAtBalloon)
                                {
                                    Vector3d tipToCenter = (ringTipPt ?? newCenter) + rigidShift - newCenter;
                                    Vector3d dir = tipToCenter.Length > 1e-4 ? tipToCenter.GetNormal() : Vector3d.XAxis;
                                    le.SetVertexAt(vi, newCenter + dir * bc.Radius);
                                }
                                else
                                {
                                    le.SetVertexAt(vi, MoveRadially(vp, centerPt, deltaR));
                                }
                            }
                            le.RecordGraphicsModified(true);
                            modifiedIds.Add(le.ObjectId);
                        }
                    }
                }
            }

            var flatBarZones = !isBlockSubPass ? CollectFlatBarZones(scopeEntities) : new List<(Extents3d Box, bool IsHoriz)>();
            var allEndpointCoords = new List<Point3d>();
            if (!isBlockSubPass)
            {
                foreach (var e in scopeEntities)
                {
                    if (e is Line ln)
                    {
                        allEndpointCoords.Add(ln.StartPoint);
                        allEndpointCoords.Add(ln.EndPoint);
                    }
                    else if (e is Arc ar)
                    {
                        allEndpointCoords.Add(ar.StartPoint);
                        allEndpointCoords.Add(ar.EndPoint);
                    }
                    else if (e is Polyline plE)
                    {
                        for (int vi = 0; vi < plE.NumberOfVertices; vi++)
                            allEndpointCoords.Add(plE.GetPoint3dAt(vi));
                    }
                }
            }

            bool SharesVertexWithOther(Point3d p)
            {
                int hits = 0;
                foreach (var ep in allEndpointCoords)
                {
                    if (ep.DistanceTo(p) <= 1.2)
                    {
                        hits++;
                        if (hits >= 2) return true;
                    }
                }
                return false;
            }

            foreach (var ent in scopeEntities)
            {
                if (calloutHandledIds.Contains(ent.ObjectId)) continue;
                if (IsCentralSmallFeature(ent)) continue;
                if (ent is Circle c)
                {
                    double distCenter = c.Center.DistanceTo(centerPt);
                    if (distCenter > maxRadialEffect) continue;
                    if (distCenter <= 15.0 && c.Radius > 40.0)
                    {
                        double oldR = c.Radius;
                        double newR = Math.Max(5.0, oldR + deltaR);
                        c.Radius = newR;
                        c.RecordGraphicsModified(true);
                        modifiedIds.Add(c.ObjectId);
                    }
                    else if (distCenter > ringZoneThreshold)
                    {
                        c.Center = MoveRadially(c.Center, centerPt, deltaR);
                        c.RecordGraphicsModified(true);
                        modifiedIds.Add(c.ObjectId);
                    }
                    else if (!isBlockSubPass && distCenter > 30.0)
                    {
                        bool mapped = false;
                        if (Math.Abs(c.Center.Y - centerPt.Y) <= 25.0)
                        {
                            foreach (var kv in horizHoleTargetX)
                            {
                                if (Math.Abs(c.Center.X - kv.Key) < 1.5)
                                {
                                    c.Center = new Point3d(kv.Value, c.Center.Y, c.Center.Z);
                                    c.RecordGraphicsModified(true);
                                    modifiedIds.Add(c.ObjectId);
                                    mapped = true;
                                    break;
                                }
                            }
                        }
                        else if (Math.Abs(c.Center.X - centerPt.X) <= 25.0)
                        {
                            foreach (var kv in vertHoleTargetY)
                            {
                                if (Math.Abs(c.Center.Y - kv.Key) < 1.5)
                                {
                                    c.Center = new Point3d(c.Center.X, kv.Value, c.Center.Z);
                                    c.RecordGraphicsModified(true);
                                    modifiedIds.Add(c.ObjectId);
                                    mapped = true;
                                    break;
                                }
                            }
                        }

                        if (!mapped)
                        {
                            double rFrac = Math.Clamp(distCenter / Math.Max(1.0, innerRingR), 0.0, 1.0);
                            if (distCenter >= innerRingR - 110.0)
                            {
                                c.Center = MoveRadially(c.Center, centerPt, deltaR);
                                c.RecordGraphicsModified(true);
                                modifiedIds.Add(c.ObjectId);
                            }
                            else if (distCenter >= 120.0)
                            {
                                c.Center = MoveRadially(c.Center, centerPt, deltaR * rFrac);
                                c.RecordGraphicsModified(true);
                                modifiedIds.Add(c.ObjectId);
                            }
                        }
                    }
                }
                else if (ent is Arc a)
                {
                    double distCenter = a.Center.DistanceTo(centerPt);
                    if (distCenter > maxRadialEffect) continue;
                    if (distCenter <= 15.0 && a.Radius > 40.0)
                    {
                        double oldR = a.Radius;
                        double newR = Math.Max(5.0, oldR + deltaR);
                        a.Radius = newR;
                        a.RecordGraphicsModified(true);
                        modifiedIds.Add(a.ObjectId);
                    }
                    else if (distCenter > ringZoneThreshold)
                    {
                        a.Center = MoveRadially(a.Center, centerPt, deltaR);
                        a.RecordGraphicsModified(true);
                        modifiedIds.Add(a.ObjectId);
                    }
                }
                else if (ent is Polyline pl)
                {
                    bool hasBulge = false;
                    double minR = double.MaxValue;
                    double maxR = 0.0;
                    double avgR = 0.0;
                    for (int i = 0; i < pl.NumberOfVertices; i++)
                    {
                        if (Math.Abs(pl.GetBulgeAt(i)) > 1e-4) hasBulge = true;
                        double d = pl.GetPoint3dAt(i).DistanceTo(centerPt);
                        minR = Math.Min(minR, d);
                        maxR = Math.Max(maxR, d);
                        avgR += d;
                    }
                    if (pl.NumberOfVertices > 0) avgR /= pl.NumberOfVertices;
                    if (minR > maxRadialEffect) continue;

                    Point3d plCentroid = GetPolylineCentroid(pl);
                    double plSpan = pl.Bounds != null
                        ? Math.Max(pl.GeometricExtents.MaxPoint.X - pl.GeometricExtents.MinPoint.X,
                                   pl.GeometricExtents.MaxPoint.Y - pl.GeometricExtents.MinPoint.Y)
                        : 0.0;
                    if (hasBulge && avgR > 50.0 && (maxR - minR) < 80.0 && pl.NumberOfVertices >= 2)
                    {
                        for (int i = 0; i < pl.NumberOfVertices; i++)
                        {
                            Point3d np = MoveRadially(pl.GetPoint3dAt(i), centerPt, deltaR);
                            pl.SetPointAt(i, new Point2d(np.X, np.Y));
                        }
                        pl.RecordGraphicsModified(true);
                        modifiedIds.Add(pl.ObjectId);
                    }
                    else if (minR >= ringZoneThreshold && (maxR - minR) < 120.0 &&
                             plCentroid.DistanceTo(centerPt) >= ringZoneThreshold * 0.5 && plSpan <= 200.0)
                    {
                        Vector3d radialShift = MoveRadially(plCentroid, centerPt, deltaR) - plCentroid;
                        pl.TransformBy(Matrix3d.Displacement(radialShift));
                        pl.RecordGraphicsModified(true);
                        modifiedIds.Add(pl.ObjectId);
                    }
                    else
                    {
                        bool anyMoved = false;
                        for (int i = 0; i < pl.NumberOfVertices; i++)
                        {
                            Point3d pt = pl.GetPoint3dAt(i);
                            if (pt.DistanceTo(centerPt) >= ringZoneThreshold)
                            {
                                Point3d np = MoveRadiallyAlongDominantOrRadial(pt, centerPt, deltaR);
                                pl.SetPointAt(i, new Point2d(np.X, np.Y));
                                anyMoved = true;
                            }
                        }
                        if (anyMoved)
                        {
                            pl.RecordGraphicsModified(true);
                            modifiedIds.Add(pl.ObjectId);
                        }
                    }
                }
                else if (ent is Line line)
                {
                    double ds = line.StartPoint.DistanceTo(centerPt);
                    double de = line.EndPoint.DistanceTo(centerPt);
                    double minD = Math.Min(ds, de);
                    double maxD = Math.Max(ds, de);
                    if (minD > maxRadialEffect) continue;
                    double len = line.Length;

                    if (line.Bounds != null && TryMatchFlatBarZone(line.GeometricExtents, flatBarZones, out bool barIsHoriz))
                    {
                        bool touchedFlat = false;
                        if (ds >= ringZoneThreshold)
                        {
                            line.StartPoint = MoveFlatBarPoint(line.StartPoint, centerPt, deltaR, barIsHoriz);
                            touchedFlat = true;
                        }
                        if (de >= ringZoneThreshold)
                        {
                            line.EndPoint = MoveFlatBarPoint(line.EndPoint, centerPt, deltaR, barIsHoriz);
                            touchedFlat = true;
                        }
                        if (touchedFlat)
                        {
                            line.RecordGraphicsModified(true);
                            modifiedIds.Add(line.ObjectId);
                        }
                        continue;
                    }

                    bool connectedCorner = SharesVertexWithOther(line.StartPoint) || SharesVertexWithOther(line.EndPoint);
                    if (minD >= ringZoneThreshold && len <= 12.0 && !connectedCorner)
                    {
                        Point3d mid = line.StartPoint + ((line.EndPoint - line.StartPoint) * 0.5);
                        Vector3d radialShift = MoveRadially(mid, centerPt, deltaR) - mid;
                        line.StartPoint += radialShift;
                        line.EndPoint += radialShift;
                        line.RecordGraphicsModified(true);
                        modifiedIds.Add(line.ObjectId);
                    }
                    else if (minD >= ringZoneThreshold && len < 140.0 && connectedCorner)
                    {
                        // Move each endpoint radially so shared corners/notches with arcs stay welded at 0.00mm gap
                        line.StartPoint = MoveRadially(line.StartPoint, centerPt, deltaR);
                        line.EndPoint = MoveRadially(line.EndPoint, centerPt, deltaR);
                        line.RecordGraphicsModified(true);
                        modifiedIds.Add(line.ObjectId);
                    }
                    else if (minD >= ringZoneThreshold && len < 140.0)
                    {
                        Point3d mid = line.StartPoint + ((line.EndPoint - line.StartPoint) * 0.5);
                        Vector3d radialShift = MoveRadially(mid, centerPt, deltaR) - mid;
                        line.StartPoint += radialShift;
                        line.EndPoint += radialShift;
                        line.RecordGraphicsModified(true);
                        modifiedIds.Add(line.ObjectId);
                    }
                    else
                    {
                        bool touched = false;
                        bool isNearlyHorizOrVert =
                            Math.Abs(line.EndPoint.X - line.StartPoint.X) < 1.5 ||
                            Math.Abs(line.EndPoint.Y - line.StartPoint.Y) < 1.5;

                        if (ds >= ringZoneThreshold || (maxD >= ringZoneThreshold && ds > 40.0 && !isNearlyHorizOrVert))
                        {
                            line.StartPoint = (isNearlyHorizOrVert && len > 40.0)
                                ? MoveAxialEndpointFromCenter(line.StartPoint, centerPt, deltaR, line)
                                : MoveRadially(line.StartPoint, centerPt, deltaR);
                            touched = true;
                        }
                        if (de >= ringZoneThreshold || (maxD >= ringZoneThreshold && de > 40.0 && !isNearlyHorizOrVert))
                        {
                            line.EndPoint = (isNearlyHorizOrVert && len > 40.0)
                                ? MoveAxialEndpointFromCenter(line.EndPoint, centerPt, deltaR, line)
                                : MoveRadially(line.EndPoint, centerPt, deltaR);
                            touched = true;
                        }
                        if (touched)
                        {
                            line.RecordGraphicsModified(true);
                            modifiedIds.Add(line.ObjectId);
                        }
                    }
                }
                else if (!isBlockSubPass && ent is BlockReference blk)
                {
                    bool hasConcentricSubCurve = false;
                    bool nestedArrayOnRing = false;
                    int subBlkCount = 0;
                    Vector3d sumSubPos = Vector3d.ZAxis * 0.0;
                    var subEntities = new List<Entity>();
                    double scale = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                    if (tr.GetObject(blk.BlockTableRecord, OpenMode.ForWrite) is BlockTableRecord btr &&
                        !btr.IsFromExternalReference)
                    {
                        foreach (ObjectId subId in btr)
                        {
                            if (tr.GetObject(subId, OpenMode.ForWrite) is Entity sEnt && !sEnt.IsErased && sEnt is not Dimension)
                            {
                                subEntities.Add(sEnt);
                                if (sEnt is Arc sa && sa.Radius * scale >= 40.0 && sa.Center.TransformBy(blk.BlockTransform).DistanceTo(centerPt) <= 15.0)
                                    hasConcentricSubCurve = true;
                                else if (sEnt is Circle sc && sc.Radius * scale >= 40.0 && sc.Center.TransformBy(blk.BlockTransform).DistanceTo(centerPt) <= 15.0)
                                    hasConcentricSubCurve = true;
                                else if (sEnt is BlockReference subBlk)
                                {
                                    subBlkCount++;
                                    Point3d swPos = subBlk.Position.TransformBy(blk.BlockTransform);
                                    sumSubPos += new Vector3d(swPos.X, swPos.Y, 0);
                                    double dSub = swPos.DistanceTo(centerPt);
                                    if (dSub >= ringZoneThreshold * 0.75 && dSub <= maxRadialEffect)
                                        nestedArrayOnRing = true;
                                }
                            }
                        }
                    }

                    bool isSymmetricNestedArray = false;
                    if (!hasConcentricSubCurve && subBlkCount >= 2 && nestedArrayOnRing)
                    {
                        Point3d avgSubCenter = new Point3d(sumSubPos.X / subBlkCount, sumSubPos.Y / subBlkCount, centerPt.Z);
                        if (avgSubCenter.DistanceTo(centerPt) <= 30.0)
                            isSymmetricNestedArray = true;
                    }

                    Point3d localCenter = centerPt.TransformBy(blk.BlockTransform.Inverse());
                    bool spansNearCenter = false;
                    if (!hasConcentricSubCurve && subEntities.Count > 0 && blk.Position.DistanceTo(centerPt) <= 50.0)
                    {
                        double maxLocalDist = 0.0;
                        foreach (var sEnt in subEntities)
                        {
                            if (sEnt is Line sl)
                            {
                                maxLocalDist = Math.Max(maxLocalDist, Math.Max(sl.StartPoint.DistanceTo(localCenter), sl.EndPoint.DistanceTo(localCenter)));
                            }
                            else if (sEnt is Polyline spl)
                            {
                                for (int vi = 0; vi < spl.NumberOfVertices; vi++)
                                    maxLocalDist = Math.Max(maxLocalDist, spl.GetPoint3dAt(vi).DistanceTo(localCenter));
                            }
                        }
                        if (maxLocalDist * scale > innerRingR * 0.45)
                            spansNearCenter = true;
                    }

                    if (hasConcentricSubCurve && subEntities.Count > 0)
                    {
                        var subModified = new HashSet<ObjectId>();
                        ApplyUniformRadialToEntities(
                            tr,
                            localCenter,
                            deltaR / scale,
                            innerRingR / scale,
                            outerRingR / scale,
                            targetDim,
                            subEntities,
                            subModified,
                            summary,
                            isBlockSubPass: true);
                        if (subModified.Count > 0)
                        {
                            blk.RecordGraphicsModified(true);
                            modifiedIds.Add(blk.ObjectId);
                        }
                    }
                    else if (!hasConcentricSubCurve && (spansNearCenter || isSymmetricNestedArray) && outerRingR > 1.0 && !modifiedIds.Contains(blk.ObjectId))
                    {
                        // Co giãn lưới đường tâm chỉ gồm đoạn thẳng hướng tâm bằng phép TransformBy đồng đều trên BlockReference
                        // theo đúng vòng mục tiêu của TargetDim để vừa giữ AnchorBindings vừa khớp 800.00 / 889.00.
                        double refRayR = outerRingR;
                        if (targetDim != null)
                        {
                            double tOldR = (targetDim is RadialDimension)
                                ? DimensionAnchorBinder.SafeGetMeasurement(targetDim)
                                : DimensionAnchorBinder.SafeGetMeasurement(targetDim) * 0.5;
                            if (tOldR >= innerRingR * 0.85 && tOldR <= outerRingR * 1.15)
                                refRayR = tOldR;
                        }
                        double rRatio = Math.Max(0.15, Math.Min(5.0, (refRayR + deltaR) / refRayR));
                        double oldSc = blk.ScaleFactors.X;
                        if (tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord scaleBtr &&
                            scaleBtr.BlockScaling != BlockScaling.Any)
                        {
                            scaleBtr.UpgradeOpen();
                            scaleBtr.BlockScaling = BlockScaling.Any;
                        }
                        if (!blk.IsWriteEnabled) blk.UpgradeOpen();
                        blk.TransformBy(Matrix3d.Scaling(rRatio, centerPt));
                        blk.RecordGraphicsModified(true);
                        modifiedIds.Add(blk.ObjectId);
                        summary?.Add(new ChangeSummaryEntry
                        {
                            EntityHandle = blk.Handle.ToString(),
                            EntityType = "BlockReference",
                            ChangeType = "Radial Ray Block Scaled",
                            BeforeValue = $"sc={oldSc:F3} refR={refRayR:F1}",
                            AfterValue = $"sc={blk.ScaleFactors.X:F3} ratio={rRatio:F3}"
                        });
                    }
                    else if (blk.Position.DistanceTo(centerPt) > 30.0 && blk.Position.DistanceTo(centerPt) <= maxRadialEffect)
                    {
                        Vector3d shift = MoveRadially(blk.Position, centerPt, deltaR) - blk.Position;
                        blk.Position += shift;
                        blk.RecordGraphicsModified(true);
                        modifiedIds.Add(blk.ObjectId);
                    }
                }
            }

            ringJoints.Apply(deltaR, modifiedIds);
        }

        private static void ApplyProportionalRingBandShift(
            Transaction tr,
            Point3d centerPt,
            double innerR,
            double refOuterR,
            double outerMaxR,
            double deltaShift,
            bool isFixedInnerAnchor,
            List<Entity> scopeEntities,
            HashSet<ObjectId> modifiedIds)
        {
            double bandSpan = Math.Max(1.0, refOuterR - innerR);
            double bandLimitOuter = outerMaxR + 30.0;
            double bandLimitInner = Math.Max(15.0, innerR - 4.0);
            var flatBarZones = CollectFlatBarZones(scopeEntities);

            double WeightForRadius(double r)
            {
                if (isFixedInnerAnchor)
                {
                    if (r <= innerR + 1.0) return 0.0;
                    return Math.Clamp((r - innerR) / bandSpan, 0.0, 1.0);
                }
                else
                {
                    if (r >= refOuterR - 1.0) return 0.0;
                    return Math.Clamp((refOuterR - r) / bandSpan, 0.0, 1.0);
                }
            }

            void ShiftList(List<Entity> ents, Point3d cPt, double wScale, bool allowBlocks)
            {
                double bInner = innerR / wScale;
                double bRefOuter = refOuterR / wScale;
                double bMaxOuter = bandLimitOuter / wScale;
                double bMinInner = bandLimitInner / wScale;
                double bSpan = Math.Max(1.0, bRefOuter - bInner);
                double lDelta = deltaShift / wScale;

                double LocalWeight(double r) => isFixedInnerAnchor
                    ? (r <= bInner + (1.0 / wScale) ? 0.0 : Math.Clamp((r - bInner) / bSpan, 0.0, 1.0))
                    : (r >= bRefOuter - (1.0 / wScale) ? 0.0 : Math.Clamp((bRefOuter - r) / bSpan, 0.0, 1.0));

                // Mối ghép bậc ở đầu cung 1/4: mỗi đầu cung giữ khoảng cách tới trục, nét bậc đi theo đúng đầu cung của nó
                var bandJoints = RingJointSnapshot.Capture(ents, cPt, bInner, Math.Max(bRefOuter, outerMaxR / wScale));

                // Đoạn THẲNG nối tiếp cung (chân thẳng của tấm vòm, cánh thẳng của thanh la cong): không nằm trên vòng tròn nên
                // không được dời theo hướng tâm từng đầu (chân bị nghiêng, dài 75 thành 74.908). Đoạn chạm đầu cung bị nong
                // được tịnh tiến nguyên đoạn theo đúng lượng dời của đầu cung đó; nét nối hai chân (đáy chân) chỉ dời đầu chạm.
                var junctions = new List<(Point3d P, Vector3d Shift)>();
                foreach (var ent in ents)
                {
                    if (ent is not Arc ja) continue;
                    if (ja.Center.DistanceTo(cPt) > 15.0 / wScale || ja.Radius <= 40.0 / wScale) continue;
                    double jw = LocalWeight(ja.Radius);
                    double newR = Math.Max(5.0, ja.Radius + lDelta * jw);
                    foreach (var jp in new[] { ja.StartPoint, ja.EndPoint })
                    {
                        Vector3d rv = jp - ja.Center;
                        if (rv.Length < 1e-6) continue;
                        junctions.Add((jp, (ja.Center + rv.GetNormal() * newR) - jp));
                    }
                }
                var lineTranslate = new Dictionary<ObjectId, Vector3d>();
                var secondJunctions = new List<(Point3d P, Vector3d Shift)>();
                if (junctions.Count > 0)
                {
                    double jTol = 0.05 / wScale;
                    foreach (var ent in ents)
                    {
                        if (ent is not Line jl) continue;
                        foreach (var j in junctions)
                        {
                            bool atS = jl.StartPoint.DistanceTo(j.P) <= jTol, atE = jl.EndPoint.DistanceTo(j.P) <= jTol;
                            if (!atS && !atE) continue;
                            lineTranslate[jl.ObjectId] = j.Shift;
                            secondJunctions.Add((atS ? jl.EndPoint : jl.StartPoint, j.Shift));
                            break;
                        }
                    }
                }

                foreach (var ent in ents)
                {
                    if (ent is Line tl && (lineTranslate.Count > 0 || secondJunctions.Count > 0))
                    {
                        if (lineTranslate.TryGetValue(tl.ObjectId, out Vector3d tv))
                        {
                            if (tv.Length > 1e-9)
                            {
                                tl.StartPoint += tv;
                                tl.EndPoint += tv;
                                tl.RecordGraphicsModified(true);
                                modifiedIds.Add(tl.ObjectId);
                            }
                            continue;
                        }
                        double jTol2 = 0.05 / wScale;
                        bool touched2 = false;
                        Point3d s0 = tl.StartPoint, e0 = tl.EndPoint;
                        foreach (var sj in secondJunctions)
                        {
                            if (s0.DistanceTo(sj.P) <= jTol2) { tl.StartPoint = s0 + sj.Shift; touched2 = true; }
                            else if (e0.DistanceTo(sj.P) <= jTol2) { tl.EndPoint = e0 + sj.Shift; touched2 = true; }
                        }
                        foreach (var j in junctions)
                        {
                            if (s0.DistanceTo(j.P) <= jTol2 || e0.DistanceTo(j.P) <= jTol2) touched2 = true;
                        }
                        if (touched2)
                        {
                            if (tl.StartPoint.DistanceTo(s0) > 1e-9 || tl.EndPoint.DistanceTo(e0) > 1e-9)
                            {
                                tl.RecordGraphicsModified(true);
                                modifiedIds.Add(tl.ObjectId);
                            }
                            continue;
                        }
                        // Đoạn thẳng nằm trong dải vành nhưng không nối vào đầu cung nào, mà có đầu chạm nét đã tịnh tiến: giữ nguyên
                    }
                    if (!isFixedInnerAnchor && flatBarZones.Count > 0 && ent.Bounds != null &&
                        TryMatchFlatBarZone(ent.GeometricExtents, flatBarZones, out _))
                    {
                        continue;
                    }
                    if (ent is Circle c)
                    {
                        double dc = c.Center.DistanceTo(cPt);
                        if (dc <= 15.0 / wScale && c.Radius > 40.0 / wScale)
                        {
                            double w = LocalWeight(c.Radius);
                            if (w > 1e-3)
                            {
                                c.Radius = Math.Max(5.0, c.Radius + lDelta * w);
                                c.RecordGraphicsModified(true);
                                modifiedIds.Add(c.ObjectId);
                            }
                        }
                        else if (dc >= bMinInner && dc <= bMaxOuter && c.Radius < 35.0 / wScale)
                        {
                            double w = LocalWeight(dc);
                            if (w > 1e-3)
                            {
                                c.Center = MoveRadially(c.Center, cPt, lDelta * w);
                                c.RecordGraphicsModified(true);
                                modifiedIds.Add(c.ObjectId);
                            }
                        }
                    }
                    else if (ent is Arc a)
                    {
                        double dc = a.Center.DistanceTo(cPt);
                        if (dc <= 15.0 / wScale && a.Radius > 40.0 / wScale)
                        {
                            double w = LocalWeight(a.Radius);
                            if (w > 1e-3)
                            {
                                a.Radius = Math.Max(5.0, a.Radius + lDelta * w);
                                a.RecordGraphicsModified(true);
                                modifiedIds.Add(a.ObjectId);
                            }
                        }
                        else if (dc >= bMinInner && dc <= bMaxOuter)
                        {
                            double w = LocalWeight(dc);
                            if (w > 1e-3)
                            {
                                a.Center = MoveRadially(a.Center, cPt, lDelta * w);
                                a.RecordGraphicsModified(true);
                                modifiedIds.Add(a.ObjectId);
                            }
                        }
                    }
                    else if (ent is Line line)
                    {
                        double ds = line.StartPoint.DistanceTo(cPt);
                        double de = line.EndPoint.DistanceTo(cPt);
                        if (Math.Min(ds, de) >= bMinInner && Math.Max(ds, de) <= bMaxOuter)
                        {
                            double ws = LocalWeight(ds);
                            double we = LocalWeight(de);
                            if (ws > 1e-3 || we > 1e-3)
                            {
                                if (ws > 1e-3) line.StartPoint = MoveRadially(line.StartPoint, cPt, lDelta * ws);
                                if (we > 1e-3) line.EndPoint = MoveRadially(line.EndPoint, cPt, lDelta * we);
                                line.RecordGraphicsModified(true);
                                modifiedIds.Add(line.ObjectId);
                            }
                        }
                    }
                    else if (ent is Polyline pl && pl.NumberOfVertices >= 2)
                    {
                        double plMin = double.MaxValue, plMax = 0.0;
                        for (int vi = 0; vi < pl.NumberOfVertices; vi++)
                        {
                            double d = pl.GetPoint3dAt(vi).DistanceTo(cPt);
                            plMin = Math.Min(plMin, d);
                            plMax = Math.Max(plMax, d);
                        }
                        if (plMin >= bMinInner && plMax <= bMaxOuter)
                        {
                            bool touched = false;
                            for (int vi = 0; vi < pl.NumberOfVertices; vi++)
                            {
                                Point3d pt = pl.GetPoint3dAt(vi);
                                double w = LocalWeight(pt.DistanceTo(cPt));
                                if (w > 1e-3)
                                {
                                    Point3d np = MoveRadially(pt, cPt, lDelta * w);
                                    pl.SetPointAt(vi, new Point2d(np.X, np.Y));
                                    touched = true;
                                }
                            }
                            if (touched) { pl.RecordGraphicsModified(true); modifiedIds.Add(pl.ObjectId); }
                        }
                    }
                    else if (allowBlocks && ent is BlockReference blk)
                    {
                        double scale = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                        bool hasRingCurve = false;
                        var subEnts = new List<Entity>();
                        if (tr.GetObject(blk.BlockTableRecord, OpenMode.ForWrite) is BlockTableRecord btr && !btr.IsFromExternalReference)
                        {
                            foreach (ObjectId sid in btr)
                            {
                                if (tr.GetObject(sid, OpenMode.ForWrite) is Entity sEnt && !sEnt.IsErased && sEnt is not Dimension)
                                {
                                    subEnts.Add(sEnt);
                                    if (sEnt is Arc sa && sa.Radius * scale >= 40.0 && sa.Center.TransformBy(blk.BlockTransform).DistanceTo(centerPt) <= 15.0)
                                        hasRingCurve = true;
                                    else if (sEnt is Circle sc && sc.Radius * scale >= 40.0 && sc.Center.TransformBy(blk.BlockTransform).DistanceTo(centerPt) <= 15.0)
                                        hasRingCurve = true;
                                }
                            }
                        }
                        if (hasRingCurve && subEnts.Count > 0)
                        {
                            int beforeCnt = modifiedIds.Count;
                            ShiftList(subEnts, centerPt.TransformBy(blk.BlockTransform.Inverse()), scale, allowBlocks: false);
                            if (modifiedIds.Count > beforeCnt)
                            {
                                blk.RecordGraphicsModified(true);
                                modifiedIds.Add(blk.ObjectId);
                            }
                        }
                        else if (blk.Position.DistanceTo(centerPt) >= bandLimitInner && blk.Position.DistanceTo(centerPt) <= bandLimitOuter)
                        {
                            double wb = WeightForRadius(blk.Position.DistanceTo(centerPt));
                            if (wb > 1e-3)
                            {
                                Vector3d shift = MoveRadially(blk.Position, centerPt, deltaShift * wb) - blk.Position;
                                blk.Position += shift;
                                blk.RecordGraphicsModified(true);
                                modifiedIds.Add(blk.ObjectId);
                            }
                        }
                    }
                }
                bandJoints.Apply(r => lDelta * LocalWeight(r), modifiedIds);
            }

            ShiftList(scopeEntities, centerPt, 1.0, allowBlocks: true);
        }

        private static bool TryApplyConcentricWallThicknessOffset(
            Transaction tr,
            Point3d p1,
            Point3d p2,
            Vector3d axis,
            double oldMeas,
            double targetThickness,
            double deltaTotal,
            Dimension targetDim,
            List<Entity> scopeEntities,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry>? summary)
        {
            if (oldMeas <= 1.0 || oldMeas > 150.0) return false;

            var allCurves = CollectConcentricCurves(tr, scopeEntities, null);
            var groups = new List<(Point3d Center, List<double> Radii)>();
            foreach (var cv in allCurves)
            {
                if (cv.WorldRadius <= 60.0) continue;
                var grp = groups.Find(g => g.Center.DistanceTo(cv.WorldCenter) < 12.0);
                if (grp.Radii != null) grp.Radii.Add(cv.WorldRadius);
                else groups.Add((cv.WorldCenter, new List<double> { cv.WorldRadius }));
            }

            foreach (var g in groups)
            {
                if (g.Radii.Count < 2) continue;
                Point3d centerPt = g.Center;
                double d1 = p1.DistanceTo(centerPt);
                double d2 = p2.DistanceTo(centerPt);
                double minR = Math.Min(d1, d2);
                double maxR = Math.Max(d1, d2);
                if (minR < 50.0 || maxR > 2500.0) continue;
                if (Math.Abs((maxR - minR) - oldMeas) > 5.0) continue;

                Point3d mid = p1 + ((p2 - p1) * 0.5);
                Vector3d radDir = (mid - centerPt);
                if (radDir.Length < 10.0) continue;
                if (Math.Abs(radDir.GetNormal().DotProduct(axis)) < 0.85) continue;

                var sortedR = new List<double>();
                foreach (double rr in g.Radii)
                {
                    if (!sortedR.Exists(x => Math.Abs(x - rr) < 0.5)) sortedR.Add(rr);
                }
                sortedR.Sort();

                double matchedInnerR = minR;
                double matchedOuterR = maxR;
                // Hai chân kích thước phải NẰM TRÊN hai cung (sai lệch nhỏ), không chỉ "gần" cung: thanh la cong có nhiều cung
                // đồng tâm bề rộng khác (vd 35) dễ bị nhận nhầm là vành cần nong ra.
                bool hasCurrentPair = sortedR.Exists(x => Math.Abs(x - minR) < 0.6) &&
                                      sortedR.Exists(x => Math.Abs(x - maxR) < 0.6);
                if (!hasCurrentPair && sortedR.Count >= 2)
                {
                    double bestDiff = double.MaxValue;
                    for (int ri = 0; ri < sortedR.Count; ri++)
                    {
                        for (int rj = ri + 1; rj < sortedR.Count; rj++)
                        {
                            double gap = sortedR[rj] - sortedR[ri];
                            if (Math.Abs(gap - oldMeas) <= 0.3)
                            {
                                double distToOrig = Math.Abs(sortedR[ri] - minR);
                                if (distToOrig < bestDiff)
                                {
                                    bestDiff = distToOrig;
                                    matchedInnerR = sortedR[ri];
                                    matchedOuterR = sortedR[rj];
                                    hasCurrentPair = true;
                                }
                            }
                        }
                    }
                }
                if (!hasCurrentPair) continue;

                double currentRingThickness = matchedOuterR - matchedInnerR;
                if (Math.Abs(currentRingThickness - oldMeas) > 0.3) continue; // bề dày vành khác số đo kích thước: không phải vành này
                double actualDelta = targetThickness - currentRingThickness;
                if (Math.Abs(actualDelta) < 0.05) return true;

                double maxAllR = sortedR[sortedR.Count - 1];
                int beforeCount = modifiedIds.Count;
                ApplyProportionalRingBandShift(
                    tr, centerPt, matchedInnerR, matchedOuterR, maxAllR, actualDelta,
                    isFixedInnerAnchor: true, scopeEntities, modifiedIds);

                int changed = modifiedIds.Count - beforeCount;
                if (changed > 0)
                {
                    summary?.Add(new ChangeSummaryEntry
                    {
                        EntityHandle = targetDim.Handle.ToString(),
                        EntityType = targetDim.GetType().Name,
                        ChangeType = "Concentric Ring Wall Thickness Offset",
                        BeforeValue = $"{currentRingThickness:F2}mm",
                        AfterValue = $"{targetThickness:F2}mm ({changed} ring entities)"
                    });
                    return true;
                }
            }

            return false;
        }

        private static List<Entity> FilterLinearViewIsland(
            List<Entity> scopeEntities,
            Dimension targetDim,
            Point3d p1,
            Point3d p2,
            HashSet<ObjectId>? keepIds = null)
        {
            if (scopeEntities.Count <= 3) return scopeEntities;

            double pad = 8.0;
            double dimMinX = Math.Min(p1.X, p2.X);
            double dimMaxX = Math.Max(p1.X, p2.X);
            double dimMinY = Math.Min(p1.Y, p2.Y);
            double dimMaxY = Math.Max(p1.Y, p2.Y);
            double chordSpan = Math.Max(40.0, p1.DistanceTo(p2));
            bool dimIsAxisAligned = Math.Abs(p2.X - p1.X) <= 12.0 || Math.Abs(p2.Y - p1.Y) <= 12.0;

            int n = scopeEntities.Count;
            var geomIndices = new List<int>();
            var geomBoxes = new Dictionary<int, (double MinX, double MinY, double MaxX, double MaxY)>();

            for (int i = 0; i < n; i++)
            {
                var ent = scopeEntities[i];
                if (ent == null || ent.IsErased || ent.Bounds == null) continue;
                if (ent is DBText || ent is MText || ent is Leader || ent is MLeader) continue;
                if (ent is Ray || ent is Xline) continue;

                var ext = ent.GeometricExtents;
                double w = ext.MaxPoint.X - ext.MinPoint.X;
                double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (w > 3200.0 || h > 2400.0) continue; // Bỏ qua khung viền bản vẽ nếu lỡ dính vào scope
                // Loại bỏ nét nghiêng 3D isometric dài rời rạc khi Dim là hình chiếu vuông góc 2D
                if (dimIsAxisAligned && ent is Line lnIso)
                {
                    double ldx = Math.Abs(lnIso.EndPoint.X - lnIso.StartPoint.X);
                    double ldy = Math.Abs(lnIso.EndPoint.Y - lnIso.StartPoint.Y);
                    if (ldx > 25.0 && ldy > 18.0 && (ldy / ldx) >= 0.28 && (ldy / ldx) <= 3.5)
                    {
                        bool nearEndpoints = (ext.MinPoint.Y <= dimMaxY + 18.0 && ext.MaxPoint.Y >= dimMinY - 18.0 &&
                                              ext.MinPoint.X <= dimMaxX + 18.0 && ext.MaxPoint.X >= dimMinX - 18.0);
                        if (!nearEndpoints) continue;
                    }
                }
                geomIndices.Add(i);
                geomBoxes[i] = (ext.MinPoint.X, ext.MinPoint.Y, ext.MaxPoint.X, ext.MaxPoint.Y);
            }

            if (geomIndices.Count == 0) return scopeEntities;

            var parent = new int[n];
            for (int i = 0; i < n; i++) parent[i] = i;
            int Find(int x)
            {
                while (parent[x] != x) { parent[x] = parent[parent[x]]; x = parent[x]; }
                return x;
            }
            void Union(int a, int b)
            {
                int ra = Find(a), rb = Find(b);
                if (ra != rb) parent[rb] = ra;
            }

            for (int ii = 0; ii < geomIndices.Count; ii++)
            {
                int i = geomIndices[ii];
                var bi = geomBoxes[i];
                for (int jj = ii + 1; jj < geomIndices.Count; jj++)
                {
                    int j = geomIndices[jj];
                    var bj = geomBoxes[j];
                    if (bi.MaxX + pad >= bj.MinX && bi.MinX - pad <= bj.MaxX &&
                        bi.MaxY + pad >= bj.MinY && bi.MinY - pad <= bj.MaxY)
                    {
                        Union(i, j);
                    }
                }
            }

            // Chọn tất cả đảo hình học chứa hoặc chạm đầu đường gióng [p1, p2]
            // (hoặc nằm trên đường nối p1..p2, vd cụm lỗ/bulông trên thanh giằng ngang).
            double endPad = 14.0;
            bool TouchesDimSegmentOrEndpoints((double MinX, double MinY, double MaxX, double MaxY) box)
            {
                bool p1In = p1.X >= box.MinX - endPad && p1.X <= box.MaxX + endPad &&
                            p1.Y >= box.MinY - endPad && p1.Y <= box.MaxY + endPad;
                bool p2In = p2.X >= box.MinX - endPad && p2.X <= box.MaxX + endPad &&
                            p2.Y >= box.MinY - endPad && p2.Y <= box.MaxY + endPad;
                if (p1In || p2In) return true;

                // Nếu kích thước nằm trên 1 phương chính yếu (ngang/dọc), các cụm nhỏ nằm sát dải [p1..p2]
                bool overlapsChordX = !(box.MaxX < dimMinX - 10.0 || box.MinX > dimMaxX + 10.0);
                bool overlapsChordY = !(box.MaxY < dimMinY - 10.0 || box.MinY > dimMaxY + 10.0);
                if (overlapsChordX && overlapsChordY) return true;
                return false;
            }

            var activeRoots = new HashSet<int>();
            foreach (int i in geomIndices)
            {
                if (TouchesDimSegmentOrEndpoints(geomBoxes[i]))
                    activeRoots.Add(Find(i));
            }
            if (activeRoots.Count == 0) return scopeEntities;

            var rootBoxes = new Dictionary<int, (double MinX, double MinY, double MaxX, double MaxY)>();
            foreach (int i in geomIndices)
            {
                int r = Find(i);
                if (!activeRoots.Contains(r)) continue;
                var b = geomBoxes[i];
                if (rootBoxes.TryGetValue(r, out var cur))
                    rootBoxes[r] = (Math.Min(cur.MinX, b.MinX), Math.Min(cur.MinY, b.MinY), Math.Max(cur.MaxX, b.MaxX), Math.Max(cur.MaxY, b.MaxY));
                else
                    rootBoxes[r] = b;
            }

            var filtered = new List<Entity>();
            for (int i = 0; i < n; i++)
            {
                var ent = scopeEntities[i];
                if (ent != null && keepIds != null && keepIds.Contains(ent.ObjectId))
                {
                    filtered.Add(ent);
                    continue;
                }
                if (geomBoxes.ContainsKey(i))
                {
                    bool keepRoot = activeRoots.Contains(Find(i));
                    if (!keepRoot)
                    {
                        var b = geomBoxes[i];
                        if ((b.MaxX - b.MinX) <= 90.0 && (b.MaxY - b.MinY) <= 90.0)
                        {
                            double bcx = (b.MinX + b.MaxX) * 0.5, bcy = (b.MinY + b.MaxY) * 0.5;
                            foreach (var rb in rootBoxes.Values)
                            {
                                if ((rb.MaxX - rb.MinX >= 100.0 || rb.MaxY - rb.MinY >= 100.0) &&
                                    bcx >= rb.MinX - 2.0 && bcx <= rb.MaxX + 2.0 &&
                                    bcy >= rb.MinY - 2.0 && bcy <= rb.MaxY + 2.0)
                                {
                                    keepRoot = true;
                                    break;
                                }
                            }
                        }
                    }
                    if (keepRoot)
                        filtered.Add(ent);
                }
                else if (ent != null && !ent.IsErased && ent.Bounds != null)
                {
                    var ext = ent.GeometricExtents;
                    foreach (var rb in rootBoxes.Values)
                    {
                        if (ext.MaxPoint.X >= rb.MinX - 45.0 && ext.MinPoint.X <= rb.MaxX + 45.0 &&
                            ext.MaxPoint.Y >= rb.MinY - 45.0 && ext.MinPoint.Y <= rb.MaxY + 45.0)
                        {
                            filtered.Add(ent);
                            break;
                        }
                    }
                }
            }

            return filtered.Count > 0 ? filtered : scopeEntities;
        }

        private static int AdjustLocalCurvesRadius(
            Point3d centerPt,
            double oldMeas,
            double newMeas,
            double deltaR,
            List<Entity> scopeEntities,
            HashSet<ObjectId> modifiedIds)
        {
            int count = 0;
            foreach (var ent in scopeEntities)
            {
                if (ent is Circle c && c.Center.DistanceTo(centerPt) < 2.0 && Math.Abs(c.Radius - oldMeas) < 2.5)
                {
                    c.Radius = Math.Max(0.5, newMeas);
                    c.RecordGraphicsModified(true);
                    modifiedIds.Add(c.ObjectId);
                    count++;
                }
                else if (ent is Arc a && a.Center.DistanceTo(centerPt) < 2.0 && Math.Abs(a.Radius - oldMeas) < 2.5)
                {
                    a.Radius = Math.Max(0.5, newMeas);
                    a.RecordGraphicsModified(true);
                    modifiedIds.Add(a.ObjectId);
                    count++;
                }
            }
            return count;
        }

        private static bool ApplyDirectionalEntityStretch(
            Transaction tr,
            Entity ent,
            Vector3d axis,
            double anchorProj,
            double deltaTotal,
            double negFactor,
            double posFactor,
            double cutTol,
            double dimSpan,
            double? movingSideLimitAxis = null,
            double? footLo = null,
            double? footHi = null)
        {
            bool InMovingBand(double p, bool isPosSide)
            {
                if (!movingSideLimitAxis.HasValue) return true;
                return isPosSide
                    ? (p <= movingSideLimitAxis.Value)
                    : (p >= movingSideLimitAxis.Value);
            }

            Vector3d GetPointShift(double p)
            {
                if (p < anchorProj - cutTol)
                {
                    return (Math.Abs(negFactor) > 1e-9 && InMovingBand(p, false))
                        ? axis * (deltaTotal * negFactor)
                        : new Vector3d(0, 0, 0);
                }
                if (p > anchorProj + cutTol)
                {
                    return (Math.Abs(posFactor) > 1e-9 && InMovingBand(p, true))
                        ? axis * (deltaTotal * posFactor)
                        : new Vector3d(0, 0, 0);
                }
                return new Vector3d(0, 0, 0);
            }

            if (ent is Line line)
            {
                double ps = line.StartPoint.GetAsVector().DotProduct(axis);
                double pe = line.EndPoint.GetAsVector().DotProduct(axis);
                double minP = Math.Min(ps, pe);
                double maxP = Math.Max(ps, pe);

                // Nếu cả đoạn nằm gọn 1 bên mặt cắt (và trọn trong vùng giới hạn nếu có) -> dịch chuyển đồng bộ giữ nguyên hình dạng
                if (maxP < anchorProj - cutTol && (!movingSideLimitAxis.HasValue || minP >= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * negFactor);
                    if (shift.Length > 1e-6)
                    {
                        line.StartPoint += shift;
                        line.EndPoint += shift;
                        line.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }
                if (minP > anchorProj + cutTol && (!movingSideLimitAxis.HasValue || maxP <= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * posFactor);
                    if (shift.Length > 1e-6)
                    {
                        line.StartPoint += shift;
                        line.EndPoint += shift;
                        line.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }

                // Đoạn băng qua vùng mặt cắt hoặc vượt ranh giới giới hạn -> kéo/co hai đầu mút độc lập
                bool moved = false;
                Vector3d sShift = GetPointShift(ps);
                if (sShift.Length > 1e-6)
                {
                    line.StartPoint += sShift;
                    moved = true;
                }
                Vector3d eShift = GetPointShift(pe);
                if (eShift.Length > 1e-6)
                {
                    line.EndPoint += eShift;
                    moved = true;
                }
                if (moved) line.RecordGraphicsModified(true);
                return moved;
            }

            if (ent is Polyline pl)
            {
                double minP = double.MaxValue;
                double maxP = double.MinValue;
                for (int i = 0; i < pl.NumberOfVertices; i++)
                {
                    double p = pl.GetPoint3dAt(i).GetAsVector().DotProduct(axis);
                    minP = Math.Min(minP, p);
                    maxP = Math.Max(maxP, p);
                }

                if (maxP < anchorProj - cutTol && (!movingSideLimitAxis.HasValue || minP >= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * negFactor);
                    if (shift.Length > 1e-6)
                    {
                        pl.TransformBy(Matrix3d.Displacement(shift));
                        pl.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }
                if (minP > anchorProj + cutTol && (!movingSideLimitAxis.HasValue || maxP <= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * posFactor);
                    if (shift.Length > 1e-6)
                    {
                        pl.TransformBy(Matrix3d.Displacement(shift));
                        pl.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }

                // Rãnh/lỗ nhỏ khép kín bị ranh giới vùng kéo cắt ngang (vd rãnh định vị 4mm, kích thước đo tới TÂM rãnh):
                // dịch nguyên khối theo phía chứa tâm, không co méo rãnh (4 -> 3) làm tâm chỉ dời nửa bước.
                if (movingSideLimitAxis.HasValue && (maxP - minP) <= 25.0 && pl.NumberOfVertices >= 3 &&
                    (pl.Closed || pl.GetPoint3dAt(0).DistanceTo(pl.GetPoint3dAt(pl.NumberOfVertices - 1)) < 1e-6))
                {
                    double lim = movingSideLimitAxis.Value;
                    double mid = (minP + maxP) * 0.5;
                    bool crossesLimit = minP < lim && maxP > lim;
                    if (crossesLimit && (minP > anchorProj + cutTol || maxP < anchorProj - cutTol))
                    {
                        bool posSide = minP > anchorProj + cutTol;
                        bool centreMoves = posSide ? mid <= lim : mid >= lim;
                        if (!centreMoves) return false;
                        Vector3d shift = axis * (deltaTotal * (posSide ? posFactor : negFactor));
                        if (shift.Length <= 1e-6) return false;
                        pl.TransformBy(Matrix3d.Displacement(shift));
                        pl.RecordGraphicsModified(true);
                        return true;
                    }
                }

                bool moved = false;
                for (int i = 0; i < pl.NumberOfVertices; i++)
                {
                    Point3d pt = pl.GetPoint3dAt(i);
                    double p = pt.GetAsVector().DotProduct(axis);
                    Vector3d shift = GetPointShift(p);

                    if (shift.Length > 1e-6)
                    {
                        Point3d np = pt + shift;
                        pl.SetPointAt(i, new Point2d(np.X, np.Y));
                        moved = true;
                    }
                }
                if (moved) pl.RecordGraphicsModified(true);
                return moved;
            }

            if (ent is Polyline2d pl2d)
            {
                double minP = double.MaxValue;
                double maxP = double.MinValue;
                var verts = new List<Vertex2d>();
                foreach (ObjectId vId in pl2d)
                {
                    if (tr.GetObject(vId, OpenMode.ForWrite) is Vertex2d vx && !vx.IsErased)
                    {
                        verts.Add(vx);
                        double p = vx.Position.GetAsVector().DotProduct(axis);
                        minP = Math.Min(minP, p);
                        maxP = Math.Max(maxP, p);
                    }
                }
                if (verts.Count == 0) return false;
                if (maxP < anchorProj - cutTol && (!movingSideLimitAxis.HasValue || minP >= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * negFactor);
                    if (shift.Length > 1e-6)
                    {
                        pl2d.TransformBy(Matrix3d.Displacement(shift));
                        pl2d.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }
                if (minP > anchorProj + cutTol && (!movingSideLimitAxis.HasValue || maxP <= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * posFactor);
                    if (shift.Length > 1e-6)
                    {
                        pl2d.TransformBy(Matrix3d.Displacement(shift));
                        pl2d.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }
                bool moved2d = false;
                foreach (var vx in verts)
                {
                    double p = vx.Position.GetAsVector().DotProduct(axis);
                    Vector3d shift = GetPointShift(p);
                    if (shift.Length > 1e-6)
                    {
                        vx.Position += shift;
                        moved2d = true;
                    }
                }
                if (moved2d) pl2d.RecordGraphicsModified(true);
                return moved2d;
            }

            if (ent is Circle c)
            {
                double pc = c.Center.GetAsVector().DotProduct(axis);
                // Nếu vòng tròn lớn bao phủ toàn bộ khẩu độ Dim (khác concentric) -> tăng bán kính theo delta/2
                if (Math.Abs(pc - anchorProj) <= cutTol && dimSpan > 80.0 && Math.Abs(c.Radius * 2.0 - dimSpan) < 80.0)
                {
                    c.Radius = Math.Max(5.0, c.Radius + (deltaTotal * 0.5));
                    c.RecordGraphicsModified(true);
                    return true;
                }

                Vector3d shift = GetPointShift(pc);
                if (shift.Length > 1e-6)
                {
                    c.Center += shift;
                    c.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is Arc a)
            {
                double minP = double.MaxValue, maxP = double.MinValue;
                if (a.Bounds != null)
                {
                    var ext = a.GeometricExtents;
                    foreach (var corner in new[]
                    {
                        new Point3d(ext.MinPoint.X, ext.MinPoint.Y, 0),
                        new Point3d(ext.MaxPoint.X, ext.MinPoint.Y, 0),
                        new Point3d(ext.MaxPoint.X, ext.MaxPoint.Y, 0),
                        new Point3d(ext.MinPoint.X, ext.MaxPoint.Y, 0),
                    })
                    {
                        double p = corner.GetAsVector().DotProduct(axis);
                        minP = Math.Min(minP, p);
                        maxP = Math.Max(maxP, p);
                    }
                }
                else
                {
                    double pS = a.StartPoint.GetAsVector().DotProduct(axis);
                    double pE = a.EndPoint.GetAsVector().DotProduct(axis);
                    minP = Math.Min(pS, pE);
                    maxP = Math.Max(pS, pE);
                }

                if (maxP < anchorProj - cutTol && (!movingSideLimitAxis.HasValue || minP >= movingSideLimitAxis.Value))
                {
                    Vector3d shiftNeg = axis * (deltaTotal * negFactor);
                    if (shiftNeg.Length > 1e-6)
                    {
                        a.Center += shiftNeg;
                        a.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }
                if (minP > anchorProj + cutTol && (!movingSideLimitAxis.HasValue || maxP <= movingSideLimitAxis.Value))
                {
                    Vector3d shiftPos = axis * (deltaTotal * posFactor);
                    if (shiftPos.Length > 1e-6)
                    {
                        a.Center += shiftPos;
                        a.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }

                // Giữ nguyên cung nhỏ nằm đối xứng đúng trục tâm (tránh kéo dãn chi tiết rãnh/vấu trung tâm theo chiều tổng)
                double arcAxisSpan = maxP - minP;
                double arcMidProj = (minP + maxP) * 0.5;
                double arcCenProj = a.Center.GetAsVector().DotProduct(axis);
                if (dimSpan > 80.0 &&
                    arcAxisSpan < dimSpan * 0.35 &&
                    Math.Abs(arcMidProj - anchorProj) <= Math.Max(cutTol * 4.0, 12.0) &&
                    Math.Abs(arcCenProj - anchorProj) <= Math.Max(cutTol * 4.0, 12.0))
                {
                    return false;
                }

                // Arc crosses the cut plane: stretch endpoints smoothly along axis using 3-point refit
                Point3d sp = a.StartPoint;
                Point3d ep = a.EndPoint;
                double pStart = sp.GetAsVector().DotProduct(axis);
                double pEnd = ep.GetAsVector().DotProduct(axis);
                Vector3d sShift = GetPointShift(pStart);
                Vector3d eShift = GetPointShift(pEnd);
                Point3d midPt = a.GetPointAtDist(Math.Max(1e-4, a.Length * 0.5));
                double pMid = midPt.GetAsVector().DotProduct(axis);
                Vector3d midShift;
                if ((sShift - eShift).Length < 1e-6)
                {
                    // Hai đầu cung cùng một phía vết cắt nhưng thân cung vượt sang phía kia (cung uốn chữ U, đo chiều cao
                    // cung 181 -> 190): giữ hai đầu theo phía của chúng, đáy cung theo phía của nó -> cung sâu thêm đúng lượng.
                    Vector3d mShift = GetPointShift(pMid);
                    // Chỉ uốn lại khi cung CHÍNH LÀ thứ kích thước đo: hai đầu ở một chân, đáy ở chân kia (chiều cao cung uốn).
                    // Cung khác chỉ đi qua vết cắt (biên dạng cong của chi tiết) vẫn dời nguyên khối như trước.
                    bool spansDim = false;
                    if (footLo.HasValue && footHi.HasValue && dimSpan > 1e-6)
                    {
                        double tolF = Math.Max(1.0, Math.Abs(footHi.Value - footLo.Value) * 0.15);
                        bool endsLo = Math.Abs(pStart - footLo.Value) <= tolF && Math.Abs(pEnd - footLo.Value) <= tolF;
                        bool endsHi = Math.Abs(pStart - footHi.Value) <= tolF && Math.Abs(pEnd - footHi.Value) <= tolF;
                        spansDim = (endsLo && Math.Abs(pMid - footHi.Value) <= tolF) || (endsHi && Math.Abs(pMid - footLo.Value) <= tolF);
                    }
                    if (!spansDim || (mShift - sShift).Length < 1e-6)
                    {
                        if (sShift.Length > 1e-6)
                        {
                            a.Center += sShift;
                            a.RecordGraphicsModified(true);
                            return true;
                        }
                        return false;
                    }
                    midShift = mShift;
                }
                else
                {
                    double spanSE = pEnd - pStart;
                    double frac = Math.Abs(spanSE) > 1e-4 ? Math.Clamp((pMid - pStart) / spanSE, 0.0, 1.0) : 0.5;
                    midShift = sShift + ((eShift - sShift) * frac);
                }

                Point3d newStart = sp + sShift;
                Point3d newMid = midPt + midShift;
                Point3d newEnd = ep + eShift;

                double det = 2.0 * (newStart.X * (newMid.Y - newEnd.Y) + newMid.X * (newEnd.Y - newStart.Y) + newEnd.X * (newStart.Y - newMid.Y));
                if (Math.Abs(det) > 1e-4 && Math.Abs(a.Normal.Z) > 0.99)
                {
                    double a2 = newStart.X * newStart.X + newStart.Y * newStart.Y;
                    double b2 = newMid.X * newMid.X + newMid.Y * newMid.Y;
                    double c2 = newEnd.X * newEnd.X + newEnd.Y * newEnd.Y;
                    double ux = (a2 * (newMid.Y - newEnd.Y) + b2 * (newEnd.Y - newStart.Y) + c2 * (newStart.Y - newMid.Y)) / det;
                    double uy = (a2 * (newEnd.X - newMid.X) + b2 * (newStart.X - newEnd.X) + c2 * (newMid.X - newStart.X)) / det;
                    double newR = Math.Sqrt((newStart.X - ux) * (newStart.X - ux) + (newStart.Y - uy) * (newStart.Y - uy));
                    if (newR >= 1e-2 && newR <= 1e7)
                    {
                        static double NormAng(double rad)
                        {
                            double twoPi = 2.0 * Math.PI;
                            double r = rad % twoPi;
                            return r < 0 ? r + twoPi : r;
                        }
                        double angS = NormAng(Math.Atan2(newStart.Y - uy, newStart.X - ux));
                        double angM = NormAng(Math.Atan2(newMid.Y - uy, newMid.X - ux));
                        double angE = NormAng(Math.Atan2(newEnd.Y - uy, newEnd.X - ux));
                        double sweepSE = NormAng(angE - angS);
                        double sweepSM = NormAng(angM - angS);
                        bool ccwSE = sweepSM <= sweepSE + 1e-6;

                        a.Normal = Vector3d.ZAxis;
                        a.Center = new Point3d(ux, uy, a.Center.Z);
                        a.Radius = newR;
                        a.StartAngle = ccwSE ? angS : angE;
                        a.EndAngle = ccwSE ? angE : angS;
                        a.RecordGraphicsModified(true);
                        return true;
                    }
                }

                Vector3d avgArcShift = (sShift + eShift) * 0.5;
                if (avgArcShift.Length > 1e-6)
                {
                    a.Center += avgArcShift;
                    a.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is BlockReference blk)
            {
                if (blk.Bounds == null)
                {
                    double pb = blk.Position.GetAsVector().DotProduct(axis);
                    Vector3d shift = GetPointShift(pb);
                    if (shift.Length > 1e-6)
                    {
                        blk.TransformBy(Matrix3d.Displacement(shift));
                        blk.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }

                var ext = blk.GeometricExtents;
                double bMinP = double.MaxValue, bMaxP = double.MinValue;
                foreach (var corner in new[]
                {
                    new Point3d(ext.MinPoint.X, ext.MinPoint.Y, 0),
                    new Point3d(ext.MaxPoint.X, ext.MinPoint.Y, 0),
                    new Point3d(ext.MaxPoint.X, ext.MaxPoint.Y, 0),
                    new Point3d(ext.MinPoint.X, ext.MaxPoint.Y, 0),
                })
                {
                    double p = corner.GetAsVector().DotProduct(axis);
                    bMinP = Math.Min(bMinP, p);
                    bMaxP = Math.Max(bMaxP, p);
                }

                if (bMaxP < anchorProj - cutTol && (!movingSideLimitAxis.HasValue || bMinP >= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * negFactor);
                    if (shift.Length > 1e-6)
                    {
                        blk.TransformBy(Matrix3d.Displacement(shift));
                        blk.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }
                if (bMinP > anchorProj + cutTol && (!movingSideLimitAxis.HasValue || bMaxP <= movingSideLimitAxis.Value))
                {
                    Vector3d shift = axis * (deltaTotal * posFactor);
                    if (shift.Length > 1e-6)
                    {
                        blk.TransformBy(Matrix3d.Displacement(shift));
                        blk.RecordGraphicsModified(true);
                        return true;
                    }
                    return false;
                }

                // Khối BlockReference bị mặt cắt đi xuyên qua:
                // - Khối lớn (> 35mm): đi sâu vào từng sub-entity bên trong block
                // - Khối nhỏ (<= 35mm): giữ nguyên nếu đối xứng ngay tâm cắt (dấu tâm/hàn), còn nếu phần lớn khối lệch hẳn về 1 phía (tai/ngàm gắn kèm như 795D9) thì tịnh tiến theo phía đó
                if ((bMaxP - bMinP) <= 35.0)
                {
                    double bMid = (bMinP + bMaxP) * 0.5;
                    double spanB = Math.Max(1.0, bMaxP - bMinP);
                    if (Math.Abs(bMid - anchorProj) >= Math.Max(1.2, spanB * 0.15))
                    {
                        bool isPos = bMid >= anchorProj;
                        if (movingSideLimitAxis.HasValue && !(isPos ? bMaxP <= movingSideLimitAxis.Value : bMinP >= movingSideLimitAxis.Value))
                        {
                            return false;
                        }
                        double sideFactor = isPos ? posFactor : negFactor;
                        Vector3d shift = axis * (deltaTotal * sideFactor);
                        if (shift.Length > 1e-6)
                        {
                            blk.TransformBy(Matrix3d.Displacement(shift));
                            blk.RecordGraphicsModified(true);
                            return true;
                        }
                    }
                    return false;
                }
                if ((bMaxP - bMinP) > 35.0 &&
                    tr.GetObject(blk.BlockTableRecord, OpenMode.ForWrite) is BlockTableRecord btr &&
                    !btr.IsFromExternalReference)
                {
                    Matrix3d inv = blk.BlockTransform.Inverse();
                    Vector3d axisLocalRaw = axis.TransformBy(inv);
                    double axisScale = axisLocalRaw.Length;
                    if (axisScale < 1e-6) return false;

                    Vector3d localAxis = axisLocalRaw.GetNormal();
                    Point3d localAnchorPt = (Point3d.Origin + (axis * anchorProj)).TransformBy(inv);
                    double localAnchorProj = localAnchorPt.GetAsVector().DotProduct(localAxis);
                    double localDeltaTotal = deltaTotal * axisScale;
                    double localCutTol = cutTol * axisScale;
                    double localDimSpan = dimSpan * axisScale;
                    double? localLimitAxis = movingSideLimitAxis.HasValue
                        ? (Point3d.Origin + (axis * movingSideLimitAxis.Value)).TransformBy(inv).GetAsVector().DotProduct(localAxis)
                        : null;

                    bool blkChanged = false;
                    foreach (ObjectId subId in btr)
                    {
                        if (tr.GetObject(subId, OpenMode.ForWrite) is Entity subEnt &&
                            !subEnt.IsErased && subEnt is not Dimension)
                        {
                            if (ApplyDirectionalEntityStretch(
                                    tr, subEnt, localAxis, localAnchorProj, localDeltaTotal,
                                    negFactor, posFactor, localCutTol, localDimSpan, localLimitAxis))
                            {
                                blkChanged = true;
                            }
                        }
                    }
                    if (blkChanged) blk.RecordGraphicsModified(true);
                    return blkChanged;
                }
                return false;
            }

            if (ent is Ellipse el)
            {
                // Bảo vệ tuyệt đối các bóng oval revision đỏ (01, 02, 03...) khỏi bị xê dịch rời khỏi con số bên trong
                if (el.ColorIndex == 1 && el.MajorRadius <= 60.0)
                    return false;
                double pe = el.Center.GetAsVector().DotProduct(axis);
                Vector3d shift = GetPointShift(pe);
                if (shift.Length > 1e-6)
                {
                    el.Center += shift;
                    el.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is Spline spl)
            {
                if (spl.Bounds != null)
                {
                    var ext = spl.GeometricExtents;
                    double pMin = Math.Min(ext.MinPoint.GetAsVector().DotProduct(axis), ext.MaxPoint.GetAsVector().DotProduct(axis));
                    double pMax = Math.Max(ext.MinPoint.GetAsVector().DotProduct(axis), ext.MaxPoint.GetAsVector().DotProduct(axis));
                    if (pMax < anchorProj - cutTol && (!movingSideLimitAxis.HasValue || pMin >= movingSideLimitAxis.Value))
                    {
                        Vector3d shift = axis * (deltaTotal * negFactor);
                        if (shift.Length > 1e-6) { spl.TransformBy(Matrix3d.Displacement(shift)); spl.RecordGraphicsModified(true); return true; }
                        return false;
                    }
                    if (pMin > anchorProj + cutTol && (!movingSideLimitAxis.HasValue || pMax <= movingSideLimitAxis.Value))
                    {
                        Vector3d shift = axis * (deltaTotal * posFactor);
                        if (shift.Length > 1e-6) { spl.TransformBy(Matrix3d.Displacement(shift)); spl.RecordGraphicsModified(true); return true; }
                        return false;
                    }
                }
                bool movedSpl = false;
                if (spl.HasFitData && spl.NumFitPoints > 0)
                {
                    for (int i = 0; i < spl.NumFitPoints; i++)
                    {
                        Point3d pt = spl.GetFitPointAt(i);
                        Vector3d shift = GetPointShift(pt.GetAsVector().DotProduct(axis));
                        if (shift.Length > 1e-6) { spl.SetFitPointAt(i, pt + shift); movedSpl = true; }
                    }
                }
                else
                {
                    for (int i = 0; i < spl.NumControlPoints; i++)
                    {
                        Point3d pt = spl.GetControlPointAt(i);
                        Vector3d shift = GetPointShift(pt.GetAsVector().DotProduct(axis));
                        if (shift.Length > 1e-6) { spl.SetControlPointAt(i, pt + shift); movedSpl = true; }
                    }
                }
                if (movedSpl) spl.RecordGraphicsModified(true);
                return movedSpl;
            }

            if (ent is Leader ldr)
            {
                bool movedLdr = false;
                for (int i = 0; i < ldr.NumVertices; i++)
                {
                    Point3d pt = ldr.VertexAt(i);
                    Vector3d shift = GetPointShift(pt.GetAsVector().DotProduct(axis));
                    if (shift.Length > 1e-6)
                    {
                        ldr.SetVertexAt(i, pt + shift);
                        movedLdr = true;
                    }
                }
                if (movedLdr) ldr.RecordGraphicsModified(true);
                return movedLdr;
            }

            if (ent is MLeader mldr)
            {
                bool movedMl = false;
                foreach (int lIdx in mldr.GetLeaderIndexes())
                {
                    foreach (int lineIdx in mldr.GetLeaderLineIndexes(lIdx))
                    {
                        int vc = mldr.VerticesCount(lineIdx);
                        for (int v = 0; v < vc; v++)
                        {
                            Point3d pt = mldr.GetVertex(lineIdx, v);
                            Vector3d shift = GetPointShift(pt.GetAsVector().DotProduct(axis));
                            if (shift.Length > 1e-6)
                            {
                                mldr.SetVertex(lineIdx, v, pt + shift);
                                movedMl = true;
                            }
                        }
                    }
                }
                if (mldr.ContentType == ContentType.MTextContent && mldr.MText != null)
                {
                    Point3d tp = mldr.TextLocation;
                    Vector3d shift = GetPointShift(tp.GetAsVector().DotProduct(axis));
                    if (shift.Length > 1e-6)
                    {
                        mldr.TextLocation = tp + shift;
                        movedMl = true;
                    }
                }
                else if (mldr.ContentType == ContentType.BlockContent)
                {
                    Point3d bp = mldr.BlockPosition;
                    Vector3d shift = GetPointShift(bp.GetAsVector().DotProduct(axis));
                    if (shift.Length > 1e-6)
                    {
                        mldr.BlockPosition = bp + shift;
                        movedMl = true;
                    }
                }
                if (movedMl) mldr.RecordGraphicsModified(true);
                return movedMl;
            }

            if (ent is FeatureControlFrame fcf)
            {
                Vector3d shift = GetPointShift(fcf.Location.GetAsVector().DotProduct(axis));
                if (shift.Length > 1e-6)
                {
                    fcf.Location += shift;
                    fcf.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is Solid solid)
            {
                bool movedSol = false;
                for (short vi = 0; vi < 4; vi++)
                {
                    Point3d pt = solid.GetPointAt(vi);
                    Vector3d shift = GetPointShift(pt.GetAsVector().DotProduct(axis));
                    if (shift.Length > 1e-6)
                    {
                        solid.SetPointAt(vi, pt + shift);
                        movedSol = true;
                    }
                }
                if (movedSol) solid.RecordGraphicsModified(true);
                return movedSol;
            }

            if (ent is Trace trace)
            {
                bool movedTr = false;
                for (short vi = 0; vi < 4; vi++)
                {
                    Point3d pt = trace.GetPointAt(vi);
                    Vector3d shift = GetPointShift(pt.GetAsVector().DotProduct(axis));
                    if (shift.Length > 1e-6)
                    {
                        trace.SetPointAt(vi, pt + shift);
                        movedTr = true;
                    }
                }
                if (movedTr) trace.RecordGraphicsModified(true);
                return movedTr;
            }

            if (ent is Ray ray)
            {
                Vector3d shift = GetPointShift(ray.BasePoint.GetAsVector().DotProduct(axis));
                if (shift.Length > 1e-6)
                {
                    ray.BasePoint += shift;
                    ray.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is Xline xl)
            {
                Vector3d shift = GetPointShift(xl.BasePoint.GetAsVector().DotProduct(axis));
                if (shift.Length > 1e-6)
                {
                    xl.BasePoint += shift;
                    xl.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is Hatch hatch)
            {
                if (hatch.Associative)
                {
                    try
                    {
                        hatch.EvaluateHatch(true);
                        hatch.RecordGraphicsModified(true);
                        return true;
                    }
                    catch { }
                }
                if (hatch.Bounds != null)
                {
                    var ext = hatch.GeometricExtents;
                    double pMid = ((ext.MinPoint + ((ext.MaxPoint - ext.MinPoint) * 0.5)).GetAsVector().DotProduct(axis));
                    Vector3d shift = GetPointShift(pMid);
                    if (shift.Length > 1e-6)
                    {
                        hatch.TransformBy(Matrix3d.Displacement(shift));
                        hatch.RecordGraphicsModified(true);
                        return true;
                    }
                }
                return false;
            }

            if (ent is DBText dbt)
            {
                if (dbt.ColorIndex == 1 && (dbt.TextString ?? string.Empty).Trim().Length <= 4) return false;
                Point3d refPt = dbt.Justify != AttachmentPoint.BaseLeft ? dbt.AlignmentPoint : dbt.Position;
                Vector3d shift = GetPointShift(refPt.GetAsVector().DotProduct(axis));
                if (shift.Length > 1e-6)
                {
                    dbt.Position += shift;
                    if (dbt.Justify != AttachmentPoint.BaseLeft)
                        dbt.AlignmentPoint += shift;
                    dbt.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            if (ent is MText mt)
            {
                if (mt.ColorIndex == 1 && (mt.Text ?? string.Empty).Trim().Length <= 4) return false;
                Vector3d shift = GetPointShift(mt.Location.GetAsVector().DotProduct(axis));
                if (shift.Length > 1e-6)
                {
                    mt.Location += shift;
                    mt.RecordGraphicsModified(true);
                    return true;
                }
                return false;
            }

            return false;
        }

        private static bool TryExtractDimAxisAndEndpoints(
            Dimension dim,
            out Point3d p1,
            out Point3d p2,
            out Vector3d axis)
        {
            p1 = Point3d.Origin;
            p2 = Point3d.Origin;
            axis = Vector3d.XAxis;

            if (dim is RotatedDimension rd)
            {
                p1 = rd.XLine1Point;
                p2 = rd.XLine2Point;
                axis = new Vector3d(Math.Cos(rd.Rotation), Math.Sin(rd.Rotation), 0);
                // Đảm bảo axis hướng từ p1 -> p2 để anchor_mode xline1/xline2 hoạt động đúng dấu
                if ((p2 - p1).DotProduct(axis) < 0) axis = -axis;
                return true;
            }
            if (dim is AlignedDimension ad)
            {
                p1 = ad.XLine1Point;
                p2 = ad.XLine2Point;
                Vector3d chord = p2 - p1;
                if (chord.Length < 1e-4) return false;
                axis = chord.GetNormal();
                return true;
            }
            if (dim is DiametricDimension dd)
            {
                p1 = dd.ChordPoint;
                p2 = dd.FarChordPoint;
                Vector3d chord = p2 - p1;
                if (chord.Length < 1e-4) return false;
                axis = chord.GetNormal();
                return true;
            }
            if (dim is RadialDimension radd)
            {
                p1 = radd.Center;
                p2 = radd.ChordPoint;
                Vector3d rad = p2 - p1;
                if (rad.Length < 1e-4) return false;
                axis = rad.GetNormal();
                return true;
            }
            if (dim is ArcDimension arcd)
            {
                p1 = arcd.XLine1Point;
                p2 = arcd.XLine2Point;
                Vector3d chord = p2 - p1;
                if (chord.Length < 1e-4) return false;
                axis = chord.GetNormal();
                return true;
            }
            return false;
        }

        private static List<(Extents3d Box, bool IsHoriz)> CollectFlatBarZones(List<Entity> scopeEntities)
        {
            var zones = new List<(Extents3d Box, bool IsHoriz)>();
            foreach (var ent in scopeEntities)
            {
                if (ent is not Polyline pl || pl.IsErased || pl.Bounds == null || pl.NumberOfVertices < 3) continue;
                bool hasBulge = false;
                for (int i = 0; i < pl.NumberOfVertices; i++)
                {
                    if (Math.Abs(pl.GetBulgeAt(i)) > 1e-4) { hasBulge = true; break; }
                }
                if (hasBulge) continue;
                var ext = pl.GeometricExtents;
                double w = ext.MaxPoint.X - ext.MinPoint.X;
                double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (w >= 60.0 && h <= 24.0 && w >= h * 6.0)
                    zones.Add((ext, true));
                else if (h >= 60.0 && w <= 24.0 && h >= w * 6.0)
                    zones.Add((ext, false));
            }
            return zones;
        }

        private static bool TryMatchFlatBarZone(Extents3d ext, List<(Extents3d Box, bool IsHoriz)> zones, out bool isHoriz)
        {
            double cx = (ext.MinPoint.X + ext.MaxPoint.X) * 0.5;
            double cy = (ext.MinPoint.Y + ext.MaxPoint.Y) * 0.5;
            foreach (var (box, horiz) in zones)
            {
                double px = horiz ? 8.0 : 4.0;
                double py = horiz ? 4.0 : 8.0;
                if (cx >= box.MinPoint.X - px && cx <= box.MaxPoint.X + px &&
                    cy >= box.MinPoint.Y - py && cy <= box.MaxPoint.Y + py)
                {
                    isHoriz = horiz;
                    return true;
                }
            }
            isHoriz = true;
            return false;
        }

        private static Point3d MoveFlatBarPoint(Point3d pt, Point3d center, double deltaR, bool isHoriz)
        {
            if (isHoriz)
            {
                double sx = pt.X >= center.X ? 1.0 : -1.0;
                return new Point3d(pt.X + sx * deltaR, pt.Y, pt.Z);
            }
            double sy = pt.Y >= center.Y ? 1.0 : -1.0;
            return new Point3d(pt.X, pt.Y + sy * deltaR, pt.Z);
        }

        private static Point3d MoveRadially(Point3d pt, Point3d center, double deltaR)
        {
            Vector3d v = pt - center;
            double len = v.Length;
            if (len < 1e-6) return pt;
            return pt + (v / len) * deltaR;
        }

        private static Point3d MoveRadiallyAlongDominantOrRadial(Point3d pt, Point3d center, double deltaR)
        {
            Vector3d v = pt - center;
            if (Math.Abs(v.X) >= Math.Abs(v.Y) * 2.0)
            {
                double sx = v.X >= 0 ? 1.0 : -1.0;
                return new Point3d(pt.X + sx * deltaR, pt.Y, pt.Z);
            }
            if (Math.Abs(v.Y) >= Math.Abs(v.X) * 2.0)
            {
                double sy = v.Y >= 0 ? 1.0 : -1.0;
                return new Point3d(pt.X, pt.Y + sy * deltaR, pt.Z);
            }
            return MoveRadially(pt, center, deltaR);
        }

        private static Point3d MoveAxialEndpointFromCenter(Point3d pt, Point3d center, double deltaR, Line line)
        {
            bool horiz = Math.Abs(line.EndPoint.X - line.StartPoint.X) >= Math.Abs(line.EndPoint.Y - line.StartPoint.Y);
            if (horiz)
            {
                double sign = pt.X >= center.X ? 1.0 : -1.0;
                return new Point3d(pt.X + sign * deltaR, pt.Y, pt.Z);
            }
            else
            {
                double sign = pt.Y >= center.Y ? 1.0 : -1.0;
                return new Point3d(pt.X, pt.Y + sign * deltaR, pt.Z);
            }
        }

        private static Point3d GetPolylineCentroid(Polyline pl)
        {
            int n = pl.NumberOfVertices;
            if (n == 0) return Point3d.Origin;
            double sx = 0, sy = 0, sz = 0;
            for (int i = 0; i < n; i++)
            {
                Point3d p = pl.GetPoint3dAt(i);
                sx += p.X;
                sy += p.Y;
                sz += p.Z;
            }
            return new Point3d(sx / n, sy / n, sz / n);
        }

        private static bool TryGetObjectId(Database db, string handleHex, out ObjectId objId)
        {
            objId = ObjectId.Null;
            if (string.IsNullOrWhiteSpace(handleHex)) return false;
            if (!long.TryParse(handleHex, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out long val))
                return false;
            var handle = new Handle(val);
            return db.TryGetObjectId(handle, out objId) && !objId.IsErased;
        }
    }
}
