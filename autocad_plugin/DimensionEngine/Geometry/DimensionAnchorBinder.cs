using System;
using System.Collections.Generic;
using System.Globalization;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    public enum AnchorTargetKind
    {
        None = 0,
        LineParam = 1,
        CircleCenter = 2,
        CircleBoundaryAngle = 3,
        ArcCenter = 4,
        ArcStart = 5,
        ArcEnd = 6,
        ArcBoundaryAngle = 7,
        PolylineVertex = 8,
        PolylineSegmentParam = 9,
        BlockPosition = 10
    }

    public class PointAnchorBinding
    {
        public ObjectId TargetEntityId { get; set; } = ObjectId.Null;
        public ObjectId ParentBlockId { get; set; } = ObjectId.Null;
        public AnchorTargetKind Kind { get; set; } = AnchorTargetKind.None;
        public int VertexIndex { get; set; } = -1;
        public double ParamT { get; set; }
        public double AngleRad { get; set; }
        public Vector3d ResidualOffset { get; set; } = new Vector3d(0, 0, 0);
        public Point3d OriginalPoint { get; set; }
        public bool IsBound => TargetEntityId != ObjectId.Null && Kind != AnchorTargetKind.None;
    }

    public class DimensionAnchorBinding
    {
        public ObjectId DimensionId { get; set; } = ObjectId.Null;
        public string DimensionHandle { get; set; } = string.Empty;
        public PointAnchorBinding Anchor1 { get; set; } = new();
        public PointAnchorBinding Anchor2 { get; set; } = new();
        public PointAnchorBinding Anchor3 { get; set; } = new();
        public PointAnchorBinding Anchor4 { get; set; } = new();
        public PointAnchorBinding CenterAnchor { get; set; } = new();
        public PointAnchorBinding LineOrArcAnchor { get; set; } = new();
        public Point3d OriginalP1 { get; set; }
        public Point3d OriginalP2 { get; set; }
        public Point3d OriginalP3 { get; set; }
        public Point3d OriginalP4 { get; set; }
        public Point3d OriginalDimLineOrArcPoint { get; set; }
        public Point3d OriginalCenterPoint { get; set; }
        public Point3d OriginalTextPosition { get; set; }
        public bool HadCustomTextPosition { get; set; }
        public double OriginalMeasurement { get; set; }
    }

    public class ReboundDimensionInfo
    {
        public string Handle { get; set; } = string.Empty;
        public string DimensionType { get; set; } = string.Empty;
        public double OldMeasurement { get; set; }
        public double NewMeasurement { get; set; }
    }

    /// <summary>
    /// Neo chặt chân đường gióng (XLine1, XLine2, CenterPoint, ChordPoint) của mọi Dimension
    /// vào đỉnh / cạnh / tâm / cung hình học trước khi biến đổi, và tự động tính lại
    /// tọa độ chân gióng + vẽ lại Anonymous Block (*D...) sau khi hình học đã thay đổi.
    /// </summary>
    public static class DimensionAnchorBinder
    {
        public static List<DimensionAnchorBinding> CaptureBindings(
            Transaction tr,
            IEnumerable<Dimension> scopeDims,
            IEnumerable<Entity> scopeEntities,
            double snapTolerance = 2.5,
            BlockTableRecord? msp = null)
        {
            var bindings = new List<DimensionAnchorBinding>();
            var geomList = new List<Entity>();
            var seenGeom = new HashSet<ObjectId>();
            var boundsCache = new Dictionary<ObjectId, Extents3d>();
            foreach (var ent in scopeEntities)
            {
                if (ent != null && !ent.IsErased && ent is not Dimension && seenGeom.Add(ent.ObjectId))
                {
                    geomList.Add(ent);
                    try
                    {
                        if (ent.Bounds != null)
                        {
                            boundsCache[ent.ObjectId] = ent.GeometricExtents;
                        }
                    }
                    catch
                    {
                    }
                }
            }

            if (geomList.Count == 0) return bindings;

            List<Entity>? stationaryGeom = null;
            Dictionary<ObjectId, Extents3d>? stationaryBounds = null;
            void EnsureStationaryGeom()
            {
                if (stationaryGeom != null) return;
                stationaryGeom = new List<Entity>();
                stationaryBounds = new Dictionary<ObjectId, Extents3d>();
                if (msp == null) return;
                foreach (ObjectId objId in msp)
                {
                    if (objId.IsErased || seenGeom.Contains(objId)) continue;
                    if (tr.GetObject(objId, OpenMode.ForRead) is Entity sEnt && !sEnt.IsErased &&
                        (sEnt is Curve || sEnt is BlockReference))
                    {
                        stationaryGeom.Add(sEnt);
                        try
                        {
                            if (sEnt.Bounds != null)
                                stationaryBounds[sEnt.ObjectId] = sEnt.GeometricExtents;
                        }
                        catch
                        {
                        }
                    }
                }
            }

            PointAnchorBinding BindWithStationaryGuard(Point3d pt, Vector3d axisVec, double effSnapTol, double effExtDist)
            {
                var anchor = FindBestPointAnchor(tr, pt, geomList, effSnapTol, boundsCache);
                if (msp != null && (!anchor.IsBound || anchor.ResidualOffset.Length > 0.15))
                {
                    EnsureStationaryGeom();
                    if (stationaryGeom != null && stationaryGeom.Count > 0)
                    {
                        double stTol = anchor.IsBound
                            ? Math.Min(effSnapTol, Math.Max(0.15, anchor.ResidualOffset.Length * 0.45))
                            : effSnapTol;
                        var stAnchor = FindBestPointAnchor(tr, pt, stationaryGeom, stTol, stationaryBounds);
                        // Khung tên là một block bao trùm cả tờ: chân gióng nào cũng "nằm trong" nó. Không được neo vào khung
                        // chỉ vì nằm trong khung bao, nếu không chân đứng yên còn cạnh chi tiết đã dời đi (145 thành 155).
                        // Chỉ nhường khi có cạnh chi tiết gióng ĐÚNG thẳng hàng ngay sát chân (hở vài mm), còn không thì giữ cách cũ.
                        if (!anchor.IsBound && stAnchor.IsBound && stAnchor.Kind == AnchorTargetKind.BlockPosition && stAnchor.ResidualOffset.Length > stTol)
                        {
                            var edge = FindCollinearExtensionAnchor(tr, pt, axisVec, geomList, Math.Min(effExtDist, 4.0 * effSnapTol));
                            if (edge.IsBound && edge.Kind == AnchorTargetKind.LineParam && Math.Abs(edge.ResidualOffset.DotProduct(axisVec)) <= 0.02)
                                return edge;
                        }
                        if (stAnchor.IsBound && (!anchor.IsBound || stAnchor.ResidualOffset.Length < anchor.ResidualOffset.Length * 0.5))
                            anchor = stAnchor;
                    }
                }
                if (!anchor.IsBound)
                    anchor = FindCollinearExtensionAnchor(tr, pt, axisVec, geomList, effExtDist);
                return anchor;
            }

            var seenDims = new HashSet<ObjectId>();
            foreach (var dim in scopeDims)
            {
                if (dim == null || dim.IsErased || !seenDims.Add(dim.ObjectId)) continue;

                var binding = new DimensionAnchorBinding
                {
                    DimensionId = dim.ObjectId,
                    DimensionHandle = dim.Handle.ToString(),
                    OriginalMeasurement = SafeGetMeasurement(dim),
                    OriginalTextPosition = dim.TextPosition,
                    HadCustomTextPosition = !dim.UsingDefaultTextPosition
                };

                double dimLfac = dim.Dimlfac > 1e-4 ? dim.Dimlfac : 1.0;
                double effSnapTol = snapTolerance / Math.Clamp(dimLfac, 0.05, 2.0);
                double effExtDist = 90.0 / Math.Clamp(dimLfac, 0.05, 2.0);

                if (dim is RotatedDimension rd)
                {
                    binding.OriginalP1 = rd.XLine1Point;
                    binding.OriginalP2 = rd.XLine2Point;
                    binding.OriginalDimLineOrArcPoint = rd.DimLinePoint;
                    Vector3d rdAxis = new Vector3d(Math.Cos(rd.Rotation), Math.Sin(rd.Rotation), 0);
                    binding.Anchor1 = BindWithStationaryGuard(rd.XLine1Point, rdAxis, effSnapTol, effExtDist);
                    binding.Anchor2 = BindWithStationaryGuard(rd.XLine2Point, rdAxis, effSnapTol, effExtDist);
                }
                else if (dim is AlignedDimension ad)
                {
                    binding.OriginalP1 = ad.XLine1Point;
                    binding.OriginalP2 = ad.XLine2Point;
                    binding.OriginalDimLineOrArcPoint = ad.DimLinePoint;
                    Vector3d adSpan = ad.XLine2Point - ad.XLine1Point;
                    Vector3d adAxis = adSpan.Length > 1e-4 ? adSpan.GetNormal() : Vector3d.XAxis;
                    binding.Anchor1 = BindWithStationaryGuard(ad.XLine1Point, adAxis, effSnapTol, effExtDist);
                    binding.Anchor2 = BindWithStationaryGuard(ad.XLine2Point, adAxis, effSnapTol, effExtDist);
                }
                else if (dim is ArcDimension arcd)
                {
                    binding.OriginalP1 = arcd.XLine1Point;
                    binding.OriginalP2 = arcd.XLine2Point;
                    binding.OriginalCenterPoint = arcd.CenterPoint;
                    binding.OriginalDimLineOrArcPoint = arcd.ArcPoint;
                    binding.Anchor1 = FindBestPointAnchor(tr, arcd.XLine1Point, geomList, effSnapTol, boundsCache);
                    binding.Anchor2 = FindBestPointAnchor(tr, arcd.XLine2Point, geomList, effSnapTol, boundsCache);
                    binding.CenterAnchor = FindBestPointAnchor(tr, arcd.CenterPoint, geomList, effSnapTol, boundsCache);
                    binding.LineOrArcAnchor = FindBestPointAnchor(tr, arcd.ArcPoint, geomList, effSnapTol * 2.0, boundsCache);
                }
                else if (dim is RadialDimension radd)
                {
                    binding.OriginalCenterPoint = radd.Center;
                    binding.OriginalP1 = radd.ChordPoint;
                    binding.CenterAnchor = FindBestPointAnchor(tr, radd.Center, geomList, effSnapTol, boundsCache);
                    binding.Anchor1 = FindBestPointAnchor(tr, radd.ChordPoint, geomList, effSnapTol, boundsCache);
                }
                else if (dim is DiametricDimension dd)
                {
                    binding.OriginalP1 = dd.ChordPoint;
                    binding.OriginalP2 = dd.FarChordPoint;
                    binding.Anchor1 = FindBestPointAnchor(tr, dd.ChordPoint, geomList, effSnapTol, boundsCache);
                    binding.Anchor2 = FindBestPointAnchor(tr, dd.FarChordPoint, geomList, effSnapTol, boundsCache);
                }
                else if (dim is LineAngularDimension2 lad)
                {
                    binding.OriginalP1 = lad.XLine1Start;
                    binding.OriginalP2 = lad.XLine1End;
                    binding.OriginalP3 = lad.XLine2Start;
                    binding.OriginalP4 = lad.XLine2End;
                    binding.OriginalDimLineOrArcPoint = lad.ArcPoint;
                    binding.Anchor1 = FindBestPointAnchor(tr, lad.XLine1Start, geomList, effSnapTol, boundsCache);
                    binding.Anchor2 = FindBestPointAnchor(tr, lad.XLine1End, geomList, effSnapTol, boundsCache);
                    binding.Anchor3 = FindBestPointAnchor(tr, lad.XLine2Start, geomList, effSnapTol, boundsCache);
                    binding.Anchor4 = FindBestPointAnchor(tr, lad.XLine2End, geomList, effSnapTol, boundsCache);
                }
                else if (dim is Point3AngularDimension p3ad)
                {
                    binding.OriginalCenterPoint = p3ad.CenterPoint;
                    binding.OriginalP1 = p3ad.XLine1Point;
                    binding.OriginalP2 = p3ad.XLine2Point;
                    binding.OriginalDimLineOrArcPoint = p3ad.ArcPoint;
                    binding.CenterAnchor = FindBestPointAnchor(tr, p3ad.CenterPoint, geomList, effSnapTol, boundsCache);
                    binding.Anchor1 = FindBestPointAnchor(tr, p3ad.XLine1Point, geomList, effSnapTol, boundsCache);
                    binding.Anchor2 = FindBestPointAnchor(tr, p3ad.XLine2Point, geomList, effSnapTol, boundsCache);
                }
                else
                {
                    continue;
                }

                if (binding.Anchor1.IsBound || binding.Anchor2.IsBound || binding.Anchor3.IsBound || binding.Anchor4.IsBound || binding.CenterAnchor.IsBound)
                {
                    bindings.Add(binding);
                }
            }

            return bindings;
        }

        public static List<string> RebindAndRecomputeDimensions(
            Database db,
            Transaction tr,
            IEnumerable<DimensionAnchorBinding> bindings,
            List<ReboundDimensionInfo>? detailsOut = null)
        {
            var reboundHandles = new List<string>();
            if (bindings == null) return reboundHandles;

            foreach (var b in bindings)
            {
                if (b.DimensionId == ObjectId.Null || b.DimensionId.IsErased) continue;
                if (tr.GetObject(b.DimensionId, OpenMode.ForWrite) is not Dimension dim || dim.IsErased) continue;

                double oldMeas = b.OriginalMeasurement;
                bool changed = false;

                if (dim is RotatedDimension rd)
                {
                    // chân không bám vào hình nào: giữ vị trí hiện tại (bộ giải có thể đã dời nó có chủ đích), không trả về chỗ cũ
                    Point3d newP1 = EvaluateAnchor(tr, b.Anchor1, rd.XLine1Point);
                    Point3d newP2 = EvaluateAnchor(tr, b.Anchor2, rd.XLine2Point);
                    Vector3d dimAxis = new Vector3d(Math.Cos(rd.Rotation), Math.Sin(rd.Rotation), 0);
                    Vector3d dimNorm = new Vector3d(-Math.Sin(rd.Rotation), Math.Cos(rd.Rotation), 0);

                    if (b.OriginalMeasurement < 0.5)
                    {
                        newP2 = b.OriginalP2 + (newP1 - b.OriginalP1);
                    }
                    else
                    {
                        bool p1Pin = b.Anchor1.Kind == AnchorTargetKind.CircleCenter || b.Anchor1.Kind == AnchorTargetKind.ArcCenter;
                        bool p2Pin = b.Anchor2.Kind == AnchorTargetKind.CircleCenter || b.Anchor2.Kind == AnchorTargetKind.ArcCenter;
                        double origPerp = Math.Abs((b.OriginalP2 - b.OriginalP1).DotProduct(dimNorm));
                        if (origPerp < 0.15)
                        {
                            double newPerpSkew = (newP2 - newP1).DotProduct(dimNorm);
                            if (Math.Abs(newPerpSkew) > 0.01)
                            {
                                if (p2Pin && !p1Pin)
                                    newP1 += dimNorm * newPerpSkew;
                                else
                                    newP2 -= dimNorm * newPerpSkew;
                            }
                        }
                        if (Math.Abs(b.OriginalP2.X - b.OriginalP1.X) < 0.1 && Math.Abs(b.OriginalP2.Y - b.OriginalP1.Y) > 1.0)
                        {
                            if (p2Pin && !p1Pin)
                                newP1 = new Point3d(newP2.X, newP1.Y, newP1.Z);
                            else
                                newP2 = new Point3d(newP1.X, newP2.Y, newP2.Z);
                        }
                        else if (Math.Abs(b.OriginalP2.Y - b.OriginalP1.Y) < 0.1 && Math.Abs(b.OriginalP2.X - b.OriginalP1.X) > 1.0)
                        {
                            if (p2Pin && !p1Pin)
                                newP1 = new Point3d(newP1.X, newP2.Y, newP1.Z);
                            else
                                newP2 = new Point3d(newP2.X, newP1.Y, newP2.Z);
                        }
                    }

                    if (newP1.DistanceTo(rd.XLine1Point) > 1e-4 || newP2.DistanceTo(rd.XLine2Point) > 1e-4)
                    {
                        DetachDimAssocReactors(tr, rd);
                        Point3d oldMid = b.OriginalP1 + ((b.OriginalP2 - b.OriginalP1) * 0.5);
                        Point3d newMid = newP1 + ((newP2 - newP1) * 0.5);
                        double perpOffset = (b.OriginalDimLineOrArcPoint - oldMid).DotProduct(dimNorm);
                        double projAlongAxis = (b.OriginalDimLineOrArcPoint - oldMid).DotProduct(dimAxis);

                        // Giữ nguyên khoảng lệch pháp tuyến DimLinePoint tương ứng với newMid (newMid đã chứa trung bình dịch chuyển của p1, p2)
                        Vector3d perpExpand = new Vector3d(0, 0, 0);
                        if (Math.Abs(perpOffset) > 1e-3)
                        {
                            // Kiểm tra trường hợp đối tượng nở vuông góc với phương Dim (vd vành tròn tăng bán kính)
                            double halfSpanOld = Math.Abs((b.OriginalP2 - b.OriginalP1).DotProduct(dimAxis)) * 0.5;
                            double halfSpanNew = Math.Abs((newP2 - newP1).DotProduct(dimAxis)) * 0.5;
                            double dSpanHalf = halfSpanNew - halfSpanOld;
                            if (Math.Abs(dSpanHalf) > 1e-2 &&
                                Math.Abs(perpOffset) >= halfSpanOld * 0.88 &&
                                Math.Abs(perpOffset) <= halfSpanOld * 1.35 &&
                                Math.Abs(dSpanHalf) <= Math.Abs(perpOffset) * 0.6)
                            {
                                double signSide = perpOffset >= 0 ? 1.0 : -1.0;
                                double minSafeClear = Math.Abs(perpOffset);
                                if (dSpanHalf > 0) minSafeClear += dSpanHalf;
                                perpOffset = signSide * minSafeClear;
                            }
                        }

                        rd.XLine1Point = newP1;
                        rd.XLine2Point = newP2;
                        rd.DimLinePoint = newMid + (dimAxis * projAlongAxis) + (dimNorm * perpOffset) + perpExpand;

                        AdjustTextPositionCleanly(rd, b.OriginalP1, b.OriginalP2, newP1, newP2, dimAxis, dimNorm, b.OriginalDimLineOrArcPoint, rd.DimLinePoint);
                        changed = true;
                    }
                }
                else if (dim is AlignedDimension ad)
                {
                    Point3d newP1 = EvaluateAnchor(tr, b.Anchor1, ad.XLine1Point);
                    Point3d newP2 = EvaluateAnchor(tr, b.Anchor2, ad.XLine2Point);
                    if (b.OriginalMeasurement < 0.5 && b.OriginalP1.DistanceTo(b.OriginalP2) < 0.5)
                    {
                        newP2 = b.OriginalP2 + (newP1 - b.OriginalP1);
                    }
                    else if (Math.Abs(b.OriginalP2.X - b.OriginalP1.X) < 0.1 && Math.Abs(b.OriginalP2.Y - b.OriginalP1.Y) > 1.0)
                    {
                        newP2 = new Point3d(newP1.X, newP2.Y, newP2.Z);
                    }
                    else if (Math.Abs(b.OriginalP2.Y - b.OriginalP1.Y) < 0.1 && Math.Abs(b.OriginalP2.X - b.OriginalP1.X) > 1.0)
                    {
                        newP2 = new Point3d(newP2.X, newP1.Y, newP2.Z);
                    }

                    if (newP1.DistanceTo(ad.XLine1Point) > 1e-4 || newP2.DistanceTo(ad.XLine2Point) > 1e-4)
                    {
                        DetachDimAssocReactors(tr, ad);
                        Vector3d oldChord = b.OriginalP2 - b.OriginalP1;
                        Vector3d newChord = newP2 - newP1;
                        Point3d oldMid = b.OriginalP1 + (oldChord * 0.5);
                        Point3d newMid = newP1 + (newChord * 0.5);

                        if (oldChord.Length > 1e-4 && newChord.Length > 1e-4)
                        {
                            Vector3d oldDir = oldChord.GetNormal();
                            Vector3d oldNorm = new Vector3d(-oldDir.Y, oldDir.X, 0);
                            double perpDist = (b.OriginalDimLineOrArcPoint - oldMid).DotProduct(oldNorm);

                            Vector3d newDir = newChord.GetNormal();
                            Vector3d newNorm = new Vector3d(-newDir.Y, newDir.X, 0);
                            ad.XLine1Point = newP1;
                            ad.XLine2Point = newP2;
                            ad.DimLinePoint = newMid + (newNorm * perpDist);
                            AdjustTextPositionCleanly(ad, b.OriginalP1, b.OriginalP2, newP1, newP2, newDir, newNorm, b.OriginalDimLineOrArcPoint, ad.DimLinePoint);
                        }
                        else
                        {
                            Vector3d avgShift = ((newP1 - b.OriginalP1) + (newP2 - b.OriginalP2)) * 0.5;
                            ad.XLine1Point = newP1;
                            ad.XLine2Point = newP2;
                            ad.DimLinePoint = b.OriginalDimLineOrArcPoint + avgShift;
                        }
                        changed = true;
                    }
                }
                else if (dim is ArcDimension arcd)
                {
                    Point3d newP1 = EvaluateAnchor(tr, b.Anchor1, b.OriginalP1);
                    Point3d newP2 = EvaluateAnchor(tr, b.Anchor2, b.OriginalP2);
                    Point3d newCenter = b.CenterAnchor.IsBound
                        ? EvaluateAnchor(tr, b.CenterAnchor, b.OriginalCenterPoint)
                        : b.OriginalCenterPoint;

                    if (newP1.DistanceTo(arcd.XLine1Point) > 1e-4 ||
                        newP2.DistanceTo(arcd.XLine2Point) > 1e-4 ||
                        newCenter.DistanceTo(arcd.CenterPoint) > 1e-4)
                    {
                        double oldR = b.OriginalDimLineOrArcPoint.DistanceTo(b.OriginalCenterPoint);
                        double oldSpanR = Math.Max(1.0, b.OriginalP1.DistanceTo(b.OriginalCenterPoint));
                        double newSpanR = Math.Max(1.0, newP1.DistanceTo(newCenter));
                        double dR = newSpanR - oldSpanR;

                        Vector3d oldArcRay = b.OriginalDimLineOrArcPoint - b.OriginalCenterPoint;
                        double newArcR = Math.Max(1.0, oldR + dR);
                        Point3d newArcPt = oldArcRay.Length > 1e-4
                            ? newCenter + (oldArcRay.GetNormal() * newArcR)
                            : b.OriginalDimLineOrArcPoint;

                        arcd.CenterPoint = newCenter;
                        arcd.XLine1Point = newP1;
                        arcd.XLine2Point = newP2;
                        arcd.ArcPoint = newArcPt;
                        arcd.UsingDefaultTextPosition = true;
                        changed = true;
                    }
                }
                else if (dim is RadialDimension radd)
                {
                    double origRadius = b.OriginalP1.DistanceTo(b.OriginalCenterPoint);
                    bool sameCurve = b.CenterAnchor.IsBound && b.Anchor1.IsBound &&
                                     b.CenterAnchor.TargetEntityId == b.Anchor1.TargetEntityId;

                    Point3d newCenter = b.CenterAnchor.IsBound
                        ? EvaluateAnchor(tr, b.CenterAnchor, b.OriginalCenterPoint)
                        : b.OriginalCenterPoint;
                    Point3d newChord = b.Anchor1.IsBound
                        ? EvaluateAnchor(tr, b.Anchor1, b.OriginalP1)
                        : b.OriginalP1;

                    if (sameCurve)
                    {
                        if (newCenter.DistanceTo(radd.Center) > 1e-4 || newChord.DistanceTo(radd.ChordPoint) > 1e-4)
                        {
                            DetachDimAssocReactors(tr, radd);
                            Vector3d shift = newCenter - b.OriginalCenterPoint;
                            radd.Center = newCenter;
                            radd.ChordPoint = newChord;
                            if (b.HadCustomTextPosition || b.OriginalTextPosition.DistanceTo(b.OriginalCenterPoint) > origRadius + 3.0)
                            {
                                radd.TextPosition = b.OriginalTextPosition + shift;
                                radd.UsingDefaultTextPosition = false;
                            }
                            changed = true;
                        }
                    }
                    else if (b.CenterAnchor.IsBound && !b.Anchor1.IsBound)
                    {
                        Vector3d shift = newCenter - b.OriginalCenterPoint;
                        if (shift.Length > 1e-4)
                        {
                            DetachDimAssocReactors(tr, radd);
                            radd.Center = newCenter;
                            radd.ChordPoint = b.OriginalP1 + shift;
                            if (b.HadCustomTextPosition || b.OriginalTextPosition.DistanceTo(b.OriginalCenterPoint) > origRadius + 3.0)
                            {
                                radd.TextPosition = b.OriginalTextPosition + shift;
                                radd.UsingDefaultTextPosition = false;
                            }
                            changed = true;
                        }
                    }
                    else if (b.Anchor1.IsBound && Math.Abs(newChord.DistanceTo(newCenter) - origRadius) <= 0.25)
                    {
                        if (newCenter.DistanceTo(radd.Center) > 1e-4 || newChord.DistanceTo(radd.ChordPoint) > 1e-4)
                        {
                            DetachDimAssocReactors(tr, radd);
                            Vector3d shift = newCenter - b.OriginalCenterPoint;
                            radd.Center = newCenter;
                            radd.ChordPoint = newChord;
                            if (b.HadCustomTextPosition || b.OriginalTextPosition.DistanceTo(b.OriginalCenterPoint) > origRadius + 3.0)
                            {
                                radd.TextPosition = b.OriginalTextPosition + shift;
                                radd.UsingDefaultTextPosition = false;
                            }
                            changed = true;
                        }
                    }
                }
                else if (dim is DiametricDimension dd)
                {
                    Point3d newP1 = b.Anchor1.IsBound ? EvaluateAnchor(tr, b.Anchor1, b.OriginalP1) : b.OriginalP1;
                    Point3d newP2 = b.Anchor2.IsBound ? EvaluateAnchor(tr, b.Anchor2, b.OriginalP2) : b.OriginalP2;
                    Point3d origMidChord = b.OriginalP1 + ((b.OriginalP2 - b.OriginalP1) * 0.5);
                    bool keepCalloutText = b.HadCustomTextPosition ||
                                           b.OriginalTextPosition.DistanceTo(origMidChord) > Math.Max(b.OriginalMeasurement * 0.8 + 3.0, 6.0);
                    bool sameCurve = b.Anchor1.IsBound && b.Anchor2.IsBound &&
                                     b.Anchor1.TargetEntityId == b.Anchor2.TargetEntityId;

                    if (sameCurve && (newP1.DistanceTo(dd.ChordPoint) > 1e-4 || newP2.DistanceTo(dd.FarChordPoint) > 1e-4))
                    {
                        DetachDimAssocReactors(tr, dd);
                        dd.ChordPoint = newP1;
                        dd.FarChordPoint = newP2;
                        if (keepCalloutText)
                        {
                            Vector3d holeShift = ((newP1 - b.OriginalP1) + (newP2 - b.OriginalP2)) * 0.5;
                            dd.TextPosition = b.OriginalTextPosition + holeShift;
                            dd.UsingDefaultTextPosition = false;
                        }
                        else
                        {
                            dd.UsingDefaultTextPosition = true;
                        }
                        changed = true;
                    }
                    else if ((b.Anchor1.IsBound || b.Anchor2.IsBound) &&
                             Math.Abs(newP1.DistanceTo(newP2) - b.OriginalMeasurement) <= 0.25)
                    {
                        Vector3d shift = b.Anchor1.IsBound ? (newP1 - b.OriginalP1) : (newP2 - b.OriginalP2);
                        if (shift.Length > 1e-4)
                        {
                            DetachDimAssocReactors(tr, dd);
                            dd.ChordPoint = b.OriginalP1 + shift;
                            dd.FarChordPoint = b.OriginalP2 + shift;
                            if (keepCalloutText)
                            {
                                dd.TextPosition = b.OriginalTextPosition + shift;
                                dd.UsingDefaultTextPosition = false;
                            }
                            changed = true;
                        }
                    }
                }
                else if (dim is LineAngularDimension2 lad)
                {
                    static bool IsRigidAngleAnchor(PointAnchorBinding a) =>
                        a.IsBound && a.Kind != AnchorTargetKind.ArcBoundaryAngle && a.Kind != AnchorTargetKind.CircleBoundaryAngle;

                    static bool TryLineIntersect2D(Point3d a1, Point3d a2, Point3d b1, Point3d b2, out Point3d ix)
                    {
                        double dx1 = a2.X - a1.X, dy1 = a2.Y - a1.Y;
                        double dx2 = b2.X - b1.X, dy2 = b2.Y - b1.Y;
                        double det = dx1 * dy2 - dy1 * dx2;
                        if (Math.Abs(det) < 1e-6) { ix = Point3d.Origin; return false; }
                        double t = ((b1.X - a1.X) * dy2 - (b1.Y - a1.Y) * dx2) / det;
                        ix = new Point3d(a1.X + t * dx1, a1.Y + t * dy1, (a1.Z + b1.Z) * 0.5);
                        return true;
                    }

                    bool b1 = IsRigidAngleAnchor(b.Anchor1);
                    bool b2 = IsRigidAngleAnchor(b.Anchor2);
                    bool b3 = IsRigidAngleAnchor(b.Anchor3);
                    bool b4 = IsRigidAngleAnchor(b.Anchor4);

                    Point3d newP1 = b1 ? EvaluateAnchor(tr, b.Anchor1, b.OriginalP1) : b.OriginalP1;
                    Point3d newP2 = b2 ? EvaluateAnchor(tr, b.Anchor2, b.OriginalP2) : b.OriginalP2;
                    Point3d newP3 = b3 ? EvaluateAnchor(tr, b.Anchor3, b.OriginalP3) : b.OriginalP3;
                    Point3d newP4 = b4 ? EvaluateAnchor(tr, b.Anchor4, b.OriginalP4) : b.OriginalP4;

                    if (b1 && !b2) newP2 = b.OriginalP2 + (newP1 - b.OriginalP1);
                    else if (!b1 && b2) newP1 = b.OriginalP1 + (newP2 - b.OriginalP2);

                    if (b3 && !b4) newP4 = b.OriginalP4 + (newP3 - b.OriginalP3);
                    else if (!b3 && b4) newP3 = b.OriginalP3 + (newP4 - b.OriginalP4);

                    bool arm1Bound = b1 || b2;
                    bool arm2Bound = b3 || b4;
                    Vector3d arm1Shift = ((newP1 - b.OriginalP1) + (newP2 - b.OriginalP2)) * 0.5;
                    Vector3d arm2Shift = ((newP3 - b.OriginalP3) + (newP4 - b.OriginalP4)) * 0.5;

                    if (arm1Bound && !arm2Bound)
                    {
                        newP3 = b.OriginalP3 + arm1Shift;
                        newP4 = b.OriginalP4 + arm1Shift;
                        arm2Shift = arm1Shift;
                    }
                    else if (!arm1Bound && arm2Bound)
                    {
                        newP1 = b.OriginalP1 + arm2Shift;
                        newP2 = b.OriginalP2 + arm2Shift;
                        arm1Shift = arm2Shift;
                    }

                    Vector3d origD1 = b.OriginalP2 - b.OriginalP1;
                    Vector3d origD2 = b.OriginalP4 - b.OriginalP3;
                    Vector3d newD1 = newP2 - newP1;
                    Vector3d newD2 = newP4 - newP3;
                    bool angleDistorted =
                        (origD1.Length > 1e-4 && (newD1.Length < 1e-4 || origD1.GetAngleTo(newD1) > 0.015)) ||
                        (origD2.Length > 1e-4 && (newD2.Length < 1e-4 || origD2.GetAngleTo(newD2) > 0.015));

                    Vector3d vertexShift = (arm1Shift + arm2Shift) * 0.5;
                    if (angleDistorted)
                    {
                        // Nếu hai đầu mút lệch nhịp qua vết cắt -> dịch chuyển tịnh tiến cứng theo góc không bị xoay, giữ nguyên 90°/270°
                        bool d1Clean = origD1.Length > 1e-4 && newD1.Length > 1e-4 && origD1.GetAngleTo(newD1) <= 0.015;
                        bool d2Clean = origD2.Length > 1e-4 && newD2.Length > 1e-4 && origD2.GetAngleTo(newD2) <= 0.015;
                        Vector3d rigidShift = d1Clean ? arm1Shift : (d2Clean ? arm2Shift : (b1 ? (newP1 - b.OriginalP1) : (b3 ? (newP3 - b.OriginalP3) : new Vector3d(0, 0, 0))));
                        newP1 = b.OriginalP1 + rigidShift;
                        newP2 = b.OriginalP2 + rigidShift;
                        newP3 = b.OriginalP3 + rigidShift;
                        newP4 = b.OriginalP4 + rigidShift;
                        vertexShift = rigidShift;
                    }
                    else if (TryLineIntersect2D(b.OriginalP1, b.OriginalP2, b.OriginalP3, b.OriginalP4, out Point3d origV) &&
                             TryLineIntersect2D(newP1, newP2, newP3, newP4, out Point3d newV))
                    {
                        vertexShift = newV - origV;
                    }

                    if (newP1.DistanceTo(lad.XLine1Start) > 1e-4 ||
                        newP2.DistanceTo(lad.XLine1End) > 1e-4 ||
                        newP3.DistanceTo(lad.XLine2Start) > 1e-4 ||
                        newP4.DistanceTo(lad.XLine2End) > 1e-4 ||
                        (b.OriginalDimLineOrArcPoint + vertexShift).DistanceTo(lad.ArcPoint) > 1e-4)
                    {
                        lad.XLine1Start = newP1;
                        lad.XLine1End = newP2;
                        lad.XLine2Start = newP3;
                        lad.XLine2End = newP4;
                        lad.ArcPoint = b.OriginalDimLineOrArcPoint + vertexShift;
                        if (b.HadCustomTextPosition)
                        {
                            lad.TextPosition = b.OriginalTextPosition + vertexShift;
                        }
                        else
                        {
                            lad.UsingDefaultTextPosition = true;
                        }
                        changed = true;
                    }
                }
                else if (dim is Point3AngularDimension p3ad)
                {
                    Point3d newCenter = b.CenterAnchor.IsBound ? EvaluateAnchor(tr, b.CenterAnchor, b.OriginalCenterPoint) : b.OriginalCenterPoint;
                    Point3d newP1 = EvaluateAnchor(tr, b.Anchor1, b.OriginalP1);
                    Point3d newP2 = EvaluateAnchor(tr, b.Anchor2, b.OriginalP2);

                    if (b.CenterAnchor.IsBound)
                    {
                        Vector3d cShift = newCenter - b.OriginalCenterPoint;
                        if (!b.Anchor1.IsBound) newP1 = b.OriginalP1 + cShift;
                        if (!b.Anchor2.IsBound) newP2 = b.OriginalP2 + cShift;
                    }
                    else
                    {
                        Vector3d armAvg = ((newP1 - b.OriginalP1) + (newP2 - b.OriginalP2)) * 0.5;
                        newCenter = b.OriginalCenterPoint + armAvg;
                        if (!b.Anchor1.IsBound) newP1 = b.OriginalP1 + armAvg;
                        if (!b.Anchor2.IsBound) newP2 = b.OriginalP2 + armAvg;
                    }

                    Vector3d o1 = b.OriginalP1 - b.OriginalCenterPoint;
                    Vector3d o2 = b.OriginalP2 - b.OriginalCenterPoint;
                    Vector3d n1 = newP1 - newCenter;
                    Vector3d n2 = newP2 - newCenter;
                    if ((o1.Length > 1e-4 && (n1.Length < 1e-4 || o1.GetAngleTo(n1) > 0.015)) ||
                        (o2.Length > 1e-4 && (n2.Length < 1e-4 || o2.GetAngleTo(n2) > 0.015)))
                    {
                        Vector3d cShift = newCenter - b.OriginalCenterPoint;
                        newP1 = b.OriginalP1 + cShift;
                        newP2 = b.OriginalP2 + cShift;
                    }

                    Vector3d avgShift = newCenter - b.OriginalCenterPoint;
                    if (newCenter.DistanceTo(p3ad.CenterPoint) > 1e-4 ||
                        newP1.DistanceTo(p3ad.XLine1Point) > 1e-4 ||
                        newP2.DistanceTo(p3ad.XLine2Point) > 1e-4)
                    {
                        p3ad.CenterPoint = newCenter;
                        p3ad.XLine1Point = newP1;
                        p3ad.XLine2Point = newP2;
                        p3ad.ArcPoint = b.OriginalDimLineOrArcPoint + avgShift;
                        if (b.HadCustomTextPosition)
                        {
                            p3ad.TextPosition = b.OriginalTextPosition + avgShift;
                        }
                        else
                        {
                            p3ad.UsingDefaultTextPosition = true;
                        }
                        changed = true;
                    }
                }

                if (changed)
                {
                    SanitizeDimensionTextOverride(dim, oldMeas);
                    dim.RecordGraphicsModified(true);
                    dim.RecomputeDimensionBlock(true);

                    string h = dim.Handle.ToString();
                    reboundHandles.Add(h);
                    detailsOut?.Add(new ReboundDimensionInfo
                    {
                        Handle = h,
                        DimensionType = dim.GetType().Name,
                        OldMeasurement = oldMeas,
                        NewMeasurement = dim.Measurement
                    });
                }
            }

            return reboundHandles;
        }

        private static PointAnchorBinding FindCollinearExtensionAnchor(
            Transaction tr,
            Point3d pt,
            Vector3d dimAxis,
            List<Entity> entities,
            double maxExtensionDist)
        {
            var best = new PointAnchorBinding { OriginalPoint = pt };
            double bestScore = double.MaxValue;
            double ptAxis = pt.GetAsVector().DotProduct(dimAxis);
            Vector3d extNorm = new Vector3d(-dimAxis.Y, dimAxis.X, 0);
            double ptPerp = pt.GetAsVector().DotProduct(extNorm);

            void TryPoint(ObjectId entId, AnchorTargetKind kind, Point3d cand, double paramT = 0.0, int vIdx = -1, ObjectId parentBlkId = default)
            {
                double axisDiff = Math.Abs(cand.GetAsVector().DotProduct(dimAxis) - ptAxis);
                double perpDist = Math.Abs(cand.GetAsVector().DotProduct(extNorm) - ptPerp);
                if (axisDiff <= 1.2 && perpDist <= maxExtensionDist)
                {
                    double blockPenalty = parentBlkId != ObjectId.Null ? 0.05 : 0.0;
                    double score = (axisDiff * 10.0) + perpDist + blockPenalty;
                    if (score < bestScore)
                    {
                        bestScore = score;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = entId,
                            ParentBlockId = parentBlkId,
                            Kind = kind,
                            ParamT = paramT,
                            VertexIndex = vIdx,
                            ResidualOffset = pt - cand,
                            OriginalPoint = pt
                        };
                    }
                }
            }

            foreach (var ent in entities)
            {
                if (ent is Line l)
                {
                    TryPoint(ent.ObjectId, AnchorTargetKind.LineParam, l.StartPoint, 0.0);
                    TryPoint(ent.ObjectId, AnchorTargetKind.LineParam, l.EndPoint, 1.0);
                    Point3d mid = l.StartPoint + ((l.EndPoint - l.StartPoint) * 0.5);
                    TryPoint(ent.ObjectId, AnchorTargetKind.LineParam, mid, 0.5);
                }
                else if (ent is Circle c)
                {
                    TryPoint(ent.ObjectId, AnchorTargetKind.CircleCenter, c.Center);
                }
                else if (ent is Arc arcEnt)
                {
                    TryPoint(ent.ObjectId, AnchorTargetKind.ArcStart, arcEnt.StartPoint);
                    TryPoint(ent.ObjectId, AnchorTargetKind.ArcEnd, arcEnt.EndPoint);
                    TryPoint(ent.ObjectId, AnchorTargetKind.ArcCenter, arcEnt.Center);
                }
                else if (ent is Polyline pl)
                {
                    for (int i = 0; i < pl.NumberOfVertices; i++)
                    {
                        TryPoint(ent.ObjectId, AnchorTargetKind.PolylineVertex, pl.GetPoint3dAt(i), 0.0, i);
                        int next = (i + 1) % pl.NumberOfVertices;
                        if (next != 0 || pl.Closed)
                        {
                            Point3d a = pl.GetPoint3dAt(i);
                            Point3d b = pl.GetPoint3dAt(next);
                            Point3d segMid = a + ((b - a) * 0.5);
                            TryPoint(ent.ObjectId, AnchorTargetKind.PolylineSegmentParam, segMid, 0.5, i);
                        }
                    }
                }
                else if (ent is BlockReference blk && blk.Bounds != null &&
                         tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                         !btr.IsFromExternalReference)
                {
                    var bext = blk.GeometricExtents;
                    bool inBand = Math.Abs(dimAxis.X) >= Math.Abs(dimAxis.Y)
                        ? (pt.X >= bext.MinPoint.X - 5.0 && pt.X <= bext.MaxPoint.X + 5.0 &&
                           pt.Y >= bext.MinPoint.Y - maxExtensionDist - 5.0 && pt.Y <= bext.MaxPoint.Y + maxExtensionDist + 5.0)
                        : (pt.Y >= bext.MinPoint.Y - 5.0 && pt.Y <= bext.MaxPoint.Y + 5.0 &&
                           pt.X >= bext.MinPoint.X - maxExtensionDist - 5.0 && pt.X <= bext.MaxPoint.X + maxExtensionDist + 5.0);
                    if (!inBand) continue;

                    double scaleFactor = Math.Max(1e-3, Math.Abs(blk.ScaleFactors.X));
                    Matrix3d xf = blk.BlockTransform;
                    Point3d localPt = pt.TransformBy(xf.Inverse());
                    Vector3d localAxis = dimAxis.TransformBy(xf.Inverse());
                    if (localAxis.Length < 1e-6) continue;
                    localAxis = localAxis.GetNormal();

                    var subEntities = new List<Entity>();
                    foreach (ObjectId subId in btr)
                    {
                        if (tr.GetObject(subId, OpenMode.ForRead) is Entity sEnt && !sEnt.IsErased && sEnt is not Dimension && sEnt is not BlockReference)
                            subEntities.Add(sEnt);
                    }
                    if (subEntities.Count > 0)
                    {
                        var subAnchor = FindCollinearExtensionAnchor(tr, localPt, localAxis, subEntities, maxExtensionDist / scaleFactor);
                        if (subAnchor.IsBound)
                        {
                            Point3d worldCand = (localPt - subAnchor.ResidualOffset).TransformBy(xf);
                            double axisDiff = Math.Abs(worldCand.GetAsVector().DotProduct(dimAxis) - ptAxis);
                            double perpDist = Math.Abs(worldCand.GetAsVector().DotProduct(extNorm) - ptPerp);
                            double subScore = (axisDiff * 10.0) + perpDist + 0.05;
                            if (axisDiff <= 1.2 && perpDist <= maxExtensionDist && subScore < bestScore)
                            {
                                bestScore = subScore;
                                subAnchor.ParentBlockId = blk.ObjectId;
                                best = subAnchor;
                            }
                        }
                    }
                }
            }

            return best;
        }

        private static PointAnchorBinding FindBestPointAnchor(
            Transaction tr,
            Point3d pt,
            List<Entity> entities,
            double tolerance,
            Dictionary<ObjectId, Extents3d>? boundsCache = null)
        {
            var best = new PointAnchorBinding { OriginalPoint = pt };
            double bestScore = double.MaxValue;
            double pad = tolerance + 5.0;

            foreach (var ent in entities)
            {
                if (boundsCache != null && boundsCache.TryGetValue(ent.ObjectId, out var eb))
                {
                    if (pt.X < eb.MinPoint.X - pad || pt.X > eb.MaxPoint.X + pad ||
                        pt.Y < eb.MinPoint.Y - pad || pt.Y > eb.MaxPoint.Y + pad)
                    {
                        continue;
                    }
                }
                if (ent is Line line)
                {
                    double dStart = pt.DistanceTo(line.StartPoint);
                    double dEnd = pt.DistanceTo(line.EndPoint);
                    if (dStart <= tolerance && dStart < bestScore)
                    {
                        bestScore = dStart;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.LineParam,
                            ParamT = 0.0,
                            ResidualOffset = pt - line.StartPoint,
                            OriginalPoint = pt
                        };
                    }
                    if (dEnd <= tolerance && dEnd < bestScore)
                    {
                        bestScore = dEnd;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.LineParam,
                            ParamT = 1.0,
                            ResidualOffset = pt - line.EndPoint,
                            OriginalPoint = pt
                        };
                    }

                    Vector3d seg = line.EndPoint - line.StartPoint;
                    double segLenSq = seg.DotProduct(seg);
                    if (segLenSq > 1e-6)
                    {
                        double t = Math.Clamp((pt - line.StartPoint).DotProduct(seg) / segLenSq, 0.0, 1.0);
                        Point3d closest = line.StartPoint + (seg * t);
                        double dSeg = pt.DistanceTo(closest);
                        // Ưu tiên nhẹ đầu mút so với giữa đoạn nếu khoảng cách tương đương
                        double penalized = dSeg + (t > 0.01 && t < 0.99 ? 0.35 : 0.0);
                        if (dSeg <= tolerance && penalized < bestScore)
                        {
                            bestScore = penalized;
                            double snappedT = t < 0.01 ? 0.0 : (t > 0.99 ? 1.0 : t);
                            Point3d snappedPt = line.StartPoint + (seg * snappedT);
                            best = new PointAnchorBinding
                            {
                                TargetEntityId = ent.ObjectId,
                                Kind = AnchorTargetKind.LineParam,
                                ParamT = snappedT,
                                ResidualOffset = pt - snappedPt,
                                OriginalPoint = pt
                            };
                        }
                    }
                }
                else if (ent is Circle circle)
                {
                    double dCen = pt.DistanceTo(circle.Center);
                    if (dCen <= tolerance)
                    {
                        // Ưu tiên cực cao cho tâm lỗ bu-lông / tâm vòng tròn
                        double score = dCen * 0.5;
                        if (score < bestScore)
                        {
                            bestScore = score;
                            best = new PointAnchorBinding
                            {
                                TargetEntityId = ent.ObjectId,
                                Kind = AnchorTargetKind.CircleCenter,
                                ResidualOffset = pt - circle.Center,
                                OriginalPoint = pt
                            };
                        }
                    }

                    double dEdge = Math.Abs(dCen - circle.Radius);
                    if (dEdge <= tolerance && dCen > 1e-4)
                    {
                        double score = dEdge + 0.1;
                        if (score < bestScore)
                        {
                            double ang = Math.Atan2(pt.Y - circle.Center.Y, pt.X - circle.Center.X);
                            Point3d edgePt = circle.Center + new Vector3d(Math.Cos(ang) * circle.Radius, Math.Sin(ang) * circle.Radius, 0);
                            bestScore = score;
                            best = new PointAnchorBinding
                            {
                                TargetEntityId = ent.ObjectId,
                                Kind = AnchorTargetKind.CircleBoundaryAngle,
                                AngleRad = ang,
                                ResidualOffset = pt - edgePt,
                                OriginalPoint = pt
                            };
                        }
                    }
                }
                else if (ent is Arc arc)
                {
                    double dCen = pt.DistanceTo(arc.Center);
                    if (dCen <= tolerance && (dCen * 0.5) < bestScore)
                    {
                        bestScore = dCen * 0.5;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.ArcCenter,
                            ResidualOffset = pt - arc.Center,
                            OriginalPoint = pt
                        };
                    }

                    double dStart = pt.DistanceTo(arc.StartPoint);
                    if (dStart <= tolerance && dStart < bestScore)
                    {
                        bestScore = dStart;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.ArcStart,
                            ResidualOffset = pt - arc.StartPoint,
                            OriginalPoint = pt
                        };
                    }

                    double dEnd = pt.DistanceTo(arc.EndPoint);
                    if (dEnd <= tolerance && dEnd < bestScore)
                    {
                        bestScore = dEnd;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.ArcEnd,
                            ResidualOffset = pt - arc.EndPoint,
                            OriginalPoint = pt
                        };
                    }

                    double dEdge = Math.Abs(dCen - arc.Radius);
                    if (dEdge <= tolerance && dCen > 1e-4 && (dEdge + 0.15) < bestScore)
                    {
                        double ang = Math.Atan2(pt.Y - arc.Center.Y, pt.X - arc.Center.X);
                        Point3d edgePt = arc.Center + new Vector3d(Math.Cos(ang) * arc.Radius, Math.Sin(ang) * arc.Radius, 0);
                        bestScore = dEdge + 0.15;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.ArcBoundaryAngle,
                            AngleRad = ang,
                            ResidualOffset = pt - edgePt,
                            OriginalPoint = pt
                        };
                    }
                }
                else if (ent is Polyline pl)
                {
                    for (int i = 0; i < pl.NumberOfVertices; i++)
                    {
                        Point3d vPt = pl.GetPoint3dAt(i);
                        double dv = pt.DistanceTo(vPt);
                        if (dv <= tolerance && dv < bestScore)
                        {
                            bestScore = dv;
                            best = new PointAnchorBinding
                            {
                                TargetEntityId = ent.ObjectId,
                                Kind = AnchorTargetKind.PolylineVertex,
                                VertexIndex = i,
                                ResidualOffset = pt - vPt,
                                OriginalPoint = pt
                            };
                        }
                    }

                    for (int i = 0; i < pl.NumberOfVertices; i++)
                    {
                        int next = (i + 1) % pl.NumberOfVertices;
                        if (next == 0 && !pl.Closed) continue;
                        Point3d a = pl.GetPoint3dAt(i);
                        Point3d c = pl.GetPoint3dAt(next);
                        Vector3d seg = c - a;
                        double segLenSq = seg.DotProduct(seg);
                        if (segLenSq > 1e-6)
                        {
                            double t = Math.Clamp((pt - a).DotProduct(seg) / segLenSq, 0.0, 1.0);
                            Point3d closest = a + (seg * t);
                            double ds = pt.DistanceTo(closest) + 0.35;
                            if (pt.DistanceTo(closest) <= tolerance && ds < bestScore)
                            {
                                bestScore = ds;
                                best = new PointAnchorBinding
                                {
                                    TargetEntityId = ent.ObjectId,
                                    Kind = AnchorTargetKind.PolylineSegmentParam,
                                    VertexIndex = i,
                                    ParamT = t,
                                    ResidualOffset = pt - closest,
                                    OriginalPoint = pt
                                };
                            }
                        }
                    }
                }
                else if (ent is BlockReference blk)
                {
                    if (blk.Bounds != null &&
                        tr.GetObject(blk.BlockTableRecord, OpenMode.ForRead) is BlockTableRecord btr &&
                        !btr.IsFromExternalReference)
                    {
                        var bext = blk.GeometricExtents;
                        if (pt.X >= bext.MinPoint.X - tolerance - 5.0 && pt.X <= bext.MaxPoint.X + tolerance + 5.0 &&
                            pt.Y >= bext.MinPoint.Y - tolerance - 5.0 && pt.Y <= bext.MaxPoint.Y + tolerance + 5.0)
                        {
                            double scaleFactor = Math.Max(1e-3, Math.Abs(blk.ScaleFactors.X));
                            Point3d localPt = pt.TransformBy(blk.BlockTransform.Inverse());
                            var subEntities = new List<Entity>();
                            foreach (ObjectId subId in btr)
                            {
                                if (tr.GetObject(subId, OpenMode.ForRead) is Entity sEnt && !sEnt.IsErased && sEnt is not Dimension && sEnt is not BlockReference)
                                    subEntities.Add(sEnt);
                            }
                            if (subEntities.Count > 0)
                            {
                                var subAnchor = FindBestPointAnchor(tr, localPt, subEntities, tolerance / scaleFactor);
                                if (subAnchor.IsBound)
                                {
                                    // Đánh dấu ưu tiên nhẹ nhỏ hơn nét trực tiếp ngoài ModelSpace cùng khoảng cách
                                    double subScore = localPt.DistanceTo(subAnchor.OriginalPoint) * scaleFactor + 0.05;
                                    if (subScore < bestScore)
                                    {
                                        bestScore = subScore;
                                        subAnchor.ParentBlockId = blk.ObjectId;
                                        best = subAnchor;
                                        continue;
                                    }
                                }
                            }
                        }
                    }

                    double db = pt.DistanceTo(blk.Position);
                    if (db <= tolerance && (db + 0.4) < bestScore)
                    {
                        bestScore = db + 0.4;
                        best = new PointAnchorBinding
                        {
                            TargetEntityId = ent.ObjectId,
                            Kind = AnchorTargetKind.BlockPosition,
                            ResidualOffset = pt - blk.Position,
                            OriginalPoint = pt
                        };
                    }
                    else if (blk.Bounds != null)
                    {
                        var bext = blk.GeometricExtents;
                        double dx = Math.Max(0.0, Math.Max(bext.MinPoint.X - pt.X, pt.X - bext.MaxPoint.X));
                        double dy = Math.Max(0.0, Math.Max(bext.MinPoint.Y - pt.Y, pt.Y - bext.MaxPoint.Y));
                        double dBox = Math.Sqrt(dx * dx + dy * dy);
                        if (dBox <= tolerance && (dBox + 0.8) < bestScore)
                        {
                            bestScore = dBox + 0.8;
                            best = new PointAnchorBinding
                            {
                                TargetEntityId = ent.ObjectId,
                                Kind = AnchorTargetKind.BlockPosition,
                                ResidualOffset = pt - blk.Position,
                                OriginalPoint = pt
                            };
                        }
                    }
                }
            }

            return best;
        }

        private static Point3d EvaluateAnchor(Transaction tr, PointAnchorBinding anchor, Point3d fallback)
        {
            if (!anchor.IsBound || anchor.TargetEntityId.IsErased) return fallback;
            if (tr.GetObject(anchor.TargetEntityId, OpenMode.ForRead) is not Entity ent || ent.IsErased)
                return fallback;

            Matrix3d parentTransform = Matrix3d.Identity;
            if (anchor.ParentBlockId != ObjectId.Null)
            {
                if (anchor.ParentBlockId.IsErased || tr.GetObject(anchor.ParentBlockId, OpenMode.ForRead) is not BlockReference pBlk || pBlk.IsErased)
                    return fallback;
                parentTransform = pBlk.BlockTransform;
            }

            Point3d? localResult = null;
            switch (anchor.Kind)
            {
                case AnchorTargetKind.LineParam when ent is Line l:
                    localResult = l.StartPoint + ((l.EndPoint - l.StartPoint) * anchor.ParamT) + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.CircleCenter when ent is Circle c:
                    localResult = c.Center + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.CircleBoundaryAngle when ent is Circle c:
                    localResult = c.Center + new Vector3d(
                        Math.Cos(anchor.AngleRad) * c.Radius,
                        Math.Sin(anchor.AngleRad) * c.Radius,
                        0) + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.ArcCenter when ent is Arc a:
                    localResult = a.Center + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.ArcStart when ent is Arc a:
                    localResult = a.StartPoint + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.ArcEnd when ent is Arc a:
                    localResult = a.EndPoint + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.ArcBoundaryAngle when ent is Arc a:
                    localResult = a.Center + new Vector3d(
                        Math.Cos(anchor.AngleRad) * a.Radius,
                        Math.Sin(anchor.AngleRad) * a.Radius,
                        0) + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.PolylineVertex when ent is Polyline pl:
                    if (anchor.VertexIndex >= 0 && anchor.VertexIndex < pl.NumberOfVertices)
                        localResult = pl.GetPoint3dAt(anchor.VertexIndex) + anchor.ResidualOffset;
                    break;

                case AnchorTargetKind.PolylineSegmentParam when ent is Polyline pl:
                    if (anchor.VertexIndex >= 0 && anchor.VertexIndex < pl.NumberOfVertices)
                    {
                        int next = (anchor.VertexIndex + 1) % pl.NumberOfVertices;
                        if (next != 0 || pl.Closed)
                        {
                            Point3d a = pl.GetPoint3dAt(anchor.VertexIndex);
                            Point3d c = pl.GetPoint3dAt(next);
                            localResult = a + ((c - a) * anchor.ParamT) + anchor.ResidualOffset;
                        }
                    }
                    break;

                case AnchorTargetKind.BlockPosition when ent is BlockReference blk:
                    return blk.Position + anchor.ResidualOffset;
            }

            if (localResult.HasValue)
            {
                return anchor.ParentBlockId != ObjectId.Null
                    ? localResult.Value.TransformBy(parentTransform)
                    : localResult.Value;
            }

            return fallback;
        }

        private static void AdjustTextPositionCleanly(
            Dimension dim,
            Point3d oldP1,
            Point3d oldP2,
            Point3d newP1,
            Point3d newP2,
            Vector3d dimAxis,
            Vector3d dimNorm,
            Point3d oldDimLinePt,
            Point3d newDimLinePt)
        {
            double oldMidProj = (oldP1 + ((oldP2 - oldP1) * 0.5)).GetAsVector().DotProduct(dimAxis);
            double newMidProj = (newP1 + ((newP2 - newP1) * 0.5)).GetAsVector().DotProduct(dimAxis);
            double normShift = (newDimLinePt - oldDimLinePt).DotProduct(dimNorm);
            double newSpanMin = Math.Min(newP1.GetAsVector().DotProduct(dimAxis), newP2.GetAsVector().DotProduct(dimAxis));
            double newSpanMax = Math.Max(newP1.GetAsVector().DotProduct(dimAxis), newP2.GetAsVector().DotProduct(dimAxis));
            double oldSpan = oldP1.DistanceTo(oldP2);
            double newSpan = Math.Abs(newSpanMax - newSpanMin);
            double textProj = dim.TextPosition.GetAsVector().DotProduct(dimAxis);
            if (Math.Abs(newSpan - oldSpan) < 0.05)
            {
                double oldProjMin = Math.Min(oldP1.GetAsVector().DotProduct(dimAxis), oldP2.GetAsVector().DotProduct(dimAxis));
                double oldProjMax = Math.Max(oldP1.GetAsVector().DotProduct(dimAxis), oldP2.GetAsVector().DotProduct(dimAxis));
                if (!dim.UsingDefaultTextPosition || textProj < oldProjMin - 1.0 || textProj > oldProjMax + 1.0)
                {
                    if (dim.Dimtmove == 0) dim.Dimtmove = 2;
                    dim.TextPosition += (dimAxis * (newMidProj - oldMidProj)) + (dimNorm * normShift);
                    dim.UsingDefaultTextPosition = false;
                    return;
                }
            }
            double effScale = dim.Dimscale > 0.01 ? dim.Dimscale : 1.0;
            double textH = Math.Max(1.8, dim.Dimtxt * effScale);
            string cleanTxt = string.IsNullOrWhiteSpace(dim.DimensionText)
                ? $"{dim.Measurement:0.##}"
                : dim.DimensionText.Replace("<>", $"{dim.Measurement:0.##}", StringComparison.Ordinal);
            double estTextW = Math.Max(textH * 0.55, cleanTxt.Length * textH * 0.60);
            double oldNormOff = Math.Abs((dim.TextPosition - oldDimLinePt).DotProduct(dimNorm));
            double shiftedTextProj = textProj + (newMidProj - oldMidProj);

            // Chữ số được người vẽ kéo hẳn ra NGOÀI một đầu kích thước (kích thước nhỏ, vd 2.5 trong chuỗi 2.5 + 9 + 2.5):
            // giữ nguyên ở phía ngoài, dời theo đúng đầu mút gần nó, không kéo về giữa (tránh chen sát số bên cạnh, vd "10.3").
            if (!dim.UsingDefaultTextPosition)
            {
                double oldMinP = Math.Min(oldP1.GetAsVector().DotProduct(dimAxis), oldP2.GetAsVector().DotProduct(dimAxis));
                double oldMaxP = Math.Max(oldP1.GetAsVector().DotProduct(dimAxis), oldP2.GetAsVector().DotProduct(dimAxis));
                double outsideTol = textH * 0.5;
                if (textProj < oldMinP - outsideTol || textProj > oldMaxP + outsideTol)
                {
                    double endShift = textProj < oldMinP ? (newSpanMin - oldMinP) : (newSpanMax - oldMaxP);
                    if (dim.Dimtmove == 0) dim.Dimtmove = 2;
                    dim.TextPosition += (dimAxis * endShift) + (dimNorm * normShift);
                    return;
                }
            }

            if (shiftedTextProj >= newSpanMin - 12.0 && shiftedTextProj <= newSpanMax + 12.0 &&
                newSpan >= estTextW + 0.45 && oldNormOff <= textH * 2.2)
            {
                dim.UsingDefaultTextPosition = true;
            }
            else if (!dim.UsingDefaultTextPosition)
            {
                if (dim.Dimtmove == 0) dim.Dimtmove = 2;
                dim.TextPosition += (dimAxis * (newMidProj - oldMidProj)) + (dimNorm * normShift);
            }
        }

        internal static void SanitizeDimensionTextOverride(Dimension dim, double oldMeas)
        {
            string raw = dim.DimensionText ?? string.Empty;
            if (string.IsNullOrEmpty(raw) || raw.Contains("<>", StringComparison.Ordinal))
            {
                return;
            }

            // Nếu số đo thực tế không đổi (vd: "8 lỗ slot 12x16mm", "R6", "16xØ8-Ø13", "90°") -> giữ nguyên 100% text gốc
            if (Math.Abs(dim.Measurement - oldMeas) <= 0.05)
            {
                return;
            }

            string cleaned = raw.Trim();
            if (double.TryParse(cleaned.Replace(",", "."), NumberStyles.Float, CultureInfo.InvariantCulture, out _))
            {
                dim.DimensionText = string.Empty;
                return;
            }

            // Chỉ thay cụm số khớp với giá trị cũ oldMeas (vd "1066{\H10.5;\S+0.5^ 0;}" -> "<>{\H10.5;\S+0.5^ 0;}")
            var matches = System.Text.RegularExpressions.Regex.Matches(cleaned, @"\d+(?:[.,]\d+)?");
            foreach (System.Text.RegularExpressions.Match m in matches)
            {
                if (double.TryParse(m.Value.Replace(",", "."), NumberStyles.Float, CultureInfo.InvariantCulture, out double num) &&
                    Math.Abs(num - oldMeas) <= 0.6)
                {
                    dim.DimensionText = cleaned.Substring(0, m.Index) + "<>" + cleaned.Substring(m.Index + m.Length);
                    return;
                }
            }
        }

        public static void BindConcentricRingDimensions(
            Database db,
            Transaction tr,
            Point3d ringCenter,
            double newOuterRadius,
            double newInnerRadius,
            double deltaRadius,
            IEnumerable<string> sheetDimHandles,
            HashSet<ObjectId> modifiedIds)
        {
            EnforceConcentricRingDimensions(
                db, tr, ringCenter, newOuterRadius, newInnerRadius, deltaRadius, sheetDimHandles, modifiedIds);
        }

        /// <summary>
        /// Xử lý chuẩn xác mọi kích thước gắn trên cụm vành tròn đồng tâm (hỗ trợ cả AlignedDimension,
        /// RotatedDimension, Point3AngularDimension, LineAngularDimension2 và ArcDimension):
        /// A. Ép kích thước chiều cao/bán kính (như 435 -> 430) bắt khít vào đỉnh/đáy vành ngoài và đẩy ra +48mm.
        /// B. Bắt trọn dây cung đo 2 lỗ bu-lông liền kề trên vòng chia PCD (như 196,2 -> 161,9).
        /// C. Đẩy các kích thước mép/bản vành nhỏ (như 20,08) gọn vào newOuterRadius + 14mm tránh cắt đường gióng 430.
        /// D. Khóa đỉnh góc AngularDimension (4x89,39° / 4x92,159° -> 4x90°) vào đúng giao điểm 2 đường tâm đỏ.
        /// E. Cập nhật lại ArcDimension trên vành PCD.
        /// </summary>
        public static void EnforceConcentricRingDimensions(
            Database db,
            Transaction tr,
            Point3d ringCenter,
            double newOuterRadius,
            double newInnerRadius,
            double deltaRadius,
            IEnumerable<string> sheetDimHandles,
            HashSet<ObjectId> modifiedIds,
            IDictionary<ObjectId, (Point3d A, Point3d B)>? originalFeet = null,
            double? deltaInnerRadius = null)
        {
            double oldOuterRadius = newOuterRadius - deltaRadius;
            double oldInnerRadius = newInnerRadius - deltaRadius;
            double oldPcdRadius = (oldOuterRadius + oldInnerRadius) / 2.0;
            double newPcdRadius = (newOuterRadius + newInnerRadius) / 2.0;

            foreach (string h in sheetDimHandles)
            {
                if (!TryGetObjectId(db, h, out ObjectId dimId)) continue;
                if (tr.GetObject(dimId, OpenMode.ForWrite) is not Dimension dim || dim.IsErased) continue;

                bool updated = false;
                bool alreadyRebound = modifiedIds.Contains(dimId);

                // XỬ LÝ CHUNG CHO CẢ AlignedDimension VÀ RotatedDimension
                if (TryGetLinearEndpoints(dim, out Point3d p1, out Point3d p2, out Point3d dimLinePt))
                {
                    double r1 = p1.DistanceTo(ringCenter);
                    double r2 = p2.DistanceTo(ringCenter);
                    bool isVertical = Math.Abs(p1.X - p2.X) < 2.0 && Math.Abs(p1.Y - p2.Y) > 10.0;

                    // Biết vị trí GỐC của từng chân: chân đã theo nét (tâm lỗ, đầu cung) thì để yên, dời nữa là dời hai lần
                    // (30.15 thành 18.24); chân còn kẹt chỗ cũ vì nằm trên phần kéo dài của cung (25 thành 119) thì dời nốt.
                    if (originalFeet != null && originalFeet.TryGetValue(dimId, out var of0))
                    {
                        double mvTol = Math.Max(0.01, 0.1 * Math.Abs(deltaRadius));   // nhích vài phần trăm mm không phải là đã theo vành
                        bool moved1 = p1.DistanceTo(of0.A) > mvTol, moved2 = p2.DistanceTo(of0.B) > mvTol;
                        if (moved1 && moved2) alreadyRebound = true;
                        else if (moved1 != moved2)
                        {
                            Point3d stuck = moved1 ? p2 : p1;
                            double rs = stuck.DistanceTo(ringCenter);
                            double oldIn = newInnerRadius - (deltaInnerRadius ?? deltaRadius);
                            double? ds = Math.Abs(rs - oldOuterRadius) <= 0.6 ? deltaRadius
                                : Math.Abs(rs - oldIn) <= 0.6 ? (deltaInnerRadius ?? deltaRadius) : (double?)null;
                            if (ds.HasValue)
                            {
                                double sx = stuck.X - ringCenter.X, sy = stuck.Y - ringCenter.Y;
                                double ro = rs + ds.Value;
                                // đầu cung 1/4 cách trục một đoạn cố định: giữ đoạn đó, chỉ dời theo trục
                                Point3d np;
                                if (Math.Abs(sy) < 35.0) np = new Point3d(ringCenter.X + Math.Sign(sx) * Math.Sqrt(Math.Max(0.0, ro * ro - sy * sy)), stuck.Y, stuck.Z);
                                else if (Math.Abs(sx) < 35.0) np = new Point3d(stuck.X, ringCenter.Y + Math.Sign(sy) * Math.Sqrt(Math.Max(0.0, ro * ro - sx * sx)), stuck.Z);
                                else np = ringCenter + (stuck - ringCenter).GetNormal() * ro;
                                SetLinearEndpoints(dim, moved1 ? p1 : np, moved1 ? np : p2, dimLinePt);
                                dim.UsingDefaultTextPosition = true;
                                dim.RecordGraphicsModified(true);
                                dim.RecomputeDimensionBlock(true);
                                modifiedIds.Add(dimId);
                                continue;
                            }
                        }
                    }

                    // TRƯỜNG HỢP A: Kích thước bán kính / chiều cao từ tâm lên đỉnh hoặc xuống đáy vành (435 -> 430)
                    if (isVertical)
                    {
                        bool oneAtCenter = Math.Abs(p1.Y - ringCenter.Y) < 10.0 || Math.Abs(p2.Y - ringCenter.Y) < 10.0;
                        double maxAbsY = Math.Max(Math.Abs(p1.Y - ringCenter.Y), Math.Abs(p2.Y - ringCenter.Y));
                        bool otherAtRim = Math.Abs(maxAbsY - oldOuterRadius) < 15.0 || Math.Abs(maxAbsY - newOuterRadius) < 15.0;

                        if (oneAtCenter && otherAtRim && Math.Abs(dim.Measurement - newOuterRadius) < 40.0)
                        {
                            double signY = (p1.Y + p2.Y - 2.0 * ringCenter.Y) >= 0 ? 1.0 : -1.0;
                            double sideSignX = dimLinePt.X >= ringCenter.X - 5.0 ? 1.0 : -1.0;
                            bool p1IsCenter = Math.Abs(p1.Y - ringCenter.Y) < Math.Abs(p2.Y - ringCenter.Y);
                            Point3d newP1 = p1IsCenter
                                ? new Point3d(p1.X, ringCenter.Y, 0)
                                : new Point3d(p1.X, ringCenter.Y + signY * newOuterRadius, 0);
                            Point3d newP2 = p1IsCenter
                                ? new Point3d(p2.X, ringCenter.Y + signY * newOuterRadius, 0)
                                : new Point3d(p2.X, ringCenter.Y, 0);
                            // Đẩy đường gióng ra ngoài vành mới + 95mm để tránh đè lên 196,2 và 20,08/30 ở góc 3h
                            Point3d newDimPt = new Point3d(ringCenter.X + sideSignX * (newOuterRadius + 95.0), ringCenter.Y + signY * newOuterRadius * 0.5, 0);

                            SetLinearEndpoints(dim, newP1, newP2, newDimPt);
                            dim.DimensionText = string.Empty;
                            dim.UsingDefaultTextPosition = true;
                            updated = true;
                        }
                    }

                    // TRƯỜNG HỢP B: Kích thước dây cung nối 2 lỗ bu-lông liền kề trên vành PCD (196,2 -> 161,9)
                    // Chân nằm trên MÉP vành (cách vòng tâm lỗ nửa bề rộng vành) không phải dây cung 2 lỗ: "524" từ mép ngoài
                    // xuống mối ghép bị kéo cả hai chân về vòng tâm lỗ thành 416.55 thay vì 430.
                    double pcdTol = Math.Min(15.0, Math.Max(1.0, Math.Abs(newOuterRadius - newInnerRadius) * 0.25));
                    bool onOldPcd = Math.Abs(r1 - oldPcdRadius) < pcdTol && Math.Abs(r2 - oldPcdRadius) < pcdTol;
                    bool onNewPcd = Math.Abs(r1 - newPcdRadius) < pcdTol && Math.Abs(r2 - newPcdRadius) < pcdTol;
                    if (!updated && (onOldPcd || onNewPcd) && dim.Measurement > 40.0 && dim.Measurement < Math.Max(oldOuterRadius, newOuterRadius))
                    {
                        Vector3d rVec1 = p1 - ringCenter;
                        Vector3d rVec2 = p2 - ringCenter;
                        if (rVec1.Length > 1e-4 && rVec2.Length > 1e-4)
                        {
                            Vector3d v1 = rVec1.GetNormal();
                            Vector3d v2 = rVec2.GetNormal();
                            Point3d newP1 = ringCenter + v1 * newPcdRadius;
                            Point3d newP2 = ringCenter + v2 * newPcdRadius;
                            Vector3d midSum = v1 + v2;
                            Vector3d midDir = midSum.Length > 1e-6 ? midSum.GetNormal() : v1;
                            Point3d newDimPt = ringCenter + midDir * (newOuterRadius + 24.0);

                            SetLinearEndpoints(dim, newP1, newP2, newDimPt);
                            dim.DimensionText = string.Empty;
                            dim.UsingDefaultTextPosition = true;
                            updated = true;
                        }
                    }

                    // TRƯỜNG HỢP C: Kích thước nhỏ đo bề rộng bản vành / mép lỗ (như 20,08 ở góc 3h), KHÔNG đụng Dim bề dày thanh ngang vuông góc hoặc Dim đã rebind chuẩn vị trí
                    bool isPerpCrossbarThickness = Math.Abs(r1 - r2) < 5.0 && Math.Abs((p1.Y - ringCenter.Y) + (p2.Y - ringCenter.Y)) < 4.0 && dim.Measurement >= 18.0;
                    bool inOldRim = r1 > oldInnerRadius - 15.0 && r1 < oldOuterRadius + 20.0;
                    bool inNewRim = r1 > newInnerRadius - 15.0 && r1 < newOuterRadius + 20.0;
                    if (!updated && !alreadyRebound && !isPerpCrossbarThickness && dim.Measurement < 45.0 && (inOldRim || inNewRim))
                    {
                        Vector3d rVec1 = p1 - ringCenter;
                        Vector3d rVec2 = p2 - ringCenter;
                        Vector3d dimVec = dimLinePt - ringCenter;
                        if (rVec1.Length > 1e-4 && rVec2.Length > 1e-4 && dimVec.Length > 1e-4)
                        {
                            Vector3d v1 = rVec1.GetNormal();
                            Vector3d v2 = rVec2.GetNormal();
                            Vector3d midDir = dimVec.GetNormal();
                            double origRadOff = dimLinePt.DistanceTo(ringCenter) - oldOuterRadius;
                            double targetDimR = Math.Abs(origRadOff) > 18.0
                                ? Math.Max(10.0, newOuterRadius + origRadOff)
                                : (newOuterRadius + 14.0);

                            Point3d newP1 = p1 + v1 * deltaRadius;
                            Point3d newP2 = p2 + v2 * deltaRadius;
                            Point3d newDimPt = ringCenter + midDir * targetDimR;

                            SetLinearEndpoints(dim, newP1, newP2, newDimPt);
                            dim.UsingDefaultTextPosition = true;
                            updated = true;
                        }
                    }

                    // TRƯỜNG HỢP C2: Kích thước bao góc 1/4 hoặc chéo mép vành (524->434, 534->445, 514->425)
                    double dimValNow = dim.Measurement;
                    // Chỉ xét kích thước nằm ngay tại vành này: kích thước ở tờ khác tình cờ cùng cao độ (468 của chân, cách
                    // 30 m) không được dời theo.
                    double ringReach = Math.Max(oldOuterRadius, newOuterRadius) * 1.6;
                    bool atThisRing = Math.Abs(p1.X - ringCenter.X) <= ringReach && Math.Abs(p1.Y - ringCenter.Y) <= ringReach &&
                                      Math.Abs(p2.X - ringCenter.X) <= ringReach && Math.Abs(p2.Y - ringCenter.Y) <= ringReach;
                    bool isSpanNearRadius = !updated && !alreadyRebound && atThisRing && dimValNow >= Math.Max(120.0, oldInnerRadius * 0.7) && dimValNow <= oldOuterRadius * 1.35;
                    if (isSpanNearRadius)
                    {
                        Point3d ShiftRimPt(Point3d p, double rPt)
                        {
                            if (rPt >= oldInnerRadius - 25.0 && rPt <= oldOuterRadius + 30.0)
                            {
                                // Nếu điểm nằm sát trục X/Y của vành cung 1/4 -> tịnh tiến thành phần biên ngoài theo deltaRadius
                                double ax = Math.Abs(p.X - ringCenter.X);
                                double ay = Math.Abs(p.Y - ringCenter.Y);
                                if (ax < 35.0 && ay >= oldInnerRadius - 25.0)
                                    return new Point3d(p.X, p.Y + Math.Sign(p.Y - ringCenter.Y) * deltaRadius, p.Z);
                                if (ay < 35.0 && ax >= oldInnerRadius - 25.0)
                                    return new Point3d(p.X + Math.Sign(p.X - ringCenter.X) * deltaRadius, p.Y, p.Z);
                                return p + ((p - ringCenter).GetNormal() * deltaRadius);
                            }
                            else
                            {
                                double nx = p.X, ny = p.Y;
                                if (Math.Abs(p.X - ringCenter.X) >= oldInnerRadius - 25.0 && Math.Abs(p.X - ringCenter.X) <= oldOuterRadius + 30.0)
                                    nx += Math.Sign(p.X - ringCenter.X) * deltaRadius;
                                if (Math.Abs(p.Y - ringCenter.Y) >= oldInnerRadius - 25.0 && Math.Abs(p.Y - ringCenter.Y) <= oldOuterRadius + 30.0)
                                    ny += Math.Sign(p.Y - ringCenter.Y) * deltaRadius;
                                return new Point3d(nx, ny, p.Z);
                            }
                        }
                        Point3d np1 = ShiftRimPt(p1, r1);
                        Point3d np2 = ShiftRimPt(p2, r2);
                        if (np1.DistanceTo(p1) > 0.5 || np2.DistanceTo(p2) > 0.5)
                        {
                            Point3d nDimPt = ShiftRimPt(dimLinePt, dimLinePt.DistanceTo(ringCenter));
                            SetLinearEndpoints(dim, np1, np2, nDimPt);
                            dim.DimensionText = string.Empty;
                            dim.UsingDefaultTextPosition = true;
                            updated = true;
                        }
                    }
                }
                // TRƯỜNG HỢP D: Khóa đỉnh góc AngularDimension (4x92,159° / 4x89,39° -> 4x90°) vào đúng tâm 2 đường tâm đỏ
                else if (dim is Point3AngularDimension p3ad && p3ad.CenterPoint.DistanceTo(ringCenter) < 35.0)
                {
                    double armLen = Math.Max(30.0, newInnerRadius * 0.65);
                    p3ad.CenterPoint = ringCenter;
                    p3ad.XLine1Point = ringCenter + new Vector3d(0, armLen, 0);
                    p3ad.XLine2Point = ringCenter + new Vector3d(armLen, 0, 0);
                    p3ad.ArcPoint = ringCenter + new Vector3d(armLen * 0.707, armLen * 0.707, 0);
                    p3ad.DimensionText = SanitizeDimensionTextKeepAffixes(p3ad.DimensionText);
                    p3ad.UsingDefaultTextPosition = true;
                    updated = true;
                }
                else if (dim is LineAngularDimension2 lad && lad.ArcPoint.DistanceTo(ringCenter) < Math.Max(oldOuterRadius, newOuterRadius) + 20.0)
                {
                    double armLen = Math.Max(30.0, newInnerRadius * 0.65);
                    lad.XLine1Start = ringCenter;
                    lad.XLine1End = ringCenter + new Vector3d(0, armLen, 0);
                    lad.XLine2Start = ringCenter;
                    lad.XLine2End = ringCenter + new Vector3d(armLen, 0, 0);
                    lad.ArcPoint = ringCenter + new Vector3d(armLen * 0.707, armLen * 0.707, 0);
                    lad.DimensionText = SanitizeDimensionTextKeepAffixes(lad.DimensionText);
                    lad.UsingDefaultTextPosition = true;
                    updated = true;
                }
                // TRƯỜNG HỢP E: ArcDimension trên vành PCD
                else if (dim is ArcDimension arcd && arcd.CenterPoint.DistanceTo(ringCenter) < 35.0)
                {
                    Vector3d r1 = arcd.XLine1Point - ringCenter;
                    Vector3d r2 = arcd.XLine2Point - ringCenter;
                    if (r1.Length > 1e-4 && r2.Length > 1e-4)
                    {
                        Vector3d v1 = r1.GetNormal();
                        Vector3d v2 = r2.GetNormal();
                        arcd.CenterPoint = ringCenter;
                        arcd.XLine1Point = ringCenter + v1 * newPcdRadius;
                        arcd.XLine2Point = ringCenter + v2 * newPcdRadius;
                        Vector3d midVec = v1 + v2;
                        Vector3d midDir = midVec.Length > 1e-4 ? midVec.GetNormal() : v1;
                        arcd.ArcPoint = ringCenter + midDir * (newOuterRadius + 24.0);
                        arcd.DimensionText = string.Empty;
                        arcd.UsingDefaultTextPosition = true;
                        updated = true;
                    }
                }
                // TRƯỜNG HỢP E2: RadialDimension / DiametricDimension gắn trực tiếp lên cung tròn đồng tâm (vd R519 -> R430)
                else if (dim is RadialDimension radd && radd.Center.DistanceTo(ringCenter) < 35.0)
                {
                    double curR = radd.Center.DistanceTo(radd.ChordPoint);
                    double targetR = Math.Abs(curR - oldInnerRadius) < Math.Abs(curR - oldOuterRadius)
                        ? newInnerRadius
                        : newOuterRadius;
                    if (Math.Abs(curR - targetR) > 0.25 &&
                        (Math.Abs(curR - oldOuterRadius) < 35.0 || Math.Abs(curR - oldInnerRadius) < 35.0 || curR > newOuterRadius - 40.0))
                    {
                        Vector3d dir = radd.ChordPoint - radd.Center;
                        if (dir.Length > 1e-4)
                        {
                            radd.Center = ringCenter;
                            radd.ChordPoint = ringCenter + dir.GetNormal() * targetR;
                            radd.DimensionText = string.Empty;
                            radd.UsingDefaultTextPosition = true;
                            updated = true;
                        }
                    }
                }
                else if (dim is DiametricDimension dd)
                {
                    Point3d dMid = new Point3d(
                        (dd.ChordPoint.X + dd.FarChordPoint.X) * 0.5,
                        (dd.ChordPoint.Y + dd.FarChordPoint.Y) * 0.5, 0);
                    if (dMid.DistanceTo(ringCenter) < 35.0)
                    {
                        double curR = dd.ChordPoint.DistanceTo(dd.FarChordPoint) * 0.5;
                        double targetR = Math.Abs(curR - oldInnerRadius) < Math.Abs(curR - oldOuterRadius)
                            ? newInnerRadius
                            : newOuterRadius;
                        Vector3d dir = dd.ChordPoint - dd.FarChordPoint;
                        if (Math.Abs(curR - targetR) > 0.25 && dir.Length > 1e-4 &&
                            (Math.Abs(curR - oldOuterRadius) < 35.0 || Math.Abs(curR - oldInnerRadius) < 35.0))
                        {
                            Vector3d u = dir.GetNormal();
                            dd.ChordPoint = ringCenter + u * targetR;
                            dd.FarChordPoint = ringCenter - u * targetR;
                            dd.DimensionText = string.Empty;
                            dd.UsingDefaultTextPosition = true;
                            updated = true;
                        }
                    }
                }

                if (updated)
                {
                    dim.RecordGraphicsModified(true);
                    dim.RecomputeDimensionBlock(true);
                    modifiedIds.Add(dimId);
                }
            }

            // TRƯỜNG HỢP F: Tách các đường Dim đường kính cùng phía trên vành tròn (vd Ø805±1 & Ø860 trên 40403B/40403C)
            var leftVertDiams = new List<(Dimension Dim, ObjectId Id, Point3d P1, Point3d P2, Point3d DimPt, double Meas)>();
            var rightVertDiams = new List<(Dimension Dim, ObjectId Id, Point3d P1, Point3d P2, Point3d DimPt, double Meas)>();
            double minDiamSpan = Math.Max(120.0, newInnerRadius * 1.45);
            foreach (string h in sheetDimHandles)
            {
                if (!TryGetObjectId(db, h, out ObjectId dId)) continue;
                if (tr.GetObject(dId, OpenMode.ForRead) is not Dimension d || d.IsErased) continue;
                if (!TryGetLinearEndpoints(d, out Point3d dp1, out Point3d dp2, out Point3d dPt)) continue;
                bool isFullVertDiam = Math.Abs(dp1.X - dp2.X) < 12.0 && Math.Abs(dp1.Y - dp2.Y) >= minDiamSpan &&
                                      Math.Abs((dp1.Y + dp2.Y) * 0.5 - ringCenter.Y) < 40.0;
                if (!isFullVertDiam) continue;
                double meas = SafeGetMeasurement(d);
                if (dPt.X < ringCenter.X) leftVertDiams.Add((d, dId, dp1, dp2, dPt, meas));
                else rightVertDiams.Add((d, dId, dp1, dp2, dPt, meas));
            }

            void SeparateSameSideDiams(List<(Dimension Dim, ObjectId Id, Point3d P1, Point3d P2, Point3d DimPt, double Meas)> list, double sideSign)
            {
                if (list.Count < 2) return;
                list.Sort((a, b) => a.Meas.CompareTo(b.Meas));
                double prevOutDist = Math.Abs(list[0].DimPt.X - ringCenter.X);
                for (int i = 1; i < list.Count; i++)
                {
                    var cur = list[i];
                    double minGap = Math.Max(cur.Dim.Dimtxt * Math.Max(1.0, cur.Dim.Dimscale) * 5.0, 125.0);
                    double curDist = Math.Abs(cur.DimPt.X - ringCenter.X);
                    double targetDist = Math.Max(curDist, prevOutDist + minGap);
                    double targetX = ringCenter.X + sideSign * targetDist;
                    double yStagger = (i % 2 == 1 ? 95.0 : -95.0);
                    double targetTextY = ringCenter.Y + yStagger;
                    if (targetDist > curDist + 1.0 || Math.Abs(cur.Dim.TextPosition.Y - targetTextY) > 15.0)
                    {
                        if (!cur.Dim.IsWriteEnabled) cur.Dim.UpgradeOpen();
                        Point3d newDimPt = new Point3d(targetX, cur.DimPt.Y, cur.DimPt.Z);
                        SetLinearEndpoints(cur.Dim, cur.P1, cur.P2, newDimPt);
                        cur.Dim.Dimtmove = 2;
                        cur.Dim.UsingDefaultTextPosition = false;
                        cur.Dim.TextPosition = new Point3d(targetX, targetTextY, cur.DimPt.Z);
                        cur.Dim.RecordGraphicsModified(true);
                        cur.Dim.RecomputeDimensionBlock(true);
                        modifiedIds.Add(cur.Id);
                    }
                    prevOutDist = targetDist;
                }
            }
            SeparateSameSideDiams(leftVertDiams, -1.0);
            SeparateSameSideDiams(rightVertDiams, 1.0);
        }

        private static bool TryGetLinearEndpoints(Dimension dim, out Point3d p1, out Point3d p2, out Point3d dimLinePt)
        {
            if (dim is AlignedDimension ad)
            {
                p1 = ad.XLine1Point;
                p2 = ad.XLine2Point;
                dimLinePt = ad.DimLinePoint;
                return true;
            }
            if (dim is RotatedDimension rd)
            {
                p1 = rd.XLine1Point;
                p2 = rd.XLine2Point;
                dimLinePt = rd.DimLinePoint;
                return true;
            }
            p1 = p2 = dimLinePt = Point3d.Origin;
            return false;
        }

        private static void SetLinearEndpoints(Dimension dim, Point3d p1, Point3d p2, Point3d dimLinePt)
        {
            if (dim is AlignedDimension ad)
            {
                ad.XLine1Point = p1;
                ad.XLine2Point = p2;
                ad.DimLinePoint = dimLinePt;
            }
            else if (dim is RotatedDimension rd)
            {
                rd.XLine1Point = p1;
                rd.XLine2Point = p2;
                rd.DimLinePoint = dimLinePt;
            }
        }

        private static string SanitizeDimensionTextKeepAffixes(string? raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return string.Empty;
            if (raw.Contains("<>", StringComparison.Ordinal)) return raw;
            var replaced = System.Text.RegularExpressions.Regex.Replace(raw.Trim(), @"\d+(?:[.,]\d+)?(?=\s*(?:°|\\U\+00B0|%%[Dd]|$))", "<>");
            if (replaced == raw.Trim())
            {
                replaced = System.Text.RegularExpressions.Regex.Replace(raw.Trim(), @"\d+(?:[.,]\d+)?$", "<>");
            }
            return replaced != raw.Trim() ? replaced : string.Empty;
        }

        internal static double SafeGetMeasurement(Dimension dim)
        {
            try
            {
                return dim.Measurement;
            }
            catch (Autodesk.AutoCAD.Runtime.Exception)
            {
                if (!dim.IsWriteEnabled) dim.UpgradeOpen();
                return dim.Measurement;
            }
        }

        internal static void DetachDimAssocReactors(Transaction tr, Dimension dim)
        {
            var reactors = dim.GetPersistentReactorIds();
            if (reactors == null || reactors.Count == 0) return;
            foreach (ObjectId rId in reactors)
            {
                if (rId.IsNull || rId.IsErased) continue;
                try
                {
                    var rObj = tr.GetObject(rId, OpenMode.ForRead);
                    if (rObj == null || rObj.IsErased) continue;
                    string clsName = rObj.GetRXClass()?.Name ?? string.Empty;
                    string dxfName = rObj.GetRXClass()?.DxfName ?? string.Empty;
                    if (clsName.Contains("DimAssoc", StringComparison.OrdinalIgnoreCase) ||
                        dxfName.Contains("DIMASSOC", StringComparison.OrdinalIgnoreCase))
                    {
                        rObj.UpgradeOpen();
                        rObj.Erase(true);
                    }
                }
                catch { }
            }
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
