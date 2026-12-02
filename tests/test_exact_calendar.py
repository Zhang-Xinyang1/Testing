"""Verify solved maintenance and borrowing against independent production rules."""

import copy
import unittest
from unittest.mock import patch

from test_borrow_grace import fixture as borrow_grace_fixture
from test_exact_scheduler import START, data_for, ortools

from borrow_rules import grace_evidence
from diagnostics import inspect_run
from scheduler import HOUR, MIN, parse_date

if ortools is not None:
    from exact_calendar import AppointmentScope, add_flexible_calendars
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

    def solve_scoped(self, data, scope, grace=False):
        def add_scoped(*args, **kwargs):
            kwargs['appointment_scope'] = scope
            return add_flexible_calendars(*args, **kwargs)

        with patch('exact_scheduler.add_flexible_calendars', side_effect=add_scoped):
            return self.solve(data, grace)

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

    def test_covered_date_borrow_uses_same_interval_without_a_witness(self):
        data = data_for({'P': [['CP1', 'R', 24]]}, [('P', 20, '2026-09-01 00:40:00')],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=13)])
        data['meta']['days'] = 1
        _, reference = self.solve(data)
        row = reference['borrows'][0]
        task, = reference['cpTasks']
        nominal = parse_date('2026-09-01 08:00:00')
        witness = grace_evidence(row, task, nominal, nominal + 13 * HOUR, task['start'], task['end'])
        self.assertIsNotNone(witness)
        row.update(status='delayed', delay=row['start']-nominal, grace=witness)
        solved = solve_exact(data, {'borrowTwoWaferGrace': True}, hint=reference, wall_seconds=10)
        self.assertTrue(solved['optimal'], solved['stages'])
        self.assertEqual(solved['borrowGraceModel'], {'ordinaryCovered': 1, 'witnessChoices': 0, 'optionalRestorations': 0})
        scored, = solved['schedule']['borrows']
        self.assertEqual(scored['start'], parse_date('2026-09-01 08:40:00'))
        self.assertEqual((scored['status'], scored['delay']), ('on-time', 0))
        self.assertNotIn('grace', scored)
        findings, score = inspect_run(dict(input=data, result=solved['schedule']))
        self.assertEqual(score, 20)
        self.assertFalse([row for row in findings if row['code'].startswith('R')], findings)
        _, pinned = self.solve_scoped(data, AppointmentScope(reference=reference), grace=True)
        self.assertEqual(pinned['borrows'][0]['grace'], witness)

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

    def test_scope_retains_the_reference_ordinary_borrow_time(self):
        data = data_for({'P': [['CP1', 'R', 24]]}, [('P', 20, '2026-09-01 04:00:00')],
                        borrow=[dict(eqp='CP-A', date='2026-09-01', hours=13),
                                dict(eqp='CP-B', date='2026-09-01', hours=3)])
        data['meta']['days'] = 1
        data['eqp'].append(dict(id='CP-B', type='B', status='RUN'))
        _, reference = self.solve(data)
        scope = AppointmentScope(movable_borrows=frozenset({'BR-02'}), reference=reference)
        wafers, pinned = self.solve_scoped(data, scope)
        self.assertEqual(wafers, 20)
        self.assertEqual(pinned['borrows'][0], reference['borrows'][0])
        self.assertGreaterEqual(pinned['borrows'][0]['start'], parse_date('2026-09-01 12:00:00'))

        wafers, nominal = self.solve_scoped(data, AppointmentScope())
        self.assertEqual(wafers, 0)
        self.assertEqual(nominal['borrows'][0]['start'], parse_date('2026-09-01 08:00:00'))

    def test_scope_keeps_reference_oven_pm_on_each_chamber(self):
        data = data_for({'P': [['BAKE', '210C24H', 24]], 'Q': [['BAKE', '250C24H', 24]]},
                        [('P', 4, START), ('Q', 2, START)],
                        pm=[dict(eqp='O', early='2026-09-01', due='2026-09-01',
                                 over='2026-09-02', hours=3)])
        data['bakeResources']['chambers'] = 2
        _, reference = self.solve(data)
        wafers, result = self.solve_scoped(data, AppointmentScope(reference=reference))
        self.assertEqual(wafers, 6)
        self.assertEqual(result['pmRecords'], reference['pmRecords'])
        self.assertEqual(set(result['pmRecords'][0]['resources']), {'O-C1', 'O-C2'})

        active = AppointmentScope(movable_pm=frozenset({'PM-01'}))
        wafers, moved = self.solve_scoped(data, active)
        self.assertEqual(wafers, 6)
        self.assertGreaterEqual(moved['pmRecords'][0]['start'], parse_date('2026-09-02 08:00:00'))

    def test_scope_can_keep_a_grace_witness_without_allowing_new_grace(self):
        data = borrow_grace_fixture()
        _, reference = self.solve(data, grace=True)
        pinned_scope = AppointmentScope(reference=reference, allow_grace=False)
        wafers, pinned = self.solve_scoped(data, pinned_scope, grace=True)
        self.assertEqual(wafers, 22)
        self.assertEqual(pinned['borrows'][0]['grace'], reference['borrows'][0]['grace'])

        active_scope = AppointmentScope(movable_borrows=frozenset({'BR-01'}),
                                        reference=reference, allow_grace=False)
        wafers, ordinary = self.solve_scoped(data, active_scope, grace=True)
        self.assertEqual(wafers, 18)
        self.assertNotIn('grace', ordinary['borrows'][0])

    def test_scope_can_keep_a_restored_fixed_wip_grace(self):
        data = borrow_grace_fixture()
        start, end = '2026-09-30T14:01:00+08:00', '2026-09-30T15:37:00+08:00'
        data['wip'] = [dict(lotId='P1-L', eqp='M', step='CP1', recipe='R', card='T',
                            start=start, end=end, pureStart=start, pureEnd=end, timePerWafer=24)]
        reference = generate_production_hint(data, dict(algorithm='greedy', borrowTwoWaferGrace=True))
        witness = reference['borrows'][0]['grace']
        self.assertEqual(witness['evidenceSource'], 'fixed-wip')
        _, pinned = self.solve_scoped(data, AppointmentScope(reference=reference, allow_grace=False),
                                     grace=True)
        self.assertEqual(pinned['borrows'][0]['grace'], witness)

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
