"""Complete partially retained routes and independently audit their replay."""

from copy import deepcopy
import json
import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    from diagnostics import inspect_run
    from exact_prefix_completion import build_prefix_completion_template, replay_prefix_completion
    from exact_prefix_solver import solve_prefix
    from exact_scheduler import solve_exact
    from scheduler import HOUR, MIN, parse_date
    from test_borrow_grace import fixture as grace_fixture


def _prefix(schedule, retained_operations):
    prefix = deepcopy(schedule)
    for lot in prefix['lots']:
        lot['routeTasks'] = lot['routeTasks'][:retained_operations.get(lot['key'], 0)]
    prefix['cpTasks'] = [row for row in prefix['cpTasks'] if row['opIndex'] < retained_operations.get(row['lotKey'], 0)]
    batch_ids = {task['batchId'] for lot in prefix['lots'] for task in lot['routeTasks'] if task['step'] == 'BAKE'}
    prefix['batches'] = [row for row in prefix['batches'] if row['id'] in batch_ids]
    return prefix


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class PrefixCompletionTest(unittest.TestCase):
    def replay(self, data, template, options=None):
        solved = replay_prefix_completion(data, json.loads(json.dumps(template, allow_nan=False)),
                                          wall_seconds=10, options=options)
        self.assertIsNotNone(solved['schedule'], solved['stages'])
        schedule = solved['schedule']
        findings, wafers = inspect_run({'input': data, 'result': schedule})
        self.assertFalse([finding for finding in findings if finding['code'].startswith('R')], findings)
        self.assertEqual(wafers, solved['rank'][0])
        return schedule

    def test_rebuilds_partial_lot_after_all_reservations_and_retains_actual_slots(self):
        route = [['CP1', 'R', 5], ['QTIME1', '7', 7], ['BAKE', '210C24H', 24],
                 ['CP2', 'S', 10], ['BAKE', '210C24H', 24], ['QTIME1', '14', 14]]
        data = data_for({'A': route}, [('A', 1, START)],
                        pm=[dict(eqp='O', early='2026-09-04', due='2026-09-04', over='2026-09-04', hours=2)],
                        borrow=[dict(eqp='CP-A', date='2026-09-05', hours=2)],
                        downtime=[dict(eqp='CP-A', start='2026-09-06 00:00:00', end='2026-09-06 02:00:00')])
        data['meta']['days'] = 12
        reference = solve_exact(data, wall_seconds=10)['schedule']
        key = reference['lots'][0]['key']
        prefix = _prefix(reference, {key: 3})
        template, report = build_prefix_completion_template(data, prefix, reference=reference)
        self.assertEqual(template['lots'][0]['routeTasks'][:3], prefix['lots'][0]['routeTasks'])
        self.assertEqual(report['appendFrontier'], parse_date('2026-09-06 02:00:00'))
        self.assertEqual([report[name] for name in ('appendedCpOperations', 'appendedBakeBatches',
                                                   'appendedQtimeOperations')], [1, 1, 1])
        added_cp = template['cpTasks'][1]
        self.assertEqual(added_cp['blockStart'], report['appendFrontier'])
        self.assertEqual(added_cp['start'] - added_cp['blockStart'], 150 * MIN)
        added_batch = template['batches'][1]
        self.assertEqual(added_batch['end'] - added_batch['release'], 2 * HOUR)
        self.assertEqual(added_batch['chamber'], reference['batches'][1]['chamber'])
        schedule = self.replay(data, template)
        self.assertEqual(schedule['pmRecords'], prefix['pmRecords'])
        self.assertEqual(schedule['borrows'], prefix['borrows'])
        self.assertEqual(schedule['lots'][0]['routeTasks'][1], prefix['lots'][0]['routeTasks'][1])
        self.assertEqual(schedule['cpTasks'][0]['blockStart'], prefix['cpTasks'][0]['blockStart'])
        self.assertEqual(schedule['batches'][0]['end'], prefix['batches'][0]['end'])

    def test_qtime_tail_starts_at_original_predecessor_and_works_without_reference(self):
        data = data_for({'A': [['CP1', 'R', 5], ['QTIME1', '7', 7], ['CP2', 'S', 5]]},
                        [('A', 1, START)], borrow=[dict(eqp='CP-A', date='2026-09-01', hours=1)])
        reference = solve_exact(data, wall_seconds=10)['schedule']
        key = reference['lots'][0]['key']
        prefix = _prefix(reference, {key: 1})
        template, report = build_prefix_completion_template(data, prefix)
        route = template['lots'][0]['routeTasks']
        self.assertEqual(route[1]['start'], route[0]['end'])
        self.assertLess(route[1]['start'], report['appendFrontier'])
        self.assertGreaterEqual(route[2]['blockStart'], report['appendFrontier'])
        self.assertEqual((route[2]['machine'], route[2]['card']), ('CP-A', 'C2'))
        self.replay(data, template)

    def test_rejects_holes_and_missing_appointment_records(self):
        data = data_for({'A': [['CP1', 'R', 5], ['CP2', 'S', 5]]}, [('A', 1, START)],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=1)])
        reference = solve_exact(data, wall_seconds=10)['schedule']
        broken = deepcopy(reference)
        broken['lots'][0]['routeTasks'].pop(0)
        with self.assertRaisesRegex(ValueError, 'original route prefix'):
            build_prefix_completion_template(data, broken)
        broken['borrows'].clear()
        with self.assertRaisesRegex(ValueError, 'every actual PM and borrowing decision'):
            build_prefix_completion_template(data, broken)

    def test_uses_real_prefix_shape_and_keeps_both_monthly_values(self):
        data = data_for({'A': [['CP1', 'R', 5], ['BAKE', '210C24H', 24]], 'B': [['CP1', 'S', 5]],
                         'C': [['CP1', 'R', 5], ['QTIME1', '7', 7]]},
                        [('A', 2, START), ('B', 1, START), ('C', 1, '2026-09-03 00:00:00')],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=1)])
        actual = solve_prefix(data, wall_seconds=10)
        self.assertEqual(actual['stage']['status'], 'OPTIMAL')
        self.assertEqual(actual['stage']['completedWafers'], 3)
        self.assertGreater(actual['stage']['monthlyChangeovers'], 0)
        self.assertIn('members', actual['prefix']['batches'][0])
        self.assertFalse(actual['prefix']['lots'][2]['routeTasks'])
        template, report = build_prefix_completion_template(data, actual)
        self.assertGreaterEqual(report['appendFrontier'], actual['cutoffMs'])
        self.assertEqual(report['continuedLots'], 1)
        solved = self.replay(data, template)
        self.assertEqual(solved['metrics']['completedWafers'], actual['stage']['completedWafers'])
        self.assertEqual(solved['metrics']['changeovers'], actual['stage']['monthlyChangeovers'])
        self.assertEqual(solved['batches'][0]['start'], actual['prefix']['batches'][0]['start'])
        self.assertEqual(solved['batches'][0]['end'], actual['prefix']['batches'][0]['end'])
        self.assertEqual(solved['borrows'], actual['prefix']['borrows'])

    def test_keeps_pinned_borrow_grace_on_an_actual_prefix(self):
        data = grace_fixture()
        options = dict(borrowTwoWaferGrace=True)
        actual = solve_prefix(data, options, wall_seconds=10)
        self.assertEqual(actual['stage']['completedWafers'], 22)
        self.assertIn('grace', actual['prefix']['borrows'][0])
        template, report = build_prefix_completion_template(data, actual, options=options)
        solved = self.replay(data, template, options=options)
        self.assertEqual(solved['borrows'][0]['grace'], actual['prefix']['borrows'][0]['grace'])
        self.assertEqual(solved['metrics']['completedWafers'], report['completedWafers'])

    def test_rebuilds_setup_from_last_actual_fixed_wip_state(self):
        wip_end = '2026-09-01 00:24:00'
        data = data_for({'A': [['CP1', 'R', 5]], 'B': [['CP1', 'S', 24]]},
                        [('A', 1, '2026-09-03 00:00:00'), ('B', 1, START)],
                        wip=[dict(lotId='B', eqp='CP-A', step='CP1', recipe='S', card='C2', start=START,
                                  end=wip_end, pureStart=START, pureEnd=wip_end, timePerWafer=24)])
        actual = solve_prefix(data, wall_seconds=10)
        self.assertEqual(actual['stage']['completedWafers'], 0)
        self.assertFalse(actual['prefix']['cpTasks'])
        template, _ = build_prefix_completion_template(data, actual)
        task = template['cpTasks'][0]
        self.assertEqual((task['fromRecipe'], task['fromCard']), ('S', 'C2'))
        self.assertEqual(task['start'] - task['blockStart'], 130 * MIN)
        solved = self.replay(data, template)
        self.assertEqual(solved['cpTasks'][0]['fromRecipe'], 'S')

    def test_wip_without_a_resource_does_not_require_an_end_time(self):
        data = data_for({'A': [['CP1', 'R', 5]], 'B': [['CP1', 'R', 5]]},
                        [('A', 1, '2026-09-03 00:00:00'), ('B', 1, START)],
                        wip=[dict(lotId='B')])
        actual = solve_prefix(data, wall_seconds=10)
        template, report = build_prefix_completion_template(data, actual)
        self.assertEqual([task['lotId'] for task in template['cpTasks']], ['A'])
        self.assertEqual(actual['stage']['completedWafers'], 0)
        self.assertEqual(self.replay(data, template)['metrics']['completedWafers'], 0)


if __name__ == '__main__':
    unittest.main()
