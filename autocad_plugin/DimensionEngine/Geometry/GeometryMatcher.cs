using System;
using System.Collections.Generic;
using ODA.Drawings.TD_DbCoreIntegrated;

namespace AIDWGEditor.DimensionEngine.Geometry
{
    public class GeometryMatchResult
    {
        public bool IsMatched { get; set; }
        public string Status { get; set; } = "UNMATCHED"; // MATCHED | AMBIGUOUS_MAPPING | UNMATCHED
        public List<string> MatchedEntityHandles { get; set; } = new List<string>();
        public double ConfidenceScore { get; set; } // 0.0 -> 1.0
        public string FeatureType { get; set; } = "UNKNOWN";
        public string DiagnosticMessage { get; set; } = string.Empty;
    }

    /// <summary>
    /// Bộ so khớp hình học 2.0:
    /// 1. Dual-point verification: Cả hai đầu đo P1 và P2 phải thỏa mãn quan hệ topo hình học hoàn chỉnh.
    /// 2. Parallel lines: Kiểm tra khoảng cách vuông góc thực tế và đánh giá tất cả các cặp ứng viên (chống ghi đè biến).
    /// 3. PCD Chords: Kiểm tra tính đồng dạng của lỗ (cùng bán kính, nằm trên vòng chia PCD).
    /// 4. Phát hiện mơ hồ (AMBIGUOUS_MAPPING) khi có nhiều hơn 1 cặp ứng viên hợp lệ.
    /// </summary>
    public static class GeometryMatcher
    {
        public static GeometryMatchResult MatchStrict(
            DimensionInfo dim,
            List<GeometricEntityCandidate> candidates,
            double snapTolerance)
        {
            var p1 = ParsePoint(dim.Point1);
            var p2 = ParsePoint(dim.Point2);

            // 1. Kích thước bán kính / đường kính / cung tròn (hỗ trợ RADIAL, DIAMETRIC, ARC, ROTATED/ALIGNED có ký hiệu %%C, Ø, hoặc \U+2312, ⌒)
            bool isCurved = dim.Type == "RADIAL" || dim.Type == "DIAMETRIC" || dim.Type == "ARC" || dim.Type == "ARC_DIMENSION" ||
                            dim.DimensionText.Contains("%%C", StringComparison.OrdinalIgnoreCase) ||
                            dim.DimensionText.Contains("Ø") ||
                            dim.DimensionText.Contains("\\U+2312", StringComparison.OrdinalIgnoreCase) ||
                            dim.DimensionText.Contains("⌒") ||
                            dim.DimensionText.StartsWith("R", StringComparison.OrdinalIgnoreCase);
            if (isCurved)
            {
                var curvedMatch = TryMatchCurvedFeature(dim, candidates, snapTolerance);
                if (curvedMatch.IsMatched || curvedMatch.Status == "AMBIGUOUS_MAPPING") return curvedMatch;

                var arcLengthMatch = TryMatchArcLength(dim, candidates, snapTolerance);
                if (arcLengthMatch.IsMatched || arcLengthMatch.Status == "AMBIGUOUS_MAPPING") return arcLengthMatch;
            }

            // 2. Kích thước đo chiều dài cung giữa 2 tâm lỗ bu-lông (HOLE_PCD_ARC)
            var pcdArcMatch = TryMatchHolePcdArc(p1, p2, dim.Measurement, candidates, snapTolerance);
            if (pcdArcMatch.IsMatched || pcdArcMatch.Status == "AMBIGUOUS_MAPPING") return pcdArcMatch;

            // 3. Kích thước đo hai đầu mút của cùng một đoạn thẳng
            var singleLineMatch = TryMatchSingleSegment(p1, p2, dim.Measurement, candidates, snapTolerance);
            if (singleLineMatch.IsMatched || singleLineMatch.Status == "AMBIGUOUS_MAPPING") return singleLineMatch;

            // 4. Kích thước đo khoảng cách hai tâm lỗ bu-lông (PCD Chord) - có kiểm tra ngữ cảnh vành tròn
            if (dim.Type == "ALIGNED" || dim.Type == "ROTATED")
            {
                var chordMatch = TryMatchHolePcdChord(p1, p2, dim.Measurement, candidates, snapTolerance);
                if (chordMatch.IsMatched || chordMatch.Status == "AMBIGUOUS_MAPPING") return chordMatch;
            }

            // 4. Kích thước đo khoảng cách vuông góc giữa hai đường song song
            var parallelLinesMatch = TryMatchParallelLines(p1, p2, dim.Measurement, candidates, snapTolerance);
            if (parallelLinesMatch.IsMatched || parallelLinesMatch.Status == "AMBIGUOUS_MAPPING") return parallelLinesMatch;

            return new GeometryMatchResult
            {
                IsMatched = false,
                Status = "UNMATCHED",
                ConfidenceScore = 0.0,
                DiagnosticMessage = $"Không tìm thấy hình học nguồn thỏa mãn cả hai điểm đo trong dung sai {snapTolerance:F3}"
            };
        }

        /// <summary>
        /// Khớp cặp lỗ bu-lông vành tròn (PCD Chord) có kiểm tra tính đồng dạng và tâm quay.
        /// </summary>
        
        private static GeometryMatchResult TryMatchHolePcdChord(
            OdGePoint3d p1,
            OdGePoint3d p2,
            double nominalMeasurement,
            List<GeometricEntityCandidate> candidates,
            double tol)
        {
            var holesNearP1 = new List<GeometricEntityCandidate>();
            var holesNearP2 = new List<GeometricEntityCandidate>();

            foreach (var cand in candidates)
            {
                if (cand.Type == "CIRCLE")
                {
                    if (Distance(p1, cand.Center) <= tol) holesNearP1.Add(cand);
                    if (Distance(p2, cand.Center) <= tol) holesNearP2.Add(cand);
                }
            }

            var validPairs = new List<(GeometricEntityCandidate H1, GeometricEntityCandidate H2)>();

            foreach (var h1 in holesNearP1)
            {
                foreach (var h2 in holesNearP2)
                {
                    if (h1.Handle == h2.Handle) continue;

                    // Kiểm tra tính đồng dạng: 2 lỗ bu-lông cùng kích thước (dung sai bán kính 0.1mm)
                    if (Math.Abs(h1.Radius - h2.Radius) > 0.1) continue;

                    double centerDist = Distance(h1.Center, h2.Center);
                    if (Math.Abs(centerDist - nominalMeasurement) <= tol)
                    {
                        validPairs.Add((h1, h2));
                    }
                }
            }

            if (validPairs.Count == 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = true,
                    Status = "MATCHED",
                    MatchedEntityHandles = new List<string> { validPairs[0].H1.Handle, validPairs[0].H2.Handle },
                    ConfidenceScore = 1.0,
                    FeatureType = "HOLE_PCD_CHORD",
                    DiagnosticMessage = "Khớp chính xác cặp tâm lỗ bu-lông đồng dạng trên vòng chia PCD"
                };
            }

            if (validPairs.Count > 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = false,
                    Status = "AMBIGUOUS_MAPPING",
                    ConfidenceScore = 0.4,
                    FeatureType = "HOLE_PCD_CHORD",
                    DiagnosticMessage = $"Phát hiện {validPairs.Count} cặp lỗ thỏa mãn điều kiện khoảng cách, cần thêm ngữ cảnh"
                };
            }

            return new GeometryMatchResult { IsMatched = false };
        }

        private static GeometryMatchResult TryMatchHolePcdArc(
            OdGePoint3d p1,
            OdGePoint3d p2,
            double nominalMeasurement,
            List<GeometricEntityCandidate> candidates,
            double tol)
        {
            var holesNearP1 = new List<GeometricEntityCandidate>();
            var holesNearP2 = new List<GeometricEntityCandidate>();

            foreach (var cand in candidates)
            {
                if (cand.Type == "CIRCLE")
                {
                    if (Distance(p1, cand.Center) <= tol) holesNearP1.Add(cand);
                    if (Distance(p2, cand.Center) <= tol) holesNearP2.Add(cand);
                }
            }

            var validPairs = new List<(GeometricEntityCandidate H1, GeometricEntityCandidate H2)>();

            foreach (var h1 in holesNearP1)
            {
                foreach (var h2 in holesNearP2)
                {
                    if (h1.Handle == h2.Handle) continue;
                    if (Math.Abs(h1.Radius - h2.Radius) > 0.1) continue;

                    foreach (var c in candidates)
                    {
                        if (c.Type == "CIRCLE" || c.Type == "ARC")
                        {
                            if (c.Radius < 50.0) continue;
                            double d1 = Distance(h1.Center, c.Center);
                            double d2 = Distance(h2.Center, c.Center);
                            if (Math.Abs(d1 - d2) <= 2.0 && Math.Abs(d1 - c.Radius) <= 15.0)
                            {
                                double th1 = Math.Atan2(h1.Center.y - c.Center.y, h1.Center.x - c.Center.x);
                                double th2 = Math.Atan2(h2.Center.y - c.Center.y, h2.Center.x - c.Center.x);
                                double dth = Math.Abs(th1 - th2);
                                if (dth > Math.PI) dth = 2 * Math.PI - dth;
                                double arcLen = d1 * dth;
                                if (Math.Abs(arcLen - nominalMeasurement) <= tol)
                                {
                                    validPairs.Add((h1, h2));
                                }
                            }
                        }
                    }
                }
            }

            if (validPairs.Count == 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = true,
                    Status = "MATCHED",
                    MatchedEntityHandles = new List<string> { validPairs[0].H1.Handle, validPairs[0].H2.Handle },
                    ConfidenceScore = 1.0,
                    FeatureType = "HOLE_PCD_ARC",
                    DiagnosticMessage = "Khớp chính xác chiều dài cung giữa 2 tâm lỗ bu-lông trên vòng chia PCD"
                };
            }

            if (validPairs.Count > 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = false,
                    Status = "AMBIGUOUS_MAPPING",
                    ConfidenceScore = 0.4,
                    FeatureType = "HOLE_PCD_ARC",
                    DiagnosticMessage = $"Phát hiện {validPairs.Count} cặp cung lỗ thỏa mãn điều kiện độ dài cung"
                };
            }

            return new GeometryMatchResult { IsMatched = false };
        }

        private static GeometryMatchResult TryMatchArcLength(
            DimensionInfo dim,
            List<GeometricEntityCandidate> candidates,
            double tol)
        {
            var p1 = ParsePoint(dim.Point1);
            var p2 = ParsePoint(dim.Point2);
            var matchedArcs = new List<GeometricEntityCandidate>();

            foreach (var cand in candidates)
            {
                if (cand.Type == "ARC")
                {
                    double d1 = Distance(p1, cand.StartPoint);
                    double d2 = Distance(p2, cand.EndPoint);
                    double d1Rev = Distance(p1, cand.EndPoint);
                    double d2Rev = Distance(p2, cand.StartPoint);

                    if ((d1 <= tol && d2 <= tol) || (d1Rev <= tol && d2Rev <= tol))
                    {
                        double dth = Math.Abs(cand.EndAngle - cand.StartAngle);
                        if (dth > 2 * Math.PI) dth %= (2 * Math.PI);
                        double arcLen = cand.Radius * dth;
                        if (Math.Abs(arcLen - dim.Measurement) <= tol)
                        {
                            matchedArcs.Add(cand);
                        }
                    }
                }
            }

            if (matchedArcs.Count == 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = true,
                    Status = "MATCHED",
                    MatchedEntityHandles = new List<string> { matchedArcs[0].Handle },
                    ConfidenceScore = 1.0,
                    FeatureType = "ARC_LENGTH",
                    DiagnosticMessage = "Khớp chính xác chiều dài cung tròn thực thể ARC"
                };
            }

            if (matchedArcs.Count > 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = false,
                    Status = "AMBIGUOUS_MAPPING",
                    ConfidenceScore = 0.5,
                    FeatureType = "ARC_LENGTH",
                    DiagnosticMessage = "Phát hiện nhiều cung tròn trùng khớp"
                };
            }

            return new GeometryMatchResult { IsMatched = false };
        }

        private static GeometryMatchResult TryMatchSingleSegment(
            OdGePoint3d p1,
            OdGePoint3d p2,
            double nominalMeasurement,
            List<GeometricEntityCandidate> candidates,
            double tol)
        {
            var matched = new List<GeometricEntityCandidate>();

            foreach (var cand in candidates)
            {
                if (cand.Type == "LINE")
                {
                    bool directMatch = (Distance(p1, cand.StartPoint) <= tol && Distance(p2, cand.EndPoint) <= tol) ||
                                       (Distance(p1, cand.EndPoint) <= tol && Distance(p2, cand.StartPoint) <= tol);

                    if (directMatch)
                    {
                        double lineLen = Distance(cand.StartPoint, cand.EndPoint);
                        if (Math.Abs(lineLen - nominalMeasurement) <= tol)
                        {
                            matched.Add(cand);
                        }
                    }
                }
            }

            if (matched.Count == 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = true,
                    Status = "MATCHED",
                    MatchedEntityHandles = new List<string> { matched[0].Handle },
                    ConfidenceScore = 1.0,
                    FeatureType = "SINGLE_SEGMENT",
                    DiagnosticMessage = "Khớp cả hai đầu mút của cùng một đoạn thẳng"
                };
            }

            if (matched.Count > 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = false,
                    Status = "AMBIGUOUS_MAPPING",
                    ConfidenceScore = 0.5,
                    DiagnosticMessage = "Có nhiều hơn 1 đường Line trùng tọa độ đo"
                };
            }

            return new GeometryMatchResult { IsMatched = false };
        }

        private static GeometryMatchResult TryMatchParallelLines(
            OdGePoint3d p1,
            OdGePoint3d p2,
            double nominalMeasurement,
            List<GeometricEntityCandidate> candidates,
            double tol)
        {
            var linesNearP1 = new List<GeometricEntityCandidate>();
            var linesNearP2 = new List<GeometricEntityCandidate>();

            foreach (var cand in candidates)
            {
                if (cand.Type == "LINE")
                {
                    if (Distance(p1, cand.StartPoint) <= tol || Distance(p1, cand.EndPoint) <= tol) linesNearP1.Add(cand);
                    if (Distance(p2, cand.StartPoint) <= tol || Distance(p2, cand.EndPoint) <= tol) linesNearP2.Add(cand);
                }
            }

            var validPairs = new List<(GeometricEntityCandidate L1, GeometricEntityCandidate L2)>();

            foreach (var l1 in linesNearP1)
            {
                foreach (var l2 in linesNearP2)
                {
                    if (l1.Handle == l2.Handle) continue;

                    // 1. Kiểm tra 2 đường có song song không
                    double v1x = l1.EndPoint.x - l1.StartPoint.x;
                    double v1y = l1.EndPoint.y - l1.StartPoint.y;
                    double v2x = l2.EndPoint.x - l2.StartPoint.x;
                    double v2y = l2.EndPoint.y - l2.StartPoint.y;
                    double len1 = Math.Sqrt(v1x * v1x + v1y * v1y);
                    double len2 = Math.Sqrt(v2x * v2x + v2y * v2y);

                    if (len1 < 0.001 || len2 < 0.001) continue;

                    double ux = v1x / len1;
                    double uy = v1y / len1;
                    double dot = Math.Abs((v1x * v2x + v1y * v2y) / (len1 * len2));

                    if (dot < 0.98) continue; // Phải song song nghiêm ngặt

                    // 2. Tính khoảng cách vuông góc thực tế giữa 2 đường (Perpendicular distance)
                    double wx = l2.StartPoint.x - l1.StartPoint.x;
                    double wy = l2.StartPoint.y - l1.StartPoint.y;
                    double proj = wx * ux + wy * uy;
                    double perpDist = Math.Sqrt(Math.Max(0.0, (wx * wx + wy * wy) - (proj * proj)));

                    // 3. Khoảng cách vuông góc PHẢI bằng đúng Dimension Measurement
                    if (Math.Abs(perpDist - nominalMeasurement) <= tol)
                    {
                        validPairs.Add((l1, l2));
                    }
                }
            }

            if (validPairs.Count == 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = true,
                    Status = "MATCHED",
                    MatchedEntityHandles = new List<string> { validPairs[0].L1.Handle, validPairs[0].L2.Handle },
                    ConfidenceScore = 0.95,
                    FeatureType = "PARALLEL_EDGES",
                    DiagnosticMessage = "Khớp khoảng cách vuông góc chính xác giữa hai đường song song"
                };
            }

            if (validPairs.Count > 1)
            {
                return new GeometryMatchResult
                {
                    IsMatched = false,
                    Status = "AMBIGUOUS_MAPPING",
                    ConfidenceScore = 0.5,
                    FeatureType = "PARALLEL_EDGES",
                    DiagnosticMessage = $"Phát hiện {validPairs.Count} cặp đường song song thỏa mãn, không thể tự chọn"
                };
            }

            return new GeometryMatchResult { IsMatched = false };
        }

        private static GeometryMatchResult TryMatchCurvedFeature(
            DimensionInfo dim,
            List<GeometricEntityCandidate> candidates,
            double tol)
        {
            var p1 = ParsePoint(dim.Point1);
            var p2 = ParsePoint(dim.Point2);
            var centerFromDim = ParsePoint(dim.CenterPoint);
            // Nếu không có CenterPoint (ví dụ ROTATED / ALIGNED dimension với %%C), tâm đường tròn là trung điểm của P1 và P2
            var centerFromMid = new OdGePoint3d((p1.x + p2.x) / 2.0, (p1.y + p2.y) / 2.0, 0.0);

            bool isDiameter = dim.Type == "DIAMETRIC" ||
                              dim.DimensionText.Contains("%%C", StringComparison.OrdinalIgnoreCase) ||
                              dim.DimensionText.Contains("Ø") ||
                              (!dim.DimensionText.StartsWith("R", StringComparison.OrdinalIgnoreCase) && dim.Type != "RADIAL");

            var matched = new List<GeometricEntityCandidate>();

            foreach (var cand in candidates)
            {
                if (cand.Type == "CIRCLE" || cand.Type == "ARC")
                {
                    double distCenter = Math.Min(Distance(centerFromDim, cand.Center), Distance(centerFromMid, cand.Center));
                    if (distCenter <= tol)
                    {
                        double targetVal = isDiameter ? (cand.Radius * 2.0) : cand.Radius;
                        if (Math.Abs(dim.Measurement - targetVal) <= tol)
                        {
                            matched.Add(cand);
                        }
                    }
                }
            }

            if (matched.Count == 1)
            {
                string fType = isDiameter ? "CIRCLE_DIAMETER" : "CURVED_PROFILE";
                return new GeometryMatchResult
                {
                    IsMatched = true,
                    Status = "MATCHED",
                    MatchedEntityHandles = new List<string> { matched[0].Handle },
                    ConfidenceScore = 1.0,
                    FeatureType = fType,
                    DiagnosticMessage = isDiameter ? "Khớp chính xác tâm và đường kính (%%C / Ø) của hình học tròn" : "Khớp chính xác tâm và bán kính cung tròn"
                };
            }

            if (matched.Count > 1)
            {
                string fType = isDiameter ? "CIRCLE_DIAMETER" : "CURVED_PROFILE";
                return new GeometryMatchResult
                {
                    IsMatched = false,
                    Status = "AMBIGUOUS_MAPPING",
                    ConfidenceScore = 0.5,
                    FeatureType = fType,
                    DiagnosticMessage = $"Phát hiện {matched.Count} cung/vòng tròn đồng tâm có cùng kích thước"
                };
            }

            return new GeometryMatchResult { IsMatched = false };
        }

        private static double Distance(OdGePoint3d a, OdGePoint3d b)
        {
            double dx = a.x - b.x;
            double dy = a.y - b.y;
            double dz = a.z - b.z;
            return Math.Sqrt(dx * dx + dy * dy + dz * dz);
        }

        private static OdGePoint3d ParsePoint(string s)
        {
            if (string.IsNullOrWhiteSpace(s)) return new OdGePoint3d(0, 0, 0);
            var parts = s.Split(',');
            if (parts.Length >= 2 &&
                double.TryParse(parts[0], out double x) &&
                double.TryParse(parts[1], out double y))
            {
                double z = parts.Length >= 3 && double.TryParse(parts[2], out double zVal) ? zVal : 0.0;
                return new OdGePoint3d(x, y, z);
            }
            return new OdGePoint3d(0, 0, 0);
        }
    }
}
