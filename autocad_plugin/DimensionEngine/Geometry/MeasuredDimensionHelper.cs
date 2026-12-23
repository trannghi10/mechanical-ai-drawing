using System;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using System.Text.Json.Serialization;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>Kích thước tạm đo trên nét vẽ, dùng khi bản vẽ không ghi số ở chỗ cần sửa.</summary>
    public class MeasuredDimensionSpec
    {
        [JsonPropertyName("kind")] public string Kind { get; set; } = "linear";
        [JsonPropertyName("axis")] public int Axis { get; set; }
        [JsonPropertyName("p1")] public double[] P1 { get; set; } = new double[2];
        [JsonPropertyName("p2")] public double[] P2 { get; set; } = new double[2];
        [JsonPropertyName("line")] public double[] Line { get; set; } = new double[2];
        [JsonPropertyName("center")] public double[] Center { get; set; } = new double[2];
        [JsonPropertyName("radius")] public double Radius { get; set; }
        [JsonPropertyName("lfac")] public double Lfac { get; set; } = 1.0;
        [JsonPropertyName("digits")] public int Digits { get; set; } = 3;   // số lẻ người dùng nêu: nét 100.2 hiện "100" như người vẽ ghi
    }

    /// <summary>
    /// Dựng kích thước tạm lên bản chép của bản vẽ để cả quy trình sửa bám vào như kích thước thật, rồi gỡ đi khi sửa xong:
    /// bản vẽ trả về giữ đúng cách trình bày ban đầu (không tự thêm số).
    /// </summary>
    internal static class MeasuredDimensionHelper
    {
        public const string CreatedTag = "Measured Dimension";
        public const string RemovedTag = "Measured Dimension Result";

        public static void Create(Database db, Transaction tr, BlockTableRecord msp, IEnumerable<MeasuredDimensionSpec> specs,
                                  List<ChangeSummaryEntry> summary)
        {
            foreach (var s in specs)
            {
                Dimension dim;
                if (s.Kind == "linear")
                    dim = new RotatedDimension(s.Axis == 0 ? 0.0 : Math.PI / 2.0, P(s.P1), P(s.P2), P(s.Line), string.Empty, db.Dimstyle);
                else
                {
                    var c = P(s.Center);
                    var d = new Vector3d(s.Radius * Math.Cos(Math.PI / 4), s.Radius * Math.Sin(Math.PI / 4), 0);
                    dim = s.Kind == "radius"
                        ? new RadialDimension(c, c + d, s.Radius * 0.25, string.Empty, db.Dimstyle)
                        : new DiametricDimension(c + d, c - d, s.Radius * 0.25, string.Empty, db.Dimstyle);
                }
                dim.SetDatabaseDefaults(db);
                dim.DimensionStyle = db.Dimstyle;
                dim.Dimlfac = s.Lfac > 1e-9 ? s.Lfac : 1.0;
                dim.Dimdec = Math.Clamp(s.Digits, 0, 4);
                dim.Dimzin = 8;
                dim.Layer = "0";
                msp.AppendEntity(dim);
                tr.AddNewlyCreatedDBObject(dim, true);
                dim.RecomputeDimensionBlock(true);
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = dim.Handle.ToString(),
                    EntityType = dim.GetType().Name,
                    ChangeType = CreatedTag,
                    AfterValue = dim.Measurement.ToString("F4", CultureInfo.InvariantCulture)
                });
            }
        }

        /// <summary>Ghi lại số đo cuối cùng của kích thước tạm (để đối chiếu với số người dùng yêu cầu) rồi xóa nó.</summary>
        public static void Remove(Database db, Transaction tr, IEnumerable<string> handles, HashSet<ObjectId> modifiedIds,
                                  List<ChangeSummaryEntry> summary)
        {
            foreach (string h in handles.Distinct(StringComparer.OrdinalIgnoreCase))
            {
                if (!long.TryParse(h, NumberStyles.HexNumber, CultureInfo.InvariantCulture, out long v)) continue;
                if (!db.TryGetObjectId(new Handle(v), out ObjectId id) || id.IsErased) continue;
                if (tr.GetObject(id, OpenMode.ForWrite) is not Dimension dim) continue;
                summary.Add(new ChangeSummaryEntry
                {
                    EntityHandle = h,
                    EntityType = dim.GetType().Name,
                    ChangeType = RemovedTag,
                    AfterValue = dim.Measurement.ToString("F4", CultureInfo.InvariantCulture)
                });
                dim.Erase();
                modifiedIds.Remove(id);
            }
        }

        private static Point3d P(double[] v) => new Point3d(v[0], v[1], 0);
    }
}