using System;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;
using ODA.Drawings.TD_DbCoreIntegrated;
using AIDWGEditor.DimensionEngine.Core;
using AIDWGEditor.DimensionEngine.Geometry;

namespace AIDWGEditor.DimensionEngine
{
    public class DimensionGeometryLink
    {
        public string DimensionHandle { get; set; } = string.Empty;
        public string DimensionType { get; set; } = string.Empty;
        public List<string> SourceEntities { get; set; } = new List<string>();
        public double MeasurementBefore { get; set; }
        public double MeasurementAfter { get; set; }
        public string UpdatePolicy { get; set; } = "FOLLOW_GEOMETRY";
        public string FeatureType { get; set; } = "SEGMENT";
        public double ConfidenceScore { get; set; } = 1.0;
        public string MappingStatus { get; set; } = "MATCHED"; // MATCHED | AMBIGUOUS_MAPPING | UNMATCHED
        public string DiagnosticMessage { get; set; } = string.Empty;
    }

    /// <summary>
    /// Bộ liên kết thông minh 2.0:
    /// - Hỗ trợ thu thập hình học trong cả ModelSpace và các Block lồng nhau (Khắc phục Lỗi 5).
    /// - Áp dụng Adaptive Tolerance và Dual-point verification (Khắc phục Lỗi 2, 3).
    /// </summary>
    public static class OdaGeometryMapper
    {
        public static List<DimensionGeometryLink> BuildGeometryMap(
            OdDbDatabase db,
            List<DimensionInfo> scannedDimensions,
            OdDbObjectId? targetBlockId = null)
        {
            var links = new List<DimensionGeometryLink>();
            if (db == null || scannedDimensions == null) return links;

            // Thu thập hình học từ Block chỉ định hoặc ModelSpace
            var geometricEntities = CollectGeometricEntities(db, targetBlockId);

            foreach (var dimInfo in scannedDimensions)
            {
                double adaptiveTolerance = DrawingUnitResolver.CalculateAdaptiveTolerance(db, dimInfo.Measurement);
                var matchResult = GeometryMatcher.MatchStrict(dimInfo, geometricEntities, adaptiveTolerance);

                string updatePolicy = "FOLLOW_GEOMETRY";
                if (dimInfo.Measurement <= 60.0 && (dimInfo.Layer.Contains("CROSS") || dimInfo.Layer.Contains("BAR")))
                {
                    updatePolicy = "FIXED_MARGIN";
                }

                links.Add(new DimensionGeometryLink
                {
                    DimensionHandle = dimInfo.Handle,
                    DimensionType = dimInfo.Type,
                    SourceEntities = matchResult.MatchedEntityHandles,
                    MeasurementBefore = dimInfo.Measurement,
                    UpdatePolicy = updatePolicy,
                    FeatureType = matchResult.FeatureType,
                    ConfidenceScore = matchResult.ConfidenceScore,
                    MappingStatus = matchResult.Status,
                    DiagnosticMessage = matchResult.DiagnosticMessage
                });
            }

            return links;
        }

        public static List<GeometricEntityCandidate> CollectGeometricEntities(
            OdDbDatabase db,
            OdDbObjectId? targetBlockId = null)
        {
            var list = new List<GeometricEntityCandidate>();
            if (db == null) return list;

            var btrId = (targetBlockId.HasValue && !targetBlockId.Value.isNull())
                ? targetBlockId.Value
                : db.getModelSpaceId();

            if (btrId.isNull()) return list;

            using (var block = (OdDbBlockTableRecord)btrId.openObject(OpenMode.kForRead))
            {
                if (block == null) return list;

                using (var iterator = block.newIterator())
                {
                    while (!iterator.done())
                    {
                        var id = iterator.entityId();
                        using (var ent = id.openObject(OpenMode.kForRead))
                        {
                            if (ent is OdDbLine line)
                            {
                                list.Add(new GeometricEntityCandidate
                                {
                                    Handle = line.getHandle().ascii(),
                                    Type = "LINE",
                                    StartPoint = line.startPoint(),
                                    EndPoint = line.endPoint(),
                                    Layer = line.layer()
                                });
                            }
                            else if (ent is OdDbCircle circle)
                            {
                                list.Add(new GeometricEntityCandidate
                                {
                                    Handle = circle.getHandle().ascii(),
                                    Type = "CIRCLE",
                                    Center = circle.center(),
                                    Radius = circle.radius(),
                                    Layer = circle.layer()
                                });
                            }
                            else if (ent is OdDbArc arc)
                            {
                                list.Add(new GeometricEntityCandidate
                                {
                                    Handle = arc.getHandle().ascii(),
                                    Type = "ARC",
                                    Center = arc.center(),
                                    Radius = arc.radius(),
                                    StartAngle = arc.startAngle(),
                                    EndAngle = arc.endAngle(),
                                    Layer = arc.layer()
                                });
                            }
                        }
                        iterator.step();
                    }
                }
            }

            return list;
        }

        public static void SaveMapping(List<DimensionGeometryLink> links, string outputPath)
        {
            var options = new JsonSerializerOptions { WriteIndented = true };
            string json = JsonSerializer.Serialize(links, options);
            File.WriteAllText(outputPath, json);
        }
    }

    public class GeometricEntityCandidate
    {
        public string Handle { get; set; } = string.Empty;
        public string Type { get; set; } = string.Empty;
        public string Layer { get; set; } = string.Empty;
        public OdGePoint3d StartPoint { get; set; }
        public OdGePoint3d EndPoint { get; set; }
        public OdGePoint3d Center { get; set; }
        public double Radius { get; set; }
        public double StartAngle { get; set; }
        public double EndAngle { get; set; }
    }
}
