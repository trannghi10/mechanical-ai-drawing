using System;
using System.Collections.Generic;
using System.Linq;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Models;

namespace AIDWGEditor.DimensionEngine.Extractor
{
    /// <summary>
    /// Xây dựng Đồ thị Ràng buộc Lắp ghép (Assembly Dependency Graph)
    /// Phát hiện tự động 3 loại liên kết cơ khí:
    /// 1. TOUCH_JOINT: Mối hàn / Tiếp xúc phẳng (khoảng cách &lt;= 0.5mm)
    /// 2. COAXIAL_HOLE: Lỗ bu-lông đồng trục giữa 2 chi tiết
    /// 3. ENCLOSING_FRAME: Kích thước phủ bì bao ngoài kích thước lọt lòng
    /// </summary>
    public class AssemblyGraphBuilder
    {
        private const double ContactToleranceMm = 0.5;
        private const double HoleCoaxialToleranceMm = 0.5;

        public List<AssemblyRelationNode> BuildAssemblyRelations(
            List<PartOccurrenceNode> clusters,
            List<Circle> circles,
            List<Curve> allCurves)
        {
            var relations = new List<AssemblyRelationNode>();
            if (clusters == null || clusters.Count < 2) return relations;

            // Map handle to Curve for fast lookup
            var curveMap = new Dictionary<string, Curve>(StringComparer.OrdinalIgnoreCase);
            foreach (var c in allCurves)
            {
                curveMap[c.Handle.ToString()] = c;
            }

            // Map cluster to curves
            var clusterCurves = new Dictionary<string, List<Curve>>();
            foreach (var cl in clusters)
            {
                var list = new List<Curve>();
                foreach (var h in cl.GeometryHandles)
                {
                    if (curveMap.TryGetValue(h, out var cv))
                    {
                        list.Add(cv);
                    }
                }
                clusterCurves[cl.ClusterId] = list;
            }

            // 1. Phân tích TIẾP XÚC / MỐI HÀN (TOUCH_JOINT) giữa các cụm chi tiết
            for (int i = 0; i < clusters.Count; i++)
            {
                var c1 = clusters[i];
                var curves1 = clusterCurves[c1.ClusterId];

                for (int j = i + 1; j < clusters.Count; j++)
                {
                    var c2 = clusters[j];
                    if (!string.IsNullOrEmpty(c1.SheetId) && !string.IsNullOrEmpty(c2.SheetId) && c1.SheetId != c2.SheetId)
                    {
                        // Khác tờ bản vẽ thì không tạo quan hệ tiếp xúc trực tiếp
                        continue;
                    }

                    // Kiểm tra vùng bao có chạm hoặc cách nhau < 2mm không
                    if (!BBoxesTouch(c1.BoundingBox, c2.BoundingBox, 2.0)) continue;

                    var curves2 = clusterCurves[c2.ClusterId];
                    bool foundTouch = false;
                    Point3d touchPt = Point3d.Origin;
                    string contactDir = "X";

                    foreach (var cv1 in curves1)
                    {
                        if (foundTouch) break;
                        Point3d s1 = cv1.StartPoint;
                        Point3d e1 = cv1.EndPoint;

                        foreach (var cv2 in curves2)
                        {
                            try
                            {
                                Point3d pClosest1 = cv2.GetClosestPointTo(s1, false);
                                if (pClosest1.DistanceTo(s1) <= ContactToleranceMm)
                                {
                                    foundTouch = true;
                                    touchPt = s1;
                                    contactDir = Math.Abs(s1.Y - e1.Y) < 0.1 ? "Y" : "X";
                                    break;
                                }

                                Point3d pClosest2 = cv2.GetClosestPointTo(e1, false);
                                if (pClosest2.DistanceTo(e1) <= ContactToleranceMm)
                                {
                                    foundTouch = true;
                                    touchPt = e1;
                                    contactDir = Math.Abs(s1.Y - e1.Y) < 0.1 ? "Y" : "X";
                                    break;
                                }
                            }
                            catch { /* Bỏ qua hình học suy biến */ }
                        }
                    }

                    if (foundTouch)
                    {
                        relations.Add(new AssemblyRelationNode
                        {
                            SourceCluster = c1.ClusterId,
                            TargetCluster = c2.ClusterId,
                            RelationType = "TOUCH_JOINT",
                            ContactPoint = new[] { Math.Round(touchPt.X, 2), Math.Round(touchPt.Y, 2) },
                            Rule = $"Khi {c1.ClusterId} thay đổi theo trục {contactDir}, {c2.ClusterId} phải tịnh tiến theo trục {contactDir} để duy trì mối hàn / tiếp xúc phẳng."
                        });
                    }
                }
            }

            // 2. Phân tích ĐỒNG TRỤC / LỖ BU-LÔNG (COAXIAL_HOLE)
            var boltHoles = circles.Where(c => c.Radius <= 15.0).ToList();
            for (int i = 0; i < boltHoles.Count; i++)
            {
                var h1 = boltHoles[i];
                var owner1 = clusters.FirstOrDefault(c => IsInsideBBox(h1.Center, c.BoundingBox, 1.0));
                if (owner1 == null) continue;

                for (int j = i + 1; j < boltHoles.Count; j++)
                {
                    var h2 = boltHoles[j];
                    var owner2 = clusters.FirstOrDefault(c => IsInsideBBox(h2.Center, c.BoundingBox, 1.0));
                    if (owner2 == null || owner1.ClusterId == owner2.ClusterId) continue;

                    if (h1.Center.DistanceTo(h2.Center) <= HoleCoaxialToleranceMm)
                    {
                        relations.Add(new AssemblyRelationNode
                        {
                            SourceCluster = owner1.ClusterId,
                            TargetCluster = owner2.ClusterId,
                            RelationType = "COAXIAL_HOLE",
                            ContactPoint = new[] { Math.Round(h1.Center.X, 2), Math.Round(h1.Center.Y, 2) },
                            Rule = $"Lỗ bu-lông đồng trục giữa {owner1.ClusterId} và {owner2.ClusterId}. Khi dời mép chi tiết, dời đồng thời lỗ khoan để giữ khoảng cách mép-tâm lỗ."
                        });
                    }
                }
            }

            // 3. Phân tích BAO NGOÀI / PHỦ BÌ (ENCLOSING_FRAME) giữa các Dimension
            var allDims = clusters.SelectMany(c => c.AssociatedDimensions.Select(d => (Cluster: c, Dim: d))).ToList();
            for (int i = 0; i < allDims.Count; i++)
            {
                var d1 = allDims[i];
                for (int j = i + 1; j < allDims.Count; j++)
                {
                    var d2 = allDims[j];
                    if (d1.Dim.Orientation != d2.Dim.Orientation) continue;
                    if (d1.Dim.Measurement <= 0 || d2.Dim.Measurement <= 0) continue;

                    var inner = d1.Dim.Measurement < d2.Dim.Measurement ? d1 : d2;
                    var outer = d1.Dim.Measurement < d2.Dim.Measurement ? d2 : d1;

                    double diff = outer.Dim.Measurement - inner.Dim.Measurement;
                    // Chênh lệch phủ bì và lọt lòng cho mọi loại kết cấu cơ khí (từ khung hộp nhỏ đến cụm lắp ráp lớn)
                    if (diff >= 2.0)
                    {
                        double spanInnerMin = Math.Min(inner.Dim.ExtPoint1[0], inner.Dim.ExtPoint2[0]);
                        double spanInnerMax = Math.Max(inner.Dim.ExtPoint1[0], inner.Dim.ExtPoint2[0]);
                        double spanOuterMin = Math.Min(outer.Dim.ExtPoint1[0], outer.Dim.ExtPoint2[0]);
                        double spanOuterMax = Math.Max(outer.Dim.ExtPoint1[0], outer.Dim.ExtPoint2[0]);

                        if (inner.Dim.Orientation == "Vertical")
                        {
                            spanInnerMin = Math.Min(inner.Dim.ExtPoint1[1], inner.Dim.ExtPoint2[1]);
                            spanInnerMax = Math.Max(inner.Dim.ExtPoint1[1], inner.Dim.ExtPoint2[1]);
                            spanOuterMin = Math.Min(outer.Dim.ExtPoint1[1], outer.Dim.ExtPoint2[1]);
                            spanOuterMax = Math.Max(outer.Dim.ExtPoint1[1], outer.Dim.ExtPoint2[1]);
                        }

                        if (spanOuterMin <= spanInnerMin + 15.0 && spanOuterMax >= spanInnerMax - 15.0)
                        {
                            relations.Add(new AssemblyRelationNode
                            {
                                SourceCluster = inner.Cluster.ClusterId,
                                TargetCluster = outer.Cluster.ClusterId,
                                RelationType = "ENCLOSING_FRAME",
                                ContactPoint = new[] { Math.Round(inner.Dim.ExtPoint1[0], 2), Math.Round(inner.Dim.ExtPoint1[1], 2) },
                                Rule = $"Kích thước phủ bì ({outer.Dim.Measurement:F1}mm) bao trùm kích thước lọt lòng ({inner.Dim.Measurement:F1}mm). Khi kích thước lọt lòng thay đổi delta, kích thước phủ bì phải tăng/giảm cùng delta."
                            });
                        }
                    }
                }
            }

            // 4. Phân tích VÀNH TRÒN ĐỒNG TÂM & TOUCH_JOINT HƯỚNG TÂM (Circle + Arc chia đoạn + Polyline cong Bulge)
            var ringGroups = new List<(Point3d Center, double MinR, double MaxR, List<PartOccurrenceNode> Owners)>();
            foreach (var cv in allCurves)
            {
                Point3d? ringCenter = null;
                double? ringRadius = null;

                if (cv is Circle c && c.Radius >= 50.0)
                {
                    ringCenter = c.Center;
                    ringRadius = c.Radius;
                }
                else if (cv is Arc arc && arc.Radius >= 50.0)
                {
                    ringCenter = arc.Center;
                    ringRadius = arc.Radius;
                }
                else if (cv is Polyline pl && TryGetConcentricBulgeInfo(pl, out Point3d plCenter, out double plRadius))
                {
                    ringCenter = plCenter;
                    ringRadius = plRadius;
                }

                if (!ringCenter.HasValue || !ringRadius.HasValue || ringRadius.Value < 50.0)
                    continue;

                var ownerCluster = clusters.FirstOrDefault(cl => cl.GeometryHandles.Contains(cv.Handle.ToString()));
                var existing = ringGroups.FirstOrDefault(g => g.Center.DistanceTo(ringCenter.Value) <= 2.0);
                if (existing.Owners != null)
                {
                    int idx = ringGroups.IndexOf(existing);
                    double newMin = Math.Min(existing.MinR, ringRadius.Value);
                    double newMax = Math.Max(existing.MaxR, ringRadius.Value);
                    if (ownerCluster != null && !existing.Owners.Any(o => o.ClusterId == ownerCluster.ClusterId))
                        existing.Owners.Add(ownerCluster);
                    ringGroups[idx] = (existing.Center, newMin, newMax, existing.Owners);
                }
                else
                {
                    var owners = new List<PartOccurrenceNode>();
                    if (ownerCluster != null) owners.Add(ownerCluster);
                    ringGroups.Add((ringCenter.Value, ringRadius.Value, ringRadius.Value, owners));
                }
            }

            foreach (var rg in ringGroups)
            {
                if (rg.Owners.Count == 0) continue;
                var primaryRingCluster = rg.Owners[0];

                foreach (var cl in clusters)
                {
                    if (rg.Owners.Any(o => o.ClusterId == cl.ClusterId)) continue;
                    if (!string.IsNullOrEmpty(primaryRingCluster.SheetId) && !string.IsNullOrEmpty(cl.SheetId) && primaryRingCluster.SheetId != cl.SheetId)
                        continue;

                    bool touchesInnerRing = false;
                    Point3d contactPt = Point3d.Origin;
                    foreach (var cv in clusterCurves[cl.ClusterId])
                    {
                        if (cv is not Line) continue;
                        double ds = cv.StartPoint.DistanceTo(rg.Center);
                        double de = cv.EndPoint.DistanceTo(rg.Center);
                        if (Math.Abs(ds - rg.MinR) <= 2.0)
                        {
                            touchesInnerRing = true;
                            contactPt = cv.StartPoint;
                            break;
                        }
                        if (Math.Abs(de - rg.MinR) <= 2.0)
                        {
                            touchesInnerRing = true;
                            contactPt = cv.EndPoint;
                            break;
                        }
                    }

                    if (touchesInnerRing)
                    {
                        relations.Add(new AssemblyRelationNode
                        {
                            SourceCluster = primaryRingCluster.ClusterId,
                            TargetCluster = cl.ClusterId,
                            RelationType = "CONCENTRIC_RING_TOUCH_JOINT",
                            ContactPoint = new[] { Math.Round(contactPt.X, 2), Math.Round(contactPt.Y, 2) },
                            Rule = $"Khi vành tròn {primaryRingCluster.ClusterId} (tâm [{rg.Center.X:F1},{rg.Center.Y:F1}]) thay đổi bán kính deltaR, sử dụng RADIAL_SCALE giữ cố định tâm vành và kéo/rút hai đầu {cl.ClusterId} chạm vành trong thêm deltaR (tổng chiều dài thay đổi 2*deltaR)."
                        });
                    }
                }
            }

            return relations;
        }

        /// <summary>
        /// Gom toàn bộ Circle, Arc chia đoạn (90°/180°), Polyline cong có Bulge, lỗ PCD và Dim cung quanh tâm bàn.
        /// </summary>
        public AIDWGEditor.DimensionEngine.Editor.RadialResizeOperation BuildRadialResizeOperation(
            Point3d tableCenter,
            double deltaRadius,
            IEnumerable<Entity> sheetEntities,
            double maxRingRadius = 700.0)
        {
            var radialOp = new AIDWGEditor.DimensionEngine.Editor.RadialResizeOperation
            {
                Center = new[] { tableCenter.X, tableCenter.Y },
                DeltaRadius = deltaRadius
            };

            foreach (Entity ent in sheetEntities)
            {
                string h = ent.Handle.ToString();
                if (ent is Circle c && c.Center.DistanceTo(tableCenter) < 1.5 && c.Radius > 50.0)
                {
                    radialOp.ConcentricCurveHandles.Add(h);
                }
                else if (ent is Arc arc && arc.Center.DistanceTo(tableCenter) < 1.5 && arc.Radius > 50.0)
                {
                    radialOp.ConcentricCurveHandles.Add(h);
                }
                else if (ent is Polyline pl && IsConcentricBulgePolyline(pl, tableCenter, 1.5))
                {
                    radialOp.ConcentricCurveHandles.Add(h);
                }
                else if (ent is Circle hole && hole.Radius <= 15.0)
                {
                    double d = hole.Center.DistanceTo(tableCenter);
                    bool onCrossbarAxis = Math.Abs(hole.Center.X - tableCenter.X) <= 25.0 || Math.Abs(hole.Center.Y - tableCenter.Y) <= 25.0;
                    if (!onCrossbarAxis && d >= 50.0 && d <= maxRingRadius + 30.0)
                    {
                        radialOp.RadialHoleHandles.Add(h);
                    }
                }
                else if (ent is ArcDimension arcd && arcd.CenterPoint.DistanceTo(tableCenter) < 2.0)
                {
                    radialOp.RadialDimHandles.Add(h);
                }
                else if (ent is RadialDimension radd && radd.Center.DistanceTo(tableCenter) < 2.0)
                {
                    radialOp.RadialDimHandles.Add(h);
                }
                else if (ent is AlignedDimension ad)
                {
                    double d1 = ad.XLine1Point.DistanceTo(tableCenter);
                    double d2 = ad.XLine2Point.DistanceTo(tableCenter);
                    double chord = ad.XLine1Point.DistanceTo(ad.XLine2Point);
                    if (Math.Abs(d1 - d2) <= 20.0 && d1 >= 50.0 && d1 <= maxRingRadius + 30.0 && chord > 5.0 && chord < 1.95 * d1)
                    {
                        radialOp.RadialDimHandles.Add(h);
                    }
                }
            }

            return radialOp;
        }

        private bool IsConcentricBulgePolyline(Polyline pl, Point3d center, double tol)
        {
            if (pl.NumberOfVertices < 2) return false;
            bool hasBulgeArc = false;
            for (int i = 0; i < pl.NumberOfVertices; i++)
            {
                if (Math.Abs(pl.GetBulgeAt(i)) > 1e-4)
                {
                    var segType = pl.GetSegmentType(i);
                    if (segType == SegmentType.Arc)
                    {
                        var arc2d = pl.GetArcSegment2dAt(i);
                        var arcCenter = new Point3d(arc2d.Center.X, arc2d.Center.Y, center.Z);
                        if (arcCenter.DistanceTo(center) <= tol && arc2d.Radius > 50.0)
                        {
                            hasBulgeArc = true;
                        }
                        else
                        {
                            return false;
                        }
                    }
                }
            }
            return hasBulgeArc;
        }

        private bool TryGetConcentricBulgeInfo(Polyline pl, out Point3d center, out double radius)
        {
            center = Point3d.Origin;
            radius = 0.0;
            for (int i = 0; i < pl.NumberOfVertices; i++)
            {
                if (Math.Abs(pl.GetBulgeAt(i)) > 1e-4 && pl.GetSegmentType(i) == SegmentType.Arc)
                {
                    var arc2d = pl.GetArcSegment2dAt(i);
                    if (arc2d.Radius >= 50.0)
                    {
                        center = new Point3d(arc2d.Center.X, arc2d.Center.Y, 0.0);
                        radius = arc2d.Radius;
                        return true;
                    }
                }
            }
            return false;
        }

        private bool BBoxesTouch(BoundingBox2D b1, BoundingBox2D b2, double tol)
        {
            return b1.Min[0] <= b2.Max[0] + tol && b1.Max[0] >= b2.Min[0] - tol &&
                   b1.Min[1] <= b2.Max[1] + tol && b1.Max[1] >= b2.Min[1] - tol;
        }

        private bool IsInsideBBox(Point3d pt, BoundingBox2D bbox, double tol)
        {
            return pt.X >= bbox.Min[0] - tol && pt.X <= bbox.Max[0] + tol &&
                   pt.Y >= bbox.Min[1] - tol && pt.Y <= bbox.Max[1] + tol;
        }
    }
}
