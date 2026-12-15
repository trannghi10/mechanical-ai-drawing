using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.RegularExpressions;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Models;

namespace AIDWGEditor.DimensionEngine.Extractor
{
    public class DrawingContextExtractor
    {
        private const double BalloonMinRadius = 3.5;
        private const double BalloonMaxRadius = 10.0;
        private const double LeaderSnapTolerance = 1.5; // mm dung sai bắt điểm đầu mũi tên vào cạnh chi tiết
        private const double ConnectedGapTolerance = 0.25; // mm dung sai nối nét các chi tiết trong 1 cụm
        private const double ViewClusterGapThreshold = 80.0; // mm khoảng trống tối thiểu tách 2 hình chiếu

        public DrawingMapDocument Extract(Database db, string drawingName)
        {
            var docMap = new DrawingMapDocument
            {
                DrawingName = drawingName,
                Units = "mm"
            };

            using var tr = db.TransactionManager.StartTransaction();
            var bt = (BlockTable)tr.GetObject(db.BlockTableId, OpenMode.ForRead);
            var btr = (BlockTableRecord)tr.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForRead);

            var allEntities = new List<Entity>();
            var texts = new List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)>();
            var circles = new List<Circle>();
            var leaders = new List<Leader>();
            var mleaders = new List<MLeader>();
            var dimensions = new List<Dimension>();
            var geometryCurves = new List<Curve>();
            var blockRefs = new List<BlockReference>();
            var technicalSymbols = new List<Entity>();

            foreach (ObjectId objId in btr)
            {
                if (tr.GetObject(objId, OpenMode.ForRead) is not Entity ent || ent.Bounds == null)
                    continue;

                allEntities.Add(ent);

                switch (ent)
                {
                    case DBText dbt when !string.IsNullOrWhiteSpace(dbt.TextString):
                        texts.Add((dbt, dbt.TextString.Trim(), GetTextCenter(dbt), dbt.GeometricExtents));
                        break;
                    case MText mt when !string.IsNullOrWhiteSpace(mt.Text):
                        texts.Add((mt, CleanMText(mt.Text), GetTextCenter(mt), mt.GeometricExtents));
                        break;
                    case Table acadTbl:
                        for (int r = 0; r < acadTbl.Rows.Count; r++)
                        {
                            for (int c = 0; c < acadTbl.Columns.Count; c++)
                            {
                                try
                                {
                                    string cellTxt = CleanMText(acadTbl.Cells[r, c].TextString ?? string.Empty);
                                    if (!string.IsNullOrWhiteSpace(cellTxt))
                                    {
                                        var cExt = acadTbl.GeometricExtents;
                                        texts.Add((acadTbl, cellTxt, GetTextCenter(acadTbl), cExt));
                                    }
                                }
                                catch { }
                            }
                        }
                        break;
                    case Circle c:
                        circles.Add(c);
                        if (c.Radius < BalloonMinRadius || c.Radius > BalloonMaxRadius)
                            geometryCurves.Add(c); // Đường tròn lớn / nhỏ giữ trực tiếp trong hình học chi tiết
                        break;
                    case Leader ldr:
                        leaders.Add(ldr);
                        break;
                    case MLeader mldr:
                        mleaders.Add(mldr);
                        break;
                    case Dimension dim:
                        dimensions.Add(dim);
                        break;
                    case Ray:
                    case Xline:
                    case Hatch:
                    case FeatureControlFrame:
                    case Solid:
                    case Trace:
                        technicalSymbols.Add(ent);
                        break;
                    case Curve curve: // Line, Polyline, Arc, Ellipse, Spline
                        geometryCurves.Add(curve);
                        break;
                    case BlockReference br:
                        blockRefs.Add(br);
                        foreach (ObjectId attId in br.AttributeCollection)
                        {
                            try
                            {
                                if (tr.GetObject(attId, OpenMode.ForRead) is AttributeReference att &&
                                    !att.IsErased && !string.IsNullOrWhiteSpace(att.TextString) && att.Bounds != null)
                                {
                                    texts.Add((att, CleanMText(att.TextString), GetTextCenter(att), att.GeometricExtents));
                                }
                            }
                            catch { }
                        }
                        break;
                }
            }

            // BƯỚC 1: Nhận diện trước Khung tờ bản vẽ (Sheet Frames) & Bảng kê vật tư (BOM)
            var sheetDetector = new SheetFrameDetector();
            docMap.Sheets = sheetDetector.DetectSheets(allEntities, texts);

            var frameExcludeHandles = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var detectedFrameBoxes = new List<Extents3d>();
            var geomExts = new List<(Curve Curve, string Handle, Extents3d Ext)>(geometryCurves.Count);
            foreach (var gc in geometryCurves)
            {
                if (gc.Bounds != null)
                {
                    geomExts.Add((gc, gc.Handle.ToString(), gc.GeometricExtents));
                }
            }
            var dimExts = dimensions.Where(d => d.Bounds != null).Select(d => d.GeometricExtents).ToList();

            foreach (var ent in allEntities)
            {
                if (ent is Polyline pl && pl.Closed && pl.NumberOfVertices >= 4 && ent.Bounds != null)
                {
                    var ext = ent.GeometricExtents;
                    double fw = ext.MaxPoint.X - ext.MinPoint.X;
                    double fh = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (fw >= 350.0 && fh >= 240.0)
                    {
                        bool hasInner = geomExts.Any(g =>
                            g.Curve != ent &&
                            g.Ext.MinPoint.X > ext.MinPoint.X + 5.0 &&
                            g.Ext.MaxPoint.X < ext.MaxPoint.X - 5.0 &&
                            g.Ext.MinPoint.Y > ext.MinPoint.Y + 5.0 &&
                            g.Ext.MaxPoint.Y < ext.MaxPoint.Y - 5.0);
                        if (hasInner)
                        {
                            frameExcludeHandles.Add(ent.Handle.ToString());
                            detectedFrameBoxes.Add(ext);
                        }
                    }
                }
                else if (ent is BlockReference brFrame && ent.Bounds != null)
                {
                    var ext = ent.GeometricExtents;
                    double fw = ext.MaxPoint.X - ext.MinPoint.X;
                    double fh = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (fw >= 350.0 && fh >= 240.0)
                    {
                        bool hasInner = geomExts.Any(g =>
                            g.Ext.MinPoint.X > ext.MinPoint.X + 5.0 &&
                            g.Ext.MaxPoint.X < ext.MaxPoint.X - 5.0 &&
                            g.Ext.MinPoint.Y > ext.MinPoint.Y + 5.0 &&
                            g.Ext.MaxPoint.Y < ext.MaxPoint.Y - 5.0);
                        if (hasInner)
                        {
                            frameExcludeHandles.Add(brFrame.Handle.ToString());
                            detectedFrameBoxes.Add(ext);
                        }
                    }
                }
            }
            foreach (var s in docMap.Sheets)
            {
                if (!string.IsNullOrWhiteSpace(s.BorderHandle))
                    frameExcludeHandles.Add(s.BorderHandle);
            }
            // Loại bỏ các đường kẻ phân cách (Divider Lines) chạy xuyên suốt khung bản vẽ
            foreach (var ent in geometryCurves)
            {
                if (ent is Line dl)
                {
                    bool isVert = Math.Abs(dl.StartPoint.X - dl.EndPoint.X) < 0.8;
                    bool isHoriz = Math.Abs(dl.StartPoint.Y - dl.EndPoint.Y) < 0.8;
                    if (!isVert && !isHoriz) continue;
                    foreach (var fb in detectedFrameBoxes)
                    {
                        double fw = fb.MaxPoint.X - fb.MinPoint.X;
                        double fh = fb.MaxPoint.Y - fb.MinPoint.Y;
                        if (isVert && dl.StartPoint.X >= fb.MinPoint.X - 2.0 && dl.StartPoint.X <= fb.MaxPoint.X + 2.0 && dl.Length >= fh * 0.75)
                        {
                            frameExcludeHandles.Add(dl.Handle.ToString());
                            break;
                        }
                        if (isHoriz && dl.StartPoint.Y >= fb.MinPoint.Y - 2.0 && dl.StartPoint.Y <= fb.MaxPoint.Y + 2.0 && dl.Length >= fw * 0.75)
                        {
                            frameExcludeHandles.Add(dl.Handle.ToString());
                            break;
                        }
                    }
                }
            }

            // BƯỚC 1b: Bóc tách Bảng kê vật tư (BOM) & loại bỏ khung bảng tên / lịch sử sửa đổi
            var (bomItems, bomExtents) = ExtractBomTable(geometryCurves, texts);
            docMap.BomItems = bomItems;

            var titleTableZones = new List<Extents3d>();
            foreach (var brTbl in blockRefs)
            {
                string bn = (brTbl.Name ?? string.Empty).ToLowerInvariant();
                if ((bn.Contains("khung") || bn.Contains("title") || bn.Contains("frame")) && brTbl.Bounds != null)
                {
                    titleTableZones.Add(brTbl.GeometricExtents);
                    frameExcludeHandles.Add(brTbl.Handle.ToString());
                }
            }
            foreach (var fb in detectedFrameBoxes)
            {
                double fw = fb.MaxPoint.X - fb.MinPoint.X;
                double fh = fb.MaxPoint.Y - fb.MinPoint.Y;
                // Khung bảng tên góc dưới phải & bảng sửa đổi góc trên phải không chứa kích thước đo chi tiết
                var cornerCandidates = geomExts.Where(g =>
                    g.Curve is Polyline plTbl && plTbl.Closed &&
                    !frameExcludeHandles.Contains(g.Handle) &&
                    g.Ext.MinPoint.X >= fb.MinPoint.X - 5.0 &&
                    g.Ext.MaxPoint.X <= fb.MaxPoint.X + 5.0 &&
                    g.Ext.MinPoint.Y >= fb.MinPoint.Y - 5.0 &&
                    g.Ext.MaxPoint.Y <= fb.MaxPoint.Y + 5.0 &&
                    (g.Ext.MaxPoint.X - g.Ext.MinPoint.X) < fw * 0.65 &&
                    (g.Ext.MaxPoint.Y - g.Ext.MinPoint.Y) < fh * 0.40).ToList();

                foreach (var tc in cornerCandidates)
                {
                    var textInBox = texts.Where(t => IsInsideExtents(t.Ext, tc.Ext, 5.0))
                                         .Select(t => t.Content.ToLowerInvariant()).ToList();
                    bool looksLikeTitleOrRev = textInBox.Any(s =>
                        s.Contains("nội dung chỉnh sửa") || s.Contains("người lập") || s.Contains("tên sản phẩm") ||
                        s.Contains("mã tp") || s.Contains("mã btp") || s.Contains("f.03.01") || s.Contains("yckt"));
                    bool hasDimInside = dimExts.Any(de => IsInsideExtents(de, tc.Ext, 2.0));
                    if (looksLikeTitleOrRev && !hasDimInside)
                    {
                        titleTableZones.Add(tc.Ext);
                    }
                }
            }

            // Loại bỏ các đường thuộc khung bảng kê, khung bảng tên, khung tờ bản vẽ & đường kẻ phân cách khỏi tập hình học chi tiết
            var partCurves = geomExts
                .Where(g => !frameExcludeHandles.Contains(g.Handle))
                .Where(g => bomExtents == null || !IsInsideExtents(g.Ext, bomExtents.Value, 2.0))
                .Where(g => !titleTableZones.Any(tz => IsInsideExtents(g.Ext, tz, 2.0)))
                .Select(g => g.Curve)
                .ToList();

            // BƯỚC 2: Trích xuất tất cả Balloon (80% Circle+Text+Leader & 20% MLeader)
            var balloons = ExtractAllBalloons(circles, texts, leaders, mleaders, partCurves);
            var balloonCircleHandles = new HashSet<string>(
                balloons.Where(b => !string.IsNullOrWhiteSpace(b.CircleHandle)).Select(b => b.CircleHandle),
                StringComparer.OrdinalIgnoreCase);

            // Đưa toàn bộ đường tròn lỗ khoan / chi tiết kích thước R 3.5..10mm (không phải Balloon) trở lại tập hình học chi tiết
            foreach (var c in circles)
            {
                if (c.Radius >= BalloonMinRadius && c.Radius <= BalloonMaxRadius)
                {
                    string h = c.Handle.ToString();
                    if (!balloonCircleHandles.Contains(h) &&
                        !frameExcludeHandles.Contains(h) &&
                        (bomExtents == null || !IsInsideExtents(c.GeometricExtents, bomExtents.Value, 2.0)))
                    {
                        partCurves.Add(c);
                    }
                }
            }

            // Loại bỏ khung tờ bản vẽ / bảng kê khỏi tập BlockReference trước khi gom cụm chi tiết
            var partBlocks = blockRefs
                .Where(b => !frameExcludeHandles.Contains(b.Handle.ToString()))
                .Where(b => b.Bounds != null &&
                            (b.GeometricExtents.MaxPoint.X - b.GeometricExtents.MinPoint.X) < 1500.0 &&
                            (b.GeometricExtents.MaxPoint.Y - b.GeometricExtents.MinPoint.Y) < 1000.0)
                .Where(b => bomExtents == null || !IsInsideExtents(b.GeometricExtents, bomExtents.Value, 2.0))
                .Where(b => !titleTableZones.Any(tz => IsInsideExtents(b.GeometricExtents, tz, 2.0)))
                .ToList();

            // BƯỚC 3: Gom cụm các đường nét hình học thành các Chi tiết liên thông (Connected Components)
            var rawClusters = BuildConnectedPartClusters(partCurves, partBlocks);

            // BƯỚC 4: Gắn Dimension vào từng cụm chi tiết dựa trên điểm chân đường gióng
            AttachDimensionsToClusters(rawClusters, dimensions);

            // BƯỚC 5: Gắn Balloon vào cụm chi tiết & ánh xạ ngược lên Bảng kê (BOM)
            LinkBalloonsToClustersAndBom(balloons, rawClusters, docMap);

            // BƯỚC 6: Gom cụm các chi tiết thành từng Hình chiếu (Plan / Elevation / Detail)
            docMap.Views = GroupClustersIntoViews(rawClusters, texts, partCurves, bomExtents);
            AttachViewAnnotations(docMap.Views, technicalSymbols, leaders, mleaders, texts, bomExtents, frameExcludeHandles);

            // BƯỚC 7: Ánh xạ mỗi View & Cluster vào tờ bản vẽ tương ứng (Sheets đã nhận diện ở Bước 1)

            // Ánh xạ mỗi View & Cluster vào tờ bản vẽ tương ứng
            foreach (var view in docMap.Views)
            {
                var enclosingSheet = docMap.Sheets.FirstOrDefault(s =>
                    view.BoundingBox.Min[0] >= s.BoundingBox.Min[0] - 25.0 &&
                    view.BoundingBox.Max[0] <= s.BoundingBox.Max[0] + 25.0 &&
                    view.BoundingBox.Min[1] >= s.BoundingBox.Min[1] - 25.0 &&
                    view.BoundingBox.Max[1] <= s.BoundingBox.Max[1] + 25.0);

                if (enclosingSheet != null)
                {
                    view.SheetId = enclosingSheet.SheetId;
                    enclosingSheet.ViewIds.Add(view.ViewId);
                    foreach (var cluster in view.PartClusters)
                    {
                        cluster.SheetId = enclosingSheet.SheetId;
                    }
                }
            }

            // BƯỚC 8: Nếu chưa bóc tách được BOM dạng bảng tổng thể, tổng hợp danh mục BOM từ các tờ bản vẽ (Sheet Title Blocks)
            if (docMap.BomItems.Count == 0 && docMap.Sheets.Count > 0)
            {
                int itemIdx = 1;
                foreach (var s in docMap.Sheets)
                {
                    if (!string.IsNullOrWhiteSpace(s.PartCode) || !string.IsNullOrWhiteSpace(s.PartName))
                    {
                        var cells = new Dictionary<string, BomCellInfo>
                        {
                            ["item_no"] = new BomCellInfo { Text = itemIdx.ToString(), Handle = s.BorderHandle },
                            ["part_name"] = new BomCellInfo { Text = s.PartName, Handle = s.BorderHandle },
                            ["part_code"] = new BomCellInfo { Text = s.PartCode, Handle = s.BorderHandle },
                            ["material"] = new BomCellInfo { Text = s.Material, Handle = s.BorderHandle },
                            ["qty"] = new BomCellInfo { Text = s.Quantity, Handle = s.BorderHandle },
                            ["sheet_no"] = new BomCellInfo { Text = s.SheetNo, Handle = s.BorderHandle }
                        };

                        docMap.BomItems.Add(new BomItemNode
                        {
                            ItemNo = itemIdx.ToString(),
                            RawItemNo = s.SheetNo,
                            Cells = cells
                        });
                        itemIdx++;
                    }
                }
            }

            // BƯỚC 9: Xây dựng Đồ thị Ràng buộc Lắp ghép (Assembly Dependency Graph)
            var graphBuilder = new AssemblyGraphBuilder();
            docMap.AssemblyRelations = graphBuilder.BuildAssemblyRelations(rawClusters, circles, partCurves);

            // BƯỚC 10: Tự động phân vùng bản vẽ theo đường kẻ phân cách & gom nhóm hình chiếu thẳng hàng
            docMap.AutoRegions = LayoutPartitioner.PartitionDrawingAutomatically(db, tr, docMap.Views);

            tr.Commit();
            return docMap;
        }

        #region 1. Bóc tách Bảng kê vật tư (BOM Grid Reconstruction)

        private (List<BomItemNode> Items, Extents3d? BomBounds) ExtractBomTable(
            List<Curve> curves,
            List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)> texts)
        {
            var result = new List<BomItemNode>();

            // Tìm hàng tiêu đề bảng kê dựa vào từ khóa đặc trưng của nhà máy
            var headerKeywords = new[] { "STT", "ITEM", "MÃ HÀNG", "MÃ BTP", "MÃ VẬT TƯ", "PART NO", "TÊN CHI TIẾT", "VẬT TƯ", "QUY CÁCH", "VẬT LIỆU", "SL", "BẢNG KÊ" };
            var headerTexts = texts
                .Where(t => headerKeywords.Any(k => t.Content.Equals(k, StringComparison.OrdinalIgnoreCase)
                                                 || t.Content.ToUpperInvariant().Contains(k)))
                .ToList();

            if (headerTexts.Count < 3)
                return (result, null);

            // Thu thập toàn bộ các đoạn thẳng từ cả Line và Polyline
            var segments = new List<(Point3d Start, Point3d End)>();
            foreach (var c in curves)
            {
                if (c is Line l)
                {
                    segments.Add((l.StartPoint, l.EndPoint));
                }
                else if (c is Polyline pl)
                {
                    for (int i = 0; i < pl.NumberOfVertices; i++)
                    {
                        if (i == pl.NumberOfVertices - 1 && !pl.Closed) break;
                        int next = (i + 1) % pl.NumberOfVertices;
                        segments.Add((pl.GetPoint3dAt(i), pl.GetPoint3dAt(next)));
                    }
                }
            }

            // Nhóm các chữ tiêu đề nằm cùng một hàng Y (sai số +- 5mm)
            var headerRow = headerTexts
                .GroupBy(t => Math.Round(t.Pos.Y / 5.0) * 5.0)
                .OrderByDescending(g => g.Count())
                .First()
                .OrderBy(t => t.Pos.X)
                .ToList();

            double headerY = headerRow.Average(h => h.Pos.Y);
            double minX = headerRow.First().Ext.MinPoint.X - 20.0;
            double maxX = headerRow.Last().Ext.MaxPoint.X + 45.0;

            // Tìm các đoạn ngang thuộc bảng kê trong khoảng X của bảng
            var tableHLines = segments
                .Where(s => Math.Abs(s.Start.Y - s.End.Y) < 0.5
                         && Math.Min(s.Start.X, s.End.X) <= minX + 25.0
                         && Math.Max(s.Start.X, s.End.X) >= maxX - 25.0)
                .Select(s => s.Start.Y)
                .Distinct()
                .OrderByDescending(y => y)
                .ToList();

            if (tableHLines.Count < 2)
                return (result, null);

            // Xác định ranh giới cột dựa vào các đoạn dọc cắt qua hàng tiêu đề
            var colVLines = segments
                .Where(s => Math.Abs(s.Start.X - s.End.X) < 0.5
                         && Math.Max(s.Start.Y, s.End.Y) >= headerY - 5.0
                         && Math.Min(s.Start.Y, s.End.Y) <= headerY + 5.0)
                .Select(s => s.Start.X)
                .OrderBy(x => x)
                .ToList();

            // Khử trùng tọa độ X gần nhau (< 1mm)
            var distinctCols = new List<double>();
            foreach (var x in colVLines)
            {
                if (distinctCols.Count == 0 || Math.Abs(x - distinctCols.Last()) > 1.0)
                    distinctCols.Add(x);
            }

            if (distinctCols.Count < 3)
                return (result, null);

            // Map chỉ số cột -> Tên chuẩn hóa
            var colNameMap = new Dictionary<int, string>();
            for (int c = 0; c < distinctCols.Count - 1; c++)
            {
                double cMid = (distinctCols[c] + distinctCols[c + 1]) / 2.0;
                var hCell = headerRow.OrderBy(h => Math.Abs(h.Pos.X - cMid)).FirstOrDefault();
                colNameMap[c] = hCell.Ent != null ? NormalizeColumnName(hCell.Content) : $"col_{c}";
            }

            // Lọc các đường ngang nằm phía dưới hoặc phía trên tiêu đề
            double minY = tableHLines.Last();
            double maxY = tableHLines.First();
            var bomBounds = new Extents3d(
                new Point3d(distinctCols.First(), minY, 0),
                new Point3d(distinctCols.Last(), maxY, 0));

            // Duyệt từng hàng (giữa 2 đường ngang liên tiếp)
            for (int r = 0; r < tableHLines.Count - 1; r++)
            {
                double topY = tableHLines[r];
                double botY = tableHLines[r + 1];
                if (Math.Abs(topY - botY) < 2.5 || Math.Abs(topY - botY) > 35.0) continue;

                // Bỏ qua chính hàng tiêu đề
                if (headerY <= topY && headerY >= botY) continue;

                var rowCells = new Dictionary<string, BomCellInfo>();
                for (int c = 0; c < distinctCols.Count - 1; c++)
                {
                    double leftX = distinctCols[c];
                    double rightX = distinctCols[c + 1];

                    var cellTexts = texts
                        .Where(t => t.Pos.X >= leftX && t.Pos.X <= rightX && t.Pos.Y <= topY && t.Pos.Y >= botY)
                        .OrderBy(t => t.Pos.X)
                        .ToList();

                    if (cellTexts.Count > 0)
                    {
                        string combined = string.Join(" ", cellTexts.Select(x => x.Content));
                        string handle = cellTexts.First().Ent.Handle.ToString();
                        rowCells[colNameMap[c]] = new BomCellInfo { Text = combined, Handle = handle };
                    }
                }

                if (rowCells.TryGetValue("item_no", out var itemCell) && !string.IsNullOrWhiteSpace(itemCell.Text))
                {
                    string normNo = NormalizeItemNo(itemCell.Text);
                    if (!string.IsNullOrEmpty(normNo))
                    {
                        result.Add(new BomItemNode
                        {
                            ItemNo = normNo,
                            RawItemNo = itemCell.Text,
                            Cells = rowCells
                        });
                    }
                }
            }

            return (result, bomBounds);
        }

        private string NormalizeColumnName(string rawHeader)
        {
            string u = rawHeader.ToUpperInvariant();
            if (u.Contains("STT") || u.Contains("ITEM") || u == "NO") return "item_no";
            if (u.Contains("MÃ") || u.Contains("PART") || u.Contains("HÀNG")) return "part_code";
            if (u.Contains("TÊN") || u.Contains("NAME") || u.Contains("DESC") || u.Contains("VẬT TƯ")) return "part_name";
            if (u.Contains("QUY CÁCH") || u.Contains("KÍCH THƯỚC") || u.Contains("SPEC") || u.Contains("DIM")) return "spec";
            if (u.Contains("SL") || u.Contains("SỐ LƯỢNG") || u.Contains("QTY")) return "qty";
            if (u.Contains("VẬT LIỆU") || u.Contains("VL") || u.Contains("MAT")) return "material";
            if (u.Contains("GHI CHÚ") || u.Contains("CÔNG ĐOẠN") || u.Contains("NOTE")) return "notes";
            return rawHeader.Trim();
        }

        #endregion

        #region 2. Trích xuất Balloon (Circle + Text + Leader & MLeader)

        private List<BalloonNode> ExtractAllBalloons(
            List<Circle> circles,
            List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)> texts,
            List<Leader> leaders,
            List<MLeader> mleaders,
            List<Curve> partCurves)
        {
            var balloons = new List<BalloonNode>();

            // Dạng A (80%): Circle (R = 3.5..10mm) + Text bên trong + Leader chạm mép Circle
            var candidateCircles = circles
                .Where(c => c.Radius >= BalloonMinRadius && c.Radius <= BalloonMaxRadius)
                .ToList();

            foreach (var circle in candidateCircles)
            {
                // Tìm số nằm bên trong vòng tròn
                var innerText = texts.FirstOrDefault(t =>
                    t.Pos.DistanceTo(circle.Center) <= circle.Radius * 0.85 &&
                    Regex.IsMatch(t.Content.Trim(), @"^\d{1,3}[A-Za-z]?$"));

                if (innerText.Ent == null) continue;

                // Tìm Leader có điểm cuối (nơi gắn vào bong bóng) chạm gần mép Circle
                Leader? matchedLeader = null;
                Point3d arrowPt = Point3d.Origin;

                foreach (var ldr in leaders)
                {
                    if (ldr.NumVertices < 2) continue;
                    Point3d startPt = ldr.VertexAt(0); // Đầu mũi tên trong AutoCAD Leader luôn là Vertex 0
                    Point3d endPt = ldr.VertexAt(ldr.NumVertices - 1);

                    double distToRim = Math.Abs(endPt.DistanceTo(circle.Center) - circle.Radius);
                    if (distToRim <= 2.5)
                    {
                        matchedLeader = ldr;
                        arrowPt = startPt;
                        break;
                    }
                }

                if (matchedLeader != null)
                {
                    var (targetHandle, snapDist) = FindClosestGeometry(arrowPt, partCurves);
                    balloons.Add(new BalloonNode
                    {
                        ItemNo = NormalizeItemNo(innerText.Content),
                        CircleHandle = circle.Handle.ToString(),
                        TextHandle = innerText.Ent.Handle.ToString(),
                        LeaderHandle = matchedLeader.Handle.ToString(),
                        ArrowPoint = new[] { Math.Round(arrowPt.X, 3), Math.Round(arrowPt.Y, 3) },
                        TargetEntityHandle = targetHandle,
                        SnapDistanceMm = Math.Round(snapDist, 3)
                    });
                }
            }

            // Dạng B (20%): Đối tượng AutoCAD MLeader
            foreach (var mldr in mleaders)
            {
                string rawText = ExtractMLeaderNumber(mldr);
                string normNo = NormalizeItemNo(rawText);
                if (string.IsNullOrEmpty(normNo)) continue;

                var leaderIndexes = mldr.GetLeaderIndexes();
                foreach (int lIdx in leaderIndexes)
                {
                    var lineIndexes = mldr.GetLeaderLineIndexes(lIdx);
                    foreach (int lineIdx in lineIndexes)
                    {
                        if (mldr.VerticesCount(lineIdx) > 0)
                        {
                            Point3d arrowPt = mldr.GetFirstVertex(lineIdx);
                            var (targetHandle, snapDist) = FindClosestGeometry(arrowPt, partCurves);

                            balloons.Add(new BalloonNode
                            {
                                ItemNo = normNo,
                                LeaderHandle = mldr.Handle.ToString(),
                                ArrowPoint = new[] { Math.Round(arrowPt.X, 3), Math.Round(arrowPt.Y, 3) },
                                TargetEntityHandle = targetHandle,
                                SnapDistanceMm = Math.Round(snapDist, 3)
                            });
                        }
                    }
                }
            }

            return balloons;
        }

        private (string Handle, double Distance) FindClosestGeometry(Point3d arrowPt, List<Curve> curves)
        {
            string bestHandle = string.Empty;
            double bestDist = double.MaxValue;

            foreach (var curve in curves)
            {
                try
                {
                    var ext = curve.GeometricExtents;
                    if (arrowPt.X < ext.MinPoint.X - 5 || arrowPt.X > ext.MaxPoint.X + 5 ||
                        arrowPt.Y < ext.MinPoint.Y - 5 || arrowPt.Y > ext.MaxPoint.Y + 5)
                        continue;

                    Point3d closest = curve.GetClosestPointTo(arrowPt, false);
                    double dist = closest.DistanceTo(arrowPt);
                    if (dist < bestDist)
                    {
                        bestDist = dist;
                        bestHandle = curve.Handle.ToString();
                    }
                }
                catch { /* Bỏ qua thực thể hình học suy biến */ }
            }

            return bestDist <= LeaderSnapTolerance ? (bestHandle, bestDist) : (string.Empty, bestDist);
        }

        #endregion

        #region 3. Gom cụm Chi tiết liên thông & Gắn Dimension / Hình chiếu

        private List<PartOccurrenceNode> BuildConnectedPartClusters(List<Curve> curves, List<BlockReference> blocks)
        {
            var clusters = new List<PartOccurrenceNode>();
            int n = curves.Count;
            if (n > 0)
            {
                var visited = new bool[n];
                var curveExts = new Extents3d[n];
                const double cellSize = 500.0;
                var grid = new Dictionary<(long, long), List<int>>();

                for (int i = 0; i < n; i++)
                {
                    var ext = curves[i].GeometricExtents;
                    curveExts[i] = ext;
                    long cx0 = (long)Math.Floor((ext.MinPoint.X - ConnectedGapTolerance) / cellSize);
                    long cx1 = (long)Math.Floor((ext.MaxPoint.X + ConnectedGapTolerance) / cellSize);
                    long cy0 = (long)Math.Floor((ext.MinPoint.Y - ConnectedGapTolerance) / cellSize);
                    long cy1 = (long)Math.Floor((ext.MaxPoint.Y + ConnectedGapTolerance) / cellSize);
                    if ((cx1 - cx0 + 1) * (cy1 - cy0 + 1) > 144)
                    {
                        cx1 = cx0 + 11;
                        cy1 = cy0 + 11;
                    }
                    for (long gx = cx0; gx <= cx1; gx++)
                    {
                        for (long gy = cy0; gy <= cy1; gy++)
                        {
                            var key = (gx, gy);
                            if (!grid.TryGetValue(key, out var list))
                            {
                                list = new List<int>();
                                grid[key] = list;
                            }
                            list.Add(i);
                        }
                    }
                }

                var candidateCheck = new HashSet<int>();
                for (int i = 0; i < n; i++)
                {
                    if (visited[i]) continue;

                    var group = new List<Curve>();
                    var groupExts = new List<Extents3d>();
                    var queue = new Queue<int>();
                    queue.Enqueue(i);
                    visited[i] = true;

                    while (queue.Count > 0)
                    {
                        int currIdx = queue.Dequeue();
                        var curr = curves[currIdx];
                        var currExt = curveExts[currIdx];
                        group.Add(curr);
                        groupExts.Add(currExt);

                        long qx0 = (long)Math.Floor((currExt.MinPoint.X - ConnectedGapTolerance) / cellSize);
                        long qx1 = (long)Math.Floor((currExt.MaxPoint.X + ConnectedGapTolerance) / cellSize);
                        long qy0 = (long)Math.Floor((currExt.MinPoint.Y - ConnectedGapTolerance) / cellSize);
                        long qy1 = (long)Math.Floor((currExt.MaxPoint.Y + ConnectedGapTolerance) / cellSize);

                        candidateCheck.Clear();
                        if ((qx1 - qx0 + 1) * (qy1 - qy0 + 1) <= 144)
                        {
                            for (long gx = qx0; gx <= qx1; gx++)
                            {
                                for (long gy = qy0; gy <= qy1; gy++)
                                {
                                    if (grid.TryGetValue((gx, gy), out var cellList))
                                    {
                                        foreach (int j in cellList)
                                        {
                                            if (!visited[j]) candidateCheck.Add(j);
                                        }
                                    }
                                }
                            }
                        }

                        foreach (int j in candidateCheck)
                        {
                            if (visited[j]) continue;
                            if (!ExtentsOverlap(currExt, curveExts[j], ConnectedGapTolerance)) continue;
                            if (AreCurvesConnected(curr, curves[j], ConnectedGapTolerance))
                            {
                                visited[j] = true;
                                queue.Enqueue(j);
                            }
                        }
                    }

                    double minX = double.MaxValue, minY = double.MaxValue;
                    double maxX = double.MinValue, maxY = double.MinValue;
                    foreach (var e in groupExts)
                    {
                        if (e.MinPoint.X < minX) minX = e.MinPoint.X;
                        if (e.MinPoint.Y < minY) minY = e.MinPoint.Y;
                        if (e.MaxPoint.X > maxX) maxX = e.MaxPoint.X;
                        if (e.MaxPoint.Y > maxY) maxY = e.MaxPoint.Y;
                    }
                    clusters.Add(new PartOccurrenceNode
                    {
                        ClusterId = $"CL_{clusters.Count + 1:D3}",
                        GeometryHandles = group.Select(g => g.Handle.ToString()).ToList(),
                        BoundingBox = new BoundingBox2D
                        {
                            Min = new[] { Math.Round(minX, 2), Math.Round(minY, 2) },
                            Max = new[] { Math.Round(maxX, 2), Math.Round(maxY, 2) }
                        }
                    });
                }
            }

            // Gom thêm các BlockReference độc lập (bulông, nút chân nhựa, pat...)
            foreach (var br in blocks)
            {
                var ext = br.GeometricExtents;
                clusters.Add(new PartOccurrenceNode
                {
                    ClusterId = $"BLK_{clusters.Count + 1:D3}",
                    GeometryHandles = new List<string> { br.Handle.ToString() },
                    BoundingBox = new BoundingBox2D
                    {
                        Min = new[] { Math.Round(ext.MinPoint.X, 2), Math.Round(ext.MinPoint.Y, 2) },
                        Max = new[] { Math.Round(ext.MaxPoint.X, 2), Math.Round(ext.MaxPoint.Y, 2) }
                    }
                });
            }

            return clusters;
        }

        private void AttachDimensionsToClusters(List<PartOccurrenceNode> clusters, List<Dimension> dimensions)
        {
            foreach (var dim in dimensions)
            {
                Point3d p1 = Point3d.Origin;
                Point3d p2 = Point3d.Origin;
                string orientation = "Aligned";

                if (dim is AlignedDimension ad)
                {
                    p1 = ad.XLine1Point;
                    p2 = ad.XLine2Point;
                    orientation = Math.Abs(p1.Y - p2.Y) < 0.5 ? "Horizontal" :
                                  Math.Abs(p1.X - p2.X) < 0.5 ? "Vertical" : "Aligned";
                }
                else if (dim is RotatedDimension rd)
                {
                    p1 = rd.XLine1Point;
                    p2 = rd.XLine2Point;
                    orientation = Math.Abs(Math.Sin(rd.Rotation)) < 0.1 ? "Horizontal" :
                                  Math.Abs(Math.Cos(rd.Rotation)) < 0.1 ? "Vertical" : "Rotated";
                }
                else if (dim is ArcDimension arcd)
                {
                    p1 = arcd.XLine1Point;
                    p2 = arcd.XLine2Point;
                    orientation = "ArcLength";
                }
                else if (dim is RadialDimension radd)
                {
                    p1 = radd.Center;
                    p2 = radd.ChordPoint;
                    orientation = "Radial";
                }
                else if (dim is DiametricDimension dd)
                {
                    p1 = dd.ChordPoint;
                    p2 = dd.FarChordPoint;
                    orientation = "Diametric";
                }
                else
                {
                    p1 = dim.GeometricExtents.MinPoint;
                    p2 = dim.GeometricExtents.MaxPoint;
                }

                var dimNode = new DimensionNode
                {
                    Handle = dim.Handle.ToString(),
                    Measurement = Math.Round(dim.Measurement, 3),
                    TextOverride = dim.DimensionText ?? string.Empty,
                    Orientation = orientation,
                    ExtPoint1 = new[] { Math.Round(p1.X, 2), Math.Round(p1.Y, 2) },
                    ExtPoint2 = new[] { Math.Round(p2.X, 2), Math.Round(p2.Y, 2) }
                };

                // Gắn Dimension vào cụm có BoundingBox chạm tới ít nhất 1 chân đường gióng (dung sai 2mm)
                foreach (var cl in clusters)
                {
                    if (IsPointNearBox(p1, cl.BoundingBox, 2.0) || IsPointNearBox(p2, cl.BoundingBox, 2.0))
                    {
                        cl.AssociatedDimensions.Add(dimNode);
                    }
                }
            }
        }

        private void LinkBalloonsToClustersAndBom(
            List<BalloonNode> balloons,
            List<PartOccurrenceNode> clusters,
            DrawingMapDocument docMap)
        {
            foreach (var b in balloons)
            {
                if (string.IsNullOrEmpty(b.TargetEntityHandle))
                {
                    docMap.UnlinkedBalloons.Add(b);
                    continue;
                }

                var targetCluster = clusters.FirstOrDefault(c => c.GeometryHandles.Contains(b.TargetEntityHandle));
                if (targetCluster == null)
                {
                    docMap.UnlinkedBalloons.Add(b);
                    continue;
                }

                targetCluster.Balloon = b;

                var bomMatch = docMap.BomItems.FirstOrDefault(item => item.ItemNo == b.ItemNo);
                if (bomMatch != null)
                {
                    bomMatch.LinkedOccurrences.Add(targetCluster);
                }
            }
        }

        private List<ViewClusterNode> GroupClustersIntoViews(
            List<PartOccurrenceNode> clusters,
            List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)> texts,
            List<Curve> partCurves,
            Extents3d? bomBounds)
        {
            var views = new List<ViewClusterNode>();
            var visited = new bool[clusters.Count];

            // Phát hiện các khung bao trích chi tiết (vòng tròn kín hoặc hộp chữ nhật độc lập 40..450mm chứa các nét con bên trong)
            var detailCalloutBoxes = new List<Extents3d>();
            foreach (var c in partCurves)
            {
                if (c.Bounds == null) continue;
                var ext = c.GeometricExtents;
                double w = ext.MaxPoint.X - ext.MinPoint.X;
                double h = ext.MaxPoint.Y - ext.MinPoint.Y;
                if (c is Circle cir && cir.Radius >= 20.0 && cir.Radius <= 220.0)
                {
                    bool hasInnerCurve = partCurves.Any(other =>
                        other != c && other.Bounds != null &&
                        other.GeometricExtents.MinPoint.X > ext.MinPoint.X + 2.0 &&
                        other.GeometricExtents.MaxPoint.X < ext.MaxPoint.X - 2.0 &&
                        other.GeometricExtents.MinPoint.Y > ext.MinPoint.Y + 2.0 &&
                        other.GeometricExtents.MaxPoint.Y < ext.MaxPoint.Y - 2.0);
                    if (hasInnerCurve) detailCalloutBoxes.Add(ext);
                }
                else if (c is Polyline pl && pl.Closed && w >= 40.0 && w <= 450.0 && h >= 40.0 && h <= 450.0 && pl.NumberOfVertices >= 4)
                {
                    bool hasInnerCurve = partCurves.Any(other =>
                        other != c && other.Bounds != null &&
                        other.GeometricExtents.MinPoint.X > ext.MinPoint.X + 2.0 &&
                        other.GeometricExtents.MaxPoint.X < ext.MaxPoint.X - 2.0 &&
                        other.GeometricExtents.MinPoint.Y > ext.MinPoint.Y + 2.0 &&
                        other.GeometricExtents.MaxPoint.Y < ext.MaxPoint.Y - 2.0);
                    if (hasInnerCurve) detailCalloutBoxes.Add(ext);
                }
            }

            for (int i = 0; i < clusters.Count; i++)
            {
                if (visited[i]) continue;

                var viewParts = new List<PartOccurrenceNode>();
                var queue = new Queue<int>();
                queue.Enqueue(i);
                visited[i] = true;

                while (queue.Count > 0)
                {
                    int idx = queue.Dequeue();
                    viewParts.Add(clusters[idx]);

                    for (int j = 0; j < clusters.Count; j++)
                    {
                        if (visited[j]) continue;

                        double sizeA = (clusters[idx].BoundingBox.Max[0] - clusters[idx].BoundingBox.Min[0])
                                     + (clusters[idx].BoundingBox.Max[1] - clusters[idx].BoundingBox.Min[1]);
                        double sizeB = (clusters[j].BoundingBox.Max[0] - clusters[j].BoundingBox.Min[0])
                                     + (clusters[j].BoundingBox.Max[1] - clusters[j].BoundingBox.Min[1]);
                        double adaptiveGap = Math.Min(35.0, Math.Max(8.0, Math.Min(sizeA, sizeB) * 0.06));
                        if (BoxesDistance(clusters[idx].BoundingBox, clusters[j].BoundingBox) <= adaptiveGap)
                        {
                            visited[j] = true;
                            queue.Enqueue(j);
                        }
                    }
                }

                var viewBox = new BoundingBox2D
                {
                    Min = new[] { viewParts.Min(p => p.BoundingBox.Min[0]), viewParts.Min(p => p.BoundingBox.Min[1]) },
                    Max = new[] { viewParts.Max(p => p.BoundingBox.Max[0]), viewParts.Max(p => p.BoundingBox.Max[1]) }
                };

                string viewId = $"VIEW_{views.Count + 1:D2}";

                // Tìm nhãn tiêu đề hình chiếu nằm ngay phía dưới vùng View (ví dụ: HÌNH CHIẾU BẰNG, MẶT CẮT A-A, CHI TIẾT...)
                var labelText = texts
                    .Where(t => (bomBounds == null || !IsInsideExtents(t.Ext, bomBounds.Value, 2.0))
                             && t.Pos.X >= viewBox.Min[0] - 20 && t.Pos.X <= viewBox.Max[0] + 20
                             && t.Pos.Y <= viewBox.Min[1] && t.Pos.Y >= viewBox.Min[1] - 45
                             && t.Content.Length >= 3)
                    .OrderByDescending(t => t.Pos.Y)
                    .FirstOrDefault();

                string labelStr = labelText.Ent != null ? labelText.Content : $"Vùng hình chiếu {views.Count + 1}";
                double vw = viewBox.Max[0] - viewBox.Min[0];
                double vh = viewBox.Max[1] - viewBox.Min[1];

                bool labelIndicatesDetail = Regex.IsMatch(
                    labelStr,
                    @"\b(CHI\s*TIẾT|DETAIL|TRÍCH|PHÓNG\s*TO|TỶ\s*LỆ|SCALE|\d+\s*:\s*1)\b",
                    RegexOptions.IgnoreCase);

                bool enclosedInCallout = vw <= 460.0 && vh <= 460.0 && detailCalloutBoxes.Any(cb =>
                    viewBox.Min[0] >= cb.MinPoint.X - 5.0 && viewBox.Max[0] <= cb.MaxPoint.X + 5.0 &&
                    viewBox.Min[1] >= cb.MinPoint.Y - 5.0 && viewBox.Max[1] <= cb.MaxPoint.Y + 5.0);

                bool isDetailCallout = labelIndicatesDetail || enclosedInCallout;

                foreach (var p in viewParts)
                {
                    p.ViewId = viewId;
                    p.IsDetailCallout = isDetailCallout;
                }

                views.Add(new ViewClusterNode
                {
                    ViewId = viewId,
                    ViewLabel = labelStr,
                    IsDetailCallout = isDetailCallout,
                    BoundingBox = viewBox,
                    PartClusters = viewParts
                });
            }

            return views;
        }

        private void AttachViewAnnotations(
            List<ViewClusterNode> views,
            List<Entity> technicalSymbols,
            List<Leader> leaders,
            List<MLeader> mleaders,
            List<(Entity Ent, string Content, Point3d Pos, Extents3d Ext)> texts,
            Extents3d? bomBounds,
            HashSet<string> frameExcludeHandles)
        {
            if (views.Count == 0) return;

            var symbolCandidates = new List<(string Handle, Extents3d Ext)>();
            foreach (var sym in technicalSymbols)
            {
                string h = sym.Handle.ToString();
                if (frameExcludeHandles.Contains(h)) continue;
                try
                {
                    Extents3d ext;
                    if (sym is Ray r)
                        ext = new Extents3d(r.BasePoint, r.BasePoint);
                    else if (sym is Xline xl)
                        ext = new Extents3d(xl.BasePoint, xl.BasePoint);
                    else if (sym is FeatureControlFrame fcf)
                        ext = new Extents3d(fcf.Location, fcf.Location);
                    else if (sym.Bounds != null)
                        ext = sym.GeometricExtents;
                    else
                        continue;

                    if (bomBounds != null && IsInsideExtents(ext, bomBounds.Value, 2.0)) continue;
                    symbolCandidates.Add((h, ext));
                }
                catch { }
            }
            foreach (var ldr in leaders)
            {
                try { if (ldr.Bounds != null) symbolCandidates.Add((ldr.Handle.ToString(), ldr.GeometricExtents)); } catch { }
            }
            foreach (var mldr in mleaders)
            {
                try { if (mldr.Bounds != null) symbolCandidates.Add((mldr.Handle.ToString(), mldr.GeometricExtents)); } catch { }
            }
            foreach (var t in texts)
            {
                if (bomBounds != null && IsInsideExtents(t.Ext, bomBounds.Value, 2.0)) continue;
                symbolCandidates.Add((t.Ent.Handle.ToString(), t.Ext));
            }

            foreach (var view in views)
            {
                var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                double pad = 25.0;
                double vx1 = view.BoundingBox.Min[0] - pad;
                double vy1 = view.BoundingBox.Min[1] - pad;
                double vx2 = view.BoundingBox.Max[0] + pad;
                double vy2 = view.BoundingBox.Max[1] + pad;

                foreach (var (h, ext) in symbolCandidates)
                {
                    if (!seen.Add(h)) continue;
                    double w = ext.MaxPoint.X - ext.MinPoint.X;
                    double hdr = ext.MaxPoint.Y - ext.MinPoint.Y;
                    if (w > 400.0 || hdr > 350.0) continue; // Tránh tóm nhầm đường bao khung bản vẽ
                    bool overlapsView = !(ext.MaxPoint.X < vx1 || ext.MinPoint.X > vx2 ||
                                          ext.MaxPoint.Y < vy1 || ext.MinPoint.Y > vy2);
                    if (overlapsView)
                    {
                        view.AnnotationHandles.Add(h);
                    }
                }
            }
        }

        #endregion

        #region Helpers

        private string NormalizeItemNo(string raw)
        {
            var match = Regex.Match(raw.Trim(), @"^0*(\d+[A-Za-z]?)$");
            return match.Success ? match.Groups[1].Value.ToUpperInvariant() : string.Empty;
        }

        private string ExtractMLeaderNumber(MLeader mldr)
        {
            if (mldr.ContentType == ContentType.MTextContent && mldr.MText != null)
                return CleanMText(mldr.MText.Text);
            return string.Empty;
        }

        private string CleanMText(string raw)
        {
            return Regex.Replace(raw, @"{\\[^;]+;|\\[A-Za-z0-9]+;|{|}", "").Trim();
        }

        private Point3d GetTextCenter(Entity textEnt)
        {
            var ext = textEnt.GeometricExtents;
            return new Point3d((ext.MinPoint.X + ext.MaxPoint.X) / 2.0, (ext.MinPoint.Y + ext.MaxPoint.Y) / 2.0, 0);
        }

        private bool IsInsideExtents(Extents3d inner, Extents3d outer, double margin)
        {
            return inner.MinPoint.X >= outer.MinPoint.X - margin &&
                   inner.MaxPoint.X <= outer.MaxPoint.X + margin &&
                   inner.MinPoint.Y >= outer.MinPoint.Y - margin &&
                   inner.MaxPoint.Y <= outer.MaxPoint.Y + margin;
        }

        private bool ExtentsOverlap(Extents3d a, Extents3d b, double tol)
        {
            return !(a.MaxPoint.X + tol < b.MinPoint.X || b.MaxPoint.X + tol < a.MinPoint.X ||
                     a.MaxPoint.Y + tol < b.MinPoint.Y || b.MaxPoint.Y + tol < a.MinPoint.Y);
        }

        private bool AreCurvesConnected(Curve c1, Curve c2, double tol)
        {
            try
            {
                using var pts = new Point3dCollection();
                c1.IntersectWith(c2, Intersect.OnBothOperands, pts, IntPtr.Zero, IntPtr.Zero);
                if (pts.Count > 0) return true;

                if (c2.GetClosestPointTo(c1.StartPoint, false).DistanceTo(c1.StartPoint) <= tol) return true;
                if (c2.GetClosestPointTo(c1.EndPoint, false).DistanceTo(c1.EndPoint) <= tol) return true;
                if (c1.GetClosestPointTo(c2.StartPoint, false).DistanceTo(c2.StartPoint) <= tol) return true;
                if (c1.GetClosestPointTo(c2.EndPoint, false).DistanceTo(c2.EndPoint) <= tol) return true;
            }
            catch { }
            return false;
        }

        private BoundingBox2D ComputeGroupBounds(List<Curve> curves)
        {
            double minX = double.MaxValue, minY = double.MaxValue;
            double maxX = double.MinValue, maxY = double.MinValue;
            foreach (var c in curves)
            {
                var e = c.GeometricExtents;
                if (e.MinPoint.X < minX) minX = e.MinPoint.X;
                if (e.MinPoint.Y < minY) minY = e.MinPoint.Y;
                if (e.MaxPoint.X > maxX) maxX = e.MaxPoint.X;
                if (e.MaxPoint.Y > maxY) maxY = e.MaxPoint.Y;
            }
            return new BoundingBox2D
            {
                Min = new[] { Math.Round(minX, 2), Math.Round(minY, 2) },
                Max = new[] { Math.Round(maxX, 2), Math.Round(maxY, 2) }
            };
        }

        private bool IsPointNearBox(Point3d pt, BoundingBox2D box, double tol)
        {
            return pt.X >= box.Min[0] - tol && pt.X <= box.Max[0] + tol &&
                   pt.Y >= box.Min[1] - tol && pt.Y <= box.Max[1] + tol;
        }

        private double BoxesDistance(BoundingBox2D a, BoundingBox2D b)
        {
            double dx = Math.Max(0, Math.Max(a.Min[0] - b.Max[0], b.Min[0] - a.Max[0]));
            double dy = Math.Max(0, Math.Max(a.Min[1] - b.Max[1], b.Min[1] - a.Max[1]));
            return Math.Sqrt(dx * dx + dy * dy);
        }

        #endregion
    }
}
