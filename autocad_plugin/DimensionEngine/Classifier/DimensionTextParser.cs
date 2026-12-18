using System;
using System.Globalization;
using System.Text.RegularExpressions;

namespace AIDWGEditor.DimensionEngine.Classifier
{
    public enum TextOverrideKind
    {
        AutoText,
        FormattedOverride,
        FixedOverride
    }

    public class ParsedDimensionText
    {
        public TextOverrideKind Kind { get; set; }
        public string RawText { get; set; } = string.Empty;
        public string Prefix { get; set; } = string.Empty;
        public string Suffix { get; set; } = string.Empty;
        public string Tolerance { get; set; } = string.Empty;
        public double? FixedNumber { get; set; }
        public int DecimalPlaces { get; set; } = 0;
        public bool PreservesAutoMeasurement => Kind != TextOverrideKind.FixedOverride;
    }

    /// <summary>
    /// Phân tích cú pháp nội dung text của Dimension theo chuẩn kỹ thuật AutoCAD / ISO.
    /// Khắc phục lỗi làm tròn cứng F1 làm mất độ chính xác ban đầu của bản vẽ.
    /// </summary>
    public static class DimensionTextParser
    {
        public static ParsedDimensionText Parse(string rawText)
        {
            var res = new ParsedDimensionText
            {
                RawText = rawText ?? string.Empty
            };

            string trimmed = res.RawText.Trim();

            if (string.IsNullOrEmpty(trimmed) || trimmed == "<>")
            {
                res.Kind = TextOverrideKind.AutoText;
                return res;
            }

            if (trimmed.Contains("<>"))
            {
                res.Kind = TextOverrideKind.FormattedOverride;
                int idx = trimmed.IndexOf("<>", StringComparison.Ordinal);
                res.Prefix = trimmed.Substring(0, idx);
                res.Suffix = trimmed.Substring(idx + 2);

                var tolMatch = Regex.Match(res.Suffix, @"[±\+\-]\s*[\d\.]+");
                if (tolMatch.Success)
                {
                    res.Tolerance = tolMatch.Value;
                }

                return res;
            }

            res.Kind = TextOverrideKind.FixedOverride;

            var numMatch = Regex.Match(trimmed, @"^[\d]+(?:[\.,][\d]+)?$");
            if (numMatch.Success)
            {
                string norm = numMatch.Value.Replace(',', '.');
                if (double.TryParse(norm, NumberStyles.Float, CultureInfo.InvariantCulture, out double val))
                {
                    res.FixedNumber = val;
                    int dotIdx = norm.IndexOf('.');
                    res.DecimalPlaces = dotIdx >= 0 ? (norm.Length - dotIdx - 1) : 0;
                }
            }

            return res;
        }

        public static string FormatUpdatedText(ParsedDimensionText parsed, double newMeasurement, bool preserveFixed = false)
        {
            switch (parsed.Kind)
            {
                case TextOverrideKind.AutoText:
                    return "";

                case TextOverrideKind.FormattedOverride:
                    return parsed.RawText;

                case TextOverrideKind.FixedOverride:
                    if (preserveFixed && parsed.FixedNumber.HasValue)
                    {
                        // Bảo toàn số chữ số thập phân gốc thay vì ép cứng F1
                        if (parsed.DecimalPlaces == 0)
                        {
                            return $"{Math.Round(newMeasurement):F0}";
                        }
                        string format = "F" + Math.Min(parsed.DecimalPlaces, 4);
                        return newMeasurement.ToString(format, CultureInfo.InvariantCulture);
                    }
                    return parsed.RawText;

                default:
                    return parsed.RawText;
            }
        }
    }
}
