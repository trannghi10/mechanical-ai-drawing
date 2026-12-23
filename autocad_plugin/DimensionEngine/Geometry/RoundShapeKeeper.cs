using System;
using System.Collections.Generic;
using System.Linq;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Đĩa, mặt bàn, bích tròn vẽ bằng nhiều đoạn thẳng ngắn (hoặc đường tròn nhỏ theo tỉ lệ bản vẽ): lệnh kéo theo một phương biến nó
    /// thành hình bầu dục, hoặc đường tròn đứng yên trong khi số đo đã đổi. Chụp các hình tròn trước khi sửa; sau khi sửa, hình
    /// nào không còn tròn, hoặc có số đo đúng bằng đường kính của nó vừa đổi, thì vẽ lại thành hình tròn đúng cỡ mới.
    /// </summary>
    internal sealed class RoundShapeKeeper
    {
        private sealed class Shape
        {
            public ObjectId Id;
            public Point2d C;
            public double R, W, H;       // W, H: bề rộng / cao gốc (hình nhiều đoạn thẳng lệch nhau vài phần nghìn)
            public List<Point2d>? Pts;   // null = Circle
        }

        private sealed class Feet
        {
            public ObjectId Dim;
            public Point3d A, B;
            public Vector3d Axis;
        }

        private readonly List<Shape> _shapes = new();
        private readonly List<(ObjectId Id, List<Point2d> Pts)> _rims = new();   // đoạn viền rời, có thể nằm trùng trên một hình tròn
        private readonly List<Feet> _feet = new();
        private readonly List<Feet> _all = new();   // mọi kích thước thẳng, để đặt lại chân trên vòng tròn mới

        private static List<Point2d> Points(Polyline p)
        {
            var pts = new List<Point2d>(p.NumberOfVertices);
            for (int i = 0; i < p.NumberOfVertices; i++) pts.Add(p.GetPoint2dAt(i));
            return pts;
        }

        private static (Point2d C, double W, double H) Box(List<Point2d> p)
        {
            double x0 = p.Min(q => q.X), x1 = p.Max(q => q.X), y0 = p.Min(q => q.Y), y1 = p.Max(q => q.Y);
            return (new Point2d((x0 + x1) * 0.5, (y0 + y1) * 0.5), x1 - x0, y1 - y0);
        }

        private static bool IsRound(List<Point2d> p, Point2d c, double r) =>
            r > 1e-6 && p.All(q => Math.Abs(q.GetDistanceTo(c) - r) <= 0.01 * r);

        private static bool TryFeet(DBObject? o, out Point3d a, out Point3d b, out Vector3d axis)
        {
            a = b = Point3d.Origin;
            axis = Vector3d.XAxis;
            if (o is RotatedDimension rd)
            {
                a = rd.XLine1Point; b = rd.XLine2Point;
                axis = new Vector3d(Math.Cos(rd.Rotation), Math.Sin(rd.Rotation), 0);
                return true;
            }
            if (o is AlignedDimension ad && ad.XLine1Point.DistanceTo(ad.XLine2Point) > 1e-6)
            {
                a = ad.XLine1Point; b = ad.XLine2Point;
                axis = (b - a).GetNormal();
                return true;
            }
            return false;
        }

        public static RoundShapeKeeper Capture(Transaction tr, BlockTableRecord msp, IEnumerable<ObjectId> editedDims)
        {
            var k = new RoundShapeKeeper();
            foreach (var id in editedDims.Distinct())
                if (!id.IsErased && TryFeet(tr.GetObject(id, OpenMode.ForRead), out var a, out var b, out var ax))
                    k._feet.Add(new Feet { Dim = id, A = a, B = b, Axis = ax });
            if (k._feet.Count == 0) return k;
            foreach (ObjectId id in msp)
            {
                if (id.IsErased) continue;
                switch (tr.GetObject(id, OpenMode.ForRead))
                {
                    case Dimension dim when TryFeet(dim, out var da, out var db, out var dx):
                        k._all.Add(new Feet { Dim = id, A = da, B = db, Axis = dx });
                        break;
                    case Circle c:
                        k._shapes.Add(new Shape { Id = id, C = new Point2d(c.Center.X, c.Center.Y), R = c.Radius });
                        break;
                    case Polyline p when p.NumberOfVertices >= 12 && !p.HasBulges &&
                                         (p.Closed || p.GetPoint2dAt(0).GetDistanceTo(p.GetPoint2dAt(p.NumberOfVertices - 1)) < 1e-4):
                        var pts = Points(p);
                        var (bc, w, h) = Box(pts);
                        double r = (w + h) * 0.25;
                        if (Math.Abs(w - h) <= 0.01 * r && IsRound(pts, bc, r)) k._shapes.Add(new Shape { Id = id, C = bc, R = r, W = w, H = h, Pts = pts });
                        break;
                    case Polyline q when q.NumberOfVertices >= 3 && !q.HasBulges && !q.Closed:
                        k._rims.Add((id, Points(q)));
                        break;
                }
            }
            return k;
        }

        /// <summary>Hệ số to ra nếu có số đo vừa đổi mà hai chân nằm đúng hai mép của hình tròn này.</summary>
        private double? DrivenScale(Transaction tr, Shape s)
        {
            foreach (var f in _feet)
            {
                if (!Measures(f, s)) continue;
                if (f.Dim.IsErased || !TryFeet(tr.GetObject(f.Dim, OpenMode.ForRead), out var na, out var nb, out _)) continue;
                double now = Math.Abs((nb - na).DotProduct(f.Axis)), old = Math.Abs((f.B - f.A).DotProduct(f.Axis));
                if (Math.Abs(now - old) > 1e-4 && now > 1e-3) return now / old;
            }
            return null;
        }

        /// <summary>Hai chân kích thước nằm đúng hai mép của hình tròn và ở ngay cạnh nó (không phải tờ khác tình cờ thẳng hàng).</summary>
        private static bool Measures(Feet f, Shape s)
        {
            double a = f.A.GetAsVector().DotProduct(f.Axis), b = f.B.GetAsVector().DotProduct(f.Axis);
            var cv = new Vector3d(s.C.X, s.C.Y, 0);
            double c = cv.DotProduct(f.Axis), tol = Math.Max(0.02, 0.01 * s.R);
            if (Math.Abs(Math.Abs(b - a) - 2 * s.R) > tol || Math.Abs((a + b) * 0.5 - c) > tol) return false;
            var perp = new Vector3d(-f.Axis.Y, f.Axis.X, 0);
            double pc = cv.DotProduct(perp);
            return Math.Min(Math.Abs(f.A.GetAsVector().DotProduct(perp) - pc), Math.Abs(f.B.GetAsVector().DotProduct(perp) - pc)) <= 1.6 * s.R;
        }

        /// <summary>Đặt hai chân kích thước đúng hai mép của vòng tròn mới (chân cũ bám một đoạn thẳng nghiêng ở mép nên lệch vài phần nghìn).</summary>
        private void PlaceFeet(Transaction tr, Shape s, Point2d c, double k, HashSet<ObjectId> modifiedIds, HashSet<ObjectId> placed)
        {
            foreach (var f in _all)
            {
                if (f.Dim.IsErased || placed.Contains(f.Dim) || !Measures(f, s)) continue;
                var perp = new Vector3d(-f.Axis.Y, f.Axis.X, 0);
                // Số đo có lệnh sửa riêng: giữ đúng số vừa đặt; số đo khác: to ra cùng hệ số với vòng tròn
                double half = Math.Abs((f.B - f.A).DotProduct(f.Axis)) * 0.5 * k;
                if (_feet.Any(x => x.Dim == f.Dim) && TryFeet(tr.GetObject(f.Dim, OpenMode.ForRead), out var ca, out var cb, out _))
                {
                    double set = Math.Abs((cb - ca).DotProduct(f.Axis)) * 0.5;
                    if (Math.Abs(set - half) <= 0.01 * s.R) half = set;
                }
                Point3d At(Point3d old)
                {
                    var v = old - new Point3d(s.C.X, s.C.Y, old.Z);
                    double along = v.DotProduct(f.Axis), off = v.DotProduct(perp);
                    double grow = Math.Abs(off) >= 0.95 * s.R ? Math.Sign(off) * s.R * (k - 1) : 0.0;
                    return new Point3d(c.X, c.Y, old.Z) + f.Axis * (Math.Sign(along) * half) + perp * (off + grow);
                }
                var d = (Dimension)tr.GetObject(f.Dim, OpenMode.ForWrite);
                if (d is RotatedDimension rd) { rd.XLine1Point = At(f.A); rd.XLine2Point = At(f.B); }
                else if (d is AlignedDimension ad) { ad.XLine1Point = At(f.A); ad.XLine2Point = At(f.B); }
                d.RecomputeDimensionBlock(true);
                d.RecordGraphicsModified(true);
                modifiedIds.Add(f.Dim);
                placed.Add(f.Dim);
            }
        }

        /// <summary>Đoạn viền rời nằm trùng trên hình tròn vừa đổi cỡ: to ra cùng hình tròn, nếu không viền bị tách đôi.</summary>
        private void PlaceRims(Transaction tr, Shape s, Point2d c, double k, HashSet<ObjectId> modifiedIds)
        {
            foreach (var (id, pts) in _rims)
            {
                // nằm trọn trên viền, hoặc đường cong có cả hai đầu chạm viền
                bool On(Point2d q) => Math.Abs(q.GetDistanceTo(s.C) - s.R) <= 0.003 * s.R;
                if (id.IsErased || !On(pts[0]) || !On(pts[^1]) || !pts.All(q => q.GetDistanceTo(s.C) <= 1.003 * s.R)) continue;
                if (tr.GetObject(id, OpenMode.ForRead) is not Polyline p || p.NumberOfVertices != pts.Count) continue;
                p.UpgradeOpen();
                for (int i = 0; i < pts.Count; i++) p.SetPointAt(i, c + (pts[i] - s.C) * k);
                p.RecordGraphicsModified(true);
                modifiedIds.Add(id);
            }
        }

        public void Restore(Transaction tr, HashSet<ObjectId> modifiedIds, HashSet<ObjectId> placedDims, List<ChangeSummaryEntry> summary)
        {
            foreach (var s in _shapes)
            {
                if (s.Id.IsErased) continue;
                var e = tr.GetObject(s.Id, OpenMode.ForRead);
                double k;
                Point2d c;
                if (e is Circle ci)
                {
                    if (Math.Abs(ci.Radius - s.R) > 1e-6) continue;   // bộ giải đã đổi bán kính
                    var d = DrivenScale(tr, s);
                    if (d == null) continue;
                    k = d.Value;
                    c = new Point2d(ci.Center.X, ci.Center.Y);
                    ci.UpgradeOpen();
                    ci.Radius = s.R * k;
                    ci.RecordGraphicsModified(true);
                }
                else if (e is Polyline p && s.Pts != null && p.NumberOfVertices == s.Pts.Count)
                {
                    var now = Points(p);
                    var (bc, w, h) = Box(now);
                    double dw = w - s.W, dh = h - s.H;
                    var shift = bc - s.C;
                    bool still = true;
                    for (int i = 0; i < now.Count && still; i++) still = (now[i] - s.Pts[i] - shift).Length <= 1e-6;
                    var d = DrivenScale(tr, s);
                    if (still && d == null) continue;
                    double grow = Math.Abs(dw) >= Math.Abs(dh) ? dw : dh;
                    // Hình tròn nhỏ nằm giữa vùng kéo (lỗ, trục) giữ nguyên cỡ như đường tròn thật; đĩa gần bằng vùng kéo thì to ra theo
                    double span = _feet.Max(f => Math.Abs((f.B - f.A).DotProduct(f.Axis)) <= 4 * s.R ? Math.Abs((f.B - f.A).DotProduct(f.Axis)) : 0.0);
                    // (thanh mảnh vắt qua giữa một đĩa lớn dày lên thì đĩa cũng giữ nguyên cỡ)
                    k = d ?? (span > 0 && 2 * s.R >= 0.6 * span && 2 * s.R <= 1.5 * span ? (2 * s.R + grow) / (2 * s.R) : 1.0);
                    if (k <= 1e-3) continue;
                    c = bc;
                    p.UpgradeOpen();
                    for (int i = 0; i < s.Pts.Count; i++) p.SetPointAt(i, c + (s.Pts[i] - s.C) * k);
                    p.RecordGraphicsModified(true);
                }
                else continue;
                modifiedIds.Add(s.Id);
                if (Math.Abs(k - 1) * s.R > 1e-6)
                {
                    PlaceFeet(tr, s, c, k, modifiedIds, placedDims);
                    PlaceRims(tr, s, c, k, modifiedIds);
                }
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = s.Id.Handle.ToString(),
                    EntityType = e.GetType().Name,
                    ChangeType = "Round Shape Kept",
                    BeforeValue = $"Ø{2 * s.R:F2}",
                    AfterValue = $"Ø{2 * s.R * k:F2}"
                });
            }
        }
    }
}