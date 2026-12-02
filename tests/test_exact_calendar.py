"""Verify solved maintenance and borrowing against independent production rules."""

import copy
import unittest

from test_borrow_grace import fixture as borrow_grace_fixture
from test_exact_scheduler import START, data_for, ortools

from diagnostics import inspect_run
from scheduler import HOUR, MIN, parse_date

if ortools is not None:
    from exact_hint import generate_production_hint
    from exact_scheduler import solve_exact


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactCalendarTest(unittest.TestCase):
    def solve(self, data, grace=False):
        solved = solve_exact(data, {'borrowTwoWaferGrace': grace}, wall_seconds=10)
        self.assertTrue(solved['optimal'], solved['stages'])
        self.assertEqual(solved['calendarPolicy'], 'flexible-windows')
        schedule = solved['schedule']
        findings, wafers = inspect_run({'input': data, 'result': schedule})
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)
        self.assertEqual(wafers, solved['rank'][0])
        return solved['rank'][0], schedule

    def test_executed_fixed_borrow_cannot_use_scheduled_two_wafer_grace(self):
        planned = borrow_grace_fixture()
        executed = copy.deepcopy(planned)
        executed['borrow'][0]['executed'] = True
        wafers, schedule = self.solve(planned, grace=True)
        self.assertEqual(wafers, 22)
        record = schedule['borrows'][0]
        self.assertEqual(record['grace']['evidenceSource'], 'scheduled-cp')
        self.assertEqual(record['grace']['remainingWafers'], 2)
        self.assertGreaterEqual(record['delay'], 37 * MIN)
        self.assertLessEqual(record['delay'], 48 * MIN)

        wafers, schedule = self.solve(executed, grace=True)
        self.assertEqual(wafers, 18)
        record = schedule['borrows'][0]
        self.assertEqual(record['start'], parse_date(executed['borrow'][0]['start']))
        self.assertNotIn('grace', record)

    def test_scheduled_grace_hint_assigns_every_model_variable(self):
        data = borrow_grace_fixture()
        options = dict(borrowTwoWaferGrace=True, algorithm='greedy')
        hint = generate_production_hint(data, options)
        warm = solve_exact(data, options, wall_seconds=10, hint=hint)
        cold = solve_exact(data, options, wall_seconds=10)
        self.assertTrue(warm['optimal'], warm['stages'])
        self.assertTrue(cold['optimal'], cold['stages'])
        self.assertEqual(warm['rank'], cold['rank'])
        self.assertEqual(warm['rank'][0], 22)
        self.assertEqual(warm['activeVariables'], warm['hintedVariables'])
        self.assertEqual(warm['schedule']['borrows'][0]['grace']['remainingWafers'], 2)

    def test_grace_rejects_pure_processing_starting_exactly_at_nominal(self):
        data = data_for({'P': [['CP1', 'R', 60]]}, [('P', 1, '2026-09-01 14:00:00')],
                        downtime=[dict(eqp='CP-A', start='2026-09-01 13:00:00',
                                       end='2026-09-01 15:00:00')],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=9,
                                     start='2026-09-01 15:00:00')])
        data['meta']['days'] = 1
        wafers, schedule = self.solve(data, grace=True)
        self.assertEqual(wafers, 0)
        self.assertNotIn('grace', schedule['borrows'][0])

    def test_flexible_borrow_retains_full_duration_and_starts_in_window(self):
        data = data_for({'P': [['CP1', 'R', 24]]}, [('P', 20, '2026-09-01 04:00:00')],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=13)])
        data['meta']['days'] = 1
        wafers, schedule = self.solve(data)
        self.assertEqual(wafers, 20)
        finished = schedule['lots'][0]['complete']
        record = schedule['borrows'][0]
        self.assertEqual(finished, parse_date('2026-09-01 12:00:00'))
        self.assertGreaterEqual(record['start'], finished)
        self.assertLessEqual(record['start'], parse_date('2026-09-01 15:00:00'))
        self.assertEqual(record['end'] - record['start'], 13 * HOUR)

    def test_movable_oven_pm_blocks_both_chambers_at_the_same_time(self):
        data = data_for({'P': [['BAKE', '210C24H', 24]], 'Q': [['BAKE', '250C24H', 24]]},
                        [('P', 4, START), ('Q', 2, START)],
                        pm=[dict(eqp='O', early='2026-09-01', due='2026-09-01',
                                 over='2026-09-02', hours=3)])
        data['bakeResources']['chambers'] = 2
        wafers, schedule = self.solve(data)
        self.assertEqual(wafers, 6)
        record = schedule['pmRecords'][0]
        self.assertEqual(set(record['resources']), {'O-C1', 'O-C2'})
        self.assertGreaterEqual(record['start'], parse_date('2026-09-02 08:00:00'))
        self.assertLessEqual(record['start'], parse_date('2026-09-02 15:00:00'))
        self.assertEqual(record['end'] - record['start'], 3 * HOUR)
        self.assertEqual({batch['chamber'] for batch in schedule['batches']}, {'O-C1', 'O-C2'})
        self.assertTrue(all(batch['end'] == parse_date(START) + 28 * HOUR
                            for batch in schedule['batches']))

    def test_local_calendar_can_open_a_nominal_borrow_window(self):
        data = data_for({'P': [['CP1', 'R', 24]]}, [('P', 20, '2026-09-01 04:00:00')],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=13)])
        data['meta']['days'] = 1
        initial = solve_exact(data, wall_seconds=10, mode='nominal-calendar')
        self.assertEqual(initial['rank'][0], 0)
        improved = solve_exact(data, wall_seconds=10, mode='neighborhood',
                               hint=initial['schedule'], neighborhood_window_hours=24,
                               neighborhood_flexible_calendar=True, all_monthly=True)
        self.assertEqual(improved['rank'][0], 20)
        self.assertIn('with-movable-appointments', improved['boundScope'])
        findings, wafers = inspect_run(dict(input=data, result=improved['schedule']))
        self.assertEqual(wafers, 20)
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)

    def test_fixed_order_can_release_the_calendar_and_all_clocks(self):
        data = borrow_grace_fixture()
        nominal = solve_exact(data, wall_seconds=10, mode='nominal-calendar')
        updated = solve_exact(data, {'borrowTwoWaferGrace': True}, wall_seconds=10,
                              mode='fixed-order-calendar', hint=nominal['schedule'])
        self.assertTrue(updated['optimal'], updated['stages'])
        self.assertIn('with-movable-appointments', updated['boundScope'])
        self.assertTrue(updated['schedule']['borrows'][0].get('grace'))
        fixtures = dict(input=data, result=updated['schedule'])
        findings, wafers = inspect_run(fixtures)
        self.assertEqual(wafers, updated['rank'][0])
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)


if __name__ == '__main__':
    unittest.main()
