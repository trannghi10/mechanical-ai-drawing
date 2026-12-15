using System;
using ODA.Drawings.TD_DbCoreIntegrated;

namespace AIDWGEditor.DimensionEngine
{
    /// <summary>
    /// Bộ cập nhật Dimension trực tiếp trong ODA Drawings SDK.
    /// Đảm bảo tính toán lại block hiển thị (recomputeDimBlock) sau khi cập nhật điểm đo và thuộc tính.
    /// </summary>
    public static class OdaDimensionUpdater
    {
        /// <summary>
        /// Cập nhật nội dung text hiển thị của Dimension và làm mới block hiển thị.
        /// </summary>
        public static void UpdateText(OdDbDimension dimension, string newText)
        {
            if (dimension == null) throw new ArgumentNullException(nameof(dimension));

            dimension.upgradeOpen();
            dimension.setDimensionText(newText ?? string.Empty);
            dimension.recomputeDimBlock(true);
        }

        /// <summary>
        /// Xóa Text Override để Dimension tự động tính giá trị đo theo khoảng cách thực tế giữa các điểm đo.
        /// LƯU Ý: KHÔNG ĐƯỢC GỌI HÀNG LOẠT nếu Dimension có dung sai (±), tiền tố (%%C), hậu tố hoặc ghi chú kỹ thuật.
        /// </summary>
        public static void RestoreAutomaticText(OdDbDimension dimension)
        {
            if (dimension == null) throw new ArgumentNullException(nameof(dimension));

            dimension.upgradeOpen();
            dimension.setDimensionText("");
            dimension.recomputeDimBlock(true);
        }

        /// <summary>
        /// Yêu cầu ODA tái tạo lại Block hiển thị của Dimension từ các điểm đo hiện hữu.
        /// </summary>
        public static void Rebuild(OdDbDimension dimension)
        {
            if (dimension == null) throw new ArgumentNullException(nameof(dimension));

            dimension.upgradeOpen();
            dimension.recomputeDimBlock(true);
        }

        /// <summary>
        /// Cập nhật điểm đo cho Kích thước ngang/đứng (OdDbRotatedDimension).
        /// </summary>
        public static void UpdateRotatedDimension(
            OdDbRotatedDimension dim,
            OdGePoint3d p1,
            OdGePoint3d p2,
            OdGePoint3d? dimLinePoint = null,
            OdGePoint3d? textPosition = null,
            string? textOverride = null)
        {
            if (dim == null) throw new ArgumentNullException(nameof(dim));

            dim.upgradeOpen();
            dim.setXLine1Point(p1);
            dim.setXLine2Point(p2);

            if (dimLinePoint.HasValue)
            {
                dim.setDimLinePoint(dimLinePoint.Value);
            }

            if (textPosition.HasValue)
            {
                dim.setTextPosition(textPosition.Value);
            }

            if (textOverride != null)
            {
                dim.setDimensionText(textOverride);
            }

            dim.recomputeDimBlock(true);
        }

        /// <summary>
        /// Cập nhật điểm đo cho Kích thước thẳng nghiêng / dây cung (OdDbAlignedDimension).
        /// </summary>
        public static void UpdateAlignedDimension(
            OdDbAlignedDimension dim,
            OdGePoint3d p1,
            OdGePoint3d p2,
            OdGePoint3d? dimLinePoint = null,
            OdGePoint3d? textPosition = null,
            string? textOverride = null)
        {
            if (dim == null) throw new ArgumentNullException(nameof(dim));

            dim.upgradeOpen();
            dim.setXLine1Point(p1);
            dim.setXLine2Point(p2);

            if (dimLinePoint.HasValue)
            {
                dim.setDimLinePoint(dimLinePoint.Value);
            }

            if (textPosition.HasValue)
            {
                dim.setTextPosition(textPosition.Value);
            }

            if (textOverride != null)
            {
                dim.setDimensionText(textOverride);
            }

            dim.recomputeDimBlock(true);
        }

        /// <summary>
        /// Cập nhật điểm đo cho Kích thước bán kính (OdDbRadialDimension).
        /// </summary>
        public static void UpdateRadialDimension(
            OdDbRadialDimension dim,
            OdGePoint3d center,
            OdGePoint3d chordPoint,
            OdGePoint3d? textPosition = null,
            string? textOverride = null)
        {
            if (dim == null) throw new ArgumentNullException(nameof(dim));

            dim.upgradeOpen();
            dim.setCenter(center);
            dim.setChordPoint(chordPoint);

            if (textPosition.HasValue)
            {
                dim.setTextPosition(textPosition.Value);
            }

            if (textOverride != null)
            {
                dim.setDimensionText(textOverride);
            }

            dim.recomputeDimBlock(true);
        }

        /// <summary>
        /// Cập nhật điểm đo cho Kích thước đường kính (OdDbDiametricDimension).
        /// </summary>
        public static void UpdateDiametricDimension(
            OdDbDiametricDimension dim,
            OdGePoint3d chordPoint,
            OdGePoint3d farChordPoint,
            OdGePoint3d? textPosition = null,
            string? textOverride = null)
        {
            if (dim == null) throw new ArgumentNullException(nameof(dim));

            dim.upgradeOpen();
            dim.setChordPoint(chordPoint);
            dim.setFarChordPoint(farChordPoint);

            if (textPosition.HasValue)
            {
                dim.setTextPosition(textPosition.Value);
            }

            if (textOverride != null)
            {
                dim.setDimensionText(textOverride);
            }

            dim.recomputeDimBlock(true);
        }

        /// <summary>
        /// Cập nhật điểm đo cho Kích thước chiều dài cung tròn (OdDbArcDimension).
        /// </summary>
        public static void UpdateArcDimension(
            OdDbArcDimension dim,
            OdGePoint3d p1,
            OdGePoint3d p2,
            OdGePoint3d center,
            OdGePoint3d arcPoint,
            OdGePoint3d? textPosition = null,
            string? textOverride = null)
        {
            if (dim == null) throw new ArgumentNullException(nameof(dim));

            dim.upgradeOpen();
            dim.setXLine1Point(p1);
            dim.setXLine2Point(p2);
            dim.setCenterPoint(center);
            dim.setArcPoint(arcPoint);

            if (textPosition.HasValue)
            {
                dim.setTextPosition(textPosition.Value);
            }

            if (textOverride != null)
            {
                dim.setDimensionText(textOverride);
            }

            dim.recomputeDimBlock(true);
        }

        /// <summary>
        /// Cập nhật kích thước dây cung vành tròn (OdDbAlignedDimension trên vòng chia PCD).
        /// Tự động căn chỉnh điểm đo vào tâm lỗ và dời đường kích thước ra ngoài vành với khoảng cách an toàn.
        /// </summary>
        public static void UpdateCurvedChordDimension(
            OdDbAlignedDimension dim,
            OdGePoint3d holeCenter1,
            OdGePoint3d holeCenter2,
            OdGePoint3d viewCenter,
            double safeOffsetDistance,
            string? textOverride = null)
        {
            if (dim == null) throw new ArgumentNullException(nameof(dim));

            dim.upgradeOpen();
            dim.setXLine1Point(holeCenter1);
            dim.setXLine2Point(holeCenter2);

            double vx = holeCenter2.x - holeCenter1.x;
            double vy = holeCenter2.y - holeCenter1.y;
            double len = Math.Sqrt(vx * vx + vy * vy);
            if (len > 0.001)
            {
                double ux = vx / len;
                double uy = vy / len;
                double midX = (holeCenter1.x + holeCenter2.x) / 2.0;
                double midY = (holeCenter1.y + holeCenter2.y) / 2.0;

                double wx = midX - viewCenter.x;
                double wy = midY - viewCenter.y;

                double nx = -uy;
                double ny = ux;
                if (wx * nx + wy * ny < 0)
                {
                    nx = -nx;
                    ny = -ny;
                }

                var dimLinePt = new OdGePoint3d(holeCenter2.x + safeOffsetDistance * nx, holeCenter2.y + safeOffsetDistance * ny, 0.0);
                var textPt = new OdGePoint3d(midX + (safeOffsetDistance + 12.0) * nx, midY + (safeOffsetDistance + 12.0) * ny, 0.0);

                dim.setDimLinePoint(dimLinePt);
                dim.setTextPosition(textPt);
            }

            if (textOverride != null)
            {
                dim.setDimensionText(textOverride);
            }

            dim.recomputeDimBlock(true);
        }
    }
}
