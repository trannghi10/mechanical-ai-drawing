using System;
using System.Collections.Generic;
using System.Text.Json.Serialization;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>
    /// Đổi kích thước một ELLIPSE (trong model space hoặc trong định nghĩa block) giữ nguyên tâm và hướng trục:
    /// MajorLength / MinorLength là độ dài TRỌN trục mới (vd tấm đế oval 911x606 -> 909x604).
    /// </summary>
    public class EllipseResizeOperation
    {
        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;

        [JsonPropertyName("major")]
        public double MajorLength { get; set; }

        [JsonPropertyName("minor")]
        public double MinorLength { get; set; }
    }

    public static class EllipseResizeHelper
    {
        public static void Apply(Database db, Transaction tr, EllipseResizeOperation op, HashSet<ObjectId> modifiedIds,
                                 List<ChangeSummaryEntry> summary)
        {
            if (op == null || string.IsNullOrWhiteSpace(op.Handle) || op.MajorLength <= 0 || op.MinorLength <= 0) return;
            long hv;
            try { hv = Convert.ToInt64(op.Handle, 16); } catch { return; }
            if (!db.TryGetObjectId(new Handle(hv), out ObjectId id) || id.IsNull || id.IsErased) return;
            if (tr.GetObject(id, OpenMode.ForWrite) is not Ellipse el || el.IsErased) return;

            double oldMaj = el.MajorAxis.Length * 2.0;
            double oldMin = oldMaj * el.RadiusRatio;
            double maj = op.MajorLength, min = op.MinorLength;
            Vector3d dir = el.MajorAxis.GetNormal();
            if (min > maj)
            {
                // trục chính đổi chỗ: trục mới theo hướng trục phụ cũ
                dir = el.Normal.CrossProduct(dir).GetNormal();
                (maj, min) = (min, maj);
            }
            double sa = el.StartAngle, ea = el.EndAngle;
            bool full = Math.Abs(Math.Abs(ea - sa) - 2 * Math.PI) < 1e-6 || Math.Abs(ea - sa) < 1e-9;
            el.Set(el.Center, el.Normal, dir * (maj / 2.0), min / maj, full ? 0.0 : sa, full ? 2 * Math.PI : ea);
            el.RecordGraphicsModified(true);
            modifiedIds.Add(id);

            // Ellipse trong block: báo các block reference vẽ lại
            if (el.OwnerId != db.CurrentSpaceId && tr.GetObject(el.OwnerId, OpenMode.ForRead) is BlockTableRecord btr && !btr.IsLayout)
            {
                foreach (ObjectId rid in btr.GetBlockReferenceIds(true, false))
                {
                    if (tr.GetObject(rid, OpenMode.ForWrite) is BlockReference br && !br.IsErased)
                    {
                        br.RecordGraphicsModified(true);
                        modifiedIds.Add(rid);
                    }
                }
            }
            summary.Add(new ChangeSummaryEntry
            {
                EntityHandle = op.Handle,
                EntityType = "Ellipse",
                ChangeType = "Ellipse Resize",
                BeforeValue = $"{oldMaj:0.###}x{oldMin:0.###}",
                AfterValue = $"{op.MajorLength:0.###}x{op.MinorLength:0.###}"
            });
        }
    }
}
