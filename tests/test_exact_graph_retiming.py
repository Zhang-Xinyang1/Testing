"""Verify direct graph rendering with actual production calendar and assignments."""

from copy import deepcopy
import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    from borrow_rules import grace_evidence
    from diagnostics import inspect_run
    from exact_graph_retiming import _link_schedule, render_fixed_calendar_order
    from exact_scheduler import solve_exact
    from scheduler import HOUR, MIN, parse_date, run
    from test_borrow_grace import fixture as grace_fixture, solve as production_with_grace


def _delay_grace_witness(source):
    tasks, lots = _link_schedule(source)
    record = source['borrows'][0]
    evidence = record['grace']
    key = evidence['lotKey'], evidence['opIndex']
    task = tasks[key]
    machine = next(row for row in source['machines'] if row['id'] == record['eqp'])
    delay = 5 * MIN
    old_span = [record['start'], record['end']]
    for field in ('start', 'blockStart', 'end'):
        task[field] += delay
    lots[key[0]]['complete'] = task['end']
    for field in ('start', 'end', 'delay'):
        record[field] += delay
    record['grace'] = grace_evidence(record, task, evidence['nominalStart'], evidence['nominalEnd'],
                                     task['start'], task['end'])
    for field in ('_blocks', 'reserved'):
        machine[field] = [[record['start'], record['end']] if list(span) == old_span else span
                          for span in machine[field]]
    machine['borrows'] = [record if row['id'] == record['id'] else row for row in machine['borrows']]
    return key, task


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class GraphRetimingTest(unittest.TestCase):
    def test_ordinary_date_window_updates_calendars_and_route_graph(self):
        data = data_for({'P': [['CP1', 'R', 60], ['QTIME1', '7', 7], ['BAKE', '210C24H', 24]]},
                        [('P', 1, START)], borrow=[dict(eqp='CP-A', date='2026-09-01', hours=2)])
        source = solve_exact(data, wall_seconds=5)['schedule']
        before = deepcopy(source)
        requested = parse_date('2026-09-01 14:00:00')
        result = render_fixed_calendar_order(data, source, borrow_starts={'BR-01': requested})
        self.assertEqual(source, before)
        self.assertEqual(result['borrows'][0]['start'], requested)
        self.assertEqual(result['borrows'][0]['end'], requested + 2 * HOUR)
        self.assertIn([requested, requested + 2 * HOUR], result['machines'][0]['reserved'])
        self.assertEqual(result['lots'][0]['routeTasks'][1]['start'], result['cpTasks'][0]['end'])
        self.assertEqual(result['batches'][0]['end'] - result['batches'][0]['release'], 2 * HOUR)
        findings, wafers = inspect_run(dict(input=data, result=result))
        self.assertEqual(wafers, 1)
        self.assertFalse([finding for finding in findings if finding['code'].startswith('R')], findings)
        with self.assertRaisesRegex(ValueError, 'outside its allowed window'):
            render_fixed_calendar_order(data, source, borrow_starts={'BR-01': requested + 2 * HOUR})

    def test_template_uses_only_legal_cp_alternatives(self):
        data = data_for({'P': [['CP1', 'R', 60]]}, [('P', 1, START)])
        data['lots'][0][2] = 'A;B'
        data['eqp'].append(dict(id='CP-B', type='B', status='RUN', recipe='R', card='C1'))
        source = solve_exact(data, wall_seconds=5)['schedule']
        task = source['cpTasks'][0]
        other = 'CP-A' if task['machine'] == 'CP-B' else 'CP-B'
        key = task['lotKey'], task['opIndex']
        result = render_fixed_calendar_order(data, source, {key: dict(machine=other, card='C1')})
        self.assertEqual(result['cpTasks'][0]['machine'], other)
        findings, _ = inspect_run(dict(input=data, result=result))
        self.assertFalse([finding for finding in findings if finding['code'].startswith('R')], findings)
        with self.assertRaisesRegex(ValueError, 'ineligible machine or card'):
            render_fixed_calendar_order(data, source, {key: dict(machine=other, card='C2')})

    def test_moves_ordinary_borrow_and_maintenance_as_one_calendar_change(self):
        day = '2026-09-01'
        data = data_for({'P': [['CP1', 'R', 60]]}, [('P', 1, START)],
                        borrow=[dict(eqp='CP-A', date=day, hours=2)],
                        pm=[dict(eqp='CP-A', early=day, due=day, over=day, hours=2)])
        source = run(data, dict(algorithm='greedy'))
        original = deepcopy(source)
        reserved, planned = source['borrows'][0], source['pmRecords'][0]
        self.assertNotEqual(reserved['start'], planned['start'])
        result = render_fixed_calendar_order(data, source, borrow_starts={reserved['id']: planned['start']},
                                             maintenance_starts={planned['id']: reserved['start']})
        self.assertEqual(source, original)
        self.assertEqual(result['borrows'][0]['start'], planned['start'])
        self.assertEqual(result['pmRecords'][0]['start'], reserved['start'])
        findings, wafers = inspect_run(dict(input=data, result=result))
        self.assertEqual(wafers, 1)
        self.assertFalse([finding for finding in findings if finding['code'].startswith('R')], findings)
        with self.assertRaisesRegex(ValueError, 'workday window'):
            render_fixed_calendar_order(data, source, maintenance_starts={planned['id']: reserved['start']+24*HOUR})

    def test_graph_holds_the_delayed_reservation_and_its_cp_witness(self):
        data = grace_fixture()
        data['borrowTwoWaferGrace'] = True
        source = production_with_grace(data)
        key, task = _delay_grace_witness(source)
        self.assertIsNotNone(source['borrows'][0]['grace'])
        findings, wafers = inspect_run(dict(input=data, result=source))
        self.assertFalse([finding for finding in findings if finding['code'].startswith('R')], findings)
        del source['options']['borrowTwoWaferGrace']
        result = render_fixed_calendar_order(data, source, options={})
        witness = next(row for row in result['cpTasks'] if (row['lotKey'], row['opIndex']) == key)
        self.assertTrue(result['options']['borrowTwoWaferGrace'])
        self.assertEqual((witness['start'], witness['end']), (task['start'], task['end']))
        self.assertEqual(result['borrows'], source['borrows'])
        findings, replayed = inspect_run(dict(input=data, result=result))
        self.assertEqual(replayed, wafers)
        self.assertFalse([finding for finding in findings if finding['code'].startswith('R')], findings)
        with self.assertRaisesRegex(ValueError, 'disabled'):
            render_fixed_calendar_order(data, source, options={'borrowTwoWaferGrace': False})


if __name__ == '__main__':
    unittest.main()
