import unittest

from test_exact_changeover_bound import AFTER, BEFORE, data_for
from exact_recipe_block_bound import _card_costs, _cover_partitions, recipe_block_threshold
from scheduler import MIN, parse_date, run


class ExactRecipeBlockBoundTests(unittest.TestCase):
    def test_card_components_charge_once_and_allow_the_known_carry_in(self):
        data = {'recipes': [{'recipe': name, 'cards': cards} for name, cards in (
            ('A', ['old']), ('B', ['old', 'other']), ('C', ['c']), ('D', ['d', 'e']), ('E', ['e', 'f']),
        )], 'cardSetupMinutes': {'c': 17, 'd': 15, 'e': 7, 'f': 20}}
        machines = [{'id': 'X', 'type': 'CP-A'}, {'id': 'Y', 'type': 'CP-A'}]
        exclusive, shared = _card_costs(data, machines, {0: 'old'}, 60_000)
        self.assertEqual(exclusive, {(0, 'C'): 17})
        self.assertEqual(dict(shared), {0: [(('D', 'E'), 7)]})

    def test_only_a_complete_machine_pair_product_becomes_two_choices(self):
        pairs = {(1 << left) | (1 << right) for left in (0, 2) for right in (1, 3, 4)}
        self.assertEqual(_cover_partitions(pairs, 2), ((0, 2), (1, 3, 4)))
        self.assertFalse(_cover_partitions(pairs - {1 | 2}, 2))
        self.assertEqual(_cover_partitions([1 << i for i in (1, 4, 7)], 1), ((1, 4, 7),))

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
        relaxed = recipe_block_threshold(data, through=2)
        self.assertIn(relaxed['status'], ('OPTIMAL', 'FEASIBLE'))
        self.assertEqual(relaxed['allowedRecipeExceptions'], 1)
        self.assertEqual(len(relaxed['relaxedRecipes']), 1)

    def test_does_not_use_the_introduction_restriction_on_unknown_carry_in(self):
        data = data_for([('T', 'R1', 'CP-A', 60)], fixed=[(0, None, BEFORE, AFTER, False)])
        with self.assertRaisesRegex(ValueError, 'known pre-month'):
            recipe_block_threshold(data)

    def test_retains_a_production_witness_using_leading_premonth_qtime(self):
        start = '2026-09-01T00:00:00+08:00'
        early = '2026-08-31T23:32:00+08:00'
        later = '2026-09-01T00:01:00+08:00'
        data = data_for([('T', 'R0', 'CP-A', 650), ('U', 'R1', 'CP-A', 650)],
                        fixed=[(0, 'R0', BEFORE, start, False)])
        data['eqp'][0].update(recipe='R0', card='R0-card')
        data['recipes'][1]['cards'] = ['R0-card']
        data['flows']['T'].insert(0, ['QTIME1', '28', 28])
        data['lots'][0][4], data['lots'][1][4] = early, later
        for row in data['lots']:
            row.extend(('W1', '2026-09-07', '2026-09-01', 1))
        data['mps'] = [dict(ppn=name, platform='CP-A', mps=1) for name in ('T', 'U')]
        data['bakeResources'] = dict(ids=['O'], chambers=1)

        witness = run(data, dict(algorithm='greedy', optimizationObjective='overall-mps', bakeWindowHours=0))
        self.assertEqual((witness['metrics']['completedWafers'], witness['metrics']['changeovers']), (2, 1))
        qtime = next(lot['routeTasks'][0] for lot in witness['lots'] if lot['prod'] == 'T')
        self.assertEqual((qtime['step'], qtime['start'], qtime['end']),
                         ('QTIME1', parse_date(early), parse_date(start)))
        first, second = witness['machines'][0]['tasks']
        self.assertEqual((first['recipe'], second['recipe']), ('R0', 'R1'))
        self.assertEqual(first['blockStart'], parse_date(start))
        self.assertEqual(second['start'] - second['blockStart'], 120 * MIN)
        self.assertEqual(witness['monthEnd'] - second['end'], 20 * MIN)

        result = recipe_block_threshold(data)
        self.assertIn(result['status'], ('OPTIMAL', 'FEASIBLE'))
        self.assertEqual((result['requiredMonthlyWafers'], result['threshold'], result['monthlyChangeoversLowerBound']),
                         (2, 1, 1))
        self.assertEqual(result['projectedCpOperations'], 2)
