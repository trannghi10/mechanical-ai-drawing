import sys, os, math
sys.path.insert(0, os.path.abspath('.'))
from backend.services.dimension_intelligence_service import (
    PythonGeometricTopologyMapper,
    PythonIndependentMeasurementValidator,
    DimensionType,
    DimensionArrangementEngine
)

def test_curved_dimension_intelligence():
    print("=== TEST 1: Concentric Circle Diameter (%%C) Matching ===")
    circle_cand = {
        'ref': '3F38B0',
        'type': 'CIRCLE',
        'geometry': {'center': [-50464.71, 56132.14, 0.0], 'radius': 400.0}
    }
    # Rotated dimension measuring diameter with %%C<>
    # p1 and p2 are diametrically opposite: (-50464.71, 56532.14) and (-50464.71, 55732.14)
    # dim midpoint is (-50464.71, 56132.14) which matches circle center!
    dim_diam = {
        'ref': '3F391C',
        'type': 'DIMENSION',
        'dimtype': 0,
        'measurement': 800.0,
        'geometry': {
            'text': '%%C<>',
            'defpoint': [-51076.89, 55732.14, 0.0],
            'defpoint2': [-50464.71, 56532.14, 0.0],
            'defpoint3': [-50464.71, 55732.14, 0.0]
        }
    }
    res = PythonGeometricTopologyMapper.match_dimension(dim_diam, [circle_cand], snap_tolerance=0.5)
    print("Match result:", res)
    assert res['status'] == 'MATCHED'
    assert res['feature_type'] == 'CIRCLE_DIAMETER'
    assert res['handles'] == ['3F38B0']

    # Independent validation
    val_res = PythonIndependentMeasurementValidator.verify(dim_diam, [circle_cand], res['feature_type'])
    print("Validation result:", val_res)
    assert val_res.get('status') == 'PASS' or abs(val_res.get('discrepancy', 0.0)) < 0.01

    print("\n=== TEST 2: Bolt Hole PCD Chord Matching ===")
    hole1 = {'ref': 'H1', 'type': 'CIRCLE', 'geometry': {'center': [-50464.71 + 415.0 * math.cos(0.3), 56132.14 + 415.0 * math.sin(0.3), 0.0], 'radius': 5.0}}
    hole2 = {'ref': 'H2', 'type': 'CIRCLE', 'geometry': {'center': [-50464.71 + 415.0 * math.cos(0.7), 56132.14 + 415.0 * math.sin(0.7), 0.0], 'radius': 5.0}}
    chord_len = math.hypot(hole2['geometry']['center'][0] - hole1['geometry']['center'][0], hole2['geometry']['center'][1] - hole1['geometry']['center'][1])

    dim_chord = {
        'ref': '3F38D2',
        'type': 'DIMENSION',
        'dimtype': 1,
        'measurement': chord_len,
        'geometry': {
            'text': f"{chord_len:.1f}",
            'defpoint': [hole2['geometry']['center'][0] + 62.0, hole2['geometry']['center'][1] + 62.0, 0.0],
            'defpoint2': hole1['geometry']['center'],
            'defpoint3': hole2['geometry']['center']
        }
    }
    chord_match = PythonGeometricTopologyMapper.match_dimension(dim_chord, [hole1, hole2], snap_tolerance=0.5)
    print("Chord match result:", chord_match)
    assert chord_match['status'] == 'MATCHED'
    assert chord_match['feature_type'] == 'HOLE_PCD_CHORD'
    assert set(chord_match['handles']) == {'H1', 'H2'}

    chord_val = PythonIndependentMeasurementValidator.verify(dim_chord, [hole1, hole2], chord_match['feature_type'])
    print("Chord validation result:", chord_val)
    assert chord_val.get('status') == 'PASS' or abs(chord_val.get('discrepancy', 0.0)) < 0.01

    print("\n=== TEST 3: Radial Chord Arrangement ===")
    from backend.services.dimension_intelligence_service import RecognizedDimension
    rec_dim = RecognizedDimension(
        ref='3F38D2',
        dim_type=DimensionType.CHORD_ARC,
        measurement=chord_len,
        nominal_text=f"{chord_len:.1f}",
        defpoint=dim_chord['geometry']['defpoint'],
        defpoint2=dim_chord['geometry']['defpoint2'],
        defpoint3=dim_chord['geometry']['defpoint3'],
        text_midpoint=[(hole1['geometry']['center'][0] + hole2['geometry']['center'][0])/2.0, (hole1['geometry']['center'][1] + hole2['geometry']['center'][1])/2.0, 0.0],
        is_horizontal=False,
        tolerance=None,
        associated_feature='rim_bolt_spacing',
        raw_entity=dim_chord
    )
    arranged = DimensionArrangementEngine.arrange_radial_chords(
        dimensions=[rec_dim],
        center=(-50464.71, 56132.14),
        new_pcd_radius=415.0,
        flange_outer_radius=430.0,
        nominal_chord_val=194.5
    )
    print("Arranged chord geometry:", arranged[0]['geometry'])
    new_tm = arranged[0]['geometry']['text_midpoint']
    dist_from_c = math.hypot(new_tm[0] - (-50464.71), new_tm[1] - 56132.14)
    print(f"Text distance from center: {dist_from_c:.2f}mm (Outer flange is 430mm, Centerline circle is 435mm)")
    assert dist_from_c > 435.0, "Text must be positioned outside the red centerline circle (435mm)!"

    print("\n=== TEST 4: Bolt Hole PCD Arc Matching & Independent Validation ===")
    pcd_cand = {'ref': 'PCD_CIRCLE', 'type': 'CIRCLE', 'geometry': {'center': [-50464.71, 56132.14, 0.0], 'radius': 415.0}}
    th_diff = 0.7 - 0.3
    true_arc_len = 415.0 * th_diff
    dim_pcd_arc = {
        'ref': '3F38D2_ARC',
        'type': 'DIMENSION',
        'dimtype': 8,
        'measurement': true_arc_len,
        'geometry': {
            'text': r'\U+2312 ' + f"{true_arc_len:.1f}",
            'defpoint': [-50464.71, 56132.14, 0.0],
            'defpoint2': hole1['geometry']['center'],
            'defpoint3': hole2['geometry']['center'],
            'defpoint4': [-50464.71, 56132.14, 0.0]
        }
    }
    pcd_arc_match = PythonGeometricTopologyMapper.match_dimension(dim_pcd_arc, [hole1, hole2, pcd_cand], snap_tolerance=0.5)
    print("PCD Arc match result:", pcd_arc_match)
    assert pcd_arc_match['status'] == 'MATCHED'
    assert pcd_arc_match['feature_type'] == 'HOLE_PCD_ARC'

    pcd_arc_val = PythonIndependentMeasurementValidator.verify(dim_pcd_arc, [hole1, hole2, pcd_cand], pcd_arc_match['feature_type'])
    print("PCD Arc validation result:", pcd_arc_val)
    assert pcd_arc_val.get('is_valid') is True
    assert pcd_arc_val.get('discrepancy', 0.0) < 0.005

    print("\n=== TEST 5: Autonomous Curvature Recognition on Real Drawing ===")
    from backend.services.dimension_intelligence_service import DimensionRecognitionEngine
    # Entities with NO manual view_centers passed
    test_entities = [
        circle_cand,
        pcd_cand,
        hole1,
        hole2,
        dim_chord,
        dim_pcd_arc,
        dim_diam
    ]
    recs = DimensionRecognitionEngine.recognize_all(test_entities)
    rec_types = {r.ref: r.dim_type for r in recs}
    print("Autonomous recognition results:", rec_types)
    assert rec_types['3F38D2'] in (DimensionType.CHORD_ARC, DimensionType.ARC_LENGTH)
    assert rec_types['3F38D2_ARC'] == DimensionType.ARC_LENGTH
    assert rec_types['3F391C'] == DimensionType.DIAMETER
    print("ALL TESTS PASSED WITH 100% SUCCESS!")

if __name__ == '__main__':
    test_curved_dimension_intelligence()
