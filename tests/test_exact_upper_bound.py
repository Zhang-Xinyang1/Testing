"""Check the independent primary bound against small full CP-SAT schedules."""

from pathlib import Path
import sys
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))

from test_exact_scheduler import ortools

if ortools is not None:
    from exact_scheduler import solve_exact
    from exact_upper_bound import primary_wafer_bound

def _cp_case(minutes, releases, initial='R'):
    return {
        'meta': {'start': '2026-09-01', 'days': 1},
        'mps': [{'ppn': 'P', 'mps': len(releases), 'platform': 'A'}],
        'eqp': [{'id': 'M', 'type': 'A', 'status': 'RUN', 'card': 'C', 'recipe': initial}],
        'recipes': [{'recipe': 'R', 'cards': ['C']}],
        'flows': {'P': [['CP1', 'R', minutes]]},
        'wip': [], 'pm': [], 'borrow': [],
        'lots': [[str(i), 'P', 'A', 1, release, 'W1', '2026-09-01', '2026-09-01', 1]
                 for i, release in enumerate(releases)],
        'bakeResources': {'ids': ['O'], 'machines': 1, 'chambers': 1},
    }


@unittest.skipIf(ortools is None, 'Install requirements-exact.txt for offline solver tests')
class ExactUpperBoundTest(unittest.TestCase):
    def test_executed_borrow_proves_incumbent_cannot_improve(self):
        data = _cp_case(120, ['2026-09-01T20:00:00+08:00'] * 2)
        data['borrow'] = [{'eqp': 'M', 'start': '2026-09-01T22:00:00+08:00',
                           'hours': 1, 'executed': True}]
        exact = solve_exact(data, wall_seconds=5)
        self.assertTrue(exact['optimal'])
        self.assertEqual(exact['rank'][0], 1)
        bound = primary_wafer_bound(data, wall_seconds=5, verified_incumbent=exact['rank'][0])
        self.assertEqual(bound['routeUpperBound'], 2)
        self.assertEqual(bound['upperBound'], 1)
        self.assertEqual(bound['boundSource'], 'infeasibleRelaxationThreshold')
        self.assertTrue(bound['provenPrimary'])

    def test_only_a_known_different_prior_recipe_forces_recipe_setup(self):
        known = _cp_case(1380, ['2026-09-01'], initial='OTHER')
        unknown = _cp_case(1380, ['2026-09-01'], initial=None)
        for data, expected in ((known, 0), (unknown, 1)):
            with self.subTest(expected=expected):
                exact = solve_exact(data, wall_seconds=5)
                bound = primary_wafer_bound(data, wall_seconds=5)
                self.assertTrue(exact['optimal'])
                self.assertEqual(exact['rank'][0], expected)
                self.assertEqual(bound['upperBound'], expected)
                self.assertFalse(bound['provenPrimary'])

    def test_relaxation_keeps_the_boundary_on_a_coarse_clock(self):
        data = _cp_case(120, ['2026-09-01T22:00:00+08:00'])
        exact = solve_exact(data, wall_seconds=5)
        bound = primary_wafer_bound(data, wall_seconds=5)
        self.assertEqual(exact['rank'][0], 0)
        self.assertEqual(bound['modelTimeQuantumUs'], 3_600_000_000)
        self.assertEqual(bound['upperBound'], 1)

    def test_different_bake_recipes_require_separate_batches(self):
        data = _cp_case(120, ['2026-09-01'] * 2)
        data['meta']['days'] = 2
        data['mps'] = [{'ppn': key, 'mps': 1, 'platform': 'A'} for key in ('P', 'Q')]
        data['lots'][1][1] = 'Q'
        data['flows'] = {'P': [['BAKE', '210C24H', 24]], 'Q': [['BAKE', '250C24H', 24]]}
        exact = solve_exact(data, wall_seconds=5)
        bound = primary_wafer_bound(data, wall_seconds=5)
        self.assertEqual(exact['rank'][0], 1)
        self.assertEqual(bound['routeUpperBound'], 2)
        self.assertEqual(bound['upperBound'], 1)

    def test_retaining_a_planned_borrow_has_an_explicit_conditional_scope(self):
        data = _cp_case(30, ['2026-09-01'] * 2)
        data['mps'][0]['mps'] = 32
        for row in data['lots']:
            row[3] = 16
        data['borrow'] = [{'eqp': 'M', 'start': '2026-09-01T08:00:00+08:00',
                           'hours': 9, 'executed': False}]
        ordinary = primary_wafer_bound(data, wall_seconds=5)
        conditional = primary_wafer_bound(data, wall_seconds=5, keep_accepted_borrows=True)
        self.assertEqual(ordinary['upperBound'], 32)
        self.assertEqual(conditional['upperBound'], 16)
        self.assertEqual(conditional['modelScope'], 'completion-relaxation-retaining-accepted-borrows')


if __name__ == '__main__':
    unittest.main()
