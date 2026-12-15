using System.Collections.Generic;
using System.Text.Json.Serialization;
using AIDWGEditor.DimensionEngine.Extractor;

namespace AIDWGEditor.DimensionEngine.Models
{
    public class DrawingMapDocument
    {
        [JsonPropertyName("drawing_name")]
        public string DrawingName { get; set; } = string.Empty;

        [JsonPropertyName("units")]
        public string Units { get; set; } = "mm";

        [JsonPropertyName("sheets")]
        public List<SheetInfoNode> Sheets { get; set; } = new();

        [JsonPropertyName("bom_items")]
        public List<BomItemNode> BomItems { get; set; } = new();

        [JsonPropertyName("views")]
        public List<ViewClusterNode> Views { get; set; } = new();

        [JsonPropertyName("unlinked_balloons")]
        public List<BalloonNode> UnlinkedBalloons { get; set; } = new();

        [JsonPropertyName("assembly_relations")]
        public List<AssemblyRelationNode> AssemblyRelations { get; set; } = new();

        [JsonPropertyName("auto_regions")]
        public List<AutoRegionNode> AutoRegions { get; set; } = new();
    }

    public class SheetInfoNode
    {
        [JsonPropertyName("sheet_id")]
        public string SheetId { get; set; } = string.Empty;

        [JsonPropertyName("sheet_name")]
        public string SheetName { get; set; } = string.Empty;

        [JsonPropertyName("sheet_no")]
        public string SheetNo { get; set; } = string.Empty;

        [JsonPropertyName("part_name")]
        public string PartName { get; set; } = string.Empty;

        [JsonPropertyName("part_code")]
        public string PartCode { get; set; } = string.Empty;

        [JsonPropertyName("material")]
        public string Material { get; set; } = string.Empty;

        [JsonPropertyName("quantity")]
        public string Quantity { get; set; } = string.Empty;

        [JsonPropertyName("bounding_box")]
        public BoundingBox2D BoundingBox { get; set; } = new();

        [JsonPropertyName("border_handle")]
        public string BorderHandle { get; set; } = string.Empty;

        [JsonPropertyName("revision_table")]
        public List<RevisionRowNode> RevisionTable { get; set; } = new();

        [JsonPropertyName("view_ids")]
        public List<string> ViewIds { get; set; } = new();
    }

    public class RevisionRowNode
    {
        [JsonPropertyName("rev_no")]
        public string RevNo { get; set; } = string.Empty;

        [JsonPropertyName("date")]
        public string Date { get; set; } = string.Empty;

        [JsonPropertyName("author")]
        public string Author { get; set; } = string.Empty;

        [JsonPropertyName("description")]
        public string Description { get; set; } = string.Empty;

        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;
    }

    public class BomItemNode
    {
        [JsonPropertyName("item_no")]
        public string ItemNo { get; set; } = string.Empty;

        [JsonPropertyName("raw_item_no")]
        public string RawItemNo { get; set; } = string.Empty;

        [JsonPropertyName("cells")]
        public Dictionary<string, BomCellInfo> Cells { get; set; } = new();

        [JsonPropertyName("linked_occurrences")]
        public List<PartOccurrenceNode> LinkedOccurrences { get; set; } = new();
    }

    public class BomCellInfo
    {
        [JsonPropertyName("text")]
        public string Text { get; set; } = string.Empty;

        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;
    }

    public class ViewClusterNode
    {
        [JsonPropertyName("view_id")]
        public string ViewId { get; set; } = string.Empty;

        [JsonPropertyName("view_label")]
        public string ViewLabel { get; set; } = string.Empty;

        [JsonPropertyName("is_detail_callout")]
        public bool IsDetailCallout { get; set; }

        [JsonPropertyName("sheet_id")]
        public string SheetId { get; set; } = string.Empty;

        [JsonPropertyName("bounding_box")]
        public BoundingBox2D BoundingBox { get; set; } = new();

        [JsonPropertyName("part_clusters")]
        public List<PartOccurrenceNode> PartClusters { get; set; } = new();

        [JsonPropertyName("annotation_handles")]
        public List<string> AnnotationHandles { get; set; } = new();
    }

    public class PartOccurrenceNode
    {
        [JsonPropertyName("cluster_id")]
        public string ClusterId { get; set; } = string.Empty;

        [JsonPropertyName("view_id")]
        public string ViewId { get; set; } = string.Empty;

        [JsonPropertyName("sheet_id")]
        public string SheetId { get; set; } = string.Empty;

        [JsonPropertyName("is_detail_callout")]
        public bool IsDetailCallout { get; set; }

        [JsonPropertyName("balloon")]
        public BalloonNode? Balloon { get; set; }

        [JsonPropertyName("geometry_handles")]
        public List<string> GeometryHandles { get; set; } = new();

        [JsonPropertyName("bounding_box")]
        public BoundingBox2D BoundingBox { get; set; } = new();

        [JsonPropertyName("associated_dimensions")]
        public List<DimensionNode> AssociatedDimensions { get; set; } = new();
    }

    public class BalloonNode
    {
        [JsonPropertyName("item_no")]
        public string ItemNo { get; set; } = string.Empty;

        [JsonPropertyName("circle_handle")]
        public string CircleHandle { get; set; } = string.Empty;

        [JsonPropertyName("text_handle")]
        public string TextHandle { get; set; } = string.Empty;

        [JsonPropertyName("leader_handle")]
        public string LeaderHandle { get; set; } = string.Empty;

        [JsonPropertyName("arrow_point")]
        public double[] ArrowPoint { get; set; } = new double[2];

        [JsonPropertyName("target_entity_handle")]
        public string TargetEntityHandle { get; set; } = string.Empty;

        [JsonPropertyName("snap_distance_mm")]
        public double SnapDistanceMm { get; set; }
    }

    public class DimensionNode
    {
        [JsonPropertyName("handle")]
        public string Handle { get; set; } = string.Empty;

        [JsonPropertyName("measurement")]
        public double Measurement { get; set; }

        [JsonPropertyName("text_override")]
        public string TextOverride { get; set; } = string.Empty;

        [JsonPropertyName("orientation")]
        public string Orientation { get; set; } = string.Empty;

        [JsonPropertyName("ext_point_1")]
        public double[] ExtPoint1 { get; set; } = new double[2];

        [JsonPropertyName("ext_point_2")]
        public double[] ExtPoint2 { get; set; } = new double[2];
    }

    public class BoundingBox2D
    {
        [JsonPropertyName("min")]
        public double[] Min { get; set; } = new double[2];

        [JsonPropertyName("max")]
        public double[] Max { get; set; } = new double[2];
    }

    public class AssemblyRelationNode
    {
        [JsonPropertyName("source_cluster")]
        public string SourceCluster { get; set; } = string.Empty;

        [JsonPropertyName("target_cluster")]
        public string TargetCluster { get; set; } = string.Empty;

        [JsonPropertyName("relation_type")]
        public string RelationType { get; set; } = string.Empty; // TOUCH_JOINT, COAXIAL_HOLE, ENCLOSING_FRAME

        [JsonPropertyName("contact_point")]
        public double[] ContactPoint { get; set; } = new double[2];

        [JsonPropertyName("rule")]
        public string Rule { get; set; } = string.Empty;
    }
}
