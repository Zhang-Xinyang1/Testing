from itertools import product
from pathlib import Path
import sys
import unittest

from test_exact_scheduler import START, data_for, ortools

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class MonthlyCardinalityTests(unittest.TestCase):
    def test_automatic_count_cover_uses_the_current_wafers_threshold(self):
        from exact_proof_lot_count_cover import plan_count_cover

        sizes = (25, 25, 25, 18, 17, 1)
        report = plan_count_cover(sizes, sum(sizes) - 67)
        self.assertEqual(report['selectedLotWafers'], 25)
        self.assertEqual(report['cardinalityUpper'], 2)
        self.assertEqual(report['maximumLateWafers'], 67)
        for count in range(3):
            node = 'root'
            while node in report['partitions']:
                threshold = report['partitions'][node]['count']
                node += '/1' if count >= threshold else '/0'
            self.assertEqual(report['leaves'][node], dict(minimumLateLots=count, maximumLateLots=count))

    def test_combined_weight_cuts_and_exact_size_branch_against_enumeration(self):
        from ortools.sat.python import cp_model

        from exact_monthly_cardinality import add_monthly_cardinality
        from exact_partition import WAFER_COUNT_BRANCH

        model = cp_model.CpModel()
        sizes = (25, 25, 25, 18, 17, 1)
        lots = [dict(key=str(index), wafer=size) for index, size in enumerate(sizes)]
        monthly = {lot['key']: model.new_bool_var(lot['key']) for lot in lots}
        required = sum(sizes) - 67
        model.add(sum(size * flag for size, flag in zip(sizes, monthly.values())) >= required)
        branch = (dict(kind=WAFER_COUNT_BRANCH, lotWafers=25, count=2), True)
        self.assertGreater(add_monthly_cardinality(model, lots, monthly, required, [branch]), 0)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        actual = set()
        while solver.solve(model) == cp_model.OPTIMAL:
            row = tuple(solver.value(flag) for flag in monthly.values())
            actual.add(row)
            model.add_forbidden_assignments(list(monthly.values()), [row])
        expected = {row for row in product((0, 1), repeat=len(sizes))
                    if sum(size * flag for size, flag in zip(sizes, row)) >= required and sum(row[:3]) <= 1}
        self.assertEqual(actual, expected)
        self.assertTrue(all(row[3] for row in actual))

    def test_month_prefix_count_branches_cover_both_results_with_month_ordering(self):
        from exact_partition import WAFER_COUNT_BRANCH
        from exact_prefix_solver import solve_prefix

        source = data_for({'A': [['CP1', 'R', 1]]}, [('A', 25, START)] * 3, wip=[])
        for index, row in enumerate(source['lots']):
            row[0] = f'A-{index}'
        decision = dict(kind=WAFER_COUNT_BRANCH, lotWafers=25, count=1)
        for positive, expected in ((False, 75), (True, 50)):
            with self.subTest(positive=positive):
                result = solve_prefix(source, wall_seconds=4, minimum_wafers=50, lot_symmetry=True,
                                      partition=[dict(decision=decision, positive=positive)])
                self.assertEqual(result['stage']['status'], 'OPTIMAL')
                self.assertEqual(result['stage']['completedWafers'], expected)
                self.assertEqual(result['timing']['lotMonthOrderingRows'], 2)
                prefix = result['prefix']
                status = [row['complete'] is not None and row['complete'] < prefix['monthEnd']
                          for row in prefix['lots']]
                self.assertEqual(status, sorted(status, reverse=True))

    def test_hint_moves_route_and_borrow_evidence_to_the_ordered_monthly_label(self):
        from exact_lot_symmetry import canonical_month_hint

        early, late = 'LOT-000001', 'LOT-000002'
        source = dict(start=0, monthEnd=100,
                      lots=[dict(key=early, id='First', release=0, complete=120, routeTasks=[]),
                            dict(key=late, id='Second', release=0, complete=80, routeTasks=[])],
                      cpTasks=[dict(lotKey=late, lotId='Second', start=60)],
                      borrows=[dict(grace=dict(lotKey=late, lotId='Second', opIndex=0))])
        expected = canonical_month_hint(source, ((early, late),))
        self.assertEqual([(row['id'], row['complete']) for row in expected['lots']], [('First', 80), ('Second', 120)])
        self.assertEqual(expected['cpTasks'][0], dict(lotKey=early, lotId='First', start=60))
        self.assertEqual(expected['borrows'][0]['grace'], dict(lotKey=early, lotId='First', opIndex=0))
        self.assertEqual(source['cpTasks'][0]['lotKey'], late)
