using System;
using System.Collections.Generic;
using System.Linq;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Đường bao vẽ bằng nhiều nét rời: phạm vi sửa sót một nét thì nét đó đứng yên và hình bị hở ở chỗ nối.
    /// Chụp các mối nối (đầu mút trùng nhau) trước khi sửa; sau khi sửa, mối nối nào chỉ còn ĐÚNG MỘT nét bị bỏ lại thì kéo nét
    /// đó theo: nét cùng phương với hướng dời thì dài/ngắn ra, nét khác phương và cung thì tịnh tiến, rồi xét tiếp đầu kia.
    /// Còn từ hai nét đứng yên trở lên tại điểm nối là đường bao của chi tiết khác vẫn tự khép kín: không kéo.
    /// </summary>
    internal sealed class JointHealer
    {
        private const double Cell = 0.05;
        private const double Tol = 0.03;
        private const int MaxChain = 80;

        private sealed class Node
        {
            public ObjectId Id;
            public bool Healable;
            public List<Point3d> Old = new();
        }

        private readonly Dictionary<(long, long), List<(Node N, int I)>> _grid = new();
        private readonly List<Node> _nodes = new();

        private static (long, long) Key(Point3d p) => ((long)Math.Floor(p.X / Cell), (long)Math.Floor(p.Y / Cell));

        private static List<Point3d>? PointsOf(DBObject? o)
        {
            switch (o)
            {
                case Line l: return new List<Point3d> { l.StartPoint, l.EndPoint };
                case Arc a: return new List<Point3d> { a.StartPoint, a.EndPoint };
                case Polyline p when p.NumberOfVertices is >= 2 and <= 400:
                    var pts = new List<Point3d>(p.NumberOfVertices);
                    for (int i = 0; i < p.NumberOfVertices; i++) pts.Add(p.GetPoint3dAt(i));
                    return pts;
                default: return null;
            }
        }

        public static JointHealer Capture(Transaction tr, BlockTableRecord msp)
        {
            var h = new JointHealer();
            foreach (ObjectId id in msp)
            {
                if (id.IsErased) continue;
                var e = tr.GetObject(id, OpenMode.ForRead);
                var pts = PointsOf(e);
                if (pts == null) continue;
                var n = new Node { Id = id, Old = pts, Healable = e is Line || e is Arc || e is Polyline { NumberOfVertices: 2, HasBulges: false } };
                h._nodes.Add(n);
                for (int i = 0; i < pts.Count; i++)
                {
                    var k = Key(pts[i]);
                    if (!h._grid.TryGetValue(k, out var l)) h._grid[k] = l = new List<(Node, int)>();
                    l.Add((n, i));
                }
            }
            return h;
        }

        private IEnumerable<(Node N, int I)> At(Point3d p)
        {
            var (kx, ky) = Key(p);
            for (long x = kx - 1; x <= kx + 1; x++)
                for (long y = ky - 1; y <= ky + 1; y++)
                    if (_grid.TryGetValue((x, y), out var l))
                        foreach (var m in l)
                            if (m.N.Old[m.I].DistanceTo(p) <= Tol) yield return m;
        }

        public void Heal(Transaction tr, HashSet<ObjectId> modifiedIds, List<ChangeSummaryEntry> summary)
        {
            // Độ dời thật của từng đỉnh so với lúc chụp
            var shift = new Dictionary<Node, List<Vector3d>?>();
            List<Vector3d>? ShiftOf(Node n)
            {
                if (shift.TryGetValue(n, out var s)) return s;
                List<Vector3d>? r = null;
                if (!n.Id.IsErased)
                {
                    var now = PointsOf(tr.GetObject(n.Id, OpenMode.ForRead));
                    // Bản sao lật gương ghi lại nét theo chiều ngược: đầu nét không dời, chỉ đổi thứ tự hai đầu
                    if (now is { Count: 2 } && n.Old.Count == 2 &&
                        now[0].DistanceTo(n.Old[1]) + now[1].DistanceTo(n.Old[0]) < now[0].DistanceTo(n.Old[0]) + now[1].DistanceTo(n.Old[1]))
                        now.Reverse();
                    if (now != null && now.Count == n.Old.Count) r = now.Select((p, i) => p - n.Old[i]).ToList();
                }
                shift[n] = r;
                return r;
            }

            var plan = new Dictionary<Node, Vector3d[]>();
            Vector3d Moved(Node n, int i, Dictionary<Node, Vector3d[]> trial)
            {
                if (trial.TryGetValue(n, out var t) || plan.TryGetValue(n, out t)) return t[i];
                var s = ShiftOf(n);
                return s == null ? new Vector3d(0, 0, 0) : s[i];
            }

            foreach (var seed in _nodes)
            {
                var ss = ShiftOf(seed);
                if (ss == null) continue;
                for (int si = 0; si < ss.Count; si++)
                {
                    if (ss[si].Length < 0.02) continue;
                    var trial = new Dictionary<Node, Vector3d[]>();
                    if (TryChain(seed.Old[si], trial, Moved, ShiftOf))
                        foreach (var kv in trial) plan[kv.Key] = kv.Value;
                }
            }

            foreach (var (n, mv) in plan.Select(k => (k.Key, k.Value)))
            {
                var e = tr.GetObject(n.Id, OpenMode.ForWrite) as Entity;
                if (e is Line l)
                {
                    l.StartPoint = n.Old[0] + mv[0];
                    l.EndPoint = n.Old[1] + mv[1];
                }
                else if (e is Polyline pl)
                {
                    for (int i = 0; i < 2; i++) pl.SetPointAt(i, new Point2d(n.Old[i].X + mv[i].X, n.Old[i].Y + mv[i].Y));
                }
                else if (e is Arc a) a.TransformBy(Matrix3d.Displacement(mv[0]));
                else continue;
                e.RecordGraphicsModified(true);
                modifiedIds.Add(n.Id);
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = n.Id.Handle.ToString(),
                    EntityType = e.GetType().Name,
                    ChangeType = "Joint Healed",
                    BeforeValue = $"({n.Old[0].X:F2}, {n.Old[0].Y:F2})",
                    AfterValue = $"({n.Old[0].X + mv[0].X:F2}, {n.Old[0].Y + mv[0].Y:F2})"
                });
            }
        }

        private bool TryChain(Point3d start, Dictionary<Node, Vector3d[]> trial, Func<Node, int, Dictionary<Node, Vector3d[]>, Vector3d> moved,
            Func<Node, List<Vector3d>?> shiftOf)
        {
            var todo = new Queue<Point3d>();
            todo.Enqueue(start);
            bool any = false;
            while (todo.Count > 0)
            {
                var p = todo.Dequeue();
                var here = At(p).ToList();
                Vector3d? v = null;
                var still = new List<(Node N, int I)>();
                foreach (var (n, i) in here)
                {
                    if (shiftOf(n) == null) continue;
                    var d = moved(n, i, trial);
                    if (d.Length < 0.02) { if (!still.Exists(x => x.N == n)) still.Add((n, i)); continue; }
                    if (v == null) v = d;
                    else if ((v.Value - d).Length > 0.05) return false;   // các nét ở đây dời khác nhau: không đoán
                }
                if (v == null || still.Count == 0) continue;
                if (still.Count != 1 || !still[0].N.Healable) return false;
                var (sn, idx) = still[0];
                if (trial.ContainsKey(sn)) return false;
                Vector3d dv = v.Value;
                var a = sn.Old[0];
                var b = sn.Old[1];
                var dir = b - a;
                bool isLine = sn.Id.ObjectClass.DxfName != "ARC";
                // Đầu kia đã dời (do phép sửa, hoặc do vừa nối ở đầu đó): chỉ nối tiếp khi nét đi cùng cả khối, hoặc hai đầu đều
                // chạy dọc theo chính nét đó
                var other = moved(sn, 1 - idx, trial);
                if (other.Length >= 0.02)
                {
                    bool rigid = (other - dv).Length <= 0.05;
                    bool along = isLine && dir.Length > 1e-6 &&
                                 dir.GetNormal().CrossProduct(dv).Length <= 0.02 * dv.Length &&
                                 dir.GetNormal().CrossProduct(other).Length <= 0.02 * other.Length;
                    if (!isLine || !(rigid || along)) return false;
                    var ea = a + (idx == 0 ? dv : other);
                    var eb = b + (idx == 1 ? dv : other);
                    if ((eb - ea).DotProduct(dir) <= 0.05 * dir.Length) return false;
                    trial[sn] = idx == 0 ? new[] { dv, other } : new[] { other, dv };
                    any = true;
                    continue;
                }
                if (isLine && dir.Length > 1e-6 && Math.Abs(dir.GetNormal().CrossProduct(dv).Length) <= 0.02 * dv.Length)
                {
                    var na = idx == 0 ? a + dv : a;
                    var nb = idx == 1 ? b + dv : b;
                    if ((nb - na).DotProduct(dir) <= 0.05 * dir.Length) return false;   // nét bị lộn ngược / mất hẳn
                    trial[sn] = idx == 0 ? new[] { dv, new Vector3d(0, 0, 0) } : new[] { new Vector3d(0, 0, 0), dv };
                    any = true;
                }
                else
                {
                    trial[sn] = new[] { dv, dv };
                    any = true;
                    todo.Enqueue(sn.Old[1 - idx]);
                }
                if (trial.Count > MaxChain) return false;
            }
            return any;
        }
    }
}
