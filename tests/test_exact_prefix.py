"""Check the optional prefix against the same complete business instances."""

import unittest

from test_exact_scheduler import START, data_for, ortools

if ortools is not None:
    from exact_prefix_solver import solve_prefix
    from exact_scheduler import solve_exact
    from scheduler import HOUR, MIN, parse_date


@unittest.skipIf(ortools is None, 'install requirements-exact.txt for exact prefix tests')
class ExactPrefixTest(unittest.TestCase):
    def test_monthly_branch_cover_retains_the_best_of_both_leaves(self):
        fixture = data_for({'A': [['CP1', 'R', 30]]}, [('A', 3, START), ('A', 2, START)])
        root = solve_prefix(fixture, wall_seconds=8, cp_encoding='lazy')
        decision = dict(kind='lot-in-month', lotKey='LOT-000001')
        values = []
        for positive in (False, True):
            path = [dict(decision=decision, positive=positive)]
            result = solve_prefix(fixture, wall_seconds=8, cp_encoding='lazy', partition=path)
            self.assertEqual(result['proofPartition'], path)
            self.assertEqual(result['stage']['status'], 'OPTIMAL')
            values.append(result['stage']['value'])
        self.assertEqual(values, [2, 5])
        self.assertEqual(max(values), root['stage']['value'])

    def test_strict_month_and_optional_cp_match_the_full_optimum(self):
        fixture = data_for({'A': [['CP1', 'R', 90]], 'B': [['CP1', 'S', 45], ['QTIME1', '7', 7]],
                            'C': [['CP1', 'R', 60]]}, [('A', 3, START), ('B', 2, START),
                                                       ('C', 1, '2026-09-03 00:00:00')],
                           borrow=[dict(eqp='CP-A', date='2026-09-01', hours=2)])
        ordinary = solve_exact(fixture, wall_seconds=8)
        for encoding in ('explicit', 'lazy'):
            with self.subTest(encoding=encoding):
                prefix = solve_prefix(fixture, wall_seconds=8, hint=ordinary['schedule'], cp_encoding=encoding)
                self.assertEqual(prefix['stage']['status'], 'OPTIMAL')
                self.assertEqual(prefix['stage']['value'], ordinary['rank'][0])
                self.assertEqual(prefix['stage']['bound'], ordinary['rank'][0])
                omitted = prefix['prefix']['lots'][-1]
                self.assertIsNone(omitted['complete'])
                self.assertEqual(omitted['routeTasks'], [])
                refuted = solve_prefix(fixture, wall_seconds=8, reference=ordinary['schedule'],
                                       cp_encoding=encoding, objective='monthlyChangeovers')
                self.assertEqual(refuted['stage']['status'], 'INFEASIBLE')

    def test_bake_keeps_real_cooldown_crossing_the_prefix_cutoff(self):
        fixture = data_for({'A': [['BAKE', '210C24H', 24], ['QTIME1', '7', 7]]},
                           [('A', 2, '2026-09-01 21:00:00')])
        prefix = solve_prefix(fixture, wall_seconds=8, cp_encoding='lazy')
        self.assertEqual(prefix['stage']['status'], 'OPTIMAL')
        start = parse_date(START)
        self.assertEqual(prefix['cutoffMs'], start + 48 * HOUR)
        self.assertEqual(prefix['stage']['value'], 2)
        batch = prefix['prefix']['batches'][0]
        lot = prefix['prefix']['lots'][0]
        self.assertEqual(batch['end'], start + 49 * HOUR)
        self.assertEqual(lot['routeTasks'][-1]['start'], batch['release'])
        self.assertEqual(lot['complete'], batch['release'] + 7 * MIN)
        linked = solve_prefix(fixture, wall_seconds=8, cp_encoding='lazy', minimum_wafers=2,
                              lazy_link_seconds=2, lazy_physical_arcs=True, monthly_windows=True, bake_encoding='sorted')
        self.assertEqual((linked['stage']['status'], linked['stage']['value'], linked['stage']['bound']),
                         ('FEASIBLE', 2, None))
        self.assertEqual(linked['timing']['monthlyWindows']['requiredMonthlyLots'], 1)
        self.assertEqual(linked['prefix']['batches'][0]['end'], batch['end'])
