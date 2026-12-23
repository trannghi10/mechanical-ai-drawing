using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json.Serialization;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Geometry;

namespace AIDWGEditor.DimensionEngine.Editor
{
    public class EditBatchRequest
    {
        [JsonPropertyName("universal_dimension_edits")]
        public List<UniversalDimensionEdit> UniversalDimensionEdits { get; set; } = new();

        [JsonPropertyName("stretches")]
        public List<StretchOperation> Stretches { get; set; } = new();

        [JsonPropertyName("isometric_stretches")]
        public List<IsometricStretchOperation> IsometricStretches { get; set; } = new();

        [JsonPropertyName("rotations")]
        public List<RotationOperation> Rotations { get; set; } = new();

        [JsonPropertyName("point_moves")]
        public List<PointMoveOperation> PointMoves { get; set; } = new();

        [JsonPropertyName("block_deformations")]
        public List<BlockDeformationOperation> BlockDeformations { get; set; } = new();

        [JsonPropertyName("nesting_grids")]
        public List<NestingGridOperation> NestingGrids { get; set; } = new();

        [JsonPropertyName("bar_syncs")]
        public List<BarSyncOperation> BarSyncs { get; set; } = new();

        [JsonPropertyName("text_updates")]
        public List<TextUpdateOperation> TextUpdates { get; set; } = new();

        [JsonPropertyName("skin_offsets")]
        public List<SkinOffsetOperation> SkinOffsets { get; set; } = new();

        [JsonPropertyName("part_replicas")]
        public List<PartReplicaOperation> PartReplicas { get; set; } = new();

        [JsonPropertyName("measured_dimensions")]
        public List<MeasuredDimensionSpec> MeasuredDimensions { get; set; } = new();

        [JsonPropertyName("measured_dimension_handles")]
        public List<string> MeasuredDimensionHandles { get; set; } = new();

        [JsonPropertyName("ellipse_resizes")]
        public List<EllipseResizeOperation> EllipseResizes { get; set; } = new();

        [JsonPropertyName("dimension_handles_to_refresh")]
        public List<string> DimensionHandlesToRefresh { get; set; } = new();

        [JsonPropertyName("dimension_verifications")]
        public List<DimensionTargetVerification> DimensionVerifications { get; set; } = new();

        [JsonPropertyName("revision_clouds")]
        public List<RevisionCloudOperation> RevisionClouds { get; set; } = new();

        [JsonPropertyName("arc_updates")]
        public List<ArcUpdateOperation> ArcUpdates { get; set; } = new();

        [JsonPropertyName("radial_resizes")]
        public List<RadialResizeOperation> RadialResizes { get; set; } = new();

        [JsonPropertyName("highlight_modified")]
        public bool HighlightModified { get; set; } = true;

        [JsonPropertyName("recompute_all_dimensions")]
        public bool RecomputeAllDimensions { get; set; } = false;

        [JsonPropertyName("preserve_dimension_geometry")]
        public bool PreserveDimensionGeometry { get; set; } = false;

        [JsonPropertyName("auto_mark_revision")]
        public bool AutoMarkRevision { get; set; } = true;

        [JsonPropertyName("revision_note")]
        public string RevisionNote { get; set; } = string.Empty;

        [JsonPropertyName("revision_author")]
        public string RevisionAuthor { get; set; } = "AI CAD";
    }

    public class RadialResizeOperation
    {
        [JsonPropertyName("center")]
        public double[] Center { get; set; } = new double[2];

        [JsonPropertyName("delta_radius")]
        public double DeltaRadius { get; set; } // + tăng bán kính, - giảm bán kính

        [JsonPropertyName("concentric_curve_handles")]
        public List<string> ConcentricCurveHandles { get; set; } = new(); // Vành ngoài, vành trong, đường tâm PCD

        [JsonPropertyName("radial_hole_handles")]
        public List<string> RadialHoleHandles { get; set; } = new(); // Các lỗ bu-lông trên vành

        [JsonPropertyName("radial_dim_handles")]
        public List<string> RadialDimHandles { get; set; } = new(); // Các đường Dim khoảng cách lỗ trên cung / bán kính / đường kính

        [JsonPropertyName("crossbar_stretch_handles")]
        public List<string> CrossbarStretchHandles { get; set; } = new(); // Đầu thanh giằng chữ thập chạm vành trong

        [JsonPropertyName("preserve_crossbar_edge_distance")]
        public bool PreserveCrossbarEdgeDistance { get; set; } = true;

        [JsonPropertyName("hole_distribution_mode")]
        public string HoleDistributionMode { get; set; } = "KEEP_EDGE_DIVIDE_INNER";

        [JsonPropertyName("crossbar_edge_distance_mm")]
        public double CrossbarEdgeDistanceMm { get; set; } = 54.0;

        [JsonPropertyName("min_safe_edge_distance_mm")]
        public double MinSafeEdgeDistanceMm { get; set; } = 30.0;
    }

    public class StretchOperation
    {
        [JsonPropertyName("crossing_min")]
        public double[] CrossingMin { get; set; } = new double[2];

        [JsonPropertyName("crossing_max")]
        public double[] CrossingMax { get; set; } = new double[2];

        [JsonPropertyName("displacement")]
        public double[] Displacement { get; set; } = new double[2]; // [dx, dy]

        [JsonPropertyName("target_handles")]
        public List<string> TargetHandles { get; set; } = new();
    }

    public class IsometricStretchOperation
    {
        [JsonPropertyName("target_handles")]
        public List<string> TargetHandles { get; set; } = new();

        [JsonPropertyName("cut_origin")]
        public double[] CutOrigin { get; set; } = new double[2];

        [JsonPropertyName("axis_vector")]
        public double[] AxisVector { get; set; } = new double[2];

        [JsonPropertyName("displacement")]
        public double[] Displacement { get; set; } = new double[2];

        [JsonPropertyName("dim_handle")]
        public string? DimHandle { get; set; }
    }

    /// <summary>Sửa kích thước GÓC: xoay phần hình nằm phía cạnh xoay (bên kia đường phân giác) quanh đỉnh góc.</summary>
    public class RotationOperation
    {
        [JsonPropertyName("center")]
        public double[] Center { get; set; } = new double[2];

        [JsonPropertyName("angle_deg")]
        public double AngleDeg { get; set; }

        [JsonPropertyName("half_plane_normal")]
        public double[] HalfPlaneNormal { get; set; } = new double[2];

        [JsonPropertyName("target_handles")]
        public List<string> TargetHandles { get; set; } = new();

        [JsonPropertyName("dim_handle")]
        public string? DimHandle { get; set; }
    }

    /// <summary>Nét đôi thể hiện độ dày tấm: đặt nét "handle" cách nét "ref_handle" đúng "distance".</summary>
    public class SkinOffsetOperation
    {
        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;

        [JsonPropertyName("ref_handle")]
        public string RefHandle { get; set; } = string.Empty;

        [JsonPropertyName("distance")]
        public double Distance { get; set; }

        /// <summary>"ref" (mặc định): đặt nét lên đường cách nét ref đúng distance. "self": nét là một đoạn của nét đôi mà
        /// phía kia vẽ liền — tự offset chính nó sao cho cách nét ref đúng distance.</summary>
        [JsonPropertyName("mode")]
        public string Mode { get; set; } = "ref";

        [JsonPropertyName("neighbor_handles")]
        public List<string> NeighborHandles { get; set; } = new();

        /// <summary>Cạnh của chi tiết khác tựa vào đầu nét đôi: tịnh tiến nguyên nét (không kéo xiên), nét dính ở đầu kia đi theo.</summary>
        [JsonPropertyName("rigid_neighbors")]
        public List<RigidNeighbor> RigidNeighbors { get; set; } = new();

        [JsonPropertyName("dim_handles")]
        public List<string> DimHandles { get; set; } = new();
    }

    public class RigidNeighbor
    {
        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;

        [JsonPropertyName("attached")]
        public List<string> Attached { get; set; } = new();
    }

    /// <summary>Dời đúng một điểm nút (đầu mút / đỉnh polyline / chân kích thước trùng 'from') tới 'to' — vd đầu cạnh vát
    /// trượt dọc cạnh kề khi đổi góc vát.</summary>
    public class PointMoveOperation
    {
        [JsonPropertyName("from")]
        public double[] From { get; set; } = new double[2];

        [JsonPropertyName("to")]
        public double[] To { get; set; } = new double[2];

        [JsonPropertyName("tolerance")]
        public double Tolerance { get; set; } = 0.02;

        [JsonPropertyName("target_handles")]
        public List<string> TargetHandles { get; set; } = new();
    }

    public class BlockDeformationOperation
    {
        [JsonPropertyName("block_name")]
        public string BlockName { get; set; } = string.Empty;

        [JsonPropertyName("neg_handles")]
        public List<string> NegHandles { get; set; } = new();

        [JsonPropertyName("pos_handles")]
        public List<string> PosHandles { get; set; } = new();

        [JsonPropertyName("stretch_handles")]
        public List<string> StretchHandles { get; set; } = new();

        [JsonPropertyName("cut_origin")]
        public double[] CutOrigin { get; set; } = new double[2];

        [JsonPropertyName("axis_vector")]
        public double[] AxisVector { get; set; } = new double[2];

        [JsonPropertyName("displacement")]
        public double[] Displacement { get; set; } = new double[2];

        [JsonPropertyName("cut_zone_tolerance")]
        public double CutZoneTolerance { get; set; } = 0.2;
    }

    public class NestingPlacement
    {
        [JsonPropertyName("x")]
        public double X { get; set; }

        [JsonPropertyName("y")]
        public double Y { get; set; }

        [JsonPropertyName("rotation_deg")]
        public double RotationDeg { get; set; } = 0.0;
    }

    public class NestingGridOperation
    {
        [JsonPropertyName("parent_block_name")]
        public string ParentBlockName { get; set; } = string.Empty;

        [JsonPropertyName("piece_block_name")]
        public string PieceBlockName { get; set; } = string.Empty;

        [JsonPropertyName("direct_insert_handles")]
        public List<string> DirectInsertHandles { get; set; } = new();

        [JsonPropertyName("placements")]
        public List<NestingPlacement> Placements { get; set; } = new();
    }

    public class TextUpdateOperation
    {
        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;

        [JsonPropertyName("old_text")]
        public string OldText { get; set; } = string.Empty;

        [JsonPropertyName("new_text")]
        public string NewText { get; set; } = string.Empty;
    }

    public class DimensionTargetVerification
    {
        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;

        [JsonPropertyName("expected_measurement")]
        public double ExpectedMeasurement { get; set; }

        [JsonPropertyName("tolerance")]
        public double Tolerance { get; set; } = 0.05; // mm
    }

    public class RevisionCloudOperation
    {
        [JsonPropertyName("center")]
        public double[] Center { get; set; } = new double[2];

        [JsonPropertyName("radius")]
        public double Radius { get; set; } = 40.0;

        [JsonPropertyName("rev_number")]
        public string RevNumber { get; set; } = "02";
    }

    public class ArcUpdateOperation
    {
        [JsonPropertyName("arc_handle")]
        public string ArcHandle { get; set; } = string.Empty;

        [JsonPropertyName("arc_dimension_handle")]
        public string? ArcDimensionHandle { get; set; }

        [JsonPropertyName("radial_dimension_handle")]
        public string? RadialDimensionHandle { get; set; }

        [JsonPropertyName("new_radius")]
        public double? NewRadius { get; set; }

        [JsonPropertyName("new_arc_length")]
        public double? NewArcLength { get; set; }

        [JsonPropertyName("symmetric")]
        public bool Symmetric { get; set; } = false;
    }

    public class EditBatchResult
    {
        [JsonPropertyName("success")]
        public bool Success { get; set; }

        [JsonPropertyName("message")]
        public string Message { get; set; } = string.Empty;

        [JsonPropertyName("modified_count")]
        public int ModifiedCount { get; set; }

        [JsonPropertyName("change_summary")]
        public List<ChangeSummaryEntry> ChangeSummary { get; set; } = new();
    }

    public class ChangeSummaryEntry
    {
        [JsonPropertyName("entity_handle")]
        public string EntityHandle { get; set; } = string.Empty;

        [JsonPropertyName("entity_type")]
        public string EntityType { get; set; } = string.Empty;

        [JsonPropertyName("change_type")]
        public string ChangeType { get; set; } = string.Empty;

        [JsonPropertyName("before_value")]
        public string BeforeValue { get; set; } = string.Empty;

        [JsonPropertyName("after_value")]
        public string AfterValue { get; set; } = string.Empty;
    }

    public class DatabaseEditEngine
    {
        public EditBatchResult ApplyBatchEdits(Database db, EditBatchRequest request)
        {
            var result = new EditBatchResult();
            using var tr = db.TransactionManager.StartTransaction();
            try
            {
                var modifiedIds = new HashSet<ObjectId>();
                var rigidUnchangedDimIds = new HashSet<ObjectId>();
                var tableCellOnlyIds = new HashSet<ObjectId>();
                var initialDimMeasurements = new Dictionary<ObjectId, double>();
                var initialDimFeet = new Dictionary<ObjectId, (Point3d A, Point3d B)>();
                var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
                var msp = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);

                // Bản vẽ không ghi số ở chỗ cần sửa: chỉ dựng kích thước tạm lên bản chép, không sửa gì khác
                if (request.MeasuredDimensions.Count > 0)
                {
                    MeasuredDimensionHelper.Create(db, tr, msp, request.MeasuredDimensions, result.ChangeSummary);
                    tr.Commit();
                    result.Success = true;
                    result.ModifiedCount = request.MeasuredDimensions.Count;
                    result.Message = $"Đã dựng {request.MeasuredDimensions.Count} kích thước tạm từ nét vẽ.";
                    return result;
                }

                foreach (ObjectId objId in msp)
                {
                    if (tr.GetObject(objId, OpenMode.ForRead) is Dimension initDim && !initDim.IsErased)
                    {
                        initialDimMeasurements[objId] = initDim.Measurement;
                        if (EditCoordinateMapper.TryGetLinearFeet(initDim, out Point3d ifa, out Point3d ifb))
                            initialDimFeet[objId] = (ifa, ifb);
                    }
                }
                // Bóng đánh số lần sửa CŨ (elip/tròn nhỏ + số 1-3 ký tự bên trong): chụp vị trí để giữ nguyên sau khi sửa
                var bubbleSnapshot = SnapshotRevisionBubbles(tr, msp);
                // Chữ rời người vẽ chép đè khít lên chữ của kích thước: ghi nhớ cặp để chữ rời đi theo chữ kích thước
                var dimTextTwins = SnapshotDimTextTwins(tr, msp);

                var initialExtents = SheetFrameAutoFitHelper.CaptureExtents(tr, msp);

                // 0. Chụp toàn bộ điểm neo OSNAP của Dimension vào hình học gốc trước khi biến đổi
                var scopeHandles = CollectAllScopeHandles(request);
                var scopeEntities = new List<Entity>();
                var scopeDims = new List<Dimension>();
                foreach (string sh in scopeHandles)
                {
                    if (!TryGetObjectId(db, sh, out ObjectId sId)) continue;
                    if (tr.GetObject(sId, OpenMode.ForRead) is not Entity sEnt || sEnt.IsErased) continue;
                    if (sEnt is Dimension sd) scopeDims.Add(sd);
                    else scopeEntities.Add(sEnt);
                }

                // Luôn tự động gom thêm các Dimension giao với vùng bounding của scopeEntities để không bỏ sót chuỗi kích thước phụ thuộc
                if ((request.UniversalDimensionEdits.Count > 0 || request.Stretches.Count > 0) && scopeEntities.Count > 0)
                {
                    var minScope = new Point3d(double.MaxValue, double.MaxValue, -1e9);
                    var maxScope = new Point3d(double.MinValue, double.MinValue, 1e9);
                    foreach (var se in scopeEntities)
                    {
                        if (se.Bounds == null) continue;
                        var ext = se.GeometricExtents;
                        minScope = new Point3d(Math.Min(minScope.X, ext.MinPoint.X), Math.Min(minScope.Y, ext.MinPoint.Y), -1e9);
                        maxScope = new Point3d(Math.Max(maxScope.X, ext.MaxPoint.X), Math.Max(maxScope.Y, ext.MaxPoint.Y), 1e9);
                    }
                    if (minScope.X <= maxScope.X)
                    {
                        var dimSeen = new HashSet<ObjectId>(scopeDims.Select(d => d.ObjectId));
                        foreach (ObjectId objId in msp)
                        {
                            if (dimSeen.Contains(objId)) continue;
                            if (tr.GetObject(objId, OpenMode.ForRead) is Dimension d && !d.IsErased)
                            {
                                Point3d? checkPt1 = null;
                                Point3d? checkPt2 = null;
                                Point3d? checkPt3 = null;
                                Point3d? checkPt4 = null;
                                if (d is RotatedDimension rd) { checkPt1 = rd.XLine1Point; checkPt2 = rd.XLine2Point; }
                                else if (d is AlignedDimension ad) { checkPt1 = ad.XLine1Point; checkPt2 = ad.XLine2Point; }
                                else if (d is ArcDimension arcd) { checkPt1 = arcd.XLine1Point; checkPt2 = arcd.XLine2Point; }
                                else if (d is RadialDimension radd) { checkPt1 = radd.ChordPoint; checkPt2 = radd.Center; }
                                else if (d is DiametricDimension dd) { checkPt1 = dd.ChordPoint; checkPt2 = dd.FarChordPoint; }
                                else if (d is LineAngularDimension2 lad) { checkPt1 = lad.XLine1Start; checkPt2 = lad.XLine1End; checkPt3 = lad.XLine2Start; checkPt4 = lad.XLine2End; }
                                else if (d is Point3AngularDimension p3ad) { checkPt1 = p3ad.XLine1Point; checkPt2 = p3ad.XLine2Point; checkPt3 = p3ad.CenterPoint; }

                                bool PtInScope(Point3d? pt) =>
                                    pt.HasValue &&
                                    pt.Value.X >= minScope.X - 25.0 && pt.Value.X <= maxScope.X + 25.0 &&
                                    pt.Value.Y >= minScope.Y - 25.0 && pt.Value.Y <= maxScope.Y + 25.0;

                                bool inScope = PtInScope(checkPt1) || PtInScope(checkPt2) || PtInScope(checkPt3) || PtInScope(checkPt4);

                                if (inScope)
                                {
                                    scopeDims.Add(d);
                                    dimSeen.Add(objId);
                                }
                            }
                        }
                    }
                }

                if (request.UniversalDimensionEdits.Count > 0)
                {
                    EnsureUniqueBlockDefinitionsForScope(db, tr, scopeEntities);
                }

                var concentricState = new ConcentricBatchState();
                if (request.UniversalDimensionEdits.Count > 0)
                {
                    concentricState.CaptureInitialRadii(tr, scopeEntities);
                }

                var anchorBindings = (request.UniversalDimensionEdits.Count > 0 || scopeDims.Count > 0)
                    ? DimensionAnchorBinder.CaptureBindings(tr, scopeDims, scopeEntities, 2.5, msp)
                    : new List<DimensionAnchorBinding>();

                // Thu thập tất cả Handle thuộc RadialResizes & UniversalDimensionEdits để loại khỏi nhánh Stretch tuyến tính (tránh bị kéo lệch/gấp đôi)
                var radialManagedHandles = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var uEdit in request.UniversalDimensionEdits)
                {
                    if (!string.IsNullOrEmpty(uEdit.TargetDimHandle)) radialManagedHandles.Add(uEdit.TargetDimHandle);
                    foreach (var h in uEdit.ScopeEntityHandles) radialManagedHandles.Add(h);
                }
                foreach (var radialOp in request.RadialResizes)
                {
                    foreach (var h in radialOp.ConcentricCurveHandles) radialManagedHandles.Add(h);
                    foreach (var h in radialOp.RadialHoleHandles) radialManagedHandles.Add(h);
                    foreach (var h in radialOp.RadialDimHandles) radialManagedHandles.Add(h);
                    foreach (var h in radialOp.CrossbarStretchHandles) radialManagedHandles.Add(h);
                }

                // Bản sao cùng chi tiết (không ghi số): chụp hình nét nguồn trước khi sửa
                var replicaSnaps = PartReplicaHelper.Capture(db, tr, request.PartReplicas);

                // 0.5. Thực thi biến đổi hình học tổng quát theo phương Dimension gốc (UniversalDeformationSolver)
                // Vết cắt / ranh giới vùng kéo tính trên hình GỐC; lệnh trước có thể đã dời cả vùng này (đổi 1038 -> 850 rồi mới
                // đổi độ dày 25 -> 30): quy đổi theo vị trí hiện tại của hai chân kích thước.
                var originalFeet = new Dictionary<string, (Point3d A, Point3d B)>(StringComparer.OrdinalIgnoreCase);
                foreach (var uEdit in request.UniversalDimensionEdits)
                {
                    if (TryGetObjectId(db, uEdit.TargetDimHandle, out ObjectId fId) &&
                        EditCoordinateMapper.TryGetLinearFeet(tr.GetObject(fId, OpenMode.ForRead) as Dimension, out Point3d fa, out Point3d fb))
                        originalFeet[uEdit.TargetDimHandle] = (fa, fb);
                }
                var jointHealer = request.UniversalDimensionEdits.Count > 0 ? JointHealer.Capture(tr, msp) : null;
                var roundShapes = RoundShapeKeeper.Capture(tr, msp, request.UniversalDimensionEdits
                    .Select(u => TryGetObjectId(db, u.TargetDimHandle, out ObjectId rId) ? rId : ObjectId.Null).Where(id => !id.IsNull));
                var holeRows = EvenHoleRowHelper.Capture(db, tr, new HashSet<string>(
                    request.UniversalDimensionEdits.Select(u => u.TargetDimHandle).Where(h => !string.IsNullOrEmpty(h)), StringComparer.OrdinalIgnoreCase));
                foreach (var uEdit in request.UniversalDimensionEdits)
                {
                    if (originalFeet.TryGetValue(uEdit.TargetDimHandle, out var feet0) &&
                        TryGetObjectId(db, uEdit.TargetDimHandle, out ObjectId curId) &&
                        EditCoordinateMapper.TryGetLinearFeet(tr.GetObject(curId, OpenMode.ForRead) as Dimension, out Point3d curA, out Point3d curB))
                        EditCoordinateMapper.RemapEditCoordinates(uEdit, feet0.A, feet0.B, curA, curB);
                    UniversalDeformationSolver.ApplyUniversalDimensionChange(
                        db, tr, uEdit, modifiedIds, result.ChangeSummary, concentricState);
                    // Kích thước bộ giải vừa tự đặt chân (chân không có nét, cung uốn lại): điểm bắt CŨ không còn đúng, nhưng các
                    // lệnh sau (nửa khung 481.5 dời cả mép đã đổi 25 -> 30) vẫn phải kéo nó theo -> bắt lại điểm neo tại chỗ mới.
                    if (concentricState.SolverPlacedDims.Count > 0)
                    {
                        var placed = concentricState.SolverPlacedDims
                            .Where(id => !id.IsErased)
                            .Select(id => tr.GetObject(id, OpenMode.ForRead) as Dimension)
                            .Where(d => d != null).Select(d => d!).ToList();
                        var fresh = DimensionAnchorBinder.CaptureBindings(tr, placed, scopeEntities, 0.5, msp)
                            .ToDictionary(b => b.DimensionId);
                        foreach (var b in anchorBindings)
                            if (fresh.TryGetValue(b.DimensionId, out var nb)) nb.OriginalMeasurement = b.OriginalMeasurement;
                        anchorBindings.RemoveAll(b => fresh.ContainsKey(b.DimensionId));
                        anchorBindings.AddRange(fresh.Values);
                        foreach (var id in fresh.Keys) concentricState.SolverPlacedDims.Remove(id);
                    }
                    if (anchorBindings.Count > 0)
                    {
                        DimensionAnchorBinder.RebindAndRecomputeDimensions(db, tr,
                            anchorBindings.Where(b => !concentricState.SolverPlacedDims.Contains(b.DimensionId)), null);
                    }
                }

                // 0.7. Co giãn hình chiếu 3D Isometric theo đúng hướng trục (zero distortion)
                foreach (var isoOp in request.IsometricStretches)
                {
                    ApplyIsometricStretchOp(db, tr, isoOp, modifiedIds, result.ChangeSummary);
                }

                // 0.75. Sửa kích thước góc: xoay một cạnh quanh đỉnh góc
                foreach (var rotOp in request.Rotations)
                {
                    ApplyRotationOp(db, tr, rotOp, modifiedIds, result.ChangeSummary);
                }

                foreach (var pmOp in request.PointMoves)
                {
                    ApplyPointMoveOp(db, tr, pmOp, modifiedIds, result.ChangeSummary);
                }

                // 0.72. Đổi trục elip (tấm oval lắp khít đổi theo độ dày vỏ bao, kể cả elip trong block)
                foreach (var elOp in request.EllipseResizes)
                {
                    try { EllipseResizeHelper.Apply(db, tr, elOp, modifiedIds, result.ChangeSummary); }
                    catch (System.Exception elEx)
                    {
                        result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua đổi elip {elOp.Handle}: {elEx.Message}]";
                    }
                }

                // 0.75. Độ dày tấm thể hiện bằng nét đôi: đặt lại nét trong/ngoài cách đúng độ dày mới
                var skinLineSnap = SnapshotSkinLines(db, tr, request.SkinOffsets);
                foreach (var skOp in request.SkinOffsets)
                {
                    try { ApplySkinOffsetOp(db, tr, skOp, modifiedIds, result.ChangeSummary); }
                    catch (System.Exception skEx)
                    {
                        result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua nét đôi {skOp.Handle}: {skEx.Message}]";
                    }
                }
                try { RejoinSkinCorners(db, tr, request.SkinOffsets, skinLineSnap, modifiedIds); }
                catch (System.Exception rjEx)
                {
                    result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua nối góc nét đôi: {rjEx.Message}]";
                }

                // 0.8. Co giãn hình học bên trong BlockTableRecord (3D Isometric block & template chi tiết lồng trong nesting)
                foreach (var blkOp in request.BlockDeformations)
                {
                    ApplyBlockDeformationOp(db, tr, blkOp, modifiedIds, result.ChangeSummary);
                }

                // 0.9. Cập nhật lưới sắp xếp phôi cắt laser (nesting block) theo kích thước mới
                foreach (var nestOp in request.NestingGrids)
                {
                    ApplyNestingGridOp(db, tr, nestOp, modifiedIds, result.ChangeSummary);
                }

                // 1. Thực thi co giãn hình học (STRETCH) theo từng vùng CrossingBox & TargetHandles
                foreach (var op in request.Stretches)
                {
                    double minX = op.CrossingMin != null && op.CrossingMin.Length > 0 ? op.CrossingMin[0] : 0;
                    double minY = op.CrossingMin != null && op.CrossingMin.Length > 1 ? op.CrossingMin[1] : 0;
                    double maxX = op.CrossingMax != null && op.CrossingMax.Length > 0 ? op.CrossingMax[0] : 0;
                    double maxY = op.CrossingMax != null && op.CrossingMax.Length > 1 ? op.CrossingMax[1] : 0;
                    double dx = op.Displacement != null && op.Displacement.Length > 0 ? op.Displacement[0] : 0;
                    double dy = op.Displacement != null && op.Displacement.Length > 1 ? op.Displacement[1] : 0;

                    var minPt = new Point3d(minX, minY, -1e9);
                    var maxPt = new Point3d(maxX, maxY, 1e9);
                    var delta = new Vector3d(dx, dy, 0);

                    // Tự động gom thêm các đối tượng Annotation (DBText, MText, Leader, MLeader, Dimension)
                    // nằm trong vùng CrossingBox mở rộng (padding 45mm) để tịnh tiến đồng bộ
                    var candidateHandles = new HashSet<string>(op.TargetHandles);
                    double pad = 45.0;
                    var paddedMin = new Point3d(minX - pad, minY - pad, -1e9);
                    var paddedMax = new Point3d(maxX + pad, maxY + pad, 1e9);

                    foreach (ObjectId objId in msp)
                    {
                        if (tr.GetObject(objId, OpenMode.ForRead) is Entity candidate)
                        {
                            string h = candidate.Handle.ToString();
                            if (candidateHandles.Contains(h)) continue;

                            if (candidate is DBText dtRevB && dtRevB.ColorIndex == 1 && (dtRevB.TextString ?? string.Empty).Trim().Length <= 4) continue;
                            if (candidate is MText mtRevB && mtRevB.ColorIndex == 1 && (mtRevB.Text ?? string.Empty).Trim().Length <= 4) continue;
                            if (candidate is DBText || candidate is MText || candidate is Leader || candidate is MLeader || candidate is Dimension)
                            {
                                if (candidate.Bounds != null &&
                                    candidate.GeometricExtents.MinPoint.X <= paddedMax.X && candidate.GeometricExtents.MaxPoint.X >= paddedMin.X &&
                                    candidate.GeometricExtents.MinPoint.Y <= paddedMax.Y && candidate.GeometricExtents.MaxPoint.Y >= paddedMin.Y)
                                {
                                    candidateHandles.Add(h);
                                }
                            }
                        }
                    }

                    foreach (string handleStr in candidateHandles)
                    {
                        if (radialManagedHandles.Contains(handleStr)) continue;
                        if (!TryGetObjectId(db, handleStr, out ObjectId objId)) continue;
                        if (tr.GetObject(objId, OpenMode.ForWrite) is not Entity ent) continue;

                        double? preStretchMeas = ent is Dimension preDim ? preDim.Measurement : null;
                        if (StretchSingleEntity(ent, paddedMin, paddedMax, delta))
                        {
                            if (preStretchMeas.HasValue && ent is Dimension postDim)
                            {
                                bool measChanged = Math.Abs(postDim.Measurement - preStretchMeas.Value) > 0.05;
                                if (!modifiedIds.Contains(objId) && !measChanged) rigidUnchangedDimIds.Add(objId);
                                else if (measChanged) rigidUnchangedDimIds.Remove(objId);
                            }
                            modifiedIds.Add(objId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = handleStr,
                                EntityType = ent.GetType().Name,
                                ChangeType = "Geometry / Annotation Stretch",
                                BeforeValue = $"At Box [{minX:F1},{minY:F1}]",
                                AfterValue = $"Displacement [{dx:F1},{dy:F1}]"
                            });
                        }
                    }
                }

                // 1.5. Biến đổi hướng tâm đồng bộ cho Vành tròn đồng tâm, Lỗ chia độ PCD, Dim cung và Thanh giằng chữ thập (RADIAL_SCALE)
                foreach (var radialOp in request.RadialResizes)
                {
                    if (radialOp.Center == null || radialOp.Center.Length < 2 || Math.Abs(radialOp.DeltaRadius) < 1e-6)
                        continue;

                    var centerPt = new Point3d(radialOp.Center[0], radialOp.Center[1], 0);
                    double deltaR = radialOp.DeltaRadius;

                    // a) Cập nhật bán kính các đường tròn / cung tròn đồng tâm (giữ cố định tâm Center)
                    foreach (string curveHandle in radialOp.ConcentricCurveHandles)
                    {
                        if (!TryGetObjectId(db, curveHandle, out ObjectId curveId)) continue;
                        if (tr.GetObject(curveId, OpenMode.ForWrite) is not Entity curveEnt) continue;

                        if (curveEnt is Circle concCircle)
                        {
                            double oldR = concCircle.Radius;
                            double newR = oldR + deltaR;
                            if (newR > 1e-4)
                            {
                                concCircle.Radius = newR;
                                concCircle.RecordGraphicsModified(true);
                                modifiedIds.Add(curveId);
                                result.ChangeSummary.Add(new ChangeSummaryEntry
                                {
                                    EntityHandle = curveHandle,
                                    EntityType = "Circle",
                                    ChangeType = "Concentric Ring Radial Scale",
                                    BeforeValue = $"R={oldR:F2}mm",
                                    AfterValue = $"R={newR:F2}mm (Fixed Center)"
                                });
                            }
                        }
                        else if (curveEnt is Arc concArc)
                        {
                            double oldR = concArc.Radius;
                            double newR = Math.Max(1.0, oldR + deltaR);
                            concArc.Radius = newR;
                            concArc.RecordGraphicsModified(true);
                            modifiedIds.Add(curveId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = curveHandle,
                                EntityType = "Arc",
                                ChangeType = "Concentric Arc Radial Scale",
                                BeforeValue = $"R={oldR:F2}mm",
                                AfterValue = $"R={newR:F2}mm (Fixed Center)"
                            });
                        }
                        else if (curveEnt is Polyline concPl)
                        {
                            // Dịch chuyển hướng tâm mọi đỉnh và GIỮ NGUYÊN Bulge -> cung cong co giãn đồng tâm chuẩn xác
                            for (int i = 0; i < concPl.NumberOfVertices; i++)
                            {
                                Point3d pt = concPl.GetPoint3dAt(i);
                                Point3d newPt = MoveRadially(pt, centerPt, deltaR);
                                concPl.SetPointAt(i, new Point2d(newPt.X, newPt.Y));
                            }
                            concPl.RecordGraphicsModified(true);
                            modifiedIds.Add(curveId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = curveHandle,
                                EntityType = "Polyline",
                                ChangeType = "Concentric Bulge Polyline Radial Scale",
                                BeforeValue = $"R_delta_base",
                                AfterValue = $"DeltaR={deltaR:+F2}mm (Preserved Bulge)"
                            });
                        }
                    }

                    // b) Dịch chuyển hướng tâm các lỗ bu-lông / đường tâm lỗ trên PCD
                    foreach (string holeHandle in radialOp.RadialHoleHandles)
                    {
                        if (!TryGetObjectId(db, holeHandle, out ObjectId holeId)) continue;
                        if (tr.GetObject(holeId, OpenMode.ForWrite) is not Entity holeEnt) continue;

                        if (holeEnt is Circle holeCircle)
                        {
                            Point3d oldCenter = holeCircle.Center;
                            holeCircle.Center = MoveRadially(oldCenter, centerPt, deltaR);
                            holeCircle.RecordGraphicsModified(true);
                            modifiedIds.Add(holeId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = holeHandle,
                                EntityType = "Circle",
                                ChangeType = "PCD Hole Radial Move",
                                BeforeValue = $"({oldCenter.X:F1},{oldCenter.Y:F1})",
                                AfterValue = $"({holeCircle.Center.X:F1},{holeCircle.Center.Y:F1})"
                            });
                        }
                        else if (holeEnt is Arc holeArc)
                        {
                            Point3d oldCenter = holeArc.Center;
                            holeArc.Center = MoveRadially(oldCenter, centerPt, deltaR);
                            holeArc.RecordGraphicsModified(true);
                            modifiedIds.Add(holeId);
                        }
                        else if (holeEnt is Line holeCrossLine)
                        {
                            Point3d mid = holeCrossLine.StartPoint + ((holeCrossLine.EndPoint - holeCrossLine.StartPoint) * 0.5);
                            Vector3d radialShift = MoveRadially(mid, centerPt, deltaR) - mid;
                            holeCrossLine.StartPoint += radialShift;
                            holeCrossLine.EndPoint += radialShift;
                            holeCrossLine.RecordGraphicsModified(true);
                            modifiedIds.Add(holeId);
                        }
                    }

                    // c) Dịch chuyển hướng tâm chân đường gióng & đường đo cho các Dimension bám vành tròn (239.5, Ø, R)
                    foreach (string dimHandle in radialOp.RadialDimHandles)
                    {
                        if (!TryGetObjectId(db, dimHandle, out ObjectId dimId)) continue;
                        if (tr.GetObject(dimId, OpenMode.ForWrite) is not Dimension dim) continue;

                        double oldMeas = dim.Measurement;
                        if (dim is AlignedDimension ad)
                        {
                            ad.XLine1Point = MoveRadially(ad.XLine1Point, centerPt, deltaR);
                            ad.XLine2Point = MoveRadially(ad.XLine2Point, centerPt, deltaR);
                            ad.DimLinePoint = MoveRadially(ad.DimLinePoint, centerPt, deltaR);
                            ad.UsingDefaultTextPosition = true;
                        }
                        else if (dim is ArcDimension arcd)
                        {
                            arcd.XLine1Point = MoveRadially(arcd.XLine1Point, centerPt, deltaR);
                            arcd.XLine2Point = MoveRadially(arcd.XLine2Point, centerPt, deltaR);
                            arcd.ArcPoint = MoveRadially(arcd.ArcPoint, centerPt, deltaR);
                            arcd.CenterPoint = centerPt;
                        }
                        else if (dim is RotatedDimension rd)
                        {
                            rd.XLine1Point = MoveRadially(rd.XLine1Point, centerPt, deltaR);
                            rd.XLine2Point = MoveRadially(rd.XLine2Point, centerPt, deltaR);
                            rd.DimLinePoint = MoveRadially(rd.DimLinePoint, centerPt, deltaR);
                            rd.UsingDefaultTextPosition = true;
                        }
                        else if (dim is RadialDimension radd)
                        {
                            radd.Center = centerPt;
                            radd.ChordPoint = MoveRadially(radd.ChordPoint, centerPt, deltaR);
                        }
                        else if (dim is DiametricDimension dd)
                        {
                            dd.ChordPoint = MoveRadially(dd.ChordPoint, centerPt, deltaR);
                            dd.FarChordPoint = MoveRadially(dd.FarChordPoint, centerPt, deltaR);
                        }

                        if (!string.IsNullOrEmpty(dim.DimensionText) && !dim.DimensionText.Contains("<>"))
                        {
                            dim.DimensionText = string.Empty;
                        }
                        dim.RecordGraphicsModified(true);
                        dim.RecomputeDimensionBlock(true);
                        if (!modifiedIds.Contains(dimId) && Math.Abs(dim.Measurement - oldMeas) <= 0.05)
                            rigidUnchangedDimIds.Add(dimId);
                        else if (Math.Abs(dim.Measurement - oldMeas) > 0.05)
                            rigidUnchangedDimIds.Remove(dimId);
                        modifiedIds.Add(dimId);

                        result.ChangeSummary.Add(new ChangeSummaryEntry
                        {
                            EntityHandle = dimHandle,
                            EntityType = dim.GetType().Name,
                            ChangeType = "Radial Dimension Updated",
                            BeforeValue = $"{oldMeas:F2}mm",
                            AfterValue = $"{dim.Measurement:F2}mm"
                        });
                    }

                    // d) Kéo/rút đầu mút thanh giằng chữ thập chạm vành trong theo deltaR (giữ nguyên bề rộng thanh)
                    foreach (string cbHandle in radialOp.CrossbarStretchHandles)
                    {
                        if (!TryGetObjectId(db, cbHandle, out ObjectId cbId)) continue;
                        if (tr.GetObject(cbId, OpenMode.ForWrite) is not Line cbLine) continue;

                        double dx = Math.Abs(cbLine.EndPoint.X - cbLine.StartPoint.X);
                        double dy = Math.Abs(cbLine.EndPoint.Y - cbLine.StartPoint.Y);
                        bool isHorizBar = dx >= dy;
                        bool touched = false;

                        if (isHorizBar)
                        {
                            if (Math.Abs(cbLine.StartPoint.X - centerPt.X) > 40.0)
                            {
                                double signS = cbLine.StartPoint.X >= centerPt.X ? 1.0 : -1.0;
                                cbLine.StartPoint = new Point3d(cbLine.StartPoint.X + signS * deltaR, cbLine.StartPoint.Y, cbLine.StartPoint.Z);
                                touched = true;
                            }
                            if (Math.Abs(cbLine.EndPoint.X - centerPt.X) > 40.0)
                            {
                                double signE = cbLine.EndPoint.X >= centerPt.X ? 1.0 : -1.0;
                                cbLine.EndPoint = new Point3d(cbLine.EndPoint.X + signE * deltaR, cbLine.EndPoint.Y, cbLine.EndPoint.Z);
                                touched = true;
                            }
                        }
                        else
                        {
                            if (Math.Abs(cbLine.StartPoint.Y - centerPt.Y) > 40.0)
                            {
                                double signS = cbLine.StartPoint.Y >= centerPt.Y ? 1.0 : -1.0;
                                cbLine.StartPoint = new Point3d(cbLine.StartPoint.X, cbLine.StartPoint.Y + signS * deltaR, cbLine.StartPoint.Z);
                                touched = true;
                            }
                            if (Math.Abs(cbLine.EndPoint.Y - centerPt.Y) > 40.0)
                            {
                                double signE = cbLine.EndPoint.Y >= centerPt.Y ? 1.0 : -1.0;
                                cbLine.EndPoint = new Point3d(cbLine.EndPoint.X, cbLine.EndPoint.Y + signE * deltaR, cbLine.EndPoint.Z);
                                touched = true;
                            }
                        }

                        if (touched)
                        {
                            cbLine.RecordGraphicsModified(true);
                            modifiedIds.Add(cbId);
                        }
                    }
                }

                // 1.6. Hàng lỗ chia đều: mọi tờ chia đều lại theo hai mép mới (trước khi chép sang bản sao)
                try { EvenHoleRowHelper.Apply(tr, holeRows, modifiedIds, concentricState.SolverPlacedDims, result.ChangeSummary); }
                catch (System.Exception hrEx)
                {
                    result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua chia đều hàng lỗ: {hrEx.Message}]";
                }

                // 1.65. Thanh ở hình lắp không ghi bề rộng / bước lỗ: đặt theo đúng thanh ở tờ chi tiết
                try { BarSyncHelper.Apply(db, tr, request.BarSyncs, modifiedIds, result.ChangeSummary); }
                catch (System.Exception bsEx)
                {
                    result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua đồng bộ thanh không ghi số: {bsEx.Message}]";
                }

                // 1.68. Hình tròn vẽ bằng nhiều đoạn thẳng ngắn: kéo xong phải vẫn tròn (trước khi chép sang bản sao)
                try { roundShapes.Restore(tr, modifiedIds, concentricState.SolverPlacedDims, result.ChangeSummary); }
                catch (System.Exception rsEx)
                {
                    result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua giữ hình tròn: {rsEx.Message}]";
                }

                // 1.7. Bản sao cùng chi tiết ở tờ khác / trong block: đổi y hệt nét nguồn vừa sửa
                try { PartReplicaHelper.Apply(db, tr, replicaSnaps, modifiedIds, result.ChangeSummary); }
                catch (System.Exception repEx)
                {
                    result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua đồng bộ bản sao chi tiết: {repEx.Message}]";
                }

                // 1.75. Nét đường bao bị sót ngoài phạm vi sửa: kéo theo điểm nối đã dời để hình không bị hở
                try { jointHealer?.Heal(tr, modifiedIds, result.ChangeSummary); }
                catch (System.Exception jhEx)
                {
                    result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua nối lại nét hở: {jhEx.Message}]";
                }

                // 2. Tự động neo lại toàn bộ chân đường Dim đã gắn kết và biên dịch lại Block *D...
                var reboundDetails = new List<ReboundDimensionInfo>();
                var reboundSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                if (anchorBindings.Count > 0 &&
                    (request.UniversalDimensionEdits.Count > 0 || request.Stretches.Count > 0 || request.RadialResizes.Count > 0))
                {
                    // Kích thước đã được phép dời lỗ/rãnh (0.7) tự dựng lại chân: neo lại vào điểm bắt CŨ sẽ trả số đo về
                    // giá trị trước khi sửa (vd 184 -> 185 bị kéo về 184 khi đi chung lệnh kéo giãn khác).
                    var isoDimHandles = new HashSet<string>(
                        request.IsometricStretches.Where(o => !string.IsNullOrEmpty(o.DimHandle)).Select(o => o.DimHandle!),
                        StringComparer.OrdinalIgnoreCase);
                    // Nét đôi độ dày (0.75) đã tự đặt chân kích thước lên nét mới; nét cũ đã bị thay/dời. Neo lại theo điểm bắt
                    // CŨ sẽ trả độ dày về 2 (chân bám nét đã xoá) hoặc kéo kích thước tham khảo bám vào vách trong block lệch đi.
                    var skinDimHandles = new HashSet<string>(
                        request.SkinOffsets.SelectMany(o => o.DimHandles ?? new List<string>()), StringComparer.OrdinalIgnoreCase);
                    var skinEntHandles = new HashSet<string>(
                        request.SkinOffsets.SelectMany(o => new[] { o.Handle }.Concat(o.NeighborHandles ?? new List<string>())),
                        StringComparer.OrdinalIgnoreCase);
                    bool TouchesSkin(DimensionAnchorBinding b)
                    {
                        foreach (var a in new[] { b.Anchor1, b.Anchor2, b.Anchor3, b.Anchor4, b.CenterAnchor, b.LineOrArcAnchor })
                        {
                            if (a == null || a.TargetEntityId.IsNull) continue;
                            if (skinEntHandles.Contains(a.TargetEntityId.Handle.ToString())) return true;
                        }
                        return false;
                    }
                    // Chân kích thước đã được dời tường minh (0.7 point_moves, vd mép tấm oval lắp khít 911 -> 909 vẽ trong
                    // block): neo lại vào điểm bắt cũ trong block sẽ trả số đo về giá trị cũ.
                    var pmDimHandles = new HashSet<string>(
                        request.PointMoves.SelectMany(o => o.TargetHandles ?? new List<string>()), StringComparer.OrdinalIgnoreCase);
                    var step2Bindings = anchorBindings
                        .Where(b => !isoDimHandles.Contains(b.DimensionHandle) && !pmDimHandles.Contains(b.DimensionHandle)
                                    && !concentricState.SolverPlacedDims.Contains(b.DimensionId))
                        .Where(b => skinDimHandles.Count + skinEntHandles.Count == 0 ||
                                    (!skinDimHandles.Contains(b.DimensionHandle) && !TouchesSkin(b)))
                        .ToList();
                    var reboundHandles = DimensionAnchorBinder.RebindAndRecomputeDimensions(
                        db, tr, step2Bindings, reboundDetails);
                    foreach (var info in reboundDetails)
                    {
                        reboundSet.Add(info.Handle);
                        if (TryGetObjectId(db, info.Handle, out ObjectId dimId))
                        {
                            bool measChanged = Math.Abs(info.NewMeasurement - info.OldMeasurement) > 0.05;
                            if (!modifiedIds.Contains(dimId) && !measChanged) rigidUnchangedDimIds.Add(dimId);
                            else if (measChanged) rigidUnchangedDimIds.Remove(dimId);
                            modifiedIds.Add(dimId);
                        }
                        result.ChangeSummary.Add(new ChangeSummaryEntry
                        {
                            EntityHandle = info.Handle,
                            EntityType = info.DimensionType,
                            ChangeType = "Dimension Anchor Rebound",
                            BeforeValue = "Original OSNAP",
                            AfterValue = $"{info.NewMeasurement:F2}mm (Rebound & Recomputed)"
                        });
                    }
                }

                // 2.5. Siết chuẩn các kích thước đặc thù trên cụm vành tròn đồng tâm (tối đa 1 lần mỗi tâm đồng tâm)
                var enforcedRingCenters = new HashSet<string>(StringComparer.Ordinal);
                foreach (var uEdit in request.UniversalDimensionEdits)
                {
                    if (!TryGetObjectId(db, uEdit.TargetDimHandle, out ObjectId tdId)) continue;
                    if (tr.GetObject(tdId, OpenMode.ForRead) is not Dimension td) continue;

                    bool looksConcentric = (uEdit.ConcentricCenter != null && uEdit.ConcentricCenter.Length >= 2)
                        || td is RadialDimension || td is DiametricDimension
                        || (!string.IsNullOrEmpty(td.DimensionText) && (td.DimensionText.Contains("%%C", StringComparison.OrdinalIgnoreCase) || td.DimensionText.Contains("Ø")));
                    if (!looksConcentric) continue;

                    Point3d ringCenter = Point3d.Origin;
                    bool hasCenter = false;
                    if (uEdit.ConcentricCenter != null && uEdit.ConcentricCenter.Length >= 2)
                    {
                        Point3d approx = new Point3d(uEdit.ConcentricCenter[0], uEdit.ConcentricCenter[1], 0);
                        ringCenter = approx;
                        hasCenter = true;
                        foreach (var se in scopeEntities)
                        {
                            if (se is Circle sc && sc.Radius >= 50.0 && sc.Center.DistanceTo(approx) < 2.5) { ringCenter = sc.Center; break; }
                            if (se is Arc sa && sa.Radius >= 50.0 && sa.Center.DistanceTo(approx) < 2.5) { ringCenter = sa.Center; break; }
                        }
                    }
                    else if (td is RadialDimension radd) { ringCenter = radd.Center; hasCenter = true; }

                    if (!hasCenter) continue;
                    string centerKey = ConcentricBatchState.CenterKey(ringCenter);
                    if (!enforcedRingCenters.Add(centerKey)) continue;

                    double newOuterR = 0.0;
                    double newInnerR = double.MaxValue;
                    double origOuterR = 0.0;
                    double origInnerR = double.MaxValue;
                    void CollectRadiusFromEnt(Entity ent, double scale, Point3d entCenter)
                    {
                        double r = 0.0;
                        if (ent is Circle sc) r = sc.Radius * scale;
                        else if (ent is Arc sa) r = sa.Radius * scale;
                        if (r <= 50.0 || entCenter.DistanceTo(ringCenter) > 15.0) return;
                        newOuterR = Math.Max(newOuterR, r);
                        newInnerR = Math.Min(newInnerR, r);
                        if (concentricState.InitialCurveRadii.TryGetValue(ent.ObjectId, out double ir))
                        {
                            origOuterR = Math.Max(origOuterR, ir);
                            origInnerR = Math.Min(origInnerR, ir);
                        }
                    }
                    foreach (var se in scopeEntities)
                    {
                        if (se is Circle sc) CollectRadiusFromEnt(sc, 1.0, sc.Center);
                        else if (se is Arc sa) CollectRadiusFromEnt(sa, 1.0, sa.Center);
                        else if (se is BlockReference blk &&
                                 tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                                 !btr.IsFromExternalReference)
                        {
                            double bScale = Math.Max(1e-4, Math.Abs(blk.ScaleFactors.X));
                            Matrix3d xf = blk.BlockTransform;
                            foreach (ObjectId subId in btr)
                            {
                                if (tr.GetObject(subId, OpenMode.ForRead) is not Entity sEnt || sEnt.IsErased) continue;
                                if (sEnt is Circle subC) CollectRadiusFromEnt(subC, bScale, subC.Center.TransformBy(xf));
                                else if (sEnt is Arc subA) CollectRadiusFromEnt(subA, bScale, subA.Center.TransformBy(xf));
                            }
                        }
                    }
                    if (newOuterR <= 10.0) continue;
                    if (newInnerR == double.MaxValue) newInnerR = Math.Max(10.0, newOuterR - 25.0);

                    double estDeltaR = (origOuterR > 10.0) ? (newOuterR - origOuterR) : ((td is RadialDimension ? uEdit.NewMeasurement : uEdit.NewMeasurement * 0.5) - (td is RadialDimension ? td.Measurement : td.Measurement * 0.5));
                    if (Math.Abs(estDeltaR) < 1e-3 && request.RadialResizes.Count > 0) estDeltaR = request.RadialResizes[0].DeltaRadius;

                    var sheetDimHandles = new HashSet<string>(scopeDims.Select(d => d.Handle.ToString()), StringComparer.OrdinalIgnoreCase);
                    foreach (string dh in request.DimensionHandlesToRefresh) sheetDimHandles.Add(dh);

                    // Quét thêm toàn bộ Dimension nằm trong bán kính (oldOuterRadius + 180mm) quanh ringCenter trên tờ bản vẽ
                    double scanRadius = Math.Max(newOuterR, Math.Max(newOuterR - estDeltaR, origOuterR)) + 180.0;
                    foreach (ObjectId objId in msp)
                    {
                        if (tr.GetObject(objId, OpenMode.ForRead) is not Dimension md || md.IsErased || md.Bounds == null) continue;
                        var mext = md.GeometricExtents;
                        Point3d dMid = new Point3d((mext.MinPoint.X + mext.MaxPoint.X) * 0.5, (mext.MinPoint.Y + mext.MaxPoint.Y) * 0.5, 0);
                        if (dMid.DistanceTo(ringCenter) <= scanRadius)
                        {
                            sheetDimHandles.Add(md.Handle.ToString());
                        }
                    }

                    DimensionAnchorBinder.EnforceConcentricRingDimensions(
                        db, tr, ringCenter, newOuterR, newInnerR, estDeltaR, sheetDimHandles, modifiedIds,
                        initialDimFeet, origInnerR < double.MaxValue ? newInnerR - origInnerR : (double?)null);
                }

                // 2.6. Hỗ trợ RadialResizes trực tiếp nếu không đi qua UniversalDimensionEdits
                if (!request.PreserveDimensionGeometry && request.UniversalDimensionEdits.Count == 0 && request.RadialResizes.Count > 0)
                {
                    foreach (var rOp in request.RadialResizes)
                    {
                        if (rOp.Center == null || rOp.Center.Length < 2) continue;
                        Point3d ringCenter = new Point3d(rOp.Center[0], rOp.Center[1], 0);
                        double newOuterR = 0.0;
                        double newInnerR = double.MaxValue;
                        foreach (ObjectId objId in msp)
                        {
                            var ent = tr.GetObject(objId, OpenMode.ForRead);
                            if (ent is Circle sc && sc.Radius > 50.0 && sc.Center.DistanceTo(ringCenter) < 2.5)
                            {
                                newOuterR = Math.Max(newOuterR, sc.Radius);
                                newInnerR = Math.Min(newInnerR, sc.Radius);
                            }
                            else if (ent is Arc sa && sa.Radius > 50.0 && sa.Center.DistanceTo(ringCenter) < 2.5)
                            {
                                newOuterR = Math.Max(newOuterR, sa.Radius);
                                newInnerR = Math.Min(newInnerR, sa.Radius);
                            }
                        }
                        if (newOuterR <= 10.0) continue;
                        if (newInnerR == double.MaxValue) newInnerR = Math.Max(10.0, newOuterR - 25.0);

                        double scanRadius = Math.Max(newOuterR, Math.Max(newOuterR - rOp.DeltaRadius, 100.0)) + 180.0;
                        var sheetDimHandles = new HashSet<string>(rOp.RadialDimHandles, StringComparer.OrdinalIgnoreCase);
                        foreach (string dh in request.DimensionHandlesToRefresh) sheetDimHandles.Add(dh);
                        foreach (ObjectId objId in msp)
                        {
                            if (tr.GetObject(objId, OpenMode.ForRead) is not Dimension md || md.IsErased || md.Bounds == null) continue;
                            var mext = md.GeometricExtents;
                            Point3d dMid = new Point3d((mext.MinPoint.X + mext.MaxPoint.X) * 0.5, (mext.MinPoint.Y + mext.MaxPoint.Y) * 0.5, 0);
                            if (dMid.DistanceTo(ringCenter) <= scanRadius)
                            {
                                sheetDimHandles.Add(md.Handle.ToString());
                            }
                        }
                        DimensionAnchorBinder.EnforceConcentricRingDimensions(
                            db, tr, ringCenter, newOuterR, newInnerR, rOp.DeltaRadius, sheetDimHandles, modifiedIds);
                    }
                }

                // Ép AutoCAD 2027 biên dịch lại Anonymous Block (*D...) cho các Dimension còn lại trong DimensionHandlesToRefresh
                IEnumerable<string> refreshHandles = request.DimensionHandlesToRefresh;
                if (request.RecomputeAllDimensions && request.DimensionHandlesToRefresh.Count == 0)
                {
                    var allMspDims = new List<string>();
                    foreach (ObjectId objId in msp)
                    {
                        if (tr.GetObject(objId, OpenMode.ForRead) is Dimension md && !md.IsErased)
                        {
                            allMspDims.Add(md.Handle.ToString());
                        }
                    }
                    refreshHandles = allMspDims;
                }

                foreach (string dimHandle in refreshHandles)
                {
                    if (reboundSet.Contains(dimHandle)) continue;
                    if (!TryGetObjectId(db, dimHandle, out ObjectId dimId)) continue;
                    if (tr.GetObject(dimId, OpenMode.ForWrite) is Dimension dim)
                    {
                        string oldText = dim.DimensionText ?? string.Empty;
                        double oldMeas = dim.Measurement;

                        if (!request.PreserveDimensionGeometry)
                        {
                            // Đối với UniversalDimensionEdits: các Dimension KHÔNG thay đổi hình học không bị xóa ghi chú / ép đỏ nhầm
                            if (request.UniversalDimensionEdits.Count > 0)
                            {
                                bool isPlainNumericOverride = !string.IsNullOrWhiteSpace(oldText) &&
                                    !oldText.Contains("<>", StringComparison.Ordinal) &&
                                    double.TryParse(oldText.Trim().Replace(",", "."), NumberStyles.Float, CultureInfo.InvariantCulture, out double parsedNum) &&
                                    Math.Abs(parsedNum - oldMeas) > 0.1;

                                if (!isPlainNumericOverride)
                                {
                                    continue;
                                }
                            }

                            if (!string.IsNullOrEmpty(dim.DimensionText) && !dim.DimensionText.Contains("<>"))
                            {
                                DimensionAnchorBinder.SanitizeDimensionTextOverride(dim, oldMeas);
                            }

                            // Tự động giải phóng vị trí chữ về mặc định nếu chữ nằm trong khẩu độ đường kích thước
                            // Tránh việc AutoCAD 2027 tự ý vẽ thêm đường gãy ngang / chân giá leader (dogleg shelf)
                            if (dim is RotatedDimension rd)
                            {
                                double minX = Math.Min(rd.XLine1Point.X, rd.XLine2Point.X);
                                double maxX = Math.Max(rd.XLine1Point.X, rd.XLine2Point.X);
                                double minY = Math.Min(rd.XLine1Point.Y, rd.XLine2Point.Y);
                                double maxY = Math.Max(rd.XLine1Point.Y, rd.XLine2Point.Y);
                                bool isHoriz = Math.Abs(rd.XLine1Point.Y - rd.XLine2Point.Y) < Math.Abs(rd.XLine1Point.X - rd.XLine2Point.X);
                                if (isHoriz && rd.TextPosition.X >= (minX - 5.0) && rd.TextPosition.X <= (maxX + 5.0))
                                {
                                    dim.UsingDefaultTextPosition = true;
                                }
                                else if (!isHoriz && rd.TextPosition.Y >= (minY - 5.0) && rd.TextPosition.Y <= (maxY + 5.0))
                                {
                                    dim.UsingDefaultTextPosition = true;
                                }
                            }
                            else if (dim is AlignedDimension ad)
                            {
                                double minX = Math.Min(ad.XLine1Point.X, ad.XLine2Point.X);
                                double maxX = Math.Max(ad.XLine1Point.X, ad.XLine2Point.X);
                                if (ad.TextPosition.X >= (minX - 5.0) && ad.TextPosition.X <= (maxX + 5.0))
                                {
                                    dim.UsingDefaultTextPosition = true;
                                }
                            }
                        }

                        dim.RecordGraphicsModified(true);
                        dim.RecomputeDimensionBlock(true);
                        if (!modifiedIds.Contains(dimId) && Math.Abs(dim.Measurement - oldMeas) <= 0.05)
                            rigidUnchangedDimIds.Add(dimId);
                        else if (Math.Abs(dim.Measurement - oldMeas) > 0.05)
                            rigidUnchangedDimIds.Remove(dimId);
                        modifiedIds.Add(dimId);

                        result.ChangeSummary.Add(new ChangeSummaryEntry
                        {
                            EntityHandle = dimHandle,
                            EntityType = dim.GetType().Name,
                            ChangeType = "Dimension Block Recomputed",
                            BeforeValue = $"{oldMeas:F2}mm (Text: '{oldText}')",
                            AfterValue = $"{dim.Measurement:F2}mm (Clean native block)"
                        });
                    }
                }

                // 3. Cập nhật nội dung Bảng kê (BOM) / Bảng lịch sử sửa đổi / Thuộc tính Block (ATTRIB & ACAD_TABLE)
                var lockedTextIds = new HashSet<ObjectId>();
                foreach (var txtOp in request.TextUpdates)
                {
                    if (string.IsNullOrWhiteSpace(txtOp.Handle)) continue;
                    string rawHandle = txtOp.Handle;
                    int cellRow = -1, cellCol = -1;
                    if (rawHandle.Contains('#'))
                    {
                        var parts = rawHandle.Split('#', 2);
                        rawHandle = parts[0];
                        var rc = parts[1].Split(',');
                        if (rc.Length == 2)
                        {
                            int.TryParse(rc[0], out cellRow);
                            int.TryParse(rc[1], out cellCol);
                        }
                    }
                    if (!TryGetObjectId(db, rawHandle, out ObjectId txtId)) continue;
                    var obj = tr.GetObject(txtId, OpenMode.ForWrite);

                    if (obj is DBText dbt)
                    {
                        string old = dbt.TextString;
                        string finalText = NormalizeCadSymbolsForStyle(tr, dbt.TextStyleId, old, txtOp.NewText ?? string.Empty);
                        if (old != finalText)
                        {
                            if (!string.IsNullOrEmpty(old) && finalText.Length > old.Length)
                            {
                                double ratio = (double)old.Length / Math.Max(1, finalText.Length);
                                dbt.WidthFactor = Math.Clamp(dbt.WidthFactor * ratio, 0.45, 1.0);
                            }
                            dbt.TextString = finalText;
                            dbt.RecordGraphicsModified(true);
                            modifiedIds.Add(txtId);
                            lockedTextIds.Add(txtId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = txtOp.Handle,
                                EntityType = "DBText",
                                ChangeType = "Text Replacement",
                                BeforeValue = old,
                                AfterValue = finalText
                            });
                        }
                    }
                    else if (obj is AttributeReference att)
                    {
                        string old = att.TextString;
                        string finalText = NormalizeCadSymbolsForStyle(tr, att.TextStyleId, old, txtOp.NewText ?? string.Empty);
                        if (old != finalText)
                        {
                            att.TextString = finalText;
                            att.RecordGraphicsModified(true);
                            modifiedIds.Add(txtId);
                            lockedTextIds.Add(txtId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = txtOp.Handle,
                                EntityType = "AttributeReference",
                                ChangeType = "Text Replacement",
                                BeforeValue = old,
                                AfterValue = finalText
                            });
                        }
                    }
                    else if (obj is MText mt)
                    {
                        string old = mt.Contents;
                        string cleanOld = System.Text.RegularExpressions.Regex.Replace(mt.Text ?? old, @"\s+", " ").Trim();
                        string cleanNew = System.Text.RegularExpressions.Regex.Replace(txtOp.NewText ?? string.Empty, @"\s+", " ").Trim();
                        if (cleanOld != cleanNew && old != txtOp.NewText)
                        {
                            string finalContents = ReplaceMTextPreservingFormatting(tr, mt, txtOp.OldText, txtOp.NewText ?? string.Empty);
                            mt.Contents = finalContents;
                            mt.RecordGraphicsModified(true);
                            modifiedIds.Add(txtId);
                            lockedTextIds.Add(txtId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = txtOp.Handle,
                                EntityType = "MText",
                                ChangeType = "Text Replacement",
                                BeforeValue = old,
                                AfterValue = finalContents
                            });
                        }
                    }
                    else if (obj is Table tbl)
                    {
                        // Guard against blind/hallucinated overwrites when OldText is missing
                        if (!string.IsNullOrWhiteSpace(txtOp.OldText))
                        {
                            bool CellContainsTarget(int row, int col)
                            {
                                string oldVal = tbl.Cells[row, col].TextString ?? string.Empty;
                                string plainVal = string.Empty;
                                try { plainVal = tbl.Cells[row, col].GetTextString(FormatOption.IgnoreMtextFormat) ?? string.Empty; } catch { }
                                string escOld = ToShxEscapes(txtOp.OldText);
                                return oldVal.Contains(txtOp.OldText, StringComparison.OrdinalIgnoreCase) ||
                                    oldVal.Contains(escOld, StringComparison.OrdinalIgnoreCase) ||
                                    (!string.IsNullOrEmpty(plainVal) &&
                                     (plainVal.Contains(txtOp.OldText, StringComparison.OrdinalIgnoreCase) ||
                                      DecodeShxEscapes(plainVal).Contains(DecodeShxEscapes(txtOp.OldText), StringComparison.OrdinalIgnoreCase)));
                            }

                            void ApplyCellUpdate(int row, int col, string entryHandle)
                            {
                                string old = tbl.Cells[row, col].TextString ?? string.Empty;
                                string rep = ReplaceTableCellPreservingFormatting(tr, tbl, row, col, txtOp.OldText, txtOp.NewText ?? string.Empty);
                                if (rep != old)
                                {
                                    tbl.Cells[row, col].TextString = rep;
                                    if (request.HighlightModified)
                                    {
                                        try { tbl.Cells[row, col].ContentColor = Color.FromColorIndex(ColorMethod.ByAci, 1); } catch { }
                                    }
                                    tbl.RecordGraphicsModified(true);
                                    modifiedIds.Add(txtId);
                                    tableCellOnlyIds.Add(txtId);
                                    result.ChangeSummary.Add(new ChangeSummaryEntry
                                    {
                                        EntityHandle = entryHandle,
                                        EntityType = "Table",
                                        ChangeType = "Table Cell Replacement",
                                        BeforeValue = old,
                                        AfterValue = rep
                                    });
                                }
                            }

                            bool matchedSpecificCell = false;
                            if (cellRow >= 0 && cellRow < tbl.Rows.Count && cellCol >= 0 && cellCol < tbl.Columns.Count &&
                                CellContainsTarget(cellRow, cellCol))
                            {
                                ApplyCellUpdate(cellRow, cellCol, txtOp.Handle);
                                matchedSpecificCell = true;
                            }
                            if (!matchedSpecificCell)
                            {
                                for (int r = 0; r < tbl.Rows.Count; r++)
                                {
                                    for (int c = 0; c < tbl.Columns.Count; c++)
                                    {
                                        if (CellContainsTarget(r, c))
                                        {
                                            ApplyCellUpdate(r, c, $"{rawHandle}#{r},{c}");
                                        }
                                    }
                                }
                            }
                        }
                    }
                    else if (obj is Dimension dTxt)
                    {
                        string old = dTxt.DimensionText ?? string.Empty;
                        ObjectId dimTextStyleId = ObjectId.Null;
                        try
                        {
                            if (!dTxt.DimensionStyle.IsNull && tr.GetObject(dTxt.DimensionStyle, OpenMode.ForRead) is DimStyleTableRecord dstr)
                                dimTextStyleId = dstr.Dimtxsty;
                        }
                        catch { }
                        string finalDimText = NormalizeCadSymbolsForStyle(tr, dimTextStyleId, old, txtOp.NewText ?? string.Empty);
                        if (old != finalDimText)
                        {
                            dTxt.DimensionText = finalDimText;
                            dTxt.RecordGraphicsModified(true);
                            dTxt.RecomputeDimensionBlock(true);
                            modifiedIds.Add(txtId);
                            lockedTextIds.Add(txtId);
                            result.ChangeSummary.Add(new ChangeSummaryEntry
                            {
                                EntityHandle = txtOp.Handle,
                                EntityType = dTxt.GetType().Name,
                                ChangeType = "Dimension Text Override Update",
                                BeforeValue = old,
                                AfterValue = finalDimText
                            });
                        }
                    }
                }

                // 3.5. Xử lý chuyên biệt cho các cung tròn Arc, ArcDimension và RadialDimension
                foreach (var arcOp in request.ArcUpdates)
                {
                    if (!TryGetObjectId(db, arcOp.ArcHandle, out ObjectId arcId)) continue;
                    if (tr.GetObject(arcId, OpenMode.ForWrite) is not Arc arc) continue;

                    double oldR = arc.Radius;
                    double oldLen = arc.Length;

                    if (arcOp.NewRadius.HasValue && arcOp.NewRadius.Value > 1e-4)
                    {
                        arc.Radius = arcOp.NewRadius.Value;
                    }

                    if (arcOp.NewArcLength.HasValue && arcOp.NewArcLength.Value > 1e-4 && arc.Radius > 1e-4)
                    {
                        double deltaTheta = arcOp.NewArcLength.Value / arc.Radius;
                        if (arcOp.Symmetric)
                        {
                            double midAngle = (arc.StartAngle + arc.EndAngle) * 0.5;
                            arc.StartAngle = midAngle - (deltaTheta * 0.5);
                            arc.EndAngle = midAngle + (deltaTheta * 0.5);
                        }
                        else
                        {
                            arc.EndAngle = arc.StartAngle + deltaTheta;
                        }
                    }
                    arc.RecordGraphicsModified(true);
                    modifiedIds.Add(arcId);

                    // Cập nhật ArcDimension đi kèm (nếu có)
                    if (!string.IsNullOrEmpty(arcOp.ArcDimensionHandle) &&
                        TryGetObjectId(db, arcOp.ArcDimensionHandle, out ObjectId arcdId) &&
                        tr.GetObject(arcdId, OpenMode.ForWrite) is ArcDimension arcd)
                    {
                        arcd.XLine1Point = arc.StartPoint;
                        arcd.XLine2Point = arc.EndPoint;
                        arcd.CenterPoint = arc.Center;
                        arcd.ArcPoint = arc.GetPointAtParameter((arc.StartParam + arc.EndParam) * 0.5);
                        arcd.DimensionText = string.Empty; // Xóa text override cũ, để AutoCAD tự hiển thị ký hiệu ⌒ + chiều dài cung thật
                        arcd.RecordGraphicsModified(true);
                        arcd.RecomputeDimensionBlock(true);
                        modifiedIds.Add(arcdId);
                    }

                    // Cập nhật RadialDimension đi kèm (nếu có)
                    if (!string.IsNullOrEmpty(arcOp.RadialDimensionHandle) &&
                        TryGetObjectId(db, arcOp.RadialDimensionHandle, out ObjectId raddId) &&
                        tr.GetObject(raddId, OpenMode.ForWrite) is RadialDimension radd)
                    {
                        radd.Center = arc.Center;
                        radd.ChordPoint = arc.GetPointAtParameter((arc.StartParam + arc.EndParam) * 0.5);
                        radd.DimensionText = string.Empty;
                        radd.RecordGraphicsModified(true);
                        radd.RecomputeDimensionBlock(true);
                        modifiedIds.Add(raddId);
                    }

                    result.ChangeSummary.Add(new ChangeSummaryEntry
                    {
                        EntityHandle = arcOp.ArcHandle,
                        EntityType = "Arc",
                        ChangeType = "Arc Geometry / Dimension Update",
                        BeforeValue = $"R={oldR:F1}, Len={oldLen:F2}",
                        AfterValue = $"R={arc.Radius:F1}, Len={arc.Length:F2}"
                    });
                }

                // 3.4. Tự động cân chỉnh vị trí hình chiếu trong khung & giãn khung bản vẽ nếu chi tiết vượt khung an toàn
                SheetFrameAutoFitHelper.FitAndExpandFrames(db, msp, tr, modifiedIds, result, initialExtents);

                // 3.5. TỰ ĐỘNG GIÓNG THẲNG HÀNG NGANG CHỮ KÍCH THƯỚC SONG SONG (Parallel Dimension Text Alignment)
                // Đảm bảo mọi cặp kích thước song song (ví dụ: 1006 và 1066/1070) luôn luôn nằm ngay ngắn ngang hàng nhau như bản vẽ gốc
                AlignParallelDimensions(msp, tr, modifiedIds);

                // 3.6. KHỬ CHỒNG CHÉO CHỮ KÍCH THƯỚC & KÝ HIỆU KỸ THUẬT SAU SỬA (Annotation Collision Avoidance)
                var editedTargetDimHandles = new HashSet<string>(
                    request.UniversalDimensionEdits
                        .Select(u => u.TargetDimHandle)
                        .Where(h => !string.IsNullOrWhiteSpace(h)),
                    StringComparer.OrdinalIgnoreCase);
                foreach (var modId in modifiedIds)
                {
                    if (!initialDimMeasurements.TryGetValue(modId, out double origMeas)) continue;
                    if (tr.GetObject(modId, OpenMode.ForRead) is Dimension dChk && !dChk.IsErased)
                    {
                        if (editedTargetDimHandles.Contains(dChk.Handle.ToString()))
                        {
                            rigidUnchangedDimIds.Remove(modId);
                            continue;
                        }
                        if (Math.Abs(dChk.Measurement - origMeas) <= 0.05)
                            rigidUnchangedDimIds.Add(modId);
                        else
                            rigidUnchangedDimIds.Remove(modId);
                    }
                }
                AnnotationCollisionAvoidance.Resolve(db, msp, tr, modifiedIds, lockedTextIds, rigidUnchangedDimIds);

                // 3.65. Chân kích thước bám theo đường cong (cung bị kéo) có thể trượt vài phần nghìn mm -> số hiện "30.997"
                // thay vì "31" người dùng yêu cầu. Kích thước nào lệch số đích < 0.02mm thì chỉnh chân cho đúng số đích.
                {
                    var targetVals = new List<double>();
                    foreach (var u in request.UniversalDimensionEdits) targetVals.Add(u.NewMeasurement);
                    foreach (var v in request.DimensionVerifications) targetVals.Add(v.ExpectedMeasurement);
                    var targetByHandle = new Dictionary<string, (double Val, string Mode)>(StringComparer.OrdinalIgnoreCase);
                    foreach (var u in request.UniversalDimensionEdits)
                        if (!string.IsNullOrEmpty(u.TargetDimHandle)) targetByHandle[u.TargetDimHandle] = (u.NewMeasurement, (u.AnchorMode ?? "center").ToLowerInvariant());
                    // Xét cả kích thước bị dời chân khi neo lại (không nằm trong modifiedIds) cho nhánh trả số cũ
                    var fixScan = new HashSet<ObjectId>(modifiedIds);
                    foreach (var kid in initialDimMeasurements.Keys) fixScan.Add(kid);
                    foreach (var modId in fixScan)
                    {
                        try
                        {
                            if (tr.GetObject(modId, OpenMode.ForRead) is not Dimension dSnap || dSnap.IsErased) continue;
                            if (dSnap is not RotatedDimension && dSnap is not AlignedDimension) continue;
                            if (!initialDimMeasurements.TryGetValue(modId, out double mInit)) continue;
                            double mNow = dSnap.Measurement;
                            if (Math.Abs(mNow - mInit) > 0.05 && !modifiedIds.Contains(modId)) continue;
                            string hh = dSnap.Handle.ToString();
                            double best = double.NaN;
                            string mode = "xline1";
                            bool isTarget = targetByHandle.TryGetValue(hh, out var tv);
                            if (Math.Abs(mNow - mInit) <= 0.05)
                            {
                                // Kích thước ngang/dọc KHÔNG được yêu cầu đổi nhưng trôi vài phần nghìn mm (30 -> 30.016)
                                // do chân bám đường bị kéo: trả về đúng số cũ.
                                if (isTarget || dSnap is not RotatedDimension) continue;
                                if (Math.Abs(mNow - mInit) <= 1e-4 || Math.Abs(mNow - mInit) >= 0.02) continue;
                                best = mInit;
                            }
                            else if (isTarget) { best = tv.Val; mode = tv.Mode; }
                            else
                            {
                                foreach (double t in targetVals)
                                    if (Math.Abs(t - mInit) > 0.05 && (double.IsNaN(best) || Math.Abs(t - mNow) < Math.Abs(best - mNow))) best = t;
                            }
                            if (double.IsNaN(best)) continue;
                            double err = best - mNow;
                            if (Math.Abs(err) <= 1e-4 || Math.Abs(err) >= 0.02) continue;
                            double lfac = Math.Abs(dSnap.Dimlfac) > 1e-9 ? Math.Abs(dSnap.Dimlfac) : 1.0;
                            double corr = err / lfac;
                            Point3d p1, p2;
                            Vector3d dir;
                            if (dSnap is RotatedDimension r0)
                            {
                                p1 = r0.XLine1Point; p2 = r0.XLine2Point;
                                dir = new Vector3d(Math.Cos(r0.Rotation), Math.Sin(r0.Rotation), 0);
                            }
                            else
                            {
                                var a0 = (AlignedDimension)dSnap;
                                p1 = a0.XLine1Point; p2 = a0.XLine2Point;
                                var dv = p2 - p1;
                                if (dv.Length < 1e-9) continue;
                                dir = dv.GetNormal();
                            }
                            double sgn = (p2 - p1).DotProduct(dir) >= 0 ? 1.0 : -1.0;
                            // Dời chân phía đang chuyển động (xline1 = chân 1 cố định -> dời chân 2, và ngược lại)
                            if (mode == "xline2") p1 = p1 - dir * (sgn * corr);
                            else if (mode == "center") { p2 = p2 + dir * (sgn * corr * 0.5); p1 = p1 - dir * (sgn * corr * 0.5); }
                            else p2 = p2 + dir * (sgn * corr);
                            if (!dSnap.IsWriteEnabled) dSnap.UpgradeOpen();
                            if (dSnap is RotatedDimension r1) { r1.XLine1Point = p1; r1.XLine2Point = p2; }
                            else { var a1 = (AlignedDimension)dSnap; a1.XLine1Point = p1; a1.XLine2Point = p2; }
                            dSnap.RecomputeDimensionBlock(true);
                        }
                        catch { }
                    }
                }

                // 3.7. Số mới có phần lẻ (3 -> 3.5) mà kiểu kích thước chỉ hiện số nguyên: AutoCAD làm tròn thành "4".
                // Tăng số chữ số thập phân của riêng kích thước đã đổi cho tới khi hiện đúng số (tối đa 3 chữ số).
                foreach (var modId in modifiedIds.Concat(initialDimMeasurements.Keys).Distinct().ToList())
                {
                    try
                    {
                        if (tr.GetObject(modId, OpenMode.ForRead) is not Dimension dDec || dDec.IsErased) continue;
                        if (!string.IsNullOrEmpty(dDec.DimensionText) && !dDec.DimensionText.Contains("<>")) continue;
                        if (initialDimMeasurements.TryGetValue(modId, out double m0) && Math.Abs(dDec.Measurement - m0) <= 1e-4) continue;
                        double mv = dDec.Measurement;
                        if (dDec is LineAngularDimension2 || dDec is Point3AngularDimension) continue;
                        int dec = dDec.Dimdec;
                        // Phần dư hình học (tổng 549.034 vẽ lệch 0.034 -> mép 97.983): kích thước vốn ghi 87.5 phải ghi 98, không
                        // ghi 97.983. Giữ đúng số chữ số thập phân mà kích thước này đang hiện khi phần lệch chỉ vài phần trăm mm.
                        if (initialDimMeasurements.TryGetValue(modId, out double mOld))
                        {
                            double oldRound = Math.Round(mOld, Math.Clamp(dec, 0, 8));
                            int kOld = 0;
                            while (kOld < dec && Math.Abs(oldRound - Math.Round(oldRound, kOld)) > 1e-9) kOld++;
                            double off = Math.Abs(mv - Math.Round(mv, kOld));
                            // Số lẻ do chính người dùng yêu cầu (3 -> 3.02) thì phải hiện đủ
                            bool asked = request.UniversalDimensionEdits.Any(u => Math.Abs(u.NewMeasurement - mv) <= 0.005 &&
                                                                                   Math.Abs(u.NewMeasurement - Math.Round(u.NewMeasurement, kOld)) > 1e-6);
                            // Người vẽ vốn bỏ phần dư của chính hình này (đo 988.071 ghi 988): số mới 800.071 cũng ghi 800
                            double resOld = mOld - Math.Round(mOld, kOld), resNew = mv - Math.Round(mv, kOld);
                            bool sameResidual = Math.Abs(resOld) > 0.005 && Math.Abs(resOld - resNew) <= 0.01;
                            if (!asked && off > 0.005 && (off <= 0.025 || sameResidual))
                            {
                                if (kOld >= dec) continue;
                                if (!dDec.IsWriteEnabled) dDec.UpgradeOpen();
                                dDec.Dimdec = kOld;
                                dDec.RecomputeDimensionBlock(true);
                                continue;
                            }
                        }
                        // Sai số hình học vài phần nghìn (30.997 thay vì 31) KHÔNG phải số người dùng đặt: chỉ thêm chữ số
                        // thập phân khi số mới thật sự có phần lẻ (3 -> 3.5), dung sai 0.005mm
                        const double geomTol = 0.005;
                        if (Math.Abs(mv - Math.Round(mv, dec)) <= geomTol) continue;
                        int need = dec;
                        while (need < 3 && Math.Abs(mv - Math.Round(mv, need)) > geomTol) need++;
                        if (Math.Abs(mv - Math.Round(mv, need)) > geomTol) continue; // số lẻ do sai số hình học, không phải số người dùng đặt
                        if (!dDec.IsWriteEnabled) dDec.UpgradeOpen();
                        dDec.Dimdec = need;
                        dDec.RecomputeDimensionBlock(true);
                    }
                    catch { }
                }

                // 4. KIỂM SOÁT AN TOÀN TRƯỚC COMMIT: Xác thực con số kích thước thực tế
                foreach (var ver in request.DimensionVerifications)
                {
                    if (!TryGetObjectId(db, ver.Handle, out ObjectId dimId)) continue;
                    if (tr.GetObject(dimId, OpenMode.ForRead) is Dimension dim)
                    {
                        double diff = Math.Abs(dim.Measurement - ver.ExpectedMeasurement);
                        if (diff > ver.Tolerance)
                        {
                            throw new InvalidOperationException(
                                $"[KIỂM SOÁT AN TOÀN CAD] Kích thước sau khi sửa ({dim.Measurement:F2}mm) " +
                                $"không khớp số đo mục tiêu ({ver.ExpectedMeasurement:F2}mm, lệch {diff:F3}mm). " +
                                $"Giao dịch bị huỷ tự động để bảo toàn bản vẽ gốc.");
                        }
                    }
                }

                // 4.9. Kích thước người vẽ GHI TAY một số khác nét vẽ (nét 3 nhưng ghi "1.5"): hình đã kéo theo đúng tỉ lệ,
                // giờ ghi số mới người dùng yêu cầu (bước làm sạch chữ ghi đè phía trên đã xóa số cũ).
                foreach (var uEdit in request.UniversalDimensionEdits)
                {
                    if (string.IsNullOrWhiteSpace(uEdit.NewTextOverride)) continue;
                    if (!TryGetObjectId(db, uEdit.TargetDimHandle, out ObjectId otId)) continue;
                    if (tr.GetObject(otId, OpenMode.ForWrite) is Dimension otDim && !otDim.IsErased)
                    {
                        otDim.DimensionText = uEdit.NewTextOverride;
                        otDim.RecordGraphicsModified(true);
                        modifiedIds.Add(otId);
                    }
                }

                // 4.95. Bóng sửa đổi cũ là lịch sử bản vẽ: số bên trong không được bị kéo/đẩy lệch khỏi vòng (vd "05" bị kéo
                // lên 24mm ra ngoài elip khi kéo giãn). Vòng không đổi chỗ thì đặt số về đúng chỗ cũ, không tô đỏ.
                RestoreRevisionBubbles(tr, bubbleSnapshot, modifiedIds);
                FollowDimTextTwins(tr, dimTextTwins, modifiedIds);

                // 4.96. Kích thước nào đổi số (kể cả đổi theo do hình kéo giãn, vd 717 -> 693) đều phải được tô đỏ như các chỗ
                // đã sửa khác, để người duyệt thấy đủ, không tưởng là chưa đồng bộ.
                foreach (var kv in initialDimMeasurements)
                {
                    if (modifiedIds.Contains(kv.Key) || kv.Key.IsErased) continue;
                    if (tr.GetObject(kv.Key, OpenMode.ForRead) is Dimension dNow && !dNow.IsErased &&
                        Math.Abs(dNow.Measurement - kv.Value) > 0.01)
                        modifiedIds.Add(kv.Key);
                }

                // 5. Tự động vẽ Đám mây hiệu chỉnh (RevCloud), Vòng tròn đánh dấu lần sửa (Bubble) & ghi Bảng lịch sử sửa đổi
                foreach (var rc in request.RevisionClouds)
                {
                    DrawRevisionMarker(msp, tr, rc.Center[0], rc.Center[1], rc.Radius, rc.RevNumber);
                }
                if (request.AutoMarkRevision)
                {
                    // Đánh dấu revision (bong bóng, bảng sửa đổi) chỉ là phần trình bày: chạy trong giao dịch lồng để nếu lỗi
                    // thì chỉ hoàn tác phần đánh dấu, KHÔNG hủy các thay đổi hình học/kích thước đã làm đúng.
                    using (var markTr = db.TransactionManager.StartTransaction())
                    {
                        try
                        {
                            var markIds = new HashSet<ObjectId>(modifiedIds);
                            RevisionMarkingHelper.Apply(db, msp, markTr, markIds, request, result);
                            markTr.Commit();
                            modifiedIds.UnionWith(markIds);
                        }
                        catch (System.Exception markEx)
                        {
                            markTr.Abort();
                            result.Message = (result.Message ?? string.Empty) + $" [Bỏ qua đánh dấu revision: {markEx.Message}]";
                        }
                    }
                }

                // 6. Highlight màu đỏ (Color Index 1) các đối tượng vừa sửa để kỹ sư duyệt trực quan
                if (request.HighlightModified)
                {
                    foreach (var id in modifiedIds)
                    {
                        if (tableCellOnlyIds.Contains(id)) continue;
                        if (tr.GetObject(id, OpenMode.ForWrite) is Entity ent)
                        {
                            ent.Color = Color.FromColorIndex(ColorMethod.ByAci, 1);
                            // Kiểu kích thước hay ghi cứng màu chữ (DIMCLRT = trắng): tô đỏ cả chữ số, nếu không số mới vẫn trắng
                            if (ent is Dimension hDim)
                            {
                                try { hDim.Dimclrt = Color.FromColorIndex(ColorMethod.ByAci, 1); hDim.RecordGraphicsModified(true); } catch { }
                            }
                        }
                    }
                }

                // 7. Gỡ kích thước tạm (bản vẽ gốc không ghi số ở đó)
                if (request.MeasuredDimensionHandles.Count > 0)
                    MeasuredDimensionHelper.Remove(db, tr, request.MeasuredDimensionHandles, modifiedIds, result.ChangeSummary);

                tr.Commit();
                result.Success = true;
                result.ModifiedCount = modifiedIds.Count;
                result.Message = $"Đã cập nhật thành công {modifiedIds.Count} đối tượng CAD trong 1 Transaction an toàn.";
                return result;
            }
            catch (Exception ex)
            {
                tr.Abort(); // Rollback 100% nếu có lỗi, bảo toàn tuyệt đối bản vẽ gốc
                result.Success = false;
                result.Message = $"Lỗi cập nhật Database (Đã Abort an toàn): {ex.Message} @ {ex.TargetSite?.Name} | {ex.StackTrace}";
                return result;
            }
        }

        private sealed class BubbleSnap
        {
            public ObjectId ShapeId;
            public Point3d ShapeCenter;
            public ObjectId LabelId;
            public Point3d LabelPos;
        }

        private static string PlainLabel(Entity e)
        {
            string raw = e is DBText t ? t.TextString : (e is MText m ? m.Contents : string.Empty);
            return System.Text.RegularExpressions.Regex.Replace(raw ?? string.Empty, @"\\[A-Za-z][^;\\{}]*;|[{}]", "").Trim();
        }

        private static Point3d LabelAnchor(Entity e) => e is DBText t ? t.Position : (e is MText m ? m.Location : Point3d.Origin);

        /// <summary>Elip/tròn nhỏ có đúng một chữ số/ký hiệu 1-3 ký tự nằm bên trong = bóng đánh số lần sửa.</summary>
        private static List<BubbleSnap> SnapshotRevisionBubbles(Transaction tr, BlockTableRecord msp)
        {
            var shapes = new List<(ObjectId Id, Point3d C, double Rx, double Ry)>();
            var labels = new List<(ObjectId Id, Point3d Mid, Point3d Anchor)>();
            foreach (ObjectId id in msp)
            {
                try
                {
                    if (tr.GetObject(id, OpenMode.ForRead) is not Entity e || e.IsErased) continue;
                    if (e is Ellipse el && el.MajorRadius >= 3.0 && el.MajorRadius <= 60.0 && Math.Abs(el.EndParam - el.StartParam) > 6.0)
                        shapes.Add((id, el.Center, Math.Abs(el.MajorAxis.X) + Math.Abs(el.MinorAxis.X), Math.Abs(el.MajorAxis.Y) + Math.Abs(el.MinorAxis.Y)));
                    else if (e is Circle c && c.Radius >= 3.0 && c.Radius <= 40.0)
                        shapes.Add((id, c.Center, c.Radius, c.Radius));
                    else if (e is DBText || e is MText)
                    {
                        string p = PlainLabel(e);
                        if (p.Length < 1 || p.Length > 3) continue;
                        Point3d mid;
                        if (e is MText mt)
                        {
                            double aw = mt.ActualWidth, ah = mt.ActualHeight;
                            Point3d o = mt.Location;
                            double dx = mt.Attachment switch
                            {
                                AttachmentPoint.TopLeft or AttachmentPoint.MiddleLeft or AttachmentPoint.BottomLeft => aw * 0.5,
                                AttachmentPoint.TopRight or AttachmentPoint.MiddleRight or AttachmentPoint.BottomRight => -aw * 0.5,
                                _ => 0.0
                            };
                            double dy = mt.Attachment switch
                            {
                                AttachmentPoint.TopLeft or AttachmentPoint.TopCenter or AttachmentPoint.TopRight => -ah * 0.5,
                                AttachmentPoint.BottomLeft or AttachmentPoint.BottomCenter or AttachmentPoint.BottomRight => ah * 0.5,
                                _ => 0.0
                            };
                            mid = new Point3d(o.X + dx, o.Y + dy, 0);
                        }
                        else
                        {
                            var ex = e.GeometricExtents;
                            mid = new Point3d((ex.MinPoint.X + ex.MaxPoint.X) * 0.5, (ex.MinPoint.Y + ex.MaxPoint.Y) * 0.5, 0);
                        }
                        labels.Add((id, mid, LabelAnchor(e)));
                    }
                }
                catch { }
            }
            var snaps = new List<BubbleSnap>();
            foreach (var lb in labels)
            {
                foreach (var sh in shapes)
                {
                    if (Math.Abs(lb.Mid.X - sh.C.X) <= sh.Rx * 0.8 && Math.Abs(lb.Mid.Y - sh.C.Y) <= sh.Ry * 0.8)
                    {
                        snaps.Add(new BubbleSnap { ShapeId = sh.Id, ShapeCenter = sh.C, LabelId = lb.Id, LabelPos = lb.Anchor });
                        break;
                    }
                }
            }
            return snaps;
        }

        /// <summary>Điểm đặt chữ DBText: điểm căn lề nếu chữ căn giữa/phải, ngược lại điểm gốc.</summary>
        private static Point3d TwinTextAnchor(DBText dt) =>
            (dt.HorizontalMode != TextHorizontalMode.TextLeft || dt.VerticalMode != TextVerticalMode.TextBase) ? dt.AlignmentPoint : dt.Position;

        private static List<(ObjectId DimId, Point3d DimTextPos, ObjectId TextId, Point3d TextPos)> SnapshotDimTextTwins(Transaction tr, BlockTableRecord msp)
        {
            var dims = new List<(ObjectId Id, Point3d P, double H)>();
            var texts = new List<(ObjectId Id, Point3d P, double H)>();
            foreach (ObjectId id in msp)
            {
                try
                {
                    var e = tr.GetObject(id, OpenMode.ForRead) as Entity;
                    if (e == null || e.IsErased) continue;
                    if (e is Dimension d) dims.Add((id, d.TextPosition, Math.Max(0.5, d.Dimtxt * (d.Dimscale > 0 ? d.Dimscale : 1.0))));
                    else if (e is MText mt && !string.IsNullOrWhiteSpace(mt.Contents)) texts.Add((id, mt.Location, mt.TextHeight));
                    else if (e is DBText dt && !string.IsNullOrWhiteSpace(dt.TextString)) texts.Add((id, TwinTextAnchor(dt), dt.Height));
                }
                catch { }
            }
            var pairs = new List<(ObjectId, Point3d, ObjectId, Point3d)>();
            foreach (var t in texts)
            {
                foreach (var d in dims)
                {
                    double tol = Math.Max(0.5, Math.Min(3.0, Math.Max(t.H, d.H) * 0.08));
                    if (t.P.DistanceTo(d.P) <= tol)
                    {
                        pairs.Add((d.Id, d.P, t.Id, t.P));
                        break;
                    }
                }
            }
            return pairs;
        }

        private static void FollowDimTextTwins(Transaction tr, List<(ObjectId DimId, Point3d DimTextPos, ObjectId TextId, Point3d TextPos)> twins, HashSet<ObjectId> modifiedIds)
        {
            foreach (var (dimId, dimPos0, txtId, txtPos0) in twins)
            {
                try
                {
                    if (dimId.IsErased || txtId.IsErased) continue;
                    if (tr.GetObject(dimId, OpenMode.ForRead) is not Dimension d) continue;
                    if (tr.GetObject(txtId, OpenMode.ForRead) is not Entity te) continue;
                    Vector3d dimMove = d.TextPosition - dimPos0;
                    Point3d tNow = te is MText m ? m.Location : TwinTextAnchor((DBText)te);
                    Vector3d txtMove = tNow - txtPos0;
                    if ((dimMove - txtMove).Length < 0.05) continue;
                    te.UpgradeOpen();
                    te.TransformBy(Matrix3d.Displacement(dimMove - txtMove));
                    te.RecordGraphicsModified(true);
                    if (modifiedIds.Contains(dimId)) modifiedIds.Add(txtId);
                }
                catch { }
            }
        }

        private static void RestoreRevisionBubbles(Transaction tr, List<BubbleSnap> snaps, HashSet<ObjectId> modifiedIds)
        {
            foreach (var s in snaps)
            {
                try
                {
                    if (s.ShapeId.IsErased || s.LabelId.IsErased) continue;
                    var shape = tr.GetObject(s.ShapeId, OpenMode.ForRead) as Entity;
                    var label = tr.GetObject(s.LabelId, OpenMode.ForRead) as Entity;
                    if (shape == null || label == null) continue;
                    Point3d cNow = shape is Ellipse el ? el.Center : (shape is Circle c ? c.Center : s.ShapeCenter);
                    Vector3d shapeMove = cNow - s.ShapeCenter;
                    Vector3d labelMove = LabelAnchor(label) - s.LabelPos;
                    if ((labelMove - shapeMove).Length < 0.05) continue; // cả bóng đi cùng nhau: đúng
                    label.UpgradeOpen();
                    label.TransformBy(Matrix3d.Displacement(shapeMove - labelMove));
                    label.RecordGraphicsModified(true);
                    if (shapeMove.Length < 0.05)
                    {
                        modifiedIds.Remove(s.LabelId);
                        modifiedIds.Remove(s.ShapeId);
                    }
                }
                catch { }
            }
        }

        private void DrawRevisionMarker(BlockTableRecord msp, Transaction tr, double cx, double cy, double r, string revNum)
        {
            var redColor = Color.FromColorIndex(ColorMethod.ByAci, 1);

            // 1. Vẽ đám mây hình ellipse/cloud bao quanh vùng sửa
            var cloudPline = new Polyline();
            int segs = 16;
            for (int i = 0; i < segs; i++)
            {
                double angle = (2 * Math.PI / segs) * i;
                double px = cx + (r * 1.3) * Math.Cos(angle);
                double py = cy + (r * 0.9) * Math.Sin(angle);
                cloudPline.AddVertexAt(i, new Point2d(px, py), 0.5, 0, 0); // Bulge 0.5 tạo cung mây
            }
            cloudPline.Closed = true;
            cloudPline.Color = redColor;
            msp.AppendEntity(cloudPline);
            tr.AddNewlyCreatedDBObject(cloudPline, true);

            // 2. Vẽ vòng tròn đánh dấu số lần sửa (Rev Bubble) ở góc trên bên trái mây
            double bubbleX = cx - r * 1.2;
            double bubbleY = cy + r * 0.8;
            double bubbleR = 12.0;

            var circle = new Circle(new Point3d(bubbleX, bubbleY, 0), Vector3d.ZAxis, bubbleR)
            {
                Color = redColor
            };
            msp.AppendEntity(circle);
            tr.AddNewlyCreatedDBObject(circle, true);

            // 3. Số thứ tự sửa đổi (ví dụ: "02")
            var text = new DBText
            {
                Position = new Point3d(bubbleX - 6.0, bubbleY - 4.5, 0),
                Height = 9.0,
                TextString = revNum,
                Color = redColor
            };
            msp.AppendEntity(text);
            tr.AddNewlyCreatedDBObject(text, true);
        }

        /// <summary>Tịnh tiến nguyên nét thẳng 'ln' khi một đầu của nó (đang ở 'from') phải tới 'to'; các nét dính ở đầu kia
        /// của nó (attached) dời đầu mút/đỉnh trùng theo. Trả false nếu nét không có đầu nào ở 'from'.</summary>
        private bool MoveRigidNeighbor(Database db, Transaction tr, ObjectId lineId, List<string> attached, Point3d from, Point3d to,
                                       HashSet<ObjectId> modifiedIds)
        {
            const double tol = 0.06;
            if (tr.GetObject(lineId, OpenMode.ForWrite) is not Line ln || ln.IsErased) return false;
            bool atStart = ln.StartPoint.DistanceTo(from) <= tol;
            if (!atStart && ln.EndPoint.DistanceTo(from) > tol) return false;
            Vector3d dv = to - (atStart ? ln.StartPoint : ln.EndPoint);
            if (dv.Length < 1e-7) return true;
            Point3d farOld = atStart ? ln.EndPoint : ln.StartPoint;
            ln.StartPoint += dv;
            ln.EndPoint += dv;
            ln.RecordGraphicsModified(true);
            modifiedIds.Add(lineId);
            foreach (string ah in attached ?? new List<string>())
            {
                if (!TryGetObjectId(db, ah, out ObjectId aId)) continue;
                if (tr.GetObject(aId, OpenMode.ForWrite) is not Entity ae || ae.IsErased) continue;
                bool ch = false;
                if (ae is Line al)
                {
                    if (al.StartPoint.DistanceTo(farOld) <= tol) { al.StartPoint += dv; ch = true; }
                    if (al.EndPoint.DistanceTo(farOld) <= tol) { al.EndPoint += dv; ch = true; }
                }
                else if (ae is Polyline ap)
                {
                    for (int i = 0; i < ap.NumberOfVertices; i++)
                    {
                        Point3d q = ap.GetPoint3dAt(i);
                        if (q.DistanceTo(farOld) <= tol) { ap.SetPointAt(i, new Point2d(q.X + dv.X, q.Y + dv.Y)); ch = true; }
                    }
                }
                else if (ae is Arc aa)
                {
                    // cung dính đầu: dời cả cung (giữ bán kính) chỉ khi đúng là đầu mút của cung
                    if (aa.StartPoint.DistanceTo(farOld) <= tol || aa.EndPoint.DistanceTo(farOld) <= tol)
                    { aa.TransformBy(Matrix3d.Displacement(dv)); ch = true; }
                }
                if (ch) { ae.RecordGraphicsModified(true); modifiedIds.Add(aId); }
            }
            return true;
        }

        /// <summary>Đầu mút cũ của các nét thẳng sắp được dời theo độ dày (để nối lại góc sau khi dời).</summary>
        private Dictionary<string, (Point3d S, Point3d E)> SnapshotSkinLines(Database db, Transaction tr, List<SkinOffsetOperation> ops)
        {
            var snap = new Dictionary<string, (Point3d, Point3d)>(StringComparer.OrdinalIgnoreCase);
            foreach (var op in ops)
            {
                if (snap.ContainsKey(op.Handle) || !TryGetObjectId(db, op.Handle, out ObjectId id)) continue;
                if (tr.GetObject(id, OpenMode.ForRead) is Line ln && !ln.IsErased) snap[op.Handle] = (ln.StartPoint, ln.EndPoint);
            }
            return snap;
        }

        /// <summary>
        /// Mỗi nét đôi được dời riêng theo nét tham chiếu của nó, nên đầu mút lấy theo nét tham chiếu: ở góc (nhất là hình
        /// chiếu trục đo, cạnh xiên) hai nét trong kề nhau không còn gặp nhau / chồng quá góc. Nối lại: hai nét đã dời từng
        /// chung một đầu mút -> đặt cả hai về giao điểm hai đường mới; đầu nét đã dời từng nằm trên một nét thẳng KHÔNG dời
        /// -> kéo dài/cắt tới nét đó. Nét nắp/vạch nối dính vào góc cũ đi theo góc mới.
        /// </summary>
        private void RejoinSkinCorners(Database db, Transaction tr, List<SkinOffsetOperation> ops,
                                       Dictionary<string, (Point3d S, Point3d E)> snap, HashSet<ObjectId> modifiedIds)
        {
            if (snap.Count == 0) return;
            const double tol = 0.06;
            var lines = new Dictionary<string, Line>(StringComparer.OrdinalIgnoreCase);
            var maxShift = new Dictionary<string, double>(StringComparer.OrdinalIgnoreCase);
            foreach (var op in ops)
            {
                if (!snap.ContainsKey(op.Handle) || !TryGetObjectId(db, op.Handle, out ObjectId id)) continue;
                if (tr.GetObject(id, OpenMode.ForWrite) is Line ln && !ln.IsErased)
                {
                    lines[op.Handle] = ln;
                    maxShift[op.Handle] = Math.Max(op.Distance * 4.0 + 2.0, 3.0);
                }
            }
            if (lines.Count == 0) return;
            var nbIds = new List<ObjectId>();
            var refSet = new HashSet<string>(ops.Select(o => o.RefHandle), StringComparer.OrdinalIgnoreCase);
            foreach (var op in ops)
                foreach (string nh in op.NeighborHandles ?? new List<string>())
                    if (TryGetObjectId(db, nh, out ObjectId nId) && !nbIds.Contains(nId)) nbIds.Add(nId);
            var rigidIds = new List<(ObjectId Id, List<string> Att)>();
            foreach (var op in ops)
                foreach (var rn in op.RigidNeighbors ?? new List<RigidNeighbor>())
                    if (TryGetObjectId(db, rn.Handle, out ObjectId rId) && !rigidIds.Any(x => x.Id == rId))
                    {
                        rigidIds.Add((rId, rn.Attached ?? new List<string>()));
                        nbIds.Remove(rId);
                    }

            Point3d? Intersect(Line a, Line b)
            {
                Vector3d da = a.EndPoint - a.StartPoint, db2 = b.EndPoint - b.StartPoint;
                double den = da.X * db2.Y - da.Y * db2.X;
                if (da.Length < 1e-9 || db2.Length < 1e-9) return null;
                if (Math.Abs(den) / (da.Length * db2.Length) < Math.Sin(3.0 * Math.PI / 180.0)) return null;
                Vector3d w = b.StartPoint - a.StartPoint;
                double s = (w.X * db2.Y - w.Y * db2.X) / den;
                return a.StartPoint + da * s;
            }

            void FollowNeighbors(Point3d from, Point3d to)
            {
                if (from.DistanceTo(to) < 1e-6) return;
                foreach (var nId in nbIds)
                {
                    if (tr.GetObject(nId, OpenMode.ForWrite) is not Entity ne || ne.IsErased) continue;
                    bool ch = false;
                    if (ne is Line nl)
                    {
                        if (nl.StartPoint.DistanceTo(from) <= tol) { nl.StartPoint = to; ch = true; }
                        if (nl.EndPoint.DistanceTo(from) <= tol) { nl.EndPoint = to; ch = true; }
                    }
                    else if (ne is Polyline npl)
                    {
                        for (int i = 0; i < npl.NumberOfVertices; i++)
                            if (npl.GetPoint3dAt(i).DistanceTo(from) <= tol) { npl.SetPointAt(i, new Point2d(to.X, to.Y)); ch = true; }
                    }
                    if (ch) { ne.RecordGraphicsModified(true); modifiedIds.Add(nId); }
                }
                foreach (var (rId, att) in rigidIds)
                    MoveRigidNeighbor(db, tr, rId, att, from, to, modifiedIds);
            }

            void SetEnd(Line ln, bool start, Point3d p)
            {
                Point3d cur = start ? ln.StartPoint : ln.EndPoint;
                if (cur.DistanceTo(p) < 1e-6) return;
                if (start) ln.StartPoint = p; else ln.EndPoint = p;
                FollowNeighbors(cur, p);
                modifiedIds.Add(ln.ObjectId);
            }

            // 1) Góc giữa hai nét đã dời
            var keys = lines.Keys.ToList();
            var joined = new HashSet<(string, bool)>();
            for (int i = 0; i < keys.Count; i++)
            {
                var (aS, aE) = snap[keys[i]];
                for (int j = i + 1; j < keys.Count; j++)
                {
                    var (bS, bE) = snap[keys[j]];
                    foreach (bool ea in new[] { true, false })
                        foreach (bool eb in new[] { true, false })
                        {
                            Point3d pa = ea ? aS : aE, pb = eb ? bS : bE;
                            if (pa.DistanceTo(pb) > tol) continue;
                            Line la = lines[keys[i]], lb = lines[keys[j]];
                            var x = Intersect(la, lb);
                            if (x == null) continue;
                            // góc mới phải gần góc CŨ (đầu mút lấy theo nét tham chiếu có thể lệch xa ở góc nhọn trục đo)
                            if (x.Value.DistanceTo(pa) > maxShift[keys[i]] || x.Value.DistanceTo(pb) > maxShift[keys[j]]) continue;
                            SetEnd(la, ea, x.Value);
                            SetEnd(lb, eb, x.Value);
                            joined.Add((keys[i], ea));
                            joined.Add((keys[j], eb));
                        }
                }
            }

            // 2) Đầu nét đã dời từng tựa lên một nét thẳng không dời (cạnh bao, nét khác của khung) -> kéo/cắt tới nét đó
            var ownerIds = new HashSet<ObjectId>();
            foreach (var ln in lines.Values) ownerIds.Add(ln.OwnerId);
            var nbSet = new HashSet<ObjectId>(nbIds);
            foreach (var (rId, _) in rigidIds) nbSet.Add(rId);
            foreach (var owner in ownerIds)
            {
                var btr = (BlockTableRecord)tr.GetObject(owner, OpenMode.ForRead);
                var mine = lines.Where(kv => kv.Value.OwnerId == owner).ToList();
                var ends = new List<(string H, bool Start, Point3d Old)>();
                foreach (var kv in mine)
                {
                    if (!joined.Contains((kv.Key, true))) ends.Add((kv.Key, true, snap[kv.Key].S));
                    if (!joined.Contains((kv.Key, false))) ends.Add((kv.Key, false, snap[kv.Key].E));
                }
                if (ends.Count == 0) continue;
                var done = new HashSet<(string, bool)>();
                foreach (ObjectId oid in btr)
                {
                    if (done.Count == ends.Count) break;
                    if (nbSet.Contains(oid)) continue;
                    if (tr.GetObject(oid, OpenMode.ForRead) is not Line other || other.IsErased) continue;
                    string oh = other.Handle.ToString();
                    if (lines.ContainsKey(oh) || refSet.Contains(oh)) continue;
                    foreach (var (h, st, old) in ends)
                    {
                        if (done.Contains((h, st))) continue;
                        Point3d cp;
                        try { cp = other.GetClosestPointTo(old, false); } catch { continue; }
                        if (cp.DistanceTo(old) > tol) continue;
                        // chỉ khi đầu cũ nằm GIỮA nét kia hoặc ở đầu nét kia (nét kia không dời nên là chỗ tựa)
                        var ln = lines[h];
                        var x = Intersect(ln, other);
                        if (x == null) continue;
                        if (x.Value.DistanceTo(old) > maxShift[h]) continue;
                        // giao điểm phải còn nằm trên đoạn nét kia (có dung sai)
                        if (other.GetClosestPointTo(x.Value, false).DistanceTo(x.Value) > tol) continue;
                        SetEnd(ln, st, x.Value);
                        done.Add((h, st));
                    }
                }
            }
        }

        private void ApplySkinOffsetOp(
            Database db,
            Transaction tr,
            SkinOffsetOperation op,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry> summary)
        {
            if (op.Distance <= 1e-6) return;
            if (!TryGetObjectId(db, op.Handle, out ObjectId mvId) || !TryGetObjectId(db, op.RefHandle, out ObjectId refId)) return;
            if (tr.GetObject(mvId, OpenMode.ForWrite) is not Curve mv || mv.IsErased) return;
            if (tr.GetObject(refId, OpenMode.ForRead) is not Curve rf || rf.IsErased) return;

            Point3d MidOf(Curve c)
            {
                try { return c.GetPointAtDist(c.GetDistanceAtParameter(c.EndParam) * 0.5); }
                catch { return c.GetPointAtParameter((c.StartParam + c.EndParam) * 0.5); }
            }
            Point3d mvMid = MidOf(mv);

            Curve? best = null;
            double bestD = double.MaxValue;
            if (string.Equals(op.Mode, "self", StringComparison.OrdinalIgnoreCase))
            {
                // Đoạn rời của nét đôi: offset chính nó để cách nét ref đúng độ dày mới
                double cur = rf.GetClosestPointTo(mvMid, false).DistanceTo(mvMid);
                double delta = op.Distance - cur;
                if (Math.Abs(delta) < 1e-4) return;
                foreach (double sgn in new[] { 1.0, -1.0 })
                {
                    DBObjectCollection? offs = null;
                    try { offs = mv.GetOffsetCurves(sgn * Math.Abs(delta)); } catch { offs = null; }
                    if (offs == null) continue;
                    foreach (DBObject o in offs)
                    {
                        if (o is not Curve oc) { o.Dispose(); continue; }
                        double err;
                        try
                        {
                            Point3d m2 = MidOf(oc);
                            err = Math.Abs(rf.GetClosestPointTo(m2, false).DistanceTo(m2) - op.Distance);
                        }
                        catch { err = double.MaxValue; }
                        if (err < bestD) { best?.Dispose(); best = oc; bestD = err; }
                        else oc.Dispose();
                    }
                }
                if (best == null || bestD > Math.Max(0.3, op.Distance * 0.25)) { best?.Dispose(); return; }
                bestD = 0.0;
            }
            // Đường cách nét giữ nguyên đúng độ dày mới, về phía nét đang dời
            else foreach (double sgn in new[] { 1.0, -1.0 })
            {
                DBObjectCollection? offs = null;
                try { offs = rf.GetOffsetCurves(sgn * op.Distance); } catch { offs = null; }
                if (offs == null) continue;
                foreach (DBObject o in offs)
                {
                    if (o is not Curve oc) { o.Dispose(); continue; }
                    double d;
                    try { d = oc.GetClosestPointTo(mvMid, false).DistanceTo(mvMid); } catch { d = double.MaxValue; }
                    if (d < bestD) { best?.Dispose(); best = oc; bestD = d; }
                    else oc.Dispose();
                }
            }
            if (best == null || bestD > op.Distance * 2.5 + 1.0)
            {
                // AutoCAD không offset được (spline tự cắt, bậc cao...): dựng nét cách đều bằng cách rải điểm theo pháp tuyến
                best?.Dispose();
                best = null;
                try
                {
                    Point3d cRef = rf.GetClosestPointTo(mvMid, false);
                    double pRef = rf.GetParameterAtPoint(cRef);
                    Vector3d t0 = rf.GetFirstDerivative(pRef);
                    if (t0.Length < 1e-9) return;
                    Vector3d n0 = new Vector3d(-t0.Y, t0.X, 0).GetNormal();
                    double side = (mvMid - cRef).DotProduct(n0) >= 0 ? 1.0 : -1.0;
                    var fit = new Point3dCollection();
                    const int N = 64;
                    for (int i = 0; i <= N; i++)
                    {
                        double prm = rf.StartParam + (rf.EndParam - rf.StartParam) * i / N;
                        Vector3d tg = rf.GetFirstDerivative(prm);
                        if (tg.Length < 1e-9) continue;
                        Vector3d nn = new Vector3d(-tg.Y, tg.X, 0).GetNormal();
                        fit.Add(rf.GetPointAtParameter(prm) + nn * side * op.Distance);
                    }
                    if (fit.Count < 3) return;
                    best = new Spline(fit, 4, 0.0);
                }
                catch { return; }
            }

            using var oldClone = (Curve)mv.Clone();
            bool closed = mv.Closed || mv is Circle;
            Point3d oS = closed ? Point3d.Origin : mv.StartPoint, oE = closed ? Point3d.Origin : mv.EndPoint;
            Point3d nS = Point3d.Origin, nE = Point3d.Origin;
            if (!closed)
            {
                Point3d bS = best.StartPoint, bE = best.EndPoint;
                bool swap = oS.DistanceTo(bE) + oE.DistanceTo(bS) < oS.DistanceTo(bS) + oE.DistanceTo(bE);
                nS = swap ? bE : bS;
                nE = swap ? bS : bE;
            }

            ObjectId resultId = mvId;
            if (mv is Line ln && best is Line bl)
            {
                ln.StartPoint = nS; ln.EndPoint = nE;
                best.Dispose();
            }
            else if (mv is Arc ar && best is Arc ba)
            {
                ar.Center = ba.Center; ar.Radius = ba.Radius; ar.StartAngle = ba.StartAngle; ar.EndAngle = ba.EndAngle;
                best.Dispose();
            }
            else if (mv is Circle ci && best is Circle bc)
            {
                ci.Center = bc.Center; ci.Radius = bc.Radius;
                best.Dispose();
            }
            else if (mv is Ellipse el && rf is Ellipse re && el.Center.DistanceTo(re.Center) < Math.Max(0.5, op.Distance))
            {
                // Elip đồng tâm: offset thật của elip là spline -> giữ elip, đổi hai bán trục đúng +-độ dày
                best.Dispose();
                double rMaj = re.MajorAxis.Length, rMin = re.MinorAxis.Length;
                double sgn = el.MajorAxis.Length < rMaj ? -1.0 : 1.0;
                double nMaj = rMaj + sgn * op.Distance, nMin = rMin + sgn * op.Distance;
                if (nMaj <= 1e-6 || nMin <= 1e-6) return;
                double sp = el.StartParam, ep = el.EndParam;
                el.Set(re.Center, re.Normal, re.MajorAxis.GetNormal() * nMaj, Math.Min(1.0, nMin / nMaj), sp, ep);
                if (!closed) { nS = el.StartPoint; nE = el.EndPoint; }
            }
            else
            {
                // Khác loại (spline, đa tuyến...): thay bằng nét offset, giữ lớp/màu/kiểu nét
                best.SetPropertiesFrom(mv);
                var owner = (BlockTableRecord)tr.GetObject(mv.OwnerId, OpenMode.ForWrite);
                resultId = owner.AppendEntity(best);
                tr.AddNewlyCreatedDBObject(best, true);
                mv.Erase();
            }
            modifiedIds.Add(resultId);
            var newCurve = (Curve)tr.GetObject(resultId, OpenMode.ForRead);

            // Nét nắp hai đầu đi theo đầu mút mới; vạch nối giữa hai nét đôi chạm nét mới
            {
                foreach (string nh in op.NeighborHandles ?? new List<string>())
                {
                    if (!TryGetObjectId(db, nh, out ObjectId nId)) continue;
                    if (tr.GetObject(nId, OpenMode.ForWrite) is not Entity ne || ne.IsErased) continue;
                    bool ch = false;
                    Point3d Map(Point3d p, out bool hit)
                    {
                        hit = true;
                        if (!closed && p.DistanceTo(oS) <= 0.06) return nS;
                        if (!closed && p.DistanceTo(oE) <= 0.06) return nE;
                        // Vạch nối hai nét đôi chạm GIỮA nét cũ -> chạm nét mới (điểm gần nhất)
                        try
                        {
                            if (oldClone.GetClosestPointTo(p, false).DistanceTo(p) <= 0.06)
                                return newCurve.GetClosestPointTo(p, false);
                        }
                        catch { }
                        hit = false;
                        return p;
                    }
                    switch (ne)
                    {
                        case Line nl:
                            { var p = Map(nl.StartPoint, out bool h1); if (h1) { nl.StartPoint = p; ch = true; } }
                            { var p = Map(nl.EndPoint, out bool h2); if (h2) { nl.EndPoint = p; ch = true; } }
                            break;
                        case Polyline npl:
                            for (int i = 0; i < npl.NumberOfVertices; i++)
                            {
                                var p = Map(npl.GetPoint3dAt(i), out bool h3);
                                if (h3) { npl.SetPointAt(i, new Point2d(p.X, p.Y)); ch = true; }
                            }
                            break;
                    }
                    if (ch) { ne.RecordGraphicsModified(true); modifiedIds.Add(nId); }
                }
                // Cạnh chi tiết khác tựa vào đầu nét đôi: tịnh tiến nguyên nét theo đầu mút mới
                foreach (var rn in op.RigidNeighbors ?? new List<RigidNeighbor>())
                {
                    if (closed || !TryGetObjectId(db, rn.Handle, out ObjectId rId)) continue;
                    if (!MoveRigidNeighbor(db, tr, rId, rn.Attached, oS, nS, modifiedIds))
                        MoveRigidNeighbor(db, tr, rId, rn.Attached, oE, nE, modifiedIds);
                }
            }

            // Chân kích thước nằm trên nét cũ -> điểm gần nhất trên nét mới
            foreach (string dh in op.DimHandles ?? new List<string>())
            {
                if (!TryGetObjectId(db, dh, out ObjectId dId)) continue;
                if (tr.GetObject(dId, OpenMode.ForWrite) is not Dimension dm || dm.IsErased) continue;
                bool OnOld(Point3d p)
                {
                    try { return oldClone.GetClosestPointTo(p, false).DistanceTo(p) <= 0.2; } catch { return false; }
                }
                // Kích thước đo độ dày (một chân trên nét giữ, một chân trên nét dời): chân dời đặt VUÔNG GÓC từ chân kia
                // xuống nét mới -> số đo đúng bằng độ dày mới (vẽ xiên sẽ ra 2.6 thay vì 3).
                Point3d? other = null;
                if (dm is AlignedDimension adO)
                    other = OnOld(adO.XLine1Point) && !OnOld(adO.XLine2Point) ? adO.XLine2Point
                          : OnOld(adO.XLine2Point) && !OnOld(adO.XLine1Point) ? adO.XLine1Point : (Point3d?)null;
                Point3d Snap(Point3d p, out bool hit)
                {
                    hit = false;
                    if (!OnOld(p)) return p;
                    hit = true;
                    try
                    {
                        if (other.HasValue)
                        {
                            Point3d perp = newCurve.GetClosestPointTo(other.Value, false);
                            if (perp.DistanceTo(p) <= op.Distance * 4.0 + 2.0) return perp;
                        }
                        return newCurve.GetClosestPointTo(p, false);
                    }
                    catch { hit = false; return p; }
                }
                bool dch = false;
                switch (dm)
                {
                    case AlignedDimension ad:
                        { var p = Snap(ad.XLine1Point, out bool h1); if (h1) { ad.XLine1Point = p; dch = true; } }
                        { var p = Snap(ad.XLine2Point, out bool h2); if (h2) { ad.XLine2Point = p; dch = true; } }
                        break;
                    case RotatedDimension rd:
                        { var p = Snap(rd.XLine1Point, out bool h1); if (h1) { rd.XLine1Point = p; dch = true; } }
                        { var p = Snap(rd.XLine2Point, out bool h2); if (h2) { rd.XLine2Point = p; dch = true; } }
                        break;
                    case RadialDimension rad:
                        { var p = Snap(rad.ChordPoint, out bool h1); if (h1) { rad.ChordPoint = p; dch = true; } }
                        break;
                    case DiametricDimension dia:
                        { var p = Snap(dia.ChordPoint, out bool h1); if (h1) { dia.ChordPoint = p; dch = true; } }
                        { var p = Snap(dia.FarChordPoint, out bool h2); if (h2) { dia.FarChordPoint = p; dch = true; } }
                        break;
                }
                if (dch)
                {
                    dm.RecordGraphicsModified(true);
                    dm.RecomputeDimensionBlock(true);
                    modifiedIds.Add(dId);
                }
            }

            summary.Add(new ChangeSummaryEntry
            {
                EntityHandle = op.Handle,
                EntityType = mv.GetType().Name,
                ChangeType = "Sheet Thickness",
                BeforeValue = $"ref {op.RefHandle}",
                AfterValue = $"cách {op.Distance:F2}"
            });
        }

        private void ApplyPointMoveOp(
            Database db,
            Transaction tr,
            PointMoveOperation op,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry> summary)
        {
            if (op.From == null || op.From.Length < 2 || op.To == null || op.To.Length < 2) return;
            var f = new Point3d(op.From[0], op.From[1], 0);
            var t = new Point3d(op.To[0], op.To[1], 0);
            double tol = op.Tolerance > 0 ? op.Tolerance : 0.02;
            bool Hit(Point3d p) => Math.Abs(p.X - f.X) <= tol && Math.Abs(p.Y - f.Y) <= tol;
            Point3d M(Point3d p) => new Point3d(t.X, t.Y, p.Z);
            int moved = 0;
            var done = new HashSet<ObjectId>();
            foreach (string h in op.TargetHandles ?? new List<string>())
            {
                if (string.IsNullOrWhiteSpace(h) || !TryGetObjectId(db, h, out ObjectId objId) || !done.Add(objId)) continue;
                if (tr.GetObject(objId, OpenMode.ForWrite) is not Entity ent || ent.IsErased) continue;
                bool changed = false;
                switch (ent)
                {
                    case Line ln:
                        if (Hit(ln.StartPoint)) { ln.StartPoint = M(ln.StartPoint); changed = true; }
                        if (Hit(ln.EndPoint)) { ln.EndPoint = M(ln.EndPoint); changed = true; }
                        break;
                    case Polyline pl:
                        for (int i = 0; i < pl.NumberOfVertices; i++)
                        {
                            var p3 = pl.GetPoint3dAt(i);
                            if (Hit(p3)) { pl.SetPointAt(i, new Point2d(t.X, t.Y)); changed = true; }
                        }
                        break;
                    case Polyline2d pl2d:
                        foreach (ObjectId vId in pl2d)
                            if (tr.GetObject(vId, OpenMode.ForWrite) is Vertex2d v2 && Hit(v2.Position)) { v2.Position = M(v2.Position); changed = true; }
                        break;
                    case Polyline3d pl3d:
                        foreach (ObjectId vId in pl3d)
                            if (tr.GetObject(vId, OpenMode.ForWrite) is PolylineVertex3d v3 && Hit(v3.Position)) { v3.Position = M(v3.Position); changed = true; }
                        break;
                    case RotatedDimension rd:
                        if (Hit(rd.XLine1Point)) { rd.XLine1Point = M(rd.XLine1Point); changed = true; }
                        if (Hit(rd.XLine2Point)) { rd.XLine2Point = M(rd.XLine2Point); changed = true; }
                        break;
                    case AlignedDimension ad:
                        if (Hit(ad.XLine1Point)) { ad.XLine1Point = M(ad.XLine1Point); changed = true; }
                        if (Hit(ad.XLine2Point)) { ad.XLine2Point = M(ad.XLine2Point); changed = true; }
                        break;
                    case LineAngularDimension2 lad:
                        if (Hit(lad.XLine1Start)) { lad.XLine1Start = M(lad.XLine1Start); changed = true; }
                        if (Hit(lad.XLine1End)) { lad.XLine1End = M(lad.XLine1End); changed = true; }
                        if (Hit(lad.XLine2Start)) { lad.XLine2Start = M(lad.XLine2Start); changed = true; }
                        if (Hit(lad.XLine2End)) { lad.XLine2End = M(lad.XLine2End); changed = true; }
                        break;
                    case Point3AngularDimension p3a:
                        if (Hit(p3a.XLine1Point)) { p3a.XLine1Point = M(p3a.XLine1Point); changed = true; }
                        if (Hit(p3a.XLine2Point)) { p3a.XLine2Point = M(p3a.XLine2Point); changed = true; }
                        break;
                }
                if (changed)
                {
                    if (ent is Dimension dm) { dm.RecordGraphicsModified(true); dm.RecomputeDimensionBlock(true); }
                    else ent.RecordGraphicsModified(true);
                    modifiedIds.Add(objId);
                    moved++;
                }
            }
            summary.Add(new ChangeSummaryEntry
            {
                EntityHandle = "POINT",
                EntityType = "PointMove",
                ChangeType = "Move Node",
                BeforeValue = $"[{f.X:F3},{f.Y:F3}]",
                AfterValue = $"[{t.X:F3},{t.Y:F3}] ({moved} entities)"
            });
        }

        private void ApplyRotationOp(
            Database db,
            Transaction tr,
            RotationOperation op,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry> summary)
        {
            if (op.Center == null || op.Center.Length < 2 || op.HalfPlaneNormal == null || op.HalfPlaneNormal.Length < 2)
                return;
            double ang = op.AngleDeg * Math.PI / 180.0;
            if (Math.Abs(ang) < 1e-9) return;
            var c = new Point3d(op.Center[0], op.Center[1], 0);
            double nx = op.HalfPlaneNormal[0], ny = op.HalfPlaneNormal[1];
            var rot = Matrix3d.Rotation(ang, Vector3d.ZAxis, c);
            var rotHalf = Matrix3d.Rotation(ang * 0.5, Vector3d.ZAxis, c);
            bool Past(Point3d p) => ((p.X - c.X) * nx + (p.Y - c.Y) * ny) > 1e-4;
            Point3d R(Point3d p) => p.TransformBy(rot);

            var handles = new List<string>(op.TargetHandles ?? new List<string>());
            if (!string.IsNullOrWhiteSpace(op.DimHandle)) handles.Add(op.DimHandle!);
            var done = new HashSet<ObjectId>();
            int moved = 0;
            foreach (string h in handles)
            {
                if (string.IsNullOrWhiteSpace(h) || !TryGetObjectId(db, h, out ObjectId objId) || !done.Add(objId)) continue;
                if (tr.GetObject(objId, OpenMode.ForWrite) is not Entity ent || ent.IsErased) continue;
                bool changed = false;
                switch (ent)
                {
                    case Line ln:
                        if (Past(ln.StartPoint)) { ln.StartPoint = R(ln.StartPoint); changed = true; }
                        if (Past(ln.EndPoint)) { ln.EndPoint = R(ln.EndPoint); changed = true; }
                        break;
                    case Polyline pl:
                        for (int i = 0; i < pl.NumberOfVertices; i++)
                        {
                            var p3 = pl.GetPoint3dAt(i);
                            if (Past(p3)) { var q = R(p3); pl.SetPointAt(i, new Point2d(q.X, q.Y)); changed = true; }
                        }
                        break;
                    case Polyline2d pl2d:
                        foreach (ObjectId vId in pl2d)
                        {
                            if (tr.GetObject(vId, OpenMode.ForWrite) is Vertex2d v2 && Past(v2.Position)) { v2.Position = R(v2.Position); changed = true; }
                        }
                        break;
                    case Polyline3d pl3d:
                        foreach (ObjectId vId in pl3d)
                        {
                            if (tr.GetObject(vId, OpenMode.ForWrite) is PolylineVertex3d v3 && Past(v3.Position)) { v3.Position = R(v3.Position); changed = true; }
                        }
                        break;
                    case Arc a:
                    {
                        bool ps = Past(a.StartPoint), pe = Past(a.EndPoint);
                        if (ps && pe) { a.TransformBy(rot); changed = true; }
                        else if ((ps || pe) && a.Center.DistanceTo(c) <= Math.Max(3.0 * a.Radius, 1.0))
                        {
                            // cung uốn ở đỉnh góc: đầu cung phía cạnh xoay quay theo, tâm giữ nguyên
                            if (ps) a.StartAngle = a.StartAngle + ang; else a.EndAngle = a.EndAngle + ang;
                            changed = true;
                        }
                        else if (Past(a.Center)) { a.TransformBy(rot); changed = true; }
                        break;
                    }
                    case Circle ci:
                        if (Past(ci.Center)) { ci.TransformBy(rot); changed = true; }
                        break;
                    case Ellipse el:
                        if (Past(el.Center)) { el.TransformBy(rot); changed = true; }
                        break;
                    case Spline spl:
                        if (spl.HasFitData && spl.NumFitPoints > 0)
                        {
                            for (int i = 0; i < spl.NumFitPoints; i++)
                            {
                                var pt = spl.GetFitPointAt(i);
                                if (Past(pt)) { spl.SetFitPointAt(i, R(pt)); changed = true; }
                            }
                        }
                        else
                        {
                            for (int i = 0; i < spl.NumControlPoints; i++)
                            {
                                var pt = spl.GetControlPointAt(i);
                                if (Past(pt)) { spl.SetControlPointAt(i, R(pt)); changed = true; }
                            }
                        }
                        break;
                    case BlockReference br:
                        if (Past(br.Position)) { br.TransformBy(rot); changed = true; }
                        break;
                    case DBText tx:
                        if (Past(tx.Position)) { tx.TransformBy(Matrix3d.Displacement(R(tx.Position) - tx.Position)); changed = true; }
                        break;
                    case MText mt:
                        if (Past(mt.Location)) { mt.TransformBy(Matrix3d.Displacement(R(mt.Location) - mt.Location)); changed = true; }
                        break;
                    case LineAngularDimension2 lad:
                    {
                        if (Past(lad.XLine1Start)) { lad.XLine1Start = R(lad.XLine1Start); changed = true; }
                        if (Past(lad.XLine1End)) { lad.XLine1End = R(lad.XLine1End); changed = true; }
                        if (Past(lad.XLine2Start)) { lad.XLine2Start = R(lad.XLine2Start); changed = true; }
                        if (Past(lad.XLine2End)) { lad.XLine2End = R(lad.XLine2End); changed = true; }
                        if (changed) lad.ArcPoint = lad.ArcPoint.TransformBy(rotHalf);
                        break;
                    }
                    case Point3AngularDimension p3a:
                    {
                        if (Past(p3a.XLine1Point)) { p3a.XLine1Point = R(p3a.XLine1Point); changed = true; }
                        if (Past(p3a.XLine2Point)) { p3a.XLine2Point = R(p3a.XLine2Point); changed = true; }
                        if (changed) p3a.ArcPoint = p3a.ArcPoint.TransformBy(rotHalf);
                        break;
                    }
                    case RotatedDimension rd:
                    {
                        bool p1 = Past(rd.XLine1Point), p2 = Past(rd.XLine2Point);
                        if (p1 && p2) { rd.TransformBy(rot); changed = true; }
                        else
                        {
                            if (p1) { rd.XLine1Point = R(rd.XLine1Point); changed = true; }
                            if (p2) { rd.XLine2Point = R(rd.XLine2Point); changed = true; }
                        }
                        break;
                    }
                    case AlignedDimension ad:
                    {
                        bool p1 = Past(ad.XLine1Point), p2 = Past(ad.XLine2Point);
                        if (p1 && p2) { ad.TransformBy(rot); changed = true; }
                        else
                        {
                            if (p1) { ad.XLine1Point = R(ad.XLine1Point); changed = true; }
                            if (p2) { ad.XLine2Point = R(ad.XLine2Point); changed = true; }
                        }
                        break;
                    }
                    case Dimension dOther:
                        if (Past(dOther.TextPosition)) { dOther.TransformBy(rot); changed = true; }
                        break;
                }
                if (changed)
                {
                    if (ent is Dimension dm) { dm.RecordGraphicsModified(true); dm.RecomputeDimensionBlock(true); }
                    else ent.RecordGraphicsModified(true);
                    modifiedIds.Add(objId);
                    moved++;
                }
            }

            summary.Add(new ChangeSummaryEntry
            {
                EntityHandle = op.DimHandle ?? "ROTATE",
                EntityType = "AngularEdit",
                ChangeType = "Rotate Arm About Vertex",
                BeforeValue = $"Center [{c.X:F2},{c.Y:F2}]",
                AfterValue = $"{op.AngleDeg:F3}° ({moved} entities)"
            });
        }

        private void ApplyIsometricStretchOp(
            Database db,
            Transaction tr,
            IsometricStretchOperation op,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry> summary)
        {
            if (op.CutOrigin == null || op.CutOrigin.Length < 2 ||
                op.AxisVector == null || op.AxisVector.Length < 2 ||
                op.Displacement == null || op.Displacement.Length < 2)
                return;

            double ox = op.CutOrigin[0], oy = op.CutOrigin[1];
            double ux = op.AxisVector[0], uy = op.AxisVector[1];
            double uLen = Math.Sqrt(ux * ux + uy * uy);
            if (uLen < 1e-6) return;
            ux /= uLen;
            uy /= uLen;

            double dx = op.Displacement[0], dy = op.Displacement[1];
            if (Math.Abs(dx) < 1e-6 && Math.Abs(dy) < 1e-6) return;
            var disp = new Vector3d(dx, dy, 0);

            bool PastCut(Point3d p) => ((p.X - ox) * ux + (p.Y - oy) * uy) > 1e-4;

            foreach (string h in op.TargetHandles ?? new List<string>())
            {
                if (string.IsNullOrWhiteSpace(h)) continue;
                if (!TryGetObjectId(db, h, out ObjectId objId)) continue;
                if (tr.GetObject(objId, OpenMode.ForWrite) is not Entity ent || ent.IsErased) continue;

                bool changed = false;
                switch (ent)
                {
                    case Line ln:
                        bool sMove = PastCut(ln.StartPoint);
                        bool eMove = PastCut(ln.EndPoint);
                        if (sMove) ln.StartPoint += disp;
                        if (eMove) ln.EndPoint += disp;
                        changed = sMove || eMove;
                        break;
                    case Polyline pl:
                        for (int i = 0; i < pl.NumberOfVertices; i++)
                        {
                            Point3d pt = pl.GetPoint3dAt(i);
                            if (PastCut(pt))
                            {
                                pl.SetPointAt(i, new Point2d(pt.X + dx, pt.Y + dy));
                                changed = true;
                            }
                        }
                        break;
                    case Polyline2d pl2d:
                        foreach (ObjectId vId in pl2d)
                        {
                            if (vId.IsErased) continue;
                            if (tr.GetObject(vId, OpenMode.ForWrite) is Vertex2d v2 && PastCut(v2.Position))
                            {
                                v2.Position += disp;
                                changed = true;
                            }
                        }
                        break;
                    case Polyline3d pl3d:
                        foreach (ObjectId vId in pl3d)
                        {
                            if (vId.IsErased) continue;
                            if (tr.GetObject(vId, OpenMode.ForWrite) is PolylineVertex3d v3 && PastCut(v3.Position))
                            {
                                v3.Position += disp;
                                changed = true;
                            }
                        }
                        break;
                    case Spline spl:
                        if (spl.HasFitData && spl.NumFitPoints > 0)
                        {
                            for (int i = 0; i < spl.NumFitPoints; i++)
                            {
                                Point3d pt = spl.GetFitPointAt(i);
                                if (PastCut(pt))
                                {
                                    spl.SetFitPointAt(i, pt + disp);
                                    changed = true;
                                }
                            }
                        }
                        else
                        {
                            for (int i = 0; i < spl.NumControlPoints; i++)
                            {
                                Point3d pt = spl.GetControlPointAt(i);
                                if (PastCut(pt))
                                {
                                    spl.SetControlPointAt(i, pt + disp);
                                    changed = true;
                                }
                            }
                        }
                        break;
                    case Circle c:
                        if (PastCut(c.Center)) { c.Center += disp; changed = true; }
                        break;
                    case Arc a:
                        if (PastCut(a.Center)) { a.Center += disp; changed = true; }
                        break;
                    case Ellipse el:
                        if (PastCut(el.Center)) { el.Center += disp; changed = true; }
                        break;
                    case BlockReference br:
                        if (PastCut(br.Position)) { br.Position += disp; changed = true; }
                        break;
                }
                if (changed)
                {
                    ent.RecordGraphicsModified(true);
                    modifiedIds.Add(objId);
                }
            }

            if (!string.IsNullOrWhiteSpace(op.DimHandle) && TryGetObjectId(db, op.DimHandle, out ObjectId dimId))
            {
                if (tr.GetObject(dimId, OpenMode.ForWrite) is Dimension dim && !dim.IsErased)
                {
                    bool dMoved = false;
                    if (dim is AlignedDimension ad)
                    {
                        if (PastCut(ad.XLine1Point)) { ad.XLine1Point += disp; dMoved = true; }
                        if (PastCut(ad.XLine2Point)) { ad.XLine2Point += disp; dMoved = true; }
                        if (dMoved) ad.DimLinePoint += disp * 0.5;
                    }
                    else if (dim is RotatedDimension rd)
                    {
                        if (PastCut(rd.XLine1Point)) { rd.XLine1Point += disp; dMoved = true; }
                        if (PastCut(rd.XLine2Point)) { rd.XLine2Point += disp; dMoved = true; }
                        if (dMoved) rd.DimLinePoint += disp * 0.5;
                    }
                    if (dMoved)
                    {
                        dim.RecordGraphicsModified(true);
                        dim.RecomputeDimensionBlock(true);
                        modifiedIds.Add(dimId);
                    }
                }
            }

            summary.Add(new ChangeSummaryEntry
            {
                EntityHandle = op.DimHandle ?? (op.TargetHandles?.FirstOrDefault() ?? "ISO"),
                EntityType = "IsometricView",
                ChangeType = "Isometric Stretch",
                BeforeValue = $"Origin [{ox:F1},{oy:F1}]",
                AfterValue = $"Displacement [{dx:F2},{dy:F2}]"
            });
        }

        private void ApplyBlockDeformationOp(
            Database db,
            Transaction tr,
            BlockDeformationOperation op,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry> summary)
        {
            if (string.IsNullOrWhiteSpace(op.BlockName) ||
                op.CutOrigin == null || op.CutOrigin.Length < 2 ||
                op.AxisVector == null || op.AxisVector.Length < 2 ||
                op.Displacement == null || op.Displacement.Length < 2)
                return;

            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            if (!bt.Has(op.BlockName)) return;
            var btr = (BlockTableRecord)tr.GetObject(bt[op.BlockName], OpenMode.ForWrite);
            if (btr.IsFromExternalReference || btr.IsLayout) return;

            double ox = op.CutOrigin[0], oy = op.CutOrigin[1];
            double ux = op.AxisVector[0], uy = op.AxisVector[1];
            double uLen = Math.Sqrt(ux * ux + uy * uy);
            if (uLen < 1e-6) return;
            ux /= uLen;
            uy /= uLen;

            double dx = op.Displacement[0], dy = op.Displacement[1];
            if (Math.Abs(dx) < 1e-6 && Math.Abs(dy) < 1e-6) return;

            var fullDisp = new Vector3d(dx, dy, 0);
            var negDisp = fullDisp * -0.5;
            var posDisp = fullDisp * 0.5;
            double cutTol = Math.Max(0.05, op.CutZoneTolerance);

            double Proj(Point3d p) => (p.X - ox) * ux + (p.Y - oy) * uy;

            Vector3d StretchShiftForPoint(Point3d p)
            {
                double s = Proj(p);
                if (s < -cutTol) return negDisp;
                if (s > cutTol) return posDisp;
                return new Vector3d(0, 0, 0);
            }

            var negSet = new HashSet<string>(op.NegHandles ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
            var posSet = new HashSet<string>(op.PosHandles ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
            var stretchSet = new HashSet<string>(op.StretchHandles ?? new List<string>(), StringComparer.OrdinalIgnoreCase);

            int touched = 0;
            foreach (ObjectId subId in btr)
            {
                if (subId.IsErased) continue;
                if (tr.GetObject(subId, OpenMode.ForWrite) is not Entity ent || ent.IsErased) continue;
                string h = ent.Handle.ToString();
                bool isNeg = negSet.Contains(h);
                bool isPos = posSet.Contains(h);
                bool isStretch = stretchSet.Contains(h);
                if (!isNeg && !isPos && !isStretch) continue;

                bool chg = false;
                if (isNeg || isPos)
                {
                    var dvec = isNeg ? negDisp : posDisp;
                    ent.TransformBy(Matrix3d.Displacement(dvec));
                    chg = true;
                }
                else if (isStretch)
                {
                    switch (ent)
                    {
                        case Line ln:
                            var s1 = StretchShiftForPoint(ln.StartPoint);
                            var s2 = StretchShiftForPoint(ln.EndPoint);
                            if (s1.Length > 1e-6) { ln.StartPoint += s1; chg = true; }
                            if (s2.Length > 1e-6) { ln.EndPoint += s2; chg = true; }
                            break;
                        case Polyline pl:
                            for (int i = 0; i < pl.NumberOfVertices; i++)
                            {
                                Point3d pt = pl.GetPoint3dAt(i);
                                var sv = StretchShiftForPoint(pt);
                                if (sv.Length > 1e-6)
                                {
                                    pl.SetPointAt(i, new Point2d(pt.X + sv.X, pt.Y + sv.Y));
                                    chg = true;
                                }
                            }
                            break;
                        case Polyline2d pl2d:
                            foreach (ObjectId vId in pl2d)
                            {
                                if (vId.IsErased) continue;
                                if (tr.GetObject(vId, OpenMode.ForWrite) is Vertex2d vx)
                                {
                                    var sv = StretchShiftForPoint(vx.Position);
                                    if (sv.Length > 1e-6) { vx.Position += sv; chg = true; }
                                }
                            }
                            break;
                        case Spline spl:
                            if (spl.HasFitData && spl.NumFitPoints > 0)
                            {
                                for (int i = 0; i < spl.NumFitPoints; i++)
                                {
                                    Point3d pt = spl.GetFitPointAt(i);
                                    var sv = StretchShiftForPoint(pt);
                                    if (sv.Length > 1e-6) { spl.SetFitPointAt(i, pt + sv); chg = true; }
                                }
                            }
                            else
                            {
                                for (int i = 0; i < spl.NumControlPoints; i++)
                                {
                                    Point3d pt = spl.GetControlPointAt(i);
                                    var sv = StretchShiftForPoint(pt);
                                    if (sv.Length > 1e-6) { spl.SetControlPointAt(i, pt + sv); chg = true; }
                                }
                            }
                            break;
                        case Circle c:
                            var scv = StretchShiftForPoint(c.Center);
                            if (scv.Length > 1e-6) { c.Center += scv; chg = true; }
                            break;
                        case Arc a:
                            var sav = StretchShiftForPoint(a.Center);
                            if (sav.Length > 1e-6) { a.Center += sav; chg = true; }
                            break;
                        case Ellipse el:
                            var sev = StretchShiftForPoint(el.Center);
                            if (sev.Length > 1e-6) { el.Center += sev; chg = true; }
                            break;
                    }
                }
                if (chg)
                {
                    ent.RecordGraphicsModified(true);
                    touched++;
                }
            }

            if (touched > 0)
            {
                foreach (ObjectId refId in btr.GetBlockReferenceIds(true, false))
                {
                    if (!refId.IsErased && tr.GetObject(refId, OpenMode.ForWrite) is BlockReference br)
                    {
                        br.RecordGraphicsModified(true);
                        modifiedIds.Add(refId);
                    }
                }
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = op.BlockName,
                    EntityType = "BlockTableRecord",
                    ChangeType = "Block Deformation",
                    BeforeValue = $"Origin [{ox:F2},{oy:F2}]",
                    AfterValue = $"Displacement [{dx:F3},{dy:F3}] ({touched} entities)"
                });
            }
        }

        private void ApplyNestingGridOp(
            Database db,
            Transaction tr,
            NestingGridOperation op,
            HashSet<ObjectId> modifiedIds,
            List<ChangeSummaryEntry> summary)
        {
            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var placements = op.Placements ?? new List<NestingPlacement>();
            ObjectId targetPieceId = (!string.IsNullOrWhiteSpace(op.PieceBlockName) && bt.Has(op.PieceBlockName))
                ? bt[op.PieceBlockName]
                : ObjectId.Null;

            // Mode 1: Direct ModelSpace BlockReference nesting (no wrapper *U parent block)
            if (op.DirectInsertHandles != null && op.DirectInsertHandles.Count > 0)
            {
                var msp = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
                var existingDirect = new List<BlockReference>();
                string templateLayer = "0";
                foreach (string dh in op.DirectInsertHandles)
                {
                    if (!TryGetObjectId(db, dh, out ObjectId id)) continue;
                    if (tr.GetObject(id, OpenMode.ForWrite) is BlockReference br && !br.IsErased)
                    {
                        existingDirect.Add(br);
                        if (targetPieceId == ObjectId.Null) targetPieceId = br.BlockTableRecord;
                        if (existingDirect.Count == 1 && !string.IsNullOrWhiteSpace(br.Layer)) templateLayer = br.Layer;
                    }
                }
                int di = 0;
                for (; di < placements.Count && di < existingDirect.Count; di++)
                {
                    var p = placements[di];
                    var br = existingDirect[di];
                    if (targetPieceId != ObjectId.Null && br.BlockTableRecord != targetPieceId)
                        br.BlockTableRecord = targetPieceId;
                    br.Position = new Point3d(p.X, p.Y, 0);
                    br.Rotation = p.RotationDeg * Math.PI / 180.0;
                    br.RecordGraphicsModified(true);
                    modifiedIds.Add(br.ObjectId);
                }
                for (int rm = di; rm < existingDirect.Count; rm++)
                {
                    modifiedIds.Add(existingDirect[rm].ObjectId);
                    existingDirect[rm].Erase(true);
                }
                if (di < placements.Count && targetPieceId != ObjectId.Null)
                {
                    for (; di < placements.Count; di++)
                    {
                        var p = placements[di];
                        var nbr = new BlockReference(new Point3d(p.X, p.Y, 0), targetPieceId)
                        {
                            Rotation = p.RotationDeg * Math.PI / 180.0,
                            Layer = templateLayer
                        };
                        ObjectId newId = msp.AppendEntity(nbr);
                        tr.AddNewlyCreatedDBObject(nbr, true);
                        modifiedIds.Add(newId);
                    }
                }
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = op.PieceBlockName,
                    EntityType = "NestingGrid",
                    ChangeType = "Direct Nesting Grid Updated",
                    BeforeValue = $"{existingDirect.Count} pcs",
                    AfterValue = $"{placements.Count} pcs"
                });
                return;
            }

            if (string.IsNullOrWhiteSpace(op.ParentBlockName)) return;
            if (!bt.Has(op.ParentBlockName)) return;
            var parentBtr = (BlockTableRecord)tr.GetObject(bt[op.ParentBlockName], OpenMode.ForWrite);
            if (parentBtr.IsFromExternalReference || parentBtr.IsLayout) return;

            var existingRefs = new List<BlockReference>();
            foreach (ObjectId subId in parentBtr)
            {
                if (subId.IsErased) continue;
                if (tr.GetObject(subId, OpenMode.ForWrite) is BlockReference subBr && !subBr.IsErased)
                {
                    existingRefs.Add(subBr);
                    if (targetPieceId == ObjectId.Null)
                    {
                        targetPieceId = subBr.BlockTableRecord;
                    }
                }
            }

            int idx = 0;
            for (; idx < placements.Count && idx < existingRefs.Count; idx++)
            {
                var p = placements[idx];
                var br = existingRefs[idx];
                if (targetPieceId != ObjectId.Null && br.BlockTableRecord != targetPieceId)
                {
                    br.BlockTableRecord = targetPieceId;
                }
                br.Position = new Point3d(p.X, p.Y, 0);
                br.Rotation = p.RotationDeg * Math.PI / 180.0;
                br.RecordGraphicsModified(true);
            }
            for (int rm = idx; rm < existingRefs.Count; rm++)
            {
                existingRefs[rm].Erase(true);
            }
            if (idx < placements.Count && targetPieceId != ObjectId.Null)
            {
                for (; idx < placements.Count; idx++)
                {
                    var p = placements[idx];
                    var nbr = new BlockReference(new Point3d(p.X, p.Y, 0), targetPieceId)
                    {
                        Rotation = p.RotationDeg * Math.PI / 180.0
                    };
                    parentBtr.AppendEntity(nbr);
                    tr.AddNewlyCreatedDBObject(nbr, true);
                }
            }

            foreach (ObjectId refId in parentBtr.GetBlockReferenceIds(true, false))
            {
                if (!refId.IsErased && tr.GetObject(refId, OpenMode.ForWrite) is BlockReference pbr)
                {
                    pbr.RecordGraphicsModified(true);
                    modifiedIds.Add(refId);
                }
            }

            summary.Add(new ChangeSummaryEntry
            {
                EntityHandle = op.ParentBlockName,
                EntityType = "NestingBlock",
                ChangeType = "Nesting Grid Updated",
                BeforeValue = $"{existingRefs.Count} pcs",
                AfterValue = $"{placements.Count} pcs"
            });
        }

        private bool StretchSingleEntity(Entity ent, Point3d minPt, Point3d maxPt, Vector3d delta)
        {
            switch (ent)
            {
                case Line line:
                    bool sIn = IsInside(line.StartPoint, minPt, maxPt);
                    bool eIn = IsInside(line.EndPoint, minPt, maxPt);
                    if (sIn) line.StartPoint += delta;
                    if (eIn) line.EndPoint += delta;
                    return sIn || eIn;

                case Polyline pline:
                    bool movedAny = false;
                    for (int i = 0; i < pline.NumberOfVertices; i++)
                    {
                        Point3d pt = pline.GetPoint3dAt(i);
                        if (IsInside(pt, minPt, maxPt))
                        {
                            pline.SetPointAt(i, new Point2d(pt.X + delta.X, pt.Y + delta.Y));
                            movedAny = true;
                        }
                    }
                    return movedAny;

                case Circle circle:
                    if (IsInside(circle.Center, minPt, maxPt))
                    {
                        circle.Center += delta;
                        return true;
                    }
                    return false;

                case BlockReference br:
                    if (IsInside(br.Position, minPt, maxPt))
                    {
                        br.Position += delta;
                        return true;
                    }
                    return false;

                case DBText dbt:
                    if (IsInside(dbt.Position, minPt, maxPt) ||
                        (dbt.Justify != AttachmentPoint.BaseLeft && IsInside(dbt.AlignmentPoint, minPt, maxPt)))
                    {
                        dbt.Position += delta;
                        if (dbt.Justify != AttachmentPoint.BaseLeft)
                            dbt.AlignmentPoint += delta;
                        return true;
                    }
                    return false;

                case MText mt:
                    if (IsInside(mt.Location, minPt, maxPt))
                    {
                        mt.Location += delta;
                        return true;
                    }
                    return false;

                case Leader ldr:
                    if (ldr.NumVertices > 0 && IsInside(ldr.VertexAt(0), minPt, maxPt))
                    {
                        ldr.TransformBy(Matrix3d.Displacement(delta));
                        return true;
                    }
                    return false;

                case MLeader mldr:
                    bool mldrInBox = false;
                    foreach (int lIdx in mldr.GetLeaderIndexes())
                    {
                        foreach (int lineIdx in mldr.GetLeaderLineIndexes(lIdx))
                        {
                            if (mldr.VerticesCount(lineIdx) > 0 && IsInside(mldr.GetFirstVertex(lineIdx), minPt, maxPt))
                            {
                                mldrInBox = true;
                                break;
                            }
                        }
                        if (mldrInBox) break;
                    }
                    if (mldrInBox)
                    {
                        mldr.TransformBy(Matrix3d.Displacement(delta));
                        return true;
                    }
                    return false;

                case AlignedDimension ad:
                    bool adP1In = IsInside(ad.XLine1Point, minPt, maxPt);
                    bool adP2In = IsInside(ad.XLine2Point, minPt, maxPt);
                    if (adP1In || adP2In)
                    {
                        Point3d oldP1 = ad.XLine1Point;
                        Point3d oldP2 = ad.XLine2Point;
                        Point3d newP1 = adP1In ? oldP1 + delta : oldP1;
                        Point3d newP2 = adP2In ? oldP2 + delta : oldP2;

                        UpdateDimensionTextPosition(ad, oldP1, oldP2, newP1, newP2, delta, adP1In, adP2In);
                        ad.XLine1Point = newP1;
                        ad.XLine2Point = newP2;
                        ad.DimLinePoint += (adP1In && adP2In) ? delta : (delta * 0.5);
                        ad.RecordGraphicsModified(true);
                        ad.RecomputeDimensionBlock(true);
                        return true;
                    }
                    return false;

                case RotatedDimension rd:
                    bool rdP1In = IsInside(rd.XLine1Point, minPt, maxPt);
                    bool rdP2In = IsInside(rd.XLine2Point, minPt, maxPt);
                    if (rdP1In || rdP2In)
                    {
                        Point3d oldP1 = rd.XLine1Point;
                        Point3d oldP2 = rd.XLine2Point;
                        Point3d newP1 = rdP1In ? oldP1 + delta : oldP1;
                        Point3d newP2 = rdP2In ? oldP2 + delta : oldP2;

                        UpdateDimensionTextPosition(rd, oldP1, oldP2, newP1, newP2, delta, rdP1In, rdP2In);
                        rd.XLine1Point = newP1;
                        rd.XLine2Point = newP2;
                        rd.DimLinePoint += (rdP1In && rdP2In) ? delta : (delta * 0.5);
                        rd.RecordGraphicsModified(true);
                        rd.RecomputeDimensionBlock(true);
                        return true;
                    }
                    return false;

                case Arc arc:
                    bool arcStartIn = IsInside(arc.StartPoint, minPt, maxPt);
                    bool arcEndIn = IsInside(arc.EndPoint, minPt, maxPt);
                    if (arcStartIn && arcEndIn)
                    {
                        arc.Center += delta;
                        return true;
                    }
                    if (arcStartIn || arcEndIn)
                    {
                        Point3d center = arc.Center;
                        if (arcStartIn)
                        {
                            Point3d newStart = arc.StartPoint + delta;
                            double angle = Math.Atan2(newStart.Y - center.Y, newStart.X - center.X);
                            if (angle < 0) angle += 2 * Math.PI;
                            arc.StartAngle = angle;
                        }
                        if (arcEndIn)
                        {
                            Point3d newEnd = arc.EndPoint + delta;
                            double angle = Math.Atan2(newEnd.Y - center.Y, newEnd.X - center.X);
                            if (angle < 0) angle += 2 * Math.PI;
                            arc.EndAngle = angle;
                        }
                        return true;
                    }
                    return false;

                case RadialDimension radd:
                    bool raddCenterIn = IsInside(radd.Center, minPt, maxPt);
                    bool raddChordIn = IsInside(radd.ChordPoint, minPt, maxPt);
                    if (raddCenterIn && raddChordIn)
                    {
                        radd.TransformBy(Matrix3d.Displacement(delta));
                        radd.RecordGraphicsModified(true);
                        radd.RecomputeDimensionBlock(true);
                        return true;
                    }
                    else if (raddCenterIn)
                    {
                        radd.Center += delta;
                        radd.RecordGraphicsModified(true);
                        radd.RecomputeDimensionBlock(true);
                        return true;
                    }
                    else if (raddChordIn)
                    {
                        radd.ChordPoint += delta;
                        radd.RecordGraphicsModified(true);
                        radd.RecomputeDimensionBlock(true);
                        return true;
                    }
                    return false;

                case ArcDimension arcd:
                    bool arcP1In = IsInside(arcd.XLine1Point, minPt, maxPt);
                    bool arcP2In = IsInside(arcd.XLine2Point, minPt, maxPt);
                    if (arcP1In || arcP2In)
                    {
                        Point3d oldArcP1 = arcd.XLine1Point;
                        Point3d oldArcP2 = arcd.XLine2Point;
                        Point3d newArcP1 = arcP1In ? oldArcP1 + delta : oldArcP1;
                        Point3d newArcP2 = arcP2In ? oldArcP2 + delta : oldArcP2;

                        UpdateDimensionTextPosition(arcd, oldArcP1, oldArcP2, newArcP1, newArcP2, delta, arcP1In, arcP2In);
                        arcd.XLine1Point = newArcP1;
                        arcd.XLine2Point = newArcP2;
                        arcd.ArcPoint += (arcP1In && arcP2In) ? delta : (delta * 0.5);
                        arcd.DimensionText = string.Empty; // Xóa text override để AutoCAD tự hiển thị ký hiệu ⌒ và chiều dài cung thật
                        arcd.RecordGraphicsModified(true);
                        arcd.RecomputeDimensionBlock(true);
                        return true;
                    }
                    return false;

                default:
                    if (ent.Bounds != null &&
                        IsInside(ent.GeometricExtents.MinPoint, minPt, maxPt) &&
                        IsInside(ent.GeometricExtents.MaxPoint, minPt, maxPt))
                    {
                        ent.TransformBy(Matrix3d.Displacement(delta));
                        return true;
                    }
                    return false;
            }
        }

        private void UpdateDimensionTextPosition(Dimension dim, Point3d oldP1, Point3d oldP2, Point3d newP1, Point3d newP2, Vector3d delta, bool p1Moved, bool p2Moved)
        {
            if (dim.UsingDefaultTextPosition) return;
            if (dim.Dimtmove == 0) dim.Dimtmove = 2;

            if (p1Moved && p2Moved)
            {
                // Cả 2 đầu cùng dời -> tịnh tiến chữ nguyên vẹn theo delta
                dim.TextPosition += delta;
            }
            else
            {
                // Chỉ 1 đầu dời -> tính lại vị trí chữ theo trung điểm mới của đường kích thước
                // Giữ nguyên khoảng cách lệch vuông góc với đường Dim (offset từ đường gióng)
                Vector3d oldChord = oldP2 - oldP1;
                Vector3d newChord = newP2 - newP1;
                if (oldChord.Length > 1e-6 && newChord.Length > 1e-6)
                {
                    Point3d oldMid = oldP1 + (oldChord * 0.5);
                    Point3d newMid = newP1 + (newChord * 0.5);
                    Vector3d textOffsetFromMid = dim.TextPosition - oldMid;

                    // Tịnh tiến theo sự dịch chuyển của trung điểm đường Dim (giữ khoảng cách ngang giữa 2 đường Dim 1006 và 1070)
                    dim.TextPosition = newMid + textOffsetFromMid;
                }
            }
        }

        private void AlignParallelDimensions(BlockTableRecord msp, Transaction tr, HashSet<ObjectId> modifiedIds)
        {
            var dimList = new List<Dimension>();
            foreach (ObjectId id in msp)
            {
                if (tr.GetObject(id, OpenMode.ForRead) is Dimension dim)
                {
                    dimList.Add(dim);
                }
            }

            if (dimList.Count < 2) return;

            var vertDims = new List<(Dimension dim, double xLine, double minY, double maxY, double textY)>();
            var horizDims = new List<(Dimension dim, double yLine, double minX, double maxX, double textX)>();

            foreach (var d in dimList)
            {
                Point3d p1 = Point3d.Origin;
                Point3d p2 = Point3d.Origin;
                Point3d dimLinePt = Point3d.Origin;

                if (d is RotatedDimension rd)
                {
                    p1 = rd.XLine1Point;
                    p2 = rd.XLine2Point;
                    dimLinePt = rd.DimLinePoint;
                }
                else if (d is AlignedDimension ad)
                {
                    p1 = ad.XLine1Point;
                    p2 = ad.XLine2Point;
                    dimLinePt = ad.DimLinePoint;
                }
                else
                {
                    continue;
                }

                double dx = Math.Abs(p2.X - p1.X);
                double dy = Math.Abs(p2.Y - p1.Y);

                if (dy > dx && dy > 10.0)
                {
                    double xPos = Math.Abs(dimLinePt.X) > 1e-4 ? dimLinePt.X : Math.Max(p1.X, p2.X);
                    double minY = Math.Min(p1.Y, p2.Y);
                    double maxY = Math.Max(p1.Y, p2.Y);
                    double textY = d.TextPosition.Y;
                    vertDims.Add((d, xPos, minY, maxY, textY));
                }
                else if (dx >= dy && dx > 10.0)
                {
                    double yPos = Math.Abs(dimLinePt.Y) > 1e-4 ? dimLinePt.Y : Math.Max(p1.Y, p2.Y);
                    double minX = Math.Min(p1.X, p2.X);
                    double maxX = Math.Max(p1.X, p2.X);
                    double textX = d.TextPosition.X;
                    horizDims.Add((d, yPos, minX, maxX, textX));
                }
            }

            // 1. Gióng ngang các kích thước ĐỨNG song song (Vertical Dimensions - như 1006 và 1066/1070)
            for (int i = 0; i < vertDims.Count; i++)
            {
                var v1 = vertDims[i];
                for (int j = i + 1; j < vertDims.Count; j++)
                {
                    var v2 = vertDims[j];

                    double xDist = Math.Abs(v1.xLine - v2.xLine);
                    double estTextW = Math.Max(v1.dim.Dimtxt * Math.Max(0.5, v1.dim.Dimscale), v2.dim.Dimtxt * Math.Max(0.5, v2.dim.Dimscale)) * 4.2;
                    if (xDist > Math.Max(120.0, estTextW * 2.5) || xDist < estTextW) continue;

                    double overlapMinY = Math.Max(v1.minY, v2.minY);
                    double overlapMaxY = Math.Min(v1.maxY, v2.maxY);
                    double overlapSpan = overlapMaxY - overlapMinY;
                    double minSpan = Math.Min(v1.maxY - v1.minY, v2.maxY - v2.minY);

                    if (overlapSpan < 50.0 || overlapSpan < minSpan * 0.4) continue;

                    if (!modifiedIds.Contains(v1.dim.ObjectId) && !modifiedIds.Contains(v2.dim.ObjectId))
                        continue;
                    if (!v1.dim.UsingDefaultTextPosition || !v2.dim.UsingDefaultTextPosition)
                        continue;
                    double vSpan1 = v1.maxY - v1.minY;
                    double vSpan2 = v2.maxY - v2.minY;
                    if (Math.Min(vSpan1, vSpan2) < Math.Max(vSpan1, vSpan2) * 0.70)
                        continue;
                    double vMid1 = (v1.minY + v1.maxY) * 0.5;
                    double vMid2 = (v2.minY + v2.maxY) * 0.5;
                    if (Math.Abs(vMid1 - vMid2) > 10.0)
                        continue;
                    bool v1Chain = vertDims.Exists(o => !ReferenceEquals(o.dim, v1.dim) && Math.Abs(o.xLine - v1.xLine) <= 2.5 && (Math.Abs(o.maxY - v1.minY) <= 2.5 || Math.Abs(o.minY - v1.maxY) <= 2.5));
                    bool v2Chain = vertDims.Exists(o => !ReferenceEquals(o.dim, v2.dim) && Math.Abs(o.xLine - v2.xLine) <= 2.5 && (Math.Abs(o.maxY - v2.minY) <= 2.5 || Math.Abs(o.minY - v2.maxY) <= 2.5));
                    if (v1Chain || v2Chain)
                        continue;
                    bool hasDiam = (v1.dim.DimensionText ?? "").Contains("%%C", StringComparison.OrdinalIgnoreCase) ||
                                   (v2.dim.DimensionText ?? "").Contains("%%C", StringComparison.OrdinalIgnoreCase);
                    if (hasDiam && xDist < 175.0)
                        continue;

                    bool v1InOverlap = v1.textY >= overlapMinY && v1.textY <= overlapMaxY;
                    bool v2InOverlap = v2.textY >= overlapMinY && v2.textY <= overlapMaxY;
                    bool v1NearBottom = v1.textY < (overlapMinY + overlapSpan * 0.15);
                    bool v2NearBottom = v2.textY < (overlapMinY + overlapSpan * 0.15);

                    double targetY;
                    if (v1InOverlap && !v1NearBottom && (!v2InOverlap || v2NearBottom))
                    {
                        targetY = v1.textY;
                    }
                    else if (v2InOverlap && !v2NearBottom && (!v1InOverlap || v1NearBottom))
                    {
                        targetY = v2.textY;
                    }
                    else if (v1InOverlap && v2InOverlap && !v1NearBottom && !v2NearBottom)
                    {
                        // Ưu tiên cao độ của DIM có vị trí cao hơn (vùng thoáng trên như ảnh 2) hoặc DIM tổng
                        targetY = Math.Max(v1.textY, v2.textY);
                    }
                    else
                    {
                        targetY = overlapMinY + overlapSpan * 0.5;
                    }

                    AlignVerticalDimension(v1.dim, targetY, modifiedIds);
                    AlignVerticalDimension(v2.dim, targetY, modifiedIds);
                }
            }

            // 2. Gióng thẳng cột các kích thước NGANG song song (Horizontal Dimensions)
            for (int i = 0; i < horizDims.Count; i++)
            {
                var h1 = horizDims[i];
                for (int j = i + 1; j < horizDims.Count; j++)
                {
                    var h2 = horizDims[j];

                    double yDist = Math.Abs(h1.yLine - h2.yLine);
                    double estTextH = Math.Max(h1.dim.Dimtxt * Math.Max(0.5, h1.dim.Dimscale), h2.dim.Dimtxt * Math.Max(0.5, h2.dim.Dimscale)) * 2.2;
                    if (yDist > Math.Max(120.0, estTextH * 5.0) || yDist < estTextH) continue;

                    double overlapMinX = Math.Max(h1.minX, h2.minX);
                    double overlapMaxX = Math.Min(h1.maxX, h2.maxX);
                    double overlapSpan = overlapMaxX - overlapMinX;
                    double minSpan = Math.Min(h1.maxX - h1.minX, h2.maxX - h2.minX);

                    if (overlapSpan < 50.0 || overlapSpan < minSpan * 0.4) continue;

                    if (!modifiedIds.Contains(h1.dim.ObjectId) && !modifiedIds.Contains(h2.dim.ObjectId))
                        continue;
                    if (!h1.dim.UsingDefaultTextPosition || !h2.dim.UsingDefaultTextPosition)
                        continue;
                    double hSpan1 = h1.maxX - h1.minX;
                    double hSpan2 = h2.maxX - h2.minX;
                    if (Math.Min(hSpan1, hSpan2) < Math.Max(hSpan1, hSpan2) * 0.70)
                        continue;
                    double hMid1 = (h1.minX + h1.maxX) * 0.5;
                    double hMid2 = (h2.minX + h2.maxX) * 0.5;
                    if (Math.Abs(hMid1 - hMid2) > 10.0)
                        continue;
                    bool h1Chain = horizDims.Exists(o => !ReferenceEquals(o.dim, h1.dim) && Math.Abs(o.yLine - h1.yLine) <= 2.5 && (Math.Abs(o.maxX - h1.minX) <= 2.5 || Math.Abs(o.minX - h1.maxX) <= 2.5));
                    bool h2Chain = horizDims.Exists(o => !ReferenceEquals(o.dim, h2.dim) && Math.Abs(o.yLine - h2.yLine) <= 2.5 && (Math.Abs(o.maxX - h2.minX) <= 2.5 || Math.Abs(o.minX - h2.maxX) <= 2.5));
                    if (h1Chain || h2Chain)
                        continue;

                    bool h1InOverlap = h1.textX >= overlapMinX && h1.textX <= overlapMaxX;
                    bool h2InOverlap = h2.textX >= overlapMinX && h2.textX <= overlapMaxX;
                    bool h1NearLeft = h1.textX < (overlapMinX + overlapSpan * 0.15);
                    bool h2NearLeft = h2.textX < (overlapMinX + overlapSpan * 0.15);

                    double targetX;
                    if (h1InOverlap && !h1NearLeft && (!h2InOverlap || h2NearLeft))
                    {
                        targetX = h1.textX;
                    }
                    else if (h2InOverlap && !h2NearLeft && (!h1InOverlap || h1NearLeft))
                    {
                        targetX = h2.textX;
                    }
                    else if (h1InOverlap && h2InOverlap && !h1NearLeft && !h2NearLeft)
                    {
                        targetX = Math.Max(h1.textX, h2.textX);
                    }
                    else
                    {
                        targetX = overlapMinX + overlapSpan * 0.5;
                    }

                    AlignHorizontalDimension(h1.dim, targetX, modifiedIds);
                    AlignHorizontalDimension(h2.dim, targetX, modifiedIds);
                }
            }
        }

        private void AlignVerticalDimension(Dimension dim, double targetY, HashSet<ObjectId> modifiedIds)
        {
            if (!dim.IsWriteEnabled)
            {
                dim.UpgradeOpen();
            }
            Point3d oldPos = dim.TextPosition;
            if (Math.Abs(oldPos.Y - targetY) > 0.5)
            {
                if (dim.Dimtmove == 0) dim.Dimtmove = 2;
                dim.UsingDefaultTextPosition = false;
                dim.TextPosition = new Point3d(oldPos.X, targetY, oldPos.Z);
                dim.RecordGraphicsModified(true);
                dim.RecomputeDimensionBlock(true);
                modifiedIds.Add(dim.ObjectId);
            }
        }

        private void AlignHorizontalDimension(Dimension dim, double targetX, HashSet<ObjectId> modifiedIds)
        {
            if (!dim.IsWriteEnabled)
            {
                dim.UpgradeOpen();
            }
            Point3d oldPos = dim.TextPosition;
            if (Math.Abs(oldPos.X - targetX) > 0.5)
            {
                if (dim.Dimtmove == 0) dim.Dimtmove = 2;
                dim.UsingDefaultTextPosition = false;
                dim.TextPosition = new Point3d(targetX, oldPos.Y, oldPos.Z);
                dim.RecordGraphicsModified(true);
                dim.RecomputeDimensionBlock(true);
                modifiedIds.Add(dim.ObjectId);
            }
        }

        private Point3d MoveRadially(Point3d pt, Point3d center, double deltaR)
        {
            Vector3d radialVec = pt - center;
            double dist = radialVec.Length;
            if (dist < 1e-6) return pt;
            Vector3d unitDir = radialVec / dist;
            return pt + (unitDir * deltaR);
        }

        private void EnsureUniqueBlockDefinitionsForScope(Database db, Transaction tr, List<Entity> scopeEntities)
        {
            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var scopeIdSet = new HashSet<ObjectId>();
            var inScopeCountByBtr = new Dictionary<ObjectId, int>();
            foreach (var ent in scopeEntities)
            {
                if (ent == null || ent.IsErased) continue;
                scopeIdSet.Add(ent.ObjectId);
                if (ent is BlockReference bRef)
                {
                    inScopeCountByBtr.TryGetValue(bRef.BlockTableRecord, out int curCnt);
                    inScopeCountByBtr[bRef.BlockTableRecord] = curCnt + 1;
                }
            }

            // Khi có quá nhiều BlockReference trùng Block (vd lưới tổ phôi 1000+ pcs), nhân bản tối đa 1 BTR đại diện thay vì N lần O(N) DeepClone
            var batchCloneByOrigBtr = new Dictionary<ObjectId, ObjectId>();
            var noExternalRefsBtr = new HashSet<ObjectId>();

            foreach (var ent in scopeEntities)
            {
                if (ent is not BlockReference blk || blk.IsErased || blk.Bounds == null) continue;
                var ext = blk.GeometricExtents;
                if ((ext.MaxPoint.X - ext.MinPoint.X) > 1800.0 || (ext.MaxPoint.Y - ext.MinPoint.Y) > 1300.0) continue;

                ObjectId origBtrId = blk.BlockTableRecord;
                if (noExternalRefsBtr.Contains(origBtrId)) continue;

                if (batchCloneByOrigBtr.TryGetValue(origBtrId, out ObjectId sharedCloneId))
                {
                    if (!blk.IsWriteEnabled) blk.UpgradeOpen();
                    blk.BlockTableRecord = sharedCloneId;
                    blk.RecordGraphicsModified(true);
                    continue;
                }

                if (tr.GetObject(origBtrId, OpenMode.ForRead) is not BlockTableRecord btr ||
                    btr.IsFromExternalReference || btr.IsLayout)
                    continue;

                // Nếu Block đang được dùng chung bởi nhiều vị trí/tờ khác nhau -> nhân bản BlockTableRecord riêng
                // để tránh việc co/giãn Block hiện tại làm biến dạng các tờ/cụm lắp ghép không liên quan.
                var refIds = btr.GetBlockReferenceIds(true, false);
                if (refIds.Count <= 1)
                {
                    noExternalRefsBtr.Add(origBtrId);
                    continue;
                }

                bool allInScope = true;
                foreach (ObjectId rid in refIds)
                {
                    if (!scopeIdSet.Contains(rid))
                    {
                        allInScope = false;
                        break;
                    }
                }
                int inScopeCount = inScopeCountByBtr.TryGetValue(origBtrId, out int ic) ? ic : 1;
                if (allInScope && inScopeCount > 8)
                {
                    noExternalRefsBtr.Add(origBtrId);
                    continue;
                }

                var idsToClone = new ObjectIdCollection();
                foreach (ObjectId subId in btr)
                {
                    idsToClone.Add(subId);
                }
                if (idsToClone.Count == 0) continue;

                if (!bt.IsWriteEnabled) bt.UpgradeOpen();
                var clonedBtr = new BlockTableRecord
                {
                    Name = $"AI_REV_{blk.Handle}_{Guid.NewGuid().ToString("N").Substring(0, 6)}",
                    Origin = btr.Origin
                };
                ObjectId newBtrId = bt.Add(clonedBtr);
                tr.AddNewlyCreatedDBObject(clonedBtr, true);

                using var idMap = new IdMapping();
                db.DeepCloneObjects(idsToClone, newBtrId, idMap, false);

                if (inScopeCount > 20)
                {
                    batchCloneByOrigBtr[origBtrId] = newBtrId;
                }

                if (!blk.IsWriteEnabled) blk.UpgradeOpen();
                blk.BlockTableRecord = newBtrId;
                blk.RecordGraphicsModified(true);
            }
        }

        private bool IsInside(Point3d pt, Point3d minPt, Point3d maxPt)
        {
            return pt.X >= minPt.X && pt.X <= maxPt.X &&
                   pt.Y >= minPt.Y && pt.Y <= maxPt.Y;
        }

        private HashSet<string> CollectAllScopeHandles(EditBatchRequest request)
        {
            var set = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var u in request.UniversalDimensionEdits)
            {
                if (!string.IsNullOrEmpty(u.TargetDimHandle)) set.Add(u.TargetDimHandle);
                foreach (var h in u.ScopeEntityHandles) set.Add(h);
            }
            foreach (var r in request.RadialResizes)
            {
                foreach (var h in r.ConcentricCurveHandles) set.Add(h);
                foreach (var h in r.RadialHoleHandles) set.Add(h);
                foreach (var h in r.RadialDimHandles) set.Add(h);
                foreach (var h in r.CrossbarStretchHandles) set.Add(h);
            }
            foreach (var s in request.Stretches)
            {
                foreach (var h in s.TargetHandles) set.Add(h);
            }
            foreach (var d in request.DimensionHandlesToRefresh) set.Add(d);
            return set;
        }

        private bool TryGetObjectId(Database db, string handleHex, out ObjectId objId)
        {
            objId = ObjectId.Null;
            if (string.IsNullOrWhiteSpace(handleHex)) return false;
            if (!long.TryParse(handleHex, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out long handleVal))
                return false;

            var handle = new Handle(handleVal);
            return db.TryGetObjectId(handle, out objId) && !objId.IsErased;
        }

        private static readonly HashSet<string> _shxFontStems = new(StringComparer.OrdinalIgnoreCase)
        {
            "isocp", "isocp2", "isocp3", "isoct", "isoct2", "isoct3",
            "simplex", "complex", "duplex", "triplex", "txt", "romans", "romand",
            "romanc", "romant", "italic", "italicc", "italict", "gdt", "amgdt", "monotxt"
        };

        private static bool IsShxTextStyle(Transaction tr, ObjectId styleId)
        {
            try
            {
                if (styleId.IsNull || styleId.IsErased) return false;
                if (tr.GetObject(styleId, OpenMode.ForRead) is TextStyleTableRecord rec && !rec.IsErased)
                {
                    if (rec.IsShapeFile) return true;
                    string fn = (rec.FileName ?? string.Empty).Trim();
                    if (fn.EndsWith(".shx", StringComparison.OrdinalIgnoreCase)) return true;
                    string stem = System.IO.Path.GetFileNameWithoutExtension(fn);
                    if (_shxFontStems.Contains(stem)) return true;
                    if (string.IsNullOrEmpty(fn) && _shxFontStems.Contains(rec.Name ?? string.Empty)) return true;
                }
            }
            catch { }
            return false;
        }

        private static string ToShxEscapes(string s)
        {
            if (string.IsNullOrEmpty(s)) return s ?? string.Empty;
            return s.Replace("Ø", "%%C").Replace("ø", "%%C").Replace("⌀", "%%C")
                    .Replace("±", "%%P").Replace("°", "%%D");
        }

        private static string DecodeShxEscapes(string s)
        {
            if (string.IsNullOrEmpty(s)) return s ?? string.Empty;
            var res = System.Text.RegularExpressions.Regex.Replace(s, @"%%[cC]|\\U\+2205", "Ø");
            res = System.Text.RegularExpressions.Regex.Replace(res, @"%%[pP]|\\U\+00[bB]1", "±");
            res = System.Text.RegularExpressions.Regex.Replace(res, @"%%[dD]|\\U\+00[bB]0", "°");
            return res;
        }

        private static string NormalizeCadSymbolsForStyle(Transaction tr, ObjectId styleId, string? originalRaw, string newText)
        {
            if (string.IsNullOrEmpty(newText)) return newText ?? string.Empty;
            string orig = originalRaw ?? string.Empty;
            bool usesPercentEscapes =
                orig.Contains("%%c", StringComparison.OrdinalIgnoreCase) ||
                orig.Contains("%%p", StringComparison.OrdinalIgnoreCase) ||
                orig.Contains("%%d", StringComparison.OrdinalIgnoreCase) ||
                orig.Contains("\\U+2205", StringComparison.OrdinalIgnoreCase) ||
                IsShxTextStyle(tr, styleId);
            return usesPercentEscapes ? ToShxEscapes(newText) : newText;
        }

        private static string StripMTextFormattingForMatch(string raw)
        {
            if (string.IsNullOrEmpty(raw)) return string.Empty;
            string s = System.Text.RegularExpressions.Regex.Replace(raw, @"\\(?:[fFhHcCwWqQtTaApP][^;\\]*;|[lLoOkK~])", string.Empty);
            s = s.Replace("{", string.Empty).Replace("}", string.Empty);
            s = DecodeShxEscapes(s);
            return System.Text.RegularExpressions.Regex.Replace(s, @"\s+", " ").Trim();
        }

        private static string ReplacePreservingOuterMTextWrapper(string raw, string replacementPlain)
        {
            if (string.IsNullOrEmpty(raw)) return replacementPlain;
            var m = System.Text.RegularExpressions.Regex.Match(
                raw,
                @"^(\s*\{?(?:\s*\\(?:[fFhHcCwWqQtTaA][^;\\]*;|[lLoO]))+)(.*?)(\}?\s*)$",
                System.Text.RegularExpressions.RegexOptions.Singleline);
            if (m.Success && !string.IsNullOrEmpty(m.Groups[1].Value))
            {
                string prefix = m.Groups[1].Value;
                string suffix = m.Groups[3].Value;
                if (prefix.Contains('{') && !suffix.Contains('}')) suffix = "}" + suffix;
                return prefix + replacementPlain + suffix;
            }
            return replacementPlain;
        }

        private static string ReplaceMTextPreservingFormatting(Transaction tr, MText mt, string? oldTextOp, string newTextOp)
        {
            string old = mt.Contents ?? string.Empty;
            string encodedNew = NormalizeCadSymbolsForStyle(tr, mt.TextStyleId, old, newTextOp ?? string.Empty);
            string formattedNew = encodedNew.Replace("\r\n", "\\P").Replace("\n", "\\P");

            if (!string.IsNullOrEmpty(oldTextOp))
            {
                string escOld = ToShxEscapes(oldTextOp);
                string oldAsP = oldTextOp.Replace("\r\n", "\\P").Replace("\n", "\\P");
                if (old.Contains(oldTextOp, StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(old, oldTextOp, StringComparison.Ordinal))
                {
                    return old.Replace(oldTextOp, formattedNew, StringComparison.OrdinalIgnoreCase);
                }
                if (old.Contains(escOld, StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(old, escOld, StringComparison.Ordinal))
                {
                    return old.Replace(escOld, formattedNew, StringComparison.OrdinalIgnoreCase);
                }
                if (old.Contains(oldAsP, StringComparison.OrdinalIgnoreCase) &&
                    !string.Equals(old, oldAsP, StringComparison.Ordinal))
                {
                    return old.Replace(oldAsP, formattedNew, StringComparison.OrdinalIgnoreCase);
                }

                // Chữ có mã định dạng chen giữa (vd "\A1;721{\H18.9;±0.5}" so với "721%%P0.5"): chỉ thay đúng các CON SỐ đổi,
                // giữ nguyên mã cỡ chữ / ngoặc — ghi đè cả chuỗi sẽ làm hỏng định dạng (thành "697%%P0.5}").
                string? numSwap = ReplaceNumbersInFormattedText(old, oldTextOp, newTextOp ?? string.Empty);
                if (numSwap != null) return numSwap;

                // Paragraph-level match so editing 1 line inside multi-line formatted MText preserves other lines & font codes
                var lines = System.Text.RegularExpressions.Regex.Split(old, @"(?<!\\)\\P");
                string targetClean = StripMTextFormattingForMatch(oldTextOp);
                if (lines.Length > 1 && !string.IsNullOrEmpty(targetClean))
                {
                    for (int i = 0; i < lines.Length; i++)
                    {
                        string lineClean = StripMTextFormattingForMatch(lines[i]);
                        if (string.Equals(lineClean, targetClean, StringComparison.OrdinalIgnoreCase))
                        {
                            lines[i] = ReplacePreservingOuterMTextWrapper(lines[i], formattedNew);
                            return string.Join("\\P", lines);
                        }
                        if (!string.IsNullOrEmpty(lineClean) &&
                            lineClean.Contains(targetClean, StringComparison.OrdinalIgnoreCase))
                        {
                            string decodedNew = NormalizeCadSymbolsForStyle(tr, mt.TextStyleId, lines[i], newTextOp ?? string.Empty);
                            string swapped = System.Text.RegularExpressions.Regex.Replace(
                                DecodeShxEscapes(lines[i]),
                                System.Text.RegularExpressions.Regex.Escape(DecodeShxEscapes(oldTextOp)),
                                decodedNew.Replace("$", "$$"),
                                System.Text.RegularExpressions.RegexOptions.IgnoreCase);
                            lines[i] = NormalizeCadSymbolsForStyle(tr, mt.TextStyleId, lines[i], swapped);
                            return string.Join("\\P", lines);
                        }
                    }
                }
            }

            return ReplacePreservingOuterMTextWrapper(old, formattedNew);
        }

        /// <summary>
        /// Thay số trong chữ MText có mã định dạng khi chữ cũ/mới chỉ khác nhau ở các con số. Trả về null nếu không áp dụng được
        /// (số lượng số khác nhau, phần chữ khác nhau, hay dãy số hiển thị trong chuỗi gốc không khớp chữ cũ).
        /// </summary>
        private static string? ReplaceNumbersInFormattedText(string raw, string oldText, string newText)
        {
            if (string.IsNullOrEmpty(raw) || string.IsNullOrEmpty(oldText)) return null;
            var numRx = new System.Text.RegularExpressions.Regex(@"\d+(?:[.,]\d+)?");
            static string Canon(string s) => (s ?? string.Empty)
                .Replace("%%P", "±").Replace("%%p", "±").Replace("%%C", "Ø").Replace("%%c", "Ø").Replace("%%D", "°").Replace("%%d", "°")
                .Replace("\\U+00B1", "±").Replace("\\U+2205", "Ø").Replace("\\U+00D8", "Ø").Replace("\\U+00B0", "°");
            string oc = Canon(oldText), nc = Canon(newText);
            var oNums = numRx.Matches(oc);
            var nNums = numRx.Matches(nc);
            if (oNums.Count == 0 || oNums.Count != nNums.Count) return null;
            if (!string.Equals(numRx.Replace(oc, "#").Trim(), numRx.Replace(nc, "#").Trim(), StringComparison.OrdinalIgnoreCase)) return null;

            // Vị trí các số HIỂN THỊ trong chuỗi gốc (bỏ qua số nằm trong mã định dạng \H18.9; \W0.8; \A1; \fArial|b0;...)
            var codeRx = new System.Text.RegularExpressions.Regex(@"\\[A-Za-z][^;\\{}]*;|\\[LlOoKkNn~]|%%[A-Za-z]|\\U\+[0-9A-Fa-f]{4}");
            var skip = new List<(int S, int E)>();
            foreach (System.Text.RegularExpressions.Match cm in codeRx.Matches(raw)) skip.Add((cm.Index, cm.Index + cm.Length));
            var shown = new List<System.Text.RegularExpressions.Match>();
            foreach (System.Text.RegularExpressions.Match m in numRx.Matches(raw))
            {
                bool inCode = false;
                foreach (var (s, e) in skip) { if (m.Index >= s && m.Index < e) { inCode = true; break; } }
                if (!inCode) shown.Add(m);
            }
            if (shown.Count != oNums.Count) return null;
            for (int i = 0; i < shown.Count; i++)
            {
                if (!string.Equals(shown[i].Value.Replace(',', '.'), oNums[i].Value.Replace(',', '.'), StringComparison.Ordinal)) return null;
            }
            var sb = new System.Text.StringBuilder(raw);
            for (int i = shown.Count - 1; i >= 0; i--)
            {
                if (shown[i].Value == nNums[i].Value) continue;
                sb.Remove(shown[i].Index, shown[i].Length);
                sb.Insert(shown[i].Index, nNums[i].Value);
            }
            return sb.ToString();
        }

        private static string ReplaceTableCellPreservingFormatting(
            Transaction tr,
            Table tbl,
            int r,
            int c,
            string? oldTextOp,
            string newTextOp)
        {
            string old = tbl.Cells[r, c].TextString ?? string.Empty;
            ObjectId cellStyleId = ObjectId.Null;
            try
            {
                cellStyleId = tbl.Cells[r, c].TextStyleId ?? ObjectId.Null;
                if (cellStyleId.IsNull) cellStyleId = tbl.Rows[r].TextStyleId ?? ObjectId.Null;
            }
            catch { }

            string encodedNew = NormalizeCadSymbolsForStyle(tr, cellStyleId, old, newTextOp ?? string.Empty);
            string formattedNew = encodedNew.Replace("\r\n", "\\P").Replace("\n", "\\P");

            if (!string.IsNullOrEmpty(oldTextOp))
            {
                if (old.Contains(oldTextOp, StringComparison.OrdinalIgnoreCase))
                {
                    return old.Replace(oldTextOp, formattedNew, StringComparison.OrdinalIgnoreCase);
                }
                string escOld = ToShxEscapes(oldTextOp);
                if (old.Contains(escOld, StringComparison.OrdinalIgnoreCase))
                {
                    return old.Replace(escOld, formattedNew, StringComparison.OrdinalIgnoreCase);
                }

                string plain = string.Empty;
                try { plain = tbl.Cells[r, c].GetTextString(FormatOption.IgnoreMtextFormat) ?? string.Empty; } catch { }
                if (!string.IsNullOrEmpty(plain))
                {
                    string decPlain = DecodeShxEscapes(plain);
                    string decOldOp = DecodeShxEscapes(oldTextOp);
                    if (decPlain.Contains(decOldOp, StringComparison.OrdinalIgnoreCase))
                    {
                        string repPlain = System.Text.RegularExpressions.Regex.Replace(
                            decPlain,
                            System.Text.RegularExpressions.Regex.Escape(decOldOp),
                            (newTextOp ?? string.Empty).Replace("$", "$$"),
                            System.Text.RegularExpressions.RegexOptions.IgnoreCase);
                        string repEncoded = NormalizeCadSymbolsForStyle(tr, cellStyleId, old, repPlain)
                            .Replace("\r\n", "\\P").Replace("\n", "\\P");
                        return ReplacePreservingOuterMTextWrapper(old, repEncoded);
                    }
                }
            }

            return ReplacePreservingOuterMTextWrapper(old, formattedNew);
        }
    }
}
