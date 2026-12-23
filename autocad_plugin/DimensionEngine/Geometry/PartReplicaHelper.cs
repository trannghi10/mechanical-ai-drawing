using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Bản sao của CÙNG một chi tiết vẽ ở chỗ không ghi số (tờ lắp ráp, trong block, xoay/lật/khác tỉ lệ).
    /// Pairs: [nét nguồn (model space, có lệnh sửa kích thước), nét bản sao]; Matrix: ảnh đồng dạng từ toạ độ nét nguồn sang
    /// toạ độ của nét bản sao (toạ độ trong block nếu bản sao nằm trong block): x' = a x + b y + c ; y' = d x + e y + f.
    /// </summary>
    public class PartReplicaOperation
    {
        [JsonPropertyName("owner")]
        public string Owner { get; set; } = "*MODEL_SPACE";

        [JsonPropertyName("matrix")]
        public double[] Matrix { get; set; } = new double[6];

        [JsonPropertyName("pairs")]
        public List<List<string>> Pairs { get; set; } = new();

        /// <summary>[x, y, điểm bám] của các đỉnh bản sao (toạ độ của bản sao).</summary>
        [JsonPropertyName("anchors")]
        public List<List<double>>? Anchors { get; set; }
    }

    public static class PartReplicaHelper
    {
        public sealed class PairSnap
        {
            public ObjectId Source;
            public ObjectId Target;
            public List<Point3d> SourceKeys = new();
            public double SourceRadius;
        }

        public sealed class OpSnap
        {
            public PartReplicaOperation Op = new();
            public Matrix3d M;
            public List<PairSnap> Pairs = new();
        }

        private static bool TryGetObjectId(Database db, string handleHex, out ObjectId objId)
        {
            objId = ObjectId.Null;
            if (string.IsNullOrWhiteSpace(handleHex)) return false;
            if (!long.TryParse(handleHex, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out long val)) return false;
            return db.TryGetObjectId(new Handle(val), out objId) && !objId.IsErased;
        }

        /// <summary>Điểm đặc trưng của một nét (đầu mút, đỉnh, tâm) theo thứ tự cố định của chính nét đó.</summary>
        public static List<Point3d> KeyPoints(Transaction tr, Entity e)
        {
            var pts = new List<Point3d>();
            switch (e)
            {
                case Line ln: pts.Add(ln.StartPoint); pts.Add(ln.EndPoint); break;
                case Arc a: pts.Add(a.StartPoint); pts.Add(a.EndPoint); pts.Add(a.Center); break;
                case Circle c: pts.Add(c.Center); break;
                case Polyline pl:
                    for (int i = 0; i < pl.NumberOfVertices; i++) pts.Add(pl.GetPoint3dAt(i));
                    break;
                case Polyline2d p2:
                    foreach (ObjectId vId in p2)
                        if (tr.GetObject(vId, OpenMode.ForRead) is Vertex2d vx) pts.Add(vx.Position);
                    break;
                case Ellipse el: pts.Add(el.Center); pts.Add(el.StartPoint); pts.Add(el.EndPoint); break;
                case Spline sp:
                    if (sp.HasFitData && sp.NumFitPoints > 0)
                        for (int i = 0; i < sp.NumFitPoints; i++) pts.Add(sp.GetFitPointAt(i));
                    else
                        for (int i = 0; i < sp.NumControlPoints; i++) pts.Add(sp.GetControlPointAt(i));
                    break;
            }
            return pts;
        }

        private static double Radius(Entity e) => e is Arc a ? a.Radius : e is Circle c ? c.Radius : e is Ellipse el ? el.MajorRadius : 0.0;

        private static Matrix3d ToMatrix(double[] m) =>
            new Matrix3d(new double[] { m[0], m[1], 0, m[2], m[3], m[4], 0, m[5], 0, 0, 1, 0, 0, 0, 0, 1 });

        /// <summary>Chụp hình nét nguồn TRƯỚC mọi lệnh sửa (để biết nét nào đổi và đỉnh nào dời đi đâu).</summary>
        public static List<OpSnap> Capture(Database db, Transaction tr, List<PartReplicaOperation>? ops)
        {
            var outList = new List<OpSnap>();
            if (ops == null) return outList;
            foreach (var op in ops)
            {
                if (op?.Matrix == null || op.Matrix.Length < 6 || op.Pairs == null) continue;
                var snap = new OpSnap { Op = op, M = ToMatrix(op.Matrix) };
                foreach (var pr in op.Pairs)
                {
                    if (pr == null || pr.Count < 2) continue;
                    if (!TryGetObjectId(db, pr[0], out ObjectId sId) || !TryGetObjectId(db, pr[1], out ObjectId tId)) continue;
                    if (tr.GetObject(sId, OpenMode.ForRead) is not Entity se || se.IsErased) continue;
                    snap.Pairs.Add(new PairSnap { Source = sId, Target = tId, SourceKeys = KeyPoints(tr, se), SourceRadius = Radius(se) });
                }
                if (snap.Pairs.Count > 0) outList.Add(snap);
            }
            return outList;
        }

        private static bool CopyGeometryInPlace(Transaction tr, Entity tgt, Entity img)
        {
            switch (tgt)
            {
                case Line tl when img is Line il:
                    // Ảnh lật gương có thể ngược chiều: giữ chiều vẽ cũ của nét bản sao
                    bool flip = (tl.EndPoint - tl.StartPoint).DotProduct(il.EndPoint - il.StartPoint) < 0;
                    tl.StartPoint = flip ? il.EndPoint : il.StartPoint;
                    tl.EndPoint = flip ? il.StartPoint : il.EndPoint;
                    return true;
                case Arc ta when img is Arc ia:
                    ta.Normal = ia.Normal; ta.Center = ia.Center; ta.Radius = ia.Radius;
                    ta.StartAngle = ia.StartAngle; ta.EndAngle = ia.EndAngle; return true;
                case Circle tc when img is Circle ic:
                    tc.Normal = ic.Normal; tc.Center = ic.Center; tc.Radius = ic.Radius; return true;
                case Polyline tp when img is Polyline ip:
                    if (Math.Abs(tp.Elevation - ip.Elevation) > 1e-9) tp.Elevation = ip.Elevation;
                    if ((tp.Normal - ip.Normal).Length > 1e-9) tp.Normal = ip.Normal;
                    while (tp.NumberOfVertices > ip.NumberOfVertices && tp.NumberOfVertices > 2) tp.RemoveVertexAt(tp.NumberOfVertices - 1);
                    while (tp.NumberOfVertices < ip.NumberOfVertices) tp.AddVertexAt(tp.NumberOfVertices, Point2d.Origin, 0, 0, 0);
                    if (tp.NumberOfVertices != ip.NumberOfVertices) return false;
                    for (int i = 0; i < ip.NumberOfVertices; i++)
                    {
                        tp.SetPointAt(i, ip.GetPoint2dAt(i));
                        tp.SetBulgeAt(i, ip.GetBulgeAt(i));
                        tp.SetStartWidthAt(i, ip.GetStartWidthAt(i));
                        tp.SetEndWidthAt(i, ip.GetEndWidthAt(i));
                    }
                    tp.Closed = ip.Closed;
                    return true;
            }
            return false;
        }

        /// <summary>Nét nguồn nào đã đổi hình thì nét bản sao được đặt lại đúng bằng ảnh của nét nguồn mới qua ma trận;
        /// chân kích thước (model space) bám đỉnh bản sao đi theo đỉnh đó.</summary>
        public static void Apply(Database db, Transaction tr, List<OpSnap> snaps, HashSet<ObjectId> modifiedIds,
                                 List<ChangeSummaryEntry> summary)
        {
            if (snaps == null || snaps.Count == 0) return;
            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var msp = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);
            List<Dimension>? mspDims = null;

            foreach (var snap in snaps)
            {
                // Nét nguồn chỉ bị dời nguyên khối (hình dạng không đổi, vd cả hình chiếu bị đẩy theo lệnh kéo ở hình bên
                // cạnh): bản sao ở chỗ khác không có gì để đổi.
                if (IsRigidTranslation(tr, snap)) continue;
                // Ghép nhầm nét (hình cắt giống một phần hình chiếu): chép sang sẽ xé hình. Bản sao đúng thì các nét đang nối
                // nhau phải còn nối nhau sau khi chép.
                if (WouldTear(tr, snap, out int torn, out int joints))
                {
                    summary.Add(new ChangeSummaryEntry
                    {
                        EntityHandle = snap.Op.Owner,
                        EntityType = "PartReplica",
                        ChangeType = "Same-part copy skipped",
                        BeforeValue = $"{snap.Pairs.Count} paired curves",
                        AfterValue = $"{torn}/{joints} joints would open"
                    });
                    continue;
                }

                // Dời đỉnh (toạ độ của bản sao): điểm cũ -> điểm mới
                var moves = new List<(Point3d From, Point3d To)>();
                var arcMoves = new List<(Point3d C0, double R0, ObjectId Id)>();
                var allTargets = new List<ObjectId>();
                var unchangedKeys = new List<Point3d>();
                int replaced = 0;
                ObjectId ownerId = ObjectId.Null;
                foreach (var pr in snap.Pairs)
                {
                    if (pr.Source.IsErased || pr.Target.IsErased) continue;
                    if (tr.GetObject(pr.Source, OpenMode.ForRead) is not Entity se || se.IsErased) continue;
                    var newKeys = KeyPoints(tr, se);
                    bool changed = newKeys.Count != pr.SourceKeys.Count || Math.Abs(Radius(se) - pr.SourceRadius) > 1e-7;
                    if (!changed)
                        for (int i = 0; i < newKeys.Count; i++)
                            if (newKeys[i].DistanceTo(pr.SourceKeys[i]) > 1e-7) { changed = true; break; }
                    if (!changed)
                    {
                        if (tr.GetObject(pr.Target, OpenMode.ForRead) is Entity ue && !ue.IsErased)
                        {
                            allTargets.Add(pr.Target);
                            unchangedKeys.AddRange(KeyPoints(tr, ue));
                        }
                        continue;
                    }
                    if (tr.GetObject(pr.Target, OpenMode.ForWrite) is not Entity te || te.IsErased) continue;

                    var tgtOldKeys = KeyPoints(tr, te);
                    Point3d oldCenter = te is Arc oa ? oa.Center : te is Circle oc ? oc.Center : Point3d.Origin;
                    double oldRadius = te is Arc or Circle ? Radius(te) : 0.0;
                    ownerId = te.OwnerId;
                    var img = (Entity)se.Clone();
                    img.TransformBy(snap.M);
                    ObjectId newId = pr.Target;
                    if (!CopyGeometryInPlace(tr, te, img))
                    {
                        img.SetPropertiesFrom(te);
                        var owner = (BlockTableRecord)tr.GetObject(te.OwnerId, OpenMode.ForWrite);
                        newId = owner.AppendEntity(img);
                        tr.AddNewlyCreatedDBObject(img, true);
                        te.Erase();
                    }
                    else
                    {
                        img.Dispose();
                        te.RecordGraphicsModified(true);
                    }
                    modifiedIds.Add(newId);
                    allTargets.Add(newId);
                    if (oldRadius > 1e-6) arcMoves.Add((oldCenter, oldRadius, newId));
                    replaced++;

                    if (newKeys.Count == pr.SourceKeys.Count)
                    {
                        double tol = 0.02;
                        foreach (var tp in tgtOldKeys)
                        {
                            for (int i = 0; i < pr.SourceKeys.Count; i++)
                            {
                                var oldImg = pr.SourceKeys[i].TransformBy(snap.M);
                                if (oldImg.DistanceTo(tp) > tol) continue;
                                var newImg = newKeys[i].TransformBy(snap.M);
                                if (newImg.DistanceTo(tp) > 1e-6) moves.Add((tp, newImg));
                                break;
                            }
                        }
                    }
                }
                if (replaced == 0) continue;

                // Giữ cố định phía bản sao bám vào cụm lắp (điểm bám cao), để phần thay đổi giãn ra phía trống
                var shift = ChooseAnchorShift(snap.Op.Anchors, moves);
                if (shift.Length > 1e-6)
                {
                    var disp = Matrix3d.Displacement(shift);
                    foreach (var id in allTargets)
                    {
                        if (id.IsErased || tr.GetObject(id, OpenMode.ForWrite) is not Entity me || me.IsErased) continue;
                        me.TransformBy(disp);
                        me.RecordGraphicsModified(true);
                        modifiedIds.Add(id);
                    }
                    moves = moves.Select(mv => (From: mv.From, To: mv.To + shift))
                                 .Concat(unchangedKeys.Select(p => (From: p, To: p + shift)))
                                 .Where(mv => mv.From.DistanceTo(mv.To) > 1e-6).ToList();
                }

                // Toạ độ thế giới của bản sao: model space -> I ; block -> mọi chỗ chèn block trong model space
                var worlds = new List<Matrix3d>();
                if (!ownerId.IsNull && tr.GetObject(ownerId, OpenMode.ForRead) is BlockTableRecord ownBtr && !ownBtr.IsLayout)
                {
                    foreach (ObjectId refId in ownBtr.GetBlockReferenceIds(true, false))
                    {
                        if (refId.IsErased || tr.GetObject(refId, OpenMode.ForWrite) is not BlockReference br) continue;
                        br.RecordGraphicsModified(true);
                        if (br.OwnerId == msp.ObjectId) worlds.Add(br.BlockTransform);
                    }
                }
                else worlds.Add(Matrix3d.Identity);

                int dimsMoved = 0;
                // Kích thước bán kính ghi trên cung của bản sao: theo tâm và bán kính mới
                if (arcMoves.Count > 0)
                {
                    foreach (ObjectId id in msp)
                    {
                        if (id.IsErased || modifiedIds.Contains(id) || tr.GetObject(id, OpenMode.ForRead) is not RadialDimension rad) continue;
                        double r = rad.Center.DistanceTo(rad.ChordPoint);
                        foreach (var w in worlds)
                        {
                            double sc = w.CoordinateSystem3d.Xaxis.Length;
                            var m = arcMoves.FirstOrDefault(a => a.C0.TransformBy(w).DistanceTo(rad.Center) <= 0.05 && Math.Abs(a.R0 * sc - r) <= 0.05);
                            if (m.Id.IsNull || tr.GetObject(m.Id, OpenMode.ForRead) is not Entity ne) continue;
                            Point3d c1 = (ne is Arc na ? na.Center : ((Circle)ne).Center).TransformBy(w);
                            double r1 = Radius(ne) * sc;
                            var dir = (rad.ChordPoint - rad.Center).GetNormal();
                            double before = rad.Measurement;
                            rad.UpgradeOpen();
                            rad.Center = c1;
                            rad.ChordPoint = c1 + dir * r1;
                            rad.RecomputeDimensionBlock(true);
                            UpdateLiteralNumber(rad, before, rad.Measurement);
                            rad.RecordGraphicsModified(true);
                            modifiedIds.Add(id);
                            dimsMoved++;
                            break;
                        }
                    }
                }
                if (moves.Count > 0 && worlds.Count > 0)
                {
                    if (mspDims == null)
                    {
                        mspDims = new List<Dimension>();
                        foreach (ObjectId id in msp)
                            if (tr.GetObject(id, OpenMode.ForRead) is Dimension d && !d.IsErased &&
                                (d is RotatedDimension || d is AlignedDimension))
                                mspDims.Add(d);
                    }
                    foreach (var d in mspDims)
                    {
                        if (modifiedIds.Contains(d.ObjectId)) continue;
                        Point3d x1 = d is RotatedDimension r1 ? r1.XLine1Point : ((AlignedDimension)d).XLine1Point;
                        Point3d x2 = d is RotatedDimension r2 ? r2.XLine2Point : ((AlignedDimension)d).XLine2Point;
                        Point3d n1 = x1, n2 = x2;
                        bool hit = false;
                        foreach (var w in worlds)
                        {
                            foreach (var mv in moves)
                            {
                                var fw = mv.From.TransformBy(w);
                                if (fw.DistanceTo(x1) <= 0.05) { n1 = mv.To.TransformBy(w); hit = true; }
                                if (fw.DistanceTo(x2) <= 0.05) { n2 = mv.To.TransformBy(w); hit = true; }
                            }
                        }
                        if (!hit) continue;
                        double oldMeas = d.Measurement;
                        d.UpgradeOpen();
                        if (d is RotatedDimension rw) { rw.XLine1Point = n1; rw.XLine2Point = n2; }
                        else if (d is AlignedDimension aw) { aw.XLine1Point = n1; aw.XLine2Point = n2; }
                        d.RecomputeDimensionBlock(true);
                        double newMeas = d.Measurement;
                        UpdateLiteralNumber(d, oldMeas, newMeas);
                        d.RecordGraphicsModified(true);
                        modifiedIds.Add(d.ObjectId);
                        dimsMoved++;
                    }
                }

                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = snap.Op.Owner,
                    EntityType = "PartReplica",
                    ChangeType = "Same-part copy synchronized",
                    BeforeValue = $"{snap.Pairs.Count} paired curves",
                    AfterValue = $"{replaced} curves replaced, {dimsMoved} dims followed"
                });
            }
        }

        private static bool WouldTear(Transaction tr, OpSnap snap, out int torn, out int joints)
        {
            torn = 0; joints = 0;
            var at = new Dictionary<(long, long), List<(Point3d Old, Point3d New)>>();
            foreach (var pr in snap.Pairs)
            {
                if (pr.Source.IsErased || pr.Target.IsErased) continue;
                if (tr.GetObject(pr.Source, OpenMode.ForRead) is not Entity se || se.IsErased) continue;
                if (tr.GetObject(pr.Target, OpenMode.ForRead) is not Entity te || te.IsErased || te is not (Line or Arc or Polyline)) continue;
                var nk = KeyPoints(tr, se);
                if (nk.Count != pr.SourceKeys.Count) continue;
                var ends = KeyPoints(tr, te);
                if (te is Arc) ends = ends.Take(2).ToList();
                foreach (var tp in ends)
                {
                    int best = -1;
                    double bd = 0.1;
                    for (int i = 0; i < pr.SourceKeys.Count; i++)
                    {
                        double d = pr.SourceKeys[i].TransformBy(snap.M).DistanceTo(tp);
                        if (d < bd) { bd = d; best = i; }
                    }
                    if (best < 0) { torn++; joints++; continue; }   // nét nguồn không trùng nét bản sao: ghép sai
                    var key = ((long)Math.Round(tp.X / 0.05), (long)Math.Round(tp.Y / 0.05));
                    if (!at.TryGetValue(key, out var l)) at[key] = l = new List<(Point3d, Point3d)>();
                    l.Add((tp, nk[best].TransformBy(snap.M)));
                }
            }
            foreach (var l in at.Values)
            {
                if (l.Count < 2) continue;
                joints++;
                var d0 = l[0].New - l[0].Old;
                if (l.Any(x => ((x.New - x.Old) - d0).Length > 0.05)) torn++;
            }
            return torn > 0 && torn * 10 > joints;
        }

        private static bool IsRigidTranslation(Transaction tr, OpSnap snap)
        {
            Vector3d? d0 = null;
            foreach (var pr in snap.Pairs)
            {
                if (pr.Source.IsErased || tr.GetObject(pr.Source, OpenMode.ForRead) is not Entity se || se.IsErased) return false;
                var nk = KeyPoints(tr, se);
                if (nk.Count != pr.SourceKeys.Count || Math.Abs(Radius(se) - pr.SourceRadius) > 1e-6) return false;
                for (int i = 0; i < nk.Count; i++)
                {
                    var d = nk[i] - pr.SourceKeys[i];
                    if (d0 == null) d0 = d;
                    else if ((d - d0.Value).Length > 1e-6) return false;
                }
            }
            return true;
        }

        /// <summary>Chọn lượng tịnh tiến cả bản sao sao cho tổng điểm bám của các đỉnh GIỮ NGUYÊN chỗ là lớn nhất.
        /// Ứng viên: không dời (giống hình nguồn) hoặc ghim một đỉnh bất kỳ về chỗ cũ. Hoà điểm -> dời ít nhất.</summary>
        private static Vector3d ChooseAnchorShift(List<List<double>>? anchors, List<(Point3d From, Point3d To)> moves)
        {
            if (anchors == null || anchors.Count == 0 || moves.Count == 0) return new Vector3d(0, 0, 0);
            const double tol = 0.02;
            var pts = new List<(Point3d P, double S, Vector3d D)>();
            foreach (var a in anchors)
            {
                if (a == null || a.Count < 3) continue;
                var p = new Point3d(a[0], a[1], 0);
                var d = new Vector3d(0, 0, 0);
                foreach (var mv in moves)
                {
                    if (new Point3d(mv.From.X, mv.From.Y, 0).DistanceTo(p) <= tol) { d = mv.To - mv.From; d = new Vector3d(d.X, d.Y, 0); break; }
                }
                pts.Add((p, Math.Max(0.0, a[2]), d));
            }
            if (pts.Count == 0) return new Vector3d(0, 0, 0);
            var cands = new List<Vector3d> { new Vector3d(0, 0, 0) };
            foreach (var q in pts)
                if (q.D.Length > 1e-6 && !cands.Any(c => (c + q.D).Length < 1e-6)) cands.Add(-q.D);
            Vector3d best = cands[0];
            double bestScore = double.MinValue;
            foreach (var c in cands)
            {
                double s = pts.Where(q => (q.D + c).Length <= 0.05).Sum(q => q.S);
                if (s > bestScore + 1e-6 || (Math.Abs(s - bestScore) <= 1e-6 && c.Length < best.Length))
                {
                    best = c;
                    bestScore = s;
                }
            }
            return best;
        }

        /// <summary>Kích thước ghi chữ cố định (vd "(220)"): số đúng bằng số đo cũ được đổi theo số đo mới.</summary>
        private static void UpdateLiteralNumber(Dimension d, double oldMeas, double newMeas)
        {
            string txt = d.DimensionText ?? string.Empty;
            if (string.IsNullOrWhiteSpace(txt) || txt.Contains("<>")) return;
            if (Math.Abs(newMeas - oldMeas) < 1e-4) return;
            double lfac = d.Dimlfac > 1e-9 ? d.Dimlfac : 1.0;
            double oldShown = oldMeas, newShown = newMeas;
            var rx = new Regex(@"(?<![\d.])(\d+(?:\.\d+)?)(?![\d.])");
            bool done = false;
            string outTxt = rx.Replace(txt, m =>
            {
                if (done) return m.Value;
                if (!double.TryParse(m.Groups[1].Value, NumberStyles.Float, CultureInfo.InvariantCulture, out double v)) return m.Value;
                foreach (var (o, n) in new[] { (oldShown, newShown), (oldShown * lfac, newShown * lfac) })
                {
                    if (Math.Abs(v - o) > 0.51) continue;
                    int dec = m.Groups[1].Value.Contains('.') ? m.Groups[1].Value.Length - m.Groups[1].Value.IndexOf('.') - 1 : 0;
                    double nv = v + (n - o);
                    done = true;
                    return nv.ToString("F" + dec, CultureInfo.InvariantCulture);
                }
                return m.Value;
            });
            if (done && outTxt != txt) d.DimensionText = outTxt;
        }
    }
}
