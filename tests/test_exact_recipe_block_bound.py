import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_recipe_block_bound import recipe_block_threshold


class ExactRecipeBlockBoundTests(unittest.TestCase):
    def test_full_delivery_of_single_route_that_returns_to_carried_recipe(self):
        data = data_for([('T', 'R0', 'CP-A', 60), ('U', 'R1', 'CP-A', 60)],
                        fixed=[(0, 'R0', BEFORE, AFTER, False)])
        data['lots'].pop(1)
        data['flows']['T'].append(['CP2', 'R1', 60])
        first = recipe_block_threshold(data)
        self.assertEqual((first['threshold'], first['monthlyChangeoversLowerBound']), (1, 1))
        self.assertIn(first['status'], ('OPTIMAL', 'FEASIBLE'))
        # With that only known initial state and one machine, the actual
        # immutable sequence R0 -> R1 -> R0 needs two counted transitions.
        data['flows']['T'].append(['CP3', 'R0', 60])
        result = recipe_block_threshold(data)
        self.assertEqual(result['status'], 'INFEASIBLE')
        self.assertEqual((result['threshold'], result['monthlyChangeoversLowerBound']), (1, 2))
        self.assertEqual(result['projectedCpOperations'], 3)

    def test_does_not_use_the_introduction_restriction_on_unknown_carry_in(self):
        data = data_for([('T', 'R1', 'CP-A', 60)], fixed=[(0, None, BEFORE, AFTER, False)])
        with self.assertRaisesRegex(ValueError, 'known pre-month'):
            recipe_block_threshold(data)
