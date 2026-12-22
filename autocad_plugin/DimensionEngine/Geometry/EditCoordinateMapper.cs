using System;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using AIDWGEditor.DimensionEngine.Editor;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    /// <summary>Toạ độ trong lệnh sửa tính trên hình gốc; lệnh trước đã dời hình thì phải quy đổi sang vị trí hiện tại.</summary>
    public static class EditCoordinateMapper
    {
        public static bool TryGetLinearFeet(Dimension? dim, out Point3d a, out Point3d b)
        {
            a = b = Point3d.Origin;
            if (dim is RotatedDimension r) { a = r.XLine1Point; b = r.XLine2Point; return true; }
            if (dim is AlignedDimension al) { a = al.XLine1Point; b = al.XLine2Point; return true; }
            return false;
        }

        /// <summary>Quy đổi AnchorPoint và MovingSideLimitAxis từ hình gốc sang vị trí hiện tại của hai chân kích thước
        /// (trong khoảng đo: theo tỉ lệ; ngoài khoảng đo: giữ khoảng cách tới chân gần nhất).</summary>
        public static void RemapEditCoordinates(UniversalDimensionEdit edit, Point3d a0, Point3d b0, Point3d a1, Point3d b1)
        {
            if (a0.DistanceTo(a1) <= 0.01 && b0.DistanceTo(b1) <= 0.01) return;
            double Map(double v, double o1, double o2, double n1, double n2)
            {
                if (o1 > o2) { (o1, o2) = (o2, o1); (n1, n2) = (n2, n1); }
                if (v <= o1 || o2 - o1 <= 1e-6) return n1 + (v - o1);
                if (v >= o2) return n2 + (v - o2);
                return n1 + (v - o1) / (o2 - o1) * (n2 - n1);
            }
            if (edit.AnchorPoint != null && edit.AnchorPoint.Length >= 2)
            {
                edit.AnchorPoint[0] = Map(edit.AnchorPoint[0], a0.X, b0.X, a1.X, b1.X);
                edit.AnchorPoint[1] = Map(edit.AnchorPoint[1], a0.Y, b0.Y, a1.Y, b1.Y);
            }
            if (edit.MovingSideLimitAxis.HasValue)
            {
                bool alongX = Math.Abs(b0.X - a0.X) >= Math.Abs(b0.Y - a0.Y);
                edit.MovingSideLimitAxis = alongX
                    ? Map(edit.MovingSideLimitAxis.Value, a0.X, b0.X, a1.X, b1.X)
                    : Map(edit.MovingSideLimitAxis.Value, a0.Y, b0.Y, a1.Y, b1.Y);
            }
        }
    }
}
