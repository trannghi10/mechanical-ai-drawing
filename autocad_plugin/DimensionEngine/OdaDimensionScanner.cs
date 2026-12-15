using System;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;
using ODA.Drawings.TD_DbCoreIntegrated;
using AIDWGEditor.DimensionEngine.Classifier;

namespace AIDWGEditor.DimensionEngine
{
    /// <summary>
    /// Dữ liệu thu thập từ một đối tượng Dimension trong file DWG thông qua ODA Drawings SDK.
    /// Không dựa vào chuỗi text để đoán kiểu, mà phân loại dựa trên class ODA thực tế.
    /// </summary>
    public class DimensionInfo
    {
        public string Handle { get; set; } = string.Empty;
        public string Type { get; set; } = string.Empty;
        public string Layer { get; set; } = string.Empty;
        public double Measurement { get; set; }
        public string DimensionText { get; set; } = string.Empty;
        
        // Phân loại chính xác Text Override (Lỗi 1 đã sửa)
        public TextOverrideKind TextKind { get; set; } = TextOverrideKind.AutoText;
        public bool HasTextOverride => TextKind == TextOverrideKind.FixedOverride;
        public bool IsFormattedOverride => TextKind == TextOverrideKind.FormattedOverride;

        public string DimensionStyle { get; set; } = string.Empty;

        // Tọa độ các điểm đo và đường gióng (định dạng "X,Y,Z")
        public string Point1 { get; set; } = string.Empty;
        public string Point2 { get; set; } = string.Empty;
        public string DimLinePoint { get; set; } = string.Empty;
        public string TextPosition { get; set; } = string.Empty;

        // Dành riêng cho kích thước cung tròn / bán kính / đường kính
        public string CenterPoint { get; set; } = string.Empty;
        public double ArcRadius { get; set; }
        public double StartAngle { get; set; }
        public double EndAngle { get; set; }
        public bool IsChordDimension { get; set; }

        // Cơ chế Associative Dimension (liên kết tự nhiên của ODA)
        public bool IsAssociative { get; set; }
        public List<string> AssociatedEntityHandles { get; set; } = new List<string>();

        // Cờ điều khiển quy trình cập nhật
        public bool NeedsUpdate { get; set; }
        public string Status { get; set; } = "SCANNED";
    }

    /// <summary>
    /// Bộ quét Dimension trực tiếp từ file DWG thông qua ODA Drawings SDK.
    /// Hỗ trợ quét ModelSpace và tích hợp bộ phân tích cú pháp Text Override 2.0.
    /// </summary>
    public static class OdaDimensionScanner
    {
        /// <summary>
        /// Quét toàn bộ Dimension trong ModelSpace của cơ sở dữ liệu DWG.
        /// </summary>
        public static List<DimensionInfo> ScanDatabase(OdDbDatabase db)
        {
            var results = new List<DimensionInfo>();
            if (db == null) return results;

            var modelSpaceId = db.getModelSpaceId();
            if (modelSpaceId.isNull()) return results;

            using (var modelSpace = (OdDbBlockTableRecord)modelSpaceId.openObject(OpenMode.kForRead))
            {
                if (modelSpace == null) return results;

                using (var iterator = modelSpace.newIterator())
                {
                    while (!iterator.done())
                    {
                        var entityId = iterator.entityId();
                        using (var entity = entityId.openObject(OpenMode.kForRead))
                        {
                            if (entity is OdDbDimension dimension)
                            {
                                var info = ExtractDimensionInfo(dimension);
                                if (info != null)
                                {
                                    results.Add(info);
                                }
                            }
                        }
                        iterator.step();
                    }
                }
            }

            return results;
        }

        /// <summary>
        /// Trích xuất chi tiết thuộc tính và điểm đo của một đối tượng Dimension.
        /// </summary>
        public static DimensionInfo ExtractDimensionInfo(OdDbDimension dim)
        {
            if (dim == null) return null;

            var info = new DimensionInfo
            {
                Handle = dim.getHandle().ascii(),
                Layer = dim.layer(),
                Measurement = dim.measurement(),
                DimensionText = dim.dimensionText() ?? string.Empty,
                TextPosition = FormatPoint(dim.textPosition())
            };

            // Phân loại chuẩn xác Text Override bằng DimensionTextParser (Khắc phục Lỗi 1)
            var parsedText = DimensionTextParser.Parse(info.DimensionText);
            info.TextKind = parsedText.Kind;

            // Kiểm tra Dimension Style
            var styleId = dim.dimensionStyle();
            if (!styleId.isNull())
            {
                using (var style = styleId.openObject(OpenMode.kForRead))
                {
                    if (style is OdDbDimStyleTableRecord dimStyle)
                    {
                        info.DimensionStyle = dimStyle.getName();
                    }
                }
            }

            // Phân loại chính xác dựa vào ODA Class Hierarchy
            switch (dim)
            {
                case OdDbRotatedDimension rotDim:
                    info.Type = "ROTATED";
                    info.Point1 = FormatPoint(rotDim.xLine1Point());
                    info.Point2 = FormatPoint(rotDim.xLine2Point());
                    info.DimLinePoint = FormatPoint(rotDim.dimLinePoint());
                    break;

                case OdDbAlignedDimension alignDim:
                    info.Type = "ALIGNED";
                    info.Point1 = FormatPoint(alignDim.xLine1Point());
                    info.Point2 = FormatPoint(alignDim.xLine2Point());
                    info.DimLinePoint = FormatPoint(alignDim.dimLinePoint());
                    break;

                case OdDbArcDimension arcDim:
                    info.Type = "ARC_LENGTH";
                    info.Point1 = FormatPoint(arcDim.xLine1Point());
                    info.Point2 = FormatPoint(arcDim.xLine2Point());
                    info.CenterPoint = FormatPoint(arcDim.centerPoint());
                    info.DimLinePoint = FormatPoint(arcDim.arcPoint());
                    break;

                case OdDbRadialDimension radDim:
                    info.Type = "RADIAL";
                    info.CenterPoint = FormatPoint(radDim.center());
                    info.Point1 = FormatPoint(radDim.chordPoint());
                    info.Point2 = FormatPoint(radDim.center());
                    break;

                case OdDbDiametricDimension diamDim:
                    info.Type = "DIAMETRIC";
                    info.Point1 = FormatPoint(diamDim.chordPoint());
                    info.Point2 = FormatPoint(diamDim.farChordPoint());
                    break;

                case OdDbOrdinateDimension ordDim:
                    info.Type = "ORDINATE";
                    info.Point1 = FormatPoint(ordDim.definingPoint());
                    info.Point2 = FormatPoint(ordDim.leaderEndPoint());
                    break;

                case OdDb3PointAngularDimension angDim:
                    info.Type = "ANGULAR_3POINT";
                    info.CenterPoint = FormatPoint(angDim.centerPoint());
                    info.Point1 = FormatPoint(angDim.xLine1Point());
                    info.Point2 = FormatPoint(angDim.xLine2Point());
                    info.DimLinePoint = FormatPoint(angDim.arcPoint());
                    break;

                default:
                    info.Type = dim.isA().name();
                    break;
            }

            // Kiểm tra liên kết Associative Dimension của ODA
            CheckAssociativeLink(dim, info);

            return info;
        }

        private static void CheckAssociativeLink(OdDbDimension dim, DimensionInfo info)
        {
            var extDictId = dim.extensionDictionary();
            if (extDictId.isNull()) return;

            using (var extDict = (OdDbDictionary)extDictId.openObject(OpenMode.kForRead))
            {
                if (extDict == null) return;

                if (extDict.has("ACAD_DIMASSOC"))
                {
                    info.IsAssociative = true;
                    var dimAssocId = extDict.getAt("ACAD_DIMASSOC");
                    if (!dimAssocId.isNull())
                    {
                        using (var dimAssoc = dimAssocId.openObject(OpenMode.kForRead))
                        {
                            if (dimAssoc != null)
                            {
                                info.Status = "ASSOCIATIVE_VALID";
                            }
                        }
                    }
                }
            }
        }

        private static string FormatPoint(OdGePoint3d pt)
        {
            return $"{pt.x:F4},{pt.y:F4},{pt.z:F4}";
        }

        public static void ExportToJson(List<DimensionInfo> list, string filePath)
        {
            var options = new JsonSerializerOptions { WriteIndented = true };
            string json = JsonSerializer.Serialize(list, options);
            File.WriteAllText(filePath, json);
        }
    }
}
