"""Exercise a cross-product resource trajectory with different wafer counts and cards."""

from copy import deepcopy
import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    from diagnostics import inspect_run
    from exact_trajectory_replacement import render_trajectory_replacement
    from input_rules import resolve_wip, row_key
    from platforms import normalize_platforms
    from scheduler import MIN, input_fingerprint, run, simulate
    from test_exact_graph_retiming import _delay_grace_witness


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline scheduler tests')
class PhysicalTrajectoryReplacementTest(unittest.TestCase):
    def test_replacement_reschedules_real_cp_preparation_and_releases_old_route_after_cutoff(self):
        data = data_for({
            'Small': [['CP1', 'R', 10], ['BAKE', '210C24H', 24]],
            'Large': [['CP1', 'S', 5], ['BAKE', '210C24H', 24]],
            'Next': [['CP1', 'R', 10]],
        }, [('Small', 1, START), ('Large', 2, '2026-09-01 02:00:00'),
            ('Next', 1, '2026-09-01 01:00:00')])
        settings = dict(bakeWindowHours=0, optimizationObjective='overall-mps')
        normalized = normalize_platforms(data)
        normalized['wip'] = resolve_wip(normalized)
        source = simulate(normalized, settings)
        source['changeovers']['inputSha256'] = input_fingerprint(normalized)
        initial = deepcopy(source)
        small, large, after = (row_key(index) for index in range(3))
        cutoff = source['monthEnd']
        initial_lots = {lot['key']: lot for lot in source['lots']}
        self.assertLess(initial_lots[small]['complete'], cutoff)
        self.assertGreaterEqual(initial_lots[large]['complete'], cutoff)

        result = render_trajectory_replacement(data, source, large, small, options=settings)
        self.assertEqual(source, initial)
        self.assertEqual(result['runMs'], 0)
        lots = {lot['key']: lot for lot in result['lots']}
        tasks = {task['lotKey']: task for task in result['cpTasks']}
        self.assertLess(lots[large]['complete'], cutoff)
        self.assertGreaterEqual(tasks[small]['blockStart'], cutoff)
        self.assertLess(lots[after]['complete'], cutoff)
        self.assertEqual(tasks[large]['card'], 'C2')
        self.assertEqual(tasks[large]['duration'], 10 * MIN)
        self.assertEqual(tasks[large]['fromRecipe'], 'R')
        self.assertEqual(tasks[large]['recipePrepMs'], 120 * MIN)
        self.assertEqual(tasks[after]['fromRecipe'], 'S')
        self.assertEqual(tasks[after]['recipePrepMs'], 120 * MIN)
        self.assertEqual(lots[large]['batchId'], initial_lots[small]['batchId'])
        self.assertNotEqual(lots[large]['batchId'], lots[small]['batchId'])
        findings, wafers = inspect_run(dict(input=data, result=result))
        self.assertEqual(wafers, 3)
        self.assertFalse([item for item in findings if item['code'].startswith('R')], findings)

    def test_unrelated_borrow_witness_stays_anchored_during_replacement(self):
        data = data_for({
            'Small': [['CP1', 'R', 10], ['BAKE', '210C24H', 24]],
            'Large': [['CP1', 'S', 5], ['BAKE', '210C24H', 24]],
            'Next': [['CP1', 'R', 10]],
            'Unrelated': [['CP1', 'GR', 24]],
        }, [('Small', 1, START), ('Large', 2, '2026-09-01 02:00:00'),
            ('Next', 1, '2026-09-01 01:00:00'), ('Unrelated', 4, '2026-09-02T14:01:00+08:00')],
            borrow=[dict(date='2026-09-02', eqp='CP-G', hours=9, start='2026-09-02T15:00:00+08:00')])
        data['lots'][3][2] = 'CP-G'
        data['mps'][3]['platform'] = 'CP-G'
        data['eqp'].append(dict(type='CP-G', id='CP-G', card='CG', recipe='GR', status='RUN'))
        data['recipes'].append(dict(recipe='GR', cards=['CG']))
        data['borrowTwoWaferGrace'] = True
        controls = dict(algorithm='greedy', bakeWindowHours=0, optimizationObjective='overall-mps')
        source = run(data, controls)
        key, shifted = _delay_grace_witness(source)
        self.assertIsNotNone(source['borrows'][0]['grace'])
        del source['options']['borrowTwoWaferGrace']
        small, large = row_key(0), row_key(1)

        result = render_trajectory_replacement(data, source, large, small, options=controls)
        witness = next(row for row in result['cpTasks'] if (row['lotKey'], row['opIndex']) == key)
        self.assertEqual((witness['start'], witness['end']), (shifted['start'], shifted['end']))
        self.assertEqual(result['borrows'], source['borrows'])
        findings, wafers = inspect_run(dict(input=data, result=result))
        self.assertEqual(wafers, 7)
        self.assertFalse([item for item in findings if item['code'].startswith('R')], findings)
        for entering, leaving in ((large, key[0]), (key[0], small)):
            with self.assertRaisesRegex(ValueError, 'borrowing witness Lot'):
                render_trajectory_replacement(data, source, entering, leaving)


if __name__ == '__main__':
    unittest.main()
