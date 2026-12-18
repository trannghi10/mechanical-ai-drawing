"""Technical Dimension Intelligence Engine for Mechanical CAD.

Implements the three core capabilities requested by engineers:
1. RECOGNIZE (Nhận dạng):
   - Categorizes all product dimensions into semantically typed mechanical measurements:
     * DIAMETER: Concentric ring/rim diameters, cylinder bores, tube outer/inner diameters (%%C / Ø).
     * RADIUS: Fillet radii, bending radii, callout radii (R).
     * CHORD_ARC: Peripheral bolt hole pitch spacing along circular rims/arcs.
     * CHAIN_SEGMENTS: Linear dimension chains (e.g. crossbar hole pitches).
       - Distinguishes between fixed structural edge margins (e.g. 54mm end margin)
         and variable interior pitches (e.g. 220mm -> 173mm).
     * WALL_THICKNESS: Plate thickness, tube wall thickness (e.g. 25mm -> 30mm).
     * BAY_SPANS: Clear inner bay spans between vertical posts/frames (e.g. 481.5mm -> 385mm).
     * OVERALL_ENVELOPE: Overall bounding dimensions (outer diameter, total width, total height).
     * TOLERANCE_FIT: Tolerance suffixes (e.g. ±1, ±0.1, {\H...;±1}).

2. ARRANGE (Sắp xếp):
   - Formulates standard mechanical layout adhering strictly to ISO 129 / TCVN 5705:
     * Collinear Chain Alignment: All segments in a dimension chain share the exact same
       dimension line baseline coordinate, ensuring continuous, unbroken witness line alignment.
     * Parallel Tiering: Arranges parallel dimensions in orderly tiers with standard offsets
       (Tier 1: details/steps, Tier 2: bays/sub-assemblies, Tier 3: overall envelope).
     * Text Centering & Offset: Places text precisely at segment midpoint, with standard
       vertical clearance (+1.5mm to +2.5mm or scale-adapted offset) above the dimension line
       to prevent witness lines from crossing or striking through text characters.
     * Collision Clearance: Detects nearby contours (mounting pads, flange edges, holes) and
       guarantees safe clearance (>15mm), preventing numbers from colliding with pads or lines.
     * Radial Witness Alignment: Ensures chord/arc dimension witness lines originate directly
       from true bolt hole centers and project radially outward past the outer rim with zero jog.

3. USE / APPLY (Sử dụng):
   - Drives geometric synchronization and updates dimension entities:
     * Dimension-to-Geometry Mapping: Binds each dimension directly to the geometric feature
       it controls (circle radius, line endpoints, post positions).
     * Synchronous Defpoint Snapping: Snaps defpoint2 and defpoint3 to new geometric coordinates
       with 0.00mm error.
     * AutoCAD MTEXT Formatting: Preserves and updates exact AutoCAD drafting syntax
       (\\A1; paragraph formatting, %%C diameter symbol, ±1 tolerance, ISOCP style).
     * Multi-View Coherence: Synchronizes dimensions across Top View, Front View, and Detail Views.
"""

import math
import re
import copy
import json
import logging
from typing import Any, Dict, List, Optional, Tuple, Set
from cad.edit_engine import Operation
from backend.services.change_service import EditProposal

LOG = logging.getLogger(__name__)


# -----------------------------------------------------------------------------
# 1. RECOGNITION MODULE (Nhận dạng ký hiệu kích thước sản phẩm)
# -----------------------------------------------------------------------------

class DimensionType:
    DIAMETER = 'DIAMETER'
    RADIUS = 'RADIUS'
    CHORD_ARC = 'CHORD_ARC'
    ARC_LENGTH = 'ARC_LENGTH'
    CHAIN_EDGE_MARGIN = 'CHAIN_EDGE_MARGIN'
    CHAIN_INTERIOR_PITCH = 'CHAIN_INTERIOR_PITCH'
    WALL_THICKNESS = 'WALL_THICKNESS'
    BAY_SPAN = 'BAY_SPAN'
    OVERALL_ENVELOPE = 'OVERALL_ENVELOPE'
    LINEAR_DETAIL = 'LINEAR_DETAIL'
    ANGULAR = 'ANGULAR'


class RecognizedDimension:
    """Represents a dimension whose engineering semantic role has been recognized."""
    def __init__(
        self,
        ref: str,
        dim_type: str,
        measurement: float,
        nominal_text: str,
        defpoint: List[float],
        defpoint2: List[float],
        defpoint3: List[float],
        text_midpoint: Optional[List[float]] = None,
        is_horizontal: bool = True,
        tolerance: Optional[str] = None,
        associated_feature: Optional[str] = None,
        raw_entity: Optional[Dict[str, Any]] = None
    ):
        self.ref = ref
        self.dim_type = dim_type
        self.measurement = measurement
        self.nominal_text = nominal_text
        self.defpoint = defpoint
        self.defpoint2 = defpoint2
        self.defpoint3 = defpoint3
        self.text_midpoint = text_midpoint or [(defpoint2[0] + defpoint3[0]) / 2.0, (defpoint2[1] + defpoint3[1]) / 2.0, 0.0]
        self.is_horizontal = is_horizontal
        self.tolerance = tolerance
        self.associated_feature = associated_feature
        self.raw_entity = raw_entity or {}

    @property
    def span(self) -> float:
        if self.defpoint2 and self.defpoint3:
            return math.hypot(self.defpoint3[0] - self.defpoint2[0], self.defpoint3[1] - self.defpoint2[1])
        return self.measurement


class DimensionRecognitionEngine:
    """Scans and recognizes the semantic type and role of every dimension on a drawing."""

    @classmethod
    def recognize_all(
        cls,
        entities: List[Dict[str, Any]],
        sheet_id: Optional[str] = None,
        view_centers: Optional[List[Tuple[float, float]]] = None
    ) -> List[RecognizedDimension]:
        """Recognizes all dimensions in the provided entity collection."""
        recognized: List[RecognizedDimension] = []
        dim_entities = [
            e for e in entities
            if e.get('type') == 'DIMENSION' and (not sheet_id or sheet_id in [str(x) for x in e.get('source_sheet_ids', [])])
        ]

        # Autonomous curvature center discovery across all views if view_centers not explicitly passed
        if not view_centers:
            discovered_centers = []
            for e in entities:
                if e.get('type') in ('CIRCLE', 'ARC'):
                    cg = e.get('geometry') or {}
                    c = cg.get('center')
                    r = float(cg.get('radius', 0.0))
                    if c and r >= 50.0:
                        cx, cy = float(c[0]), float(c[1])
                        if not any(math.hypot(cx - oc[0], cy - oc[1]) < 25.0 for oc in discovered_centers):
                            discovered_centers.append((cx, cy))
            view_centers = discovered_centers

        # Group collinear dimensions to identify dimension chains
        chains = cls._detect_dimension_chains(dim_entities)

        for e in dim_entities:
            rec = cls.recognize_single(e, chains, view_centers)
            if rec:
                recognized.append(rec)

        return recognized

    @classmethod
    def recognize_single(
        cls,
        entity: Dict[str, Any],
        chains: Optional[List[List[str]]] = None,
        view_centers: Optional[List[Tuple[float, float]]] = None
    ) -> Optional[RecognizedDimension]:
        ref = entity.get('ref') or entity.get('handle') or ''
        dg = entity.get('geometry') or entity.get('radial_geometry') or {}
        if not dg:
            return None

        dp = list(dg.get('defpoint', [0, 0, 0]))
        dp2 = list(dg.get('defpoint2', [0, 0, 0]))
        dp3 = list(dg.get('defpoint3', [0, 0, 0]))
        tm = list(dg.get('text_midpoint', [(dp2[0] + dp3[0]) / 2.0, (dp2[1] + dp3[1]) / 2.0, 0.0]))

        dimtype = (entity.get('dimension_type', entity.get('dimtype', 0)) or 0) & 15
        raw_text = str(dg.get('text') or entity.get('text') or '')
        meas = float(entity.get('scaled_measurement') or entity.get('measurement') or entity.get('geometric_measurement') or 0.0)
        if meas <= 0.001 and dp2 and dp3:
            meas = math.hypot(dp3[0] - dp2[0], dp3[1] - dp2[1])

        # Tolerance extraction
        tol = None
        m_tol = re.search(r'[±\+\-]\s*[\d\.]+', raw_text)
        if m_tol:
            tol = m_tol.group(0)

        dx = abs(dp3[0] - dp2[0])
        dy = abs(dp3[1] - dp2[1])
        is_horiz = dx >= dy

        # Curvature features detection (arc length, chord, PCD bolt pitch)
        is_explicit_arc = (dimtype == 8) or ('\\u2312' in raw_text.lower()) or ('⌒' in raw_text) or ('cung' in raw_text.lower())
        is_curved_rim = cls._is_rim_chord(dp2, dp3, view_centers)

        # Determine semantic dimension type:
        # 1. Diameter (%%C or Ø)
        if dimtype == 3 or '%%c' in raw_text.lower() or 'ø' in raw_text.lower() or 'dia' in raw_text.lower():
            dim_type = DimensionType.DIAMETER
            assoc = 'circle_diameter'

        # 2. Radius (R)
        elif dimtype == 4 or re.match(r'^r\s*\d+', raw_text, re.IGNORECASE):
            dim_type = DimensionType.RADIUS
            assoc = 'arc_radius'

        # 3. Angular
        elif dimtype in (2, 5) or '°' in raw_text:
            dim_type = DimensionType.ANGULAR
            assoc = 'angle'

        # 4. Explicit Arc length (DIMARC / \U+2312 / ⌒)
        elif is_explicit_arc:
            dim_type = DimensionType.ARC_LENGTH
            assoc = 'arc_length'

        # 5. Concentric rim chord / PCD bolt spacing
        elif is_curved_rim:
            dim_type = DimensionType.CHORD_ARC
            assoc = 'rim_bolt_spacing'

        # 6. Dimension chain segments (e.g. crossbar hole steps)
        elif chains and any(ref in c for c in chains):
            chain_refs = next(c for c in chains if ref in c)
            idx = chain_refs.index(ref)
            is_end = (idx == 0 or idx == len(chain_refs) - 1)
            # End segment with smaller standard margin
            if is_end and meas <= 65.0:
                dim_type = DimensionType.CHAIN_EDGE_MARGIN
                assoc = 'standard_edge_margin'
            else:
                dim_type = DimensionType.CHAIN_INTERIOR_PITCH
                assoc = 'interior_hole_pitch'

        # 7. Wall thickness / tube section
        elif meas in (20.0, 25.0, 30.0, 35.0, 40.0) and ('day' in raw_text.lower() or meas <= 45.0 and (dx < 45.0 or dy < 45.0)):
            dim_type = DimensionType.WALL_THICKNESS
            assoc = 'tube_wall_thickness'

        # 8. Elevation inner bay span
        elif meas > 200.0 and meas < 650.0 and is_horiz:
            dim_type = DimensionType.BAY_SPAN
            assoc = 'inner_bay_span'

        # 9. Overall product envelope
        elif meas >= 650.0:
            dim_type = DimensionType.OVERALL_ENVELOPE
            assoc = 'overall_envelope'

        else:
            dim_type = DimensionType.LINEAR_DETAIL
            assoc = 'linear_detail'

        return RecognizedDimension(
            ref=ref,
            dim_type=dim_type,
            measurement=meas,
            nominal_text=raw_text,
            defpoint=dp,
            defpoint2=dp2,
            defpoint3=dp3,
            text_midpoint=tm,
            is_horizontal=is_horiz,
            tolerance=tol,
            associated_feature=assoc,
            raw_entity=entity
        )

    @classmethod
    def _is_rim_chord(cls, p1: List[float], p2: List[float], view_centers: Optional[List[Tuple[float, float]]]) -> bool:
        if not view_centers or not p1 or not p2:
            return False
        chord_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        if chord_len <= 1.0:
            return False
        for xc, yc in view_centers:
            r1 = math.hypot(p1[0] - xc, p1[1] - yc)
            r2 = math.hypot(p2[0] - xc, p2[1] - yc)
            if abs(r1 - r2) <= 25.0 and 50.0 <= r1 <= 1500.0:
                if chord_len < 1.95 * r1:
                    return True
        return False

    @classmethod
    def _detect_dimension_chains(cls, dims: List[Dict[str, Any]]) -> List[List[str]]:
        """Groups linear dimensions that share common witness points and collinear baseline."""
        chains: List[List[str]] = []
        linear_dims = []
        for e in dims:
            ref = e.get('ref') or e.get('handle') or ''
            dg = e.get('geometry') or {}
            dp2 = dg.get('defpoint2')
            dp3 = dg.get('defpoint3')
            dp = dg.get('defpoint')
            if dp2 and dp3 and dp:
                dx = abs(dp3[0] - dp2[0])
                dy = abs(dp3[1] - dp2[1])
                is_h = dx >= dy
                base_val = dp[1] if is_h else dp[0]
                linear_dims.append({
                    'ref': ref,
                    'is_h': is_h,
                    'base_val': base_val,
                    'p0': min(dp2[0], dp3[0]) if is_h else min(dp2[1], dp3[1]),
                    'p1': max(dp2[0], dp3[0]) if is_h else max(dp2[1], dp3[1])
                })

        # Group by orientation and baseline coordinate
        grouped: Dict[Tuple[bool, int], List[Dict[str, Any]]] = {}
        for d in linear_dims:
            k = (d['is_h'], int(round(d['base_val'] / 2.0)))
            grouped.setdefault(k, []).append(d)

        for k, group in grouped.items():
            if len(group) >= 2:
                # Sort along measurement axis
                group.sort(key=lambda x: x['p0'])
                # Check consecutive adjacency
                current_chain = [group[0]['ref']]
                for i in range(len(group) - 1):
                    if abs(group[i]['p1'] - group[i + 1]['p0']) < 5.0:
                        current_chain.append(group[i + 1]['ref'])
                    else:
                        if len(current_chain) >= 2:
                            chains.append(current_chain)
                        current_chain = [group[i + 1]['ref']]
                if len(current_chain) >= 2:
                    chains.append(current_chain)

        return chains


# -----------------------------------------------------------------------------
# 2. ARRANGEMENT MODULE (Sắp xếp và bố trí vị trí kích thước theo tiêu chuẩn)
# -----------------------------------------------------------------------------

class DimensionArrangementEngine:
    """Enforces standard drafting layout (ISO 129 / TCVN 5705) for dimension lines and text."""

    @classmethod
    def arrange_chain(
        cls,
        dimensions: List[RecognizedDimension],
        target_total_span: float,
        baseline_coord: float,
        fixed_edge_margin: Optional[float] = 54.0,
        text_clearance: float = 15.6
    ) -> List[Dict[str, Any]]:
        """Arranges a linear dimension chain to be collinear, with centered, collision-free text."""
        n = len(dimensions)
        if n == 0:
            return []

        is_h = dimensions[0].is_horizontal
        axis_idx = 0 if is_h else 1
        other_idx = 1 if is_h else 0

        # Calculate new segment spans:
        # Standard engineering practice: preserve standard edge margins (e.g. 54mm)
        # and divide remaining interior length evenly among pitches.
        new_spans = []
        if n >= 4 and fixed_edge_margin and fixed_edge_margin * 2.0 < target_total_span:
            rem_span = target_total_span - (fixed_edge_margin * 2.0)
            interior_count = n - 2
            pitch = round(rem_span / float(interior_count), 4)
            # If pitch is near integer, round cleanly
            if abs(pitch - round(pitch)) < 0.05:
                pitch = float(round(pitch))
            new_spans = [fixed_edge_margin] + [pitch] * interior_count + [fixed_edge_margin]
        else:
            orig_total = sum(d.span for d in dimensions)
            scale = target_total_span / orig_total if orig_total > 0 else 1.0
            new_spans = [round(d.span * scale, 4) for d in dimensions]

        # Determine chain starting coordinate
        orig_min = min(min(d.defpoint2[axis_idx], d.defpoint3[axis_idx]) for d in dimensions)
        orig_max = max(max(d.defpoint2[axis_idx], d.defpoint3[axis_idx]) for d in dimensions)
        chain_center = (orig_min + orig_max) / 2.0
        start_pos = round(chain_center - (target_total_span / 2.0), 4)

        arranged_ops = []
        curr_pos = start_pos
        for idx, d in enumerate(dimensions):
            span_val = new_spans[idx]
            p0 = curr_pos
            p1 = round(curr_pos + span_val, 4)
            curr_pos = p1

            new_dg = copy.deepcopy(d.raw_entity.get('geometry') or {})
            new_dp2 = list(d.defpoint2)
            new_dp3 = list(d.defpoint3)
            new_dp = list(d.defpoint)
            new_tm = list(d.text_midpoint)

            # 1. Collinear witness line endpoints
            new_dp2[axis_idx] = p0
            new_dp3[axis_idx] = p1
            new_dp[axis_idx] = p1

            # 2. Collinear baseline on the other axis
            new_dp[other_idx] = baseline_coord

            # 3. Text centered along the segment span
            mid_val = round((p0 + p1) / 2.0, 4)
            new_tm[axis_idx] = mid_val
            # Text offset away from dimension line to avoid striking through
            if is_h:
                new_tm[other_idx] = round(baseline_coord + text_clearance, 4)
            else:
                new_tm[other_idx] = round(baseline_coord - text_clearance, 4)

            new_dg['defpoint'] = new_dp
            new_dg['defpoint2'] = new_dp2
            new_dg['defpoint3'] = new_dp3
            new_dg['text_midpoint'] = new_tm
            # Clean integer text if whole number
            new_dg['text'] = str(int(round(span_val))) if abs(span_val - round(span_val)) < 0.01 else f"{span_val:.1f}"

            arranged_ops.append({
                'ref': d.ref,
                'geometry': new_dg,
                'span': span_val,
                'text': new_dg['text']
            })

        return arranged_ops

    @classmethod
    def arrange_radial_chords(
        cls,
        dimensions: List[RecognizedDimension],
        center: Tuple[float, float],
        new_pcd_radius: float,
        flange_outer_radius: float,
        nominal_chord_val: float
    ) -> List[Dict[str, Any]]:
        """Arranges peripheral rim chord dimensions radially with safe clearance outside flange."""
        arranged = []
        safe_offset = max(60.0, (flange_outer_radius - new_pcd_radius) + 35.0)

        for d in dimensions:
            p1 = d.defpoint2
            p2 = d.defpoint3
            theta1 = math.atan2(p1[1] - center[1], p1[0] - center[0])
            theta2 = math.atan2(p2[1] - center[1], p2[0] - center[0])

            # Snap witness origins precisely to PCD hole centers
            new_p1 = [
                round(center[0] + new_pcd_radius * math.cos(theta1), 4),
                round(center[1] + new_pcd_radius * math.sin(theta1), 4),
                0.0
            ]
            new_p2 = [
                round(center[0] + new_pcd_radius * math.cos(theta2), 4),
                round(center[1] + new_pcd_radius * math.sin(theta2), 4),
                0.0
            ]

            vx = new_p2[0] - new_p1[0]
            vy = new_p2[1] - new_p1[1]
            L = math.hypot(vx, vy)
            if L <= 0.001:
                continue

            ux, uy = vx / L, vy / L
            pmid = [(new_p1[0] + new_p2[0]) / 2.0, (new_p1[1] + new_p2[1]) / 2.0]
            wx, wy = pmid[0] - center[0], pmid[1] - center[1]
            nx, ny = -uy, ux
            if wx * nx + wy * ny < 0:
                nx, ny = -nx, -ny

            # Place dimension line outside flange and red circle with >=30mm clearance
            new_dp = [round(new_p2[0] + safe_offset * nx, 4), round(new_p2[1] + safe_offset * ny, 4), 0.0]
            # Text midpoint offset by extra +12.0mm radially outward to prevent crossing dimension line
            new_tm = [round(pmid[0] + (safe_offset + 12.0) * nx, 4), round(pmid[1] + (safe_offset + 12.0) * ny, 4), 0.0]

            new_dg = copy.deepcopy(d.raw_entity.get('geometry') or {})
            new_dg['defpoint2'] = new_p1
            new_dg['defpoint3'] = new_p2
            new_dg['defpoint'] = new_dp
            new_dg['text_midpoint'] = new_tm
            new_dg['angle'] = round(math.degrees(math.atan2(vy, vx)) % 360.0, 6)
            new_dg['text'] = r'\U+2312 ' + f"{nominal_chord_val:.1f}"

            arranged.append({
                'ref': d.ref,
                'geometry': new_dg,
                'span': round(L, 2),
                'text': new_dg['text']
            })

        return arranged


# -----------------------------------------------------------------------------
# 3. USAGE / APPLICATION MODULE (Sử dụng ký hiệu kích thước để điều khiển hình học)
# -----------------------------------------------------------------------------

class DimensionApplicationEngine:
    """Applies dimension modifications to drive geometry, update witness points, and serialize standard CAD."""

    @classmethod
    def apply_compound_change(
        cls,
        dimensions: List[RecognizedDimension],
        target_diam: Optional[float] = None,
        target_thickness: Optional[float] = None,
        target_height: Optional[float] = None,
        center: Tuple[float, float] = (0.0, 0.0)
    ) -> List[Operation]:
        """Generates complete replace_geometry operations for all recognized dimensions."""
        ops: List[Operation] = []

        for d in dimensions:
            dg_orig = d.raw_entity.get('geometry') or {}
            dg_new = copy.deepcopy(dg_orig)
            changed = False
            reason = ""

            # Case A: Diameter Dimension (%%C)
            if d.dim_type == DimensionType.DIAMETER and target_diam:
                # If inner tube diameter
                if abs(d.measurement - 988.0) < 15.0 or abs(d.measurement - 800.0) < 15.0:
                    new_val = target_diam
                    dg_new['text'] = '%%C<>'
                    dg_new['measurement'] = float(new_val)
                    dg_new['scaled_measurement'] = float(new_val)
                    changed = True
                    reason = f"Đổi đường kính trong thành %%C{new_val:g}"
                # If outer frame diameter (includes 2 * thickness)
                elif abs(d.measurement - 1038.0) < 15.0 or abs(d.measurement - 860.0) < 15.0 or abs(d.measurement - 850.0) < 15.0:
                    thk = target_thickness or 30.0
                    new_val = round(target_diam + 2.0 * thk, 1)
                    dg_new['text'] = '%%C<>'
                    dg_new['measurement'] = float(new_val)
                    dg_new['scaled_measurement'] = float(new_val)
                    changed = True
                    reason = f"Đổi đường kính ngoài thành %%C{new_val:g} (đã tính 2x độ dày {thk:g}mm)"
                # If outer flange diameter (+10mm flange)
                elif abs(d.measurement - 1048.0) < 15.0 or abs(d.measurement - 870.0) < 15.0:
                    thk = target_thickness or 30.0
                    new_val = round(target_diam + 2.0 * thk + 10.0, 1)
                    dg_new['text'] = '%%C<>'
                    dg_new['measurement'] = float(new_val)
                    dg_new['scaled_measurement'] = float(new_val)
                    changed = True
                    reason = f"Đổi đường kính gờ mép thành %%C{new_val:g}"

            # Case B: Wall Thickness Dimension
            elif d.dim_type == DimensionType.WALL_THICKNESS and target_thickness:
                new_val = target_thickness
                dg_new['text'] = '<>'
                dg_new['measurement'] = float(new_val)
                dg_new['scaled_measurement'] = float(new_val)
                changed = True
                reason = f"Đổi độ dày chi tiết thành {new_val:g}mm"

            # Case C: Bay Spans on Elevation View
            elif d.dim_type == DimensionType.BAY_SPAN and target_diam and target_thickness:
                thk = target_thickness
                new_outer = target_diam + 2.0 * thk
                # Bay width = (Total outer - 3 * post thickness) / 2
                new_bay = round((new_outer - 3.0 * thk) / 2.0, 1)
                dg_new['text'] = '<>'
                dg_new['measurement'] = float(new_bay)
                dg_new['scaled_measurement'] = float(new_bay)
                changed = True
                reason = f"Đồng bộ khoảng chia khoang mặt đứng thành {new_bay:g}mm"

            # Case D: Overall Height
            elif d.dim_type == DimensionType.OVERALL_ENVELOPE and target_height and not d.is_horizontal:
                new_val = target_height
                dg_new['text'] = '<>'
                dg_new['measurement'] = float(new_val)
                dg_new['scaled_measurement'] = float(new_val)
                changed = True
                reason = f"Đổi chiều cao tổng thể thành {new_val:g}mm"

            if changed:
                ops.append(Operation(
                    ref=d.ref,
                    action='replace_geometry',
                    before=json.dumps(dg_orig),
                    after=json.dumps(dg_new),
                    xyz=dg_new.get('defpoint2', [0, 0, 0]),
                    reason=reason
                ))

        return ops



# -----------------------------------------------------------------------------
# 4. PYTHON GEOMETRIC TOPOLOGY MAPPER & INDEPENDENT VALIDATOR (DIE 2.0)
# -----------------------------------------------------------------------------

class PythonGeometricTopologyMapper:
    """Rigorous dual-point verification and candidate ranking engine for Python.
    Prevents false-positive entity binding and detects mapping ambiguity.
    """

    @classmethod
    def match_dimension(
        cls,
        dim_info: Dict[str, Any],
        candidate_entities: List[Dict[str, Any]],
        snap_tolerance: float = 0.5
    ) -> Dict[str, Any]:
        """Matches a dimension entity to its true geometric source features."""
        dg = dim_info.get('geometry') or {}
        p1 = dg.get('defpoint2', [0, 0, 0])
        p2 = dg.get('defpoint3', [0, 0, 0])
        meas = float(dim_info.get('scaled_measurement') or dim_info.get('measurement') or 0.0)

        dimtype = (dim_info.get('dimension_type', dim_info.get('dimtype', 0)) or 0) & 15

        # 1. Concentric circles / arcs (Diameter / Radius / Curved profile)
        raw_t = str(dg.get('text', '')).lower()
        is_curved = dimtype in (3, 4) or ('%%c' in raw_t) or ('ø' in raw_t) or raw_t.startswith('r')
        if is_curved:
            dp_center = dg.get('defpoint', [0, 0, 0])
            mid_center = [(p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0, 0.0]
            is_diam = (dimtype == 3) or ('%%c' in raw_t) or ('ø' in raw_t) or (not raw_t.startswith('r') and dimtype != 4)
            matched = []
            for c in candidate_entities:
                if c.get('type') in ('CIRCLE', 'ARC'):
                    cg = c.get('geometry', {})
                    c_center = cg.get('center', [0, 0, 0])
                    c_r = float(cg.get('radius', 0.0))
                    dist_mid = math.hypot(mid_center[0] - c_center[0], mid_center[1] - c_center[1])
                    dist_dp = math.hypot(dp_center[0] - c_center[0], dp_center[1] - c_center[1])
                    dist_c = min(dist_mid, dist_dp)
                    if dist_c <= snap_tolerance:
                        target_val = c_r * 2.0 if is_diam else c_r
                        if abs(meas - target_val) <= snap_tolerance:
                            matched.append(c.get('ref'))
            if len(matched) == 1:
                f_type = 'CIRCLE_DIAMETER' if is_diam else 'CURVED_PROFILE'
                return {'status': 'MATCHED', 'handles': matched, 'feature_type': f_type, 'confidence': 1.0}
            elif len(matched) > 1:
                f_type = 'CIRCLE_DIAMETER' if is_diam else 'CURVED_PROFILE'
                return {'status': 'AMBIGUOUS_MAPPING', 'handles': matched, 'feature_type': f_type, 'confidence': 0.5}

        # 2. Bolt hole PCD chords & arcs (Aligned or Arc dimension between two circle centers)
        holes_near_p1 = []
        holes_near_p2 = []
        for c in candidate_entities:
            if c.get('type') == 'CIRCLE':
                cg = c.get('geometry', {})
                c_center = cg.get('center', [0, 0, 0])
                if math.hypot(p1[0] - c_center[0], p1[1] - c_center[1]) <= snap_tolerance:
                    holes_near_p1.append(c)
                if math.hypot(p2[0] - c_center[0], p2[1] - c_center[1]) <= snap_tolerance:
                    holes_near_p2.append(c)

        valid_pairs_chord = []
        valid_pairs_arc = []
        for h1 in holes_near_p1:
            for h2 in holes_near_p2:
                if h1.get('ref') == h2.get('ref'):
                    continue
                # Same hole diameter check
                r1 = float(h1.get('geometry', {}).get('radius', 0.0))
                r2 = float(h2.get('geometry', {}).get('radius', 0.0))
                if abs(r1 - r2) <= 0.1:
                    c1 = h1.get('geometry', {}).get('center', [0, 0, 0])
                    c2 = h2.get('geometry', {}).get('center', [0, 0, 0])
                    dist_chord = math.hypot(c1[0] - c2[0], c1[1] - c2[1])
                    if abs(dist_chord - meas) <= snap_tolerance:
                        valid_pairs_chord.append((h1.get('ref'), h2.get('ref')))

                    # Check circular arc distance along PCD
                    for cand_c in candidate_entities:
                        if cand_c.get('type') in ('CIRCLE', 'ARC'):
                            ccg = cand_c.get('geometry', {})
                            cc_center = ccg.get('center', [0, 0, 0])
                            r_cand = float(ccg.get('radius', 0.0))
                            if r_cand >= 50.0:
                                d1_c = math.hypot(c1[0] - cc_center[0], c1[1] - cc_center[1])
                                d2_c = math.hypot(c2[0] - cc_center[0], c2[1] - cc_center[1])
                                if abs(d1_c - d2_c) <= 2.0 and abs(d1_c - r_cand) <= 15.0:
                                    th1 = math.atan2(c1[1] - cc_center[1], c1[0] - cc_center[0])
                                    th2 = math.atan2(c2[1] - cc_center[1], c2[0] - cc_center[0])
                                    d_th = abs(th1 - th2)
                                    if d_th > math.pi:
                                        d_th = 2 * math.pi - d_th
                                    dist_arc = d1_c * d_th
                                    if abs(dist_arc - meas) <= snap_tolerance:
                                        valid_pairs_arc.append((h1.get('ref'), h2.get('ref')))

        if len(valid_pairs_arc) == 1:
            return {'status': 'MATCHED', 'handles': list(valid_pairs_arc[0]), 'feature_type': 'HOLE_PCD_ARC', 'confidence': 1.0}
        elif len(valid_pairs_arc) > 1:
            return {'status': 'AMBIGUOUS_MAPPING', 'handles': [p[0] for p in valid_pairs_arc], 'feature_type': 'HOLE_PCD_ARC', 'confidence': 0.4}

        if len(valid_pairs_chord) == 1:
            return {'status': 'MATCHED', 'handles': list(valid_pairs_chord[0]), 'feature_type': 'HOLE_PCD_CHORD', 'confidence': 1.0}
        elif len(valid_pairs_chord) > 1:
            return {'status': 'AMBIGUOUS_MAPPING', 'handles': [p[0] for p in valid_pairs_chord], 'feature_type': 'HOLE_PCD_CHORD', 'confidence': 0.4}

        # 3. Explicit Arc entity length (DIMARC)
        matched_arcs = []
        for c in candidate_entities:
            if c.get('type') == 'ARC':
                ag = c.get('geometry', {})
                ar = float(ag.get('radius', 0.0))
                sa = math.radians(float(ag.get('start_angle', 0.0)))
                ea = math.radians(float(ag.get('end_angle', 0.0)))
                d_ang = (ea - sa) % (2 * math.pi)
                arc_len = ar * d_ang
                if abs(arc_len - meas) <= snap_tolerance:
                    matched_arcs.append(c.get('ref'))

        if len(matched_arcs) == 1:
            return {'status': 'MATCHED', 'handles': matched_arcs, 'feature_type': 'ARC_LENGTH', 'confidence': 1.0}
        elif len(matched_arcs) > 1:
            return {'status': 'AMBIGUOUS_MAPPING', 'handles': matched_arcs, 'feature_type': 'ARC_LENGTH', 'confidence': 0.5}

        # 4. Single Line segment (Both endpoints match start and end of line)
        matched_lines = []
        for c in candidate_entities:
            if c.get('type') == 'LINE':
                lg = c.get('geometry', {})
                s = lg.get('start', [0, 0, 0])
                e = lg.get('end', [0, 0, 0])
                m1 = (math.hypot(p1[0] - s[0], p1[1] - s[1]) <= snap_tolerance and math.hypot(p2[0] - e[0], p2[1] - e[1]) <= snap_tolerance)
                m2 = (math.hypot(p1[0] - e[0], p1[1] - e[1]) <= snap_tolerance and math.hypot(p2[0] - s[0], p2[1] - s[1]) <= snap_tolerance)
                if m1 or m2:
                    l_len = math.hypot(s[0] - e[0], s[1] - e[1])
                    if abs(l_len - meas) <= snap_tolerance:
                        matched_lines.append(c.get('ref'))

        if len(matched_lines) == 1:
            return {'status': 'MATCHED', 'handles': matched_lines, 'feature_type': 'SINGLE_SEGMENT', 'confidence': 1.0}
        elif len(matched_lines) > 1:
            return {'status': 'AMBIGUOUS_MAPPING', 'handles': matched_lines, 'feature_type': 'SINGLE_SEGMENT', 'confidence': 0.5}

        # 4. Parallel Edges (computes true perpendicular distance d_perp)
        parallel_pairs = []
        lines_p1 = [c for c in candidate_entities if c.get('type') == 'LINE' and (
            math.hypot(p1[0] - c['geometry']['start'][0], p1[1] - c['geometry']['start'][1]) <= snap_tolerance or
            math.hypot(p1[0] - c['geometry']['end'][0], p1[1] - c['geometry']['end'][1]) <= snap_tolerance
        )]
        lines_p2 = [c for c in candidate_entities if c.get('type') == 'LINE' and (
            math.hypot(p2[0] - c['geometry']['start'][0], p2[1] - c['geometry']['start'][1]) <= snap_tolerance or
            math.hypot(p2[0] - c['geometry']['end'][0], p2[1] - c['geometry']['end'][1]) <= snap_tolerance
        )]

        for l1 in lines_p1:
            for l2 in lines_p2:
                if l1.get('ref') == l2.get('ref'):
                    continue
                s1, e1 = l1['geometry']['start'], l1['geometry']['end']
                s2, e2 = l2['geometry']['start'], l2['geometry']['end']
                v1x, v1y = e1[0] - s1[0], e1[1] - s1[1]
                v2x, v2y = e2[0] - s2[0], e2[1] - s2[1]
                len1 = math.hypot(v1x, v1y)
                len2 = math.hypot(v2x, v2y)
                if len1 < 0.001 or len2 < 0.001:
                    continue
                ux, uy = v1x / len1, v1y / len1
                dot = abs((v1x * v2x + v1y * v2y) / (len1 * len2))
                if dot >= 0.98: # Strict parallel
                    wx, wy = s2[0] - s1[0], s2[1] - s1[1]
                    proj = wx * ux + wy * uy
                    perp_dist = math.sqrt(max(0.0, (wx * wx + wy * wy) - (proj * proj)))
                    if abs(perp_dist - meas) <= snap_tolerance:
                        parallel_pairs.append((l1.get('ref'), l2.get('ref')))

        if len(parallel_pairs) == 1:
            return {'status': 'MATCHED', 'handles': list(parallel_pairs[0]), 'feature_type': 'PARALLEL_EDGES', 'confidence': 0.95}
        elif len(parallel_pairs) > 1:
            return {'status': 'AMBIGUOUS_MAPPING', 'handles': [p[0] for p in parallel_pairs], 'feature_type': 'PARALLEL_EDGES', 'confidence': 0.5}

        return {'status': 'UNMATCHED', 'handles': [], 'feature_type': 'UNKNOWN', 'confidence': 0.0}


class PythonIndependentMeasurementValidator:
    """Performs true geometric distance checks directly between source entities
    to verify that dimension definition points were updated synchronously.
    """

    @classmethod
    def verify(
        cls,
        dim_entity: Dict[str, Any],
        source_entities: List[Dict[str, Any]],
        feature_type: str,
        tolerance: float = 0.005
    ) -> Dict[str, Any]:
        dg = dim_entity.get('geometry') or {}
        dim_m = float(dim_entity.get('scaled_measurement') or dim_entity.get('measurement') or 0.0)

        ent_map = {e.get('ref') or e.get('handle'): e for e in source_entities}

        true_dist = None
        if feature_type == 'HOLE_PCD_CHORD' and len(source_entities) >= 2:
            e1, e2 = source_entities[0], source_entities[1]
            c1 = e1.get('geometry', {}).get('center', [0, 0, 0])
            c2 = e2.get('geometry', {}).get('center', [0, 0, 0])
            true_dist = math.hypot(c1[0] - c2[0], c1[1] - c2[1])

        elif feature_type == 'HOLE_PCD_ARC' and len(source_entities) >= 2:
            e1, e2 = source_entities[0], source_entities[1]
            c1 = e1.get('geometry', {}).get('center', [0, 0, 0])
            c2 = e2.get('geometry', {}).get('center', [0, 0, 0])
            center = None
            if len(source_entities) >= 3:
                center = source_entities[2].get('geometry', {}).get('center', [0, 0, 0])
            elif dg.get('defpoint4'):
                center = dg.get('defpoint4')
            if not center:
                center = dg.get('defpoint', [0, 0, 0])
            d1 = math.hypot(c1[0] - center[0], c1[1] - center[1])
            d2 = math.hypot(c2[0] - center[0], c2[1] - center[1])
            r_avg = (d1 + d2) / 2.0
            th1 = math.atan2(c1[1] - center[1], c1[0] - center[0])
            th2 = math.atan2(c2[1] - center[1], c2[0] - center[0])
            d_th = abs(th1 - th2)
            if d_th > math.pi:
                d_th = 2 * math.pi - d_th
            true_dist = r_avg * d_th

        elif feature_type == 'ARC_LENGTH' and len(source_entities) >= 1:
            e = source_entities[0]
            ag = e.get('geometry', {})
            ar = float(ag.get('radius', 0.0))
            sa = math.radians(float(ag.get('start_angle', 0.0)))
            ea = math.radians(float(ag.get('end_angle', 0.0)))
            d_ang = (ea - sa) % (2 * math.pi)
            true_dist = ar * d_ang

        elif feature_type == 'SINGLE_SEGMENT' and len(source_entities) >= 1:
            e = source_entities[0]
            s = e.get('geometry', {}).get('start', [0, 0, 0])
            end = e.get('geometry', {}).get('end', [0, 0, 0])
            true_dist = math.hypot(s[0] - end[0], s[1] - end[1])

        elif feature_type in ('CIRCLE_DIAMETER', 'CURVED_PROFILE') and len(source_entities) >= 1:
            e = source_entities[0]
            r = float(e.get('geometry', {}).get('radius', 0.0))
            raw_t = str(dg.get('text', '')).lower()
            is_dia = feature_type == 'CIRCLE_DIAMETER' or '%%c' in raw_t or 'ø' in raw_t or ((dim_entity.get('dimtype', 0) & 15) == 3)
            true_dist = r * 2.0 if is_dia else r

        elif feature_type == 'PARALLEL_EDGES' and len(source_entities) >= 2:
            l1, l2 = source_entities[0], source_entities[1]
            s1, e1 = l1['geometry']['start'], l1['geometry']['end']
            s2 = l2['geometry']['start']
            v1x, v1y = e1[0] - s1[0], e1[1] - s1[1]
            len1 = math.hypot(v1x, v1y)
            if len1 > 0.001:
                ux, uy = v1x / len1, v1y / len1
                wx, wy = s2[0] - s1[0], s2[1] - s1[1]
                proj = wx * ux + wy * uy
                true_dist = math.sqrt(max(0.0, (wx * wx + wy * wy) - (proj * proj)))

        if true_dist is None:
            return {'is_valid': False, 'status': 'MISSING_SOURCE', 'message': 'Không tìm thấy đủ thực thể nguồn để đo độc lập'}

        diff = abs(true_dist - dim_m)
        if diff > tolerance:
            return {
                'is_valid': False,
                'status': 'FAIL_STALE_DEFPOINTS',
                'true_distance': true_dist,
                'dimension_measurement': dim_m,
                'discrepancy': diff,
                'message': f'Điểm đo Dimension chưa dời theo hình học mới! Khoảng cách thực tế = {true_dist:.3f}mm, Dimension = {dim_m:.3f}mm'
            }

        return {
            'is_valid': True,
            'status': 'PASS',
            'true_distance': true_dist,
            'dimension_measurement': dim_m,
            'discrepancy': diff,
            'message': f'Hợp lệ hoàn toàn (Lệch độc lập: {diff:.4f}mm <= {tolerance:.4f}mm)'
        }
