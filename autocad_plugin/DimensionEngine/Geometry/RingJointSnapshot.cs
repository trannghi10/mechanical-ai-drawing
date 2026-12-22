using System;
using System.Collections.Generic;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Mối ghép bậc ở đầu cung 1/4 vòng (đầu cung cách trục 5 / 15 mm, vài nét ngắn nối các đầu cung): đổi đường kính thì cả
    /// mối ghép tịnh tiến theo trục, kích thước bậc giữ nguyên. Đổi bán kính mà giữ góc làm bậc co theo tỉ lệ và nét ghép hở.
    /// </summary>
    internal sealed class RingJointSnapshot
    {
        private readonly List<(Arc Arc, bool AtStart, Vector3d Axis, double Off, Point3d Old)> _ends = new();
        private readonly List<(Line Line, Vector3d Axis, Point3d S, Point3d E)> _lines = new();
        private Point3d _center;

        private static bool AxisOf(Point3d p, Point3d c, double limit, out Vector3d axis, out double off)
        {
            Vector3d v = p - c;
            bool horiz = Math.Abs(v.X) >= Math.Abs(v.Y);
            axis = horiz ? Vector3d.XAxis * Math.Sign(v.X) : Vector3d.YAxis * Math.Sign(v.Y);
            // độ lệch theo chiều dương lượng giác quanh trục
            off = v.DotProduct(new Vector3d(-axis.Y, axis.X, 0));
            return Math.Abs(off) <= limit;
        }

        public static RingJointSnapshot Capture(List<Entity> ents, Point3d center, double innerR, double outerR)
        {
            var snap = new RingJointSnapshot { _center = center };
            double limit = Math.Max(16.0, Math.Min(40.0, 0.7 * Math.Abs(outerR - innerR)));
            foreach (var e in ents)
            {
                if (e is not Arc a || a.IsErased || a.Radius <= 40.0 || a.Radius < innerR * 0.9 || a.Radius > outerR * 1.1) continue;
                if (a.Center.DistanceTo(center) > 0.5 || a.Normal.Z < 0.5) continue;
                if (AxisOf(a.StartPoint, center, limit, out var x1, out double o1)) snap._ends.Add((a, true, x1, o1, a.StartPoint));
                if (AxisOf(a.EndPoint, center, limit, out var x2, out double o2)) snap._ends.Add((a, false, x2, o2, a.EndPoint));
            }
            if (snap._ends.Count == 0) return snap;
            var pending = new List<Line>();
            foreach (var e in ents)
                if (e is Line l && !l.IsErased && l.Length <= 40.0 && l.StartPoint.DistanceTo(center) >= innerR * 0.9 &&
                    l.EndPoint.DistanceTo(center) >= innerR * 0.9) pending.Add(l);
            // Nét của mối ghép: chạm một đầu cung, hoặc chạm một nét đã thuộc mối ghép
            var joints = snap._ends.ConvertAll(x => (x.Old, x.Axis));
            bool grew = true;
            while (grew)
            {
                grew = false;
                for (int i = pending.Count - 1; i >= 0; i--)
                {
                    var l = pending[i];
                    int k = joints.FindIndex(q => q.Old.DistanceTo(l.StartPoint) <= 0.3 || q.Old.DistanceTo(l.EndPoint) <= 0.3);
                    if (k < 0) continue;
                    var ax = joints[k].Axis;
                    pending.RemoveAt(i);
                    snap._lines.Add((l, ax, l.StartPoint, l.EndPoint));
                    joints.Add((l.StartPoint, ax));
                    joints.Add((l.EndPoint, ax));
                    grew = true;
                }
            }
            if (snap._lines.Count == 0) snap._ends.Clear();   // không có mối ghép: cung giữ góc như cũ
            return snap;
        }

        public void Apply(double deltaR, HashSet<ObjectId> modifiedIds)
        {
            if (Math.Abs(deltaR) >= 1e-6) Apply(_ => deltaR, modifiedIds);
        }

        /// <summary>Độ dời theo từng bán kính: đổi độ dày vành thì cung trong dời nhiều, vòng tâm lỗ dời nửa, cung ngoài đứng yên.</summary>
        public void Apply(Func<double, double> deltaAt, HashSet<ObjectId> modifiedIds)
        {
            var moved = new List<(Point3d Old, Point3d New)>();
            foreach (var x in _ends)
            {
                // chỉ đầu cung có nét ghép chạm vào
                if (!_lines.Exists(l => l.S.DistanceTo(x.Old) <= 0.3 || l.E.DistanceTo(x.Old) <= 0.3)) continue;
                if (x.Arc.IsErased || Math.Abs(x.Off) >= x.Arc.Radius) continue;
                double ang = Math.Atan2(x.Axis.Y, x.Axis.X) + Math.Asin(x.Off / x.Arc.Radius);
                if (ang < 0) ang += 2.0 * Math.PI;
                if (!x.Arc.IsWriteEnabled) x.Arc.UpgradeOpen();
                if (x.AtStart) x.Arc.StartAngle = ang; else x.Arc.EndAngle = ang;
                moved.Add((x.Old, x.AtStart ? x.Arc.StartPoint : x.Arc.EndPoint));
            }
            foreach (var l in _lines)
            {
                if (l.Line.IsErased) continue;
                Point3d Map(Point3d p)
                {
                    int k = moved.FindIndex(m => m.Old.DistanceTo(p) <= 0.3);
                    return k >= 0 ? moved[k].New + (p - moved[k].Old) : p + l.Axis * deltaAt(p.DistanceTo(_center));
                }
                if (!l.Line.IsWriteEnabled) l.Line.UpgradeOpen();
                l.Line.StartPoint = Map(l.S);
                l.Line.EndPoint = Map(l.E);
                l.Line.RecordGraphicsModified(true);
                modifiedIds.Add(l.Line.ObjectId);
            }
        }
    }
}
