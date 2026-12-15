using System;
using System.Collections.Generic;
using ODA.Drawings.TD_DbCoreIntegrated;
using AIDWGEditor.DimensionEngine.Validator;

namespace AIDWGEditor.DimensionEngine
{
    public class DimensionValidationResult
    {
        public bool IsValid { get; set; }
        public string DimensionHandle { get; set; } = string.Empty;
        public string DimensionType { get; set; } = string.Empty;
        public double Expected { get; set; }
        public double DimensionMeasurement { get; set; }
        public double TrueGeometricDistance { get; set; }
        public double Difference { get; set; }
        public double ToleranceApplied { get; set; }
        public string Message { get; set; } = string.Empty;
        public string Status { get; set; } = "PENDING"; // PASS | FAIL_TOLERANCE | FAIL_STALE_DEFPOINTS | FAIL_TEXT_OVERRIDE | FAIL_AMBIGUOUS_MAPPING | FAIL_UNMATCHED
    }

    /// <summary>
    /// Bộ thẩm định Dimension tự động 2.0:
    /// - Kiểm tra trạng thái AMBIGUOUS_MAPPING và UNMATCHED trước khi xác nhận.
    /// - Đo đạc hình học độc lập trực tiếp từ các Entity nguồn.
    /// - Đối chiếu Text Override cố định với hình học thực tế.
    /// </summary>
    public static class OdaDimensionValidator
    {
        public static DimensionValidationResult ValidateWithGeometry(
            OdDbDatabase db,
            OdDbDimension dimension,
            DimensionGeometryLink link,
            double tolerance = 0.005)
        {
            if (dimension == null)
            {
                return new DimensionValidationResult
                {
                    IsValid = false,
                    Status = "NULL_ENTITY",
                    Message = "Đối tượng Dimension không tồn tại hoặc đã bị xóa"
                };
            }

            // 1. Kiểm tra trạng thái mapping trước tiên (Khắc phục lỗi bỏ sót AMBIGUOUS/UNMATCHED)
            if (link.MappingStatus == "AMBIGUOUS_MAPPING")
            {
                return new DimensionValidationResult
                {
                    IsValid = false,
                    DimensionHandle = dimension.getHandle().ascii(),
                    DimensionType = dimension.isA().name(),
                    Status = "FAIL_AMBIGUOUS_MAPPING",
                    Message = $"Liên kết hình học không rõ ràng: {link.DiagnosticMessage}. Cấm xuất bản vẽ!"
                };
            }

            if (link.MappingStatus == "UNMATCHED")
            {
                return new DimensionValidationResult
                {
                    IsValid = false,
                    DimensionHandle = dimension.getHandle().ascii(),
                    DimensionType = dimension.isA().name(),
                    Status = "FAIL_UNMATCHED",
                    Message = $"Dimension không tìm thấy đối tượng hình học nguồn: {link.DiagnosticMessage}. Cấm xuất bản vẽ!"
                };
            }

            // 2. Đo đạc độc lập từ các Entity nguồn
            var indep = IndependentMeasurement.MeasureAndVerify(
                db,
                dimension,
                link.SourceEntities,
                link.FeatureType,
                tolerance
            );

            var res = new DimensionValidationResult
            {
                DimensionHandle = dimension.getHandle().ascii(),
                DimensionType = dimension.isA().name(),
                Expected = link.MeasurementAfter > 0 ? link.MeasurementAfter : indep.TrueGeometricDistance,
                DimensionMeasurement = indep.DimensionMeasurement,
                TrueGeometricDistance = indep.TrueGeometricDistance,
                Difference = indep.Discrepancy,
                ToleranceApplied = tolerance,
                IsValid = indep.IsConsistent,
                Status = indep.Status,
                Message = indep.FailureReason
            };

            // 3. Kiểm tra trường hợp Text Override cố định bị lệch số
            string text = dimension.dimensionText();
            if (!string.IsNullOrEmpty(text) && !text.Contains("<>"))
            {
                if (double.TryParse(text, out double textNum))
                {
                    double textDiff = Math.Abs(indep.TrueGeometricDistance - textNum);
                    if (textDiff > tolerance)
                    {
                        res.IsValid = false;
                        res.Status = "FAIL_TEXT_OVERRIDE";
                        res.Message = $"Text ghi đè ({text}) không khớp giá trị hình học đo độc lập ({indep.TrueGeometricDistance:F2})";
                    }
                }
            }

            return res;
        }

        public static List<DimensionValidationResult> ValidateBatch(
            OdDbDatabase db,
            List<DimensionGeometryLink> links,
            double tolerance = 0.005)
        {
            var results = new List<DimensionValidationResult>();
            if (db == null || links == null) return results;

            foreach (var link in links)
            {
                var handle = new OdDbHandle(link.DimensionHandle);
                var id = db.getOdDbObjectId(handle);
                if (id.isNull())
                {
                    results.Add(new DimensionValidationResult
                    {
                        IsValid = false,
                        DimensionHandle = link.DimensionHandle,
                        Status = "HANDLE_NOT_FOUND",
                        Message = $"Không tìm thấy Handle {link.DimensionHandle} trong bản vẽ"
                    });
                    continue;
                }

                using (var ent = id.openObject(OpenMode.kForRead))
                {
                    if (ent is OdDbDimension dim)
                    {
                        var res = ValidateWithGeometry(db, dim, link, tolerance);
                        results.Add(res);
                    }
                }
            }

            return results;
        }
    }
}
