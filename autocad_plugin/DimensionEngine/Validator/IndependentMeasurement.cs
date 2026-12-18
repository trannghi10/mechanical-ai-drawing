using System;
using System.Collections.Generic;
using ODA.Drawings.TD_DbCoreIntegrated;

namespace AIDWGEditor.DimensionEngine.Validator
{
    public class IndependentCheckResult
    {
        public bool IsConsistent { get; set; }
        public string DimensionHandle { get; set; } = string.Empty;
        public double DimensionMeasurement { get; set; }
        public double TrueGeometricDistance { get; set; }
        public double Discrepancy { get; set; }
        public string FailureReason { get; set; } = string.Empty;
        public string Status { get; set; } = "PASS"; // PASS | FAIL_STALE_DEFPOINTS | FAIL_GEOMETRY_MISMATCH | MISSING_ENTITY
    }

    /// <summary>
    /// Bộ đo lường hình học độc lập (Independent Geometry Measurement).
    /// Khắc phục triệt để Lỗi 4: Thực hiện đo đạc độc lập trực tiếp từ các Entity nguồn trong DWG database,
    /// hỗ trợ đầy đủ các phân loại: HOLE_PCD_CHORD, SINGLE_SEGMENT, PARALLEL_EDGES, CURVED_PROFILE.
    /// </summary>
    public static class IndependentMeasurement
    {
        public static IndependentCheckResult MeasureAndVerify(
            OdDbDatabase db,
            OdDbDimension dimension,
            List<string> linkedEntityHandles,
            string featureType,
            double tolerance = 0.005)
        {
            var res = new IndependentCheckResult
            {
                DimensionHandle = dimension.getHandle().ascii(),
                DimensionMeasurement = dimension.measurement()
            };

            if (linkedEntityHandles == null || linkedEntityHandles.Count == 0)
            {
                res.IsConsistent = false;
                res.Status = "MISSING_ENTITY";
                res.FailureReason = "Dimension không có danh sách Entity nguồn liên kết";
                return res;
            }

            double trueDistance = 0.0;
            bool measured = false;

            // 1. Cặp lỗ bu-lông vành tròn (HOLE_PCD_CHORD)
            if (featureType == "HOLE_PCD_CHORD" && linkedEntityHandles.Count >= 2)
            {
                var id1 = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[0]));
                var id2 = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[1]));

                if (!id1.isNull() && !id2.isNull())
                {
                    using (var ent1 = id1.openObject(OpenMode.kForRead))
                    using (var ent2 = id2.openObject(OpenMode.kForRead))
                    {
                        if (ent1 is OdDbCircle c1 && ent2 is OdDbCircle c2)
                        {
                            trueDistance = Distance(c1.center(), c2.center());
                            measured = true;
                        }
                    }
                }
            }
            // 2. Chiều dài cung vành tròn giữa 2 tâm lỗ bu-lông (HOLE_PCD_ARC)
            else if (featureType == "HOLE_PCD_ARC" && linkedEntityHandles.Count >= 2)
            {
                var id1 = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[0]));
                var id2 = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[1]));

                if (!id1.isNull() && !id2.isNull())
                {
                    using (var ent1 = id1.openObject(OpenMode.kForRead))
                    using (var ent2 = id2.openObject(OpenMode.kForRead))
                    {
                        if (ent1 is OdDbCircle c1 && ent2 is OdDbCircle c2)
                        {
                            OdGePoint3d center = dimension.defpoint();
                            double d1 = Distance(c1.center(), center);
                            double d2 = Distance(c2.center(), center);
                            double rAvg = (d1 + d2) / 2.0;
                            double th1 = Math.Atan2(c1.center().y - center.y, c1.center().x - center.x);
                            double th2 = Math.Atan2(c2.center().y - center.y, c2.center().x - center.x);
                            double dth = Math.Abs(th1 - th2);
                            if (dth > Math.PI) dth = 2 * Math.PI - dth;
                            trueDistance = rAvg * dth;
                            measured = true;
                        }
                    }
                }
            }
            // 3. Chiều dài cung của thực thể ARC (ARC_LENGTH)
            else if (featureType == "ARC_LENGTH" && linkedEntityHandles.Count >= 1)
            {
                var id = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[0]));
                if (!id.isNull())
                {
                    using (var ent = id.openObject(OpenMode.kForRead))
                    {
                        if (ent is OdDbArc arc)
                        {
                            double dth = Math.Abs(arc.endAngle() - arc.startAngle());
                            if (dth > 2 * Math.PI) dth %= (2 * Math.PI);
                            trueDistance = arc.radius() * dth;
                            measured = true;
                        }
                    }
                }
            }
            // 4. Chiều dài đoạn thẳng (SINGLE_SEGMENT)
            else if (featureType == "SINGLE_SEGMENT" && linkedEntityHandles.Count >= 1)
            {
                var id = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[0]));
                if (!id.isNull())
                {
                    using (var ent = id.openObject(OpenMode.kForRead))
                    {
                        if (ent is OdDbLine line)
                        {
                            trueDistance = Distance(line.startPoint(), line.endPoint());
                            measured = true;
                        }
                    }
                }
            }
            // 3. Khoảng cách giữa 2 đường song song (PARALLEL_EDGES) - Đã bổ sung
            else if (featureType == "PARALLEL_EDGES" && linkedEntityHandles.Count >= 2)
            {
                var id1 = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[0]));
                var id2 = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[1]));

                if (!id1.isNull() && !id2.isNull())
                {
                    using (var ent1 = id1.openObject(OpenMode.kForRead))
                    using (var ent2 = id2.openObject(OpenMode.kForRead))
                    {
                        if (ent1 is OdDbLine l1 && ent2 is OdDbLine l2)
                        {
                            double v1x = l1.endPoint().x - l1.startPoint().x;
                            double v1y = l1.endPoint().y - l1.startPoint().y;
                            double len1 = Math.Sqrt(v1x * v1x + v1y * v1y);

                            if (len1 > 0.001)
                            {
                                double ux = v1x / len1;
                                double uy = v1y / len1;
                                double wx = l2.startPoint().x - l1.startPoint().x;
                                double wy = l2.startPoint().y - l1.startPoint().y;
                                double proj = wx * ux + wy * uy;
                                trueDistance = Math.Sqrt(Math.Max(0.0, (wx * wx + wy * wy) - (proj * proj)));
                                measured = true;
                            }
                        }
                    }
                }
            }
            // 4. Bán kính hoặc đường kính vành tròn (CURVED_PROFILE / CIRCLE_DIAMETER)
            else if (featureType == "CIRCLE_DIAMETER" || featureType == "CURVED_PROFILE")
            {
                var id = db.getOdDbObjectId(new OdDbHandle(linkedEntityHandles[0]));
                if (!id.isNull())
                {
                    using (var ent = id.openObject(OpenMode.kForRead))
                    {
                        bool isDiameter = dimension is OdDbDiametricDimension ||
                                          featureType == "CIRCLE_DIAMETER" ||
                                          (dimension.dimensionText() != null && (
                                              dimension.dimensionText().Contains("%%C", StringComparison.OrdinalIgnoreCase) ||
                                              dimension.dimensionText().Contains("Ø")));
                        if (ent is OdDbCircle c)
                        {
                            trueDistance = isDiameter ? (c.radius() * 2.0) : c.radius();
                            measured = true;
                        }
                        else if (ent is OdDbArc a)
                        {
                            trueDistance = isDiameter ? (a.radius() * 2.0) : a.radius();
                            measured = true;
                        }
                    }
                }
            }

            if (!measured)
            {
                res.IsConsistent = false;
                res.Status = "MISSING_ENTITY";
                res.FailureReason = "Không thể mở đối tượng hình học tương ứng từ Database ODA để đo độc lập";
                return res;
            }

            res.TrueGeometricDistance = trueDistance;
            res.Discrepancy = Math.Abs(trueDistance - res.DimensionMeasurement);

            if (res.Discrepancy > tolerance)
            {
                res.IsConsistent = false;
                res.Status = "FAIL_STALE_DEFPOINTS";
                res.FailureReason = $"Điểm đo Dimension chưa dời theo hình học mới! Khoảng cách hình học thực tế = {trueDistance:F3}mm, nhưng Dimension vẫn đang đo = {res.DimensionMeasurement:F3}mm (Lệch: {res.Discrepancy:F3}mm)";
            }
            else
            {
                res.IsConsistent = true;
                res.Status = "PASS";
                res.FailureReason = $"Hợp lệ hoàn toàn (Lệch độc lập: {res.Discrepancy:F4}mm <= {tolerance:F4}mm)";
            }

            return res;
        }

        private static double Distance(OdGePoint3d a, OdGePoint3d b)
        {
            double dx = a.x - b.x;
            double dy = a.y - b.y;
            double dz = a.z - b.z;
            return Math.Sqrt(dx * dx + dy * dy + dz * dz);
        }
    }
}
