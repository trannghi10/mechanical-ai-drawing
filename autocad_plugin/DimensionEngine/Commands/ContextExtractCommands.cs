using System;
using System.IO;
using System.Text.Encodings.Web;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.Runtime;
using AIDWGEditor.DimensionEngine.Extractor;
using AIDWGEditor.DimensionEngine.Editor;

[assembly: CommandClass(typeof(AIDWGEditor.DimensionEngine.Commands.ContextExtractCommands))]

namespace AIDWGEditor.DimensionEngine.Commands
{
    public class ContextExtractCommands
    {
        [CommandMethod("EXTRACT_DWG_MAP")]
        public void ExtractDwgMapCommand()
        {
            var doc = Application.DocumentManager.MdiActiveDocument;
            if (doc == null) return;

            var ed = doc.Editor;
            string dwgPath = doc.Name;
            string dwgName = Path.GetFileNameWithoutExtension(dwgPath);
            string outputDir = Path.GetDirectoryName(dwgPath) ?? @"D:\";

            string? envMapPath = Environment.GetEnvironmentVariable("AI_DWG_MAP_PATH");
            string outputPath = !string.IsNullOrWhiteSpace(envMapPath)
                ? envMapPath
                : Path.Combine(outputDir, $"{dwgName}_drawing_map.json");

            var extractor = new DrawingContextExtractor();
            var map = extractor.Extract(doc.Database, dwgName);

            var options = new JsonSerializerOptions
            {
                WriteIndented = true,
                Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
            };

            string json = JsonSerializer.Serialize(map, options);
            File.WriteAllText(outputPath, json);

            ed.WriteMessage($"\n[AI DWG Editor] Da xuat ban do so thanh cong: {outputPath}");
            ed.WriteMessage($"\n - So to ban ve (Sheets): {map.Sheets.Count}");
            ed.WriteMessage($"\n - So dong Bang ke (BOM): {map.BomItems.Count}");
            ed.WriteMessage($"\n - So vung Hinh chieu (Views): {map.Views.Count}");
            ed.WriteMessage($"\n - Balloon chua khop duoc net ve: {map.UnlinkedBalloons.Count}\n");
        }

        [CommandMethod("APPLY_DWG_EDITS")]
        public void ApplyDwgEditsCommand()
        {
            var doc = Application.DocumentManager.MdiActiveDocument;
            if (doc == null) return;

            var ed = doc.Editor;
            string dwgPath = doc.Name;
            string dwgName = Path.GetFileNameWithoutExtension(dwgPath);
            string dir = Path.GetDirectoryName(dwgPath) ?? @"D:\";

            string? envPlanPath = Environment.GetEnvironmentVariable("AI_DWG_PLAN_PATH");
            string? envResultPath = Environment.GetEnvironmentVariable("AI_DWG_RESULT_PATH");

            string editsPath = !string.IsNullOrWhiteSpace(envPlanPath)
                ? envPlanPath
                : Path.Combine(dir, $"{dwgName}_edits.json");

            string resultPath = !string.IsNullOrWhiteSpace(envResultPath)
                ? envResultPath
                : Path.Combine(dir, $"{dwgName}_result.json");

            if (!File.Exists(editsPath))
            {
                ed.WriteMessage($"\n[AI DWG Editor] Khong tim thay tep lenh sua: {editsPath}\n");
                WriteResult(resultPath, new EditBatchResult { Success = false, Message = $"Khong tim thay tep lenh sua: {editsPath}" });
                return;
            }

            try
            {
                string json = File.ReadAllText(editsPath);
                var request = JsonSerializer.Deserialize<EditBatchRequest>(json);
                if (request == null)
                {
                    ed.WriteMessage("\n[AI DWG Editor] Tep json rong hoac sai dinh dang.\n");
                    WriteResult(resultPath, new EditBatchResult { Success = false, Message = "Tep json rong hoac sai dinh dang." });
                    return;
                }

                var editor = new DatabaseEditEngine();
                var result = editor.ApplyBatchEdits(doc.Database, request);

                ed.WriteMessage($"\n[AI DWG Editor] {(result.Success ? "[THANH CONG]" : "[THAT BAI]")}: {result.Message}\n");
                WriteResult(resultPath, result);

                if (result.Success)
                {
                    ed.Regen();
                }
            }
            catch (System.Exception ex)
            {
                ed.WriteMessage($"\n[AI DWG Editor] Loi thuc thi: {ex.Message}\n");
                WriteResult(resultPath, new EditBatchResult { Success = false, Message = $"Loi ngoai le: {ex.Message}" });
            }
        }

        private void WriteResult(string path, EditBatchResult result)
        {
            try
            {
                var options = new JsonSerializerOptions
                {
                    WriteIndented = true,
                    Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
                };
                string json = JsonSerializer.Serialize(result, options);
                File.WriteAllText(path, json);
            }
            catch { }
        }
    }
}
