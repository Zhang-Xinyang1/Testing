"""Check the common MILP matrix and replay without importing a native solver."""

import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_profile_device_milp import (
    _IntegerMatrix, build_profile_device_matrix, replay_profile_device_infeasibility,
    replay_profile_device_witness, solve_profile_device_milp,
)
from exact_saturated_shared_capacity import saturated_joint_profile_selectors
from scheduler import MIN


REGIONS = (('CP-A',), ('CP-A',))


def selector(data, threshold):
    selected, = saturated_joint_profile_selectors(data, threshold=threshold, regions=REGIONS)['profiles']
    return selected


class ProfileDeviceMilpTests(unittest.TestCase):
    def test_two_backends_build_the_same_matrix_without_native_search(self):
        data = data_for([('L1', 'R1', 'CP-A', 80)], fixed=[(0, 'R0', BEFORE, AFTER, False)])
        kwargs = dict(threshold=1, regions=REGIONS, selector=selector(data, 1))
        reports = [solve_profile_device_milp(data, engine=engine, build_only=True, **kwargs)
                   for engine in ('SCIP', 'CBC')]
        self.assertEqual(reports[0]['matrixSha256'], reports[1]['matrixSha256'])
        self.assertTrue(all(row['status'] == 'MATRIX_BUILT' for row in reports))
        self.assertEqual(reports[0]['constraintsByKind']['device-month-capacity'], 1)
        witness = reports[0] | {'nonzeroIntegerVariables': [[0, 1], [1, 1]]}
        self.assertTrue(replay_profile_device_witness(data, witness)['integerFeasibleInRelaxation'])
        with self.assertRaisesRegex(ValueError, 'integer row'):
            replay_profile_device_witness(data, witness | {'nonzeroIntegerVariables': [[0, 1]]})
        with self.assertRaisesRegex(ValueError, 'source matrix'):
            replay_profile_device_witness(data, witness | {'matrixSha256': '0'*64})

    def test_two_mandatory_novel_stages_produce_a_johnson_span_and_original_windows(self):
        data = data_for([('L1', 'R1', 'CP-A', 60), ('L2', 'R1', 'CP-A', 60)],
                        machine_types=('CP-A', 'CP-A'),
                        fixed=[(0, 'R0', BEFORE, AFTER, False), (1, 'R0', BEFORE, AFTER, False)])
        data['meta']['days'] = 2
        data['recipes'].append({'recipe': 'R2', 'cards': ['R2-card']})
        for route in data['flows'].values():
            route.append(['CP2', 'R2', 45])
        _, report = build_profile_device_matrix(data, threshold=2, regions=REGIONS, selector=selector(data, 2),
                                                johnson=True, window_days=1)
        self.assertEqual(report['johnsonCohorts'], 1)
        self.assertEqual(report['largestJohnsonSpanMs'], 165*MIN)
        self.assertEqual(report['constraintsByKind']['johnson-span'], 1)
        self.assertEqual(report['calendarWindows'], 2)

    def test_integer_baseline_scaling_never_rounds_a_constraint_outwards(self):
        model = _IntegerMatrix()
        var = model.variable(20, 'test')
        model.add([(var, 30)], 'lower', lower=58)
        model.add([(var, 60)], 'upper', upper=121)
        self.assertEqual(model.rows[0].lower, model.rows[1].upper)
        self.assertTrue(model.verify([[var, 2]])['integerFeasibleInRelaxation'])
        with self.assertRaisesRegex(ValueError, 'integer row'):
            model.verify([[var, 3]])

    def test_float_candidate_is_bound_to_the_same_matrix_for_integer_replay(self):
        data = data_for([('L1', 'R1', 'CP-A', 80)], fixed=[(0, 'R0', BEFORE, AFTER, False)])
        kwargs = dict(threshold=1, regions=REGIONS, selector=selector(data, 1))
        report = solve_profile_device_milp(data, engine='SCIP', build_only=True, **kwargs)
        with self.assertRaisesRegex(ValueError, 'infeasibility candidate'):
            replay_profile_device_infeasibility(data, report, build_only=True)
        candidate = report | {'status': 'INFEASIBLE_REPLAY_REQUIRED', 'nativeStatus': 'INFEASIBLE'}
        rebuilt = replay_profile_device_infeasibility(data, candidate, build_only=True)
        self.assertEqual(rebuilt['engine'], 'CP-SAT')
        self.assertEqual(rebuilt['matrixSha256'], report['matrixSha256'])
        self.assertNotIn('profileExcluded', rebuilt)

    def test_typed_card_lower_bound_uses_only_work_beyond_the_device_component(self):
        data = data_for([('L1', 'R1', 'CP-A', 100)], fixed=[(0, 'R0', BEFORE, AFTER, False)])
        data['pm'] = [dict(eqp='M0', early='2026-09-01', due='2026-09-01', over='2026-09-01',
                           hours=18.25, start='2026-09-01T05:45:00+08:00')]
        matrix, report = build_profile_device_matrix(data, threshold=1, regions=REGIONS, selector=selector(data, 1),
                                                      typed_card_cover=True)
        self.assertEqual(report['typedCardMountLowerMs'], {'CP-A': 120*MIN})
        self.assertEqual(report['residualCardVariables'], 1)
        self.assertTrue(matrix.verify([[0, 1], [1, 1]])['integerFeasibleInRelaxation'])
        with self.assertRaisesRegex(ValueError, 'device-month-capacity'):
            matrix.verify([[0, 1], [1, 1], [2, 1]])


if __name__ == '__main__':
    unittest.main()
