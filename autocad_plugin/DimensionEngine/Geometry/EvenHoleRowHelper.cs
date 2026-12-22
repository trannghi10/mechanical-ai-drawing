using System;
using System.Collections.Generic;
using System.Linq;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Hàng lỗ chia đều ghi bằng chuỗi kích thước "54 | 220 | 220 | 220 | 220 | 54": khi thanh dài/ngắn lại, mỗi tờ có thể
    /// bị kéo tại chỗ khác nhau (tờ này 173 đều, tờ kia chỉ ô đầu 220 -> 32, tờ khác 54 -> 148). Sau khi mọi lệnh kéo xong,
    /// chia đều lại theo hai mép mới và giữ nguyên khoảng cách mép - lỗ, để mọi tờ cho cùng một kết quả.
    /// </summary>
    public static class EvenHoleRowHelper
    {
        private const double Tol = 0.12;

        private sealed class Row
        {
            public List<ObjectId> Dims = new();          // theo thứ tự dọc trục
            public List<bool> Flipped = new();           // chân 1 nằm phía sau chân 2
            public Vector3d Axis;
            public double Margin;
            public double Total;
            public List<List<ObjectId>> Holes = new();   // mỗi vị trí lỗ: các nét (tròn, tâm, block nhỏ) và tâm gốc
            public List<List<double>> Offsets = new();   // lệch dọc trục của từng nét so với tâm lỗ (thân, mũ vít vẽ hai bên tâm)
            public List<BlockRow> Blocks = new();        // lỗ nằm bên trong block của cả thanh
        }

        private sealed class BlockRow
        {
            public ObjectId Ref;
            public List<double> Lanes = new();           // toạ độ ngang trục của hàng lỗ, tính trong block
            public double GapLo, GapHi;                  // mép block so với hai đầu chuỗi: block có thật sự đổi dài theo không
        }

        public sealed class Snapshot
        {
            internal readonly List<object> Rows = new();
        }

        private static double Proj(Point3d p, Vector3d a) => p.GetAsVector().DotProduct(a);

        private static double? CenterOf(Entity e, Vector3d axis)
        {
            if (e is Circle c) return Proj(c.Center, axis);
            if (e.Bounds == null) return null;
            var x = e.GeometricExtents;
            return (Proj(x.MinPoint, axis) + Proj(x.MaxPoint, axis)) * 0.5;
        }

        public static Snapshot Capture(Database db, Transaction tr, HashSet<string> editedDims)
        {
            var snap = new Snapshot();
            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var msp = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);
            var dims = new List<(ObjectId Id, bool Vert, double Lo, double Hi, double Line, bool Flip, double FootQ, bool Edited)>();
            var small = new List<(ObjectId Id, Point3d C, double Size, bool IsHole)>();
            var bodies = new List<BlockReference>();
            foreach (ObjectId id in msp)
            {
                if (id.IsErased || tr.GetObject(id, OpenMode.ForRead) is not Entity e) continue;
                if (e is RotatedDimension rd)
                {
                    double ang = Math.Abs(Math.Sin(rd.Rotation));
                    bool vert = ang > 0.99999;
                    if (!vert && ang > 1e-4) continue;
                    double a = vert ? rd.XLine1Point.Y : rd.XLine1Point.X, b = vert ? rd.XLine2Point.Y : rd.XLine2Point.X;
                    double q = vert ? (rd.XLine1Point.X + rd.XLine2Point.X) * 0.5 : (rd.XLine1Point.Y + rd.XLine2Point.Y) * 0.5;
                    if (!string.IsNullOrEmpty(rd.DimensionText) && !rd.DimensionText.Contains("<>")) continue;
                    dims.Add((id, vert, Math.Min(a, b), Math.Max(a, b), vert ? rd.DimLinePoint.X : rd.DimLinePoint.Y, a > b, q,
                              editedDims.Contains(rd.Handle.ToString())));
                }
                else if (e is Circle c && c.Radius <= 15.0)
                    small.Add((id, c.Center, c.Radius * 2, true));
                else if ((e is Line || e is Polyline || e is Arc || e is BlockReference) && e.Bounds != null)
                {
                    var x = e.GeometricExtents;
                    double w = x.MaxPoint.X - x.MinPoint.X, h = x.MaxPoint.Y - x.MinPoint.Y;
                    if (Math.Max(w, h) > 40.0)
                    {
                        if (e is BlockReference body) bodies.Add(body);
                        continue;
                    }
                    small.Add((id, x.MinPoint + (x.MaxPoint - x.MinPoint) * 0.5, Math.Max(w, h),
                               e is BlockReference br && HasSmallCircle(tr, br)));
                }
            }

            foreach (var lineGroup in dims.GroupBy(d => (d.Vert, Math.Round(d.Line, 1))))
            {
                var ds = lineGroup.OrderBy(d => d.Lo).ToList();
                int i = 0;
                while (i < ds.Count)
                {
                    int j = i;
                    while (j + 1 < ds.Count && Math.Abs(ds[j + 1].Lo - ds[j].Hi) <= Tol) j++;
                    var chain = ds.GetRange(i, j - i + 1);
                    i = j + 1;
                    if (chain.Count < 4 || chain.Any(d => d.Edited)) continue;   // từ 3 lỗ (155|740|740|155) trở lên
                    double m0 = chain[0].Hi - chain[0].Lo, m1 = chain[^1].Hi - chain[^1].Lo;
                    var pit = chain.Skip(1).Take(chain.Count - 2).Select(d => d.Hi - d.Lo).ToList();
                    if (Math.Abs(m0 - m1) > Tol || pit.Max() - pit.Min() > Tol || Math.Abs(pit[0] - m0) < 0.5) continue;

                    bool vert = chain[0].Vert;
                    var axis = vert ? Vector3d.YAxis : Vector3d.XAxis;
                    double total = chain[^1].Hi - chain[0].Lo;
                    double footQ = chain.Average(d => d.FootQ);
                    var xs = chain.Take(chain.Count - 1).Select(d => d.Hi).ToList();
                    double Q(Point3d p) => vert ? p.X : p.Y;
                    double A(Point3d p) => vert ? p.Y : p.X;
                    var row = new Row { Axis = axis, Margin = m0, Total = total, Dims = chain.Select(d => d.Id).ToList(), Flipped = chain.Select(d => d.Flip).ToList() };

                    // Mọi hàng lỗ đủ số lỗ tại đúng các toạ độ này (mặt trước, mặt sau, hình chiếu gióng thẳng)
                    var at = xs.Select(x => small.Where(s => Math.Abs(A(s.C) - x) <= Tol && Math.Abs(Q(s.C) - footQ) <= total).ToList()).ToList();
                    var lanes = at[0].Where(s => s.IsHole).Select(s => Q(s.C))
                        .Where(q => at.All(l => l.Any(s => s.IsHole && Math.Abs(Q(s.C) - q) <= 8.0))).ToList();   // lỗ vẽ lệch hàng vài mm vẫn là một hàng
                    // Hình chiếu cạnh không thấy lỗ tròn, chỉ có nét tâm giống hệt nhau tại đúng mọi vị trí lỗ
                    lanes.AddRange(at[0].Where(s => !s.IsHole && at.All(l => l.Any(t => !t.IsHole && Math.Abs(Q(t.C) - Q(s.C)) <= 0.3 && Math.Abs(t.Size - s.Size) <= 0.2)))
                        .Select(s => Q(s.C)).ToList());
                    foreach (var body in bodies)
                    {
                        var br = TryCaptureBlock(tr, body, axis, xs, chain[0].Lo, chain[^1].Hi, footQ, total);
                        if (br != null) row.Blocks.Add(br);
                    }
                    if (lanes.Count == 0 && row.Blocks.Count == 0) continue;
                    // Vít / vòng đệm vẽ hai bên tâm lỗ: cùng độ lệch, cùng cỡ, lặp lại ở ít nhất hai lỗ thì đi theo lỗ
                    double side = Math.Min(10.0, 0.4 * Math.Min(m0, pit.Min()));
                    var near = xs.Select(x => small.Where(s => Math.Abs(A(s.C) - x) > Tol && Math.Abs(A(s.C) - x) <= side &&
                                                               lanes.Any(q => Math.Abs(Q(s.C) - q) <= 15.0)).ToList()).ToList();
                    for (int k = 0; k < xs.Count; k++)
                    {
                        var hit = at[k].Where(s => lanes.Any(q => Math.Abs(Q(s.C) - q) <= (s.IsHole ? 8.0 : 15.0))).ToList();
                        foreach (var s in near[k])
                        {
                            double off = A(s.C) - xs[k];
                            bool repeated = Enumerable.Range(0, xs.Count).Any(o => o != k && near[o].Any(t =>
                                Math.Abs(A(t.C) - xs[o] - off) <= 0.1 && Math.Abs(Q(t.C) - Q(s.C)) <= 0.3 && Math.Abs(t.Size - s.Size) <= 0.2));
                            if (repeated) hit.Add(s);
                        }
                        row.Holes.Add(hit.Select(s => s.Id).ToList());
                        row.Offsets.Add(hit.Select(s => Math.Abs(A(s.C) - xs[k]) <= Tol ? 0.0 : A(s.C) - xs[k]).ToList());
                    }
                    snap.Rows.Add(row);
                }
            }
            return snap;
        }

        /// <summary>Trục của hàng lỗ trong hệ toạ độ block; null khi block xoay nghiêng hoặc co giãn lệch.</summary>
        private static (Matrix3d ToWorld, bool AlongX, double Scale)? LocalFrame(BlockReference br, Vector3d axis)
        {
            var m = br.BlockTransform;
            if (Math.Abs(m.GetDeterminant()) < 1e-12) return null;
            var loc = axis.TransformBy(m.Inverse());
            if (loc.Length < 1e-9) return null;
            double scale = 1.0 / loc.Length;
            var u = loc.GetNormal();
            if (Math.Abs(u.X) < 0.99999 && Math.Abs(u.Y) < 0.99999) return null;
            return (m, Math.Abs(u.X) > 0.5, scale);
        }

        private static BlockRow? TryCaptureBlock(Transaction tr, BlockReference br, Vector3d axis, List<double> xs, double lo, double hi,
                                                 double footQ, double total)
        {
            if (br.Bounds == null) return null;
            var x = br.GeometricExtents;
            bool vert = Math.Abs(axis.Y) > 0.5;
            double bLo = vert ? x.MinPoint.Y : x.MinPoint.X, bHi = vert ? x.MaxPoint.Y : x.MaxPoint.X;
            double q0 = vert ? x.MinPoint.X : x.MinPoint.Y, q1 = vert ? x.MaxPoint.X : x.MaxPoint.Y;
            if (bLo > xs[0] || bHi < xs[^1] || q0 - total > footQ || q1 + total < footQ) return null;
            var btr = (BlockTableRecord)tr.GetObject(br.BlockTableRecord, OpenMode.ForRead);
            if (btr.IsFromExternalReference || btr.IsLayout) return null;
            if (LocalFrame(br, axis) is not { } fr) return null;
            var holes = new List<(double A, double Q)>();
            foreach (ObjectId id in btr)
                if (tr.GetObject(id, OpenMode.ForRead) is Circle c && c.Radius * fr.Scale <= 15.0)
                    holes.Add((Proj(c.Center.TransformBy(fr.ToWorld), axis), fr.AlongX ? c.Center.Y : c.Center.X));
            if (holes.Count < xs.Count) return null;
            double tolQ = 8.0 / fr.Scale;
            var lanes = holes.Where(h => Math.Abs(h.A - xs[0]) <= Tol).Select(h => h.Q)
                .Where(q => xs.All(v => holes.Any(h => Math.Abs(h.A - v) <= Tol && Math.Abs(h.Q - q) <= tolQ))).Distinct().ToList();
            return lanes.Count == 0 ? null : new BlockRow { Ref = br.ObjectId, Lanes = lanes, GapLo = bLo - lo, GapHi = bHi - hi };
        }

        /// <summary>Block của cả thanh đã được kéo dài/ngắn theo chuỗi: dời các lỗ bên trong về đúng vị trí chia đều.</summary>
        private static int ApplyBlock(Transaction tr, BlockRow b, Vector3d axis, double lo, double hi, double margin, double pitch, int n,
                                      HashSet<ObjectId> modifiedIds)
        {
            if (b.Ref.IsErased || tr.GetObject(b.Ref, OpenMode.ForRead) is not BlockReference br || br.Bounds == null) return 0;
            var x = br.GeometricExtents;
            bool vert = Math.Abs(axis.Y) > 0.5;
            double bLo = vert ? x.MinPoint.Y : x.MinPoint.X, bHi = vert ? x.MaxPoint.Y : x.MaxPoint.X;
            if (Math.Abs(bLo - lo - b.GapLo) > 0.1 || Math.Abs(bHi - hi - b.GapHi) > 0.1) return 0;
            if (LocalFrame(br, axis) is not { } fr) return 0;
            var btr = (BlockTableRecord)tr.GetObject(br.BlockTableRecord, OpenMode.ForRead);
            double tolQ = 8.0 / fr.Scale;
            var all = new List<(ObjectId Id, double A, bool Hole)>();
            foreach (ObjectId id in btr)
            {
                if (id.IsErased || tr.GetObject(id, OpenMode.ForRead) is not Entity e) continue;
                Point3d c;
                bool hole = e is Circle ci && ci.Radius * fr.Scale <= 15.0;
                if (e is Circle cc) { if (!hole) continue; c = cc.Center; }
                else
                {
                    if (e.Bounds == null) continue;
                    var ex = e.GeometricExtents;
                    if (Math.Max(ex.MaxPoint.X - ex.MinPoint.X, ex.MaxPoint.Y - ex.MinPoint.Y) * fr.Scale > 40.0) continue;
                    c = ex.MinPoint + (ex.MaxPoint - ex.MinPoint) * 0.5;
                }
                double q = fr.AlongX ? c.Y : c.X;
                if (!b.Lanes.Any(l => Math.Abs(l - q) <= (hole ? tolQ : 15.0 / fr.Scale))) continue;
                all.Add((id, Proj(c.TransformBy(fr.ToWorld), axis), hole));
            }
            var at = new List<double>();
            foreach (double a in all.Where(h => h.Hole).Select(h => h.A).OrderBy(a => a))
                if (at.Count == 0 || a - at[^1] > 0.5) at.Add(a);
            if (at.Count != n + 1) return 0;
            var inv = fr.ToWorld.Inverse();
            int moved = 0;
            foreach (var h in all)
            {
                int k = 0;
                for (int i = 1; i < at.Count; i++) if (Math.Abs(at[i] - h.A) < Math.Abs(at[k] - h.A)) k = i;
                double d = lo + margin + k * pitch - at[k];
                if (Math.Abs(d) <= 1e-4 || (!h.Hole && Math.Abs(h.A - at[k]) > Math.Min(10.0, 0.4 * margin))) continue;
                var e = (Entity)tr.GetObject(h.Id, OpenMode.ForWrite);
                e.TransformBy(Matrix3d.Displacement((axis * d).TransformBy(inv)));
                e.RecordGraphicsModified(true);
                moved++;
            }
            if (moved > 0)
                foreach (ObjectId refId in btr.GetBlockReferenceIds(true, false))
                    if (!refId.IsErased && tr.GetObject(refId, OpenMode.ForWrite) is BlockReference r)
                    {
                        r.RecordGraphicsModified(true);
                        modifiedIds.Add(refId);
                    }
            return moved;
        }

        private static bool HasSmallCircle(Transaction tr, BlockReference br)
        {
            if (br.Name.StartsWith("*", StringComparison.Ordinal) && !br.IsDynamicBlock) return false;
            double sc = Math.Max(1e-4, Math.Abs(br.ScaleFactors.X));
            var btr = (BlockTableRecord)tr.GetObject(br.BlockTableRecord, OpenMode.ForRead);
            if (btr.IsFromExternalReference) return false;
            foreach (ObjectId id in btr)
                if (tr.GetObject(id, OpenMode.ForRead) is Circle c && c.Radius * sc <= 15.0) return true;
            return false;
        }

        public static void Apply(Transaction tr, Snapshot snap, HashSet<ObjectId> modifiedIds, HashSet<ObjectId> placedDims,
                                 List<ChangeSummaryEntry> summary)
        {
            foreach (Row row in snap.Rows)
            {
                var dims = row.Dims.Select(id => id.IsErased ? null : tr.GetObject(id, OpenMode.ForRead) as RotatedDimension).ToList();
                if (dims.Any(d => d == null)) continue;
                Point3d Foot(int k, bool hi) => (hi != row.Flipped[k]) ? dims[k]!.XLine2Point : dims[k]!.XLine1Point;
                double lo = Proj(Foot(0, false), row.Axis), hi = Proj(Foot(dims.Count - 1, true), row.Axis);
                double total = hi - lo;
                if (Math.Abs(total - row.Total) <= 0.02) continue;             // thanh không đổi chiều dài
                int n = dims.Count - 2;
                double pitch = (total - 2.0 * row.Margin) / n;
                if (pitch <= 20.0) continue;

                int moved = 0;
                for (int k = 0; k <= n; k++)
                {
                    double want = lo + row.Margin + k * pitch;
                    for (int m = 0; m < row.Holes[k].Count; m++)
                    {
                        var id = row.Holes[k][m];
                        double goal = want + row.Offsets[k][m];
                        if (id.IsErased || tr.GetObject(id, OpenMode.ForRead) is not Entity e || e.IsErased) continue;
                        double? c = CenterOf(e, row.Axis);
                        if (c == null || Math.Abs(c.Value - goal) <= 1e-4) continue;
                        e.UpgradeOpen();
                        e.TransformBy(Matrix3d.Displacement(row.Axis * (goal - c.Value)));
                        e.RecordGraphicsModified(true);
                        modifiedIds.Add(id);
                        moved++;
                    }
                }
                foreach (var b in row.Blocks) moved += ApplyBlock(tr, b, row.Axis, lo, hi, row.Margin, pitch, n, modifiedIds);
                for (int k = 0; k < dims.Count; k++)
                {
                    double a = k == 0 ? lo : lo + row.Margin + (k - 1) * pitch;
                    double b = k == dims.Count - 1 ? hi : lo + row.Margin + k * pitch;
                    var d = dims[k]!;
                    Point3d fa = Foot(k, false), fb = Foot(k, true);
                    Point3d na = fa + row.Axis * (a - Proj(fa, row.Axis)), nb = fb + row.Axis * (b - Proj(fb, row.Axis));
                    placedDims.Add(row.Dims[k]);
                    if (na.DistanceTo(fa) <= 1e-6 && nb.DistanceTo(fb) <= 1e-6) continue;
                    d.UpgradeOpen();
                    if (row.Flipped[k]) { d.XLine2Point = na; d.XLine1Point = nb; }
                    else { d.XLine1Point = na; d.XLine2Point = nb; }
                    d.UsingDefaultTextPosition = true;
                    d.RecordGraphicsModified(true);
                    d.RecomputeDimensionBlock(true);
                    modifiedIds.Add(row.Dims[k]);
                }
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = dims[0]!.Handle.ToString(),
                    EntityType = "HoleRow",
                    ChangeType = "Even hole row redistributed",
                    BeforeValue = $"{n} x {(row.Total - 2 * row.Margin) / n:F3}mm",
                    AfterValue = $"{n} x {pitch:F3}mm ({moved} entities)"
                });
            }
        }
    }
}
