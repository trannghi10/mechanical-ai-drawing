"""Mechanical Subgraph Intelligence & 2-Phase Propagation Engine.

Implements high-performance Local Subgraph Retrieval (2-Hop BFS) and
2-Phase Chain-of-Thought planning for CAD assembly modifications.
Prevents LLM token overload (shrinks 5000+ relations down to 15-40 relevant relations)
and strictly guards against cycle loops and displacement stacking.
"""

from collections import deque, defaultdict
import json
import logging
import math
import re
from typing import Any, Dict, List, Literal, Optional, Set, Tuple
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class CrossbarHoleRule(BaseModel):
    """Schema quy tắc phân bổ lỗ dọc trên thanh giằng chữ thập khi thay đổi đường kính vành."""

    hole_distribution_mode: Literal["KEEP_EDGE_DIVIDE_INNER", "KEEP_PITCH_ADJUST_EDGE"] = Field(
        default="KEEP_EDGE_DIVIDE_INNER",
        description=(
            "KEEP_EDGE_DIVIDE_INNER (mặc định): Giữ khoảng cách mép đầu thanh (54mm) và chia đều bước lỗ trong. "
            "KEEP_PITCH_ADJUST_EDGE: Giữ nguyên bước lỗ chuẩn (173mm) từ tâm ra hai phía và dồn chênh lệch vào khoảng đầu mút."
        )
    )
    edge_distance_mm: float = Field(default=54.0, description="Khoảng cách từ đầu mút thanh chạm vành trong tới lỗ ngoài cùng (mm).")
    nominal_pitch_mm: float = Field(default=173.0, description="Bước lỗ chuẩn giữa các lỗ bên trong (mm).")
    min_safe_edge_mm: float = Field(default=30.0, description="Ngưỡng cảnh báo khoảng cách mép ngoài tối thiểu (mm).")
    min_inner_pitch_mm: float = Field(default=120.0, description="Bước lỗ tối thiểu trước khi giảm 1 lỗ (mm).")
    max_inner_pitch_mm: float = Field(default=220.0, description="Bước lỗ tối đa trước khi tăng 1 lỗ (mm).")


class SubgraphIntelligenceEngine:
    """Retrieves local impact subgraphs from multi-sheet CAD drawing maps

    and plans deterministic 2-phase propagation edits.
    """

    MODE_KEEP_EDGE_DIVIDE_INNER = "KEEP_EDGE_DIVIDE_INNER"
    MODE_KEEP_PITCH_ADJUST_EDGE = "KEEP_PITCH_ADJUST_EDGE"

    @classmethod
    def detect_hole_distribution_mode(cls, user_request: Optional[str]) -> str:
        """Tự động nhận diện chế độ phân bổ lỗ thanh giằng từ câu lệnh kỹ sư."""
        if not user_request:
            return cls.MODE_KEEP_EDGE_DIVIDE_INNER
        q = user_request.lower()
        pitch_keywords = (
            "giữ bước lỗ", "giữ nguyên bước lỗ", "giu buoc lo", "giu nguyen buoc lo",
            "khuôn định vị", "khuon dinh vi", "jig", "cố định bước lỗ", "co dinh buoc lo",
            "keep_pitch", "keep pitch", "thu hẹp mép", "thu hep mep", "điều chỉnh đầu mút"
        )
        if any(kw in q for kw in pitch_keywords):
            return cls.MODE_KEEP_PITCH_ADJUST_EDGE
        return cls.MODE_KEEP_EDGE_DIVIDE_INNER

    @classmethod
    def compute_crossbar_hole_positions(
        cls,
        half_span_radius: float,
        hole_distribution_mode: str = MODE_KEEP_EDGE_DIVIDE_INNER,
        edge_distance: float = 54.0,
        nominal_pitch: float = 173.0,
        min_safe_edge: float = 30.0,
        min_inner_pitch: float = 120.0,
        max_inner_pitch: float = 220.0,
        existing_intervals_per_side: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Tính toán tọa độ bù lỗ dọc thanh giằng từ tâm ra mép dựa trên chế độ cấu hình."""
        warnings: List[str] = []
        if half_span_radius <= min_safe_edge:
            return {
                "mode": hole_distribution_mode,
                "edge_distance": half_span_radius,
                "inner_pitch": 0.0,
                "intervals_per_side": 0,
                "positive_offsets": [0.0],
                "warnings": [f"Bán kính trong ({half_span_radius:.1f}mm) quá nhỏ so với ngưỡng mép an toàn ({min_safe_edge:.1f}mm)."],
            }

        if hole_distribution_mode == cls.MODE_KEEP_PITCH_ADJUST_EDGE:
            n_intervals = existing_intervals_per_side or max(1, int((half_span_radius - min_safe_edge) // max(1.0, nominal_pitch)))
            while n_intervals > 1 and (n_intervals * nominal_pitch) > (half_span_radius - 10.0):
                n_intervals -= 1
            outer_hole_offset = round(n_intervals * nominal_pitch, 4)
            actual_edge = round(half_span_radius - outer_hole_offset, 4)
            if actual_edge < min_safe_edge:
                warnings.append(
                    f"CẢNH BÁO GIA CÔNG: Khoảng cách mép đầu thanh còn {actual_edge:.1f}mm (< {min_safe_edge:.1f}mm) "
                    f"khi giữ bước lỗ {nominal_pitch:g}mm."
                )
            offsets = [round(k * nominal_pitch, 4) for k in range(n_intervals + 1)]
            return {
                "mode": hole_distribution_mode,
                "edge_distance": actual_edge,
                "inner_pitch": round(nominal_pitch, 4),
                "intervals_per_side": n_intervals,
                "positive_offsets": offsets,
                "warnings": warnings,
            }

        # Default: KEEP_EDGE_DIVIDE_INNER
        outer_hole_offset = max(0.0, half_span_radius - edge_distance)
        n_intervals = existing_intervals_per_side or max(1, round(outer_hole_offset / max(1.0, nominal_pitch)))
        # Tự động tăng/giảm số lỗ nếu bước lỗ vượt ngưỡng [120mm, 220mm]
        while n_intervals > 1 and (outer_hole_offset / n_intervals) < min_inner_pitch:
            n_intervals -= 1
        while (outer_hole_offset / max(1, n_intervals)) > max_inner_pitch and n_intervals < 12:
            n_intervals += 1

        inner_pitch = round(outer_hole_offset / max(1, n_intervals), 4)
        offsets = [round(k * inner_pitch, 4) for k in range(n_intervals + 1)]
        return {
            "mode": hole_distribution_mode,
            "edge_distance": round(edge_distance, 4),
            "inner_pitch": inner_pitch,
            "intervals_per_side": n_intervals,
            "positive_offsets": offsets,
            "warnings": warnings,
        }

    @classmethod
    def find_seed_clusters(
        cls,
        drawing_map: Dict[str, Any],
        target_query: str
    ) -> List[Dict[str, Any]]:
        """Identifies seed part clusters based on user query (STT, part code, name, or cluster ID)."""
        norm_q = target_query.strip().lower()
        seeds: List[Dict[str, Any]] = []
        seed_cluster_ids: Set[str] = set()

        # 1. Match against BOM items first
        matched_bom_item_nos: Set[str] = set()
        for bom in drawing_map.get("bom_items", []):
            item_no = str(bom.get("item_no", "")).strip().lower()
            cells = bom.get("cells", {})
            cell_texts = [str(c.get("text", "")).lower() for c in cells.values() if isinstance(c, dict)]
            combined_text = f"{item_no} " + " ".join(cell_texts)

            # Check if query matches STT, part code, or name
            if norm_q in combined_text or any(token in combined_text for token in norm_q.split() if len(token) >= 2):
                if item_no:
                    matched_bom_item_nos.add(item_no)

        # 2. Match clusters across views
        for view in drawing_map.get("views", []):
            for cluster in view.get("part_clusters", []):
                cid = cluster.get("cluster_id", "")
                if not cid or cid in seed_cluster_ids:
                    continue

                # Direct cluster ID match
                if norm_q == cid.lower():
                    seeds.append(cluster)
                    seed_cluster_ids.add(cid)
                    continue

                # Balloon match
                balloon = cluster.get("balloon")
                if balloon:
                    b_item = str(balloon.get("item_no", "")).strip().lower()
                    if b_item in matched_bom_item_nos or (b_item and b_item == norm_q):
                        seeds.append(cluster)
                        seed_cluster_ids.add(cid)
                        continue

        # 3. Fallback: If no BOM/balloon link, check sheet title blocks
        if not seeds:
            matched_sheet_ids: Set[str] = set()
            for sheet in drawing_map.get("sheets", []):
                s_code = str(sheet.get("part_code", "")).lower()
                s_name = str(sheet.get("part_name", "")).lower()
                s_no = str(sheet.get("sheet_no", "")).lower()
                if (norm_q in s_code or norm_q in s_name or norm_q == s_no) and sheet.get("sheet_id"):
                    matched_sheet_ids.add(sheet["sheet_id"])

            if matched_sheet_ids:
                for view in drawing_map.get("views", []):
                    if view.get("sheet_id") in matched_sheet_ids:
                        for cluster in view.get("part_clusters", []):
                            cid = cluster.get("cluster_id", "")
                            if cid and cid not in seed_cluster_ids:
                                seeds.append(cluster)
                                seed_cluster_ids.add(cid)

        # 4. Ultimate fallback: if still empty, pick first cluster
        if not seeds and drawing_map.get("views"):
            for v in drawing_map["views"]:
                if v.get("part_clusters"):
                    seeds.append(v["part_clusters"][0])
                    break

        return seeds

    @classmethod
    def extract_impact_subgraph(
        cls,
        drawing_map: Dict[str, Any],
        target_query: str,
        max_depth: int = 2,
        max_relations: int = 40
    ) -> Dict[str, Any]:
        """Extracts a bounded, highly relevant local subgraph (15-40 relations)

        using a 2-hop BFS starting from target seeds.
        """
        all_relations = drawing_map.get("assembly_relations", [])
        seeds = cls.find_seed_clusters(drawing_map, target_query)
        if not seeds:
            return {
                "target_seeds": [],
                "clusters": {},
                "relations": [],
                "bom_items": [],
                "sheets": []
            }

        seed_ids = [s["cluster_id"] for s in seeds]
        seed_set = set(seed_ids)

        # Build undirected graph adjacency list
        # Map: cluster_id -> list of (neighbor_id, relation_index, is_same_sheet)
        adj: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
        for idx, r in enumerate(all_relations):
            u = r.get("source_cluster", "")
            v = r.get("target_cluster", "")
            if u and v:
                adj[u].append((v, idx))
                adj[v].append((u, idx))

        # BFS Priority Queue: depth 1 first, then depth 2
        visited_depth: Dict[str, int] = {sid: 0 for sid in seed_ids}
        queue = deque(seed_ids)
        selected_rel_indices: List[int] = []
        rel_index_set: Set[int] = set()

        # Step 1: Gather depth 1 relations first
        while queue and len(selected_rel_indices) < max_relations:
            curr = queue.popleft()
            d = visited_depth[curr]
            if d >= max_depth:
                continue

            for neighbor, rel_idx in adj[curr]:
                if rel_idx not in rel_index_set:
                    rel_index_set.add(rel_idx)
                    selected_rel_indices.append(rel_idx)
                    if len(selected_rel_indices) >= max_relations:
                        break

                if neighbor not in visited_depth:
                    visited_depth[neighbor] = d + 1
                    queue.append(neighbor)

        # Collect full cluster objects in subgraph
        relevant_cluster_ids = set(visited_depth.keys())
        subgraph_clusters: Dict[str, Dict[str, Any]] = {}
        for view in drawing_map.get("views", []):
            for c in view.get("part_clusters", []):
                cid = c.get("cluster_id")
                if cid in relevant_cluster_ids:
                    subgraph_clusters[cid] = c

        # Filtered relations
        subgraph_relations = [all_relations[i] for i in selected_rel_indices]

        # Gather associated BOM items
        relevant_sheet_ids = {c.get("sheet_id") for c in subgraph_clusters.values() if c.get("sheet_id")}
        subgraph_sheets = [s for s in drawing_map.get("sheets", []) if s.get("sheet_id") in relevant_sheet_ids]

        # Match BOM items
        relevant_balloon_items = {
            c["balloon"]["item_no"]
            for c in subgraph_clusters.values()
            if c.get("balloon") and c["balloon"].get("item_no")
        }
        subgraph_bom = [
            b for b in drawing_map.get("bom_items", [])
            if str(b.get("item_no", "")).strip() in relevant_balloon_items
        ]

        return {
            "target_seed_ids": seed_ids,
            "seed_clusters": seeds,
            "clusters": subgraph_clusters,
            "relations": subgraph_relations,
            "bom_items": subgraph_bom,
            "sheets": subgraph_sheets,
            "total_relations_filtered": len(subgraph_relations)
        }

    @classmethod
    def propagate_assembly_changes(
        cls,
        subgraph: Dict[str, Any],
        primary_cluster_id: str,
        primary_delta: Tuple[float, float],
        primary_action: str = "STRETCH"
    ) -> List[Dict[str, Any]]:
        """Propagates mechanical changes through TOUCH_JOINT, COAXIAL_HOLE, and ENCLOSING_FRAME

        using a strict anti-cycle and displacement-stacking prevention algorithm.
        """
        propagated_ops: List[Dict[str, Any]] = []
        relations = subgraph.get("relations", [])
        clusters = subgraph.get("clusters", {})

        # Anti-cycle tracking: cluster_id -> cumulative applied displacement
        visited_displacements: Dict[str, Tuple[float, float]] = {
            primary_cluster_id: primary_delta
        }

        # Queue contains (current_cluster_id, current_delta)
        queue = deque([(primary_cluster_id, primary_delta)])

        while queue:
            curr_id, curr_delta = queue.popleft()
            dx, dy = curr_delta
            if abs(dx) < 1e-6 and abs(dy) < 1e-6:
                continue

            for r in relations:
                src = r.get("source_cluster")
                tgt = r.get("target_cluster")
                rtype = r.get("relation_type")
                rule = r.get("rule", "")

                neighbor_id = None
                if src == curr_id:
                    neighbor_id = tgt
                elif tgt == curr_id:
                    neighbor_id = src

                if not neighbor_id or neighbor_id not in clusters:
                    continue

                # Determine induced vector according to physical constraint type
                induced_delta: Optional[Tuple[float, float]] = None
                action = "MOVE"

                if rtype == "TOUCH_JOINT":
                    # Parse direction from rule or contact normal
                    if "trục Y" in rule:
                        induced_delta = (0.0, dy)
                    elif "trục X" in rule:
                        induced_delta = (dx, 0.0)
                    else:
                        induced_delta = curr_delta

                elif rtype == "COAXIAL_HOLE":
                    # Bolt holes translate with the mating plate to preserve edge distance
                    induced_delta = curr_delta

                elif rtype == "ENCLOSING_FRAME":
                    # Outer frame expands/contracts synchronously with inner frame
                    induced_delta = curr_delta
                    action = "STRETCH"

                elif rtype == "CONCENTRIC_RING_TOUCH_JOINT":
                    # Crossbar ends touching circular inner rim stretch/contract radially by deltaR
                    induced_delta = curr_delta
                    action = "RADIAL_SCALE"

                if not induced_delta or (abs(induced_delta[0]) < 1e-6 and abs(induced_delta[1]) < 1e-6):
                    continue

                # Anti-cycle check: if neighbor was already moved by this exact delta, SKIP
                if neighbor_id in visited_displacements:
                    existing_d = visited_displacements[neighbor_id]
                    if abs(existing_d[0] - induced_delta[0]) < 1e-3 and abs(existing_d[1] - induced_delta[1]) < 1e-3:
                        continue
                    # Prevent runaway compounding in closed frame loops: clamp to largest vector
                    induced_delta = (
                        max(existing_d[0], induced_delta[0], key=abs),
                        max(existing_d[1], induced_delta[1], key=abs)
                    )

                visited_displacements[neighbor_id] = induced_delta
                target_cluster_data = clusters[neighbor_id]
                bbox = target_cluster_data.get("bounding_box", {})

                # Compute crossing box for the neighbor
                min_pt = bbox.get("min", [0, 0])
                max_pt = bbox.get("max", [0, 0])

                propagated_ops.append({
                    "cluster_id": neighbor_id,
                    "relation_type": rtype,
                    "action": action,
                    "displacement": [induced_delta[0], induced_delta[1]],
                    "target_handles": target_cluster_data.get("geometry_handles", []),
                    "crossing_min": [min_pt[0] - 25.0, min_pt[1] - 25.0],
                    "crossing_max": [max_pt[0] + 25.0, max_pt[1] + 25.0],
                    "rule_applied": rule
                })

                queue.append((neighbor_id, induced_delta))

        return propagated_ops

    @classmethod
    def build_llm_subgraph_prompt(
        cls,
        subgraph: Dict[str, Any],
        user_request: str
    ) -> Tuple[str, str]:
        """Builds a compact, high-precision prompt (< 1500 tokens) with 2-Phase CoT instructions."""
        detected_hole_mode = cls.detect_hole_distribution_mode(user_request)
        system_prompt = (
            "Bạn là Chuyên gia AI Điều phối CAD Cơ khí chính xác cao.\n"
            "Nhiệm vụ: Phân tích yêu cầu sửa đổi của người dùng và lập Kế hoạch thay đổi 2 pha (2-Phase CoT):\n"
            "- Pha 1 (Primary Edits): Sửa đổi hình học, kích thước, cung tròn và bảng kê của chi tiết chính.\n"
            "- Pha 2 (Propagated Edits): Lan truyền dịch chuyển sang các chi tiết tiếp xúc (TOUCH_JOINT), "
            "lỗ đồng trục (COAXIAL_HOLE), vành tròn đồng tâm (CONCENTRIC_RING_TOUCH_JOINT), hoặc khung phủ bì (ENCLOSING_FRAME).\n"
            "\n"
            "QUY TẮC PHÂN BỔ LỖ THANH GIẰNG CHỮ THẬP (CrossbarHoleRule):\n"
            "- KEEP_EDGE_DIVIDE_INNER (Mặc định): Giữ nguyên khoảng cách từ đầu thanh tới lỗ ngoài cùng (54mm); "
            "chia đều khoảng cách giữa các lỗ bên trong (tự động giảm/tăng 1 lỗ nếu bước lỗ vượt ngưỡng [120mm, 220mm]).\n"
            "- KEEP_PITCH_ADJUST_EDGE: Giữ nguyên bước lỗ chuẩn (173mm) từ tâm ra hai phía; dồn chênh lệch vào khoảng đầu mút "
            "(cảnh báo nếu mép ngoài < 30mm). Chỉ chọn khi kỹ sư yêu cầu giữ bước lỗ hoặc dùng khuôn/jig định vị.\n"
            "\n"
            "QUY TẮC BẢO VỆ ĐỘNG HỌC:\n"
            "1. Tuyệt đối không cộng dồn delta lặp lại trên cùng một chi tiết khi có vòng lặp liên kết khép kín.\n"
            "2. Chi tiết liên đới chỉ tịnh tiến (MOVE), co giãn (STRETCH) hoặc co giãn hướng tâm (RADIAL_SCALE) đúng phương tiếp xúc.\n"
            "3. Xuất kết quả duy nhất dưới định dạng JSON hợp lệ theo Schema yêu cầu, không kèm giải thích bên ngoài."
        )

        # Format compact context summary
        seeds = subgraph.get("seed_clusters", [])
        seed_info = []
        for s in seeds:
            cid = s.get("cluster_id")
            dims = [f"{d.get('measurement', 0):.1f}mm ({d.get('orientation')})" for d in s.get("associated_dimensions", [])]
            dims_str = ", ".join(dims) if dims else "Không có Dim trực tiếp"
            seed_info.append(f"- Cụm chính: {cid} | Kích thước: {dims_str} | Tờ: {s.get('sheet_id', 'Chưa rõ')}")

        rel_lines = []
        for r in subgraph.get("relations", []):
            rel_lines.append(
                f"- [{r.get('relation_type')}] {r.get('source_cluster')} -> {r.get('target_cluster')}: {r.get('rule')}"
            )

        relations_str = "\n".join(rel_lines) if rel_lines else "- Không có quan hệ cơ khí phụ thuộc."

        bom_lines = []
        for b in subgraph.get("bom_items", []):
            cells = b.get("cells", {})
            p_name = cells.get("part_name", {}).get("text", "")
            p_code = cells.get("part_code", {}).get("text", "")
            p_spec = cells.get("spec", {}).get("text", "")
            bom_lines.append(f"- STT {b.get('item_no')}: {p_name} | Mã: {p_code} | Quy cách: {p_spec}")

        bom_str = "\n".join(bom_lines) if bom_lines else "- Chưa có thông tin bảng kê phụ thuộc."

        user_prompt = f"""YÊU CẦU CỦA NGƯỜI DÙNG:
"{user_request}"

NGỮ CẢNH CƠ KHÍ CỤC BỘ (LOCAL SUBGRAPH RETRIEVAL):
1. Chi tiết mục tiêu:
{chr(10).join(seed_info)}

2. Bảng kê BOM liên quan:
{bom_str}

3. Danh sách ràng buộc lắp ghép cục bộ ({len(subgraph.get('relations', []))} quan hệ):
{relations_str}

Hãy suy luận chuỗi tác động 2 pha và trả về định dạng JSON theo mẫu sau:
{{
  "thought_process": "Phân tích phương thay đổi và các chi tiết chịu ảnh hưởng dây chuyền...",
  "phase_1_primary": {{
    "cluster_id": "...",
    "action": "STRETCH",
    "displacement": [0.0, 0.0],
    "target_handles": [],
    "crossbar_hole_rule": {{
      "hole_distribution_mode": "{detected_hole_mode}",
      "edge_distance_mm": 54.0,
      "nominal_pitch_mm": 173.0,
      "min_safe_edge_mm": 30.0
    }}
  }},
  "phase_2_propagated": [
    {{
      "cluster_id": "...",
      "relation_type": "TOUCH_JOINT",
      "action": "MOVE",
      "displacement": [0.0, 0.0],
      "reason": "..."
    }}
  ]
}}
"""
        return system_prompt, user_prompt
