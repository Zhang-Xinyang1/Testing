"""Verify a frozen fixed-WIP lot can return as a complete target route."""

from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from exact_wip_projection import build_projection_template, compare_projection_inputs
from input_rules import row_key
from test_exact_scheduler import START, data_for, ortools


class ProjectionDomainTest(unittest.TestCase):
    def test_requires_earlier_common_target_releases_and_unchanged_metadata(self):
        donor = {'lots': [['A', 'A', 'A', 1, START], ['B', 'B', 'A', 1, START]],
                 'wip': [{'lotId': 'B'}], 'meta': {'days': 10}}
        target = deepcopy(donor)
        target['wip'] = []
        target['lots'][1][4] = '2026-09-04'
        result = compare_projection_inputs(donor, target, {'seed': 1}, {'seed': 2})
        self.assertEqual(result.missing_keys, (row_key(1),))
        self.assertEqual(result.common_releases.equal, 1)
        target['lots'][0][4] = '2026-09-03'
        with self.assertRaisesRegex(ValueError, 'later time'):
            compare_projection_inputs(donor, target, {}, {})
        target['lots'][0][4] = '2026-08-31'
        self.assertEqual(compare_projection_inputs(donor, target, {}, {}).common_releases.donor_later, 1)
        target['lots'][1][3] = 2
        with self.assertRaisesRegex(ValueError, 'outside release'):
            compare_projection_inputs(donor, target, {}, {})


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class WipReplayTest(unittest.TestCase):
    def test_append_repeated_bakes_and_recompute_cp_preparation(self):
        from diagnostics import inspect_run
        from exact_scheduler import solve_exact
        from scheduler import MIN

        route = [['CP1', 'R', 5], ['BAKE', '210C24H', 24],
                 ['CP2', 'S', 5], ['BAKE', '210C24H', 24]]
        target_data = data_for({'A': route, 'B': deepcopy(route)}, [('A', 1, START), ('B', 1, START)], wip=[])
        target_data['meta']['days'] = 10
        donor_data = deepcopy(target_data)
        donor_data['wip'] = [dict(lotId='B', eqp='CP-A', step='CP1', recipe='R', card='C1', start=START,
                                  end='2026-09-01 00:05:00', pureStart=START,
                                  pureEnd='2026-09-01 00:05:00', timePerWafer=5)]
        donor = solve_exact(donor_data, wall_seconds=10)['schedule']
        target = solve_exact(target_data, wall_seconds=10)['schedule']
        scope = compare_projection_inputs(donor_data, target_data, {}, {})
        template, report = build_projection_template(donor, target, scope)
        self.assertEqual([report[key] for key in ('commonLots', 'appendedLots', 'appendedCpOperations',
                                                  'appendedSingleLotBakeBatches')], [1, 1, 2, 2])
        self.assertEqual(template['batches'][:2], donor['batches'])
        self.assertEqual(template['cpTasks'][:2], donor['cpTasks'])
        appended = template['batches'][2:]
        self.assertEqual([len(batch['lots']) for batch in appended], [1, 1])
        self.assertEqual(len({batch['id'] for batch in template['batches']}), 4)
        self.assertGreaterEqual(appended[0]['start'], report['donorScheduleTail'])
        solved = solve_exact(target_data, wall_seconds=10, hint=target, mode='fixed-order-calendar',
                             resource_order_template=template)
        self.assertTrue(solved['optimal'], solved['stages'])
        schedule = solved['schedule']
        findings, wafers = inspect_run({'input': target_data, 'result': schedule})
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)
        self.assertEqual(wafers, 2)
        self.assertEqual([item['lotKey'] for item in sorted(schedule['cpTasks'], key=lambda item: item['start'])],
                         [row_key(0), row_key(0), row_key(1), row_key(1)])
        resumed_cp1 = next(item for item in schedule['cpTasks'] if item['lotKey'] == row_key(1))
        self.assertEqual(resumed_cp1['fromRecipe'], 'S')
        self.assertEqual(resumed_cp1['recipePrepMs'], 120 * MIN)
        self.assertEqual([batch['lots'][0]['key'] for batch in schedule['batches']],
                         [row_key(0), row_key(0), row_key(1), row_key(1)])


if __name__ == '__main__':
    unittest.main()
