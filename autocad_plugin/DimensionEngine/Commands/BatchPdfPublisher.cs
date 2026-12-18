using System;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.PlottingServices;
using Autodesk.AutoCAD.Runtime;

[assembly: CommandClass(typeof(AIDWGEditor.DimensionEngine.Commands.BatchPdfPublisher))]

namespace AIDWGEditor.DimensionEngine.Commands
{
    public class PdfPublishRequest
    {
        public string OutputPdfDir { get; set; } = string.Empty;
        public string ApproverName { get; set; } = "Kỹ sư trưởng";
        public string ApprovalDate { get; set; } = DateTime.Now.ToString("dd/MM/yyyy");
        public string OrderCode { get; set; } = string.Empty;
        public List<SheetBoxInput> SheetsToPlot { get; set; } = new();
    }

    public class SheetBoxInput
    {
        public string SheetId { get; set; } = string.Empty;
        public string SheetTitle { get; set; } = string.Empty;
        public string LayoutName { get; set; } = "Model";
        public double[] Min { get; set; } = new double[2];
        public double[] Max { get; set; } = new double[2];
    }

    public class BatchPdfPublisher
    {
        [CommandMethod("PUBLISH_APPROVED_PDF")]
        public void PublishApprovedPdfCommand()
        {
            var doc = Application.DocumentManager.MdiActiveDocument;
            if (doc == null) return;

            var ed = doc.Editor;
            string reqPath = Environment.GetEnvironmentVariable("AI_DWG_PDF_REQ_PATH") ?? string.Empty;
            if (!File.Exists(reqPath))
            {
                ed.WriteMessage("\n[PDF Publisher] Khong tim thay file cau hinh AI_DWG_PDF_REQ_PATH.");
                return;
            }

            var req = JsonSerializer.Deserialize<PdfPublishRequest>(File.ReadAllText(reqPath));
            if (req == null || req.SheetsToPlot.Count == 0) return;

            Directory.CreateDirectory(req.OutputPdfDir);
            var db = doc.Database;

            short oldBgPlot = (short)Application.GetSystemVariable("BACKGROUNDPLOT");
            Application.SetSystemVariable("BACKGROUNDPLOT", 0);

            try
            {
                StampApprovalBlocks(db, req);
                ed.Regen();

                int pageIndex = 1;
                foreach (var sheet in req.SheetsToPlot)
                {
                    if (sheet.Min == null || sheet.Max == null || sheet.Min.Length < 2 || sheet.Max.Length < 2)
                        continue;

                    string safeName = string.Join("_", (sheet.SheetId ?? $"S{pageIndex}").Split(Path.GetInvalidFileNameChars()));
                    string pdfFile = Path.Combine(req.OutputPdfDir, $"Page_{pageIndex:D2}_{safeName}.pdf");

                    PlotWindowToPdf(doc, sheet.Min, sheet.Max, pdfFile, sheet.LayoutName);
                    ed.WriteMessage($"\n[PDF Publisher] Da xuat trang {pageIndex}: {pdfFile}");
                    pageIndex++;
                }
            }
            finally
            {
                Application.SetSystemVariable("BACKGROUNDPLOT", oldBgPlot);
            }
        }

        private void StampApprovalBlocks(Database db, PdfPublishRequest req)
        {
            using var tr = db.TransactionManager.StartTransaction();
            var layoutDict = (DBDictionary)tr.GetObject(db.LayoutDictionaryId, OpenMode.ForRead);

            foreach (var sheet in req.SheetsToPlot)
            {
                if (sheet.Min == null || sheet.Max == null || sheet.Min.Length < 2 || sheet.Max.Length < 2)
                    continue;

                double sheetW = Math.Abs(sheet.Max[0] - sheet.Min[0]);
                double sheetH = Math.Abs(sheet.Max[1] - sheet.Min[1]);
                if (sheetW <= 1.0 || sheetH <= 1.0)
                    continue;

                string layName = string.IsNullOrWhiteSpace(sheet.LayoutName) ? "Model" : sheet.LayoutName;
                if (!layoutDict.Contains(layName))
                    layName = "Model";

                var layout = (Layout)tr.GetObject(layoutDict.GetAt(layName), OpenMode.ForRead);
                var btr = (BlockTableRecord)tr.GetObject(layout.BlockTableRecordId, OpenMode.ForWrite);

                double stampH = Math.Max(3.5, Math.Min(16.0, sheetW * 0.0072));
                string stampStr = string.IsNullOrWhiteSpace(req.OrderCode)
                    ? $"DA DUYET XUAT XUONG | {req.ApproverName} | {req.ApprovalDate}"
                    : $"DA DUYET XUAT XUONG | {req.OrderCode} | {req.ApproverName} | {req.ApprovalDate}";

                double padX = stampH * 0.8;
                double padY = stampH * 0.6;
                double estW = stampH * stampStr.Length * 0.78;
                double xPos = sheet.Max[0] - Math.Max(estW + padX * 2, sheetW * 0.36) - (sheetW * 0.02);
                double yPos = sheet.Min[1] + (sheetH * 0.175);

                var stampText = new DBText
                {
                    Position = new Point3d(xPos, yPos, 0),
                    Height = stampH,
                    TextString = stampStr,
                    Color = Color.FromColorIndex(ColorMethod.ByAci, 3),
                };

                btr.AppendEntity(stampText);
                tr.AddNewlyCreatedDBObject(stampText, true);

                // Measure exact AutoCAD text width so border always wraps the full text cleanly
                double textW = estW;
                try
                {
                    var ext = stampText.GeometricExtents;
                    if (ext.MaxPoint.X > ext.MinPoint.X)
                        textW = ext.MaxPoint.X - ext.MinPoint.X;
                }
                catch { }
                double rightBound = sheet.Max[0] - (sheetW * 0.02);
                if (xPos + textW + padX > rightBound)
                {
                    xPos = Math.Max(sheet.Min[0] + padX * 2, rightBound - textW - padX);
                    stampText.Position = new Point3d(xPos, yPos, 0);
                }

                double boxW = textW + padX * 2;
                double boxH = stampH * 2.2;
                var border = new Polyline(4) { Closed = true, Color = Color.FromColorIndex(ColorMethod.ByAci, 3) };
                border.AddVertexAt(0, new Point2d(xPos - padX, yPos - padY), 0, 0, 0);
                border.AddVertexAt(1, new Point2d(xPos - padX + boxW, yPos - padY), 0, 0, 0);
                border.AddVertexAt(2, new Point2d(xPos - padX + boxW, yPos - padY + boxH), 0, 0, 0);
                border.AddVertexAt(3, new Point2d(xPos - padX, yPos - padY + boxH), 0, 0, 0);
                btr.AppendEntity(border);
                tr.AddNewlyCreatedDBObject(border, true);
            }

            tr.Commit();
        }

        private void PlotWindowToPdf(Document doc, double[] minPt, double[] maxPt, string outputPdfPath, string? layoutName)
        {
            var db = doc.Database;
            var ed = doc.Editor;
            string targetLayout = string.IsNullOrWhiteSpace(layoutName) ? "Model" : layoutName;
            if (!LayoutManager.Current.CurrentLayout.Equals(targetLayout, StringComparison.OrdinalIgnoreCase))
            {
                try { LayoutManager.Current.CurrentLayout = targetLayout; } catch { }
            }

            double minX = Math.Min(minPt[0], maxPt[0]);
            double minY = Math.Min(minPt[1], maxPt[1]);
            double maxX = Math.Max(minPt[0], maxPt[0]);
            double maxY = Math.Max(minPt[1], maxPt[1]);
            double dx = Math.Abs(maxX - minX);
            double dy = Math.Abs(maxY - minY);

            // Reset current view so DCS aligns 1:1 with WCS and zoom tightly onto the sheet window
            try
            {
                using var view = new ViewTableRecord
                {
                    CenterPoint = new Point2d((minX + maxX) * 0.5, (minY + maxY) * 0.5),
                    Target = Point3d.Origin,
                    ViewDirection = Vector3d.ZAxis,
                    ViewTwist = 0.0,
                    Width = Math.Max(10.0, dx * 1.05),
                    Height = Math.Max(10.0, dy * 1.05),
                };
                ed.SetCurrentView(view);
                ed.Regen();
            }
            catch { }

            using var tr = db.TransactionManager.StartTransaction();
            var layoutMgr = LayoutManager.Current;
            var layout = (Layout)tr.GetObject(layoutMgr.GetLayoutId(layoutMgr.CurrentLayout), OpenMode.ForRead);

            using var ps = new PlotSettings(layout.ModelType);
            ps.CopyFrom(layout);
            ps.PlotPlotStyles = false;

            var psv = PlotSettingsValidator.Current;
            psv.RefreshLists(ps);
            psv.SetCurrentStyleSheet(ps, "");
            psv.SetPlotConfigurationName(ps, "DWG To PDF.pc3", "ISO_full_bleed_A3_(420.00_x_297.00_MM)");
            psv.SetPlotOrigin(ps, new Point2d(0.0, 0.0));
            psv.SetPlotRotation(ps, dx >= dy ? PlotRotation.Degrees000 : PlotRotation.Degrees090);
            psv.SetPlotWindowArea(ps, new Extents2d(minX, minY, maxX, maxY));
            psv.SetPlotType(ps, Autodesk.AutoCAD.DatabaseServices.PlotType.Window);
            psv.SetUseStandardScale(ps, true);
            psv.SetStdScaleType(ps, StdScaleType.ScaleToFit);
            psv.SetPlotCentered(ps, true);

            using var pi = new PlotInfo { Layout = layout.ObjectId, OverrideSettings = ps };
            var piv = new PlotInfoValidator { MediaMatchingPolicy = MatchingPolicy.MatchEnabled };
            piv.Validate(pi);

            using var pe = PlotFactory.CreatePublishEngine();
            pe.BeginPlot(null, null);
            pe.BeginDocument(pi, doc.Name, null, 1, true, outputPdfPath);

            var ppi = new PlotPageInfo();
            pe.BeginPage(ppi, pi, true, null);
            pe.BeginGenerateGraphics(null);
            pe.EndGenerateGraphics(null);
            pe.EndPage(null);

            pe.EndDocument(null);
            pe.EndPlot(null);
            tr.Commit();
        }
    }
}
