using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Models;

namespace AIDWGEditor.DimensionEngine.Extractor
{
    public class AutoRegionNode
    {
        [JsonPropertyName("region_id")]
        public string RegionId { get; set; } = string.Empty;

        [JsonPropertyName("title")]
        public string Title { get; set; } = string.Empty;

        [JsonPropertyName("bounding_box")]
        public BoundingBox2D BoundingBox { get; set; } = new();

        [JsonPropertyName("orthographic_groups")]
        public List<OrthographicGroupNode> OrthographicGroups { get; set; } = new();

        [JsonPropertyName("views")]
        public List<ViewClusterNode> Views { get; set; } = new();
    }

    public class OrthographicGroupNode
    {
        [JsonPropertyName("group_id")]
        public string GroupId { get; set; } = string.Empty;

        [JsonPropertyName("alignment_axis")]
        public string AlignmentAxis { get; set; } = string.Empty; // "VerticalStack" (thẳng hàng dọc) hoặc "HorizontalRow" (thẳng hàng ngang)

        [JsonPropertyName("view_ids")]
        public List<string> ViewIds { get; set; } = new();
    }

    public static class LayoutPartitioner
    {
        private readonly record struct Segment2D(Point2d Start, Point2d End);

        /// <summary>
        /// Tự động phân chia ModelSpace thành các vùng chi tiết độc lập khi bản vẽ không có khung tên chuẩn:
        /// 1. Gom các cụm không gian tách rời nhau (nếu bản vẽ có nhiều khung/vùng đặt rải rác).
        /// 2. Tìm đường thẳng phân cách (Divider Lines) chạy xuyên vùng để chia đệ quy thành các ô vùng (Regions).
        /// 3. Gom các hình chiếu thẳng hàng ngang/dọc trong từng vùng để AI biết chúng thuộc cùng 1 chi tiết.
        /// 4. Tự lấy tiêu đề vùng từ Text/MText có cỡ chữ lớn nhất trong vùng.
        /// </summary>
        public static List<AutoRegionNode> PartitionDrawingAutomatically(
            Database db,
            Transaction tr,
            List<ViewClusterNode> extractedViews)
        {
            var regions = new List<AutoRegionNode>();
            if (extractedViews == null || extractedViews.Count == 0) return regions;

            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var btr = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);

            var allSegments = new List<Segment2D>();
            var allTexts = new List<(string Text, double Height, Point3d Center)>();

            foreach (ObjectId id in btr)
            {
                if (tr.GetObject(id, OpenMode.ForRead) is not Entity ent || ent.Bounds == null) continue;
                if (ent is Line line)
                {
                    allSegments.Add(new Segment2D(
                        new Point2d(line.StartPoint.X, line.StartPoint.Y),
                        new Point2d(line.EndPoint.X, line.EndPoint.Y)));
                }
                else if (ent is Polyline pl && pl.NumberOfVertices >= 2)
                {
                    int segCount = pl.Closed ? pl.NumberOfVertices : pl.NumberOfVertices - 1;
                    for (int i = 0; i < segCount; i++)
                    {
                        var p1 = pl.GetPoint2dAt(i);
                        var p2 = pl.GetPoint2dAt((i + 1) % pl.NumberOfVertices);
                        if (p1.GetDistanceTo(p2) > 1.0)
                        {
                            allSegments.Add(new Segment2D(p1, p2));
                        }
                    }
                }
                else if (ent is DBText dbt && !string.IsNullOrWhiteSpace(dbt.TextString))
                {
                    var ext = dbt.GeometricExtents;
                    allTexts.Add((dbt.TextString.Trim(), dbt.Height,
                        new Point3d((ext.MinPoint.X + ext.MaxPoint.X) / 2.0, (ext.MinPoint.Y + ext.MaxPoint.Y) / 2.0, 0)));
                }
                else if (ent is MText mt && !string.IsNullOrWhiteSpace(mt.Text))
                {
                    var ext = mt.GeometricExtents;
                    string clean = Regex.Replace(mt.Text, @"{\\[^;]+;|\\[A-Za-z0-9]+;|{|}", "").Trim();
                    if (!string.IsNullOrWhiteSpace(clean))
                    {
                        allTexts.Add((clean, mt.TextHeight,
                            new Point3d((ext.MinPoint.X + ext.MaxPoint.X) / 2.0, (ext.MinPoint.Y + ext.MaxPoint.Y) / 2.0, 0)));
                    }
                }
            }

            // 1. Tách các đảo không gian độc lập (khoảng cách giữa các cụm hình chiếu >= 200mm)
            var macroBoxes = BuildMacroBoxes(extractedViews, gapThreshold: 200.0);

            // 2. Chia đệ quy từng đảo không gian theo các đường kẻ phân cách (đứng hoặc ngang)
            var splitBoxes = new List<BoundingBox2D>();
            foreach (var macroBox in macroBoxes)
            {
                splitBoxes.AddRange(SplitBoxByDividerLines(macroBox, allSegments, depth: 0));
            }

            // 3. Gán các View vào từng vùng đã tách & phân tích nhóm hình chiếu thẳng hàng
            var assignedViewIds = new HashSet<string>();
            int regIdx = 1;
            foreach (var box in splitBoxes)
            {
                var viewsInRegion = extractedViews
                    .Where(v => !assignedViewIds.Contains(v.ViewId) && IsCenterInside(v.BoundingBox, box))
                    .ToList();

                if (viewsInRegion.Count == 0) continue;
                foreach (var v in viewsInRegion) assignedViewIds.Add(v.ViewId);

                // Tìm tiêu đề vùng: Text có chiều cao chữ lớn nhất nằm trong vùng (ưu tiên phần dưới vùng)
                var titleCandidate = allTexts
                    .Where(t => t.Center.X >= box.Min[0] - 5.0 && t.Center.X <= box.Max[0] + 5.0
                             && t.Center.Y >= box.Min[1] - 5.0 && t.Center.Y <= box.Max[1] + 5.0
                             && t.Text.Length >= 3)
                    .OrderByDescending(t => t.Height)
                    .ThenBy(t => t.Center.Y)
                    .FirstOrDefault();

                string regionTitle = !string.IsNullOrEmpty(titleCandidate.Text)
                    ? titleCandidate.Text
                    : $"Vùng chi tiết {regIdx}";

                var orthoGroups = GroupOrthographicViews(viewsInRegion, regIdx);

                regions.Add(new AutoRegionNode
                {
                    RegionId = $"REG_{regIdx:D2}",
                    Title = regionTitle,
                    BoundingBox = box,
                    Views = viewsInRegion,
                    OrthographicGroups = orthoGroups
                });
                regIdx++;
            }

            return regions;
        }

        private static List<BoundingBox2D> BuildMacroBoxes(List<ViewClusterNode> views, double gapThreshold)
        {
            var islands = new List<List<ViewClusterNode>>();
            var visited = new bool[views.Count];

            for (int i = 0; i < views.Count; i++)
            {
                if (visited[i]) continue;
                visited[i] = true;
                var queue = new Queue<int>();
                queue.Enqueue(i);
                var island = new List<ViewClusterNode> { views[i] };

                while (queue.Count > 0)
                {
                    int cur = queue.Dequeue();
                    var bA = views[cur].BoundingBox;
                    for (int j = 0; j < views.Count; j++)
                    {
                        if (visited[j]) continue;
                        var bB = views[j].BoundingBox;
                        double dx = Math.Max(0.0, Math.Max(bA.Min[0] - bB.Max[0], bB.Min[0] - bA.Max[0]));
                        double dy = Math.Max(0.0, Math.Max(bA.Min[1] - bB.Max[1], bB.Min[1] - bA.Max[1]));
                        if (Math.Sqrt(dx * dx + dy * dy) <= gapThreshold)
                        {
                            visited[j] = true;
                            queue.Enqueue(j);
                            island.Add(views[j]);
                        }
                    }
                }
                islands.Add(island);
            }

            var macroBoxes = new List<BoundingBox2D>();
            foreach (var island in islands)
            {
                double minX = island.Min(v => v.BoundingBox.Min[0]) - 15.0;
                double minY = island.Min(v => v.BoundingBox.Min[1]) - 15.0;
                double maxX = island.Max(v => v.BoundingBox.Max[0]) + 15.0;
                double maxY = island.Max(v => v.BoundingBox.Max[1]) + 15.0;
                macroBoxes.Add(new BoundingBox2D
                {
                    Min = new[] { Math.Round(minX, 2), Math.Round(minY, 2) },
                    Max = new[] { Math.Round(maxX, 2), Math.Round(maxY, 2) }
                });
            }

            return macroBoxes
                .OrderBy(b => b.Min[0])
                .ThenByDescending(b => b.Max[1])
                .ToList();
        }

        private static List<BoundingBox2D> SplitBoxByDividerLines(BoundingBox2D box, List<Segment2D> lines, int depth)
        {
            if (depth >= 3) return new List<BoundingBox2D> { box };

            double w = box.Max[0] - box.Min[0];
            double h = box.Max[1] - box.Min[1];
            if (w < 80.0 || h < 80.0) return new List<BoundingBox2D> { box };

            // Tìm đường kẻ đứng chia đôi vùng (chiều dài >= 75% chiều cao vùng, nằm cách 2 biên ít nhất 15% chiều rộng)
            var verticalDividers = lines
                .Where(l => Math.Abs(l.Start.X - l.End.X) < 0.8)
                .Where(l =>
                {
                    double x = l.Start.X;
                    double minY = Math.Min(l.Start.Y, l.End.Y);
                    double maxY = Math.Max(l.Start.Y, l.End.Y);
                    double spanY = Math.Min(maxY, box.Max[1]) - Math.Max(minY, box.Min[1]);
                    return x > box.Min[0] + w * 0.15 && x < box.Max[0] - w * 0.15 && spanY >= h * 0.75;
                })
                .OrderBy(l => Math.Abs(l.Start.X - (box.Min[0] + box.Max[0]) / 2.0))
                .ToList();

            if (verticalDividers.Count > 0)
            {
                double splitX = verticalDividers[0].Start.X;
                var leftBox = new BoundingBox2D { Min = new[] { box.Min[0], box.Min[1] }, Max = new[] { splitX, box.Max[1] } };
                var rightBox = new BoundingBox2D { Min = new[] { splitX, box.Min[1] }, Max = new[] { box.Max[0], box.Max[1] } };

                var res = new List<BoundingBox2D>();
                res.AddRange(SplitBoxByDividerLines(leftBox, lines, depth + 1));
                res.AddRange(SplitBoxByDividerLines(rightBox, lines, depth + 1));
                return res;
            }

            // Tìm đường kẻ ngang chia đôi vùng (chiều dài >= 75% chiều rộng vùng)
            var horizontalDividers = lines
                .Where(l => Math.Abs(l.Start.Y - l.End.Y) < 0.8)
                .Where(l =>
                {
                    double y = l.Start.Y;
                    double minX = Math.Min(l.Start.X, l.End.X);
                    double maxX = Math.Max(l.Start.X, l.End.X);
                    double spanX = Math.Min(maxX, box.Max[0]) - Math.Max(minX, box.Min[0]);
                    return y > box.Min[1] + h * 0.15 && y < box.Max[1] - h * 0.15 && spanX >= w * 0.75;
                })
                .OrderBy(l => Math.Abs(l.Start.Y - (box.Min[1] + box.Max[1]) / 2.0))
                .ToList();

            if (horizontalDividers.Count > 0)
            {
                double splitY = horizontalDividers[0].Start.Y;
                var bottomBox = new BoundingBox2D { Min = new[] { box.Min[0], box.Min[1] }, Max = new[] { box.Max[0], splitY } };
                var topBox = new BoundingBox2D { Min = new[] { box.Min[0], splitY }, Max = new[] { box.Max[0], box.Max[1] } };

                var res = new List<BoundingBox2D>();
                res.AddRange(SplitBoxByDividerLines(bottomBox, lines, depth + 1));
                res.AddRange(SplitBoxByDividerLines(topBox, lines, depth + 1));
                return res;
            }

            return new List<BoundingBox2D> { box };
        }

        private static List<OrthographicGroupNode> GroupOrthographicViews(List<ViewClusterNode> views, int regionIdx)
        {
            var groups = new List<OrthographicGroupNode>();
            var visited = new HashSet<string>();

            foreach (var v in views)
            {
                if (visited.Contains(v.ViewId)) continue;

                // Gom các hình chiếu thẳng hàng dọc (trùng dải tọa độ X > 55%)
                var stack = views.Where(other => OverlapRatio1D(
                    v.BoundingBox.Min[0], v.BoundingBox.Max[0],
                    other.BoundingBox.Min[0], other.BoundingBox.Max[0]) >= 0.55).ToList();

                if (stack.Count > 1)
                {
                    foreach (var s in stack) visited.Add(s.ViewId);
                    groups.Add(new OrthographicGroupNode
                    {
                        GroupId = $"ORTHO_{regionIdx:D2}_{groups.Count + 1:D2}",
                        AlignmentAxis = "VerticalStack",
                        ViewIds = stack.Select(s => s.ViewId).ToList()
                    });
                    continue;
                }

                // Gom các hình chiếu thẳng hàng ngang (trùng dải tọa độ Y > 55%)
                var row = views.Where(other => OverlapRatio1D(
                    v.BoundingBox.Min[1], v.BoundingBox.Max[1],
                    other.BoundingBox.Min[1], other.BoundingBox.Max[1]) >= 0.55).ToList();

                foreach (var r in row) visited.Add(r.ViewId);
                groups.Add(new OrthographicGroupNode
                {
                    GroupId = $"ORTHO_{regionIdx:D2}_{groups.Count + 1:D2}",
                    AlignmentAxis = row.Count > 1 ? "HorizontalRow" : "Standalone",
                    ViewIds = row.Select(r => r.ViewId).ToList()
                });
            }

            return groups;
        }

        private static bool IsCenterInside(BoundingBox2D inner, BoundingBox2D outer)
        {
            double cx = (inner.Min[0] + inner.Max[0]) / 2.0;
            double cy = (inner.Min[1] + inner.Max[1]) / 2.0;
            return cx >= outer.Min[0] && cx <= outer.Max[0] && cy >= outer.Min[1] && cy <= outer.Max[1];
        }

        private static double OverlapRatio1D(double aMin, double aMax, double bMin, double bMax)
        {
            double overlap = Math.Max(0, Math.Min(aMax, bMax) - Math.Max(aMin, bMin));
            double minLen = Math.Max(1e-6, Math.Min(aMax - aMin, bMax - bMin));
            return overlap / minLen;
        }
    }
}
