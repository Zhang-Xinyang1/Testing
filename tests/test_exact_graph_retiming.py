"""Verify direct graph rendering with actual production calendar and assignments."""

from copy import deepcopy
import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    from diagnostics import inspect_run
    from exact_graph_retiming import render_fixed_calendar_order
    from exact_scheduler import solve_exact
    from scheduler import HOUR, parse_date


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


if __name__ == '__main__':
    unittest.main()
