"""Check projection and independent replay without loading the solver."""

import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_profile_recipe_segments import (build_profile_recipe_segments, solve_profile_recipe_segments,
                                           verify_profile_segment_witness)
from exact_saturated_shared_capacity import saturated_joint_profile_selectors
from scheduler import HOUR, MIN


REGIONS = (('CP-A',), ('CP-A',))


def select(data, threshold):
    profile, = saturated_joint_profile_selectors(data, threshold=threshold, regions=REGIONS)['profiles']
    return profile


def flowshop_fixture():
    data = data_for([('L1', 'R1', 'CP-A', 60), ('L2', 'R1', 'CP-A', 60)],
                    fixed=[(0, 'R0', BEFORE, AFTER, False)])
    data['recipes'].append({'recipe': 'R2', 'cards': ['R2-card']})
    for route in data['flows'].values():
        route.append(['CP2', 'R2', 45])
    return data


class ProfileRecipeSegmentTests(unittest.TestCase):
    def test_real_type_count_and_forced_pure_load_plus_setup(self):
        data = flowshop_fixture()
        result = solve_profile_recipe_segments(data, threshold=2, regions=REGIONS, selector=select(data, 2), build_only=True)
        self.assertEqual(result['status'], 'SOURCE_DOMAIN_BUILT')
        self.assertEqual(result['machineCountByType'], {'CP-A': 1})
        self.assertEqual([row['minimum_length'] for row in result['segments']], [240*MIN, 210*MIN])
        self.assertEqual(result['johnsonCohorts'], 1)
        self.assertEqual(result['spans'][0]['route_span_ms'], 165*MIN)
        self.assertEqual(result['spans'][0]['minimum_length'], 285*MIN)
        self.assertNotIn('monthlyChangeoversLowerBound', result)
        points = [[5*MIN, 245*MIN], [245*MIN, 455*MIN]]
        witness = result | {'segmentEndpoints': points}
        self.assertTrue(verify_profile_segment_witness(data, witness)['feasibleInSegmentRelaxation'])
        with self.assertRaisesRegex(ValueError, 'real type device count'):
            verify_profile_segment_witness(data, witness | {'segmentEndpoints': [points[0], [200*MIN, 410*MIN]]})

    def test_held_old_recipe_keeps_only_one_device_until_a_forced_job_can_finish(self):
        data = data_for([('old1', 'R1', 'CP-A', 120), ('old2', 'R1', 'CP-A', 120), ('new', 'R2', 'CP-A', 30)],
                        machine_types=('CP-A', 'CP-A'),
                        fixed=[(0, 'R1', BEFORE, AFTER, False), (1, 'R1', BEFORE, AFTER, False)])
        data['lots'][0][4] = '2026-09-01T06:00:00+08:00'
        data['lots'][1][4] = '2026-09-01T07:00:00+08:00'
        result = build_profile_recipe_segments(data, threshold=1, regions=REGIONS, selector=select(data, 1))
        held, novel = result['segments']
        self.assertEqual(result['machineCountByType'], {'CP-A': 2})
        self.assertTrue(held['carried'])
        self.assertEqual(held['forced_operations'], 2)
        self.assertEqual(held['minimum_start'], 0)
        self.assertEqual(held['minimum_end'], 9*HOUR)
        self.assertFalse(novel['carried'])
        self.assertEqual(novel['minimum_length'], 150*MIN)

    def test_physical_owner_can_hold_recipe_through_fixed_and_movable_unavailability(self):
        data = flowshop_fixture()
        data['downtime'] = [{'eqp': 'M0', 'start': '2026-09-01T01:00:00+08:00',
                             'end': '2026-09-01T01:30:00+08:00'}]
        data['borrow'] = [{'eqp': 'M0', 'start': '2026-09-01T01:30:00+08:00', 'hours': 0.5}]
        selector = select(data, 2)
        quantum = MIN
        report = build_profile_recipe_segments(data, threshold=2, regions=REGIONS, selector=selector,
                                               quantum_ms=quantum, physical_owners=True)
        self.assertEqual(report['ownerCandidates'], [['M0'], ['M0']])
        calendar = report['deviceCalendar']['M0']
        self.assertEqual(calendar['fixed'], [(0, 5), (60, 90)])
        self.assertEqual(calendar['movable'], [(90, 211, 29)])
        self.assertEqual(calendar['availableMonthTicks'], 1375)
        # A hull may include reservations, but its open time must still pay for setup and pure work.
        assignment = {'segmentOwners': ['M0', 'M0']}
        invalid = report | assignment | {'segmentEndpoints': [[5, 275], [275, 485]]}
        with self.assertRaisesRegex(ValueError, 'insufficient open calendar capacity'):
            verify_profile_segment_witness(data, invalid)
        valid = report | assignment | {'segmentEndpoints': [[5, 304], [304, 514]]}
        self.assertEqual(verify_profile_segment_witness(data, valid)['checkedPhysicalOwners'], 1)
        result = solve_profile_recipe_segments(data, threshold=2, regions=REGIONS, selector=selector,
                                               quantum_ms=quantum, physical_owners=True, wall_seconds=5)
        self.assertEqual(result['status'], 'FEASIBLE_SEGMENT_RELAXATION')
        self.assertEqual(result['segmentWitnessReplay'], verify_profile_segment_witness(data, result))

    def test_coupled_work_includes_work_that_can_choose_either_segment(self):
        data = data_for([('first', 'R1', 'CP-A', 90), ('second', 'R1', 'CP-B', 60),
                         ('shared', 'R1', 'CP-A/CP-B', 77)], machine_types=('CP-A', 'CP-B'),
                        fixed=[(0, 'R0', BEFORE, AFTER, False), (1, 'R0', BEFORE, AFTER, False)])
        settings = dict(threshold=2, regions=REGIONS, selector=select(data, 2), quantum_ms=11*MIN)
        before = build_profile_recipe_segments(data, **settings)
        after = build_profile_recipe_segments(data, **settings, coupled_work=True)
        fixed = {'segmentEndpoints': [[1, 20], [1, 17]]}
        self.assertTrue(verify_profile_segment_witness(data, before | fixed)['feasibleInSegmentRelaxation'])
        shared, = [row for row in after['coupledWork'] if len(row['segments']) == 2]
        self.assertEqual(shared, {'segments': [0, 1], 'pureWorkMs': 227*MIN, 'minimumTicks': 41})
        with self.assertRaisesRegex(ValueError, 'combined workload'):
            verify_profile_segment_witness(data, after | fixed)
        solved = solve_profile_recipe_segments(data, **settings, coupled_work=True, wall_seconds=5)
        self.assertEqual(solved['status'], 'FEASIBLE_SEGMENT_RELAXATION')
        self.assertEqual(verify_profile_segment_witness(data, solved)['checkedCoupledWorkRows'], 3)

    def test_flooring_both_endpoints_keeps_touching_intervals_feasible(self):
        data = flowshop_fixture()
        quantum = 11*MIN
        result = build_profile_recipe_segments(data, threshold=2, regions=REGIONS, selector=select(data, 2),
                                                quantum_ms=quantum)
        coordinates = [[a*MIN//quantum, b*MIN//quantum] for a, b in ((5, 245), (245, 455))]
        witness = result | {'segmentEndpoints': coordinates}
        self.assertTrue(verify_profile_segment_witness(data, witness)['feasibleInSegmentRelaxation'])


if __name__ == '__main__':
    unittest.main()
