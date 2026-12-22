using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Serialization;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    public class BarSyncHole
    {
        [JsonPropertyName("handles")]
        public List<string> Handles { get; set; } = new();

        /// <summary>Khoảng cách mới từ mép giữ tới tâm lỗ.</summary>
        [JsonPropertyName("offset")]
        public double Offset { get; set; }
    }

    public class BarSyncOperation
    {
        [JsonPropertyName("outline_handles")]
        public List<string> OutlineHandles { get; set; } = new();

        [JsonPropertyName("axis")]
        public int Axis { get; set; }

        /// <summary>true: giữ mép có toạ độ nhỏ; false: giữ mép có toạ độ lớn.</summary>
        [JsonPropertyName("keep_low")]
        public bool KeepLow { get; set; } = true;

        /// <summary>Chiều dài mới; 0 = không động tới chiều dài.</summary>
        [JsonPropertyName("new_length")]
        public double NewLength { get; set; }

        [JsonPropertyName("new_width")]
        public double NewWidth { get; set; }

        [JsonPropertyName("max_length_fix")]
        public double MaxLengthFix { get; set; } = 1.0;

        [JsonPropertyName("holes")]
        public List<BarSyncHole> Holes { get; set; } = new();
    }

    /// <summary>
    /// Thanh vẽ ở hình lắp ráp không ghi bề rộng, không ghi bước lỗ: lệnh kéo vành chỉ dời hai mép, còn bề rộng và các lỗ bên
    /// trong đứng yên. Sau khi mọi lệnh kéo xong, đặt lại bề rộng, mép trong và tâm lỗ theo đúng thanh ở tờ chi tiết.
    /// Toạ độ đích là tuyệt đối theo mép thanh nên hình đã đúng thì không bị động tới.
    /// </summary>
    public static class BarSyncHelper
    {
        public static void Apply(Database db, Transaction tr, List<BarSyncOperation> ops, HashSet<ObjectId> modifiedIds,
                                 List<ChangeSummaryEntry> summary)
        {
            foreach (var op in ops ?? new List<BarSyncOperation>())
            {
                var outline = Open(db, tr, op.OutlineHandles);
                var pts = outline.SelectMany(Vertices).ToList();
                if (outline.Count == 0 || outline.Count != op.OutlineHandles.Count || pts.Count < 4) continue;
                int ax = op.Axis == 0 ? 0 : 1, oa = 1 - ax;
                double lo = pts.Min(p => p[ax]), hi = pts.Max(p => p[ax]);
                double pl = pts.Min(p => p[oa]), ph = pts.Max(p => p[oa]);
                double lo2 = lo, hi2 = hi;
                if (op.NewLength > 0)
                {
                    // Lệnh kéo để lại chiều dài khác hẳn dự tính: hình này không phải thanh đó, không đoán
                    if (Math.Abs((hi - lo) - op.NewLength) > op.MaxLengthFix) continue;
                    if (op.KeepLow) hi2 = lo + op.NewLength; else lo2 = hi - op.NewLength;
                }
                double mid = (pl + ph) * 0.5, half = op.NewWidth > 0 ? op.NewWidth * 0.5 : (ph - pl) * 0.5;
                bool changed = false;
                Point3d Map(Point3d p)
                {
                    double a = Math.Abs(p[ax] - lo) <= 0.1 ? lo2 : Math.Abs(p[ax] - hi) <= 0.1 ? hi2 : p[ax];
                    double b = Math.Abs(p[oa] - pl) <= 0.1 ? mid - half : Math.Abs(p[oa] - ph) <= 0.1 ? mid + half : p[oa];
                    var q = ax == 0 ? new Point3d(a, b, p.Z) : new Point3d(b, a, p.Z);
                    if (q.DistanceTo(p) > 1e-6) changed = true;
                    return q;
                }
                foreach (var ent in outline)
                {
                    changed = false;
                    if (ent is Line ln)
                    {
                        var s = Map(ln.StartPoint);
                        var e = Map(ln.EndPoint);
                        if (changed) { ln.StartPoint = s; ln.EndPoint = e; }
                    }
                    else if (ent is Polyline pl2)
                    {
                        for (int i = 0; i < pl2.NumberOfVertices; i++)
                        {
                            var q = Map(pl2.GetPoint3dAt(i));
                            pl2.SetPointAt(i, new Point2d(q.X, q.Y));
                        }
                    }
                    if (!changed) continue;
                    ent.RecordGraphicsModified(true);
                    modifiedIds.Add(ent.ObjectId);
                }

                int moved = 0;
                foreach (var hole in op.Holes)
                {
                    double target = op.KeepLow ? lo2 + hole.Offset : hi2 - hole.Offset;
                    foreach (var ent in Open(db, tr, hole.Handles))
                    {
                        double? c = Center(ent, ax);
                        if (c == null) continue;
                        double shift = target - c.Value;
                        // Lệnh trước đã đưa hình về đúng chỗ, hoặc lệch xa hơn cả một bước lỗ: không đụng tới
                        if (Math.Abs(shift) <= 1e-4 || Math.Abs(shift) > (hi2 - lo2) * 0.5) continue;
                        ent.TransformBy(Matrix3d.Displacement(ax == 0 ? new Vector3d(shift, 0, 0) : new Vector3d(0, shift, 0)));
                        ent.RecordGraphicsModified(true);
                        modifiedIds.Add(ent.ObjectId);
                        moved++;
                    }
                }
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = op.OutlineHandles[0],
                    EntityType = "Bar",
                    ChangeType = "Undimensioned Bar Synced",
                    BeforeValue = $"{hi - lo:F1}x{ph - pl:F1}",
                    AfterValue = $"{hi2 - lo2:F1}x{half * 2:F1}, {moved} nét lỗ"
                });
            }
        }

        private static List<Entity> Open(Database db, Transaction tr, List<string> handles)
        {
            var res = new List<Entity>();
            foreach (var h in handles)
            {
                try
                {
                    if (!db.TryGetObjectId(new Handle(Convert.ToInt64(h, 16)), out ObjectId id) || id.IsErased) continue;
                    if (tr.GetObject(id, OpenMode.ForWrite) is Entity e && !e.IsErased) res.Add(e);
                }
                catch (System.Exception) { }
            }
            return res;
        }

        private static IEnumerable<Point3d> Vertices(Entity e)
        {
            if (e is Line ln) return new[] { ln.StartPoint, ln.EndPoint };
            if (e is Polyline pl) return Enumerable.Range(0, pl.NumberOfVertices).Select(pl.GetPoint3dAt).ToList();
            return Array.Empty<Point3d>();
        }

        private static double? Center(Entity e, int ax)
        {
            if (e is Circle c) return c.Center[ax];
            if (e is Arc a) return a.Center[ax];
            if (e is Line ln) return (ln.StartPoint[ax] + ln.EndPoint[ax]) * 0.5;
            try
            {
                var b = e.GeometricExtents;
                return (b.MinPoint[ax] + b.MaxPoint[ax]) * 0.5;
            }
            catch (System.Exception) { return null; }
        }
    }
}