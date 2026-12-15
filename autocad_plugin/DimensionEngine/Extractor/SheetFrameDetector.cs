using System;
using System.Collections.Generic;
using System.Linq;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Models;

namespace AIDWGEditor.DimensionEngine.Extractor
{
    public class SheetFrameDetector
    {
        public List<SheetInfoNode> DetectSheets(
            List<Entity> allEntities,
            List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)> allTexts)
        {
            var sheets = new List<SheetInfoNode>();

            // 1. Tìm tất cả các khung viền bao quanh (Polylines khép kín & cụm Line 4 cạnh chữ nhật)
            var candidateBoxes = new List<(Extents3d Bounds, string BorderHandle)>();

            foreach (var ent in allEntities)
            {
                if (ent is Polyline pl && pl.Closed && pl.NumberOfVertices >= 4)
                {
                    var ext = pl.GeometricExtents;
                    double w = ext.MaxPoint.X - ext.MinPoint.X;
                    double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (w < 400 || h < 250) continue;

                    double ratio = w / h;
                    if ((ratio >= 1.25 && ratio <= 1.65) || (ratio >= 0.60 && ratio <= 0.80))
                    {
                        candidateBoxes.Add((ext, pl.Handle.ToString()));
                    }
                }
            }

            // Nếu không có Polyline khép kín, ghép các Line chữ nhật
            if (candidateBoxes.Count == 0)
            {
                var longLines = allEntities.OfType<Line>()
                    .Where(l => l.Length > 400)
                    .ToList();

                var hLines = longLines.Where(l => Math.Abs(l.StartPoint.Y - l.EndPoint.Y) < 1.0).ToList();
                var vLines = longLines.Where(l => Math.Abs(l.StartPoint.X - l.EndPoint.X) < 1.0).ToList();

                foreach (var h1 in hLines)
                {
                    double y1 = h1.StartPoint.Y;
                    double minX1 = Math.Min(h1.StartPoint.X, h1.EndPoint.X);
                    double maxX1 = Math.Max(h1.StartPoint.X, h1.EndPoint.X);

                    var matchingH2 = hLines
                        .Where(h2 => Math.Abs(h2.StartPoint.Y - y1) > 250 &&
                                     Math.Abs(Math.Min(h2.StartPoint.X, h2.EndPoint.X) - minX1) < 20.0 &&
                                     Math.Abs(Math.Max(h2.StartPoint.X, h2.EndPoint.X) - maxX1) < 20.0)
                        .OrderBy(h2 => Math.Abs(h2.StartPoint.Y - y1))
                        .FirstOrDefault();

                    if (matchingH2 != null)
                    {
                        double y2 = matchingH2.StartPoint.Y;
                        double minY = Math.Min(y1, y2);
                        double maxY = Math.Max(y1, y2);
                        double w = maxX1 - minX1;
                        double h = maxY - minY;
                        double ratio = w / h;

                        if (ratio >= 1.25 && ratio <= 1.65)
                        {
                            var ext = new Extents3d(new Point3d(minX1, minY, 0), new Point3d(maxX1, maxY, 0));
                            if (!candidateBoxes.Any(b => Math.Abs(b.Bounds.MinPoint.X - minX1) < 50 && Math.Abs(b.Bounds.MinPoint.Y - minY) < 50))
                            {
                                candidateBoxes.Add((ext, h1.Handle.ToString()));
                            }
                        }
                    }
                }
            }

            // Khử khung trùng lặp hoặc lồng sát nhau (khung trong / khung ngoài tờ giấy)
            var distinctBoxes = new List<(Extents3d Bounds, string BorderHandle)>();
            foreach (var cand in candidateBoxes.OrderByDescending(b => (b.Bounds.MaxPoint.X - b.Bounds.MinPoint.X) * (b.Bounds.MaxPoint.Y - b.Bounds.MinPoint.Y)))
            {
                bool isDuplicate = distinctBoxes.Any(existing =>
                    Math.Abs(existing.Bounds.MinPoint.X - cand.Bounds.MinPoint.X) < 80.0 &&
                    Math.Abs(existing.Bounds.MinPoint.Y - cand.Bounds.MinPoint.Y) < 80.0 &&
                    Math.Abs(existing.Bounds.MaxPoint.X - cand.Bounds.MaxPoint.X) < 80.0 &&
                    Math.Abs(existing.Bounds.MaxPoint.Y - cand.Bounds.MaxPoint.Y) < 80.0);

                if (!isDuplicate)
                {
                    distinctBoxes.Add(cand);
                }
            }

            // Fallback nếu không có khung viền kín: gộp toàn bộ extents trong ModelSpace làm Tờ 1
            if (distinctBoxes.Count == 0 && allEntities.Count > 0)
            {
                var allExt = new Extents3d();
                bool hasExt = false;
                foreach (var e in allEntities)
                {
                    try
                    {
                        if (e.Bounds.HasValue)
                        {
                            if (!hasExt) { allExt = e.GeometricExtents; hasExt = true; }
                            else { allExt.AddExtents(e.GeometricExtents); }
                        }
                    }
                    catch { }
                }
                if (hasExt && (allExt.MaxPoint.X - allExt.MinPoint.X) > 100 && (allExt.MaxPoint.Y - allExt.MinPoint.Y) > 100)
                {
                    distinctBoxes.Add((allExt, "MODEL_SPACE_SHEET"));
                }
            }

            // 2. Với mỗi khung, bóc tách thông tin Khung tên và Bảng lịch sử sửa đổi
            int sheetIndex = 1;
            foreach (var (box, borderHandle) in distinctBoxes)
            {
                double minX = box.MinPoint.X;
                double minY = box.MinPoint.Y;
                double maxX = box.MaxPoint.X;
                double maxY = box.MaxPoint.Y;
                double w = maxX - minX;
                double h = maxY - minY;

                // Các text nằm trọn trong khung này
                var sheetTexts = allTexts
                    .Where(t => t.Pos.X >= minX && t.Pos.X <= maxX && t.Pos.Y >= minY && t.Pos.Y <= maxY)
                    .ToList();

                // Kiểm tra xem khung này có chứa tiêu đề / khung tên hợp lệ không (hỗ trợ mọi định dạng bản vẽ quốc tế & VN)
                bool hasTitleBlock = sheetTexts.Any(t =>
                    t.Content.Contains("DNTN", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("QUỐC TRƯỞNG", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Mã TP", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Tên sản phẩm", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Bản Vẽ", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Người lập", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Title", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Drawing", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("DWG", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Part Name", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Part No", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Assembly", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Scale", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Tỷ lệ", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Date", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Ngày", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Sheet", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Tờ", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Rev", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Vật liệu", StringComparison.OrdinalIgnoreCase) ||
                    t.Content.Contains("Material", StringComparison.OrdinalIgnoreCase));

                if (!hasTitleBlock && sheetTexts.Count < 5)
                    continue; // Bỏ qua các khung phụ không phải bản vẽ

                // Vùng Khung tên ở góc dưới bên phải (35% W x 30% H)
                double tbMinX = maxX - 0.40 * w;
                double tbMaxY = minY + 0.35 * h;
                var tbTexts = sheetTexts
                    .Where(t => t.Pos.X >= tbMinX && t.Pos.Y <= tbMaxY)
                    .ToList();

                string partName = "";
                string partCode = "";
                string sheetNo = "";
                string material = "";
                string quantity = "";

                for (int i = 0; i < tbTexts.Count; i++)
                {
                    string txt = tbTexts[i].Content;
                    if (txt.Contains("Mã BTP", StringComparison.OrdinalIgnoreCase) || txt.Contains("Mã TP", StringComparison.OrdinalIgnoreCase))
                    {
                        var nextTxt = tbTexts.Where(t => t.Pos.Y < tbTexts[i].Pos.Y && Math.Abs(t.Pos.X - tbTexts[i].Pos.X) < 80.0)
                                             .OrderByDescending(t => t.Pos.Y)
                                             .FirstOrDefault();
                        if (nextTxt.Ent != null) partCode = nextTxt.Content;
                    }
                    else if (txt.Contains("Tên sản phẩm", StringComparison.OrdinalIgnoreCase))
                    {
                        var nextTxt = tbTexts.Where(t => t.Pos.Y < tbTexts[i].Pos.Y)
                                             .OrderByDescending(t => t.Pos.Y)
                                             .FirstOrDefault();
                        if (nextTxt.Ent != null) partName = nextTxt.Content;
                    }
                    else if (txt.Contains("Vật Liệu", StringComparison.OrdinalIgnoreCase))
                    {
                        var nextTxt = tbTexts.Where(t => t.Pos.Y < tbTexts[i].Pos.Y)
                                             .OrderByDescending(t => t.Pos.Y)
                                             .FirstOrDefault();
                        if (nextTxt.Ent != null) material = nextTxt.Content;
                    }
                    else if (txt.Contains("Số Tờ", StringComparison.OrdinalIgnoreCase))
                    {
                        var nextTxt = tbTexts.Where(t => Math.Abs(t.Pos.Y - tbTexts[i].Pos.Y) < 15.0 && t.Pos.X > tbTexts[i].Pos.X)
                                             .OrderBy(t => t.Pos.X)
                                             .FirstOrDefault();
                        if (nextTxt.Ent != null) sheetNo = nextTxt.Content;
                    }
                    else if (txt.Contains("Số Lượng", StringComparison.OrdinalIgnoreCase))
                    {
                        var nextTxt = tbTexts.Where(t => t.Pos.Y < tbTexts[i].Pos.Y)
                                             .OrderByDescending(t => t.Pos.Y)
                                             .FirstOrDefault();
                        if (nextTxt.Ent != null) quantity = nextTxt.Content;
                    }
                }

                // Nếu chưa bắt được tên chi tiết từ nhãn, tìm dòng text dài nhất trong khung tên (loại trừ tên công ty/doanh nghiệp)
                if (string.IsNullOrEmpty(partName))
                {
                    var longest = tbTexts
                        .Where(t => t.Content.Length > 8 &&
                                    !t.Content.Contains("DNTN", StringComparison.OrdinalIgnoreCase) &&
                                    !t.Content.Contains("QUỐC TRƯỞNG", StringComparison.OrdinalIgnoreCase) &&
                                    !t.Content.Contains("CÔNG TY", StringComparison.OrdinalIgnoreCase) &&
                                    !t.Content.Contains("TNHH", StringComparison.OrdinalIgnoreCase) &&
                                    !t.Content.Contains("CORP", StringComparison.OrdinalIgnoreCase) &&
                                    !t.Content.Contains("COMPANY", StringComparison.OrdinalIgnoreCase))
                        .OrderByDescending(t => t.Content.Length)
                        .FirstOrDefault();
                    if (longest.Ent != null) partName = longest.Content;
                }

                string sheetId = borderHandle;
                string displayName = !string.IsNullOrWhiteSpace(partName) ? partName : $"Tờ {sheetIndex}";
                if (!string.IsNullOrWhiteSpace(sheetNo)) displayName += $" (Tờ {sheetNo})";

                // Vùng Bảng lịch sử sửa đổi ở góc trên bên phải (40% W x 30% H)
                double revMinX = maxX - 0.45 * w;
                double revMinY = maxY - 0.30 * h;
                var revTexts = sheetTexts
                    .Where(t => t.Pos.X >= revMinX && t.Pos.Y >= revMinY)
                    .ToList();

                var revisionRows = ExtractRevisionRows(revTexts);

                sheets.Add(new SheetInfoNode
                {
                    SheetId = sheetId,
                    SheetName = displayName,
                    SheetNo = sheetNo,
                    PartName = partName,
                    PartCode = partCode,
                    Material = material,
                    Quantity = quantity,
                    BorderHandle = borderHandle,
                    BoundingBox = new BoundingBox2D
                    {
                        Min = new[] { Math.Round(minX, 2), Math.Round(minY, 2) },
                        Max = new[] { Math.Round(maxX, 2), Math.Round(maxY, 2) }
                    },
                    RevisionTable = revisionRows
                });

                sheetIndex++;
            }

            return sheets.OrderBy(s => s.BoundingBox.Min[1]).ThenBy(s => s.BoundingBox.Min[0]).ToList();
        }

        private List<RevisionRowNode> ExtractRevisionRows(List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)> revTexts)
        {
            var rows = new List<RevisionRowNode>();
            var revNumTexts = revTexts.Where(t => System.Text.RegularExpressions.Regex.IsMatch(t.Content.Trim(), @"^0[1-9]$")).ToList();

            foreach (var rText in revNumTexts)
            {
                double rowY = rText.Pos.Y;
                var sameRow = revTexts
                    .Where(t => Math.Abs(t.Pos.Y - rowY) < 8.0 && t.Ent.Handle != rText.Ent.Handle)
                    .OrderBy(t => t.Pos.X)
                    .ToList();

                string desc = sameRow.FirstOrDefault(t => t.Content.Length > 5).Content ?? "";
                string date = sameRow.FirstOrDefault(t => t.Content.Contains("/") || t.Content.Contains("-")).Content ?? "";
                string author = sameRow.LastOrDefault(t => !string.IsNullOrEmpty(t.Content) && t.Content != desc && t.Content != date).Content ?? "";

                rows.Add(new RevisionRowNode
                {
                    RevNo = rText.Content.Trim(),
                    Description = desc,
                    Date = date,
                    Author = author,
                    Handle = rText.Ent.Handle.ToString()
                });
            }

            return rows;
        }
    }
}
