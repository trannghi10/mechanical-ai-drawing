using System;
using ODA.Drawings.TD_DbCoreIntegrated;

namespace AIDWGEditor.DimensionEngine.Core
{
    public enum DrawingUnits
    {
        Unspecified = 0,
        Inches = 1,
        Feet = 2,
        Millimeters = 4,
        Centimeters = 5,
        Meters = 6
    }

    /// <summary>
    /// Giải quyết đơn vị bản vẽ, tỷ lệ và tính toán dung sai bắt điểm động (Adaptive Tolerance).
    /// Đã khắc phục triệt để:
    /// 1. Lỗi fallback: Khi INSUNITS = 0 (Unspecified), chạy tiếp sang kiểm tra biến MEASUREMENT (kMetric vs kEnglish).
    /// 2. Lỗi nhân đôi unitScale: featureNominalSize vốn đã mang đơn vị của bản vẽ, không nhân thêm unitScale.
    /// </summary>
    public static class DrawingUnitResolver
    {
        public static DrawingUnits ResolveUnits(OdDbDatabase db)
        {
            if (db == null) return DrawingUnits.Millimeters;

            try
            {
                short insUnits = (short)db.getInsunits();
                // Chỉ trả về nếu insUnits > 0 và hợp lệ trong enum
                if (insUnits > 0 && Enum.IsDefined(typeof(DrawingUnits), (int)insUnits))
                {
                    return (DrawingUnits)insUnits;
                }

                // Fallback khi INSUNITS = 0 (Unspecified): kiểm tra biến MEASUREMENT
                bool isMetric = db.measurement() == MeasurementValue.kMetric;
                return isMetric ? DrawingUnits.Millimeters : DrawingUnits.Inches;
            }
            catch
            {
                return DrawingUnits.Millimeters;
            }
        }

        public static double CalculateAdaptiveTolerance(
            OdDbDatabase db,
            double featureNominalSize = 0.0)
        {
            var units = ResolveUnits(db);

            // featureNominalSize vốn dĩ đã mang đơn vị của bản vẽ (ví dụ: 20mm hoặc 20 inch)
            if (featureNominalSize > 0.0)
            {
                // Dung sai tỉ lệ 0.1% ~ 0.5% kích thước đối tượng trực tiếp theo đơn vị bản vẽ
                double dynamicTol = featureNominalSize * 0.005;

                // Cận dung sai theo đơn vị bản vẽ
                double minTol = units == DrawingUnits.Inches ? 0.002 : 0.05;
                double maxTol = units == DrawingUnits.Inches ? 0.12 : 3.0;

                return Math.Clamp(dynamicTol, minTol, maxTol);
            }

            // Dung sai mặc định khi chưa rõ kích thước chi tiết
            return units switch
            {
                DrawingUnits.Inches => 0.02, // ~0.5mm
                DrawingUnits.Feet => 0.0016,
                DrawingUnits.Meters => 0.0005,
                DrawingUnits.Centimeters => 0.05,
                _ => 0.5 // Millimeters
            };
        }
    }
}
