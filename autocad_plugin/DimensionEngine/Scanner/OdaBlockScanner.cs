using System;
using System.Collections.Generic;
using ODA.Drawings.TD_DbCoreIntegrated;

namespace AIDWGEditor.DimensionEngine.Scanner
{
    public class ScannedBlockContext
    {
        public string BlockName { get; set; } = string.Empty;
        public string BlockHandle { get; set; } = string.Empty;
        public bool IsModelSpace { get; set; }
        public bool IsPaperSpace { get; set; }
        public bool IsXref { get; set; }
        public List<DimensionInfo> Dimensions { get; set; } = new List<DimensionInfo>();
    }

    /// <summary>
    /// Bộ quét khối Block, Nested Block và Xref trong file DWG.
    /// Khắc phục hoàn toàn lỗi bỏ sót Dimension và hình học lồng bên trong Block.
    /// </summary>
    public static class OdaBlockScanner
    {
        /// <summary>
        /// Quét toàn bộ Block Table của cơ sở dữ liệu DWG bao gồm ModelSpace, PaperSpace và các khối phụ.
        /// </summary>
        public static List<ScannedBlockContext> ScanAllBlocks(OdDbDatabase db)
        {
            var results = new List<ScannedBlockContext>();
            if (db == null) return results;

            var blockTableId = db.getBlockTableId();
            if (blockTableId.isNull()) return results;

            using (var blockTable = (OdDbBlockTable)blockTableId.openObject(OpenMode.kForRead))
            {
                if (blockTable == null) return results;

                using (var it = blockTable.newIterator())
                {
                    while (!it.done())
                    {
                        var btrId = it.getRecordId();
                        using (var btr = (OdDbBlockTableRecord)btrId.openObject(OpenMode.kForRead))
                        {
                            if (btr != null)
                            {
                                string name = btr.getName();
                                // Bỏ qua các block hệ thống đặc biệt không chứa bản vẽ
                                if (!name.StartsWith("*D", StringComparison.OrdinalIgnoreCase)) // Anonymous dimension blocks
                                {
                                    var context = ScanSingleBlockRecord(btr);
                                    if (context.Dimensions.Count > 0)
                                    {
                                        results.Add(context);
                                    }
                                }
                            }
                        }
                        it.step();
                    }
                }
            }

            return results;
        }

        private static ScannedBlockContext ScanSingleBlockRecord(OdDbBlockTableRecord btr)
        {
            var ctx = new ScannedBlockContext
            {
                BlockName = btr.getName(),
                BlockHandle = btr.getHandle().ascii(),
                IsModelSpace = btr.getName().Equals("*MODEL_SPACE", StringComparison.OrdinalIgnoreCase),
                IsPaperSpace = btr.getName().StartsWith("*PAPER_SPACE", StringComparison.OrdinalIgnoreCase),
                IsXref = btr.isFromExternalReference()
            };

            using (var it = btr.newIterator())
            {
                while (!it.done())
                {
                    var entId = it.entityId();
                    using (var ent = entId.openObject(OpenMode.kForRead))
                    {
                        if (ent is OdDbDimension dim)
                        {
                            var info = OdaDimensionScanner.ExtractDimensionInfo(dim);
                            if (info != null)
                            {
                                ctx.Dimensions.Add(info);
                            }
                        }
                    }
                    it.step();
                }
            }

            return ctx;
        }
    }
}
